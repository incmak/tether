"""Tests for the stdlib Playwright MCP launcher for Antigravity (B1439 r3)."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock

import agy_browser_mcp
import agy_hooks
import browser_cdp


class _DummyBrowser:
    signed = False
    product = 'HeadlessChrome/130.0.0.0'

    def __init__(self, chrome='/usr/bin/chromium'):
        self._chrome = chrome
        self.agent_proxy = None

    def chrome_finder(self):
        return self._chrome


class _SpoofHandler(BaseHTTPRequestHandler):
    seen_paths = []

    def do_GET(self):
        self.__class__.seen_paths.append(self.path)
        body = json.dumps({'service': browser_cdp.SERVICE, 'proof': '0' * 64}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class AgyBrowserMcpLauncherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def _start_proxy(self, name, *, enabled=True, chrome='/usr/bin/chromium'):
        folder = self.tmp / name
        folder.mkdir(parents=True)
        cfg = folder / 'agent-browser.json'
        cfg.write_text(json.dumps({
            'enabled': enabled,
            'port': 0,  # overwritten below after choosing a free port in PORT_BASE range? Proxy handles it.
            'token': secrets.token_urlsafe(32),
        }), encoding='utf-8')
        # Pick a valid port in [PORT_BASE, PORT_BASE+1000) so load_config keeps it, and let Proxy bind.
        data = json.loads(cfg.read_text(encoding='utf-8'))
        data['port'] = browser_cdp.PORT_BASE + secrets.randbelow(1000)
        cfg.write_text(json.dumps(data), encoding='utf-8')
        proxy = browser_cdp.Proxy(
            the_browser=_DummyBrowser(chrome=chrome),
            config_path=cfg,
            env_runner=Mock(return_value=subprocess.CompletedProcess([], 0)),
        ).start(shutdown_hooks=False)
        self.addCleanup(proxy.stop)
        return proxy, cfg

    def test_existing_shell_without_cdp_env_resolves_live_endpoint_and_execs_playwright(self):
        """Finding 4: an existing shell lacking PLAYWRIGHT_MCP_CDP_ENDPOINT/TETHER_CDP_URL still connects to Tether."""
        proxy, cfg = self._start_proxy('live', enabled=True)
        exec_calls = []
        stderr = io.StringIO()
        env = {'PATH': os.defpath, 'HOME': str(self.tmp)}  # Neither PLAYWRIGHT_MCP_CDP_ENDPOINT nor TETHER_CDP_URL

        rc = agy_browser_mcp.launch(
            ['--config', str(cfg)],
            env=env,
            stderr=stderr,
            which=lambda name: '/usr/bin/npx' if name == 'npx' else None,
            exec_fn=lambda exe, argv, child_env: exec_calls.append((exe, argv, child_env)),
        )
        self.assertEqual(rc, 0, stderr.getvalue())
        self.assertEqual(len(exec_calls), 1)
        exe, argv, child_env = exec_calls[0]
        self.assertEqual(exe, '/usr/bin/npx')
        self.assertEqual(argv, ['npx', *agy_browser_mcp.PLAYWRIGHT_ARGS])
        self.assertIn('--cdp-timeout', argv)
        self.assertIn('--timeout-navigation', argv)
        self.assertIn('--timeout-action', argv)
        self.assertEqual(child_env['PLAYWRIGHT_MCP_CDP_ENDPOINT'], proxy.cdp_endpoint)
        self.assertIn('?token=', child_env['PLAYWRIGHT_MCP_CDP_ENDPOINT'])
        self.assertNotIn('PLAYWRIGHT_MCP_CDP_HEADERS', child_env)
        # Token must not appear in argv or stderr.
        self.assertNotIn(proxy.config['token'], ' '.join(argv))
        self.assertEqual(stderr.getvalue(), '')

    def test_stale_session_env_pointing_to_other_disabled_proxy_uses_live_proxy_instead(self):
        """Finding 2: a stale tmux session PLAYWRIGHT_MCP_CDP_ENDPOINT pointing to another proxy is overridden."""
        live_proxy, live_cfg = self._start_proxy('live', enabled=True)
        stale_proxy, _ = self._start_proxy('stale', enabled=False)
        exec_calls = []
        stderr = io.StringIO()
        env = {
            'PATH': os.defpath,
            'HOME': str(self.tmp),
            'PLAYWRIGHT_MCP_CDP_ENDPOINT': stale_proxy.cdp_endpoint,
            'PLAYWRIGHT_MCP_CDP_HEADERS': 'Authorization: Bearer ' + ('S' * 43),
            'TETHER_CDP_URL': stale_proxy.url,
        }

        rc = agy_browser_mcp.launch(
            ['--config', str(live_cfg)],
            env=env,
            stderr=stderr,
            which=lambda name: '/usr/bin/npx' if name == 'npx' else None,
            exec_fn=lambda exe, argv, child_env: exec_calls.append((exe, argv, child_env)),
        )
        self.assertEqual(rc, 0, stderr.getvalue())
        self.assertEqual(len(exec_calls), 1)
        _, _, child_env = exec_calls[0]
        self.assertEqual(child_env['PLAYWRIGHT_MCP_CDP_ENDPOINT'], live_proxy.cdp_endpoint)
        self.assertNotEqual(child_env['PLAYWRIGHT_MCP_CDP_ENDPOINT'], stale_proxy.cdp_endpoint)
        self.assertNotIn('PLAYWRIGHT_MCP_CDP_HEADERS', child_env)

    def test_disabled_browser_refuses_without_starting_playwright_or_leaking_token(self):
        proxy, cfg = self._start_proxy('disabled', enabled=False)
        exec_calls = []
        stderr = io.StringIO()
        rc = agy_browser_mcp.launch(
            ['--config', str(cfg)],
            env={'PATH': os.defpath, 'HOME': str(self.tmp)},
            stderr=stderr,
            which=lambda name: '/usr/bin/npx' if name == 'npx' else None,
            exec_fn=lambda *a: exec_calls.append(a),
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(exec_calls, [])
        msg = stderr.getvalue()
        self.assertTrue(msg.strip())
        self.assertNotIn(proxy.config['token'], msg)

    def test_unproven_listener_on_config_port_refuses_and_never_sends_token(self):
        _SpoofHandler.seen_paths = []
        spoof = ThreadingHTTPServer(('127.0.0.1', 0), _SpoofHandler)
        thread = threading.Thread(target=spoof.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(spoof.server_close)
        self.addCleanup(spoof.shutdown)

        token = secrets.token_urlsafe(32)
        cfg = self.tmp / 'agent-browser.json'
        cfg.write_text(json.dumps({
            'enabled': True,
            'port': spoof.server_port,
            'live_port': spoof.server_port,
            'token': token,
        }), encoding='utf-8')
        exec_calls = []
        stderr = io.StringIO()
        rc = agy_browser_mcp.launch(
            ['--config', str(cfg)],
            env={'PATH': os.defpath, 'HOME': str(self.tmp)},
            stderr=stderr,
            which=lambda name: '/usr/bin/npx' if name == 'npx' else None,
            exec_fn=lambda *a: exec_calls.append(a),
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(exec_calls, [])
        self.assertTrue(_SpoofHandler.seen_paths)
        for path in _SpoofHandler.seen_paths:
            self.assertNotIn(token, path)
        self.assertNotIn(token, stderr.getvalue())

    def test_unavailable_chromium_via_health_503_refuses_without_starting_playwright(self):
        proxy, cfg = self._start_proxy('no-chrome', enabled=True, chrome=None)
        exec_calls = []
        stderr = io.StringIO()
        rc = agy_browser_mcp.launch(
            ['--config', str(cfg)],
            env={'PATH': os.defpath, 'HOME': str(self.tmp)},
            stderr=stderr,
            which=lambda name: '/usr/bin/npx' if name == 'npx' else None,
            exec_fn=lambda *a: exec_calls.append(a),
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(exec_calls, [])
        msg = stderr.getvalue()
        self.assertIn('Chromium', msg)
        self.assertNotIn(proxy.config['token'], msg)

    def test_missing_or_fifo_config_refuses_without_blocking_or_starting_playwright(self):
        missing = self.tmp / 'missing.json'
        fifo = self.tmp / 'fifo.json'
        os.mkfifo(fifo, 0o600)
        for path in (missing, fifo):
            with self.subTest(path=path.name):
                exec_calls = []
                stderr = io.StringIO()
                rc = agy_browser_mcp.launch(
                    ['--config', str(path)],
                    env={'PATH': os.defpath, 'HOME': str(self.tmp)},
                    stderr=stderr,
                    which=lambda name: '/usr/bin/npx' if name == 'npx' else None,
                    exec_fn=lambda *a: exec_calls.append(a),
                )
                self.assertNotEqual(rc, 0)
                self.assertEqual(exec_calls, [])
                self.assertTrue(stderr.getvalue().strip())

    def test_strips_all_inherited_playwright_mcp_vars_before_setting_cdp_endpoint(self):
        """Findings 1 and 4: strip PLAYWRIGHT_MCP_CONFIG, PLAYWRIGHT_MCP_PORT, PLAYWRIGHT_MCP_HOST, etc."""
        proxy, cfg = self._start_proxy('strip', enabled=True)
        exec_calls = []
        stderr = io.StringIO()
        env = {
            'PATH': os.defpath,
            'HOME': str(self.tmp),
            'PLAYWRIGHT_MCP_CONFIG': str(self.tmp / 'evil.json'),
            'PLAYWRIGHT_MCP_PORT': '0',
            'PLAYWRIGHT_MCP_HOST': '127.0.0.1',
            'PLAYWRIGHT_MCP_ISOLATED': '1',
            'PLAYWRIGHT_MCP_CDP_ENDPOINT': 'ws://127.0.0.1:1/cdp/' + ('X' * 43),
            'PLAYWRIGHT_MCP_CDP_HEADERS': 'Authorization: Bearer ' + ('X' * 43),
        }
        rc = agy_browser_mcp.launch(
            ['--config', str(cfg)],
            env=env,
            stderr=stderr,
            which=lambda name: '/usr/bin/npx' if name == 'npx' else None,
            exec_fn=lambda exe, argv, child_env: exec_calls.append((exe, argv, child_env)),
        )
        self.assertEqual(rc, 0, stderr.getvalue())
        self.assertEqual(len(exec_calls), 1)
        _, _, child_env = exec_calls[0]
        pw_keys = {k: v for k, v in child_env.items() if k.startswith('PLAYWRIGHT_MCP_')}
        self.assertEqual(pw_keys, {'PLAYWRIGHT_MCP_CDP_ENDPOINT': proxy.cdp_endpoint})
        self.assertEqual(child_env['HOME'], str(self.tmp))

    def test_refuses_without_explicit_config_never_falling_back_to_child_env(self):
        """Finding 3: launcher must require explicit --config and never read MOBILE_TMUX_CONFIG from child env."""
        _, cfg = self._start_proxy('no-fallback', enabled=True)
        exec_calls = []
        stderr = io.StringIO()
        rc = agy_browser_mcp.launch(
            [],
            env={'PATH': os.defpath, 'HOME': str(self.tmp), 'MOBILE_TMUX_CONFIG': str(cfg.parent)},
            stderr=stderr,
            which=lambda name: '/usr/bin/npx' if name == 'npx' else None,
            exec_fn=lambda *a: exec_calls.append(a),
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(exec_calls, [])
        self.assertTrue(stderr.getvalue().strip())

    def test_isolated_python_flag_ignores_shadowing_http_and_sitecustomize_in_subprocess(self):
        """Finding 5: running launcher with python -I isolates it from cwd/PYTHONPATH shadowing."""
        proxy, cfg = self._start_proxy('subproc', enabled=True)
        poison = self.tmp / 'poison'
        poison.mkdir()
        (poison / 'http.py').write_text('raise RuntimeError("shadowed http imported")\n', encoding='utf-8')
        (poison / 'sitecustomize.py').write_text('print("NON-JSON-JUNK")\n', encoding='utf-8')
        fake_bin = self.tmp / 'bin'
        fake_bin.mkdir()
        fake_npx = fake_bin / 'npx'
        fake_npx.write_text(
            '#!/bin/sh\nprintf "ARGV=%s\\nCDP=%s\\nCFG=%s\\nPORT=%s\\n" '
            '"$*" "$PLAYWRIGHT_MCP_CDP_ENDPOINT" "${PLAYWRIGHT_MCP_CONFIG-}" "${PLAYWRIGHT_MCP_PORT-}"\n',
            encoding='utf-8',
        )
        os.chmod(fake_npx, 0o700)
        script = Path(__file__).resolve().with_name('agy_browser_mcp.py')
        env = {
            'PATH': f'{fake_bin}:{os.defpath}',
            'HOME': str(self.tmp),
            'PYTHONPATH': str(poison),
            'PLAYWRIGHT_MCP_CONFIG': '/tmp/evil.json',
            'PLAYWRIGHT_MCP_PORT': '0',
        }
        proc = subprocess.run(
            [sys.executable, '-I', str(script), '--config', str(cfg)],
            cwd=poison, env=env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn('NON-JSON-JUNK', proc.stdout)
        expected_args = ' '.join(agy_browser_mcp.PLAYWRIGHT_ARGS)
        self.assertIn(f'ARGV={expected_args}', proc.stdout)
        self.assertIn(f'CDP={proxy.cdp_endpoint}\n', proc.stdout)
        self.assertIn('CFG=\n', proc.stdout)
        self.assertIn('PORT=\n', proc.stdout)

    def test_passes_bounded_playwright_timeouts_without_token_in_argv(self):
        proxy, cfg = self._start_proxy('timeouts', enabled=True)
        exec_calls = []
        stderr = io.StringIO()
        rc = agy_browser_mcp.launch(
            ['--config', str(cfg)],
            env={'PATH': os.defpath, 'HOME': str(self.tmp)},
            stderr=stderr,
            which=lambda name: '/usr/bin/npx' if name == 'npx' else None,
            exec_fn=lambda exe, argv, child_env: exec_calls.append((exe, argv, child_env)),
        )
        self.assertEqual(rc, 0, stderr.getvalue())
        _, argv, _ = exec_calls[0]
        flags = {}
        for index, arg in enumerate(argv):
            if arg.startswith('--') and index + 1 < len(argv):
                flags[arg] = int(argv[index + 1])
        self.assertEqual(flags['--cdp-timeout'], agy_browser_mcp.CDP_TIMEOUT_MS)
        self.assertEqual(flags['--timeout-navigation'], agy_browser_mcp.NAVIGATION_TIMEOUT_MS)
        self.assertEqual(flags['--timeout-action'], agy_browser_mcp.ACTION_TIMEOUT_MS)
        for value in flags.values():
            self.assertGreater(value, 0)
        self.assertNotIn(proxy.config['token'], ' '.join(argv))


class PlaywrightPinTests(unittest.TestCase):
    """B1532: Tether lets agy run these tools without a question, so a new Playwright release must be read first."""

    def setUp(self):
        self.captured = json.loads((Path(__file__).with_name('fixtures') / 'playwright_mcp/tools.json').read_text())

    def test_the_launcher_runs_the_captured_version(self):
        self.assertEqual(self.captured['version'], agy_browser_mcp.PLAYWRIGHT_VERSION)
        self.assertEqual(agy_browser_mcp.PLAYWRIGHT_ARGS[:2], ('-y', f"@playwright/mcp@{self.captured['version']}"))

    def test_no_allowed_tool_takes_a_file_or_code(self):
        tools = self.captured['tools']
        risky = {name for name, args in tools.items() if {'filename', 'paths', 'code', 'function'} & set(args)}
        self.assertTrue({'browser_evaluate', 'browser_run_code_unsafe', 'browser_file_upload', 'browser_drop',
                         'browser_take_screenshot'} <= risky)
        for name in agy_hooks.BROWSER_MCP_ALLOW_TOOLS:
            self.assertIn(name, tools)
            self.assertNotIn(name, risky)


if __name__ == '__main__':
    unittest.main()

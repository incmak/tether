"""The CLI uses a local HTTP stub and never writes to real agent panes."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import hashlib
import hmac
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
from urllib.request import urlopen

import agent_browser_cli


class NoteTests(unittest.TestCase):
    def test_note_explains_ended_signed_access(self):
        text = ' '.join(agent_browser_cli.note().split())
        self.assertIn('signed CDP URL returns 410', text)
        self.assertIn('socket closes with "Access ended"', text)
        self.assertIn('when the time ran out, ask again if the task still needs it.', text)
        self.assertIn('When Mak ended it, tell Mak and do not ask again unless Mak says so.', text)
        self.assertIn("After Mak ends a grant, this chat's next ask waits for Mak's Allow on the phone.", text)
        self.assertIn('When Mak allows agents in Settings, it answers at once', text)
        self.assertIn('If this chat already has a live grant, you get that grant again with '
                      '"reused":true: same tab and end time; --url and --minutes do not apply, '
                      'so navigate the tab yourself.', text)
        self.assertIn('Before a risky or destructive step, stop and ask Mak in chat, then wait for a yes', text)
        self.assertIn("For a site that needs Mak's login, run", text)
        self.assertIn('then use the browser tools as normal', text)
        self.assertIn('acts in the granted signed-in tab while the grant is live and returns to the Test browser when it ends.', text)
        self.assertIn('any process in this tab using `PLAYWRIGHT_MCP_CDP_ENDPOINT` reaches that granted tab', text)

    def test_note_says_logins_are_shared_and_to_check_them_before_asking_mak(self):
        text = ' '.join(agent_browser_cli.note().split())
        self.assertIn('All tabs of the Signed-in browser share Mak\'s logins', text)
        self.assertIn('Before you say that Mak is not signed in, run ask-signed, open the site in the granted tab and '
                      'check there.', text)
        self.assertIn('A login page in the Test browser proves nothing', text)
        self.assertIn('Your Chrome has its own logins', text)

    def test_note_contains_absolute_ask_command(self):
        text = agent_browser_cli.note()
        command = text.rsplit('`', 2)[1]
        self.assertEqual(shlex.split(command),
                         [sys.executable, str(Path(agent_browser_cli.__file__).resolve()), 'ask', '<what you need>'])
        self.assertEqual(len(command.splitlines()), 1)
        self.assertTrue(Path(shlex.split(command)[1]).is_absolute())

    def test_note_quotes_runtime_paths(self):
        script = Path("/install path/user's tether/server/agent_browser_cli.py")
        executable = "/python path/user's python"
        with mock.patch.object(agent_browser_cli, '__file__', str(script)), \
                mock.patch.object(agent_browser_cli.sys, 'executable', executable):
            command = agent_browser_cli.note().rsplit('`', 2)[1]
        self.assertEqual(shlex.split(command), [executable, str(script), 'ask', '<what you need>'])
        self.assertEqual(len(command.splitlines()), 1)

    def test_agy_note_asks_to_run_only_this_command_outside_the_sandbox(self):
        text = agent_browser_cli.agy_note()
        cli = shlex.join([sys.executable, str(Path(agent_browser_cli.__file__).resolve())])
        self.assertTrue(text.startswith(agent_browser_cli.note()))
        added = text[len(agent_browser_cli.note()):]
        self.assertIn(f'`{cli} ...`', added)
        self.assertIn('`BypassSandbox` set to true on the first try', added)
        self.assertIn('Keep every other command in the sandbox', added)
        self.assertNotIn('BypassSandbox', agent_browser_cli.note())  # Claude and Codex have no such argument


class CliTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.code = 200
        self.result = {'id': 'ask-id'}
        self.proofs = []  # /proof requests, kept apart from self.requests
        self.prove = True  # the stub answers /proof as Tether's proxy for test-token
        self.close_after_proof = False  # the listener closes the proven connection
        self.replay = None  # a proof body recorded for an earlier nonce, sent again
        self.location = None  # the stub answers token requests with a redirect here
        self.peers = []  # (kind, client address): which connection carried each request
        test = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'  # like browser_cdp.Handler: the proven connection stays open

            def log_message(self, *args):
                pass

            def reply(self, code, data, close=False, headers=()):
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                for header in headers:
                    self.send_header(*header)
                if close:
                    self.send_header('Connection', 'close')
                self.end_headers()
                self.wfile.write(data)
                self.close_connection = close

            def do_GET(self):
                if self.path.startswith('/proof?nonce='):
                    test.proofs.append(self.path)
                    test.peers.append(('proof', self.client_address))
                    nonce = self.path.split('=', 1)[1]
                    key = b'test-token' if test.prove else b'other-token'
                    proof = hmac.new(key, f'{nonce}:{self.server.server_port}'.encode(), hashlib.sha256).hexdigest()
                    data = test.replay or json.dumps({'service': 'tether-agent-browser', 'proof': proof}).encode()
                    self.reply(200, data, close=test.close_after_proof)
                    return
                body = json.loads(self.rfile.read(int(self.headers['Content-Length']))) if self.command == 'POST' else None
                test.requests.append((self.command, self.path, body, dict(self.headers)))
                test.peers.append(('token', self.client_address))
                if test.location:
                    data = json.dumps(test.result).encode()  # a body that would pass if the client read it
                    self.reply(307, data, headers=[('Location', test.location)])
                    return
                self.reply(test.code, test.result if isinstance(test.result, bytes) else json.dumps(test.result).encode())

            do_POST = do_GET

        self.server = HTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.url = f'ws://127.0.0.1:{self.server.server_port}/cdp/test-token'

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.assertFalse(self.thread.is_alive())

    def run_cli(self, *args, **env):
        return subprocess.run([sys.executable, str(Path(agent_browser_cli.__file__)), *args], capture_output=True,
                              text=True, timeout=7, env={**os.environ, 'TETHER_CDP_URL': self.url, 'TMUX_PANE': '', **env})

    def test_ask_preserves_text_and_only_valid_panes(self):
        for pane in ('', '%12', '%１２', '%1\n', 'invalid'):
            env = dict(os.environ, TETHER_CDP_URL=self.url, TMUX_PANE=pane)
            run = subprocess.run([sys.executable, agent_browser_cli.__file__, 'ask', 'Please enter the 2FA code.'],
                                 capture_output=True, text=True, timeout=7, env=env)
            self.assertEqual((run.returncode, run.stdout, run.stderr),
                             (0, 'Asked the user. Wait for their reply in chat.\n', ''))
            method, path, body, headers = self.requests[-1]
            self.assertEqual((method, path), ('POST', '/ask/test-token'))
            self.assertEqual(body, {'text': 'Please enter the 2FA code.', **({'pane': pane} if pane == '%12' else {})})
            self.assertEqual(headers['Content-Type'], 'application/json')
            self.assertNotIn('Origin', headers)

    def test_proof_and_token_share_one_connection(self):
        # B1392 r2: the token goes only on the connection whose listener proved itself, never on a new one.
        self.result = {'ok': True}
        for args in (('status',), ('ask', 'help'), ('ask-signed', 'read mail')):
            with self.subTest(args=args):
                self.peers.clear()
                self.result = {'ok': True} if args[0] == 'status' else {'id': 'ask-id'} if args[0] == 'ask' \
                    else {'ok': False, 'reason': 'denied'}
                self.assertEqual(self.run_cli(*args).returncode, 0 if args[0] != 'ask-signed' else 1)
                self.assertEqual([kind for kind, _ in self.peers], ['proof', 'token'])
                self.assertEqual(self.peers[0][1], self.peers[1][1], 'one TCP connection, one client port')

    def test_only_a_loopback_ws_url_is_tried_and_url_prints_the_proven_host(self):
        port = self.server.server_port
        run = self.run_cli('url', TETHER_CDP_URL=f'ws://localhost:{port}/cdp/test-token')
        # localhost can resolve to ::1; the proof went to 127.0.0.1, so that is the host to use.
        self.assertEqual((run.returncode, run.stdout), (0, self.url + '\n'))
        self.proofs.clear()
        for url in (f'http://127.0.0.1:{port}/cdp/test-token', f'wss://127.0.0.1:{port}/cdp/test-token',
                    f'ws://192.0.2.1:{port}/cdp/test-token', f'ws://[::1]:{port}/cdp/test-token',
                    'ws://127.0.0.1/cdp/test-token', f'ws://127.0.0.1:{port}/cdp/test-token/'):
            for args in (('url',), ('status',), ('ask', 'help')):
                with self.subTest(url=url, args=args):
                    run = self.run_cli(*args, TETHER_CDP_URL=url, MOBILE_TMUX_CONFIG=self.id())
                    self.assertEqual(run.returncode, 1)
                    self.assertEqual(run.stdout if args == ('url',) else '', '')
        self.assertEqual((self.proofs, self.requests), ([], []))

    def test_a_proven_connection_never_reopens(self):
        # http.client opens a new connection by itself when the old one closed; that one would not be proven.
        connection = agent_browser_cli.Pinned(self.server.server_port)
        self.addCleanup(connection.close)
        connection.request('GET', '/proof?nonce=' + '0' * 64)
        connection.getresponse().read()
        connection.close()
        with self.assertRaises((OSError, HTTPException)):
            connection.request('GET', '/health/test-token')
        self.assertEqual(self.requests, [])

    def test_listener_that_closes_after_the_proof_gets_no_token(self):
        self.close_after_proof = True
        for args in (('status',), ('ask', 'help'), ('url',), ('ask-signed', 'read mail')):
            with self.subTest(args=args):
                run = self.run_cli(*args)
                self.assertEqual(run.returncode, 1)
                self.assertNotIn('test-token', run.stdout + run.stderr)
        self.assertEqual(self.requests, [])
        self.assertEqual(len(self.proofs), 4)

    def test_replayed_proof_for_an_old_nonce_gets_no_token(self):
        # A recorded answer is valid only for its own nonce: the client sends a fresh nonce each time.
        self.result = {'ok': True}
        port = self.server.server_port
        self.assertEqual(self.run_cli('status').returncode, 0)
        old = self.proofs[-1].split('=', 1)[1]
        self.replay = json.dumps({'service': 'tether-agent-browser', 'proof': hmac.new(
            b'test-token', f'{old}:{port}'.encode(), hashlib.sha256).hexdigest()}).encode()
        self.requests.clear()
        for args in (('status',), ('ask', 'help'), ('url',), ('ask-signed', 'read mail')):
            with self.subTest(args=args):
                run = self.run_cli(*args)
                self.assertEqual(run.returncode, 1)
                if args == ('url',):
                    self.assertEqual(run.stdout, '')
                self.assertIn('did not prove that it is Tether', run.stdout + run.stderr)
        self.assertEqual(self.requests, [])
        self.assertNotIn(self.proofs[-1], self.proofs[:-1], 'each run sends a new nonce')

    def test_redirect_is_an_error_and_never_followed(self):
        port, paths = self.foreign(200, b'{"ok": true}')
        self.location = f'http://127.0.0.1:{port}/health/test-token'
        grant = {'ok': True, 'cdp': 'ws://127.0.0.1:123/cdp-signed/approved-token', 'tab': 'tab-id', 'expires': 1800000000}
        for args, result in ((('status',), {'ok': True}), (('ask', 'help'), {'id': 'ask-id'}),
                             (('ask-signed', 'read mail'), grant)):
            with self.subTest(args=args):
                self.result = result
                run = self.run_cli(*args)
                self.assertEqual(run.returncode, 1)
                self.assertNotIn('test-token', run.stdout + run.stderr)
        self.assertEqual(paths, [], 'the redirect target never saw a request')
        self.assertEqual(len(self.requests), 3)

    def test_proxy_settings_are_never_used(self):
        # urlopen honours http_proxy; the CLI talks to 127.0.0.1 directly, so a proxy never sees the token.
        port, paths = self.foreign(200, b'{"ok": true}')
        proxy = f'http://127.0.0.1:{port}'
        self.result = {'ok': True}
        run = self.run_cli('status', http_proxy=proxy, HTTP_PROXY=proxy, all_proxy=proxy, ALL_PROXY=proxy, no_proxy='',
                           NO_PROXY='')
        self.assertEqual((run.returncode, run.stdout), (0, 'on\n'))
        self.assertEqual(paths, [])

    def test_status_on_and_off(self):
        for code, result, output, exit_code in ((200, {'ok': True}, 'on\n', 0),
                                               (503, {'ok': False, 'reason': 'disabled'}, 'off: disabled\n', 1)):
            self.code, self.result = code, result
            run = self.run_cli('status')
            self.assertEqual((run.returncode, run.stdout, run.stderr), (exit_code, output, ''))
            self.assertEqual(self.requests[-1][:3], ('GET', '/health/test-token', None))
            self.assertNotIn('Origin', self.requests[-1][3])

    def test_missing_env(self):
        self.url = ''
        run = self.run_cli('ask', 'help')
        self.assertEqual((run.returncode, run.stdout, run.stderr),
                         (1, 'Tether shared browser is not available in this shell.\n', ''))
        run = self.run_cli('url')  # for $(... url): a failure prints nothing on stdout
        self.assertEqual((run.returncode, run.stdout, run.stderr),
                         (1, '', 'Tether shared browser is not available in this shell.\n'))
        self.assertEqual(self.requests, [])

    def test_server_down_and_bad_response_are_one_line_errors(self):
        self.code = 403
        for args in (('ask', 'help'), ('status',)):
            run = self.run_cli(*args)
            self.assertEqual(run.returncode, 1)
            self.assertEqual(len(run.stdout.splitlines()), 1)
            self.assertEqual(run.stderr, '')
            self.assertNotIn('test-token', run.stdout)
        self.code, self.result = 200, []
        self.assertEqual(self.run_cli('ask', 'help').returncode, 1)
        self.server.server_close()
        self.assertEqual(self.run_cli('ask', 'help').returncode, 1)
        self.assertEqual(self.run_cli('status').returncode, 1)

    def moved(self, token='test-token', enabled=True):
        """Tether moved its proxy (B1392): the shell's URL names a refusing port; the config names the stub server."""
        dead = socket.socket()
        dead.bind(('127.0.0.1', 0))  # bound, never listening: connections are refused
        self.addCleanup(dead.close)
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (folder / 'agent-browser.json').write_text(json.dumps(
            {'enabled': enabled, 'port': 29001, 'live_port': self.server.server_port, 'token': token}))
        live = f'ws://127.0.0.1:{self.server.server_port}/cdp/test-token'
        self.url = f'ws://127.0.0.1:{dead.getsockname()[1]}/cdp/test-token'
        return live, {'MOBILE_TMUX_CONFIG': str(folder)}

    def test_stale_url_falls_back_to_the_moved_port(self):
        live, env = self.moved()
        self.result = {'ok': True}
        run = self.run_cli('status', **env)
        self.assertEqual(run.returncode, 0)
        first, note = run.stdout.splitlines()
        self.assertEqual(first, 'on')
        self.assertIn(f'moved the shared browser to port {self.server.server_port}', note)
        self.assertIn('Playwright MCP keeps the old URL until this agent restarts', note)
        self.assertNotIn('test-token', run.stdout)
        self.assertEqual(self.requests[-1][:2], ('GET', '/health/test-token'))
        self.assertEqual(self.run_cli('url', **env).stdout, live + '\n')
        self.result = {'id': 'ask-id'}
        self.assertEqual(self.run_cli('ask', 'help', **env).returncode, 0)
        self.assertEqual(self.requests[-1][:2], ('POST', '/ask/test-token'))
        self.result = {'ok': False, 'reason': 'denied'}
        self.assertEqual(self.run_cli('ask-signed', 'read mail', **env).stdout, '{"ok":false,"reason":"denied"}\n')
        self.assertEqual(self.requests[-1][:2], ('POST', '/ask-signed/test-token'))

    def test_stale_url_never_moves_to_another_token(self):
        self.url = f'ws://127.0.0.1:{self.server.server_port}/cdp/test-token'
        _, env = self.moved(token='other-token')
        for args in (('status',), ('ask', 'help'), ('url',)):
            with self.subTest(args=args):
                run = self.run_cli(*args, **env)
                self.assertEqual(run.returncode, 1)
                self.assertIn('did not prove that it is Tether', run.stdout + run.stderr)
        self.assertEqual((self.requests, self.proofs), ([], []))

    def foreign(self, code, body):
        """Another program on the old port. It records every request path, to show it never gets the token."""
        paths = []

        class Other(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                paths.append(self.path)
                self.send_response(code)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_POST = do_GET

        other = HTTPServer(('127.0.0.1', 0), Other)
        threading.Thread(target=other.serve_forever, kwargs={'poll_interval': .01}, daemon=True).start()
        self.addCleanup(other.server_close)
        self.addCleanup(other.shutdown)
        return other.server_port, paths

    def test_foreign_listener_on_the_old_port_never_gets_the_token(self):
        # Any answer that is not Tether's proof for this token and port: use the config port, which proves itself.
        bad = json.dumps({'service': 'tether-agent-browser', 'proof': '0' * 64}).encode()
        for code, body in ((404, b''), (200, b'{"ok": true}'), (503, b'{"ok": false}'), (200, b'not json'),
                           (200, bad)):
            with self.subTest(code=code, body=body):
                port, paths = self.foreign(code, body)
                live, env = self.moved()
                self.url = f'ws://127.0.0.1:{port}/cdp/test-token'
                self.result = {'ok': True}
                for args in (('url',), ('status',), ('ask', 'help'), ('ask-signed', 'read mail')):
                    self.result = {'id': 'ask-id'} if args[0] == 'ask' else {'ok': False, 'reason': 'denied'} \
                        if args[0] == 'ask-signed' else {'ok': True}
                    run = self.run_cli(*args, **env)
                    if args == ('url',):
                        self.assertEqual(run.stdout, live + '\n')  # the url command prints the token on purpose
                    else:
                        self.assertNotIn('test-token', run.stdout + run.stderr)
                self.assertEqual([path for path in paths if 'test-token' in path], [])
                self.assertTrue(paths and all(path.startswith('/proof?nonce=') for path in paths))
                self.assertEqual([request[1] for request in self.requests[-3:]],
                                 ['/health/test-token', '/ask/test-token', '/ask-signed/test-token'])

    def test_relay_to_tether_on_another_port_fails_the_proof(self):
        # A relay on the old port forwards the nonce to the real proxy: the proof names the proxy's port, not the old one.
        relay_paths = []
        test = self

        class Relay(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                relay_paths.append(self.path)
                with urlopen(f'http://127.0.0.1:{test.server.server_port}{self.path}', timeout=2) as response:
                    body = response.read()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

        relay = HTTPServer(('127.0.0.1', 0), Relay)
        threading.Thread(target=relay.serve_forever, kwargs={'poll_interval': .01}, daemon=True).start()
        self.addCleanup(relay.server_close)
        self.addCleanup(relay.shutdown)
        self.url = f'ws://127.0.0.1:{relay.server_port}/cdp/test-token'
        run = self.run_cli('status')
        self.assertEqual(run.returncode, 1)
        self.assertIn('did not prove that it is Tether', run.stdout)
        self.assertEqual(len(relay_paths), 1)
        self.assertTrue(relay_paths[0].startswith('/proof?nonce='))
        self.assertEqual(self.requests, [])

    def test_untrusted_listener_with_no_config_fallback_gets_no_token(self):
        self.prove = False
        for args in (('status',), ('ask', 'help'), ('url',), ('ask-signed', 'read mail')):
            with self.subTest(args=args):
                run = self.run_cli(*args)
                self.assertEqual(run.returncode, 1)
                self.assertIn('did not prove that it is Tether', run.stdout + run.stderr)
                self.assertNotIn('test-token', run.stdout + run.stderr)
        self.assertEqual(self.requests, [])

    def test_untrusted_error_names_the_agy_sandbox_only_for_agy(self):
        self.prove = False
        for args in (('status',), ('ask', 'help'), ('url',), ('ask-signed', 'read mail')):
            for agent in ('1', ''):
                with self.subTest(args=args, agent=agent):
                    run = self.run_cli(*args, ANTIGRAVITY_AGENT=agent)
                    self.assertEqual(run.returncode, 1)
                    output = run.stdout + run.stderr
                    self.assertIn('so the token was not sent', output)
                    self.assertIn('Tether may be restarting', output)
                    (self.assertIn if agent else self.assertNotIn)('BypassSandbox', output)
        self.assertEqual(self.requests, [])

    def test_stale_url_is_kept_when_the_config_port_answers_as_another_program(self):
        live, env = self.moved()
        self.prove = False  # the config port answers, but not with this token's proof
        run = self.run_cli('url', **env)
        self.assertEqual((run.returncode, run.stdout), (1, ''))
        self.assertEqual(self.requests, [])

    def test_stale_url_is_kept_when_the_config_port_is_also_gone(self):
        live, env = self.moved()
        self.stop_server()
        run = self.run_cli('url', **env)
        self.assertEqual((run.returncode, run.stdout), (1, ''))
        self.assertIn('did not prove that it is Tether', run.stderr)
        self.server = HTTPServer(('127.0.0.1', 0), BaseHTTPRequestHandler)  # stop_server runs again at cleanup
        threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': .01}, daemon=True).start()

    def test_working_url_is_kept_when_the_config_names_another_port(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (folder / 'agent-browser.json').write_text(json.dumps(
            {'enabled': True, 'port': 29001, 'live_port': 29002, 'token': 'test-token'}))
        self.result = {'ok': True}
        run = self.run_cli('status', MOBILE_TMUX_CONFIG=str(folder))
        self.assertEqual((run.returncode, run.stdout), (0, 'on\n'))
        self.assertEqual(self.run_cli('url', MOBILE_TMUX_CONFIG=str(folder)).stdout, self.url + '\n')

    def test_note_names_the_status_command_for_a_moved_browser(self):
        text = ' '.join(agent_browser_cli.note().split())
        self.assertIn('If the shared browser refuses after a Tether restart, run `', text)
        self.assertIn('agent_browser_cli.py status`', text)
        self.assertIn('Playwright MCP keeps the old URL until the agent restarts.', text)

    def test_endpoint_forms_and_invalid_input(self):
        self.assertEqual(agent_browser_cli.endpoint('http://127.0.0.1:123/cdp/x', 'ask'), 'http://127.0.0.1:123/ask/x')
        self.assertEqual(agent_browser_cli.endpoint('wss://example.test:123/cdp/x', 'health'), 'https://example.test:123/health/x')
        for value in ('bad', 'ws://127.0.0.1:1/wrong/x', 'ws://127.0.0.1:1/cdp/x?secret=x'):
            with self.assertRaises(ValueError):
                agent_browser_cli.endpoint(value, 'ask')
        for args in ((), ('ask',), ('ask', ''), ('unknown',)):
            self.assertEqual(self.run_cli(*args).returncode, 1)

    def test_ask_http_error_uses_one_bounded_line_without_the_endpoint(self):
        self.code = 403
        for error, expected in (
                ('  Run this\ncommand\tin a Tether tab.  ', 'Run this command in a Tether tab.'),
                ('a ' * 200 + 'end', ('a ' * 200)[:300]),
                (f'{self.url} {agent_browser_cli.endpoint(self.url, "ask")} test-token',
                 '[redacted] [redacted] [redacted]')):
            with self.subTest(error=error):
                self.result = {'error': error}
                before = len(self.requests)
                run = self.run_cli('ask', 'Task')
                self.assertEqual((run.returncode, run.stdout, run.stderr),
                                 (1, f'Tether browser error: {expected}\n', ''))
                self.assertEqual(len(self.requests), before + 1)

    def test_http_errors_without_a_json_string_keep_the_existing_outputs(self):
        self.code = 503
        for result in ({}, {'error': {'token': 'do not print'}}, [], b'<html>unavailable</html>'):
            with self.subTest(result=result):
                self.result = result
                run = self.run_cli('ask', 'Task')
                self.assertEqual((run.returncode, run.stdout, run.stderr), (1, 'Tether browser error: HTTP 503\n', ''))
                run = self.run_cli('ask-signed', 'Task')
                self.assertEqual((run.returncode, run.stdout, run.stderr),
                                 (1, '{"ok":false,"reason":"request failed"}\n', ''))

    def test_signed_http_error_returns_the_refusal_and_does_not_retry(self):
        for code, error in ((403, 'Run this command in a Tether tab.'),
                            (503, 'Tether could not check which tab sent this command. Try again.')):
            with self.subTest(code=code):
                self.code, self.result = code, {'error': error}
                before = len(self.requests)
                run = self.run_cli('ask-signed', 'Task')
                output = json.dumps({'ok': False, 'reason': 'refused', 'error': error}, separators=(',', ':')) + '\n'
                self.assertEqual((run.returncode, run.stdout, run.stderr), (1, output, ''))
                self.assertEqual(len(self.requests), before + 1)

    def test_requests_use_five_second_timeout(self):
        with mock.patch.dict(os.environ, TETHER_CDP_URL=self.url), \
                mock.patch.object(agent_browser_cli, 'resolve', return_value=(mock.Mock(), self.url, False)), \
                mock.patch.object(agent_browser_cli, 'call', side_effect=TimeoutError) as request, \
                mock.patch('builtins.print') as output:
            self.assertEqual(agent_browser_cli.main(['status']), 1)
            self.assertEqual(request.call_args.kwargs, {'timeout': 5})
            output.assert_called_once_with('off: shared browser request failed')

    def test_signed_allow_deny_timeout_and_flags(self):
        grant = {'ok': True, 'cdp': 'ws://127.0.0.1:123/cdp-signed/approved-token', 'tab': 'tab-id', 'expires': 1800000000}
        for result, expected in ((grant, 0), ({'ok': False, 'reason': 'denied'}, 1),
                                 ({'ok': False, 'reason': 'timeout'}, 1)):
            self.result = result
            run = self.run_cli('ask-signed', 'Read the task account', '--minutes', '10', '--url', 'https://example.test')
            self.assertEqual((run.returncode, run.stderr), (expected, ''))
            self.assertEqual(json.loads(run.stdout), result)
            self.assertEqual(len(run.stdout.splitlines()), 1)
            self.assertEqual(self.requests[-1][:3], ('POST', '/ask-signed/test-token',
                             {'text': 'Read the task account', 'minutes': 10, 'url': 'https://example.test', 'browser': 'auto'}))
        self.result = grant
        run = subprocess.run([sys.executable, agent_browser_cli.__file__, 'ask-signed', 'Task'], capture_output=True,
                             text=True, timeout=7, env=dict(os.environ, TETHER_CDP_URL=self.url, TMUX_PANE='%12'))
        self.assertEqual(run.returncode, 0)
        self.assertEqual(self.requests[-1][2], {'text': 'Task', 'minutes': 15, 'pane': '%12', 'browser': 'auto'})
        self.run_cli('ask-signed', 'Task', '--browser', 'mac')
        self.assertEqual(self.requests[-1][2]['browser'], 'chrome')
        self.run_cli('ask-signed', 'Task', '--browser', 'chrome')
        self.assertEqual(self.requests[-1][2]['browser'], 'chrome')
        self.run_cli('ask-signed', 'Task', '--browser', 'server')
        self.assertEqual(self.requests[-1][2]['browser'], 'server')

    def test_signed_mcp_is_true_only_when_this_tabs_mcp_address_can_switch(self):
        # Only the ?token= form is routed to a grant (browser_cdp.Handler.upgrade). A chat that started before
        # ea9cadbb keeps the /cdp/<token> form, so its browser tools stay on the Test browser.
        grant = {'ok': True, 'cdp': 'ws://127.0.0.1:123/cdp-signed/approved-token', 'tab': 'tab-id',
                 'expires': 1800000000, 'mcp': True}
        port = self.server.server_port
        current = f'ws://127.0.0.1:{port}/cdp?token=test-token'
        for name, address, agy, granted, expected in (
                ('current', current, '', True, True),
                ('old form', self.url, '', True, False),
                ('old port', 'ws://127.0.0.1:1/cdp?token=test-token', '', True, False),
                ('no address', '', '', True, False),
                ('agy gives its MCP the address itself', self.url, '1', True, True),
                ('the server said no', current, '', False, False)):
            with self.subTest(name=name):
                self.result = dict(grant, mcp=granted)
                run = self.run_cli('ask-signed', 'Task', PLAYWRIGHT_MCP_CDP_ENDPOINT=address, ANTIGRAVITY_AGENT=agy)
                self.assertEqual((run.returncode, run.stderr), (0, ''))
                shown = json.loads(run.stdout)
                note = shown.pop('mcp_note', None)
                self.assertEqual(shown, dict(grant, mcp=expected))
                self.assertEqual(note is not None, granted and not expected)
                self.assertNotIn('test-token', run.stdout)

    def test_signed_wait_timeout_validation_and_redacted_errors(self):
        with mock.patch.dict(os.environ, TETHER_CDP_URL=self.url), \
                mock.patch.object(agent_browser_cli, 'resolve', return_value=(mock.Mock(), self.url, False)), \
                mock.patch.object(agent_browser_cli, 'call', side_effect=TimeoutError) as request, \
                mock.patch('builtins.print') as output:
            self.assertEqual(agent_browser_cli.main(['ask-signed', 'Task']), 1)
            self.assertEqual(request.call_args.kwargs, {'timeout': 125})
            self.assertEqual(json.loads(output.call_args.args[0]), {'ok': False, 'reason': 'timeout'})
        before = len(self.requests)
        for args in ((), ('Task', '--minutes', '61'), ('Task', '--minutes', '0'), ('',), ('Task', '--unknown')):
            run = self.run_cli('ask-signed', *args)
            self.assertEqual((run.returncode, run.stderr), (1, ''))
            self.assertEqual(json.loads(run.stdout), {'ok': False, 'reason': 'request failed'})
            self.assertNotIn('test-token', run.stdout)
        self.assertEqual(len(self.requests), before)

    def test_signed_busy_and_failed_are_json_errors(self):
        for result in ({'ok': False, 'reason': 'busy', 'error': 'End a grant first (the limit is 2).'},
                       {'ok': False, 'reason': 'failed', 'error': 'Chrome refused the tab.'},
                       {'ok': False, 'reason': 'failed'}):
            with self.subTest(result=result):
                self.result = result
                run = self.run_cli('ask-signed', 'Task')
                self.assertEqual((run.returncode, run.stderr), (1, ''))
                self.assertEqual(json.loads(run.stdout), result)
        self.result = {'ok': False, 'reason': 'failed', 'error': {'token': 'do not print'}}
        run = self.run_cli('ask-signed', 'Task')
        self.assertEqual(run.returncode, 1)
        self.assertEqual(json.loads(run.stdout), {'ok': False, 'reason': 'request failed'})


if __name__ == '__main__':
    unittest.main()

"""Focused tests for B1302: Antigravity Google account mismatch warnings and model refusals."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import io
import json
from pathlib import Path
import stat
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import agent_tabs
import antigravity_accounts as agy_accounts
import antigravity_models
import antigravity_provider
import delegate
import paths
import procinfo
import server
from test_tmux_isolation import private_tmux


FIXTURES = Path(__file__).parent / 'fixtures'
HINT_FIXTURES = FIXTURES / 'antigravity_1.5.28_hint'
STOP_FIXTURES = FIXTURES / 'antigravity_1.5.25_stop'
STARTER_MODELS_STDOUT = (FIXTURES / 'antigravity_1.5.25_models/google_starter.txt').read_text(encoding='utf-8')

STARTER_EMAIL = 'starter@example.test'
ULTRA_EMAIL = 'ultra@example.test'
STARTER_PLAN = 'Antigravity Starter Quota'
ULTRA_PLAN = 'Google AI Ultra'

STARTER_ROWS = [
    {'id': line.split('\t')[0], 'label': line.split('\t')[1]}
    for line in STARTER_MODELS_STDOUT.splitlines() if '\t' in line
]
ULTRA_ROWS = [
    {'id': 'gemini-4-neon-high', 'label': 'Gemini 4 Neon (High)'},
    {'id': 'gemini-4-neon-medium', 'label': 'Gemini 4 Neon (Medium)'},
    {'id': 'gemini-4-hydrogen-high', 'label': 'Gemini 4 Hydrogen (High)'},
]


def fake_header(email, plan=None, version='1.5.28'):
    account = f'{email} ({plan})' if plan else email
    return (
        f'\n'
        f'      ▄▀▀▄        Antigravity CLI {version}\n'
        f'     ▀▀▀▀▀▀       {account}\n'
        f'    ▀▀▀▀▀▀▀▀      Gemini 4 Neon (High)\n'
        f'   ▄▀▀    ▀▀▄     ~/workspace/project\n'
        f'  ▄▀▀      ▀▀▄\n'
    )


def fake_log(email, method='consumer'):
    return (
        'I1210 13:27:27.550597     403 keyring.go:60] keyringAuth: loaded token\n'
        f'I1210 13:27:27.550632     402 server_oauth.go:303] applyAuthResult: email={email}, authMethod={method}, quotaProject=\n'
        f'I1210 13:27:27.550645     402 server_oauth.go:316] OAuth: authenticated successfully as {email}\n'
    )


def agy_entry(pane='%1810', *, name='Starter tab', pid=4201, root=None, credential=None, sleeping=False):
    return {
        'id': pane,
        'tmux_session': '$1',
        'label': 'tether',
        'pane_name': name,
        'agent': 'antigravity',
        'thread': '11111111-1111-4111-8111-111111111111',
        'transcript': '/tmp/t.jsonl',
        'writable': True,
        'owner_pid': pid,
        'agy_root': str(root) if root is not None else None,
        'agy_credential': credential,
        'sleeping': sleeping,
    }


def claude_caller(pane='%10'):
    return {
        'id': pane,
        'tmux_session': '$1',
        'label': 'tether',
        'pane_name': 'Main',
        'agent': 'claude',
        'thread': '22222222-2222-4222-8222-222222222222',
        'transcript': '/tmp/c.jsonl',
        'writable': True,
    }


class AntigravityAccountsTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cache = self.home / 'cache'
        self.config = self.home / 'config'
        self.agy_root = self.home / '.gemini/antigravity-cli'
        self.log_dir = self.agy_root / 'log'
        self.log_dir.mkdir(parents=True)
        self.token = self.agy_root / 'antigravity-oauth-token'
        self.binary = self.home / '.local/bin/agy'
        self.binary.parent.mkdir(parents=True)
        self.binary.touch(mode=0o700)
        self.enterContext(patch.multiple(paths, HOME=self.home, CACHE=self.cache, CONFIG=self.config,
                                         ANTIGRAVITY=self.agy_root))
        self.enterContext(patch.multiple(antigravity_provider,
                                         FILE=self.cache / 'antigravity_provider.json',
                                         KEY_FILE=self.config / 'gemini-api-key'))
        self.enterContext(patch.object(antigravity_provider.shutil, 'which', return_value=None))
        self.enterContext(patch.object(antigravity_provider, 'sandbox_status',
                                       return_value={'available': True, 'mode': 'auto', 'reason': None}))
        self.enterContext(patch.multiple(antigravity_models, _jobs={}, _retry_at={}, _worker=None))
        self.fd_map = {}
        self.enterContext(patch.object(procinfo, 'resolved_fds',
                                       side_effect=lambda pid, _root=None: list(self.fd_map.get(pid, ()))))

    def set_token(self, email):
        self.token.write_text(json.dumps({'id_token_email': email, 'auth_method': 'consumer'}), encoding='utf-8')

    def write_cli_log(self, pid, filename, content):
        path = self.log_dir / filename
        path.write_text(content, encoding='utf-8')
        self.fd_map[pid] = [path, path]  # agy opens its CLI log on two fds
        return path

    def seed_model_cache(self, email_models):
        self.cache.mkdir(parents=True, exist_ok=True)
        payload = {}
        now = time.time()
        previous = self.token.read_text(encoding='utf-8') if self.token.exists() else None
        for index, (email, rows) in enumerate(email_models.items()):
            self.set_token(email)
            payload[antigravity_models.identity(None)] = {'models': rows, 'at': now - index}
        if previous is not None:
            self.token.write_text(previous, encoding='utf-8')
        else:
            self.token.unlink(missing_ok=True)
        (self.cache / 'antigravity_models.json').write_text(json.dumps(payload), encoding='utf-8')

    def test_parse_start_header_against_real_fixtures_and_truncation(self):
        self.assertEqual(
            agy_accounts.parse_start_header((HINT_FIXTURES / 'idle_auto_50.ansi').read_text(encoding='utf-8')),
            ('user@example.com', 'Google AI Ultra'),
        )
        self.assertEqual(
            agy_accounts.parse_start_header((HINT_FIXTURES / 'idle_default_120.ansi').read_text(encoding='utf-8')),
            ('user@example.com', None),
        )
        # Width 30 truncates "(Google AI Ultra)" to "(Googl": keep email, refuse to guess plan.
        self.assertEqual(
            agy_accounts.parse_start_header((HINT_FIXTURES / 'idle_auto_30.ansi').read_text(encoding='utf-8')),
            ('user@example.com', None),
        )
        self.assertEqual(
            agy_accounts.parse_start_header((STOP_FIXTURES / 'working_w120.ansi').read_text(encoding='utf-8')),
            ('user@example.com', 'Antigravity Starter Quota'),
        )
        # Width 50 truncates "(Antigravity Starter Quota)" before ')': refuse to guess plan.
        self.assertEqual(
            agy_accounts.parse_start_header((STOP_FIXTURES / 'working_w50.ansi').read_text(encoding='utf-8')),
            ('user@example.com', None),
        )
        # Quoted text without the Antigravity block logo must not match.
        self.assertIsNone(agy_accounts.parse_start_header(
            'Antigravity CLI 1.5.28\nfake@example.test (Google AI Ultra)\n'
        ))
        # Restarted agy in the same pane: the last start header wins.
        combined = fake_header(STARTER_EMAIL, STARTER_PLAN) + '\n> /exit\n' + fake_header(ULTRA_EMAIL, ULTRA_PLAN)
        self.assertEqual(agy_accounts.parse_start_header(combined), (ULTRA_EMAIL, ULTRA_PLAN))

    def test_cli_log_is_primary_channel_and_tracks_reauth_and_logout(self):
        self.set_token(ULTRA_EMAIL)
        self.write_cli_log(4201, 'cli-20261210_132727.log', fake_log(STARTER_EMAIL))
        entry = agy_entry(pid=4201, root=self.agy_root)
        # Even when the start header scrolled off screen, the open CLI log identifies the account.
        info = agy_accounts.tab_account(entry, capture=lambda _: 'plain scrollback without header')
        self.assertEqual(info, {'email': STARTER_EMAIL, 'plan': None, 'source': 'log'})

        # In-session re-auth updates the account; a stale start header with the old email never supplies a plan.
        reauth_log = (
            fake_log(STARTER_EMAIL)
            + 'I1210 13:27:46.046362    2240 server_oauth.go:263] Logging out current user\n'
            + fake_log(ULTRA_EMAIL)
        )
        self.write_cli_log(4201, 'cli-20261210_132727.log', reauth_log)
        info = agy_accounts.tab_account(entry, capture=lambda _: fake_header(STARTER_EMAIL, STARTER_PLAN))
        self.assertEqual(info, {'email': ULTRA_EMAIL, 'plan': None, 'source': 'log'})

        # Logged out in-session: returns None and does not fall back to a stale screen header.
        logout_log = fake_log(STARTER_EMAIL) + 'I1210 13:40:00.000000 100 server_oauth.go:263] Logging out current user\n'
        self.write_cli_log(4201, 'cli-20261210_132727.log', logout_log)
        self.assertIsNone(agy_accounts.tab_account(entry, capture=lambda _: fake_header(STARTER_EMAIL, STARTER_PLAN)))

        # Non-consumer authMethod in log is ignored.
        self.write_cli_log(4201, 'cli-20261210_132727.log', fake_log(STARTER_EMAIL, method='vertex'))
        self.assertIsNone(agy_accounts.tab_account(entry, capture=lambda _: fake_header(STARTER_EMAIL, STARTER_PLAN)))

    def test_same_account_produces_no_warning_and_caches_plan_without_email(self):
        self.set_token(ULTRA_EMAIL)
        self.write_cli_log(4201, 'cli-20261210_140000.log', fake_log(ULTRA_EMAIL))
        tab = agy_entry(pane='%19', name='Ultra tab', pid=4201, root=self.agy_root)
        result = agy_accounts.audit_accounts([tab], capture=lambda _: fake_header(ULTRA_EMAIL, ULTRA_PLAN))
        self.assertEqual(result['current_plan'], ULTRA_PLAN)
        self.assertEqual(result['mismatches'], [])
        self.assertIsNone(result['warning'])

        plan_file = self.cache / 'antigravity_plans.json'
        raw = plan_file.read_text(encoding='utf-8')
        self.assertNotIn(ULTRA_EMAIL, raw)
        self.assertIn(ULTRA_PLAN, raw)
        self.assertEqual(stat.S_IMODE(plan_file.stat().st_mode), 0o600)

    def test_two_accounts_warn_with_tab_name_and_both_plans_and_no_emails(self):
        self.set_token(ULTRA_EMAIL)
        self.write_cli_log(4201, 'cli-20261210_132727.log', fake_log(STARTER_EMAIL))
        self.write_cli_log(4202, 'cli-20261210_180000.log', fake_log(ULTRA_EMAIL))
        old_tab = agy_entry(pane='%1810', name='Old scratch', pid=4201, root=self.agy_root)
        new_tab = agy_entry(pane='%1811', name='Main neon', pid=4202, root=self.agy_root)
        headers = {
            '%1810': fake_header(STARTER_EMAIL, STARTER_PLAN),
            '%1811': fake_header(ULTRA_EMAIL, ULTRA_PLAN),
        }
        audit = agy_accounts.audit_accounts([old_tab, new_tab], capture=lambda item: headers[item['id']])
        warning = audit['warning']
        self.assertIsNotNone(warning)
        self.assertIn('Old scratch', warning)
        self.assertIn(STARTER_PLAN, warning)
        self.assertIn(ULTRA_PLAN, warning)
        self.assertIn('Close it, or sign it in to the same account.', warning)
        self.assertNotIn(STARTER_EMAIL, warning)
        self.assertNotIn(ULTRA_EMAIL, warning)
        self.assertNotIn('@', warning)

        # Multiple mismatched tabs collapse into one warning naming all of them.
        self.write_cli_log(4203, 'cli-20261210_133000.log', fake_log(STARTER_EMAIL))
        second_old = agy_entry(pane='%1812', name='Second old', pid=4203, root=self.agy_root)
        headers['%1812'] = fake_header(STARTER_EMAIL, STARTER_PLAN)
        multi = agy_accounts.mismatch_warning([old_tab, second_old, new_tab], capture=lambda item: headers[item['id']])
        self.assertIn('Old scratch', multi)
        self.assertIn('Second old', multi)
        self.assertIn(STARTER_PLAN, multi)
        self.assertIn(ULTRA_PLAN, multi)
        self.assertNotIn('@', multi)

    def test_unreadable_isolated_or_non_google_tabs_make_no_claim(self):
        self.set_token(ULTRA_EMAIL)
        other_root = self.home / 'isolated/.gemini/antigravity-cli'
        entries = [
            agy_entry(pane='%1', name='Unreadable', pid=9991, root=self.agy_root),
            agy_entry(pane='%2', name='Vertex tab', pid=9992, root=other_root, credential=antigravity_provider.VERTEX),
            agy_entry(pane='%3', name='Gemini key tab', pid=9993, root=self.agy_root,
                      credential=antigravity_provider.GEMINI_KEY),
            agy_entry(pane='%4', name='Sleeping tab', pid=9994, root=self.agy_root, sleeping=True),
        ]
        # Even if a non-Google/sleeping tab had a starter log, it must not trigger a warning.
        self.write_cli_log(9993, 'cli-20261210_132727.log', fake_log(STARTER_EMAIL))
        self.write_cli_log(9994, 'cli-20261210_132800.log', fake_log(STARTER_EMAIL))
        self.assertIsNone(agy_accounts.mismatch_warning(entries, capture=lambda _: ''))

        # Missing or invalid token file makes no claim.
        self.token.unlink()
        self.write_cli_log(4201, 'cli-20261210_132727.log', fake_log(STARTER_EMAIL))
        self.assertIsNone(agy_accounts.mismatch_warning(
            [agy_entry(pane='%1810', name='Old', pid=4201, root=self.agy_root)],
            capture=lambda _: fake_header(STARTER_EMAIL, STARTER_PLAN),
        ))

    def test_header_fallback_works_when_cli_log_is_unavailable(self):
        self.set_token(ULTRA_EMAIL)
        tab = agy_entry(pane='%1810', name='Fallback tab', pid=None, root=self.agy_root)
        info = agy_accounts.tab_account(tab, capture=lambda _: fake_header(STARTER_EMAIL, STARTER_PLAN))
        self.assertEqual(info, {'email': STARTER_EMAIL, 'plan': STARTER_PLAN, 'source': 'header'})
        warning = agy_accounts.mismatch_warning([tab], capture=lambda _: fake_header(STARTER_EMAIL, STARTER_PLAN))
        self.assertIn('Fallback tab', warning)
        self.assertIn(STARTER_PLAN, warning)
        self.assertNotIn('@', warning)

    def test_start_refusal_names_model_plan_listed_models_and_mismatch_warning(self):
        # Reproduce the B1302 incident: token file flipped to Starter Quota while an Ultra tab is running.
        self.seed_model_cache({ULTRA_EMAIL: ULTRA_ROWS, STARTER_EMAIL: STARTER_ROWS})
        self.set_token(STARTER_EMAIL)
        agy_accounts.remember_plan(STARTER_EMAIL, STARTER_PLAN)
        self.write_cli_log(4202, 'cli-20261210_180000.log', fake_log(ULTRA_EMAIL))
        ultra_tab = agy_entry(pane='%1811', name='Ultra work', pid=4202, root=self.agy_root)
        caller = claude_caller()
        request = {
            'session': caller['id'],
            'thread': caller['thread'],
            'agent': 'antigravity',
            'model': 'gemini-4-neon-high',
            'message': 'Run task',
        }
        with patch.object(agy_accounts, '_capture_pane', return_value=fake_header(ULTRA_EMAIL, ULTRA_PLAN)):
            with self.assertRaises(ValueError) as raised:
                delegate.validate(request, [caller, ultra_tab])
        error = str(raised.exception)
        self.assertIn('Gemini 4 Neon (High) is not in the Antigravity Starter Quota account\'s list', error)
        self.assertIn('Gemini 4 Hydrogen (High)', error)
        self.assertIn('The Antigravity tab “Ultra work” runs on another Google account', error)
        self.assertIn(ULTRA_PLAN, error)
        self.assertIn(STARTER_PLAN, error)
        self.assertNotIn(STARTER_EMAIL, error)
        self.assertNotIn(ULTRA_EMAIL, error)
        self.assertNotIn('@', error)

    def test_plan_usage_endpoint_surfaces_warning_without_emails(self):
        self.set_token(ULTRA_EMAIL)
        self.write_cli_log(4201, 'cli-20261210_132727.log', fake_log(STARTER_EMAIL))
        old_tab = agy_entry(pane='%1810', name='Legacy agy', pid=4201, root=self.agy_root)
        agy_accounts.remember_plan(ULTRA_EMAIL, ULTRA_PLAN)

        def call(method, body=None):
            raw = json.dumps(body).encode() if body is not None else b''
            handler = server.Handler.__new__(server.Handler)
            handler.path = antigravity_provider.PATH
            handler.command = method
            handler.client_address = ('127.0.0.1', 12345)
            handler.headers = {
                'Host': 'tether.test', 'Origin': 'http://tether.test', 'X-Codex-Mobile': '1',
                'Cookie': f'{server.auth.COOKIE}={server.auth.session_value("test-token")}',
                'Content-Length': str(len(raw)),
            }
            handler.rfile = io.BytesIO(raw)
            handler.respond = Mock()
            with (patch.multiple(server.auth, MODE='token', TAILSCALE=False),
                  patch.object(server.auth, 'token', return_value='test-token'),
                  patch.object(server, 'current_sessions', return_value=[old_tab]),
                  patch.object(agy_accounts, '_capture_pane', return_value=fake_header(STARTER_EMAIL, STARTER_PLAN)),
                  patch.object(antigravity_models, 'warm')):
                getattr(handler, f'do_{method}')()
            return handler.respond.call_args.args[:2]

        status, payload = call('GET')
        self.assertEqual(status, 200)
        warning = payload.get('account_warning')
        self.assertIsNotNone(warning)
        self.assertIn('Legacy agy', warning)
        self.assertIn(STARTER_PLAN, warning)
        self.assertIn(ULTRA_PLAN, warning)
        self.assertNotIn(STARTER_EMAIL, json.dumps(payload))
        self.assertNotIn(ULTRA_EMAIL, json.dumps(payload))

        # POST keeps the warning in the updated provider payload.
        status, posted = call('POST', {'provider': 'google'})
        self.assertEqual(status, 200)
        self.assertEqual(posted.get('account_warning'), warning)

        # Once the token matches the running tab, the warning disappears.
        self.set_token(STARTER_EMAIL)
        status, clean = call('GET')
        self.assertEqual(status, 200)
        self.assertNotIn('account_warning', clean)

    def test_agent_tab_start_includes_warning_on_google_signin_mismatch(self):
        self.seed_model_cache({ULTRA_EMAIL: ULTRA_ROWS})
        self.set_token(ULTRA_EMAIL)
        agy_accounts.remember_plan(ULTRA_EMAIL, ULTRA_PLAN)
        self.write_cli_log(4201, 'cli-20261210_132727.log', fake_log(STARTER_EMAIL))
        old_tab = agy_entry(pane='%1810', name='Old starter', pid=4201, root=self.agy_root)
        caller = claude_caller()
        handler = Mock()
        handler.headers = {'X-Tether-Hook': 'hook-secret'}
        handler.client_address = ('127.0.0.1', 12345)
        run = Mock(return_value=subprocess.CompletedProcess([], 0, fake_header(STARTER_EMAIL, STARTER_PLAN), ''))
        body = {'action': 'start', 'session': caller['id'], 'agent': 'antigravity',
                'model': 'gemini-4-neon-high', 'message': 'Do work'}
        with (patch.object(agent_tabs.auth, 'session_value', return_value='hook-secret'),
              patch.object(agent_tabs.caller_pane, 'gate', return_value=True),
              patch.object(agent_tabs, '_start_problem', return_value=None),
              patch.object(agent_tabs.groups, 'group_of_pane', return_value=('$1', None)),
              patch.object(agent_tabs.delegate, 'start', return_value=('%99', 'Do work'))):
            agent_tabs.serve(handler, body, sessions=lambda: [caller, old_tab], folder=lambda _: str(self.home),
                             snapshot=lambda _: {}, last_reply=lambda _: '', run=run,
                             lock=Mock(__enter__=Mock(), __exit__=Mock(return_value=False)),
                             status=lambda _: {'state': 'Idle'}, send=Mock(), timeline=Mock())
        status, reply = handler.respond.call_args.args[:2]
        self.assertEqual(status, 201)
        self.assertIn('Old starter', reply.get('warning', ''))
        self.assertIn(STARTER_PLAN, reply.get('warning', ''))
        self.assertIn(ULTRA_PLAN, reply.get('warning', ''))
        self.assertNotIn('@', json.dumps(reply))

    def test_large_cli_log_reads_tail_reauth_and_launch_check_names_flip(self):
        # Log larger than 1 MB still picks up late re-auth from the tail.
        padding = ('I1210 14:00:00.000000 100 quota_manager.go:69] doRefreshQuota: starting reload\n') * 16000
        self.write_cli_log(4201, 'cli-20261210_132727.log', fake_log(STARTER_EMAIL) + padding + fake_log(ULTRA_EMAIL))
        self.set_token(ULTRA_EMAIL)
        entry = agy_entry(pane='%1810', name='Long running', pid=4201, root=self.agy_root)
        info = agy_accounts.tab_account(entry, capture=lambda _: '')
        self.assertEqual(info, {'email': ULTRA_EMAIL, 'plan': None, 'source': 'log'})

        # Sign-in flipped between validate() and start(): _check_launch_model names the plan, list and mismatch.
        self.seed_model_cache({ULTRA_EMAIL: ULTRA_ROWS, STARTER_EMAIL: STARTER_ROWS})
        self.set_token(STARTER_EMAIL)
        agy_accounts.remember_plan(STARTER_EMAIL, STARTER_PLAN)
        agy_accounts.remember_plan(ULTRA_EMAIL, ULTRA_PLAN)
        with self.assertRaises(ValueError) as raised:
            delegate._check_launch_model('antigravity', 'gemini-4-neon-high', None, entries=[entry])
        error = str(raised.exception)
        self.assertIn('sign-in changed', error)
        self.assertIn('Gemini 4 Neon (High)', error)
        self.assertIn(STARTER_PLAN, error)
        self.assertIn('Gemini 4 Hydrogen (High)', error)
        self.assertIn('Long running', error)
        self.assertIn(ULTRA_PLAN, error)
        self.assertNotIn('@', error)


class AntigravityAccountsLiveTmuxTests(unittest.TestCase):
    def test_real_proc_fd_and_tmux_header_fallback_in_private_tmux(self):
        import sys
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root = home / '.gemini/antigravity-cli'
        log_dir = root / 'log'
        log_dir.mkdir(parents=True)
        log_file = log_dir / 'cli-20261210_132727.log'
        log_file.write_text(fake_log(STARTER_EMAIL), encoding='utf-8')
        (root / 'antigravity-oauth-token').write_text(
            json.dumps({'id_token_email': ULTRA_EMAIL, 'auth_method': 'consumer'}), encoding='utf-8'
        )
        script = home / 'fake_agy.py'
        script.write_text(
            'import sys, time\n'
            'handle = open(sys.argv[1], "r", encoding="utf-8")\n'
            f'print({fake_header(STARTER_EMAIL, STARTER_PLAN)!r}, flush=True)\n'
            'time.sleep(30)\n',
            encoding='utf-8',
        )
        with patch.multiple(paths, HOME=home, CACHE=home / 'cache', ANTIGRAVITY=root):
            agy_accounts.remember_plan(ULTRA_EMAIL, ULTRA_PLAN)
            tmux = private_tmux(self, 'b1302-')
            pane = tmux.tmux('new-session', '-d', '-x', '120', '-y', '30', '-P', '-F', '#{pane_id}',
                             sys.executable, str(script), str(log_file)).stdout.strip()
            pid = int(tmux.tmux('display-message', '-p', '-t', pane, '#{pane_pid}').stdout.strip())
            deadline = time.monotonic() + 5
            screen = ''
            while time.monotonic() < deadline:
                screen = tmux.tmux('capture-pane', '-p', '-t', pane).stdout
                if STARTER_PLAN in screen and log_file in set(procinfo.resolved_fds(pid, Path(procinfo.ROOT))):
                    break
                time.sleep(0.05)
            entry = agy_entry(pane=pane, name='Old starter', pid=pid, root=root)
            info = agy_accounts.tab_account(entry, run=tmux.run)
            self.assertEqual(info, {'email': STARTER_EMAIL, 'plan': STARTER_PLAN, 'source': 'log'})
            fallback = agy_accounts.tab_account(dict(entry, owner_pid=None), run=tmux.run)
            self.assertEqual(fallback, {'email': STARTER_EMAIL, 'plan': STARTER_PLAN, 'source': 'header'})
            warning = agy_accounts.mismatch_warning([entry], run=tmux.run)
            self.assertIn('Old starter', warning)
            self.assertIn(STARTER_PLAN, warning)
            self.assertIn(ULTRA_PLAN, warning)
            self.assertNotIn('@', warning)


if __name__ == '__main__':
    unittest.main()

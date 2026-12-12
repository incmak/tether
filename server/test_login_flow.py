import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import base64
from contextlib import redirect_stderr
from functools import partial
from importlib import import_module
import io
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import tempfile
from threading import Event, Thread
import unittest
from unittest.mock import Mock, patch

import login_flow as login
import saved_accounts
import server

FIXTURES = Path(__file__).parent / 'test_fixtures/login'
CCSWAP_ERROR = 'ccswap stopped with exit status 1. Run "ccswap list" on the server to see why.'


class LoginTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(folder)
        for key, folder in (('CACHE', 'cache'), ('HOME', 'live'), ('CLAUDE', 'live/.claude'), ('CODEX', 'live/.codex')):
            self.enterContext(patch.object(login.paths, key, self.root / folder))
        self.enterContext(patch.dict(os.environ, CLAUDE_CONFIG_DIR='', CODEX_HOME=''))
        self.binary = self.enterContext(patch.object(saved_accounts, 'binary', return_value=None))
        self.enterContext(patch.object(saved_accounts, '_snapshot', None))
        self.runner = login.LoginRunner(save=partial(saved_accounts.add_from_home, run=self.ccswap))
        self.screen = (FIXTURES / 'claude.txt').read_text()
        self.dead = '0:'
        self.calls = []
        self.saved = {}
        self.saves = []
        self.save_failure = None
        self.failed_output = {'stderr': 'skip this\n\x1b[31mpermission denied sk-ant-secret\x1b[0m\n'}
        self.before_save = None
        self.before_listing = None
        self.enterContext(patch.object(login.threading, 'Thread'))
        self.run = self.enterContext(patch.object(login.subprocess, 'run', side_effect=self.tmux))

    def ccswap(self, argv, **kwargs):
        self.assertEqual(argv[0], '/fake/ccswap')
        self.assertEqual(kwargs['stdin'], subprocess.DEVNULL)
        self.saves.append((argv[1:], kwargs))
        if argv[-2:] == ['list', '--json']:
            if self.before_listing:
                self.before_listing()
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.saved))
        self.assertEqual(kwargs['timeout'], 60)
        if len(self.saves) == 1 and self.before_save:
            self.before_save()
        if len(self.saves) == self.save_failure:
            return subprocess.CompletedProcess(argv, 1, **self.failed_output)
        return subprocess.CompletedProcess(argv, 0, '')

    def write_account(self, agent, home, email):
        home = Path(home)
        home.mkdir(parents=True, exist_ok=True)
        if agent == 'claude':
            (home / '.claude.json').write_text(json.dumps({'oauthAccount': {'emailAddress': email}}))
            credentials = login.paths.CLAUDE if home == login.paths.HOME else home
            credentials.mkdir(exist_ok=True)
            (credentials / '.credentials.json').write_text(json.dumps({'claudeAiOauth': {
                'subscriptionType': 'max', 'rateLimitTier': 'default_claude_max_5x'}}))
            return {'email': email, 'plan': 'Max 5x'}
        claims = {'email': email, 'https://api.openai.com/auth': {'chatgpt_plan_type': 'pro'}}
        encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')
        (home / 'auth.json').write_text(json.dumps({'tokens': {'id_token': f'header.{encoded}.signature'}}))
        return {'email': email, 'plan': 'Pro'}

    def add_flow(self, agent):
        self.binary.return_value = '/fake/ccswap'
        self.dead = '0:'
        flow = self.start(agent)
        self.dead = '1:0'
        return flow, Path(flow['home'])

    def assert_save_calls(self, agent, home, commands):
        prefix = ['codex'] if agent == 'codex' else []
        expected = [prefix + command for command in commands if command != ['list', '--json']]
        if commands and commands[-1] == ['list', '--json']:
            expected.append(['list', '--json'])
        self.assertEqual([argv for argv, _ in self.saves], expected)
        if commands:
            self.assertEqual(self.saves[0][1]['env'][saved_accounts.LOGIN_HOME_ENV[agent]], str(home))
            self.assertTrue(all('env' not in kwargs for _, kwargs in self.saves[1:]))
        self.assertFalse(home.exists())

    def tmux(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        self.assertEqual(argv[1:5], ['-L', self.runner.socket, '-f', '/dev/null'])
        cmd = argv[5]
        output = '$1' if cmd == 'new-session' else self.screen if cmd == 'capture-pane' else self.dead if cmd == 'display-message' else ''
        return subprocess.CompletedProcess(argv, 0, stdout=output)

    def test_fixture_screens(self):
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                parsed = login.parse_screen(agent, '\x1b[32m' + (FIXTURES / (agent + '.txt')).read_text() + '\x1b[0m')
                self.assertTrue(parsed['url'].startswith('https://'))
                self.assertEqual(parsed['user_code'], 'ABCD-1234' if agent == 'codex' else None)
        self.assertIsNone(login.parse_screen('codex', 'token: secret\n1234-5678-not-a-code')['user_code'])
        self.assertEqual(login.parse_screen('codex', '2. Enter this one-time code after you are signed in (expires in 15 minutes)\n   K7QX-P2MZ9')['user_code'], 'K7QX-P2MZ9')
        self.assertEqual(login.parse_screen('codex', '2. Enter this one-time\n code (expires in 15\n minutes)\n   ABCD-1234')['user_code'], 'ABCD-1234')

    def test_private_home_screens(self):
        # B642 runs sign-in with an empty CODEX_HOME / CLAUDE_CONFIG_DIR. Codex 0.172 then prints a PATH-alias warning first.
        codex = login.parse_screen('codex', (FIXTURES / 'codex_0.172_private_home.txt').read_text())
        self.assertEqual(codex, {'url': 'https://auth.openai.com/codex/device', 'user_code': 'WXYZ-K7QX9'})
        claude = login.parse_screen('claude', (FIXTURES / 'claude_2.1.335_private_home.txt').read_text())
        self.assertTrue(claude['url'].startswith('https://claude.ai/oauth/authorize?code=true&'))
        self.assertTrue(claude['url'].endswith('&state=FIXTURE'))

    def test_claude_cli_2_1_link_on_claude_com(self):
        # Claude Code 2.1.316 prints its sign-in link on claude.com. Tether waited for a link forever.
        screen = "Opening browser to sign in\u2026\nIf the browser didn't open, visit: https://claude.com/cai/oauth/authorize?code=true&state=x\nPaste code here if prompted >"
        self.assertEqual(login.parse_screen('claude', screen)['url'], 'https://claude.com/cai/oauth/authorize?code=true&state=x')
        self.assertIsNone(login.parse_screen('claude', 'https://claude.com.evil.test/x')['url'])

    def test_wrapped_url_keeps_every_character(self):
        url = 'https://claude.com/cai/oauth/authorize?code=true&state=' + 'x' * 450
        screen = '\n'.join(url[i:i + 50] for i in range(0, len(url), 50)) + '\n\nPaste code here if prompted >'
        self.assertEqual(login.parse_screen('claude', screen)['url'], url)

    def test_failed_code_reports_failure_and_closes_its_session(self):
        flow = self.start()
        self.runner.code('claude', 'not-a-real-code')
        self.screen += '\nInvalid code. Please try again.\nPaste code here if prompted >'
        self.runner.update('claude', flow)
        self.assertEqual(self.runner.state('claude')['phase'], 'failed')
        self.assertIsNone(flow['session'])
        self.assertIn('failed', self.runner.state('claude')['message'].lower())

    def test_vendor_hosts_and_url_validation(self):
        for agent, hosts in login.HOSTS.items():
            for host in hosts:
                self.assertEqual(login.parse_screen(agent, f'https://{host}/login')['url'], f'https://{host}/login')
        for url in ('javascript:alert(1)', 'https://evil.test/', 'https://claude.ai.evil.test', 'https://claude.ai@evil.test',
                    'https://evil@claude.ai/', 'https://claude.ai:1234/', 'https://claude.ai:bad/', 'https://auth.openai.com/codex'):
            self.assertIsNone(login.parse_screen('claude', url)['url'], url)
        self.assertIsNone(login.parse_screen('codex', 'https://claude.ai/oauth')['url'])

    def test_commands_and_validation(self):
        for method in ('claudeai', 'console', 'sso'):
            self.assertEqual(login.command('claude', method, 'a@example.com'), ['claude', 'auth', 'login', '--' + method, '--email', 'a@example.com'])
        self.assertEqual(login.command('codex'), ['codex', 'login', '--device-auth'])
        for args in ((None,), ([],), ('shell',), ('claude', '--evil'), ('claude', 'sso', 'a\nb'), ('codex', 'sso')):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.runner.start(*args)
        self.assertFalse(self.calls)
        for code in ('', ' ', None, 123, 'a\nb', 'a\rb', 'a\x00b', 'a\x1bb', 'a\x7fb', 'a\x85b', 'a' * 2001):
            with self.subTest(code=repr(code)), self.assertRaises(ValueError):
                self.runner.code('claude', code)
        self.assertFalse(self.calls)
        self.assertEqual(login.plain('a' * 2000, 2000, 'Code'), 'a' * 2000)

    def start(self, agent='claude'):
        self.runner.start(agent)
        flow = self.runner.flows[agent]
        self.runner.update(agent, flow)
        return flow

    def test_only_owned_session_receives_literal_code_and_cancel(self):
        flow = self.start()
        self.assertEqual(self.runner.state('claude')['phase'], 'waiting_code')
        self.runner.code('claude', 'value; $(literal)')
        sends = [argv for argv, _ in self.calls if argv[5] == 'send-keys']
        self.assertEqual([argv[6:] for argv in sends], [['-t', '$1:0.0', '-l', '--', 'value; $(literal)'], ['-t', '$1:0.0', 'Enter']])
        self.assertNotIn('value;', repr(flow))
        self.assertNotIn('value;', repr(self.runner.state('claude')))
        self.assertEqual(self.runner.state('claude')['phase'], 'waiting_browser')
        self.runner.cancel('claude')
        self.assertIsNone(flow['session'])
        self.assertEqual(self.calls[-1][0][5:], ['kill-session', '-t', '$1'])
        with self.assertRaises(ValueError):
            self.runner.code('claude', 'another')
        self.assertEqual(self.runner.cancel('codex')['phase'], 'idle')

    def test_no_code_for_codex_or_before_link(self):
        self.screen = 'Starting…'
        self.start()
        with self.assertRaises(ValueError):
            self.runner.code('claude', 'valid')
        self.runner.start('codex')
        with self.assertRaises(ValueError):
            self.runner.code('codex', 'valid')
        self.assertFalse(any(argv[5] == 'send-keys' for argv, _ in self.calls))

    def test_code_requires_a_fresh_url_and_empty_prompt(self):
        for fixture in ('claude.txt', 'claude_2.1.335_private_home.txt'):
            good = (FIXTURES / fixture).read_text().rstrip()
            for changed in (good.replace('Paste code here if prompted >', 'Enter credentials >'),
                            'Paste code here if prompted >',
                            good + '\n❯ ready',
                            good + ' existing draft'):
                with self.subTest(fixture=fixture, changed=changed):
                    self.screen = good
                    self.start()
                    try:
                        self.assertEqual(self.runner.state('claude')['phase'], 'waiting_code')
                        self.screen = changed
                        with self.assertRaisesRegex(ValueError, r'^The login session is not waiting for a code\.$'):
                            self.runner.code('claude', 'fixture-code')
                        state = self.runner.state('claude')
                        self.assertEqual(state['phase'], 'waiting_browser')
                        self.assertEqual(state['message'], 'Waiting for the CLI sign-in link…')
                    finally:
                        self.runner.cancel('claude')
        self.assertFalse(any(argv[5] == 'send-keys' for argv, _ in self.calls))
        self.assertTrue(all('-S' not in argv for argv, _ in self.calls if argv[5] == 'capture-pane'))

    def test_duplicate_start_does_not_kill_any_session(self):
        self.start()
        with self.assertRaises(ValueError):
            self.runner.start('claude')
        self.assertFalse(any(argv[5] == 'kill-session' for argv, _ in self.calls))
        self.assertEqual(self.calls[0][0][5:11], ['new-session', '-d', '-P', '-F', '#{session_id}', '-s'])
        self.assertIn('remain-on-exit', self.calls[0][0][-1])

    def test_success_requires_zero_exit_then_reads_account(self):
        flow = self.start()
        self.screen += '\nSuccessfully logged in\naccess_token: secret'
        account = {'email': 'new@example.com', 'plan': 'Pro'}
        with patch.object(login.accounts, 'claude', return_value=account) as read:
            self.runner.update('claude', flow)
            read.assert_not_called()
            self.dead = '1:0'
            self.runner.update('claude', flow)
            read.assert_called_once_with()
        self.assertEqual(self.runner.state('claude'), dict(login.empty('done', 'Signed in.'), account=account))
        self.assertIsNone(flow['session'])

    def test_failure_and_timeout_cleanup(self):
        for dead in ('1:1', '0:'):
            with self.subTest(dead=dead):
                self.dead = '0:'
                flow = self.start()
                self.dead = dead
                if dead == '0:':
                    flow['deadline'] = 0
                self.runner.update('claude', flow)
                self.assertEqual(self.runner.state('claude')['phase'], 'failed')
                self.assertIsNone(flow['session'])
                self.assertEqual(self.calls[-1][0][5:], ['kill-session', '-t', '$1'])

    def test_cancel_missing_session_allows_a_new_login(self):
        self.start()
        self.run.return_value = subprocess.CompletedProcess([], 1, stdout='', stderr="can't find session: $1")
        self.run.side_effect = None
        self.assertEqual(self.runner.cancel('claude')['phase'], 'idle')
        self.run.side_effect = self.tmux
        self.assertEqual(self.runner.start('claude')['phase'], 'waiting_browser')

    def test_watcher_cleans_up_without_state_polling(self):
        flow = self.start()
        flow['deadline'] = 0
        self.runner.watch('claude', flow)
        self.assertIsNone(flow['session'])
        self.assertEqual(self.runner.state('claude')['phase'], 'failed')

    def test_tmux_errors_do_not_leak_output_or_code(self):
        self.start()
        self.run.side_effect = subprocess.CalledProcessError(1, ['secret-code'], output='access_token=secret')
        with self.assertRaisesRegex(RuntimeError, '^Could not reach the login session.$'):
            self.runner.code('claude', 'secret-code')

    def test_add_mode_always_isolates_cli_and_pins_codex_to_file(self):
        for agent, method, email, cli in (
            ('claude', None, None, ['claude', 'auth', 'login', '--claudeai']),
            ('claude', 'sso', 'a@example.com', ['claude', 'auth', 'login', '--sso', '--email', 'a@example.com']),
            ('codex', None, None, ['codex', 'login', '--device-auth', '-c', 'cli_auth_credentials_store="file"']),
        ):
            for mode in (None, 'add'):
                with self.subTest(agent=agent, method=method, mode=mode):
                    self.assert_private_cli(agent, method, email, cli, mode)

    def assert_private_cli(self, agent, method, email, cli, mode):
        self.binary.return_value = '/fake/ccswap'
        self.runner.start(agent, method, email, mode)
        home = Path(self.runner.flows[agent]['home'])
        self.assertEqual(home.parent, self.root / 'cache/login-homes')
        self.assertTrue(home.name.startswith(f'login-{os.getpid()}-'))
        for path in (home, home.parent):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
        process = shlex.split(self.calls[-1][0][-1].split(' && exec ', 1)[1])
        self.assertEqual(process, ['env', 'BROWSER=true', f'{saved_accounts.LOGIN_HOME_ENV[agent]}={home}', *cli])
        self.runner.cancel(agent)
        self.assertFalse(home.exists())

    def test_explicit_add_refuses_missing_ccswap_and_rejects_other_modes(self):
        for agent in saved_accounts.AGENTS:
            with self.subTest(agent=agent):
                with self.assertRaisesRegex(ValueError, r'^ccswap is not installed on the server any more\. Reload Plan usage\.$'):
                    self.runner.start(agent, mode='add')
                for mode in ('', 'live', [], False, 1):
                    with self.assertRaisesRegex(ValueError, r'^Select a sign-in mode\.$'):
                        self.runner.start(agent, mode=mode)
        self.assertFalse(self.calls)
        self.assertFalse(self.runner.flows)
        self.assertFalse((self.root / 'cache/login-homes').exists())

    def test_console_refused_only_in_add_mode_and_legacy_cli_is_unchanged(self):
        self.binary.return_value = '/fake/ccswap'
        with self.assertRaisesRegex(ValueError, '^Anthropic Console sign-in makes an API key. Use Add with a token or API key instead[.]$'):
            self.runner.start('claude', 'console')
        self.assertFalse(self.calls)
        self.binary.return_value = None
        for agent, method, command in (('claude', 'console', 'claude auth login --console'),
                                       ('codex', None, 'codex login --device-auth')):
            self.runner.start(agent, method)
            self.assertEqual(self.calls[-1][0][-1].split(' && exec ', 1)[1], 'env BROWSER=true ' + command)
            self.assertIsNone(self.runner.flows[agent]['home'])
        self.assertFalse((self.root / 'cache/login-homes').exists())

    def test_add_keeps_live_login_and_refreshes_an_existing_saved_account(self):
        for agent in saved_accounts.AGENTS:
            live = login.paths.HOME if agent == 'claude' else login.paths.CODEX
            self.write_account(agent, live, 'live@example.com')
            for email, already_saved in (('new@example.com', False), ('saved@example.com', True)):
                with self.subTest(agent=agent, already_saved=already_saved):
                    self.saves.clear()
                    self.saved = {agent: {'accounts': [{'number': 1, 'email': email}]}} if already_saved else {}
                    flow, home = self.add_flow(agent)
                    account = self.write_account(agent, home, email)
                    self.runner.watch(agent, flow)
                    message = f'Added {email}. live@example.com is still in use. Press Use to switch to it.'
                    self.assertEqual(self.runner.state(agent), dict(login.empty('done', message), account=account))
                    self.assertEqual(getattr(login.accounts, agent)()['email'], 'live@example.com')
                    self.assert_save_calls(agent, home, [['add'], ['add'], ['list', '--json']])
                    self.assertEqual(saved_accounts.snapshot()[agent] != [], already_saved)
                    self.assertEqual(saved_accounts.switched_at(agent), 0)

    def test_first_account_is_activated_by_email_and_resets_usage(self):
        import claude_probe
        import live_usage
        for agent in saved_accounts.AGENTS:
            with self.subTest(agent=agent), patch.object(claude_probe, '_usage', {'at': 90}), \
                    patch.object(live_usage, '_cache', {'old': True}):
                self.saves.clear()
                flow, home = self.add_flow(agent)
                account = self.write_account(agent, home, 'first@example.com')
                self.runner.watch(agent, flow)
                self.assertEqual(self.runner.state(agent), dict(login.empty('done', 'Signed in as first@example.com.'), account=account))
                self.assert_save_calls(agent, home, [['add'], ['switch', 'first@example.com'], ['list', '--json']])
                self.assertGreater(saved_accounts.switched_at(agent), 0)
                self.assertEqual(claude_probe._usage['at'], 0 if agent == 'claude' else 90)
                self.assertEqual(live_usage._cache, {} if agent == 'codex' else {'old': True})

    def test_overridden_profile_supplies_live_identity_and_preserves_the_login(self):
        for agent in saved_accounts.AGENTS:
            with self.subTest(agent=agent):
                self.saves.clear()
                default = login.paths.HOME if agent == 'claude' else login.paths.CODEX
                self.write_account(agent, default, 'default@example.com')
                custom = self.root / (agent + '-profile')
                live = self.write_account(agent, custom, 'custom@example.com')
                with patch.dict(os.environ, {saved_accounts.LOGIN_HOME_ENV[agent]: str(custom)}):
                    flow, home = self.add_flow(agent)
                    new = self.write_account(agent, home, 'new@example.com')
                    self.runner.watch(agent, flow)
                    self.assertEqual(login.accounts.summary()[agent], live)
                self.assertEqual(self.runner.state(agent), dict(login.empty('done',
                    'Added new@example.com. custom@example.com is still in use. Press Use to switch to it.'), account=new))
                self.assert_save_calls(agent, home, [['add'], ['add'], ['list', '--json']])

    def test_unknown_live_identity_never_allows_a_switch_or_live_add(self):
        for agent, folder, filename in (
            ('claude', login.paths.HOME, '.claude.json'),
            ('claude', login.paths.CLAUDE, '.credentials.json'),
            ('claude', login.paths.CLAUDE, '.config.json'),
            ('codex', login.paths.CODEX, 'auth.json'),
        ):
            for configured in (False, True):
                with self.subTest(agent=agent, file=filename, configured=configured):
                    self.saves.clear()
                    custom = self.root / 'custom'
                    host = custom if configured else folder
                    host.mkdir(parents=True, exist_ok=True)
                    evidence = host / filename
                    evidence.write_text('unreadable identity')
                    try:
                        with patch.dict(os.environ, {saved_accounts.LOGIN_HOME_ENV[agent]: str(custom) if configured else ''}):
                            flow, home = self.add_flow(agent)
                            account = self.write_account(agent, home, 'new@example.com')
                            self.runner.watch(agent, flow)
                        self.assertEqual(self.runner.state(agent), dict(login.empty('done',
                            'Saved new@example.com. Press Use to switch to it.'), account=account))
                        self.assert_save_calls(agent, home, [['add'], ['list', '--json']])
                        self.assertEqual(evidence.read_text(), 'unreadable identity')
                        self.assertEqual(saved_accounts.switched_at(agent), 0)
                    finally:
                        evidence.unlink()

    def test_codex_unknown_credentials_store_skips_live_add_and_switch(self):
        live = self.root / 'codex-profile'
        live.mkdir()
        config = live / 'config.toml'
        for value in ('"keyring"', '"auto"', '"other"', 'false', '['):
            for stale_file in (False, True):
                with self.subTest(value=value, stale_file=stale_file):
                    self.saves.clear()
                    config.write_text(f'cli_auth_credentials_store = {value}\n')
                    if stale_file:
                        self.write_account('codex', live, 'stale@example.com')
                    else:
                        (live / 'auth.json').unlink(missing_ok=True)
                    with patch.dict(os.environ, CODEX_HOME=str(live)):
                        self.assertFalse(login.accounts.live_login_empty('codex'))
                        flow, home = self.add_flow('codex')
                        account = self.write_account('codex', home, 'new@example.com')
                        self.runner.watch('codex', flow)
                    self.assertEqual(self.runner.state('codex'), dict(login.empty('done',
                        'Saved new@example.com. Press Use to switch to it.'), account=account))
                    self.assert_save_calls('codex', home, [['add'], ['list', '--json']])
                    self.assertEqual(saved_accounts.switched_at('codex'), 0)

    def test_codex_only_empty_file_store_allows_auto_activation(self):
        live = login.paths.CODEX
        live.mkdir(parents=True)
        config = live / 'config.toml'
        for content in (b'', b'cli_auth_credentials_store = "file"\n', b'\xff'):
            with self.subTest(content=content):
                config.write_bytes(content)
                self.assertEqual(login.accounts.live_login_empty('codex'), content != b'\xff')
        config.unlink()
        config.mkdir()
        self.assertFalse(login.accounts.live_login_empty('codex'))

    def test_add_failure_messages_and_cleanup(self):
        for agent in saved_accounts.AGENTS:
            for failure, live, calls, phase, message in (
                ('missing', True, [], 'failed', 'The sign-in did not leave a login Tether can save. Nothing changed.'),
                (1, True, [['add']], 'failed', f'Could not save new@example.com: {CCSWAP_ERROR} Nothing changed.'),
                (2, True, [['add'], ['add'], ['list', '--json']], 'done',
                 f'Saved new@example.com. Could not refresh the saved copy of old@example.com: {CCSWAP_ERROR}'),
                (2, False, [['add'], ['switch', 'new@example.com'], ['list', '--json']], 'done',
                 f'Saved new@example.com. Could not make it the active account: {CCSWAP_ERROR} Press Use to switch to it.'),
            ):
                with self.subTest(agent=agent, failure=failure, live=live):
                    self.saves.clear()
                    self.save_failure = failure
                    live_home = login.paths.HOME if agent == 'claude' else login.paths.CODEX
                    if live:
                        self.write_account(agent, live_home, 'old@example.com')
                    else:
                        (live_home / ('.claude.json' if agent == 'claude' else 'auth.json')).unlink()
                        if agent == 'claude':
                            (login.paths.CLAUDE / '.credentials.json').unlink()
                    flow, home = self.add_flow(agent)
                    account = self.write_account(agent, home, '' if failure == 'missing' else 'new@example.com')
                    self.runner.watch(agent, flow)
                    self.assertEqual(self.runner.state(agent), dict(login.empty(phase, message), account=account if phase == 'done' else None))
                    self.assert_save_calls(agent, home, calls)
                    self.assertEqual(saved_accounts.switched_at(agent), 0)

    def test_private_home_cleanup_on_cli_failure_timeout_and_start_failure(self):
        for agent in saved_accounts.AGENTS:
            for dead, deadline in (('1:1', None), ('0:', 0)):
                flow, home = self.add_flow(agent)
                self.dead = dead
                if deadline is not None:
                    flow['deadline'] = deadline
                self.runner.watch(agent, flow)
                self.assertFalse(home.exists())
                self.assertEqual(self.runner.state(agent)['phase'], 'failed')
            with patch.object(self.runner, 'tmux', return_value='invalid'), self.assertRaisesRegex(RuntimeError, 'Could not create'):
                self.runner.start(agent)
            self.assertFalse(list(home.parent.iterdir()))

    def test_watcher_start_failure_kills_session_removes_home_and_forgets_flow(self):
        self.binary.return_value = '/fake/ccswap'
        login.threading.Thread.return_value.start.side_effect = OSError('thread limit')
        for agent in saved_accounts.AGENTS:
            with self.subTest(agent=agent):
                with self.assertRaisesRegex(RuntimeError, r'^Could not start the login watcher\.$'):
                    self.runner.start(agent)
                self.assertEqual(self.calls[-1][0][5:], ['kill-session', '-t', '$1'])
                self.assertFalse(list((self.root / 'cache/login-homes').iterdir()))
                self.assertEqual(self.runner.state(agent), login.empty())

    def test_startup_keeps_home_when_cleanup_fails(self):
        self.binary.return_value = '/fake/ccswap'
        login.threading.Thread.return_value.start.side_effect = OSError('thread limit')
        start_message = 'Could not start sign-in. Clean up, then try again.'
        for agent, fail_tmux in (('claude', True), ('codex', False)):
            with self.subTest(agent=agent):
                def tmux(*args, **kwargs):
                    if fail_tmux and args[0] == 'new-session':
                        raise RuntimeError('Could not reach the login session.')
                    return '$1' if args[0] == 'new-session' else ''

                with patch.object(self.runner, 'tmux', side_effect=tmux) as mocked_tmux, \
                        patch.object(login.shutil, 'rmtree', side_effect=PermissionError):
                    with self.assertRaises(RuntimeError):
                        self.runner.start(agent)
                    mocked_tmux.assert_called_with('kill-session', '-t',
                        '=tether-login-' + agent if fail_tmux else '$1', missing_ok=True)
                    flow = self.runner.flows[agent]
                    self.assertIsNone(flow['session'])
                    home = Path(flow['home'])
                    self.assertTrue(home.is_dir())
                    state = self.runner.state(agent)
                    self.assertEqual((state['phase'], state['message'], state['cleanup']), ('failed', start_message, True))
                    self.assertTrue(self.runner.cancel(agent)['cleanup'])
                    self.assertEqual(flow['home'], str(home))
                self.assertEqual(self.runner.cancel(agent), login.empty('idle', 'Cleaned up.'))
                self.assertFalse(home.exists())

    def test_startup_keeps_session_target_when_stop_fails(self):
        # A failed kill-session must not drop the target: Clean up retries the stop, then the delete.
        self.binary.return_value = '/fake/ccswap'
        login.threading.Thread.return_value.start.side_effect = OSError('thread limit')
        for agent, fail_new in (('claude', True), ('codex', False)):
            with self.subTest(agent=agent):
                kills = []

                def tmux(*args, **kwargs):
                    if args[0] == 'new-session':
                        if fail_new:
                            raise RuntimeError('Could not reach the login session.')
                        return '$1'
                    if args[0] == 'kill-session':
                        kills.append(args[2])
                        if len(kills) == 1:
                            raise RuntimeError('Could not reach the login session.')
                    return ''

                target = '=tether-login-' + agent if fail_new else '$1'
                with patch.object(self.runner, 'tmux', side_effect=tmux):
                    with self.assertRaisesRegex(RuntimeError, 'Clean up, then try again'):
                        self.runner.start(agent)
                    flow = self.runner.flows[agent]
                    home = Path(flow['home'])
                    self.assertEqual(flow['session'], target)
                    self.assertTrue(home.is_dir())
                    self.assertTrue(self.runner.state(agent)['cleanup'])
                    with self.assertRaisesRegex(ValueError, 'Try Clean up again'):
                        self.runner.start(agent)
                    self.assertEqual(self.runner.cancel(agent), login.empty('idle', 'Cleaned up.'))
                self.assertEqual(kills, [target, target])
                self.assertIsNone(flow['session'])
                self.assertFalse(home.exists())

    def test_code_request_never_revives_a_failed_flow(self):
        # A failed start keeps its tmux target for Clean up. /login/code must not read it, send keys, or move it to saving.
        self.binary.return_value = '/fake/ccswap'
        login.threading.Thread.return_value.start.side_effect = OSError('thread limit')
        for dead in ('0:', '1:0'):
            with self.subTest(dead=dead):
                calls, kills = [], []

                def tmux(*args, **kwargs):
                    calls.append(args[0])
                    if args[0] == 'new-session':
                        return '$1'
                    if args[0] == 'kill-session':
                        kills.append(args[2])
                        if len(kills) == 1:
                            raise RuntimeError('Could not reach the login session.')
                    return dead if args[0] == 'display-message' else self.screen if args[0] == 'capture-pane' else ''

                with patch.object(self.runner, 'tmux', side_effect=tmux):
                    with self.assertRaises(RuntimeError):
                        self.runner.start('claude')
                    calls.clear()
                    with self.assertRaisesRegex(ValueError, 'not waiting for a code'):
                        self.runner.code('claude', 'fixture-code')
                    self.assertEqual(calls, [])
                    self.assertEqual(self.runner.state('claude')['phase'], 'failed')
                    self.assertEqual(self.runner.cancel('claude'), login.empty('idle', 'Cleaned up.'))

    def test_failed_stop_without_private_folder_shows_cleanup(self):
        # No ccswap: no folder. A held tmux target alone must still offer Clean up, and Clean up must stop it.
        for agent in saved_accounts.AGENTS:
            with self.subTest(agent=agent):
                flow = self.start(agent)
                self.assertIsNone(flow['home'])
                with patch.object(self.runner, 'tmux', side_effect=RuntimeError('Could not reach the login session.')):
                    self.runner.watch(agent, flow)
                self.assertTrue(flow['session'])
                state = self.runner.state(agent)
                self.assertEqual((state['phase'], state['cleanup']), ('failed', True))
                with self.assertRaisesRegex(ValueError, 'Try Clean up again'):
                    self.runner.start(agent)
                self.assertFalse(self.runner.cancel(agent)['cleanup'])
                self.assertIsNone(flow['session'])

    def test_sweep_only_removes_abandoned_pid_owned_folders(self):
        _, owned = self.add_flow('claude')
        parent = self.root / 'cache/login-homes'
        live, dead, denied = (os.getpid() + i for i in (1, 2, 3))
        stale = parent / f'login-{os.getpid()}-stale'
        alive = parent / f'login-{live}-live'
        orphan = parent / f'login-{dead}-dead'
        private = parent / f'login-{denied}-denied'
        unknown = parent / 'login-no-pid'
        link = parent / f'login-{os.getpid()}-link'
        for path in (stale, alive, orphan, private, unknown):
            path.mkdir()
        link.symlink_to(unknown, target_is_directory=True)

        def probe(pid, sig):
            self.assertEqual(sig, 0)
            if pid == dead:
                raise ProcessLookupError
            if pid == denied:
                raise PermissionError
            self.assertEqual(pid, live)

        relative_cache = Path(os.path.relpath(login.paths.CACHE))
        with patch.object(login.paths, 'CACHE', relative_cache), patch.object(login.os, 'kill', side_effect=probe):
            self.runner.sweep()
        self.assertEqual(set(parent.iterdir()), {owned, alive, private, unknown, link})

    def test_importing_login_flow_and_terminal_input_does_not_remove_any_homes(self):
        parent = self.root / 'cache/login-homes'
        for name in (f'login-{os.getpid()}-stale', 'unrelated'):
            (parent / name).mkdir(parents=True)
        before = set(parent.iterdir())
        for name in ('login_flow', 'terminal_input'):
            with self.subTest(module=name), patch.dict(sys.modules):
                sys.modules.pop(name, None)
                sys.modules.pop('login_flow', None)
                import_module(name)
                self.assertEqual(set(parent.iterdir()), before)

    def test_state_and_busy_writes_while_save_is_blocked(self):
        for agent in saved_accounts.AGENTS:
            for stage, command_count in (('add', 1), ('list', 3)):
                with self.subTest(agent=agent, stage=stage):
                    self.assert_busy_writes(agent, stage, command_count)

    def assert_busy_writes(self, agent, stage, command_count):
        self.saves.clear()
        started, release = Event(), Event()

        def block():
            started.set()
            self.assertTrue(release.wait(5))

        self.before_save = block if stage == 'add' else None
        self.before_listing = block if stage == 'list' else None
        flow, home = self.add_flow(agent)
        self.write_account(agent, home, 'new@example.com')
        watcher = Thread(target=self.runner.watch, args=(agent, flow), daemon=True)
        watcher.start()
        try:
            self.assertTrue(started.wait(5))
            self.assertEqual(self.calls[-1][0][5], 'kill-session')
            self.assertEqual(self.runner.state(agent), login.empty('saving', 'Saving the account…'))
            self.assertEqual(self.runner.cancel(agent)['phase'], 'saving')
            self.assertEqual(flow['home'], str(home))
            self.assertTrue(home.is_dir())
            with self.assertRaisesRegex(ValueError, 'Tether is saving a new account'):
                self.runner.start(agent)
            with self.assertRaisesRegex(ValueError, 'Tether is saving a new account'):
                saved_accounts.switch(agent, 1, run=self.ccswap)
            if agent == 'claude':
                with self.assertRaisesRegex(ValueError, 'Tether is saving a new account'):
                    saved_accounts.add_token(agent, 'x' * 20, run=self.ccswap)
            self.assertEqual(len(self.saves), command_count)
        finally:
            release.set()
            watcher.join(5)
        self.assertFalse(watcher.is_alive())
        self.assertEqual(self.runner.state(agent)['phase'], 'done')
        self.assertFalse(home.exists())

    def test_cancel_retries_cleanup_when_deletion_fails_after_save(self):
        for agent, phase in (('claude', 'done'), ('codex', 'failed')):
            with self.subTest(agent=agent, phase=phase):
                flow, home = self.add_flow(agent)
                self.assertIs(self.runner.state(agent)['cleanup'], False)  # running: the UI offers Cancel
                result = (phase, 'Save result.', {'email': 'new@example.com', 'plan': None} if phase == 'done' else None)
                self.runner.save = Mock(return_value=result)
                with patch.object(login.shutil, 'rmtree', side_effect=PermissionError) as remove:
                    self.runner.watch(agent, flow)
                    remove.assert_called_once_with(str(home))
                    self.assertEqual(self.runner.state(agent), dict(login.empty(phase,
                        'Save result. Clean up to finish.'), account=result[2], cleanup=True))
                    with self.assertRaisesRegex(ValueError, r'^Tether could not delete the last sign-in folder\. Try Clean up again\.$'):
                        self.runner.start(agent)
                    self.assertEqual(remove.call_count, 2)
                    self.assertTrue(self.runner.cancel(agent)['cleanup'])
                    self.assertEqual(remove.call_count, 3)
                self.runner.save.assert_called_once_with(agent, str(home))
                self.assertEqual(flow['home'], str(home))
                self.assertTrue(home.exists())
                if agent == 'claude':
                    self.assertEqual(self.runner.cancel(agent), login.empty('idle', 'Cleaned up.'))
                else:
                    self.assertEqual(self.runner.start(agent)['phase'], 'waiting_browser')
                self.assertFalse(home.exists())
                self.assertIsNone(flow['home'])

    def test_ccswap_failure_does_not_echo_credentials_to_login_state(self):
        for agent, failure, channel, credential in (
            ('codex', 1, 'stderr', 'rt_' + 'aZ0_-q' * 8),
            ('codex', 2, 'stdout', 'eyJfixture.header.signature'),
            ('claude', 1, 'stdout', 'sk-ant-fixture'),
        ):
            with self.subTest(agent=agent, step=failure, channel=channel):
                self.saves.clear()
                self.save_failure = failure
                self.failed_output = {channel: f'ccswap warning\nError: Failed to read credentials for current account {credential}'}
                flow, home = self.add_flow(agent)
                self.write_account(agent, home, 'new@example.com')
                self.runner.watch(agent, flow)
                message = self.runner.state(agent)['message']
                self.assertIn(CCSWAP_ERROR, message)
                self.assertNotIn(credential, message)
                self.assertFalse(home.exists())

    def test_watcher_saves_when_code_request_observes_exit_first(self):
        flow, home = self.add_flow('claude')
        self.write_account('claude', home, 'new@example.com')
        with self.assertRaisesRegex(ValueError, 'The login session is not waiting for a code'):
            self.runner.code('claude', 'fixture-code')
        self.assertEqual(self.runner.state('claude')['phase'], 'saving')
        self.assertIsNone(flow['session'])
        self.assertFalse(self.saves)
        self.runner.watch('claude', flow)
        self.assertEqual(self.runner.state('claude')['phase'], 'done')
        self.assert_save_calls('claude', home, [['add'], ['switch', 'new@example.com'], ['list', '--json']])

    def test_unexpected_save_error_ends_saving_and_allows_a_new_sign_in(self):
        # Any error type must end `saving`; otherwise start() refuses until the server restarts.
        for error in (KeyError('email'), TypeError('bad shape')):
            with self.subTest(error=type(error).__name__):
                flow, _home = self.add_flow('codex')
                self.runner.save = Mock(side_effect=error)
                self.runner.watch('codex', flow)
                state = self.runner.state('codex')
                self.assertEqual(state['phase'], 'failed')
                self.assertNotIn(str(error), state['message'])
                self.assertEqual(self.runner.start('codex')['phase'], 'waiting_browser')
                self.runner.cancel('codex')


class LoginRouteTests(unittest.TestCase):
    def handler(self, action, body):
        handler = server.Handler.__new__(server.Handler)
        handler.path = '/mobile/api/login/' + action
        raw = json.dumps(body).encode()
        handler.headers = {'Content-Length': str(len(raw)), 'Origin': 'http://localhost', 'Host': 'localhost', 'X-Codex-Mobile': '1'}
        handler.rfile = io.BytesIO(raw)
        handler.deny = Mock(return_value=False)
        handler.respond = Mock()
        return handler

    def test_post_allowlist_dispatch_and_validation_messages(self):
        for action in ('start', 'code', 'cancel'):
            with self.subTest(action=action), patch.object(login.runner, action, return_value=login.empty()) as method:
                handler = self.handler(action, {'agent': 'claude', 'code': 'example'})
                handler.do_POST()
                method.assert_called_once()
                handler.respond.assert_called_once_with(200, login.empty())
            with patch.object(login.runner, action, side_effect=ValueError('Specific login error.')):
                handler = self.handler(action, {'agent': 'claude'})
                handler.do_POST()
                handler.respond.assert_called_once_with(400, {'error': 'Specific login error.'})

    def test_post_start_passes_mode_and_refuses_explicit_add_without_ccswap(self):
        with patch.object(login.runner, 'start', return_value=login.empty()) as start:
            handler = self.handler('start', {'agent': 'claude', 'method': 'sso', 'email': 'a@example.com', 'mode': 'add'})
            handler.do_POST()
            start.assert_called_once_with('claude', 'sso', 'a@example.com', 'add')
        with patch.object(saved_accounts, 'binary', return_value=None), patch.object(login.runner, 'tmux') as tmux:
            handler = self.handler('start', {'agent': 'codex', 'mode': 'add'})
            handler.do_POST()
            handler.respond.assert_called_once_with(400, {'error': 'ccswap is not installed on the server any more. Reload Plan usage.'})
            tmux.assert_not_called()

    def test_routes_require_auth_and_same_origin(self):
        for action in ('start', 'code', 'cancel'):
            with patch.object(login.runner, action) as method:
                handler = self.handler(action, {'agent': 'codex'})
                handler.headers['Origin'] = 'http://evil.test'
                handler.do_POST()
                handler.respond.assert_called_once_with(403, {'error': 'Reload the page and try again.'})
                handler = self.handler(action, {'agent': 'codex'})
                handler.deny.return_value = True
                handler.do_POST()
                method.assert_not_called()

    def test_state_and_bad_agent(self):
        handler = self.handler('state?agent=codex', {})
        handler.do_GET()
        handler.respond.assert_called_once_with(200, login.empty())
        handler = self.handler('state?agent=shell', {})
        handler.do_GET()
        handler.respond.assert_called_once_with(400, {'error': 'Select Claude or Codex.'})

    def test_account_reads_are_passive_and_refresh_requires_a_protected_post(self):
        cached = {'available': True, 'claude': [], 'codex': []}
        with patch.object(server.saved_accounts, 'snapshot', return_value=cached) as snapshot, patch.object(server.saved_accounts, 'listing', return_value=cached) as listing:
            handler = self.handler('state', {})
            handler.path = '/mobile/api/accounts'
            handler.do_GET()
            snapshot.assert_called_once_with()
            listing.assert_not_called()
            handler.respond.assert_called_once_with(200, cached)
            handler = self.handler('state', {})
            handler.path = '/mobile/api/accounts/refresh'
            handler.do_POST()
            listing.assert_called_once_with()
            handler.respond.assert_called_once_with(200, cached)
            for missing in ('Origin', 'X-Codex-Mobile'):
                listing.reset_mock()
                handler = self.handler('state', {})
                handler.path = '/mobile/api/accounts/refresh'
                handler.headers.pop(missing)
                handler.do_POST()
                listing.assert_not_called()
                handler.respond.assert_called_once_with(403, {'error': 'Reload the page and try again.'})

    def test_passive_usage_requests_cached_reports(self):
        # The 60 s rail poll never waits: it serves saved replies and starts a background check at most every 10 min.
        with patch.object(server, 'usage_summary', return_value={}) as summary:
            handler = self.handler('state', {})
            handler.path = '/mobile/api/usage'
            handler.do_GET()
            summary.assert_called_once_with(live_age=600, wait=False)

    def test_refresh_usage_waits_for_a_live_check(self):
        with patch.object(server, 'usage_summary', return_value={}) as summary:
            handler = self.handler('state', {})
            handler.path = '/mobile/api/usage?live=1'
            handler.do_GET()
            summary.assert_called_once_with(live_age=30, wait=True)

    def test_add_token_route_and_write_guards(self):
        token = 'fixture-token-not-a-secret'
        body = {'agent': 'claude', 'token': token, 'email': 'a@example.com'}
        snapshot = {'available': True, 'claude': [], 'codex': []}

        def request():
            handler = self.handler('state', body)
            handler.path = '/mobile/api/accounts/add-token'
            return handler

        with patch.object(saved_accounts, 'add_token', return_value=snapshot) as add:
            handler = request()
            handler.deny.return_value = True
            handler.do_POST()
            handler.deny.assert_called_once_with()
            for header in ('Origin', 'X-Codex-Mobile'):
                handler = request()
                handler.headers.pop(header)
                handler.do_POST()
                handler.respond.assert_called_once_with(403, {'error': 'Reload the page and try again.'})
            add.assert_not_called()
            handler = request()
            handler.do_POST()
            add.assert_called_once_with('claude', token, 'a@example.com')
            handler.respond.assert_called_once_with(200, snapshot)
            add.side_effect = ValueError('Paste the whole token or API key.')
            handler = request()
            handler.do_POST()
            handler.respond.assert_called_once_with(400, {'error': 'Paste the whole token or API key.'})

    def test_add_token_route_keeps_an_echoed_token_out_of_error_response_and_log(self):
        token = 'fixture-token-not-a-secret'
        handler = self.handler('state', {'agent': 'claude', 'token': token})
        handler.path = '/mobile/api/accounts/add-token'
        errors = io.StringIO()

        def run(argv, **kwargs):
            self.assertIsNone(server.send_timing.header())
            if argv[-2:] == ['list', '--json']:
                return subprocess.CompletedProcess(argv, 1, '', f'list failed: {token}')
            self.assertEqual(kwargs['input'], token + '\n')
            return subprocess.CompletedProcess(argv, 0, token)

        add = partial(saved_accounts.add_token, run=run)
        with patch.object(saved_accounts, 'binary', return_value='/fake/ccswap'), \
                patch.object(saved_accounts, 'add_token', add), redirect_stderr(errors):
            handler.do_POST()
        handler.respond.assert_called_once_with(503, {'error': f'ccswap list failed: {CCSWAP_ERROR}', 'draft': False})
        self.assertNotIn(token, errors.getvalue())


if __name__ == '__main__':
    unittest.main()

"""The /login menu in a narrow pane, the sign-in link screen, and saved accounts from ccswap (with a fake runner)."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from threading import Event, Thread
import unittest
from unittest.mock import Mock, patch

import saved_accounts
import terminal_input

CCSWAP_ERROR = 'ccswap stopped with exit status 1. Run "ccswap list" on the server to see why.'

LOGIN_MENU = '''
 Select login method:

 ❯ 1. Claude account
      with
      subscription ·
      Pro, Max, Team,
      or Enterprise
   2. Anthropic
      Console account
      · API usage
      billing
   3. 3rd-party
      platform ·
      Amazon Bedrock,
      Microsoft
      Foundry, Google
      Vertex AI

 Esc to cancel
'''

URL = ('https://claude.com/cai/oauth/authorize?code=true&client_id=9d1c250a-e61b-44d9-88e'
       'd-5944d1962f5e&response_type=code&redirect_uri=https%3A%2F%2Fplatform.claude.com%'
       '2Foauth%2Fcode%2Fcallback&scope=org%3Acreate_api_key&state=i6Gm09FKik_3i')
SIGN_IN = f'''
  Browser didn't open? Use the url below to sign in
  (Copied to tmux buffer · select the URL manually if paste fails)

{URL[:86]}
{URL[86:172]}
{URL[172:]}

  Hold Shift (Option in iTerm2, Fn in Terminal.app) while selecting to use
  your terminal's native copy


  Paste code here if prompted >

  Esc to cancel
'''


def seen(entry, screen):
    terminal_input._attention_seen.clear()
    terminal_input.attention(entry, screen, False, now=0)
    return terminal_input.attention(entry, screen, False, now=10)


class LoginScreens(unittest.TestCase):
    def test_wrapped_menu_with_middle_dot_is_a_menu(self):
        found = seen({'id': '%91', 'agent': 'claude'}, LOGIN_MENU)
        self.assertEqual(found['reason'], 'menu')
        self.assertFalse(found['menu_verified'])
        self.assertNotIn('options', found)

    def test_spinner_below_a_sent_numbered_message_is_still_chat(self):
        screen = ' ❯ 1. Do what is compliant\n\n· Thinking…\n'
        self.assertFalse(terminal_input.cursor_in_menu(screen.splitlines(), '❯'))

    def test_sign_in_screen_gives_the_whole_url(self):
        found = seen({'id': '%92', 'agent': 'claude'}, SIGN_IN)
        self.assertEqual(found['reason'], 'prompt')
        self.assertEqual(found['login'], {'url': URL, 'code': True})

    def test_other_links_are_not_sign_in(self):
        self.assertIsNone(terminal_input.login_link(['https://example.com/oauth/x', '', 'Esc to cancel']))


class SavedAccounts(unittest.TestCase):
    DATA = {'claude': {'accounts': [
        {'number': 1, 'email': 'a@x', 'organizationName': 'A', 'active': True, 'usageStatus': 'ok', 'usage': {'sevenDay': {'pct': 21.0, 'resetsAt': '2026-11-06T13:30:00Z'}}},
        {'number': 2, 'email': 'b@x', 'organizationName': 'B', 'active': False, 'usageStatus': 'ok', 'usage': {'fiveHour': {'pct': 0.0}, 'sevenDay': {'pct': 99.0}}}]},
        'codex': {'accounts': [{'number': 1, 'email': 'a@x', 'planType': 'pro', 'active': True}]}}

    def runner(self, calls, code=0):
        def run(command, **_):
            calls.append(command[1:])
            return subprocess.CompletedProcess(command, code if command[-2:] != ['list', '--json'] else 0, json.dumps(self.DATA), 'boom')
        return run

    def setUp(self):
        self.enterContext(patch.object(saved_accounts, 'binary', return_value='/fake/ccswap'))
        self.enterContext(patch.object(saved_accounts, '_snapshot', None))
        # A switch records its time in the cache folder: keep it out of the real one.
        self.enterContext(patch.object(saved_accounts.paths, 'CACHE', Path(self.enterContext(tempfile.TemporaryDirectory()))))

    def test_listing_keeps_usage_only(self):
        out = saved_accounts.listing(self.runner([]))
        self.assertEqual(out['claude'][1]['windows'], [{'label': '5h', 'percent': 0.0, 'resets_at': None}, {'label': '7d', 'percent': 99.0, 'resets_at': None}])
        self.assertEqual(out['codex'][0]['plan'], 'pro')

    def test_snapshot_uses_current_ccswap_availability(self):
        cached = saved_accounts.listing(self.runner([]))
        self.assertEqual(saved_accounts.snapshot(), cached)
        with patch.object(saved_accounts, 'binary', return_value=None):
            self.assertEqual(saved_accounts.snapshot(), {'available': False, 'claude': [], 'codex': []})
            saved_accounts.listing(self.runner([]))
        self.assertEqual(saved_accounts.snapshot(), {'available': True, 'claude': [], 'codex': []})

    def test_switch_runs_the_right_command(self):
        calls = []
        saved_accounts.switch('claude', 2, self.runner(calls))
        self.assertIn(['switch', '2'], calls)
        calls.clear()
        saved_accounts.switch('codex', 1, self.runner(calls))
        self.assertIn(['codex', 'switch', '1'], calls)

    def test_switch_rejects_unknown_and_bad_input(self):
        for agent, number in (('claude', 7), ('claude', '2'), ('claude', True), ('gemini', 1)):
            with self.assertRaises(ValueError):
                saved_accounts.switch(agent, number, self.runner([]))

    def test_switch_failure_reports_the_reason(self):
        def run(command, **_):
            if command[-2:] == ['list', '--json']:
                return subprocess.CompletedProcess(command, 0, json.dumps(self.DATA))
            return subprocess.CompletedProcess(command, 1, '', '\x1b[31mError: Codex login changed; retry\x1b[0m\n')

        with self.assertRaisesRegex(ValueError, '^Could not switch: Error: Codex login changed; retry$'):
            saved_accounts.switch('codex', 1, run)

    def test_only_anchored_ccswap_044_errors_are_returned(self):
        keyring_error = ('Codex is configured to use the OS keyring. Set cli_auth_credentials_store = "file" in '
                         "/profiles/codex/config.toml, log in with 'codex login', then retry.")
        session_error = ('This shell is inside a ccswap run session profile (CLAUDE_CONFIG_DIR points at it). '
                         'Mutating accounts here would operate on the wrong live store — unset CLAUDE_CONFIG_DIR or run from a normal shell.')
        collision = ("'test@example.com' already exists as an OAuth account (slot 2); cannot add it as an API-key account. "
                     'Pass a distinct --email.')
        cases = [(line, 'Error: ' + line) for line in (
            'No active Claude account found. Please log in first.', keyring_error,
            'No credentials found for current account', 'Failed to read credentials for current account',
            'Token cannot be empty', 'Invalid email format: test@local', collision,
        )]
        cases.append((session_error, session_error))
        cases.extend((line, CCSWAP_ERROR) for line in (
            'Token cannot be empty some-extra-text', 'before Token cannot be empty',
            'Invalid email format: test@local secret', 'Invalid email format: sk-ant-fixture@example.com',
            'Invalid email format: eyJfixture@example.com', 'Invalid email format: ' + 'a' * 32 + '@example.com',
            'Invalid email format: ' + 'a.' * 100 + '@example.com',
            keyring_error.replace('/profiles/codex', '/unexpected/path'), collision + ' extra',
        ))
        with patch.dict(os.environ, CODEX_HOME='/profiles/codex'):
            for line, expected in cases:
                with self.subTest(line=line):
                    output = f'ignore this\n\x1b[31mError: {line}\x1b[0m\n \n'
                    result = subprocess.CompletedProcess([], 1, '', output)
                    self.assertEqual(saved_accounts.error_detail(result, None), expected)

    def test_list_switch_and_add_token_errors_do_not_echo_credentials(self):
        for action, channel, credential in (
            ('list', 'stderr', 'rt_' + 'aZ0_-q' * 8),
            ('switch', 'stdout', 'eyJfixture.header.signature'),
            ('add-token', 'stderr', 'sk-ant-fixture-credential'),
        ):
            def run(command, **_):
                if command[-2:] == ['list', '--json'] and action != 'list':
                    return subprocess.CompletedProcess(command, 0, json.dumps(self.DATA))
                return subprocess.CompletedProcess(command, 1, **{channel: credential})

            with self.subTest(action=action):
                if action == 'list':
                    with self.assertRaises(RuntimeError) as caught:
                        saved_accounts.listing(run)
                    self.assertEqual(str(caught.exception), f'ccswap list failed: {CCSWAP_ERROR}')
                elif action == 'switch':
                    with self.assertRaises(ValueError) as caught:
                        saved_accounts.switch('codex', 1, run)
                    self.assertEqual(str(caught.exception), f'Could not switch: {CCSWAP_ERROR}')
                else:
                    with self.assertRaises(ValueError) as caught:
                        saved_accounts.add_token('claude', credential, run=run)
                    self.assertEqual(str(caught.exception), f'Could not save the token: {CCSWAP_ERROR}')
                self.assertNotIn(credential, str(caught.exception))

    def test_older_list_cannot_replace_a_newer_published_snapshot(self):
        started, release = Event(), Event()
        results = []

        def run_old(command, **_):
            started.set()
            self.assertTrue(release.wait(5))
            return subprocess.CompletedProcess(command, 0, '{}')

        older = Thread(target=lambda: results.append(saved_accounts.listing(run_old)), daemon=True)
        older.start()
        try:
            self.assertTrue(started.wait(5))
            newer = saved_accounts.listing(self.runner([]))
        finally:
            release.set()
            older.join(5)
        self.assertFalse(older.is_alive())
        self.assertEqual(results, [{'available': True, 'claude': [], 'codex': []}])
        self.assertIs(saved_accounts.snapshot(), newer)

    def test_add_token_sends_only_on_stdin_and_returns_one_snapshot(self):
        for token, email in (('sk-ant-oat-fixture-only', None), ('a' * 4096, 'a@example.com')):
            with self.subTest(email=email):
                calls = []

                def run(argv, **kwargs):
                    calls.append(argv[1:])
                    self.assertNotIn(token, ' '.join(argv))
                    if argv[-2:] == ['list', '--json']:
                        self.assertNotIn('input', kwargs)
                        data = {'claude': {'accounts': [{'number': 1, 'email': email, 'organizationName': token}]}}
                        return subprocess.CompletedProcess(argv, 0, json.dumps(data))
                    self.assertEqual(kwargs['input'], token + '\n')
                    self.assertNotIn('stdin', kwargs)
                    self.assertEqual(kwargs['timeout'], 60)
                    return subprocess.CompletedProcess(argv, 0, token, token)

                result = saved_accounts.add_token('claude', token, email, run)
                self.assertIs(result, saved_accounts.snapshot())
                self.assertNotIn(token, json.dumps(result))
                self.assertEqual(calls, [['add-token', '-'] + (['--email', email] if email else []), ['list', '--json']])

    def test_add_token_rejects_unknown_errors_and_still_redacts_allowlisted_text(self):
        token = 'fixture-opaque-credential'
        line = f'\x1b[31m{token} sk-ant-sample {token} sk-ant-oat-sample\x1b[0m ' + 'x' * 220
        for stderr in ('\nignored\n' + line + '\n\n', ' \n'):
            with self.subTest(stderr=bool(stderr.strip())):
                run = Mock(return_value=subprocess.CompletedProcess([], 1, line, stderr))
                with self.assertRaises(ValueError) as caught:
                    saved_accounts.add_token('claude', token, run=run)
                self.assertEqual(str(caught.exception), f'Could not save the token: {CCSWAP_ERROR}')
                run.assert_called_once()

        run = Mock(side_effect=subprocess.TimeoutExpired('ccswap', 60, stderr=line.encode()))
        with self.assertRaisesRegex(ValueError, r'Could not save the token: ccswap timed out') as caught:
            saved_accounts.add_token('claude', token, run=run)
        self.assertNotIn(token, str(caught.exception))

        email = 'fixture-opaque-credential@example.com'
        collision = (f"'{email}' already exists as an OAuth account (slot 2); cannot add it as an API-key account. "
                     'Pass a distinct --email.')
        run = Mock(return_value=subprocess.CompletedProcess([], 1, '', collision))
        with self.assertRaisesRegex(ValueError, r"'\[token\]@example.com' already exists") as caught:
            saved_accounts.add_token('claude', token, run=run)
        self.assertNotIn(token, str(caught.exception))

    def test_add_token_rejects_invalid_input_without_running_ccswap(self):
        run = Mock()
        for token in (None, 42, '', 'x' * 19, 'x' * 4097, 'x' * 20 + ' ', 'x' * 20 + '\n',
                      'x' * 20 + '\x00', 'x' * 20 + '\u200b', 'x' * 20 + '\u00a0'):
            with self.assertRaisesRegex(ValueError, '^Paste the whole token or API key[.]$'):
                saved_accounts.add_token('claude', token, run=run)
        token = 'fixture-opaque-credential'
        for email in (12, 'without-at', 'two@@example.com', 'a\x00@example.com', 'a' * 320 + '@b', token + '@b'):
            with self.assertRaisesRegex(ValueError, '^Email must contain'):
                saved_accounts.add_token('claude', token, email, run)
        with self.assertRaisesRegex(ValueError, 'only be added for Claude'):
            saved_accounts.add_token('codex', token, run=run)
        run.assert_not_called()


class CcswapTestIsolation(unittest.TestCase):
    def test_isolation_ignores_path_home_fallback_and_binary_override(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for folder in (root / 'bin', root / '.local/bin'):
            folder.mkdir(parents=True)
            tool = folder / 'ccswap'
            tool.touch(mode=0o700)
        with patch.object(saved_accounts.paths, 'HOME', root), patch.dict(os.environ, PATH=str(root / 'bin')):
            self.assertEqual(shutil.which('ccswap'), str(root / 'bin/ccswap'))
            self.assertIsNone(saved_accounts.binary())
            with patch.dict(os.environ, PATH=''):
                self.assertIsNone(saved_accounts.binary())
            with patch.dict(os.environ, MOBILE_TMUX_CCSWAP=str(root / 'bin/ccswap')):
                self.assertIsNone(saved_accounts.binary())


class LoginRegressions(unittest.TestCase):
    def test_codex_device_login_without_a_key_hint_has_a_copyable_code(self):
        screen = ('Sign in with ChatGPT using device authorization:\n'
                  '1. Open this link in your browser\nhttps://auth.openai.com/codex/device\n'
                  '2. Enter this one-time code\nABCD-1234\nWaiting for authorization…')
        found = seen({'id': '%fixture-device', 'agent': 'codex'}, screen)
        self.assertEqual(found['login'], {'url': 'https://auth.openai.com/codex/device', 'code': False, 'user_code': 'ABCD-1234'})

    def test_long_login_screen_keeps_url_above_last_thirty_rows(self):
        found = seen({'id': '%fixture-tall', 'agent': 'claude'}, SIGN_IN.replace('  Paste code', '\n' * 35 + '  Paste code'))
        self.assertEqual(found['login']['url'], URL)

    def test_login_link_rejects_userinfo_and_bad_ports(self):
        for url in ('https://evil@claude.com/oauth/authorize', 'https://claude.com:bad/oauth/authorize',
                    'https://claude.com:1234/oauth/authorize', 'https://claude.com.evil.test/oauth/authorize'):
            with self.subTest(url=url):
                self.assertIsNone(terminal_input.login_link([url, 'Paste code here if prompted >']))

    def test_old_login_url_does_not_hide_the_current_input(self):
        self.assertNotIn('login', seen({'id': '%fixture-old', 'agent': 'claude'}, SIGN_IN + '\n❯ ready\nEsc to cancel'))

    def test_passive_account_snapshot_never_runs_ccswap(self):
        from unittest.mock import patch
        with patch.object(saved_accounts, '_snapshot', None), patch.object(saved_accounts.subprocess, 'run', side_effect=AssertionError('passive command')):
            self.assertEqual(saved_accounts.snapshot()['claude'], [])

    def test_native_code_is_bound_to_login_and_preserves_drafts(self):
        from unittest.mock import patch
        calls = []
        def run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, SIGN_IN)
        entry = {'id': '%fixture', 'agent': 'claude'}
        with patch.object(terminal_input, 'verify'):
            terminal_input.type_text(entry, '-literal-code', enter=True, login_url=URL, run=run)
            self.assertEqual([call[1:] for call in calls if call[1] == 'send-keys'],
                             [['send-keys', '-t', '%fixture', '-l', '--', '-literal-code',
                               ';', 'send-keys', '-t', '%fixture', 'Enter']])
            for screen in ('❯ existing draft', SIGN_IN.replace('prompted >', 'prompted > existing'),
                           SIGN_IN + '\n' + SIGN_IN.replace('prompted >', 'prompted > existing')):
                calls.clear()
                with patch.object(terminal_input, 'capture', return_value=screen), self.assertRaises(RuntimeError):
                    terminal_input.type_text(entry, 'code', enter=True, login_url=URL, run=run)
                self.assertEqual(calls, [])

    def test_resized_login_recovers_the_latest_link_without_reading_history_at_a_normal_prompt(self):
        from unittest.mock import Mock
        entry = {'id': '%clipped', 'agent': 'claude'}
        current = 'rest-of-a-clipped-link\nPaste code here if prompted >'
        history = 'https://claude.com/cai/oauth/authorize?state=old\n\n' + SIGN_IN
        run = Mock(return_value=subprocess.CompletedProcess([], 0, history))
        recovered = terminal_input.login_capture(entry, current, run)
        terminal_input._attention_seen.clear()
        terminal_input.attention(entry, current, False, now=0, login_screen=recovered)
        found = terminal_input.attention(entry, current, False, now=10, login_screen=recovered)
        self.assertEqual(found['login']['url'], URL)
        self.assertIn('-J', run.call_args.args[0])
        run.reset_mock()
        self.assertEqual(terminal_input.login_capture(entry, '❯ existing draft', run), '❯ existing draft')
        run.assert_not_called()

    def test_native_login_reports_only_explicit_outcomes(self):
        entry = {'id': '%outcome', 'agent': 'claude', 'process_start': 1, 'thread': 'one'}
        self.assertIsNone(terminal_input.login_progress(entry, SIGN_IN, now=0))
        result = terminal_input.login_progress(entry, 'Login successful. Press Enter to continue.', now=1)
        self.assertEqual(result, {'phase': 'done', 'message': 'Signed in.'})
        self.assertIsNone(terminal_input.login_progress(dict(entry, thread='two'), '❯ ', now=2))
        entry['id'] = '%failure'
        terminal_input.login_progress(entry, SIGN_IN, now=0)
        result = terminal_input.login_progress(entry, 'Authentication failed. Try again.', now=1)
        self.assertEqual(result['phase'], 'failed')
        entry['id'] = '%closed'
        terminal_input.login_progress(entry, SIGN_IN, now=0)
        result = terminal_input.login_progress(entry, '❯ ', now=1)
        self.assertEqual(result['phase'], 'unknown')
        self.assertNotIn(URL, repr(terminal_input._login_progress))


if __name__ == '__main__':
    unittest.main()

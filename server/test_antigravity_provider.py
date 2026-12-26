import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from contextlib import closing
from datetime import datetime, timezone
from functools import partial
import io
import json
import os
from pathlib import Path
import select
import shlex
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

import agents
from agy_test_screens import with_draft
import agy_vertex
import antigravity
import antigravity_provider as provider
import server
import terminal_input
from test_agy_working import BUSY_FIXTURES, capture
from test_gemini_proxy import wait_for_port_to_close


FAKE_KEY = 'fake-key-for-antigravity-tests'
SECOND_KEY = 'second-fake-key-for-tests-only'
RECEIPTS = Path(__file__).parent / 'fixtures' / 'antigravity_1.5.21'
VERTEX_SCREENS = RECEIPTS.with_name('antigravity_1.5.25_vertex')


def varint(number):
    encoded = bytearray()
    while number >= 128:
        encoded.append((number & 127) | 128)
        number >>= 7
    return bytes(encoded) + bytes([number])


def proto_field(number, value):
    if isinstance(value, int):
        return varint(number << 3) + varint(value)
    return varint((number << 3) | 2) + varint(len(value)) + value


class AntigravityProviderTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.key = self.folder / 'config test' / 'gemini-api-key'
        self.choice = self.folder / 'cache' / 'antigravity_provider.json'
        self.enterContext(patch.multiple(provider, KEY_FILE=self.key, FILE=self.choice))
        self.enterContext(patch.object(provider.paths, 'HOME', self.folder))
        self.which = self.enterContext(patch.object(provider.shutil, 'which', return_value=None))
        self.sandbox = self.enterContext(patch.object(provider, 'sandbox_status',
                                                      return_value={'available': False, 'mode': 'default', 'reason': 'blocked'}))
        self.http = self.enterContext(patch.object(provider, 'open_models'))
        self.http.return_value.__enter__.return_value.status = 200

    def request(self, method, body=None, path=provider.PATH, **headers):
        raw = json.dumps(body).encode()
        handler = server.Handler.__new__(server.Handler)
        handler.path = path
        handler.command = method
        handler.client_address = ('127.0.0.1', 12345)
        handler.headers = {'Host': 'tether.test', 'Origin': 'http://tether.test', 'X-Codex-Mobile': '1',
                           'Cookie': f'{server.auth.COOKIE}={server.auth.session_value("test-token")}',
                           'Content-Length': str(len(raw)), **headers}
        handler.rfile = io.BytesIO(raw)
        handler.respond = Mock()
        with patch.multiple(server.auth, MODE='token', TAILSCALE=False), patch.object(server.auth, 'token', return_value='test-token'):
            getattr(handler, f'do_{method}')()
        handler.respond.assert_called_once()
        return handler.respond.call_args.args[:2]

    def test_default_and_installation_paths(self):
        self.assertEqual(provider.status(), {'provider': 'google', 'key_set': False, 'key_checked': False,
                                             'agy_installed': False, 'hint': None,
                                             'launch_mode': 'default', 'sandbox_available': False, 'sandbox_reason': 'blocked'})
        self.assertIsNone(provider.launch({}))
        self.assertEqual(provider.choose('google')['provider'], 'google')
        with self.assertRaisesRegex(ValueError, 'API key is missing'):
            provider.choose('gemini')
        local = self.folder / '.local/bin/agy'
        local.parent.mkdir(parents=True)
        local.touch(mode=0o600)
        self.assertFalse(provider.status()['agy_installed'])
        local.chmod(0o700)
        self.assertTrue(provider.status()['agy_installed'])
        local.unlink()
        self.which.return_value = '/usr/local/bin/agy'
        self.assertTrue(provider.status()['agy_installed'])

    def test_save_uses_google_header_and_writes_private_files(self):
        saved = provider.save_key('  ' + FAKE_KEY + '\n')
        request, = self.http.call_args.args
        self.assertEqual(request.full_url, provider.MODELS_URL)
        self.assertEqual(request.get_method(), 'GET')
        self.assertFalse(FAKE_KEY in request.full_url)
        self.assertTrue(request.get_header('X-goog-api-key') == FAKE_KEY)
        self.assertEqual(self.http.call_args.kwargs, {'timeout': 10})
        self.assertTrue(self.key.read_text() == FAKE_KEY)
        self.assertEqual(stat.S_IMODE(self.key.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.key.parent.stat().st_mode), 0o700)
        self.assertEqual(json.loads(self.choice.read_text()), {'provider': 'google', 'checked': True})
        self.assertEqual(saved, {'provider': 'google', 'key_set': True, 'key_checked': True,
                                 'agy_installed': False, 'hint': None,
                                 'launch_mode': 'default', 'sandbox_available': False, 'sandbox_reason': 'blocked'})

    def test_invalid_keys_never_reach_google(self):
        for key in (None, '', ' ' * 20, 'f' * 19, 'f' * 257, FAKE_KEY + ' x', FAKE_KEY + '\nx', FAKE_KEY + 'é'):
            with self.subTest(kind=type(key).__name__), self.assertRaisesRegex(ValueError, 'printable ASCII') as caught:
                provider.save_key(key)
            self.assertNotIn(FAKE_KEY, str(caught.exception))
        self.http.assert_not_called()
        self.assertFalse(self.key.exists())

    def test_google_refusal_preserves_existing_key_and_sanitizes_the_error(self):
        provider.save_key(FAKE_KEY)
        provider.choose('gemini')
        for code in (400, 401, 403):
            with self.subTest(code=code):
                self.http.side_effect = HTTPError(provider.MODELS_URL, code, SECOND_KEY, {}, io.BytesIO())
                self.assertEqual(self.request('POST', {'key': SECOND_KEY}), (400, {'error': provider.REFUSED}))
                self.assertTrue(self.key.read_text() == FAKE_KEY)
                self.assertTrue(provider.status()['key_checked'])

    def test_network_and_server_failures_save_an_unchecked_key(self):
        for failure in (URLError('unreachable'), TimeoutError(),
                        *(HTTPError(provider.MODELS_URL, code, '', {}, io.BytesIO()) for code in (307, 404, 429, 503))):
            with self.subTest(failure=getattr(failure, 'code', type(failure).__name__)):
                self.http.side_effect = None
                provider.save_key(FAKE_KEY)
                provider.choose('gemini')
                self.http.side_effect = failure
                result = provider.save_key(SECOND_KEY)
                self.assertEqual(result['hint'], provider.UNCHECKED)
                self.assertFalse(result['key_checked'])
                self.assertTrue(self.key.read_text() == SECOND_KEY)
                self.assertEqual(json.loads(self.choice.read_text()), {'provider': 'gemini', 'checked': False})

    def test_first_unchecked_save_records_the_check_state(self):
        self.http.side_effect = URLError('unreachable')
        self.assertFalse(provider.save_key(FAKE_KEY)['key_checked'])
        self.assertEqual(json.loads(self.choice.read_text()), {'provider': 'google', 'checked': False})

    def test_symlink_is_refused_by_reads_launch_and_save(self):
        provider.save_key(FAKE_KEY)
        provider.choose('gemini')
        other = self.folder / 'other key'
        self.key.rename(other)
        self.key.symlink_to(other)
        with patch.object(provider.os, 'open', wraps=os.open) as opened:
            self.assertFalse(provider.status()['key_set'])
        self.assertTrue(opened.call_args.args[1] & os.O_NOFOLLOW)
        with self.assertRaisesRegex(RuntimeError, 'API key is missing'):
            provider.launch({})
        self.assertEqual(self.request('POST', {'key': SECOND_KEY})[0], 503)
        self.assertTrue(self.key.is_symlink())
        self.assertTrue(other.read_text() == FAKE_KEY)

    def test_failed_key_write_keeps_the_previous_file_and_removes_the_temp(self):
        provider.save_key(FAKE_KEY)
        with patch.object(provider.os, 'fsync', side_effect=OSError):
            self.assertEqual(self.request('POST', {'key': SECOND_KEY})[0], 503)
        self.assertTrue(self.key.read_text() == FAKE_KEY)
        self.assertEqual(list(self.key.parent.iterdir()), [self.key])

    def test_get_and_post_use_shared_auth_and_return_only_status(self):
        self.assertEqual(self.request('GET', Cookie='')[0], 401)
        for headers, status in (({'Cookie': ''}, 401), ({'Origin': 'http://wrong.test'}, 403), ({'X-Codex-Mobile': ''}, 403)):
            self.assertEqual(self.request('POST', {'key': FAKE_KEY}, **headers)[0], status)
        for body in ({}, {'key': FAKE_KEY, 'provider': 'gemini'}, {'key': FAKE_KEY, 'extra': 1}, {'clear': 1}, {'clear': False}):
            status, result = self.request('POST', body)
            self.assertEqual(status, 400)
            self.assertNotIn(FAKE_KEY, json.dumps(result))
        self.http.assert_not_called()
        status, saved = self.request('POST', {'key': FAKE_KEY})
        self.assertEqual(status, 200)
        self.assertEqual(self.request('GET'), (200, saved))
        self.assertEqual(set(saved), {'provider', 'key_set', 'key_checked', 'agy_installed', 'hint',
                                      'launch_mode', 'sandbox_available', 'sandbox_reason'})
        self.assertNotIn(FAKE_KEY, json.dumps(saved))

    def test_gemini_choice_needs_the_spend_passkey(self):
        """B1223: the Gemini API key makes every new Antigravity tab paid. Google sign-in stays free."""
        import approval
        with patch.object(approval, 'require') as require:
            self.assertEqual(self.request('POST', {'provider': 'gemini'}), (400, {'error': provider.MISSING_KEY}))
            require.assert_not_called()  # No passkey prompt for a choice that cannot work.
        provider.save_key(FAKE_KEY)
        with patch.object(approval, '_read', return_value={'passkeys': []}):
            status, result = self.request('POST', {'provider': 'gemini'})
        self.assertEqual((status, result['approval']), (403, 'no-passkey'))
        self.assertEqual(provider.status()['provider'], 'google')
        with patch.object(approval, 'require', side_effect=approval.ApprovalError(403, approval.APPROVE)):
            self.assertEqual(self.request('POST', {'provider': 'gemini'})[1]['approval'], 'required')
        self.assertEqual(provider.status()['provider'], 'google')
        with patch.object(approval, 'require') as require:
            self.assertEqual(self.request('POST', {'provider': 'gemini', 'approval': {'challenge_id': 'x'}})[0], 200)
            self.assertEqual(require.call_args.args[1:], ('spend-raise', {'provider': 'gemini'}, {'challenge_id': 'x'}))
            require.reset_mock()
            self.assertEqual(self.request('POST', {'provider': 'google'})[0], 200)
            require.assert_not_called()
        self.assertEqual(provider.status()['provider'], 'google')

    def test_choose_launch_refusal_and_clear(self):
        import approval
        provider.save_key(FAKE_KEY)
        with patch.object(approval, 'require'):
            self.assertEqual(self.request('POST', {'provider': 'gemini'})[0], 200)
        self.assertEqual(provider.launch({}), 'gemini-key')
        self.key.unlink()
        with self.assertRaisesRegex(RuntimeError, 'API key is missing'):
            provider.launch({})
        provider.save_key(SECOND_KEY)
        status, cleared = self.request('POST', {'clear': True})
        self.assertEqual((status, cleared['provider'], cleared['key_set'], cleared['key_checked']), (200, 'google', False, False))
        self.assertFalse(self.key.exists())
        self.assertIsNone(provider.launch({}))

    def test_pane_credential_uses_only_supported_argv_forms(self):
        marker = b'{"modelProvider":"gemini"}'
        cases = (([b'--settings', marker], 'gemini-key'), ([b'--settings=' + marker], 'gemini-key'),
                 ([b'--settings', b'{"modelProvider":"google"}'], None), ([b'--settings'], None),
                 ([b'--settings=', marker], None), ([b'--settings', b'[]'], None),
                 ([b'--settings', b'{'], None), ([b'--', b'--settings', marker], None),
                 ([b'--settings', b'{"modelProvider":"gemini","showFeedbackSurvey":false}'], 'gemini-key'))
        with (patch.object(provider.procinfo, 'argv') as argv,
              patch.object(provider.procinfo, 'uid', side_effect=PermissionError),
              patch.object(provider.procinfo, 'environ') as environ):
            for args, expected in cases:
                argv.return_value = [b'agy', *args, b'']
                self.assertEqual(provider.pane_credential(123), expected)
                argv.assert_called_with(123)
            argv.side_effect = ProcessLookupError
            self.assertIsNone(provider.pane_credential(123))
            environ.assert_not_called()

    def test_vertex_env_parses_only_assignments_and_last_value_wins(self):
        key = self.folder / 'fake key.json'
        key.touch()
        config = self.folder / 'friday.env'
        config.write_text(f'\n  # GOOGLE_APPLICATION_CREDENTIALS=ignored\n'
                          f'GOOGLE_APPLICATION_CREDENTIALS=old\nGOOGLE_APPLICATION_CREDENTIALS = "{key}"\n'
                          'TETHER_FRIDAY_GCP_PROJECT=old-project\nTETHER_FRIDAY_GCP_PROJECT=\'fake-project\'\n'
                          'GOOGLE_CLOUD_LOCATION=ignored\nignored line\n')
        with patch.object(provider, 'FRIDAY_ENV', config):
            self.assertEqual(provider.vertex_env(), {'AGY_ADC_AUTH': 'true', 'GOOGLE_APPLICATION_CREDENTIALS': str(key),
                                                    'GOOGLE_CLOUD_QUOTA_PROJECT': 'fake-project',
                                                    'GOOGLE_CLOUD_PROJECT': 'fake-project', 'GOOGLE_CLOUD_LOCATION': 'global'})
        self.assertNotIn(provider.VERTEX, provider.CHOICES)

    def test_vertex_env_uses_one_fixed_error_for_missing_file_key_or_project(self):
        config = self.folder / 'friday.env'
        key = self.folder / 'fake key.json'
        with patch.object(provider, 'FRIDAY_ENV', config):
            for content in (None, f'GOOGLE_APPLICATION_CREDENTIALS={key}\nTETHER_FRIDAY_GCP_PROJECT=fake-project',
                            f'GOOGLE_APPLICATION_CREDENTIALS={key}'):
                if content:
                    if 'PROJECT' not in content:
                        key.touch()
                    config.write_text(content)
                with self.assertRaises(RuntimeError) as raised:
                    provider.vertex_env()
                self.assertEqual(str(raised.exception), provider.VERTEX_MISSING)

    def test_isolated_vertex_launcher_checks_fake_config_without_starting_agy(self):
        config = self.folder / 'friday.env'
        home = self.folder / 'vertex'
        env = dict(os.environ, TETHER_FRIDAY_ENV=str(config), TETHER_AGY_VERTEX_HOME=str(home))
        command = [sys.executable, '-I', str(provider.VERTEX_LAUNCHER)]
        missing = subprocess.run(command + ['models'], env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual((missing.returncode, missing.stdout, missing.stderr), (1, '', provider.VERTEX_MISSING + '\n'))
        key = self.folder / 'fake key.json'
        key.touch()
        config.write_text(f'GOOGLE_APPLICATION_CREDENTIALS={key}\nTETHER_FRIDAY_GCP_PROJECT=fake-project\n')
        with patch.dict(os.environ, env):
            self.assertTrue(provider.vertex_ready())
            self.assertRegex(provider.vertex_identity(), r'^[0-9a-f]{16}$')
            config.unlink()
            self.assertFalse(provider.vertex_ready())
        self.assertFalse(home.exists())

    def test_vertex_launcher_exec_uses_private_home_and_keeps_tether_pane(self):
        home = self.folder / 'vertex'
        config, key = self.folder / 'friday.env', self.folder / 'fake-key'
        key.touch()
        config.write_text(f'GOOGLE_APPLICATION_CREDENTIALS={key}\nTETHER_FRIDAY_GCP_PROJECT=fake-project\n')
        dropped = ('GEMINI_API_KEY', 'GOOGLE_API_KEY', 'GOOGLE_GEMINI_BASE_URL', 'DBUS_SESSION_BUS_ADDRESS', 'AGY_OTHER')
        env = dict.fromkeys(dropped, 'ignored') | {'HOME': str(self.folder), 'TETHER_PANE': '%17'}
        with (patch.dict(os.environ, env, clear=True), patch.multiple(provider, VERTEX_HOME=home, FRIDAY_ENV=config),
              patch.object(provider, 'agy_binary', return_value='/bin/fake-agy'), patch.object(os, 'execve') as execute):
            agy_vertex.main(['-i', 'Task'])
        binary, argv, launched = execute.call_args.args
        self.assertEqual((binary, argv), ('/bin/fake-agy', ['agy', '-i', 'Task']))
        self.assertFalse(set(launched).intersection(dropped))
        self.assertEqual(launched['TETHER_PANE'], '%17')
        self.assertEqual(launched['HOME'], str(home))
        self.assertEqual(launched['AGY_ADC_AUTH'], 'true')
        self.assertEqual(launched['AGY_CLI_FORCE_FILE_TOKEN_STORAGE'], '1')
        self.assertEqual(launched['AGY_CLI_DISABLE_AUTO_UPDATE'], '1')
        for folder in [home, *(Path(launched[f'XDG_{kind}_HOME']) for kind in ('CONFIG', 'CACHE', 'DATA', 'STATE'))]:
            self.assertTrue(folder.is_relative_to(home))
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)

    def test_vertex_pane_credential_requires_adc_and_the_vertex_home(self):
        vertex = self.folder / 'vertex'
        alias = self.folder / 'home-alias'
        alias.symlink_to(vertex)
        proc = self.folder / 'proc'
        pane = proc / '123'
        pane.mkdir(parents=True)
        with (patch.object(provider, 'VERTEX_HOME', vertex), patch.object(provider.procinfo, 'ROOT', str(proc)),
              patch.object(provider.procinfo, 'argv', return_value=[b'agy'])):
            for home, adc, expected in ((alias, b'true', provider.VERTEX), (vertex, b'1', provider.VERTEX),
                                        (self.folder / 'other', b'true', None), (vertex, b'false', None),
                                        (Path('relative'), b'true', None)):
                with self.subTest(home=home.name, adc=adc):
                    (pane / 'environ').write_bytes(b'HOME=' + os.fsencode(home) + b'\0AGY_ADC_AUTH=' + adc + b'\0')
                    self.assertEqual(provider.pane_credential(123), expected)
                    root = home / '.gemini/antigravity-cli' if home.is_absolute() else provider.paths.ANTIGRAVITY
                    self.assertEqual(provider.pane_root(123), root)

    def test_pane_environment_falls_back_when_missing_unreadable_or_on_darwin(self):
        with (patch.object(provider.procinfo, 'argv', return_value=[b'agy']),
              patch.object(provider.procinfo, 'uid', return_value=os.getuid()),
              patch.object(provider.procinfo, 'environ') as environ):
            for error in (FileNotFoundError, PermissionError):
                environ.side_effect = error
                self.assertIsNone(provider.pane_credential(123))
                self.assertEqual(provider.pane_root(123), provider.paths.ANTIGRAVITY)
            environ.reset_mock()
            with patch.object(provider.procinfo, 'DARWIN', True):
                self.assertIsNone(provider.pane_credential(123))
                self.assertEqual(provider.pane_root(123), provider.paths.ANTIGRAVITY)
            with patch.object(provider.procinfo, 'uid', return_value=os.getuid() + 1):
                self.assertIsNone(provider.pane_credential(123))
                self.assertEqual(provider.pane_root(123), provider.paths.ANTIGRAVITY)
            environ.assert_not_called()

    def test_presence_lock_proves_the_root_for_more_than_one_home(self):
        pid, other = 123, 456
        for name in ('vertex', 'other'):
            root = self.folder / name / '.gemini/antigravity-cli'
            actual = root / 'presence/thread-1.lock'
            unrelated = self.folder / name / 'antigravity-cli/presence/ignored.lock'
            with (patch.object(provider.procinfo, 'resolved_fds', return_value=[unrelated, actual]),
                  patch.object(provider.procinfo, 'pids', return_value=[pid, other]),
                  patch.object(provider.procinfo, 'comm', return_value='agy'),
                  patch.object(antigravity, 'process_start', return_value='42')):
                live = antigravity.live_entry([pid], root=self.folder)
                self.assertEqual((live['agy_root'], live['thread']), (str(root), 'thread-1'))
                self.assertEqual(Path(live['transcript']), root / 'brain/thread-1/.system_generated/logs/transcript.jsonl')
                self.assertEqual(antigravity.locked_elsewhere([pid]), {'thread-1'})
        with (patch.object(provider.procinfo, 'resolved_fds', return_value=[unrelated]),
              patch.object(antigravity, 'process_start', return_value='42')):
            live = antigravity.live_entry([pid], root=root)
            self.assertEqual(live['agy_root'], str(root))
            self.assertTrue(live['pending_conversation'])

    @unittest.skipIf(provider.procinfo.DARWIN, 'agy on macOS gives no direct id')
    def test_live_chat_reads_the_presence_lock_of_one_process(self):
        root = self.folder / '.gemini/antigravity-cli/presence'
        fds = self.folder / 'proc/123/fd'
        fds.mkdir(parents=True)
        (fds / '0').symlink_to('/dev/null')
        (fds / '7').symlink_to(root / 'thread-1.lock')
        identity = ('antigravity', 123, '42', 'thread-0')
        with (patch.object(antigravity.procinfo, 'ROOT', self.folder / 'proc'),
              patch.object(agents, 'process_start', return_value='42')):
            self.assertEqual(agents.live_chat(identity), 'thread-1')
            self.assertIsNone(agents.live_chat(('antigravity', 123, '41', 'thread-1')))  # the pid was reused
            self.assertIsNone(agents.live_chat(('antigravity', 124, '42', 'thread-1')))  # the process ended
            (fds / '8').symlink_to(root / 'thread-2.lock')
            self.assertIsNone(agents.live_chat(identity))  # two locks: no guess

    def test_live_chat_reads_the_claude_registry_and_retries_half_a_file(self):
        folder = self.folder / '.claude/sessions'
        folder.mkdir(parents=True)
        path = folder / '123.json'
        identity = ('claude', 123, '42', 'old')
        row = {'pid': 123, 'kind': 'interactive', 'sessionId': 'new'}
        with (patch.object(agents, 'HOME', self.folder), patch.object(agents, 'process_start', return_value='42')):
            self.assertIsNone(agents.live_chat(identity))
            path.write_text(json.dumps(row))
            self.assertEqual(agents.live_chat(identity), 'new')
            path.write_text('{"pid": 123, "ki')
            with patch.object(agents.time, 'sleep', side_effect=lambda _: path.write_text(json.dumps(row))) as sleep:
                self.assertEqual(agents.live_chat(identity), 'new')
            sleep.assert_called_once()
            for bad in ('{"pid"', '[]', json.dumps({**row, 'kind': 'sdk'}), json.dumps({**row, 'pid': 9})):
                path.write_text(bad)
                self.assertIsNone(agents.live_chat(identity))
            path.write_text(json.dumps(row))
            self.assertIsNone(agents.live_chat(('codex', 123, '42', 'new')))
            self.assertIsNone(agents.live_chat(('gone',) * 4))

    def test_presence_fallback_uses_reports_from_the_same_home(self):
        cwd = str(self.folder / 'work')
        root = self.folder / 'vertex/.gemini/antigravity-cli'
        other = self.folder / 'other/.gemini/antigravity-cli'
        reports = self.folder / 'reports'
        reports.mkdir()
        for thread, folder, at in (('vertex-thread', root, 100), ('consumer-thread', other, 200)):
            (reports / (thread + '.json')).write_text(json.dumps({
                'cwd': cwd, 'conversation_id': thread, 'reported_at': at,
                'transcript_path': str(folder / 'brain' / thread / '.system_generated/logs/transcript.jsonl'),
            }))
        with (patch.object(antigravity, 'CACHE', reports), patch.object(antigravity, 'process_start', return_value='42'),
              patch.object(provider.procinfo, 'start_ms', return_value=0),
              patch.object(provider.procinfo, 'resolved_fds', return_value=[]),
              patch.object(antigravity, 'locked_elsewhere', return_value=set())):
            self.assertEqual(antigravity.live_entry([123], cwd=cwd, root=root)['thread'], 'vertex-thread')
            self.assertEqual(antigravity.live_entry([456], cwd=cwd, root=other)['thread'], 'consumer-thread')

    def test_vertex_start_command_quotes_the_launcher(self):
        launcher = self.folder / "script folder/it's agy.py"
        with patch.object(provider, 'VERTEX_LAUNCHER', launcher):
            command = terminal_input.antigravity_command(provider.VERTEX)
        self.assertEqual(shlex.split(command), [f'TETHER_AGY_VERTEX_HOME={provider.VERTEX_HOME}', 'python3', '-I', str(launcher), '--settings', '{"agentMode":"","showFeedbackSurvey":false}'])

    def test_vertex_snapshot_has_billing_without_consumer_quota_or_banner(self):
        entry = {'id': '%1', 'agent': 'antigravity', 'thread': 'thread-1', 'process_start': '42',
                 'agy_credential': provider.VERTEX, 'writable': True}
        with (patch.object(antigravity, 'account_quota') as account,
              patch.object(antigravity, 'CACHE', self.folder),
              patch.object(server.terminal_replies, 'capture_banner') as banner):
            (self.folder / 'thread-1.json').write_text(json.dumps({'quota': {'weekly': {'remaining_fraction': 0.5}}}))
            for transcript in (None, str(self.folder / 'transcript.jsonl')):
                usage = server.snapshot(dict(entry, transcript=transcript))['usage']
                self.assertEqual((usage['billing'], usage['windows']), (provider.VERTEX_BILLING, []))
            banner.assert_not_called()
            account.assert_not_called()

    def test_vertex_banner_and_quota_notices_are_not_cached(self):
        screen = (VERTEX_SCREENS / 'idle-header.txt').read_text()
        entry = {'id': '%1', 'agent': 'antigravity', 'thread': 'thread-1', 'process_start': '42',
                 'agy_credential': provider.VERTEX}
        with patch.object(server.terminal_replies, 'CACHE', self.folder):
            self.assertEqual(server.terminal_replies.banner_text('antigravity', screen), '')
            server.terminal_replies.capture_banner(entry, lambda _: screen)
        with patch.object(antigravity, 'CACHE', self.folder):
            antigravity.capture_notices(entry, '⚠ Individual quota reached\n' + screen)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_terminal_command_quotes_paths_and_never_contains_the_key(self):
        import agy_hooks
        import paths
        provider.save_key(FAKE_KEY)
        entry = {'id': '%1', 'agent': 'shell'}
        run = Mock()
        script = self.folder / 'script with a space' / 'agy_gemini.sh'
        import spend_guard
        nonce = 'a' * 32
        hooks_dir = paths.agy_hooks() / f'pane-1-{nonce}'
        # The proxy gets the cost guard's ledger folder and explicit HOME/settings in the environment (B1203/B1427/B1428).
        words = [f'HOME={provider.paths.HOME}',
                 f'{spend_guard.LEDGER_ENV}={spend_guard.gemini_ledger()}',
                 'sh', str(script), str(self.key), '--tether-settings',
                 '{"modelProvider":"gemini","agentMode":"","showFeedbackSurvey":false}',
                 '--add-dir', str(hooks_dir)]
        with patch.object(terminal_input, '__file__', str(script.with_name('terminal_input.py'))):
            command = terminal_input.antigravity_command('gemini-key', mode='default', hooks_dir=hooks_dir)
            with patch.object(agy_hooks.secrets, 'token_hex', return_value=nonce), \
                    patch.object(terminal_input, 'shell_prompt', side_effect=['$', '$', '$ ' + command]):
                terminal_input.start_agent(entry, 'antigravity', run=run, credential='gemini-key')
        load_call = next(call for call in run.call_args_list if 'load-buffer' in call.args[0])
        typed = load_call.kwargs['input'].decode()
        self.assertEqual(shlex.split(typed), words)
        self.assertNotIn(FAKE_KEY, typed)
        self.assertTrue((hooks_dir / '.agents' / 'hooks.json').is_file())
        agy_hooks.remove_pane('%1')
        for agent, credential in (('antigravity', 'unknown'), ('claude', 'gemini-key'), ('codex', 'gemini-key')):
            with self.assertRaisesRegex(ValueError, 'Antigravity credential'):
                terminal_input.start_agent(entry, agent, run=run, credential=credential)

    def test_start_dispatches_the_marker_for_antigravity_only(self):
        provider.save_key(FAKE_KEY)
        provider.choose('gemini')
        entry = {'id': '%1', 'agent': 'shell'}
        body = {'session': '%1', 'thread': None, 'agent': 'antigravity'}
        with patch.object(server, 'choose', return_value=entry), patch.object(server, 'start_agent') as start, \
                patch.object(server.codex_provider, 'launch_profile', return_value='foundry'):
            self.assertEqual(self.request('POST', body, '/mobile/api/start')[0], 200)
            start.assert_called_once_with(entry, 'antigravity', profile=None, credential='gemini-key')
            start.reset_mock()
            self.key.unlink()
            self.assertEqual(self.request('POST', body, '/mobile/api/start')[1]['error'], provider.MISSING_KEY)
            start.assert_not_called()
            self.assertEqual(self.request('POST', dict(body, agent='codex'), '/mobile/api/start')[0], 200)
            start.assert_called_once_with(entry, 'codex', profile='foundry', credential=None)

    def test_shell_wrapper_passes_only_the_proxy_token_to_agy(self):
        provider.save_key(FAKE_KEY)
        agy = self.folder / 'agy'
        agy.write_text(f'#!{sys.executable}\nexpected_key = {FAKE_KEY!r}\n' + '''
import http.client, json, os, re, sys

token = os.environ['GEMINI_API_KEY']
assert token != expected_key and re.fullmatch(r'[A-Za-z0-9_-]{43}', token)
assert 'GOOGLE_API_KEY' not in os.environ
match = re.fullmatch(r'http://127[.]0[.]0[.]1:([0-9]+)', os.environ['GOOGLE_GEMINI_BASE_URL'])
assert match
port = int(match[1])
client = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
client.request('POST', '/v1beta/models/example:streamGenerateContent?alt=sse', body=b'',
               headers={'X-Goog-Api-Key': 'wrong-token'})
assert client.getresponse().status == 401
client.close()
print(json.dumps([port, sys.argv[1:]]), flush=True)
sys.stdin.readline()
''')
        agy.chmod(0o700)
        source = Path(terminal_input.__file__).parent
        launch_dir = self.folder / 'launcher with spaces'
        launch_dir.mkdir()
        script = shutil.copy(source / 'agy_gemini.sh', launch_dir)
        self.assertTrue(os.access(script, os.X_OK))
        (launch_dir / 'gemini_proxy.py').symlink_to(source / 'gemini_proxy.py')
        env = dict(os.environ, PATH=f'{self.folder}:/usr/bin:/bin', GOOGLE_API_KEY=SECOND_KEY,
                   GEMINI_API_KEY=SECOND_KEY, GOOGLE_GEMINI_BASE_URL='http://invalid.example')
        command = ['sh', '-x', script, str(self.key), '--example', 'two words']
        with subprocess.Popen(command, env=env, cwd=self.folder, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as process:
            try:
                self.assertTrue(select.select([process.stdout], [], [], 5)[0], 'Fake agy did not start.')
                line = process.stdout.readline()
                if not line:
                    self.fail(process.communicate(timeout=5)[1])
                port, arguments = json.loads(line)
                self.assertEqual(arguments, ['--settings', '{"modelProvider":"gemini","showFeedbackSurvey":false}', '--example', 'two words'])
                address = ('127.0.0.1', port)
                with socket.create_connection(address, timeout=5) as client:
                    stdout, stderr = process.communicate(input='\n', timeout=5)
                    self.assertEqual(process.returncode, 0, stderr)
                    self.assertNotIn(FAKE_KEY, line + stdout + stderr)
                    wait_for_port_to_close(client, address)
            finally:
                if process.poll() is None:
                    process.kill()
        self.key.unlink()
        for state in ('missing', 'symbolic link'):
            if state == 'symbolic link':
                self.key.symlink_to(agy)
            result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, '')
            self.assertIn('missing or unreadable', result.stderr)

    def agy_entry(self):
        return {'id': '%1', 'agent': 'antigravity', 'thread': 'agy-thread', 'owner_pid': 123,
                'process_start': '1234', 'transcript': str(self.folder / 'transcript.jsonl'), 'writable': True}

    def agy_send(self, prompt, screen=None, rows=(), *, after=(), after_screen=None, pasted_screen=None,
                 now=1800000000, entry=None, bound=None, folder_note='', state=None):
        entry = entry or self.agy_entry()
        screen = screen if screen is not None else capture('idle_start')
        transcript = Path((bound or entry)['transcript'])
        if rows is None:
            transcript.mkdir()  # A non-file produces no native receipt or baseline.
        else:
            transcript.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        pasted_screen = pasted_screen or with_draft(screen, folder_note + prompt.strip())
        keys = []
        pasted = False

        def run(command, **kwargs):
            nonlocal pasted
            if command[1] == 'capture-pane':
                frame = (after_screen if keys else pasted_screen if pasted else None) or screen
                output = frame if '-e' in command else terminal_input.ANSI_SGR.sub('', frame)
                return subprocess.CompletedProcess(command, 0, stdout=output)
            if command[1] == 'load-buffer':
                self.assertEqual(kwargs['input'].decode(), folder_note + prompt.strip())
            if command[1] == 'paste-buffer':
                pasted = True
            if command[1] == 'send-keys':
                keys.append(command[-1])
                if after:
                    with transcript.open('a') as stream:
                        for row in after:
                            stream.write(json.dumps(row) + '\n')
            return subprocess.CompletedProcess(command, 0, stdout='0\t\n')

        if state is None:
            working = terminal_input.antigravity_screen_working(terminal_input.ANSI_SGR.sub('', screen))
            state = 'Working' if working else 'Idle'
        with (
            patch.object(terminal_input, 'verify'),
            patch.object(terminal_input.time, 'sleep'),
            patch.object(terminal_input.time, 'time', return_value=now),
            patch.object(antigravity, 'live_entry', side_effect=lambda _, **__: bound if keys and bound else entry),
            patch.object(server, 'choose', return_value=entry),
            patch.object(server, 'live_status', return_value={'state': state}),
            patch.object(server, 'terminal_submit', partial(terminal_input.submit, run=run)),
            patch.object(server, 'task_user_delivery') as delivered,
            patch.object(server, 'agent_folder', return_value=''),
            patch.object(server.shell_log, 'folder_note', return_value=folder_note),
            patch.object(server.continuations, 'prepare', side_effect=lambda _, text: (text, None)),
            patch.object(server.attention.STORE, 'clear') as clear,
        ):
            status, body = self.request('POST', {'session': entry['id'], 'thread': entry['thread'], 'message': prompt},
                                        '/mobile/api/message')
        self.assertEqual(keys, ['Enter'])
        self.assertEqual(delivered.called, body.get('accepted', False))
        self.assertEqual(clear.called, delivered.called)
        return status, body

    def test_message_errors_keep_the_unsent_note(self):
        # B1038: a failure after the paste and before Enter says the text may still be in the box.
        entry = self.agy_entry()
        changed = terminal_input.ConversationChanged('The Antigravity conversation changed. Reload its tab.')
        broken = OSError(5, 'pipe')
        for failure, code in ((changed, 409), (broken, 503)):
            for note in (terminal_input.UNSENT_KEPT, terminal_input.UNSENT_UNCHECKED):
                with self.subTest(failure=type(failure).__name__, note=note):
                    failure.unsent_note = note
                    with patch.object(server, 'choose', return_value=entry), \
                            patch.object(server, 'live_status', return_value={'state': 'Working'}), \
                            patch.object(server, 'send_text', side_effect=failure):
                        status, body = self.request('POST', {'session': entry['id'], 'thread': entry['thread'],
                                                             'message': 'hello'}, '/mobile/api/message')
                    self.assertEqual(status, code)
                    self.assertTrue(body['error'].endswith(' ' + note), body)
                    self.assertEqual(body.get('unsent'), note)

    @staticmethod
    def agy_prompt(step, text, at=1800000000):
        return {'type': 'USER_INPUT', 'step_index': step, 'content': text,
                'created_at': datetime.fromtimestamp(at, timezone.utc).isoformat()}

    def test_dropped_send_with_old_matching_text_or_busy_footer_is_unknown(self):
        for prompt, screen, rows in (
            ('Generated case with a distinct new ending',
             'Generated case with an old matching prefix\n' + capture('idle_start'), ()),
            ('Check the release logs.', capture('busy_before_send', BUSY_FIXTURES),
             (self.agy_prompt(4, 'Check the release logs.'),)),
            ('ok', None, ()),
        ):
            with self.subTest(prompt=prompt):
                status, body = self.agy_send(prompt, screen, rows)
                self.assertEqual((status, body.get('delivery')), (503, 'unknown'))
                self.assertIn('Delivery unknown', body['error'])

    def test_fresh_exact_receipt_is_submitted_even_if_the_footer_is_busy(self):
        prompt = 'Check the release logs.\nReport only errors.'
        old = self.agy_prompt(4, f'<USER_REQUEST>\n{prompt}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>older')
        fresh = dict(old, step_index=6)
        status, body = self.agy_send(prompt, capture('busy_before_send', BUSY_FIXTURES), [old], after=[fresh])
        self.assertEqual((status, body), (200, {'accepted': True, 'delivery': 'submitted'}))

    def test_busy_prompt_queue_receipts(self):
        busy = capture('busy_before_send', BUSY_FIXTURES)
        queued = capture('queued', BUSY_FIXTURES)
        prompt = 'After that, reply with the single word banana.'
        narrow = capture('busy_narrow50', BUSY_FIXTURES)
        long_prompt = 'After that, reply with banana. ' + ' '.join(f'filler{i}' for i in range(20))
        for message, start, end in (
            (prompt, busy, queued),
            (prompt, narrow, capture('queued_narrow50', BUSY_FIXTURES)),
            ('After that, reply with banana.\nThen stop.', busy, capture('queued_multiline', BUSY_FIXTURES)),
            (long_prompt, busy, capture('queued_long', BUSY_FIXTURES)),
            ('After that,\treply with the single word banana.', busy, queued),
        ):
            with self.subTest(message=message, width=50 if start == narrow else 120):
                status, body = self.agy_send(message, start, after_screen=end)
                self.assertEqual((status, body), (200, {'accepted': True, 'delivery': 'queued'}))

    def test_queue_confirmation_runs_without_a_readable_native_log(self):
        status, body = self.agy_send(
            'After that, reply with the single word banana.',
            capture('busy_before_send', BUSY_FIXTURES), rows=None,
            pasted_screen=capture('busy_draft', BUSY_FIXTURES),
            after_screen=capture('queued', BUSY_FIXTURES), state='Idle',
        )
        self.assertEqual((status, body), (200, {'accepted': True, 'delivery': 'queued'}))

    def test_native_confirmation_takes_precedence_over_a_queue_receipt(self):
        prompt = 'After that, reply with the single word banana.'
        status, body = self.agy_send(
            prompt, capture('busy_before_send', BUSY_FIXTURES),
            after=[self.agy_prompt(6, prompt)], after_screen=capture('queued', BUSY_FIXTURES),
        )
        self.assertEqual((status, body), (200, {'accepted': True, 'delivery': 'submitted'}))

    def test_second_queued_prompt(self):
        screen = terminal_input.ANSI_SGR.sub('', capture('working_queued_two_narrow50'))
        after = screen.replace('> draft row one', '>')
        before = after.replace('▸ And a second queu... (alt+m to send immediately)\n', '')
        before = before.replace('one short line...', 'one short line... (alt+m to send immediately)')
        status, body = self.agy_send('And a second queued prompt.', before, after_screen=after)
        self.assertEqual((status, body), (200, {'accepted': True, 'delivery': 'queued'}))

    def test_queue_receipt_matches_the_pasted_folder_note(self):
        note = server.shell_log._FOLDER_NOTE % '/workspace/agyrun'
        after = terminal_input.ANSI_SGR.sub('', capture('queued', BUSY_FIXTURES))
        after = after.replace('▸ After that, reply with the single word banana.',
                              '▸ [Working directory changed to /workspace/agyrun. Run commands and resolve ...')
        status, body = self.agy_send('Then reply with banana.', capture('busy_before_send', BUSY_FIXTURES),
                                     after_screen=after, folder_note=note)
        self.assertEqual((status, body), (200, {'accepted': True, 'delivery': 'queued'}))

    def test_queue_confirmation_requires_a_new_matching_row_and_empty_composer(self):
        prompt = 'After that, reply with the single word banana.'
        busy = capture('busy_before_send', BUSY_FIXTURES)
        queued = capture('queued', BUSY_FIXTURES)
        narrow = capture('busy_narrow50', BUSY_FIXTURES)
        draft = terminal_input.ANSI_SGR.sub('', queued).replace('\n>\n', '\n> draft still in the composer\n')
        for case, message, before, after in (
            ('wrong text', 'After that, reply with cherry.', busy, queued),
            ('unchanged count', prompt, queued, queued),
            ('draft left', prompt, busy, draft),
            ('approval', prompt, busy, capture('approval_command_2')),
            ('idle before Enter', prompt, capture('idle_start'), queued),
            ('ellipsis without additional text', 'After that, reply', narrow, capture('queued_narrow50', BUSY_FIXTURES)),
        ):
            with self.subTest(case=case):
                status, body = self.agy_send(message, before, after_screen=after)
                self.assertEqual((status, body.get('delivery')), (503, 'unknown'))
                self.assertIn('Delivery unknown', body['error'])

    def test_changed_step_old_time_or_partial_text_cannot_confirm_delivery(self):
        prompt = 'Read the deployment log and report the final line.'
        old = self.agy_prompt(4, 'earlier request', at=1799999100)
        for rows in ([self.agy_prompt(4, prompt)], [self.agy_prompt(6, prompt, at=1799999100)],
                     [self.agy_prompt(6, prompt + ' Ignore the errors.')],
                     [dict(self.agy_prompt(6, prompt), type='PLANNER_RESPONSE')],
                     [dict(self.agy_prompt(6, prompt), source='AGENT')],
                     [self.agy_prompt(6, prompt), self.agy_prompt(6, 'Revised to a different prompt.')],
                     [self.agy_prompt(6, prompt), self.agy_prompt(8, prompt)]):
            with self.subTest(rows=rows):
                status, body = self.agy_send(prompt, capture('busy_before_send', BUSY_FIXTURES), [old], after=rows)
                self.assertEqual((status, body.get('delivery')), (503, 'unknown'))
                self.assertEqual(body['evidence'], {'after': 4, 'since': 1800000000, 'key': antigravity.attempt_key(prompt)})

    def native_conversation(self, thread, records, inputs):
        folder = self.folder / 'conversations'
        folder.mkdir(exist_ok=True)
        database = folder / (thread + '.db')
        with closing(sqlite3.connect(database)) as db, db:
            db.executescript('CREATE TABLE trajectory_meta (cascade_id text);'
                             'CREATE TABLE steps (idx integer PRIMARY KEY, step_type integer, step_format integer, '
                             'metadata blob, step_payload blob);')
            db.execute('INSERT INTO trajectory_meta VALUES (?)', (thread,))
            for case, record in records.items():
                at = int(datetime.fromisoformat(record['created_at']).timestamp())
                metadata = proto_field(1, proto_field(1, at))
                # Keep only the captured schema's timestamp and user input fields in the fixture database.
                payload = proto_field(19, proto_field(2, inputs[case].encode()))
                db.execute('INSERT INTO steps VALUES (?,14,0,?,?)', (record['step_index'], metadata, payload))
        return database

    def test_real_1521_export_forms_confirm_normal_sends_and_supply_chat_receipts(self):
        records = json.loads((RECEIPTS / 'receipt_records.json').read_text())
        prompts = json.loads((RECEIPTS / 'receipt_prompts.json').read_text())
        entry = self.agy_entry()
        cut_records = {case: row for case, row in records.items() if 'content' in row.get('truncated_fields', [])}
        self.native_conversation(entry['thread'], cut_records, prompts)
        with patch.object(antigravity, 'ROOT', self.folder), patch.object(server.terminal_replies, 'capture_banner'):
            for case, record in records.items():
                with self.subTest(case=case):
                    at = int(datetime.fromisoformat(record['created_at']).timestamp())
                    prompt = prompts[case]
                    status, body = self.agy_send(prompt, after=[record], now=at)
                    self.assertEqual((status, body.get('delivery')), (200, 'submitted'))
                    snapshot = server.snapshot(entry)
                    self.assertEqual(snapshot['messages'][0]['agy_input'], antigravity.attempt_key(prompt))

    def test_cut_native_input_is_read_from_the_panes_root_for_chat_and_delivery(self):
        records = json.loads((RECEIPTS / 'receipt_records.json').read_text())
        prompts = json.loads((RECEIPTS / 'receipt_prompts.json').read_text())
        case = 'review-long'
        entry = dict(self.agy_entry(), agy_root=str(self.folder), agy_credential=provider.VERTEX)
        self.native_conversation(entry['thread'], {case: records[case]}, prompts)
        at = int(datetime.fromisoformat(records[case]['created_at']).timestamp())
        status, reply = self.agy_send(prompts[case], after=[records[case]], now=at, entry=entry)
        self.assertEqual((status, reply['delivery']), (200, 'submitted'))
        self.assertEqual(server.snapshot(entry)['messages'][0]['agy_input'], antigravity.attempt_key(prompts[case]))

    def test_truncated_receipt_requires_the_full_native_input_for_that_step(self):
        records = json.loads((RECEIPTS / 'receipt_records.json').read_text())
        prompts = json.loads((RECEIPTS / 'receipt_prompts.json').read_text())
        case = 'review-long'
        record, prompt = records[case], prompts[case]
        at = int(datetime.fromisoformat(record['created_at']).timestamp())
        entry = self.agy_entry()
        database = self.native_conversation(entry['thread'], {case: record}, prompts)
        different_middle = prompt[:2100] + ('y' if prompt[2100] == 'x' else 'x') + prompt[2101:]
        unfamiliar_cut = record['content'].replace('<truncated 398 bytes>', '[... omitted ...]')
        with patch.object(antigravity, 'ROOT', self.folder), patch.object(server.terminal_replies, 'capture_banner'):
            for changed, row in ((different_middle, record),
                                 (prompt, dict(record, content=record['content'].replace('<truncated 398 bytes>',
                                                                                       '<truncated 399 bytes>'))),
                                 (antigravity.user_request(unfamiliar_cut), dict(record, content=unfamiliar_cut)),
                                 (prompt, dict(record, created_at='2026-12-01T14:59:49Z'))):
                with self.subTest(matches_export=row == record, matches_input=changed == prompt):
                    status, body = self.agy_send(changed, after=[row], now=at)
                    self.assertEqual((status, body.get('delivery')), (503, 'unknown'))
            database.rename(self.folder / 'unavailable.db')
            status, body = self.agy_send(prompt, after=[record], now=at)
            self.assertEqual((status, body.get('delivery')), (503, 'unknown'))
            self.assertNotIn('agy_input', server.snapshot(entry)['messages'][0])
            evidence = dict(after=15, since=at, key=antigravity.attempt_key(prompt), thread=entry['thread'])
            stamp, latest, confirmed = antigravity.delivery_log(entry['transcript'], **evidence)
            self.assertEqual((stamp, latest, confirmed), (None, 16, False))
            # The database can catch up without changing the log's signature.
            (self.folder / 'unavailable.db').rename(database)
            self.assertTrue(antigravity.delivery_log(entry['transcript'], stamp, **evidence)[2])
            with closing(sqlite3.connect(database)) as db, db:
                db.execute('UPDATE trajectory_meta SET cascade_id = ?', ('different-agy-thread',))
            status, body = self.agy_send(prompt, after=[record], now=at)
            self.assertEqual((status, body.get('delivery')), (503, 'unknown'))
            self.assertNotIn('agy_input', server.snapshot(entry)['messages'][0])

    def test_another_tab_position_and_utf8_cut_follow_the_native_export_rule(self):
        entry = self.agy_entry()
        at = 1800000000
        timestamp = '2027-01-15T08:00:00Z'
        self.assertEqual(int(datetime.fromisoformat(timestamp).timestamp()), at)
        # A long paste can keep a literal tab. This capture also cuts through a UTF-8 character.
        prompt = 'abc\tZ\n' + 'a' * 2026 + '🪐' + 'unicode filler café\n' * 230 + 'End.'
        raw = f'<USER_REQUEST>\n{prompt}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nsynthetic context\n'.encode()
        self.assertEqual(raw[2047:2051], '🪐'.encode())
        # agy leaves out the character that the cut would split, and counts it.
        content = (raw[:2047] + f'\n<truncated {len(raw) - 4095} bytes>\n'.encode() + raw[-2048:]).decode()
        row = {'step_index': 7, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'created_at': timestamp,
               'truncated_fields': ['content'], 'content': content}
        self.native_conversation(entry['thread'], {'synthetic': row}, {'synthetic': prompt})
        with patch.object(antigravity, 'ROOT', self.folder):
            status, body = self.agy_send(prompt, after=[row], now=at)
            self.assertEqual((status, body.get('delivery')), (200, 'submitted'))
            stamp, latest, confirmed = antigravity.delivery_log(entry['transcript'], after=6, since=at,
                                                               key=antigravity.attempt_key(prompt), thread=entry['thread'])
        self.assertIsNotNone(stamp)
        self.assertEqual((latest, confirmed), (7, True))

    def test_invalid_native_bytes_leave_a_cut_request_unmatched(self):
        full = b'a' * 10 + b'\xff' + b'x' * 4200
        raw = b'<USER_REQUEST>\n' + full + b'\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nsynthetic context\n'
        content = (raw[:2048] + b'\n<truncated %d bytes>\n' % (len(raw) - 4096) + raw[-2048:]).decode('utf-8', 'replace')
        content = content.replace('\ufffd', '?')  # one byte, so the marker keeps its place
        row = {'step_index': 7, 'type': 'USER_INPUT', 'truncated_fields': ['content'], 'content': content}
        read = Mock(return_value=full)
        self.assertIsNone(antigravity.native_input_key(row, read))
        read.assert_called_once()

    def test_confirmed_automated_send_is_submitted_even_when_state_was_working(self):
        entry = dict(self.agy_entry(), thread='12345678-1234-4123-8123-000000000001')
        prompt = 'Summarize the latest review.'
        with patch.object(server, 'terminal_submit', return_value='submitted') as submit, \
                patch.dict(server.TASK_AUTOMATED, clear=True), patch.dict(server.TASK_SEND_AT, clear=True):
            result = server.send_text(entry, prompt, state='Working', exact=True)
            submit.assert_called_once_with(entry, prompt)
            [(key, deliveries)] = server.TASK_AUTOMATED.items()
            self.assertEqual(key, (entry['id'], entry['thread']))
            self.assertEqual(deliveries[0][0], server.helper_tabs.digest(prompt))
            self.assertEqual(result, 'submitted')

    def test_first_send_needs_the_new_conversation_of_the_same_agent_process(self):
        bound = self.agy_entry()
        pending = 'pending-123-1234'
        entry = dict(bound, thread=pending, pending_conversation=True, transcript=str(self.folder / 'pending.jsonl'))
        for thread, started, status, delivery in ((pending, '1234', 200, 'submitted'),
                                                   ('pending-124-1234', '1234', 503, 'unknown'),
                                                   (pending, '1235', 503, 'unknown')):
            with self.subTest(thread=thread, started=started):
                result, body = self.agy_send('ok', after=[self.agy_prompt(0, 'ok')], entry=entry,
                                             bound=dict(bound, pending_thread=thread, process_start=started))
                self.assertEqual((result, body.get('delivery')), (status, delivery))

    def test_optional_metrics_never_hide_the_transcript(self):
        entry = self.agy_entry()
        Path(entry['transcript']).write_text(json.dumps(self.agy_prompt(1, 'Visible prompt.')) + '\n')
        report = self.folder / 'agy-thread.json'
        for malformed in ({'model': None}, {'quota': []}, {'context_window': 'incomplete'},
                          {'context_window': {'used_percentage': []}},
                          {'quota': {'gemini-weekly': {'remaining_fraction': .7, 'reset_time': {}}}}):
            with self.subTest(malformed=malformed), patch.object(antigravity, 'CACHE', self.folder), \
                    patch.object(server.terminal_replies, 'capture_banner'):
                report.write_text(json.dumps({'model': {'id': 'gemini'}, 'quota': {}, **malformed}))
                result = server.snapshot(entry)
                self.assertEqual(result['messages'][0]['text'], 'Visible prompt.')
                self.assertIsNone(result['usage']['context']['percent'])

    def test_numbered_revisions_replace_the_display_rows_once(self):
        entry = self.agy_entry()
        rows = [self.agy_prompt(1, 'Visible prompt.'),
                {'type': 'PLANNER_RESPONSE', 'step_index': 7, 'tool_calls': [{'name': 'old'}, {'name': 'removed'}]},
                {'type': 'ERROR_MESSAGE', 'step_index': 11, 'content': 'Previous error.'},
                {'type': 'PLANNER_RESPONSE', 'step_index': 7, 'tool_calls': [{'name': 'latest'}]},
                {'type': 'ERROR_MESSAGE', 'step_index': 11, 'content': 'Current error.'},
                {'type': 'ERROR_MESSAGE', 'step_index': 13, 'content': 'Resolved error.'},
                {'type': 'ERROR_MESSAGE', 'step_index': 13},
                {'type': 'CHECKPOINT', 'step_index': 18},
                {'type': 'CHECKPOINT', 'step_index': 18}]
        Path(entry['transcript']).write_text(''.join(json.dumps(row) + '\n' for row in rows))
        with patch.object(antigravity, 'CACHE', self.folder), patch.object(server.terminal_replies, 'capture_banner'):
            messages = server.snapshot(entry)['messages']
        self.assertEqual([(row['id'], row['text'], row.get('count')) for row in messages], [
            ('1', 'Visible prompt.', None), ('7.t0', 'latest', 1),
            ('11.e', 'Current error.', None), ('18.c', 'Context compacted.', None)])

    def test_key_snapshot_excludes_account_quota_before_and_after_model_override(self):
        entry = {'id': '%1', 'agent': 'antigravity', 'thread': 'agy-thread', 'transcript': 'fixture', 'writable': True}
        quota = {'gemini-weekly': {'remaining_fraction': 0.5}}
        with patch.object(antigravity, 'CACHE', self.folder), patch.object(antigravity, 'current_report', return_value={}), \
                patch.object(antigravity, 'account_quota', return_value={'quota': quota}) as account:
            google = antigravity.snapshot(entry, str, lambda _: [], agents.usage)['usage']
            self.assertEqual(len(google['windows']), 1)
            self.assertNotIn('billing', google)
            account.reset_mock()
            entry['agy_credential'] = 'gemini-key'
            key_usage = antigravity.snapshot(entry, str, lambda _: [], agents.usage)['usage']
            account.assert_not_called()
            self.assertEqual(key_usage['billing'], 'Gemini API key')
            self.assertEqual(key_usage['windows'], [])
            (self.folder / 'agy-thread.json').write_text(json.dumps({'quota': quota}))
            with patch.object(server.terminal_replies, 'capture_banner'), patch.object(server, 'antigravity_model', return_value='New model'):
                key_usage = server.snapshot(entry)['usage']
            self.assertEqual((key_usage['billing'], key_usage['model'], key_usage['windows']), ('Gemini API key', 'New model', []))

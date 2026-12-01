import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from datetime import datetime, timezone
from functools import partial
import io
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

import agents
import antigravity
import antigravity_provider as provider
import server
import terminal_input


FAKE_KEY = 'fake-key-for-antigravity-tests'
SECOND_KEY = 'second-fake-key-for-tests-only'


class AntigravityProviderTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.key = self.folder / 'config test' / 'gemini-api-key'
        self.choice = self.folder / 'cache' / 'antigravity_provider.json'
        self.enterContext(patch.multiple(provider, KEY_FILE=self.key, FILE=self.choice))
        self.enterContext(patch.object(provider.paths, 'HOME', self.folder))
        self.which = self.enterContext(patch.object(provider.shutil, 'which', return_value=None))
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
                                             'agy_installed': False, 'hint': None})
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
                                 'agy_installed': False, 'hint': None})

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
        self.assertEqual(set(saved), {'provider', 'key_set', 'key_checked', 'agy_installed', 'hint'})
        self.assertNotIn(FAKE_KEY, json.dumps(saved))

    def test_choose_launch_refusal_and_clear(self):
        provider.save_key(FAKE_KEY)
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
                 ([b'--settings', b'{'], None), ([b'--', b'--settings', marker], None))
        with patch.object(provider.procinfo, 'argv') as argv, patch.object(provider.procinfo, 'environ') as environ:
            for args, expected in cases:
                argv.return_value = [b'agy', *args, b'']
                self.assertEqual(provider.pane_credential(123), expected)
                argv.assert_called_with(123)
            argv.side_effect = ProcessLookupError
            self.assertIsNone(provider.pane_credential(123))
            environ.assert_not_called()

    def test_terminal_command_quotes_paths_and_never_contains_the_key(self):
        provider.save_key(FAKE_KEY)
        entry = {'id': '%1', 'agent': 'shell'}
        run = Mock()
        script = self.folder / 'script with a space' / 'agy_gemini.sh'
        command = shlex.join(['sh', str(script), str(self.key)])
        with patch.object(terminal_input, '__file__', str(script.with_name('terminal_input.py'))), \
                patch.object(terminal_input, 'shell_prompt', side_effect=['$', '$', '$ ' + command]):
            terminal_input.start_agent(entry, 'antigravity', run=run, credential='gemini-key')
        typed = run.call_args_list[0].kwargs['input'].decode()
        self.assertEqual(shlex.split(typed), ['sh', str(script), str(self.key)])
        self.assertNotIn(FAKE_KEY, typed)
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

    def test_shell_wrapper_passes_key_only_in_child_environment(self):
        provider.save_key(FAKE_KEY)
        agy = self.folder / 'agy'
        agy.write_text('#!/bin/sh\n[ "$GEMINI_API_KEY" = ' + shlex.quote(FAKE_KEY) + ' ] || exit 2\n'
                       'printf "%s\\n" GEMINI_API_KEY "$@"\n')
        agy.chmod(0o700)
        script = Path(terminal_input.__file__).with_name('agy_gemini.sh')
        self.assertTrue(os.access(script, os.X_OK))
        env = dict(os.environ, PATH=f'{self.folder}:/usr/bin:/bin')
        env.pop('GEMINI_API_KEY', None)
        command = ['sh', '-x', str(script), str(self.key), '--example', 'two words']
        result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=5, check=True)
        self.assertEqual(result.stdout.splitlines(), ['GEMINI_API_KEY', '--settings', '{"modelProvider":"gemini"}', '--example', 'two words'])
        self.assertNotIn(FAKE_KEY, result.stderr)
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

    def agy_send(self, prompt, screen, rows=(), *, after=(), now=1800000000, draft=None, entry=None, bound=None):
        entry = entry or self.agy_entry()
        transcript = Path((bound or entry)['transcript'])
        transcript.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        enters = []

        def run(command, **kwargs):
            if command[1] == 'send-keys' and command[-1] == 'Enter':
                enters.append(command)
                with transcript.open('a') as stream:
                    for row in after:
                        stream.write(json.dumps(row) + '\n')
            return subprocess.CompletedProcess(command, 0, stdout='0\t\n')

        with (
            patch.object(terminal_input, 'verify'),
            patch.object(terminal_input, 'empty_prompt'),
            patch.object(terminal_input, 'capture', return_value=screen),
            patch.object(terminal_input, 'capture_screen', return_value=screen),
            patch.object(terminal_input, 'prompt_draft', return_value=[] if draft is None else draft),
            patch.object(terminal_input.time, 'sleep'),
            patch.object(terminal_input.time, 'time', return_value=now),
            patch.object(antigravity, 'live_entry', side_effect=lambda _: bound if enters and bound else entry),
            patch.object(server, 'choose', return_value=entry),
            patch.object(server, 'live_status', return_value={'state': 'Working' if 'Working' in screen else 'Idle'}),
            patch.object(server, 'terminal_submit', partial(terminal_input.submit, run=run)),
            patch.object(server, 'task_user_delivery') as delivered,
            patch.object(server, 'agent_folder', return_value=''),
            patch.object(server.shell_log, 'folder_note', return_value=''),
            patch.object(server.continuations, 'prepare', side_effect=lambda _, text: (text, None)),
            patch.object(server.attention.STORE, 'clear') as clear,
        ):
            status, body = self.request('POST', {'session': entry['id'], 'thread': entry['thread'], 'message': prompt},
                                        '/mobile/api/message')
        self.assertEqual(len(enters), 1)
        self.assertEqual(delivered.called, body.get('delivery') == 'submitted')
        self.assertEqual(clear.called, delivered.called)
        return status, body

    @staticmethod
    def agy_prompt(step, text, at=1800000000):
        return {'type': 'USER_INPUT', 'step_index': step, 'content': text,
                'created_at': datetime.fromtimestamp(at, timezone.utc).isoformat()}

    def test_dropped_send_with_old_matching_text_or_busy_footer_is_unknown(self):
        for prompt, screen, rows in (
            ('Generated case with a distinct new ending', 'Generated case with an old matching prefix', ()),
            ('Check the release logs.', 'Working · esc to cancel\n>', (self.agy_prompt(4, 'Check the release logs.'),)),
            ('ok', '>', ()),
        ):
            with self.subTest(prompt=prompt):
                status, body = self.agy_send(prompt, screen, rows)
                self.assertEqual((status, body.get('delivery')), (503, 'unknown'))
                self.assertIn('Delivery unknown', body['error'])

    def test_fresh_exact_receipt_is_submitted_even_if_the_footer_is_busy(self):
        prompt = 'Check the release logs.\nReport only errors.'
        old = self.agy_prompt(4, f'<USER_REQUEST>\n{prompt}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>older')
        fresh = dict(old, step_index=6)
        status, body = self.agy_send(prompt, 'Working · esc to cancel\n>', [old], after=[fresh])
        self.assertEqual((status, body), (200, {'accepted': True, 'delivery': 'submitted'}))

    def test_changed_step_old_time_or_partial_text_cannot_confirm_delivery(self):
        prompt = 'Read the deployment log and report the final line.'
        old = self.agy_prompt(4, 'earlier request', at=1799999100)
        for rows in ([self.agy_prompt(4, prompt)], [self.agy_prompt(6, prompt, at=1799999100)],
                     [self.agy_prompt(6, prompt + ' Ignore the errors.')],
                     [dict(self.agy_prompt(6, prompt), type='PLANNER_RESPONSE')],
                     [dict(self.agy_prompt(6, prompt), source='AGENT')],
                     [self.agy_prompt(6, prompt), self.agy_prompt(8, prompt)]):
            with self.subTest(rows=rows):
                status, body = self.agy_send(prompt, 'Working · esc to cancel\n>', [old], after=rows, draft=['Other draft'])
                self.assertEqual((status, body.get('delivery')), (503, 'unknown'))
                self.assertEqual(body['evidence'], {'after': 4, 'since': 1800000000, 'key': antigravity.input_key(prompt)})

    def test_first_send_needs_the_new_conversation_of_the_same_agent_process(self):
        bound = self.agy_entry()
        pending = 'pending-123-1234'
        entry = dict(bound, thread=pending, pending_conversation=True, transcript=str(self.folder / 'pending.jsonl'))
        for thread, started, status, delivery in ((pending, '1234', 200, 'submitted'),
                                                   ('pending-124-1234', '1234', 503, 'unknown'),
                                                   (pending, '1235', 503, 'unknown')):
            with self.subTest(thread=thread, started=started):
                result, body = self.agy_send('ok', '>', after=[self.agy_prompt(0, 'ok')], entry=entry,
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

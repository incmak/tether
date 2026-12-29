"""Backend routes use in-memory requests and mocked tmux, never live panes."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from functools import partial
from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import DEFAULT, patch, Mock
from urllib.parse import urlencode

import history
import chat_hidden
import paths
import plan_usage
import server
import terminal_input
from own_time import own_time

CHAT = '12345678-1234-1234-1234-123456789abc'
OTHER = '87654321-1234-1234-1234-123456789abc'
OWNER_READ = [paths.TMUX, 'list-panes', '-a', '-F', '#{pane_id}\t#{pane_pid}\t#{pane_dead}\t#{@tether_sleep}']
AGY_TRUST_FIXTURES = Path(__file__).with_name('fixtures') / 'antigravity_1.5.25_trust'


class BackendTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(server.sleep_state, '_resume_reservations', {}))
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.enterContext(patch.object(server.prefs_sync, 'FILE', self.root / 'prefs.json'))
        self.project = self.root / 'projects' / 'project'
        self.project.mkdir(parents=True)
        self.patch = patch.object(paths, 'CLAUDE', self.root)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.enterContext(patch.object(paths, 'CODEX', self.root / 'codex'))
        self.enterContext(patch.object(paths, 'HOME', self.root))
        history._previews.clear()
        self.addCleanup(history._previews.clear)
        self.run = self.enterContext(patch.object(server.subprocess, 'run'))
        self.run.return_value = subprocess.CompletedProcess([], 0, stdout='%13\n', stderr='')
        self.entries = self.enterContext(patch.object(server, 'sessions', return_value=[
            {'id': '%12', 'agent': 'claude', 'thread': CHAT, 'writable': True}]))
        self.verify = self.enterContext(patch.object(server, 'verify'))

    def transcript(self, records, identifier=CHAT):
        path = self.project / (identifier + '.jsonl')
        path.write_text('\n'.join(json.dumps(record) for record in records) + '\n')
        return path

    def codex_database(self, rows, columns=None, version=5):
        paths.CODEX.mkdir(exist_ok=True)
        database = paths.CODEX / f'state_{version}.sqlite'
        columns = columns or {'id': 'TEXT', 'name': 'TEXT', 'title': 'TEXT', 'first_user_message': 'TEXT',
                              'cwd': 'TEXT', 'updated_at_ms': 'INT', 'archived': 'INT',
                              'source': 'TEXT', 'has_user_event': 'INT'}
        with sqlite3.connect(database) as connection:
            connection.execute('CREATE TABLE threads (' + ', '.join(f'{key} {kind}' for key, kind in columns.items()) + ')')
            for row in rows:
                values = dict(id=CHAT, title='Codex chat', cwd=str(self.root), updated_at_ms=1000, archived=0, source='cli', has_user_event=0)
                values.update(row)
                connection.execute('INSERT INTO threads VALUES (' + ','.join('?' for _ in columns) + ')',
                                   [values.get(key) for key in columns])
        return database

    def request(self, route, body=None, method='POST', headers=None, denied=False):
        handler = object.__new__(server.Handler)
        handler.path = route
        handler.command = method
        payload = json.dumps(body).encode()
        handler.rfile = io.BytesIO(payload)
        handler.headers = {'Host': 'phone.test', 'Origin': 'http://phone.test',
                           'X-Codex-Mobile': '1', 'Content-Length': str(len(payload))}
        if headers:
            handler.headers.update(headers)
        handler.respond = Mock()
        handler.deny = Mock(return_value=denied)
        getattr(handler, 'do_' + method)()
        return handler.respond.call_args.args if handler.respond.called else None

    def mock_resume_tmux(self, *launch_results):
        self.enterContext(patch.object(server.sleep_state, 'process_argv', return_value=('/bin/sh',)))
        results = iter(launch_results)

        def run(argv, **kwargs):
            self.assertTrue(server.SEND_LOCK.locked())
            if argv == OWNER_READ:
                rows = ''.join(f"{entry['id']}\t{pid}\t0\t\n"
                               for pid, entry in enumerate(self.entries.return_value, start=100))
                return subprocess.CompletedProcess(argv, 0, stdout=rows, stderr='')
            result = next(results, DEFAULT)
            if isinstance(result, Exception):
                raise result
            return result

        self.run.side_effect = run

    def test_control_c_uses_existing_guards_and_tmux_key(self):
        entry = {'id': '%12', 'agent': 'claude', 'thread': CHAT, 'writable': True}
        self.entries.return_value = [entry]
        body = {'session': '%12', 'thread': CHAT, 'key': 'C-c', 'holdEpoch': server.ask_bridge.pending.epoch('%12')}
        self.assertEqual(self.request('/mobile/api/key', body)[0], 200)
        self.verify.assert_called_once()
        self.assertEqual(self.run.call_args.args[0], [paths.TMUX, 'send-keys', '-t', '%12', 'C-c'])
        self.assertEqual(self.request('/mobile/api/key', {'session': '%12', 'key': 'C-c'})[0], 409)
        self.assertEqual(self.request('/mobile/api/key', {'session': '%12', 'thread': CHAT, 'key': 'C-z'})[0], 400)

    def test_antigravity_trust_rejects_escape_and_control_c_without_sending_keys(self):
        self.entries.return_value = [{'id': '%12', 'agent': 'antigravity', 'thread': CHAT, 'writable': True}]
        fixtures = Path(__file__).with_name('fixtures') / 'antigravity_1.5.25_trust'
        self.run.return_value.stdout = (fixtures / 'trust_50.ansi').read_text()
        for key in ('Escape', 'C-c'):
            with self.subTest(key=key):
                self.run.reset_mock()
                body = {'session': '%12', 'thread': CHAT, 'key': key, 'escape': 'key',
                        'holdEpoch': server.ask_bridge.pending.epoch('%12')}
                self.assertEqual(self.request('/mobile/api/key', body), (409, {
                    'error': 'Antigravity is asking whether to trust this folder. Answer with Yes or No in the chat; '
                             'Esc and other keys close Antigravity here. The Antigravity CLI version of this tab is '
                             'unknown. Tether checked this question on Antigravity CLI 1.5.25.',  # B1415 r1 #6
                }))
                self.assertEqual([call.args[0][1] for call in self.run.call_args_list], ['capture-pane'])

    def test_antigravity_idle_screen_allows_escape(self):
        self.entries.return_value = [{'id': '%12', 'agent': 'antigravity', 'thread': CHAT, 'writable': True}]
        fixtures = Path(__file__).with_name('fixtures') / 'antigravity_1.5.25_trust'
        self.run.return_value.stdout = (fixtures / 'after_yes_120.txt').read_text()
        body = {'session': '%12', 'thread': CHAT, 'key': 'Escape', 'escape': 'key',
                'holdEpoch': server.ask_bridge.pending.epoch('%12')}
        self.assertEqual(self.request('/mobile/api/key', body), (200, {'accepted': True}))
        self.assertEqual([call.args[0] for call in self.run.call_args_list], [
            [paths.TMUX, 'capture-pane', '-e', '-p', '-t', '%12'],
            [paths.TMUX, 'send-keys', '-t', '%12', 'Escape'],
        ])

    def test_antigravity_trust_fragments_reject_key_and_type(self):
        self.entries.return_value = [{'id': '%12', 'agent': 'antigravity', 'thread': CHAT, 'writable': True}]
        self.enterContext(patch.object(terminal_input, 'verify', self.verify))
        self.enterContext(patch.object(server, 'type_text', partial(terminal_input.type_text, run=self.run)))
        rows = (AGY_TRUST_FIXTURES / 'trust_36.txt').read_text().splitlines()
        question = rows.index('Do you trust the contents of this')
        permission = rows.index('Antigravity CLI requires permission')
        footer = rows.index('  ↑/↓ Navigate · enter Confirm')
        for fragment, window in (
            ('wrapped question', rows[question:question + 2]),
            ('permission text', rows[permission:permission + 3]),
            ('footer', rows[footer:footer + 1]),
            ('folder path', rows[2:3]),
            ('options', rows[permission + 4:footer]),
            ('blank', rows[1:2]),
        ):
            self.run.return_value.stdout = '\n'.join(window)
            for route, fields in (('key', {'key': 'Escape', 'escape': 'key'}), ('type', {'text': 'hello', 'enter': True})):
                with self.subTest(fragment=fragment, route=route):
                    self.run.reset_mock()
                    result = self.request('/mobile/api/' + route, {'session': '%12', 'thread': CHAT, **fields})
                    self.assertEqual(result, (409, {
                        'error': 'Tether cannot read this Antigravity screen, so it did not send the key. '
                                 'Open the terminal to check. An Antigravity update may have changed its screen.',
                    }))
                    self.assertEqual([call.args[0][1] for call in self.run.call_args_list], ['capture-pane'])

    def test_antigravity_trust_text_cannot_prove_a_panel(self):
        self.entries.return_value = [{'id': '%12', 'agent': 'antigravity', 'thread': CHAT, 'writable': True}]
        screen = (AGY_TRUST_FIXTURES / 'trust_50.txt').read_text()
        before_choices = screen.split('> Yes, I trust this folder', 1)[0]
        footer = 'Keyboard: ↑/↓ Navigate ←/→ Switch View esc Close'
        for name, frame in (
            ('clipped, panel text in folder path', before_choices.replace(
                '/workspace/probe', '/workspace/general commands shortcuts')),
            ('clipped, help footer', before_choices + footer + '\n'),
            ('full card, help footer', screen.replace('  ↑/↓ Navigate · enter Confirm', footer)),
        ):
            with self.subTest(frame=name):
                self.run.reset_mock()
                self.run.return_value.stdout = frame
                status, _ = self.request('/mobile/api/key', {'session': '%12', 'thread': CHAT, 'key': 'Escape', 'escape': 'key'})
                self.assertEqual((status, [call.args[0][1] for call in self.run.call_args_list]),
                                 (409, ['capture-pane']))

    def test_antigravity_lone_close_hint_refuses_escape(self):
        self.entries.return_value = [{'id': '%12', 'agent': 'antigravity', 'thread': CHAT, 'writable': True}]
        for frame in ('esc Close\n', 'Unrelated text\n  esc Close\n'):
            with self.subTest(frame=frame):
                self.run.reset_mock()
                self.run.return_value.stdout = frame
                status, _ = self.request('/mobile/api/key', {'session': '%12', 'thread': CHAT, 'key': 'Escape', 'escape': 'key'})
                self.assertEqual((status, [call.args[0][1] for call in self.run.call_args_list]),
                                 (409, ['capture-pane']))

    def type_shows(self, before, after):
        """The pane shows `before` until Tether sends a key, then `after`: agy drew the typed text (B1415 r2 #2: /type
        reads the composer again right before Enter)."""
        def run(command, **_):
            result = self.run.return_value
            sent = any(call.args[0][1] == 'send-keys' for call in self.run.call_args_list)
            result.stdout = after if sent else before
            return result
        self.run.side_effect = run

    def test_antigravity_quoted_trust_question_allows_key_and_type(self):
        self.entries.return_value = [{'id': '%12', 'agent': 'antigravity', 'thread': CHAT, 'writable': True}]
        self.enterContext(patch.object(terminal_input, 'verify', self.verify))
        self.enterContext(patch.object(server, 'type_text', partial(terminal_input.type_text, run=self.run)))
        screen = (AGY_TRUST_FIXTURES / 'after_yes_120.txt').read_text()
        self.run.return_value.stdout = screen.replace(
            '\n>\n', '\n> Explain the prompt "Do you trust the contents of this project?"\n')
        body = {'session': '%12', 'thread': CHAT}
        self.type_shows(self.run.return_value.stdout, self.run.return_value.stdout.replace('?"\n', '?"hello\n', 1))
        for route, fields, keys in (
            ('key', {'key': 'Escape', 'escape': 'key'}, [['%12', 'Escape']]),
            ('type', {'text': 'hello'}, [['%12', '-l', '--', 'hello']]),
        ):
            with self.subTest(route=route):
                self.run.reset_mock()
                self.assertEqual(self.request('/mobile/api/' + route, {**body, **fields}), (200, {'accepted': True}))
                self.assertEqual([call.args[0][3:] for call in self.run.call_args_list
                                  if call.args[0][1] == 'send-keys'], keys)
        # B1415 r3 #2: with Enter, the draft must be empty before Tether types, or Enter would send it too.
        self.run.reset_mock()
        status, payload = self.request('/mobile/api/type', {**body, 'text': 'hello', 'enter': True})
        self.assertEqual((status, payload['draft']), (503, True))
        self.assertIn('typed nothing', payload['error'])
        self.assertFalse([call for call in self.run.call_args_list if call.args[0][1] == 'send-keys'])

    def test_antigravity_unknown_screen_message_names_version(self):
        entry = {'id': '%12', 'agent': 'antigravity', 'thread': CHAT, 'writable': True}
        self.entries.return_value = [entry]
        self.enterContext(patch.object(terminal_input, 'verify', self.verify))
        self.enterContext(patch.object(server, 'type_text', partial(terminal_input.type_text, run=self.run)))
        version = self.enterContext(patch.object(terminal_input, '_agent_version', return_value='1.5.25'))
        self.run.return_value.stdout = 'Unexpected terminal output\n'
        for route, fields in (('key', {'key': 'Escape', 'escape': 'key'}), ('type', {'text': 'hello', 'enter': True})):
            with self.subTest(route=route):
                version.reset_mock()
                self.run.reset_mock()
                result = self.request('/mobile/api/' + route, {'session': '%12', 'thread': CHAT, **fields})
                self.assertEqual(result, (409, {
                    'error': 'Tether cannot read this Antigravity screen, so it did not send the key. '
                             'Open the terminal to check. Antigravity 1.5.25 may have changed its screen.',
                }))
                version.assert_called_once_with(entry)
                self.assertEqual([call.args[0][1] for call in self.run.call_args_list], ['capture-pane'])

    def test_antigravity_type_refuses_trust_and_allows_idle(self):
        entry = {'id': '%12', 'agent': 'antigravity', 'thread': CHAT, 'writable': True}
        self.entries.return_value = [entry]
        self.enterContext(patch.object(terminal_input, 'verify', self.verify))
        self.enterContext(patch.object(server, 'type_text', partial(terminal_input.type_text, run=self.run)))
        body = {'session': '%12', 'thread': CHAT, 'text': 'hello', 'enter': True}
        self.run.return_value.stdout = (AGY_TRUST_FIXTURES / 'trust_50.txt').read_text()
        for enter in (True, False):
            with self.subTest(enter=enter):
                self.run.reset_mock()
                code, payload = self.request('/mobile/api/type', {**body, 'enter': enter})
                self.assertEqual(code, 409)
                self.assertIn('Answer with Yes or No in the chat', payload['error'])
                self.assertEqual([call.args[0][1] for call in self.run.call_args_list], ['capture-pane'])
        self.run.reset_mock()
        code, payload = self.request('/mobile/api/type', {**body, 'login_url': 'https://example.com/signin'})
        self.assertEqual(code, 503)
        self.assertIn('The sign-in prompt changed', payload['error'])
        self.run.assert_not_called()

        idle = (AGY_TRUST_FIXTURES / 'after_yes_120.txt').read_text()
        self.type_shows(idle, idle.replace('\n>\n', '\n> hello\n', 1))
        self.assertEqual(self.request('/mobile/api/type', body), (200, {'accepted': True}))
        self.assertEqual([call.args[0][3:] for call in self.run.call_args_list if call.args[0][1] == 'send-keys'], [
            ['%12', '-l', '--', 'hello'], ['%12', 'Enter'],
        ])

    def test_antigravity_trust_blocks_other_terminal_write_routes(self):
        self.entries.return_value = [
            {'id': '%12', 'agent': 'antigravity', 'thread': CHAT, 'owner_pid': 811, 'writable': True},
        ]
        self.run.return_value.stdout = (AGY_TRUST_FIXTURES / 'trust_50.txt').read_text()
        self.enterContext(patch.object(terminal_input, 'verify', self.verify))
        self.enterContext(patch.multiple(
            server, live_status=partial(terminal_input.live_status, run=self.run),
            terminal_submit=partial(terminal_input.submit, run=self.run),
            menu_choose=partial(terminal_input.menu_choose, run=self.run),
            picker_choose=partial(terminal_input.picker_choose, run=self.run),
            terminal_clear_draft=partial(terminal_input.clear_draft, run=self.run),
        ))
        self.enterContext(patch.multiple(
            server.model_picker, options=partial(server.model_picker.options, run=self.run),
            apply=partial(server.model_picker.apply, run=self.run),
        ))
        body = {'session': '%12', 'thread': CHAT}
        for route, fields, status, error in (
            ('message', {'message': 'hello'}, 503, 'Respond to the pending approval'),
            ('message', {'message': '/help'}, 503, 'Respond to the pending approval'),
            # B1360 r3 #3: menu and picker keys never reach an agy pane; the trust question names its own answer.
            ('menu', {'choice': 1, 'revision': 'a' * 64}, 409, 'Answer with Yes or No in the chat'),
            ('pick', {'row': 0, 'labels': ['Yes, I trust this folder'], 'heading': 'Trust'}, 409,
             'Answer with Yes or No in the chat'),
            ('model-options', {}, 503, 'waiting for you'),
            ('model', {'model': '0', 'label': 'Gemini 4 Hydrogen'}, 503, 'waiting for you'),
            ('mode', {'mode': 'plan'}, 503, 'Respond to the pending approval'),
            ('key', {'key': 'Escape', 'escape': 'key'}, 409, 'Answer with Yes or No in the chat'),
            ('clear-draft', {}, 503, 'Respond to the pending approval'),
            ('unqueue', {}, 400, 'Invalid message'),
        ):
            with self.subTest(route=route, fields=fields):
                self.run.reset_mock()
                code, payload = self.request('/mobile/api/' + route, {**body, **fields})
                self.assertEqual(code, status, payload)
                self.assertIn(error, payload['error'])
                self.assertTrue({'send-keys', 'paste-buffer'}.isdisjoint(
                    call.args[0][1] for call in self.run.call_args_list))

    def test_stop_escape_returns_restored_text_under_send_lock(self):
        entry = {'id': '%12', 'agent': 'claude', 'thread': CHAT, 'writable': True}
        self.entries.return_value = [entry]
        body = {'session': '%12', 'thread': CHAT, 'key': 'Escape', 'stop': True,
                'holdEpoch': server.ask_bridge.pending.epoch('%12')}

        def stop(config, *, require_working):
            self.assertIs(config, entry)
            self.assertTrue(server.SEND_LOCK.locked())
            self.assertTrue(require_working)
            return {'restored': 'write about rivers'}

        with patch.object(terminal_input, 'stop_turn', side_effect=stop) as restore:
            self.assertEqual(self.request('/mobile/api/key', body),
                             (200, {'accepted': True, 'restored': 'write about rivers'}))
            restore.assert_called_once_with(entry, require_working=True)
            self.run.assert_not_called()
            self.assertEqual(self.request('/mobile/api/key', {**body, 'thread': OTHER})[0], 409)
            self.assertEqual(self.request('/mobile/api/key', body, headers={'X-Codex-Mobile': ''})[0], 403)
            self.assertEqual(restore.call_count, 1)

    def test_stop_restoration_requires_claude_escape_and_literal_true(self):
        entry = {'id': '%12', 'agent': 'claude', 'thread': CHAT, 'writable': True}
        self.entries.return_value = [entry]
        hold_epoch = server.ask_bridge.pending.epoch('%12')
        with (patch.object(terminal_input, 'stop_turn') as restore,
              patch.object(terminal_input, 'stop_antigravity', return_value={}) as stop_agy,
              patch.object(terminal_input, 'stop_codex') as stop_codex):
            for agent, key, flag, status in (('claude', 'Escape', 1, 409), ('claude', 'Escape', False, 409),
                                             ('claude', 'C-c', True, 200), ('codex', 'Escape', True, 200),
                                             ('antigravity', 'Escape', 1, 409), ('antigravity', 'Escape', False, 409),
                                             ('antigravity', 'Escape', None, 409), ('antigravity', 'C-c', True, 200),
                                             ('antigravity', 'Escape', True, 200)):
                with self.subTest(agent=agent, key=key, stop=flag):
                    entry['agent'] = agent
                    if agent == 'antigravity':
                        busy = AGY_TRUST_FIXTURES.with_name('antigravity_1.5.25_busy') / 'busy_before_send.ansi'
                        self.run.return_value.stdout = busy.read_text()
                    body = {'session': '%12', 'thread': CHAT, 'key': key, 'stop': flag, 'holdEpoch': hold_epoch}
                    self.run.reset_mock()
                    stop_codex.reset_mock()
                    code, payload = self.request('/mobile/api/key', body)
                    self.assertEqual(code, status)
                    if status == 409:
                        # B911: Claude's prompt check, or an Antigravity Escape from a page older than the Stop check.
                        self.assertIn('The terminal prompt changed' if agent == 'claude' else 'This page is out of date',
                                      payload['error'])
                        self.run.assert_not_called()
                        stop_agy.assert_not_called()
                    else:
                        self.assertEqual(payload, {'accepted': True})
                        if agent == 'antigravity' and key == 'Escape' and flag is True:
                            stop_agy.assert_called_once_with(entry)
                            self.run.assert_not_called()
                        elif agent == 'codex':  # B1334: Stop goes through the screen check.
                            stop_codex.assert_called_once()
                        else:
                            stop_agy.assert_not_called()
                            self.assertEqual(self.run.call_args.args[0][-1], key)
            restore.assert_not_called()

    def test_antigravity_stop_refusal_uses_screen_guard_under_send_lock(self):
        entry = {'id': '%12', 'agent': 'antigravity', 'thread': CHAT, 'writable': True}
        self.entries.return_value = [entry]
        body = {'session': '%12', 'thread': CHAT, 'key': 'Escape'}
        path = Path(__file__).parent / 'fixtures/antigravity_1.5.22_working/idle_after_escape_draft.ansi'
        screen = terminal_input.ANSI_SGR.sub('', path.read_text())
        guard = server.screen_write
        guarded = False

        @contextmanager
        def screen_write(config, payload):
            nonlocal guarded
            with guard(config, payload):
                guarded = True
                try:
                    yield
                finally:
                    guarded = False

        def capture(config, run, *, join_wrapped=False, styled=False):
            self.assertIs(config, entry)
            self.assertTrue(join_wrapped or styled)  # Stop joins wrapped rows; B811's key check reads styled rows
            self.assertTrue(server.SEND_LOCK.locked())
            self.assertTrue(guarded)
            return screen

        with (patch.object(server, 'screen_write', screen_write),
              patch.object(terminal_input, 'verify'),
              patch.object(terminal_input, 'capture', side_effect=capture) as read):
            self.assertEqual(self.request('/mobile/api/key', {**body, 'stop': True}),
                             (409, {'error': 'Antigravity already finished this turn, so Tether did not send Escape.'}))
            read.assert_called_once()
            self.run.assert_not_called()
            read.reset_mock()
            # A page from before the Stop check sends Stop as a bare Escape (React) or with stop false (legacy).
            for old in (body, {**body, 'stop': False}, {**body, 'escape': 'Escape'}):
                with self.subTest(old=old):
                    self.assertEqual(self.request('/mobile/api/key', old),
                                     (409, {'error': server.AGY_ESCAPE_OLD_PAGE}))
            read.assert_not_called()
            self.run.assert_not_called()
            self.assertEqual(self.request('/mobile/api/key', {**body, 'escape': 'key'}), (200, {'accepted': True}))
            read.assert_called_once()  # B811: the marked Escape key checks the screen it goes to
            self.run.assert_called_once_with([paths.TMUX, 'send-keys', '-t', '%12', 'Escape'],
                                            check=True, capture_output=True, timeout=5)

    def test_double_escape_guard_uses_a_fake_clock(self):
        entry = {'id': '%esc-guard', 'agent': 'claude', 'thread': CHAT, 'writable': True}
        screen = ['──────────\n❯ \n──────────\n']
        clock = [100.0]
        with patch.dict(terminal_input._escape_seen, clear=True), \
                own_time(terminal_input, monotonic=Mock(side_effect=lambda: clock[0])), \
                patch.object(terminal_input, 'capture', side_effect=lambda *args, **kwargs: screen[0]):
            def dropped():
                return terminal_input.drop_double_escape(entry, self.run)

            self.assertFalse(dropped())
            clock[0] += .5
            self.assertFalse(dropped())
            terminal_input.escape_sent(entry)
            clock[0] += .5
            self.assertTrue(dropped())
            clock[0] += 1.0
            self.assertFalse(dropped())
            terminal_input.escape_sent(entry)
            clock[0] += .2
            screen[0] = '──────────\n❯ Keep this draft\n──────────\n'
            self.assertFalse(dropped())
            clock[0] += .2
            screen[0] = (Path(__file__).parent / 'test_fixtures/pickers/claude_rewind_150x39.txt').read_text()
            self.assertFalse(dropped())
            clock[0] += .2
            screen[0] = 'No input box on screen'
            self.assertFalse(dropped())
            clock[0] += .2
            screen[0] = '──────────\n❯ \n──────────\n'
            entry['agent'] = 'codex'
            self.assertFalse(dropped())

    def test_chat_folder_validates_and_resolves(self):
        self.assertEqual(server.chat_folder('~'), str(self.root.resolve()))
        self.assertEqual(server.chat_folder('~/projects/project'), str(self.project.resolve()))
        link = self.root / 'link'
        link.symlink_to(self.project, target_is_directory=True)
        self.assertEqual(server.chat_folder(str(link)), str(self.project.resolve()))
        file = self.root / 'file'
        file.touch()
        for value in (None, 7, '', 'projects/project', '~someone', '~/missing',
                      str(file), '/' + 'a' * 1024, '~/projects/\nproject',
                      '~/projects/\x00project', '~/projects/\x7fproject', '~/projects/\x85project'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, '^Folder not found[.]$'):
                server.chat_folder(value)

    def test_split_passes_explicit_cwd(self):
        with patch.object(server, 'new_window_after', return_value='%13') as new_window:
            self.assertEqual(self.request('/mobile/api/split', {
                'session': '%12', 'direction': 'right', 'cwd': '~/projects/project',
            }), (201, {'pane': '%13'}))
        new_window.assert_called_once_with('%12', self.run, cwd=str(self.project.resolve()), group=None, by_user=True)

    def test_tmux_session_passes_explicit_cwd(self):
        with patch.object(server, 'create_session', return_value='%13') as create:
            status, _ = self.request('/mobile/api/tmux-sessions', {
                'name': 'Friday chats', 'cwd': '~/projects/project',
            })
        self.assertEqual(status, 201)
        create.assert_called_once_with('Friday chats', str(self.project.resolve()))

    def test_tmux_session_without_cwd_keeps_session_folder(self):
        with patch.object(server, 'create_session', return_value='%13') as create:
            with patch.object(server.prefs_sync, 'session_folder', return_value=str(self.project)):
                status, _ = self.request('/mobile/api/tmux-sessions', {'name': 'Friday chats'})
        self.assertEqual(status, 201)
        create.assert_called_once_with('Friday chats', str(self.project))

    def test_cwd_routes_reject_invalid_folders_before_tmux(self):
        for route, body in (('/mobile/api/split', {'session': '%12', 'direction': 'right'}),
                            ('/mobile/api/tmux-sessions', {'name': 'Friday chats'})):
            for cwd in (None, 'relative', '~/missing', '~\n'):
                with self.subTest(route=route, cwd=cwd):
                    self.run.reset_mock()
                    self.assertEqual(self.request(route, {**body, 'cwd': cwd}),
                                     (400, {'error': 'Folder not found.'}))
                    self.run.assert_not_called()
        self.assertEqual(self.request('/mobile/api/tmux-sessions', {
            'name': 'Friday chats', 'cwd': '~', 'worktree': 'branch',
        }), (400, {'error': 'Use cwd or worktree, not both.'}))
        self.run.assert_not_called()

    def test_split_directions_do_not_require_thread_or_writable(self):
        self.entries.return_value = [{'id': '%12', 'thread': CHAT, 'writable': False}]
        for direction in ('right', 'down'):
            self.run.reset_mock()
            def run(command, **kwargs):
                self.assertTrue(server.SEND_LOCK.locked())
                output = ('@7\t/a folder\n' if '#{window_id}\t#{pane_current_path}\t#{@group}' in command
                          else 'manual\t160\t48\n' if '#{window-size}\t#{window_width}\t#{window_height}' in command
                          else '%13\n')
                return subprocess.CompletedProcess(command, 0, stdout=output, stderr='')
            self.run.side_effect = run
            self.assertEqual(self.request('/mobile/api/split', {'session': '%12', 'direction': direction}), (201, {'pane': '%13'}))
            self.assertEqual([call.args[0] for call in self.run.call_args_list], [
                [paths.TMUX, 'display-message', '-p', '-t', '%12', '#{window_id}\t#{pane_current_path}\t#{@group}'],
                [paths.TMUX, 'display-message', '-p', '-t', '@7', '#{window-size}\t#{window_width}\t#{window_height}'],
                [paths.TMUX, 'new-window', '-a', '-t', '@7', '-c', '/a folder', '-P', '-F', '#{pane_id}'],
                [paths.TMUX, 'set-option', '-p', '-t', '%13', '@group_by', 'user'],
                [paths.TMUX, 'resize-window', '-t', '%13', '-x', '160', '-y', '48'],
            ])
        self.verify.assert_not_called()

    def test_pane_name_sets_and_clears_a_tmux_pane_option(self):
        self.entries.return_value = [{'id': '%12', 'agent': 'shell', 'writable': False}]
        self.assertEqual(self.request('/mobile/api/pane-name', {'pane': '%12', 'name': ' build logs '}), (200, {'pane': '%12', 'name': 'build logs'}))
        command = self.run.call_args_list[0].args[0]
        self.assertEqual(command[:7], [paths.TMUX, 'set-option', '-p', '-t', '%12', '@chat_name', 'build logs'])
        # The pane is alone in its tmux session, so the session takes the same name.
        self.assertEqual(self.run.call_args.args[0], [paths.TMUX, 'rename-session', '-t', '%12', 'build logs'])
        self.assertEqual(command[7:13], [';', 'set-option', '-p', '-t', '%12', '@chat_name_at'])
        self.assertTrue(command[13].isdigit())
        # The user named it: Tether never renames this tab (no AI name either), and the name names its stack (auto_stacks).
        self.assertEqual(command[14:], [';', 'set-option', '-p', '-t', '%12', '@chat_name_by', 'user', ';', 'set-option', '-p', '-t', '%12', '-u', '@chat_name_auto'])
        self.run.reset_mock()
        self.assertEqual(self.request('/mobile/api/pane-name', {'pane': '%12', 'name': ''})[0], 200)
        self.assertEqual(self.run.call_args_list[0].args[0], [paths.TMUX, 'set-option', '-p', '-t', '%12', '-u', '@chat_name', ';',
                                                        'set-option', '-p', '-t', '%12', '-u', '@chat_name_at', ';',
                                                        'set-option', '-p', '-t', '%12', '@chat_name_by', 'cleared', ';', 'set-option', '-p', '-t', '%12', '-u', '@chat_name_auto'])
        self.run.reset_mock()
        for body in ({'pane': '$1', 'name': 'x'}, {'pane': '%12', 'name': 'x' * 41}, {'pane': '%12', 'name': 'a\nb'},
                     {'pane': '%12'}, {'pane': '%12', 'name': 'x', 'keep_session': 'yes'}):
            self.assertEqual(self.request('/mobile/api/pane-name', body)[0], 400)
        self.run.assert_not_called()

    def test_pane_name_can_preserve_a_one_pane_session(self):
        entry = {'id': '%12', 'tmux_session': '$7', 'label': 'Friday chats', 'agent': 'claude'}
        self.entries.return_value = [entry]
        with patch.object(server, 'rename_agent', return_value='') as agent:
            self.assertEqual(server.name_together('%12', 'api', from_session=False, keep_session=True), '')
            self.run.assert_not_called()
            agent.assert_called_once_with(entry, 'api')

            agent.reset_mock()
            self.assertEqual(server.name_together('%12', 'api', from_session=False), '')
            self.run.assert_called_once_with([paths.TMUX, 'rename-session', '-t', '%12', 'api'], capture_output=True, timeout=5)
            agent.assert_called_once_with(entry, 'api')

            self.run.reset_mock()
            agent.reset_mock()
            body = {'pane': '%12', 'name': 'api', 'keep_session': True}
            self.assertEqual(self.request('/mobile/api/pane-name', body), (200, {'pane': '%12', 'name': 'api'}))
            self.assertFalse(any(call.args[0][1] == 'rename-session' for call in self.run.call_args_list))
            agent.assert_called_once_with(entry, 'api')

    def test_pane_icon_sets_and_clears_a_tmux_pane_option(self):
        self.run.reset_mock()
        status, _ = self.request('/mobile/api/pane-icon', {'pane': '%3', 'icon': 'bug'})
        self.assertEqual(status, 200)
        command = self.run.call_args_list[0].args[0]
        self.assertEqual(command[1:7], ['set-option', '-p', '-t', '%3', '@chat_icon', 'bug'])
        self.assertIn('@chat_icon_by', command)
        self.run.reset_mock()
        status, _ = self.request('/mobile/api/pane-icon', {'pane': '%3', 'icon': ''})
        self.assertEqual(status, 200)
        self.assertIn('-u', self.run.call_args_list[0].args[0])
        status, _ = self.request('/mobile/api/pane-icon', {'pane': '%3', 'icon': 'Bad Icon!'})
        self.assertEqual(status, 400)

    def test_claude_draws_a_pane_icon_and_the_ui_can_load_it(self):
        with patch.object(server.pane_icons, 'draw', return_value='dabc') as draw:
            self.run.reset_mock()
            self.assertEqual(self.request('/mobile/api/pane-icon/draw', {'pane': '%3', 'label': 'api', 'hint': 'a plug'}), (200, {'pane': '%3', 'icon': 'svg-dabc'}))
            draw.assert_called_once_with('api', 'a plug')
            self.assertIn('svg-dabc', self.run.call_args_list[0].args[0])
        with patch.object(server.pane_icons, 'draw', side_effect=RuntimeError('Claude did not return a usable icon. Try again.')):
            self.assertEqual(self.request('/mobile/api/pane-icon/draw', {'pane': '%3', 'label': 'api'})[:2], (503, {'error': 'Claude did not return a usable icon. Try again.', 'draft': False}))
        with patch.object(server.pane_icons, 'read', return_value='<svg/>'):
            self.assertEqual(self.request('/mobile/api/icon/dabc.svg', method='GET'), (200, '<svg/>', 'image/svg+xml', 'max-age=300'))
        with patch.object(server.pane_icons, 'read', return_value=None):
            self.assertEqual(self.request('/mobile/api/icon/nope.svg', method='GET')[0], 404)

    def test_pane_name_shows_in_tmux_window_or_border(self):
        def panes(count):
            def run(command, **kwargs):
                return Mock(returncode=0, stdout=f'{count}\n' if '#{window_panes}' in command else '')
            return run
        commands = lambda: [call.args[0][1:] for call in self.run.call_args_list]
        self.run.side_effect = panes(1)
        self.assertEqual(self.request('/mobile/api/pane-name', {'pane': '%12', 'name': 'api'})[0], 200)
        self.assertIn(['rename-window', '-t', '%12', 'api', ';', 'set-option', '-w', '-t', '%12', 'automatic-rename', 'off'], commands())
        self.run.reset_mock()
        self.assertEqual(self.request('/mobile/api/pane-name', {'pane': '%12', 'name': ''})[0], 200)
        self.assertIn(['set-option', '-w', '-t', '%12', '-u', 'automatic-rename'], commands())
        self.run.reset_mock()
        self.run.side_effect = panes(2)
        self.assertEqual(self.request('/mobile/api/pane-name', {'pane': '%12', 'name': 'api'})[0], 200)
        self.assertIn(['set-option', '-w', '-t', '%12', 'pane-border-status', 'top', ';', 'set-option', '-w', '-t', '%12',
                       'pane-border-format', server.BORDER_FORMAT], commands())
        self.assertFalse(any(command[0] == 'rename-window' for command in commands()))  # several panes: the window keeps its name

    def test_names_and_review_links_read_every_tab_before_the_send_lock(self):
        # B1796: a scan of every tab can take seconds, and every chat send waits for that lock.
        tabs = [{'id': pane, 'tmux_session': '$1', 'label': 'web:0.0', 'agent': 'codex', 'writable': True, 'thread': CHAT}
                for pane in ('%12', '%13')]
        reads = []

        def scan(*_, **__):
            self.assertFalse(server.SEND_LOCK.locked())
            return tabs

        def read(pane, _thread, *, cached):
            self.assertTrue(server.SEND_LOCK.locked())
            reads.append(pane)
            return next(tab for tab in tabs if tab['id'] == pane)
        with patch.object(server, 'current_sessions', side_effect=scan), patch.object(server, 'send_target', side_effect=read), \
                patch.object(server, 'rename_agent', return_value=''), \
                patch.object(server.agent_tabs.review_links, 'add') as add:
            for path, body, panes in (
                    ('/mobile/api/pane-name', {'pane': '%12', 'name': 'api'}, ['%12']),
                    ('/mobile/api/rename', {'pane': '%12', 'name': 'api'}, ['%12']),
                    ('/mobile/api/review-link', {'worker': '%12', 'reviewer': '%13'}, ['%12', '%13'])):
                with self.subTest(path):
                    reads.clear()
                    self.assertEqual(self.request(path, body)[0], 200)
                    self.assertEqual(reads, panes)
        add.assert_called_once()

    def test_one_name_per_pane(self):
        claude = {'id': '%12', 'tmux_session': '$1', 'label': 'web:0.0', 'agent': 'claude', 'writable': True, 'thread': CHAT}
        self.entries.return_value = [claude, {'id': '%13', 'tmux_session': '$1', 'label': 'web:0.1', 'agent': 'shell'}]
        with patch.object(server, 'rename_agent', return_value='') as agent:
            self.assertEqual(self.request('/mobile/api/pane-name', {'pane': '%12', 'name': 'api'}), (200, {'pane': '%12', 'name': 'api'}))
            agent.assert_called_once_with(claude, 'api')
            self.assertFalse(any(call.args[0][1] == 'rename-session' for call in self.run.call_args_list))  # two panes: the session keeps its name
            agent.reset_mock()
            self.run.reset_mock()
            self.assertEqual(self.request('/mobile/api/rename', {'pane': '%12', 'name': 'shop'}), (200, {'session': '%12', 'name': 'shop'}))
            agent.assert_not_called()  # a session name with two panes is not the agent's name
            self.entries.return_value = [claude]
            agent.return_value = 'Claude is busy, so its own name did not change. Rename again when it is idle.'
            self.run.reset_mock()
            status, body = self.request('/mobile/api/rename', {'pane': '%12', 'name': 'shop'})
            self.assertEqual((status, body['note'][:15]), (200, 'Claude is busy,'))
            agent.assert_called_once_with(claude, 'shop')
            self.assertEqual(self.run.call_args.args[0][1:7], ['set-option', '-p', '-t', '%12', '@chat_name', 'shop'])

    def test_usage_summary_keeps_a_passed_reset_as_reported(self):
        windows = [{'label': '5h', 'name': 'Current session', 'percent': 12, 'resets_at': 200,
                    'period': 'session', 'headline': False, 'severity': 'normal'},
                   {'label': '7d', 'name': 'Current week (all models)', 'percent': 40, 'resets_at': 50,
                    'period': 'weekly', 'headline': True, 'severity': 'normal'}]
        with patch.object(paths, 'CACHE', self.root), patch.object(server, 'RATES_FILE', self.root / 'unused.json'):
            empty = server.usage_summary()
            self.assertEqual((empty['claude'], empty['codex'], empty['gemini']), (None, None, None))
            plan_usage.save('claude', {'reported_at': 45, 'source': 'live', 'session_limit': True, 'windows': windows})
            report = server.usage_summary()['claude']
            self.assertEqual(report['windows'], windows)

    def test_usage_summary_includes_google_gemini_quota_without_email(self):
        agy_cache = self.root / 'antigravity'
        agy_cache.mkdir(parents=True)
        with patch.object(paths, 'CACHE', self.root), patch.object(server, 'RATES_FILE', self.root / 'unused.json'):
            self.assertIsNone(server.usage_summary()['gemini'])
            # Non-Gemini buckets (3p-*) and model-specific sub-buckets do not duplicate Gemini Week/5h.
            (agy_cache / '11111111-2222-4333-8444-555555555555.json').write_text(json.dumps({
                'conversation_id': '11111111-2222-4333-8444-555555555555',
                'reported_at': 95,
                'email': 'private@example.com',
                'quota': {
                    'gemini-5h': {'remaining_fraction': 0.25, 'reset_time': '1970-01-01T00:05:00Z'},
                    'gemini-weekly': {'remaining_fraction': 0.7, 'reset_time': 200},
                    'gemini-argon-wtu-weekly': {'remaining_fraction': 0.0, 'reset_time': 250},
                    '3p-weekly': {'remaining_fraction': 0.1, 'reset_time': 250},
                },
            }))
            report = server.usage_summary()['gemini']
            self.assertEqual(report, {
                'windows': [
                    {'label': '7d', 'name': 'Weekly limit', 'percent': 30.0, 'resets_at': 200,
                     'period': 'weekly', 'headline': False, 'severity': None},
                    {'label': '5h', 'name': '5h limit', 'percent': 75.0, 'resets_at': 300.0,
                     'period': 'five_hour', 'headline': True, 'severity': None},
                ],
                'reported_at': 95,
                'source': 'saved',
                'session_limit': True,
            })
            self.assertNotIn('@', json.dumps(report))

    def test_gemini_cli_fallback_throttles_refreshes_and_keeps_email_out(self):
        payload = {
            'status': 'SUCCESS',
            'email': 'private@example.com',
            'command': {
                'name': 'usage',
                'data': {
                    'groups': [
                        {
                            'name': 'Gemini Models',
                            'buckets': [
                                {'id': 'gemini-5h', 'name': 'Five Hour Limit Remaining', 'window': '5h',
                                 'remaining_fraction': 0.86, 'reset_time': '2026-12-11T07:57:45Z'},
                                {'id': 'gemini-weekly', 'name': 'Weekly Limit Remaining', 'window': 'weekly',
                                 'remaining_fraction': 0.83, 'reset_time': '2026-12-17T08:08:39Z'},
                                {'id': 'gemini-argon-wtu-weekly', 'name': 'Argon Weekly', 'window': 'weekly',
                                 'remaining_fraction': 0.1, 'reset_time': '2026-12-17T08:08:39Z'},
                            ],
                        },
                        {
                            'name': 'Partner Models',
                            'buckets': [
                                {'id': '3p-weekly', 'name': 'Weekly', 'window': 'weekly',
                                 'remaining_fraction': 0.2, 'reset_time': '2026-12-17T08:08:39Z'},
                            ],
                        },
                    ],
                },
            },
        }
        calls = []

        def ask():
            calls.append(len(calls) + 1)
            return payload

        agy_cache = self.root / 'antigravity'
        agy_cache.mkdir(parents=True)
        with (patch.object(paths, 'CACHE', self.root), patch.object(server, 'RATES_FILE', self.root / 'unused.json'),
              patch.dict(server.antigravity._gemini_usage_cache, {}, clear=True)):
            # Without Google sign-in token, fallback does not invoke agy.
            res = server.antigravity.check_gemini_usage(600, now=1000, ask=ask, available=lambda: False)
            self.assertEqual(calls, [])
            self.assertIsNone(res['report'])
            self.assertIsNone(res['error'])

            # Fresh status report (< 10 min) satisfies passive check without calling agy.
            server.antigravity._gemini_usage_cache.clear()
            (agy_cache / '11111111-2222-4333-8444-555555555555.json').write_text(json.dumps({
                'reported_at': 950,
                'quota': {'gemini-weekly': {'remaining_fraction': 0.5, 'reset_time': 2000}},
            }))
            res = server.antigravity.check_gemini_usage(600, now=1000, ask=ask, available=lambda: True)
            self.assertEqual(calls, [])
            self.assertEqual(res['report']['source'], 'saved')

            # Once status report is older than 10 min, fallback calls agy usage --json once.
            res = server.antigravity.check_gemini_usage(600, now=1600, ask=ask, available=lambda: True)
            self.assertEqual(len(calls), 1)
            self.assertEqual(res['report']['source'], 'live')
            self.assertEqual([(w['label'], w['period'], w['percent']) for w in res['report']['windows']], [
                ('7d', 'weekly', 17.0),
                ('5h', 'five_hour', 14.0),
            ])
            self.assertNotIn('@', json.dumps(res))

            # Within 10 min passive window, no second call.
            server.antigravity.check_gemini_usage(600, now=1800, ask=ask, available=lambda: True)
            self.assertEqual(len(calls), 1)

            # Manual Refresh (30 s) is throttled inside 30 s, then runs after 30 s.
            server.antigravity.check_gemini_usage(30, now=1620, ask=ask, available=lambda: True)
            self.assertEqual(len(calls), 1)
            server.antigravity.check_gemini_usage(30, now=1635, ask=ask, available=lambda: True)
            self.assertEqual(len(calls), 2)

            # Errors never leak email addresses.
            def fail_with_email():
                raise RuntimeError('token failed for private@example.com')

            err = server.antigravity.check_gemini_usage(30, now=1700, ask=fail_with_email, available=lambda: True)
            self.assertIsNotNone(err['error'])
            self.assertNotIn('@', err['error'])

    def test_ask_gemini_usage_strips_paid_env_vars_and_uses_google_signin_only(self):
        token = self.root / '.gemini/antigravity-cli/antigravity-oauth-token'
        token.parent.mkdir(parents=True)
        token.write_text(json.dumps({'id_token_email': 'user@example.com'}))
        fake_env = {'PATH': '/usr/bin', 'HOME': str(self.root), 'GEMINI_API_KEY': 'secret',
                    'GOOGLE_API_KEY': 'secret2', 'GOOGLE_APPLICATION_CREDENTIALS': '/tmp/sa.json',
                    'GOOGLE_CLOUD_PROJECT': 'proj', 'AGY_CLI_CUSTOM': '1'}
        captured = {}

        def fake_run(cmd, **kwargs):
            captured['cmd'] = cmd
            captured['kwargs'] = kwargs
            return subprocess.CompletedProcess(cmd, 0, stdout='{"groups": []}', stderr='')

        with (patch.dict(os.environ, fake_env, clear=True),
              patch.object(server.antigravity.antigravity_provider, 'agy_binary', return_value='/usr/local/bin/agy'),
              patch.object(server.antigravity.subprocess, 'run', side_effect=fake_run)):
            self.assertEqual(server.antigravity.ask_gemini_usage(timeout=9), {'groups': []})
        self.assertEqual(captured['cmd'], ['/usr/local/bin/agy', 'usage', '--json'])
        self.assertEqual(captured['kwargs']['timeout'], 9)
        for forbidden in ('GEMINI_API_KEY', 'GOOGLE_API_KEY', 'GOOGLE_APPLICATION_CREDENTIALS',
                          'GOOGLE_CLOUD_PROJECT', 'AGY_CLI_CUSTOM'):
            self.assertNotIn(forbidden, captured['kwargs']['env'])

    def test_ensure_status_line_adds_when_missing_and_preserves_existing(self):
        agy_dir = self.root / '.gemini/antigravity-cli'
        settings = agy_dir / 'settings.json'
        script = self.root / 'server/antigravity_status.py'

        # Not installed -> does nothing.
        self.assertFalse(server.antigravity.ensure_status_line(self.root, binary=None, script=script))
        self.assertFalse(settings.exists())

        # Installed, settings.json exists with model + trustedWorkspaces and no statusLine -> adds statusLine.
        agy_dir.mkdir(parents=True)
        settings.write_text(json.dumps({'model': 'gemini-4-neon', 'trustedWorkspaces': ['/tmp/ws']}, indent=2) + '\n')
        self.assertTrue(server.antigravity.ensure_status_line(self.root, binary='/usr/bin/agy', script=script))
        updated = json.loads(settings.read_text())
        self.assertEqual(updated['model'], 'gemini-4-neon')
        self.assertEqual(updated['trustedWorkspaces'], ['/tmp/ws'])
        self.assertEqual(updated['statusLine'], {
            'type': 'command',
            'command': f'{server.antigravity.sys.executable} {script}',
            'enabled': True,
            'stack_with_default': True,
        })
        self.assertTrue(settings.with_name('settings.json.before-tether').exists())

        # Existing statusLine is never changed.
        custom = json.dumps({'model': 'gemini-4-neon', 'statusLine': {'type': 'command', 'command': 'custom-bar'}})
        settings.write_text(custom)
        self.assertFalse(server.antigravity.ensure_status_line(self.root, binary='/usr/bin/agy', script=script))
        self.assertEqual(settings.read_text(), custom)

    def test_newest_codex_report_wins_and_old_labels_are_normalized(self):
        rates = self.root / 'codex_rates.json'
        sessions = paths.CODEX / 'sessions'
        sessions.mkdir(parents=True)
        rollout = sessions / 'rollout-current.jsonl'
        older_rollout = sessions / 'rollout-rewritten.jsonl'

        def record(percent, stamp):
            primary = {'used_percent': percent, 'window_minutes': 10080, 'resets_at': 300} if percent is not None else None
            return json.dumps({'timestamp': stamp, 'payload': {'type': 'token_count',
                               'rate_limits': {'primary': primary, 'secondary': None}}})

        rollout.write_text('\n'.join((record(50, 75), record(None, 99))))
        older_rollout.write_text(record(65, 60))
        os.utime(rollout, (100, 100))
        os.utime(older_rollout, (101, 101))
        saved = {'reported_at': '1970-01-01T00:01:10Z', 'windows': [
            {'label': '168h', 'percent': 48, 'resets_at': 300}, {'label': '5h', 'percent': 0}]}
        rates.write_text(json.dumps(saved))
        weekly = {'label': '7d', 'name': 'Weekly limit', 'percent': 50, 'resets_at': 300,
                  'period': 'weekly', 'headline': True, 'severity': None}
        with patch.object(paths, 'CACHE', self.root), patch.object(server, 'RATES_FILE', rates):
            plan_usage.save('codex', {'windows': [dict(weekly, percent=30)], 'reported_at': 65,
                                     'source': 'live', 'session_limit': False})
            found = server.usage_summary()['codex']
            self.assertEqual(found, {'windows': [weekly], 'reported_at': 75, 'source': 'saved', 'session_limit': False})
            saved['reported_at'] = 76
            rates.write_text(json.dumps(saved))
            found = server.usage_summary()['codex']
            self.assertEqual(found['windows'][0], dict(weekly, percent=48))
            self.assertEqual(found['windows'][1]['period'], 'five_hour')
            self.assertTrue(found['session_limit'])
            live = {'windows': [dict(weekly, percent=92)], 'reported_at': 76, 'source': 'live', 'session_limit': False}
            plan_usage.save('codex', live)
            self.assertEqual(server.usage_summary()['codex'], live)

    def test_passive_usage_starts_no_check_and_drops_an_error_older_than_the_figure(self):
        refuse = Mock(side_effect=AssertionError('a passive read started a check'))
        with (patch.object(paths, 'CACHE', self.root), patch.object(server, 'RATES_FILE', self.root / 'unused.json'),
              patch.object(server, '_check_plan_usage', refuse),
              patch.object(server.claude_probe, 'usage_status', return_value=(150, 'claude failed')),
              patch.object(server.live_usage, 'usage_status', return_value=(150, 'codex failed'))):
            for agent, reported in (('claude', 100), ('codex', 200)):
                plan_usage.save(agent, {'reported_at': reported, 'source': 'live', 'session_limit': False, 'windows': []})
            self.assertEqual(server.usage_summary()['live_errors'], {'claude': 'claude failed'})

    def test_usage_watch_checks_again_after_a_reset_and_survives_a_failure(self):
        waits = []

        def ticks(replies, now=1000):
            """The max_age of each check in one tick of the watch per reply."""
            ages, left = [], list(replies)
            waits.clear()

            def check(age):
                ages.append(age)
                if isinstance(left[0], Exception):
                    raise left[0]
                return left[0]

            def sleep(seconds):
                waits.append(seconds)
                left.pop(0)
                if not left:
                    raise SystemExit
            with (patch.dict(server.USAGE_CHECKS, codex=check), patch.object(server.sys, 'stderr', io.StringIO()),
                  patch.object(server, 'time', Mock(time=lambda: now, sleep=sleep)), self.assertRaises(SystemExit)):
                server.watch_usage('codex')
            return ages
        reply = lambda at, reset, error=None: {'at': at, 'error': error, 'report': {'windows': [{'resets_at': reset}, {'resets_at': None}]}}
        self.assertEqual(ticks([reply(900, 1100)]), [120])
        self.assertEqual(ticks([reply(900, 990)]), [120, 60])  # the reset passed after the last check
        self.assertEqual(ticks([reply(995, 990)]), [120, 60])  # that reply can still be from before the reset
        self.assertEqual(ticks([reply(990, 900)]), [120])  # checked well after the reset: no loop
        self.assertEqual(ticks([reply(900, 990, 'failed')]), [120])  # a failure keeps its backoff
        self.assertEqual(ticks([OSError('gone'), {'at': 900, 'error': None, 'report': None}]), [120, 120])
        self.assertEqual(waits, [120, 15])  # an unexpected error is in no cache: the next tick must not start the agent again
        with server.saved_accounts.LOCKS['codex']:
            self.assertEqual(ticks([reply(900, 990)]), [])  # an account switch is running

    def test_usage_endpoint_selects_passive_poll_or_live_refresh(self):
        with patch.object(server, 'usage_summary', return_value={}) as summary:
            self.assertEqual(self.request('/mobile/api/usage', method='GET'), (200, {}))
            summary.assert_called_once_with(live_age=None)
            summary.reset_mock()
            self.assertEqual(self.request('/mobile/api/usage?live=1', method='GET'), (200, {}))
            summary.assert_called_once_with(live_age=30)

    def test_split_rejects_bad_input_and_reports_tmux_errors(self):
        for body in ({}, {'session': '%12'}, {'session': '%12', 'direction': 'left'}, {'session': '$1', 'direction': 'right'},
                     {'session': '%99', 'direction': 'right'}, {'session': 12, 'direction': 'down'}):
            self.assertEqual(self.request('/mobile/api/split', body)[0], 400)
        self.run.assert_not_called()
        self.run.return_value = subprocess.CompletedProcess([], 1, stdout='', stderr='no space for new pane')
        status, body = self.request('/mobile/api/split', {'session': '%12', 'direction': 'down'})
        self.assertEqual((status, body['error']), (503, 'no space for new pane'))
        self.run.side_effect = subprocess.TimeoutExpired('tmux', 5)
        self.assertEqual(self.request('/mobile/api/split', {'session': '%12', 'direction': 'down'})[0], 503)

    def test_split_keeps_fallback_error_and_pane_confirmation(self):
        self.run.return_value = subprocess.CompletedProcess([], 1, stdout='', stderr='')
        status, body = self.request('/mobile/api/split', {'session': '%12', 'direction': 'right'})
        self.assertEqual((status, body['error']), (503, 'Could not split the pane.'))
        for output in ('', '@13\n', '%13\n%14\n'):
            with self.subTest(output=output):
                self.run.side_effect = [
                    subprocess.CompletedProcess([], 0, stdout='@7\t/work\n', stderr=''),
                    subprocess.CompletedProcess([], 0, stdout='latest\t120\t40\n', stderr=''),
                    subprocess.CompletedProcess([], 0, stdout=output, stderr=''),
                ]
                status, body = self.request('/mobile/api/split', {'session': '%12', 'direction': 'right'})
                self.assertEqual((status, body['error']), (503, 'Pane creation could not be confirmed.'))

    def test_split_rejects_unconfirmed_source_window(self):
        for output in ('', '%12\t/work\n', '@7', '@7x\t/work\n'):
            with self.subTest(output=output):
                self.run.reset_mock()
                self.run.return_value = subprocess.CompletedProcess([], 0, stdout=output, stderr='')
                status, body = self.request('/mobile/api/split', {'session': '%12', 'direction': 'down'})
                self.assertEqual((status, body['error']), (503, 'Could not split the pane.'))
                self.assertEqual(self.run.call_count, 1)

    def test_new_post_routes_use_auth_origin_and_header_guards(self):
        for route in ('/mobile/api/split', '/mobile/api/resume'):
            self.assertIsNone(self.request(route, {}, denied=True))
            for headers in ({'Origin': 'https://evil.test'}, {'X-Codex-Mobile': ''}):
                self.assertEqual(self.request(route, {}, headers=headers)[0], 403)
        self.run.assert_not_called()
        self.entries.assert_not_called()

    def test_history_titles_cwd_live_order_and_limit(self):
        self.enterContext(patch.object(server.Path, 'home', return_value=Path('/Users/test')))
        older = self.transcript([{'type': 'user', 'cwd': '/Users/test', 'message': {'content': 'first'}},
                                 {'type': 'custom-title', 'customTitle': 'Old'},
                                 {'type': 'summary', 'summary': 'Summary'},
                                 {'type': 'ai-title', 'aiTitle': 'Newest'}])
        os.utime(older, (1, 1))
        self.transcript([{'type': 'user', 'message': {'content': '<command-name>ignore</command-name>\n hello   world'}}], OTHER)
        status, body = self.request('/mobile/api/history', method='GET')
        self.assertEqual(status, 200)
        chats = body['chats']
        self.assertEqual([chat['id'] for chat in chats], [OTHER, CHAT])
        self.assertEqual(chats[0]['title'], 'hello world')
        self.assertIsNone(chats[0]['dir'])
        self.assertFalse(chats[0]['live'])
        self.assertEqual((chats[1]['title'], chats[1]['dir'], chats[1]['live']), ('Newest', '~', True))
        self.assertTrue(chats[1]['time'].endswith('+00:00'))
        self.assertEqual(len(self.request('/mobile/api/history?limit=1', method='GET')[1]['chats']), 1)
        for limit in ('0', '101', 'nope'):
            self.assertEqual(self.request('/mobile/api/history?limit=' + limit, method='GET')[0], 400)
        self.assertIsNone(self.request('/mobile/api/history', method='GET', denied=True))

    def test_history_bounded_reads_cache_and_invalidation(self):
        path = self.transcript([{'type': 'user', 'cwd': '/old', 'message': {'content': 'First'}}])
        with path.open('ab') as stream:
            stream.write(b'x' * 200000 + b'\n{bad json}\nnull\n{"type": []}\n')
            stream.write(json.dumps({'type': 'custom-title', 'customTitle': 'Tail title', 'cwd': '/new'}).encode() + b'\n')
        with patch('builtins.open', wraps=open) as opened:
            self.assertEqual(history.recent_chats()[0]['title'], 'Tail title')
            self.assertEqual(history.recent_chats()[0]['cwd'], '/new')
            opened.assert_called_once()
        with patch('builtins.open', side_effect=AssertionError('cached files must not be read')):
            self.assertEqual(history.recent_chats()[0]['title'], 'Tail title')
        with path.open('a') as stream:
            stream.write(json.dumps({'type': 'ai-title', 'aiTitle': 'Updated'}) + '\n')
        self.assertEqual(history.find_chat(CHAT)['title'], 'Updated')
        # Enforce byte bounds, including on large files.
        real_open = open
        reads = []
        class Reader:
            def __init__(self, file):
                self.file = file
            def __enter__(self):
                return self
            def __exit__(self, *args):
                self.file.close()
            def seek(self, *args):
                return self.file.seek(*args)
            def read(self, size):
                reads.append(size)
                return self.file.read(size)
        history._previews.clear()
        with patch('builtins.open', side_effect=lambda *args: Reader(real_open(*args))):
            history.recent_chats()
        self.assertEqual(reads, [65536, 65536])

    def test_history_skips_subfolders_and_non_chat_files(self):
        sub = self.project / 'subagents'
        sub.mkdir()
        (sub / (CHAT + '.jsonl')).write_text('{}\n')
        (self.project / 'notes.jsonl').write_text('{}\n')
        self.assertEqual(history.recent_chats(), [])
        self.assertIsNone(history.find_chat(CHAT))
        path = self.transcript([{'type': 'user', 'isMeta': True, 'message': {'content': 'Skip'}},
                                {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'content': 'Skip'}]}},
                                {'type': 'user', 'message': {'content': [{'type': 'text', 'text': 'word ' * 30}]}}])
        self.assertEqual(len(history.recent_chats()[0]['title']), 80)
        path.unlink()
        self.assertIsNone(history.find_chat(CHAT))

    def test_resume_uses_transcript_cwd_literal_text_enter_and_session_id(self):
        self.entries.return_value = []
        self.transcript([{'cwd': str(self.root)}])
        self.mock_resume_tmux(subprocess.CompletedProcess([], 0, stdout='%13\n', stderr=''),
                              subprocess.CompletedProcess([], 0), subprocess.CompletedProcess([], 0),
                              subprocess.CompletedProcess([], 0, stdout='$7\n'))
        self.assertEqual(self.request('/mobile/api/resume', {'id': CHAT, 'name': 'past-chat'}),
                         (201, {'session': '$7', 'pane': '%13', 'name': 'past-chat'}))
        commands = [call.args[0] for call in self.run.call_args_list]
        self.assertEqual(commands, [OWNER_READ,
                                    [paths.TMUX, 'new-session', '-d', '-s', 'past-chat', '-c', str(self.root), '-P', '-F', '#{pane_id}'],
                                    [paths.TMUX, 'send-keys', '-t', '%13', '-l', 'claude --resume ' + CHAT],
                                    [paths.TMUX, 'send-keys', '-t', '%13', 'Enter'],
                                    [paths.TMUX, 'display-message', '-p', '-t', '%13', '#{session_id}']])
        self.entries.assert_called_once()

    def test_resume_validation_fallback_duplicate_and_failures(self):
        self.entries.return_value = []
        self.mock_resume_tmux()
        for identifier in ('../bad', '', None, 123):
            self.assertEqual(self.request('/mobile/api/resume', {'id': identifier, 'name': 'ok'})[0], 400)
        self.run.assert_not_called()
        self.assertEqual(self.request('/mobile/api/resume', {'id': CHAT, 'name': 'ok'})[0], 404)
        self.assertEqual([call.args[0] for call in self.run.call_args_list], [OWNER_READ])
        self.run.reset_mock()
        self.transcript([{'cwd': str(self.root / 'missing')}])
        for name in ('../bad', '-bad', '', 'x' * 65, None):
            self.assertEqual(self.request('/mobile/api/resume', {'id': CHAT, 'name': name})[0], 400)
        self.run.assert_not_called()
        for error, status in [('duplicate session: ok', 409), ('no server running', 503)]:
            self.run.return_value = subprocess.CompletedProcess([], 1, stdout='', stderr=error)
            self.assertEqual(self.request('/mobile/api/resume', {'id': CHAT, 'name': 'ok'})[0], status)
            self.assertEqual(self.run.call_args.args[0][6], str(paths.HOME))
        self.mock_resume_tmux(subprocess.TimeoutExpired('tmux', 5))
        self.assertEqual(self.request('/mobile/api/resume', {'id': CHAT, 'name': 'ok'})[0], 503)

    def test_codex_history_interactive_rows_titles_and_search_text(self):
        ids = [f'00000000-0000-0000-0000-{number:012x}' for number in range(10)]
        self.codex_database([
            {'id': ids[0], 'name': '  My\n name  ', 'title': 'ignored', 'first_user_message': 'search ' * 60},
            {'id': ids[1], 'source': 'vscode', 'name': ' ', 'title': ' A\t title '},
            {'id': ids[2], 'title': None, 'first_user_message': ' first\n user ' + 'x' * 90},
            {'id': ids[3], 'title': 'Plain title'},
            {'id': ids[4], 'source': 'exec'},
            {'id': ids[5], 'source': 'subagent'},
            {'id': ids[6], 'source': '{"subagent":{"thread_spawn":{}}}'},
            {'id': ids[7], 'archived': 1},
            {'id': ids[8], 'title': None},  # an empty thread has no text at all
            {'id': ids[9], 'source': 'other'},
        ])
        self.transcript([{'type': 'user', 'message': {'content': 'Claude text'}}])
        chats = history.all_chats()
        codex = [chat for chat in chats if chat['agent'] == 'codex']
        self.assertEqual([chat['id'] for chat in codex], ids[:4])
        self.assertEqual([chat['title'] for chat in codex], ['My name', 'A title', ('first user ' + 'x' * 90)[:80], 'Plain title'])
        self.assertEqual(codex[0]['text'], ('search ' * 60)[:300])
        self.assertEqual(codex[0]['time'], '1970-01-01T00:00:01+00:00')
        self.assertEqual(codex[0]['cwd'], str(self.root))
        self.assertEqual(history.find_chat(ids[0], agent='codex'), codex[0])
        for identifier in ids[4:]:
            self.assertIsNone(history.find_chat(identifier, agent='codex'))
        self.assertEqual(chats[0]['agent'], 'claude')
        self.assertEqual(chats[0]['text'], 'Claude text')
        self.run.assert_not_called()

    def test_codex_history_missing_unreadable_and_older_schemas(self):
        self.assertEqual(history.all_chats(), [])
        self.assertIsNone(history.find_chat(CHAT, agent='codex'))
        columns = {'id': 'TEXT', 'cwd': 'TEXT', 'title': 'TEXT', 'updated_at_ms': 'INT',
                   'archived': 'INT', 'source': 'TEXT'}
        self.codex_database([{'title': 'Old title'}, {'id': OTHER, 'source': 'exec'}], columns, version=9)
        self.assertEqual([chat['title'] for chat in history.all_chats()], ['Old title'])
        # Choose the newest schema number, as agents.codex_database does.
        self.codex_database([{'name': 'New title'}], version=10)
        self.assertEqual(history.find_chat(CHAT, agent='codex')['title'], 'New title')
        self.codex_database([{}], {'id': 'TEXT', 'cwd': 'TEXT'}, version=11)
        chat = history.find_chat(CHAT, agent='codex')
        self.assertEqual((chat['title'], chat['text'], chat['time']), (CHAT, '', None))
        self.codex_database([{}], {'cwd': 'TEXT'}, version=12)
        self.assertEqual(history.all_chats(), [])
        (paths.CODEX / 'state_13.sqlite').write_bytes(b'not a database')
        self.assertEqual(history.all_chats(), [])
        self.assertIsNone(history.find_chat(CHAT, agent='codex'))
        with patch.object(history.sqlite3, 'connect', side_effect=sqlite3.OperationalError('unreadable')):
            self.assertEqual(history.all_chats(), [])

    def test_all_claude_chats_and_long_first_user_text(self):
        for number in range(35):
            identifier = f'00000000-0000-0000-0000-{number:012x}'
            self.transcript([{'type': 'user', 'isSidechain': True, 'message': {'content': 'skip'}},
                             {'type': 'user', 'message': {'content': 'a' * 90 + ' hidden ' + 'b' * 240}}], identifier)
        self.assertEqual(len(history.all_chats()), 35)
        self.assertEqual(len(history.recent_chats()), 30)
        chat = history.all_chats()[0]
        self.assertEqual(chat['title'], 'a' * 80)
        self.assertEqual(len(chat['text']), 300)
        self.assertIn('hidden', chat['text'])
        self.assertEqual(len(history.search_chats(history.all_chats(), q='hidden')), 35)

    def test_search_chats_terms_agent_state_and_displayed_directory(self):
        chats = [dict(id=CHAT, agent='claude', title='Build API', text='Hidden NEEDLE', cwd='/Users/test/app', time='2026-01-01'),
                 dict(id=OTHER, agent='codex', title='Build tests', text='needle', cwd='/Users/test/other', time='2026-02-01'),
                 dict(id='third', agent='codex', title='API', text='', cwd=None, time=None)]
        self.assertEqual(history.search_chats(chats), [chats[1], chats[0], chats[2]])
        self.assertEqual(history.search_chats(chats, q='  BUILD\tneedle APP '), [chats[0]])
        self.assertEqual(history.search_chats(chats, q='build absent'), [])
        self.assertEqual(history.search_chats(chats, agent='codex'), [chats[1], chats[2]])
        self.assertEqual(history.search_chats(chats, state='open', live={OTHER}), [chats[1]])
        self.assertEqual(history.search_chats(chats, state='closed', live={OTHER}), [chats[0], chats[2]])
        self.assertEqual(history.search_chats(chats, dir='~/app', display_dir=lambda cwd: server.home_path(cwd)), [])
        with patch.object(server.Path, 'home', return_value=Path('/Users/test')):
            self.assertEqual(history.search_chats(chats, dir='~/app', display_dir=server.home_path), [chats[0]])

    def test_history_route_paging_counts_and_directory_filters(self):
        chats = [dict(id=CHAT, agent='claude', title='API one', text='secret', cwd='/Users/test/a', time='2026-04-01'),
                 dict(id=OTHER, agent='codex', title='API two', text='secret', cwd='/Users/test/a', time='2026-03-01'),
                 dict(id='third', agent='codex', title='API three', text='secret', cwd='/Users/test/b', time='2026-02-01'),
                 dict(id='fourth', agent='claude', title='API four', text='secret', cwd=None, time='2026-01-01'),
                 dict(id='fifth', agent='claude', title='Unrelated', text='', cwd='/Users/test/z', time='2026-05-01')]
        with patch.object(history, 'all_chats', return_value=chats), \
                patch.object(server.Path, 'home', return_value=Path('/Users/test')):
            def get(**query):
                status, body = self.request('/mobile/api/history?' + urlencode(query), method='GET')
                self.assertEqual(status, 200)
                return body
            body = get(q='api', limit=2)
            self.assertEqual((body['total'], body['next']), (4, 2))
            self.assertEqual(body['counts'], {'all': 4, 'claude': 2, 'codex': 2})
            self.assertEqual(body['dirs'], [{'dir': '~/a', 'count': 2, 'temporary': False}, {'dir': '~/b', 'count': 1, 'temporary': False}])
            self.assertEqual(body['chats'][0], dict(id=CHAT, agent='claude', title='API one', dir='~/a',
                                                  time='2026-04-01', live=True, pane='%12'))
            self.assertIsNone(body['chats'][1]['pane'])
            self.assertFalse(body['chats'][1]['live'])
            self.assertTrue(all(set(chat) == {'id', 'agent', 'title', 'dir', 'time', 'live', 'pane'} for chat in body['chats']))
            page = get(q='api', limit=2, offset=body['next'])
            self.assertEqual((page['total'], page['next']), (4, None))
            self.assertEqual([chat['id'] for chat in page['chats']], ['third', 'fourth'])
            self.assertEqual(get(offset=99)['chats'], [])
            body = get(q='api', agent='codex', dir='~/b')
            self.assertEqual([chat['id'] for chat in body['chats']], ['third'])
            self.assertEqual(body['counts'], {'all': 1, 'claude': 0, 'codex': 1})
            self.assertEqual(body['dirs'], [{'dir': '~/a', 'count': 1, 'temporary': False}, {'dir': '~/b', 'count': 1, 'temporary': False}])
            body = get(q='api', agent='codex', dir='~/a', state='closed')
            self.assertEqual(body['counts'], {'all': 1, 'claude': 0, 'codex': 1})
            self.assertEqual(body['dirs'], [{'dir': '~/a', 'count': 1, 'temporary': False}, {'dir': '~/b', 'count': 1, 'temporary': False}])
            body = get(q='api', agent='codex', state='open')
            self.assertEqual(body['chats'], [])
            self.assertEqual(body['counts'], {'all': 1, 'claude': 1, 'codex': 0})
            self.assertEqual(body['dirs'], [])
            self.assertEqual(get(q='secret')['total'], 4)
        self.run.assert_not_called()

    def test_history_route_bad_parameters_query_cap_and_uncapped_directories(self):
        for query in ('limit=', 'limit=0', 'limit=101', 'limit=x', 'offset=-1', 'offset=1.2',
                      'offset=', 'offset=x', 'agent=', 'agent=exec', 'state=', 'state=live'):
            with self.subTest(query=query):
                status, body = self.request('/mobile/api/history?' + query, method='GET')
                self.assertEqual(status, 400)
                self.assertIn('error', body)
        chats = [dict(id=str(number), agent='claude', title='x' * 200, text='', cwd=f'/app/{number:02}', time='')
                 for number in range(35)]
        with patch.object(history, 'all_chats', return_value=chats):
            _, body = self.request('/mobile/api/history?' + urlencode({'q': 'x' * 200 + 'missing'}), method='GET')
        self.assertEqual(body['total'], 35)
        self.assertEqual(len(body['chats']), 30)
        self.assertEqual(len(body['dirs']), 35)
        self.assertEqual(body['dirs'][0], {'dir': '/app/00', 'count': 1, 'temporary': False})
        self.run.assert_not_called()

    def hidden_history(self):
        status, body = self.request('/mobile/api/history', method='GET')
        self.assertEqual(status, 200)
        return body

    def hide(self, **body):
        self.assertEqual(self.request('/mobile/api/history/hide', body), (200, {'ok': True}))

    def test_history_default_hides_temporary_chats_from_all_lists(self):
        chats = [dict(id=CHAT, agent='claude', title='Keep', cwd='/Users/test/app', time=None),
                 dict(id=OTHER, agent='codex', title='Temporary', cwd='/tmp/work', time=None)]
        self.entries.return_value = []
        self.assertFalse(server.prefs_sync.FILE.with_name('chat-hidden.json').exists())
        with patch.object(history, 'all_chats', return_value=chats), \
                patch.object(server.Path, 'home', return_value=Path('/Users/test')):
            body = self.hidden_history()
            self.assertEqual([chat['id'] for chat in body['chats']], [CHAT])
            self.assertEqual(body['dirs'], [{'dir': '~/app', 'count': 1, 'temporary': False}])
            self.assertEqual(body['counts'], {'all': 1, 'claude': 1, 'codex': 0})
            self.assertEqual((body['temporary'], body['hiddenCount']), ('hidden', 1))
            _, filtered = self.request('/mobile/api/history?agent=claude&q=Keep', method='GET')
            self.assertEqual(filtered['hiddenCount'], 1)
        self.run.assert_not_called()

    def test_history_default_without_temporary_chats_has_no_hidden_count(self):
        chats = [dict(id=CHAT, agent='claude', title='Keep', cwd='/Users/test/app', time=None)]
        self.entries.return_value = []
        self.assertFalse(server.prefs_sync.FILE.with_name('chat-hidden.json').exists())
        with patch.object(history, 'all_chats', return_value=chats):
            body = self.hidden_history()
        self.assertEqual((body['temporary'], body['hiddenCount']), ('hidden', 0))
        self.assertEqual([chat['id'] for chat in body['chats']], [CHAT])
        self.run.assert_not_called()

    def test_history_saved_collapsed_mode_keeps_temporary_chats_listed(self):
        chats = [dict(id=CHAT, agent='claude', title='Temporary', cwd='/tmp/work', time=None)]
        self.entries.return_value = []
        file = server.prefs_sync.FILE.with_name('chat-hidden.json')
        saved = json.dumps({'temporary': 'collapsed'})
        file.write_text(saved)
        with patch.object(history, 'all_chats', return_value=chats):
            body = self.hidden_history()
        self.assertEqual((body['temporary'], body['hiddenCount']), ('collapsed', 0))
        self.assertEqual([chat['id'] for chat in body['chats']], [CHAT])
        self.assertEqual(body['dirs'], [{'dir': '/tmp/work', 'count': 1, 'temporary': True}])
        self.assertEqual(file.read_text(), saved)
        self.run.assert_not_called()

    def test_history_default_keeps_live_temporary_chats_listed(self):
        chats = [dict(id=CHAT, agent='claude', title='Live', cwd='/tmp/work', time=None)]
        self.assertFalse(server.prefs_sync.FILE.with_name('chat-hidden.json').exists())
        with patch.object(history, 'all_chats', return_value=chats):
            body = self.hidden_history()
        self.assertEqual((body['temporary'], body['hiddenCount']), ('hidden', 1))
        self.assertEqual([chat['id'] for chat in body['chats']], [CHAT])
        self.assertTrue(body['chats'][0]['live'])
        self.assertEqual(body['dirs'], [{'dir': '/tmp/work', 'count': 1, 'temporary': True}])
        self.assertEqual(body['counts'], {'all': 1, 'claude': 1, 'codex': 0})
        self.run.assert_not_called()

    def test_hide_chat_updates_all_history_fields_and_preserves_transcript(self):
        transcript = self.transcript([{'type': 'user', 'cwd': '/Users/test/app',
                                       'message': {'content': 'Keep these bytes'}}])
        before = transcript.read_bytes()
        self.entries.return_value = []
        initial = self.hidden_history()
        self.assertEqual(initial['total'], 1)
        self.hide(kind='chat', agent='claude', id=CHAT, hidden=True)
        hidden = self.hidden_history()
        self.assertEqual((hidden['chats'], hidden['total'], hidden['next'], hidden['dirs']), ([], 0, None, []))
        self.assertEqual(hidden['counts'], {'all': 0, 'claude': 0, 'codex': 0})
        self.assertEqual(hidden['hiddenCount'], 1)
        self.assertEqual(transcript.read_bytes(), before)
        state_file = server.prefs_sync.FILE.with_name('chat-hidden.json')
        self.assertEqual(state_file.stat().st_mode & 0o777, 0o600)
        self.hide(kind='chat', agent='claude', id=CHAT, hidden=False)
        self.assertEqual(self.hidden_history(), initial)
        self.run.assert_not_called()

    def test_live_chats_remain_visible_for_every_hide_kind(self):
        chats = [dict(id=CHAT, agent='claude', title='Live', cwd='/tmp/live', time=None)]
        with patch.object(history, 'all_chats', return_value=chats):
            self.hide(kind='chat', agent='claude', id=CHAT, hidden=True)
            self.hide(kind='dir', dir='/tmp/live', hidden=True)
            self.hide(kind='temporary', mode='hidden')
            body = self.hidden_history()
        self.assertEqual(body['total'], 1)
        self.assertTrue(body['chats'][0]['live'])
        self.assertEqual(body['hiddenCount'], 3)
        self.assertEqual(body['dirs'], [{'dir': '/tmp/live', 'count': 1, 'temporary': True}])

    def test_hide_folder_and_temporary_filter_before_search_and_paging(self):
        self.hide(kind='temporary', mode='collapsed')
        chats = [dict(id=CHAT, agent='claude', title='Folder', cwd='/Users/test/app', time=None),
                 dict(id=OTHER, agent='codex', title='Temporary', cwd='/tmp/work', time=None),
                 dict(id='third', agent='codex', title='Keep', cwd='/tmpfoo', time=None)]
        self.entries.return_value = []
        with patch.object(history, 'all_chats', return_value=chats), \
                patch.object(server.Path, 'home', return_value=Path('/Users/test')):
            initial = self.hidden_history()
            self.assertEqual(initial['temporary'], 'collapsed')
            self.assertEqual(initial['hiddenCount'], 0)
            self.assertEqual({item['dir']: item['temporary'] for item in initial['dirs']},
                             {'~/app': False, '/tmp/work': True, '/tmpfoo': False})
            self.hide(kind='dir', dir='~/app', hidden=True)
            body = self.hidden_history()
            self.assertEqual(body['total'], 2)
            self.assertEqual(body['counts'], {'all': 2, 'claude': 0, 'codex': 2})
            self.assertNotIn('~/app', [item['dir'] for item in body['dirs']])
            self.hide(kind='temporary', mode='hidden')
            body = self.hidden_history()
            self.assertEqual([chat['id'] for chat in body['chats']], ['third'])
            self.assertEqual((body['total'], body['next'], body['hiddenCount']), (1, None, 2))
            self.assertEqual(body['counts'], {'all': 1, 'claude': 0, 'codex': 1})
            self.assertEqual(body['dirs'], [{'dir': '/tmpfoo', 'count': 1, 'temporary': False}])
            _, filtered = self.request('/mobile/api/history?agent=claude&dir=~/app', method='GET')
            self.assertEqual((filtered['total'], filtered['counts']['all'], filtered['dirs']), (0, 0, []))
            self.hide(kind='dir', dir='~/app', hidden=False)
            for mode in ('open', 'collapsed'):
                self.hide(kind='temporary', mode=mode)
                restored = self.hidden_history()
                self.assertEqual(restored['total'], 3)
                self.assertEqual(restored['temporary'], mode)

    def test_hidden_route_lists_existing_chats_and_folders_newest_first(self):
        chat_hidden.set_temporary('collapsed')
        chats = [dict(id=CHAT, agent='claude', title='One', cwd='/Users/test/a', time='2026-01-01'),
                 dict(id=OTHER, agent='codex', title='Two', cwd='/tmp/work', time=None)]
        stale = '00000000-0000-0000-0000-000000000000'
        with own_time(chat_hidden, time=Mock(side_effect=[1, 2, 3, 4, 5])):
            chat_hidden.set_chat('claude', CHAT, True)
            chat_hidden.set_chat('codex', OTHER, True)
            chat_hidden.set_chat('claude', stale, True)
            chat_hidden.set_dir('/missing', True)
            chat_hidden.set_dir('~/a', True)
        with patch.object(history, 'all_chats', return_value=chats), \
                patch.object(server.Path, 'home', return_value=Path('/Users/test')):
            status, body = self.request('/mobile/api/history/hidden', method='GET')
            self.assertEqual(self.hidden_history()['hiddenCount'], 4)
        self.assertEqual(status, 200)
        self.assertEqual(body, {'temporary': 'collapsed', 'temporaryCount': 1,
                               'dirs': [{'dir': '~/a', 'count': 1}, {'dir': '/missing', 'count': 0}],
                               'chats': [dict(id=OTHER, agent='codex', title='Two', dir='/tmp/work', time=None),
                                         dict(id=CHAT, agent='claude', title='One', dir='~/a', time='2026-01-01')]})
        self.assertIn('claude:' + stale, chat_hidden.load()['chats'])

    def test_hide_rejects_bad_input_and_uses_write_guards(self):
        invalid = [None, [], {}, {'kind': 'unknown'},
                   {'kind': 'chat', 'agent': 'exec', 'id': CHAT, 'hidden': True},
                   {'kind': 'chat', 'agent': [], 'id': CHAT, 'hidden': True},
                   {'kind': 'chat', 'agent': 'claude', 'id': CHAT + 'x', 'hidden': True},
                   {'kind': 'chat', 'agent': 'claude', 'id': None, 'hidden': True},
                   {'kind': 'chat', 'agent': 'codex', 'id': CHAT, 'hidden': 1},
                   {'kind': 'dir', 'dir': '', 'hidden': True},
                   {'kind': 'dir', 'dir': ' ' , 'hidden': True},
                   {'kind': 'dir', 'dir': None, 'hidden': True},
                   {'kind': 'dir', 'dir': 'x' * 4097, 'hidden': True},
                   {'kind': 'dir', 'dir': '~/app', 'hidden': 'false'},
                   {'kind': 'temporary'}, {'kind': 'temporary', 'mode': 'invalid'},
                   {'kind': 'temporary', 'mode': []}]
        for body in invalid:
            with self.subTest(body=body):
                status, response = self.request('/mobile/api/history/hide', body)
                self.assertEqual(status, 400)
                self.assertIsInstance(response['error'], str)
        valid = dict(kind='chat', agent='claude', id=CHAT, hidden=True)
        for headers in ({'Origin': ''}, {'Origin': 'http://other.test'}, {'X-Codex-Mobile': ''}):
            self.assertEqual(self.request('/mobile/api/history/hide', valid, headers=headers)[0], 403)
        self.assertIsNone(self.request('/mobile/api/history/hide', valid, denied=True))
        self.assertEqual(chat_hidden.load()['chats'], {})
        self.assertIsNone(self.request('/mobile/api/history/hidden', method='GET', denied=True))

    def test_resume_clears_only_individual_hidden_chat_after_success(self):
        self.entries.return_value = []
        self.codex_database([{}])
        self.hide(kind='chat', agent='codex', id=CHAT, hidden=True)
        self.hide(kind='chat', agent='claude', id=CHAT, hidden=True)
        with patch.object(server.codex_provider, 'launch_profile', return_value=None):
            self.mock_resume_tmux(subprocess.CalledProcessError(1, 'tmux'))
            self.assertEqual(self.request('/mobile/api/resume', {'id': CHAT, 'agent': 'codex', 'name': 'past'})[0], 503)
            self.assertIn('codex:' + CHAT, chat_hidden.load()['chats'])
            self.mock_resume_tmux()
            self.assertEqual(self.request('/mobile/api/resume', {'id': CHAT, 'agent': 'codex', 'name': 'past'})[0], 201)
        self.assertNotIn('codex:' + CHAT, chat_hidden.load()['chats'])
        self.assertIn('claude:' + CHAT, chat_hidden.load()['chats'])

    def test_hidden_state_defaults_limits_and_temporary_boundaries(self):
        defaults = {'chats': {}, 'dirs': {}, 'temporary': 'hidden'}
        self.assertEqual(chat_hidden.load(), defaults)
        file = server.prefs_sync.FILE.with_name('chat-hidden.json')
        for content in ('broken', '[]', 'null', '{"chats": [], "dirs": null, "temporary": "bad"}'):
            file.write_text(content)
            self.assertEqual(chat_hidden.load(), defaults)
        chats = {f'claude:00000000-0000-0000-0000-{number:012x}': number for number in range(5001)}
        dirs = {f'/Users/test/{number}': number for number in range(501)}
        file.write_text(json.dumps(dict(chats=chats, dirs=dirs)))
        state = chat_hidden.load()
        self.assertEqual((len(state['chats']), len(state['dirs'])), (5000, 500))
        self.assertNotIn(next(iter(chats)), state['chats'])
        self.assertNotIn('/Users/test/0', state['dirs'])
        chat_hidden.set_chat('codex', CHAT, True)
        chat_hidden.set_dir('/Users/test/new', True)
        state = chat_hidden.load()
        self.assertEqual((len(state['chats']), len(state['dirs'])), (5000, 500))
        self.assertIn('codex:' + CHAT, state['chats'])
        self.assertIn('/Users/test/new', state['dirs'])
        self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        with patch.object(chat_hidden.tempfile, 'gettempdir', return_value='/Users/test/custom-temp'):
            for root in ('/tmp', '/private/tmp', '/var/folders', '/private/var/folders', '/Users/test/custom-temp'):
                self.assertTrue(chat_hidden.is_temporary(root))
                self.assertTrue(chat_hidden.is_temporary(root + '/child'))
                self.assertFalse(chat_hidden.is_temporary(root + 'foo'))
            for cwd in (None, '', 'tmp/child', '/Users/test/app', '/tmp/../Users/test'):
                self.assertFalse(chat_hidden.is_temporary(cwd))

    def test_resume_codex_with_and_without_profile(self):
        self.entries.return_value = []
        self.codex_database([{}])
        for profile in (None, 'foundry'):
            with self.subTest(profile=profile), patch.object(server.sleep_state, '_resume_reservations', {}), \
                    patch.object(server.codex_provider, 'launch_profile', return_value=profile) as launch:
                self.run.reset_mock()
                self.mock_resume_tmux(subprocess.CompletedProcess([], 0, stdout='%13\n', stderr=''),
                                      subprocess.CompletedProcess([], 0), subprocess.CompletedProcess([], 0),
                                      subprocess.CompletedProcess([], 0, stdout='$7\n'))
                self.assertEqual(self.request('/mobile/api/resume', {'id': CHAT, 'agent': 'codex', 'name': 'past-chat'}),
                                 (201, {'session': '$7', 'pane': '%13', 'name': 'past-chat'}))
                command = 'codex' + (' -p foundry' if profile else '') + ' resume ' + CHAT
                self.assertEqual(self.run.call_args_list[2].args[0], [paths.TMUX, 'send-keys', '-t', '%13', '-l', command])
                launch.assert_called_once_with()

    def test_resume_after_opens_next_window_names_and_launches_under_lock(self):
        self.entries.return_value = [{'id': '%12', 'thread': OTHER}]
        title = 'A chat title ' * 8
        self.codex_database([{'name': title}])
        outputs = ['@7\t/old\n', 'manual\t120\t40\n', '%13\n', '', '', '', '', '$7\n']
        self.mock_resume_tmux(*(subprocess.CompletedProcess([], 0, stdout=output, stderr='') for output in outputs))
        with patch.object(server.codex_provider, 'launch_profile', return_value='foundry'):
            self.assertEqual(self.request('/mobile/api/resume', {'id': CHAT, 'agent': 'codex', 'after': '%12'}),
                             (201, {'session': '$7', 'pane': '%13', 'name': title[:60]}))
        owner_read, *commands = [call.args[0] for call in self.run.call_args_list]
        self.assertEqual(owner_read, OWNER_READ)
        self.assertEqual(commands[:4], [
            [paths.TMUX, 'display-message', '-p', '-t', '%12', '#{window_id}\t#{pane_current_path}\t#{@group}'],
            [paths.TMUX, 'display-message', '-p', '-t', '@7', '#{window-size}\t#{window_width}\t#{window_height}'],
            [paths.TMUX, 'new-window', '-a', '-t', '@7', '-c', str(self.root), '-P', '-F', '#{pane_id}'],
            [paths.TMUX, 'resize-window', '-t', '%13', '-x', '120', '-y', '40']])
        self.assertEqual(commands[4][:13], [paths.TMUX, 'set-option', '-p', '-t', '%13', '@chat_name', title[:60], ';',
                                            'set-option', '-p', '-t', '%13', '@chat_name_at'])
        self.assertTrue(commands[4][13].isdigit())
        self.assertEqual(commands[5:], [
            [paths.TMUX, 'send-keys', '-t', '%13', '-l', 'codex -p foundry resume ' + CHAT],
            [paths.TMUX, 'send-keys', '-t', '%13', 'Enter'],
            [paths.TMUX, 'display-message', '-p', '-t', '%13', '#{session_id}']])

    def test_resume_targets_agent_unknown_pane_and_live_conflicts(self):
        self.transcript([{'type': 'user', 'message': {'content': 'Title'}}])
        self.mock_resume_tmux()
        for body in ({'id': CHAT}, {'id': CHAT, 'name': 'new', 'after': '%12'},
                     {'id': CHAT, 'agent': 'exec', 'name': 'new'}, {'id': CHAT, 'agent': None, 'name': 'new'}):
            self.assertEqual(self.request('/mobile/api/resume', body)[0], 400)
        for agent in ('claude', 'codex'):
            if agent == 'codex':
                self.codex_database([{}])
            self.entries.return_value = [{'id': '%12', 'thread': CHAT, 'agent': agent}]
            for target in ({'name': 'new'}, {'after': '%12'}):
                self.assertEqual(self.request('/mobile/api/resume', {'id': CHAT, 'agent': agent, **target}),
                                 (409, {'error': 'That chat is already open.', 'pane': '%12'}))
        # A Codex pane that waits between candidate threads may show this chat: Resume selects it, no second copy.
        self.entries.return_value = [{'id': '%14', 'thread': 'pending-1-1', 'pending_conversation': True, 'codex_candidates': [OTHER, CHAT]}]
        self.assertEqual(self.request('/mobile/api/resume', {'id': CHAT, 'agent': 'codex', 'name': 'new'}),
                         (409, {'error': 'That chat is already open.', 'pane': '%14'}))
        # A stale startup argument names the chat in %13, but %14 may show it now: select the pane that may show it.
        self.entries.return_value = [{'id': '%13', 'thread': CHAT, 'codex_binding': 'resume', 'agent': 'codex'},
                                     {'id': '%14', 'thread': 'pending-1-1', 'pending_conversation': True, 'codex_candidates': [CHAT]}]
        self.assertEqual(self.request('/mobile/api/resume', {'id': CHAT, 'agent': 'codex', 'name': 'new'}),
                         (409, {'error': 'That chat is already open.', 'pane': '%14'}))
        self.entries.return_value = [{'id': '%12', 'thread': OTHER}]
        for pane in ('%99', '$1', None, 12, ['%12']):
            status, body = self.request('/mobile/api/resume', {'id': CHAT, 'after': pane})
            self.assertEqual(status, 400)
            self.assertIn('live session list', body['error'])
        self.assertEqual([call.args[0] for call in self.run.call_args_list], [OWNER_READ] * 10)

    def test_resume_rejects_bad_command_values_before_creating_a_target(self):
        for identifier, agent, profile in ((CHAT + ';echo', 'claude', None), (None, 'codex', None),
                                            (CHAT, 'exec', None), (CHAT, 'codex', 'bad;profile'),
                                            (CHAT, 'codex', ''), (CHAT, 'codex', 123)):
            with self.assertRaises(ValueError):
                terminal_input.resume_session('new', str(self.root), identifier, self.run, agent=agent, profile=profile)
        self.codex_database([{}])
        self.entries.return_value = [{'id': '%12', 'thread': OTHER}]
        self.mock_resume_tmux()
        with patch.object(server.codex_provider, 'launch_profile', return_value='bad;profile'):
            for target in ({'name': 'new'}, {'after': '%12'}):
                self.assertEqual(self.request('/mobile/api/resume', {'id': CHAT, 'agent': 'codex', **target})[0], 400)
        self.assertEqual([call.args[0] for call in self.run.call_args_list], [OWNER_READ] * 2)


if __name__ == '__main__':
    unittest.main()

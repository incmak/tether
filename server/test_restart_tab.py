"""Restart validation and tmux command ordering, without starting agents."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch

import paths
import restart_tab
import server
import sleep_state
import terminal_input
from test_tmux_isolation import private_tmux


THREAD = '12345678-1234-1234-1234-123456789abc'
PROJECT = '222222222222'
REQUEST = {'pane': '%7', 'thread': THREAD, 'project': PROJECT, 'session': 'Beta'}
REPLY = {'pane': '%7', 'thread': THREAD}
ROUTE = '/mobile/api/restart-tab'
FIXTURES = Path(__file__).with_name('fixtures')
ANTIGRAVITY_RULE = '─' * 32


class RestartTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sleep_state, '_resume_reservations', {}))
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        transcript = self.folder / 'chat.jsonl'
        transcript.touch()
        self.entry = {'id': '%7', 'thread': THREAD, 'tmux_session': '$3', 'pane_name': 'Review',
                      'agent': 'claude', 'owner_pid': 4321, 'transcript': str(transcript)}
        self.events = Mock()
        self.events.sessions.return_value = [self.entry]
        self.events.run.side_effect = self.tmux
        self.status = {'state': 'Idle', 'approval': None}
        self.probes = ['sh', 'claude']
        self.default_command = ''
        self.project_mark = f'$3\t111111111111:0\t{PROJECT}\tBeta\n'
        self.fallback = self.folder / 'pane folder'
        self.fallback.mkdir()
        self.events.cwd.return_value = str(self.folder)
        self.events.saved_tab.return_value = None
        self.events.launch_profile.return_value = None
        self.real_background_work = restart_tab.codex_tasks.background_work
        self.work = self.enterContext(patch.object(restart_tab.codex_tasks, 'background_work',
                                                 return_value=dict(terminals=[], subagents=[], cells=[], hooks=[],
                                                                   uncertain=[], blocked=[])))
        self.enterContext(patch.object(restart_tab.procinfo, 'cwd', self.events.cwd))
        self.enterContext(patch.object(restart_tab.audit, 'record', self.events.audit))
        self.enterContext(patch.object(restart_tab.auto_resume, 'saved_tab', self.events.saved_tab))
        self.enterContext(patch.object(restart_tab.codex_provider, 'launch_profile', self.events.launch_profile))
        self.enterContext(patch.object(terminal_input, 'verify', self.events.verify))
        self.enterContext(patch.object(terminal_input, 'live_status', self.events.live_status))
        self.events.live_status.return_value = self.status
        self.prompt = self.enterContext(patch.object(terminal_input, 'empty_prompt', wraps=terminal_input.empty_prompt))
        self.screen = '────────────────\n❯\n────────────────\n'
        self.clock = 0
        self.enterContext(patch.object(restart_tab, 'monotonic', side_effect=lambda: self.clock))
        self.enterContext(patch.object(restart_tab, 'monotonic_ns', side_effect=lambda: int(self.clock * 10**9)))
        self.enterContext(patch.object(restart_tab, '_USED_CONFIRMS', {}))

    def ready_codex(self):
        self.entry['agent'] = 'codex'
        self.screen = (FIXTURES / 'codex_0.170.0_restart' / 'idle.ansi').read_text()
        self.probes = ['sh', 'codex']

    def offer(self, body=REQUEST, *, changed=False):
        reply = self.restart(body)
        self.assertEqual(reply, {'status': 'confirm', 'reasons': self.work.return_value['uncertain'],
                                 'token': reply['token'], 'changed': changed})
        self.assertLessEqual(len(reply['token']), 64)
        self.assertEqual(self.writes(), [])
        self.events.audit.assert_not_called()
        self.events.cwd.assert_not_called()
        return reply['token']

    def tmux(self, argv, **kwargs):
        if argv[1] == 'list-panes':
            output = '%7\t1234\t0\t\n'
        elif argv[1] == 'capture-pane':
            output = self.screen
        elif argv[1] == 'display-message':
            fmt = argv[-1]
            if fmt == '#{pane_current_command}':
                output = (self.probes.pop(0) if self.probes else 'sh') + '\n'
            elif fmt == '#{pane_current_path}':
                output = str(self.fallback) + '\n'
            elif fmt == '#{default-command}':
                output = self.default_command + '\n'
            elif fmt == '#{default-shell}':
                output = '/bin/sh\n'
            elif fmt.startswith('#{pane_width}'):
                output = '30\t6\t30\t6\twork\tclaude\tmanual\n'
            else:
                self.assertEqual(fmt, '#{session_id}\t#{@project_rev}\t#{@project}\t#{session_name}')
                output = self.project_mark
        else:
            output = ''
        return subprocess.CompletedProcess(argv, 0, output, '')

    def sleep(self, seconds):
        self.assertGreater(seconds, 0)
        self.assertLessEqual(seconds, .1)
        self.clock += seconds

    def restart(self, body=REQUEST):
        return restart_tab.restart(body, sessions=self.events.sessions, forget_sessions=self.events.forget,
                                   run=self.events.run, sleep=self.sleep)

    def writes(self):
        return [call.args[0] for call in self.events.run.call_args_list
                if call.args[0][1] not in ('capture-pane', 'display-message', 'list-panes')]

    def assert_refused(self, message, status=409, body=REQUEST):
        with self.assertRaises(restart_tab.Refused) as raised:
            self.restart(body)
        self.assertEqual((raised.exception.status, str(raised.exception)), (status, message))
        self.assertEqual(self.writes(), [])
        self.events.audit.assert_not_called()

    def test_invalid_requests_are_refused_before_discovery(self):
        for body in ({}, dict(REQUEST, pane='%7;'), dict(REQUEST, pane=7), dict(REQUEST, thread='another chat')):
            with self.subTest(body=body), self.assertRaises(ValueError):
                self.restart(body)
        self.assertEqual(self.events.mock_calls, [])

    def test_missing_pane(self):
        self.events.sessions.return_value = [dict(self.entry, id='%8')]
        self.assert_refused('That tab has closed.', 404)
        self.assertEqual([item[0] for item in self.events.mock_calls], ['forget', 'sessions', 'run'])

    def test_unsupported_agent_and_stale_or_pending_thread(self):
        for fields, message in [({'agent': 'antigravity'}, 'Only Claude and Codex tabs can restart.'),
                                ({'thread': 'other'}, 'That tab now holds another chat. Reload and try again.'),
                                ({'pending_conversation': True}, 'That tab now holds another chat. Reload and try again.')]:
            with self.subTest(fields=fields), patch.dict(self.entry, fields):
                self.assert_refused(message)
        self.assertEqual([item.args[0][1] for item in self.events.run.call_args_list], ['list-panes'] * 3)

    def test_already_current_project(self):
        self.project_mark = '$3\t111111111111:0\t111111111111\tSame project\n'
        self.assert_refused("This tab already uses its session's project.")
        self.events.verify.assert_not_called()

    def test_offer_is_refused_if_the_project_or_session_changed(self):
        for project, session in [('333333333333', 'Beta'), (PROJECT, 'Gamma')]:
            with self.subTest(project=project, session=session):
                self.project_mark = f'$3\t111111111111:0\t{project}\t{session}\n'
                self.assert_refused('This tab moved again. Reload and try again.')
        self.events.verify.assert_not_called()

    def test_offer_binds_the_session_name_even_with_a_different_project_name(self):
        with patch.object(restart_tab.projects, 'meta', return_value={'name': 'Beta site'}):
            self.assertTrue(self.restart()['started'])

    def test_breakout_offer_can_name_a_session_without_a_project(self):
        self.project_mark = '$3\t111111111111:0\t\tBeta\n'
        self.assertTrue(self.restart(dict(REQUEST, project=''))['started'])

    def test_lost_process_or_conversation_binding(self):
        for error in (terminal_input.ConversationChanged('The agent restarted.'), FileNotFoundError('Registry gone.')):
            with self.subTest(error=error):
                self.events.verify.side_effect = error
                self.assert_refused(str(error))
        self.events.live_status.assert_not_called()

    def test_busy_agent_and_pending_input_or_jobs(self):
        for fields, message in [({'state': 'Working'}, 'Wait until the agent finishes its turn.'),
                                ({'state': 'Unknown'}, 'Wait until the agent finishes its turn.'),
                                ({'state': 'Approval', 'approval': {'id': '123'}}, 'Answer the agent first.'),
                                ({'attention': {'kind': 'question'}}, 'Answer the agent first.'),
                                ({'tasks': [{'kind': 'shell'}]}, 'Stop its background tasks first: a restart ends them.'),
                                ({'closeHold': 'unsent'}, 'A message in this tab was not sent. Take it back first.'),
                                ({'crons': [{'id': 'job'}]}, 'This tab has scheduled jobs. A restart ends them.')]:
            with self.subTest(fields=fields), patch.dict(self.status, fields):
                self.assert_refused(message)
        self.prompt.assert_not_called()

    def test_busy_codex_tab_is_refused_before_checking_background_work(self):
        self.entry['agent'] = 'codex'
        self.status['state'] = 'Working'
        self.assert_refused('Wait until the agent finishes its turn.')
        self.work.assert_not_called()

    def test_codex_background_terminals_refuse_restart(self):
        self.ready_codex()
        self.work.return_value.update(terminals=[{'pid': 3472384, 'command': 'codex-linux-san'}],
                                      subagents=[{'name': 'Archimedes'}])
        self.assert_refused('Stop its background terminals first: a restart ends them. '
                            'Type /stop in the tab, or /ps to see them.')
        self.work.assert_called_once_with(self.entry)
        self.prompt.assert_called_once_with(self.entry, self.events.run, read_only=True)

    def test_codex_refusals_report_the_first_kind_of_background_work(self):
        self.ready_codex()
        self.work.return_value['uncertain'] = ['Temporary chats may be active.']
        token = self.offer()
        for work, message in [
            ({'turn': True}, 'Codex is running a turn. Wait until it finishes, then try again.'),
            ({'terminals': [{'pid': 42}]}, 'Stop its background terminals first: a restart ends them. '
             'Type /stop in the tab, or /ps to see them.'),
            ({'subagents': [{'name': 'Archimedes'}], 'cells': [{'cell': '1'}]},
             'A Codex subagent (Archimedes) is still working: a restart ends it. Wait until it finishes.'),
            ({'subagents': [{'name': None}]},
             'A Codex subagent is still working: a restart ends it. Wait until it finishes.'),
            ({'subagents': [{'name': 'Archimedes'}, {'name': 'Atlas'}]},
             '2 Codex subagents are still working, including Archimedes. '
             'A restart ends them. Wait until they finish.'),
            ({'cells': [{'thread': THREAD, 'name': None, 'cell': '1'}], 'hooks': [{'pid': 42}]},
             'Codex has not collected Code Mode cell 1. Ask Codex to wait for cell 1, then restart.'),
            ({'cells': [{'thread': 'child', 'name': 'Archimedes', 'cell': '1'}]},
             'Codex subagent Archimedes has not collected Code Mode cell 1. '
             'Ask Codex to have Archimedes (thread child) wait for cell 1 in a new turn, then restart.'),
            ({'hooks': [{'pid': 42}]},
             'A Codex hook is still running: a restart ends it. Try again when it finishes.'),
        ]:
            with self.subTest(work=work), patch.dict(self.work.return_value, work):
                self.assert_refused(message)
                self.assert_refused(message, body=dict(REQUEST, confirmed=token))
        self.assertTrue(self.restart(dict(REQUEST, confirmed=token))['started'])

    def test_unchecked_codex_work_refuses_restart_with_the_chat_version(self):
        self.ready_codex()
        self.work.return_value['uncertain'] = ['Temporary chats may be active.']
        token = self.offer()
        reason = 'Tether could not read the Codex process or history. Try again.'
        self.work.side_effect = restart_tab.codex_tasks.Unchecked(reason)
        for meta, version in (('{"type":"session_meta","payload":{"cli_version":"0.170.0"}}\n', '0.170.0'), ('', 'unknown')):
            with self.subTest(version=version):
                Path(self.entry['transcript']).write_text(meta)
                message = f'Tether could not check this tab for Codex {version} background work: {reason}'
                self.assert_refused(message)
                self.assert_refused(message, body=dict(REQUEST, confirmed=token))

    def recorded_work(self, *children):
        """Use the real rollout scan with a fake process and index."""
        self.ready_codex()
        self.entry['agent_version'] = '0.172.0'
        index = self.folder / 'state.sqlite'
        with sqlite3.connect(index) as db:
            db.executescript('CREATE TABLE threads (id TEXT, rollout_path TEXT);'
                             'CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT);')
            for thread, parent, data in children:
                path = self.folder / f'rollout-{thread}.jsonl'
                if data is not None:
                    path.write_bytes(data)
                db.execute('INSERT INTO threads VALUES (?, ?)', (thread, str(path)))
                db.execute('INSERT INTO thread_spawn_edges VALUES (?, ?)', (parent, thread))
        root = Path(self.entry['transcript'])
        root.write_bytes(self.record('session_meta', id=THREAD, cli_version='0.172.0'))
        owner = self.entry['owner_pid']
        self.enterContext(patch.object(restart_tab.codex_tasks, '_process_table', return_value={owner: (1, 'S')}))
        self.enterContext(patch.object(restart_tab.procinfo, 'environ', return_value=[]))
        self.enterContext(patch.object(restart_tab.procinfo, 'fd_targets',
                                       return_value=[('7', str(self.folder / f'rollout-{THREAD}.jsonl'))]))
        self.enterContext(patch.object(restart_tab.procinfo, 'fd_flags', return_value=1))
        self.enterContext(patch.object(restart_tab.codex_tasks.agents, 'codex_database',
                                       side_effect=lambda: sqlite3.connect(index)))
        self.open_rollout = self.enterContext(patch.object(restart_tab.procinfo, 'open_fd_file',
                                                          side_effect=lambda *_: root.open('rb')))
        self.work.side_effect = self.real_background_work
        return root

    @staticmethod
    def record(kind, **payload):
        return json.dumps({'type': kind, 'timestamp': '2026-12-05T07:00:00Z', 'payload': payload}).encode() + b'\n'

    def yielding_turn(self, middle=b''):
        return b''.join((self.record('event_msg', type='task_started', turn_id='turn'), middle,
                         self.record('response_item', type='custom_tool_call', name='exec', call_id='exec'),
                         self.record('response_item', type='custom_tool_call_output', call_id='exec',
                                     output='Script running with cell ID 7'),
                         self.record('event_msg', type='task_complete', turn_id='turn')))

    def assert_recorded_cell_refuses(self, thread, *, blocked=False):
        work = self.work(self.entry)
        self.assertEqual([(item['thread'], item['cell']) for item in work['cells']], [(thread, '7')])
        self.assertEqual(bool(work.get('blocked')), blocked)
        identity = (REQUEST['pane'], THREAD, PROJECT, REQUEST['session'])
        token = restart_tab._confirm_token(identity, work['uncertain'], '0-000000000000')
        with patch.object(restart_tab, '_USED_CONFIRMS', {}):
            self.assertTrue(restart_tab._consume_confirm(token, identity, work['uncertain']))
        with patch.object(restart_tab, '_consume_confirm', wraps=restart_tab._consume_confirm) as consume:
            with self.assertRaises(restart_tab.Refused) as raised:
                self.restart(dict(REQUEST, confirmed=token))
            self.assertEqual(raised.exception.status, 409)
            self.assertIn('has not collected Code Mode cell 7', str(raised.exception))
            consume.assert_not_called()
        self.assertEqual(self.writes(), [])
        return work

    def test_unreadable_root_preserves_indexed_child_cell(self):
        child = self.record('session_meta', id='child') + self.yielding_turn()
        self.recorded_work(('child', THREAD, child))
        self.open_rollout.side_effect = PermissionError
        work = self.assert_recorded_cell_refuses('child', blocked=True)
        self.assertIn('could not read an open Codex history', ' '.join(work['blocked']))

    def test_unreadable_child_preserves_indexed_grandchild_cell(self):
        grandchild = self.record('session_meta', id='grandchild') + self.yielding_turn()
        self.recorded_work(('child', THREAD, None), ('grandchild', 'child', grandchild))
        work = self.assert_recorded_cell_refuses('grandchild', blocked=True)
        self.assertIn('indexed Codex subagent history file is missing', ' '.join(work['blocked']))

    def assert_history_refused(self, reason):
        work = self.work(self.entry)
        identity = (REQUEST['pane'], THREAD, PROJECT, REQUEST['session'])
        token = restart_tab._confirm_token(identity, work['uncertain'], '0-000000000000')
        with patch.object(restart_tab, '_USED_CONFIRMS', {}):
            self.assertTrue(restart_tab._consume_confirm(token, identity, work['uncertain']))
        message = f'Tether could not read all Codex history for this tab: {reason} (Codex 0.172.0)'
        with patch.object(restart_tab, '_consume_confirm', wraps=restart_tab._consume_confirm) as consume:
            self.assert_refused(message)
            self.assert_refused(message, body=dict(REQUEST, confirmed=token))
            consume.assert_not_called()
        self.assertIn(reason, work['blocked'])
        self.assertNotIn(reason, work['uncertain'])

    def test_index_errors_block_restart_when_the_index_has_an_uncollected_child_cell(self):
        child = self.record('session_meta', id='child') + self.yielding_turn()
        self.recorded_work(('child', THREAD, child))
        for module, source, reason in (
            (restart_tab.codex_tasks.agents, 'codex_database', 'Tether could not read the Codex index. Try again.'),
            (restart_tab.codex_tasks, '_thread_tree', 'Tether could not read the Codex subagent index. Try again.'),
        ):
            with self.subTest(source=source), patch.object(
                module, source, side_effect=sqlite3.OperationalError('injected index read error'),
            ):
                self.assert_history_refused(reason)

    def test_invalid_exec_record_blocks_restart_even_if_the_cell_is_hidden(self):
        root = self.recorded_work()
        meta = root.read_bytes()
        turn = self.yielding_turn()
        for line, field, value in ((2, 'timestamp', 'invalid'), (1, 'payload', None)):
            with self.subTest(field=field):
                records = [json.loads(raw) for raw in turn.splitlines()]
                records[line][field] = value
                root.write_bytes(meta + b''.join(json.dumps(record).encode() + b'\n' for record in records))
                self.assert_history_refused('Codex history has an unreadable or invalid record. Codex 0.172.0 '
                                            'may have changed its format. Open the Codex tab to check its work.')

    def test_new_scan_reason_defaults_to_blocked(self):
        self.recorded_work()
        reason = 'Tether could not check a newly recorded kind of work.'

        def terminal_work(_roots, _table, reasons):
            reasons.append(reason)
            return []

        with patch.object(restart_tab.codex_tasks, '_terminal_work', side_effect=terminal_work):
            self.assert_history_refused(reason)

    def test_allowlisted_reasons_can_be_confirmed(self):
        root = self.recorded_work()
        root_turn = 'Codex history shows an open turn. Tether cannot verify that it ended.'
        order = 'Tether could not verify the order of Codex subagent work.'
        untracked = 'Codex can run temporary side chats and reviewer threads that leave no history.'
        with root.open('ab') as stream:
            stream.write(self.record('event_msg', type='task_started', turn_id='root'))

        def retired_cells(_histories, _parents, _held, _root, reasons):
            # Inject only the reason here. A real order conflict retains a cell and takes the busy path.
            reasons.append(order)
            return set()

        with patch.object(restart_tab.codex_tasks, '_retired_cells', side_effect=retired_cells):
            reply = self.restart()
            self.assertEqual(reply['status'], 'confirm')
            self.assertCountEqual(reply['reasons'], [untracked, root_turn, order])
            self.assertEqual(self.writes(), [])
            self.assertTrue(self.restart(dict(REQUEST, confirmed=reply['token']))['started'])

    def test_complete_bad_record_preserves_later_cells(self):
        root = self.recorded_work()
        meta = root.read_bytes()
        for records, reason in (
            (self.record('new_record') + self.yielding_turn(), 'unrecognised record type'),
            (b'{invalid json}\n' + self.yielding_turn(), 'unreadable or invalid record'),
            (self.yielding_turn(self.record('event_msg', type='new_event', turn_id='turn')),
             'unrecognised event type'),
            (self.yielding_turn(self.record('response_item', type='new_item')), 'unrecognised response item type'),
            (self.record('response_item', type='message') + self.yielding_turn(), 'records outside a known turn'),
            (self.record('event_msg', type='item_started', turn_id='missing') + self.yielding_turn(),
             'events outside a known turn'),
        ):
            with self.subTest(reason=reason):
                root.write_bytes(meta + records)
                work = self.assert_recorded_cell_refuses(THREAD, blocked=True)
                self.assertIn(reason, ' '.join(work['blocked']))

    def test_unknown_record_blocks_even_with_no_cell(self):
        root = self.recorded_work()
        with root.open('ab') as stream:
            stream.write(self.record('new_record') + self.record('response_item', type='new_item'))
        self.assert_history_refused('Codex history has an unrecognised record type. Codex 0.172.0 '
                                    'may have changed its format. Open the Codex tab to check its work.')
        self.assertRegex(' '.join(self.work(self.entry)['blocked']), 'unrecognised record type.*outside a known turn')

    def test_partial_tail_blocks_restart_even_with_a_token(self):
        root = self.recorded_work()
        token = self.restart()['token']
        with root.open('ab') as stream:
            stream.write(b'{"type":"event_msg"')
        message = ('Tether could not read all Codex history for this tab: '
                   'Codex history has an incomplete record. Try again. (Codex 0.172.0)')
        self.assert_refused(message)
        self.assert_refused(message, body=dict(REQUEST, confirmed=token))

    def test_mid_read_failure_keeps_scanned_cells_and_blocks_restart(self):
        class BrokenRollout(BytesIO):
            def __next__(self):
                line = self.readline()
                if not line:
                    raise OSError('injected read failure')
                return line

        root = self.recorded_work()
        data = root.read_bytes()
        self.open_rollout.side_effect = lambda *_: BrokenRollout(data + self.yielding_turn())
        work = self.assert_recorded_cell_refuses(THREAD, blocked=True)
        self.assertIn('could not finish reading a Codex history', ' '.join(work['blocked']))

    def test_uncertain_codex_restart_needs_a_single_use_confirmation_and_audits_override(self):
        self.ready_codex()
        self.work.return_value['uncertain'] = ['Temporary chats may be active.', 'A turn may be open.']
        body = dict(REQUEST, confirmed=self.offer())
        self.work.return_value['uncertain'].reverse()
        self.assertEqual(self.restart(body), dict(REPLY, agent='codex', started=True))
        self.assertEqual(len(self.writes()), 3)
        self.events.audit.assert_called_once_with(
            'tab.restart', 'Restarted tab Review without a full background-work check', pane='%7')
        self.events.reset_mock()
        # The restart reserves the chat until the resumed agent shows (sleep_state). Free it, so the second call
        # reaches the token check, as it does once the resumed Codex appears.
        sleep_state._resume_reservations.clear()
        self.assertNotEqual(self.offer(body, changed=True), body['confirmed'])

    def test_confirmation_cannot_be_used_for_another_restart_identity(self):
        self.ready_codex()
        self.work.return_value['uncertain'] = ['Temporary chats may be active.']
        token = self.offer()
        for field, value in [('pane', '%8'), ('thread', '22345678-1234-1234-1234-123456789abc'),
                             ('project', '333333333333'), ('session', 'Gamma')]:
            with self.subTest(field=field):
                body = dict(REQUEST, confirmed=token, **{field: value})
                with patch.dict(self.entry, id=body['pane'], thread=body['thread']):
                    self.project_mark = f"$3\t111111111111:0\t{body['project']}\t{body['session']}\n"
                    self.assertNotEqual(self.offer(body, changed=True), token)

    def test_expired_changed_and_invalid_confirmations_get_a_fresh_offer(self):
        self.ready_codex()
        self.work.return_value['uncertain'] = ['Temporary chats may be active.']
        token = self.offer()
        self.work.return_value['uncertain'].append('A turn may be open.')
        body = dict(REQUEST, confirmed=token)
        replacement = self.offer(body, changed=True)
        self.clock = 120
        for invalid in (replacement, replacement[:-1] + 'g', '☃', ''):
            with self.subTest(invalid=invalid):
                self.assertNotEqual(self.offer(dict(REQUEST, confirmed=invalid), changed=True), invalid)

    def test_concurrent_confirmation_can_be_consumed_only_once(self):
        self.ready_codex()
        reasons = self.work.return_value['uncertain'] = ['Temporary chats may be active.']
        token = self.offer()
        identity = tuple(REQUEST[key] for key in ('pane', 'thread', 'project', 'session'))
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(restart_tab._consume_confirm, token, identity, reasons) for _ in range(2)]
            self.assertCountEqual([attempt.result() for attempt in attempts], [True, False])

    def test_confirmed_codex_restart_checks_for_a_draft_before_checking_background_work(self):
        self.ready_codex()
        self.work.return_value['uncertain'] = ['Temporary chats may be active.']
        body = dict(REQUEST, confirmed=self.offer())
        self.work.reset_mock()
        self.screen = '› An unsent draft\n\n  ? for shortcuts\n'
        self.assert_refused('There is an unsent draft in the agent input. Clear it, then send again.', body=body)
        self.work.assert_not_called()

    def test_draft_is_preserved(self):
        for agent, screen in [('claude', '────────────────\n❯ unsent text\n────────────────\n'),
                              ('claude', '───────── Name ─\n❯ unsent text\n────────────────\n'),
                              ('codex', '› Ask Codex to do anything\n\n  ? for shortcuts\n')]:
            with self.subTest(agent=agent), patch.dict(self.entry, agent=agent):
                self.screen = screen
                self.assert_refused('There is an unsent draft in the agent input. Clear it, then send again.')

    def test_styled_idle_captures_prove_the_input_is_empty(self):
        # Claude's narrow capture is a real 50-column screen from the agent-bar fixtures. idle_50col is a real Codex screen
        # on an isolated tmux server (the running Tether keeps live windows wide).
        for agent, capture in [('claude', 'claude_2.1.330_restart/idle.ansi'), ('claude', 'claude_2.1.330_agent_bar/narrow_after_escape.txt'),
                               ('claude', 'claude_2.1.330_named_rule/idle.ansi'),
                               ('claude', 'claude_2.1.330_named_rule/short_name_120col.ansi'),
                               ('claude', 'claude_2.1.330_named_rule/short_name_50col.ansi'),
                               ('claude', 'claude_2.1.330_named_rule/long_name_50col.ansi'),
                               ('claude', 'claude_2.1.330_named_rule/exact_fit_50col.ansi'),
                               ('claude', 'claude_2.1.330_named_rule/wide_chars_60col.ansi'),
                               ('codex', 'codex_0.170.0_restart/idle.ansi'), ('codex', 'codex_0.170.0_restart/idle_narrow.ansi'),
                               ('codex', 'codex_0.170.0_restart/idle_50col.ansi')]:
            with self.subTest(capture=capture), patch.dict(self.entry, agent=agent):
                self.screen = (FIXTURES / capture).read_text()
                terminal_input.empty_prompt(self.entry, self.events.run, read_only=True)
                # A Codex read takes the pane width in the same tmux command: frame rules must span it (B1323).
                width = [';', 'display-message', '-p', '-t', '%7', 'tether-width=#{pane_width}'] * (agent == 'codex')
                self.assertEqual(self.events.run.call_args.args[0],
                                 [paths.TMUX, 'capture-pane', '-e', '-p', '-t', '%7', *width])
        self.assertEqual(self.writes(), [])

    def test_named_rule_needs_a_matching_input_box(self):
        capture = (FIXTURES / 'claude_2.1.330_named_rule/short_name_120col.ansi').read_text()
        lines = terminal_input.ANSI_SGR.sub('', capture).splitlines()
        row = next(i for i, line in enumerate(lines) if line.startswith('❯'))
        top, _, closing = lines[row - 1:row + 2]
        plain_top = '─' * len(closing)
        for case, screen in [
            ('missing closing rule', [top, '❯']),
            ('menu hint', [top, '❯', closing, 'Enter to select · Esc to cancel']),
            ('width mismatch', [' some text ─', '❯', closing]),
            ('blank closing rule', [top, '❯', ' ' * len(closing)]),
            ('wrong closing rule', [top, '❯', '━' * len(closing)]),
            ('wrapped menu hint, named top', [top, '❯', closing, 'Enter', 'to select · Esc', 'to cancel']),
            ('wrapped menu hint, plain top', [plain_top, '❯', closing, 'Enter', 'to select · Esc', 'to cancel']),
            ('malformed rule, named top', [top, '❯', '─ unexpected screen row', '  unsent text', closing]),
            ('malformed rule, plain top', [plain_top, '❯', '  ─ unexpected screen row', '  unsent text', closing]),
            ('indented closing rule, named top', [top, '❯', ' ' + closing[1:], '  unsent text', closing]),
            ('indented closing rule, plain top', [plain_top, '❯', ' ' + closing[1:], '  unsent text', closing]),
            *[
                (f'{case}, {top_kind} top', [top_rule, '❯', *below])
                for top_kind, top_rule in [('plain', plain_top), ('named', top)]
                for case, below in [
                    ('lone dash before draft', ['─', '  unsent text', closing]),
                    ('heavy rule before closing rule', ['━' * len(closing), closing]),
                    ('short closing rule', [closing[:-1]]),
                ]
            ],
        ]:
            with self.subTest(case=case):
                self.screen = '\n'.join(screen)
                with self.assertRaisesRegex(RuntimeError, 'cannot verify the Claude input box') as raised:
                    terminal_input.empty_prompt(self.entry, self.events.run, read_only=True)
                self.assertNotIsInstance(raised.exception, terminal_input.DraftError)
        self.assertEqual(self.writes(), [])

    def test_styled_update_prompt_refuses_as_a_menu(self):
        self.entry['agent'] = 'codex'
        self.screen = (FIXTURES / 'codex_0.170.0_restart' / 'update_prompt.ansi').read_text()
        self.assert_refused('Codex is asking you to pick an option. Answer it above, then send again.')
        self.assertIn('-e', self.events.run.call_args.args[0])

    def test_unverified_empty_markers_refuse_only_in_read_only_mode(self):
        Path(self.entry['transcript']).write_text('{"type":"session_meta","payload":{"cli_version":"0.170.0"}}\n')
        for agent, screen, name, changed in [
            ('claude', 'some line\n❯\n', 'Claude', 'Claude 2.1.330'),
            ('codex', '›\n\n', 'Codex', 'Codex 0.170.0'),
            ('antigravity', f'{ANTIGRAVITY_RULE}\n>\n{ANTIGRAVITY_RULE}\n', 'Antigravity', 'An Antigravity update'),
        ]:
            fields = {'agent': agent, 'agent_version': '2.1.330' if agent == 'claude' else None}
            with self.subTest(agent=agent), patch.dict(self.entry, fields):
                self.screen = screen
                with self.assertRaises(RuntimeError) as raised:
                    terminal_input.empty_prompt(self.entry, self.events.run, read_only=True)
                self.assertEqual(str(raised.exception),
                                 f'Tether cannot verify the {name} input box, so it did not restart the tab. '
                                 f'Open the tab to check. {changed} may have changed its screen.')
                self.assertNotIsInstance(raised.exception, terminal_input.DraftError)
                self.assertFalse(any(terminal_input.prompt_draft(self.entry, self.events.run)))
        self.assertEqual(self.writes(), [])

    def test_codex_dim_text_needs_the_codex_input_layout(self):
        # Dim text after the marker is not enough: an unknown screen must refuse before any write (R8).
        self.entry['agent'] = 'codex'
        dim = '\x1b[1m›\x1b[0m \x1b[2mSome dim content\x1b[0m\n'
        for screen in [dim, dim + '\n  other text\n',
                       dim + '\n' + '  line\n' * 7 + '  ? for shortcuts\n',
                       # The review case: a context phrase in an unknown status row, then an unrelated last row.
                       dim + '\n  Status message: Context 42% left\n  build 1234 finished\n',
                       dim + '\n  Status message: Context 42% left\n  ? for shortcuts\n',
                       dim + '\n  ? for shortcuts\n  build 1234 finished\n',
                       dim + '\n  unrelated row\n  GPT-6.2-Sol max · ~/project ·\n  ? for shortcuts\n',
                       # Review 3: a row between the model row and the hint row without Codex's two-space indent.
                       dim + '\n  GPT-6.2-Sol max · ~/project ·\nbuild 1234 finished\n  ? for shortcuts\n',
                       dim + '\n  GPT-6.2-Sol max · ~/project ·\n    build 1234 finished\n  ? for shortcuts\n',
                       dim + '\n? for shortcuts\n',
                       dim + '\n  GPT-6.2-Sol max · ~/project ·\n? for shortcuts\n']:
            with self.subTest(screen=screen):
                self.screen = screen
                self.assert_refused('Tether cannot verify the Codex input box, so it did not restart the tab. '
                                    'Open the tab to check. A Codex update may have changed its screen.')
        # Real Codex 0.170 footers: the hint row alone, and the wide live status block with its hint row.
        for footer in ['  \x1b[2m? for shortcuts\x1b[0m\n',
                       '  GPT-6.2-Sol max · ~/project ·\n  granular · Context 4% used · weekly 87% left\n'
                       '  ← for agents · ? for shortcuts      ⚠ 4 warnings · f2 to view\n']:
            with self.subTest(footer=footer):
                self.screen = dim + '\n' + footer
                terminal_input.empty_prompt(self.entry, self.events.run, read_only=True)
        self.assertEqual(self.writes(), [])

    def test_antigravity_requires_a_styled_placeholder_for_empty_input(self):
        self.entry['agent'] = 'antigravity'
        self.screen = f'{ANTIGRAVITY_RULE}\n> \x1b[2mType a message\x1b[0m\n{ANTIGRAVITY_RULE}\n'
        terminal_input.empty_prompt(self.entry, self.events.run, read_only=True)
        self.screen = f'{ANTIGRAVITY_RULE}\n> Type a message\n{ANTIGRAVITY_RULE}\n'
        with self.assertRaises(terminal_input.DraftError):
            terminal_input.empty_prompt(self.entry, self.events.run, read_only=True)

    def test_antigravity_rejects_invalid_input_frames_in_both_modes(self):
        self.entry['agent'] = 'antigravity'
        refusals = [
            (True, 'Tether cannot verify the Antigravity input box, so it did not restart the tab. '
             'Open the tab to check. An Antigravity update may have changed its screen.'),
            (False, 'Cannot verify the Antigravity input box on screen. Open the pane in Terminals to see what it shows. '
             'An Antigravity update may have changed the screen. Tether recognizes Antigravity CLI 1.6.7.'),
        ]
        for screen in ['>\n', f'{ANTIGRAVITY_RULE}\n>\n{ANTIGRAVITY_RULE[:-1]}\n']:
            self.screen = screen
            for read_only, message in refusals:
                with self.subTest(screen=screen, read_only=read_only):
                    with self.assertRaises(RuntimeError) as raised:
                        terminal_input.prompt_draft(self.entry, self.events.run, read_only=read_only)
                    self.assertEqual(str(raised.exception), message)
        self.assertEqual(self.writes(), [])

    def test_hidden_prompt_does_not_resize_or_dismiss_panels(self):
        self.screen = '/usage\n'
        with patch.object(terminal_input.window_size, 'apply') as resize, patch.object(terminal_input, 'close_info_panel') as close:
            self.assert_refused(terminal_input.SIZE_HELP)
            resize.assert_not_called()
            with patch.object(terminal_input, 'small_pane_reason', return_value=None):
                self.assert_refused('Cannot find the Claude input box on screen. Open the pane in Terminals to see what it shows.')
            close.assert_not_called()

    def test_transcript_must_be_a_file(self):
        for path in (None, self.folder / 'missing', self.folder):
            with self.subTest(path=path), patch.dict(self.entry, transcript=str(path) if path is not None else None):
                self.assert_refused("Tether cannot find this chat's history file.")
        self.events.cwd.assert_not_called()

    def test_claude_restarts_in_process_folder_then_confirms_start(self):
        self.probes = ['cat', 'sh', 'claude']
        self.assertEqual(self.restart(), dict(REPLY, agent='claude', started=True))
        self.work.assert_not_called()
        self.assertEqual(self.writes(), [[paths.TMUX, 'respawn-pane', '-k', '-t', '%7', '-c', str(self.folder), '/bin/sh', '-l'],
                                        [paths.TMUX, 'send-keys', '-t', '%7', '-l', 'claude --resume ' + THREAD],
                                        [paths.TMUX, 'send-keys', '-t', '%7', 'Enter']])
        self.events.audit.assert_called_once_with('tab.restart', 'Restarted tab Review', pane='%7')
        audit_index = next(i for i, call in enumerate(self.events.mock_calls) if call[0] == 'audit')
        poll = [paths.TMUX, 'display-message', '-p', '-t', '%7', '#{pane_current_command}']
        respawn, command, enter = self.writes()
        self.assertEqual([item.args[0] for item in self.events.mock_calls[audit_index + 1:]],
                         [respawn, poll, poll, command, enter, poll])
        self.assertEqual(self.clock, .1)
        self.events.saved_tab.assert_not_called()

    def test_codex_uses_saved_profile_or_current_default(self):
        for saved, agent_command, profile in [({'profile': 'foundry'}, 'node', 'foundry'),
                                              ({'profile': None}, 'codex', None), (None, 'codex', 'foundry')]:
            with self.subTest(saved=saved), patch.object(sleep_state, '_resume_reservations', {}):
                self.events.reset_mock()
                self.entry.update(agent='codex', codex_binding='open')
                self.screen = (FIXTURES / 'codex_0.170.0_restart' / 'idle.ansi').read_text()
                self.probes = ['sh', agent_command]
                self.events.cwd.side_effect = FileNotFoundError
                self.events.saved_tab.return_value = saved
                self.events.launch_profile.return_value = 'foundry'
                self.assertEqual(self.restart(), dict(REPLY, agent='codex', started=True))
                self.assertEqual(self.writes()[0][6], str(self.fallback))
                command = 'codex' + (' -p ' + profile if profile else '') + ' resume ' + THREAD
                self.assertEqual(self.writes()[1][-1], command)
                self.assertEqual(self.events.launch_profile.call_count, int(saved is None))

    def test_respawn_ignores_the_configured_default_command(self):
        self.default_command = 'cat'
        self.assertTrue(self.restart()['started'])
        self.assertEqual(self.writes()[0][7:], ['/bin/sh', '-l'])

    def test_shell_timeout_sends_no_keys(self):
        self.probes = ['cat'] * 51
        self.assertEqual(self.restart(), dict(REPLY, agent='claude', started=False, warning=
                         'The tab restarted, but its shell did not start. Open the tab to check.'))
        self.assertEqual(self.clock, 5)
        self.assertEqual([argv[1] for argv in self.writes()], ['respawn-pane'])

    def test_startup_timeout_does_not_retry_or_kill_the_pane(self):
        self.probes = ['sh', 'node']  # A Codex process name does not confirm Claude startup.
        self.assertEqual(self.restart(), dict(REPLY, agent='claude', started=False, warning=
                         'The tab restarted, but Claude did not start yet. Open the tab to check.'))
        self.assertEqual(self.clock, 10)
        self.assertEqual([argv[1] for argv in self.writes()], ['respawn-pane', 'send-keys', 'send-keys'])


class RestartRouteTests(unittest.TestCase):
    def post(self, headers, body=REQUEST, path=ROUTE):
        payload = json.dumps(body).encode()
        handler = server.Handler.__new__(server.Handler)
        handler.path, handler.command = path, 'POST'
        handler.client_address = ('127.0.0.1', 0)
        handler.headers = {'Host': 'phone.test', 'Content-Length': str(len(payload)), **headers}
        handler.rfile = BytesIO(payload)
        handler.respond = Mock()
        handler.do_POST()
        return handler.respond.call_args.args

    def setUp(self):
        self.enterContext(patch.object(server.auth, 'MODE', 'token'))
        self.enterContext(patch.object(server.auth, 'token', return_value='test-token'))
        self.headers = {'Cookie': server.auth.COOKIE + '=' + server.auth.session_value(),
                        'Origin': 'https://phone.test', 'X-Codex-Mobile': '1'}

    def test_restart_requires_cookie_origin_and_write_header(self):
        with patch.object(restart_tab, 'restart') as restart:
            for header, value, status in [('Cookie', '', 401), ('Origin', 'https://other.test', 403),
                                          ('X-Codex-Mobile', '', 403)]:
                with self.subTest(header=header):
                    self.assertEqual(self.post(dict(self.headers, **{header: value}))[0], status)
            restart.assert_not_called()

    def test_route_reports_validation_and_refusals(self):
        self.assertEqual(self.post(self.headers, dict(REQUEST, thread='wrong')), (400, {'error': 'Choose a valid chat id.'}))
        with patch.object(server, 'discover', return_value=[]) as discover, \
                patch.object(server.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')):
            for invalid in (REPLY, dict(REQUEST, project=None), dict(REQUEST, session=3),
                            dict(REQUEST, project='x' * 201), dict(REQUEST, session='x' * 201),
                            dict(REQUEST, project='not-a-project')):
                with self.subTest(invalid=invalid):
                    self.assertEqual(self.post(self.headers, invalid), (400, {'error': 'Choose a valid tab.'}))
            discover.assert_not_called()
            self.assertEqual(self.post(self.headers), (404, {'error': 'That tab has closed.'}))
            self.assertEqual(discover.call_args.kwargs, {'repair_zoom': False})

    def test_route_rejects_malformed_confirmation_before_discovery(self):
        with patch.object(server, 'discover') as discover:
            for confirmed in (None, 7, {}, [], True, 'x' * 65):
                with self.subTest(confirmed=confirmed):
                    self.assertEqual(self.post(self.headers, dict(REQUEST, confirmed=confirmed)),
                                     (400, {'error': 'Choose a valid restart confirmation.'}))
            discover.assert_not_called()

    def test_route_passes_through_confirmation(self):
        reply = {'status': 'confirm', 'reasons': ['Check incomplete.'], 'token': 'token', 'changed': False}
        with patch.object(restart_tab, 'restart', return_value=reply):
            self.assertEqual(self.post(self.headers), (200, reply))

    def test_route_restarts_under_send_lock(self):
        reply = dict(REPLY, agent='claude', started=True)

        def restart(body, **kwargs):
            self.assertTrue(server.SEND_LOCK.locked())
            self.assertEqual(body, REQUEST)
            return reply

        with patch.object(restart_tab, 'restart', side_effect=restart):
            self.assertEqual(self.post(self.headers), (200, reply))
        self.assertIn(ROUTE, server.TMUX_WRITES)

    def test_move_reply_binds_the_restart_offer_to_the_tab_chat(self):
        # A chat before its first message has no thread to bind to the restart offer.
        moved = lambda: {'session': '$2', 'name': 'Beta', 'pane': '%7',
                         'restart': {'project': PROJECT, 'name': 'Beta site', 'session': 'Beta'}}
        body = {'kind': 'pane', 'source': '%7', 'target': '$2'}
        for entry, thread in [({'id': '%7', 'thread': REQUEST['thread']}, REQUEST['thread']),
                              ({'id': '%7', 'thread': REQUEST['thread'], 'pending_conversation': True}, None), (None, None)]:
            cache = Mock()
            cache.sessions.return_value = [entry] if entry else []
            with self.subTest(entry=entry), patch.object(server.undo, 'record_merge', return_value=lambda result: None), \
                    patch.object(server.tmux_merge, 'merge', side_effect=lambda *a, **k: moved()), \
                    patch.object(server, 'forget_sessions', cache.forget), patch.object(server, 'sessions', cache.sessions):
                status, reply = self.post(self.headers, body, '/mobile/api/merge')[:2]
                self.assertEqual(status, 200)
                self.assertEqual(reply['restart'],
                                 {'project': PROJECT, 'name': 'Beta site', 'pane': '%7', 'session': 'Beta', 'thread': thread})
                self.assertEqual(cache.mock_calls, [call.forget(), call.sessions(allow_stale=False)])
        with patch.object(server.undo, 'record_merge', return_value=lambda result: None), \
                patch.object(server.tmux_merge, 'merge', return_value={'session': '$2', 'name': 'Beta', 'pane': '%7'}), \
                patch.object(server, 'sessions') as listed:
            self.assertNotIn('restart', self.post(self.headers, body, '/mobile/api/merge')[1])
            listed.assert_not_called()

    def test_a_merge_waits_for_a_tab_that_still_starts(self):
        lease = server.pane_transition.claim('%8', server.pane_transition.STARTING, 60)
        self.addCleanup(lease.release)
        listed = Mock(returncode=0, stdout='%7\n%8\n')
        with patch.object(server.tmux_merge, 'merge') as merge, patch.object(server.undo, 'record_merge'), \
                patch.object(server.subprocess, 'run', return_value=listed) as run:
            for kind, source in (('pane', '%8'), ('session', '$3')):
                with self.subTest(kind=kind):
                    self.assertEqual(self.post(self.headers, {'kind': kind, 'source': source, 'target': '$2'},
                                               '/mobile/api/merge')[:2], (409, {'error': server.pane_transition.STARTING}))
            self.assertIn('$3:', run.call_args.args[0])
        merge.assert_not_called()

    def test_quick_move_reply_binds_the_restart_offer_to_the_tab_chat(self):
        body = {'pane': '%7', 'session': '$2', 'group': ''}
        place = {'session': '$2', 'group': '', 'sessionName': 'Beta', 'groupName': ''}
        offer = {'project': PROJECT, 'name': 'Beta site', 'session': 'Beta'}
        before = [{'id': '%7', 'thread': 'old'}]

        def move(request, entries, _groups):
            self.assertTrue(server.SEND_LOCK.locked())
            self.assertEqual((request, entries), (body, before))
            return {'pane': '%7', 'place': place, 'restart': dict(offer)}

        def forget():
            self.assertTrue(server.SEND_LOCK.locked())

        for pending, thread in [(False, THREAD), (True, None)]:
            entry = {'id': '%7', 'thread': THREAD, 'pending_conversation': pending}
            cache = Mock()
            cache.sessions.side_effect = [before, [{'id': '%8', 'thread': 'other'}, entry]]
            cache.forget.side_effect = forget
            with self.subTest(pending=pending), patch.object(server.QUICK_STARTER, 'move', side_effect=move), \
                    patch.object(server, 'quick_groups', return_value={}), \
                    patch.object(server, 'forget_sessions', cache.forget), patch.object(server, 'sessions', cache.sessions):
                status, reply = self.post(self.headers, body, '/mobile/api/quick-tab/move')[:2]
                self.assertEqual(status, 200)
                self.assertEqual(reply, {'pane': '%7', 'place': place, 'restart': dict(offer, pane='%7', thread=thread)})
                self.assertEqual(cache.mock_calls, [call.sessions(allow_stale=False), call.forget(),
                                                     call.sessions(allow_stale=False)])


@unittest.skipUnless(shutil.which('tmux'), 'tmux is required')
class RealTmuxRestartTests(unittest.TestCase):
    def test_respawn_replaces_the_old_command_and_keeps_the_last_pane(self):
        self.enterContext(patch.object(sleep_state, '_resume_reservations', {}))
        tmux = private_tmux(self, 'trestart-')
        folder = Path(tmux.folder) / 'new folder-#{pane_id};'
        folder.mkdir()
        created = tmux.tmux('new-session', '-d', '-s', 'work', '-P', '-F', '#{pane_id}', '/bin/sleep', '120')
        created.check_returncode()
        pane = created.stdout.strip()
        tmux.tmux('set-option', '-t', 'work', 'default-shell', '/bin/sh').check_returncode()
        tmux.tmux('set-option', '-t', 'work', 'default-command', 'cat').check_returncode()
        session = tmux.tmux('display-message', '-p', '-t', pane, '#{session_id}').stdout.strip()
        options = {'@chat_name': 'Review', '@project_rev': '111111111111:0', '@group': 'g12345678'}
        for key, value in options.items():
            tmux.tmux('set-option', '-p', '-t', pane, key, value).check_returncode()
        transcript = folder / 'chat.jsonl'
        transcript.touch()
        audit_folder = Path(tmux.folder) / 'audit'
        entry = {'id': pane, 'thread': THREAD, 'tmux_session': session, 'agent': 'claude',
                 'transcript': str(transcript), 'owner_pid': 123, 'pane_name': 'Review'}

        def started(run, pane, commands, sleep, **_options):
            if commands == ('sh',):
                return True  # The mock tests exercise startup polling with an injected clock.
            tmux.run([paths.TMUX, 'wait-for', 'restart-ready'], check=True, capture_output=True, timeout=5)
            return True

        with patch.object(restart_tab.procinfo, 'cwd', return_value=str(folder)), \
                patch.object(restart_tab.audit, '_folder', return_value=audit_folder), patch.object(terminal_input, 'verify'), \
                patch.object(terminal_input, 'live_status', return_value={'state': 'Idle'}), \
                patch.object(terminal_input, 'empty_prompt'), patch.object(restart_tab, '_started', side_effect=started), \
                patch.object(terminal_input, 'resume_command', return_value='pwd > restart.cwd; tmux wait-for -S restart-ready'):
            reply = restart_tab.restart(dict(REQUEST, pane=pane, project='', session='work'), sessions=lambda: [entry],
                                        forget_sessions=lambda: None, run=tmux.run)
        self.assertTrue(reply['started'])
        self.assertEqual((folder / 'restart.cwd').read_text().strip(), str(folder))
        audit_entry = json.loads(next(audit_folder.glob('*.jsonl')).read_text())
        self.assertEqual((audit_entry['kind'], audit_entry['summary'], audit_entry['detail']),
                         ('tab.restart', 'Restarted tab Review', {'pane': pane}))
        self.assertEqual(tmux.tmux('list-panes', '-s', '-t', session, '-F', '#{pane_id}').stdout.splitlines(), [pane])
        for key, value in options.items():
            self.assertEqual(tmux.tmux('display-message', '-p', '-t', pane, '#{' + key + '}').stdout.strip(), value)

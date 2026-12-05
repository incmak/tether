"""Codex background work checks against captured rollouts and process trees."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from datetime import datetime
from functools import partial
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import agents
import codex_tasks
import procinfo


STAT_FIELDS = procinfo.stat_fields


FIXTURES = Path(__file__).with_name('fixtures') / 'codex_0.170.0_background'
BUSY = FIXTURES.with_name('codex_0.172.0_busy')
THREAD = '01a22294-1111-7222-8333-123456789abc'


class CodexTasksTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(procinfo, 'pids', side_effect=AssertionError('live scan')))
        self.stats = self.enterContext(patch.object(procinfo, 'stat_fields', side_effect=AssertionError('live stat')))
        self.enterContext(patch.object(procinfo, 'comm', side_effect=lambda pid: self.rows[pid]['comm']))
        self.enterContext(patch.object(procinfo, 'argv', side_effect=lambda pid: self.rows[pid].get('argv', [b'codex'])))
        self.env = self.enterContext(patch.object(procinfo, 'environ', side_effect=self.environ))
        self.rollout = '/sessions/rollout-test.jsonl'
        self.fds = self.enterContext(patch.object(procinfo, 'fd_targets', return_value=[('7', self.rollout)]))
        self.enterContext(patch.object(procinfo, 'fd_flags', return_value=0))
        db = agents.codex_database()
        self.addCleanup(db.close)
        db.execute('INSERT INTO threads (id, rollout_path, archived, source) VALUES (?, ?, 0, ?)',
                   (THREAD, self.rollout, 'cli'))
        db.execute('CREATE TABLE IF NOT EXISTS thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT PRIMARY KEY, status TEXT)')
        db.executemany('INSERT INTO thread_spawn_edges VALUES (?, ?, ?)',
                       [(THREAD, 'child', 'closed'), ('child', 'grandchild', 'open'), ('other', 'unrelated', 'open')])
        self.db = db
        self.enterContext(patch.object(agents, 'codex_database', return_value=db))

    def environ(self, pid):
        row = self.rows[pid]
        if 'error' in row:
            raise row['error']
        return [f'{key}={value}'.encode() for key, value in row['tags'].items()]

    def check(self, fixture='background_terminal', *, edits=None):
        capture = json.loads((FIXTURES / (fixture + '.json')).read_text())
        self.rows = {row['pid']: row for row in capture['processes']}
        owner = capture['owner_pid']
        if edits:
            edits(owner)
        table = {pid: (row['ppid'], row['state']) for pid, row in self.rows.items()}
        return codex_tasks.background_terminals({'owner_pid': owner, 'thread': THREAD}, table=table)

    def test_embedded_terminal_counts_once_even_with_a_different_thread_id(self):
        self.assertEqual(self.check(), [{'pid': 3472384, 'command': 'codex-linux-san'}])

    def test_after_stop_with_mcp_and_code_mode_processes_left(self):
        self.assertEqual(self.check('after_stop'), [])

    def test_zombie_and_vanished_descendants_are_skipped(self):
        def edits(owner):
            self.rows[101] = dict(ppid=owner, state='Z', tags={'CODEX_TOOL_CALL_ID': 'exec-zombie'},
                                  error=AssertionError('read zombie'))
            self.rows[102] = dict(ppid=owner, state='S', error=FileNotFoundError())
            self.rows[103] = dict(ppid=owner, state='S', error=ProcessLookupError())

        self.assertEqual(self.check('after_stop', edits=edits), [])

    def test_permission_error_on_any_live_descendant_is_unchecked(self):
        def edits(owner):
            self.rows[3472421]['error'] = PermissionError()  # Nested under a terminal already found.

        with self.assertRaises(codex_tasks.Unchecked) as raised:
            self.check(edits=edits)
        self.assertIsInstance(raised.exception.__cause__, PermissionError)

    def test_owner_read_errors_are_unchecked(self):
        def edits(owner):
            self.rows[owner]['error'] = ProcessLookupError()

        with self.assertRaises(codex_tasks.Unchecked):
            self.check('after_stop', edits=edits)

    def test_unreadable_owner_rollout_is_unchecked(self):
        self.fds.side_effect = PermissionError
        with self.assertRaises(codex_tasks.Unchecked):
            self.check('after_stop')

    def test_reparented_terminal_is_outside_the_scan(self):
        def edits(owner):
            self.rows[3472384]['ppid'] = 1

        self.assertEqual(self.check(edits=edits), [])
        self.assertFalse({3472384, 3472412, 3472413, 3472421} & {call.args[0] for call in self.env.call_args_list})

    def daemon_rows(self, owner):
        self.rows[101] = dict(ppid=1, state='S', comm='codex', tags={},
                              argv=[b'codex', b'app-server', b'--listen', b'ws://127.0.0.1:0'])
        self.rows[102] = dict(ppid=101, state='S', comm='sleep',
                              tags={'CODEX_TOOL_CALL_ID': 'exec-1', 'CODEX_THREAD_ID': THREAD})
        self.rows[103] = dict(ppid=101, state='S', comm='sleep',
                              tags={'CODEX_TOOL_CALL_ID': 'exec-2', 'CODEX_THREAD_ID': 'other'})
        self.rows[104] = dict(ppid=owner, state='S', comm='sleep',
                              tags={'CODEX_TOOL_CALL_ID': 'exec-3', 'CODEX_THREAD_ID': 'other'})
        self.rows[105] = dict(ppid=101, state='S', comm='tail',
                              tags={'CODEX_TOOL_CALL_ID': 'exec-4', 'CODEX_THREAD_ID': 'grandchild'})
        self.rows[106] = dict(ppid=101, state='S', comm='tail',
                              tags={'CODEX_TOOL_CALL_ID': 'exec-5', 'CODEX_THREAD_ID': 'unrelated'})

    def test_daemon_client_checks_its_thread_tree_and_its_own_descendants(self):
        self.fds.return_value = []
        self.assertEqual(self.check('after_stop', edits=self.daemon_rows),
                         [{'pid': 102, 'command': 'sleep'}, {'pid': 104, 'command': 'sleep'},
                          {'pid': 105, 'command': 'tail'}])

    def test_daemon_client_without_spawn_edges_is_unchecked(self):
        self.fds.return_value = []
        self.db.execute('DROP TABLE thread_spawn_edges')
        with self.assertRaises(codex_tasks.Unchecked):
            self.check('after_stop', edits=self.daemon_rows)

    def test_daemon_root_read_error_is_unchecked(self):
        def edits(owner):
            self.daemon_rows(owner)
            self.rows[101]['error'] = FileNotFoundError()

        self.fds.return_value = []
        with self.assertRaises(codex_tasks.Unchecked):
            self.check('after_stop', edits=edits)

    def test_snapshot_uses_stat_parent_and_state_and_skips_disappearing_pids(self):
        with patch.object(procinfo, 'pids', return_value=[1, 100, 101]):
            self.stats.side_effect = [['S', '0'], ['Z', '1'], ProcessLookupError()]
            self.assertEqual(codex_tasks._process_table(), {1: (0, 'S'), 100: (1, 'Z')})

    def test_malformed_owner_stat_is_unchecked(self):
        with patch.object(procinfo, 'pids', return_value=[100]):
            self.stats.side_effect = IndexError
            with self.assertRaises(codex_tasks.Unchecked):
                codex_tasks.background_terminals({'owner_pid': 100, 'thread': THREAD})


class EmbeddedWorkTests(unittest.TestCase):
    def setUp(self):
        capture = json.loads((BUSY / 'busy.json').read_text())
        self.owner = capture['owner_pid']
        self.rows = {row['pid']: row for row in capture['processes']}
        self.host = next(pid for pid, row in self.rows.items() if row['comm'] == 'codex-code-mode')
        self.now = datetime.fromisoformat(capture['captured_at']).timestamp()
        folder = Path(self.enterContext(TemporaryDirectory()))
        (folder / 'uptime').write_text(f"{capture['uptime_seconds']} 0\n")
        self.paths = {}
        self.fdinfo = folder / str(self.owner) / 'fdinfo'
        self.fdinfo.mkdir(parents=True)
        fd_dir = self.fdinfo.with_name('fd')
        fd_dir.mkdir()
        for fd in capture['rollout_fds']:
            path = folder / fd['file']
            path.write_bytes((BUSY / path.name).read_bytes())
            (self.fdinfo / fd['fd']).write_text(f"pos:\t0\nflags:\t{fd['flags']}\n")
            (fd_dir / fd['fd']).symlink_to(path)
            self.paths[fd['fd']] = path
        self.root, self.child = self.paths['67'], self.paths['80']
        self.thread, self.subagent = [self.records(path)[0]['payload']['id'] for path in (self.root, self.child)]
        self.enterContext(patch.object(procinfo, 'DARWIN', False))
        self.enterContext(patch.object(procinfo, 'pids', side_effect=AssertionError('live scan')))
        self.enterContext(patch.object(procinfo, 'fd_targets', side_effect=self.fd_targets))
        self.enterContext(patch.object(procinfo, 'fd_flags', partial(procinfo.fd_flags, proc=folder)))
        self.enterContext(patch.object(procinfo, 'open_fd_file', partial(procinfo.open_fd_file, proc=folder)))
        self.enterContext(patch.object(procinfo, 'start_ms', partial(procinfo.start_ms, proc=folder)))
        self.enterContext(patch.object(procinfo.os, 'sysconf', return_value=capture['clock_ticks_per_second']))
        self.folder = folder
        self.stats = self.enterContext(patch.object(procinfo, 'stat_fields', side_effect=self.stat_fields))
        self.env = self.enterContext(patch.object(procinfo, 'environ', side_effect=self.environ))
        self.enterContext(patch.object(procinfo, 'comm', side_effect=lambda pid: self.rows[pid]['comm']))
        self.enterContext(patch.object(procinfo, 'argv', side_effect=lambda pid: [
            arg.encode() for arg in self.rows[pid].get('argv', [])]))

    def fd_targets(self, pid, **kwargs):
        self.assertEqual(pid, self.owner)
        return [(fd, str(path)) for fd, path in self.paths.items()]

    def stat_fields(self, pid, *args):
        # A kernel-layout stat line, parsed by the real reader: pgrp, session, tty_nr, then starttime (field 22).
        row = self.rows[pid]
        folder = self.folder / str(pid)
        folder.mkdir(exist_ok=True)
        (folder / 'stat').write_text(f"{pid} ({row['comm']}) {row['state']} {row['ppid']} {row.get('pgrp', pid)} "
                                     f"{row['sid']} {row.get('tty', 0)} -1 " + '0 ' * 13 + f"{row['start_ticks']} 0 0\n")
        return STAT_FIELDS(pid, proc=self.folder)

    def environ(self, pid):
        return [f'{key}={value}'.encode() for key, value in self.rows[pid]['tags'].items()]

    def check(self):
        table = {pid: (row['ppid'], row['state']) for pid, row in self.rows.items()}
        return codex_tasks.background_work({'owner_pid': self.owner, 'thread': self.thread},
                                           table=table, now=self.now)

    @staticmethod
    def records(path):
        return [json.loads(line) for line in path.read_text().splitlines()]

    @staticmethod
    def write(path, records):
        path.write_text(''.join(json.dumps(record) + '\n' for record in records))

    def append(self, path, kind, payload):
        records = self.records(path)
        records.append(dict(type=kind, ordinal=records[-1]['ordinal'] + 1,
                            timestamp='2026-12-05T07:16:40.000Z', payload=payload))
        self.write(path, records)

    def load_after_capture(self):
        after = json.loads((BUSY / 'after.json').read_text())
        # Reuse the earlier snapshot's argv, tags, and clock calibration for the same processes.
        self.rows = {row['pid']: self.rows[row['pid']] | row for row in after['processes']}
        self.child.write_bytes((BUSY / 'rollout-subagent-finished.jsonl').read_bytes())

    def wait_cell(self, output, cell='1'):
        self.append(self.root, 'response_item', dict(type='function_call', name='wait', call_id='wait-call',
                                                    arguments=json.dumps({'cell_id': cell})))
        self.append(self.root, 'response_item', dict(type='function_call_output', call_id='wait-call', output=output))

    def test_capture_shows_running_subagent_and_yield_with_no_async_hooks(self):
        self.assertEqual(self.check(), {
            'terminals': [], 'subagents': [{'thread': self.subagent, 'name': 'Archimedes'}],
            'cells': [{'thread': self.thread, 'cell': '1'}], 'hooks': [],
        })

    def test_finished_subagent_clears_but_uncollected_cell_stays_busy(self):
        self.load_after_capture()
        self.assertEqual(self.check(), {
            'terminals': [], 'subagents': [],
            'cells': [{'thread': self.thread, 'cell': '1'}], 'hooks': [],
        })

    def test_finished_subagent_clears_even_with_an_inherited_unmatched_start(self):
        self.load_after_capture()
        self.write(self.child, [record for record in self.records(self.child)
                                if record['payload'].get('type') != 'turn_aborted'])
        self.assertEqual(self.check()['subagents'], [])

    def test_collected_cell_and_finished_subagent_clear(self):
        self.load_after_capture()
        self.root.write_bytes((BUSY / 'rollout-root-collected.jsonl').read_bytes())
        self.assertEqual(self.check(), {'terminals': [], 'subagents': [], 'cells': [], 'hooks': []})

    def test_end_from_another_turn_leaves_the_subagent_busy_and_uses_its_path(self):
        records = self.records(self.child)
        records[0]['payload'].pop('agent_nickname')
        records[0]['payload']['source']['subagent']['thread_spawn'].pop('agent_nickname')
        self.write(self.child, records)
        self.append(self.child, 'event_msg', {'type': 'task_complete', 'turn_id': 'another-turn'})
        self.assertEqual(self.check()['subagents'], [{'thread': self.subagent, 'name': '/root/timer'}])
        records[0]['payload']['source']['subagent']['thread_spawn']['agent_path'] = ''
        self.write(self.child, records)
        self.assertEqual(self.check()['subagents'], [{'thread': self.subagent, 'name': None}])

    def test_inherited_open_start_alone_is_clear_and_boundary_is_inclusive(self):
        records = self.records(self.child)
        boundary = records[0]['payload']['subagent_history_start_ordinal']
        self.write(self.child, [r for r in records if r['ordinal'] < boundary
                                and r['payload'].get('type') != 'turn_aborted'])
        self.assertEqual(self.check()['subagents'], [])
        # The first own record can be a start at the boundary, despite the trimmed physical line count.
        own_start = next(r for r in records if r['ordinal'] >= boundary and r['payload']['type'] == 'task_started')
        self.write(self.child, [*self.records(self.child), dict(own_start, ordinal=boundary)])
        self.assertEqual(self.check()['subagents'], [{'thread': self.subagent, 'name': 'Archimedes'}])

    def test_stale_unmatched_subagent_start_is_clear(self):
        records = self.records(self.child)
        for record in records:
            record['timestamp'] = '2026-12-05T07:00:00.000Z'
        self.write(self.child, records)
        self.assertEqual(self.check()['subagents'], [])

    def test_wait_collection_headers_including_missing_cell(self):
        finish = ['Script terminated', 'Script failed', 'Script failed\n'
                  'Wall time 0.0 seconds\nOutput:\nScript error:\nexec cell 1 not found']
        initial = self.records(self.root)
        for header in finish:
            with self.subTest(header=header):
                self.write(self.root, initial)
                self.wait_cell([{'type': 'input_text', 'text': header}])
                self.assertEqual(self.check()['cells'], [])

    def test_unrelated_waits_generic_errors_and_abort_do_not_collect(self):
        self.wait_cell('Script completed', cell='2')
        self.wait_cell('Transport error\nScript completed')
        self.wait_cell('Script running with cell ID 1\nWall time: 0.0 seconds')
        self.append(self.root, 'event_msg', {'type': 'turn_aborted', 'turn_id': 'later-turn'})
        self.assertEqual(self.check()['cells'], [{'thread': self.thread, 'cell': '1'}])

    def test_cell_ids_are_scoped_to_the_rollout(self):
        self.append(self.child, 'response_item', dict(type='custom_tool_call', name='exec', call_id='child-exec'))
        self.append(self.child, 'response_item', dict(type='custom_tool_call_output', call_id='child-exec',
                                                     output='Script running with cell ID 1'))
        self.wait_cell('Script completed')
        self.assertEqual(self.check()['cells'], [{'thread': self.subagent, 'cell': '1'}])

    def test_yield_without_a_host_is_clear(self):
        self.rows[self.host]['state'] = 'Z'
        self.assertEqual(self.check()['cells'], [])
        del self.rows[self.host]
        self.assertEqual(self.check()['cells'], [])

    def test_host_generation_bound_with_two_hosts(self):
        earlier = self.rows[self.host].copy()
        self.rows[self.host]['start_ticks'] += 1000
        self.assertEqual(self.check()['cells'], [])
        self.rows[99] = earlier
        self.assertEqual(self.check()['cells'], [{'thread': self.thread, 'cell': '1'}])

    def test_unknown_root_turn_format_and_running_root_turn_refuse(self):
        records = self.records(self.root)
        for kinds in ({'task_started', 'task_complete'}, {'task_complete'}):
            with self.subTest(kinds=kinds):
                self.write(self.root, [r for r in records if r['payload'].get('type') not in kinds])
                message = 'no matching turn' if 'task_started' in kinds else 'running turn'
                with self.assertRaisesRegex(codex_tasks.Unchecked, message):
                    self.check()

    def test_complete_malformed_record_refuses_and_partial_tail_is_skipped(self):
        with self.root.open('ab') as stream:
            stream.write(b'{"type":"event_msg","payload":{"type":"task_started"')
        self.assertEqual(self.check()['cells'], [{'thread': self.thread, 'cell': '1'}])
        with self.root.open('ab') as stream:
            stream.write(b'\n{}\n')
        with self.assertRaises(codex_tasks.Unchecked):
            self.check()

    def test_complete_relevant_record_with_bad_shape_refuses(self):
        self.append(self.child, 'event_msg', {'type': 'task_complete', 'turn_id': []})
        with self.assertRaises(codex_tasks.Unchecked):
            self.check()

    def test_read_only_rollout_is_ignored_and_unreadable_flags_refuse(self):
        (self.fdinfo / '80').write_text('flags:\t02102000\n')
        self.child.write_text('This must never be read.\n')
        self.assertEqual(self.check()['subagents'], [])
        (self.fdinfo / '80').write_text('pos:\t0\n')
        with self.assertRaises(codex_tasks.Unchecked):
            self.check()

    def test_capture_counts_python_hook_but_excludes_systemd_inhibit(self):
        capture = json.loads((BUSY / 'hook.json').read_text())
        # Use placeholders for the stat fields the capture did not measure.
        self.rows.update({row['pid']: dict(row, state='S', start_ticks=0) for row in capture['processes']})
        work = self.check()
        self.assertEqual(work['hooks'], [{'pid': 2763990, 'command': 'python3'}])
        self.assertEqual(work['terminals'], [])

    def test_session_leader_tagged_as_a_terminal_is_excluded_from_hooks(self):
        self.rows[99] = dict(ppid=self.owner, state='S', comm='hook', sid=99, start_ticks=76825000,
                             tags={'CODEX_TOOL_CALL_ID': 'exec-99'})
        work = self.check()
        self.assertEqual(work['hooks'], [])
        self.assertEqual(work['terminals'], [{'pid': 99, 'command': 'hook'}])

    def test_vanished_child_is_skipped_and_permission_error_refuses(self):
        self.rows[99] = dict(ppid=self.owner, state='S', comm='hook', sid=99, start_ticks=76825000, tags={})
        for error in (FileNotFoundError, ProcessLookupError, PermissionError):
            with self.subTest(error=error):
                self.env.side_effect = lambda pid: self.environ(pid) if pid != 99 else self.raise_error(error)
                if error is PermissionError:
                    with self.assertRaises(codex_tasks.Unchecked):
                        self.check()
                else:
                    self.assertEqual(self.check()['hooks'], [])

    @staticmethod
    def raise_error(error):
        raise error

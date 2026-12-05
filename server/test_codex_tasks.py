"""Codex background work checks against captured rollouts and process trees."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from datetime import datetime
from functools import partial
from io import BytesIO
import json
from pathlib import Path
import sqlite3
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
        self.stats = self.enterContext(patch.object(procinfo, 'stat_fields', side_effect=lambda pid: [
            self.rows[pid]['state'], str(self.rows[pid]['ppid']), '1', '1']))
        self.enterContext(patch.object(procinfo, 'comm', side_effect=lambda pid: self.rows[pid]['comm']))
        self.enterContext(patch.object(procinfo, 'argv', side_effect=lambda pid: self.rows[pid].get('argv', [b'codex'])))
        self.env = self.enterContext(patch.object(procinfo, 'environ', side_effect=self.environ))
        self.enterContext(patch.object(procinfo, 'uid', side_effect=lambda pid: self.rows[pid].get('uid', 1000)))
        self.rollout = '/sessions/rollout-test.jsonl'
        self.fds = self.enterContext(patch.object(procinfo, 'fd_targets', side_effect=self.fd_targets))
        self.enterContext(patch.object(procinfo, 'fd_flags', return_value=1))
        self.enterContext(patch.object(procinfo, 'open_fd_file', side_effect=lambda *_: BytesIO(
            json.dumps(dict(type='session_meta', timestamp='2026-12-05T07:00:00Z',
                            payload={'id': THREAD})).encode() + b'\n')))
        self.enterContext(patch.object(procinfo, 'start_ticks', return_value=100))
        self.enterContext(patch.object(procinfo, 'start_ms', return_value=1000))
        self.owner_holds_root = True
        self.daemon_holds_root = True
        db = agents.codex_database()
        self.addCleanup(db.close)
        db.execute('INSERT INTO threads (id, rollout_path, archived, source) VALUES (?, ?, 0, ?)',
                   (THREAD, self.rollout, 'cli'))
        db.execute('CREATE TABLE IF NOT EXISTS thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT PRIMARY KEY, status TEXT)')
        db.executemany('INSERT INTO thread_spawn_edges VALUES (?, ?, ?)',
                       [(THREAD, 'child', 'closed'), ('child', 'grandchild', 'open'), ('other', 'unrelated', 'open')])
        folder = Path(self.enterContext(TemporaryDirectory()))
        for thread in ('child', 'grandchild'):
            path = folder / f'rollout-{thread}.jsonl'
            path.write_text(json.dumps(dict(type='session_meta', timestamp='2026-12-05T07:00:00Z',
                                           payload={'id': thread})) + '\n')
            db.execute('INSERT INTO threads (id, rollout_path, archived, source) VALUES (?, ?, 0, ?)',
                       (thread, str(path), 'subagent'))
        self.db = db
        self.enterContext(patch.object(agents, 'codex_database', return_value=db))

    def environ(self, pid):
        row = self.rows[pid]
        if 'error' in row:
            raise row['error']
        return [f'{key}={value}'.encode() for key, value in row['tags'].items()]

    def fd_targets(self, pid, *, strict=False):
        if self.rows[pid].get('uid', 1000) != 1000:
            raise PermissionError(pid)
        held = self.daemon_holds_root if pid == 101 else self.owner_holds_root
        return [('7', self.rollout)] if held else []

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
        self.owner_holds_root = False
        self.assertEqual(self.check('after_stop', edits=self.daemon_rows),
                         [{'pid': 102, 'command': 'sleep'}, {'pid': 104, 'command': 'sleep'},
                          {'pid': 105, 'command': 'tail'}])

    def test_daemon_fallback_skips_daemons_of_other_users(self):
        def edits(owner):
            self.daemon_rows(owner)
            self.rows[107] = dict(ppid=1, state='S', comm='codex', tags={}, uid=1001,
                                  argv=[b'codex', b'app-server', b'--listen', b'unix://'])
            self.rows[108] = dict(ppid=107, state='S', comm='sleep', uid=1001,
                                  tags={'CODEX_TOOL_CALL_ID': 'exec-6', 'CODEX_THREAD_ID': THREAD})

        self.owner_holds_root = False
        self.assertEqual(self.check('after_stop', edits=edits),
                         [{'pid': 102, 'command': 'sleep'}, {'pid': 104, 'command': 'sleep'},
                          {'pid': 105, 'command': 'tail'}])

    def test_daemon_fallback_requires_a_live_daemon_holding_the_root(self):
        self.owner_holds_root = False
        self.daemon_holds_root = False
        with self.assertRaisesRegex(codex_tasks.Unchecked, 'could not find the Codex history writer'):
            self.check('after_stop', edits=self.daemon_rows)

    def test_daemon_fallback_refuses_a_read_only_root_descriptor(self):
        self.owner_holds_root = False
        with patch.object(procinfo, 'fd_flags', return_value=0):
            with self.assertRaises(codex_tasks.Unchecked):
                self.check('after_stop', edits=self.daemon_rows)

    def test_daemon_client_without_spawn_edges_is_unchecked(self):
        self.owner_holds_root = False
        self.db.execute('DROP TABLE thread_spawn_edges')
        with self.assertRaises(codex_tasks.Unchecked):
            self.check('after_stop', edits=self.daemon_rows)

    def test_daemon_root_read_error_is_unchecked(self):
        def edits(owner):
            self.daemon_rows(owner)
            self.rows[101]['error'] = FileNotFoundError()

        self.owner_holds_root = False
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
        self.fds = self.enterContext(patch.object(procinfo, 'fd_targets', side_effect=self.fd_targets))
        self.enterContext(patch.object(procinfo, 'fd_flags', partial(procinfo.fd_flags, proc=folder)))
        self.enterContext(patch.object(procinfo, 'open_fd_file', partial(procinfo.open_fd_file, proc=folder)))
        self.enterContext(patch.object(procinfo, 'start_ms', partial(procinfo.start_ms, proc=folder)))
        self.enterContext(patch.object(procinfo.os, 'sysconf', return_value=capture['clock_ticks_per_second']))
        self.folder = folder
        self.db_path = folder / 'state.sqlite'
        db = sqlite3.connect(self.db_path)
        db.executescript('CREATE TABLE threads (id TEXT, rollout_path TEXT, archived INT, source TEXT);'
                         'CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT, status TEXT);')
        db.execute("INSERT INTO threads VALUES (?, ?, 0, 'cli')", (self.thread, str(self.root)))
        db.commit()
        db.close()
        self.enterContext(patch.object(agents, 'codex_database', side_effect=lambda: sqlite3.connect(self.db_path)))
        self.stats = self.enterContext(patch.object(procinfo, 'stat_fields', side_effect=self.stat_fields))
        self.env = self.enterContext(patch.object(procinfo, 'environ', side_effect=self.environ))
        self.enterContext(patch.object(procinfo, 'uid', side_effect=lambda pid: self.rows[pid].get('uid', 1000)))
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

    def wait_cell(self, output, cell='1', *, arguments=None):
        turn = 'wait-turn'
        self.append(self.root, 'event_msg', dict(type='task_started', turn_id=turn))
        self.append(self.root, 'response_item', dict(type='function_call', name='wait', call_id='wait-call',
                                                    arguments=arguments or json.dumps({'cell_id': cell})))
        self.append(self.root, 'response_item', dict(type='function_call_output', call_id='wait-call', output=output))
        self.append(self.root, 'event_msg', dict(type='task_complete', turn_id=turn))

    def test_read_only_root_fd_without_daemon_refuses(self):
        (self.fdinfo / '67').write_text('flags:\t0\n')
        with self.assertRaisesRegex(codex_tasks.Unchecked, 'could not find the root history writer'):
            self.check()

    def test_owner_with_child_writer_cannot_use_an_unrelated_daemon(self):
        self.rows[99] = dict(ppid=1, state='S', comm='codex', tags={}, sid=99, start_ticks=76825000,
                             argv=['codex', 'app-server', '--listen', 'unix://'])
        targets = self.fd_targets(self.owner)
        self.fds.side_effect = lambda pid, **_: targets if pid == self.owner else [('67', str(self.root))]
        (self.fdinfo / '67').write_text('flags:\t0\n')
        flags = procinfo.fd_flags
        with patch.object(procinfo, 'fd_flags', side_effect=lambda pid, fd: 1 if pid == 99 else flags(pid, fd)), \
                self.assertRaisesRegex(codex_tasks.Unchecked, 'root history writer'):
            self.check()

    def test_indexed_child_without_a_row_or_path_refuses(self):
        del self.paths['80']
        with sqlite3.connect(self.db_path) as db:
            db.execute("INSERT INTO thread_spawn_edges VALUES (?, ?, 'open')", (self.thread, self.subagent))
        for has_row in (False, True):
            with self.subTest(has_row=has_row):
                if has_row:
                    with sqlite3.connect(self.db_path) as db:
                        db.execute("INSERT INTO threads VALUES (?, NULL, 0, 'subagent')", (self.subagent,))
                with self.assertRaisesRegex(codex_tasks.Unchecked, 'subagent history'):
                    self.check()

    def test_missing_writer_for_a_grandchild_reads_its_rollout(self):
        del self.paths['80']
        with sqlite3.connect(self.db_path) as db:
            intermediate = self.folder / 'rollout-intermediate.jsonl'
            meta = self.records(self.child)[0]
            self.write(intermediate, [dict(meta, payload=meta['payload'] | {'id': 'intermediate'})])
            db.executemany("INSERT INTO thread_spawn_edges VALUES (?, ?, 'open')",
                           [(self.thread, 'intermediate'), ('intermediate', self.subagent)])
            db.execute("INSERT INTO threads VALUES (?, ?, 0, 'subagent')", ('intermediate', str(intermediate)))
            db.execute("INSERT INTO threads VALUES (?, ?, 0, 'subagent')", (self.subagent, str(self.child)))
        self.assertEqual(self.check()['subagents'], [{'thread': self.subagent, 'name': 'Archimedes'}])
        self.child.unlink()
        with self.assertRaises(codex_tasks.Unchecked):
            self.check()

    def test_capture_shows_running_subagent_and_yield_with_no_async_hooks(self):
        self.assertEqual(self.check(), {
            'terminals': [], 'subagents': [{'thread': self.subagent, 'name': 'Archimedes'}],
            'cells': [{'thread': self.thread, 'name': None, 'cell': '1'}], 'hooks': [],
        })

    def test_finished_subagent_clears_but_uncollected_cell_stays_busy(self):
        self.load_after_capture()
        self.assertEqual(self.check(), {
            'terminals': [], 'subagents': [],
            'cells': [{'thread': self.thread, 'name': None, 'cell': '1'}], 'hooks': [],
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

    def test_end_from_another_turn_refuses_and_running_subagent_uses_its_path(self):
        records = self.records(self.child)
        records[0]['payload'].pop('agent_nickname')
        records[0]['payload']['source']['subagent']['thread_spawn'].pop('agent_nickname')
        self.write(self.child, records)
        self.assertEqual(self.check()['subagents'], [{'thread': self.subagent, 'name': '/root/timer'}])
        records[0]['payload']['source']['subagent']['thread_spawn']['agent_path'] = ''
        self.write(self.child, records)
        self.assertEqual(self.check()['subagents'], [{'thread': self.subagent, 'name': None}])
        self.append(self.child, 'event_msg', {'type': 'task_complete', 'turn_id': 'another-turn'})
        with self.assertRaisesRegex(codex_tasks.Unchecked, 'outside a known turn'):
            self.check()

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

    def test_stale_unmatched_subagent_start_refuses(self):
        records = self.records(self.child)
        for record in records:
            record['timestamp'] = '2026-12-05T07:00:00.000Z'
        self.write(self.child, records)
        with self.assertRaisesRegex(codex_tasks.Unchecked, 'old Codex subagent turn'):
            self.check()

    def test_forward_clock_step_keeps_the_old_cell_pending(self):
        self.now += 5 * 60
        with self.assertRaises(codex_tasks.Unchecked):
            self.check()
        self.load_after_capture()
        self.assertEqual(self.check()['cells'], [{'thread': self.thread, 'name': None, 'cell': '1'}])
        self.wait_cell('Script failed\nexec cell 1 not found')
        self.assertEqual(self.check()['cells'], [])

    def test_wait_collection_headers_including_missing_cell(self):
        finish = ['Script terminated', 'Script failed', 'Script failed\n'
                  'Wall time 0.0 seconds\nOutput:\nScript error:\nexec cell 1 not found']
        initial = self.records(self.root)
        for header in finish:
            with self.subTest(header=header):
                self.write(self.root, initial)
                self.wait_cell([{'type': 'input_text', 'text': header}])
                self.assertEqual(self.check()['cells'], [])

    def test_failed_wait_does_not_mask_a_later_terminal_wait(self):
        initial = self.records(self.root)
        for output in ('failed to parse function arguments: invalid type', 'An unrecognised wait failure'):
            with self.subTest(output=output):
                self.write(self.root, initial)
                parse_error = output.startswith('failed to parse')
                self.wait_cell(output, arguments='{"cell_id":1}' if parse_error else None)
                self.wait_cell('Script completed', cell='2')
                if parse_error:
                    self.assertEqual(self.check()['cells'][0]['cell'], '1')
                else:
                    with self.assertRaisesRegex(codex_tasks.Unchecked, 'Code Mode wait output'):
                        self.check()
                self.wait_cell('Script failed')
                self.assertEqual(self.check()['cells'], [])

    def test_unrelated_waits_and_abort_do_not_collect(self):
        self.wait_cell('Script completed', cell='2')
        self.wait_cell('aborted before dispatch')
        self.wait_cell('aborted by user after 1.2s')
        self.wait_cell('wait expects JSON arguments')
        self.wait_cell('Script running with cell ID 1\nWall time: 0.0 seconds')
        self.append(self.root, 'event_msg', {'type': 'task_started', 'turn_id': 'later-turn'})
        self.append(self.root, 'event_msg', {'type': 'turn_aborted', 'turn_id': 'later-turn'})
        self.assertEqual(self.check()['cells'], [{'thread': self.thread, 'name': None, 'cell': '1'}])

    def test_cell_ids_are_scoped_to_the_rollout(self):
        self.append(self.child, 'response_item', dict(type='custom_tool_call', name='exec', call_id='child-exec'))
        self.append(self.child, 'response_item', dict(type='custom_tool_call_output', call_id='child-exec',
                                                     output='Script running with cell ID 1'))
        self.wait_cell('Script completed')
        self.assertEqual(self.check()['cells'], [{'thread': self.subagent, 'name': 'Archimedes', 'cell': '1'}])

    def test_only_a_later_successful_parent_close_retires_child_work(self):
        self.wait_cell('Script completed')
        with sqlite3.connect(self.db_path) as db:
            db.execute("INSERT INTO thread_spawn_edges VALUES (?, ?, 'closed')", (self.thread, self.subagent))
            db.execute("INSERT INTO threads VALUES (?, ?, 0, 'subagent')", (self.subagent, str(self.child)))
        del self.paths['80']
        self.append(self.child, 'response_item', dict(type='custom_tool_call', name='exec', call_id='child-exec'))
        self.append(self.child, 'response_item', dict(type='custom_tool_call_output', call_id='child-exec',
                                                     output='Script running with cell ID 1'))
        turn = 'close-turn'
        self.append(self.root, 'event_msg', dict(type='task_started', turn_id=turn))
        self.append(self.root, 'response_item', dict(type='function_call', namespace='multi_agent_v1',
                                                    name='close_agent', call_id='close-call',
                                                    arguments=json.dumps({'target': self.subagent.upper()})))
        initial = self.records(self.root)
        for output in ('Close failed', '{"previous_status":"running"}'):
            with self.subTest(output=output):
                self.write(self.root, initial)
                self.append(self.root, 'event_msg', dict(
                    type='item_completed', turn_id=turn,
                    item=dict(type='CollabAgentToolCall', tool='close_agent', status='completed',
                              receiver_thread_ids=[self.subagent], agents_states={self.subagent: 'running'})))
                self.append(self.root, 'response_item', dict(type='function_call_output', call_id='close-call',
                                                             output=output))
                records = self.records(self.root)
                records[-1]['timestamp'] = '2026-12-05T07:16:41.000Z'
                self.write(self.root, records)
                self.append(self.root, 'event_msg', dict(type='task_complete', turn_id=turn))
                work = self.check()
                if output == 'Close failed':
                    self.assertTrue(work['cells'])
                    self.assertTrue(work['subagents'])
                else:
                    self.assertFalse(work['cells'])
                    self.assertFalse(work['subagents'])
                    self.append(self.child, 'event_msg', dict(type='task_started', turn_id='new-turn'))
                    records = self.records(self.child)
                    records[-1]['timestamp'] = '2026-12-05T07:16:42.000Z'
                    self.write(self.child, records)
                    self.assertTrue(self.check()['subagents'])

    def test_legacy_fork_with_copied_cell_refuses_attribution(self):
        self.load_after_capture()
        records = self.records(self.root)
        self.root.write_bytes((BUSY / 'rollout-root-collected.jsonl').read_bytes())
        meta = self.records(self.child)[0]
        del meta['payload']['subagent_history_start_ordinal']
        self.write(self.child, [meta, *records[1:]])
        with self.assertRaisesRegex(codex_tasks.Unchecked, 'legacy Codex subagent'):
            self.check()

    def test_yield_without_a_recognised_host_stays_pending(self):
        self.rows[self.host]['argv'] = ['unknown-host']
        self.assertEqual([item['cell'] for item in self.check()['cells']], ['1'])
        self.rows[self.host]['state'] = 'Z'
        self.assertEqual(self.check()['cells'][0]['cell'], '1')
        del self.rows[self.host]
        self.assertEqual(self.check()['cells'][0]['cell'], '1')

    def test_host_generation_uses_earliest_recognised_host_and_prioritises_its_cells(self):
        earlier = self.rows[self.host].copy()
        self.rows[self.host]['start_ticks'] += 1000
        self.append(self.root, 'event_msg', dict(type='task_started', turn_id='new-yield'))
        self.append(self.root, 'response_item', dict(type='custom_tool_call', name='exec', call_id='new-exec'))
        self.append(self.root, 'response_item', dict(type='custom_tool_call_output', call_id='new-exec',
                                                    output='Script running with cell ID 2'))
        self.append(self.root, 'event_msg', dict(type='task_complete', turn_id='new-yield'))
        self.assertEqual([item['cell'] for item in self.check()['cells']], ['2', '1'])
        earlier['argv'] = ['different-host', '--listen', 'grpc+stdio://']
        self.rows[99] = earlier
        self.assertEqual([item['cell'] for item in self.check()['cells']], ['1', '2'])
        earlier['argv'] = ['/work/bin/code-mode-host']
        self.assertEqual([item['cell'] for item in self.check()['cells']], ['1', '2'])

    def test_renamed_turn_start_refuses_even_with_an_old_pair(self):
        records = self.records(self.root)
        last_start = next(r for r in reversed(records) if r['payload'].get('type') == 'task_started')
        last_start['payload']['type'] = 'new_turn_start'
        self.write(self.root, records)
        with self.assertRaisesRegex(codex_tasks.Unchecked, 'outside a known turn.*0\\.172\\.0'):
            self.check()

    def test_renamed_child_start_without_a_response_refuses(self):
        initial = self.records(self.child)
        for finish in (True, False):
            with self.subTest(finish=finish):
                if finish:
                    self.load_after_capture()
                else:
                    self.write(self.child, initial)
                self.append(self.child, 'event_msg', dict(type='renamed_start', turn_id='new-turn'))
                with self.assertRaisesRegex(codex_tasks.Unchecked, 'outside a known turn'):
                    self.check()

    def test_late_command_completion_requires_its_known_finished_turn(self):
        turn = next(r['payload']['turn_id'] for r in reversed(self.records(self.root))
                    if r['payload'].get('type') == 'task_complete')
        event = dict(type='item_completed', turn_id=turn,
                     item=dict(type='CommandExecution', source='unified_exec_startup'))
        self.append(self.root, 'event_msg', event)
        self.append(self.root, 'event_msg', event | {
            'item': {'type': 'SubAgentActivity', 'kind': 'completed'},
        })
        self.assertEqual(self.check()['cells'][0]['cell'], '1')
        self.append(self.root, 'event_msg', event | {'turn_id': 'unknown'})
        with self.assertRaisesRegex(codex_tasks.Unchecked, 'outside a known turn'):
            self.check()

    def test_review_completion_matches_the_review_even_with_a_delegate_turn(self):
        self.load_after_capture()
        self.root.write_bytes((BUSY / 'rollout-root-collected.jsonl').read_bytes())
        self.append(self.root, 'event_msg', dict(type='item_completed', turn_id='review',
                                                item=dict(type='EnteredReviewMode')))
        self.append(self.root, 'event_msg', dict(type='task_started', turn_id='delegate', root_turn_id='review'))
        for item_type in ('ExitedReviewMode', 'AgentMessage'):
            self.append(self.root, 'event_msg', dict(type='item_completed', turn_id='review',
                                                    item=dict(type=item_type)))
        self.append(self.root, 'event_msg', dict(type='task_complete', turn_id='review'))
        self.assertEqual(self.check(), {'terminals': [], 'subagents': [], 'cells': [], 'hooks': []})

    def test_code_mode_output_without_its_call_refuses(self):
        records = self.records(self.root)
        output = next(r for r in records if r['payload'].get('type') == 'custom_tool_call_output')
        records = [r for r in records if r['payload'].get('type') != 'custom_tool_call']
        for header in ('Script running with cell ID 1', 'Script completed'):
            with self.subTest(header=header):
                output['payload']['output'] = header
                self.write(self.root, records)
                with self.assertRaisesRegex(codex_tasks.Unchecked, 'without a matching call'):
                    self.check()

    def test_only_known_context_fragments_can_appear_between_turns(self):
        records = self.records(self.root)
        records[0]['payload']['thread_source'] = 'guardian_review'
        self.write(self.root, records)
        reminder = dict(type='message', role='developer', content=[{'type': 'input_text', 'text': 'Reminder'}],
                        internal_chat_message_metadata_passthrough={
                            'content_item_kinds': ['guardian.followup_review_reminder']})
        self.append(self.root, 'response_item', reminder)
        self.append(self.root, 'response_item', dict(reminder, role='user',
                                                    internal_chat_message_metadata_passthrough={
                                                        'content_item_kinds': ['user.goal.omitted']}))
        self.assertEqual(self.check()['cells'][0]['cell'], '1')
        self.append(self.root, 'response_item', dict(reminder, role='user'))
        with self.assertRaisesRegex(codex_tasks.Unchecked, 'outside a known turn'):
            self.check()

    def test_running_root_turn_refuses_but_a_crash_leftover_can_clear(self):
        self.wait_cell('Script completed')
        self.append(self.root, 'event_msg', {'type': 'task_started', 'turn_id': 'later'})
        with self.assertRaisesRegex(codex_tasks.Unchecked, 'running turn'):
            self.check()
        self.load_after_capture()
        self.now += 300
        del self.rows[self.host]
        self.assertEqual(self.check()['cells'], [])

    def test_unknown_code_mode_output_refuses_even_without_a_host(self):
        records = self.records(self.root)
        output = next(r['payload'] for r in records if r['payload'].get('type') == 'custom_tool_call_output')
        del self.rows[self.host]
        for invalid_output in ('Cell 1 is running', [{'type': 'input_image'}]):
            with self.subTest(output=invalid_output):
                output['output'] = invalid_output
                self.write(self.root, records)
                with self.assertRaisesRegex(codex_tasks.Unchecked, 'Code Mode output.*0\\.172\\.0'):
                    self.check()

    def test_partial_tail_and_initial_metadata_refuse(self):
        self.load_after_capture()
        for path, prefix in ((self.child, self.child.read_bytes()), (self.root, b'')):
            with self.subTest(path=path.name):
                saved = path.read_bytes()
                path.write_bytes(prefix + b'{"type":"event_msg","payload":{"type":"task_started"')
                with self.assertRaisesRegex(codex_tasks.Unchecked, 'incomplete record'):
                    self.check()
                path.write_bytes(saved)

    def test_complete_relevant_record_with_bad_shape_refuses(self):
        self.append(self.child, 'event_msg', {'type': 'task_complete', 'turn_id': []})
        with self.assertRaises(codex_tasks.Unchecked):
            self.check()

    def test_malformed_complete_envelope_refuses(self):
        with self.root.open('ab') as stream:
            stream.write(b'{"timestamp":"2026-12-05T07:16:40.000Z","type":"event_msg",'
                         b'"payload":{"type":"token_count",invalid}}\n')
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

    def test_session_leader_with_empty_tool_tag_is_a_hook(self):
        self.rows[99] = dict(ppid=self.owner, state='S', comm='hook', sid=99, start_ticks=76825000,
                             tags={'CODEX_TOOL_CALL_ID': ''})
        work = self.check()
        self.assertEqual(work['hooks'], [{'pid': 99, 'command': 'hook'}])
        self.assertEqual(work['terminals'], [])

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

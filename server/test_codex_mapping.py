import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from threading import Barrier
import unittest
from unittest.mock import ANY, call, Mock, patch
from types import SimpleNamespace

import agents
import procinfo
import prompt_actions
import terminal_input
import terminal_replies


class CodexRolloutCacheTests(unittest.TestCase):
    first = '/r/rollout-first.jsonl'
    second = '/r/rollout-second.jsonl'

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.database = self.folder / 'state_5.sqlite'
        self.wal = self.database.with_name(self.database.name + '-wal')
        self.writer = self.enterContext(closing(sqlite3.connect(self.database)))
        self.writer.execute('CREATE TABLE threads (id TEXT, rollout_path TEXT, archived INT, source TEXT)')
        self.insert('first', self.first)
        self.enterContext(patch.object(agents.paths, 'CODEX', self.folder))
        self.fds = self.enterContext(patch.object(procinfo, 'fd_targets'))
        self.queries = []

    def insert(self, thread, path, archived=0, source='cli'):
        with self.writer:
            self.writer.execute('INSERT INTO threads VALUES (?, ?, ?, ?)', (thread, path, archived, source))

    def lookup(self, *targets, strict=False):
        self.fds.return_value = list(enumerate(targets))
        with closing(agents.codex_database()) as reader:
            reader.set_trace_callback(self.trace)
            return agents.open_rollout(reader, 100, strict=strict)

    def trace(self, query):
        if query.startswith('SELECT') and 'FROM threads' in query:
            self.queries.append(query)

    def change_stamp(self, path):
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))

    def test_reuses_one_query_across_connections_then_rebuilds_on_db_change(self):
        self.assertFalse(self.wal.exists())
        self.assertEqual(self.lookup(self.first), ('first', self.first))
        self.assertIsNone(self.lookup(self.second))
        self.assertEqual(len(self.queries), 1)

        self.insert('second', self.second, source='vscode')
        self.change_stamp(self.database)
        self.assertEqual(self.lookup(self.second), ('second', self.second))
        self.assertEqual(self.lookup(self.first), ('first', self.first))
        self.assertEqual(len(self.queries), 2)

    def test_rebuilds_on_wal_change(self):
        self.assertEqual(self.writer.execute('PRAGMA journal_mode=WAL').fetchone(), ('wal',))
        self.insert('wal-first', '/r/rollout-wal-first.jsonl')
        db_before = self.database.stat()
        self.assertEqual(self.lookup(self.first), ('first', self.first))
        self.assertIsNone(self.lookup(self.second))
        self.assertEqual(len(self.queries), 1)

        self.insert('second', self.second)
        self.change_stamp(self.wal)
        db_after = self.database.stat()
        self.assertEqual((db_after.st_ino, db_after.st_size, db_after.st_mtime_ns),
                         (db_before.st_ino, db_before.st_size, db_before.st_mtime_ns))
        self.assertEqual(self.lookup(self.second), ('second', self.second))
        self.assertEqual(self.lookup(self.first), ('first', self.first))
        self.assertEqual(len(self.queries), 2)

    def test_replaced_file_does_not_take_rows_from_an_old_connection(self):
        self.assertEqual(self.lookup(self.first), ('first', self.first))
        replacement = self.folder / 'replacement'
        with closing(sqlite3.connect(replacement)) as db, db:
            db.execute('CREATE TABLE threads (id TEXT, rollout_path TEXT, archived INT, source TEXT)')
            db.execute("INSERT INTO threads VALUES ('replacement', ?, 0, 'cli')", (self.first,))
        self.writer.close()
        with closing(agents.codex_database()) as old_reader:
            replacement.replace(self.database)
            self.assertEqual(self.lookup(self.first), ('replacement', self.first))
            self.assertEqual(agents.open_rollout(old_reader, 100), ('first', self.first))
            self.assertEqual(self.lookup(self.first), ('replacement', self.first))
        self.assertEqual(len(self.queries), 2)

    def test_concurrent_connections_share_one_build(self):
        self.fds.return_value = [('7', self.first)]
        callers = Barrier(4, timeout=5)

        def lookup(_):
            with closing(agents.codex_database()) as reader:
                reader.set_trace_callback(self.trace)
                callers.wait()
                return agents.open_rollout(reader, 100)

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(lookup, range(4))), [('first', self.first)] * 4)
        self.assertEqual(len(self.queries), 1)

    def test_filters_rows_and_requires_one_distinct_match(self):
        archived = '/r/rollout-archived.jsonl'
        child = '/r/rollout-child.jsonl'
        self.insert('archived', archived, archived=1)
        self.insert('child', child, source='subagent')
        self.insert('second', self.second, source='vscode')
        self.assertIsNone(self.lookup(archived, child))
        self.assertEqual(self.lookup(archived, self.first, child, self.first), ('first', self.first))
        self.assertIsNone(self.lookup(self.first, self.second))

    def test_finds_a_thread_by_the_id_in_its_file_name_without_reading_the_table(self):
        ids = {name: f'019a0000-0000-7000-8000-00000000000{n}' for n, name in enumerate(('mine', 'archived', 'child', 'moved', 'other'))}
        files = {name: f'/r/rollout-2026-12-28T10-00-00-{thread}.jsonl' for name, thread in ids.items()}
        self.insert(ids['mine'], files['mine'])
        self.insert(ids['archived'], files['archived'], archived=1)
        self.insert(ids['child'], files['child'], source='subagent')
        self.assertEqual(self.lookup(files['mine'], files['archived'], files['child']), (ids['mine'], files['mine']))
        self.assertIsNone(self.lookup(files['archived'], files['child']))
        self.assertTrue(self.queries)
        self.assertTrue(all('WHERE id=' in query for query in self.queries), self.queries)
        # The name alone proves nothing: the row must hold this exact path.
        self.insert(ids['moved'], '/elsewhere/' + files['moved'].rsplit('/', 1)[1])
        self.assertIsNone(self.lookup(files['moved']))
        # A row that has the path under another id still counts, as before.
        self.insert('renamed', files['other'])
        self.change_stamp(self.database)
        self.assertEqual(self.lookup(files['other']), ('renamed', files['other']))
        self.assertIsNone(self.lookup(files['mine'], files['other']))

    def test_fd_read_failure_still_raises_in_strict_mode(self):
        self.lookup(self.first)  # A warm map does not make an unreadable process match.
        self.fds.side_effect = PermissionError
        self.assertIsNone(self.lookup(self.first))
        with self.assertRaises(PermissionError):
            self.lookup(self.first, strict=True)

    def test_in_memory_stand_in_reads_its_own_rows(self):
        empty = self.folder / 'empty'
        self.fds.return_value = [('7', self.first)]
        with patch.object(agents.paths, 'CODEX', empty), closing(agents.codex_database()) as reader:
            self.assertIsNone(agents.open_rollout(reader, 100))
            reader.execute('INSERT INTO threads (id, rollout_path, archived, source) VALUES (?, ?, 0, ?)',
                           ('memory', self.first, 'cli'))
            self.assertEqual(agents.open_rollout(reader, 100), ('memory', self.first))


class CodexMappingTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE threads (id,rollout_path,cwd,archived,source,created_at_ms,updated_at_ms)')
        self.db.executemany('INSERT INTO threads VALUES (?,?,?,?,?,?,?)', [
            ('older', '/r/rollout-older.jsonl', '/work', 0, 'cli', 100000, 500000),
            ('newer', '/r/rollout-newer.jsonl', '/work', 0, 'cli', 200000, 600000),
            ('child', '/r/rollout-child.jsonl', '/work', 0, 'subagent', 200000, 700000)])

    def test_each_process_owns_its_open_transcript_despite_same_folder(self):
        for pid, expected in ((100, 'older'), (200, 'newer')):
            with patch.object(procinfo, 'argv', return_value=[b'codex']), \
                    patch.object(agents, 'started_ms', return_value=90000), \
                    patch.object(procinfo, 'fd_targets', return_value=[('7', f'/r/rollout-{expected}.jsonl'), ('8', '/r/rollout-child.jsonl')]):
                self.assertEqual(agents.codex_thread(self.db, pid, '1', '/work')[0], expected)

    def test_discovery_keeps_both_conversations_visible(self):
        run = Mock(return_value=SimpleNamespace(returncode=0, stdout='%1\t$1\twork\t0.0\t100\t/work\n%2\t$1\twork\t1.0\t200\t/work\n'))
        with patch.object(agents.pane_view, 'zoom_repair_all'), \
                patch.object(procinfo, 'table', return_value={100: (1, 'codex'), 200: (1, 'codex')}), \
                patch.object(agents, 'process_start', side_effect=str), \
                patch.object(agents, 'started_ms', return_value=90000), \
                patch.object(procinfo, 'argv', return_value=[b'codex']), \
                patch.object(procinfo, 'fd_targets', side_effect=lambda pid: [('7', '/r/rollout-' + ('older' if pid == 100 else 'newer') + '.jsonl')]), \
                patch.object(agents, 'codex_database', return_value=self.db), \
                patch.object(agents.codex_provider, 'pane_profile', return_value=None), \
                patch.object(agents, 'codex_names', return_value={}):
            entries = agents.discover({}, run)
        self.assertEqual([entry['thread'] for entry in entries], ['older', 'newer'])
        self.assertFalse(any(entry.get('pending_conversation') for entry in entries))

    def test_real_open_rollout_wins_over_newer_thread(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'rollout-owner.jsonl'
            path.write_text('')
            self.db.execute("INSERT INTO threads VALUES ('owner', ?, '/elsewhere', 0, 'cli', 1, 2)", (str(path),))
            with path.open('a'):
                self.assertEqual(agents.codex_thread(self.db, os.getpid(), '1', '/work'), ('owner', str(path)))

    def test_disappearing_fds_allow_existing_fallback(self):
        with patch.object(procinfo, 'fd_targets', side_effect=ProcessLookupError), \
                patch.object(procinfo, 'argv', return_value=[b'codex']), \
                patch.object(agents, 'started_ms', return_value=90000):
            self.assertEqual(agents.codex_thread(self.db, 100, '1', '/work')[0], 'newer')


DAEMON = '01a1eae5-ca2d-74f2-97f3-d4f02d0085b6'
GAMMA = '01a1eafe-c07e-7c71-8ae6-59f3176a4450'
LONE = '01a1eae3-a292-7530-8e9d-2cbb5c0ffee0'


class CodexDaemonBindingTests(unittest.TestCase):
    """Plain `codex` 0.169 panes are clients of one app-server daemon: no pane holds a rollout open. The pane title that
    Codex sets ("<thread name> | <folder>") is the client's own word for its thread."""

    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE threads (id,rollout_path,cwd,archived,source,created_at_ms,updated_at_ms,name)')
        self.db.executemany('INSERT INTO threads VALUES (?,?,?,?,?,?,?,?)', [
            (DAEMON, '/r/beta.jsonl', '/srv/u/Documents', 0, 'vscode', 100_000, 300_000, 'Reply with beta'),
            (GAMMA, '/r/gamma.jsonl', '/srv/u/Documents', 0, 'vscode', 200_000, 400_000, 'Reply with gamma'),
            (LONE, '/r/lone.jsonl', '/srv/u/Documents', 0, 'vscode', 150_000, 160_000, None)])
        self.titles = {}
        self.panes = {}
        self.sessions = {}
        self.tmux_fails = False
        self.argv = {}
        self.items = None
        for target, kwargs in ((procinfo, {'fd_targets': lambda pid: []}),
                               (procinfo, {'argv': lambda pid: self.argv.get(pid, [b'codex'])}),
                               (procinfo, {'uid': lambda pid: os.geteuid()}),
                               (agents, {'started_ms': lambda ticks: int(ticks)}),
                               (agents, {'codex_title_items': lambda: self.items}),
                               (agents, {'tmux_titles': lambda: {'buildhost', 'ip-10-0-0-5'}}),  # this host's names
                               (agents, {'codex_database': lambda: SimpleNamespace(execute=self.db.execute, close=lambda: None)})):
            patcher = patch.multiple(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_tmux(self, command, **_):
        if 'list-panes' in command and '#{pane_pid}' in command[-1]:
            if self.tmux_fails:
                raise subprocess.TimeoutExpired(command, 5)
            return SimpleNamespace(returncode=0, stdout=''.join(f'{pane}\t{1000 + pid}\t{self.sessions.get(pane, "main")}\t\t/srv/u/Documents\n'
                                                               for pane, pid in self.panes.items()))
        if 'list-panes' in command:
            if self.tmux_fails:
                return SimpleNamespace(returncode=1, stdout='')
            return SimpleNamespace(returncode=0, stdout=''.join(f'{pane}\t{title}\n' for pane, title in self.titles.items()))
        if 'display-message' in command:
            pane = command[command.index('-t') + 1]
            if pane not in self.titles:  # tmux gave no title
                return SimpleNamespace(returncode=1, stdout='')
            return SimpleNamespace(returncode=0, stdout=self.titles[pane] + '\n')
        return SimpleNamespace(returncode=0, stdout='')

    def send_check(self, entry, starts, processes=None, untitled=False):
        """terminal_input.verify_codex for `entry`, with the live panes {pane: (pid, start)} of `starts`."""
        self.panes = {pane: pid for pane, (pid, _) in starts.items()}
        table = dict(processes or {})
        for pid, _ in starts.values():
            table[1000 + pid] = (1, 'zsh')
            table[pid] = (1000 + pid, 'codex')
        with patch.object(procinfo, 'table', lambda run=None: table), \
                patch.object(agents, 'process_start', lambda pid: next(str(s) for p, s in starts.values() if p == pid)):
            terminal_input.verify_codex(entry, self.run_tmux, untitled=untitled)

    def resume(self, entries, thread):
        """POST /mobile/api/resume of `thread` (History > Resume) while discovery shows `entries`."""
        import server
        owners = ''.join(f"{entry['id']}\t{pid}\t0\t\n" for pid, entry in enumerate(entries, start=100))
        run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=owners, stderr=''))
        handler = object.__new__(server.Handler)
        payload = json.dumps({'id': thread, 'agent': 'codex', 'name': 'past-chat'}).encode()
        handler.path, handler.command, handler.rfile = '/mobile/api/resume', 'POST', io.BytesIO(payload)
        handler.headers = {'Host': 'phone.test', 'Origin': 'http://phone.test', 'X-Codex-Mobile': '1',
                           'Content-Length': str(len(payload))}
        handler.respond, handler.deny = Mock(), Mock(return_value=False)
        with patch.object(server.sleep_state, '_resume_reservations', {}), patch.object(server.subprocess, 'run', run), \
                patch.object(server, 'sessions', return_value=entries), \
                patch.object(server.sleep_state, 'process_argv', return_value=('/bin/sh',)):
            handler.do_POST()
        return handler.respond.call_args.args

    def bind(self, *panes, processes=None):
        entries = [{'id': pane, 'agent': 'codex', 'owner_pid': pid, 'process_start': str(start), 'cwd': '/srv/u/Documents'}
                   for pane, pid, start in panes]
        agents.bind_codex(self.db, entries, self.run_tmux, processes)
        return {entry['id']: entry for entry in entries}

    def test_two_daemon_panes_in_one_folder_keep_their_own_threads(self):
        self.titles = {'%11': 'Reply with beta | Documents', '%12': '\u2819 Reply with gamma | Documents'}
        entries = self.bind(('%11', 11, 50_000), ('%12', 12, 60_000))
        self.assertEqual((entries['%11']['thread'], entries['%12']['thread']), (DAEMON, GAMMA))
        self.assertEqual(entries['%11']['transcript'], '/r/beta.jsonl')
        self.assertEqual(entries['%12']['codex_binding'], 'title')

    def test_wake_discovery_requires_a_title_and_daemon_loaded_rollout(self):
        rollout = '/r/rollout-beta.jsonl'
        self.db.execute('UPDATE threads SET rollout_path=? WHERE id=?', (rollout, DAEMON))
        self.titles = {'%11': 'Reply with beta | Documents'}
        self.argv[99] = [b'codex', b'app-server', b'--listen']
        self.argv[11] = [b'codex', b'resume', DAEMON.encode()]
        processes = {11: (1, 'codex'), 99: (1, 'codex')}

        for table, title, expected in ((processes, self.titles['%11'], True),
                                       ({11: (1, 'codex')}, self.titles['%11'], False),
                                       (processes, '', False)):
            with self.subTest(processes=table, title=title):
                self.titles['%11'] = title
                entry = {'id': '%11', 'agent': 'codex', 'owner_pid': 11, 'process_start': '50000',
                         'cwd': '/srv/u/Documents'}
                with patch.object(procinfo, 'fd_targets', side_effect=lambda pid: [('7', rollout)] if pid == 99 else []):
                    agents.bind_codex(self.db, [entry], self.run_tmux, table, strict=True, pane_id='%11')
                self.assertEqual(bool(entry.get('codex_daemon_loaded')), expected)
                if expected:
                    self.assertEqual((entry['thread'], entry['codex_binding'], entry['codex_title_read']),
                                     (DAEMON, 'title', True))

    def test_clear_or_reused_pane_waits_instead_of_taking_a_named_thread(self):
        self.titles = {'%11': 'Reply with beta | Documents', '%12': 'Documents'}  # %12 after /clear, or a new process
        entries = self.bind(('%11', 11, 50_000), ('%12', 99, 390_000))
        self.assertEqual(entries['%11']['thread'], DAEMON)
        self.assertTrue(entries['%12']['pending_conversation'])
        self.assertNotIn('codex_candidates', entries['%12'])

    def test_resumed_unnamed_thread_is_bound(self):
        self.titles = {'%11': 'Documents'}
        self.argv[11] = [b'codex', b'resume', LONE.encode()]
        self.assertEqual(self.bind(('%11', 11, 500_000))['%11']['thread'], LONE)

    def test_title_outranks_the_resume_argument_after_resume_in_the_tui(self):
        self.titles = {'%11': 'Reply with gamma | Documents'}
        self.argv[11] = [b'codex', b'resume', LONE.encode()]
        self.assertEqual(self.bind(('%11', 11, 500_000))['%11']['thread'], GAMMA)

    def test_a_shared_name_is_settled_by_the_other_panes_binding(self):
        self.db.execute("UPDATE threads SET name='Fix tests' WHERE id IN (?,?)", (DAEMON, GAMMA))
        self.db.execute("UPDATE threads SET rollout_path='/r/rollout-gamma.jsonl' WHERE id=?", (GAMMA,))
        self.titles = {'%11': 'Fix tests | Documents', '%12': 'Fix tests | Documents'}
        with patch.object(procinfo, 'fd_targets', lambda pid: [('7', '/r/rollout-gamma.jsonl')] if pid == 12 else []):
            entries = self.bind(('%11', 11, 50_000), ('%12', 12, 60_000))
        self.assertEqual((entries['%12']['thread'], entries['%12']['codex_binding']), (GAMMA, 'open'))
        self.assertEqual((entries['%11']['thread'], entries['%11']['codex_binding']), (DAEMON, 'title'))

    def test_a_shared_name_is_not_settled_by_the_resume_argument(self):
        self.db.execute("UPDATE threads SET name='Fix tests' WHERE id IN (?,?)", (DAEMON, GAMMA))
        self.titles = {'%11': 'Fix tests | Documents'}
        self.argv[11] = [b'codex', b'resume', DAEMON.encode()]  # the start argument: /resume in the TUI may have switched
        self.assertTrue(self.bind(('%11', 11, 500_000))['%11']['pending_conversation'])

    def test_a_tie_is_a_guess_and_never_takes_a_bound_thread(self):
        self.db.execute("UPDATE threads SET name='Fix tests' WHERE id IN (?,?)", (DAEMON, GAMMA))
        self.titles = {'%11': 'Fix tests | Documents', '%12': 'Fix tests | Documents'}
        entries = self.bind(('%11', 11, 50_000), ('%12', 12, 60_000))
        for entry in entries.values():
            self.assertTrue(entry['pending_conversation'])
            self.assertEqual(entry['codex_candidates'], [GAMMA, DAEMON])

    def test_panes_without_thread_titles_never_share_a_guess(self):
        self.items = ['spinner', 'project-name']
        self.titles = {'%11': 'Documents', '%12': 'Documents'}
        entries = self.bind(('%11', 11, 50_000), ('%12', 12, 60_000))
        self.assertEqual([entry.get('codex_candidates') for entry in entries.values()], [[GAMMA, DAEMON, LONE]] * 2)
        self.assertTrue(all(entry['pending_conversation'] for entry in entries.values()))

    def test_one_pane_without_thread_titles_keeps_the_old_guess(self):
        self.items = ['project-name']
        self.titles = {'%11': 'Documents'}
        entries = self.bind(('%11', 11, 50_000))
        self.assertEqual((entries['%11']['thread'], entries['%11']['codex_binding']), (GAMMA, 'guess'))

    def test_thread_id_title_matches_a_cut_id(self):
        self.items = ['thread-id']
        self.titles = {'%11': LONE[:29] + '...'}
        self.assertEqual(self.bind(('%11', 11, 500_000))['%11']['thread'], LONE)

    def test_a_title_cut_at_the_limit_never_reads_as_fresh(self):
        self.items = ['thread-name', 'project-name', 'thread-id']
        for title in (('x' * 228) + ' | ' + LONE[:9], 'x' * 240):  # Codex cuts at 240 with no mark
            self.assertEqual(len(title), agents.TITLE_MAX)
            self.titles = {'%11': title}
            entry = self.bind(('%11', 11, 800_000), processes=self.daemon(LONE))['%11']
            self.assertEqual((entry['codex_title_read'], entry.get('codex_candidates')), (False, [LONE]))
            with self.assertRaisesRegex(RuntimeError, 'could not read'):
                self.send_check(dict(entry), {'%11': (11, 800_000)}, processes=self.daemon(LONE))

    def test_send_check_uses_the_current_title(self):
        entry = {'id': '%11', 'owner_pid': 11, 'process_start': '50000', 'cwd': '/srv/u/Documents', 'thread': DAEMON}
        self.titles = {'%11': 'Reply with beta | Documents'}
        self.send_check(entry, {'%11': (11, 50_000)})
        for title in ('Reply with gamma | Documents', 'Documents'):  # switched, or after /clear
            self.titles = {'%11': title}
            with self.assertRaisesRegex(RuntimeError, 'changed'):
                self.send_check(entry, {'%11': (11, 50_000)})

    def test_send_check_refuses_when_the_title_cannot_be_read(self):
        entry = {'id': '%11', 'owner_pid': 11, 'process_start': '50000', 'cwd': '/srv/u/Documents', 'thread': LONE}
        self.titles = {'%11': '\u2819 Documents'}  # the first turn of a new thread: no name yet
        with self.assertRaisesRegex(RuntimeError, 'cannot confirm'):  # a folder guess shows the chat but never sends
            self.send_check(entry, {'%11': (11, 50_000)})
        self.tmux_fails = True
        with self.assertRaises(RuntimeError):
            self.send_check(entry, {'%11': (11, 50_000)})
        self.tmux_fails = False
        self.titles = {}  # tmux answers but not for this pane
        with self.assertRaisesRegex(RuntimeError, 'title'):
            self.send_check(entry, {'%11': (11, 50_000)})
        self.items = ['project-name']  # a layout without the thread: discovery may guess, sends wait
        self.titles = {'%11': 'Documents'}
        guessed = self.bind(('%11', 11, 50_000))['%11']
        self.assertEqual(guessed['codex_binding'], 'guess')
        with self.assertRaisesRegex(RuntimeError, 'terminal_title'):
            self.send_check(dict(entry, thread=guessed['thread']), {'%11': (11, 50_000)})

    def test_send_check_refuses_an_ambiguous_pending_pane(self):
        self.db.execute("UPDATE threads SET name='Fix tests' WHERE id IN (?,?)", (DAEMON, GAMMA))
        self.titles = {'%11': 'Fix tests | Documents'}
        entry = self.bind(('%11', 11, 50_000))['%11']
        with self.assertRaisesRegex(RuntimeError, 'cannot tell'):
            self.send_check(entry, {'%11': (11, 50_000)})

    def test_send_check_lets_a_new_session_send_its_first_message(self):
        self.titles = {'%11': 'Documents'}
        self.items = ['spinner', 'thread-id']
        self.titles = {'%11': '\u2819'}
        entry = self.bind(('%11', 11, 500_000))['%11']
        self.assertTrue(entry['pending_conversation'])
        self.send_check(entry, {'%11': (11, 500_000)})

    def test_send_check_agrees_with_discovery_when_another_pane_settles_a_tie(self):
        self.db.execute("UPDATE threads SET name='Fix tests' WHERE id IN (?,?)", (DAEMON, GAMMA))
        self.db.execute("UPDATE threads SET rollout_path='/r/rollout-gamma.jsonl' WHERE id=?", (GAMMA,))
        self.titles = {'%11': 'Fix tests | Documents', '%12': 'Fix tests | Documents'}
        with patch.object(procinfo, 'fd_targets', lambda pid: [('7', '/r/rollout-gamma.jsonl')] if pid == 12 else []):
            entries = self.bind(('%11', 11, 50_000), ('%12', 12, 60_000))
            self.assertEqual(entries['%11']['thread'], DAEMON)
            self.send_check(entries['%11'], {'%11': (11, 50_000), '%12': (12, 60_000)})

    def test_send_check_keeps_an_open_rollout_when_ps_fails(self):
        self.db.execute("UPDATE threads SET rollout_path='/r/rollout-gamma.jsonl' WHERE id=?", (GAMMA,))
        entry = {'id': '%11', 'owner_pid': 11, 'process_start': '50000', 'cwd': '/srv/u/Documents', 'thread': GAMMA}

        def ps_times_out(run=None):
            raise subprocess.TimeoutExpired('ps', 5)
        with patch.object(procinfo, 'fd_targets', lambda pid: [('7', '/r/rollout-gamma.jsonl')] if pid == 11 else []), \
                patch.object(procinfo, 'table', ps_times_out):
            terminal_input.verify_codex(entry, self.run_tmux)
            with self.assertRaisesRegex(RuntimeError, 'could not check'):
                terminal_input.verify_codex(dict(entry, thread=DAEMON), self.run_tmux)

    def test_send_check_uses_the_current_open_rollout_without_a_pane_scan(self):
        self.db.execute("UPDATE threads SET rollout_path='/r/rollout-gamma.jsonl' WHERE id=?", (GAMMA,))
        entry = {'id': '%11', 'owner_pid': 11, 'thread': GAMMA, 'codex_binding': 'open'}
        with patch.object(procinfo, 'fd_targets', return_value=[('7', '/r/rollout-gamma.jsonl')]), \
                patch.object(agents, 'codex_recheck') as recheck:
            terminal_input.verify_codex(entry, self.run_tmux)
            with self.assertRaisesRegex(terminal_input.ConversationChanged, 'Codex conversation changed'):
                terminal_input.verify_codex(dict(entry, thread=DAEMON), self.run_tmux)
            recheck.assert_not_called()

    def test_a_missing_title_never_lets_the_resume_argument_send(self):
        self.argv[11] = [b'codex', b'resume', DAEMON.encode()]
        entry = {'id': '%11', 'owner_pid': 11, 'process_start': '50000', 'cwd': '/srv/u/Documents', 'thread': DAEMON}
        self.titles = {}  # tmux answers without this pane; the pane may have switched to Gamma in the TUI
        with self.assertRaises(RuntimeError):
            self.send_check(entry, {'%11': (11, 50_000)}, processes=self.daemon(DAEMON, GAMMA))

    def test_an_unknown_name_never_passes_as_an_empty_chat(self):
        self.titles = {'%11': 'First unmatched name | Documents'}
        entry = self.bind(('%11', 11, 50_000))['%11']
        self.assertTrue(entry['pending_conversation'])
        self.titles = {'%11': 'Second unmatched name | Documents'}
        with self.assertRaisesRegex(RuntimeError, 'cannot tell'):
            self.send_check(entry, {'%11': (11, 50_000)})

    def test_action_required_with_a_thread_of_that_name_stays_unresolved(self):
        self.db.execute("UPDATE threads SET name='[ ! ] Action Required' WHERE id=?", (DAEMON,))
        self.titles = {'%11': '[ ! ] Action Required | Documents', '%12': 'Reply with gamma | Documents'}
        entries = self.bind(('%11', 11, 50_000), ('%12', 12, 60_000))
        self.assertTrue(entries['%11']['pending_conversation'])
        with self.assertRaisesRegex(RuntimeError, 'cannot tell'):
            self.send_check(entries['%11'], {'%11': (11, 50_000), '%12': (12, 60_000)})
        self.items = ['thread-name', 'project-name']  # no activity item: Codex never shows "Action Required"
        self.assertEqual(self.bind(('%11', 11, 50_000))['%11']['thread'], DAEMON)

    def test_action_required_keeps_the_unnamed_thread_when_another_pane_owns_the_name(self):
        self.db.execute("UPDATE threads SET name='[ ! ] Action Required' WHERE id=?", (DAEMON,))
        self.titles = {'%11': '\u2819 [ ! ] Action Required | Documents', '%12': '[ ! ] Action Required | Documents'}
        entries = self.bind(('%11', 11, 50_000), ('%12', 12, 800_000), processes=self.daemon(DAEMON, LONE))
        self.assertEqual((entries['%11']['thread'], entries['%12'].get('codex_candidates')), (DAEMON, [LONE]))
        self.assertTrue(entries['%12']['codex_unresolved'])

    def test_the_unnamed_candidate_survives_when_the_named_thread_is_in_another_folder(self):
        self.db.execute("UPDATE threads SET name='[ ! ] Action Required', cwd='/other/Documents' WHERE id=?", (GAMMA,))
        self.titles = {'%11': '[ ! ] Action Required | Documents', '%12': '\u2819 [ ! ] Action Required | Documents'}
        entries = self.bind(('%11', 11, 800_000), ('%12', 12, 50_000), processes=self.daemon(GAMMA, LONE))
        self.assertEqual((entries['%12']['thread'], entries['%11'].get('codex_candidates')), (GAMMA, [LONE]))

    def test_action_required_keeps_the_unnamed_thread_as_a_candidate(self):
        self.db.execute("UPDATE threads SET name='[ ! ] Action Required' WHERE id=?", (DAEMON,))
        self.titles = {'%11': '[ ! ] Action Required | Documents'}  # LONE is unnamed and waits for approval
        entry = self.bind(('%11', 11, 800_000), processes=self.daemon(DAEMON, LONE))['%11']
        self.assertEqual(sorted(entry['codex_candidates']), sorted([DAEMON, LONE]))

    def test_side_shells_do_not_count_in_the_send_check(self):
        self.titles = {'%11': 'Reply with gamma | Documents', '%40': 'Reply with gamma | Documents'}
        entry = self.bind(('%11', 11, 50_000))['%11']
        self.sessions = {'%40': agents.SIDE_SHELLS}
        self.send_check(entry, {'%11': (11, 50_000), '%40': (40, 60_000)})

    def test_an_unreadable_layout_never_uses_the_resume_argument(self):
        self.items = ['thread-title', 'project-name']
        self.argv[11] = [b'codex', b'resume', DAEMON.encode()]
        self.titles = {'%11': 'Reply with gamma | Documents'}  # switched to Gamma in the TUI
        entry = self.bind(('%11', 11, 500_000), processes=self.daemon(DAEMON, GAMMA))['%11']
        self.assertNotEqual(entry.get('codex_binding'), 'resume')
        with self.assertRaises(RuntimeError):
            self.send_check(dict(entry, thread=DAEMON), {'%11': (11, 500_000)}, processes=self.daemon(DAEMON, GAMMA))

    def test_a_promoted_tie_takes_its_thread_from_an_earlier_guess(self):
        self.db.execute("UPDATE threads SET name='Fix tests' WHERE id IN (?,?)", (DAEMON, GAMMA))
        self.db.execute("UPDATE threads SET rollout_path='/r/rollout-gamma.jsonl' WHERE id=?", (GAMMA,))
        self.titles = {'%10': 'vim', '%11': 'Fix tests | Documents'}  # %10: a title that names nothing
        with patch.object(procinfo, 'fd_targets', lambda pid: [('7', '/r/rollout-gamma.jsonl')] if pid == 12 else []):
            entries = self.bind(('%10', 10, 50_000), ('%11', 11, 55_000), ('%12', 12, 60_000))
        self.assertEqual((entries['%11']['thread'], entries['%12']['thread']), (DAEMON, GAMMA))
        self.assertNotIn(entries['%10']['thread'], (DAEMON, GAMMA))

    def test_a_tie_is_not_promoted_when_another_pane_could_show_the_thread(self):
        self.db.execute("UPDATE threads SET name='Fix tests' WHERE id IN (?,?)", (DAEMON, GAMMA))
        self.db.execute("UPDATE threads SET rollout_path='/r/rollout-gamma.jsonl' WHERE id=?", (GAMMA,))
        self.titles = {'%10': 'Fix tests | Documents', '%11': 'Fix tests | Documents'}
        with patch.object(procinfo, 'fd_targets', lambda pid: [('7', '/r/rollout-gamma.jsonl')] if pid == 12 else []):
            entries = self.bind(('%10', 10, 50_000), ('%11', 11, 55_000), ('%12', 12, 60_000))
        self.assertTrue(entries['%10']['pending_conversation'] and entries['%11']['pending_conversation'])

    def test_codex_inside_a_claude_pane_does_not_count_in_the_send_check(self):
        self.titles = {'%11': 'Reply with gamma | Documents', '%41': ''}
        entry = self.bind(('%11', 11, 50_000))['%11']
        self.send_check(entry, {'%11': (11, 50_000), '%41': (41, 60_000)}, processes={2041: (1041, 'claude')})
        with patch.object(agents, 'claude_registries', lambda processes: [{'pid': 1041, 'tmux': '/tmp/tmux-1/default,1,0.%41'}]):
            self.send_check(entry, {'%11': (11, 50_000), '%41': (41, 60_000)})  # Claude named by version (macOS)
        with patch.object(agents, 'claude_registries', lambda processes: [{'pid': 11, 'tmux': '/tmp/tmux-1/default,1,0.%99'}]):
            self.send_check(entry, {'%11': (11, 50_000)})  # a stale registry of a reused pid points at another pane

    def test_a_daemon_scan_failure_refuses_instead_of_widening(self):
        self.argv[11] = [b'codex', b'resume', DAEMON.encode()]
        self.titles = {'%11': '\u2819 Documents'}  # unnamed thread
        self.db.execute("UPDATE threads SET name=NULL WHERE id=?", (DAEMON,))
        entry = self.bind(('%11', 11, 500_000), processes=self.daemon(DAEMON))['%11']
        self.assertEqual((entry['thread'], entry['codex_binding']), (DAEMON, 'resume'))
        def unreadable(pid):
            if pid == 500:
                raise TimeoutError('lsof timed out')
            return []
        processes = self.daemon()  # the daemon still runs (its own patch of fd_targets goes first)
        with patch.object(procinfo, 'fd_targets', unreadable), self.assertRaisesRegex(RuntimeError, 'could not check'):
            self.send_check(entry, {'%11': (11, 500_000)}, processes=processes)

    def test_an_unreadable_foreign_daemon_preserves_title_binding_and_loaded_threads(self):
        self.titles = {'%11': 'Reply with beta | Documents'}
        self.db.execute('UPDATE threads SET name=? WHERE id=?', ('Reply with beta', GAMMA))
        pane = ('%11', 11, 50_000)
        own_processes = self.daemon(DAEMON)
        entry = self.bind(pane, processes=own_processes)['%11']
        self.assertEqual((entry['thread'], entry['codex_binding']), (DAEMON, 'title'))
        processes = self.unreadable_daemon(own_processes, PermissionError())
        with patch.object(procinfo, 'uid', return_value=os.geteuid() + 1):
            self.send_check(entry, {'%11': (11, 50_000)}, processes=processes)
            self.assertEqual(self.bind(pane, processes=processes)['%11'], entry)
            self.assertEqual(agents.daemon_threads(self.db, processes), {DAEMON})
            self.assertIsNone(agents.daemon_threads(self.db, {600: processes[600]}))

    def test_an_unreadable_own_daemon_refuses_a_title_bound_send(self):
        self.titles = {'%11': 'Reply with beta | Documents'}
        own_processes = self.daemon(DAEMON)
        entry = self.bind(('%11', 11, 50_000), processes=own_processes)['%11']
        self.assertEqual(entry['codex_binding'], 'title')
        processes = self.unreadable_daemon(own_processes, PermissionError())
        with self.assertRaisesRegex(RuntimeError, 'could not check'):
            self.send_check(entry, {'%11': (11, 50_000)}, processes=processes)

    def test_an_exited_daemon_does_not_block_a_title_bound_send(self):
        self.titles = {'%11': 'Reply with beta | Documents'}
        own_processes = self.daemon(DAEMON)
        entry = self.bind(('%11', 11, 50_000), processes=own_processes)['%11']
        processes = self.unreadable_daemon(own_processes, FileNotFoundError())
        with patch.object(procinfo, 'uid', side_effect=FileNotFoundError):
            self.send_check(entry, {'%11': (11, 50_000)}, processes=processes)

    def test_an_unreadable_foreign_codex_argv_does_not_block_a_title_bound_send(self):
        self.titles = {'%11': 'Reply with beta | Documents'}
        processes = self.daemon(DAEMON)
        entry = self.bind(('%11', 11, 50_000), processes=processes)['%11']
        argv = procinfo.argv

        def unreadable(pid):
            if pid == 600:
                raise PermissionError()
            return argv(pid)

        processes[600] = (1, 'codex')
        with patch.object(procinfo, 'argv', unreadable), patch.object(procinfo, 'uid', return_value=os.geteuid() + 1):
            self.send_check(entry, {'%11': (11, 50_000)}, processes=processes)

    def test_a_failed_uid_lookup_preserves_the_original_fd_error(self):
        error = PermissionError('cannot read descriptors')
        processes = self.unreadable_daemon(self.daemon(DAEMON), error)
        with patch.object(procinfo, 'uid', side_effect=PermissionError('cannot read uid')):
            with self.assertRaises(PermissionError) as raised:
                agents.daemon_threads(self.db, processes, strict=True)
            self.assertIs(raised.exception, error)
            self.assertIsNone(agents.daemon_threads(self.db, processes))

    def test_a_folder_guess_among_loaded_threads_reads_but_never_sends(self):
        self.db.execute("UPDATE threads SET name=NULL WHERE id IN (?,?)", (DAEMON, GAMMA))
        self.titles = {'%11': '\u2819 Documents'}
        entry = self.bind(('%11', 11, 50_000), processes=self.daemon(DAEMON, GAMMA))['%11']
        self.assertEqual(entry['codex_binding'], 'guess')
        self.assertEqual(sorted(entry['codex_candidates']), sorted([DAEMON, GAMMA]))
        with self.assertRaisesRegex(RuntimeError, 'cannot tell'):
            self.send_check(entry, {'%11': (11, 50_000)}, processes=self.daemon(DAEMON, GAMMA))

    def test_a_resume_argument_shows_the_chat_but_never_sends(self):
        self.argv[11] = [b'codex', b'resume', LONE.encode()]
        self.titles = {'%11': '\u2819 Documents'}
        entry = self.bind(('%11', 11, 500_000), processes=self.daemon(LONE))['%11']
        self.assertEqual((entry['thread'], entry['codex_binding']), (LONE, 'resume'))
        with self.assertRaisesRegex(RuntimeError, 'cannot confirm'):
            self.send_check(entry, {'%11': (11, 500_000)}, processes=self.daemon(LONE))

    def test_a_fresh_pane_never_shows_a_closed_panes_thread(self):
        # plain `codex` started 20 s after GAMMA began in a pane that has closed; the daemon still holds GAMMA
        self.db.execute("UPDATE threads SET name=NULL, created_at_ms=780000, updated_at_ms=790000 WHERE id=?", (GAMMA,))
        self.titles = {'%11': 'Documents'}
        entry = self.bind(('%11', 11, 800_000), processes=self.daemon(GAMMA))['%11']
        self.assertTrue(entry['pending_conversation'])
        self.assertEqual(entry['codex_candidates'], [GAMMA])
        with self.assertRaisesRegex(RuntimeError, 'cannot tell'):  # GAMMA might be open here: no first message yet
            self.send_check(entry, {'%11': (11, 800_000)}, processes=self.daemon(GAMMA))
        entry = self.bind(('%11', 11, 800_000), processes=self.daemon())['%11']  # the daemon unloads it
        self.assertNotIn('codex_candidates', entry)
        self.send_check(entry, {'%11': (11, 800_000)}, processes=self.daemon())

    def test_an_old_unnamed_thread_resumed_in_the_tui_never_passes_as_new(self):
        self.titles = {'%11': 'Documents'}  # `/resume` inside plain `codex` opened LONE, created long before
        entry = self.bind(('%11', 11, 800_000), processes=self.daemon(LONE))['%11']
        self.assertEqual((entry['pending_conversation'], entry['codex_candidates']), (True, [LONE]))
        with self.assertRaisesRegex(RuntimeError, 'cannot tell'):
            self.send_check(entry, {'%11': (11, 800_000)}, processes=self.daemon(LONE))
        self.titles = {'%11': 'Documents', '%12': 'Documents'}
        self.argv[12] = [b'codex', b'resume', LONE.encode()]  # another pane holds LONE by its argument: not a candidate
        with patch.object(procinfo, 'fd_targets', lambda pid: [('7', '/r/rollout-' + LONE + '.jsonl')] if pid in (12, 500) else []):
            entries = self.bind(('%11', 11, 800_000), ('%12', 12, 700_000))
        self.assertNotIn('codex_candidates', entries['%11'])

    def test_a_stale_startup_argument_never_hides_a_thread_another_pane_resumed(self):
        self.argv[11] = [b'codex', b'resume', LONE.encode()]  # pane 1 started on LONE, then ran /clear
        self.titles = {'%11': 'Documents', '%12': 'Documents'}  # pane 2 ran /resume LONE in its TUI
        entries = self.bind(('%11', 11, 700_000), ('%12', 12, 800_000), processes=self.daemon(LONE))
        self.assertEqual(entries['%11']['codex_binding'], 'resume')
        self.assertEqual((entries['%12']['pending_conversation'], entries['%12']['codex_candidates']), (True, [LONE]))
        with self.assertRaisesRegex(RuntimeError, 'cannot tell'):
            self.send_check(entries['%12'], {'%11': (11, 700_000), '%12': (12, 800_000)}, processes=self.daemon(LONE))

    def test_the_footer_folder_keeps_an_older_candidate(self):
        self.db.execute("UPDATE threads SET cwd='/other/Documents' WHERE id=?", (LONE,))
        self.titles = {'%11': 'Documents'}
        with patch.object(agents, 'footer_cwd', lambda run, pane: '/other/Documents'):
            entry = self.bind(('%11', 11, 800_000), processes=self.daemon(LONE))['%11']
            self.assertEqual((entry['pending_conversation'], entry['codex_candidates']), (True, [LONE]))
            with self.assertRaisesRegex(RuntimeError, 'cannot tell'):
                self.send_check(entry, {'%11': (11, 800_000)}, processes=self.daemon(LONE))

    def test_a_stale_startup_argument_never_hides_a_thread_from_the_fallback(self):
        self.db.execute("UPDATE threads SET cwd='/other/Documents', created_at_ms=650000 WHERE id=?", (LONE,))
        self.argv[11] = [b'codex', b'resume', LONE.encode()]  # pane 1 started on LONE, then ran /clear
        self.titles = {'%11': 'Documents', '%12': 'Documents'}  # older pane 2 ran /resume LONE; its footer is cut off
        entries = self.bind(('%11', 11, 700_000), ('%12', 12, 600_000), processes=self.daemon(LONE))
        self.assertIn(LONE, entries['%12'].get('codex_candidates', []))
        with self.assertRaisesRegex(RuntimeError, 'cannot'):
            self.send_check(entries['%12'], {'%11': (11, 700_000), '%12': (12, 600_000)}, processes=self.daemon(LONE))

    def test_a_shown_thread_id_outranks_an_older_startup_argument(self):
        self.items = ['activity', 'thread-id', 'project-name']
        self.argv[11] = [b'codex', b'resume', LONE.encode()]
        self.titles = {'%12': LONE[:29] + '... | Documents'}  # tmux gives no title for pane 1
        entries = self.bind(('%11', 11, 700_000), ('%12', 12, 800_000), processes=self.daemon(LONE))
        self.assertEqual((entries['%12']['thread'], entries['%12']['codex_binding']), (LONE, 'title'))
        self.send_check(entries['%12'], {'%11': (11, 700_000), '%12': (12, 800_000)}, processes=self.daemon(LONE))

    def test_an_unnamed_thread_of_another_folder_in_the_project_blocks_a_fresh_send(self):
        self.db.execute("UPDATE threads SET cwd='/work/Repo/lib' WHERE id=?", (LONE,))
        self.titles = {'%11': 'Repo'}  # the pane runs in /work/Repo/app and resumed LONE in the TUI
        entry = self.bind(('%11', 11, 800_000), processes=self.daemon(LONE))['%11']
        self.assertEqual((entry['pending_conversation'], entry['codex_candidates']), (True, [LONE]))

    def test_one_name_in_two_folders_is_a_tie_under_the_daemon(self):
        self.db.execute("UPDATE threads SET name='Fix tests' WHERE id IN (?,?)", (DAEMON, GAMMA))
        self.db.execute("UPDATE threads SET cwd='/other/Documents' WHERE id=?", (GAMMA,))
        self.titles = {'%11': 'Fix tests | Documents'}  # switched to the /other/Documents thread in the TUI
        entry = self.bind(('%11', 11, 50_000), processes=self.daemon(DAEMON, GAMMA))['%11']
        self.assertEqual(sorted(entry['codex_candidates']), sorted([DAEMON, GAMMA]))
        with self.assertRaisesRegex(RuntimeError, 'cannot tell'):
            self.send_check(dict(entry), {'%11': (11, 50_000)}, processes=self.daemon(DAEMON, GAMMA))

    def test_a_thread_of_another_folder_matches_by_its_own_project(self):
        self.db.execute("UPDATE threads SET cwd='/work/Repo/lib' WHERE id=?", (GAMMA,))
        self.titles = {'%11': 'Reply with gamma | Repo'}  # the pane runs in /srv/u/Documents and opened GAMMA in the TUI
        entry = self.bind(('%11', 11, 50_000), processes=self.daemon(DAEMON, GAMMA))['%11']
        self.assertEqual((entry['thread'], entry['codex_binding'], entry['codex_title_read']), (GAMMA, 'title', True))
        self.send_check(entry, {'%11': (11, 50_000)}, processes=self.daemon(DAEMON, GAMMA))

    def test_a_name_that_starts_with_a_spinner_frame(self):
        self.db.execute("UPDATE threads SET name=? WHERE id=?", ('\u2819 Fix tests', DAEMON))
        self.db.execute("UPDATE threads SET name='Fix tests' WHERE id=?", (GAMMA,))
        self.items = ['thread-name', 'project-name']  # no activity item: the frame is part of the name
        self.titles = {'%11': '\u2819 Fix tests | Documents'}
        self.assertEqual(self.bind(('%11', 11, 50_000))['%11']['thread'], DAEMON)
        self.items = None  # the default layout: an idle "\u2819 Fix tests" and a busy "Fix tests" look the same
        self.assertTrue(self.bind(('%11', 11, 50_000))['%11']['pending_conversation'])

    def test_a_loaded_thread_behind_many_newer_rows_stays_a_candidate(self):
        extra = [(f'01a1eb00-0000-7000-8000-0000000000{n:02}', f'/r/x{n}.jsonl', '/srv/u/Documents', 0, 'cli', 100_000, 500_000 + n, None)
                 for n in range(60)]
        self.db.executemany('INSERT INTO threads VALUES (?,?,?,?,?,?,?,?)', extra)
        self.items = ['project-name']
        self.titles = {'%11': 'Documents', '%12': 'Documents'}
        entries = self.bind(('%11', 11, 50_000), ('%12', 12, 60_000), processes=self.daemon(LONE, DAEMON))
        self.assertEqual(entries['%11']['codex_candidates'], [DAEMON, LONE])
        entries = self.bind(('%11', 11, 50_000), ('%12', 12, 60_000))  # no daemon: every row since the start
        self.assertEqual(len(entries['%11']['codex_candidates']), 63)

    def foreign(self, cwd, created, source='vscode'):
        """GAMMA as another program's conversation (VS Code, the Codex app, a daemon-attached TUI): unnamed, in `cwd`."""
        self.db.execute("UPDATE threads SET name=NULL, cwd=?, source=?, created_at_ms=?, updated_at_ms=? WHERE id=?",
                        (cwd, source, created, created + 5_000, GAMMA))

    def test_a_new_pane_never_takes_another_programs_conversation_of_another_folder(self):
        # B1375: the canary tab started 40 s after a daemon-attached TUI began a conversation in its own folder
        for created in (760_000, 810_000):  # before the pane started, and after it
            with self.subTest(created=created):
                self.foreign('/srv/u/spike', created)
                self.titles = {'%11': 'Documents'}
                entry = self.bind(('%11', 11, 800_000), processes=self.daemon(GAMMA))['%11']
                self.assertTrue(entry['pending_conversation'])
                self.assertNotIn('codex_candidates', entry)
                self.send_check(entry, {'%11': (11, 800_000)}, processes=self.daemon(GAMMA))
                # the trust card is drawn before any session: the send check must not ask for a thread title (B1374)
                self.send_check(entry, {'%11': (11, 800_000)}, processes=self.daemon(GAMMA), untitled=True)

    def test_a_trust_card_pane_may_skip_only_another_folders_loaded_threads(self):
        # B1374: on the 0.177.3 trust card Codex has set no title: tmux shows the host name, or nothing. Binding keeps
        # every loaded thread as a candidate, as before. Only the check of a screen Codex draws before any session (the
        # trust card, the first-run command center) skips threads of folders the pane does not name.
        for title, source, created, argv, folder in (
                ('buildhost', 'vscode', 760_000, None, '/srv/u/spike'), ('', 'cli', 810_000, None, '/srv/u/spike'),
                ('ip-10-0-0-5', 'cli', 50_000, [b'codex', b'-C', b'/srv/u/third'], '/srv/u/spike'),
                ('buildhost', 'vscode', 760_000, None, '/srv/u/buildhost')):
            with self.subTest(title=title, source=source, folder=folder):
                self.foreign(folder, created, source=source)
                self.db.execute("UPDATE threads SET cwd='/srv/u/spike2', name=NULL WHERE id=?", (LONE,))
                self.titles = {'%11': title}
                if argv:
                    self.argv[11] = argv
                entry = self.bind(('%11', 11, 800_000), processes=self.daemon(GAMMA, LONE))['%11']
                # the host-named folder's project matches the title: GAMMA alone, as on main
                self.assertEqual((entry['pending_conversation'], entry['codex_unresolved']), (True, True))
                self.assertEqual(sorted(entry['codex_candidates']), [GAMMA] if folder.endswith('buildhost') else sorted([GAMMA, LONE]))
                self.send_check(entry, {'%11': (11, 800_000)}, processes=self.daemon(GAMMA, LONE), untitled=True)
                # only the trust card may skip the title, or a project title that names a thread of another folder
                refusal = terminal_input.CodexUnresolved if folder.endswith('buildhost') else terminal_input.CodexTitleUnread
                with self.assertRaises(refusal):
                    self.send_check(entry, {'%11': (11, 800_000)}, processes=self.daemon(GAMMA, LONE))

    def test_a_trust_card_pane_keeps_a_loaded_thread_of_its_own_folders(self):
        # Codex may not have set the title of a session it began in the pane's folder yet
        for folder, argv, footer in (('/srv/u/Documents', None, None), ('/srv/u/third', [b'codex', b'-C', b'/srv/u/third'], None),
                                     ('/srv/u/moved', None, '/srv/u/moved')):
            with self.subTest(folder=folder), patch.object(agents, 'footer_cwd', lambda run, pane: footer):
                self.foreign(folder, 50_000)
                self.argv[11] = argv or [b'codex']
                self.titles = {'%11': 'buildhost'}
                entry = self.bind(('%11', 11, 800_000), processes=self.daemon(GAMMA))['%11']
                self.assertEqual((entry['pending_conversation'], entry['codex_candidates'], entry['codex_unresolved']),
                                 (True, [GAMMA], True))
                with self.assertRaises(terminal_input.CodexTitleUnread):
                    self.send_check(entry, {'%11': (11, 800_000)}, processes=self.daemon(GAMMA), untitled=True)

    def test_a_trust_card_pane_keeps_every_loaded_thread_when_its_title_may_name_one(self):
        # tmux gave no title, Codex cut it at 240 characters, or a custom layout Tether cannot read: the pane may show a
        # thread of any folder that it opened with /resume
        self.foreign('/srv/u/spike', 50_000)
        accents = 'e\u0301' * 20
        for title, items, folder in ((None, None, None), ('x' * agents.TITLE_MAX, None, None),
                                     ('gpt-6 | spike', ['model', 'project-name'], None), ('buildhost', ['model'], None),
                                     ('Fix it | spike', None, None),
                                     ('Work | /', None, '/'), ('Work | ' + accents, None, '/srv/' + accents)):
            with self.subTest(title=title and title[:10], items=items):
                if folder:
                    self.foreign(folder, 50_000)
                self.titles = {} if title is None else {'%11': title}
                self.items = items
                entry = self.bind(('%11', 11, 800_000), processes=self.daemon(GAMMA))['%11']
                self.assertEqual((entry['pending_conversation'], entry['codex_candidates'], entry['codex_unresolved']),
                                 (True, [GAMMA], True))
                with self.assertRaises(terminal_input.CodexTitleUnread):
                    self.send_check(entry, {'%11': (11, 800_000)}, processes=self.daemon(GAMMA), untitled=True)

    def test_a_pane_with_no_folder_skips_threads_only_by_its_footer(self):
        # tmux gives no path and Codex no -C: with no folder at all no thread is another folder's; the footer names one
        self.foreign('/srv/u/spike', 50_000)
        self.titles = {'%11': 'buildhost'}
        for footer, skipped in ((None, False), ('/srv/u/moved', True), ('/srv/u/spike', False)):
            with self.subTest(footer=footer), patch.object(agents, 'footer_cwd', lambda run, pane: footer):
                entries = [{'id': '%11', 'agent': 'codex', 'owner_pid': 11, 'process_start': '800000', 'cwd': ''}]
                agents.bind_codex(self.db, entries, self.run_tmux, self.daemon(GAMMA))
                self.assertEqual((entries[0]['pending_conversation'], entries[0]['codex_candidates']), (True, [GAMMA]))
                self.assertEqual(agents.foreign_candidates_only(entries[0], self.run_tmux), skipped)

    def test_a_session_whose_title_reads_as_tmuxs_own_keeps_the_send_and_resume_checks(self):
        # Review r2: (1) the pane resumed an unnamed thread of a folder named like the host, so Codex's title is the host
        # name; (2) Codex's Terminal Title setup cleared the title before it saved a layout. Both panes show a session:
        # binding keeps the thread as a candidate, a send asks for the title, and History > Resume selects the pane.
        for title, folder, refusal in (('buildhost', '/srv/u/buildhost', terminal_input.CodexUnresolved),
                                       ('', '/srv/u/spike', terminal_input.CodexTitleUnread)):
            with self.subTest(title=title):
                self.foreign(folder, 50_000)
                self.titles = {'%11': title}
                entry = self.bind(('%11', 11, 800_000), processes=self.daemon(GAMMA))['%11']
                self.assertEqual((entry['pending_conversation'], entry['codex_candidates'], entry['codex_unresolved']),
                                 (True, [GAMMA], True))
                with self.assertRaises(refusal):
                    self.send_check(entry, {'%11': (11, 800_000)}, processes=self.daemon(GAMMA))
                self.assertEqual(self.resume([entry], GAMMA), (409, {'error': 'That chat is already open.', 'pane': '%11'}))

    def test_without_a_daemon_a_new_pane_never_takes_a_conversation_of_another_folder(self):
        self.foreign('/srv/u/elsewhere', 810_000, source='cli')
        entry = self.bind(('%11', 11, 800_000), processes={11: (2, 'codex')})['%11']
        self.assertTrue(entry['pending_conversation'])
        self.assertNotIn('codex_candidates', entry)

    def test_a_new_pane_never_takes_a_conversation_begun_before_it_started(self):
        self.foreign('/srv/u/Documents', 760_000)
        self.titles = {'%11': 'Documents'}
        entry = self.bind(('%11', 11, 800_000), processes=self.daemon(GAMMA))['%11']
        self.assertNotEqual(entry.get('thread'), GAMMA)
        self.assertNotEqual(entry.get('codex_binding'), 'guess')

    def test_the_launch_folder_matches_the_panes_own_new_conversation(self):
        # `codex -C DIR` records its conversation under DIR; the pane path and a cut-off footer show the shell folder
        self.foreign('/srv/u/elsewhere', 810_000, source='cli')
        alone = {11: (2, 'codex')}  # no daemon, no title
        for argument in ([b'-C', b'/srv/u/elsewhere'], [b'--cd', b'../elsewhere'], [b'--cd=/srv/u/elsewhere'],
                         [b'-C/srv/u/elsewhere']):
            with self.subTest(argument=argument):
                self.argv[11] = [b'codex', *argument]
                entry = self.bind(('%11', 11, 800_000), processes=alone)['%11']
                self.assertEqual((entry['thread'], entry['codex_binding'], entry['thread_cwd']),
                                 (GAMMA, 'guess', '/srv/u/elsewhere'))
        for argument in ([b'-C', b'/srv/u/third'], [b'-c', b'model="x"'], [b'--', b'-C/srv/u/elsewhere'],
                         [b'--', b'-C', b'/srv/u/elsewhere'], [b'-c', b'-C/srv/u/elsewhere']):  # a prompt, a config value
            with self.subTest(argument=argument):
                self.argv[11] = [b'codex', *argument]
                self.assertTrue(self.bind(('%11', 11, 800_000), processes=alone)['%11']['pending_conversation'])

    def test_the_footer_folder_matches_the_panes_own_new_conversation(self):
        self.foreign('/srv/u/elsewhere', 810_000)
        with patch.object(agents, 'footer_cwd', lambda run, pane: '/srv/u/elsewhere'):
            entry = self.bind(('%11', 11, 800_000), processes=self.daemon(GAMMA))['%11']
        self.assertEqual((entry['thread'], entry['codex_binding']), (GAMMA, 'guess'))

    def test_a_narrow_pane_matches_its_own_new_conversation_by_the_pane_folder(self):
        # the footer is cut off: the pane path is the folder Codex records its conversation under
        self.foreign('/srv/u/Documents', 810_000)
        with patch.object(agents, 'footer_cwd', lambda run, pane: None):
            entry = self.bind(('%11', 11, 800_000), processes=self.daemon(GAMMA))['%11']
            self.assertEqual((entry['thread'], entry['codex_binding'], entry['thread_cwd']),
                             (GAMMA, 'guess', '/srv/u/Documents'))
            # a folder that neither the pane path, the footer nor the launch folder shows proves nothing
            self.foreign('/srv/u/moved', 810_000)
            self.assertTrue(self.bind(('%11', 11, 800_000), processes=self.daemon(GAMMA))['%11']['pending_conversation'])

    def test_an_embedded_pane_never_takes_another_clients_conversation_of_its_own_folder(self):
        # Tether's tabs run Codex embedded (`-c`): it holds its own thread writer locks from its start, and its own
        # conversation by its rollout. Another client's thread in the same folder, begun just before or after it, is not it.
        lock = [('9', '/h/.codex/thread-writer-locks/01a26ad8-b716-75b3-9050-3e91f652818c.lock')]
        for created, daemon in ((797_000, True), (810_000, True), (810_000, False)):
            with self.subTest(created=created, daemon=daemon):
                self.foreign('/srv/u/Documents', created)
                self.titles = {'%11': 'Documents'}
                processes = self.daemon(GAMMA) if daemon else {11: (2, 'codex')}
                held = procinfo.fd_targets
                with patch.object(procinfo, 'fd_targets', lambda pid: lock if pid == 11 else held(pid)):
                    entry = self.bind(('%11', 11, 800_000), processes=processes)['%11']
                self.assertTrue(entry['pending_conversation'])
                self.assertNotIn('codex_candidates', entry)
                self.assertNotIn('codex_unresolved', entry)
        # a daemon client holds no locks: folder and time are all it has, and a client in the same folder looks the same
        entry = self.bind(('%11', 11, 800_000), processes=self.daemon(GAMMA))['%11']
        self.assertEqual((entry['thread'], entry['codex_binding']), (GAMMA, 'guess'))
        # its own conversation, once it holds the rollout, still binds
        with patch.object(procinfo, 'fd_targets', lambda pid: lock + [('7', '/r/rollout-' + GAMMA + '.jsonl')] if pid == 11 else []):
            entry = self.bind(('%11', 11, 800_000), processes={11: (2, 'codex')})['%11']
        self.assertEqual((entry['thread'], entry['codex_binding']), (GAMMA, 'open'))

    def test_pane_titles_reads_every_pane_once(self):
        self.titles = {'%1': 'a | b', '%2': 'c'}
        self.assertEqual(agents.pane_titles(self.run_tmux), {'%1': 'a | b', '%2': 'c'})

    def daemon(self, *threads):
        """A Codex app-server (pid 500) that holds these threads loaded."""
        for thread in (DAEMON, GAMMA, LONE):
            self.db.execute("UPDATE threads SET rollout_path='/r/rollout-' || id || '.jsonl' WHERE id=?", (thread,))
        self.argv[500] = [b'codex', b'app-server', b'--listen', b'unix://', b'--managed-daemon']
        loaded = [(str(index), f'/r/rollout-{thread}.jsonl') for index, thread in enumerate(threads)]
        patcher = patch.object(procinfo, 'fd_targets', lambda pid: loaded if pid == 500 else [])
        patcher.start()
        self.addCleanup(patcher.stop)
        return {500: (1, 'codex'), 11: (2, 'codex'), 12: (3, 'codex')}

    def unreadable_daemon(self, processes, error):
        self.argv[600] = self.argv[500]
        fd_targets = procinfo.fd_targets

        def unreadable(pid):
            if pid == 600:
                raise error
            return fd_targets(pid)

        self.enterContext(patch.object(procinfo, 'fd_targets', unreadable))
        return {**processes, 600: (1, 'codex')}

    def test_read_title_follows_the_codex_format(self):
        cwd = '/srv/u/Documents'
        self.assertEqual(agents.read_title('\u2819 Reply with beta | Documents', cwd),
                         {('name', 'Reply with beta'), ('name', '\u2819 Reply with beta')})  # busy, or a name with a frame
        self.assertEqual(agents.read_title('\u2819 Documents', cwd), {('name', None)})
        self.assertEqual(agents.read_title('Fix | notes | Documents', cwd), {('name', 'Fix | notes')})
        self.assertEqual(agents.read_title('Documents | Documents', cwd), {('name', 'Documents')})
        self.assertEqual(agents.read_title('Plan | u', '/srv/u/Documents'), {('name', 'Plan')})  # the git root is a parent
        self.assertEqual(agents.read_title('[ ! ] Action Required | Plan | Documents', cwd),
                         {('name', 'Plan'), ('name', '[ ! ] Action Required | Plan')})
        self.assertEqual(agents.read_title('\u25cf \u2819 Plan | Documents', cwd), {('name', 'Plan'), ('name', '\u25cf \u2819 Plan')})
        self.assertIsNone(agents.read_title('vim notes.txt', cwd))
        self.items = ['project-name', 'activity', 'thread-title']  # a layout Tether cannot read
        self.assertIsNone(agents.read_title('Documents \u2819 Plan', cwd))
        self.items = ['thread-name', 'project']
        self.assertEqual(agents.read_title('Plan | Documents', cwd), {('name', 'Plan')})

    def test_two_threads_with_one_name_wait_and_fail_the_send_check(self):
        self.db.execute("UPDATE threads SET name='Fix tests' WHERE id IN (?,?)", (DAEMON, GAMMA))
        self.titles = {'%11': 'Fix tests | Documents'}
        entry = self.bind(('%11', 11, 50_000))['%11']
        self.assertTrue(entry['pending_conversation'])
        self.assertEqual(entry['codex_candidates'], [GAMMA, DAEMON])
        bound = {'id': '%11', 'owner_pid': 11, 'process_start': '50000', 'cwd': '/srv/u/Documents', 'thread': DAEMON}
        with self.assertRaises(RuntimeError):
            self.send_check(bound, {'%11': (11, 50_000)})

    def test_the_daemon_settles_a_shared_name(self):
        self.db.execute("UPDATE threads SET name='Fix tests' WHERE id IN (?,?)", (DAEMON, GAMMA))
        self.titles = {'%11': 'Fix tests | Documents'}
        entry = self.bind(('%11', 11, 50_000), processes=self.daemon(DAEMON))['%11']
        self.assertEqual((entry['thread'], entry['codex_binding']), (DAEMON, 'title'))

    def test_a_shared_name_in_another_folder_is_not_a_tie(self):
        self.db.execute("UPDATE threads SET name='Reply with beta', cwd='/srv/u/notes' WHERE id=?", (GAMMA,))
        self.titles = {'%11': 'Reply with beta | Documents'}
        entry = self.bind(('%11', 11, 50_000), processes=self.daemon(DAEMON, GAMMA))['%11']
        self.assertEqual((entry['thread'], entry['codex_binding']), (DAEMON, 'title'))

    def test_codex_whitespace_and_hidden_characters_still_match(self):
        self.db.execute("UPDATE threads SET name=? WHERE id=?", ('  Fix\u200b   the\ttests ', DAEMON))
        self.titles = {'%11': 'Fix the tests | Documents'}
        self.assertEqual(self.bind(('%11', 11, 50_000))['%11']['thread'], DAEMON)

    def test_a_long_name_matches_its_cut_form(self):
        name = 'Find why the nightly build drops every second artifact upload'
        self.db.execute("UPDATE threads SET name=? WHERE id=?", (name, DAEMON))
        self.titles = {'%11': name[:45] + '... | Documents'}
        self.assertEqual(self.bind(('%11', 11, 50_000))['%11']['thread'], DAEMON)

    def test_a_named_title_without_a_thread_never_falls_back_to_a_guess(self):
        self.titles = {'%11': 'Reply  with  delta | Documents'}
        entry = self.bind(('%11', 11, 50_000))['%11']
        self.assertTrue(entry['pending_conversation'])
        self.assertNotIn('codex_candidates', entry)

    def test_names_with_separators_and_folder_names(self):
        self.db.execute("UPDATE threads SET name='Fix | notes' WHERE id=?", (DAEMON,))
        self.db.execute("UPDATE threads SET name='notes' WHERE id=?", (GAMMA,))
        self.db.execute("UPDATE threads SET name='Documents' WHERE id=?", (LONE,))
        self.titles = {'%11': 'Fix | notes | Documents', '%12': 'Documents | Documents'}
        entries = self.bind(('%11', 11, 50_000), ('%12', 12, 60_000))
        self.assertEqual((entries['%11']['thread'], entries['%12']['thread']), (DAEMON, LONE))

    def test_clear_after_resume_of_an_unnamed_thread_drops_the_old_thread(self):
        self.titles = {'%11': 'Documents'}
        self.argv[11] = [b'codex', b'resume', LONE.encode()]
        self.assertEqual(self.bind(('%11', 11, 500_000), processes=self.daemon(LONE))['%11']['thread'], LONE)
        self.daemon()  # after /clear the daemon unloads the old thread
        entry = self.bind(('%11', 11, 500_000), processes={500: (1, 'codex'), 11: (2, 'codex')})['%11']
        self.assertTrue(entry['pending_conversation'])

    def test_an_open_rollout_outranks_an_older_panes_title(self):
        self.db.execute("UPDATE threads SET rollout_path='/r/rollout-gamma.jsonl' WHERE id=?", (GAMMA,))
        self.titles = {'%11': 'Reply with gamma | Documents'}
        with patch.object(procinfo, 'fd_targets', lambda pid: [('7', '/r/rollout-gamma.jsonl')] if pid == 12 else []):
            entries = self.bind(('%11', 11, 50_000), ('%12', 12, 60_000))
        self.assertEqual((entries['%12']['thread'], entries['%12']['codex_binding']), (GAMMA, 'open'))
        self.assertTrue(entries['%11']['pending_conversation'])

    def test_every_candidate_is_kept(self):
        extra = [(f'01a1eb00-0000-7000-8000-00000000000{n}', f'/r/x{n}.jsonl', '/srv/u/Documents', 0, 'cli', 100_000, 100_000 + n, None)
                 for n in range(6)]
        self.db.executemany('INSERT INTO threads VALUES (?,?,?,?,?,?,?,?)', extra)
        self.items = ['project-name']
        self.titles = {'%11': 'Documents', '%12': 'Documents'}
        entries = self.bind(('%11', 11, 50_000), ('%12', 12, 60_000))
        self.assertEqual(len(entries['%11']['codex_candidates']), 9)


class CodexTerminalNoiseTests(unittest.TestCase):
    def test_slash_reply_does_not_collect_user_prompt_or_spinner(self):
        before = 'Ready\n› /goal\n  GPT medium · Context 7% used'
        after = 'Ready\nGoal started\n› See I started goal in codex\n  but it is missing in Tether\n• Working (1s • esc to interrupt)\n› Ask Codex to do anything\n  GPT medium · Context 7% used'
        self.assertEqual(terminal_replies.unwrap(terminal_replies.added_lines(before, after)), 'Goal started')

    def test_command_starting_a_turn_does_not_duplicate_transcript_output(self):
        screen = '› /goal Finish cleanup\n• I will check the code.\n• Working (1s • esc to interrupt)'
        with patch.object(terminal_replies, 'add') as add:
            self.assertIsNone(terminal_replies.record({}, '', lambda _: screen, sleep=lambda _: None))
        add.assert_not_called()

    def test_old_polluted_notices_are_hidden_without_changing_saved_data(self):
        notices = [{'id': 'terminal:bad', 'role': 'assistant', 'time': '2026-11-06T00:00:00Z', 'text': 'partial input Working (1s • esc to interrupt)'},
                   {'id': 'terminal:ok', 'role': 'assistant', 'time': '2026-11-06T00:00:00Z', 'text': 'Goal started'}]
        with patch.object(terminal_replies, 'saved', return_value=notices):
            self.assertEqual([m['id'] for m in terminal_replies.merge({'agent': 'codex'}, [])], ['terminal:ok'])
        self.assertEqual(len(notices), 2)


class CodexSlashReplyTests(unittest.TestCase):
    fixtures = Path(__file__).with_name('fixtures') / 'codex_0.172.0_replies'
    pwd = 'Current working directory: /srv/project'
    prompt = '› Ask Codex to do anything'

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(terminal_replies, 'CACHE', root / 'replies'))
        self.rollout = root / 'rollout.jsonl'
        self.entry = {'agent': 'codex', 'owner_pid': 42, 'process_start': '7', 'transcript': self.rollout}
        self.before = self.screen('before_pwd')
        self.after = self.screen('after_pwd')

    def screen(self, name):
        return prompt_actions.plain((self.fixtures / f'history_quotes_hint_{name}.ansi').read_text())

    def append(self, record, end='\n'):
        with self.rollout.open('a') as stream:
            stream.write(json.dumps(record) + end)

    def event(self, kind, end='\n'):
        self.append({'type': 'event_msg', 'payload': {'type': kind}}, end)

    def finished_mark(self):
        self.event('task_complete')
        return terminal_input.codex_rollout_mark(self.rollout)

    def record(self, before, after, mark=None, command='/pwd', folder=None):
        return terminal_replies.record(self.entry, before, lambda _: after, sleep=lambda _: None, mark=mark,
                                       command=command, folder=folder and (lambda: folder))

    def assert_pwd_saved(self, mark):
        notice = self.record(self.before, self.after, mark)
        self.assertIsNotNone(notice)
        self.assertEqual(notice['text'], self.pwd)
        self.assertEqual(terminal_replies.saved(self.entry), [notice])

    def assert_refused(self, before, after, mark=None):
        with patch.object(terminal_replies, 'add') as add:
            self.assertIsNone(self.record(before, after, mark))
        add.assert_not_called()

    def test_pwd_after_history_quotes_hints_with_rollout(self):
        self.assert_pwd_saved(self.finished_mark())

    def test_pwd_after_history_quotes_hints_without_rollout(self):
        self.entry.pop('transcript')
        mark = terminal_input.codex_rollout_mark(None)
        self.assertIsNone(mark)
        self.assert_pwd_saved(mark)

    def test_pwd_with_missing_pending_transcript(self):
        self.entry['transcript'] = pending = self.rollout.with_name('pending')
        mark = terminal_input.codex_rollout_mark(pending)
        self.assertIsNone(mark)
        self.assert_pwd_saved(mark)

    def test_two_history_cells_in_one_block_are_refused(self):
        # Review of 372538c3: /status typed by another route (legacy /mobile/api/type, Termius) while /pwd settled.
        # One slash command adds one history cell; a second cell starts at column 0 again.
        mark = self.finished_mark()
        card = self.real_block('status') + '\n'
        for extra in (card, '• Working directory changed to: /srv/project/sub\n', '■ Usage: /pwd\n'):
            with self.subTest(extra=extra.splitlines()[0]):
                after = self.after.replace(self.prompt, f'{extra}\n{self.prompt}')
                self.assert_refused(self.before, after, mark)
                before_reply = self.after.replace(f'• {self.pwd}', f'{extra}\n• {self.pwd}')
                self.assert_refused(self.before, before_reply, mark)

    def test_real_narrow_pwd_wraps_without_indent_and_is_saved(self):
        # Real Codex 0.172.0 at 64 columns: the /pwd message wraps to a second row at column 0 with no blank row.
        before, after = (self.real(f'narrow_pwd_{name}') for name in ('before', 'after'))
        self.assertIn('\nwwwwwwwwww/probe', after)
        mark = self.finished_mark()
        path = '/srv/pppppppppppppppppppppppppp/wwwwwwwwww/probe'
        # Review of 88c56b25: the saved path had a space at the wrap point. Codex breaks after '/' without one.
        notice = self.record(before, after, mark, folder=path)
        self.assertEqual(notice['text'], f'Current working directory: {path}')

    def session_pwd(self, rows, thread_cwd=None, turn_cwd=None):
        """Record a /pwd reply drawn on these rows, with the folder lookup the server uses (codex_session_folder)."""
        import server
        entry = dict(self.entry)
        if thread_cwd:
            entry['thread_cwd'] = thread_cwd
        if turn_cwd:
            rollout = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'rollout.jsonl'
            rollout.write_text(json.dumps({'type': 'turn_context', 'payload': {'turn_id': 'a', 'cwd': turn_cwd}}, separators=(',', ':')) + '\n')
            entry['transcript'] = str(rollout)
        block = self.with_block('• Current working directory: ' + '\n'.join(rows))
        notice = terminal_replies.record(entry, self.before, lambda _: block, sleep=lambda _: None, command='/pwd',
                                         folder=lambda: server.codex_session_folder(entry))
        return notice and notice['text'].removeprefix('Current working directory: ')

    def test_a_wrapped_pwd_spells_the_current_thread_folder_not_an_older_turn(self):
        # Review of 2b55f010: an older turn's folder won over the entry's current thread_cwd and was saved.
        rows = ['/srv/my pro', 'ject']  # wrapped mid-word; the space is on screen
        self.assertEqual(self.session_pwd(rows, thread_cwd='/srv/my project', turn_cwd='/srv/myproject'), '/srv/my project')
        self.assertIsNone(self.session_pwd(rows, thread_cwd='/srv/myproject', turn_cwd='/srv/myproject'))
        self.assertIsNone(self.session_pwd(rows, thread_cwd='/srv/myproject', turn_cwd='/srv/my project'))
        # Only without a thread_cwd does the latest turn stand in.
        self.assertEqual(self.session_pwd(rows, turn_cwd='/srv/my project'), '/srv/my project')
        self.assertIsNone(self.session_pwd(rows, turn_cwd='/srv/myproject'))
        self.assertIsNone(self.session_pwd(rows))  # no known folder

    def test_a_wrapped_pwd_is_walked_row_by_row_against_the_known_folder(self):
        # A second path of each kind: wrapped right after a space (Codex drops it) and wrapped mid-word.
        after_space = ['/opt/team', 'notes/q4']
        self.assertEqual(self.session_pwd(after_space, thread_cwd='/opt/team notes/q4'), '/opt/team notes/q4')
        self.assertIsNone(self.session_pwd(after_space, thread_cwd='/opt/team notes/q5'))
        self.assertIsNone(self.session_pwd(after_space, thread_cwd='/opt/team  notes/q4'))  # a break is one space at most
        mid_word = ['/opt/longfol', 'dername/q4']
        self.assertEqual(self.session_pwd(mid_word, thread_cwd='/opt/longfoldername/q4'), '/opt/longfoldername/q4')
        for folder in ('/opt/longfoldername', '/opt/longfoldername/q4/x', '/opt/longfolXername/q4', '/opt/longfol'):
            with self.subTest(folder=folder):
                self.assertIsNone(self.session_pwd(mid_word, thread_cwd=folder))
        # Many rows: every row is walked, with no limit on the number of breaks.
        deep = '/srv/' + '/'.join(f'level{n:02}' for n in range(30))
        rows = [deep[at:at + 20] for at in range(0, len(deep), 20)]
        self.assertGreater(len(rows), 9)
        self.assertEqual(self.session_pwd(rows, thread_cwd=deep), deep)

    def test_one_cell_with_wrapped_or_card_rows_is_saved(self):
        mark = self.finished_mark()
        wrapped = self.after.replace(f'• {self.pwd}', '• Current working directory: /srv/project/a/very/long\n/folder/name')
        notice = self.record(self.before, wrapped, mark, folder='/srv/project/a/very/long/folder/name')
        self.assertEqual(notice['text'], 'Current working directory: /srv/project/a/very/long/folder/name')
        self.assertIsNotNone(self.record(self.before, self.with_block(self.real_block('status')), mark, command='/status'))

    def real_block(self, command):
        """The reply rows of a real Codex 0.172.0 capture, from the echo to the input box."""
        rows = self.real(f'real_{command}_after').splitlines()
        start = rows.index(f'/{command}')
        end = next(index for index in range(start, len(rows)) if rows[index].startswith('› '))
        return '\n'.join(rows[start:end]).rstrip()

    def real_pair(self, command, block=None):
        before, after = self.real(f'real_{command}_before'), self.real(f'real_{command}_after')
        return before, after if block is None else after.replace(self.real_block(command), block)

    def test_status_counts_only_with_its_real_card(self):
        # Review of 67901f02: the /status echo alone, or the echo over another command's card, was saved.
        mark = self.finished_mark()
        ps_body = self.real_block('ps').split('\n\n', 1)[1]  # Background terminals and its items
        self.assertTrue(ps_body.startswith('Background terminals'))
        cases = {'echo alone': '/status', 'echo + Background terminals card': f'/status\n\n{ps_body}',
                 'echo + indented Background terminals card': '/status\n\n' + '\n'.join(
                     f'  {row}' if row else row for row in ps_body.splitlines())}
        for name, block in cases.items():
            with self.subTest(name):
                with patch.object(terminal_replies, 'add') as add:
                    self.assertIsNone(self.record(*self.real_pair('status', block), mark, command='/status'))
                add.assert_not_called()
        notice = self.record(*self.real_pair('status'), mark, command='/status')
        self.assertIsNotNone(notice)
        for row in ('/status', 'OpenAI Codex (v0.172.0)', 'Model:', 'Directory:', 'Permissions:', 'Agents.md:'):
            self.assertIn(row, notice['text'])

    def test_a_message_reply_with_a_card_after_a_blank_row_is_refused(self):
        # A message cell has no blank row inside it: an indented card after one is another reply.
        mark = self.finished_mark()
        ps_body = self.real_block('ps').split('\n\n', 1)[1]
        indented = '\n'.join(f'  {row}' if row else row for row in ps_body.splitlines())
        for command, first in (('/pwd', f'• {self.pwd}'), ('/pwd x', '■ Usage: /pwd'),
                               ('/debug-m-drop', '■ Memory maintenance: Not available in TUI yet.')):
            with self.subTest(command):
                self.assertIsNotNone(self.record(self.before, self.with_block(first), mark, command=command))
                self.assertIsNone(self.record(self.before, self.with_block(f'{first}\n\n{indented}'), mark,
                                              command=command))

    def test_the_command_is_matched_without_its_surrounding_whitespace(self):
        # send_text decides on message.strip() and hands the recorder the message as typed.
        mark = self.finished_mark()
        for command in (' /status', '/status ', '/status\n'):
            with self.subTest(repr(command)):
                self.assertIsNotNone(self.record(*self.real_pair('status'), mark, command=command))

    def test_a_real_reply_followed_by_rows_outside_its_shape_is_refused(self):
        # Review of 88c56b25: the shapes read the start of each body and took any indented tail.
        mark = self.finished_mark()
        status, ps = self.real_block('status'), self.real_block('ps')
        card = status.split('\n\n', 1)[1]
        cases = {
            ('/ps', 'status card after a blank row'): f'{ps}\n\n{card}',
            ('/ps', 'status card right under the item'): f'{ps}\n{card}',
            ('/ps', 'unknown indented row'): f'{ps}\n  Something else',
            ('/ps', 'item after the last row'): f'{ps}\n  • ... and 2 more running\n  • echo',
            ('/status', 'unknown indented row'): f'{status}\n  Something else',
            ('/status', 'unknown row after a blank row'): f'{status}\n\n  Something else',
            ('/status', 'field off the value column'): f'{status}\n  Extra:  value',
            ('/status', '/ps body after the card'): f'{status}\n\n' + ps.split('\n\n', 1)[1].replace('Background', '  Background'),
        }
        for (command, name), block in cases.items():
            with self.subTest(command=command, case=name), patch.object(terminal_replies, 'add') as add:
                self.assertIsNone(self.record(self.before, self.with_block(block), mark, command=command))
                add.assert_not_called()
        for command, block in (('/status', status), ('/ps', ps)):
            self.assertIsNotNone(self.record(self.before, self.with_block(block), mark, command=command))

    def test_rows_outside_the_card_and_list_grammar_are_refused(self):
        # Review of 2e260248: an invented field on the card's value column, and a process after the empty-state row.
        mark = self.finished_mark()
        status, ps = self.real_block('status'), self.real_block('ps')
        column = next(row for row in status.splitlines() if row.startswith('  Model:')).index('GPT')
        invented = '  Invented:'.ljust(column) + 'value'
        cases = {
            ('/status', 'invented label on the value column'): f'{status}\n{invented}',
            ('/status', 'known label out of the card order'): f'{status}\n' + '  Model:'.ljust(column) + 'again',
            ('/status', 'required label missing'): status.replace('\n  Permissions:', '\n  Permission:'),
            ('/ps', 'running process after the empty state'): f'{ps}\n  • npm run dev',
        }
        for (command, name), block in cases.items():
            with self.subTest(command=command, case=name), patch.object(terminal_replies, 'add') as add:
                self.assertIsNone(self.record(self.before, self.with_block(block), mark, command=command))
                add.assert_not_called()

    def test_card_rows_the_source_can_draw_are_saved(self):
        # status/card.rs: a limit header with no value, more limit rows, a stale Warning and thread usage rows.
        mark = self.finished_mark()
        status = self.real_block('status')
        column = next(row for row in status.splitlines() if row.startswith('  Model:')).index('GPT')
        field = lambda label, value: f'  {label}:'.ljust(column) + value
        extra = '\n'.join(['  GPT-6.2-Sol limit:', field('5h limit', '[░░░░] 90% left'), field('Warning', 'limits may be stale'),
                           '', field('Thread usage', '$1.20'), field('  Models', 'GPT-6.2-Sol 100%')])
        block = f'{status}\n{extra}'
        notice = self.record(self.before, self.with_block(block), mark, command='/status')
        self.assertEqual(notice['text'], self.drawn(block))

    def test_ps_items_with_output_rows_are_saved_as_drawn(self):
        # history_cell/exec.rs: "  • command", "    ↳ " first output row, "      " later ones, "... and N more running".
        mark = self.finished_mark()
        block = ('/ps\n\nBackground terminals\n\n  • npm run dev\n    ↳ ready on :5173\n      compiled\n  • tail -f log'
                 '\n  • ... and 2 more running')
        notice = self.record(self.before, self.with_block(block), mark, command='/ps')
        self.assertEqual(notice['text'], self.drawn(block))

    def test_ps_counts_only_with_its_real_card(self):
        # A second echo command of the same kind: the rule is the command's own shape, not a /status special case.
        mark = self.finished_mark()
        status_card = self.real_block('status').split('\n', 1)[1]
        for name, block in {'echo alone': '/ps', 'echo + status card': f'/ps\n{status_card}',
                            'header without items': '/ps\n\nBackground terminals'}.items():
            with self.subTest(name):
                self.assertIsNone(self.record(*self.real_pair('ps', block), mark, command='/ps'))
        notice = self.record(*self.real_pair('ps'), mark, command='/ps')
        self.assertEqual(notice['text'], '/ps\n\nBackground terminals\n\n• No background terminals running.')
        self.assertIsNone(self.record(*self.real_pair('ps'), mark, command='/status'))
        self.assertIsNone(self.record(*self.real_pair('status'), mark, command='/ps'))

    def test_a_wrapped_path_row_that_starts_with_a_slash_stays_in_its_reply(self):
        # Review of 67901f02: at 64 columns the path can wrap just before "/probe"; that row is no command echo.
        before, after = (self.real(f'narrow_pwd_{name}').replace('pp/\nwwwwwwwwww/probe', 'pp/wwwwwwwwww\n/probe')
                         for name in ('before', 'after'))
        self.assertIn('\n/probe\n', after)
        path = '/srv/pppppppppppppppppppppppppp/wwwwwwwwww/probe'
        notice = self.record(before, after, self.finished_mark(), folder=path)
        self.assertEqual(notice['text'], f'Current working directory: {path}')

    def with_block(self, rows):
        return self.after.replace(f'• {self.pwd}', rows)

    def test_one_new_reply_must_answer_the_command_sent(self):
        # Review of 54d2195a: /pwd was sent, but the one new cell was a /status card typed by another route.
        mark = self.finished_mark()
        status = self.with_block(self.real_block('status'))
        self.assert_refused(self.before, status, mark)  # self.record sends /pwd
        self.assertIsNotNone(self.record(self.before, status, mark, command='/status'))
        self.assertIsNone(self.record(self.before, self.after, mark, command='/status'))
        self.assertIsNone(self.record(self.before, self.after, mark, command='/pwd x'))
        self.assertIsNone(self.record(self.before, self.after, mark, command=None))  # no command: no attribution

    def test_each_command_is_matched_by_its_real_reply_shape(self):
        # Replies from live Codex 0.172.0 captures.
        mark = self.finished_mark()
        debug_config = ('/debug-config\n\nConfig layer stack (lowest precedence first):\n  1. packaged defaults (/usr/lib/x\n'
                        'linux-musl/bin/codex) (enabled)\n\nRequirements:\n  <none>')
        self.assertIsNone(self.record(self.before, self.with_block(debug_config), mark, command='/debug-config'))
        cases = {
            '/ps': self.real_block('ps'),
            '/status': self.real_block('status'),
            '/pwd x': '■ Usage: /pwd',
            '/cwd x': '■ Usage: /pwd',
            '/debug-m-drop': '■ Memory maintenance: Not available in TUI yet.',
            '/debug-m-update': '■ Memory maintenance: Not available in TUI yet.',
            '/cwd': f'• {self.pwd}',
        }
        for command, rows in cases.items():
            with self.subTest(command=command):
                self.assertIsNotNone(self.record(self.before, self.with_block(rows), mark, command=command))
                other = '/pwd' if not command.startswith(('/pwd', '/cwd')) else '/status'
                self.assertIsNone(self.record(self.before, self.with_block(rows), mark, command=other))

    def test_a_second_cell_after_an_echo_reply_is_refused(self):
        mark = self.finished_mark()
        ps = '/ps\n\nBackground terminals\n\n  • No background terminals running.'
        for extra in (f'• {self.pwd}', '■ Usage: /pwd', '/status', '› Check this', '⚠ Heads up'):
            with self.subTest(extra=extra):
                self.assert_refused(self.before, self.with_block(f'{ps}\n\n{extra}'), mark)
                with patch.object(terminal_replies, 'add') as add:
                    self.assertIsNone(self.record(self.before, self.with_block(f'{ps}\n\n{extra}'), mark, command='/ps'))
                add.assert_not_called()

    def test_watched_replies_one_after_another_both_save(self):
        self.enterContext(patch.dict(terminal_replies.WATCHES, clear=True))
        after2 = self.after.replace(self.prompt, f'• {self.pwd}\n\n{self.prompt}')
        for before, after in ((self.before, self.after), (self.after, after2)):
            watch = terminal_replies.watch(self.entry)
            self.assertIsNotNone(terminal_replies.record(self.entry, before, lambda _, a=after: a,
                                                         sleep=lambda _: None, watch=watch, command='/pwd'))
        self.assertEqual([notice['text'] for notice in terminal_replies.saved(self.entry)], [self.pwd, self.pwd])
        self.assertEqual(terminal_replies.WATCHES, {})

    def test_any_send_while_a_reply_settles_drops_it(self):
        self.enterContext(patch.dict(terminal_replies.WATCHES, clear=True))
        watch = terminal_replies.watch(self.entry)
        terminal_replies.note_send({'id': 'other pane'})  # another pane does not count
        self.assertFalse(terminal_replies.WATCHES[self.entry.get('id')][watch])
        terminal_replies.note_send(self.entry)  # a prompt, or a command such as /title, sent to the same pane
        self.assertIsNone(terminal_replies.record(self.entry, self.before, lambda _: self.after,
                                                  sleep=lambda _: None, watch=watch))
        self.assertEqual(terminal_replies.saved(self.entry), [])
        self.assertEqual(terminal_replies.WATCHES, {})

    def test_a_failed_read_still_releases_its_watch(self):
        self.enterContext(patch.dict(terminal_replies.WATCHES, clear=True))
        watch = terminal_replies.watch(self.entry)

        def fail(_):
            raise OSError('pane gone')

        self.assertIsNone(terminal_replies.record(self.entry, self.before, fail, sleep=lambda _: None, watch=watch))
        self.assertEqual(terminal_replies.WATCHES, {})

    def test_pwd_twice_saves_both_replies(self):
        mark = self.finished_mark()
        after2 = self.after.replace(self.prompt, f'• {self.pwd}\n\n{self.prompt}')
        self.record(self.before, self.after, mark)
        self.record(self.after, after2, mark)
        self.assertEqual([notice['text'] for notice in terminal_replies.saved(self.entry)], [self.pwd, self.pwd])

    def footer(self):
        """The real Codex 0.172.0 rows below the input box: a blank row, then the footer."""
        return self.after.partition(self.prompt)[2]

    def test_footer_change_does_not_enter_reply(self):
        body, prompt, footer = self.after.partition(self.prompt)
        self.assertIn('Context 3% used', footer)
        after = body + prompt + footer.replace('Context 3% used', 'Context 4% used').replace('20% left', '19% left')
        notice = self.record(self.before, after, self.finished_mark())
        self.assertIsNotNone(notice)
        self.assertEqual(notice['text'], self.pwd)

    def test_rewrapped_history_is_refused(self):
        after = self.after.replace('Worked for 3s • 22:09', 'Worked for 3s\n  • 22:09')
        self.assert_refused(self.before, after, self.finished_mark())

    def test_missing_input_row_is_refused(self):
        mark = self.finished_mark()
        for before, after in (('Ready', 'Ready\n• Reply\n› Input'),
                              ('Ready\n› Input', 'Ready\n• Reply')):
            with self.subTest(before=before, after=after):
                self.assert_refused(before, after, mark)

    def test_submitted_prompt_in_reply_block_is_refused(self):
        after = self.after.replace(f'• {self.pwd}', f'› Check this code\n\n• {self.pwd}')
        self.assert_refused(self.before, after, self.finished_mark())

    def test_real_picker_captures_are_refused(self):
        # Real Codex 0.172.0 screens: the picker's selected row ("› 2. Approve for me", "› 1. GPT-6.2-Sol (current)")
        # starts with the prompt marker, and the picker hint sits below it. The input box does not verify.
        cases = (('/permissions', self.after, self.screen('picker')),
                 ('/model', self.real('pwd_then_model_before'), self.real('pwd_then_model_after')))
        for command, before, after in cases:
            with self.subTest(command=command):
                self.assertIn('›', after)
                self.assertIsNotNone(terminal_input.codex_composer_row(before.splitlines()))
                self.assertIsNone(terminal_input.codex_composer_row(after.splitlines()))
                self.assertIsNone(terminal_replies.reply_block(before, after))
                for mark in (None, self.finished_mark()):
                    self.assert_refused(before, after, mark)
        self.assertEqual(terminal_replies.saved(self.entry), [])

    def real(self, name):
        return prompt_actions.plain((self.fixtures / f'{name}.ansi').read_text())

    def test_scrolled_reply_preserves_paragraphs_and_drops_noise(self):
        before = f'Old first row  \n\nOld last row  \n{self.prompt}{self.footer()}'
        after = f'Old last row\n\n{self.real_block("status")}\n\n{self.prompt}{self.footer()}'
        notice = self.record(before, after, self.finished_mark(), command='/status')
        self.assertEqual(notice['text'], self.drawn(self.real_block('status')))

    def drawn(self, block):
        """A card or list saved as Codex drew it: the two-column card indent removed, nothing joined."""
        return '\n'.join(row[2:] if row.startswith('  ') else row for row in block.splitlines())

    def test_screen_with_no_history_overlap_is_refused(self):
        before = f'Old history\n{self.prompt}{self.footer()}'
        after = f'• Entirely new screen\n{self.prompt}{self.footer()}'
        self.assertEqual(terminal_replies.reply_block(before, before), [])
        self.assert_refused(before, after, self.finished_mark())

    def test_new_turn_without_spinner_is_refused(self):
        mark = self.finished_mark()
        self.event('task_started')
        self.assert_refused(self.before, self.after, mark)

    def test_quick_turn_without_spinner_is_refused(self):
        mark = self.finished_mark()
        self.event('task_started')
        self.event('task_complete')
        self.assert_refused(self.before, self.after, mark)

    def test_running_turn_at_mark_is_refused_even_if_it_finishes(self):
        self.event('task_started')
        mark = terminal_input.codex_rollout_mark(self.rollout)
        self.assertEqual(mark['last'], 'task_started')
        self.assert_refused(self.before, self.after, mark)
        self.event('task_complete')
        self.assert_refused(self.before, self.after, mark)

    def test_valid_shape_is_saved_without_mark(self):
        self.assert_pwd_saved(None)

    def test_new_spinner_is_refused_with_or_without_rollout(self):
        after = self.after.replace(self.prompt, f'• Working (1s • esc to interrupt)\n{self.prompt}')
        for mark in (None, self.finished_mark()):
            with self.subTest(mark=mark):
                self.assert_refused(self.before, after, mark)

    def test_new_reply_that_quotes_spinner_is_refused(self):
        after = self.after.replace(f'• {self.pwd}', '• Model: GPT\n• Use esc to interrupt a turn\n• Approval policy: default')
        self.assert_refused(self.before, after, self.finished_mark())

    def test_pwd_reply_with_picker_words_in_directory_is_refused(self):
        after = self.after.replace(self.pwd, 'Current working directory: /srv/press enter')
        self.assert_refused(self.before, after, self.finished_mark())

    def test_replaced_rollout_vetoes_reply(self):
        mark = self.finished_mark()
        self.rollout.rename(self.rollout.with_suffix('.old'))
        self.event('task_complete')
        self.assertIs(terminal_input.codex_turn_since(self.rollout, mark), True)
        self.assert_refused(self.before, self.after, mark)

    def test_shrunk_rollout_vetoes_reply(self):
        mark = self.finished_mark()
        self.rollout.write_text('')
        self.assertIs(terminal_input.codex_turn_since(self.rollout, mark), True)
        self.assert_refused(self.before, self.after, mark)

    def test_unterminated_event_tail_vetoes_reply(self):
        mark = self.finished_mark()
        with self.rollout.open('ab') as stream:
            stream.write(b'{"type":"event_msg","pay')
        self.assert_refused(self.before, self.after, mark)

    def test_append_read_error_vetoes_reply(self):
        mark = self.finished_mark()
        self.event('task_started')
        with patch.object(terminal_input, '_rollout_read', side_effect=OSError('read failed')):
            self.assertIs(terminal_input.codex_turn_since(self.rollout, mark), True)
            self.assert_refused(self.before, self.after, mark)

    def test_mark_read_errors_veto_reply(self):
        self.event('task_complete')
        for function in ('_rollout_read', '_codex_rollout_state'):
            with self.subTest(function=function), patch.object(terminal_input, function, side_effect=OSError('read failed')):
                mark = terminal_input.codex_rollout_mark(self.rollout)
                self.assertEqual(mark, {'file': None, 'last': None, 'error': True})
                self.assert_refused(self.before, self.after, mark)

    def test_response_item_quoting_lifecycle_event_does_not_veto(self):
        mark = self.finished_mark()
        self.append({'type': 'response_item', 'payload': {'text': 'task_started'}})
        self.append({'type': 'response_item', 'payload': {'text': 'task_started'}}, end='')
        self.assert_pwd_saved(mark)

    def test_rollout_is_scanned_once_after_the_mark(self):
        mark = self.finished_mark()
        self.append({'type': 'response_item'})
        with patch.object(terminal_input, '_codex_rollout_state') as state:
            self.assertIs(terminal_input.codex_turn_since(self.rollout, mark), False)
        state.assert_not_called()

    def test_event_that_completes_after_partial_line_at_mark_is_detected(self):
        self.event('task_complete')
        offset = self.rollout.stat().st_size
        start = json.dumps({'type': 'event_msg', 'payload': {'type': 'task_started'}})
        split = len(start) // 2
        with self.rollout.open('a') as stream:
            stream.write(start[:split])
        mark = terminal_input.codex_rollout_mark(self.rollout)
        with self.rollout.open('a') as stream:
            stream.write(start[split:] + '\n')
        self.assertIs(terminal_input.codex_turn_since(self.rollout, mark), True)
        info = self.rollout.stat()
        self.assertEqual(mark['file'], (info.st_dev, info.st_ino, offset))

    def test_nonregular_rollout_vetoes_reply(self):
        self.rollout.mkdir()
        mark = terminal_input.codex_rollout_mark(self.rollout)
        self.assertEqual(mark, {'file': None, 'last': None, 'error': True})
        self.assert_refused(self.before, self.after, mark)

    def test_mark_refuses_tail_without_newline_in_bounded_scan(self):
        self.event('task_complete')
        with self.rollout.open('ab') as stream:
            stream.write(b'x' * 262144)
        with patch.object(terminal_input, '_rollout_read', wraps=terminal_input._rollout_read) as read:
            self.assertEqual(terminal_input.codex_rollout_mark(self.rollout),
                             {'file': None, 'last': None, 'error': True})
        self.assertGreater(sum(item.args[1] for item in read.call_args_list), 0)
        self.assertLessEqual(sum(item.args[1] for item in read.call_args_list), 262144)

    def test_quick_turn_is_found_across_bounded_reads(self):
        mark = self.finished_mark()
        self.event('task_started')
        self.event('task_complete')
        with patch.object(terminal_input, '_rollout_read', wraps=terminal_input._rollout_read) as read:
            self.assertIs(terminal_input.codex_turn_since(self.rollout, mark, window=16), True)
        self.assertTrue(read.call_args_list)
        self.assertLessEqual(max(call.args[1] for call in read.call_args_list), 16)


class CodexSendTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(terminal_replies.WATCHES, clear=True))

    def test_two_captures_on_one_pane_before_either_settles_save_nothing(self):
        # Review: /pwd then /status reached the pane before the /pwd reply settled; both read one final screen.
        import server
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(terminal_replies, 'CACHE', directory / 'replies'))
        config = {'agent': 'codex', 'id': '%fixture', 'owner_pid': 1, 'process_start': '1'}
        fixtures = Path(__file__).with_name('fixtures') / 'codex_0.172.0_replies'
        before = prompt_actions.plain((fixtures / 'history_quotes_hint_before_pwd.ansi').read_text())
        after = prompt_actions.plain((fixtures / 'history_quotes_hint_after_pwd.ansi').read_text())
        both = after.replace('› Ask Codex to do anything', '• Status card\n\n› Ask Codex to do anything')
        screens = iter((before, after))
        with patch.object(server, 'submit_locked'), patch.object(server, 'capture', side_effect=lambda _: next(screens)), \
                patch.object(server.threading, 'Thread') as thread:
            server.send_text(config, '/pwd', state='Idle')
            server.send_text(config, '/status', state='Idle')
        for started in thread.call_args_list:
            kwargs = dict(started.kwargs['kwargs'], sleep=lambda _: None)
            self.assertIsNone(started.kwargs['target'](*started.kwargs['args'][:2], lambda _: both, **kwargs))
        self.assertEqual(terminal_replies.saved(config), [])
        self.assertEqual(terminal_replies.WATCHES, {})

    def overlap_run(self, finish_first_during):
        """Send /pwd, then /status; the /pwd recorder runs to its end during one step of the /status send."""
        import server
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(terminal_replies, 'CACHE', directory / 'replies'))
        config = {'agent': 'codex', 'id': '%fixture', 'owner_pid': 1, 'process_start': '1'}
        fixtures = Path(__file__).with_name('fixtures') / 'codex_0.172.0_replies'
        before = prompt_actions.plain((fixtures / 'history_quotes_hint_before_pwd.ansi').read_text())
        after = prompt_actions.plain((fixtures / 'history_quotes_hint_after_pwd.ansi').read_text())
        both = after.replace('› Ask Codex to do anything', '• Status card\n\n› Ask Codex to do anything')
        threads, results = [], {}

        def run(index, screen):
            started = threads[index]
            kwargs = dict(started.kwargs['kwargs'], sleep=lambda _: None)
            results[index] = started.kwargs['target'](*started.kwargs['args'][:2], lambda _: screen, **kwargs)

        def capture(_):
            if len(threads) == 1 and finish_first_during == 'capture':
                run(0, after)
            return before  # the /pwd reply has not printed when each send reads its starting screen

        def submit(message, config, **kwargs):
            terminal_replies.note_send(config, keep=kwargs.get('reply_watch'))  # what the real submit_locked does first
            if message == '/status' and finish_first_during == 'submit':
                run(0, after)

        def thread(**kwargs):
            threads.append(Mock(kwargs=kwargs))
            return Mock()

        with patch.object(server, 'submit_locked', side_effect=submit), patch.object(server, 'capture', side_effect=capture), \
                patch.object(server.threading, 'Thread', side_effect=thread):
            server.send_text(config, '/pwd', state='Idle')
            server.send_text(config, '/status', state='Idle')
        run(1, both)
        texts = [notice['text'] for notice in terminal_replies.saved(config)]
        self.assertFalse(any('Status card' in text for text in texts), texts)
        self.assertEqual(texts, [])
        self.assertEqual(terminal_replies.WATCHES, {})

    def test_a_send_that_fails_before_submit_releases_its_watch(self):
        import server
        config = {'agent': 'codex', 'id': '%fixture'}
        for step in ('capture', 'submit_locked'):
            with self.subTest(step=step), patch.object(server, 'capture', return_value=''), \
                    patch.object(server, 'submit_locked'), patch.object(server, step, side_effect=OSError('tmux gone')), \
                    patch.object(server.threading, 'Thread') as thread:
                with self.assertRaises(OSError):
                    server.send_text(config, '/pwd', state='Idle')
                thread.assert_not_called()
                self.assertEqual(terminal_replies.WATCHES, {})

    def test_a_recorder_that_cannot_start_releases_its_watch(self):
        # Review of 372538c3: Thread.start() raised after the submit and left the pane's watch registered.
        import server
        config = {'agent': 'codex', 'id': '%fixture'}
        with patch.object(server, 'capture', return_value=''), patch.object(server, 'submit_locked'), \
                patch.object(server.threading, 'Thread') as thread:
            thread.return_value.start.side_effect = RuntimeError("can't start new thread")
            with self.assertRaises(RuntimeError):
                server.send_text(config, '/pwd', state='Idle')
        self.assertEqual(terminal_replies.WATCHES, {})
        watch = terminal_replies.watch(config)
        self.assertFalse(terminal_replies.WATCHES['%fixture'][watch])  # the next /pwd is not treated as overlapping
        terminal_replies.unwatch(config, watch)

    def test_first_reply_ending_during_the_second_submit_drops_both(self):
        # Review of 85020558: the /pwd recorder ended during the /status submit, so /status registered as clear.
        self.overlap_run('submit')

    def test_first_reply_ending_during_the_second_capture_drops_both(self):
        self.overlap_run('capture')

    def test_every_submit_marks_replies_settling_on_its_pane(self):
        import server

        class Marked(Exception):
            pass

        with patch.object(terminal_replies, 'note_send', side_effect=Marked) as note:
            with self.assertRaises(Marked):
                server.submit_locked('hello', {'agent': 'codex', 'id': '%fixture'})
        note.assert_called_once_with({'agent': 'codex', 'id': '%fixture'}, keep=None)

    def test_a_failed_send_logs_its_reason_without_the_message(self):
        import server
        config = {'agent': 'claude', 'id': '%fixture'}
        error = terminal_input.DeliveryUncertain()
        error.__cause__ = subprocess.TimeoutExpired(['tmux', 'send-keys', '-l', 'private words'], 5)
        with patch.object(server, 'terminal_submit', side_effect=error), \
                patch.object(server.pane_transition, 'check'), patch.object(server, '_require_writable'), \
                patch.object(server.ask_bridge, 'screen_reply', return_value=nullcontext()), \
                patch('sys.stderr', new_callable=io.StringIO) as journal, \
                self.assertRaises(terminal_input.DeliveryUncertain):
            server.submit_locked('private words', config, exact=True)
        line = journal.getvalue()
        self.assertRegex(line, r'^Send to %fixture \(claude\) failed after \d+\.\ds, 13 characters, load \d+: DeliveryUncertain: ')
        self.assertIn('(cause: TimeoutExpired: send-keys)', line)
        self.assertNotIn('private', line)

    def test_upload_paths_are_messages_and_only_local_commands_capture_terminal_replies(self):
        import server
        local = ('/pwd', '/cwd', '/status', '/ps', '/debug-m-drop', '/debug-m-update',
                 '/pwd x', '/cwd\tx', '/pwd\nsecond line')
        other = ('/uploads/shot.png See this bug', '/fixtures/screenshots/shot.png See this',
                 '/init', '/compact', '/review', '/review x', '/goal Finish this task', '/plan x', '/new', '/clear',
                 '/model', '/permissions', '/foo', '/prompts:x', '/diff', '/rollout', '/debug-config', '/cd', '/cd /srv', '/cd ~/work', '/cdx', '/mcp', '/mcp verbose',
                 '/status x', '/ps\nsecond line', '/rollout x', '/debug-config x', '/debug-m-drop x', '/debug-m-update x',
                 '/pwd/srv', '/pwdx', '/PWD', 'echo /pwd')
        for message in local + other:
            expected = message in local
            with self.subTest(message=message), patch.object(server, 'submit') as submit, \
                    patch.object(server, 'submit_locked') as submit_locked, \
                    patch.object(server, 'capture', return_value='') as capture, \
                    patch.object(server, 'codex_rollout_mark') as mark, \
                    patch.object(server.threading, 'Thread') as thread, \
                    patch.object(server.shell_log, 'folder_note', return_value=''), patch.object(server, 'agent_folder'):
                config = {'agent': 'codex', 'id': '%fixture'}
                server.send_text(config, message, state='Idle')
                self.assertEqual(capture.called, expected)
                self.assertEqual(mark.called, expected)
                self.assertEqual(thread.called, expected)
                used, unused = (submit_locked, submit) if expected else (submit, submit_locked)
                if expected:
                    used.assert_called_once_with(message, config, user=False, reply_watch=ANY, resume_check=None)
                else:
                    used.assert_called_once_with(message, config, user=False)
                unused.assert_not_called()

    def test_status_captures_marks_and_submits_under_one_lock(self):
        import server
        config = {'agent': 'codex', 'id': '%fixture', 'transcript': '/r/status.jsonl'}
        trace = Mock()
        mark = {'file': (1, 2, 3), 'last': 'task_complete'}

        def under_lock(result=None):
            def check(*args, **kwargs):
                self.assertTrue(server.SEND_LOCK.locked())
                return result
            return check

        trace.capture.side_effect = under_lock('before')
        trace.mark.side_effect = under_lock(mark)
        trace.submit_locked.side_effect = under_lock()
        with patch.object(server, 'submit') as submit, patch.object(server, 'capture', trace.capture), \
                patch.object(server, 'codex_rollout_mark', trace.mark), \
                patch.object(server, 'submit_locked', trace.submit_locked), \
                patch.object(server.SEND_LOCK, '_acquire', wraps=server.SEND_LOCK._acquire) as acquire, \
                patch.object(server.threading, 'Thread') as thread:
            def start():
                self.assertFalse(server.SEND_LOCK.locked())

            thread.return_value.start.side_effect = start
            server.send_text(config, '/status', state='Idle')
        acquire.assert_called_once()
        submit.assert_not_called()
        self.assertEqual(trace.mock_calls, [
            call.capture(config),
            call.mark(config['transcript']),
            call.submit_locked('/status', config, user=False, reply_watch=ANY, resume_check=None),
        ])
        thread.assert_called_once_with(target=terminal_replies.record, args=(config, 'before', trace.capture),
                                       kwargs={'mark': mark, 'watch': ANY, 'command': '/status', 'folder': ANY}, daemon=True)
        thread.return_value.start.assert_called_once_with()

    def test_status_with_lock_held_does_not_reacquire(self):
        import server
        config = {'agent': 'codex', 'id': '%fixture', 'transcript': '/r/status.jsonl'}
        trace = Mock()
        with server.SEND_LOCK, patch.object(server.SEND_LOCK, '_acquire',
                                            side_effect=AssertionError('reentered SEND_LOCK')) as acquire, \
                patch.object(server, 'submit') as submit, patch.object(server, 'capture', trace.capture), \
                patch.object(server, 'codex_rollout_mark', trace.mark), \
                patch.object(server, 'submit_locked', trace.submit_locked), \
                patch.object(server.threading, 'Thread'):
            server.send_text(config, '/status', state='Idle', held=True, user=True)
            self.assertTrue(server.SEND_LOCK.locked())
        acquire.assert_not_called()
        submit.assert_not_called()
        self.assertEqual(trace.mock_calls, [
            call.capture(config),
            call.mark(config['transcript']),
            call.submit_locked('/status', config, user=True, reply_watch=ANY, resume_check=None),
        ])

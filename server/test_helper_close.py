import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import json
from itertools import product
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Lock
import threading
import unittest
from unittest.mock import Mock, call, patch

import helper_close
import helper_tabs
import undo
import undo_store
from test_audit import fifo_watchdog
from test_review_links import ApprovalTurnTimingFixture

OWNER_THREAD = '11111111-1111-4111-8111-111111111111'
OTHER_THREAD = '22222222-2222-4222-8222-222222222222'


def record(owner='%1', thread=OWNER_THREAD, **placement):
    return json.dumps({'owner_pane': owner, 'owner_thread': thread, 'helper_thread': None, 'sent_at': 1.0, 'before': None, **placement})


class Tmux:
    """tmux list-panes rows: pane -> (role, helper record JSON). Records every kill-pane."""
    def __init__(self, panes):
        self.panes = panes
        self.killed = []

    def __call__(self, args, **kwargs):
        if 'list-panes' in args:
            fields = args[-1].split('\t')
            out = ''.join('\t'.join(dict(zip(('#{pane_id}', '#{@tether_role}', '#{@tether_helper}', '#{@group_by}'),
                                                (pane, *values))).get(field, '') for field in fields) + '\n'
                          for pane, values in self.panes.items())
            return subprocess.CompletedProcess(args, 0, out, '')
        if 'display-message' in args:
            pane = args[args.index('-t') + 1]
            if pane not in self.panes:
                return subprocess.CompletedProcess(args, 0, '\n', '')
            return subprocess.CompletedProcess(args, 0, f'{pane}\t{self.panes[pane][1]}\n', '')
        if 'kill-pane' in args:
            self.killed.append(args[-1])
            self.panes.pop(args[-1], None)
        return subprocess.CompletedProcess(args, 0, '', '')


class MatchingPaneTests(unittest.TestCase):
    def test_matching_close_binds_the_kill_and_journals_only_on_the_checked_server(self):
        auto_resume = helper_close.auto_resume
        pane = '%2'
        entry = dict(id=pane, tmux_session='$1', agent='shell', pane_pid=22)
        for current in ('10:20', '11:21'):
            with (self.subTest(current=current),
                  patch.object(helper_close.groups, 'closing', return_value=nullcontext()),
                  patch.object(auto_resume, 'forget_pane') as forget,
                  patch.object(helper_close, 'release_reviews') as release):
                kills = []

                def run(args, **kwargs):
                    if args[-1] == helper_close.CLOSE_FORMAT:
                        output = '10:20\t%2\t$1\t22\n'
                    elif args[1] == 'if-shell':
                        self.assertEqual(args[2:], [
                            '-F', '#{==:#{pid}:#{start_time},10:20}',
                            f"'kill-pane' '-t' '%2' ; display-message -p {auto_resume._DONE}",
                            'display-message -p ' + auto_resume._OTHER])
                        if current == '10:20':
                            kills.append(pane)
                            output = auto_resume._DONE + '\n'
                        else:
                            output = auto_resume._OTHER + '\n'
                    elif args[1:] == ['kill-pane', '-t', pane]:
                        kills.append(pane)
                        output = ''
                    else:
                        self.fail(f'Unexpected tmux command {args}')
                    return subprocess.CompletedProcess(args, 0, output, '')

                def close():
                    helper_close.close_matching_pane(pane, run, expected=helper_close.close_identity(entry),
                                                    bucket='idle', server='10:20', fresh=lambda: [entry],
                                                    status=lambda _: {'state': 'Shell'})

                journal = undo.CloseJournal('Closed tab', '10:20')
                if current == '10:20':
                    journal.kill(pane, run, close, Mock(), Mock(), checkpoint=Mock())
                    self.assertEqual((journal.closed, kills), ([pane], [pane]))
                    forget.assert_called_once_with(pane, run=run)
                    release.assert_called_once_with(pane, idle=False)
                else:
                    with self.assertRaisesRegex(helper_tabs.Stale, helper_close.CLOSE_CHANGED):
                        journal.kill(pane, run, close, Mock(), Mock(), checkpoint=Mock())
                    self.assertEqual((journal.closed, kills), ([], []))
                    forget.assert_not_called()
                    release.assert_not_called()
                self.assertIsNone(journal.pending)

    def test_lost_server_after_the_kill_keeps_the_pending_undo_entry(self):
        auto_resume = helper_close.auto_resume
        pane = '%2'
        entry = dict(id=pane, tmux_session='$1', agent='shell', pane_pid=22)

        def run(args, **kwargs):
            if args[-1] == helper_close.CLOSE_FORMAT:
                return subprocess.CompletedProcess(args, 0, '10:20\t%2\t$1\t22\n', '')
            if args[1] == 'if-shell':
                return subprocess.CompletedProcess(args, 1, '', 'lost server\n')  # the kill may have run
            self.fail(f'Unexpected tmux command {args}')

        def close():
            helper_close.close_matching_pane(pane, run, expected=helper_close.close_identity(entry),
                                            bucket='idle', server='10:20', fresh=lambda: [entry],
                                            status=lambda _: {'state': 'Shell'})

        journal = undo.CloseJournal('Closed tab', '10:20')
        with (patch.object(helper_close.groups, 'closing', return_value=nullcontext()),
              patch.object(auto_resume, 'forget_pane'), patch.object(helper_close, 'release_reviews'),
              patch.object(undo, 'kill_outcome', return_value=None) as outcome):
            with self.assertRaises(RuntimeError) as caught:
                journal.kill(pane, run, close, Mock(), Mock(), checkpoint=Mock())
        self.assertNotIsInstance(caught.exception, helper_tabs.Stale)
        outcome.assert_called_once()
        self.assertEqual((journal.pending, journal.closed), (pane, []))


class QuietTests(unittest.TestCase):
    def test_only_the_verified_codex_rate_nudge_counts_as_quiet_besides_idle(self):
        # B1214: a helper on Codex's rate-limit model question is as quiet as an idle one; other prompts are not.
        frame = (Path(__file__).with_name('fixtures') / 'codex_0.172.0_rate_nudge/nudge_120.ansi').read_text()
        signin = (Path(__file__).with_name('fixtures') / 'codex_0.172.0_app_signin/calling-bullet.ansi').read_text()
        changed = frame.replace('2. Keep current model', '2. Keep current mode!')
        codex, claude = {'id': '%2', 'agent': 'codex'}, {'id': '%2', 'agent': 'claude'}
        for entry, state, screen, expected in (
                (codex, 'Idle', None, True), (codex, 'Shell', None, True), (codex, 'Working', frame, False),
                (codex, 'Approval', frame, False), (codex, 'Input needed', frame, True),
                (codex, 'Input needed', changed, False), (codex, 'Input needed', signin, False),
                (claude, 'Input needed', frame, False)):
            with self.subTest(agent=entry['agent'], state=state, screen=screen is frame):
                with patch.object(helper_close.terminal_input, 'capture', return_value=screen) as capture:
                    self.assertIs(helper_close.quiet(entry, lambda _: {'state': state}, Mock()), expected)
                if screen is None:
                    capture.assert_not_called()
        with patch.object(helper_close.terminal_input, 'capture', side_effect=subprocess.TimeoutExpired('tmux', 3)):
            self.assertFalse(helper_close.quiet(codex, lambda _: {'state': 'Input needed'}, Mock()))


class CloserTests(unittest.TestCase):
    def setUp(self):
        self.clock = [1000.0]
        self.links = {}
        self.rows = []
        self.states = {}
        self.viewed = set()
        self.read_review_store = helper_close.review_links._read
        self.real_link_states = helper_close.review_links.link_states
        patches = [patch.object(helper_close.review_links, 'link_states', side_effect=self.link_states),
                   patch.object(helper_close.review_links, '_read', side_effect=lambda: self.rows),
                   patch.object(helper_close.review_links, 'close'),
                   patch.object(helper_close.auto_resume, 'forget_pane')]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.record_soon = helper_close.audit.record_soon
        self.audit = self.enterContext(patch.object(helper_close.audit, 'record_soon'))
        self.scope = Mock()
        self.closer = helper_close.Closer(now=lambda: self.clock[0], scope=self.scope)

    def link_states(self):
        held = {(row.get('worker'), row.get('reviewer')) for row in self.rows if row.get('held')}
        return {worker: {reviewer: 'held' if (worker, reviewer) in held else 'linked' for reviewer in reviewers}
                for worker, reviewers in self.links.items()}

    def entries(self, tmux, threads=None):
        threads = threads or {}
        return [{'id': pane, 'thread': threads.get(pane, OWNER_THREAD if pane == '%1' else None)} for pane in tmux.panes]

    def sweep(self, tmux, after=0, threads=None):
        self.clock[0] += after
        return self.closer.observe(self.entries(tmux, threads), lambda entry: {'state': self.states.get(entry['id'], 'Idle')},
                                   tmux, watching=lambda pane: pane in self.viewed, log=lambda text: None)

    def test_idle_advisor_closes_at_three_hours(self):
        tmux = Tmux({'%1': ('', ''), '%2': ('advisor', record()), '%3': ('second-advisor', record())})
        self.assertEqual(self.sweep(tmux), [])
        self.assertEqual(self.sweep(tmux, after=31 * 60), [])
        self.assertEqual(self.sweep(tmux, after=helper_close.IDLE - 31 * 60 - 31), [])
        closed = self.sweep(tmux, after=31)
        self.assertEqual(closed, [(pane, 'the advisor has been idle for 3 hours') for pane in ('%2', '%3')])
        self.assertEqual(sorted(tmux.killed), ['%2', '%3'])
        self.assertEqual(self.audit.call_args_list, [
            call('tab.close', f'Closed helper tab {pane}: the advisor has been idle for 3 hours',
                 actor={'source': 'server'}, pane=pane, condition='idle', role=role, owner='%1')
            for pane, role in (('%2', 'advisor'), ('%3', 'second-advisor'))
        ])

    def test_helper_sweep_keeps_undo_when_the_kill_confirmation_times_out(self):
        class LostAcknowledgement(Tmux):
            def __call__(self, args, **kwargs):
                if args[-1] == '#{pid}:#{start_time}':
                    return subprocess.CompletedProcess(args, 0, '10:20\n', '')
                result = super().__call__(args, **kwargs)
                if args[1] == 'kill-pane':
                    raise subprocess.TimeoutExpired(args, 5)
                return result

        tmux = LostAcknowledgement({'%2': ('reviewer', record(owner='%9'))})
        self.links = {'%9': ['%2']}
        self.rows = [dict(worker='%9', reviewer='%2', held=True)]
        helper_close.review_links.close.side_effect = lambda pane, *, idle: self.rows.clear()
        tab = {'pane': '%2', 'name': 'Reviewer', 'server': '10:20', 'options': {}, 'session_options': {}}
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(undo_store, '_ENABLED', True), \
                patch.object(undo_store, '_path', return_value=Path(folder) / 'undo.json'), \
                patch.object(undo, 'capture_safe', return_value=tab):
            self.assertEqual(self.sweep(tmux), [])
            result = self.sweep(tmux, after=helper_close.GRACE)
            step, = undo_store.entries()
        self.assertEqual(result, [('%2', 'its owner tab is gone')])
        self.assertEqual(tmux.killed, ['%2'])
        self.assertEqual(step['actions'][0]['tab']['pane'], '%2')
        self.assertNotIn('pending', step['actions'][0])
        self.audit.assert_called_once_with('tab.close', 'Closed helper tab %2: its owner tab is gone',
                                           actor={'source': 'server'}, pane='%2', condition='owner-gone',
                                           role='reviewer', owner='%9', workers=['%9'], link='held')

    def test_busy_waiting_or_viewed_tab_stays_and_its_timer_restarts(self):
        tmux = Tmux({'%1': ('', ''), '%2': ('advisor', record()), '%3': ('advisor', record()), '%4': ('advisor', record())})
        self.sweep(tmux)
        self.states['%2'] = 'Working'
        self.states['%3'] = 'Input needed'
        self.viewed.add('%4')
        self.assertEqual(self.sweep(tmux, after=helper_close.IDLE + 1), [])
        self.states.clear()
        self.viewed.clear()
        self.assertEqual(self.sweep(tmux, after=helper_close.IDLE - 31), [])
        self.assertEqual(len(self.sweep(tmux, after=31)), 3)

    def test_owner_cleanup_leaves_separate_tasks_open(self):
        for moved in (False, True):
            with self.subTest(owner_moved=moved):
                self.closer = helper_close.Closer(now=lambda: self.clock[0])
                owner = '%1' if moved else '%9'
                helper = json.dumps(dict(json.loads(record(owner=owner)), kind='helper'))
                panes = {'%2': ('', record(owner=owner)), '%3': ('', helper, 'user'), '%4': ('', helper)}
                if moved:
                    panes['%1'] = ('', '')
                tmux = Tmux(panes)
                threads = {'%1': OTHER_THREAD}
                self.sweep(tmux, threads=threads)
                closed = self.sweep(tmux, after=helper_close.GRACE, threads=threads)
                self.assertEqual([pane for pane, _ in closed], ['%4'])
                self.assertEqual(tmux.killed, ['%4'])

    def test_helper_closes_one_minute_after_its_owner_is_gone(self):
        tmux = Tmux({'%2': ('', record(owner='%9', kind='helper')), '%3': ('advisor', record(owner='%9', kind='helper'))})
        self.assertEqual(self.sweep(tmux), [])
        closed = self.sweep(tmux, after=helper_close.GRACE)
        self.assertEqual(sorted(pane for pane, _ in closed), ['%2', '%3'])
        self.assertEqual(closed[0][1], 'its owner tab is gone')
        self.assertEqual(self.audit.call_args_list, [
            call('tab.close', f'Closed helper tab {pane}: its owner tab is gone',
                 actor={'source': 'server'}, pane=pane, condition='owner-gone', role=role, owner='%9')
            for pane, role in (('%2', 'helper'), ('%3', 'advisor'))
        ])

    def test_close_audit_captures_held_links_before_they_are_removed(self):
        tmux = Tmux({'%2': ('reviewer', record(owner='%1', kind='helper', moved_by='user', home_pane='%9')),
                     '%3': ('reviewer', record(owner='%9'))})
        self.links = {'%9': ['%2', '%3']}
        self.rows = [dict(worker='%9', reviewer='%2', held=True), dict(worker='%9', reviewer='%3')]
        def remove_review(pane, *, idle):
            self.rows = [row for row in self.rows if row['reviewer'] != pane]

        helper_close.review_links.close.side_effect = remove_review
        self.sweep(tmux)
        with patch.object(self, 'entries', return_value=[
                {'id': '%2', 'pane_name': 'Review B621'}, {'id': '%3'}]):
            self.sweep(tmux, after=helper_close.GRACE)
        self.assertEqual(self.audit.call_args_list, [
            call('tab.close', 'Closed helper tab Review B621: its owner tab is gone',
                 actor={'source': 'server'}, pane='%2', condition='owner-gone', role='reviewer',
                 owner='%9', workers=['%9'], link='held'),
            call('tab.close', 'Closed helper tab %3: its owner tab is gone',
                 actor={'source': 'server'}, pane='%3', condition='owner-gone', role='reviewer',
                 owner='%9', workers=['%9'], link='linked'),
        ])

    def test_owner_changed_conversation_closes_stale_helper(self):
        tmux = Tmux({'%1': ('', ''), '%2': ('', record(kind='helper'))})
        self.sweep(tmux, threads={'%1': OTHER_THREAD})
        self.assertEqual(self.sweep(tmux, after=helper_close.GRACE, threads={'%1': OTHER_THREAD}),
                         [('%2', 'its owner tab changed conversations')])
        self.audit.assert_called_once_with('tab.close', 'Closed helper tab %2: its owner tab changed conversations',
                                           actor={'source': 'server'}, pane='%2', condition='owner-moved',
                                           role='helper', owner='%1')

    def test_own_tab_stays_if_its_opener_changes_conversation_or_closes(self):
        own = json.dumps(dict(json.loads(record(kind='helper')), kind='own', home_pane=None))
        tmux = Tmux({'%1': ('', ''), '%2': ('', own), '%3': ('', record(kind='helper'))})
        moved = {'%1': OTHER_THREAD}
        self.assertEqual(self.sweep(tmux, threads=moved), [])
        self.assertEqual(self.sweep(tmux, after=helper_close.GRACE, threads=moved),
                         [('%3', 'its owner tab changed conversations')])
        tmux.panes.pop('%1')
        self.assertEqual(self.sweep(tmux, after=helper_close.SWEEP), [])
        self.assertEqual(self.sweep(tmux, after=helper_close.GRACE), [])
        self.assertEqual(tmux.killed, ['%3'])

    def test_owner_without_a_known_thread_keeps_helper(self):
        tmux = Tmux({'%1': ('', ''), '%2': ('', record())})
        self.sweep(tmux, threads={'%1': None})
        self.assertEqual(self.sweep(tmux, after=helper_close.IDLE * 2, threads={'%1': None}), [])

    def test_task_helper_stays_while_its_owner_lives(self):
        tmux = Tmux({'%1': ('', ''), '%2': ('', record())})
        self.sweep(tmux)
        self.assertEqual(self.sweep(tmux, after=helper_close.IDLE * 4), [])

    def test_reviewer_closes_when_its_review_ends(self):
        tmux = Tmux({'%1': ('', ''), '%2': ('reviewer', record())})
        self.links = {'%1': ['%2']}
        self.sweep(tmux)
        self.assertEqual(self.sweep(tmux, after=helper_close.GRACE), [])  # still linked
        self.links = {}
        self.assertEqual(self.sweep(tmux, after=helper_close.SWEEP), [])  # the grace starts when the link ends
        self.audit.assert_not_called()
        self.assertEqual(self.sweep(tmux, after=helper_close.GRACE), [('%2', 'its review ended')])
        self.audit.assert_called_once_with('tab.close', 'Closed helper tab %2: its review ended',
                                           actor={'source': 'server'}, pane='%2', condition='unlinked',
                                           role='reviewer', owner='%1', link='ended')

    def test_held_reviewer_survives_long_work_and_closes_after_stop(self):
        links = helper_close.review_links
        tmux = Tmux({'%1': ('', ''), '%2': ('reviewer', record())})
        with (tempfile.TemporaryDirectory() as folder,
              patch.object(links, 'FILE', Path(folder) / 'review-links.json'),
              patch.object(links, 'link_states', wraps=self.real_link_states),
              patch.object(links, '_read', wraps=self.read_review_store)):
            links.add(worker='%1', reviewer='%2', name='Fix', agent='codex', worker_thread=OWNER_THREAD,
                      reviewer_thread=OTHER_THREAD, seen_working=True)
            self.assertTrue(links.hold('%1', '%2'))
            self.audit.reset_mock()
            threads = {'%2': OTHER_THREAD}
            self.assertEqual(self.sweep(tmux, threads=threads), [])
            self.assertEqual(self.sweep(tmux, after=helper_close.GRACE, threads=threads), [])
            self.assertEqual(self.sweep(tmux, after=helper_close.IDLE, threads=threads), [])
            self.audit.assert_not_called()
            self.assertTrue(links.remove('%1', '%2'))
            self.audit.reset_mock()
            self.assertEqual(self.sweep(tmux, after=helper_close.SWEEP, threads=threads), [])
            self.assertEqual(self.sweep(tmux, after=helper_close.GRACE, threads=threads),
                             [('%2', 'its review ended')])
        self.assertEqual(tmux.killed, ['%2'])
        self.audit.assert_called_once_with('tab.close', 'Closed helper tab %2: its review ended',
                                           actor={'source': 'server'}, pane='%2', condition='unlinked',
                                           role='reviewer', owner='%1', link='ended')

    def test_review_hold_and_helper_sweep_continue_when_audit_replay_finds_a_fifo(self):
        audit = helper_close.audit
        links = helper_close.review_links
        today = datetime(2026, 11, 18, tzinfo=timezone.utc)
        yesterday = today - timedelta(days=1)
        tmux = Tmux({'%1': ('', ''), '%2': ('reviewer', record()), '%3': ('advisor', record())})
        threads = {'%2': OTHER_THREAD}
        with (tempfile.TemporaryDirectory() as temporary,
              patch.object(links, 'FILE', Path(temporary) / 'review-links.json'),
              patch.object(links, 'link_states', wraps=self.real_link_states),
              patch.object(links, '_read', wraps=self.read_review_store),
              patch.object(audit, '_folder', return_value=Path(temporary) / 'audit'),
              patch.object(audit, '_PRUNED', set()),
              patch.object(audit, '_SPOOL_WARNED', set()),
              patch.object(audit.time, 'time', return_value=today.timestamp()) as clock,
              audit.acting('server')):
            links.add(worker='%1', reviewer='%2', name='Fix', agent='codex', worker_thread=OWNER_THREAD,
                      reviewer_thread=OTHER_THREAD, seen_working=True)
            self.assertEqual(self.sweep(tmux, threads=threads), [])
            clock.return_value = yesterday.timestamp()
            queued = self.record_soon('tab.close', 'Closed yesterday')
            self.assertIsNotNone(queued)
            fifo = audit._folder() / f'{yesterday.date()}.jsonl'
            os.mkfifo(fifo)
            clock.return_value = today.timestamp()

            with patch('sys.stderr'), fifo_watchdog(fifo) as watchdog:
                held = links.hold('%1', '%2')
                closed = self.sweep(tmux, after=helper_close.IDLE, threads=threads)

            self.assertFalse(watchdog.is_set(), 'hold or sweep blocked on the FIFO during replay')
            self.assertTrue(held)
            self.assertEqual(links.link_states(), {'%1': {'%2': 'held'}})
            self.assertEqual(closed, [('%3', 'the advisor has been idle for 3 hours')])
            self.assertEqual(tmux.killed, ['%3'])
            self.assertEqual([entry['kind'] for entry in audit._entries(audit._folder() / f'{today.date()}.jsonl')],
                             ['review.link', 'review.hold'])

    def test_review_hold_and_helper_sweep_continue_with_a_directory_at_the_audit_lock_file(self):
        self.check_bad_lock_file('directory')

    def test_review_hold_and_helper_sweep_continue_with_a_fifo_at_the_audit_lock_file(self):
        # A child process: a regressed reader blocks for good and keeps the audit and review-link locks, which would
        # hang every later test in this process.
        child = subprocess.run([sys.executable, '-m', 'unittest', '-q', f'{__name__}.CloserTests.fifo_lock_file_case'],
                               cwd=Path(__file__).resolve().parent, capture_output=True, text=True, timeout=120)
        self.assertEqual(child.returncode, 0, child.stderr[-3000:])

    def fifo_lock_file_case(self):
        """Run only in a child process by the test above (no test_ prefix, so discovery skips it)."""
        self.check_bad_lock_file('fifo')

    def check_bad_lock_file(self, kind):
        audit = helper_close.audit
        links = helper_close.review_links
        today = datetime(2026, 11, 18, tzinfo=timezone.utc)
        yesterday = today - timedelta(days=1)
        for kind in (kind,):
            with self.subTest(kind=kind):
                tmux = Tmux({'%1': ('', ''), '%2': ('reviewer', record()), '%3': ('advisor', record())})
                self.closer = helper_close.Closer(now=lambda: self.clock[0], scope=self.scope)
                threads = {'%2': OTHER_THREAD}
                with (tempfile.TemporaryDirectory() as temporary,
                      patch.object(links, 'FILE', Path(temporary) / 'review-links.json'),
                      patch.object(links, 'link_states', wraps=self.real_link_states),
                      patch.object(links, '_read', wraps=self.read_review_store),
                      patch.object(audit, '_folder', return_value=Path(temporary) / 'audit'),
                      patch.object(audit, '_PRUNED', set()),
                      patch.object(audit, '_SPOOL_WARNED', set()),
                      patch.object(audit, '_LEGACY_TIMED_OUT', False),
                      patch.object(audit, 'record_soon', self.record_soon),
                      patch.object(audit.time, 'time', return_value=today.timestamp()) as clock,
                      audit.acting('server')):
                    links.add(worker='%1', reviewer='%2', name='Fix', agent='codex', worker_thread=OWNER_THREAD,
                              reviewer_thread=OTHER_THREAD, seen_working=True)
                    self.assertEqual(self.sweep(tmux, threads=threads), [])
                    clock.return_value = yesterday.timestamp() + 60
                    later = audit.record('tab.start', 'Later yesterday')
                    clock.return_value = yesterday.timestamp()
                    queued = self.record_soon('tab.close', 'Closed yesterday')  # older than the log's last line
                    lock = audit._folder() / '.lock'
                    lock.unlink()
                    os.mkfifo(lock) if kind == 'fifo' else lock.mkdir()
                    clock.return_value = today.timestamp()

                    result = {}

                    def hold_then_sweep():
                        result['held'] = links.hold('%1', '%2')
                        result['closed'] = self.sweep(tmux, after=helper_close.IDLE, threads=threads)

                    # A daemon thread: a regressed reader blocks for good (this process holds the FIFO open for
                    # writing through the legacy lock fd), so the test must fail, not hang.
                    with patch('sys.stderr'):
                        worker = threading.Thread(target=hold_then_sweep, daemon=True)
                        worker.start()
                        worker.join(10)
                    self.assertFalse(worker.is_alive(), 'hold or sweep blocked on the lock file')
                    held, closed = result['held'], result['closed']
                    self.assertTrue(held)
                    self.assertEqual(closed, [('%3', 'the advisor has been idle for 3 hours')])
                    self.assertEqual(tmux.killed, ['%3'])
                    # The older record cannot get its order marker (FIFO) or no audit lock opens (directory): it
                    # stays queued on disk and searchable, with the close of %3.
                    yesterday_log = audit._folder() / f'{yesterday.date()}.jsonl'
                    self.assertEqual(list(audit._entries(yesterday_log)), [later])
                    spooled = list((audit._folder() / '.spool').glob('*.json'))
                    self.assertEqual(len(spooled), 2)
                    self.assertIn(queued, audit.query(limit=50)['entries'])

    def test_linked_reviewer_waits_for_a_working_worker(self):
        tmux = Tmux({'%1': ('', ''), '%2': ('', record())})
        self.links = {'%1': ['%2']}
        self.sweep(tmux)
        self.states['%1'] = 'Working'
        self.assertEqual(self.sweep(tmux, after=helper_close.IDLE + 1), [])
        self.states.clear()
        self.assertEqual(self.sweep(tmux, after=helper_close.IDLE - 1), [])
        closed = self.sweep(tmux, after=helper_close.SWEEP)
        self.assertEqual(closed, [('%2', 'the review has been idle for 3 hours')])
        helper_close.review_links.close.assert_called_once_with('%2', idle=True)
        # A legacy record with no kind or tmux role: the live link names it a reviewer.
        self.audit.assert_called_once_with('tab.close', 'Closed helper tab %2: the review has been idle for 3 hours',
                                               actor={'source': 'server'}, pane='%2', condition='idle',
                                               role='reviewer', owner='%1', workers=['%1'], link='linked')

    def test_idle_reviewer_stays_while_review_waits_on_mak(self):
        tmux = Tmux({'%1': ('', ''), '%2': ('reviewer', record())})
        self.links = {'%1': ['%2']}
        self.rows = [dict(cap=True, worker='%1', worker_thread=OWNER_THREAD, escalate='notice')]
        self.assertEqual(self.sweep(tmux), [])
        self.assertEqual(self.sweep(tmux, after=helper_close.IDLE + 1), [])
        self.assertEqual(tmux.killed, [])
        self.rows.clear()
        self.assertEqual(self.sweep(tmux, after=helper_close.SWEEP),
                         [('%2', 'the review has been idle for 3 hours')])
        self.assertEqual(tmux.killed, ['%2'])

    def test_linked_reviewer_stays_after_31_idle_minutes(self):
        tmux = Tmux({'%1': ('', ''), '%2': ('reviewer', record())})
        self.links = {'%1': ['%2']}
        self.assertEqual(self.sweep(tmux), [])
        self.assertEqual(self.sweep(tmux, after=31 * 60), [])
        self.assertEqual(tmux.killed, [])

    def test_turning_off_keep_helpers_open_restores_the_thirty_minute_rule(self):
        tmux = Tmux({'%1': ('', ''), '%2': ('reviewer', record()), '%3': ('advisor', record())})
        self.links = {'%1': ['%2']}
        with patch.object(helper_close.review_links, 'escalated', return_value={'%1'}) as escalated:
            self.assertEqual(self.sweep(tmux), [])
            self.assertEqual(self.sweep(tmux, after=30 * 60), [])
            with patch.object(helper_close.optimizations, 'enabled', return_value=False) as enabled:
                self.assertEqual(self.sweep(tmux, after=helper_close.SWEEP),
                                 [('%2', 'the review has been idle for 30 minutes'),
                                  ('%3', 'the advisor has been idle for 30 minutes')])
            enabled.assert_called_once_with('keep-helpers-open')
            self.assertEqual(escalated.call_count, 2)

    def test_escalated_read_error_uses_the_plain_idle_rule(self):
        tmux = Tmux({'%1': ('', ''), '%2': ('reviewer', record())})
        self.links = {'%1': ['%2']}
        self.assertEqual(self.sweep(tmux), [])
        entries = self.entries(tmux)
        with patch.object(helper_close.review_links, 'escalated', side_effect=OSError) as escalated:
            self.assertEqual(self.sweep(tmux, after=helper_close.IDLE),
                             [('%2', 'the review has been idle for 3 hours')])
        escalated.assert_called_once_with(entries)
        self.assertEqual(tmux.killed, ['%2'])

    def test_idle_reviewer_uses_the_verdict_folder(self):
        self.links = {'%1': ['%2']}
        head, folder = 'a' * 40, '/work/reviewed'
        baseline = dict(commit=head, dirty=True, mark='reviewed tree', folder=folder)
        self.rows = [dict(worker='%1', reviewer='%2', worker_thread=OWNER_THREAD, approved_state=baseline,
                          review_commit='b' * 40, review_folder='/work/new-request')]
        tmux = Tmux({'%1': ('', ''), '%2': ('reviewer', record())})
        live = dict(baseline)
        self.scope.side_effect = lambda entry: live if entry.get('review_folder') == folder else dict(
            commit='c' * 40, dirty=False)
        self.sweep(tmux)
        self.assertEqual(self.sweep(tmux, after=helper_close.IDLE),
                         [('%2', 'the review has been idle for 3 hours')])
        self.assertEqual(tmux.killed, ['%2'])

    def test_idle_reviewer_stays_through_both_deferral_waits(self):
        for wait, paused in product(('commit', 'change'), (False, True)):
            with self.subTest(wait=wait, paused=paused):
                self.closer = helper_close.Closer(now=lambda: self.clock[0], scope=self.scope)
                self.scope.reset_mock()
                baseline = dict(commit='a' * 40, dirty=False, mark='tree', folder='/work/reviewed')
                self.scope.return_value = baseline
                link = dict(worker='%1', reviewer='%2', worker_thread=OWNER_THREAD, approved_state=baseline,
                            deferred=dict(baseline, wait=wait))
                self.rows = [link, dict(cap=True, worker='%1', worker_thread=OWNER_THREAD, paused=paused)]
                self.links = {'%1': ['%2']}
                tmux = Tmux({'%1': ('', ''), '%2': ('reviewer', record())})
                self.sweep(tmux)
                closed = self.sweep(tmux, after=helper_close.IDLE)
                self.assertEqual(closed, [])
                self.scope.assert_not_called()
                link.pop('deferred')
                if paused:
                    self.assertEqual(self.sweep(tmux, after=helper_close.SWEEP), [])
                    self.rows.pop()  # clear the round-cap pause
                self.assertEqual(self.sweep(tmux, after=helper_close.SWEEP),
                                 [('%2', 'the review has been idle for 3 hours')])
                self.assertEqual(tmux.killed, ['%2'])

    def test_idle_reviewer_checks_pending_work_and_live_scope(self):
        head, next_head = 'a' * 40, 'b' * 40
        baseline = {'commit': head, 'dirty': False, 'mark': 'before'}
        clean = dict(baseline)
        cases = (
            ('new HEAD', {}, {}, dict(clean, commit=next_head), True, 1),
            ('new HEAD already requested', {'review_commit': next_head, 'awaiting': True}, {}, None, True, 0),
            ('new dirty tree', {}, {}, dict(clean, dirty=True), True, 1),
            ('edit in a dirty tree', {'approved_state': dict(baseline, dirty=True, mark='before', folder=None)}, {},
             dict(clean, dirty=True, mark='after'), True, 1),
            ('same HEAD and clean', {}, {}, clean, False, 2),
            ('paused cap with a review pending', {'awaiting': True}, {'paused': True}, None, True, 0),
            ('waits on Mak with a review pending', {'awaiting': True}, {'escalate': 'notice'}, None, True, 0),
            ('unreadable scope', {}, {}, OSError('git failed'), False, 2),
            ('unreadable mark', {}, {}, dict(clean, commit=next_head, mark=None), False, 2),
            ('review pending', {'seen_working': True}, {}, None, True, 0),
            ('review requested without verdict', {'request_id': '1234abcd'}, {}, None, True, 0),
            ('review stalled', {'stalled': '1234abcd'}, {}, None, True, 0),
            ('follow-up still open', {'approved_turn': True}, {}, None, True, 0),
            ('stale correction', {'stale_correction': {'commit': head}}, {}, None, True, 0),
            ('stale commit', {'stale_commit': ''}, {}, None, True, 0),
            ('legacy baseline', {'approved_state': None}, {}, dict(clean, commit=next_head), True, 1),
            ('no baseline', {'approved_state': None, 'review_commit': None}, {}, None, False, 0),
        )
        for name, changes, cap, live, keep, reads in cases:
            with self.subTest(name=name):
                self.closer = helper_close.Closer(now=lambda: self.clock[0], scope=self.scope)
                self.scope.reset_mock(return_value=True, side_effect=True)
                if isinstance(live, Exception):
                    self.scope.side_effect = live
                else:
                    self.scope.return_value = live
                self.links = {'%1': ['%2']}
                self.rows = [
                    dict(worker='%1', reviewer='%2', worker_thread=OWNER_THREAD, seen_working=False, awaiting=False,
                         approved_state=baseline, review_commit=head, review_clean=True) | changes,
                    dict(cap=True, worker='%1', worker_thread=OWNER_THREAD) | cap,
                ]
                tmux = Tmux({'%1': ('', ''), '%2': ('reviewer', record())})
                self.assertEqual(self.sweep(tmux), [])
                self.scope.assert_not_called()
                self.assertEqual(self.sweep(tmux, after=helper_close.IDLE + 1),
                                 [] if keep else [('%2', 'the review has been idle for 3 hours')])
                self.assertEqual(tmux.killed, [] if keep else ['%2'])
                self.assertEqual(self.scope.call_args_list,
                                 # No saved folder: the worker entry resolves its folder like the review request.
                                 [call({'id': '%1', 'thread': OWNER_THREAD})] * reads)

    def test_non_helpers_and_discovery_misses_stay(self):
        tmux = Tmux({'%1': ('', ''), '%2': ('advisor', 'not json'), '%3': ('advisor', record())})
        self.sweep(tmux)
        self.clock[0] += helper_close.IDLE * 2
        entries = [{'id': '%1', 'thread': OWNER_THREAD}, {'id': '%2'}]  # %3 missing from discovery
        self.assertEqual(self.closer.observe(entries, lambda entry: {'state': 'Idle'}, tmux, log=lambda text: None), [])
        self.assertEqual(tmux.killed, [])

    def test_sweeps_at_most_every_30_seconds_and_survives_tmux_failure(self):
        tmux = Tmux({'%1': ('', ''), '%2': ('advisor', record())})
        self.sweep(tmux)
        calls = []
        self.assertEqual(self.closer.observe([], lambda entry: {}, lambda *a, **k: calls.append(a), log=lambda text: None), [])
        self.assertEqual(calls, [])
        failing = lambda args, **kwargs: subprocess.CompletedProcess(args, 1, '', 'no server')
        self.clock[0] += helper_close.SWEEP
        self.assertEqual(self.closer.observe([], lambda entry: {}, failing, log=lambda text: None), [])

    def test_failed_kill_keeps_the_monitor_going(self):
        tmux = Tmux({'%1': ('', ''), '%2': ('advisor', record()), '%3': ('advisor', record())})
        self.sweep(tmux)
        real = tmux.__call__

        def run(args, **kwargs):
            if 'kill-pane' in args and args[-1] == '%2':
                raise subprocess.CalledProcessError(1, args)
            return real(args, **kwargs)
        self.clock[0] += helper_close.IDLE
        entries = self.entries(tmux)
        closed = self.closer.observe(entries, lambda entry: {'state': 'Idle'}, run, log=lambda text: None)
        self.assertEqual(closed, [('%3', 'the advisor has been idle for 3 hours')])
        self.audit.assert_called_once_with('tab.close', 'Closed helper tab %3: the advisor has been idle for 3 hours',
                                           actor={'source': 'server'}, pane='%3', condition='idle',
                                           role='advisor', owner='%1')

    def test_failed_audit_write_keeps_the_sweep_going(self):
        tmux = Tmux({'%1': ('', ''), '%2': ('advisor', record()), '%3': ('advisor', record())})
        self.sweep(tmux)
        self.audit.side_effect = RuntimeError('audit store unavailable')
        with patch.object(helper_close.sys, 'stderr') as stderr:
            closed = self.sweep(tmux, after=helper_close.IDLE)
        self.assertEqual([pane for pane, _ in closed], ['%2', '%3'])
        self.assertEqual(tmux.killed, ['%2', '%3'])
        self.assertEqual(self.audit.call_count, 2)
        self.assertEqual(sum('audit store unavailable' in event.args[0] for event in stderr.write.call_args_list), 2)

    def test_day_log_fifo_does_not_hold_up_the_sweep(self):
        audit = helper_close.audit
        at = datetime(2026, 11, 18, tzinfo=timezone.utc)
        tmux = Tmux({'%1': ('', ''), '%2': ('advisor', record()), '%3': ('advisor', record())})
        with (tempfile.TemporaryDirectory() as temporary,
              patch.object(audit, '_folder', return_value=Path(temporary)),
              patch.object(audit.time, 'time', return_value=at.timestamp()),
              patch.object(audit, 'record_soon', self.record_soon),
              ThreadPoolExecutor(max_workers=1) as pool):
            day_log = Path(temporary) / f'{at.date()}.jsonl'
            os.mkfifo(day_log)

            def observe_both():
                return self.sweep(tmux), self.sweep(tmux, after=helper_close.IDLE)

            observed = pool.submit(observe_both)
            try:
                first, closed = observed.result(timeout=3)
            finally:
                if not observed.done():
                    # Release a regressed writer so the test can report the timeout.
                    fd = os.open(day_log, os.O_RDWR | os.O_NONBLOCK)
                    try:
                        observed.result(timeout=3)
                    finally:
                        os.close(fd)
            self.assertEqual(first, [])
            self.assertEqual([pane for pane, _ in closed], ['%2', '%3'])
            self.assertEqual(tmux.killed, ['%2', '%3'])
            self.assertEqual(len(list((Path(temporary) / '.spool').glob('*.json'))), 2)
            day_log.unlink()
            audit.prune()
            self.assertCountEqual([entry['detail']['pane'] for entry in audit._entries(day_log)], ['%2', '%3'])
            self.assertEqual(list((Path(temporary) / '.spool').iterdir()), [])

    @unittest.skipIf(helper_close.audit.fcntl is None, 'requires flock')
    def test_stalled_audit_writer_does_not_hold_up_the_sweep(self):
        audit = helper_close.audit
        tmux = Tmux({'%1': ('', ''), '%2': ('advisor', record()), '%3': ('advisor', record())})
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            spool = folder / '.spool'
            with (patch.object(audit, '_folder', return_value=folder),
                  patch.object(audit, 'record_soon', self.record_soon)):
                with (folder / '.writer.lock').open('wb') as held:
                    audit.fcntl.flock(held, audit.fcntl.LOCK_EX)
                    self.assertEqual(self.sweep(tmux), [])
                    closed = self.sweep(tmux, after=helper_close.IDLE)
                    self.assertEqual([pane for pane, _ in closed], ['%2', '%3'])
                    self.assertEqual(tmux.killed, ['%2', '%3'])
                    spooled = [json.loads(path.read_bytes()) for path in sorted(spool.iterdir())]
                    self.assertCountEqual([entry['detail']['pane'] for entry in spooled], ['%2', '%3'])
                    self.assertEqual(list(folder.glob('*.jsonl')), [])
                audit.prune()
                day_entries = [entry for path in folder.glob('*.jsonl') for entry in audit._entries(path)]
                self.assertCountEqual(day_entries, spooled)
                self.assertEqual(list(spool.iterdir()), [])

    def test_shared_reviewer_audit_records_every_worker_and_hold_state(self):
        audit = helper_close.audit
        self.audit.side_effect = self.record_soon
        for held, state in ((('%1',), 'partly held'), (('%1', '%3'), 'held'), ((), 'linked')):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as temporary:
                tmux = Tmux({'%2': ('', record(owner='%9', kind='helper')), '%1': ('', ''), '%3': ('', '')})
                self.links = {'%3': ['%2'], '%1': ['%2']}
                self.rows = [dict(worker=worker, reviewer='%2', held=worker in held) for worker in self.links]
                self.closer = helper_close.Closer(now=lambda: self.clock[0], scope=self.scope)
                self.audit.reset_mock()
                with patch.object(audit, '_folder', return_value=Path(temporary)):
                    self.sweep(tmux)
                    self.assertEqual(self.sweep(tmux, after=helper_close.GRACE), [('%2', 'its owner tab is gone')])
                    entry, = audit.query()['entries']
                self.audit.assert_called_once()
                detail = dict(pane='%2', condition='owner-gone', role='reviewer', owner='%9',
                              workers=['%1', '%3'], link=state)
                if state == 'partly held':
                    detail['held'] = ['%1']
                self.assertEqual(entry, {
                    'id': entry['id'], 'at': entry['at'], 'kind': 'tab.close',
                    'summary': 'Closed helper tab %2: its owner tab is gone',
                    'actor': {'source': 'server'}, 'detail': detail,
                })

    def test_reviewer_close_saves_all_50_worker_panes_to_the_day_log(self):
        audit = helper_close.audit
        workers = [f'%{pane}' for pane in range(1000, 1050)]
        for held, state in ((workers[::2], 'partly held'), (workers, 'held')):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as temporary:
                folder = Path(temporary)
                tmux = Tmux({'%2': ('reviewer', record(owner='%9')),
                             **{pane: ('', '') for pane in reversed(workers)}})
                self.links = {worker: ['%2'] for worker in reversed(workers)}
                self.rows = [dict(worker=worker, reviewer='%2', held=worker in held) for worker in self.links]
                self.closer = helper_close.Closer(now=lambda: self.clock[0], scope=self.scope)
                with (patch.object(audit, '_folder', return_value=folder),
                      patch.object(audit, 'record_soon', self.record_soon)):
                    self.assertEqual(self.sweep(tmux), [])
                    self.assertEqual(self.sweep(tmux, after=helper_close.GRACE), [('%2', 'its owner tab is gone')])
                    audit.prune()
                    self.assertEqual(list((folder / '.spool').iterdir()), [])
                    entry, = audit.query()['entries']

                self.assertEqual(entry['detail']['workers'], workers)
                self.assertEqual(entry['detail']['link'], state)
                self.assertLessEqual(len(entry['detail']), 8)
                if state == 'partly held':
                    self.assertEqual(entry['detail']['held'], held)
                else:
                    self.assertNotIn('held', entry['detail'])

    def test_audit_keeps_the_link_state_from_before_an_earlier_close_in_the_sweep(self):
        tmux = Tmux({'%3': ('', record(owner='%9', kind='helper')), '%2': ('reviewer', record(owner='%9'))})
        self.links = {'%3': ['%2']}
        self.rows = [dict(worker='%3', reviewer='%2', held=True)]

        def drop(pane, *, idle):  # closing the worker first drops its held link
            self.rows = [row for row in self.rows if pane not in (row['worker'], row['reviewer'])]
            self.links = {worker: [r for r in reviewers if r != pane] for worker, reviewers in self.links.items()
                          if worker != pane}

        helper_close.review_links.close.side_effect = drop
        self.sweep(tmux)
        closed = self.sweep(tmux, after=helper_close.GRACE)
        self.assertEqual([pane for pane, _ in closed], ['%3', '%2'])
        self.assertEqual(self.audit.call_args_list[1],
                         call('tab.close', 'Closed helper tab %2: its owner tab is gone', actor={'source': 'server'},
                              pane='%2', condition='owner-gone', role='reviewer', owner='%9', workers=['%3'], link='held'))

    def test_unreadable_review_links_close_nothing(self):
        tmux = Tmux({'%1': ('', ''), '%2': ('reviewer', record()), '%3': ('advisor', record())})
        self.sweep(tmux)
        self.clock[0] += helper_close.IDLE
        with patch.object(helper_close.review_links, 'link_states', side_effect=PermissionError('review links')):
            with self.assertRaises(PermissionError):
                self.closer.observe(self.entries(tmux), lambda entry: {'state': 'Idle'}, tmux, log=lambda text: None)
        self.assertEqual(tmux.killed, [])
        self.audit.assert_not_called()

    def test_unreadable_status_never_closes(self):
        tmux = Tmux({'%1': ('', ''), '%2': ('advisor', record(owner='%9'))})
        self.states['%2'] = 'Unavailable'
        self.sweep(tmux)
        self.assertEqual(self.sweep(tmux, after=helper_close.IDLE * 2), [])
        self.assertEqual(tmux.killed, [])

    def test_grace_starts_when_the_owner_goes_not_when_the_helper_went_quiet(self):
        tmux = Tmux({'%1': ('', ''), '%2': ('', record(kind='helper'))})
        self.sweep(tmux)
        self.sweep(tmux, after=600)
        del tmux.panes['%1']
        self.assertEqual(self.sweep(tmux, after=helper_close.SWEEP), [])
        self.assertEqual(self.sweep(tmux, after=helper_close.SWEEP), [])  # 30 s after the owner went
        self.assertEqual(self.sweep(tmux, after=helper_close.SWEEP), [('%2', 'its owner tab is gone')])

    def test_message_sent_during_the_sweep_keeps_the_advisor(self):
        tmux = Tmux({'%1': ('', ''), '%2': ('advisor', record())})
        self.sweep(tmux)
        self.clock[0] += helper_close.IDLE

        reads = 0
        def run(args, **kwargs):
            nonlocal reads
            reads += args[1] == 'list-panes'
            if reads == 2:  # a reuse send landed after the sweep read the panes
                tmux.panes['%2'] = ('advisor', json.dumps({**json.loads(record()), 'sent_at': self.clock[0]}))
            return tmux(args, **kwargs)
        self.assertEqual(self.closer.observe(self.entries(tmux), lambda entry: {'state': 'Idle'}, run,
                                             log=lambda text: None), [])
        self.assertEqual(tmux.killed, [])

    def test_state_change_under_the_lock_keeps_the_advisor(self):
        tmux = Tmux({'%1': ('', ''), '%2': ('advisor', record())})
        self.sweep(tmux)
        self.clock[0] += helper_close.IDLE
        calls = []

        def status(entry):
            calls.append(entry['id'])
            return {'state': 'Working' if calls.count('%2') > 1 else 'Idle'}
        lock = __import__('threading').Lock()
        self.assertEqual(self.closer.observe(self.entries(tmux), status, tmux, log=lambda text: None, lock=lock), [])
        self.assertFalse(lock.locked())
        self.assertEqual(tmux.killed, [])
        self.audit.assert_not_called()

    def test_busy_send_lock_skips_the_close(self):
        tmux = Tmux({'%1': ('', ''), '%2': ('advisor', record())})
        self.sweep(tmux)
        self.clock[0] += helper_close.IDLE
        class Held:
            def acquire(self, timeout):
                return False
        self.assertEqual(self.closer.observe(self.entries(tmux), lambda entry: {'state': 'Idle'}, tmux,
                                             log=lambda text: None, lock=Held()), [])
        self.assertEqual(tmux.killed, [])

    def test_closing_a_reviewer_drops_its_links_as_worker_and_as_reviewer(self):
        self.links = {'%1': ['%2'], '%5': ['%6']}
        tmux = Tmux({'%2': ('reviewer', record())})
        helper_close.close_pane('%2', tmux)
        self.assertEqual(tmux.killed, ['%2'])
        helper_close.review_links.close.assert_called_once_with('%2', idle=False)

    def test_fresh_status_under_the_lock_sees_a_composer_prompt(self):
        tmux = Tmux({'%1': ('', ''), '%2': ('advisor', record())})
        self.sweep(tmux)
        self.clock[0] += helper_close.IDLE
        cached = lambda entry: {'state': 'Idle'}
        fresh = lambda entry: {'state': 'Working'}  # the user typed a prompt after the cached read
        self.assertEqual(self.closer.observe(self.entries(tmux), cached, tmux, log=lambda text: None, fresh=fresh), [])
        self.assertEqual(tmux.killed, [])
        self.assertEqual(self.sweep(tmux, after=helper_close.SWEEP), [])  # the short request ended: the timer restarted
        self.assertEqual(self.sweep(tmux, after=helper_close.IDLE - helper_close.SWEEP),
                         [('%2', 'the advisor has been idle for 3 hours')])

    def test_fresh_worker_status_under_the_lock_keeps_linked_reviewer(self):
        tmux = Tmux({'%1': ('', ''), '%2': ('reviewer', record())})
        self.links = {'%1': ['%2']}
        self.sweep(tmux)
        self.clock[0] += helper_close.IDLE
        lock = __import__('threading').Lock()

        def fresh(entry):
            self.assertTrue(lock.locked())
            return {'state': 'Working' if entry['id'] == '%1' else 'Idle'}

        cached = lambda entry: {'state': 'Idle'}
        self.assertEqual(self.closer.observe(self.entries(tmux), cached, tmux, log=lambda text: None,
                                             lock=lock, fresh=fresh), [])
        self.assertFalse(lock.locked())
        self.assertEqual(tmux.killed, [])

    def test_busy_orphan_gets_a_fresh_grace_when_it_goes_quiet(self):
        tmux = Tmux({'%2': ('', record(owner='%9', kind='helper'))})
        self.states['%2'] = 'Working'
        self.sweep(tmux)
        self.assertEqual(self.sweep(tmux, after=helper_close.GRACE), [])
        self.audit.assert_not_called()
        self.states.clear()
        self.assertEqual(self.sweep(tmux, after=helper_close.SWEEP), [])  # 30 s since it was last seen busy
        self.assertEqual(self.sweep(tmux, after=helper_close.SWEEP), [('%2', 'its owner tab is gone')])


class MockPanes:
    def __init__(self, worker, reviewer):
        self.worker_id = worker["id"]
        self.reviewer_id = reviewer["id"]
        self.closed = []
        self.record = json.dumps({
            "owner_pane": self.worker_id, "owner_thread": worker["thread"],
            "helper_thread": reviewer["thread"], "sent_at": 1.0, "before": None,
        })

    def __call__(self, args, **kwargs):
        command = args[1]
        output = ""
        if command == "list-panes":
            output = f"{self.worker_id}\t\t\n{self.reviewer_id}\treviewer\t{self.record}\n"
        elif command == "display-message":
            pane = args[args.index("-t") + 1]
            record = self.record if pane == self.reviewer_id else ""
            output = f"{pane}\t{record}\n"
        elif command == "kill-pane":
            self.closed.append(args[args.index("-t") + 1])
        else:
            raise AssertionError(f"Unexpected tmux test command {command}")
        return subprocess.CompletedProcess(args, 0, output, "")


class ApprovalTurnCloseTests(ApprovalTurnTimingFixture):
    def test_reviewer_stays_open_if_worker_finishes_edit_during_idle_check(self):
        self.approve_current_work()
        self.worker_turn()
        self.assertEqual(self.send.call_count, 2)
        self.enterContext(patch.object(undo, "capture_safe", return_value=None))
        self.enterContext(patch.object(helper_close.auto_resume, "forget_pane"))
        self.enterContext(patch.object(helper_close.groups, "closing", return_value=nullcontext()))

        def scope(entry):
            snapshot = dict(self.live)
            self.live.update(dirty=True, mark="new edit")
            return snapshot

        panes = MockPanes(self.worker, self.reviewer)
        closer = helper_close.Closer(now=lambda: self.now, scope=lambda entry: self.scope(entry))
        entries = [self.worker, self.reviewer]
        send_lock = Lock()

        def idle(entry):
            return {"state": "Idle"}

        closer.observe(entries, idle, panes, lock=send_lock, fresh=idle)
        self.now += helper_close.IDLE + 1
        self.scope = scope
        closer.observe(entries, idle, panes, lock=send_lock, fresh=idle)
        self.assertEqual(panes.closed, [])


class IdleCloseNoticeTests(unittest.TestCase):
    """B1567: the real closer and review store. Only tmux, Git and the transcripts are replaced."""
    BASE, NEXT = 'a' * 40, 'b' * 40

    def setUp(self):
        self.links = helper_close.review_links
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for patcher in (patch.object(self.links, 'FILE', folder / 'review-links.json'),
                        patch.object(self.links, '_feedback_in_flight', {}),
                        patch.object(self.links, '_last_sent', {}),
                        patch.object(self.links, '_last_quiet_probe', {}),
                        patch.object(self.links.time, 'time', side_effect=lambda: self.clock),
                        patch.object(helper_close.auto_resume, 'forget_pane'),
                        patch.object(helper_close.audit, 'record_soon'),
                        patch.object(self.links.audit, 'record')):
            self.enterContext(patcher)
        self.clock = 1_000_000.0
        self.states = {}
        self.transcript = folder / 'worker.jsonl'
        self.write_transcript()
        self.live = {'commit': self.BASE, 'dirty': False}
        self.turn = ('user', self.clock - 20, self.clock - 10)
        self.reply = 'Which one?\n\nNeeds you: yes'
        self.send = Mock()
        self.tmux = Tmux({'%1': ('', ''), '%2': ('reviewer', record())})
        self.closer = helper_close.Closer(now=lambda: self.clock, scope=lambda entry: dict(self.live))

    def link(self, **fields):
        self.links.add(**{**dict(worker='%1', reviewer='%2', name='Fix', agent='claude', worker_thread=OWNER_THREAD,
                                 reviewer_thread=OTHER_THREAD, reset=True),
                          **{key: value for key, value in fields.items() if key in ('done_base', 'reset')}})
        rows = self.links._read()
        next(row for row in rows if row.get('reviewer') == '%2').update(
            {key: value for key, value in fields.items() if key in ('findings_open', 'last_review_request')})
        self.links._write(rows)

    def entries(self):
        threads = {'%1': OWNER_THREAD, '%2': OTHER_THREAD}
        return [{'id': pane, 'agent': 'claude', 'thread': threads[pane], 'transcript': str(self.transcript)}
                for pane in self.tmux.panes]

    def write_transcript(self):
        with self.transcript.open('a') as stream:
            stream.write('{}\n')
        os.utime(self.transcript, (self.clock, self.clock))

    def status(self, entry):
        return {'state': self.states.get(entry['id'], 'Idle')}

    def watch(self, ticks=3):
        for _ in range(ticks):
            self.clock += 2
            self.links.observe(self.entries(), self.status, self.send, lambda entry: self.reply,
                               turn_source=lambda entry: self.turn, turn_reply=lambda entry: self.reply,
                               scope=lambda entry: dict(self.live))

    def idle_close(self):
        self.closer.observe(self.entries(), self.status, self.tmux, log=lambda text: None)
        self.clock += helper_close.IDLE + 1
        closed = self.closer.observe(self.entries(), self.status, self.tmux, log=lambda text: None)
        self.assertEqual(closed, [('%2', 'the review has been idle for 3 hours')])
        self.assertEqual(self.links.reviewed_by(), {})
        self.clock += self.links.GRACE + 1

    def finish_turn(self, reply='Fixed.\n\nNeeds you: no', **live):
        """A turn between two polls: the watcher never sees the worker at work."""
        self.live.update(live)
        self.reply, self.turn = reply, ('user', self.clock, self.clock + 1)
        self.clock += 1
        self.write_transcript()
        self.watch()

    def told(self):
        return [call.args[1] for call in self.send.call_args_list if call.args[0]['id'] == '%1']

    def test_idle_worker_is_not_woken_by_the_idle_close(self):
        self.link()
        self.idle_close()
        self.watch()
        self.assertEqual(self.told(), [])

    def test_later_work_that_needs_a_review_tells_the_worker_once(self):
        self.link()
        self.idle_close()
        self.watch()
        self.states['%1'] = 'Working'
        self.finish_turn(commit=self.NEXT)
        self.assertEqual(self.told(), [])
        self.states['%1'] = 'Idle'
        self.watch()
        text, = self.told()
        self.assertIn('Reviewer tab %2 no longer reviews this tab: Tether closed the tab because it was idle.', text)
        self.assertIn('do not push, deploy or merge', text)
        self.finish_turn(commit='c' * 40)
        self.assertEqual(len(self.told()), 1)

    def test_turn_that_asks_for_no_review_keeps_the_notice_waiting(self):
        self.link(done_base=self.BASE)
        self.idle_close()
        self.finish_turn()  # no new commit
        self.finish_turn('Which one?\n\nNeeds you: yes', commit=self.NEXT)
        self.finish_turn(dirty=True)
        self.assertEqual(self.told(), [])
        self.finish_turn(dirty=False)
        self.assertEqual(len(self.told()), 1)

    def test_answer_to_open_findings_needs_no_new_commit(self):
        self.link(done_base=self.BASE, last_review_request='0123abcd', findings_open=True)
        self.idle_close()
        self.watch()
        self.assertEqual(self.told(), [])
        self.finish_turn('The finding is wrong.\n\nNeeds you: no')
        self.assertEqual(len(self.told()), 1)

    def test_wake_or_an_old_turn_is_not_later_work(self):
        self.link()
        old = self.turn
        self.idle_close()
        wake = next(iter(self.links.injected_prompts.WAKE_KINDS))
        for turn in (old, (wake, self.clock, self.clock + 1, old)):
            with self.subTest(turn=turn):
                self.reply, self.turn = 'Checked.\n\nNeeds you: no', turn
                self.write_transcript()
                self.watch()
                self.assertEqual(self.told(), [])

    def test_turn_without_a_work_source_is_not_later_work(self):
        self.link()
        self.idle_close()
        wake = next(iter(self.links.injected_prompts.WAKE_KINDS))
        self.live['commit'] = self.NEXT
        self.reply = 'Read.\n\nNeeds you: no'
        for source in (self.links.injected_prompts.UNKNOWN_RECEIPT, *self.links.NON_WORK_REVIEW_SOURCES):
            for wrapped in (False, True):
                with self.subTest(source=source, wrapped=wrapped):
                    turn = (source, self.clock, self.clock + 1)
                    self.turn = (wake, self.clock + 1, self.clock + 2, turn) if wrapped else turn
                    self.clock += 2
                    self.write_transcript()
                    self.watch()
                    self.assertEqual(self.told(), [])
        self.finish_turn()
        self.assertEqual(len(self.told()), 1)

    def test_running_turn_does_not_release_the_notice(self):
        """The shared status can be older than the turn, and a turn can start during the check."""
        for late in (False, True):
            with self.subTest(late=late):
                self.links._last_sent.clear()
                self.send.reset_mock()
                self.tmux.panes['%2'] = ('reviewer', record())
                self.states['%1'] = 'Idle'
                self.link(findings_open=True, last_review_request='0123abcd')
                self.idle_close()
                self.reply, self.turn = None, ('user', self.clock, self.clock + 1)
                self.clock += 1
                self.write_transcript()
                self.states['%1'] = 'Idle' if late else 'Working'

                def scope(entry):
                    self.states['%1'] = 'Working'
                    return dict(self.live)

                self.clock += 2
                self.links.observe(self.entries(), lambda entry: {'state': 'Idle'}, self.send, lambda entry: self.reply,
                                   turn_source=lambda entry: self.turn, turn_reply=lambda entry: self.reply,
                                   scope=scope, fresh=self.status)
                self.states['%1'] = 'Idle'
                self.finish_turn('Which one?\n\nNeeds you: yes')
                self.assertEqual(self.told(), [])

    def test_notice_waits_for_a_readable_turn(self):
        self.link()
        self.idle_close()
        self.turn = None
        self.write_transcript()
        self.watch()
        self.assertEqual(self.told(), [])
        self.reply, self.turn = 'Fixed.', ('user', self.clock - 1, self.clock)
        self.watch()
        self.assertEqual(len(self.told()), 1)

    def test_unchanged_transcript_is_read_once(self):
        self.link(done_base=self.BASE)
        self.idle_close()
        self.finish_turn()
        with patch.object(self.links, '_quiet_lost_due') as due:
            self.watch()
        due.assert_not_called()

    def test_notice_survives_a_weekend_and_a_new_reviewer_drops_it(self):
        self.link()
        self.idle_close()
        self.clock += 3 * 24 * 3600
        self.watch()
        self.finish_turn(commit=self.NEXT)
        self.assertEqual(len(self.told()), 1)
        self.tmux.panes['%2'] = ('reviewer', record())
        self.link()
        self.idle_close()
        self.link(reset=False)
        self.assertNotIn('reviewer_lost', str(self.links._read()))

    def test_close_by_mak_and_an_unanswered_request_still_tell_the_idle_worker(self):
        for idle, fields in ((False, {}), (True, {'awaiting': True, 'request_id': '0123abcd'})):
            with self.subTest(idle=idle):
                self.send.reset_mock()
                self.links._last_sent.clear()
                self.link()
                rows = self.links._read()
                next(row for row in rows if row.get('reviewer') == '%2').update(fields)
                self.links._write(rows)
                helper_close.release_reviews('%2', idle=idle)
                self.clock += self.links.GRACE + 1
                self.watch()
                self.assertEqual(len(self.told()), 1)

    def test_idle_close_keeps_a_notice_that_is_already_due(self):
        self.link()
        self.links.add(worker='%1', reviewer='%3', name='Fix', agent='claude', worker_thread=OWNER_THREAD,
                       reviewer_thread=OTHER_THREAD)
        helper_close.release_reviews('%3')
        helper_close.release_reviews('%2', idle=True)
        lost, = [row['reviewer_lost'] for row in self.links._read() if 'reviewer_lost' in row]
        self.assertEqual((lost['reviewer'], lost.get('quiet')), ('%3', None))

    def test_second_idle_close_keeps_the_open_findings_of_the_first(self):
        self.link(last_review_request='0123abcd', findings_open=True)
        self.links.add(worker='%1', reviewer='%3', name='Fix', agent='claude', worker_thread=OWNER_THREAD,
                       reviewer_thread=OTHER_THREAD, done_base=self.BASE)
        for pane in ('%2', '%3'):
            helper_close.release_reviews(pane, idle=True)
        lost, = [row['reviewer_lost'] for row in self.links._read() if 'reviewer_lost' in row]
        self.assertEqual((lost['reviewer'], lost['findings_open'], lost['quiet']), ('%3', True, True))


if __name__ == '__main__':
    unittest.main()

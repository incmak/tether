import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import ANY, Mock, patch

import agent_tab_cli
import audit
import self_close


class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def wall(self):
        return 10000.0 + self.t

    def sleep(self, seconds):
        self.t += seconds


class WatchTests(unittest.TestCase):
    entry = {'id': '%12', 'agent': 'claude'}

    def watch(self, states, live=None, fresh=None):
        clock, states = Clock(), iter(states)
        status = Mock(side_effect=lambda entry: {'state': next(states, 'Idle')})
        sessions = lambda: [live if live is not None else dict(self.entry, thread='T1')]
        self.entry = dict(self.entry, thread='T1')
        with patch.object(self_close.helper_close, 'close_pane') as close:
            result = self_close.watch(self.entry, 'run', status, sessions=sessions, lock=threading.Lock(),
                                      fresh=fresh or (lambda entry: {'state': 'Idle'}), sleep=clock.sleep, now=clock.now,
                                      wall=clock.wall)
        return result, close, clock

    def test_closes_after_the_reply_ends_and_stays_quiet(self):
        result, close, clock = self.watch(['Working'] * 5)
        self.assertEqual(result, 'closed')
        close.assert_called_once_with('%12', 'run', guard=ANY)
        self.assertGreaterEqual(clock.t, 5 + self_close.STEADY)

    def test_a_short_quiet_gap_between_tool_calls_does_not_close(self):
        result, close, clock = self.watch(['Working', 'Idle', 'Working', 'Idle', 'Idle', 'Working'])
        self.assertEqual(result, 'closed')
        self.assertGreaterEqual(clock.t, 6 + self_close.STEADY)

    def test_waits_on_a_prompt(self):
        result, close, _ = self.watch(['Input needed'] * 20)
        self.assertEqual(result, 'closed')
        close.assert_called_once()

    def test_a_tab_that_keeps_working_stays_open(self):
        result, close, _ = self.watch(['Working'] * (self_close.WAIT + 10))
        self.assertEqual(result, 'timeout')
        close.assert_not_called()

    def test_a_pane_that_ended_first_is_left_alone(self):
        result, close, _ = self.watch(['Working', 'Unavailable', 'Unavailable'])
        self.assertEqual(result, 'gone')
        close.assert_not_called()

    def test_a_message_sent_just_before_the_close_keeps_the_tab(self):
        fresh = iter([{'state': 'Working'}, {'state': 'Idle'}])
        result, close, clock = self.watch(['Working'], fresh=lambda entry: next(fresh, {'state': 'Idle'}))
        self.assertEqual(result, 'closed')
        self.assertGreaterEqual(clock.t, 1 + 2 * self_close.STEADY)  # the quiet time started again

    def test_a_pane_with_another_conversation_is_left_alone(self):
        for live in ({'id': '%12', 'agent': 'claude', 'thread': 'T2'}, {'id': '%12', 'agent': 'codex', 'thread': 'T1'}):
            with self.subTest(live=live):
                result, close, _ = self.watch(['Working'], live=live)
                self.assertEqual(result, 'gone')
                close.assert_not_called()

    def test_never_closes_after_the_deadline(self):
        result, close, clock = self.watch(['Working'] * (self_close.WAIT - 2))
        self.assertEqual(result, 'timeout')
        close.assert_not_called()


class DurableCloseTests(unittest.TestCase):
    entry = {'id': '%12', 'agent': 'claude', 'thread': 'T1', 'writable': True}

    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.file = Path(folder) / 'self-close.json'
        self.enterContext(patch.object(self_close, 'FILE', self.file))
        self.enterContext(patch.object(self_close, '_pending', set()))
        self.close = self.enterContext(patch.object(self_close.helper_close, 'close_pane'))
        self.clock = Clock()
        self.jobs = []

    def records(self):
        return json.loads(self.file.read_text())

    def callbacks(self):
        return dict(sessions=Mock(return_value=[dict(self.entry)]), lock=threading.Lock(),
                    fresh=Mock(return_value={'state': 'Idle'}), start=self.jobs.append,
                    sleep=self.clock.sleep, now=self.clock.now, wall=self.clock.wall)

    def schedule(self, status=None, **overrides):
        return self_close.schedule(self.entry, Mock(), status or Mock(return_value={'state': 'Idle'}),
                                   **(self.callbacks() | overrides))

    def restart(self, status=None, **overrides):
        self_close._pending.clear()
        self.jobs.clear()
        run = Mock()
        self_close.resume(run, status or Mock(return_value={'state': 'Idle'}), **(self.callbacks() | overrides))
        return run

    def test_one_watch_per_tab(self):
        first = self.schedule()
        saved = self.records()
        self.clock.sleep(5)
        second = self.schedule()
        self.assertEqual(first, second)
        self.assertEqual(len(self.jobs), 1)
        self.assertEqual(self.records(), saved)

    def test_scheduled_close_records_the_request_actor_after_the_pane_closes(self):
        current = dict(self.entry, pane_name='Audit Log')
        with patch.object(audit.paths, 'CONFIG', self.file.parent), \
                patch.object(audit, '_tab_name', return_value=('Audit Log', 'codex')) as tab_name:
            with audit.acting('agent-cli', pane='%12'):
                for _ in range(2):
                    self_close.schedule(current, 'run', lambda entry: {'state': 'Idle'},
                                        **(self.callbacks() | dict(sessions=lambda: [current])))
            job, = self.jobs
            self.assertEqual(audit.query()['entries'], [])
            self.assertEqual(job(), 'closed')
            self.close.assert_called_once_with('%12', 'run', guard=ANY)
            tab_name.assert_called_once_with('%12')
            entry, = audit.query()['entries']
            self.assertEqual((entry['kind'], entry['summary']), ('tab.close', 'Closed tab Audit Log'))
            self.assertEqual(entry['actor'], {'source': 'agent-cli', 'pane': '%12', 'tab': 'Audit Log', 'agent': 'codex'})

    def test_resumes_with_live_entry_and_saved_actor(self):
        actor = {'source': 'agent-cli', 'pane': '%12', 'tab': 'Audit Log'}

        def start(job):
            self.assertEqual(self.records(), {'%12': dict(agent='claude', thread='T1', owner_pid=None, process_start=None,
                                                               pending=False, at=self.clock.wall(), actor=actor)})
            self.jobs.append(job)

        with patch.object(audit, 'capture_actor', return_value=actor):
            self.schedule(start=start)
        live = dict(self.entry, pane_name='Live name')
        status = Mock(return_value={'state': 'Idle'})
        sessions = Mock(return_value=[live])
        run = self.restart(status, sessions=sessions)
        self.assertTrue(self_close.pending('%12'))
        sessions.assert_not_called()
        status.assert_not_called()
        job, = self.jobs
        with patch.object(audit, 'record') as record:
            self.assertEqual(job(), 'closed')
        self.close.assert_called_once_with('%12', run, guard=ANY)
        self.assertTrue(all(call.args[0] is live for call in status.call_args_list))
        record.assert_called_once_with('tab.close', 'Closed tab Live name', actor=actor, pane='%12')
        self.assertEqual(self.records(), {})
        self.assertFalse(self_close.pending('%12'))

    def test_two_restarts_close_once(self):
        self.schedule()
        saved = self.records()
        for _ in range(2):
            run = self.restart()
            self.assertTrue(self_close.pending('%12'))
            self.assertEqual(self.records(), saved)
            self.close.assert_not_called()
        job, = self.jobs
        self.assertEqual(job(), 'closed')
        self.close.assert_called_once_with('%12', run, guard=ANY)
        self.assertEqual(self.records(), {})

    def test_changed_thread_after_restart_is_gone(self):
        self.schedule()
        self.restart(sessions=lambda: [dict(self.entry, thread='T2')])
        job, = self.jobs
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(job(), 'gone')
        self.assertIn('self close %12: the tab ended or changed first, left open', errors.getvalue())
        self.close.assert_not_called()
        self.assertEqual(self.records(), {})

    def test_expired_record_at_resume_starts_no_watch(self):
        self.schedule()
        self.clock.sleep(self_close.WAIT)
        with redirect_stderr(io.StringIO()) as errors:
            self.restart()
        self.assertIn('self close %12: the server was down past the wait, left open', errors.getvalue())
        self.assertEqual(self.jobs, [])
        self.assertEqual(self.records(), {})
        self.assertFalse(self_close.pending('%12'))
        self.close.assert_not_called()

    def test_waits_for_cold_discovery_and_status(self):
        self.schedule()
        entries = iter([[], [], [], [self.entry]])
        states = iter(['Unavailable', 'Unknown', 'Unavailable', 'Idle'])
        run = self.restart(lambda entry: {'state': next(states, 'Idle')}, sessions=lambda: next(entries, [self.entry]))
        job, = self.jobs
        self.assertEqual(job(), 'closed')
        self.assertGreaterEqual(self.clock.t, 6 + self_close.STEADY)
        self.close.assert_called_once_with('%12', run, guard=ANY)
        self.assertEqual(self.records(), {})

    def test_a_discovery_error_at_start_keeps_the_close(self):
        self.schedule()
        calls = iter([RuntimeError('tmux not ready'), RuntimeError('tmux not ready')])

        def sessions():
            failure = next(calls, None)
            if failure is not None:
                raise failure
            return [self.entry]

        run = self.restart(sessions=sessions)
        job, = self.jobs
        self.assertEqual(job(), 'closed')
        self.close.assert_called_once_with('%12', run, guard=ANY)
        self.assertEqual(self.records(), {})

    def test_invalid_store_starts_nothing(self):
        for content in ('not json', '[]', '{"%12": {"agent": "claude", "at": "bad"}}'):
            with self.subTest(content=content), redirect_stderr(io.StringIO()) as errors:
                self.file.write_text(content)
                self.restart()
                self.assertEqual(self.jobs, [])
                self.assertEqual(len(errors.getvalue().splitlines()), 1)

    def test_write_failure_leaves_no_pending_watch(self):
        with patch.object(self_close, '_write', side_effect=OSError('disk full')):
            with self.assertRaisesRegex(RuntimeError, r'Tether could not save the close for this tab\. Try again\.'):
                self.schedule()
        self.assertFalse(self_close.pending('%12'))
        self.assertEqual(self.jobs, [])

    def test_record_stays_until_watch_times_out(self):
        self.schedule(lambda entry: {'state': 'Working'})
        self.assertIn('%12', self.records())
        job, = self.jobs
        self.assertEqual(job(), 'timeout')
        self.close.assert_not_called()
        self.assertEqual(self.records(), {})

    def test_missing_pane_times_out_at_original_deadline(self):
        self.schedule()
        self.clock.sleep(self_close.WAIT - 2)
        self.restart(sessions=list)
        job, = self.jobs
        self.assertEqual(job(), 'timeout')
        self.assertEqual(self.clock.t, self_close.WAIT)
        self.close.assert_not_called()
        self.assertEqual(self.records(), {})

    def test_expiry_during_fresh_check_keeps_the_tab_open(self):
        self.schedule()

        def fresh(entry):
            self.clock.sleep(self_close.WAIT)
            return {'state': 'Idle'}

        self.restart(fresh=fresh)
        job, = self.jobs
        self.assertEqual(job(), 'timeout')
        self.close.assert_not_called()
        self.assertEqual(self.records(), {})

    def process(self, entry=None, started='500'):
        """The entry as discovery shows it: agent pid 77 with a start time, and that process alive at the kill."""
        self.entry = dict(entry or self.entry, owner_pid=77, process_start='500')
        import procinfo
        self.enterContext(patch.object(procinfo, 'start_ticks', side_effect=lambda pid: started))

    def test_a_replacement_pane_with_the_same_conversation_is_left_alone(self):
        # tmux gave a new pane the old id, and a new agent process reopened the same conversation.
        self.process()
        self.schedule()
        replacement = dict(self.entry, owner_pid=91, process_start='900')
        self.restart(sessions=lambda: [replacement])
        job, = self.jobs
        with redirect_stderr(io.StringIO()):
            self.assertEqual(job(), 'gone')
        self.close.assert_not_called()
        self.assertEqual(self.records(), {})

    def test_the_same_process_restarted_in_place_is_left_alone_without_a_restart_too(self):
        self.process()
        replacement = dict(self.entry, owner_pid=77, process_start='777')
        self.schedule(sessions=lambda: [replacement])
        job, = self.jobs
        with redirect_stderr(io.StringIO()):
            self.assertEqual(job(), 'gone')
        self.close.assert_not_called()

    def test_a_codex_placeholder_conversation_at_start_is_not_a_change(self):
        self.process(dict(self.entry, agent='codex'))
        self.schedule()
        placeholder = dict(self.entry, thread='pending-77-500', pending_conversation=True)
        entries = iter([[placeholder], [placeholder]])
        run = self.restart(sessions=lambda: next(entries, [self.entry]))
        job, = self.jobs
        self.assertEqual(job(), 'closed')
        self.close.assert_called_once_with('%12', run, guard=ANY)

    def test_a_placeholder_at_the_request_binds_to_the_same_process(self):
        self.process(dict(self.entry, agent='codex', thread='pending-77-500', pending_conversation=True))
        self.schedule(sessions=lambda: [dict(self.entry, thread='T9', pending_conversation=False)])
        job, = self.jobs
        self.assertEqual(job(), 'closed')

    def test_the_agent_ends_just_before_the_kill(self):
        self.process(started='501')  # start_ticks no longer matches: the pid belongs to another process now
        self.schedule()
        job, = self.jobs
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(job(), 'gone')
        self.close.assert_not_called()
        self.assertIn('left open', errors.getvalue())
        self.assertEqual(self.records(), {})

    def test_the_deadline_passes_while_undo_saves_its_checkpoint(self):
        import undo
        self.schedule()
        self.clock.sleep(self_close.WAIT - 10)
        real = undo.CloseJournal.save

        def slow_save(journal, *args, **kwargs):
            self.clock.sleep(20)
            return real(journal, *args, **kwargs)

        with patch.object(undo.CloseJournal, 'save', slow_save), redirect_stderr(io.StringIO()):
            job, = self.jobs
            self.assertEqual(job(), 'timeout')
        self.close.assert_not_called()

    def test_a_wall_clock_set_back_does_not_stretch_the_wait(self):
        offset = [0.0]
        self.clock.wall = lambda: 10000.0 + self.clock.t - offset[0]
        status = Mock(side_effect=lambda entry: offset.__setitem__(0, 60.0) or {'state': 'Working'})
        self.schedule(status)
        job, = self.jobs
        with redirect_stderr(io.StringIO()):
            self.assertEqual(job(), 'timeout')
        self.assertLessEqual(self.clock.t, self_close.WAIT + self_close.POLL)
        self.close.assert_not_called()

    def test_failed_watch_removes_the_record(self):
        self.schedule(Mock(side_effect=RuntimeError('status failed')))
        job, = self.jobs
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(job(), 'failed')
        self.assertIn('self close %12 failed: RuntimeError', errors.getvalue())
        self.assertEqual(self.records(), {})
        self.assertFalse(self_close.pending('%12'))


class CliTests(unittest.TestCase):
    def test_close_self(self):
        self.assertEqual(agent_tab_cli.arguments(['close', '--self']), {'action': 'close', 'self': True})

    def test_close_pane(self):
        self.assertEqual(agent_tab_cli.arguments(['close', '--pane', '%3']), {'action': 'close', 'pane': '%3'})

    def test_close_needs_one_target(self):
        for argv in (['close'], ['close', '--self', '--pane', '%3']):
            with self.subTest(argv=argv), self.assertRaises(ValueError):
                agent_tab_cli.arguments(argv)


if __name__ == '__main__':
    unittest.main()

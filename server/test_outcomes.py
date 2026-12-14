"""Tests for standing outcomes: store, watch integration, project context, HTTP API and CLI."""
import unittest_isolated  # noqa: F401
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import agent_outcome_cli as cli
import audit
import auth
import caller_pane
import groups
import outcomes
import outcomes_api
import paths
import projects
import server
import watches

PID = 'a1b2c3d4e5f6'
STACK_PID = 'b1b2c3d4e5f6'


class FakeChild:
    def __init__(self):
        self.lines = []
        self.dead = False

    def drain(self, directory):
        lines, self.lines = self.lines, []
        return lines

    def exited(self):
        return self.dead

    def close(self):
        return 1

    def error(self, code):
        return 'watch crashed'


class OutcomeStoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tether = self.root / 'tether'
        self.enterContext(patch.object(paths, 'TETHER', self.tether))
        self.enterContext(patch.object(audit, '_folder', return_value=self.root / 'audit'))
        self.store = outcomes.Store(self.tether)

    def test_crud_validation_and_project_context(self):
        # Reading for_project must never create the tether directory.
        self.assertEqual(self.store.for_project(PID), [])
        self.assertFalse(self.tether.exists())

        # Validation rejects bad inputs.
        for bad in (
            {'project': 'not-hex', 'title': 'T', 'goal': 'G'},
            {'project': PID, 'title': '', 'goal': 'G'},
            {'project': PID, 'title': 'A\nB', 'goal': 'G'},
            {'project': PID, 'title': 'T', 'goal': '   '},
            {'project': PID, 'title': 'T', 'goal': 'G', 'scope': 'global'},
            {'project': PID, 'title': 'T', 'goal': 'G', 'agent': 'other'},
            {'project': PID, 'title': 'T', 'goal': 'G', 'auto_wake': 'yes'},
        ):
            with self.subTest(bad=bad), self.assertRaises(outcomes.OutcomeError):
                self.store.add(bad, now=100)

        created = self.store.add({
            'project': PID,
            'scope': 'project',
            'title': 'Keep screens working',
            'goal': 'Capture fixtures and test writes when CLIs update.',
            'access': 'python3 scripts/agent_screen_watch.py status',
        }, now=100)
        self.assertEqual(created['id'], 'O1')
        self.assertEqual(created['status'], 'unknown')
        self.assertTrue(created['auto_wake'])

        edited = self.store.edit('O1', {'title': 'Agent screen updates', 'auto_wake': False}, now=110)
        self.assertEqual(edited['title'], 'Agent screen updates')
        self.assertFalse(edited['auto_wake'])

        reported = self.store.report('O1', 'holding', 'All 3 agents pass', now=120)
        self.assertEqual(reported['status'], 'holding')
        self.assertEqual(reported['status_summary'], 'All 3 agents pass')
        self.assertEqual(reported['last_check_at'], 120)

        broken = self.store.mark_broken('O1', 'agent-update agent=claude from=2.1.346 to=2.1.347', now=130)
        self.assertEqual(broken['status'], 'broken')
        self.assertEqual(broken['last_broken_at'], 130)
        self.assertIn('2.1.347', broken['status_summary'])

        # Project render and has_context pick up the standing outcome.
        self.assertTrue(projects.has_context(PID, self.root))
        prompt = projects.render(PID, home=self.root)
        self.assertIn('## Standing outcomes', prompt)
        self.assertIn('O1: Agent screen updates (broken)', prompt)
        self.assertIn('agent_screen_watch.py status', prompt)

        # Stack outcome renders under Stack outcomes too.
        self.store.add({
            'project': STACK_PID,
            'scope': 'stack',
            'title': 'Keep docs green',
            'goal': 'Links stay valid.',
        }, now=140)
        stack_prompt = projects.render(PID, home=self.root, group={'pid': STACK_PID, 'name': 'Docs'})
        self.assertIn('### Stack outcomes', stack_prompt)
        self.assertIn('O2: Keep docs green', stack_prompt)

        removed = self.store.remove('O1')
        self.assertEqual(removed['id'], 'O1')
        self.assertIsNone(self.store.get('O1'))


class OutcomeWatchIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'TETHER', self.root / 'tether'))
        self.enterContext(patch.object(paths, 'CACHE', self.root / 'cache'))
        self.enterContext(patch.object(audit, '_folder', return_value=self.root / 'audit'))
        self.outcome_store = outcomes.Store(self.root / 'tether')
        self.watch_store = watches.Store(self.root / 'cache' / 'watches')
        self.now = 1000
        self.tmux = '23:42'
        self.entry = dict(id='%12', agent='claude', thread='first', writable=True,
                          transcript='known.jsonl', tmux_session='$1')
        self.entries = [self.entry]
        self.state = 'Idle'
        self.submit = Mock()
        self.launch = Mock(side_effect=lambda *_: FakeChild())

    @contextmanager
    def tracked(self, entry, text, label, kind):
        yield text

    def make_runner(self, *, on_parked_wake=None):
        runner = watches.Runner(
            self.watch_store,
            entries=lambda: self.entries,
            fresh=lambda: self.entries,
            tmux_id=lambda: self.tmux,
            status=lambda _: {'state': self.state},
            fresh_status=lambda _: {'state': self.state},
            lock=threading.Lock(),
            submit_locked=self.submit,
            track=self.tracked,
            send_gap=6,
            clock=lambda: self.now,
            launch=self.launch,
            on_event=outcomes_api.on_watch_event(self.outcome_store),
            on_parked_wake=on_parked_wake,
        )
        self.addCleanup(runner.stop)
        return runner

    def test_outcome_watch_event_marks_broken_and_wakes_live_tab(self):
        outcome = self.outcome_store.add({
            'project': PID, 'title': 'Agent updates', 'goal': 'Test screens on update.',
        }, now=self.now)
        watch = self.watch_store.add(
            {'name': 'Agent updates', 'cmd': 'echo event', 'min_gap': 60},
            watches._owner(self.entry, self.tmux), str(self.root), self.now, outcome_id=outcome['id'])
        self.outcome_store.set_watch(outcome['id'], watch['id'], now=self.now)
        self.outcome_store.report(outcome['id'], 'holding', 'All good', now=self.now)

        runner = self.make_runner()
        self.assertTrue(runner.claim())
        runner.tick()
        child = runner.child[watch['id']][0]
        child.lines = ['agent-update agent=claude from=2.1.346 to=2.1.347']
        runner.tick()

        updated = self.outcome_store.get('O1')
        self.assertEqual(updated['status'], 'broken')
        self.assertIn('2.1.347', updated['status_summary'])
        self.submit.assert_called_once()
        prompt = self.submit.call_args.args[0]
        self.assertIn('[Tether watch W1 "Agent updates"] Outcome O1 broke: 1 new event(s).', prompt)
        self.assertIn('tether outcome show O1', prompt)
        self.assertIn('tether outcome report O1', prompt)
        self.assertTrue(watches.antigravity_prompt({'agent': 'antigravity'}, prompt))

    def test_parked_outcome_watch_spawns_and_adopts_new_tab(self):
        outcome = self.outcome_store.add({
            'project': PID, 'title': 'Agent updates', 'goal': 'Test screens on update.', 'auto_wake': True,
        }, now=self.now)
        watch = self.watch_store.add(
            {'name': 'Agent updates', 'cmd': 'echo event', 'min_gap': 60},
            watches._owner(self.entry, self.tmux), str(self.root), self.now, outcome_id=outcome['id'])
        self.outcome_store.set_watch(outcome['id'], watch['id'], now=self.now)

        spawned_calls = []

        def fake_parked_wake(snap, directory, lock):
            spawned_calls.append((snap['id'], snap['outcome_id']))
            return {'pane': '%99', 'tmux': self.tmux, 'agent': 'claude', 'thread': None}

        runner = self.make_runner(on_parked_wake=fake_parked_wake)
        self.assertTrue(runner.claim())
        runner.tick()
        child = runner.child[watch['id']][0]
        # Owner tab closes; watch becomes parked after PARK_AFTER seconds.
        self.entries = []
        runner.tick()
        self.now += watches.PARK_AFTER + 1
        child.lines = ['agent-update agent=codex from=0.177.3 to=0.178.0']
        runner.tick()

        self.assertEqual(spawned_calls, [('W1', 'O1')])
        reloaded = next(w for w in self.watch_store.list() if w['id'] == 'W1')
        self.assertEqual(reloaded['pane'], '%99')
        self.assertEqual(reloaded['delivered'], 1)
        self.assertEqual(reloaded['written'], 1)
        self.assertEqual(self.outcome_store.get('O1')['status'], 'broken')

    def test_parked_crash_carries_reason_and_detached_launch_and_adopt_race_guard(self):
        outcome = self.outcome_store.add({
            'project': PID, 'title': 'Agent updates', 'goal': 'Test screens.', 'auto_wake': True,
        }, now=self.now)
        watch = self.watch_store.add(
            {'name': 'Agent updates', 'cmd': 'echo event', 'min_gap': 60},
            watches._owner(self.entry, self.tmux), str(self.root), self.now, outcome_id=outcome['id'])
        self.outcome_store.set_watch(outcome['id'], watch['id'], now=self.now)

        # Force 5 crashes while parked with zero events.
        with self.watch_store.locked() as data:
            w = data['watches'][watch['id']]
            w.update(state='parked', missing_since=self.now - 100, failed=True, crash_alert=True, last_error='boom')
            self.watch_store.save(data)
        self.entries = []

        captured_prompts = []
        captured_detached = []

        def fake_start(anchor, request, folder, **kw):
            captured_prompts.append(request['message'])
            captured_detached.append(kw.get('detached'))
            return ('%88', 'O1 Agent updates')

        wake_cb = outcomes_api.on_parked_wake(
            store=self.outcome_store,
            entries=lambda: [self.entry],
            folder_of=lambda _: str(self.root),
            tmux_id=lambda: self.tmux,
            run=lambda *a, **k: SimpleNamespace(returncode=0, stdout=f'$1\t{PID}\t\n', stderr=''),
            clock=lambda: self.now,
        )
        with patch.object(outcomes_api.delegate, 'validate'), \
                patch.object(outcomes_api.delegate, 'start', side_effect=fake_start):
            runner = self.make_runner(on_parked_wake=wake_cb)
            self.assertTrue(runner.claim())
            runner.tick()

        self.assertEqual(captured_detached, [True])
        self.assertEqual(len(captured_prompts), 1)
        self.assertIn('stopped after 5 crashes. Last error: boom', captured_prompts[0])
        self.assertNotIn('0 new event(s)', captured_prompts[0])
        runner.stop()

        # Manual adopt racing with a parked wake must not be overwritten.
        watch2 = self.watch_store.add(
            {'name': 'Race watch', 'cmd': 'echo event', 'min_gap': 60},
            watches._owner(self.entry, self.tmux), str(self.root), self.now, outcome_id=None)
        outcome2 = self.outcome_store.add({'project': PID, 'title': 'Race', 'goal': 'Keep true.'}, now=self.now)
        self.watch_store.set_outcome(watch2['id'], outcome2['id'])
        self.outcome_store.set_watch(outcome2['id'], watch2['id'], now=self.now)
        with self.watch_store.locked() as data:
            w2 = data['watches'][watch2['id']]
            w2.update(state='parked', missing_since=self.now - 100, written=1, delivered=0)
            self.watch_store.save(data)

        def racing_wake(snap, directory, lock):
            # Simulate a manual adopt landing before wake updates store.
            self.watch_store.act({'id': watch2['id']}, 'adopt', {'pane': '%77', 'tmux': self.tmux, 'agent': 'claude', 'thread': None})
            return {'pane': '%99', 'tmux': self.tmux, 'agent': 'claude', 'thread': None}

        runner2 = self.make_runner(on_parked_wake=racing_wake)
        self.assertTrue(runner2.claim())
        runner2._wake_parked(watch2['id'])
        final_w2 = next(w for w in self.watch_store.list() if w['id'] == watch2['id'])
        self.assertEqual(final_w2['pane'], '%77')

    def test_recovered_fsynced_event_reconciles_holding_outcome_to_broken(self):
        outcome = self.outcome_store.add({
            'project': PID, 'title': 'Agent updates', 'goal': 'Test screens.',
        }, now=self.now)
        watch = self.watch_store.add(
            {'name': 'Agent updates', 'cmd': 'echo event', 'min_gap': 60},
            watches._owner(self.entry, self.tmux), str(self.root), self.now, outcome_id=outcome['id'])
        self.outcome_store.set_watch(outcome['id'], watch['id'], now=self.now)
        self.outcome_store.report(outcome['id'], 'holding', 'All good', now=self.now)

        # Simulate a persisted fsynced line in events.log recovered before watch launches.
        directory = self.watch_store.directory(watch['id'])
        (directory / 'events.log').write_bytes(b'agent-update agent=codex from=0.177.3 to=0.178.0\n')

        runner = self.make_runner()
        self.assertTrue(runner.claim())
        self.now += 5
        runner.tick()

        updated = self.outcome_store.get('O1')
        self.assertEqual(updated['status'], 'broken')
        self.assertIn('0.178.0', updated['status_summary'])

    def test_failed_mark_broken_is_retried_even_after_wake_advances_delivered(self):
        outcome = self.outcome_store.add({
            'project': PID, 'title': 'Agent updates', 'goal': 'Test screens.',
        }, now=self.now)
        watch = self.watch_store.add(
            {'name': 'Agent updates', 'cmd': 'echo event', 'min_gap': 60},
            watches._owner(self.entry, self.tmux), str(self.root), self.now, outcome_id=outcome['id'])
        self.outcome_store.set_watch(outcome['id'], watch['id'], now=self.now)
        self.outcome_store.report(outcome['id'], 'holding', 'All good', now=self.now)

        calls = {'n': 0}
        real_cb = outcomes_api.on_watch_event(self.outcome_store)

        def flaky_cb(*args):
            calls['n'] += 1
            if calls['n'] == 1:
                raise OSError('temporary disk error')
            return real_cb(*args)

        runner = watches.Runner(
            self.watch_store,
            entries=lambda: self.entries,
            fresh=lambda: self.entries,
            tmux_id=lambda: self.tmux,
            status=lambda _: {'state': self.state},
            fresh_status=lambda _: {'state': self.state},
            lock=threading.Lock(),
            submit_locked=self.submit,
            track=self.tracked,
            send_gap=6,
            clock=lambda: self.now,
            launch=self.launch,
            on_event=flaky_cb,
        )
        self.addCleanup(runner.stop)
        self.assertTrue(runner.claim())
        runner.tick()
        child = runner.child[watch['id']][0]
        child.lines = ['agent-update agent=claude from=2.1.346 to=2.1.347']
        runner.tick()
        # Tick 1: mark_broken failed, wake still delivered and advanced delivered == written.
        self.assertEqual(self.outcome_store.get('O1')['status'], 'holding')
        w_after_1 = next(w for w in self.watch_store.list() if w['id'] == 'W1')
        self.assertEqual((w_after_1['written'], w_after_1['delivered']), (1, 1))
        # Tick 2: pending reconciliation retries and succeeds even with delivered == written.
        runner.tick()
        self.assertEqual(self.outcome_store.get('O1')['status'], 'broken')
        self.assertIn('2.1.347', self.outcome_store.get('O1')['status_summary'])

    def test_retried_break_respects_event_time_against_newer_holding_report(self):
        outcome = self.outcome_store.add({
            'project': PID, 'title': 'Agent updates', 'goal': 'Test screens.',
        }, now=900)
        watch = self.watch_store.add(
            {'name': 'Agent updates', 'cmd': 'echo event', 'min_gap': 60},
            watches._owner(self.entry, self.tmux), str(self.root), 900, outcome_id=outcome['id'])
        self.outcome_store.set_watch(outcome['id'], watch['id'], now=900)
        self.outcome_store.report(outcome['id'], 'holding', 'All good', now=900)

        calls = {'n': 0}
        real_cb = outcomes_api.on_watch_event(self.outcome_store)

        def flaky_cb(*args):
            calls['n'] += 1
            if calls['n'] == 1:
                raise OSError('temporary disk error')
            return real_cb(*args)

        runner = watches.Runner(
            self.watch_store,
            entries=lambda: self.entries,
            fresh=lambda: self.entries,
            tmux_id=lambda: self.tmux,
            status=lambda _: {'state': self.state},
            fresh_status=lambda _: {'state': self.state},
            lock=threading.Lock(),
            submit_locked=self.submit,
            track=self.tracked,
            send_gap=6,
            clock=lambda: self.now,
            launch=self.launch,
            on_event=flaky_cb,
        )
        self.addCleanup(runner.stop)
        self.assertTrue(runner.claim())
        runner.tick()
        child = runner.child[watch['id']][0]
        child.lines = ['agent-update agent=claude from=2.1.346 to=2.1.347']
        runner.tick()
        # Newer Holding report arrives after the break event at t=1000, before retry at t=1015.
        self.now = 1010
        self.outcome_store.report('O1', 'holding', 'Fixed 2.1.347', now=self.now)
        self.now = 1015
        runner.tick()

        final = self.outcome_store.get('O1')
        self.assertEqual(final['status'], 'holding')
        self.assertEqual(final['status_summary'], 'Fixed 2.1.347')
        self.assertEqual(final['updated'], 1010)
        with self.watch_store.locked() as data:
            self.assertNotIn('outcome_pending', data['watches']['W1'])

    def test_retried_break_without_newer_report_does_not_move_updated_backward(self):
        outcome = self.outcome_store.add({
            'project': PID, 'title': 'Agent updates', 'goal': 'Test screens.',
        }, now=900)
        watch = self.watch_store.add(
            {'name': 'Agent updates', 'cmd': 'echo event', 'min_gap': 60},
            watches._owner(self.entry, self.tmux), str(self.root), 900, outcome_id=outcome['id'])
        self.outcome_store.set_watch(outcome['id'], watch['id'], now=900)
        self.outcome_store.report(outcome['id'], 'holding', 'All good', now=900)

        calls = {'n': 0}
        real_cb = outcomes_api.on_watch_event(self.outcome_store)

        def flaky_cb(*args):
            calls['n'] += 1
            if calls['n'] == 1:
                raise OSError('temporary disk error')
            return real_cb(*args)

        runner = watches.Runner(
            self.watch_store,
            entries=lambda: self.entries,
            fresh=lambda: self.entries,
            tmux_id=lambda: self.tmux,
            status=lambda _: {'state': self.state},
            fresh_status=lambda _: {'state': self.state},
            lock=threading.Lock(),
            submit_locked=self.submit,
            track=self.tracked,
            send_gap=6,
            clock=lambda: self.now,
            launch=self.launch,
            on_event=flaky_cb,
        )
        self.addCleanup(runner.stop)
        self.assertTrue(runner.claim())
        runner.tick()
        child = runner.child[watch['id']][0]
        child.lines = ['agent-update agent=claude from=2.1.346 to=2.1.347']
        runner.tick()
        # Outcome is edited at t=1005 before the break retry at t=1015.
        self.outcome_store.edit('O1', {'title': 'Agent screen updates'}, now=1005)
        self.now = 1015
        runner.tick()

        final = self.outcome_store.get('O1')
        self.assertEqual(final['status'], 'broken')
        self.assertEqual(final['last_broken_at'], 1000)
        self.assertGreaterEqual(final['updated'], 1015)

    def test_crash_alert_event_time_overrides_older_event_and_does_not_rebreak_newer_holding(self):
        outcome = self.outcome_store.add({
            'project': PID, 'title': 'Agent updates', 'goal': 'Test screens.',
        }, now=900)
        watch = self.watch_store.add(
            {'name': 'Agent updates', 'cmd': 'echo event', 'min_gap': 60},
            watches._owner(self.entry, self.tmux), str(self.root), 900, outcome_id=outcome['id'])
        self.outcome_store.set_watch(outcome['id'], watch['id'], now=900)
        # Watch had an old event at t=900, then outcome was reported holding at t=950.
        with self.watch_store.locked() as data:
            data['watches']['W1'].update(last_event_at=900, exits=[996, 997, 998, 999], restarts=4)
            self.watch_store.save(data)
        self.outcome_store.report('O1', 'holding', 'All good', now=950)

        runner = self.make_runner()
        self.assertTrue(runner.claim())
        runner.tick()
        child = runner.child[watch['id']][0]
        # 5th crash happens at t=1000 (> last_check_at 950).
        child.dead = True
        self.now = 1000
        runner.tick()
        broken = self.outcome_store.get('O1')
        self.assertEqual(broken['status'], 'broken')
        self.assertEqual(broken['last_broken_at'], 1000)

        # Agent reports holding at t=1010 while crash_alert is still set (not woken yet).
        self.outcome_store.report('O1', 'holding', 'Checked crash', now=1010)
        self.now = 1020
        runner.tick()
        after = self.outcome_store.get('O1')
        self.assertEqual(after['status'], 'holding')
        self.assertEqual(after['updated'], 1010)

    def test_older_undelivered_event_does_not_mask_newer_crash_alert(self):
        outcome = self.outcome_store.add({
            'project': PID, 'title': 'Agent updates', 'goal': 'Test screens.',
        }, now=850)
        watch = self.watch_store.add(
            {'name': 'Agent updates', 'cmd': 'echo event', 'min_gap': 60},
            watches._owner(self.entry, self.tmux), str(self.root), 850, outcome_id=outcome['id'])
        self.outcome_store.set_watch(outcome['id'], watch['id'], now=850)
        directory = self.watch_store.directory(watch['id'])
        (directory / 'events.log').write_bytes(b'old-event-900\n')
        with self.watch_store.locked() as data:
            data['watches']['W1'].update(
                written=1, delivered=0, size=len(b'old-event-900\n'),
                last_event_at=900, failed=True, crash_alert=True,
                exits=[976, 977, 978, 979, 980], restarts=5, last_error='boom',
            )
            self.watch_store.save(data)
        self.outcome_store.report('O1', 'holding', 'All good at 950', now=950)

        runner = self.make_runner()
        self.assertTrue(runner.claim())
        self.now = 990
        runner.tick()
        final = self.outcome_store.get('O1')
        self.assertEqual(final['status'], 'broken')
        self.assertEqual(final['last_broken_at'], 980)
        self.assertIn('5 crashes', final['status_summary'])

    def test_in_flight_callback_from_replaced_watch_does_not_mark_outcome_broken(self):
        outcome = self.outcome_store.add({
            'project': PID, 'title': 'Agent updates', 'goal': 'Test screens.',
        }, now=900)
        w1 = self.watch_store.add(
            {'name': 'Old watch', 'cmd': 'echo old', 'min_gap': 60},
            watches._owner(self.entry, self.tmux), str(self.root), 900, outcome_id=outcome['id'])
        self.outcome_store.set_watch(outcome['id'], w1['id'], now=900)
        self.outcome_store.report(outcome['id'], 'holding', 'Healthy', now=910)

        # Capture W1 snapshot before W1 is replaced by W2.
        stale_w1 = next(w for w in self.watch_store.list() if w['id'] == 'W1')
        w2 = self.watch_store.add(
            {'name': 'New watch', 'cmd': 'echo new', 'min_gap': 60},
            watches._owner(self.entry, self.tmux), str(self.root), 920, outcome_id=None)
        self.outcome_store.set_watch(outcome['id'], w2['id'], now=920)
        self.watch_store.link_outcome(w2['id'], outcome['id'], remove_old_id=w1['id'])

        # Fire the queued callback captured from W1 after replacement.
        cb = outcomes_api.on_watch_event(self.outcome_store)
        cb(stale_w1, ['late event from W1'], 930, False, 930)
        final = self.outcome_store.get('O1')
        self.assertEqual(final['status'], 'holding')
        self.assertEqual(final['status_summary'], 'Healthy')
        self.assertEqual(final['watch_id'], w2['id'])

    def test_new_watch_cannot_miss_first_break_before_linking(self):
        outcome = self.outcome_store.add({
            'project': PID, 'title': 'Agent updates', 'goal': 'Test screens.',
        }, now=self.now)
        # Matches outcomes_api: create uncommitted watch disabled+unlinked, then link+enable atomically.
        watch = self.watch_store.add(
            {'name': 'Agent updates', 'cmd': 'echo event', 'min_gap': 60},
            watches._owner(self.entry, self.tmux), str(self.root), self.now,
            outcome_id=None, enabled=False)
        self.outcome_store.set_watch(outcome['id'], watch['id'], now=self.now)

        runner = self.make_runner()
        self.assertTrue(runner.claim())
        # Runner tick before link_outcome must NOT launch or drain the disabled uncommitted watch.
        runner.tick()
        self.assertNotIn(watch['id'], runner.child)
        self.assertEqual(self.outcome_store.get('O1')['status'], 'unknown')

        # Atomically link and enable, then emit the first break.
        self.watch_store.link_outcome(watch['id'], outcome['id'],
                                      owner=watches._owner(self.entry, self.tmux), enable=True)
        runner.tick()
        child = runner.child[watch['id']][0]
        child.lines = ['first-break-line']
        runner.tick()
        final = self.outcome_store.get('O1')
        self.assertEqual(final['status'], 'broken')
        self.assertIn('first-break-line', final['status_summary'])
        w_row = next(w for w in self.watch_store.list() if w['id'] == watch['id'])
        self.assertEqual((w_row['written'], w_row['delivered']), (1, 1))


class OutcomeApiTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'TETHER', self.root / 'tether'))
        self.enterContext(patch.object(paths, 'CACHE', self.root / 'cache'))
        self.enterContext(patch.object(audit, '_folder', return_value=self.root / 'audit'))
        self.enterContext(patch.object(auth, 'session_value', return_value='credential'))
        self.enterContext(patch.object(auth, 'MODE', 'token'))
        self.enterContext(patch.object(auth, 'tailscale_signed_in', return_value=False))
        self.enterContext(patch.object(server, 'watch_tmux_id', return_value='7:8'))
        self.entry = dict(id='%3', agent='claude', thread='11111111-2222-4333-8444-555555555555',
                          cwd=str(self.root), tmux_session='$1', pane_name='Main')
        self.enterContext(patch.object(server, 'fresh_sessions', return_value=[self.entry]))
        self.enterContext(patch.object(server, 'current_sessions', return_value=[self.entry]))
        self.enterContext(patch.object(server, 'tab_folder', return_value=str(self.root)))
        self.verify = self.enterContext(patch.object(caller_pane, 'verify'))
        self.enterContext(patch.object(projects, 'session_project', return_value=(PID, 'Tether')))
        self.enterContext(patch.object(groups, 'group_of_pane', return_value=('$1', {'id': 'g12345678', 'name': 'Screens', 'project': STACK_PID})))
        self.enterContext(patch.object(groups, 'context', return_value=STACK_PID))

    def request(self, method, body=None, *, query='', cli=False, headers=None):
        handler = object.__new__(server.Handler)
        handler.path = outcomes.PATH + (f'?{query}' if query else '')
        handler.command = method
        handler.client_address = ('127.0.0.1', 4321)
        data = json.dumps(body).encode() if body is not None else b''
        handler.rfile = io.BytesIO(data)
        handler.headers = {'Cookie': f'{auth.COOKIE}=credential', 'Host': '127.0.0.1:7683',
                           'Origin': 'http://127.0.0.1:7683', 'X-Codex-Mobile': '1', 'Content-Length': str(len(data))}
        if cli:
            handler.headers.update({'X-Tether-Client': 'agent-cli', 'X-Tether-Pane': '%3', 'X-Tether-Hook': 'credential'})
        handler.headers.update(headers or {})
        handler.respond = Mock()
        (handler.do_POST if method == 'POST' else handler.do_GET)()
        return handler.respond.call_args.args

    def test_browser_security_boundary_and_crud(self):
        # Browser cannot set watch_cmd.
        status, _ = self.request('POST', {'action': 'add', 'project': PID, 'title': 'X', 'goal': 'Y', 'watch_cmd': 'id'})
        self.assertEqual(status, 403)
        # Missing auth / CSRF fails.
        self.assertEqual(self.request('GET', headers={'Cookie': ''})[0], 401)
        self.assertEqual(self.request('POST', {'action': 'add', 'project': PID, 'title': 'X', 'goal': 'Y'},
                                      headers={'X-Codex-Mobile': ''})[0], 403)
        # Browser creates outcome cleanly without watch_cmd.
        status, created = self.request('POST', {
            'action': 'add', 'project': PID, 'scope': 'project', 'title': 'Keep CI green',
            'goal': 'Fix red builds.', 'access': 'gh run list',
        })
        self.assertEqual(status, 200)
        self.assertEqual(created['id'], 'O1')
        self.assertIsNone(created['watch'])
        # GET lists by project.
        status, listed = self.request('GET', query=f'project={PID}')
        self.assertEqual(status, 200)
        self.assertEqual([row['id'] for row in listed['outcomes']], ['O1'])
        # Edit and remove work.
        status, edited = self.request('POST', {'action': 'edit', 'id': 'O1', 'title': 'CI green'})
        self.assertEqual((status, edited['title']), (200, 'CI green'))
        status, removed = self.request('POST', {'action': 'remove', 'id': 'O1'})
        self.assertEqual((status, removed['removed']), (200, True))

    def test_cli_add_with_watch_show_report_attach_and_remove(self):
        status, created = self.request('POST', {
            'action': 'add', 'scope': 'stack', 'title': 'Agent updates',
            'goal': 'Verify screens on CLI updates.', 'access': 'scripts/agent_screen_watch.py',
            'watch_cmd': 'echo event', 'cwd': str(self.root), 'min_gap': 120,
        }, cli=True)
        self.assertEqual(status, 200)
        self.assertEqual((created['id'], created['scope'], created['project']), ('O1', 'stack', STACK_PID))
        self.assertEqual(created['watch']['id'], 'W1')
        self.assertTrue(created['watch']['tab_alive'])
        self.assertEqual(created['watch']['pane_name'], 'Main')

        # Browser can toggle the linked watch on/off.
        status, off = self.request('POST', {'action': 'watch', 'id': 'O1', 'op': 'off'})
        self.assertEqual((status, off['watch']['state']), (200, 'off'))
        status, on = self.request('POST', {'action': 'watch', 'id': 'O1', 'op': 'on'})
        self.assertEqual((status, on['watch']['state']), (200, 'backoff'))

        # CLI report updates standing status.
        status, rep = self.request('POST', {'action': 'report', 'id': 'O1', 'status': 'holding', 'summary': 'Verified'}, cli=True)
        self.assertEqual((status, rep['status'], rep['status_summary']), (200, 'holding', 'Verified'))

        # CLI show returns watch logs.
        status, shown = self.request('POST', {'action': 'show', 'id': 'O1', 'n': 10}, cli=True)
        self.assertEqual(status, 200)
        self.assertIn('logs', shown)

        # CLI list returns caller's project & stack outcomes.
        status, listed = self.request('POST', {'action': 'list'}, cli=True)
        self.assertEqual((status, [row['id'] for row in listed['outcomes']]), (200, ['O1']))

        # Removing outcome removes linked watch by default.
        status, rem = self.request('POST', {'action': 'remove', 'id': 'O1'}, cli=True)
        self.assertEqual((status, rem['removed'], rem['watch_removed']), (200, True, True))
        self.assertEqual(watches.Store().list(), [])
        kinds = {entry['kind'] for entry in audit.query()['entries']}
        self.assertTrue({'outcome.add', 'outcome.report', 'outcome.remove'} <= kinds)

    def test_browser_start_tab_spawns_and_adopts_watch_and_rejects_stale_place(self):
        status, created = self.request('POST', {
            'action': 'add', 'scope': 'project', 'title': 'Agent updates',
            'goal': 'Verify screens.', 'watch_cmd': 'echo event', 'cwd': str(self.root),
        }, cli=True)
        self.assertEqual(status, 200)
        # Park W1 on a closed pane so Wake launches a fresh tab from anchor %3.
        with watches.Store().locked() as data:
            data['watches']['W1'].update(pane='%9', state='parked')
            watches.Store().save(data)
        # Stale session/stack destination is refused (409) without launching.
        with patch.object(outcomes_api, 'find_place', return_value=('$1', '')), \
                patch.object(outcomes_api.delegate, 'start') as start_mock:
            bad_status, _ = self.request('POST', {'action': 'start-tab', 'id': 'O1', 'session': '$99'})
            self.assertEqual(bad_status, 409)
            bad_stack, _ = self.request('POST', {'action': 'start-tab', 'id': 'O1', 'session': '$1', 'group': 'g99999999'})
            self.assertEqual(bad_stack, 409)
            start_mock.assert_not_called()

        # Recheck under lock catches a concurrent move before launch.
        with patch.object(outcomes_api, 'find_place', side_effect=[('$1', ''), ('$2', '')]), \
                patch.object(outcomes_api.delegate, 'start') as start_mock:
            moved_status, _ = self.request('POST', {'action': 'start-tab', 'id': 'O1', 'session': '$1'})
            self.assertEqual(moved_status, 409)
            start_mock.assert_not_called()

        # Matching destination holds SEND_LOCK continuously across launch and adopt, and invalidates session cache.
        lock_states = []
        orig_act = watches.Store.act

        def checking_start(*args, **kwargs):
            lock_states.append(('start', server.SEND_LOCK.locked()))
            return ('%44', 'O1 Agent updates')

        def checking_act(self_store, body, action, *args, **kwargs):
            if action == 'adopt':
                lock_states.append(('adopt', server.SEND_LOCK.locked()))
            return orig_act(self_store, body, action, *args, **kwargs)

        with patch.object(outcomes_api, 'find_place', return_value=('$1', '')), \
                patch.object(outcomes_api.delegate, 'validate'), \
                patch.object(outcomes_api.delegate, 'start', side_effect=checking_start) as start_mock, \
                patch.object(watches.Store, 'act', checking_act), \
                patch.object(outcomes_api.undo, 'record_tab_start'), \
                patch.object(server, 'forget_sessions') as forget_mock, \
                patch.object(outcomes_api.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout='', stderr='')):
            status, started = self.request('POST', {'action': 'start-tab', 'id': 'O1', 'session': '$1'})
        self.assertEqual(status, 201)
        self.assertEqual(started['pane'], '%44')
        self.assertEqual(lock_states, [('start', True), ('adopt', True)])
        self.assertFalse(server.SEND_LOCK.locked())
        start_mock.assert_called_once()
        forget_mock.assert_called_once()
        watch = watches.Store().list()[0]
        self.assertEqual(watch['pane'], '%44')
        self.assertEqual(outcomes.Store().get('O1')['status'], 'checking')

    def test_concurrent_attach_replacements_leave_only_one_watch_linked(self):
        status, o1 = self.request('POST', {
            'action': 'add', 'scope': 'project', 'title': 'First',
            'goal': 'Goal one.', 'watch_cmd': 'echo one', 'cwd': str(self.root),
        }, cli=True)
        self.assertEqual(status, 200)
        results = []

        def replace(cmd):
            results.append(self.request('POST', {
                'action': 'attach', 'id': o1['id'], 'watch_cmd': cmd, 'cwd': str(self.root),
            }, cli=True))

        t1 = threading.Thread(target=replace, args=('echo two',))
        t2 = threading.Thread(target=replace, args=('echo three',))
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)
        self.assertEqual([st for st, _ in results], [200, 200])
        final_o1 = outcomes.Store().get(o1['id'])
        linked = [w for w in watches.Store().list() if w.get('outcome_id') == o1['id']]
        self.assertEqual(len(linked), 1)
        self.assertEqual(linked[0]['id'], final_o1['watch_id'])

    def test_failed_replace_write_rolls_back_new_watch_leaving_single_owner(self):
        status, o1 = self.request('POST', {
            'action': 'add', 'scope': 'project', 'title': 'First',
            'goal': 'Goal one.', 'watch_cmd': 'echo one', 'cwd': str(self.root),
        }, cli=True)
        self.assertEqual((status, o1['watch']['id']), (200, 'W1'))

        # Inject a write failure in outcomes.Store.set_watch after W2 is saved to watches.json.
        with patch.object(outcomes.Store, 'set_watch', side_effect=OSError('disk full')):
            fail_status, _ = self.request('POST', {
                'action': 'attach', 'id': 'O1', 'watch_cmd': 'echo two', 'cwd': str(self.root),
            }, cli=True)
        self.assertEqual(fail_status, 500)
        # Immediately after the write failure, W2 must have been rolled back so only W1 claims O1.
        linked_after_fail = [w for w in watches.Store().list() if w.get('outcome_id') == 'O1']
        self.assertEqual([w['id'] for w in linked_after_fail], ['W1'])
        self.assertEqual(outcomes.Store().get('O1')['watch_id'], 'W1')

        # Retrying replacement succeeds and leaves only W3 claiming O1.
        retry_status, retried = self.request('POST', {
            'action': 'attach', 'id': 'O1', 'watch_cmd': 'echo three', 'cwd': str(self.root),
        }, cli=True)
        self.assertEqual(retry_status, 200)
        self.assertEqual(retried['watch']['id'], 'W3')
        linked_after_retry = [w for w in watches.Store().list() if w.get('outcome_id') == 'O1']
        self.assertEqual([w['id'] for w in linked_after_retry], ['W3'])

        # Second case: attach by watch_id rolls back link on write failure, and add rolls back created watch.
        standalone = watches.Store().add(
            {'name': 'Extra', 'cmd': 'echo extra', 'min_gap': 60},
            watches._owner(self.entry, '7:8'), str(self.root), 1000)
        with patch.object(outcomes.Store, 'set_watch', side_effect=OSError('disk full')):
            fail_link, _ = self.request('POST', {
                'action': 'attach', 'id': 'O1', 'watch_id': standalone['id'],
            }, cli=True)
        self.assertEqual(fail_link, 500)
        linked_after_id_fail = [w for w in watches.Store().list() if w.get('outcome_id') == 'O1']
        self.assertEqual([w['id'] for w in linked_after_id_fail], ['W3'])
        extra_row = next(w for w in watches.Store().list() if w['id'] == standalone['id'])
        self.assertIsNone(extra_row['outcome_id'])

        with patch.object(outcomes.Store, 'set_watch', side_effect=OSError('disk full')):
            fail_add, _ = self.request('POST', {
                'action': 'add', 'scope': 'project', 'title': 'Second',
                'goal': 'Goal two.', 'watch_cmd': 'echo second', 'cwd': str(self.root),
            }, cli=True)
        self.assertEqual(fail_add, 500)
        self.assertIsNone(outcomes.Store().get('O2'))
        self.assertEqual([w['id'] for w in watches.Store().list() if w.get('outcome_id') == 'O2'], [])

    def test_post_replace_sync_directory_failures_and_failed_attach_preserve_invariants(self):
        status, o1 = self.request('POST', {
            'action': 'add', 'scope': 'project', 'title': 'First',
            'goal': 'Goal one.', 'watch_cmd': 'echo one', 'cwd': str(self.root),
        }, cli=True)
        self.assertEqual((status, o1['watch']['id']), (200, 'W1'))

        def assert_consistent(oid):
            rec = outcomes.Store().get(oid)
            all_w = watches.Store().list()
            claiming = [w['id'] for w in all_w if w.get('outcome_id') == oid]
            if rec is None:
                self.assertEqual(claiming, [])
            else:
                wid = rec.get('watch_id')
                if wid is None:
                    self.assertEqual(claiming, [])
                else:
                    self.assertEqual(claiming, [wid])

        # 1a. Post-replace directory fsync failure on outcomes.json (one-shot and persistent).
        for persistent in (False, True):
            calls = {'n': 0}

            def fail_outcome_sync(_path):
                calls['n'] += 1
                if persistent or calls['n'] == 1:
                    raise OSError('fsync dir failed')

            with patch.object(outcomes, 'sync_directory', side_effect=fail_outcome_sync):
                st, _ = self.request('POST', {
                    'action': 'attach', 'id': 'O1', 'watch_cmd': f'echo p{int(persistent)}', 'cwd': str(self.root),
                }, cli=True)
            self.assertEqual(st, 500)
            assert_consistent('O1')

        # 1b. Post-replace directory fsync failure on watches.json during link_outcome.
        orig_watch_sync = watches.sync_directory
        watch_sync_calls = {'n': 0}

        def fail_second_watch_sync(path):
            watch_sync_calls['n'] += 1
            if watch_sync_calls['n'] == 2:
                raise OSError('fsync watch dir failed')
            return orig_watch_sync(path)

        with patch.object(watches, 'sync_directory', side_effect=fail_second_watch_sync):
            st, _ = self.request('POST', {
                'action': 'attach', 'id': 'O1', 'watch_cmd': 'echo after-watch-sync', 'cwd': str(self.root),
            }, cli=True)
        self.assertEqual(st, 500)
        assert_consistent('O1')

        # 1c. Post-replace directory fsync failure on add by watch_id never leaves watch linked to a deleted outcome.
        owned_w = watches.Store().add(
            {'name': 'Owned', 'cmd': 'echo owned', 'min_gap': 60},
            watches._owner(self.entry, '7:8'), str(self.root), 1000)
        add_sync = {'n': 0}

        def fail_first_watch_sync(path):
            add_sync['n'] += 1
            if add_sync['n'] == 1:
                raise OSError('fsync watch dir failed')
            return orig_watch_sync(path)

        with patch.object(watches, 'sync_directory', side_effect=fail_first_watch_sync):
            st, _ = self.request('POST', {
                'action': 'add', 'scope': 'project', 'title': 'Added',
                'goal': 'Goal.', 'watch_id': owned_w['id'],
            }, cli=True)
        self.assertEqual(st, 500)
        self.assertIsNone(outcomes.Store().get('O2'))
        reloaded_owned = next(w for w in watches.Store().list() if w['id'] == owned_w['id'])
        self.assertIsNone(reloaded_owned['outcome_id'])

        # 1d. Failed attach by watch_id (before replacement) must NOT move watch to caller's pane.
        other_entry = dict(self.entry, id='%9', pane_name='Other')
        foreign_w = watches.Store().add(
            {'name': 'Foreign', 'cmd': 'echo foreign', 'min_gap': 60},
            watches._owner(other_entry, '7:8'), str(self.root), 1000)
        with patch.object(outcomes.Store, 'set_watch', side_effect=OSError('disk full')):
            st, _ = self.request('POST', {
                'action': 'attach', 'id': 'O1', 'watch_id': foreign_w['id'],
            }, cli=True)
        self.assertEqual(st, 500)
        reloaded_foreign = next(w for w in watches.Store().list() if w['id'] == foreign_w['id'])
        self.assertEqual(reloaded_foreign['pane'], '%9')
        self.assertIsNone(reloaded_foreign['outcome_id'])
        assert_consistent('O1')

    def test_stale_wake_refuses_when_tmux_restarts_during_pane_scan(self):
        status, _ = self.request('POST', {
            'action': 'add', 'scope': 'project', 'title': 'Agent updates',
            'goal': 'Verify screens.', 'watch_cmd': 'echo event', 'cwd': str(self.root),
        }, cli=True)
        self.assertEqual(status, 200)
        # Simulate tmux restarting between tmux_id() before entries() and after entries(), reusing pane %3.
        tmux_ids = iter(['7:8', '7:8', '7:8', '9:1', '9:1'])
        with patch.object(server, 'watch_tmux_id', side_effect=lambda: next(tmux_ids)), \
                patch.object(outcomes_api, 'find_place', return_value=('$1', '')), \
                patch.object(outcomes_api.delegate, 'start') as start_mock:
            st, _ = self.request('POST', {'action': 'start-tab', 'id': 'O1', 'session': '$1'})
        self.assertEqual(st, 503)
        start_mock.assert_not_called()

    def test_rollback_never_deletes_unrelated_concurrent_outcome_or_watch(self):
        # 1a. Failed CLI add must not delete an outcome concurrently created by a browser request.
        orig_add = outcomes.Store.add

        def fail_after_concurrent_browser_add(self_store, body, now_val=None, **kw):
            orig_add(self_store, {'project': PID, 'scope': 'project', 'title': 'Browser O', 'goal': 'Stay'}, now=now_val)
            raise OSError('cli add failed before write')

        with patch.object(outcomes.Store, 'add', fail_after_concurrent_browser_add):
            st, _ = self.request('POST', {
                'action': 'add', 'scope': 'project', 'title': 'CLI O', 'goal': 'Fail',
            }, cli=True)
        self.assertEqual(st, 500)
        browser_o = outcomes.Store().get('O1')
        self.assertIsNotNone(browser_o)
        self.assertEqual(browser_o['title'], 'Browser O')

        # 1b. Failed attach must not delete an unrelated standalone watch registered concurrently.
        st, o1 = self.request('POST', {
            'action': 'attach', 'id': 'O1', 'watch_cmd': 'echo one', 'cwd': str(self.root),
        }, cli=True)
        self.assertEqual((st, o1['watch']['id']), (200, 'W1'))

        created_separate = {}

        def register_other_watch_then_fail(*args, **kwargs):
            w_other = watches.Store().add(
                {'name': 'Separate', 'cmd': 'echo separate', 'min_gap': 60},
                watches._owner(self.entry, '7:8'), str(self.root), 1000)
            created_separate['id'] = w_other['id']
            raise OSError('disk full on outcomes')

        with patch.object(outcomes.Store, 'set_watch', side_effect=register_other_watch_then_fail):
            fail_st, _ = self.request('POST', {
                'action': 'attach', 'id': 'O1', 'watch_cmd': 'echo two', 'cwd': str(self.root),
            }, cli=True)
        self.assertEqual(fail_st, 500)
        remaining_ids = {w['id'] for w in watches.Store().list()}
        self.assertIn('W1', remaining_ids)
        self.assertIn(created_separate['id'], remaining_ids)
        self.assertTrue((watches.Store().directory(created_separate['id']) / 'state').is_dir())
        # Only the failed attach's own uncommitted watch (W2) was removed.
        self.assertEqual(remaining_ids, {'W1', created_separate['id']})

    def test_failed_attach_rollback_preserves_newer_report_and_does_not_reap_old_watch(self):
        st, o1 = self.request('POST', {
            'action': 'add', 'scope': 'project', 'title': 'First',
            'goal': 'Goal.', 'watch_cmd': 'echo one', 'cwd': str(self.root),
        }, cli=True)
        self.assertEqual((st, o1['watch']['id']), (200, 'W1'))
        outcomes.Store().report('O1', 'holding', 'All good', now=1000)

        # Write a live proc.json for W1 so we can verify failed replacement does NOT reap W1.
        w1_proc = watches.Store().directory('W1') / 'proc.json'
        w1_proc.write_text(json.dumps({'pid': 999999, 'pgid': 999999, 'start': '1'}), encoding='utf-8')

        orig_save = watches.Store.save
        save_calls = {'n': 0}

        def report_then_fail_link_save(self_store, data):
            save_calls['n'] += 1
            if save_calls['n'] == 2:
                # Concurrent broken report lands right before link_outcome fails to save watches.json.
                outcomes.Store().report('O1', 'broken', 'Fresh failure', now=1050)
                raise OSError('watches write failed before replace')
            return orig_save(self_store, data)

        terminated = []
        with patch.object(watches.Store, 'save', report_then_fail_link_save), \
                patch.object(watches, '_terminate', side_effect=lambda recs: terminated.extend(recs)):
            fail_st, _ = self.request('POST', {
                'action': 'attach', 'id': 'O1', 'watch_cmd': 'echo two', 'cwd': str(self.root),
            }, cli=True)
        self.assertEqual(fail_st, 500)
        self.assertEqual(terminated, [])
        self.assertTrue(w1_proc.is_file())
        final_o1 = outcomes.Store().get('O1')
        self.assertEqual(final_o1['watch_id'], 'W1')
        self.assertEqual(final_o1['status'], 'broken')
        self.assertEqual(final_o1['status_summary'], 'Fresh failure')
        self.assertEqual([w['id'] for w in watches.Store().list() if w.get('outcome_id') == 'O1'], ['W1'])

    def test_stale_wake_reuses_live_watch_owner_pane_instead_of_launching_second_tab(self):
        status, o1 = self.request('POST', {
            'action': 'add', 'scope': 'project', 'title': 'Agent updates',
            'goal': 'Verify screens.', 'watch_cmd': 'echo event', 'cwd': str(self.root),
        }, cli=True)
        self.assertEqual(status, 200)
        # Simulate automatic wake having adopted a newly launched live pane %99.
        watches.Store().act({'id': 'W1'}, 'adopt',
                            {'pane': '%99', 'tmux': '7:8', 'agent': 'claude', 'thread': None})
        adopted = dict(id='%99', agent='claude', thread='22222222-2222-4333-8444-555555555555',
                       cwd=str(self.root), tmux_session='$1', pane_name='O1 Agent updates')

        with patch.object(server, 'fresh_sessions', return_value=[self.entry, adopted]), \
                patch.object(outcomes_api, 'find_place', return_value=('$1', '')), \
                patch.object(outcomes_api.delegate, 'validate'), \
                patch.object(outcomes_api.delegate, 'start') as start_mock, \
                patch.object(outcomes_api.undo, 'record_tab_start') as undo_mock:
            wake_status, body = self.request('POST', {'action': 'start-tab', 'id': 'O1', 'session': '$1'})
        self.assertEqual(wake_status, 200)
        self.assertEqual(body['pane'], '%99')
        self.assertTrue(body.get('reused'))
        start_mock.assert_not_called()
        undo_mock.assert_not_called()
        self.assertEqual(watches.Store().list()[0]['pane'], '%99')

        # Second case: freshly launched pane still booting as agent='shell' is also reused.
        booting = dict(id='%99', agent='shell', cwd=str(self.root), tmux_session='$1', pane_name='O1 Agent updates')
        with patch.object(server, 'fresh_sessions', return_value=[self.entry, booting]), \
                patch.object(outcomes_api, 'find_place', return_value=('$1', '')), \
                patch.object(outcomes_api.delegate, 'start') as start_mock:
            boot_status, boot_body = self.request('POST', {'action': 'start-tab', 'id': 'O1', 'session': '$1'})
        self.assertEqual(boot_status, 200)
        self.assertEqual(boot_body['pane'], '%99')
        self.assertTrue(boot_body.get('reused'))
        start_mock.assert_not_called()

        # Third case: sleeping owner pane is NOT treated as live; Wake launches a fresh pane.
        sleeping = dict(adopted, sleeping={'saved': True})
        with patch.object(server, 'fresh_sessions', return_value=[self.entry, sleeping]), \
                patch.object(outcomes_api, 'find_place', return_value=('$1', '')), \
                patch.object(outcomes_api.delegate, 'validate'), \
                patch.object(outcomes_api.delegate, 'start', return_value=('%105', 'O1 Agent updates')) as start_mock, \
                patch.object(outcomes_api.undo, 'record_tab_start'), \
                patch.object(outcomes_api.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout='', stderr='')):
            sleep_status, sleep_body = self.request('POST', {'action': 'start-tab', 'id': 'O1', 'session': '$1'})
        self.assertEqual(sleep_status, 201)
        self.assertEqual(sleep_body['pane'], '%105')
        start_mock.assert_called_once()
        self.assertEqual(watches.Store().list()[0]['pane'], '%105')

    def test_single_watch_owner_across_add_attach_and_remove(self):
        status, o1 = self.request('POST', {
            'action': 'add', 'scope': 'project', 'title': 'First',
            'goal': 'Goal one.', 'watch_cmd': 'echo one', 'cwd': str(self.root),
        }, cli=True)
        self.assertEqual(status, 200)
        self.assertEqual(o1['watch']['id'], 'W1')

        # Second outcome cannot claim W1 on add.
        status, _ = self.request('POST', {
            'action': 'add', 'scope': 'project', 'title': 'Second',
            'goal': 'Goal two.', 'watch_id': 'W1',
        }, cli=True)
        self.assertEqual(status, 409)

        # Second outcome created cleanly cannot attach W1 either.
        status, o2 = self.request('POST', {
            'action': 'add', 'scope': 'project', 'title': 'Second', 'goal': 'Goal two.',
        }, cli=True)
        self.assertEqual(status, 200)
        status, _ = self.request('POST', {'action': 'attach', 'id': o2['id'], 'watch_id': 'W1'}, cli=True)
        self.assertEqual(status, 409)
        self.assertEqual(watches.Store().list()[0]['outcome_id'], o1['id'])

        # Removing O2 never touches O1's watch even if O2's record had stale watch_id.
        with outcomes.Store().locked() as data:
            data['outcomes'][o2['id']]['watch_id'] = 'W1'
            outcomes.Store().save(data)
        status, rem = self.request('POST', {'action': 'remove', 'id': o2['id']}, cli=True)
        self.assertEqual((status, rem['removed'], rem['watch_removed']), (200, True, False))
        self.assertEqual(len(watches.Store().list()), 1)
        self.assertEqual(watches.Store().list()[0]['outcome_id'], o1['id'])

    def test_cli_client_formatting_and_exit_codes(self):
        opener = Mock()
        opener.open.return_value = io.StringIO(json.dumps({
            'outcomes': [{'id': 'O1', 'status': 'holding', 'title': 'Screens', 'scope': 'project',
                          'status_summary': 'ok', 'watch': {'id': 'W1', 'state': 'running'}}]
        }))
        with patch.dict(os.environ, {'TMUX_PANE': '%3'}), \
                patch.object(cli.agent_tab_cli, 'connection', return_value=(opener, 'req')), \
                redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            code = cli.main(['list'])
        self.assertEqual(code, 0)
        self.assertIn('O1 [holding] Screens (project, watch W1 (running)) — ok', out.getvalue())


if __name__ == '__main__':
    unittest.main()

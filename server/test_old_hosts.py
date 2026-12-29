import unittest_isolated  # noqa: F401
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

import agy_acp
import held_messages
import old_hosts
import pane_transition
import paths
import restart_tab

ENTRY = {'id': '%42', 'agent': 'claude', 'agent_channel': 'acp', 'acp_instance': '9' * 32,
         'thread': '11111111-2222-3333-4444-555555555555'}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class UpgradeTests(unittest.TestCase):
    """B1944: a direct tab on a host that cannot queue gets a new host once it is quiet."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(mock.patch.object(paths, 'acp_runtime', return_value=Path(tmp.name)))
        self.snap = {'instance': '9' * 32, 'session_id': ENTRY['thread'], 'state': 'idle', 'turn': None,
                     'pending': [], 'tasks': [], 'seq': 7}
        self.enterContext(mock.patch.object(agy_acp, '_require_session', side_effect=lambda *a, **k: (None, dict(self.snap))))
        self.clock, self.draft, self.entries = Clock(), '', [dict(ENTRY)]
        self.updates, self.lease_during = [], []
        self.watcher = old_hosts.Watcher(entries=lambda: self.entries, lock=threading.Lock(), draft=lambda e: self.draft,
                                         changed=lambda: None, clock=self.clock, update=self.update)

    def update(self, entry, entries, **_kw):
        self.lease_during.append(pane_transition.reason(entry['id']))
        self.updates.append(entry['id'])
        return {'started': True}

    def scan_after(self, seconds):
        self.clock.now += seconds
        self.watcher.upgrade()

    def test_a_quiet_idle_old_host_is_updated_under_a_lease_once(self):
        self.scan_after(0)
        self.scan_after(59)
        self.assertEqual(self.updates, [])
        self.scan_after(2)
        self.assertEqual(self.updates, ['%42'])
        self.assertEqual(self.lease_during, [old_hosts.UPDATING])  # no send to the tab while it changes
        self.assertIsNone(pane_transition.reason('%42'))
        self.scan_after(61)
        self.scan_after(61)
        self.assertEqual(self.updates, ['%42'])  # a host that is still old waits for the back-off

    def test_any_change_or_work_starts_the_quiet_minute_again(self):
        self.scan_after(0)
        for change in ({'seq': 8}, {'state': 'working'}, {'turn': {'token': 't'}}, {'tasks': [{'id': 'b'}]},
                       {'pending': [{'id': 'p'}]}):
            self.snap.update(change)
            self.scan_after(40)
            self.snap.update({'seq': self.snap['seq'], 'state': 'idle', 'turn': None, 'tasks': [], 'pending': []})
            self.scan_after(40)
        self.assertEqual(self.updates, [])
        self.scan_after(61)
        self.assertEqual(self.updates, ['%42'])

    def test_no_update_with_a_draft_a_kept_message_a_new_host_or_another_agent(self):
        cases = [('draft', lambda: setattr(self, 'draft', 'half a message')),
                 ('kept', lambda: held_messages.add('%42', '9' * 32, ENTRY['thread'], 'one')),
                 ('new host', lambda: self.snap.update(queue=[])),
                 ('antigravity', lambda: self.entries.__setitem__(0, dict(ENTRY, agent='antigravity'))),
                 ('terminal', lambda: self.entries.__setitem__(0, dict(ENTRY, agent_channel=None))),
                 ('asleep', lambda: self.entries.__setitem__(0, dict(ENTRY, sleeping={'thread': ENTRY['thread']})))]
        for name, setup in cases:
            with self.subTest(name):
                held_messages._CACHE.clear()
                held_messages.take('%42', session=ENTRY['thread'])
                for ident in [e['id'] for e in held_messages.entries('%42')]:
                    held_messages.remove('%42', ident)
                self.draft, self.entries = '', [dict(ENTRY)]
                self.snap.pop('queue', None)
                self.watcher = old_hosts.Watcher(entries=lambda: self.entries, lock=threading.Lock(),
                                                 draft=lambda e: self.draft, changed=lambda: None, clock=self.clock,
                                                 update=self.update)
                setup()
                self.scan_after(0)
                self.scan_after(61)
                self.assertEqual(self.updates, [])

    def test_a_refused_update_is_logged_and_tried_again_later(self):
        refusals = []

        def refuse(entry, entries, **_kw):
            refusals.append(entry['id'])
            raise restart_tab.Refused(409, 'Wait until the agent finishes its turn.')

        self.watcher._update = refuse
        self.scan_after(0)
        self.scan_after(61)
        self.scan_after(61)
        self.assertEqual(refusals, ['%42'])
        self.assertIsNone(pane_transition.reason('%42'))
        self.scan_after(old_hosts.BACKOFF)
        self.scan_after(61)
        self.assertEqual(refusals, ['%42', '%42'])

    def test_a_change_while_it_waits_for_the_lock_stops_the_update(self):
        test = self

        class Lock:  # the change comes in while the watcher waits for the send lock
            change = None

            def __enter__(self):
                change, Lock.change = Lock.change, None
                if change:
                    change()

            def __exit__(self, *_):
                return False

        cases = [('draft', lambda: setattr(test, 'draft', 'half')),
                 ('kept', lambda: held_messages.add('%42', '9' * 32, ENTRY['thread'], 'one')),
                 ('short turn', lambda: test.snap.update(seq=8)),
                 ('turn', lambda: test.snap.update(state='working')),
                 ('question', lambda: test.snap.update(pending=[{'id': 'p'}])),
                 ('new host', lambda: test.snap.update(instance='a' * 32)),
                 ('tab gone', lambda: test.entries.clear())]
        for name, change in cases:
            with self.subTest(name):
                for ident in [e['id'] for e in held_messages.entries('%42')]:
                    held_messages.remove('%42', ident)
                self.draft, self.entries[:] = '', [dict(ENTRY)]
                self.snap.update(seq=7, state='idle', pending=[], instance='9' * 32)
                self.watcher = old_hosts.Watcher(entries=lambda: self.entries, lock=Lock(), draft=lambda e: self.draft,
                                                 changed=lambda: None, clock=self.clock, update=self.update)
                self.scan_after(0)
                self.scan_after(30)
                Lock.change = change
                self.scan_after(31)
                self.assertEqual(self.updates, [])
                self.assertIsNone(pane_transition.reason('%42'))

    def test_the_update_reads_the_tabs_without_the_send_lock(self):
        # B1796: a scan of every tab can take seconds, and every chat send waits for that lock.
        lock, reasons = threading.Lock(), []

        def scan():
            self.assertFalse(lock.locked())
            reasons.append(pane_transition.reason('%42'))
            return self.entries
        self.watcher = old_hosts.Watcher(entries=scan, lock=lock, draft=lambda e: '', changed=lambda: None,
                                         clock=self.clock, update=self.update)
        self.scan_after(0)
        self.scan_after(61)
        self.assertEqual(self.updates, ['%42'])
        self.assertEqual(reasons, [None, None, old_hosts.UPDATING])  # the last scan runs under the lease

    def test_an_error_in_the_last_read_ends_the_lease(self):
        def scan():
            if pane_transition.reason('%42') is not None:
                raise subprocess.TimeoutExpired('tmux', 5)
            return self.entries
        self.watcher = old_hosts.Watcher(entries=scan, lock=threading.Lock(), draft=lambda e: '', changed=lambda: None,
                                         clock=self.clock, update=self.update)
        self.scan_after(0)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.scan_after(61)
        self.assertEqual(self.updates, [])
        self.assertIsNone(pane_transition.reason('%42'))

    def test_an_unreadable_queue_file_stops_the_update(self):
        (paths.acp_runtime() / 'tether-held.json').write_text('{not json')
        self.scan_after(0)
        with self.assertRaises(RuntimeError):
            self.scan_after(61)
        self.assertEqual(self.updates, [])

    def test_a_pane_that_changes_already_is_left_alone(self):
        lease = pane_transition.claim('%42', pane_transition.WAKING, 600)
        self.addCleanup(lease.release)
        self.scan_after(0)
        self.scan_after(61)
        self.assertEqual(self.updates, [])


class DeliverTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(mock.patch.object(paths, 'acp_runtime', return_value=Path(tmp.name)))
        self.entries = [dict(ENTRY)]
        self.sent = self.enterContext(mock.patch.object(agy_acp, 'deliver_held', return_value='sent'))
        self.watcher = old_hosts.Watcher(entries=lambda: self.entries, lock=threading.Lock(), draft=lambda e: '',
                                         changed=lambda: None)
        held_messages.add('%42', '9' * 32, ENTRY['thread'], 'one')

    def test_a_kept_message_is_delivered_outside_a_pane_change(self):
        lease = pane_transition.claim('%42', old_hosts.UPDATING, 600)
        self.watcher.deliver()
        self.sent.assert_not_called()
        lease.release()
        self.watcher.deliver()
        self.sent.assert_called_once()

    def test_a_closed_or_moved_tab_holds_its_messages(self):
        self.entries = []
        for _ in range(old_hosts.MISSING - 1):
            self.watcher.deliver()
        self.assertEqual(held_messages.waiting_panes(), ['%42'])
        self.watcher.deliver()
        self.assertEqual(held_messages.waiting_panes(), [])
        held_messages.update('%42', held_messages.entries('%42')[0]['id'], held=False)
        self.entries = [dict(ENTRY, agent_channel=None)]
        self.watcher.deliver()
        self.assertEqual(held_messages.waiting_panes(), [])
        self.sent.assert_not_called()


class UpdateHostTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.enterContext(mock.patch.object(restart_tab.sleep_state, 'check_thread_owner',
                                            side_effect=lambda *a, **k: self.calls.append('owner')))
        self.enterContext(mock.patch.object(restart_tab, '_require_idle',
                                            side_effect=lambda entry, run, action: self.calls.append(('idle', action))))
        self.enterContext(mock.patch.object(restart_tab, '_restart_direct',
                                            side_effect=lambda entry, run, sleep, why: self.calls.append(('restart', why))
                                            or {'started': True}))

    def test_it_restarts_with_the_restart_checks(self):
        self.assertEqual(restart_tab.update_host(dict(ENTRY), [dict(ENTRY)]), {'started': True})
        self.assertEqual(self.calls, ['owner', ('idle', 'restart'), ('restart', ' to update its direct connection')])

    def test_it_refuses_tabs_it_cannot_update(self):
        for change in ({'agent_channel': None}, {'agent': 'antigravity'}, {'friday_think': True}, {'friday_ask': True},
                       {'friday_draft': 'x'}, {'pending_conversation': True}, {'thread': None},
                       {'sleeping': {'thread': ENTRY['thread']}}):
            # The tab's newer row decides: the one that chose the tab may predate the change.
            chosen = dict(ENTRY, thread=change.get('thread', ENTRY['thread']))
            with self.subTest(change), self.assertRaisesRegex(restart_tab.Refused, 'cannot update'):
                restart_tab.update_host(chosen, [dict(ENTRY, **change)])
        self.assertEqual(self.calls, [])


class HeldMessagesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(mock.patch.object(paths, 'acp_runtime', return_value=Path(tmp.name)))

    def test_a_read_error_keeps_the_saved_messages(self):
        held_messages.add('%42', '9' * 32, ENTRY['thread'], 'one')
        held_messages.add('%7', '9' * 32, ENTRY['thread'], 'other tab')
        path = paths.acp_runtime() / 'tether-held.json'
        saved = path.read_text()
        held_messages._CACHE.clear()
        with mock.patch.object(Path, 'read_text', side_effect=OSError('busy')):
            for call in (lambda: held_messages.entries('%42'), held_messages.waiting_panes,
                         lambda: held_messages.add('%42', '9' * 32, ENTRY['thread'], 'two'),
                         lambda: held_messages.hold_all('%42'),
                         lambda: held_messages.take('%42', session=ENTRY['thread'])):
                with self.assertRaises(RuntimeError):
                    call()
        self.assertEqual(path.read_text(), saved)
        self.assertEqual([e['text'] for e in held_messages.entries('%42')], ['one'])
        self.assertEqual(sorted(held_messages.waiting_panes()), ['%42', '%7'])


class UpdateHostOwnerTests(unittest.TestCase):
    def test_the_owner_check_knows_the_tab_by_its_row_in_a_newer_list(self):
        self.enterContext(mock.patch.object(restart_tab.sleep_state, '_resume_panes', return_value=[]))
        self.enterContext(mock.patch.object(restart_tab, '_require_idle'))
        restart = self.enterContext(mock.patch.object(restart_tab, '_restart_direct', return_value={'started': True}))
        row = dict(ENTRY, verified_thread=ENTRY['thread'])
        with mock.patch('helper_tabs.verified_thread', side_effect=lambda e: e.get('thread')):
            restart_tab.update_host(dict(row), [row])
            self.assertIs(restart.call_args.args[0], row)
            for changed in ({'acp_instance': 'a' * 32}, {'thread': '99999999-2222-3333-4444-555555555555'}):
                with self.subTest(changed), self.assertRaisesRegex(restart_tab.Refused, 'changed'):
                    restart_tab.update_host(dict(row), [dict(row, **changed)])


if __name__ == '__main__':
    unittest.main()

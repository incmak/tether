import unittest_isolated  # noqa: F401
from pathlib import Path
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
            with self.subTest(change), self.assertRaises(restart_tab.Refused):
                restart_tab.update_host(dict(ENTRY, **change), [])
        self.assertEqual(self.calls, [])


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

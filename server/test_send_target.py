import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)

import unittest
from unittest import mock

import server

LISTED = {'id': '%7', 'agent': 'claude', 'thread': 'chat', 'pane_start': 5, 'label': 'work:1.0',
          'pane_name': '', 'agent_name': 'Named', 'agent_named_at': 3}
FOUND = dict(LISTED, label='work', pane_name='old name', agent_name='', owner_pid=42)


class SendTargetTest(unittest.TestCase):
    def target(self, listed=LISTED, found=FOUND, thread='chat', cache=(0.0, [])):
        """(the pane send_target returns, how many full lookups it made)"""
        read = mock.Mock(side_effect=[found] if isinstance(found, Exception) else None,
                         return_value=[found] if isinstance(found, dict) else [])
        with mock.patch.object(server, 'SESSIONS_LATEST', [1, [listed] if listed else []]), \
                mock.patch.object(server, 'SESSIONS_CACHE', list(cache)), \
                mock.patch.object(server, 'discover', read), mock.patch.object(server, 'settings', return_value={}), \
                mock.patch.object(server, 'choose', return_value={'agent': 'claude', 'thread': thread}) as choose:
            return server.send_target('%7', thread), choose.call_count

    def test_one_pane_read_answers_with_its_own_names_and_the_label_of_the_list(self):
        config, full = self.target()  # the list can be older than a rename in the agent or in Tether
        self.assertEqual(full, 0)
        self.assertEqual(config, dict(FOUND, label='work:1.0'))

    def test_a_list_under_one_second_old_answers_with_no_read(self):
        with mock.patch.object(server.time, 'monotonic', return_value=100.0):
            self.assertEqual(self.target(found=OSError('no read'), cache=(99.5, [LISTED])), (LISTED, 0))
            self.assertEqual(self.target(cache=(98.0, [LISTED]))[0]['owner_pid'], 42)

    def test_a_new_conversation_keeps_its_own_names(self):
        config, full = self.target(found=dict(FOUND, thread='new'), thread='new')
        self.assertEqual((full, config), (0, dict(FOUND, thread='new', label='work:1.0')))

    def test_a_name_given_after_the_list_was_read_is_kept(self):
        config, full = self.target(found=dict(FOUND, agent_name='Just named', agent_named_at=9))
        self.assertEqual((full, config['agent_name'], config['label']), (0, 'Just named', 'work:1.0'))

    def test_reread_tabs_reads_only_the_named_panes(self):
        other = dict(LISTED, id='%8')
        read = dict(LISTED, thread='new')
        locked = server.LOCKED_ENTRIES.set(['kept'])
        panel = server.PANEL_WRITE.set(('stack', {}))
        self.addCleanup(server.LOCKED_ENTRIES.reset, locked)
        self.addCleanup(server.PANEL_WRITE.reset, panel)

        opened = dict(LISTED, id='%9')

        def target(pane, thread, *, cached):
            self.assertIn((pane, thread, cached), [('%7', 'chat', False), ('%9', None, False)])
            self.assertIsNone(server.PANEL_WRITE.get())
            self.assertIsNone(server.LOCKED_ENTRIES.get())
            return read if pane == '%7' else opened
        self.enterContext(mock.patch.object(server, '_pane_gone', side_effect=lambda pane: pane == '%99'))
        with mock.patch.object(server, 'send_target', side_effect=target) as reads:
            # A tab that opened after the list joins it. An ended tab and a bad id start no scan of every tab.
            self.assertEqual(server.reread_tabs([LISTED, other], ['%7', '%7', '%99', '%9', None, 'x']), [read, other, opened])
            self.assertEqual(reads.call_count, 2)
        with mock.patch.object(server, 'send_target', side_effect=ValueError('ended')):
            self.assertEqual(server.reread_tabs([LISTED, other], ['%7']), [other])
        self.assertEqual((server.LOCKED_ENTRIES.get(), server.PANEL_WRITE.get()), (['kept'], ('stack', {})))

    def test_only_an_empty_answer_from_tmux_means_that_a_pane_is_gone(self):
        for code, out, gone in ((0, '\n', True), (0, '%7\n', False), (1, '', False)):
            with self.subTest(code=code, out=out), \
                    mock.patch.object(server.subprocess, 'run', return_value=mock.Mock(returncode=code, stdout=out)):
                self.assertIs(server._pane_gone('%7'), gone)

    def test_an_uncached_read_does_not_trust_a_new_list(self):
        with mock.patch.object(server, 'SESSIONS_LATEST', [1, [LISTED]]), \
                mock.patch.object(server, 'SESSIONS_CACHE', [100.0, [LISTED]]), \
                mock.patch.object(server.time, 'monotonic', return_value=100.1), \
                mock.patch.object(server, 'settings', return_value={}), \
                mock.patch.object(server, 'discover', return_value=[FOUND]) as read, \
                mock.patch.object(server, 'choose', return_value=dict(LISTED, thread='new')) as choose:
            self.assertEqual(server.send_target('%7', 'chat', cached=False)['owner_pid'], 42)
            read.return_value = []
            self.assertEqual(server.send_target('%7', 'chat', cached=False)['thread'], 'new')
            choose.assert_called_once_with('%7', allow_stale=False, refresh=True)

    def test_anything_unproven_takes_the_full_scan(self):
        codex = dict(LISTED, agent='codex')
        proven = dict(FOUND, agent='codex', codex_binding='title')
        cases = {
            'new pane': {'listed': None},
            'shell': {'listed': dict(LISTED, agent='shell')},
            'sleeping': {'listed': dict(LISTED, sleeping=True)},
            'gone': {'found': None},
            'read failed': {'found': OSError('tmux')},
            'pane reused': {'found': dict(FOUND, pane_start=6)},
            'agent changed': {'found': dict(FOUND, agent='antigravity')},
            'other chat': {'found': dict(FOUND, thread='new')},
            'codex guess': {'listed': codex, 'found': dict(proven, codex_binding='guess')},
            'codex unresolved': {'listed': codex, 'found': dict(proven, codex_unresolved=True)},
            'codex list disagrees': {'listed': dict(codex, thread='other'), 'found': proven},
        }
        for name, case in cases.items():
            with self.subTest(name):
                self.assertEqual(self.target(**case)[1], 1)
        self.assertEqual(self.target(listed=codex, found=proven)[1], 0)


if __name__ == '__main__':
    unittest.main()

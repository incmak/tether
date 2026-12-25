import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)

import unittest
from unittest import mock

import server

LISTED = {'id': '%7', 'agent': 'claude', 'thread': 'chat', 'pane_start': 5, 'label': 'work:1.0',
          'pane_name': '', 'agent_name': 'Named', 'agent_named_at': 3}
FOUND = dict(LISTED, label='work', pane_name='old name', agent_name='', owner_pid=42)


class SendTargetTest(unittest.TestCase):
    def target(self, listed=LISTED, found=FOUND, thread='chat'):
        """(the pane send_target returns, how many full lookups it made)"""
        read = mock.Mock(side_effect=[found] if isinstance(found, Exception) else None,
                         return_value=[found] if isinstance(found, dict) else [])
        with mock.patch.object(server, 'SESSIONS_LATEST', [1, [listed] if listed else []]), \
                mock.patch.object(server, 'discover', read), mock.patch.object(server, 'settings', return_value={}), \
                mock.patch.object(server, 'choose', return_value={'agent': 'claude', 'thread': thread}) as choose:
            return server.send_target('%7', thread), choose.call_count

    def test_one_pane_read_answers_with_the_names_of_the_list(self):
        config, full = self.target()
        self.assertEqual(full, 0)
        self.assertEqual(config, dict(FOUND, label='work:1.0', pane_name='', agent_name='Named'))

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

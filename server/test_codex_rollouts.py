import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import codex_rollouts


class RolloutsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / 'sessions'
        self.rollouts = codex_rollouts.Rollouts()
        self.now = time.time()

    def write(self, day, name, age):
        path = self.root / '2026/12' / day / f'rollout-{name}.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('')
        os.utime(path, (self.now - age,) * 2)
        return path

    def settle(self):
        """Give each folder an old time, as after a quiet minute."""
        for folder, _, _ in os.walk(self.root):
            os.utime(folder, (self.now - 100,) * 2)

    def names(self, limit=2, **options):
        return [Path(path).stem.removeprefix('rollout-') for path in self.rollouts.newest(self.root, limit, **options)]

    def test_new_removed_and_moved_files_show_at_once(self):
        self.assertEqual(self.names(), [])
        self.write('01', 'a', 50)
        b = self.write('02', 'b', 40)
        (self.root / 'rollout-top.jsonl').write_text('')
        os.utime(self.root / 'rollout-top.jsonl', (self.now - 30,) * 2)
        (self.root / 'other.jsonl').write_text('')
        self.assertEqual(self.names(9), ['top', 'b', 'a'])
        self.settle()
        self.assertEqual(self.names(9), ['top', 'b', 'a'])
        self.write('01', 'c', 5)  # an old day folder
        self.write('03', 'd', 1)  # a new day folder
        self.assertEqual(self.names(9), ['d', 'c', 'top', 'b', 'a'])
        b.unlink()
        self.assertEqual(self.names(9), ['d', 'c', 'top', 'a'])

    def test_quiet_folders_are_not_listed_and_old_files_not_checked_again(self):
        for index in range(20):
            self.write('01', f'{index:02}', 1000 + index)
        self.settle()
        self.names()
        self.settle()
        with mock.patch.object(codex_rollouts, 'HOT', 3), \
                mock.patch.object(codex_rollouts.os, 'scandir', side_effect=AssertionError('listed again')), \
                mock.patch.object(codex_rollouts.os, 'stat', wraps=os.stat) as stat:
            self.assertEqual(self.names(), ['00', '01'])
        self.assertEqual(sum(str(call.args[0]).endswith('.jsonl') for call in stat.call_args_list), 3)

    def test_a_resumed_old_file_shows_for_an_open_tab_or_after_the_full_check(self):
        files = [self.write('01', f'{index:02}', 1000 + index) for index in range(9)]
        with mock.patch.object(codex_rollouts, 'HOT', 2):
            self.names()
            self.settle()
            self.names()
            for path in files[-2:]:
                os.utime(path, (self.now, ) * 2)
            self.assertEqual(self.names(1), ['00'])
            self.assertEqual(self.names(1, also=[files[-1], '/not/a/rollout.jsonl']), ['08'])
            with mock.patch.object(codex_rollouts, 'FULL_CHECK', 0), \
                    mock.patch.object(codex_rollouts.threading, 'Thread') as thread:
                self.names(1)
            thread.call_args.kwargs['target'](*thread.call_args.kwargs['args'])
            self.assertEqual(sorted(self.names()), ['07', '08'])

    def test_another_root_starts_again(self):
        self.write('01', 'a', 5)
        self.assertEqual(self.names(), ['a'])
        self.assertEqual(self.rollouts.newest(self.root / 'none', 2), [])


if __name__ == '__main__':
    unittest.main()

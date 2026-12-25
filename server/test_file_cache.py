import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import agy_hooks
import file_cache

CALLS = []


def parse(path):
    CALLS.append(path)
    return json.loads(Path(path).read_text())


class FileCacheTests(unittest.TestCase):
    def setUp(self):
        CALLS.clear()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'state.json'
        self.path.write_text('{"n": 1}')
        patcher = patch.object(file_cache, 'SETTLE_NS', 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_an_unchanged_file_is_parsed_once(self):
        self.assertEqual([file_cache.read(self.path, parse) for _ in range(3)], [{'n': 1}] * 3)
        self.assertEqual(len(CALLS), 1)

    def test_a_same_size_replacement_is_read_again(self):
        file_cache.read(self.path, parse)
        other = self.path.with_name('next.json')
        other.write_text('{"n": 2}')
        os.replace(other, self.path)
        self.assertEqual(file_cache.read(self.path, parse), {'n': 2})

    def test_a_just_written_file_is_not_kept(self):
        with patch.object(file_cache, 'SETTLE_NS', 60_000_000_000):
            file_cache.read(self.path, parse)
            file_cache.read(self.path, parse)
        self.assertEqual(len(CALLS), 2)

    def test_errors_are_raised_and_not_kept(self):
        self.path.write_text('{')
        for _ in range(2):
            with self.assertRaises(ValueError):
                file_cache.read(self.path, parse)
        self.assertEqual(len(CALLS), 2)
        self.path.unlink()
        with self.assertRaises(FileNotFoundError):
            file_cache.read(self.path, parse)


class LaunchTableTests(unittest.TestCase):
    """One cleanup pass reads the process table once for the panes that have their process."""

    def test_found_processes_share_one_table_and_a_miss_scans_again(self):
        with patch.object(agy_hooks, '_process_table', return_value=({}, {})) as table, \
                patch.object(agy_hooks, '_find_launched_process', return_value=(5, '1')) as find, \
                patch.object(agy_hooks, '_pane_has_launch_process', return_value=True) as fresh:
            check = agy_hooks._shared_table_check()
            self.assertTrue(check(1, '1', 'a'))
            self.assertTrue(check(2, '1', 'b'))
            self.assertEqual((table.call_count, fresh.call_count), (1, 0))
            find.return_value = None
            fresh.return_value = False
            self.assertFalse(check(3, '1', 'c'))
            fresh.assert_called_once_with(3, '1', 'c')


if __name__ == '__main__':
    unittest.main()

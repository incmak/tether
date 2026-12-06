"""Sleep file stamps. Uses temporary folders only."""
import unittest_isolated  # noqa: F401
import os
import tempfile
import unittest
from pathlib import Path

import sleep_files


class FilesTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__('shutil').rmtree(self.root))

    def test_path_below_a_regular_file_is_missing(self):
        # Live 2026-11-25: a stray file in the Claude task root (/tmp/claude-UID/x.html) blocked Sleep for every tab.
        (self.root / 'stray.html').write_text('x')
        files = sleep_files.Files()
        files.watch(self.root)
        files.watch(self.root / 'stray.html' / 'thread')
        files.watch(self.root / 'missing' / 'thread')
        self.assertTrue(files.unchanged(lambda: None))

    def test_replacing_the_file_with_a_folder_is_a_change(self):
        (self.root / 'stray').write_text('x')
        files = sleep_files.Files()
        files.watch(self.root)
        files.watch(self.root / 'stray' / 'thread')
        os.remove(self.root / 'stray')
        (self.root / 'stray' / 'thread').mkdir(parents=True)
        self.assertFalse(files.unchanged(lambda: None))


if __name__ == '__main__':
    unittest.main()

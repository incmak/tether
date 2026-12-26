"""Close reads the draft of a Codex tab whose history view is off the latest row (B1645)."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)

from pathlib import Path
import unittest

import terminal_input

SCREENS = Path(__file__).with_name('fixtures') / 'codex_0.177.3_scrolled'
ENTRY = {'agent': 'codex', 'id': '%1'}


def read(name, **kwargs):
    width = 40 if name.endswith('_40') else 120
    return terminal_input._captured_draft(ENTRY, None, (SCREENS / f'{name}.ans').read_text(),
                                          read_only=True, pane_width=width, **kwargs)


class ScrolledCloseTests(unittest.TestCase):
    def test_close_reads_the_draft_under_a_changed_hint_row(self):
        for name in ('scrolled', 'scrolled_40', 'after_escape', 'after_escape_40'):
            with self.subTest(name):
                self.assertEqual(read(name, exact=True), [])
        self.assertEqual(read('scrolled_draft', exact=True), ['zzq unsent words'])

    def test_a_read_that_keys_follow_still_refuses(self):
        for name in ('scrolled', 'scrolled_draft', 'after_escape'):
            with self.subTest(name), self.assertRaises(RuntimeError):
                read(name)

    def test_the_rewind_browser_is_refused(self):
        with self.assertRaises(RuntimeError):
            read('browsing_40', exact=True)

    def test_no_key_path_accepts_these_screens(self):
        for path in SCREENS.glob('*.ans'):
            width = 40 if path.stem.endswith('_40') else 120
            with self.subTest(path.stem):
                self.assertIsNone(terminal_input.codex_composer_start(path.read_text(), width))


if __name__ == '__main__':
    unittest.main()

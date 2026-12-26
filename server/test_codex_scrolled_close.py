"""Close reads the draft of a Codex tab whose history view is off the latest row (B1645)."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)

from pathlib import Path
import unittest
from unittest import mock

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


class ScrolledSendTests(unittest.TestCase):
    """A send clicks "Back to bottom" before it reads the box; no other read does (B1786)."""

    def click(self, name, mouse='0 1 1'):
        sent = []

        def run(command, **_):
            sent.extend([bytes.fromhex(''.join(command[command.index('-H') + 1:]))] if '-H' in command else [])
            return mock.Mock(stdout=mouse + '\n')
        styled = terminal_input.OSC.sub('', (SCREENS / f'{name}.ans').read_text())
        width = 40 if name.endswith('_40') else 120
        return terminal_input._codex_to_latest(ENTRY, run, styled, width), sent

    def test_clicks_the_row_on_a_scrolled_screen(self):
        for name, at in (('scrolled', b'<0;52;35'), ('scrolled_draft', b'<0;52;35'), ('scrolled_40', b'<0;12;33')):
            with self.subTest(name):
                self.assertEqual(self.click(name), (True, [b'\x1b[' + at + b'M\x1b[' + at + b'm']))

    def test_sends_nothing_without_the_row_or_mouse_reports(self):
        for name in ('after_escape', 'after_escape_40', 'browsing_40'):
            with self.subTest(name):
                self.assertEqual(self.click(name), (False, []))
        for mouse in ('1 1 1', '0 0 0', '0 1 0'):
            with self.subTest(mouse):
                self.assertEqual(self.click('scrolled', mouse), (False, []))

    def test_only_a_send_read_clicks(self):
        styled = terminal_input.OSC.sub('', (SCREENS / 'scrolled.ans').read_text())
        for entry, expected in ((ENTRY, 0), (dict(ENTRY, codex_follow_latest=True), 1)):
            with self.subTest(expected), \
                    mock.patch.object(terminal_input, 'capture_with_width', return_value=(styled, 120)), \
                    mock.patch.object(terminal_input, '_codex_to_latest', return_value=False) as click:
                with self.assertRaises(RuntimeError):
                    terminal_input.prompt_draft(entry, mock.Mock())
                self.assertEqual(click.call_count, expected)


if __name__ == '__main__':
    unittest.main()

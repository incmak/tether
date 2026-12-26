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
            width = int(path.stem.rsplit('_', 1)[1]) if path.stem[-1].isdigit() else 120
            with self.subTest(path.stem):
                self.assertIsNone(terminal_input.codex_composer_start(path.read_text(), width))


class ScrolledSendTests(unittest.TestCase):
    """A send clicks "Back to bottom" before it reads the box; no other read does (B1786)."""

    PILLS = {'scrolled': (50, 35), 'scrolled_draft': (50, 35), 'scrolled_40': (10, 33),
             'new_activity_120': (57, 35), 'new_activity_40': (17, 33), 'new_activity_30': (19, 33), 'new_activity_24': (12, 33)}

    @staticmethod
    def screen(name):
        width = int(name.rsplit('_', 1)[1]) if name[-1].isdigit() else 120
        return terminal_input.OSC.sub('', (SCREENS / f'{name}.ans').read_text()), width

    def click(self, styled, width, answer='clicked'):
        run = mock.Mock(return_value=mock.Mock(stdout=answer + '\n'))
        with mock.patch.object(terminal_input, 'verify'):
            return terminal_input._codex_to_latest(ENTRY, run, styled, width), run

    def test_clicks_the_pill_on_a_scrolled_screen(self):
        for name, (column, row) in self.PILLS.items():
            with self.subTest(name):
                clicked, run = self.click(*self.screen(name))
                self.assertTrue(clicked)
                report = f'\x1b[<0;{column};{row}M\x1b[<0;{column};{row}m'.encode().hex(' ')
                command = run.call_args.args[0]
                self.assertEqual(command[1], 'if-shell')
                self.assertIn(f'send-keys -t %1 -H {report} ;', command[-2])

    def test_reports_a_click_that_tmux_skipped(self):
        self.assertFalse(self.click(*self.screen('scrolled'), answer='skipped')[0])

    def test_refuses_any_other_screen(self):
        styled, width = self.screen('scrolled')
        pill = styled.split('\n')[34]
        screens = {name: self.screen(name) for name in ('after_escape', 'after_escape_40', 'browsing_40')}
        screens['chat text above the box'] = (styled.replace(pill, '  ↓ Back to bottom · esc'), width)
        for name, hint in (('browsing', '  Browsing · ↵ rewind · esc back'), ('unknown footer', '  y/n')):
            rows = styled.rstrip('\n').split('\n')
            rows[-1] = hint
            screens[name] = ('\n'.join(rows) + '\n', width)
        screens['unknown width'] = (styled, None)
        rows = styled.rstrip('\n').split('\n')
        rows[-1] = '  ← for agents · ? for shortcuts'
        for name, above in (('unscrolled arrow', '  \x1b[38;5;244m↓\x1b[39m'), ('unscrolled pill text', rows[34])):
            screens[name] = ('\n'.join([*rows[:34], above, *rows[35:]]) + '\n', width)
        for name, screen in screens.items():
            with self.subTest(name):
                clicked, run = self.click(*screen)
                self.assertFalse(clicked)
                run.assert_not_called()

    def test_a_line_separator_in_the_chat_keeps_the_row(self):
        styled, width = self.screen('scrolled')
        clicked, run = self.click(styled.replace('\n', '\u2028\n', 1), width)
        self.assertIn('1b 5b 3c 30 3b 35 30 3b 33 35 4d', run.call_args.args[0][-2])

    def test_only_a_send_read_clicks_and_waits_for_the_pill_to_go(self):
        scrolled = self.screen('scrolled')
        latest = ('Back to bottom\n', 120)
        for entry, clicks in ((ENTRY, 0), (dict(ENTRY, codex_follow_latest=True), 1)):
            captures = mock.Mock(side_effect=[(*scrolled, None), (*latest, None)])
            with self.subTest(clicks), mock.patch.object(terminal_input, '_codex_to_latest', return_value=True) as click:
                terminal_input._codex_follow_latest(entry, mock.Mock(), captures)
                self.assertEqual((click.call_count, captures.call_count), (clicks, 1 + clicks))


if __name__ == '__main__':
    unittest.main()

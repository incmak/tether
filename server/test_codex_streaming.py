"""B1694: while Codex streams reply text its hint row holds "esc to interrupt", and a narrow row cuts the warning to
"⚠ 1". Tether must verify that box, before a send and after Enter. Real captures: fixtures/codex_*_streaming/."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from pathlib import Path
import unittest
from unittest.mock import patch

from own_time import own_time

import terminal_input
from test_codex_0177_draft import CODEX
from test_codex_no_hint import plain
from test_codex_one_space import Sent

MESSAGE = 'Reply with OK.'
CASES = [(version, width) for version in ('0.177.3', '0.180.0') for width in (40, 120)]
KEY = '\x1b[1mesc\x1b[0m to interrupt'


def load(version, name):
    folder = Path(__file__).with_name('fixtures') / f'codex_{version}_streaming'
    return (folder / f'{name}.ansi').read_text(encoding='utf-8')


def with_last_row(screen, row):
    lines = screen.rstrip('\n').split('\n')
    return '\n'.join([*lines[:-1], row]) + '\n'


class CodexStreamingTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(terminal_input, 'verify'))
        self.enterContext(patch.object(terminal_input, 'small_pane_reason', return_value=None))
        self.now = 1000.0
        self.enterContext(own_time(terminal_input, monotonic=lambda: self.now, sleep=self.sleep))

    def sleep(self, seconds):
        self.now += max(seconds, .01)

    def send(self, version, width, before=None, after=None):
        run = Sent(before or load(version, f'text-before-{width}'), load(version, f'text-draft-{width}'),
                   after or load(version, f'text-sent-{width}'), width)
        try:
            with patch('agents.codex_recheck', return_value=None):
                terminal_input.submit(dict(CODEX, agent_version=version), MESSAGE, run)
        finally:
            self.keys, self.pastes, self.pasted = run.keys, run.pastes, run.pasted

    def test_a_message_is_sent_with_one_enter_while_a_reply_streams(self):
        for version, width in CASES:
            with self.subTest(version=version, width=width):
                self.assertIn('esc to interrupt', plain(load(version, f'text-before-{width}'))[-1])
                self.assertIn('esc to interrupt', plain(load(version, f'text-draft-{width}'))[-1])
                self.send(version, width)
                self.assertEqual((self.pastes, self.keys.count('Enter')), ([MESSAGE], 1))

    def test_a_reply_that_streams_right_after_enter_confirms_the_send(self):
        after = load('0.177.3', 'picture-sent-40')
        self.assertEqual(plain(after)[-1], '  ← for agents · esc to interrupt   ⚠ 1')
        self.send('0.177.3', 40, after=after)
        self.assertEqual(self.keys.count('Enter'), 1)

    def test_a_streaming_screen_reads_as_working(self):
        for version, width in CASES:
            for name in ('before', 'draft'):
                with self.subTest(version=version, width=width, name=name):
                    self.assertTrue(terminal_input.codex_screen_working(
                        '\n'.join(plain(load(version, f'text-{name}-{width}')))))

    def test_the_other_rows_that_codex_can_draw(self):
        # From Hints::fit and the label forms in passive_hints.rs.
        for row, hint in (('  ← for agents · esc to interrupt', '  ← for agents'),
                          ('  esc to interrupt', '  ← for agents'),
                          ('  ← for agents · esc twice to interrupt  ⚠ 12', '  ← for agents  ⚠ 12 · f2'),
                          ('  ← for agents · esc to interrupt ⚠ 1 · f2', '  ← for agents  ⚠ 1 · f2'),
                          ('  tab to queue · esc to interrupt  ⚠ 1', '  ← for agents  ⚠ 1 · f2'),
                          ('  ← for agents · esc to interrupt   Plan mode · ⚠ 1', '  ← for agents'),
                          ('  esc to interrupt  Plan mode · 98% context left · ⚠ 1 · f2', '  ← for agents'),
                          ('  ← for agents · esc to interrupt     98% context left · ⚠ 1', '  ← for agents  ⚠ 1 · f2')):
            with self.subTest(row=row):
                self.assertEqual(terminal_input._codex_hint(row), hint)
                self.assertRegex(terminal_input._codex_hint(row).strip(), terminal_input.CODEX_HINT_ROW)

    def test_a_row_that_does_not_match_is_refused_before_typing(self):
        screen = load('0.177.3', 'text-before-40')
        # The styled key alone is enough, also in the colors of a filled box (B1681).
        for key in (KEY, '\x1b[1m\x1b[38;5;116mesc\x1b[0m\x1b[38;5;245m to interrupt\x1b[39m',
                    '\x1b[1m\x1b[38;2;221;221;221mesc\x1b[0m\x1b[38;2;139;140;142m to interrupt\x1b[39m'):
            self.send('0.177.3', 40, before=with_last_row(screen, f'  {key}'))
        for row in (f'  \x1b[1m←\x1b[0m for agents · {KEY} now', f'  \x1b[1m←\x1b[0m for others · {KEY}',
                    f'  \x1b[1m←\x1b[0m for agents · {KEY}  ⚠ x', f'  \x1b[1m←\x1b[0m for agents {KEY}',
                    '  esc to interrupt', '  \x1b[1mesc\x1b[0m to cancel',
                    f'  \x1b[1m←\x1b[0m for agents · {KEY} · ? for shortcuts', f'  {KEY} · ? for shortcuts',
                    f'  {KEY} · ← for agents', f'  \x1b[1m←\x1b[0m for agents · {KEY} · 98% context left',
                    f'  \x1b[1m←\x1b[0m for agents · {KEY}\t⚠ 1'):
            with self.subTest(row=row):
                with self.assertRaises(RuntimeError):
                    self.send('0.177.3', 40, before=with_last_row(screen, row))
                self.assertEqual((self.keys, self.pasted), ([], False))
                # Without its style, the key alone still says that Codex works. No other row here does.
                self.assertEqual(terminal_input.codex_screen_working('› Ask\n\n' + plain(row)[-1]),
                                 row == '  esc to interrupt')

    def test_the_idle_guards_refuse_a_streaming_tab(self):
        # Sleep, restart and tidy close a tab after this read, so a reply that still streams must stop them.
        frames = [(v, f'text-{name}-{w}') for v, w in CASES for name in ('before', 'sent')] + [('0.177.3', 'picture-sent-40')]
        for version, name in frames:
            screen = load(version, name)
            if 'esc to interrupt' not in plain(screen)[-1]:
                continue
            for exact in (False, True):
                with self.subTest(version=version, name=name, exact=exact), self.assertRaises(RuntimeError):
                    terminal_input._captured_draft(dict(CODEX, agent_version=version), None, screen, read_only=True,
                                                   exact=exact, pane_width=int(name.rsplit('-', 1)[1]))

    def test_an_unknown_screen_after_enter_is_not_reported_as_sent(self):
        after = load('0.177.3', 'picture-sent-40').replace('for agents', 'for others')
        with self.assertRaises(terminal_input.DeliveryUncertain):
            self.send('0.177.3', 40, after=after)
        self.assertEqual(self.keys.count('Enter'), 1)


if __name__ == '__main__':
    unittest.main()

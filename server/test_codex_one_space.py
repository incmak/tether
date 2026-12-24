"""B1679: Codex leaves one space between its hints and the warning when both just fit the last row, for example in 40
columns. Tether must verify that box, before a send and after Enter. Real captures: fixtures/codex_*_one_space/."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from pathlib import Path
import unittest
from unittest.mock import patch

from own_time import own_time

import terminal_input
from test_codex_0177_draft import CODEX
from test_codex_no_hint import Screen, cursor, plain

VERSIONS = ('0.177.3', '0.180.0')
MESSAGES = {'path': '/etc/hosts says what', 'tool': 'Reply with the single word OK.'}
CASES = [(version, name, width) for version in VERSIONS for name, width in (('path', 40), ('path', 58), ('tool', 40))]
ROW = '  ← for agents ⚠ 1 warning · f2 to view'


def load(version, name, part, width):
    folder = Path(__file__).with_name('fixtures') / f'codex_{version}_one_space'
    return (folder / f'{name}-{part}-{width}.ansi').read_text(encoding='utf-8')


class Sent(Screen):
    """Shows the real screen after Enter."""

    def __init__(self, before, draft, after, width):
        super().__init__(before, width, draft)
        self.after = after

    def __call__(self, command, **kwargs):
        result = super().__call__(command, **kwargs)
        if command[1] == 'send-keys' and command[-1] == 'Enter':
            self.typed, self.state = self.after, (1, 1, *cursor(self.after, self.width))
        return result


class CodexOneSpaceTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(terminal_input, 'verify'))
        self.enterContext(patch.object(terminal_input, 'small_pane_reason', return_value=None))
        self.now = 1000.0
        self.enterContext(own_time(terminal_input, monotonic=lambda: self.now, sleep=self.sleep))

    def sleep(self, seconds):
        self.now += max(seconds, .01)

    def send(self, version, name, width, before=None, after=None):
        run = Sent(before or load(version, name, 'before', width), load(version, name, 'draft', width),
                   after or load(version, name, 'sent', width), width)
        try:
            with patch('agents.codex_recheck', return_value=None):
                terminal_input.submit(dict(CODEX, agent_version=version), MESSAGES[name], run)
        finally:
            self.keys, self.pastes, self.pasted = run.keys, run.pastes, run.pasted

    def test_the_captures_hold_the_one_space_row(self):
        for version, name, width in CASES:
            with self.subTest(version=version, name=name, width=width):
                rows = plain(load(version, name, 'sent', width))
                self.assertRegex(rows[-1], r'\S ⚠ 1 warning · f2 to view$')
                self.assertIsNotNone(terminal_input.codex_composer_row(rows, width))

    def test_each_message_is_sent_with_one_enter(self):
        for case in CASES:
            with self.subTest(case=case):
                self.send(*case)
                self.assertEqual(self.pastes, [MESSAGES[case[1]]])
                self.assertEqual(self.keys.count('Enter'), 1)

    def test_a_row_that_does_not_match_is_refused_before_typing(self):
        screen = load('0.180.0', 'tool', 'before', 40)
        lines = screen.split('\n')
        last = max(index for index, line in enumerate(lines) if '⚠' in line)
        self.assertEqual(plain(screen)[-1], ROW)
        for row in ('  ← for agents⚠ 1 warning · f2 to view', '  ← for agents x 1 warning · f2 to view',
                    '  ← for agents ⚠ 1 warning · f2 to view x', '  ← for agents ⚠ warning · f2 to view',
                    '  for agents ⚠ 1 warning · f2 to view'):
            with self.subTest(row=row):
                before = '\n'.join([*lines[:last], row, *lines[last + 1:]])
                with self.assertRaises(RuntimeError):
                    self.send('0.180.0', 'tool', 40, before=before)
                self.assertEqual((self.keys, self.pasted), ([], False))

    def test_an_unknown_screen_after_enter_is_not_reported_as_sent(self):
        after = load('0.180.0', 'path', 'sent', 40).replace('for agents', 'for others')
        with self.assertRaises(terminal_input.DeliveryUncertain):
            self.send('0.180.0', 'path', 40, after=after)
        self.assertEqual(self.keys.count('Enter'), 1)


if __name__ == '__main__':
    unittest.main()

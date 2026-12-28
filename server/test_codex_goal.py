"""B1815: a Codex /goal puts its label on the hint row, such as "Pursuing goal (5s)". In a narrow pane the label can stand
there alone. Tether must verify that box, before a send and after Enter. The guards that close an idle tab must still
refuse it: Codex starts the next turn of a goal by itself. Real captures: fixtures/codex_*_goal/."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from pathlib import Path
import unittest
from unittest.mock import patch

from own_time import own_time

import codex_command_center
import terminal_input
from test_codex_0177_draft import CODEX
from test_codex_no_hint import plain
from test_codex_one_space import Sent
from test_codex_spaced_model import IDLE, load as load_idle
from test_codex_streaming import with_last_row

MESSAGE = 'Reply with OK.'
CASES = [(version, name, width) for version in ('0.177.3', '0.180.0')
         for name, width in (('new', 40), ('long', 40), ('long', 120), ('stream', 40), ('stream', 120), ('paused', 40))]
AGENTS = '  \x1b[1m←\x1b[0m for agents'


def load(version, name, part, width):
    folder = Path(__file__).with_name('fixtures') / f'codex_{version}_goal'
    return (folder / f'{name}-{part}-{width}.ansi').read_text(encoding='utf-8')


def at_edge(text, width=40):
    return text.rjust(width - 1)


class CodexGoalTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(terminal_input, 'verify'))
        self.enterContext(patch.object(terminal_input, 'small_pane_reason', return_value=None))
        self.now = 1000.0
        self.enterContext(own_time(terminal_input, monotonic=lambda: self.now, sleep=self.sleep))

    def sleep(self, seconds):
        self.now += max(seconds, .01)

    def send(self, version, name, width, before=None, draft=None, after=None):
        run = Sent(before or load(version, name, 'before', width), draft or load(version, name, 'draft', width),
                   after or load(version, name, 'sent', width), width)
        try:
            with patch('agents.codex_recheck', return_value=None):
                terminal_input.submit(dict(CODEX, agent_version=version), MESSAGE, run)
        finally:
            self.keys, self.pastes, self.pasted = run.keys, run.pastes, run.pasted

    def test_a_message_is_sent_with_one_enter_during_a_goal(self):
        for case in CASES:
            with self.subTest(case=case):
                self.assertRegex(plain(load(case[0], case[1], 'before', case[2]))[-1], 'Pursuing goal|Goal paused')
                self.send(*case)
                self.assertEqual((self.pastes, self.keys.count('Enter')), ([MESSAGE], 1))

    def test_every_label_that_codex_can_draw(self):
        # From goal_status_indicator_line, goal_status.rs, goal_display.rs and format_tokens_compact.
        for label in ('Pursuing goal', 'Pursuing goal (5s)', 'Pursuing goal (59m)', 'Pursuing goal (2h)',
                      'Pursuing goal (2h 5m)', 'Pursuing goal (1d 0h 3m)', 'Pursuing goal (0 / 50K)',
                      'Pursuing goal (12.5K / 1.25M)', 'Goal paused (/goal resume)', 'Goal stalled (/goal resume)',
                      'Goal hit usage limits (/goal resume)', 'Goal unmet (63.9K / 50K tokens)', 'Goal abandoned',
                      'Goal achieved', 'Goal achieved (4m)', 'Goal achieved (12.5K tokens)'):
            for row, hint in ((f'  ← for agents · ? for shortcuts   {label}', '  ← for agents · ? for shortcuts'),
                              (f'  ← for agents {label} · ⚠ 1', '  ← for agents  ⚠ 1 · f2'),
                              (f'  tab to queue {label} · ⚠ 12', '  ← for agents  ⚠ 12 · f2'),
                              (f'  tab to queue message   {label} · 98% context left · ⚠ 1 warning · f2 to view',
                               '  ← for agents  ⚠ 1 · f2'),
                              (f'  esc to interrupt  {label}', '  ← for agents'),
                              (f'  tab to queue · esc to interrupt  {label} · ⚠ 2 · f2', '  ← for agents'),
                              (f'      {label} · ⚠ 1 · f2', '  ← for agents  ⚠ 1 · f2')):
                with self.subTest(row=row):
                    self.assertRegex(terminal_input._codex_hint(row).strip(), terminal_input.CODEX_HINT_ROW)
                    if 'esc' not in row:
                        self.assertEqual(terminal_input._codex_hint(row), hint)

    def test_the_short_queue_hint_that_a_long_label_leaves(self):
        # With "Pursuing goal (12.5K / 50K)" and a draft in 40 columns, only the queue hint stays.
        draft = load('0.177.3', 'long', 'draft', 40)
        queue = '  \x1b[1mtab\x1b[0m to queue'
        for row in (queue, f'{queue}{"⚠ 1":>25}'):
            with self.subTest(row=row):
                self.send('0.177.3', 'long', 40, draft=with_last_row(draft, row))
                self.assertEqual(self.keys.count('Enter'), 1)
                self.assertTrue(terminal_input.codex_screen_working('\n'.join(plain(with_last_row(draft, row)))))

    def test_other_labels_that_stand_alone(self):
        screen = load('0.177.3', 'long', 'before', 40)
        for label in ('Pursuing goal (12.5K / 50K) · ⚠ 1', 'Pursuing goal (12.5K / 50K)', 'Goal paused (/goal resume)',
                      'Goal hit usage limits (/goal resume)', 'Pursuing goal (5s) · 98% context left'):
            with self.subTest(label=label):
                self.send('0.177.3', 'long', 40, before=with_last_row(screen, at_edge(label)))
                self.assertEqual(self.keys.count('Enter'), 1)

    def test_a_row_that_does_not_match_is_refused_before_typing(self):
        screen = load('0.177.3', 'long', 'before', 40)
        label = 'Pursuing goal (10s)'
        rows = [f'{AGENTS} {row}' for row in (
            f'{label} now', f'{label} ⚠ 1', f'{label} · ⚠ x', f'{label} · ⚠ 1 now', 'Pursuing goal (10 s)',
            'Pursuing goal (1m 5s)', 'Pursuing goal (12.5K / 50K tokens)', 'Goal paused', 'Goal paused (/goal)',
            'Goal unmet (5s)', 'Goal done', 'pursuing goal (10s)', f'· {label}', f'{label} · Plan mode')]
        rows += [f'  \x1b[1m←\x1b[0m for others {label}', f'  ← for agents {label}', f'  tab to queue {label}',
                 f'{AGENTS}{label}', at_edge(f'{label} · ⚠ 1 now')]
        # The label alone: not at the edge, or "← for agents" fits beside it, so a popup or a disabled box took it away.
        rows += [' ' + at_edge(f'{label} · ⚠ 1'), at_edge(f'{label} · ⚠ 1')[1:], at_edge(label),
                 at_edge('Pursuing goal (9s) · ⚠ 1')]
        for row in rows:
            with self.subTest(row=row):
                with self.assertRaises(RuntimeError):
                    self.send('0.177.3', 'long', 40, before=with_last_row(screen, row))
                self.assertEqual((self.keys, self.pasted), ([], False))

    def test_a_lone_label_needs_an_enabled_and_empty_box(self):
        for version in ('0.177.3', '0.180.0'):
            screen = load(version, 'long', 'before', 40)
            lines = screen.split('\n')
            box = next(i for i in range(len(lines) - 1, 0, -1) if '›' in lines[i])
            self.assertIsNotNone(terminal_input.codex_composer_start(screen, 40))
            self.assertIsNone(terminal_input.codex_composer_start(screen, None))
            self.assertIsNone(terminal_input.codex_composer_start(screen, 41))
            for name, row in (('dim marker', lines[box].replace('\x1b[1m', '\x1b[2m', 1)),
                              ('typed text', lines[box].replace('\x1b[2m', '')),
                              ('no frame', None)):
                changed = list(lines)
                if row is None:
                    changed[box - 1] = changed[box + 1] = ''
                else:
                    self.assertNotEqual(row, lines[box])
                    changed[box] = row
                with self.subTest(version=version, name=name):
                    self.assertIsNone(terminal_input.codex_composer_start('\n'.join(changed), 40))
                    if row is None:
                        continue  # An older Codex draws no frame, and a send reads its empty box by other rules.
                    with self.assertRaises(RuntimeError):
                        self.send(version, 'long', 40, before='\n'.join(changed))
                    self.assertEqual((self.keys, self.pasted), ([], False))

    def test_a_draft_above_a_lone_label_needs_the_cursor_and_the_edge(self):
        screen = load('0.180.0', 'new', 'draft', 40)
        self.assertEqual(plain(screen)[-1], at_edge('Pursuing goal (0s)'))
        read = lambda text, cursor: terminal_input._captured_draft(
            dict(CODEX, agent_version='0.180.0'), None, text, read_only=False, verified_box=True, _size_retry=False,
            pane_width=40, cursor=cursor, menu=True)
        row = next(i for i, line in enumerate(plain(screen)) if line.startswith('› Reply'))
        self.assertEqual(list(read(screen, (16, row))), [MESSAGE])
        for text, cursor in ((screen, None), (screen, (3, row)), (screen, (16, row - 1)),
                             (with_last_row(screen, at_edge('Pursuing goal (0s)')[1:]), (16, row)),
                             (with_last_row(screen, at_edge('Pursuing goal (0 s)')), (16, row))):
            with self.subTest(cursor=cursor, last=plain(text)[-1]), self.assertRaises(RuntimeError):
                read(text, cursor)

    def test_the_idle_guards_refuse_a_tab_with_a_goal(self):
        # Sleep, restart and tidy close a tab after this read.
        for version, name, width in CASES:
            for part in ('before', 'sent'):
                screen = load(version, name, part, width)
                for exact in (False, True):
                    with self.subTest(version=version, name=name, width=width, part=part, exact=exact), \
                            self.assertRaises(RuntimeError):
                        terminal_input._captured_draft(dict(CODEX, agent_version=version), None, screen, read_only=True,
                                                       exact=exact, pane_width=width)
        name, width, version, _ = next(case for case in IDLE if case[1] == 120)
        rows = plain(load_idle(name))
        folder = f'/tmp/x9999-codex-{version}-w{width}/sample-project-folder'
        idle = lambda last: terminal_input._idle_status_rows(
            'codex', '\n'.join([*rows[:-1], last]), {folder}, None, None, width)
        self.assertTrue(idle(rows[-1]))
        for last in ('  ← for agents · ? for shortcuts   Pursuing goal (5s)', '  ← for agents Pursuing goal (5s) · ⚠ 1',
                     at_edge('Pursuing goal (12s) · ⚠ 1', width), '  ← for agents   Goal achieved (4m)',
                     '  ← for agents   Goal paused (/goal resume) · 98% context left', '  tab to queue',
                     '  ← for agents · esc to interrupt  Pursuing goal (5s)'):
            with self.subTest(last=last):
                self.assertFalse(idle(last))

    def test_the_command_center_knows_a_goal_footer(self):
        for version, name, width in CASES:
            rows = plain(load(version, name, 'before', width))
            with self.subTest(version=version, name=name, width=width):
                self.assertTrue(codex_command_center._composer_footer(rows[-1:]))
        self.assertFalse(codex_command_center._composer_footer(['  Allow this? Pursuing goal (5s)']))

    def test_an_unknown_screen_after_enter_is_not_reported_as_sent(self):
        after = load('0.177.3', 'long', 'sent', 120).replace('Pursuing goal', 'Changed goal')
        with self.assertRaises(terminal_input.DeliveryUncertain):
            self.send('0.177.3', 'long', 120, after=after)
        self.assertEqual(self.keys.count('Enter'), 1)


if __name__ == '__main__':
    unittest.main()

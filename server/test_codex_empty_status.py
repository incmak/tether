"""B1692: with `[tui] status_line = []` Codex shows "100% context left" on the right of the hint row. A send accepts that
text beside a known hint, or alone at the right edge under a draft inside the exact box. Everything else is refused: an
open popup leaves the same row. Real captures from 0.177.3 and 0.180.0: fixtures/codex_*_empty_status/."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from pathlib import Path
import unittest
from unittest.mock import patch

from own_time import own_time

import codex_command_center
import terminal_input
from test_codex_0177_draft import CODEX
from test_codex_no_hint import Screen, VERSIONS, plain, width_of

DRAFT = 'Reply with OK.'
WIDTHS = (120, 60, 40)
SENDS = {**{f'draft-{width}': DRAFT for width in WIDTHS}, 'two-rows-60': 'word ' * 24 + 'done.', 'fill-draft-60': DRAFT}
CONTEXT = '100% context left'


def load(version, name):
    return (Path(__file__).with_name('fixtures') / f'codex_{version}_empty_status' / f'{name}.ansi').read_text(encoding='utf-8')


def box(version, name):
    return load(version, ('fill-empty-' if name.startswith('fill') else 'empty-') + str(width_of(name)))


def cursor(screen):
    """The (column, row) after the draft's last character."""
    lines = plain(screen)
    row = max(index for index, line in enumerate(lines[:-1]) if line.strip(' ─'))
    return terminal_input._terminal_columns(lines[row].rstrip()), row


class CodexEmptyStatusTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(terminal_input, 'verify'))
        self.enterContext(patch.object(terminal_input, 'small_pane_reason', return_value=None))
        self.now = 1000.0
        self.enterContext(own_time(terminal_input, monotonic=lambda: self.now, sleep=self.sleep))

    def sleep(self, seconds):
        self.now += max(seconds, .1)

    def refuse(self, version, name, typed, state=None, message=None):
        run = Screen(box(version, name), width_of(name), typed, state or (1, 1, *cursor(typed)))
        with self.assertRaises(terminal_input.DraftUnverified):
            terminal_input.submit(dict(CODEX, agent_version=version), message or SENDS[name], run)
        self.assertTrue(run.pasted)
        self.assertNotIn('Enter', run.keys)

    def test_each_real_draft_gets_one_enter(self):
        for version in VERSIONS:
            for name, message in SENDS.items():
                with self.subTest(version=version, name=name):
                    run = Screen(box(version, name), width_of(name), load(version, name), (1, 1, *cursor(load(version, name))))
                    terminal_input.submit(dict(CODEX, agent_version=version), message, run)
                    self.assertEqual((run.pastes, run.keys.count('Enter')), ([message], 1))

    def test_a_mention_needs_the_cursor_past_it(self):
        for version in VERSIONS:
            with self.subTest(version=version):
                screen, message = load(version, 'mention-60'), 'Ask about @sam'
                column, row = cursor(screen)
                run = Screen(box(version, 'mention-60'), 60, screen, (1, 1, column + 1, row))
                terminal_input.submit(dict(CODEX, agent_version=version), message, run)
                self.assertEqual((run.pastes, run.keys.count('Enter')), ([message + ' '], 1))
                self.refuse(version, 'mention-60', screen, (1, 1, column, row), message)

    def test_each_real_empty_box_is_read(self):
        names = [f'{name}-{width}' for name in ('empty', 'after-turn2') for width in WIDTHS]
        for version in VERSIONS:
            for name in [*names, 'fill-empty-60', 'plan-empty-120', 'plan-empty-60']:
                with self.subTest(version=version, name=name):
                    self.assertFalse(any(self.draft(version, name)))

    def draft(self, version, name):
        screen, width = load(version, name), width_of(name)
        return terminal_input._captured_draft(dict(CODEX, agent_version=version), None, screen, read_only=False,
                                              verified_box=True, pane_width=width, width=width - 3, _size_retry=False)

    def test_a_draft_typed_in_a_working_tab_is_read(self):
        for version in VERSIONS:
            for width in WIDTHS:
                with self.subTest(version=version, width=width):
                    name = f'working-draft-{width}'
                    self.assertTrue(terminal_input.codex_screen_working('\n'.join(plain(load(version, name)))))
                    self.assertEqual(list(self.draft(version, name)), ['next one'])
            self.assertEqual(list(self.draft(version, 'plan-draft-60')), [DRAFT])

    def test_a_shell_draft_keeps_its_marker(self):
        # Shell mode hides the context text. The "!" is the marker on the screen and part of the draft (B1287).
        for version in VERSIONS:
            with self.subTest(version=version):
                self.assertEqual(list(self.draft(version, 'shell-60')), ['!ls'])

    def test_popups_and_a_bare_plan_row_are_refused(self):
        # A bare "Plan mode · 100% context left" at 40 columns is also the row under an open popup.
        for version in VERSIONS:
            for name in [f'slash-{width}' for width in WIDTHS] + ['plan-empty-40', 'mention-60']:
                with self.subTest(version=version, name=name), self.assertRaises(RuntimeError):
                    self.draft(version, name)
            for width in WIDTHS:
                with self.subTest(version=version, width=width):
                    self.refuse(version, f'draft-{width}', load(version, f'slash-{width}'))

    def test_a_draft_needs_the_exact_context_row(self):
        for version in VERSIONS:
            for name in ('draft-120', 'draft-60', 'draft-40', 'fill-draft-60'):
                screen, width = load(version, name), width_of(name)
                self.assertEqual(plain(screen)[-1], CONTEXT.rjust(width - 2))
                for label, row in (
                        ('one column to the left', CONTEXT.rjust(width - 3)),
                        ('one column to the right', CONTEXT.rjust(width - 1)),
                        ('used tokens', '12.3K used'.rjust(width - 2)),
                        ('vim mode', (CONTEXT + ' | Vim: Insert').rjust(width - 2)),
                        ('another hint', '  Paste pending.' + CONTEXT.rjust(width - 18)),
                        ('a quit hint', '  ctrl+c again to quit')):
                    with self.subTest(version=version, name=name, label=label):
                        rows = screen.rstrip('\n').split('\n')
                        self.refuse(version, name, '\n'.join([*rows[:-1], row]) + '\n')
                with self.subTest(version=version, name=name, label='a second row'):
                    rows = screen.rstrip('\n').split('\n')
                    self.refuse(version, name, '\n'.join([*rows[1:-1], '  a row', rows[-1]]) + '\n')

    def test_a_draft_needs_the_box_and_the_cursor(self):
        for version in VERSIONS:
            for name in ('draft-120', 'draft-60', 'draft-40'):
                screen, width = load(version, name), width_of(name)
                column, row = cursor(screen)
                rows = screen.split('\n')
                menu = '\n'.join([*rows[:row - 2], '  a menu row', *rows[row - 1:]])
                for label, typed, state in (
                        ('no rules', screen.replace('─' * width, ''), (1, 1, column, row)),
                        ('a menu row', menu, (1, 1, column, row)),
                        ('cursor in the first word', screen, (1, 1, 3, row)),
                        ('cursor on another row', screen, (1, 1, column, row - 1)),
                        ('hidden cursor', screen, (1, 0, column, row))):
                    with self.subTest(version=version, name=name, label=label):
                        self.refuse(version, name, typed, state)

    def test_the_row_without_its_context(self):
        for row, expected in (
                ('  ← for agents · ? for shortcuts         100% context left', '  ← for agents · ? for shortcuts'),
                ('  ← for agents 87% context left · ⚠ 1 warning · f2 to view', '  ← for agents  ⚠ 1 · f2'),
                ('  ← for agents  100% context left · ⚠ 1', '  ← for agents  ⚠ 1 · f2'),
                ('  ← for agents     Plan mode · 5% context left · ⚠ 1 · f2', '  ← for agents     Plan mode · ⚠ 1 · f2'),
                ('  tab to queue       100% context left', '  tab to queue message'),
                ('                     100% context left', ''),
                ('  tab to queue', '  tab to queue'),
                ('  ← for agents         12.3K used', '  ← for agents         12.3K used'),
                ('  ← for agents   100% context left | Vim: Insert', '  ← for agents   100% context left | Vim: Insert')):
            with self.subTest(row=row):
                self.assertEqual(terminal_input.codex_without_context(row), expected)

    def test_the_chat_box_is_not_a_blocked_card(self):
        self.assertTrue(codex_command_center._composer_footer([CONTEXT.rjust(58)]))
        self.assertFalse(codex_command_center._composer_footer(['  12.3K used']))


if __name__ == '__main__':
    unittest.main()

"""B2000: agy 1.6.7 writes its key hints in lower case and wraps a chooser footer that is wider than the pane. Tether
reads both exact spellings (fixtures/antigravity_1.6.7_narrow) and still refuses a mixed, cut or unknown hint row."""
import unittest_isolated  # noqa: F401

from pathlib import Path
import re
import unittest

import footer as footers
import model_picker
import tab_tidy
import terminal_input as terminal
from prompt_actions import plain
from test_agy_file_approval import ChooserHarness

FIXTURES = Path(__file__).with_name('fixtures')
FOLDER = FIXTURES / 'antigravity_1.6.7_narrow'
REJECT = {'four': 4, 'two': 2, 'denied': 4, 'create': 2, 'edit': 2, 'access': 2, 'mcp': 4, 'url': 4}
HINT_ROW = re.compile(r'(?m)^  ↑/↓ navigate.*$')


def styled(name):
    return (FOLDER / f'{name}.ansi').read_text(encoding='utf-8')


def screen(name):
    return '\n'.join(line.rstrip() for line in plain(styled(name)).splitlines())


def card(text):
    return terminal.approval(text, agent='antigravity')


def replaced(text, old, new):
    changed = text.replace(old, new, 1)
    assert changed != text, old
    return changed


class ChooserTests(unittest.TestCase):
    def test_every_chooser_is_answerable_on_both_end_rows(self):
        for name, reject in REJECT.items():
            for width in (120, 50, 36):
                for row in ('', '_no'):
                    with self.subTest(name=name, width=width, row=row):
                        found = card(screen(f'{name}_{width}{row}'))
                        self.assertTrue(found['actionable'])
                        self.assertEqual(found['answers']['reject'], reject)

    def test_the_review_hint_and_the_narrowest_command_card(self):
        for name in ('create_review_120', 'create_review_120_no', 'create_review_50', 'create_review_50_no',
                     'create_review_32', 'create_review_32_no', 'four_32'):
            with self.subTest(name=name):
                self.assertTrue(card(screen(name))['actionable'])
        self.assertFalse(card(screen('four_30'))['actionable'])  # agy breaks the request head there: not known

    def test_a_mixed_spelling_or_another_hint_refuses(self):
        for name in ('four_120', 'create_120_no', 'edit_120', 'access_120', 'mcp_120', 'url_120'):
            text = screen(name)
            row = HINT_ROW.search(text).group()
            for other in (row.replace('navigate', 'Navigate') + ' · tab amend', row.replace('↑/↓ n', '↑/↓  n'),
                          row + ' · y yes to all', row + '!', '  ↑/↓ navigate · y yes to all', row[:-1]):
                with self.subTest(name=name, other=other):
                    self.assertFalse(card(replaced(text, row, other))['actionable'])
        text = screen('four_120')
        self.assertFalse(card(replaced(text, 'tab amend', 'tab Amend'))['actionable'])

    def test_wrapped_rows_count_only_as_agy_breaks_them(self):
        two = '  ↑/↓ navigate · tab amend\n  ctrl+g edit/expand command'
        text = screen('four_36')
        self.assertIn(two, text)
        whole = '  ↑/↓ navigate · tab amend · ctrl+g edit/expand command'
        changes = {'cut at the edge, as 1.6.4 did': whole[:36].rstrip(), 'first row only': '  ↑/↓ navigate · tab amend',
                   'another second row': '  ↑/↓ navigate · tab amend\n  y yes to all',
                   'a third row': two + '\n  y yes to all', 'a row between': two.replace('\n', '\n  y yes to all\n'),
                   'broken too early': '  ↑/↓ navigate\n  tab amend\n  ctrl+g edit/expand command',
                   'broken inside a hint': '  ↑/↓ navigate · tab amend · ctrl+g\n  edit/expand command'}
        for change, rows in changes.items():
            with self.subTest(change=change):
                self.assertFalse(card(replaced(text, two, rows))['actionable'])
        # A pane that is wide enough shows one row, so two rows there are unknown.
        self.assertFalse(card(replaced(screen('four_120'), whole, two))['actionable'])
        self.assertFalse(card(replaced(screen('mcp_120'), '  ↑/↓ navigate · tab amend', '  ↑/↓ navigate\n  tab amend'))['actionable'])

    def test_wrap_footer(self):
        text = '  ↑/↓ navigate · tab amend · ctrl+g edit/expand command'
        self.assertEqual(terminal._agy_wrap_footer(text, len(text)), [text])
        self.assertEqual(terminal._agy_wrap_footer(text, len(text) - 1),
                         ['  ↑/↓ navigate · tab amend', '  ctrl+g edit/expand command'])
        self.assertIsNone(terminal._agy_wrap_footer(text, 20))

    def test_the_older_spelling_is_not_wrapped(self):
        text = replaced(screen('four_36'), '  ↑/↓ navigate · tab amend\n  ctrl+g edit/expand command',
                        '  ↑/↓ Navigate · tab Amend\n  ctrl+g edit/expand command')
        self.assertFalse(card(text)['actionable'])


class KeyTests(ChooserHarness):
    """Deny: Down, then Enter only on the real frame that follows, also when the footer grows to two rows."""

    def frames_of(self, name):
        first, after = screen(name), screen(f'{name}_no')
        shown = self.show(name, first)
        self.frames = [first, after]
        return shown

    def test_deny_presses_down_and_enter(self):
        for kind in ('create', 'edit', 'access', 'create_review'):
            for width in (120, 50, 32 if kind == 'create_review' else 36):
                for late in (0, 2):
                    with self.subTest(kind=kind, width=width, late=late):
                        self.late = late
                        shown = self.frames_of(f'{kind}_{width}')
                        terminal.respond_approval(self.entry, shown['id'], run=self.run_tmux, choice=2)
                        self.assertEqual(self.keys, ['Down', 'Enter'])

    def test_another_footer_after_down_gets_no_enter(self):
        for name, old, new in (
                ('create_120', '  ↑/↓ navigate · tab amend · f full diff', '  ↑/↓ Navigate · tab Amend · f full diff'),
                ('create_120', '  ↑/↓ navigate · tab amend · f full diff', '  ↑/↓ navigate · f full diff'),
                ('create_36', '\n  f full diff', '\n  y yes to all'),
                ('create_review_120', ' · ctrl+r review', '')):
            with self.subTest(name=name, new=new):
                shown = self.frames_of(name)
                self.frames[1] = replaced(self.frames[1], old, new)
                with self.assertRaises(RuntimeError):
                    terminal.respond_approval(self.entry, shown['id'], run=self.run_tmux, choice=2)
                self.assertEqual(self.keys, ['Down'])


class FooterPlaceTests(ChooserHarness):
    """Review r1: only the rows right under the chooser are its footer, and each redraw is one exact screen."""

    @staticmethod
    def with_chat(text, *chat):
        """The screen with chat lines in its first rows, so the chooser stays where it is."""
        lines = text.splitlines()
        lines[1:1 + len(chat)] = chat
        return '\n'.join(lines)

    def test_a_footer_in_the_chat_does_not_count(self):
        for chat in (('  ↑/↓ navigate · tab amend', '  f full diff'), ('  ↑/↓ navigate · f full diff',)):
            for name, choice, keys in (('create_36', 2, ['Down', 'Enter']), ('create_120', 2, ['Down', 'Enter'])):
                with self.subTest(chat=chat, name=name):
                    first, after = (self.with_chat(screen(n), *chat) for n in (name, f'{name}_no'))
                    footer = terminal.agy_amend_footer(card(first), first)
                    self.assertEqual(footer['at'], card(first)['_agy_rows_at'][-1] + 2)
                    shown = self.show(name, first)
                    self.frames = [first, after]
                    terminal.respond_approval(self.entry, shown['id'], run=self.run_tmux, choice=choice)
                    self.assertEqual(self.keys, keys)

    def test_a_footer_wider_than_the_pane_is_not_agys(self):
        for name, rows, whole in (
                ('four_36', '  ↑/↓ navigate · tab amend\n  ctrl+g edit/expand command',
                 '  ↑/↓ navigate · tab amend · ctrl+g edit/expand command'),
                ('create_36_no', '  ↑/↓ navigate · tab amend\n  f full diff', '  ↑/↓ navigate · tab amend · f full diff')):
            with self.subTest(name=name):
                self.assertFalse(card(replaced(screen(name), rows, whole))['actionable'])

    def test_a_redraw_is_one_exact_screen(self):
        # Both ways between Yes and No, at each width where a footer takes 1 to 4 rows, in a full pane and one with
        # blank rows below: only that screen passes, and one other line anywhere below the chooser refuses.
        diff = ['Create file', '─' * 60, '', 'a.txt  +1', '', '  1  +  A', '', 'Allow creation of this file?']
        yes_text, no_text = ('  ↑/↓ navigate · f full diff · ctrl+r review',
                             '  ↑/↓ navigate · tab amend · f full diff · ctrl+r review')
        for width in (60, 50, 36, 28, 26):
            for full in (True, False):
                drawn = [terminal._agy_footer_rows(text, width) for text in (yes_text, no_text)]
                self.assertLessEqual(abs(len(drawn[0]) - len(drawn[1])), 1)
                screens, places = [], []
                for row, rows in enumerate(drawn):
                    head = [f'chat {n}' for n in range(8)] + diff
                    marks = ['> 1. Yes', '  2. No'] if row == 0 else ['  1. Yes', '> 2. No']
                    lines = [*head, *marks, '', *rows, 'esc to cancel']
                    lines = lines[-20:] if full else [*lines, *[''] * (30 - len(lines))]
                    screens.append(lines)
                    places.append([lines.index(mark) for mark in marks])
                for a, b in ((0, 1), (1, 0)):
                    at = places[a][-1] + 2
                    footer = {'at': at, 'height': len(drawn[a]), 'rows': dict(zip(places[a], drawn))}
                    base, after = ('\n'.join(lines) for lines in (screens[a], screens[b]))
                    with self.subTest(width=width, full=full, a=a):
                        def moved(text):
                            return terminal.agy_cursor_moved(base, text, set(places[a]), footer)
                        self.assertTrue(moved(base))
                        self.assertTrue(moved(after))
                        for line in range(places[b][0], len(screens[b])):
                            other = [*screens[b]]
                            other[line] = 'TAMPERED'
                            self.assertFalse(moved('\n'.join(other)), line)


class OtherHintTests(unittest.TestCase):
    def test_the_queue_footer(self):
        for name in ('queue_120', 'queue_36'):
            with self.subTest(name=name):
                text = screen(name)
                self.assertIs(terminal.antigravity_stop_state(text), True)
                self.assertIsNotNone(terminal.antigravity_input_box(text.splitlines(), busy_ok=True))
                for other in ('  press ↑ to edit queued message ', '  Press ↑ to edit queued messages', '  press up to edit queued messages'):
                    self.assertIsNone(terminal.antigravity_stop_state(
                        replaced(text, '  press ↑ to edit queued messages', other)))
        self.assertEqual(footers.antigravity_mode_screen(styled('queue_120'))['mode'], 'auto')

    def test_the_slash_menu(self):
        rows = {width: screen(f'menu_{width}').splitlines() for width in (120, 36)}
        self.assertTrue(terminal.antigravity_command_screen_ready(rows[120], '/model'))
        self.assertFalse(terminal.antigravity_command_screen_ready(rows[36], '/model'))
        self.assertTrue(terminal.antigravity_command_screen_ready(rows[36], '/model', allow_narrow_legend=True))
        mixed = [row.replace('enter select', 'enter Select') for row in rows[120]]
        self.assertFalse(terminal.antigravity_command_screen_ready(mixed, '/model'))

    def test_the_model_picker(self):
        for width in (120, 50):
            with self.subTest(width=width):
                text = screen(f'panel_model_{width}')
                self.assertTrue(model_picker.antigravity_open(text))
                self.assertIsNotNone(model_picker.antigravity_panel(text))
                self.assertIsNone(model_picker.antigravity_panel(replaced(text, 'enter select', 'enter Select')))

    def test_the_picker_hints_that_1_6_7_was_not_captured_with(self):
        """The role and locked hints in lower case: made from the older captures, not seen on 1.6.7."""
        for path in sorted((FIXTURES / 'antigravity_1.6.4_orchestrator_picker').glob('*.ansi')):
            old = plain(path.read_text(encoding='utf-8'))
            new = re.sub(r'(?ms)^Keyboard: .*?Go Back$', lambda m: terminal.agy_hints(m.group())[1], old)
            with self.subTest(name=path.name):
                self.assertEqual(model_picker.antigravity_panel(new) is None, model_picker.antigravity_panel(old) is None)

    def test_captured_panels(self):
        for name in ('help', 'effort', 'tasks', 'hooks', 'rewind', 'context', 'model'):
            for width in (120, 50):
                with self.subTest(name=name, width=width):
                    view = terminal.antigravity_panel_view(screen(f'panel_{name}_{width}').splitlines())
                    if name == 'tasks' and width == 50:  # its hints wrap; refused with the older spelling too
                        self.assertIsNone(view)
                    else:
                        self.assertEqual(view['name'], name)

    def test_the_other_panels_in_lower_case(self):
        """The 1.5.28 panels with only their hint rows in lower case, as 1.6.7 words them."""
        seen = 0
        for path in sorted((FIXTURES / 'antigravity_1.5.28_commands' / 'panels').glob('*.txt')):
            rows = [line.rstrip() for line in path.read_text(encoding='utf-8').splitlines()]
            old = terminal.antigravity_panel_view(rows)
            new = [terminal.agy_hints(row)[1] if re.search(r'↑/↓ |←/→ Effort|esc (?:Cancel|Close|Go|Exit|Dismiss)', row) else row
                   for row in rows]
            with self.subTest(name=path.stem):
                view = terminal.antigravity_panel_view(new)
                self.assertEqual((view['name'], view['keys']), (old['name'], old['keys']))
                seen += new != rows
        self.assertGreater(seen, 15)

    def test_the_trust_prompt(self):
        text = plain(styled('trust_120_joined'))
        self.assertTrue(tab_tidy._agy_trust(text))
        self.assertFalse(tab_tidy._agy_trust(replaced(text, 'enter confirm', 'enter Confirm')))


if __name__ == '__main__':
    unittest.main()

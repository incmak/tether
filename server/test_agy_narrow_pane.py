"""B1544: Tether answers Antigravity's choosers in panes of 36 and 48 columns, exactly as agy 1.6.4 draws them there
(fixtures/antigravity_1.6.4_narrow), and still refuses every footer it cannot name."""
import unittest_isolated  # noqa: F401

from pathlib import Path
import re
import unittest

import terminal_input as terminal
from prompt_actions import plain
from test_agy_file_approval import ChooserHarness

FOLDER = Path(__file__).with_name('fixtures') / 'antigravity_1.6.4_narrow'
REJECT = {'command_four': 4, 'command_short': 2, 'create': 2, 'edit': 2, 'access': 2, 'denied': 4, 'mcp': 4, 'url': 4}
FROM_TRANSCRIPT = ('command_short', 'mcp', 'url')  # the screen alone gives these no Approve
COMMAND_FOOTER = '  ↑/↓ Navigate · tab Amend · ctrl+g edit/expand command'


def screen(name):
    return '\n'.join(line.rstrip() for line in plain((FOLDER / f'{name}.ansi').read_text()).splitlines())


def card(text):
    return terminal.approval(text, agent='antigravity')


def footer(text, row):
    """The screen with another footer row."""
    changed = re.sub(r'(?m)^  ↑/↓ Navigate.*$', lambda _: row, text, count=1)
    assert changed != text, row
    return changed


class NarrowPaneTests(unittest.TestCase):
    def test_every_chooser_is_answerable_at_36_and_48(self):
        for name, reject in REJECT.items():
            for width in (36, 48):
                with self.subTest(name=name, width=width):
                    found = card(screen(f'{name}_{width}'))
                    self.assertTrue(found['actionable'])
                    self.assertEqual(found['answers'],
                                     {'approve': None if name in (*FROM_TRANSCRIPT, 'command_four', 'denied') else 1, 'reject': reject})

    def test_the_command_footer_counts_only_as_the_pane_cuts_it(self):
        for width in (36, 48):
            text = screen(f'command_four_{width}')
            shown = COMMAND_FOOTER[:width].rstrip()
            self.assertEqual(len(shown), width - 1)
            self.assertIn(f'\n{shown}\n', text)
            for row in (shown[:-1], shown[:-1] + 'x', shown + '!', COMMAND_FOOTER[:20], '  ↑/↓ Navigate · y yes to all',
                        '  ↑/↓ Navigate · tab Amend'):
                with self.subTest(width=width, row=row):
                    self.assertFalse(card(footer(text, row))['actionable'])

    def test_a_short_row_is_a_cut_only_where_a_blank_is_dropped(self):
        spec = terminal.AGY_CHOOSERS[terminal.AGY_COMMAND_QUESTION]
        for width in range(30, len(COMMAND_FOOTER)):
            with self.subTest(width=width):
                self.assertEqual(terminal._agy_footer(spec, COMMAND_FOOTER[:width].rstrip(), width), {None})
                self.assertEqual(terminal._agy_footer(spec, COMMAND_FOOTER[:width - 1].rstrip(), width),
                                 {None} if COMMAND_FOOTER[width - 1] == ' ' else set())
        self.assertEqual(terminal._agy_footer(spec, COMMAND_FOOTER[:36].rstrip(), None), set())

    def test_the_mcp_and_url_choosers_take_no_cut_footer(self):
        for name in ('mcp', 'url'):
            for width in (36, 48):
                with self.subTest(name=name, width=width):
                    self.assertFalse(card(footer(screen(f'{name}_{width}'), COMMAND_FOOTER[:width].rstrip()))['actionable'])

    def test_the_diff_footer_on_two_rows(self):
        for name in ('create_36_no', 'edit_36_no', 'create_full_36_no', 'edit_full_36_no'):
            text = screen(name)
            self.assertEqual(card(text)['answers'], {'approve': 1, 'reject': 2})
            changes = {'another second row': text.replace('\n  f full diff', '\n  y yes to all'),
                       'only the first row': text.replace('\n  f full diff', ''),
                       'a row between': text.replace('\n  f full diff', '\n  y yes to all\n  f full diff'),
                       'yes selected': text.replace('  1. ', '> 1. ', 1).replace('> 2. ', '  2. ', 1)}
            for change, other in changes.items():
                with self.subTest(name=name, change=change):
                    self.assertNotEqual(other, text)
                    self.assertFalse(card(other)['actionable'])
        # A pane that is wide enough shows the footer on one row, so two rows there are unknown.
        wide = screen('create_48_no')
        two = wide.replace(' · f full diff', '\n  f full diff')
        self.assertNotEqual(two, wide)
        self.assertTrue(card(wide)['actionable'])
        self.assertFalse(card(two)['actionable'])

    def test_the_request_head_counts_only_as_captured_at_its_width(self):
        texts = {width: screen(f'command_short_{width}') for width in terminal.AGY_SPLIT_HEAD}
        for width, text in texts.items():
            head = '\n'.join(terminal.AGY_SPLIT_HEAD[width])
            self.assertTrue(card(text)['actionable'])
            for other in {'\n'.join(rows) for rows in terminal.AGY_SPLIT_HEAD.values()} - {head}:
                with self.subTest(width=width, other=other):
                    self.assertFalse(card(text.replace(head, other, 1))['actionable'])
            with self.subTest(width=width, other='text'):
                self.assertFalse(card(text.replace(head, head + '\nrm -rf ~', 1))['actionable'])
        blank = screen('command_short_48').replace('permission for:\n', 'permission for:\n\n', 1)
        self.assertFalse(card(blank)['actionable'])

    def test_a_wrapped_row_breaks_only_where_agy_breaks_it(self):
        text = screen('denied_36')
        broken = "commands that start with 'touch'\nin this conversation"
        self.assertIn(broken, text)
        for other in ("commands that start with 'touch' in\nthis conversation", "commands that start with\n'touch' in this conversation"):
            with self.subTest(other=other):
                self.assertFalse(card(text.replace(broken, other, 1))['actionable'])

    def test_the_task_count_in_the_last_row(self):
        text = screen('tasks_120')
        self.assertIn(' · 1 task(s) · /tasks · ⚑ 1 needs you', text)
        self.assertTrue(card(text)['actionable'])
        for old, new in (('1 task(s)', '1 rule(s)'), ('/tasks', '/yolos'), ('1 task(s)', 'x task(s)')):
            with self.subTest(new=new):
                self.assertFalse(card(text.replace(f'{old}', new, 1))['actionable'])


class NarrowKeyTests(ChooserHarness):
    """Down and Enter on the real frames before and after Down."""

    def frames_of(self, name):
        first, after = screen(name), screen(f'{name}_no')
        shown = self.show(name, first)
        self.frames = [first, after]
        return shown

    def answer(self, shown, **kwargs):
        terminal.respond_approval(self.entry, shown['id'], run=self.run_tmux, **kwargs)

    def test_deny_follows_the_footer_to_two_rows(self):
        for name in ('create_36', 'edit_36', 'create_full_36', 'edit_full_36', 'create_48', 'edit_48'):
            for late in (0, 2):
                with self.subTest(name=name, late=late):
                    self.late = late
                    self.answer(self.frames_of(name), choice=2)
                    self.assertEqual(self.keys, ['Down', 'Enter'])

    def test_approve_from_the_second_row_follows_it_back(self):
        for name in ('create_36', 'create_full_36'):
            with self.subTest(name=name):
                first, after = screen(name), screen(f'{name}_no')
                shown = self.show(name, after)
                self.assertEqual(self.keys, [])
                real = self.run_tmux

                def run(command, **kwargs):
                    if command[1] == 'capture-pane':
                        self.frames = [first if 'Up' in self.keys else after]
                    return real(command, **kwargs)
                terminal.respond_approval(self.entry, shown['id'], action='approve', run=run)
                self.assertEqual(self.keys, ['Up', 'Enter'])

    def test_any_other_change_after_down_gets_no_enter(self):
        changes = {'another request': lambda text: text.replace('+  B=2', '+  B=3'),
                   'another second row': lambda text: text.replace('\n  f full diff', '\n  y yes to all'),
                   'one row more above': lambda text: 'new\n' + text.removesuffix('\n').rpartition('\n')[0],
                   'the footer of row 1': lambda text: text.replace(' · tab Amend\n  f full diff', ' · f full diff')}
        for name in ('create_36', 'create_full_36'):
            for change, make in changes.items():
                with self.subTest(name=name, change=change):
                    shown = self.frames_of(name)
                    other = make(self.frames[1])
                    self.assertNotEqual(other, self.frames[1])
                    self.frames[1] = other
                    with self.assertRaises(RuntimeError):
                        self.answer(shown, choice=2)
                    self.assertEqual(self.keys, ['Down'])


if __name__ == '__main__':
    unittest.main()

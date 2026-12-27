"""Codex shell mode (B1287): a draft that starts with "!" turns the marker "›" into a red "!" and puts "Shell mode" on
the right of the hint row. Real captures: fixtures/codex_0.172.0_shell_mode/ (no rules around the box),
codex_0.177.3_shell_mode/ (shell_filled_*: the filled box), and shell-60.ansi in codex_*_empty_status/ (no status
row)."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from own_time import own_time

import codex_queue
import terminal_input as terminal

ALL = Path(__file__).parent / 'fixtures'
FIXTURES = ALL / 'codex_0.177.3_shell_mode'
ENTRY = {'id': '%1', 'agent': 'codex', 'agent_version': '0.177.3'}
LONG = '!echo ' + ' '.join(f'word{n:02}' for n in range(1, 41)) + ' done'
WORDS = '!echo ' + 'word ' * 30 + 'end'
TALL = '!echo tall\n' + '\n'.join(f'echo {n}' for n in range(16))
FILL = '!' + 'x' * 111 + ' ' + 'a' * 5
DRAFTS = {
    'shell_draft_120col': '!echo hi', 'shell_draft_59col': '!echo hi', 'shell_draft_40col': '!echo during',
    'shell_draft_busy_shell_120col': '!echo during', 'shell_draft_busy_shell_59col': '!echo during',
    'shell_draft_busy_shell_40col': '!echo during', 'shell_leading_space_120col': '! echo hi',
    'shell_long_120col': LONG, 'shell_long_59col': LONG, 'shell_long_40col': LONG,
    'shell_mention_120col': '!cat @README.md', 'shell_two_lines_120col': '!echo a\necho b',
    'shell_fill_120col': FILL, 'shell_fill_wrap_120col': FILL + 'a',
    'shell_filled_no_status_busy_120col': '!echo shell-ok', 'shell_filled_no_status_long_60col': WORDS,
    'shell_filled_tall_120col': TALL, 'shell_filled_long_120col': WORDS,
    'shell_pulled_busy_120col': '!echo queued-one', 'shell_pulled_two_lines_busy_120col': '!echo a\necho b',
}
EMPTY = ('shell_empty_120col', 'shell_empty_40col', 'shell_empty_busy_120col')
BUSY = tuple(name for name in (*DRAFTS, *EMPTY) if 'busy' in name)
RED = '\x1b[38;5;9m'


def screen(name):
    return (FIXTURES / f'{name}.ansi').read_text(encoding='utf-8')


def columns(name):
    return int(name.rsplit('_', 1)[1].removesuffix('col'))


def plain_rows(styled):
    return terminal.ANSI_SGR.sub('', styled).splitlines()


def shell_row(styled):
    return max(index for index, row in enumerate(plain_rows(styled)) if row.startswith('!'))


class Pane:
    """A Codex pane that shows one frame until a key or a paste moves it to the next."""

    def __init__(self, *frames, width=120):
        self.frames, self.width, self.keys, self.pasted = list(frames), width, [], 0

    def __call__(self, command, **_):
        text = ''
        if command[1] in ('send-keys', 'paste-buffer'):
            if command[1] == 'send-keys':
                self.keys.append(command[-1])
            else:
                self.pasted += 1
            if len(self.frames) > 1:
                self.frames.pop(0)
        elif command[1] == 'display':
            text = f'{self.width}\n'
        elif command[1] == 'capture-pane':
            text = self.frames[0] if '-e' in command else terminal.ANSI_SGR.sub('', self.frames[0])
            if 'tether-width=#{pane_width}' in command:
                text += f'tether-width={self.width}\n'
        return subprocess.CompletedProcess(command, 0, text, '')


class ShellModeRead(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(terminal, 'small_pane_reason', return_value=None))

    def read(self, styled, width, **options):
        return terminal.prompt_draft(ENTRY, Pane(styled, width=width), **options)

    def test_a_shell_draft_reads_as_typed(self):
        for name, message in DRAFTS.items():
            with self.subTest(name):
                draft = self.read(screen(name), columns(name))
                self.assertTrue(draft.complete)
                self.assertTrue(draft[0].startswith('!'))
                self.assertTrue(terminal._pending_draft(draft, message))
                # The same text without the "!" is a message for the model, and another command is another draft.
                self.assertFalse(terminal._pending_draft(draft, message[1:]))
                self.assertFalse(terminal._pending_draft(draft, '!' + message))
                self.assertFalse(terminal._pending_draft(draft, message + 'x'))

    def test_an_empty_shell_box_is_never_an_empty_box(self):
        # A message pasted there would run in the shell.
        for name in EMPTY:
            with self.subTest(name):
                styled, width = screen(name), columns(name)
                self.assertEqual(list(self.read(styled, width)), ['!'])
                if name not in BUSY:  # test_an_idle_guard_refuses_a_busy_shell_draft
                    self.assertEqual(self.read(styled, width, read_only=True), ['!'])
                self.assertEqual(self.read(styled, width, raw_codex=True), ['!'])
                lines = plain_rows(styled)
                self.assertFalse(codex_queue._composer_empty(ENTRY, styled, lines, shell_row(styled), width))
                pane = Pane(styled, width=width)
                with self.assertRaises(terminal.DraftError):
                    terminal.empty_prompt(ENTRY, pane)
                self.assertEqual(pane.keys, [])

    def test_raw_rows_keep_the_shell_marker(self):
        self.assertEqual(self.read(screen('shell_draft_120col'), 120, raw_codex=True), ['!echo hi'])
        self.assertEqual(self.read(screen('shell_leading_space_120col'), 120, raw_codex=True), ['! echo hi'])
        self.assertEqual(self.read(screen('shell_two_lines_120col'), 120, raw_codex=True), ['!echo a', 'echo b'])

    def test_the_footer_verifies_the_shell_row(self):
        for name in (*DRAFTS, *EMPTY):
            with self.subTest(name):
                styled, width = screen(name), columns(name)
                self.assertEqual(terminal.codex_composer_row(plain_rows(styled), width), shell_row(styled))
                self.assertEqual(terminal.codex_composer_start(styled, width), shell_row(styled))

    def test_working_only_while_the_queue_hint_shows(self):
        for name in (*DRAFTS, *EMPTY, 'idle_120col', 'idle_after_120col'):
            with self.subTest(name):
                self.assertEqual(terminal.codex_screen_working('\n'.join(plain_rows(screen(name)))), name in BUSY)

    def test_an_idle_guard_refuses_a_busy_shell_draft(self):
        self.assertEqual(self.read(screen('shell_draft_120col'), 120, read_only=True), ['!echo hi'])
        for name in BUSY:
            with self.subTest(name), self.assertRaises(RuntimeError):
                self.read(screen(name), columns(name), read_only=True)

    def test_the_exact_read_for_a_restart_keeps_the_marker(self):
        def read(name):
            return terminal._captured_draft(ENTRY, Pane(screen(name)), screen(name), read_only=True, exact=True,
                                            pane_width=120)

        self.assertEqual(read('shell_draft_120col'), ['!echo hi'])
        with self.assertRaises(terminal.DraftError):
            read('shell_two_lines_120col')

    def test_the_status_check_finds_the_shell_box(self):
        lines = '\n'.join(plain_rows(screen('shell_draft_120col')))
        clock = 1000.0
        entry = dict(ENTRY, id='%b1287')
        for _ in range(3):
            clock += terminal.ATTENTION_DELAY + 1
            self.assertIsNone(terminal.attention(entry, lines, False, now=clock))

    def test_a_screen_that_does_not_prove_shell_mode_is_refused(self):
        good = screen('shell_draft_120col')
        rows = good.rstrip('\n').split('\n')
        marker, hint = shell_row(good), len(rows) - 1

        def changed(index, old, new):
            self.assertIn(old, rows[index])
            return '\n'.join([*rows[:index], rows[index].replace(old, new, 1), *rows[index + 1:]]) + '\n'

        bad = {
            'no label': changed(hint, 'Shell mode', '          '),
            'plain label': changed(hint, RED + 'Shell mode', '\x1b[39mShell mode'),
            'other label color': changed(hint, RED + 'Shell mode', '\x1b[38;5;2mShell mode'),
            'unknown word beside the label': changed(hint, 'Shell mode', 'Shell mode · New'),
            'label not at the right edge': changed(hint, '   ' + RED, ' ' + RED),
            'plain marker': changed(marker, RED + '!', '\x1b[39m!'),
            'marker not bold': changed(marker, '\x1b[1m' + RED + '!', RED + '!'),
            'usual marker with the shell label': changed(marker, '!', '›'),
        }
        for case, styled in bad.items():
            with self.subTest(case):
                with self.assertRaises(RuntimeError):
                    self.read(styled, 120)
                self.assertIsNone(terminal.codex_composer_start(styled, 120))
        with self.subTest('another pane width'), self.assertRaises(RuntimeError):
            self.read(good, 121)

    def test_a_shell_label_inside_the_fill_is_draft_text(self):
        # A filled box ends where the next row resets the background. With no status row that is the hint row itself,
        # so a "Shell mode" row still inside the fill can be a row of the draft.
        for name in ('shell_filled_no_status_busy_120col', 'shell_filled_no_status_long_60col',
                     'shell_filled_tall_120col'):
            with self.subTest(name):
                styled = screen(name)
                self.assertEqual(styled.count('\x1b[49m'), 1)
                self.assertEqual(self.read(styled, columns(name))[0][0], '!')
                with self.assertRaises(RuntimeError):
                    self.read(styled.replace('\x1b[49m', ''), columns(name))

    def test_plan_and_goal_labels_beside_the_shell_label_are_read(self):
        # rust-v0.177.3 passive_hints.rs: "Shell mode", then the mode, then the warnings, joined by " · ".
        good = screen('shell_draft_120col')
        warnings = ' · ⚠ 3 warnings · f2 to view'
        for right in ('', warnings, ' · Plan mode', ' · Plan mode (shift+tab to cycle)' + warnings,
                      ' · Pursuing goal (5m)' + warnings, ' · ⚠ 3 · f2', ' · ⚠ 3'):
            for left in ('', '  tab to queue message', '  tab to queue message · esc to interrupt'):
                with self.subTest(left=left, right=right):
                    gap = ' ' * (119 - len(left) - len('Shell mode' + right))
                    hint = f'{left}{gap}{RED}Shell mode\x1b[39m{right}'
                    styled = '\n'.join([*good.rstrip('\n').split('\n')[:-1], hint]) + '\n'
                    self.assertEqual(list(self.read(styled, 120)), ['!echo hi'])
                    self.assertIs(terminal.codex_screen_working('\n'.join(plain_rows(styled))), bool(left))

    def test_a_shell_command_opens_no_menu(self):
        # In shell mode Codex keeps its "@" menu closed, and an added space would become part of the command.
        self.assertEqual(terminal.codex_menu_text('!cat @README.md'), '')
        self.assertEqual(terminal.codex_paste_text('!cat @README.md'), '!cat @README.md')
        self.assertEqual(terminal.codex_menu_text('see @README.md'), 'mention')


class ShellModeSend(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(terminal, 'verify'))
        self.enterContext(patch.object(terminal, 'small_pane_reason', return_value=None))
        self.now = 0.0

        def sleep(seconds):
            self.now += seconds

        self.enterContext(own_time(terminal, sleep=sleep, monotonic=lambda: self.now))

    def test_a_shell_command_is_sent_with_one_enter(self):
        for name in ('shell_draft_120col', 'shell_leading_space_120col', 'shell_long_120col', 'shell_mention_120col',
                     'shell_two_lines_120col', 'shell_fill_120col', 'shell_fill_wrap_120col'):
            with self.subTest(name):
                pane = Pane(screen('idle_120col'), screen(name), screen('idle_after_120col'))
                terminal.submit(ENTRY, DRAFTS[name], pane)
                self.assertEqual((pane.pasted, pane.keys), (1, ['Enter']))

    def test_other_versions_send_too(self):
        def load(version, folder, name):
            return (ALL / f'codex_{version}_{folder}' / f'{name}.ansi').read_text(encoding='utf-8')

        for version, folder, empty, draft, message, width in (
                ('0.172.0', 'shell_mode', 'idle_120col', 'shell_draft_120col', '!echo hi', 120),
                ('0.177.3', 'empty_status', 'empty-60', 'shell-60', '!ls', 60),
                ('0.180.0', 'empty_status', 'empty-60', 'shell-60', '!ls', 60),
                ('0.199.0', 'empty_status', 'empty-60', 'shell-60', '!ls', 60)):  # Not in CODEX_EXACT_WRAP_VERSIONS.
            source = '0.180.0' if version == '0.199.0' else version
            with self.subTest(version=version):
                box = load(source, folder, empty)
                pane = Pane(box, load(source, folder, draft), box, width=width)
                terminal.submit(dict(ENTRY, agent_version=version), message, pane)
                self.assertEqual((pane.pasted, pane.keys), (1, ['Enter']))

    def test_an_unlisted_version_refuses_what_it_cannot_check_before_the_paste(self):
        # Tether knows the exact wrap of the listed versions only, so a wrapped command is refused as a message is.
        entry = dict(ENTRY, agent_version='0.199.0')
        pane = Pane(screen('idle_120col'))
        with self.assertRaises(RuntimeError):
            terminal.submit(entry, LONG, pane)
        self.assertEqual((pane.pasted, pane.keys), (0, []))
        # "!echo hi" as text after the usual marker is a message for the model there too.
        idle = screen('idle_120col')
        pane = Pane(idle, idle.replace('\x1b[2mAsk Codex to do anything\x1b[0m', '!echo hi'))
        with self.assertRaises(terminal.DraftUnverified):
            terminal.submit(entry, '!echo hi', pane)
        self.assertNotIn('Enter', pane.keys)

    def test_an_upload_path_in_a_command_is_one_paste(self):
        path = f'{terminal.uploads.ROOT}/a.png'
        shown = screen('shell_draft_120col').replace('echo hi', f'file {path}')
        pane = Pane(screen('idle_120col'), shown, screen('idle_after_120col'))
        terminal.submit(ENTRY, f'!file {path}', pane)
        self.assertEqual((pane.pasted, pane.keys), (1, ['Enter']))

    def test_a_shell_command_is_sent_while_a_command_runs(self):
        pane = Pane(screen('busy_shell_idle_box_120col'), screen('shell_draft_busy_shell_120col'),
                    screen('busy_shell_idle_box_120col'))
        terminal.submit(ENTRY, '!echo during', pane)
        self.assertEqual((pane.pasted, pane.keys), (1, ['Enter']))

    def test_a_plain_message_never_runs_in_the_shell(self):
        # The box shows "!echo hi" after Tether pasted "echo hi": someone typed the "!".
        pane = Pane(screen('idle_120col'), screen('shell_draft_120col'))
        with self.assertRaises(terminal.DraftUnverified):
            terminal.submit(ENTRY, 'echo hi', pane)
        self.assertNotIn('Enter', pane.keys)

    def test_a_shell_command_never_goes_to_the_model(self):
        # With shell commands turned off Codex keeps "!echo hi" as text after its usual marker.
        idle = screen('idle_120col')
        text = idle.replace('\x1b[2mAsk Codex to do anything\x1b[0m', '!echo hi')
        self.assertNotEqual(text, idle)
        pane = Pane(idle, text)
        with self.assertRaises(terminal.DraftUnverified):
            terminal.submit(ENTRY, '!echo hi', pane)
        self.assertNotIn('Enter', pane.keys)

    def test_codex_would_not_run_these_so_nothing_is_typed(self):
        for message in ('!', '!  ', '!echo ' + 'x' * 995):
            with self.subTest(length=len(message)):
                pane = Pane(screen('idle_120col'))
                with self.assertRaises(terminal.DraftError):
                    terminal.submit(ENTRY, message, pane)
                self.assertEqual((pane.pasted, pane.keys), (0, []))

    def test_clear_leaves_shell_mode(self):
        pane = Pane(screen('shell_draft_120col'), screen('shell_draft_120col'), screen('shell_empty_120col'),
                    screen('idle_120col'))
        terminal.clear_draft(ENTRY, pane, expect=['!echo hi'])
        self.assertEqual(pane.keys, ['C-e', 'C-u', 'BSpace'])


if __name__ == '__main__':
    unittest.main()

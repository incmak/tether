"""Codex drafts with emoji of several code points, read from Codex's own output (B1677)."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from own_time import own_time

import codex_cells
import paths
import terminal_input
from test_tmux_isolation import private_tmux

FIXTURES = Path(__file__).with_name('fixtures') / 'codex_vs16_draft'
SENDS = {path.stem: json.loads(path.read_text(encoding='utf-8')) for path in sorted(FIXTURES.glob('*.json'))}
HEARTS = '0.177.3_60_plain-vs16'
NEXT = Path(__file__).with_name('fixtures') / 'codex_vs16_next'
CAPTURE = [paths.TMUX, 'capture-pane', '-e', '-p', '-t', '%1', ';', 'display-message', '-p', '-t', '%1',
           codex_cells.WIDTH_FORMAT]


def drop_kept(case):
    """End the copies that a test left for a next send."""
    def drop():
        for pane, kept in list(codex_cells._KEPT.items()):
            if (cells := codex_cells.take(pane, kept.tmux)) is not None:
                cells.close()
    case.addCleanup(drop)


def entry(name):
    return {'id': '%1', 'agent': 'codex', 'agent_version': name.split('_')[0]}


class Pane:
    """A tmux pane that replays one recorded send. The paste shows the draft, and Enter empties the box.

    As in tmux, output reaches the copy after the capture that shows it, during the next command."""

    def __init__(self, name, piped='0', **changes):
        self.send = {**SENDS[name], **changes}
        self.piped, self.commands, self.writer = piped, [], None
        self.screen, self.cursor, self.shown = self.send['empty'], [2, 0], self.send['shown']
        self.queue = []

    @property
    def keys(self):
        return [command[-1] for command in self.commands if command[1] == 'send-keys']

    def paste(self):
        self.draw(self.send['output'], self.send['capture'])
        self.cursor = self.send['cursor']

    def draw(self, output, screen=None):
        self.queue.append(output)
        self.screen = self.screen if screen is None else screen

    def stop(self):
        if self.writer is not None:
            self.writer.close()
            self.writer = None

    def start(self, command):
        """The program that tmux starts for a copy: it hands its input over."""
        path = shlex.split(command)[-1]
        self.writer, copy = socket.socketpair()
        with copy, socket.socket(socket.AF_UNIX) as sender:
            sender.connect(path)
            socket.send_fds(sender, [b'x'], [copy.fileno()])

    def format(self, text):
        values = {'alternate_on': 1, 'cursor_flag': self.shown, 'cursor_x': self.cursor[0],
                  'cursor_y': self.cursor[1], 'pane_width': self.send['width'],
                  'pane_height': len(self.send['start']), 'pane_pipe': self.piped}
        return re.sub(r'#\{(\w+)\}', lambda name: str(values.get(name[1], '')), text) + '\n'

    def __call__(self, command, **kwargs):
        self.commands.append(command)
        if self.writer is not None and self.queue:
            self.writer.sendall(self.queue.pop(0).encode())
        out, parts = '', [[]]
        for word in command[1:]:
            if word == ';':
                parts.append([])
            else:
                parts[-1].append(word)
        for verb, *rest in parts:
            if verb == 'pipe-pane' and '-O' in rest:
                self.queue.clear()
                self.start(rest[-1])
            elif verb == 'pipe-pane':
                self.stop()
            elif verb in ('display', 'display-message'):
                out += self.format(rest[-1])
            elif verb == 'capture-pane' and parts[0][0] == 'pipe-pane':
                out += '\n'.join(self.send['start']) + '\n'
            elif verb == 'capture-pane':
                out += self.screen if '-e' in rest else terminal_input.ANSI_SGR.sub('', self.screen)
            elif verb == 'paste-buffer':
                self.paste()
            elif verb == 'send-keys':
                self.screen, self.cursor = self.send['empty'], [2, 0]
        return subprocess.CompletedProcess(command, 0, out, '')


class CodexCellsTest(unittest.TestCase):
    def read(self, name, **changes):
        """The pane after the paste, with the copy of Codex's output."""
        pane = Pane(name, **changes)
        self.addCleanup(pane.stop)
        cells = codex_cells.Cells('%1', pane)
        self.addCleanup(cells.close)
        self.assertIsNotNone(cells.grid)
        pane.paste()
        return pane, cells

    def draft(self, name, run):
        idle = terminal_input.empty_prompt(entry(name), Pane(name)).codex_status
        return terminal_input.prompt_draft(dict(entry(name), codex_idle_status=idle), run, _size_retry=False,
                                           _blank_hint=True)

    def unchanged(self, pane, cells):
        self.assertEqual(cells.run(CAPTURE).stdout.rpartition('tether-width=')[0], pane.send['capture'])

    def test_the_draft_is_exactly_the_text_that_reached_the_box(self):
        self.assertEqual(len(SENDS), 32)
        for name, send in SENDS.items():
            with self.subTest(name):
                _, cells = self.read(name)
                draft = self.draft(name, cells.run)
                self.assertTrue(terminal_input._codex_draft_matches(draft, send['pasted']), list(draft))
                self.assertEqual(terminal_input._codex_draft_matches(draft, send['message']),
                                 send['pasted'] == send['message'])

    def test_the_rows_without_a_draft_stay_as_tmux_captured_them(self):
        # The colors too: Codex finds its filled box by them (B1681).
        for name in SENDS:
            with self.subTest(name):
                pane, cells = self.read(name)
                before, after = (run(CAPTURE).stdout.split('\n') for run in (pane, cells.run))
                self.assertEqual(len(before), len(after))
                style, plain = codex_cells._PLAIN, terminal_input.ANSI_SGR.sub
                draft = [index for index, row in enumerate(before) if plain('', row) != plain('', after[index])]
                self.assertLessEqual(len(draft), 4)
                self.assertTrue(all(abs(index - pane.send['cursor'][1]) < 4 for index in draft))
                old = new = style
                for index, rows in enumerate(zip(before[:-2], after)):
                    (was, old), (now, new) = codex_cells._styled(rows[0], old), codex_cells._styled(rows[1], new)
                    if index not in draft:
                        self.assertEqual(was, now, index)

    def test_a_newer_screen_with_the_same_cursor_is_read_before_the_comparison(self):
        for name in (HEARTS, '0.180.0_120_plain-vs16'):
            with self.subTest(name):
                pane, cells = self.read(name)
                column, row = pane.send['cursor']
                self.assertIn(' OK', cells.run(CAPTURE).stdout.split('\n')[row])
                pane.draw(f'\x1b[?2026h\x1b[{row + 1};{column}HX\x1b[0m\x1b[{row + 1};{column + 1}H\x1b[?2026l')
                draft = self.draft(name, cells.run)
                self.assertTrue(terminal_input._codex_draft_matches(draft, 'See @sam❤️❤️❤️ OX'), list(draft))

    def test_output_that_does_not_end_leaves_the_capture_unchanged(self):
        pane, cells = self.read(HEARTS)
        with patch.object(codex_cells, 'SYNC_WAIT', .05):
            pane.queue += ['\x1b[0m'] * 100000
            self.unchanged(pane, cells)

    def test_a_tmux_error_while_reading_leaves_the_capture_unchanged(self):
        pane, cells = self.read(HEARTS)
        with patch.object(cells, '_text', side_effect=subprocess.TimeoutExpired('tmux', 5)):
            self.unchanged(pane, cells)

    def test_what_the_reader_does_not_know_leaves_the_capture_unchanged(self):
        output = SENDS[HEARTS]['output']
        for label, changes in {
                'an unknown control': {'output': output + '\x1b[2S'},
                'a relative cursor move': {'output': output + '\x1b[1C'},
                'a line feed': {'output': output + '\n\x1b[1;1H'},
                'a copy that starts inside a sequence': {'output': output[1:]},
                'an unfinished sequence': {'output': output + '\x1b[3'},
                'a cell past the right edge': {'output': output + '\x1b[1;60H❤️\x1b[1;1H'},
                'a cursor in another place': {'cursor': [1, 1]},
                'a hidden cursor': {'output': output + '\x1b[?25l'},
                'an unfinished frame': {'output': output + '\x1b[?2026h'},
                'a color that tmux does not write': {'output': output + '\x1b[38;9mx\x1b[1;1H'},
                'another height': {'start': SENDS[HEARTS]['start'][1:]}}.items():
            with self.subTest(label):
                self.unchanged(*self.read(HEARTS, **changes))

    def test_a_pane_that_changed_its_width_leaves_the_capture_unchanged(self):
        pane, cells = self.read(HEARTS)
        pane.send['width'] += 1
        self.unchanged(pane, cells)

    def test_a_copy_that_ended_leaves_the_capture_unchanged(self):
        pane, cells = self.read(HEARTS)
        pane.stop()
        self.unchanged(pane, cells)
        cells.close()  # Another copy may have replaced ours, so close leaves it.
        self.assertNotIn([paths.TMUX, 'pipe-pane', '-t', '%1'], pane.commands)

    def test_a_copy_that_the_user_started_stays(self):
        pane = Pane(HEARTS, piped='1')
        cells = codex_cells.Cells('%1', pane)
        pane.paste()
        self.unchanged(pane, cells)
        cells.close()
        self.assertFalse([command for command in pane.commands if 'pipe-pane' in command])

    def test_an_emoji_under_the_draft_start_is_unknown_until_codex_draws_there(self):
        text = lambda row: row and ''.join(ch for ch, _ in row).rstrip()
        grid = codex_cells.Grid(['a ❤️ b', '1️⃣', '🇺🇸'], 8, 1)
        self.assertEqual([grid.row(0), grid.row(1), grid.row(2)], [None] * 3)
        grid.feed('\x1b[0m\x1b[1;1Ha ❤️\x1b[1;5H b\x1b[K\x1b[2;1H')
        self.assertEqual([text(grid.row(0)), grid.row(1)], ['a ❤️ b', None])
        grid.feed('\x1b[2;2H b\x1b[K\x1b[2;1H')
        self.assertIsNone(grid.row(1))  # The digit is a part of the emoji, so it is not known either.

    def test_a_row_that_stays_keeps_its_colors_after_a_corrected_row(self):
        lines = ['\x1b[31mab', '❤️ c', 'd\x1b[39m']
        pane, cells = self.read(HEARTS)
        cells.grid = codex_cells.Grid(lines, 8, 1)
        cells.grid.feed('\x1b[0m\x1b[1;1Hxy\x1b[1;3H\x1b[K\x1b[1;1H')
        size = 'tether-width=8\n'
        self.assertEqual(cells._corrected('\n'.join(lines) + '\n' + size),
                         '\n'.join(['xy', '\x1b[31m❤️ c', 'd\x1b[39m']) + '\n' + size)

    def test_half_of_a_wide_character_is_unknown(self):
        grid = codex_cells.Grid([''], 8, 1)
        grid.feed('\x1b[0m\x1b[1;1H❤️\x1b[1;1H')
        self.assertTrue(grid.row(0))
        grid.feed('\x1b[1;2Hx\x1b[1;1H')
        self.assertIsNone(grid.row(0))

    def test_only_a_character_of_several_code_points_needs_the_reader(self):
        for text in ('❤️', '🇺🇸', '👍🏽', '👩‍💻', '1️⃣', 'e\u0301'):
            self.assertTrue(codex_cells.needed(f'a {text} b'), text)
        for text in ('plain', 'naïve “日本” 👍 🎉', ''):
            self.assertFalse(codex_cells.needed(text), text)


class CodexEmojiSendTest(unittest.TestCase):
    """The whole send, from the empty box to Enter."""

    def setUp(self):
        self.enterContext(patch.object(terminal_input, 'verify'))
        self.enterContext(patch.object(terminal_input, 'small_pane_reason', return_value=None))
        self.enterContext(own_time(terminal_input))
        drop_kept(self)

    def submit(self, name, piped='0'):
        pane, folders = Pane(name, piped), []
        self.pane = pane
        self.addCleanup(pane.stop)
        make = codex_cells.tempfile.mkdtemp

        def mkdtemp(*args, **kwargs):
            folders.append(make(*args, **kwargs))
            return folders[-1]
        with patch.object(codex_cells.tempfile, 'mkdtemp', mkdtemp):
            try:
                terminal_input.submit(entry(name), pane.send['message'], pane, proof={})
            finally:
                self.assertEqual([os.path.exists(folder) for folder in folders], [False] * (piped == '0'))
                # The copy stays for the next send, which may still see a leftover character (B1689).
                self.assertEqual(pane.writer is not None, piped == '0')
                self.assertEqual('%1' in codex_cells._KEPT, piped == '0')
                if (kept := codex_cells.take('%1', pane)) is not None:
                    kept.close()
                self.assertIsNone(pane.writer)
        return pane

    def test_the_message_is_sent_once(self):
        for name, send in SENDS.items():
            if send['pasted'] == send['message']:
                with self.subTest(name):
                    self.assertEqual(self.submit(name).keys, ['Enter'])

    def test_another_text_gets_no_enter(self):
        for name, send in SENDS.items():
            if send['pasted'] != send['message']:
                with self.subTest(name):
                    with self.assertRaises(terminal_input.DraftUnverified):
                        self.submit(name)
                    self.assertEqual(self.pane.keys, [])

    def test_a_text_that_changes_after_the_first_look_gets_no_enter(self):
        # The cursor and the length stay the same (review of c57be3e7).
        make = Pane.paste

        def paste(pane):
            make(pane)
            column, row = pane.send['cursor']
            pane.draw(f'\x1b[?2026h\x1b[{row + 1};{column}HX\x1b[0m\x1b[{row + 1};{column + 1}H\x1b[?2026l')
        with patch.object(Pane, 'paste', paste), self.assertRaises(terminal_input.DraftUnverified):
            self.submit(HEARTS)
        self.assertEqual(self.pane.keys, [])

    def test_without_the_copy_tmux_does_not_prove_the_draft(self):
        # The user copies this pane's output, so Tether has only the capture.
        with self.assertRaises(terminal_input.DraftUnverified):
            self.submit(HEARTS, piped='1')
        self.assertEqual(self.pane.keys, [])
        self.assertFalse([command for command in self.pane.commands if 'pipe-pane' in command])

    def test_a_kept_copy_that_no_longer_knows_the_screen_is_replaced(self):
        # It learns that only after `take`, for example from a capture of another size (review of 4f1f20d1).
        pane = Pane(HEARTS)
        self.addCleanup(pane.stop)
        stale = codex_cells.Cells('%1', pane)
        stale.grid.lost = True
        with patch.object(codex_cells, 'take', return_value=stale):
            terminal_input.submit(entry(HEARTS), pane.send['message'], pane, proof={})
        self.assertEqual(pane.keys, ['Enter'])
        self.assertIsNone(stale.copy)
        self.assertEqual([command[1] for command in pane.commands if command[1] == 'pipe-pane'],
                         ['pipe-pane', 'pipe-pane', 'pipe-pane'])  # The stale copy, its end, the new copy.
        self.assertIsNot(codex_cells._KEPT.get('%1'), stale)


def leftover(screen):
    """The empty box as tmux 3.4 can show it: one character of the last message stays beside the placeholder."""
    changed = re.sub(r'(›(?:\x1b\[[\d;:]*m)*) ', r'\1e', screen)
    assert changed != screen
    return changed


class LeftoverTest(unittest.TestCase):
    """An empty box that shows a leftover, when no copy can correct it (B1812)."""

    def setUp(self):
        self.enterContext(patch.object(terminal_input, 'verify'))
        self.enterContext(patch.object(terminal_input, 'small_pane_reason', return_value=None))
        self.enterContext(own_time(terminal_input))
        drop_kept(self)
        self.pane = Pane(HEARTS)
        self.addCleanup(self.pane.stop)

    def repaint(self, works=True):
        def repaint(pane, run):
            if works:
                self.pane.screen = self.pane.screen.replace(leftover(self.pane.send['empty']), self.pane.send['empty'])
            return works
        return self.enterContext(patch.object(codex_cells, 'repaint', side_effect=repaint))

    def test_a_leftover_from_before_a_restart_is_cleared(self):
        self.pane.screen = leftover(self.pane.send['empty'])
        repaint = self.repaint()
        self.assertFalse(any(terminal_input.empty_prompt(entry(HEARTS), self.pane)))
        repaint.assert_called_once()

    def test_a_box_that_was_not_drawn_again_stays_refused(self):
        self.pane.screen = leftover(self.pane.send['empty'])
        self.repaint(works=False)
        with self.assertRaises(terminal_input.DraftError):
            terminal_input.empty_prompt(entry(HEARTS), self.pane)
        self.assertEqual(self.pane.keys, [])

    def test_a_draft_that_survives_the_repaint_is_refused(self):
        self.pane.screen = leftover(self.pane.send['empty'])
        with patch.object(codex_cells, 'repaint', return_value=True), self.assertRaises(terminal_input.DraftError):
            terminal_input.empty_prompt(entry(HEARTS), self.pane)

    def test_a_reader_never_starts_a_repaint(self):
        self.pane.screen = leftover(self.pane.send['empty'])
        repaint = self.repaint()
        with self.assertRaises(RuntimeError):
            terminal_input.empty_prompt(entry(HEARTS), self.pane, read_only=True)
        repaint.assert_not_called()

    def enter(self, works):
        """A send whose copy misses Codex's output after Enter, so only the raw screen is left."""
        sync, pane = codex_cells.Cells._sync, self.pane
        pane.send = {**pane.send}
        call = Pane.__call__

        def draws(self, command, **kwargs):
            result = call(self, command, **kwargs)
            if command[1] == 'send-keys':
                self.screen = leftover(self.send['empty'])
            return result
        self.repaint(works)
        with (patch.object(Pane, '__call__', draws),
              patch.object(codex_cells.Cells, '_sync', lambda cells: not pane.keys and sync(cells))):
            terminal_input.submit(entry(HEARTS), pane.send['message'], pane, proof={})

    def test_a_leftover_after_enter_does_not_hide_the_delivery(self):
        self.enter(works=True)
        self.assertEqual(self.pane.keys, ['Enter'])

    def test_without_a_repaint_the_delivery_stays_uncertain(self):
        with self.assertRaises(terminal_input.DeliveryUncertain):
            self.enter(works=False)
        self.assertEqual(self.pane.keys, ['Enter'])


class RepaintTest(unittest.TestCase):
    """`repaint` on a program that draws its screen again when the size changes, as Codex does (B1812)."""

    PROGRAM = r"""
import os, signal, sys, time
def draw(*_):
    rows = os.get_terminal_size().lines
    os.write(1, b'\x1b[H\x1b[J\x1b[%d;1Hbox %d' % (rows - 1, rows))
if sys.argv[1] == 'draws':
    signal.signal(signal.SIGWINCH, draw)
draw()
os.write(1, b'\x1b[1;1Hleftover')
while True:
    time.sleep(1)
"""

    def setUp(self):
        self.tmux = private_tmux(self, 'b1812')

    def pane(self, kind):
        program = Path(self.tmux.socket).parent / 'program.py'
        program.write_text(self.PROGRAM, encoding='utf-8')
        pane = self.tmux.tmux('new-session', '-d', '-x', '40', '-y', '9', '-P', '-F', '#{pane_id}',
                              f'exec {shlex.quote(sys.executable)} {shlex.quote(str(program))} {kind}').stdout.strip()
        deadline = time.monotonic() + 5
        while 'leftover' not in self.screen(pane) and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertIn('leftover', self.screen(pane))
        return pane

    def screen(self, pane):
        return self.tmux.tmux('capture-pane', '-p', '-t', pane).stdout

    def size(self, pane):
        """The size that the program sees."""
        device = self.tmux.tmux('display-message', '-p', '-t', pane, '#{pane_tty}').stdout.strip()
        with open(device, 'rb', buffering=0) as terminal:
            return tuple(os.get_terminal_size(terminal.fileno()))

    def test_it_clears_the_leftover_and_keeps_the_size(self):
        pane = self.pane('draws')
        self.assertTrue(codex_cells.repaint(pane, self.tmux.run))
        self.assertNotIn('leftover', self.screen(pane))
        self.assertIn('box 9', self.screen(pane))
        self.assertEqual(self.size(pane), (40, 9))

    def test_a_program_that_does_not_draw_is_not_proved(self):
        pane = self.pane('silent')
        with patch.object(codex_cells, 'REPAINT_WAIT', .1):
            self.assertFalse(codex_cells.repaint(pane, self.tmux.run))
        self.assertEqual(self.size(pane), (40, 9))

    def test_a_resize_by_tmux_meanwhile_wins(self):
        pane, run = self.pane('draws'), self.tmux.run
        self.tmux.tmux('set-option', '-g', 'window-size', 'manual')
        captures = []

        def resizing(command, **options):
            if 'capture-pane' in command:
                captures.append(command)
                if len(captures) == 2:  # Between the two size changes.
                    self.tmux.tmux('resize-window', '-t', pane, '-x', '50', '-y', '12')
            return run(command, **options)
        with patch.object(codex_cells, 'REPAINT_WAIT', .1):
            codex_cells.repaint(pane, resizing)
        self.assertEqual(self.size(pane), (50, 12))

    def test_a_pane_that_is_gone_is_not_proved(self):
        self.assertFalse(codex_cells.repaint('%99', self.tmux.run))


class KeptCopyTest(unittest.TestCase):
    """`keep`, `take` and the thread between them (B1689)."""

    def setUp(self):
        drop_kept(self)

    def cells(self):
        pane = Pane(HEARTS)
        self.addCleanup(pane.stop)
        cells = codex_cells.Cells('%1', pane)
        self.assertIsNotNone(cells.grid)
        return pane, cells

    def test_a_capture_of_another_size_ends_what_the_copy_knows(self):
        pane, cells = self.cells()
        pane.paste()
        cells.run(CAPTURE)
        self.assertIs(cells.changed, True)  # The copy knows the screen.
        pane.send['width'] += 1  # The pane grew, and Codex has not drawn yet.
        self.assertNotIn('tether-cells', cells.run(CAPTURE).stdout)
        self.assertTrue(cells.grid.lost)
        codex_cells.keep(cells, True)
        self.assertNotIn('%1', codex_cells._KEPT)
        self.assertIsNone(pane.writer)

    def test_take_right_after_keep_gets_the_copy(self):
        for _ in range(50):
            pane, cells = self.cells()
            codex_cells.keep(cells, True)
            self.assertIs(codex_cells.take('%1', pane), cells)
            self.assertIsNotNone(cells.grid)
            cells.close()
            self.assertIsNone(pane.writer)

    def test_a_copy_ends_before_a_send_can_open_another(self):
        pane, cells = self.cells()
        codex_cells.keep(cells, True)
        seen, close = [], codex_cells.Cells.close

        def closing(self):
            seen.append(codex_cells._KEPT.get('%1') is self)
            close(self)
        with patch.object(codex_cells.Cells, 'close', closing):
            pane.writer.sendall(b'\x1b[2S')  # A scroll: the reader does not model it.
            cells.drain[0].join(5)
        self.assertEqual(seen, [True])
        self.assertNotIn('%1', codex_cells._KEPT)
        self.assertIsNone(pane.writer)


class RealTmuxTest(unittest.TestCase):
    def setUp(self):
        self.tmux = private_tmux(self, 'b1677')
        drop_kept(self)

    def pane(self, script):
        pane = self.tmux.tmux('new-session', '-d', '-x', '40', '-y', '6', '-P', '-F', '#{pane_id}',
                              'stty -echo; ' + script).stdout.strip()
        self.assertTrue(pane)
        return pane

    def until(self, check):
        deadline = time.monotonic() + 5
        while not check() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(check())

    def cells(self, pane):
        cells = codex_cells.Cells(pane, self.tmux.run)
        self.addCleanup(cells.close)
        return cells

    def piped(self, pane):
        return self.tmux.tmux('display-message', '-p', '-t', pane, '#{pane_pipe}').stdout.strip()

    def rows(self, pane, cells):
        command = [pane if part == '%1' else part for part in CAPTURE]
        captured = cells.run(command, capture_output=True, text=True).stdout
        return terminal_input.ANSI_SGR.sub('', captured).split('\n')

    def test_the_copy_starts_reads_and_ends(self):
        # The pane draws ❤️❤️ as Codex does when it gets a line, then waits.
        pane = self.pane(r"printf '\033[1;1Habc'; read _; "
                         r"printf '\033[0m\033[2;1H❤️\033[2;3H❤️\033[2;5H ok\033[3;1H'; exec sleep 60")
        self.until(lambda: 'abc' in self.tmux.tmux('capture-pane', '-p', '-t', pane).stdout)
        cells = self.cells(pane)
        self.assertEqual(self.piped(pane), '1')
        self.tmux.tmux('send-keys', '-t', pane, 'Enter')
        self.until(lambda: self.rows(pane, cells)[:3] == ['abc', '❤️❤️ ok', ''])
        cells.close()
        self.assertEqual(self.piped(pane), '0')

    def test_each_capture_has_the_newest_text(self):
        # Each line in gives a new number at the same cursor. tmux's own rows show it, and ours must not be older.
        pane = self.pane(r"printf '\033[1;1Hready'; n=100; while read _; do n=$((n+1)); "
                         r"printf '\033[0m\033[2;1H❤️\033[2;3H %s\033[3;1H%s\033[4;1H' $n $n; done")
        self.until(lambda: 'ready' in self.tmux.tmux('capture-pane', '-p', '-t', pane).stdout)
        cells, seen = self.cells(pane), set()
        for number in range(101, 131):
            self.tmux.tmux('send-keys', '-t', pane, 'Enter')
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                raw = []

                def run(command, **options):
                    raw.append(self.tmux.run(command, **options))
                    return raw[-1]
                with patch.object(cells, 'tmux', run):
                    rows = self.rows(pane, cells)
                shown = next(out.stdout.split('\n')[2] for out in raw if codex_cells._CURSOR in out.stdout)
                if shown:
                    self.assertGreaterEqual(rows[1].rsplit(' ', 1)[-1], shown)
                if shown == str(number):
                    seen.add(rows[1])
                    break
        self.assertEqual(len(seen), 30)
        self.assertFalse(cells.grid.lost)

    def test_a_copy_of_the_user_stays(self):
        pane = self.pane('exec cat')
        users = ('pipe-pane', '-O', '-t', pane, 'exec cat > /dev/null')
        self.tmux.tmux(*users)
        self.cells(pane).close()
        self.assertEqual(self.piped(pane), '1')
        self.tmux.tmux('pipe-pane', '-t', pane)
        cells = self.cells(pane)
        self.assertIsNotNone(cells.grid)
        self.tmux.tmux('send-keys', '-t', pane, 'unread', 'Enter')
        self.until(lambda: 'unread' in self.tmux.tmux('capture-pane', '-p', '-t', pane).stdout)
        self.tmux.tmux(*users)  # The user's copy takes the place of ours.
        cells.close()
        self.assertEqual(self.piped(pane), '1')




class NextSendTest(unittest.TestCase):
    """The send after an emoji message, on Codex output that real tmux draws (B1689)."""

    def setUp(self):
        self.tmux = private_tmux(self, 'b1689')
        drop_kept(self)
        self.sends = json.loads((NEXT / 'sends.json').read_text(encoding='utf-8'))
        self.version = self.tmux.tmux('-V').stdout.split()[-1]

    def until(self, check):
        deadline = time.monotonic() + 5
        while not check() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(check())

    def replay(self, version):
        """A pane that shows Codex's idle box, then the box after the emoji message when it gets a key."""
        send, folder = self.sends[version], Path(self.tmux.socket).parent
        data = (NEXT / f'{version}_120_wrap.bin').read_bytes()
        (folder / 'idle').write_bytes(data[:send['emoji_send']])
        (folder / 'sent').write_bytes(data[send['emoji_send']:send['next_send']])
        self.go = folder / 'go'
        self.go.unlink(missing_ok=True)
        # Codex's output asks the terminal questions, so tmux types answers: the pane waits for a file, not a key.
        script = (f"stty -echo raw; cat {folder}/idle; until [ -e {folder}/go ]; do sleep .05; done; "
                  f"cat {folder}/sent; exec sleep 60")
        pane = self.tmux.tmux('new-session', '-d', '-x', str(send['width']), '-y', str(send['height']),
                              '-P', '-F', '#{pane_id}', script).stdout.strip()
        self.until(lambda: 'Ask Codex to do anything' in self.tmux.tmux('capture-pane', '-p', '-t', pane).stdout)
        return pane

    def box(self, pane, version, run):
        return terminal_input.prompt_draft({'id': pane, 'agent': 'codex', 'agent_version': version}, run,
                                           _size_retry=False)

    def test_the_next_send_reads_the_box_through_the_kept_copy(self):
        for version in ('0.177.3', '0.180.0'):
            with self.subTest(version):
                pane = self.replay(version)
                cells = codex_cells.Cells(pane, self.tmux.run)
                self.assertIsNotNone(cells.grid)
                codex_cells.keep(cells, True)  # As after the emoji send.
                self.assertIs(codex_cells._KEPT[pane], cells)
                self.go.touch()  # Codex draws the box after Enter, and the copy reads it.
                self.until(lambda: 'hearts' in self.tmux.tmux('capture-pane', '-p', '-t', pane).stdout)
                time.sleep(.2)
                # Raw tmux can show the leftover character as a draft, or as a box with a hole. 3.4 and 3.6 do.
                try:
                    refused = terminal_input.draft_present(self.box(pane, version, self.tmux.run))
                except RuntimeError:
                    refused = True
                if self.version == '3.4':
                    self.assertEqual(refused, self.sends[version]['raw_box'] == 'refused')
                kept = codex_cells.take(pane, self.tmux.run)
                self.assertIs(kept, cells)
                self.assertNotIn(pane, codex_cells._KEPT)
                draft = self.box(pane, version, kept.run)
                self.assertTrue(draft.complete)
                self.assertFalse(terminal_input.draft_present(draft), list(draft))
                codex_cells.keep(kept, False)  # The copy stays while tmux still shows a leftover.
                self.assertEqual(codex_cells._KEPT.get(pane) is kept, kept.changed)
                # On 3.4 the 0.180.0 leftover is in other rows, so the box alone does not show it.
                self.assertEqual(kept.changed, refused or self.version == '3.4')

    def test_a_copy_without_a_leftover_ends_after_the_send(self):
        pane = self.tmux.tmux('new-session', '-d', '-x', '40', '-y', '6', '-P', '-F', '#{pane_id}',
                              r"stty -echo; read _; printf '\033[0m\033[1;1Hplain\033[?25h'; exec sleep 60").stdout.strip()
        cells = codex_cells.Cells(pane, self.tmux.run)
        self.tmux.tmux('send-keys', '-t', pane, 'Enter')  # It draws as Codex does, so the copy knows the cursor.
        self.until(lambda: 'plain' in self.tmux.tmux('capture-pane', '-p', '-t', pane).stdout)
        self.assertFalse(cells.leftover())
        self.assertIs(cells.changed, False)  # Proved: tmux shows every cell as drawn.
        codex_cells.keep(cells, False)
        self.assertNotIn(pane, codex_cells._KEPT)
        self.assertEqual(self.tmux.tmux('display-message', '-p', '-t', pane, '#{pane_pipe}').stdout.strip(), '0')

    def test_a_kept_copy_ends_when_the_reader_no_longer_knows_the_screen(self):
        pane = self.tmux.tmux('new-session', '-d', '-x', '40', '-y', '6', '-P', '-F', '#{pane_id}',
                              r"stty -echo; printf '\033[1;1Hplain'; read _; printf '\033[2S'; exec sleep 60"
                              ).stdout.strip()
        self.until(lambda: 'plain' in self.tmux.tmux('capture-pane', '-p', '-t', pane).stdout)
        codex_cells.keep(codex_cells.Cells(pane, self.tmux.run), True)
        self.assertIn(pane, codex_cells._KEPT)
        self.tmux.tmux('send-keys', '-t', pane, 'Enter')  # A scroll: the reader does not model it.
        piped = lambda: self.tmux.tmux('display-message', '-p', '-t', pane, '#{pane_pipe}').stdout.strip()
        self.until(lambda: pane not in codex_cells._KEPT and piped() == '0')
        self.assertIsNone(codex_cells.take(pane, self.tmux.run))

    def test_a_kept_copy_ends_with_its_pane(self):
        pane = self.tmux.tmux('new-session', '-d', '-x', '40', '-y', '6', '-P', '-F', '#{pane_id}',
                              r"stty -echo; printf '\033[1;1Hplain'; exec sleep 60").stdout.strip()
        self.tmux.tmux('new-session', '-d', 'exec sleep 60')  # The server stays.
        self.until(lambda: 'plain' in self.tmux.tmux('capture-pane', '-p', '-t', pane).stdout)
        codex_cells.keep(codex_cells.Cells(pane, self.tmux.run), True)
        self.tmux.tmux('kill-pane', '-t', pane)
        self.until(lambda: pane not in codex_cells._KEPT)


if __name__ == '__main__':
    unittest.main()

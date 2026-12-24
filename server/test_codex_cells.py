"""Codex drafts with VS16 emoji, read from Codex's own output (B1677). Real sends: fixtures/codex_vs16_draft/."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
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
CAPTURE = [paths.TMUX, 'capture-pane', '-e', '-p', '-t', '%1', ';', 'display-message', '-p', '-t', '%1',
           codex_cells.WIDTH_FORMAT]


def entry(name):
    return {'id': '%1', 'agent': 'codex', 'agent_version': name.split('_')[0]}


class Pane:
    """A tmux pane that replays one recorded send. The paste shows the draft, and Enter empties the box."""

    def __init__(self, name, piped='0', **changes):
        self.send = {**SENDS[name], **changes}
        self.piped, self.commands, self.writer = piped, [], None
        self.screen, self.cursor = self.send['empty'], [2, 0]

    @property
    def keys(self):
        return [command[-1] for command in self.commands if command[1] == 'send-keys']

    def paste(self):
        self.screen, self.cursor = self.send['capture'], self.send['cursor']
        if self.writer is not None:
            os.write(self.writer, self.send['output'].encode())

    def stop(self):
        if self.writer is not None:
            os.close(self.writer)
            self.writer = None

    def format(self, text):
        values = {'alternate_on': 1, 'cursor_flag': 1, 'cursor_x': self.cursor[0], 'cursor_y': self.cursor[1],
                  'pane_width': self.send['width'], 'pane_height': len(self.send['start']), 'pane_pipe': self.piped}
        return re.sub(r'#\{(\w+)\}', lambda name: str(values.get(name[1], '')), text) + '\n'

    def __call__(self, command, **kwargs):
        self.commands.append(command)
        out = ''
        for part in ' '.join(command[1:]).split(' ; '):
            verb, rest = part.split(' ')[0], part.split(' ')[1:]
            if verb == 'pipe-pane' and '-O' in rest:
                fifo = shlex.split(part)[-1].rsplit(' ', 1)[-1]
                self.writer = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
            elif verb == 'pipe-pane':
                self.stop()
            elif verb in ('display', 'display-message'):
                out += self.format(rest[-1])
            elif verb == 'capture-pane' and kwargs.get('check') and '-e' not in rest and self.writer is not None:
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
        self.assertEqual(len(SENDS), 24)
        for name, send in SENDS.items():
            with self.subTest(name):
                _, cells = self.read(name)
                draft = self.draft(name, cells.run)
                self.assertTrue(terminal_input._codex_draft_matches(draft, send['pasted']), list(draft))
                self.assertEqual(terminal_input._codex_draft_matches(draft, send['message']),
                                 send['pasted'] == send['message'])

    def test_the_colors_of_the_other_rows_stay(self):
        pane, cells = self.read(HEARTS)
        before, after = (text.split('\n') for text in (pane(CAPTURE).stdout, cells.run(CAPTURE).stdout))
        style = terminal_input.ANSI_SGR.findall
        self.assertEqual(len(before), len(after))
        self.assertEqual([style(line) for line in before], [style(line) for line in after])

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

    def test_a_dim_placeholder_stays_dim(self):
        # tmux kept one character of the sent draft, so this row looked like typed text.
        self.assertEqual(codex_cells._redrawn('\x1b[1m›\x1b[0me\x1b[2mAsk Codex\x1b[0m', '› Ask Codex'),
                         '\x1b[1m›\x1b[0m \x1b[2mAsk Codex\x1b[0m')

    def test_an_emoji_under_the_draft_start_is_unknown_until_codex_draws_there(self):
        grid = codex_cells.Grid(['a ❤️ b', '1️⃣'], 8)
        self.assertEqual([grid.row(0), grid.row(1)], [None, None])
        grid.feed('\x1b[1;1Ha ❤️\x1b[1;5H b\x1b[K\x1b[2;1H')
        self.assertEqual([grid.row(0), grid.row(1)], ['a ❤️ b', None])


class CodexEmojiSendTest(unittest.TestCase):
    """The whole send, from the empty box to Enter."""

    def setUp(self):
        self.enterContext(patch.object(terminal_input, 'verify'))
        self.enterContext(patch.object(terminal_input, 'small_pane_reason', return_value=None))
        self.enterContext(own_time(terminal_input))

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

    def test_without_the_copy_tmux_does_not_prove_the_draft(self):
        # The user copies this pane's output, so Tether has only the capture.
        with self.assertRaises(terminal_input.DraftUnverified):
            self.submit(HEARTS, piped='1')
        self.assertEqual(self.pane.keys, [])
        self.assertFalse([command for command in self.pane.commands if 'pipe-pane' in command])


class RealTmuxTest(unittest.TestCase):
    def test_the_copy_starts_reads_and_ends(self):
        tmux = private_tmux(self, 'b1677')
        # The pane draws ❤️❤️ as Codex does when it gets a line, then waits.
        script = (r"stty -echo; "
                  r"printf '\033[1;1Habc'; read _; printf '\033[2;1H❤️\033[2;3H❤️\033[2;5H ok\033[3;1H'; exec sleep 60")
        pane = tmux.tmux('new-session', '-d', '-x', '40', '-y', '6', '-P', '-F', '#{pane_id}', script).stdout.strip()
        self.assertTrue(pane)
        shown = lambda: tmux.tmux('capture-pane', '-p', '-t', pane).stdout
        piped = lambda: tmux.tmux('display-message', '-p', '-t', pane, '#{pane_pipe}').stdout.strip()

        def until(check):
            deadline = time.monotonic() + 5
            while not check() and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertTrue(check())
        until(lambda: 'abc' in shown())
        cells = codex_cells.Cells(pane, tmux.run)
        self.addCleanup(cells.close)
        self.assertEqual(piped(), '1')
        folder = cells.folder
        self.assertEqual(os.stat(folder).st_mode & 0o777, 0o700)
        tmux.tmux('send-keys', '-t', pane, 'Enter')
        until(lambda: 'ok' in shown())
        command = [pane if part == '%1' else part for part in CAPTURE]
        captured = cells.run(command, capture_output=True, text=True).stdout
        self.assertEqual(captured.split('\n')[:3], ['abc', '❤️❤️ ok', ''])
        cells.close()
        until(lambda: piped() == '0')
        self.assertFalse(os.path.exists(folder))
        tmux.tmux('pipe-pane', '-O', '-t', pane, 'exec cat > /dev/null')
        codex_cells.Cells(pane, tmux.run).close()
        self.assertEqual(piped(), '1')
        tmux.tmux('pipe-pane', '-t', pane)
        replaced = codex_cells.Cells(pane, tmux.run)
        self.addCleanup(replaced.close)
        self.assertIsNotNone(replaced.grid)
        tmux.tmux('pipe-pane', '-O', '-t', pane, 'exec cat > /dev/null')  # The user's copy takes its place.
        until(lambda: replaced._read() is False)
        replaced.close()
        self.assertEqual(piped(), '1')


if __name__ == '__main__':
    unittest.main()

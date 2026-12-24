"""The exact cells that Codex draws, read from its own output, for a draft with VS16 emoji (B1677).

Codex counts an emoji with U+FE0F as two columns. tmux 3.4 marks the wrong column as its second half. Its capture then
shows a leftover character after the emoji, can hide the next one, can move the rest of the row, and can lose a
character of what Codex draws there later. Two different drafts can give the same capture. Codex's output does not have
this problem, because it gives each cell its column: a cell is one column after the last one, or a cursor move comes
first (`draw` in codex-rs/tui/src/custom_terminal.rs, the same rule in 0.170.0, 0.172.0, 0.177.3 and 0.180.0).
`pipe-pane` copies that output without a change to the pane.

Anything this reader does not know makes its cells unknown. The capture then stays as it is, and the exact comparison
with the message refuses it.
"""
import codecs
import os
import re
import select
import shlex
import shutil
import subprocess
import tempfile
import time
import unicodedata

import codex_wrap
import paths

VS16 = '\ufe0f'
WIDTH_FORMAT = 'tether-width=#{pane_width}'  # terminal_input asks for it with each capture of the input box.
_CURSOR = 'tether-cells='
_SCREEN = re.compile(r'(?:tether-cursor=[^\n]*\n)?tether-width=(\d+)\n?\Z')
_STYLE = re.compile(r'\x1b\[[0-9;:]*m')
_LINK = re.compile(r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)')
_TOKEN = re.compile(r'(?P<text>[^\x1b]+)(?=\x1b)'
                    r'|\x1b\[(?P<args>[0-?]*)(?P<kind>[ -/]*[@-~])'
                    r'|(?P<skip>\x1b\][^\x07\x1b]*(?:\x07|\x1b\\))')
_PARTIAL = re.compile(r'[^\x1b]*\Z|\x1b(?:\[[0-?]*[ -/]*|\][^\x07\x1b]*\x1b?)?\Z')
OPEN_WAIT = .5  # How long the shell that tmux starts may take to open the pipe.
QUIET = .02  # The copy is complete when nothing more arrives for this long.
TRIES = 5  # Captures to take while Codex changes the draft.


def _base_row(row, width):
    """The cells of a captured row, unknown from the first character that may not take exactly one column."""
    for index, ch in enumerate(row):
        if index == width or codex_wrap._display_width(ch) != 1 or unicodedata.category(ch)[0] in 'MC':
            # The character before it may be the first part of an emoji, for example a digit.
            return [*row[:max(0, index - 1)]] + [None] * (width - max(0, index - 1))
    return list(row.ljust(width))


class Grid:
    """Codex's screen cells: the captured rows, then every change that Codex draws."""

    def __init__(self, rows, width):
        self.width = width
        self.rows = [_base_row(row, width) for row in rows]
        # The (row, column) of the next cell, or None when it is not known: text there makes the copy unusable, for
        # example when the copy starts inside a sequence.
        self.at = None
        self.rest = ''
        self.lost = False

    def feed(self, text):
        text, position = self.rest + text, 0
        while not self.lost and (match := _TOKEN.match(text, position)):
            position = match.end()
            if match['text'] is not None:
                self._print(match['text'])
            elif match['skip'] is None:
                self._control(match['args'], match['kind'])
        self.rest = text[position:]
        self.lost = self.lost or not _PARTIAL.match(self.rest)

    def _print(self, text):
        for _, cluster in codex_wrap._graphemes(text):
            cells = codex_wrap._display_width(cluster)
            row, column = self.at or (len(self.rows), 0)
            if (cells < 1 or any(unicodedata.category(ch) == 'Cc' for ch in cluster)
                    or row >= len(self.rows) or column + cells > self.width):
                self.lost = True
                return
            self.rows[row][column:column + cells] = [cluster] + [' '] * (cells - 1)
            self.at = row, column + 1  # Codex counts cells here, not columns.

    def _control(self, args, kind):
        if kind == 'H' and (move := re.fullmatch(r'([1-9]\d*);([1-9]\d*)', args)):
            self.at = int(move[1]) - 1, int(move[2]) - 1
        elif kind in ('K', 'J') and args in ('', '0') and self.at and self.at[0] < len(self.rows):
            row, column = self.at
            self.rows[row][column:] = [' '] * len(self.rows[row][column:])
            if kind == 'J':
                self.rows[row + 1:] = [[' '] * self.width for _ in self.rows[row + 1:]]
            self.at = None  # Codex moves the cursor before its next cell.
        elif not (kind == 'm' or kind == ' q' or kind in ('h', 'l') and args in ('?25', '?2026')):
            self.lost = True

    def row(self, index):
        """The text of a row, or None when a cell is not known."""
        drawn, column, cells = '', 0, self.rows[index]
        while column < self.width:
            if cells[column] is None:
                return None
            wide = codex_wrap._display_width(cells[column])
            if any(cell != ' ' for cell in cells[column + 1:column + wide]):
                return None
            drawn += cells[column]
            column += wide
        return drawn.rstrip(' ')


def _redrawn(line, drawn):
    """The captured line with this text. Each color stays at its character: a dim placeholder must stay dim."""
    line = _LINK.sub('', line)
    result, position, at = '', 0, 0
    for style in _STYLE.finditer(line):
        end = at + style.start() - position
        result += drawn[at:end] + style[0]
        position, at = style.end(), end
    return result + drawn[at:]


class Cells:
    """A copy of one Codex pane's output for one send. `run` is the tmux runner with corrected captures."""

    def __init__(self, pane, run):
        self.pane, self.tmux = pane, run
        self.grid = self.folder = self.fd = None
        self.piped = False  # Our copy may be open.
        self.decode = codecs.getincrementaldecoder('utf-8')('replace').decode
        try:
            self._open()
        except (OSError, ValueError, subprocess.SubprocessError):
            self.close()

    def _open(self):
        display = [paths.TMUX, 'display-message', '-p', '-t', self.pane]
        if self._text([*display, '#{pane_pipe}']).strip() != '0':
            return  # The user copies this pane's output, and tmux allows one copy.
        self.folder = tempfile.mkdtemp(prefix='tether-cells-')  # mode 0700; a FIFO keeps nothing on disk
        fifo = os.path.join(self.folder, 'out')
        if re.search('[#%]', fifo):
            return  # tmux would expand it.
        os.mkfifo(fifo, 0o600)
        self.fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        # One tmux command, so the captured rows are exactly the screen where the copy starts.
        self.piped = True
        size, _, screen = self._text([
            paths.TMUX, 'pipe-pane', '-O', '-t', self.pane, f'exec cat > {shlex.quote(fifo)}',
            ';', *display[1:], '#{pane_width},#{pane_height}', ';', 'capture-pane', '-p', '-t', self.pane,
        ]).partition('\n')
        width, height = map(int, size.split(','))
        rows = screen.removesuffix('\n').split('\n')
        deadline = time.monotonic() + OPEN_WAIT
        while not (data := self._read()) and time.monotonic() < deadline:
            time.sleep(.005)
        if data and len(rows) == height:
            self.grid = Grid(rows, width)
            if data is not True:
                self.grid.feed(self.decode(data))

    def _text(self, command):
        return self.tmux(command, check=True, capture_output=True, text=True, timeout=5).stdout

    def _read(self):
        """New output, True when there is none, or False when the copy has no writer."""
        try:
            return os.read(self.fd, 1 << 16) or False
        except BlockingIOError:
            return True

    def _update(self):
        """Read the copy until nothing more arrives."""
        deadline = time.monotonic() + 1
        while self.grid is not None:
            data = self._read()
            if data is False or time.monotonic() > deadline:
                self.grid = None  # Someone closed or replaced the copy, or the output does not stop.
            elif data is not True:
                self.grid.feed(self.decode(data))
            elif not select.select([self.fd], [], [], QUIET)[0]:
                return

    def run(self, command, **options):
        if self.grid is None or WIDTH_FORMAT not in command:
            return self.tmux(command, **options)
        command = [*command, ';', 'display-message', '-p', '-t', self.pane, _CURSOR + '#{cursor_y},#{cursor_x}']
        for _ in range(TRIES):
            result = self.tmux(command, **options)
            self._update()
            captured, _, cursor = result.stdout.rpartition(_CURSOR)
            grid = self.grid
            if grid is None or grid.lost:
                break
            # Codex ends each change of the draft with the cursor's place. The same place in tmux proves that the
            # capture and the copy show the same draft.
            if not grid.rest and grid.at is not None and cursor.strip() == '%d,%d' % grid.at:
                captured = self._corrected(captured)
                break
        return subprocess.CompletedProcess(result.args, result.returncode, captured, result.stderr)

    def _corrected(self, captured):
        """The capture with each row as Codex drew it. A row with an unknown cell stays as it is."""
        size = _SCREEN.search(captured)
        lines = captured[:size.start()].removesuffix('\n').split('\n') if size else []
        if len(lines) != len(self.grid.rows) or int(size[1]) != self.grid.width:
            return captured
        for index, line in enumerate(lines):
            drawn = self.grid.row(index)
            if drawn is not None and drawn != _STYLE.sub('', _LINK.sub('', line)).rstrip(' '):
                lines[index] = _redrawn(line, drawn)
        return '\n'.join(lines) + '\n' + captured[size.start():]

    def close(self):
        """End the copy. A copy that someone else started in its place stays."""
        try:
            if self.piped and self._read():  # False: the copy is no longer ours.
                self.tmux([paths.TMUX, 'pipe-pane', '-t', self.pane], check=False, capture_output=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass
        self.grid, self.piped = None, False
        if self.folder is not None:
            # Before the last reader goes, so that a late shell cannot wait on the FIFO.
            shutil.rmtree(self.folder, ignore_errors=True)
            self.folder = None
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

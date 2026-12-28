"""The exact cells that Codex draws, read from its own output, for a draft with emoji such as hearts and flags (B1677).

Codex counts an emoji with U+FE0F, or a flag of two letters, as two columns. tmux 3.4 does not. Its capture then shows
leftover characters around the emoji, can hide the next one, can move the rest of the row, and can lose a character of
what Codex draws there later. Two different drafts can give the same capture. Codex's output does not have this
problem, because it gives each cell its column: a cell is one column after the last one, or a cursor move comes first
(`draw` in codex-rs/tui/src/custom_terminal.rs, the same rule in 0.170.0, 0.172.0, 0.177.3 and 0.180.0). `pipe-pane`
copies that output without a change to the pane.

Anything this reader does not know makes its cells unknown. The capture then stays as it is, and the exact comparison
with the message refuses it.

After the send, tmux can still show a leftover character in the box, until Codex draws that cell again. `repaint` makes
Codex draw its whole screen again, after such a send and when an empty box reads as a draft (B1812). Emoji in the chat
rows still draw wrong after it, so the copy also stays open for the next send to the pane (`keep` and `take`, B1689).
tmux 3.5a and later count these emoji as Codex does.
"""
import codecs
import fcntl
import os
import re
import select
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unicodedata

import codex_wrap
import paths

WIDTH_FORMAT = 'tether-width=#{pane_width}'  # terminal_input asks for it with each capture of the input box.
_CURSOR = 'tether-cells='
_CURSOR_FORMAT = _CURSOR + '#{cursor_flag},#{cursor_y},#{cursor_x}'
_SCREEN = re.compile(r'(?:tether-cursor=[^\n]*\n)?tether-width=(\d+)\n?\Z')
_LINK = re.compile(r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)')
_TOKEN = re.compile(r'(?P<text>[^\x1b]+)(?=\x1b)'
                    r'|\x1b\[(?P<args>[0-?]*)(?P<kind>[ -/]*[@-~])'
                    r'|(?P<skip>\x1b\][^\x07\x1b]*(?:\x07|\x1b\\))')
_PARTIAL = re.compile(r'[^\x1b]*\Z|\x1b(?:\[[0-?]*[ -/]*|\][^\x07\x1b]*\x1b?)?\Z')
# tmux gives the copy to this process as its input. It hands that socket to Tether, so nothing between them holds
# output.
_HAND_OVER = ('import socket,sys;s=socket.socket(socket.AF_UNIX);s.connect(sys.argv[1]);'
              'socket.send_fds(s,[bytes(1)],[0])')
OPEN_WAIT = 2  # How long that process may take to start.
SYNC_WAIT = 1  # How long the copy may take to catch up with a capture.
TRIES = 5  # Captures to take while Codex changes the draft.
REPAINT_WAIT = 1  # How long Codex may take to draw each of the two sizes of `repaint`.

_KEPT = {}  # pane id -> Cells, a copy kept for the next send to that pane (B1689)
_KEPT_LOCK = threading.Lock()

# A style is (attributes, text color, fill), each as in the SGR codes that tmux writes.
_PLAIN = frozenset(), '39', '49'
_OFF = {'22': '12', '23': '3', '24': '4', '25': '5', '27': '7', '28': '8', '29': '9'}


def needed(text):
    """True when a character of this text has several code points. tmux 3.4 can count its columns wrong."""
    return not text.isascii() and any(len(cluster) > 1 for _, cluster in codex_wrap._graphemes(text))


def _log(pane, reason):
    """One journal line without screen text: why a copy ended or a repaint failed (B1812)."""
    try:
        print(f'Codex screen copy of {pane}: {reason}', file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def repaint(pane, run):
    """Make Codex draw its whole screen again, without a key: tell its terminal device that the pane is one row lower,
    then the real size again. tmux and its clients keep their size. True when both drawings were seen (B1812)."""
    def ask(*command):
        return run([paths.TMUX, *command], check=True, capture_output=True, text=True, timeout=5).stdout

    def last_row():
        rows = ask('capture-pane', '-p', '-t', pane).removesuffix('\n').split('\n')
        return max((index for index, row in enumerate(rows) if row.strip()), default=-1)

    def drawn(row):
        # Codex draws from the top to its status row, so the box is complete when the last row is in place.
        deadline = time.monotonic() + REPAINT_WAIT
        while last_row() != row:
            if time.monotonic() >= deadline:
                return False
            time.sleep(.01)
        return True

    try:
        device = ask('display-message', '-p', '-t', pane, '#{pane_tty}').strip()
        if not device.startswith('/dev/'):
            return False
        terminal = os.open(device, os.O_RDWR | os.O_NOCTTY)
    except (OSError, subprocess.SubprocessError):
        return False
    try:
        def size():
            return struct.unpack('4H', fcntl.ioctl(terminal, termios.TIOCGWINSZ, bytes(8)))

        def resize(rows, columns):
            fcntl.ioctl(terminal, termios.TIOCSWINSZ, struct.pack('4H', rows, columns, *before[2:]))
        before, row = size(), last_row()
        if row < 1 or before[0] < 2:
            return False
        try:
            resize(before[0] - 1, before[1])
            lower = drawn(row - 1)
        finally:
            resize(*before[:2])
            for _ in range(TRIES):  # tmux may have changed the size meanwhile, so its size wins.
                rows, columns = map(int, ask('display-message', '-p', '-t', pane,
                                             '#{pane_height},#{pane_width}').split(','))
                if size()[:2] == (rows, columns):
                    break
                resize(rows, columns)
        done = drawn(row) and lower
        if not done:
            _log(pane, 'Codex did not draw its screen again')
        return done
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    finally:
        os.close(terminal)


def _restyled(style, args):
    """The style after an SGR sequence, or None when it is not known."""
    codes = iter(args.split(';'))
    for code in codes:
        if code in ('', '0'):
            style = _PLAIN
        elif style is None:
            continue
        elif code in ('38', '48'):
            kind = next(codes, '')
            parts = [code, kind, *(next(codes, '') for _ in range({'5': 1, '2': 3}.get(kind, 0)))]
            if len(parts) == 2 or not all(part.isdecimal() for part in parts):
                return None
            colour = ';'.join(parts)
            style = (style[0], colour, style[2]) if code == '38' else (*style[:2], colour)
        elif re.fullmatch('[1-5789]', code):
            style = style[0] | {code}, *style[1:]
        elif code in _OFF:
            style = style[0] - set(_OFF[code]), *style[1:]
        elif re.fullmatch('[39][0-7]|39', code):
            style = style[0], code, style[2]
        elif re.fullmatch('(?:4|10)[0-7]|49', code):
            style = *style[:2], code
        else:
            return None
    return style


def _sgr(old, new):
    """The codes that tmux writes between two cells (grid_string_cells_code in grid.c of tmux 3.4)."""
    reset = bool(old[0] - new[0])
    codes = ['0'] * reset + sorted(new[0] if reset else new[0] - old[0])
    text = '\x1b[%sm' % ';'.join(codes) if codes else ''
    for was, colour, default in zip(old[1:], new[1:], _PLAIN[1:]):
        if colour != (default if reset else was):
            text += f'\x1b[{colour}m'
    return text


def _styled(line, style):
    """The (character, style) pairs of a captured line, and the style at its end. The next line starts with it."""
    pairs = []
    for part in re.split(r'(\x1b\[[0-9;:]*m)', _LINK.sub('', line)):
        if part.startswith('\x1b['):
            style = _restyled(style, part[2:-1])
        else:
            pairs += [(ch, style) for ch in part]
    return pairs, style


def _base_rows(lines, width):
    """The cells of a captured screen. A row is unknown from the first character that may not take one column."""
    rows, style = [], _PLAIN
    for line in lines:
        cells, style = _styled(line, style)
        for index, (ch, _) in enumerate(cells):
            if (codex_wrap._display_width(ch) != 1 or unicodedata.category(ch)[0] in 'MC'
                    or '\U0001f1e6' <= ch <= '\U0001f1ff'):
                # The character before it may be the first part of an emoji, for example a digit.
                cells[max(0, index - 1):] = [None] * width
                break
        cells = (cells + [(' ', style)] * width)[:width]
        rows.append([cell if cell and cell[1] else None for cell in cells])
    return rows


class Grid:
    """Codex's screen: the styled cells of a capture, then every change that Codex draws. A cell is (character, style),
    or None when it is not known. As in Codex, the second cell of a wide character is blank."""

    def __init__(self, lines, width, shown):
        self.width, self.shown = width, shown
        self.rows = _base_rows(lines, width)
        # The (row, column) of the next cell and its style, or None when it is not known. Text there makes the copy
        # unusable, for example when the copy starts inside a sequence or a frame.
        self.at = self.style = None
        self.drawing = False  # Inside a frame.
        self.rest = ''
        self.lost = False  # Or the reason, without screen text.

    @property
    def cursor(self):
        """The cursor as in _CURSOR_FORMAT, or None while Codex draws."""
        return None if self.drawing or self.rest or self.at is None else '%d,%d,%d' % (self.shown, *self.at)

    def feed(self, text):
        text, position = self.rest + text, 0
        while not self.lost and (match := _TOKEN.match(text, position)):
            position = match.end()
            if match['text'] is not None:
                self._print(match['text'])
            elif match['skip'] is None:
                self._control(match['args'], match['kind'])
        self.rest = text[position:]
        self.lost = self.lost or not _PARTIAL.match(self.rest) and 'an incomplete sequence'

    def _print(self, text):
        for _, cluster in codex_wrap._graphemes(text):
            wide = codex_wrap._display_width(cluster)
            row, column = self.at or (len(self.rows), 0)
            if (wide < 1 or self.style is None or any(unicodedata.category(ch) == 'Cc' for ch in cluster)
                    or row >= len(self.rows) or column + wide > self.width):
                self.lost = f'text of {wide} columns at {self.at} on {self.width}x{len(self.rows)}'
                return
            self.rows[row][column:column + wide] = [(cluster, self.style)] + [(' ', self.style)] * (wide - 1)
            self.at = row, column + 1  # Codex counts cells here, not columns.

    def _control(self, args, kind):
        if kind == 'H' and (move := re.fullmatch(r'([1-9]\d*);([1-9]\d*)', args)):
            self.at = int(move[1]) - 1, int(move[2]) - 1
        elif kind == 'm':
            self.style = _restyled(self.style, args)
        elif (kind in ('K', 'J') and args in ('', '0') and self.style and self.at
              and self.at[0] < len(self.rows) and self.at[1] < self.width):
            row, column = self.at
            blank = ' ', (*_PLAIN[:2], self.style[2])
            self.rows[row][column:] = [blank] * (self.width - column)
            if kind == 'J':
                self.rows[row + 1:] = [[blank] * self.width for _ in self.rows[row + 1:]]
            self.at = None  # Codex moves the cursor before its next cell.
        elif kind in ('h', 'l') and args == '?25':
            self.shown = kind == 'h'
        elif kind in ('h', 'l') and args == '?2026':
            self.drawing = kind == 'h'
            if self.drawing:
                self.style = _PLAIN  # Codex ends each frame with a reset, so the frame before this one is complete.
        elif kind not in (' q', 'n', 'c'):  # The cursor's shape, and questions such as CSI 6n, draw nothing.
            self.lost = f'the sequence CSI {args}{kind}'

    def row(self, index):
        """The characters of a row with their styles, or None when a cell is not known."""
        cells, column, drawn = self.rows[index], 0, []
        while column < self.width:
            wide = codex_wrap._display_width(cells[column][0]) if cells[column] else 0
            if not wide or any(cell is None or cell[0] != ' ' for cell in cells[column + 1:column + wide]):
                return None
            drawn.append(cells[column])
            column += wide
        return drawn


class Cells:
    """A copy of one Codex pane's output for one send. `run` is the tmux runner with corrected captures."""

    def __init__(self, pane, run):
        self.pane, self.tmux = pane, run
        self.grid = self.copy = None
        self.decode = codecs.getincrementaldecoder('utf-8')('replace').decode
        self.changed = None  # Whether the last corrected capture differed from tmux's, or None when not known.
        self.drain = None  # (thread, stop event) while the copy is kept between sends.
        try:
            self._open()
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            self.close()

    def _open(self):
        display = ['display-message', '-p', '-t', self.pane]
        # tmux allows one copy, so a copy that the user started stays. (`pipe-pane -o` would end it.)
        if self._text([paths.TMUX, *display, '#{pane_pipe}']).strip() != '0':
            return
        folder = tempfile.mkdtemp(prefix='tether-cells-')  # mode 0700
        try:
            path = os.path.join(folder, 'copy')
            command = shlex.join([sys.executable, '-I', '-S', '-c', _HAND_OVER, path])
            if re.search('[#%]', command):
                return  # tmux would expand it.
            with socket.socket(socket.AF_UNIX) as server:
                server.bind(path)
                server.listen(1)
                server.settimeout(OPEN_WAIT)
                # One tmux command, so the captured rows are exactly the screen where the copy starts.
                size, _, screen = self._text([
                    paths.TMUX, 'pipe-pane', '-O', '-t', self.pane, 'exec ' + command,
                    ';', *display, '#{pane_width},#{pane_height},#{cursor_flag}',
                    ';', 'capture-pane', '-e', '-p', '-t', self.pane,
                ]).partition('\n')
                sender, _ = server.accept()
                with sender:
                    sender.settimeout(OPEN_WAIT)
                    self.copy = socket.socket(fileno=socket.recv_fds(sender, 1, 1)[1][0])
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        self.copy.setblocking(False)
        width, height, shown = map(int, size.split(','))
        lines = screen.removesuffix('\n').split('\n')
        if len(lines) == height:
            self.grid = Grid(lines, width, shown)

    def _text(self, command):
        return self.tmux(command, check=True, capture_output=True, text=True, timeout=5).stdout

    def _read(self):
        """New output, b'' when the copy ended, or None when there is nothing to read."""
        try:
            return self.copy.recv(1 << 16)
        except BlockingIOError:
            return None

    def _sync(self):
        """Read the copy up to the last capture or later. False when that is not proved.

        tmux puts output in the copy's queue before it draws it (window_pane_read_callback in window.c of tmux 3.4), and
        writes the queue in its next turns. A new tmux command takes several turns. When the socket was empty and a
        command later it still is, the queue is empty too."""
        deadline = time.monotonic() + SYNC_WAIT
        while time.monotonic() < deadline:
            self._text([paths.TMUX, 'display-message', '-p', '-t', self.pane, ''])
            data = received = self._read()
            while data:
                self.grid.feed(self.decode(data))
                data = self._read()
            if data is not None:
                self.grid = None  # Someone closed or replaced the copy.
                _log(self.pane, 'someone closed or replaced it')
                return False
            if received is None:
                return True
        return False

    def run(self, command, **options):
        if self.grid is None or WIDTH_FORMAT not in command:
            return self.tmux(command, **options)
        command = [*command, ';', 'display-message', '-p', '-t', self.pane, _CURSOR_FORMAT]
        self.changed = None
        for _ in range(TRIES):
            result = self.tmux(command, **options)
            captured, found, cursor = result.stdout.rpartition(_CURSOR)
            if not found:
                return result
            try:
                if not self._sync() or self.grid.lost:
                    break
            except (OSError, subprocess.SubprocessError):
                break  # The capture itself is good, and the caller may have pressed Enter already.
            if self.grid.cursor == cursor.strip():
                corrected = self._corrected(captured)
                self.changed, captured = corrected != captured, corrected
                break
        return subprocess.CompletedProcess(result.args, result.returncode, captured, result.stderr)

    def _corrected(self, captured):
        """The capture with each row as Codex drew it. A row with an unknown cell stays as it is."""
        size = _SCREEN.search(captured)
        lines = captured[:size.start()].removesuffix('\n').split('\n') if size else []
        if len(lines) != len(self.grid.rows) or int(size[1]) != self.grid.width:
            if size:
                self.grid.lost = 'the pane has another size'  # (B1689)
            return captured
        shown = written = _PLAIN  # The style at the start of the line, in the capture and in the corrected one.
        for index, line in enumerate(lines):
            start, (_, shown) = shown, _styled(line, shown)
            if drawn := self.grid.row(index):
                line = ''
                for text, style in drawn:
                    line += _sgr(written, style) + text
                    written = style
                lines[index] = line.rstrip(' ')
            elif start is None:
                return captured
            else:
                lines[index], written = _sgr(written, start) + line, shown
            if written is None:
                return captured
        return '\n'.join(lines) + '\n' + captured[size.start():]

    def leftover(self):
        """True when the copy proves that tmux shows a cell other than as Codex drew it."""
        try:
            self.run([paths.TMUX, 'capture-pane', '-e', '-p', '-t', self.pane, ';',
                      'display-message', '-p', '-t', self.pane, WIDTH_FORMAT],
                     check=True, capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return False
        return self.changed is True

    def _drained(self, stop):
        """Read the kept copy until `take` stops it, so tmux holds no output for it. It ends the copy when the copy
        ends or the reader no longer knows the screen."""
        poller = select.poll()
        poller.register(self.copy, select.POLLIN)
        while not stop.is_set():
            try:
                if not poller.poll(50) or (data := self._read()) is None:
                    continue
            except (OSError, ValueError):
                data = b''
            if data:
                self.grid.feed(self.decode(data))
            if not data or self.grid.lost:
                # End the copy first: while it is in _KEPT, a send waits in `take` and does not open another.
                self.close()
                with _KEPT_LOCK:
                    if _KEPT.get(self.pane) is self:
                        del _KEPT[self.pane]
                return

    def close(self):
        """End the copy. A copy that someone else started in its place stays."""
        if self.grid is not None and self.grid.lost:
            _log(self.pane, f'ended, because of {self.grid.lost}')
        self.grid, copy, self.copy = None, self.copy, None
        if copy is None:
            return
        with copy:
            try:
                while data := copy.recv(1 << 16):
                    pass
            except BlockingIOError:
                data = None
            except OSError:
                data = b''
            if data is None:
                try:
                    self.tmux([paths.TMUX, 'pipe-pane', '-t', self.pane], check=False, capture_output=True, timeout=5)
                except (OSError, subprocess.SubprocessError):
                    pass


def take(pane, run):
    """The copy kept for this pane by the last send, now read with `run`, or None."""
    with _KEPT_LOCK:
        cells = _KEPT.pop(pane, None)
    if cells is None:
        return None
    thread, stop = cells.drain
    stop.set()
    thread.join()
    cells.drain, cells.tmux = None, run
    if cells.grid is None or cells.grid.lost:
        cells.close()
        return None
    return cells


def keep(cells, needed):
    """After a send: keep the copy for the next send to the pane when the message `needed` it or tmux still shows a
    leftover character, else end it."""
    useful = cells.grid is not None and not cells.grid.lost and (needed or cells.leftover())
    if not useful or cells.grid is None:  # leftover() drops a grid that it cannot bring up to date.
        cells.close()
        return
    stop = threading.Event()
    thread = threading.Thread(target=cells._drained, args=(stop,), name='codex-cells', daemon=True)
    cells.drain = thread, stop
    with _KEPT_LOCK:  # Stored and started at once, so `take` never joins a thread that has not started.
        old = _KEPT.pop(cells.pane, None)
        _KEPT[cells.pane] = cells
        try:
            thread.start()
        except RuntimeError:
            del _KEPT[cells.pane]
            thread = None
    if old is not None:  # tmux allows one copy per pane, so this one has ended already.
        old.drain[1].set()
        old.drain[0].join()
        old.close()
    if thread is None:
        cells.close()

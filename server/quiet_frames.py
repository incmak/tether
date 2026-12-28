"""Screens of quiet panes, kept so that a tab list does not capture every pane again (B1735).

Each build of the tab list captured each pane twice. With 140 tabs that was most of the list's time, and most tabs show
the same screen for hours. tmux records the second of a window's last output. A capture that began in a later second
stays right until the window has new output, or the pane changes its size or process.

A tmux command for each pane made the first list after a restart slow, so load() reads many panes in one (B1938)."""
import re
import secrets
import subprocess
import threading
import time

import paths

LISTING_SECONDS = 1  # how long one look at all windows is used, from the moment tmux answered
FRAME_SECONDS = 60  # a frame is read again after this, whatever tmux says
LOAD_PANES = 32  # panes in one tmux command: about 10 ms of the tmux server, and well under its message size limit
FORMAT = '#{pane_id} #{window_activity} #{pane_width}x#{pane_height} #{pane_pid}'


def screen_command(pane):
    """The capture that a status read makes (terminal_input.capture, styled)."""
    return [paths.TMUX, 'capture-pane', '-e', '-p', '-t', pane]


def _quiet(state):
    """No output in this second or the one before it. False when tmux does not say."""
    try:
        return state is not None and int(state[0]) < int(time.time()) - 1
    except ValueError:
        return False


class QuietFrames:
    def __init__(self):
        self._lock = threading.Lock()
        self._listed, self._panes = None, {}  # pane -> [window activity, size, process]
        self._frames = {}  # pane -> {command: (pane state, monotonic time, result)}

    def forget(self):
        """Look at the windows again before the next read: something was just sent to a pane."""
        with self._lock:
            self._listed = None

    def run(self, pane):
        """A subprocess.run for reads of this pane that can answer a capture from memory, or None if the pane had
        output in this second or tmux does not say."""
        state = self._states([pane])[pane]
        if not _quiet(state):
            return None

        def read(command, **options):
            if command[1] != 'capture-pane' or ';' in command:
                return subprocess.run(command, **options)
            key, now = tuple(command), time.monotonic()
            if saved := self._saved(pane, key, state):
                return saved
            result = subprocess.run(command, **options)
            # The state is from before the capture. New output since then gives the window a later time.
            if result.returncode == 0:
                self._frames.setdefault(pane, {})[key] = state, now, result
            return result
        return read

    def load(self, panes, each=map):
        """Capture the quiet ones of these panes that have no usable frame, many in one tmux command. Returns the
        panes captured. A pane that is left out is captured alone by its next read. `each`: map, or a pool's map."""
        missing = [(pane, state) for pane, state in self._states(panes).items()
                   if _quiet(state) and not self._saved(pane, tuple(screen_command(pane)), state)]
        groups = [missing[at:at + LOAD_PANES] for at in range(0, len(missing), LOAD_PANES)]
        # One pane gains nothing here.
        groups = [group for group in groups if len(group) > 1]
        return [pane for captured in each(self._capture, groups) for pane in captured]

    def _capture(self, group):
        # The mark is new and random for each command, so no text on a screen can end a frame or pose as another's.
        mark, now, command = secrets.token_hex(16), time.monotonic(), [paths.TMUX]
        for number, (pane, _) in enumerate(group):
            command += ['display-message', '-p', f'{mark} {number}', ';', *screen_command(pane)[1:], ';']
        try:
            text = subprocess.run(command[:-1], check=True, capture_output=True, text=True, timeout=5).stdout
        except (OSError, ValueError, subprocess.SubprocessError):  # one closed pane fails the command
            return []
        parts = re.split(rf'^{mark} (\d+)\n', text, flags=re.M)
        if parts[0] or parts[1::2] != [str(number) for number in range(len(group))]:
            return []
        for (pane, state), screen in zip(group, parts[2::2]):
            key = screen_command(pane)
            result = subprocess.CompletedProcess(key, 0, screen, '')
            # As in read(): the state is from before the capture.
            self._frames.setdefault(pane, {})[tuple(key)] = state, now, result
        return [pane for pane, _ in group]

    def _saved(self, pane, key, state):
        saved = self._frames.get(pane, {}).get(key)
        return saved[2] if saved and saved[0] == state and time.monotonic() - saved[1] < FRAME_SECONDS else None

    def _states(self, panes):
        with self._lock:
            if self._listed is None or time.monotonic() - self._listed > LISTING_SECONDS:
                self._list()
            return {pane: self._panes.get(pane) for pane in panes}

    def _list(self):
        try:
            text = subprocess.run([paths.TMUX, 'list-panes', '-a', '-F', FORMAT], check=True, capture_output=True,
                                  text=True, timeout=5).stdout
            self._panes = {row[0]: row[1:] for row in map(str.split, text.splitlines()) if len(row) == 4}
        except (OSError, ValueError, AttributeError, TypeError, subprocess.SubprocessError):
            self._panes = {}
        # Not the time before the command: with a slow tmux the look was too old when it came, and every row thread that
        # waited for it looked again, one after another (B1924).
        self._listed = time.monotonic()
        for pane in list(self._frames):
            if pane not in self._panes:
                self._frames.pop(pane, None)


FRAMES = QuietFrames()

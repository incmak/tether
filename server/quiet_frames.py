"""Screens of quiet panes, kept so that a tab list does not capture every pane again (B1735).

Each build of the tab list captured each pane twice. With 140 tabs that was most of the list's time, and most tabs show
the same screen for hours. tmux records the second of a window's last output. A capture that began in a later second
stays right until the window has new output, or the pane changes its size or process."""
import subprocess
import threading
import time

import paths

LISTING_SECONDS = 1  # how long one look at all windows is used, from the moment tmux answered
FRAME_SECONDS = 60  # a frame is read again after this, whatever tmux says
FORMAT = '#{pane_id} #{window_activity} #{pane_width}x#{pane_height} #{pane_pid}'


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
        with self._lock:
            if self._listed is None or time.monotonic() - self._listed > LISTING_SECONDS:
                self._list()
            state = self._panes.get(pane)
        try:
            if state is None or int(state[0]) >= int(time.time()) - 1:
                return None
        except ValueError:
            return None

        def read(command, **options):
            if command[1] != 'capture-pane' or ';' in command:
                return subprocess.run(command, **options)
            key, now = tuple(command), time.monotonic()
            frames = self._frames.setdefault(pane, {})
            saved = frames.get(key)
            if saved and saved[0] == state and now - saved[1] < FRAME_SECONDS:
                return saved[2]
            result = subprocess.run(command, **options)
            # The state is from before the capture. New output since then gives the window a later time.
            if result.returncode == 0:
                frames[key] = state, now, result
            return result
        return read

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

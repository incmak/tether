"""Measure POST send phases and report long holds of the shared send lock."""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from functools import wraps
import sys
import threading
import time


_POST_PATHS = ('/mobile/api/message', '/mobile/api/start', '/mobile/api/key')
_PHASES = ('choose', 'status', 'lock', 'submit')
_request = ContextVar('send_timing', default=None)
# B1625: a send can wait a long time for the lock before it types. The page that lost the reply must not call it "Not sent"
# until the send ended and the agent had time to record the message.
SEND_SETTLE = 5
_sends_lock = threading.Lock()
_open_sends = {}  # pane -> [open sends, monotonic time when the last one ended]


class _RequestTiming:
    def __init__(self):
        self.started = time.perf_counter()
        self.durations = {}
        self.pane = None

    def add(self, name, seconds):
        self.durations[name] = self.durations.get(name, 0) + seconds

    @contextmanager
    def phase(self, name):
        started = time.perf_counter()
        try:
            yield
        finally:
            self.add(name, time.perf_counter() - started)

    def header(self):
        total = time.perf_counter() - self.started
        phases = [(name, self.durations[name]) for name in _PHASES if name in self.durations]
        other = max(0, total - sum(seconds for _, seconds in phases))
        phases.extend((('other', other), ('total', total)))
        return ', '.join(f'{name};dur={seconds * 1000:.3f}' for name, seconds in phases)


def timed_post(post):
    @wraps(post)
    def handle(handler):
        if handler.path not in _POST_PATHS:
            return post(handler)
        timing = _RequestTiming()
        token = _request.set(timing)
        try:
            return post(handler)
        finally:
            _request.reset(token)
            _close_send(timing)
    return handle


def open_send(pane):
    """Count this message request as an open send to `pane` until the request ends."""
    timing = _request.get()
    if timing is None or timing.pane is not None or not isinstance(pane, str):
        return
    with _sends_lock:
        now = time.monotonic()
        for other in [key for key, (count, ended) in _open_sends.items() if not count and now - ended >= SEND_SETTLE]:
            del _open_sends[other]
        _open_sends.setdefault(pane, [0, now])[0] += 1
    timing.pane = pane


def _close_send(timing):
    if timing.pane is None:
        return
    with _sends_lock:
        entry = _open_sends[timing.pane]
        entry[0] -= 1
        entry[1] = time.monotonic()


def sending(pane):
    """True while a send to `pane` is open, and for SEND_SETTLE seconds after it ends."""
    with _sends_lock:
        count, ended = _open_sends.get(pane, (0, None))
        return count > 0 or (ended is not None and time.monotonic() - ended < SEND_SETTLE)


def phase(name):
    timing = _request.get()
    return timing.phase(name) if timing is not None else nullcontext()


def header():
    timing = _request.get()
    return timing.header() if timing is not None else None


class SendLock:
    """A primitive lock with a wait metric and a warning for slow holders."""

    def __init__(self):
        self._lock = threading.Lock()
        self._hold = None
        self._warned_at = float('-inf')

    def acquire(self, blocking=True, timeout=-1):
        return self._acquire(sys._getframe(1), blocking, timeout)

    def __enter__(self):
        return self._acquire(sys._getframe(1), True, -1)

    def _acquire(self, caller, blocking, timeout):
        timing = _request.get()
        if timing is not None:
            started = time.perf_counter()
        acquired = self._lock.acquire(blocking, timeout)
        if acquired or timing is not None:
            now = time.perf_counter()
            if acquired:
                self._hold = (now, caller.f_globals.get('__name__', '?'), caller.f_code.co_qualname)
            if timing is not None:
                timing.add('lock', now - started)
        return acquired

    def release(self):
        warning = None
        if self._hold is not None:
            started, module, function = self._hold
            now = time.perf_counter()
            held = now - started
            if held > 1 and now - self._warned_at >= 60:
                self._warned_at = now
                warning = f'SEND_LOCK held for {held:.3f}s by {module}:{function}'
            self._hold = None
        self._lock.release()
        if warning is not None:
            # A slow or closed journal must not keep the lock held or fail a send.
            try:
                print(warning, file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass

    def __exit__(self, exc_type, exc_value, traceback):
        self.release()

    def locked(self):
        return self._lock.locked()

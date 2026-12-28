"""Measure POST send phases and report long holds of the shared send lock."""
from collections import deque
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from functools import wraps
import json
import os
from pathlib import Path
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
# B1659: the sends that may have reached the agent, by the id that the page gave them. A page that lost the reply reads
# them here: a prompt hook can hold the chat record back for a long time, or block it, so a missing record proves nothing.
ENTERED_MAX = 1000
_entered = deque()  # (pane, id, wall time)
_entered_since = time.time()  # the list is complete for sends after this time
_lock_breaks = [0]  # holders that let other sends run while they wait (SendLock.released)
_open_ids = set()  # (pane, id) of the open sends: a page sends a message again with the same id after a restart (B1743)
# B1743: a clean stop hands the list to the next server, so a page can prove that a send never reached Enter. An older
# file could miss sends that another server typed in between.
CARRY_MAX_AGE = 300


class _RequestTiming:
    def __init__(self):
        self.started = time.perf_counter()
        self.durations = {}
        self.pane = None
        self.send_id = None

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


def open_send(pane, send_id=None):
    """Count this message request as an open send to `pane` until the request ends. send_id: the page's id for it.
    False: a request with this id is open or reached Enter, so this one must not type."""
    timing = _request.get()
    if timing is None or timing.pane is not None or not isinstance(pane, str):
        return True
    if not (isinstance(send_id, str) and 0 < len(send_id) <= 64):
        send_id = None
    with _sends_lock:
        if send_id is not None and ((pane, send_id) in _open_ids
                                    or any(entry[:2] == (pane, send_id) for entry in _entered)):
            return False
        now = time.monotonic()
        for other in [key for key, (count, ended) in _open_sends.items() if not count and now - ended >= SEND_SETTLE]:
            del _open_sends[other]
        _open_sends.setdefault(pane, [0, now])[0] += 1
        if send_id is not None:
            _open_ids.add((pane, send_id))
    timing.pane, timing.send_id = pane, send_id
    return True


def entered():
    """Note that this message request pressed Enter, or may have. Call it before the request ends."""
    global _entered_since
    timing = _request.get()
    if timing is None or timing.send_id is None:
        return
    with _sends_lock:
        _entered.append((timing.pane, timing.send_id, time.time()))
        if len(_entered) > ENTERED_MAX:
            _entered_since = _entered.popleft()[2]


def _close_send(timing):
    if timing.pane is None:
        return
    with _sends_lock:
        entry = _open_sends[timing.pane]
        entry[0] -= 1
        entry[1] = time.monotonic()
        _open_ids.discard((timing.pane, timing.send_id))


def wait_idle(timeout):
    """Wait until no send request is open and no lock holder is in a wait (SendLock.released)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with _sends_lock:
            if not _lock_breaks[0] and not any(count for count, _ in _open_sends.values()):
                return
        time.sleep(.02)


def save(path):
    """Keep the list of entered sends for the next server. The caller holds the send lock, so no Enter can follow."""
    with _sends_lock:
        data = {'saved': time.time(), 'since': _entered_since, 'entered': list(_entered)}
    path = Path(path)
    temporary = path.with_name(path.name + '.tmp')
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as file:
        json.dump(data, file)
    os.replace(temporary, path)


def load(path):
    """Take over the list of the server before, once. Without it the list starts now."""
    global _entered_since
    try:
        text = Path(path).read_text()
        os.unlink(path)  # first: after a crash this list would miss this server's sends
        data = json.loads(text)
        if not 0 <= time.time() - data['saved'] <= CARRY_MAX_AGE:
            return
        entries = [(str(pane), str(send_id), float(at)) for pane, send_id, at in data['entered']]
        since = float(data['since'])
    except (OSError, ValueError, TypeError, KeyError):
        return
    with _sends_lock:
        _entered.extendleft(reversed(entries))
        _entered_since = since


def sending(pane):
    """True while a send to `pane` is open, and for SEND_SETTLE seconds after it ends."""
    with _sends_lock:
        count, ended = _open_sends.get(pane, (0, None))
        return count > 0 or (ended is not None and time.monotonic() - ended < SEND_SETTLE)


def report(pane):
    """What a delivery check asks about `pane`: is a send open, which sends may have reached the agent, and since when
    (epoch ms) that list is complete."""
    is_open = sending(pane)  # first: a send notes its Enter before it ends
    with _sends_lock:
        found = {'entered': [send_id for other, send_id, _ in _entered if other == pane],
                 'enteredSince': int(_entered_since * 1000)}
    return dict(found, sending=True) if is_open else found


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

    @contextmanager
    def released(self):
        """Let other sends run while the holder waits for something slow. The holder has the lock again afterwards, also
        after an error. Protect the pane that the wait is about with a lease (pane_transition)."""
        holder = self._hold[1:]
        with _sends_lock:
            _lock_breaks[0] += 1
        self.release()
        try:
            yield
        finally:
            self._lock.acquire()
            self._hold = (time.perf_counter(), *holder)
            with _sends_lock:
                _lock_breaks[0] -= 1

    def locked(self):
        return self._lock.locked()

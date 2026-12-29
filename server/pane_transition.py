"""Short leases for pane changes that wait outside the global send lock."""
from threading import Lock
import time

WAKING = 'This tab is waking. Try again in a moment.'
SLEEPING = 'This tab is going to sleep.'
STARTING = 'This tab is starting. Try again in a moment.'
COMMAND = 'A command is still running in this tab.'
_lock = Lock()
_leases = {}


class Conflict(RuntimeError):
    pass


def _current(pane):
    lease = _leases.get(pane)
    if lease is not None and lease.clock() >= lease.deadline:
        del _leases[pane]
        return None
    return lease


def reason(pane):
    with _lock:
        lease = _current(pane)
        return lease.message if lease else None


def check(pane):
    if message := reason(pane):
        raise Conflict(message)


class _Lease:
    def __init__(self, pane, message, seconds, clock):
        self.pane = pane
        self.message = message
        self.clock = clock
        self.deadline = clock() + seconds

    def active(self):
        with _lock:
            return _current(self.pane) is self

    def check(self):
        if not self.active():
            raise Conflict('The tab change timed out. Reload and try again.')

    def release(self):
        with _lock:
            if _leases.get(self.pane) is self:
                del _leases[self.pane]


def claim(pane, message, seconds, *, clock=time.monotonic):
    with _lock:
        if lease := _current(pane):
            raise Conflict(lease.message)
        lease = _leases[pane] = _Lease(pane, message, seconds, clock)
        return lease

"""Parsed file contents, kept until the file changes.

One tab list reads the same files for every tab, mostly unchanged since the last list. With 140 tabs the reads
and parses kept the server's one Python core busy (B1735).
"""
import os
import threading
import time
from collections import OrderedDict

SIZE = 2048
# A file written this recently is read again next time: two writes inside one timestamp tick look the same.
SETTLE_NS = 100_000_000

_values = OrderedDict()  # (parse, path) -> (file state, value)
_lock = threading.Lock()


def read(path, parse):
    """parse(path), once for each state of the file. Callers must not change the value they get.

    Raises what os.stat or parse raises, and keeps nothing then. parse must be a module-level function.
    """
    info = os.stat(path)  # before the read: a change during the read gives a new state next time
    state = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    key = (parse, os.fspath(path))
    with _lock:
        hit = _values.get(key)
        if hit and hit[0] == state:
            _values.move_to_end(key)
            return hit[1]
    value = parse(path)
    if time.time_ns() - max(info.st_mtime_ns, info.st_ctime_ns) >= SETTLE_NS:
        with _lock:
            _values[key] = (state, value)
            _values.move_to_end(key)
            while len(_values) > SIZE:
                _values.popitem(last=False)
    return value

"""The newest Codex history files, without a look at every file on each request (B1735).

A user can have 10,000 rollout files. Each stat gives up Python's lock, so on a busy server a full walk takes seconds.
New and removed files are found at once: they change the time of their folder. Only a chat resumed in an old file can be
late. The caller names the files of open tabs, and a full check runs in the background every FULL_CHECK seconds."""
import os
import threading
import time

FULL_CHECK = 600.0
HOT = 60  # the newest known files, which get a new stat on each call
SETTLE_NS = 2_000_000_000  # a folder changed this recently can change again without a new time


class Rollouts:
    def __init__(self):
        self._lock = threading.Lock()
        self._root, self._folders, self._times = None, {}, {}
        self._checked, self._checking = 0.0, False

    def newest(self, root, limit, *, also=()):
        """Paths of the files with the latest modification times, newest first."""
        root = os.fspath(root)
        with self._lock:
            if root != self._root:
                self._root, self._folders, self._times, self._checked = root, {}, {}, time.monotonic()
            self._walk(root)
            hot = sorted(self._times, key=self._times.get, reverse=True)[:max(HOT, limit)]
            self._stat({*hot, *(path for path in map(os.fspath, also) if path in self._times)})
            due = not self._checking and time.monotonic() - self._checked >= FULL_CHECK
            self._checking |= due
            found = sorted(((at, path) for path, at in self._times.items()), reverse=True)[:limit]
        if due:
            try:
                threading.Thread(target=self._check_all, args=(root,), name='codex-rollouts', daemon=True).start()
            except RuntimeError:
                self._checking = False
        return [path for _, path in found]

    def _walk(self, root):
        """List only the folders whose time changed since the last call."""
        left, seen = [root], set()
        while left:
            folder = left.pop()
            try:
                changed = os.stat(folder).st_mtime_ns
                known = self._folders.get(folder)
                if known is None or known[0] != changed:
                    settled = time.time_ns() - changed > SETTLE_NS
                    with os.scandir(folder) as items:
                        items = list(items)
                    children = [item.path for item in items if item.is_dir(follow_symlinks=False)]
                    files = {item.path for item in items
                             if item.name.startswith('rollout-') and item.name.endswith('.jsonl')}
                    self._stat(files - self._times.keys())
                    for path in (known[2] if known else set()) - files:
                        self._times.pop(path, None)
                    known = self._folders[folder] = (changed if settled else None, children, files)
            except OSError:
                continue
            seen.add(folder)
            left += known[1]
        for folder in self._folders.keys() - seen:
            for path in self._folders.pop(folder)[2]:
                self._times.pop(path, None)

    def _stat(self, files):
        for path in files:
            try:
                self._times[path] = os.stat(path).st_mtime
            except OSError:
                self._times.pop(path, None)

    def _check_all(self, root):
        """Read every time without the lock, so requests do not wait for it."""
        try:
            with self._lock:
                files = list(self._times)
            times = {}
            for path in files:
                try:
                    times[path] = os.stat(path).st_mtime
                except OSError:
                    pass
            with self._lock:
                if root == self._root:
                    for path, at in times.items():
                        if path in self._times:
                            self._times[path] = max(at, self._times[path])
        finally:
            with self._lock:
                self._checked, self._checking = time.monotonic(), False


ROLLOUTS = Rollouts()
newest = ROLLOUTS.newest

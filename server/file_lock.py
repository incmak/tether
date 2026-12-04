"""Cross-process lock files that a sandboxed agent cannot hold (B605, after B463 in audit.py).

A workspace-write sandbox (Codex 0.170 to 0.172 on Linux: bubblewrap) can read the whole disk but write only its
workspace and /tmp. flock() needs only an open descriptor, so the sandbox can open any readable lock file O_RDONLY
and hold LOCK_EX for as long as it likes: every server write that waits on that lock then hangs.

A writer lock here has mode 0200 and is opened O_WRONLY. The sandbox gets EACCES (no read bit) when it opens it
read-only and EROFS when it opens it for writing or tries chmod. Only a process that can write the folder can take
the lock. So use it only in folders that a sandbox cannot write: CONFIG, CACHE and ~/.tether outside the folders that
Codex tabs get with --add-dir (backlog, items, reminders; project_launch.codex_folders).

Earlier versions locked the legacy file (often `.lock`, mode 0600 or 0644). A process of such a version can still run
during an update (the server before its restart, a command started before it) or after a rollback. So after its writer
lock, exclusive() also takes the legacy lock, but waits for it at most LEGACY_WAIT seconds: a sandbox can hold it.
When it stays busy, the holder goes on without it, warns once, and does not wait for that file again until it gets it
once more. Non-blocking callers get the same bounded wait. The legacy file is created when it is missing, as earlier
versions did (so both lock the same inode), but never changed or removed: an older version keeps working with it.
The cost: an older process that holds the legacy lock longer than LEGACY_WAIT is no longer excluded. graph_client and
task_sources do network calls under it, and pane_view.zoom_enter and zoom_leave run tmux commands under the zoom lock.
Old and new processes run together only during an update (between the checkout update and the restart) and in
long-lived workers that a backend restart does not end: friday_agent.py (command history, Friday notes, push: file
writes of milliseconds) and open attach.py views (the zoom lock, only when the view leaves).
"""
import contextlib
import errno
import os
import stat
import sys
import time

try:
    import fcntl
except ImportError:  # Windows: no flock; callers keep their own thread locks
    fcntl = None

LEGACY_WAIT = 0.25  # seconds; read at each call, so tests can set 0
WRITER_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, 'O_CLOEXEC', 0)
# Read-write: NFS emulates flock with POSIX locks, and LOCK_EX there needs a descriptor open for writing.
LEGACY_FLAGS = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, 'O_CLOEXEC', 0)
LEGACY_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0)
_SKIP = set()  # (st_dev, st_ino) of legacy files that stayed busy: try them without waiting
_WARNED = set()


def writer_path(legacy):
    """The writer lock beside a legacy lock: `.lock` -> `.writer.lock`, `x.lock` -> `x.writer.lock`, else x.writer.lock."""
    name = os.fspath(legacy)
    if name.endswith('.lock'):
        name = name[:-len('.lock')] + '.writer.lock'
    else:
        name += '.writer.lock'
    return type(legacy)(name) if not isinstance(legacy, str) else name


def open_writer(path, *, dir_fd=None):
    """Open (and create) a 0200 lock file write-only. Refuses anything but a regular file of this user."""
    fd = os.open(path, WRITER_FLAGS, 0o200) if dir_fd is None else os.open(path, WRITER_FLAGS, 0o200, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise OSError(errno.EPERM, 'Not a lock file of this user', os.fspath(path))
        if stat.S_IMODE(info.st_mode) != 0o200:
            os.fchmod(fd, 0o200)  # a lock file made by an earlier build of this code, or under another umask
    except BaseException:
        os.close(fd)
        raise
    return fd


def _warn(path):
    try:
        print(f'Tether: {os.fspath(path)} is held by another process. Going on with the new lock only.',
              file=sys.stderr)
    except Exception:  # noqa: BLE001 - an unavailable stderr must not fail the write
        pass


def _take_legacy(fd, path, wait):
    """True when the legacy lock is held. False after `wait` seconds (or at once for a file that stayed busy through
    a full wait before)."""
    info = os.fstat(fd)
    key = (info.st_dev, info.st_ino)
    deadline = time.monotonic() + (0 if key in _SKIP else wait)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                return False  # this file system cannot lock it (for example EBADF, ENOLCK): no legacy lock
        else:
            _SKIP.discard(key)
            return True
        left = deadline - time.monotonic()
        if left <= 0:
            break
        time.sleep(min(0.01, left))
    if wait > 0:
        _SKIP.add(key)  # it stayed busy for a full wait: a sandbox may hold it for good
    if key not in _WARNED:
        _WARNED.add(key)
        _warn(path)
    return False


def _open_legacy(path, dir_fd):
    """The legacy lock opened for locking, or None when there is none. It must never stop the writer: an earlier
    version made it, and the writer lock already excludes this version."""
    def opened(flags):
        return os.open(path, flags, 0o600) if dir_fd is None else os.open(path, flags, 0o600, dir_fd=dir_fd)
    try:
        return opened(LEGACY_FLAGS)
    except IsADirectoryError:
        try:
            return opened(LEGACY_DIR_FLAGS)
        except OSError:
            return None
    except OSError:  # not writable, a link, or no folder: an earlier version failed to lock it too
        return None


@contextlib.contextmanager
def exclusive(path, *, legacy=True, blocking=True, dir_fd=None):
    """Hold an exclusive cross-process lock.

    legacy=True: `path` is the lock file that earlier versions used. The writer lock is writer_path(path).
    legacy=False: `path` is a new lock file with no older version (for example a per-owner lease).
    legacy=<path>: `path` is the writer lock and this is the legacy file (it may be a directory).
    blocking=False: raise BlockingIOError at once when another writer holds the writer lock.
    dir_fd: both paths are relative to this open directory.
    Yields True. Without fcntl it yields at once."""
    if fcntl is None:
        yield True
        return
    if legacy is True:
        writer, old = writer_path(path), path
    else:
        writer, old = path, (legacy or None)
    fd = open_writer(writer, dir_fd=dir_fd)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        if old is None:
            yield True
            return
        legacy_fd = _open_legacy(old, dir_fd)
        if legacy_fd is None:
            yield True
            return
        try:
            _take_legacy(legacy_fd, old, LEGACY_WAIT)
            yield True
        finally:
            os.close(legacy_fd)
    finally:
        os.close(fd)

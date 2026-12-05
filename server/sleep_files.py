"""Bounded file checks for Sleep. A change invalidates the preflight observation."""
import os
from pathlib import Path
import stat


def read_small(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
    with os.fdopen(fd, 'rb') as file:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError(f'Cannot read bounded file {Path(path).name}.')
        data = file.read(limit + 1)
        if len(data) > limit:
            raise ValueError(f'File {Path(path).name} exceeded the size limit.')
        return data


def _stamp(path):
    try:
        info = path.stat()
        return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    except (FileNotFoundError, NotADirectoryError):
        return None  # A path below a regular file cannot exist; the parent's own stamp catches a replacement.


class Files:
    """Remember each source before it is read, including directories that can gain new sources."""
    def __init__(self):
        self.stamps = {}

    def watch(self, path):
        path = Path(path)
        if path not in self.stamps:
            if len(self.stamps) >= 4096:
                raise ValueError('Too many files to verify Sleep.')
            self.stamps[path] = _stamp(path)

    def database(self, path):
        for suffix in ('', '-wal', '-journal'):
            self.watch(str(path) + suffix)

    def unchanged(self, check_time):
        for path, stamp in self.stamps.items():
            check_time()
            if _stamp(path) != stamp:
                return False
        return True

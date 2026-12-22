"""Small WebP copies of pictures for the Files explorer, kept on disk under paths.FILE_THUMBS.

The caller (files.py) checks the path and opens the file. The name of a copy is a hash of the file's identity, its last
change, its size and the wanted side, so a changed file gets a new copy and an old one is never served for it.
"""
import hashlib
import os
import secrets
import threading

import image_shrink
import paths

SIDES = {'small': 256, 'large': 1024}
VERSION = 1  # raise it when the encoder settings change
CACHE_BYTES = 256 * 1024 * 1024
PRUNE_EVERY = 200
# Each encode holds a whole decoded picture in memory, so only a few run at once, for all pages together.
ENCODES = threading.BoundedSemaphore(4)

_lock = threading.Lock()
_running = {}  # name -> [lock, users]: two requests for one picture encode it once
_writes = 0


def name_of(real, st, side):
    text = '\0'.join(map(str, (VERSION, side, st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size, os.fspath(real))))
    return hashlib.sha256(text.encode('utf-8', 'surrogateescape')).hexdigest()[:40]


def _read(name):
    try:
        data = (paths.FILE_THUMBS / name).read_bytes()
    except OSError:
        return None
    return data if image_shrink.webp_size(data) else None


def _write(name, data):
    """Keep a copy. A full or read-only disk only costs the next request another encode."""
    global _writes
    folder = paths.FILE_THUMBS
    part = folder / f'{name}.{secrets.token_hex(4)}.part'
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
        with os.fdopen(fd, 'wb') as out:
            out.write(data)
        os.replace(part, folder / name)
    except OSError:
        part.unlink(missing_ok=True)
        return
    with _lock:
        _writes += 1
        due = _writes % PRUNE_EVERY == 1
    if due:
        prune()


def prune(limit=None):
    """Remove the oldest copies until the folder is under 80% of the limit."""
    limit = CACHE_BYTES if limit is None else limit
    found = []
    try:
        with os.scandir(paths.FILE_THUMBS) as entries:
            for entry in entries:
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                found.append((st.st_mtime_ns, st.st_size, entry.path))
    except OSError:
        return
    total = sum(size for _, size, _ in found)
    if total <= limit:
        return
    for _, size, path in sorted(found):
        try:
            os.unlink(path)
        except OSError:
            continue
        total -= size
        if total <= limit * 0.8:
            return


def get(name, side, load):
    """The WebP for this name: the kept copy, or a new one from load() (the file's bytes). None when it cannot be made."""
    if data := _read(name):
        return data
    with _lock:
        entry = _running.setdefault(name, [threading.Lock(), 0])
        entry[1] += 1
    try:
        with entry[0]:
            if data := _read(name):
                return data
            with ENCODES:
                data = image_shrink.thumbnail(load(), side)
            if data:
                _write(name, data)
            return data
    finally:
        with _lock:
            entry[1] -= 1
            if not entry[1]:
                _running.pop(name, None)

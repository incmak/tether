"""Small WebP copies of pictures for the Files explorer and the chat, kept on disk under paths.FILE_THUMBS.

The caller (files.py) checks the path and opens the file. The name of a copy is a hash of the file's identity, its last
change, its size and the wanted side, so a changed file gets a new copy and an old one is never served for it.
Files and chat links never open this folder (media_files.closed_folders).
"""
import contextlib
import hashlib
import os
import re
import secrets
import stat
import threading

import image_shrink
import paths

SIDES = {'small': 256, 'large': 1024}
CHAT_SIDE = 512  # a 132 px wide box in the chat, on a phone with 3 pixels per px; ui/src/ChatPicture.tsx has the same number
VERSION = 1  # raise it when the encoder settings change
CACHE_BYTES = 256 * 1024 * 1024
PRUNE_EVERY = 200
COPY_BYTES = 4 * 1024 * 1024  # a 1024 px WebP is far smaller; a larger file is not one of ours
# Tether reads, writes and prunes only in a real folder that it marked, and only its own regular files.
MARK = '.tether-file-thumbs'
COPY = re.compile(r'[0-9a-f]{40}(\.[0-9a-f]{8}\.part)?')
# Each encode holds a whole decoded picture in memory, so only a few run at once, for all pages together.
ENCODES = threading.BoundedSemaphore(4)

_lock = threading.Lock()
_running = {}  # name -> [lock, users]: two requests for one picture encode it once
_writes = 0


def name_of(real, st, side):
    text = '\0'.join(map(str, (VERSION, side, st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size, os.fspath(real))))
    return hashlib.sha256(text.encode('utf-8', 'surrogateescape')).hexdigest()[:40]


def chat_name(transcript, source, key, index):
    text = '\0'.join(map(str, ('chat', VERSION, CHAT_SIDE, os.fspath(transcript), source, key, index)))
    return hashlib.sha256(text.encode('utf-8', 'surrogateescape')).hexdigest()[:40]


@contextlib.contextmanager
def _folder(create=False):
    """A descriptor for the folder with Tether's mark. OSError when it is a link or holds something else.
    Each step uses this descriptor, so a folder that is swapped later changes nothing. create: mark a new or empty folder."""
    if create:
        paths.FILE_THUMBS.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = os.open(paths.FILE_THUMBS, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        if create:
            with _lock:
                if not os.listdir(folder):
                    os.close(os.open(MARK, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600, dir_fd=folder))
        if not stat.S_ISREG(os.stat(MARK, dir_fd=folder, follow_symlinks=False).st_mode):
            raise OSError('The mark is not a file.')
        yield folder
    finally:
        os.close(folder)


def _read(name):
    try:
        with _folder() as folder:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder)
            with os.fdopen(fd, 'rb') as file:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_size > COPY_BYTES:
                    return None
                data = file.read(COPY_BYTES + 1)
    except OSError:
        return None
    return data if len(data) <= COPY_BYTES and image_shrink.webp_size(data) else None


def _write(name, data):
    """Keep a copy. A full or read-only disk, or a folder of someone else, only costs the next request another encode."""
    global _writes
    if len(data) > COPY_BYTES:
        return
    part = f'{name}.{secrets.token_hex(4)}.part'
    try:
        with _folder(create=True) as folder:
            fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600, dir_fd=folder)
            try:
                with os.fdopen(fd, 'wb') as out:
                    out.write(data)
                os.replace(part, name, src_dir_fd=folder, dst_dir_fd=folder)
            except OSError:
                with contextlib.suppress(OSError):
                    os.unlink(part, dir_fd=folder)
                return
    except OSError:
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
    with contextlib.suppress(OSError), _folder() as folder:
        for name in os.listdir(folder):
            if not COPY.fullmatch(name):
                continue
            with contextlib.suppress(OSError):
                st = os.stat(name, dir_fd=folder, follow_symlinks=False)
                if stat.S_ISREG(st.st_mode):
                    found.append((st.st_mtime_ns, st.st_size, name))
        total = sum(size for _, size, _ in found)
        if total <= limit:
            return
        for _, size, name in sorted(found):
            try:
                os.unlink(name, dir_fd=folder)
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

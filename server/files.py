"""The Files explorer: browse, preview, download and change files under one root folder (MOBILE_TMUX_FILES_ROOT, else home).

Paths go in and out as ~/... where ~ is the root. Every path is resolved (symlinks too) and must stay inside the root.

Secret paths (folders in media_files.PRIVATE, file names that match media_files.SECRET) are hidden. POST files/secrets opens a
10-minute window, kept on the server, in which list, stat and preview show them. Downloads, zips, search and every write stay
blocked for secret paths, window or not.
The Calls credential folder is hidden even during that window.

Writes never follow symlinks after the root check: folders are opened one component at a time from the root with O_NOFOLLOW,
and every change uses those folder descriptors (openat-style). A symlink as the item to change is refused. Delete moves items
to the freedesktop trash (~/.local/share/Trash) with a .trashinfo file; nothing is deleted for good.
"""
import codecs
import collections
import ctypes
import datetime
import errno
import fcntl
import fnmatch
import hashlib
import heapq
import json
import mimetypes
import os
import pwd
import re
import secrets
import shutil
import stat
import sys
import threading
import time
import unicodedata
import weakref
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

import file_thumbs
import paths
import media_files
import prefs_sync
import repo_panel

PREFIX = '/mobile/api/files/'
UPLOAD_LIMIT = 2 * 1024 ** 3
CHUNK = 1024 * 1024
JSON_LIMIT = 262144
MAX_PATHS = 1000
MAX_ENTRIES = 5000
SCAN_LIMIT = 50000
SEARCH_HITS = 500
SEARCH_FOUND = 5000  # matches to rank before the walk stops
SEARCH_SECONDS = 5.0
SIZE_SECONDS = 15.0
SECRET_WINDOW = 600
TEXT_BYTES = 256 * 1024
TEXT_LINES = 2000
LINE_CHARS = 2000
IMAGE_LIMIT = 25 * 1024 * 1024
ITEMS_LIMIT = 10000
PINNED_LIMIT = 200
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# O_NONBLOCK: opening a named pipe (FIFO) to read would otherwise wait for a writer forever. It changes nothing for regular files.
READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
NEW_FILE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
COPY_STAGE_PREFIX = '.tether-copy-'
COPY_LEASE_SUFFIX = '.lease'
COPY_STAGE = re.compile(re.escape(COPY_STAGE_PREFIX) + r'[0-9a-f]{32}(?:\.lease)?', re.I)
COPY_LEASE = re.compile(rb'tether-copy-v1 (\d+) (\d+)\n')
# Folders search does not go into (their own names can still match).
SEARCH_SKIP = repo_panel.SKIP | {'.git'}

KINDS = {
    'image': {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.bmp', '.ico', '.avif', '.heic', '.tif', '.tiff'},
    'video': {'.mp4', '.webm', '.mov', '.m4v', '.mkv', '.avi'},
    'audio': {'.mp3', '.m4a', '.wav', '.ogg', '.flac', '.aac', '.opus'},
    'pdf': {'.pdf'},
    'archive': {'.zip', '.tar', '.gz', '.tgz', '.bz2', '.xz', '.zst', '.7z', '.rar', '.jar', '.whl', '.deb', '.dmg'},
    'code': {'.py', '.js', '.jsx', '.mjs', '.cjs', '.ts', '.tsx', '.css', '.scss', '.html', '.htm', '.xml', '.sh', '.zsh',
             '.bash', '.sql', '.go', '.rs', '.java', '.kt', '.swift', '.c', '.h', '.cc', '.cpp', '.hpp', '.rb', '.php',
             '.lua', '.tf', '.graphql', '.proto', '.vue', '.svelte', '.ipynb', '.diff', '.patch'},
}
TEXT_SUFFIXES = (media_files.TEXT_SUFFIXES - KINDS['code'] - KINDS['image']) | {'.rst', '.env.example'}
INLINE_TYPES = {'image', 'video', 'audio', 'pdf'}

clock = time.time  # tests replace this to move time
_window = {'until': 0.0}
_window_lock = threading.Lock()
_text_locks = weakref.WeakValueDictionary()
_text_locks_guard = threading.Lock()


class FilesError(ValueError):
    """An answer for the page: HTTP status, a short code and a plain sentence."""

    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


def invalid(message):
    return FilesError(400, 'invalid', message)


def gone():
    return FilesError(404, 'missing', 'That file or folder is gone.')


def outside():
    return FilesError(403, 'outside', 'Tether shows files in your home folder only.')


def hidden_secret():
    return FilesError(403, 'secret', 'Tether keeps this hidden because it may hold keys or tokens.')


def changed():
    return FilesError(409, 'changed', 'That folder changed while Tether worked. Try again.')


# ---- the secret window ----

def secrets_state():
    until = _window['until']
    on = clock() < until
    return {'on': on, 'expires_at': until if on else None}


def set_secrets(on):
    if not isinstance(on, bool):
        raise invalid('Send {"on": true} or {"on": false}.')
    with _window_lock:
        _window['until'] = clock() + SECRET_WINDOW if on else 0.0
    return secrets_state()


def window_open():
    return clock() < _window['until']


# ---- paths ----

def files_root(root=None):
    return Path(root or os.environ.get('MOBILE_TMUX_FILES_ROOT') or os.path.expanduser('~')).resolve()


def shown(path, root):
    path = Path(path)
    return '~' if path == root else '~/' + str(path.relative_to(root))


def parts_of(path, root):
    return () if path == root else Path(path).relative_to(root).parts


def in_copy_stage(path, root):
    return any(COPY_STAGE.fullmatch(part) for part in parts_of(path, root))


def inside(path, root):
    return path == root or root in path.parents


def secret_parts(parts, is_dir):
    """True when a folder on the way is private, or the item itself is a private folder or a secret-looking file."""
    if not parts:
        return False
    if any(part in media_files.PRIVATE for part in parts[:-1]):
        return True
    last = parts[-1]
    return last in media_files.PRIVATE if is_dir else bool(media_files.SECRET.search(last))


def is_secret(path, root, is_dir):
    return secret_parts(parts_of(path, root), is_dir)


def lexical(text, root):
    """The absolute path that `text` (~/... or absolute) names, with . and .. folded. Not resolved yet."""
    if not isinstance(text, str) or not text or '\0' in text or len(text) > 4096:
        raise invalid('Choose a file or folder.')
    if text == '~' or text.startswith('~/'):
        text = str(root) + text[1:]
    if not os.path.isabs(text):
        raise invalid('Use a path that starts with ~/.')
    path = Path(os.path.normpath(text))
    if not inside(path, root):
        raise outside()
    if in_copy_stage(path, root):
        raise gone()
    return path


def locate(text, root, allow_secret=False):
    """(lexical path, real path, is_dir, secret) for a read. A secret path passes only when allowed and the window is open."""
    lex = lexical(text, root)
    closed = media_files.closed_folders()
    if media_files.in_closed(lex, closed):
        raise hidden_secret()
    try:
        real = lex.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise gone() from exc
    if media_files.in_closed(real, closed):
        raise hidden_secret()
    if not inside(real, root):
        raise outside()
    if in_copy_stage(real, root):
        raise gone()
    is_dir = real.is_dir()
    secret = is_secret(lex, root, is_dir) or is_secret(real, root, is_dir)
    if secret and not (allow_secret and window_open()):
        raise hidden_secret()
    return lex, real, is_dir, secret


def open_dir(root, real):
    """A descriptor for folder `real` (resolved, under root), opened one component at a time without following symlinks."""
    fd = os.open(root, DIR_FLAGS)
    try:
        for part in parts_of(real, root):
            following = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = following
    except OSError as exc:
        os.close(fd)
        raise changed() if not isinstance(exc, FileNotFoundError) else gone() from exc
    return fd


def open_read(root, real):
    """A read descriptor for regular file `real` that follows no symlink on the way."""
    folder = open_dir(root, real.parent)
    try:
        fd = os.open(real.name, READ_FLAGS, dir_fd=folder)
    except FileNotFoundError as exc:
        raise gone() from exc
    except OSError as exc:
        raise changed() from exc
    finally:
        os.close(folder)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise invalid('That is not a file.')
    return fd


def check_name(name):
    if not isinstance(name, str) or name in ('', '.', '..') or '/' in name or '\0' in name or len(name.encode()) > 255:
        raise invalid('Use a name without "/" (at most 255 bytes).')
    if COPY_STAGE.fullmatch(name):
        raise invalid('Choose another name. Tether reserves this name for temporary copies.')
    return name


def numbered(name, is_dir):
    """Candidate names: name, then "stem (2).ext", "stem (3).ext", ..."""
    stem, ext = (name, '') if is_dir else os.path.splitext(name)
    base, start = stem, 2
    found = re.fullmatch(r'(.*) \((\d{1,6})\)', stem)
    if found:
        base, start = found.group(1), int(found.group(2)) + 1
    yield name
    for number in range(start, start + 10000):
        yield '%s (%d)%s' % (base, number, ext)


def exists_at(folder, name):
    try:
        os.stat(name, dir_fd=folder, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


def claim(name, is_dir, create, *, destination=None):
    """Run create(candidate) for name, "name (2)", ... until one does not raise FileExistsError. Returns (name, result)."""
    closed = media_files.closed_folders() if destination is not None else None
    for candidate in numbered(name, is_dir):
        if len(candidate.encode()) > 255:
            break
        if closed is not None:
            refuse_closed_write(destination / candidate, closed)
        try:
            return candidate, create(candidate)
        except FileExistsError:
            continue
    raise FilesError(409, 'exists', 'Too many items with that name.')


# ---- kinds and entries ----

def kind_of(name, is_dir):
    if is_dir:
        return 'folder'
    suffix = os.path.splitext(name)[1].lower()
    for kind, suffixes in KINDS.items():
        if suffix in suffixes:
            return kind
    if suffix in TEXT_SUFFIXES or name in media_files.TEXT_NAMES or name.lower().endswith(('rc', '.example')):
        return 'text'
    return 'other'


def mime_of(name, is_dir):
    if is_dir:
        return 'inode/directory'
    return mimetypes.guess_type(name)[0] or ('text/plain' if kind_of(name, False) in ('text', 'code') else 'application/octet-stream')


def raw_url(path_text):
    return PREFIX + 'raw?path=' + quote(path_text, safe='/~')


def entry_row(name, path_text, is_dir, link, st, secret):
    return {'name': name, 'path': path_text, 'dir': is_dir, 'link': link, 'size': None if is_dir else st.st_size,
            'modified': st.st_mtime, 'kind': kind_of(name, is_dir), 'hidden': name.startswith('.'), 'secret': secret,
            'git': None}


def scan_entry(dirent, folder_lex, root, show_hidden, window, closed):
    """One list/search row for a scandir entry, or None when it is left out."""
    name = dirent.name
    if COPY_STAGE.fullmatch(name) or (name.startswith('.') and not show_hidden):
        return None
    try:
        link = dirent.is_symlink()
        if link:
            target = Path(dirent.path).resolve(strict=True)
            if not inside(target, root) or in_copy_stage(target, root):
                return None
            st = target.stat()
        else:
            target = Path(dirent.path)
            st = dirent.stat(follow_symlinks=False)
    except (OSError, RuntimeError):
        return None
    if media_files.in_closed(target, closed):
        return None
    is_dir = stat.S_ISDIR(st.st_mode)
    secret = is_secret(folder_lex / name, root, is_dir) or is_secret(target, root, is_dir)
    if secret and not window:
        return None
    return entry_row(name, shown(folder_lex / name, root), is_dir, link, st, secret)


def git_info(folder, root):
    """(repo ~path, branch, {child name: 'M'|'A'|'?'}) for a real folder inside a repository, else None."""
    top = repo_panel.toplevel(folder)
    if not top or not inside(top, root) or is_secret(top, root, True):
        return None
    rel = '' if folder == top else str(folder.relative_to(top))
    safe = repo_panel.no_filters(top)
    code, out = repo_panel.git(top, 'status', '--porcelain=v2', '--branch', '-z', '--untracked-files=normal',
                               '--ignore-submodules=all', '--', ':(literal)' + rel if rel else '.', safe=safe)
    if code != 0:
        return shown(top, root), None, {}
    branch, changes = repo_panel.parse_status(out)
    states, top_parts = {}, parts_of(top, root)
    closed = media_files.closed_folders()
    for path, item in changes.items():
        if (media_files.in_closed(top / path, closed) or in_copy_stage(top / path, root)
                or secret_parts(top_parts + Path(path).parts, path.endswith('/'))):
            continue  # a badge must not reveal a hidden file
        if rel:
            if not path.startswith(rel + '/'):
                continue
            path = path[len(rel) + 1:]
        first, _, rest = path.partition('/')
        if not first:
            continue
        if rest or path.endswith('/'):  # something inside a child folder
            state = '?' if item['status'] == '?' else 'M'
        else:
            state = item['status'] if item['status'] in ('A', '?') else 'M'
        if states.get(first) != 'M':
            states[first] = 'M' if states.get(first) and states[first] != state else state
    return shown(top, root), branch.get('branch'), states


def natural(name):
    """A sort key that puts "shot 2" before "shot 10"."""
    return [int(part) if at % 2 else part for at, part in enumerate(re.split(r'(\d+)', name.lower()))], name


def sort_entries(entries, sort, order):
    if sort not in ('name', 'modified', 'size', 'kind') or order not in ('asc', 'desc'):
        raise invalid('Sort by name, modified, size or kind; order asc or desc.')
    by_name = lambda item: natural(item['name'])
    keys = {'name': by_name, 'modified': lambda item: (item['modified'], by_name(item)),
            'size': lambda item: (item['size'] or 0, by_name(item)), 'kind': lambda item: (item['kind'], by_name(item))}
    folders = sorted((item for item in entries if item['dir']), key=keys['name' if sort in ('size', 'kind') else sort],
                     reverse=order == 'desc')
    others = sorted((item for item in entries if not item['dir']), key=keys[sort], reverse=order == 'desc')
    return folders + others


# ---- reads ----

def list_folder(text='~', hidden=False, sort='name', order='asc', root=None):
    root = files_root(root)
    lex, real, is_dir, secret = locate(text or '~', root, allow_secret=True)
    if not is_dir:
        raise invalid('That is not a folder.')
    window = window_open()
    closed = media_files.closed_folders()
    entries, leases, truncated = [], [], False
    try:
        with os.scandir(real) as items:
            for count, dirent in enumerate(items):
                if count >= SCAN_LIMIT:
                    truncated = True
                    break
                if dirent.name.endswith(COPY_LEASE_SUFFIX) and COPY_STAGE.fullmatch(dirent.name):
                    leases.append(dirent.name)
                    continue
                row = scan_entry(dirent, lex, root, hidden, window, closed)
                if row:
                    entries.append(row)
    except OSError as exc:
        raise FilesError(403, 'unreadable', 'Tether cannot read that folder.') from exc
    if leases and not secret:
        recover_copy_stages(root, real, leases)
    info = None if secret else git_info(real, root)
    if info:
        for row in entries:
            row['git'] = info[2].get(row['name'])
    entries = sort_entries(entries, sort, order)
    truncated = truncated or len(entries) > MAX_ENTRIES
    return {'path': shown(lex, root), 'name': lex.name if lex != root else '~', 'parent': shown(lex.parent, root) if lex != root else None,
            'repo': info[0] if info else None, 'entries': entries[:MAX_ENTRIES], 'truncated': truncated, 'secrets': secrets_state()}


def stat_path(text, root=None):
    root = files_root(root)
    lex, real, is_dir, secret = locate(text, root, allow_secret=True)
    st = real.stat()
    items = None
    if is_dir:
        items = 0
        try:
            with os.scandir(real) as children:
                for child in children:
                    if COPY_STAGE.fullmatch(child.name):
                        continue
                    items += 1
                    if items >= ITEMS_LIMIT:
                        break
        except OSError:
            items = None
    try:
        owner = pwd.getpwuid(st.st_uid).pw_name
    except KeyError:
        owner = str(st.st_uid)
    git = None
    if not secret:
        info = git_info(real.parent, root) if real != root else None
        if info:
            git = {'repo': info[0], 'branch': info[1], 'state': info[2].get(real.name)}
        elif is_dir:
            own = git_info(real, root)
            git = {'repo': own[0], 'branch': own[1], 'state': None} if own else None
    name = lex.name if lex != root else '~'
    return {'path': shown(lex, root), 'name': name, 'parent': shown(lex.parent, root) if lex != root else None, 'dir': is_dir,
            'link': lex.is_symlink(), 'size': None if is_dir else st.st_size, 'items': items, 'modified': st.st_mtime,
            'owner': owner, 'mode': stat.filemode(st.st_mode)[1:], 'mime': mime_of(real.name, is_dir),
            'kind': kind_of(real.name, is_dir), 'hidden': name.startswith('.'), 'secret': secret, 'git': git}


def preview(text, root=None):
    root = files_root(root)
    lex, real, is_dir, secret = locate(text, root, allow_secret=True)
    path_text = shown(lex, root)
    if is_dir:
        return {'path': path_text, 'kind': 'none', 'reason': 'folder', 'size': None}
    kind = kind_of(real.name, False)
    try:
        fd = open_read(root, real)
    except FilesError:
        return {'path': path_text, 'kind': 'none', 'reason': 'unreadable', 'size': None}
    with os.fdopen(fd, 'rb') as handle:
        size = os.fstat(handle.fileno()).st_size
        if kind in INLINE_TYPES:
            if secret:
                return {'path': path_text, 'kind': 'none', 'reason': 'secret', 'size': size}
            if kind == 'image' and size > IMAGE_LIMIT:
                return {'path': path_text, 'kind': 'none', 'reason': 'too-large', 'size': size}
            return {'path': path_text, 'kind': kind, 'url': raw_url(path_text), 'mime': mime_of(real.name, False), 'size': size}
        data = handle.read(TEXT_BYTES + 1)
    if b'\0' in data[:8000]:
        return {'path': path_text, 'kind': 'none', 'reason': 'binary', 'size': size}
    cut = len(data) > TEXT_BYTES
    try:
        body = codecs.getincrementaldecoder('utf-8')().decode(data[:TEXT_BYTES], final=not cut)
    except UnicodeDecodeError:
        if kind not in ('text', 'code'):
            return {'path': path_text, 'kind': 'none', 'reason': 'binary', 'size': size}
        body = data[:TEXT_BYTES].decode('utf-8', errors='replace')
    lines = body.splitlines()
    if cut and lines:
        lines.pop()  # the last line may be cut in half
    truncated = cut or len(lines) > TEXT_LINES
    return {'path': path_text, 'kind': 'text', 'lines': [line[:LINE_CHARS] for line in lines[:TEXT_LINES]],
            'truncated': truncated, 'size': size}


def plain_text(text):
    """Text to compare: one form for composed and decomposed accents, no upper case."""
    return (text if text.isascii() else unicodedata.normalize('NFC', text)).lower()


def search_rank(q):
    """A function (name, its folder below the searched one) -> rank, or None when a word of q does not match. 0 is best.

    Each word must match, in any order. * and ? are wildcards for the full name. A word with "/" matches the path."""
    words = plain_text(q).split()
    if not words:
        return None
    phrase = ' '.join(words)
    # fnmatch builds a pattern that cannot backtrack for long, whatever the word holds.
    globs = {word: re.compile(fnmatch.translate(word.replace('[', '[[]'))) for word in words if '*' in word or '?' in word}
    starts = {word: re.compile(r'(?:^|[\W_])' + re.escape(word)) for word in words}

    def rank(name, below):
        name = plain_text(name)
        worst = 0
        for word in words:
            text = plain_text(below) + name if '/' in word else name
            if word in globs:
                if not globs[word].match(text):
                    return None
                continue
            at = text.find(word)
            if at < 0:
                return None
            worst = max(worst, 1 if at == 0 else 2 if starts[word].search(text) else 3)
        return 0 if phrase in (name, os.path.splitext(name)[0]) else worst

    return rank


def search(text='~', q='', hidden=False, root=None):
    root = files_root(root)
    if not isinstance(q, str) or not 1 <= len(q) <= 200:
        raise invalid('Type 1 to 200 characters to search.')
    lex, real, is_dir, _ = locate(text or '~', root, allow_secret=False)
    if not is_dir:
        raise invalid('That is not a folder.')
    rank = search_rank(q)
    if not rank:
        raise invalid('Type 1 to 200 characters to search.')
    found, truncated, timed_out, secret = [], False, False, 0
    # Secret folders have dot names. With hidden files off and the secret window closed they are left out as hidden.
    tell = hidden or secrets_state()['on']
    started = time.monotonic()
    closed = media_files.closed_folders()
    shut = {str(folder) for folder in closed}

    def walks(dirent):
        """May the walk go into this child? The same rules as scan_entry, on text: a big home has tens of thousands of folders."""
        name = dirent.name
        return ((hidden or not name.startswith('.')) and dirent.is_dir(follow_symlinks=False) and name not in SEARCH_SKIP
                and name not in media_files.PRIVATE and not COPY_STAGE.fullmatch(name) and dirent.path not in shut)

    queue = collections.deque([(str(real), '', 0)])
    while queue and not truncated and not timed_out:
        folder, below, depth = queue.popleft()
        try:
            with os.scandir(folder) as children:
                for dirent in children:
                    if time.monotonic() - started > SEARCH_SECONDS:
                        timed_out = True
                        break
                    score = rank(dirent.name, below)
                    # Every hit passes the full check, whatever the walk did.
                    row = scan_entry(dirent, lex / below, root, hidden, False, closed) if score is not None else None
                    if tell and not row and dirent.name in media_files.PRIVATE and dirent.name not in SEARCH_SKIP and dirent.is_dir(follow_symlinks=False):
                        secret += 1
                    if row:
                        found.append(((score, depth, natural(row['name']), row['path']), row))
                        if len(found) >= SEARCH_FOUND:
                            truncated = True
                            break
                    if walks(dirent):
                        queue.append((dirent.path, below + dirent.name + '/', depth + 1))
        except OSError:
            continue  # a folder that cannot be read has no hits
    best = heapq.nsmallest(SEARCH_HITS, found, key=lambda item: item[0])
    return {'path': shown(lex, root), 'q': q, 'hits': [row for _, row in best],
            'truncated': truncated or len(found) > SEARCH_HITS, 'timed_out': timed_out,
            'skipped': {'secret': secret}, 'secrets': secrets_state()}


def places(session_rows=(), root=None):
    root = files_root(root)
    pinned = []
    stored = prefs_sync.load()['prefs'].get('files.pinned') or []
    for item in stored:
        if not isinstance(item, str):
            continue
        try:
            lex, real, is_dir, _ = locate(item, root)
            pinned.append({'path': shown(lex, root), 'name': '~' if lex == root else lex.name, 'exists': is_dir})
        except FilesError as exc:
            if exc.code == 'missing':
                pinned.append({'path': item, 'name': Path(item).name or item, 'exists': False})
    sessions = []
    for row in session_rows:
        cwd = row.get('cwd')
        try:
            lex, real, is_dir, _ = locate(cwd, root)
        except FilesError:
            continue
        if is_dir:
            sessions.append({'session': row.get('session'), 'name': row.get('name'), 'agent': row.get('agent'),
                             'cwd': shown(lex, root)})
    usage = shutil.disk_usage(root)
    return {'home': '~', 'pinned': pinned, 'sessions': sessions,
            'disk': {'total': usage.total, 'used': usage.used, 'free': usage.free}, 'secrets': secrets_state()}


# ---- zip and its size ----

def path_list(values):
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_PATHS or not all(isinstance(item, str) for item in values):
        raise invalid('Choose 1 to %d items.' % MAX_PATHS)
    return values


def zip_tops(texts, root):
    """[(arc name, real path, is_dir)] for the chosen items. A named secret path refuses the whole request."""
    tops, used = [], set()
    for text in path_list(texts):
        lex, real, is_dir, _ = locate(text, root, allow_secret=False)
        name = real.name or 'home'
        arc = next(candidate for candidate in numbered(name, is_dir) if candidate not in used)
        used.add(arc)
        tops.append((arc, real, is_dir))
    return tops


def walk_tree(real, root, counts, deadline=None):
    """(relative parts, is_dir, stat, folder fd, name) for everything below folder `real`. No symlinks, no secrets."""
    closed = media_files.closed_folders()
    for dirpath, dirnames, filenames, dirfd in os.fwalk(real, follow_symlinks=False):
        base = Path(dirpath)
        keep = []
        for name in sorted(dirnames) + sorted(filenames):
            if COPY_STAGE.fullmatch(name):
                continue
            if deadline and time.monotonic() > deadline:
                counts['partial'] = True
                dirnames[:] = []
                return
            try:
                st = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
            except OSError:
                counts['unreadable'] += 1
                continue
            if stat.S_ISLNK(st.st_mode):
                counts['links'] += 1
                continue
            is_dir = stat.S_ISDIR(st.st_mode)
            if media_files.in_closed(base / name, closed) or is_secret(base / name, root, is_dir):
                counts['secret'] += 1
                continue
            if not is_dir and not stat.S_ISREG(st.st_mode):
                counts['unreadable'] += 1
                continue
            if is_dir:
                keep.append(name)
            yield (base / name).relative_to(real).parts, is_dir, st, dirfd, name
        dirnames[:] = keep


def new_counts():
    return {'secret': 0, 'links': 0, 'unreadable': 0, 'partial': False}


def size_of(texts, root=None):
    root = files_root(root)
    tops = zip_tops(texts, root)
    counts, files, folders, total = new_counts(), 0, 0, 0
    deadline = time.monotonic() + SIZE_SECONDS
    for _, real, is_dir in tops:
        if not is_dir:
            files += 1
            total += real.stat().st_size
            continue
        folders += 1
        for _, child_dir, st, _, _ in walk_tree(real, root, counts, deadline):
            if child_dir:
                folders += 1
            else:
                files += 1
                total += st.st_size
        if counts['partial']:
            break
    skipped = {key: counts[key] for key in ('secret', 'links', 'unreadable')}
    notes = []
    if skipped['secret']:
        notes.append('%d secret item%s will be left out.' % (skipped['secret'], '' if skipped['secret'] == 1 else 's'))
    if skipped['links']:
        notes.append('%d link%s will be left out.' % (skipped['links'], '' if skipped['links'] == 1 else 's'))
    if skipped['unreadable']:
        notes.append('%d unreadable item%s will be left out.' % (skipped['unreadable'], '' if skipped['unreadable'] == 1 else 's'))
    return {'paths': [shown(lexical(text, root), root) for text in texts], 'files': files, 'folders': folders, 'bytes': total,
            'skipped': skipped, 'partial': counts['partial'], 'note': ' '.join(notes) or None}


def zip_time(st):
    stamp = time.localtime(max(st.st_mtime, 315532800))  # zip cannot hold dates before 1980
    return stamp[:6]


def write_zip(out, tops, root):
    """Write a zip of the chosen items to the stream `out` (needs no seek). Returns the skip counts."""
    counts = new_counts()
    with zipfile.ZipFile(out, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=1, allowZip64=True) as archive:
        def add_file(arc, fd, st):
            info = zipfile.ZipInfo(arc, zip_time(st))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (st.st_mode & 0xFFFF) << 16
            with os.fdopen(fd, 'rb') as source, archive.open(info, 'w', force_zip64=True) as target:
                while chunk := source.read(CHUNK):
                    target.write(chunk)

        for arc, real, is_dir in tops:
            if not is_dir:
                fd = open_read(root, real)
                add_file(arc, fd, os.fstat(fd))
                continue
            archive.writestr(zipfile.ZipInfo(arc + '/', zip_time(real.stat())), b'')
            for parts, child_dir, st, dirfd, name in walk_tree(real, root, counts):
                name_in_zip = '/'.join((arc,) + parts)
                if child_dir:
                    archive.writestr(zipfile.ZipInfo(name_in_zip + '/', zip_time(st)), b'')
                    continue
                try:
                    fd = os.open(name, READ_FLAGS, dir_fd=dirfd)
                except OSError:
                    counts['unreadable'] += 1
                    continue
                add_file(name_in_zip, fd, st)
    return counts


class _Counting:
    """A write-only stream with tell(), so zipfile can write to a socket."""

    def __init__(self, raw):
        self.raw, self.at = raw, 0

    def write(self, data):
        self.raw.write(data)
        self.at += len(data)
        return len(data)

    def tell(self):
        return self.at

    def flush(self):
        self.raw.flush()


def disposition(name):
    plain = re.sub(r'[^A-Za-z0-9._ ()-]', '_', name) or 'download'
    return 'attachment; filename="%s"; filename*=UTF-8\'\'%s' % (plain, quote(name, safe=''))


def send_zip(handler, texts, root):
    tops = zip_tops(texts, root)
    name = (tops[0][0] if len(tops) == 1 else 'files') + '.zip'
    handler.send_response(200)
    handler.send_header('Content-Type', 'application/zip')
    handler.send_header('Content-Disposition', disposition(name))
    handler.send_header('Cache-Control', 'no-store')
    handler.send_header('X-Content-Type-Options', 'nosniff')
    handler.send_header('Connection', 'close')
    handler.end_headers()
    handler.close_connection = True
    try:
        write_zip(_Counting(handler.wfile), tops, root)
    except (OSError, FilesError, ValueError):
        pass  # headers are out: the cut stream shows as a failed download


def send_raw(handler, text, download, root):
    lex, real, is_dir, _ = locate(text, root, allow_secret=False)
    if is_dir:
        raise invalid('That is a folder. Download it as a zip.')
    fd = open_read(root, real)
    with os.fdopen(fd, 'rb') as stream:
        size = os.fstat(stream.fileno()).st_size
        try:
            span = media_files.byte_range(handler.headers.get('Range'), size)
        except ValueError:
            handler.send_response(416)
            handler.send_header('Content-Range', 'bytes */%d' % size)
            handler.send_header('Content-Length', '0')
            handler.end_headers()
            return
        kind = kind_of(real.name, False)
        if download:
            content_type = 'application/octet-stream'
        elif kind in INLINE_TYPES:
            content_type = mime_of(real.name, False)
        elif kind in ('text', 'code'):
            content_type = 'text/plain; charset=utf-8'
        else:
            content_type = 'application/octet-stream'
        start, end = span or (0, size - 1)
        handler.send_response(206 if span else 200)
        handler.send_header('Content-Type', content_type)
        handler.send_header('Content-Length', str(max(0, end - start + 1)))
        handler.send_header('Accept-Ranges', 'bytes')
        if span:
            handler.send_header('Content-Range', 'bytes %d-%d/%d' % (start, end, size))
        handler.send_header('Cache-Control', 'private, no-cache')
        handler.send_header('X-Content-Type-Options', 'nosniff')
        handler.send_header('Content-Security-Policy', 'sandbox')
        handler.send_header('Content-Disposition', disposition(real.name) if download else 'inline')
        handler.end_headers()
        stream.seek(start)
        left = end - start + 1
        try:
            while left > 0 and (chunk := stream.read(min(left, 262144))):
                handler.wfile.write(chunk)
                left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass


# ---- writes ----

def send_thumb(handler, text, size, root):
    """A small WebP of a picture, for the grid and the details pane. The same path checks as send_raw, so no secret files.
    415 'no-thumb' means that nothing here can shrink this picture (SVG, or no encoder); the page then uses the file itself."""
    side = file_thumbs.SIDES.get(size)
    if not side:
        raise invalid('Size is small or large.')
    _, real, is_dir, _ = locate(text, root, allow_secret=False)
    if is_dir or kind_of(real.name, False) != 'image':
        raise FilesError(415, 'no-thumb', 'That is not a picture.')
    with os.fdopen(open_read(root, real), 'rb') as stream:
        st = os.fstat(stream.fileno())
        if st.st_size > IMAGE_LIMIT:
            raise FilesError(413, 'too-large', 'That picture is too large for a preview.')
        name = file_thumbs.name_of(real, st, side)
        tag = f'"{name}"'
        data = None
        if handler.headers.get('If-None-Match') != tag:
            data = file_thumbs.get(name, side, lambda: stream.read(IMAGE_LIMIT + 1))
            if not data:
                raise FilesError(415, 'no-thumb', 'Tether cannot make a small copy of that picture.')
    handler.send_response(200 if data else 304)
    if data:
        handler.send_header('Content-Type', 'image/webp')
        handler.send_header('Content-Length', str(len(data)))
    handler.send_header('ETag', tag)
    # The browser asks each time, so a signed-out page or a file that became secret gets no picture.
    handler.send_header('Cache-Control', 'private, no-cache')
    handler.send_header('X-Content-Type-Options', 'nosniff')
    handler.send_header('Content-Security-Policy', 'sandbox')
    handler.end_headers()
    if data:
        try:
            handler.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass


class Item:
    """An existing item a write changes: its folder descriptor and name. Close it when done."""

    def __init__(self, lex, parent, name, folder, st):
        self.lex, self.parent, self.name, self.folder, self.st = lex, parent, name, folder, st
        self.is_dir = stat.S_ISDIR(st.st_mode)
        self.real = parent / name

    def close(self):
        os.close(self.folder)


def refuse_share_write(path, ancestors=False):
    """Reserve Share and ancestors that an explorer mutation could move."""
    share = paths.SHARE.resolve()
    path = path.resolve()
    if path == share or share in path.parents or (ancestors and path in share.parents):
        raise FilesError(403, 'share', 'Use Share to change files in its managed folder.')


def refuse_closed_write(path, closed):
    """Also protect ancestors from being moved, trashed or copied with a closed folder inside."""
    if media_files.in_closed(path, closed) or any(inside(folder, path) for folder in closed):
        raise hidden_secret()


def write_folder(text, root):
    """(lexical path, real path, descriptor) of a folder a write puts things into. Secret folders are always refused."""
    lex, real, is_dir, _ = locate(text, root, allow_secret=False)
    if not is_dir:
        raise invalid('Choose a folder.')
    refuse_share_write(real)
    return lex, real, open_dir(root, real)


def write_item(text, root):
    """The item at `text` for a change. Refuses the root, symlinks and secret paths."""
    lex = lexical(text, root)
    if lex == root:
        raise invalid('Tether does not change the home folder itself.')
    closed = media_files.closed_folders()
    refuse_closed_write(lex, closed)
    try:
        parent = lex.parent.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise gone() from exc
    real = parent / lex.name
    refuse_closed_write(real, closed)
    refuse_closed_write(real.resolve(), closed)
    if not inside(parent, root):
        raise outside()
    if in_copy_stage(parent, root):
        raise gone()
    refuse_share_write(real, ancestors=True)
    folder = open_dir(root, parent)
    try:
        st = os.stat(lex.name, dir_fd=folder, follow_symlinks=False)
    except FileNotFoundError as exc:
        os.close(folder)
        raise gone() from exc
    if stat.S_ISLNK(st.st_mode):
        os.close(folder)
        raise FilesError(403, 'link', 'Tether does not change symlinks. Open the folder it points to instead.')
    is_dir = stat.S_ISDIR(st.st_mode)
    if is_secret(lex, root, is_dir) or is_secret(real, root, is_dir):
        os.close(folder)
        raise hidden_secret()
    return Item(lex, parent, lex.name, folder, st)


def refuse_secret_target(folder_lex, folder_real, name, is_dir, root):
    refuse_closed_write(folder_real / name, media_files.closed_folders())
    refuse_share_write(folder_real / name, ancestors=True)
    if secret_parts(parts_of(folder_lex, root) + (name,), is_dir) or secret_parts(parts_of(folder_real, root) + (name,), is_dir):
        raise hidden_secret()


def write_all(fd, data):
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def replace_contents(item, data):
    """Install bytes atomically through the checked folder descriptor."""
    name = '.' + item.name + '.tether-' + secrets.token_hex(8)
    fd = os.open(name, NEW_FILE_FLAGS, 0o600, dir_fd=item.folder)
    try:
        os.fchmod(fd, stat.S_IMODE(item.st.st_mode))
        write_all(fd, data)
        os.fsync(fd)
        # Catch a target swap during the write, before publishing the new file.
        current = os.stat(item.name, dir_fd=item.folder, follow_symlinks=False)
        if (current.st_dev, current.st_ino, current.st_mtime_ns, current.st_size) != (
                item.st.st_dev, item.st.st_ino, item.st.st_mtime_ns, item.st.st_size):
            raise changed()
        os.rename(name, item.name, src_dir_fd=item.folder, dst_dir_fd=item.folder)
        return os.fstat(fd)
    finally:
        os.close(fd)
        try:
            os.unlink(name, dir_fd=item.folder)
        except FileNotFoundError:
            pass


def _text_lock(path):
    with _text_locks_guard:
        lock = _text_locks.get(path)
        if lock is None:
            lock = threading.Lock()
            _text_locks[path] = lock
        return lock


def save_text(path, text, base, root=None):
    """Save UTF-8 text only when the file still matches the browser's base hash."""
    if not isinstance(text, str) or not isinstance(base, str) or not re.fullmatch(r'[0-9a-f]{64}', base):
        raise invalid('Send text and a lowercase SHA-256 base.')
    try:
        data = text.encode('utf-8')
    except UnicodeEncodeError as exc:
        raise invalid('Send UTF-8 text.') from exc
    if len(data) > media_files.TEXT_LIMIT:
        raise FilesError(413, 'too-large', 'Tether edits text up to 2 MB.')
    root = files_root(root)
    lex = lexical(path, root)
    try:
        parent = lex.parent.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise gone() from exc
    try:
        with _text_lock(parent / lex.name):
            item = write_item(path, root)
            try:
                if not stat.S_ISREG(item.st.st_mode):
                    raise invalid('That is not a file.')
                if item.real.suffix.lower() not in media_files.TEXT_SUFFIXES and item.name not in media_files.TEXT_NAMES:
                    raise invalid('Tether edits only text files.')
                fd = os.open(item.name, READ_FLAGS, dir_fd=item.folder)
                with os.fdopen(fd, 'rb') as stream:
                    current = os.fstat(stream.fileno())
                    if (current.st_dev, current.st_ino, current.st_mtime_ns, current.st_size) != (
                            item.st.st_dev, item.st.st_ino, item.st.st_mtime_ns, item.st.st_size):
                        raise changed()
                    old = stream.read()
                try:
                    old.decode('utf-8')
                except UnicodeDecodeError as exc:
                    raise FilesError(409, 'binary', 'Tether edits only UTF-8 text files.') from exc
                if hashlib.sha256(old).hexdigest() != base:
                    raise changed()
                replace_contents(item, data)
            finally:
                item.close()
    except FilesError as exc:
        if exc.code == 'changed':
            raise FilesError(409, 'changed', 'The file changed on disk. Reload it, then edit again.') from exc
        raise
    except OSError as exc:
        raise disk_error(exc) from exc
    return {'base': hashlib.sha256(data).hexdigest()}


def disk_error(exc):
    if exc.errno == errno.ENOSPC:
        return FilesError(507, 'failed', 'The disk is full.')
    if exc.errno == errno.EXDEV:
        return FilesError(500, 'failed', 'Tether cannot move items between disks.')
    if isinstance(exc, PermissionError):
        return FilesError(403, 'failed', 'You do not have permission to change that.')
    return FilesError(500, 'failed', 'Tether could not change that: %s.' % (exc.strerror or 'disk error'))


def upload(rfile, length, folder_text, filename, root=None):
    """Stream `length` bytes from rfile into a new file in the folder, in 1 MB chunks. Returns the saved name."""
    root = files_root(root)
    if length in (None, ''):
        raise FilesError(411, 'length', 'Send the file size (Content-Length).')
    try:
        length = int(length)
    except ValueError as exc:
        raise invalid('Send the file size (Content-Length).') from exc
    if length < 0:
        raise invalid('Send the file size (Content-Length).')
    if length > UPLOAD_LIMIT:
        raise FilesError(413, 'too-large', 'That file is too large (the limit is 2 GB).')
    try:
        name = unquote(filename or '', errors='strict')
    except UnicodeDecodeError as exc:
        raise invalid('Send the file name percent-encoded (UTF-8).') from exc
    check_name(name)
    lex, real, folder = write_folder(folder_text or '', root)
    try:
        refuse_secret_target(lex, real, name, False, root)
        final, fd = claim(name, False, lambda candidate: os.open(candidate, NEW_FILE_FLAGS, 0o644, dir_fd=folder),
                          destination=real)
        done = False
        try:
            left = length
            while left > 0:
                chunk = rfile.read(min(CHUNK, left))
                if not chunk:
                    raise invalid('The upload stopped before the end. Try again.')
                write_all(fd, chunk)
                left -= len(chunk)
            done = True
        except OSError as exc:
            raise disk_error(exc) from exc
        finally:
            os.close(fd)
            if not done:
                try:
                    os.unlink(final, dir_fd=folder)
                except OSError:
                    pass
    finally:
        os.close(folder)
    return {'path': shown(lex / final, root), 'name': final, 'size': length}


def make_folder(text, name, root=None):
    root = files_root(root)
    check_name(name)
    lex, real, folder = write_folder(text, root)
    try:
        refuse_secret_target(lex, real, name, True, root)
        final, _ = claim(name, True, lambda candidate: os.mkdir(candidate, 0o755, dir_fd=folder), destination=real)
    except OSError as exc:
        raise disk_error(exc) from exc
    finally:
        os.close(folder)
    return {'path': shown(lex / final, root), 'name': final}


def _load_exclusive_rename():
    flags = {'linux': ('renameat2', 1),        # RENAME_NOREPLACE
             'darwin': ('renameatx_np', 4)}   # RENAME_EXCL
    if sys.platform not in flags:
        return None, 0
    symbol, flag = flags[sys.platform]
    call = getattr(ctypes.CDLL(None, use_errno=True), symbol, None)
    if call is not None:
        call.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        call.restype = ctypes.c_int
    return call, flag


_rename_exclusive, _RENAME_EXCLUSIVE = _load_exclusive_rename()
UNSUPPORTED_RENAME_MESSAGE = (
    'This disk cannot rename items without a risk of replacing another item, so Tether changed nothing. '
    'Some network and FUSE disks, such as sshfs, work this way.'
)


def _noreplace_unsupported(dir_fd) -> bool:
    probe = '.tether-rn-' + secrets.token_hex(6)
    probe2 = probe + '-dst'
    try:
        fd = os.open(probe, NEW_FILE_FLAGS, 0o600, dir_fd=dir_fd)
    except OSError:
        return False
    try:
        os.close(fd)
        if _rename_exclusive(dir_fd, os.fsencode(probe), dir_fd, os.fsencode(probe2), _RENAME_EXCLUSIVE) == 0:
            probe = probe2
            return False
        return ctypes.get_errno() == errno.EINVAL
    except OSError:
        return False
    finally:
        # Remove the file at its current name. A failed rename may leave someone else's file at probe2.
        try:
            os.unlink(probe, dir_fd=dir_fd)
        except OSError:
            pass


def rename_noreplace(source, target, *, src_dir_fd, dst_dir_fd):
    """Atomically rename one directory entry, with the destination's existence checked by the filesystem."""
    if _rename_exclusive is None:
        error = errno.ENOSYS
    elif _rename_exclusive(src_dir_fd, os.fsencode(source), dst_dir_fd, os.fsencode(target), _RENAME_EXCLUSIVE) == 0:
        return
    else:
        error = ctypes.get_errno()
    if error in (errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP) or (
        error == errno.EINVAL and _noreplace_unsupported(dst_dir_fd)
    ):
        raise FilesError(500, 'failed', UNSUPPORTED_RENAME_MESSAGE)
    raise OSError(error, os.strerror(error))


def rename(text, name, root=None):
    root = files_root(root)
    check_name(name)
    item = write_item(text, root)
    try:
        if name != item.name:
            refuse_secret_target(item.lex.parent, item.parent, name, item.is_dir, root)
            rename_noreplace(item.name, name, src_dir_fd=item.folder, dst_dir_fd=item.folder)
    except FileExistsError as exc:
        raise FilesError(409, 'exists', 'An item with that name is already here.') from exc
    except OSError as exc:
        raise disk_error(exc) from exc
    finally:
        item.close()
    return {'from': shown(item.lex, root), 'path': shown(item.lex.parent / name, root), 'name': name}


def open_copy_destination(folder, name, st):
    if stat.S_ISDIR(st.st_mode):
        os.mkdir(name, 0o700, dir_fd=folder)
        try:
            return os.open(name, DIR_FLAGS, dir_fd=folder)
        except OSError:
            try:
                os.rmdir(name, dir_fd=folder)
            except OSError:
                pass
            raise
    if stat.S_ISREG(st.st_mode):
        return os.open(name, NEW_FILE_FLAGS, st.st_mode & 0o777, dir_fd=folder)
    raise invalid('Tether copies files and folders only.')


def copy_file(source_folder, name, st, target):
    source = os.open(name, READ_FLAGS, dir_fd=source_folder)
    try:
        if not stat.S_ISREG(os.fstat(source).st_mode):
            raise invalid('That is not a file.')
        while chunk := os.read(source, CHUNK):
            write_all(target, chunk)
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))
    finally:
        os.close(source)


def copy_tree(source_folder, name, st, target, source_parts, counts):
    """Fill an opened copy destination. Copy symlinks as links and leave out secret items."""
    if not stat.S_ISDIR(st.st_mode):
        copy_file(source_folder, name, st, target)
        return
    source = os.open(name, DIR_FLAGS, dir_fd=source_folder)
    try:
        for child in sorted(os.listdir(source)):
            if COPY_STAGE.fullmatch(child):
                continue
            child_st = os.stat(child, dir_fd=source, follow_symlinks=False)
            parts = source_parts + (child,)
            if stat.S_ISLNK(child_st.st_mode):
                os.symlink(os.readlink(child, dir_fd=source), child, dir_fd=target)
            elif secret_parts(parts, stat.S_ISDIR(child_st.st_mode)):
                counts['secret'] += 1
            elif stat.S_ISDIR(child_st.st_mode) or stat.S_ISREG(child_st.st_mode):
                child_target = open_copy_destination(target, child, child_st)
                try:
                    copy_tree(source, child, child_st, child_target, parts, counts)
                finally:
                    os.close(child_target)
        os.fchmod(target, st.st_mode & 0o777)
    finally:
        os.close(source)


def discard_copy(target, stage, identity):
    try:
        entry = os.stat(stage, dir_fd=target, follow_symlinks=False)
    except FileNotFoundError:
        return
    if (entry.st_dev, entry.st_ino) != identity or entry.st_uid != os.geteuid():
        return
    if stat.S_ISREG(entry.st_mode):
        os.unlink(stage, dir_fd=target)
        return
    if not stat.S_ISDIR(entry.st_mode):
        return
    # Restore access to read-only directories copied before the failure. Stay inside the stage and do not follow links.
    if (entry.st_mode & 0o700) != 0o700:
        os.chmod(stage, 0o700, dir_fd=target, follow_symlinks=False)
    for _, dirs, _, folder in os.fwalk(stage, dir_fd=target, follow_symlinks=False):
        for name in dirs:
            st = os.stat(name, dir_fd=folder, follow_symlinks=False)
            if stat.S_ISDIR(st.st_mode) and (st.st_mode & 0o700) != 0o700:
                os.chmod(name, 0o700, dir_fd=folder, follow_symlinks=False)
    shutil.rmtree(stage, dir_fd=target)


def reclaim_unrecorded_stage(target, stage):
    """Remove an empty stage and report whether its lease can be removed."""
    try:
        entry = os.stat(stage, dir_fd=target, follow_symlinks=False)
    except FileNotFoundError:
        return True
    if entry.st_uid != os.geteuid():
        return False
    if stat.S_ISDIR(entry.st_mode):
        os.rmdir(stage, dir_fd=target)
    elif stat.S_ISREG(entry.st_mode) and entry.st_size == 0:
        os.unlink(stage, dir_fd=target)
    else:
        return False
    return True


def recover_copy_stages(root, real, leases):
    """Reclaim abandoned staging entries when their destination folder is opened."""
    try:
        refuse_share_write(real)
        target = open_dir(root, real)
    except FilesError:
        return
    try:
        for lease in leases:
            try:
                fd = os.open(lease, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=target)
                try:
                    st = os.fstat(fd)
                    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
                        continue
                    # Every writer holds this lease before writing the record or filling the stage.
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if not os.path.samestat(st, os.stat(lease, dir_fd=target, follow_symlinks=False)):
                        continue
                    record = os.read(fd, 128)
                    stage = lease.removesuffix(COPY_LEASE_SUFFIX)
                    if record == b'':
                        if not reclaim_unrecorded_stage(target, stage):
                            continue
                    else:
                        marker = COPY_LEASE.fullmatch(record)
                        if not marker:
                            continue
                        identity = (int(marker[1]), int(marker[2]))
                        discard_copy(target, stage, identity)
                    os.unlink(lease, dir_fd=target)
                finally:
                    os.close(fd)
            except (OSError, NotImplementedError, ValueError):
                continue  # a live lease or a filesystem that refuses cleanup leaves the stage private
    finally:
        os.close(target)


def copy_lease_matches(target, lease, fd):
    try:
        return os.path.samestat(os.fstat(fd), os.stat(lease, dir_fd=target, follow_symlinks=False))
    except FileNotFoundError:
        return False


def copy_item(item, target, destination, root):
    """Stage beside the final name so a read-only directory can keep its mode at publication."""
    stage = COPY_STAGE_PREFIX + secrets.token_hex(16)
    lease = stage + COPY_LEASE_SUFFIX
    lease_fd = os.open(lease, NEW_FILE_FLAGS, 0o600, dir_fd=target)
    counts = {'secret': 0}
    identity = None
    try:
        try:
            # Never wait: a reader of this folder (a sandboxed agent) can lock the new lease before us (B605).
            fcntl.flock(lease_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            owns_lease = False
        else:
            # A listing can recover the empty lease before the writer locks it.
            owns_lease = copy_lease_matches(target, lease, lease_fd)
        if not owns_lease:
            raise FilesError(409, 'busy', 'Another program held the copy. Try again.')
        staging = open_copy_destination(target, stage, item.st)
        try:
            staged = os.fstat(staging)
            identity = (staged.st_dev, staged.st_ino)
            # Record ownership before copying bytes so a restart can find the exact entry to discard.
            with os.fdopen(lease_fd, 'wb', closefd=False) as record:
                record.write(('tether-copy-v1 %d %d\n' % identity).encode('ascii'))
            mode = staged.st_mode & 0o777
            if not item.is_dir and mode & 0o077:
                os.fchmod(staging, mode & 0o700)
            copy_tree(item.folder, item.name, item.st, staging, parts_of(item.real, root), counts)
            if not item.is_dir:
                if mode & 0o077:
                    os.fchmod(staging, mode)
                os.fsync(staging)
        finally:
            os.close(staging)
        final, _ = claim(item.name, item.is_dir, lambda name: rename_noreplace(
            stage, name, src_dir_fd=target, dst_dir_fd=target), destination=destination)
        return final, counts
    finally:
        try:
            if identity is not None:
                discard_copy(target, stage, identity)
            if copy_lease_matches(target, lease, lease_fd):
                os.unlink(lease, dir_fd=target)
        except (OSError, NotImplementedError, ValueError):
            pass  # keep the recovery record if the filesystem refuses cleanup
        finally:
            os.close(lease_fd)


def duplicate(text, root=None):
    root = files_root(root)
    item = write_item(text, root)
    try:
        final, counts = copy_item(item, item.folder, item.parent, root)
    except OSError as exc:
        raise disk_error(exc) from exc
    finally:
        item.close()
    return {'from': shown(item.lex, root), 'path': shown(item.lex.parent / final, root), 'name': final, 'skipped': counts}


def gather(texts, root):
    """Check every item before anything changes (exists, inside the root, not a symlink, not secret). Returns the paths."""
    texts = path_list(texts)
    for text in texts:
        write_item(text, root).close()
    return texts


def transfer(texts, to, move, root=None):
    """Copy or move items into folder `to`, with the "name (2)" rule. Everything is checked before anything changes."""
    root = files_root(root)
    texts = gather(texts, root)
    to_lex, to_real, target = write_folder(to, root)
    done, failed, counts = [], [], {'secret': 0}
    try:
        for text in texts:
            item = write_item(text, root)
            item.close()
            if item.is_dir and (to_real == item.real or item.real in to_real.parents):
                raise invalid('A folder cannot go inside itself.')
        for text in texts:
            try:
                item = write_item(text, root)
            except FilesError as exc:
                failed.append({'path': text, 'error': str(exc)})
                continue
            try:
                if move and item.parent == to_real:
                    final = item.name
                elif move:
                    final, _ = claim(item.name, item.is_dir, lambda name: rename_noreplace(
                        item.name, name, src_dir_fd=item.folder, dst_dir_fd=target), destination=to_real)
                else:
                    final, skipped = copy_item(item, target, to_real, root)
                    counts['secret'] += skipped['secret']
                done.append({'from': shown(item.lex, root), 'path': shown(to_lex / final, root)})
            except (OSError, FilesError) as exc:
                failed.append({'path': shown(item.lex, root), 'error': str(disk_error(exc) if isinstance(exc, OSError) else exc)})
            finally:
                item.close()
    finally:
        os.close(target)
    result = {'done': done, 'failed': failed}
    if not move:
        result['skipped'] = counts
    return result


def trash_folders(root):
    """Descriptors for ~/.local/share/Trash/files and info, made if missing, opened without following symlinks."""
    fd = os.open(root, DIR_FLAGS)
    try:
        for part in ('.local', 'share', 'Trash'):
            try:
                os.mkdir(part, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            following = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = following
        opened = []
        for part in ('files', 'info'):
            try:
                os.mkdir(part, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            opened.append(os.open(part, DIR_FLAGS, dir_fd=fd))
        return opened
    finally:
        os.close(fd)


def trash_one(item, files_fd, info_fd, now=None):
    """Move one item into the trash with its .trashinfo file. Returns the name in the trash."""
    stamp = datetime.datetime.fromtimestamp(now if now is not None else clock()).strftime('%Y-%m-%dT%H:%M:%S')
    info = ('[Trash Info]\nPath=%s\nDeletionDate=%s\n' % (quote(str(item.real), safe='/'), stamp)).encode()

    def reserve(candidate):
        if exists_at(files_fd, candidate):
            raise FileExistsError(candidate)
        return os.open(candidate + '.trashinfo', NEW_FILE_FLAGS, 0o600, dir_fd=info_fd)

    final, fd = claim(item.name, item.is_dir, reserve)
    try:
        write_all(fd, info)
    finally:
        os.close(fd)
    try:
        os.rename(item.name, final, src_dir_fd=item.folder, dst_dir_fd=files_fd)
    except OSError:
        os.unlink(final + '.trashinfo', dir_fd=info_fd)
        raise
    return final


def delete(texts, root=None):
    root = files_root(root)
    texts = gather(texts, root)
    done, failed = [], []
    try:
        files_fd, info_fd = trash_folders(root)
    except OSError as exc:
        raise FilesError(500, 'failed', 'Tether could not open the trash folder.') from exc
    try:
        for text in texts:
            try:
                item = write_item(text, root)
            except FilesError as exc:
                failed.append({'path': text, 'error': str(exc)})
                continue
            try:
                done.append({'from': shown(item.lex, root), 'trash_name': trash_one(item, files_fd, info_fd)})
            except (OSError, FilesError) as exc:
                failed.append({'path': shown(item.lex, root), 'error': str(disk_error(exc) if isinstance(exc, OSError) else exc)})
            finally:
                item.close()
    finally:
        os.close(files_fd)
        os.close(info_fd)
    return {'done': done, 'failed': failed}


def restore_one(trash_name, text, files_fd, info_fd, root):
    """Move one trashed item back to where it was. Its .trashinfo file must name the same place."""
    check_name(trash_name)
    lex = lexical(text, root)
    if lex == root:
        raise invalid('Tether does not change the home folder itself.')
    folder_lex, folder_real, folder = write_folder(shown(lex.parent, root), root)
    try:
        try:
            st = os.stat(trash_name, dir_fd=files_fd, follow_symlinks=False)
            with os.fdopen(os.open(trash_name + '.trashinfo', READ_FLAGS, dir_fd=info_fd), 'rb') as info:
                lines = info.read(16384).decode('ascii', 'replace').splitlines()
        except FileNotFoundError as exc:
            raise FilesError(404, 'missing', 'That item is not in the trash any more.') from exc
        if stat.S_ISLNK(st.st_mode) or 'Path=' + quote(str(folder_real / lex.name), safe='/') not in lines:
            raise invalid('The trash does not hold that item.')
        refuse_secret_target(folder_lex, folder_real, lex.name, stat.S_ISDIR(st.st_mode), root)
        try:
            rename_noreplace(trash_name, lex.name, src_dir_fd=files_fd, dst_dir_fd=folder)
        except FileExistsError as exc:
            raise FilesError(409, 'exists', 'An item with that name is already here.') from exc
        try:
            os.unlink(trash_name + '.trashinfo', dir_fd=info_fd)
        except OSError:
            pass  # the item is back; a leftover info file only shows as an empty trash entry
    finally:
        os.close(folder)
    return shown(lex, root)


def restore(items, root=None):
    """Undo a delete: items are the {from, trash_name} rows that delete returned."""
    root = files_root(root)
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_PATHS or not all(
            isinstance(item, dict) and isinstance(item.get('from'), str) for item in items):
        raise invalid('Send the items to restore.')
    done, failed = [], []
    try:
        files_fd, info_fd = trash_folders(root)
    except OSError as exc:
        raise FilesError(500, 'failed', 'Tether could not open the trash folder.') from exc
    try:
        for item in items:
            try:
                done.append({'from': item['from'], 'path': restore_one(item.get('trash_name'), item['from'], files_fd, info_fd, root)})
            except (OSError, FilesError) as exc:
                failed.append({'path': item['from'], 'error': str(disk_error(exc) if isinstance(exc, OSError) else exc)})
    finally:
        os.close(files_fd)
        os.close(info_fd)
    return {'done': done, 'failed': failed}


# ---- HTTP ----

def answer_error(handler, exc):
    handler.respond(exc.status, {'error': str(exc), 'code': exc.code})


def serve_get(handler, path, session_rows=None):
    """GET /mobile/api/files/<action>. The caller has checked sign-in."""
    query = parse_qs(urlsplit(handler.path).query, keep_blank_values=True)

    def one(key, default=''):
        return query.get(key, [default])[0]

    action = path[len(PREFIX):]
    try:
        root = files_root()
        if action == 'list':
            handler.respond(200, list_folder(one('path', '~'), one('hidden') == '1', one('sort', 'name'), one('order', 'asc'), root))
        elif action == 'stat':
            handler.respond(200, stat_path(one('path'), root))
        elif action == 'preview':
            handler.respond(200, preview(one('path'), root))
        elif action == 'raw':
            send_raw(handler, one('path'), one('download') == '1', root)
        elif action == 'thumb':
            send_thumb(handler, one('path'), one('size', 'small'), root)
        elif action == 'size':
            handler.respond(200, size_of(query.get('path', []), root))
        elif action == 'zip':
            send_zip(handler, query.get('path', []), root)
        elif action == 'search':
            handler.respond(200, search(one('path', '~'), one('q'), one('hidden') == '1', root))
        elif action == 'places':
            handler.respond(200, places(session_rows() if session_rows else (), root))
        else:
            handler.respond(404, {'error': 'Not found', 'code': 'missing'})
    except FilesError as exc:
        answer_error(handler, exc)
    except OSError:
        handler.respond(500, {'error': 'Tether could not read that.', 'code': 'failed'})


def serve_post(handler, path):
    """POST /mobile/api/files/<action>. The caller has checked sign-in, Origin and the X-Codex-Mobile header."""
    action = path[len(PREFIX):]
    try:
        root = files_root()
        if action == 'upload':
            try:
                handler.respond(200, upload(handler.rfile, handler.headers.get('Content-Length'), handler.headers.get('X-Folder'),
                                            handler.headers.get('X-Filename'), root))
            except FilesError:
                handler.close_connection = True  # the body may be unread
                raise
            return
        if action not in ('mkdir', 'rename', 'duplicate', 'copy', 'move', 'delete', 'restore', 'secrets'):
            handler.respond(404, {'error': 'Not found', 'code': 'missing'})
            return
        try:
            size = int(handler.headers.get('Content-Length', '0'))
        except ValueError:
            size = 0
        if not 0 < size <= JSON_LIMIT:
            handler.close_connection = True
            raise FilesError(413, 'too-large', 'That request is too large.')
        try:
            body = json.loads(handler.rfile.read(size))
        except (ValueError, UnicodeError) as exc:
            raise invalid('Send a JSON body.') from exc
        if not isinstance(body, dict):
            raise invalid('Send a JSON object.')
        if action == 'mkdir':
            result = make_folder(body.get('path'), body.get('name'), root)
        elif action == 'rename':
            result = rename(body.get('path'), body.get('name'), root)
        elif action == 'duplicate':
            result = duplicate(body.get('path'), root)
        elif action in ('copy', 'move'):
            result = transfer(body.get('paths'), body.get('to'), action == 'move', root)
        elif action == 'delete':
            result = delete(body.get('paths'), root)
        elif action == 'restore':
            result = restore(body.get('items'), root)
        else:
            result = set_secrets(body.get('on'))
        handler.respond(200, result)
    except FilesError as exc:
        answer_error(handler, exc)
    except OSError as exc:
        answer_error(handler, disk_error(exc))

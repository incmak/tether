"""Per-session auto-trust for Tether-created linked worktrees in Antigravity (B1428).

agy 1.5.30 trusts exact folders only (trustedWorkspaces in <agy home>/.gemini/antigravity-cli/settings.json),
and honors per-session --settings '{"trustedWorkspaces":["<dir>"]}' without ever modifying settings.json.

When Tether launches an Antigravity tab in a worktree it just created:
1. Verify the held open O_DIRECTORY fd and identity from worktrees.create, rejecting symlinks on <main>-wt,
   <wt>, and Git metadata, and checking bidirectional linkage + Git 2.43.0 is_git_directory / refname rules.
2. Read-only (O_NOFOLLOW on every home/config component and settings.json, regular single-link user-owned file,
   strict iterative RFC 8259 JSON refusing duplicate keys, non-finite numbers and excessive depth) check that
   the launch home's trustedWorkspaces list contains an entry whose canonical path EQUALS realpath(main).
3. Re-verify the worktree identity and Git linkage right after reading settings.json (immediately before
   building the launch command).
4. Return {'trustedWorkspaces': [realpath(wt)]} to merge into that launch's single --settings flag, or {} on
   any doubt so agy shows its normal trust prompt. Never writes settings.json.
"""
import json
import math
import os
from pathlib import Path
import re
import stat
import sys

import paths

SETTINGS_NAME = 'settings.json'
MAX_GIT_META_BYTES = 64 * 1024
MAX_JSON_DEPTH = 256
_JSON_WS = ' \t\n\r'
_JSON_NUM = re.compile(r'-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?')
_HEX = set('0123456789abcdefABCDEF')
_GIT_OID = re.compile(r'^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$')
_BAD_REF_CHARS = set(' ~^:?*[\\')


class _Unsafe(Exception):
    """Any path, identity, Git metadata, file or JSON check that requires refusing trust."""


def agy_home(credential=None):
    """The HOME directory of this Antigravity launch, unresolved so symlink checks run on the real path."""
    import antigravity_provider
    if credential == antigravity_provider.VERTEX:
        return antigravity_provider.VERTEX_HOME
    return paths.HOME


def _canon(path):
    if path is None:
        return None
    try:
        return os.path.realpath(path, strict=True)
    except (OSError, ValueError, TypeError):
        return None


def _open_dir_walk(path, *, tail=()):
    """Walk `path` (and optional `tail` subdirectories) component-by-component with O_NOFOLLOW.

    Returns an open O_DIRECTORY fd, or None when a component does not exist.
    Raises _Unsafe on symlinks, non-directories, '..' segments or unsafe paths.
    """
    try:
        raw = os.fspath(path)
    except TypeError as exc:
        raise _Unsafe('Invalid directory path') from exc
    if not isinstance(raw, str) or not raw or '\0' in raw or not os.path.isabs(raw):
        raise _Unsafe('Directory path must be absolute')
    if '..' in Path(raw).parts:
        raise _Unsafe('Directory path must not contain ".."')
    target = Path(os.path.normpath(raw))
    nofollow = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(target.anchor, nofollow)
    except OSError as exc:
        raise _Unsafe(f'Cannot open root {target.anchor}: {exc}') from exc
    try:
        for index, part in enumerate(target.parts[1:]):
            # macOS maps top-level /tmp -> /private/tmp and /var -> /private/var.
            flags = (os.O_RDONLY | os.O_DIRECTORY | getattr(os, 'O_CLOEXEC', 0)
                     if sys.platform == 'darwin' and index == 0 and part in ('tmp', 'var')
                     else nofollow)
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                os.close(fd)
                return None
            except OSError as exc:
                raise _Unsafe(f'Unsafe directory component {part!r}: {exc}') from exc
            os.close(fd)
            fd = child
        for part in tail:
            try:
                child = os.open(part, nofollow, dir_fd=fd)
            except FileNotFoundError:
                os.close(fd)
                return None
            except OSError as exc:
                raise _Unsafe(f'Unsafe directory component {part!r}: {exc}') from exc
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _walk_git_dir(raw_path, *, start_fd):
    """Walk a git metadata directory path WITHOUT lexical normalization, using O_NOFOLLOW at every step.

    Because '..' is traversed by the kernel on the live directory fd rather than stripped lexically,
    'missing/..' and 'symlink/..' both fail.
    """
    if not isinstance(raw_path, str) or not raw_path or '\0' in raw_path:
        raise _Unsafe('Empty or invalid git path')
    nofollow = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0)
    is_abs = raw_path.startswith('/')
    if is_abs:
        rest = raw_path[1:]
        if not rest:
            raise _Unsafe('Git path cannot be root')
        parts = rest.split('/')
        try:
            fd = os.open('/', nofollow)
        except OSError as exc:
            raise _Unsafe(f'Cannot open /: {exc}') from exc
    else:
        parts = raw_path.split('/')
        try:
            fd = os.dup(start_fd)
        except OSError as exc:
            raise _Unsafe(f'Cannot dup start fd: {exc}') from exc
    try:
        for index, part in enumerate(parts):
            if not part or part == '.':
                raise _Unsafe(f'Invalid git path segment in {raw_path!r}')
            flags = (os.O_RDONLY | os.O_DIRECTORY | getattr(os, 'O_CLOEXEC', 0)
                     if is_abs and sys.platform == 'darwin' and index == 0 and part in ('tmp', 'var')
                     else nofollow)
            try:
                child = os.open(part, flags, dir_fd=fd)
            except OSError as exc:
                raise _Unsafe(f'Cannot traverse git path segment {part!r}: {exc}') from exc
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _read_git_meta_line(name, *, dir_fd):
    """Read one regular, non-symlink git metadata file (<= 64 KiB) and return (single_line, (dev, ino)).

    Matches Git 2.43.0 setup.c read_gitfile_gently line handling: strips only trailing CR/LF, preserves
    all other characters verbatim, and rejects multi-line or NUL-containing files.
    """
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(name, flags, dir_fd=dir_fd)
    except OSError as exc:
        raise _Unsafe(f'Cannot open git metadata {name!r}: {exc}') from exc
    try:
        with os.fdopen(fd, 'rb') as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_GIT_META_BYTES:
                raise _Unsafe(f'Git metadata {name!r} is not a small regular file')
            data = handle.read(MAX_GIT_META_BYTES + 1)
    except _Unsafe:
        raise
    except OSError as exc:
        raise _Unsafe(f'Cannot read git metadata {name!r}: {exc}') from exc
    if len(data) > MAX_GIT_META_BYTES or b'\0' in data:
        raise _Unsafe(f'Git metadata {name!r} is oversized or contains NUL')
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise _Unsafe(f'Git metadata {name!r} is not UTF-8') from exc
    line = text.rstrip('\r\n')
    if not line or '\n' in line or '\r' in line:
        raise _Unsafe(f'Git metadata {name!r} is empty or multi-line')
    return line, (info.st_dev, info.st_ino)


def _valid_git_refname(ref):
    """Validate a symbolic HEAD target like Git 2.43.0 path.c:662-677 and refs.c check_refname_format.

    Must start with 'refs/' and have valid non-empty slash-separated components.
    """
    if not isinstance(ref, str) or not ref.startswith('refs/') or ref.endswith('/') or ref.endswith('.'):
        return False
    if '..' in ref or '@{' in ref or '//' in ref:
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7f or ch in _BAD_REF_CHARS for ch in ref):
        return False
    parts = ref.split('/')
    if len(parts) < 2:
        return False
    for part in parts[1:]:
        if not part or part == '@' or part.startswith('.') or part.endswith('.lock'):
            return False
    return True


def _validate_head_file(dir_fd, *, expected_ref=None):
    """Verify HEAD in `dir_fd` is a regular, non-symlink file matching Git 2.43.0 validate_headref."""
    line, _ = _read_git_meta_line('HEAD', dir_fd=dir_fd)
    if expected_ref is not None:
        if not _valid_git_refname(expected_ref) or line != 'ref: ' + expected_ref:
            raise _Unsafe(f'HEAD does not match expected branch ref: {line!r}')
        return
    if line.startswith('ref: '):
        if not _valid_git_refname(line[len('ref: '):]):
            raise _Unsafe(f'Invalid symbolic HEAD ref: {line!r}')
        return
    if not _GIT_OID.fullmatch(line):
        raise _Unsafe(f'Invalid HEAD content: {line!r}')


def _verify_linked_worktree(worktree_path, wt_fd, wt_identity, *, expected_main=None, expected_branch=None):
    """Verify a newly created linked worktree on its held open O_DIRECTORY fd and identity.

    Returns (realpath(wt), realpath(main)) or None on any doubt. Never normalizes git metadata paths
    before traversing them with O_NOFOLLOW, requires exact Git 2.43.0 'gitdir: ' syntax, checks
    worktree HEAD (matching `expected_branch` when provided), common objects/ and refs/, and main HEAD.
    """
    if not isinstance(wt_fd, int) or wt_fd < 0:
        return None
    if (not isinstance(wt_identity, tuple) or len(wt_identity) != 2
            or not all(isinstance(v, int) for v in wt_identity)):
        return None
    try:
        raw = os.fspath(worktree_path)
    except TypeError:
        return None
    if not isinstance(raw, str) or not raw or '\0' in raw or not os.path.isabs(raw):
        return None
    if raw.endswith('/') or '//' in raw or '..' in Path(raw).parts or '.' in Path(raw).parts:
        return None
    wt_p = Path(raw)
    if not wt_p.name or wt_p.parent == wt_p:
        return None

    nofollow = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0)
    fds = []

    def track(fd):
        fds.append(fd)
        return fd

    try:
        held_stat = os.fstat(wt_fd)
        if not stat.S_ISDIR(held_stat.st_mode) or held_stat.st_nlink <= 0:
            return None
        if (held_stat.st_dev, held_stat.st_ino) != wt_identity:
            return None

        # Confirm the path still resolves (without symlinks on any component) to the held directory fd.
        base_fd = _open_dir_walk(wt_p.parent)
        if base_fd is None:
            return None
        track(base_fd)
        reopened_wt_fd = track(os.open(wt_p.name, nofollow, dir_fd=base_fd))
        reopened_stat = os.fstat(reopened_wt_fd)
        if (reopened_stat.st_dev, reopened_stat.st_ino) != wt_identity:
            return None
        base_stat = os.fstat(base_fd)

        # Read <wt>/.git directly from the held wt_fd: exact Git setup.c 'gitdir: ' prefix required.
        dot_git_line, dot_git_id = _read_git_meta_line('.git', dir_fd=wt_fd)
        if not dot_git_line.startswith('gitdir: '):
            return None
        target = dot_git_line[len('gitdir: '):]
        if not target:
            return None

        # Traverse git_dir without lexical normalization.
        git_dir_fd = track(_walk_git_dir(target, start_fd=wt_fd))
        worktrees_fd = track(os.open('..', nofollow, dir_fd=git_dir_fd))
        common_fd = track(os.open('..', nofollow, dir_fd=worktrees_fd))
        main_fd = track(os.open('..', nofollow, dir_fd=common_fd))

        # Check directory names via canonical path AND prove they match the traversed fds.
        git_dir_joined = target if target.startswith('/') else os.path.join(raw, target)
        git_dir_real = _canon(git_dir_joined)
        if git_dir_real is None:
            return None
        git_dir_p = Path(git_dir_real)
        if git_dir_p.parent.name != 'worktrees' or git_dir_p.parent.parent.name != '.git':
            return None
        git_dir_stat = os.fstat(git_dir_fd)
        common_stat = os.fstat(common_fd)
        main_stat = os.fstat(main_fd)
        if (os.lstat(git_dir_real).st_dev, os.lstat(git_dir_real).st_ino) != (git_dir_stat.st_dev, git_dir_stat.st_ino):
            return None
        common_path = git_dir_p.parent.parent
        main_path = common_path.parent
        if (os.lstat(common_path).st_dev, os.lstat(common_path).st_ino) != (common_stat.st_dev, common_stat.st_ino):
            return None
        if (os.lstat(main_path).st_dev, os.lstat(main_path).st_ino) != (main_stat.st_dev, main_stat.st_ino):
            return None

        # Read gitdir back-pointer and commondir from git_dir_fd and traverse both without normpath.
        # Git 2.43.0 worktree.c:297-306 rejects relative worktree gitdir back-pointers.
        back_line, _ = _read_git_meta_line('gitdir', dir_fd=git_dir_fd)
        commondir_line, _ = _read_git_meta_line('commondir', dir_fd=git_dir_fd)
        if not back_line.startswith('/') or back_line.endswith('/') or '/' not in back_line:
            return None
        back_parent, back_name = back_line.rsplit('/', 1)
        if back_name != '.git' or not back_parent:
            return None
        back_parent_fd = track(_walk_git_dir(back_parent, start_fd=git_dir_fd))
        back_parent_stat = os.fstat(back_parent_fd)
        if (back_parent_stat.st_dev, back_parent_stat.st_ino) != wt_identity:
            return None
        back_dot_git_fd = track(os.open(
            '.git', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, 'O_CLOEXEC', 0),
            dir_fd=back_parent_fd,
        ))
        back_dot_git_stat = os.fstat(back_dot_git_fd)
        if not stat.S_ISREG(back_dot_git_stat.st_mode) or (back_dot_git_stat.st_dev, back_dot_git_stat.st_ino) != dot_git_id:
            return None

        linked_common_fd = track(_walk_git_dir(commondir_line, start_fd=git_dir_fd))
        linked_common_stat = os.fstat(linked_common_fd)
        if (linked_common_stat.st_dev, linked_common_stat.st_ino) != (common_stat.st_dev, common_stat.st_ino):
            return None

        # Verify linked worktree HEAD and common repo objects/, refs/ and HEAD (Git 2.43.0 is_git_directory).
        expected_ref = f'refs/heads/{expected_branch}' if expected_branch is not None else None
        _validate_head_file(git_dir_fd, expected_ref=expected_ref)
        main_git_fd = track(os.open('.git', nofollow, dir_fd=main_fd))
        main_git_stat = os.fstat(main_git_fd)
        if (main_git_stat.st_dev, main_git_stat.st_ino) != (common_stat.st_dev, common_stat.st_ino):
            return None
        _validate_head_file(main_git_fd)
        track(os.open('objects', nofollow, dir_fd=common_fd))
        track(os.open('refs', nofollow, dir_fd=common_fd))

        # Confirm main matches expected_main (when provided) and <wt> lives directly under <main>-wt.
        main_real = str(main_path)
        if expected_main is not None and _canon(expected_main) != main_real:
            return None
        expected_base = Path(main_real).parent / (Path(main_real).name + '-wt')
        expected_base_fd = _open_dir_walk(expected_base)
        if expected_base_fd is None:
            return None
        track(expected_base_fd)
        expected_base_stat = os.fstat(expected_base_fd)
        if (expected_base_stat.st_dev, expected_base_stat.st_ino) != (base_stat.st_dev, base_stat.st_ino):
            return None
        wt_real = str(expected_base / wt_p.name)
        wt_real_stat = os.lstat(wt_real)
        if (wt_real_stat.st_dev, wt_real_stat.st_ino) != wt_identity:
            return None
        return wt_real, main_real
    except (_Unsafe, OSError, ValueError):
        return None
    finally:
        for fd in reversed(fds):
            try:
                os.close(fd)
            except OSError:
                pass


# --- Read-only settings.json reader with strict iterative RFC 8259 JSON parser ---

def _file_key(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns, info.st_nlink)


def _read_settings_bytes(home):
    """Read <home>/.gemini/antigravity-cli/settings.json safely without following symlinks.

    Refuses symlinks at every path component, non-regular files, hard-linked files, foreign owners,
    and concurrent modifications during read. Returns raw bytes or raises _Unsafe.
    """
    directory = _open_dir_walk(home, tail=('.gemini', 'antigravity-cli'))
    if directory is None:
        return None
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, 'O_CLOEXEC', 0)
        try:
            fd = os.open(SETTINGS_NAME, flags, dir_fd=directory)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise _Unsafe(f'Cannot safely open {SETTINGS_NAME}: {exc}') from exc
        with os.fdopen(fd, 'rb') as handle:
            before = os.fstat(handle.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise _Unsafe(f'{SETTINGS_NAME} is not a regular file')
            if before.st_nlink != 1:
                raise _Unsafe(f'{SETTINGS_NAME} has {before.st_nlink} hard links')
            if before.st_uid != os.geteuid():
                raise _Unsafe(f'{SETTINGS_NAME} is not owned by the current user')
            raw = handle.read()
            after = os.fstat(handle.fileno())
            if _file_key(before) != _file_key(after):
                raise _Unsafe(f'{SETTINGS_NAME} changed while reading')
            return raw
    finally:
        try:
            os.close(directory)
        except OSError:
            pass


def _skip_ws(text, pos, n):
    while pos < n and text[pos] in _JSON_WS:
        pos += 1
    return pos


def _scan_string(text, pos, n):
    if pos >= n or text[pos] != '"':
        raise _Unsafe('Expected JSON string')
    i = pos + 1
    while i < n:
        ch = text[i]
        if ch == '"':
            end = i + 1
            try:
                decoded = json.loads(text[pos:end])
            except (ValueError, RecursionError) as exc:
                raise _Unsafe(f'Invalid JSON string: {exc}') from exc
            if not isinstance(decoded, str):
                raise _Unsafe('Expected JSON string')
            return end, decoded
        if ch == '\\':
            i += 1
            if i >= n:
                raise _Unsafe('Unterminated JSON escape')
            esc = text[i]
            if esc in '"\\/bfnrt':
                i += 1
            elif esc == 'u':
                if i + 4 >= n or any(c not in _HEX for c in text[i + 1:i + 5]):
                    raise _Unsafe('Invalid \\u escape in JSON string')
                i += 5
            else:
                raise _Unsafe('Invalid escape in JSON string')
        elif ord(ch) < 0x20:
            raise _Unsafe('Unescaped control character in JSON string')
        else:
            i += 1
    raise _Unsafe('Unterminated JSON string')


def _scan_number(text, pos, n):
    match = _JSON_NUM.match(text, pos)
    if match is None:
        raise _Unsafe('Invalid JSON number')
    end = match.end()
    if end < n and text[end] not in ' \t\n\r,]}':
        raise _Unsafe('Invalid character after JSON number')
    raw = text[pos:end]
    if '.' in raw or 'e' in raw or 'E' in raw:
        try:
            value = float(raw)
        except OverflowError as exc:
            raise _Unsafe('Overflowing JSON number') from exc
        if not math.isfinite(value):
            raise _Unsafe(f'Non-finite JSON number: {raw!r}')
    return end


def _scan_trusted_workspaces(text):
    """Validate strict RFC 8259 JSON iteratively (no recursion, max depth MAX_JSON_DEPTH) and return
    the top-level `trustedWorkspaces` list (string entries kept, non-strings as None), or None if absent
    or not a JSON array. Refuses duplicate keys at every nesting depth and non-finite numbers."""
    n = len(text)
    pos = _skip_ws(text, 0, n)
    if pos >= n or text[pos] != '{':
        raise _Unsafe('settings.json top level must be a JSON object')

    # Frame layouts:
    #   obj: ['obj', seen_keys, depth, state, cur_key]
    #   arr: ['arr', depth, state, items, track_items]
    stack = [['obj', set(), 1, 'start', None]]
    pos += 1
    trusted_items = None

    def finish_value(kind, payload):
        nonlocal trusted_items
        if not stack:
            return
        parent = stack[-1]
        if parent[0] == 'obj':
            if parent[3] != 'value':
                raise _Unsafe('Unexpected JSON value in object')
            if parent[2] == 1 and parent[4] == 'trustedWorkspaces':
                trusted_items = payload if kind == 'arr' else None
            parent[3] = 'comma'
            parent[4] = None
        else:
            if parent[2] not in ('start', 'value'):
                raise _Unsafe('Unexpected JSON value in array')
            if parent[4]:
                parent[3].append(payload if kind == 'str' else None)
            parent[2] = 'comma'

    while stack:
        pos = _skip_ws(text, pos, n)
        if pos >= n:
            raise _Unsafe('Unexpected end of JSON')
        frame = stack[-1]
        ch = text[pos]

        if frame[0] == 'obj':
            state = frame[3]
            if state == 'start' and ch == '}':
                stack.pop()
                finish_value('obj', None)
                pos += 1
                continue
            if state == 'comma':
                if ch == '}':
                    stack.pop()
                    finish_value('obj', None)
                    pos += 1
                    continue
                if ch == ',':
                    frame[3] = 'key'
                    pos += 1
                    continue
                raise _Unsafe('Expected "," or "}" in JSON object')
            if state in ('start', 'key'):
                if ch != '"':
                    raise _Unsafe('Expected string key in JSON object')
                end, key = _scan_string(text, pos, n)
                if key in frame[1]:
                    raise _Unsafe(f'Duplicate JSON key: {key!r}')
                frame[1].add(key)
                frame[4] = key
                frame[3] = 'colon'
                pos = end
                continue
            if state == 'colon':
                if ch != ':':
                    raise _Unsafe('Expected ":" in JSON object')
                frame[3] = 'value'
                pos += 1
                continue
        else:
            state = frame[2]
            if state == 'start' and ch == ']':
                stack.pop()
                finish_value('arr', frame[3] if frame[4] else None)
                pos += 1
                continue
            if state == 'comma':
                if ch == ']':
                    stack.pop()
                    finish_value('arr', frame[3] if frame[4] else None)
                    pos += 1
                    continue
                if ch == ',':
                    frame[2] = 'value'
                    pos += 1
                    continue
                raise _Unsafe('Expected "," or "]" in JSON array')

        if ch == '{':
            if len(stack) >= MAX_JSON_DEPTH:
                raise _Unsafe('JSON nesting too deep')
            stack.append(['obj', set(), len(stack) + 1, 'start', None])
            pos += 1
        elif ch == '[':
            if len(stack) >= MAX_JSON_DEPTH:
                raise _Unsafe('JSON nesting too deep')
            track = (frame[0] == 'obj' and frame[2] == 1 and frame[4] == 'trustedWorkspaces')
            stack.append(['arr', len(stack) + 1, 'start', [] if track else None, track])
            pos += 1
        elif ch == '"':
            end, decoded = _scan_string(text, pos, n)
            finish_value('str', decoded)
            pos = end
        elif ch == '-' or ('0' <= ch <= '9'):
            end = _scan_number(text, pos, n)
            finish_value('num', None)
            pos = end
        elif text.startswith('true', pos) and (pos + 4 == n or text[pos + 4] in ' \t\n\r,]}'):
            finish_value('bool', None)
            pos += 4
        elif text.startswith('false', pos) and (pos + 5 == n or text[pos + 5] in ' \t\n\r,]}'):
            finish_value('bool', None)
            pos += 5
        elif text.startswith('null', pos) and (pos + 4 == n or text[pos + 4] in ' \t\n\r,]}'):
            finish_value('null', None)
            pos += 4
        else:
            raise _Unsafe(f'Unexpected JSON token at offset {pos}')

    pos = _skip_ws(text, pos, n)
    if pos != n:
        raise _Unsafe('Trailing characters after JSON object')
    return trusted_items


def _main_is_trusted(home, main_real):
    """True only when <home>/.gemini/antigravity-cli/settings.json is safe, strict JSON whose
    trustedWorkspaces list contains `main_real` by exact canonical path."""
    raw = _read_settings_bytes(home)
    if raw is None:
        return False
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise _Unsafe('settings.json is not valid UTF-8') from exc
    trusted = _scan_trusted_workspaces(text)
    if not isinstance(trusted, list):
        return False
    return any(isinstance(entry, str) and entry == main_real for entry in trusted)


def _unpack_worktree(worktree, *, dir_fd=None, identity=None, expected_main=None, expected_branch=None):
    if isinstance(worktree, dict) and 'path' in worktree:
        wt_path = worktree['path']
        if dir_fd is None:
            dir_fd = getattr(worktree, 'dir_fd', None)
        if identity is None:
            identity = getattr(worktree, 'identity', None)
        if expected_main is None:
            expected_main = getattr(worktree, 'main', None)
        if expected_branch is None:
            expected_branch = worktree.get('branch')
    else:
        wt_path = worktree
    return wt_path, dir_fd, identity, expected_main, expected_branch


def verify_worktree(worktree, expected_wt=None, *, dir_fd=None, identity=None,
                    expected_main=None, expected_branch=None):
    """Re-verify the held worktree fd, identity, and Git linkage right before sending the launch command.

    Returns `(realpath(wt), realpath(main))` when valid (and matching `expected_wt` if given), else None.
    """
    try:
        wt_path, dir_fd, identity, expected_main, expected_branch = _unpack_worktree(
            worktree, dir_fd=dir_fd, identity=identity,
            expected_main=expected_main, expected_branch=expected_branch,
        )
        verified = _verify_linked_worktree(
            wt_path, dir_fd, identity, expected_main=expected_main, expected_branch=expected_branch,
        )
        if verified is None:
            return None
        if expected_wt is not None and verified[0] != expected_wt:
            return None
        return verified
    except Exception:  # noqa: BLE001 - fail closed on any doubt
        return None


def session_settings(worktree, *, credential=None, home=None, dir_fd=None, identity=None,
                     expected_main=None, expected_branch=None):
    """Return {'trustedWorkspaces': [realpath(wt)]} for a newly Tether-created linked worktree whose
    main checkout is trusted in the launch's agy home, or {} on any doubt. Never writes settings.json.

    Re-checks the held worktree identity and Git linkage AFTER reading settings.json, right before
    returning settings for the launch command.
    """
    try:
        wt_path, dir_fd, identity, expected_main, expected_branch = _unpack_worktree(
            worktree, dir_fd=dir_fd, identity=identity,
            expected_main=expected_main, expected_branch=expected_branch,
        )

        verified = _verify_linked_worktree(
            wt_path, dir_fd, identity, expected_main=expected_main, expected_branch=expected_branch,
        )
        if verified is None:
            return {}
        wt_real, main_real = verified

        target_home = home if home is not None else agy_home(credential)
        if not _main_is_trusted(target_home, main_real):
            return {}

        # Final identity and Git linkage re-check right before building the launch command.
        again = _verify_linked_worktree(
            wt_path, dir_fd, identity, expected_main=expected_main, expected_branch=expected_branch,
        )
        if again != (wt_real, main_real):
            return {}
        return {'trustedWorkspaces': [wt_real]}
    except Exception:  # noqa: BLE001 - fail closed on any doubt; never abort launch
        return {}

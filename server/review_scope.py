"""What a review request covers (B205): the commit in the worker's folder, read from git.

A review is bound to a commit hash. The request names the hash; an approval counts only while the worker's folder is
still at that hash. All reads are bounded and read-only. An unreadable folder gives None: the caller then sends an
unbound request, as before B205.
dirty: True when tracked, staged or unmerged changes exist. Untracked files are listed in untracked and do not make
the scope dirty.
"""
import codecs
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import stat as stat_module
import subprocess
import sys
import time

RULES = 'origin/main:REVIEW.md'
TIMEOUT = 5
READ_CHUNK_SIZE = 64 * 1024
MAX_UNTRACKED_PATHS = 20
HASH = re.compile(r'[0-9a-f]{40}|[0-9a-f]{64}')  # SHA-1 or SHA-256 repositories
# The records of `git status --porcelain=v2` (git-status(1)): changed, renamed or copied, unmerged, untracked, ignored,
# and the `# ` headers. A line that matches none of them (cut off, or a format Git changed) leaves the tree unknown.
_OBJ = r'(?:[0-9a-f]{40}|[0-9a-f]{64})'
_XY = r'[.MTADRCU]{2} (?:N\.\.\.|S[C.][M.][U.])'
# A path as Git writes it without -z: whole in double quotes with C escapes (quote_c_style), or bare with no quote,
# backslash or control character. A quote that does not close, or an unknown escape, is not a path.
_PATH = r'(?:"(?:[^"\\\x00-\x1f\x7f]|\\(?:[abtnvfr"\\]|[0-3][0-7]{2}))*"|[^"\\\x00-\x1f\x7f]+)'
STATUS_RECORD = re.compile(
    rf'1 {_XY} [0-7]{{6}} [0-7]{{6}} [0-7]{{6}} {_OBJ} {_OBJ} {_PATH}'
    rf'|2 {_XY} [0-7]{{6}} [0-7]{{6}} [0-7]{{6}} {_OBJ} {_OBJ} [RC][0-9]{{1,3}} {_PATH}\t{_PATH}'
    rf'|u {_XY} [0-7]{{6}} [0-7]{{6}} [0-7]{{6}} [0-7]{{6}} {_OBJ} {_OBJ} {_OBJ} {_PATH}'
    rf'|[?!] {_PATH}|# [^\t]+')
UI_PATH = re.compile(
    r'^ui/(src|public)/|^ui/(index\.html|vite\.config\.ts|package\.json|pnpm-lock\.yaml|pnpm-workspace\.yaml|'
    r'\.pnpmfile\.[cm]js|\.npmrc)$'
    r'|^server/(index\.html|app\.js|ui_manifest\.json)$')
# The lockfile and pnpm config control the install. ui/src/layouts.ts imports the server manifest.
UI_SPECS = ('ui', 'server/index.html', 'server/app.js', 'server/ui_manifest.json')
BASE_REF = ('rev-parse', '--verify', '--quiet', 'origin/main')  # Verify the ref before trying to read its commit.
CHECKER = Path(__file__).resolve().with_name('reliability_checklist.py')


def git_result(folder, *args):
    """The result of a read-only git command, or None if it could not run."""
    if not folder:
        return None
    try:
        return subprocess.run(['git', *args], cwd=folder, env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0'},
                              capture_output=True, timeout=TIMEOUT)
    except (OSError, subprocess.SubprocessError, TypeError, ValueError):
        return None


def _hash_command(root, args, digest):
    """Hash git stdout in bounded chunks and report whether the output is complete."""
    deadline = time.monotonic() + TIMEOUT
    try:
        with subprocess.Popen(['git', *args], cwd=root, env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0'},
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            try:
                has_stderr = False
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    selector.register(process.stderr, selectors.EVENT_READ)
                    while selector.get_map():
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            return False
                        for key, _ in selector.select(remaining):
                            chunk = os.read(key.fd, READ_CHUNK_SIZE)
                            if not chunk:
                                selector.unregister(key.fileobj)
                            elif key.fileobj is process.stdout:
                                digest.update(chunk)
                            else:
                                has_stderr = True
                # A child can close both pipes before it exits.
                remaining = deadline - time.monotonic()
                return remaining > 0 and process.wait(timeout=remaining) == 0 and not has_stderr
            finally:
                if process.returncode is None:
                    process.kill()  # Popen closes the pipes and reaps the child on exit.
    except (OSError, subprocess.SubprocessError, TypeError, ValueError):
        return False


def git(folder, *args, complete=False):
    """stdout of a read-only git command in `folder`, or None when it fails. complete: also None when git wrote a
    warning: it can exit with 0 after it skipped a path that it could not read, and the output is then partial."""
    result = git_result(folder, *args)
    if result is None or result.returncode != 0 or complete and result.stderr:
        return None
    return result.stdout.decode('utf-8', 'replace')


def head(folder):
    """The full hash of HEAD in `folder`, or None."""
    if not folder:
        return None
    found = (git(folder, 'rev-parse', '--verify', 'HEAD^{commit}') or '').strip()
    return found if HASH.fullmatch(found) else None


def repo_identity(folder):
    """The repository of `folder`: {'path', 'dev', 'ino'} of its resolved common Git directory, or None. Read fresh
    each time, never from a cache: a checkout of another repository can take the same folder path (B368)."""
    found = git(folder, 'rev-parse', '--path-format=absolute', '--git-common-dir') if folder else None
    path = (found or '').removesuffix('\n')
    if not found or not found.endswith('\n') or '\n' in path or not os.path.isabs(path):
        return None
    try:
        real = Path(path).resolve(strict=True)
        info = real.stat()
    except (OSError, RuntimeError, ValueError):
        return None
    return {'path': str(real), 'dev': info.st_dev, 'ino': info.st_ino}


def worktrees(git_dir):
    """List the worktrees and their full HEAD hashes from the common Git directory."""
    result = git_result(git_dir, 'worktree', 'list', '--porcelain', '-z')
    if result is None or result.returncode != 0 or result.stderr:
        return None
    # Paths are bytes. os.fsdecode keeps each one distinct and usable as a path; 'replace' could merge two of them.
    output = os.fsdecode(result.stdout)
    if not output.endswith('\0\0'):
        return None
    found = []
    for record in output[:-2].split('\0\0'):
        first, *fields = record.split('\0')
        label, _, folder = first.partition(' ')
        if label != 'worktree' or not folder:
            return None
        attrs = {'worktree': folder}
        for field in fields:
            label, _, value = field.partition(' ')
            if not label or label in attrs:
                return None
            attrs[label] = value
        oid = attrs.get('HEAD', '')
        if 'bare' not in attrs and HASH.fullmatch(oid):
            found.append((folder, oid))
    return found


def worktree_git_dirs(git_dir):
    """{folder: Git directory identity} for each worktree that Git records in the common Git directory, read from
    the records themselves (worktrees/NAME/gitdir names FOLDER/.git), or None when the records cannot be read. The main
    worktree's Git directory is the common directory. A record that cannot be read is left out."""
    try:
        common = Path(git_dir).resolve(strict=True)
        info = os.stat(common, follow_symlinks=False)
        names = sorted(os.listdir(common / 'worktrees')) if (common / 'worktrees').is_dir() else []
    except (OSError, RuntimeError, ValueError):
        return None
    found = {}
    if common.name == '.git':
        found[str(common.parent)] = {'path': str(common), 'dev': info.st_dev, 'ino': info.st_ino}
    for name in names:
        admin = common / 'worktrees' / name
        try:
            entry = os.stat(admin, follow_symlinks=False)
            if not stat_module.S_ISDIR(entry.st_mode):
                continue
            fd = os.open(admin / 'gitdir', os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            try:
                if not stat_module.S_ISREG(os.fstat(fd).st_mode):
                    continue
                data = os.read(fd, 4096 + 1)
            finally:
                os.close(fd)
            if len(data) > 4096:
                continue
            target = os.fsdecode(data.rstrip(b'\r\n'))
        except (OSError, ValueError):
            continue
        if os.path.isabs(target) and os.path.basename(target) == '.git':
            found[os.path.dirname(target)] = {'path': str(admin), 'dev': entry.st_dev, 'ino': entry.st_ino}
    return found


def checklist(folder, *, head=None):
    """Run the checker with a deadline for regular expressions from the repository."""
    empty = {'rows': [], 'paths': []}
    base = git_result(folder, *BASE_REF)
    if base is not None and base.returncode == 1 and not base.stderr:
        return {'status': 'absent', **empty, 'reason': 'origin/main is not a readable commit'}
    if base is None or base.returncode != 0 or base.stderr:
        return {'status': 'unchecked', **empty, 'reason': 'could not check origin/main'}
    command = [sys.executable, str(CHECKER), '--json', '--repo', str(folder)]
    if head is not None:
        command.extend(('--head', head))
    try:
        result = subprocess.run(command, capture_output=True, timeout=15,
                                env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0'})
        if result.returncode in (0, 1, 2):
            data = json.loads(result.stdout)
            if isinstance(data, dict) and data.get('status') in ('clear', 'hit', 'absent', 'unchecked'):
                return data
        reason = 'checker returned an invalid result'
    except subprocess.TimeoutExpired:
        reason = 'checker timed out'
    except (OSError, subprocess.SubprocessError, TypeError, ValueError, RecursionError):
        reason = 'checker could not run or its result could not be read'
    return {'status': 'unchecked', **empty, 'reason': reason}


def _names(result):
    return [path for path in result.stdout.decode('utf-8', 'replace').split('\0') if path]


def ui_paths(folder, *, commit=None):
    """The changed UI paths, or None when they are not known (git failed, or there is no base to compare with
    in a repository that has UI files). commit: read only that commit against its merge base with origin/main, not
    the live worktree, index or HEAD (a clean scope: HEAD can move after the status read)."""
    root = git_result(folder, 'rev-parse', '--show-toplevel')
    if root is None or root.returncode != 0 or root.stderr:
        return None
    root = os.fsdecode(root.stdout.removesuffix(b'\n'))
    base = git_result(root, *BASE_REF)
    if base is None or base.stderr or base.returncode not in (0, 1):
        return None
    start = None
    if base.returncode == 0:
        start = (git(root, 'merge-base', base.stdout.decode('ascii', 'replace').strip(), commit or 'HEAD') or '').strip()
        if not start:
            return None
    if commit is not None:
        result = git_result(root, *(('diff', '--name-only', '-z', '--no-renames', '--no-relative', start, commit)
                                    if start else ('ls-tree', '-r', '-z', '--name-only', commit)), '--', *UI_SPECS)
        if result is None or result.returncode != 0 or result.stderr:
            return None
        found = sorted({path for path in _names(result) if UI_PATH.search(path)})
        # No base: the commit's own UI files cannot be compared with anything.
        return found if start else (None if found else [])
    # Without origin/main the committed work cannot be compared. The uncommitted and untracked files still can.
    commands = [('diff', '--name-only', '-z', '--no-renames', '--no-relative', start or 'HEAD'),
                ('diff', '--cached', '--name-only', '-z', '--no-renames', '--no-relative', start or 'HEAD'),
                ('ls-files', '--others', '--exclude-standard', '-z'),
                # The commit under review itself: a staged or uncommitted revert must not hide what it holds.
                ('diff', '--name-only', '-z', '--no-renames', '--no-relative', start, 'HEAD') if start
                else ('ls-files', '-z')]  # no base: does this repository have UI files at all?
    found = []
    for command in commands:
        result = git_result(root, *command, '--', *UI_SPECS)
        if result is None or result.returncode != 0 or result.stderr:
            return None
        found.append({path for path in _names(result) if UI_PATH.search(path)})
    changed = sorted(set().union(*(found if start else found[:3])))
    if start is None and not changed and found[3]:
        return None  # UI files exist, and commits that are not on a known base may have changed them
    return changed


def fingerprint(folder):
    """The worktree and base digests, or None when git cannot read the scope.

    The worktree digest covers HEAD, status, both the tracked and staged diffs, and untracked file metadata.
    The base digest also invalidates the scope cache when origin/main changes.
    """
    root = git(folder, 'rev-parse', '--show-toplevel')
    if not root:
        return None
    root = root.removesuffix('\n')
    digest = hashlib.sha256()
    base = git_result(root, *BASE_REF)
    if base is None:
        return None
    base_mark = hashlib.sha256(base.stdout + bytes([base.returncode & 255])).hexdigest()
    for command in (('rev-parse', 'HEAD'), ('status', '--porcelain', '-z', '--untracked-files=all'),
                    # As the checker reads them: no text conversion, or an edit could leave the digest as it was.
                    ('diff', '--no-ext-diff', '--no-textconv', '--text', 'HEAD'),
                    ('diff', '--no-ext-diff', '--no-textconv', '--text', '--cached', 'HEAD')):
        if not _hash_command(root, command, digest):
            return None
        digest.update(b'\0\0')
    result = git_result(root, 'ls-files', '--others', '--exclude-standard', '-z')
    if result is None or result.returncode != 0 or result.stderr:
        return None
    digest.update(result.stdout + b'\0\0')
    for name in result.stdout.split(b'\0'):
        if name:
            try:
                found = os.lstat(os.path.join(os.fsencode(root), name))
                # The change time too: a tool that keeps the modification time (cp -p, touch -r) cannot keep this one.
                digest.update(b'%d:%d:%d:%d;' % (found.st_size, found.st_mtime_ns, found.st_ctime_ns, found.st_ino))
            except OSError:
                digest.update(b'unreadable;')
    return f'{digest.hexdigest()}:{base_mark}'


def same_work_mark(before, after):
    """A change to the base ref alone leaves the worker's work unchanged."""
    return before.partition(':')[0] == after.partition(':')[0]


def _status_path(path):
    """Decode Git's C-quoted path, with octal escapes for individual bytes."""
    if path.startswith('"'):
        return codecs.escape_decode(path[1:-1].encode('utf-8'))[0].decode('utf-8', 'replace')
    return path


def scope(folder, *, light=False):
    """Read the commit, dirty and folder fields, or return None when the folder has no readable commit.
    Include the rules, checklist, changed UI paths and untracked files unless light is True.
    dirty: True when tracked, staged or unmerged changes exist. Untracked files are listed in untracked and do not
    make the scope dirty. False counts as clean. A status that Git cannot read gives dirty=None and untracked=None.
    The commit and status come from one git command, so they describe the same moment.
    rules: origin/main has a REVIEW.md that the reviewer can read with `git show`."""
    # --untracked-files: the repository's own settings (status.showUntrackedFiles=no) must not hide untracked files.
    status = git(folder, 'status', '--porcelain=v2', '--branch', '--untracked-files=normal', complete=True) \
        if folder else None
    commit, dirty, untracked = None, None, None
    if status is not None:
        lines = status.split('\n')
        found = [line.split(' ', 2)[2] for line in lines if line.startswith('# branch.oid ')]
        commit = found[0] if len(found) == 1 and HASH.fullmatch(found[0]) else None
        # Every record whole, and the output ends with a newline: a partial or malformed status is never clean.
        readable = lines[-1] == '' and all(STATUS_RECORD.fullmatch(line) for line in lines[:-1])
        if commit is not None and readable:
            dirty = any(line.startswith(('1 ', '2 ', 'u ')) for line in lines)
            if not light:
                paths = [line[2:] for line in lines if line.startswith('? ')]
                untracked = {'paths': [_status_path(path) for path in paths[:MAX_UNTRACKED_PATHS]],
                             'count': len(paths)}
    if commit is None:
        commit = head(folder)  # the status failed or is slow: the review can still be bound, the tree is unknown
    if commit is None:
        return None
    found = {'commit': commit, 'dirty': dirty, 'folder': str(folder)}
    if not light:
        found.update(rules=git(folder, 'cat-file', '-e', RULES) is not None,
                     checklist=checklist(folder, head=commit if dirty is False else None),
                     ui=ui_paths(folder, commit=commit if dirty is False else None), untracked=untracked)
    return found

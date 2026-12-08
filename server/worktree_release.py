"""Report linked worktrees that could be released.

Compared with a weekly host cleanup that waits for days of idle time, the grace
period is 24 hours and tabs must be closed. Exact merged GitHub PR heads count
for squash and rebase merges, when the PR base is an accepted delivery branch.
HEAD may be merged into any existing ref among the one origin/HEAD names,
origin/dev, origin/develop, origin/main and origin/master, not only the first.
New branches and nested worktrees have their own rules. Any clean filter
holds, including LFS. A repo can name its own delivery branches.
"""
from dataclasses import dataclass, field
import getpass
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import threading
import time
from urllib.parse import urlsplit

import paths
import projects
import work_items

PERIOD = 6 * 3600
GIT_TIMEOUT = 30
GH_TIMEOUT = 15
SIZE_TIMEOUT = 120
VERSION = 1
DEFAULTS = {
    'grace_hours': 24, 'cap_retained': 15, 'cap_active': 5,
    'protected_branches': ['b-resume-reuse-restored-shells'],
    'roots': [], 'repos': {}, 'exclude_paths': [],
}
DEP_DIRS = {'node_modules', '.venv', 'venv'}
DISCOVERY_SKIP = {'node_modules', '.venv', '.git', '.cache'}
NOTES = {'.release-work', '.work-notes'}
KNOWN_SAFE_COMMS = {'systemd', 'sd-pam', '(sd-pam)', 'sshd', 'gpg-agent', 'ssh-agent'}
PROTECTED_DIRS = {
    '.claude', '.codex', '.tether', 'mobile-tmux', 'transcripts', 'database', 'databases',
    'pgdata', 'postgres-data', 'postgresql-data', 'mysql-data', 'mongo-data', 'mongodb-data',
    'redis-data', 'db-data', 'docker-volumes', '.docker',
}
PROTECTED_FILES = {
    'swap', 'swapfile', 'swap.img', 'PG_VERSION', 'WiredTiger', 'ibdata1', 'dump.rdb',
    'transcript.jsonl', 'transcript.json',
}
PROTECTED_SUFFIXES = {
    '.db', '.db-wal', '.db-shm', '.sqlite', '.sqlite3', '.sqlite-wal', '.sqlite-shm',
    '.sqlite3-wal', '.sqlite3-shm', '.swp', '.swo',
}
REBUILD = re.compile(
    r'^(node_modules|\.venv|venv|dist|build|__pycache__|\.pytest_cache|\.mypy_cache|'
    r'\.ruff_cache|\.next|\.turbo|coverage|test-results|playwright-report|\.cache|\.vite|'
    r'out|tmp|htmlcov|\.hypothesis|\.parcel-cache|storybook-static|\.svelte-kit|'
    r'blob-report|ui/public/vad|src/generated)$|'
    r'(^|/)(node_modules|__pycache__|\.pytest_cache|\.mypy_cache|\.ruff_cache|'
    r'.*\.egg-info|dist|build)$|\.(pyc|log|tsbuildinfo)$|^\.coverage'
)
SIZE_KEYS = ('deps', 'evidence', 'other')
SIZED = {'ready', 'build-checkout', 'no-work-yet', 'held:grace'}
OID = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})')
STATUS = ('status', '--porcelain=v1', '-z', '--untracked-files=all', '--ignore-submodules=all')
LOCATION = ('rev-parse', '--is-bare-repository', '--is-inside-work-tree',
            '--is-inside-git-dir', '--path-format=absolute', '--git-common-dir')
REF_PREFIXES = ('refs/heads/', 'refs/remotes/')
OPERATION_MARKERS = ('rebase-merge', 'rebase-apply', 'BISECT_LOG', 'MERGE_HEAD',
                     'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'sequencer')
READ_COMMANDS = {
    STATUS, LOCATION, ('worktree', 'list', '--porcelain', '-z'),
    ('branch', '--list'), ('remote',), ('symbolic-ref', '-q', 'refs/remotes/origin/HEAD'),
    ('rev-parse', '--absolute-git-dir'), ('rev-parse', '--show-toplevel'),
    ('rev-parse', '--verify', 'HEAD'), ('symbolic-ref', '-q', 'HEAD'), ('ls-files', '-v', '--stage', '-z'),
    ('ls-files', '--others', '--ignored', '--exclude-standard', '-z'),
    ('check-attr', '-z', '--stdin', 'filter'),
    ('config', '--name-only', '--get-regexp', r'^filter\..*\.(clean|process)$'),
}


class ReadError(Exception):
    """A check could not establish the facts it needs."""


class Hold(Exception):
    def __init__(self, bucket, reason, detail=''):
        self.bucket, self.reason, self.detail = 'held:' + bucket, reason, detail


def _allowed(args):
    """Limit options too. Even a read command such as log can write with --output."""
    if args in READ_COMMANDS:
        return True
    if args[:2] == ('config', '--get'):
        return len(args) == 3 and args[2].startswith('remote.') and args[2].endswith('.url')
    if args[:3] == ('log', '-g', '--format=%H'):
        return len(args) == 4 and (args[3] == 'HEAD' or args[3].startswith('refs/heads/'))
    if args[:6] == ('rev-list', '--stdin', '--not', '--branches', '--tags', '--remotes'):
        return len(args) == 6 or len(args) == 7 and bool(OID.fullmatch(args[6]))
    if args[:3] == ('show-ref', '--verify', '--quiet'):
        return len(args) == 4 and args[3].startswith(REF_PREFIXES)
    if args[:2] == ('merge-base', '--is-ancestor'):
        return len(args) == 4 and bool(OID.fullmatch(args[2])) and args[3].startswith(REF_PREFIXES)
    if args[:3] == ('branch', '-r', '--contains'):
        return len(args) == 5 and bool(OID.fullmatch(args[3])) and args[4] == '--format=%(refname)'
    return False


def _env():
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    env.update(GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0', LC_ALL='C',
               GIT_NO_LAZY_FETCH='1', GIT_ALLOW_PROTOCOL='', GIT_LITERAL_PATHSPECS='1')
    return env


def read_git_command(folder, filters=()):
    # Status must not invoke fsmonitor or a configured clean command. Mask even
    # unused drivers in case attributes change between the attribute and status reads.
    command = ['git', '-C', str(folder), '--no-pager', '--no-replace-objects', '-c', 'core.fsmonitor=false',
               '-c', 'core.untrackedCache=false', '-c', 'core.hooksPath=/dev/null']
    for name in filters:
        for key, value in (('clean', ''), ('process', ''), ('required', 'false')):
            command.extend(('-c', f'filter.{name}.{key}={value}'))
    return command


def _git(run, folder, *args, ok=(0,), data=None, filters=()):
    if not _allowed(args):
        raise ValueError(f'Git command outside the read allowlist: {args!r}')
    try:
        result = run([*read_git_command(folder, filters), *args], capture_output=True, input=data,
                     timeout=GIT_TIMEOUT, env=_env())
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReadError(f'Git {args[0]}: {exc}') from exc
    if result.returncode not in ok:
        detail = os.fsdecode(result.stderr).strip().splitlines()
        raise ReadError(f'Git {args[0]}: {detail[0] if detail else result.returncode}')
    return result


def _line(result):
    return os.fsdecode(result.stdout.removesuffix(b'\n'))


def _records(data):
    return (os.fsdecode(value) for value in data.split(b'\0') if value)


def _inside(path, parent):
    return path == parent or parent in path.parents


def _absolute(value):
    if value == '~' or value.startswith('~/'):
        return Path(os.path.abspath(paths.HOME / value[2:]))
    return Path(os.path.abspath(paths.HOME / value))


def _read_json(path):
    # A FIFO in place of a state file must not hang the scan.
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, encoding='utf-8') as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError(f'{path} is not a regular file')
        return json.load(source)


def read_config():
    """Read optional settings. A bad file uses the defaults and reports the error."""
    try:
        data = _read_json(paths.CONFIG / 'worktree-release.json')
        if not isinstance(data, dict):
            raise ValueError('Expected a JSON object.')
        if unknown := set(data) - DEFAULTS.keys():
            raise ValueError('Unknown keys: ' + ', '.join(sorted(unknown)))
        config = {**DEFAULTS, **data}
        grace = config['grace_hours']
        if type(grace) not in (int, float) or not math.isfinite(grace) or grace < 0:
            raise ValueError('grace_hours must be a finite, nonnegative number.')
        for name in ('cap_retained', 'cap_active'):
            if type(config[name]) is not int or config[name] < 0:
                raise ValueError(f'{name} must be a nonnegative integer.')
        for name in ('protected_branches', 'roots', 'exclude_paths'):
            values = config[name]
            if not isinstance(values, list) or any(not _valid_string(value) for value in values):
                raise ValueError(f'{name} must be a list of nonempty strings.')
        repos = config['repos']
        if not isinstance(repos, dict) or any(
            not _valid_string(folder) or not isinstance(rule, dict) or set(rule) != {'target'}
            or not _valid_targets(rule['target']) for folder, rule in repos.items()
        ):
            raise ValueError('repos must map checkout paths to target branches.')
        config['repos'] = {str(_absolute(folder).resolve()): rule for folder, rule in repos.items()}
        for name in ('roots', 'exclude_paths'):
            config[name] = [str(_absolute(value)) for value in config[name]]
        return config, []
    except FileNotFoundError:
        return DEFAULTS.copy(), []
    except (OSError, ValueError, RuntimeError, OverflowError) as exc:
        return DEFAULTS.copy(), [str(exc)]


def _valid_string(value):
    return isinstance(value, str) and bool(value) and '\0' not in value


def _valid_targets(value):
    return _valid_string(value) or isinstance(value, list) and all(map(_valid_string, value))


def _proc_status(process):
    return dict(line.split(':', 1) for line in (process / 'status').read_text().splitlines() if ':' in line)


def _trusted_parent(process, depth=0):
    # A process can set its own comm. Require ancestry as well as a known name.
    parent_pid = int(_proc_status(process)['PPid'])
    if parent_pid == 1:
        return True
    parent = Path('/proc') / str(parent_pid)
    if int(_proc_status(parent)['Uid'].split()[0]) == 0:
        return True
    return (depth < 3 and (parent / 'comm').read_text().rstrip('\n') in KNOWN_SAFE_COMMS
            and _trusted_parent(parent, depth + 1))


@dataclass
class Activity:
    used: dict = field(default_factory=dict)
    seeds: set = field(default_factory=set)
    errors: list = field(default_factory=list)
    tmux_inodes: set = field(default_factory=set)

    def add(self, value, source, *, seed=False):
        for name in {value, value.removesuffix(' (deleted)')}:
            path = _absolute(name)
            self.used.setdefault(path, source)
            if seed:
                self.seeds.add(path)
            try:
                self.used.setdefault(path.resolve(), source)
            except (OSError, RuntimeError) as exc:
                self.errors.append(f'Cannot resolve {source} path {path}: {exc}')

    def read_proc(self):
        try:
            processes = list(Path('/proc').iterdir())
        except OSError as exc:
            self.errors.append(f'Cannot read /proc: {exc}')
            return
        for process in processes:
            if not process.name.isdecimal():
                continue
            denied = set()
            for name in ('cwd', 'exe'):
                try:
                    value = os.readlink(process / name)
                    if value.startswith('/'):
                        self.add(value, f'process {process.name} ({name})')
                except (FileNotFoundError, ProcessLookupError):
                    continue
                except OSError:
                    denied.add(name)
            try:
                # Non-dumpable processes can have root-owned proc entries.
                owned = process.stat().st_uid == os.geteuid()
                if not owned and denied:
                    owned = int(_proc_status(process)['Uid'].split()[1]) == os.geteuid()
                if not owned:
                    continue
                comm = (process / 'comm').read_text(errors='surrogateescape').rstrip('\n')
                if denied and not ('cwd' in denied and comm in KNOWN_SAFE_COMMS and _trusted_parent(process)):
                    self.errors.append(f'Cannot read {", ".join(sorted(denied))} for own PID {process.name} ({comm}).')
                if comm in ('tmux', 'tmux: server'):
                    self._tmux_process(process)
            except (FileNotFoundError, ProcessLookupError):
                continue
            except (OSError, ValueError, KeyError, IndexError) as exc:
                self.errors.append(f'Cannot check PID {process.name}: {exc}')

    def _tmux_process(self, process):
        for fd in (process / 'fd').iterdir():
            try:
                link = os.readlink(fd)
            except (FileNotFoundError, ProcessLookupError):
                continue
            if link.startswith('socket:[') and link.endswith(']'):
                self.tmux_inodes.add(link[8:-1])

    def read_tmux(self, run):
        sockets = set()
        uid = os.geteuid()
        folders = {Path('/tmp'), Path(os.environ.get('TMUX_TMPDIR') or '/tmp')}
        for folder in folders:
            try:
                for path in (folder / f'tmux-{uid}').iterdir():
                    try:
                        if stat.S_ISSOCK(path.stat().st_mode):
                            sockets.add(path)
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        self.errors.append(f'Cannot read tmux socket {path}: {exc}')
            except FileNotFoundError:
                continue
            except OSError as exc:
                self.errors.append(f'Cannot read tmux sockets: {exc}')
        current = os.environ.get('TMUX', '').rsplit(',', 2)[0]
        if current.startswith('/'):
            sockets.add(Path(current))
        if self.tmux_inodes:
            # Also find servers started with a custom tmux -S path.
            try:
                for line in Path('/proc/net/unix').read_text(errors='surrogateescape').split('\n')[1:]:
                    fields = line.split(maxsplit=7)
                    if len(fields) == 8 and fields[6] in self.tmux_inodes and int(fields[3], 16) & 0x10000:
                        socket = Path(fields[7])
                        if socket.is_absolute():
                            sockets.add(socket)
                        else:
                            self.errors.append(f'Cannot locate tmux socket {socket}.')
            except (OSError, ValueError) as exc:
                self.errors.append(f'Cannot find tmux server sockets: {exc}')
        for socket in sorted(sockets):
            try:
                # -u: a client without UTF-8 (LC_ALL=C and no TERM, as in a systemd service) gets each
                # tab of the format printed as '_', so no row would parse and every worktree would hold.
                result = run([paths.TMUX, '-N', '-S', str(socket), '-u', 'list-panes', '-a', '-F',
                              '#{pane_id}\t#{pane_current_path}'], capture_output=True, timeout=5,
                             env={**os.environ, 'LC_ALL': 'C'})
                if result.returncode:
                    detail = os.fsdecode(result.stderr).strip()
                    if not any(message in detail for message in
                               ('no server running', 'No such file or directory', 'Connection refused')):
                        self.errors.append(f'tmux {socket}: {detail or result.returncode}')
                    continue
                for row in os.fsdecode(result.stdout).removesuffix('\n').split('\n'):
                    if not row:
                        continue
                    pane, sep, path = row.partition('\t')
                    if not (sep and re.fullmatch(r'%[0-9]+', pane) and path.startswith('/')):
                        self.errors.append(f'Cannot read a pane path from tmux {socket}.')
                        continue
                    self.add(path, f'tmux pane {pane} on {socket.name}', seed=True)
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                self.errors.append(f'tmux {socket}: {exc}')

    def read_tabs(self):
        try:
            saved = _read_json(paths.CACHE / 'open-tabs.json')
            tabs = saved.get('tabs') if isinstance(saved, dict) else saved
            if isinstance(tabs, dict):
                records = tabs.items()
            elif isinstance(tabs, list):
                records = enumerate(tabs, 1)
            else:
                raise ValueError('Invalid tab list.')
            for key, tab in records:
                if not isinstance(tab, dict):
                    raise ValueError(f'Invalid saved tab {key}.')
                source = f'saved tab {tab.get("name") or tab.get("pane") or key}'
                pending = [(False, tab)]
                while pending:
                    path_field, value = pending.pop()
                    if isinstance(value, str):
                        if not path_field or not value:
                            continue
                        if not _valid_string(value):
                            raise ValueError(f'Invalid path from {source}.')
                        self.add(value, source, seed=True)
                    elif isinstance(value, list):
                        pending.extend((path_field, item) for item in value)
                    elif isinstance(value, dict):
                        pending.extend(
                            (name == 'transcript'
                             or name.lower().endswith(('cwd', 'path', 'paths', 'dir', 'folder', 'worktree')),
                             item) for name, item in value.items()
                            if name != '@worktree'  # Tether stores the branch here.
                        )
                    elif path_field and value is not None:
                        raise ValueError(f'Invalid path from {source}.')
        except FileNotFoundError:
            pass  # A fresh install has no saved tabs.
        except (OSError, ValueError, RuntimeError) as exc:
            self.errors.append(f'Cannot read saved tabs: {exc}')

    @classmethod
    def read(cls, run):
        activity = cls()
        activity.read_proc()
        activity.read_tmux(run)
        activity.read_tabs()
        return activity

    def check(self, folder):
        for path, source in self.used.items():
            if _inside(path, folder):
                raise Hold('in-use', f'Used by {source}.', str(path))
        if self.errors:
            raise Hold('cannot-verify-use', 'Could not check whether the worktree is in use.', ' | '.join(self.errors))


def _mounts():
    mounts = []
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        value = re.sub(r'\\([0-7]{3})', lambda match: chr(int(match[1], 8)), line.split()[4])
        mounts.append(Path(value))
    return mounts


@dataclass
class Worktree:
    path: Path
    head: str
    branch: str
    locked: bool
    prunable: bool


def _worktrees(run, folder):
    """Read registrations. A bare main checkout can still have linked worktrees."""
    raw = _git(run, folder, 'worktree', 'list', '--porcelain', '-z').stdout
    listed = []
    for record in raw.split(b'\0\0'):
        fields = dict(line.partition(' ')[::2] for line in _records(record))
        if not fields:
            continue
        if not listed and 'bare' in fields:
            return []
        path = Path(fields.get('worktree', ''))
        if not path.is_absolute():
            raise ReadError('Git returned an invalid worktree path.')
        listed.append(Worktree(path, fields.get('HEAD', ''), fields.get('branch', '').removeprefix('refs/heads/'),
                               'locked' in fields, 'prunable' in fields))
    if not listed:
        raise ReadError('Git returned no worktree records.')
    return listed


def _git_location(run, folder):
    result = _git(run, folder, *LOCATION, ok=(0, 128))
    if result.returncode == 128:
        if result.stderr.startswith(b'fatal: not a git repository'):
            return None
        raise ReadError(f'Git could not read {folder}: {os.fsdecode(result.stderr).strip()}')
    bare, worktree, gitdir, common = _line(result).split('\n', 3)
    return bare == 'true', worktree == 'true', gitdir == 'true', Path(common).resolve()


def _candidates(seeds, warnings):
    seen = set()
    pending = [(path, 2, True) for path in reversed(sorted(seeds))]
    while pending:
        path, depth, seed = pending.pop()
        if (path, depth) in seen:
            continue
        seen.add((path, depth))
        try:
            if not stat.S_ISDIR(path.stat().st_mode):
                continue
            if seed or (path / '.git').exists() or ((path / 'HEAD').is_file() and (path / 'objects').is_dir()):
                yield path
            if depth:
                with os.scandir(path) as children:
                    pending.extend((Path(entry.path), depth - 1, False) for entry in children
                                   if entry.name not in DISCOVERY_SKIP and entry.is_dir(follow_symlinks=False))
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as exc:
            warnings.append(f'Cannot discover repositories in {path}: {exc}')


def _discover(run, seeds, warnings):
    seen = set()
    repos = {}
    for folder in _candidates(seeds, warnings):
        try:
            location = _git_location(run, folder)
            if location is None:
                continue
            bare, inside_worktree, _, common = location
            if common in seen or not (bare or inside_worktree):
                continue
            listed = [] if bare else _worktrees(run, folder)
            if not listed:
                warnings.append(f'Skipped bare repository {common}.')
            else:
                repos[common] = listed
            seen.add(common)
        except (ReadError, OSError, ValueError, RuntimeError) as exc:
            warnings.append(f'Cannot discover worktrees from {folder}: {exc}')
    return repos


def _check_path(path, mounts, excludes):
    if path.resolve(strict=True) != path:
        raise Hold('path', 'Path has a symbolic link.')
    if not stat.S_ISDIR(path.stat().st_mode):
        raise Hold('path', 'Path is not a folder.')
    if any(_inside(path, prefix) or _inside(prefix, path) for prefix in excludes):
        raise Hold('path', 'Path is excluded or contains an excluded path.')
    if any(_inside(mount, path) or
           (_inside(path, mount) and mount != paths.HOME and _inside(mount, paths.HOME)) for mount in mounts):
        raise Hold('path', 'Path is on or contains a mount.')


def _index(run, path):
    output = _git(run, path, 'ls-files', '-v', '--stage', '-z').stdout
    flags, submodules, notes, tracked = [], [], [], []
    for entry in output.split(b'\0'):
        if not entry:
            continue
        metadata, name = entry.split(b'\t', 1)
        rel = os.fsdecode(name)
        if metadata.startswith(b'S ') or metadata[:1].islower():
            flags.append(rel)
        if metadata[2:].startswith(b'160000 '):
            submodules.append(rel)
        if NOTES.intersection(rel.split('/')):
            notes.append(rel)
        tracked.append(name)
    if flags:
        raise Hold('index-flags', 'Index has skip-worktree or assume-unchanged entries.', ', '.join(flags))
    if submodules:
        raise Hold('submodule', 'Worktree contains a submodule.', ', '.join(submodules))
    if notes:
        raise Hold('index-flags', 'Worktree contains tracked notes.', ', '.join(notes))
    return tracked


def _check_status(run, path, tracked):
    result = _git(run, path, 'config', '--name-only', '--get-regexp', r'^filter\..*\.(clean|process)$', ok=(0, 1))
    filters = sorted({key.split('.', 1)[1].rsplit('.', 1)[0] for key in _line(result).splitlines()})
    if tracked:
        attr = _git(run, path, 'check-attr', '-z', '--stdin', 'filter',
                    data=b'\0'.join(tracked) + b'\0').stdout.split(b'\0')
        if len(attr) != len(tracked) * 3 + 1 or attr[-1]:
            raise ReadError('Git returned incomplete filter attributes.')
        active = sorted({os.fsdecode(name) for name in attr[2::3]
                         if name not in (b'unspecified', b'unset') or os.fsdecode(name) in filters})
        if active:
            raise Hold('filter', 'Tracked files use a Git clean filter.', ', '.join(active))
    try:
        status = _git(run, path, *STATUS, filters=filters)
    except ReadError as exc:
        raise Hold('dirty', 'Could not read Git status.', str(exc)) from exc
    if status.stdout:
        if status.stdout.endswith(b'\0'):
            entries = status.stdout[:-1].split(b'\0')
            folders = set()
            for entry in entries:
                if not entry.startswith(b'?? '):
                    break
                folder, slash, name = entry[3:].partition(b'/')
                folder = os.fsdecode(folder)
                if not slash or not name or folder not in NOTES:
                    break
                folders.add(folder)
            else:
                count = len(entries)
                files = 'file' if count == 1 else 'files'
                detail = f'{count} {files} in {", ".join(sorted(folders))}.'
                raise Hold('untracked-evidence', 'Only untracked evidence notes; phase 2 would archive them first.', detail)
        raise Hold('dirty', 'Worktree has changed or untracked files.')


def _check_reflog(run, wt):
    reflog = _git(run, wt.path, 'log', '-g', '--format=%H', 'HEAD').stdout
    # A detached current HEAD is live. Earlier detached commits still need another ref.
    keep = () if wt.branch else (wt.head,)
    unreachable = _git(run, wt.path, 'rev-list', '--stdin', '--not', '--branches', '--tags',
                       '--remotes', *keep, data=reflog)
    if unreachable.stdout:
        raise Hold('reflog-only-commits', 'Worktree has reflog-only commits.', ', '.join(_line(unreachable).splitlines()))


def _protected_name(name):
    if name.lower().startswith('.env'):
        return 'Protected .env file'
    dot = name.rfind('.')
    if name in PROTECTED_DIRS or name in PROTECTED_FILES or (dot > 0 and name[dot:] in PROTECTED_SUFFIXES):
        return 'Protected data'
    return ''


def _archive_entries(run, path):
    files = set()
    for name in _records(_git(run, path, 'ls-files', '--others', '--ignored', '--exclude-standard', '-z').stdout):
        parts = [part for part in name.split('/') if part and part != '.']
        if name.startswith('/') or '..' in parts or not parts:
            raise ReadError('Git returned an invalid ignored file path.')
        rel = '/'.join(parts)
        if NOTES.intersection(parts):
            files.add(rel)
            continue
        candidate = rel
        while candidate and not REBUILD.search(candidate):
            candidate = candidate.rpartition('/')[0]
        if not candidate:
            files.add(rel)
    return files


def _inventory(root, tracked, evidence, nested, cached):
    """Check protected contents and count blocks in one walk, without following links."""
    root = os.path.abspath(root)
    root_prefix_length = len(root.rstrip('/')) + 1
    nested = {os.fspath(path) for path in nested}
    parents = set()
    for rel in tracked:
        parent = rel.rpartition('/')[0]
        while parent and parent not in parents:
            parents.add(parent)
            parent = parent.rpartition('/')[0]
    sizes = cached if cached is not None else dict.fromkeys(SIZE_KEYS, 0)
    deadline = time.monotonic() + SIZE_TIMEOUT
    folder_rules = {'': ('', False)}

    def check_time():
        if time.monotonic() >= deadline:
            raise Hold('protected-data', 'Could not finish checking protected data.',
                       f'Size unknown: the scan exceeded {SIZE_TIMEOUT} seconds.')

    def fail(exc):
        raise exc

    for folder, dirs, files, fd in os.fwalk(root, onerror=fail, follow_symlinks=False):
        check_time()
        folder_rel = folder[root_prefix_length:]
        inherited, dependency = folder_rules.pop(folder_rel)
        if not folder_rel and cached is None:
            sizes['other'] += os.fstat(fd).st_blocks * 512
        if nested:
            dirs[:] = [name for name in dirs if os.path.join(folder, name) not in nested]
        prefix = folder_rel + '/' if folder_rel else ''
        for name in (*dirs, *files):
            check_time()
            rel = prefix + name
            info = os.lstat(name, dir_fd=fd)
            is_dir = stat.S_ISDIR(info.st_mode)
            if name == '.git' and (rel != '.git' or not stat.S_ISREG(info.st_mode)):
                raise Hold('protected-data', 'Nested Git repository.', rel)
            if dependency:
                in_deps = True
                reason = ''
                if name.lower().startswith('.env'):
                    raise Hold('protected-data', 'Protected .env file.', rel)
            else:
                tracked_dir = is_dir and rel in parents
                in_deps = is_dir and name in DEP_DIRS and rel not in tracked and not tracked_dir
                reason = _protected_name(name) or inherited
                if reason and rel not in tracked and not tracked_dir:
                    raise Hold('protected-data', reason + '.', rel)
            if cached is None:
                category = 'evidence' if rel in evidence else 'deps' if in_deps else 'other'
                sizes[category] += info.st_blocks * 512
            if is_dir:
                folder_rules[rel] = (reason, in_deps)
    if folder_rules:
        raise ReadError('A folder changed during the scan.')
    return sizes


def _gitdir(run, common, wt):
    actual = Path(_line(_git(run, wt.path, 'rev-parse', '--absolute-git-dir')))
    if actual.parent != common / 'worktrees' or actual.resolve(strict=True) != actual:
        raise ReadError('Worktree Git directory is outside its registered location.')
    top = Path(_line(_git(run, wt.path, 'rev-parse', '--show-toplevel')))
    head = _line(_git(run, wt.path, 'rev-parse', '--verify', 'HEAD'))
    branch = _line(_git(run, wt.path, 'symbolic-ref', '-q', 'HEAD', ok=(0, 1))).removeprefix('refs/heads/')
    if top != wt.path or not OID.fullmatch(head) or (head, branch) != (wt.head, wt.branch):
        raise ReadError('Worktree registration or HEAD changed during the scan.')
    return actual


def _mtime(file):
    try:
        return file.stat().st_mtime_ns
    except FileNotFoundError:
        return None


def _idle_hours(gitdir, index_mtime, now):
    timestamps = [(gitdir / 'HEAD').stat().st_mtime_ns, _mtime(gitdir / 'logs/HEAD'), index_mtime]
    return (now - max(value for value in timestamps if value is not None) / 1e9) / 3600


def _remote_refs(run, path, head):
    return _line(_git(run, path, 'branch', '-r', '--contains', head, '--format=%(refname)'))


def _matching_target(run, wt, targets):
    for ref in targets:
        result = _git(run, wt.path, 'merge-base', '--is-ancestor', wt.head, ref, ok=(0, 1))
        if result.returncode == 0:
            return ref
    return ''


def _github_repo(url):
    if url.startswith('git@github.com:'):
        repo = url.split(':', 1)[1]
    else:
        parsed = urlsplit(url)
        if parsed.hostname != 'github.com' or parsed.scheme not in ('https', 'http', 'ssh', 'git'):
            return None
        repo = parsed.path.strip('/')
    repo = repo.removesuffix('.git')
    return repo if re.fullmatch(r'[\w.-]+/[\w.-]+', repo, flags=re.ASCII) else None


def _repo_delivery(run, main, config):
    names = _line(_git(run, main, 'remote')).splitlines()
    configured = config['repos'].get(str(main.resolve()), {}).get('target')
    if configured is None and names:
        default = _line(_git(run, main, 'symbolic-ref', '-q', 'refs/remotes/origin/HEAD', ok=(0, 1)))
        choices = ([default] if default.startswith('refs/remotes/') else []) + [
            'refs/remotes/origin/' + name for name in ('dev', 'develop', 'main', 'master')]
    else:
        choices = [configured] if isinstance(configured, str) else configured or []
    targets = []
    for name in dict.fromkeys(choices):
        # A short name can name a local branch or a remote-tracking branch.
        refs = (name,) if name.startswith(REF_PREFIXES) else ('refs/heads/' + name, 'refs/remotes/' + name)
        for ref in refs:
            if not names and ref.startswith('refs/remotes/'):
                continue
            if _git(run, main, 'show-ref', '--verify', '--quiet', ref, ok=(0, 1)).returncode == 0:
                targets.append(ref)
                break
    remotes = {}
    for name in names:
        remotes[name] = _line(_git(run, main, 'config', '--get', f'remote.{name}.url', ok=(0, 1)))
    return tuple(dict.fromkeys(targets)), remotes


def _short_ref(ref):
    return ref.split('/', 2)[2]


def _pr_base(ref, remotes):
    branch = _short_ref(ref)
    if ref.startswith('refs/remotes/'):
        # Remote names and branch names can both contain slashes.
        remote = max((name for name in remotes if branch.startswith(name + '/')), key=len, default='')
        return branch[len(remote) + 1:] if remote else branch.partition('/')[2]
    return branch


def _merged_pr(run, main, wt, remotes, targets):
    bases = {_pr_base(ref, remotes) for ref in targets}
    errors = []
    for slug in sorted({repo for url in remotes.values() if (repo := _github_repo(url))}):
        env = {**_env(), 'GH_PROMPT_DISABLED': '1', 'GH_NO_UPDATE_NOTIFIER': '1',
               'GH_NO_EXTENSION_UPDATE_NOTIFIER': '1', 'GH_REPO': f'github.com/{slug}', 'NO_COLOR': '1'}
        try:
            result = run(['gh', 'pr', 'list', '--state', 'merged', '--head', wt.branch,
                          '--json', 'number,headRefOid,mergedAt,baseRefName'],
                         cwd=main, capture_output=True, timeout=GH_TIMEOUT, env=env)
            if result.returncode:
                raise ReadError(f'gh exited with status {result.returncode}.')
            prs = json.loads(result.stdout)
            if not isinstance(prs, list) or any(
                not isinstance(pr, dict) or not isinstance(pr.get('headRefOid'), str)
                or not _valid_string(pr.get('baseRefName'))
                or type(pr.get('number')) is not int or pr['number'] <= 0 or not pr.get('mergedAt')
                for pr in prs
            ):
                raise ReadError('gh returned incomplete pull request data.')
            for pr in prs:
                if pr['headRefOid'] == wt.head and pr['baseRefName'] in bases:
                    return f'PR #{pr["number"]} merged'
        except (OSError, subprocess.SubprocessError, ReadError, ValueError) as exc:
            errors.append(str(exc))
    if errors:
        raise Hold('squash-unverified', 'Could not check merged GitHub pull requests.', ' | '.join(errors))
    return ''


def _classify(run, main, common, wt, row, config, delivery, activity, mounts, excludes, nested, previous, now):
    check = 'path'
    try:
        if wt.locked:
            raise Hold('locked', 'Worktree is locked.')
        if wt.prunable:
            raise Hold('prunable', 'Git marks this worktree as prunable.')
        if isinstance(mounts, ReadError):
            raise mounts
        _check_path(wt.path, mounts, excludes)
        activity.check(wt.path)
        if wt.branch in config['protected_branches']:
            raise Hold('protected-branch', 'Branch is protected.')
        if nested:
            raise Hold('has-nested-worktree', 'Worktree contains another registered checkout.')
        gitdir = _gitdir(run, common, wt)
        for marker in OPERATION_MARKERS:
            if os.path.lexists(gitdir / marker):
                raise Hold('in-progress', 'A Git operation is in progress.', marker)
        check = 'index-flags'
        tracked = _index(run, wt.path)
        check = 'filter'
        _check_status(run, wt.path, tracked)
        check = 'reflog-only-commits'
        _check_reflog(run, wt)

        if not wt.branch:
            check = 'detached'
            if not _remote_refs(run, wt.path, wt.head):
                if isinstance(delivery, ReadError):
                    raise delivery
                targets, _ = delivery
                if not _matching_target(run, wt, targets):
                    raise Hold('detached', 'Detached HEAD is outside the target and remote branches.')
            row.update(bucket='build-checkout', reason='Detached HEAD is on a target or remote branch.')
        else:
            check = 'unknown-start'
            history = _line(_git(run, wt.path, 'log', '-g', '--format=%H', 'refs/heads/' + wt.branch)).splitlines()
            if not history:
                raise Hold('unknown-start', 'Branch has no creation reflog.')
            if wt.head == history[-1]:
                check = 'unpushed'
                if isinstance(delivery, ReadError):
                    raise delivery
                targets, remotes = delivery
                if not ((remotes and _remote_refs(run, wt.path, wt.head)) or _matching_target(run, wt, targets)):
                    raise Hold('unpushed', 'HEAD has no confirmed push and is outside the delivery targets.')
                row.update(bucket='no-work-yet', reason='HEAD is still at the branch creation point.')
            else:
                check = 'not-delivered'
                if isinstance(delivery, ReadError):
                    raise delivery
                targets, remotes = delivery
                if not (remotes or targets):
                    raise Hold('no-remote-rule', 'Repo has no remote or configured target branch.')
                target = _matching_target(run, wt, targets)
                pr = '' if target or not targets else _merged_pr(run, main, wt, remotes, targets)
                if not target and not pr:
                    raise Hold('not-delivered', 'HEAD is outside the delivery targets and no merged PR matched it.')
                row['delivered_by'] = pr or f'merged into {_short_ref(target)}'
                check = 'unpushed'
                if remotes and not (pr or target.startswith('refs/remotes/') or _remote_refs(run, wt.path, wt.head)):
                    raise Hold('unpushed', 'HEAD is outside all remote-tracking branches.')
                row.update(bucket='ready', reason='Worktree passed all release checks.')
        check = 'grace'
        index_mtime = _mtime(gitdir / 'index')
        idle = _idle_hours(gitdir, index_mtime, now)
        row['idle_hours'] = round(idle, 2)
        left = config['grace_hours'] - idle
        if left > 0:
            bucket = row['bucket']
            detail = f'{left:.2f} hours left.' if bucket == 'ready' else f'{bucket} in {left:.2f} hours.'
            row.update(bucket='held:grace', reason='Worktree is still in its grace period.', detail=detail)
        check = 'protected-data'
        cache_key = (str(wt.path), wt.head, index_mtime)
        evidence = _archive_entries(run, wt.path)
        sizes = _inventory(wt.path, {os.fsdecode(name) for name in tracked}, evidence, nested,
                           previous.get(cache_key))
        row.update(sizes=sizes, evidence_files=sorted(evidence), index_mtime_ns=index_mtime)
    except Hold as exc:
        row.update(bucket=exc.bucket, reason=exc.reason, detail=exc.detail)
    except (OSError, ReadError, ValueError, RuntimeError) as exc:
        row.update(bucket='held:' + check, reason=f'Could not verify {check.replace("-", " ")}.', detail=str(exc))
    return row


def _cached_sizes(previous):
    cache = {}
    if not isinstance(previous, dict) or previous.get('version') != VERSION:
        return cache
    try:
        for repo in previous['repos']:
            for row in repo['worktrees']:
                sizes = row['sizes']
                index_mtime = row.get('index_mtime_ns')
                if (isinstance(row['path'], str) and isinstance(row['head'], str)
                        and (index_mtime is None or type(index_mtime) is int)
                        and isinstance(sizes, dict) and set(sizes) == set(SIZE_KEYS)
                        and all(type(value) is int and value >= 0 for value in sizes.values())):
                    cache[row['path'], row['head'], index_mtime] = sizes
    except (KeyError, TypeError, AttributeError):
        pass  # A cache is optional. Ignore incomplete entries.
    return cache


def _display_remote(remotes):
    url = remotes.get('origin') or next((value for value in remotes.values() if value), '')
    return re.sub(r'(?<=://)[^/@\s]+@', '', url) or None


def scan(*, run=subprocess.run, activity=None, now=None, previous=None, progress=None):
    """Build a report in memory. All Git and activity checks only read."""
    config, errors = read_config()
    now = time.time() if now is None else now
    activity = Activity.read(run) if activity is None else activity
    warnings = list(activity.errors)
    seeds = set(activity.seeds) | {Path(value) for value in (*config['roots'], *config['repos'])}
    seeds.add(projects.root())
    try:
        seeds.update(_absolute(project['folder']) for project in work_items.registry()['projects']
                     if _valid_string(project.get('folder')))
    except (OSError, ValueError, RuntimeError) as exc:
        warnings.append(f'Cannot read work project folders: {exc}')
    repos = _discover(run, seeds, warnings)
    registered = {wt.path for worktrees in repos.values() for wt in worktrees}
    excludes = set()
    for value in config['exclude_paths']:
        path = Path(value)
        excludes.add(path)
        try:
            excludes.add(path.resolve())
        except (OSError, RuntimeError) as exc:
            warnings.append(f'Cannot resolve excluded path {path}: {exc}')
    try:
        mounts = _mounts()
    except (OSError, ValueError, IndexError) as exc:
        mounts = ReadError(f'Cannot read mount paths: {exc}')
    previous_sizes = _cached_sizes(previous)
    report = dict(version=VERSION, at=now, user=getpass.getuser(), config=config, config_errors=errors,
                  warnings=warnings, repos=[], totals=dict(buckets={}, retained=0, active=0))
    for common, worktrees in sorted(repos.items()):
        main = worktrees[0].path
        if progress is not None:
            progress(main, len(worktrees) - 1)
        repo = dict(main=str(main), common=str(common), remote=None, targets=[], worktrees=[])
        report['repos'].append(repo)
        try:
            delivery = _repo_delivery(run, main, config)
            targets, remotes = delivery
            repo.update(remote=_display_remote(remotes), targets=[_short_ref(ref) for ref in targets])
        except (OSError, ReadError, ValueError, RuntimeError) as exc:
            delivery = ReadError(str(exc))
            warnings.append(f'Cannot read delivery settings for {main}: {exc}')
        for wt in sorted(worktrees[1:], key=lambda wt: wt.path):
            nested = {child for child in registered if wt.path in child.parents}
            row = dict(path=str(wt.path), branch=wt.branch, head=wt.head, bucket='', reason='', detail='',
                       delivered_by='', idle_hours=None, sizes=None, evidence_files=[],
                       nested_children=sorted(map(str, nested)))
            _classify(run, main, common, wt, row, config, delivery, activity, mounts, excludes, nested, previous_sizes, now)
            repo['worktrees'].append(row)
            totals = report['totals']
            total = totals['buckets'].setdefault(row['bucket'], {'count': 0, 'bytes': 0})
            total['count'] += 1
            total['bytes'] += sum((row['sizes'] or {}).values())
            totals['retained'] += 1
            totals['active'] += row['bucket'] == 'held:in-use'
    return report


def _display(value):
    home = str(paths.HOME)
    value = re.sub(re.escape(home) + r'(?=/|$|[\s:])', '~', str(value))
    return value.replace('\\', '\\\\').replace('|', r'\|').replace('\r', r'\r').replace('\n', r'\n')


def summary(report):
    config, totals = report['config'], report['totals']
    return [
        f'retained {totals["retained"]} of cap {config["cap_retained"]}',
        f'active {totals["active"]} of cap {config["cap_active"]}',
        *(f'{bucket}: {total["count"]}' for bucket, total in sorted(totals['buckets'].items())),
    ]


def render(report):
    groups = {}
    for repo in report['repos']:
        for row in repo['worktrees']:
            groups.setdefault(row['bucket'], []).append(row)
    lines = ['# Worktree release report', '', *summary(report)[:2], '',
             '| Bucket | Count | GB measured |', '| --- | ---: | ---: |']
    for name, total in sorted(report['totals']['buckets'].items()):
        measured = any(row['sizes'] is not None for row in groups.get(name, ()))
        gb = f'{total["bytes"] / 1e9:.3f}' if measured else 'not measured'
        lines.append(f'| {name} | {total["count"]} | {gb} |')
    if not report['totals']['retained']:
        lines.extend(('', 'No linked worktrees found.'))
    for bucket in sorted(groups, key=lambda name: (name != 'ready', name.startswith('held:'), name)):
        lines.extend(('', f'## {bucket}', '', '| Path | Branch | ' + ('Delivered by' if bucket == 'ready' else 'Reason') + ' | GB |',
                      '| --- | --- | --- | ---: |'))
        for row in sorted(groups[bucket], key=lambda row: (row['reason'], row['path'])):
            facts = [row['delivered_by']] if bucket == 'ready' else [row['reason'], row['detail'], *row['nested_children']]
            shown = ' '.join(_display(value) for value in facts if value)
            gb = f'{sum(row["sizes"].values()) / 1e9:.3f}' if row['sizes'] is not None else (
                'size unknown' if bucket in SIZED or 'Size unknown' in row['detail'] else '')
            lines.append(f'| {_display(row["path"])} | {_display(row["branch"] or "(detached)")} | {shown} | {gb} |')
    lines.extend(('', '## Warnings', ''))
    lines.extend(f'- {_display(value)}' for value in [*report['config_errors'], *report['warnings']] or ['None.'])
    return '\n'.join(lines) + '\n'


def report_dir():
    return paths.CACHE / 'worktree-release'


def _load(out):
    try:
        report = _read_json(out / 'report.json')
    except (OSError, ValueError, RecursionError):
        return {}
    return report if isinstance(report, dict) and report.get('version') == VERSION else {}


def _safe_output(out, run):
    # CLI --out and custom cache paths must not bypass the read-only boundary.
    # Recheck every ancestor, since a nested repo or Git metadata can hide an outer checkout.
    out = out.expanduser().resolve()
    for parent in (out, *out.parents):
        try:
            mode = parent.stat().st_mode
        except (FileNotFoundError, NotADirectoryError):
            continue
        if not stat.S_ISDIR(mode):
            raise ReadError(f'Report output is not a folder: {parent}')
        location = _git_location(run, parent)
        if location and any(location[:3]):
            raise ReadError(f'Report output is inside a repository: {parent}')
    return out


def _save(out, report):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(out.anchor, flags)
    try:
        for component in out.parts[1:]:
            try:
                os.mkdir(component, mode=0o700, dir_fd=directory)
            except FileExistsError:
                pass
            child = os.open(component, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        # Publish JSON last. Its time is the marker that both reports were written.
        for name, content in (('report.md', render(report)), ('report.json', json.dumps(report, indent=2) + '\n')):
            temporary = f'.{name}.{secrets.token_hex(8)}.tmp'
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8', errors='backslashreplace') as stream:
                    stream.write(content)
                os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
            except BaseException:
                os.unlink(temporary, dir_fd=directory)
                raise
    finally:
        os.close(directory)


def write_report(out=None, *, run=subprocess.run, now=None, progress=None):
    """Scan now, then publish the two reports outside Git repositories."""
    default = out is None
    out = _safe_output(report_dir() if default else Path(out), run)
    if default and out != paths.CACHE.resolve() / 'worktree-release':
        raise ReadError('The worktree release report folder redirects outside its cache location.')
    report = scan(run=run, now=now, previous=_load(out), progress=progress)
    _save(_safe_output(out, run), report)
    return report


class Reporter:
    """Run at most once per period, on a separate daemon thread."""

    def __init__(self, clock=time.time, period=PERIOD):
        self.clock, self.period = clock, period
        self.lock = threading.Lock()
        self.thread = None
        self.last = None
        self.tried = None
        self.busy = False

    def observe(self, run=subprocess.run, wait=False):
        with self.lock:
            dates = [date for date in (self.last, self.tried) if date is not None]
            now = self.clock()
            if self.busy or (dates and now - max(dates) < self.period):
                return False
            worker = threading.Thread(target=self._work, args=(run, now), daemon=True)
            self.thread, self.tried, self.busy = worker, now, True
            try:
                worker.start()
            except Exception as exc:  # The monitor must survive a failed thread start.
                self.busy = False
                print(f'worktree release report failed: {exc!r}', flush=True)
                return False
        if wait:
            worker.join()
        return True

    def _work(self, run, now):
        try:
            if self.last is None:
                saved = _load(report_dir()).get('at')
                if type(saved) in (int, float) and math.isfinite(saved) and 0 <= now - saved < self.period:
                    self.last, self.tried = saved, None
                    return
            write_report(run=run, now=now)
            self.last = now
        except Exception as exc:  # A failed scan is tried again in the next period.
            print(f'worktree release report failed: {exc!r}', flush=True)
        finally:
            with self.lock:
                self.busy = False

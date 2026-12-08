"""Suite-wide home and store roots, including for test subprocesses."""
import atexit
import os
from pathlib import Path
import stat
import sys
import tempfile


_store = None
# Files in the account home that a test must never change. Agent and package installers write here (B1202).
GUARDED_DIRS = ('.local/bin',)
GUARDED_FILES = ('.bashrc', '.bash_profile', '.profile', '.zshrc', '.zprofile', '.zshenv', '.gitconfig')
READ_LIMIT = 1 << 20


def account_home():
    """The home of the account from the password database: HOME may already point at a test folder."""
    try:
        import pwd
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError):
        return None


def snapshot(home):
    """(kind, link target or size and mtime) for each guarded path in home. Only regular files are read later."""
    paths = [home / name for name in GUARDED_FILES]
    for folder in GUARDED_DIRS:
        try:
            paths += [entry for entry in (home / folder).iterdir()]
        except OSError:
            pass
    state = {}
    for path in paths:
        try:
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                state[path] = ('link', os.readlink(path))
            elif stat.S_ISREG(info.st_mode):
                state[path] = ('file', (info.st_size, info.st_mtime_ns))
            else:
                state[path] = ('other', stat.S_IFMT(info.st_mode))
        except OSError:
            continue
    return state


def _names_root(path, state, root):
    if state[0] == 'link':
        return root in state[1]
    if state[0] != 'file':
        return False  # A pipe or device would block the read.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0))
    except OSError:
        return False
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            return False
        return os.fsencode(root) in stream.read(READ_LIMIT)


def _agent_update(path, state, home, root):
    """A launcher link that moved to another folder of the account home, as a live Claude update does."""
    if state[0] != 'link' or path.parent != home / '.local/bin' or root in state[1]:
        return False
    target = Path(os.path.normpath(path.parent / state[1]))
    return target.is_relative_to(home) and not target.is_relative_to(home / '.local/bin')


def leaks(before, after, root, home):
    """Guarded paths that changed: any change to a shell rc file or .gitconfig, and any change in ~/.local/bin
    except a launcher link that moved to another folder of the account home, as a live Claude update does."""
    found = []
    for path in sorted(set(before) | set(after)):
        old, new = before.get(path), after.get(path)
        if old != new and not (new is not None and _agent_update(path, new, home, root)):
            found.append(path)
    return found


def report(found, before, after):
    """No automatic repair: Linux cannot replace a link only while it still points at the leaked target, so a
    repair could overwrite a healthy update. The message gives the command instead."""
    lines = []
    for path in found:
        old, new = before.get(path), after.get(path)
        now = 'removed' if new is None else (f'-> {new[1]}' if new[0] == 'link' else 'changed')
        fix = (f'   fix: ln -sfn {old[1]} {path}' if old and old[0] == 'link'
               else f'   fix: rm {path}' if old is None and new and new[0] == 'link' else '   fix: check it by hand')
        lines.append(f'{path} {now}\n  {fix}')
    return ('A test changed the account home. Use only the test HOME (B1202):\n  ' + '\n  '.join(lines))


_failed = set()  # (path, state) that a test already failed for, so the suite check does not repeat it


def _check(before, home, root, skip_failed=False):
    after = snapshot(home)
    found = [path for path in leaks(before, after, root, home)
             if not (skip_failed and (path, after.get(path)) in _failed)]
    _failed.update((path, after.get(path)) for path in found)
    return report(found, before, after) if found else None


def guarded(run, home, root):
    """TestCase.run that fails the test when it leaves root in a guarded file of home."""
    def guarded_run(self, result=None):
        before = snapshot(home)
        result = run(self, result)
        message = _check(before, home, root)
        if message and result is not None:
            result.addFailure(self, (AssertionError, AssertionError(message), None))
        return result
    return guarded_run


def guarded_suite(run, home, root):
    """The outermost TestSuite.run fails the run for a write from setUpClass, tearDownClass or a module hook."""
    depth = [0]

    def guarded_suite_run(self, result, debug=False):
        depth[0] += 1
        before = snapshot(home) if depth[0] == 1 else None
        try:
            return run(self, result, debug)
        finally:
            depth[0] -= 1
            if before is not None and (message := _check(before, home, root, skip_failed=True)):
                import unittest.suite
                result.addError(unittest.suite._ErrorHolder('B1202 account home guard'),
                                (AssertionError, AssertionError(message), None))
    return guarded_suite_run


# (account home, test root) for the write hook. A test may patch it to check the hook on a fake home.
_write_guard = None
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
# Audit event: indexes of (path, dir_fd) argument pairs that the event writes.
_WRITE_EVENTS = {
    'os.rename': ((1, 3), (0, 2)), 'os.link': ((1, 3),), 'os.symlink': ((1, 2),),
    'os.remove': ((0, 1),), 'os.rmdir': ((0, 1),), 'os.mkdir': ((0, 2),), 'os.chmod': ((0, 2),),
    'os.chown': ((0, 3),), 'os.utime': ((0, 3),), 'os.truncate': ((0, None),),
    'shutil.copyfile': ((1, None),), 'shutil.copytree': ((1, None),), 'shutil.move': ((1, None), (0, None)),
    'shutil.rmtree': ((0, 1),),
}


# Events that write through a final symlink to its target. The others act on the link itself.
_FOLLOWS = {'open', 'os.open', 'os.chmod', 'os.chown', 'os.utime', 'os.truncate', 'shutil.copyfile'}


def _resolve(path, dir_fd, follow):
    """The path that the kernel writes: the full path resolved when the call follows a final link, else the
    parent resolved plus the name. A literal ~ stays: the kernel does not expand it, so open('~/x') writes ./~/x.
    """
    if isinstance(path, int) or path is None:
        return None
    path = os.fsdecode(path)
    if not os.path.isabs(path):
        base = os.readlink(f'/proc/self/fd/{dir_fd}') if isinstance(dir_fd, int) else os.getcwd()
        path = os.path.join(base, path)
    parent, name = os.path.split(path.rstrip(os.sep) or os.sep)
    if follow or name in ('', '.', '..'):
        return os.path.realpath(path)
    return os.path.join(os.path.realpath(parent), name)  # the raw parent: a link before .. resolves first


def _outside(home, root, path, dir_fd=None, follow=True):
    spelling = _resolve(path, dir_fd, follow)
    if spelling and (spelling == home or spelling.startswith(home + os.sep)) and not (
            spelling == root or spelling.startswith(root + os.sep)):
        return spelling
    return None


def _write_hook(event, args):
    """Refuse a write by this process into the account home outside the test root (B1202)."""
    if _write_guard is None:
        return
    if event == 'open':
        path, mode, flags = args
        if mode is None and not isinstance(path, int) and not os.path.isabs(path):
            return  # os.open: the event leaves out dir_fd, so _guarded_os_open checks a relative name
        writes = any(c in mode for c in 'wax+') if isinstance(mode, str) else bool((flags or 0) & _WRITE_FLAGS)
        pairs = ((path, None),) if writes else ()
    elif event in _WRITE_EVENTS:
        pairs = tuple((args[i], args[j] if j is not None and j < len(args) else None) for i, j in _WRITE_EVENTS[event])
    else:
        return
    home, root = _write_guard
    for path, dir_fd in pairs:
        try:
            hit = _outside(home, root, path, dir_fd, event in _FOLLOWS)
        except (OSError, TypeError, ValueError):
            continue
        if hit:
            raise PermissionError(f'B1202: a test wrote outside its temp folder ({event} {hit}). Use the test HOME.')


_os_open = os.open


def _guarded_os_open(path, flags, mode=0o777, *, dir_fd=None):
    """os.open with the relative-name check that the audit event cannot make: it does not pass dir_fd."""
    if _write_guard is not None and flags & _WRITE_FLAGS:
        _write_hook('os.open', (path, dir_fd))
    return _os_open(path, flags, mode, dir_fd=dir_fd)


_WRITE_EVENTS['os.open'] = ((0, 1),)


def guard(home, root):
    """Keep tests out of the account home (B1202).

    - Writes by this process: an audit hook refuses each write into the account home outside root.
    - Writes by child processes: each test, each top-level suite and the exit of a script compare a snapshot of
      ~/.local/bin, the shell rc files and .gitconfig.

    Limit: a child process that writes elsewhere in the home (~/.config, ~/.cache) is not caught. Live jobs such
    as Claude sessions and QA logs write there during a run, so a snapshot of them would fail tests at random.
    Catching those writes needs a sandbox such as bubblewrap (B1217).
    """
    global _write_guard
    import unittest
    _write_guard = (os.path.realpath(home), os.path.realpath(root))
    sys.addaudithook(_write_hook)
    os.open = _guarded_os_open
    start = snapshot(home)

    def at_exit():
        if message := _check(start, home, root, skip_failed=True):
            print(message, file=sys.stderr)

    unittest.TestCase.run = guarded(unittest.TestCase.run, home, root)
    unittest.TestSuite.run = guarded_suite(unittest.TestSuite.run, home, root)
    atexit.register(at_exit)


def isolate():
    global _store
    if _store is not None:
        return
    _store = tempfile.TemporaryDirectory(prefix='tether-unittest-', dir='/tmp')
    root = Path(_store.name)
    home = root / 'home'
    account = account_home()
    tmp = root / 'tmp'
    tmp.mkdir()
    os.environ.update(HOME=str(home), USERPROFILE=str(home),
                      TMPDIR=str(tmp), TEMP=str(tmp), TMP=str(tmp),
                      GIT_CONFIG_GLOBAL=os.devnull, TETHER_TEST_NO_CCSWAP='1',
                      # The fixture host names that tests send; evil.test stays out (B1066 Host check).
                      MOBILE_TMUX_ALLOWED_HOSTS='phone.test,tether.test,share.test,fixture.test,test.example,fixture,local,x')
    tempfile.tempdir = None
    # The XDG folders follow HOME. A child given another HOME (a live probe with the real one) must not keep
    # the test data folder: Claude Code then links the real ~/.local/bin/claude into it (B1202).
    for kind in ('CONFIG', 'CACHE', 'DATA', 'STATE'):
        os.environ.pop(f'XDG_{kind}_HOME', None)
    for key, folder in (
        ('MOBILE_TMUX_HOME', 'home'),
        ('MOBILE_TMUX_CACHE', 'cache'),
        ('MOBILE_TMUX_CONFIG', 'config'),
        ('TETHER_PARSERS', 'parsers'),
        ('TETHER_HOME', 'tether'),
    ):
        location = root / folder
        location.mkdir()
        os.environ[key] = str(location)
    # Use defaults under the isolated roots. Individual tests can still override them.
    for key in ('TETHER_SHARE', 'TETHER_ATTENTION', 'TETHER_ASK_RESERVATIONS',
                'TETHER_URGENT_CALLS', 'TETHER_URGENT_CALL_SETTINGS', 'TETHER_CALL_PIN',
                'TETHER_LAYOUTS', 'TETHER_COMMIT_GATE_LOG',
                'TETHER_BACKGROUNDS', 'TETHER_REMINDERS', 'TETHER_TASK_SOURCES', 'MOBILE_TMUX_CODEX_HOOKS', 'CODEX_HOME',
                'TETHER_ACTIVITY', 'TETHER_INSTALL_STATE', 'TETHER_OFFICE_CONFIG', 'TETHER_DEPLOYED',
                'TETHER_FRIDAY_MODELS', 'TETHER_FRIDAY_NOTES', 'TETHER_FRIDAY_DRAFTS', 'TETHER_FRIDAY_THINK', 'TETHER_FRIDAY_ASK', 'TETHER_SUBAGENTS_INDEX',
                'MOBILE_TMUX_FILES_ROOT', 'TMUX_CHAT_DIST'):
        os.environ.pop(key, None)
    if account is not None and not str(root).startswith(str(account) + os.sep):
        guard(account, str(root))

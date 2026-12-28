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
# What claude_acp.env() adds for a direct Claude tab. A suite run from one inherits it, and TETHER_CLAUDE_DIRECT
# turns the ask_bridge hook off, so those tests failed there and passed in a terminal tab (B1936).
DIRECT_TAB_ENV = ('TETHER_CLAUDE_DIRECT', 'CLAUDE_AGENT_ACP_PROTOCOL', 'CLAUDE_CODE_EXECUTABLE')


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
    """Guarded paths that a test changed.

    Shell rc files and .gitconfig: any change. ~/.local/bin: a link that leaves the account home or names root,
    and a file that names root. A link to another folder of the account home and other file changes in
    ~/.local/bin may come from a live agent update during the run, so they pass.
    """
    found = []
    for path in sorted(set(before) | set(after)):
        old, new = before.get(path), after.get(path)
        if old == new:
            continue
        if path.parent == home:
            found.append(path)
        elif new is None or _agent_update(path, new, home, root):
            continue
        elif new[0] == 'link' or _names_root(path, new, root):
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


def guard(home, root):
    """Check each test and each top-level suite, and once more at exit for scripts that import unittest_isolated."""
    import unittest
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
    # A tmux call that a test does not mock must not reach the user's tmux server. A test that deleted its stub
    # tmux ran window_size.py uninstall on the real one and wiped every tab's size (B1752). tmux reads TMUX first.
    os.environ.pop('TMUX', None)
    os.environ.pop('TMUX_PANE', None)  # audit.record would ask the mocked tmux about the user's own tab (B1877).
    for key in DIRECT_TAB_ENV:
        os.environ.pop(key, None)
    (root / 'tmux').mkdir(mode=0o700)
    os.environ['TMUX_TMPDIR'] = str(root / 'tmux')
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
    for key in ('TETHER_SHARE', 'TETHER_ATTENTION', 'TETHER_ASK_RESERVATIONS', 'TETHER_ENTERED_SENDS',
                'TETHER_URGENT_CALLS', 'TETHER_URGENT_CALL_SETTINGS', 'TETHER_CALL_PIN',
                'TETHER_LAYOUTS', 'TETHER_COMMIT_GATE_LOG',
                'TETHER_BACKGROUNDS', 'TETHER_REMINDERS', 'TETHER_TASK_SOURCES', 'MOBILE_TMUX_CODEX_HOOKS', 'CODEX_HOME',
                'TETHER_AGY_HOOKS', 'TETHER_AGY_VERTEX_HOME',
                'TETHER_ACTIVITY', 'TETHER_INSTALL_STATE', 'TETHER_OFFICE_CONFIG', 'TETHER_DEPLOYED',
                'TETHER_FRIDAY_MODELS', 'TETHER_FRIDAY_NOTES', 'TETHER_FRIDAY_DRAFTS', 'TETHER_FRIDAY_THINK', 'TETHER_FRIDAY_ASK', 'TETHER_SUBAGENTS_INDEX',
                'TETHER_AGY_VERTEX_HOME', 'TETHER_FRIDAY_ENV',
                'MOBILE_TMUX_FILES_ROOT', 'TMUX_CHAT_DIST'):
        os.environ.pop(key, None)
    # codex_models must not start the real Codex on PATH: tests read models_cache.json as it is, or mock the run.
    os.environ['TETHER_CODEX_BIN'] = str(root / 'no-codex')
    if account is not None and not str(root).startswith(str(account) + os.sep):
        guard(account, str(root))

"""Private tmux servers and checks for their test lifecycle."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import ast
import contextlib
import ctypes
import errno
from collections import defaultdict
from io import StringIO
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import paths
import procinfo

HERE = os.path.dirname(os.path.abspath(__file__))


def _tmux_env(env=None):
    result = {**(os.environ if env is None else env)}
    result.pop('TMUX', None)
    result.pop('TMUX_PANE', None)
    return result


class PrivateTmux:
    def __init__(self, folder, env=None):
        self.folder = os.fspath(folder)
        self.socket = os.path.join(self.folder, 'tmux.sock')
        # A None value removes the variable. The server keeps the env it starts with.
        merged = {**os.environ, **(env or {}), 'TMUX_TMPDIR': self.folder}
        self.env = _tmux_env({key: value for key, value in merged.items() if value is not None})

    def run(self, argv, **kwargs):
        # Wait until the command ends. A short limit, also one from the product code under test, measures the load of
        # the host. A test for a timeout raises it itself. The module limit in run_tests.py ends a hang.
        kwargs.pop('timeout', None)
        kwargs.setdefault('env', self.env)
        if argv and (argv[0] == paths.TMUX or os.path.basename(argv[0]) == 'tmux'):  # paths.TMUX may be an override
            argv = [argv[0], '-N', '-S', self.socket, '-f', '/dev/null', *argv[1:]]
            kwargs['env'] = _tmux_env(kwargs['env'])
            kwargs['env']['TMUX_TMPDIR'] = self.folder
        return subprocess.run(argv, **kwargs)

    def tmux(self, *args):
        return self.run([paths.TMUX, *args], capture_output=True, text=True, stdin=subprocess.DEVNULL)

    def kill_server(self):
        return _stop_server(self.folder, lambda: set(_snapshot_descendants(self.pid)),
                            lambda: self.tmux('kill-server'))


def private_tmux(case, prefix, env=None):
    # Short paths fit in a Unix socket address.
    tmux = PrivateTmux(tempfile.mkdtemp(prefix=prefix, dir='/tmp'), env)
    tmux.pid = watch_request('start', tmux.folder, env=tmux.env)['pid']
    case.addCleanup(watch_request, 'stop', tmux.folder)
    return tmux


# A detached watcher owns each server as a child. The request pipe closes when the test process exits,
# even if the runner is killed or has not been reaped.
_watch = None
IMPORT_WATCH = ("import sys, types\n"
                "sys.modules['unittest_isolated'] = types.ModuleType('unittest_isolated')\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "import test_tmux_isolation as w\n")
WATCH = IMPORT_WATCH + "w.watch(sys.stdin, sys.stdout)\n"
DETACH = ("import subprocess, sys\n"
          "subprocess.Popen(sys.argv[1:], start_new_session=True)\n")
START_TIMEOUT = 10
TERM_TIMEOUT = 5
PROCESS_EXIT_TIMEOUT = 5


def _close_watch_in_child():
    global _watch
    if _watch is not None:
        for pipe in _watch:
            pipe.close()
        _watch = None


os.register_at_fork(after_in_child=_close_watch_in_child)


def watch_request(op, folder, **fields):
    global _watch
    if _watch is None:
        request_read, request_write = os.pipe()
        reply_read, reply_write = os.pipe()
        with os.fdopen(request_read) as reader, os.fdopen(reply_write, 'w') as writer:
            try:
                # Wait for the middle process. The watcher leaves the runner's process group.
                subprocess.run([sys.executable, '-c', DETACH, sys.executable, '-c', WATCH, HERE],
                               stdin=reader, stdout=writer, timeout=10, check=True)
            except BaseException:
                os.close(request_write)
                os.close(reply_read)
                raise
        _watch = os.fdopen(request_write, 'w'), os.fdopen(reply_read)
    requests, replies = _watch
    requests.write(json.dumps({'op': op, 'folder': os.fspath(folder), **fields}) + '\n')
    requests.flush()
    reply = replies.readline()
    if not reply:
        raise RuntimeError(f'Private tmux watcher exited during {op} {folder}')
    result = json.loads(reply)
    if not result['ok']:
        raise RuntimeError(f'Private tmux watcher could not {op} {folder}: {result["error"]}')
    return result


def _wait_for_server(child, path):
    deadline = time.monotonic() + START_TIMEOUT
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        while (remaining := deadline - time.monotonic()) > 0:
            if child.poll() is not None:
                raise RuntimeError(f'tmux exited before listening (exit {child.returncode})')
            client.settimeout(remaining)
            try:
                client.connect(path)
                return
            except (FileNotFoundError, ConnectionRefusedError):
                time.sleep(min(0.02, remaining))  # Poll for a listener or a child exit.
    raise TimeoutError(f'tmux did not listen on {path}')


_LIBC = ctypes.CDLL(None, use_errno=True)  # Loaded here: the forked tmux child only calls it.


def _adopt_pane_orphans():
    # Keep double-forked pane processes under tmux until shutdown.
    pr_set_child_subreaper = 36
    if _LIBC.prctl(pr_set_child_subreaper, 1, 0, 0, 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _stop_tmux_child(child):
    # Popen only signals this child while it remains unreaped. No socket or process lookup chooses a PID.
    child.terminate()
    try:
        child.wait(timeout=TERM_TIMEOUT)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


# Errors that show a process is gone. Any other error reaches the watcher, which then keeps the folder.
_GONE = (FileNotFoundError, ProcessLookupError)


def _descendants(parents, root):
    children = defaultdict(list)
    for pid, ppid in parents.items():
        children[ppid].append(pid)
    pending, found = list(children[root]), []
    while pending:
        pid = pending.pop()
        found.append(pid)
        pending.extend(children[pid])
    return found


def _snapshot_descendants(parent_pid):
    """(pid, start time) of every process under parent_pid."""
    if procinfo.DARWIN:
        def descendants():
            # Raw ps rows keep the parent link even when a name lookup would fail.
            parents = {pid: row['ppid'] for pid, row in procinfo._darwin_snapshot(fresh=True).items()}
            return _descendants(parents, parent_pid)

        found = []
        for pid in descendants():
            try:
                found.append((pid, procinfo.start_ticks(pid)))
            except _GONE:
                pass
        # ps and sysctl read separately. A reused pid must still belong to this tree.
        current = set(descendants()) if found else set()
        return [(pid, ticks) for pid, ticks in found if pid in current]
    # One stat read per process gives its parent and start time together. No ps: it can time out under load.
    stats = {}
    for pid in procinfo.pids():
        try:
            fields = procinfo.stat_fields(pid)
        except _GONE:
            continue
        stats[pid] = int(fields[1]), fields[19]
    return [(pid, stats[pid][1]) for pid in _descendants({pid: ppid for pid, (ppid, _) in stats.items()}, parent_pid)]


def _raw_environ(pid):
    if procinfo.DARWIN:
        return b'\0'.join(procinfo.environ(pid) or ())
    with open(f'/proc/{pid}/environ', 'rb') as file:
        return file.read()


def _tagged(folder):
    """(pid, start time) of every process of this user with the private tmux folder in its environment."""
    name = os.fsencode(folder)
    directory = b'TMUX_TMPDIR=' + name
    socket_prefix = b'TMUX=' + os.fsencode(os.path.join(folder, 'tmux.sock')) + b','
    uid, own_pid = os.getuid(), os.getpid()
    found = []

    def tagged(pid):
        # Each stop scans every process of the host twice. Split and check only an environment that names the folder.
        env = _raw_environ(pid)
        return name in env and any(entry == directory or entry.startswith(socket_prefix) for entry in env.split(b'\0'))

    if procinfo.DARWIN:
        procinfo._darwin_snapshot(fresh=True)  # A cached table can miss a respawn.
    for pid in procinfo.pids():
        try:
            # macOS refuses another user's environment with EINVAL and has every uid in its table: check the uid first.
            # Linux needs one stat call for each uid, and most processes have no tag: check the tag first.
            if pid == own_pid or procinfo.DARWIN and procinfo.uid(pid) != uid:
                continue
            if not tagged(pid) or procinfo.uid(pid) != uid:
                continue
            # Check the tag again after the start time, so a reused pid cannot pair the old tag with its own start.
            ticks = procinfo.start_ticks(pid)
            if tagged(pid):
                found.append((pid, ticks))
        except (PermissionError, FileNotFoundError, ProcessLookupError):
            continue
    return found


def _signal_process(pid, ticks, sig):
    try:
        if procinfo.DARWIN:
            if procinfo.start_ticks(pid) == ticks:
                os.kill(pid, sig)
        else:
            # Pin the pid before the identity check so reuse cannot redirect the signal.
            fd = os.pidfd_open(pid)
            try:
                if procinfo.start_ticks(pid) == ticks:
                    signal.pidfd_send_signal(fd, sig)
            finally:
                os.close(fd)
    except _GONE:
        pass


def _process_is_alive(pid, ticks):
    try:
        return (procinfo.stat_exists(pid) and procinfo.stat_fields(pid)[0] != 'Z'
                and procinfo.start_ticks(pid) == ticks)
    except (FileNotFoundError, ProcessLookupError):
        return False


def _wait_for_processes(processes):
    deadline = time.monotonic() + PROCESS_EXIT_TIMEOUT
    while alive := [(pid, ticks) for pid, ticks in processes if _process_is_alive(pid, ticks)]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return alive
        processes = alive
        time.sleep(min(.02, remaining))
    return []


def _stop_server(folder, snapshot, stop):
    try:
        processes = snapshot()
        processes.update(_tagged(folder))
    finally:
        result = stop()

    alive = set(_wait_for_processes(processes))
    alive.update(_tagged(folder))
    for _ in range(3):
        if not alive:
            break
        processes.update(alive)  # Keep identities for a later stop if this one fails.
        for pid, ticks in alive:
            _signal_process(pid, ticks, signal.SIGTERM)
        survivors = set(_wait_for_processes(alive))
        tagged = {identity for identity in _tagged(folder) if _process_is_alive(*identity)}
        new = tagged - alive
        alive = survivors | tagged
        if not new:
            break
    alive = {identity for identity in alive if _process_is_alive(*identity)}
    if alive:
        processes.update(alive)
        pids = ', '.join(str(pid) for pid, _ in sorted(alive))
        raise RuntimeError(f'tmux descendants still alive after server exit: {pids}')
    return result


def watch(requests, replies):
    folders = {}
    children = {}
    descendants = {}
    errors = (OSError, RuntimeError, ValueError, TypeError, KeyError, subprocess.SubprocessError)

    def snapshot(folder):
        # Take it while the server lives: its panes reparent when it exits.
        if folder in children:
            try:
                descendants[folder] = set(_snapshot_descendants(children[folder].pid))
            except Exception:
                descendants[folder] = None  # unknown processes: keep the folder
                raise

        if descendants[folder] is None:
            raise RuntimeError(f'could not list the tmux processes, kept {folder}')
        return descendants[folder]

    def reap(folder):
        if folder in children:
            _stop_tmux_child(children[folder])
            del children[folder]

    def remove(folder):
        try:
            current = os.lstat(folder)
        except FileNotFoundError:
            pass
        else:
            if not os.path.samestat(current, folders[folder]):
                raise RuntimeError(f'folder was replaced: {folder}')
            shutil.rmtree(folder)
        del folders[folder]
        descendants.pop(folder, None)

    def stop(folder):
        if folder in children or folder in descendants:
            _stop_server(folder, lambda: snapshot(folder), lambda: reap(folder))
        remove(folder)

    try:
        for line in requests:
            try:
                request = json.loads(line)
                op, folder = request['op'], request['folder']
                if op == 'stop':
                    if folder not in folders:
                        raise RuntimeError('folder is not owned')
                    stop(folder)
                    reply = {'ok': True}
                elif op in ('own', 'start'):
                    info = os.lstat(folder)
                    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.getuid():
                        raise RuntimeError('expected a private folder owned by the test user')
                    if folder in folders and not os.path.samestat(info, folders[folder]):
                        raise RuntimeError('folder was replaced')
                    if op == 'start' and (folder in children or os.listdir(folder)):
                        raise RuntimeError('expected an empty folder for a new tmux server')
                    folders[folder] = info
                    reply = {'ok': True}
                    if op == 'start':
                        path = os.path.join(folder, 'tmux.sock')
                        try:
                            env = _tmux_env(request['env'])
                            env['TMUX_TMPDIR'] = folder
                            child = subprocess.Popen([paths.TMUX, '-D', '-S', path, '-f', '/dev/null'],
                                                     env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                                     stderr=subprocess.DEVNULL,
                                                     preexec_fn=_adopt_pane_orphans if sys.platform == 'linux' else None)
                            children[folder] = child
                            _wait_for_server(child, path)
                        except errors:
                            reap(folder)
                            remove(folder)
                            raise
                        reply['pid'] = child.pid
                else:
                    raise ValueError(f'unknown operation: {op}')
            except errors as exc:
                reply = {'ok': False, 'error': str(exc)}
            try:
                replies.write(json.dumps(reply) + '\n')
                replies.flush()
            except BrokenPipeError:
                # The runner can disappear before it reads the reply.
                break
    finally:
        for folder in list(folders):
            try:
                stop(folder)
            except Exception as exc:
                if folder in descendants and descendants[folder] is None:
                    print(f'Private tmux watcher could not list the tmux processes, kept {folder}: {exc}',
                          file=sys.stderr)
                else:
                    print(f'Private tmux watcher could not remove {folder}: {exc}', file=sys.stderr)


def server_pids(path):
    """Match the foreground tmux argv in /proc for test assertions."""
    wanted = [os.fsencode(paths.TMUX), b'-D', b'-S', os.fsencode(path), b'-f', b'/dev/null', b'']
    found = []
    for pid in procinfo.pids():
        try:
            if procinfo.argv(pid) == wanted:
                found.append(pid)
        except OSError:
            pass
    return sorted(found)


def _tokens(text):
    return [a or b or c for a, b, c in re.findall(r"""'([^']*)'|"([^"]*)"|([^\s'"(),;]+)""", text)]


def _signatures(tokens):
    """Yield the index before each private-client signature: -S X -f /dev/null, or -f /dev/null -S X."""
    for i, token in enumerate(tokens):
        if token == '-S' and tokens[i + 2:i + 4] == ['-f', '/dev/null']:
            yield i - 1
        elif token == '-f' and tokens[i + 1:i + 3] == ['/dev/null', '-S']:
            yield i - 1


def unguarded_clients(source, filename='<test>'):
    """Lines with a tmux call on a private socket that lacks -N (or -D, the watcher start)."""
    tree = ast.parse(source, filename=filename)
    parts = {id(part) for node in ast.walk(tree) if isinstance(node, ast.JoinedStr) for part in node.values}
    lines = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)):
            tokens = [item.value if isinstance(item, ast.Constant) else '{}' for item in node.elts]
        elif isinstance(node, ast.JoinedStr):
            tokens = _tokens(''.join(part.value if isinstance(part, ast.Constant) else ' {} ' for part in node.values))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in parts:
            tokens = _tokens(node.value)
        else:
            continue
        if any(before < 0 or tokens[before] not in ('-N', '-D') for before in _signatures(tokens)):
            lines.append(node.lineno)
    return lines


@unittest.skipUnless(shutil.which(paths.TMUX), 'tmux is not installed')
class EscapedDaemonTests(unittest.TestCase):
    def folder(self):
        return Path(self.enterContext(tempfile.TemporaryDirectory(prefix='ttd', dir='/tmp')))

    def server(self):
        private = PrivateTmux(self.folder())
        private.pid = watch_request('start', private.folder, env=private.env)['pid']

        def stop_if_left():
            if os.path.isdir(private.folder):
                watch_request('stop', private.folder)

        self.addCleanup(stop_if_left)
        return private

    def daemon(self, private, *, clear_env=False, supervise=False):
        records = self.folder()
        running = records / 'running'
        running.touch()
        program = records / 'tether-test-daemon'
        program.write_text("""\
import os, signal, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import procinfo

records = Path(__file__).parent

def record(name):
    tmp = records / (name + '.tmp')
    tmp.write_text(f'{os.getpid()} {procinfo.start_ticks(os.getpid())}')
    tmp.rename(records / name)
    # A late fork can publish its pid after cleanup has checked the records.
    if not (records / 'running').exists():
        os._exit(0)

signal.signal(signal.SIGHUP, signal.SIG_IGN)
r, w = os.pipe()
if os.fork():
    os._exit(0)
os.setsid()
if os.fork():
    os._exit(0)
os.close(w)
os.read(r, 1)  # Both fork parents have exited.
os.close(r)
signal.alarm(60)
if sys.argv[2] == 'supervise':
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    record('supervisor')
    child = os.fork()
    if child:
        os.waitpid(child, 0)
        if not (records / 'running').exists():
            os._exit(0)
        # Leave a replacement for the next scan.
        ready, notify = os.pipe()
        if os.fork():
            os.close(notify)
            os.read(ready, 1)
            os._exit(0)
        os.close(ready)
        name = 'replacement'
    else:
        name = 'child'
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.alarm(60)
else:
    name = 'daemon'
record(name)
if name == 'replacement':
    os.close(notify)
while True:
    signal.pause()
""")

        def cleanup():
            running.unlink()
            for name in ('supervisor', 'child', 'replacement', 'daemon'):
                if (records / name).exists():
                    _signal_process(*self.identity(records, name), signal.SIGKILL)

        self.addCleanup(cleanup)
        args = ['env', '-i'] if clear_env else []
        private.tmux('new-session', '-d', *args, sys.executable, str(program), HERE,
                     'supervise' if supervise else 'single').check_returncode()
        ready = records / ('child' if supervise else 'daemon')
        deadline = time.monotonic() + 5
        while not ready.exists():
            self.assertLess(time.monotonic(), deadline, 'The daemon did not record its identity.')
            time.sleep(.02)
        return records

    def identity(self, records, name='daemon'):
        pid, ticks = (records / name).read_text().split()
        return int(pid), ticks

    def assert_gone(self, records, name='daemon'):
        pid, ticks = self.identity(records, name)
        self.assertFalse(_process_is_alive(pid, ticks), f'{name} {pid} is still alive')

    def check_stop(self, clear_env=False):
        private = self.server()
        records = self.daemon(private, clear_env=clear_env)
        watch_request('stop', private.folder)
        self.assert_gone(records)
        self.assertFalse(os.path.exists(private.folder))

    def test_stop_terminates_escaped_daemon(self):
        self.check_stop()

    @unittest.skipUnless(sys.platform == 'linux', 'requires a Linux subreaper')
    def test_stop_terminates_env_cleared_daemon(self):
        self.check_stop(clear_env=True)

    def test_stop_terminates_respawned_child(self):
        private = self.server()
        records = self.daemon(private, supervise=True)
        watch_request('stop', private.folder)
        for name in ('supervisor', 'child', 'replacement'):
            self.assert_gone(records, name)
        self.assertFalse(os.path.exists(private.folder))

    def test_runner_exit_terminates_escaped_daemon(self):
        private = PrivateTmux(self.folder())
        records = None
        replies = StringIO()

        def requests():
            nonlocal records
            yield json.dumps({'op': 'start', 'folder': private.folder, 'env': private.env})
            self.assertTrue(json.loads(replies.getvalue())['ok'], replies.getvalue())
            records = self.daemon(private)

        watch(requests(), replies)
        self.assert_gone(records)
        self.assertFalse(os.path.exists(private.folder))

    def test_stop_leaves_other_servers_daemon_alive(self):
        first, other = self.server(), self.server()
        records = self.daemon(other)
        watch_request('stop', first.folder)
        self.assertTrue(_process_is_alive(*self.identity(records)))
        # With its server gone, only the environment identifies this daemon.
        other.tmux('kill-server').check_returncode()
        watch_request('stop', other.folder)
        self.assert_gone(records)

    def test_kill_server_terminates_escaped_daemon(self):
        private = self.server()
        records = self.daemon(private)
        private.kill_server().check_returncode()
        self.assert_gone(records)


class IsolationTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which(paths.TMUX), 'tmux is not installed')
    def test_failed_setup_stops_each_fixture_server(self):
        from test_groups import TmuxTests
        from test_pane_zoom import IsolatedZoom
        from test_project_launch import WrapperTests
        from test_side_shells import SideShellTests
        from test_tmux_merge import TmuxMergeTests
        from test_tmux_names import TmuxNameHookTests
        from test_undo import TmuxBase

        for fixture in (TmuxBase, TmuxTests, SideShellTests, TmuxNameHookTests,
                        TmuxMergeTests, WrapperTests, IsolatedZoom):
            with self.subTest(fixture=fixture.__name__):
                class FailedSetup(fixture):
                    def setUp(case):
                        try:
                            super().setUp()
                        finally:
                            if hasattr(case, 'private'):
                                self.addCleanup(self.stop_if_left, case.private)
                        self.assertTrue(server_pids(case.private.socket), 'The fixture must start a server.')
                        raise RuntimeError('setup failed after tmux started')

                    def test_guard(case):
                        self.fail('The test ran after setUp failed.')

                case = FailedSetup('test_guard')
                result = case.run(unittest.TestResult())
                self.assertEqual(len(result.errors), 1, result.errors)
                self.assertIn('RuntimeError: setup failed after tmux started', result.errors[0][1])
                self.assertEqual(server_pids(case.private.socket), [])
                self.assertFalse(os.path.exists(case.private.folder))

    def stop_if_left(self, private):
        if os.path.exists(private.folder):
            watch_request('stop', private.folder)

    def folder(self):
        return Path(self.enterContext(tempfile.TemporaryDirectory(prefix='ttz', dir='/tmp')))

    @unittest.skipUnless(shutil.which(paths.TMUX), 'tmux is not installed')
    def test_stop_uses_the_child_even_when_the_socket_is_replaced(self):
        decoy = private_tmux(self, 'ttz')
        decoy.tmux('new-session', '-d', '-s', 'decoy', '/bin/sh').check_returncode()
        for link in (os.link, os.symlink):
            with self.subTest(link=link.__name__):
                case = unittest.TestCase()
                target = private_tmux(case, 'ttz')
                self.addCleanup(self.stop_if_left, target)
                self.assertEqual(server_pids(target.socket), [target.pid])
                os.unlink(target.socket)
                link(decoy.socket, target.socket)
                self.assertTrue(case.doCleanups())
                self.assert_stopped([(target.folder, target.pid)])
                self.assertEqual(server_pids(decoy.socket), [decoy.pid])
                self.assertEqual(decoy.tmux('display-message', '-p', '#{pid}').stdout.strip(), str(decoy.pid))

    @unittest.skipUnless(shutil.which(paths.TMUX), 'tmux is not installed')
    def test_stop_reaps_a_server_that_already_exited(self):
        case = unittest.TestCase()
        target = private_tmux(case, 'ttz')
        self.addCleanup(self.stop_if_left, target)
        target.tmux('kill-server').check_returncode()
        deadline = time.monotonic() + 5
        while procinfo.stat_fields(target.pid)[0] != 'Z':
            self.assertLess(time.monotonic(), deadline, 'tmux did not exit after kill-server.')
            time.sleep(.02)
        self.assertTrue(case.doCleanups())
        self.assert_stopped([(target.folder, target.pid)])

    def start_test_pane(self, private, ignore_shutdown=False):
        """A pane that, on SIGHUP or SIGTERM, waits for a release file, writes 'late' and exits."""
        home = Path(private.env['HOME'])
        code = """\
import signal, sys, time
from pathlib import Path

def finish(*_):
    while not Path('release').exists():
        time.sleep(.01)
    Path('late').write_text('done')
    sys.exit(0)

handler = signal.SIG_IGN if sys.argv[1] == 'ignore' else finish
signal.signal(signal.SIGHUP, handler)
signal.signal(signal.SIGTERM, handler)
Path('ready').touch()
while True:
    signal.pause()
"""
        private.tmux('new-session', '-d', '-s', 'cleanup', '-c', str(home), sys.executable, '-c',
                     code, 'ignore' if ignore_shutdown else 'finish').check_returncode()
        result = private.tmux('display-message', '-p', '-t', 'cleanup', '#{pane_pid}')
        result.check_returncode()
        pid = int(result.stdout)
        ticks = procinfo.start_ticks(pid)
        self.addCleanup(self.kill_test_pane, pid, ticks)
        deadline = time.monotonic() + 5
        while not (home / 'ready').is_file():
            self.assertLess(time.monotonic(), deadline, 'The pane did not install its signal handlers.')
            time.sleep(.02)
        return pid, ticks

    def kill_test_pane(self, pid, ticks):
        try:
            if procinfo.start_ticks(pid) == ticks:
                os.kill(pid, signal.SIGKILL)
        except (FileNotFoundError, ProcessLookupError):
            pass

    def assert_pane_exited(self, pid, ticks):
        self.assertFalse(_process_is_alive(pid, ticks), f'Pane {pid} is still alive.')

    def gated_wait(self, pane, home, folder=None):
        """Wrap the wait: the gated pane must be in the snapshot and alive, and the folder kept, until the release."""
        calls = []
        real_wait = _wait_for_processes

        def wait(processes):
            if pane and pane[0] in processes:
                calls.append(processes)
                self.assertTrue(_process_is_alive(*pane[0]), 'The pane exited before its release.')
                if folder is not None:
                    self.assertTrue(os.path.isdir(folder), 'The folder was removed before the pane exited.')
                (home / 'release').touch()
            return real_wait(processes)

        self.enterContext(mock.patch(f'{__name__}._wait_for_processes', side_effect=wait))
        return calls

    def run_watch_with_gated_pane(self, stop):
        home, folder = self.folder(), self.folder()
        private = PrivateTmux(folder, {'HOME': str(home)})
        pane = []
        calls = self.gated_wait(pane, home, folder)

        def requests():
            yield json.dumps({'op': 'start', 'folder': private.folder, 'env': private.env}) + '\n'
            pane.append(self.start_test_pane(private))
            if stop:
                yield json.dumps({'op': 'stop', 'folder': private.folder}) + '\n'

        replies = StringIO()
        watch(requests(), replies)
        self.assertTrue(all(json.loads(line)['ok'] for line in replies.getvalue().splitlines()), replies.getvalue())
        self.assertEqual(len(calls), 1, 'The watcher must wait for the pane before it removes the folder.')
        self.assert_pane_exited(*pane[0])
        self.assertEqual((home / 'late').read_text(), 'done')
        self.assertFalse(folder.exists())

    @unittest.skipUnless(shutil.which(paths.TMUX), 'tmux is not installed')
    def test_stop_waits_for_pane_exit_before_removing_the_folder(self):
        self.run_watch_with_gated_pane(stop=True)

    @unittest.skipUnless(shutil.which(paths.TMUX), 'tmux is not installed')
    def test_runner_exit_waits_for_pane_exit_before_removing_the_folder(self):
        self.run_watch_with_gated_pane(stop=False)

    @unittest.skipUnless(shutil.which(paths.TMUX), 'tmux is not installed')
    def test_stop_reports_a_pane_that_refuses_to_exit(self):
        home = self.folder()
        # The normal watcher is detached, so start a separate watcher with a short deadline.
        self.enterContext(mock.patch(f'{__name__}._watch', None))
        self.enterContext(mock.patch(f'{__name__}.WATCH', IMPORT_WATCH +
                                     'w.PROCESS_EXIT_TIMEOUT = .3\nw.watch(sys.stdin, sys.stdout)\n'))
        case = unittest.TestCase()
        private = private_tmux(case, 'ttz', {'HOME': str(home)})
        self.addCleanup(_close_watch_in_child)
        self.addCleanup(self.stop_if_left, private)
        pid, _ = self.start_test_pane(private, ignore_shutdown=True)
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, rf'\b{pid}\b'):
                watch_request('stop', private.folder)
            self.assertTrue(Path(private.folder).is_dir())

    @unittest.skipUnless(shutil.which(paths.TMUX), 'tmux is not installed')
    def test_kill_server_waits_for_pane_exit(self):
        home = self.folder()
        private = private_tmux(self, 'ttz', {'HOME': str(home)})
        pane = [self.start_test_pane(private)]
        calls = self.gated_wait(pane, home)
        private.kill_server().check_returncode()
        self.assertEqual(len(calls), 1, 'kill_server must wait for the pane.')
        self.assert_pane_exited(*pane[0])
        self.assertEqual((home / 'late').read_text(), 'done')

    def test_darwin_snapshot_omits_a_pid_reused_outside_the_tree(self):
        first = {11: {'ppid': 10}, 12: {'ppid': 10}}
        current = {11: {'ppid': 99}, 12: {'ppid': 10}}
        with mock.patch.object(procinfo, 'DARWIN', True), \
                mock.patch.object(procinfo, '_darwin_snapshot', side_effect=[first, current]), \
                mock.patch.object(procinfo, 'start_ticks', side_effect=str):
            self.assertEqual(_snapshot_descendants(10), [(12, '12')])

    def test_signal_checks_identity_before_it_signals(self):
        for darwin in (False, True):
            with self.subTest(darwin=darwin):
                if not darwin and not hasattr(os, 'pidfd_open'):
                    self.skipTest('pidfd needs Linux 5.3')
                child = subprocess.Popen([sys.executable, '-c', 'import signal; signal.pause()'])
                self.addCleanup(child.wait, 5)
                self.addCleanup(child.kill)
                ticks = procinfo.start_ticks(child.pid)
                # Darwin reads its start time from sysctl; on this host keep the /proc value.
                with mock.patch.object(procinfo, 'DARWIN', darwin), \
                        mock.patch.object(procinfo, 'start_ticks', return_value=ticks), \
                        mock.patch.object(os, 'kill', wraps=os.kill) as kill, \
                        mock.patch.object(signal, 'pidfd_send_signal', create=True,
                                          wraps=getattr(signal, 'pidfd_send_signal', None)) as send:
                    _signal_process(child.pid, ticks + '0', signal.SIGTERM)
                    self.assertFalse(kill.called or send.called, 'A pid with other start ticks got a signal.')
                    self.assertIsNone(child.poll())
                    _signal_process(child.pid, ticks, signal.SIGTERM)
                    self.assertTrue(send.called != darwin and kill.called == darwin)
                    self.assertEqual(child.wait(5), -signal.SIGTERM)
                    # A gone pid is not an error.
                    _signal_process(child.pid, ticks, signal.SIGTERM)

    def test_tag_scan_matches_exact_entries_and_skips_unreadable_pids(self):
        env = {10: b'TMUX_TMPDIR=/private\0', 11: b'A=1\0TMUX=/private/tmux.sock,11,0\0',
               12: b'TMUX_TMPDIR=/private2\0TMUX=/private/tmux.sock2,12,0\0OLD_TMUX_TMPDIR=/private\0',
               13: PermissionError(), 14: FileNotFoundError(), 15: ProcessLookupError()}

        def environ(pid):
            value = env.get(pid, env[10])
            if isinstance(value, Exception):
                raise value
            return value

        with mock.patch.object(os, 'getpid', return_value=20), mock.patch.object(os, 'getuid', return_value=1), \
                mock.patch.object(procinfo, 'pids', return_value=[*env, 20, 21]), \
                mock.patch.object(procinfo, 'uid', side_effect=lambda pid: 2 if pid == 21 else 1), \
                mock.patch.object(procinfo, 'start_ticks', side_effect=str), \
                mock.patch(f'{__name__}._raw_environ', side_effect=environ):
            self.assertEqual(sorted(_tagged('/private')), [(10, '10'), (11, '11')])

    def test_darwin_tag_scan_never_reads_the_environment_of_another_user(self):
        def environ(pid):
            if pid == 1:
                raise OSError(errno.EINVAL, 'hidden')
            return [b'A=1', b'TMUX_TMPDIR=/private']

        with mock.patch.object(procinfo, 'DARWIN', True), mock.patch.object(procinfo, '_darwin_snapshot'), \
                mock.patch.object(procinfo, 'pids', return_value=[1, 10]), \
                mock.patch.object(procinfo, 'uid', side_effect=lambda pid: 0 if pid == 1 else 501), \
                mock.patch.object(os, 'getuid', return_value=501), \
                mock.patch.object(procinfo, 'start_ticks', side_effect=str), \
                mock.patch.object(procinfo, 'environ', side_effect=environ):
            self.assertEqual(_tagged('/private'), [(10, '10')])

    def test_tag_scan_skips_a_pid_reused_after_the_first_check(self):
        with mock.patch.object(procinfo, 'pids', return_value=[10]), \
                mock.patch.object(procinfo, 'uid', return_value=os.getuid()), \
                mock.patch.object(procinfo, 'start_ticks', return_value='200'), \
                mock.patch(f'{__name__}._raw_environ', side_effect=[b'TMUX_TMPDIR=/private\0', b'HOME=/other\0']):
            self.assertEqual(_tagged('/private'), [])

    def test_snapshot_follows_parent_links_and_skips_a_vanished_process(self):
        stat = {10: ['S', '1'], 11: ['S', '10'], 12: ['S', '11'], 13: ['S', '10'], 20: ['S', '1']}
        stat = {pid: fields + ['0'] * 17 + [f't{pid}'] for pid, fields in stat.items()}

        def fields(pid):
            if pid == 13:
                raise FileNotFoundError(pid)  # exited between the pid list and its stat read
            return stat[pid]

        with mock.patch.object(procinfo, 'DARWIN', False), mock.patch.object(procinfo, 'pids', return_value=[*stat]), \
                mock.patch.object(procinfo, 'stat_fields', side_effect=fields):
            self.assertEqual(sorted(_snapshot_descendants(10)), [(11, 't11'), (12, 't12')])

    def test_darwin_snapshot_follows_raw_parent_links_and_skips_only_a_gone_process(self):
        rows = {pid: {'ppid': ppid} for pid, ppid in ((10, 1), (11, 10), (12, 11), (13, 10), (20, 1))}

        def ticks(pid):
            if pid == 13:
                raise ProcessLookupError(pid)
            return f't{pid}'

        with mock.patch.object(procinfo, 'DARWIN', True), \
                mock.patch.object(procinfo, '_darwin_snapshot', return_value=rows) as read, \
                mock.patch.object(procinfo, 'start_ticks', side_effect=ticks):
            self.assertEqual(sorted(_snapshot_descendants(10)), [(11, 't11'), (12, 't12')])
        self.assertEqual(read.call_args_list, [mock.call(fresh=True)] * 2)
        with mock.patch.object(procinfo, 'DARWIN', True), \
                mock.patch.object(procinfo, '_darwin_snapshot', return_value=rows), \
                mock.patch.object(procinfo, 'start_ticks', side_effect=PermissionError(1, 'denied')), \
                self.assertRaises(PermissionError):
            _snapshot_descendants(10)

    @unittest.skipUnless(shutil.which(paths.TMUX), 'tmux is not installed')
    def test_a_failed_snapshot_reaps_the_server_and_keeps_the_folder(self):
        for stop in (True, False):
            with self.subTest(stop=stop):
                folder = self.folder()
                private = PrivateTmux(folder)
                requests = [json.dumps({'op': 'start', 'folder': private.folder, 'env': private.env})]
                if stop:
                    requests.append(json.dumps({'op': 'stop', 'folder': private.folder}))
                replies, log = StringIO(), StringIO()
                with mock.patch(f'{__name__}._snapshot_descendants', side_effect=OSError('no process table')), \
                        contextlib.redirect_stderr(log):
                    watch((line + '\n' for line in requests), replies)
                started, *stopped = [json.loads(line) for line in replies.getvalue().splitlines()]
                self.assertEqual(stopped, [{'ok': False, 'error': 'no process table'}] if stop else [])
                self.assertFalse(procinfo.stat_exists(started['pid']), 'The watcher must reap its server.')
                self.assertTrue(folder.is_dir(), 'The folder must stay while its processes are unknown.')
                self.assertIn(f'could not list the tmux processes, kept {folder}', log.getvalue())

    def test_wait_treats_a_reused_pid_or_zombie_as_gone(self):
        for state, ticks in (('S', '200'), ('Z', '100')):
            with self.subTest(state=state, ticks=ticks), \
                    mock.patch.object(procinfo, 'stat_exists', return_value=True), \
                    mock.patch.object(procinfo, 'stat_fields', return_value=[state] + ['0'] * 18 + [ticks]), \
                    mock.patch.object(procinfo, 'start_ticks', return_value=ticks), \
                    mock.patch.object(time, 'sleep', side_effect=AssertionError('Process is gone.')):
                _wait_for_processes([(123, '100')])

    def test_stop_escalates_when_sigterm_is_ignored(self):
        child = subprocess.Popen([sys.executable, '-c',
                                  'import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); '
                                  'print("ready", flush=True); signal.pause()'], stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.wait, 5)
        self.addCleanup(child.kill)
        self.assertTrue(select.select([child.stdout], [], [], 5)[0], 'Child did not install its signal handler.')
        self.assertEqual(child.stdout.readline(), 'ready\n')
        folder = self.folder()
        requests = StringIO(''.join(json.dumps({'op': op, 'folder': str(folder), 'env': {}}) + '\n'
                                    for op in ('start', 'stop')))
        replies = StringIO()
        with mock.patch(f'{__name__}.subprocess.Popen', return_value=child), \
                mock.patch(f'{__name__}._wait_for_server'), mock.patch(f'{__name__}.TERM_TIMEOUT', .05), \
                mock.patch.object(procinfo, 'pids', return_value=[]):
            watch(requests, replies)
        self.assertEqual(child.returncode, -signal.SIGKILL)
        self.assertEqual([json.loads(line) for line in replies.getvalue().splitlines()],
                         [{'ok': True, 'pid': child.pid}, {'ok': True}])
        self.assertFalse(folder.exists())

    def test_stop_rejects_an_unknown_folder(self):
        folder = self.folder()
        marker = folder / 'keep'
        marker.touch()
        requests = StringIO(json.dumps({'op': 'stop', 'folder': str(folder)}) + '\n')
        replies = StringIO()
        watch(requests, replies)
        self.assertEqual(json.loads(replies.getvalue()), {'ok': False, 'error': 'folder is not owned'})
        self.assertTrue(marker.is_file())

    def test_a_tmux_override_still_gets_the_private_socket_and_no_config(self):
        private = PrivateTmux('/tmp/ttx-example')
        for executable in ('/opt/bin/tmux-3.4', '/usr/bin/tmux'):
            with self.subTest(executable=executable), mock.patch.object(paths, 'TMUX', '/opt/bin/tmux-3.4'), \
                    mock.patch(f'{__name__}.subprocess.run') as run:
                private.run([executable, 'new-session', '-d'])
                self.assertEqual(run.call_args.args[0],
                                 [executable, '-N', '-S', private.socket, '-f', '/dev/null', 'new-session', '-d'])

    def assert_stopped(self, servers, removed=()):
        # Call it after the watcher finished: a stop reply, or watcher_output() at EOF.
        folders = [folder for folder, _ in servers] + list(removed)
        pids = [pid for _, pid in servers]
        self.assertEqual([pid for pid in pids if os.path.exists(f'/proc/{pid}')], [], 'The watcher must reap its child.')
        self.assertEqual([folder for folder in folders if os.path.exists(folder)], [])

    def watcher_output(self, stderr, timeout):
        # The runner's watcher inherits its stderr. EOF comes when the watcher stopped every server and exited (B1803).
        output, deadline = bytearray(), time.monotonic() + timeout
        while (remaining := deadline - time.monotonic()) > 0 and select.select([stderr], [], [], remaining)[0]:
            if not (block := os.read(stderr.fileno(), 4096)):
                return output.decode(errors='replace')
            output.extend(block)
        self.fail(f'The runner or its watcher did not exit within {timeout} s: {output.decode(errors="replace")}')

    def run_killed(self, code, *args, pass_fds=()):
        child = subprocess.Popen([sys.executable, '-c', code, HERE, *map(os.fspath, args)], env=_tmux_env(),
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                 start_new_session=True, pass_fds=pass_fds)
        self.addCleanup(child.stderr.close)
        self.addCleanup(child.wait, 5)
        self.addCleanup(lambda: child.poll() is None and child.kill())
        log = self.watcher_output(child.stderr, 40)
        child.wait(5)
        if child.returncode == 77:
            self.skipTest(log)
        self.assertEqual(child.returncode, -signal.SIGKILL, log)

    @unittest.skipUnless(shutil.which(paths.TMUX), 'tmux is not installed')
    def test_watcher_stops_servers_of_a_process_group_killed_by_timeout(self):
        record = self.folder() / 'servers'
        code = IMPORT_WATCH + """
import json, os, signal, unittest
from pathlib import Path
private = w.private_tmux(unittest.TestCase(), 'tkid')
Path(sys.argv[2]).write_text(json.dumps([[private.folder, private.pid]]))
os.killpg(0, signal.SIGKILL)
"""
        self.run_killed(code, record)
        self.assert_stopped(json.loads(record.read_text()))

    @unittest.skipUnless(shutil.which(paths.TMUX), 'tmux is not installed')
    def test_watcher_kills_a_stopped_server_after_the_runner_is_killed(self):
        record = self.folder() / 'servers'
        code = IMPORT_WATCH + """
import json, os, signal, time, unittest
from pathlib import Path
private = w.private_tmux(unittest.TestCase(), 'tkid')
os.kill(private.pid, signal.SIGSTOP)
deadline = time.monotonic() + 5
while w.procinfo.stat_fields(private.pid)[0] != 'T':
    if time.monotonic() >= deadline:
        raise RuntimeError('tmux did not stop')
    time.sleep(.02)
Path(sys.argv[2]).write_text(json.dumps([[private.folder, private.pid]]))
os.killpg(0, signal.SIGKILL)
"""
        self.run_killed(code, record)
        self.assert_stopped(json.loads(record.read_text()))

    @unittest.skipUnless(shutil.which(paths.TMUX), 'tmux is not installed')
    def test_watcher_acts_when_the_runner_exits_even_unreaped(self):
        record = self.folder() / 'servers'
        code = IMPORT_WATCH + """
import json, os, unittest
from pathlib import Path
private = w.private_tmux(unittest.TestCase(), 'tkid')
Path(sys.argv[2]).write_text(json.dumps([[private.folder, private.pid]]))
os._exit(0)
"""
        child = subprocess.Popen([sys.executable, '-c', code, HERE, str(record)], env=_tmux_env(),
                                 stdin=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.addCleanup(child.stderr.close)
        self.addCleanup(child.wait, 20)
        log = self.watcher_output(child.stderr, 30)
        self.assertEqual(procinfo.stat_fields(child.pid)[0], 'Z', log)
        self.assert_stopped(json.loads(record.read_text()))
        self.assertEqual(procinfo.stat_fields(child.pid)[0], 'Z')

    @unittest.skipUnless(shutil.which(paths.TMUX), 'tmux is not installed')
    def test_watcher_stops_the_verifier_tmux_when_boot_is_killed_before_ready(self):
        record = self.folder() / 'servers'
        code = IMPORT_WATCH + r"""
import json, os, select, signal, unittest
from pathlib import Path
import test_verify_server
case = test_verify_server.Boot('test_serves_fixtures_only_and_cleans_up_on_signal')
try:
    case.setUp()
except unittest.SkipTest as exc:
    print(exc, file=sys.stderr)
    sys.exit(77)
# The detached HTTP child waits for its test-owned control socket before it serves.
gate = '''
import subprocess, sys
sys.path.insert(0, sys.argv.pop(1))
fd = int(sys.argv.pop(1))
import verify_server
popen = subprocess.Popen
before_ready = (
    "import os, runpy, sys; fd = int(sys.argv.pop(1)); sys.argv.pop(0); "
    "print('before serve', flush=True); "
    "os.read(fd, 1) and runpy.run_path(sys.argv[0], run_name='__main__')"
)

def held(args, **kwargs):
    if '--serve' in args:
        return popen([*args[:2], '-c', before_ready, str(fd), *args[2:]], pass_fds=(fd,), **kwargs)
    return popen(args, **kwargs)

subprocess.Popen = held
sys.exit(verify_server.main())
'''
fd = int(sys.argv[3])
process, root = case.launch(('-c', gate, str(Path(sys.argv[1]) / 'dev'), str(fd)), pass_fds=(fd,))
if not select.select([process.stdout], [], [], 15)[0]:
    raise RuntimeError('HTTP child did not reach its readiness gate')
if process.stdout.readline() != b'before serve\n':
    raise RuntimeError(process.stderr.read().decode())
servers = []
for path in (case.decoy, root / 'tmux.sock'):
    pid, = w.server_pids(path)
    servers.append([str(path.parent), pid])
Path(sys.argv[2]).write_text(json.dumps([servers, str(case.dist)]))
os.killpg(0, signal.SIGKILL)
"""
        control, child_end = socket.socketpair()
        self.addCleanup(self.stop_verifier_child, control)
        with child_end:
            fd = child_end.fileno()
            self.run_killed(code, record, str(fd), pass_fds=(fd,))
        servers, dist = json.loads(record.read_text())
        self.assert_stopped(servers, removed=[dist])

    def stop_verifier_child(self, control):
        with control:
            control.shutdown(socket.SHUT_WR)
            control.settimeout(5)
            self.assertEqual(control.recv(1), b'')

    def test_private_tmux_clients_cannot_start_a_server(self):
        # This file holds the guard samples; a mock test checks the argv of PrivateTmux.run.
        found = [f'{file.name}:{line}' for file in sorted(Path(__file__).parent.glob('test_*.py'))
                 if file.name != Path(__file__).name
                 for line in unguarded_clients(file.read_text(encoding='utf-8'), str(file))]
        self.assertEqual(found, [], 'Add -N so a test client cannot start an unwatched tmux server.')

    def test_client_guard_checks_each_tmux_call(self):
        samples = {
            "subprocess.run([tmux, '-S', sock, '-f', '/dev/null', 'ls'])": [1],
            "subprocess.run([tmux, '-N', '-f', '/dev/null', '-S', sock, 'ls'])": [],
            "subprocess.run([tmux, '-D', '-S', sock, '-f', '/dev/null'])": [],
            'code = """run([a, "-S", s, "-f", "/dev/null"])"""': [1],
            "code = 'tmux -N -S s -f /dev/null ls; tmux -S s -f /dev/null ls'": [1],
            "cmd = f'{tmux} -S {sock} -f /dev/null ls'": [1],
            "cmd = f'{tmux} -N -S {sock} -f /dev/null ls'": [],
            "subprocess.run(['curl', '-S', '-o', '/dev/null', url])": [],
            "script = '[ \"$1\" = -S ] && [ \"$3\" = -f ] && [ \"$4\" = /dev/null ]'": [],
        }
        for source, lines in samples.items():
            with self.subTest(source=source):
                self.assertEqual(unguarded_clients(source), lines)

    def test_real_tmux_tests_use_cleanup_instead_of_teardown_or_finally(self):
        for file in sorted(Path(__file__).parent.glob('test_*.py')):
            if file.name == Path(__file__).name:
                continue
            source = file.read_text(encoding='utf-8')
            if 'new-session' not in source:
                continue
            tree = ast.parse(source, filename=str(file))
            calls = (node for node in ast.walk(tree) if isinstance(node, ast.Call))
            if not any(ast.unparse(call.func) == 'private_tmux'
                       or (ast.unparse(call.func) == 'shutil.which' and call.args
                           and ast.unparse(call.args[0]) in ("'tmux'", 'paths.TMUX'))
                       for call in calls):
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and node.name == 'tearDown':
                    cleanup = node.body
                elif isinstance(node, (ast.Try, ast.TryStar)):
                    cleanup = node.finalbody
                else:
                    continue
                for statement in cleanup:
                    for child in ast.walk(statement):
                        if isinstance(child, ast.Constant) and isinstance(child.value, str) and 'kill-server' in child.value:
                            self.fail(f'{file.name}:{child.lineno}: register tmux cleanup before setup can fail')

import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from contextlib import ExitStack, contextmanager, redirect_stderr
import errno
import fcntl
from io import StringIO
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
import unittest
from unittest import mock

import claude_canary
import claude_hooks
import codex_provider
import command_history
import commit_gate
import advisor_log
import file_lock
import friday_calls
import friday_notes
import graph_client
import groups
import helper_tabs
import lessons
import pane_view
import paths
import projects
import prune
import push
import task_sources
import undo_store

ROOT_SKIPS = os.geteuid() == 0  # root opens a 0200 file read-only anyway; the sandbox never runs as root


class Helper(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.enterContext(mock.patch.object(file_lock, 'LEGACY_WAIT', 0))
        self.enterContext(mock.patch.object(file_lock, '_SKIP', set()))
        self.enterContext(mock.patch.object(file_lock, '_WARNED', set()))

    def hold(self, path, flags=os.O_RDONLY):
        """Hold LOCK_EX on its own descriptor, as a sandboxed agent can on any file it can read."""
        fd = os.open(path, flags)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd

    def busy(self, path):
        fd = os.open(path, os.O_WRONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        finally:
            os.close(fd)
        return False

    def test_writer_names(self):
        self.assertEqual(file_lock.writer_path(Path('/a/.lock')), Path('/a/.writer.lock'))
        self.assertEqual(file_lock.writer_path(Path('/a/groups.lock')), Path('/a/groups.writer.lock'))
        self.assertEqual(file_lock.writer_path(Path('/a/prune.json.lock')), Path('/a/prune.json.writer.lock'))
        self.assertEqual(file_lock.writer_path(Path('/a/.sync')), Path('/a/.sync.writer.lock'))
        self.assertEqual(file_lock.writer_path('lock'), 'lock.writer.lock')

    def test_writer_is_write_only_and_the_legacy_file_is_left_alone(self):
        legacy = self.folder / '.lock'
        legacy.write_bytes(b'marker\n')
        legacy.chmod(0o600)
        with file_lock.exclusive(legacy):
            self.assertTrue(self.busy(self.folder / '.writer.lock'))
            self.assertTrue(self.busy(legacy))
        writer = self.folder / '.writer.lock'
        self.assertEqual(stat.S_IMODE(writer.stat().st_mode), 0o200)
        self.assertEqual((stat.S_IMODE(legacy.stat().st_mode), legacy.read_bytes()), (0o600, b'marker\n'))
        self.assertFalse(self.busy(writer) or self.busy(legacy))

    def test_no_legacy_file_is_made(self):
        with file_lock.exclusive(self.folder / '.lock'):
            pass
        self.assertEqual(sorted(path.name for path in self.folder.iterdir()), ['.writer.lock'])

    def test_an_old_writer_lock_file_is_made_write_only(self):
        writer = self.folder / '.writer.lock'
        writer.touch(mode=0o644)
        with file_lock.exclusive(self.folder / '.lock'):
            pass
        self.assertEqual(stat.S_IMODE(writer.stat().st_mode), 0o200)

    @unittest.skipIf(ROOT_SKIPS, 'root reads a 0200 file')
    def test_a_reader_cannot_open_the_writer_lock(self):
        with file_lock.exclusive(self.folder / '.lock'):
            pass
        with self.assertRaises(PermissionError):
            os.open(self.folder / '.writer.lock', os.O_RDONLY)

    def test_a_link_or_folder_at_the_writer_path_is_refused(self):
        target = self.folder / 'elsewhere'
        target.touch()
        (self.folder / '.writer.lock').symlink_to(target)
        with self.assertRaises(OSError) as caught, file_lock.exclusive(self.folder / '.lock'):
            pass
        self.assertEqual(caught.exception.errno, errno.ELOOP)
        (self.folder / 'x.writer.lock').mkdir()
        with self.assertRaises(OSError), file_lock.exclusive(self.folder / 'x.lock'):
            pass

    def test_a_held_writer_lock_refuses_a_non_blocking_holder(self):
        with file_lock.exclusive(self.folder / '.lock'):
            with self.assertRaises(BlockingIOError), file_lock.exclusive(self.folder / '.lock', blocking=False):
                pass

    def test_a_held_legacy_lock_does_not_stop_the_writer_and_warns_once(self):
        legacy = self.folder / '.lock'
        legacy.touch(mode=0o600)
        self.hold(legacy)
        stderr = StringIO()
        with redirect_stderr(stderr):
            for _ in range(3):
                with file_lock.exclusive(legacy):
                    self.assertTrue(self.busy(self.folder / '.writer.lock'))
        self.assertEqual(stderr.getvalue().count('is held by another process'), 1)
        self.assertEqual(len(file_lock._SKIP), 1)

    def test_a_skipped_legacy_lock_is_taken_again_once_it_is_free(self):
        legacy = self.folder / '.lock'
        legacy.touch(mode=0o600)
        fd = self.hold(legacy)
        with redirect_stderr(StringIO()), file_lock.exclusive(legacy):
            pass
        fcntl.flock(fd, fcntl.LOCK_UN)
        with file_lock.exclusive(legacy):
            self.assertTrue(self.busy(legacy))
        self.assertEqual(file_lock._SKIP, set())

    def test_the_legacy_wait_is_bounded(self):
        legacy = self.folder / '.lock'
        legacy.touch(mode=0o600)
        self.hold(legacy)
        ticks = iter(range(100))
        waits = []
        with (mock.patch.object(file_lock, 'LEGACY_WAIT', 3), mock.patch.object(file_lock.time, 'monotonic',
                                                                               lambda: next(ticks)),
              mock.patch.object(file_lock.time, 'sleep', waits.append), redirect_stderr(StringIO())):
            with file_lock.exclusive(legacy):
                pass
        self.assertEqual(len(waits), 2)  # monotonic 0 sets the deadline 3; it fails at 1 and 2, gives up at 3

    def test_a_legacy_file_that_cannot_be_locked_is_skipped(self):
        legacy = self.folder / '.lock'
        legacy.touch(mode=0o400)  # not writable: it cannot be opened for an NFS-style lock
        with file_lock.exclusive(legacy):
            self.assertTrue(self.busy(self.folder / '.writer.lock'))
        link = self.folder / 'x.lock'
        link.symlink_to(self.folder / 'elsewhere')
        with file_lock.exclusive(link):
            pass
        self.assertFalse((self.folder / 'elsewhere').exists())
        legacy.chmod(0o600)
        real = fcntl.flock

        def nfs(fd, operation):  # a file system that refuses this lock
            if os.fstat(fd).st_ino == legacy.stat().st_ino:
                raise OSError(errno.EBADF, 'Bad file descriptor')
            return real(fd, operation)
        with mock.patch.object(file_lock.fcntl, 'flock', nfs), redirect_stderr(StringIO()) as stderr:
            with file_lock.exclusive(legacy):
                pass
        self.assertEqual(stderr.getvalue(), '')

    def test_the_legacy_lock_is_opened_for_writing(self):
        legacy = self.folder / '.lock'
        legacy.touch(mode=0o600)
        modes = []
        real = fcntl.flock

        def seen(fd, operation):
            modes.append(os.fstat(fd).st_ino == legacy.stat().st_ino and fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE)
            return real(fd, operation)
        with mock.patch.object(file_lock.fcntl, 'flock', seen), file_lock.exclusive(legacy):
            pass
        self.assertIn(os.O_RDWR, modes)

    def test_a_directory_can_be_the_legacy_lock(self):
        directory = self.folder / 'calls'
        directory.mkdir()
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        with file_lock.exclusive('.writer.lock', legacy='.', dir_fd=fd):
            other = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            with self.assertRaises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.close(other)
        self.assertEqual(stat.S_IMODE((directory / '.writer.lock').stat().st_mode), 0o200)


class Sites(unittest.TestCase):
    """Each converted lock site completes while another process holds every file and folder it can read (B605)."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for name in ('home', 'cache', 'config', 'tether'):
            (self.root / name).mkdir()
        for name, attr in (('home', 'HOME'), ('cache', 'CACHE'), ('config', 'CONFIG'), ('tether', 'TETHER')):
            self.enterContext(mock.patch.object(paths, attr, self.root / name))
        self.enterContext(mock.patch.dict(os.environ, {'MOBILE_TMUX_CACHE': str(self.root / 'cache')}))
        self.enterContext(mock.patch.object(file_lock, 'LEGACY_WAIT', 0))
        self.enterContext(mock.patch.object(file_lock, '_SKIP', set()))
        self.enterContext(mock.patch.object(file_lock, '_WARNED', set()))
        self.enterContext(redirect_stderr(StringIO()))
        self.enterContext(mock.patch.object(friday_calls, 'scan_locked', lambda directory, since: None))
        self.codex = self.root / 'codex'
        self.codex.mkdir()
        self.calls = self.root / 'cache' / 'friday-calls'
        self.zoom = self.root / 'cache' / 'zoom' / 'abc'
        self.zoom.mkdir(parents=True)

    def sites(self):
        """name -> (legacy lock files that earlier versions made, a function that enters the site's lock)."""
        cache, config, tether = self.root / 'cache', self.root / 'config', self.root / 'tether'
        notes = tether / 'friday-notes'
        pid = '0123456789ab'
        codex_fd = os.open(self.codex, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, codex_fd)
        return {
            'advisor_log': ([tether / 'projects' / pid / '.advisor-log.lock'],
                            lambda: advisor_log._locked(tether / 'projects' / pid)),
            'command_history': ([config / 'command' / '.lock'], command_history._locked),
            'codex_provider': ([self.codex / codex_provider.LOCK_FILE], lambda: codex_provider.config_lock(self.codex)),
            'codex_provider dir_fd': ([self.codex / codex_provider.LOCK_FILE],
                                      lambda: codex_provider.config_lock(codex_fd)),
            'friday_calls': ([], lambda: _called(friday_calls.scan, self.calls)),
            'friday_notes': ([notes / '.lock'], lambda: friday_notes._locked(notes)),
            'graph_client': ([config / graph_client.LOCK_NAME], graph_client.locked),
            'groups': ([cache / 'groups.lock'], groups._locked),
            'helper_tabs': ([tether / 'helper-record.lock'], helper_tabs.record_lock),
            'lessons': ([config / 'lessons-global.json.lock'], lambda: lessons._locked(config / 'lessons-global.json')),
            'pane_view': ([self.zoom / 'lock'], lambda: pane_view.zoom_lock(self.zoom)),
            'projects': ([tether / 'projects' / '.note-locks' / pid], lambda: projects.note_write_lock(pid)),
            'prune': ([config / 'prune.json.lock'], prune._locked),
            'push': ([cache / 'push_subscriptions.json.lock'],
                     lambda: push._subscription_lock(cache / 'push_subscriptions.json')),
            'task_sources': ([tether / 'task-sources' / '.lock'], lambda: task_sources._lock('.lock')),
            'task_sources sync': ([tether / 'task-sources' / '.sync'],
                                  lambda: task_sources._lock('.sync', blocking=False)),
            'undo_store': ([tether / 'undo' / 'history.lock'], undo_store._locked),
            'claude_canary': ([cache / 'claude-canary' / 'state.lock'], lambda: _not_none(claude_canary._state())),
            'commit_gate': ([cache / 'commit-gate' / '.lock'], commit_gate._Lock),
        }

    def hold_everything(self):
        """Lock every file and folder under the roots that a read-only open allows. Returns what it holds."""
        held = []
        for path in [self.root, *self.root.rglob('*')]:
            if path.is_symlink():
                continue
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            except PermissionError:
                continue
            self.addCleanup(os.close, fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass  # this test holds it already, from an earlier site
            held.append(path)
        return held

    def finishes(self, enter):
        done = threading.Event()

        def run():
            with enter():
                pass
            done.set()
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        return done.wait(10)

    @unittest.skipIf(ROOT_SKIPS, 'root reads a 0200 file')
    def test_a_reader_holding_every_readable_file_does_not_stall_a_site(self):
        for name, (legacy, enter) in self.sites().items():
            with self.subTest(name):
                for path in legacy:  # as an earlier version left them
                    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    path.touch(mode=0o600)
                with enter():
                    pass
                held = self.hold_everything()
                for path in legacy:
                    self.assertIn(path, held)
                self.assertTrue(self.finishes(enter), f'{name} waited on a lock that a reader holds')

    def writers(self, name, legacy):
        if name.startswith('codex_provider'):
            return [self.codex / codex_provider.WRITER_FILE]
        if name == 'friday_calls':
            return [self.calls / '.writer.lock']
        return [file_lock.writer_path(path) for path in legacy]

    def test_each_site_holds_its_writer_lock(self):
        for name, (legacy, enter) in self.sites().items():
            if name == 'friday_calls':
                continue  # test_friday_scan_holds_its_writer_lock
            with self.subTest(name):
                with enter():
                    for writer in self.writers(name, legacy):
                        self.assertEqual(stat.S_IMODE(writer.stat().st_mode), 0o200)
                        fd = os.open(writer, os.O_WRONLY)
                        try:
                            with self.assertRaises(BlockingIOError):
                                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        finally:
                            os.close(fd)

    def busy(self, path):
        fd = os.open(path, os.O_WRONLY if path.is_file() else os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        finally:
            os.close(fd)
        return False

    def test_friday_scan_holds_its_writer_lock_and_the_folder(self):
        seen = []
        with mock.patch.object(friday_calls, 'scan_locked', lambda directory, since: seen.append(
                (self.busy(directory / '.writer.lock'), self.busy(directory)))):
            friday_calls.scan(self.calls)
        self.assertEqual(seen, [(True, True)])
        self.assertEqual(stat.S_IMODE((self.calls / '.writer.lock').stat().st_mode), 0o200)

    def test_busy_sites_refuse(self):
        sites = self.sites()
        with sites['task_sources sync'][1]():
            with self.assertRaises(BlockingIOError), task_sources._lock('.sync', blocking=False):
                pass
        with claude_canary._state() as state:
            self.assertIsNotNone(state)
            with claude_canary._state(blocking=False) as busy:
                self.assertIsNone(busy)
        with commit_gate._Lock(), self.assertRaises(TimeoutError), commit_gate._Lock(seconds=0):
            pass

    def test_hook_capture_writes_while_a_reader_holds_the_session_lock(self):
        data = {'session_id': 'session-1', 'hook_event_name': 'SessionStart', 'cwd': str(self.root)}
        claude_hooks.capture(data, now=1000)
        folder = self.root / 'cache' / 'hooks'
        self.assertTrue((folder / 'session-1.json').exists())
        (folder / 'session-1.lock').touch(mode=0o600)
        if not ROOT_SKIPS:
            self.hold_everything()
        (folder / 'session-1.json').unlink()
        claude_hooks.capture(data, now=1001)
        self.assertTrue((folder / 'session-1.json').exists())

    def test_zoom_leases_are_write_only(self):
        lease = self.zoom / 'owner'
        with file_lock.exclusive(lease, legacy=False):
            self.assertEqual(pane_view.zoom_owners(self.zoom, {'owners': ['owner']}), ['owner'])
            self.assertEqual(stat.S_IMODE(lease.stat().st_mode), 0o200)
        self.assertEqual(pane_view.zoom_owners(self.zoom, {'owners': ['owner']}), [])
        self.assertFalse(lease.exists())


@contextmanager
def _called(function, *args):
    function(*args)
    yield


@contextmanager
def _not_none(manager):
    with manager as state:
        if state is None:
            raise BlockingIOError(errno.EWOULDBLOCK, 'busy')
        yield state


class NoRawFlock(unittest.TestCase):
    """Cross-process locks go through file_lock.py. These sites stay raw, each for a reason in the B605 audit."""
    ALLOWED = {
        'audit.py': 2,  # B463: its own writer lock and the legacy lock with a spool
        'backlog.py': 3,  # ~/.tether/backlog is writable to Codex tabs (--add-dir); .backlog-seen.lock is 0200
        'reminders.py': 2,  # ~/.tether/reminders: writable to Codex tabs
        'work_items.py': 1,  # ~/.tether/items: writable to Codex tabs
        'work_triage.py': 1,  # the old archive script's lock on the data file, in the Codex-writable items folder
        'share_store.py': 2,  # upload parts: non-blocking, a busy part answers 409
        'files.py': 2,  # copy leases: made O_EXCL and locked at once; recovery is non-blocking
        'review_gate.py': 1,  # pre-push hook installer, non-blocking
        'commit_gate.py': 1,  # commit-msg hook installer in .git/hooks, bounded: a 0200 file breaks copies of .git
        'leak_gate.py': 1,  # pre-push hook installer, non-blocking
        'file_lock.py': 2,
    }

    def test_no_other_module_calls_flock(self):
        here = Path(__file__).resolve().parent
        found = {}
        for path in sorted(here.glob('*.py')):
            if path.name.startswith('test_'):
                continue
            count = len(re.findall(r'\bfcntl\.flock\(', path.read_text(encoding='utf-8')))
            if count:
                found[path.name] = count
        self.assertEqual(found, {name: count for name, count in self.ALLOWED.items() if count})


if __name__ == '__main__':
    unittest.main()

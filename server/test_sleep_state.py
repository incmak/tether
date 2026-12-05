"""Shared resume reservations, with mocked tmux and a controlled clock."""
import unittest_isolated  # noqa: F401

import os
from pathlib import Path
import pty
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import pane_transition
import sleep_state
from test_tmux_isolation import private_tmux


THREAD = '0f8fad5b-d9cb-469f-a165-70867728950e'
OTHER = 'c1a121f8-e24d-43a7-a1fc-e0dfa30e21ba'


class ResumeReservationTests(unittest.TestCase):
    def test_restore_claim_survives_an_owner_check_and_pending_launch_timeout(self):
        now = Mock(return_value=0)
        run = Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
        with patch.object(sleep_state, '_resume_reservations', {}), patch.object(sleep_state, 'monotonic', now):
            with sleep_state.reserve_resumes((THREAD,), '%4', run=run) as owned:
                sleep_state.check_thread_owner(THREAD, [], run=run, owned=owned)
                now.return_value = sleep_state.RESUME_RESERVATION_SECONDS * 2
                with self.assertRaisesRegex(pane_transition.Conflict, 'already resuming this chat in tab %4'):
                    sleep_state.check_thread_owner(THREAD.upper(), [], run=run)
                with sleep_state.reserve_resumes((OTHER,), '%4', run=run) as other:
                    sleep_state.check_thread_owner(OTHER, [], run=run, owned=other)
                    with self.assertRaisesRegex(pane_transition.Conflict, 'already resuming this chat in tab %4'):
                        sleep_state.check_thread_owner(THREAD, [], run=run, owned=other)
            sleep_state.check_thread_owner(THREAD, [], run=run)


class PlaceholderIdentityTests(unittest.TestCase):
    """B577 round 12: a tab put to sleep before a Tether update still reads as the placeholder after it."""

    def release(self, home, version):
        server_dir = home / '.local/share/tether/releases' / version / 'server'
        server_dir.mkdir(parents=True)
        (server_dir / 'sleep_placeholder.py').write_text(Path(sleep_state.__file__).with_name('sleep_placeholder.py').read_text())
        return server_dir

    def point_current(self, home, version):
        current = home / '.local/share/tether/current'
        if current.is_symlink():
            current.unlink()
        current.symlink_to(home / '.local/share/tether/releases' / version)

    def test_a_release_install_names_the_placeholder_through_the_current_link(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            old, new = self.release(home, '1.2.3'), self.release(home, '1.2.4')
            stable = str(home / '.local/share/tether/current/server/sleep_placeholder.py')
            self.point_current(home, '1.2.3')
            self.assertEqual(sleep_state.placeholder_path(old, home), stable)
            self.point_current(home, '1.2.4')  # the update: the old release still runs until it restarts
            self.assertEqual(sleep_state.placeholder_path(new, home), stable)
            self.assertEqual(sleep_state.placeholder_path(old, home), str(old / 'sleep_placeholder.py'))
            checkout = home / 'src/tether/server'
            checkout.mkdir(parents=True)
            self.assertEqual(sleep_state.placeholder_path(checkout, home), str(checkout / 'sleep_placeholder.py'))

    def start(self, argv):
        main, other = pty.openpty()
        process = subprocess.Popen(argv, stdin=other, stdout=other, stderr=other, start_new_session=True)
        os.close(other)
        self.addCleanup(os.close, main)
        self.addCleanup(process.wait, 5)
        self.addCleanup(process.kill)
        os.read(main, 200)  # the placeholder prints its notice once it runs
        return process.pid

    def test_only_python_running_the_known_path_is_the_placeholder(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            python = folder / 'python3'  # another name for this interpreter, as after an update with another Python
            python.symlink_to(os.path.realpath(sys.executable))
            copy = folder / 'sleep_placeholder.py'
            copy.write_text(Path(sleep_state.PLACEHOLDER).read_text())
            self.assertTrue(sleep_state.is_placeholder(self.start([sys.executable, sleep_state.PLACEHOLDER])))
            self.assertTrue(sleep_state.is_placeholder(self.start([str(python), sleep_state.PLACEHOLDER])))
            self.assertFalse(sleep_state.is_placeholder(self.start([sys.executable, str(copy)])))
        # A program that is not Python, carrying the path as data, under a Python-looking argv[0].
        for argv, exe in (([sys.executable, sleep_state.PLACEHOLDER], '/usr/bin/bash'),
                          (['python3', sleep_state.PLACEHOLDER], os.path.realpath(sys.executable))):
            with self.subTest(argv=argv, exe=exe), \
                    patch.object(sleep_state.procinfo, 'argv', return_value=[os.fsencode(word) for word in argv]), \
                    patch.object(sleep_state.procinfo, 'exe', return_value=exe), \
                    patch.object(sleep_state.sys, 'executable', '/nonexistent/python3'):
                self.assertFalse(sleep_state.is_placeholder(1))


class TmuxQuoteTests(unittest.TestCase):
    """tmux_quote words reach tmux literally through a command string (tmux 3.4, private server)."""

    def test_names_round_trip_literally(self):
        tmux = private_tmux(self, 'tsq-')
        tmux.tmux('new-session', '-d', 'sleep 100').check_returncode()
        pane = tmux.tmux('list-panes', '-a', '-F', '#{pane_id}').stdout.split()[0]
        words = ('~todo list', '~/notes', '~', '~root', 'a~b', 'x ~y', '#(touch x)', '#{pane_id}', '$HOME', '"q"',
                 "'s'", 'back\\slash', 'semi;colon', '{brace}', 'line\nbreak')
        for word in words:
            with self.subTest(word=word):
                tmux.tmux('set-option', '-p', '-t', pane, '@ref', word).check_returncode()
                result = tmux.tmux('if-shell', '-F', '-t', pane, '1',
                                   f'set-option -p -t {pane} @x {sleep_state.tmux_quote(word)}')
                self.assertEqual((result.returncode, result.stderr), (0, ''))
                same = tmux.tmux('display-message', '-p', '-t', pane, '#{==:#{@x},#{@ref}}').stdout.strip()
                self.assertEqual(same, '1')

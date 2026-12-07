import unittest_isolated  # noqa: F401 (isolate before importing the server)
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

import call_setup as worker


SYSTEM_STATUS = ['systemctl', 'is-active', worker.UNIT]
USER_STATUS = ['systemctl', '--user', 'is-active', worker.UNIT]
RELOAD = ['systemctl', '--user', 'daemon-reload']
ENABLE = ['systemctl', '--user', 'enable', '--now', worker.UNIT]


class WorkerSetupTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(worker.paths, 'HOME', self.home))
        self.enterContext(mock.patch.dict(os.environ, {'HOME': str(self.home)}, clear=True))
        self.python = self.home / '.local/share/tether/friday-venv/bin/python'
        self.python.parent.mkdir(parents=True)
        self.python.touch()
        self.unit = self.home / '.config/systemd/user/tether-call.service'
        self.health = self.enterContext(mock.patch.object(worker, '_healthy', return_value=False))
        self.run = self.enterContext(mock.patch.object(worker, 'run', side_effect=self.systemctl))
        self.system, self.user = 'inactive', 'inactive'

    def systemctl(self, argv):
        if argv in (RELOAD, ENABLE):
            if argv == ENABLE:
                self.user = 'activating'
            return subprocess.CompletedProcess(argv, 0, '', '')
        if argv == SYSTEM_STATUS:
            state = self.system
        elif argv == USER_STATUS:
            state = self.user
        else:
            raise AssertionError(f'Unexpected command: {argv}')
        return subprocess.CompletedProcess(argv, 0 if state == 'active' else 3, state + '\n', '')

    def test_running_and_starting_distinguish_owner_and_health(self):
        for system, user, owner in (('activating', 'active', 'system'), ('inactive', 'active', 'user'),
                                    ('unknown', 'activating', 'user'), ('inactive', 'inactive', None)):
            with self.subTest(system=system, user=user):
                self.system, self.user = system, user
                self.health.return_value = True
                state = worker.worker_state()
                self.assertEqual((state['state'], state['owner']), ('running', owner))
                self.health.return_value = False
                state = worker.worker_state()
                self.assertEqual((state['state'], state['owner']), ('starting' if owner else 'stopped', owner))
                self.assertIsInstance(state['note'], str)

    def test_failed_stopped_and_manual_are_distinct(self):
        for user, expected in (('failed', 'failed'), ('unknown', 'stopped'), ('inactive', 'stopped'), ('', 'manual')):
            with self.subTest(user=user):
                self.user = user
                state = worker.worker_state()
                self.assertEqual((state['state'], state['owner']), (expected, None))
        for error in (FileNotFoundError(), subprocess.TimeoutExpired('systemctl', 10)):
            self.run.side_effect = error
            self.assertEqual(worker.worker_state()['state'], 'manual')

    def test_missing_friday_and_start_refusals(self):
        already = 'The speech worker already runs.'
        for state, message in (
                ('running', already), ('starting', already),
                ('no_friday', worker.NO_FRIDAY),
                ('manual', worker.MANUAL)):
            with self.subTest(state=state), mock.patch.object(worker, 'worker_state', return_value={'state': state}):
                with self.assertRaises(ValueError) as error:
                    worker.start_worker()
                self.assertEqual(str(error.exception), message)
        self.run.assert_not_called()
        self.assertFalse(self.unit.exists())
        self.python.unlink()
        self.assertEqual(worker.worker_state(), dict(state='no_friday', owner=None,
                                                     note=worker.NO_FRIDAY))

    def test_refuses_foreign_unit_without_writing_or_starting(self):
        self.unit.parent.mkdir(parents=True)
        foreign = '# A manually installed unit\n' + worker.MARKER + '\n'
        self.unit.write_text(foreign)
        with self.assertRaises(ValueError) as error:
            worker.start_worker()
        self.assertEqual(str(error.exception), 'A tether-call.service that Tether did not write exists. Start it with systemctl --user.')
        self.assertEqual(self.unit.read_text(), foreign)
        self.assertEqual(self.run.call_args_list, [mock.call(SYSTEM_STATUS), mock.call(USER_STATUS)])

    def test_default_unit_uses_systemd_home_when_tether_home_differs(self):
        system_home = self.home / 'system-home'
        os.environ['HOME'] = str(system_home)
        worker.start_worker()
        unit = system_home / '.config/systemd/user/tether-call.service'
        self.assertIn(f'ExecStart={self.python} ', unit.read_text())
        self.assertFalse(self.unit.exists())

    def test_writes_and_rewrites_marked_unit_at_xdg_path(self):
        os.environ['XDG_CONFIG_HOME'] = str(self.home / 'xdg-config')
        unit = self.home / 'xdg-config/systemd/user/tether-call.service'
        for _ in range(2):
            self.user = 'inactive'
            self.run.reset_mock()
            self.health.reset_mock()
            state = worker.start_worker()
            self.assertEqual((state['state'], state['owner']), ('starting', 'user'))
            self.assertEqual(self.health.call_count, 2)
            self.assertEqual(self.run.call_args_list, [mock.call(args) for args in
                             (SYSTEM_STATUS, USER_STATUS, RELOAD, ENABLE, SYSTEM_STATUS, USER_STATUS)])
            self.assertEqual(stat.S_IMODE(unit.stat().st_mode), 0o644)
            self.assertEqual(unit.read_text(), f'''{worker.MARKER}
[Unit]
Description=Tether urgent call speech worker
After=network.target tether-llm.service

[Service]
Environment=TETHER_REPO={worker.REPO}
Environment=TETHER_CALL_WORKER_PORT=7688
Environment=HF_HUB_OFFLINE=1
EnvironmentFile=-%h/.config/tether/friday.env
ExecStart={self.python} {worker.REPO}/server/call_worker.py
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
''')
            unit.write_text(worker.MARKER + '\nold contents')
        self.assertFalse(self.unit.exists())

    def test_unit_uses_the_servers_worker_port(self):
        with mock.patch.dict(os.environ, {'TETHER_CALL_WORKER_PORT': '7790'}):
            worker.start_worker()
        unit = Path(os.environ.get('XDG_CONFIG_HOME') or Path(os.environ['HOME']) / '.config') / 'systemd/user/tether-call.service'
        self.assertIn('Environment=TETHER_CALL_WORKER_PORT=7790\n', unit.read_text())

    def test_managed_unit_uses_current_only_for_the_running_release(self):
        base = self.home / '.local/share/tether'
        repo = base / 'releases/r1'
        repo.mkdir(parents=True)
        current = base / 'current'
        with mock.patch.object(worker, 'REPO', repo):
            for target, expected in ((repo, current), (base / 'releases/r2', repo)):
                with self.subTest(target=target):
                    current.unlink(missing_ok=True)
                    target.mkdir(exist_ok=True)
                    current.symlink_to(target)
                    self.user = 'inactive'
                    worker.start_worker()
                    unit = self.unit.read_text()
                    self.assertIn(f'Environment=TETHER_REPO={expected}\n', unit)
                    self.assertIn(f'ExecStart={self.python} {expected}/server/call_worker.py\n', unit)

    def test_start_command_failures_do_not_report_success(self):
        for failure in (RELOAD, ENABLE):
            with self.subTest(failure=failure):
                self.run.reset_mock(side_effect=True)
                self.run.side_effect = lambda args: (subprocess.CompletedProcess(args, 1, '', 'error')
                                                     if args == failure else self.systemctl(args))
                with self.assertRaises(ValueError) as error:
                    worker.start_worker()
                self.assertEqual(str(error.exception), worker.START_ERROR)
                self.assertEqual(self.run.call_args.args[0], failure)

    def test_invalid_paths_are_refused_before_writing(self):
        for base in ('has space', 'has%specifier', 'has\nnewline'):
            with self.subTest(base=base):
                for target, value in (('REPO', self.home / base), ('_python', lambda: self.home / base / 'bin/python')):
                    with mock.patch.object(worker, target, value), \
                         mock.patch.object(worker, 'worker_state', return_value={'state': 'stopped'}), \
                         self.assertRaisesRegex(ValueError, 'spaces, % or control characters'):
                        worker.start_worker()
        self.assertFalse(self.unit.exists())


class SystemctlTests(unittest.TestCase):
    def test_subprocess_uses_fixed_options(self):
        with mock.patch.object(worker.subprocess, 'run') as run:
            worker.run(SYSTEM_STATUS)
        run.assert_called_once_with(SYSTEM_STATUS, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                    errors='replace', timeout=10)

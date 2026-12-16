"""Post-start watcher for Antigravity tabs launched with --sandbox (B1514)."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import io
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import agents
import agy_sandbox_watch
import antigravity
import antigravity_provider
import attention
import procinfo
import server

FIXTURES = Path(__file__).with_name('fixtures') / 'antigravity_1.5.31_sandbox'


def _make_fake_proc(root, pid, *, comm='agy', argv, start_ticks='1000', uptime='100.0 0.0', fds=None):
    """Build a fake Linux /proc/<pid> directory usable with procinfo helpers."""
    proc = Path(root)
    (proc / 'uptime').write_text(uptime, encoding='utf-8')
    pdir = proc / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / 'comm').write_text(comm + '\n', encoding='utf-8')
    (pdir / 'cmdline').write_bytes(b'\0'.join(a.encode('utf-8') for a in argv) + b'\0')
    # stat fields after "(comm) ": state(0), ppid(1), ..., start_ticks(19).
    fields = ['S', '1'] + ['0'] * 17 + [str(start_ticks)]
    (pdir / 'stat').write_text(f'{pid} ({comm}) ' + ' '.join(fields) + '\n', encoding='utf-8')
    fd_dir = pdir / 'fd'
    fd_dir.mkdir(exist_ok=True)
    for fd_num, target in (fds or {}).items():
        os.symlink(str(target), fd_dir / str(fd_num))
    return proc


class ParserAndFlagTests(unittest.TestCase):
    def test_fixture_healthy_log_does_not_false_positive_on_prompt_or_settings(self):
        text = (FIXTURES / 'cli-20261216_091620.log').read_text(encoding='utf-8')
        self.assertEqual(agy_sandbox_watch.parse_pid_lines(text), {42001})
        self.assertIsNone(agy_sandbox_watch.parse_sandbox_unavailable(text))

    def test_fixture_failing_tui_and_acp_logs_parse_exact_pid_and_reason(self):
        tui = (FIXTURES / 'cli-20261216_091625.log').read_text(encoding='utf-8')
        self.assertEqual(agy_sandbox_watch.parse_pid_lines(tui), {42002})
        reason = agy_sandbox_watch.parse_sandbox_unavailable(tui)
        self.assertTrue(reason.startswith('AppArmor restricts unprivileged user namespaces'))

        acp = (FIXTURES / 'acp-server-20261216_091630-42003.log').read_text(encoding='utf-8')
        self.assertEqual(agy_sandbox_watch.parse_pid_lines(acp), {42003})
        self.assertEqual(agy_sandbox_watch.parse_sandbox_unavailable(acp), 'user namespaces disabled')

    def test_process_flags_parses_tui_acp_and_ignores_prompt_or_non_agy(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp) / 'proc'
            proc.mkdir()
            _make_fake_proc(proc, 101, argv=[
                'agy', '--mode', 'auto', '--settings', '{"showFeedbackSurvey":false}',
                '--dangerously-skip-permissions', '--sandbox', '-i', 'hello',
            ])
            _make_fake_proc(proc, 102, argv=[
                '/srv/bin/agy', 'acp', '--disable-telemetry', '--dangerously-skip-permissions', '--sandbox',
            ])
            # Prompt after -i mentions --sandbox, but real flags do not include it.
            _make_fake_proc(proc, 103, argv=[
                'agy', '--mode', 'auto', '-i', '--dangerously-skip-permissions --sandbox',
            ])
            # Explicit --sandbox=false disables it.
            _make_fake_proc(proc, 104, argv=[
                'agy', '--dangerously-skip-permissions', '--sandbox', '--sandbox=false',
            ])
            # Subcommand usage is ignored.
            _make_fake_proc(proc, 105, argv=['agy', 'usage', '--json'])
            # Non-agy python ACP host is ignored.
            _make_fake_proc(proc, 106, comm='python3', argv=['python3', 'agy_acp_host.py', '--sandbox'])
            # Flags after `--` are ignored.
            _make_fake_proc(proc, 107, argv=['agy', '--', '--dangerously-skip-permissions', '--sandbox'])

            with mock.patch.object(procinfo, 'DARWIN', False):
                self.assertEqual(
                    agy_sandbox_watch.process_flags(101, proc=proc),
                    {'sandbox': True, 'dangerously_skip_permissions': True, 'acp': False},
                )
                self.assertEqual(
                    agy_sandbox_watch.process_flags(102, proc=proc),
                    {'sandbox': True, 'dangerously_skip_permissions': True, 'acp': True},
                )
                self.assertEqual(
                    agy_sandbox_watch.process_flags(103, proc=proc),
                    {'sandbox': False, 'dangerously_skip_permissions': False, 'acp': False},
                )
                self.assertEqual(
                    agy_sandbox_watch.process_flags(104, proc=proc),
                    {'sandbox': False, 'dangerously_skip_permissions': True, 'acp': False},
                )
                self.assertIsNone(agy_sandbox_watch.process_flags(105, proc=proc))
                self.assertIsNone(agy_sandbox_watch.process_flags(106, proc=proc))
                self.assertEqual(
                    agy_sandbox_watch.process_flags(107, proc=proc),
                    {'sandbox': False, 'dangerously_skip_permissions': False, 'acp': False},
                )

    def test_notice_sanitizes_control_chars_and_caps_length(self):
        long_reason = 'AppArmor\tblocked\n' + ('x' * 300)
        notice = agy_sandbox_watch.sandbox_failed_notice(long_reason, auto_approved=True)
        self.assertTrue(notice.startswith(agy_sandbox_watch.SANDBOX_FAILED_PREFIX))
        self.assertNotIn('\t', notice)
        self.assertNotIn('\n', notice)
        self.assertIn('unsandboxed and auto-approved', notice)
        self.assertLessEqual(len(notice), 290)

        unchecked = agy_sandbox_watch.sandbox_unchecked_notice(long_reason)
        self.assertTrue(unchecked.startswith(agy_sandbox_watch.SANDBOX_UNCHECKED_PREFIX))
        self.assertNotIn('\t', unchecked)
        self.assertNotIn('\n', unchecked)
        self.assertLessEqual(len(unchecked), 250)

        ask = agy_sandbox_watch.sandbox_failed_alert_text(long_reason, auto_approved=True)
        self.assertLessEqual(len(ask), 160)


class BindLogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.agy_root = self.root / 'agy-home'
        self.log_dir = self.agy_root / 'log'
        self.log_dir.mkdir(parents=True)
        self.proc = self.root / 'proc'
        self.proc.mkdir()

    def test_binds_by_open_fd_ignoring_cli_log_symlink_and_other_tabs(self):
        other_log = self.log_dir / 'cli-20261216_091620.log'
        own_log = self.log_dir / 'cli-20261216_091625.log'
        shutil.copy(FIXTURES / 'cli-20261216_091620.log', other_log)
        shutil.copy(FIXTURES / 'cli-20261216_091625.log', own_log)
        # cli.log points to the OTHER tab's log; bind_log must never use cli.log.
        os.symlink('log/cli-20261216_091620.log', self.agy_root / 'cli.log')

        _make_fake_proc(self.proc, 42002, argv=['agy', '--dangerously-skip-permissions', '--sandbox'],
                        start_ticks='9000', fds={1: own_log, 2: own_log})
        with mock.patch.object(procinfo, 'DARWIN', False):
            status, bound = agy_sandbox_watch.bind_log(42002, '9000', self.agy_root, proc=self.proc)
        self.assertEqual(status, 'bound')
        self.assertEqual(bound.path.resolve(), own_log.resolve())

    def test_refuses_shared_log_with_two_pids_same_second_collision(self):
        shared = self.log_dir / 'cli-20261216_091625.log'
        shared.write_text(
            (FIXTURES / 'cli-20261216_091625.log').read_text(encoding='utf-8')
            + 'I1216 09:16:25.999999      45 server.go:3502] Starting language server process with pid 49999\n',
            encoding='utf-8',
        )
        _make_fake_proc(self.proc, 42002, argv=['agy', '--dangerously-skip-permissions', '--sandbox'],
                        start_ticks='9000', fds={1: shared, 2: shared})
        with mock.patch.object(procinfo, 'DARWIN', False):
            status, detail = agy_sandbox_watch.bind_log(42002, '9000', self.agy_root, proc=self.proc)
        self.assertEqual(status, 'ambiguous')
        self.assertIn('another agy PID', detail)

    def test_refuses_symlinked_log_file_and_symlinked_log_dir(self):
        real_log = self.root / 'outside.log'
        shutil.copy(FIXTURES / 'cli-20261216_091625.log', real_log)
        link_log = self.log_dir / 'cli-20261216_091625.log'
        os.symlink(real_log, link_log)
        _make_fake_proc(self.proc, 42002, argv=['agy', '--dangerously-skip-permissions', '--sandbox'],
                        start_ticks='9000', fds={1: link_log})
        with mock.patch.object(procinfo, 'DARWIN', False):
            status, detail = agy_sandbox_watch.bind_log(42002, '9000', self.agy_root, proc=self.proc)
        self.assertEqual(status, 'ambiguous')
        self.assertIn('symlink', detail)

        # Symlinked log directory itself must also be refused.
        other_root = self.root / 'symlink-root'
        other_root.mkdir()
        os.symlink(self.log_dir, other_root / 'log')
        with mock.patch.object(procinfo, 'DARWIN', False):
            status2, _ = agy_sandbox_watch.bind_log(42002, '9000', other_root, proc=self.proc)
        self.assertEqual(status2, 'ambiguous')

    def test_fallback_directory_scan_binds_acp_log_and_rejects_recycled_old_log(self):
        # Process started at uptime=100s, start_ticks=9900 (99s -> 1s ago when CLK_TCK=100).
        now = 1_796_900_000.0
        acp_log = self.log_dir / 'acp-server-20261216_091630-42003.log'
        shutil.copy(FIXTURES / 'acp-server-20261216_091630-42003.log', acp_log)
        os.utime(acp_log, (now, now))
        _make_fake_proc(self.proc, 42003,
                        argv=['agy', 'acp', '--dangerously-skip-permissions', '--sandbox'],
                        start_ticks='9900', uptime='100.0 0.0', fds={})
        with mock.patch.object(procinfo, 'DARWIN', False), \
                mock.patch.object(os, 'sysconf', return_value=100):
            status, bound = agy_sandbox_watch.bind_log(
                42003, '9900', self.agy_root, acp=True, proc=self.proc, wall_clock=lambda: now,
            )
        self.assertEqual(status, 'bound')
        self.assertEqual(bound.path.resolve(), acp_log.resolve())

        # Backdate the log to 1 hour before process start: recycled PID must NOT match.
        os.utime(acp_log, (now - 3600, now - 3600))
        with mock.patch.object(procinfo, 'DARWIN', False), \
                mock.patch.object(os, 'sysconf', return_value=100):
            status_old, _ = agy_sandbox_watch.bind_log(
                42003, '9900', self.agy_root, acp=True, proc=self.proc, wall_clock=lambda: now,
            )
        self.assertEqual(status_old, 'pending')

    def test_gone_when_process_start_changes(self):
        own_log = self.log_dir / 'cli-20261216_091625.log'
        shutil.copy(FIXTURES / 'cli-20261216_091625.log', own_log)
        _make_fake_proc(self.proc, 42002, argv=['agy', '--dangerously-skip-permissions', '--sandbox'],
                        start_ticks='9999', fds={1: own_log})
        with mock.patch.object(procinfo, 'DARWIN', False):
            status, _ = agy_sandbox_watch.bind_log(42002, '9000', self.agy_root, proc=self.proc)
        self.assertEqual(status, 'gone')

    def test_fallback_scandir_filters_cli_logs_by_name_timestamp_before_stat(self):
        import time as _time
        now = 1_796_900_000.0
        proc_start_sec = now - 1.0
        # Populate 40 historical cli logs from months earlier that must never be stat'd.
        for idx in range(40):
            old = self.log_dir / f'cli-20260101_0000{idx:02d}.log'
            old.write_text('old\n', encoding='utf-8')
        local_name = 'cli-' + _time.strftime('%Y%m%d_%H%M%S', _time.localtime(proc_start_sec)) + '.log'
        own_log = self.log_dir / local_name
        shutil.copy(FIXTURES / 'cli-20261216_091625.log', own_log)
        os.utime(own_log, (now, now))
        _make_fake_proc(self.proc, 42002, argv=['agy', '--dangerously-skip-permissions', '--sandbox'],
                        start_ticks='9900', uptime='100.0 0.0', fds={})

        statted = []
        real_scandir = os.scandir

        class _SpyEntry:
            def __init__(self, inner):
                self._inner = inner
                self.name = inner.name
                self.path = inner.path

            def is_symlink(self):
                return self._inner.is_symlink()

            def stat(self, *, follow_symlinks=True):
                statted.append(self.name)
                return self._inner.stat(follow_symlinks=follow_symlinks)

        class _SpyScan:
            def __init__(self, path):
                self._cm = real_scandir(path)

            def __enter__(self):
                return (_SpyEntry(e) for e in self._cm.__enter__())

            def __exit__(self, *exc):
                return self._cm.__exit__(*exc)

        with mock.patch.object(procinfo, 'DARWIN', False), \
                mock.patch.object(os, 'sysconf', return_value=100), \
                mock.patch.object(agy_sandbox_watch.os, 'scandir', side_effect=_SpyScan):
            status, bound = agy_sandbox_watch.bind_log(
                42002, '9900', self.agy_root, acp=False, proc=self.proc, wall_clock=lambda: now,
            )
        self.assertEqual(status, 'bound')
        self.assertEqual(bound.path.name, local_name)
        self.assertEqual(statted, [local_name])

        # Also verify a UTC-stamped cli log matches without stat'ing historical logs.
        own_log.unlink()
        utc_name = 'cli-' + _time.strftime('%Y%m%d_%H%M%S', _time.gmtime(proc_start_sec)) + '.log'
        utc_log = self.log_dir / utc_name
        shutil.copy(FIXTURES / 'cli-20261216_091625.log', utc_log)
        os.utime(utc_log, (now, now))
        statted.clear()
        with mock.patch.object(procinfo, 'DARWIN', False), \
                mock.patch.object(os, 'sysconf', return_value=100), \
                mock.patch.object(agy_sandbox_watch.os, 'scandir', side_effect=_SpyScan):
            status_utc, bound_utc = agy_sandbox_watch.bind_log(
                42002, '9900', self.agy_root, acp=False, proc=self.proc, wall_clock=lambda: now,
            )
        self.assertEqual(status_utc, 'bound')
        self.assertEqual(bound_utc.path.name, utc_name)
        self.assertEqual(statted, [utc_name])


class WatcherEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.agy_root = self.root / 'agy-home'
        self.log_dir = self.agy_root / 'log'
        self.log_dir.mkdir(parents=True)
        self.proc = self.root / 'proc'
        self.proc.mkdir()
        self.now = 1000.0
        self.wall = 1_796_900_000.0
        self.store = attention.Attention(path=self.root / 'attention.json', clock=lambda: self.wall)
        self.pushes = []
        self.run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
        self.invalidated = 0
        self.err = io.StringIO()

        def on_notice():
            self.invalidated += 1

        self.watcher = agy_sandbox_watch.Watcher(
            run=self.run,
            raise_alert=self.store.raise_alert,
            notify=lambda payload, urgent: self.pushes.append((payload, urgent)),
            delivery=lambda: {'urgent': 'sound', 'important': 'sound', 'low': 'off'},
            was_alerted=self.store.was_alerted,
            on_notice_set=on_notice,
            clock=lambda: self.now,
            wall_clock=lambda: self.wall,
            stderr=self.err,
            proc=self.proc,
            bind_timeout=10.0,
            max_initial_age=120.0,
        )

    def _entry(self, *, pane='%51', pid=42002, start='9900', thread='pending-42002-9900',
               pending=True, channel=None, notice=None, notice_proc=None):
        entry = {
            'id': pane,
            'label': 'tether:1.0',
            'pane_name': 'Worker tab',
            'agent': 'antigravity',
            'owner_pid': pid,
            'process_start': start,
            'agy_root': str(self.agy_root),
            'thread': thread,
            'pending_conversation': pending,
            'writable': True,
        }
        if channel:
            entry['agent_channel'] = channel
        if notice is not None:
            entry['agy_launch_notice'] = notice
        if notice_proc is not None:
            entry['agy_launch_notice_proc'] = notice_proc
        return entry

    def _tmux_argvs(self):
        return [call.args[0] for call in self.run.call_args_list]

    def test_detects_post_start_failure_alerts_once_and_survives_pending_to_real_thread(self):
        own_log = self.log_dir / 'cli-20261216_091625.log'
        # Start with header only (before the 3 s sandbox probe logs the failure).
        lines = (FIXTURES / 'cli-20261216_091625.log').read_text(encoding='utf-8').splitlines(keepends=True)
        own_log.write_text(''.join(lines[:4]), encoding='utf-8')
        _make_fake_proc(self.proc, 42002,
                        argv=['agy', '--mode', 'auto', '--dangerously-skip-permissions', '--sandbox'],
                        start_ticks='9900', uptime='100.0 0.0', fds={1: own_log, 2: own_log})
        entry = self._entry()

        with mock.patch.object(procinfo, 'DARWIN', False), mock.patch.object(os, 'sysconf', return_value=100):
            self.watcher.observe([entry], loud_panes={'%51'})
            self.assertEqual(self.pushes, [])
            self.assertEqual(self.run.call_count, 0)

            # 3 s later, agy logs `Terminal sandbox unavailable`.
            self.now += 3.0
            with own_log.open('a', encoding='utf-8') as stream:
                stream.write(''.join(lines[4:]))
            self.watcher.observe([entry], loud_panes={'%51'})

            # Must have set @agy_launch_notice + @agy_launch_notice_proc, invalidated cache, raised urgent Needs you ask, and sent /chat/open/51 push.
            argvs = self._tmux_argvs()
            self.assertEqual(len(argvs), 2)
            self.assertIn('@agy_launch_notice', argvs[0])
            notice = argvs[0][-1]
            self.assertTrue(notice.startswith(agy_sandbox_watch.SANDBOX_FAILED_PREFIX))
            self.assertIn('unsandboxed and auto-approved', notice)
            self.assertIn('@agy_launch_notice_proc', argvs[1])
            self.assertEqual(argvs[1][-1], '42002:9900')
            self.assertEqual(self.invalidated, 1)
            self.assertIn('agy sandbox watch: pane %51 (pid 42002):', self.err.getvalue())

            self.assertEqual(len(self.pushes), 1)
            payload, urgent = self.pushes[0]
            self.assertTrue(urgent)
            self.assertEqual(payload['priority'], 'urgent')
            self.assertEqual(payload['url'], '/chat/open/51')
            self.assertEqual(payload['session'], '%51')
            self.assertIn('unsandboxed and auto-approved', payload['body'])

            # Attention ask is visible immediately while pending_conversation is True.
            ask = self.store.ask('%51', 'pending-42002-9900')
            self.assertIsNotNone(ask)
            self.assertEqual(ask['kind'], 'alert')
            self.assertTrue(ask['urgent'])

            # Next tick: agy creates a real conversation UUID. Attention.observe adopts it without dropping the alert!
            real_entry = self._entry(thread='conv-uuid-1', pending=False)
            self.store.observe([real_entry], lambda _: {'state': 'Idle'}, lambda _: ('Done\nNeeds you: no', 't1'))
            adopted = self.store.ask('%51', 'conv-uuid-1')
            self.assertIsNotNone(adopted)
            self.assertEqual(adopted['kind'], 'alert')
            self.assertEqual(adopted['thread'], 'conv-uuid-1')

            # Another watcher tick must NOT double-alert.
            self.now += 2.0
            self.watcher.observe([real_entry], loud_panes={'%51'})
            self.assertEqual(len(self.pushes), 1)
            self.assertEqual(self.run.call_count, 2)

            # Even a brand new Watcher (simulating a Tether server restart) must NOT double-alert the same process.
            restarted = agy_sandbox_watch.Watcher(
                run=self.run, raise_alert=self.store.raise_alert,
                notify=lambda payload, urgent: self.pushes.append((payload, urgent)),
                was_alerted=self.store.was_alerted, clock=lambda: self.now, wall_clock=lambda: self.wall,
                stderr=self.err, proc=self.proc,
            )
            restarted.observe([real_entry], loud_panes={'%51'})
            self.assertEqual(len(self.pushes), 1)

            # Marking Handled clears the alert ask cleanly.
            self.assertIsNotNone(self.store.act('%51', 'conv-uuid-1', 'handled', ask_id=adopted['id']))
            self.assertIsNone(self.store.ask('%51', 'conv-uuid-1'))

    def test_test_tab_sets_notice_and_logs_without_push_or_needs_you(self):
        own_log = self.log_dir / 'cli-20261216_091625.log'
        shutil.copy(FIXTURES / 'cli-20261216_091625.log', own_log)
        _make_fake_proc(self.proc, 42002,
                        argv=['agy', '--mode', 'auto', '--dangerously-skip-permissions', '--sandbox'],
                        start_ticks='9900', uptime='100.0 0.0', fds={1: own_log})
        entry = self._entry(pane='%52')
        with mock.patch.object(procinfo, 'DARWIN', False), mock.patch.object(os, 'sysconf', return_value=100):
            self.watcher.observe([entry], loud_panes=set())  # %52 is a test tab (not in loud_panes)
        argvs = self._tmux_argvs()
        self.assertEqual(len(argvs), 2)
        self.assertIn('@agy_launch_notice', argvs[0])
        self.assertTrue(argvs[0][-1].startswith(agy_sandbox_watch.SANDBOX_FAILED_PREFIX))
        self.assertEqual(self.pushes, [])
        self.assertIsNone(self.store.ask('%52', 'pending-42002-9900'))

    def test_refuses_to_guess_and_sets_quiet_notice_when_no_log_ties_within_bind_timeout(self):
        # Put a failing log for a DIFFERENT pid in log_dir and point cli.log at it!
        other_log = self.log_dir / 'cli-20261216_091625.log'
        shutil.copy(FIXTURES / 'cli-20261216_091625.log', other_log)
        os.utime(other_log, (self.wall, self.wall))
        os.symlink('log/cli-20261216_091625.log', self.agy_root / 'cli.log')

        # Watched process has PID 45555 with NO matching log.
        _make_fake_proc(self.proc, 45555,
                        argv=['agy', '--mode', 'auto', '--dangerously-skip-permissions', '--sandbox'],
                        start_ticks='9900', uptime='100.0 0.0', fds={})
        entry = self._entry(pane='%53', pid=45555, thread='pending-45555-9900')
        with mock.patch.object(procinfo, 'DARWIN', False), mock.patch.object(os, 'sysconf', return_value=100):
            self.watcher.observe([entry], loud_panes={'%53'})
            self.now += 11.0  # past bind_timeout=10.0
            self.watcher.observe([entry], loud_panes={'%53'})
        self.assertEqual(self.pushes, [])
        self.assertIsNone(self.store.ask('%53', 'pending-45555-9900'))
        argvs = self._tmux_argvs()
        self.assertEqual(len(argvs), 2)
        self.assertIn('@agy_launch_notice', argvs[0])
        self.assertTrue(argvs[0][-1].startswith(agy_sandbox_watch.SANDBOX_UNCHECKED_PREFIX))
        self.assertIn('within 10s', argvs[0][-1])
        self.assertIn('@agy_launch_notice_proc', argvs[1])
        self.assertEqual(argvs[1][-1], '45555:9900')
        self.assertIn('could not tie a log to pane %53 (pid 45555)', self.err.getvalue())

    def test_late_same_second_collision_stops_watching_with_quiet_notice_and_no_alert(self):
        own_log = self.log_dir / 'cli-20261216_091625.log'
        own_log.write_text(
            'I1216 09:16:25.100045      45 server.go:3502] Starting language server process with pid 42002\n',
            encoding='utf-8',
        )
        _make_fake_proc(self.proc, 42002,
                        argv=['agy', '--mode', 'auto', '--dangerously-skip-permissions', '--sandbox'],
                        start_ticks='9900', uptime='100.0 0.0', fds={1: own_log})
        entry = self._entry(pane='%54')
        with mock.patch.object(procinfo, 'DARWIN', False), mock.patch.object(os, 'sysconf', return_value=100):
            self.watcher.observe([entry], loud_panes={'%54'})
            # Another agy process writes its startup line and failure into the same log!
            with own_log.open('a', encoding='utf-8') as stream:
                stream.write(
                    'I1216 09:16:25.500000      45 server.go:3502] Starting language server process with pid 49999\n'
                    'W1216 09:16:28.000000     225 store.go:34] Terminal sandbox unavailable: other process\n'
                )
            self.now += 3.0
            self.watcher.observe([entry], loud_panes={'%54'})
        self.assertEqual(self.pushes, [])
        self.assertIsNone(self.store.ask('%54', 'pending-42002-9900'))
        argvs = self._tmux_argvs()
        self.assertEqual(len(argvs), 2)
        self.assertIn('@agy_launch_notice', argvs[0])
        self.assertTrue(argvs[0][-1].startswith(agy_sandbox_watch.SANDBOX_UNCHECKED_PREFIX))
        self.assertIn('shared with agy pid 49999', argvs[0][-1])
        self.assertIn('shared with agy pid 49999', self.err.getvalue())

    def test_healthy_tab_quoting_phrase_in_prompt_never_alerts(self):
        own_log = self.log_dir / 'cli-20261216_091620.log'
        shutil.copy(FIXTURES / 'cli-20261216_091620.log', own_log)
        _make_fake_proc(self.proc, 42001,
                        argv=['agy', '--mode', 'auto', '--dangerously-skip-permissions', '--sandbox'],
                        start_ticks='9900', uptime='100.0 0.0', fds={1: own_log})
        entry = self._entry(pane='%55', pid=42001, thread='conv-ok', pending=False)
        with mock.patch.object(procinfo, 'DARWIN', False), mock.patch.object(os, 'sysconf', return_value=100):
            self.watcher.observe([entry], loud_panes={'%55'})
        self.assertEqual(self.pushes, [])
        self.assertEqual(self.run.call_count, 0)

    def test_non_sandbox_tab_is_not_watched(self):
        own_log = self.log_dir / 'cli-20261216_091625.log'
        shutil.copy(FIXTURES / 'cli-20261216_091625.log', own_log)
        _make_fake_proc(self.proc, 42002, argv=['agy', '--mode', 'auto'],
                        start_ticks='9900', uptime='100.0 0.0', fds={1: own_log})
        entry = self._entry(pane='%56')
        with mock.patch.object(procinfo, 'DARWIN', False), mock.patch.object(os, 'sysconf', return_value=100):
            self.watcher.observe([entry], loud_panes={'%56'})
        self.assertEqual(self.pushes, [])
        self.assertEqual(self.run.call_count, 0)

    def test_alert_tolerates_one_tick_flicker_and_clears_after_restart(self):
        self.store.raise_alert('%57', 'conv-1', 'Sandbox failed', process_key='42002:9900', urgent=True)
        self.assertIsNotNone(self.store.ask('%57', 'conv-1'))
        orig_entry = self._entry(pane='%57', pid=42002, start='9900', thread='conv-1', pending=False)
        restarted_entry = self._entry(pane='%57', pid=43000, start='12000', thread='conv-1', pending=False)

        # Single-tick owner_pid flicker (e.g. ACP host PID) keeps both the alert and was_alerted.
        self.store.observe([restarted_entry], lambda _: {'state': 'Idle'}, lambda _: ('', None))
        self.assertIsNotNone(self.store.ask('%57', 'conv-1'))
        self.assertTrue(self.store.was_alerted('%57', '42002:9900'))

        # Returning to the original process resets the flicker counter.
        self.store.observe([orig_entry], lambda _: {'state': 'Idle'}, lambda _: ('', None))
        self.assertIsNotNone(self.store.ask('%57', 'conv-1'))

        # Single-tick missing pane also keeps the alert.
        self.store.observe([], lambda _: {'state': 'Idle'}, lambda _: ('', None))
        self.assertIsNotNone(self.store.ask('%57', 'conv-1'))
        self.store.observe([orig_entry], lambda _: {'state': 'Idle'}, lambda _: ('', None))

        # Two consecutive ticks with a new process clear the alert and was_alerted.
        self.store.observe([restarted_entry], lambda _: {'state': 'Idle'}, lambda _: ('', None))
        self.assertIsNotNone(self.store.ask('%57', 'conv-1'))
        self.store.observe([restarted_entry], lambda _: {'state': 'Idle'}, lambda _: ('', None))
        self.assertIsNone(self.store.ask('%57', 'conv-1'))
        self.assertFalse(self.store.was_alerted('%57', '42002:9900'))

    def test_refusal_notices_for_same_second_bind_and_old_tab_at_restart(self):
        # 1. Same-second collision during bind_log -> quiet notice, no alert/push.
        shared = self.log_dir / 'cli-20261216_091625.log'
        shared.write_text(
            (FIXTURES / 'cli-20261216_091625.log').read_text(encoding='utf-8')
            + 'I1216 09:16:25.999999      45 server.go:3502] Starting language server process with pid 49999\n',
            encoding='utf-8',
        )
        _make_fake_proc(self.proc, 42002,
                        argv=['agy', '--mode', 'auto', '--dangerously-skip-permissions', '--sandbox'],
                        start_ticks='9900', uptime='100.0 0.0', fds={1: shared})
        entry = self._entry(pane='%62', pid=42002, start='9900', thread='conv-c', pending=False)
        with mock.patch.object(procinfo, 'DARWIN', False), mock.patch.object(os, 'sysconf', return_value=100):
            self.watcher.observe([entry], loud_panes={'%62'})
        self.assertEqual(self.pushes, [])
        self.assertIsNone(self.store.ask('%62', 'conv-c'))
        argvs = self._tmux_argvs()
        self.assertEqual(len(argvs), 2)
        self.assertTrue(argvs[0][-1].startswith(agy_sandbox_watch.SANDBOX_UNCHECKED_PREFIX))
        self.assertIn('another agy PID', argvs[0][-1])

        # 2. Tab older than 120s at server restart -> logs + sets quiet notice, no alert/push.
        self.run.reset_mock()
        _make_fake_proc(self.proc, 42009,
                        argv=['agy', '--mode', 'auto', '--dangerously-skip-permissions', '--sandbox'],
                        start_ticks='100', uptime='500.0 0.0', fds={})
        old_entry = self._entry(pane='%63', pid=42009, start='100', thread='conv-old', pending=False)
        with mock.patch.object(procinfo, 'DARWIN', False), mock.patch.object(os, 'sysconf', return_value=100):
            self.watcher.observe([old_entry], loud_panes={'%63'})
        self.assertEqual(self.pushes, [])
        self.assertIsNone(self.store.ask('%63', 'conv-old'))
        argvs = self._tmux_argvs()
        self.assertEqual(len(argvs), 2)
        self.assertTrue(argvs[0][-1].startswith(agy_sandbox_watch.SANDBOX_UNCHECKED_PREFIX))
        self.assertIn('more than 120s', argvs[0][-1])
        self.assertIn('more than 120s', self.err.getvalue())

        # 3. Old tab that ALREADY carries a real Sandbox failed notice must NOT be overwritten on restart.
        self.run.reset_mock()
        existing_fail = agy_sandbox_watch.sandbox_failed_notice('AppArmor blocked')
        old_failed = self._entry(pane='%64', pid=42009, start='100', thread='conv-old2', pending=False,
                                 notice=existing_fail, notice_proc='42009:100')
        with mock.patch.object(procinfo, 'DARWIN', False), mock.patch.object(os, 'sysconf', return_value=100):
            self.watcher.observe([old_failed], loud_panes={'%64'})
        self.assertEqual(self.run.call_count, 0)

    def test_stale_notice_cleared_after_manual_relaunch_and_kept_on_flicker(self):
        stale = agy_sandbox_watch.sandbox_failed_notice('AppArmor blocked')
        # Case A: old pid 42002 exited (not in /proc), new healthy non-sandbox agy 43000 runs in same pane.
        _make_fake_proc(self.proc, 43000, argv=['agy', '--mode', 'auto'],
                        start_ticks='12000', uptime='200.0 0.0', fds={})
        entry = self._entry(pane='%65', pid=43000, start='12000', thread='conv-new', pending=False,
                            notice=stale, notice_proc='42002:9900')
        with mock.patch.object(procinfo, 'DARWIN', False), mock.patch.object(os, 'sysconf', return_value=100):
            self.watcher.observe([entry], loud_panes={'%65'})
        argvs = self._tmux_argvs()
        self.assertEqual(len(argvs), 2)
        self.assertEqual(argvs[0][-3:], ['-t', '%65', '@agy_launch_notice'])
        self.assertIn('-u', argvs[0])
        self.assertEqual(argvs[1][-3:], ['-t', '%65', '@agy_launch_notice_proc'])
        self.assertIn('-u', argvs[1])

        # Case B: ACP host PID flicker (process_flags returns None) must NOT clear the notice.
        self.run.reset_mock()
        _make_fake_proc(self.proc, 42002,
                        argv=['agy', '--mode', 'auto', '--dangerously-skip-permissions', '--sandbox'],
                        start_ticks='9900', uptime='200.0 0.0', fds={})
        _make_fake_proc(self.proc, 42000, comm='python3', argv=['python3', 'agy_acp_host.py'],
                        start_ticks='9890', uptime='200.0 0.0', fds={})
        flicker_entry = self._entry(pane='%66', pid=42000, start='9890', thread='conv-acp', pending=False,
                                    channel='acp', notice=stale, notice_proc='42002:9900')
        with mock.patch.object(procinfo, 'DARWIN', False), mock.patch.object(os, 'sysconf', return_value=100):
            self.watcher.observe([flicker_entry], loud_panes={'%66'})
        self.assertEqual(self.run.call_count, 0)

        # Case C: Default-fallback notice is owned by launch paths and is NOT cleared by the watcher.
        self.run.reset_mock()
        default_notice = 'Started in Default: AppArmor blocked'
        entry_default = self._entry(pane='%65', pid=43000, start='12000', thread='conv-new', pending=False,
                                    notice=default_notice)
        with mock.patch.object(procinfo, 'DARWIN', False), mock.patch.object(os, 'sysconf', return_value=100):
            self.watcher.observe([entry_default], loud_panes={'%65'})
        self.assertEqual(self.run.call_count, 0)

        # Case D: Legacy watch notice without @agy_launch_notice_proc while old process is still alive
        # waits for 2 consecutive ticks of the new process before clearing.
        self.run.reset_mock()
        _make_fake_proc(self.proc, 42010,
                        argv=['agy', '--mode', 'auto', '--dangerously-skip-permissions', '--sandbox'],
                        start_ticks='9900', uptime='200.0 0.0', fds={})
        _make_fake_proc(self.proc, 42011, argv=['agy', '--mode', 'auto'],
                        start_ticks='12000', uptime='200.0 0.0', fds={})
        old_p = self._entry(pane='%70', pid=42010, start='9900', thread='conv-leg', pending=False, notice=stale)
        new_p = self._entry(pane='%70', pid=42011, start='12000', thread='conv-leg', pending=False, notice=stale)
        with mock.patch.object(procinfo, 'DARWIN', False), mock.patch.object(os, 'sysconf', return_value=100):
            self.watcher.observe([old_p], loud_panes={'%70'})
            self.assertEqual(self.run.call_count, 0)
            # Tick 1 of new process while old is still alive -> wait 1 tick.
            self.watcher.observe([new_p], loud_panes={'%70'})
            self.assertEqual(self.run.call_count, 0)
            # Tick 2 of new process -> clears stale notice!
            self.watcher.observe([new_p], loud_panes={'%70'})
        argvs = self._tmux_argvs()
        self.assertEqual(len(argvs), 2)
        self.assertIn('-u', argvs[0])
        self.assertIn('@agy_launch_notice', argvs[0])

    def test_lifetime_scan_detects_failure_after_120s_and_stops_at_512kb_cap(self):
        # Default watch_window is None: scan continues past 120s under the 512 KB cap.
        own_log = self.log_dir / 'cli-20261216_091625.log'
        lines = (FIXTURES / 'cli-20261216_091625.log').read_text(encoding='utf-8').splitlines(keepends=True)
        own_log.write_text(''.join(lines[:4]), encoding='utf-8')
        _make_fake_proc(self.proc, 42002,
                        argv=['agy', '--mode', 'auto', '--dangerously-skip-permissions', '--sandbox'],
                        start_ticks='9900', uptime='100.0 0.0', fds={1: own_log})
        entry = self._entry(pane='%67', pid=42002, start='9900', thread='conv-late', pending=False)

        with mock.patch.object(procinfo, 'DARWIN', False), mock.patch.object(os, 'sysconf', return_value=100):
            self.watcher.observe([entry], loud_panes={'%67'})
            # Advance 10 minutes (600 s, well beyond the old 120 s watch_window).
            self.now += 600.0
            self.watcher.observe([entry], loud_panes={'%67'})
            self.assertEqual(self.pushes, [])
            with own_log.open('a', encoding='utf-8') as stream:
                stream.write(''.join(lines[4:]))
            self.now += 2.0
            self.watcher.observe([entry], loud_panes={'%67'})
        self.assertEqual(len(self.pushes), 1)
        self.assertIsNotNone(self.store.ask('%67', 'conv-late'))

        # A noisy log that crosses 512 KB marks state.done = True and stops scanning.
        big_log = self.log_dir / 'cli-20261216_091620.log'
        big_log.write_text(
            'I1216 09:16:20.750045      45 server.go:3502] Starting language server process with pid 42001\n'
            + ('I1216 09:16:21.000000       1 app.go:1] ' + ('a' * 100) + '\n') * 4000,
            encoding='utf-8',
        )
        _make_fake_proc(self.proc, 42001,
                        argv=['agy', '--mode', 'auto', '--dangerously-skip-permissions', '--sandbox'],
                        start_ticks='9900', uptime='100.0 0.0', fds={1: big_log})
        big_entry = self._entry(pane='%68', pid=42001, start='9900', thread='conv-big', pending=False)
        with mock.patch.object(procinfo, 'DARWIN', False), mock.patch.object(os, 'sysconf', return_value=100):
            self.watcher.observe([big_entry], loud_panes={'%68'})
        self.assertTrue(self.watcher._states[('%68', 42001, '9900')].done)

    def test_watcher_tolerates_one_tick_flicker_without_dropping_bound_state(self):
        own_log = self.log_dir / 'cli-20261216_091620.log'
        shutil.copy(FIXTURES / 'cli-20261216_091620.log', own_log)
        _make_fake_proc(self.proc, 42001,
                        argv=['agy', '--mode', 'auto', '--dangerously-skip-permissions', '--sandbox'],
                        start_ticks='9900', uptime='100.0 0.0', fds={1: own_log})
        entry = self._entry(pane='%69', pid=42001, start='9900', thread='conv-flk', pending=False)
        with mock.patch.object(procinfo, 'DARWIN', False), mock.patch.object(os, 'sysconf', return_value=100):
            self.watcher.observe([entry], loud_panes={'%69'})
            state_before = self.watcher._states[('%69', 42001, '9900')]
            self.assertIsNotNone(state_before.bound)
            # Missing for 1 tick -> preserved.
            self.watcher.observe([], loud_panes=set())
            self.assertIn(('%69', 42001, '9900'), self.watcher._states)
            # Back on next tick -> same bound state retained and missing_ticks reset.
            self.watcher.observe([entry], loud_panes={'%69'})
            self.assertIs(self.watcher._states[('%69', 42001, '9900')], state_before)
            self.assertEqual(state_before.missing_ticks, 0)

    def test_replaced_log_inode_closes_fd_once_returns_ambiguous_and_second_pane_still_alerts(self):
        # B1514 r1 finding (a)1: replacing a bound log on disk must close the fd once, return ('ambiguous', ...),
        # mark that pane done, and never block a second pane in the same observe() call.
        log1 = self.log_dir / 'cli-20261216_091620.log'
        shutil.copy(FIXTURES / 'cli-20261216_091620.log', log1)
        _make_fake_proc(self.proc, 42001,
                        argv=['agy', '--mode', 'auto', '--dangerously-skip-permissions', '--sandbox'],
                        start_ticks='9900', uptime='100.0 0.0', fds={1: log1})
        entry1 = self._entry(pane='%58', pid=42001, thread='conv-1', pending=False)

        log2 = self.log_dir / 'cli-20261216_091625.log'
        shutil.copy(FIXTURES / 'cli-20261216_091625.log', log2)
        _make_fake_proc(self.proc, 42002,
                        argv=['agy', '--mode', 'auto', '--dangerously-skip-permissions', '--sandbox'],
                        start_ticks='9900', uptime='100.0 0.0', fds={1: log2})
        entry2 = self._entry(pane='%59', pid=42002, thread='conv-2', pending=False)

        with mock.patch.object(procinfo, 'DARWIN', False), mock.patch.object(os, 'sysconf', return_value=100):
            # Tick 1: bind pane 1 cleanly.
            self.watcher.observe([entry1], loud_panes={'%58'})
            state1 = self.watcher._states[('%58', 42001, '9900')]
            self.assertIsNotNone(state1.bound)

            # Replace log1 with a brand new inode at the same filename.
            replacement = self.log_dir / 'replacement.tmp'
            replacement.write_text('replaced\n', encoding='utf-8')
            os.replace(replacement, log1)

            # Directly verify _scan_bound_log closes the opened fd exactly once and returns ('ambiguous', ...).
            real_open = os.open
            real_close = os.close
            opened_fds = []
            closed_fds = []

            def spy_open(path, flags, *args, **kwargs):
                fd = real_open(path, flags, *args, **kwargs)
                if Path(path) == state1.bound.path:
                    opened_fds.append(fd)
                return fd

            def spy_close(fd):
                closed_fds.append(fd)
                return real_close(fd)

            with mock.patch.object(agy_sandbox_watch.os, 'open', side_effect=spy_open), \
                    mock.patch.object(agy_sandbox_watch.os, 'close', side_effect=spy_close):
                outcome, detail = agy_sandbox_watch._scan_bound_log(state1)
            self.assertEqual(outcome, 'ambiguous')
            self.assertIn('replaced on disk', detail)
            self.assertEqual(len(opened_fds), 1)
            self.assertEqual(closed_fds.count(opened_fds[0]), 1)

            # Now run observe() with both panes: pane 1 stops cleanly, pane 2 still alerts in the same tick!
            self.now += 2.0
            self.watcher.observe([entry1, entry2], loud_panes={'%58', '%59'})
            self.assertTrue(state1.done)
            self.assertIn('was replaced on disk', self.err.getvalue())
            self.assertEqual(len(self.pushes), 1)
            self.assertEqual(self.pushes[0][0]['session'], '%59')
            self.assertIsNotNone(self.store.ask('%59', 'conv-2'))

    def test_unexpected_error_on_one_pane_marks_it_done_and_second_pane_still_alerts(self):
        log1 = self.log_dir / 'cli-20261216_091620.log'
        shutil.copy(FIXTURES / 'cli-20261216_091620.log', log1)
        _make_fake_proc(self.proc, 42001,
                        argv=['agy', '--mode', 'auto', '--dangerously-skip-permissions', '--sandbox'],
                        start_ticks='9900', uptime='100.0 0.0', fds={1: log1})
        entry1 = self._entry(pane='%60', pid=42001, thread='conv-1', pending=False)

        log2 = self.log_dir / 'cli-20261216_091625.log'
        shutil.copy(FIXTURES / 'cli-20261216_091625.log', log2)
        _make_fake_proc(self.proc, 42002,
                        argv=['agy', '--mode', 'auto', '--dangerously-skip-permissions', '--sandbox'],
                        start_ticks='9900', uptime='100.0 0.0', fds={1: log2})
        entry2 = self._entry(pane='%61', pid=42002, thread='conv-2', pending=False)

        real_scan = agy_sandbox_watch._scan_bound_log
        scan_calls = []

        def flaky_scan(state):
            scan_calls.append(state.pane)
            if state.pane == '%60':
                raise RuntimeError('simulated scan failure')
            return real_scan(state)

        with mock.patch.object(procinfo, 'DARWIN', False), \
                mock.patch.object(os, 'sysconf', return_value=100), \
                mock.patch.object(agy_sandbox_watch, '_scan_bound_log', side_effect=flaky_scan):
            self.watcher.observe([entry1, entry2], loud_panes={'%60', '%61'})
            self.assertTrue(self.watcher._states[('%60', 42001, '9900')].done)
            self.assertIn('simulated scan failure', self.err.getvalue())
            self.assertEqual(len(self.pushes), 1)
            self.assertEqual(self.pushes[0][0]['session'], '%61')
            # Next tick does not retry the failed pane.
            self.now += 2.0
            self.watcher.observe([entry1, entry2], loud_panes={'%60', '%61'})
            self.assertEqual(scan_calls.count('%60'), 1)


class NoticeVisibilityTests(unittest.TestCase):
    """Sandbox failure alerts stay visible in Auto mode; Default-fallback notices keep B1311 behavior."""

    def test_launch_notice_visible_rules(self):
        fallback = 'Started in Default: AppArmor blocked'
        failed = 'Sandbox failed after start: AppArmor blocked — commands run unsandboxed and auto-approved.'
        unchecked = 'Sandbox check could not run: log cli-20261216_091625.log contains another agy PID'
        self.assertEqual(antigravity_provider.launch_notice_visible(fallback, 'default'), fallback)
        self.assertIsNone(antigravity_provider.launch_notice_visible(fallback, 'auto'))
        self.assertEqual(antigravity_provider.launch_notice_visible(fallback, None, is_acp=True), fallback)
        self.assertEqual(antigravity_provider.launch_notice_visible(failed, 'auto'), failed)
        self.assertEqual(antigravity_provider.launch_notice_visible(failed, 'default'), failed)
        self.assertEqual(antigravity_provider.launch_notice_visible(failed, None, is_acp=True), failed)
        self.assertEqual(antigravity_provider.launch_notice_visible(unchecked, 'auto'), unchecked)
        self.assertEqual(antigravity_provider.launch_notice_visible(unchecked, 'default'), unchecked)
        self.assertEqual(antigravity_provider.launch_notice_visible(unchecked, None, is_acp=True), unchecked)

    def test_discover_session_row_and_snapshot_expose_sandbox_alert_in_auto_mode(self):
        alert = 'Sandbox failed after start: AppArmor blocked — commands run unsandboxed and auto-approved.'
        listing = (f'%9\t$1\twork\t1.0\t200\t/tmp\t0\tTab\t\t\t\t\t\t0'
                   f'\t@tether_sleep:\t0\t0\t\t{alert}\t201:42\n')

        def fake_run(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, stdout=listing, stderr='')

        table = {200: (1, 'zsh'), 201: (200, 'agy')}
        with mock.patch.object(agents.procinfo, 'table', return_value=table), \
                mock.patch.object(agents, 'claude_registries', return_value={}), \
                mock.patch.object(agents, 'codex_database', return_value=mock.Mock(close=mock.Mock())), \
                mock.patch.object(agents, 'bind_codex'), \
                mock.patch.object(agents, 'process_start', return_value='42'), \
                mock.patch.object(antigravity_provider, 'pane_credential', return_value=None), \
                mock.patch.object(antigravity_provider, 'pane_root', return_value=Path('/tmp')), \
                mock.patch.object(agents, 'antigravity_entry', return_value={'thread': 't1', 'transcript': None, 'writable': True}), \
                mock.patch.object(antigravity_provider, 'pane_mode', return_value='auto'):
            entry, = agents.discover({}, fake_run, repair_zoom=False)
            self.assertEqual(entry.get('agy_launch_notice'), alert)
            self.assertEqual(entry.get('agy_launch_notice_proc'), '201:42')

        with mock.patch.object(server, 'cached_status', return_value=({'state': 'Idle', 'approval': None}, False)), \
                mock.patch.object(server, 'session_context_percent', return_value=None), \
                mock.patch.object(server, 'tab_folder', return_value='/tmp'), \
                mock.patch.object(server, 'timeline', return_value={}), \
                mock.patch.object(server.attention.STORE, 'ask', return_value=None), \
                mock.patch.object(server.tab_brief.STORE, 'get', return_value=None), \
                mock.patch.object(antigravity, 'active_mode', return_value='auto'):
            self.assertEqual(server.session_row(entry).get('agy_launch_notice'), alert)
            self.assertEqual(server.snapshot(entry).get('agy_launch_notice'), alert)


if __name__ == '__main__':
    unittest.main()

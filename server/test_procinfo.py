"""Process readers against a small fake proc tree."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import ipaddress
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import procinfo
from own_time import own_time


class ProcinfoTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.proc = Path(folder.name)
        self.pid = self.proc / '42'
        (self.pid / 'fd').mkdir(parents=True)
        (self.proc / 'net').mkdir()
        self.fields = ['S', '7', '42', '0', '0', '99'] + ['0'] * 13 + ['12345']
        (self.pid / 'stat').write_text('42 (name with ) and spaces) ' + ' '.join(self.fields))
        (self.pid / 'comm').write_text('name with ) and spaces\n')
        (self.pid / 'cmdline').write_bytes(b'codex\0\xff\0\0')
        (self.pid / 'environ').write_bytes(b'KEY=value\0')
        (self.proc / 'uptime').write_text('1000.25 50.0\n')

    def test_identity_and_raw_arguments(self):
        self.assertEqual(procinfo.pids(self.proc), [42])
        self.assertEqual(procinfo.stat_fields(42, self.proc), self.fields)
        self.assertEqual(procinfo.parent(42, self.proc), 7)
        self.assertEqual(procinfo.start_ticks(42, self.proc), '12345')
        self.assertEqual(procinfo.comm(42, self.proc), 'name with ) and spaces')
        self.assertEqual(procinfo.argv(42, self.proc), [b'codex', b'\xff', b'', b''])
        self.assertEqual(procinfo.environ(42, self.proc), [b'KEY=value', b''])
        self.assertEqual(procinfo.uid(42, self.proc), os.stat(self.pid).st_uid)
        self.assertTrue(procinfo.stat_exists(42, self.proc))
        self.assertTrue(procinfo.foreground_differs(42, self.proc))
        self.fields[5] = '42'
        (self.pid / 'stat').write_text('42 (shell) ' + ' '.join(self.fields))
        self.assertFalse(procinfo.foreground_differs(42, self.proc))

    def test_start_time_math(self):
        with patch.object(procinfo.os, 'sysconf', return_value=100), own_time(procinfo, time=Mock(return_value=2000.5)):
            expected = int((2000.5 - 1000.25 + 12345 / 100) * 1000)
            self.assertEqual(procinfo.start_ms('12345', self.proc, now=2000.5), expected)
            self.assertEqual(procinfo.start_ms('12345', self.proc), expected)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux process clock')
    def test_start_time_ignores_container_uptime(self):
        fixed = 2_000_000.0
        boottime = 500_000.0
        ticks = '12345'
        expected = int((fixed - boottime + int(ticks) / os.sysconf('SC_CLK_TCK')) * 1000)
        with patch.object(procinfo, 'uptime', return_value=boottime - 4 * 86400), \
                own_time(procinfo, clock_gettime=Mock(return_value=boottime)):
            self.assertEqual(procinfo.start_ms(ticks, now=fixed), expected)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux process clock')
    def test_current_process_start_time_is_recent_and_in_the_past(self):
        started = procinfo.start_ms(procinfo.start_ticks(os.getpid())) / 1000
        now = time.time()
        self.assertLess(started, now)
        self.assertGreater(started, now - 86400)

    def test_fd_links_and_resolve_semantics(self):
        target = self.proc / 'target'
        target.write_text('')
        (self.pid / 'fd/1').symlink_to(target)
        (self.pid / 'fd/2').symlink_to('../../missing')
        (self.pid / 'fd/3').write_text('not a symlink')
        (self.pid / 'cwd').symlink_to(self.proc)
        self.assertEqual(dict(procinfo.fd_targets(42, self.proc)), {'1': str(target), '2': '../../missing'})
        self.assertEqual(procinfo.fd_target(42, 1, self.proc), str(target))
        self.assertEqual(procinfo.cwd(42, self.proc), str(self.proc))
        self.assertEqual(set(procinfo.resolved_fds(42, self.proc)),
                         {target, self.proc / 'missing', self.pid / 'fd/3'})

    def test_socket_lookup(self):
        row = '0: 0100007F:1234 0100007F:5678 01 0 0 0 %d 0 987\n' % os.getuid()
        (self.pid / 'fd/4').symlink_to('socket:[987]')
        for table in ('tcp', 'tcp6'):
            with self.subTest(table=table):
                (self.proc / 'net/tcp').unlink(missing_ok=True)
                (self.proc / 'net/tcp6').unlink(missing_ok=True)
                (self.proc / 'net' / table).write_text('header\nshort row\n' + row)
                self.assertEqual(procinfo.tcp_socket_inode(0x1234, 0x5678, os.getuid(), self.proc), '987')
                self.assertIsNone(procinfo.tcp_socket_inode(1, 2, os.getuid(), self.proc))
                self.assertIsNone(procinfo.tcp_socket_inode(0x1234, 0x5678, os.getuid() + 1, self.proc))
        self.assertEqual(procinfo.pid_with_socket('987', os.getuid(), self.proc), 42)
        self.assertIsNone(procinfo.pid_with_socket('987', os.getuid() + 1, self.proc))
        self.assertIsNone(procinfo.pid_with_socket('missing', os.getuid(), self.proc))

    def test_ipv4_mapped_peer_matches_the_ipv4_socket_table(self):
        row = f'0: 0100007F:1234 0100007F:5678 01 0 0 0 {os.getuid()} 0 987\n'
        (self.proc / 'net/tcp').write_text('header\n' + row)
        self.assertEqual(procinfo.tcp_socket_inode(0x1234, 0x5678, os.getuid(), self.proc,
                                                  addresses=('::ffff:127.0.0.1', '127.0.0.1')), '987')

    def test_stat_parent_tolerates_non_utf8_process_names(self):
        stat = self.pid / 'stat'
        stat.write_bytes(b'42 (name with \xff and )) S 7 0 0\n')
        self.assertEqual(procinfo.stat_parent(procinfo.read_text(stat)), 7)

    def test_errors_propagate(self):
        for read in (procinfo.stat_fields, procinfo.comm, procinfo.argv, procinfo.environ,
                     procinfo.uid, procinfo.fd_targets, procinfo.cwd):
            with self.subTest(read=read.__name__), self.assertRaises(OSError):
                read(999, self.proc)
        with self.assertRaises(OSError):
            procinfo.fd_target(42, 'missing', self.proc)
        (self.pid / 'stat').write_text('malformed')
        with self.assertRaises(IndexError):
            procinfo.stat_fields(42, self.proc)
        (self.pid / 'stat').write_text('42 (name) S invalid')
        with self.assertRaises(ValueError):
            procinfo.parent(42, self.proc)
        (self.proc / 'uptime').write_text('invalid')
        with self.assertRaises(ValueError):
            procinfo.start_ms('12345', self.proc, now=2000)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux process tree and tty')
    def test_pane_processes_include_the_tree_session_and_scope(self):
        self.fields[3], self.fields[4] = '42', '34817'
        (self.pid / 'stat').write_text('42 (root) ' + ' '.join(self.fields))
        # 45 is a reparented job in the pane session. 47 has the same tty number in another devpts (a container).
        for pid, parent, session, tty in ((43, 42, 43, 0), (44, 43, 43, 0), (45, 1, 42, 34817), (46, 1, 46, 0),
                                          (47, 1, 47, 34817)):
            directory = self.proc / str(pid)
            directory.mkdir()
            fields = ['S', str(parent), str(pid), str(session), str(tty)] + ['0'] * 14 + [str(pid)]
            (directory / 'stat').write_text(f'{pid} (name) ' + ' '.join(fields))
        (self.proc / '48').mkdir()  # Exited after the PID listing.
        with patch.object(procinfo, 'ROOT', self.proc):
            processes, tree = procinfo.pane_processes(42, {42, 46}, check_time=lambda: None)
            self.assertEqual(tree, {42, 43, 44})
            self.assertEqual(processes, {42: (7, '12345'), 43: (42, '43'), 44: (43, '44'),
                                         45: (1, '45'), 46: (1, '46')})
            self.assertTrue(procinfo.has_child(42))
            self.assertFalse(procinfo.has_child(44))


class TcpPeerUidTests(unittest.TestCase):
    client = ('127.0.0.1', 0x1234)
    server = ('127.0.0.1', 0x5678)
    if sys.byteorder == 'little':
        loopback, other = '0100007F', '0200007F'
        ipv6 = '00000000000000000000000001000000'
        mapped = '0000000000000000FFFF00000100007F'
    else:
        loopback, other = '7F000001', '7F000002'
        ipv6 = '00000000000000000000000000000001'
        mapped = '00000000000000000000FFFF7F000001'

    def setUp(self):
        self.enterContext(patch.object(procinfo, 'DARWIN', False))
        self.enterContext(patch.object(procinfo, 'sys', SimpleNamespace(platform='linux', byteorder=sys.byteorder)))
        self.match = self.row(self.loopback, self.loopback, uid=1001)

    def row(self, local, remote, *, state='01', uid=0):
        return f'0: {local}:1234 {remote}:5678 {state} 0 0 0 {uid} 0 987\n'

    def tables(self, tcp='', tcp6=''):
        return {'/proc/net/tcp': 'header\n' + tcp, '/proc/net/tcp6': 'header\n' + tcp6}

    def test_matches_full_tuple_and_skips_unrelated_and_malformed_rows(self):
        decoys = (self.row(self.other, self.loopback) + self.row(self.loopback, self.other)
                  + self.row(self.loopback, self.loopback, state='0A') + self.row('invalid', self.loopback)
                  + '0: short row\n' + f'0: {self.loopback}:5678 {self.loopback}:1234 01 0 0 0 0 0 987\n')
        for rows, expected in ((decoys, None), (decoys + self.match, 1001)):
            with self.subTest(expected=expected):
                self.assertEqual(procinfo.tcp_peer_uid(self.client, self.server,
                                                       read=self.tables(rows).__getitem__), expected)

    def test_reads_ipv6_and_ipv4_mapped_rows(self):
        for address, host in ((self.ipv6, '::1'), (self.mapped, '127.0.0.1'), (self.mapped, '::ffff:127.0.0.1')):
            with self.subTest(host=host):
                read = self.tables(tcp6=self.row(address, address, uid=1001)).__getitem__
                self.assertEqual(procinfo.tcp_peer_uid((host, 0x1234, 0, 0), (host, 0x5678, 0, 0), read=read), 1001)

    def test_refuses_duplicate_matches_within_and_across_tables(self):
        for tables in (self.tables(self.match * 2), self.tables(self.match, self.row(self.mapped, self.mapped))):
            with self.subTest(tables=tables):
                self.assertIsNone(procinfo.tcp_peer_uid(self.client, self.server, read=tables.__getitem__))

    def test_refuses_a_matching_row_with_an_invalid_uid(self):
        for uid in ('invalid', '-1'):
            with self.subTest(uid=uid):
                read = self.tables(self.row(self.loopback, self.loopback, uid=uid)).__getitem__
                self.assertIsNone(procinfo.tcp_peer_uid(self.client, self.server, read=read))

    def test_refuses_when_one_table_is_unreadable_even_with_a_match(self):
        read = Mock(side_effect=[self.tables(self.match)['/proc/net/tcp'], PermissionError()])
        self.assertIsNone(procinfo.tcp_peer_uid(self.client, self.server, read=read))

    def test_missing_tcp6_is_empty_but_missing_tcp_refuses(self):
        read = Mock(side_effect=[self.tables(self.match)['/proc/net/tcp'], FileNotFoundError()])
        self.assertEqual(procinfo.tcp_peer_uid(self.client, self.server, read=read), 1001)
        read = Mock(side_effect=[FileNotFoundError(), self.tables(tcp6=self.row(self.mapped, self.mapped))['/proc/net/tcp6']])
        self.assertIsNone(procinfo.tcp_peer_uid(self.client, self.server, read=read))


@unittest.skipUnless(sys.platform == 'linux', 'Linux socket diagnostics')
class TcpPeerUidKernelTests(unittest.TestCase):
    def pair(self, family, listen, target):
        server = socket.socket(family)
        self.addCleanup(server.close)
        server.bind((listen, 0))
        server.listen()
        client = socket.create_connection((target, server.getsockname()[1]))
        self.addCleanup(client.close)
        accepted = server.accept()[0]
        self.addCleanup(accepted.close)
        return server, client, accepted

    def test_the_kernel_answers_without_reading_the_tables(self):
        for family, host in ((socket.AF_INET, '127.0.0.1'), (socket.AF_INET6, '::1')):
            _, _, accepted = self.pair(family, host, host)
            with self.subTest(host=host), patch.object(procinfo, 'read_text', side_effect=AssertionError):
                self.assertEqual(procinfo.tcp_peer_uid(accepted.getpeername(), accepted.getsockname()), os.getuid())

    def test_a_listener_or_a_missing_socket_is_no_proof(self):
        server, _, _ = self.pair(socket.AF_INET, '127.0.0.1', '127.0.0.1')
        here = ipaddress.ip_address('127.0.0.1')
        # The kernel falls back to the listener on this port; it must not count as the client.
        self.assertIsNone(procinfo._diag_peer_uid(here, server.getsockname()[1], here, 1))
        self.assertIsNone(procinfo.tcp_peer_uid(('127.0.0.1', server.getsockname()[1]), ('127.0.0.1', 1)))

    def test_a_kernel_that_cannot_answer_leaves_the_tables_in_charge(self):
        _, _, accepted = self.pair(socket.AF_INET, '127.0.0.1', '127.0.0.1')
        with patch.object(procinfo, '_diag_peer_uid', side_effect=OSError):
            self.assertEqual(procinfo.tcp_peer_uid(accepted.getpeername(), accepted.getsockname()), os.getuid())


class ProcessTableTests(unittest.TestCase):
    def test_recorded_unix_sock_diag_peers(self):
        fixture = Path(__file__).with_name('fixtures') / 'idle_tabs' / 'unix_peer.hex'
        first, second, end = map(bytes.fromhex, fixture.read_text().splitlines())
        self.assertEqual(procinfo._unix_peer_records(first + second), ({401: 402, 402: 401}, False))
        self.assertEqual(procinfo._unix_peer_records(end), ({}, True))
        for broken in (first[:-1], b'\0' * 16, end[:4] + b'\x02\0' + end[6:]):
            with self.subTest(record=broken), self.assertRaises(OSError):
                procinfo._unix_peer_records(broken)

    def test_failed_linux_process_table_aborts_discovery(self):
        import agents

        for code, output in ((-15, ''), (1, ' 42 7 zsh\n')):
            with self.subTest(code=code), patch.object(procinfo, 'DARWIN', False), \
                    patch.object(agents.pane_view, 'zoom_repair_all'), patch.object(agents, 'process_start', return_value='1'):
                run = Mock(side_effect=[SimpleNamespace(returncode=0, stdout='%1\t$1\twork\t0.0\t42\t/work\n'),
                                        SimpleNamespace(returncode=code, stdout=output)])
                with self.assertRaises(subprocess.CalledProcessError) as error:
                    agents.discover({}, run)
                self.assertEqual(error.exception.returncode, code)

    def test_linux_table_preserves_discovery_run_contract(self):
        run = Mock(return_value=SimpleNamespace(returncode=0, stdout=' 42 7 codex\n 7 1 name with spaces\nshort\n'))
        with patch.object(procinfo, 'DARWIN', False):
            self.assertEqual(procinfo.table(run), {42: (7, 'codex'), 7: (1, 'name with spaces')})
        run.assert_called_once_with(['ps', '-eo', 'pid=,ppid=,comm='],
                                    capture_output=True, text=True, timeout=5)

    def linux_table(self, stats):
        with tempfile.TemporaryDirectory() as folder:
            for pid, text in stats.items():
                (Path(folder) / str(pid)).mkdir()
                if text is not None:
                    (Path(folder) / str(pid) / 'stat').write_bytes(text)
            (Path(folder) / 'uptime').write_text('1 1')
            return procinfo._linux_table(folder)

    def test_linux_table_reads_names_with_spaces_and_parentheses(self):
        self.assertEqual(self.linux_table({
            7: b'7 (tmux: server) S 1 7 7 0', 8: b'8 (a) R 9 (b)) S 7 8 8 0', 9: b'9 (\xff) S 8 9 9 0', 10: b'10 () S 8 9 9 0',
            11: None}), {7: (1, 'tmux: server'), 8: (7, 'a) R 9 (b)'), 9: (8, '\ufffd')})

    def test_linux_table_skips_only_a_process_that_ended_or_is_hidden(self):
        for error, skipped in ((ProcessLookupError(3, 'x'), True), (PermissionError(13, 'x'), True),
                               (OSError(24, 'too many open files'), False)):
            with self.subTest(error=error), patch.object(procinfo, 'read_bytes', side_effect=error):
                if skipped:
                    self.assertEqual(self.linux_table({7: b''}), {})
                else:
                    self.assertRaises(OSError, self.linux_table, {7: b''})

    @unittest.skipUnless(sys.platform == 'linux', 'needs /proc')
    def test_linux_table_agrees_with_ps(self):
        child = subprocess.Popen(['sleep', '30'])
        try:
            with patch.object(procinfo, 'DARWIN', False):
                direct, listed = procinfo.table(), procinfo.table(lambda *a, **k: subprocess.run(*a, **k))
        finally:
            child.kill()
            child.wait()
        for pid in (child.pid, os.getpid()):
            self.assertEqual(direct[pid], listed[pid])
        self.assertEqual(direct[child.pid], (os.getpid(), 'sleep'))

    def test_linux_socket_owner_uses_inode_and_uid(self):
        with patch.object(procinfo, 'DARWIN', False), \
                patch.object(procinfo, 'tcp_socket_inode', return_value='987') as inode, \
                patch.object(procinfo, 'pid_with_socket', return_value=42) as owner:
            self.assertEqual(procinfo.socket_owner(1234, 5678, 1000), 42)
            inode.assert_called_once_with(1234, 5678, 1000)
            owner.assert_called_once_with('987', 1000)
            inode.return_value = None
            owner.reset_mock()
            self.assertIsNone(procinfo.socket_owner(1234, 5678, 1000))
            owner.assert_not_called()


if __name__ == '__main__':
    unittest.main()

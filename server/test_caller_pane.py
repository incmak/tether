"""Caller-pane proof against fake proc data and a live Linux connection."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import caller_pane
import paths
import procinfo

UID = os.getuid()
PEER, LOCAL = ('127.0.0.1', 55001), ('127.0.0.1', 47123)
PANES = '%1 10\n%2 20\n'


def handler(connection=None, peer=PEER, local=LOCAL):
    return SimpleNamespace(client_address=peer, connection=connection or SimpleNamespace(getsockname=lambda: local))


class GateTests(unittest.TestCase):
    def test_gate_responses(self):
        for claimed, error, response in (
                ('%1', None, None),
                ('%2', caller_pane.Mismatch, (403, {'error': caller_pane.MISMATCH_MESSAGE.format(claimed='%2')})),
                (None, caller_pane.Mismatch, (403, {'error': caller_pane.NO_PANE_MESSAGE})),
                ({}, caller_pane.Mismatch, (403, {'error': caller_pane.NO_PANE_MESSAGE})),
                ('%3', caller_pane.Unknown, (503, {'error': caller_pane.UNKNOWN_MESSAGE}))):
            with self.subTest(claimed=claimed, error=error):
                request, check = Mock(), Mock(side_effect=error)
                self.assertIs(caller_pane.gate(request, claimed, verify=check), response is None)
                check.assert_called_once_with(request, claimed)
                if response is None:
                    request.respond.assert_not_called()
                else:
                    request.respond.assert_called_once_with(*response)

    def test_non_loopback_peer_is_refused_before_either_socket_lookup(self):
        for peer in (('192.0.2.10', PEER[1]), ('2001:db8::10', PEER[1], 0, 0)):
            with self.subTest(peer=peer):
                connection = Mock()
                request = handler(connection, peer=peer)
                with self.assertRaises(caller_pane.Mismatch):
                    caller_pane.verify(request, '%1')
                connection.getsockname.assert_not_called()


class LinuxProcTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(procinfo, 'DARWIN', False))
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.proc = Path(tmp)
        (self.proc / 'net').mkdir()
        self.tcp = self.proc / 'net/tcp'
        self.tcp6 = self.proc / 'net/tcp6'
        self.process(1, 0)
        self.process(10, 1)
        self.process(20, 1)
        self.tcp.write_text('header\n' + self.socket_row(UID))
        self.tcp6.write_text('header\n')

    def process(self, pid, parent, *, holder=False, name='shell'):
        folder = self.proc / str(pid)
        (folder / 'fd').mkdir(parents=True, exist_ok=True)
        (folder / 'stat').write_text(f'{pid} ({name}) S {parent} 0 0\n')
        if holder:
            (folder / 'fd/5').symlink_to('socket:[12345]')

    def socket_row(self, uid, *, hosts=('0100007F', '0100007F'), inode=12345):
        return f'0: {hosts[0]}:D6D9 {hosts[1]}:B813 01 0:0 00:0 0 {uid} 0 {inode}\n'

    def verify(self, claimed='%1', **kwargs):
        readers = dict(proc=self.proc, clock=lambda: 0, pane_reader=lambda remaining: PANES)
        readers.update(kwargs)
        return caller_pane.verify(handler(), claimed, **readers)

    def test_accepts_a_grandchild_and_scans_from_the_newest_process(self):
        self.process(11, 10)
        self.process(12, 11, holder=True, name='command (with ) parentheses)')
        directories = Mock(side_effect=procinfo.list_dir)
        self.verify(list_dir=directories)
        fd_dirs = [str(self.proc / str(pid) / 'fd') for pid in (20, 12, 12)]  # stops at the holder and rechecks it
        self.assertEqual([args[0] for args, _ in directories.call_args_list if args[0].endswith('/fd')], fd_dirs)

    def test_scan_order_wraps_at_the_last_pid_the_kernel_gave_out(self):
        self.process(12, 10, holder=True)
        (self.proc / 'sys/kernel').mkdir(parents=True)
        (self.proc / 'sys/kernel/ns_last_pid').write_text('12\n')
        directories = Mock(side_effect=procinfo.list_dir)
        self.verify(list_dir=directories)
        self.assertEqual([args[0] for args, _ in directories.call_args_list if args[0].endswith('/fd')],
                         [str(self.proc / '12/fd')] * 2)

    def test_accepts_the_pane_process_itself(self):
        self.process(10, 1, holder=True)
        self.verify()

    def test_rejects_a_holder_in_another_pane_or_outside_all_panes(self):
        self.process(21, 20, holder=True)
        for parent in (20, 1):
            with self.subTest(parent=parent):
                self.process(21, parent)
                with self.assertRaises(caller_pane.Mismatch):
                    self.verify()

    def test_rechecks_a_holder_that_moves_during_the_scan(self):
        self.process(21, 10, holder=True)

        def link(path):
            target = procinfo.read_link(path)
            if target == 'socket:[12345]':
                self.process(21, 20)
            return target

        with self.assertRaises(caller_pane.Mismatch):
            self.verify(read_link=link)

    def test_unknown_when_holder_loses_the_socket_during_ancestry_walk(self):
        for target in (None, 'socket:[54321]'):
            with self.subTest(target=target):
                self.process(12, 10, holder=True)
                fd = self.proc / '12/fd/5'

                def read(path):
                    if path == str(self.proc / '12/stat'):
                        fd.unlink()
                        if target is not None:
                            fd.symlink_to(target)
                    return procinfo.read_text(path)

                with self.assertRaises(caller_pane.Unknown):
                    self.verify(read_text=read)
                fd.unlink(missing_ok=True)

    def test_unknown_when_process_ancestry_cycles(self):
        self.process(12, 13, holder=True)
        self.process(13, 12)
        with patch.object(procinfo, 'stat_parent', side_effect=(13, 12)), \
                self.assertRaises(caller_pane.Unknown) as error:
            self.verify()
        self.assertIsInstance(error.exception.__cause__, ValueError)

    def test_unknown_socket_row_absent_wrong_uid_or_wrong_address(self):
        self.process(10, 1, holder=True)
        rows = ('', self.socket_row(UID + 1), self.socket_row(UID, hosts=('0200007F', '0100007F')))
        for row in rows:
            with self.subTest(row=row):
                self.tcp.write_text('header\n' + row)
                with self.assertRaises(caller_pane.Unknown):
                    self.verify()

    def test_unknown_when_socket_inode_is_zero_even_with_matching_fd(self):
        self.process(10, 1)
        (self.proc / '10/fd/5').symlink_to('socket:[0]')
        self.tcp.write_text('header\n' + self.socket_row(UID, inode=0))
        with self.assertRaises(caller_pane.Unknown):
            self.verify()

    def test_accepts_ipv6_and_matches_the_server_address_and_port(self):
        ipv6 = '00000000000000000000000001000000'
        self.tcp6.write_text('header\n' + self.socket_row(UID, hosts=(ipv6, ipv6)))
        self.process(10, 1, holder=True)
        peer, local = ('::1', PEER[1], 0, 0), ('::1', LOCAL[1], 0, 0)
        callers = dict(proc=self.proc, pane_reader=lambda remaining: PANES)
        caller_pane.verify(handler(peer=peer, local=local), '%1', **callers)
        for wrong in (('::2', LOCAL[1]), ('::1', LOCAL[1] + 1)):
            with self.subTest(local=wrong), self.assertRaises(caller_pane.Unknown):
                caller_pane.verify(handler(peer=peer, local=wrong), '%1', **callers)

    def test_unknown_when_the_socket_has_no_holder_or_proc_is_unreadable(self):
        with self.assertRaises(caller_pane.Unknown):
            self.verify()
        self.process(10, 1, holder=True)
        with self.assertRaises(caller_pane.Unknown):
            self.verify(list_dir=Mock(side_effect=PermissionError))

    def test_bad_claims_are_rejected_before_lookup(self):
        clock = Mock()
        for pane in (None, '', 1, {}, '1', '%1\n', '%1 %2'):
            with self.subTest(pane=pane), self.assertRaises(caller_pane.Mismatch):
                self.verify(pane, clock=clock)
        clock.assert_not_called()

    def test_tmux_failure_or_unparseable_output_is_unknown(self):
        for read in (Mock(side_effect=subprocess.CalledProcessError(1, 'tmux')), lambda _: '%1 invalid'):
            with self.subTest(reader=read), self.assertRaises(caller_pane.Unknown):
                self.verify(pane_reader=read)

    def test_unknown_when_pane_list_contains_an_invalid_or_conflicting_row(self):
        self.process(10, 1, holder=True)
        for output in (PANES + 'not-a-pane 30\n', PANES + '%3 0\n', PANES + '%3 -1\n',
                       '%3 10\n' + PANES, PANES + '%1 30\n'):
            with self.subTest(output=output), self.assertRaises(caller_pane.Unknown):
                self.verify(pane_reader=lambda _: output)

    def test_default_pane_reader_uses_configured_tmux_with_a_short_timeout(self):
        self.process(10, 1, holder=True)
        with patch.object(caller_pane.subprocess, 'check_output', return_value=PANES) as run:
            caller_pane.verify(handler(), '%1', proc=self.proc, clock=lambda: 0)
        run.assert_called_once_with([paths.TMUX, 'list-panes', '-a', '-F', '#{pane_id} #{pane_pid}'],
                                    text=True, timeout=1)

    def test_deadline_expired_after_tmux_even_for_a_valid_holder(self):
        self.process(10, 1, holder=True)
        now = 0

        def panes(remaining):
            nonlocal now
            now = 2
            return PANES

        with self.assertRaises(caller_pane.Unknown):
            self.verify(clock=lambda: now, pane_reader=panes)


class LocateTests(unittest.TestCase):
    """B1379: locate fails closed. Only a socket of another user (a proxy such as Tailscale Serve) returns None."""
    setUp, process, socket_row = LinuxProcTests.setUp, LinuxProcTests.process, LinuxProcTests.socket_row

    def locate(self, **kwargs):
        readers = dict(proc=self.proc, clock=lambda: 0, pane_reader=lambda remaining: PANES)
        readers.update(kwargs)
        return caller_pane.locate(handler(), **readers)

    def test_same_user_holder_inside_or_outside_a_pane(self):
        self.process(12, 10, holder=True)
        self.assertEqual(self.locate(), (12, '%1'))
        self.process(12, 1)
        self.assertEqual(self.locate(), (12, None))

    def test_a_socket_of_another_user_is_a_proxy(self):
        for uid in (0, UID + 1, 1000000):
            with self.subTest(uid=uid):
                self.tcp.write_text('header\n' + self.socket_row(uid))
                self.assertIsNone(self.locate())

    def test_unknown_without_an_established_row(self):
        self.process(10, 1, holder=True)
        closing = self.socket_row(UID).replace(' 01 ', ' 06 ')
        for tcp in ('header\n', 'header\n' + closing, 'header\n' + self.socket_row(UID, hosts=('0200007F', '0100007F'))):
            with self.subTest(tcp=tcp):
                self.tcp.write_text(tcp)
                with self.assertRaises(caller_pane.Unknown):
                    self.locate()

    def test_unknown_when_the_socket_tables_cannot_be_read(self):
        self.process(10, 1, holder=True)

        def read(path):
            if path.endswith(('/net/tcp', '/net/tcp6')):
                raise PermissionError(path)
            return procinfo.read_text(path)

        with self.assertRaises(caller_pane.Unknown):
            self.locate(read_text=read)
        self.tcp.unlink()
        self.tcp6.unlink()
        with self.assertRaises(caller_pane.Unknown):
            self.locate()

    def test_one_unreadable_table_refuses_even_with_a_proxy_row_in_the_other(self):
        # A root-owned row would pass as a proxy. The row of this socket may sit in the table that failed.
        self.tcp.write_text('header\n' + self.socket_row(0))
        for failing in ('/net/tcp', '/net/tcp6'):
            with self.subTest(failing=failing):
                def read(path):
                    if path.endswith(failing):
                        raise PermissionError(path)
                    return procinfo.read_text(path)

                with self.assertRaises(caller_pane.Unknown):
                    self.locate(read_text=read)
        self.tcp6.unlink()  # no IPv6 at all: the tcp table alone decides
        self.assertIsNone(self.locate())
        self.tcp.unlink()
        with self.assertRaises(caller_pane.Unknown):
            self.locate()

    def test_a_truncated_matching_row_refuses_even_beside_a_valid_row(self):
        valid = self.socket_row(0)
        truncated = valid.rsplit(' ', 1)[0] + '\n'  # 9 fields: no inode
        for tcp in (truncated, valid + truncated, truncated + valid):
            with self.subTest(tcp=tcp):
                self.tcp.write_text('header\n' + tcp)
                with self.assertRaises(caller_pane.Unknown):
                    self.locate()

    def test_unknown_for_a_bad_owner_field_or_two_rows(self):
        self.process(10, 1, holder=True)
        bad = self.socket_row(UID).replace(f' {UID} 0 ', ' x 0 ')
        for tcp in ('header\n' + bad, 'header\n' + self.socket_row(UID) + self.socket_row(UID + 1)):
            with self.subTest(tcp=tcp):
                self.tcp.write_text(tcp)
                with self.assertRaises(caller_pane.Unknown):
                    self.locate()

    def test_unknown_when_no_process_holds_a_same_user_socket(self):
        with self.assertRaises(caller_pane.Unknown):
            self.locate()


class DarwinTests(unittest.TestCase):
    def test_lsof_owner_is_checked_against_fresh_parent_links(self):
        output = 'p32\nn[::1]:55001->[::1]:47123\np12\nn127.0.0.1:55001->127.0.0.1:47123\n'
        for parent, error in ((10, None), (20, caller_pane.Mismatch), (1, caller_pane.Mismatch)):
            with self.subTest(parent=parent), patch.object(procinfo, 'DARWIN', True), \
                    patch.object(procinfo.subprocess, 'run', side_effect=[
                        subprocess.CompletedProcess([], 0, stdout=output),
                        subprocess.CompletedProcess([], 0, stdout=f'32 10 0 -1 S {UID}\n12 {parent} 0 -1 S {UID}\n'
                                                                  '1 0 0 -1 S 0\n'),
                    ]) as run:
                options = dict(pane_reader=lambda remaining: PANES, clock=lambda: 0)
                if error is None:
                    caller_pane.verify(handler(), '%1', **options)
                else:
                    with self.assertRaises(error):
                        caller_pane.verify(handler(), '%1', **options)
                self.assertEqual([call.args[0][0] for call in run.call_args_list], ['lsof', 'ps'])
                self.assertEqual([call.kwargs['timeout'] for call in run.call_args_list], [1, 1])

    def test_deadline_expired_after_ancestry_walk(self):
        now = 0
        walk = procinfo.pane_for_pid

        def walk_then_expire(*args):
            nonlocal now
            pane = walk(*args)
            now = 2
            return pane

        with patch.object(procinfo, 'DARWIN', True), patch.object(procinfo, 'socket_owner', return_value=12), \
                patch.object(procinfo, 'darwin_parents', return_value={12: 10}), \
                patch.object(procinfo, 'pane_for_pid', side_effect=walk_then_expire), \
                self.assertRaises(caller_pane.Unknown):
            caller_pane.verify(handler(), '%1', pane_reader=lambda _: PANES, clock=lambda: now)

    def test_unavailable_lsof_is_unknown(self):
        with patch.object(procinfo, 'DARWIN', True), \
                patch.object(procinfo.subprocess, 'run', side_effect=subprocess.TimeoutExpired('lsof', 1)), \
                self.assertRaises(caller_pane.Unknown):
            caller_pane.verify(handler(), '%1', pane_reader=Mock())


@unittest.skipUnless(sys.platform == 'linux', 'Linux socket ownership uses /proc')
class LinuxSocketTests(unittest.TestCase):
    def child(self, code, *args, **kwargs):
        child = subprocess.Popen([sys.executable, '-c', code, *args], **kwargs)

        def cleanup():
            child.kill()
            child.communicate(timeout=5)

        self.addCleanup(cleanup)
        return child

    def test_loopback_child_matches_its_pane_but_not_another_live_pane(self):
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen()
            listener.settimeout(5)
            self.child('import socket, sys\n'
                       'with socket.create_connection(("127.0.0.1", int(sys.argv[1]))) as conn:\n'
                       '    conn.sendall(b"1")\n    conn.recv(1)\n',
                       str(listener.getsockname()[1]))
            other = self.child('import sys; sys.stdin.buffer.read()', stdin=subprocess.PIPE)
            conn, peer = listener.accept()
            with conn:
                conn.settimeout(5)
                self.assertEqual(conn.recv(1), b'1')
                panes = lambda remaining: f'%1 {os.getpid()}\n%2 {other.pid}\n'
                caller_pane.verify(handler(conn, peer), '%1', pane_reader=panes)
                with self.assertRaises(caller_pane.Mismatch):
                    caller_pane.verify(handler(conn, peer), '%2', pane_reader=panes)

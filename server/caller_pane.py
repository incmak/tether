"""Prove the caller pane of a loopback hook request.

The gate stops a tab from naming another pane through the API. A hostile process
running as the same user can still use ``tmux send-keys``.
"""
import os
import re
import subprocess
import sys
import time

import auth
import paths
import procinfo

PANE = re.compile(r'%\d+')
NO_PANE_MESSAGE = 'Run this command in a Tether tab.'
MISMATCH_MESSAGE = (
    'This command did not come from tab {claimed}. Run it in that tab, not from a detached background process.')
UNKNOWN_MESSAGE = 'Tether could not check which tab sent this command. Try again.'


class Mismatch(Exception):
    """The claim is invalid or the socket holder is outside the claimed pane."""


class Unknown(Exception):
    """The socket origin could not be established. The text names the step, for the server log."""


def _pane_list(timeout):
    return subprocess.check_output([paths.TMUX, 'list-panes', '-a', '-F', '#{pane_id} #{pane_pid}'],
                                   text=True, timeout=timeout)


def _panes(output):
    panes, pids = {}, {}
    for line in output.splitlines():
        pane, raw_pid = line.split()
        pid = int(raw_pid)
        if not PANE.fullmatch(pane) or pid <= 0 or pids.get(pane, pid) != pid or panes.get(pid, pane) != pane:
            raise ValueError('Invalid tmux pane list')
        panes[pid], pids[pane] = pane, pid
    return panes, pids


def verify(handler, claimed, **readers):
    """Verify a pane claim against the socket holder and fresh process ancestry."""
    if not isinstance(claimed, str) or not PANE.fullmatch(claimed):
        raise Mismatch
    found = locate(handler, **readers)
    if found is None:
        raise Unknown("another user's socket")
    if found[1] != claimed:
        raise Mismatch


def locate(handler, *, pane_reader=_pane_list, clock=time.monotonic, proc=procinfo.ROOT,
           read_text=procinfo.read_text, list_dir=procinfo.list_dir, read_link=procinfo.read_link,
           uid_of=procinfo.uid_of, uid=None):
    """Return (pid, pane) of the process of this user that holds the loopback socket, or None when another user
    owns the socket (a proxy such as Tailscale Serve). pane is None outside all tmux panes.
    Raise Mismatch for a peer that is not loopback and Unknown when the lookup did not finish.
    On macOS, lsof cannot tell a socket of another user from a failed lookup: both return None (B1393)."""
    deadline = clock() + 2

    def remaining():
        left = deadline - clock()
        if left <= 0:
            raise Unknown('time limit')
        return left

    try:
        peer, peer_port = handler.client_address[:2]
        if not auth.is_loopback(peer):
            raise Mismatch
        local, local_port = handler.connection.getsockname()[:2]
        addresses = (peer, local)
        uid = os.getuid() if uid is None else uid
        if procinfo.DARWIN:
            pid = procinfo.socket_owner(peer_port, local_port, uid, addresses=addresses, timeout=min(1, remaining()))
            if pid is None:
                return None
            panes, _ = _panes(pane_reader(min(1, remaining())))
            parents = procinfo.darwin_parents(min(1, remaining()))
            actual = procinfo.pane_for_pid(pid, panes, parents.__getitem__, remaining)
        else:
            proc = os.fspath(proc)
            # Fail closed (B1379): no row, a socket that is not established or an unreadable table is Unknown.
            # Only a row owned by another user, such as tailscaled for Tailscale Serve, is a proxy.
            rows = procinfo.tcp_socket_rows(peer_port, local_port, proc, read=read_text, check=remaining,
                                            addresses=addresses)
            if len(rows) != 1:
                raise Unknown(f'{len(rows)} socket rows')
            owner, inode = rows[0]
            if owner != uid:
                return None
            if not inode or inode == '0':
                raise Unknown('socket has no inode')
            panes, _ = _panes(pane_reader(min(1, remaining())))

            def parent(pid):
                return procinfo.stat_parent(read_text(f'{proc}/{pid}/stat'))

            # The client is almost always the newest process, so scan from the last pid the kernel gave out, downward,
            # then wrap. When all holders are in one pane, the order changes only the cost.
            # A holder in another pane requires code to run in that pane.
            remaining()
            try:
                last = int(read_text(f'{proc}/sys/kernel/ns_last_pid'))
            except (OSError, ValueError):
                last = float('inf')
            newest_first = sorted((int(name) for name in list_dir(proc) if name.isdigit()),
                                  key=lambda pid: (pid > last, -pid))
            pid = procinfo.pid_with_socket(inode, uid, proc, candidates=newest_first, ls=list_dir, link=read_link,
                                           owner=uid_of, check=remaining)
            if pid is None:
                raise Unknown('no process holds the socket')
            actual = procinfo.pane_for_pid(pid, panes, parent, remaining)
            if procinfo.pid_with_socket(inode, uid, proc, candidates=(pid,), ls=list_dir, link=read_link,
                                       owner=uid_of, check=remaining) is None:
                raise Unknown('the process let go of the socket')
        remaining()
    except (OSError, ValueError, IndexError, KeyError, subprocess.SubprocessError) as exc:
        raise Unknown(repr(exc)) from exc
    return pid, actual


def gate(handler, claimed, *, verify=verify) -> bool:
    """Return True for a verified claim, or send the refusal."""
    try:
        verify(handler, claimed)
    except Mismatch:
        message = (MISMATCH_MESSAGE.format(claimed=claimed)
                   if isinstance(claimed, str) and PANE.fullmatch(claimed) else NO_PANE_MESSAGE)
        handler.respond(403, {'error': message})
        return False
    except Unknown as exc:
        path = str(getattr(handler, 'path', '')).split('?', 1)[0]
        print(f'caller check failed for {path}: {exc}', file=sys.stderr)
        handler.respond(503, {'error': UNKNOWN_MESSAGE})
        return False
    return True

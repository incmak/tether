"""Per-tab host for an Antigravity tab that Tether drives through `agy acp` (B1363 pilot, stage 1).

Run it as the foreground process of the tab's tmux pane:

    python3 server/agy_acp_host.py --cwd DIR [--resume SESSION_ID] [--config model=gemini-4-neon ...]

- It owns `agy acp`: agy runs in its own session with stdio pipes, so keys in the pane never reach agy.
- It holds the ACP session: session id, config options, the running turn, and every pending permission request.
  A Tether backend restart does not stop it. Tether reconnects and reads a snapshot.
- It serves Tether on a Unix socket. Only the verified Tether server may use it (socket rules 1-3 in
  .release-work B1363 PROBES.md, "Host socket"). Everyone else, including agy and every command agy starts,
  is refused before the first byte is read. The peer is checked again before every operation.

Authority stays valid only until the operation takes effect:
- An approval is never answered by default. A pending request belongs to the turn that was running when it came.
  Tether answers it only with the exact binding (pane, host instance, session, request id, toolCallId, optionId),
  and only while that turn runs and is not being cancelled. Cancel, the end of its tool call, the end of its turn,
  the end of agy's stream and shutdown each answer it "cancelled" once and remove it.
- One event loop thread owns all host state, agy's pipes, the socket and the pane. Signals only wake it.
- A write that carries authority (prompt, answer, cancel, set_config) takes effect in one loop step: just before its
  first byte, and before each later part of a prompt, the host checks the peer again (never a cached check), then the
  signals, the peer's hangup, shutdown, the stream, its deadline, and the turn or approval it is bound to. While any
  input waits (a signal, a request line, agy output, a part of an agy line) the write waits and the loop applies that
  input first. A write counts only once agy's pipe has its last byte. A failed peer check refuses every client of that
  peer process, so none of its operations is written.
- Crash-only fail-closed rule: any unexpected BaseException in the host (main loop, startup I/O, callbacks, timers,
  watchdog thread, peer checks, write checks, waitid, cancel, kill, abort, shutdown) kills agy's process group with
  SIGKILL under ``_reap_lock`` (retrying every error except ESRCH) and calls ``os._exit(3)`` at once, with no
  in-process recovery or cleanup. Input guards (malformed frames, duplicate keys, NaN/Infinity, stale ids, peer
  refusals) refuse and continue; protocol violations from agy end the session and exit 3.
- Answer and prompt outcomes (three states): ``HostClient`` settles an ``answer`` or a ``prompt`` as
  (1) ``ok: True`` when the host confirms it;
  (2) ``ok: False`` with a host error or ``session_ended`` when it provably never reached the host write; or
  (3) ``ok: False, code: 'outcome_unknown', sent: True, confirmed: False`` on EOF or deadline after it was
  sent to the host.
- Once a close, a signal or the end of agy's stream is observed before ``os.write()`` starts, every write from Tether
  is refused. By design, no userland check can close the kernel/userland window between checking signals/hangup and
  entering ``os.write()``; once ``os.write()`` starts, the Allow counts as sent.
- Stopping agy never waits for a write: all writes are nonblocking, and the TERM/KILL ladder runs on its own deadlines.
  Only a crash-bounded watchdog thread runs beside the loop; it sends SIGKILL to agy's group when the stop overruns.
"""
import argparse
import collections
import contextlib
import ctypes
import errno
import json
import os
from pathlib import Path
import re
import secrets
import select
import selectors
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import uuid

import acp_jsonrpc
from acp_jsonrpc import Closed, RpcError
import claude_acp
import cleared_chats
import codex_acp
import paths
import procinfo

PROTOCOL_VERSION = 1
MAX_LINE = 1 << 20
MAX_PROMPT_CHARS = 100_000
MAX_QUEUE = 20  # messages that may wait for the turn to end
QUEUE_BYTES = 256 << 10  # their size as JSON: the snapshot must fit one socket message
TAKEN_IDS = 50  # ids of the last queued messages taken back unsent: a page that sent one stops showing Sending (B1942)
EVENT_BUFFER = 2000
EVENT_BYTES = 8 << 20
MAX_UPDATE_BYTES = 256 << 10
MAX_EVENT_BYTES = 1 << 20  # one event; a larger one is kept as its type and size
MAX_PENDING = 100
MAX_TOOL_TITLES = 1000
MAX_ENDED_TOOLS = 10_000  # ended tool calls kept per turn; past it every approval of the turn is refused
MAX_OPTION_TEXT = 1000
CLIENT_BYTES = 16 << 20  # bytes that may wait for one Tether client; past it the client is dropped
PANE_BYTES = 256 << 10  # bytes that may wait for the pane; later lines are dropped while it is paused
MAX_CLIENTS = 16  # Tether connections at once; a later one is refused
MAX_POISONED = 1000  # duplicate request ids kept per turn; past it every approval of the turn is refused
MAX_SESSION_ID = 256  # longer session ids would push an atomic frame past PIPE_BUF
SETTLE_PASSES = 4  # read and apply passes in one step before its writes; past it frames that carry authority wait
AGY_READS = 16  # reads of 64 KiB from agy's stdout in one pass
CLIENT_LINES = 16  # request lines from one Tether client in one pass
ACCEPT_BATCH = 8  # connections accepted in one step
CLIENT_VERIFY = 0.1  # the least time between two peer checks of a client whose output waits
READ_KINDS = ('signal', 'agy-out', 'agy-exit', 'client', 'stdin')  # the inputs a step must read before it writes
STEP = 0.25  # the longest one loop step waits
STOP_GRACE = 5.0
KILL_GRACE = 2.0
WATCHDOG = STOP_GRACE + 2 * KILL_GRACE + 10.0
SESSION_TIMEOUT = 120.0
CONFIG_TIMEOUT = 30.0
WITHDRAWING_CONFIG = ('model',)  # settings whose answer may withdraw other options (a model has its own)
MAX_LATE_SETTINGS = 8  # settings past their deadline whose answer agy still owes; past it the session ends
MAX_TASKS = 200  # background commands and monitors that the snapshot names
MAX_CANCEL_WAITERS = 4  # Tether cancels that wait for one session/cancel delivery; a later one gets "busy"
CLOSE_TIMEOUT = 5.0
SUN_PATH_MAX = 107
PR_SET_CHILD_SUBREAPER = 36
SO_PEERPIDFD = getattr(socket, 'SO_PEERPIDFD', 77)
PANE = re.compile(r'%\d+')
PYTHON = re.compile(r'python3(\.\d+t?)?')  # t: a free-threaded build, such as python3.14t
CONTROL = re.compile(r'[\x00-\x1f\x7f-\x9f]')
HINT = 'This tab takes input in Tether chat.'
REFUSED = 'This socket serves Tether only.'
NO_LISTENER = '0 listeners on port'  # how the gate's reason starts while Tether restarts
NOT_TRUSTED = ('Antigravity does not trust {cwd}. Open the folder in an Antigravity terminal tab and trust it '
               'there first. Tether does not change folder trust.')
CONFIG_ORDER = ('model', 'thought_level', 'effort', 'reasoning_effort', 'mode')
REQUIRED_CONFIG = ('mode',)  # a mode that agy refuses stops the start; model and effort only warn
REQUEST_METHODS = frozenset({'session/request_permission', 'elicitation/create'})  # ACP methods that must arrive as requests (with id)
NOTIFICATION_METHODS = frozenset({'session/update'})  # ACP methods that must arrive as notifications (without id)
STOP_SIGNALS = frozenset({signal.SIGINT, signal.SIGHUP, signal.SIGTERM})
PANE_CLOSED_ERRNOS = frozenset({errno.EPIPE, errno.EIO, errno.ENXIO, errno.ECONNRESET})
UNSUPPORTED_ERRNOS = frozenset({errno.ENOPROTOOPT, errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL})
PIDFD_UNSUPPORTED_ERRNOS = frozenset({errno.ENOSYS, errno.EOPNOTSUPP, errno.ESRCH})
PANE_OPEN_FALLBACK_ERRNOS = frozenset({errno.ENOENT, errno.ENXIO, errno.EACCES, errno.EOPNOTSUPP, errno.EINVAL, errno.EBADF})
DEFAULT_CLIENT_TIMEOUT = 15.0


def _killpg_retry(pid, sig):
    """Send ``sig`` to process group ``pid``, retrying on EINTR. Only ESRCH means gone; any other error propagates
    to the crash path, which retries SIGKILL and exits 3."""
    for _ in range(32):
        try:
            os.killpg(pid, sig)
            return
        except InterruptedError:
            continue
        except ProcessLookupError:
            return
    os.killpg(pid, sig)


class _CrashTimer(threading.Timer):
    """Watchdog timer whose entire thread body (including Event.wait) runs inside the crash boundary."""

    def __init__(self, interval, function, on_crash):
        super().__init__(interval, function)
        self._on_crash = on_crash

    def run(self):
        try:
            super().run()
        except BaseException:
            self._on_crash()


AUTO_TURN = 'the agent started a turn by itself'  # why a queued prompt was not written
INTERNAL = 'internal'  # authority of the host itself: shutdown, Ctrl-C in the pane
STARTUP = 'startup'  # authority of the start: refused once a signal comes
QUEUED = 'queued'  # authority of a queued message: its caller passed the peer check when Tether took the message
HOST_AUTHORITY = (INTERNAL, STARTUP, QUEUED)  # every other authority is a Client


class StartError(Exception):
    """The host cannot start. The message is shown in the pane."""


class Refused(Exception):
    """A socket peer is not the verified Tether server."""


class OpError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


# --- folder trust (option A: start only in a folder agy already trusts; read-only, exact match) -------------------

def trusted(cwd, settings=None):
    """True when agy's trustedWorkspaces lists the resolved folder exactly. A symlink spelling does not count.

    Fails closed on any read or parse error.
    """
    settings = Path(settings) if settings else paths.ANTIGRAVITY / 'settings.json'
    try:
        data = json.loads(settings.read_text())
    except (OSError, ValueError, RecursionError):
        return False
    entries = data.get('trustedWorkspaces') if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return False
    wanted = os.path.realpath(cwd)
    return any(isinstance(entry, str) and entry == wanted for entry in entries)


# --- socket rules 1-3 -----------------------------------------------------------------------------------------------

def secure_dir(path):
    """Rule 1: a folder that only this user can enter."""
    path = Path(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise StartError(f'The socket folder {path} is not a folder of this user.')
    if info.st_mode & 0o077:
        os.chmod(path, 0o700)
    return path


def bind_socket(path):
    """Rule 1: a 0600 socket. The umask covers the moment between bind and chmod."""
    if len(os.fsencode(path)) > SUN_PATH_MAX:
        raise StartError(f'The socket path is longer than {SUN_PATH_MAX} bytes: {path}')
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old = os.umask(0o177)
    try:
        sock.bind(os.fspath(path))
    finally:
        os.umask(old)
    os.chmod(path, 0o600)
    sock.listen(8)
    return sock


def set_subreaper():
    """Rule 2 support: orphans of agy's commands (double fork, setsid) stay under this host, so they stay refused."""
    if not sys.platform.startswith('linux'):
        raise StartError('The Antigravity ACP pilot and direct Claude tabs run on Linux only.')
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        raise StartError(f'prctl(PR_SET_CHILD_SUBREAPER) failed: errno {ctypes.get_errno()}')


def peer_credentials(conn):
    pid, uid, _gid = struct.unpack('3i', conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))
    return pid, uid


def peer_pidfd(conn):
    """A pidfd for the socket peer (Linux 6.5+), or None when unsupported. Unexpected OSErrors propagate."""
    try:
        fd = conn.getsockopt(socket.SOL_SOCKET, SO_PEERPIDFD)
    except OSError as exc:
        if exc.errno in UNSUPPORTED_ERRNOS:
            return None
        raise
    return fd if fd >= 0 else None


def pidfd_pid(fd):
    """The pid that a pidfd names, or -1 once that process has exited."""
    with open(f'/proc/self/fdinfo/{fd}') as handle:
        for line in handle:
            if line.startswith('Pid:'):
                return int(line.split()[1])
    raise ValueError('pidfd without Pid')


class Peer:
    """The identity of one socket peer, captured at accept: pid, uid, start time, and a pidfd when the kernel has one."""

    def __init__(self, pid, uid, start, pidfd=None):
        self.pid = pid
        self.uid = uid
        self.start = start
        self.pidfd = pidfd

    def close(self):
        fd, self.pidfd = self.pidfd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


class PeerGate:
    """Decide whether a socket peer is the Tether server. Default deny; any /proc error refuses.

    Rule 2: refuse every process in this host's own tree (agy and all it starts).
    Rule 3: accept only the process that holds Tether's single LISTEN socket on host:port, and only when its program
    is Tether's server.py. The owner is looked up again before every operation; it is never cached.
    The peer must still be the same process each time: its pidfd still names it, and its start time is unchanged.
    A same-user process can copy the program path and command line while Tether is down, so the program check
    narrows the restart gap and does not close it.
    """

    def __init__(self, *, port, host, server_script, own_pid=None, uid=None, proc='/proc', pidfd_pid=pidfd_pid):
        self.port = port
        self.host = host
        self.server_script = os.path.realpath(server_script)
        self.own_pid = os.getpid() if own_pid is None else own_pid
        self.uid = os.getuid() if uid is None else uid
        self.proc = os.fspath(proc)
        self.pidfd_pid = pidfd_pid

    def identify(self, conn):
        """Capture and check the peer of a new connection. Returns a Peer; the caller closes it."""
        pid, uid = peer_credentials(conn)
        if pid <= 0:
            raise Refused('no peer process')
        pidfd = peer_pidfd(conn)
        try:
            start = procinfo.start_ticks(pid, Path(self.proc))
        except (OSError, ValueError, IndexError) as exc:
            if pidfd is not None:
                os.close(pidfd)
            raise Refused(f'could not check the peer ({type(exc).__name__})') from exc
        peer = Peer(pid, uid, start, pidfd)
        try:
            self.verify(peer)
        except BaseException:
            peer.close()
            raise
        return peer

    def verify(self, peer):
        """Check the peer again: the same process, still the Tether listener. Run before every operation."""
        self.same_process(peer)
        self.check_pid(peer.pid, peer.uid)
        self.same_process(peer)  # the checks above read /proc by pid; the process must not have changed meanwhile

    def same_process(self, peer):
        try:
            if peer.pidfd is not None and self.pidfd_pid(peer.pidfd) != peer.pid:
                raise Refused('the peer process has exited')
            if procinfo.start_ticks(peer.pid, Path(self.proc)) != peer.start:
                raise Refused('the peer pid now names another process')
        except (OSError, ValueError, IndexError) as exc:
            raise Refused(f'the peer process has exited ({type(exc).__name__})') from exc

    def check(self, conn):
        pid, uid = peer_credentials(conn)
        self.check_pid(pid, uid)
        return pid

    def check_pid(self, pid, uid):
        if uid != self.uid:
            raise Refused('another user')
        if pid <= 0:
            raise Refused('no peer process')
        try:
            if self.in_own_tree(pid):
                raise Refused('a process that this tab started')
            listeners = procinfo.listen_socket_inodes(self.port, self.uid, self.proc)
            if len(listeners) != 1:
                raise Refused(f'{len(listeners)} listeners on port {self.port}, not 1')
            table, address, inode = listeners[0]
            if address != procinfo.tcp_address_hex(self.host, table):
                raise Refused(f'the listener on port {self.port} is not on {self.host}')
            holder = procinfo.pid_with_socket(inode, self.uid, self.proc, candidates=(pid,))
            if holder != pid:
                raise Refused(f'not the process that listens on port {self.port}')
            self.check_program(pid)
        except (OSError, ValueError, IndexError, UnicodeDecodeError) as exc:
            raise Refused(f'could not check the peer ({type(exc).__name__})') from exc

    def in_own_tree(self, pid):
        seen = set()
        while pid > 1:
            if pid == self.own_pid:
                return True
            if pid in seen:
                raise ValueError('process parent cycle')
            seen.add(pid)
            pid = procinfo.stat_parent(procinfo.read_text(f'{self.proc}/{pid}/stat'))
        return False

    def check_program(self, pid):
        exe = os.path.realpath(procinfo.read_link(f'{self.proc}/{pid}/exe'))
        if not PYTHON.fullmatch(os.path.basename(exe)):
            raise Refused('the listener is not a Python process')
        argv = procinfo.read_bytes(f'{self.proc}/{pid}/cmdline').split(b'\0')
        if len(argv) < 2 or not argv[1]:
            raise Refused('the listener has no script argument')
        script = os.fsdecode(argv[1])
        if not os.path.isabs(script):
            script = os.path.join(procinfo.read_link(f'{self.proc}/{pid}/cwd'), script)
        if os.path.realpath(script) != self.server_script:
            raise Refused('the listener does not run Tether server.py')


# --- the host -------------------------------------------------------------------------------------------------------

def _option_values(option):
    values = []
    items = option.get('options')
    for item in items if isinstance(items, list) else ():
        if isinstance(item, dict) and isinstance(item.get('options'), list):  # a group of options
            values.extend(sub.get('value') for sub in item['options'] if isinstance(sub, dict))
        elif isinstance(item, dict):
            values.append(item.get('value'))
    return values


def _current_value(options, config_id):
    option = next((o for o in options if isinstance(o, dict) and o.get('id') == config_id), None)
    return option.get('currentValue') if option else None


def _terminal_tool_call(params, session_id):
    """The toolCallId when a permission request for this session reports a completed or failed tool, else None.
    Checked independently of option validation so malformed options cannot hide a terminal tool status."""
    if not isinstance(params, dict) or params.get('sessionId') != session_id:
        return None
    tool_call = params.get('toolCall')
    if not isinstance(tool_call, dict):
        return None
    call_id = tool_call.get('toolCallId')
    if isinstance(call_id, str) and tool_call.get('status') in ('completed', 'failed'):
        return call_id
    return None


def _valid_permission(params, session_id):
    if not isinstance(params, dict) or params.get('sessionId') != session_id:
        return False
    tool_call, options = params.get('toolCall'), params.get('options')
    if not isinstance(tool_call, dict) or not isinstance(tool_call.get('toolCallId'), str):
        return False
    if not isinstance(options, list) or not 1 <= len(options) <= 20:
        return False
    ids = []
    for option in options:
        if not isinstance(option, dict) or not all(isinstance(option.get(key), str)
                                                   and len(option[key]) <= MAX_OPTION_TEXT
                                                   for key in ('optionId', 'name', 'kind')):
            return False
        ids.append(option['optionId'])
    return len(set(ids)) == len(ids)


def _valid_elicitation(params, session_id):
    if not isinstance(params, dict):
        return False
    if 'sessionId' in params and params.get('sessionId') != session_id:
        return False
    mode = params.get('mode')
    if mode is not None and mode != 'form':
        return False
    message = params.get('message')
    if message is not None and not isinstance(message, str):
        return False
    schema = params.get('requestedSchema')
    if not isinstance(schema, dict) or not isinstance(schema.get('properties'), dict) or not schema['properties']:
        return False
    if 'toolCallId' in params and params.get('toolCallId') is not None and not isinstance(params.get('toolCallId'), str):
        return False
    return _size(params) <= MAX_UPDATE_BYTES


def _slim_elicitation(params):
    """The elicitation form fields Tether shows for a question card."""
    out = {'requestedSchema': params['requestedSchema']}
    if isinstance(params.get('message'), str):
        out['message'] = params['message'][:4000]
    if isinstance(params.get('mode'), str):
        out['mode'] = params['mode']
    if isinstance(params.get('title'), str):
        out['title'] = params['title'][:400]
    return _slim(out)


def _same_id(a, b):
    return type(a) is type(b) and a == b


def _size(value):
    return len(json.dumps(value, separators=(',', ':'), allow_nan=False))


def _slim(value, limit=MAX_UPDATE_BYTES):
    """Keep a large object from agy as its short scalar fields, marked truncated, so one frame cannot fill memory.

    The fields are added one by one while the result stays within ``limit`` bytes, so many short fields cannot add up.
    """
    if _size(value) <= limit:
        return value
    small = {'truncated': True}
    used = _size(small)
    for key, item in value.items():
        if not (isinstance(item, (bool, int, float, type(None))) or (isinstance(item, str) and len(item) <= 1024)):
            continue
        cost = _size({key: item})  # one field as its own object: a bound on what it adds, comma included
        if used + cost > limit:
            break
        small[key] = item
        used += cost
    return small


def _edit_diffs(content):
    """The file changes of an edit, cut short enough for an approval card: every path (up to 50), the first 3 texts."""
    diffs = [d for d in content if isinstance(d, dict) and d.get('type') == 'diff' and isinstance(d.get('path'), str)]
    return [{'type': 'diff', 'path': d['path'][:1024], **({k: d[k][:700] for k in ('oldText', 'newText') if isinstance(d.get(k), str)}
                                                          if i < 3 else {})} for i, d in enumerate(diffs[:50])]


def _complete_option(option):
    """True for a config option that names itself, its current value, and every choice, the current one among them."""
    if not isinstance(option, dict) or not isinstance(option.get('id'), str):
        return False
    values = _option_values(option)
    return bool(values) and all(isinstance(v, str) for v in values) and option.get('currentValue') in values


def _complete_options(options):
    """True for a configOptions list that is not empty, in which every option is complete (see _complete_option),
    no id comes twice, and every option in REQUIRED_CONFIG is present."""
    if not isinstance(options, list) or not options or _size(options) > MAX_UPDATE_BYTES \
            or not all(map(_complete_option, options)):
        return False
    ids = [o['id'] for o in options]
    return len(set(ids)) == len(ids) and all(config_id in ids for config_id in REQUIRED_CONFIG)


def _slim_option_meta(meta):
    """Keep short scalar metadata fields on a permission option (e.g. securityWarning) within a strict byte bound."""
    if not isinstance(meta, dict):
        return None
    out = {}
    used = 2
    for key, val in meta.items():
        if not isinstance(key, str) or not 0 < len(key) <= 128:
            continue
        if isinstance(val, str):
            val = val[:MAX_OPTION_TEXT]
        elif not isinstance(val, (bool, int, float, type(None))):
            continue
        cost = _size({key: val})
        if used + cost > 2048:
            break
        out[key] = val
        used += cost
    return out or None


def _slim_options(options):
    """The permission options as Tether shows them: id, name, kind, plus bounded description/_meta (e.g. securityWarning)."""
    out = []
    for o in options:
        item = {key: o[key] for key in ('optionId', 'name', 'kind') if key in o}
        if isinstance(o.get('description'), str) and o['description']:
            item['description'] = o['description'][:MAX_OPTION_TEXT]
        meta = _slim_option_meta(o.get('_meta'))
        if meta:
            item['_meta'] = meta
        out.append(item)
    return out


def _selected_size(rid, options):
    """The length of the longest "selected" answer to a permission request with this id."""
    return max(len(acp_jsonrpc.encode(acp_jsonrpc.response_frame(
        rid, {'outcome': {'outcome': 'selected', 'optionId': o['optionId']}}))) for o in options)


def _config_result(result, config_id, known):
    """The configOptions of a set_config answer, or None when the answer is incomplete.

    Complete: an object whose configOptions list is complete (every option with its id, its choices and a current
    value among them), holds the option that was set, and holds every option id that agy had when it read the
    setting (``known``). A model change alone may withdraw options: each model has its own (rebuild r2 backlog 11).
    """
    if not isinstance(result, dict) or _size(result) > MAX_UPDATE_BYTES:
        return None
    options = result.get('configOptions')
    if not _complete_options(options):
        return None
    ids = {o['id'] for o in options}
    if config_id not in ids or (config_id not in WITHDRAWING_CONFIG and not known <= ids):
        return None
    return options


def _stop_reason(result):
    """The stopReason of a session/prompt result, or None when the result is not an object with one."""
    stop = result.get('stopReason') if isinstance(result, dict) else None
    return stop if isinstance(stop, str) and 0 < len(stop) <= 64 else None


def _text(value, default):
    return value if isinstance(value, str) and value else default


class Client:
    """One verified Tether connection, served by the host loop. Replies and events go out in order, nonblocking.

    A client that does not read is dropped once CLIENT_BYTES wait for it; it reconnects and reads a snapshot.
    """

    def __init__(self, sock, peer, on_drop):
        self.sock = sock
        self.peer = peer
        self.pid = peer.pid
        self.subscribed = False
        self.dropped = False
        self.finishing = False  # drop once what waits is written; read nothing more
        self.refused = False  # its peer failed a check: it gets no more output, only its last refusal line
        self.verify_at = 0.0  # the earliest time of its next peer check for waiting output; output goes only after one
        self.inbuf = bytearray()
        self.outbuf = bytearray()
        self._on_drop = on_drop

    def send(self, obj):
        if self.dropped:
            return
        data = (json.dumps(obj, separators=(',', ':'), allow_nan=False) + '\n').encode()
        if len(self.outbuf) + len(data) > CLIENT_BYTES:
            self.drop()
            return
        self.outbuf += data

    def flush(self):
        """Write what the socket takes now. Never blocks."""
        while self.outbuf and not self.dropped:
            try:
                written = self.sock.send(self.outbuf)
            except (BlockingIOError, InterruptedError):
                return
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.drop()
                return
            del self.outbuf[:written]
        if self.finishing and not self.outbuf:
            self.drop()

    def hung_up(self):
        """True once the peer closed its side or the socket failed, even while requests wait unread."""
        if self.dropped:
            return True
        poller = select.poll()
        try:
            poller.register(self.sock, select.POLLRDHUP | select.POLLHUP | select.POLLERR)
            return bool(poller.poll(0))
        except ValueError:
            return True

    def finish(self):
        """Send what waits, then drop. Used on refusal and at shutdown, so the last lines reach Tether."""
        self.finishing = True
        self.flush()

    def drop(self):
        if self.dropped:
            return
        self.dropped = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.peer.close()
        self._on_drop(self)


class PaneWriter:
    """Lines for the pane. A terminal paused with Ctrl-S must not block the host.

    The pane is opened again as a new nonblocking file description, so fd 1 itself never turns nonblocking. The loop
    writes what the pane takes; lines past PANE_BYTES are dropped (the chat still has every event). A regular file
    never blocks and is written directly. An output that cannot be opened again is written only while it is writable.
    """

    def __init__(self, out):
        self.out = out
        self.fd = None
        self.probe = False  # write only after select says the fd takes bytes
        self.own = False
        self.buffer = bytearray()
        try:
            fd = out.fileno()
        except (OSError, ValueError, AttributeError):
            return  # a file object without a descriptor (tests): write at once
        try:
            out.flush()
            if stat.S_ISREG(os.fstat(fd).st_mode):
                self.fd = fd
                return
            self.fd = os.open(f'/proc/self/fd/{fd}', os.O_WRONLY | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC)
            self.own = True
        except OSError as exc:
            if exc.errno in PANE_OPEN_FALLBACK_ERRNOS:
                self.fd, self.probe = fd, True
            else:
                raise

    @property
    def wants_write(self):
        return self.fd is not None and bool(self.buffer)

    def write(self, line):
        if self.fd is None:
            if self.out is not None:
                try:
                    self.out.write(line)
                    self.out.flush()
                except (OSError, ValueError):
                    pass
            return
        data = line.encode(errors='replace')
        if len(self.buffer) + len(data) <= PANE_BYTES:
            self.buffer += data
        self.flush()

    def flush(self):
        while self.fd is not None and self.buffer:
            if self.probe:
                try:
                    if not select.select([], [self.fd], [], 0)[1]:
                        return
                except (OSError, ValueError):
                    self._lost()
                    return
            try:
                written = os.write(self.fd, self.buffer[:512] if self.probe else self.buffer)
            except (BlockingIOError, InterruptedError):
                return
            except OSError as exc:
                if exc.errno in PANE_CLOSED_ERRNOS:
                    self._lost()
                    return
                raise
            del self.buffer[:written]

    def _lost(self):
        self.buffer.clear()
        self.fd = self.out = None


PENDING = object()  # dispatch: the reply comes later, when the frame is written or the agent answers


class Host:
    """The host. One event loop (``_step``) owns all of its state, agy's pipes, the socket and the pane.

    Only the watchdog Timer of ``_finish`` runs on another thread; it only sends SIGKILL to agy's group.
    """

    def __init__(self, *, cwd, pane, agy_argv, gate, runtime_dir, resume=None, config=(), settings=None, out=None,
                 stdin_fd=0, clock=time.time, monotonic=time.monotonic, exit_fn=os._exit, agent='antigravity',
                 context=None):
        self.agent = agent  # 'antigravity', 'claude' or 'codex': the ACP program of this tab. Names below say "agy" for all.
        self.adapted = agent in ('claude', 'codex')  # an adapter runs the agent below it; both speak the same extensions
        self.name, self.prog = {'claude': ('Claude', 'Claude'), 'codex': ('Codex', 'Codex')}.get(agent, ('Antigravity', 'agy'))
        self.cwd = os.path.realpath(cwd)  # trust and agy both use the resolved folder, never a symlink spelling
        self.pane = pane
        self.agy_argv = list(agy_argv)
        self.gate = gate
        self.runtime_dir = Path(runtime_dir)
        self.resume_id = resume
        self.context = context  # the brief of the chat that /clear ended (cleared_chats.py)
        self._away = False  # True after the pane log said that Tether is restarting
        self.desired = dict(config)
        self.settings = settings
        self.out = out or sys.stdout
        self.pane_log = PaneWriter(self.out)
        self.stdin_fd = stdin_fd
        self.clock = clock
        self.mono = monotonic
        self._exit = exit_fn
        self.instance = uuid.uuid4().hex
        self.state = 'starting'
        self.session_id = None
        self.agent_info = {}
        self.capabilities = {}
        self.config_options = []
        self.modes = None
        self.turn = None  # {'token', 'started_at', 'sent', 'cancelling'}
        self.pending = {}  # request id -> entry; each entry names the turn it belongs to
        self.queue = []  # messages sent while the agent worked (B1930); see _queue_prompt
        self.taken = collections.deque(maxlen=TAKEN_IDS)  # ids that unqueue gave back, oldest first (B1942)
        self.last_turn = None  # how the last turn ended: {'token', 'stop_reason', 'error', 'ended_at'} (B1477)
        self.poisoned = set()  # (type, id) of request ids that agy sent twice in this turn
        self.tool_titles = {}
        self.call_turns = {}  # toolCallId -> the turn that started it: Stop ends the commands of one turn only
        self.edit_diffs = {}  # toolCallId -> _edit_diffs: Codex names no change in its approval request
        self._auto = None  # id of the turn that Claude started by itself and that still runs (B1774)
        self._commands = {}  # pid -> start time: processes that ran below Claude when the host began to stop it
        self.tasks = {}  # asyncTaskId -> {'id', 'kind', 'name', 'started_at', 'can_stop'}: Claude's background work
        self.ended_tools = set()  # toolCallIds that completed or failed in this turn; never evicted
        self.ended_overflow = False  # more than MAX_ENDED_TOOLS ended: every approval is refused until the next turn
        self.poison_overflow = False  # more than MAX_POISONED duplicate ids: every approval is refused until then
        self._open_responses = {}  # (type, id) -> answers to agy requests that wait in the queue
        self.events = collections.deque()
        self.event_bytes = 0
        self.seq = 0
        self.clients = set()
        self.agy = None
        self._agy_pid = None
        self.conn = None
        self.listener = None
        self.socket_path = None
        self.socket_id = None
        self.stderr_path = None
        self.stderr_id = None
        self.ready_path = None
        self.ready_id = None
        self._replaying = False
        self._shutdown = None
        self._sig_cancel = False
        self._signals = collections.deque()  # signal numbers that handlers recorded; the loop applies them
        self._wakeup = None  # read end of the signal wakeup pipe
        self._agy_gone = False
        self._agy_in = None  # agy's stdin descriptor, nonblocking
        self._agy_out = None  # agy's stdout descriptor, nonblocking
        self._agy_attached = False
        self._agy_pidfd = None
        self._stdin_reader = None  # a nonblocking descriptor of our own on the pane's stdin
        self._session_ended = None  # why the host ended the agy session (fail closed), or None
        self._cancel_delivery = None  # {'turn', 'state', 'result', 'waiters'}: the session/cancel of the running turn
        self._stopping_tasks = set()  # ids of the tasks whose stop answer Claude still owes: one request per task
        self._late_settings = 0  # settings past their deadline whose answer agy still owes
        self._busy = False  # the last pump ended with input still unread: frames that carry authority wait
        self._reap_lock = threading.RLock()  # serializes reap with graceful and emergency group kills across threads
        self._agy_reaped = False
        self._sel = None
        self._timers = []
        self._open_ops = set()  # pending Tether ops; settled once on normal shutdown or by HostClient on crash
        self._stdin_resume = None
        self._writing_authority = False
        self._writing_client = None
        self.config_timeout = CONFIG_TIMEOUT

    # pane log and crash-only boundary ------------------------------------------------------------------------------
    def say(self, text):
        self.pane_log.write(f"{time.strftime('%H:%M:%S')} {CONTROL.sub(' ', str(text))}\n")

    def _note_commands(self):
        """Remember what runs below the agent now: once it has exited, its commands are no longer below it."""
        if self.adapted and self.agy is not None and not self._agy_reaped:
            self._commands.update(claude_acp.commands_below(self.agy.pid))

    def _kill_agy_now(self):
        """Last-resort SIGKILL of agy's entire process group under _reap_lock.
        Retries up to 32 times on every exception except ESRCH (ProcessLookupError); never falls back to leader-only
        kill; never signals an already-reaped PID. By design, retries are bounded so the crash path does not loop
        forever: if all 32 attempts fail, it logs loudly to stderr and returns so _crash() exits non-zero (3)."""
        with self._reap_lock:
            pid = self._agy_pid if self._agy_pid is not None else getattr(self.agy, 'pid', None)
            if not isinstance(pid, int) or pid <= 0 or self._agy_reaped:
                return
            if self.agy is not None and getattr(self.agy, 'returncode', None) is not None:
                self._agy_reaped = True
                self._agy_pid = None
                return
            try:
                os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            except ChildProcessError:
                self._agy_reaped = True
                self._agy_pid = None
                return
            except BaseException:
                pass  # waitid itself may have failed (e.g. EINVAL); still target the process group
            last_exc = None
            for _ in range(32):
                try:
                    os.killpg(pid, signal.SIGKILL)
                    return
                except ProcessLookupError:
                    return
                except BaseException as exc:
                    last_exc = exc
                    continue
            try:
                os.write(2, f'agy_acp_host: CRITICAL: SIGKILL failed 32 times for agy group {pid}: {last_exc!r}\n'
                         .encode(errors='replace'))
            except BaseException:
                pass

    def _crash(self):
        """Crash-only fail-closed rule: kill agy's process group and exit immediately with status 3.
        Do no other in-process cleanup or recovery; HostClient settles open ops on EOF."""
        try:
            try:
                self._note_commands()
            except BaseException:
                pass  # the kill of the group below matters more
            try:
                self._kill_agy_now()
            finally:
                claude_acp.kill_commands(self._commands)
        finally:
            self._exit(3)

    # events --------------------------------------------------------------------------------------------------------
    def emit(self, event):
        if event.get('type') == 'turn_ended':
            error = event.get('error')  # kept short: the snapshot must fit one socket message
            self.last_turn = {'token': event.get('turn'), 'stop_reason': event.get('stop_reason'),
                              'error': error[:200] if isinstance(error, str) else error, 'ended_at': time.time()}
        self.seq += 1
        item = {'seq': self.seq, 'event': event}
        size = _size(item)
        if size > MAX_EVENT_BYTES:  # keep its type and say how large it was; Tether reads a snapshot instead
            item = {'seq': self.seq, 'event': {'type': event.get('type'), 'truncated': True, 'bytes': size}}
            size = _size(item)
        self.events.append((item, size))
        self.event_bytes += size
        while len(self.events) > EVENT_BUFFER or self.event_bytes > EVENT_BYTES:
            self.event_bytes -= self.events.popleft()[1]
        for client in list(self.clients):
            if client.subscribed:
                client.send(item)

    def event_list(self):
        return [item for item, _size in self.events]

    def set_state(self, state):
        if self.state != state:
            self.state = state
            self.emit({'type': 'state', 'state': state})

    def public_pending(self, entry):
        kind = entry.get('kind', 'permission')
        if kind == 'elicitation':
            return {key: entry[key] for key in ('kind', 'approval_id', 'request_id', 'tool_call_id', 'elicitation',
                                                'received_at')}
        return {'kind': 'permission', **{key: entry[key] for key in ('approval_id', 'request_id', 'tool_call_id',
                                                                     'tool_call', 'options', 'received_at')}}

    def snapshot(self):
        return {
            'instance': self.instance, 'pid': os.getpid(), 'pane': self.pane, 'cwd': self.cwd,
            'session_id': self.session_id, 'agent': self.agent_info, 'program': self.agent, 'state': self.state,
            'turn': {key: self.turn[key] for key in ('token', 'started_at', 'sent', 'cancelling')} if self.turn else None,
            'config_options': self.config_options,
            'modes': self.modes, 'pending': [self.public_pending(e) for e in self.pending.values()],
            'tasks': [dict(task) for task in self.tasks.values()],
            'seq': self.seq, 'last_turn': dict(self.last_turn) if self.last_turn else None,
            'queue': self.public_queue(),  # Tether also reads from this key that the host can queue
            'taken': list(self.taken),
        }

    def public_queue(self):
        return [dict(entry) for entry in self.queue]

    # the loop ------------------------------------------------------------------------------------------------------
    @property
    def sel(self):
        if self._sel is None:
            self._sel = selectors.DefaultSelector()
        return self._sel

    def _interest(self, fileobj, events, data):
        """Watch fileobj for events (0: stop watching it)."""
        try:
            key = self.sel.get_key(fileobj)
        except (KeyError, ValueError):
            key = None
        if not events:
            if key is not None:
                self.sel.unregister(fileobj)
            return
        if key is None:
            self.sel.register(fileobj, events, data)
        elif key.events != events:
            self.sel.modify(fileobj, events, data)

    def _sync_watches(self):
        if self._agy_in is not None:
            want = self.conn is not None and self.conn.wants_write
            self._interest(self._agy_in, selectors.EVENT_WRITE if want else 0, ('agy-in', None))
        now = self.mono()
        for client in list(self.clients):
            # a finishing client reads nothing more; output waits for a peer check unless the client is already refused
            events = 0 if client.finishing else selectors.EVENT_READ
            if client.outbuf and (client.refused or now >= client.verify_at):
                events |= selectors.EVENT_WRITE
            self._interest(client.sock, events, ('client', client))
        pane = self.pane_log
        if pane.fd is not None and not pane.probe:
            self._interest(pane.fd, selectors.EVENT_WRITE if pane.buffer else 0, ('pane', None))
        if self._stdin_resume is not None and self.mono() >= self._stdin_resume:
            self._stdin_resume = None
            self._watch_stdin()

    def _timeout(self, cap):
        """How long the next step may wait: until the nearest deadline, at most cap. No wait while input that was
        read waits to be applied."""
        if self._busy or self._signals or any(b'\n' in c.inbuf for c in self.clients if not c.finishing):
            return 0.0
        now = self.mono()
        deadlines = [item[0] for item in self._timers if item[1] is not None]
        if self.conn is not None and self.conn.deadline is not None:
            deadlines.append(self.conn.deadline)
        if self._stdin_resume is not None:
            deadlines.append(self._stdin_resume)
        if self.pane_log.probe and self.pane_log.buffer:
            deadlines.append(now + 0.05)
        deadlines += [c.verify_at for c in self.clients if c.outbuf and not c.refused]
        return max(0.0, min([cap] + [d - now for d in deadlines]))

    def _step(self, timeout):
        """One loop step: wait for input or a deadline, then one pump."""
        self._sync_watches()
        if self.sel.get_map():
            events = self.sel.select(timeout)
        else:  # nothing to watch (a host that has not started): wait out the step, never spin
            events = []
            if timeout > 0:
                time.sleep(timeout)
        self._pump(events)

    def _pump(self, events=None):
        """One pump: read and apply every input first, then write.

        The read phase runs up to SETTLE_PASSES passes. Each pass reads what is ready (agy's output and its end,
        signals, Tether's requests and hangups, the pane's stdin) and applies signals, agy's exit and deadlines. The
        phase ends when nothing is unread. Only then do the writes run: agy's frames, Tether's output, the pane.
        A frame that carries a Tether client's authority waits while any input waits (``_hold``), and its check
        verifies the peer right before the write (``_write_refusal``). A check can take time; when input came during
        it, the frame waits, the loop reads that input in one more pass, and the writes run again once.
        Tests call it in place of a whole step."""
        if events is None:
            ready = self._unread()
        else:
            ready = [(key.data, mask) for key, mask in events if mask & selectors.EVENT_READ]
        self._busy = False
        self._read_phase(ready, accept=True)
        self._send_next()
        for _ in range(2):
            if self.conn is None:
                break
            self.conn.tick()
            self.conn.flush(hold=self._hold)
            if not (self.conn.held or self._signals) or self._busy or self.conn.closed:
                break
            self._read_phase(self._unread(), accept=False)
        self._flush_clients()
        self.pane_log.flush()

    def _read_phase(self, ready, accept):
        for n in range(SETTLE_PASSES):
            self._absorb(ready, accept=accept and n == 0)
            self._settle()
            ready = self._unread()
            if not ready:
                return
        self._busy = True  # input keeps coming: authority waits for the next step

    def _flush_clients(self):
        """Write Tether's output. A refused client gets only its refusal line; every other client (including one
        finishing at cleanup) gets output only right after its peer passes a check, at most once every CLIENT_VERIFY
        seconds while output waits."""
        now = self.mono()
        for client in list(self.clients):
            if client.dropped:
                continue
            if client.refused:
                client.flush()
            elif client.finishing and not client.outbuf:
                client.drop()
            elif client.outbuf and now >= client.verify_at:
                client.verify_at = now + CLIENT_VERIFY
                why = self._peer_refusal(client)
                if why:
                    self._revoke(client, {'id': None, 'ok': False, 'code': 'refused', 'error': REFUSED}, reason=why)
                else:
                    client.flush()

    def _hold(self, frame):
        """True when a frame that carries a Tether client's authority must wait: input waits to be applied."""
        return frame.owner is not None and (self._busy or self._input_waits())

    def _input_waits(self):
        """True while input waits: a signal, a ready descriptor, a request line, or a part of an agy line (the rest of
        it may be the answer that decides whether the write may go)."""
        return bool(self._signals) or bool(signal.sigpending() & STOP_SIGNALS) or bool(self._unread()) \
            or (self.conn is not None and self.conn.partial)

    def _unread(self):
        """The inputs that wait: recorded signals, ready descriptors, and request lines read but not handled."""
        ready = []
        if self._signals:
            ready.append((('signal', None), selectors.EVENT_READ))
        if self._sel is not None and self._sel.get_map():
            for key, mask in self._sel.select(0):
                kind, client = key.data
                if not mask & selectors.EVENT_READ or kind not in READ_KINDS:
                    continue
                if kind == 'client' and (client.dropped or client.finishing):
                    continue
                ready.append((key.data, mask))
        seen = {id(item) for (_kind, item), _mask in ready if item is not None}
        for client in self.clients:
            if id(client) not in seen and not client.finishing and not client.dropped and b'\n' in client.inbuf:
                ready.append((('client', client), selectors.EVENT_READ))
        return ready

    def _absorb(self, ready, accept):
        """Read what is ready, in bounded amounts. The listener is served only in the first pass."""
        kinds = collections.defaultdict(list)
        for (kind, item), _mask in ready:
            kinds[kind].append(item)
        if 'agy-out' in kinds:
            self._read_agy()
        if 'agy-exit' in kinds:
            self._agy_exit_seen()
        if accept and 'listener' in kinds:
            self._accept()
        for client in kinds.get('client', ()):
            if not client.dropped:
                self._read_client(client)
        if 'stdin' in kinds:
            self._read_stdin()

    def _settle(self):
        """Apply what was read: signals (Ctrl-C cancels the turn), agy's exit, and due deadlines."""
        self._drain_signals()
        if self._sig_cancel:
            self._sig_cancel = False
            self.cancel('the pane (Ctrl-C)', INTERNAL)
        if self._agy_attached and self._agy_pidfd is None and not self._agy_gone and self._agy_exited():
            self._agy_exit_seen()
        self._run_timers()

    def _agy_exit_seen(self):
        """agy exited: read what it wrote last, then end the stream, so nothing waits on a dead agy."""
        if self._agy_pidfd is not None:
            self._interest(self._agy_pidfd, 0, None)  # it stays readable; _agy_exited reads the state
        if self._agy_out is not None:
            self._read_agy()
        if self.conn is not None:
            self.conn.abort('agy exited')

    def _say_refused(self, line, reason):
        """Log a refused peer. While Tether restarts, nothing listens on its port, so each refusal until it is back is
        one line in all (B2011). Every connection is still refused."""
        if not reason.startswith(NO_LISTENER):
            self.say(line)
        elif not self._away:
            self._away = True
            self.say('Tether is restarting, reconnecting')

    def _revoke_targets(self, targets, primary=None, line=None, reason=None, pid=None):
        """Revoke all target clients in memory first (refused, unsubscribed, buffers cleared), then log, drop
        queued ops, send the refusal line, and finish each client."""
        if not targets:
            return
        generic = {'id': None, 'ok': False, 'code': 'refused', 'error': REFUSED}
        for other in targets:
            other.refused = True
            other.subscribed = False
            del other.outbuf[:]
        if reason is not None:
            self._say_refused(f'refused pid {pid}: {reason}', reason)
        for other in targets:
            self._finish_refusal(other, line if other is primary and line is not None else generic)

    def _revoke(self, client, line=None, reason=None):
        """A peer failed a check: revoke every client of that peer process."""
        targets = []
        seen = set()
        for other in list(self.clients) + [client]:
            if id(other) in seen or other.refused or other.dropped or (other is not client and other.pid != client.pid):
                continue
            seen.add(id(other))
            targets.append(other)
        self._revoke_targets(targets, primary=client, line=line, reason=reason, pid=client.pid)

    def _revoke_pid(self, pid, reason=None):
        """Revoke every already-connected client of ``pid`` (e.g. when a new connection from ``pid`` fails admission)."""
        targets = [c for c in list(self.clients) if not c.refused and not c.dropped and c.pid == pid]
        self._revoke_targets(targets, reason=reason, pid=pid)

    def _refuse_client(self, client, line=None):
        """Revoke one client in memory first (refused, unsubscribed, buffer cleared), then send ``line`` and finish."""
        client.refused = True
        client.subscribed = False
        del client.outbuf[:]
        self._finish_refusal(client, line)

    def _finish_refusal(self, client, line=None):
        if self.conn is not None:
            self.conn.drop_owned(client, 'refused')  # every op of a refused client ends now, not when the pipe has room
        if line is not None:
            client.send(line)
        client.finish()

    def run_until(self, done, timeout):
        """Run loop steps until done() or timeout seconds. Returns done()."""
        end = self.mono() + timeout
        while not done():
            left = end - self.mono()
            if left <= 0:
                return bool(done())
            self._step(self._timeout(min(left, STEP)))
        return True

    def _after(self, delay, fn):
        item = [self.mono() + delay, fn]
        self._timers.append(item)
        return item

    def _run_timers(self):
        now = self.mono()
        due = [item for item in self._timers if item[1] is not None and now >= item[0]]
        self._timers = [item for item in self._timers if item[1] is not None and item not in due]
        for item in due:
            fn, item[1] = item[1], None
            if fn is not None:
                fn()

    def _track_op(self, reply, on_settle=None):
        """Wrap an operation's reply so it settles once and stays reachable on normal shutdown."""
        done = False

        def settle(result=None, error=None):
            nonlocal done
            if done:
                return
            reply(result, error)
            done = True
            self._open_ops.discard(settle)
            if on_settle is not None:
                on_settle()

        return settle

    def _settle_open_ops(self, reason):
        for settle in list(self._open_ops):
            settle(error=self._failed(reason, 'request'))

    # signals -------------------------------------------------------------------------------------------------------
    def install_signals(self):
        """Handlers only record the signal; the loop applies it in _drain_signals. The wakeup pipe wakes the loop."""
        read_fd, write_fd = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        signal.set_wakeup_fd(write_fd, warn_on_full_buffer=False)
        self._wakeup = read_fd
        self.sel.register(read_fd, selectors.EVENT_READ, ('signal', None))
        for signum in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
            signal.signal(signum, self._on_signal)
        signal.signal(signal.SIGTSTP, signal.SIG_IGN)
        signal.signal(signal.SIGQUIT, signal.SIG_IGN)

    def _on_signal(self, signum, _frame=None):
        try:
            self._signals.append(signum)
        except BaseException:
            self._crash()

    def _drain_signals(self):
        """Apply the signals that came. Only BlockingIOError ends the wakeup-pipe drain; any other OSError crashes."""
        if self._wakeup is not None:
            while True:
                try:
                    if not os.read(self._wakeup, 512):
                        raise OSError(errno.EIO, 'signal wakeup pipe closed')
                except InterruptedError:
                    continue
                except BlockingIOError:
                    break
        while self._signals:
            signum = self._signals.popleft()
            if signum == signal.SIGINT:
                self._sig_cancel = True
            elif signum == signal.SIGHUP:
                self._request_shutdown('pane closed')
            elif signum == signal.SIGTERM:
                self._request_shutdown('terminated')

    def _request_shutdown(self, reason):
        if self._shutdown is None:
            self._shutdown = reason

    # start ---------------------------------------------------------------------------------------------------------
    def _agent_env(self):
        if self.agent == 'claude':
            return claude_acp.env()
        return codex_acp.env(self.pane, self.cwd, resume=self.resume_id is not None) if self.agent == 'codex' else None

    def _check_trust(self):
        if self.agent == 'claude':
            known, text = claude_acp.trusted(self.cwd, self.settings), claude_acp.NOT_TRUSTED
        elif self.agent == 'codex':
            known, text = codex_acp.trusted(self.cwd), codex_acp.NOT_TRUSTED
        else:
            known, text = trusted(self.cwd, self.settings), NOT_TRUSTED
        if not known:
            raise StartError(text.format(cwd=self.cwd))

    def start(self):
        if not PANE.fullmatch(self.pane or ''):
            raise StartError(f'Run the {self.name} ACP host in a tmux pane (TMUX_PANE is not set).')
        if not os.path.isdir(self.cwd):
            raise StartError(f'The folder {self.cwd} does not exist.')
        self._check_trust()
        set_subreaper()
        folder = secure_dir(self.runtime_dir)
        self.socket_path = folder / f'{self.instance}.sock'
        self.stderr_path = folder / f'{self.instance}.agy.log'
        if len(os.fsencode(self.socket_path)) > SUN_PATH_MAX:
            raise StartError(f'The socket path is longer than {SUN_PATH_MAX} bytes: {self.socket_path}')
        stderr = os.open(self.stderr_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            info = os.fstat(stderr)
            self.stderr_id = (info.st_dev, info.st_ino)
            self._drain_signals()
            self._check_stopping()
            try:
                self.agy = subprocess.Popen(self.agy_argv, cwd=self.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=stderr, start_new_session=True, bufsize=0,
                                            env=self._agent_env())
            except OSError as exc:
                raise StartError(f'Could not start {self.prog}: {exc.strerror or exc}') from exc
            self._agy_pid = self.agy.pid
        finally:
            os.close(stderr)
        self.say(f'started {self.prog} acp (pid {self.agy.pid}) in {self.cwd}')
        self._attach_agy()
        self._initialize()
        self._check_trust()  # trust can change while agy starts; check it at the last moment
        self._open_session()
        self._apply_config(self.desired)
        self._drain_signals()
        self._check_stopping()
        self.listener = bind_socket(self.socket_path)
        info = os.lstat(self.socket_path)
        self.socket_id = (info.st_dev, info.st_ino)
        self.listener.setblocking(False)
        self.sel.register(self.listener, selectors.EVENT_READ, ('listener', None))
        self._watch_stdin()
        self.set_state('working' if self.turn is not None else 'idle')  # a resumed Claude may have started a turn
        self._load_queue()
        self._write_ready()
        self.say(f'ready: session {self.session_id}. {HINT}')

    def _attach(self, write, close_writer=lambda: None):
        """Make the agy connection on a nonblocking write function. Tests attach a fake pipe here."""
        self.conn = acp_jsonrpc.Connection(write=write, close_writer=close_writer, on_request=self.on_agent_request,
                                           on_notification=self.on_agent_notification, on_close=self.on_agent_close,
                                           on_violation=self._end_session, write_guard=self._write_guard,
                                           log=lambda text: self.say(f'{self.prog} stream: {text}'), clock=self.mono)

    @contextlib.contextmanager
    def _write_guard(self, frame):
        """Block STOP_SIGNALS around the final check + write of any authority frame. No userland check can close
        the gap between checking signals/hangup and entering os.write(); once os.write() starts, the frame counts
        as sent."""
        if frame.owner is None:
            yield
            return
        old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
        self._writing_authority = True
        self._writing_client = frame.owner if isinstance(frame.owner, Client) else None
        try:
            yield
        finally:
            self._writing_authority = False
            self._writing_client = None
            signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)

    def _attach_agy(self):
        self._agy_in = self.agy.stdin.fileno()
        self._agy_out = self.agy.stdout.fileno()
        os.set_blocking(self._agy_in, False)
        os.set_blocking(self._agy_out, False)
        self._attach(self._agy_write, self._close_agy_stdin)
        self._agy_attached = True
        self.sel.register(self._agy_out, selectors.EVENT_READ, ('agy-out', None))
        try:
            self._agy_pidfd = os.pidfd_open(self.agy.pid)
        except AttributeError:
            self._agy_pidfd = None
        except OSError as exc:
            if exc.errno in PIDFD_UNSUPPORTED_ERRNOS:
                self._agy_pidfd = None  # agy's exit is then seen within STEP
            else:
                raise
        if self._agy_pidfd is not None:
            self.sel.register(self._agy_pidfd, selectors.EVENT_READ, ('agy-exit', None))

    def _agy_write(self, view):
        if self._agy_in is None:
            raise BrokenPipeError(f'{self.prog} stdin is closed')
        if self._writing_authority:
            if self._signals or (signal.sigpending() & STOP_SIGNALS):
                return 0
            if self._writing_client is not None and self._writing_client.hung_up():
                return 0
        try:
            return os.write(self._agy_in, view)
        except (BlockingIOError, InterruptedError):
            return 0

    def _close_agy_stdin(self):
        if self._agy_in is not None:
            self._interest(self._agy_in, 0, None)
            self._agy_in = None
        try:
            self.agy.stdin.close()
        except OSError:
            pass

    def _read_agy(self):
        """Read what agy wrote, at most AGY_READS reads of 64 KiB. At its end, stop watching and end the stream."""
        for _ in range(AGY_READS):
            if self._agy_out is None:
                return
            try:
                data = os.read(self._agy_out, 65536)
            except (BlockingIOError, InterruptedError):
                return
            if not data:
                self._interest(self._agy_out, 0, None)
                self._agy_out = None
            self.conn.feed(data)
            if not data:
                return

    def _check_stopping(self):
        if self._shutdown is not None:
            raise StartError(f'stopped before the start ended: {self._shutdown}')

    def _stopping(self):
        return self._shutdown is not None or self._agy_exited()

    def _call(self, method, params, timeout):
        """A start request. It is dropped at write time when a signal came first."""
        box = {}
        try:
            self.conn.submit(method, params, lambda result, error: box.setdefault('done', (result, error)),
                             check=lambda: self._write_refusal(STARTUP), keep=lambda: self._keep(STARTUP),
                             on_drop=lambda error: box.setdefault('done', (None, error)), owner=STARTUP)
        except Closed as exc:
            box['done'] = (None, exc)
        self.run_until(lambda: 'done' in box or self._stopping(), timeout)
        if 'done' not in box:
            if self._shutdown is not None:
                raise StartError(f'stopped before the start ended: {self._shutdown}')
            raise StartError(f'{self.prog} did not answer {method}: '
                             + (f'{self.prog} exited' if self._agy_exited() else f'no answer in {timeout:g} s'))
        result, error = box['done']
        if isinstance(error, Closed):
            if self._shutdown is not None:
                raise StartError(f'stopped before the start ended: {self._shutdown}')
            raise StartError(f'{self.prog} did not answer {method}: {error}')
        if error is not None:
            raise StartError(f'{self.prog} refused {method}: {RpcError(error).error.get("message")}')
        return result

    def _initialize(self):
        capabilities = {'fs': {'readTextFile': False, 'writeTextFile': False}, 'terminal': False,
                        'elicitation': {'form': {}}}
        if self.adapted:
            capabilities['_meta'] = claude_acp.CLIENT_META
        result = self._call('initialize', {
            'protocolVersion': PROTOCOL_VERSION,
            'clientCapabilities': capabilities,
            'clientInfo': {'name': 'tether', 'version': '1'},
        }, 60)
        if not isinstance(result, dict) or result.get('protocolVersion') != PROTOCOL_VERSION:
            raise StartError(f'{self.prog} speaks ACP version {result.get("protocolVersion") if isinstance(result, dict) else "?"},'
                             f' not {PROTOCOL_VERSION}.')
        info = result.get('agentInfo')
        self.agent_info = {k: info.get(k) for k in ('name', 'version')} if isinstance(info, dict) else {}
        caps = result.get('agentCapabilities')
        self.capabilities = caps if isinstance(caps, dict) else {}
        self.say(f"{self.prog} {self.agent_info.get('version') or '(version unknown)'} speaks ACP {PROTOCOL_VERSION}")

    def _session_caps(self):
        caps = self.capabilities.get('sessionCapabilities')
        return caps if isinstance(caps, dict) else {}

    def _open_session(self):
        """Open a new session, or the asked one. A result that is not an object, or that does not name the session
        that was asked for, stops the start."""
        base = {'cwd': self.cwd, 'mcpServers': []}
        if self.agent == 'claude' and (meta := claude_acp.session_meta()):
            base['_meta'] = meta
            if self.context:
                if text := cleared_chats.load(Path(self.context)).get('text'):
                    meta['systemPrompt'] = {'append': text}
                else:
                    self.say('could not read what the earlier chat was about')
        method = 'session/new'
        if self.resume_id is None:
            result = self._call(method, base, SESSION_TIMEOUT)
        elif 'resume' in self._session_caps():
            method = 'session/resume'
            result = self._call(method, {'sessionId': self.resume_id, **base}, SESSION_TIMEOUT)
        elif self.capabilities.get('loadSession'):
            method = 'session/load'
            self._replaying = True  # Tether reads the history from the transcript, not from this replay
            try:
                result = self._call(method, {'sessionId': self.resume_id, **base}, SESSION_TIMEOUT)
            finally:
                self._replaying = False
        else:
            raise StartError(f'This {self.prog} cannot resume a session over ACP.')
        if not isinstance(result, dict):
            raise StartError(f'{self.prog} sent a {method} result that is not an object. Tether did not use it.')
        session_id = result.get('sessionId')
        if self.agent == 'codex' and method == 'session/resume' and 'sessionId' not in result:
            session_id = self.resume_id  # codex-acp follows ACP: a resume answers this one id, or fails
        if self.resume_id is not None and session_id != self.resume_id:
            # a resume or load that names no session, or another one, is no proof that the asked one is open
            if session_id is None:
                raise StartError(f'{self.prog} did not confirm session {self.resume_id}. Tether did not use it.')
            raise StartError(f'{self.prog} opened session {session_id!r}, not {self.resume_id}. Tether did not use it.')
        if not isinstance(session_id, str) or not session_id:
            raise StartError(f'{self.prog} did not return a session id.')
        if len(session_id) > MAX_SESSION_ID:
            raise StartError(f'{self.prog} returned a session id longer than {MAX_SESSION_ID} characters. Tether did not use it.')
        self.session_id = session_id
        if self.context and self.resume_id is None:
            self._keep_context()
        self.modes = result.get('modes')
        options = result.get('configOptions')
        if _complete_options(options):
            self.config_options = options

    def _keep_context(self):
        """Keep the brief under the new chat's id, so a later restart of the tab finds it, even when Tether stopped
        waiting for this start."""
        try:
            self.context = str(cleared_chats.bind(Path(self.context), self.session_id))
        except (OSError, ValueError) as exc:
            self.say(f'could not keep what the earlier chat was about: {exc}')

    def _apply_config(self, wanted):
        """Set config after new or resume. agy does not keep model, effort or mode across resume (probe 1).

        A mode that agy refuses, or does not report back, stops the start: the tab must not run in another mode than
        the one asked for. A model or effort that agy refuses only warns, in the pane and as an event. A Claude or
        Codex tab has no pane text to warn in, so there every setting must be confirmed. Effort is skipped for a model
        that has none.
        """
        if self.agent == 'claude' and 'model' in wanted:
            wanted = dict(wanted, model=claude_acp.offered_model(self.config_options, wanted['model']))
        order = [key for key in CONFIG_ORDER if key in wanted] + [key for key in wanted if key not in CONFIG_ORDER]
        for config_id in order:
            if self.adapted and config_id in ('effort', 'reasoning_effort') and not any(
                    isinstance(o, dict) and o.get('id') == config_id for o in self.config_options):
                continue
            box = {}
            try:
                self.set_config(config_id, wanted[config_id], STARTUP,
                                lambda result=None, error=None: box.setdefault('done', error))
                self.run_until(lambda: 'done' in box or self._stopping(), self.config_timeout + 1)
                if 'done' not in box:
                    raise OpError('closing' if self._shutdown is not None else 'gone', f'{self.prog} did not answer in time.')
                if box['done'] is not None:
                    raise box['done']
            except OpError as exc:
                if self.adapted or config_id in REQUIRED_CONFIG or exc.code in ('closing', 'gone', 'session_ended'):
                    raise StartError(f'Could not set {config_id} to {wanted[config_id]}: {exc.message}') from exc
                self.say(f'could not set {config_id}: {exc.message}')
                self.emit({'type': 'warning', 'config_id': config_id, 'value': wanted[config_id],
                           'error': exc.message})

    def _write_ready(self):
        """Write this instance's own ready file, {instance}.ready.json in the runtime folder, through a new temp file.

        Each instance has its own name, so no start can replace or remove the ready file of another. Tether finds a
        pane's host by reading the ready files in the folder and matching the pane.
        """
        path = self.runtime_dir / f'{self.instance}.ready.json'
        data = json.dumps({'instance': self.instance, 'pid': os.getpid(), 'pane': self.pane,
                           'socket': os.fspath(self.socket_path), 'session_id': self.session_id, 'agent': self.agent})
        self.ready_path, self.ready_id = path, self._write_file(path, data)

    @staticmethod
    def _write_file(path, data):
        """Write a private file through a new temp file. Returns its (device, inode)."""
        tmp = path.with_name(f'.{path.name}.{secrets.token_hex(8)}.tmp')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            with os.fdopen(fd, 'w') as handle:
                handle.write(data + '\n')
                handle.flush()
                info = os.fstat(handle.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return info.st_dev, info.st_ino

    # the commit point ----------------------------------------------------------------------------------------------
    def _write_refusal(self, auth, hold=True):
        """Why a write with this authority may not go out now; None when it may; HOLD (only when ``hold``) when it
        must wait for input to be applied first. Run right before each write, never cached.
        INTERNAL: the host itself (shutdown, Ctrl-C in the pane): only a live stream is needed.
        STARTUP and QUEUED: the start, and a queued message: also no close and no signal.
        A Client: also the client is connected and not refused, and its peer passes a check now. The check reads
        /proc and can take time, so the signals, shutdown and the inputs are read again after it.
        """
        if self._session_ended is not None:
            return 'session_ended'
        client = None if auth in HOST_AUTHORITY else auth
        if client is not None and (client.dropped or client.refused or client.hung_up()):
            return 'refused'
        if self.conn is None or self.conn.closed or self._agy_gone:
            return 'gone'
        if auth is INTERNAL:
            return None
        reason = self._still_open(hold)
        if reason is not None or client is None:
            return reason
        why = self._peer_refusal(client)
        if why:
            self._revoke(client, reason=why)
            return 'refused'
        if client.hung_up():
            return 'refused'
        return self._still_open(hold)

    def _still_open(self, hold):
        """'closing' after a close; HOLD while input waits (a signal is input: Ctrl-C cancels the turn, SIGTERM
        closes); without ``hold`` a waiting signal refuses, because the write cannot wait for it."""
        if self._shutdown is not None or self.state in ('closing', 'exited'):
            return 'closing'
        if self._signals or (signal.sigpending() & STOP_SIGNALS):
            return acp_jsonrpc.HOLD if hold else 'closing'
        if hold and self._input_waits():
            return acp_jsonrpc.HOLD
        return None

    def _keep(self, auth):
        """Why a frame of this caller that has started may not be completed; None when it may; HOLD when it must wait.
        A truthy reason other than HOLD ends the session (see acp_jsonrpc and _end_session): a line that is never
        completed is never acted on. Only a prompt can start without ending in one write: every other frame that
        carries authority is atomic."""
        return self._write_refusal(auth)

    def _commit(self, auth):
        """Run the commit point for an operation that takes effect in the host at once. Raises OpError."""
        reason = self._write_refusal(auth, hold=False)
        if reason is not None:
            raise self._failed(reason, 'request')

    def _verify(self, auth):
        """Check an external caller now. Raises OpError('refused')."""
        if auth in HOST_AUTHORITY:
            return
        if auth.dropped or auth.refused:
            self._revoke(auth)
            raise OpError('refused', REFUSED)
        why = self._peer_refusal(auth)
        if why:
            self._revoke(auth, reason=why)
            raise OpError('refused', REFUSED)

    def _peer_refusal(self, client):
        """Return None when the client's peer passes verification, or a refusal reason string.
        Unexpected exceptions (non-Refused) propagate and crash the host."""
        if client.dropped:
            return 'disconnected'
        try:
            self.gate.verify(client.peer)
        except Refused as exc:
            return str(exc) or 'refused'
        return None

    def _end_session(self, reason):
        """Fail closed on a protocol violation: end agy's stream, kill agy's process group, settle pending
        approvals and ops as "session_ended", publish session_ended, and shut down. Any unexpected failure
        inside this path propagates to _crash()."""
        if self._session_ended is not None:
            return
        self._session_ended = reason
        self._request_shutdown('session ended')
        turn, self.turn = self.turn, None
        if turn is not None:
            self._new_turn_tables()
        retired = self._take_pending(list(self.pending.values()))
        self._kill_group()
        self.say(f'ended the {self.prog} session: {reason}')
        if self.conn is not None and not self.conn.closed:
            self.conn.abort(f'the {self.prog} session ended: {reason}')
        for entry in retired:
            self.emit({'type': 'pending_removed', 'request_id': entry['request_id'],
                       'approval_id': entry['approval_id'], 'tool_call_id': entry['tool_call_id'],
                       'reason': 'session_ended'})
        self._end_cancel_delivery()
        self._settle_open_ops('session_ended')
        if turn is not None and turn['sent']:
            self.emit({'type': 'turn_ended', 'turn': turn['token'], 'stop_reason': None,
                       'error': f'the {self.prog} session ended'})
        self.emit({'type': 'session_ended', 'reason': reason})
        self.set_state('closing')

    # agy -> host ---------------------------------------------------------------------------------------------------
    def _open(self):
        """True while Tether may still change things: no close, no signal, agy's stream not ended."""
        return self._shutdown is None and not self._agy_gone and not (self.conn is not None and self.conn.closed)

    def _duplicate(self, rid):
        """Handle a request whose id is open (a pending approval, or an answer that waits in the queue) or poisoned.
        Returns True when it was one. One id for two open requests: a reply could be read as the answer to either.
        Deny both, and every later request with this id in this turn. Any method counts, a malformed one too."""
        key = (type(rid), rid)
        duplicate = next((e for r, e in self.pending.items() if _same_id(r, rid)), None)
        if duplicate is None and key not in self.poisoned and not self._open_responses.get(key):
            return False
        self._poison(key)
        if duplicate is not None:
            self._retire([duplicate], 'duplicate')
        self._respond(rid, error={'code': acp_jsonrpc.INVALID_PARAMS, 'message': 'duplicate request id'})
        self.say(f'refused an {self.prog} request with a duplicate id; both requests were denied')
        return True

    def _poison(self, key):
        if key in self.poisoned or self.poison_overflow:
            return
        if len(self.poisoned) >= MAX_POISONED:
            # fail closed: never forget a poisoned id within its turn; refuse every approval until the next turn
            self.poison_overflow = True
            self._retire(list(self.pending.values()), 'duplicate')
            return
        self.poisoned.add(key)

    def _new_turn_tables(self):
        """Reset the per-turn tables: ended tools, poisoned ids and their overflows."""
        self.ended_tools.clear()
        self.ended_overflow = False
        self.poisoned.clear()
        self.poison_overflow = False

    def on_agent_request(self, rid, method, params):
        if method in NOTIFICATION_METHODS:
            self._end_session(f'{self.prog} sent {method} as a request')
            return
        turn = self.turn
        if method == 'session/request_permission' and turn is not None:
            # the request says its tool ended: record that first, independently of option validation and before
            # duplicate handling, so no approval for the tool can take effect (rebuild r2 #5, r3 #3)
            ended = _terminal_tool_call(params, self.session_id)
            if ended is not None:
                self._tool_ended(ended)
        if self._duplicate(rid):
            return
        note = None
        if method == 'elicitation/create':
            if not _valid_elicitation(params, self.session_id):
                self._respond(rid, error={'code': acp_jsonrpc.INVALID_PARAMS, 'message': 'malformed elicitation request'})
                note = f'refused a malformed question request from {self.prog}'
            elif turn is None or turn['cancelling'] or not turn['sent'] or not self._open():
                self._respond(rid, {'action': 'cancel'})
                note = 'answered a late question request "cancel": no turn is running'
            elif isinstance(params.get('toolCallId'), str) and params['toolCallId'] in self.ended_tools:
                self._respond(rid, {'action': 'cancel'})
                note = 'answered a question request "cancel": its tool call has already ended'
            elif self.ended_overflow or self.poison_overflow:
                self._respond(rid, {'action': 'cancel'})
                note = 'answered a question request "cancel": too many ended tools or duplicate ids in this turn'
            elif len(self.pending) >= MAX_PENDING:
                self._respond(rid, {'action': 'cancel'})
                note = f'answered a question request "cancel": {MAX_PENDING} requests already wait'
            else:
                elicit = _slim_elicitation(params)
                entry = {'kind': 'elicitation', 'approval_id': secrets.token_hex(16), 'request_id': rid,
                         'tool_call_id': params.get('toolCallId') or '', 'elicitation': elicit,
                         'received_at': self.clock(), 'turn': turn['token'], 'answering': False}
                self.pending[rid] = entry
                self.emit({'type': 'pending_added', 'request': self.public_pending(entry)})
                note = f"waiting for answer in Tether: {_text(elicit.get('message'), 'question')[:200]}"
        elif method != 'session/request_permission':
            self._respond(rid, error={'code': acp_jsonrpc.METHOD_NOT_FOUND, 'message': f'{method} is not supported'})
        elif not _valid_permission(params, self.session_id):
            self._respond(rid, error={'code': acp_jsonrpc.INVALID_PARAMS, 'message': 'malformed permission request'})
            note = f'refused a malformed approval request from {self.prog}'
        elif turn is None or turn['cancelling'] or not turn['sent'] or not self._open():
            # no running turn to bind it to: a late request after a cancel, a turn end or shutdown
            self._respond(rid, {'outcome': {'outcome': 'cancelled'}})
            note = 'answered a late approval request "cancelled": no turn is running'
        elif params['toolCall']['toolCallId'] in self.ended_tools:
            # the tool ended: an update said so earlier in this turn, or the request itself did (recorded above, before
            # the duplicate check; past the cap the overflow branch below refuses it)
            self._respond(rid, {'outcome': {'outcome': 'cancelled'}})
            note = 'answered an approval request "cancelled": its tool call has already ended'
        elif self.ended_overflow or self.poison_overflow:
            self._respond(rid, {'outcome': {'outcome': 'cancelled'}})
            note = 'answered an approval request "cancelled": too many ended tools or duplicate ids in this turn'
        elif len(self.pending) >= MAX_PENDING:
            self._respond(rid, {'outcome': {'outcome': 'cancelled'}})
            note = f'answered an approval request "cancelled": {MAX_PENDING} approvals already wait'
        elif _selected_size(rid, params['options']) > acp_jsonrpc.PIPE_BUF:
            # its answer could not go to agy in one atomic write, so Tether could never answer it safely
            self._respond(rid, {'outcome': {'outcome': 'cancelled'}})
            note = f'answered an approval request "cancelled": its answer would be longer than {acp_jsonrpc.PIPE_BUF} bytes'
        else:
            tool_call = params['toolCall']
            if not tool_call.get('content') and (diffs := self.edit_diffs.get(tool_call['toolCallId'])):
                tool_call = {**tool_call, 'content': diffs}
            tool_call = _slim(tool_call)
            entry = {'kind': 'permission', 'approval_id': secrets.token_hex(16), 'request_id': rid,
                     'tool_call_id': params['toolCall']['toolCallId'], 'tool_call': tool_call,
                     'options': _slim_options(params['options']), 'received_at': self.clock(), 'turn': turn['token'],
                     'answering': False}
            self.pending[rid] = entry
            self.emit({'type': 'pending_added', 'request': self.public_pending(entry)})
            note = f"waiting for approval in Tether: {_text(tool_call.get('title'), 'tool call')[:200]}"
        if note:
            self.say(note)

    def _tool_ended(self, call_id):
        """A tool ended in this turn: no approval for it can take effect now. Past MAX_ENDED_TOOLS every approval of
        the turn is refused, so an ended tool is never forgotten within its turn."""
        if call_id in self.ended_tools or len(self.ended_tools) < MAX_ENDED_TOOLS:
            self.ended_tools.add(call_id)
            self._retire([e for e in self.pending.values() if e['tool_call_id'] == call_id], 'tool_ended')
        else:
            self.ended_overflow = True
            self._retire(list(self.pending.values()), 'tool_ended')

    def on_agent_notification(self, method, params):
        if method in REQUEST_METHODS:
            self._end_session(f'{self.prog} sent {method} as a notification')
            return
        if method != 'session/update' or not isinstance(params, dict):
            return
        update = params.get('update')
        if params.get('sessionId') != self.session_id or not isinstance(update, dict) or self._replaying:
            return
        kind = update.get('sessionUpdate')
        call_id = update.get('toolCallId')
        note = self._async_task(kind, update) if self.adapted else None
        if kind == 'config_option_update':
            # only a complete list replaces the known choices; a queued setting whose choice is gone is then dropped
            # at write time (set_config's check)
            options = update.get('configOptions')
            if _complete_options(options):
                self.config_options = options
        if isinstance(call_id, str):
            if kind == 'tool_call':
                title = _text(update.get('title'), 'tool')[:200]
                self.tool_titles.pop(call_id, None)
                self.tool_titles[call_id] = title
                while len(self.tool_titles) > MAX_TOOL_TITLES:
                    self.tool_titles.pop(next(iter(self.tool_titles)))
                if self.agent == 'codex' and self.turn is not None:
                    self.call_turns.setdefault(call_id, self.turn['token'])
                    while len(self.call_turns) > MAX_TOOL_TITLES:
                        self.call_turns.pop(next(iter(self.call_turns)))
                note = f'tool: {title}'
                if update.get('kind') == 'edit' and isinstance(update.get('content'), list):
                    self.edit_diffs[call_id] = _edit_diffs(update['content'])
                    while len(self.edit_diffs) > MAX_PENDING:
                        self.edit_diffs.pop(next(iter(self.edit_diffs)))
            if update.get('status') in ('completed', 'failed'):
                # the tool ended: revoke approvals before emitting the update event
                self._tool_ended(call_id)
                note = f"tool {update['status']}: {self.tool_titles.pop(call_id, 'tool')}"
        self.emit({'type': 'update', 'update': _slim(update)})
        if note:
            self.say(note)

    # work that Claude starts by itself (B1774) -----------------------------------------------------------------------
    def _async_task(self, kind, update):
        """Follow the turns that Claude starts without a prompt, for example when a background command ends, and its
        background work. Returns a line for the pane, or None."""
        task_id = update.get('asyncTaskId')
        if not isinstance(task_id, str) or not task_id or len(task_id) > 200:
            return None
        if kind == 'async_task_spawned':
            if update.get('taskType') == 'turn':
                self._auto = task_id
                if self.turn is None:
                    self._open_auto_turn()
                elif not self.turn['sent']:  # a prompt still waits for the pipe: it must not join this turn
                    self.conn.drop_frame(self.turn.get('frame'), AUTO_TURN)
                return None
            if task_id in self.tasks or len(self.tasks) < MAX_TASKS:
                self.tasks[task_id] = {'id': task_id, 'kind': _text(update.get('taskType'), 'task')[:40],
                                       'name': _text(update.get('name'), 'Background work')[:200],
                                       'started_at': self.clock(), 'can_stop': update.get('canStop') is not False}
                if started_in := self.call_turns.get(update.get('toolCallId')):
                    self.tasks[task_id]['turn'] = started_in
        elif kind == 'async_task_state_update' and update.get('state') not in ('running', 'pending'):
            if task_id == self._auto:
                self._auto = None
                if self.turn is not None and self.turn.get('auto') == task_id:
                    self._end_auto_turn(None if update.get('state') == 'completed' else f'{self.name} did not finish this turn')
            self.tasks.pop(task_id, None)
        return None

    def _open_auto_turn(self):
        """Make the turn that Claude started a real turn of this tab: its approvals bind to it and Stop ends it."""
        if self._auto is None or self.turn is not None or not self._open():
            return
        self.turn = {'token': uuid.uuid4().hex, 'started_at': self.clock(), 'sent': True, 'cancelling': False,
                     'auto': self._auto}
        self._new_turn_tables()
        if self.state == 'idle':
            self.set_state('working')
        self.emit({'type': 'turn_started', 'turn': self.turn['token'], 'chars': 0})
        self.say(f'{self.name} started a turn by itself')

    def _end_auto_turn(self, error):
        turn, self.turn = self.turn, None
        self._new_turn_tables()
        self._drop_turn_cancel(turn)
        self._retire([e for e in self.pending.values() if e['turn'] == turn['token']], 'turn_ended')
        stop = 'cancelled' if turn['cancelling'] else None if error else 'end_turn'
        self.emit({'type': 'turn_ended', 'turn': turn['token'], 'stop_reason': stop, 'error': None if stop else error})
        if self.state == 'working':
            self.set_state('idle')
        self.say(f'turn ended: {stop or error}')

    def on_agent_close(self, _reason=None):
        self._agy_gone = True
        self.tasks.clear()
        if self.turn is not None and self.turn.get('auto'):
            self._end_auto_turn(f'{self.prog} stopped')
        retired = self._take_pending(list(self.pending.values()))
        self._settle_open_ops('session_ended' if self._session_ended is not None else 'gone')
        reason = self._stop_word()
        for entry in retired:
            self.emit({'type': 'pending_removed', 'request_id': entry['request_id'],
                       'approval_id': entry['approval_id'], 'tool_call_id': entry['tool_call_id'],
                       'reason': reason})

    def _stop_word(self):
        """Why agy's stream ended, as a pending_removed reason."""
        return 'session_ended' if self._session_ended is not None else 'agy_stopped'

    def _respond(self, rid, result=None, error=None):
        """Queue an answer that needs no authority: an error, or "cancelled". Returns its Frame, or None when the
        stream has ended. Its id stays open (see _duplicate) until the answer is written or dropped."""
        key = (type(rid), rid)
        self._open_responses[key] = self._open_responses.get(key, 0) + 1

        def closed(*_args):
            left = self._open_responses.get(key, 0) - 1
            if left > 0:
                self._open_responses[key] = left
            else:
                self._open_responses.pop(key, None)
        try:
            return self.conn.respond(rid, result=result, error=error, on_written=closed, on_drop=closed)
        except Closed:
            closed()
            return None

    def _take_pending(self, entries):
        """Remove matching pending approvals in memory before any fallible callback runs."""
        retired = []
        for entry in entries:
            if self.pending.get(entry['request_id']) is not entry:
                continue
            del self.pending[entry['request_id']]
            retired.append(entry)
        return retired

    def _publish_retired(self, retired, reason):
        """Queue cancelled responses first, then publish pending_removed for already-removed entries."""
        for entry in retired:
            if entry.get('kind') == 'elicitation':
                self._respond(entry['request_id'], {'action': 'cancel'})
            else:
                self._respond(entry['request_id'], {'outcome': {'outcome': 'cancelled'}})
        for entry in retired:
            self.emit({'type': 'pending_removed', 'request_id': entry['request_id'],
                       'approval_id': entry['approval_id'], 'tool_call_id': entry['tool_call_id'], 'reason': reason})

    def _retire(self, entries, reason):
        """Remove pending requests and answer each "cancelled" once.

        All entries are removed from ``self.pending`` and their "cancelled" answers queued before any event is
        published, so an emit failure can never leave an approval open (rebuild r4 #1).
        """
        retired = self._take_pending(entries)
        self._publish_retired(retired, reason)
        return retired

    # Tether -> host ------------------------------------------------------------------------------------------------
    def _check_session(self, request):
        if request.get('session') != self.session_id:
            raise OpError('stale', 'This is not the current session of this tab.')

    def _check_open(self):
        if self._session_ended is not None:
            raise self._failed('session_ended', 'request')
        if self._shutdown is not None or self.state in ('closing', 'exited'):
            raise OpError('closing', 'This tab is closing.')
        if self._agy_gone or (self.conn is not None and self.conn.closed):
            raise OpError('gone', f'{self.prog} has stopped.')

    def _failed(self, reason, what):
        """The OpError for a frame that was not written, or an operation that the commit point refused."""
        if reason == 'session_ended' or self._session_ended is not None:
            return OpError('session_ended', f'The {self.prog} session ended: {self._session_ended or "unknown"}.')
        if reason == AUTO_TURN:
            return OpError('busy', f'{self.name} is working. Stop it or wait for the turn to end.')
        if reason == 'expired':
            return OpError('expired', f'The {what} waited too long for {self.prog}; Tether did not send it.')
        if reason == 'expired_sent':
            return OpError('expired', f'{self.prog} did not answer the {what} in time; it may still take effect.')
        if reason == 'refused':
            return OpError('refused', REFUSED)
        if reason == 'closing':
            return OpError('closing', 'This tab is closing.')
        if reason == 'gone':
            return OpError('gone', f'{self.prog} has stopped.' if what == 'request' else f'{self.prog} did not take the {what}.')
        return OpError('stale', f'The {what} no longer applies: {reason}.')

    def _not_written(self, error, what):
        return self._failed(error.reason if isinstance(error, acp_jsonrpc.Dropped) else 'gone', what)

    def prompt(self, request, auth, reply):
        """Start a turn. It counts once agy's pipe has the whole prompt: then the turn is sent, the state is working,
        and the caller gets the turn token. reply(result=None, error=None) runs once."""
        self._check_session(request)
        text = request.get('text')
        if not isinstance(text, str) or not text.strip():
            raise OpError('invalid', 'The prompt is empty.')
        if len(text) > MAX_PROMPT_CHARS:
            raise OpError('invalid', f'The prompt is longer than {MAX_PROMPT_CHARS} characters.')
        self._check_open()
        if self.state != 'idle' or self.turn is not None or self._next_queued() is not None:
            if request.get('queue') is True:
                return self._queue_prompt(text, auth)
            raise OpError('busy', f'{self.name} is working. Stop it or wait for the turn to end.')
        return self._send_prompt(text, auth, reply)

    def _send_prompt(self, text, auth, reply):
        turn = {'token': uuid.uuid4().hex, 'started_at': self.clock(), 'sent': False, 'cancelling': False}
        reply = self._track_op(reply)

        def check():
            return self._write_refusal(auth) or ('cancelled' if turn['cancelling'] else None) \
                or (AUTO_TURN if self._auto else None)

        def keep():
            # A prompt that loses its authority after its first byte ends the session: agy must never act on a part
            # of it, and the host cannot take back the part agy has (see _end_session). It never counts as accepted.
            return self._write_refusal(auth) or ('cancelled' if turn['cancelling'] else None)

        def written():
            turn['sent'] = True
            self._new_turn_tables()
            self.set_state('working')
            self.emit({'type': 'turn_started', 'turn': turn['token'], 'chars': len(text)})
            first = text.strip().splitlines()[0]
            self.say(f'prompt: {first[:80]}{"…" if len(first) > 80 else ""}')
            reply({'accepted': True, 'turn': turn['token']})

        def dropped(error):
            if self.turn is turn:  # never written whole: no turn started, so none ends
                self.turn = None
                self._new_turn_tables()
                self._drop_turn_cancel(turn)
                self._open_auto_turn()
            reply(error=self._not_written(error, 'prompt'))

        def done(result, error):
            stop = _stop_reason(result) if error is None else None
            if isinstance(error, Closed):
                message = f'the {self.prog} session ended' if self._session_ended is not None else f'{self.prog} stopped'
            elif error is not None:
                message = _text(error.get('message') if isinstance(error, dict) else None, f'{self.prog} refused the prompt')
            elif stop is None:
                message = f'{self.prog} sent a prompt result without a stopReason'
            else:
                message = None
            mine = self.turn is turn
            if mine:
                self.turn = None
                self._new_turn_tables()
                self._drop_turn_cancel(turn)
            self._retire([e for e in self.pending.values() if e['turn'] == turn['token']],
                         self._stop_word() if isinstance(error, Closed) else 'turn_ended')
            if not mine:
                return
            self.emit({'type': 'turn_ended', 'turn': turn['token'], 'stop_reason': stop, 'error': message})
            if self.state == 'working':
                self.set_state('idle')
            self.say(f'turn ended: {stop or message}')
            self._open_auto_turn()  # Claude started one of its own before this one ended

        self._open_ops.add(reply)
        self.turn = turn
        try:
            turn['frame'] = self.conn.submit('session/prompt', {'sessionId': self.session_id,
                                                                'prompt': [{'type': 'text', 'text': text}]},
                                             done, check=check, keep=keep, on_written=written, on_drop=dropped,
                                             owner=self._owner(auth))
        except Closed:
            self.turn = None
            self._open_ops.discard(reply)
            raise OpError('gone', f'{self.prog} has stopped.') from None
        return PENDING

    # the message queue ---------------------------------------------------------------------------------------------
    # A message sent while a turn runs waits here, and the host sends it when the turn ends (B1930). The agent never
    # sees a waiting message, so Cancel is exact and the message goes out once. An entry is 'held' after Stop, a
    # failed send or a host restart: the host never sends a held entry; it waits until the user takes it back.
    def _next_queued(self):
        return next((entry for entry in self.queue if not entry['held']), None)

    def _queue_prompt(self, text, auth):
        self._commit(auth)
        entry = {'id': uuid.uuid4().hex, 'text': text, 'time': self.clock(), 'held': False, 'sending': False,
                 'unsure': False}
        if len(self.queue) >= MAX_QUEUE or _size(self.queue + [entry]) > QUEUE_BYTES:
            raise OpError('full', 'Too much text waits in the queue. Cancel a queued message or wait for the turn to end.')
        self.queue.append(entry)
        if not self._save_queue():
            self.queue.remove(entry)
            raise OpError('failed', 'Tether could not save the queued message, so it did not take it.')
        self._emit_queue()
        return {'queued': True, 'id': entry['id']}

    def _emit_queue(self):
        self.emit({'type': 'queue', 'queue': self.public_queue(), 'taken': list(self.taken)})

    def _send_next(self):
        """Send the first queued message when nothing runs. Each pump calls this after it applied all input."""
        entry = self._next_queued()
        if entry is None or self.state != 'idle' or self.turn is not None or self._auto or self.pending \
                or not self._open():
            return

        def sent(result=None, error=None):
            if error is None:
                self.queue.remove(entry)
            else:  # not one whole line reached the agent. 'busy': it started a turn by itself, so try again after it
                entry.update(sending=False, held=entry['held'] or error.code != 'busy')
            self._save_queue()
            self._emit_queue()

        entry['sending'] = True
        if not self._save_queue():  # after a crash, the old file would say that this message was never sent
            entry['sending'] = False
            self._hold_queue()
            return
        # a host that dies from here on cannot tell whether the agent has the message
        try:
            self._send_prompt(entry['text'], QUEUED, sent)
        except OpError as exc:
            sent(error=exc)

    def _hold_queue(self):
        """Stop: no message that waits now is sent any more."""
        if self._next_queued() is None:
            return
        for entry in self.queue:
            entry['held'] = True
        self._save_queue()
        self._emit_queue()

    def unqueue(self, request, auth):
        """Take back one message by id, or with ``held`` every message that will not be sent. Returns its text."""
        self._check_session(request)
        self._commit(auth)
        if request.get('held') is True:
            taken = [entry for entry in self.queue if entry['held'] and not entry['sending']]
        else:
            taken = [entry for entry in self.queue if entry['id'] == request.get('message')]
            if not taken:
                raise OpError('stale', 'This message is no longer in the queue.')
            if taken[0]['sending']:
                raise OpError('busy', f'{self.name} is receiving this message now.')
        if taken:
            self.queue = [entry for entry in self.queue if entry not in taken]
            self.taken.extend(entry['id'] for entry in taken)  # not sent: the page that sent one drops its bubble
            self._save_queue()
            self._emit_queue()
        return {'text': '\n\n'.join(entry['text'] for entry in taken), 'unsure': any(entry['unsure'] for entry in taken)}

    def _queue_path(self):
        return self.runtime_dir / f'{self.instance}.queue.json'

    def _save_queue(self):
        """Keep the queue in this instance's own file, so a host that dies loses no message. False when it failed."""
        path = self._queue_path()
        try:
            if self.queue:
                self._write_file(path, json.dumps({
                    'session_id': self.session_id, 'pid': os.getpid(), 'start': self._start_ticks(os.getpid()),
                    'queue': self.queue}))
            else:
                path.unlink(missing_ok=True)
            return True
        except OSError as exc:
            self.say(f'could not save the message queue: {exc}')
            return False

    @staticmethod
    def _start_ticks(pid):
        try:
            return str(procinfo.start_ticks(pid))
        except (OSError, ValueError, IndexError):
            return None

    def _load_queue(self):
        """Take over the messages that an earlier host of this session left when it stopped. They are held: the user
        decides, because the conversation may have moved on."""
        found = []
        for path in sorted(self.runtime_dir.glob('*.queue.json')):
            try:
                data = json.loads(path.read_text())
                entries = [{'id': str(e['id']), 'text': str(e['text']), 'time': float(e['time']), 'held': True,
                            'sending': False, 'unsure': bool(e['unsure'] or e['sending'])} for e in data['queue']]
                running = self._start_ticks(int(data['pid']))
                if data['session_id'] != self.session_id or running is not None and data['start'] in (None, running):
                    continue  # another conversation, or a host that still runs
                if len(self.queue) + len(entries) > MAX_QUEUE or _size(self.queue + entries) > QUEUE_BYTES:
                    continue
            except (OSError, ValueError, KeyError, TypeError):
                continue
            self.queue += entries
            found.append(path)
        if not found:
            return
        self.queue.sort(key=lambda entry: entry['time'])
        if self._save_queue():
            for path in found:
                path.unlink(missing_ok=True)
        self.say(f'{len(self.queue)} queued message(s) were not sent before the restart')
        self._emit_queue()

    def answer(self, request, auth, reply):
        """Answer one approval. It counts only once agy's pipe has the whole answer, and only if, when its first byte
        goes out, the same approval (its approval_id) still waits and the caller is still Tether."""
        for key in ('pane', 'instance', 'session', 'approval_id', 'tool_call_id', 'option_id'):
            if not isinstance(request.get(key), str):
                raise OpError('invalid', f'The answer has no {key}.')
        if not acp_jsonrpc.is_id(request.get('request_id')):
            raise OpError('invalid', 'The answer has no request_id.')
        if request['pane'] != self.pane or request['instance'] != self.instance:
            raise OpError('stale', 'This approval belongs to another tab or an earlier start of this tab.')
        self._check_session(request)
        option_id = request['option_id']
        self._check_open()
        entry = next((e for rid, e in self.pending.items() if _same_id(rid, request['request_id'])), None)
        if entry is None or entry.get('kind', 'permission') != 'permission' or entry['approval_id'] != request['approval_id']:
            raise OpError('stale', 'This approval is no longer waiting.')
        if self.turn is None or self.turn['token'] != entry['turn'] or self.turn['cancelling']:
            raise OpError('stale', 'This turn is no longer accepting approvals.')
        if entry['tool_call_id'] != request['tool_call_id']:
            raise OpError('stale', 'This approval is for another tool call.')
        if option_id not in [o['optionId'] for o in entry['options']]:
            raise OpError('invalid', f'{self.name} did not offer this choice.')
        if entry['answering']:
            raise OpError('stale', 'This approval is already being answered.')

        key = (type(entry['request_id']), entry['request_id'])
        reply = self._track_op(reply)

        def waiting():
            # This approval generation still waits: a cancel, the end of its turn or its tool, agy's stream, or a
            # duplicate id removes it from self.pending (see _retire). The turn and turn tables are checked again too,
            # so a cancelling turn, an overflowed table, or a poisoned id refuses it even if a removal was missed.
            return self.pending.get(entry['request_id']) is entry \
                and self.turn is not None and self.turn['token'] == entry['turn'] and not self.turn['cancelling'] \
                and not self.ended_overflow and not self.poison_overflow \
                and entry['tool_call_id'] not in self.ended_tools and key not in self.poisoned

        def check():
            return self._write_refusal(auth) or (None if waiting() else 'it is no longer waiting')

        def written():
            entry['answering'] = False
            self.pending.pop(entry['request_id'], None)
            self.emit({'type': 'pending_removed', 'request_id': entry['request_id'],
                       'approval_id': entry['approval_id'], 'tool_call_id': entry['tool_call_id'],
                       'reason': 'answered', 'option_id': option_id})
            name = next(o['name'] for o in entry['options'] if o['optionId'] == option_id)
            self.say(f"answered in Tether: {name} ({_text(entry['tool_call'].get('title'), entry['tool_call_id'])[:200]})")
            reply({'answered': True})

        def dropped(error):
            entry['answering'] = False
            reply(error=self._not_written(error, 'answer'))

        entry['answering'] = True
        self._open_ops.add(reply)
        try:
            self.conn.respond(entry['request_id'], {'outcome': {'outcome': 'selected', 'optionId': option_id}},
                              check=check, on_written=written, on_drop=dropped, atomic=True, owner=self._owner(auth))
        except acp_jsonrpc.TooLarge:
            entry['answering'] = False
            self._open_ops.discard(reply)
            raise OpError('invalid', f'The answer is longer than {acp_jsonrpc.PIPE_BUF} bytes.') from None
        except Closed:
            entry['answering'] = False
            self._open_ops.discard(reply)
            raise OpError('gone', f'{self.prog} has stopped.') from None
        return PENDING

    def answer_elicitation(self, request, auth, reply):
        """Answer one pending elicitation/create question card atomically."""
        for key in ('pane', 'instance', 'session', 'approval_id', 'action'):
            if not isinstance(request.get(key), str):
                raise OpError('invalid', f'The answer has no {key}.')
        if not acp_jsonrpc.is_id(request.get('request_id')):
            raise OpError('invalid', 'The answer has no request_id.')
        if request['pane'] != self.pane or request['instance'] != self.instance:
            raise OpError('stale', 'This question belongs to another tab or an earlier start of this tab.')
        self._check_session(request)
        action = request['action']
        if action not in ('accept', 'decline', 'cancel'):
            raise OpError('invalid', 'Unsupported question action.')
        content = request.get('content')
        if action == 'accept':
            if not isinstance(content, dict):
                raise OpError('invalid', 'An accepted question answer needs content.')
            payload = {'action': 'accept', 'content': content}
        else:
            if content is not None:
                raise OpError('invalid', 'Only accept carries content.')
            payload = {'action': action}
        self._check_open()
        entry = next((e for rid, e in self.pending.items() if _same_id(rid, request['request_id'])), None)
        if entry is None or entry.get('kind') != 'elicitation' or entry['approval_id'] != request['approval_id']:
            raise OpError('stale', 'This question is no longer waiting.')
        if self.turn is None or self.turn['token'] != entry['turn'] or self.turn['cancelling']:
            raise OpError('stale', 'This turn is no longer accepting answers.')
        if 'tool_call_id' in request and request['tool_call_id'] != entry['tool_call_id']:
            raise OpError('stale', 'This question is for another tool call.')
        if entry['answering']:
            raise OpError('stale', 'This question is already being answered.')

        key = (type(entry['request_id']), entry['request_id'])
        reply = self._track_op(reply)

        def waiting():
            return self.pending.get(entry['request_id']) is entry \
                and self.turn is not None and self.turn['token'] == entry['turn'] and not self.turn['cancelling'] \
                and not self.ended_overflow and not self.poison_overflow \
                and (not entry['tool_call_id'] or entry['tool_call_id'] not in self.ended_tools) \
                and key not in self.poisoned

        def check():
            return self._write_refusal(auth) or (None if waiting() else 'it is no longer waiting')

        def written():
            entry['answering'] = False
            self.pending.pop(entry['request_id'], None)
            self.emit({'type': 'pending_removed', 'request_id': entry['request_id'],
                       'approval_id': entry['approval_id'], 'tool_call_id': entry['tool_call_id'],
                       'reason': 'answered', 'action': action})
            self.say(f'answered question in Tether: {action}')
            reply({'answered': True})

        def dropped(error):
            entry['answering'] = False
            reply(error=self._not_written(error, 'answer'))

        entry['answering'] = True
        self._open_ops.add(reply)
        try:
            self.conn.respond(entry['request_id'], payload,
                              check=check, on_written=written, on_drop=dropped, atomic=True, owner=self._owner(auth))
        except acp_jsonrpc.TooLarge:
            entry['answering'] = False
            self._open_ops.discard(reply)
            raise OpError('invalid', f'The answer is longer than {acp_jsonrpc.PIPE_BUF} bytes.') from None
        except Closed:
            entry['answering'] = False
            self._open_ops.discard(reply)
            raise OpError('gone', f'{self.prog} has stopped.') from None
        return PENDING

    def cancel(self, source, auth, reply=None, turn_token=None):
        """Stop the turn and answer every pending request "cancelled".

        A Tether cancel names the turn it saw (its token); a cancel for a turn that has ended is refused, so a late
        cancel never stops the next turn. It takes effect in the host at once, after the commit point: queued answers
        for the turn are then dropped at write time, and a prompt that has not started to go out is never written. A
        prompt that has started to go out ends the session (see prompt). session/cancel goes to agy only for a turn
        that agy has, and only while that turn still runs, since it names the session and not the turn.

        Every cancel of a turn shares one session/cancel delivery (self._cancel_delivery) and one result: a cancel
        while it waits gets that result when it is written; "turn_ended" when the turn ended first and nothing was
        written; "session_ended" or "gone" when the stream ended first. At most MAX_CANCEL_WAITERS Tether cancels
        share one delivery; a later one gets "busy". INTERNAL (shutdown, Ctrl-C in the pane) is never refused.
        """
        if auth is not INTERNAL:
            if not isinstance(turn_token, str):
                raise OpError('invalid', 'The cancel has no turn.')
            self._check_open()
            self._commit(auth)
            if self.turn is None or self.turn['token'] != turn_token:
                raise OpError('stale', 'This turn has already ended.')
        turn = self.turn
        delivery = self._cancel_delivery
        if delivery is not None and delivery['turn'] is not turn:
            delivery = None
        if reply is not None and delivery is not None and delivery['callers'] >= MAX_CANCEL_WAITERS:
            raise OpError('busy', f'{MAX_CANCEL_WAITERS} stops of this turn already wait for {self.prog}.')
        tracked = None
        if reply is not None:
            tracked = self._track_op(reply)
            self._open_ops.add(tracked)
        # Revoke in memory first: mark turn cancelling and remove all pending approvals before enqueue/emit/log.
        need_delivery = turn is not None and (delivery is None or delivery['state'] == 'failed')
        if need_delivery:
            turn['cancelling'] = True
        claimed = self._take_pending(list(self.pending.values()))
        self._hold_queue()
        if need_delivery:
            new_delivery = {
                'turn': turn, 'state': 'queued', 'callers': 0, 'waiters': [], 'frame': None,
                'result': {'cancelled_turn': True, 'cancelled_requests': 0}}

            def check():
                return self._write_refusal(INTERNAL) or (
                    None if self.turn is turn and turn['sent'] else 'its turn has ended')

            def written():
                new_delivery['state'] = 'written'
                self._serve_cancel(new_delivery, new_delivery['result'])

            def dropped(error):
                if isinstance(error, acp_jsonrpc.Dropped) and error.reason == 'its turn has ended':
                    # nothing was written: the turn ended on its own, and the cancel did not stop it
                    new_delivery['state'] = 'ended'
                    self._serve_cancel(new_delivery, error=OpError('turn_ended',
                                                                   f'The turn ended before the cancel reached {self.prog}.'))
                    return
                new_delivery['state'] = 'failed'
                if self.turn is turn:
                    turn['cancelling'] = False  # agy did not get it: a later cancel must send it again
                self._serve_cancel(new_delivery, error=self._not_written(error, 'stop'))

            try:  # ACP: session/cancel first, then "cancelled" for every open permission request
                new_delivery['frame'] = self.conn.notify('session/cancel', {'sessionId': self.session_id},
                                                         check=check, on_written=written, on_drop=dropped,
                                                         atomic=True)
            except Closed:
                new_delivery['state'] = 'failed'
                turn['cancelling'] = False
                self._publish_retired(claimed, 'cancelled')
                if tracked is not None:
                    tracked(error=self._failed('gone', 'request'))
                    return PENDING
                return {'cancelled_turn': False, 'cancelled_requests': len(claimed)}
            delivery = self._cancel_delivery = new_delivery
        self._publish_retired(claimed, 'cancelled')
        if delivery is not None:
            delivery['result']['cancelled_requests'] += len(claimed)
        if turn is not None or claimed:
            self.say(f'stop from {source}: cancelled the turn'
                     + (f' and {len(claimed)} approval(s)' if claimed else ''))
        if tracked is None:
            return dict(delivery['result']) if delivery is not None else {
                'cancelled_turn': False, 'cancelled_requests': len(claimed)}
        delivery['callers'] += 1
        if delivery['state'] == 'queued':
            delivery['waiters'].append(tracked)
        elif delivery['state'] == 'written':
            tracked(dict(delivery['result']))
        else:
            tracked(error=self._failed('gone', 'request'))
        return PENDING

    def _drop_turn_cancel(self, turn):
        """The turn ended before its session/cancel was written: drop and settle the cancel now."""
        delivery = self._cancel_delivery
        if delivery is not None and delivery['turn'] is turn and self.conn is not None:
            self.conn.drop_frame(delivery.get('frame'), 'its turn has ended')

    def _serve_cancel(self, delivery, result=None, error=None):
        """Answer every cancel that waits for this delivery with one shared result or error.
        Any unexpected send failure crashes the host before client sockets flush, so HostClient settles all waiters."""
        waiters, delivery['waiters'] = delivery['waiters'], []
        for waiter in waiters:
            waiter(dict(result) if result is not None else None, error)

    def _end_cancel_delivery(self):
        """The session ended: the cancels that still wait get "session_ended"."""
        delivery, self._cancel_delivery = self._cancel_delivery, None
        if delivery is not None and delivery['waiters']:
            delivery['state'] = 'failed'
            waiters, delivery['waiters'] = delivery['waiters'], []
            err = self._failed('session_ended', 'stop')
            for waiter in waiters:
                waiter(None, err)

    @staticmethod
    def _owner(auth):
        """The owner of a frame: the client or the start whose authority it carries; None for the host itself."""
        return None if auth is INTERNAL else auth

    def _offered(self, config_id, value):
        option = next((o for o in self.config_options if isinstance(o, dict) and o.get('id') == config_id), None)
        return option is not None and value in _option_values(option)

    def set_config(self, config_id, value, auth, reply):
        """Set one config option. The answer is applied in wire order with agy's notifications, so a later
        config_option_update wins over it. Only a complete answer changes state. A setting whose choice agy withdrew
        before it went out is not written.

        It has one deadline, config_timeout from now. Each check runs it: before the write (after the peer check,
        which can take time), and before the answer is applied. Past it the caller gets "expired" and the setting is
        never written; one that was written keeps its id open, and agy's late answer still updates the options but
        sends no second reply. Past MAX_LATE_SETTINGS answers that agy still owes, the session ends.
        reply(result=None, error=None) runs once."""
        self._check_open()
        option = next((o for o in self.config_options if isinstance(o, dict) and o.get('id') == config_id), None)
        if option is None:
            raise OpError('invalid', f'{self.name} has no setting {config_id}.')
        if value not in _option_values(option):
            raise OpError('invalid', f'{self.name} does not offer {value!r} for {config_id}.')
        op = {'over': False, 'timer': None, 'known': None, 'written': False, 'late': False, 'frame': None,
              'deadline': self.mono() + self.config_timeout}

        def stop_timer():
            op['over'] = True
            if op['timer'] is not None:
                op['timer'][1] = None

        finish = self._track_op(reply, on_settle=stop_timer)

        def expired():
            return self.mono() >= op['deadline']

        def check():
            if op['over']:
                return 'its caller stopped waiting'
            reason = self._write_refusal(auth)
            if reason:
                return reason
            if expired():
                return 'expired'
            return None if self._offered(config_id, value) else \
                f'{self.name} no longer offers {value!r} for {config_id}'

        def written():
            # the options that agy has when it reads the setting: its answer must hold every one of them
            op['written'] = True
            op['known'] = {o['id'] for o in self.config_options}

        def answered(result, error):
            if op['late']:
                op['late'] = False
                self._late_settings -= 1
            if isinstance(error, Closed):
                finish(error=self._failed('gone', 'setting'))
                return
            late = op['over'] or expired()
            if late:
                finish(error=self._failed('expired_sent', 'setting'))
            if error is not None:
                finish(error=OpError('agent_error', _text(error.get('message') if isinstance(error, dict) else None,
                                                          f'{self.prog} refused the setting')))
                return
            options = _config_result(result, config_id, op['known'] or set())
            if options is None:
                finish(error=OpError('agent_error', f'{self.prog} sent an incomplete answer to the setting.'))
                return
            self.config_options = options
            self.emit({'type': 'config', 'config_options': options})
            current = _current_value(options, config_id)
            if current != value:
                finish(error=OpError('agent_error', f'{self.prog} kept {config_id} at {current!r}.'))
                return
            self.desired[config_id] = value
            if not late:
                self.say(f'{config_id} set to {value}')
            finish({'config_options': options})

        def timeout():
            if op['over']:
                return
            if op['written']:
                # agy still owes the answer; its id stays open, so a late answer is matched and not a violation
                op['late'] = True
                self._late_settings += 1
                finish(error=self._failed('expired_sent', 'setting'))
                if self._late_settings > MAX_LATE_SETTINGS:
                    self._end_session(f'{self.prog} did not answer {self._late_settings} settings')
                return
            if self.conn is None or not self.conn.drop_frame(op['frame'], 'expired'):
                finish(error=self._failed('expired', 'setting'))

        self._open_ops.add(finish)
        try:
            op['frame'] = self.conn.submit('session/set_config_option',
                                           {'sessionId': self.session_id, 'configId': config_id, 'value': value},
                                           answered, check=check, on_written=written,
                                           on_drop=lambda error: finish(error=self._not_written(error, 'setting')),
                                           atomic=True, owner=self._owner(auth))
        except acp_jsonrpc.TooLarge:
            self._open_ops.discard(finish)
            raise OpError('invalid', f'The setting is longer than {acp_jsonrpc.PIPE_BUF} bytes.') from None
        except Closed:
            self._open_ops.discard(finish)
            raise self._failed('gone', 'request') from None
        op['timer'] = self._after(self.config_timeout, timeout)
        return PENDING

    def stop_task(self, task_id, auth, reply):
        """Stop one background command of Claude or Codex; the turn goes on (B1788). Only a task that this host lists and that
        the adapter can stop. It succeeds only when the adapter confirms the stop. A task has one open request at a
        time, so a late answer never adds up. reply(result=None, error=None) runs once."""
        self._check_open()
        task = self.tasks.get(task_id)
        if not self.adapted or task is None:
            raise OpError('stale', 'That task is not running.')
        if not task['can_stop']:
            raise OpError('unsupported', f'{self.name} cannot stop this task over a direct connection.')
        if task_id in self._stopping_tasks:
            raise OpError('busy', 'That task is already stopping.')
        op = {'timer': None, 'written': False, 'frame': None, 'deadline': self.mono() + self.config_timeout}

        def settled():
            if op['timer'] is not None:
                op['timer'][1] = None

        finish = self._track_op(reply, on_settle=settled)

        def check():
            if finish not in self._open_ops:
                return 'its caller stopped waiting'
            reason = self._write_refusal(auth)
            if reason:
                return reason
            if self.mono() >= op['deadline']:
                return 'expired'
            return None if task_id in self.tasks else 'the task ended'

        def written():
            op['written'] = True

        def dropped(error):
            self._stopping_tasks.discard(task_id)
            finish(error=self._not_written(error, 'stop'))

        def answered(result, error):
            self._stopping_tasks.discard(task_id)
            if isinstance(error, Closed):
                finish(error=self._failed('gone', 'stop'))
            elif error is not None:
                finish(error=OpError('agent_error', _text(error.get('message') if isinstance(error, dict) else None,
                                                          f'{self.prog} refused the stop')))
            elif not isinstance(result, dict) or result.get('stopped') is not True:
                finish(error=OpError('agent_error', f'{self.name} did not stop this task.'))
            else:
                self.say('background task stopped')
                finish({'stopped': True})

        def timeout():
            if op['written']:
                finish(error=self._failed('expired_sent', 'stop'))
            elif self.conn is None or not self.conn.drop_frame(op['frame'], 'expired'):
                finish(error=self._failed('expired', 'stop'))

        self._open_ops.add(finish)
        self._stopping_tasks.add(task_id)
        try:
            op['frame'] = self.conn.submit('_session/async_task/stop',
                                           {'sessionId': self.session_id, 'asyncTaskId': task_id},
                                           answered, check=check, on_written=written, on_drop=dropped,
                                           atomic=True, owner=self._owner(auth))
        except Closed:
            self._open_ops.discard(finish)
            self._stopping_tasks.discard(task_id)
            raise self._failed('gone', 'request') from None
        op['timer'] = self._after(self.config_timeout, timeout)
        return PENDING

    def dispatch(self, client, request, reply):
        """Run one Tether request. Returns its result, or PENDING when reply() runs later."""
        op = request.get('op')
        if op == 'hello':  # one loop step: no event falls between the snapshot and the subscription
            self._verify(client)
            client.subscribed = True
            return self.snapshot()
        if op == 'snapshot':
            self._verify(client)
            return self.snapshot()
        if op == 'prompt':
            return self.prompt(request, client, reply)
        if op == 'unqueue':
            return self.unqueue(request, client)
        if op == 'answer':
            return self.answer(request, client, reply)
        if op == 'answer_elicitation':
            return self.answer_elicitation(request, client, reply)
        if op == 'cancel':
            self._check_session(request)
            return self.cancel('Tether', client, reply, request.get('turn'))
        if op == 'set_config':
            self._check_session(request)
            if not isinstance(request.get('config_id'), str) or not isinstance(request.get('value'), str):
                raise OpError('invalid', 'set_config needs config_id and value.')
            return self.set_config(request['config_id'], request['value'], client, reply)
        if op == 'stop_task':
            self._check_session(request)
            if not isinstance(request.get('task_id'), str):
                raise OpError('invalid', 'stop_task needs task_id.')
            return self.stop_task(request['task_id'], client, reply)
        if op == 'close':
            self._check_session(request)
            self._check_open()
            self._commit(client)
            if request.get('only_idle') and self.queue:
                raise OpError('busy', 'A queued message waits in this tab. Cancel it or let it go out first.')
            if request.get('only_idle') and not self._idle():
                raise OpError('busy', f'{self.name} is working. Wait until it finishes.')
            self._shutdown = 'close'
            self.cancel('close', INTERNAL)
            self.set_state('closing')
            return {'closing': True}
        raise OpError('invalid', f'Unknown op {op!r}.')

    def _idle(self):
        """True when a close ends no work: nothing runs or waits for an answer, and no unread line can say otherwise."""
        return (self.state == 'idle' and not (self.turn or self.pending or self.tasks) and not self.conn.partial
                and not any(kind in ('agy-out', 'agy-exit') for (kind, _item), _mask in self._unread()))

    # socket --------------------------------------------------------------------------------------------------------
    def _accept(self):
        """Accept at most ACCEPT_BATCH connections in one pump; stop early for a signal or a close. Past MAX_CLIENTS a
        connection gets a refusal line and is closed, so the loop never holds more than MAX_CLIENTS clients."""
        for _ in range(ACCEPT_BATCH):
            if self.listener is None or self._signals or self._shutdown is not None:
                return
            try:
                sock, _ = self.listener.accept()
            except (BlockingIOError, InterruptedError):
                return
            except ConnectionAbortedError:
                continue
            if len(self.clients) >= MAX_CLIENTS:
                self._refuse(sock, f'{MAX_CLIENTS} connections are already open')
                sock.close()
                continue
            self._admit(sock)

    def _refuse(self, sock, reason):
        self._say_refused(f'refused a socket connection: {reason}', reason)
        try:
            sock.setblocking(False)
            sock.send((json.dumps({'ok': False, 'code': 'refused', 'error': REFUSED}) + '\n').encode())
        except (BlockingIOError, InterruptedError, BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _admit(self, sock):
        pid, _uid = peer_credentials(sock)
        try:
            peer = self.gate.identify(sock)
        except Refused as exc:
            if pid > 0:
                self._revoke_pid(pid, reason=str(exc))
            self._refuse(sock, str(exc))
            sock.close()
            return
        sock.setblocking(False)
        client = Client(sock, peer, self._drop_client)
        self.clients.add(client)
        self.sel.register(sock, selectors.EVENT_READ, ('client', client))
        self._away = False
        self.say(f'Tether connected (pid {peer.pid})')

    def _read_client(self, client):
        """Run at most CLIENT_LINES request lines of a client. Read more only when no whole line waits, so a client
        that sends fast cannot hold the loop, and its buffer stays under MAX_LINE plus one read."""
        if client.dropped or client.finishing:
            return
        if b'\n' not in client.inbuf:
            try:
                data = client.sock.recv(65536)
            except (BlockingIOError, InterruptedError):
                return
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                data = b''
            if not data:
                client.drop()
                return
            client.inbuf += data
        for _ in range(CLIENT_LINES):
            if client.dropped or client.finishing:
                return
            index = client.inbuf.find(b'\n')
            if index < 0:
                if len(client.inbuf) > MAX_LINE:
                    client.drop()
                return
            if index + 1 > MAX_LINE:
                client.drop()
                return
            line = bytes(client.inbuf[:index + 1])
            del client.inbuf[:index + 1]
            self._handle(client, line)

    def _replier(self, client, rid):
        sent = False

        def reply(result=None, error=None):
            nonlocal sent
            if sent or client.refused or client.dropped:
                return
            if error is not None and error.code == 'refused':
                # the peer lost its authority while the operation ran: nothing more but this line
                self._refuse_client(client, {'id': rid, 'ok': False, 'code': 'refused', 'error': error.message})
            elif error is not None:
                client.send({'id': rid, 'ok': False, 'code': error.code, 'error': error.message})
            else:
                client.send({'id': rid, 'ok': True, 'result': result})
            sent = True

        return reply

    def _handle(self, client, line):
        """Run one request line."""
        try:
            request = acp_jsonrpc.decode(line)
        except (ValueError, RecursionError):
            client.send({'id': None, 'ok': False, 'code': 'invalid', 'error': 'Not JSON.'})
            return
        if not isinstance(request, dict) or not acp_jsonrpc.is_id(request.get('id')):
            client.send({'id': None, 'ok': False, 'code': 'invalid', 'error': 'A request needs an id and an op.'})
            return
        # the peer must still be the Tether listener when the operation runs; each write checks it again
        if client.refused or client.dropped:
            return
        why = self._peer_refusal(client)
        if why:
            self._revoke(client, {'id': request['id'], 'ok': False, 'code': 'refused', 'error': REFUSED}, reason=why)
            return
        reply = self._replier(client, request['id'])
        try:
            result = self.dispatch(client, request, reply)
        except OpError as exc:
            reply(error=exc)
            return
        if result is not PENDING:
            reply(result=result)

    def _drop_client(self, client):
        was = client in self.clients
        self.clients.discard(client)
        try:
            self._interest(client.sock, 0, None)
        except (OSError, ValueError):
            pass
        try:
            client.sock.close()
        except OSError:
            pass
        if was and not self._away:
            self.say(f'Tether disconnected (pid {client.pid})')

    # pane ----------------------------------------------------------------------------------------------------------
    def _watch_stdin(self):
        """Watch the pane's input on a nonblocking file description of its own, opened once, so fd 0 itself stays
        blocking for agy and the shell, and a read never blocks the loop."""
        if self._stdin_reader is None:
            try:
                self._stdin_reader = os.open(f'/proc/self/fd/{self.stdin_fd}',
                                             os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC)
            except OSError as exc:
                if exc.errno in PANE_OPEN_FALLBACK_ERRNOS:
                    return  # a closed descriptor or a socket: nothing to watch
                raise
        try:
            self.sel.register(self._stdin_reader, selectors.EVENT_READ, ('stdin', None))
        except KeyError:
            pass  # already watched
        except ValueError:
            self._close_stdin_reader()
        except OSError as exc:
            if exc.errno == errno.EPERM:
                self._close_stdin_reader()  # epoll returns EPERM on regular files: nothing to watch
            else:
                raise

    def _close_stdin_reader(self):
        fd, self._stdin_reader = self._stdin_reader, None
        if fd is None:
            return
        self._interest(fd, 0, None)
        try:
            os.close(fd)
        except OSError:
            pass

    def _read_stdin(self):
        """Typed text and send-keys text are read and dropped. Ctrl-D is ignored. Nothing reaches agy."""
        fd = self._stdin_reader
        if fd is None:
            return
        try:
            data = os.read(fd, 4096)
        except (BlockingIOError, InterruptedError):
            return
        except OSError as exc:
            if exc.errno in PANE_CLOSED_ERRNOS:
                self._interest(fd, 0, None)
                return
            raise
        if not data:
            self._interest(fd, 0, None)
            try:
                tty = os.isatty(fd)
            except OSError:
                tty = False
            if tty:  # Ctrl-D, or a hung-up terminal until SIGHUP arrives: look again later, do not spin
                self._stdin_resume = self.mono() + 0.2
            return  # stdin is a file or pipe: nothing more will come
        if data.strip():
            self.say(HINT)

    # process -------------------------------------------------------------------------------------------------------
    def _agy_exited(self):
        """True once agy has exited. It does not reap agy, so agy's pid and group id stay reserved until _stop_agy."""
        if self.agy is None:
            return False
        if self.agy.returncode is not None:
            return True
        try:
            return os.waitid(os.P_PID, self.agy.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
        except ChildProcessError:
            return True

    def reap(self):
        """Reap orphans that the subreaper adopted. agy itself is reaped only by _stop_agy, after its group is killed."""
        while True:
            try:
                info = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            except ChildProcessError:
                return
            if info is None:
                return
            if self.agy is not None and info.si_pid == self.agy.pid and not self._agy_reaped:
                return  # orphans that are left get reaped after agy
            try:
                os.waitpid(info.si_pid, os.WNOHANG)
            except ChildProcessError:
                pass

    def run(self):
        """Start, serve until close or signal, stop agy. Returns the exit code.
        Only expected StartError uses _abandon (exit 2); any unexpected BaseException (including startup I/O errors)
        kills agy's process group and exits at once with status 3 (crash-only)."""
        try:
            try:
                self.start()
            except StartError as exc:
                self.say(str(exc))
                return self._abandon()
            while self._shutdown is None:
                self._step(self._timeout(STEP))  # a Ctrl-C is applied inside the step, before any write (see _settle)
                self.reap()
                if self._agy_exited() or self._agy_gone:
                    self._request_shutdown('agy exited')
            return self._finish()
        except BaseException:
            self._crash()
            return 3

    def _abandon(self):
        self._stop_agy()
        self._cleanup()
        return 2

    def _finish(self):
        reason = self._shutdown
        watchdog = _CrashTimer(WATCHDOG, self._kill_group, self._crash)  # whole thread body inside crash boundary
        watchdog.daemon = True
        watchdog.start()
        try:
            self.set_state('closing')
            if self._session_ended is None:
                self.cancel(f'shutdown ({reason})', INTERNAL)
            if self._session_ended is None and reason == 'close' and 'close' in self._session_caps() \
                    and not self._agy_exited() and self.conn is not None and not self.conn.closed:
                box = {}
                try:
                    self.conn.submit('session/close', {'sessionId': self.session_id},
                                     lambda result, error: box.setdefault('done', True),
                                     check=lambda: self._write_refusal(INTERNAL),
                                     on_drop=lambda error: box.setdefault('done', True))
                    self.run_until(lambda: 'done' in box or self._agy_exited(), CLOSE_TIMEOUT)
                except Closed:
                    pass
            self._stop_agy()
        finally:
            watchdog.cancel()
        code = self.agy.returncode if self.agy is not None else None
        if self._session_ended is not None:
            reason = 'session ended'
        self.set_state('exited')
        self.emit({'type': 'exited', 'reason': reason})
        self.say(f'stopped: {reason.replace("agy", self.prog)}' + (f' ({self.prog} exit code {code})' if reason == 'agy exited' else ''))
        self._cleanup()
        return 3 if reason in ('agy exited', 'session ended') else 0

    def _kill_group(self):
        """SIGKILL agy's process group under _reap_lock, only while agy is not yet reaped."""
        with self._reap_lock:
            if self.agy is None or self._agy_reaped or getattr(self.agy, 'returncode', None) is not None:
                return
            self._note_commands()
            _killpg_retry(self.agy.pid, signal.SIGKILL)
            claude_acp.kill_commands(self._commands)

    def _stop_agy(self):
        """Close agy's stdin (agy exits about 1 s later), then SIGTERM and SIGKILL its process group.

        No step waits for a write to agy: the loop writes what agy reads while the ladder runs on its own deadlines.
        """
        if self.agy is None:
            return
        self._note_commands()
        if self.conn is not None:
            self.conn.close()
        else:
            self._close_agy_stdin()
        for sig, grace in ((None, STOP_GRACE), (signal.SIGTERM, KILL_GRACE), (signal.SIGKILL, KILL_GRACE)):
            if sig is not None:
                if self.conn is not None:
                    self.conn.abort(f'{self.prog} is being stopped')
                with self._reap_lock:
                    if not self._agy_reaped and getattr(self.agy, 'returncode', None) is None:
                        _killpg_retry(self.agy.pid, sig)
            if self.run_until(self._agy_exited, grace):
                break
        self._kill_group()  # commands that agy left in its group; agy is a zombie now, so the group id is still ours
        self.run_until(self._agy_exited, KILL_GRACE)  # wait without holding _reap_lock so watchdog cannot block
        with self._reap_lock:
            try:
                self.agy.wait(0)
            except subprocess.TimeoutExpired:
                pass
            finally:
                if self.agy.returncode is not None:
                    self._agy_reaped = True
                    self._agy_pid = None
        self.reap()

    def _cleanup(self):
        """Remove only what this instance made: its socket, its ready file and its empty stderr log. Output that
        waits goes only to a client whose peer passes a check right before each flush (rebuild r2 #10, r3 #8)."""
        self._settle_open_ops('session_ended' if self._session_ended is not None else 'closing')
        for client in list(self.clients):
            client.finishing = True
            if not client.outbuf:
                client.drop()
            elif not client.refused:
                client.verify_at = 0.0
        self.run_until(lambda: not self.clients, 1.0)
        for client in list(self.clients):
            client.drop()
        if self.listener is not None:
            self._interest(self.listener, 0, None)
            self.listener.close()
        self._unlink_if(self.socket_path, self.socket_id)
        self._unlink_if(self.ready_path, self.ready_id)  # only this instance's own name, and only its own file
        if self.stderr_path is not None and self.stderr_id is not None:
            try:
                info = os.lstat(self.stderr_path)
                if info.st_size == 0:
                    self._unlink_if(self.stderr_path, self.stderr_id)
            except OSError:
                pass
        self.run_until(lambda: not self.pane_log.wants_write, 1.0)
        self._close_stdin_reader()

    @staticmethod
    def _unlink_if(path, file_id):
        """Unlink path only while it is still the file this host made: same device and inode."""
        if path is None or file_id is None:
            return
        try:
            info = os.lstat(path)
            if (info.st_dev, info.st_ino) != file_id:
                return
            os.unlink(path)
        except OSError:
            pass


class HostClient:
    """Tether-side client for one ACP host Unix socket (crash-only rule 2).

    Tracks every open request sent to the host with a unique never-reused internal token and wire-verified ID.
    Each request settles exactly once:
    - with the host's reply line when one arrives; or
    - for an ``answer`` or a ``prompt`` already written to the host socket (``wire_sent=True``), with
      ``{'id': rid, 'ok': False, 'code': 'outcome_unknown', 'sent': True, 'confirmed': False, ...}`` on EOF,
      deadline, or client failure (never claiming failure once the host may have started writing Allow); or
    - with ``{'id': rid, 'ok': False, 'code': 'session_ended', ...}`` for all other ops, or for an ``answer`` or
      a ``prompt`` that provably never reached the host socket.
    """

    def __init__(self, socket_path=None, *, sock=None, on_event=None, on_close=None,
                 default_timeout=DEFAULT_CLIENT_TIMEOUT, connect_timeout=None):
        if sock is None:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                ct = default_timeout if connect_timeout is None else connect_timeout
                if ct is not None:
                    if ct <= 0:
                        raise TimeoutError('connect timed out')
                    sock.settimeout(float(ct))
                sock.connect(os.fspath(socket_path))
                sock.settimeout(None)
            except BaseException:
                sock.close()
                raise
        self._sock = sock
        self._on_event = on_event
        self._on_close = on_close
        self._default_timeout = default_timeout
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._next = 0
        self._op_seq = 0  # unique monotonic internal token per op; never reused
        self._open = {}  # (type(wire_id), wire_id) -> entry
        self._await = {}  # (type(wire_id), wire_id) -> entry (for callers using wait() without on_reply)
        self._closed = False
        self._write_closed = False
        self._close_reason = None
        self._saw_session_ended = False
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    @staticmethod
    def _wire_key(rid):
        return (type(rid), rid)

    @staticmethod
    def _cancel_timer(entry):
        timer = entry.get('timer')
        if timer is not None:
            try:
                timer.cancel()
            except BaseException:
                pass

    @staticmethod
    def _unconfirmed_reply(entry, reason):
        if entry['op'] in ('answer', 'answer_elicitation', 'prompt') and entry['wire_sent']:
            what = 'prompt' if entry['op'] == 'prompt' else 'answer'
            return {
                'id': entry['rid'], 'ok': False, 'code': 'outcome_unknown', 'sent': True, 'confirmed': False,
                'error': f'The {what} was sent to the host, but its outcome is unknown ({reason}).',
            }
        return {
            'id': entry['rid'], 'ok': False, 'code': 'session_ended',
            'error': f'The agy ACP host ended ({reason}).',
        }

    def _close_sock(self):
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass

    def _send_payload(self, payload, deadline, entry):
        """Write ``payload`` using nonblocking MSG_DONTWAIT sends bounded by ``deadline``.
        Each nonblocking send syscall runs under ``self._lock`` so the send result, ``wire_sent``,
        settlement decisions, timer token checks, and socket close are serialized under one lock:
        - ``wire_sent`` is set only after the complete frame (including trailing newline) is written;
        - a partial write leaves ``wire_sent`` False;
        - a non-OSError BaseException raised directly out of ``send()`` (e.g. KeyboardInterrupt)
          marks ``wire_sent`` True because the kernel may already have accepted the complete frame."""
        view = memoryview(payload)
        sent = 0
        with self._write_lock:
            while sent < len(view):
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise TimeoutError('send timed out')
                need_select = False
                with self._lock:
                    if self._closed or self._write_closed:
                        raise BrokenPipeError('host socket closed')
                    try:
                        written = self._sock.send(view[sent:], socket.MSG_DONTWAIT)
                    except BlockingIOError:
                        need_select = True
                    except InterruptedError:
                        continue
                    except OSError:
                        raise
                    except BaseException:
                        entry['wire_sent'] = True
                        raise
                    if not need_select:
                        if written == 0:
                            raise BrokenPipeError('host socket closed')
                        sent += written
                        if sent >= len(view):
                            entry['wire_sent'] = True
                if need_select:
                    try:
                        _, ready, _ = select.select([], [self._sock], [], remaining)
                    except ValueError as exc:
                        raise BrokenPipeError('host socket closed') from exc
                    if not ready:
                        raise TimeoutError('send timed out')

    def _settle_write_closed(self, wire_key, token, reason):
        with self._lock:
            self._write_closed = True
            try:
                self._sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            entry = self._open.get(wire_key)
            if entry is None or entry['token'] != token:
                return
            del self._open[wire_key]
            reply = self._unconfirmed_reply(entry, reason)
        self._cancel_timer(entry)
        entry['reply'] = reply
        entry['event'].set()
        if entry['callback'] is not None:
            try:
                entry['callback'](reply)
            except BaseException:
                pass

    def _on_timeout(self, wire_key, token):
        self._fail_all('request timed out', only_if=(wire_key, token))

    def send(self, op, *, rid=None, on_reply=None, timeout=None, **fields):
        """Validate, encode, start deadline timer, register, and send one request. Returns its request id."""
        if 'id' in fields or 'op' in fields:
            raise ValueError("request fields must not contain 'id' or 'op'")
        if rid is not None and not acp_jsonrpc.is_id(rid):
            raise ValueError(f'invalid request id {rid!r}')
        effective_timeout = self._default_timeout if timeout is None else timeout
        if effective_timeout is not None and effective_timeout <= 0:
            raise ValueError('timeout must be positive')
        with self._lock:
            if rid is None:
                while True:
                    self._next += 1
                    candidate = f'hc{self._next}'
                    key = self._wire_key(candidate)
                    if key not in self._open and key not in self._await:
                        rid = candidate
                        break
        # Encode and verify wire round-trip BEFORE starting timers or registering in _open/_await.
        payload = (json.dumps({**fields, 'id': rid, 'op': op}, separators=(',', ':'), allow_nan=False) + '\n').encode()
        wire_id = acp_jsonrpc.decode(payload)['id']
        if type(wire_id) is not type(rid) or wire_id != rid:
            raise ValueError(f'request id {rid!r} does not round-trip identically through JSON')
        wire_key = self._wire_key(wire_id)
        deadline = None if effective_timeout is None else time.monotonic() + effective_timeout
        with self._lock:
            if wire_key in self._open or wire_key in self._await:
                raise ValueError(f'duplicate request id {rid!r}')
            if isinstance(rid, str) and rid.startswith('hc') and rid[2:].isdigit():
                self._next = max(self._next, int(rid[2:]))
            self._op_seq += 1
            token = self._op_seq
            entry = {'rid': rid, 'op': op, 'token': token, 'wire_sent': False,
                     'event': threading.Event(), 'reply': None, 'callback': on_reply, 'timer': None}
            if self._closed or self._write_closed:
                reason = self._close_reason or 'host socket closed'
                reply = self._unconfirmed_reply(entry, reason)
                entry['reply'] = reply
                entry['event'].set()
                if on_reply is None:
                    self._await[wire_key] = entry
                closed = True
            else:
                # Start the deadline timer BEFORE inserting into _open/_await so a start failure registers nothing.
                if effective_timeout is not None:
                    timer = threading.Timer(effective_timeout, self._on_timeout, args=(wire_key, token))
                    timer.daemon = True
                    timer.start()
                    entry['timer'] = timer
                self._open[wire_key] = entry
                if on_reply is None:
                    self._await[wire_key] = entry
                closed = False
        if closed:
            if on_reply is not None:
                try:
                    on_reply(reply)
                except BaseException:
                    pass
            return rid
        try:
            self._send_payload(payload, deadline, entry)
        except TimeoutError:
            self._fail_all('request timed out', only_if=(wire_key, token))
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self._settle_write_closed(wire_key, token, 'host socket closed')
        except OSError:
            self._fail_all('host socket closed')
        except BaseException:
            self._fail_all('send failed')
            raise
        return rid

    def wait(self, rid, timeout=None):
        wire_key = self._wire_key(rid)
        with self._lock:
            entry = self._await.get(wire_key)
        if entry is None:
            raise KeyError(f'unknown request id {rid!r}')
        effective_timeout = self._default_timeout if timeout is None else timeout
        if not entry['event'].wait(effective_timeout):
            self._on_timeout(wire_key, entry['token'])
            entry['event'].wait(1.0)
        with self._lock:
            if self._await.get(wire_key) is entry:
                del self._await[wire_key]
        return entry['reply']

    def call(self, op, timeout=None, **fields):
        rid = self.send(op, timeout=timeout, **fields)
        return self.wait(rid, timeout=timeout)

    def close(self):
        self._fail_all('closed')

    def _read_loop(self):
        reason = 'host exited'
        try:
            with self._sock.makefile('rb') as stream:
                for raw in stream:
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        msg = acp_jsonrpc.decode(line)
                    except (ValueError, RecursionError):
                        reason = 'invalid host frame'
                        break
                    if not isinstance(msg, dict):
                        reason = 'invalid host frame'
                        break
                    if 'id' in msg and acp_jsonrpc.is_id(msg['id']):
                        wire_key = self._wire_key(msg['id'])
                        with self._lock:
                            entry = self._open.pop(wire_key, None)
                        if entry is not None:
                            self._cancel_timer(entry)
                            entry['reply'] = msg
                            entry['event'].set()
                            if entry['callback'] is not None:
                                entry['callback'](msg)
                    elif 'event' in msg:
                        event = msg['event']
                        if isinstance(event, dict) and event.get('type') == 'session_ended':
                            with self._lock:
                                self._saw_session_ended = True
                        if self._on_event is not None:
                            self._on_event(event)
        except OSError:
            reason = 'host socket closed'
        except BaseException:
            reason = 'client callback failed'
        finally:
            self._fail_all(reason)

    def _fail_all(self, reason, *, only_if=None):
        with self._lock:
            if only_if is not None:
                wire_key, token = only_if
                entry = self._open.get(wire_key)
                if entry is None or entry['token'] != token:
                    return
            # Shut down the socket under self._lock before deciding settlement so no stale timer can close
            # after its token check and no send result can race with settlement.
            self._close_sock()
            already = self._closed
            if not already:
                self._closed = True
                self._close_reason = reason
            self._write_closed = True
            remaining = [(entry, self._unconfirmed_reply(entry, reason)) for entry in self._open.values()]
            self._open.clear()
            emit_ended = not self._saw_session_ended
            self._saw_session_ended = True
        for entry, reply in remaining:
            self._cancel_timer(entry)
            entry['reply'] = reply
            entry['event'].set()
        for entry, reply in remaining:
            if entry['callback'] is not None:
                try:
                    entry['callback'](reply)
                except BaseException:
                    pass
        if emit_ended and self._on_event is not None:
            try:
                self._on_event({'type': 'session_ended', 'reason': reason})
            except BaseException:
                pass
        if not already and self._on_close is not None:
            try:
                self._on_close(reason)
            except BaseException:
                pass


def parse_config(values):
    config = {}
    for item in values or ():
        key, sep, value = item.partition('=')
        if not sep or not key or not value:
            raise SystemExit(f'--config needs KEY=VALUE, not {item!r}')
        config[key] = value
    return config


def _acp_agy_argv(agy, *, credential=None, full_auto=False):
    """Build the agy acp command line. Only adds --dangerously-skip-permissions --sandbox when full_auto is
    requested AND antigravity_provider confirms a working sandbox (DESIGN.md section 4)."""
    import antigravity_provider
    if credential == antigravity_provider.VERTEX:
        argv = [sys.executable, '-I', str(antigravity_provider.VERTEX_LAUNCHER), 'acp', '--disable-telemetry']
    elif credential is None:
        if not agy:
            agy = antigravity_provider.agy_binary()
            if not agy:
                return None
        argv = [os.fspath(agy), 'acp', '--disable-telemetry']
    else:
        raise ValueError('Unsupported Antigravity ACP credential.')
    if full_auto:
        if antigravity_provider.resolve_sandbox(credential, full_auto=True, sleep=time.sleep).get('available') is True:
            argv += ['--dangerously-skip-permissions', '--sandbox']
    return argv


def main(argv=None):
    parser = argparse.ArgumentParser(description='Host one Antigravity, Claude or Codex tab driven over ACP.')
    parser.add_argument('--cwd', required=True)
    parser.add_argument('--resume', help='ACP session id (the agy conversation id) to resume')
    parser.add_argument('--context', help='File with the brief of the chat that /clear ended')
    parser.add_argument('--config', action='append', help='KEY=VALUE, e.g. model=gemini-4-neon; repeatable')
    parser.add_argument('--pane', default=os.environ.get('TMUX_PANE'))
    parser.add_argument('--agent', choices=('antigravity', 'claude', 'codex'), default='antigravity')
    parser.add_argument('--agy', help='agy binary (default: the one Tether finds)')
    parser.add_argument('--credential', choices=('vertex',), default=None,
                        help='Antigravity credential route (default: Google sign-in)')
    parser.add_argument('--full-auto', action='store_true',
                        help='Add --dangerously-skip-permissions --sandbox only when the sandbox is confirmed')
    parser.add_argument('--settings', default=None, help='Override agy settings.json path for trustedWorkspaces check')
    parser.add_argument('--port', type=int, default=int(os.environ.get('MOBILE_TMUX_PORT', '7683')))
    parser.add_argument('--tether-host', default=os.environ.get('MOBILE_TMUX_HOST', '127.0.0.1'))
    parser.add_argument('--server-script', default=str(Path(__file__).resolve().parent / 'server.py'))
    parser.add_argument('--runtime-dir', default=None)
    args = parser.parse_args(argv)
    config = parse_config(args.config)
    if args.agent == 'claude':
        agy_argv = claude_acp.argv()
        if not agy_argv:
            print(claude_acp.NOT_INSTALLED, file=sys.stderr)
            return 2
        if args.full_auto:
            config['mode'] = claude_acp.FULL_AUTO_MODE
    elif args.agent == 'codex':
        agy_argv = codex_acp.argv()
        if not agy_argv:
            print(codex_acp.NOT_INSTALLED, file=sys.stderr)
            return 2
    else:
        agy_argv = _acp_agy_argv(args.agy, credential=args.credential, full_auto=args.full_auto)
    if not agy_argv:
        print('agy is not installed.', file=sys.stderr)
        return 2
    settings_path = args.settings
    if settings_path is None and args.credential == 'vertex':
        import antigravity_provider
        settings_path = str(antigravity_provider.VERTEX_HOME / '.gemini/antigravity-cli/settings.json')
    gate = PeerGate(port=args.port, host=args.tether_host, server_script=args.server_script)
    host = None
    try:
        host = Host(cwd=args.cwd, pane=args.pane, agy_argv=agy_argv, gate=gate,
                    runtime_dir=args.runtime_dir or paths.acp_runtime(), resume=args.resume, config=config,
                    settings=settings_path, agent=args.agent, context=args.context)
        host.install_signals()
        return host.run()
    except BaseException:
        if host is not None:
            host._crash()
        os._exit(3)


if __name__ == '__main__':
    sys.exit(main())

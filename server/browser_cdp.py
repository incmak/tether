"""Loopback-only CDP bridge. Each program owns contexts on Tether's existing Chromium pipe."""
import atexit
import base64
import contextlib
import errno
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import logging
import os
from pathlib import Path
import queue
import re
import secrets
import select
import signal
import socket
import ssl
import struct
import subprocess
import threading
import time
from urllib.parse import quote, urlsplit

import browser
import caller_pane
import file_lock
import paths
import procinfo

LOG = logging.getLogger(__name__)
# 29000-29999 is below Linux (32768+) and macOS (49152+) ephemeral ranges, so outgoing connections never take it.
PORT_BASE = 29000
MAX_MESSAGE = 32 * 1024 * 1024
# One 64 MiB reply frame plus 32 MiB of events behind it.
MAX_QUEUED_BYTES = 96 * 1024 * 1024
MAX_CLIENTS = 8
TAB_LIMIT = 3
# Upper bound for any forwarded CDP command so a stalled renderer/pipe never hangs a client forever (B1530).
COMMAND_TIMEOUT = 60
# Longer bound for Runtime.evaluate / Runtime.callFunctionOn with awaitPromise=True (long user promises or
# waitForFunction). Expiry still closes with 1011 because Playwright rewrites plain CDP errors on Runtime calls
# into "Execution context was destroyed" and retries until the session closes.
AWAIT_PROMISE_TIMEOUT = 300
_AWAIT_PROMISE_METHODS = frozenset({'Runtime.evaluate', 'Runtime.callFunctionOn'})
_DIALOG_UNBLOCK_METHOD = 'Page.handleJavaScriptDialog'
# Chromium answers Page.navigate only when the page commits, so a server that never answers keeps it open after
# Playwright's own navigation timeout. A plain CDP error ends it; a 1011 close would drop the agent's tabs (B1532).
_PLAIN_TIMEOUT_METHODS = frozenset({'Page.navigate'})
ENV_NAMES = ('PLAYWRIGHT_MCP_CDP_ENDPOINT', 'TETHER_CDP_URL')
SESSION_OPTION = '@tether_session'
# Legacy pane-level options recognized only during the one-time startup migration (never inherited).
MIGRATE_PANE_OPTIONS = frozenset(('@project_rev', '@tether_role', '@tether_helper'))
_SESSION_ID = re.compile(r'\$\d+')
_PANE_ID = re.compile(r'%\d+')
_TARGET_ID = re.compile(r'[\$%]\d+')
TAB_ERROR = 'Tab limit (3) for this agent. Close a tab first.'
CONFIG = paths.CONFIG / 'agent-browser.json'
SERVICE = 'tether-agent-browser'
PROOF_NONCE = re.compile(r'[0-9a-f]{64}')
OWNED_ELSEWHERE = 'Another Tether server owns the agent browser.'
PROOF_IDLE = 10  # seconds a connection stays open after a proof, for the request with the token
# A restart rebinds at once (SO_REUSEADDR), so a busy saved port means a live listener: often a process that is
# still exiting. Wait this long for it before the proxy uses another port for this run (B1392).
PORT_WAIT = 5.0


def _read_text(path):
    return procinfo.read_text(path)


def _pane_list(timeout):
    return subprocess.check_output([paths.TMUX, 'list-panes', '-a', '-F', '#{pane_id} #{pane_pid}'],
                                   text=True, timeout=timeout)


def _darwin_peer_pane(peer_port, server_port, pane_reader, clock, uid):
    deadline = clock() + 2
    uid = os.getuid() if uid is None else uid
    try:
        if clock() >= deadline:
            return None
        pid = procinfo.socket_owner(peer_port, server_port, uid)
        if not pid or clock() >= deadline:
            return None
        panes = {}
        for line in pane_reader(max(.01, deadline - clock())).splitlines():
            parts = line.split()
            if len(parts) == 2 and re.fullmatch(r'%\d+', parts[0]):
                panes[int(parts[1])] = parts[0]
        visited = set()
        while pid > 0 and pid not in visited and clock() < deadline:
            if pid in panes:
                return panes[pid]
            visited.add(pid)
            pid = procinfo.parent(pid)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        pass
    return None


def peer_pane(peer_port, server_port, *, read_text=_read_text, list_dir=procinfo.list_dir,
              read_link=procinfo.read_link, uid_of=procinfo.uid_of,
              pane_reader=_pane_list, clock=time.monotonic, uid=None):
    """Resolve the client's socket inode, then its process ancestors, within two seconds.
    All /proc and tmux readers are injectable; no process or terminal is changed."""
    if procinfo.DARWIN:
        return _darwin_peer_pane(peer_port, server_port, pane_reader, clock, uid)
    deadline = clock() + 2
    uid = os.getuid() if uid is None else uid

    def check():
        if clock() >= deadline:
            raise TimeoutError

    try:
        inode = procinfo.tcp_socket_inode(peer_port, server_port, uid, procinfo.ROOT, read=read_text, check=check)
        if not inode:
            return None
        pid = procinfo.pid_with_socket(inode, uid, procinfo.ROOT, ls=list_dir, link=read_link,
                                       owner=uid_of, check=check)
        if not pid or clock() >= deadline:
            return None
        panes = {}
        for line in pane_reader(max(.01, deadline - clock())).splitlines():
            parts = line.split()
            if len(parts) == 2 and re.fullmatch(r'%\d+', parts[0]):
                panes[int(parts[1])] = parts[0]
        return procinfo.pane_for_pid(
            pid, panes, lambda n: procinfo.stat_parent(read_text(f'{procinfo.ROOT}/{n}/stat')), check)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        pass
    return None


def load_config(path, write=True):
    """write=False never writes the file: a server reads it once before start() holds the owner lock."""
    try:
        config = json.loads(path.read_text())
        if (type(config.get('enabled')) is not bool or type(config.get('port')) is not int
                or not 0 < config['port'] < 65536 or not isinstance(config.get('token'), str)
                or not re.fullmatch(r'[A-Za-z0-9_-]{43}', config['token'])):
            raise ValueError('Invalid agent browser config.')
        if write:  # never change the file before this server holds the owner lock
            path.parent.chmod(0o700)
            path.chmod(0o600)
        if not PORT_BASE <= config['port'] < PORT_BASE + 1000:
            config['port'] = PORT_BASE + secrets.randbelow(1000)
            if write:
                save_config(path, config)
        return config
    except FileNotFoundError:
        config = {'enabled': True, 'port': PORT_BASE + secrets.randbelow(1000), 'token': secrets.token_urlsafe(32)}
        if write:
            save_config(path, config)
        return config


def proof(token, nonce, port):
    """HMAC-SHA256(token, "<nonce>:<port>"), hex. A listener shows that it holds the token, for this port, before
    a client sends the token to it (B1392). agent_browser_cli.py and ui/browser_test_helper.cjs check it."""
    return hmac.new(token.encode(), f'{nonce}:{port}'.encode(), hashlib.sha256).hexdigest()


def save_config(path, config):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    temporary = path.with_name(path.name + '.' + secrets.token_hex(8))
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as handle:
            json.dump(config, handle)
            handle.write('\n')
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class GrantPaused(browser.BrowserError):
    """The pane has a live signed-in grant, but Tether cannot confirm its chat now. Refuse: the Test browser would
    run the agent's commands in the wrong browser."""

    def __init__(self):
        super().__init__('Signed-in browser access is paused: Tether cannot confirm that this tab still shows the chat '
                         'that got the access. Nothing ran in another browser. Try again in 10 seconds. If the chat '
                         'changed, the access ends and the browser tools return to the Test browser.')


class WebSocketError(Exception):
    def __init__(self, code):
        self.code = code


def _exact(stream, size):
    data = bytearray()
    while len(data) < size:
        chunk = stream.read(size - len(data))
        if not chunk:
            raise EOFError
        data.extend(chunk)
    return bytes(data)


def frame(opcode, data=b''):
    size = len(data)
    header = bytes([0x80 | opcode])
    if size < 126:
        header += bytes([size])
    elif size < 65536:
        header += b'\x7e' + struct.pack('!H', size)
    else:
        header += b'\x7f' + struct.pack('!Q', size)
    return header + data


def websocket_messages(stream, send, limit=MAX_MESSAGE):
    """Read masked RFC 6455 text messages. Control frames may interrupt fragments."""
    parts, total, fragmented = [], 0, False
    while True:
        first, second = _exact(stream, 2)
        final, opcode = bool(first & 0x80), first & 0x0f
        if first & 0x70 or not second & 0x80:
            raise WebSocketError(1002)
        size = second & 0x7f
        if size == 126:
            size = struct.unpack('!H', _exact(stream, 2))[0]
            if size < 126:
                raise WebSocketError(1002)
        elif size == 127:
            size = struct.unpack('!Q', _exact(stream, 8))[0]
            if size < 65536 or size >> 63:
                raise WebSocketError(1002)
        if opcode >= 8:
            if not final or size > 125 or opcode not in (8, 9, 10):
                raise WebSocketError(1002)
        elif opcode not in (0, 1) or (opcode == 0) != fragmented:
            raise WebSocketError(1002 if opcode != 2 else 1003)
        elif total + size > limit:
            raise WebSocketError(1009)
        mask = _exact(stream, 4)
        data = _exact(stream, size)
        data = bytes(value ^ mask[index % 4] for index, value in enumerate(data))
        if opcode == 8:
            if len(data) == 1:
                raise WebSocketError(1002)
            if data:
                code = struct.unpack('!H', data[:2])[0]
                if code < 1000 or code >= 5000 or code in (1004, 1005, 1006, 1015) or 1016 <= code < 3000:
                    raise WebSocketError(1002)
                try:
                    data[2:].decode('utf-8')
                except UnicodeDecodeError:
                    raise WebSocketError(1007) from None
            send(8, data)
            return
        if opcode == 9:
            send(10, data)
        elif opcode < 8:
            parts.append(data)
            total += size
            fragmented = not final
            if final:
                try:
                    yield b''.join(parts).decode('utf-8')
                except UnicodeDecodeError:
                    raise WebSocketError(1007) from None
                parts, total = [], 0


class Transport:
    """A writer thread keeps slow programs off the shared pipe's reader thread."""
    def __init__(self, sock):
        self.sock = sock
        self.lock = threading.Lock()
        self.out = queue.Queue()
        self.pending_bytes = 0
        self.closed = False
        self.writer = threading.Thread(target=self._write, daemon=True, name='agent-cdp-writer')
        self.writer.start()

    def send(self, opcode, data=b''):
        if self.closed:
            return
        data = frame(opcode, data)
        with self.lock:
            if self.closed:
                return
            if not self.pending_bytes or self.pending_bytes + len(data) <= MAX_QUEUED_BYTES:
                self.pending_bytes += len(data)
                self.out.put_nowait(data)
                return
        self.abort()

    def message(self, message):
        try:
            data = json.dumps(message, ensure_ascii=False).encode('utf-8')
        except UnicodeEncodeError:
            # JSON can carry a lone surrogate only as an escape.
            data = json.dumps(message).encode()
        self.send(1, data)

    def close(self, code=1000, reason=''):
        text = reason.encode('utf-8')[:123].decode('utf-8', errors='ignore').encode('utf-8')
        self.send(8, struct.pack('!H', code) + text)

    def abort(self):
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _write(self):
        try:
            while not self.closed:
                try:
                    data = self.out.get(timeout=.5)
                except queue.Empty:
                    continue
                remaining = memoryview(data)
                deadline = time.monotonic() + 30
                while remaining and not self.closed:
                    left = deadline - time.monotonic()
                    if left <= 0 or not select.select([], [self.sock], [], left)[1]:
                        raise TimeoutError('WebSocket write timed out.')
                    try:
                        # TLS sockets reject MSG_DONTWAIT. Their existing read/write timeout
                        # bounds sends; raw loopback sockets retain nonblocking writes.
                        written = (self.sock.send(remaining) if isinstance(self.sock, ssl.SSLSocket)
                                   else self.sock.send(remaining, socket.MSG_DONTWAIT))
                    except BlockingIOError:
                        continue
                    if not written:
                        raise OSError('WebSocket closed.')
                    remaining = remaining[written:]
                with self.lock:
                    self.pending_bytes -= len(data)
                if data[0] & 0x0f == 8:
                    break
        except OSError:
            pass
        finally:
            self.abort()


SCOPED = {'Browser.setDownloadBehavior', 'Browser.grantPermissions', 'Browser.resetPermissions',
          'Storage.getCookies', 'Storage.setCookies', 'Storage.clearCookies'}
TARGET_COMMANDS = {'Target.attachToTarget', 'Target.closeTarget', 'Target.activateTarget', 'Target.getTargetInfo'}
AS_IS = {'Browser.getVersion', 'Browser.getWindowForTarget', 'Browser.setWindowBounds', 'Browser.getWindowBounds',
         'Target.setAutoAttach', 'Target.setDiscoverTargets', 'SystemInfo.getInfo', 'Runtime.runIfWaitingForDebugger'}
SWALLOWED = {'Browser.close', 'Browser.crash', 'Browser.crashGpuProcess'}


class AgentClient:
    def __init__(self, proxy, transport, pane, *, via_mcp=False):
        self.proxy, self.transport, self.pane = proxy, transport, pane
        self.via_mcp = via_mcp
        self.since = time.time()
        self.lock = threading.RLock()
        self.conn = None
        self.root = self.default = None
        self.contexts = set()
        self.created_contexts = set()
        self.sessions = {}  # child session -> target id
        self.session_parents = {}  # auto-attached child session -> the session it was attached from
        self.emulation = {}  # target -> successful viewport commands; guarded by Browser.lock
        self.targets = {}  # live owned targets
        self.known_targets = set()  # retain ids until disconnect to filter destruction events
        self.pending_pages = 0
        self.closed = False
        self._aborted = False
        self.disconnect_requested = False
        self.command_timeout = COMMAND_TIMEOUT
        self.await_promise_timeout = AWAIT_PROMISE_TIMEOUT
        self._clock = time.monotonic
        self._pending = {}  # pipe ident -> (deadline, timeout, session, method, on_timeout)
        self._dialog_sessions = set()  # CDP session ids paused by an open JS dialog
        self._pending_wake = threading.Condition(self.lock)
        self._reaper = None
        self._timed_out = False

    def _timeout_for(self, method, params):
        base = self.command_timeout
        if not base or base <= 0:
            return 0
        if method in _AWAIT_PROMISE_METHODS and isinstance(params, dict) and params.get('awaitPromise') is True:
            extra = self.await_promise_timeout
            return max(base, extra) if extra and extra > 0 else base
        return base

    def _paused_locked(self, session, method):
        """A dialog blocks the frame that opened it, but Chromium reports it only on the page's session. So an open
        dialog pauses the page's session and every session below it: cross-site iframes and workers (B1532)."""
        if method == _DIALOG_UNBLOCK_METHOD:
            return False
        seen = set()
        while session is not None and session not in seen:
            if session in self._dialog_sessions:
                return True
            seen.add(session)
            session = self.session_parents.get(session)
        return False

    def _rearm_session_locked(self, session, *, gone=False):
        """The session's dialog closed, or the session is gone: commands that it paused get their full time again."""
        paused = [ident for ident, entry in self._pending.items() if self._paused_locked(entry[2], entry[3])]
        self._dialog_sessions.discard(session)
        if gone:
            self.session_parents.pop(session, None)
        now = self._clock()
        rearmed = False
        for ident in paused:
            _deadline, timeout, entry_session, method, on_timeout = self._pending[ident]
            if not self._paused_locked(entry_session, method):
                self._pending[ident] = (now + timeout, timeout, entry_session, method, on_timeout)
                rearmed = True
        if rearmed:
            self._pending_wake.notify()

    def disconnect(self, code=1000, reason=''):
        with self.lock:
            self.disconnect_requested = True
            transport = self.transport
        if transport:
            transport.close(code, reason)
            abort = getattr(transport, 'abort', None)
            if abort:
                timer = threading.Timer(1, abort)
                timer.daemon = True
                timer.start()

    def open(self):
        self.proxy.browser.ensure()
        available, reason = self.proxy.availability()
        if not available:
            raise browser.BrowserError(reason)
        self.conn = self.proxy.browser.conn
        self.root = self.conn.call('Target.attachToBrowserTarget')['sessionId']
        self.conn.register_sink(self.root, self.event)
        self.default = self.conn.call('Target.createBrowserContext', {'disposeOnDetach': True}, self.root)['browserContextId']
        with self.lock:
            self.contexts.add(self.default)

    def error(self, message, text, code=-32000):
        reply = {'id': message.get('id'), 'error': {'code': code, 'message': text}}
        if message.get('sessionId'):
            reply['sessionId'] = message['sessionId']
        self.transport.message(reply)

    def handle(self, message):
        if (not isinstance(message, dict) or type(message.get('id')) is not int
                or not isinstance(message.get('method'), str) or not isinstance(message.get('params', {}), dict)):
            self.error(message if isinstance(message, dict) else {}, 'Invalid CDP request.', -32600)
            return
        method = message['method']
        params = dict(message.get('params') or {})
        session = message.get('sessionId')
        with self.lock:
            if self.closed:
                return
            if session and session not in self.sessions:
                self.error(message, 'That session belongs to another agent.')
                return
            root = not session
            if root:
                if method in SWALLOWED:
                    self.transport.message({'id': message['id'], 'result': {}})
                    return
                if method == 'Target.attachToBrowserTarget':
                    self.error(message, 'Not allowed through Tether.', -32601)
                    return
                if method == 'Target.createTarget':
                    context = params.setdefault('browserContextId', self.default)
                    if context not in self.contexts:
                        self.error(message, 'That context belongs to another agent.')
                        return
                    pages = sum(info.get('type') == 'page' for info in self.targets.values())
                    if pages + self.pending_pages >= TAB_LIMIT:
                        self.error(message, TAB_ERROR)
                        return
                    self.pending_pages += 1
                elif method in SCOPED or method == 'Target.disposeBrowserContext':
                    if method in SCOPED:
                        params.setdefault('browserContextId', self.default)
                    if params.get('browserContextId') not in self.contexts:
                        self.error(message, 'That context belongs to another agent.')
                        return
                elif method in TARGET_COMMANDS:
                    # Playwright uses the browser session's implicit target as an auto-attach barrier.
                    implicit_browser = method == 'Target.getTargetInfo' and 'targetId' not in params
                    if not implicit_browser and params.get('targetId') not in self.targets:
                        self.error(message, 'That target belongs to another agent.')
                        return
                    if method == 'Target.attachToTarget' and params.get('flatten') is not True:
                        self.error(message, 'Use flattened sessions through Tether.')
                        return
                elif method not in AS_IS | {'Target.getTargets', 'Target.getBrowserContexts', 'Target.createBrowserContext'}:
                    self.proxy.log_denied(method)
                    self.error(message, 'Not allowed through Tether.', -32601)
                    return
        target = self.sessions.get(session)
        slot = browser.AGENT_EMULATION.get(method) if session else None
        live_page = session and self.proxy.browser.container is not None and self.targets.get(target, {}).get('type') == 'page'
        if slot or (live_page and 'metrics' not in self.emulation.get(target, {})):
            # Serialize these commands with panel handoffs. Never wait with self.lock held: the reader uses it.
            with self.proxy.browser.lock:
                tab = self.proxy.browser.tabs.get(target)
                user_controls_viewport = tab is not None and tab.controller == 'user'
                if slot and user_controls_viewport:
                    self.error(message, "The user controls this tab's viewport. Return control to the agent first.")
                    return
                try:
                    saved = self.emulation.get(target, {})
                    if live_page and not user_controls_viewport and slot != 'metrics' and 'metrics' not in saved:
                        # Initialize before the agent can inspect the page or take its first screenshot.
                        self.conn.call(*browser.LIVE_AGENT_METRICS, session=session)
                        self.emulation.setdefault(target, {})['metrics'] = browser.AGENT_DEFAULTS['metrics']
                    if slot:
                        if live_page and method == 'Emulation.clearDeviceMetricsOverride':
                            result = browser.reset_live_agent_metrics(self.conn, session)
                        else:
                            result = self.conn.call(method, params, session)
                        self.emulation.setdefault(target, {})[slot] = (method, params)
                        self.transport.message({'id': message['id'], 'sessionId': session, 'result': result})
                except browser.BrowserError as exc:
                    self.error(message, str(exc))
                    return
            if slot:
                return
        outgoing = dict(message, params=params, sessionId=session or self.root)
        is_create = root and method == 'Target.createTarget'
        completed = threading.Event() if is_create else None
        state = {'done': False, 'ident': None}

        def answered(reply):
            with self.lock:
                if state['done']:
                    return
                state['done'] = True
                if state['ident'] is not None:
                    self._pending.pop(state['ident'], None)
            try:
                self.reply(message, params, root, reply)
            finally:
                if completed:
                    completed.set()

        def on_timeout(pipe_ident):
            cancel = getattr(self.conn, 'cancel', None)
            if callable(cancel) and not cancel(pipe_ident):
                return
            with self.lock:
                if state['done'] or self.closed:
                    return
                state['done'] = True
                transport = self.transport
            if not transport:
                return
            if method in _PLAIN_TIMEOUT_METHODS:
                self.error(message, f'Tether browser timed out waiting for Chromium ({method}). The page did not answer. '
                                    'Retry or open another page.')
                return
            self.error(message, f'Tether browser timed out waiting for Chromium ({method}). Tether closes this connection '
                                'and its tabs. Retry to open a new one.')
            with self.lock:
                first, self._timed_out = not self._timed_out, True
            if first:  # several commands can expire together; one close frame is enough
                transport.close(1011, f'Timed out waiting for Chromium ({method}).')

        try:
            ident = self.conn.forward(outgoing, answered)
            timeout = self._timeout_for(method, params)
            if not is_create and timeout and timeout > 0:
                with self.lock:
                    state['ident'] = ident
                    if not state['done'] and not self.closed:
                        if self._reaper is None:
                            self._reaper = threading.Thread(target=self._reap_timeouts, daemon=True, name='agent-cdp-timeout')
                            self._reaper.start()
                        self._pending[ident] = (self._clock() + timeout, timeout, session, method, on_timeout)
                        self._pending_wake.notify()
            # Serialize page creation per client so discovery events and pending commands cannot double-count a tab.
            if completed and not completed.wait(browser.CALL_TIMEOUT):
                cancel = getattr(self.conn, 'cancel', None)
                if callable(cancel):
                    cancel(ident)
                with self.lock:
                    if not state['done']:
                        state['done'] = True
                        self.pending_pages -= 1
                if self.transport:
                    self.transport.close(1011, 'Timed out opening a browser tab.')
        except browser.BrowserError:
            with self.lock:
                if not state['done']:
                    state['done'] = True
                    if is_create:
                        self.pending_pages -= 1
            if self.transport:
                self.transport.close(1011, 'The browser stopped.')

    def _reap_timeouts(self):
        while True:
            expired = []
            with self.lock:
                while not self.closed and not self._pending:
                    self._pending_wake.wait()
                if self.closed:
                    self._pending.clear()
                    return
                now = self._clock()
                next_deadline = None
                for ident, entry in list(self._pending.items()):
                    deadline, _timeout, entry_session, entry_method, _on_timeout = entry
                    if self._paused_locked(entry_session, entry_method):
                        continue
                    if deadline <= now:
                        expired.append((ident, self._pending.pop(ident)))
                    elif next_deadline is None or deadline < next_deadline:
                        next_deadline = deadline
                if not expired:
                    if next_deadline is None:
                        self._pending_wake.wait()
                    else:
                        self._pending_wake.wait(max(0.001, next_deadline - now))
                    continue
            for ident, (_, _, _, _, on_timeout) in expired:
                on_timeout(ident)

    def reply(self, original, params, root, reply):
        method = original['method']
        result = dict(reply.get('result') or {})
        foreground = None
        with self.lock:
            if root and method == 'Target.createTarget':
                self.pending_pages -= 1
            if 'error' not in reply and root:
                if method == 'Target.createBrowserContext':
                    context = result['browserContextId']
                    self.contexts.add(context)
                    self.created_contexts.add(context)
                    if self.closed:
                        self.conn.send('Target.disposeBrowserContext', {'browserContextId': context}, self.root)
                elif method == 'Target.getBrowserContexts':
                    result['browserContextIds'] = [c for c in result.get('browserContextIds', []) if c in self.created_contexts]
                elif method == 'Target.getTargets':
                    infos = [info for info in result.get('targetInfos', []) if info.get('browserContextId') in self.contexts]
                    for info in infos:
                        self.remember(info)
                    result['targetInfos'] = infos
                elif method == 'Target.createTarget':
                    self.remember({'targetId': result['targetId'], 'type': 'page', 'browserContextId': params['browserContextId']})
                    if params.get('background') is not True:
                        foreground = result['targetId']
                elif method == 'Target.activateTarget':
                    foreground = params['targetId']
                elif method == 'Target.attachToTarget':
                    self.sessions[result['sessionId']] = params['targetId']
                    self.conn.register_sink(result['sessionId'], self.event)
                elif method == 'Target.disposeBrowserContext':
                    context = params['browserContextId']
                    self.contexts.discard(context)
                    self.created_contexts.discard(context)
            elif 'error' not in reply and method == 'Page.bringToFront':
                foreground = self.sessions.get(original.get('sessionId'))
            if self.closed:
                return
        if foreground is not None:
            self.proxy.browser.agent_front(foreground)
        outgoing = {'id': original['id']}
        outgoing.update(error=reply['error']) if 'error' in reply else outgoing.update(result=result)
        if original.get('sessionId'):
            outgoing['sessionId'] = original['sessionId']
        self.transport.message(outgoing)

    def remember(self, info):
        target = info['targetId']
        previous = self.targets.get(target, {})
        self.targets[target] = dict(previous, **info)
        self.known_targets.add(target)

    def target_event(self, method, params):
        """Global discovery updates ownership before browser-level sessions see those events."""
        with self.lock:
            if self.closed:
                return
            info = params.get('targetInfo') or {}
            target = info.get('targetId') or params.get('targetId')
            if method in ('Target.targetCreated', 'Target.targetInfoChanged') and info.get('browserContextId') in self.contexts:
                is_new = target not in self.targets
                if is_new and info.get('type') == 'page' and sum(t.get('type') == 'page' for t in self.targets.values()) >= TAB_LIMIT:
                    self.conn.send('Target.closeTarget', {'targetId': target}, self.root)
                    return
                self.remember(info)
                if method == 'Target.targetCreated' and info.get('type') == 'page':
                    threading.Thread(target=self.proxy.browser.adopt_agent, args=(info, self),
                                     daemon=True, name='agent-tab-adopt').start()
            elif method == 'Target.targetDestroyed':
                self.targets.pop(target, None)

    def event(self, message):
        params = message.get('params') or {}
        method = message['method']
        parent = message.get('sessionId')
        with self.lock:
            if self.closed:
                return
            if method == 'Target.attachedToTarget':
                info = params.get('targetInfo') or {}
                child = params.get('sessionId')
                over_limit = (info.get('type') == 'page' and info.get('targetId') not in self.targets
                              and sum(t.get('type') == 'page' for t in self.targets.values()) >= TAB_LIMIT)
                if info.get('browserContextId') not in self.contexts or over_limit:
                    if params.get('waitingForDebugger'):
                        self.conn.send('Runtime.runIfWaitingForDebugger', session=child)
                    self.conn.send('Target.detachFromTarget', {'sessionId': child}, parent)
                    if over_limit:
                        self.conn.send('Target.closeTarget', {'targetId': info['targetId']}, self.root)
                    return
                self.remember(info)
                self.sessions[child] = info['targetId']
                self.session_parents[child] = parent
                self.conn.register_sink(child, self.event)
            elif method in ('Target.targetCreated', 'Target.targetInfoChanged'):
                info = params.get('targetInfo') or {}
                self.target_event(method, params)
                if info.get('browserContextId') not in self.contexts or info.get('targetId') not in self.targets:
                    return
            elif method == 'Target.targetDestroyed':
                if params.get('targetId') not in self.known_targets:
                    return
                destroyed_target = params.get('targetId')
                self.targets.pop(destroyed_target, None)
                for sid, tid in list(self.sessions.items()):
                    if tid == destroyed_target:
                        self._rearm_session_locked(sid)
            elif method == 'Target.detachedFromTarget':
                child = params.get('sessionId')
                if child not in self.sessions:
                    return
                self.sessions.pop(child)
                self._rearm_session_locked(child, gone=True)
                self.conn.unregister_sink(child)
            elif method == 'Page.javascriptDialogOpening' and parent:
                self._dialog_sessions.add(parent)
            elif method == 'Page.javascriptDialogClosed' and parent:
                self._rearm_session_locked(parent)
            outgoing = dict(message)
            if parent == self.root:
                outgoing.pop('sessionId', None)
        self.transport.message(outgoing)

    def cleanup(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            pending_idents = list(self._pending)
            self._pending.clear()
            self._dialog_sessions.clear()
            self._pending_wake.notify_all()
            contexts = list(self.contexts)
            sessions = [self.root, *self.sessions]
        if self.conn:
            cancel = getattr(self.conn, 'cancel', None)
            if callable(cancel):
                for ident in pending_idents:
                    cancel(ident)
            for session in sessions:
                self.conn.unregister_sink(session)
            for context in contexts:
                try:
                    self.conn.call('Target.disposeBrowserContext', {'browserContextId': context}, self.root, timeout=3)
                except browser.BrowserError:
                    pass
            if self.root:
                try:
                    self.conn.call('Target.detachFromTarget', {'sessionId': self.root}, timeout=3)
                except browser.BrowserError:
                    pass
        with self.proxy.lock:
            self.proxy.clients.discard(self)


class Proxy:
    def __init__(self, the_browser=None, config_path=CONFIG, notifier=lambda *args, **kwargs: None,
                 env_runner=subprocess.run, pane_finder=peer_pane, caller_check=caller_pane.verify,
                 pane_locator=caller_pane.locate, clock=time.monotonic, sleep=time.sleep):
        self.browser = the_browser or browser.BROWSER
        if self.browser.signed:
            raise ValueError('Agents cannot access the signed-in browser.')
        self.config_path = Path(config_path)
        self.config = load_config(self.config_path, write=False)  # start() loads it again under the owner lock
        self.notifier, self.env_runner, self.pane_finder = notifier, env_runner, pane_finder
        self.caller_check, self.pane_locator = caller_check, pane_locator
        self.clock, self.sleep = clock, sleep
        self.port_wait = PORT_WAIT
        # config['port'] is the home port that every start binds first; self.port is where this run listens.
        # owner: None before start, then whether this process holds the config lock and may publish the endpoint.
        self.port = self.owner = self.owner_lock = None
        self.lock = threading.RLock()
        self.env_lock = threading.Lock()  # orders tmux env writes against stop()
        self.clients = set()
        self.asks = []
        self.denied = set()
        self.major = None
        self.httpd = self.thread = None
        self.stopped = False
        self._migrated = False
        self.signed_access = None
        self.browser.agent_proxy = self
        if self.browser.product:
            self.version_checked(self.browser.product, publish=False)  # start() publishes once it owns the config

    @property
    def live_port(self):
        return self.port or self.config['port']  # where this run listens; the Host check and pane lookup use it

    @property
    def url(self):
        return 'ws://127.0.0.1:%d/cdp/%s' % (self.live_port, self.config['token'])

    @property
    def cdp_endpoint(self):
        # Playwright strips query params from WebSocket errors and call logs (stripQueryParams),
        # so putting the token in ?token= keeps ONE env var without leaking the token on failures.
        return 'ws://127.0.0.1:%d/cdp?token=%s' % (self.live_port, self.config['token'])

    def availability(self):
        if not self.config['enabled']:
            return False, 'Agent browser is disabled.'
        if not self.browser.chrome_finder():
            return False, 'No Chromium found.'
        if self.major is not None and self.major < 120:
            return False, 'Chromium 120 or newer is required.'
        return True, ''

    def version_checked(self, product, publish=True):
        found = re.search(r'/(\d+)', product)
        self.major = int(found.group(1)) if found else 0
        if publish:
            self.sync_env()

    def _all_session_ids(self, run=None):
        """Return ordered unique valid tmux $N session ids on the server."""
        runner = self.env_runner if run is None else run
        try:
            result = runner(
                [paths.TMUX, 'list-sessions', '-F', '#{session_id}'],
                check=False, capture_output=True, text=True, timeout=2,
            )
        except (OSError, subprocess.SubprocessError):
            return []
        if getattr(result, 'returncode', 1) != 0 or not isinstance(getattr(result, 'stdout', None), str):
            return []
        sessions, seen = [], set()
        for line in result.stdout.splitlines():
            sid = line.strip()
            if _SESSION_ID.fullmatch(sid) and sid not in seen:
                seen.add(sid)
                sessions.append(sid)
        return sessions

    def _session_option(self, sid, option, run=None):
        """Read one session-scoped option without inheritance (show-options -t $N -v, never formats or -A)."""
        runner = self.env_runner if run is None else run
        try:
            result = runner(
                [paths.TMUX, 'show-options', '-t', sid, '-v', option],
                check=False, capture_output=True, text=True, timeout=2,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if getattr(result, 'returncode', 1) != 0 or not isinstance(getattr(result, 'stdout', None), str):
            return None
        return result.stdout.strip()

    def _pane_has_tether_option(self, pane_id, run=None):
        """True when pane_id carries a pane-level (non-inherited) legacy Tether option."""
        runner = self.env_runner if run is None else run
        try:
            result = runner(
                [paths.TMUX, 'show-options', '-p', '-t', pane_id],
                check=False, capture_output=True, text=True, timeout=2,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        if getattr(result, 'returncode', 1) != 0 or not isinstance(getattr(result, 'stdout', None), str):
            return False
        for line in result.stdout.splitlines():
            name, sep, value = line.partition(' ')
            if name in MIGRATE_PANE_OPTIONS and sep and value.strip().strip('"\''):
                return True
        return False

    def migrate_sessions(self, run=None):
        """One-time startup migration: mark existing Tether sessions with session-scoped @tether_session 1.

        Reads only non-inherited session-level @project and pane-level @project_rev/@tether_role/@tether_helper
        so global -g/-gw options can never mark an unrelated session (B1447 r1 A1).
        """
        with self.env_lock:
            if self._migrated or self.owner is False or self.stopped:
                return
            self._migrated = True
            all_sessions = self._all_session_ids(run=run)
            if not all_sessions:
                return
            unmarked = [sid for sid in all_sessions if self._session_option(sid, SESSION_OPTION, run=run) != '1']
            if not unmarked:
                return
            to_mark = []
            need_pane_check = set()
            for sid in unmarked:
                if self._session_option(sid, '@project', run=run):
                    to_mark.append(sid)
                else:
                    need_pane_check.add(sid)
            if need_pane_check:
                runner = self.env_runner if run is None else run
                try:
                    panes = runner(
                        [paths.TMUX, 'list-panes', '-a', '-F', '#{session_id}\t#{pane_id}'],
                        check=False, capture_output=True, text=True, timeout=2,
                    )
                except (OSError, subprocess.SubprocessError):
                    panes = None
                if (panes is not None and getattr(panes, 'returncode', 1) == 0
                        and isinstance(getattr(panes, 'stdout', None), str)):
                    for line in panes.stdout.splitlines():
                        parts = line.split('\t')
                        if len(parts) != 2:
                            continue
                        sid, pane_id = parts
                        if sid not in need_pane_check or not _PANE_ID.fullmatch(pane_id):
                            continue
                        if self._pane_has_tether_option(pane_id, run=run):
                            to_mark.append(sid)
                            need_pane_check.discard(sid)
            if to_mark:
                lines = [f'set-option -t {sid} {SESSION_OPTION} 1' for sid in to_mark]
                runner = self.env_runner if run is None else run
                try:
                    runner(
                        [paths.TMUX, 'source-file', '-'],
                        input='\n'.join(lines) + '\n',
                        text=True, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2,
                    )
                except (OSError, subprocess.SubprocessError):
                    LOG.warning('Could not migrate existing Tether tmux sessions')

    def _list_sessions(self, run=None):
        """Return (tether_sessions, all_sessions), classifying ONLY by non-inherited session @tether_session."""
        all_sessions = self._all_session_ids(run=run)
        tether = [sid for sid in all_sessions if self._session_option(sid, SESSION_OPTION, run=run) == '1']
        return tether, all_sessions

    def live_env(self):
        """Current browser env mapping when this proxy owns the config and is available, else {}."""
        with self.env_lock:
            if self.owner is False or self.stopped or not self.availability()[0]:
                return {}
            return {
                'PLAYWRIGHT_MCP_CDP_ENDPOINT': self.cdp_endpoint,
                'TETHER_CDP_URL': self.url,
            }

    def sync_env(self, clear=False):
        with self.env_lock:
            # Another Tether server publishes this config's endpoint; never set or clear it from here. After stop()
            # starts, only its own clear runs: a late browser callback must not publish to the next owner's tabs.
            if self.owner is False or (self.stopped and not clear):
                return
            available = not clear and self.availability()[0]
            tether_sessions, all_sessions = self._list_sessions()
            # Always clear any legacy global tmux entries so unrelated tmux sessions never inherit the token,
            # and pass all set-environment values via stdin (source-file -) so no token ever appears on argv (B1447).
            lines = [f'set-environment -gu {name}' for name in ENV_NAMES]
            if available:
                values = {
                    'PLAYWRIGHT_MCP_CDP_ENDPOINT': self.cdp_endpoint,
                    'TETHER_CDP_URL': self.url,
                }
                for sid in tether_sessions:
                    for name in ENV_NAMES:
                        lines.append(f'set-environment -t {sid} {name} {_tmux_quote(values[name])}')
            else:
                for sid in all_sessions:
                    for name in ENV_NAMES:
                        lines.append(f'set-environment -t {sid} -u {name}')
            try:
                self.env_runner(
                    [paths.TMUX, 'source-file', '-'],
                    input='\n'.join(lines) + '\n',
                    text=True, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2,
                )
            except (OSError, subprocess.SubprocessError):
                LOG.warning('Could not update tmux environment for agent browser')

    def sync_session(self, target, run=None, mark=True):
        """Mark one Tether session ($N or %N) and sync its browser env via stdin (never argv or global env)."""
        if not isinstance(target, str) or not _TARGET_ID.fullmatch(target):
            return
        with self.env_lock:
            if self.owner is False or self.stopped:
                return
            available = self.availability()[0]
            lines = []
            if mark:
                lines.append(f'set-option -t {target} {SESSION_OPTION} 1')
            if available:
                values = {
                    'PLAYWRIGHT_MCP_CDP_ENDPOINT': self.cdp_endpoint,
                    'TETHER_CDP_URL': self.url,
                }
                for name in ENV_NAMES:
                    lines.append(f'set-environment -t {target} {name} {_tmux_quote(values[name])}')
            else:
                for name in ENV_NAMES:
                    lines.append(f'set-environment -t {target} -u {name}')
            if not lines:
                return
            runner = self.env_runner if run is None else run
            try:
                runner(
                    [paths.TMUX, 'source-file', '-'],
                    input='\n'.join(lines) + '\n',
                    text=True, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2,
                )
            except (OSError, subprocess.SubprocessError):
                LOG.warning('Could not update tmux session environment for %s', target)

    def save(self):
        # Until stop() revokes ownership, this server still holds the lock: a setting saved during stop() stands.
        if self.owner is not False:
            save_config(self.config_path, self.config)

    def claim(self, deadline):
        """Hold the config lock for the life of this process, so only one Tether server writes the config and the
        tmux environment. A second server on the same config once moved the saved port and cleared the URL (B1392)."""
        path = self.config_path.with_name(self.config_path.stem + '.owner.lock')  # 0200: a sandbox cannot hold it
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)  # a fresh install has no config folder yet
        while True:
            lock = contextlib.ExitStack()
            try:
                lock.enter_context(file_lock.exclusive(path, legacy=False, blocking=False))
            except BlockingIOError:
                if self.clock() >= deadline:
                    return False
                self.sleep(.1)
                continue
            self.owner_lock = lock
            return True

    def bind(self, deadline):
        home = self.config['port']
        while True:
            try:
                return ThreadingHTTPServer(('127.0.0.1', home), Handler)
            except OSError as exc:
                if exc.errno != errno.EADDRINUSE:  # retry occupied ports, never sandbox/permission errors
                    raise
                if self.clock() >= deadline:
                    break
                self.sleep(.2)
        for n in range(1, 1000):
            port = PORT_BASE + (home - PORT_BASE + n) % 1000
            try:
                httpd = ThreadingHTTPServer(('127.0.0.1', port), Handler)
            except OSError as exc:
                if exc.errno != errno.EADDRINUSE:
                    raise
                continue
            LOG.warning('Agent browser port %d is busy; this run uses %d. Open tabs keep the old URL.', home, port)
            return httpd
        raise OSError('No free agent browser port.')

    def start(self, shutdown_hooks=False):
        deadline = self.clock() + self.port_wait
        self.owner = self.claim(deadline)
        if self.owner:
            # The copy read before the lock can be stale: the old owner may have changed it while this one waited.
            with self.lock:
                self.config = load_config(self.config_path)
            self.httpd = self.bind(deadline)
        else:
            LOG.warning('Another Tether server owns %s; this agent browser proxy stays private.', self.config_path)
            self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.httpd.daemon_threads = True
        self.httpd.proxy = self
        self.port = self.config['live_port'] = self.httpd.server_port
        self.save()  # The home port stays; helpers read live_port when a tab's URL refuses.
        LOG.info('Agent CDP proxy on 127.0.0.1:%d', self.port)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True, name='agent-cdp-http')
        self.thread.start()
        self.migrate_sessions()
        self.sync_env()
        if shutdown_hooks:
            atexit.register(self.stop)
            previous = signal.getsignal(signal.SIGTERM)
            def terminate(signum, frame):
                self.stop()
                if callable(previous):
                    previous(signum, frame)
                elif previous != signal.SIG_IGN:
                    raise SystemExit(128 + signum)
            signal.signal(signal.SIGTERM, terminate)
        return self

    def stop(self):
        if self.stopped:
            return
        self.stopped = True
        if self.signed_access:
            self.signed_access.stop()
        self.sync_env(clear=True)
        self.browser_stopped()
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
        if self.thread:
            self.thread.join(timeout=2)
        with self.env_lock, self.lock:
            self.owner = False  # no config or env write after this point; the next owner may hold the lock at once
        if self.owner_lock is not None:
            self.owner_lock.close()  # releases the config lock
            self.owner_lock = None

    def busy(self):
        with self.lock:
            return bool(self.clients)

    def owns_context(self, context):
        with self.lock:
            return any(context in client.contexts for client in self.clients if not client.closed)

    def owns_target(self, target_id):
        return False  # Test browser agent pages are identified by context.

    def signed_grant_for_pane(self, pane):
        access = self.signed_access
        if access is None:
            return None, None
        grant_for_pane = getattr(access, 'grant_for_pane', None)
        if not callable(grant_for_pane):
            return None, None
        match = grant_for_pane(pane)
        if match is None:
            return None, None
        if isinstance(match, tuple) and len(match) == 2:
            return match[0], match[1]
        return access, match

    def signed_route(self, handler):
        """Prove the caller pane via caller_pane.locate and resolve its live signed grant, if any.
        Fails closed: returns (None, None, proven_pane_or_None) when the pane is unproven or has no routable grant,
        and raises GrantPaused when its live grant cannot be confirmed now."""
        try:
            found = self.pane_locator(handler)
        except (caller_pane.Mismatch, caller_pane.Unknown):
            return None, None, None
        if (not isinstance(found, tuple) or len(found) != 2
                or not isinstance(found[1], str) or not _PANE_ID.fullmatch(found[1])):
            return None, None, None
        pane = found[1]
        signed_host, grant = self.signed_grant_for_pane(pane)
        return signed_host, grant, pane

    def disconnect_mcp_pane(self, pane):
        """Close open Test-browser MCP sockets for pane so Playwright MCP reconnects to its signed grant."""
        if not isinstance(pane, str) or not _PANE_ID.fullmatch(pane):
            return
        with self.lock:
            clients = [client for client in self.clients if client.via_mcp and client.pane == pane and not client.closed]
        for client in clients:
            client.disconnect(1000, 'Switching to signed-in browser.')

    def browser_stopped(self):
        with self.lock:
            clients = list(self.clients)
        for client in clients:
            with client.lock:
                client._aborted = True
                transport = client.transport
            if transport:
                transport.close(1011, 'The browser stopped.')

    def target_event(self, method, params):
        if method not in ('Target.targetCreated', 'Target.targetInfoChanged', 'Target.targetDestroyed'):
            return
        with self.lock:
            clients = list(self.clients)
        for client in clients:
            client.target_event(method, params)

    def log_denied(self, method):
        with self.lock:
            if method not in self.denied:
                self.denied.add(method)
                LOG.warning('CDP method not allowed through Tether: %s', method)

    def state(self):
        available, reason = self.availability()
        if self.owner is False:  # its token routes answer 503: the panel must not say that agents can use it
            available, reason = False, OWNED_ELSEWHERE
        with self.lock:
            clients, asks = list(self.clients), list(self.asks)
        agents = []
        for client in clients:
            with client.lock:
                if not client.closed:
                    agents.append({'pane': client.pane, 'tabs': [target for target, info in client.targets.items()
                                                               if info.get('type') == 'page'], 'since': client.since})
        return {'enabled': self.config['enabled'], 'available': available, 'reason': reason,
                'agents': sorted(agents, key=lambda agent: agent['since']), 'asks': asks}

    def set_enabled(self, enabled):
        if type(enabled) is not bool:
            raise ValueError('enabled must be a boolean.')
        with self.lock:
            if self.owner is False:  # a second server, or one that is stopping: its write would be lost
                raise ValueError('Another Tether server owns the agent browser setting. Change it there.')
            self.config['enabled'] = enabled
            self.save()
        self.sync_env()
        if not enabled:
            self.browser_stopped()
        return self.state()

    def ask(self, text, pane):
        if not isinstance(text, str) or not text.strip() or len(text) > 300:
            raise ValueError('Ask text must contain 1 to 300 characters.')
        if pane is not None and (not isinstance(pane, str) or not re.fullmatch(r'%\d+', pane)):
            raise ValueError('Invalid pane.')
        ask = {'id': secrets.token_urlsafe(12), 'pane': pane, 'text': text, 'at': time.time()}
        with self.lock:
            self.asks = [entry for entry in self.asks if entry['pane'] != pane][-19:] + [ask]
        payload = {'title': 'Agent needs you in the browser', 'body': text, 'tag': 'browser-ask-' + (pane or 'unknown'),
                   'session': pane, 'priority': 'urgent', 'url': '/mobile/' + ('#session=' + quote(pane, safe='') if pane else '')}
        self.notifier(payload, urgent=True)
        return {'id': ask['id']}

    def dismiss(self, ident):
        if not isinstance(ident, str):
            raise ValueError('Choose an ask.')
        with self.lock:
            self.asks = [ask for ask in self.asks if ask['id'] != ident]
        return self.state()


def _query_token(query):
    """Extract token from an exact 'token=<value>' query string.
    Returns '' when malformed, empty, or containing extra/duplicate parameters."""
    if query.startswith('token=') and '&' not in query:
        return query[len('token='):]
    return ''


def _is_loopback_peer(handler):
    addr = getattr(handler, 'client_address', None)
    if addr is None:
        return True
    try:
        return ipaddress.ip_address(addr[0]).is_loopback
    except (ValueError, IndexError, TypeError):
        return False


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    serves_proof = True  # the signed-in listener has no config token to prove

    def log_message(self, *args):
        pass  # never log the capability token in a request path

    def send_error(self, code, message=None, explain=None):
        # Never echo request lines, paths, or query strings in HTTP error responses.
        self.close_connection = True
        self.respond(int(code), {})

    def parse_request(self):
        # Apply capability and rebinding checks even to unsupported HTTP methods. GET /proof carries no token:
        # send_proof makes its own Host and Origin checks.
        if not super().parse_request():
            return False
        if self.serves_proof and self.command == 'GET' and urlsplit(self.path).path == '/proof':
            return True
        return self.route() is not None

    def respond(self, status, body, keep=False):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        keep = keep and not self.close_connection  # a client that sent Connection: close gets it
        if not keep:
            self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = not keep

    def route(self):
        parsed = urlsplit(self.path)
        path, query = parsed.path, parsed.query
        proxy = self.server.proxy
        expected = proxy.config['token'].encode()
        if query:
            token = _query_token(query)
            if not hmac.compare_digest(token.encode(), expected):
                self.respond(404, {})
                return None
            query_auth = True
            resolved = path
        else:
            parts = path.split('/')
            token = parts[2] if len(parts) >= 3 else ''
            if not hmac.compare_digest(token.encode(), expected):
                self.respond(404, {})
                return None
            query_auth = False
            resolved = '/' + '/'.join([parts[1], *parts[3:]])
        if not _is_loopback_peer(self) or self.headers.get_all('Origin') is not None:
            self.respond(403, {})
            return None
        hosts = self.headers.get_all('Host', [])
        port = proxy.live_port
        if len(hosts) != 1 or hosts[0] not in ('127.0.0.1:%d' % port, 'localhost:%d' % port):
            self.respond(403, {})
            return None
        if proxy.owner is not True:
            # Another Tether server owns this config, so this listener's setting can be stale: a disable saved there
            # never reaches it. Serve nothing with the token (B1392 r2).
            self.respond(503, {'ok': False, 'reason': OWNED_ELSEWHERE})
            return None
        self._query_auth = query_auth
        return resolved

    def send_proof(self):
        """GET /proof?nonce=<64 hex>, with no token: one HMAC over the client's nonce and this port, and nothing else.
        A relay on another port cannot pass it on: the client checks the port it connected to."""
        port = self.server.server_port
        hosts = self.headers.get_all('Host', [])
        if self.server.proxy.owner is not True:
            self.respond(503, {'ok': False, 'reason': OWNED_ELSEWHERE})  # clients then use the owner's port
            return
        if (not _is_loopback_peer(self) or self.headers.get_all('Origin') is not None or len(hosts) != 1
                or hosts[0] not in ('127.0.0.1:%d' % port, 'localhost:%d' % port)):
            self.respond(403, {})
            return
        query = urlsplit(self.path).query
        nonce = query[len('nonce='):] if query.startswith('nonce=') else ''
        if not PROOF_NONCE.fullmatch(nonce):
            self.respond(400, {})
            return
        # The connection stays open for one more request: a client sends the token only on this proven connection.
        self.respond(200, {'service': SERVICE, 'proof': proof(self.server.proxy.config['token'], nonce, port)}, keep=True)
        self.connection.settimeout(PROOF_IDLE)

    def do_GET(self):
        if self.serves_proof and urlsplit(self.path).path == '/proof':
            self.send_proof()
            return
        route = self.route()
        if route is None:
            return
        proxy = self.server.proxy
        if route not in ('/health', '/cdp', '/cdp/json/version', '/cdp/json/version/'):
            self.respond(404, {})
            return
        available, reason = proxy.availability()
        if route == '/health':
            self.respond(200 if available else 503, {'ok': True} if available else {'ok': False, 'reason': reason})
        elif not available:
            self.respond(503, {'ok': False, 'reason': reason})
        elif route != '/cdp':
            if (any(part.strip().lower() == 'websocket' for value in self.headers.get_all('Upgrade', [])
                    for part in value.split(','))
                    or self.headers.get('Sec-WebSocket-Key') is not None):
                self.respond(400, {'ok': False, 'error': 'WebSocket upgrade is not supported on discovery routes.'})
                return
            ws_url = (getattr(proxy, 'cdp_endpoint', proxy.url)
                      if getattr(self, '_query_auth', False) else proxy.url)
            self.respond(200, {'Browser': proxy.browser.product or 'Chrome', 'webSocketDebuggerUrl': ws_url})
        else:
            self.upgrade(proxy)

    def client_pane(self, proxy):
        return proxy.pane_finder(self.client_address[1], proxy.live_port)

    def _attach_signed_client(self, signed_host, grant):
        with signed_host.lock:
            if signed_host.grants.get(grant.row['id']) is grant and signed_host.valid(grant):
                if len(signed_host.clients) >= MAX_CLIENTS:
                    return 'full'
                client = signed_host.create_client(grant, routed=True)
                signed_host.clients.add(client)
                return client
        return None

    def upgrade(self, proxy):
        key = self.headers.get('Sec-WebSocket-Key', '')
        try:
            valid_key = len(base64.b64decode(key, validate=True)) == 16
        except ValueError:
            valid_key = False
        if (self.headers.get('Upgrade', '').lower() != 'websocket'
                or 'upgrade' not in [part.strip().lower() for part in self.headers.get('Connection', '').split(',')]
                or self.headers.get('Sec-WebSocket-Version') != '13' or not valid_key):
            self.respond(400, {})
            return
        via_mcp = self.serves_proof and bool(getattr(self, '_query_auth', False))
        client = None
        proven_pane = None
        if via_mcp and getattr(proxy, 'signed_access', None) is not None:
            try:
                signed_host, grant, proven_pane = proxy.signed_route(self)
            except GrantPaused as exc:
                self.respond(503, {'ok': False, 'reason': str(exc)})
                return
            if signed_host is not None and grant is not None:
                attached = self._attach_signed_client(signed_host, grant)
                if attached == 'full':
                    self.respond(503, {})
                    return
                client = attached
        if client is None:
            with proxy.lock:
                if len(proxy.clients) >= MAX_CLIENTS:
                    self.respond(503, {})
                    return
                client = self.create_client(proxy)
                if via_mcp:
                    client.via_mcp = True
                if proven_pane is not None and client.pane is None:
                    client.pane = proven_pane
                proxy.clients.add(client)  # reserve a slot before Chromium starts
            if via_mcp and proven_pane is not None and getattr(proxy, 'signed_access', None) is not None:
                # Close the in-flight race: a grant may have started between signed_route() and clients.add().
                try:
                    signed_host, grant = proxy.signed_grant_for_pane(proven_pane)
                except GrantPaused as exc:
                    with proxy.lock:
                        proxy.clients.discard(client)
                    self.respond(503, {'ok': False, 'reason': str(exc)})
                    return
                if signed_host is not None and grant is not None:
                    attached = self._attach_signed_client(signed_host, grant)
                    if attached is not None:
                        with proxy.lock:
                            proxy.clients.discard(client)
                        if attached == 'full':
                            self.respond(503, {})
                            return
                        client = attached
        transport = None
        try:
            if client.pane is None:
                client.pane = self.client_pane(proxy)
            client.open()
            self.send_response(101)
            self.send_header('Upgrade', 'websocket')
            self.send_header('Connection', 'Upgrade')
            accept = base64.b64encode(hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
            self.send_header('Sec-WebSocket-Accept', accept)
            self.end_headers()
            self.wfile.flush()
            self.close_connection = True
            self.connection.settimeout(None)
            transport = Transport(self.connection)
            with client.lock:
                client.transport = transport
                dead = (client.closed or getattr(client, '_aborted', False)
                        or getattr(client, 'disconnect_requested', False)
                        or (client.conn is not None and getattr(client.conn, 'closed', False)))
            if dead:
                raise browser.BrowserError('That connection has ended.')
            for raw in websocket_messages(self.rfile, transport.send):
                try:
                    message = json.loads(raw)
                except ValueError:
                    raise WebSocketError(1007) from None
                client.handle(message)
        except browser.BrowserError as exc:
            if transport:
                transport.close(1011)
            else:
                self.respond(503, {'ok': False, 'reason': str(exc)})
        except WebSocketError as exc:
            transport.close(exc.code)
        except (EOFError, OSError):
            pass
        finally:
            client.cleanup()
            if transport:
                transport.close()
                transport.writer.join(timeout=2)
                transport.abort()

    def create_client(self, proxy):
        return AgentClient(proxy, None, None)

    def do_POST(self):
        route = self.route()
        if route is None:
            return
        if route not in ('/ask', '/ask-signed'):
            self.respond(404, {})
            return
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 4096:
                self.respond(413, {})
                return
            self.connection.settimeout(5)
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError('Invalid request.')
            proxy = self.server.proxy
            if not caller_pane.gate(self, body.get('pane'), verify=proxy.caller_check):
                return
            pane = body['pane']
            if route == '/ask-signed':
                access = proxy.signed_access
                if access is None:
                    raise ValueError('Signed browser access is unavailable.')
                result = access.ask(body.get('text'), pane, body.get('minutes', 15), body.get('url'),
                                    verified=True,
                                    **({'browser': body['browser']} if 'browser' in body else {}))
                if isinstance(result, dict) and result.get('ok') and result.get('mcp', True) is not False:
                    proxy.disconnect_mcp_pane(pane)
                self.respond(200, result)
            else:
                self.respond(200, proxy.ask(body.get('text'), pane))
        except (ValueError, UnicodeError) as exc:
            self.respond(400, {'error': str(exc)})


PROXY = None


def _tmux_quote(arg):
    """Quote one argument for tmux's config parser (source-file -), preserving literal characters."""
    if arg == ';':
        return arg
    return "'" + arg.replace("'", "'\\''").replace('\n', "'\\n'") + "'"


def new_session_script(name, cwd, fmt, *, env_values, command=()):
    """Build a tmux new-session line for `source-file -` so -e token values stay off argv."""
    parts = ['new-session', '-d', '-s', name, '-c', os.fspath(cwd)]
    for key, value in env_values.items():
        parts.extend(['-e', f'{key}={value}'])
    parts.extend(['-P', '-F', fmt, *(os.fspath(part) for part in command)])
    return ' '.join(_tmux_quote(part) for part in parts) + '\n'


def active_proxy():
    """Return the active owning Proxy, or None when no proxy is running."""
    proxy = PROXY
    if proxy is None or proxy.owner is False or proxy.stopped:
        return None
    return proxy


def live_env():
    """Return {PLAYWRIGHT_MCP_CDP_ENDPOINT, TETHER_CDP_URL} for the active proxy, or {}."""
    proxy = active_proxy()
    return proxy.live_env() if proxy is not None else {}


def sync_session(target, run=None, mark=True):
    """Mark and sync one Tether tmux session ($N or %N) when a browser proxy is active."""
    proxy = active_proxy()
    if proxy is not None:
        proxy.sync_session(target, run=run, mark=mark)


def start(notifier, agent_finder=lambda pane: 'agent', identity_finder=lambda pane: None,
          chat_finder=lambda identity: None):
    global PROXY
    import signed_access
    import mac_browser
    PROXY = Proxy(notifier=notifier).start(shutdown_hooks=True)
    options = dict(notifier=notifier, agent_finder=agent_finder, identity_finder=identity_finder,
                   chat_finder=chat_finder, auto=signed_access.agents_allowed)
    PROXY.signed_access = mac_browser.RoutedAccess(
        signed_access.Access(**options), mac_browser.MacAccess(mac_browser.BROKER, **options))
    PROXY.signed_access.set_on_grant_started(PROXY.disconnect_mcp_pane)
    return PROXY

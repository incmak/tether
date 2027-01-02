"""Tether backend bridge for tabs driven over ACP: Antigravity through `agy acp` (B1363 stage 2) and Claude through
its ACP adapter (B1774, see claude_acp.py).

Ported protocol helpers (question/elicitation schema parsing and user-input request detection) from t3code
(github.com/pingdotgg/t3code) apps/server/src/provider/acp/AntigravityProtocol.ts at 1809b8df, MIT License,
Copyright (c) 2026 T3 Tools Inc.

This module owns:
- ACP channel constants, trust gate (read-only exact match on trustedWorkspaces), and host launch command.
- Stale ready-file discovery and HostClient pooling/reconnection (DESIGN.md line 123: never take the first match;
  verify every candidate file's `instance` and `pane` against its `hello` snapshot; remove a file only when its
  socket refuses connection and its `pid` is gone).
- Status, approval card, and question card (`elicitation/create`, `ask_question`) construction from host snapshots.
- Socket-only writes (prompt, stop/cancel, approval answer, question answer, model/effort/mode, close).
"""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import socket
import stat
import subprocess
import sys
import threading
import time
import unicodedata

import acp_jsonrpc
import agy_acp_host
import antigravity_provider
import claude_acp
import cleared_chats
import codex_acp
import held_messages
import paths
import procinfo
import shell_log

CHANNEL = 'acp'
PILOT_LABEL = 'Antigravity, structured (pilot)'
FILE_EDITS_LABEL = ('File edits run without asking in this mode, except some sensitive files such as '
                    '.env at the folder root; commands ask.')
TRUST_REFUSAL = 'Trust this folder in a terminal Antigravity tab first.'
SCREEN_WRITE_REFUSED = 'This tab uses a direct connection and does not accept terminal key writes.'
# Only Claude and Codex tabs can change their connection (B1774), so only they get the way out (B1788).
SWITCH_SCREEN_WRITE_REFUSED = ('This needs the terminal screen, and this tab uses a direct connection. '
                               'Choose Switch to terminal in the tab menu, then try again.')
# Claude's /mcp panel is where a server is signed in to. Without a screen Claude prints only a count and no link.
CLAUDE_MCP_REFUSED = ('A direct connection cannot sign in to MCP servers or manage them. '
                      'Choose Switch to terminal in the tab menu, then send /mcp there.')
UNSUPPORTED_CREDENTIAL = ('Antigravity structured (pilot) tabs support Google sign-in and Vertex AI test tabs. '
                          'Gemini API key tabs stay on the terminal channel.')

HOST_SCRIPT = Path(__file__).resolve().with_name('agy_acp_host.py')
SERVER_SCRIPT = Path(__file__).resolve().with_name('server.py')
_DEFAULT_RUN = subprocess.run

START_READY_TIMEOUT = 22.0
IDLE_CLOSE_WAIT = 20.0  # the host's own close, stdin, SIGTERM and SIGKILL steps take up to 18 s
START_PROMPT_TIMEOUT = 6.0
START_TOTAL_TIMEOUT = START_READY_TIMEOUT + START_PROMPT_TIMEOUT
START_WORKTREE_TOTAL_TIMEOUT = 150.0


def _is_custom_run(run):
    return run is not None and run is not _DEFAULT_RUN and run is not subprocess.run

_PANE = re.compile(r'%\d+')
_INSTANCE = re.compile(r'[0-9a-f]{32}')
_PYTHON = re.compile(r'python3(\.\d+t?)?')
_MODEL_EFFORT_SUFFIX = re.compile(r'^(.+)-(low|medium|high|xhigh)$')
_USER_INPUT_TOOLS = frozenset({'ask_question', 'ask_user_question', 'askuserquestion', 'request_user_input'})
_APPROVAL_TOKEN = re.compile(r'^acp:([0-9a-f]{32}):([0-9a-f]{32})$')

_SERVER_CFG_LOCK = threading.Lock()
_SERVER_CFG = {
    'host': None,
    'port': None,
    'server_script': None,
}


class HostError(RuntimeError):
    """Base error for ACP host communication failures."""


class HostStale(HostError):
    """The pending request, turn, or host instance is no longer current (maps to HTTP 409)."""


class PromptUncertain(HostError):
    """The host got the prompt, but its answer was lost. Antigravity may have the prompt."""


class HostMismatch(HostError):
    """A candidate socket's hello snapshot did not match its ready file."""


def configure(*, host=None, port=None, server_script=None):
    """Record the running Tether backend's listen address and script path so started hosts verify it."""
    with _SERVER_CFG_LOCK:
        if host is not None:
            _SERVER_CFG['host'] = str(host)
        if port is not None:
            _SERVER_CFG['port'] = int(port)
        if server_script is not None:
            _SERVER_CFG['server_script'] = os.fspath(server_script)


def server_config():
    with _SERVER_CFG_LOCK:
        host = _SERVER_CFG['host'] or os.environ.get('MOBILE_TMUX_HOST', '127.0.0.1')
        port = _SERVER_CFG['port'] if _SERVER_CFG['port'] is not None else int(os.environ.get('MOBILE_TMUX_PORT', '7683'))
        script = _SERVER_CFG['server_script'] or str(SERVER_SCRIPT)
    return host, port, script


# Agents that run below an ACP adapter, and how start messages name their direct tabs.
ADAPTED = {'claude': 'Direct Claude', 'codex': 'Direct Codex'}
STOP_TURN_SECONDS = 5  # how long Stop waits for a Codex turn to end
STOP_SETTLE_SECONDS = 2  # and then for commands of that turn that the adapter names late
EFFORT_IDS = {'claude': 'effort', 'codex': 'reasoning_effort'}


def is_acp(entry):
    return isinstance(entry, dict) and entry.get('agent_channel') == CHANNEL


def screen_write_refused(entry):
    """Why a direct tab refuses a write that needs a terminal screen."""
    return SWITCH_SCREEN_WRITE_REFUSED if entry.get('agent') in ADAPTED else SCREEN_WRITE_REFUSED


def agent_name(source):
    """'Claude', 'Codex' or 'Antigravity' for a discover entry or a host snapshot."""
    known = (source.get('agent'), source.get('program'))
    return 'Claude' if 'claude' in known else 'Codex' if 'codex' in known else 'Antigravity'


def start_name(agent):
    """How start messages name the program behind a direct tab."""
    return ADAPTED.get(agent, 'Antigravity ACP')


def row_fields(entry):
    """What a tab row tells the UI about its ACP channel. can_direct: a terminal tab that can switch to one."""
    if not is_acp(entry):
        module = {'claude': claude_acp, 'codex': codex_acp}.get(entry.get('agent'))
        return {'can_direct': True} if (module and entry.get('writable') and not entry.get('codex_profile')
                                        and not module.refusal()) else {}
    note = entry.get('acp_note') or (FILE_EDITS_LABEL if entry.get('agent') == 'antigravity' else '')
    return {'agent_channel': CHANNEL, **({'acp_note': note} if note else {})}


def is_agent_cli_request(headers):
    """Rule 4 (PROBES.md): only a browser request may answer an ACP approval or question."""
    if headers is None:
        return False
    return bool(headers.get('X-Tether-Hook') or headers.get('X-Tether-Pane')
                or headers.get('X-Tether-Client') == 'agent-cli')


# --- folder trust (option A: read-only exact match on trustedWorkspaces) --------------------------------------------

def settings_path_for(credential=None):
    if credential == antigravity_provider.VERTEX:
        return antigravity_provider.VERTEX_HOME / '.gemini/antigravity-cli/settings.json'
    return paths.ANTIGRAVITY / 'settings.json'


def is_trusted(cwd, *, credential=None, settings=None):
    """Read-only exact match on agy's trustedWorkspaces. Never writes settings.json."""
    if not isinstance(cwd, str) or not cwd or not os.path.isdir(cwd):
        return False
    return agy_acp_host.trusted(cwd, settings=settings or settings_path_for(credential))


def require_trusted(cwd, *, credential=None, settings=None, agent='antigravity'):
    if not isinstance(cwd, str) or not os.path.isabs(cwd) or not os.path.isdir(cwd):
        raise ValueError('Choose an absolute path to an existing directory.')
    if agent == 'claude':
        if not claude_acp.trusted(cwd, settings):
            raise ValueError(claude_acp.NOT_TRUSTED.format(cwd=cwd))
        return
    if agent == 'codex':
        if not codex_acp.trusted(cwd):
            raise ValueError(codex_acp.NOT_TRUSTED.format(cwd=cwd))
        return
    if not is_trusted(cwd, credential=credential, settings=settings):
        raise ValueError(TRUST_REFUSAL)


# --- process & channel detection ------------------------------------------------------------------------------------

def _argv_strings(pid):
    try:
        return [os.fsdecode(arg) for arg in procinfo.argv(pid)]
    except OSError:
        return []


def is_host_process(pid):
    """True when pid runs server/agy_acp_host.py under Python."""
    args = _argv_strings(pid)
    if len(args) < 2:
        return False
    exe = os.path.basename(args[0])
    if not _PYTHON.fullmatch(exe):
        return False
    return any(os.path.basename(arg) == 'agy_acp_host.py' for arg in args[1:4])


def host_agent(pid):
    """The agent a host process runs, from its own command line."""
    args = _argv_strings(pid)
    return next((agent for agent in ADAPTED if ('--agent', agent) in zip(args, args[1:])), 'antigravity')


def pane_agent(pane):
    """The agent of the live host that names pane in its ready file. antigravity when no host does."""
    rdir = paths.acp_runtime()
    try:
        files = list(rdir.iterdir())
    except OSError:
        return 'antigravity'
    hosts = [info for path in files if (info := _read_ready_file(path, rdir)) and info['pane'] == pane]
    found = {host_agent(info['pid']) for info in hosts}
    return next((agent for agent in ADAPTED if agent in found), 'antigravity')


def is_acp_agy_process(pid):
    """True when pid runs `agy acp` (or `agy_vertex.py acp`)."""
    args = _argv_strings(pid)
    if len(args) < 2:
        return False
    head = os.path.basename(args[0])
    if head in ('agy', 'exe') and args[1] == 'acp':
        return True
    if _PYTHON.fullmatch(head) and any(os.path.basename(a) == 'agy_vertex.py' for a in args[1:4]) and 'acp' in args[2:]:
        return True
    return False


def find_host_in_tree(pane_pid, processes, tree):
    """Return (host_pid, agent_pid) for an ACP pane's process tree, or (None, None).

    Requires a real `agy_acp_host.py` process in `tree`; a bare `agy acp` child under a normal TUI tab never
    classifies the pane as ACP. `agent_pid` (agy, or the agent below its adapter) is selected only from descendants of `host_pid`.
    """
    def depth(pid, root=pane_pid):
        steps = 0
        cur = pid
        seen = set()
        while cur != root and cur in processes and cur not in seen:
            seen.add(cur)
            cur = processes[cur][0]
            steps += 1
        return steps

    def is_descendant(pid, ancestor):
        cur = pid
        seen = set()
        while cur in processes and cur not in seen:
            if cur == ancestor:
                return True
            seen.add(cur)
            cur = processes[cur][0]
        return False

    hosts = [pid for pid in tree if pid in processes and is_host_process(pid)]
    host_pid = min(hosts, key=lambda p: (depth(p), p), default=None)
    if host_pid is None:
        return None, None
    agent = host_agent(host_pid)

    def runs(pid):
        if agent == 'claude':
            return claude_acp.is_claude(pid)
        return processes[pid][1] in (('codex',) if agent == 'codex' else ('agy', 'exe'))

    agent_pids = [pid for pid in tree if pid in processes and is_descendant(pid, host_pid)
                  and runs(pid)]
    agent_pid = min(agent_pids, key=lambda p: (depth(p, host_pid), p), default=None)
    return host_pid, agent_pid


def pane_tree_pids(pane, *, run=subprocess.run):
    """Return the set of PIDs in `pane`'s current process tree (pane_pid + descendants), or None if unverified."""
    if not isinstance(pane, str) or not _PANE.fullmatch(pane):
        return None
    try:
        shown = run([paths.TMUX, 'display-message', '-p', '-t', pane, '#{pane_dead}\t#{pane_pid}'],
                    capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return None
    if shown.returncode != 0:
        return None
    dead, sep, raw_pid = shown.stdout.strip().partition('\t')
    if not sep or dead == '1' or not raw_pid.isdigit():
        return None
    root = int(raw_pid)
    if root <= 0:
        return None
    try:
        processes = procinfo.table(fresh=True)
    except (OSError, subprocess.SubprocessError):
        return None
    if root not in processes:
        return None
    children = {}
    for pid, (ppid, _) in processes.items():
        children.setdefault(ppid, []).append(pid)
    seen = {root}
    stack = [root]
    while stack:
        cur = stack.pop()
        for child in children.get(cur, ()):
            if child not in seen:
                seen.add(child)
                stack.append(child)
    return seen


def ready_pids_in_tree(pane, tree, *, runtime_dir=None):
    """Return the set of PIDs in `tree` that have a valid `.ready.json` file naming `pane`."""
    if not isinstance(pane, str) or not _PANE.fullmatch(pane) or not tree:
        return set()
    allowed = set(tree)
    rdir = Path(runtime_dir) if runtime_dir is not None else paths.acp_runtime()
    found = set()
    try:
        entries = sorted(rdir.iterdir(), key=lambda p: p.name)
    except OSError:
        return found
    for path in entries:
        if not path.name.endswith('.ready.json'):
            continue
        info = _read_ready_file(path, rdir)
        if info is not None and info['pane'] == pane and info['pid'] in allowed:
            found.add(info['pid'])
    return found


def clear_pane_markers(pane, *, run=subprocess.run):
    """Remove Tether ACP pane markers (`@agent_channel`, `@acp_socket`, `@project_rev`) after a failed start."""
    if not isinstance(pane, str) or not _PANE.fullmatch(pane):
        return
    for opt in ('@agent_channel', '@acp_socket', '@project_rev', '@agy_launch_notice', '@agy_launch_notice_proc'):
        try:
            run([paths.TMUX, 'set-option', '-p', '-u', '-t', pane, opt],
                check=False, capture_output=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        import audit
        with audit._TAB_LOCK:
            audit._TABS.pop(pane, None)
    except Exception:  # noqa: BLE001
        pass


def record_project_revision(pane, *, run=subprocess.run):
    """Record `@project_rev` on an ACP pane from its tmux session's project and optional stack bundle."""
    if not isinstance(pane, str) or not _PANE.fullmatch(pane):
        return None
    try:
        shown = run([paths.TMUX, 'display-message', '-p', '-t', pane, '#{session_id}'],
                    capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if shown.returncode != 0:
        return None
    session_id = shown.stdout.strip()
    if not session_id:
        return None
    try:
        import groups
        import projects
        pid = projects.session_project(session_id, run)[0]
        if not pid:
            return None
        mark = f'{pid}:{projects.meta(pid)["revision"]}'
        try:
            _, group = groups.group_of_pane(pane, run)
            if group:
                gpid = groups.context(session_id, group['id'], run)
                if gpid:
                    mark += f'+{gpid}:{projects.meta(gpid)["revision"]}'
        except Exception:  # noqa: BLE001 - a broken group never prevents recording the session project rev
            pass
        run([paths.TMUX, 'set-option', '-p', '-t', pane, '@project_rev', mark],
            check=False, capture_output=True, timeout=5)
        return mark
    except Exception:  # noqa: BLE001 - best-effort project revision mark
        return None


# --- stale ready-file rule & HostPool -------------------------------------------------------------------------------

def _pid_gone(pid):
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return False
    except ProcessLookupError:
        return True
    except PermissionError:
        return False


def _read_ready_file(path, runtime_dir):
    name = path.name
    if not name.endswith('.ready.json'):
        return None
    stem = name[:-len('.ready.json')]
    if not _INSTANCE.fullmatch(stem):
        return None
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 16384:
            return None
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    instance = data.get('instance')
    pid = data.get('pid')
    pane = data.get('pane')
    sock = data.get('socket')
    session_id = data.get('session_id')
    if (instance != stem
            or not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0
            or not isinstance(pane, str) or not _PANE.fullmatch(pane)
            or not isinstance(sock, str) or not sock):
        return None
    expected_sock = runtime_dir / f'{stem}.sock'
    if Path(sock) != expected_sock:
        return None
    return {
        'path': path,
        'instance': instance,
        'pid': pid,
        'pane': pane,
        'socket': str(expected_sock),
        'session_id': session_id if isinstance(session_id, str) else None,
    }


def _remove_stale(info):
    """Remove a stale ready file (and its stale socket) ONLY after connect refused and pid is gone."""
    try:
        st = os.lstat(info['path'])
        if stat.S_ISREG(st.st_mode):
            os.unlink(info['path'])
    except OSError:
        pass
    try:
        st = os.lstat(info['socket'])
        if stat.S_ISSOCK(st.st_mode):
            os.unlink(info['socket'])
    except OSError:
        pass


class HostSession:
    """One verified subscribed HostClient connection to a live agy_acp_host instance."""

    def __init__(self, *, pane, instance, socket_path, client, snapshot):
        self.pane = pane
        self.instance = instance
        self.socket_path = socket_path
        self.pid = snapshot.get('pid')
        self._client = client
        self._lock = threading.Lock()
        self._snapshot = deepcopy(snapshot)
        self._working_text = ''
        self._closed = False
        self._close_reason = None

    @classmethod
    def connect(cls, socket_path, *, expected_instance, expected_pane, expected_pid=None, timeout=3.0,
                client_factory=None):
        holder = {'session': None}

        def on_event(event):
            sess = holder['session']
            if sess is not None:
                sess._on_event(event)

        def on_close(reason):
            sess = holder['session']
            if sess is not None:
                sess._on_close(reason)

        deadline = time.monotonic() + float(timeout)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('ACP host connect timed out')
        factory = client_factory or agy_acp_host.HostClient
        try:
            client = factory(socket_path, on_event=on_event, on_close=on_close,
                             default_timeout=15.0, connect_timeout=remaining)
        except TypeError:
            # Custom test client_factory without connect_timeout parameter.
            client = factory(socket_path, on_event=on_event, on_close=on_close, default_timeout=15.0)
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('ACP host hello timed out')
            reply = client.call('hello', timeout=remaining)
            if not isinstance(reply, dict) or reply.get('ok') is not True:
                raise HostMismatch(f"hello failed: {reply.get('error') if isinstance(reply, dict) else reply!r}")
            snap = reply.get('result')
            if not isinstance(snap, dict):
                raise HostMismatch('hello returned no snapshot')
            if snap.get('instance') != expected_instance or snap.get('pane') != expected_pane:
                raise HostMismatch(f"snapshot mismatch: got ({snap.get('instance')!r}, {snap.get('pane')!r})")
            if expected_pid is not None and snap.get('pid') != expected_pid:
                raise HostMismatch(f"pid mismatch: got {snap.get('pid')!r}, expected {expected_pid!r}")
            if snap.get('state') == 'exited':
                raise HostMismatch('host already exited')
        except BaseException:
            client.close()
            raise
        session = cls(pane=expected_pane, instance=expected_instance, socket_path=socket_path,
                      client=client, snapshot=snap)
        holder['session'] = session
        return session

    @property
    def closed(self):
        with self._lock:
            return self._closed or self._snapshot.get('state') == 'exited'

    def _on_event(self, event):
        if not isinstance(event, dict):
            return
        kind = event.get('type')
        with self._lock:
            if kind == 'state' and isinstance(event.get('state'), str):
                self._snapshot['state'] = event['state']
                if event['state'] == 'idle':
                    self._working_text = ''
            elif kind == 'turn_started' and isinstance(event.get('turn'), str):
                self._snapshot['turn'] = {
                    'token': event['turn'], 'started_at': time.time(), 'sent': True, 'cancelling': False,
                }
                self._snapshot['state'] = 'working'
            elif kind == 'turn_ended':
                if (self._snapshot.get('turn') or {}).get('token') == event.get('turn'):
                    self._snapshot['turn'] = None
                self._snapshot['last_turn'] = {'token': event.get('turn'), 'stop_reason': event.get('stop_reason'),
                                               'error': event.get('error'), 'ended_at': time.time()}
                self._working_text = ''
            elif kind == 'pending_added' and isinstance(event.get('request'), dict):
                req = event['request']
                rid = req.get('request_id')
                pending = [p for p in self._snapshot.get('pending', [])
                           if not (type(p.get('request_id')) is type(rid) and p.get('request_id') == rid)]
                pending.append(deepcopy(req))
                self._snapshot['pending'] = pending
            elif kind == 'pending_removed':
                aid = event.get('approval_id')
                rid = event.get('request_id')
                self._snapshot['pending'] = [
                    p for p in self._snapshot.get('pending', [])
                    if p.get('approval_id') != aid
                    and not (aid is None and type(p.get('request_id')) is type(rid) and p.get('request_id') == rid)
                ]
            elif kind == 'queue' and isinstance(event.get('queue'), list):
                self._snapshot['queue'] = deepcopy(event['queue'])
                if isinstance(event.get('taken'), list):
                    self._snapshot['taken'] = list(event['taken'])
            elif kind == 'config' and isinstance(event.get('config_options'), list):
                self._snapshot['config_options'] = deepcopy(event['config_options'])
            elif kind == 'update' and isinstance(event.get('update'), dict):
                upd = event['update']
                su = upd.get('sessionUpdate')
                if (su == 'config_option_update'
                        and agy_acp_host._complete_options(upd.get('configOptions'))):
                    self._snapshot['config_options'] = deepcopy(upd['configOptions'])
                elif su in ('tool_call', 'tool_call_update'):
                    status = upd.get('status')
                    title = upd.get('title')
                    if status in ('completed', 'failed'):
                        self._working_text = ''
                    elif isinstance(title, str) and title.strip():
                        self._working_text = title.strip()[:200]
            elif kind in ('exited', 'session_ended'):
                self._snapshot['state'] = 'exited'
                self._snapshot['pending'] = []
                self._snapshot['turn'] = None
                self._working_text = ''
                self._closed = True
                self._close_reason = event.get('reason') or kind

    def _on_close(self, reason):
        with self._lock:
            self._closed = True
            self._close_reason = reason

    def snapshot(self, *, fresh=False, timeout=3.0):
        if fresh and not self.closed:
            reply = self._client.call('snapshot', timeout=timeout)
            if isinstance(reply, dict) and reply.get('ok') is True and isinstance(reply.get('result'), dict):
                snap = reply['result']
                if snap.get('instance') == self.instance and snap.get('pane') == self.pane:
                    with self._lock:
                        self._snapshot = deepcopy(snap)
        with self._lock:
            out = deepcopy(self._snapshot)
            working = self._working_text
        if working:
            out['_working_text'] = working
        return out

    def call(self, op, *, timeout=15.0, **fields):
        return self._client.call(op, timeout=timeout, **fields)

    def close(self):
        with self._lock:
            self._closed = True
        self._client.close()


class HostPool:
    """Manages verified HostSessions per pane using the stale ready-file rule (DESIGN.md line 123)."""

    def __init__(self, *, client_factory=None, pid_gone=None, pane_pids=None):
        self._lock = threading.Lock()
        self._sessions = {}  # (pane, instance) -> HostSession
        self._client_factory = client_factory
        self._pid_gone = pid_gone or _pid_gone
        self._pane_pids = pane_pids

    def _candidates(self, pane, runtime_dir):
        found = []
        try:
            entries = sorted(runtime_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            return found
        for path in entries:
            if not path.name.endswith('.ready.json'):
                continue
            info = _read_ready_file(path, runtime_dir)
            if info is not None and info['pane'] == pane:
                found.append(info)
        return found

    def connect(self, pane, *, expected_instance=None, allowed_pids=None, runtime_dir=None, timeout=3.0):
        """Return the single verified live HostSession for `pane`, or None.

        Never takes the first match: checks every ready file naming `pane`, connects to each socket within
        the overall deadline, verifies that hello returns the same `instance`, `pane`, and `pid`, enforces
        pane process-tree membership (`allowed_pids` or `self._pane_pids`) unconditionally even for a single
        candidate, and removes a ready file only when its socket refuses connection and its pid is gone.
        """
        if not isinstance(pane, str) or not _PANE.fullmatch(pane):
            return None
        rdir = Path(runtime_dir) if runtime_dir is not None else paths.acp_runtime()
        candidates = self._candidates(pane, rdir)
        if not candidates:
            return None
        if allowed_pids is None and self._pane_pids is not None:
            allowed_pids = self._pane_pids(pane)
            if allowed_pids is None:
                return None
        allowed = set(allowed_pids) if allowed_pids is not None else None
        if allowed is not None and not allowed:
            return None
        deadline = time.monotonic() + float(timeout)
        live = []
        seen_keys = set()
        for info in candidates:
            key = (pane, info['instance'])
            seen_keys.add(key)
            if allowed is not None and info['pid'] not in allowed:
                if self._pid_gone(info['pid']):
                    # Clean up a genuinely dead stale file for this reused pane id only when its socket refuses.
                    rem = deadline - time.monotonic()
                    if rem > 0:
                        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                        try:
                            sock.settimeout(min(0.25, rem))
                            sock.connect(info['socket'])
                        except (ConnectionRefusedError, FileNotFoundError):
                            _remove_stale(info)
                        except OSError:
                            pass
                        finally:
                            sock.close()
                continue
            with self._lock:
                cached = self._sessions.get(key)
            if cached is not None and not cached.closed:
                if allowed is None or cached.pid in allowed:
                    live.append(cached)
                continue
            if cached is not None:
                with self._lock:
                    if self._sessions.get(key) is cached:
                        del self._sessions[key]
                cached.close()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                sess = HostSession.connect(
                    info['socket'],
                    expected_instance=info['instance'],
                    expected_pane=pane,
                    expected_pid=info['pid'],
                    timeout=remaining,
                    client_factory=self._client_factory,
                )
            except (ConnectionRefusedError, FileNotFoundError):
                if self._pid_gone(info['pid']):
                    _remove_stale(info)
                continue
            except (HostMismatch, OSError, TimeoutError):
                continue
            with self._lock:
                old = self._sessions.get(key)
                if old is not None and not old.closed:
                    sess.close()
                    sess = old
                else:
                    self._sessions[key] = sess
            live.append(sess)
        # Drop closed cached sessions for this pane that are no longer present on disk.
        with self._lock:
            for key in [k for k in self._sessions if k[0] == pane and k not in seen_keys]:
                if self._sessions[key].closed:
                    self._sessions.pop(key).close()
        if expected_instance is not None:
            live = [s for s in live if s.instance == expected_instance]
        if allowed is not None:
            live = [s for s in live if s.pid in allowed]
        if len(live) == 1:
            return live[0]
        return None  # 0 matches, or ambiguous (>1 live verified hosts for one pane): fail closed

    def forget(self, pane):
        with self._lock:
            stale = [self._sessions.pop(k) for k in [k for k in self._sessions if k[0] == pane]]
        for sess in stale:
            sess.close()

    def close_all(self):
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for sess in sessions:
            sess.close()


POOL = HostPool(pane_pids=pane_tree_pids)


# --- config option helpers ------------------------------------------------------------------------------------------

def _find_config(options, config_id):
    for opt in options or ():
        if isinstance(opt, dict) and opt.get('id') == config_id:
            return opt
    return None


def _flat_choices(option):
    out = []
    if not isinstance(option, dict):
        return out
    for item in option.get('options') or ():
        if isinstance(item, dict) and isinstance(item.get('options'), list):
            for sub in item['options']:
                if isinstance(sub, dict) and isinstance(sub.get('value'), str):
                    out.append(sub)
        elif isinstance(item, dict) and isinstance(item.get('value'), str):
            out.append(item)
    return out


def _effort_option(options):
    """agy names the effort option 'thought_level', the Claude adapter 'effort', the Codex adapter 'reasoning_effort'."""
    return _find_config(options, 'thought_level') or _find_config(options, 'effort') or _find_config(options, 'reasoning_effort')


def current_mode(snapshot):
    opt = _find_config((snapshot or {}).get('config_options'), 'mode')
    val = opt.get('currentValue') if opt else None
    if isinstance(val, str) and val:
        return val
    modes = (snapshot or {}).get('modes')
    if isinstance(modes, dict) and isinstance(modes.get('currentModeId'), str):
        return modes['currentModeId']
    return None


def in_plan(snapshot):
    """True when a direct Codex chat is in Plan mode. Its permission mode (current_mode) stays set beside it."""
    opt = _find_config((snapshot or {}).get('config_options'), codex_acp.PLAN_CONFIG)
    return bool(opt) and opt.get('currentValue') == 'plan'


def shown_mode(snapshot):
    """The mode that the user sees: Plan, or the permission mode."""
    return 'plan' if in_plan(snapshot) else current_mode(snapshot)


def mode_key(entry, mode):
    """The name the UI uses for an agent's mode id."""
    return claude_acp.MODE_KEYS.get(mode, mode) if entry.get('agent') == 'claude' else mode


def current_model_label(snapshot):
    opts = (snapshot or {}).get('config_options') or []
    model_opt = _find_config(opts, 'model')
    if not model_opt:
        return ''
    cur = model_opt.get('currentValue')
    label = next((c.get('name') or c['value'] for c in _flat_choices(model_opt) if c['value'] == cur), cur or '')
    effort_opt = _effort_option(opts)
    if effort_opt and isinstance(effort_opt.get('currentValue'), str):
        eff_val = effort_opt['currentValue']
        eff_name = next((c.get('name') or c['value'] for c in _flat_choices(effort_opt) if c['value'] == eff_val),
                        eff_val)
        if label and eff_name:
            return f'{label} ({eff_name})'
    return str(label or '')


# --- discovery integration ------------------------------------------------------------------------------------------

def discover_pane(pane, *, allowed_pids=None, agy_root=None, runtime_dir=None, pool=None, agent='antigravity'):
    """Discover live ACP host state for `pane`. Returns fields to merge into an agents.discover entry."""
    pool = pool or POOL
    root = Path(agy_root) if agy_root else paths.ANTIGRAVITY
    sess = pool.connect(pane, allowed_pids=allowed_pids, runtime_dir=runtime_dir)
    if sess is None:
        return {
            'agent': agent,
            'agent_channel': CHANNEL,
            **({} if agent in ADAPTED else {'acp_note': FILE_EDITS_LABEL}),
            'writable': False,
            'pending_conversation': True,
        }
    snap = sess.snapshot()
    session_id = snap.get('session_id')
    state = snap.get('state')
    mode = shown_mode(snap)
    agent_info = snap.get('agent') if isinstance(snap.get('agent'), dict) else {}
    version = agent_info.get('version') if isinstance(agent_info.get('version'), str) else None
    out = {
        'agent': agent,
        'agent_channel': CHANNEL,
        'acp_instance': snap['instance'],
        'acp_socket': sess.socket_path,
        'acp_pid': snap.get('pid'),
        **({} if agent in ADAPTED else {'acp_note': FILE_EDITS_LABEL, 'agy_root': str(root)}),
        'writable': bool(session_id) and state not in ('closing', 'exited'),
        'busy': state == 'working' or snap.get('turn') is not None or _next_queued(snap) is not None,
    }
    if mode:
        out['acp_mode' if agent in ADAPTED else 'agy_mode'] = mode_key({'agent': agent}, mode)
    if version and agent not in ADAPTED:  # These hosts report the adapter's version, not the agent's.
        out['agent_version'] = version
    if session_id:
        out['thread'] = session_id
        if agent == 'codex':
            pass  # agents.discover has the thread database open, which names the rollout
        elif agent == 'claude':
            import agents
            out['transcript'] = str(agents.claude_transcript(snap['cwd'], session_id))
        else:
            out['transcript'] = str(root / 'brain' / session_id / '.system_generated/logs/transcript.jsonl')
        out['pending_conversation'] = False
    else:
        out['pending_conversation'] = True
    return out


# --- approval and question card formatting (t3code AntigravityProtocol.ts rules) -----------------------------------

def is_user_input_permission(pending_entry):
    """Ported from t3code AntigravityProtocol.ts `isAntigravityUserInputRequest`."""
    if not isinstance(pending_entry, dict) or pending_entry.get('kind', 'permission') != 'permission':
        return False
    tc = pending_entry.get('tool_call')
    if not isinstance(tc, dict):
        return False
    name = str(tc.get('name') or '').strip().lower()
    if name in _USER_INPUT_TOOLS:
        return True
    kind = str(tc.get('kind') or '').strip().lower()
    return kind in ('question', 'user_input', 'ask_user_question')


def _add_path(lines, path):
    """Name a file in full. A part of another name, or the same name in another folder, does not count as shown."""
    if isinstance(path, str) and path and path not in '\n'.join(lines).split('\n'):
        lines.append(path)


def _codex_scope(tool_call, raw):
    """What a Codex approval covers besides its command or its changes: hosts, permissions and every path."""
    lines = []
    for item in tool_call.get('content') if isinstance(tool_call.get('content'), list) else []:
        inner = item.get('content') if isinstance(item, dict) else None
        if isinstance(inner, dict) and isinstance(inner.get('text'), str) and inner['text'].strip():
            lines.append(inner['text'].strip())
    if isinstance(raw.get('url'), str):
        _add_path(lines, raw['url'])
    asked = raw.get('additionalPermissions') or raw.get('permissions')  # with a command, or a request of its own
    files = asked.get('fileSystem') if isinstance(asked, dict) else None
    files = {key: value for key, value in files.items() if isinstance(value, list)} if isinstance(files, dict) else {}
    named = [(access, path) for access in ('read', 'write') for path in files.get(access, ())]
    named += [(entry.get('access'), entry['path'].get('path')) for entry in files.get('entries', ())
              if isinstance(entry, dict) and isinstance(entry.get('path'), dict) and entry['path'].get('type') == 'path']
    named = [(access, path) for access, path in named if isinstance(access, str) and isinstance(path, str)]
    lines += dict.fromkeys(f'{access} {path}' for access, path in named)
    shown = {path for _, path in named}
    for place in tool_call.get('locations') if isinstance(tool_call.get('locations'), list) else []:
        path = place.get('path') if isinstance(place, dict) else None
        if isinstance(path, str) and path not in shown:
            _add_path(lines, path)
    if tool_call.get('truncated'):
        lines.append('This request is too large to show in full.')
    return lines


def _format_tool_call_text(tool_call, name_of_agent='Antigravity'):
    if not isinstance(tool_call, dict):
        return f'{name_of_agent} requests permission.'
    name = str(tool_call.get('name') or '')
    title = str(tool_call.get('title') or '').strip()
    raw = tool_call.get('rawInput') if isinstance(tool_call.get('rawInput'), dict) else (
        tool_call.get('args') if isinstance(tool_call.get('args'), dict) else {})
    lines = []
    if name == 'run_command' or tool_call.get('kind') == 'execute':
        cmd = raw.get('CommandLine') or raw.get('command') or title
        summary = raw.get('toolSummary')
        if isinstance(summary, str) and summary.strip() and summary.strip() != str(cmd).strip():
            lines.append(summary.strip())
        if isinstance(cmd, str) and cmd.strip():
            lines.append(cmd.strip())
    elif name == 'call_mcp_tool':
        server = raw.get('ServerName') or ''
        tool = raw.get('ToolName') or ''
        header = f'MCP tool: {server} / {tool}' if server and tool else (title or name)
        lines.append(header)
        args = raw.get('Arguments')
        if isinstance(args, dict) and args:
            rendered = json.dumps(args, ensure_ascii=False, indent=2)
            lines.append(rendered[:1500] + ('…' if len(rendered) > 1500 else ''))
    else:
        if title:
            lines.append(title)
        elif name:
            lines.append(name)
        path = raw.get('Path') or raw.get('path')
        _add_path(lines, path)
        content = tool_call.get('content')
        if isinstance(content, list):
            diffs = [item for item in content if isinstance(item, dict) and item.get('type') == 'diff']
            for item in diffs:
                _add_path(lines, item.get('path'))
            for item in diffs[:3]:
                for mark, change in (('--- ', item.get('oldText')), ('+++ ', item.get('newText'))):
                    if isinstance(change, str) and change:
                        lines.append(mark + change[:600] + ('…' if len(change) > 600 else ''))
            if len(diffs) > 3:
                lines.append(f'… and {len(diffs) - 3} more changes')
    if name_of_agent == 'Codex':
        shown = '\n'.join(lines).split('\n')
        scope = [line for line in _codex_scope(tool_call, raw) if line not in shown]
        lines[1:1] = scope  # before the change texts, which can be long
    text = '\n'.join(line for line in lines if line).strip()
    return text or f'{name_of_agent} requests permission.'


def _plan_text(tool_call):
    """The plan that Codex asks to implement (codex-acp PlanReviewReporter), or ''."""
    raw = tool_call.get('rawInput') if isinstance(tool_call, dict) and tool_call.get('kind') == 'switch_mode' else None
    plan = raw.get('plan') if isinstance(raw, dict) else None
    return plan.strip() if isinstance(plan, str) else ''


def _option_warning(opt):
    meta = opt.get('_meta') if isinstance(opt, dict) else None
    if isinstance(meta, dict):
        for key in ('securityWarning', 'warning', 'description'):
            val = meta.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:400]
    if isinstance(opt, dict) and isinstance(opt.get('description'), str) and opt['description'].strip():
        return opt['description'].strip()[:400]
    return ''


def _approval_token(instance, approval_id):
    return f'acp:{instance}:{approval_id}'


def _parse_approval_token(token):
    if not isinstance(token, str):
        return None
    m = _APPROVAL_TOKEN.fullmatch(token)
    return (m.group(1), m.group(2)) if m else None


def _menu_revision(instance, session_id, approval_id, request_id, tool_call_id):
    raw = json.dumps([instance, session_id, approval_id, request_id, tool_call_id], separators=(',', ':'))
    return hashlib.sha256(raw.encode()).hexdigest()


CODEX_NOTE_HINT = 'Provide a different answer in the note field.'  # the card has no field with that name


def _parse_elicitation_schema(elicitation):
    """Parse an ACP `elicitation/create` form schema (`qN` / `qN_other` or generic properties) into
    Tether AskBridge questions plus a reverse field map for building `content`."""
    schema = elicitation.get('requestedSchema') if isinstance(elicitation, dict) else None
    props = schema.get('properties') if isinstance(schema, dict) and isinstance(schema.get('properties'), dict) else {}
    message = str(elicitation.get('message') or '').strip() if isinstance(elicitation, dict) else ''
    keys = list(props.keys())
    # The free-text companion field: agy names it `q0_other`, the Claude adapter `question_0_custom`.
    other_companions = {base: k for k in keys for base, sep, tail in [k.rpartition('_')]
                        if tail in ('other', 'custom') and base in props}
    # The Codex adapter marks its fields: a note names its question, and the title of a question is its text.
    codex = {k: prop['_meta']['codex'] for k, prop in props.items() if isinstance(prop, dict)
             and isinstance(prop.get('_meta'), dict) and isinstance(prop['_meta'].get('codex'), dict)}
    other_companions.update({meta['questionId']: k for k, meta in codex.items()
                             if meta.get('role') == 'user_note' and meta.get('questionId') in props})
    primary_keys = [k for k in keys if k not in other_companions.values()]
    if not primary_keys:
        primary_keys = keys

    questions = []
    field_map = {}  # question_text -> descriptor
    used_q = set()

    for idx, key in enumerate(primary_keys):
        prop = props.get(key)
        if not isinstance(prop, dict):
            continue
        title = str(prop.get('title') or '').strip()
        desc = str(prop.get('description') or '').strip()
        if key in codex:
            title, desc = desc, title
        if not desc and message and len(primary_keys) == 1 and other_companions.get(key) == f'{key}_custom':
            desc = message  # The Claude adapter puts a single question in the message; the title is its header.
        q_text = desc or title or (message if len(primary_keys) == 1 and message else key)
        if q_text in used_q:
            q_text = f'{q_text} ({idx + 1})'
        used_q.add(q_text)
        header = title if title and title != q_text else ''
        ptype = prop.get('type')
        multi = ptype == 'array'
        raw_opts = []
        if multi:
            items = prop.get('items') if isinstance(prop.get('items'), dict) else {}
            if isinstance(items.get('oneOf'), list):
                raw_opts = items['oneOf']
            elif isinstance(items.get('anyOf'), list):
                raw_opts = items['anyOf']
            elif isinstance(items.get('enum'), list):
                raw_opts = items['enum']
        else:
            if isinstance(prop.get('oneOf'), list):
                raw_opts = prop['oneOf']
            elif isinstance(prop.get('anyOf'), list):
                raw_opts = prop['anyOf']
            elif isinstance(prop.get('enum'), list):
                raw_opts = prop['enum']
            elif ptype == 'boolean':
                raw_opts = [{'const': True, 'title': 'Yes'}, {'const': False, 'title': 'No'}]

        options = []
        label_to_value = {}
        note_value = None  # the option that Codex pairs with its note field
        seen_labels = set()
        for item in raw_opts:
            if isinstance(item, dict):
                val = item.get('const', item.get('value', item.get('title')))
                lbl = str(item.get('title') or item.get('label') or val or '').strip()
                opt_desc = str(item.get('description') or '').strip()
                if key in codex and opt_desc == CODEX_NOTE_HINT:
                    opt_desc, note_value = '', val
            else:
                val = item
                lbl = str(item).strip()
                opt_desc = ''
            if not lbl or lbl in seen_labels:
                continue
            seen_labels.add(lbl)
            opt = {'label': lbl}
            if opt_desc:
                opt['description'] = opt_desc
            options.append(opt)
            label_to_value[lbl] = val

        q_obj = {'question': q_text, 'multiSelect': multi, 'options': options}
        if header:
            q_obj['header'] = header
        questions.append(q_obj)
        field_map[q_text] = {
            'key': key,
            'other_key': other_companions.get(key),
            'type': ptype or 'string',
            'multi': multi,
            'label_to_value': label_to_value,
            'note_value': note_value,
        }
    return questions, field_map


def _build_elicitation_content(elicitation, answers):
    """Map Tether AskForm `answers` to ACP `elicitation/create` content.

    Multi-select questions accept a list of known option labels OR a structured dict
    `{'selected': [...], 'other': '...'}` so custom free text is never split on commas or confused with
    option labels. Raw strings on multi-select questions are refused.
    """
    questions, field_map = _parse_elicitation_schema(elicitation)
    if not questions or not isinstance(answers, dict):
        raise ValueError('Answer every question.')
    content = {}
    for q in questions:
        q_text = q['question']
        if q_text not in answers:
            raise ValueError('Answer every question.')
        val = answers[q_text]
        desc = field_map[q_text]
        key = desc['key']
        other_key = desc['other_key']
        l2v = desc['label_to_value']
        if desc['multi']:
            selected_labels = []
            custom_text = ''
            if isinstance(val, dict):
                if not set(val.keys()) <= {'selected', 'other'}:
                    raise ValueError('Invalid multi-select answer.')
                raw_selected = val.get('selected', [])
                raw_other = val.get('other', '')
                if not isinstance(raw_selected, list) or any(not isinstance(item, str) for item in raw_selected):
                    raise ValueError('Invalid multi-select answer.')
                if raw_other is not None and not isinstance(raw_other, str):
                    raise ValueError('Invalid multi-select answer.')
                selected_labels = [item for item in raw_selected]
                custom_text = (raw_other or '').strip()
            elif isinstance(val, list):
                if any(not isinstance(item, str) for item in val):
                    raise ValueError('Invalid multi-select answer.')
                selected_labels = list(val)
            else:
                raise ValueError('Send multi-select options and custom text as separate fields.')
            if len(set(selected_labels)) != len(selected_labels):
                raise ValueError('Duplicate multi-select options.')
            if any(item not in l2v for item in selected_labels):
                raise ValueError('Invalid multi-select option.')
            if not selected_labels and not custom_text:
                raise ValueError('Empty answer.')
            known = [l2v[c] for c in selected_labels]
            if known:
                content[key] = known
            if custom_text:
                if other_key:
                    content[other_key] = custom_text
                elif key in content:
                    content[key] = [*content[key], custom_text]
                else:
                    content[key] = [custom_text]
        else:
            if isinstance(val, dict):
                if not set(val.keys()) <= {'selected', 'other'}:
                    raise ValueError('Invalid single-select answer.')
                raw_selected = val.get('selected')
                raw_other = val.get('other')
                has_selected = isinstance(raw_selected, list) and len(raw_selected) > 0
                if raw_selected is not None and (not isinstance(raw_selected, list)
                                                 or any(not isinstance(item, str) for item in raw_selected)):
                    raise ValueError('Invalid single-select answer.')
                if raw_other is not None and not isinstance(raw_other, str):
                    raise ValueError('Invalid single-select answer.')
                typed = (raw_other or '').strip()
                if has_selected and typed:
                    raise ValueError('Choose one option or enter custom text, not both.')
                if typed:
                    # Explicit custom text MUST NEVER be matched against option labels (l2v).
                    if other_key:
                        content[other_key] = typed
                        if desc['note_value'] is not None:
                            content[key] = desc['note_value']
                    elif desc['type'] == 'integer':
                        try:
                            content[key] = int(typed)
                        except ValueError as exc:
                            raise ValueError(f'Enter a whole number for {q_text}.') from exc
                    elif desc['type'] == 'number':
                        try:
                            content[key] = float(typed)
                        except ValueError as exc:
                            raise ValueError(f'Enter a number for {q_text}.') from exc
                    elif desc['type'] == 'boolean':
                        low = typed.lower()
                        if low in ('yes', 'true', '1'):
                            content[key] = True
                        elif low in ('no', 'false', '0'):
                            content[key] = False
                        else:
                            raise ValueError(f'Choose Yes or No for {q_text}.')
                    else:
                        content[key] = typed
                elif has_selected:
                    if len(raw_selected) != 1 or raw_selected[0] not in l2v:
                        raise ValueError('Invalid single-select option.')
                    content[key] = l2v[raw_selected[0]]
                else:
                    raise ValueError('Empty answer.')
            elif isinstance(val, str) and val.strip():
                text = val.strip()
                if text in l2v:
                    content[key] = l2v[text]
                elif other_key:
                    content[other_key] = text
                    if desc['note_value'] is not None:
                        content[key] = desc['note_value']
                elif desc['type'] == 'integer':
                    try:
                        content[key] = int(text)
                    except ValueError as exc:
                        raise ValueError(f'Enter a whole number for {q_text}.') from exc
                elif desc['type'] == 'number':
                    try:
                        content[key] = float(text)
                    except ValueError as exc:
                        raise ValueError(f'Enter a number for {q_text}.') from exc
                elif desc['type'] == 'boolean':
                    low = text.lower()
                    if low in ('yes', 'true', '1'):
                        content[key] = True
                    elif low in ('no', 'false', '0'):
                        content[key] = False
                    else:
                        raise ValueError(f'Choose Yes or No for {q_text}.')
                else:
                    content[key] = text
            else:
                raise ValueError('Empty answer.')
    return content


def queue_entries(snap):
    """The messages that wait in the host (B1930); [] for a host that started before it could queue."""
    queue = snap.get('queue') if isinstance(snap, dict) else None
    return [e for e in queue if isinstance(e, dict)] if isinstance(queue, list) else []


def _next_queued(snap):
    return next((e for e in queue_entries(snap) if not e.get('held')), None)


def chat_queue(entry, *, pool=None):
    """The waiting messages of a direct tab, as chat queue entries, and the ids of those taken back unsent (B1942).
    A host that started before B1942 gives no ids: the list is then empty."""
    sess = (pool or POOL).connect(entry['id'], expected_instance=entry.get('acp_instance'))
    snap = sess.snapshot() if sess is not None and not sess.closed else {}
    if not snap or entry.get('thread') and snap.get('session_id') != entry['thread']:
        return [], []
    # kind: the text keeps a leading "!", as in a Codex queue (queueMatch.ts). The page never shows the folder note.
    queued = [{'id': e['id'], 'text': shell_log.strip_folder_note(e['text']), 'kind': 'queued',
               'time': datetime.fromtimestamp(e['time'], timezone.utc).isoformat().replace('+00:00', 'Z'),
               **({'held': True} if e.get('held') else {}), **({'unsure': True} if e.get('unsure') else {})}
              for e in queue_entries(snap) + _shown_held(entry, snap)]
    taken = snap.get('taken')
    return queued, [t for t in taken if isinstance(t, str)] if isinstance(taken, list) else []


def _shown_held(entry, snap):
    try:
        return tab_held(entry, snap)
    except RuntimeError:
        return []  # unreadable: nothing to show; sends, Stop and closing refuse (tab_held)


def tab_held(entry, snap):
    """The messages Tether keeps for this tab's conversation because its host could not queue them (B1944). An entry
    for another host start is held: it is never sent to a host that did not refuse it. RuntimeError when Tether cannot
    read them: a caller then must not send, close or report the tab finished."""
    thread = entry.get('thread') or snap.get('session_id')
    return [dict(e, held=e['held'] or e['instance'] != snap.get('instance'))
            for e in held_messages.entries(entry['id']) if e['session'] == thread]


def _with_held(entry, snap, status):
    """A tab with a message that Tether keeps is not idle: it sends the message now, or the person decides on it."""
    try:
        held = tab_held(entry, snap)
    except RuntimeError:  # unknown: a kept message may wait, so the tab does not close by itself
        return dict(status, closeHold=status.get('closeHold') or 'unsent')
    if not held or status.get('state') != 'Idle':
        return status
    status = dict(status, closeHold=status.get('closeHold') or 'unsent')
    return dict(status, state='Working') if any(not e['held'] for e in held) else status


def build_status(snap):
    """Convert a host snapshot into Tether's live_status dict (state, approval, attention, acp)."""
    if not isinstance(snap, dict):
        return {'state': 'Unavailable', 'approval': None}
    state = snap.get('state')
    pending = snap.get('pending') if isinstance(snap.get('pending'), list) else []
    turn = snap.get('turn') if isinstance(snap.get('turn'), dict) else None
    acp_meta = {
        'instance': snap.get('instance'),
        'session_id': snap.get('session_id'),
        'turn': turn.get('token') if turn else None,
        'pending_count': len(pending),
        **({'note': FILE_EDITS_LABEL} if agent_name(snap) == 'Antigravity' else {}),
    }
    if pending:
        req = pending[0]
        token = _approval_token(snap['instance'], req['approval_id'])
        if req.get('kind') == 'elicitation':
            elicit = req.get('elicitation') or {}
            questions, _ = _parse_elicitation_schema(elicit)
            if questions:
                ask_bridge = {
                    'id': token,
                    'nonce': str(req['request_id']),
                    'kind': 'ask',
                    'waiting': len(pending),
                    'questions': questions,
                    'choices': [
                        {'id': 'answer', 'label': 'Send answers', 'tone': 'primary'},
                        {'id': 'deny', 'label': 'Chat about this', 'tone': 'default'},
                    ],
                }
                # The message of Codex is the same for every question, so the question itself says more.
                summary = str(agent_name(snap) != 'Codex' and elicit.get('message') or questions[0]['question'])[:400]
                return {
                    'state': 'Input needed',
                    'approval': None,
                    'attention': {
                        'id': token,
                        'reason': 'prompt',
                        'text': summary,
                        'question': questions[0]['question'],
                        'askBridge': ask_bridge,
                        'screenKeys': [],
                    },
                    'acp': acp_meta,
                }
            # Fallback if schema had no displayable questions
            return {
                'state': 'Input needed',
                'approval': None,
                'attention': {
                    'id': token,
                    'reason': 'prompt',
                    'text': str(elicit.get('message') or f'{agent_name(snap)} asks a question.'),
                    'screenKeys': [],
                },
                'acp': acp_meta,
            }

        raw_options = req.get('options') if isinstance(req.get('options'), list) else []
        options = []
        for idx, opt in enumerate(raw_options, start=1):
            item = {'id': idx, 'text': opt['name'], 'optionId': opt['optionId'], 'kind': opt['kind']}
            warn = _option_warning(opt)
            if warn:
                item['detail'] = warn
            options.append(item)

        if is_user_input_permission(req):
            question_text = _format_tool_call_text(req.get('tool_call'), agent_name(snap))
            rev = _menu_revision(snap['instance'], snap['session_id'], req['approval_id'],
                                 req['request_id'], req['tool_call_id'])
            return {
                'state': 'Input needed',
                'approval': None,
                'attention': {
                    'id': token,
                    'reason': 'menu',
                    'text': question_text,
                    'question': question_text,
                    'options': options,
                    'menu_verified': rev,
                    'screenKeys': [],
                    'acp': {
                        'pane': snap['pane'],
                        'instance': snap['instance'],
                        'session_id': snap['session_id'],
                        'approval_id': req['approval_id'],
                        'request_id': req['request_id'],
                        'tool_call_id': req['tool_call_id'],
                    },
                },
                'acp': acp_meta,
            }

        approve_id = next((o['id'] for o in options if o.get('kind') == 'allow_once'), None)
        reject_id = next((o['id'] for o in options if o.get('kind') == 'reject_once'), None)
        text = _format_tool_call_text(req.get('tool_call'), agent_name(snap))
        plan = _plan_text(req.get('tool_call')) if agent_name(snap) == 'Codex' else ''
        approval_card = {
            **({'plan': {'id': token, 'text': plan}} if plan else {}),
            'id': token,
            'text_id': token,
            'text': text,
            'actionable': True,
            'options': options,
            'answers': {'approve': approve_id, 'reject': reject_id},
            'screenKeys': [],
            'showWhole': True,
            'acp': {
                'pane': snap['pane'],
                'instance': snap['instance'],
                'session_id': snap['session_id'],
                'approval_id': req['approval_id'],
                'request_id': req['request_id'],
                'tool_call_id': req['tool_call_id'],
            },
        }
        return {'state': 'Approval', 'approval': approval_card, 'acp': acp_meta}

    if state == 'working' or turn is not None or _next_queued(snap):  # the host sends the queued message now
        out = {'state': 'Working', 'approval': None, 'acp': acp_meta}
        if snap.get('_working_text'):
            out['working'] = snap['_working_text']
        return out
    if state == 'idle':
        tasks = snap.get('tasks') if isinstance(snap.get('tasks'), list) else []
        # Background work ends with the process, so a close, restart or switch asks first (helper_close reads both).
        hold = ({'closeHold': 'background', 'tasks': [f"{len(tasks)} background task{'s' if len(tasks) > 1 else ''}"]}
                if tasks else {'closeHold': 'unsent'} if queue_entries(snap) else {})
        return {'state': 'Idle', 'approval': None, 'acp': acp_meta, **hold}
    return {'state': 'Unavailable', 'approval': None, 'acp': acp_meta}


def live_status(entry, *, fresh=True, pool=None, run=None):
    pool = pool or POOL
    custom_run = _is_custom_run(run)
    allowed = pane_tree_pids(entry['id'], run=run) if custom_run else None
    if custom_run and allowed is None:
        return {'state': 'Unavailable', 'approval': None}
    sess = pool.connect(entry['id'], expected_instance=entry.get('acp_instance'), allowed_pids=allowed)
    if sess is None:
        return {'state': 'Unavailable', 'approval': None}
    snap = sess.snapshot(fresh=fresh)
    return _with_held(entry, snap, build_status(snap))


def finished_at(entry, *, pool=None):
    """When the last turn of this ACP tab ended cleanly (agy's stopReason "end_turn", no error), with the host idle and
    nothing pending; else None. The coordinator closes a finished tab only on this (B1477): an ACP tab has no terminal
    screen to read, and agy's transcript has no end-of-turn record."""
    pool = pool or POOL
    sess = pool.connect(entry['id'], expected_instance=entry.get('acp_instance'))
    if sess is None:
        return None
    snap = sess.snapshot(fresh=True)
    ended = snap.get('last_turn')
    try:
        held = tab_held(entry, snap)
    except RuntimeError:
        return None  # a kept message may wait
    if (snap.get('state') != 'idle' or snap.get('turn') or snap.get('pending') or queue_entries(snap)
            or held or not isinstance(ended, dict)
            or ended.get('stop_reason') != 'end_turn' or ended.get('error')):
        return None
    at = ended.get('ended_at')
    return at if type(at) in (int, float) and math.isfinite(at) else None


def active_mode(entry, *, pool=None):
    pool = pool or POOL
    sess = pool.connect(entry['id'], expected_instance=entry.get('acp_instance'))
    if sess is not None:
        mode = shown_mode(sess.snapshot())
        if mode:
            return mode_key(entry, mode)
    return entry.get('acp_mode') or entry.get('agy_mode')


def footer_info(entry, *, pool=None):
    pool = pool or POOL
    sess = pool.connect(entry['id'], expected_instance=entry.get('acp_instance'))
    if sess is None:
        mode = entry.get('acp_mode') or entry.get('agy_mode')
        return {'mode': mode} if mode else {}
    snap = sess.snapshot()
    result = {}
    mode = shown_mode(snap)
    if mode:
        result['mode'] = mode_key(entry, mode)
    if entry.get('agent') == 'codex':  # the ids, as a terminal tab shows them from its rollout
        for key, option in (('model', _find_config(snap.get('config_options'), 'model')),
                            ('effort', _effort_option(snap.get('config_options')))):
            if option and option.get('currentValue'):
                result[key] = option['currentValue']
    elif model := current_model_label(snap):
        result['model'] = model
    if snap.get('_working_text'):
        result['running'] = {'title': snap['_working_text']}
    return result


# --- host write operations (socket only, never screen) --------------------------------------------------------------

def _require_session(entry, *, pool=None, fresh=False, run=None, allowed_pids=None):
    pool = pool or POOL
    if allowed_pids is None and _is_custom_run(run):
        allowed_pids = pane_tree_pids(entry['id'], run=run)
        if allowed_pids is None:
            raise HostStale(f'The {agent_name(entry)} pane is no longer running.')
    sess = pool.connect(entry['id'], expected_instance=entry.get('acp_instance'), allowed_pids=allowed_pids)
    if sess is None:
        raise HostError(f'{agent_name(entry)} ACP host is not connected.')
    snap = sess.snapshot(fresh=fresh)
    if entry.get('thread') and not entry.get('pending_conversation') and snap.get('session_id') != entry['thread']:
        raise HostStale(f'The {agent_name(entry)} conversation changed. Reload and try again.')
    return sess, snap


def verify(entry, *, pool=None, run=None):
    """Verify the ACP host is still live and bound to this pane and session."""
    _require_session(entry, pool=pool, fresh=False, run=run)


# B1942: the host's id for the message the last send_prompt on this thread queued, for the sender's page.
_SENT = threading.local()


def take_sent_queue_id():
    """The host id of the message this thread's last send_prompt queued, once; None if it was not queued."""
    queue_id, _SENT.queue_id = getattr(_SENT, 'queue_id', None), None
    return queue_id


def send_prompt(entry, message, *, proof=None, idle_only=False, pool=None, run=None):
    if not isinstance(message, str) or not message.strip():
        raise ValueError('Message cannot be empty.')
    if any(unicodedata.category(c) == 'Cc' and c not in '\n\t' for c in message):
        raise RuntimeError('The message contains terminal control characters.')
    if entry.get('agent') == 'claude' and message.split(None, 1)[0] == '/mcp':
        raise RuntimeError(CLAUDE_MCP_REFUSED)
    if entry.get('agent') == 'codex' and (command := message.split(None, 1)[0]) in codex_acp.TERMINAL_COMMANDS:
        raise RuntimeError(codex_acp.TERMINAL_COMMAND_REFUSED.format(command=command))
    if entry.get('agent') == 'codex' and command == '/plan':  # the adapter's own /plan toggles, and takes no text
        if idle_only:
            _, snap = _require_session(entry, pool=pool, fresh=True, run=run)
            if snap.get('state') != 'idle' or snap.get('turn') is not None or _next_queued(snap):
                raise RuntimeError(f'{agent_name(entry)} is working. Wait for the turn to end.')
        set_mode(entry, 'plan', pool=pool, run=run)
        message = message.strip()[len(command):].strip()
        if not message:
            if proof is not None:
                proof['delivered'] = True
            return 'submitted'
    sess, snap = _require_session(entry, pool=pool, fresh=True, run=run)
    can_queue = 'queue' in snap
    # A message that Tether keeps for a host that cannot queue goes out first (B1944).
    waiting = not can_queue and any(not e['held'] for e in tab_held(entry, snap))
    if idle_only and (snap.get('state') != 'idle' or snap.get('turn') is not None or _next_queued(snap) or waiting):
        raise RuntimeError(f'{agent_name(entry)} is working. Wait for the turn to end.')
    if waiting:
        return _keep(entry, snap, message, proof)
    reply = sess.call('prompt', timeout=15.0, session=snap['session_id'], text=message,
                      **({'queue': True} if can_queue and not idle_only else {}))
    if reply is None or reply.get('code') == 'outcome_unknown':  # None: a reply raced the deadline
        raise PromptUncertain((reply or {}).get('error') or f'{agent_name(entry)} did not confirm the prompt in time.')
    if not isinstance(reply, dict) or reply.get('ok') is not True:
        code = reply.get('code') if isinstance(reply, dict) else 'error'
        msg = (reply.get('error') if isinstance(reply, dict) else None) or f'Could not send prompt to {agent_name(entry)}.'
        if code == 'stale':
            raise HostStale(msg)
        if code == 'busy' and not can_queue and not idle_only:
            return _keep(entry, snap, message, proof)
        raise RuntimeError(msg)
    if proof is not None:
        proof['delivered'] = True
    result = reply.get('result') or {}
    if result.get('queued') and isinstance(result.get('id'), str):
        _SENT.queue_id = result['id']
    return 'queued' if result.get('queued') else 'submitted'


def _keep(entry, snap, message, proof):
    """A host that started before hosts could queue refused the message: Tether keeps it and sends it when the turn
    ends (B1944). A message it cannot keep is refused."""
    held_messages.add(entry['id'], snap['instance'], snap['session_id'], message)
    if proof is not None:
        proof['delivered'] = True
    return 'queued'


def unqueue(entry, *, id=None, held=False, pool=None, run=None):
    """Take back one waiting message by id, or every message that will not be sent (``held``). Returns
    {'text', 'unsure'}. The host, or Tether for a host that cannot queue, gives each message out once."""
    if isinstance(id, str) and id.startswith('tether-'):
        thread = entry.get('thread')
        _sess, snap = _require_session(entry, pool=pool, fresh=True, run=run)  # the live chat decides, or nothing
        live = snap.get('session_id')
        if not live or (thread and live != thread):
            raise HostStale('This tab now shows another chat. Reload it.')
        if (taken := held_messages.take(entry['id'], id, session=live)) is None:
            raise HostStale('This message is no longer in the queue.')
        return taken
    sess, snap = _require_session(entry, pool=pool, fresh=True, run=run)
    if 'queue' not in snap:
        return held_messages.take(entry['id'], session=snap.get('session_id')) if held else {'text': '', 'unsure': False}
    reply = sess.call('unqueue', timeout=15.0, session=snap['session_id'], **({'held': True} if held else {'message': id}))
    if not isinstance(reply, dict) or reply.get('ok') is not True:
        msg = (reply.get('error') if isinstance(reply, dict) else None) or 'Could not take the message back.'
        raise (HostStale if (reply or {}).get('code') == 'stale' else RuntimeError)(msg)
    return reply['result']


def take_unsent(entry, **options):
    """After a Stop: the queued messages it held, for the message box. They stay in the tab as "Not sent" when the host
    does not give them now, or when one may already have reached the agent."""
    try:
        _sess, snap = _require_session(entry, fresh=True, **options)
        if 'queue' not in snap:
            held_messages.hold_all(entry['id'])
            snap = dict(snap, queue=tab_held(entry, snap))  # what Tether keeps for this host (B1944)
        if not queue_entries(snap) or any(e.get('unsure') for e in queue_entries(snap)):
            return {}
        return {'restored': unqueue(entry, held=True, **options)['text']}
    except (HostError, RuntimeError):
        return {}


_UNREACHED = {}  # pane -> deliveries in a row that could not reach the host


def deliver_held(entry, *, pool=None, run=None):
    """Send the first message that Tether keeps for a host that cannot queue (B1944), once its turn has ended and
    nothing waits for an answer. The caller holds SEND_LOCK. Like the host queue, a send that may have reached the agent
    is never repeated: the message is then held, and the person decides."""
    pane = entry['id']
    waiting = [e for e in held_messages.entries(pane) if not e['held']]
    if not waiting:
        return None
    try:
        sess, snap = _require_session(entry, pool=pool, fresh=True, run=run)
        _UNREACHED.pop(pane, None)
    except HostStale:
        held_messages.hold_all(pane)  # the conversation changed: a message never goes to another one
        return 'held'
    except HostError:
        _UNREACHED[pane] = _UNREACHED.get(pane, 0) + 1
        if _UNREACHED[pane] >= 30:  # about 30 s: the host has gone
            _UNREACHED.pop(pane, None)
            held_messages.hold_all(pane)
            return 'held'
        return None
    first = waiting[0]
    if 'queue' in snap or first['instance'] != snap.get('instance') or first['session'] != snap.get('session_id'):
        held_messages.hold_all(pane)  # another host start than the one that refused it
        return 'held'
    if snap.get('state') != 'idle' or snap.get('turn') is not None or snap.get('pending'):
        return None
    if not held_messages.update(pane, first['id'], sending=True):
        held_messages.update(pane, first['id'], sending=False, held=True)  # a crash now would hide that it was sent
        return 'held'
    try:
        reply = sess.call('prompt', timeout=15.0, session=snap['session_id'], text=first['text'])
    except (OSError, TimeoutError, RuntimeError):
        reply = None
    if isinstance(reply, dict) and reply.get('ok') is True:
        held_messages.remove(pane, first['id'])
        return 'sent'
    code = reply.get('code') if isinstance(reply, dict) else None
    if code == 'busy':  # the agent started a turn by itself: send after it
        held_messages.update(pane, first['id'], sending=False)
        return None
    held_messages.update(pane, first['id'], sending=False, held=True, unsure=code in (None, 'outcome_unknown'))
    return 'held'


def stop_turn(entry, *, turn=None, pool=None, run=None):
    """Cancel the exact turn token the user saw; missing or mismatched tokens are refused."""
    if not isinstance(turn, str) or not turn.strip():
        raise HostStale('Reload this tab before stopping: the active turn token is missing.')
    sess, snap = _require_session(entry, pool=pool, fresh=True, run=run)
    live_turn = snap.get('turn')
    if not isinstance(live_turn, dict) or not isinstance(live_turn.get('token'), str):
        raise HostStale(f'{agent_name(entry)} is not running a turn.')
    if live_turn['token'] != turn:
        raise HostStale('That turn has already ended.')
    # As the host does with its queue: after Stop nothing is sent by itself, also after a server restart.
    if not held_messages.hold_all(entry['id']):
        raise RuntimeError('Tether could not save the queued messages, so it did not stop the turn. Try again.')
    reply = sess.call('cancel', timeout=15.0, session=snap['session_id'], turn=turn)
    if not isinstance(reply, dict) or reply.get('ok') is not True:
        code = reply.get('code') if isinstance(reply, dict) else 'error'
        msg = (reply.get('error') if isinstance(reply, dict) else None) or f'Could not stop {agent_name(entry)}.'
        if code in ('stale', 'turn_ended'):
            raise HostStale(msg)
        raise RuntimeError(msg)
    if entry.get('agent') == 'codex':
        _stop_turn_commands(entry, sess, snap['session_id'], turn, live_turn['started_at'])
    return reply.get('result') or {}


def _stop_turn_commands(entry, sess, session, turn, since):
    """End the commands that a stopped Codex turn started. Codex keeps them running as background terminals.

    The adapter names such a command only after the turn ended, so Tether keeps looking for a moment. Commands of
    earlier turns stay: the user can have asked for them, for example a development server."""
    def running(snap):
        return (snap.get('turn') or {}).get('token')

    def left(snap):
        return [task for task in snap.get('tasks') or []
                if (task['turn'] == turn if task.get('turn') else task.get('started_at', 0) >= since)]

    deadline = time.monotonic() + STOP_TURN_SECONDS
    while running(snap := sess.snapshot(fresh=True)) == turn:
        if time.monotonic() >= deadline:
            raise RuntimeError(f'{agent_name(entry)} has not confirmed the stop. Its turn can still be running.')
        time.sleep(.1)
    settled, asked = time.monotonic() + STOP_SETTLE_SECONDS, set()
    while True:
        for task in left(snap):
            if task.get('can_stop') and task['id'] not in asked:
                asked.add(task['id'])  # one failure must not keep the next command running: the check below reports it
                sess.call('stop_task', timeout=5.0, session=session, task_id=task['id'])
        if time.monotonic() >= settled:
            break
        time.sleep(.2)
        snap = sess.snapshot(fresh=True)
    if names := [task['name'][:80] for task in left(sess.snapshot(fresh=True))]:
        raise RuntimeError(f'{agent_name(entry)} stopped, but its command still runs: {"; ".join(names)[:400]}')


def stop_task(entry, task_id, *, pool=None, run=None):
    """Stop one background task of a direct Claude or Codex tab. Returns only after the agent confirms the stop."""
    sess, snap = _require_session(entry, pool=pool, fresh=True, run=run)
    reply = sess.call('stop_task', timeout=15.0, session=snap['session_id'], task_id=task_id)
    if isinstance(reply, dict) and reply.get('code') == 'invalid':  # the host started before it knew this operation
        raise RuntimeError('This tab started before Tether could stop tasks on a direct connection. Restart the tab '
                           'or choose Switch to terminal in the tab menu when it is idle.')
    if not isinstance(reply, dict) or reply.get('ok') is not True:
        msg = (reply.get('error') if isinstance(reply, dict) else None) or \
            f'{agent_name(entry)} did not confirm the stop in time. The task may still stop.'
        raise HostStale(msg) if isinstance(reply, dict) and reply.get('code') == 'stale' else RuntimeError(msg)


def answer_approval(entry, identifier, action=None, *, choice=None, option_id=None, request_id=None,
                    tool_call_id=None, instance=None, feedback=None, on_answer=None, pool=None, run=None):
    """Answer a pending ACP `session/request_permission` bound to pane + instance + session + request_id + toolCallId.

    All provided selectors (`option_id`, `choice`, `action`) are resolved independently; any invalid,
    ambiguous, or conflicting combination is refused rather than resolved by precedence.
    """
    if feedback is not None and (not isinstance(feedback, str) or feedback.strip()):
        raise ValueError(f'{agent_name(entry)} ACP approvals do not support feedback text.')
    if choice is None and option_id is None and action is None:
        raise ValueError('Invalid approval action.')
    if action is not None and action not in ('approve', 'reject'):
        raise ValueError('Invalid approval action.')
    parsed = _parse_approval_token(identifier)
    if parsed is None:
        raise HostStale('This approval is no longer waiting.')
    tok_instance, approval_id = parsed
    if instance is not None and instance != tok_instance:
        raise HostStale('This approval belongs to another start of this tab.')
    sess, snap = _require_session(entry, pool=pool, fresh=True, run=run)
    if snap.get('instance') != tok_instance:
        raise HostStale('This approval belongs to an earlier start of this tab.')
    pending = next((p for p in snap.get('pending', [])
                    if p.get('approval_id') == approval_id and p.get('kind', 'permission') == 'permission'), None)
    if pending is None:
        raise HostStale('This approval is no longer waiting.')
    if request_id is not None and not (type(request_id) is type(pending['request_id']) and request_id == pending['request_id']):
        raise HostStale('This approval request id does not match.')
    if tool_call_id is not None and tool_call_id != pending['tool_call_id']:
        raise HostStale('This approval tool call id does not match.')
    options = pending.get('options') or []
    resolved = []
    if option_id is not None:
        if not isinstance(option_id, str):
            raise ValueError(f'{agent_name(entry)} did not offer this choice.')
        matches = [o for o in options if o.get('optionId') == option_id]
        if len(matches) != 1:
            raise ValueError(f'{agent_name(entry)} did not offer this choice.')
        resolved.append(matches[0])
    if choice is not None:
        if not isinstance(choice, int) or isinstance(choice, bool) or not 1 <= choice <= len(options):
            raise ValueError(f'{agent_name(entry)} did not offer this choice.')
        resolved.append(options[choice - 1])
    if action is not None:
        want_kind = 'allow_once' if action == 'approve' else 'reject_once'
        matches = [o for o in options if o.get('kind') == want_kind]
        if len(matches) != 1:
            raise ValueError(f'{agent_name(entry)} did not offer a unique choice for this action.')
        resolved.append(matches[0])
    if not resolved:
        raise ValueError(f'{agent_name(entry)} did not offer this choice.')
    first_id = resolved[0].get('optionId')
    if any(opt.get('optionId') != first_id for opt in resolved[1:]):
        raise ValueError('Conflicting approval selectors were provided.')
    selected = resolved[0]

    reply = sess.call(
        'answer',
        timeout=15.0,
        pane=entry['id'],
        instance=snap['instance'],
        session=snap['session_id'],
        approval_id=pending['approval_id'],
        request_id=pending['request_id'],
        tool_call_id=pending['tool_call_id'],
        option_id=selected['optionId'],
    )
    if not isinstance(reply, dict) or reply.get('ok') is not True:
        code = reply.get('code') if isinstance(reply, dict) else 'error'
        msg = (reply.get('error') if isinstance(reply, dict) else None) or 'Could not answer approval.'
        if code == 'stale':
            raise HostStale(msg)
        if code == 'invalid':
            raise ValueError(msg)
        raise RuntimeError(msg)
    if on_answer is not None:
        on_answer('approve' if str(selected.get('kind', '')).startswith('allow') else 'reject')
    return reply.get('result') or {'answered': True}


def answer_menu_question(entry, choice, *, label=None, revision=None, digest=None, pool=None, run=None):
    """Answer a user-input `session/request_permission` shown as a menu question card."""
    if revision is not None and digest is not None and revision != digest:
        raise ValueError('Conflicting question tokens were provided.')
    token_rev = revision if revision is not None else digest
    if not isinstance(token_rev, str) or not token_rev:
        raise HostStale('The question changed or is no longer open.')
    sess, snap = _require_session(entry, pool=pool, fresh=True, run=run)
    matched = None
    for p in snap.get('pending', []):
        if not is_user_input_permission(p):
            continue
        rev = _menu_revision(snap['instance'], snap['session_id'], p['approval_id'],
                             p['request_id'], p['tool_call_id'])
        if rev == token_rev:
            matched = p
            break
    if matched is None:
        raise HostStale('The question changed or is no longer open.')
    options = matched.get('options') or []
    if not isinstance(choice, int) or isinstance(choice, bool) or not 1 <= choice <= len(options):
        raise ValueError('Choose an option first.')
    selected = options[choice - 1]
    if label is not None and selected.get('name') != label:
        raise HostStale('The question changed or is no longer open.')
    token = _approval_token(snap['instance'], matched['approval_id'])
    return answer_approval(entry, token, option_id=selected['optionId'], request_id=matched['request_id'],
                           tool_call_id=matched['tool_call_id'], instance=snap['instance'], pool=pool, run=run)


def answer_question(entry, body, *, pool=None, run=None):
    """Answer an ACP `elicitation/create` question card sent via `/mobile/api/ask-answer`."""
    if not isinstance(body, dict):
        raise ValueError('Invalid answer.')
    token = body.get('id')
    nonce = body.get('nonce')
    choice = body.get('choice')
    if choice == 'handoff':
        raise ValueError(f'{agent_name(entry)} ACP questions cannot be answered in the terminal. Answer in chat instead.')
    parsed = _parse_approval_token(token)
    if parsed is None or not isinstance(nonce, str) or choice not in ('answer', 'deny'):
        raise ValueError('Invalid question answer.')
    tok_instance, approval_id = parsed
    sess, snap = _require_session(entry, pool=pool, fresh=True, run=run)
    if snap.get('instance') != tok_instance:
        raise HostStale('This request is no longer waiting.')
    pending = next((p for p in snap.get('pending', [])
                    if p.get('approval_id') == approval_id and p.get('kind') == 'elicitation'), None)
    if pending is None or str(pending['request_id']) != nonce:
        raise HostStale('This request is no longer waiting.')

    fields = {
        'pane': entry['id'],
        'instance': snap['instance'],
        'session': snap['session_id'],
        'approval_id': pending['approval_id'],
        'request_id': pending['request_id'],
        'tool_call_id': pending.get('tool_call_id') or '',
    }
    if choice == 'answer':
        content = _build_elicitation_content(pending.get('elicitation'), body.get('answers'))
        fields.update(action='accept', content=content)
    else:
        fields['action'] = 'decline'

    reply = sess.call('answer_elicitation', timeout=15.0, **fields)
    if not isinstance(reply, dict) or reply.get('ok') is not True:
        code = reply.get('code') if isinstance(reply, dict) else 'error'
        msg = (reply.get('error') if isinstance(reply, dict) else None) or 'Could not send the answer.'
        if code == 'stale':
            raise HostStale(msg)
        if code == 'invalid':
            raise ValueError(msg)
        raise RuntimeError(msg)
    return {'status': 'submitted'}


def _model_options_from_config(config_options, agent='antigravity'):
    model_opt = _find_config(config_options, 'model')
    effort_opt = _effort_option(config_options)
    efforts = [c['value'] for c in _flat_choices(effort_opt)] if effort_opt else []
    current_effort = effort_opt.get('currentValue') if effort_opt else None
    current_model = model_opt.get('currentValue') if model_opt else None
    models = [
        {
            'id': c['value'],
            'label': c.get('name') or c['value'],
            'current': c['value'] == current_model,
            'effort': bool(efforts),
        }
        for c in _flat_choices(model_opt)
    ]
    return {
        'agent': agent,
        'channel': CHANNEL,
        'models': models,
        'efforts': efforts,
        'current_effort': current_effort,
        'config_options': config_options,
    }


def model_options(entry, *, pool=None, run=None):
    _sess, snap = _require_session(entry, pool=pool, fresh=True, run=run)
    return _model_options_from_config(snap.get('config_options') or [], entry.get('agent') or 'antigravity')


def set_model(entry, model, effort=None, *, label=None, active=False, confirm=True, pool=None, run=None):
    agent = entry.get('agent') or 'antigravity'
    sess, snap = _require_session(entry, pool=pool, fresh=True, run=run)
    opts = snap.get('config_options') or []
    model_opt = _find_config(opts, 'model')
    if model_opt is None:
        raise RuntimeError(f'{agent_name(entry)} did not expose model options.')
    choices = _flat_choices(model_opt)
    target = next((c for c in choices if c['value'] == model), None)
    if target is None:
        raise ValueError(f'{agent_name(entry)} does not offer model {model!r}.')
    shown = target.get('name') or target['value']
    if label is not None and shown != label:
        raise HostStale('The model list changed. Refresh and choose again.')
    effort_opt = _effort_option(opts)
    effort_choices = [c['value'] for c in _flat_choices(effort_opt)] if effort_opt else []
    if active:
        if not effort:
            raise ValueError('Choose an effort level.')
        if model_opt.get('currentValue') != model:
            raise HostStale('The current model changed. Refresh and choose again.')
        if not effort_opt or effort not in effort_choices:
            raise ValueError(f'{agent_name(entry)} does not offer effort {effort!r}.')
        if not confirm:
            return {
                'model': shown,
                'effort': effort,
                'dry_run': True,
                **_model_options_from_config(opts, agent),
            }
        reply = sess.call('set_config', timeout=35.0, session=snap['session_id'],
                          config_id=effort_opt['id'], value=effort)
        if not isinstance(reply, dict) or reply.get('ok') is not True:
            raise RuntimeError((reply.get('error') if isinstance(reply, dict) else None) or 'Could not change effort.')
        updated = (reply.get('result') or {}).get('config_options') or opts
        return {
            'message': f"Effort set to {effort}.",
            **_model_options_from_config(updated, agent),
        }

    if effort and effort_opt and effort not in effort_choices:
        raise ValueError(f'{agent_name(entry)} does not offer effort {effort!r}.')
    if not confirm:
        return {
            'model': shown,
            'effort': effort or (effort_opt.get('currentValue') if effort_opt else None),
            'dry_run': True,
            **_model_options_from_config(opts, agent),
        }

    reply = sess.call('set_config', timeout=35.0, session=snap['session_id'], config_id='model', value=model)
    if not isinstance(reply, dict) or reply.get('ok') is not True:
        raise RuntimeError((reply.get('error') if isinstance(reply, dict) else None) or 'Could not change model.')
    updated = (reply.get('result') or {}).get('config_options') or opts
    shown = next((c.get('name') or c['value'] for c in _flat_choices(_find_config(updated, 'model'))
                  if c['value'] == model), model)
    if effort:
        effort_opt = _effort_option(updated)
        if not effort_opt or not any(c['value'] == effort for c in _flat_choices(effort_opt)):
            raise RuntimeError(
                f'Model changed to {shown}, but effort could not be set to {effort}: '
                f'{shown} does not offer {effort} effort.'
            )
        eff_reply = sess.call('set_config', timeout=35.0, session=snap['session_id'],
                              config_id=effort_opt['id'], value=effort)
        if not isinstance(eff_reply, dict) or eff_reply.get('ok') is not True:
            err = (eff_reply.get('error') if isinstance(eff_reply, dict) else None) or 'Could not change effort.'
            raise RuntimeError(f'Model changed to {shown}, but effort could not be set to {effort}: {err}')
        updated = (eff_reply.get('result') or {}).get('config_options') or updated
        return {
            'message': f'Model set to {shown} with {effort} effort.',
            **_model_options_from_config(updated, agent),
        }
    return {
        'message': f'Model set to {shown}.',
        **_model_options_from_config(updated, agent),
    }


def set_mode(entry, mode, *, pool=None, run=None):
    sess, snap = _require_session(entry, pool=pool, fresh=True, run=run)
    opts = snap.get('config_options') or []
    mode_opt = _find_config(opts, 'mode')
    if mode_opt is None:
        raise RuntimeError(f'{agent_name(entry)} did not expose mode options.')
    offered = [c['value'] for c in _flat_choices(mode_opt)]
    planning = entry.get('agent') == 'codex' and _find_config(opts, codex_acp.PLAN_CONFIG) is not None
    if planning:
        offered.append('plan')
    if isinstance(mode, str) and entry.get('agent') == 'claude':
        mode = claude_acp.MODE_IDS.get(mode, mode)
    if not isinstance(mode, str) or mode not in offered:
        raise ValueError(f"Choose one of: {', '.join(mode_key(entry, item) for item in offered)}.")
    if planning and mode == 'plan':
        changes = [(codex_acp.PLAN_CONFIG, 'plan')]
    else:  # the permission mode first: Plan mode must not end under a looser one than the user chose
        changes = [('mode', mode), *([(codex_acp.PLAN_CONFIG, 'default')] if planning and in_plan(snap) else [])]
    for config_id, value in changes:
        reply = sess.call('set_config', timeout=35.0, session=snap['session_id'], config_id=config_id, value=value)
        if not isinstance(reply, dict) or reply.get('ok') is not True:
            raise RuntimeError((reply.get('error') if isinstance(reply, dict) else None) or 'Could not change mode.')
        opts = (reply.get('result') or {}).get('config_options') or opts
    return {'mode': mode_key(entry, shown_mode({'config_options': opts}) or mode), 'config_options': opts}


def close_host(pane, *, expected_instance=None, allowed_pids=None, run=None, timeout=5.0, wait_exit=2.0, pool=None,
               only_idle=False):
    """Ask a pane's ACP host to send session/close and shut down cleanly before kill-pane.

    only_idle: the host checks that no work runs in the same step that starts the close. HostError when it refuses,
    cannot be reached or does not end: then the caller must leave the pane alone."""
    if only_idle:
        wait_exit = IDLE_CLOSE_WAIT
    pool = pool or POOL
    if not isinstance(pane, str) or not _PANE.fullmatch(pane) or not pool._candidates(pane, paths.acp_runtime()):
        pool.forget(pane)
        if only_idle:  # no ready file, or an unreadable folder, does not prove that the host has exited
            raise HostError('Tether could not reach the agent in this tab. Try again.')
        return False
    if allowed_pids is None and _is_custom_run(run):
        allowed_pids = pane_tree_pids(pane, run=run)
    sess = pool.connect(pane, expected_instance=expected_instance, allowed_pids=allowed_pids, timeout=2.0)
    if sess is None:
        pool.forget(pane)
        if only_idle:
            raise HostError('Tether could not reach the agent in this tab. Try again.')
        return False
    snap = sess.snapshot()
    pid = snap.get('pid')
    try:
        reply = sess.call('close', timeout=timeout, session=snap['session_id'], **({'only_idle': True} if only_idle else {}))
        if only_idle and (not isinstance(reply, dict) or reply.get('ok') is not True):
            raise HostError((reply.get('error') if isinstance(reply, dict) else None) or 'The agent did not close. Try again.')
    except (OSError, TimeoutError, RuntimeError) as exc:
        if only_idle:
            raise exc if isinstance(exc, HostError) else HostError('The agent did not answer the close. Try again.') from exc
    deadline = time.monotonic() + wait_exit
    while time.monotonic() < deadline:
        if sess.closed and (not isinstance(pid, int) or _pid_gone(pid)):
            break
        time.sleep(0.05)
    else:
        if only_idle:
            raise HostError('The agent has not stopped yet. Open the tab to check.')
    pool.forget(pane)
    return True


# --- launch command & startup wait ----------------------------------------------------------------------------------

def split_model_effort(model, effort=None):
    """Split a TUI-style model slug like `gemini-4-neon-high` into ACP `(model, thought_level)` config values."""
    if not model:
        return None, effort
    if effort is None:
        m = _MODEL_EFFORT_SUFFIX.fullmatch(model)
        if m:
            return m.group(1), m.group(2)
    return model, effort


def host_command(cwd, *, pane, resume=None, model=None, effort=None, mode=None, full_auto=False,
                 credential=None, agy_binary=None, runtime_dir=None, settings=None,
                 port=None, tether_host=None, server_script=None, agent='antigravity', plan=False, context=None):
    """Build the shell command that launches `server/agy_acp_host.py` inside a tmux pane. context: the brief of the chat
    that /clear ended; a resumed chat that started with one gets it again."""
    if credential not in (None, antigravity_provider.VERTEX):
        raise ValueError(UNSUPPORTED_CREDENTIAL)
    cfg_host, cfg_port, cfg_script = server_config()
    host = tether_host or cfg_host
    port = cfg_port if port is None else int(port)
    script = server_script or cfg_script
    rdir = os.fspath(runtime_dir) if runtime_dir is not None else os.fspath(paths.acp_runtime())
    argv = [
        paths.AGENT_PYTHON,
        str(HOST_SCRIPT),
        '--cwd', os.path.realpath(cwd),
        '--pane', pane,
        '--port', str(port),
        '--tether-host', host,
        '--server-script', str(script),
        '--runtime-dir', rdir,
    ]
    if agent in ADAPTED:
        argv += ['--agent', agent]
    if resume:
        argv += ['--resume', resume]
    if agent == 'claude' and (context := context or cleared_chats.path(resume)):
        argv += ['--context', os.fspath(context)]
    if agy_binary:
        argv += ['--agy', os.fspath(agy_binary)]
    if credential == antigravity_provider.VERTEX:
        argv += ['--credential', 'vertex']
    if full_auto:
        argv.append('--full-auto')
    if settings is not None:
        argv += ['--settings', os.fspath(settings)]
    acp_model, acp_effort = (model, effort) if agent in ADAPTED else split_model_effort(model, effort)
    if acp_model:
        argv += ['--config', f'model={acp_model}']
    if acp_effort:
        argv += ['--config', f"{EFFORT_IDS.get(agent, 'thought_level')}={acp_effort}"]
    if mode:
        argv += ['--config', f'mode={mode}']
    if plan:
        argv += ['--config', f'{codex_acp.PLAN_CONFIG}=plan']
    return shlex.join(argv)


def wait_ready(pane, *, timeout=START_READY_TIMEOUT, run=subprocess.run, runtime_dir=None, pool=None,
               sleep=time.sleep, agent='antigravity'):
    """Wait for the ACP host inside `pane`'s process tree to publish its ready file and verify via hello."""
    pool = pool or POOL
    name = agent_name({'agent': agent})
    deadline = time.monotonic() + float(timeout)
    saw_host = False
    while time.monotonic() < deadline:
        # Prove the pane's current process tree so a reused pane ID never binds an older host outside this pane.
        allowed = pane_tree_pids(pane, run=run)
        if allowed:
            sess = pool.connect(
                pane,
                allowed_pids=allowed,
                runtime_dir=runtime_dir,
                timeout=min(3.0, max(0.1, deadline - time.monotonic())),
            )
            if sess is not None:
                snap = sess.snapshot()
                if snap.get('session_id') and snap.get('state') not in ('starting', 'closing', 'exited'):
                    try:
                        run([paths.TMUX, 'set-option', '-p', '-t', pane, '@acp_socket', sess.socket_path],
                            check=True, capture_output=True, timeout=5)
                    except (OSError, subprocess.SubprocessError):
                        pass
                    return sess
        # Fail fast if the pane died or the host exited back to a shell before becoming ready.
        try:
            probe = run([paths.TMUX, 'display-message', '-p', '-t', pane, '#{pane_dead}\t#{pane_current_command}'],
                        capture_output=True, text=True, timeout=2)
            if probe.returncode != 0:
                raise HostError(f'The {name} ACP pane closed before the host became ready.')
            dead, _, cmd = probe.stdout.strip().partition('\t')
            if dead == '1':
                raise HostError(f'The {name} ACP host exited before becoming ready.')
            if _PYTHON.fullmatch(cmd.strip()):
                saw_host = True
            elif saw_host and cmd.strip() in ('sh', 'bash', 'zsh', 'fish', 'dash'):
                raise HostError(f'The {name} ACP host exited before becoming ready.')
        except HostError:
            raise
        except (OSError, subprocess.SubprocessError):
            pass
        pause = min(0.15, deadline - time.monotonic())
        if pause > 0:
            sleep(pause)
    raise HostError(f'{name} ACP host did not become ready within {timeout:g} s.')

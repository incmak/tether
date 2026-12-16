"""Post-start watcher for Antigravity tabs launched with --sandbox (B1514).

When agy is launched with --dangerously-skip-permissions --sandbox, its pre-start
AppArmor check can pass while its runtime terminal sandbox still fails ~3 s after
start. agy then logs `Terminal sandbox unavailable: ...` to its own log file and
runs commands unsandboxed and auto-approved.

This module binds each watched pane's exact agy process PID to its own log file
under <agy_root>/log/ (never cli.log or "newest file"), scans it incrementally for
a real glog `Terminal sandbox unavailable` line, and alerts the user without
pressing keys or stopping/killing the tab. If a log cannot be tied unambiguously
to the process, it logs that the check could not run and refuses to guess.
"""
from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

import paths
import procinfo
import push

SANDBOX_UNAVAILABLE = 'Terminal sandbox unavailable'
SANDBOX_FAILED_PREFIX = 'Sandbox failed after start:'
SANDBOX_UNCHECKED_PREFIX = 'Sandbox check could not run:'
CLI_LOG_RE = re.compile(r'^cli-(\d{8}_\d{6})\.log$')
_GLOG_PREFIX = r'^[IWEF]\d{4}\s+\d{2}:\d{2}:\d{2}\.\d+\s+\d+\s+\S+:\d+\]\s+'
PID_LINE_RE = re.compile(
    _GLOG_PREFIX + r'(?:Starting language server process with pid (\d+)|Starting ACP server \(pid (\d+),)'
)
SANDBOX_UNAVAILABLE_RE = re.compile(
    _GLOG_PREFIX + r'Terminal sandbox unavailable(?::\s*(.*))?$'
)
_PANE_NUM_RE = re.compile(r'^%(\d{1,9})$')
_AGY_COMM_NAMES = frozenset({'agy', 'exe'})
# Every value-taking flag accepted by `agy` and `agy acp` (verified against agy 1.5.31).
_VALUE_FLAGS = frozenset({
    'add-dir', 'agent', 'app-data-dir', 'app_data_dir', 'cli_dir_name', 'cli_log_file',
    'cloud_code_endpoint', 'conversation', 'effort', 'gemini-dir', 'gemini_dir', 'i',
    'ide-mcp-port', 'ide_mcp_port', 'input-format', 'json-schema', 'log-file', 'mode',
    'model', 'output-format', 'override_user_agent_name', 'p', 'print', 'print-timeout',
    'project', 'prompt', 'prompt-interactive', 'r', 'resume', 'settings',
})
_GO_TRUE = frozenset({'1', 't', 'T', 'true', 'TRUE', 'True'})
_GO_FALSE = frozenset({'0', 'f', 'F', 'false', 'FALSE', 'False'})
_HEAD_BYTES = 16384
_CHUNK_BYTES = 65536
_MAX_SCAN_BYTES = 512 * 1024
_MAX_PARTIAL_BYTES = 65536
_MAX_DIR_SCAN = 25
_NOTICE_REASON_LIMIT = 200
_ASK_LIMIT = 160
_BIND_TIMEOUT = 30.0
_MAX_INITIAL_AGE = 120.0
_MTIME_SKEW = 5.0
_NAME_STAMP_SKEW = 3660.0  # 1 hour + 60 s margin for DST fall-back and clock skew


@dataclass(frozen=True)
class BoundLog:
    path: Path
    dev: int
    ino: int


@dataclass
class _WatchState:
    pane: str
    pid: int
    process_start: str
    process_key: str
    agy_root: Path
    acp: bool
    auto_approved: bool
    first_seen: float
    bound: BoundLog | None = None
    offset: int = 0
    partial: bytes = b''
    skip_until_newline: bool = False
    done: bool = False
    missing_ticks: int = 0


def _acp_log_re(pid):
    return re.compile(rf'^acp-server-\d{{8}}_\d{{6}}-{int(pid)}\.log$')


def _parse_go_bool(value):
    if value in _GO_TRUE:
        return True
    if value in _GO_FALSE:
        return False
    return None


def _is_agy_process(pid, args, proc):
    try:
        name = procinfo.comm(pid, proc)
    except OSError:
        name = os.path.basename(args[0]) if args else ''
    return name in _AGY_COMM_NAMES or name.startswith('agy.')


def process_flags(pid, *, proc=None):
    """Parse --sandbox and --dangerously-skip-permissions from a live agy process's argv.

    Returns None when the process is unreadable, foreign-owned, or not an agy chat/acp process.
    """
    proc = Path(procinfo.ROOT) if proc is None else Path(proc)
    try:
        if procinfo.uid(pid, proc) != os.getuid():
            return None
        raw = procinfo.argv(pid, proc)
    except OSError:
        return None
    while raw and raw[-1] == b'':
        raw.pop()
    if not raw:
        return None
    args = [arg.decode('utf-8', errors='replace') for arg in raw]
    if not _is_agy_process(pid, args, proc):
        return None
    index = 1
    acp = False
    if index < len(args) and args[index] == 'acp':
        acp = True
        index += 1
    elif index < len(args) and not args[index].startswith('-'):
        return None  # Subcommand (usage, models, login, ...) or positional-only call.
    sandbox = False
    skip_perms = False
    while index < len(args):
        arg = args[index]
        if arg == '--' or not arg.startswith('-') or arg == '-':
            break
        body = arg[2:] if arg.startswith('--') else arg[1:]
        name, has_eq, value = body.partition('=')
        if name == 'sandbox':
            parsed = _parse_go_bool(value) if has_eq else True
            if parsed is not None:
                sandbox = parsed
        elif name == 'dangerously-skip-permissions':
            parsed = _parse_go_bool(value) if has_eq else True
            if parsed is not None:
                skip_perms = parsed
        elif name in _VALUE_FLAGS and not has_eq:
            index += 2
            continue
        index += 1
    return {'sandbox': sandbox, 'dangerously_skip_permissions': skip_perms, 'acp': acp}


def parse_pid_lines(text):
    """Return the set of integer PIDs declared by glog startup lines in `text`."""
    found = set()
    for line in text.splitlines():
        match = PID_LINE_RE.match(line.rstrip('\r'))
        if match:
            found.add(int(match.group(1) or match.group(2)))
    return found


def parse_sandbox_unavailable(text):
    """Return the sandbox-unavailable reason from a glog line in `text`, or None.

    Requires a real glog line prefix so user prompts or settings dumps that quote
    'Terminal sandbox unavailable' do not false-positive.
    """
    found = None
    for line in text.splitlines():
        match = SANDBOX_UNAVAILABLE_RE.match(line.rstrip('\r'))
        if match:
            detail = (match.group(1) or '').strip()
            found = detail or SANDBOX_UNAVAILABLE
    return found


def _sanitize_reason(reason, *, limit=_NOTICE_REASON_LIMIT, default='terminal sandbox unavailable'):
    raw = reason if isinstance(reason, str) else ''
    cleaned = ''.join(ch if ord(ch) >= 32 and ord(ch) != 127 else ' ' for ch in raw)
    text = ' '.join(cleaned.split()) or default
    if len(text) > limit:
        text = text[:limit - 1].rstrip() + '…'
    return text


def sandbox_failed_notice(reason, *, auto_approved=True):
    """Single-line tab notice for @agy_launch_notice (safe for tmux tab-separated listing)."""
    detail = _sanitize_reason(reason, limit=_NOTICE_REASON_LIMIT)
    tail = 'commands run unsandboxed and auto-approved.' if auto_approved else 'commands run unsandboxed.'
    return f'{SANDBOX_FAILED_PREFIX} {detail} — {tail}'


def sandbox_unchecked_notice(reason):
    """Quiet single-line tab notice for @agy_launch_notice when the sandbox watch could not run (B1523)."""
    detail = _sanitize_reason(reason, limit=_NOTICE_REASON_LIMIT, default='could not verify sandbox status')
    return f'{SANDBOX_UNCHECKED_PREFIX} {detail}'


def is_watch_notice(notice):
    """True for notices written by agy_sandbox_watch (as opposed to launch-path Default fallback notices)."""
    return isinstance(notice, str) and (
        notice.startswith(SANDBOX_FAILED_PREFIX) or notice.startswith(SANDBOX_UNCHECKED_PREFIX)
    )


def sandbox_failed_alert_text(reason, *, auto_approved=True):
    """Concise single-line summary for Needs you and push notifications."""
    lead = ('Sandbox failed: commands run unsandboxed and auto-approved'
            if auto_approved else 'Sandbox failed: commands run unsandboxed')
    detail = _sanitize_reason(reason, limit=max(20, _ASK_LIMIT - len(lead) - 3))
    text = f'{lead} ({detail})'
    return text if len(text) <= _ASK_LIMIT else text[:_ASK_LIMIT - 1].rstrip() + '…'


def _verify_process(pid, expected_start, proc):
    try:
        return procinfo.uid(pid, proc) == os.getuid() and procinfo.start_ticks(pid, proc) == expected_start
    except (OSError, ValueError):
        return False


def _open_regular_owned(path):
    """Open `path` without following symlinks, verifying a regular file owned by current UID."""
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            os.close(fd)
            return None, None
        return fd, st
    except BaseException:
        os.close(fd)
        raise


def _read_fd_head(pid, fd_name, target_path, proc):
    """Read the head of an open log FD, returning (head_bytes, st) or (None, None)."""
    if not procinfo.DARWIN:
        try:
            with procinfo.open_fd_file(pid, fd_name, proc) as stream:
                st = os.fstat(stream.fileno())
                if st.st_uid != os.getuid():
                    return None, None
                return stream.read(_HEAD_BYTES), st
        except (OSError, ValueError):
            return None, None
    try:
        fd, st = _open_regular_owned(target_path)
    except OSError:
        return None, None
    if fd is None:
        return None, None
    try:
        with os.fdopen(fd, 'rb') as stream:
            return stream.read(_HEAD_BYTES), st
    except OSError:
        return None, None


def _header_pid_status(head_bytes, pid):
    # If the read hit _HEAD_BYTES, drop any trailing incomplete line so a cut line cannot misparse.
    if len(head_bytes) >= _HEAD_BYTES and b'\n' in head_bytes:
        head_bytes = head_bytes.rsplit(b'\n', 1)[0]
    declared = parse_pid_lines(head_bytes.decode('utf-8', errors='replace'))
    if declared - {pid}:
        return 'foreign'
    if pid in declared:
        return 'match'
    return 'none'


def bind_log(pid, expected_start, agy_root, *, acp=False, proc=None, wall_clock=time.time):
    """Bind one agy process to its own log file under <agy_root>/log/.

    Returns:
      ('bound', BoundLog)      when uniquely tied to `pid`
      ('pending', None)        when the log is not ready yet
      ('ambiguous', reason)    when evidence is conflicting/untrusted; caller must refuse to guess
      ('gone', None)           when the process exited or its start time changed
    """
    proc = Path(procinfo.ROOT) if proc is None else Path(proc)
    if not _verify_process(pid, expected_start, proc):
        return 'gone', None

    log_dir = Path(agy_root) / 'log'
    try:
        dir_st = os.lstat(log_dir)
    except FileNotFoundError:
        return 'pending', None
    except OSError:
        return 'ambiguous', 'log directory unreadable'
    if stat.S_ISLNK(dir_st.st_mode) or not stat.S_ISDIR(dir_st.st_mode) or dir_st.st_uid != os.getuid():
        return 'ambiguous', 'log directory is not a user-owned directory'
    try:
        log_dir_real = log_dir.resolve()
    except OSError:
        return 'ambiguous', 'log directory could not be resolved'

    name_re = _acp_log_re(pid) if acp else CLI_LOG_RE

    # Primary: exact kernel tie via open file descriptors of `pid`.
    fd_candidates = {}
    try:
        targets = procinfo.fd_targets(pid, proc)
    except OSError:
        targets = None
    if targets is not None:
        for fd_name, target in targets:
            if not target or target.endswith(' (deleted)'):
                continue
            target_path = Path(target)
            if not name_re.fullmatch(target_path.name):
                continue
            try:
                if target_path.parent.resolve() != log_dir_real:
                    continue
                if os.path.islink(log_dir_real / target_path.name):
                    return 'ambiguous', f'log file {target_path.name} is a symlink'
            except OSError:
                continue
            fd_candidates.setdefault(target_path.name, (fd_name, log_dir_real / target_path.name))

    if len(fd_candidates) > 1:
        return 'ambiguous', f'process holds {len(fd_candidates)} log files open'
    if len(fd_candidates) == 1:
        fd_name, log_path = next(iter(fd_candidates.values()))
        head, st = _read_fd_head(pid, fd_name, log_path, proc)
        if not _verify_process(pid, expected_start, proc):
            return 'gone', None
        if head is None or st is None:
            return 'pending', None
        status = _header_pid_status(head, pid)
        if status == 'foreign':
            return 'ambiguous', f'log {log_path.name} contains another agy PID'
        if status == 'match':
            return 'bound', BoundLog(path=log_path, dev=st.st_dev, ino=st.st_ino)
        return 'pending', None

    # Fallback: bounded PID-verified scan of recent logs in log_dir (e.g. macOS or ACP without an open FD).
    wall_now = wall_clock()
    try:
        proc_start_sec = procinfo.start_ms(expected_start, proc, now=wall_now) / 1000.0
    except (OSError, ValueError):
        return 'pending', None

    # Filter cli-YYYYMMDD_HHMMSS.log by filename timestamp before stat() to avoid stat'ing thousands of old logs.
    local_min = time.strftime('%Y%m%d_%H%M%S', time.localtime(proc_start_sec - _NAME_STAMP_SKEW))
    utc_min = time.strftime('%Y%m%d_%H%M%S', time.gmtime(proc_start_sec - _NAME_STAMP_SKEW))
    utc_max = time.strftime('%Y%m%d_%H%M%S', time.gmtime(wall_now + _NAME_STAMP_SKEW))

    uid = os.getuid()
    candidates = []
    try:
        with os.scandir(log_dir_real) as entries:
            for entry in entries:
                match = name_re.fullmatch(entry.name)
                if not match:
                    continue
                if not acp:
                    stamp = match.group(1)
                    if stamp < local_min and not (utc_min <= stamp <= utc_max):
                        continue
                try:
                    if entry.is_symlink():
                        continue
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode) or st.st_uid != uid:
                    continue
                if st.st_mtime < proc_start_sec - _MTIME_SKEW:
                    continue
                candidates.append((st.st_mtime, Path(entry.path)))
    except OSError:
        return 'pending', None

    candidates.sort(key=lambda item: item[0], reverse=True)
    matched = {}
    for _, path in candidates[:_MAX_DIR_SCAN]:
        try:
            fd, st = _open_regular_owned(path)
        except OSError:
            continue
        if fd is None:
            continue
        try:
            with os.fdopen(fd, 'rb') as stream:
                head = stream.read(_HEAD_BYTES)
        except OSError:
            continue
        if _header_pid_status(head, pid) == 'match':
            matched[(st.st_dev, st.st_ino)] = BoundLog(path=path, dev=st.st_dev, ino=st.st_ino)

    if not _verify_process(pid, expected_start, proc):
        return 'gone', None
    if len(matched) > 1:
        return 'ambiguous', f'{len(matched)} log files matched pid {pid}'
    if len(matched) == 1:
        return 'bound', next(iter(matched.values()))
    return 'pending', None


def _scan_bound_log(state):
    """Incrementally scan a bound log file.

    Returns:
      ('failed', reason)     when a real glog `Terminal sandbox unavailable` line is found
      ('ambiguous', reason)  when the file was swapped or a foreign PID appeared in it
      ('limit', None)        when the scan byte cap was reached
      ('ok', None)           when scanned cleanly with no failure line so far
    """
    bound = state.bound
    if bound is None:
        return 'ok', None
    try:
        fd, st = _open_regular_owned(bound.path)
    except OSError:
        return 'ambiguous', f'bound log {bound.path.name} became unreadable'
    if fd is None:
        return 'ambiguous', f'bound log {bound.path.name} is no longer a user-owned regular file'
    try:
        if (st.st_dev, st.st_ino) != (bound.dev, bound.ino):
            return 'ambiguous', f'bound log {bound.path.name} was replaced on disk'
        stream = os.fdopen(fd, 'rb')
        fd = -1
        with stream:
            if state.offset >= _MAX_SCAN_BYTES:
                return 'limit', None
            if st.st_size <= state.offset:
                return 'ok', None
            stream.seek(state.offset)
            while state.offset < _MAX_SCAN_BYTES:
                to_read = min(_CHUNK_BYTES, _MAX_SCAN_BYTES - state.offset)
                chunk = stream.read(to_read)
                if not chunk:
                    break
                state.offset += len(chunk)
                if state.skip_until_newline:
                    nl = chunk.find(b'\n')
                    if nl == -1:
                        continue
                    chunk = chunk[nl + 1:]
                    state.skip_until_newline = False
                data = state.partial + chunk
                parts = data.split(b'\n')
                complete = parts[:-1]
                tail = parts[-1]
                if len(tail) > _MAX_PARTIAL_BYTES:
                    state.partial = b''
                    state.skip_until_newline = True
                else:
                    state.partial = tail
                if not complete:
                    continue
                block = b'\n'.join(complete).decode('utf-8', errors='replace')
                foreign = parse_pid_lines(block) - {state.pid}
                if foreign:
                    return 'ambiguous', f'log {bound.path.name} shared with agy pid {min(foreign)}'
                reason = parse_sandbox_unavailable(block)
                if reason is not None:
                    return 'failed', reason
            return ('limit', None) if state.offset >= _MAX_SCAN_BYTES else ('ok', None)
    finally:
        if fd >= 0:
            os.close(fd)


class Watcher:
    """Observe live Antigravity panes and alert once when a sandboxed tab's sandbox fails after start."""

    def __init__(self, *, run=subprocess.run, raise_alert=None, notify=None,
                 delivery=lambda: push.DEFAULT_DELIVERY, was_alerted=lambda pane, process_key: False,
                 on_notice_set=lambda: None, clock=time.monotonic, wall_clock=time.time,
                 stderr=None, proc=None, bind_timeout=_BIND_TIMEOUT, watch_window=None,
                 max_initial_age=_MAX_INITIAL_AGE):
        self.run = run
        self.raise_alert = raise_alert
        self.notify = notify
        self.delivery = delivery
        self.was_alerted = was_alerted
        self.on_notice_set = on_notice_set
        self.clock = clock
        self.wall_clock = wall_clock
        self.stderr = stderr
        self.proc = proc
        self.bind_timeout = bind_timeout
        self.watch_window = watch_window
        self.max_initial_age = max_initial_age
        self._states = {}  # (pane, pid, process_start) -> _WatchState
        self._pane_proc = {}  # pane -> last confirmed agy process_key ('pid:start')
        self._stale_notice_ticks = {}  # pane -> consecutive ticks with a changed agy process while old is still alive

    def _log(self, message):
        try:
            print(message, file=sys.stderr if self.stderr is None else self.stderr, flush=True)
        except Exception:  # noqa: BLE001 - diagnostics must never break the monitor
            pass

    def _is_too_old(self, process_start):
        if self.max_initial_age is None:
            return False
        proc = Path(procinfo.ROOT) if self.proc is None else Path(self.proc)
        try:
            started_sec = procinfo.start_ms(process_start, proc, now=self.wall_clock()) / 1000.0
        except (OSError, ValueError):
            return False
        return (self.wall_clock() - started_sec) > self.max_initial_age

    def _set_pane_notice(self, pane, notice, process_key):
        try:
            self.run([paths.TMUX, 'set-option', '-p', '-t', pane, '@agy_launch_notice', notice],
                     check=False, capture_output=True, timeout=5)
            self.run([paths.TMUX, 'set-option', '-p', '-t', pane, '@agy_launch_notice_proc', process_key],
                     check=False, capture_output=True, timeout=5)
            self.on_notice_set()
        except Exception as exc:  # noqa: BLE001 - still deliver Needs you and push
            self._log(f'agy sandbox watch: could not set @agy_launch_notice on {pane}: {exc!r}')

    def _clear_pane_notice(self, pane):
        try:
            self.run([paths.TMUX, 'set-option', '-p', '-u', '-t', pane, '@agy_launch_notice'],
                     check=False, capture_output=True, timeout=5)
            self.run([paths.TMUX, 'set-option', '-p', '-u', '-t', pane, '@agy_launch_notice_proc'],
                     check=False, capture_output=True, timeout=5)
            self.on_notice_set()
        except Exception as exc:  # noqa: BLE001
            self._log(f'agy sandbox watch: could not clear @agy_launch_notice on {pane}: {exc!r}')

    def _maybe_clear_stale_notice(self, entry, pane, process_key):
        """Clear a sandbox-watch notice left over from an earlier agy process in the same pane (B1523).

        Returns True when the notice was cleared on this tick.
        """
        notice = entry.get('agy_launch_notice') or ''
        notice_proc = entry.get('agy_launch_notice_proc') or ''
        if not is_watch_notice(notice):
            self._stale_notice_ticks.pop(pane, None)
            return False
        owner_proc = notice_proc or self._pane_proc.get(pane) or ''
        if not owner_proc or owner_proc == process_key:
            self._stale_notice_ticks.pop(pane, None)
            return False
        proc = Path(procinfo.ROOT) if self.proc is None else Path(self.proc)
        old_pid_s, _, old_start = owner_proc.partition(':')
        old_alive = old_pid_s.isdigit() and bool(old_start) and _verify_process(int(old_pid_s), old_start, proc)
        if old_alive:
            ticks = self._stale_notice_ticks.get(pane, 0) + 1
            if ticks < 2:
                self._stale_notice_ticks[pane] = ticks
                return False
        self._stale_notice_ticks.pop(pane, None)
        self._log(f'agy sandbox watch: cleared stale notice on pane {pane} '
                  f'(process changed from {owner_proc} to {process_key})')
        self._clear_pane_notice(pane)
        return True

    def _emit_unchecked(self, entry, state, reason, *, notice_cleared=False):
        existing = '' if notice_cleared else (entry.get('agy_launch_notice') or '')
        existing_proc = '' if notice_cleared else (entry.get('agy_launch_notice_proc') or '')
        if existing.startswith(SANDBOX_FAILED_PREFIX) and (not existing_proc or existing_proc == state.process_key):
            return
        notice = sandbox_unchecked_notice(reason)
        if existing == notice and existing_proc == state.process_key:
            return
        self._set_pane_notice(state.pane, notice, state.process_key)

    def _emit_alert(self, entry, state, reason, *, loud):
        notice = sandbox_failed_notice(reason, auto_approved=state.auto_approved)
        ask_text = sandbox_failed_alert_text(reason, auto_approved=state.auto_approved)
        self._log(f'agy sandbox watch: pane {state.pane} (pid {state.pid}): {notice}')
        self._set_pane_notice(state.pane, notice, state.process_key)
        if not loud:
            return
        if self.raise_alert is not None:
            thread = None if entry.get('pending_conversation') else (entry.get('thread') or None)
            try:
                self.raise_alert(state.pane, thread, ask_text, process_key=state.process_key, urgent=True)
            except Exception as exc:  # noqa: BLE001 - still send push
                self._log(f'agy sandbox watch: could not raise Needs you alert for {state.pane}: {exc!r}')
        if self.notify is not None:
            mode = (self.delivery() or push.DEFAULT_DELIVERY).get('urgent', 'sound')
            if mode != 'off':
                number = _PANE_NUM_RE.fullmatch(str(state.pane))
                url = f'/chat/open/{number[1]}' if number else '/chat/'
                payload = {
                    'title': push.notification_title(entry),
                    'body': ask_text,
                    'tag': f'agy-sandbox-{state.pane}',
                    'session': state.pane,
                    'priority': 'urgent',
                    'silent': mode == 'silent',
                    'url': url,
                }
                try:
                    self.notify(payload, True)
                except Exception as exc:  # noqa: BLE001
                    self._log(f'agy sandbox watch: push notification failed for {state.pane}: {exc!r}')

    def observe(self, entries, *, loud_panes=None):
        """Check all live sandboxed Antigravity panes. Safe to call on every monitor tick."""
        now = self.clock()
        live_keys = set()
        all_panes = {entry.get('id') for entry in entries if entry.get('id')}
        for entry in entries:
            if (entry.get('agent') != 'antigravity' or entry.get('sleeping') or entry.get('dead')
                    or entry.get('canary')):
                continue
            pane = entry.get('id')
            pid = entry.get('owner_pid')
            started = entry.get('process_start')
            if not pane or not isinstance(pid, int) or not started:
                continue
            key = (pane, pid, str(started))
            live_keys.add(key)
            state = self._states.get(key)
            try:
                if state is None:
                    flags = process_flags(pid, proc=self.proc)
                    if flags is None:
                        # Process may still be transient (e.g. ACP python host before agy spawns); don't cache permanently.
                        continue
                    process_key = f'{pid}:{started}'
                    notice_cleared = self._maybe_clear_stale_notice(entry, pane, process_key)
                    if pane not in self._stale_notice_ticks:
                        self._pane_proc[pane] = process_key
                    agy_root = Path(entry.get('agy_root') or paths.ANTIGRAVITY)
                    state = _WatchState(
                        pane=pane,
                        pid=pid,
                        process_start=str(started),
                        process_key=process_key,
                        agy_root=agy_root,
                        acp=flags['acp'] or entry.get('agent_channel') == 'acp',
                        auto_approved=flags['dangerously_skip_permissions'],
                        first_seen=now,
                    )
                    if not flags['sandbox'] or self.was_alerted(pane, process_key):
                        state.done = True
                    elif self._is_too_old(str(started)):
                        reason = f'tab started more than {int(self.max_initial_age)}s before Tether began watching'
                        self._log(f'agy sandbox watch: pane {state.pane} (pid {state.pid}): {reason}; check did not run')
                        self._emit_unchecked(entry, state, reason, notice_cleared=notice_cleared)
                        state.done = True
                    self._states[key] = state
                else:
                    state.missing_ticks = 0
                    notice_cleared = self._maybe_clear_stale_notice(entry, pane, state.process_key)
                    if pane not in self._stale_notice_ticks:
                        self._pane_proc[pane] = state.process_key
                if state.done:
                    continue
                if state.bound is None:
                    outcome, detail = bind_log(state.pid, state.process_start, state.agy_root,
                                               acp=state.acp, proc=self.proc, wall_clock=self.wall_clock)
                    if outcome == 'bound':
                        state.bound = detail
                    elif outcome == 'ambiguous':
                        self._log(f'agy sandbox watch: could not tie a log to pane {state.pane} '
                                  f'(pid {state.pid}): {detail}; check did not run')
                        self._emit_unchecked(entry, state, detail, notice_cleared=notice_cleared)
                        state.done = True
                        continue
                    elif outcome == 'gone':
                        state.done = True
                        continue
                    else:
                        if now - state.first_seen >= self.bind_timeout:
                            reason = f'could not tie this tab to its log within {int(self.bind_timeout)}s'
                            self._log(f'agy sandbox watch: could not tie a log to pane {state.pane} '
                                      f'(pid {state.pid}) within {int(self.bind_timeout)}s; check did not run')
                            self._emit_unchecked(entry, state, reason, notice_cleared=notice_cleared)
                            state.done = True
                        continue
                scan_outcome, detail = _scan_bound_log(state)
                if scan_outcome == 'failed':
                    loud = loud_panes is None or pane in loud_panes
                    self._emit_alert(entry, state, detail, loud=loud)
                    state.done = True
                elif scan_outcome == 'ambiguous':
                    self._log(f'agy sandbox watch: stopped watching pane {state.pane} '
                              f'(pid {state.pid}): {detail}')
                    self._emit_unchecked(entry, state, detail, notice_cleared=notice_cleared)
                    state.done = True
                elif scan_outcome == 'limit' or (self.watch_window is not None and now - state.first_seen >= self.watch_window):
                    state.done = True
            except Exception as exc:  # noqa: BLE001 - one failing pane must never block other panes or pruning
                self._log(f'agy sandbox watch: error watching pane {pane} (pid {pid}): {exc!r}')
                if state is not None:
                    state.done = True

        # Prune panes/processes that have disappeared (tolerating a one-tick discovery flicker).
        for key in list(self._states):
            if key not in live_keys:
                old = self._states[key]
                old.missing_ticks += 1
                if old.missing_ticks < 2:
                    continue
                self._states.pop(key)
                if not old.done and old.bound is None and (now - old.first_seen) >= 1.0:
                    self._log(f'agy sandbox watch: pane {old.pane} (pid {old.pid}) exited before '
                              f'a log could be tied; check did not run')
        for pane in list(self._pane_proc):
            if pane not in all_panes and not any(key[0] == pane for key in self._states):
                self._pane_proc.pop(pane, None)
                self._stale_notice_ticks.pop(pane, None)

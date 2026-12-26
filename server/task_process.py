"""Find and stop a Claude background shell or monitor through its process, not the terminal screen.

Claude Code starts each background shell and monitor as a direct child process in its own process
group. A shell writes to tasks/<id>.output, so its open file names it exactly. A monitor writes to a
socket, so it is matched by its command and start time. This does not depend on how a Claude Code
version draws /tasks.
"""
from collections import namedtuple
import json
import math
import os
import signal
import subprocess
import threading
import time

import procinfo
from paths import CACHE

LEDGER = CACHE / 'task-stops.json'
LEDGER_LIMIT = 500
# The start record is written after the process starts; allow for a slow transcript write.
START_BEFORE, START_AFTER = 15, 3
_lock = threading.Lock()
_memo = [None, {}]  # (path, mtime_ns), stop records
# A pid alone can name a new process after the task exits; start ticks pin the exact process.
Process = namedtuple('Process', 'pid ticks')


def quoted(command):
    """Claude Code runs the command as eval '<command>' with POSIX single-quote escaping."""
    return "'" + command.replace("'", "'\\''") + "'"


def children(owner_pid):
    found = []
    for pid in procinfo.pids():
        try:
            if procinfo.parent(pid) == owner_pid:
                found.append(pid)
        except (OSError, ValueError, KeyError, IndexError):
            continue
    return found


def _child_of(pid, owner_pid, *, strict=False):
    try:
        return procinfo.parent(pid) == owner_pid
    except (FileNotFoundError, ProcessLookupError):
        return False
    except (OSError, ValueError, KeyError, IndexError):
        if strict:
            raise
        return False


def _group_leader(pid, *, strict=False):
    try:
        return os.getpgid(pid) == pid and procinfo.uid(pid) == os.getuid()
    except (FileNotFoundError, ProcessLookupError):
        return False
    except (OSError, ValueError, KeyError):
        if strict:
            raise
        return False


def _writes_to(pid, output):
    try:
        for fd, target in procinfo.fd_targets(pid):
            try:
                if str(fd) in ('1', '2') and os.path.realpath(target) == output:
                    return True
            except (OSError, ValueError):
                continue
    except (OSError, ValueError, KeyError):
        pass
    return False


def _runs(pid, command, started, *, strict=False):
    try:
        args = b' '.join(procinfo.argv(pid)).decode('utf-8', 'replace')
        begun = procinfo.start_ms(procinfo.start_ticks(pid)) / 1000
    except (FileNotFoundError, ProcessLookupError):
        return False
    except (OSError, ValueError, KeyError, IndexError):
        if strict:
            raise
        return False
    return (f'eval {quoted(command)}' in args
            and (started is None or started - START_BEFORE <= begun <= started + START_AFTER))


def _monitor_process(pid, task, started, ticks):
    if not _runs(pid, task['command'], None):
        return False
    if task.get('reported') is None:
        return False  # The stop needs both records. The listing can use older, incomplete starts.
    # The Monitor process starts between its tool call and its result, however long an approval or a busy
    # machine holds it back. Allow a scheduler clock tick.
    begun = procinfo.start_ms(ticks) / 1000
    if not started - .05 <= begun <= task['reported'] + .05:
        return False
    # Bash and Monitor use the same shell wrapper. A redirected Bash has its spool file on stdout or stderr.
    targets = {str(fd): target for fd, target in procinfo.fd_targets(pid) if str(fd) in ('1', '2')}
    if procinfo.DARWIN:
        return len(targets) == 2 and not any(os.path.isabs(target) for target in targets.values())
    return len(targets) == 2 and all(target.startswith('socket:[') for target in targets.values())


def find(owner_pid, task, output, started, pids=None):
    """Return the task's process group leader as Process(pid, ticks), or None when it is gone or not exact.

    task: {'kind', 'command'}; output: resolved tasks/<id>.output path or None; started: epoch or None."""
    # Ticks are read first and compared after every check, the parent check included. Equal ticks
    # mean one process passed all the checks; a reused pid would show new ticks.
    ticks = {}
    for pid in (children(owner_pid) if pids is None else pids):
        try:
            ticks[pid] = procinfo.start_ticks(pid)
        except (OSError, ValueError, KeyError, IndexError):
            continue
    pids = [pid for pid in ticks if _child_of(pid, owner_pid) and _group_leader(pid)]
    chosen = None
    if output is not None:
        exact = [pid for pid in pids if _writes_to(pid, str(output))]
        if len(exact) > 1:
            return None
        chosen = exact[0] if exact else None
    if chosen is None:
        command = task.get('command')
        if task.get('kind') != 'monitor' or not isinstance(command, str) or not command.strip() or started is None:
            return None
        try:
            matched = [pid for pid in pids if _monitor_process(pid, task, started, ticks[pid])]
        except (OSError, ValueError, KeyError, IndexError):
            return None
        if len(matched) != 1:
            return None
        chosen = matched[0]
    process = Process(chosen, ticks[chosen])
    return process if same(process) else None


def holds(owner_pid, output, pids=None):
    """True while a child of owner_pid has output open, False when none has, None when a child cannot be read.

    Claude Code appends "[killed]" when it asks for the kill, before the shell exits, and a command
    can print footer-shaped text itself. So a footer counts only once no child holds the file."""
    try:
        candidates = children(owner_pid) if pids is None else pids
    except (OSError, ValueError):
        return None
    for pid in candidates:
        if not _child_of(pid, owner_pid):
            continue
        try:
            targets = procinfo.fd_targets(pid)
        except (FileNotFoundError, ProcessLookupError):
            continue
        except (OSError, ValueError, KeyError):
            return None
        for _, target in targets:
            try:
                if os.path.realpath(target) == output:
                    return True
            except (OSError, ValueError):
                return None
    return False


def running(owner_pid, task, started, pids=None, *, strict=False):
    """True when at least one live process runs this monitor's command near its start time.

    For the listing only, never for a signal. Same-command twins all count as running: the
    listing reads a finished monitor's state from Claude's own end notification first, so only
    monitors without one get here. Showing a live twin as finished would hide its Stop button."""
    command = task.get('command')
    if not isinstance(command, str) or not command.strip() or started is None:
        return False
    if pids is None:
        if strict:
            candidates = [pid for pid, (parent, _) in procinfo.table(fresh=True).items() if parent == owner_pid]
        else:
            candidates = children(owner_pid)
    else:
        candidates = pids
    return any(_child_of(pid, owner_pid, strict=strict) and _group_leader(pid, strict=strict)
               and _runs(pid, command, started, strict=strict) for pid in candidates)


def _alive(pid, ticks):
    try:
        fields = procinfo.stat_fields(pid)
        return fields[19] == ticks and fields[0] not in ('Z', 'X')
    except (FileNotFoundError, ProcessLookupError):
        return False
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError):
        return None


def exited(process):
    """Confirm exit of an earlier binding, even if a live process can close its output or change group."""
    return _alive(process.pid, process.ticks) is False


def same(process):
    """True while process is still the same live group leader that find named."""
    try:
        return _alive(process.pid, process.ticks) is True and os.getpgid(process.pid) == process.pid
    except (OSError, ValueError, KeyError):
        return False


def stop(process, *, sleep=time.sleep, kill=os.killpg):
    """SIGTERM the task's process group, then SIGKILL after 3 s. Returns True when it is gone.

    process comes from find. Each signal goes only while the pid still has the start ticks find
    read, so a pid that a new process reused is never signalled."""
    if not same(process):
        return exited(process)
    kill(process.pid, signal.SIGTERM)
    for attempt in range(31):
        if exited(process):
            return True
        if attempt == 30:
            break
        sleep(0.1)
    if same(process):
        kill(process.pid, signal.SIGKILL)
        for _ in range(10):
            sleep(0.1)
            if exited(process):
                return True
    return exited(process)


def _confirmed_ledger():
    return LEDGER.with_suffix('.confirmed.json')


def _read(path):
    try:
        data = json.loads(path.read_text())
        if isinstance(data, dict):
            return {key: stamp for key, stamp in data.items()
                    if type(stamp) in (int, float) and math.isfinite(stamp)}
    except (OSError, ValueError, OverflowError):
        pass
    return {}


def record(key, *, confirmed=False):
    """Record a bound exit separately so older servers can still write their signal-attempt ledger."""
    path = _confirmed_ledger() if confirmed else LEDGER
    with _lock:
        data = _read(path)
        data[key] = time.time()
        for old in sorted(data, key=data.get)[:-LEDGER_LIMIT]:
            del data[old]
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps(data))
        os.replace(temporary, path)


def _ledger_stamp(path):
    try:
        return str(path), path.stat().st_mtime_ns
    except OSError:
        return str(path), None


def stopped():
    """Read the stop records once per ledger change for the listing poll."""
    with _lock:
        confirmed = _confirmed_ledger()
        stamp = (_ledger_stamp(LEDGER), _ledger_stamp(confirmed))
        if _memo[0] != stamp:
            records = _read(LEDGER)
            records.update({key: {'ended': ended} for key, ended in _read(confirmed).items()})
            _memo[:] = [stamp, records]
        return _memo[1]


def key(tasks_dir, identifier):
    return f'{tasks_dir}/{identifier}'

"""Opt-in memory and process actions for discovered host resource groups."""
import errno
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time

import audit
import host_procs

PATH = '/mobile/api/host-stats/action'
ACTION_LOCK = threading.Lock()
OFF = 'Resource actions are off. Set TETHER_RESOURCE_ACTIONS=1.'
CHANGED = 'The process ended or changed. Refresh and try again.'
TOO_LOW = 'That limit is below what the guest uses now; the kernel would kill processes.'

GUEST_STOP = """pid=$1 start=$2 sig=$3
line=$(cat "/proc/$pid/stat") || exit 3
set -f
set -- ${line##*) }
[ "${20}" = "$start" ] || exit 3
kill -s "$sig" "$pid"
"""
GUEST_RECLAIM = 'printf "%s" "$1" > /sys/fs/cgroup/memory.reclaim'


class ActionError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def cgroup_v2(root):
    return sys.platform == 'linux' and (root / 'cgroup.controllers').is_file()


def enabled(root):
    return (os.environ.get('TETHER_RESOURCES') == '1' and os.environ.get('TETHER_RESOURCE_ACTIONS') == '1'
            and cgroup_v2(root))


def availability(category, memory, actions):
    guest = actions and category == 'guests' and bool(shutil.which('incus'))
    stop = guest or (actions and category == 'me')
    limit, current, cache = (memory[key] for key in ('mem_limit', 'mem_current', 'cache_bytes'))
    reclaim = (stop and limit is not None and current is not None and current * 5 >= limit * 4
               and cache is not None and cache >= 256 * 1024**2)
    return dict(stop=stop, limit=guest, reclaim=reclaim)


def stop_reason(process, category, protected, allowed):
    if process.pid in protected:
        return 'Tether itself or an ancestor'
    if process.kernel:
        return 'Kernel thread'
    if not process.namespaces:
        return 'PID namespace is unavailable'
    if process.pid == 1 or process.guest_pid == 1 or process.namespaces[-1:] == (1,):
        return 'Guest init' if category == 'guests' else 'System init'
    if process.stat.comm.startswith('tmux: server'):
        return 'tmux server'
    program, *args = process.argv.split(b'\0')
    if (process.stat.comm == 'systemd' or os.path.basename(program) == b'systemd') and b'--user' in args:
        return 'systemd user manager'
    if category == 'users' or (category == 'me' and process.uid != os.getuid()):
        return 'No rights to stop processes of other host users'
    if category == 'guests' and process.guest_pid is None:
        return 'Guest PID is unavailable'
    if not allowed:
        return 'Stop is unavailable for this group'
    return None


def _incus(args, timeout):
    try:
        return subprocess.run(['incus', *args], capture_output=True, encoding='utf-8', errors='replace',
                              timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        stderr = exc.stderr or b''
        if isinstance(stderr, bytes):
            stderr = stderr.decode('utf-8', 'replace')
        raise ActionError(502, _incus_message('Incus timed out.', stderr)) from exc
    except OSError as exc:
        raise ActionError(502, _incus_message('Could not run Incus.', str(exc))) from exc


def _incus_message(message, stderr):
    return f'{message} {stderr.strip()[:300]}' if stderr.strip() else message


def _check_incus(result):
    if result.returncode:
        raise ActionError(502, _incus_message('Incus failed.', result.stderr))


def _stop(sampler, group, body, trail):
    pid, start, sig = body.get('pid'), body.get('start'), body.get('signal')
    if type(pid) is not int or not 0 < pid < 2**31 or type(start) is not int or start < 0 or sig not in ('TERM', 'KILL'):
        raise ActionError(400, 'Send a PID, start time, and TERM or KILL signal.')
    prefix = sampler.prefix(group.path)
    protected = host_procs.ancestors(sampler.proc)

    def verify():
        process = host_procs.read_process(sampler.proc, pid)
        if process is None or process.start != start or not host_procs.inside(process.cgroup, prefix):
            raise ActionError(409, CHANGED)
        reason = stop_reason(process, group.category, protected, True)
        if reason is not None:
            raise ActionError(409, f'{reason}.')
        return process

    process = verify()
    trail.update(pid=pid, guest_pid=process.guest_pid, comm=process.stat.comm[:64], uid=process.uid, signal=sig)
    if group.kind == 'lxc':
        result = _incus(['exec', group.name, '--', 'sh', '-c', GUEST_STOP, 'sh',
                         str(process.guest_pid), str(start), sig], timeout=5)
        if result.returncode == 3:
            raise ActionError(409, CHANGED)
        _check_incus(result)
    else:
        try:
            fd = os.pidfd_open(pid)
            try:
                verify()
                signal.pidfd_send_signal(fd, signal.SIGTERM if sig == 'TERM' else signal.SIGKILL)
            finally:
                os.close(fd)
        except ProcessLookupError as exc:
            raise ActionError(409, CHANGED) from exc
        except (AttributeError, OSError) as exc:
            raise ActionError(409, 'Could not signal this process safely.') from exc
    time.sleep(.3)
    current = host_procs.stat(sampler.proc, pid)
    # A zombie has ended: it only waits for its parent to collect its exit status.
    return dict(ok=True, alive=current is not None and current.start == start and current.state not in ('Z', 'X'))


def _limit(sampler, group, body, memory, trail):
    from host_stats import GIB, fields, limit_bounds, number, read

    limit = body.get('limit_bytes')
    if type(limit) is not int or limit % GIB:
        raise ActionError(400, 'Use a whole number of GiB for the memory limit.')
    total = number(fields(sampler.proc / 'meminfo').get('MemTotal', '').split(' ')[0])
    bounds = limit_bounds(memory['mem_bytes'], None if total is None else total * 1024)
    if bounds is None:
        raise ActionError(409, 'The current memory usage or host capacity is unavailable.')
    if limit < bounds['min']:
        raise ActionError(409, TOO_LOW)
    if limit > bounds['max']:
        raise ActionError(400, 'That limit exceeds the host memory capacity.')
    trail.update(old_limit=memory['mem_limit'], limit_bytes=limit)
    _check_incus(_incus(['config', 'set', group.name, f'limits.memory={limit // GIB}GiB'], timeout=15))
    new_limit = number(read(group.path / 'memory.max'))
    if new_limit is None:
        raise ActionError(409, 'Incus accepted the limit, but the guest memory limit could not be read.')
    return dict(ok=True, mem_limit=new_limit)


def _reclaim(group, amount):
    """memory.reclaim succeeds only after it reclaimed the whole amount; EAGAIN means it reclaimed less. Only then is
    the cache measured, before minus after, capped at the amount: other programs change the cache at the same time."""
    from host_stats import fields, number

    request = f'{amount} swappiness=0'
    before = number(fields(group.path / 'memory.stat').get('file'))
    complete = True
    if group.kind == 'lxc':
        result = _incus(['exec', group.name, '--', 'sh', '-c', GUEST_RECLAIM, 'sh', request], timeout=20)
        complete = result.returncode == 0
    else:
        uid = os.getuid()
        try:
            (group.path / f'user@{uid}.service' / 'memory.reclaim').write_text(request)
        except OSError as exc:
            if exc.errno != errno.EAGAIN:
                raise ActionError(409, 'Could not reclaim memory from the user service.') from exc
            complete = False
    if complete:
        return dict(ok=True, freed_bytes=amount)
    remaining = number(fields(group.path / 'memory.stat').get('file'))
    freed = min(amount, max(0, before - remaining)) if before is not None and remaining is not None else 0
    if group.kind == 'lxc' and freed == 0:
        _check_incus(result)
    return dict(ok=True, freed_bytes=freed)


def _audit(body, status, trail=None):
    """One entry per attempt. trail: what the action reached (pid, command name, signal, limits, bytes freed), so a
    stop of another person's process can be traced. Never the full command line."""
    data = body if isinstance(body, dict) else {}
    group_id, action = data.get('id'), data.get('action')
    audit.record('resource.action', 'Host resource action', status=status,
                 group_id=group_id if isinstance(group_id, str) else None,
                 action=action if isinstance(action, str) else None, **(trail or {}))


def perform(body, sampler):
    """Check, run and audit an action without holding the sampler lock."""
    from host_stats import UnknownGroup, memory

    status = 500
    trail = {}
    try:
        if not enabled(sampler.root):
            raise ActionError(403, OFF)
        if not isinstance(body, dict):
            raise ActionError(400, 'Send a JSON object.')
        group_id, action = body.get('id'), body.get('action')
        if not isinstance(group_id, str) or not group_id or action not in ('stop', 'limit', 'reclaim'):
            raise ActionError(400, 'Select a resource group and action.')
        if not ACTION_LOCK.acquire(blocking=False):
            raise ActionError(409, 'Another resource action is running.')
        try:
            try:
                _, group, _ = sampler.target(group_id)
            except UnknownGroup as exc:
                raise ActionError(404, str(exc)) from exc
            if not group.path.is_dir():
                raise ActionError(409, 'The resource group changed. Refresh and try again.')
            current = memory(group.path)
            if not availability(group.category, current, True)[action]:
                raise ActionError(409, 'This action is unavailable for the resource group now.')
            if action == 'stop':
                result = _stop(sampler, group, body, trail)
            elif action == 'limit':
                result = _limit(sampler, group, body, current, trail)
            else:
                result = _reclaim(group, current['cache_bytes'])
                trail.update(cache_bytes=current['cache_bytes'], freed_bytes=result['freed_bytes'])
        finally:
            sampler.invalidate()
            ACTION_LOCK.release()
        status = 200
        return result
    except ActionError as exc:
        status = exc.status
        raise
    finally:
        _audit(body, status, trail)


def post(handler, sampler):
    if not enabled(sampler.root):
        handler.close_connection = True
        _audit(None, 403)
        handler.respond(403, {'error': OFF})
        return
    try:
        size = int(handler.headers.get('Content-Length', '0'))
        if not 0 < size <= 65536:
            handler.close_connection = True
            raise ValueError('Invalid body length')
        body = json.loads(handler.rfile.read(size))
    except (ValueError, RecursionError):
        handler.close_connection = True
        _audit(None, 400)
        handler.respond(400, {'error': 'Send a valid JSON body.'})
        return
    try:
        handler.respond(200, perform(body, sampler))
    except ActionError as exc:
        handler.respond(exc.status, {'error': str(exc)})

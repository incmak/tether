"""Host, cgroup v2 and process samples, taken in the background while someone looks at them."""
from collections import defaultdict
from dataclasses import dataclass
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import subprocess
import threading
import time
import traceback
from urllib.request import ProxyHandler, HTTPRedirectHandler, build_opener

import host_actions
import host_procs
import procinfo

GLANCES_URL = 'http://127.0.0.1:61208'
GROUP_PATH = '/mobile/api/host-stats/group'
GIB = 1024**3
CACHE_SECONDS = 5
IDLE_SECONDS = 120  # stop sampling this long after the last request
BASELINE_SECONDS = 1  # between the two CPU readings of the first sample
KILLS_HOURS, KILLS_CACHE_SECONDS = 24, 60
DETAIL_FIELDS = ('id', 'category', 'mem_bytes', 'mem_current', 'mem_limit', 'cache_bytes', 'reclaimable',
                 'oom_kills', 'oom_recent', 'mem_max_events', 'pressure', 'duplicates', 'actions')

# A NUL ends each record so a cwd with tabs or newlines cannot change which PID owns a record. A PID that ended, or
# a zombie whose cwd cannot be read, must not drop the records of the others: the list is up to 5 s old.
GUEST_DETAILS = """for p do
    owner=$(stat -c %U "/proc/$p" 2>/dev/null) || continue
    printf '%s\\t%s\\t' "$p" "$owner"
    readlink -n "/proc/$p/cwd" 2>/dev/null
    printf '\\000'
done
exit 0"""


class UnknownGroup(ValueError):
    def __init__(self):
        super().__init__('Unknown resource group.')


class NoSample(UnknownGroup):
    def __init__(self):
        ValueError.__init__(self, 'Host resources are still being collected. Try again in a few seconds.')


@dataclass(frozen=True)
class Group:
    kind: str
    name: str
    category: str
    paths: tuple

    @property
    def id(self):
        return f'{self.kind}:{self.name}'

    @property
    def path(self):
        return self.paths[0]


@dataclass
class Snapshot:
    payload: dict
    groups: dict
    processes: dict
    boot_time: int | None
    sampled_at: float  # epoch seconds when the sample ended


def enabled():
    return os.environ.get('TETHER_RESOURCES') == '1'


def read(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return ''


def number(value):
    try:
        return int(value)
    except (ValueError, TypeError):
        return None


def fields(path):
    return {key.rstrip(':'): value for line in read(path).splitlines() if len(line.split(None, 1)) == 2
            for key, value in [line.split(None, 1)]}


def _vm_stat_used(text):
    page_size = re.search(r'^Mach Virtual Memory Statistics: \(page size of (\d+) bytes\)', text)
    if not page_size:
        return None
    pages = dict(re.findall(r'^Pages (.+?):\s+(\d+)\.$', text, re.M))
    names = ('active', 'wired down', 'occupied by compressor')
    if not all(name in pages for name in names):
        return None
    return sum(int(pages[name]) for name in names) * int(page_size.group(1))


def _command_text(args):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=2)
        return result.stdout if result.returncode == 0 else ''
    except (OSError, subprocess.SubprocessError):
        return ''


def _darwin_host():
    try:
        load = list(os.getloadavg())
    except OSError:
        load = []
    try:
        uptime = procinfo.uptime()
    except (OSError, ValueError, subprocess.SubprocessError):
        uptime = None
    return dict(cpu_pct=None, mem_total=number(_command_text(['sysctl', '-n', 'hw.memsize'])),
                mem_bytes=_vm_stat_used(_command_text(['vm_stat'])), load=load, uptime=uptime)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def memory(path):
    """The working set excludes the inactive file cache, which the kernel frees on demand."""
    current = number(read(path / 'memory.current'))
    stats = fields(path / 'memory.stat')
    inactive = number(stats.get('inactive_file'))
    return dict(mem_current=current, cache_bytes=number(stats.get('file')), reclaimable=inactive,
                mem_bytes=max(0, current - (inactive or 0)) if current is not None else None,
                mem_limit=number(read(path / 'memory.max')))


def pressure(path):
    data = {}
    try:
        for line in read(path).splitlines():
            kind, *parts = line.split()
            data[kind] = dict(part.split('=', 1) for part in parts)
        return dict(some10=float(data['some']['avg10']), some60=float(data['some']['avg60']),
                    full10=float(data['full']['avg10']))
    except (ValueError, KeyError):
        return None


def limit_bounds(working_set, total):
    if working_set is None or total is None:
        return None
    minimum = (working_set * 5 + 4 * GIB - 1) // (4 * GIB)
    return dict(min=max(1, minimum) * GIB, max=(total // GIB) * GIB, step=GIB)


def _sum_known(rows, field):
    values = [row[field] for row in rows if row[field] is not None]
    return sum(values) if values else None


def recent_kills():
    """(time, cgroup) of each kill for lack of memory in the last day, from the kernel log. None: the log cannot be
    read. The cgroup counter has no times: it keeps every kill since the group started."""
    try:
        result = subprocess.run(['journalctl', '-k', '-o', 'short-unix', '-g', 'oom-kill:', '--no-pager',
                                 f'--since=-{KILLS_HOURS}h'], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    # 1: no match. Without access to the log, journalctl also ends with 1 and says so on stderr.
    if result.returncode not in (0, 1) or result.stderr.strip():
        return None
    return [(float(match[1]), match[2]) for line in result.stdout.splitlines()
            if (match := re.match(r'(\d+\.\d+) .*\boom-kill:.*\btask_memcg=([^,]+)', line))]


def _system_sample(parts, docker):
    system = {key: _sum_known(parts, key) for key in
              ('cpu_pct', 'mem_bytes', 'mem_current', 'cache_bytes', 'reclaimable', 'io_read', 'io_write',
               'pids', 'oom_kills', 'mem_max_events')}
    for key in ('cpu_pct', 'mem_bytes', 'mem_current', 'cache_bytes', 'reclaimable', 'pids'):
        if system[key] is not None:
            system[key] = max(0, system[key] - (_sum_known(docker, key) or 0))
    if system['cpu_pct'] is not None:
        system['cpu_pct'] = round(system['cpu_pct'], 1)
    return dict(system, mem_limit=None, cpu_limit=None, pressure=None)


def glances():
    # An environment override cannot redirect requests to another host, port or service.
    if os.environ.get('TETHER_GLANCES_URL', GLANCES_URL) != GLANCES_URL:
        return {}
    opener = build_opener(ProxyHandler({}), NoRedirect())
    def get(endpoint):
        with opener.open(GLANCES_URL + '/api/4/' + endpoint, timeout=1) as response:
            return json.load(response)
    try:
        get('status')
    except (OSError, ValueError):
        return {}
    result = {'glances': True, 'processes': []}
    try:
        processes = get('processlist')
        if isinstance(processes, list):
            valid = [p for p in processes if isinstance(p, dict) and isinstance(p.get('cpu_percent'), (int, float))]
            result['processes'] = [dict(pid=p.get('pid'), name=str(p.get('name', '')), cpu_pct=p['cpu_percent'])
                                   for p in sorted(valid, key=lambda p: p['cpu_percent'], reverse=True)[:5]]
    except (OSError, ValueError, TypeError):
        pass
    return result


class Sampler:
    def __init__(self, root=None, proc='/proc', clock=time.monotonic):
        self.root = Path(root or os.environ.get('TETHER_CGROUP_ROOT', '/sys/fs/cgroup'))
        self.proc = Path(proc)
        self.clock = clock
        self.previous = {}
        self.host_previous = None
        self.cached = None
        self.cached_at = 0
        self.lock = threading.Lock()
        self.process_sampler = host_procs.Sampler(self.proc)
        self.kills = None
        self.kills_at = None
        self.guest_details = {}
        self.guest_lock = threading.Lock()

    def payload(self):
        sample = self.snapshot()
        return sample.payload if sample is not None else None

    def snapshot(self):
        if not enabled():
            return None
        with self.lock:
            now = self.clock()
            actions = host_actions.enabled(self.root)
            if self.cached is not None and now - self.cached_at < CACHE_SECONDS:
                if self.cached.payload['actions'] != actions:
                    sample = self.cached
                    rows = {group_id: (group, dict(row, actions=host_actions.availability(group.category, row, actions)))
                            for group_id, (group, row) in sample.groups.items()}
                    self.cached = Snapshot(dict(sample.payload, actions=actions, groups=[row for _, row in rows.values()]),
                                           rows, sample.processes, sample.boot_time, sample.sampled_at)
                return self.cached
            host = self.host()
            rows = self._groups(actions)
            prefixes = sorted(((self.prefix(path), group.id) for group, _ in rows for path in group.paths),
                              key=lambda item: -len(item[0]))
            processes = defaultdict(list)
            if prefixes:
                for process in self.process_sampler.take(self.clock()):
                    for prefix, group_id in prefixes:
                        if host_procs.inside(process.cgroup, prefix):
                            processes[group_id].append(process)
                            break
            kills = self._kills_by_group(prefixes)
            for group, row in rows:
                row['oom_recent'] = None if kills is None else kills[group.id]
                row['duplicates'] = host_procs.duplicates(processes.get(group.id, ()))
            payload = dict(host=host, groups=[row for _, row in rows], actions=actions,
                           btop=bool(shutil.which('btop')), **glances())
            self.cached = Snapshot(payload, {group.id: (group, row) for group, row in rows}, processes,
                                   self.process_sampler.boot_time, time.time())
            self.cached_at = self.clock()  # the age starts when the work ends
            return self.cached

    def _kills_by_group(self, prefixes):
        """Recent kills for each group, or None when the kernel log cannot be read."""
        if self.kills_at is None or self.clock() - self.kills_at >= KILLS_CACHE_SECONDS:
            self.kills, self.kills_at = recent_kills(), self.clock()
        if self.kills is None:
            return None
        groups = {group_id: dict(count=0, last_at=None) for _, group_id in prefixes}
        for at, cgroup in self.kills:
            group_id = next((group_id for prefix, group_id in prefixes if host_procs.inside(cgroup, prefix)), None)
            if group_id is not None:
                groups[group_id] = dict(count=groups[group_id]['count'] + 1, last_at=at)
        return groups

    def invalidate(self):
        with self.lock:
            self.cached = None

    def prefix(self, path):
        return '/' + path.relative_to(self.root).as_posix()

    def target(self, group_id):
        sample = self.snapshot()
        if sample is None:
            raise NoSample()
        if group_id not in sample.groups:
            raise UnknownGroup()
        group, row = sample.groups[group_id]
        return sample, group, row

    def group_detail(self, group_id):
        sample, group, row = self.target(group_id)
        processes = sample.processes.get(group_id, ())
        rss_top = sorted(processes, key=lambda p: (-p.rss_bytes, p.pid))[:25]
        cpu_top = sorted(processes, key=lambda p: (p.cpu_pct is None, -(p.cpu_pct or 0), p.pid))[:10]
        listed = {p.pid: p for p in (*rss_top, *cpu_top)}
        guest = self._guest_details(group, listed.values()) if group.kind == 'lxc' else {}
        protected = host_procs.ancestors(self.proc)
        ticks = os.sysconf('SC_CLK_TCK') if sample.boot_time is not None else None
        details = {}
        for p in listed.values():
            guest_pid = p.guest_pid if group.kind == 'lxc' else None
            user, cwd = guest.get(guest_pid, (None, None))
            if group.category == 'me':
                try:
                    user = pwd.getpwuid(p.uid).pw_name
                except (KeyError, OSError):
                    pass
                try:
                    cwd = os.readlink(self.proc / str(p.pid) / 'cwd')
                except OSError:
                    pass
            reason = host_actions.stop_reason(p, group.category, protected, row['actions']['stop'])
            details[p.pid] = dict(pid=p.pid, guest_pid=guest_pid, start=p.start, user=user, cmd=p.cmd,
                                  comm=p.stat.comm, cwd=cwd, rss_bytes=p.rss_bytes, cpu_pct=p.cpu_pct,
                                  started_at=sample.boot_time + p.start / ticks if ticks else None,
                                  can_stop=reason is None, why_not=reason)
        return dict({key: row[key] for key in DETAIL_FIELDS},
                    processes=[details[p.pid] for p in rss_top], cpu_top=[details[p.pid] for p in cpu_top],
                    limit_bounds=(limit_bounds(row['mem_bytes'], sample.payload['host']['mem_total'])
                                  if group.kind == 'lxc' else None))

    def _guest_details(self, group, processes):
        identities = sorted((p.guest_pid, p.pid, p.start) for p in processes if p.guest_pid is not None)
        if not identities or not shutil.which('incus'):
            return {}
        with self.guest_lock:
            now = self.clock()
            self.guest_details = {key: value for key, value in self.guest_details.items()
                                  if now - value[1] < CACHE_SECONDS}
            previous = self.guest_details.get(group.id)
            if previous is not None and previous[0] == identities:
                return previous[2]
            pids = sorted({pid for pid, _, _ in identities})
            details = _guest_process_details(group.name, pids)
            self.guest_details[group.id] = (identities, self.clock(), details)
            return details

    def host(self):
        metrics = _darwin_host() if procinfo.DARWIN else self._linux_host()
        disk_used = disk_total = None
        try:
            disk = os.statvfs('/')
            disk_total = disk.f_blocks * disk.f_frsize
            disk_used = (disk.f_blocks - disk.f_bfree) * disk.f_frsize
        except OSError:
            pass
        return dict(cpus=os.cpu_count() or 1, disk_bytes=disk_used, disk_total=disk_total, **metrics)

    def _linux_host(self):
        cpu = None
        line = read(self.proc / 'stat').splitlines()
        sampled_at = self.clock()
        if line and line[0].startswith('cpu '):
            values = [number(v) for v in line[0].split()[1:9]]  # guest time already counts in user/nice
            if len(values) >= 4 and all(v is not None for v in values):
                total, idle = sum(values), values[3] + (values[4] if len(values) > 4 else 0)
                if self.host_previous:
                    _, old_total, old_idle = self.host_previous
                    if total > old_total and idle >= old_idle:
                        cpu = round(max(0, min(100, 100 * (1 - (idle - old_idle) / (total - old_total)))), 1)
                self.host_previous = (sampled_at, total, idle)
        memory = fields(self.proc / 'meminfo')
        total = number(memory.get('MemTotal', '').split(' ')[0])
        available = number(memory.get('MemAvailable', '').split(' ')[0])
        try:
            load = [float(v) for v in read(self.proc / 'loadavg').split()[:3]]
            uptime = float(read(self.proc / 'uptime').split()[0])
        except (ValueError, IndexError):
            load, uptime = [], None
        return dict(cpu_pct=cpu,
                    mem_bytes=(max(0, total - available) * 1024 if total is not None and available is not None else None),
                    mem_total=total * 1024 if total is not None else None, load=load,
                    uptime=uptime)

    def groups(self):
        return [row for _, row in self._groups(host_actions.enabled(self.root))]

    def _groups(self, actions):
        if not host_actions.cgroup_v2(self.root):
            self.previous = {}
            return []
        candidates = [Group('lxc', p.name.removeprefix('lxc.payload.'), 'guests', (p,))
                      for p in self.root.glob('lxc.payload.*') if p.is_dir()]
        docker = [(p, 'docker', m.group(1)) for p in (self.root / 'system.slice').glob('docker-*.scope')
                  if p.is_dir() and (m := re.fullmatch(r'docker-([a-f0-9]+)\.scope', p.name))]
        names = {}
        if docker:
            try:
                result = subprocess.run(['docker', 'ps', '--format', '{{.ID}}\t{{.Names}}'], capture_output=True, text=True, timeout=3)
                if result.returncode == 0:
                    names = dict(line.split('\t', 1) for line in result.stdout.splitlines() if '\t' in line)
            except (OSError, subprocess.TimeoutExpired):
                pass
        candidates += [Group(kind, next((name for short, name in names.items() if ident.startswith(short)), ident[:12]),
                             'docker', (p,)) for p, kind, ident in docker]
        for p in (self.root / 'user.slice').glob('user-*.slice'):
            match = re.fullmatch(r'user-(\d+)\.slice', p.name)
            if not p.is_dir() or not match:
                continue
            uid = int(match.group(1))
            try:
                name = pwd.getpwuid(uid).pw_name
            except KeyError:
                name = str(uid)
            candidates.append(Group('user', name, 'me' if uid == os.getuid() else 'users', (p,)))
        samples, groups = {}, []
        for group in candidates:
            groups.append((group, self._cgroup_sample(group.path, samples)))
        paths = tuple(path for name in ('system.slice', 'init.scope') if (path := self.root / name).is_dir())
        if paths:
            parts = [self._cgroup_sample(path, samples) for path in paths]
            groups.append((Group('system', 'system', 'system', paths),
                           _system_sample(parts, [row for group, row in groups if group.kind == 'docker'])))
        for group, row in groups:
            row.update(kind=group.kind, name=group.name, id=group.id, category=group.category, duplicates=[],
                       actions=host_actions.availability(group.category, row, actions))
        self.previous = samples
        return groups

    def _cgroup_sample(self, path, samples):
        usage = number(fields(path / 'cpu.stat').get('usage_usec'))
        now = self.clock()
        cpu = None
        old = self.previous.get(path)
        if usage is not None:
            if old and now > old[0] and usage >= old[1]:
                cpu = round((usage - old[1]) / ((now - old[0]) * 10000), 1)
            samples[path] = (now, usage)
        limit = read(path / 'cpu.max').split()
        cpu_limit = None
        if len(limit) == 2 and number(limit[0]) is not None and number(limit[1]) and int(limit[1]) > 0:
            cpu_limit = int(limit[0]) / int(limit[1])
        io = {'rbytes': 0, 'wbytes': 0}
        for line in read(path / 'io.stat').splitlines():
            for part in line.split()[1:]:
                key, _, value = part.partition('=')
                if key in io and number(value) is not None:
                    io[key] += int(value)
        events = fields(path / 'memory.events')
        return dict(cpu_pct=cpu, cpu_limit=cpu_limit, io_read=io['rbytes'], io_write=io['wbytes'],
                    pids=number(read(path / 'pids.current')), pressure=pressure(path / 'memory.pressure'),
                    oom_kills=number(events.get('oom_kill')), mem_max_events=number(events.get('max')), **memory(path))


def _guest_process_details(name, pids):
    try:
        result = subprocess.run(['incus', 'exec', name, '--', 'sh', '-c', GUEST_DETAILS, 'sh', *map(str, pids)],
                                capture_output=True, timeout=3)
        details = {}
        # Only complete records: the text after the last NUL may be cut short.
        for line in result.stdout.split(b'\0')[:-1]:
            try:
                pid, owner, cwd = line.split(b'\t', 2)
                pid = int(pid)
            except ValueError:
                continue
            if pid in pids:
                details[pid] = (owner.decode('utf-8', 'replace') or None, cwd.decode('utf-8', 'replace') or None)
        return details
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}


class BackgroundSampler(Sampler):
    """Samples in one thread while requests arrive. A request gets the last sample at once: a sample takes seconds,
    and longer than the browser waits on a busy host."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.last = None
        self.failed = False
        self.asked_at = 0
        self.again = False
        self.running = False
        self.wake = threading.Condition()

    def _baseline(self):
        """CPU use is the difference between two readings. Without a recent one, the first sample would have no CPU
        figure, or an average over the hours since someone last looked."""
        with self.lock:
            if procinfo.DARWIN or self.host_previous and self.clock() - self.host_previous[0] <= IDLE_SECONDS:
                return
            self.host()
            self._groups(False)
        time.sleep(BASELINE_SECONDS)

    def _ask(self, again=False):
        with self.wake:
            self.asked_at = self.clock()
            if again:
                self.again = True
                self.wake.notify()
            if not self.running:
                threading.Thread(target=self._run, name='host-stats', daemon=True).start()
                self.running = True

    def _run(self):
        while True:
            started = self.clock()
            try:
                self._baseline()
                super().invalidate()
                self.last = super().snapshot()
                self.failed = False
            except Exception:  # the thread must live on: the next sample can work
                self.failed = True
                traceback.print_exc()
            with self.wake:
                # Rest at least as long as the sample took, so a slow host is not sampled all the time.
                self.wake.wait_for(lambda: self.again, max(CACHE_SECONDS, self.clock() - started))
                self.again = False
                if self.clock() - self.asked_at > IDLE_SECONDS:
                    self.running = False
                    return

    def payload(self):
        """The last sample with its state and age. state: collecting (no sample yet), ready, or failed (the newest
        sample failed; the values are from the one before)."""
        sample = self.snapshot()
        if sample is not None:
            return dict(sample.payload, state='failed' if self.failed else 'ready', sampled_at=sample.sampled_at,
                        age_seconds=round(max(0, time.time() - sample.sampled_at), 1))
        if not enabled():
            return None
        if self.failed:
            raise OSError('The host resources could not be read.')
        host = dict.fromkeys(('cpu_pct', 'mem_bytes', 'mem_total', 'disk_bytes', 'disk_total', 'uptime'))
        return dict(host=dict(host, cpus=os.cpu_count() or 1, load=[]), groups=[], actions=False, btop=False,
                    state='collecting', sampled_at=None, age_seconds=None)

    def snapshot(self):
        if not enabled():
            return None
        self._ask()
        return self.last

    def invalidate(self):
        """After an action: keep the last sample, and take a new one now."""
        self._ask(again=True)


SAMPLER = BackgroundSampler()


def payload():
    return SAMPLER.payload()


def group_detail(group_id):
    return SAMPLER.group_detail(group_id)

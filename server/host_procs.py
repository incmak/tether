"""Linux process identities and CPU samples for the host resources panel."""
from dataclasses import dataclass, replace
import os
from pathlib import Path


@dataclass(frozen=True, slots=True)
class ProcStat:
    comm: str
    state: str
    parent: int
    flags: int
    ticks: int
    start: int


def _parse_stat(raw):
    name, tail = raw.rsplit(b') ', 1)
    fields = tail.split()
    return ProcStat(name.split(b'(', 1)[1].decode('utf-8', 'replace'), fields[0].decode('ascii', 'replace'), int(fields[1]), int(fields[6]),
                    int(fields[11]) + int(fields[12]), int(fields[19]))


def stat(proc, pid):
    try:
        return _parse_stat((proc / str(pid) / 'stat').read_bytes())
    except (OSError, ValueError, IndexError):
        return None


@dataclass(frozen=True, slots=True)
class Process:
    pid: int
    namespaces: tuple
    uid: int
    cgroup: str
    stat: ProcStat
    argv: bytes
    rss_bytes: int
    kernel: bool
    cpu_pct: float | None = None

    @property
    def start(self):
        return self.stat.start

    @property
    def guest_pid(self):
        return self.namespaces[1] if len(self.namespaces) > 1 else None

    @property
    def cmd(self):
        return self.argv.replace(b'\0', b' ').decode('utf-8', 'replace')[:400]


def _read_file(directory, name):
    fd = os.open(name, os.O_RDONLY, dir_fd=directory)
    with os.fdopen(fd, 'rb') as stream:
        return stream.read()


def read_process(proc, pid, page_size=None, *, skip_kernel=False):
    try:
        # Read all files through one proc directory. If the PID is reused, this fd still names the old process.
        directory = os.open(proc / str(pid), os.O_RDONLY | os.O_DIRECTORY)
        try:
            info = _parse_stat(_read_file(directory, 'stat'))
            kernel = bool(info.flags & 0x00200000)
            if skip_kernel and kernel:
                return None
            argv = _read_file(directory, 'cmdline').removesuffix(b'\0')
            kernel = kernel or (not argv and info.parent == 2)
            if skip_kernel and kernel:
                return None
            status = dict(line.split(b':', 1) for line in _read_file(directory, 'status').split(b'\n') if b':' in line)
            uid = int(status[b'Uid'].split()[0])
            namespaces = tuple(map(int, status.get(b'NSpid', b'').split()))
            cgroup = next(line[3:] for line in _read_file(directory, 'cgroup').split(b'\n') if line.startswith(b'0::'))
            resident = int(_read_file(directory, 'statm').split()[1])
        finally:
            os.close(directory)
    except (OSError, ValueError, IndexError, KeyError, StopIteration):
        return None
    page_size = page_size if page_size is not None else os.sysconf('SC_PAGE_SIZE')
    return Process(pid, namespaces, uid, os.fsdecode(cgroup), info, argv, resident * page_size, kernel)


def scan(proc=Path('/proc')):
    page_size = os.sysconf('SC_PAGE_SIZE')
    processes = []
    try:
        with os.scandir(proc) as entries:
            for entry in entries:
                if entry.name.isascii() and entry.name.isdecimal():
                    process = read_process(proc, int(entry.name), page_size, skip_kernel=True)
                    if process is not None:
                        processes.append(process)
    except OSError:
        pass
    return processes


class Sampler:
    def __init__(self, proc):
        self.proc = proc
        self.previous = {}
        self.sampled_at = None
        self.boot_time = None

    def take(self, now):
        processes = scan(self.proc)
        prior = self.previous
        elapsed = now - self.sampled_at if self.sampled_at is not None else 0
        self.sampled_at = now
        self.previous = {(p.pid, p.start): p.stat.ticks for p in processes}
        try:
            lines = (self.proc / 'stat').read_bytes().splitlines()
            self.boot_time = next(int(line.split()[1]) for line in lines if line.startswith(b'btime '))
        except (OSError, ValueError, IndexError, StopIteration):
            self.boot_time = None
        if elapsed <= 0:
            return processes
        ticks_per_sample = os.sysconf('SC_CLK_TCK') * elapsed
        for index, process in enumerate(processes):
            old = prior.get((process.pid, process.start))
            if old is not None and process.stat.ticks >= old:
                cpu = round((process.stat.ticks - old) * 100 / ticks_per_sample, 1)
                processes[index] = replace(process, cpu_pct=cpu)
        return processes


def inside(cgroup, prefix):
    return cgroup == prefix or cgroup.startswith(prefix + '/')


def ancestors(proc):
    protected = set()
    pid = os.getpid()
    while pid > 0 and pid not in protected:
        protected.add(pid)
        info = stat(proc, pid)
        if info is None:
            break
        pid = info.parent
    return protected


def duplicates(processes):
    counts = {}
    for process in processes:
        if process.argv:
            count, rss, cmd = counts.get(process.argv, (0, 0, None))
            counts[process.argv] = (count + 1, rss + process.rss_bytes, cmd or process.cmd)
    matches = (dict(cmd=cmd, count=count, rss_bytes=rss) for count, rss, cmd in counts.values()
               # Heavy copies only: 5 type checks at 5 GB each ran a guest out of memory (B1059). Many light
               # processes with one command line, such as agent CLIs at about 100 MB each, are normal.
               if count >= 3 and rss >= 1024**3 and rss >= count * 512 * 1024**2)
    return sorted(matches, key=lambda item: (-item['rss_bytes'], item['cmd']))[:3]

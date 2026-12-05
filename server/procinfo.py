"""Platform process information and the raw readers used by injectable process scans."""
from contextlib import contextmanager
import ctypes
import errno
import ipaddress
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import threading
import time

ROOT = '/proc'
DARWIN = sys.platform == 'darwin'
_DARWIN_LOCK = threading.Lock()
_DARWIN_SNAPSHOT = None
_DARWIN_SNAPSHOT_AT = 0


def _parse_ps(text):
    result = {}
    for line in text.splitlines():
        fields = line.split()
        if len(fields) != 6:
            continue
        pid, ppid, pgid, tpgid = map(int, fields[:4])
        result[pid] = {'ppid': ppid, 'pgid': pgid, 'tpgid': tpgid,
                       'stat': fields[4], 'uid': int(fields[5])}
    return result


def _darwin_ps(timeout=1):
    return subprocess.run(['ps', '-ax', '-o', 'pid=,ppid=,pgid=,tpgid=,stat=,uid='],
                          check=True, capture_output=True, text=True, timeout=timeout).stdout


def darwin_parents(timeout):
    """Read fresh parent links for a caller check, outside the shared snapshot lock."""
    return {pid: row['ppid'] for pid, row in _parse_ps(_darwin_ps(timeout)).items()}


def _darwin_snapshot(pid=None, fresh=False):
    global _DARWIN_SNAPSHOT, _DARWIN_SNAPSHOT_AT
    with _DARWIN_LOCK:
        refresh = fresh or _DARWIN_SNAPSHOT is None or time.monotonic() - _DARWIN_SNAPSHOT_AT >= 1
        if refresh or (pid is not None and pid not in _DARWIN_SNAPSHOT):
            _DARWIN_SNAPSHOT = _parse_ps(_darwin_ps())
            _DARWIN_SNAPSHOT_AT = time.monotonic()
        if pid is not None and pid not in _DARWIN_SNAPSHOT:
            raise ProcessLookupError(errno.ESRCH, 'No such process', pid)
        return _DARWIN_SNAPSHOT


def _darwin_sysctl(mib):
    libc = ctypes.CDLL(None, use_errno=True)
    sysctl = libc.sysctl
    sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                       ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
    sysctl.restype = ctypes.c_int
    names = (ctypes.c_int * len(mib))(*mib)
    size = ctypes.c_size_t()
    if sysctl(names, len(mib), None, ctypes.byref(size), None, 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    data = ctypes.create_string_buffer(size.value)
    if sysctl(names, len(mib), data, ctypes.byref(size), None, 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return data.raw[:size.value]


def _parse_procargs(data):
    if len(data) < 4:
        raise OSError(errno.EINVAL, 'Invalid process arguments')
    argc = struct.unpack_from('i', data)[0]
    end = data.find(b'\0', 4)
    if argc < 0 or end < 0:
        raise OSError(errno.EINVAL, 'Invalid process arguments')
    parts = [part for part in data[end + 1:].split(b'\0') if part]
    if len(parts) < argc:
        raise OSError(errno.EINVAL, 'Incomplete process arguments')
    return data[4:end], parts[:argc], parts[argc:]


def _darwin_procargs(pid):
    return _parse_procargs(_darwin_sysctl([1, 49, pid]))


def _parse_timeval(data):
    if not data:
        raise ProcessLookupError(errno.ESRCH, 'No such process')
    if len(data) < struct.calcsize('qi'):
        raise OSError(errno.EINVAL, 'Invalid process time')
    return struct.unpack_from('qi', data)


def _darwin_ucomm(pid):
    result = subprocess.run(['ps', '-p', str(pid), '-o', 'ucomm='],
                            capture_output=True, text=True, timeout=1)
    name = result.stdout.strip()
    if not name:
        raise ProcessLookupError(errno.ESRCH, 'No process name', pid)
    return name


def _darwin_name(pid, exe, args):
    for value in [*args[:1], exe]:
        name = os.path.basename(os.fsdecode(value))
        if name:
            return name
    return os.path.basename(_darwin_ucomm(pid))


def _parse_lsof(text):
    files, current, found = {}, None, False
    for line in text.splitlines():
        if line.startswith('p') and line[1:].isdigit():
            found = True
        elif line.startswith('f'):
            current = line[1:]
        elif line.startswith('n') and current is not None:
            files[current] = line[1:]
    if not found:
        raise ProcessLookupError(errno.ESRCH, 'No process files')
    return files


def _darwin_lsof(pid):
    try:
        result = subprocess.run(['lsof', '-nP', '-a', '-p', str(pid), '-F', 'ftn'],
                                capture_output=True, text=True, timeout=1)
    except subprocess.TimeoutExpired as error:  # a busy process: callers treat an OSError as "files unknown"
        raise TimeoutError(errno.ETIMEDOUT, 'lsof timed out') from error
    return _parse_lsof(result.stdout)


def _parse_socket_owner(text, local_port, remote_port, addresses=None):
    names = {'127.0.0.1:%d->127.0.0.1:%d' % (local_port, remote_port),
             '[::1]:%d->[::1]:%d' % (local_port, remote_port)}
    if addresses is not None:
        local, remote = (f'[{host}]' if ':' in host else host for host in addresses)
        names = {f'{local}:{local_port}->{remote}:{remote_port}'}
    pid = None
    for line in text.splitlines():
        if line.startswith('p'):
            pid = int(line[1:]) if line[1:].isdigit() else None
        elif line.startswith('n') and line[1:] in names:
            return pid
    return None


def read_text(path):
    return Path(path).read_text(errors='surrogateescape')


def read_bytes(path):
    return Path(path).read_bytes()


def list_dir(path):
    return os.listdir(path)


def read_link(path):
    return os.readlink(path)


def uid_of(path):
    return os.stat(path).st_uid


def pids(proc=Path('/proc')):
    if DARWIN:
        return list(_darwin_snapshot())
    return [int(entry.name) for entry in proc.iterdir() if entry.name.isdigit()]


def stat_fields(pid, proc=Path('/proc')):
    if DARWIN:
        row = _darwin_snapshot(pid)[pid]
        # Linux-shaped fields: state, ppid, pgid, tpgid and start at 0, 1, 2, 5 and 19.
        fields = ['0'] * 20
        fields[0], fields[1], fields[2] = row['stat'][0], str(row['ppid']), str(row['pgid'])
        fields[5], fields[19] = str(row['tpgid']), start_ticks(pid)
        return fields
    return (proc / str(pid) / 'stat').read_text().rsplit(')', 1)[1].split()


def stat_exists(pid, proc=Path('/proc')):
    if DARWIN:
        try:
            return pid in _darwin_snapshot(pid)
        except ProcessLookupError:
            return False
    return (proc / str(pid) / 'stat').is_file()


def parent(pid, proc=Path('/proc')):
    if DARWIN:
        return _darwin_snapshot(pid)[pid]['ppid']
    return int(stat_fields(pid, proc)[1])


def start_ticks(pid, proc=Path('/proc')):
    if DARWIN:
        sec, usec = _parse_timeval(_darwin_sysctl([1, 14, 1, pid]))
        return '%d.%06d' % (sec, usec)
    return stat_fields(pid, proc)[19]


def uptime(proc=Path('/proc')):
    if DARWIN:
        sec, usec = _parse_timeval(_darwin_sysctl([1, 21]))
        return time.time() - (sec + usec / 1_000_000)
    return float((proc / 'uptime').read_text().split()[0])


def start_ms(ticks, proc=Path('/proc'), now=None):
    if DARWIN:
        return int(float(ticks) * 1000)
    now = time.time() if now is None else now
    # lxcfs can replace /proc/uptime, but start ticks use the kernel boot clock.
    elapsed = time.clock_gettime(time.CLOCK_BOOTTIME) if proc == Path('/proc') else uptime(proc)
    boot = now - elapsed
    return int((boot + int(ticks) / os.sysconf('SC_CLK_TCK')) * 1000)


def comm(pid, proc=Path('/proc')):
    if DARWIN:
        try:
            exe, args, _ = _darwin_procargs(pid)
        except OSError:
            exe, args = b'', []
        return _darwin_name(pid, exe, args)
    return (proc / str(pid) / 'comm').read_text().strip()


def argv(pid, proc=Path('/proc')):
    if DARWIN:
        return _darwin_procargs(pid)[1]
    return (proc / str(pid) / 'cmdline').read_bytes().split(b'\0')


def environ(pid, proc=Path('/proc')):
    if DARWIN:
        return _darwin_procargs(pid)[2] or None
    return (proc / str(pid) / 'environ').read_bytes().split(b'\0')


def uid(pid, proc=Path('/proc')):
    if DARWIN:
        return _darwin_snapshot(pid)[pid]['uid']
    return uid_of(proc / str(pid))


def fd_names(pid, proc=Path('/proc')):
    if DARWIN:
        return [name for name in _darwin_lsof(pid) if name.isdigit()]
    return [entry.name for entry in (proc / str(pid) / 'fd').iterdir()]


def fd_targets(pid, proc=Path('/proc'), *, strict=False):
    if DARWIN:
        return [(name, target) for name, target in _darwin_lsof(pid).items() if name.isdigit()]
    targets = []
    folder = os.path.join(proc, str(pid), 'fd')
    with os.scandir(folder) as entries:
        for entry in entries:
            try:
                targets.append((entry.name, os.readlink(entry.path)))
            except FileNotFoundError:
                continue  # The descriptor closed after the listing.
            except OSError:
                if strict:
                    raise
    return targets


def fd_flags(pid, fd, proc=Path('/proc')):
    """Return the Linux descriptor's open flags."""
    if DARWIN:
        raise OSError(errno.ENOTSUP, 'Descriptor flags are unavailable on macOS')
    for line in (proc / str(pid) / 'fdinfo' / str(fd)).read_text().splitlines():
        key, _, value = line.partition(':')
        if key == 'flags':
            mode = value.strip()
            if mode and all(digit in '01234567' for digit in mode):
                return int(mode, 8)
            raise ValueError('Invalid descriptor flags')
    raise ValueError('Missing descriptor flags')


@contextmanager
def open_fd_file(pid, fd, proc=Path('/proc')):
    """Open a held regular file from the start, even if its old path has been replaced."""
    path = proc / str(pid) / 'fd' / str(fd)
    with open(path, 'rb', opener=lambda name, flags: os.open(name, flags | os.O_NONBLOCK)) as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError('File descriptor does not refer to a regular file')
        yield stream


def resolved_fds(pid, proc=Path('/proc')):
    if DARWIN:
        for name, target in _darwin_lsof(pid).items():
            if name.isdigit():
                yield Path(target).resolve()
        return
    # Resolve the fd path itself: relative, broken and disappearing links keep
    # Path.resolve's semantics. Yield so callers can retain partial matches.
    for entry in (proc / str(pid) / 'fd').iterdir():
        yield entry.resolve()


def fd_target(pid, fd, proc=Path('/proc'), *, readlink=None):
    if DARWIN:
        files = _darwin_lsof(pid)
        if not str(fd).isdigit() or str(fd) not in files:
            raise OSError(errno.ENOENT, 'No such file descriptor', fd)
        return files[str(fd)]
    return (os.readlink if readlink is None else readlink)(proc / str(pid) / 'fd' / str(fd))


def cwd(pid, proc=Path('/proc'), *, readlink=None):
    if DARWIN:
        files = _darwin_lsof(pid)
        if 'cwd' not in files:
            raise OSError(errno.ENOENT, 'No process working directory', pid)
        return files['cwd']
    return (os.readlink if readlink is None else readlink)(proc / str(pid) / 'cwd')


def _tcp_addresses(addresses, table):
    ips = [ipaddress.ip_address(host) for host in addresses]
    if table == 'tcp':
        ips = [getattr(ip, 'ipv4_mapped', None) or ip for ip in ips]
        if any(ip.version != 4 for ip in ips):
            return None
    else:
        ips = [ipaddress.IPv6Address(f'::ffff:{ip}') if ip.version == 4 else ip for ip in ips]
    return tuple(''.join(f'{word:08X}' for (word,) in struct.iter_unpack('=I', ip.packed)) for ip in ips)


def tcp_socket_inode(local_port, remote_port, uid, proc=Path('/proc'), *, read=read_text,
                     check=lambda: None, addresses=None):
    for table in ('tcp', 'tcp6'):
        check()
        pair = _tcp_addresses(addresses, table) if addresses is not None else None
        if addresses is not None and pair is None:
            continue
        try:
            rows = read(f'{proc}/net/{table}').splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            check()
            fields = row.split()
            if len(fields) > 9 and fields[3] == '01':
                local_host, local = fields[1].rsplit(':', 1)
                remote_host, remote = fields[2].rsplit(':', 1)
                if (int(local, 16) == local_port and int(remote, 16) == remote_port and int(fields[7]) == uid
                        and (pair is None or pair == (local_host, remote_host))):
                    return fields[9]
    return None


def pid_with_socket(inode, uid, proc=Path('/proc'), *, candidates=None, ls=list_dir, link=read_link,
                    owner=uid_of, check=lambda: None):
    if candidates is None:
        check()
        candidates = (int(name) for name in ls(os.fspath(proc)) if name.isdigit())
    target = f'socket:[{inode}]'
    for pid in candidates:
        check()
        folder = f'{proc}/{pid}'
        try:
            if owner(folder) != uid:
                continue
            fds = ls(folder + '/fd')
        except OSError:
            continue
        for fd in fds:
            check()
            try:
                if link(f'{folder}/fd/{fd}') == target:
                    return pid
            except OSError:
                continue
    return None


def stat_parent(text):
    # comm may contain spaces or parentheses. State and ppid follow the final ')'.
    return int(text.rsplit(')', 1)[1].split()[1])


def pane_for_pid(pid, panes, parent_of, check):
    visited = set()
    while pid > 0:
        check()
        if pid in panes:
            return panes[pid]
        if pid in visited:
            raise ValueError('Process parent cycle')
        visited.add(pid)
        pid = parent_of(pid)
    return None


def foreground_differs(pid, proc=Path('/proc')):
    if DARWIN:
        row = _darwin_snapshot(pid)[pid]
        return row['pgid'] != row['tpgid']
    fields = stat_fields(pid, proc)
    return fields[2] != fields[5]


def socket_owner(local_port, remote_port, uid, *, timeout=1, addresses=None):
    if DARWIN:
        result = subprocess.run(['lsof', '-nP', '-a', '-u', str(uid), '-iTCP:%d' % local_port,
                                 '-sTCP:ESTABLISHED', '-F', 'pn'],
                                capture_output=True, text=True, timeout=timeout)
        if addresses is not None and result.returncode:
            return None
        return _parse_socket_owner(result.stdout, local_port, remote_port, addresses)
    inode = tcp_socket_inode(local_port, remote_port, uid)
    return pid_with_socket(inode, uid) if inode is not None else None


def table(run=subprocess.run, fresh=False):
    """All processes as {pid: (ppid, name)}. On macOS the ps snapshot is shared for a second; fresh=True reads it
    again (Linux always reads ps)."""
    if DARWIN:
        result = {}
        for pid, row in _darwin_snapshot(fresh=fresh).items():
            try:
                args = argv(pid)
                name = os.path.basename(os.fsdecode(args[0])) if args else ''
                result[pid] = (row['ppid'], name or comm(pid))
            except OSError:
                continue
        return result
    command = ['ps', '-eo', 'pid=,ppid=,comm=']
    ps = run(command, capture_output=True, text=True, timeout=5)
    if ps.returncode:
        raise subprocess.CalledProcessError(ps.returncode, command, output=ps.stdout)
    processes = {}
    for line in ps.stdout.splitlines():
        fields = line.strip().split(None, 2)
        if len(fields) == 3:
            processes[int(fields[0])] = (int(fields[1]), fields[2])
    return processes

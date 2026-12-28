"""Platform process information and the raw readers used by injectable process scans."""
from collections import defaultdict
from contextlib import contextmanager
import ctypes
import errno
import ipaddress
import os
from pathlib import Path
import socket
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


def _parse_socket_owner(text, local_port, remote_port, addresses=None, *, unique=False):
    names = {'127.0.0.1:%d->127.0.0.1:%d' % (local_port, remote_port),
             '[::1]:%d->[::1]:%d' % (local_port, remote_port)}
    if addresses is not None:
        local, remote = (f'[{host}]' if ':' in host else host for host in addresses)
        names = {f'{local}:{local_port}->{remote}:{remote_port}'}
    pid = found = None
    for line in text.splitlines():
        if line.startswith('p'):
            pid = int(line[1:]) if line[1:].isdigit() else None
        elif line.startswith('n') and line[1:] in names:
            if not unique or pid is None:
                return pid
            if found is not None:
                return None
            found = pid
    return found


# open(), not Path(): every tab list and send reads /proc many times, and pathlib doubled the CPU of a read (B1735).
def read_text(path):
    with open(path, errors='surrogateescape') as stream:
        return stream.read()


def read_bytes(path):
    with open(path, 'rb') as stream:
        return stream.read()


def list_dir(path):
    return os.listdir(path)


def read_link(path):
    return os.readlink(path)


def uid_of(path):
    return os.stat(path).st_uid


def pids(proc=Path('/proc')):
    if DARWIN:
        return list(_darwin_snapshot())
    return [int(name) for name in os.listdir(proc) if name.isdigit()]


def stat_fields(pid, proc=Path('/proc')):
    if DARWIN:
        row = _darwin_snapshot(pid)[pid]
        # Linux-shaped fields: state, ppid, pgid, tpgid and start at 0, 1, 2, 5 and 19.
        fields = ['0'] * 20
        fields[0], fields[1], fields[2] = row['stat'][0], str(row['ppid']), str(row['pgid'])
        fields[5], fields[19] = str(row['tpgid']), start_ticks(pid)
        return fields
    return read_text(f'{proc}/{pid}/stat').rsplit(')', 1)[1].split()


def _linux_stats(proc, pids_to_read, *, check_time=lambda: None):
    for pid in pids_to_read:
        check_time()
        try:
            yield pid, stat_fields(pid, proc)
        except (FileNotFoundError, ProcessLookupError):
            continue


def pane_processes(root, scope, *, check_time):
    """Snapshot the scope, descendants and session members of a Linux pane.

    A controlling tty belongs to one session, so the pane session holds every process with the pane tty.
    tty_nr alone is not enough: a container's devpts can reuse the same major and minor numbers.
    """
    proc = Path(ROOT)
    rows, children = {}, defaultdict(list)
    check_time()
    session = int(stat_fields(root, proc)[3])
    for pid, fields in _linux_stats(proc, set(pids(proc)) | scope | {root}, check_time=check_time):
        rows[pid] = (int(fields[1]), int(fields[3]), fields[19])
        children[int(fields[1])].append(pid)
    descendants, pending = set(), [root]
    while pending:
        check_time()
        pid = pending.pop()
        if pid not in descendants:
            descendants.add(pid)
            pending.extend(children[pid])
    return ({pid: (parent, start) for pid, (parent, member_session, start) in rows.items()
             if pid in scope or pid in descendants or member_session == session}, descendants)


def has_child(pid):
    """Read the process tree, skipping PIDs that vanish during the scan."""
    if DARWIN:
        return any(row['ppid'] == pid for row in _darwin_snapshot(fresh=True).values())
    proc = Path(ROOT)
    return any(int(fields[1]) == pid for _, fields in _linux_stats(proc, pids(proc)))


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


def start_ticks(pid, proc=None):
    proc = Path(ROOT) if proc is None else proc  # read ROOT at call time, so a test can give a fake /proc
    if DARWIN:
        sec, usec = _parse_timeval(_darwin_sysctl([1, 14, 1, pid]))
        return '%d.%06d' % (sec, usec)
    return stat_fields(pid, proc)[19]


def rss_bytes(pid, run=subprocess.run):
    if DARWIN:
        result = run(['ps', '-p', str(pid), '-o', 'rss='], capture_output=True, text=True, timeout=1)
        if result.returncode == 1 and not result.stdout.strip():
            raise ProcessLookupError(errno.ESRCH, 'No such process', pid)
        result.check_returncode()
        return int(result.stdout) * 1024
    return int(stat_fields(pid)[21]) * os.sysconf('SC_PAGE_SIZE')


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
    return read_bytes(f'{proc}/{pid}/cmdline').split(b'\0')


def exe(pid, proc=Path('/proc')):
    return read_link(proc / str(pid) / 'exe')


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


_NETLINK_SOCK_DIAG = 4
_SOCK_DIAG_BY_FAMILY = 20
_NETLINK_HEADER = struct.Struct('=IHHII')


def _unix_peer_records(data):
    """Decode one SOCK_DIAG dump datagram as (peers, done)."""
    peers, offset = {}, 0
    while offset < len(data):
        if len(data) - offset < _NETLINK_HEADER.size:
            raise OSError('Truncated sock_diag header.')
        length, kind, flags, sequence, _ = _NETLINK_HEADER.unpack_from(data, offset)
        end, body = offset + length, offset + _NETLINK_HEADER.size
        if end < body or end > len(data) or flags & 0x10 or sequence != 1:
            raise OSError('Invalid or interrupted sock_diag dump.')
        if kind == 3:  # NLMSG_DONE
            if end != body and (end - body < 4 or struct.unpack_from('=i', data, body)[0]):
                raise OSError('sock_diag dump failed.')
            return peers, True
        if kind != _SOCK_DIAG_BY_FAMILY or end - body < 16 or data[body] != socket.AF_UNIX:
            raise OSError('Unexpected sock_diag response.')
        inode = struct.unpack_from('=I', data, body + 4)[0]
        attr = body + 16
        while attr < end:
            if end - attr < 4:
                raise OSError('Truncated sock_diag attribute.')
            size, kind = struct.unpack_from('=HH', data, attr)
            if size < 4 or attr + size > end:
                raise OSError('Invalid sock_diag attribute.')
            if kind == 2:  # UNIX_DIAG_PEER
                if size != 8:
                    raise OSError('Invalid sock_diag peer.')
                peers[inode] = struct.unpack_from('=I', data, attr + 4)[0]
            attr += (size + 3) & ~3
        offset += (length + 3) & ~3
    return peers, False


def unix_socket_peers():
    """Map Unix socket inodes to peer inodes with Linux NETLINK_SOCK_DIAG."""
    # UDIAG_SHOW_PEER, with both words of the no-cookie sentinel.
    request = struct.pack('=BBHIIIII', socket.AF_UNIX, 0, 0, 0xffffffff, 0, 4, 0xffffffff, 0xffffffff)
    header = _NETLINK_HEADER.pack(_NETLINK_HEADER.size + len(request), _SOCK_DIAG_BY_FAMILY, 0x301, 1, 0)
    deadline = time.monotonic() + 1
    peers = {}
    with socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, _NETLINK_SOCK_DIAG) as diag:
        diag.settimeout(1)
        diag.sendto(header + request, (0, 0))
        while (remaining := deadline - time.monotonic()) > 0:
            diag.settimeout(remaining)
            data, _, flags, address = diag.recvmsg(1 << 16)
            if not data or flags & socket.MSG_TRUNC or address[0] != 0:
                raise OSError('Invalid sock_diag datagram.')
            batch, done = _unix_peer_records(data)
            peers.update(batch)
            if done:
                return peers
    raise TimeoutError('sock_diag timed out.')


def cwd(pid, proc=Path('/proc'), *, readlink=None):
    if DARWIN:
        files = _darwin_lsof(pid)
        if 'cwd' not in files:
            raise OSError(errno.ENOENT, 'No process working directory', pid)
        return files['cwd']
    return (os.readlink if readlink is None else readlink)(proc / str(pid) / 'cwd')


def proc_address(text):
    """Decode a /proc TCP address. The kernel prints each 32-bit word in host byte order."""
    raw = bytes.fromhex(text)
    if len(raw) not in (4, 16):
        raise ValueError(text)
    if sys.byteorder == 'little':
        raw = b''.join(raw[index:index + 4][::-1] for index in range(0, len(raw), 4))
    return ipaddress.ip_address(raw)


def unmapped_ip(address):
    """Return the IPv4 address carried by an IPv4-mapped IPv6 address, if any."""
    return getattr(address, 'ipv4_mapped', None) or address


def _diag_peer_uid(client_ip, client_port, server_ip, server_port):
    """Ask the kernel for this one socket with NETLINK_SOCK_DIAG. None means no proof, not no socket."""
    if client_ip.version != server_ip.version:
        return None
    family = socket.AF_INET if client_ip.version == 4 else socket.AF_INET6
    # inet_diag_req_v2 for one socket (no dump flag): ports, addresses, any interface, no cookie.
    request = (struct.pack('=BBBBI', family, socket.IPPROTO_TCP, 0, 0, 0xffffffff)
               + struct.pack('!HH16s16s', client_port, server_port, client_ip.packed, server_ip.packed)
               + struct.pack('=III', 0, 0xffffffff, 0xffffffff))
    header = _NETLINK_HEADER.pack(_NETLINK_HEADER.size + len(request), _SOCK_DIAG_BY_FAMILY, 1, 1, 0)
    with socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, _NETLINK_SOCK_DIAG) as diag:
        diag.settimeout(1)
        diag.sendto(header + request, (0, 0))
        data, _, flags, address = diag.recvmsg(4096)
    body = _NETLINK_HEADER.size
    if flags & socket.MSG_TRUNC or address[0] != 0 or len(data) < body + 72:
        return None
    length, kind, _, sequence, _ = _NETLINK_HEADER.unpack_from(data)
    if kind != _SOCK_DIAG_BY_FAMILY or sequence != 1 or not body + 72 <= length <= len(data):
        return None
    reply_family, state = data[body], data[body + 1]
    size = {socket.AF_INET: 4, socket.AF_INET6: 16}.get(reply_family)
    # The kernel can answer with a listener or a closing socket. Only an established socket on these ends counts.
    if size is None or state != 1 or struct.unpack_from('!HH', data, body + 4) != (client_port, server_port):
        return None
    local, remote = (unmapped_ip(ipaddress.ip_address(data[start:start + size])) for start in (body + 8, body + 24))
    if (local, remote) != (client_ip, server_ip):
        return None
    return struct.unpack_from('=I', data, body + 64)[0]


def tcp_peer_uid(client, server, *, read=None):
    """Return the UID of the unique established client socket for these two TCP endpoints."""
    try:
        client_host, client_port = client[:2]
        server_host, server_port = server[:2]
        if DARWIN:
            uid = os.getuid()
            pid = socket_owner(client_port, server_port, uid, addresses=(client_host, server_host), unique=True)
            return uid if pid is not None else None
        if not sys.platform.startswith('linux'):
            return None
        client_ip, server_ip = (unmapped_ip(ipaddress.ip_address(host)) for host in (client_host, server_host))
        if read is None and ROOT != '/proc':
            read = read_text
        if read is None:
            # Reading the whole table costs milliseconds of CPU on every request (B1735). It stays as the fallback
            # for a kernel that does not answer the direct question.
            try:
                uid = _diag_peer_uid(client_ip, client_port, server_ip, server_port)
            except (OSError, struct.error):
                uid = None
            if uid is not None:
                return uid
            read = read_text
        client_suffix, server_suffix = f':{client_port:04X}', f':{server_port:04X}'
        found = None
        for table in ('tcp', 'tcp6'):
            try:
                lines = read(f'{ROOT}/net/{table}').splitlines()[1:]
            except FileNotFoundError:
                if table == 'tcp6':
                    continue
                raise
            for line in lines:
                fields = line.split()
                if (len(fields) < 4 or fields[3] != '01'
                        or not fields[1].endswith(client_suffix) or not fields[2].endswith(server_suffix)):
                    continue
                try:
                    local = unmapped_ip(proc_address(fields[1].rpartition(':')[0]))
                    remote = unmapped_ip(proc_address(fields[2].rpartition(':')[0]))
                except ValueError:
                    continue
                if (local, remote) != (client_ip, server_ip):
                    continue
                # A row for this very socket must be complete, even if another row has a valid UID.
                if found is not None or len(fields) < 10 or not fields[7].isascii() or not fields[7].isdecimal():
                    return None
                found = int(fields[7])
        return found
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _tcp_addresses(addresses, table):
    ips = [ipaddress.ip_address(host) for host in addresses]
    if table == 'tcp':
        ips = [getattr(ip, 'ipv4_mapped', None) or ip for ip in ips]
        if any(ip.version != 4 for ip in ips):
            return None
    else:
        ips = [ipaddress.IPv6Address(f'::ffff:{ip}') if ip.version == 4 else ip for ip in ips]
    return tuple(''.join(f'{word:08X}' for (word,) in struct.iter_unpack('=I', ip.packed)) for ip in ips)


def tcp_socket_rows(local_port, remote_port, proc=Path('/proc'), *, read=read_text, check=lambda: None,
                    addresses=None):
    """(uid, inode) of each established socket from local_port to remote_port, any owner. It follows the rules of
    tcp_peer_uid: an unreadable table raises OSError (only a missing tcp6 file is skipped: no IPv6), and a matching
    row without a full owner and inode raises ValueError. A caller that needs one row fails closed on either."""
    rows = []
    local_suffix, remote_suffix = f':{local_port:04X}', f':{remote_port:04X}'
    for table in ('tcp', 'tcp6'):
        check()
        pair = _tcp_addresses(addresses, table) if addresses is not None else None
        if addresses is not None and pair is None:
            continue
        try:
            lines = read(f'{proc}/net/{table}').splitlines()[1:]
        except FileNotFoundError:
            if table == 'tcp6':
                continue
            raise
        for line in lines:
            check()
            fields = line.split()
            if (len(fields) < 4 or fields[3] != '01'
                    or not fields[1].endswith(local_suffix) or not fields[2].endswith(remote_suffix)):
                continue
            if pair is not None and pair != (fields[1].rpartition(':')[0], fields[2].rpartition(':')[0]):
                continue
            # A row for this socket must be complete, even if another row is valid.
            if len(fields) < 10 or not fields[7].isascii() or not fields[7].isdecimal():
                raise ValueError('Incomplete socket row')
            rows.append((int(fields[7]), fields[9]))
    return rows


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


def listen_socket_inodes(local_port, uid, proc=Path('/proc'), *, read=read_text):
    """Every LISTEN socket of this uid on local_port, as (table, local address hex, inode), from tcp and tcp6.

    A table that cannot be read raises OSError: the caller must not treat a missing table as "no listener".
    """
    found = []
    for table in ('tcp', 'tcp6'):
        try:
            rows = read(f'{proc}/net/{table}').splitlines()[1:]
        except FileNotFoundError:
            continue  # no IPv6 in this kernel
        for row in rows:
            fields = row.split()
            if len(fields) > 9 and fields[3] == '0A':
                local_host, local = fields[1].rsplit(':', 1)
                if int(local, 16) == local_port and int(fields[7]) == uid:
                    found.append((table, local_host, fields[9]))
    return found


def tcp_address_hex(host, table):
    """The /proc/net/<table> spelling of one IP address, or None when the table cannot hold it."""
    pair = _tcp_addresses((host,), table)
    return pair[0] if pair else None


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


def socket_owner(local_port, remote_port, uid, *, timeout=1, addresses=None, unique=False):
    if DARWIN:
        result = subprocess.run(['lsof', '-nP', '-a', '-u', str(uid), '-iTCP:%d' % local_port,
                                 '-sTCP:ESTABLISHED', '-F', 'pn'],
                                capture_output=True, text=True, timeout=timeout)
        if addresses is not None and result.returncode:
            return None
        return _parse_socket_owner(result.stdout, local_port, remote_port, addresses, unique=unique)
    inode = tcp_socket_inode(local_port, remote_port, uid)
    return pid_with_socket(inode, uid) if inode is not None else None


_RUN = subprocess.run


def _linux_table(proc):
    """What `ps -eo pid=,ppid=,comm=` prints, without a child process: on a busy machine ps waited 0.4 s (B1924).
    Only a process that ended or that this user may not see is left out, as in ps. Any other error is raised, because
    a table with holes would make live agents look closed."""
    processes = {}
    for name in os.listdir(proc):
        if not name.isdigit():
            continue
        try:
            text = read_bytes(f'{proc}/{name}/stat')
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        # The name can hold spaces and parentheses: it ends at the last ')'. The state and the parent follow it.
        head, _, tail = text.rpartition(b')')
        comm_name = head.partition(b'(')[2].decode(errors='replace').strip(' ')
        if comm_name:
            processes[int(name)] = (int(tail.split(None, 2)[1]), comm_name)
    return processes


def table(run=subprocess.run, fresh=False, *, strict=False):
    """All processes as {pid: (ppid, name)}. On macOS the ps snapshot is shared for a second; fresh=True reads it
    again. Linux always reads /proc again; a caller with its own run gets ps through it."""
    if DARWIN:
        result = {}
        for pid, row in _darwin_snapshot(fresh=fresh).items():
            try:
                args = argv(pid)
                name = os.path.basename(os.fsdecode(args[0])) if args else ''
                result[pid] = (row['ppid'], name or comm(pid))
            except OSError:
                if strict:
                    result[pid] = (row['ppid'], '')
        return result
    if run is _RUN:
        return _linux_table(ROOT)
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

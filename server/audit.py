"""Append-only records of changes made through Tether and its tools."""
import contextlib
import contextvars
from collections import Counter
from datetime import date, datetime, timedelta, timezone
import errno
from itertools import chain, groupby
import json
import math
import os
import re
import secrets
import stat
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

try:
    import fcntl
except ImportError:
    fcntl = None

import paths

PATH = '/mobile/api/audit'
RETENTION_DAYS = 90
DETAIL_LIST_MAX = 50  # Matches review_links.MAX_LINKS. Importing review_links here would create a cycle.
KINDS = {
    'setting.codex_level': 'settings', 'setting.codex_run': 'settings',
    'setting.autonomy_level': 'settings', 'setting.reviewers': 'settings',
    'setting.advisor': 'settings', 'setting.claude_advisor': 'settings', 'setting.optimizations': 'settings',
    'setting.learning': 'settings', 'setting.automation': 'settings',
    'passkey.add': 'settings', 'passkey.remove': 'settings',
    'setting.urgent_calls': 'settings', 'setting.call_pin': 'settings',
    'setting.urgent_calls_on': 'settings', 'setting.urgent_call_test': 'settings',
    'setting.urgent_calls_bot': 'settings', 'setting.urgent_calls_worker': 'settings',
    'setting.roles': 'settings', 'spend.paused': 'automation',
    'tab.start': 'tabs', 'tab.reuse': 'tabs', 'tab.close': 'tabs', 'tab.restart': 'tabs', 'tab.channel': 'tabs', 'tab.clear': 'tabs', 'tab.done': 'tabs',
    'tab.sleep': 'tabs', 'tab.wake': 'tabs', 'tab.keep_awake': 'tabs', 'tab.tidy': 'tabs',
    'task.stop': 'tabs',
    'input_draft.send': 'tabs', 'input_draft.clear': 'tabs',
    'review.link': 'reviews', 'review.stop': 'reviews', 'review.verdict': 'reviews', 'review.grant': 'reviews',
    'review.hold': 'reviews', 'review.resume': 'reviews', 'review.restart': 'reviews',
    'backlog.add': 'backlog', 'backlog.start': 'backlog', 'backlog.done': 'backlog',
    'backlog.move': 'backlog', 'backlog.remove': 'backlog',
    'lesson.add': 'lessons', 'lesson.remove': 'lessons', 'lesson.dispute': 'lessons',
    'advisor.ask': 'advisor', 'approval.approve': 'approvals', 'approval.deny': 'approvals',
    'auto.stale_ask': 'automation', 'auto.undo': 'automation',
    'watch.add': 'automation', 'watch.on': 'automation', 'watch.off': 'automation',
    'watch.remove': 'automation', 'watch.adopt': 'automation',
    'outcome.add': 'automation', 'outcome.edit': 'automation', 'outcome.attach': 'automation',
    'outcome.report': 'automation', 'outcome.remove': 'automation',
    'outcome.start': 'automation', 'outcome.wake': 'automation',
    'resource.action': 'resources',
}
MISSING = object()
_SECRET_KEYS = ('token', 'secret', 'password', 'credential', 'assertion', 'approval',
                'signature', 'public_key', 'cookie', 'key_material')
_SOURCES = ('ui', 'agent-cli', 'cli', 'hook', 'server', 'unknown')
_AGENT_COMMANDS = {'claude': 'claude', 'codex': 'codex', 'agy': 'antigravity'}
_AGENT_LABELS = {'claude': 'Claude tab', 'codex': 'Codex tab', 'antigravity': 'Antigravity tab'}
_PANE = re.compile(r'%[0-9]+')
_ID = re.compile(r'[0-9]{16}-[0-9a-f]{6}')
_DAY = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}\.jsonl')
_ACTOR = contextvars.ContextVar('audit_actor', default=None)
_LOCK = threading.Lock()
_LEGACY_LOCK_TIMEOUT = 0.25
_LEGACY_TIMED_OUT = False
_LEGACY_WARNED = False
_PENDING = '.pending.jsonl'
_SPOOL = '.spool'
_SPOOL_WARN_LOCK = threading.Lock()
_SPOOL_WARNED = set()
_TAB_LOCK = threading.Lock()
_TABS = {}
_PRUNED = set()
_FACETS = None


@contextlib.contextmanager
def acting(source, *, device=None, pane=None, tab=None):
    token = _ACTOR.set({'source': source, 'device': device, 'pane': pane, 'tab': tab})
    try:
        yield
    finally:
        _ACTOR.reset(token)


def _browser(ua):
    for marker, name in (('edg/', 'Edge'), ('chrome/', 'Chrome'), ('firefox/', 'Firefox'), ('safari/', 'Safari')):
        if marker in ua:
            return name
    return None


def device_name(ua):
    ua = (ua or '').lower()
    if 'python-urllib' in ua or 'curl/' in ua or ua == 'curl':
        return None
    browser = _browser(ua) or 'Browser'
    for marker, name in (('iphone', 'iPhone'), ('ipad', 'iPad'), ('android', 'Android'),
                         ('mac', 'Mac'), ('windows', 'Windows'), ('linux', 'Linux')):
        if marker in ua:
            return f'{browser} on {name}'
    return f'{browser} on Computer'


def actor_from_request(headers):
    """The pane is a claim. server.Handler checks it before use."""
    client = headers.get('X-Tether-Client')
    pane = headers.get('X-Tether-Pane') or ''
    ua = headers.get('User-Agent') or ''
    if client == 'agent-cli' and _PANE.fullmatch(pane):
        return {'source': 'agent-cli', 'pane': pane}
    if client == 'web':
        return {'source': 'ui', 'device': device_name(ua)}
    device = device_name(ua) if _browser(ua.lower()) else None
    return {'source': 'unknown', 'device': device or ua[:60] or 'No user agent'}


def _tab_name(pane):
    with _TAB_LOCK:
        now = time.monotonic()
        expires, metadata = _TABS.get(pane, (0, (None, None, None)))
        if now < expires:
            return metadata
        metadata = (None, None, None)
        try:
            result = subprocess.run([paths.TMUX, 'display-message', '-p', '-t', pane,
                                     '#{@chat_name}\t#{pane_current_command}'],
                                    capture_output=True, text=True, timeout=1)
            if result.returncode == 0:
                name, separator, command = result.stdout.rstrip('\r\n').rpartition('\t')
                if separator:
                    cmd = command.strip()
                    agent = _AGENT_COMMANDS.get(cmd)
                    channel = None
                    if cmd in ('agy', 'exe') or bool(re.fullmatch(r'python3(\.\d+t?)?', cmd)):
                        ch = subprocess.run([paths.TMUX, 'display-message', '-p', '-t', pane, '#{@agent_channel}'],
                                            capture_output=True, text=True, timeout=1)
                        if ch.returncode == 0 and ch.stdout.strip() == 'acp':
                            import agy_acp
                            agent = agy_acp.pane_agent(pane)
                            channel = 'acp'
                    metadata = (name.strip() or None, agent, channel)
        except (OSError, subprocess.SubprocessError, UnicodeError):
            pass
        _TABS[pane] = (now + 60, metadata)
        return metadata


def _resolve_actor(actor):
    if actor is None:
        actor = _ACTOR.get()
    if actor is None:
        pane = os.environ.get('TMUX_PANE', '')
        actor = {'source': 'agent-cli', 'pane': pane} if _PANE.fullmatch(pane) else {'source': 'cli'}
    source = actor.get('source')
    result = {'source': source if source in _SOURCES else 'unknown'}
    for key in ('device', 'tab'):
        value = actor.get(key)
        if isinstance(value, str) and value:
            result[key] = value
    agent = actor.get('agent')
    if isinstance(agent, str) and agent in _AGENT_LABELS:
        result['agent'] = agent
    channel = actor.get('channel')
    if isinstance(channel, str) and channel in ('acp', 'tui'):
        result['channel'] = channel
    pane = actor.get('pane')
    if isinstance(pane, str) and _PANE.fullmatch(pane):
        result['pane'] = pane
        if 'tab' not in result or 'agent' not in result:
            info = _tab_name(pane)
            name, agent = info[0], info[1]
            channel = info[2] if len(info) > 2 else None
            if name:
                result.setdefault('tab', name)
            if agent:
                result.setdefault('agent', agent)
            if channel:
                result.setdefault('channel', channel)
    return result


def capture_actor():
    """Resolve the actor now for deferred work that can outlive the request or pane."""
    try:
        return _resolve_actor(None)
    except Exception:
        return {'source': 'unknown'}


def actor_name(actor):
    name = actor.get('tab') or actor.get('device')
    if name:
        return name
    if actor['source'] in ('agent-cli', 'hook') or actor.get('pane'):
        return _AGENT_LABELS.get(actor.get('agent'), 'An agent tab')
    return actor['source']


def folder():
    return paths.CONFIG / 'audit'


_folder = folder


def _try_flock(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
            raise
        return False
    return True


def _take_legacy_lock(fd):
    global _LEGACY_TIMED_OUT, _LEGACY_WARNED
    wait = 0 if _LEGACY_TIMED_OUT else _LEGACY_LOCK_TIMEOUT
    deadline = None
    while True:
        if _try_flock(fd):
            _LEGACY_TIMED_OUT = False
            return True
        if not wait:
            break
        now = time.monotonic()
        if deadline is None:
            deadline = now + wait
        if now >= deadline:
            break
        time.sleep(min(0.01, deadline - now))
        if time.monotonic() >= deadline:
            break
    _LEGACY_TIMED_OUT = True
    if not _LEGACY_WARNED:
        _LEGACY_WARNED = True
        _warn('legacy lock is busy. New records are queued for replay.')
    return False


@contextlib.contextmanager
def _locked(folder):
    with _LOCK:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if fcntl is None:
            with _legacy_fd(folder) as fd:
                yield fd
            return

        flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        writer = os.open(folder / '.writer.lock', flags, 0o200)
        try:
            info = os.fstat(writer)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
                raise OSError('Invalid audit writer lock.')
            if stat.S_IMODE(info.st_mode) != 0o200:
                os.fchmod(writer, 0o200)
            fcntl.flock(writer, fcntl.LOCK_EX)
            with _legacy_fd(folder) as fd:
                yield fd if _take_legacy_lock(fd) else None
        finally:
            os.close(writer)


@contextlib.contextmanager
def _legacy_fd(folder):
    fd = os.open(folder / '.lock', os.O_CREAT | os.O_RDWR | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        yield fd
    finally:
        os.close(fd)


def _day_files(folder):
    try:
        candidates = list(folder.iterdir())
    except FileNotFoundError:
        return
    for path in sorted(candidates, reverse=True):
        if not _DAY.fullmatch(path.name):
            continue
        try:
            day = date.fromisoformat(path.stem)
        except ValueError:
            continue
        yield day, path


def _prune(folder, today):
    key = (folder, today)
    if key in _PRUNED:
        return
    _PRUNED.add(key)
    cutoff = today - timedelta(days=RETENTION_DAYS)
    for day, path in _day_files(folder):
        if day < cutoff and not path.is_dir():
            path.unlink(missing_ok=True)


def _warn(message):
    try:
        print(f'Audit log: {message}', file=sys.stderr)
    except Exception:
        pass  # An unavailable stderr must not fail the action either.


def prune():
    """Prune on startup as well as on the first write of each UTC day."""
    try:
        folder = _folder()
        if folder.exists():
            with _locked(folder) as lock:
                if lock is not None:
                    today = _utc_day(time.time())
                    _replay(folder, lock, today)
                    _prune(folder, today)
    except Exception as exc:
        _warn(f'could not prune ({type(exc).__name__}).')


def _scalar(value):
    return type(value) in (str, int, bool, type(None)) or (type(value) is float and math.isfinite(value))


def _detail_value(value):
    return _scalar(value) or (type(value) is list and len(value) <= DETAIL_LIST_MAX
                              and all(isinstance(item, str) and 1 <= len(item) <= 64 for item in value))


def clip(text, limit):
    """Shorten audit text to its cap, preserving a word break if it fits."""
    if not isinstance(text, str) or len(text) <= limit:
        return text
    if limit <= 0:
        return ''
    prefix = text[:limit - 1]
    boundary = re.search(r'\s\S*\Z', prefix)
    if boundary and boundary.start() * 2 >= limit:
        prefix = re.sub(r'[\s,;:–—-]+\Z', '', prefix[:boundary.start()])
    return prefix + '…'


def _unordered(path):
    """True when the ordering marker names this day. A lock file that is not a regular file cannot be read without
    risk of blocking, so the order is unknown: report True, and readers sort the day."""
    try:
        fd = os.open(path.with_name('.lock'), os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0))
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return True
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            return path.stem.encode() in stream.read().splitlines()
    finally:
        os.close(fd)


def _predates_tail(path, entry):
    """The entry is older than the day log's last line (reads that line only)."""
    with contextlib.closing(_entries(path, newest_first=True)) as entries:
        previous = next(entries, None)
    return bool(previous) and previous['id'][:16] > entry['id'][:16]


def _mark_clock_reversal(lock, path, entry):
    # Use the lock file to flag days whose writes are out of timestamp order.
    if _predates_tail(path, entry):
        _mark_unordered(lock, path)


def _mark_unordered(lock, path):
    if not _unordered(path):
        marker = (path.stem + '\n').encode()
        written = os.write(lock, marker)
        if written != len(marker):
            os.ftruncate(lock, os.fstat(lock).st_size - written)
            raise OSError('Short audit ordering write.')


def _utc_day(at):
    return datetime.fromtimestamp(at, timezone.utc).date()


def _append(path, line):
    flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError('Invalid audit log file.')
        if info.st_size and os.pread(fd, 1, info.st_size - 1) != b'\n':
            line = b'\n' + line
        written = os.write(fd, line)
        if written != len(line):
            # Remove the failed fragment so the next append starts on a new line.
            os.ftruncate(fd, info.st_size)
            raise OSError('Short audit write.')
    finally:
        os.close(fd)


def _file_stamp(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISREG(info.st_mode):
        return info.st_size, info.st_mtime_ns
    return None


def _pending_stamp(folder):
    if fcntl is not None:
        stamp = _file_stamp(folder / _PENDING)
        if stamp and stamp[0]:
            return stamp
    return None


def _spool_files(folder):
    return sorted(path for path in (folder / _SPOOL).glob('*') if path.suffix in ('.json', '.landing'))


def _warn_spool_once(path, message):
    with _SPOOL_WARN_LOCK:
        if path.name in _SPOOL_WARNED:
            return
        _SPOOL_WARNED.add(path.name)
    _warn(message)


def _spool_entry(path, *, follow_claim=False):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError('Invalid audit spool file.')
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                entry = json.load(stream)
        finally:
            os.close(fd)
        if _valid(entry) and entry['id'] == path.stem:
            return entry
    except FileNotFoundError:
        # Replay may have claimed the file after the reader listed it, but not appended it yet.
        if follow_claim and path.suffix == '.json':
            return _spool_entry(path.with_suffix('.landing'))
        return None
    except (OSError, ValueError, RecursionError):
        pass
    _warn_spool_once(path, f'could not read spool file {path.name}.')
    return None


def _queued_entries(folder, pending_stamp, spool_files):
    if pending_stamp:
        yield from _entries(folder / _PENDING)
    for path in spool_files:
        entry = _spool_entry(path, follow_claim=True)
        if entry is not None:
            yield entry


def _replay(folder, lock, today):
    cutoff = today - timedelta(days=RETENTION_DAYS)
    ids_by_day = {}

    def append_once(entry):
        day = _utc_day(entry['at'])
        if day < cutoff:
            return
        path = folder / f'{day}.jsonl'
        if day not in ids_by_day:
            ids_by_day[day] = {existing['id'] for existing in _entries(path)}
        ids = ids_by_day[day]
        if entry['id'] not in ids:
            line = (json.dumps(entry) + '\n').encode('utf-8')
            _mark_clock_reversal(lock, path, entry)
            _append(path, line)
            ids.add(entry['id'])
    if _pending_stamp(folder):
        pending = folder / _PENDING
        try:
            for entry in sorted(_entries(pending), key=lambda entry: entry['id']):
                append_once(entry)
        except Exception as exc:
            # Keep the pending file whole (ids already appended are skipped next time) and land the spool anyway.
            _warn(f'could not replay pending records ({type(exc).__name__}).')
        else:
            try:
                fd = os.open(pending, os.O_WRONLY | os.O_NOFOLLOW)
                try:
                    os.ftruncate(fd, 0)
                finally:
                    os.close(fd)
            except OSError as exc:  # its ids are in the log now, so the next replay skips them
                _warn(f'could not clear pending records ({type(exc).__name__}).')

    _replay_spool(folder, lock, cutoff, ids_by_day)


def _replay_spool(folder, lock, cutoff, ids_by_day):
    files = _spool_files(folder)
    leftover_ids = {path.stem for path in files if path.suffix == '.landing'}
    for path in files:
        try:
            entry = _spool_entry(path)
            if entry is None:
                continue
            day = _utc_day(entry['at'])
            if day < cutoff:
                path.unlink()
                continue
            day_log = folder / f'{day}.jsonl'
            if path.suffix == '.landing':
                if day not in ids_by_day:
                    ids_by_day[day] = {row['id'] for row in _entries(day_log) if row['id'] in leftover_ids}
                if entry['id'] in ids_by_day[day]:
                    path.unlink()
                    continue
            elif path.stem in leftover_ids:
                continue  # Preserve a leftover file with the same id for recovery.
            older = _predates_tail(day_log, entry)  # reads the last line only: a spooled entry may predate it
            if older and not stat.S_ISREG(os.fstat(lock).st_mode):
                # Without a saved order marker, readers that page newest-first could hide newer records.
                _warn_spool_once(path, f'spool file {path.name} waits: the audit order marker cannot be saved.')
                continue
            if path.suffix == '.json':
                landing = path.with_suffix('.landing')
                os.replace(path, landing)
                path = landing

            if older:
                _mark_unordered(lock, day_log)
            _append(day_log, (json.dumps(entry) + '\n').encode('utf-8'))
            path.unlink()
        except Exception as exc:
            _warn_spool_once(path, f'could not replay spool file {path.name} ({type(exc).__name__}).')


def _build_entry(kind, summary, *, project, actor, detail, old=MISSING, new=MISSING, undo=False):
    if kind not in KINDS:
        _warn('unknown kind.')
        return None
    setting = KINDS[kind] == 'settings'
    if setting and old is not MISSING and new is not MISSING and old == new:
        return None
    entry = {'kind': kind, 'summary': clip(' '.join(summary.split()), 200), 'actor': _resolve_actor(actor)}
    if setting:
        for key, value in (('old', old), ('new', new)):
            if _scalar(value):
                entry[key] = clip(value, 120)
    if isinstance(project, str) and project:
        entry['project'] = project
    if undo:
        entry['undo'] = True
    safe = {}
    for key, value in detail.items():
        if not _detail_value(value) or any(word in key.casefold() for word in _SECRET_KEYS):
            continue
        safe[key] = clip(value, 200)
        if len(safe) == (12 if kind == 'tab.tidy' else 8):
            break
    if safe:
        entry['detail'] = safe
    return entry


def record(kind, summary, *, old=MISSING, new=MISSING, project=None, actor=None, undo=False, **detail):
    """Write one action. An audit failure must never fail the action itself."""
    try:
        entry = _build_entry(kind, summary, old=old, new=new, project=project, actor=actor, undo=undo, detail=detail)
        if entry is None:
            return None
        folder = _folder()
        with _locked(folder) as lock:
            at = float(time.time())
            if lock is not None:
                day = _utc_day(at)
                try:
                    _replay(folder, lock, day)
                    _prune(folder, day)
                except Exception as exc:
                    _warn(f'could not replay or prune ({type(exc).__name__}).')
            entry.update(id=f'{int(at * 1000):016d}-{secrets.token_hex(3)}', at=at)
            line = (json.dumps(entry, allow_nan=False) + '\n').encode('utf-8')
            if lock is None:
                _append(folder / _PENDING, line)
            else:
                path = folder / f'{day}.jsonl'
                _mark_clock_reversal(lock, path, entry)
                _append(path, line)
        return entry
    except Exception as exc:
        _warn(f'could not record ({type(exc).__name__}).')
        return None


def record_soon(kind, summary, *, project=None, actor=None, **detail):
    """Publish a spool file for a later writer to replay."""
    try:
        entry = _build_entry(kind, summary, project=project, actor=actor, detail=detail)
        if entry is None:
            return None
        at = float(time.time())
        entry.update(id=f'{int(at * 1000):016d}-{secrets.token_hex(3)}', at=at)
        line = (json.dumps(entry, allow_nan=False) + '\n').encode('utf-8')
        folder = _folder()
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        spool = folder / _SPOOL
        spool.mkdir(mode=0o700, exist_ok=True)
        name = entry['id'] + '.json'
        temp = spool / (name + '.tmp')
        fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(line)
            os.replace(temp, spool / name)
        except Exception:
            temp.unlink(missing_ok=True)
            raise
        return entry
    except Exception as exc:
        _warn(f'could not record ({type(exc).__name__}).')
        return None


def _valid(entry):
    if not isinstance(entry, dict):
        return False
    if not all(isinstance(entry.get(key), str) for key in ('id', 'kind', 'summary')):
        return False
    actor = entry.get('actor')
    detail = entry.get('detail', {})
    at = entry.get('at')
    return (_ID.fullmatch(entry['id']) and entry['kind'] in KINDS
            and type(at) in (int, float) and 0 <= at <= 253402300799  # last second of year 9999
            and isinstance(actor, dict) and actor.get('source') in _SOURCES
            and all(isinstance(value, str) for value in actor.values())
            and isinstance(entry.get('project', ''), str)
            and _scalar(entry.get('old')) and _scalar(entry.get('new'))
            and isinstance(detail, dict) and all(_detail_value(value) for value in detail.values()))


def _reverse_lines(stream):
    """Read an append-only file from its end, one block at a time."""
    position = stream.seek(0, os.SEEK_END)
    fragment = b''
    while position:
        size = min(position, 8192)
        position -= size
        stream.seek(position)
        fragment, *lines = (stream.read(size) + fragment).split(b'\n')
        yield from reversed(lines)
    if fragment:
        yield fragment


def _entries(path, *, newest_first=False):
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return
        stream = path.open('rb')
    except FileNotFoundError:  # Retention may run while a reader lists the files.
        return
    with stream:
        for line in _reverse_lines(stream) if newest_first else stream:
            if not line:
                continue
            try:
                entry = json.loads(line)
                if _valid(entry):
                    yield entry
            except (ValueError, UnicodeError, RecursionError):
                continue


def _newest_entries(path, pending=()):
    if pending:
        entries = chain(_entries(path), pending)
        yield from sorted(entries, key=lambda entry: entry['id'], reverse=True)
        return
    with contextlib.closing(_entries(path, newest_first=True)) as stream:
        first = next(stream, None)  # Snapshot the file end before reading the ordering marker.
        if first is None:
            return
        entries = chain((first,), stream)
        if _unordered(path):
            yield from sorted(entries, key=lambda entry: entry['id'], reverse=True)
        else:
            for _, same_millisecond in groupby(entries, key=lambda entry: entry['id'][:16]):
                yield from sorted(same_millisecond, key=lambda entry: entry['id'], reverse=True)


def _text_values(entry):
    yield from (entry['summary'], entry['kind'], entry.get('project', ''), *entry['actor'].values())
    yield from (str(entry[key]) for key in ('old', 'new') if key in entry)
    for value in entry.get('detail', {}).values():
        if isinstance(value, list):
            yield from value
        else:
            yield str(value)


def query(text=None, kinds=None, project=None, actor=None, since=None, until=None, limit=50, before=None):
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError('Use a limit from 1 to 200.')
    words = (text or '').casefold().split()
    kinds = set(kinds or ())
    project = project.casefold() if project else None
    actor = actor.casefold() if actor else None
    folder = _folder()
    pending = {}
    # Replay publishes day files before it removes queued entries. Read the queued entries first.
    for entry in _queued_entries(folder, _pending_stamp(folder), _spool_files(folder)):
        pending.setdefault(_utc_day(entry['at']), []).append(entry)
    days = {day for day, _ in _day_files(folder)} | pending.keys()
    if since is not None:
        # A day file holds only entries of its UTC day. Do not read the days that ended before `since`.
        epoch = date(1970, 1, 1).toordinal()
        days = {day for day in days if (day.toordinal() + 1 - epoch) * 86400 > since}
    matches = []
    seen = set()
    for day in sorted(days, reverse=True):
        for entry in _newest_entries(folder / f'{day}.jsonl', pending.get(day)):
            kind = entry['kind']
            if entry['id'] in seen or (before and entry['id'] >= before):
                continue
            if (since is not None and entry['at'] < since) or (until is not None and entry['at'] >= until):
                continue
            if kinds and kind not in kinds and KINDS[kind] not in kinds:
                continue
            if project and entry.get('project', '').casefold() != project:
                continue
            if actor:
                entry_actor = entry['actor']
                if not any(actor in value.casefold() for value in (*entry_actor.values(), actor_name(entry_actor))):
                    continue
            if words:
                values = [value.casefold() for value in _text_values(entry)]
                if not all(any(word in value for value in values) for word in words):
                    continue
            if len(matches) == limit:
                return {'entries': matches, 'next': matches[-1]['id']}
            matches.append(entry)
            seen.add(entry['id'])
    return {'entries': matches, 'next': None}


def facets():
    global _FACETS
    folder = _folder()
    pending_stamp = _pending_stamp(folder)
    spool_files = _spool_files(folder)
    spool_stamp = [(path.name, _file_stamp(path)) for path in spool_files]
    files = []
    for _, path in _day_files(folder):
        stamp = _file_stamp(path)
        if stamp:
            files.append((path.name, stamp))
    key = (folder, pending_stamp, spool_stamp, files)
    cached = _FACETS
    if cached is not None and cached[0] == key:
        return cached[1]
    kinds = Counter()
    projects, actors = set(), set()
    pending = list(_queued_entries(folder, pending_stamp, spool_files))
    # Replay may have created new day files since the cache key was collected.
    if pending_stamp or spool_files:
        day_paths = (path for _, path in _day_files(folder))
    else:
        day_paths = (folder / name for name, _ in files)
    seen = set()
    for entry in chain(chain.from_iterable(_entries(path) for path in day_paths), pending):
        if entry['id'] in seen:
            continue
        seen.add(entry['id'])
        kinds[entry['kind']] += 1
        if entry.get('project'):
            projects.add(entry['project'])
        actors.add(actor_name(entry['actor']))
    result = {'kinds': [{'id': kind, 'group': KINDS[kind], 'count': kinds[kind]} for kind in KINDS if kinds[kind]],
              'projects': sorted(projects, key=str.casefold), 'actors': sorted(actors, key=str.casefold)}
    _FACETS = key, result
    return result


def handles(path):
    return path.split('?', 1)[0] == PATH


def _epoch(value, name):
    if value is None:
        return None
    try:
        number = float(value)
        if math.isfinite(number):
            return number
    except ValueError:
        pass
    raise ValueError(f'Use epoch seconds for {name}.')


def get(handler):
    try:
        params = {key: values[0] for key, values in parse_qs(urlsplit(handler.path).query,
                                                           keep_blank_values=True).items()}
        try:
            limit = int(params.get('limit', 50))
        except ValueError:
            raise ValueError('Use a limit from 1 to 200.') from None
        result = query(text=params.get('q'), kinds=[kind.strip() for kind in params.get('kind', '').split(',') if kind.strip()],
                       project=params.get('project'), actor=params.get('actor'), since=_epoch(params.get('since'), 'since'),
                       until=_epoch(params.get('until'), 'until'), limit=limit, before=params.get('before'))
        if params.get('facets') == '1':
            result['facets'] = facets()
        result['retention_days'] = RETENTION_DAYS
    except ValueError as exc:
        handler.respond(400, {'error': str(exc)})
    except OSError:
        handler.respond(500, {'error': 'Tether could not read the audit log.'})
    else:
        handler.respond(200, result)

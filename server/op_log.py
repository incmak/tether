"""Serialize outbox writes and check operation receipts across routes."""
from contextlib import contextmanager, suppress
from dataclasses import dataclass
import hashlib
import json
import logging
import os
import re
import stat
import tempfile
import threading
import time

try:
    from . import paths
except ImportError:
    import paths

KEEP = 7 * 86400
LIMIT = 2000
UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', re.I | re.ASCII)
LOG = logging.getLogger(__name__)
CONFLICT = 409, {'error': 'This outbox operation ID already belongs to a different request.'}
RECEIPTS_FULL = 503, {'error': 'Tether holds too many recent offline changes. Try again later.',
                     'code': 'receipts-full'}
UNKNOWN_OUTCOME = 409, {'error': 'Tether cannot confirm that this item was saved. Check the backlog, then discard this row.',
                        'code': 'unknown-outcome'}
BACKLOG_ADD = '/mobile/api/projects/backlog-add'
_guard = threading.Lock()
_locks = {}


def client_created(value, now):
    if type(value) in (int, float) and now - KEEP <= value <= now + 60:
        return value
    return None


@dataclass(frozen=True)
class Operation:
    key: str
    path: str
    sha256: str

    def matches(self, entry):
        # Old receipts lack these fields. Honor them until they expire.
        return entry.get('path', self.path) == self.path and entry.get('sha256', self.sha256) == self.sha256

    def entry(self, body, status):
        return {'at': time.time(), 'body': body, 'path': self.path, 'sha256': self.sha256, 'status': status}

    def reply(self, entry):
        return (entry['status'], entry['body']) if self.matches(entry) else CONFLICT


def valid_record(key, entry, *, legacy=False):
    return (UUID.fullmatch(key) and isinstance(entry, dict) and type(entry.get('at')) in (int, float)
            and -float('inf') < entry['at'] < float('inf') and isinstance(entry.get('body'), dict)
            and (legacy or isinstance(entry.get('path'), str) and isinstance(entry.get('sha256'), str)))


def _success(entry):
    status = entry.get('status')
    return type(status) is int and 200 <= status < 300


def receipts(data, now):
    if not isinstance(data, dict):
        return {}
    return {key: entry for key, entry in data.items()
            if valid_record(key, entry) and _success(entry) and entry['at'] >= now - KEEP}


@contextmanager
def _locked(key):
    with _guard:
        if key not in _locks:
            _locks[key] = [threading.Lock(), 0]
        entry = _locks[key]
        entry[1] += 1  # Count both the holder and callers waiting to acquire the lock.
    try:
        with entry[0]:
            yield
    finally:
        with _guard:
            entry[1] -= 1
            if not entry[1]:
                del _locks[key]


@contextmanager
def committing():
    """Once a write can reach disk, an exception is a server failure."""
    try:
        yield
    except OSError:
        raise
    except Exception as exc:
        LOG.warning('Could not confirm the outbox write (%s).', type(exc).__name__)
        raise OSError('Tether could not confirm the outbox write.') from exc


def read_regular(path):
    """Read a store without waiting. A sandbox can write in these folders, so refuse links, pipes and folders."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as source:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f'{path.name} is not a regular file.')
        return source.read().decode('utf-8')


def _load(path, now):
    try:
        data = json.loads(read_regular(path))
        if not isinstance(data, dict):
            raise ValueError('The log is not an object.')
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError) as exc:
        LOG.warning('Ignoring unreadable outbox operation log (%s).', type(exc).__name__)
        return {}
    records = {}
    invalid = 0
    for key, entry in data.items():
        if not valid_record(key, entry, legacy=True):
            invalid += 1
            continue
        if not _success(entry):
            if ('status' in entry or entry.get('path') != BACKLOG_ADD or not isinstance(entry.get('sha256'), str)):
                invalid += 1
                continue
            # An unfinished intent from the old log has no pre- or post-write hash.
            status, body = UNKNOWN_OUTCOME
            entry = dict(entry, status=status, body=body)
        if entry['at'] >= now - KEEP:
            records[key] = entry
    if invalid:
        LOG.warning('Ignoring %d invalid outbox operation log records.', invalid)
    return records


def save(path, data):
    fd, temp = tempfile.mkstemp(prefix='.outbox-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(data, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temp)


def apply(handler, request, work, *, lookup):
    """Serialize by operation ID across both routes, including receipt lookup and work.

    Two server processes do not share this lock.
    """
    key = getattr(handler, 'headers', {}).get('X-Tether-Op')
    if key is None:
        return work(None)
    if not UUID.fullmatch(key):
        return 400, {'error': 'Invalid outbox operation ID.'}
    route = handler.path.split('?', 1)[0]
    try:
        payload = json.dumps(request, sort_keys=True, separators=(',', ':')).encode('utf-8')
        op = Operation(key.lower(), route, hashlib.sha256(payload).hexdigest())
        with _locked(op.key):
            now = time.time()
            record = _load(paths.CACHE / 'outbox.json', now).get(op.key)
            if record is not None:
                return op.reply(record)
            if lookup(op.key, now) is not None:
                return CONFLICT
            return work(op)
    except (OSError, ValueError, TypeError) as exc:
        LOG.warning('Could not use the outbox operation log (%s).', type(exc).__name__)
        return 500, {'error': 'Cannot save the outbox operation.'}

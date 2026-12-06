"""Serialize outbox writes and check operation receipts across routes."""
from contextlib import contextmanager, suppress
from dataclasses import dataclass
import hashlib
import json
import logging
import os
import re
import stat
import sys
import tempfile
import threading
import time

try:
    from . import paths
except ImportError:
    import paths

KEEP = 7 * 86400
MAX_AGE = 6.5 * 86400
FUTURE = 3600
LIMIT = 2000
UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', re.I | re.ASCII)
LOG = logging.getLogger(__name__)
CONFLICT = 409, {'error': 'This outbox operation ID already belongs to a different request.'}
RECEIPTS_FULL = 503, {'error': 'Tether holds too many recent offline changes. Try again later.',
                     'code': 'receipts-full'}
UNKNOWN_OUTCOME = 409, {'error': 'Tether cannot confirm that this item was saved. Check the backlog, then discard this row.',
                        'code': 'unknown-outcome'}
EXPIRED = 409, {'error': 'This change is too old to send safely. Check whether it was saved, then discard this row.',
                'code': 'expired'}
CLOCK_AHEAD = 409, {'error': 'The clock on this device is ahead of Tether. Correct the clock, then try again.',
                   'code': 'clock-ahead'}
DISCARDED = 409, {'error': 'This change was discarded.', 'code': 'discarded'}
BACKLOG_ADD = '/mobile/api/projects/backlog-add'
DISCARD_PATH = '/mobile/api/outbox/discard'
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
    created: float

    def matches(self, entry):
        # Old receipts lack these fields. Honor them until they expire.
        return entry.get('path', self.path) == self.path and entry.get('sha256', self.sha256) == self.sha256

    def entry(self, body, status, now):
        return {'at': now, 'body': body, 'path': self.path, 'sha256': self.sha256, 'status': status}

    def reply(self, entry):
        if is_discard(entry):
            return DISCARDED if entry['path'] == self.path else CONFLICT
        return (entry['status'], entry['body']) if self.matches(entry) else CONFLICT

    def age_refusal(self, now):
        # A receipt starts at now >= created - FUTURE and lives KEEP, through created + MAX_AGE.
        if self.created < now - MAX_AGE:
            return EXPIRED
        if self.created > now + FUTURE:
            return CLOCK_AHEAD


def _finite(value):
    return type(value) in (int, float) and -sys.float_info.max <= value <= sys.float_info.max


def is_discard(entry):
    return (entry.get('status'), entry.get('body')) == DISCARDED and _finite(entry.get('until'))


def is_live(entry, now):
    return entry['until'] >= now if is_discard(entry) else entry['at'] >= now - KEEP


def valid_record(key, entry, *, legacy=False):
    return (UUID.fullmatch(key) and isinstance(entry, dict) and _finite(entry.get('at'))
            and isinstance(entry.get('body'), dict) and (legacy or isinstance(entry.get('path'), str)
                 and (is_discard(entry) or isinstance(entry.get('sha256'), str))))


def _success(entry):
    status = entry.get('status')
    return type(status) is int and 200 <= status < 300


def receipts(data, now):
    if not isinstance(data, dict):
        return {}
    return {key: entry for key, entry in data.items()
            if valid_record(key, entry) and (_success(entry) or is_discard(entry)) and is_live(entry, now)}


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
        sync_directory(path)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temp)


def sync_directory(path):
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def known_reply(op, records, now, other):
    record = _load(paths.CACHE / 'outbox.json', now).get(op.key)
    if record is not None:
        return op.reply(record)
    if other is not None:
        return CONFLICT
    if op.key in records:
        return op.reply(records[op.key])


def header_created(headers):
    try:
        created = json.loads(headers.get('X-Tether-Op-Created', ''))
    except (TypeError, ValueError, RecursionError):
        return None
    return created if _finite(created) else None


def apply(handler, request, work):
    """Serialize by operation ID across both routes, including receipt lookup and work.

    Two server processes do not share this lock.
    """
    headers = getattr(handler, 'headers', {})
    key = headers.get('X-Tether-Op')
    if key is None:
        return work(None)
    if not UUID.fullmatch(key):
        return 400, {'error': 'Invalid outbox operation ID.'}
    created = header_created(headers)
    if created is None:
        return 400, {'error': 'Invalid outbox creation time.'}
    route = handler.path.split('?', 1)[0]
    try:
        payload = json.dumps(request, sort_keys=True, separators=(',', ':')).encode('utf-8')
        op = Operation(key.lower(), route, hashlib.sha256(payload).hexdigest(), created)
        with _locked(op.key):
            return work(op)
    except (OSError, ValueError, TypeError) as exc:
        LOG.warning('Could not use the outbox operation log (%s).', type(exc).__name__)
        return 500, {'error': 'Cannot save the outbox operation.'}


def discard_record(key, path, created, now, records, file, save_records, other):
    """Answer under the ID and store locks, then fence this ID for its entire acceptance window."""
    legacy = _load(paths.CACHE / 'outbox.json', now).get(key)
    other_record, other_file = other
    known = tuple(record for record in (records.get(key), other_record, legacy) if record is not None)
    if any(_success(record) for record in known):
        return 200, {'outcome': 'applied'}
    if any((record.get('status'), record.get('body')) == UNKNOWN_OUTCOME for record in known):
        return 200, {'outcome': 'unknown'}
    for record, store in ((records.get(key), file), (other_record, other_file)):
        if record is not None and is_discard(record):
            # A previous save may have stopped after replace and before the directory sync.
            sync_directory(store)
            return 200, {'outcome': 'discarded'}
    if len(records) >= LIMIT:
        return RECEIPTS_FULL
    status, body = DISCARDED
    records[key] = {'path': path, 'at': now, 'until': max(now, created) + MAX_AGE + FUTURE,
                    'status': status, 'body': body}
    save_records(records)
    return 200, {'outcome': 'discarded'}


def discard(handler, body):
    import backlog
    import reminders
    from projects import ProjectError

    key, path, created = (body.get(field) for field in ('op', 'path', 'created'))
    if not isinstance(key, str) or not UUID.fullmatch(key) or not _finite(created):
        handler.respond(400, {'error': 'Invalid outbox operation ID or creation time.'})
        return
    key = key.lower()
    tag = handler.headers.get('X-Tether-Op')
    if tag is not None and (tag.lower() != key or header_created(handler.headers) != created):
        handler.respond(400, {'error': 'The outbox headers do not match the discard request.'})
        return
    route = '/mobile/api/' + path if isinstance(path, str) else ''
    if route == BACKLOG_ADD:
        work = backlog.discard_op
    elif route in (f'{reminders.PREFIX}/{action}' for action in reminders.ACTIONS):
        work = reminders.discard_op
    else:
        handler.respond(400, {'error': 'This action cannot be discarded from the outbox.'})
        return
    try:
        with _locked(key):
            result = work(key, route, created)
    except (OSError, ValueError, TypeError, ProjectError) as exc:
        LOG.warning('Could not discard an outbox operation (%s).', type(exc).__name__)
        result = 500, {'error': 'Cannot discard the outbox operation.'}
    handler.respond(*result)

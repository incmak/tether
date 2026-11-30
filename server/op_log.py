"""Serialize outbox writes and recover backlog adds from their reserved IDs."""
from contextlib import suppress
from dataclasses import dataclass
import fcntl
import hashlib
import json
import logging
import os
import re
import tempfile
import time

try:
    from . import paths
except ImportError:
    import paths

KEEP = 7 * 86400
LIMIT = 2000
UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', re.I | re.ASCII)
LOG = logging.getLogger(__name__)
# A write can succeed even if the receipt cannot reach disk. Keep those receipts until the log recovers.
_unrecorded = {}
CONFLICT = 409, {'error': 'This outbox operation ID already belongs to a different request.'}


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

    def entry(self, body, status=None):
        entry = {'at': time.time(), 'body': body, 'path': self.path, 'sha256': self.sha256}
        if status is not None:
            entry['status'] = status
        return entry

    def reply(self, entry):
        return (entry['status'], entry['body']) if self.matches(entry) else CONFLICT


def _valid(key, entry, *, log=False):
    if (not UUID.fullmatch(key) or not isinstance(entry, dict) or type(entry.get('at')) not in (int, float)
            or not entry['at'] < float('inf') or not isinstance(entry.get('body'), dict)):
        return False
    identity = isinstance(entry.get('path'), str) and isinstance(entry.get('sha256'), str)
    status = entry.get('status')
    if type(status) is int and 200 <= status < 300:
        return log or identity
    body = entry['body']
    return (log and identity and 'status' not in entry and entry['path'] == '/mobile/api/projects/backlog-add'
            and isinstance(body.get('line'), str) and isinstance(body.get('ref'), str)
            and re.fullmatch(r'B[0-9]+', body['ref']))


def receipts(data, now):
    if not isinstance(data, dict):
        return {}
    return {key: entry for key, entry in data.items() if _valid(key, entry) and entry['at'] >= now - KEEP}


def limited(data, *, reserve=None):
    if len(data) <= LIMIT:
        return data
    keys = sorted((key for key in data if key != reserve), key=lambda key: data[key]['at'])
    if reserve is not None:
        keys.append(reserve)
    return {key: data[key] for key in keys[-LIMIT:]}


def _load(path, now):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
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
        if not _valid(key, entry, log=True):
            invalid += 1
        elif entry['at'] >= now - KEEP:
            records[key] = entry
    if invalid:
        LOG.warning('Ignoring %d invalid outbox operation log records.', invalid)
    return records


def _save(path, data):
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


def _record(path, data, pending):
    if pending:
        kept = limited(data)
        try:
            _save(path, kept)
        except (OSError, ValueError, TypeError) as exc:
            LOG.warning('Could not record an applied outbox operation (%s).', type(exc).__name__)
            _unrecorded[path] = {key: pending[key] for key in kept if key in pending}
            return
    _unrecorded.pop(path, None)


def respond(handler, request, work, *, lookup=None, has_id=None):
    """Reminders save their own receipt. Backlog work must reserve an ID before it writes."""
    key = getattr(handler, 'headers', {}).get('X-Tether-Op')
    if key is None:
        handler.respond(*work(None, None))
        return
    if not UUID.fullmatch(key):
        handler.respond(400, {'error': 'Invalid outbox operation ID.'})
        return
    route = handler.path.split('?', 1)[0]
    result = 500, {'error': 'Cannot save the outbox operation.'}
    try:
        payload = json.dumps(request, sort_keys=True, separators=(',', ':')).encode('utf-8')
        op = Operation(key.lower(), route, hashlib.sha256(payload).hexdigest())
        paths.CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (paths.CACHE / 'outbox.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            now = time.time()
            path = paths.CACHE / 'outbox.json'
            data = _load(path, now)
            pending = {key: entry for key, entry in _unrecorded.get(path, {}).items() if entry['at'] >= now - KEEP}
            data.update(pending)
            record = data.get(op.key)
            if record and not op.matches(record):
                result = CONFLICT
            elif record and 'status' in record:
                result = op.reply(record)
            elif record and has_id(record['body']['ref']):
                result = 200, record['body']
                data[op.key] = pending[op.key] = op.entry(result[1], result[0])
            elif lookup is not None and (receipt := lookup(op.key, now)) is not None:
                result = op.reply(receipt)
            else:
                def reserve(body):
                    data[op.key] = op.entry(body)
                    # Let failure stop the write. After an exit, only this ID can confirm it.
                    _save(path, limited(data, reserve=op.key))

                result = work(op, reserve if has_id is not None else None)
                status, body = result
                if has_id is not None and 200 <= status < 300:
                    data[op.key] = pending[op.key] = op.entry(body, status)
            _record(path, data, pending)
    except (OSError, ValueError, TypeError) as exc:
        LOG.warning('Could not use the outbox operation log (%s).', type(exc).__name__)
    handler.respond(*result)

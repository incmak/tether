"""Remember successful outbox writes before answering the client."""
from contextlib import suppress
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


def client_created(value, now):
    if type(value) in (int, float) and now - KEEP <= value <= now + 60:
        return value
    return None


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
        if (not isinstance(entry, dict) or type(entry.get('at')) not in (int, float)
                or type(entry.get('status')) is not int or not 200 <= entry['status'] < 300
                or not isinstance(entry.get('body'), dict)):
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
        keys = sorted(data, key=lambda key: data[key]['at'])[-LIMIT:]
        try:
            _save(path, {key: data[key] for key in keys})
        except (OSError, ValueError, TypeError) as exc:
            LOG.warning('Could not record an applied outbox operation (%s).', type(exc).__name__)
            _unrecorded[path] = {key: pending[key] for key in keys if key in pending}
            return
    _unrecorded.pop(path, None)


def respond(handler, request, work):
    """Call only for the outbox routes, after the usual request checks."""
    op = getattr(handler, 'headers', {}).get('X-Tether-Op')
    if op is None:
        handler.respond(*work(False))
        return
    if not UUID.fullmatch(op):
        handler.respond(400, {'error': 'Invalid outbox operation ID.'})
        return
    op = op.lower()
    route = handler.path.split('?', 1)[0]
    result = 500, {'error': 'Cannot save the outbox operation.'}
    try:
        payload = json.dumps(request, sort_keys=True, separators=(',', ':')).encode('utf-8')
        digest = hashlib.sha256(payload).hexdigest()
        paths.CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (paths.CACHE / 'outbox.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            now = time.time()
            path = paths.CACHE / 'outbox.json'
            data = _load(path, now)
            pending = {key: entry for key, entry in _unrecorded.get(path, {}).items() if entry['at'] >= now - KEEP}
            data.update(pending)
            record = data.get(op)
            if record is not None:
                # Old receipts lack these fields. Honor them until they expire to avoid applying a replay again.
                if record.get('path', route) != route or record.get('sha256', digest) != digest:
                    result = 409, {'error': 'This outbox operation ID already belongs to a different request.'}
                else:
                    result = record['status'], record['body']
            else:
                result = work(True)
                status, body = result
                # An unsuccessful write must be able to succeed on the next try.
                if 200 <= status < 300:
                    data[op] = pending[op] = {
                        'at': time.time(), 'status': status, 'body': body, 'path': route, 'sha256': digest,
                    }
            _record(path, data, pending)
    except (OSError, ValueError, TypeError) as exc:
        LOG.warning('Could not use the outbox operation log (%s).', type(exc).__name__)
    handler.respond(*result)

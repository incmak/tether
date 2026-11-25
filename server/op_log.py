"""Remember successful outbox writes before answering the client."""
from contextlib import suppress
import fcntl
import json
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


def client_created(value, now):
    if type(value) in (int, float) and now - KEEP <= value <= now + 60:
        return value
    return None


def _load(path, now):
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    return {key: entry for key, entry in data.items() if entry['at'] >= now - KEEP}


def _save(path, data):
    fd, temp = tempfile.mkstemp(prefix='.outbox-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(data, stream)
        os.replace(temp, path)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temp)


def respond(handler, work):
    """Call only for the outbox routes, after the usual request checks."""
    op = getattr(handler, 'headers', {}).get('X-Tether-Op')
    if op is None:
        handler.respond(*work(False))
        return
    if not UUID.fullmatch(op):
        handler.respond(400, {'error': 'Invalid outbox operation ID.'})
        return
    op = op.lower()
    try:
        paths.CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (paths.CACHE / 'outbox.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            now = time.time()
            path = paths.CACHE / 'outbox.json'
            data = _load(path, now)
            if op in data:
                status, body = data[op]['status'], data[op]['body']
            else:
                status, body = work(True)
                # An unsuccessful write must be able to succeed on the next try.
                if 200 <= status < 300:
                    data[op] = {'at': time.time(), 'status': status, 'body': body}
                    keys = sorted(data, key=lambda key: data[key]['at'])[-LIMIT:]
                    _save(path, {key: data[key] for key in keys})
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        status, body = 500, {'error': 'Cannot save the outbox operation.'}
    handler.respond(status, body)

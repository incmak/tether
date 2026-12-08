"""Proxy Friday signaling without importing the optional voice dependencies."""
from http.client import HTTPException
import json
import os
import sys
import urllib.error
import urllib.request

import paths

URL = os.environ.get('TETHER_FRIDAY_URL', 'http://127.0.0.1:7686').rstrip('/')
OFFER = '/mobile/api/live/offer'
AGENT = '/mobile/api/live/agent'
LIMIT = 64 * 1024
STORES_TIMEOUT = 0.5
STORE_WORDS = {'notes': 'notes', 'tether': 'Tether data', 'config': 'settings', 'cache': 'cache'}
_last_stores_line = None


def handles(path):
    return path.split('?', 1)[0] in (OFFER, AGENT)


def _request(method, path, body=None, timeout=15):
    request = urllib.request.Request(URL + path, data=body, method=method,
                                     headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read())
        except (OSError, ValueError, HTTPException):
            raise RuntimeError('Friday is not running.') from exc
    except (OSError, ValueError, HTTPException) as exc:
        raise RuntimeError('Friday is not running.') from exc


def call_started():
    try:
        status, body = _request('GET', '/call-started', timeout=1)
    except RuntimeError:
        return None
    started = body.get('started') if status == 200 and isinstance(body, dict) else None
    return started if type(started) in (int, float) and 0 < started < float('inf') else None


def compare(ours, theirs):
    if not isinstance(theirs, dict) or any(not isinstance(theirs.get(name), str) for name in ours):
        return 'unchecked', []
    names = sorted(name for name in ours if ours[name] != theirs[name])
    return ('split' if names else 'same'), names


def check_stores():
    global _last_stores_line
    ours = paths.shared_roots()
    status, names = 'unchecked', []
    try:
        code, body = _request('GET', '/stores', timeout=STORES_TIMEOUT)
    except RuntimeError as exc:
        cause = exc.__cause__
        if isinstance(cause, urllib.error.HTTPError):
            detail = f'status {cause.code}'
        elif isinstance(cause, TimeoutError) or isinstance(getattr(cause, 'reason', None), TimeoutError):
            detail = 'timeout'
        elif isinstance(cause, ValueError):
            detail = 'malformed'
        else:
            detail = 'worker down'
    else:
        if code != 200:
            detail = f'status {code}'
        else:
            theirs = body.get('stores') if isinstance(body, dict) else None
            status, names = compare(ours, theirs)
            detail = 'malformed'
    message = f'Friday stores: {status}'
    if status == 'split':
        details = ', '.join(f'({name}): server {ours[name]}, worker {theirs[name]}' for name in names)
        message += ' ' + details.replace('\r', r'\r').replace('\n', r'\n')
    elif status == 'unchecked':
        message += f' ({detail})'
    # Log each change of the whole line, so a new split folder or a new reason is in the journal too.
    if message != _last_stores_line:
        _last_stores_line = message
        print(message, file=sys.stderr, flush=True)
    return status, names


def _split_error(names):
    words = ', '.join(STORE_WORDS[name] for name in names)
    return (f'Friday is off: Friday and Tether use different folders for {words}. '
            'Set the same path settings for both services, then restart them.')


def get(handler):
    if handler.path.split('?', 1)[0] != AGENT:
        handler.respond(404, {'error': 'Not found'})
        return
    try:
        status, body = _request('GET', '/health', timeout=1)
    except RuntimeError:
        status, body = 503, None
    if status != 200 or not isinstance(body, dict) or body.get('ok') is not True:
        handler.respond(200, {'ok': False})
        return
    stores, names = check_stores()
    if stores == 'split':
        handler.respond(200, {'ok': False, 'stores': stores, 'error': _split_error(names)})
        return
    health = {name: body[name] for name in ('ok', 'llm', 'stt', 'tts') if name in body}
    handler.respond(200, {**health, 'stores': stores})


def _offer(handler, method):
    if handler.path.split('?', 1)[0] != OFFER:
        handler.respond(404, {'error': 'Not found'})
        return
    try:
        size = int(handler.headers.get('Content-Length', '0'))
        if not 0 < size <= LIMIT:
            handler.close_connection = True
            handler.respond(413, {'error': 'Invalid request size.'})
            return
        if handler.headers.get('Content-Type', '').split(';', 1)[0].strip().lower() != 'application/json':
            handler.close_connection = True
            handler.respond(415, {'error': 'Send JSON.'})
            return
        raw = handler.rfile.read(size)
        if len(raw) != size or not isinstance(json.loads(raw), dict):
            raise ValueError('Invalid request.')
        if method == 'POST':
            stores, names = check_stores()
            if stores == 'split':
                handler.respond(409, {'error': _split_error(names)})
                return
        status, body = _request(method, '/offer', raw)
        handler.respond(status, body)
    except (ValueError, UnicodeError):
        handler.respond(400, {'error': 'Invalid request.'})
    except RuntimeError as exc:
        handler.respond(503, {'error': str(exc)})


def post(handler):
    _offer(handler, 'POST')


def patch(handler):
    _offer(handler, 'PATCH')

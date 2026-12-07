"""Authenticated outbound client for BriskBot's call API."""
from http.client import HTTPException
import json
import os
from pathlib import Path
import tempfile
import threading
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from call_audio import MAX_RECORDING
import paths
from urgent_call import CallRefused

CONFIG_FILE = paths.CONFIG / 'briskbot-calls.json'
TOKEN_FILE = paths.CONFIG / 'briskbot-call-token'
HTTP_TIMEOUT = 10
MAX_RESPONSE = 1024 * 1024
TONE_KEYS = {f'tone{digit}': digit for digit in '0123456789'} | {'star': '*', 'pound': '#'}
_lock = threading.Lock()


class BotError(Exception):
    """A BriskBot failure with no response body or credentials."""
    def __init__(self, status=None):
        self.status = status if type(status) is int and 100 <= status <= 599 else None


def https_url(url, *, origin=False):
    try:
        parts = urlsplit(url)
        valid = (parts.scheme == 'https' and parts.hostname and parts.username is None
                 and parts.password is None and parts.port != 0 and not parts.fragment
                 and not any(c.isspace() or ord(c) < 32 for c in url))
        if valid and (not origin or (parts.path in ('', '/') and not parts.query)):
            return f'https://{parts.netloc}' if origin else url
    except (AttributeError, TypeError, ValueError):
        pass
    raise BotError()


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _valid_token(token):
    return bool(token) and all(33 <= ord(char) <= 126 for char in token)


def _read_token(filename):
    if not filename:
        return 'missing', ''
    try:
        token = Path(filename).expanduser().read_text(encoding='ascii').strip()
        if _valid_token(token):
            return 'ok', token
    except FileNotFoundError:
        return 'missing', ''
    except (OSError, ValueError, RuntimeError):
        pass
    return 'invalid', ''


def _read_config():
    url, address = '', 'invalid'
    try:
        CONFIG_FILE.lstat()  # A broken Tether file still overrides the environment.
    except FileNotFoundError:
        source = 'env'
        raw_url = os.environ.get('BRISKBOT_URL')
        filename = os.environ.get('BRISKBOT_POST_TOKEN_FILE')
        if not raw_url:
            address = 'missing'
        if not raw_url and not filename:
            source = None
    except OSError:
        source, raw_url, filename = 'tether', None, TOKEN_FILE
    else:
        source, filename = 'tether', TOKEN_FILE
        try:
            raw_url = json.loads(CONFIG_FILE.read_text(encoding='utf-8'))['url']
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            raw_url = None
    try:
        url = https_url(raw_url, origin=True)
        address = 'ok'
    except BotError:
        pass
    token_state, token = _read_token(filename)
    return dict(source=source, url=url, address=address, token=token_state), token


def _config():
    with _lock:
        state, token = _read_config()
    if state['address'] != 'ok' or state['token'] != 'ok':
        raise CallRefused('BriskBot calls not configured')
    return state['url'], token


def setup_state():
    with _lock:
        return _read_config()[0]


def _write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f'.{path.name}-', delete=False) as out:
        temp = Path(out.name)
        try:
            os.fchmod(out.fileno(), 0o600)
            out.write(data)
            out.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def connect(url, token):
    try:
        origin = https_url(url, origin=True)
    except BotError:
        raise ValueError('Enter an HTTPS address for BriskBot.') from None
    if not isinstance(token, str):
        raise ValueError('Paste the posting token.')
    token = token.strip()
    if len(token) > 4096 or (token and not _valid_token(token)):
        raise ValueError('Enter a valid posting token.')
    with _lock:
        _, saved_token = _read_token(TOKEN_FILE)
        if not token:
            if not saved_token:
                raise ValueError('Paste the posting token.')
            token = saved_token
        CONFIG_FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _write(TOKEN_FILE, token.encode('ascii'))
        try:
            _write(CONFIG_FILE, json.dumps({'url': origin}).encode('utf-8'))
        except OSError:
            # Keep the previous address paired with its previous token if saving the address fails.
            if saved_token:
                _write(TOKEN_FILE, saved_token.encode('ascii'))
            else:
                TOKEN_FILE.unlink(missing_ok=True)
            raise
    return origin


def disconnect():
    with _lock:
        TOKEN_FILE.unlink(missing_ok=True)
        CONFIG_FILE.unlink(missing_ok=True)


def available():
    try:
        _config()
    except CallRefused:
        return False
    return True


class BriskBot:
    def __init__(self):
        self.opener = build_opener(ProxyHandler({}), NoRedirect)

    def fetch(self, url, token, method='GET', data=None, kind=None, timeout=HTTP_TIMEOUT, limit=MAX_RESPONSE):
        headers = {'Authorization': f'Bearer {token}'}
        if kind:
            headers['Content-Type'] = kind
        try:
            with self.opener.open(Request(url, data=data, headers=headers, method=method), timeout=timeout) as response:
                body = response.read(limit + 1)
            if len(body) <= limit:
                return body
        except HTTPError as exc:
            exc.close()
            raise BotError(exc.code) from None
        except (OSError, ValueError, HTTPException):
            pass
        raise BotError()

    def request(self, action, call_id=None, *, payload=None, after=None, timeout=HTTP_TIMEOUT):
        origin, token = _config()
        url = origin + '/agent/call' + (f'/{action}' if action != 'create' else '')
        params = {} if call_id is None else {'id': call_id}
        if after is not None:
            params['after'] = after
        if params:
            url += '?' + urlencode(params)
        kind = None
        if isinstance(payload, dict):
            payload, kind = json.dumps(payload).encode(), 'application/json'
        elif payload is not None:
            kind = 'audio/wav'
        body = self.fetch(url, token, 'GET' if action == 'events' else 'POST', payload, kind, timeout)
        if action == 'hangup':
            return None
        try:
            result = json.loads(body)
            if isinstance(result, dict):
                return result
        except (ValueError, RecursionError):
            pass
        raise BotError()

    def create(self):
        try:
            call_id = self.request('create').get('id')
            if isinstance(call_id, str) and call_id and len(call_id) <= 256 and call_id.isascii() and call_id.isprintable():
                return call_id
            raise BotError()
        except BotError as exc:
            reason = f'BriskBot HTTP {exc.status}' if exc.status else 'BriskBot call failed'
            raise CallRefused(reason) from None

    def recording(self, event, *, timeout=HTTP_TIMEOUT):
        token = event.get('recordingAccessToken')
        if not isinstance(token, str) or not token or not all(33 <= ord(char) <= 126 for char in token):
            raise BotError()
        return self.fetch(https_url(event.get('recordingLocation')), token, timeout=timeout, limit=MAX_RECORDING)

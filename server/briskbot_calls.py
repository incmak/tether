"""Authenticated outbound client for BriskBot's call API."""
from http.client import HTTPException
import json
import os
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from call_audio import MAX_RECORDING
from urgent_call import CallRefused

HTTP_TIMEOUT = 10
MAX_RESPONSE = 1024 * 1024
TONE_KEYS = {f'tone{digit}': digit for digit in '0123456789'} | {'star': '*', 'pound': '#'}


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


def _config():
    url, filename = os.environ.get('BRISKBOT_URL'), os.environ.get('BRISKBOT_POST_TOKEN_FILE')
    if not url or not filename:
        raise CallRefused('BriskBot calls not configured')
    try:
        url = https_url(url, origin=True)
        token = Path(filename).expanduser().read_text(encoding='ascii').strip()
        if not token or not all(33 <= ord(char) <= 126 for char in token):
            raise ValueError
    except (OSError, ValueError, BotError, RuntimeError):
        raise CallRefused('BriskBot calls not configured') from None
    return url, token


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

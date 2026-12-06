"""Sign-in for new Antigravity panes. A running pane keeps its launch credential."""
import http.client
import json
import os
import re
import shutil
import stat
import threading
import uuid
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

import paths
import procinfo

PATH = '/mobile/api/antigravity-provider'
FILE = paths.CACHE / 'antigravity_provider.json'
KEY_FILE = paths.CONFIG / 'gemini-api-key'
CHOICES = ('google', 'gemini')
GEMINI_KEY = 'gemini-key'
BILLING = 'Gemini API key'
MISSING_KEY = 'The Gemini API key is missing. Save it in Plan usage › Antigravity, or choose Google sign-in.'
UNCHECKED = 'Saved, but Google could not check it now.'
REFUSED = 'Google did not accept this key. Check it in Google AI Studio.'
MODELS_URL = 'https://generativelanguage.googleapis.com/v1beta/models?pageSize=1'
_lock = threading.Lock()


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # The key header goes only to the models endpoint.


open_models = build_opener(_NoRedirect()).open


def _choice():
    try:
        data = json.loads(FILE.read_text())
        provider, checked = data.get('provider'), data.get('checked') is True
    except (OSError, ValueError, AttributeError):
        return 'google', False
    return (provider if provider in CHOICES else 'google'), checked


def _key_set():
    try:
        fd = os.open(KEY_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            return stat.S_ISREG(info.st_mode) and info.st_size > 0
        finally:
            os.close(fd)
    except OSError:
        return False


def _write(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.{uuid.uuid4().hex}.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _write_choice(provider, checked):
    _write(FILE, json.dumps({'provider': provider, 'checked': checked}).encode())


def agy_binary():
    """Return the executable found by the provider's install check."""
    binary = shutil.which('agy')
    if binary:
        return binary
    local = paths.HOME / '.local/bin/agy'
    return str(local) if local.is_file() and os.access(local, os.X_OK) else None


def _status():
    provider, checked = _choice()
    key_set = _key_set()
    return {'provider': provider, 'key_set': key_set, 'key_checked': key_set and checked,
            'agy_installed': agy_binary() is not None, 'hint': UNCHECKED if key_set and not checked else None}


def status():
    with _lock:
        return _status()


def _check_key(key):
    request = Request(MODELS_URL, headers={'x-goog-api-key': key})
    try:
        with open_models(request, timeout=10) as response:
            code = response.status
    except HTTPError as exc:
        code = exc.code
        exc.close()
    except (OSError, http.client.HTTPException):
        return False
    if code == 200:
        return True
    if code in (400, 401, 403):
        raise ValueError(REFUSED)
    return False  # 429, 5xx, a redirect or another answer does not say the key is wrong


def save_key(value):
    key = value.strip() if isinstance(value, str) else ''
    if not re.fullmatch(r'[!-~]{20,256}', key):
        raise ValueError('Enter a Gemini API key with 20–256 printable ASCII characters and no spaces.')
    checked = _check_key(key)
    with _lock:
        provider, was_checked = _choice()
        if KEY_FILE.is_symlink():
            raise OSError('The Gemini API key file is a symbolic link.')
        # Invalidate an old check before storing an unchecked replacement.
        if was_checked and not checked:
            _write_choice(provider, False)
        _write(KEY_FILE, key.encode('ascii'))
        if not was_checked:
            _write_choice(provider, checked)
        return _status()


def clear_key():
    with _lock:
        KEY_FILE.unlink(missing_ok=True)
        _write_choice('google', False)
        return _status()


def choose(provider):
    if provider not in CHOICES:
        raise ValueError('Choose Google sign-in or Gemini API key.')
    with _lock:
        key_set = _key_set()
        if provider == 'gemini' and not key_set:
            raise ValueError(MISSING_KEY)
        _, checked = _choice()
        _write_choice(provider, key_set and checked)
        return _status()


def launch(entry):
    with _lock:
        if _choice()[0] == 'google':
            return None
        if not _key_set():
            raise RuntimeError(MISSING_KEY)
        return GEMINI_KEY


def pane_credential(pid):
    """Use argv only. A hand-typed agy with a provider in settings.json alone is not detected."""
    try:
        args = [arg.decode(errors='replace') for arg in procinfo.argv(pid)][1:]
    except OSError:
        return None
    for index, arg in enumerate(args):
        if arg == '--':
            break
        if arg == '--settings' and index + 1 < len(args):
            value = args[index + 1]
        elif arg.startswith('--settings='):
            value = arg.split('=', 1)[1]
        else:
            continue
        try:
            settings = json.loads(value)
        except (ValueError, RecursionError):
            continue
        if isinstance(settings, dict) and settings.get('modelProvider') == 'gemini':
            return GEMINI_KEY
    return None


def post(handler, body):
    try:
        if not isinstance(body, dict):
            raise ValueError('Send a JSON object.')
        if body.keys() == {'provider'}:
            result = choose(body['provider'])
        elif body.keys() == {'key'}:
            result = save_key(body['key'])
        elif body.keys() == {'clear'} and body['clear'] is True:
            result = clear_key()
        else:
            raise ValueError('Send exactly one of provider, key or clear: true.')
    except ValueError as exc:
        handler.respond(400, {'error': str(exc)})
    except OSError:
        handler.respond(503, {'error': 'Could not update Antigravity sign-in on this server.'})
    else:
        handler.respond(200, result)
        import antigravity_models
        antigravity_models.warm()

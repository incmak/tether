"""Model lists scoped to the active Antigravity sign-in and executable."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time

import antigravity_provider
import paths


_FILE = 'antigravity_models.json'
_FRESH_SECONDS = 600
_RETRY_SECONDS = 60
_ROW = re.compile(r'([a-z0-9][a-z0-9.-]{0,79})\t([^\t\x00-\x1f]{1,80})')
_lock = threading.Lock()
_jobs = {}  # In insertion order, including the running job until it finishes.
_retry_at = {}
_failed = {}  # key -> short error message from the last failed refresh
_worker = None
_run = subprocess.run


def _key_bytes(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as key_file:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        return key_file.read() or None


_CURRENT = object()


def _source(credential=_CURRENT):
    """(identity, argv, key bytes or None). The Gemini list runs on a private copy of the key bytes that were
    hashed, so a key file replaced during the run cannot file one key's list under another key."""
    try:
        if credential is _CURRENT:
            credential = antigravity_provider.launch(None, guard=False)  # lists models; runs no paid turn
        binary = antigravity_provider.agy_binary()
        if binary is None:
            return None
        resolved = Path(binary).resolve(strict=True)
        info = resolved.stat()
        executable = sha256(os.fsencode(resolved) + f'\0{info.st_mtime_ns}\0{info.st_size}'.encode()).hexdigest()[:16]
        if credential == antigravity_provider.GEMINI_KEY:
            key = _key_bytes(antigravity_provider.KEY_FILE)
            script = Path(__file__).with_name('agy_gemini.sh')
            if not key:
                return None
            return f'gemini:{sha256(key).hexdigest()[:16]}:{executable}', ['sh', str(script), None, 'models'], key
        if credential == antigravity_provider.VERTEX:
            digest = antigravity_provider.vertex_identity()
            if not digest:
                return None
            return (f'vertex:{digest}:{executable}',
                    [sys.executable, '-I', str(antigravity_provider.VERTEX_LAUNCHER), 'models'], None)
        if credential is not None:
            return None
        token_file = paths.HOME / '.gemini/antigravity-cli/antigravity-oauth-token'
        token = json.loads(token_file.read_text(encoding='utf-8'))
        email = token.get('id_token_email') if isinstance(token, dict) else None
        if isinstance(email, str) and email.strip():
            digest = sha256(email.encode()).hexdigest()[:16]
            return f'google:{digest}:{executable}', [str(resolved), 'models'], None
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def identity(credential=_CURRENT):
    source = _source(credential)
    return source[0] if source else None


def _read():
    try:
        value = json.loads((paths.CACHE / _FILE).read_text(encoding='utf-8'))
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(value, dict):
        return {}
    return {key: record for key, record in value.items()
            if isinstance(record, dict) and type(record.get('at')) in (int, float)
            and 0 <= record['at'] < float('inf') and isinstance(record.get('models'), list)
            and 1 <= len(record['models']) <= 64
            and all(isinstance(row, dict) and isinstance(row.get('id'), str)
                    and isinstance(row.get('label'), str) for row in record['models'])}


def _write(cache):
    paths.CACHE.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temp = tempfile.mkstemp(prefix=f'.{_FILE}.', dir=paths.CACHE)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(cache, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, paths.CACHE / _FILE)
    finally:
        Path(temp).unlink(missing_ok=True)


def _parse(stdout):
    rows = []
    seen = set()
    for line in stdout.decode('utf-8').split('\n'):
        if not line:
            continue
        match = _ROW.fullmatch(line)
        if not match or len(rows) == 64 or match[1] in seen:
            return []
        model, label = match.groups()
        seen.add(model)
        rows.append({'id': model, 'label': label})
    return rows


def _run_models(argv, secret):
    if secret is None:
        return _run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=20, cwd=paths.HOME)
    folder = tempfile.mkdtemp(prefix='agy-models-')  # mode 0700
    copy = Path(folder) / 'key'
    try:
        fd = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(secret)
        argv = [str(copy) if part is None else part for part in argv]
        return _run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=20, cwd=paths.HOME)
    finally:
        copy.unlink(missing_ok=True)
        os.rmdir(folder)


def _refresh(key, job):
    argv, secret = job
    # The key names its own sign-in, so a list for a sign-in that is not the current one still publishes.
    credential = {'vertex': antigravity_provider.VERTEX, 'gemini': antigravity_provider.GEMINI_KEY,
                  'google': None}.get(key.split(':', 1)[0], _CURRENT)
    # A queued job can outlive a sign-in change. Check again before publishing its output.
    if identity(credential) != key:
        return None
    try:
        result = _run_models(argv, secret)
        if result.returncode != 0:
            return f'agy models exited with code {result.returncode}.'
        rows = _parse(result.stdout)
        if not rows:
            return 'agy models returned no readable models.'
        if identity(credential) != key:
            return None
        cache = _read()
        cache.pop(key, None)
        cache[key] = {'models': rows, 'at': time.time()}
        newest = sorted(cache, key=lambda item: cache[item]['at'])[-4:]
        _write({item: cache[item] for item in newest})
        return True
    except subprocess.TimeoutExpired:
        return 'agy models timed out.'
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        return str(exc) or 'Could not run agy models.'


def _work():
    global _worker
    while True:
        with _lock:
            if not _jobs:
                _worker = None
                return
            key = next(iter(_jobs))
            job = _jobs[key]
        success = False
        try:
            success = _refresh(key, job)
        finally:
            with _lock:
                del _jobs[key]
                if success is True:
                    _failed.pop(key, None)
                elif isinstance(success, str) or success is False:
                    _retry_at[key] = time.monotonic() + _RETRY_SECONDS
                    _failed[key] = success if isinstance(success, str) else 'Could not read Antigravity models.'


def state_info(credential=_CURRENT):
    """(rows, loading, error) for one sign-in, read once. error is a short string when no cached models exist and
    the last refresh failed."""
    global _worker
    source = _source(credential)
    if source is None:
        return [], False, None
    key, argv, secret = source
    with _lock:
        cached = _read().get(key)
        if cached and time.time() - cached['at'] < _FRESH_SECONDS:
            return cached['models'], False, None
        now = time.monotonic()
        for expired in [item for item, at in _retry_at.items() if at <= now]:
            del _retry_at[expired]
        if key not in _jobs and key not in _retry_at:
            _failed.pop(key, None)
            _jobs[key] = argv, secret
            if _worker is None:
                _worker = threading.Thread(target=_work, name='antigravity-models', daemon=True)
                try:
                    _worker.start()
                except RuntimeError:
                    _worker = None
                    del _jobs[key]
                    _retry_at[key] = now + _RETRY_SECONDS
                    _failed[key] = 'Could not start the Antigravity model refresh.'
        if cached:
            return cached['models'], False, None
        return [], key in _jobs, None if key in _jobs else _failed.get(key)


def state(credential=_CURRENT):
    """(rows, loading) for one sign-in, read once: the current one, or the launch credential given
    (Google sign-in, Gemini API key or Vertex). Schedules a refresh when the list is missing or stale;
    never runs agy on the caller's thread."""
    rows, loading, _ = state_info(credential)
    return rows, loading


def recheck(credential='all'):
    """Clear backoff and schedule a fresh read of Antigravity models for one sign-in or all configured sign-ins."""
    targets = (None, antigravity_provider.GEMINI_KEY, antigravity_provider.VERTEX) if credential == 'all' else (credential,)
    sources = [source for item in targets if (source := _source(item)) is not None]
    if not sources:
        return
    with _lock:
        cache = _read()
        changed = False
        for key, _, _ in sources:
            _retry_at.pop(key, None)
            _failed.pop(key, None)
            if key in cache:
                cache[key] = dict(cache[key], at=0)
                changed = True
        if changed:
            try:
                _write(cache)
            except OSError:
                pass
    for item in targets:
        state_info(item)


def models(credential=_CURRENT):
    return state(credential)[0]


def loading():
    return state()[1]


def label_for(model_id):
    """Return the cached display label for a model ID across known sign-ins, or None."""
    if not isinstance(model_id, str) or not model_id:
        return None
    cache = _read()
    for record in sorted(cache.values(), key=lambda item: item['at'], reverse=True):
        for row in record['models']:
            if row['id'] == model_id and row['label']:
                return row['label']
    return None


def warm():
    models()

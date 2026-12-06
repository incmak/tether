"""Model lists scoped to the active Antigravity sign-in and executable."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess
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
_worker = None
_run = subprocess.run


def _key_digest(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as key_file:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        key = key_file.read()
    return sha256(key).hexdigest()[:16] if key else None


def _source():
    try:
        credential = antigravity_provider.launch(None)
        binary = antigravity_provider.agy_binary()
        if binary is None:
            return None
        resolved = Path(binary).resolve(strict=True)
        info = resolved.stat()
        executable = sha256(os.fsencode(resolved) + f'\0{info.st_mtime_ns}\0{info.st_size}'.encode()).hexdigest()[:16]
        if credential == antigravity_provider.GEMINI_KEY:
            key_file = antigravity_provider.KEY_FILE
            digest = _key_digest(key_file)
            script = Path(__file__).with_name('agy_gemini.sh')
            return (f'gemini:{digest}:{executable}', ['sh', str(script), str(key_file), 'models']) if digest else None
        token_file = paths.HOME / '.gemini/antigravity-cli/antigravity-oauth-token'
        token = json.loads(token_file.read_text(encoding='utf-8'))
        email = token.get('id_token_email') if isinstance(token, dict) else None
        if isinstance(email, str) and email.strip():
            digest = sha256(email.encode()).hexdigest()[:16]
            return f'google:{digest}:{executable}', [str(resolved), 'models']
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def identity():
    source = _source()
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


def _refresh(key, argv):
    # A queued job can outlive a sign-in change. Check again before publishing its output.
    if identity() != key:
        return None
    try:
        result = _run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=20, cwd=paths.HOME)
        rows = _parse(result.stdout) if result.returncode == 0 else []
        if not rows:
            return False
        if identity() != key:
            return None
        cache = _read()
        cache.pop(key, None)
        cache[key] = {'models': rows, 'at': time.time()}
        newest = sorted(cache, key=lambda item: cache[item]['at'])[-4:]
        _write({item: cache[item] for item in newest})
        return True
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return False


def _work():
    global _worker
    while True:
        with _lock:
            if not _jobs:
                _worker = None
                return
            key = next(iter(_jobs))
            argv = _jobs[key]
        success = False
        try:
            success = _refresh(key, argv)
        finally:
            with _lock:
                del _jobs[key]
                if success is False:
                    _retry_at[key] = time.monotonic() + _RETRY_SECONDS


def models():
    """Read the current list and schedule a refresh when it is missing or stale."""
    global _worker
    source = _source()
    if source is None:
        return []
    key, argv = source
    with _lock:
        cached = _read().get(key)
        if cached and time.time() - cached['at'] < _FRESH_SECONDS:
            return cached['models']
        now = time.monotonic()
        for expired in [item for item, at in _retry_at.items() if at <= now]:
            del _retry_at[expired]
        if key not in _jobs and key not in _retry_at:
            _jobs[key] = argv
            if _worker is None:
                _worker = threading.Thread(target=_work, name='antigravity-models', daemon=True)
                try:
                    _worker.start()
                except RuntimeError:
                    _worker = None
                    del _jobs[key]
                    _retry_at[key] = now + _RETRY_SECONDS
        return cached['models'] if cached else []


def loading():
    key = identity()
    with _lock:
        return key in _jobs and key not in _read()


def warm():
    models()

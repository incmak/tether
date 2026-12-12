"""The Codex model catalog of the installed Codex (B1322).

Codex writes CODEX_HOME/models_cache.json, and every running Codex process rewrites it with the catalog that the
server sends to its own version. An old Codex tab that still runs a pre-update binary can so replace the list of the
installed Codex: on 2026-12-12 a 0.170.0 tab removed gpt-6.3-astra from the list that 0.177.3 offers.

rows() returns the catalog of the Codex that Tether launches (`codex` on PATH):
  1. models_cache.json, when its client_version equals the installed version. No subprocess.
  2. Else the installed binary's `codex debug models`. Tether keeps the last good answer in paths.CACHE, keyed by the
     Codex home and the version, and runs it again after TTL seconds (RETRY seconds after a failure).
  3. Else (no Codex, unknown version, or no good answer yet) models_cache.json as it is.
Tether never writes models_cache.json or config.toml. `codex debug models` can refresh models_cache.json itself.
TETHER_CODEX_BIN names the Codex executable; the unit test environment points it at a missing file.
"""
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time

import paths

STATE = 'codex-models.json'
VERSION_TTL = 10 * 60
TTL = 60 * 60
RETRY = 5 * 60
VERSION_TIMEOUT = 5
RUN_TIMEOUT = 20
WAIT = 5  # a caller waits this long for a refresh, then gets the fallback list
VERSION = re.compile(r'\b(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)\b')
KEEP = ('slug', 'display_name', 'visibility', 'priority', 'additional_speed_tiers')
_LOCK = threading.Lock()
_RUNNING = {}  # key -> threading.Event, one refresh per Codex home and version in this process


def home(codex_home=None):
    return Path(codex_home or os.environ.get('CODEX_HOME') or paths.CODEX)


def executable():
    found = os.environ.get('TETHER_CODEX_BIN') or shutil.which('codex')
    return found if found and os.access(found, os.X_OK) else None


def _run(command, timeout, env=None):
    """stdout of command, or None. A timeout kills the process group: `codex` is a Node launcher, and a native child
    that outlives it keeps the pipe open."""
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, env=env, start_new_session=True)
    except OSError:
        return None
    try:
        out, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
        process.communicate()
        return None
    return out.decode('utf-8', 'replace') if process.returncode == 0 else None


def _read_state():
    try:
        value = json.loads((paths.CACHE / STATE).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write_state(update):
    """Merge update into the state file. A lost race between two processes costs one more run, not a wrong list."""
    try:
        state = _read_state()
        state.update(update)
        paths.CACHE.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temp = tempfile.mkstemp(prefix='.codex-models.', dir=paths.CACHE)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump(state, stream)
                stream.write('\n')
            os.replace(temp, paths.CACHE / STATE)
        finally:
            Path(temp).unlink(missing_ok=True)
    except OSError:
        pass


def _binary_key(binary):
    """The link and its target: an npm update replaces both, and the version is read again when either changes."""
    try:
        link, target = os.lstat(binary), os.stat(binary)
    except OSError:
        return None
    return [os.path.realpath(binary), link.st_ino, link.st_mtime_ns, target.st_ino, target.st_mtime_ns,
            target.st_size]


def installed_version(now=None):
    """The version of the Codex on PATH, or None. Read again when the binary changes or after VERSION_TTL."""
    now = time.time() if now is None else now
    binary = executable()
    key = binary and _binary_key(binary)
    if not key:
        return None
    known = _read_state().get('binary')
    if (isinstance(known, dict) and known.get('key') == key and isinstance(known.get('version'), str)
            and isinstance(known.get('checked'), (int, float)) and 0 <= now - known['checked'] < VERSION_TTL):
        return known['version']
    match = VERSION.search(_run([binary, '--version'], VERSION_TIMEOUT) or '')
    if not match:
        return None
    _write_state({'binary': {'key': key, 'version': match[1], 'checked': now}})
    return match[1]


def _cache(codex_home):
    """(rows, client_version) from models_cache.json. Both shapes Codex has written: {"models": [...]} and [...]."""
    try:
        data = json.loads((codex_home / 'models_cache.json').read_text(encoding='utf-8', errors='replace'))
    except (OSError, ValueError, RecursionError):
        return [], None
    if isinstance(data, list):
        return data, None
    if not isinstance(data, dict):
        return [], None
    rows = data.get('models')
    return (rows if isinstance(rows, list) else []), data.get('client_version')


def _slim(row):
    out = {key: row[key] for key in KEEP if key in row}
    levels = row.get('supported_reasoning_levels')
    if isinstance(levels, list):
        out['supported_reasoning_levels'] = [{'effort': level['effort']} for level in levels
                                             if isinstance(level, dict) and isinstance(level.get('effort'), str)]
    return out


def _parse(output):
    try:
        data = json.loads(output or '')
    except (ValueError, RecursionError):
        return None
    rows = data.get('models') if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return None
    rows = [_slim(row) for row in rows if isinstance(row, dict) and isinstance(row.get('slug'), str)]
    return rows or None


def _store(key, codex_home, entry):
    catalogs = _read_state().get('catalogs')
    catalogs = {name: value for name, value in (catalogs if isinstance(catalogs, dict) else {}).items()
                if not name.startswith(str(codex_home) + '\n')}  # keep one version per Codex home
    catalogs[key] = entry
    _write_state({'catalogs': catalogs})


def _refresh(key, binary, codex_home, now, done):
    try:
        old = _entry(key) or {}
        # Mark the attempt first: a short-lived hook process that exits before the run ends then costs one wait per
        # RETRY, not one per prompt.
        _store(key, codex_home, {'checked': now, 'ok': False, 'models': old.get('models')})
        rows = _parse(_run([binary, 'debug', 'models'], RUN_TIMEOUT, env=dict(os.environ, CODEX_HOME=str(codex_home))))
        _store(key, codex_home, {'checked': now, 'ok': rows is not None,
                                 'models': rows if rows is not None else old.get('models')})
    finally:
        with _LOCK:
            _RUNNING.pop(key, None)
        done.set()


def rows(codex_home=None, *, wait=WAIT, now=None):
    """The raw model rows of the installed Codex, in Codex's order. Callers filter hidden models themselves."""
    now = time.time() if now is None else now
    codex_home = home(codex_home)
    cached, client = _cache(codex_home)
    version = installed_version(now)
    if version is None or client == version:
        return cached
    key = f'{codex_home}\n{version}'
    binary = executable()
    with _LOCK:
        done = _RUNNING.get(key)  # a run of this process is under way: wait for it, not for its attempt mark
        if done is None:
            entry = _entry(key)
            if entry and 0 <= now - entry.get('checked', 0) < (TTL if entry.get('ok') else RETRY):
                return entry.get('models') or cached
            if binary:
                done = _RUNNING[key] = threading.Event()
                threading.Thread(target=_refresh, args=(key, binary, codex_home, now, done), daemon=True,
                                 name='codex-models').start()
    if done is not None:
        done.wait(wait)
    return (_entry(key) or {}).get('models') or cached


def _entry(key):
    catalogs = _read_state().get('catalogs')
    entry = catalogs.get(key) if isinstance(catalogs, dict) else None
    if not isinstance(entry, dict) or not isinstance(entry.get('checked', 0), (int, float)):
        return None
    if entry.get('models') is not None and not isinstance(entry['models'], list):
        entry['models'] = None
    return entry

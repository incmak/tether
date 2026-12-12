"""The Codex model catalog of the installed Codex (B1322).

Codex writes CODEX_HOME/models_cache.json, and every running Codex process rewrites it with the catalog that the
server sends to its own version. An old Codex tab that still runs a pre-update binary can so replace the list of the
installed Codex: on 2026-12-12 a 0.170.0 tab removed gpt-6.3-astra from the list that 0.177.3 offers.

rows() returns the catalog of the Codex that Tether launches (`codex` on PATH):
  1. models_cache.json, when its client_version equals the installed version. No subprocess.
  2. Else the last good answer of the installed binary's `codex debug models`. Tether keeps it in paths.CACHE, keyed
     by the Codex home and the version.
  3. Else (no Codex, unknown version, or no good answer yet) models_cache.json as it is.

Only the server process runs Codex (serve() makes it the owner). It owns the threads that run `codex --version` and
`codex debug models`, one run per binary or catalog at a time, and it reaps them. It runs them again after VERSION_TTL
and TTL seconds, RETRY seconds after a failure. A stale answer for the same version is returned at once while the
refresh runs; a caller waits at most `wait` seconds in total only when no answer exists yet.
Other processes (the prompt hooks, the agent CLIs) never start Codex: they read the stored answers and the cache.
Tether never writes models_cache.json or config.toml. `codex debug models` can refresh models_cache.json itself.
TETHER_CODEX_BIN names the Codex executable; the unit test environment points it at a missing file.
"""
import contextlib
import copy
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time

import file_lock
import paths

STATE = 'codex-models.json'
LOCK = '.codex-models.writer.lock'
VERSION_TTL = 10 * 60
TTL = 60 * 60
RETRY = 5 * 60
VERSION_TIMEOUT = 5
RUN_TIMEOUT = 20
WAIT = 5  # a caller waits at most this long in total for answers it has never had, then gets the fallback list
VERSION = re.compile(r'\b(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)\b')
OWNER = False  # set by serve(): only the long-lived server process starts Codex
_LOCK = threading.Lock()
_RUNNING = {}  # job name -> threading.Event, one run per binary or catalog in this process
_STATE_LOCK = threading.Lock()
_MEMORY = None  # the state when the last save failed (an unwritable CACHE); None when the file is current


def serve():
    """Make this process the owner and warm the catalog of the default Codex home without waiting."""
    global OWNER
    OWNER = True
    threading.Thread(target=rows, kwargs={'wait': VERSION_TIMEOUT + RUN_TIMEOUT + 5}, name='codex-models-warm',
                     daemon=True).start()


def _now():
    return time.time()


def home(codex_home=None):
    return Path(codex_home or os.environ.get('CODEX_HOME') or paths.CODEX)


def executable():
    found = os.environ.get('TETHER_CODEX_BIN') or shutil.which('codex')
    return found if found and os.access(found, os.X_OK) else None


def _run(command, timeout, env=None):
    """stdout of command, or None. A timeout kills the process group: `codex` is a Node launcher, and a native child
    that outlives it keeps the pipe open. After the kill Tether closes its end of the pipe and reaps the direct child
    only, so a descendant that left the group and holds the pipe cannot keep the caller waiting."""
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
        process.stdout.close()
        process.wait()
        return None
    return out.decode('utf-8', 'replace') if process.returncode == 0 else None


def _time(value):
    """A stored timestamp as a float, or None for anything else (a bool, a string, an int too large for a float)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:
        return None
    return value if math.isfinite(value) else None


def _fresh(checked, ttl):
    checked = _time(checked)
    return checked is not None and 0 <= _now() - checked < ttl


def _load():
    if _MEMORY is not None:
        return copy.deepcopy(_MEMORY)
    try:
        value = json.loads((paths.CACHE / STATE).read_text(encoding='utf-8'))
    except (OSError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _update(change):
    """Run change(state) and save the state, under a lock across threads and processes. When the save fails, this
    process keeps the new state in memory, so an unwritable CACHE costs no extra runs."""
    global _MEMORY
    with _STATE_LOCK, contextlib.ExitStack() as stack:
        try:
            paths.CACHE.mkdir(parents=True, exist_ok=True, mode=0o700)
            stack.enter_context(file_lock.exclusive(paths.CACHE / LOCK, legacy=False))
            locked = True
        except OSError:
            locked = False
        state = _load()
        change(state)
        try:
            if not locked:
                raise OSError('no lock')
            fd, temp = tempfile.mkstemp(prefix='.codex-models.', dir=paths.CACHE)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                    json.dump(state, stream)
                    stream.write('\n')
                os.replace(temp, paths.CACHE / STATE)
            finally:
                Path(temp).unlink(missing_ok=True)
            _MEMORY = None
        except OSError:
            _MEMORY = state


def _once(name, target, *args):
    """Start target(*args) in a thread unless a run of the same name is under way. Returns the Event of the run."""
    with _LOCK:
        done = _RUNNING.get(name)
        if done is not None:
            return done
        done = _RUNNING[name] = threading.Event()

    def run():
        try:
            target(*args)
        finally:
            with _LOCK:
                _RUNNING.pop(name, None)
            done.set()
    try:
        threading.Thread(target=run, name='codex-models', daemon=True).start()
    except RuntimeError:  # no thread left: a later caller tries again
        with _LOCK:
            _RUNNING.pop(name, None)
        done.set()
    return done


def _remaining(deadline):
    return max(0.0, deadline - time.monotonic())


def _binary_key(binary):
    """The link and its target: an npm update replaces both, and the version is read again when either changes."""
    try:
        link, target = os.lstat(binary), os.stat(binary)
    except OSError:
        return None
    return [os.path.realpath(binary), link.st_ino, link.st_mtime_ns, target.st_ino, target.st_mtime_ns,
            target.st_size]


def _known(key):
    """The stored version record of this binary, or None."""
    known = _load().get('binary')
    if (not isinstance(known, dict) or known.get('key') != key or _time(known.get('checked')) is None
            or not (known.get('version') is None or isinstance(known.get('version'), str))):
        return None
    return known


def _probe(binary, key):
    match = VERSION.search(_run([binary, '--version'], VERSION_TIMEOUT) or '')

    def change(state):
        old = state.get('binary')
        old = old.get('version') if isinstance(old, dict) and old.get('key') == key else None
        # A failed probe of an unchanged binary keeps the version it had and waits RETRY before the next probe.
        state['binary'] = {'key': key, 'version': match[1] if match else (old if isinstance(old, str) else None),
                           'checked': _now(), 'ok': bool(match)}
    _update(change)


def installed_version(deadline=None):
    """The version of the Codex on PATH, or None. The owner reads it again when the binary changes, after VERSION_TTL,
    or RETRY seconds after a failed read; a known version of the same binary is returned while that runs."""
    deadline = time.monotonic() + WAIT if deadline is None else deadline
    binary = executable()
    key = binary and _binary_key(binary)
    if not key:
        return None
    known = _known(key)
    if OWNER and not (known and _fresh(known['checked'], VERSION_TTL if known.get('ok', True) else RETRY)):
        done = _once(f'version\n{key}', _probe, binary, key)
        if not (known and known.get('version')):
            done.wait(_remaining(deadline))
            known = _known(key)
    return known.get('version') if known else None


def _clean(row):
    """The fields that callers read, each of its expected type, or None for a row without a str slug."""
    if not isinstance(row, dict) or not isinstance(row.get('slug'), str):
        return None
    out = {'slug': row['slug']}
    for name in ('display_name', 'visibility'):
        if isinstance(row.get(name), str):
            out[name] = row[name]
    if _time(row.get('priority')) is not None:
        out['priority'] = row['priority']
    tiers = row.get('additional_speed_tiers')
    if isinstance(tiers, list):
        out['additional_speed_tiers'] = [tier for tier in tiers if isinstance(tier, str)]
    levels = row.get('supported_reasoning_levels')
    if isinstance(levels, list):
        out['supported_reasoning_levels'] = [{'effort': level['effort']} for level in levels
                                             if isinstance(level, dict) and isinstance(level.get('effort'), str)]
    return out


def _catalog(rows):
    """A list of clean rows, or None when rows is not a catalog. An empty list is a catalog; a non-empty list with no
    usable row is not (a format Tether cannot read)."""
    if not isinstance(rows, list):
        return None
    clean = [row for row in map(_clean, rows) if row is not None]
    return clean if clean or not rows else None


def _cache(codex_home):
    """(rows or None, client_version) from models_cache.json. Both shapes Codex has written: {"models": [...]}
    and [...]. None: no file, or no catalog in it."""
    try:
        data = json.loads((codex_home / 'models_cache.json').read_text(encoding='utf-8', errors='replace'))
    except (OSError, ValueError, RecursionError):
        return None, None
    if isinstance(data, list):
        return _catalog(data), None
    if not isinstance(data, dict):
        return None, None
    return _catalog(data.get('models')), data.get('client_version')


def _parse(output):
    try:
        data = json.loads(output or '')
    except (ValueError, RecursionError):
        return None
    return _catalog(data.get('models')) if isinstance(data, dict) else None


def _entry(key):
    """The stored answer for key: {'checked': float, 'ok': bool, 'models': list or None}, or None."""
    catalogs = _load().get('catalogs')
    entry = catalogs.get(key) if isinstance(catalogs, dict) else None
    if not isinstance(entry, dict) or _time(entry.get('checked')) is None:
        return None
    return {'checked': entry['checked'], 'ok': entry.get('ok') is True, 'models': _catalog(entry.get('models'))}


def _refresh(key, binary, codex_home):
    models = _parse(_run([binary, 'debug', 'models'], RUN_TIMEOUT, env=dict(os.environ, CODEX_HOME=str(codex_home))))

    def change(state):
        catalogs = state.get('catalogs')
        catalogs = catalogs if isinstance(catalogs, dict) else {}
        old = catalogs.get(key)
        old = _catalog(old.get('models')) if isinstance(old, dict) else None
        catalogs = {name: value for name, value in catalogs.items()
                    if not name.startswith(str(codex_home) + '\n')}  # keep one version per Codex home
        # The completion time: a slow failure waits the full RETRY.
        catalogs[key] = {'checked': _now(), 'ok': models is not None, 'models': models if models is not None else old}
        state['catalogs'] = catalogs
    _update(change)


def rows(codex_home=None, *, wait=WAIT):
    """The model rows of the installed Codex, in Codex's order, each with the fields callers read. Callers filter
    hidden models themselves."""
    deadline = time.monotonic() + wait
    codex_home = home(codex_home)
    cached, client = _cache(codex_home)
    fallback = cached if cached is not None else []
    version = installed_version(deadline)
    if version is None:
        return fallback
    if client == version and cached is not None:
        return cached
    key = f'{codex_home}\n{version}'
    entry = _entry(key)
    models = entry['models'] if entry else None
    binary = executable()
    if OWNER and binary and not (entry and _fresh(entry['checked'], TTL if entry['ok'] else RETRY)):
        done = _once(key, _refresh, key, binary, codex_home)
        if models is None:
            done.wait(_remaining(deadline))
            entry = _entry(key)
            models = entry['models'] if entry else None
    return models if models is not None else fallback

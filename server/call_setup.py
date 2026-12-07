"""Inspect and start the local urgent call speech worker."""
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading

import paths

UNIT = 'tether-call.service'
MARKER = '# Written by Tether (call_setup.py). Tether rewrites this file.'
REPO = Path(__file__).resolve().parent.parent
ACTIVE = ('active', 'activating')
UNIT_STATES = (*ACTIVE, 'inactive', 'failed', 'deactivating', 'reloading', 'maintenance', 'refreshing', 'unknown')
NO_FRIDAY = 'Install Friday first: see Live mode workers in the README.'
MANUAL = 'Start server/call_worker.py yourself: see Urgent calls in the README.'
START_ERROR = 'systemd could not start the speech worker. Check: journalctl --user -u tether-call -n 30'
_lock = threading.Lock()


def _python():
    return paths.HOME / '.local/share/tether/friday-venv/bin/python'


def run(argv):
    return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors='replace', timeout=10)


def _unit_state(*scope):
    try:
        result = run(['systemctl', *scope, 'is-active', UNIT])
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    state = result.stdout.strip()
    return state if state in UNIT_STATES else None


def _port():
    port = int(os.environ.get('TETHER_CALL_WORKER_PORT') or '7688')
    if not 1 <= port <= 65535:
        raise ValueError('Invalid TETHER_CALL_WORKER_PORT.')
    return port


def _healthy():
    try:
        port = _port()
        http = HTTPConnection('127.0.0.1', port, timeout=2)
        try:
            http.request('GET', '/health')
            response = http.getresponse()
            if response.status == 200:
                body = json.loads(response.read(4096))
                return isinstance(body, dict) and body.get('ok') is True
        finally:
            http.close()
    except (OSError, ValueError, RecursionError, HTTPException):
        pass
    return False


def worker_state():
    healthy = _healthy()
    system = _unit_state()
    user = None if system in ACTIVE else _unit_state('--user')
    owner = 'system' if system in ACTIVE else 'user' if user in ACTIVE else None
    if healthy:
        return dict(state='running', owner=owner, note='The speech worker is ready.')
    if owner:
        return dict(state='starting', owner=owner, note='The speech worker is loading its models.')
    if user == 'failed':
        return dict(state='failed', owner=None, note=START_ERROR)
    try:
        if not _python().is_file():
            return dict(state='no_friday', owner=None, note=NO_FRIDAY)
    except (OSError, ValueError):
        pass
    if user is None:
        return dict(state='manual', owner=None, note=MANUAL)
    return dict(state='stopped', owner=None, note='The speech worker is stopped.')


def _unit_word(value):
    if any(char in value for char in '\\"\''):
        return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'
    return value


def _write_unit(unit, content):
    try:
        with unit.open('rb') as stream:
            owned = stream.readline(len(MARKER) + 2).rstrip(b'\r\n') == MARKER.encode()
    except FileNotFoundError:
        owned = not unit.is_symlink()
    except IsADirectoryError:
        owned = False
    if not owned:
        raise ValueError('A tether-call.service that Tether did not write exists. Start it with systemctl --user.')

    unit.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', dir=unit.parent, encoding='utf-8', delete=False) as stream:
        temp = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), 0o644)
            stream.write(content)
            stream.close()
            os.replace(temp, unit)
        finally:
            temp.unlink(missing_ok=True)


def start_worker():
    with _lock:
        state = worker_state()['state']
        if state in ('running', 'starting'):
            raise ValueError('The speech worker already runs.')
        if state == 'no_friday':
            raise ValueError(NO_FRIDAY)
        if state == 'manual':
            raise ValueError(MANUAL)

        base = Path.home() / '.local/share/tether'
        current = base / 'current'
        managed = REPO.parent == base / 'releases' and current.is_symlink() and current.resolve() == REPO
        repo, python = str(current if managed else REPO), str(_python())
        if any(not char.isprintable() or char in ' %' for char in repo + python):
            raise ValueError('The Tether and Friday paths cannot contain spaces, % or control characters.')
        config = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
        _write_unit(config / 'systemd/user' / UNIT, f'''{MARKER}
[Unit]
Description=Tether urgent call speech worker
After=network.target tether-llm.service

[Service]
Environment={_unit_word('TETHER_REPO=' + repo)}
Environment=TETHER_CALL_WORKER_PORT={_port()}
Environment=HF_HUB_OFFLINE=1
EnvironmentFile=-%h/.config/tether/friday.env
ExecStart={_unit_word(python)} {_unit_word(repo.replace('$', '$$') + '/server/call_worker.py')}
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
''')
        try:
            for args in (['daemon-reload'], ['enable', '--now', UNIT]):
                if run(['systemctl', '--user', *args]).returncode:
                    raise ValueError(START_ERROR)
        except (OSError, subprocess.SubprocessError):
            raise ValueError(START_ERROR) from None
        return worker_state()

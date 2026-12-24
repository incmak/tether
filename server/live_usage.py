"""Live Codex plan limits, read through Codex's own app-server (the protocol its IDE extensions use).

Tether reads no login token: Codex loads and renews its own sign-in. The live Claude check is in claude_probe.py."""
import json
import os
import re
import select
import subprocess
import threading
import time

import plan_usage
import saved_accounts

TIMEOUT = 15  # seconds for the whole app-server exchange
_cache = {}  # {'at', 'report', 'error', 'failures'}: the last attempt, and failed checks in a row
_lock = threading.Lock()


def codex_window(minutes, percent, resets_at, *, label):
    if type(percent) not in (int, float):
        return None
    if minutes is None:  # Older saved windows only carry their display label.
        duration = re.fullmatch(r'(\d+(?:\.\d+)?)([hd])', label)
        if duration:
            minutes = float(duration[1]) * (60 if duration[2] == 'h' else 1440)
    period = None
    if minutes == 10080:
        label, name, period = '7d', 'Weekly limit', 'weekly'
    elif minutes == 300:
        label, name, period = '5h', '5h limit', 'five_hour'
    elif type(minutes) in (int, float):
        label = f'{minutes / 60:g}h'
        name = f'{label} limit'
    else:
        name = f'{label.capitalize()} limit'
    return {'label': label, 'name': name, 'percent': percent, 'resets_at': plan_usage.epoch(resets_at),
            'period': period, 'headline': False, 'severity': None}


def codex_report(result, reported_at=None):
    limits = result.get('rateLimits') or {}
    windows = []
    for key in ('primary', 'secondary'):
        value = limits.get(key)
        if isinstance(value, dict):
            window = codex_window(value.get('windowDurationMins'), value.get('usedPercent'), value.get('resetsAt'), label=key)
            if window is not None:
                windows.append(window)
    return snapshot(windows, time.time() if reported_at is None else reported_at, 'live')


def snapshot(windows, reported_at, source):
    return {'windows': plan_usage.headline(windows), 'reported_at': reported_at, 'source': source,
            'session_limit': any(window['period'] == 'five_hour' for window in windows) if windows else None}


def ask_app_server(command=('codex', '-s', 'read-only', '-a', 'never', 'app-server'), timeout=TIMEOUT):
    """One JSON-RPC exchange: initialize, then account/rateLimits/read. Returns the result object."""
    process = subprocess.Popen(list(command), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               cwd=os.path.expanduser('~'))
    deadline = time.monotonic() + timeout
    unread = b''
    try:
        def send(message):
            process.stdin.write(json.dumps(message).encode() + b'\n')
            process.stdin.flush()

        def reply(wanted):
            # Read the pipe itself: select cannot see lines that a buffered reader already holds, and readline()
            # waits past the deadline for the rest of a line.
            nonlocal unread
            while True:
                while b'\n' in unread:
                    line, unread = unread.split(b'\n', 1)
                    message = json.loads(line)
                    if isinstance(message, dict) and message.get('id') == wanted:
                        if 'error' in message:
                            raise ValueError((message['error'] or {}).get('message') or 'Codex returned an error.')
                        return message.get('result') or {}
                left = deadline - time.monotonic()
                if left <= 0 or not select.select([process.stdout], [], [], left)[0]:
                    raise TimeoutError('Codex did not answer in time.')
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    raise OSError('Codex app-server stopped.')
                unread += chunk

        send({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'clientInfo': {'name': 'tether', 'version': '1'}}})
        reply(1)
        send({'jsonrpc': '2.0', 'method': 'initialized'})
        send({'jsonrpc': '2.0', 'id': 2, 'method': 'account/rateLimits/read'})
        return reply(2)
    finally:
        try:
            process.kill()
            process.wait(timeout=5)
        finally:
            process.stdin.close()
            process.stdout.close()


def check(max_age, now=None, ask=ask_app_server):
    """The live Codex report, at most max_age seconds old: {'report': {...}, 'error': str|None}."""
    with _lock:
        switched = saved_accounts.switched_at('codex')
        started_at = time.time() if now is None else now
        checked_at = _cache.get('at')
        if checked_at is not None and checked_at < switched:
            checked_at = None
        failures = _cache.get('failures', 0) if checked_at is not None else 0
        if checked_at is not None and started_at - checked_at < plan_usage.recheck_after(failures, max_age):
            return dict(_cache)
        report = plan_usage.latest('codex')
        if report is not None and started_at - report['reported_at'] < max_age:
            return {'at': report['reported_at'], 'report': report, 'error': None}
        entry = {'report': report, 'error': None}
        try:
            reply = ask()
            received_at = time.time() if now is None else now
            if switched == saved_accounts.switched_at('codex'):
                report = codex_report(reply, received_at)
                plan_usage.save('codex', report)
                entry['report'] = report
        except FileNotFoundError:
            entry['error'] = 'Codex is not installed on this computer.'
        except TimeoutError as exc:
            entry['error'] = str(exc)
        except (OSError, ValueError, TypeError) as exc:
            entry['error'] = 'The live Codex check failed: ' + (str(exc) or exc.__class__.__name__)[:200]
        entry['at'] = time.time() if now is None else now
        entry['failures'] = failures + 1 if entry['error'] else 0
        if entry['error']:
            plan_usage.log_failure('codex', entry['error'], entry['failures'], entry['at'] - started_at)
        if switched == saved_accounts.switched_at('codex'):
            _cache.update(entry)
        return dict(_cache)


def usage_status():
    """Last attempt time and error without waiting for a running check."""
    entry = dict(_cache)
    return entry.get('at', 0), entry.get('error')

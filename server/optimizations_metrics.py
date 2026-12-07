#!/usr/bin/env python3
"""Incremental transcript metrics for the Agent optimizations settings."""
from collections import Counter, defaultdict
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time

import file_lock
import paths
import tether_zone
from optimizations import ABOVE_HIGH, AGENTS, parse_time, read_json, write_json

RETENTION = 60
SERIES_DAYS = 28
USAGE_DAYS = 30
START_DELAY = 120
SCAN_INTERVAL = 3600
SCAN_TIMEOUT = 900
CACHE_VERSION = 1
CLAUDE_FIELDS = (b'"assistant"',)
CODEX_FIELDS = (b'"token_count"', b'"turn_context"', b'"mcp_tool_call_begin"', b'"mcp_tool_call_end"',
                b'"McpToolCall"')
CLAUDE_SERVER = re.compile(r'^mcp__([A-Za-z0-9_-]+?)__.+$')


def _cache(name):
    return paths.CACHE / f'optimizations-{name}'


def snapshot():
    """The small summary for HTTP and compilation. The per-file cache stays in the scanner."""
    return read_json(_cache('metrics.json'))


@contextmanager
def _file_lock(name, *, blocking=True):
    """A new lock file in CACHE (no older version): file_lock keeps sandboxed agents from holding it (B605)."""
    file = _cache(name)
    file.parent.mkdir(parents=True, exist_ok=True)
    stack = ExitStack()
    try:
        stack.enter_context(file_lock.exclusive(file, legacy=False, blocking=blocking))
    except BlockingIOError:
        yield False
        return
    with stack:
        yield True


def append_launch(row):
    """Runs in the launcher before exec: never wait for the lock. A busy log loses one line, never a tab start."""
    with _file_lock('launches.lock', blocking=False) as locked:
        if not locked:
            return
        fd = os.open(_cache('launches.jsonl'), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(json.dumps(row, separators=(',', ':')) + '\n')


def _records(file, fields=()):
    with file.open('rb') as handle:
        for line in handle:
            if fields and not any(field in line for field in fields):
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue  # a transcript may be midway through writing its last record
            if isinstance(row, dict):
                yield row


def _launches(first, now=None):
    try:
        for row in _records(_cache('launches.jsonl')):
            stamp = parse_time(row.get('at'))
            items = row.get('applied')
            if (stamp and first <= stamp and (now is None or stamp <= now) and row.get('agent') in AGENTS
                    and isinstance(items, list) and all(isinstance(item, str) for item in items)):
                yield row
    except FileNotFoundError:
        pass


def recent_launches(now):
    try:
        return list(_launches(now - timedelta(days=7), now))
    except OSError:
        return []


def _trim_launches(now):
    path = _cache('launches.jsonl')
    with _file_lock('launches.lock'):
        if not path.exists():
            return
        # Launchers can append after the scan's start time.
        rows = _launches(now - timedelta(days=RETENTION))
        fd, temp = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                for row in rows:
                    handle.write(json.dumps(row, separators=(',', ':')) + '\n')
            os.replace(temp, path)
        finally:
            Path(temp).unlink(missing_ok=True)


def _object(value):
    return value if isinstance(value, dict) else {}


def _tokens(value):
    return value if type(value) is int and value > 0 else 0


def _effort(value):
    return value if isinstance(value, str) and value else None


def _session(value, file):
    return value if isinstance(value, str) and value else file.stem


def _claude_partials(file, first, zone):
    days = {}
    seen_turns = set()
    seen_calls = set()
    for record in _records(file, CLAUDE_FIELDS):
        if record.get('type') != 'assistant':
            continue
        stamp = parse_time(record.get('timestamp'))
        if not stamp or (day := stamp.astimezone(zone).date().isoformat()) < first:
            continue
        message = _object(record.get('message'))
        usage = message.get('usage')
        turn = record.get('requestId') or message.get('id')
        if isinstance(usage, dict) and isinstance(turn, str) and turn and turn not in seen_turns:
            seen_turns.add(turn)
            context = sum(_tokens(usage.get(key)) for key in
                          ('input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens'))
            part = days.setdefault(day, {})
            part.setdefault('turns', []).append([turn, context, _tokens(usage.get('output_tokens')),
                                                  _effort(record.get('effort'))])
        content = message.get('content')
        session = _session(record.get('sessionId'), file)
        for value in content if isinstance(content, list) else ():
            tool = _object(value)
            name = tool.get('name')
            if tool.get('type') != 'tool_use' or not isinstance(name, str):
                continue
            match = CLAUDE_SERVER.match(name)
            if match:
                call = tool.get('id')
                call = call if isinstance(call, str) and call else None
                if call and call in seen_calls:
                    continue
                if call:
                    seen_calls.add(call)
                days.setdefault(day, {}).setdefault('calls', []).append([match[1], session, call])
    return days


def _codex_call(payload):
    event = payload.get('type')
    if event in ('mcp_tool_call_begin', 'mcp_tool_call_end'):
        server = _object(payload.get('invocation')).get('server') or payload.get('server')
        return server, payload.get('call_id')
    if event in ('item_started', 'item_completed'):
        item = _object(payload.get('item'))
        if item.get('type') == 'McpToolCall':
            return item.get('server'), item.get('id')
    return None, None


def _codex_partials(file, first, zone):
    days = {}
    seen_calls = set()
    for record in _records(file, CODEX_FIELDS):
        stamp = parse_time(record.get('timestamp'))
        if not stamp or (day := stamp.astimezone(zone).date().isoformat()) < first:
            continue
        payload = _object(record.get('payload'))
        if record.get('type') == 'turn_context':
            effort = _effort(payload.get('effort'))
            if effort:
                counts = days.setdefault(day, {}).setdefault('effort', Counter())
                counts[effort] += 1
        elif record.get('type') == 'event_msg':
            if payload.get('type') == 'token_count':
                usage = _object(_object(payload.get('info')).get('last_token_usage'))
                tokens = _tokens(usage.get('input_tokens'))
                if tokens:
                    part = days.setdefault(day, {})
                    part['turns'] = part.get('turns', 0) + 1
                    part['input_sum'] = part.get('input_sum', 0) + tokens
                    part['over_200k'] = part.get('over_200k', 0) + (tokens > 200000)
            else:
                server, call = _codex_call(payload)
                if isinstance(server, str) and server and isinstance(call, str) and call and call not in seen_calls:
                    seen_calls.add(call)
                    days.setdefault(day, {}).setdefault('calls', []).append([server, file.stem, call])
    return days


def _partials(root, previous, parser, first, zone):
    files = {}
    for file in sorted(root.rglob('*.jsonl')):
        key = str(file)
        try:
            stat = file.stat()
            old = previous.get(key, {})
            if old.get('mtime_ns') == stat.st_mtime_ns and old.get('size') == stat.st_size:
                days = {day: part for day, part in old['days'].items() if day >= first}
            else:
                days = parser(file, first, zone)
        except FileNotFoundError:
            continue  # the agent archived or removed a file after enumeration
        files[key] = dict(mtime_ns=stat.st_mtime_ns, size=stat.st_size, days=days)
    return files


def _totals(agent, files, today):
    first_usage = (today - timedelta(days=USAGE_DAYS - 1)).isoformat()
    last_day = today.isoformat()
    buckets = {}
    usage = Counter()
    sessions = defaultdict(set)
    seen_turns = set()
    seen_calls = set()
    for file in files.values():  # _partials inserts in sorted path order
        for day, part in file['days'].items():
            if day > last_day:
                continue
            row = buckets.setdefault(day, dict(turns=0, over_200k=0, effort=Counter()))
            if agent == 'claude':
                row.setdefault('context_sum', 0)
                row.setdefault('output_sum', 0)
                for turn, context, output, effort in part.get('turns', ()):
                    if turn in seen_turns:
                        continue
                    seen_turns.add(turn)
                    row['turns'] += 1
                    row['context_sum'] += context
                    row['output_sum'] += output
                    row['over_200k'] += context > 200000
                    if effort:
                        row['effort'][effort] += 1
            else:
                row['turns'] += part.get('turns', 0)
                row['input_sum'] = row.get('input_sum', 0) + part.get('input_sum', 0)
                row['over_200k'] += part.get('over_200k', 0)
                row['effort'].update(part.get('effort', {}))
            if day >= first_usage:
                for server, session, call in part.get('calls', ()):
                    key = call if agent == 'claude' else (session, call)
                    if call and key in seen_calls:
                        continue
                    if call:
                        seen_calls.add(key)
                    usage[server] += 1
                    sessions[server].add(session)
    return buckets, {server: dict(calls_30d=count, sessions_30d=len(sessions[server])) for server, count in usage.items()}


def _claude_inventory():
    from project_launch import GUARD

    try:
        result = subprocess.run(['claude', 'mcp', 'list'], stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=90, env={**os.environ, GUARD: '1'})
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if result.returncode:
        return None
    names = set()
    for line in result.stdout.splitlines():
        name, sep, endpoint = line.strip().partition(': ')
        if sep and name and endpoint:
            names.add(name)
    return sorted(names)


def _inventory(previous, now):
    from project_launch import _toml

    inventory = dict(_object(previous.get('inventory')))
    config = _toml(paths.codex_mcp_path())
    if config is not None:
        inventory['codex'] = sorted(_object(config.get('mcp_servers')))
    file = _cache('claude-inventory.json')
    claude = read_json(file)
    checked = parse_time(claude.get('checked_at'))
    if checked is None or now - checked >= timedelta(days=1):
        # Save the attempt before launching, also if the command times out or the scan is interrupted.
        claude['checked_at'] = now.isoformat()
        write_json(file, claude)
        names = _claude_inventory()
        if names is not None:
            claude['names'] = names
            write_json(file, claude)
    if isinstance(claude.get('names'), list):
        inventory['claude'] = claude['names']
    return inventory


def _scan(now):
    zone = tether_zone.zone()
    today = now.astimezone(zone).date()
    first = (today - timedelta(days=RETENTION - 1)).isoformat()
    cached = read_json(_cache('scan.json'))
    if cached.get('version') != CACHE_VERSION or cached.get('zone') != zone.key:
        cached = {}
    inventory = _inventory(snapshot(), now)
    files, days, usage = {}, {}, {}
    sources = (('claude', paths.CLAUDE / 'projects', _claude_partials),
               ('codex', paths.codex_mcp_path().parent / 'sessions', _codex_partials))
    for agent, root, parser in sources:
        files[agent] = _partials(root, cached.get('files', {}).get(agent, {}), parser, first, zone)
        days[agent], usage[agent] = _totals(agent, files[agent], today)
    _trim_launches(now)
    write_json(_cache('scan.json'), dict(version=CACHE_VERSION, zone=zone.key, files=files))
    write_json(_cache('metrics.json'), dict(scanned_at=now.isoformat(), scan_error=None, zone=zone.key, days=days,
                                          usage=usage, inventory=inventory))


def _record_error(message):
    write_json(_cache('metrics.json'), {**snapshot(), 'scan_error': message})


def scan(*, now=None):
    """Scan at most once at a time, including manual invocations. Keep the last successful summary on failure."""
    with _file_lock('scan.lock', blocking=False) as locked:
        if not locked:
            return False
        try:
            _scan(now or datetime.now(timezone.utc))
        except Exception as exc:
            _record_error(f'Optimization scan failed ({type(exc).__name__}).')
            raise
    return True


def _scan_subprocess():
    replace_error = True
    try:
        result = subprocess.run(['nice', '-n', '19', sys.executable, str(Path(__file__).resolve()), 'scan'],
                                stdin=subprocess.DEVNULL, timeout=SCAN_TIMEOUT, check=False)
        if result.returncode == 0:
            return
        message = f'Optimization scan exited with code {result.returncode}.'
        replace_error = False  # A scan that ran already saved the more specific error.
    except subprocess.TimeoutExpired:
        message = 'Optimization scan took longer than 15 minutes.'
    except OSError:
        message = 'Tether could not start the optimization scan.'
    try:
        with _file_lock('scan.lock', blocking=False) as locked:
            if locked and (replace_error or not snapshot().get('scan_error')):
                _record_error(message)
    except OSError:
        pass


def _watch():
    time.sleep(START_DELAY)
    while True:
        started = time.monotonic()
        _scan_subprocess()
        time.sleep(max(0, SCAN_INTERVAL - (time.monotonic() - started)))


def start():
    threading.Thread(target=_watch, name='optimizations-scan', daemon=True).start()


def _day_range(first, last):
    for offset in range((last - first).days + 1):
        yield first + timedelta(days=offset)


def _metric_sample(metric, part):
    if metric.endswith('-above-high'):
        efforts = part.get('effort', {})
        return 100 * sum(efforts.get(effort, 0) for effort in ABOVE_HIGH), sum(efforts.values())
    if metric.endswith('-over-200k'):
        return 100 * part.get('over_200k', 0), part.get('turns', 0)
    context = part.get('context_sum' if metric.startswith('claude-') else 'input_sum', 0)
    return context, part.get('turns', 0)


def _period(samples, first, last):
    total, count, days = 0, 0, 0
    first, last = first.isoformat(), last.isoformat()
    for day, (value, n) in samples.items():
        if first <= day <= last and n:
            days += 1
            total += value
            count += n
    value = total / count if count else None
    return days, count, value


def _metric_row(metric, days, stamp, now):
    today = now.date()
    samples = {day: _metric_sample(metric['id'], row) for day, row in days.items()}
    series = []
    for day in _day_range(today - timedelta(days=SERIES_DAYS - 1), today):
        label = day.isoformat()
        total, count = samples.get(label, (0, 0))
        series.append(dict(day=label, value=round(total / count, 1) if count else None, n=count))
    row = {**metric, 'status': 'no-baseline', 'series': series, 'baseline': None, 'current': None, 'change_pct': None}
    if not stamp or stamp > now:
        return row
    since = stamp.date()
    first = since - timedelta(days=7)
    last = since - timedelta(days=1)
    baseline_days, _, baseline = _period(samples, first, last)
    if baseline_days < 3:
        return row
    row['baseline'] = {'from': first.isoformat(), 'to': last.isoformat(), 'value': round(baseline, 1)}
    _, current_turns, current = _period(samples, since, today)
    first_full = since + timedelta(days=stamp.time() != datetime.min.time())
    if (today - first_full).days < 2 or current_turns < 200:
        row['status'] = 'collecting'
        return row
    row['status'] = 'ready'
    row['current'] = {'from': since.isoformat(), 'to': today.isoformat(), 'value': round(current, 1)}
    if baseline:
        row['change_pct'] = round((current - baseline) / baseline * 100, 1)
    return row


def metrics_for(optimization, state, *, summary=None, since=None, now=None):
    """Return the optimization's public metrics. Use the aggregate snapshot, never transcript files."""
    if not optimization['metrics']:
        return []
    zone = tether_zone.zone()
    if summary is None:
        from optimizations import _OPTIMIZATIONS, _since

        group, opt = _OPTIMIZATIONS[optimization['id']]
        since = _since(state, group, opt)
        summary = snapshot()
    now = (now or datetime.now(timezone.utc)).astimezone(zone)
    stamp = parse_time(since)
    if stamp:
        stamp = stamp.astimezone(zone)
    days = summary.get('days', {}) if summary.get('zone') in (None, zone.key) else {}
    return [_metric_row(metric, days.get(metric['id'].split('-')[0], {}), stamp, now)
            for metric in optimization['metrics']]


if __name__ == '__main__':
    if sys.argv[1:] != ['scan']:
        sys.exit('Usage: python3 optimizations_metrics.py scan')
    try:
        scan()
    except Exception as exc:
        sys.exit(f'Optimization scan failed ({type(exc).__name__}).')

"""Antigravity live conversation identity, history, and official usage data."""
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import threading
import time

from activity import merge as merge_activity, notice as notice_item, action as activity_action, group_actions
from antigravity_catalog import object_value
from antigravity_provider import BILLING, GEMINI_KEY
import paths
import procinfo

ROOT = paths.ANTIGRAVITY
CACHE = paths.CACHE / 'antigravity'
NOTICES_LOCK = threading.Lock()
BUSY_STATES = ('thinking', 'working', 'tool_use', 'running')


def current_report(entry, *, metrics=None):
    """Return the status report only if it belongs to this conversation and process."""
    try:
        thread = entry['thread']
        if metrics is None:
            metrics = json.loads((CACHE / (thread + '.json')).read_text())
        if not isinstance(metrics, dict) or metrics.get('conversation_id') != thread:
            return {}
        began = procinfo.start_ms(entry['process_start']) / 1000
        return metrics if metrics['reported_at'] >= began else {}
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return {}


def saved_notices(thread):
    try:
        return json.loads((CACHE / 'notices' / (thread + '.json')).read_text())
    except (OSError, ValueError):
        return []


def capture_notices(entry, screen):
    """Capture native quota warnings omitted from the exported transcript."""
    found = []
    lines = screen.splitlines()
    for index, line in enumerate(lines):
        if not re.match(r'^\s*⚠\s*Individual quota reached\b', line, re.I):
            continue
        parts = [line.strip()]
        for following in lines[index + 1:index + 13]:
            if not following.strip() or following.startswith(('>', '─', '●', '○')):
                break
            parts.append(following.strip())
        text = '\n'.join(parts)
        error = re.search(r'Error ID:\s*([\w-]+(?:\n[\da-fA-F-]+)*)', text)
        identity = error[1].replace('\n', '') if error else hashlib.sha256(re.sub(r'Resets.*', '', text, flags=re.S).encode()).hexdigest()
        step = re.search(r'-(\d+)$', identity) if error else None
        found.append({'id': 'notice:' + identity, 'role': 'assistant', 'kind': 'notice',
                      'text': text, 'time': datetime.now(timezone.utc).isoformat(),
                      'step_index': int(step[1]) if step else None})
    if not found:
        return
    with NOTICES_LOCK:
        notices = {notice['id']: notice for notice in saved_notices(entry['thread'])}
        changed = False
        for notice in found:
            previous = notices.get(notice['id'])
            if previous and previous['text'] == notice['text']:
                continue
            if previous:
                notice['time'] = previous['time']
            notices[notice['id']] = notice
            changed = True
        if changed:
            folder = CACHE / 'notices'
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            target = folder / (entry['thread'] + '.json')
            temporary = folder / (entry['thread'] + '.' + str(os.getpid()) + '.tmp')
            temporary.write_text(json.dumps(list(notices.values())))
            temporary.chmod(0o600)
            temporary.replace(target)


def owner_pid(pids):
    if not pids:
        return None
    pid_set = set(pids)
    for pid in pids:
        try:
            proc = Path(procinfo.ROOT)
            if procinfo.stat_exists(pid, proc):
                ppid = procinfo.parent(pid, proc)
                if ppid not in pid_set:
                    return pid
        except (OSError, IndexError, ValueError):
            continue
    return pids[0]


def locked_elsewhere(pids):
    """Conversations that another running agy already holds: a fresh agy in the same folder must not borrow them."""
    mine, held = {int(pid) for pid in pids}, set()
    proc = Path(procinfo.ROOT)
    for pid in procinfo.pids(proc):
        if pid in mine:
            continue
        try:
            if procinfo.comm(pid, proc) not in ('agy', 'exe'):
                continue
            for target in procinfo.resolved_fds(pid, proc):
                if target.parent == ROOT / 'presence' and target.suffix == '.lock':
                    held.add(target.stem)
        except OSError:
            continue
    return held


def pending_thread(pid, started):
    return f'pending-{pid}-{started}'


def live_entry(pids, cwd=None):
    for pid in pids:
        try:
            paths = list(procinfo.resolved_fds(pid, Path(procinfo.ROOT)))
            conversations = {path.stem for path in paths if path.parent == ROOT / 'presence' and path.suffix == '.lock'}
            if len(conversations) != 1:
                continue
            conversation = conversations.pop()
            if not re.fullmatch(r'[a-zA-Z0-9-]+', conversation):
                continue
            transcript = ROOT / 'brain' / conversation / '.system_generated/logs/transcript.jsonl'
            started = process_start(pid)
            return {'thread': conversation, 'transcript': str(transcript), 'owner_pid': pid,
                    'writable': True, 'process_start': started, 'pending_thread': pending_thread(pid, started)}
        except OSError:
            continue
    owner = owner_pid(pids)
    if cwd and owner:
        # Only a conversation reported since this process started can be its own: a fresh agy has none yet, and borrowing the
        # newest one in the same folder showed another conversation's chat and context.
        try:
            began = procinfo.start_ms(process_start(owner)) / 1000
        except (OSError, ValueError):
            began = 0
        candidates = []
        for path in CACHE.glob('*.json'):
            if path.name.endswith(('-bridge-status.json', '-restart-draft.json')):
                continue
            try:
                if path.stat().st_mtime < began:  # a report is written right after its reported_at, so an older file cannot qualify
                    continue
                data = json.loads(path.read_text())
                if data.get('cwd') == cwd and data.get('conversation_id') and data.get('reported_at', 0) >= began:
                    candidates.append(data)
            except (OSError, ValueError):
                continue
        if candidates:  # the /proc walk is only worth doing when there is something to borrow
            taken = locked_elsewhere(pids)
            candidates = [data for data in candidates if data['conversation_id'] not in taken]
        if candidates:
            latest = max(candidates, key=lambda c: c.get('reported_at', 0))
            conversation = latest['conversation_id']
            # agy has reported transcript paths under an older folder (~/.gemini/antigravity); use the one that exists
            transcript = next((str(path) for path in (ROOT / 'brain' / conversation / '.system_generated/logs/transcript.jsonl',
                                                      Path(latest.get('transcript_path') or '/nonexistent')) if path.is_file()),
                              latest.get('transcript_path') or str(ROOT / 'brain' / conversation / '.system_generated/logs/transcript.jsonl'))
            try:
                started = process_start(owner)
                return {'thread': conversation, 'transcript': str(transcript), 'owner_pid': owner,
                        'writable': True, 'process_start': started}
            except OSError:
                pass
    if owner:
        try:
            started = process_start(owner)
            pending = pending_thread(owner, started)
            return {'thread': pending, 'transcript': str(ROOT / 'brain' / pending / '.system_generated/logs/transcript.jsonl'),
                    'owner_pid': owner, 'process_start': started, 'writable': True, 'pending_conversation': True}
        except OSError:
            pass
    return {}



def _agy_tool_parts(call):
    args = call.get('args') if isinstance(call, dict) and isinstance(call.get('args'), dict) else {}

    def value(key):
        raw = args.get(key, '')
        if isinstance(raw, str) and raw.startswith('"') and raw.endswith('"'):
            try:
                decoded = json.loads(raw, strict=False)
            except json.JSONDecodeError:
                pass
            else:
                if isinstance(decoded, str):
                    return decoded.strip()
        return str(raw).strip().strip('"')

    name = call.get('name', 'tool') if isinstance(call, dict) else 'tool'
    command = value('CommandLine')
    first_line = command.split('\n', 1)[0] if command else None
    return name, first_line, value('toolAction') or value('toolSummary'), value('AbsolutePath') or value('Path')


def agy_tool_line(call):
    """A short description of one Antigravity tool call."""
    name, command, action, _ = _agy_tool_parts(call)
    return 'Ran ' + command if command is not None else action or name


def factory_state():
    steps = {}

    def messages():
        # Factory consumes the full tail before it reads messages.
        for position in sorted(steps):
            yield from steps[position]

    return {'steps': steps, 'messages': messages()}


def factory_consume(state, index, record):
    calls = record.get('tool_calls')
    if record.get('type') != 'PLANNER_RESPONSE' or not isinstance(calls, list):
        return
    step = record.get('step_index')
    # A numbered step is rewritten by its number; an unnumbered record is its own step at its row. Keep the two apart.
    key = (step, 0) if isinstance(step, int) else (index, 1)
    messages = []
    for call in calls:
        if not isinstance(call, dict):
            continue
        name, command, action, path = _agy_tool_parts(call)
        if not isinstance(name, str):
            continue
        messages.append({'tool': {'name': name or 'tool', 'title': command if command is not None else action or path,
                                  'started': record.get('created_at'), 'status': 'pending', 'is_error': False}})
    state['steps'][key] = messages


def bucket_for(model_name):
    name = (model_name or '').lower()
    return '3p' if any(word in name for word in ('claude', 'sonnet', 'opus')) else 'gemini' if 'gemini' in name else None


def window_active(label, model_name):
    """A bucket's generic windows (gemini-5h, gemini-weekly) apply to all its models; a model-named one (gemini-argon-wtu-weekly) only to that model."""
    bucket = bucket_for(model_name)
    if not bucket or not label.startswith(bucket + '-'):
        return False
    specific = [part for part in label[len(bucket) + 1:].split('-') if part not in ('5h', 'weekly', 'wtu', 'daily')]
    return all(part in (model_name or '').lower() for part in specific)


def account_quota():
    """Quota windows are account-wide, so the most recent report of any conversation stands in for one that has none."""
    def modified(path):
        try:
            return path.stat().st_mtime
        except OSError:
            return 0
    for path in sorted(CACHE.glob('*-*-*-*-*.json'), key=modified, reverse=True):  # newest report first: the first with a quota wins
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError, RecursionError):
            continue
        if quota := object_value(object_value(data).get('quota')):
            return {'quota': quota}
    return {}


USER_REQUEST = re.compile(r'\A<USER_REQUEST>(.*)</USER_REQUEST>(?:\s*<ADDITIONAL_METADATA>.*)?\s*\Z', re.DOTALL)


def user_request(content):
    content = content.strip()
    match = USER_REQUEST.fullmatch(content)
    return match[1].strip() if match else content


def input_key(text):
    return hashlib.sha256(text.strip().encode('utf-8', 'surrogatepass')).hexdigest()


def delivery_log(path, previous=None, *, after=None, since=None, key=None):
    """Read a stable export. A numbered step keeps its identity even when agy rewrites it."""
    from history import records

    def signature(info):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), 'rb') as log:
            info = os.fstat(log.fileno())
            if not stat.S_ISREG(info.st_mode):
                return None, None, False
            stamp = signature(info)
            if stamp == previous:
                return stamp, None, False
            latest, matches = -1, set()
            for _, record, complete, _ in records(log, 0, info.st_size):
                if not complete:
                    return None, None, False
                step = record.get('step_index') if isinstance(record, dict) else None
                if type(step) is not int:
                    continue
                latest = max(latest, step)
                if after is None or step <= after:
                    continue
                matches.discard(step)  # Only the latest revision can supply a receipt.
                content = record.get('content')
                if (record.get('type') == 'USER_INPUT' and record.get('source', 'USER_EXPLICIT') == 'USER_EXPLICIT'
                        and isinstance(content, str) and input_key(user_request(content)) == key
                        and fresh_input_time(record.get('created_at'), since)):
                    matches.add(step)
            if stamp == signature(os.stat(path)):
                return stamp, latest, len(matches) == 1
    except FileNotFoundError:
        return None, -1, False
    except (OSError, RecursionError):
        pass
    return None, None, False


def fresh_input_time(value, since):
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.tzinfo is not None and stamp.timestamp() >= since
    except (TypeError, ValueError, OverflowError, OSError):
        return False


def transcript_message(record, index, clean):
    """The chat text in one transcript step; repeated steps replace earlier text."""
    kind = record.get('type')
    if kind not in ('USER_INPUT', 'PLANNER_RESPONSE', 'AGENT_RESPONSE'):
        return None
    content = record.get('content', '')
    if not isinstance(content, str) or not content.strip():
        return None
    if kind == 'USER_INPUT':
        content = user_request(content)
        # Preserve the display for older exports that omit the request wrapper.
        if not record['content'].lstrip().startswith('<USER_REQUEST>'):
            content = content.split('<ADDITIONAL_METADATA>', 1)[0].strip()
    content = clean(content)
    if not content.strip():
        return None
    return {'id': str(record.get('step_index', index)), 'role': 'user' if kind == 'USER_INPUT' else 'assistant',
            'text': content, 'time': record.get('created_at')}


def snapshot(entry, clean, read_records, normalize_usage):
    steps = {}
    for index, record in read_records(entry['transcript']):
        if not isinstance(record, dict):
            continue
        kind = record.get('type')
        step = record.get('step_index')
        numbered = type(step) is int
        position = step if numbered else index
        identifier = str(step) if numbered else f'row-{index}'
        extras = []
        if kind == 'CHECKPOINT':
            extras.append(notice_item(f'{identifier}.c', record.get('created_at'), 'Context compacted.'))
        elif kind == 'ERROR_MESSAGE':
            text = str(record.get('content') or record.get('error') or '').strip()
            if text:
                extras.append(notice_item(f'{identifier}.e', record.get('created_at'), text))
        if kind == 'PLANNER_RESPONSE' and isinstance(record.get('tool_calls'), list):
            for number, call in enumerate(record['tool_calls']):
                extras.append(activity_action(f'{identifier}.t{number}', record.get('created_at'), agy_tool_line(call)))
        message = transcript_message(record, index, clean)
        if message:
            message['id'] = identifier
            if numbered and kind == 'USER_INPUT' and record.get('source', 'USER_EXPLICIT') == 'USER_EXPLICIT':
                message['agy_input'] = input_key(user_request(record['content']))
        step_key = (position, not numbered)
        if message or extras:
            steps[step_key] = (message, extras)
        else:
            steps.pop(step_key, None)

    timeline = [(position, message) for (position, _), (message, _) in steps.items() if message]
    next_position = max((position for position, _ in timeline), default=0) + 1
    for notice in saved_notices(entry['thread']):
        position = notice.get('step_index')
        timeline.append((position if position is not None else next_position, notice))
    timeline.extend((position, extra) for (position, _), (_, extras) in steps.items() for extra in extras)
    timeline.sort(key=lambda item: item[0])

    metrics = {}
    try:
        metrics = json.loads((CACHE / (entry['thread'] + '.json')).read_text())
    except (OSError, ValueError, RecursionError):
        pass
    metrics = object_value(metrics)
    busy = current_report(entry, metrics=metrics).get('agent_state') in BUSY_STATES
    usage = snapshot_usage(entry, metrics, normalize_usage)
    return {'messages': group_actions(merge_activity([message for _, message in timeline])), 'busy': busy, 'usage': usage,
            'thread': entry['thread'], 'agent': 'antigravity', 'session': entry['id'], 'writable': entry['writable'],
            'pending_thread': entry.get('pending_thread'), 'messaging_note': ''}


def finite_number(value):
    try:
        return value if type(value) in (int, float) and math.isfinite(value) else None
    except OverflowError:
        return None


def context_percent(value):
    try:
        return finite_number(float(value)) if isinstance(value, str) else finite_number(value)
    except ValueError:
        return None


def snapshot_usage(entry, metrics, normalize_usage):
    key_mode = entry.get('agy_credential') == GEMINI_KEY
    quotas = {} if key_mode else object_value(metrics.get('quota')) or object_value(account_quota().get('quota'))
    context = object_value(metrics.get('context_window'))
    windows = []
    model = object_value(metrics.get('model'))
    names = [model[field] for field in ('display_name', 'id') if isinstance(model.get(field), str) and model[field]]
    model_name = ' '.join(names)
    for name, quota in quotas.items():
        if not isinstance(quota, dict):
            continue
        reset = quota.get('reset_time')
        try:
            reset = datetime.fromisoformat(reset.replace('Z', '+00:00')).timestamp() if isinstance(reset, str) else finite_number(reset)
        except (ValueError, OverflowError, OSError):
            reset = None
        fraction = finite_number(quota.get('remaining_fraction'))
        period = 'weekly' if 'week' in name.lower() else 'five_hour' if any(s in name.lower() for s in ('5h', 'five-hour', 'five_hour')) else None
        windows.append({'label': name, 'percent': (1 - fraction) * 100 if fraction is not None and 0 <= fraction <= 1 else None,
                        'resets_at': reset, 'period': period, 'active': window_active(name, model_name)})
    usage = dict(normalize_usage({'percent': context_percent(context.get('used_percentage')),
                                  'tokens': finite_number(context.get('total_input_tokens')),
                                  'limit': finite_number(context.get('context_window_size'))},
                                 windows, finite_number(metrics.get('reported_at'))), model=next(iter(names), ''))
    if key_mode:
        usage['billing'] = BILLING
    return usage


def process_start(pid):
    return procinfo.start_ticks(pid)

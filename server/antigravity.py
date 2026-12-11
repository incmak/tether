"""Antigravity live conversation identity, history, and official usage data."""
from contextlib import closing, contextmanager, ExitStack
from datetime import datetime, timezone
from functools import cache
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time

from activity import merge as merge_activity, notice as notice_item, action as activity_action, group_actions
from antigravity_catalog import object_value
from antigravity_provider import CREDENTIAL_BILLING, VERTEX
import paths
import plan_usage
import procinfo

ROOT = paths.ANTIGRAVITY
_DEFAULT_CACHE = paths.CACHE / 'antigravity'
CACHE = _DEFAULT_CACHE
NOTICES_LOCK = threading.Lock()
BUSY_STATES = ('thinking', 'working', 'tool_use', 'running')


def _cache_dir():
    return CACHE if CACHE != _DEFAULT_CACHE else paths.CACHE / 'antigravity'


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


def _normalize_mode(value):
    if not isinstance(value, str):
        return None
    mode = value.strip().lower().replace('_', '-')
    if mode in ('', 'default'):
        return 'default'
    return mode if mode in ('auto', 'accept-edits', 'plan') else None


def active_mode(entry, *, metrics=None):
    """The live execution mode reported by Antigravity (cycle_mode), falling back to the explicit launch mode."""
    report = current_report(entry, metrics=metrics)
    if 'cycle_mode' in report:
        reported = _normalize_mode(report.get('cycle_mode'))
        if reported is not None:
            return reported
    return entry.get('agy_mode')


def saved_notices(thread):
    try:
        return json.loads((CACHE / 'notices' / (thread + '.json')).read_text())
    except (OSError, ValueError):
        return []


def _screen_notices(screen):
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
        found.append(('notice:' + identity, text, int(step[1]) if step else None))
    return found


def capture_notices(entry, screen, *, parse_screen=None):
    """Capture native quota warnings omitted from the exported transcript."""
    if entry.get('agy_credential') == VERTEX:
        return  # These warnings describe the consumer quota.
    found = parse_screen(_screen_notices, screen) if parse_screen else _screen_notices(screen)
    if not found:
        return
    found = [{'id': identifier, 'role': 'assistant', 'kind': 'notice',
              'text': text, 'time': datetime.now(timezone.utc).isoformat(), 'step_index': step}
             for identifier, text, step in found]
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


def _presence_root(path):
    root = path.parent.parent
    if (path.is_absolute() and path.suffix == '.lock' and path.parent.name == 'presence'
            and root.name == 'antigravity-cli' and root.parent.name == '.gemini'):
        return root
    return None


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
                if _presence_root(target) is not None:
                    held.add(target.stem)
        except OSError:
            continue
    return held


def pending_thread(pid, started):
    return f'pending-{pid}-{started}'


def live_entry(pids, cwd=None, root=None):
    scoped = root is not None
    root = Path(root) if root else ROOT
    for pid in pids:
        try:
            conversations = {(path.stem, found) for path in procinfo.resolved_fds(pid, Path(procinfo.ROOT))
                             if (found := _presence_root(path)) is not None}
            if len(conversations) != 1:
                continue
            conversation, found = conversations.pop()
            if not re.fullmatch(r'[a-zA-Z0-9-]+', conversation):
                continue
            transcript = found / 'brain' / conversation / '.system_generated/logs/transcript.jsonl'
            started = process_start(pid)
            return {'thread': conversation, 'transcript': str(transcript), 'owner_pid': pid, 'agy_root': str(found),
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
                conversation = data.get('conversation_id') if isinstance(data, dict) else None
                if (isinstance(conversation, str) and re.fullmatch(r'[a-zA-Z0-9-]+', conversation)
                        and data.get('cwd') == cwd and data.get('reported_at', 0) >= began):
                    transcript = root / 'brain' / conversation / '.system_generated/logs/transcript.jsonl'
                    reported = data.get('transcript_path') or ''
                    if scoped and not Path(reported).is_relative_to(root.parent):
                        reported = ''  # A global report cannot bind a pane in a different HOME.
                        if not transcript.is_file():
                            continue
                    # agy can report a legacy path under .gemini/antigravity. Prefer the current native export.
                    candidates.append((data.get('reported_at', 0), conversation,
                                       str(transcript) if transcript.is_file() or not reported else reported))
            except (OSError, TypeError, ValueError):
                continue
        if candidates:  # the /proc walk is only worth doing when there is something to borrow
            taken = locked_elsewhere(pids)
            candidates = [candidate for candidate in candidates if candidate[1] not in taken]
        if candidates:
            _, conversation, transcript = max(candidates, key=lambda candidate: candidate[0])
            try:
                started = process_start(owner)
                return {'thread': conversation, 'transcript': transcript, 'owner_pid': owner, 'agy_root': str(root),
                        'writable': True, 'process_start': started}
            except OSError:
                pass
    if owner:
        try:
            started = process_start(owner)
            pending = pending_thread(owner, started)
            return {'thread': pending, 'transcript': str(root / 'brain' / pending / '.system_generated/logs/transcript.jsonl'),
                    'agy_root': str(root),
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
    for path in sorted(_cache_dir().glob('*-*-*-*-*.json'), key=modified, reverse=True):  # newest report first: the first with a quota wins
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError, RecursionError):
            continue
        if quota := object_value(object_value(data).get('quota')):
            reported = finite_number(data.get('reported_at'))
            if reported is None:
                mtime = modified(path)
                reported = mtime if mtime > 0 else None
            return {'quota': quota, 'reported_at': reported}
    return {}


_GEMINI_PERIODS = {
    'weekly': ('7d', 'Weekly limit', 'weekly', 0),
    'week': ('7d', 'Weekly limit', 'weekly', 0),
    '7d': ('7d', 'Weekly limit', 'weekly', 0),
    '5h': ('5h', '5h limit', 'five_hour', 1),
    'five-hour': ('5h', '5h limit', 'five_hour', 1),
    'five_hour': ('5h', '5h limit', 'five_hour', 1),
}


def gemini_usage_report():
    """Consumer Google sign-in Gemini quota in the same shape as Claude/Codex plan usage, or None."""
    report = account_quota()
    quotas = object_value(report.get('quota'))
    if not quotas:
        return None
    by_period = {}
    for name, quota in quotas.items():
        if not isinstance(name, str) or not isinstance(quota, dict):
            continue
        low = name.lower()
        if not low.startswith('gemini-'):
            continue
        meta = _GEMINI_PERIODS.get(low[len('gemini-'):])
        if meta is None:
            continue
        fraction = finite_number(quota.get('remaining_fraction'))
        if fraction is None or not (0 <= fraction <= 1):
            continue
        label, display, period, order = meta
        if period in by_period:
            continue
        by_period[period] = (order, {
            'label': label,
            'name': display,
            'percent': round((1 - fraction) * 100, 2),
            'resets_at': plan_usage.epoch(quota.get('reset_time')),
            'period': period,
            'headline': False,
            'severity': None,
        })
    if not by_period:
        return None
    windows = [window for _, window in sorted(by_period.values(), key=lambda item: item[0])]
    reported_at = finite_number(report.get('reported_at'))
    return {
        'windows': plan_usage.headline(windows),
        'reported_at': reported_at,
        'source': 'saved',
        'session_limit': any(window['period'] == 'five_hour' for window in windows),
    }


USER_REQUEST = re.compile(r'\A<USER_REQUEST>(.*)</USER_REQUEST>(?:\s*<ADDITIONAL_METADATA>.*)?\s*\Z', re.DOTALL)
REQUEST_OPEN = b'<USER_REQUEST>\n'
REQUEST_CLOSE = b'\n</USER_REQUEST>\n<ADDITIONAL_METADATA>'
EXPORT_HALF = 2048  # agy 1.5.21 keeps this many bytes at each end of the wrapped request.
EXPORT_CUT = re.compile(rb'\n<truncated [0-9]+ bytes>\n')


def user_request(content):
    content = content.strip()
    match = USER_REQUEST.fullmatch(content)
    return match[1].strip() if match else content


def attempt_key(text):
    # agy can preserve pasted tabs or expand each to four spaces. Use the same key for both forms.
    normalized = text.replace('\t', '    ').strip()
    return hashlib.sha256(normalized.encode('utf-8', 'surrogatepass')).hexdigest()


def _varint(blob, offset):
    value = 0
    for shift in range(0, 64, 7):
        if offset >= len(blob) or shift == 63 and blob[offset] > 1:
            break
        byte = blob[offset]
        offset += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, offset
    raise ValueError('Invalid native step field')


def _field(blob, number, wire):
    """Read one protobuf field from a native step. Refuse malformed or duplicate fields."""
    if not isinstance(blob, bytes):
        raise ValueError('Missing native step data')
    offset, found = 0, None
    while offset < len(blob):
        tag, offset = _varint(blob, offset)
        field, kind = tag >> 3, tag & 7
        if not field or kind not in (0, 1, 2, 5):
            raise ValueError('Invalid native step tag')
        if kind == 0:
            value, offset = _varint(blob, offset)
        else:
            if kind == 2:
                size, offset = _varint(blob, offset)
            else:
                size = 8 if kind == 1 else 4
            end = offset + size
            if end > len(blob):
                raise ValueError('Incomplete native step field')
            value, offset = blob[offset:end], end
        if field == number:
            if kind != wire or found is not None:
                raise ValueError('Unexpected native step field')
            found = value
    return found


@contextmanager
def full_user_inputs(thread, root=None):
    """Open the conversation DB only for cut exports. Keep one read-only connection per scan."""
    with ExitStack() as stack:
        @cache
        def connection():
            if not isinstance(thread, str) or not re.fullmatch(r'[a-zA-Z0-9-]+', thread):
                return None
            uri = ((Path(root) if root else ROOT) / 'conversations' / (thread + '.db')).as_uri()
            try:
                return stack.enter_context(closing(sqlite3.connect(uri + '?mode=ro', uri=True, timeout=.05)))
            except sqlite3.Error:
                return None

        def read(step, at):
            try:
                db = connection()
                if db is None:
                    return None
                row = db.execute('SELECT metadata, step_payload FROM steps WHERE idx = ? AND step_type = 14 '
                                 'AND step_format = 0 AND EXISTS (SELECT 1 FROM trajectory_meta WHERE cascade_id = ?)',
                                 (step, thread)).fetchone()
                if row is None:
                    return None
                # StepMetadata.created_at is field 1. UserInput in the step is field 19, with the full text in field 2.
                stamp = datetime.fromisoformat(at)
                seconds = _field(_field(row[0], 1, 2), 1, 0)
                if stamp.tzinfo is None or stamp.timestamp() != seconds:
                    return None
                return _field(_field(row[1], 19, 2), 2, 2)
            except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError):
                return None

        yield read


def native_input_key(record, read_full):
    content = record.get('content')
    truncated = record.get('truncated_fields', [])
    if (not isinstance(content, str) or not isinstance(truncated, list)
            or record.get('source', 'USER_EXPLICIT') != 'USER_EXPLICIT'):
        return None
    exported = content.encode('utf-8', 'surrogatepass')
    # Go JSON replaces each invalid byte if an export cut falls inside a UTF-8 character.
    cut = exported.startswith(REQUEST_OPEN) and any(
        EXPORT_HALF <= marker.start() <= EXPORT_HALF + 6
        and EXPORT_HALF <= len(exported) - marker.end() <= EXPORT_HALF + 6
        for marker in EXPORT_CUT.finditer(exported))
    if not cut:
        return None if 'content' in truncated else attempt_key(user_request(content))
    full = read_full(record['step_index'], record.get('created_at'))
    _, closing_tag, metadata = exported.rpartition(REQUEST_CLOSE)
    if full is None or not closing_tag:
        return None
    raw = REQUEST_OPEN + full + closing_tag + metadata
    omitted = len(raw) - 2 * EXPORT_HALF
    if omitted <= 0:
        return None
    projected = raw[:EXPORT_HALF] + f'\n<truncated {omitted} bytes>\n'.encode() + raw[-EXPORT_HALF:]
    text = ''.join('\ufffd' if '\udc80' <= char <= '\udcff' else char
                   for char in projected.decode('utf-8', 'surrogateescape'))
    if text != content:
        return None
    try:
        return attempt_key(full.decode('utf-8'))
    except UnicodeError:
        return None


def delivery_log(path, previous=None, *, after=None, since=None, key=None, thread=None, root=None):
    """Read a stable export. A numbered step keeps its identity even when agy rewrites it."""
    from history import records

    def signature(info):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    try:
        with (os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), 'rb') as log,
              full_user_inputs(thread, root=root) as read_full):
            info = os.fstat(log.fileno())
            if not stat.S_ISREG(info.st_mode):
                return None, None, False
            stamp = signature(info)
            if stamp == previous:
                return stamp, None, False
            latest, matches, unread = -1, set(), set()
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
                unread.discard(step)
                if (record.get('type') == 'USER_INPUT' and record.get('source', 'USER_EXPLICIT') == 'USER_EXPLICIT'
                        and fresh_input_time(record.get('created_at'), since)):
                    received = native_input_key(record, read_full)
                    if received is None:  # The full native step may commit after the export appears.
                        unread.add(step)
                    elif received == key:
                        matches.add(step)
            if stamp == signature(os.stat(path)):
                return (None if unread else stamp), latest, not unread and len(matches) == 1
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
    with full_user_inputs(entry['thread'], root=entry.get('agy_root')) as read_full:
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
                if numbered and kind == 'USER_INPUT' and (key := native_input_key(record, read_full)):
                    message['agy_input'] = key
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
    mode = active_mode(entry, metrics=metrics)
    return {'messages': group_actions(merge_activity([message for _, message in timeline])), 'busy': busy, 'usage': usage,
            'thread': entry['thread'], 'agent': 'antigravity', 'session': entry['id'], 'writable': entry['writable'],
            'pending_thread': entry.get('pending_thread'), **({'mode': mode} if mode else {}), 'messaging_note': ''}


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
    billing = CREDENTIAL_BILLING.get(entry.get('agy_credential'))
    quotas = {} if billing else object_value(metrics.get('quota')) or object_value(account_quota().get('quota'))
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
    if billing:
        usage['billing'] = billing
    return usage


def process_start(pid):
    return procinfo.start_ticks(pid)

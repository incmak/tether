"""Antigravity live conversation identity, history, and official usage data."""
from contextlib import closing, contextmanager, ExitStack
from datetime import datetime, timezone
import difflib
from functools import cache, lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time

from activity import merge as merge_activity, notice as notice_item, action as activity_action, group_actions
import antigravity_accounts
from antigravity_catalog import object_value
import antigravity_provider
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
    if entry.get('agent_channel') == 'acp':
        import agy_acp
        return agy_acp.active_mode(entry)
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
    if entry.get('agent_channel') == 'acp':
        return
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


def held_chat(pid):
    """The one conversation whose presence lock this process holds now, or None. Linux only: it reads the fd links
    without resolving them, which costs a tenth of resolved_fds."""
    folder, held = Path(procinfo.ROOT) / str(pid) / 'fd', set()
    for name in os.listdir(folder):
        try:
            target = Path(os.readlink(folder / name))
        except OSError:
            continue  # agy closed this file after the listing
        if _presence_root(target) is not None:
            held.add(target.stem)
    return held.pop() if len(held) == 1 else None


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


def owned_transcript(entry):
    """The transcript of the conversation whose presence lock the entry's agy process holds now, or None (B1391 r1
    #2). Only that lock proves the conversation is this process's own: a cached report from the same folder can name
    another conversation, and a pending conversation has no transcript yet. The process must still be the one the
    entry names, hold exactly one presence lock, for the entry's thread, and the entry's transcript must be that
    conversation's."""
    pid = entry.get('owner_pid')
    if entry.get('pending_conversation') or not pid:
        return None
    try:
        conversations = {(path.stem, found) for path in procinfo.resolved_fds(pid, Path(procinfo.ROOT))
                         if (found := _presence_root(path)) is not None}
        started = process_start(pid)
    except OSError:
        return None
    if len(conversations) != 1 or started != entry.get('process_start'):
        return None
    conversation, found = conversations.pop()
    if conversation != entry.get('thread') or not re.fullmatch(r'[a-zA-Z0-9-]+', conversation):
        return None
    transcript = str(found / 'brain' / conversation / '.system_generated/logs/transcript.jsonl')
    return transcript if transcript == entry.get('transcript') else None


PENDING_TAIL_LIMIT = 16 << 20


def read_last_record(transcript):
    """One read of the transcript's last record (B1360 r3 #1): {'anchor': str, 'record': dict or None}, or None when
    the file cannot be read whole. The file must not change while Tether reads it (fstat before and after). The anchor
    names that record: the file, the offset where the record starts and the hash of its bytes. agy writes each call
    as a new record at a new offset with its own step_index (live, 1.5.30), so the next call of the same tool gets
    another anchor. The record is None while agy still writes it."""
    if not transcript:
        return None
    try:
        with open(transcript, 'rb') as file:
            before = os.fstat(file.fileno())
            end = before.st_size
            tail, at = b'', end
            # Read back until the last record starts, up to the limit.
            while at > 0 and b'\n' not in tail.rstrip(b'\n') and end - at < PENDING_TAIL_LIMIT:
                at = max(0, at - (1 << 20))
                file.seek(at)
                tail = file.read(end - at)
            after = os.fstat(file.fileno())
    except OSError:
        return None
    if (len(tail) != end - at
            or (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns)):
        return None  # agy wrote while Tether read: the next read decides
    body = tail.rstrip(b'\n')
    lines = body.rsplit(b'\n', 1)
    if at > 0 and len(lines) < 2:
        return None  # the last record is longer than the limit
    last = lines[-1]
    try:
        record = json.loads(last)
    except ValueError:
        record = None  # agy is still writing it
    return {'anchor': f'{before.st_dev}:{before.st_ino}:{at + len(body) - len(last)}:{hashlib.sha256(last).hexdigest()}',
            'record': record if isinstance(record, dict) else None}


def pending_snapshot(entry):
    """The last record of the transcript this agy process owns now (owned_transcript), read once (read_last_record),
    or None. The Approve or Allow proof and the card's id both come from this one snapshot (B1360 r3 #1)."""
    transcript = owned_transcript(entry)
    return read_last_record(transcript) if transcript else None


def _pending_call(snapshot, name):
    """The args of the one `name` call in the snapshot's last record, a PLANNER_RESPONSE, or None. agy writes that
    record before it asks its question and the step that runs the call after the answer (live, 1.5.30)."""
    record = (snapshot or {}).get('record')
    if not isinstance(record, dict) or record.get('type') != 'PLANNER_RESPONSE':
        return None
    calls = record.get('tool_calls')
    if not isinstance(calls, list) or len(calls) != 1:
        return None
    call = calls[0]
    args = call.get('args') if isinstance(call, dict) and call.get('name') == name else None
    return args if isinstance(args, dict) else None


def _json_string(raw):
    """A transcript arg that agy writes as a JSON string, decoded; anything else is None."""
    if not isinstance(raw, str) or not raw.startswith('"'):
        return None
    try:
        value = json.loads(raw, strict=False)
    except ValueError:
        return None
    return value if isinstance(value, str) else None


def pending_command(snapshot):
    """The command agy waits to run, or None: the CommandLine of the one run_command call in the snapshot's last
    record (pending_snapshot). The value is a JSON string (B1391); anything else is None."""
    return _json_string((_pending_call(snapshot, 'run_command') or {}).get('CommandLine'))


def pending_mcp_call(snapshot):
    """The (server, tool) of the MCP tool agy waits to call, or None: ServerName and ToolName of the one call_mcp_tool
    call in the snapshot's last record (B1360 r1 #1). Both are JSON strings (live, 1.5.30); anything else is None."""
    args = _pending_call(snapshot, 'call_mcp_tool') or {}
    server, tool = _json_string(args.get('ServerName')), _json_string(args.get('ToolName'))
    return (server, tool) if server and tool else None


def _one_value_per_key(pairs):
    if len({key for key, _ in pairs}) != len(pairs):
        raise ValueError('duplicate key')
    return dict(pairs)


def pending_mcp_url(snapshot):
    """The `url` argument of the MCP call agy waits on, or None (B1532). Arguments is a JSON object in a string, not a
    JSON string like the names (live, 1.5.32). A cut, invalid or ambiguous value is None."""
    raw = (_pending_call(snapshot, 'call_mcp_tool') or {}).get('Arguments')
    try:
        args = json.loads(raw, object_pairs_hook=_one_value_per_key) if isinstance(raw, str) else None
    except ValueError:
        return None
    url = args.get('url') if isinstance(args, dict) else None
    return url if isinstance(url, str) else None


_VALID_STEP_STATUSES = frozenset({'pending', 'in_progress', 'done', 'skipped', 'failed'})
_STEP_GLYPHS = {'done': '✓', 'in_progress': '●', 'pending': '○', 'skipped': '–', 'failed': '✗'}
_COMPLETED_AT = re.compile(r'^Completed At:\s*(\S+)\s*$', re.M)
_STEP_META_LINE = re.compile(r'^(?:Created At|Completed At):\s*\S+\s*$')
_AGY_TOOL_ID = re.compile(r'^(?:(\d+)|row-(\d+))\.t(\d+)$')
_MANAGE_TASK_VERBS = {'list': 'List tasks', 'status': 'Check task', 'kill': 'Stop task', 'send_input': 'Send task input'}
_ARG_TRUNCATED = re.compile(r'\n<truncated [0-9]+ bytes>\Z')
_TRAILING_INCOMPLETE_UNICODE = re.compile(r'\\u[0-9a-fA-F]{0,3}\Z')
_CUT_ARG_NOTE = 'Antigravity kept only the start of this in its transcript.'
_BACKGROUND_NOTE = 'Continued in the background. Antigravity does not update this record when it finishes.'


_TASK_STARTED = re.compile(r'^Tool is running as a background task with task id: (\S+)\nTask Description: (Timer: )?',
                           re.M)
_TASK_KILLED = re.compile(r'Task "([^"\s]+)" cancelled\.')
_TASK_MESSAGE = re.compile(r'<SYSTEM_MESSAGE>\n\[Message\] timestamp=\S+ sender=(\S+) priority=\S+ content=(.*)')
_TASK_ENDED = re.compile(r'Task id "([^"\s]+)" (?:finished|was canceled) with result:')
_TASKS_STOPPED = '[Notice] All your subagents and background tasks have been stopped'


def track_tasks(running, record):
    """Update `running` ({task id: is a timer}) from one transcript row. True when the row ends a task (B1537).

    agy never rewrites the RUNNING row of a background task. The end is a later row: a system message, or the result
    of the agent's own kill, whose message can come much later. A timer that fires sends its prompt and no end."""
    content = record.get('content')
    if not isinstance(content, str):
        return False
    before = len(running)
    if record.get('type') == 'GENERIC':
        if record.get('status') == 'RUNNING':
            if started := _TASK_STARTED.search(content):
                running[started[1]] = started[2] is not None
        elif killed := _TASK_KILLED.fullmatch(_strip_generic_headers(content).strip()):
            running.pop(killed[1], None)
    elif record.get('type') == 'SYSTEM_MESSAGE' and record.get('source') == 'SYSTEM':
        if message := _TASK_MESSAGE.search(content):
            sender, text = message.groups()
            if sender == 'system' and text.startswith(_TASKS_STOPPED):
                running.clear()
            elif ended := _TASK_ENDED.match(text):
                running.pop(ended[1], None)
            elif running.get(sender):
                del running[sender]
    return len(running) < before


def _decode_agy_arg(raw):
    """Decode one transcript tool argument, returning (value, cut).

    Antigravity cuts long argument values with `\\n<truncated N bytes>`, leaving JSON strings or arrays unclosed.
    """
    if not isinstance(raw, str):
        return raw, False
    marker = _ARG_TRUNCATED.search(raw)
    if marker is not None:
        prefix = raw[:marker.start()]
        if prefix.startswith('"'):
            body = prefix[1:]
            # Drop a dangling odd trailing backslash (which would escape our closing quote).
            slashes = len(body) - len(body.rstrip('\\'))
            if slashes % 2 == 1:
                body = body[:-1]
            # Drop a trailing incomplete \uXXXX escape when its backslash is unescaped.
            if incomplete := _TRAILING_INCOMPLETE_UNICODE.search(body):
                before = body[:incomplete.start()]
                if (len(before) - len(before.rstrip('\\'))) % 2 == 0:
                    body = before
            try:
                decoded = json.loads('"' + body + '"', strict=False)
            except ValueError:
                return body, True
            if isinstance(decoded, str):
                # Strip a dangling high surrogate so downstream UTF-8 encoding never raises.
                if decoded and 0xD800 <= ord(decoded[-1]) <= 0xDBFF:
                    decoded = decoded[:-1]
                return decoded, True
            return body, True
        return prefix, True
    text = raw.strip()
    if text and text[0] in '"{[':
        try:
            return json.loads(text, strict=False), False
        except ValueError:
            pass
    return raw, False


def _agy_arg_cut(args, key):
    return _decode_agy_arg(args.get(key))


def _agy_arg(args, key):
    return _agy_arg_cut(args, key)[0]


def _agy_str_arg_cut(args, key):
    raw = args.get(key, '')
    if raw is None or raw == '':
        return '', False
    value, cut = _decode_agy_arg(raw)
    if isinstance(value, str):
        return (value.strip() if cut or (isinstance(raw, str) and raw.startswith('"')) else value.strip().strip('"')), cut
    return str(value).strip().strip('"'), cut


def _agy_str_arg(args, key):
    return _agy_str_arg_cut(args, key)[0]


def _short_path(path, cwd=None):
    if not isinstance(path, str) or not path:
        return ''
    if isinstance(cwd, str) and cwd.startswith('/'):
        base = cwd.rstrip('/') or '/'
        if path == base:
            return '.'
        if base != '/' and path.startswith(base + '/'):
            return path[len(base) + 1:]
    home = str(paths.HOME).rstrip('/')
    if home.startswith('/') and len(home) > 1:
        if path == home:
            return '~'
        if path.startswith(home + '/'):
            return '~/' + path[len(home) + 1:]
    return path


def _short_paths_in_text(text, cwd=None, *, dot_cwd=False):
    """Shorten cwd and home-folder paths embedded in commands, prompts, and tool descriptions."""
    if not isinstance(text, str) or not text:
        return ''
    if isinstance(cwd, str) and cwd.startswith('/'):
        base = cwd.rstrip('/')
        if len(base) > 1:
            escaped = re.escape(base)
            text = re.sub(rf'(^|[\s"\'=:`(|\[{{,;]){escaped}/', r'\1', text)
            if dot_cwd:
                text = re.sub(rf'(^|[\s"\'=:`(|\[{{,;]){escaped}(?=$|[\s"\'`=:;&|)\]}},\\$]|\.(?=$|\s))', r'\1.', text)
    home = str(paths.HOME).rstrip('/')
    if home.startswith('/') and len(home) > 1:
        escaped = re.escape(home)
        text = re.sub(rf'(^|[\s"\'=:`(|\[{{,;]){escaped}/', r'\1~/', text)
        text = re.sub(rf'(^|[\s"\'=:`(|\[{{,;]){escaped}(?=$|[\s"\'`=:;&|)\]}},\\$]|\.(?=$|\s))', r'\1~', text)
    return text


def _short_command(command, cwd=None):
    if not isinstance(command, str):
        return ''
    line = command.strip().split('\n', 1)[0].strip()
    if not line:
        return ''
    return _short_paths_in_text(line, cwd=cwd, dot_cwd=True)


def parse_steps(call):
    """Parse an `update_steps` tool call into a list of {'title', 'status'}, or None when malformed."""
    if not isinstance(call, dict) or call.get('name') != 'update_steps':
        return None
    args = call.get('args') if isinstance(call.get('args'), dict) else {}
    raw = _agy_arg(args, 'steps')
    if not isinstance(raw, list):
        return None
    steps = []
    for item in raw[:50]:
        if not isinstance(item, dict):
            continue
        title = item.get('title')
        if not isinstance(title, str):
            continue
        title = ' '.join(title.split())[:240]
        if not title:
            continue
        status = item.get('status')
        status = status if isinstance(status, str) and status in _VALID_STEP_STATUSES else 'pending'
        steps.append({'title': title, 'status': status})
    return steps


def _agy_tool_parts(call):
    args = call.get('args') if isinstance(call, dict) and isinstance(call.get('args'), dict) else {}
    name = call.get('name', 'tool') if isinstance(call, dict) else 'tool'
    command = _agy_str_arg(args, 'CommandLine')
    first_line = command.split('\n', 1)[0] if command else None
    return name, first_line, _agy_str_arg(args, 'toolAction') or _agy_str_arg(args, 'toolSummary'), _agy_str_arg(args, 'AbsolutePath') or _agy_str_arg(args, 'Path')


def _mcp_hint(args, cwd=None):
    parsed = _agy_arg(args, 'Arguments')
    if not isinstance(parsed, dict):
        return ''
    for key in ('url', 'URL', 'uri', 'Uri', 'path', 'Path', 'file_path', 'query', 'Query', 'text', 'element', 'ref'):
        value = parsed.get(key)
        if isinstance(value, str) and value.strip():
            hint = ' '.join(value.split())
            if key in ('path', 'Path', 'file_path'):
                hint = _short_path(hint, cwd)
            else:
                hint = _short_paths_in_text(hint, cwd)
            return hint[:160]
    return ''


def _agy_tool_info(call, cwd=None):
    """Return (line, name, description, title) for one Antigravity tool call."""
    args = call.get('args') if isinstance(call, dict) and isinstance(call.get('args'), dict) else {}
    name = call.get('name', 'tool') if isinstance(call, dict) and isinstance(call.get('name'), str) and call.get('name') else 'tool'
    command = _agy_str_arg(args, 'CommandLine')
    short_cmd = _short_command(command, cwd) if command else None
    action = _short_paths_in_text(_agy_str_arg(args, 'toolAction') or _agy_str_arg(args, 'toolSummary'), cwd)
    raw_path = _agy_str_arg(args, 'AbsolutePath') or _agy_str_arg(args, 'Path')
    short_path = _short_path(raw_path, cwd)

    if short_cmd is not None:
        return 'Ran ' + short_cmd, name, action or None, short_cmd

    if name in ('read_file', 'view_file'):
        line = f'Read {short_path}' if short_path else (action or name)
        return line, name, action or None, short_path or action

    if name == 'edit_file':
        line = f'Edited {short_path}' if short_path else (action or name)
        return line, name, action or None, short_path or action

    if name == 'write_file':
        line = f'Wrote {short_path}' if short_path else (action or name)
        return line, name, action or None, short_path or action

    if name == 'search_web':
        query = _short_paths_in_text(_agy_str_arg(args, 'query') or _agy_str_arg(args, 'Query'), cwd)
        domain = _agy_str_arg(args, 'domain')
        title = f'{query} ({domain})' if query and domain else (query or domain)
        line = f'Searched web: {title}' if title else (action or name)
        return line, name, action or None, title or action

    if name == 'manage_task':
        act = _agy_str_arg(args, 'Action')
        tid = _agy_str_arg(args, 'TaskId')
        verb = _MANAGE_TASK_VERBS.get(act.lower(), f'Task {act}' if act else '')
        line = f'{verb} {tid}'.strip() if verb else (action or name)
        return line, name, action or verb or None, tid or ('' if verb else act)

    if name == 'update_steps':
        steps = parse_steps(call)
        if steps:
            done = sum(1 for item in steps if item['status'] == 'done')
            skipped = sum(1 for item in steps if item['status'] == 'skipped')
            active = _short_paths_in_text(next((item['title'] for item in steps if item['status'] == 'in_progress'), ''), cwd)
            base = f'{done}/{len(steps)} · {skipped} skipped' if skipped else f'{done}/{len(steps)} steps'
            title = f'{base} · {active}' if active else base
            line_count = f'{done}/{len(steps)}, {skipped} skipped' if skipped else f'{done}/{len(steps)}'
            return f'Updated steps ({line_count})', name, None, title
        return action or 'Updated steps', name, None, ''

    if name == 'call_mcp_tool':
        server_name = _agy_str_arg(args, 'ServerName')
        tool_name = _agy_str_arg(args, 'ToolName')
        hint = _mcp_hint(args, cwd)
        target = f'{server_name}/{tool_name}' if server_name and tool_name else (tool_name or server_name)
        desc = action or (f'{server_name} · {tool_name}' if server_name and tool_name else target)
        line = f'MCP {target} {hint}'.strip() if target else (action or name)
        return line, name, desc or None, hint or target

    if name == 'list_resources':
        server_name = _agy_str_arg(args, 'ServerName')
        return (f'Listed resources {server_name}'.strip() if server_name else (action or name)), name, action or None, server_name

    if name == 'read_resource':
        server_name = _agy_str_arg(args, 'ServerName')
        uri = _short_paths_in_text(_agy_str_arg(args, 'Uri'), cwd)
        target = uri or server_name
        return (f'Read resource {target}' if target else (action or name)), name, action or None, target

    if name == 'invoke_subagent':
        role = _agy_str_arg(args, 'Role') or _agy_str_arg(args, 'TypeName')
        prompt = _short_paths_in_text(_agy_str_arg(args, 'Prompt').split('\n', 1)[0], cwd)
        line = f'Agent: {role or prompt}' if (role or prompt) else (action or name)
        return line, name, action or role or None, prompt or role

    if name == 'define_subagent':
        sub = _agy_str_arg(args, 'Name')
        return (f'Defined agent {sub}' if sub else (action or name)), name, action or None, sub

    if name == 'manage_subagents':
        act = _agy_str_arg(args, 'Action')
        return (f'Subagents {act}' if act else (action or name)), name, action or None, act

    if name == 'send_message':
        recipient = _agy_str_arg(args, 'Recipient')
        msg = _short_paths_in_text(_agy_str_arg(args, 'Message').split('\n', 1)[0], cwd)
        return (f'Messaged {recipient}' if recipient else (action or name)), name, action or None, msg or recipient

    if name == 'ask_question':
        questions = _agy_arg(args, 'questions')
        first = questions[0].get('question', '') if isinstance(questions, list) and questions and isinstance(questions[0], dict) else ''
        first = _short_paths_in_text(' '.join(first.split()), cwd) if isinstance(first, str) else ''
        return (f'Asked: {first}' if first else (action or 'Asked a question')), name, action or None, first

    if name == 'schedule':
        cron = _agy_str_arg(args, 'CronExpression')
        duration = _agy_str_arg(args, 'DurationSeconds')
        prompt = _short_paths_in_text(_agy_str_arg(args, 'Prompt').split('\n', 1)[0], cwd)
        when = cron or (f'{duration}s' if duration else '')
        title = f'{when} · {prompt}' if when and prompt else (when or prompt)
        return (f'Scheduled {when}'.strip() if when else (action or name)), name, action or None, title

    if name == 'run_workflow':
        desc = _short_paths_in_text(_agy_str_arg(args, 'Description'), cwd)
        script = _short_path(_agy_str_arg(args, 'ScriptPath'), cwd)
        return (f'Workflow: {desc or script}' if (desc or script) else (action or name)), name, action or desc or None, script or desc

    if name == 'swarm':
        act = _agy_str_arg(args, 'action')
        target = _short_paths_in_text(_agy_str_arg(args, 'name') or _agy_str_arg(args, 'title'), cwd)
        title = f'{act} {target}'.strip()
        return (f'Swarm {title}' if title else (action or name)), name, action or None, title

    query = _short_paths_in_text(_agy_str_arg(args, 'Query') or _agy_str_arg(args, 'query'), cwd)
    if action:
        return action, name, action, short_path or query or action
    if short_path:
        return f'{name} {short_path}', name, None, short_path
    if query:
        return f'{name} {query}', name, None, query
    return name, name, None, ''


def agy_tool_line(call, *, cwd=None):
    """A short description of one Antigravity tool call."""
    return _agy_tool_info(call, cwd=cwd)[0]


def _iso_timestamp(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        datetime.fromisoformat(value[:-1] + '+00:00' if value.endswith('Z') else value)
        return value
    except ValueError:
        return None


def _strip_generic_headers(text):
    if not isinstance(text, str):
        return ''
    lines = text.splitlines()
    index = 0
    while index < len(lines) and _STEP_META_LINE.match(lines[index]):
        index += 1
    return '\n'.join(lines[index:]).strip('\n')


def _generic_result_meta(record):
    """Return (status, is_error, started, ended) for a paired GENERIC result record."""
    raw_status = record.get('status')
    # Antigravity never rewrites a RUNNING background-task record or a CANCELED record, so both are settled.
    status = 'complete' if raw_status in ('DONE', 'ERROR', 'CANCELED', 'RUNNING') else 'pending'
    exit_code = record.get('exit_code')
    is_error = bool(raw_status in ('ERROR', 'CANCELED') or record.get('error') or (type(exit_code) is int and exit_code != 0))
    started = _iso_timestamp(record.get('created_at'))
    content = record.get('content')
    completed = None
    if isinstance(content, str):
        matches = _COMPLETED_AT.findall(content)
        if matches:
            completed = _iso_timestamp(matches[-1])
    ended = completed or (started if status == 'complete' else None)
    return status, is_error, started, ended


def _agy_tool_summary(call, identifier, *, started=None, result=None, cwd=None):
    _, name, description, title = _agy_tool_info(call, cwd=cwd)
    item = {
        'id': str(identifier),
        'name': name[:160],
        'title': ' '.join(title.split())[:240],
        'is_error': False,
        'status': 'pending',
    }
    if description:
        item['description'] = ' '.join(description.split())[:160]
    if started:
        item['started'] = started
    if isinstance(result, dict):
        status, is_error, res_started, ended = _generic_result_meta(result)
        item['status'] = status
        item['is_error'] = is_error
        if result.get('status') == 'RUNNING':
            item['note'] = 'Background'
        elif result.get('status') == 'CANCELED':
            item['note'] = 'Stopped'
        if res_started:
            item['started'] = res_started
        if ended:
            item['ended'] = ended
    return item


def _decoded_args_cut(call):
    args = call.get('args') if isinstance(call, dict) and isinstance(call.get('args'), dict) else {}
    decoded = {}
    any_cut = False
    for key in args:
        value, cut = _agy_arg_cut(args, key)
        decoded[key] = value
        any_cut = any_cut or cut
    return decoded, any_cut


def tool_detail(config, identifier):
    """On-demand bounded detail for one Antigravity tool call in the selected session's transcript."""
    import tool_details

    match = _AGY_TOOL_ID.fullmatch(identifier or '')
    if not match:
        raise ValueError('Tool call is no longer available.')
    step_num = int(match[1]) if match[1] is not None else None
    row_num = int(match[2]) if match[2] is not None else None
    call_index = int(match[3])

    records_by_key = {}
    numbered_records = {}
    with open(config['transcript'], 'rb') as stream:
        for index, line in enumerate(stream):
            try:
                record = json.loads(line)
            except (ValueError, UnicodeError, RecursionError):
                continue
            if not isinstance(record, dict):
                continue
            step = record.get('step_index')
            numbered = type(step) is int
            key = (step, False) if numbered else (index, True)
            records_by_key[key] = record
            if numbered:
                numbered_records[step] = record

    target_key = (step_num, False) if step_num is not None else (row_num, True)
    record = records_by_key.get(target_key)
    calls = record.get('tool_calls') if isinstance(record, dict) and record.get('type') == 'PLANNER_RESPONSE' else None
    if not isinstance(calls, list) or not (0 <= call_index < len(calls)) or not isinstance(calls[call_index], dict):
        raise ValueError('Tool call is no longer available.')

    call = calls[call_index]
    result = None
    if step_num is not None:
        candidate = numbered_records.get(step_num + 1 + call_index)
        if isinstance(candidate, dict) and candidate.get('type') == 'GENERIC':
            result = candidate

    cwd = config.get('cwd') or config.get('dir')
    summary = _agy_tool_summary(call, identifier, started=record.get('created_at'), result=result, cwd=cwd)
    args = call.get('args') if isinstance(call.get('args'), dict) else {}
    name = summary['name']
    output = _strip_generic_headers(result.get('content', '')) if isinstance(result, dict) else ''
    if not output and isinstance(result, dict) and isinstance(result.get('error'), str):
        output = result['error'].strip()
    if isinstance(result, dict):
        raw_status = result.get('status')
        if raw_status == 'RUNNING':
            output = (output + '\n\n' + _BACKGROUND_NOTE) if output else _BACKGROUND_NOTE
        elif raw_status == 'CANCELED' and not output:
            output = 'Step was canceled.'

    def _with_cut_note(body, max_lines=tool_details.MAX_LINES, max_bytes=tool_details.MAX_BYTES):
        note_bytes = len(('\n\n' + _CUT_ARG_NOTE).encode('utf-8'))
        head, _ = tool_details.bounded(body, max_lines=max(1, max_lines - 2), max_bytes=max(256, max_bytes - note_bytes))
        return (head + '\n\n' + _CUT_ARG_NOTE) if head else _CUT_ARG_NOTE

    kind = 'text'
    if name == 'edit_file':
        path = _short_path(_agy_str_arg(args, 'Path'), cwd) or 'file'
        raw_edits, edits_cut = _agy_arg_cut(args, 'Edits')
        if edits_cut:
            body = _CUT_ARG_NOTE + ('\n\nResult:\n' + output if output else '')
            detail, _ = tool_details.bounded(body)
            kind = 'text'
            cut = True
        else:
            arg_cut = False
            if isinstance(raw_edits, list) and raw_edits:
                edits = [e for e in raw_edits if isinstance(e, dict)]
            else:
                target_val, target_cut = _agy_arg_cut(args, 'Target')
                repl_val, repl_cut = _agy_arg_cut(args, 'Replacement')
                arg_cut = target_cut or repl_cut
                edits = [{'Target': target_val, 'Replacement': repl_val}]
            chunks = []
            for edit in edits:
                before = str(edit.get('Target') or '').splitlines()
                after = str(edit.get('Replacement') or '').splitlines()
                diff = '\n'.join(difflib.unified_diff(before, after, fromfile='a/' + path, tofile='b/' + path, lineterm=''))
                if diff:
                    chunks.append(diff)
            detail = '\n'.join(chunks) or output or 'No diff available.'
            kind = 'diff'
            if arg_cut:
                detail = _with_cut_note(detail)
                cut = True
            else:
                detail, cut = tool_details.bounded(detail)
    elif name == 'write_file':
        content, content_cut = _agy_arg_cut(args, 'Content')
        detail = content if isinstance(content, str) else tool_details.text(content)
        if content_cut:
            detail = _with_cut_note(detail)
            cut = True
        else:
            detail, cut = tool_details.bounded(detail)
    elif name == 'run_command':
        command_raw, cmd_cut_arg = _agy_str_arg_cut(args, 'CommandLine')
        cmd_part, cmd_cut = tool_details.bounded(command_raw, max_lines=20, max_bytes=2048)
        if cmd_cut_arg:
            cmd_part = (cmd_part + '\n' + _CUT_ARG_NOTE) if cmd_part else _CUT_ARG_NOTE
        out_part, out_cut = tool_details.bounded(
            output, tail=True, max_lines=175,
            max_bytes=max(512, tool_details.MAX_BYTES - len(cmd_part.encode('utf-8')) - 100),
        )
        detail = cmd_part + '\n\n' + (out_part or 'Result pending or unavailable.')
        cut = cmd_cut or cmd_cut_arg or out_cut
    elif name == 'update_steps':
        parsed = parse_steps(call)
        if parsed:
            body = '\n'.join(f"{_STEP_GLYPHS.get(item['status'], '○')} {item['title']}" for item in parsed)
        else:
            body = output or 'Steps cleared.'
        detail, cut = tool_details.bounded(body)
    elif name == 'call_mcp_tool':
        server_name = _agy_str_arg(args, 'ServerName')
        tool_name = _agy_str_arg(args, 'ToolName')
        header = f'{server_name} / {tool_name}' if server_name and tool_name else (tool_name or server_name or name)
        mcp_args, mcp_cut = _agy_arg_cut(args, 'Arguments')
        body = header
        if mcp_args not in (None, '', {}):
            body += '\n' + (json.dumps(mcp_args, ensure_ascii=False, indent=2) if isinstance(mcp_args, (dict, list)) else str(mcp_args))
        if mcp_cut:
            body += '\n\n' + _CUT_ARG_NOTE
        body += '\n\nResult:\n' + output if output else '\n\nResult pending or unavailable.'
        detail, cut = tool_details.bounded(body)
        cut = cut or mcp_cut
    elif name in ('read_file', 'view_file'):
        path = _short_path(_agy_str_arg(args, 'AbsolutePath') or _agy_str_arg(args, 'Path'), cwd)
        start_line = _agy_str_arg(args, 'StartLine')
        end_line = _agy_str_arg(args, 'EndLine')
        header = path
        if start_line or end_line:
            header = f'{path} (lines {start_line or 1}-{end_line or "end"})'
        body = (header + '\n\n' if header else '') + (output or 'Result pending or unavailable.')
        detail, cut = tool_details.bounded(body)
    else:
        decoded, any_cut = _decoded_args_cut(call)
        arg_text = json.dumps(decoded, ensure_ascii=False, indent=2) if decoded else ''
        if any_cut:
            arg_text = (arg_text + '\n\n' + _CUT_ARG_NOTE) if arg_text else _CUT_ARG_NOTE
        body = (arg_text + '\n\n' if arg_text else '') + ('Result:\n' + output if output else 'Result pending or unavailable.')
        detail, cut = tool_details.bounded(body)
        cut = cut or any_cut

    if summary['is_error'] and (kind == 'diff' or name == 'write_file') and output:
        detail, extra_cut = tool_details.bounded(detail + '\n\nError:\n' + output)
        cut = cut or extra_cut

    return dict(summary, detail=detail, format=kind, truncated=cut, images=0)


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
GEMINI_USAGE_TIMEOUT = 30  # seconds for `agy usage --json`; a busy computer needs over 12
_GEMINI_STRIP_ENV = ('GEMINI_API_KEY', 'GOOGLE_API_KEY', 'GOOGLE_GEMINI_BASE_URL',
                     'GOOGLE_APPLICATION_CREDENTIALS', 'GOOGLE_CLOUD_PROJECT')
_gemini_usage_cache = {}  # {'at', 'report', 'error', 'failures'}
_gemini_usage_lock = threading.Lock()


def _gemini_window(meta, fraction, reset_time):
    if fraction is None or not (0 <= fraction <= 1):
        return None
    label, display, period, order = meta
    return order, {
        'label': label,
        'name': display,
        'percent': round((1 - fraction) * 100, 2),
        'resets_at': plan_usage.epoch(reset_time),
        'period': period,
        'headline': False,
        'severity': None,
    }


def _build_gemini_report(by_period, reported_at, source):
    if not by_period:
        return None
    windows = [window for _, window in sorted(by_period.values(), key=lambda item: item[0])]
    return {
        'windows': plan_usage.headline(windows),
        'reported_at': finite_number(reported_at),
        'source': source,
        'session_limit': any(window['period'] == 'five_hour' for window in windows),
    }


def _gemini_status_report():
    """Consumer Google sign-in Gemini quota from cached statusLine reports, or None."""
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
        if meta is None or meta[2] in by_period:
            continue
        built = _gemini_window(meta, finite_number(quota.get('remaining_fraction')), quota.get('reset_time'))
        if built is not None:
            by_period[meta[2]] = built
    return _build_gemini_report(by_period, report.get('reported_at'), 'saved')


def _gemini_bucket_meta(bucket, group_name=''):
    bucket_id = bucket.get('id')
    if isinstance(bucket_id, str) and bucket_id.strip():
        low = bucket_id.strip().lower()
        return _GEMINI_PERIODS.get(low[len('gemini-'):]) if low.startswith('gemini-') else None
    if 'gemini' not in (group_name or '').lower():
        return None
    window = bucket.get('window')
    if isinstance(window, str):
        meta = _GEMINI_PERIODS.get(window.strip().lower())
        if meta is not None:
            return meta
    name = bucket.get('name')
    if isinstance(name, str):
        low = name.lower()
        if 'week' in low:
            return _GEMINI_PERIODS['weekly']
        if any(token in low for token in ('5h', 'five hour', 'five-hour', 'five_hour')):
            return _GEMINI_PERIODS['5h']
    return None


def gemini_cli_report(payload, reported_at):
    """Parse `agy usage --json` into the same plan usage report shape as Claude/Codex."""
    if not isinstance(payload, dict):
        return None
    command = payload.get('command')
    data = command.get('data') if isinstance(command, dict) and isinstance(command.get('data'), dict) else payload
    groups = data.get('groups') if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return None
    by_period = {}
    for group in groups:
        if not isinstance(group, dict):
            continue
        group_name = group.get('name') if isinstance(group.get('name'), str) else ''
        buckets = group.get('buckets')
        if not isinstance(buckets, list):
            continue
        for bucket in buckets:
            if not isinstance(bucket, dict):
                continue
            meta = _gemini_bucket_meta(bucket, group_name)
            if meta is None or meta[2] in by_period:
                continue
            built = _gemini_window(meta, finite_number(bucket.get('remaining_fraction')), bucket.get('reset_time'))
            if built is not None:
                by_period[meta[2]] = built
    return _build_gemini_report(by_period, reported_at, 'live')


def gemini_usage_available():
    """True when `agy` is installed and signed in with a Google consumer account."""
    return bool(antigravity_provider.agy_binary() and antigravity_accounts.token_email())


def ask_gemini_usage(timeout=GEMINI_USAGE_TIMEOUT):
    """Run `agy usage --json` with Google sign-in only (no API key or Vertex env, never logging email)."""
    binary = antigravity_provider.agy_binary()
    if not binary:
        raise FileNotFoundError('Antigravity is not installed on this computer.')
    if not antigravity_accounts.token_email():
        return None
    env = {key: value for key, value in os.environ.items()
           if key not in _GEMINI_STRIP_ENV and not key.startswith('AGY_')}
    cwd = str(paths.HOME) if paths.HOME.is_dir() else None
    result = subprocess.run(
        [binary, 'usage', '--json'],
        capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, env=env, cwd=cwd,
    )
    if result.returncode != 0:
        raise RuntimeError(f'Antigravity usage exited with status {result.returncode}.')
    try:
        parsed = json.loads(result.stdout)
    except ValueError as exc:
        raise ValueError('Antigravity returned invalid usage JSON.') from exc
    if not isinstance(parsed, dict):
        raise ValueError('Antigravity returned invalid usage JSON.')
    return parsed


def gemini_usage_report():
    """Newest Google sign-in Gemini quota from status reports or `agy usage --json`, or None."""
    status = _gemini_status_report()
    live = plan_usage.latest('gemini')
    candidates = [report for report in (status, live) if report is not None]
    if not candidates:
        return None
    return max(candidates, key=lambda report: report.get('reported_at') or 0)


def check_gemini_usage(max_age, now=None, ask=ask_gemini_usage, available=None):
    """Fallback live Gemini quota via `agy usage --json`, at most once per max_age seconds; a failed check runs again sooner."""
    with _gemini_usage_lock:
        started_at = time.time() if now is None else now
        checked_at = _gemini_usage_cache.get('at')
        failures = _gemini_usage_cache.get('failures', 0)
        if checked_at is not None and started_at - checked_at < plan_usage.recheck_after(failures, max_age):
            return dict(_gemini_usage_cache)
        report = gemini_usage_report()
        if report is not None and report.get('reported_at') is not None and started_at - report['reported_at'] < max_age:
            return {'at': report['reported_at'], 'report': report, 'error': None}
        can_check = gemini_usage_available() if available is None else bool(available())
        entry = {'report': report, 'error': None}
        if can_check:
            try:
                reply = ask()
                received_at = time.time() if now is None else now
                if reply is not None:
                    parsed = gemini_cli_report(reply, received_at)
                    if parsed is not None:
                        plan_usage.save('gemini', parsed)
                        entry['report'] = parsed
            except FileNotFoundError:
                entry['error'] = None
            except (TimeoutError, subprocess.TimeoutExpired):
                entry['error'] = 'Antigravity did not answer in time.'
            except (OSError, ValueError, TypeError, RuntimeError) as exc:
                # Never surface raw CLI output or account identifiers.
                entry['error'] = 'The live Gemini usage check failed.' if '@' in str(exc) else (str(exc) or exc.__class__.__name__)[:200]
        entry['at'] = time.time() if now is None else now
        entry['failures'] = failures + 1 if entry['error'] else 0
        if entry['error']:
            plan_usage.log_failure('gemini', entry['error'], entry['failures'], entry['at'] - started_at)
        _gemini_usage_cache.update(entry)
        return dict(_gemini_usage_cache)


def gemini_usage_status():
    """Last fallback check time and error without waiting for a running check."""
    entry = dict(_gemini_usage_cache)
    return entry.get('at', 0), entry.get('error')


_UNSET = object()


def ensure_status_line(home=None, *, binary=_UNSET, script=None):
    """When agy is installed and settings.json has no statusLine, add Tether's statusLine (install.py 'add' case).

    Never changes an existing statusLine or overwrites invalid JSON. Returns True only when it adds statusLine.
    """
    if not (antigravity_provider.agy_binary() if binary is _UNSET else binary):
        return False
    directory = (Path(home) if home is not None else paths.HOME) / '.gemini/antigravity-cli'
    settings = directory / 'settings.json'
    existed = settings.exists()
    try:
        data = json.loads(settings.read_text(encoding='utf-8')) if existed else {}
    except (OSError, ValueError, RecursionError):
        return False
    if not isinstance(data, dict) or 'statusLine' in data:
        return False
    # Keep the path as loaded (not resolved): a release install runs from the stable `current` link, as install.py
    # writes it, so the status line survives an update that replaces releases/<version>/.
    script_path = Path(script) if script is not None else Path(os.path.abspath(__file__)).with_name('antigravity_status.py')
    data['statusLine'] = {
        'type': 'command',
        'command': shlex.join([sys.executable, str(script_path)]),
        'enabled': True,
        'stack_with_default': True,
    }
    temporary = None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        if existed:
            backup = settings.with_name(settings.name + '.before-tether')
            if not backup.exists():
                shutil.copy2(settings, backup)
        mode = stat.S_IMODE(settings.stat().st_mode) if existed else 0o600
        fd, temporary = tempfile.mkstemp(prefix='.settings.json.', dir=directory)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(json.dumps(data, indent=2) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, settings)
        temporary = None
        return True
    except OSError:
        return False
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


USER_REQUEST = re.compile(r'\A<USER_REQUEST>(.*)</USER_REQUEST>(?:\s*<ADDITIONAL_METADATA>.*)?\s*\Z', re.DOTALL)
REQUEST_OPEN = b'<USER_REQUEST>\n'
REQUEST_CLOSE = b'\n</USER_REQUEST>\n<ADDITIONAL_METADATA>'
EXPORT_HALF = 2048  # agy 1.5.21 to 1.6.3 keeps this many bytes at each end of a long text in transcript.jsonl.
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


def _exported(raw):
    """The cut text agy writes to transcript.jsonl for these bytes, or None when they are short enough to stay whole."""
    start, end = EXPORT_HALF, len(raw) - EXPORT_HALF
    if end <= start:
        return None
    # agy leaves out a character that the cut would split, and counts it (56 of 56 real rows, 1 to 24 Dec 2026).
    while start and raw[start] & 0xC0 == 0x80:
        start -= 1
    while end < len(raw) and raw[end] & 0xC0 == 0x80:
        end += 1
    return (raw[:start] + f'\n<truncated {end - start} bytes>\n'.encode() + raw[end:]).decode('utf-8', 'surrogatepass')


def _export_marker(exported):
    """The marker agy put between the two halves. The text can quote other markers."""
    return next((marker for marker in EXPORT_CUT.finditer(exported)
                 if EXPORT_HALF - 3 <= marker.start() <= EXPORT_HALF
                 and EXPORT_HALF - 3 <= len(exported) - marker.end() <= EXPORT_HALF), None)


def full_log(transcript):
    """The file where agy keeps every record whole, next to transcript.jsonl."""
    return Path(transcript).with_name('transcript_full.jsonl')


@lru_cache(maxsize=512)  # The key holds the cut text, so a hit stays correct. A LookupError is not cached.
def _full_content(path, step, kind, created_at, cut):
    """The whole text of one cut step, from transcript_full.jsonl. It must cut to exactly the text in transcript.jsonl:
    a reply can quote agy's cut marker, so the marker alone proves nothing."""
    try:
        with open(path, 'rb') as stream:
            for line in stream:
                if len(line) <= 2 * EXPORT_HALF:
                    continue
                try:
                    record = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if (isinstance(record, dict) and isinstance(content := record.get('content'), str)
                        and (record.get('step_index'), record.get('type'), record.get('created_at')) == (step, kind, created_at)
                        and _exported(content.encode('utf-8', 'surrogatepass')) == cut):
                    return content
    except OSError:
        pass
    raise LookupError(step)


def full_reply(record, transcript):
    """The record with its whole reply. agy cuts the middle out of a long reply in transcript.jsonl, names the field in
    `truncated_fields` and keeps the whole text in transcript_full.jsonl (B1612). When that text cannot be read, the
    reply says where it is cut, and the record has `reply_cut`."""
    content, fields = record.get('content'), record.get('truncated_fields')
    if (record.get('type') not in ('PLANNER_RESPONSE', 'AGENT_RESPONSE') or not isinstance(content, str)
            or not isinstance(fields, list) or 'content' not in fields):
        return record
    path = full_log(transcript)
    step = record.get('step_index')
    try:
        return dict(record, content=_full_content(str(path), step, record['type'], record.get('created_at'), content))
    except (LookupError, TypeError):  # TypeError: a malformed step or time that cannot be a cache key
        pass
    notice = (f'\n\n[Antigravity cut the middle out of this reply, and Tether could not read the full text. '
              f"Read it in the Antigravity tab's terminal, or look for step {step} in {path}.]\n\n")
    raw = content.encode('utf-8', 'surrogatepass')
    if marker := _export_marker(raw):
        head, tail = (part.decode('utf-8', 'surrogatepass') for part in (raw[:marker.start()], raw[marker.end():]))
    else:  # Another agy version may cut elsewhere. Keep the verdict line first and the status line last.
        head, _, tail = content.partition('\n')
    return dict(record, content=(head + notice + tail).rstrip(), reply_cut=True)


def full_prompt(record, transcript):
    """The record with its whole prompt (B1652), or the same record when that text cannot be read. For display only:
    native_input_key compares the cut text."""
    content, fields = record.get('content'), record.get('truncated_fields')
    if (record.get('type') != 'USER_INPUT' or not isinstance(content, str)
            or not isinstance(fields, list) or 'content' not in fields):
        return record
    try:
        return dict(record, content=_full_content(str(full_log(transcript)), record.get('step_index'), 'USER_INPUT',
                                                  record.get('created_at'), content))
    except (LookupError, TypeError):  # TypeError: a malformed step or time that cannot be a cache key
        return record


def native_input_key(record, read_full):
    content = record.get('content')
    truncated = record.get('truncated_fields', [])
    if (not isinstance(content, str) or not isinstance(truncated, list)
            or record.get('source', 'USER_EXPLICIT') != 'USER_EXPLICIT'):
        return None
    exported = content.encode('utf-8', 'surrogatepass')
    if not (exported.startswith(REQUEST_OPEN) and _export_marker(exported)):
        return None if 'content' in truncated else attempt_key(user_request(content))
    full = read_full(record['step_index'], record.get('created_at'))
    _, closing_tag, metadata = exported.rpartition(REQUEST_CLOSE)
    if full is None or not closing_tag:
        return None
    try:
        if _exported(REQUEST_OPEN + full + closing_tag + metadata) != content:
            return None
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
            'text': content, 'time': record.get('created_at'), **({'reply_cut': True} if record.get('reply_cut') else {})}


def snapshot(entry, clean, read_records, normalize_usage):
    cwd = entry.get('cwd') or entry.get('dir')
    records_by_key = {}
    numbered_records = {}
    for index, record in read_records(entry['transcript']):
        if not isinstance(record, dict):
            continue
        step = record.get('step_index')
        numbered = type(step) is int
        position = step if numbered else index
        records_by_key[(position, not numbered)] = (index, record)
        if numbered:
            numbered_records[step] = record

    steps = {}
    latest_steps = None
    steps_stale = False
    with full_user_inputs(entry['thread'], root=entry.get('agy_root')) as read_full:
        for step_key in sorted(records_by_key):
            index, record = records_by_key[step_key]
            position, unnumbered = step_key
            numbered = not unnumbered
            kind = record.get('type')
            identifier = str(position) if numbered else f'row-{index}'
            extras = []
            if kind == 'USER_INPUT' and latest_steps is not None:
                steps_stale = True
            if kind == 'CHECKPOINT':
                extras.append(notice_item(f'{identifier}.c', record.get('created_at'), 'Context compacted.'))
            elif kind == 'ERROR_MESSAGE':
                text = str(record.get('content') or record.get('error') or '').strip()
                if text:
                    extras.append(notice_item(f'{identifier}.e', record.get('created_at'), text))
            if kind == 'PLANNER_RESPONSE' and isinstance(record.get('tool_calls'), list):
                for number, call in enumerate(record['tool_calls']):
                    if not isinstance(call, dict):
                        continue
                    call_id = f'{identifier}.t{number}'
                    result = numbered_records.get(position + 1 + number) if numbered else None
                    if not (isinstance(result, dict) and result.get('type') == 'GENERIC'):
                        result = None
                    action = activity_action(call_id, record.get('created_at'), agy_tool_line(call, cwd=cwd))
                    action['tool'] = _agy_tool_summary(call, call_id, started=record.get('created_at'), result=result, cwd=cwd)
                    extras.append(action)
                    if call.get('name') == 'update_steps':
                        parsed = parse_steps(call)
                        if parsed is not None:
                            latest_steps = parsed
                            steps_stale = False
            message = transcript_message(full_prompt(full_reply(record, entry['transcript']), entry['transcript']), index, clean)
            if message:
                message['id'] = identifier
                if numbered and kind == 'USER_INPUT' and (key := native_input_key(record, read_full)):
                    message['agy_input'] = key
            if message or extras:
                steps[step_key] = (message, extras)

    timeline = [(position, message) for (position, _), (message, _) in steps.items() if message]
    next_position = max((position for position, _ in timeline), default=0) + 1
    for notice in saved_notices(entry['thread']):
        position = notice.get('step_index')
        timeline.append((position if position is not None else next_position, notice))
    timeline.extend((position, extra) for (position, _), (_, extras) in steps.items() for extra in extras)
    timeline.sort(key=lambda item: item[0])
    extra_fields = {'steps': latest_steps, **({'steps_stale': True} if steps_stale else {})} if latest_steps else {}

    if entry.get('agent_channel') == 'acp':
        import agy_acp
        sess = agy_acp.POOL.connect(entry['id'], expected_instance=entry.get('acp_instance'))
        snap = sess.snapshot() if sess is not None else None
        busy = bool(snap and (snap.get('state') == 'working' or snap.get('turn') is not None))
        usage = snapshot_usage(entry, {}, normalize_usage)
        model_label = agy_acp.current_model_label(snap) if snap else ''
        if model_label:
            usage['model'] = model_label
        mode = agy_acp.current_mode(snap) if snap else entry.get('agy_mode')
        import antigravity_provider
        launch_notice = antigravity_provider.launch_notice_visible(entry.get('agy_launch_notice'), mode, is_acp=True)
        return {'messages': group_actions(merge_activity([message for _, message in timeline])), 'busy': busy,
                'usage': usage, 'thread': entry['thread'], 'agent': 'antigravity', 'agent_channel': agy_acp.CHANNEL,
                'acp_note': agy_acp.FILE_EDITS_LABEL, 'session': entry['id'], 'writable': entry['writable'],
                'pending_thread': entry.get('pending_thread'), **({'mode': mode} if mode else {}),
                **({'agy_launch_notice': launch_notice} if launch_notice else {}), **extra_fields, 'messaging_note': ''}

    metrics = {}
    try:
        metrics = json.loads((CACHE / (entry['thread'] + '.json')).read_text())
    except (OSError, ValueError, RecursionError):
        pass
    metrics = object_value(metrics)
    busy = current_report(entry, metrics=metrics).get('agent_state') in BUSY_STATES
    usage = snapshot_usage(entry, metrics, normalize_usage)
    mode = active_mode(entry, metrics=metrics)
    import antigravity_provider
    launch_notice = antigravity_provider.launch_notice_visible(entry.get('agy_launch_notice'), mode)
    return {'messages': group_actions(merge_activity([message for _, message in timeline])), 'busy': busy, 'usage': usage,
            'thread': entry['thread'], 'agent': 'antigravity', 'session': entry['id'], 'writable': entry['writable'],
            'pending_thread': entry.get('pending_thread'), **({'mode': mode} if mode else {}),
            **({'agy_launch_notice': launch_notice} if launch_notice else {}), **extra_fields, 'messaging_note': ''}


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

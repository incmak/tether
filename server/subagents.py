"""Read subagents and background tasks for the selected conversation."""
from collections import OrderedDict, defaultdict, deque
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from html import unescape
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time

from antigravity import process_start
from agents import codex_database
import procinfo
import paths
import subagents_store
import task_process
import tool_details

TAIL_BYTES = 256 * 1024
# One entry per transcript, agent log or metadata file. One open Claude tab needs about 44; 56 tabs needed
# 2,451 entries and about 54 MB (B65, 2026-11-14). At 200, switching tabs evicted the scans and each
# listing reread up to 67 MB of transcripts.
CACHE_LIMIT = 4096
_cache = OrderedDict()
_lock = threading.Lock()
_key_locks = {}
BIG_READ = 8 * 1024 * 1024
_big_read = threading.Lock()  # B1047: Serialize large reads across cache keys.
_UNAVAILABLE = 'That agent is no longer available.'
TASKS_TMP = Path(tempfile.gettempdir()) / f'claude-{os.getuid()}'
PROJECTS = paths.CLAUDE / 'projects'
_tasks_cache = OrderedDict()
_MISSING = object()
_store = None
# The saved parses hold tool titles and notes, so a change in tool_details.py also makes them old.
_STORE_VERSION = f'{sha256(Path(__file__).read_bytes() + Path(tool_details.__file__).read_bytes()).hexdigest()}:{subagents_store.FORMAT}'


def enable_store(path):
    global _store
    if _store is not None:
        _store.close()
    try:
        _store = subagents_store.IndexStore(path, _STORE_VERSION)
    except Exception:
        _store = None


def flush():
    return _store is None or _store.flush()


def _cached(path, reader, *, incremental=False, namespace=None, span=None, persist=None):
    """span(path, previous, size) gives the bytes the reader will read (default: the whole file). Reads over
    BIG_READ run one at a time (B1047), so each reader states its own resume point and fixed extra reads."""
    info = path.stat()
    key = str(path) if namespace is None else (str(path), namespace)
    stamp = (info.st_mtime_ns, info.st_size)
    identity = (info.st_dev, info.st_ino) if persist else None
    with _lock:
        previous = _cache.get(key)
        if previous is not None and previous[0] == stamp and previous[2] == identity:
            _cache.move_to_end(key)
            return previous[1], info
        entry = _key_locks.get(key)
        if entry is None:
            entry = _key_locks[key] = [threading.Lock(), 0]
        entry[1] += 1

    try:
        with entry[0]:
            info = path.stat()
            stamp = (info.st_mtime_ns, info.st_size)
            identity = (info.st_dev, info.st_ino) if persist else None
            with _lock:
                previous = _cache.get(key)
                if previous is not None and previous[2] != identity:
                    previous = None
                if previous is not None and previous[0] == stamp:
                    _cache.move_to_end(key)
                    return previous[1], info

            store = _store if persist else None
            if store is not None:
                root = namespace[1] if persist == 'tasks' else ''
                store_key = f'{persist}\0{root}\0{path}'
                if previous is None:
                    saved = store.load(store_key, identity + stamp)
                    if saved is not None:
                        previous = (*saved, identity)

            if previous is not None and previous[0] == stamp:
                value = previous[1]
            else:
                resume = previous[:2] if previous is not None else None
                read_bytes = stamp[1] if span is None else span(path, resume, stamp[1])
                if read_bytes > BIG_READ:
                    with _big_read:
                        value = reader(path, resume) if incremental else reader(path)
                else:
                    value = reader(path, resume) if incremental else reader(path)
                if store is not None:
                    # A rewrite invalidates the saved offset for the old contents.
                    reset = previous is None or previous[0][1] >= stamp[1]
                    store.save(store_key, path, identity + stamp, value, reset)
            with _lock:
                _cache[key] = (stamp, value, identity)
                _cache.move_to_end(key)
                while len(_cache) > CACHE_LIMIT:
                    _cache.popitem(last=False)
            return value, info
    finally:
        with _lock:
            entry[1] -= 1
            if entry[1] == 0:
                del _key_locks[key]


def _resume_span(field, extra=lambda size: 0):
    """Span of a reader that resumes at previous[1][field] when the file grew, else rescans the whole file."""
    def span(path, previous, size):
        if previous is not None and size > previous[0][1]:
            return size - previous[1][field] + extra(size)
        return size + extra(size)
    return span


_main_span = _resume_span('_offset', lambda size: min(size, TAIL_BYTES))
_task_span = _resume_span('_offset')
_parse_span = _resume_span('_offset')


def _record(line):
    record = json.loads(line)
    if isinstance(record, dict) and isinstance(record.get('type'), str):
        if record['type'] not in ('user', 'assistant') or isinstance(record.get('message'), dict):
            return record


def _records(lines):
    for line in lines:
        try:
            record = _record(line)
        except (ValueError, UnicodeError, RecursionError):
            continue
        if record is not None:
            yield record


def _tokens(message):
    usage = message.get('usage')
    if not isinstance(usage, dict):
        return None
    counts = [usage.get(key, 0) for key in (
        'input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens', 'output_tokens')]
    return sum(counts) if all(isinstance(value, int) and not isinstance(value, bool) for value in counts) else None


def _main(path, previous=None):
    result = {'model': None, 'context': None, 'title': None, '_notifications': {}}
    with path.open('rb') as stream:
        size = stream.seek(0, 2)
        offset = max(0, size - TAIL_BYTES)
        stream.seek(offset)
        tail = stream.read(TAIL_BYTES)
        if offset:
            tail = tail.partition(b'\n')[2]
        for record in _records(tail.splitlines()):
            message = record.get('message')
            if record.get('type') == 'assistant' and isinstance(message, dict) and isinstance(message.get('usage'), dict):
                result.update(model=message.get('model'), context=_tokens(message))
        # Titles and notifications can precede the tail. Scan once, then resume at
        # the last complete line when the transcript grows (including split writes).
        start = 0
        if previous is not None and size > previous[0][1]:
            old = previous[1]
            start = old['_offset']
            result.update(title=old['title'], _notifications=dict(old['_notifications']))
        stream.seek(start)
        while True:
            result['_offset'] = stream.tell()
            line = stream.readline()
            if not line:
                break
            for record in _records([line]):
                field = {'custom-title': 'customTitle', 'agent-name': 'agentName'}.get(record['type'])
                title = record.get(field) if field else None
                if isinstance(title, str) and title.strip():
                    result['title'] = title.strip()
                if record['type'] == 'user':
                    _notifications(_text(record['message'].get('content')), result['_notifications'])
            if not line.endswith(b'\n'):
                break
    return result


def _notifications(text, found):
    # Some producers put a JSON string inside the already decoded content.
    for _ in range(2):
        try:
            decoded = json.loads(text)
        except (ValueError, RecursionError):
            break
        if not isinstance(decoded, str):
            break
        text = decoded
    for match in re.finditer(r'<task-notification>(.*?)</task-notification>', text, re.S):
        body = match[1]
        identifier = re.search(r'<task-id>(.*?)</task-id>', body, re.S)
        status = re.search(r'<status>(completed|failed|killed)</status>', body)
        summary = re.search(r'<summary>(.*?)</summary>', body, re.S)
        if identifier and status:
            found[identifier[1].strip()] = (status[1], unescape(summary[1]).strip()[:240] if summary else None)


def _meta(path):
    data = json.loads(path.read_bytes())
    return data if isinstance(data, dict) else {}


def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(part['text'] for part in content if isinstance(part, dict)
                         and part.get('type') == 'text' and isinstance(part.get('text'), str))
    return ''


def _parse(path, previous=None):
    data = {'model': None, 'tokens': None, 'started': None, 'ended': None,
            'tools': 0, 'prompt': None, 'report': None, 'steps_cut': False, 'tool_ids': set(),
            '_results': {}, '_assistant': False, '_offset': 0}
    steps, calls = deque(), {}
    seen = False
    with path.open('rb') as stream:
        size = stream.seek(0, 2)
        # A rewrite on the same inode can grow past the old size: resume only when the bytes before the old
        # offset still match.
        if (previous is not None and size > previous[0][1]
                and _parse_check(path, previous[1]['_offset']) == previous[1]['_check']):
            data = deepcopy(previous[1])
            steps = deque(data.pop('steps'))
            calls = {step['id']: step for step in steps if step['kind'] == 'tool'}
            if not data.pop('_has_prompt'):
                data['prompt'] = None
            seen = True
        stream.seek(data['_offset'])
        while line := stream.readline():
            if not line.endswith(b'\n'):
                break  # An append can complete this line, even after a complete JSON object.
            try:
                record = _record(line)
            except (ValueError, UnicodeError, RecursionError):
                record = None
            data['_offset'] += len(line)
            if record is None:
                continue
            if not seen and record.get('type') != 'attachment':  # copied messages of the main chat keep their old time
                data['started'] = record.get('timestamp')
                seen = True
            data['ended'] = record.get('timestamp')
            message = record.get('message')
            if not isinstance(message, dict):
                continue
            content = message.get('content')
            role = record.get('type')
            if role == 'user' and data['prompt'] is None:
                data['prompt'] = tool_details.bounded(_text(content), max_bytes=16384)[0]
            if role == 'assistant':
                data['_assistant'] = True
                data['model'] = message.get('model')
                if isinstance(message.get('usage'), dict):
                    data['tokens'] = _tokens(message)
            if isinstance(content, str) and role == 'assistant':
                content = [{'type': 'text', 'text': content}]
            if not isinstance(content, list) or role not in ('assistant', 'user'):
                continue
            for part in content:
                if not isinstance(part, dict):
                    continue
                step = None
                if role == 'assistant' and part.get('type') == 'text' and isinstance(part.get('text'), str):
                    data['report'] = tool_details.bounded(part['text'], max_bytes=16384)[0]
                    step = {'kind': 'text', 'text': tool_details.bounded(part['text'], max_bytes=4000)[0]}
                elif role == 'assistant' and part.get('type') == 'tool_use':
                    data['tools'] += 1
                    if isinstance(part.get('id'), str):
                        data['tool_ids'].add(part['id'])
                    summary = tool_details.summary(part)
                    step = dict(kind='tool', **{key: summary[key] for key in ('id', 'name', 'title', 'is_error', 'status')})
                    calls[step['id']] = step
                elif part.get('type') == 'tool_result':
                    identifier = part.get('tool_use_id')
                    if isinstance(identifier, str):
                        data['_results'][identifier] = tool_details.outcome(part, record.get('toolUseResult'), record.get('toolDenialKind'))
                        if identifier in calls:
                            calls[identifier].update(data['_results'][identifier], status='complete')
                if step is not None:
                    steps.append(step)
                    if len(steps) > 400:
                        dropped = steps.popleft()
                        if dropped.get('kind') == 'tool' and calls.get(dropped['id']) is dropped:
                            del calls[dropped['id']]
                        data['steps_cut'] = True
    if not seen:
        raise ValueError(_UNAVAILABLE)
    return dict(data, _has_prompt=data['prompt'] is not None, prompt=data['prompt'] or '', steps=list(steps),
                _check=_parse_check(path, data['_offset']))


def _parse_check(path, offset):
    try:
        return subagents_store.content_check(path, offset).hex()
    except (OSError, ValueError):
        return None


def _folder(config):
    if config.get('agent') != 'claude' or not config.get('transcript'):
        return None
    return (Path(config['transcript']).with_suffix('') / 'subagents').resolve()


def _path(config, agent_id):
    if not isinstance(agent_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', agent_id):
        raise ValueError(_UNAVAILABLE)
    try:
        return _files_of(config, agent_id)[-1]
    except (OSError, ValueError, RuntimeError) as exc:
        raise ValueError(_UNAVAILABLE) from exc


def _stamp(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return stamp.replace(tzinfo=timezone.utc).timestamp() if stamp.tzinfo is None else stamp.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def owner_since(config, *, strict=False):
    since = _owner_since(config)
    if strict and since is None:
        raise ValueError('The agent process start could not be verified.')
    return since


def _owner_since(config):
    if not config.get('owner_pid') or not config.get('process_start') or config.get('pending_conversation'):
        return None
    try:
        if process_start(config['owner_pid']) != config['process_start']:
            return None
        return procinfo.start_ms(config['process_start']) / 1000
    except (OSError, ValueError):
        return None


def _fd_links(pid):
    """Keep proc access separate so tests never inspect real process fds."""
    found = []
    for fd in Path(f'/proc/{int(pid)}/fd').iterdir():
        try:
            found.append(Path(os.readlink(fd)))
        except OSError:
            continue
    return found


def _uuid(value):
    return isinstance(value, str) and re.fullmatch(
        r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', value) is not None


def _tasks_dir(config, *, since=_MISSING):
    return _tasks_source(config, since=since)[0]


def _tasks_source(config, *, since=_MISSING, strict=False, watch=None):
    """Return (tasks folder, whether the live owner process holds it open)."""
    if config.get('agent') != 'claude':
        return None, False
    if since is _MISSING:
        since = _owner_since(config)
    if since is None:
        return None, False
    key = (config['owner_pid'], config['process_start'])
    now = time.monotonic()
    with _lock:
        cached = _tasks_cache.get(key)
        if not strict and cached and now - cached[0] < 30:
            return cached[1], cached[2]
    found, by_fd = None, False
    try:
        root = TASKS_TMP.resolve()
        if watch:
            watch(root)
        if root.stat().st_uid != os.getuid():
            if strict:
                raise PermissionError('Cannot verify ownership of the task directory.')
            return None, False
        candidates = []
        try:
            links = (Path(target) for _, target in procinfo.fd_targets(config['owner_pid'])) if strict else _fd_links(config['owner_pid'])
            candidates = [(link, True) for link in links]
        except (OSError, ValueError):
            if strict:
                raise
        if _uuid(config.get('thread')):
            if watch:
                for project in root.iterdir():
                    watch(project / config['thread'])
            # Claude makes tasks/ with the first shell. A chat that only ran monitors has just its session folder.
            sessions = sorted(root.glob(f'*/{config["thread"]}'), key=lambda path: not (path / 'tasks').is_dir())
            candidates.extend((session / 'tasks', False) for session in sessions)
        for candidate, from_fd in candidates:
            candidate = Path(candidate)
            resolved = candidate.resolve()
            if watch and candidate.name == 'tasks':
                watch(candidate)
            if (candidate.name == 'tasks' and resolved.name == 'tasks' and _uuid(resolved.parent.name)
                    and resolved.parent.parent.parent == root and resolved.parent.is_dir()):
                found, by_fd = resolved, from_fd
                break
    except FileNotFoundError:
        if strict and root.exists():
            raise
    except (OSError, ValueError, RuntimeError):
        if strict:
            raise
    with _lock:
        _tasks_cache[key] = (now, found, by_fd)
        _tasks_cache.move_to_end(key)
        while len(_tasks_cache) > CACHE_LIMIT:
            _tasks_cache.popitem(last=False)
    return found, by_fd


def _scan_files(directory, pattern, strict):
    if not strict:
        return directory.glob(pattern)
    try:
        return [path for path in directory.iterdir() if path.match(pattern)]
    except FileNotFoundError:
        return []


def _agent_files(config, tasks_dir, *, metadata=False, strict=False, watch=None):
    """Return authorized files by id and the ids present in the current chat."""
    files, current = {}, set()
    folder = _folder(config)
    if folder is None:
        return files, current
    suffix = '.meta.json' if metadata else '.jsonl'
    earlier_folder = (folder.parent.parent / tasks_dir.parent.name / 'subagents'
                      if tasks_dir is not None else None)
    folders = [folder]
    if metadata and earlier_folder is not None and earlier_folder != folder:
        folders.append(earlier_folder)
    for directory in folders:
        if watch:
            watch(directory)
        for path in _scan_files(directory, f'agent-*{suffix}', strict):
            identifier = path.name.removeprefix('agent-').removesuffix(suffix)
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', identifier):
                continue
            try:
                resolved = path.resolve()
                if watch:
                    watch(path)
                    if not metadata:
                        watch(path.with_suffix('.meta.json'))
                in_directory = resolved.parent == directory if metadata else resolved.is_relative_to(directory)
                if not in_directory or not resolved.is_file():
                    continue
                files.setdefault(identifier, set()).add(resolved)
                if directory == folder:
                    current.add(identifier)
            except (OSError, ValueError, RuntimeError):
                if strict:
                    raise
    if tasks_dir is not None:
        # Current-chat agents can also span /clear without an output symlink.
        if not metadata:
            for identifier in current:
                earlier = earlier_folder / f'agent-{identifier}.jsonl'
                try:
                    resolved = earlier.resolve()
                    if watch:
                        watch(earlier)
                        watch(earlier.with_suffix('.meta.json'))
                    if resolved.parent == earlier.parent and resolved.is_file():
                        files[identifier].add(resolved)
                except (OSError, ValueError, RuntimeError):
                    if strict:
                        raise
        projects = PROJECTS.resolve()
        for link in _scan_files(tasks_dir, '*.output', strict):
            if not link.is_symlink():
                continue
            identifier = link.stem
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', identifier):
                continue
            try:
                target = link.resolve()
                relative = target.relative_to(projects)
                if (len(relative.parts) != 4 or not _uuid(relative.parts[1])
                        or relative.parts[2] != 'subagents' or target.name != f'agent-{identifier}.jsonl'):
                    continue
                # /clear points the link at the new session at once, before the agent writes there, and an
                # agent can span several /clears. Its lines are in any session folder of this project.
                group = set()
                if watch:
                    project = projects / relative.parts[0]
                    watch(project)
                    for session in project.iterdir():
                        if _uuid(session.name):
                            transcript = session / 'subagents' / f'agent-{identifier}{suffix}'
                            watch(transcript)
                            if not metadata:
                                watch(transcript.with_suffix('.meta.json'))
                for extra in (projects / relative.parts[0]).glob(f'*/subagents/agent-{identifier}{suffix}'):
                    resolved = extra.resolve()
                    if _uuid(extra.parent.parent.name) and resolved.parent == extra.parent and resolved.is_file():
                        group.add(resolved)
                if group:
                    files.setdefault(identifier, set()).update(group)
            except (OSError, ValueError, RuntimeError):
                if strict:
                    raise
    return {identifier: list(group) for identifier, group in files.items()}, current


def _journal(path):
    """The agents of one workflow run that gave their result."""
    with path.open('rb') as stream:
        return frozenset(row['agentId'] for row in _records(stream) if row['type'] == 'result' and isinstance(row.get('agentId'), str))


def _workflow_files(config, since, *, strict=False, watch=None):
    """Return (files by agent id, ids with a result) for the workflow runs that this Claude process still runs.
    Claude writes workflows/<run>.json when a run ends. Workflow agents have no row of their own in the terminal,
    so they stay out of _agent_files and bar_candidates, which place the Stop keys."""
    files, done = {}, set()
    folder = _folder(config)
    if folder is None or since is None:
        return files, done
    runs = folder / 'workflows'
    if watch:
        watch(runs)
        watch(folder.parent / 'workflows')
    for run in _scan_files(runs, 'wf_*', strict):
        try:
            journal = run / 'journal.jsonl'
            if watch:
                watch(run)
                watch(journal)
            if (folder.parent / 'workflows' / f'{run.name}.json').is_file() or not journal.is_file() or journal.stat().st_mtime < since:
                continue
            done |= _cached(journal, _journal, namespace='journal')[0]
            for path in _scan_files(run, 'agent-*.jsonl', strict):
                identifier = path.name.removeprefix('agent-').removesuffix('.jsonl')
                if watch:
                    watch(path)
                    watch(path.with_suffix('.meta.json'))
                resolved = path.resolve()
                if re.fullmatch(r'[A-Za-z0-9_-]{1,64}', identifier) and resolved.is_relative_to(folder) and resolved.is_file():
                    files[identifier] = [resolved]
        except (OSError, ValueError, RuntimeError):
            if strict:
                raise
    return files, done


def _files_of(config, agent_id):
    files = {**_workflow_files(config, _owner_since(config))[0], **_agent_files(config, _tasks_dir(config))[0]}
    if agent_id not in files:
        raise ValueError(_UNAVAILABLE)
    return files[agent_id]


def bar_candidates(config):
    """Read agent names before any listing filters, including agents carried across /clear."""
    # Claude Code 2.1.330 jbe -> sg -> Ndo reads the process's tasks. IQs keeps
    # eligible tasks across /clear, and n1e links local agents to the owner's tasks folder.
    tasks_dir = _tasks_dir(config)
    files, _ = _agent_files(config, tasks_dir, metadata=True)
    # Claude keeps an agent in memory when its metadata write fails. A known
    # transcript without metadata could have any name, so the pool is unknown.
    # Claude makes an agent's task output (a link, or a regular file when the
    # link fails) before its transcript exists. Claude 2.1.330 task ids start
    # with a kind letter, and "a" is local_agent, so any a-prefixed entry is an agent.
    known = set(_agent_files(config, tasks_dir, metadata=False)[0])
    if tasks_dir is not None:
        try:
            known.update(entry.stem for entry in tasks_dir.glob('a*.output'))
        except OSError as exc:
            raise ValueError(_UNAVAILABLE) from exc
    if known - set(files):
        raise ValueError(_UNAVAILABLE)
    records = []
    for identifier, group in files.items():
        names = set()
        for path in group:
            meta, _ = _cached(path, _meta)
            kind, description = meta.get('agentType'), meta.get('description')
            if any(value is not None and not isinstance(value, str) for value in (kind, description)):
                raise ValueError(_UNAVAILABLE)
            names.add((kind, description))
        # /clear can copy the same sidecar. Count that name once and retain any distinct names.
        records.extend({'id': identifier, 'type': kind, 'description': description}
                       for kind, description in names)
    return records


def _agent_data(files):
    parsed = []
    for path in files:
        data, _ = _cached(path, _parse, incremental=True, span=_parse_span, persist='parse')
        parsed.append((path, data))
    parsed.sort(key=lambda item: (_stamp(item[1]['started']) is not None, _stamp(item[1]['started']) or 0))
    data = deepcopy(parsed[0][1])
    steps = []
    results, tool_ids = {}, set()
    data.update(tools=0, steps_cut=False)
    prompt = None
    meta = {}
    for path, part in parsed:
        if prompt is None and part['_has_prompt']:
            prompt = part['prompt']
        if part['_assistant']:
            data['model'] = part['model']
        if part['tokens'] is not None:
            data['tokens'] = part['tokens']
        if part['report'] is not None:
            data['report'] = part['report']
        data['ended'] = part['ended']
        data['tools'] += part['tools']
        data['steps_cut'] |= part['steps_cut']
        steps.extend(deepcopy(part['steps']))
        tool_ids.update(part['tool_ids'])
        results.update(part['_results'])
        meta_path = path.with_suffix('.meta.json')
        try:
            if meta_path.resolve().parent == path.parent:
                meta, _ = _cached(meta_path, _meta)
        except (OSError, ValueError, RecursionError, RuntimeError):
            pass
    for step in steps:
        if step['kind'] == 'tool' and step['id'] in results:
            step.update(results[step['id']], status='complete')
    data.update(prompt=prompt or '', steps=steps[-400:], tool_ids=tool_ids,
                steps_cut=data['steps_cut'] or len(steps) > 400)
    return data, meta


# A new background agent can run briefly before Claude links its output into the tasks folder.
LINK_GRACE = 10


def _entry(agent_id, files, now, notifications, since, members=None):
    data, meta = _agent_data(files)
    status, summary = notifications.get(agent_id, (None, None))
    start = _stamp(data['started'])
    if meta.get('stoppedByUser') or status == 'killed':
        state = 'stopped'
    elif status == 'failed':
        state = 'failed'
    elif meta.get('finished') or status == 'completed':
        state = 'finished'
    else:
        state = 'running' if since is not None and (start is None or start >= since - 5) else 'stopped'
        if (state == 'running' and members is not None and meta.get('requestShape') == 'background'
                and agent_id not in members and (start is None or now - start > LINK_GRACE)):
            # The live process holds this tasks folder open. A background agent it owns has an
            # output link there; without one, the agent belonged to another (dead) process.
            state = 'stopped'
        if state == 'stopped' and not summary:
            summary = 'Claude exited before this agent finished.'
    end = now if state == 'running' else _stamp(data['ended'])
    entry = {'id': agent_id, 'description': meta.get('description'), 'type': meta.get('agentType'),
             'model': data['model'] or meta.get('model') or meta.get('pickedEffortModel'),
             'effort': meta.get('effort'), 'background': meta.get('requestShape') == 'background',
             'state': state, 'started': data['started'], 'ended': None if state == 'running' else data['ended'],
             'seconds': int(end - start) if start is not None and end is not None else None,
             'tokens': data['tokens'], 'tools': data['tools'], 'depth': meta.get('spawnDepth', 1),
             'parent': None, 'summary': summary if state in ('failed', 'stopped') else None}
    return entry, data, meta


_REF_LIMIT = 1024
_TASK_STATES = {'completed': 'finished', 'failed': 'failed', 'killed': 'stopped'}
_SHELL_NOTICE = re.compile(
    r'<task-notification>\n<task-id>([a-z0-9]{6,32})</task-id>\n'
    r'<tool-use-id>([^<>\n]+)</tool-use-id>\n<output-file>([^\n]+)</output-file>\n'
    r'<status>(completed|failed|killed)</status>\n<summary>([^<]*)</summary>\n'
)


def _shell_completion(record):
    # Claude Code 2.1.332 stamps its shell completion at delivery. A prompt or
    # raw queue entry can carry the same text without the producer metadata.
    if record['type'] == 'attachment':
        attachment = record.get('attachment')
        if (not isinstance(attachment, dict) or attachment.get('type') != 'queued_command'
                or attachment.get('commandMode') != 'task-notification'):
            return None
        origin, text = attachment.get('origin'), attachment.get('prompt')
    elif record['type'] == 'user':
        origin, text = record.get('origin'), record['message'].get('content')
    else:
        return None
    if (not isinstance(origin, dict) or origin.get('kind') != 'task-notification'
            or origin.get('producer') != 'session-task' or not isinstance(text, str)
            or not text.endswith('\n</task-notification>')):
        return None
    match = _SHELL_NOTICE.match(text)
    if match is None:
        return None
    identifier, tool_id, output, status, summary = match.groups()
    return (identifier, tool_id, output), (_TASK_STATES[status], unescape(summary).strip()[:240],
                                          _stamp(record.get('timestamp')))


def _stopped_shell(result, parts, calls):
    """Read a successful local TaskStop result. Claude also returns data for a remote stop it could not confirm."""
    identifier, command, message = (result.get(key) for key in ('task_id', 'command', 'message'))
    if not all(isinstance(value, str) for value in (identifier, command, message)):
        return None
    if (len(parts) == 1 and not parts[0].get('is_error')
            and calls.get(parts[0]['tool_use_id']) == identifier
            and message.startswith(f'Successfully stopped task: {identifier} (')):
        return identifier, command
    return None


def _task_refs(text, refs, root):
    """Add each "<root>/<slug>/<uuid>/tasks" folder that text mentions to refs. These are the only folders
    _tasks_dir() can return, so a tab's folder is mentioned exactly when its path is in refs."""
    prefix = root + '/'
    start = 0
    while len(refs) < _REF_LIMIT and (index := text.find(prefix, start)) >= 0:
        start = index + len(prefix)
        slash = text.find('/', start)
        if slash <= start:
            continue
        rest = text[slash + 1:slash + 43]
        if rest[36:] == '/tasks' and _uuid(rest[:36]):
            refs.add(text[index:slash + 43])


def _task_scan(path, previous=None, *, root):
    """Index task starts, notifications and tasks-folder mentions once, then scan only appended lines.
    The index does not depend on the tab that asks, so all tabs of one project share one scan per file."""
    data = {'starts': {}, 'calls': {}, 'stop_calls': {}, 'shell_stops': {},
            'notifications': {}, 'completion_notices': {}, 'refs': set(), '_offset': 0}
    root_bytes = root.encode()
    with path.open('rb') as stream:
        size = stream.seek(0, 2)
        if previous is not None and size > previous[0][1]:
            old = previous[1]
            data = dict(old, starts=dict(old['starts']), calls=dict(old['calls']),
                        stop_calls=dict(old['stop_calls']), shell_stops=dict(old['shell_stops']),
                        notifications=dict(old['notifications']), completion_notices=dict(old['completion_notices']),
                        refs=set(old['refs']))
        stream.seek(data['_offset'])
        while True:
            data['_offset'] = stream.tell()
            line = stream.readline()
            if not line:
                break
            if root_bytes in line:
                _task_refs(line.decode('utf-8', errors='replace'), data['refs'], root)
            for record in _records([line]):
                if b'<task-notification>' in line and (completion := _shell_completion(record)) is not None:
                    key, state = completion
                    data['completion_notices'][key] = state
                message = record.get('message')
                content = message.get('content') if isinstance(message, dict) else None
                text = _text(content)
                if root in text:
                    _task_refs(text, data['refs'], root)
                if record['type'] == 'assistant' and isinstance(content, list):
                    for part in content:
                        if (isinstance(part, dict) and part.get('type') == 'tool_use'
                                and part.get('name') in ('Bash', 'Monitor', 'TaskStop') and isinstance(part.get('id'), str)):
                            inputs = part.get('input')
                            inputs = inputs if isinstance(inputs, dict) else {}
                            if part['name'] == 'TaskStop':
                                data['stop_calls'][part['id']] = inputs.get('task_id')
                                continue
                            command, description = inputs.get('command'), inputs.get('description')
                            data['calls'][part['id']] = {
                                'kind': 'monitor' if part['name'] == 'Monitor' else 'shell',
                                'command': command if isinstance(command, str) else None,
                                'description': description if isinstance(description, str) else None}
                if record['type'] != 'user':
                    continue
                _notifications(text, data['notifications'])
                result = record.get('toolUseResult')
                if not isinstance(result, dict):
                    continue
                parts = [
                    part for part in content if isinstance(part, dict)
                    and part.get('type') == 'tool_result' and isinstance(part.get('tool_use_id'), str)
                ] if isinstance(content, list) else []
                if result.get('task_type') == 'local_bash':
                    key = _stopped_shell(result, parts, data['stop_calls'])
                    ended = _stamp(record.get('timestamp'))
                    if key is not None and ended is not None:
                        data['shell_stops'][key] = ended
                    continue
                identifier = result.get('backgroundTaskId') or result.get('taskId')
                if not isinstance(identifier, str) or not re.fullmatch(r'[a-z0-9]{6,32}', identifier):
                    continue
                ids = [part['tool_use_id'] for part in parts]
                call = next((data['calls'][key] for key in ids if key in data['calls']), {})
                data['starts'][identifier] = dict(call, started=record.get('timestamp'), _call_ids=ids)
            if not line.endswith(b'\n'):
                break
    return data


def _task_path(tasks_dir, identifier):
    if (tasks_dir is None or not isinstance(identifier, str)
            or not re.fullmatch(r'[a-z0-9]{6,32}', identifier)):
        raise ValueError(_UNAVAILABLE)
    path = tasks_dir / f'{identifier}.output'
    if path.is_symlink() or path.resolve().parent != tasks_dir or not path.is_file():
        raise ValueError(_UNAVAILABLE)
    return path


def _monitor_span(path, previous, size):
    return min(size, 200)


def _monitor_footer(path):
    with path.open('rb') as stream:
        stream.seek(max(0, path.stat().st_size - 200))
        tail = stream.read(200).decode('utf-8', errors='replace').rstrip()
    match = re.search(r'(?:^|\n)(\[exited with code (-?\d+)\]|\[killed\])$', tail)
    if match is None:
        return None, None
    state = 'stopped' if match[1] == '[killed]' else 'finished' if int(match[2]) == 0 else 'failed'
    return state, match[1]


# Claude Code (2.1.332 to 2.1.337 checked) appends "\n[exited with code N]\n" or "\n[killed]\n" to a
# shell's output file when the shell ends, on every path: natural exit, TaskStop, x in /tasks, owner
# agent stop and Claude exit. The last three write no completion record. Claude appends "[killed]"
# when it asks for the kill, before the process exits, and a dying process can print after the
# footer. So the last footer in the tail counts only once no child of Claude holds the file.
_SHELL_FOOTER = re.compile(rb'\n\[(?:exited with code (-?\d+)|killed)\]\n')
_FOOTER_OVERLAP, _FOOTER_CHUNK = 64, 1 << 16
SHELL_KILLED = 'Stopped before it finished.'
_ended_shells = OrderedDict()


def _shell_span(path, previous, size):
    if previous is not None and size >= previous[0][1]:
        return size - max(0, previous[0][1] - _FOOTER_OVERLAP)
    return size


def _shell_footer(path, previous=None):
    """Find the last exit footer, scanning only bytes appended since the previous scan.

    A process that logs while it dies can write any amount after the footer, so a fixed tail is not enough."""
    end, offset = None, 0
    if previous is not None and path.stat().st_size >= previous[0][1]:
        end, offset = previous[1], previous[0][1]
    with path.open('rb') as stream:
        stream.seek(max(0, offset - _FOOTER_OVERLAP))
        buffer = b''
        while chunk := stream.read(_FOOTER_CHUNK):
            buffer = buffer[-_FOOTER_OVERLAP:] + chunk
            match = None
            for match in _SHELL_FOOTER.finditer(buffer):
                pass
            if match is not None:
                code = None if match[1] is None else int(match[1])
                end = (('stopped', SHELL_KILLED) if code is None else ('finished', None) if code == 0
                       else ('failed', f'Exited with code {code}.'))
    return end


def _shell_end(config, path, info, pids):
    """Read a shell's exit from Claude's output footer, confirmed by no child of Claude holding the file.

    Returns ((state, summary, ended), pids) or (None, pids) while the shell may still run. pids holds the
    owner's children, read once per listing. A confirmed end is final: output a dying process writes
    later does not bring the shell back."""
    key = str(path)
    with _lock:
        if key in _ended_shells:
            return _ended_shells[key], pids
    end, _ = _cached(path, _shell_footer, incremental=True, namespace='shell-footer', span=_shell_span)
    if end is None:
        return None, pids
    if pids is None:
        try:
            pids = task_process.children(config['owner_pid'])
        except (OSError, ValueError, KeyError):
            return None, pids
    if task_process.holds(config['owner_pid'], key, pids=pids) is not False:
        return None, pids
    with _lock:
        _ended_shells[key] = (*end, info.st_mtime)
        while len(_ended_shells) > CACHE_LIMIT:
            _ended_shells.popitem(last=False)
        return _ended_shells[key], pids


def _tasks(config, tasks_dir, files, now, since, *, include_finished=False, strict=False, watch=None):
    if tasks_dir is None:
        return []
    main = Path(config['transcript']).resolve()
    sources = {main: (None, True)}
    sources.setdefault(main.parent / f'{tasks_dir.parent.name}.jsonl', (None, False))
    # Only recent project transcripts may belong to this process. Inspect their
    # contents through the incremental index before admitting their task starts.
    if watch:
        watch(main.parent)
        watch(tasks_dir)
        watch(task_process.LEDGER)
    for path in _scan_files(main.parent, '*.jsonl', strict):
        try:
            if watch and _uuid(path.stem):
                watch(path)
            if _uuid(path.stem) and path.stat().st_mtime >= since:
                sources.setdefault(path, (None, False))
        except OSError:
            if strict:
                raise
    for identifier, group in files.items():
        for path in group:
            sources[path] = (identifier, False)
    # tasks_dir is always TASKS_TMP.resolve()/<slug>/<uuid>/tasks, so one scan per transcript and root
    # serves every tab of the project.
    starts, notifications, completion_notices, shell_stops, calls, scans = {}, {}, {}, {}, {}, []
    marker, root = str(tasks_dir), str(tasks_dir.parent.parent.parent)
    first = main.parent / f'{tasks_dir.parent.name}.jsonl'
    for path, (parent, in_scope) in sources.items():
        try:
            if watch:
                watch(path)
            scan, _ = _cached(path, lambda p, old: _task_scan(p, old, root=root),
                              incremental=True, namespace=('tasks', root), span=_task_span, persist='tasks')
            if parent is None and path not in (main, first) and marker not in scan['refs']:
                continue
            notifications.update(scan['notifications'])
            completion_notices.update(scan['completion_notices'])
            shell_stops.update(scan['shell_stops'])
            calls.update(scan['calls'])
            scans.append((scan, parent, in_scope))
        except FileNotFoundError:
            if strict and path != first:
                raise
        except (OSError, ValueError, RuntimeError):
            if strict:
                raise
    # A foreground call can start before /clear and become a background task
    # afterwards. Resolve call ids across all authorized process transcripts.
    for scan, parent, in_scope in scans:
        if parent is None and in_scope:
            notifications.update(scan['notifications'])
        for identifier, start in scan['starts'].items():
            call = next((calls[key] for key in start['_call_ids'] if key in calls), {})
            starts[identifier] = dict(start, **call, parent=parent,
                                      _scope=in_scope or starts.get(identifier, {}).get('_scope', False))
    result, seen, pids = [], set(), None
    ledger = task_process.stopped()
    for candidate in _scan_files(tasks_dir, '*.output', strict):
        try:
            identifier = candidate.stem
            seen.add(identifier)
            if watch:
                watch(candidate)
            start = starts.get(identifier)
            if start is None:
                # Claude makes an output file for every Bash call, so a foreground command can move to
                # the background. Only a start record (backgroundTaskId/taskId) makes it a background task.
                continue
            path = _task_path(tasks_dir, identifier)
            info = path.stat()
            kind = start.get('kind', 'shell')
            started = start.get('started')
            stamp = _stamp(started)
            stop_record = ledger.get(task_process.key(tasks_dir, identifier))
            if kind == 'monitor':
                (state, footer), _ = _cached(path, _monitor_footer, span=_monitor_span)
                status, summary = notifications.get(identifier, (None, None))
                state = state or _TASK_STATES.get(status, 'running')
                ended = info.st_mtime if footer else None
                summary = footer or summary
            else:
                output = str(path)
                keys = ((identifier, tool_id, output) for tool_id in start['_call_ids'])
                state, summary, ended = next((completion_notices[key] for key in keys if key in completion_notices),
                                             ('running', None, None))
                claude_stop = shell_stops.get((identifier, start.get('command')))
                if state == 'running' and claude_stop is not None and stamp is not None and claude_stop >= stamp:
                    state, summary, ended = 'stopped', 'Stopped by Claude.', claude_stop
                if state == 'running' and isinstance(stop_record, dict):
                    state, summary, ended = 'stopped', STOPPED_BY_TETHER, stop_record['ended']
                if state == 'running':
                    end, pids = _shell_end(config, path, info, pids)
                    if end is not None:
                        state, summary, ended = end
                        if state == 'stopped' and stop_record is not None:
                            summary = STOPPED_BY_TETHER
            if state == 'failed' and stop_record is not None:
                # Claude can record a signal from Tether as a failed exit, even on an older stop entry.
                state, summary = 'stopped', STOPPED_BY_TETHER
            if stamp is None:
                stamp = getattr(info, 'st_birthtime', info.st_ctime)
                started = datetime.fromtimestamp(stamp, timezone.utc).isoformat().replace('+00:00', 'Z')
            result.append({'id': identifier, 'kind': kind,
                           'description': start.get('description'), 'command': start.get('command'),
                           'state': state, 'started': started,
                           'ended': datetime.fromtimestamp(ended, timezone.utc).isoformat().replace('+00:00', 'Z') if ended is not None else None,
                           'seconds': int((ended if ended is not None else now) - stamp),
                           'parent': start.get('parent'), 'summary': summary if state in ('failed', 'stopped') else None,
                           '_scope': start['_scope'], '_output': path})
        except (OSError, ValueError, RuntimeError):
            if strict:
                raise
    result.extend(_monitors(config, tasks_dir, starts, notifications, ledger, seen, now, since,
                            include_finished=include_finished, strict=strict))
    result.sort(key=lambda item: _stamp(item['started']) or 0)
    return result


STOPPED_BY_TETHER = 'Stopped from Tether.'


def _monitors(config, tasks_dir, starts, notifications, ledger, seen, now, since, *, include_finished=False, strict=False):
    """Claude Code 2.1.325 writes no output file for a monitor; read its state from its process."""
    waiting = {identifier: start for identifier, start in starts.items()
               if start.get('kind') == 'monitor' and identifier not in seen
               and (start['_scope'] or start.get('parent') is not None or include_finished)}
    if not waiting:
        return []
    pids = None
    found = []
    for identifier, start in waiting.items():
        stamp = _stamp(start.get('started'))
        if stamp is None:
            if strict:
                raise ValueError('The monitor has no start time.')
            continue
        status, summary = notifications.get(identifier, (None, None))
        state = _TASK_STATES.get(status)
        if state is None:
            if since is None or stamp < since - 5:
                state, summary = 'stopped', 'Claude exited before this task finished.'
            else:
                if pids is None:
                    try:
                        pids = task_process.children(config['owner_pid'])
                    except (OSError, ValueError):
                        if strict:
                            raise
                        pids = []
                if strict and not start.get('command'):
                    raise ValueError('The monitor has no recorded command.')
                alive = task_process.running(config['owner_pid'], start, stamp, pids=pids)
                state, summary = ('running', None) if alive else ('finished', None)
        if task_process.key(tasks_dir, identifier) in ledger and state != 'running':
            state, summary = 'stopped', STOPPED_BY_TETHER
        found.append({'id': identifier, 'kind': 'monitor', 'description': start.get('description'),
                      'command': start.get('command'), 'state': state, 'started': start.get('started'),
                      'ended': None, 'seconds': int(now - stamp) if state == 'running' else None,
                      'parent': start.get('parent'), 'summary': summary if state in ('failed', 'stopped') else None,
                      '_scope': start['_scope'], '_output': None})
    return found


def _waiting_children(config, tasks, finished, since):
    waiting = defaultdict(lambda: {'shell': 0, 'monitor': 0})
    pids = None
    for task in tasks:
        parent, kind = task['parent'], task['kind']
        if parent not in finished or task['state'] != 'running':
            continue
        if kind == 'shell' or task['_output'] is not None:
            # An unfinished task record can outlive the Claude process that started it.
            stamp = _stamp(task['started'])
            if since is None or stamp is None or stamp < since - 5:
                continue
            if kind == 'monitor':
                if pids is None:
                    try:
                        pids = task_process.children(config['owner_pid'])
                    except (OSError, ValueError):
                        pids = []
                if not task_process.running(config['owner_pid'], task, stamp, pids=pids):
                    continue
        # _monitors already checked liveness for monitors without output.
        waiting[parent][kind] += 1
    return waiting


def _listing(config, *, limit=True, include_finished=False, strict=False, watch=None):
    result = {'main': {'model': None, 'context': None, 'title': None}, 'agents': [], 'tasks': []}
    since = _owner_since(config) if config.get('agent') == 'claude' else None
    if strict and since is None:
        raise ValueError('The agent process start could not be verified.')
    tasks_dir, by_fd = _tasks_source(config, since=since, strict=strict, watch=watch)
    if watch and tasks_dir:
        watch(tasks_dir)
    members = None
    if by_fd:
        try:
            members = {link.stem for link in _scan_files(tasks_dir, '*.output', strict) if link.is_symlink()}
        except OSError:
            if strict:
                raise
            members = None
    try:
        files, current = _agent_files(config, tasks_dir, strict=strict, watch=watch)
        flows, done = _workflow_files(config, since, strict=strict, watch=watch)
        files = {**flows, **files}
        current |= flows.keys()
        folder = _folder(config)
        if folder is None or (not folder.is_dir() and tasks_dir is None):
            return result
    except (OSError, ValueError, RuntimeError):
        if strict:
            raise
        return result
    notifications = {}
    try:
        main, _ = _cached(Path(config['transcript']), _main, incremental=True, span=_main_span, persist='main')
        result['main'] = {key: main[key] for key in ('model', 'context', 'title')}
        notifications = main['_notifications']
    except (OSError, ValueError):
        if strict:
            raise
    notifications = {**notifications, **{identifier: ('completed', None) for identifier in done}}
    now = time.time()
    candidates = {}
    for identifier, group in files.items():
        try:
            # A workflow agent has no output link in the tasks folder.
            entry, data, meta = _entry(identifier, group, now, notifications, since, None if identifier in flows else members)
        except (OSError, ValueError, UnicodeError, RecursionError):
            if strict:
                raise
            continue
        if identifier not in current and entry['state'] not in ('running', 'finished') and not include_finished:
            continue
        if identifier in flows:
            entry['can_stop'] = False
        candidates[identifier] = entry, data['tool_ids'], meta.get('toolUseId')

    sources = {identifier: group for identifier, group in files.items()
               if identifier in current or identifier in candidates}
    tasks = _tasks(config, tasks_dir, sources, now, since, include_finished=include_finished, strict=strict, watch=watch)
    # A waiting background agent can survive /clear. Resolve waiting before applying chat scope or limits.
    finished = {identifier for identifier, (entry, _, _) in candidates.items() if entry['state'] == 'finished'}
    waiting = _waiting_children(config, tasks, finished, since)
    owners, spawned = {}, {}
    for identifier, (entry, tool_ids, spawn_id) in candidates.items():
        if entry['state'] == 'finished' and identifier in waiting:
            start = _stamp(entry['started'])
            entry.update(state='running', ended=None, seconds=int(now - start) if start is not None else None,
                         waiting=waiting[identifier])
        if identifier not in current and entry['state'] != 'running' and not include_finished:
            continue
        result['agents'].append(entry)
        for tool_id in tool_ids:
            owners[tool_id] = identifier
        if isinstance(spawn_id, str):
            spawned[identifier] = spawn_id
    for entry in result['agents']:
        parent = owners.get(spawned.get(entry['id']))
        entry['parent'] = parent if parent != entry['id'] else None
    result['agents'].sort(key=lambda entry: (_stamp(entry['started']) is not None, _stamp(entry['started']) or 0))
    if limit:
        # A large workflow must not push an ordinary agent out: Stop looks it up here.
        ordinary = [entry['id'] for entry in result['agents'] if entry['id'] not in flows]
        cut = set(ordinary[:-40])
        result['agents'] = [entry for entry in result['agents'] if entry['id'] not in cut]
    shown = {item['id'] for item in result['agents']}
    for task in tasks:
        in_scope = task.pop('_scope')
        output = task.pop('_output')
        parent = task['parent']
        if parent in shown or (parent is None or parent in current) and (
                in_scope or include_finished or output is not None and task['state'] == 'running'):
            # Liveness checks use the full command. Bound it for the listing response.
            if task['command'] is not None:
                task['command'] = task['command'][:2000]
            result['tasks'].append(task)
    if limit:
        result['tasks'] = result['tasks'][-40:]
    return result


_CODEX_CALLS = ('function_call', 'custom_tool_call')
_CODEX_OUTPUTS = ('function_call_output', 'custom_tool_call_output')
_CODEX_STEPS = 400


def _codex_index(config, *, strict=False):
    thread, transcript = config.get('thread'), config.get('transcript')
    if config.get('pending_conversation') or not _uuid(thread) or not transcript:
        return None, {}
    children = defaultdict(list)
    try:
        with closing(codex_database()) as db:
            parent = db.execute('SELECT model FROM threads WHERE id=? AND rollout_path=?',
                                (thread, str(transcript))).fetchone()
            if parent is None:
                if strict:
                    raise ValueError('The Codex thread index has no matching rollout.')
                return None, {}
            rows = db.execute('''
                WITH RECURSIVE tree(id) AS (
                    VALUES (?)
                    UNION
                    SELECT e.child_thread_id FROM thread_spawn_edges e JOIN tree ON e.parent_thread_id=tree.id
                )
                SELECT e.parent_thread_id, t.id, t.rollout_path, t.model, t.reasoning_effort, t.tokens_used, e.status
                FROM tree JOIN thread_spawn_edges e ON e.child_thread_id=tree.id JOIN threads t ON t.id=tree.id
                WHERE tree.id != ?
            ''', (thread, thread))
            for parent_id, *row in rows:
                children[parent_id].append(row)
    except sqlite3.Error:
        if strict:
            raise
        return None, {}
    return parent[0], children


def _codex_text(payload, kind):
    content = payload.get('content')
    if not isinstance(content, list):
        return ''
    return '\n'.join(item['text'] for item in content if isinstance(item, dict)
                     and item.get('type') == kind and isinstance(item.get('text'), str))


def _codex_records(stream):
    for line in stream:
        # Leave a split write for the next poll.
        if not line.endswith(b'\n'):
            break
        for record in _records([line]):
            payload = record.get('payload')
            if isinstance(payload, dict):
                yield record, payload


def _codex_scan(path, previous=None):
    with path.open('rb') as stream:
        header_line = stream.readline()
        fingerprint = sha256(header_line).digest()
        if (previous is not None and os.fstat(stream.fileno()).st_size > previous[0][1]
                and previous[1]['_header'] == fingerprint):
            data = dict(previous[1])
            stream.seek(data['_next_offset'])
        else:
            header = next(_records([header_line]), {})
            meta = header.get('payload')
            if header.get('type') != 'session_meta' or not isinstance(meta, dict):
                raise ValueError(_UNAVAILABLE)
            source = meta.get('source')
            subagent = source.get('subagent') if isinstance(source, dict) else None
            spawn = subagent.get('thread_spawn') if isinstance(subagent, dict) else None
            if not isinstance(spawn, dict) or not _uuid(spawn.get('parent_thread_id')):
                raise ValueError(_UNAVAILABLE)
            # A fork's rollout starts with copied parent records, including turn and tool events.
            ordinal = meta.get('subagent_history_start_ordinal', 1)
            if type(ordinal) is not int or ordinal < 1:
                raise ValueError(_UNAVAILABLE)
            for _ in range(ordinal - 1):
                if not stream.readline().endswith(b'\n'):
                    raise ValueError(_UNAVAILABLE)
            data = dict(id=meta.get('id'), spawn=spawn, started=header.get('timestamp'),
                        turn=None, turn_started=None, ended=None, state=None, tools=0,
                        prompt='', report=None, steps=[], steps_cut=False,
                        _header=fingerprint, _history_end=stream.tell())
        data['_next_offset'] = stream.tell()
        steps = deque(dict(step) for step in data['steps'])
        calls = {step['id']: step for step in steps if step['kind'] == 'tool'}
        agent_path = data['spawn'].get('agent_path')
        parent_path = agent_path.rpartition('/')[0] if isinstance(agent_path, str) else None
        for record, payload in _codex_records(stream):
            data['_next_offset'] = stream.tell()
            kind = payload.get('type')
            if record['type'] == 'event_msg':
                turn = payload.get('turn_id')
                if kind == 'task_started' and isinstance(turn, str) and turn:
                    data.update(turn=turn, turn_started=record.get('timestamp'), state='running', ended=None, report=None)
                elif data['state'] == 'running' and turn == data['turn'] and kind in ('task_complete', 'turn_aborted'):
                    report = payload.get('last_agent_message')
                    data.update(state='finished' if kind == 'task_complete' else 'stopped', ended=record.get('timestamp'),
                                report=tool_details.bounded(report)[0] if isinstance(report, str) else data['report'])
            step = None
            if record['type'] == 'event_msg' and kind == 'item_completed':
                rows = [{'tool': row} for row in steps if row['kind'] == 'tool']
                if failed := tool_details.mark_item(rows, payload.get('item') or {}):
                    step = dict(failed, kind='tool')
                    data['tools'] += 1
            elif record['type'] != 'response_item':
                continue
            call = payload.get('call_id')
            if kind in _CODEX_CALLS and isinstance(call, str) and call:
                step = dict(tool_details.summary(payload), kind='tool')
                calls[call] = step
                data['tools'] += 1
            elif kind in _CODEX_OUTPUTS and isinstance(call, str) and call in calls:
                tool_details.mark_result([{'tool': calls[call]}], call, payload)
            elif kind == 'agent_message' and not data['prompt'] and parent_path and (
                    payload.get('author') == parent_path and payload.get('recipient') == agent_path):
                data['prompt'] = tool_details.bounded(_codex_text(payload, 'input_text'))[0]
            elif kind == 'message' and payload.get('role') == 'assistant':
                if content := _codex_text(payload, 'output_text'):
                    if payload.get('phase') == 'final_answer':
                        data['report'] = tool_details.bounded(content)[0]
                    else:
                        step = {'kind': 'text', 'text': tool_details.bounded(content, max_bytes=4000)[0]}
            if step is not None:
                steps.append(step)
                if len(steps) > _CODEX_STEPS:
                    old = steps.popleft()
                    if old['kind'] == 'tool' and calls.get(old['id']) is old:
                        del calls[old['id']]
                    data['steps_cut'] = True
        data['steps'] = list(steps)
        return data


def _codex_workers(config, *, strict=False, watch=None):
    model, children = _codex_index(config, strict=strict)
    thread = config.get('thread')
    files = {}
    parents = deque([thread]) if children else deque()
    home = paths.CODEX.resolve()
    roots = (home / 'sessions', home / 'archived_sessions')
    while parents:
        parent = parents.popleft()
        for identifier, path, worker_model, effort, tokens, status in children.get(parent, ()):
            if not _uuid(identifier) or identifier in files or not isinstance(path, str) or not path:
                continue
            try:
                if watch:
                    watch(path)
                path = Path(path).resolve(strict=True)
                if not any(path.is_relative_to(root) for root in roots) or not path.is_file():
                    continue
                data, _ = _cached(path, _codex_scan, incremental=True, namespace='codex-worker')
            except (OSError, ValueError, RuntimeError):
                if strict and status == 'open':
                    raise
                continue
            if data['id'] != identifier or data['spawn']['parent_thread_id'] != parent:
                continue
            files[identifier] = (path, data, worker_model, effort, tokens, status, parent if parent != thread else None)
            parents.append(identifier)
    return model, files


def _codex_entry(worker, now, since):
    _, data, model, effort, tokens, edge, parent = worker
    spawn = data['spawn']
    started = _stamp(data['started'])
    turn_started = _stamp(data['turn_started']) or started
    state, ended = data['state'], data['ended']
    if state in (None, 'running'):
        if edge == 'open' and since is not None and turn_started is not None and turn_started >= since - 5:
            state = 'running'
        else:
            state, ended = 'stopped', data['turn_started'] or data['started']
    end = now if state == 'running' else _stamp(ended)
    name = spawn.get('agent_path')
    return {'id': data['id'], 'description': (name.rsplit('/', 1)[-1] if isinstance(name, str) else '')
            or spawn.get('agent_nickname') or data['id'], 'type': spawn.get('agent_role') or 'worker',
            'model': model, 'effort': effort, 'background': False, 'state': state, 'started': data['started'],
            'ended': ended, 'seconds': max(0, int(end - started)) if end is not None and started is not None else None,
            'tokens': tokens, 'tools': data['tools'], 'depth': spawn.get('depth', 1), 'parent': parent,
            'summary': None, 'can_stop': False}


def _codex_worker(config, agent_id):
    if not _uuid(agent_id):
        raise ValueError(_UNAVAILABLE)
    _, files = _codex_workers(config)
    if agent_id not in files:
        raise ValueError(_UNAVAILABLE)
    return files[agent_id]


def listing(config, *, limit=True, strict=False, watch=None):
    if config.get('agent') != 'codex':
        return _listing(config, limit=limit, strict=strict, watch=watch)
    model, files = _codex_workers(config, strict=strict, watch=watch)
    now, since = time.time(), _owner_since(config) if files else None
    if strict and files and since is None:
        raise ValueError('The agent process start could not be verified.')
    entries = [_codex_entry(worker, now, since) for worker in files.values()]
    entries.sort(key=lambda entry: _stamp(entry['started']) or 0)
    result = {'main': {'model': model, 'context': None, 'title': None},
              'agents': entries[-40:] if limit else entries, 'tasks': []}
    if config.get('thread') is not None:
        result['thread'] = config['thread']
    return result


def detail(config, agent_id):
    if config.get('agent') == 'codex':
        worker = _codex_worker(config, agent_id)
        entry = _codex_entry(worker, time.time(), _owner_since(config))
        data = worker[1]
        return dict(entry, prompt=data['prompt'], steps=data['steps'], steps_cut=data['steps_cut'],
                    report=data['report'] if entry['state'] == 'finished' else None)
    try:
        _path(config, agent_id)
        entry = next((entry for entry in _listing(config, limit=False)['agents'] if entry['id'] == agent_id), None)
        if entry is None:
            raise ValueError(_UNAVAILABLE)
        data, _ = _agent_data(_files_of(config, agent_id))
    except (OSError, ValueError, RuntimeError) as exc:
        raise ValueError(_UNAVAILABLE) from exc
    entry.update(prompt=data['prompt'], steps=deepcopy(data['steps']),
                 report=data['report'] if entry['state'] == 'finished' else None)
    if data['steps_cut']:
        entry['steps_cut'] = True
    return entry


def tool(config, agent_id, call_id):
    if config.get('agent') == 'codex':
        path, data, *_ = _codex_worker(config, agent_id)
        if not call_id:
            raise ValueError('Choose a tool call.')
        try:
            with path.open('rb') as stream:
                if sha256(stream.readline()).digest() != data['_header']:
                    raise ValueError(_UNAVAILABLE)
                stream.seek(data['_history_end'])
                call, result = tool_details.codex_call(stream, call_id)
        except OSError as exc:
            raise ValueError(_UNAVAILABLE) from exc
        if call is None:
            raise ValueError('Tool call is no longer available.')
        return dict(tool_details.build(call, result), images=0)
    _path(config, agent_id)
    if not any(item['id'] == agent_id for item in _listing(config, limit=False)['agents']):
        raise ValueError(_UNAVAILABLE)
    if not call_id:
        raise ValueError('Choose a tool call.')
    call, result = None, None
    try:
        ordered = sorted(_files_of(config, agent_id), key=lambda path: _stamp(
            _cached(path, _parse, incremental=True, span=_parse_span, persist='parse')[0]['started']) or 0)
        for path in ordered:
            with path.open('rb') as stream:
                for record in _records(stream):
                    if record['type'] not in ('assistant', 'user') or record.get('isMeta'):
                        continue
                    content = record['message'].get('content')
                    if not isinstance(content, list):
                        continue
                    for part in content:
                        if not isinstance(part, dict):
                            continue
                        if part.get('type') == 'tool_use' and part.get('id') == call_id:
                            call = part
                        elif part.get('type') == 'tool_result' and part.get('tool_use_id') == call_id:
                            result = part
        if call is None:
            raise ValueError('Tool call is no longer available.')
    except OSError as exc:
        raise ValueError(_UNAVAILABLE) from exc
    return dict(tool_details.build(call, result), images=len(tool_details.images(result)))


def task(config, task_id):
    try:
        path = _task_path(_tasks_dir(config), task_id)
        entry = next((item for item in _listing(config, limit=False)['tasks'] if item['id'] == task_id), None)
        if entry is None:
            raise ValueError(_UNAVAILABLE)
        with path.open('rb') as stream:
            size = stream.seek(0, 2)
            stream.seek(max(0, size - 64 * 1024))
            output = stream.read(64 * 1024).decode('utf-8', errors='replace')
        return dict(entry, output=output, output_cut=size > 64 * 1024)
    except (OSError, ValueError, RuntimeError) as exc:
        raise ValueError(_UNAVAILABLE) from exc

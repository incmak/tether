"""Quiet, fail-open agent hook capture and read-only live state."""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import time


EVENTS = ('SessionStart', 'UserPromptSubmit', 'PreToolUse', 'PostToolUse',
          'PostToolUseFailure', 'PermissionRequest', 'PermissionDenied',
          'Notification', 'Stop', 'StopFailure', 'SubagentStart', 'SubagentStop',
          'SessionEnd', 'PostModelSwitch')
CODEX_EVENTS = ('SessionStart', 'SessionEnd', 'UserPromptSubmit', 'PreToolUse',
                'PostToolUse', 'PermissionRequest', 'Stop', 'Interrupt')
MODES = {'default': '', 'plan': '⏸ plan mode on', 'acceptEdits': '⏵⏵ accept edits on',
         'auto': '⏵⏵ auto mode on', 'dontAsk': 'dontAsk',
         'bypassPermissions': '⏵⏵ bypass permissions on'}
# Slow thinking/replies can take many minutes; bound missed turn events at 30m.
TURN_MAX_AGE = 1800
LINEAGE_DEPTH = 32
LINEAGE_HISTORY = 8
CLEAR_GAP = 60  # seconds from /clear ending one conversation to it starting the next (B1424)
LINEAGE_FRESH = 5  # seconds: a hook's own wrapper processes start this close to the hook
PROC = Path('/proc')
RESOLVING_EVENTS = ('PostToolUse', 'PostToolUseFailure', 'PermissionDenied')
TURN_EVENTS = ('Stop', 'StopFailure', 'UserPromptSubmit', 'SessionEnd', 'SessionStart')
REQUIRED_COMPLETION_EVENTS = ('PostToolUse', 'PostToolUseFailure', 'Stop', 'UserPromptSubmit', 'SessionEnd')
_completion_cache = (None, None)


def completion_hooks_configured(settings, script):
    """Cache the parsed settings. Check the script and interpreter on every call."""
    global _completion_cache
    try:
        with settings.open(encoding='utf-8') as stream:
            stamp = os.fstat(stream.fileno())
            key = (settings, script, stamp.st_mtime_ns, stamp.st_size)
            cached_key, data = _completion_cache
            if cached_key == key:
                return _has_completion_hooks(data, script)
            try:
                data = json.load(stream)
            except (ValueError, RecursionError):
                data = None
            after = os.fstat(stream.fileno())
            if (after.st_mtime_ns, after.st_size) != (stamp.st_mtime_ns, stamp.st_size):
                return False
    except OSError:
        return False
    _completion_cache = (key, data)
    return _has_completion_hooks(data, script)


def _has_completion_hooks(data, script):
    hooks = data.get('hooks') if isinstance(data, dict) else None
    if not isinstance(hooks, dict) or data.get('disableAllHooks', False) is not False:
        return False

    def matches(handler):
        if (not isinstance(handler, dict) or handler.get('type') != 'command'
                or not isinstance(handler.get('command'), str) or 'if' in handler or handler.get('once')):
            return False
        try:
            words = shlex.split(handler['command'])
            if len(words) == 3 and words[0] == '/usr/bin/env' and executable(words[0]):
                words = words[1:]
            if (len(words) != 2 or not re.fullmatch(r'python(?:3(?:\.\d+t?)?)?', Path(words[0]).name)
                    or not executable(words[0])):
                return False
            command_script = Path(words[1])
            # Managed installs use a current symlink, while Python may report the release path.
            return (command_script.is_absolute() and command_script.resolve() == script.resolve()
                    and command_script.is_file() and os.access(command_script, os.R_OK))
        except (OSError, RuntimeError, ValueError):
            return False

    for event in REQUIRED_COMPLETION_EVENTS:
        groups = hooks.get(event)
        if not isinstance(groups, list) or not any(
            isinstance(group, dict) and group.get('matcher', '') in ('', '*')
            and isinstance(group.get('hooks'), list) and any(matches(handler) for handler in group['hooks'])
            for group in groups
        ):
            return False
    return True


def executable(command):
    if os.path.isabs(command):
        return os.path.isfile(command) and os.access(command, os.X_OK)
    if '/' in command:
        return False
    resolved = shutil.which(command)
    return bool(resolved and os.path.isfile(resolved) and os.access(resolved, os.X_OK))


def valid_session(session):
    return isinstance(session, str) and re.fullmatch(r'[a-zA-Z0-9-]+', session)


def read_state(thread):
    """Read the hook record for a validated session ID."""
    import paths
    return json.loads((paths.CACHE / 'hooks' / (thread + '.json')).read_text())


def valid_process_identity(pid, started):
    return (type(pid) is int and pid > 1 and isinstance(started, str)
            and re.fullmatch(r'[0-9]+(?:\.[0-9]{6})?', started) is not None)


def valid_lineage(lineage):
    if not isinstance(lineage, list) or len(lineage) > LINEAGE_HISTORY:
        return False
    for item in lineage:
        if not isinstance(item, dict):
            return False
        at, chain = item.get('at'), item.get('chain')
        if (type(at) not in (int, float) or type(at) is float and not math.isfinite(at)
                or not isinstance(chain, list) or not 0 < len(chain) <= LINEAGE_DEPTH):
            return False
        if not all(isinstance(pair, list) and len(pair) == 2 and valid_process_identity(*pair) for pair in chain):
            return False
    return True


def _proc_stat(pid, proc):
    """(parent pid, start ticks) from /proc/PID/stat. The start ticks are what procinfo.start_ticks returns."""
    data = (proc / str(pid) / 'stat').read_bytes()
    fields = data[data.rindex(b')') + 2:].split()
    return int(fields[1]), fields[19].decode('ascii')


def process_lineage(proc=None):
    """[pid, start ticks] of the hook's ancestors, nearest first.

    The agent starts each hook through a new short-lived wrapper (Claude Code: `/bin/sh -c`). Leave out the leading
    ancestors that started less than LINEAGE_FRESH seconds before the hook, so one session keeps one chain across
    its events. macOS has no /proc: it records nothing (B570 limit; see the backlog)."""
    chain = []
    if sys.platform == 'darwin':
        return chain
    proc = PROC if proc is None else proc
    try:
        _, own = _proc_stat('self', proc)
        cut = int(own) - LINEAGE_FRESH * os.sysconf('SC_CLK_TCK')
        pid, fresh = os.getppid(), True
        for _ in range(2 * LINEAGE_DEPTH):
            if pid <= 1 or len(chain) >= LINEAGE_DEPTH:
                break
            parent, started = _proc_stat(pid, proc)
            if not valid_process_identity(pid, started):
                break
            fresh = fresh and int(started) >= cut
            if not fresh:
                chain.append([pid, started])
            pid = parent
    except (OSError, ValueError, IndexError, UnicodeDecodeError):
        pass  # Keep the pairs read before the process lookup failed.
    return chain


def update_lineage(state, now):
    lineage = state.get('lineage', [])
    if not valid_lineage(lineage):
        state.pop('lineage')
        lineage = []
    chain = process_lineage()
    if chain and (not lineage or chain != lineage[-1]['chain']):
        state['lineage'] = (lineage + [{'at': now, 'chain': chain}])[-LINEAGE_HISTORY:]


def claude_ancestor(proc=None):
    """[pid, start ticks] of the nearest ancestor that runs Claude Code, or None.

    process_lineage() cannot name it: it leaves out a Claude that started seconds ago."""
    proc = PROC if proc is None else proc
    try:
        pid = os.getppid()
        for _ in range(LINEAGE_DEPTH):
            if pid <= 1:
                break
            parent, started = _proc_stat(pid, proc)
            exe = Path(os.readlink(proc / str(pid) / 'exe'))
            if exe.name == 'claude' or exe.parent.name == 'versions':
                return [pid, started] if valid_process_identity(pid, started) else None
            pid = parent
    except (OSError, ValueError, IndexError, UnicodeDecodeError):
        pass
    return None


def link_cleared(folder, session, data, now):
    """After /clear, move this pane's helper records to the new conversation (B1424).

    One Claude process ends the old conversation with reason "clear", then starts the new one with source "clear".
    The note between the two hooks is named by the pane and that process. A resume, a new process or another pane
    moves nothing. Every failure moves nothing: the tab's helpers keep refusing the new conversation."""
    event, pane = data['hook_event_name'], os.environ.get('TMUX_PANE', '')
    if data.get('agent_id') or event not in ('SessionStart', 'SessionEnd') or not re.fullmatch(r'%[0-9]+', pane):
        return
    process = claude_ancestor()
    if process is None:
        return
    notes = folder / 'cleared'
    note = notes / f'{pane}-{process[0]}-{process[1]}.json'
    try:
        if event == 'SessionEnd' and data.get('reason') == 'clear':
            notes.mkdir(mode=0o700, parents=True, exist_ok=True)
            for old in notes.iterdir():
                try:
                    if old.stat().st_mtime < time.time() - CLEAR_GAP:
                        old.unlink()
                except OSError:
                    continue  # another pane's hook removed it
            temporary = note.with_suffix(f'.{os.getpid()}.tmp')
            try:
                with os.fdopen(os.open(temporary, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), 'w') as stream:
                    json.dump({'session': session, 'at': now}, stream)
                temporary.replace(note)
            finally:
                temporary.unlink(missing_ok=True)
            return
        try:
            if event != 'SessionStart' or data.get('source') != 'clear':
                return
            earlier = json.loads(note.read_text())
        finally:
            note.unlink(missing_ok=True)  # any other start or end makes a waiting note stale
        old, at = earlier['session'], earlier['at']
        if not valid_session(old) or old == session or not is_timestamp(at) or not 0 <= now - at <= CLEAR_GAP:
            return
        # The hook has 1 s and the record lock can be held longer: a detached process moves the records.
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'rebind', pane, old, session],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except FileNotFoundError:
        pass  # no /clear is waiting for this start
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(f'helper records not moved after /clear in {pane}: {exc!r}', file=sys.stderr)


def run_rebind(pane, old, new):
    """The detached step of link_cleared. It logs to the journal: no one reads its stderr."""
    try:
        _ensure_server_path()
        import helper_tabs
        helper_tabs.rebind(pane, old, new, subprocess.run)
    except Exception as exc:
        import syslog
        syslog.syslog(f'tether: helper records not moved after /clear in {pane}: {exc!r}')


def short(value):
    return ' '.join(value.split())[:160] if isinstance(value, str) else ''


def canonical_input(tool_input):
    return json.dumps(tool_input, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def is_timestamp(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def update_prompt_resolution(state, data, event, agent, now):
    if event in TURN_EVENTS and agent is None:
        state['turn_at'] = max(now, state.get('turn_at', 0))
    tool, tool_input = data.get('tool_name'), data.get('tool_input')
    if (event in RESOLVING_EVENTS and isinstance(tool, str) and isinstance(tool_input, dict)
            and (agent is None or isinstance(agent, str))):
        digest = hashlib.sha256(canonical_input(tool_input)).hexdigest()
        resolved = state.get('resolved', []) + [dict(tool=tool, digest=digest, agent=agent, at=now)]
        state['resolved'] = sorted(resolved, key=lambda item: item['at'])[-32:]


def _state_file(path):
    """One hook state file. Read through file_cache: do not change what this returns."""
    return json.loads(path.read_text())


def prompt_resolution(entry):
    """Read evidence of Claude hook activity and completed requests."""
    session = entry.get('thread')
    missing = (), float('-inf'), None
    if entry.get('agent') != 'claude' or entry.get('ambiguous') or not valid_session(session):
        return missing
    import file_cache
    import paths

    try:
        state = file_cache.read(paths.CACHE / 'hooks' / (session + '.json'), _state_file)
        if state.get('session_id') != session or state.get('agent', 'claude') != 'claude':
            return missing
        resolved = [item for item in state.get('resolved', []) if isinstance(item, dict)
                    and isinstance(item.get('tool'), str) and isinstance(item.get('digest'), str)
                    and re.fullmatch('[a-f0-9]{64}', item['digest'])
                    and 'agent' in item and (item['agent'] is None or isinstance(item['agent'], str))
                    and is_timestamp(item.get('at'))]
        turn = state.get('turn_at')
        seen_at = state.get('seen_at')
        if state.get('ended', False) is not False or not is_timestamp(seen_at):
            seen_at = None
        return resolved, turn if is_timestamp(turn) else float('-inf'), seen_at
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        return missing


def update_tasks(state, data, now):
    """Parent-scoped snapshots replace provisional Bash starts, including []."""
    if now < max(state.get('tasks_at', 0), state.get('reported_at', 0)):
        return
    event = data['hook_event_name']
    if event in ('Stop', 'StopFailure', 'SubagentStop'):
        tasks = data.get('background_tasks')
        if isinstance(tasks, list):
            previous = list(state.get('background_tasks', {}).values())
            captured = {}
            for item in tasks:
                if not isinstance(item, dict) or not short(item.get('id')):
                    continue
                task = {key: item[key][:1000] for key in
                        ('id', 'type', 'status', 'description', 'command', 'agent_type', 'name', 'server', 'tool')
                        if isinstance(item.get(key), str) and item[key]}
                old = next((old for old in previous if old['id'] == task['id']), None)
                if old is None and task.get('type') == 'shell' and task.get('command'):
                    old = next((old for old in previous if old['id'].startswith('pending:')
                                and old.get('command') == task['command']), None)
                task['started'] = old['started'] if old else now
                if old:
                    previous.remove(old)
                captured[task['id']] = task
            state['background_tasks'] = captured
            state['tasks_at'] = now
        crons = data.get('session_crons')
        if isinstance(crons, list):
            state['session_crons'] = [
                {key: item[key][:1000] for key in ('id', 'schedule', 'prompt')
                 if isinstance(item.get(key), str) and item[key]}
                | ({'recurring': item['recurring']} if isinstance(item.get('recurring'), bool) else {})
                for item in crons if isinstance(item, dict)]
    elif event == 'PreToolUse' and data.get('tool_name') == 'Bash':
        tool = data.get('tool_input')
        if isinstance(tool, dict) and tool.get('run_in_background') is True:
            identity = short(data.get('tool_use_id')) or str(now)
            task = {'id': 'pending:' + identity, 'type': 'shell', 'status': 'running', 'started': now}
            task.update({key: tool[key][:1000] for key in ('command', 'description')
                         if isinstance(tool.get(key), str) and tool[key]})
            state.setdefault('background_tasks', {}).setdefault(task['id'], task)
            state['tasks_at'] = now


def task_labels(tasks):
    counts = {}
    for task in tasks:
        kind = {'subagent': 'agent', 'teammate': 'agent'}.get(task.get('type'), task.get('type') or 'task')
        counts[kind] = counts.get(kind, 0) + 1
    return [f'{count} {kind if count == 1 else kind + "s"}'
            for kind, count in counts.items()]


def update(state, data, now):
    event, agent = data['hook_event_name'], data.get('agent_id')
    if event == 'PermissionRequest':
        state['permission_nonce'] = secrets.token_hex(16)
    if state.get('agent', 'claude') == 'claude':
        seen = state.get('seen_at')
        state['seen_at'] = max(now, seen) if is_timestamp(seen) else now
        update_prompt_resolution(state, data, event, agent, now)
    update_tasks(state, data, now)
    # Subagent tool context must not replace the main session's mode or effort.
    if not agent:
        if now >= state.get('settings_at', 0):
            if data.get('permission_mode') in MODES:
                state['mode'] = MODES[data['permission_mode']]
            state['settings_at'] = now
        effort = data.get('effort')
        if (now >= state.get('effort_at', 0) and isinstance(effort, dict)
                and effort.get('level') in ('low', 'medium', 'high', 'xhigh', 'max')):
            state['effort'] = effort['level']
            state['effort_at'] = now
    if event == 'Notification' and data.get('notification_type') not in ('permission_prompt', 'idle_prompt'):
        return
    # Settings changes cannot revive an old turn.
    if event == 'PostModelSwitch':
        return
    # Removing a unique agent id is independent of main-turn ordering.
    if event == 'SubagentStop':
        # B1368: a finished background agent hands its result back to the main agent, which starts a turn. So the
        # last Stop no longer proves that no turn runs. Claude 2.1.346 also sends SubagentStop for its own helpers
        # (an unknown id, no agent_type, no SubagentStart) after a main Stop; those keep the proof.
        if state.setdefault('agents', {}).pop(agent, None) is not None:
            state.pop('stop_at', None)
        return
    if now < state.get('reported_at', 0):
        return
    compact = event == 'SessionStart' and data.get('source') == 'compact'
    if not compact:
        state.setdefault('agents', {})
    if event == 'SubagentStart' and isinstance(agent, str):
        state['agents'][agent] = {'name': short(data.get('agent_type')) or agent, 'started': now}
    elif agent:
        return  # subagent completions must not end the parent's turn
    else:
        state['reported_at'] = now
        # B1654: Codex names the turn in each hook of a turn; its rollout names it in the end record.
        turn = short(data.get('turn_id'))
        if turn or event == 'UserPromptSubmit':
            state['turn_id'] = turn
        # B1368: proof that the main turn ended. Only a main-session Stop sets it; any other main event that can
        # start or continue a turn clears it. Claude's idle reminder does not clear it.
        if event == 'Stop':
            state['stop_at'] = now
        elif not (event == 'Notification' and data.get('notification_type') == 'idle_prompt'):
            state.pop('stop_at', None)
    if agent or event in ('SubagentStart', 'SubagentStop'):
        return
    if event in ('UserPromptSubmit', 'SessionStart', 'SessionEnd'):
        state.pop('denied', None)
    elif event == 'PermissionDenied':
        tool = data.get('tool_input')
        tool = tool if isinstance(tool, dict) else {}
        state['denied'] = {
            'tool': short(data.get('tool_name')),
            'description': short(tool.get('description')),
            'command': short(tool.get('command') or tool.get('url') or tool.get('file_path') or ''),
            'detail': next((short(tool.get(key)) for key in
                            ('command', 'file_path', 'pattern', 'query', 'description') if short(tool.get(key))), ''),
            'reason': short(data.get('reason')), 'at': now}
    if state.get('agent') == 'codex':
        if event in ('PostToolUse', 'Stop', 'Interrupt', 'UserPromptSubmit', 'SessionStart', 'SessionEnd') or (
                event == 'PreToolUse' and short(data.get('tool_use_id')) != state.get('approval_tool_use_id')):
            state.pop('approval', None)
            state.pop('approval_tool_use_id', None)
        if event == 'PermissionRequest':
            tool = data.get('tool_input')
            tool = tool if isinstance(tool, dict) else {}
            state['approval'] = {'tool': short(data.get('tool_name')),
                                 'text': short(tool.get('description')) or short(tool.get('command')), 'at': now}
            state['approval_tool_use_id'] = short(data.get('tool_use_id')) or next(reversed(state.get('tools', {})), '')
    if event == 'SessionStart':
        # Compaction continues the current turn and keeps its background tasks.
        state['ended'] = False
        if not compact:
            state.update(busy=False, waiting=False, tools={}, agents={})
            for key in ('background_tasks', 'session_crons', 'tasks_at'):
                state.pop(key, None)
    elif event == 'SessionEnd':
        state.update(ended=True, busy=False, waiting=False, tools={}, agents={})
    elif event == 'UserPromptSubmit':
        state.update(ended=False, busy=True, waiting=False, started=now, prompt_at=now, tools={})
    elif event in ('Stop', 'StopFailure', 'Interrupt') or (event == 'Notification' and data.get('notification_type') == 'idle_prompt'):
        state.update(busy=False, waiting=False, tools={})
    elif event == 'PermissionRequest' or (event == 'Notification' and data.get('notification_type') == 'permission_prompt'):
        state['waiting'] = True
    elif event == 'PreToolUse':
        state.update(busy=True, waiting=False)
        state.setdefault('started', now)
        tool = data.get('tool_input')
        tool = tool if isinstance(tool, dict) else {}
        state.setdefault('tools', {})[short(data.get('tool_use_id')) or short(data.get('tool_name'))] = {
            'title': short(data.get('tool_name')),
            **({'description': short(tool.get('description'))} if state.get('agent') != 'codex' else {}),
            'command': next((short(tool.get(key)) for key in ('command', 'description', 'file_path', 'pattern', 'query') if short(tool.get(key))), ''),
            'started': now}
    elif event in ('PostToolUse', 'PostToolUseFailure', 'PermissionDenied'):
        state['waiting'] = False
        tools = state.setdefault('tools', {})
        if event == 'PermissionDenied' and not data.get('tool_use_id'):
            for key in list(tools):
                if tools[key]['title'] == data.get('tool_name'):
                    tools.pop(key)
        else:
            tools.pop(short(data.get('tool_use_id')) or short(data.get('tool_name')), None)


def capture(data, now=None, agent='claude'):
    if (not isinstance(data, dict) or not valid_session(data.get('session_id'))
            or data.get('hook_event_name') not in (CODEX_EVENTS if agent == 'codex' else EVENTS)):
        return
    if (agent == 'claude' and data['hook_event_name'] == 'StopFailure'
            and data.get('error') in ('rate_limit', 'billing_error', 'account_on_hold')):
        try:
            from quota_notices import record
            text = data.get('last_assistant_message')
            text = text if isinstance(text, str) and text.strip() else 'Usage limit reached.'
            details = data.get('error_details')
            if isinstance(details, str) and details.strip() and details != text:
                text += '\n' + details
            record(agent, data['session_id'], text)
        except Exception:
            pass  # quota storage must not prevent lifecycle capture or fail the hook
    import contextlib
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)  # python -I omits the script's folder.
    import file_lock  # only the writer needs a process lock
    now = time.time() if now is None else now
    folder = Path(os.environ.get('MOBILE_TMUX_CACHE') or Path.home() / '.cache/mobile-tmux') / 'hooks'
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    session = data['session_id']
    target = folder / (session + '.json')
    if agent == 'claude' and data['hook_event_name'] == 'UserPromptSubmit' and not data.get('agent_id'):
        # B1368: mark the prompt before the writer lock. A capture that times out on the lock drops the event, and
        # the mark still shows that a turn started after the last Stop.
        try:
            mark = folder / (session + '.prompt')
            os.close(os.open(mark, os.O_CREAT | os.O_WRONLY, 0o600))
            os.utime(mark, (now, now))
        except OSError:
            pass
    if agent == 'claude':
        link_cleared(folder, session, data, now)
    # Atomic rename protects readers; a short lock also protects concurrent writers.
    with contextlib.ExitStack() as stack:
        # Give permission requests up to 0.5 s for the writer lock. Claude's hook timeout is 1 s.
        deadline = time.monotonic() + (.5 if data['hook_event_name'] == 'PermissionRequest' else .1)
        while True:
            try:
                stack.enter_context(file_lock.exclusive(folder / (session + '.lock'), blocking=False))
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                time.sleep(min(.005, remaining))
        try:
            state = json.loads(target.read_text())
        except (OSError, ValueError):
            state = {}
        if not isinstance(state, dict) or state.get('session_id') != session or state.get('agent', agent) != agent:
            state = {'session_id': session}
        state['agent'] = agent
        update(state, data, now)
        update_lineage(state, now)
        temporary = folder / (session + '.' + str(os.getpid()) + '.tmp')
        try:
            with os.fdopen(os.open(temporary, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), 'w') as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(state, stream)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)


def transcript_newer(path, reported):
    """A newer prompt or completed response invalidates a missed lifecycle event.

    Streaming/tool records are normal during a turn. Inspect only a bounded tail;
    transcript writes can lag hooks, so allow one second for the same event.
    """
    from datetime import datetime
    with open(path, 'rb') as stream:
        stream.seek(0, 2)
        start = max(0, stream.tell() - 65536)
        stream.seek(start)
        if start:
            stream.readline()
        for line in stream:
            try:
                record = json.loads(line)
                if (record.get('isSidechain') or record.get('isMeta') or record.get('isCompactSummary')
                        or record.get('isAutoCompactSummary')):
                    continue  # a compact summary continues the running turn
                message = record.get('message') or {}
                content = message.get('content')
                prompt = record.get('type') == 'user' and (isinstance(content, str) or
                         isinstance(content, list) and any(part.get('type') == 'text' for part in content if isinstance(part, dict)))
                done = record.get('type') == 'assistant' and message.get('stop_reason') in ('end_turn', 'stop_sequence')
                if (prompt or done) and datetime.fromisoformat(record['timestamp'].replace('Z', '+00:00')).timestamp() > reported + 1:
                    return True
            except (ValueError, TypeError, KeyError, AttributeError):
                continue
    return False


def finished_calls(path, agent=None):
    """Read tool calls that ended, from a bounded tail of a Claude transcript.

    Claude Code 2.1.358 denies some calls itself (its removal check, after two minutes without an answer) and runs no
    hook for that. The tool result in the transcript is then the only record. A call counts only when every call with
    the same tool and input has its result, so a finished twin never stands for a prompt that is still open.
    """
    from datetime import datetime
    calls, ended = {}, {}
    try:
        with open(path, 'rb') as stream:
            stream.seek(0, 2)
            start = max(0, stream.tell() - 262144)
            stream.seek(start)
            if start:
                stream.readline()
            lines = stream.readlines()
    except OSError:
        return []
    for line in lines:
        if b'"tool_use' not in line:
            continue
        try:
            record = json.loads(line)
            if record.get('type') not in ('assistant', 'user'):
                continue
            for part in record['message']['content']:
                if record['type'] == 'assistant' and part['type'] == 'tool_use':
                    calls[part['id']] = part['name'], hashlib.sha256(canonical_input(part['input'])).hexdigest()
                elif record['type'] == 'user' and part['type'] == 'tool_result':
                    ended[part['tool_use_id']] = datetime.fromisoformat(
                        record['timestamp'].replace('Z', '+00:00')).timestamp()
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            continue
    waiting = {call for identifier, call in calls.items() if identifier not in ended}
    return [dict(tool=call[0], digest=call[1], agent=agent, at=ended[identifier])
            for identifier, call in calls.items() if identifier in ended and call not in waiting]


def elapsed(started, now):
    seconds = max(0, int(now - started))
    return f'{seconds // 60}m {seconds % 60}s' if seconds >= 60 else f'{seconds}s'


def _newer_codex_event(tail, reported, turn=''):
    """True when a lifecycle record is newer than the hook report, or ends the reported turn.

    Rollout writes can lag the hook for the same event, so a time comparison allows one second.
    The end of `turn` needs no time: Codex does not reuse a turn id (B1654).
    """
    from datetime import datetime
    for line in tail.splitlines():
        try:
            record = json.loads(line)
            if record.get('type') == 'event_msg' and record['payload']['type'] in (
                    'task_started', 'task_complete', 'turn_aborted'):
                if turn and record['payload']['type'] != 'task_started' and record['payload'].get('turn_id') == turn:
                    return True
                stamp = datetime.fromisoformat(record['timestamp'].replace('Z', '+00:00')).timestamp()
                if stamp > reported + 1:
                    return True
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
    return False


def codex_transcript_newer(path, reported, turn='', *, parse_screen=None):
    """Read at most 256 KiB; only rollout lifecycle records invalidate hooks."""
    with open(path, 'rb') as stream:
        stream.seek(0, 2)
        start = max(0, stream.tell() - 262144)
        stream.seek(start)
        tail = stream.read(262144)
    if start:
        tail = tail.partition(b'\n')[2]
    return (parse_screen(_newer_codex_event, tail, reported, turn) if parse_screen
            else _newer_codex_event(tail, reported, turn))


def codex_live(entry, now=None, *, parse_screen=None):
    """Return trusted Codex lifecycle state, or let callers use their fallback."""
    if entry.get('ambiguous') or not valid_session(entry.get('thread')):
        return None
    import math
    now = time.time() if now is None else now
    try:
        state = read_state(entry['thread'])
        reported = state['reported_at']
        if (state['session_id'] != entry['thread'] or state.get('agent') != 'codex' or state.get('ended')
                or not math.isfinite(reported) or now < reported):
            return None
        tools = state.get('tools', {})
        started = state.get('started', reported)
        if not math.isfinite(started) or started > now:
            return None
        if any(not math.isfinite(tool['started']) or tool['started'] > now for tool in tools.values()):
            return None
        if state.get('busy') and not tools and now - reported > TURN_MAX_AGE:
            return None
        # An idle report already includes the turn end, so only a running turn needs the id.
        turn = state.get('turn_id', '') if state.get('busy') or state.get('waiting') else ''
        if entry.get('transcript') and codex_transcript_newer(entry['transcript'], reported, turn, parse_screen=parse_screen):
            return None
        tool = max(tools.values(), key=lambda item: item['started']) if tools else None
        return {'busy': bool(state.get('busy')), 'waiting': bool(state.get('waiting')),
                'approval': state.get('approval'), 'tool': tool, 'started': started}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def install_codex():
    """Add Tether hooks without changing existing groups or hook trust."""
    import shlex
    import stat
    import tempfile
    import paths
    path = paths.CODEX_HOOKS
    try:
        original = path.read_bytes()
        mode = stat.S_IMODE(path.stat().st_mode)
        data = json.loads(original)
    except FileNotFoundError:
        original, mode, data = None, 0o600, {}
    if not isinstance(data, dict) or not isinstance(data.get('hooks', {}), dict):
        raise ValueError('Codex hooks must contain a hooks object.')
    hooks = data.setdefault('hooks', {})
    command = shlex.join([sys.executable, '-I', str(Path(__file__).resolve()), 'codex'])
    added = []
    for event in CODEX_EVENTS:
        groups = hooks.get(event, [])
        if not isinstance(groups, list) or any(not isinstance(group, dict)
                or not isinstance(group.get('hooks'), list)
                or any(not isinstance(hook, dict) for hook in group['hooks']) for group in groups):
            raise ValueError('Codex hook groups must contain hook lists.')
        if any(hook.get('type') == 'command' and hook.get('command') == command
               for group in groups for hook in group['hooks']):
            continue
        # Codex caps Interrupt hooks at 3 seconds.
        hooks[event] = [*groups, {'hooks': [{'type': 'command', 'command': command, 'timeout': 3 if event == 'Interrupt' else 5}]}]
        added.append(event)
    if not added:
        return added
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write((json.dumps(data, indent=2) + '\n').encode())
        if original is not None:
            try:
                backup_fd = os.open(str(path) + '.before-tether', os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode)
            except FileExistsError:
                pass
            else:
                with os.fdopen(backup_fd, 'wb') as backup:
                    os.fchmod(backup.fileno(), mode)
                    backup.write(original)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return added


# Transcript records that Claude Code 2.1.346 writes after a turn's end while it waits on a background agent and
# no turn runs. A file-history-snapshot also counts when its snapshot is not newer than the turn's end: a new prompt
# writes a newer one. Any other record can belong to a new or continuing turn, so it keeps the tab Working.
WAIT_RECORDS = frozenset({'data-flow-records', 'tools-used'})
TAIL_BYTES = 256 * 1024


class TranscriptUnreadable(ValueError):
    """The transcript tail has a cut, unreadable or malformed record."""


def _iso_seconds(value):
    from datetime import datetime
    if not isinstance(value, str):
        raise TranscriptUnreadable('no timestamp')
    try:
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError as exc:
        raise TranscriptUnreadable('a bad timestamp') from exc
    if stamp.tzinfo is None:
        raise TranscriptUnreadable('no time zone')
    return stamp.timestamp()


def _record(line):
    try:
        record = json.loads(line)
    except ValueError as exc:
        raise TranscriptUnreadable('an unreadable record') from exc
    if not isinstance(record, dict):
        raise TranscriptUnreadable('not a record')
    return record


def _main_turn_end(record):
    return (isinstance(record, dict) and record.get('type') == 'system' and record.get('subtype') == 'turn_duration'
            and record.get('isSidechain') is False and not record.get('isMeta'))


def turn_ended_at(transcript, *, reply=True):
    """(ended, replied): the time of the transcript's last main turn end, when that turn left a background agent
    running and only wait records follow it, and the time of that turn's final main reply (its last assistant
    record before the turn end). replied is None when no reply lies in the last TAIL_BYTES, or with reply=False.

    Raise TranscriptUnreadable for a cut or unreadable record. Raise ValueError when the tail shows anything else:
    a prompt, a queued message, a tool result, a newer file snapshot, an unknown record, a turn end with no pending
    background agent, or no turn end in the last TAIL_BYTES."""
    with open(transcript, 'rb') as stream:
        size = stream.seek(0, os.SEEK_END)
        start = max(0, size - TAIL_BYTES)
        stream.seek(start)
        data = stream.read()
    if data and not data.endswith(b'\n'):
        raise TranscriptUnreadable('the last record is still being written')
    lines = data.split(b'\n')
    if start:
        lines = lines[1:]  # the first line is cut
    snapshots = []
    lines.reverse()
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        record = _record(line)
        kind = record.get('type')
        if kind in WAIT_RECORDS:
            continue
        if kind == 'file-history-snapshot' and isinstance(record.get('snapshot'), dict):
            snapshots.append(_iso_seconds(record['snapshot'].get('timestamp')))
            continue
        if _main_turn_end(record):
            pending = record.get('pendingBackgroundAgentCount')
            ended = _iso_seconds(record.get('timestamp'))
            if type(pending) is not int or pending < 1:
                raise ValueError('the turn left no background agent')
            if any(snapshot > ended for snapshot in snapshots):
                raise ValueError('a file snapshot after the turn end')
            return ended, (_last_reply(lines[index + 1:]) if reply else None)
        raise ValueError(f'{kind} record after the turn end')
    raise ValueError('no turn end in the transcript tail')


def _last_reply(lines):
    """The time of the turn's final reply: lines run newest first from the turn end, and the first main user or
    assistant record must be an assistant record. None when a user record or an earlier turn end comes first, or the
    tail has none: Tether cannot then tell which turn the reply belongs to."""
    for line in lines:
        if b'assistant' not in line and b'"user"' not in line and b'turn_duration' not in line:
            continue
        record = _record(line)
        if record.get('isSidechain') is True:
            continue
        if record.get('type') == 'assistant' and record.get('isSidechain') is False:
            return _iso_seconds(record.get('timestamp'))
        if record.get('type') in ('user', 'assistant') or _main_turn_end(record):
            return None
    return None


def claude_busy(entry, registry, now=None):
    """Whether Claude's registry status "busy" means a running main turn.

    Claude Code 2.1.346 keeps the registry (and `claude agents --json`) at "busy" after a turn ends while a
    background agent runs ("Waiting for N background agent(s) to finish"). The registry stamp does not move when
    a later turn starts in that wait. So the tab reads idle only when all of these prove that no turn runs (B1368):
    - Tether's hook state: the last main event is a Stop, strictly newer than the registry stamp, with no
      prompt mark at or after it (a prompt whose capture lost the lock still leaves the mark). A background agent
      that Tether saw start has no SubagentStop yet: its end hands a new turn back to the main agent.
    - The transcript: its tail ends with the main turn_duration record, which Claude Code writes after every
      Stop hook ran and none blocked, with only wait records after it.
    - The pair: that Stop belongs to that turn end. It comes after the turn's final reply (Claude runs the Stop
      hooks after it; a Stop that a hook blocked comes before the next reply) and not after the turn end.
    Anything else, or any read error, keeps the registry's busy. The answer is for display only: the live status
    adds backgroundWait from it (terminal_input.mark_background_wait). The state, discovery's busy and every close
    path keep the raw registry busy."""
    if not isinstance(registry, dict) or registry.get('status') != 'busy':
        return False
    thread, changed = entry.get('thread'), registry.get('statusUpdatedAt')
    if (entry.get('agent') != 'claude' or entry.get('ambiguous') or not valid_session(thread)
            or registry.get('sessionId') != thread or not is_timestamp(changed) or not entry.get('transcript')):
        return True
    now = time.time() if now is None else now
    since = changed / 1000
    try:
        state = read_state(thread)
        stopped = state.get('stop_at')
        if not (state['session_id'] == thread and state.get('agent', 'claude') == 'claude'
                and not state.get('ended') and state.get('busy') is False and not state.get('waiting')
                and not state.get('tools') and state.get('agents') and is_timestamp(stopped) and since < stopped <= now):
            return True
        import paths
        try:
            if os.stat(paths.CACHE / 'hooks' / (thread + '.prompt')).st_mtime >= stopped:
                return True
        except FileNotFoundError:
            pass
        ended, replied = turn_ended_at(entry['transcript'])
        return replied is None or not replied < stopped <= ended <= now
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return True


def with_effort(result, metrics, state=None):
    """Prefer the newer settings observation, then fall back to the screen."""
    from claude_usage import effort_level  # Only the server calls this. The standalone hook can run with python -I.

    state = state or {}
    level = effort_level(metrics)
    reported = metrics.get('reported_at')
    effort_at = state.get('effort_at')  # An older state file has no timestamp for its stored effort.
    if level is not None and (effort_at is None or (type(reported) in (int, float) and reported > effort_at)):
        return dict(result, effort=level)
    if 'effort' in state:
        return dict(result, effort=state['effort'])
    return result


def overlay(config, result, now=None, screen_read_at=None, *, metrics=None):
    """Keep the existing footer schema and screen fields outside hook coverage."""
    if config.get('agent') != 'claude' or config.get('ambiguous') or not valid_session(config.get('thread')):
        return result
    import ask_bridge
    bridge_waiting = ask_bridge.enabled() and ask_bridge.pending.attention(config)
    if bridge_waiting:
        result = dict(result, spinner=None, running=None)
    metrics = metrics or {}
    now = time.time() if now is None else now
    try:
        state = read_state(config['thread'])
        reported = state['reported_at']
        age = now - reported
        if state['session_id'] != config['thread'] or state.get('ended') or age < 0:
            return with_effort(result, metrics)
        merged = with_effort(dict(result), metrics, state)
        denied = state.get('denied')
        if (denied and denied['at'] > state.get('prompt_at', 0)
                and 0 <= now - denied['at'] <= TURN_MAX_AGE):
            name = f"{denied['tool']}({denied['detail']})" if denied['detail'] else denied['tool']
            notice = name + ' blocked by auto mode · /permissions'
            if denied['reason']:
                notice += ' · Auto mode: ' + denied['reason']
            notices = list(result.get('notices', []))
            for index, item in enumerate(notices):
                if re.search(r'blocked by auto mode', item, re.I):
                    notices[index] = notice
                    break
            else:
                notices.append(notice)
            merged['notices'] = notices
            merged['blocked'] = {
                'tool': denied['tool'], 'description': denied.get('description', ''),
                'command': denied.get('command', ''),
                'reason': re.sub(r'^Auto mode:\s*', '', denied['reason']).replace('[', '').replace(']', '').strip(),
                'at': denied['at']}
        if 'mode' in state:
            merged['mode'] = state['mode']
        # Shift+Tab has no hook. Only a later, explicitly parsed mode line wins;
        # an empty mode may mean a dialog or a clipped footer, not default mode.
        if ('mode' in state and result.get('mode') and screen_read_at is not None
                and screen_read_at > max(reported, state.get('settings_at', reported))):
            from footer import mode_key
            if mode_key(result['mode']) != mode_key(state['mode']):
                merged['mode'] = result['mode']
        tools = state.get('tools', {})
        lifecycle_fresh = bool(tools) or age <= TURN_MAX_AGE
        if lifecycle_fresh and config.get('transcript') and transcript_newer(config['transcript'], reported):
            lifecycle_fresh = False
        if lifecycle_fresh:
            merged['spinner'] = None
            merged['running'] = None
            if state.get('busy') and not state.get('waiting') and not bridge_waiting:
                merged['spinner'] = result.get('spinner')
                if merged['spinner'] is None:
                    merged['spinner'] = {'verb': 'Working…', 'detail': elapsed(state.get('started', reported), now)}
                if tools:
                    tool = max(tools.values(), key=lambda item: item['started'])
                    merged['running'] = {key: tool[key] for key in ('title', 'command')}
                    merged['running']['title'] = ((result.get('running') or {}).get('title')
                                                  or tool.get('description', '') or tool['title'])
                    merged['running']['elapsed'] = elapsed(tool['started'], now)
        tasks_at = state.get('tasks_at', reported)
        # A Stop list stays true until the next Stop, so a newer transcript does not expire it.
        tasks_fresh = now >= tasks_at and (bool(tools) or now - tasks_at <= TURN_MAX_AGE)
        if tasks_fresh and 'background_tasks' in state:
            tasks = list(state['background_tasks'].values())
            merged['tasks'] = task_labels(tasks)
            merged['task_details'] = [{key: task[key] for key in
                                      ('id', 'type', 'status', 'description', 'command', 'started')
                                      if task.get(key) is not None and task.get(key) != ''} for task in tasks]
        if 'session_crons' in state:
            # Jobs stay until the next Stop list, however long ago that was: a quiet job is still scheduled.
            import session_crons
            merged['crons'] = session_crons.summary(state['session_crons'], now)
        # Screen rows include the main agent and richer task details. They lack
        # hook IDs, so even fresh empty hooks cannot safely remove those rows.
        merged['agents'] = list(result.get('agents', []))
        if any(task.get('type') in ('subagent', 'teammate') for task in merged.get('task_details', [])):
            # The Stop list names each subagent and its task, and the task chip shows it.
            # Screen rows would show the same agents a second time.
            merged['agents'] = [row for row in merged['agents'] if row['main']]
            return merged
        screen_names = [row['name'] for row in merged['agents'] if not row['main']]
        for agent in state.get('agents', {}).values():
            if agent['name'] in screen_names:
                screen_names.remove(agent['name'])
            else:
                merged['agents'].append({'name': agent['name'], 'task': '', 'detail': elapsed(agent['started'], now), 'main': False})
        return merged
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return with_effort(result, metrics)


def crons(config, now=None, *, strict=False):
    """The session's cron jobs for the tab list, from the last Stop hook; [] when unknown or ended."""
    if config.get('agent') != 'claude' or config.get('ambiguous') or not valid_session(config.get('thread')):
        return []
    import file_cache
    import paths
    import session_crons
    try:
        state = file_cache.read(paths.CACHE / 'hooks' / (config['thread'] + '.json'), _state_file)
        if state.get('session_id') != config['thread'] or state.get('ended'):
            return []
        return session_crons.summary(state.get('session_crons'), time.time() if now is None else now)
    except FileNotFoundError:
        return []
    except (OSError, ValueError, TypeError, AttributeError):
        if strict:
            raise
        return []


# Claude Code replaces a hook's longer output with a file path and a 2,000-character preview (its hooks reference, 2.1.358).
CLAUDE_CONTEXT_LIMIT = 10000


def session_start_context(data, agent, env=os.environ):
    """(SessionStart text, {kind: rules} to mark as sent once the text is printed).

    The prompt hooks send their rules once per conversation (prompt_context.py, B74): a new, cleared or resumed
    conversation gets them again on its next prompt. A compacted one gets them here at once, because a compaction can
    happen in the middle of a long turn. They come from the saved records, so this stays fast.
    When the whole text is over Claude Code's limit, the browser note shrinks to its command and each block goes out
    only if it fits. A block left out is not marked, so the next prompt sends it."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)  # python -I omits the script's folder.
    import prompt_context
    rules = prompt_context.saved(data) if data.get('source') == 'compact' else {}
    prompt_context.forget(data)
    browser = short = ''
    if agent == 'claude' and env.get('TETHER_CDP_URL'):
        try:
            from agent_browser_cli import note, short_note
            browser, short = note(), short_note()
        except Exception:
            pass  # the rules still go out
    text = '\n\n'.join(part for part in (browser, *rules.values()) if part)
    if agent != 'claude' or len(text) <= CLAUDE_CONTEXT_LIMIT:
        return text, rules
    text, sent = short, {}
    for kind, rule in rules.items():
        longer = f'{text}\n\n{rule}' if text else rule
        if len(longer) <= CLAUDE_CONTEXT_LIMIT:
            text, sent[kind] = longer, rule
    return text, sent


def commit_gate_output(data):
    """The commit gate (commit_gate.py, B204) for a Bash call that names `git` and `commit`. It prints a deny only in
    enforce mode. Any error lets the commit through and leaves the rest of this hook as it was."""
    try:
        tool_input = data.get('tool_input') if isinstance(data, dict) else None
        command = tool_input.get('command') if isinstance(tool_input, dict) else None
        if (data.get('tool_name') != 'Bash' or not isinstance(command, str) or 'git' not in command
                or 'commit' not in command):
            return
        here = str(Path(__file__).resolve().parent)
        if here not in sys.path:
            sys.path.insert(0, here)  # python -I omits the script's folder.
        import commit_gate
        if commit_gate.candidate(data):
            out = commit_gate.hook(data)
            if out:
                print(out, flush=True)
    except Exception:
        pass  # the gate fails open


def _ensure_server_path():
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)  # python -I omits the script's folder.


def _agy_project_context(pane, project_cwd, tmux, *, session='', on_shared=None):
    """(rendered project text, deferred commit callback or None) for an agy SessionStart."""
    import backlog
    import groups
    import paths
    import projects
    import subprocess

    run = (lambda argv, **kw: tmux(*argv[1:])) if tmux is not None else subprocess.run
    shown = run([paths.TMUX, 'display-message', '-p', '-t', pane, '#{session_id}'],
                capture_output=True, text=True, timeout=3)
    if shown.returncode:
        return '', None
    session_id = shown.stdout.strip()
    if not session_id:
        return '', None
    pid = projects.session_project(session_id, run)[0]
    if pid is None:
        return '', None
    group = None
    try:
        g_session, g_info = groups.group_of_pane(pane, run)
        if g_info:
            group = {'pid': groups.context(g_session, g_info['id'], run), 'name': g_info['name']}
    except Exception:  # noqa: BLE001 - a broken group never drops the project context
        group = None
    backlog_project = None
    if project_cwd:
        try:
            backlog_project = backlog.project_name(project_cwd)
        except Exception:  # noqa: BLE001 - backlog lookup failure never drops project context
            backlog_project = None
    text, mark = projects.render_with_revision(pid, 'antigravity', group=group, backlog_project=backlog_project,
                                               include_shared=True, record_shared=False,
                                               session=session, pane=pane, on_shared=on_shared)
    if not text:
        return '', None

    def record_rev():
        run([paths.TMUX, 'set-option', '-p', '-t', pane, '@project_rev', mark],
            capture_output=True, text=True, timeout=3)

    return text, record_rev


def agy_hook_output(data, *, launch_dir, env=os.environ, tmux=None, base=None, find_agy=None, is_alive=None):
    """(protojson stdout string, deferred state-commit callbacks) for one agy hook event.

    Verifies the per-launch binding (pane, birth inode/modes, live agy pid+start, and
    conversation id) before reading or changing any context. Resolves the project folder
    from workspacePaths[0] or the pane, never data['cwd'] or secondary workspaces.
    Returns ('{}', []) on any refusal or non-applicable event.
    """
    _ensure_server_path()
    import agy_hooks

    if not isinstance(data, dict):
        return '{}', []
    event = data.get('hookEventName')
    cid = data.get('conversationId')
    if event not in agy_hooks.EVENTS or not valid_session(cid):
        return '{}', []
    launch = agy_hooks.verify_launch(
        launch_dir, cid=cid, env=env, tmux=tmux, base=base, find_agy=find_agy, is_alive=is_alive,
    )
    if launch is None:
        return '{}', []

    project_cwd = agy_hooks.resolve_project_cwd(data, launch['launch_dir'], launch['pane_cwd'])
    prompt = data.get('lastUserInput') if isinstance(data.get('lastUserInput'), str) else ''
    hook_data = {'session_id': cid, 'cwd': project_cwd, 'prompt': prompt}

    parts = []
    commits = []
    if event == 'SessionStart':
        import prompt_context

        parts.append(agy_hooks.hooks_workspace_note(launch['launch_dir'], has_mcp=launch.get('has_mcp', False)))
        commits.append(lambda d=hook_data: prompt_context.forget(d))
        if env.get('TETHER_CDP_URL'):
            try:
                from agent_browser_cli import agy_note
                browser_text = agy_note()
                if browser_text:
                    parts.append(browser_text)
            except Exception:  # noqa: BLE001 - fail open per builder
                pass
        try:
            proj_text, rev_commit = _agy_project_context(launch['pane'], project_cwd, tmux,
                                                         session=cid, on_shared=commits.append)
            if proj_text:
                parts.append(proj_text)
                if rev_commit is not None:
                    commits.append(rev_commit)
        except Exception:  # noqa: BLE001 - fail open per builder
            pass
    elif event == 'PreInvocation':
        inv = data.get('invocationNum', 0)
        # protojson omits default 0; follow-up tool invocations carry invocationNum >= 1.
        if type(inv) is not int or inv != 0:
            return '{}', []
        import autonomy
        import codex_level

        autonomy_commits = []
        try:
            text = autonomy.hook_text(hook_data, env=env, tmux=tmux, agent='antigravity', defer=autonomy_commits)
            if text:
                parts.append(text)
                commits.extend(autonomy_commits)
        except Exception:  # noqa: BLE001 - isolate builder failure and discard partial commits
            pass
        codex_commits = []
        try:
            text = codex_level.hook_text(hook_data, env=env, tmux=tmux, agent='antigravity', defer=codex_commits)
            if text:
                parts.append(text)
                commits.extend(codex_commits)
        except Exception:  # noqa: BLE001 - isolate builder failure and discard partial commits
            pass

    body = '\n\n'.join(part for part in parts if part)
    if not body:
        return '{}', []
    return json.dumps({'injectSteps': [{'systemMessage': {'systemMessage': body}}]}, allow_nan=False), commits


def _run_agy_hook(args):
    printed = False
    try:
        if len(args) != 2 or args[0] != '--launch' or not args[1]:
            print('{}', flush=True)
            return
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
        out, commits = agy_hook_output(data, launch_dir=args[1])
        print(out, flush=True)
        printed = True
        for commit in commits:
            try:
                commit()
            except Exception:  # noqa: BLE001 - never fail hook after output succeeded
                pass
    except Exception:  # noqa: BLE001 - agy hooks always fail open with {}
        if not printed:
            try:
                print('{}', flush=True)
            except Exception:
                pass


def main():
    if sys.argv[1:2] == ['agy']:
        _run_agy_hook(sys.argv[2:])
        return
    if sys.argv[1:2] == ['rebind'] and len(sys.argv) == 5:
        run_rebind(*sys.argv[2:])
        return
    if sys.argv[1:] == ['install-codex']:
        added = install_codex()
        print('Added Codex hooks: ' + ', '.join(added) if added else 'Codex hooks already installed.')
        sys.exit(0)
    try:
        agent = 'codex' if sys.argv[1:] == ['codex'] else 'claude'
        occurred = time.time()
        data = json.load(sys.stdin)
        capture(data, occurred, agent=agent)
        if agent == 'claude':
            commit_gate_output(data)
        if (agent == 'codex' and isinstance(data, dict) and valid_session(data.get('session_id'))
                and data.get('hook_event_name') == 'UserPromptSubmit'):
            _ensure_server_path()
            import autonomy
            print(autonomy.hook_output(data, agent='codex'))
        if (isinstance(data, dict) and valid_session(data.get('session_id'))
                and data.get('hook_event_name') == 'SessionStart'):
            context, rules = session_start_context(data, agent)
            if context:
                print(json.dumps({'hookSpecificOutput': {'hookEventName': 'SessionStart', 'additionalContext': context}}),
                      flush=True)
            import prompt_context
            for kind, text in rules.items():
                prompt_context.mark(data, kind, text)  # only after the text is out
    except Exception:
        pass  # hook errors must never print context or fail Claude Code


if __name__ == '__main__':
    main()

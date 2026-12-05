"""Check an idle Codex tab for background work before restart."""
from contextlib import ExitStack, closing
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time

import agents
import procinfo


class Unchecked(RuntimeError):
    """The available evidence could not be checked."""


_GONE = (FileNotFoundError, ProcessLookupError)
_START_SLACK_MS = 2000
_TURN_EVENTS = {'task_started', 'task_complete', 'turn_aborted'}
_RECORD_MARKERS = (b'task_started', b'task_complete', b'turn_aborted', b'Script ', b'"wait"', b'"exec"',
                   b'session_meta')
_YIELD = re.compile(r'Script running with cell ID (\S+)')
# Missing cells also render as Script failed, with the cell ID in the error body.
_TERMINAL_HEADERS = {'Script completed', 'Script failed', 'Script terminated'}
_CODE_CALLS = {('custom_tool_call', 'exec'): 'custom_tool_call_output',
               ('function_call', 'wait'): 'function_call_output'}


def _process_table():
    table = {}
    for pid in procinfo.pids():
        try:
            fields = procinfo.stat_fields(pid)
        except _GONE:
            continue
        table[pid] = int(fields[1]), fields[0]
    return table


def _daemon_pids(table, owner):
    for pid, (_, state) in table.items():
        if pid == owner or state == 'Z':
            continue
        try:
            if procinfo.comm(pid) == 'codex' and agents.is_codex_daemon_command(procinfo.argv(pid)):
                yield pid
        except _GONE:
            continue


def _environment(pid):
    return dict(item.split(b'=', 1) for item in procinfo.environ(pid) or () if b'=' in item)


def _has_tagged_parent(pid, table, tagged):
    seen = {pid}
    while (parent := table[pid][0]) in table and parent not in seen:
        if parent in tagged:
            return True
        seen.add(parent)
        pid = parent
    return False


def _thread_tree(db, thread):
    """The tab's thread and every subagent below it, at any depth and status: a daemon runs their terminals too."""
    rows = db.execute("""WITH RECURSIVE tree(id) AS (SELECT ? UNION
                             SELECT e.child_thread_id FROM thread_spawn_edges e JOIN tree ON e.parent_thread_id=tree.id)
                         SELECT id FROM tree""", (thread,))
    return {row[0].encode() for row in rows}


def _required_text(data, key):
    value = data[key]
    if not isinstance(value, str) or not value:
        raise ValueError(f'Invalid Codex {key}')
    return value


def _record(line):
    record = json.loads(line)
    kind = _required_text(record, 'type')
    stamp = datetime.fromisoformat(_required_text(record, 'timestamp'))
    if stamp.utcoffset() != timedelta(0) or not isinstance(record['payload'], dict):
        raise ValueError('Invalid Codex rollout record')
    return kind, record['payload'], int(stamp.timestamp() * 1000), record.get('ordinal')


def _held_rollouts(owner, stack):
    rollouts, opened = {}, set()
    for fd, target in sorted(procinfo.fd_targets(owner, strict=True), key=lambda item: item[1]):
        path = Path(target.removesuffix(' (deleted)'))
        if not path.name.startswith('rollout-') or path.suffix != '.jsonl' or target in opened:
            continue
        try:
            mode = procinfo.fd_flags(owner, fd) & os.O_ACCMODE
            if mode == os.O_RDONLY:
                continue
            if mode not in (os.O_WRONLY, os.O_RDWR):
                raise ValueError('Invalid access mode for a Codex rollout')
            stream = stack.enter_context(procinfo.open_fd_file(owner, fd))
        except FileNotFoundError:
            continue  # Codex closed this rollout after the listing: its thread unloaded.
        opened.add(target)
        first = stream.readline()
        if not first.endswith(b'\n'):
            continue  # The recorder has not written its first complete record yet.
        kind, meta, _, _ = _record(first)
        thread = _required_text(meta, 'id')
        if kind != 'session_meta' or thread in rollouts:
            raise ValueError('Invalid Codex rollout metadata')
        rollouts[thread] = meta, stream
    return rollouts


def _output_header(output):
    if isinstance(output, list) and output and isinstance(output[0], dict):
        output = output[0].get('text')
    if not isinstance(output, str):
        raise ValueError('Invalid Codex Code Mode output')
    return output.partition('\n')[0]


def _update_cells(payload, calls, cells):
    kind = _required_text(payload, 'type')
    output_kind = None
    if payload.get('namespace') in (None, '', 'functions'):
        output_kind = _CODE_CALLS.get((kind, payload.get('name')))
    if output_kind:
        calls[output_kind, _required_text(payload, 'call_id')] = payload
        return
    call = calls.pop((kind, payload.get('call_id')), None)
    if call is None:
        return
    header = _output_header(payload['output'])
    yielded = _YIELD.fullmatch(header)
    if call['name'] == 'exec':
        if yielded:
            cells[yielded[1]] = None
    elif yielded or header in _TERMINAL_HEADERS:
        cell = _required_text(json.loads(_required_text(call, 'arguments')), 'cell_id')
        if yielded:
            if cell != yielded[1]:
                raise ValueError('Codex wait returned a different cell ID')
            cells[cell] = None
        else:
            cells.pop(cell, None)


def _history(stream, meta, *, root, owner_bound, cell_bound):
    boundary = meta.get('subagent_history_start_ordinal')
    if boundary is not None and (type(boundary) is not int or boundary < 0):
        raise ValueError('Invalid Codex subagent history ordinal')
    active_turn = None
    started, matched = set(), False
    calls, cells = {}, {}
    has_records = False
    for line in stream:
        if not line.endswith(b'\n'):
            break
        if line.isspace():
            continue
        has_records = True
        if not any(marker in line for marker in _RECORD_MARKERS):
            continue
        kind, payload, stamp, ordinal = _record(line)
        if boundary is not None:
            if type(ordinal) is not int or ordinal < 0:
                raise ValueError('Missing or invalid Codex rollout ordinal')
            if ordinal < boundary:
                continue
        if kind == 'event_msg' and (event := _required_text(payload, 'type')) in _TURN_EVENTS:
            turn = _required_text(payload, 'turn_id')
            if event == 'task_started':
                if root and not matched:
                    started.add(turn)
                if stamp >= owner_bound:
                    active_turn = turn
            else:
                if turn in started:
                    matched = True
                    started.clear()
                if turn == active_turn and stamp >= owner_bound:
                    active_turn = None
        # An abort only terminates cells when CodeModeInterrupt is enabled.
        if kind == 'response_item' and cell_bound is not None and stamp >= cell_bound:
            _update_cells(payload, calls, cells)
    if root:
        if active_turn is not None:
            raise Unchecked('Codex history shows a running turn')
        if has_records and not matched:
            raise Unchecked('Codex history has no matching turn start and end')
    return active_turn, cells


def _subagent_name(meta):
    spawn = meta.get('source')
    if isinstance(spawn, dict):
        spawn = spawn.get('subagent')
    if isinstance(spawn, dict):
        spawn = spawn.get('thread_spawn')
    spawn = spawn if isinstance(spawn, dict) else {}
    name = meta.get('agent_nickname') or spawn.get('agent_nickname') or meta.get('agent_path') or spawn.get('agent_path')
    if name is not None and not isinstance(name, str):
        raise ValueError('Invalid Codex subagent name')
    return name or None


def _embedded_work(owner, thread, rollouts, children, work, now):
    owner_start = procinfo.start_ms(procinfo.start_ticks(owner), now=now)
    host_starts = []
    for pid, env in children.items():
        try:
            fields = procinfo.stat_fields(pid)
            if fields[0] == 'Z':
                continue
            sid = int(fields[3])
            if sid <= 0:
                raise ValueError('Invalid Codex child session ID')
            args = procinfo.argv(pid)
            # The bundled host has a full path ending in codex-code-mode-host.
            if b'--listen' in args and any(os.path.basename(arg) in (b'code-mode-host', b'codex-code-mode-host')
                                          for arg in args):
                host_starts.append(procinfo.start_ms(procinfo.start_ticks(pid), now=now))
            if sid == pid and b'CODEX_TOOL_CALL_ID' not in env:
                work['hooks'].append({'pid': pid, 'command': procinfo.comm(pid)})
        except _GONE:
            continue
    owner_bound = owner_start - _START_SLACK_MS
    cell_bound = max(owner_start, min(host_starts)) - _START_SLACK_MS if host_starts else None
    for thread_id, (meta, stream) in rollouts.items():
        active_turn, cells = _history(stream, meta, root=thread_id == thread,
                                      owner_bound=owner_bound, cell_bound=cell_bound)
        if active_turn is not None:
            work['subagents'].append({'thread': thread_id, 'name': _subagent_name(meta)})
        work['cells'].extend({'thread': thread_id, 'cell': cell} for cell in cells)


def _terminal_work(owner, roots, table):
    scopes, root_env = {}, {}
    for root, thread_ids in roots.items():
        if root != owner:
            root_env[root] = _environment(root)
        for pid in agents.descendants(root, table) - {root}:
            if table[pid][1] != 'Z':
                # The owner tree includes embedded subagents with their own thread IDs.
                scopes.setdefault(pid, thread_ids)

    tagged, children = {}, {}
    for pid, thread_ids in scopes.items():
        try:
            env = root_env[pid] if pid in root_env else _environment(pid)
            if env.get(b'CODEX_TOOL_CALL_ID') and (thread_ids is None or env.get(b'CODEX_THREAD_ID') in thread_ids):
                tagged[pid] = procinfo.comm(pid)
            if table[pid][0] == owner:
                children[pid] = env
        except _GONE:
            continue
    terminals = [{'pid': pid, 'command': tagged[pid]} for pid in sorted(tagged)
                 if not _has_tagged_parent(pid, table, tagged)]
    return terminals, children


def background_work(entry, *, table=None, now=None):
    """Check the process tree and embedded rollout writers. Call only when the tab is idle."""
    work = {'terminals': [], 'subagents': [], 'cells': [], 'hooks': []}
    try:
        owner, thread = entry['owner_pid'], entry['thread']
        table = _process_table() if table is None else table
        if owner not in table or table[owner][1] == 'Z':
            raise ProcessLookupError(owner)
        _environment(owner)
        with ExitStack() as stack:
            rollouts = _held_rollouts(owner, stack)
            roots = {owner: None}
            if thread not in rollouts:
                with closing(agents.codex_database()) as db:
                    # Preserve terminal checks for daemon clients and for legacy owner FDs.
                    rollout = agents.open_rollout(db, owner, strict=True)
                    if not rollout or rollout[0] != thread:
                        threads = _thread_tree(db, thread)
                        roots.update((pid, threads) for pid in _daemon_pids(table, owner))

            work['terminals'], children = _terminal_work(owner, roots, table)
            if thread in rollouts:
                _embedded_work(owner, thread, rollouts, children, work, time.time() if now is None else now)
    except (OSError, subprocess.SubprocessError, sqlite3.Error, ValueError, LookupError, TypeError, OverflowError) as exc:
        raise Unchecked('Could not check Codex background work.') from exc
    return work


def background_terminals(entry, *, table=None):
    """Return one process per tagged terminal subtree."""
    return background_work(entry, table=table)['terminals']

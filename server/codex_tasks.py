"""Check an idle Codex tab for background work before restart."""
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from uuid import UUID

import agents
import procinfo


class Unchecked(RuntimeError):
    """The available evidence could not be checked."""


_GONE = (FileNotFoundError, ProcessLookupError)
_START_SLACK_MS = 2000
_TURN_EVENTS = {'task_started', 'task_complete', 'turn_aborted'}
_OTHER_RECORDS = {'compacted', 'dynamic_tools_updated', 'inter_agent_communication',
                  'inter_agent_communication_metadata', 'realtime_item', 'retained_context',
                  'security_risk_score', 'session_meta', 'token_usage_record', 'turn_context', 'world_state'}
_YIELD = re.compile(r'Script running with cell ID (\S+)')
# Missing cells also render as Script failed, with the cell ID in the error body.
_TERMINAL_HEADERS = {'Script completed', 'Script failed', 'Script terminated'}
_ABORTED_TOOL = re.compile(r'aborted (?:before dispatch|by user after [0-9]+\.[0-9]s)')
_WAIT_PARSE_ERROR = 'failed to parse function arguments: '
_CODE_CALLS = {('custom_tool_call', 'exec'): 'custom_tool_call_output',
               ('function_call', 'wait'): 'function_call_output'}
_CLOSE_CALL = ('function_call', 'close_agent')
_TOOL_OUTPUTS = {'custom_tool_call_output', 'function_call_output'}


@dataclass
class _History:
    active_since: int | None
    cells: dict[str, int]
    uncertain_waits: set[str]
    closes: dict[str, int]
    last_stamp: int | float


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


def _is_tool_process(env):
    return bool(env.get(b'CODEX_TOOL_CALL_ID'))


def _has_tagged_parent(pid, table, tagged):
    seen = {pid}
    while (parent := table[pid][0]) in table and parent not in seen:
        if parent in tagged:
            return True
        seen.add(parent)
        pid = parent
    return False


def _thread_tree(db, thread):
    """Map the tab and all its descendants to their parent, regardless of edge status."""
    rows = db.execute("""WITH RECURSIVE tree(id) AS (SELECT ? UNION
                             SELECT e.child_thread_id FROM thread_spawn_edges e JOIN tree ON e.parent_thread_id=tree.id)
                         SELECT tree.id, e.parent_thread_id FROM tree
                         LEFT JOIN thread_spawn_edges e ON e.child_thread_id=tree.id""", (thread,))
    return dict(rows)


def _rollout_path(db, thread):
    row = db.execute('SELECT rollout_path FROM threads WHERE id=?', (thread,)).fetchone()
    return row[0] if row else None


def _writable_fd(pid, fd):
    mode = procinfo.fd_flags(pid, fd) & os.O_ACCMODE
    if mode == os.O_RDONLY:
        return False
    if mode not in (os.O_WRONLY, os.O_RDWR):
        raise ValueError('Invalid access mode for a Codex rollout')
    return True


def _daemon_holds_rollout(pid, user, path):
    try:
        if procinfo.uid(pid) != user:
            return False
        for fd, target in procinfo.fd_targets(pid, strict=True):
            if target != path:
                continue
            try:
                if _writable_fd(pid, fd) and procinfo.stat_fields(pid)[0] != 'Z':
                    return True
            except FileNotFoundError:
                continue  # Try any remaining matching descriptors.
    except _GONE:
        return False
    return False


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


def _rollout_meta(stream):
    first = stream.readline()
    if not first.endswith(b'\n'):
        raise Unchecked('Codex history has an incomplete record. Try again.')
    kind, meta, _, _ = _record(first)
    if kind != 'session_meta':
        raise ValueError('Invalid Codex rollout metadata')
    return _required_text(meta, 'id'), meta


def _held_rollouts(owner, stack):
    rollouts, opened = {}, set()
    for fd, target in sorted(procinfo.fd_targets(owner, strict=True), key=lambda item: item[1]):
        path = Path(target.removesuffix(' (deleted)'))
        if not path.name.startswith('rollout-') or path.suffix != '.jsonl' or target in opened:
            continue
        try:
            if not _writable_fd(owner, fd):
                continue
        except FileNotFoundError:
            continue  # Codex closed this rollout after the listing: its thread unloaded.
        stream = stack.enter_context(procinfo.open_fd_file(owner, fd))
        opened.add(target)
        thread, meta = _rollout_meta(stream)
        if thread in rollouts:
            raise ValueError('Invalid Codex rollout metadata')
        rollouts[thread] = meta, stream
    return rollouts


def _format_changed(reason, meta):
    return Unchecked(f'Codex history has {reason}. Codex {meta.get("cli_version") or "unknown"} '
                     'may have changed its format. Open the Codex tab to check its work.')


def _output_text(output):
    if isinstance(output, list) and output and isinstance(output[0], dict):
        output = output[0].get('text')
    return output if isinstance(output, str) else ''


def _closed_child(call, output):
    try:
        result = json.loads(output)
        if not isinstance(result, dict) or result.keys() != {'previous_status'}:
            return None
        status = result['previous_status']
        if isinstance(status, dict):
            valid = (status.keys() == {'completed'} and (status['completed'] is None
                                                        or isinstance(status['completed'], str))
                     or status.keys() == {'errored'} and isinstance(status['errored'], str))
        else:
            valid = status in ('pending_init', 'running', 'interrupted', 'shutdown', 'not_found')
        if valid:
            target = _required_text(json.loads(_required_text(call, 'arguments')), 'target')
            return str(UUID(target))
    except (ValueError, LookupError, TypeError):
        pass  # An error or an unrecognised result cannot prove a close.
    return None


def _update_tools(payload, stamp, meta, calls, cells, uncertain_waits, closes):
    kind = _required_text(payload, 'type')
    key = kind, payload.get('name')
    namespace = payload.get('namespace')
    output_kind = None
    if namespace in (None, '', 'functions'):
        output_kind = _CODE_CALLS.get(key)
    elif namespace == 'multi_agent_v1' and key == _CLOSE_CALL:
        output_kind = 'function_call_output'
    if output_kind:
        call_key = output_kind, _required_text(payload, 'call_id')
        if call_key in calls:
            raise _format_changed('a duplicate tool call ID', meta)
        calls[call_key] = payload
        return
    if kind not in _TOOL_OUTPUTS:
        return
    call = calls.pop((kind, payload.get('call_id')), None)
    output = _output_text(payload.get('output'))
    header = output.partition('\n')[0]
    yielded = _YIELD.fullmatch(header)
    terminal = header in _TERMINAL_HEADERS
    if call is None or call['name'] == 'close_agent':
        if yielded or terminal:
            raise _format_changed('a Code Mode output without a matching call', meta)
        if call is not None and (child := _closed_child(call, output)):
            # Only the result proves success. ItemCompleted can also report a failed close.
            closes[child] = max(stamp, closes.get(child, stamp))
        return
    if _ABORTED_TOOL.fullmatch(header):
        return  # Dispatcher cancellations do not collect a cell.
    if call['name'] == 'exec':
        if yielded:
            cells[yielded[1]] = stamp
        elif not terminal:
            raise _format_changed('an unrecognised Code Mode output', meta)
        return
    if header.startswith(_WAIT_PARSE_ERROR) or header == 'wait expects JSON arguments':
        return  # The handler returns these errors before dispatch.
    try:
        cell = _required_text(json.loads(_required_text(call, 'arguments')), 'cell_id')
    except (ValueError, LookupError, TypeError):
        if yielded or terminal:
            raise
        uncertain_waits.update(cells)  # Keep current cells pending if the target is unknown.
        return
    if yielded:
        if cell != yielded[1]:
            raise ValueError('Codex wait returned a different cell ID')
        cells[cell] = stamp
    elif terminal:
        cells.pop(cell, None)
        uncertain_waits.discard(cell)
    else:
        uncertain_waits.add(cell)


def _out_of_turn_context(payload, meta):
    if payload.get('type') != 'message':
        return False
    metadata = payload.get('internal_chat_message_metadata_passthrough')
    if not isinstance(metadata, dict):
        return False
    content = payload.get('content')
    if (not isinstance(content, list) or len(content) != 1 or not isinstance(content[0], dict)
            or content[0].get('type') != 'input_text' or not isinstance(content[0].get('text'), str)):
        return False
    kinds = metadata.get('content_item_kinds')
    role = payload.get('role')
    # Codex records these annotated fragments without starting a turn.
    return (role == 'user' and kinds in (['user.goal'], ['user.goal.omitted'])
            or role == 'developer' and meta.get('thread_source') == 'guardian_review'
            and kinds == ['guardian.followup_review_reminder'])


def _history(stream, meta):
    boundary = meta.get('subagent_history_start_ordinal')
    if boundary is not None and (type(boundary) is not int or boundary < 0):
        raise ValueError('Invalid Codex subagent history ordinal')
    active_turn = review_turn = turn_start = None
    review_delegate = None
    finished, uncertain_waits = set(), set()
    calls, cells, closes = {}, {}, {}
    last_stamp = float('-inf')
    for line in stream:
        if not line.endswith(b'\n'):
            raise Unchecked('Codex history has an incomplete record. Try again.')
        if line.isspace():
            continue
        kind, payload, stamp, ordinal = _record(line)
        if boundary is not None:
            if type(ordinal) is not int or ordinal < 0:
                raise ValueError('Missing or invalid Codex rollout ordinal')
            if ordinal < boundary:
                continue
        last_stamp = max(last_stamp, stamp)
        if kind == 'event_msg':
            event = _required_text(payload, 'type')
            if event in _TURN_EVENTS or 'turn_id' in payload:
                turn = _required_text(payload, 'turn_id')
                if event == 'task_started':
                    active_turn, turn_start = turn, stamp
                    if review_turn is not None and payload.get('root_turn_id') == review_turn:
                        review_delegate = turn
                    continue
                item = payload.get('item')
                item_type = item.get('type') if isinstance(item, dict) else None
                if event == 'item_completed' and item_type == 'EnteredReviewMode':
                    # /review starts a parent task without emitting a parent task_started.
                    review_turn, review_delegate = turn, None
                    turn_start = stamp
                elif turn == active_turn or turn == review_turn:
                    if event in _TURN_EVENTS:
                        finished.add(turn)
                        if turn == review_turn:
                            review_turn = None
                            if active_turn == review_delegate:
                                if active_turn is not None:
                                    finished.add(active_turn)
                                active_turn = None
                        if turn == active_turn:
                            active_turn = None
                elif (turn in finished and event == 'item_completed'
                      and (item_type == 'SubAgentActivity' and item.get('kind') == 'completed'
                           or item_type == 'CommandExecution' and item.get('source') == 'unified_exec_startup')):
                    # The async completion retains its original turn ID.
                    pass
                else:
                    raise _format_changed('events outside a known turn', meta)
        elif kind == 'response_item':
            if active_turn is None and review_turn is None and not _out_of_turn_context(payload, meta):
                raise _format_changed('records outside a known turn', meta)
            # A turn abort does not itself prove that a cell ended.
            _update_tools(payload, stamp, meta, calls, cells, uncertain_waits, closes)
        elif kind not in _OTHER_RECORDS:
            raise _format_changed('an unrecognised record type', meta)

    return _History(turn_start if active_turn or review_turn else None, cells, uncertain_waits, closes, last_stamp)


def _checked_history(history, meta, *, root, owner_bound):
    turn_start, cells = history.active_since, history.cells
    if history.uncertain_waits.intersection(cells):
        raise _format_changed('an unrecognised Code Mode wait output for a pending cell', meta)
    if root:
        # The screen decides whether the root is idle. A start from before this owner can be a crash leftover.
        if turn_start is not None and turn_start >= owner_bound:
            raise Unchecked('Codex history shows a running turn. Wait until it finishes, then try again.')
        return False, cells
    source = meta.get('source')
    has_parent = meta.get('parent_thread_id') or (isinstance(source, dict) and 'subagent' in source)
    if meta.get('subagent_history_start_ordinal') is None and has_parent and (turn_start is not None or cells):
        raise Unchecked('Tether cannot tell which thread owns work in this legacy Codex subagent history. '
                        'Open the Codex tab to check the parent and subagent.')
    if turn_start is not None and turn_start < owner_bound:
        raise Unchecked('Tether cannot tell whether an old Codex subagent turn still runs. '
                        'Ask Codex to check the subagent, then try again.')
    return turn_start is not None, cells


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


def _is_code_mode_host(args):
    if args and os.path.basename(args[0]) in (b'code-mode-host', b'codex-code-mode-host'):
        return True
    return any(arg == b'--listen' and value.startswith(b'grpc+stdio://') for arg, value in zip(args, args[1:]))


def _embedded_work(owner, thread, rollouts, held, parents, children, work, now):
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
            if _is_code_mode_host(args):
                host_starts.append(procinfo.start_ms(procinfo.start_ticks(pid), now=now))
            if sid == pid and not _is_tool_process(env):
                work['hooks'].append({'pid': pid, 'command': procinfo.comm(pid)})
        except _GONE:
            continue
    owner_bound = owner_start - _START_SLACK_MS
    cell_bound = max(owner_start, min(host_starts, default=owner_start))
    histories = {thread_id: _history(stream, meta) for thread_id, (meta, stream) in rollouts.items()}
    pending_cells = []
    for thread_id, history in histories.items():
        root = thread_id == thread
        parent = histories.get(parents.get(thread_id))
        if not root and thread_id not in held and parent is not None:
            if parent.closes.get(thread_id, float('-inf')) > history.last_stamp:
                continue
        meta = rollouts[thread_id][0]
        active_turn, cells = _checked_history(history, meta, root=root, owner_bound=owner_bound)
        if active_turn or cells:
            name = _subagent_name(meta) if thread_id != thread else None
            if active_turn:
                work['subagents'].append({'thread': thread_id, 'name': name})
            pending_cells.extend((stamp < cell_bound, {'thread': thread_id, 'name': name, 'cell': cell})
                                 for cell, stamp in cells.items())
    # Surface cells from the current runtime first. An older yield still needs a terminal wait.
    work['cells'] = [cell for _, cell in sorted(pending_cells, key=lambda pending: pending[0])]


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
            if _is_tool_process(env) and (thread_ids is None or env.get(b'CODEX_THREAD_ID') in thread_ids):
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
            held = set(rollouts)
            roots = {owner: None}
            with closing(agents.codex_database()) as db:
                if held:
                    if thread not in held:
                        raise Unchecked('Codex holds a subagent history but Tether could not find the root history writer. '
                                        'Try again after Codex finishes its work.')
                    parents = _thread_tree(db, thread)
                    for child_id in sorted(parents.keys() - {thread}):
                        path = _rollout_path(db, child_id)
                        if not path:
                            raise Unchecked('The Codex index has no subagent history for an indexed child. '
                                            'Ask Codex to check the subagent, then try again.')
                        try:
                            if child_id in held:
                                os.stat(path)
                                continue
                            stream = stack.enter_context(open(path, 'rb'))
                        except FileNotFoundError as exc:
                            raise Unchecked('An indexed Codex subagent history file is missing. '
                                            'Ask Codex to check the subagent, then try again.') from exc
                        recorded_id, meta = _rollout_meta(stream)
                        if recorded_id != child_id:
                            raise ValueError('Codex subagent rollout does not match its thread')
                        rollouts[child_id] = meta, stream
                else:
                    path = _rollout_path(db, thread)
                    user = procinfo.uid(owner)
                    # Another user's daemon cannot hold this user's rollout, and its descriptors are unreadable.
                    holders = [pid for pid in _daemon_pids(table, owner)
                               if path and _daemon_holds_rollout(pid, user, path)]
                    if not holders:
                        raise Unchecked('Tether could not find the Codex history writer. '
                                        'Try again after Codex finishes its work.')
                    threads = {thread_id.encode() for thread_id in _thread_tree(db, thread)}
                    roots.update((pid, threads) for pid in holders)

            work['terminals'], children = _terminal_work(owner, roots, table)
            if held:
                _embedded_work(owner, thread, rollouts, held, parents, children, work,
                               time.time() if now is None else now)
    except (OSError, subprocess.SubprocessError, sqlite3.Error, ValueError, LookupError, TypeError, OverflowError) as exc:
        raise Unchecked('Tether could not read the Codex process or history. Try again.') from exc
    return work


def background_terminals(entry, *, table=None):
    """Return one process per tagged terminal subtree."""
    return background_work(entry, table=table)['terminals']

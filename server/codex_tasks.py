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
from uuid import UUID

import agents
import procinfo


class Unchecked(RuntimeError):
    """The available evidence could not be checked."""


_GONE = (FileNotFoundError, ProcessLookupError)
_TURN_EVENTS = {'task_started', 'task_complete', 'turn_aborted'}
_OTHER_RECORDS = {'compacted', 'dynamic_tools_updated', 'inter_agent_communication',
                  'inter_agent_communication_metadata', 'realtime_item', 'retained_context',
                  'security_risk_score', 'session_meta', 'token_usage_record', 'turn_context', 'world_state'}
_YIELD = re.compile(r'Script running with cell ID (\S+)')
# Missing cells also render as Script failed, with the cell ID in the error body.
_TERMINAL_HEADERS = {'Script completed', 'Script failed', 'Script terminated'}
_ABORTED_TOOL = re.compile(r'aborted (?:before dispatch|by user after [0-9]+\.[0-9]s)')
_WAIT_PARSE_ERROR = 'failed to parse function arguments: '
_EXEC_CALL = ('custom_tool_call', 'exec')
_WAIT_CALL = ('function_call', 'wait')
_CLOSE_CALL = ('function_call', 'close_agent')
_TOOL_CALLS = {'function_call', 'custom_tool_call', 'local_shell_call', 'tool_search_call',
               'web_search_call', 'image_generation_call'}
_TOOL_OUTPUTS = {'custom_tool_call_output', 'function_call_output', 'tool_search_output'}
_OTHER_RESPONSES = {'additional_tools', 'message', 'agent_message', 'reasoning', 'compaction',
                    'compaction_summary', 'configuration_update', 'compaction_trigger', 'context_compaction'}
_TARGET_TOKEN = re.compile(r'[\w/-]+')
_INHIBITOR_REASON = b'Codex is running an active turn'


@dataclass
class _History:
    active: bool
    cells: dict[str, None]
    uncertain_waits: set[str]
    closes: dict[str, int]
    targets: dict[str, int]
    last_opaque_call: int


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
    return kind, record['payload'], record.get('ordinal')


def _rollout_meta(stream):
    first = stream.readline()
    if not first.endswith(b'\n'):
        raise Unchecked('Codex history has an incomplete record. Try again.')
    kind, meta, _ = _record(first)
    if kind != 'session_meta':
        raise ValueError('Invalid Codex rollout metadata')
    return _required_text(meta, 'id'), meta


def _held_rollouts(owner, stack):
    rollouts, opened = {}, set()
    for fd, target in sorted(procinfo.fd_targets(owner, strict=True), key=lambda item: item[1]):
        path = Path(target.removesuffix(' (deleted)'))
        if not path.name.startswith('rollout-') or path.suffix != '.jsonl' or target in opened:
            continue
        if not _writable_fd(owner, fd):
            continue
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


def _closed_child(arguments, output):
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
            target = _required_text(json.loads(arguments), 'target')
            return str(UUID(target))
    except (ValueError, LookupError, TypeError):
        pass  # An error or an unrecognised result cannot prove a close.
    return None


def _tool_key(payload):
    key = payload.get('type'), payload.get('name')
    namespace = payload.get('namespace')
    if key in (_EXEC_CALL, _WAIT_CALL) and namespace in (None, '', 'functions'):
        return key
    if key == _CLOSE_CALL and namespace == 'multi_agent_v1':
        return key
    return None


def _update_tools(payload, position, meta, calls, answered, cells, uncertain_waits, closes):
    kind = _required_text(payload, 'type')
    if kind in _TOOL_CALLS:
        call_id = payload.get('call_id')
        if kind == 'local_shell_call' and call_id is None:
            call_id = payload.get('id')  # Legacy shell serialization.
        if call_id is None and kind not in ('function_call', 'custom_tool_call'):
            return  # Built-in calls can carry their own result, without a separate call ID.
        if not isinstance(call_id, str) or not call_id:
            raise _format_changed('an invalid tool call ID', meta)
        if call_id in calls:
            raise _format_changed('a duplicate tool call ID', meta)
        key = _tool_key(payload)
        calls[call_id] = key, payload.get('arguments') if key in (_WAIT_CALL, _CLOSE_CALL) else None
        return
    if kind not in _TOOL_OUTPUTS:
        if kind not in _OTHER_RESPONSES:
            raise _format_changed('an unrecognised response item type', meta)
        return
    call_id = payload.get('call_id')
    if call_id not in calls:
        raise _format_changed('a tool output without a matching call', meta)
    key, arguments = calls[call_id]
    if key is None:
        return
    if kind != key[0] + '_output':
        raise _format_changed('a tool output of the wrong type', meta)
    if key == _EXEC_CALL and payload.get('name') == 'exec':
        return  # Code Mode notify() reuses the call ID and carries arbitrary text.
    if call_id in answered:
        raise _format_changed('a duplicate lifecycle tool output', meta)
    answered.add(call_id)
    output = _output_text(payload.get('output'))
    if key == _CLOSE_CALL:
        if child := _closed_child(arguments, output):
            # Only the result proves success. ItemCompleted can also report a failed close.
            closes[child] = position
        return
    header = output.partition('\n')[0]
    yielded = _YIELD.fullmatch(header)
    terminal = header in _TERMINAL_HEADERS
    if _ABORTED_TOOL.fullmatch(header):
        if key == _EXEC_CALL and header != 'aborted before dispatch':
            raise Unchecked('Tether cannot verify whether an interrupted Code Mode exec started a cell.')
        return  # Cancelling wait does not collect a cell.
    if key == _EXEC_CALL:
        if yielded:
            cells[yielded[1]] = None
        elif not terminal:
            raise _format_changed('an unrecognised Code Mode output', meta)
        return
    if header.startswith(_WAIT_PARSE_ERROR) or header == 'wait expects JSON arguments':
        return  # The handler returns these errors before dispatch.
    try:
        cell = _required_text(json.loads(arguments), 'cell_id')
    except (ValueError, LookupError, TypeError):
        if yielded or terminal:
            raise
        uncertain_waits.update(cells)  # Keep current cells pending if the target is unknown.
        return
    if yielded:
        if cell != yielded[1]:
            raise ValueError('Codex wait returned a different cell ID')
        cells[cell] = None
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


def _target_tokens(value):
    if isinstance(value, str):
        yield from (part.lower() for part in _TARGET_TOKEN.findall(value))
    elif isinstance(value, dict):
        yield from _target_tokens(list(value.values()))
    elif isinstance(value, list):
        for item in value:
            yield from _target_tokens(item)


def _tool_targets(payload):
    for key in ('arguments', 'input', 'action'):
        value = payload.get(key)
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                pass  # Custom tools and Code Mode may take raw text.
        yield from _target_tokens(value)


def _history(stream, meta, references=None):
    boundary = meta.get('subagent_history_start_ordinal')
    if boundary is not None and (type(boundary) is not int or boundary < 0):
        raise ValueError('Invalid Codex subagent history ordinal')
    active_turn = review_turn = None
    review_delegate = None
    finished, answered, uncertain_waits = set(), set(), set()
    calls, cells, closes, targets = {}, {}, {}, {}
    last_opaque_call = -1
    for position, line in enumerate(stream):
        if not line.endswith(b'\n'):
            raise Unchecked('Codex history has an incomplete record. Try again.')
        if line.isspace():
            continue
        kind, payload, ordinal = _record(line)
        if boundary is not None:
            if type(ordinal) is not int or ordinal < 0:
                raise ValueError('Missing or invalid Codex rollout ordinal')
            if ordinal < boundary:
                continue
        if kind == 'event_msg':
            event = _required_text(payload, 'type')
            if event in _TURN_EVENTS or 'turn_id' in payload:
                turn = _required_text(payload, 'turn_id')
                if event == 'task_started':
                    active_turn = turn
                    if review_turn is not None and payload.get('root_turn_id') == review_turn:
                        review_delegate = turn
                    continue
                item = payload.get('item')
                item_type = item.get('type') if isinstance(item, dict) else None
                if references and item_type == 'CollabAgentToolCall':
                    for token in _target_tokens(item.get('receiver_thread_ids')):
                        for target in references.get(token, ()):
                            targets[target] = position
                if event == 'item_completed' and item_type == 'EnteredReviewMode':
                    # /review starts a parent task without emitting a parent task_started.
                    review_turn, review_delegate = turn, None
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
            _update_tools(payload, position, meta, calls, answered, cells, uncertain_waits, closes)
            if references and payload['type'] in _TOOL_CALLS:
                for token in set(_tool_targets(payload)):
                    for target in references.get(token, ()):
                        targets[target] = position
                if _tool_key(payload) in (_EXEC_CALL, _WAIT_CALL) or payload.get('encrypted_function_args'):
                    # A cell can call an agent tool with a target computed at runtime.
                    last_opaque_call = position
        elif kind not in _OTHER_RECORDS:
            raise _format_changed('an unrecognised record type', meta)

    if any(key == _EXEC_CALL and call_id not in answered for call_id, (key, _) in calls.items()):
        raise _format_changed('a Code Mode exec without a matching output', meta)
    return _History(active_turn is not None or review_turn is not None, cells, uncertain_waits,
                    closes, targets, last_opaque_call)


def _checked_history(history, meta, *, root, held, retired):
    cells = {} if retired else history.cells
    if history.uncertain_waits.intersection(cells):
        raise _format_changed('an unrecognised Code Mode wait output for a pending cell', meta)
    if root and history.active:
        raise Unchecked('Codex history shows an open turn. Tether cannot verify that it ended.')
    source = meta.get('source')
    has_parent = meta.get('parent_thread_id') or (isinstance(source, dict) and 'subagent' in source)
    if not root and meta.get('subagent_history_start_ordinal') is None and has_parent and (history.active or cells):
        raise Unchecked('Tether cannot tell which thread owns work in this legacy Codex subagent history. '
                        'Open the Codex tab to check the parent and subagent.')
    if history.active and not held:
        raise Unchecked('Codex history shows an open subagent turn without a writer. '
                        'Ask Codex to check the subagent, then try again.')
    return history.active, cells


def _subagent_name(meta):
    spawn = _spawn_metadata(meta)
    name = meta.get('agent_nickname') or spawn.get('agent_nickname') or meta.get('agent_path') or spawn.get('agent_path')
    if name is not None and not isinstance(name, str):
        raise ValueError('Invalid Codex subagent name')
    return name or None


def _spawn_metadata(meta):
    spawn = meta.get('source')
    if isinstance(spawn, dict):
        spawn = spawn.get('subagent')
    if isinstance(spawn, dict):
        spawn = spawn.get('thread_spawn')
    return spawn if isinstance(spawn, dict) else {}


def _agent_references(rollouts, parents, root):
    references = {}
    for thread in parents.keys() - {root}:
        meta = rollouts[thread][0]
        names = {thread}
        try:
            parsed = UUID(thread)
        except ValueError:
            pass
        else:
            names.update((str(parsed), parsed.hex))
        path = meta.get('agent_path') or _spawn_metadata(meta).get('agent_path')
        if path:
            names.add(path)
            # Codex also accepts a path relative to the caller. Include all suffixes,
            # since the path in the stored metadata can predate a resumed agent.
            parts = path.strip('/').split('/')
            names.update('/'.join(parts[i:]) for i in range(1, len(parts)))
        for name in names:
            references.setdefault(name.lower(), set()).add(thread)
    return references


def _retired_cells(histories, parents, held, root):
    trees, ancestors = {}, {}
    for thread in parents.keys() - {root}:
        lineage, member = set(), thread
        while member != root:
            if member in lineage:
                raise ValueError('Cyclic Codex spawn edges')
            trees.setdefault(member, set()).add(thread)
            lineage.add(member)
            member = parents[member]
        ancestors[thread] = (lineage - {thread}) | {root}

    retired = set()
    for caller, history in histories.items():
        for closed, position in history.closes.items():
            if caller not in ancestors.get(closed, ()):
                continue
            tree = trees[closed]
            # V1 resume can also reload open descendants of a named ancestor.
            related = tree | (ancestors[closed] - {root})
            if history.last_opaque_call > position or any(history.targets.get(t, -1) > position for t in related):
                continue
            # Another rollout has no position comparable to the close. Opaque
            # calls inside the closed tree stopped with its Code Mode sessions.
            if any(related.intersection(other.targets)
                   or (owner not in tree and other.last_opaque_call >= 0)
                   for owner, other in histories.items() if owner != caller):
                continue
            retired.update(tree - held)
    return retired


def _is_turn_inhibitor(args):
    if not args:
        return False
    binary = os.path.basename(args[0])
    arguments = args[1:]
    if arguments[-1:] == [b'']:
        arguments = arguments[:-1]
    if binary == b'systemd-inhibit':
        prefix = [b'--what=idle', b'--mode=block', b'--who', b'codex', b'--why', _INHIBITOR_REASON]
        suffix = arguments[len(prefix):]
        return arguments[:len(prefix)] == prefix and suffix in ([b'sleep', b'2147483647'],
                                                               [b'--', b'sleep', b'2147483647'])
    return binary == b'gnome-session-inhibit' and arguments == [
        b'--inhibit', b'idle', b'--reason', _INHIBITOR_REASON, b'sleep', b'2147483647']


def _direct_work(owner, table, work):
    for pid, (parent, state) in table.items():
        if parent != owner or state == 'Z':
            continue
        try:
            fields = procinfo.stat_fields(pid)
            if fields[0] == 'Z' or int(fields[1]) != owner:
                continue
            sid = int(fields[3])
            if sid <= 0:
                raise ValueError('Invalid Codex child session ID')
            if _is_turn_inhibitor(procinfo.argv(pid)):
                work['turn'] = True
            elif sid == pid and not _is_tool_process(_environment(pid)):
                work['hooks'].append({'pid': pid, 'command': procinfo.comm(pid)})
        except _GONE:
            continue


def _embedded_work(thread, rollouts, held, parents, work):
    references = _agent_references(rollouts, parents, thread)
    histories = {thread_id: _history(stream, meta, references) for thread_id, (meta, stream) in rollouts.items()}
    retired = _retired_cells(histories, parents, held, thread)
    for thread_id, history in histories.items():
        root = thread_id == thread
        meta = rollouts[thread_id][0]
        active_turn, cells = _checked_history(history, meta, root=root, held=thread_id in held,
                                              retired=thread_id in retired)
        if active_turn or cells:
            name = _subagent_name(meta) if thread_id != thread else None
            if active_turn:
                work['subagents'].append({'thread': thread_id, 'name': name})
            work['cells'].extend({'thread': thread_id, 'name': name, 'cell': cell} for cell in cells)


def _terminal_work(owner, roots, table):
    scopes, root_env = {}, {}
    for root, thread_ids in roots.items():
        if root != owner:
            root_env[root] = _environment(root)
        for pid in agents.descendants(root, table) - {root}:
            if table[pid][1] != 'Z':
                # The owner tree includes embedded subagents with their own thread IDs.
                scopes.setdefault(pid, thread_ids)

    tagged = {}
    for pid, thread_ids in scopes.items():
        try:
            env = root_env[pid] if pid in root_env else _environment(pid)
            if _is_tool_process(env) and (thread_ids is None or env.get(b'CODEX_THREAD_ID') in thread_ids):
                tagged[pid] = procinfo.comm(pid)
        except _GONE:
            continue
    return [{'pid': pid, 'command': tagged[pid]} for pid in sorted(tagged)
            if not _has_tagged_parent(pid, table, tagged)]


def _check_untracked(*, daemon):
    if daemon:
        raise Unchecked('Tether cannot verify work in the Codex app-server from its terminal processes.')
    # /side can run in the background with no rollout. It can also run Code Mode
    # and invoke agent tools. The TUI inhibitor covers the displayed chat only.
    raise Unchecked('Tether cannot verify whether temporary Codex chats have active turns or Code Mode cells.')


def background_work(entry, *, table=None):
    """Check the process tree and embedded rollout writers. Call only when the tab is idle."""
    work = {'terminals': [], 'subagents': [], 'cells': [], 'hooks': []}
    try:
        owner, thread = entry['owner_pid'], entry['thread']
        table = _process_table() if table is None else table
        if owner not in table or table[owner][1] == 'Z':
            raise ProcessLookupError(owner)
        _environment(owner)
        _direct_work(owner, table, work)
        if work.get('turn'):
            return work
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

            work['terminals'] = _terminal_work(owner, roots, table)
            if held:
                _embedded_work(thread, rollouts, held, parents, work)
            if not any(work.values()):
                _check_untracked(daemon=not held)
    except (OSError, subprocess.SubprocessError, sqlite3.Error, ValueError, LookupError, TypeError, OverflowError) as exc:
        raise Unchecked('Tether could not read the Codex process or history. Try again.') from exc
    return work


def background_terminals(entry, *, table=None):
    """Return one process per tagged terminal subtree."""
    return background_work(entry, table=table)['terminals']

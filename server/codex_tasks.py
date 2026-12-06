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
    """The process or descriptor list needed to check the tab is unavailable."""


class _RolloutIssue(ValueError):
    """A user-readable reason that a rollout could not be verified."""


_RECORD_ERRORS = (ValueError, LookupError, TypeError, OverflowError, RecursionError)
_READ_ERRORS = (OSError, subprocess.SubprocessError, sqlite3.Error) + _RECORD_ERRORS
_GONE = (FileNotFoundError, ProcessLookupError)
_PARTIAL_RECORD = 'Codex history has an incomplete record. Try again.'
_PROCESS_UNREADABLE = 'Tether could not check one or more Codex background processes. Try again.'
_DAEMON_WRITER_UNREADABLE = 'Tether could not check a Codex app-server history writer. Try again.'
_UNTRACKED = 'Codex can run temporary side chats and reviewer threads that leave no history.'
_UNTRACKED_DAEMON = 'Tether cannot verify work in the Codex app-server from its terminal processes.'
_OPEN_ROOT_TURN = 'Codex history shows an open turn. Tether cannot verify that it ended.'
_CROSS_ROLLOUT_ORDER = 'Tether could not verify the order of Codex subagent work.'
_OVERRIDABLE_REASONS = frozenset({_UNTRACKED, _UNTRACKED_DAEMON, _OPEN_ROOT_TURN, _CROSS_ROLLOUT_ORDER})
_TURN_EVENTS = {'task_started', 'task_complete', 'turn_aborted'}
# Persisted EventMsg types in Codex 0.172, including legacy rollout events.
_OTHER_EVENTS = {'agent_message', 'agent_reasoning', 'agent_reasoning_raw_content', 'context_compacted',
                 'entered_review_mode', 'exited_review_mode', 'image_generation_end', 'item_completed',
                 'mcp_tool_call_end', 'patch_apply_end', 'sub_agent_activity', 'thread_goal_updated',
                 'thread_rolled_back', 'thread_settings_applied', 'token_count', 'user_message', 'web_search_end'}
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
    closes: dict[str, int]
    targets: dict[str, int]
    last_opaque_call: int
    problems: list[str]
    blocked: str | None


def _process_table():
    table = {}
    for pid in procinfo.pids():
        try:
            fields = procinfo.stat_fields(pid)
        except _GONE:
            continue
        table[pid] = int(fields[1]), fields[0]
    return table


def _daemon_pids(table, owner, uncertain):
    for pid, (_, state) in sorted(table.items()):
        if pid == owner or state == 'Z':
            continue
        try:
            if procinfo.comm(pid) == 'codex' and agents.is_codex_daemon_command(procinfo.argv(pid)):
                yield pid
        except _GONE:
            continue
        except _READ_ERRORS:
            uncertain.append(_PROCESS_UNREADABLE)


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
    parents = dict(rows)
    if any(not isinstance(key, str) or (key != thread and not isinstance(parent, str))
           for key, parent in parents.items()):
        raise ValueError('Invalid Codex spawn edges')
    return parents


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
    ordinal = record.get('ordinal')
    if 'ordinal' in record and (type(ordinal) is not int or ordinal < 0):
        raise ValueError('Invalid Codex rollout ordinal')
    return kind, record['payload'], ordinal


def _rollout_meta(stream):
    first = stream.readline()
    if not first.endswith(b'\n'):
        raise _RolloutIssue(_PARTIAL_RECORD)
    kind, meta, _ = _record(first)
    if kind != 'session_meta':
        raise ValueError('Invalid Codex rollout metadata')
    return _required_text(meta, 'id'), meta


def _rollout_thread(path):
    suffix = path.stem[-36:]
    return suffix if path.stem[-37:-36] == '-' and agents.UUID.fullmatch(suffix) else None


def _held_rollouts(owner, descriptors, stack, work, rollouts, writers, *, indexed_root=None):
    for fd, target in sorted(descriptors, key=lambda item: item[1]):
        path = Path(target.removesuffix(' (deleted)'))
        if not path.name.startswith('rollout-') or path.suffix != '.jsonl' or target in writers:
            continue
        try:
            if not _writable_fd(owner, fd):
                continue
            # The writer is evidence even when its file or metadata cannot be read.
            expected = indexed_root[1] if indexed_root and target == indexed_root[0] else _rollout_thread(path)
            writers[target] = expected
            stream = stack.enter_context(procinfo.open_fd_file(owner, fd))
            thread, meta = _rollout_meta(stream)
            if expected is not None and expected != thread:
                raise _format_changed('a thread ID that does not match its file name', meta)
            writers[target] = thread
            if thread in rollouts:
                work['uncertain'].append('Codex has more than one open history for a chat.')
            rollouts.setdefault(thread, []).append((meta, stream, target))
        except _RolloutIssue as exc:
            work['blocked'].append(str(exc))
        except _READ_ERRORS:
            work['blocked'].append('Tether could not read an open Codex history. Try again.')


def _format_changed(reason, meta):
    return _RolloutIssue(f'Codex history has {reason}. Codex {meta.get("cli_version") or "unknown"} '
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


def _update_tools(payload, position, meta, calls, answered, cells, closes):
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
            return 'Tether cannot verify whether an interrupted Code Mode exec started a cell.'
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
        raise _format_changed('an invalid Code Mode wait cell ID', meta) from None
    if yielded:
        if cell != yielded[1]:
            raise ValueError('Codex wait returned a different cell ID')
        cells[cell] = None
    elif terminal:
        cells.pop(cell, None)
    else:
        raise _format_changed('an unrecognised Code Mode wait output', meta)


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
        raise _format_changed('invalid subagent fork metadata', meta)
    active_turn = review_turn = None
    review_delegate = None
    finished, answered = set(), set()
    calls, cells, closes, targets = {}, {}, {}, {}
    last_opaque_call = -1
    problems, blocked = [], None
    try:
        for position, line in enumerate(stream):
            if not line.endswith(b'\n'):
                raise _RolloutIssue(_PARTIAL_RECORD)
            try:
                if line.isspace():
                    continue
                kind, payload, ordinal = _record(line)
                if boundary is not None:
                    if ordinal is None:
                        raise ValueError('Missing Codex rollout ordinal')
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
                    if event not in _TURN_EVENTS and event not in _OTHER_EVENTS:
                        raise _format_changed('an unrecognised event type', meta)
                elif kind == 'response_item':
                    if active_turn is None and review_turn is None and not _out_of_turn_context(payload, meta):
                        problems.append(str(_format_changed('records outside a known turn', meta)))
                    # A turn abort does not itself prove that a cell ended.
                    issue = _update_tools(payload, position, meta, calls, answered, cells, closes)
                    if issue:
                        problems.append(issue)
                    if references and payload['type'] in _TOOL_CALLS:
                        for token in set(_tool_targets(payload)):
                            for target in references.get(token, ()):
                                targets[target] = position
                        if _tool_key(payload) in (_EXEC_CALL, _WAIT_CALL) or payload.get('encrypted_function_args'):
                            # A cell can call an agent tool with a target computed at runtime.
                            last_opaque_call = position
                elif kind not in _OTHER_RECORDS:
                    raise _format_changed('an unrecognised record type', meta)
            except _RolloutIssue as exc:
                problems.append(str(exc))
            except _RECORD_ERRORS:
                problems.append(str(_format_changed('an unreadable or invalid record', meta)))

    except _RolloutIssue as exc:
        blocked = str(exc)
    except _READ_ERRORS:
        blocked = 'Tether could not finish reading a Codex history. Try again.'
    else:
        if any(key == _EXEC_CALL and call_id not in answered for call_id, (key, _) in calls.items()):
            problems.append(str(_format_changed('a Code Mode exec without a matching output', meta)))
    return _History(active_turn is not None or review_turn is not None, cells,
                    closes, targets, last_opaque_call, problems, blocked)


def _checked_history(history, meta, uncertain, *, root, held, retired):
    cells = {} if retired else history.cells
    if root and history.active:
        uncertain.append(_OPEN_ROOT_TURN)
    source = meta.get('source')
    has_parent = meta.get('parent_thread_id') or (isinstance(source, dict) and 'subagent' in source)
    if not root and meta.get('subagent_history_start_ordinal') is None and has_parent and (history.active or cells):
        uncertain.append('Tether cannot tell which thread owns work in this legacy Codex subagent history. '
                         'Open the Codex tab to check the parent and subagent.')
        return False, {}
    if not root and history.active and not held:
        uncertain.append('Codex history shows an open subagent turn without a writer. '
                         'Ask Codex to check the subagent, then try again.')
    return history.active and not root and held, cells


def _subagent_name(meta):
    spawn = _spawn_metadata(meta)
    for field, label in (('agent_nickname', 'name'), ('agent_path', 'path')):
        if any(value is not None and (not isinstance(value, str) or not value)
               for value in (meta.get(field), spawn.get(field))):
            raise _format_changed(f'an invalid subagent {label}', meta)
    return meta.get('agent_nickname') or spawn.get('agent_nickname') or meta.get('agent_path') or spawn.get('agent_path')


def _spawn_metadata(meta):
    spawn = meta.get('source')
    if isinstance(spawn, dict):
        spawn = spawn.get('subagent')
    if isinstance(spawn, dict):
        spawn = spawn.get('thread_spawn')
    return spawn if isinstance(spawn, dict) else {}


def _agent_references(rollouts, parents, root):
    references = {}
    for thread in sorted(parents.keys() - {root}):
        names = {thread}
        try:
            parsed = UUID(thread)
        except ValueError:
            pass
        else:
            names.update((str(parsed), parsed.hex))
        for meta, _, _ in rollouts.get(thread, ()):
            path = meta.get('agent_path') or _spawn_metadata(meta).get('agent_path')
            if isinstance(path, str) and path:
                names.add(path)
                # Codex accepts paths relative to the caller. Include all suffixes,
                # since the stored path can predate a resumed agent.
                parts = path.strip('/').split('/')
                names.update('/'.join(parts[i:]) for i in range(1, len(parts)))
        for name in names:
            references.setdefault(name.lower(), set()).add(thread)
    return references


def _retired_cells(histories, parents, held, root, uncertain):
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
            candidates = tree - held
            if not any(member in histories and histories[member].cells for member in candidates):
                continue
            # V1 resume can also reload open descendants of a named ancestor.
            related = tree | (ancestors[closed] - {root})
            if history.last_opaque_call > position or any(history.targets.get(t, -1) > position for t in related):
                continue
            # Another rollout has no position comparable to the close. Opaque
            # calls inside the closed tree stopped with its Code Mode sessions.
            if any(related.intersection(other.targets)
                   or (owner not in tree and other.last_opaque_call >= 0)
                   for owner, other in histories.items() if owner != caller):
                uncertain.append(_CROSS_ROLLOUT_ORDER)
                continue
            retired.update(candidates)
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


def _work_command(pid, uncertain):
    try:
        return procinfo.comm(pid)
    except _GONE:
        raise  # A process that exited no longer supplies positive evidence.
    except OSError:
        uncertain.append(_PROCESS_UNREADABLE)
        return 'unknown'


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
                work['hooks'].append({'pid': pid, 'command': _work_command(pid, work['uncertain'])})
        except _GONE:
            continue
        except _READ_ERRORS:
            work['uncertain'].append(_PROCESS_UNREADABLE)


def _embedded_work(thread, rollouts, held, parents, work):
    uncertain = work['uncertain']
    references = _agent_references(rollouts, parents, thread)
    histories = []
    for thread_id, files in rollouts.items():
        for meta, stream, _ in files:
            name = None
            if thread_id != thread:
                try:
                    name = _subagent_name(meta)
                except _RolloutIssue as exc:
                    work['blocked'].append(str(exc))
            try:
                history = _history(stream, meta, references)
            except _RolloutIssue as exc:
                work['blocked'].append(str(exc))
                continue
            uncertain.extend(history.problems)
            if history.blocked:
                work['blocked'].append(history.blocked)
            histories.append((thread_id, meta, history, name))
    # A missing or incomplete rollout may contain a later reopen. It cannot
    # prove that a close accounts for a recorded cell.
    retired = set()
    if not uncertain and not work['blocked']:
        try:
            retired = _retired_cells({key: history for key, _, history, _ in histories},
                                     parents, held, thread, uncertain)
        except _READ_ERRORS:
            uncertain.append('Tether could not verify the Codex subagent tree. Try again.')
    for thread_id, meta, history, name in histories:
        root = thread_id == thread
        active_turn, cells = _checked_history(history, meta, uncertain, root=root, held=thread_id in held,
                                              retired=thread_id in retired)
        if active_turn:
            subagent = {'thread': thread_id, 'name': name}
            if subagent not in work['subagents']:
                work['subagents'].append(subagent)
        work['cells'].extend({'thread': thread_id, 'name': name, 'cell': cell} for cell in cells)


def _terminal_work(roots, table, uncertain):
    scopes = {}
    for root, thread_ids in roots.items():
        for pid in agents.descendants(root, table) - {root}:
            if table[pid][1] != 'Z':
                # The owner tree includes embedded subagents with their own thread IDs.
                scopes.setdefault(pid, thread_ids)

    tagged = {}
    for pid, thread_ids in scopes.items():
        try:
            env = _environment(pid)
            if _is_tool_process(env) and (thread_ids is None or env.get(b'CODEX_THREAD_ID') in thread_ids):
                tagged[pid] = _work_command(pid, uncertain)
        except _GONE:
            continue
        except _READ_ERRORS:
            uncertain.append(_PROCESS_UNREADABLE)
    return [{'pid': pid, 'command': tagged[pid]} for pid in sorted(tagged)
            if not _has_tagged_parent(pid, table, tagged)]


def _untracked_reason(*, daemon):
    if daemon:
        return _UNTRACKED_DAEMON
    # /side can run in the background with no rollout. It can also run Code Mode
    # and invoke agent tools. The TUI inhibitor covers the displayed chat only.
    return _UNTRACKED


def _indexed_rollouts(db, parents, thread, rollouts, stack, work):
    blocked = work['blocked']
    for child_id in sorted(parents.keys() - {thread}):
        try:
            path = _rollout_path(db, child_id)
            if not path:
                blocked.append('The Codex index has no subagent history for an indexed child.')
                continue
            if any(target == path for _, _, target in rollouts.get(child_id, ())):
                os.stat(path)
                continue
            stream = stack.enter_context(open(path, 'rb'))
            recorded_id, meta = _rollout_meta(stream)
            if recorded_id != child_id:
                raise _format_changed('a subagent ID that does not match the index', meta)
            if child_id in rollouts:
                work['uncertain'].append('Codex has more than one history for a chat.')
            rollouts.setdefault(child_id, []).append((meta, stream, path))
        except FileNotFoundError:
            blocked.append('An indexed Codex subagent history file is missing.')
        except _RolloutIssue as exc:
            blocked.append(str(exc))
        except _READ_ERRORS:
            blocked.append('Tether could not read an indexed Codex subagent history. Try again.')


def _daemon_rollouts(owner, table, path, parents, reasons):
    if not path:
        return
    user = procinfo.uid(owner)
    for pid in _daemon_pids(table, owner, reasons):
        try:
            if procinfo.uid(pid) != user:
                continue
            descriptors = procinfo.fd_targets(pid, strict=True)
            root_writers = []
            for fd, target in descriptors:
                if target == path:
                    try:
                        if _writable_fd(pid, fd):
                            root_writers.append((fd, target))
                    except _GONE:
                        continue
                    except _READ_ERRORS:
                        reasons.append(_DAEMON_WRITER_UNREADABLE)
            if root_writers and procinfo.stat_fields(pid)[0] != 'Z':
                # The daemon serves many tabs. Only inspect this tab's known tree.
                yield pid, root_writers + [
                    (fd, target) for fd, target in descriptors
                    if target != path and _rollout_thread(Path(target.removesuffix(' (deleted)'))) in parents]
        except _GONE:
            continue
        except _READ_ERRORS:
            reasons.append(_DAEMON_WRITER_UNREADABLE)


def background_work(entry, *, table=None):
    """Check the process tree and embedded rollout writers. Call only when the tab is idle."""
    work = {'terminals': [], 'subagents': [], 'cells': [], 'hooks': [], 'uncertain': [], 'blocked': []}
    reasons = work['uncertain']
    owner, thread = entry['owner_pid'], entry['thread']
    try:
        table = _process_table() if table is None else table
        if owner not in table or table[owner][1] == 'Z':
            raise ProcessLookupError(owner)
        _environment(owner)
        descriptors = procinfo.fd_targets(owner, strict=True)
    except _READ_ERRORS as exc:
        raise Unchecked('Tether could not read the Codex process or history. Try again.') from exc

    roots = {owner: None}
    with ExitStack() as stack:
        rollouts, writers = {}, {}
        _held_rollouts(owner, descriptors, stack, work, rollouts, writers)
        embedded = bool(writers)
        # Only look for a daemon if the owner could be verified to have no writers.
        look_for_daemon = not writers and not work['blocked']
        parents = {thread: None}
        try:
            with closing(agents.codex_database()) as db:
                try:
                    parents = _thread_tree(db, thread)
                except _READ_ERRORS:
                    reasons.append('Tether could not read the Codex subagent index. Try again.')
                if look_for_daemon:
                    path = _rollout_path(db, thread)
                    for pid, descriptors in _daemon_rollouts(owner, table, path, parents, reasons):
                        if len(roots) > 1:
                            reasons.append('Codex has more than one app-server history writer for a chat.')
                        roots[pid] = {thread_id.encode() for thread_id in parents}
                        _held_rollouts(pid, descriptors, stack, work, rollouts, writers, indexed_root=(path, thread))
                _indexed_rollouts(db, parents, thread, rollouts, stack, work)
        except _READ_ERRORS:
            reasons.append('Tether could not read the Codex index. Try again.')
        held = set(writers.values()) - {None}
        if not rollouts.get(thread) and not work['blocked']:
            if embedded:
                reasons.append('Codex holds a subagent history but Tether could not find the root history writer.')
            elif look_for_daemon and not reasons:
                reasons.append('Tether could not find the Codex history writer. Try again after Codex finishes its work.')
        _embedded_work(thread, rollouts, held, parents, work)

    _direct_work(owner, table, work)
    work['terminals'] = _terminal_work(roots, table, reasons)
    reasons.append(_untracked_reason(daemon=len(roots) > 1))
    # Reasons from every scan are hard failures unless explicitly safe to override.
    work['uncertain'] = [reason for reason in dict.fromkeys(reasons) if reason in _OVERRIDABLE_REASONS]
    work['blocked'].extend(reason for reason in reasons if reason not in _OVERRIDABLE_REASONS)
    work['blocked'] = list(dict.fromkeys(work['blocked']))
    return work


def background_terminals(entry, *, table=None):
    """Return one process per tagged terminal subtree."""
    return background_work(entry, table=table)['terminals']

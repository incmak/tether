"""Antigravity transcript records as chat items. Runs only for an opened chat. Package P4."""
import difflib
import json
import re
from collections.abc import Mapping
from dataclasses import replace

from v2 import codec
from v2.codec import Obj
from v2.facts import Items, Open
from v2.types import Detail, Item, Note, Say, Think, Tool, WorkState
from v2.v1 import delivered

OUTPUT = 64 * 1024
HEAD = re.compile(r'Created At: .*\n(?:Completed At: (\S+)\n?)?')     # agy's own first lines of each result
DENIED = ('permission check failed for ', 'tool call denied by ')     # how agy starts the `error` of a refused call
TITLES: Mapping[str, tuple[str, ...]] = {
    'run_command': ('CommandLine',), 'read_file': ('Path',), 'write_file': ('Path',), 'edit_file': ('Path',),
    'search_web': ('query',), 'manage_task': ('Action', 'TaskId'), 'exit_plan_mode': ('plan',),
    'schedule': ('CronExpression', 'Prompt'), 'run_workflow': ('Description',), 'send_message': ('Recipient',),
    'invoke_subagent': ('Role',)}


def items(open: Open, record: Obj, n: int) -> Items:
    """The changed items, or the name of a record type that v2 does not know."""
    step, at = int(record.number('step_index') or 0), codec.stamp(record.text('created_at'))
    content = record.text('content')
    match record.text('type'):
        case 'USER_INPUT':
            asked = content.partition('<USER_REQUEST>')[2].rpartition('</USER_REQUEST>')[0] or content
            sent = delivered(asked)
            if sent:
                return (Say(n, str(step), at, 'other', 'Tether', sent, 0),)
            return (Say(n, str(step), at, 'you', '', asked.strip(), 0),)
        case 'PLANNER_RESPONSE':
            return _reply(open, record, n, step, at)
        case 'GENERIC':
            tool = open.pop(str(step), None)
            return (_finished(tool, record, n),) if tool else ()
        case 'CHECKPOINT':
            return (Note(n, str(step), at, 'plain', 'Context compacted', ''),)
        case 'ERROR_MESSAGE':
            return (Note(n, str(step), at, 'error', 'Antigravity error', content or record.text('error')),)
        case 'SYSTEM_MESSAGE':
            return ()
        case unknown:
            return unknown


def _reply(open: Open, record: Obj, n: int, step: int, at: float) -> tuple[Item, ...]:
    found: list[Item] = []
    if record.text('thinking').strip():
        found.append(Think(n, f'{step}.think', at, record.text('thinking')))
    if record.text('content').strip():
        found.append(Say(n + 1, str(step), at, 'agent', '', record.text('content'), 0))
    for i, call in enumerate(record.items('tool_calls')):
        name, args = call.text('name'), call.obj('args')
        diff = _diff(args) if name == 'edit_file' else []
        note = f'+{sum(line[0] == "+" for line in diff)} -{sum(line[0] == "-" for line in diff)}' if diff else ''
        tool = Tool(n + 2 + i, f'{step}.{i}', at, name, _title(name, args), 'running', note, None, '', n, -1)
        open[str(step + 1 + i)] = tool          # agy numbers the results of a reply right after the reply
        found.append(tool)
    return tuple(found)


def _finished(tool: Tool, record: Obj, n: int) -> Tool:
    state, note = _state(record)
    head = HEAD.match(record.text('content'))
    ended = codec.stamp(head[1]) if head and head[1] else None
    return replace(tool, state=state, note=note or tool.note, ended=ended, result=n)


def _state(record: Obj) -> tuple[WorkState, str]:
    error, code = record.text('error'), record.number('exit_code')
    match record.text('status'):
        case 'CANCELED':
            return 'stopped', ''
        case 'RUNNING':
            return 'done', 'in the background'      # agy never writes this record again
        case 'ERROR' if error.startswith(DENIED):
            return 'denied', _line(error.partition(': ')[2])
        case 'ERROR':
            return 'failed', _line(error)
        case _:
            return ('failed', f'exit {code}') if code else ('done', '')


def _title(name: str, args: Obj) -> str:
    match name:
        case 'call_mcp_tool':
            return f'{args.text("ServerName")}: {args.text("ToolName")}'
        case 'ask_question':
            text = ' '.join(question.text('question') for question in args.items('questions'))
        case 'update_steps':
            steps = args.items('steps')
            now = ' · '.join(step.text('title') for step in steps if step.text('status') == 'in_progress')
            text = f'{sum(step.text("status") == "done" for step in steps)} of {len(steps)} done {now}'
        case _:
            text = ' '.join(args.text(key) for key in TITLES.get(name, ('toolSummary',)))
    return _line(text) or name


def _line(text: str) -> str:
    return ' '.join(text.split())[:300]


def _diff(args: Obj) -> list[str]:
    return [line for edit in args.items('Edits') or (args,)
            for line in [*difflib.unified_diff(edit.text('Target').splitlines(), edit.text('Replacement').splitlines(),
                                               lineterm='')][2:]]


def detail(id: str, call: Obj, result: Obj) -> Detail:
    chosen = call.items('tool_calls')[int(id.rpartition('.')[2])]
    args = chosen.obj('args')
    edited = chosen.text('name') == 'edit_file' and result.text('status') == 'DONE'
    output = '\n'.join(_diff(args)) if edited else HEAD.sub('', result.text('content'), count=1).strip('\n')
    whole = output.encode('utf-8', 'replace')
    asked = args.text('Path' if edited else 'CommandLine') or '\n'.join(
        f'{key}: {value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)}'
        for key, value in args.raw.items())
    return Detail(asked, whole[-OUTPUT:].decode('utf-8', 'ignore'), 'diff' if edited else 'text', len(whole) > OUTPUT, 0)

"""Codex transcript records as chat items. Runs only for an opened chat. Package P3.

Codex runs its tools from a script. `exec` starts the script, `wait` waits for more of it, and each command, edit or
search in it writes its own `item_completed` record. The first one takes over the row of the script.
"""
import json
import re
from dataclasses import replace
from typing import Literal

from v2.codec import Obj, parse, stamp
from v2.facts import Items, Open
from v2.types import Detail, Item, Note, Say, Think, Tool, WorkState
from v2.v1 import delivered

OUTPUT_BYTES = 65536
CELL = re.compile(r'Script running with cell ID (\S+)')
PROCESS = 'Process running with session ID'
IMAGE = re.compile(r'\s*<image name=\[Image #\d+\] path="([^"]+)">\s*')
HIDDEN = frozenset((
    'session_meta', 'turn_context', 'world_state', 'token_usage_record', 'configuration_update',
    'inter_agent_communication_metadata', 'response_item/reasoning', 'response_item/compaction',
    'response_item/additional_tools', 'response_item/configuration_update', 'event_msg/raw_response_completed',
    'event_msg/token_count', 'event_msg/thread_settings_applied', 'event_msg/task_started'))
REPEATED = ('UserMessage', 'AgentMessage', 'ContextCompaction', 'CollabAgentToolCall')     # other records hold these
HARNESS = ('agents_md.instructions', 'environments.environment_context', 'generic.turn_aborted', 'shell.user_command',
           'goal.internal_context', 'user.goal', 'user.goal.omitted')       # message parts that nobody wrote
STATES: dict[str, WorkState] = {'': 'done', 'completed': 'done', 'failed': 'failed', 'declined': 'denied'}
ENDS: tuple[tuple[str, WorkState], ...] = (         # how the first line of a call's output starts
    ('Script failed', 'failed'), ('failed', 'failed'), ('aborted', 'stopped'), ('Command blocked', 'denied'))


def items(open: Open, record: Obj, n: int) -> Items:
    """The changed items, or the name of a record type that v2 does not know."""
    body, at, kind = record.obj('payload'), stamp(record.text('timestamp')), record.text('type')
    if kind in ('event_msg', 'response_item'):
        kind = f'{kind}/{body.text("type")}'
    match kind:
        case 'response_item/message':
            return _message(body, n, at)
        case 'response_item/agent_message':
            return (_from_agent(body, n, at),)
        case 'response_item/custom_tool_call' | 'response_item/function_call':
            return _call(open, body, n, at)
        case 'response_item/custom_tool_call_output' | 'response_item/function_call_output':
            return _output(open, body, n, at)
        case 'event_msg/item_completed':
            return _step(open, body.obj('item'), n, at)
        case 'event_msg/task_complete':
            problem = body.obj('error').text('message')
            return (Note(n, str(n), at, 'error', 'The turn failed', problem),) if body.has('error') else ()
        case 'event_msg/turn_aborted':
            return (*_stopped(open, at), Note(n, str(n), at, 'plain', 'Stopped', ''))
        case 'compacted':
            return (Note(n, str(n), at, 'plain', 'Context compacted', ''),)
        case _:
            return () if kind in HIDDEN else kind


def _message(body: Obj, n: int, at: float) -> tuple[Item, ...]:
    if body.text('role') not in ('user', 'assistant'):
        return ()
    kinds = dict(enumerate(body.obj('internal_chat_message_metadata_passthrough').texts('content_item_kinds')))
    texts = [part.text('text') for i, part in enumerate(body.items('content')) if kinds.get(i) not in HARNESS]
    paths = [found[1] for text in texts if (found := IMAGE.fullmatch(text))]
    text = '\n'.join(text for text in texts if text and not IMAGE.fullmatch(text) and text.strip() != '</image>')
    # Codex copies a pasted picture to codex-clipboard-*. v1 serves those from the transcript; other paths are readable.
    copied = '[Image #' in text and any('/codex-clipboard-' in path for path in paths)
    if not copied:
        text = '\n'.join((text, *(path for path in paths if path not in text)))
    id, text, images = body.text('id') or str(n), text.strip(), len(paths) if copied else 0
    if not text:
        return ()
    if body.text('role') != 'user':
        return (Say(n, id, at, 'agent', '', text, images),)
    if text.startswith('<task-notification>'):
        return (Note(n, id, at, 'plain', 'A background task reported', text),)
    if sent := delivered(text):
        return (Say(n, id, at, 'other', 'Tether', sent, images),)
    return (Say(n, id, at, 'you', '', text, images),)


def _from_agent(body: Obj, n: int, at: float) -> Item:
    id, name = body.text('id') or str(n), body.text('author')
    text = '\n'.join(part.text('text') for part in body.items('content')).partition('Payload:\n')[2].strip()
    if not text:        # Codex encrypts most of these messages
        return Note(n, id, at, 'plain', f'Message from {name}', '')
    return Say(n, id, at, 'other', name, text, 0)


def _call(open: Open, body: Obj, n: int, at: float) -> tuple[Item, ...]:
    id, name, args = body.text('call_id'), body.text('name'), _arguments(body)
    if name == 'wait':                      # the script's row goes on under this call
        row = open.pop(f'cell {args.text("cell_id")}', None)
        if row:
            open[id] = row
        return ()
    asked = ''.join(question.text('title') for question in args.items('questions')[:1])
    title = 'Script' if name == 'exec' else (
        args.text('cmd') or args.text('target') or args.text('task_name') or args.text('message') or asked or name)
    open[id] = Tool(n, id, at, name, _line(title), 'running', '', None, '', n, -1)
    return (open[id],)


def _arguments(call: Obj) -> Obj:
    try:
        return parse(call.text('arguments') or '{}')
    except ValueError:
        return Obj(None)


def _output(open: Open, body: Obj, n: int, at: float) -> tuple[Item, ...]:
    row = open.pop(body.text('call_id'), None)
    if row is None:                         # an item took over the row
        return ()
    text = _text(body)
    first = text.partition('\n')[0]
    if cell := CELL.match(first):
        open[f'cell {cell[1]}'] = row
        return ()
    if row.name == 'exec_command' and PROCESS in text[:200]:        # its item_completed comes when the process ends
        open[row.id] = row
        return ()
    state: WorkState = next((end for start, end in ENDS if first.startswith(start)), 'done')
    return (replace(row, state=state, note='' if state == 'done' else _line(first), ended=at, result=n),)


def _stopped(open: Open, at: float) -> tuple[Item, ...]:
    """Codex writes no output for the calls that a Stop ended. A script in a cell can go on, so it stays open."""
    calls = [key for key in open if not key.startswith('cell ')]
    return tuple(replace(open.pop(key), state='stopped', ended=at) for key in calls)


def _step(open: Open, item: Obj, n: int, at: float) -> Items:
    id, kind = item.text('id') or str(n), item.text('type')
    if kind in REPEATED:
        return ()
    match kind:
        case 'Reasoning':
            text = '\n\n'.join(item.texts('summary_text')).strip()
            return (Think(n, id, at, text),) if text else ()
        case 'EnteredReviewMode':
            return (Note(n, id, at, 'plain', 'Review started', item.text('user_facing_hint')),)
        case 'ExitedReviewMode':
            return (Note(n, id, at, 'plain', 'Review finished', item.obj('review_output').text('overall_explanation')),)
        case _:
            return _row(open, id, kind, item, n, at)


def _row(open: Open, id: str, kind: str, item: Obj, n: int, at: float) -> Items:
    words = _words(kind, item)
    if words is None:
        return f'event_msg/item_completed/{kind}'
    key = id if id in open else next((key for key in reversed(open) if open[key].name == 'exec'), '')
    took = item.obj('duration').number('secs') or 0
    row = open.pop(key, None) or Tool(n, id, at - took, '', '', 'running', '', None, '', -1, -1)
    name, title, note = words
    state = STATES.get(item.text('status'), 'unknown')
    return (replace(row, name=name, title=_line(title) or name, state=state, note=note, ended=at,
                    run=item.text('agent_thread_id'), call=-1, result=n),)


def _words(kind: str, item: Obj) -> tuple[str, str, str] | None:
    """Name, title and note of a tool row."""
    match kind:
        case 'CommandExecution':
            code = item.number('exit_code')
            return 'Shell', _script(item), f'exit {code:g}' if code else ''
        case 'FileChange':
            changes = item.obj('changes')
            lines = _diff(changes).splitlines()
            plus, minus = sum(line[:1] == '+' for line in lines), sum(line[:1] == '-' for line in lines)
            return 'Edit', ', '.join(changes.keys()), f'+{plus} -{minus}'
        case 'McpToolCall':
            return 'MCP', f'{item.text("server")}: {item.text("tool")}', ''
        case 'ImageView':
            return 'View image', item.text('path'), ''
        case 'SubAgentActivity':
            return 'Agent', item.text('agent_path'), item.text('kind')
        case 'Extension' if item.text('kind') == 'clock.sleep':
            return 'Sleep', f'{(item.number("durationMs") or 0) / 1000:g} s', ''
        case 'Extension':
            return 'Web search' if item.text('kind') == 'web.search' else item.text('kind'), item.text('query'), ''
        case _:
            return None


def _script(item: Obj) -> str:
    """The command is [shell, flag, script]."""
    return ''.join(item.texts('command')[-1:])


def _diff(changes: Obj) -> str:
    """A new or deleted file has its whole content instead of a diff."""
    parts = []
    for path in changes.keys():
        change = changes.obj(path)
        sign = '-' if change.text('type') == 'delete' else '+'
        body = change.text('unified_diff') or '\n'.join(sign + line for line in change.text('content').splitlines())
        parts.append(f'diff {path}\n{body.rstrip()}\n')
    return '\n'.join(parts)


def _line(text: str) -> str:
    return ' '.join(text.split())[:240]


def _text(output: Obj) -> str:
    return output.text('output') or '\n'.join(part.text('text') for part in output.items('output'))


def detail(id: str, call: Obj, result: Obj) -> Detail:
    asked, got = call.obj('payload'), result.obj('payload')
    item = got.obj('item')
    if item.text('type') == 'FileChange':
        return _detail('\n'.join(item.obj('changes').keys()), _diff(item.obj('changes')), 'diff')
    if item.text('type') == 'McpToolCall':
        return _detail(json.dumps(item.obj('arguments').raw, indent=1, ensure_ascii=False),
                       '\n'.join(part.text('text') for part in item.obj('result').items('content')), 'text')
    if item.raw:
        found = '\n\n'.join(
            f'{hit.text("title")}\n{hit.text("url")}\n{hit.text("snippet")}' for hit in item.items('results'))
        words = _words(item.text('type'), item) or ('', '', '')
        return _detail(_script(item) or words[1], item.text('aggregated_output') or found, 'text')
    return _detail(asked.text('input') or asked.text('arguments'), _text(got), 'text')


def _detail(input: str, output: str, format: Literal['text', 'diff']) -> Detail:
    data = output.encode('utf-8', 'replace')
    return Detail(input, data[-OUTPUT_BYTES:].decode('utf-8', 'ignore'), format, len(data) > OUTPUT_BYTES, 0)

"""Claude transcript records as chat items. Runs only for an opened chat. Package P2."""
import html
import json
import re
from dataclasses import replace
from typing import Literal

from v2 import codec
from v2.claude import ANSI, INTERRUPTED, LOCAL, TASK, line, said, tidy
from v2.codec import Obj
from v2.facts import Items, Open
from v2.types import Detail, Item, Note, Say, Think, Tool, WorkState
from v2.v1 import delivered

OUTPUT = 64 * 1024
PRINTED = ('<local-command-std', '<bash-std')           # what a slash command or a `!` command printed
TAGS = re.compile(r'</?(?:local-command|bash)-(?:stdout|stderr|input)>')
SKILL = re.compile(r'<command-name>\s*(.*?)\s*</command-name>(?:.*?<command-args>(.*?)</command-args>)?', re.DOTALL)
SUMMARY = re.compile(r'<(?:summary|event)>(.*?)</', re.DOTALL)
MAIN = ('command', 'file_path', 'notebook_path', 'pattern', 'description', 'query', 'url', 'skill', 'to', 'task_id',
        'message', 'prompt')                            # the argument that says what a call does; the first one wins
DENIED = {'permission-rule': 'Blocked by a permission rule', 'user-rejected': 'You said no',
          'automode-blocked': 'Blocked by auto mode', 'automode-unavailable': 'Auto mode could not check it'}
SYSTEM = frozenset(('informational', 'away_summary', 'permission_retry', 'scheduled_task_fire', 'error', 'api_error'))
HIDDEN = frozenset('''
    data-flow-records data-flow-incomplete api-request api-request-blob api-request-route api-request-shape call-started
    last-prompt permission-mode session-owner atis-latch mode ai-title custom-title agent-name pr-link declined-call
    file-history-snapshot file-history-delta frame-link tools-used cost-state derived-from relocated fork-context-ref
    worktree-state
    artifact-autoreact-ledger artifact-comment-monitor queue-operation
    system/stop_hook_summary system/turn_duration
    attachment/advisor_stripped attachment/advisor_tool attachment/agent_listing_delta attachment/auto_mode
    attachment/auto_mode_exit attachment/auto_mode_rules attachment/batching_reminder_sent attachment/command_permissions
    attachment/compact_file_reference attachment/credential_org attachment/critical_system_reminder attachment/date
    attachment/deferred_tools_delta attachment/deferred_tools_record attachment/dynamic_skill attachment/edited_text_file
    attachment/environment attachment/file attachment/hook_additional_context attachment/hook_cancelled
    attachment/hook_permission_decision attachment/hook_success attachment/hook_system_message attachment/instructions
    attachment/invoked_skills attachment/mcp_instructions_delta attachment/model attachment/nested_memory
    attachment/plan_mode attachment/plan_mode_exit attachment/plan_mode_reentry attachment/prompt_snapshot
    attachment/read_truncation_notice attachment/remote_session_change attachment/session_context
    attachment/session_cron_carry attachment/silent_turn_reminder attachment/skill_listing attachment/skill_mention
    attachment/structured_output attachment/task_status
    attachment/thinking_drop attachment/thinking_stripped attachment/total_tokens_reminder attachment/ultra_effort_enter
    attachment/ultra_effort_exit attachment/workflow_keyword_request'''.split())


def items(open: Open, record: Obj, n: int) -> Items:
    """The changed items, or the name of a record type that v2 does not know."""
    match record.text('type'):
        case 'user':
            return _user(open, record, n)
        case 'assistant':
            return _reply(open, record, n)
        case 'system':
            return _system(record, n)
        case 'attachment':
            return _attachment(record, n)
        case unknown:
            return () if unknown in HIDDEN else unknown


def _note(record: Obj, n: int, tone: Literal['plain', 'warn', 'error'], text: str) -> tuple[Item, ...]:
    """One line. The page opens the rest."""
    whole = ANSI.sub('', text).strip()
    title = whole.partition('\n')[0]
    at = codec.stamp(record.text('timestamp'))
    return (Note(n, record.text('uuid'), at, tone, title, '' if whole == title else whole),) if whole else ()


def _user(open: Open, record: Obj, n: int) -> tuple[Item, ...]:
    message = record.obj('message')
    closed = tuple(_closed(open.pop(block.text('tool_use_id')), block, record, n)
                   for block in message.items('content') if block.text('tool_use_id') in open)
    text = said(message).strip()
    if closed or record.flag('isCompactSummary') or record.flag('isMeta') and record.obj('origin').text('kind') != 'peer':
        return closed
    if text in INTERRUPTED:
        return _note(record, n, 'plain', 'You stopped Claude')
    if text.startswith(PRINTED):
        return _note(record, n, 'plain', html.unescape(TAGS.sub('', text)).replace('`', ''))
    if text.startswith(TASK):
        summary = SUMMARY.search(text)
        return _note(record, n, 'plain', line(summary[1]) if summary else 'A background task reported')
    return _prompt(record, message, 'content', n)


def _prompt(record: Obj, source: Obj, key: str, n: int) -> tuple[Item, ...]:
    """Words that start or join a turn: from the user, or from another agent."""
    id, at, text = record.text('uuid'), codec.stamp(record.text('timestamp')), tidy(said(source, key))
    origin = record.obj('origin') if record.has('origin') else source.obj('origin')
    if origin.text('kind') == 'peer':
        report = origin.text('handbackReportText') or origin.text('body') or text
        return (Say(n, id, at, 'other', origin.text('name') or 'another session', report, 0),)
    if text.startswith('<bash-input>'):
        text = '! ' + TAGS.sub('', text)
    elif text.startswith('<command-message>') and (skill := SKILL.search(text)):
        text = f'{skill[1]} {skill[2] or ""}'.strip()
    images = sum(part.text('type') == 'image' for part in source.items(key))
    if not text and not images or text.startswith(LOCAL):
        return ()
    if sent := delivered(text):
        return (Say(n, id, at, 'other', 'Tether', sent, images),)
    return (Say(n, id, at, 'other', 'the main agent', text, images) if record.flag('isSidechain')
            else Say(n, id, at, 'you', '', text, images),)


def _reply(open: Open, record: Obj, n: int) -> Items:
    message, at = record.obj('message'), codec.stamp(record.text('timestamp'))
    if record.flag('isApiErrorMessage'):
        return _note(record, n, 'error', said(message))
    if message.text('model') == '<synthetic>':
        return ()
    found: list[Item] = []
    for i, block in enumerate(message.items('content'), n):
        id = f'{record.text("uuid")}.{i - n}'
        match block.text('type'):
            case 'text' if block.text('text').strip():
                found.append(Say(i, id, at, 'agent', '', block.text('text'), 0))
            case 'thinking' if block.text('thinking').strip():
                found.append(Think(i, id, at, block.text('thinking')))
            case 'tool_use' | 'server_tool_use':
                id, name = block.text('id'), block.text('name')
                open[id] = Tool(i, id, at, name, _title(name, block.obj('input')), 'running', '', None, '', n, -1)
                found.append(open[id])
            case 'text' | 'thinking' | 'redacted_thinking':
                pass
            case result if result.endswith('_tool_result'):         # a server tool answers inside the reply
                if tool := open.pop(block.text('tool_use_id'), None):
                    found.append(_closed(tool, block, record, n))
            case unknown:
                return f'assistant/{unknown}'
    return tuple(found)


def _title(name: str, given: Obj) -> str:
    if name.startswith('mcp__'):
        return ': '.join(name.split('__')[1:])
    asked = ' '.join(question.text('question') for question in given.items('questions'))
    return line(next((given.text(key) for key in MAIN if given.text(key)), asked)) or name


def _closed(tool: Tool, block: Obj, record: Obj, n: int) -> Tool:
    given = record.obj('toolUseResult')
    state, note = _outcome(block, record, given)
    return replace(tool, title=given.text('workflowName') or tool.title, state=state, note=note,
                   ended=codec.stamp(record.text('timestamp')), run=given.text('agentId') or given.text('runId'), result=n)


def _outcome(block: Obj, record: Obj, given: Obj) -> tuple[WorkState, str]:
    denial = record.text('toolDenialKind')
    if denial in ('interrupted', 'cancelled') or record.text('toolCallEnded') == 'stopped_during_run' or given.flag('interrupted'):
        return 'stopped', ''
    if denial:
        return 'denied', DENIED.get(denial, denial)
    if block.flag('is_error') or block.obj('content').has('error_code'):
        text = said(block) or block.obj('content').text('error_code')
        code = re.match(r'Exit code (\d+)', text)
        return 'failed', f'exit {code[1]}' if code else line(re.sub(r'</?tool_use_error>', '', text))[:120]
    changed = [row[:1] for hunk in given.items('structuredPatch') for row in hunk.texts('lines')]
    if changed:
        return 'done', f'+{changed.count("+")} -{changed.count("-")}'
    return 'done', 'in the background' if given.has('backgroundTaskId') else ''


def _system(record: Obj, n: int) -> Items:
    kind, text = record.text('subtype'), record.text('content')
    if kind in SYSTEM:
        return _note(record, n, 'error' if 'error' in kind else 'plain', text or record.obj('error').text('message') or kind)
    match kind:
        case 'compact_boundary':
            return _note(record, n, 'plain', 'Conversation compacted')
        case 'local_command':
            return _note(record, n, 'plain', TAGS.sub('', text).replace('`', '')) if text.startswith(PRINTED) else ()
        case _:
            return () if f'system/{kind}' in HIDDEN else f'system/{kind}'


def _attachment(record: Obj, n: int) -> Items:
    attachment = record.obj('attachment')
    match attachment.text('type'):
        case 'queued_command' if attachment.has('forwardedIntent'):     # a run gets copies of the main chat's messages
            return ()
        case 'queued_command':
            return () if said(attachment, 'prompt').lstrip().startswith(TASK) else _prompt(record, attachment, 'prompt', n)
        case 'hook_blocking_error':
            error = attachment.obj('blockingError').text('blockingError') or attachment.text('blockingError')
            return _note(record, n, 'warn', f'{attachment.text("hookName") or "Hook"} hook blocked\n{error}')
        case kind:
            return () if f'attachment/{kind}' in HIDDEN else f'attachment/{kind}'


def detail(id: str, call: Obj, result: Obj) -> Detail:
    given = next((block.obj('input') for block in call.obj('message').items('content') if block.text('id') == id), Obj(None))
    block = next((block for block in result.obj('message').items('content') if block.text('tool_use_id') == id), Obj(None))
    hunks = result.obj('toolUseResult').items('structuredPatch')
    changes = '\n'.join(row for hunk in hunks for row in (
        f'@@ -{hunk.raw["oldStart"]},{hunk.raw["oldLines"]} +{hunk.raw["newStart"]},{hunk.raw["newLines"]} @@', *hunk.texts('lines')))
    asked = given.text('file_path') if hunks else given.text('command') or '\n'.join(
        f'{key}: {given.text(key) or json.dumps(given.raw[key], ensure_ascii=False)}' for key in given.keys())
    output = (changes or said(block)).encode('utf-8', 'replace')
    return Detail(asked, output[-OUTPUT:].decode('utf-8', 'ignore'), 'diff' if hunks else 'text', len(output) > OUTPUT,
                  sum(part.text('type') == 'image' for part in block.items('content')))

"""Notification classification from a bounded transcript and final reply."""
from datetime import datetime
import re
import codex_messages
from antigravity import transcript_message
import injected_prompts
import watches

from agents import task_notice, tidy_user_text


def text_content(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(part.get('text', '') for part in content
                         if isinstance(part, dict) and part.get('type') in ('text', 'input_text', 'output_text')
                         and isinstance(part.get('text'), str))
    return ''


def claude_background(record, content):
    notice = task_notice(content, 0, None)
    return bool(record.get('isMeta') or record.get('isSystemInjected') or
                record.get('source') in ('system', 'hook', 'cron', 'loop', 'monitor', 'scheduled') or
                _claude_task_notification(record) or
                (notice and notice.get('kind') in ('notice', 'peer')) or
                re.match(r'^\s*<(?:system-reminder|hook-output|scheduled-task|cron-trigger|loop-prompt)\b', content))


def _claude_task_notification(record):
    # Claude reports the stopped shell's exit separately from Tether's Stop notice.
    data = record.get('attachment') if record.get('type') == 'attachment' else record
    origin = data.get('origin') if isinstance(data, dict) else None
    return isinstance(origin, dict) and origin.get('kind') == 'task-notification'


def _claude_compact_summary(record):
    return bool(record.get('isCompactSummary') or record.get('isAutoCompactSummary'))


def _timestamp(record):
    try:
        stamp = datetime.fromisoformat(record['timestamp'].replace('Z', '+00:00'))
        if stamp.tzinfo is not None:
            return stamp.timestamp()
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        pass
    return None


def turn_source(agent, records, *, identify=None, distinguish_missing=False, with_time=False, latest_turn=False,
                latest_user=False, include_open=False, skip_wakes=False, require_receipts=False, entry=None):
    """Find the delivered prompt before the latest assistant record.

    Tool results and debug copies are not prompts. Claude sidechains belong to another agent.
    A Tether wake delivered during an open turn keeps the source of the preceding prompt.
    Codex and Antigravity currently expose no reliable background-origin flag.
    With latest_turn, any prompt after the latest assistant record gives 'unknown': that turn has no
    reply yet, so the prompt before that record belongs to an earlier turn.
    With latest_user, scan past automated turns and return the latest prompt that identify leaves to the user.
    With include_open, the latest prompt can belong to a turn that has no reply yet.
    With skip_wakes, discard trailing Tether wake turns and find the preceding completed turn.
    identify(record, text) gets the native record, so it can read the prompt's receipt and timestamp.
    An unreadable receipt stops the scan. A strict caller gets the read error instead of an unknown source.
    """
    finished_at = None
    unknown = []  # latest_user, strict: the newest prompt whose sender is unknown

    def result(source, record=None):
        return (source, timestamp(record) if record is not None else None, finished_at) if with_time else source

    def timestamp(record):
        if skip_wakes and agent == 'antigravity':
            return _timestamp({'timestamp': record.get('created_at')})
        return _timestamp(record)

    def prompt_source(record, text, background=False):
        nonlocal assistant_seen, finished_at
        source = 'background' if background else None
        if not background:
            try:
                if identify is not None:
                    source = identify(record, text)
                elif entry is not None:
                    receipt = injected_prompts.bound_receipt(entry, record)
                    if receipt is not None:
                        kind = receipt['metadata']['prompt']
                        source = kind if kind in injected_prompts.WAKE_KINDS else 'tether'
                    elif watches.antigravity_prompt(entry, text):
                        source = watches.KIND
                    elif injected_prompts.has_delivery_id(text):
                        source = injected_prompts.UNKNOWN_RECEIPT
            except injected_prompts.ReceiptsUnreadable:
                if require_receipts:
                    raise
                return result(injected_prompts.UNKNOWN_RECEIPT, record)
        if source == injected_prompts.UNKNOWN_RECEIPT and latest_user and require_receipts:
            # Never skip a prompt that may be the person's. Keep scanning for a proven user prompt before it.
            if not unknown:
                unknown.append(_timestamp(record))
            return None
        if unknown and latest_user and (source or 'user') == 'user':
            raise injected_prompts.ProvenanceUnknown(unknown[0], _timestamp(record) or 0)
        if source == injected_prompts.UNKNOWN_RECEIPT and not require_receipts:
            source = 'background'
        source = source or 'user'
        continuation = source in injected_prompts.WAKE_KINDS or (
            agent == 'claude' and source == 'background' and _claude_task_notification(record))
        if continuation and _prompt_continues_turn(agent, records, index, text):
            return None
        if not assistant_seen:
            return result('unknown')  # latest_turn: this prompt starts a turn with no reply yet.
        if skip_wakes and source in injected_prompts.WAKE_KINDS:
            # The preceding turn must have its own reply timestamp.
            assistant_seen = False
            finished_at = None
            return None
        if latest_user and source != 'user':
            return None
        found = result(source, record)
        if with_time and agent == 'antigravity' and source == 'tether' and found[1] is None:
            # created_at has whole seconds: take the end of that second, so the prompt is not older than its send (B1281).
            at = _timestamp({'timestamp': record.get('created_at')})
            found = (source, None if at is None else at + 1, finished_at)
        return found

    if agent == 'antigravity':
        # Exports update old steps out of order. Keep each step's newest version.
        steps = {}
        for index, record in enumerate(records):
            step = record.get('step_index')
            steps[step if isinstance(step, int) else index] = record
        records = [steps[step] for step in sorted(steps)]
    assistant_seen, hook_blocked = latest_user or include_open, False
    for index in range(len(records) - 1, -1, -1):
        record = records[index]
        kind = record.get('type')
        message = record.get('message') if isinstance(record.get('message'), dict) else {}
        payload = record.get('payload') if isinstance(record.get('payload'), dict) else {}
        is_assistant = False
        if agent == 'claude':
            if record.get('isSidechain'):
                continue
            if kind == 'assistant' and not record.get('isMeta'):
                is_assistant = True
            elif not assistant_seen and not (latest_turn and _claude_turn_start(record, kind)):
                continue
            if kind == 'user':
                if _claude_compact_summary(record):
                    continue  # A compact summary does not start a new turn.
                content = text_content(message.get('content'))
                # Tool-result-only user records are continuations of the same turn.
                if not content.strip():
                    continue
                if found := prompt_source(record, tidy_user_text(content), claude_background(record, content)):
                    return found
                continue
            if kind == 'attachment':
                attachment = record.get('attachment') or {}
                if not isinstance(attachment, dict):
                    continue
                if attachment.get('type') == 'queued_command':
                    prompt = text_content(attachment.get('prompt'))
                    if not prompt.strip():
                        continue
                    if found := prompt_source(record, tidy_user_text(prompt), claude_background(record, prompt)):
                        return found
                    continue
                if attachment.get('type') == 'hook_blocking_error' and identify is not None:
                    hook_blocked = True  # a blocked hook continues the same turn: find the prompt that started it
                    continue
                if not latest_user and attachment.get('type') in CLAUDE_BACKGROUND_ATTACHMENTS:
                    return result('background' if assistant_seen else 'unknown')
            if not latest_user and kind == 'system' and record.get('subtype') in CLAUDE_BACKGROUND_SYSTEM:
                return result('background' if assistant_seen else 'unknown')
        elif agent == 'codex':
            if kind == 'response_item' and payload.get('type') == 'message':
                if payload.get('role') == 'assistant':
                    is_assistant = True
                elif payload.get('role') == 'user' and (assistant_seen or latest_turn and _codex_prompt(kind, payload)):
                    content = text_content(payload.get('content'))
                    user_parts = [part['text'] for part in codex_messages.parts(payload) if part.get('_user')]
                    if user_parts:
                        if found := prompt_source(record, '\n'.join(user_parts)):
                            return found
                        continue
                    # AGENTS instructions are injected context, not a fresh prompt.
                    if content.lstrip().startswith('# AGENTS.md instructions'):
                        continue
                    if found := prompt_source(record, content, codex_messages.background(payload)):
                        return found
                    continue
            elif (assistant_seen or latest_turn) and kind == 'event_msg' and payload.get('type') == 'user_message':
                if found := prompt_source(record, text_content(payload.get('message'))):
                    return found
                continue
            elif with_time and not assistant_seen and finished_at is None and kind == 'event_msg' \
                    and payload.get('type') == 'task_complete':
                finished_at = _timestamp(record)
        elif agent == 'antigravity':
            if kind in ('AGENT_RESPONSE', 'PLANNER_RESPONSE'):
                is_assistant = True
            elif (assistant_seen or latest_turn) and kind == 'USER_INPUT':
                if (identify is not None or entry is not None) and (prompt := transcript_message(record, 0, lambda text: text)):
                    if found := prompt_source(record, prompt['text']):
                        return found
                    continue
                if unknown and latest_user:
                    raise injected_prompts.ProvenanceUnknown(unknown[0], _timestamp(record) or 0)
                return result('user' if assistant_seen else 'unknown', record if latest_user else None)
        if is_assistant:
            if with_time and not assistant_seen and finished_at is None:
                finished_at = timestamp(record)
            assistant_seen = True
    if unknown:
        raise injected_prompts.ProvenanceUnknown(unknown[0])
    if distinguish_missing:
        return result('unknown-background' if hook_blocked else 'unknown')
    return result('background' if hook_blocked else 'user')


CLAUDE_BACKGROUND_ATTACHMENTS = ('hook_blocking_error', 'hook', 'scheduled_task', 'cron', 'loop', 'monitor_event')
CLAUDE_BACKGROUND_SYSTEM = ('hook', 'hook_response', 'scheduled_task', 'scheduled_wakeup', 'cron', 'loop', 'monitor_event')


def _claude_turn_start(record, kind):
    """A record that starts a turn: a prompt, or a background record other than a blocked hook."""
    if kind == 'system':
        return record.get('subtype') in CLAUDE_BACKGROUND_SYSTEM
    attachment = record.get('attachment') if isinstance(record.get('attachment'), dict) else {}
    if kind == 'attachment' and attachment.get('type') in CLAUDE_BACKGROUND_ATTACHMENTS:
        return attachment.get('type') != 'hook_blocking_error'  # a blocked hook continues the same turn
    return _claude_prompt(record, kind)


def _claude_prompt(record, kind):
    if kind == 'user' and not _claude_compact_summary(record):
        message = record.get('message') if isinstance(record.get('message'), dict) else {}
        content = text_content(message.get('content'))
    elif kind == 'attachment' and isinstance(record.get('attachment'), dict) \
            and record['attachment'].get('type') == 'queued_command':
        content = text_content(record['attachment'].get('prompt'))
    else:
        return False
    return bool(content.strip())


def _codex_prompt(kind, payload):
    if kind == 'event_msg':
        return payload.get('type') == 'user_message'
    if kind != 'response_item' or payload.get('type') != 'message' or payload.get('role') != 'user':
        return False
    if any(part.get('_user') for part in codex_messages.parts(payload)):
        return True
    content = text_content(payload.get('content'))
    return bool(content.strip()) and not content.lstrip().startswith('# AGENTS.md instructions')


def _prompt_continues_turn(agent, records, index, text):
    """Look back from a wake or task notification using the agent's own turn boundaries."""
    blocked = tool_activity = False
    for position in range(index - 1, -1, -1):
        record = records[position]
        kind = record.get('type')
        if agent == 'claude':
            if record.get('isSidechain'):
                continue
            if kind == 'system' and record.get('subtype') == 'turn_duration':
                return False
            if kind == 'user' and record.get('interruptedMessageId'):
                return False
            attachment = record.get('attachment')
            if kind == 'attachment' and isinstance(attachment, dict) and attachment.get('type') == 'hook_blocking_error':
                blocked = True
            if kind == 'assistant' and not record.get('isMeta'):
                message = record.get('message') if isinstance(record.get('message'), dict) else {}
                reason = message.get('stop_reason')
                if reason == 'tool_use':
                    tool_activity = True
                if reason in ('end_turn', 'stop_sequence') or (
                        'stop_reason' not in message and isinstance(message.get('content'), str)):
                    # Legacy text records have no stop_reason. A Stop hook can reopen the turn.
                    if not blocked:
                        return False
                    blocked = False
            if _claude_turn_start(record, kind):
                return True
        elif agent == 'codex':
            payload = record.get('payload') if isinstance(record.get('payload'), dict) else {}
            event = payload.get('type')
            if (kind == 'event_msg' and event in ('task_started', 'task_complete', 'turn_aborted')
                    and payload.get('root_turn_id', payload.get('turn_id')) == payload.get('turn_id')):
                return False
            if (kind == 'response_item' and event == 'message' and payload.get('role') == 'assistant'
                    and payload.get('phase') in (None, 'final_answer')):
                return False
            if _codex_prompt(kind, payload):
                previous = (text_content(payload.get('message')) if event == 'user_message'
                            else '\n'.join(injected_prompts.codex_parts(record)))
                if previous.strip() != text.strip():
                    return True  # The matching user_message mirror is part of this same delivery.
        elif agent == 'antigravity':
            if kind == 'AGENT_RESPONSE' or kind == 'PLANNER_RESPONSE' and not record.get('tool_calls'):
                return False
            if kind == 'USER_INPUT':
                return True
    return tool_activity  # The bounded Claude tail can clip the prompt before a long tool run.


def status_line(reply):
    """('yes' | 'no' | None, the reply's lines without its final "Needs you:" line)."""
    lines = str(reply or '').rstrip().splitlines()
    status = None
    if lines:
        # Markdown may wrap the whole line, the label, or the value.
        plain = re.sub(r'[*_`]', '', lines[-1]).strip()
        match = re.fullmatch(r'Needs you:\s*(yes|no)\.?', plain, re.I)
        if match:
            status = match[1].lower()
            lines.pop()
    return status, lines


def classify(kind, agent, records, reply, *, entry=None, source_unknown=False):
    """Return (priority, preview text). Only a final status line overrides text guesses.

    source_unknown: the prompt source could not be read. It counts as background, never as the person's turn.
    """
    status, lines = status_line(reply)
    preview = '\n'.join(lines).rstrip()
    if kind in ('approval', 'input') or status == 'yes':
        return 'urgent', preview
    try:
        source = injected_prompts.UNKNOWN_RECEIPT if source_unknown else turn_source(
            agent, records, entry=entry, require_receipts=True)
    except injected_prompts.ReceiptsUnreadable:
        source = injected_prompts.UNKNOWN_RECEIPT
    level = 'low' if source in ('background', injected_prompts.UNKNOWN_RECEIPT, *injected_prompts.WAKE_KINDS) else 'important'
    if status is None:
        plain = re.sub(r'[*`]', '', preview).strip()
        if plain.endswith('?') and source != injected_prompts.TASK_STOP:
            level = 'important'
        elif re.search(r'(?:^|[.!?\n])\s*[^.!?\n]*\b(?:nothing needs you|no action needed|no change)\b[^.!?\n]*\.?\s*$', plain, re.I):
            level = 'low'
    return level, preview

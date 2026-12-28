"""Helpers shared by the Claude, Codex and Antigravity parsers."""
from datetime import datetime
import re

ANSI = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')


def notice(identifier, time, text):
    return {'id': str(identifier), 'role': 'assistant', 'kind': 'notice', 'text': text, 'time': time}


def mark_worked(messages, duration, turn_start, *, turn_error=False):
    """Mark the reply that ends this turn, using the same row rules as Chat.tsx."""
    if type(duration) is not int or duration < 0:
        return
    for at in range(len(messages) - 1, -1, -1):
        message = messages[at]
        # The chat ID starts with the transcript record index, even after history trims.
        head = str(message.get('id', '')).split('.', 1)[0]
        if not head.isdigit() or int(head) < turn_start or 'worked_ms' in message:
            break
        kind = message.get('kind')
        if kind in ('notice', 'terminal', 'advisor'):
            continue
        if message['role'] == 'assistant' and not kind:
            messages[at] = dict(message, worked_ms=duration, **({'turn_error': True} if turn_error else {}))
        break


def merge(messages):
    """Drop a notice that repeats the one right before it."""
    merged = []
    for message in messages:
        previous = merged[-1] if merged else None
        if (message.get('kind') == 'notice' and previous and previous.get('kind') == 'notice'
                and previous.get('title') == message.get('title') and previous['text'] == message['text']):
            continue
        merged.append(message)
    return merged


def stamp(value):
    """An ISO time as seconds, or 0 when it cannot be read."""
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    except (AttributeError, TypeError, ValueError):
        return 0


def insert_by_time(messages, items):
    """Put each item before the first message stamped later; every timestamp is parsed once."""
    result = list(messages)
    stamps = [stamp(message.get('time')) for message in result]
    for item in items:
        when = stamp(item.get('time'))
        later = next((index for index, seen in enumerate(stamps) if seen > when), len(result))
        result.insert(later, item)
        stamps.insert(later, when)
    return result


MAX_LINE = 160
MAX_ACTIONS = 200


def short(text):
    text = ' '.join(str(text).split())
    return text if len(text) <= MAX_LINE else text[:MAX_LINE - 1] + '…'


def action(identifier, time, text):
    """One thing the agent did (ran a command, edited a file), as a single short line."""
    return {'id': str(identifier), 'role': 'assistant', 'kind': 'action', 'text': short(text), 'time': time}


def group_actions(messages):
    """Fold each run of consecutive actions into one 'actions' message, so a long job is a single collapsed line in the chat."""
    grouped = []
    for message in messages:
        if message.get('kind') != 'action':
            grouped.append(message)
            continue
        previous = grouped[-1] if grouped else None
        if previous and previous.get('kind') == 'actions':
            if previous['count'] < MAX_ACTIONS:
                previous['text'] = '\n'.join(filter(None, (previous['text'], message['text'])))
            if message.get('tool'):
                previous.setdefault('tools', []).append(dict(message['tool']))
            previous['count'] += 1
        else:
            grouped.append({'id': message['id'], 'role': 'assistant', 'kind': 'actions', 'text': message['text'],
                            'count': 1, 'time': message.get('time')})
            if message.get('tool'):
                grouped[-1]['tools'] = [dict(message['tool'])]
    return grouped


def claude_tool_line(name, data):
    """A short description of one Claude tool call."""
    data = data if isinstance(data, dict) else {}
    first = lambda *keys: next((str(data[key]) for key in keys if data.get(key)), '')
    base = lambda path: path.rsplit('/', 1)[-1] if path else ''
    if name == 'Bash':
        command = first('command').split('\n')[0]
        return 'Ran ' + (first('description') + ': ' + command if first('description') else command)
    if name in ('Read', 'Write', 'Edit', 'NotebookEdit'):
        return {'Read': 'Read ', 'Write': 'Wrote ', 'Edit': 'Edited ', 'NotebookEdit': 'Edited '}[name] + base(first('file_path', 'notebook_path'))
    if name in ('Grep', 'Glob'):
        return 'Searched ' + first('pattern')
    if name in ('WebFetch', 'WebSearch'):
        return name + ' ' + first('url', 'query')
    if name in ('Agent', 'Task'):
        return 'Agent: ' + first('description', 'prompt')
    detail = first('description', 'command', 'path', 'query')
    return name + (' ' + detail if detail else '')

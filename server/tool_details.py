"""Compact tool metadata and bounded, on-demand transcript details."""
import base64
import binascii
import difflib
import json
import re

import activity
import codex_messages
import file_thumbs

MAX_LINES = 200
MAX_BYTES = 16384
# Images an agent looked at (Claude's Read of a PNG). Served from the transcript only, never from a client path.
IMAGE_TYPES = {'image/png', 'image/jpeg', 'image/gif', 'image/webp'}


def images(result):
    result = result or {}
    content = result.get('content', result.get('output'))
    if not isinstance(content, list):
        return []
    parts = [codex_messages.picture(part) or part for part in content]
    return [part['source'] for part in parts if isinstance(part, dict) and part.get('type') == 'image' and isinstance(part.get('source'), dict)
            and part['source'].get('type') == 'base64' and part['source'].get('media_type') in IMAGE_TYPES and isinstance(part['source'].get('data'), str)]


def text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return '\n'.join(text(item.get('text', '')) for item in value if isinstance(item, dict))
    return json.dumps(value, ensure_ascii=False) if value is not None else ''


def bounded(value, tail=False, max_lines=MAX_LINES, max_bytes=MAX_BYTES):
    lines = value.splitlines()
    selected = lines[-max_lines:] if tail else lines[:max_lines]
    raw = '\n'.join(selected).encode('utf-8')
    cut = len(lines) > max_lines or len(raw) > max_bytes
    if cut:
        selected = lines[-(max_lines - 1):] if tail else lines[:max_lines - 1]
        raw = '\n'.join(selected).encode('utf-8')
        budget = max_bytes - len('\n[truncated]'.encode())
        raw = raw[-budget:] if tail else raw[:budget]
    value = raw.decode('utf-8', 'ignore')
    if cut:
        value = ('[truncated]\n' + value) if tail else (value + '\n[truncated]')
    return value, cut


def arguments(call):
    raw = call.get('input', call.get('arguments', {}))
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return raw
    return raw


# The first of these arguments that a call has is its title. Codex encrypts `message`, so it is not one.
TITLE_KEYS = ('command', 'cmd', 'file_path', 'path', 'pattern', 'query', 'url', 'description', 'notebook_path',
              'skill', 'to', 'task_name', 'target', 'task_id', 'name', 'prompt')
CODEX_COMMAND = re.compile(r'\bcmd\s*:\s*("(?:[^"\\]|\\.)*")')


def script_commands(script):
    """The commands written out in a Codex `exec` script, which is JavaScript."""
    commands = []
    for found in CODEX_COMMAND.findall(script):
        try:
            commands.append(json.loads(found))
        except ValueError:
            continue
    return '; '.join(commands)


def summary(call):
    name = str(call.get('name') or 'Tool')
    data = arguments(call)
    if isinstance(data, dict):
        title = next((text(data[key]) for key in TITLE_KEYS if data.get(key)), '')
        questions = data.get('questions')
        if not title and isinstance(questions, list) and questions and isinstance(questions[0], dict):
            title = text(questions[0].get('question'))
    else:
        title = script_commands(text(data)) if name == 'exec' else text(data)
    if name.rsplit('__', 1)[-1].rsplit('.', 1)[-1] == 'apply_patch':
        title = ', '.join(re.findall(r'^\*\*\* (?:Update|Add|Delete) File: (.+)$', text(data), re.M))
    item = {'id': str(call.get('call_id') or call.get('id') or ''), 'name': name[:160],
            'title': ' '.join(title.split())[:240], 'is_error': False, 'status': 'pending'}
    if isinstance(data, dict) and isinstance(data.get('description'), str) and data['description'].strip():
        item['description'] = ' '.join(data['description'].split())[:160]
    return item


def chat_line(tool):
    """The text of one Codex row in the chat."""
    if tool['name'] in ('wait', 'sleep'):
        return ''
    if tool['name'] in ('exec', 'exec_command'):
        return activity.short('Ran ' + (tool['title'] or 'a script'))
    return activity.short(tool['title'] or tool['name'])


def item_title(item):
    """What one finished Codex item did, or None for an item that is not a step."""
    kind = item.get('type')
    if kind == 'CommandExecution':
        command = item.get('command')  # [shell, flag, script]
        return text(command[-1]) if isinstance(command, list) and command else text(command)
    if kind == 'ImageView':
        return text(item.get('path'))
    if kind == 'Extension':
        return text(item.get('query') or item.get('kind'))
    if kind == 'McpToolCall':
        return f'{item.get("server")}: {item.get("tool")}'
    if kind == 'FileChange':
        return ', '.join(item['changes']) if isinstance(item.get('changes'), dict) else ''
    return None


def item_name(item):
    """The name for a script that did only this kind of thing."""
    return {'ImageView': 'view_image', 'FileChange': 'apply_patch'}.get(
        item['type'], 'web_search' if item.get('kind') == 'web.search' else 'exec')


SCRIPTS = ('exec', 'view_image', 'web_search', 'apply_patch')


def item_call(item):
    """A command item that no open call holds, as a call and its output."""
    identifier = item.get('id')
    return ({'call_id': identifier, 'name': 'exec_command', 'arguments': {'command': item_title(item)}},
            {'call_id': identifier, 'output': item.get('aggregated_output'), 'is_error': item.get('status') in ('failed', 'declined')})


def mark_item(messages, item):
    """Fold one finished Codex item into the row of the call that ran it. Codex 0.17x runs its commands, edits and
    searches inside an `exec` script, and writes what each did as an item. Items name no call, but only one script or
    wait is open at a time. Returns a row for a command that failed after its script returned, else None."""
    title = item_title(item)
    if title is None:
        return None
    title = ' '.join(title.split())[:240]
    recent = [message for message in messages[-200:] if message.get('tool')][::-1]
    message = (next((message for message in recent if message['tool']['id'] == item.get('id')), None)
               or next((message for message in recent if message['tool']['status'] == 'pending' and message['tool']['name'] in (*SCRIPTS, 'wait')), None))
    failure = item.get('status') in ('failed', 'declined')
    orphan = None
    if message is None:
        if not failure or item['type'] != 'CommandExecution' or not item.get('id'):
            return None
        orphan = tool = dict(summary(item_call(item)[0]), status='complete')
    else:
        tool = message['tool']
        if tool['id'] != item.get('id') and title not in tool['title']:
            if tool['name'] in SCRIPTS and item_name(item) != tool['name']:
                tool['name'] = 'exec' if tool['title'] else item_name(item)
            # The UI counts the files of a row by ', '.
            joint = ', ' if tool['name'] in ('view_image', 'apply_patch') else '; '
            tool['title'] = joint.join(filter(None, (tool['title'], title)))[:240]
    if failure:
        tool['is_error'] = True
        if item['status'] == 'declined':
            tool['note'] = 'Declined'
        elif item.get('exit_code'):
            tool['note'] = f'exit {item["exit_code"]}'
    if message is not None:
        message['text'] = chat_line(tool)
    return orphan


# Why Claude Code refused a call (toolDenialKind in the transcript). Short: the word shares a phone row with the title.
DENIED = {'permission-rule': 'Blocked by rule', 'user-rejected': 'You said no',
          'automode-blocked': 'Auto-blocked', 'automode-unavailable': 'Not checked'}


def outcome(result, details=None, denied=None):
    """How a call ended: is_error, and a note when a word says more than that."""
    ended = {'is_error': failed(result)}
    if denied:
        ended['note'] = DENIED.get(str(denied), 'Refused')
    elif ended['is_error'] and (code := re.match(r'Exit code (\d+)', text(result.get('content')))):
        ended['note'] = f'exit {code[1]}'
    elif isinstance(details, dict) and details.get('backgroundTaskId'):
        ended['note'] = 'Background'
    return ended


def mark_result(messages, identifier, result, time=None, details=None, denied=None):
    for message in reversed(messages):
        tool = message.get('tool')
        if tool and tool['id'] == identifier:
            ended = outcome(result, details, denied)
            # A script completes although one of its commands failed (mark_item).
            tool.update(ended, is_error=tool['is_error'] or ended['is_error'], status='complete')
            if time:
                tool['ended'] = time
            if count := len(images(result)):
                tool['images'] = count
            if tool['name'] == 'Artifact' and not tool['is_error'] and (found := artifact(details)):
                tool['artifact'] = found
            break


ARTIFACT_URL = re.compile(r'^https://claude\.ai/(?:code/)?artifact/[\w-]{6,80}$')


def artifact(details):
    """A page Claude published with its Artifact tool: the claude.ai link and the local HTML file it came from.
    `details` is the transcript record's toolUseResult. A read, list or quickstart call has no path, so it shows no card."""
    if not isinstance(details, dict):
        return None
    url, path, title = details.get('url'), details.get('path'), details.get('title')
    if not isinstance(url, str) or not ARTIFACT_URL.match(url) or not isinstance(path, str) or not path.lower().endswith(('.html', '.htm')):
        return None
    return {'url': url, 'path': path[:1024], 'title': ' '.join(title.split())[:160] if isinstance(title, str) and title.strip() else path.rsplit('/', 1)[-1]}


def failed(result):
    output = text(result.get('content', result.get('output')))
    if result.get('type') in ('function_call_output', 'custom_tool_call_output') and output.startswith(('Script failed', 'Command blocked by ')):
        return True
    return bool(result.get('is_error') or re.search(r'(?im)^(?:Exit code:|Process exited with code)\s*[1-9]\d*', output))


def build(call, result=None):
    complete = result is not None
    result = result or {}
    item = summary(call)
    data = arguments(call)
    output = text(result.get('content', result.get('output')))
    name = item['name'].rsplit('__', 1)[-1].rsplit('.', 1)[-1]
    kind = 'text'
    if name in ('Edit', 'MultiEdit') and isinstance(data, dict):
        path = text(data.get('file_path') or 'file')
        edits = data.get('edits', []) if name == 'MultiEdit' else [data]
        detail = '\n'.join('\n'.join(difflib.unified_diff(text(edit.get('old_string')).splitlines(),
            text(edit.get('new_string')).splitlines(), fromfile='a/' + path, tofile='b/' + path, lineterm='')) for edit in edits if isinstance(edit, dict))
        kind = 'diff'
    elif name == 'apply_patch':
        detail, kind = text(data), 'diff'
    elif name == 'Write' and isinstance(data, dict):
        detail = text(data.get('content'))
    else:
        detail = text(data) + ('\n\nResult:\n' + output if output else '\n\nResult pending or unavailable.')
    # Keep the command even when a long output is cut from the front.
    if isinstance(data, dict) and (name == 'Bash' or data.get('cmd') or data.get('command')):
        command, command_cut = bounded(text(data.get('command') or data.get('cmd')), max_lines=20, max_bytes=2048)
        output, output_cut = bounded(output, tail=True, max_lines=175, max_bytes=MAX_BYTES - len(command.encode('utf-8')) - 100)
        detail = command + '\n\n' + (output or 'Result pending or unavailable.')
        cut = command_cut or output_cut
    else:
        detail, cut = bounded(detail)
    if failed(result) and (kind == 'diff' or name == 'Write'):
        detail, extra_cut = bounded(detail + '\n\nError:\n' + output)
        cut = cut or extra_cut
    return dict(item, detail=detail, format=kind, truncated=cut, is_error=failed(result), status='complete' if complete else 'pending')


def lookup(config, identifier):
    """Use only the selected session's transcript; never accept a client path."""
    if config.get('agent') == 'antigravity':
        import antigravity
        return antigravity.tool_detail(config, identifier)
    call, result = find(config, identifier)
    return dict(build(call, result), images=len(images(result)))


def image(config, identifier, index):
    """The index-th image in one tool result: (media type, bytes)."""
    _, result = find(config, identifier)
    return decode_image(result, index)


def small_image(config, source, key, index):
    """The small copy of image() or message_image() (source) for the box in the chat: (media type, bytes).
    A kept copy needs no search of the transcript, which can be hundreds of MB. The full picture when none can be made."""
    if not config.get('transcript'):
        return source(config, key, index)
    full = []

    def load():
        full[:] = source(config, key, index)
        return full[1]

    # A picture in a transcript never changes, so its place there names the copy.
    name = file_thumbs.chat_name(config['transcript'], source.__name__, key, index)
    data = file_thumbs.get(name, file_thumbs.CHAT_SIDE, load)
    return ('image/webp', data) if data else tuple(full or source(config, key, index))


def needle(identifier):
    """Bytes that each transcript line with this id holds. Parsing only those lines finds a picture many times faster.
    Empty (in every line) for an id that JSON could write in more than one way."""
    return identifier.encode() if re.fullmatch(r'[A-Za-z0-9_.:-]+', identifier) else b''


def message_image(config, key, index):
    """Read a user image only from the selected Claude or Codex session's transcript."""
    if config['agent'] not in ('claude', 'codex') or not config.get('transcript') or not isinstance(key, str) or not key:
        raise ValueError('That image is no longer available.')
    wanted = needle(key)
    with open(config['transcript'], 'rb') as stream:
        for line in stream:
            if wanted not in line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if config['agent'] == 'codex':
                payload = record.get('payload') if record.get('type') == 'response_item' else None
                if isinstance(payload, dict) and payload.get('type') == 'message' and payload.get('id') == key:
                    return decode_image({'content': codex_messages.copied_pictures(payload)}, index)
                continue
            if record.get('isSidechain') or record.get('isMeta') or record.get('uuid') != key:
                continue
            if record.get('type') == 'user':
                return decode_image(record.get('message'), index)
            attachment = record.get('attachment')
            if (record.get('type') == 'attachment' and isinstance(attachment, dict)
                    and attachment.get('type') == 'queued_command'):  # sent while Claude was busy
                return decode_image({'content': attachment.get('prompt')}, index)
    raise ValueError('That image is no longer available.')


def decode_image(result, index):
    found = images(result)
    if not 0 <= index < len(found):
        raise ValueError('That image is no longer available.')
    try:
        return found[index]['media_type'], base64.b64decode(found[index]['data'], validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError('That image is no longer available.') from exc


def codex_call(stream, identifier):
    """A call and its output in the lines of a rollout, or None for each one that is not there. The commands that a
    script ran replace its JavaScript, unless the script holds a patch: only the script shows the patch."""
    wanted, call, result, commands = needle(identifier), None, None, []
    for line in stream:
        if wanted not in line and not (call and (b'"item_completed"' in line or b'_call"' in line)):
            continue
        try:
            record = json.loads(line)
        except (ValueError, UnicodeError, RecursionError):
            continue
        payload = record.get('payload') if isinstance(record, dict) else None
        if not isinstance(payload, dict):
            continue
        kind, item = payload.get('type'), payload.get('item')
        if record.get('type') == 'event_msg' and kind == 'item_completed' and isinstance(item, dict) and item.get('type') == 'CommandExecution':
            if call:
                commands.append(item_title(item))
            elif item.get('id') == identifier:
                return item_call(item)
        elif record.get('type') == 'response_item' and payload.get('call_id') == identifier:
            if kind in ('function_call', 'custom_tool_call'):
                call = payload
            elif kind in ('function_call_output', 'custom_tool_call_output'):
                result = payload
        elif call and kind in ('function_call', 'custom_tool_call') and {call.get('name'), payload.get('name')} <= {'exec', 'wait'}:
            break  # one script is open at a time, so this call never got its output
        if call and result:
            break
    if commands and call.get('name') in ('exec', 'wait') and '*** Begin Patch' not in text(call.get('input')):
        field = 'input' if call['name'] == 'exec' else 'arguments'
        call = {**call, field: json.dumps({'command': '\n'.join(commands)})}
    return call, result


def find(config, identifier, *, allow_sidechain=False):
    if not identifier:
        raise ValueError('Choose a tool call.')
    call, result = None, None
    if not config.get('transcript'):  # a tab that went back to its shell
        raise ValueError('Tool call is no longer available.')
    wanted = needle(identifier)
    with open(config['transcript'], 'rb') as stream:
        if config['agent'] == 'codex':
            call, result = codex_call(stream, identifier)
        for line in stream if config['agent'] == 'claude' else ():
            if wanted not in line:
                continue
            try:
                record = json.loads(line)
            except (ValueError, UnicodeError, RecursionError):
                continue
            if (not isinstance(record, dict) or (record.get('isSidechain') and not allow_sidechain) or record.get('isMeta')
                    or record.get('type') not in ('assistant', 'user')):
                continue
            message = record.get('message')
            parts = message.get('content') if isinstance(message, dict) else None
            for part in parts if isinstance(parts, list) else ():
                if not isinstance(part, dict):
                    continue
                if part.get('type') == 'tool_use' and part.get('id') == identifier:
                    call = part
                if part.get('type') == 'tool_result' and part.get('tool_use_id') == identifier:
                    result = part
            if call is not None and result is not None:
                break
    if call is None:
        raise ValueError('Tool call is no longer available.')
    return call, result

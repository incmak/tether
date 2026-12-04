"""Keep terminal-only Codex replies, start-up banners, and side answers as chat notices."""
import difflib
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import re
import threading
import time
import uuid
import detection_rules
import paths
from activity import insert_by_time

CACHE = paths.CACHE / 'replies'
LOCK = threading.Lock()
KEEP = 50
MAX_TEXT = 2000
SPINNER = detection_rules.pattern('codex', 'REPLIES_SPINNER')
BOX = detection_rules.pattern('codex', 'REPLIES_BOX')

# History-only commands in codex-rs/tui/src/chatwidget/slash_dispatch.rs at rust-v0.172.0 whose reply has a known
# shape (REPLY_SHAPES). Left out: /rollout exists only in debug builds (slash_command.rs is_visible); /cd redraws the
# whole screen; /debug-config has no fixed end (its sections depend on the config, and long values wrap to column 0).
CODEX_LOCAL_COMMANDS = frozenset({'/pwd', '/cwd', '/status', '/ps', '/debug-m-drop', '/debug-m-update'})


def codex_local_command(message):
    """Check the whole trimmed message for a history-only command."""
    if message in CODEX_LOCAL_COMMANDS:
        return True
    # Only /pwd and its alias answer any argument, with a usage error. /cd is left out: Codex 0.172.0 redraws its
    # whole screen after it, so no reply block can be proven, and the footer already shows the folder.
    words = message.split(maxsplit=1)
    return len(words) == 2 and words[0] in ('/pwd', '/cwd')


WATCH_LOCK = threading.Lock()
WATCHES = {}  # pane id -> {token: True when another send reached the pane while this reply settled}


def note_send(entry, keep=None):
    """A send to a pane mixes its output into the screen of every reply still settling there, so those are dropped.
    keep: the watch of the command being sent, which its own submit must not mark."""
    with WATCH_LOCK:
        watches = WATCHES.get(entry.get('id'))
        for token in watches or ():
            if token is not keep:
                watches[token] = True


def watch(entry):
    """Register the reply of a command about to be sent to this pane. Call it under SEND_LOCK, BEFORE its starting
    screen is captured: a reply that is still settling then marks both, even if it ends during this send."""
    token = object()
    with WATCH_LOCK:
        watches = WATCHES.setdefault(entry.get('id'), {})
        if watches:  # an older reply is still settling on the same screen: neither block is one reply
            for other in watches:
                watches[other] = True
        watches[token] = bool(watches)
    return token


def unwatch(entry, token):
    """Release a watch whose command was never sent."""
    _overlapped(entry, token, done=True)


def _overlapped(entry, token, done=False):
    with WATCH_LOCK:
        watches = WATCHES.get(entry.get('id'), {})
        overlapped = watches.pop(token, True) if done else watches.get(token, True)
        if done and not watches:
            WATCHES.pop(entry.get('id'), None)
    return overlapped


def key(entry):
    return '%s-%s' % (entry.get('owner_pid'), entry.get('process_start'))


CONTEXT_LINE = detection_rules.pattern('codex', 'REPLIES_CONTEXT')


def is_noise(line):
    text = line.strip()
    return (not text or BOX.match(text) is not None or text.startswith('›')
            or ('Context' in text and ('% left' in text or '% used' in text)) or text.startswith('Tip:') or FOOTER.match(text) is not None or CONTEXT_LINE.match(text) is not None)


PICKER = detection_rules.pattern('codex', 'REPLIES_PICKER')
FOOTER = detection_rules.pattern('codex', 'REPLIES_FOOTER')
ITEM = re.compile(r'^\s*(?:[-*•◦]|\d+[.)])\s')


def unwrap(lines):
    """Join the lines a narrow terminal broke in the middle of a sentence; bullets, numbered items and blank lines stay apart."""
    result = []
    for line in lines:
        text = line.strip()
        if not text:
            result.append('')
        elif result and result[-1] and not ITEM.match(line):
            result[-1] += ('' if text.startswith('/') and '://' in result[-1] else ' ') + text
        else:
            result.append(text)
    return '\n'.join(result).strip()


def output_lines(screen):
    """Exclude the input and its wrapped continuations before diffing terminal-only replies."""
    prompt = False
    lines = []
    for line in screen.splitlines():
        text = line.strip()
        if text.startswith('›'):
            prompt = True
            continue
        if not text or re.match(r'^[•◦*]\s', text) or is_noise(line):
            prompt = False
        if not prompt and not SPINNER.search(text):
            lines.append(line.rstrip())
    return lines


def added_lines(before, after):
    """Lines the terminal gained between two screen captures, minus the prompt box and footer."""
    old, new = output_lines(before), output_lines(after)
    result = []
    for tag, _, _, start, end in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if tag in ('insert', 'replace'):
            result += [line for line in new[start:end] if not is_noise(line)]
    return [re.sub(r'^\s*[•◦]\s?', '', line).rstrip() for line in result]


LOGO = re.compile(r'[▀▄█▌▐░▒▓]+')
CLAUDE_LOGO = re.compile(r'[▀▄█▌▐▛▜▝▘▙▟░▒▓]+')


CLAUDE_BANNER_START = detection_rules.pattern('claude', 'BANNER_START')
CLAUDE_BANNER_END = detection_rules.pattern('claude', 'BANNER_END')
AGY_BANNER_END = detection_rules.pattern('antigravity', 'BANNER_END')


def banner_text(agent, screen):
    """What an agent prints when it starts (version, folder, model, tips, notices), as plain text; '' when none is on screen."""
    lines = screen.splitlines()
    if agent == 'codex':
        begin = next((i for i, line in enumerate(lines) if 'OpenAI Codex' in line), None)
        if begin is None:
            return ''
        block = []
        for line in lines[begin:]:
            if line.strip().startswith('›') or ('Context' in line and '·' in line):
                break
            block.append(line.strip().lstrip('>_').strip() if not block else line.strip())
    elif agent == 'antigravity':
        begin = next((i for i, line in enumerate(lines) if 'Antigravity CLI' in line), None)
        if begin is None:
            return ''
        block, previous_boxed = [], False
        for line in lines[begin:]:
            if AGY_BANNER_END.match(line):
                break
            boxed = line.strip().startswith('┃')
            text = re.sub(r'^\s*┃\s?', '', LOGO.sub(' ', line)).strip()
            if boxed and block and block[-1] and not previous_boxed:
                block.append('')
            previous_boxed = boxed
            if text and '@' not in text and text != 'esc to dismiss':
                block.append(text)
    elif agent == 'claude':
        begin = next((i for i, line in enumerate(lines) if CLAUDE_BANNER_START.search(line)), None)
        if begin is None:
            return ''
        block = []
        for line in lines[begin:begin + 12]:
            if CLAUDE_BANNER_END.match(line):
                break
            block.append(re.sub(r'^\s*▎\s?', '', CLAUDE_LOGO.sub(' ', line)).strip())
    else:
        return ''
    paragraphs, current = [], []
    for line in block + ['']:
        if line:
            current.append(line)
        elif current:
            wrapped = current[0].startswith('Tip') or len(current) > 3  # narrow panes wrap prose; short blocks are header lines
            paragraphs.append(''.join((' ' if index and not part.startswith('/') else '') + part for index, part in enumerate(current))
                              if wrapped else '\n'.join(current))
            current = []
    return '\n'.join(paragraphs)


def started_iso(entry):
    from agents import started_ms
    try:
        return datetime.fromtimestamp(started_ms(entry['process_start']) / 1000, timezone.utc).isoformat()
    except (KeyError, TypeError, ValueError, OSError):
        return datetime.now(timezone.utc).isoformat()


MISSED = {}  # process key -> when its banner was last looked for and not found
RETRY = 30


def capture_banner(entry, read):
    """Keep the start-up banner as the first chat notice of this agent process, once; it is on the terminal only."""
    if entry.get('agent') not in ('codex', 'antigravity', 'claude') or not entry.get('process_start'):
        return
    if time.monotonic() - MISSED.get(key(entry), -RETRY) < RETRY or any(n['id'] == 'terminal:banner' for n in saved(entry)):
        return  # a banner that has scrolled away is not worth a 500-line capture on every update
    try:
        text = banner_text(entry['agent'], read(entry))
    except Exception:
        return
    if not text:
        MISSED[key(entry)] = time.monotonic()
    else:
        notice = {'id': 'terminal:banner', 'role': 'assistant', 'kind': 'banner', 'text': text[:MAX_TEXT], 'time': started_iso(entry)}
        with LOCK:
            notices = [n for n in saved(entry) if n['id'] != 'terminal:banner'] + [notice]
            CACHE.mkdir(parents=True, exist_ok=True, mode=0o700)
            target = CACHE / (key(entry) + '.json')
            temporary = CACHE / (key(entry) + '.' + str(os.getpid()) + '.tmp')
            temporary.write_text(json.dumps(notices[-KEEP:]))
            temporary.chmod(0o600)
            temporary.replace(target)


def saved(entry):
    try:
        value = json.loads((CACHE / (key(entry) + '.json')).read_text())
        return value if isinstance(value, list) else []
    except (OSError, ValueError):
        return []


def add(entry, text):
    notice = {'id': 'terminal:' + uuid.uuid4().hex[:12], 'role': 'assistant', 'kind': 'notice', 'text': text[:MAX_TEXT],
              'time': datetime.now(timezone.utc).isoformat()}
    with LOCK:
        notices = (saved(entry) + [notice])[-KEEP:]
        CACHE.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = CACHE / (key(entry) + '.json')
        temporary = CACHE / (key(entry) + '.' + str(os.getpid()) + '.tmp')
        temporary.write_text(json.dumps(notices))
        temporary.chmod(0o600)
        temporary.replace(target)
    return notice


SIDE_MAX = 60000


def add_side(entry, question, answer):
    """Keep a /btw side question and its answer in the chat. Claude Code writes them to no file."""
    ident = 'terminal:side:' + hashlib.sha256((question + '\0' + answer).encode()).hexdigest()[:12]
    notice = {'id': ident, 'role': 'assistant', 'kind': 'side', 'title': question[:MAX_TEXT], 'text': answer[:SIDE_MAX],
              'time': datetime.now(timezone.utc).isoformat()}
    name = side_key(entry)
    with LOCK:
        old = saved_side(entry)
        if any(item.get('id') == ident for item in old):
            return None
        CACHE.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = CACHE / (name + '.json')
        temporary = CACHE / (name + '.' + str(os.getpid()) + '.tmp')
        temporary.write_text(json.dumps((old + [notice])[-KEEP:]))
        temporary.chmod(0o600)
        temporary.replace(target)
    return notice


def side_key(entry):
    """Side answers belong to the conversation: a resumed chat keeps them, and a new chat in the same process does not."""
    thread = entry.get('thread')
    return 'side-' + (hashlib.sha256(str(thread).encode()).hexdigest()[:32] if thread else key(entry))


def saved_side(entry):
    try:
        value = json.loads((CACHE / (side_key(entry) + '.json')).read_text())
        return value if isinstance(value, list) else []
    except (OSError, ValueError):
        return []


def reply_block(before, after):
    """Find the new block above the input, anchored to a suffix of the old history."""
    import terminal_input

    def above_input(screen):
        # The input box must verify by its footer: a picker's selected row ("› 2. ...") also starts with "›".
        rows = [line.rstrip() for line in screen.splitlines()]
        index = terminal_input.codex_composer_row(rows)
        return None if index is None else rows[:index]

    old, new = above_input(before), above_input(after)
    if old is None or new is None:
        return None
    old_text = [row for row in old if row]
    new_positions = [index for index, row in enumerate(new) if row]
    new_text = [new[index] for index in new_positions]
    for start in range(len(old_text)):
        overlap = len(old_text) - start
        if old_text[start:] == new_text[:overlap]:
            return new[new_positions[overlap - 1] + 1:] if overlap < len(new_text) else []
    return None


def cells(block):
    """Split the block into history cells. Codex puts a blank row between cells and starts each cell at column 0. A
    wrapped row follows its row with no blank, at any column; an indented row after a blank belongs to a card body,
    and the cell keeps one '' row for that blank."""
    out, after_blank = [], True
    for line in block:
        line = re.sub(r'^([•■])[\s\u200a]+', r'\1 ', line.rstrip())  # Codex puts a hair space after an error mark
        if not line.strip():
            after_blank = True
            continue
        if not out or (after_blank and not line[0].isspace()):
            out.append([])
        elif after_blank:
            out[-1].append('')
        out[-1].append(line)
        after_blank = False
    return out


def _one_message(text, prefix=False):
    """One message cell with this text; its rows may wrap at a word or inside a long path, never past a blank row."""
    def shape(found):
        if len(found) != 1 or found[0][0][0].isspace() or '' in found[0]:
            return False
        return found[0][0].startswith(text) if prefix else ' '.join(row.strip() for row in found[0]) == text
    return shape


def _status(found):
    """The /status echo, then the status card (status/card.rs at rust-v0.172.0), one cell since the card is indented:
    the title row first, and the Model, Directory, Permissions and Agents.md rows, which the card always draws, in
    this order. A card row at column 0 would start another cell."""
    if len(found) != 1 or found[0][0] != '/status' or len(found[0]) < 2:
        return False
    card = [row for row in found[0][1:] if row]
    if not card or not all(row.startswith('  ') for row in card) or not re.match(r'  >_ OpenAI Codex \(v\d', card[0]):
        return False
    labels = iter(('Model', 'Directory', 'Permissions', 'Agents.md'))
    label = next(labels)
    for row in card[1:]:
        if re.match(rf'  {re.escape(label)}:\s', row):
            label = next(labels, None)
            if label is None:
                return True
    return False


def _ps(found):
    """The /ps echo cell, then the terminals cell (history_cell/exec.rs at rust-v0.172.0): the header at column 0, then
    indented rows, the first one an item."""
    if len(found) != 2 or found[0] != ['/ps'] or found[1][0] != 'Background terminals':
        return False
    items = [row for row in found[1][1:] if row]
    return bool(items) and items[0].startswith('  • ') and all(row.startswith('  ') for row in items)


# The reply each captured command draws in Codex 0.172.0, read from live captures and the rust-v0.172.0 source. A
# command without a known shape is refused, never saved.
REPLY_SHAPES = {
    '/pwd': _one_message('• Current working directory: ', prefix=True),
    '/pwd x': _one_message('■ Usage: /pwd'),  # any argument to /pwd or /cwd
    '/status': _status,
    '/ps': _ps,
    '/debug-m-drop': _one_message('■ Memory maintenance: Not available in TUI yet.'),
    '/debug-m-update': _one_message('■ Memory maintenance: Not available in TUI yet.'),
}


def answers(command, block):
    """True when the new block is exactly the reply that this command draws: its own cells in its own shape."""
    command = (command or '').strip()  # the server decides on message.strip() (codex_local_command)
    if not command:
        return False
    words = command.split(maxsplit=1)
    if words[0] in ('/pwd', '/cwd'):  # one command with an alias
        key = '/pwd x' if len(words) == 2 else '/pwd'
    else:
        key = command
    shape = REPLY_SHAPES.get(key)
    return bool(shape) and shape(cells(block))


def record(entry, before, read, sleep=time.sleep, polls=8, mark=None, watch=None, command=None):
    """Save a settled block above the input unless the screen, the rollout or another send to the pane vetoes it."""
    try:
        return _record(entry, before, read, sleep, polls, mark, watch, command)
    finally:
        if watch is not None:
            _overlapped(entry, watch, done=True)


def _record(entry, before, read, sleep, polls, mark, watch, command):
    import terminal_input

    previous, after = None, before
    for poll in range(polls):
        sleep(0.4)
        try:
            after = read(entry)
        except Exception:
            return None
        if after == previous and poll >= 1:
            break
        previous = after
    if watch is not None and _overlapped(entry, watch):
        return None
    block = reply_block(before, after)
    if not block or any(PICKER.search(line) or SPINNER.search(line) or line.strip().startswith('›') for line in block):
        return None
    # The new block must be this command's reply and nothing else: another route (another endpoint, Termius) can add
    # a cell that no watch sees.
    if not answers(command, block):
        return None
    if terminal_input.codex_turn_since(entry.get('transcript'), mark):
        return None
    lines = [re.sub(r'^\s*[•◦]\s?', '', line).rstrip() for line in block if not line or not is_noise(line)]
    text = unwrap(lines)
    return add(entry, text) if text else None


def merge(entry, messages):
    """Put saved terminal replies among the chat messages by the time they were captured."""
    notices = saved(entry)
    if entry.get('agent') == 'codex':
        # Older captures mixed a wrapped input and the live spinner into slash replies.
        notices = [notice for notice in notices if notice.get('id') == 'terminal:banner' or not SPINNER.search(notice.get('text', ''))]
    if entry.get('agent') == 'claude':
        notices = notices + saved_side(entry)
    if not notices:
        return messages
    # saved before banners had their own, quieter style
    return insert_by_time(messages, [dict(n, kind='banner') if n['id'] == 'terminal:banner' else n for n in notices])

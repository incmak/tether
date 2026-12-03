"""Read Codex's agent command center and drive only the verified screen."""
from collections import Counter
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import unicodedata

import choice_state
import detection_rules
import paths
import prompt_actions
import terminal_input

VERSION = '0.172.0'
TITLE = 'Agent command center'
LOCK_TEXT = 'This conversation is open in another app'
LOCK_NEXT = 'Close it there and press R to continue here.'
LOCK_KEYS = '   r retry   f fork   ←/esc command center   ^c/q exit   ^t transcript'
# Open is off on every list (B832 review rounds 3-6). Codex 0.172.0 opens the thread id under its cursor, and the
# screen shows no id: a row's title, status and group are not task identity. Codex updates status and membership on
# its own (agents_overview_threads.rs), so a same-title task can take the row's place on any list, complete or not,
# with an equal digest. Its store cannot prove the count either (live rows without a store row, late renames). B871
# restores Open with a verified thread id through a channel that does not use the screen.
OPEN_REFUSAL = 'Codex shows no task ID here, so Tether cannot open a task safely. Open it in the terminal view.'
FILTER_NAMES = ('All', 'Needs you', 'Working', 'Ready', 'Inactive')
STATES = {'list', 'help', 'locked'}
ROW_ACTIONS = {'select', 'open'}
LIST_ACTIONS = ROW_ACTIONS | {'filter', 'group', 'more', 'new', 'back', 'scroll'}
LOCK_ACTIONS = {'retry': 'r', 'fork': 'f', 'center': 'Escape'}
ACTIONS = LIST_ACTIONS | {'close'} | LOCK_ACTIONS.keys()
HELP = (
    'Task shortcuts',
    'Navigate Tasks View',
    '↑ Up n New tab/shift+tab Filter',
    '↓ Down w New worktree f3 Search',
    'enter Open o Resume g Group',
    'pgup Page up f Fork',
    'pgdn Page down r Rename',
    'shift+↓ Next group x Stop',
    'shift+↑ Previous group a Archive',
    '^c Quit h Hide',
    'backspace Delete',
    'p Pin/unpin',
)
TITLE_ROW = detection_rules.pattern('codex', 'CENTER_TITLE', groups=1)
FILTER = detection_rules.pattern('codex', 'CENTER_FILTER', groups=2)
HEADER = detection_rules.pattern('codex', 'CENTER_HEADER', groups=5)
FOOTER = detection_rules.pattern('codex', 'CENTER_FOOTER', groups=1)
SECTION = detection_rules.pattern('codex', 'CENTER_SECTION', groups=3)
TASK = detection_rules.pattern('codex', 'CENTER_TASK', groups=3)
TASK_COLUMNS = detection_rules.pattern('codex', 'CENTER_TASK_COLUMNS', groups=2)
LOCK = detection_rules.pattern('codex', 'CENTER_LOCK')
FIELD = re.compile(r'([A-Z][\w /()-]*): (\S.*)')
HEX_DIGEST = re.compile(r'[a-fA-F0-9]{64}')
STEP = .15
SETTLE = 10
LEAVE = 40           # looks (6 s) for the screen after a key that leaves the list: Open loads the conversation first

_refusals = set()
_refusal_lock = threading.Lock()


def _styled(text, styles, *flags):
    return all(all(style[flag] for flag in flags) for char, style in zip(text, styles) if char != ' ')


def _filters(text, styles):
    chips = list(re.finditer(r'\S(?:.*?\S)?(?= {2,}|$)', text))
    if chips and chips[-1][0] == 'tab/shift+tab filter':
        chips.pop()
    found = []
    for chip in chips:
        match = FILTER.fullmatch(chip[0])
        if match is None:
            return None
        attrs = styles[chip.start():chip.end()]
        selected = _styled(chip[0], attrs, 'bold', 'underline')
        if not selected and (not _styled(chip[0], attrs, 'dim') or any(attr['underline'] for attr in attrs)):
            return None
        found.append({'name': match[1], 'count': int(match[2]), 'selected': selected})
    if tuple(chip['name'] for chip in found) == FILTER_NAMES and sum(chip['selected'] for chip in found) == 1:
        return found
    return None


def _frame(state, group=None, filters=None, *, sections=None, more_above=False, more_below=False,
           show_more=None, details=None, back=False, message=None):
    filters, sections = filters or [], sections or []
    selected = next((chip['name'] for chip in filters if chip['selected']), None)
    # The displayed order and names identify the list. Clock ticks and cursor movement do not.
    layout = [(section['title'], [(row['name'], row['status']) for row in section['rows']]) for section in sections]
    digest = hashlib.sha256(json.dumps([state, group, selected, layout], ensure_ascii=True).encode()).hexdigest()
    return dict(state=state, group=group, filters=filters, sections=sections, more_above=more_above,
                more_below=more_below, show_more=show_more, details=details, back=back, digest=digest, message=message,
                new_folder=None, new_refusal=None)


def _details(rows):
    """Read the detail pane's styled title, status, fields and blocks."""
    while rows and not rows[0][0]:
        rows = rows[1:]
    title = []
    while rows and rows[0][0] and _styled(*rows[0], 'bold'):
        title.append(rows[0][0])
        rows = rows[1:]
    while rows and not rows[0][0]:
        rows = rows[1:]
    if not title or not rows:
        return None
    status = rows[0][0]
    if status[:2] not in ('○ ', '● ') or status[2:] not in FILTER_NAMES[1:]:
        return None
    fields, blocks = [], []
    block = []
    label = None

    def finish_block(ended):
        # ended: a field or the next block label follows inside the pane. Codex 0.172.0 draws no closing border, and a
        # short pane cuts a wrapped value with no marker, so a block that runs to the pane's last row may go on.
        if label is not None:
            separator = '' if label in ('Project', 'Branch') else ' '
            # A blank row inside a block (Last message, Prompt) starts a new paragraph.
            paragraphs, lines = [], []
            for line in block + ['']:
                if line:
                    lines.append(line)
                elif lines:
                    paragraphs.append(separator.join(lines))
                    lines = []
            while block and not block[-1]:
                block.pop()
            # rows: terminal rows the value fills. Codex 0.172.0 drops spaces where it wraps (wrapping.rs), so only a
            # one-row value is the exact text.
            blocks.append({'label': label, 'text': '\n\n'.join(paragraphs), 'complete': ended, 'rows': len(block)})
            block.clear()

    for text, styles in rows[1:]:
        field = FIELD.fullmatch(text)
        if field and _styled(text[:field.end(1) + 1], styles, 'dim'):
            finish_block(True)
            label = None
            fields.append({'label': field[1], 'value': field[2]})
        elif not text:
            if label is not None:
                block.append('')
        elif _styled(text, styles, 'dim') and text != '…':
            finish_block(True)
            label = text
        elif label is not None:
            block.append(text)
        else:
            return None
    finish_block(False)
    if any(not item['text'] for item in blocks):
        return None
    title = ' '.join(title)
    content = [title, *(_block_text(blocks, label) for label in ('Project', 'Branch', 'Prompt'))]
    content.extend((field['label'], field['value']) for field in fields if field['label'] != 'Tokens')
    identity = hashlib.sha256(json.dumps(content, ensure_ascii=True).encode()).hexdigest()
    return dict(title=title, status=status[2:], fields=fields, blocks=blocks, identity=identity)


def _new_target(center):
    """The folder New starts in, or why Tether cannot tell: (folder, None) or (None, reason).

    Codex starts a new task in the marked task's folder. The details Project block names it, and it counts only when the
    frame proves the block ended (see _details): a cut path would name another folder.
    """
    details = center['details']
    marked_task = any(row_key is not None and selected for row_key, selected in _positions(center))
    block = next((block for block in details['blocks'] if block['label'] == 'Project'), None) if details and marked_task else None
    if block is None:
        return None, 'Codex does not show which folder a new task starts in. Mark a task, or widen the terminal so Codex shows its details'
    # No resize fixes these: the details pane stays 38 columns wide once it shows (agent_center/render.rs).
    if not block['complete']:
        return None, 'Codex does not show the whole folder of the marked task'
    if block['rows'] != 1:
        return None, 'Codex wraps this folder, and a wrap can drop characters'
    if not _folder_on_disk(block['text']):
        return None, 'Tether cannot match the folder Codex shows to exactly one folder on this computer'
    return block['text'], None


# Characters the terminal renderer drops or cannot show as themselves: zero-width and format characters (U+200B,
# soft hyphen, bidi marks), controls, combining marks, line and paragraph separators, unassigned and private code
# points, and whitespace other than a plain space. Ratatui skips zero-width graphemes even on one row
# (ratatui-widgets 0.3.2 paragraph.rs), so a name that holds one can show as another name.
_DROPPED = frozenset(('Cc', 'Cf', 'Cs', 'Co', 'Cn', 'Mn', 'Me', 'Zl', 'Zp'))


def _dropped(char):
    return unicodedata.category(char) in _DROPPED or (char.isspace() and char != ' ')


def _rendered(name, last):
    """A folder name as the Codex 0.172.0 screen shows it. A trailing space at the end of the path does not show."""
    shown = ''.join(char for char in name if not _dropped(char))
    return shown.rstrip() if last else shown


_listings = {}  # folder -> (mtime_ns, {rendered name: [names]}, {rendered name without trailing space: [names]})


def _listing(folder):
    """The folder's names by how the screen shows them. A folder's mtime changes when an entry is added, removed or
    renamed. File times move in coarse kernel ticks, so a listing is kept only when the folder last changed more than
    a second ago: a later change then always gives another mtime."""
    mtime = os.stat(folder).st_mtime_ns
    cached = _listings.get(folder)
    if cached is None or cached[0] != mtime:
        inner, last = {}, {}
        for name in os.listdir(folder):
            inner.setdefault(_rendered(name, False), []).append(name)
            last.setdefault(_rendered(name, True), []).append(name)
        cached = (mtime, inner, last)
        if time.time_ns() - mtime > 1_000_000_000:
            if len(_listings) > 256:
                _listings.clear()
            _listings[folder] = cached
    return cached


def _folder_on_disk(shown):
    """True when the one-row path Codex shows names exactly one folder here.

    Tether compares in the renderer's space. At each level of the path, exactly one name on disk must render as the
    shown name, and that name must equal it: no character the renderer drops, no trailing whitespace. Codex writes
    the home folder as ~.
    """
    path = os.path.expanduser(shown) if shown == '~' or shown.startswith('~/') else shown
    if not os.path.isabs(path) or '…' in path or path != path.strip() or any(_dropped(char) for char in path):
        return False
    parts = [part for part in path.split('/') if part]
    current = '/'
    for index, part in enumerate(parts):
        last = index == len(parts) - 1
        try:
            listing = _listing(current)
        except OSError:
            return False
        if listing[2 if last else 1].get(part) != [part]:
            return False
        current = os.path.join(current, part)
    return os.path.isdir(current)


def _block_text(blocks, label):
    return next((block['text'] for block in blocks if block['label'] == label), None)


def _column_index(text, column):
    """Convert a terminal cell column to a string index, including wide task title characters."""
    width = 0
    for index, char in enumerate(text):
        if width == column:
            return index
        width += choice_state._cell_width(char)
        if width > column:
            break
    return None


def _list(rows, group, filters, footer):
    head = HEADER.fullmatch(rows[3][0])
    if head is None:
        return 'unrecognized Tasks header'
    scroll = head[1]
    status_column = head.start(2)
    updated_end = head.end(3)
    divider_column = head.start(4)
    has_details = bool(head[5])
    sections, details, occurrences = [], [], Counter()
    show_more = None
    more_below = scroll == '↓'
    selected = 0
    for text, styles in rows[4:-1]:
        if divider_column >= 0:
            at = _column_index(text, divider_column)
            if at is None or text[at] != '│' or not styles[at]['dim'] or text[at + 1:at + 2] not in ('', ' '):
                return 'invalid Task details divider'
            right = text[at + 2:]
            details.append((right, styles[at + 2:]))
            text = text[:at].rstrip()
        if not text:
            continue
        if show_more is not None:
            return 'row after Show more'
        if more_below and scroll != '↓':
            return 'row after the more-below marker'
        if text == '  ↓':
            # A list taller than the pane: a row with only ↓ under the visible rows.
            more_below = True
            continue
        cursor = text.startswith('  › ')
        if text in ('      Show more', '  ›   Show more'):
            show_more = {'selected': cursor, 'loading': False}
        elif text in ('      Loading more…', '  ›   Loading more…'):
            # Codex 0.172.0 shows this in place of Show more while the next page loads (captured live).
            show_more = {'selected': cursor, 'loading': True}
        elif task := TASK.fullmatch(text):
            if not sections:
                if scroll != '↑':
                    return 'task without a section'
                # Scrolled down: the first rows belong to a group whose header is above the visible rows.
                sections.append(dict(title=None, count=None, total=None, rows=[]))
            name, status, updated = task[3], None, None
            if status_column >= 0:
                at = _column_index(text, status_column)
                columns = TASK_COLUMNS.fullmatch(text[at:]) if at is not None else None
                if (columns is None or at - 2 <= task.start(3) or text[at - 2:at] != '  '
                        or choice_state.terminal_columns(text) != updated_end):
                    return 'unrecognized Status or Updated column'
                name = text[task.start(3):at].rstrip()
                status, updated = columns.groups()
            section = sections[-1]
            identity = section['title'], name
            section['rows'].append(dict(name=name, truncated=name.endswith('…'), mark=task[2], status=status,
                                        updated=updated, selected=cursor, occurrence=occurrences[identity]))
            occurrences[identity] += 1
        elif (section := SECTION.fullmatch(text)) and _styled(text, styles, 'dim'):
            sections.append(dict(title=section[1], count=int(section[2]),
                                 total=int(section[3]) if section[3] else int(section[2]), rows=[]))
        else:
            return 'unrecognized task list row'
        if cursor != styles[2]['reverse']:
            return 'unrecognized cursor style'
        selected += cursor
    if selected > 1:
        return 'multiple selected rows'
    if scroll == ' ' and not more_below and show_more is None and any(len(section['rows']) != section['count'] for section in sections):
        return 'section count does not match its rows'

    if has_details:
        details = _details(details)
        if details is None:
            return 'unrecognized Task details'
    elif any(text for text, _ in details):
        return 'Task details without a heading'
    else:
        details = None
    center = _frame('list', group, filters, sections=sections, more_above=scroll == '↑', more_below=more_below,
                    show_more=show_more, details=details, back=bool(footer[1]))
    for section in sections:
        for row in section['rows']:
            row['open_refusal'] = OPEN_REFUSAL
    # The card offers New only for the folder act() will accept, and otherwise shows the same reason.
    folder, refusal = _new_target(center)
    action = ('Or use the terminal view' if refusal and refusal.startswith('Codex does not show which folder')
              else 'Open this folder from the terminal view')
    center.update(new_folder=folder, new_refusal=refusal and f'{refusal}. {action} for Codex {VERSION}.')
    return center


def _parse(styled_frame):
    """Return a parsed frame or a short refusal reason."""
    rows = choice_state._rows(styled_frame)
    while rows and not rows[-1][0]:
        rows.pop()
    if rows and rows[-1][0] == LOCK_KEYS:
        # The previous chat can remain visible above the lock. Only the lock's trailing block is chrome.
        lock = [text for text, _ in rows if text][-3:]
        if len(lock) == 3 and LOCK.fullmatch(lock[0]) and lock[1] == '      ' + LOCK_NEXT:
            return _frame('locked', message=f'{LOCK_TEXT}.')  # the card words the next step itself
        return 'unrecognized conversation lock'
    if len(rows) < 5 or (title := TITLE_ROW.fullmatch(rows[0][0])) is None:
        return 'no complete title row'
    filters = _filters(*rows[1])
    if filters is None:
        return 'no complete filter row'
    if not re.fullmatch(r'  ─{3,}', rows[2][0]):
        return 'no rule row'
    if rows[3][0] == '  Task shortcuts':
        body = tuple(' '.join(text.split()) for text, _ in rows[3:-1] if text)
        if body != HELP or rows[-1][0] != '  esc back':
            return 'unrecognized Task shortcuts'
        return _frame('help', title[1], filters, back=True)
    footer = FOOTER.fullmatch(rows[-1][0])
    if footer is None:
        return 'no complete footer row'
    return _list(rows, title[1], filters, footer)


def parse(styled_frame):
    """Return the structured command center, or None for an unrecognized frame."""
    result = _parse(styled_frame)
    return result if isinstance(result, dict) else None


def _version_note(version):
    return '' if version == VERSION else f' Tether was checked against Codex {VERSION}.'


def on_screen(styled_screen):
    """The command center fills the pane: its title is the first row. A chat that quotes the title does not count."""
    first = prompt_actions.plain(styled_screen.split('\n', 1)[0])
    return first.startswith('  ' + TITLE + '  ')


def read(entry, styled_screen, *, parse_screen=None):
    """Use the status reader's existing capture and per-frame memo."""
    if entry['agent'] != 'codex' or not (on_screen(styled_screen) or LOCK_TEXT in styled_screen):
        return None
    result = (parse_screen or terminal_input._parse_screen)(_parse, styled_screen)
    if isinstance(result, dict):
        return result
    if on_screen(styled_screen):
        version = terminal_input._agent_version(entry)
        with _refusal_lock:
            if (version, result) not in _refusals:
                _refusals.add((version, result))
                name = f'Codex {version}' if version else 'This Codex version'
                print(f'{name}: agent command center did not match ({result}).{_version_note(version)}',
                      file=sys.stderr, flush=True)
    return None


def _clean(text):
    return isinstance(text, str) and bool(text.strip()) and not any(
        unicodedata.category(char) in ('Cc', 'Cs') for char in text)


def validate(body):
    """Validate the card payload, including the pane and conversation binding."""
    action, state = body.get('action'), body.get('state')
    if not isinstance(action, str) or action not in ACTIONS or not isinstance(state, str) or state not in STATES:
        raise ValueError('Choose a command center action.')
    extra = {
        'open': {'row', 'identity'}, 'select': {'row'}, 'new': {'folder'},
        'filter': {'name'}, 'scroll': {'direction'},
    }.get(action, set())
    if body.keys() - ({'session', 'thread', 'action', 'state', 'digest'} | extra):
        raise ValueError('Invalid command center request.')
    session, thread = body.get('session'), body.get('thread')
    if not isinstance(session, str) or not re.fullmatch(r'%[0-9]+', session) or (thread is not None and not _clean(thread)):
        raise ValueError('Select a Codex tab.')
    # Open must name the list it was picked from: act() refuses Enter when the loaded rows changed.
    if ('digest' in body or action == 'open') and (not isinstance(body.get('digest'), str) or not HEX_DIGEST.fullmatch(body['digest'])):
        raise ValueError('Invalid command center digest.')
    identity = body.get('identity')
    if action == 'open' and identity is not None and (not isinstance(identity, str) or not HEX_DIGEST.fullmatch(identity)):
        raise ValueError('Invalid command center identity.')
    if action == 'new' and not _clean(body.get('folder')):
        raise ValueError('Check the folder on the New button.')
    if action == 'scroll' and body.get('direction') not in ('Up', 'Down'):
        raise ValueError('Choose a scroll direction.')
    if action == 'filter' and body.get('name') not in FILTER_NAMES:
        raise ValueError('Choose a command center filter.')
    if action in ROW_ACTIONS:
        row = body.get('row')
        if (not isinstance(row, dict) or row.keys() != {'section', 'name', 'occurrence'}
                or not (row['section'] is None or _clean(row['section'])) or not _clean(row['name'])
                or type(row['occurrence']) is not int or row['occurrence'] < 0):
            raise ValueError('Choose a command center task.')


class Changed(RuntimeError):
    """The requested action could not be verified against the screen."""


def _positions(center):
    """Cursor positions in key order, skipping group headers and blank rows."""
    positions = [((section['title'], row['name'], row['occurrence']), row['selected'])
                 for section in center['sections'] for row in section['rows']]
    if center['show_more'] is not None:
        positions.append((None, center['show_more']['selected']))
    return positions


def _cursor(positions):
    return next((index for index, (_, selected) in enumerate(positions) if selected), None)


def act(entry, body, run=subprocess.run, sleep=time.sleep):
    """Run one verified card action. The caller holds SEND_LOCK and has verified the pane."""
    action = body['action']
    state = body['state']

    def changed(reason):
        version = terminal_input._agent_version(entry)
        name = f'Codex {version}' if version else 'this Codex version'
        return Changed(f'{reason.rstrip(".")}. Use the terminal view for {name}.{_version_note(version)}')

    def capture():
        return run([paths.TMUX, 'capture-pane', '-p', '-e', '-t', entry['id']],
                   check=True, capture_output=True, text=True, timeout=5).stdout

    def check(result):
        if isinstance(result, str):
            raise changed(f'The agent command center did not match what Tether reads ({result})')
        if state != result['state']:
            raise changed('The agent command center changed. Review the screen before trying again')
        return result

    def send_key(key):
        pane = entry['id']
        # tmux checks the pane's mode and delivers the key in the same command queue.
        result = run([paths.TMUX, 'if-shell', '-F', '-t', pane, '#{pane_in_mode}',
                      'display-message -p in-mode', f'send-keys -t {pane} {key}'],
                     check=True, capture_output=True, text=True, timeout=5)
        if result.stdout.strip() == 'in-mode':
            raise changed('The terminal is in copy mode. Leave it, then try again')

    def step(key, expected, *, leaving=False):
        send_key(key)
        for _ in range(LEAVE if leaving else SETTLE):
            sleep(STEP)
            screen = capture()
            result = _parse(screen)
            if leaving:
                if expected(result, screen):
                    return
            elif expected(check(result)):
                return result
        if leaving:
            raise changed('Codex did not show the next screen in time. Check the terminal view')
        raise changed('Could not confirm the command center action')

    def move(center, target, guard=None):
        def locate(positions):
            index = next((i for i, (identity, _) in enumerate(positions) if identity == target), None)
            if index is None:
                raise changed('The task list changed. Pick the task again.')
            return index

        limit = len(_positions(center)) + 5
        for presses in range(limit + 1):
            if guard:
                guard(center)  # on every fresh frame, before the next arrow key
            positions = _positions(center)
            at, to = _cursor(positions), locate(positions)
            if at == to:
                return
            if presses == limit:
                break
            if at is None:
                raise changed('The task list cursor is no longer visible')
            before = positions[at][0]

            def moved(current):
                positions_now = _positions(current)
                locate(positions_now)
                index = _cursor(positions_now)
                return index is not None and positions_now[index][0] != before

            center = step('Down' if at < to else 'Up', moved)
        raise changed('Could not move to that task')

    def left_center(result, screen):
        if isinstance(result, dict):
            # Retry shows the lock screen again while the other app still holds the task.
            return result['state'] == 'locked' and action == 'retry'
        plain = prompt_actions.plain(screen)
        lines = plain.splitlines()
        # New in an untrusted folder asks to trust it; Retry and Fork can ask for the folder. The menu card answers.
        return terminal_input.codex_composer_ready(plain) or (
            action in ('new', 'retry', 'fork') and bool(terminal_input.menu_open('codex', lines)))

    if entry['agent'] != 'codex':
        raise changed('The agent command center requires a Codex pane')
    if action == 'open':
        raise changed(OPEN_REFUSAL)  # before any capture or key; an older card can still send it
    center = check(_parse(capture()))
    if state == 'locked' and action in LOCK_ACTIONS:
        expected = (lambda result, _: isinstance(result, dict) and result['state'] == 'list') if action == 'center' else left_center
        step(LOCK_ACTIONS[action], expected, leaving=True)
    elif state == 'help' and action == 'close':
        step('Escape', lambda result, _: isinstance(result, dict) and result['state'] == 'list', leaving=True)
    elif state != 'list' or action not in LIST_ACTIONS:
        raise changed('This screen does not offer that command center action')
    elif action == 'group':
        step('g', lambda result: result['group'] != center['group'])
    elif action == 'filter':
        target = FILTER_NAMES.index(body['name'])
        current = FILTER_NAMES.index(next(chip['name'] for chip in center['filters'] if chip['selected']))
        forward = (target - current) % len(FILTER_NAMES)
        direction = 1 if forward <= len(FILTER_NAMES) // 2 else -1
        for distance in range(1, min(forward, len(FILTER_NAMES) - forward) + 1):
            index = (current + direction * distance) % len(FILTER_NAMES)
            step('Tab' if direction == 1 else 'BTab', lambda result: result['filters'][index]['selected'])
    elif action == 'scroll':
        # Rows above or below the visible window: mark the edge row, then one more arrow scrolls the list.
        positions = [identity for identity, _ in _positions(center) if identity is not None]
        if not positions or not center['more_above' if body['direction'] == 'Up' else 'more_below']:
            raise changed('There are no more tasks that way')
        edge = positions[0 if body['direction'] == 'Up' else -1]
        move(center, edge)
        center = check(_parse(capture()))
        tasks = [identity for identity, _ in _positions(center) if identity is not None]
        flag = 'more_above' if body['direction'] == 'Up' else 'more_below'
        # The arrow wraps at the ends of the list, so press it only on the edge row while the list says more is there.
        if not center[flag] or (edge, True) not in _positions(center) or tasks[0 if body['direction'] == 'Up' else -1] != edge:
            raise changed('The task list changed. Try again.')

        def scrolled(result):
            rows = [(identity, selected) for identity, selected in _positions(result) if identity is not None]
            at = next((index for index, (_, selected) in enumerate(rows) if selected), None)
            # The cursor sits on a new row at the same edge: never on Show more, never back at the other end.
            return at == (0 if body['direction'] == 'Up' else len(rows) - 1) and rows[at][0] != edge

        step(body['direction'], scrolled)
    elif action == 'select' or action == 'more':
        row = body.get('row')
        target = (row['section'], row['name'], row['occurrence']) if action == 'select' else None

        def loading(result):
            # Codex 0.172.0 shows "Loading more…" while a page loads; a key then would queue behind it. Refuse before
            # any key: on the first frame, on each frame before an arrow key, and on the frame read just before Enter.
            if action == 'more' and (result['show_more'] or {}).get('loading'):
                raise changed('Codex is still loading more tasks. Wait for the list, then try again')

        move(center, target, loading)
        if action == 'select':
            return
        center = check(_parse(capture()))
        loading(center)
        positions = _positions(center)
        if (target, True) not in positions:
            raise changed('The task list changed. Pick the task again.')
        before = [chip['count'] for chip in center['filters']]
        step('Enter', lambda result: not (result['show_more'] or {}).get('loading') and (
            result['digest'] != center['digest'] or result['show_more'] is None
            or any(chip['count'] > old for chip, old in zip(result['filters'], before))))
    elif action == 'new':
        folder, refusal = _new_target(center)
        if refusal:
            raise changed(refusal)
        if folder != body['folder']:
            raise changed('The marked task changed. Check the folder on the New button, then try again.')
        step('n', left_center, leaving=True)
    elif center['back']:
        step('Escape', left_center, leaving=True)
    else:
        raise changed('The agent command center does not offer Esc to return to chat')

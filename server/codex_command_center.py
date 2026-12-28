"""Read Codex's agent command center screen."""
from collections import Counter
import hashlib
import json
import re
import sys
import threading

import choice_state
import detection_rules
import prompt_actions
import terminal_input

VERSION = '0.172.0'
TITLE = 'Agent command center'
LOCK_TEXT = 'This conversation is open in another app'
LOCK_NEXT = 'Close it there and press R to continue here.'
LOCK_KEYS = '   r retry   f fork   ←/esc command center   ^c/q exit   ^t transcript'
# Codex 0.172.0 draws the lock card at any width and names a remapped Left key in its footer (rendering.rs
# read_only_card_lines and footer_lines). A later version may reword it. The card replaces the composer.
LOCK_MARK = '  🔒 '
# The card reads the screen and sends nothing. Every key goes through the terminal view.
# tmux cannot check the screen and send a key in one step. A key's meaning depends on the screen and the live
# keymap, which /cd can replace. B871 and B880 bring back actions through a channel that does not use the screen.
FILTER_NAMES = ('All', 'Needs you', 'Working', 'Ready', 'Inactive')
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
# At 44 and 60 columns Codex 0.172.0 can clip the filter row and the rest of this footer.
CLIPPED_FOOTER = re.compile(r'  \? help(  esc back)?  ↑/↓ move  enter open(?: …|  n new)')
SECTION = detection_rules.pattern('codex', 'CENTER_SECTION', groups=3)
TASK = detection_rules.pattern('codex', 'CENTER_TASK', groups=3)
TASK_COLUMNS = detection_rules.pattern('codex', 'CENTER_TASK_COLUMNS', groups=2)
LOCK = detection_rules.pattern('codex', 'CENTER_LOCK')
FIELD = re.compile(r'([A-Z][\w /()-]*): (\S.*)')

_refusals = set()
_refusal_lock = threading.Lock()


def _styled(text, styles, *flags):
    return all(all(style[flag] for flag in flags) for char, style in zip(text, styles) if char != ' ')


def _filters(text, styles, *, allow_clipped=False):
    chips = list(re.finditer(r'\S(?:.*?\S)?(?= {2,}|$)', text))
    clipped = allow_clipped and chips and chips[-1][0] == '›' and styles[chips[-1].start()]['dim']
    if clipped:
        chips.pop()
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
    names = FILTER_NAMES[:len(found)] if clipped and 0 < len(found) < len(FILTER_NAMES) else FILTER_NAMES
    if tuple(chip['name'] for chip in found) == names and sum(chip['selected'] for chip in found) == 1:
        return found
    return None


def _frame(state, group=None, filters=None, *, sections=None, more_above=False, more_below=False,
           show_more=None, details=None, back=False, message=None):
    return dict(state=state, group=group, filters=filters or [], sections=sections or [], more_above=more_above,
                more_below=more_below, show_more=show_more, details=details, back=back, message=message)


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

    def finish_block():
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
            blocks.append({'label': label, 'text': '\n\n'.join(paragraphs)})
            block.clear()

    for text, styles in rows[1:]:
        field = FIELD.fullmatch(text)
        if field and _styled(text[:field.end(1) + 1], styles, 'dim'):
            finish_block()
            label = None
            fields.append({'label': field[1], 'value': field[2]})
        elif not text:
            if label is not None:
                block.append('')
        elif _styled(text, styles, 'dim') and text != '…':
            finish_block()
            label = text
        elif label is not None:
            block.append(text)
        else:
            return None
    finish_block()
    if any(not item['text'] for item in blocks):
        return None
    title = ' '.join(title)
    content = [title, *(_block_text(blocks, label) for label in ('Project', 'Branch', 'Prompt'))]
    content.extend((field['label'], field['value']) for field in fields if field['label'] != 'Tokens')
    identity = hashlib.sha256(json.dumps(content, ensure_ascii=True).encode()).hexdigest()
    return dict(title=title, status=status[2:], fields=fields, blocks=blocks, identity=identity)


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
    return _frame('list', group, filters, sections=sections, more_above=scroll == '↑', more_below=more_below,
                  show_more=show_more, details=details, back=bool(footer[1]))


def _composer_footer(rows):
    """Codex's composer footer below a draft: the model status row or the Ultra banner, or the hint row last (with the
    queue and Plan mode hints mapped as terminal_input.codex_composer_row maps them). A 🔒 card has none of them."""
    rows = [row.strip() for row in rows if row.strip()]
    if not rows:
        return False
    if terminal_input.CODEX_CONTEXT_LEFT.search('  ' + rows[-1]):
        return True  # An empty status line leaves the context there (B1692).
    if (goal := terminal_input.CODEX_GOAL.match('  ' + rows[-1])) and not goal[1]:
        return True  # In a narrow pane a goal label can stand alone there (B1815).
    last = terminal_input.codex_without_plan('  ' + rows[-1])
    last = terminal_input.CODEX_QUEUE_HINT.sub('  ← for agents', last).strip()
    return (terminal_input.CODEX_HINT_ROW.fullmatch(last) is not None
            or any(row == 'U L T R A' or terminal_input.CODEX_STATUS_START.match(row) for row in rows))


def _strong(style):
    return style['bold'] and not style['reverse']  # Codex's composer bolds draft text only in a reversed search match


def _card_title(text, styles):
    """Codex draws the card's title bold after the 🔒 (rendering.rs card_lines, read_only_card_lines). A typed draft
    is plain text, so a draft row that quotes the card is not a title."""
    if not text.startswith(LOCK_MARK):
        return False
    start = len(LOCK_MARK)
    while start < len(text) and text[start] == ' ':
        start += 1
    end = text.find('  ', start)  # a wide lock card puts its retry hint on the title row, after a gap
    end = len(text) if end < 0 else end
    return end > start and all(text[at] == ' ' or _strong(styles[at]) for at in range(start, end))


def _card_description(rows):
    """Codex always draws the card's message dim below the title (read-only reason, provider error message)."""
    return any(text.strip() and all(char == ' ' or (style['dim'] and not style['bold']) for char, style in zip(text, styles))
               for text, styles in rows)


# A label follows its key after one space, or on the next row when Codex wraps between them; it may wrap itself.
LABEL = re.compile(r'(?: |[ ]*\n[ ]*)[^\s·][^\n]*?(?:\n[^\n]*?)*\s*')
LABEL_THEN_NEXT = re.compile(LABEL.pattern[:-3] + r'(?:   | · |[ ]*·?[ ]*\n[ ]*·?[ ]*)')


def _card_keys(rows):
    """Codex's key rows under the card (rendering.rs footer_lines): a bold key, a space and a plain label for each
    item, the items apart by '   ' (lock) or ' · ' (provider error), wrapped onto up to four rows. At least two items."""
    cells = []
    for row, (text, styles) in enumerate(rows):
        cells += [('\n', False)] * bool(row) + [(char, _strong(style)) for char, style in zip(text, styles)]
    runs = []  # [bold, text]: one run per stretch of bold or plain characters, rows joined by a plain newline
    for char, strong in cells:
        if runs and runs[-1][0] == strong:
            runs[-1][1] += char
        else:
            runs.append([strong, char])
    if runs and not runs[0][0] and not runs[0][1].strip():
        runs.pop(0)
    if len(runs) < 4 or len(runs) % 2 or not all(strong == (at % 2 == 0) for at, (strong, _) in enumerate(runs)):
        return False
    for at, (_, text) in enumerate(runs):
        if at % 2 == 0:
            if not text.strip() or text != text.strip():
                return False
        elif (LABEL if at == len(runs) - 1 else LABEL_THEN_NEXT).fullmatch(text) is None:
            return False
    return True


def _blocked_card(rows):
    """A 🔒 card at the foot of the screen in place of the composer, in any layout or wording: the lock, a provider
    error (Codex 0.172.0 draws both alike). The card needs Codex's own chrome (review 20): a bold title after the 🔒
    and a dim message in the block above the last blank row, and at most four key rows of bold keys with plain labels
    below it. A screen
    with a live input box is a chat, even when a draft holds a 🔒 row (review 19)."""
    rows = list(rows)
    while rows and not rows[-1][0].strip():
        rows.pop()
    texts = [text for text, _ in rows]
    if terminal_input.codex_composer_row(texts) is not None:
        return False
    blank = next((at for at in range(len(texts) - 1, -1, -1) if not texts[at].strip()), None)
    if blank is None or len(texts) - blank - 1 > 4:
        return False
    top = next((at + 1 for at in range(blank - 1, -1, -1) if not texts[at].strip()), 0)
    card, keys = rows[top:blank], rows[blank + 1:]
    if _composer_footer(texts[blank + 1:]) or any(
            text.startswith(terminal_input.PROMPT_MARKERS['codex']) for text, _ in card + keys):
        return False
    return bool(card) and _card_title(*card[0]) and _card_description(card[1:]) and _card_keys(keys)


def _parse(styled_frame, *, allow_clipped=False):
    """Return a parsed frame or a short refusal reason."""
    rows = choice_state._rows(styled_frame)
    while rows and not rows[-1][0]:
        rows.pop()
    if rows and rows[-1][0] == LOCK_KEYS and _blocked_card(rows):
        # The previous chat can remain visible above the lock. Only the lock's trailing block is chrome. The text
        # alone is not the card: a draft can hold it word for word, so the card's styling must be there too (review 21).
        lock = [text for text, _ in rows if text][-3:]
        if len(lock) == 3 and LOCK.fullmatch(lock[0]) and lock[1] == '      ' + LOCK_NEXT:
            return _frame('locked', message=f'{LOCK_TEXT}.')  # the card words the next step itself
        return 'unrecognized conversation lock'
    if _blocked_card(rows):
        # A wrapped card, a remapped key or a provider error: its keys may not be the ones the card names.
        return 'unrecognized blocked card'
    if len(rows) < 5 or (title := TITLE_ROW.fullmatch(rows[0][0])) is None:
        return 'no complete title row'
    filters = _filters(*rows[1], allow_clipped=allow_clipped)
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
    if footer is None and allow_clipped and len(filters) < len(FILTER_NAMES):
        footer = CLIPPED_FOOTER.fullmatch(rows[-1][0])
    if footer is None:
        return 'no complete footer row'
    return _list(rows, title[1], filters, footer)


def parse(styled_frame, *, allow_clipped=False):
    """Parse the command center. Closing may recognize known clipped chrome without using it to drive the screen."""
    result = _parse(styled_frame, allow_clipped=allow_clipped)
    return result if isinstance(result, dict) else None


def _version_note(version):
    return '' if version == VERSION else f' Tether was checked against Codex {VERSION}.'


def on_screen(styled_screen):
    """The command center fills the pane: its title is the first row. A chat that quotes the title does not count."""
    first = prompt_actions.plain(styled_screen.split('\n', 1)[0])
    return first.startswith('  ' + TITLE + '  ')


def _kind(styled_screen):
    """'list' for the command center, 'blocked' for a 🔒 card (its cause is not read), None for any other screen."""
    if on_screen(styled_screen):
        return 'list'
    if '🔒' in styled_screen and _blocked_card(choice_state._rows(styled_screen)):
        return 'blocked'
    return None


def refusal(entry, kind):
    """What the card says when the reader refused this screen. It names the Codex version (AGENTS.md rule 5)."""
    what = 'screen' if kind == 'blocked' else 'command center'
    version = terminal_input._agent_version(entry)
    if version is None:
        return f'Tether cannot read this {what}, and cannot tell which Codex version runs here.{_version_note(version)}'
    return f'Tether cannot read this {what} in Codex {version}.{_version_note(version)}'


def unread(entry, styled_screen):
    """The screen is the command center or its lock card, but the reader refused it: the card offers no keys."""
    if entry['agent'] != 'codex' or (kind := _kind(styled_screen)) is None:
        return None
    return {'kind': kind, 'message': refusal(entry, kind)}


def read(entry, styled_screen, *, parse_screen=None):
    """Use the status reader's existing capture and per-frame memo."""
    if entry['agent'] != 'codex' or not (on_screen(styled_screen) or LOCK_TEXT in styled_screen or '🔒' in styled_screen):
        return None
    result = (parse_screen or terminal_input._parse_screen)(_parse, styled_screen)
    if isinstance(result, dict):
        return result
    if _kind(styled_screen):
        version = terminal_input._agent_version(entry)
        with _refusal_lock:
            if (version, result) not in _refusals:
                _refusals.add((version, result))
                name = f'Codex {version}' if version else 'This Codex version'
                print(f'{name}: agent command center did not match ({result}).{_version_note(version)}',
                      file=sys.stderr, flush=True)
    return None

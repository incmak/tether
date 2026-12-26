"""Read-only choice state from one tmux -e frame. This grants no key authority.

IDs are visible numbers, or frame-local zero-based row indices. Focus is an
index into items, not an input-focus claim. A bare overflow arrow has count -1
(present, count unknown). No transcript or title supplies missing screen state.
"""
import re
from types import MappingProxyType
import unicodedata

import codex_efforts
import detection_rules


SGR = re.compile(r'\x1b\[([0-9;:]*)m')
OSC = re.compile(r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)')
INVALID_ROW = re.compile(r'[\x00-\x08\x0a-\x1f]')
RULE = re.compile(r'^[\s─━│┃╭╮╰╯┌┐└┘├┤┬┴┼═║-]*$')
ROW = re.compile(r'^(?P<indent>\s*)(?:(?P<cursor>[>❯›])\s+)?'
                 r'(?:(?P<number>\d+)[.)]\s+)?'
                 r'(?:(?P<box>\[[xX× ]\]|[☒☑☐◉◯\u25ef✔✓])\s+)?'
                 r'(?:(?P<number_after>\d+)[.)]\s+)?(?P<label>\S.*)$')
MORE = re.compile(r'^\s*([↑↓])(?:\s+(\d+)\s+more)?\s*$')
KEY_START = re.compile(r'^\s*(?:Enter|Space|Esc|Tab|left/right|Keyboard:|ctrl\+[abwr]|Type to search)\b|^\s*[↑↓←]', re.I)
HINT_END = re.compile(r'\besc(?:ape)?(?:\s+to)?\s+(?:cancel|back|close|interrupt|clear)\s*$', re.I)
ACCEPT = re.compile(r'\benter(?:\s+to)?\s+(?:select|confirm|continue|save|submit answer|edit|open|default)\b', re.I)
CHAT = re.compile(r'^\s*(?:[●⏺✻✶✳✢✽]\s|⎿|[>❯›]\s*$)')
# 2.1.341 and later write the key names in lower case ("enter to confirm · esc to cancel", B1319). Only that case
# may differ: the rest of the row must match exactly.
CLAUDE_CONFIRM_FOOTER = '  Enter to confirm · Esc to cancel'
# Claude 2.1.357 draws this dialog under a thin ─ rule, not the ▔ rule of its other confirm dialogs (B1613). The folder
# trust screen has a ─ rule too and is an approval, so a ─ rule counts only above a title listed here.
CLAUDE_THIN_RULE_TITLES = ('  Session paused', '  Teach auto mode about your environment?', '  Switch model?')  # 2.1.358
CLAUDE_NAMED_RULE = detection_rules.pattern('claude', 'INPUT_NAMED_RULE')  # the input box's top rule with a session name
CLAUDE_CONFIRM_ROW = re.compile(r'(  ❯ |    )([1-9][0-9]*)\. (\S.*)')


def _number(match):
    return match['number'] or match['number_after']


def _rows(frame):
    """Keep character attributes; SGR state persists across physical rows."""
    state = {'bold': False, 'dim': False, 'reverse': False, 'underline': False,
             'fg': None, 'bg': None}
    attrs = MappingProxyType(state)
    rows = []
    for raw in OSC.sub('', frame).splitlines():
        text, styles, pos = '', [], 0
        for match in SGR.finditer(raw):
            part = raw[pos:match.start()]
            text += part
            styles.extend([attrs] * len(part))
            # The previous run still refers to its state, including across rows.
            state = state.copy()
            codes = [int(c or 0) for c in match[1].replace(':', ';').split(';')]
            i = 0
            while i < len(codes):
                code = codes[i]
                if code == 0:
                    state.update(bold=False, dim=False, reverse=False, underline=False, fg=None, bg=None)
                elif code in (1, 2, 4, 7):
                    state[{1: 'bold', 2: 'dim', 4: 'underline', 7: 'reverse'}[code]] = True
                elif code in (22, 24, 27):
                    for key in {22: ('bold', 'dim'), 24: ('underline',), 27: ('reverse',)}[code]:
                        state[key] = False
                elif code in (38, 48) and i + 1 < len(codes):
                    count = 3 if codes[i + 1] == 2 else 1 if codes[i + 1] == 5 else 0
                    if count and i + count + 1 < len(codes):
                        state['fg' if code == 38 else 'bg'] = tuple(codes[i + 1:i + count + 2])
                        i += count + 1
                elif code in (39, 49):
                    state['fg' if code == 39 else 'bg'] = None
                elif 30 <= code <= 37 or 90 <= code <= 97:
                    state['fg'] = code
                elif 40 <= code <= 47 or 100 <= code <= 107:
                    state['bg'] = code
                i += 1
            attrs = MappingProxyType(state)
            pos = match.end()
        part = raw[pos:]
        text += part
        styles.extend([attrs] * len(part))
        if INVALID_ROW.search(text):
            return []  # not a capture-pane SGR frame
        rows.append((text.rstrip(), styles))
    return rows


def _emphasis(styles):
    return any(s['reverse'] or s['underline'] or s['bg'] is not None for s in styles)


def _heading(row):
    text, styles = row
    return (bool(text.strip()) and not re.match(r'^\s*[>❯›☒☑☐←→]', text)
            and any(s['bold'] for s in styles)
            and not any(s['reverse'] or s['underline'] or s['fg'] is not None or s['bg'] is not None for s in styles))


def _footer(rows):
    # Only a complete footer at the live end can bound a list. Wrapped hints
    # retain their words. A clipped or unfamiliar instruction stays raw text.
    end = len(rows)
    while end and (not rows[end - 1][0].strip() or RULE.fullmatch(rows[end - 1][0])
                   or re.fullmatch(r'─{3,}[^─\n]+─+', rows[end - 1][0])):
        end -= 1
    for start in range(max(0, end - 8), end):
        if MORE.fullmatch(rows[start][0]):
            continue
        if not KEY_START.match(rows[start][0]) and not re.match(r'^\s*option \d+/\d+\s*\|', rows[start][0]):
            continue
        if any((match := ROW.fullmatch(text)) and (match['cursor'] or _number(match) or match['box'])
               for text, _ in rows[start:end]):
            continue
        text = ' '.join(row[0].strip() for row in rows[start:end])
        if (ACCEPT.search(text) or re.search(r'\bType to search\b', text, re.I)) and HINT_END.search(text):
            return start, end, [part.strip() for part in re.split(r'\s*[·•|]\s*', text) if part.strip()]
    return None


def _tabs(rows):
    for text, styles in rows:
        # Claude question chips have checkboxes; Codex groups use two spaces.
        if re.search(r'[☒☑☐]', text):
            spans = list(re.finditer(r'[☒☑☐✔✓]\s+([^☒☑☐✔✓←→]+)', text))
        elif re.search(r'\S {2,}\S', text):
            spans = list(re.finditer(r'\S(?:.*?\S)?(?= {2,}|$)', text))
        else:
            continue
        if not spans:
            continue
        tabs = []
        for match in spans:
            label = (match[1] if match.lastindex else match[0]).strip()
            if not label or '…' in label or '...' in label:
                return None
            tabs.append({'label': label, 'active': _emphasis(styles[match.start():match.end()])})
        if sum(tab['active'] for tab in tabs) == 1:
            return tabs
    return None


def _read(frame, agent):
    """Keep surface bounds with the read record for picker dispatch."""
    if agent not in ('claude', 'codex', 'antigravity'):
        return None
    rows = _rows(frame)
    footer = _footer(rows)
    if footer is None:
        return None
    stop, end, hints = footer
    matches = [(i, ROW.fullmatch(text)) for i, (text, _) in enumerate(rows[:stop])]
    anchors = [(i, m) for i, m in matches if m and (m['cursor'] or _number(m) or m['box'])]
    # A checkbox chip above the question is not an item. Begin at a cursor or
    # numbered row, or a styled row only when there is no marker at all.
    strong = [(i, m) for i, m in anchors if m['cursor'] or _number(m)]
    if not strong:
        strong = [(i, m) for i, m in matches if m and (_emphasis(rows[i][1]) or
                  any(s['bold'] and not s['dim'] and s['fg'] is not None for s in rows[i][1]))]
    if not strong:
        return None
    cursor_rows = [(i, m) for i, m in strong if m['cursor']]
    anchor, match = (cursor_rows or strong)[-1]
    numbered = _number(match) is not None
    multi = match['box'] is not None
    label_column = match.start('label')
    gutter = len(match['indent']) + (2 if match['cursor'] else 0)
    first = anchor
    # Walk only the contiguous list, not the conversation or question header.
    while first > 0:
        text = rows[first - 1][0]
        m = ROW.fullmatch(text)
        if not text.strip() and not numbered and agent == 'codex':
            break
        if not text.strip() or MORE.fullmatch(text) or RULE.fullmatch(text):
            first -= 1
        elif m and ((numbered and _number(m)) or (multi and m['box'])
                    or (not numbered and not multi and (m['cursor'] or len(m['indent']) >= label_column))
                    # A wrapped description below a numbered row; the item loop below reads it as detail.
                    or (numbered and not m['cursor'] and len(m['indent']) >= label_column)):
            first -= 1
        else:
            break
    # Leading blank/rule/count rows belong to the list, but the header must be
    # visible. Never reconstruct a vertically clipped list from a footer alone.
    header_end = first
    if not any(text.strip() and not RULE.fullmatch(text) for text, _ in rows[:header_end]):
        return None
    header_start = header_end - 1
    while header_start >= 0:
        text = rows[header_start][0]
        # Claude qE draws a one-row filter inside a rounded border. That
        # border belongs to the header, not to a separate surface.
        if text.lstrip().startswith('╰') and RULE.fullmatch(text):
            if (header_start >= 2 and re.match(r'^\s*│\s*⌕\s', rows[header_start - 1][0])
                    and re.fullmatch(r'\s*╭─+╮\s*', rows[header_start - 2][0])):
                header_start -= 3
                continue
        if text.strip() and RULE.fullmatch(text):
            break
        if _heading(rows[header_start]):
            header_start -= 1
            break
        if CHAT.match(rows[header_start][0]) or re.match(r'^\s*[>❯›]', rows[header_start][0]):
            return None
        header_start -= 1
    header = rows[header_start + 1:header_end]
    tabs = _tabs(header)
    filter_text = None
    for text, _ in header:
        if m := re.match(r'^\s*(?:│\s*)?(?:⌕|Search\s*(?:›|:)|Filter:)\s*(.*?)\s*(?:│)?$', text, re.I):
            filter_text = m[1]
        elif re.fullmatch(r'\s*(?:Type to (?:search|filter).*|Search conversations[….]*)\s*', text):
            filter_text = ''
    # Codex immediate search is an unlabelled paragraph between blank lines.
    # It is distinguishable only with a styled title and the source layout.
    if filter_text is None and agent == 'codex':
        nonempty = [(i, text) for i, (text, _) in enumerate(header) if text.strip()]
        if len(nonempty) >= 2:
            i, text = nonempty[-1]
            if (i > 0 and not header[i - 1][0].strip() and any(_heading(row) for row in header[:i])
                    and not any(s['bold'] or s['dim'] or s['reverse'] for s in header[i][1])
                    and not re.search(r'[☒☑☐←→]', text)):
                filter_text = text.strip()
    if filter_text is not None and ('…' in filter_text or '...' in filter_text):
        return None
    items, styles, boxes, counts = [], [], [], {'↑': 0, '↓': 0}
    for text, attrs in rows[header_end:stop]:
        if not text.strip() or RULE.fullmatch(text):
            continue
        if m := MORE.fullmatch(text):
            if counts[m[1]]:
                return None
            counts[m[1]] = int(m[2]) if m[2] else -1
            continue
        m = ROW.fullmatch(text)
        if not m or CHAT.match(text):
            return None
        is_item = bool(_number(m)) if numbered else bool(m['box']) if multi else (
            bool(m['cursor']) or len(m['indent']) == label_column)
        if not is_item:
            if items and len(m['indent']) >= label_column:
                items[-1]['detail'] = ' '.join(filter(None, (items[-1].get('detail'), text.strip())))
                continue
            # Codex multiselect may show a selection preview below the list.
            if (multi and items and len(m['indent']) == gutter
                    and text.strip() == ' · '.join(item['text'] for item in items if item.get('checked'))):
                continue
            return None
        label = m['label'].strip()
        if '…' in label or '...' in label:
            return None
        parts = re.split(r' {2,}', label, maxsplit=1)
        item = {'id': int(_number(m)) if numbered else len(items), 'text': parts[0],
                'selected': bool(m['cursor'])}
        if len(parts) > 1:
            item['detail'] = parts[1]
        if m['box']:
            item['checked'] = m['box'] in ('[x]', '[X]', '[×]', '☒', '☑', '◉', '✔', '✓')
        items.append(item)
        styles.append(attrs[m.start('label'):m.end('label')])
        boxes.append(m['box'])
    if not items or len({item['id'] for item in items}) != len(items):
        return None
    if any(re.search(r'\bspace(?:\s+to)?\s+toggle\b', hint, re.I) for hint in hints) and not any(boxes):
        return None
    if any('checked' in item for item in items):
        # Mixed checkbox and free-answer rows are valid only with a toggle hint.
        if not all('checked' in item for item in items) and not any(re.search(r'\bspace\b', hint, re.I) for hint in hints):
            return None
        multi = any(box not in (None, '◉', '◯', '\u25ef') for box in boxes)
    if numbered:
        numbers = [item['id'] for item in items]
        if numbers != list(range(numbers[0], numbers[-1] + 1)):
            return None
        counts['↑'] = counts['↑'] or numbers[0] - 1
        if m := re.search(r'\boption (\d+)/(\d+)\b', ' '.join(hints)):
            total = int(m[2])
            if total < numbers[-1] or int(m[1]) not in numbers:
                return None
            counts['↓'] = counts['↓'] or total - numbers[-1]
    marked = [i for i, item in enumerate(items) if item['selected']]
    emphasized = [i for i, style in enumerate(styles) if _emphasis(style)]
    if not marked and not emphasized:
        # Claude uses a coloured, bold label; descriptions and checks can also
        # be coloured. Only a unique non-dim bold label can supply focus.
        emphasized = [i for i, style in enumerate(styles)
                      if any(s['bold'] and not s['dim'] and s['fg'] is not None for s in style)]
    if len(marked) > 1 or len(emphasized) > 1 or (marked and emphasized and marked != emphasized):
        return None
    focus = (marked or emphasized or [None])[0]
    if focus is None:
        return None
    items[focus]['selected'] = True
    # Disabled is reported only with an explicit rendered reason. Dim alone
    # also means an ordinary description, so it cannot prove disabled state.
    for item in items:
        if re.search(r'\(disabled\)|\[disabled\]', item['text'], re.I):
            item['disabled'] = True
    choice = {'selection': 'multi' if multi else 'single', 'items': items, 'focus': focus,
              'filter': filter_text, 'tabs': tabs, 'more_above': counts['↑'],
              'more_below': counts['↓'], 'hints': hints}
    return {'choice': choice, 'numbered': numbered,
            'header': header,
            'text': '\n'.join(text for text, _ in rows[header_start + 1:end]).strip(),
            'hint': ' '.join(text.strip() for text, _ in rows[stop:end])}


def parse(frame, agent):
    """Return the active visible choice record, or None for uncertain frames."""
    found = _read(frame, agent)
    return found['choice'] if found is not None else None


def _cell_width(char):
    if unicodedata.combining(char) or unicodedata.category(char) in ('Cf', 'Mn', 'Me'):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ('W', 'F') else 1


def terminal_columns(text):
    return sum(_cell_width(char) for char in text)


def _preview_ask_options(rows, item_row):
    """Read the option column without using the contents of the preview box.

    Claude 2.1.334 draws two columns side by side. The left column holds the options. The right column, from the
    first option's row, holds the preview box, one blank row, then "Notes: press n to add notes" (wrapped when
    narrow). Either column can be the taller one (live captures tall4-*, wrap3-*), so each column is checked on
    its own down to the full-width rule above "Chat about this".
    """
    top = re.search(r'┌(─+)┐$', rows[0][0])
    if not top or not item_row.fullmatch(rows[0][0][:top.start()].rstrip()):
        return None
    column = terminal_columns(rows[0][0][:top.start()])
    bottom = '└' + top[1] + '┘'
    box_width = terminal_columns(top[0])
    rule = next((i for i, (text, _) in enumerate(rows) if re.fullmatch(r'─{3,}', text)), None)
    if rule is None:
        return None
    tail = [text for text, _ in rows[rule + 1:] if text]
    chat = re.fullmatch(r'(  |❯ )Chat about this', tail[0]) if len(tail) == 1 else None
    if not chat:
        return None
    options = []
    # Right column states: box (walls until the bottom edge), gap (the one blank row), notes, done.
    state, walls, clipped, hidden, notes, left_done = 'box', 0, None, 0, [], False
    for index, (text, _) in enumerate(rows[:rule]):
        width = 0
        for cut, char in enumerate(text):
            if width >= column:
                break
            width += _cell_width(char)
        else:
            cut = len(text)
        if width > column or '\t' in text[:cut]:
            return None
        left, right = text[:cut].rstrip(), text[cut:]
        if state == 'box':
            # Claude 2.1.334 marks a preview cut by two or more lines with one "├─── ✂ ─── N lines hidden ───┤" row
            # (exactly three dashes each side of ✂; live captures long-120, q1-44, q1-47) just above the bottom edge. When that row is wider than the box it wraps: "├─── ✂ ─── N lines", then "hidden ┤".
            # A marker anywhere else, a wrap that was not needed, or a count under two is refused.
            if index == 0:
                pass  # the top edge, matched above
            elif clipped == 'wrapped':
                if right != 'hidden ┤':
                    return None
                clipped = 'done'
            elif clipped == 'done':
                if right != bottom:
                    return None
                state = 'gap'
            elif walls and (clip := re.fullmatch(r'├─── ✂ ─── ([1-9][0-9]{0,5}) lines( hidden ─*┤)?', right)) and int(clip[1]) >= 2 and (
                    terminal_columns(right) == box_width if clip[2]
                    # Wrapped only when the one-row marker cannot fit the box.
                    else terminal_columns(right + ' hidden ┤') > box_width):
                clipped = 'done' if clip[2] else 'wrapped'
                hidden = int(clip[1])
            elif right == bottom:
                if not walls:
                    return None  # Claude always draws at least one content row (live "No preview available")
                state = 'gap'
            elif right[:1] == right[-1:] == '│' and terminal_columns(right) == box_width:
                walls += 1  # every row down to the bottom edge has both side walls, aligned with the corners
            else:
                return None
        elif state == 'gap':
            if right:
                return None
            state = 'notes'
        elif state == 'notes':
            if not notes and not right.startswith('Notes:'):
                return None
            if right:
                notes.append(right)
            elif notes:
                state = 'done'
        elif right:
            return None
        if left_done:
            if left:
                return None
        elif match := item_row.fullmatch(left):
            if match['box'] or match['id'] != str(len(options) + 1):
                return None
            label = ' '.join(match['label'].split())
            options.append({'id': len(options) + 1, 'label': label, 'text': label, 'description': '',
                            'selected': bool(match['cursor']), 'kind': 'option'})
        elif options and re.fullmatch(r' {4}\S.*', left):
            label = options[-1]['label'] + ' ' + ' '.join(left.split())
            options[-1].update(label=label, text=label)
        elif left:
            return None
        else:
            left_done = True  # the option column has ended; nothing may follow it on the left
    if (state not in ('notes', 'done') or not notes
            or ' '.join(word for text in notes for word in text.split()) != 'Notes: press n to add notes'):
        return None
    if len(options) < 2:
        return None
    marked = [option for option in options if option['selected']]
    if len(marked) != 1:
        return None
    if chat[1] == '❯ ':
        # Claude 2.1.334 keeps the mark on the option whose preview the box still shows while the cursor is on
        # "Chat about this" (live capture q1-chat-120). That mark is the preview, not the cursor.
        marked[0].update(selected=False, previewed=True)
    if hidden:
        # The box shows this option's preview. Only the transcript can tell whether the count is possible.
        marked[0]['hidden'] = hidden
    options.append({'id': len(options) + 1, 'label': 'Chat about this', 'text': 'Chat about this', 'description': '',
                    'selected': chat[1] == '❯ ', 'kind': 'chat'})
    return options


def _claude_composer_start(rows):
    """(index of the top rule, closing rule) of Claude's input box when only that box and its indented status rows
    follow the index, else None. In fullscreen mode Claude keeps the box below a dialog that has the focus (B1407)."""
    marker = next((i for i in reversed(range(1, len(rows))) if rows[i].startswith('❯')), None)
    if marker is None or not (re.fullmatch('─{3,}', rows[marker - 1]) or CLAUDE_NAMED_RULE.match(rows[marker - 1])):
        return None
    below = rows[marker + 1:]
    closing = [i for i, row in enumerate(below) if re.fullmatch('─{3,}', row)]
    if len(closing) != 1 or any(row and not row.startswith('  ') for i, row in enumerate(below) if i != closing[0]):
        return None
    if terminal_columns(rows[marker - 1]) != terminal_columns(below[closing[0]]):
        return None
    return marker - 1, below[closing[0]]


def claude_question_open(frame):
    """A numbered Claude dialog next to the input box may have the focus, whether or not Tether can read it. The box
    then looks empty, but Claude drops a paste and Enter answers the dialog (B1407). Use this only to refuse."""
    rows = [row.rstrip() for row in SGR.sub('', OSC.sub('', frame)).splitlines()]
    # Check every cursor row: a draft in the box can quote one below the live dialog.
    for cursor in (i for i, row in enumerate(rows) if re.match(r'  ❯ [1-9][0-9]*\. ', row)):
        # The dialog is a column-0 rule and indented rows only, so chat text that quotes a dialog does not count.
        top = next((i for i in reversed(range(cursor)) if rows[i] and not rows[i].startswith('  ')), None)
        if top is None or not re.fullmatch('[─▔]{3,}', rows[top]):
            continue
        end = next((i for i in range(cursor + 1, len(rows)) if rows[i] and not rows[i].startswith('  ')), None)
        if end is None or ((re.fullmatch('─{3,}', rows[end]) or CLAUDE_NAMED_RULE.match(rows[end]))
                           and any(row.startswith(('❯', '!')) for row in rows[end + 1:end + 2])):
            return True
    return False


def claude_confirm_menu(frame):
    """Claude's numbered confirm dialog, bounded by its top rule and exact footer. Only the input box may follow it."""
    if CLAUDE_CONFIRM_FOOTER.casefold() not in SGR.sub('', frame).casefold():
        return None
    styled = _rows(frame)
    rows = [text for text, _ in styled]
    while rows and not rows[-1]:
        rows.pop()
    composer = None
    if rows and rows[-1].casefold() != CLAUDE_CONFIRM_FOOTER.casefold():
        composer = _claude_composer_start(rows)
        if composer is None:
            return None
        rows = rows[:composer[0]]
    if not rows or rows.pop().casefold() != CLAUDE_CONFIRM_FOOTER.casefold():
        return None
    top = next((i for i in reversed(range(len(rows))) if re.fullmatch(r'▔{3,}|─{3,}', rows[i])), None)
    if top is None:
        return None
    block = [row for row in rows[top + 1:] if row]
    if composer and rows[top] != composer[1]:  # above the box, only a ─ rule as wide as the box's own
        return None
    if rows[top][0] == '─' and (not block or block[0] not in CLAUDE_THIN_RULE_TITLES):
        return None
    # Text colour of each block row: Claude draws the title, the subtitle and the body in their own colours, and a
    # row that wraps keeps its paragraph's colour. The card keeps those paragraphs apart.
    colours = [styles[2].get('fg') if len(styles) > 2 else None for text, styles in styled[top + 1:len(rows)] if text]
    first = next((i for i, row in enumerate(block) if CLAUDE_CONFIRM_ROW.fullmatch(row)), 0)
    if first == 0 or len(block) - first < 2:
        return None
    header = block[:first]
    if any(not re.fullmatch(r'  \S.*', row) or CHAT.match(row) or KEY_START.match(row)
           or row[2] in '❯›>↑↓☐☒' or re.match(r'\d+[.)]', row[2:]) for row in header):
        return None
    options = []
    for index, row in enumerate(block[first:], 1):
        match = CLAUDE_CONFIRM_ROW.fullmatch(row)
        if not match or match[2] != str(index) or '…' in match[3] or '...' in match[3]:
            return None
        options.append({'id': index, 'text': match[3], 'selected': match[1] == '  ❯ ', 'kind': 'option'})
    if sum(option['selected'] for option in options) != 1 or any('…' in row or '...' in row for row in header):
        return None
    title, *body = [row[2:] for row in header]
    paragraphs = []
    for row, colour in zip(header, colours):
        if paragraphs and paragraphs[-1][0] == colour:
            paragraphs[-1][1].append(row[2:])
        else:
            paragraphs.append((colour, [row[2:]]))
    return {'title': title, 'body': ' '.join(body), 'question': '\n'.join(' '.join(rows) for _, rows in paragraphs),
            'options': options, 'menu_identity': ['claude confirm']}


def review_menu(review, questions, identity):
    """The review screen as a numbered menu. The answers are part of the question, so a revision names them."""
    answers = '\n\n'.join(f'{question}\n→ {answer}' for question, (_, answer) in zip(questions, review['blocks']))
    options = [{'id': number, 'text': text, 'detail': '', 'selected': (number == 1) == review['selected'],
                'kind': 'option'} for number, text in enumerate(('Submit answers', 'Cancel'), 1)]
    return {'question': 'Submit these answers?\n\n' + answers, 'options': options, 'multi': False,
            'menu_identity': identity}


CODEX_PANEL_HINTS = (('enter select', 'esc back'), ('enter open', 'esc back'), ('tab / ↑ ↓ move', 'enter select', 'esc close'))


def codex_panel(frame):
    """A Codex menu read whole: its heading after a blank line, every row from 1, one cursor row and a footer on one
    line. It takes keys (B1334). It is not enough to offer one-tap answers: codex_numbered_menu and numbered_prompt do
    that. The model picker never passes: its keys need the verified card."""
    found = _read(frame, 'codex')
    if found is None or not found['numbered']:
        return False
    choice, rows = found['choice'], _rows(frame)
    lines = [text for text, _ in rows]
    if (choice['more_above'] or choice['more_below'] or tuple(choice['hints']) not in CODEX_PANEL_HINTS
            or not any(item.get('selected') for item in choice['items'])
            or next(text.strip() for text in reversed(lines) if text.strip()) != ' · '.join(choice['hints'])):
        return False
    header = found['header']
    top = next((i for i in range(len(rows) - len(header), -1, -1) if rows[i:i + len(header)] == header), None)
    while header and not header[0][0].strip():
        header, top = header[1:], None if top is None else top + 1
    if not header or top is None or not _heading(header[0]) or (top and not RULE.fullmatch(lines[top - 1])):
        return False  # RULE matches a blank row too; anything else above means the heading is cut off
    words = [text for text, _ in header if text.strip() and not RULE.fullmatch(text)]
    title = ''.join(''.join(words).split())
    return (all(re.match(r'^  \S', text) for text in words) and '…' not in title and '...' not in title
            and not any(name in title for name in ('SelectModel', 'SelectReasoning', 'AdvancedReasoning')))


def numbered_prompt(frame, agent):
    """Read complete prompt content for alerts, independently of the authority to answer."""
    if agent == 'claude':
        if menu := claude_confirm_menu(frame):
            return menu
        if review := ask_review_346(frame):
            return review_menu(review, [header for header, _ in review['blocks']], ['claude review'])
        current = ask_current(frame)
        if current is None or current['ellipsis']:
            return None
        options = [
            {'id': item['id'], 'text': item['label'], 'detail': item['description'], 'free': item['kind'] == 'free'}
            for item in current['options']
        ]
        return {'question': current['question'], 'options': options,
                'menu_identity': [current['index'], current['total'], current['header']]}
    if agent != 'codex':
        return None

    found = _read(frame, agent)
    if found is None or not found['numbered']:
        return None
    choice = found['choice']
    if choice['more_above'] or choice['more_below']:
        return None
    header = [row for row in found['header'] if row[0]]
    if not header or not _heading(header[0]) or any(not re.match(r'^  \S', text) for text, _ in header):
        return None
    reader = {('tab / ↑ ↓ move', 'enter select', 'esc close'): _codex_app_signin,
              ('enter select', 'esc back'): _codex_rate_nudge}.get(tuple(choice['hints']))
    prompt = reader(header, choice['items']) if reader else None
    if prompt is None or '…' in prompt['question'] or '...' in prompt['question'] or any(
            'checked' in item for item in prompt['options']):
        return None
    return prompt


def _codex_app_signin(header, items):
    # Codex 0.172 app sign-in has its own title, description, URL, instructions, and footer.
    # A bold line in the preceding chat cannot substitute for those rows.
    if len(header) != 5:
        return None
    app, description, url_label, url, instruction = (text.strip() for text, _ in header)
    if (description != f'Sign in to {app} on ChatGPT to use it in Codex.'
            or url_label != 'URL' or not re.fullmatch(r'https://\S+', url)
            or instruction != 'Sign in to this app in your browser, then return here.'
            or [(item['id'], item['text']) for item in items] != [(1, 'Open sign-in URL'), (2, 'Back')]
            or any(item.get('detail') for item in items)):
        return None
    return {'question': ' '.join(text.strip() for text, _ in header), 'options': items, 'dialog': 'app-signin'}


RATE_NUDGE_TITLE = 'Approaching rate limits'
RATE_NUDGE_QUESTION = re.compile(r'Switch to (?P<model>[A-Za-z0-9][A-Za-z0-9._:-]*) for lower credit usage\?')
RATE_NUDGE_HIDE = 'Hide future rate limit reminders about switching models'


def _codex_rate_nudge(header, items):
    """Codex 0.172's rate-limit model nudge (fixtures/codex_0.172.0_rate_nudge). The model name and its description come
    from the model catalog; every other row must match. Narrow panes drop the descriptions and wrap the question."""
    title, *rest = (text.strip() for text, _ in header)
    question = ' '.join(rest)
    match = RATE_NUDGE_QUESTION.fullmatch(question)
    if title != RATE_NUDGE_TITLE or match is None:
        return None
    expected = [(1, 'Switch to ' + match['model']), (2, 'Keep current model'), (3, 'Keep current model (never show again)')]
    if ([(item['id'], item['text']) for item in items] != expected or 'detail' in items[1]
            or items[2].get('detail', RATE_NUDGE_HIDE) != RATE_NUDGE_HIDE):
        return None
    return {'question': f'{title}. {question}', 'options': items, 'dialog': 'rate-nudge'}


# Claude Code 2.1.346 question screen (fixtures/claude_2.1.346_asks, B1485): a rule, then "Ask · Size" for one
# question or "Ask  Size ✔   Color   Submit" for several (the current tab is bold and reversed), the question, numbered
# options with a last own-answer row ("Type something else" until someone types in it), a "Submit" row under a multi-select list, and one row of key hints.
# There is no "Chat about this" row. A narrow pane drops "↑/↓ to navigate" from the hints.
ASK_346_HINTS = {'↑/↓ to navigate', '←/→ to switch', 'Enter to select', 'Enter to submit', 'Enter to confirm',
                 'Space to toggle', 'ctrl+g to edit in Vim', 'Esc to cancel'}
ASK_346_FREE = 'Type something else'
ASK_346_ACTIONS = {'Enter to select', 'Enter to submit', 'Enter to confirm', 'Space to toggle'}


def _ask_346(rows, include_hints):
    import claude_hints
    end = len(rows)
    while end and not rows[end - 1][0].strip():
        end -= 1
    start = end
    while start and rows[start - 1][0].strip():
        start -= 1  # the key hints: the rows below the last blank row (a narrow pane wraps them)
    if end < 6 or not 1 <= end - start <= 2 or any(not text.startswith('  ') for text, _ in rows[start:end]):
        return None
    hints = claude_hints.earlier_case(' '.join(text.strip() for text, _ in rows[start:end])).split(' · ')
    if hints[-1] != 'Esc to cancel' or not set(hints) <= ASK_346_HINTS:
        return None
    rule = next((i for i in range(start - 1, -1, -1) if re.fullmatch(r'─{3,}', rows[i][0])), None)
    if rule is None:
        return None
    body = [row for row in rows[rule + 1:start] if row[0].strip()]  # Claude puts blank rows between the parts
    if len(body) < 4:
        return None
    head, head_styles = body[0]
    if single := re.fullmatch(r'  Ask · (\S.*)', head):
        tabs = [{'label': single[1], 'active': True, 'answered': False}]
    elif re.match(r'  Ask  \S', head):
        tabs = []
        for match in re.finditer(r'\S+(?: \S+)*', head[5:]):
            start, stop = match.start() + 5, match.end() + 5
            # The current tab is drawn with one space of padding on each side inside its reversed block.
            active = _emphasis(head_styles[start:stop]) and len(head_styles) >= stop and all(
                s['reverse'] for s in head_styles[start:stop])
            label = match[0]
            answered = label.endswith(' ✔')
            tabs.append({'label': label[:-2] if answered else label, 'active': active, 'answered': answered})
        if not tabs or tabs[-1]['label'] != 'Submit' or tabs[-1]['answered']:
            return None
        if tabs.pop()['active'] or not 2 <= len(tabs) <= 4:
            return None  # the Submit tab is the review screen, not a question
    else:
        return None
    active = [i for i, tab in enumerate(tabs) if tab['active']]
    if len(active) != 1 or any(not tab['label'] or '…' in tab['label'] for tab in tabs):
        return None
    item_row = re.compile(r'  (?P<cursor>❯ |  )(?P<id>[1-9]\d*)\. (?:(?P<box>\[[ ✔]\]) )?(?P<label>\S.*)')
    first = next((i for i in range(1, len(body)) if item_row.fullmatch(body[i][0])), None)
    if first is None or first == 1:
        return None
    if any(not text.startswith('  ') for text, _ in body[1:first]):
        return None  # a chat row ("● ...") is not question text
    lines = [text[2:] for text, _ in body[1:first]]
    if all(line.startswith('│ ') for line in lines):
        lines = [line[2:] for line in lines]
    if any(not line.strip() or line != line.strip() or line.startswith(('│', '❯')) for line in lines):
        return None
    question = ' '.join(lines)
    options, control = [], None
    for text, styles in body[first:]:
        if match := item_row.fullmatch(text):
            if control:
                return None
            option = {'id': int(match['id']), 'label': match['label'], 'text': match['label'], 'description': '',
                      'selected': match['cursor'] == '❯ ', 'kind': 'option'}
            if match['box']:
                option['checked'] = match['box'] == '[✔]'
            options.append(option)
        elif options and 'checked' in options[-1] and (match := re.fullmatch(r'  (❯ |  )   (Submit|Next)', text)):
            # On a single-select question the same text is a wrapped own answer.
            if control:
                return None
            control = {'kind': match[2].lower(), 'selected': match[1] == '❯ '}
        elif options and not control and re.fullmatch(r' {7,}\S.*', text) and text.strip() == text[7 + 4 * ('checked' in options[-1]):].strip():
            options[-1]['description'] = ' '.join(filter(None, (options[-1]['description'], text.strip())))
        else:
            return None
    multi = bool(options) and 'checked' in options[0]
    if options:
        # The last row is the own-answer row: the placeholder until someone types, then their text, which wraps.
        last = options[-1]
        last['label'] = last['text'] = ' '.join(filter(None, (last['label'], last['description'])))
        last['description'] = ''
    if (len(options) < 2 or options[-1]['label'] == 'Chat about this'
            or [o['id'] for o in options] != list(range(1, len(options) + 1))
            or any(('checked' in o) != multi for o in options)
            or multi != (control is not None)
            or sum(o['selected'] for o in options) + bool(control and control['selected']) != 1):
        return None
    options[-1]['kind'] = 'free'
    # The hints name the one action for the cursor row; a missing or contradictory action is refused.
    cursor = next((o for o in options if o['selected']), None)
    action = ('Enter to confirm' if cursor is None
              else ('Enter to confirm' if multi else 'Enter to submit') if cursor['kind'] == 'free'
              else 'Space to toggle' if multi else 'Enter to select')
    if [hint for hint in hints if hint in ASK_346_ACTIONS] != [action]:
        return None
    index = active[0]
    # One question draws "Submit". Several draw "Next", and 2.1.358 draws it on the last one too: a review follows.
    wanted = ('submit',) if len(tabs) == 1 else ('next',) if index + 1 < len(tabs) else ('next', 'submit')
    if control and control['kind'] not in wanted:
        return None
    numbered = options[:-1]
    visible_text = [question, *(tab['label'] for tab in tabs), *(o[f] for o in numbered for f in ('label', 'description'))]
    return {'index': index, 'total': len(tabs), 'header': tabs[index]['label'],
            'question': question, 'multi': multi, 'options': options, 'tabs': tabs, 'control': control,
            **({'hints': hints} if include_hints else {}), 'layout': '2.1.346',
            'ellipsis': any('…' in value or '...' in value for value in visible_text),
            'keys': [str(o['id']) for o in numbered] + ['Up', 'Down', 'Left', 'Right', 'Tab', 'Enter', 'Escape']}


def ask_current(frame, include_hints=False):
    """Claude's native question from a structurally complete frame.

    This is display state, not write authority. Never fill gaps from a
    transcript: checkbox chips mean answered, background means active, the
    cursor means focused, and [✔] means checked. Submit is not a question.
    """
    rows = _rows(frame)
    if (current := _ask_346(rows, include_hints)) is not None:
        return current
    footer = _footer(rows)
    if footer is None:
        return None
    stop, end, hints = footer
    hint = ' '.join(hints)
    # Claude 2.1.335 adds the Vim hint when the cursor sits on the own-answer row of a one-question ask.
    single_hint = hint in {
        'Enter to select ↑/↓ to navigate Esc to cancel',
        'Enter to select ↑/↓ to navigate ctrl+g to edit in Vim Esc to cancel',
    }
    preview_hint = ' '.join(text.strip() for text, _ in rows[stop:end])
    preview_start = 'Enter to select · ↑/↓ to navigate · n to add notes · '
    preview_single = preview_hint == preview_start + 'Esc to cancel'
    preview = preview_single or preview_hint == preview_start + 'Tab to switch questions · Esc to cancel'
    if not (single_hint or preview) and hint not in (
            'Enter to select Tab/Arrow keys to navigate Esc to cancel',
            # Claude 2.1.330, an ask of several questions, cursor on the free or Next row.
            'Enter to select Tab/Arrow keys to navigate ctrl+g to edit in Vim Esc to cancel'):
        return None
    pattern = r'\s*←\s+(.+?)\s+✔ Submit\s+→\s*'
    chips = [(i, re.fullmatch(pattern, text) or
              ((single_hint or preview_single) and re.fullmatch(r'\s*(☐ [^☐☒←→]+?)\s*', text)))
             for i, (text, _) in enumerate(rows[:stop])]
    chips = [(i, match) for i, match in chips if match]
    if len(chips) != 1:
        return None
    top, chip = chips[0]
    above = next((text for text, _ in reversed(rows[:top]) if text.strip()), '')
    if not re.fullmatch(r'\s*─{3,}\s*', above):
        return None
    tabs = []
    text, styles = rows[top]
    bare_tab = not text.lstrip().startswith('←')
    for match in re.finditer(r'([☐☒])\s+([^☐☒]+?)(?=\s+[☐☒]|$)', chip[1]):
        label = match[2].strip()
        if not label:
            return None
        start, end = chip.start(1) + match.start(), chip.start(1) + match.end()
        tabs.append({'label': label, 'active': bare_tab or _emphasis(styles[start:end]),
                     'answered': match[1] == '☒'})
    active = [i for i, tab in enumerate(tabs) if tab['active']]
    if (not 1 <= len(tabs) <= 4 or len(active) != 1
            or preview and (preview_single != bare_tab or preview_single != (len(tabs) == 1))):
        return None
    # Require the whole chip row, not a partial label before the first chip.
    if not re.fullmatch(r'(?:[☐☒]\s+[^☐☒]+\s*)+', chip[1]):
        return None
    item_start = r'(?:  |(?P<cursor>❯ ))' if preview else r'\s*(?P<cursor>❯\s+)?'
    item_row = re.compile(item_start + r'(?P<id>\d+)\.\s+'
                          r'(?P<text>(?:(?P<box>\[[ ✔]\])\s+)?(?P<label>\S.*))$')
    first = next((i for i in range(top + 1, stop) if item_row.fullmatch(rows[i][0])), None)
    if first is None:
        return None
    block = [(text, styles) for text, styles in rows[top + 1:first] if text.strip()]
    lines = [text.strip() for text, _ in block]
    # Claude draws a dim "│" gutter in column 0 of each question row: 2.1.330 on a question that wraps, 2.1.334 on a
    # preview question, and 2.1.335 on a long question that fits on one row. It is not question text, at any row count.
    if all(
            re.match(r'│(?: |$)', text) and styles and styles[0]['dim'] and not styles[0]['bold']
            for text, styles in block):
        lines = [text[1:].strip() for text, _ in block]
    question = ' '.join(line for line in lines if line)
    if not question or any(RULE.fullmatch(text) or CHAT.match(text)
                           for text, _ in rows[top + 1:first] if text.strip()):
        return None
    if preview:
        options = _preview_ask_options(rows[first:stop], item_row)
        if options is None:
            return None
        control, multi = None, False
    else:
        plain = _plain_ask_options(rows[first:stop], item_row)
        if plain is None:
            return None
        options, control, multi = plain
    index = active[0]
    if control and (not multi or bare_tab or control['kind'] != ('next' if index + 1 < len(tabs) else 'submit')):
        return None
    if any(tab['label'] == '…' for tab in tabs) and not (len(tabs) == 1 and control):
        return None  # Claude 2.1.330 at 22 columns clips the sole chip. Writes still require the full question.
    # Only the transcript can distinguish a literal ellipsis from clipped text.
    numbered = options[:-1] if preview else options[:-2]
    visible_text = [o['label'] for o in numbered] if preview else [
        question, *(tab['label'] for tab in tabs), *(o[field] for o in numbered for field in ('label', 'description'))]
    return {'index': index, 'total': len(tabs), 'header': tabs[index]['label'],
            'question': question, 'multi': multi, 'options': options, 'tabs': tabs, 'control': control,
            **({'hints': hints} if include_hints else {}),
            **({'preview': True} if preview else {}),
            'ellipsis': any('…' in value or '...' in value for value in visible_text),
            'keys': [str(o['id']) for o in numbered] + ['Up', 'Down', 'Left', 'Right', 'Tab', 'Enter', 'Escape']}


def _plain_ask_options(rows, item_row):
    options, divider, control = [], False, None
    for text, styles in rows:
        if not text.strip():
            continue
        if re.fullmatch(r'\s*─{3,}\s*', text):
            if divider or not options:
                return None
            divider = True
            continue
        if match := item_row.fullmatch(text):
            if control and not divider:
                return None
            if divider and (match['label'] != 'Chat about this' or match['box'] or options[-1]['label'] == 'Chat about this'):
                return None
            option = {'id': int(match['id']), 'label': match['label'], 'text': match['text'],
                      'description': '', 'selected': bool(match['cursor']), 'kind': 'option'}
            if match['box']:
                option['checked'] = match['box'] == '[✔]'
            options.append(option)
        elif (match := re.fullmatch(r'(     |❯    )(Submit|Next)', text)) and any(s['bold'] for s in styles[5:]):
            if control or not options or divider or 'checked' not in options[-1]:
                return None
            control = {'kind': match[2].lower(), 'selected': match[1].startswith('❯')}
        elif options and len(text) - len(text.lstrip()) >= 5 and not divider:
            if control:
                return None
            options[-1]['description'] = ' '.join(filter(None, (options[-1]['description'], text.strip())))
        else:
            return None
    if (len(options) < 4 or not divider or options[-1]['label'] != 'Chat about this'
            or [o['id'] for o in options] != list(range(1, len(options) + 1))
            or sum(o['selected'] for o in options) + bool(control and control['selected']) != 1):
        return None
    multi = 'checked' in options[0]
    if any(('checked' in o) != multi for o in options[:-1]):
        return None
    options[-2]['kind'], options[-1]['kind'] = 'free', 'chat'
    return options, control, multi


def ask_review_346(frame):
    """Read Claude 2.1.346+'s review screen of a several-question ask: each tab's answer and the cursor on Submit
    answers or Cancel. None on anything else, also when the pane is too short to show the whole screen."""
    import claude_hints
    rows = _rows(frame)
    end = len(rows)
    while end and not rows[end - 1][0].strip():
        end -= 1
    start = end
    while start and rows[start - 1][0].strip():
        start -= 1  # the key hints: the rows below the last blank row
    if not 1 <= end - start <= 2 or any(not text.startswith('  ') for text, _ in rows[start:end]):
        return None
    hints = claude_hints.earlier_case(' '.join(text.strip() for text, _ in rows[start:end])).split(' · ')
    if (hints[-1] != 'Esc to cancel' or 'Enter to select' not in hints
            or not set(hints) <= {'↑/↓ to navigate', '←/→ to switch', 'Enter to select', 'Esc to cancel'}):
        return None
    rule = next((i for i in range(start - 1, -1, -1) if re.fullmatch(r'─{3,}', rows[i][0])), None)
    if rule is None:
        return None
    body = [row for row in rows[rule + 1:start] if row[0].strip()]
    if len(body) < 5:
        return None
    head, head_styles = body[0]
    if not re.match(r'  Ask  \S', head):
        return None
    tabs = list(re.finditer(r'\S+(?: \S+)*', head[5:]))
    if not 3 <= len(tabs) <= 5 or tabs[-1][0] != 'Submit':
        return None
    styles = [head_styles[5 + tab.start():5 + tab.end()] for tab in tabs]
    if not all(style['reverse'] for style in styles[-1]) or any(map(_emphasis, styles[:-1])):
        return None  # only the Submit tab is current on the review screen
    headers = [tab[0].removesuffix(' ✔') for tab in tabs[:-1]]
    buttons = tuple(text for text, _ in body[-2:])
    selected = buttons == ('  ❯ 1. Submit answers', '    2. Cancel')
    if not selected and buttons != ('    1. Submit answers', '  ❯ 2. Cancel'):
        return None
    # "Header:  value": all values start in one column, and a wrapped value continues in that column.
    blocks, column = [], None
    for text, styles in body[1:-2]:
        match = re.fullmatch(r'  (?P<label>\S(?:.*?\S)?): +(?P<value>\S.*)', text)
        if match and any(s['bold'] for s in styles[2:match.end('label')]):
            at = terminal_columns(text[:match.start('value')])
            if column not in (None, at):
                return None
            column = at
            blocks.append((match['label'], [match['value']]))
        elif blocks and text.startswith(' ' * column) and text.strip():
            blocks[-1][1].append(text.strip())
        else:
            return None
    if [label for label, _ in blocks] != headers:
        return None
    return {'selected': selected, 'blocks': [(label, ' '.join(value)) for label, value in blocks]}


def ask_review(frame):
    """Read the native review screen and its ordered question/answer blocks."""
    rows = [(text, styles) for text, styles in _rows(frame) if text.strip()]
    rule = next((i for i in range(len(rows) - 1, -1, -1) if re.fullmatch(r'─{3,}', rows[i][0])), None)
    if rule is None or len(rows) - rule < 5:
        return None
    tabs, styles = rows[rule + 1]
    chip = re.fullmatch(r'←\s+(?:[☒☐] [^☒☐✔←→]+\s+)+(?P<submit>✔ Submit)\s+→', tabs)
    title, title_style = rows[rule + 2]
    if (not chip or not _emphasis(styles[chip.start('submit'):chip.end('submit')])
            or title != 'Review your answers' or not any(s['bold'] for s in title_style)):
        return None
    buttons = tuple(text for text, _ in rows[-2:])
    selected = buttons == ('❯ 1. Submit answers', '  2. Cancel')
    if not selected and buttons != ('  1. Submit answers', '❯ 2. Cancel'):
        return None
    blocks, gutter = [], False
    for text, _ in rows[rule + 3:-2]:
        if text.startswith((' ● ', ' │ ● ')):
            gutter = text.startswith(' │ ● ')
            blocks.append([[text[5:] if gutter else text[3:]], []])
        elif gutter and not blocks[-1][1] and re.fullmatch(r' │   \S.*', text):
            blocks[-1][0].append(text[5:])
        elif text.startswith('   → '):
            if not blocks or blocks[-1][1]:
                return {'selected': selected, 'blocks': []}
            blocks[-1][1].append(text[5:])
        elif re.fullmatch(r'   \S.*', text) and blocks and (not gutter or blocks[-1][1]):
            (blocks[-1][1] or blocks[-1][0]).append(text[3:])
        else:
            return {'selected': selected, 'blocks': []}
    return {'selected': selected, 'blocks': [(' '.join(question), ' '.join(answer)) for question, answer in blocks]}


CODEX_MAX_ROWS = 8  # MAX_POPUP_ROWS in codex-rs tui/src/bottom_pane/popup_consts.rs


# Codex numbers rows 1 to 9. From row 10 it draws blanks in place of "10. ", so the name starts in column 6 (B1717).
# A wrapped or disabled row looks the same, so such a line is a model row only when the catalog confirms it.
CODEX_ROW_NUMBER = re.compile(r'[› ] (\d+)\. ')
CODEX_UNNUMBERED = re.compile(r'([› ]) {5}(\S.*)')


def codex_drawn_names(name):
    """The names Codex may draw for a catalog display name: as it is, and as 0.180.0 formats a GPT name, for example
    "GPT-6.1-Sol" as "GPT-6.1 Sol" (format_model_display_name in codex-rs tui/src/model_catalog.rs)."""
    if name.lower() == 'gpt-reserve':
        return {name, 'Luna Reserve'}
    head, space, rest = name.partition(' ')
    prefix, _, remainder = head.partition('-')
    if prefix.lower() != 'gpt' or not remainder:
        return {name}
    first, *segments = remainder.split('-')
    joiner = ' ' if first[:1].isdigit() else '-'
    drawn = 'GPT-' + first + ''.join(
        joiner + ('OAI' if part.lower() == 'oai' else part[:1].upper() + part[1:]) for part in segments)
    return {name, drawn + space + rest}


def codex_number_rows(lines, names):
    """Write the numbers back into the model rows that Codex draws with blanks. names holds, for each model in Codex's
    catalog order, the names Codex may draw for it. A row gets the number of the catalog position its name is at: the
    one after the row above, or else its only position. Any other row stays as drawn, and then the list does not
    verify. Numbering keeps each row's width."""
    out, number = [], 0
    for line in lines:
        if match := CODEX_ROW_NUMBER.match(line):
            number = int(match[1])
        elif match := CODEX_UNNUMBERED.fullmatch(line.rstrip()):
            name = re.split(r'\s{2,}', match[2])[0].removesuffix(' (current)')
            found = [position for position, drawn in enumerate(names, 1) if name in drawn]
            wanted = number + 1 if number else found[0] if len(found) == 1 else 0
            number = wanted if wanted >= 10 and wanted in found else 0
            if number:
                line = f'{match[1]} {number}. {match[2]}'
        elif line.strip() and not line.startswith('     '):
            number = 0  # not a row or its wrapped description: another list starts
        out.append(line)
    return out


def codex_window_ok(ids, selected, current, marks, *, scrolls):
    """One check of a Codex list as drawn, shared by the model picker and the numbered card (review r2 #3): numbers
    that count up by one, one cursor row and at most one current row. A list that scrolls shows at most 8 rows and ↑
    exactly when rows are hidden above (selection_popup_common.rs); any other list starts at 1 with no marks."""
    if not ids or ids != list(range(ids[0], ids[0] + len(ids))) or selected != 1 or current > 1:
        return False
    if scrolls:
        return len(ids) <= CODEX_MAX_ROWS and ('↑' in marks) == (ids[0] > 1)
    return ids[0] == 1 and not marks


def codex_window_complete(ids, marks, total):
    """The model window against the count of models the installed Codex lists, read from its own catalog and not
    from this screen: ↓ exactly when rows are hidden below, and no row past the last. No count: nothing to check."""
    return total is None or (bool(ids) and ids[-1] <= total and ('↓' in marks) == (ids[-1] < total))


def codex_numbered_menu(frame):
    """Verify a complete numbered settings panel before it can accept keys."""
    rows = _rows(frame)
    footer = _footer(rows)
    if footer is None:
        return None
    stop, _, hints = footer
    hint = ' · '.join(hints)
    select = hint == 'enter select · esc back'
    usage = hint == 'enter open · esc back'
    default = hint == 'enter default · s session · esc back'
    if not (select or usage or default):
        return None
    first = next((i for i in range(stop - 1, -1, -1) if re.match(r'^\s*› \d+\. ', rows[i][0])), None)
    if first is None:
        return None
    while first > 0:
        text = rows[first - 1][0]
        if not text.strip() or re.match(r'^\s*(?:› )?\d+\. |^ {5,}\S', text):
            first -= 1
        else:
            break
    while first < stop and not rows[first][0].strip():
        first += 1
    before = [text.strip() for text, _ in rows[:first] if text.strip()]
    # Codex shows at most 8 rows of a longer list: ↑ above the first row and ↓ below the last (picker_style.rs).
    marks = {before.pop()} if before[-1:] == ['↑'] else set()
    reasoning_title = ' '.join(before[-2:] if len(before) >= 2 and before[-2].startswith('Select Reasoning')
                               else before[-1:])
    effort = (select or default) and re.fullmatch(r'Select Reasoning Level for [\w.-]+(?: [\w.-]+)*', reasoning_title)
    advanced = (default and len(before) >= 2 and before[-2] == 'Advanced Reasoning' and before[-1].startswith('⚠ ')
                and '…' not in before[-1] and '...' not in before[-1])
    if advanced:
        question = 'Advanced Reasoning'
    elif effort:
        question = reasoning_title
    elif select:
        question = 'Select Model and Effort'
        if not (before[-1:] == [question] or ' '.join(before[-2:]) == question):
            return None
    elif usage:
        if 'Usage' not in before[-4:]:
            return None
        suffix = before[len(before) - 1 - before[::-1].index('Usage'):]
        question = ' '.join(suffix)
        if question not in ('Usage', 'Usage Account usage and resets.'):
            return None
    else:
        return None

    body = [text for text, _ in rows[first:stop] if text.strip()]
    options = []
    wrapped = False
    detail_column = None
    for text in body:
        if CODEX_UNNUMBERED.fullmatch(text.rstrip()):
            return None  # a model row from 10 on, or a row Tether does not know: never a detail of the row above
        if match := re.fullmatch(r'\s*(› )?(\d+)\.\s+(\S.*)', text):
            label, detail = (re.split(r' {2,}', match[3], maxsplit=1) + [''])[:2]
            if re.match(r'^(?:\[[xX× ✔✓]\]|[☒☑☐])(?:\s|$)', label):
                return None
            options.append({'id': int(match[2]), 'text': label, 'detail': detail, 'selected': bool(match[1])})
            detail_column = terminal_columns(text[:-len(detail)]) if detail else None
        elif text == '↓' and text is body[-1] and options:
            marks.add('↓')
        elif options and re.fullmatch(r' {5,}(?![↑↓▲▼])\S.*', text):
            if effort and len(text) - len(text.lstrip(' ')) != detail_column:
                return None
            options[-1]['detail'] = ' '.join(filter(None, (options[-1]['detail'], text.strip())))
            wrapped = True
        else:
            return None
    start = options[0]['id'] if options else 0
    # Only the model list is long enough to scroll. A window keeps its real row numbers, and ↑ shows exactly when
    # rows are hidden above (B1329).
    if len(options) < 2 or not codex_window_ok(
            [o['id'] for o in options], sum(o['selected'] for o in options),
            sum(o['text'].endswith(' (current)') for o in options), marks, scrolls=question == 'Select Model and Effort'):
        return None
    labels = [option['text'] for option in options]
    unmarked = [label.removesuffix(' (current)') for label in labels]
    # The Usage menu always offers both destinations. A truncated row is not a destination.
    if usage and labels != ['View analytics', 'Redeem reset']:
        return None
    if advanced and (wrapped or unmarked != ['Max', 'Ultra']):
        return None
    if effort:
        more = 'More reasoning…'
        levels = [label.removesuffix(' (default)') for label in unmarked]
        # Models can omit levels. The captured layout starts at Low and keeps them in order.
        known_levels = (*(label for level, label in codex_efforts.LABELS.items() if level not in codex_efforts.ADVANCED), more)
        # Codex 0.170 switches to the default footer when focus leaves More reasoning.
        modern = (levels[0] == 'Low' and levels == [level for level in known_levels if level in levels]
                  and (select or unmarked[-1] == more and not options[-1]['selected']))
        legacy = default and labels[0] == 'Low' and labels[-1] == more
        if not (modern or legacy):
            return None
        if unmarked[-1] == more:
            labels = labels[:-1]
    if any('…' in value or '...' in value for value in labels + [o['detail'] for o in options]):
        return None
    if question == 'Select Model and Effort':
        # The card says which part of a longer list it shows, so a window of rows 2-9 keeps its real numbers through
        # the revision and the write (review r1 #5).
        return {'question': question, 'options': options, 'window': {'above': '↑' in marks, 'below': '↓' in marks}}
    return {'question': question, 'options': options}


CODEX_TRUST_BODY = ('Trust this folder? Codex can read, edit, and run files here, subject to your permission settings. '
                    'Folder settings can run code automatically, even without a model request. Continue only if you '
                    'trust these files. Your trust decision will be saved.')
CODEX_TRUST_NOTE = 'Note: You’re in a subdirectory of a Git project. Trusting will apply to the repository root:'
# Option 2 and the Esc hint name the same place (codex-rs/tui/src/onboarding/trust_directory.rs, 0.166 to 0.177.3).
CODEX_TRUST_CANCEL = {'quit': 'Quit', 'back': 'Back to Agent Command Center', 'cancel': 'Keep current directory'}
# Codex shows this card before it starts a session, so the pane has no title yet (terminal_input.menu_choose).
CODEX_TRUST_IDENTITY = ['codex folder trust']
CODEX_TRUST_HINT = re.compile(r'  enter continue · esc (quit|back|cancel)( · \^c quit)?')


# The parts of each Codex folder trust card from 0.20 to 0.177.3 (codex-rs/tui/src/onboarding/trust_directory.rs).
# Codex draws the card alone on the screen, with its key hint on the last row and the Trust row above it. When the pane
# is shorter than the card, Codex cuts its bottom, and the heading stays on the first row.
CODEX_TRUST_LAST_ROW = re.compile(
    r' {0,4}(?:enter continue(?: and create sandbox)? · esc (?:quit|back|cancel)(?: · \^c quit)?'
    r'|Press [Ee]nter to continue(?: and create a sandbox\.\.\.)?)')
CODEX_TRUST_ROW = re.compile(
    r'(?:› |> |  )1\. (?:Trust and continue|Open restricted|Open existing task|Yes, continue|(?:Yes, a|A)llow Codex\b.*)')
CODEX_TRUST_HEADING = re.compile(r'  Folder access|> You are in \S.*|> You are running Codex in \S.*')
CODEX_TRUST_OPENING = re.compile(
    r'  (?:Trust this folder\?|Config, hooks, and exec policies from untrusted folders|This existing task may retain'
    r'|Note: You’re in a subdirectory of a Git project|Do you trust the contents of this directory\?'
    r'|Since this folder is (?:not )?version controlled)')


def codex_trust_like(frame):
    """True when the screen may show a Codex folder trust card of any version, readable or clipped (B1170).

    A key or text on such a card can grant folder trust: Enter confirms Trust (highlighted first), and on Codex 0.144.1
    "1" or "y" grants it at once. So every raw key, typed text and generic approval refuses here. The test reads the
    card's own layout where Codex draws it, never its words elsewhere: (a) the card's key hint is the last row and its
    Trust row stands right above it, or (b) a pane too short for the card shows its heading on the first row and its
    text below. So an approval or a draft that quotes the card stays what it is (B1170 review r3)."""
    rows = [row.rstrip() for row in SGR.sub('', OSC.sub('', frame or '')).splitlines()]
    while rows and not rows[-1]:
        rows.pop()
    filled = [row for row in rows if row]
    if not filled:
        return False
    if CODEX_TRUST_LAST_ROW.fullmatch(filled[-1]):
        # The two option rows, an error paragraph and blank rows sit between the Trust row and the hint.
        above = rows[max(0, len(rows) - 12):-1]
        first = next((i for i, row in enumerate(above) if CODEX_TRUST_ROW.fullmatch(row)), None)
        if first is not None and any(re.fullmatch(r'(?:› |> |  )2\. \S.*', row) for row in above[first + 1:]):
            return True
    return bool(CODEX_TRUST_HEADING.fullmatch(filled[0])
                and any(CODEX_TRUST_OPENING.match(row) for row in filled[1:12]))


def codex_trust_menu(frame):
    """Verify the whole Codex folder trust card (Codex 0.166 to 0.177.3), with the folder it trusts in the question.

    The card decides folder access, so every row must match: the heading, the whole dim path (a cut or missing path
    refuses), the repository-root note with its own path when Codex shows it, the exact trust text, the two options
    and the matching hint, and nothing else on screen. The restricted and existing-task cards, an error line and the
    Windows sandbox hint refuse."""
    rows = _rows(frame)
    # Codex pads each path row with dim spaces to the card width; _rows drops them, so keep the raw lengths.
    widths = [len(SGR.sub('', line)) for line in OSC.sub('', frame).splitlines()]
    if not rows or len(widths) != len(rows):
        return None
    filled = [i for i, (text, _) in enumerate(rows) if text]
    groups = []
    for i in filled:
        if groups and groups[-1][-1] == i - 1:
            groups[-1].append(i)
        else:
            groups.append([i])

    def ink(i):
        text, styles = rows[i]
        return [style for char, style in zip(text, styles) if not char.isspace()]

    def indented(i):
        text = rows[i][0]
        return len(text) > 2 and text.startswith('  ') and not text[2].isspace()

    def path(group):
        # A long path wraps at the card width: every row but the last fills it, and all rows pad to it.
        if not group or not all(indented(i) and all(style['dim'] for style in ink(i)) for i in group):
            return None
        parts = [rows[i][0][2:] for i in group]
        width = widths[group[0]] - 2
        if len(group) > 1 and (any(widths[i] - 2 != width for i in group)
                               or any(len(part) != width for part in parts[:-1])):
            return None
        value = ''.join(parts)
        return None if '…' in value or '...' in value else value

    def paragraph(group, colors=(None,)):
        if not group or not all(indented(i) for i in group):
            return None
        if any(style['fg'] not in colors or style['dim'] for i in group for style in ink(i)):
            return None
        return ' '.join(rows[i][0][2:] for i in group)

    if len(groups) not in (4, 5) or rows[groups[0][0]][0] != '  Folder access':
        return None
    heading = groups[0]
    if not all(style['bold'] for style in ink(heading[0])) or (folder := path(heading[1:])) is None:
        return None
    root = None
    if len(groups) == 5:
        note = groups[1]
        yellow = (33, (5, 3))
        split = next((n for n, i in enumerate(note) if not all(style['fg'] in yellow for style in ink(i))), len(note))
        if paragraph(note[:split], yellow) != CODEX_TRUST_NOTE or (root := path(note[split:])) is None:
            return None
    body, choices, footer = groups[-3:]
    if paragraph(body) != CODEX_TRUST_BODY or len(choices) != 2 or len(footer) != 1:
        return None
    hint = CODEX_TRUST_HINT.fullmatch(rows[footer[0]][0])
    # Codex adds "^c quit" only on the startup card, whose Esc goes back.
    if not hint or hint[2] and hint[1] != 'back':
        return None
    options = []
    for number, (i, label) in enumerate(zip(choices, ('Trust and continue', CODEX_TRUST_CANCEL[hint[1]])), 1):
        match = re.fullmatch(rf'(› |  ){number}\. {re.escape(label)}', rows[i][0])
        if not match:
            return None
        options.append({'id': number, 'text': label, 'detail': '', 'selected': match[1] == '› '})
    if sum(option['selected'] for option in options) != 1:
        return None
    note = f'{CODEX_TRUST_NOTE}\n{root}\n\n' if root else ''
    return {'question': f'Folder access\n{folder}\n\n{note}{CODEX_TRUST_BODY}', 'options': options,
            'menu_identity': CODEX_TRUST_IDENTITY,
            # What the screen shows, for the person to read. The screen drops trailing spaces, so they are claims:
            # Tether grants no trust from them (Trust stays in the terminal).
            'trust': {'folder': folder, 'target': root or folder}}


def cursor_picker(frame, agent):
    """Codex picker display fields; existing Claude display fields stay intact."""
    if agent != 'codex':
        return None
    found = _read(frame, agent)
    if found is None or found['numbered']:
        return None
    choice = found['choice']
    return {'text': found['text'],
            # The detail goes with each row: the UI shows it, and picker_choose checks it before a key.
            'items': [{'text': item['text'], 'selected': item['selected'], **({'detail': item['detail']} if item.get('detail') else {})}
                      for item in choice['items']],
            'more_above': choice['more_above'], 'more_below': choice['more_below'],
            'hint': found['hint']}

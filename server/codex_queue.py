"""Read Codex's pending input preview from a visible tmux frame."""
from itertools import pairwise
import re
import subprocess
import sys
import threading
import time

import detection_rules
import paths
import terminal_input
from terminal_input import _agent_version, _terminal_columns, codex_composer_row, codex_unframed

TITLES = (
    ('steer', 'Messages to be submitted after next tool call'),
    ('rejected', 'Messages to be submitted at end of turn'),
    ('queued', 'Queued follow-up inputs'),
)
HEADERS = tuple(re.compile(re.escape(title) + (
    r'(?: \(press .+ to interrupt and send immediately\))?' if kind == 'steer' else ''))
    for kind, title in TITLES)
VISIBLE_TITLE = re.compile('|'.join(r'(?: |\n  )'.join(title.split()) for _, title in TITLES))
HEADER_CONTINUATION = re.compile(r'^  \S')
ENTRY = '  ↳ '
INDENT = '    '
CUT = INDENT + '…'
HINT = re.compile(r'^    (\S.*) edit last queued message$')
SPINNER = detection_rules.pattern('codex', 'REPLIES_SPINNER')
INTERRUPTED = '■ Conversation interrupted - use /feedback if something went wrong'
EDIT_MODIFIERS = {'shift': 'S-', 'alt': 'M-', 'ctrl': 'C-'}
EDIT_ARROWS = {'←': 'Left', '→': 'Right', '↑': 'Up', '↓': 'Down'}
# Live check on 2026-12-05: Home moves to the logical line start. Check new Codex versions before adding them.
LOGICAL_HOME_VERSIONS = {'0.172.0'}
PROBE_KEYS = {'Home', 'Left', 'End', 'Right'}
KEPT = ('Draft kept in Codex. The queued text is back in Codex’s input box; Tether could not copy it exactly. '
        'Open the tab in Terminals to edit or send it.')
PARTIAL_KEPT = ('Cancelled. The queued message is back in Codex’s input box. Tether copies only a message that '
                'the queue preview shows in full, so open the tab in Terminals to edit or send it.')
CLEAR_WARNING = ('The queued text is in your message box. Tether could not finish clearing Codex’s input, '
                 'so check the terminal before you send, or the message may go twice.')


class ClearIncomplete(RuntimeError):
    def __init__(self, text, message):
        super().__init__(message)
        self.text = text


_refusals = set()
_refusal_lock = threading.Lock()


def _restored_draft(lines):
    """After Esc, the restored queue can fill the composer and hide its footer."""
    top = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].startswith('› ')), None)
    if top is None or not lines[top].endswith(' ↑'):
        return False
    above = next((row for row in reversed(lines[:top]) if row and not row.startswith(' ')), None)
    return above == INTERRUPTED and all(not row or row.startswith('  ') for row in lines[top + 1:])


def _entry(index, rows, cut, width, kind, *, include_rows):
    available = width - len(INDENT) if width is not None else None
    # Codex wraps at spaces, so a full row is normal. It clips only a token too long for one row (a URL).
    # Each row is clipped on its own, so words after a clipped token go on in the next rows.
    clipped = [available is not None and bool(row) and ' ' not in row and _terminal_columns(row) >= available
               for row in rows]
    parts, prefix = [rows[0]], None
    for at, row in enumerate(rows):
        if at:
            prev = rows[at - 1]
            words = row.split(maxsplit=1)
            wrapped = (available is not None and prev and words
                       and _terminal_columns(prev) + 1 + _terminal_columns(words[0]) > available)
            parts.extend((' ' if wrapped else '\n', row))
        if clipped[at]:
            # The text a local send must start with ends at the first clipped token.
            prefix = ''.join(parts) if prefix is None else prefix
            parts.append('…')
    partial = cut or prefix is not None
    if cut:
        prefix = ''.join(parts) if prefix is None else prefix
        if not parts[-1] == '…':
            parts.append('…')
    entry = {'id': index, 'text': ''.join(parts), 'time': None, 'partial': partial, 'kind': kind}
    if partial:
        entry['prefix'] = prefix
    if include_rows:
        entry['rows'] = rows
    return entry


def _entry_row(row):
    return row.startswith((ENTRY, INDENT))


def _section_start(lines, end):
    body = end
    while body > 0 and (not lines[body - 1] or _entry_row(lines[body - 1])):
        body -= 1
    header = body - 1
    while header >= 0 and HEADER_CONTINUATION.match(lines[header]):
        header -= 1
    if header >= 0 and lines[header].startswith('• '):
        title = ' '.join(row[2:] for row in lines[header:body])
        for order, pattern in enumerate(HEADERS):
            if pattern.fullmatch(title):
                return header, body, order
    return header, body, None


def _has_status_above(lines, header):
    if header < 2 or lines[header - 1]:
        return False
    status = header - 2
    while status > 0 and lines[status].startswith('  └ '):
        status -= 1
    # A status at row zero means the bottom pane may have clipped the preview.
    return status > 0 and SPINNER.search(lines[status]) is not None


def _read_entries(body, kind, entries, width, *, include_rows):
    rows, cut = [], False
    for row in body:
        if row.startswith(ENTRY):
            if rows:
                if not rows[-1] and not cut:
                    return 'unexpected blank row'
                entries.append(_entry(len(entries), rows, cut, width, kind, include_rows=include_rows))
            rows, cut = [row[len(ENTRY):]], False
        elif not rows or cut:
            return 'unexpected row'
        elif row == CUT:
            cut = True
        elif len(rows) == 3:
            return 'unexpected row'
        else:
            rows.append(row[len(INDENT):])
    if not rows:
        return 'unexpected row'
    if not rows[-1] and not cut:
        return 'unexpected blank row'
    entries.append(_entry(len(entries), rows, cut, width, kind, include_rows=include_rows))
    return None


def _parse_with_key(plain_screen, width, *, include_rows=False):
    """Return (entries, key text) or a short refusal reason. Optionally keep the raw preview rows."""
    lines = plain_screen.splitlines()
    composer = codex_composer_row(lines, width)
    if composer is None:
        # This layout can establish an empty queue only. All entries require the footer check.
        return ([], None) if _restored_draft(lines) else 'unverified composer'
    lines = codex_unframed(lines, composer, width)

    bottom = composer - 1
    # Codex can leave a composer padding row in addition to the preview separator.
    for _ in range(2):
        if bottom < 0 or lines[bottom]:
            break
        bottom -= 1
    if bottom < 0:
        return [], None
    hint = HINT.fullmatch(lines[bottom])
    if not hint and not _entry_row(lines[bottom]):
        return [], None

    end = bottom if hint else bottom + 1
    header, body, order = _section_start(lines, end)
    if order is None:
        return 'unexpected row'
    kind = TITLES[order][0]
    if not hint and kind == 'queued':
        return 'clipped'
    if hint and kind != 'queued':
        return 'unexpected row'

    # Read preceding sections in reverse order, across exactly one separator row.
    sections = [(kind, body, end)]
    while header > 0:
        end = header
        while end > 0 and not lines[end - 1]:
            end -= 1
        if end == 0:
            break
        earlier, body, previous = _section_start(lines, end)
        # Codex puts one blank row between sections. Text above more blank rows is not the queue, for example the folder
        # row of the start banner, which is indented like an entry (B1680).
        if previous is None and (header - end > 1 or not _entry_row(lines[end - 1])):
            break
        if previous is None or previous >= order or header - end != 1:
            return 'unexpected row'
        order, header = previous, earlier
        sections.append((TITLES[order][0], body, end))

    if not hint and not _has_status_above(lines, header):
        return 'clipped'

    entries = []
    for kind, body, end in reversed(sections):
        reason = _read_entries(lines[body:end], kind, entries, width, include_rows=include_rows)
        if reason is not None:
            return reason
    return entries[-50:], hint[1] if hint else None


def _parse(plain_screen, width):
    """Return entries or a short refusal reason."""
    result = _parse_with_key(plain_screen, width)
    return result if isinstance(result, str) else result[0]


def _wrap_rows(rows, available):
    wraps = set()
    if available is None:
        return wraps
    for index, (prev, row) in enumerate(pairwise(rows), start=1):
        words = row.split(maxsplit=1)
        if prev and words and _terminal_columns(prev) + 1 + _terminal_columns(words[0]) > available:
            wraps.add(index)
    return wraps


def _join_rows(rows, wraps):
    return rows[0] + ''.join((' ' if index in wraps else '\n') + row
                             for index, row in enumerate(rows[1:], start=1))


def edit_key(key_text) -> str | None:
    if not isinstance(key_text, str):
        return None
    *modifiers, arrow = key_text.split('+')
    if (arrow not in EDIT_ARROWS or len(set(modifiers)) != len(modifiers)
            or any(modifier not in EDIT_MODIFIERS for modifier in modifiers)):
        return None
    return ''.join(EDIT_MODIFIERS[modifier] for modifier in modifiers) + EDIT_ARROWS[arrow]


def _pane_number(entry, field, run):
    result = run([paths.TMUX, 'display', '-p', '-t', entry['id'], field],
                 check=True, capture_output=True, text=True, timeout=5)
    return int(result.stdout)


def _draft_start(entry, draft, run):
    # The poll returned text rows without a screen offset. Bind cursor checks to the same draft, and the frame to
    # the pane width of this same capture (terminal_input.codex_verified_capture).
    styled, lines, start, width = terminal_input.codex_verified_capture(entry, run)
    if (start is not None and not terminal_input.approval('\n'.join(lines))
            and terminal_input.codex_draft_rows(entry, styled, lines, start, raw=True, width=width) == draft):
        return start
    return None


def _composer_empty(entry, styled, lines, start, width):
    """True only in the one empty state that every Codex capture shows: Codex replaces a draft with the pulled-back
    message. The prompt row shows the placeholder, the composer ends on the next row (the closing rule of the frame,
    terminal_input.codex_frame_state, or the blank padding row), and the footer starts right after it. A bare prompt
    row, blank rows inside the frame, or extra blank rows before the footer are a blank-only draft (B1323)."""
    if any(terminal_input.codex_draft_rows(entry, styled, lines, start, width=width)):
        return False
    if terminal_input.codex_blank_only(lines, start, start + 1):
        return False
    end = terminal_input._codex_composer_end(lines, start, width)
    rows = codex_unframed(lines, start, width)
    footer = next((i for i in range(len(rows), end, -1) if rows[i - 1].strip()), end)
    while footer > end and rows[footer - 1].strip():
        footer -= 1
    return end == start + 1 and footer == end + 1 and not rows[end].strip()


def _draft_kept(entry):
    version = _agent_version(entry)
    message = KEPT + (f' Codex {version} may have changed how it shows the input.' if version else '')
    return terminal_input.DraftKept(message)


def _logical_line_starts(entry, draft, run, sleep, check_budget, ambiguous):
    """Read logical line starts and verify that the cursor returns to the original end."""
    start = None
    row_ends = [(2 + _terminal_columns(row), index) for index, row in enumerate(draft)]

    def cursor():
        result = run([paths.TMUX, 'display', '-p', '-t', entry['id'], '#{cursor_x} #{cursor_y}'],
                     check=True, capture_output=True, text=True, timeout=5)
        x, y = map(int, result.stdout.split())
        return x, y - start

    def move(key, expected):
        nonlocal start
        try:
            fresh_start = _draft_start(entry, draft, run)
            if fresh_start is None or (start is not None and fresh_start != start):
                raise _draft_kept(entry)
            start = fresh_start
            before = cursor()
            if before != expected:
                raise _draft_kept(entry)
            check_budget()
            run([paths.TMUX, 'send-keys', '-t', entry['id'], key], check=True, capture_output=True, timeout=5)
            for _ in range(20):
                sleep(.03)
                after = cursor()
                if after != before:
                    return after
        except (OSError, ValueError, subprocess.SubprocessError):
            raise _draft_kept(entry) from None
        raise _draft_kept(entry)

    position = row_ends[-1]
    starts = []
    home_changed_rows = False
    while True:
        x, row = move('Home', position)
        if x != 2 or not 0 <= row <= position[1]:
            raise _draft_kept(entry)
        home_changed_rows |= row < position[1]
        starts.append(row)
        if row == 0:
            break
        position = row_ends[row - 1]
        if position[0] == 2 or move('Left', (x, row)) != position:
            raise _draft_kept(entry)

    for row, next_row in pairwise([*reversed(starts), len(draft)]):
        end = row_ends[next_row - 1]
        if move('End', (2, row)) != end:
            raise _draft_kept(entry)
        if next_row < len(draft) and move('Right', end) != (2, next_row):
            raise _draft_kept(entry)
    # Only an ambiguous break needs proof that Home is logical; typed breaks read the same either way.
    if ambiguous and not home_changed_rows:
        version = terminal_input._codex_package_version(entry)
        core = re.fullmatch(r'v?(\d+\.\d+\.\d+)(?:[-+][\w.-]+)?', version or '')
        if core is None or core[1] not in LOGICAL_HOME_VERSIONS:
            raise _draft_kept(entry)
    return set(starts)


def _split_word(upper, lower, available):
    """True when a full upper row can end inside a word longer than the row (break_words, no space dropped).
    Other breaks without a space (after a hyphen, a slash, between CJK characters) are refused by
    _wrap_requires_space; this check covers only the long-word split between two allowed characters."""
    if _terminal_columns(upper) != available or not lower.split():
        return False
    return _terminal_columns(upper.rsplit(' ', 1)[-1]) + _terminal_columns(lower.split()[0]) > available


def _wrap_requires_space(upper, lower):
    """Allow ASCII AL/NU, IS, CP, OP and straight QU pairs per UAX #14 LB19, LB23, LB28, LB29 and LB30."""
    u, l = upper[-1], lower[0]
    upper_alnum = u.isascii() and u.isalnum()
    lower_alnum = l.isascii() and l.isalnum()
    quotes = "\"'"
    # LB19: no break on either side of a straight quote. Only next to ASCII: East Asian rules differ (LB19a).
    return (u in quotes and l.isascii() and not l.isspace() or l in quotes and u.isascii() and not u.isspace()
            or upper_alnum and (lower_alnum or l in '([')
            or u in ',.:;' and l.isascii() and l.isalpha()
            or u in ')]' and lower_alnum)


def _row_key(rows):
    return ' '.join(row.strip() for row in rows)


def pull_back(entry, expect, count, run=subprocess.run, sleep=time.sleep, *, started=None, clock=time.monotonic) -> str:
    """Pull back the last queued prompt while the server holds its send lock.

    If a screen row break could be a soft wrap, verify the logical line starts with cursor movement.
    Both views trim whitespace at row breaks. A double space or a tab exactly at a soft wrap comes back as one space.
    """
    if entry['agent'] != 'codex':
        raise ValueError('Only Codex queues can be pulled back here.')
    if not isinstance(expect, str) or not expect or type(count) is not int or count <= 0:
        raise ValueError('Select the last queued message first.')
    terminal_input.verify(entry, run, leave_copy_mode=True)
    # The width comes from the same tmux command as the screen, so the frame rules bind this capture (B1323).
    styled, width = terminal_input.capture_with_width(entry, run)
    screen = terminal_input.ANSI_SGR.sub('', styled)
    if width is None or width <= len(INDENT):
        raise RuntimeError('Tether could not read the Codex pane width. Check the terminal.')
    if terminal_input.approval(screen):
        raise RuntimeError('Respond to the pending approval before pulling back a queued message.')

    lines = screen.splitlines()
    start = codex_composer_row(lines, width)
    if start is not None and not _composer_empty(entry, styled, lines, start, width):
        raise terminal_input.DraftError('There is an unsent draft in the Codex input. Tether pulls a queued message '
                                        'back only into an empty input, because Codex replaces the draft.')
    result = 'unverified composer' if start is None else _parse_with_key(screen, width, include_rows=True)
    if isinstance(result, str):
        version = _agent_version(entry) or 'unknown version'
        raise RuntimeError(f'Codex {version} shows its queue in a layout Tether does not know ({result}). '
                           'Pull it back in the terminal.')
    entries, key_text = result
    # Codex 0.166 chatwidget/input_restore.rs (pop_latest_queued_composer_state) pops queued_user_messages first.
    # bottom_pane/pending_input_preview.rs shows the edit hint only when that queue is nonempty.
    queued = [item for item in entries if item['kind'] == 'queued']
    if key_text is None or not queued:
        raise RuntimeError('Nothing is queued. Codex may already have sent the message.')
    key = edit_key(key_text)
    if key is None:
        version = _agent_version(entry) or 'unknown version'
        raise RuntimeError(f'Codex {version} names a key Tether does not know for editing queued messages ({key_text}).')
    last = queued[-1]
    if last['text'] != expect or len(queued) != count:
        raise RuntimeError('The Codex queue changed. Check the queued messages, then try again.')

    def over_budget():
        return started is not None and clock() - started > 4.0

    def check_budget():
        if over_budget():
            raise _draft_kept(entry)

    if over_budget():
        # The page stops waiting after 10 s. Nothing has moved yet, so refuse instead of starting late.
        raise RuntimeError('Tether waited too long to pull back the queued message. Nothing changed; try again.')
    run([paths.TMUX, 'send-keys', '-t', entry['id'], key], check=True, capture_output=True, timeout=5)

    for _ in range(10):
        sleep(.15)
        try:
            draft = terminal_input.prompt_draft(entry, run, raw_codex=True)
        except terminal_input.PaneTooSmall:
            raise
        except RuntimeError:
            continue
        if draft is None or any(draft):
            break
    else:
        raise terminal_input.DraftKept('Tether could not read the Codex input after the pull-back. '
                                       'The queued text may be in Codex’s input box; check the terminal.')
    if last['partial']:
        # The composer now shows text, so the entry left the queue. Only the cut preview cannot prove all of it.
        raise terminal_input.DraftKept(PARTIAL_KEPT)

    # The checks below count the "!" of a shell command as a column, but Codex draws it as the marker (B1287).
    if (draft is None or len(draft) > 30 or len(draft) > 1 and draft[0].startswith('!')
            or any(row and row[0].isspace() for row in draft)
            or _row_key(draft) != _row_key(last['rows'])):
        raise _draft_kept(entry)
    # The composer has a 2-column prompt and keeps the last column free: a 117-column row fits at 120, 118 wraps.
    available = width - 3
    wraps = _wrap_rows(draft, available)
    if len(draft) > 1:
        # Probe every break, not only ambiguous ones: a run of spaces hanging past the row edge looks like a short
        # row followed by a typed break, so "the next word fits" alone cannot prove a typed break.
        if key in PROBE_KEYS or any(_split_word(draft[i - 1], draft[i], available) for i in wraps):
            raise _draft_kept(entry)
        starts = _logical_line_starts(entry, draft, run, sleep, check_budget, bool(wraps))
        confirmed_wraps = set(range(1, len(draft))) - starts
        if (not confirmed_wraps <= wraps
                or any(not _wrap_requires_space(draft[i - 1], draft[i]) for i in confirmed_wraps)):
            raise _draft_kept(entry)
        wraps = confirmed_wraps
    text = _join_rows(draft, wraps)
    if '[Pasted Content ' in text or '[Image #' in text:
        raise _draft_kept(entry)

    clearing = False

    def before_clear():
        nonlocal clearing
        check_budget()
        clearing = True

    try:
        terminal_input.clear_draft(entry, run, expect=draft, raw_codex=True, before_clear=before_clear)
    except Exception as exc:
        if clearing:
            raise ClearIncomplete(text, CLEAR_WARNING) from exc
        if isinstance(exc, terminal_input.DraftKept):
            raise
        raise _draft_kept(entry) from exc
    return text


def parse(plain_screen, width=None) -> list | None:
    """Return waiting entries, or None when the screen fails the format check."""
    result = _parse(plain_screen, width)
    return result if isinstance(result, list) else None


def for_chat(entry, plain_screen):
    """Use the existing live-status frame and log each version/reason once. None: the queue could not be read."""
    width = None
    if VISIBLE_TITLE.search(plain_screen):
        try:
            result = subprocess.run([paths.TMUX, 'display', '-p', '-t', entry['id'], '#{pane_width}'],
                                    check=True, capture_output=True, text=True, timeout=5)
            columns = int(result.stdout)
            if columns > 0:
                width = columns
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    result = _parse(plain_screen, width)
    if isinstance(result, list):
        return result
    version = _agent_version(entry) or 'unknown version'
    key = (version, result)
    with _refusal_lock:
        if key not in _refusals:
            _refusals.add(key)
            print(f'Codex {version} queue block did not match ({result}); queued prompts hidden',
                  file=sys.stderr, flush=True)
    return None

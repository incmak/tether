"""Read and pull back Codex's queued follow-ups through its visible tmux frame."""
from itertools import pairwise
import re
import subprocess
import sys
import threading
import time

import paths
import terminal_input
from terminal_input import _agent_version, _terminal_columns, codex_composer_row

TITLE = 'Queued follow-up inputs'
HEADER = '• ' + TITLE
ENTRY = '  ↳ '
INDENT = '    '
CUT = INDENT + '…'
HINT = re.compile(r'^    (\S.*) edit last queued message$')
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


def _entry(index, rows, cut, width, *, include_rows):
    available = width - len(INDENT) if width is not None else None
    # A full row can be an ordinary wrap. An unbroken token can also be clipped at the edge (a URL).
    partial = cut or (available is not None and any(
        ' ' not in row and _terminal_columns(row) >= available for row in rows if row))
    text = _join_rows(rows, _wrap_rows(rows, available)) + ('…' if partial else '')
    entry = {'id': index, 'text': text, 'time': None, 'partial': partial}
    if include_rows:
        entry['rows'] = rows
    return entry


def _parse_with_key(plain_screen, width, *, include_rows=False):
    """Return (entries, key text), or a short refusal reason. Optionally keep each entry's unjoined preview rows."""
    lines = plain_screen.splitlines()
    composer = codex_composer_row(lines)
    if composer is None:
        # This layout can establish an empty queue only. All entries require the footer check.
        return ([], None) if _restored_draft(lines) else 'unverified composer'

    bottom = composer - 1
    # Codex can leave a composer padding row in addition to the preview separator.
    for _ in range(2):
        if bottom < 0 or lines[bottom]:
            break
        bottom -= 1
    if bottom < 0:
        return [], None
    hint = HINT.fullmatch(lines[bottom])
    if hint is None:
        # A clipped preview ends on an entry or continuation row, with the queued header above those rows.
        # Rows under a steer header only are not a queue.
        if not lines[bottom].startswith((ENTRY, INDENT)):
            return [], None
        while bottom >= 0 and (not lines[bottom] or lines[bottom].startswith((ENTRY, INDENT))):
            bottom -= 1
        return 'clipped' if bottom >= 0 and lines[bottom] == HEADER else ([], None)

    top = bottom - 1
    while top >= 0 and (not lines[top] or lines[top].startswith((ENTRY, INDENT))):
        top -= 1
    if top < 0 or lines[top] != HEADER:
        return 'unexpected row'

    # Only the rows below this header belong to the queue. Steer sections, including
    # any wrapped headers and separators, stay above it.
    entries, rows, cut = [], [], False
    for row in lines[top + 1:bottom]:
        if row.startswith(ENTRY):
            if rows:
                if not rows[-1] and not cut:
                    return 'unexpected blank row'
                entries.append(_entry(len(entries), rows, cut, width, include_rows=include_rows))
            rows, cut = [row[len(ENTRY):]], False
        elif not rows or cut:
            return 'unexpected row'
        elif row == CUT:
            cut = True
        else:
            rows.append(row[len(INDENT):])
    if not rows or (not rows[-1] and not cut):
        return 'unexpected blank row'
    entries.append(_entry(len(entries), rows, cut, width, include_rows=include_rows))
    return entries[-50:], hint[1]


def _parse(plain_screen, width):
    """Return entries or a short refusal reason."""
    result = _parse_with_key(plain_screen, width)
    return result if isinstance(result, str) else result[0]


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
    # The poll returned text rows without a screen offset. Bind cursor checks to the same draft.
    styled = terminal_input.capture(entry, run, styled=True)
    screen = terminal_input.ANSI_SGR.sub('', styled)
    lines = screen.splitlines()
    start = codex_composer_row(lines)
    if (start is not None and not terminal_input.approval(screen)
            and terminal_input.codex_draft_rows(entry, styled, lines, start, raw=True) == draft):
        return start
    return None


def _draft_kept(entry):
    version = _agent_version(entry)
    message = KEPT + (f' Codex {version} may have changed how it shows the input.' if version else '')
    return terminal_input.DraftKept(message)


def _logical_line_starts(entry, draft, run, sleep, check_budget):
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
    if not home_changed_rows:
        version = terminal_input._codex_package_version(entry)
        core = re.fullmatch(r'v?(\d+\.\d+\.\d+)(?:[-+][\w.-]+)?', version or '')
        if core is None or core[1] not in LOGICAL_HOME_VERSIONS:
            raise _draft_kept(entry)
    return set(starts)


def _split_word(upper, lower, available):
    """A full upper row can end inside a word longer than the row, with no space dropped. Only such a word can be
    split, so short words at the break mean a wrap at a space (live: rows of 117 at 120 columns ending in "to")."""
    if _terminal_columns(upper) != available or not lower.split():
        return False
    return _terminal_columns(upper.rsplit(' ', 1)[-1]) + _terminal_columns(lower.split()[0]) > available


def _wrap_requires_space(upper, lower):
    """Allow ASCII AL/NU, IS, CP, OP and straight QU pairs per UAX #14 LB19, LB23, LB28, LB29 and LB30."""
    u, l = upper[-1], lower[0]
    upper_alnum = u.isascii() and u.isalnum()
    lower_alnum = l.isascii() and l.isalnum()
    quotes = "\"'"
    return (u in quotes or l in quotes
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
    styled = terminal_input.capture(entry, run, styled=True)
    screen = terminal_input.ANSI_SGR.sub('', styled)
    try:
        width = _pane_number(entry, '#{pane_width}', run)
    except ValueError:
        width = 0
    if width <= len(INDENT):
        raise RuntimeError('Tether could not read the Codex pane width. Check the terminal.')
    if terminal_input.approval(screen):
        raise RuntimeError('Respond to the pending approval before pulling back a queued message.')

    lines = screen.splitlines()
    start = codex_composer_row(lines)
    if start is not None and any(terminal_input.codex_draft_rows(entry, styled, lines, start)):
        raise terminal_input.DraftError('There is an unsent draft in the Codex input. Tether pulls a queued message '
                                        'back only into an empty input, because Codex replaces the draft.')
    result = 'unverified composer' if start is None else _parse_with_key(screen, width, include_rows=True)
    if isinstance(result, str):
        version = _agent_version(entry) or 'unknown version'
        raise RuntimeError(f'Codex {version} shows its queue in a layout Tether does not know ({result}). '
                           'Pull it back in the terminal.')
    entries, key_text = result
    if not entries:
        raise RuntimeError('Nothing is queued. Codex may already have sent the message.')
    key = edit_key(key_text)
    if key is None:
        version = _agent_version(entry) or 'unknown version'
        raise RuntimeError(f'Codex {version} names a key Tether does not know for editing queued messages ({key_text}).')
    last = entries[-1]
    if last['text'] != expect or len(entries) != count:
        raise RuntimeError('The Codex queue changed. Check the queued messages, then try again.')

    run([paths.TMUX, 'send-keys', '-t', entry['id'], key], check=True, capture_output=True, timeout=5)

    def check_budget():
        if started is not None and clock() - started > 4.0:
            raise _draft_kept(entry)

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

    if (draft is None or len(draft) > 30 or any(row and row[0].isspace() for row in draft)
            or _row_key(draft) != _row_key(last['rows'])):
        raise _draft_kept(entry)
    # The composer has a 2-column prompt and keeps the last column free: a 117-column row fits at 120, 118 wraps.
    available = width - 3
    wraps = _wrap_rows(draft, available)
    if wraps:
        if key in PROBE_KEYS or any(_split_word(draft[i - 1], draft[i], available) for i in wraps):
            raise _draft_kept(entry)
        starts = _logical_line_starts(entry, draft, run, sleep, check_budget)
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
    """Return queued entries, or None when the screen fails the format check."""
    result = _parse(plain_screen, width)
    return result if isinstance(result, list) else None


def for_chat(entry, plain_screen):
    """Use the existing live-status frame and log each version/reason once."""
    width = None
    if TITLE in plain_screen:
        try:
            columns = _pane_number(entry, '#{pane_width}', subprocess.run)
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
    return []

"""Read Codex's pending input preview from a visible tmux frame."""
from itertools import pairwise
import re
import subprocess
import sys
import threading

import detection_rules
import paths
from terminal_input import _agent_version, _terminal_columns, codex_composer_row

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
HINT = re.compile(r'^    \S.* edit last queued message$')
SPINNER = detection_rules.pattern('codex', 'REPLIES_SPINNER')
INTERRUPTED = '■ Conversation interrupted - use /feedback if something went wrong'

_refusals = set()
_refusal_lock = threading.Lock()


def _restored_draft(lines):
    """After Esc, the restored queue can fill the composer and hide its footer."""
    top = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].startswith('› ')), None)
    if top is None or not lines[top].endswith(' ↑'):
        return False
    above = next((row for row in reversed(lines[:top]) if row and not row.startswith(' ')), None)
    return above == INTERRUPTED and all(not row or row.startswith('  ') for row in lines[top + 1:])


def _entry(index, rows, cut, width, kind):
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


def _read_entries(body, kind, entries, width):
    rows, cut = [], False
    for row in body:
        if row.startswith(ENTRY):
            if rows:
                if not rows[-1] and not cut:
                    return 'unexpected blank row'
                entries.append(_entry(len(entries), rows, cut, width, kind))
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
    entries.append(_entry(len(entries), rows, cut, width, kind))
    return None


def _parse(plain_screen, width):
    """Return entries or a short refusal reason."""
    lines = plain_screen.splitlines()
    composer = codex_composer_row(lines)
    if composer is None:
        # This layout can establish an empty queue only. All entries require the footer check.
        return [] if _restored_draft(lines) else 'unverified composer'

    bottom = composer - 1
    # Codex can leave a composer padding row in addition to the preview separator.
    for _ in range(2):
        if bottom < 0 or lines[bottom]:
            break
        bottom -= 1
    if bottom < 0:
        return []
    hint = HINT.fullmatch(lines[bottom]) is not None
    if not hint and not _entry_row(lines[bottom]):
        return []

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
        if previous is None and not _entry_row(lines[end - 1]):
            break
        if previous is None or previous >= order or header - end != 1:
            return 'unexpected row'
        order, header = previous, earlier
        sections.append((TITLES[order][0], body, end))

    if not hint and not _has_status_above(lines, header):
        return 'clipped'

    entries = []
    for kind, body, end in reversed(sections):
        reason = _read_entries(lines[body:end], kind, entries, width)
        if reason is not None:
            return reason
    return entries[-50:]


def parse(plain_screen, width=None) -> list | None:
    """Return waiting entries, or None when the screen fails the format check."""
    result = _parse(plain_screen, width)
    return result if isinstance(result, list) else None


def for_chat(entry, plain_screen):
    """Use the existing live-status frame and log each version/reason once."""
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
    return []

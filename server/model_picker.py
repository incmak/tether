"""Read and drive each agent's /model picker so the page can offer plain tap-to-choose lists.

The agents draw very different pickers: Claude a long numbered, scrolling list with an effort slider (left/right);
Codex a numbered model list followed by a numbered reasoning-level list; Antigravity a searchable list with an effort
slider. This module opens the picker, reads it, moves the selection with arrow keys (checking the screen after every key),
and always closes it again. Nothing is chosen unless apply() is asked to confirm.
"""
import json
import os
import re
import subprocess
import time
from collections import Counter
from datetime import datetime
from functools import partial

import choice_state
import claude_probe
import codex_efforts
import detection_rules
import paths

TMUX = paths.TMUX
POLL_INTERVAL = 0.025
REDRAW_TIMEOUT = 1.5
COMMAND_TIMEOUT = 3
MAX_STEPS = 40
MAX_ROWS = 30


class PickerError(RuntimeError):
    """The picker could not be read or driven; the message is safe to show the user."""


class ModelSetUnsettled(PickerError):
    """Claude confirmed the model change, but the pane still shows its picker or dialog. No key may follow (B919)."""


CODEX_PLAN_NOTE = 'The reasoning level is set for Plan mode only. Default mode has its own.'
NARROW_MODELS = 'The pane is too narrow to read the model names. Widen it, then try again.'


# ---- screen text -------------------------------------------------------------------------------------------------

def capture(entry, run=subprocess.run, history=80):
    result = run([TMUX, 'capture-pane', '-p', '-S', '-%d' % history, '-t', entry['id']], capture_output=True, text=True, timeout=5)
    return result.stdout


def visible(entry, run=subprocess.run, *, strict=False):
    """The pane text. strict: any failed capture, a timeout too, raises PickerError, so it never counts as a closed
    picker (B919, B987)."""
    try:
        result = run([TMUX, 'capture-pane', '-p', '-t', entry['id']], capture_output=True, text=True, timeout=5)
    except (subprocess.SubprocessError, OSError) as error:
        if not strict:
            raise
        raise PickerError('Could not read the terminal. Check the terminal view.') from error
    if strict and getattr(result, 'returncode', 0) != 0:
        raise PickerError('Could not read the terminal. Check the terminal view.')
    return result.stdout


def press(entry, *keys, run=subprocess.run):
    run([TMUX, 'send-keys', '-t', entry['id'], *keys], check=True, capture_output=True, timeout=5)


LEVEL_IN_NAME = detection_rules.pattern('common', 'MODEL_LEVEL_IN_NAME')
CLAUDE_HINT = 'enter to set as default · s to use this session only · '
CLAUDE_SAVE_HINT = 's to use this session only · enter to save · '
CLAUDE_NAVIGATE_HINT = '↑/↓ to navigate · '
CLAUDE_EXPAND_HINT = 'enter to expand · '
RULE_LINE = detection_rules.pattern('common', 'RULE_LINE')
CLAUDE_DIALOG_RULE = detection_rules.pattern('claude', 'DIALOG_RULE')
CODEX_SELECT_HINT = 'enter select · esc back'
CODEX_EFFORT_HINT = 'enter default · s session · esc back'
# Codex 0.180.0 in Plan mode: Enter on the current model's level asks where to apply it. Tether presses s, never Enter.
CODEX_SCOPE_HINT = 'enter scope · s session · esc back'
CODEX_EFFORT_HINTS = (CODEX_EFFORT_HINT, CODEX_SCOPE_HINT)
CODEX_ADVANCED_HINTS = (*CODEX_EFFORT_HINTS, 'enter apply · s session · esc back')
CODEX_HINTS = (CODEX_SELECT_HINT, *CODEX_ADVANCED_HINTS)
CODEX_MODEL_HEADER = 'Select Model and Effort'
CODEX_EFFORT_HEADER = 'Select Reasoning Level for '
CODEX_ADVANCED_HEADER = 'Advanced Reasoning'
CODEX_ADVANCED_WARNING = '⚠ Consumes usage limits faster'
CODEX_MORE = 'More reasoning…'


CLAUDE_FOOTERS = tuple(prefix + hint + 'esc to cancel' for prefix in ('', CLAUDE_NAVIGATE_HINT)
                       for hint in (CLAUDE_HINT, CLAUDE_SAVE_HINT, CLAUDE_EXPAND_HINT))


def claude_footer(lines):
    """Claude's picker footer: the last block of lines, after a blank line, that is exactly one known key hint (a narrow
    pane wraps it). 2.1.337 adds "↑/↓ to navigate · " in front at 80 columns and more. None for anything else: text
    after the footer, an unknown hint, or a cut one. Each key the picker sends depends on this check (B919)."""
    end = len(lines)
    while end and not lines[end - 1].strip():
        end -= 1
    start = end
    while start and lines[start - 1].strip():
        start -= 1
    footer = ' '.join(' '.join(lines[start:end]).lower().split())
    return (start, footer) if start and footer in CLAUDE_FOOTERS else None


def picker_open(agent, text):
    """Recognize the active model picker in the visible pane."""
    if agent == 'codex':
        return codex_kind(text) is not None
    if agent == 'antigravity':
        return antigravity_open(text)
    if agent == 'claude':
        found = claude_footer(text.splitlines())
        if found is None:
            return False
        if found[1].endswith(CLAUDE_HINT + 'esc to cancel'):
            return claude_window_valid(text)
        if found[1].endswith((CLAUDE_SAVE_HINT + 'esc to cancel', CLAUDE_EXPAND_HINT + 'esc to cancel')):
            # These hints need the model heading in the same panel.
            for line in reversed(text.splitlines()):
                if line.strip() == 'Select model':
                    return claude_window_valid(text)
                if line.strip() and (RULE_LINE.match(line) or CLAUDE_DIALOG_RULE.match(line)):
                    break
                if line.lstrip().startswith('❯') and not (NUMBERED.match(line) or more_row(line)):
                    break
    return False


def region(text, header):
    """The screen text from the newest picker header onward (older pickers stay in the scrollback)."""
    lines = text.splitlines()
    start = header_position(text, header)
    return lines[start:] if start >= 0 else []


# ---- parsers: one per agent --------------------------------------------------------------------------------------

NUMBERED = detection_rules.pattern('common', 'MODEL_NUMBERED', names=('mark', 'number', 'body'))
CLAUDE_MORE_ROW = re.compile(r'\s*(?P<mark>❯?)\s*▸\s+(?P<label>More\b.*?)\s*')


def more_row(line):
    """The expandable "▸ More models" row. A narrow pane cuts it, for example to "More mode…"."""
    match = CLAUDE_MORE_ROW.fullmatch(line)
    if not match:
        return None
    label = match['label']
    if label == 'More models' or (label.endswith('…') and 'More models'.startswith(label[:-1])):
        return match
    return None
CLAUDE_MORE_ID = 'more-models'


def ordered_rows(lines):
    """The numbered rows in screen order, each as drawn: no merge, no sort."""
    rows = []
    for line in lines:
        match = NUMBERED.match(line)
        if not match:
            continue
        body = match['body'].rstrip()
        label, *rest = re.split(r'\s{2,}', body)
        current = '✔' in label or '(current)' in label
        label = re.sub(r'\s*(✔|\(current\))', '', label).strip()
        rows.append({'id': match['number'], 'label': label, 'current': current, 'selected': match['mark'] in ('❯', '›', '>'),
                     'detail': rest[0] if rest else ''})
    return rows


def numbered_rows(lines):
    rows = ordered_rows(lines)
    # A picker taller than the pane leaves older frames in the scrollback: the newest sighting of each row is the truth.
    latest = {}
    for row in rows:
        latest[row['id']] = row
    return sorted(latest.values(), key=lambda row: int(row['id']))


def claude_rows(lines):
    rows = numbered_rows(lines)
    for line in reversed(lines):
        if match := more_row(line):
            rows.append({'id': CLAUDE_MORE_ID, 'label': 'More models', 'current': False, 'selected': bool(match['mark'])})
            break
    return rows


def claude_model_name(row):
    """The name that Claude's "Switch model?" dialog and receipt use for this row. When Claude has no served model list, it
    draws a built-in one: "Haiku   Haiku 5.5 · Fastest for quick answers" (live on 2.1.351 and 2.1.352, B1543). There the
    label has no version, and the exact name starts the second column."""
    name = row['detail'].split(' · ')[0]
    return name if name.startswith(row['label'] + ' ') else row['label']


def parse_claude(text, on_screen=None):
    lines = region(text, 'Select model')
    rows = claude_rows(lines)
    if not rows:
        return None
    if on_screen is not None:
        # The list is taller than the pane: lines that scrolled into history keep their first-drawn look, so only the rows
        # still on screen can say which one is selected (and what the effort slider reads).
        shown = region(on_screen, 'Select model') or on_screen.splitlines()
        marked = {row['id'] for row in claude_rows(shown) if row['selected']}
        for row in rows:
            row['selected'] = row['id'] in marked
        lines = shown
    effort = claude_effort('\n'.join(lines))
    return {'kind': 'models', 'rows': rows, 'effort': effort}


def codex_effort_rows(lines):
    rows = ordered_rows(lines)
    for row in rows:
        row['label'] = re.sub(r'\s*\(default\)', '', row['label']).strip()
    return rows


def slider_level(lines):
    """Antigravity's effort slider: the level whose label sits under the ◉ marker."""
    for index, line in enumerate(lines):
        if '◉' in line and index + 1 < len(lines):
            column = line.index('◉')
            for match in re.finditer(r'[A-Za-z]+', lines[index + 1]):
                if match.start() <= column < match.end() and match[0].lower() in ORDER:
                    return match[0].lower()
    # A clipped marker does not reveal the selected level. Guessing the next
    # label can move the slider in the wrong direction or falsely report success.
    return None


MODEL_EFFORT = detection_rules.pattern('claude', 'MODEL_EFFORT', names=('level',))


def claude_effort(text):
    """The level on Claude's effort line ("Medium effort (default) ←/→ to adjust"); a narrow pane wraps the hint onto the next line."""
    found = None
    for match in MODEL_EFFORT.finditer(text):
        found = ' '.join(match['level'].lower().split())
    return found


MODEL_CURRENT = detection_rules.pattern('antigravity', 'MODEL_CURRENT')
AGY_KEY_HINTS = ('Keyboard: ↑/↓ Navigate ←/→ Effort enter Select esc Go Back',
                 'Keyboard: ↑/↓ Navigate enter Select esc Go Back')
AGY_LOCKED_HINT = 'Keyboard: ↑/↓ Navigate esc Go Back'
# With the cursor on Orchestrator, a Planner row and an Executor row replace the effort slider (B1642). Left/Right would
# change the planner there, so Tether reads no effort level and sends only Up, Down, Enter and Escape on that row.
AGY_ORCHESTRATOR = 'Orchestrator'
AGY_ORCHESTRATOR_HINT = 'Keyboard: ↑/↓ Navigate ←/→ Planner tab Next Field enter Select esc Go Back'
AGY_ORCHESTRATOR_CURSOR = re.compile(r'> Orchestrator(?: +\(current\))?')
AGY_ORCHESTRATOR_ROLES = (re.compile(r'[▸ ] Planner {2,}.*'), re.compile(r'[▸ ] Executor {2,}.*'))
# The receipt names both roles: "Model set to Orchestrator: Gemini Neon (High) plans, Gemini Helium (High) executes".
AGY_ORCHESTRATOR_RECEIPT = re.compile(r'orchestrator: [^:,()]+ \((?:low|medium|high|xhigh)\) plans, '
                                      r'[^:,()]+ \((?:low|medium|high|xhigh)\) executes', re.I)
AGY_LOCK_NOTE = re.compile(r'  \S.* · \S.*')
AGY_PLAN_EXCLUSION = ' Not included with your current plan.'
AGY_CURRENT_CONTEXT = re.compile(r'(?<= )\(current · [1-9][0-9]*(?:K(?P<end>\))?)?$')


def _agy_screen_detail(entry):
    if entry.get('agent') != 'antigravity':
        return ''
    from terminal_input import agy_screen_changed
    return agy_screen_changed(entry)


def _antigravity_picker_status_valid(status, rows):
    from terminal_input import AGY_KNOWN_EFFORTS, AGY_KNOWN_MODES, AGY_TASKS_STATUS, _antigravity_known_status

    if _antigravity_known_status(status):
        return True
    tasks = AGY_TASKS_STATUS.fullmatch(status)
    base = tasks[1] if tasks else status
    # Captured pickers can also show the picker's own "(current)" model (e.g. Gemini 4 Argon in agy_models.txt).
    current_models = []
    for line in rows:
        if line.startswith('  Effort '):
            break
        body = line[2:].strip()
        if current := MODEL_CURRENT.search(body):
            label = body[:current.start()].rstrip()
            if label and not re.search(r'\([^()]*$', label) and not label.endswith(('…', '...')):
                current_models.append(label)
    return any(base == f'{mode}{model} · {effort}'
               for mode in AGY_KNOWN_MODES
               for model in current_models
               for effort in AGY_KNOWN_EFFORTS)


def antigravity_picker_frame(text):
    """Identify the visible picker for Escape even when the cursor or rows cannot be read."""
    from terminal_input import _antigravity_known_status, agy_hints

    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    # The right-aligned mode/model status can follow the key hint. A status as wide as the pane has no padding.
    status = None
    if lines and (lines[-1].startswith('   ') and ' · ' in lines[-1] or _antigravity_known_status(lines[-1].strip())):
        status = lines.pop().strip()
    heading = next((index for index in reversed(range(len(lines))) if lines[index] == 'Switch Model'), None)
    if heading is None or heading + 1 == len(lines) or not lines[heading + 1].startswith('  Search:'):
        return None
    hint = next((index for index in range(heading + 2, len(lines)) if lines[index].startswith('Keyboard:')), None)
    if hint is None:
        return None
    shown_keys = ' '.join(' '.join(lines[hint:]).split())
    # For Escape, a changed key hint must be a single footer at the end of the panel.
    escape_hint = hint == len(lines) - 1 and shown_keys.endswith(agy_hints(' esc Go Back'))
    if not escape_hint and not any(keys.startswith(shown_keys)
                                   for keys in agy_hints(*AGY_KEY_HINTS, AGY_ORCHESTRATOR_HINT, AGY_LOCKED_HINT)):
        return None
    rows = lines[heading + 2:hint]
    if rows and rows[0].startswith('  ') and RULE_LINE.match(rows[0]):
        rows = rows[1:]  # The search field can have its own underline.
    # Either focus marker is accepted here so that Escape still closes the picker; antigravity_panel is stricter.
    roles = ()
    if (len(rows) > 2 and all(pattern.fullmatch(line) for pattern, line in zip(AGY_ORCHESTRATOR_ROLES, rows[-2:]))
            and any(AGY_ORCHESTRATOR_CURSOR.fullmatch(line) for line in rows[:-2])):
        rows, roles = rows[:-2], tuple(rows[-2:])
    if not all(line.startswith(('  ', '> ')) for line in rows):
        return None
    # The unindented rule above the title spans the pane when the composer is visible.
    rule = lines[heading - 1] if heading else ''
    width = len(rule) if re.fullmatch(r'─{3,}', rule) else None
    return rows, width, shown_keys, status, roles


def antigravity_panel(text):
    """Read the model rows and the selected row's plan note from the active picker."""
    from terminal_input import agy_hints

    frame = antigravity_picker_frame(text)
    if frame is None:
        return None
    rows, width, shown_keys, status, roles = frame
    lock_note = None
    # The hint says Left/Right acts on the Planner, so only it may carry the focus, and no slider or plan note fits.
    if roles and (not roles[0].startswith('▸ ') or not roles[1].startswith('  ')
                  or any(line.startswith('  Effort ') for line in rows)):
        return None
    if not roles and rows and AGY_LOCK_NOTE.fullmatch(rows[-1]) and not AGY_CURRENT_CONTEXT.search(rows[-1]):
        if not any(keys.startswith(shown_keys) for keys in agy_hints(AGY_LOCKED_HINT)) or any(
                line.startswith('  Effort ') for line in rows[:-1]):
            return None
        lock_note = rows.pop().strip()
    elif not any(keys.startswith(shown_keys)
                 for keys in agy_hints(*((AGY_ORCHESTRATOR_HINT,) if roles else AGY_KEY_HINTS))):
        return None
    if sum(line.startswith('> ') for line in rows) != 1 or any(
            RULE_LINE.match(line) or (' · ' in line and not (line.count(' · ') == 1 and AGY_CURRENT_CONTEXT.search(line)))
            for line in rows):
        return None
    if status is not None and not _antigravity_picker_status_valid(status, rows):
        return None
    return rows, width, lock_note


def antigravity_open(text):
    return antigravity_panel(text) is not None


def parse_antigravity(text):
    from terminal_input import _terminal_columns

    panel = antigravity_panel(text)
    if panel is None:
        return None
    lines, width, lock_note = panel
    rows = []
    for line in lines:
        if line.startswith('  Effort '):
            break
        body = line[2:].strip()
        current = MODEL_CURRENT.search(body)
        label = body[:current.start()].rstrip() if current else body
        columns = _terminal_columns(line)
        clipped = width is not None and columns >= width
        if lock_note and clipped:
            # The aligned current marker can be cut even when the model name is intact.
            name, gap, marker = body.rpartition('  ')
            if gap and marker and '(current)'.startswith(marker):
                label, current, clipped = name.rstrip(), None, False
        # A bare label that reaches the pane edge may have lost more text.
        context = AGY_CURRENT_CONTEXT.fullmatch(body, current.start()) if current else None
        # In 1.5.20 the current marker can carry a context size. If only the size
        # is cut at the pane edge, the marker still proves that the name is complete.
        context_verified = context and (context['end'] or columns == width)
        if (current and body[current.start():] != '(current)' and not context_verified
                or re.search(r'\([^()]*$', label) or label.endswith(('…', '...'))
                or not current and clipped):
            raise PickerError(NARROW_MODELS)
        rows.append({'id': label, 'label': label, 'current': bool(current), 'selected': line.startswith('> ')})
    # The capture can also strip a space where the note reaches the pane edge.
    note_clipped = (lock_note is not None and not lock_note.endswith(AGY_PLAN_EXCLUSION)
                    and width is not None and _terminal_columns(lock_note) + 2 >= width - 1)
    return {'kind': 'models', 'rows': rows, 'effort': None if lock_note else slider_level(lines),
            'lock_note': lock_note, 'lock_note_clipped': note_clipped} if rows else None


PARSERS = {'antigravity': parse_antigravity}


def header_position(text, header):
    lines = text.splitlines()
    positions = []
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        paragraph = []
        for row in lines[index:index + 4]:
            if not row.strip() or NUMBERED.match(row):
                break
            paragraph.append(row.strip())
        if header.lower() in ' '.join(paragraph).lower():
            positions.append(index)
    return positions[-1] if positions else -1


def parse(entry, text, on_screen=None):
    if entry['agent'] == 'codex':
        # Only the live frame counts: Codex draws its whole window there, and scrollback rows are older frames that
        # can disagree with it (review r1 #1).
        panel = codex_panel(text if on_screen is None else on_screen)
        if not panel:
            return None
        kind, rows, extra = panel
        signature = codex_signature(panel)
        if kind == 'effort':
            # More reasoning holds the cursor but opens a menu instead of applying an effort.
            return {'kind': kind, 'rows': [row for row in rows if row['label'] != CODEX_MORE], 'cursor_rows': rows,
                    'model': extra, 'signature': signature}
        return {'kind': kind, 'rows': rows, 'effort': None, 'marks': extra if kind == 'models' else None,
                'signature': signature}
    if entry['agent'] == 'claude':
        return parse_claude(text, on_screen)
    return PARSERS[entry['agent']](on_screen if on_screen is not None else text)


# ---- driving -----------------------------------------------------------------------------------------------------

def screen_reads(entry, run, sleep, timeout, *, strict=False, skip_failed=False):
    """Read immediately, then poll within the time budget, even with a no-op sleep in tests. skip_failed: a failed
    capture reads as an empty screen, so the caller's other checks still run."""
    deadline = time.monotonic() + timeout
    polls = round(timeout / POLL_INTERVAL)
    for index in range(polls + 1):
        try:
            text = picker_screen(entry, run, strict=strict or skip_failed)
        except PickerError:
            if not skip_failed:
                raise
            text = ''
        yield text
        remaining = deadline - time.monotonic()
        if index == polls or remaining <= 0:
            return
        sleep(min(POLL_INTERVAL, remaining))


def wait_screen(entry, matches, run, sleep, timeout, *, stable=False, strict=False):
    previous = None
    for text in screen_reads(entry, run, sleep, timeout, strict=strict):
        if (not stable or text == previous) and matches(text):
            return text
        previous = text
    return None


def redraw(entry, key, run, sleep, read, expected, *, unchanged_ok=False, signature=None, allowed=None):
    """Verify the current value, then wait for two reads of a changed value.

    Codex: signature is the whole panel the caller planned this key on, checked on the read just before the key.
    allowed(panel) names the panels this key may lead to; any other verified panel stops the wait (review r1 #3)."""
    before = picker_screen(entry, run)
    agent = entry['agent']
    if not picker_open(agent, before):
        note = codex_version_note(entry) if agent == 'codex' else _agy_screen_detail(entry)
        raise PickerError('The model picker disappeared or could not be verified. Check the terminal view.' + note)
    if read(before) != expected or signature is not None and codex_signature(codex_panel(before)) != signature:
        raise PickerError('The model picker selection changed or could not be read. Check the terminal view.')
    press(entry, key, run=run)
    previous, unchanged = None, True
    for text in screen_reads(entry, run, sleep, REDRAW_TIMEOUT):
        is_open = picker_open(agent, text)
        if allowed is not None and is_open and not allowed(codex_panel(text)):
            raise PickerError('The model picker showed a different step than expected. Check the terminal view.'
                              + codex_version_note(entry))
        value = read(text) if is_open else None
        if value != expected:
            unchanged = False
            if value is not None and value == previous:
                return text
        previous = value
    if unchanged_ok and unchanged:
        return text
    detail = _agy_screen_detail(entry) if agent == 'antigravity' and not antigravity_open(text) else ''
    raise PickerError('The model picker did not finish redrawing. Check the terminal view.' + detail)


def snapshot(entry, run, on_screen=None):
    """Read the list from scrollback and the selected row from a live frame. Codex: the live frame alone."""
    if on_screen is None:
        on_screen = picker_screen(entry, run)
    if not picker_open(entry['agent'], on_screen):
        return None
    if entry['agent'] == 'codex':
        return parse(entry, on_screen)
    return parse(entry, capture(entry, run), on_screen)


def selected_index(rows):
    marked = [index for index, row in enumerate(rows) if row['selected']]
    return marked[0] if len(marked) == 1 else None


def selected_row(rows):
    index = selected_index(rows)
    return rows[index] if index is not None else None


def codex_kind(text):
    panel = codex_panel(text)
    return panel[0] if panel else None


def codex_panel(text):
    """Verify a Codex panel by its heading, numbered rows and active key hint."""
    lines = text.rstrip().splitlines()
    hint = ''
    while lines and lines[-1].strip():
        hint = ' '.join((lines.pop().lower() + ' ' + hint).split())
        if hint in CODEX_HINTS:
            break
        if not any(full_hint.endswith(hint) for full_hint in CODEX_HINTS):
            return None
    else:
        return None

    row_lines, marks = [], set()
    while lines:
        line = lines[-1]
        if choice_state.CODEX_UNNUMBERED.fullmatch(line.rstrip()):
            return None  # a row with no number that the catalog did not confirm
        if NUMBERED.match(line):
            if '↑' in marks:  # Codex draws ↑ above the first row only.
                return None
            row_lines.append(line)
        elif line.strip() in ('↑', '↓'):
            # Codex shows at most 8 rows. ↓ sits below the last row, ↑ above the first (picker_style.rs).
            mark = line.strip()
            if mark in marks or (mark == '↓') != (not row_lines):
                return None
            marks.add(mark)
        elif line.strip():
            # Wrapped descriptions stay indented. A rule starts a different panel.
            if not line.startswith('     ') or RULE_LINE.match(line):
                break
        lines.pop()
    if not row_lines:
        return None
    heading = ''
    for line in reversed(lines[-4:]):  # The heading can wrap in a narrow pane.
        if not line.strip() or RULE_LINE.match(line) or line.lstrip().startswith(('›', '»', '•', '⎿')):
            break
        heading = ' '.join((line.strip() + ' ' + heading).split())
        if heading == CODEX_MODEL_HEADER:
            rows = ordered_rows(reversed(row_lines))
            if hint != CODEX_SELECT_HINT or not codex_window_valid('models', rows, marks):
                return None
            return 'models', rows, frozenset(marks)
        if heading in (CODEX_ADVANCED_HEADER, f'{CODEX_ADVANCED_HEADER} {CODEX_ADVANCED_WARNING}'):
            # Rows are read by position, not by name: a level Codex adds later must not hide the panel (B1337).
            rows = codex_effort_rows(reversed(row_lines))
            ok = hint in CODEX_ADVANCED_HINTS and codex_window_valid('advanced', rows, marks)
            return ('advanced', rows, None) if ok else None
        if heading.startswith(CODEX_EFFORT_HEADER):
            rows = codex_effort_rows(reversed(row_lines))
            if not codex_window_valid('effort', rows, marks):
                return None
            expected = (CODEX_SELECT_HINT,) if selected_row(rows)['label'] == CODEX_MORE else CODEX_EFFORT_HINTS
            return ('effort', rows, heading.removeprefix(CODEX_EFFORT_HEADER)) if hint in expected else None
    return None


CODEX_MAX_ROWS = choice_state.CODEX_MAX_ROWS


def codex_window_valid(kind, rows, marks):
    """The rows as Codex draws them, top to bottom (review r1 #1): numbers that count up by one with no gap or
    repeat, exactly one cursor row, and scroll marks that fit the numbers. Codex shows at most 8 rows and draws ↑
    exactly when rows are hidden above (selection_popup_common.rs); a pane too short for 8 rows shows fewer, with ↓.
    Only the model list is long enough to scroll; the effort panels start at 1 and have no marks."""
    if not rows or not all(row['id'].isdigit() for row in rows):
        return False
    return choice_state.codex_window_ok([int(row['id']) for row in rows], sum(row['selected'] for row in rows),
                                        sum(bool(row['current']) for row in rows), marks, scrolls=kind == 'models')


def codex_signature(panel):
    """Everything a key on this panel depends on: the panel, the model it names, every row as drawn (number, label,
    current, cursor) and the scroll marks. A key is sent only while the live panel still has this signature."""
    if not panel:
        return None
    kind, rows, extra = panel
    return (kind, extra, tuple((row['id'], row['label'], row['current'], row['selected']) for row in rows))


def codex_version(entry):
    """The version of the Codex that runs in this tab. A Codex tab entry carries no agent_version (B1345 review r1 #1), so
    read it as the screen readers do: the running binary's package, then the transcript. None when unknown."""
    from terminal_input import _agent_version
    version = _agent_version({**entry, 'agent': 'codex'})
    return version.removeprefix('v') if version else None


def codex_version_note(entry):
    version = codex_version(entry)
    return f' Codex {version} may have changed the model picker.' if version else ' A newer Codex may have changed the model picker.'


def codex_measured(lines, width):
    """True when tmux measured the pane width in the same command as this capture and no line is wider."""
    return width is not None and not any(choice_state.terminal_columns(line) > width for line in lines)


def picker_screen(entry, run=subprocess.run, *, strict=False):
    """The visible pane for a picker key. Codex: one plain capture with the pane width that tmux measured in the same
    command (review r1 #2). A capture without that width, or with a line wider than it, reads as no picker, so no key
    rests on it. Other agents: the plain capture, as before."""
    if entry['agent'] != 'codex':
        return visible(entry, run, strict=strict)
    from terminal_input import capture, split_pane_width
    try:
        text, width = split_pane_width(capture(entry, run, draft_width=True))
    except (subprocess.SubprocessError, OSError):
        return ''
    if not codex_measured(text.splitlines(), width):
        return ''
    if names := entry.get('codex_model_names'):
        # From row 10 the list draws no numbers.
        text = '\n'.join(choice_state.codex_number_rows(text.splitlines(), names))
    panel = codex_panel(text)
    if panel and panel[0] == 'models' and not choice_state.codex_window_complete(
            [int(row['id']) for row in panel[1]], panel[2], entry.get('codex_model_total')):
        return ''  # a list that hides models with no ↓, or shows more than Codex lists (review r2 #3)
    return text


def live_rows(agent, text, kind='models'):
    """Read rows from the visible picker. A Claude list can scroll past its heading."""
    if agent == 'antigravity':
        return (parse_antigravity(text) or {}).get('rows', [])
    if agent == 'claude':
        return claude_rows(region(text, 'Select model') or text.splitlines())
    panel = codex_panel(text)
    return panel[1] if panel and panel[0] == kind else []


def live_row_id(agent, text, kind='models'):
    row = selected_row(live_rows(agent, text, kind))
    return row['id'] if row else None


def move_to(entry, target_id, run=subprocess.run, sleep=time.sleep, screen=None):
    """Press Up/Down until the row with this id is selected."""
    if screen is None:
        screen = snapshot(entry, run)
    for _ in range(MAX_STEPS):
        if not screen:
            raise PickerError('The picker disappeared. Try again.' + _agy_screen_detail(entry))
        rows = screen.get('cursor_rows', screen['rows'])
        here = selected_index(rows)
        ids = [row['id'] for row in rows]
        if len(ids) != len(set(ids)):
            raise PickerError('The visible model names are ambiguous. Widen the pane, then try again.')
        if here is None:
            raise PickerError('Could not see which item is selected.')
        if rows[here]['id'] == target_id:
            return screen
        if target_id in ids:
            direction = 'Down' if ids.index(target_id) > here else 'Up'
        elif all(row['id'].isdigit() for row in rows) and target_id.isdigit():
            direction = 'Down' if int(target_id) > int(rows[here]['id']) else 'Up'
        else:
            raise PickerError('That choice is not in the list any more.')
        kind = screen['kind']
        def read(text):
            return live_row_id(entry['agent'], text, kind)
        signature = screen.get('signature')
        allowed = None
        if signature is not None:
            def allowed(panel, kind=kind, extra=signature[1] if kind == 'effort' else None):
                # Up and Down stay on this panel; on an effort panel, also on this model's.
                return panel[0] == kind and (kind != 'effort' or panel[2] == extra)
        frame = redraw(entry, direction, run, sleep, read, rows[here]['id'], signature=signature, allowed=allowed)
        after = snapshot(entry, run, frame)
        if not after or after['kind'] != screen['kind']:
            raise PickerError('The model picker changed while moving the selection.')
        screen = after
    raise PickerError('Could not reach that choice.')


ORDER = ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'extra high', 'max']


def rank(level):
    return ORDER.index(level) if level in ORDER else None


def picker_effort(agent, text):
    if agent == 'claude':
        if live_row_id(agent, text) == CLAUDE_MORE_ID:
            return None
        lines = region(text, 'Select model')
        level = claude_effort('\n'.join(lines) if lines else text)
    else:
        level = (parse_antigravity(text) or {}).get('effort')
    return level if rank(level) is not None else None


def slide(entry, direction, previous, run, sleep, *, model_row, slider_end=False):
    if model_row is None:
        raise PickerError('Could not see which model is selected.')
    expected = (model_row['id'], model_row['label'])
    agent = entry['agent']

    def read(text):
        # Different models can show the same effort level.
        row = selected_row(live_rows(agent, text))
        if row and (row['id'], row['label']) == expected:
            return picker_effort(agent, text)
        return None

    screen = redraw(entry, direction, run, sleep, read, previous, unchanged_ok=slider_end)
    return read(screen)


def set_effort(entry, wanted, level, run, sleep, *, model_row):
    """Left/Right on a slider until its label matches the wanted level."""
    wanted = wanted.lower()
    for _ in range(len(ORDER) + 2):
        if level == wanted:
            return level
        if rank(level) is None or rank(wanted) is None:
            raise PickerError('Could not set the "%s" effort level.' % wanted)
        level = slide(entry, 'Right' if rank(wanted) > rank(level) else 'Left', level, run, sleep, model_row=model_row)
    raise PickerError('This model does not offer "%s" effort.' % wanted)


# The slider shows only the current level, never its ends. A press at an end changes nothing, and a slow redraw
# looks the same for a while: wait the full redraw time before reading "no change" as the end.
def probe_levels(entry, previous, run, sleep, *, model_row):
    """The slider's levels in order, low to high: walk to the left end, then to the right end."""
    if rank(previous) is None:
        return []
    for _ in range(8):
        level = slide(entry, 'Left', previous, run, sleep, model_row=model_row, slider_end=True)
        if level == previous:
            break
        if rank(level) > rank(previous):
            raise PickerError('The effort slider moved the wrong way. Check the terminal view.')
        previous = level
    levels = [previous]
    for _ in range(8):
        level = slide(entry, 'Right', levels[-1], run, sleep, model_row=model_row, slider_end=True)
        if level == levels[-1]:
            break
        if rank(level) < rank(levels[-1]) or level in levels:
            raise PickerError('The effort slider moved the wrong way. Check the terminal view.')
        levels.append(level)
    return levels


def close(entry, run=subprocess.run, sleep=time.sleep):
    """Cancel the picker, verifying each parent panel before sending another Escape."""
    agent = entry['agent']

    def still_open(text):
        if agent == 'antigravity':
            return antigravity_picker_frame(text) is not None
        return picker_open(agent, text)

    screen = picker_screen(entry, run)
    if agent == 'codex':
        # Each Escape rests on the measured read just before it. A panel that does not verify gets no key, and the
        # error that stopped the caller stays the one the user sees.
        parents = {'advanced': 'effort', 'effort': 'models'}
        kind = codex_kind(screen)
        while kind in parents:
            press(entry, 'Escape', run=run)
            screen = wait_screen(entry, lambda text: codex_kind(text) != kind, run, sleep, REDRAW_TIMEOUT, stable=True)
            kind = parents[kind]
            if screen is None or codex_kind(screen) != kind:
                return
        if kind != 'models':
            return
    elif not still_open(screen):
        return
    press(entry, 'Escape', run=run)
    closed = wait_screen(entry, lambda text: not still_open(text), run, sleep, REDRAW_TIMEOUT, stable=True)
    if closed is None and agent == 'antigravity':
        raise PickerError('Could not verify that the Antigravity model picker closed. Check the terminal view.')


def idle_for_model(entry, run, sleep):
    from terminal_input import live_status, verify
    verify(entry, run)
    close(entry, run, sleep)  # a picker left open by an earlier attempt would look like an unsent draft
    state = live_status(entry, run)['state']
    if state != 'Idle':
        raise PickerError('The agent is %s. Change the model when it is idle.' % ('working' if state == 'Working' else 'waiting for you'))


def codex_empty_box(entry, run):
    """Check that the Codex input box is verified and empty, and return whether the tab is in Plan mode, from the footer
    under that box. The capture that authorizes /model also decides that the composer is empty (B1323 review r3 #3).
    Each write rests on a capture with its measured pane width, framed or not (review r2 #5)."""
    from terminal_input import (CODEX_PLAN_MODE, DraftError, _captured_draft, codex_verified_capture,
                                codex_without_context, draft_present)
    styled, lines, start, width = codex_verified_capture(entry, run)
    if start is None or not codex_measured(lines, width):
        raise PickerError('Could not verify the Codex input box. Check the terminal view.')
    if draft_present(_captured_draft(entry, run, styled, read_only=False, verified_box=True, pane_width=width)):
        raise DraftError('There is an unsent draft in the agent input. Clear it, then send again.')
    return any(CODEX_PLAN_MODE.search(codex_without_context(line.rstrip())) for line in lines[start + 1:])


def open_picker(entry, run=subprocess.run, sleep=time.sleep):
    """Open the model picker. A Codex tab in Plan mode is marked in entry['codex_plan_mode']."""
    from terminal_input import (PROMPT_MARKERS, antigravity_command_screen_ready, codex_frame_state, codex_input_box,
                                codex_verified_capture, empty_prompt)
    idle_for_model(entry, run, sleep)
    empty_prompt(entry, run)
    agent = entry['agent']
    markers = PROMPT_MARKERS[agent]
    if agent == 'codex':
        entry['codex_plan_mode'] = codex_empty_box(entry, run)

    def command_ready(text, width=None):
        lines = text.splitlines()
        if agent == 'antigravity':
            return (not picker_open(agent, text)
                    and antigravity_command_screen_ready(lines, '/model', allow_narrow_legend=True))
        start = next((index for index in range(len(lines) - 1, -1, -1) if lines[index].startswith(markers)), None)
        if start is None or lines[start][1:].strip() != '/model' or picker_open(agent, text):
            return False
        if agent != 'codex':
            return True
        # In a frame, the closing rule must follow /model: any row between them is more draft (B1323 review r3 #3).
        frame = codex_frame_state(lines, start, width)
        return (frame is not None and (not frame or frame[1] == start + 1)
                and codex_input_box(lines, start, start + 1, slash_menu=True, width=width))

    def codex_command_measured():
        # Enter rests on one fresh capture with its own measured pane width, framed or not (B1323, review r2 #5).
        _, lines, _, width = codex_verified_capture(entry, run)
        return codex_measured(lines, width) and command_ready('\n'.join(lines), width)

    press(entry, '-l', '/model', run=run)
    detail = _agy_screen_detail(entry)
    if (wait_screen(entry, command_ready, run, sleep, REDRAW_TIMEOUT, stable=True) is None
            or agent == 'codex' and not codex_command_measured()):
        raise PickerError('Could not verify /model in the input box. Check the terminal view.' + detail)
    press(entry, 'Enter', run=run)  # exactly one Enter: a second would choose an item
    if wait_screen(entry, lambda text: picker_open(agent, text), run, sleep, COMMAND_TIMEOUT, stable=True) is not None:
        return
    close(entry, run, sleep)
    raise PickerError('The model picker did not open. Check the terminal view.' + detail)


# ---- Claude: a list taller than the pane, with wrap-around ---------------------------------------------------------

MORE = detection_rules.pattern('claude', 'MODEL_MORE', groups=1)
MORE_ABOVE = detection_rules.pattern('claude', 'MODEL_MORE_ABOVE', groups=1)
MORE_BELOW = detection_rules.pattern('claude', 'MODEL_MORE_BELOW', groups=1)
CLAUDE_LIST_CHANGED = 'The Claude model list or selection changed unexpectedly. Check the terminal view.'
CHECKED_CLAUDE_PICKER = '2.1.337'


def claude_picker_error(entry, message=CLAUDE_LIST_CHANGED, *, checked=CHECKED_CLAUDE_PICKER):
    from terminal_input import _agent_version

    version = _agent_version(entry)
    if version:
        return PickerError(f'{message} Claude Code {version} may have changed the model picker.')
    return PickerError(f'{message} A newer Claude Code version may have changed the model picker. '
                       f'Tether checked version {checked}.')


class WindowChanged(ValueError):
    """The visible window of the Claude model list does not match the known layout."""


def claude_window_valid(text):
    """Every key the picker sends needs a window that claude_view() can read: a clipped scroll hint, a gap or a
    misplaced row means no open picker. Other claude_view() refusals, such as cut model names, still let close()
    cancel the picker (B919 review 2)."""
    try:
        claude_window_counts(region(text, 'Select model') or text.splitlines())
    except WindowChanged:
        return False
    return True


def claude_window(entry, lines):
    try:
        return claude_window_counts(lines)
    except WindowChanged:
        raise claude_picker_error(entry) from None


def claude_window_counts(lines):
    """Read row counts from one window. The last row can be a model or More models."""
    layout = []
    for index, line in enumerate(lines):
        if match := MORE_ABOVE.fullmatch(line):
            layout.append(('above', int(match[1])))
        elif match := MORE_BELOW.fullmatch(line):
            layout.append(('below', int(match[1])))
        elif line.lstrip().startswith(('↑', '↓')):
            if (found := claude_footer(lines)) and found[0] == index and found[1].startswith(CLAUDE_NAVIGATE_HINT):
                break  # the footer ends the list
            raise WindowChanged  # a clipped or unknown scroll hint must not fall back to the legacy reading
        elif match := NUMBERED.match(line):
            layout.append(('row', int(match['number'])))
        elif more_row(line):
            layout.append(('more', 0))
    if not any(kind in ('above', 'below') for kind, _ in layout):
        return None

    if any(kind in ('above', 'below') and count < 1 for kind, count in layout):
        raise WindowChanged
    up = layout.pop(0)[1] if layout[0][0] == 'above' else 0
    down = layout.pop()[1] if layout and layout[-1][0] == 'below' else 0
    total = up + len(layout) + down
    more_shown = bool(layout and layout[-1][0] == 'more')
    numbered = layout[:-1] if more_shown else layout
    # Check the first position, then reject gaps, duplicate rows and misplaced hints.
    if (not layout or numbered != [('row', pos) for pos in range(up + 1, up + len(numbered) + 1)]
            or (more_shown and (down or total < 2))):
        raise WindowChanged
    model_count = total - int(more_shown) if down == 0 else None
    return total, model_count


def claude_view(entry, run, on_screen=None):
    """Read the visible window, or use scrollback for legacy pickers."""
    if on_screen is None:
        on_screen = visible(entry, run)
    if not picker_open('claude', on_screen):
        raise claude_picker_error(entry, 'The model picker disappeared. Check the terminal view.')
    visible_lines = region(on_screen, 'Select model') or on_screen.splitlines()
    shown = claude_rows(visible_lines)
    window = claude_window(entry, visible_lines)
    if window is not None:
        total, model_count = window
        rows = {row['id']: row for row in shown if row['id'] != CLAUDE_MORE_ID}
    else:
        lines = region(capture(entry, run), 'Select model')
        rows = {row['id']: row for row in claude_rows(lines)}
        rows.update((row['id'], row) for row in shown)
        has_more = rows.pop(CLAUDE_MORE_ID, None) is not None
        if not lines or not rows:
            raise claude_picker_error(entry, 'Could not read the model list. Use the terminal view.')
        hidden = [int(match[1]) for line in visible_lines if (match := MORE.search(line))]
        last_shown_model = max((int(row['id']) for row in shown if row['id'] != CLAUDE_MORE_ID), default=0)
        model_count = max(max(map(int, rows)), last_shown_model + (hidden[-1] if hidden else 0))
        total = model_count + has_more
    if any(row['label'].endswith('…') for row in rows.values()):
        raise PickerError(NARROW_MODELS)
    selected = selected_row(shown)
    if not shown or (selected is None and any(row['selected'] for row in shown)):
        raise claude_picker_error(entry, 'Could not read the model list. Use the terminal view.')
    if total > MAX_ROWS:
        raise claude_picker_error(entry, 'The Claude model picker shows more than %d rows. Use the terminal view.' % MAX_ROWS)
    marked = None
    if selected:
        marked = total if selected['id'] == CLAUDE_MORE_ID else int(selected['id'])
    effort = None if selected and selected['id'] == CLAUDE_MORE_ID else claude_effort('\n'.join(visible_lines))
    return {'rows': rows, 'marked': marked, 'effort': effort, 'model_count': model_count, 'total': total}


class Cursor:
    """Track the expected selection and check it against the visible marker."""

    def __init__(self, entry, run, sleep, rows, current, total, model_count):
        self.entry, self.run, self.sleep = entry, run, sleep
        self.rows, self.at, self.total = rows, current, total
        self.model_count = model_count

    def look(self, on_screen=None):
        view = claude_view(self.entry, self.run, on_screen)
        model_count = view['model_count']
        if ((view['total'], view['marked']) != (self.total, self.at)
                or (model_count is not None and self.model_count not in (None, model_count))):
            raise claude_picker_error(self.entry)
        if model_count is not None:
            self.model_count = model_count
        for identifier, row in view['rows'].items():
            self.rows[identifier] = {key: row[key] for key in ('id', 'label', 'current', 'detail')}
        return view

    def step(self, direction):
        def read(text):
            # Check the whole window on every frame, including the one that authorizes the key.
            try:
                view = claude_view(self.entry, self.run, text)
            except PickerError:
                return None
            known = view['model_count'] is None or self.model_count in (None, view['model_count'])
            return (live_row_id('claude', text), view['total']) if known else None
        # A frame that marks the last position also tells us which kind of row it is.
        expected = (CLAUDE_MORE_ID if self.at == self.total and self.model_count == self.total - 1 else str(self.at), self.total)
        try:
            screen = redraw(self.entry, direction, self.run, self.sleep, read, expected)
        except PickerError as error:
            raise claude_picker_error(self.entry, str(error)) from error
        self.at = self.at % self.total + 1 if direction == 'Down' else (self.at - 2) % self.total + 1
        return self.look(screen)

    def go(self, target):
        try:
            target = int(target)
        except (TypeError, ValueError):
            raise PickerError('That choice is not in the list any more.') from None
        if not 1 <= target <= self.total:
            raise PickerError('That choice is not in the list any more.')
        for _ in range(MAX_ROWS):
            # A hidden last position can only be accepted after it is seen as a numbered row.
            if self.model_count is not None and target > self.model_count:
                raise PickerError('That choice is not in the list any more.')
            if self.at == target:
                return
            down = (target - self.at) % self.total
            self.step('Down' if down <= self.total - down else 'Up')
        raise claude_picker_error(self.entry, 'Could not reach that choice.')


def claude_start(entry, run, sleep):
    view = claude_view(entry, run)
    rows = {identifier: {key: row[key] for key in ('id', 'label', 'current', 'detail')} for identifier, row in view['rows'].items()}
    current = view['marked']
    if current is None:
        raise claude_picker_error(entry, 'Could not see which model is selected. Widen the pane, then try again.')
    return Cursor(entry, run, sleep, rows, current, view['total'], view['model_count']), view


def normalized_label(label):
    return ' '.join(label.casefold().split())


def codex_effort_id(label):
    return codex_efforts.wire(label)


def known_efforts(rows):
    """The levels Tether can set. A level that a newer Codex added is left out, never guessed (B1337)."""
    return [codex_effort_id(row['label']) for row in rows if codex_efforts.known(row['label'])]


def check_current_model(row, active):
    if active and not row['current']:
        raise PickerError('The active model changed. Refresh the list, then try again.')


def check_model(row, label, active):
    check_current_model(row, active)
    if label is not None and normalized_label(row['label']) != normalized_label(label):
        raise PickerError('The model list changed. Refresh the list, then try again.')


class ModelNotShown(PickerError):
    """The picker shows no single row with this name. No key that chooses was pressed."""


def claude_names(row, label, active):
    """Whether this picker row is the model that Claude's own list calls `label`. "Default (recommended)" names its model
    only in the second column: it counts for an effort change on the current row, never for a switch."""
    names = {row['label'], claude_model_name(row)}
    if active:
        names.add(row['detail'].split(' · ')[0])
    return normalized_label(label) in map(normalized_label, names)


def claude_apply(entry, model, effort, run, sleep, *, label=None, active=False):
    """Take the one row that names `label`. The list on the page does not come from this picker, so `model` is no position."""
    cursor, _ = claude_start(entry, run, sleep)

    def matches():
        return [row['id'] for row in cursor.rows.values() if (row['current'] or not active) and claude_names(row, label, active)]

    for _ in range(cursor.total - 1):  # at most one lap, to show the hidden rows
        if matches() or active and any(row['current'] for row in cursor.rows.values()):
            break
        cursor.step('Down')
    if len(matches()) != 1:
        if active:
            raise PickerError('The active model changed. Refresh the list, then try again.')
        shown = ', '.join(row['label'] for row in cursor.rows.values())
        raise ModelNotShown(f'Claude shows no single "{label}". It shows: {shown}.')
    cursor.go(matches()[0])
    row = cursor.rows[str(cursor.at)]
    view = cursor.look()
    live = view['rows'][row['id']]
    check_current_model(live, active)
    if live['label'] != row['label'] or not claude_names(live, label, active):
        raise claude_picker_error(entry)
    level = view['effort']
    if effort:
        if not level:
            raise PickerError('This model has no effort setting.')
        level = set_effort(entry, effort, level, run, sleep, model_row=row)
        cursor.look()
    return {'moved': True, 'id': row['id'], 'selected': row['label'], 'effort': level}


def codex_model_list(entry, run, sleep, screen):
    """Every model in the Codex list, and the screen after the walk (B1329).

    Codex shows at most 8 rows (MAX_POPUP_ROWS) and marks hidden rows with ↑ and ↓. The cursor walks up past the first
    row and down past the last until no mark is left; each press is checked by move_to. Rows from every window are
    merged by number, and the list must be numbered 1 to N with at most one current model.
    """
    seen = {}

    def look(screen):
        if not screen or screen['kind'] != 'models' or screen.get('marks') is None:
            raise PickerError('Could not read the model list. Use the terminal view.')
        ids = [int(row['id']) for row in screen['rows'] if row['id'].isdigit()]
        # ↑ shows exactly when rows are hidden above. Nothing on screen counts the rows hidden below.
        if not ids or ids != list(range(ids[0], ids[0] + len(ids))) or ('↑' in screen['marks']) != (ids[0] > 1):
            raise PickerError('The model list is not numbered in order. Use the terminal view.')
        for row in screen['rows']:
            if seen.setdefault(row['id'], row)['label'] != row['label']:
                raise PickerError('The model list changed while Tether read it. Try again.')
        return ids

    ids = look(screen)
    for mark, step in (('↑', -1), ('↓', 1)):
        while mark in screen['marks']:
            edge = min(ids) if step < 0 else max(ids)
            screen = move_to(entry, str(edge + step), run, sleep, screen)
            ids = look(screen)
    numbers = sorted(int(key) for key in seen)
    rows = [seen[str(number)] for number in numbers]
    if numbers != list(range(1, len(numbers) + 1)) or sum(row['current'] for row in rows) > 1:
        raise PickerError('Could not read the whole model list. Use the terminal view.')
    return rows, screen


def reads_terminal(entry):
    """Whether only the /model picker in the terminal can list the models. Reading it presses keys, so it needs an idle tab."""
    if entry.get('agent_channel') == 'acp' or entry['agent'] == 'claude':
        return False
    return entry['agent'] != 'codex' or not installed_codex(entry)


def listed_options(entry, model=None, effort=None, folder=None, refresh=False):
    """The models and effort levels as the agent itself lists them, without the terminal.
    model, effort: what the tab uses now, or None when not known. folder: where it works."""
    if entry.get('agent_channel') == 'acp':
        import agy_acp
        try:
            return agy_acp.model_options(entry)
        except agy_acp.HostStale:
            raise
        except agy_acp.HostError as exc:
            raise PickerError(str(exc)) from exc
    if entry['agent'] == 'claude':
        found = claude_probe.commands(folder, 20, refresh=refresh, version=entry.get('agent_version'))
        models = [{'id': row['id'], 'label': row['label'], 'efforts': row['efforts']} for row in (found or {}).get('models') or []
                  if not row['more'] or row['id'] == model]
        if not models:
            raise PickerError('Claude Code did not send its model list. Try again.')
    else:
        import codex_level
        rows = codex_level.models()
        if not rows:
            raise PickerError('Tether could not read the Codex model list. Try again.')
        # The id is the position in /model. Max and Ultra are left out where apply() refuses them (B1345).
        typed = codex_typed(entry)
        models = [{'id': str(at), 'label': codex_drawn_name(entry, row['name']), 'slug': row['slug'],
                   'efforts': [level for level in row['efforts'] if codex_efforts.known(level)
                               and (typed or level not in codex_efforts.ADVANCED)]}
                  for at, row in enumerate(rows, 1)]
    for row in models:
        row['current'] = row.pop('slug', row['id']) == model
        row['effort'] = bool(row['efforts'])
    current = next((row for row in models if row['current']), None)
    return {'agent': entry['agent'], 'models': models, 'efforts': current['efforts'] if current else [], 'current_effort': effort or None}


def options(entry, run=subprocess.run, sleep=time.sleep):
    """Open the picker, read the models and effort levels, close it again without choosing anything."""
    if entry['agent'] == 'codex':
        entry = with_codex_catalog(entry)
    open_picker(entry, run, sleep)
    try:
        screen = snapshot(entry, run)
        if not screen or screen['kind'] != 'models' or not screen['rows']:
            raise PickerError('Could not read the model list. Use the terminal view.' + _agy_screen_detail(entry))
        rows = screen['rows']
        if entry['agent'] == 'codex':
            rows, screen = codex_model_list(entry, run, sleep, screen)
        models = [{'id': row['id'], 'label': row['label'], 'current': row['current']} for row in rows]
        if entry['agent'] == 'antigravity':
            for model in models:
                # "GPT-OSS 120B (Medium)" and Orchestrator have no effort slider.
                model['effort'] = model['label'] != AGY_ORCHESTRATOR and not LEVEL_IN_NAME.search(model['label'])
        efforts, current_effort = [], None
        if entry['agent'] == 'codex':
            current = next((row for row in rows if row['current']), None)
            if current:
                model_label, second = codex_effort_step(entry, current['id'], run, sleep, screen,
                                                       label=current['label'], active=True)
                efforts = known_efforts(second['rows'])
                current_effort = next((codex_effort_id(row['label']) for row in second['rows'] if row['current']), None)
                if more := next((row for row in second['cursor_rows'] if row['label'] == CODEX_MORE), None):
                    advanced = codex_advanced_step(entry, second, more, model_label, run, sleep)
                    efforts += known_efforts(advanced['rows'])
                    if more['current']:
                        current_effort = next((codex_effort_id(row['label']) for row in advanced['rows'] if row['current']), None)
        else:
            current_effort = screen['effort']
            efforts = probe_levels(entry, current_effort, run, sleep, model_row=selected_row(screen['rows']))
            if not efforts and entry['agent'] == 'antigravity':  # the current model has no slider: read the levels from one that has
                capable = next((model for model in models if model.get('effort')), None)
                if capable:
                    landed = move_to(entry, capable['id'], run, sleep, screen)
                    efforts = probe_levels(entry, landed['effort'], run, sleep, model_row=selected_row(landed['rows']))
        return {'agent': entry['agent'], 'models': models, 'efforts': efforts, 'current_effort': current_effort}
    finally:
        close(entry, run, sleep)


def codex_effort_step(entry, model, run, sleep, screen, *, label=None, active=False):
    landed = move_to(entry, model, run, sleep, screen)
    model_label = selected_row(landed['rows'])['label']

    def read(text):
        panel = codex_panel(text)
        if not panel:
            return None
        kind, rows, _ = panel
        row = selected_row(rows)
        if row is None:
            return None
        if kind == 'models' and row['id'] == model:
            check_model(row, label, active)
        return kind, row['id'], row['label']

    def allowed(panel):
        # Enter on a model row leads only to the reasoning levels of that model.
        return panel[0] == 'models' or panel[0] == 'effort' and panel[2] == model_label

    frame = redraw(entry, 'Enter', run, sleep, read, ('models', model, model_label), signature=landed['signature'],
                   allowed=allowed)
    second = snapshot(entry, run, frame)
    if not second or second['kind'] != 'effort':
        raise PickerError('The reasoning-level step did not appear.')
    if second['model'] != model_label:
        raise PickerError('The selected model changed before the reasoning-level step. Choose again.')
    return model_label, second


def codex_advanced_step(entry, screen, more, model_label, run, sleep):
    """Advanced Reasoning names no model. It is bound to model_label by the path to it: the effort panel of that model,
    checked whole before Enter, then only that panel or Advanced Reasoning after it (review r1 #3). The receipt
    names the model again after s."""
    landed = move_to(entry, more['id'], run, sleep, screen)

    def read(text):
        panel = codex_panel(text)
        if not panel:
            return None
        kind, rows, _ = panel
        row = selected_row(rows)
        return kind, row['id'], row['label']

    def allowed(panel):
        return panel[0] == 'advanced' or panel[0] == 'effort' and panel[2] == model_label

    # Only More reasoning has the select hint on the effort screen.
    frame = redraw(entry, 'Enter', run, sleep, read, ('effort', more['id'], CODEX_MORE),
                   signature=landed['signature'], allowed=allowed)
    advanced = snapshot(entry, run, frame)
    if not advanced or advanced['kind'] != 'advanced':
        raise PickerError('The Advanced Reasoning step did not appear.')
    return advanced


def codex_advanced_refusal(entry, effort=None, label=None, *, keep=False):
    """Max and Ultra sit on the Advanced Reasoning step, which names no model, so Tether never picks them there (review
    r2 #1). It types /model <slug> --reasoning=<level> instead, on a tab where codex_typed() holds (B1345). Elsewhere
    this refusal names that command when the Codex version takes it, with the slug from the installed catalog; with no
    match the command keeps a placeholder."""
    level = codex_effort_id(effort) if effort else None
    row = codex_catalog_row(label) if label else None
    command = f'/model {row["slug"] if row else "<model>"} --reasoning={level or "<max or ultra>"}'
    what = codex_efforts.LABELS[level] if level else 'Max or Ultra'
    version = codex_version(entry)
    typed = codex_takes_typed(version)
    start = (f'This change keeps {what} reasoning, and Tether cannot set it here' if keep
             else f'Tether cannot set {what} reasoning here')
    where = f'Codex {version}' if version else 'this Codex version'
    # Tether types the command only where it checked its arguments and receipt in the Codex source (0.177.3 on). A tab
    # of another Codex, or with its own profile, may list other models than the installed catalog, so Tether cannot
    # tell which slug the tab's model has. On a tab where Tether types it, only the terminal's own step is refused.
    if codex_typed(entry):
        why = 'its Advanced Reasoning step does not name the model'
        how = f"choose it in Tether's model menu, or type {command} in the terminal view"
    elif typed:
        why = 'this tab may list other models than the installed Codex, so Tether cannot check the model name'
        how = f'in the terminal view, type {command}, or run /model and choose it there'
    else:
        why = 'its Advanced Reasoning step does not name the model, and Tether types the level only from Codex 0.177.3'
        how = 'in the terminal view, run /model and choose it there'
    choose = 'Choose a level up to Extra high, or set it yourself' if keep else 'To set it yourself'
    return PickerError(f'{start}: in {where}, {why} (B1345). {choose}: {how}.')


def codex_takes_typed(version):
    """Whether Tether types /model <slug> --reasoning=<level> for this Codex. Older versions take a typed /model too,
    but the arguments and the receipt were checked in the source of rust-v0.177.3 and rust-v0.180.0 only
    (tui/src/chatwidget/model_command.rs, app/model_defaults.rs)."""
    known = re.fullmatch(r'(\d+)\.(\d+)\.(\d+)', version or '')
    return bool(known) and tuple(map(int, known.groups())) >= (0, 177, 3)


def codex_typed(entry):
    """Whether Tether sets this tab's model by typing /model instead of driving the picker (B1345). The command names the
    model by its slug, which only the installed Codex's catalog gives, so the tab must use that catalog."""
    return (entry['agent'] == 'codex' and entry.get('agent_channel') != 'acp' and installed_codex(entry)
            and codex_takes_typed(codex_version(entry)))


def codex_catalog_row(label, model=None):
    """The one place that maps a model name as /model draws it to the installed catalog's row, and so to its slug
    (B1671): "GPT-6.2 Sol" (0.180.0) and "GPT-6.2-Sol" are both gpt-6.2-sol. model: the row's position in /model, which
    must agree. None when no row, or more than one, has that name."""
    import codex_level
    rows = [(str(at), row) for at, row in enumerate(codex_level.models(), 1)
            if label in choice_state.codex_drawn_names(row['name'])]
    rows = [row for at, row in rows if model is None or at == model]
    return rows[0] if len(rows) == 1 else None


def with_codex_catalog(entry):
    """The entry with what Codex's catalog says about the /model list, read once. The names number the rows from 10 on:
    each one is checked against the screen, so a tab whose catalog differs is refused, not misread."""
    names = []
    total = codex_model_total(entry, names)
    return {**entry, 'codex_model_total': total, 'codex_model_names': names}


def installed_codex(entry):
    """Whether the catalog of the installed Codex is also the tab's: a profile tab reads another CODEX_HOME, and a tab of
    another Codex version may list other models (B1350)."""
    import codex_models
    if entry.get('codex_profile'):
        return False
    version = codex_version(entry)
    return bool(version) and version == codex_models.installed_version()


def codex_drawn_name(entry, name):
    """The name as this Codex draws it in /model, where codex_apply looks for it: from 0.180.0 "GPT-6.1-Sol" is "GPT-6.1 Sol"."""
    if claude_probe.older(codex_version(entry), '0.180.0'):
        return name
    return next(iter(choice_state.codex_drawn_names(name) - {name}), name)


def codex_model_total(entry, names=None):
    """How many models /model lists, from the installed Codex's own catalog, not from the screen (review r2 #3).
    None when the catalog may not be the tab's. names receives, from the same read, what Codex may draw for each model."""
    import codex_level
    if not installed_codex(entry):
        return None
    models = codex_level.models()
    if not models:
        raise PickerError('Tether could not read the Codex model list. Try again.')
    if names is not None:
        names.extend(choice_state.codex_drawn_names(model['name']) for model in models)
    return len(models)


def codex_apply(entry, model, effort, run, sleep, *, label=None, active=False):
    screen = snapshot(entry, run)
    if not screen or screen['kind'] != 'models':
        raise PickerError('Could not read the model list. Use the terminal view.')
    model_label, second = codex_effort_step(entry, model, run, sleep, screen, label=label, active=active)
    level = codex_effort_id(effort) if effort else None
    landed = second
    more = next((row for row in second['cursor_rows'] if row['label'] == CODEX_MORE), None)
    if not effort and more and more['selected']:
        # Codex opens the panel on the current level. On More reasoning, that level is Max or Ultra, which only the
        # Advanced Reasoning step can confirm (review r2 #1).
        raise codex_advanced_refusal(entry, label=model_label, keep=True)
    if effort:
        wanted = next((row for row in landed['rows'] if codex_effort_id(row['label']) == level), None)
        if not wanted:
            raise PickerError('This model does not offer "%s" effort.' % effort)
        landed = move_to(entry, wanted['id'], run, sleep, landed)
    row = selected_row(landed['rows'])
    if row is None:
        raise PickerError('Could not see which effort is selected.')
    if effort and codex_effort_id(row['label']) != level:
        raise PickerError('The effort changed before confirmation. Choose again.')
    return {'moved': True, 'id': row['id'], 'selected': row['label'], 'model_label': model_label, 'kind': landed['kind'],
            'signature': landed['signature']}


def check_antigravity_plan(screen, row):
    note = screen['lock_note']
    if note is None:
        return
    detail = ''
    if not screen['lock_note_clipped'] and note.endswith(('.', '!', '?')) and not note.endswith('...'):
        note = note.removesuffix(AGY_PLAN_EXCLUSION)
        detail = f' (Antigravity: {note})'
    raise PickerError(f'{row["label"]} is not in your plan{detail}. Choose another model.')


def antigravity_apply(entry, model, effort, run, sleep, *, label=None, active=False):
    landed = move_to(entry, model, run, sleep)
    row = selected_row(landed['rows'])
    check_model(row, label, active)
    check_antigravity_plan(landed, row)
    level = landed['effort']
    if effort:
        if row['label'] == AGY_ORCHESTRATOR:
            raise PickerError('Orchestrator sets effort for its planner and executor. Change it in the terminal view.')
        if not level:
            raise PickerError('This model has no effort setting.')
        level = set_effort(entry, effort, level, run, sleep, model_row=row)
        landed = snapshot(entry, run)
        if not landed or not any(row['id'] == model and row['selected'] for row in landed['rows']):
            raise PickerError('The selected model changed while setting its effort.')
        check_antigravity_plan(landed, row)
    return {'moved': True, 'id': row['id'], 'selected': row['label'], 'effort': level}


CONFIRMATION = detection_rules.pattern('common', 'MODEL_CONFIRMATION')
CONFIRMED_MODEL = re.compile(r'(?:set model to|model (?:set|changed) to|changed model to|kept model as)\s+(\S.*)', re.I)
FAILED_CONFIRMATION = re.compile(r'^(?:could not|failed|error)\b', re.I)
CLAUDE_RECEIPT_SCOPE = re.compile(r' (?:for this session only|and saved as your default(?: for new sessions)?)$')
CLAUDE_SWITCH_BODY = re.compile(
    r'Your next response will be slower and use more tokens '
    r'This conversation is cached for the current model\. Switching to (\S.*?) means the full history gets re-read\.'
)
CLAUDE_SWITCH_NOTE = 'Claude re-reads the whole conversation on the next reply.'
CODEX_RECEIPT_SCOPE = re.compile(r' (?:for this session only|and saved as your default)$')
RECEIPT_LEVELS = '|'.join(ORDER)
RECEIPT_EFFORT = {
    'claude': re.compile(r' with (extra high|[a-z]+) effort$'),
    'codex': re.compile(r' (' + codex_efforts.PATTERN + r')$'),
    'antigravity': re.compile(r' \((' + RECEIPT_LEVELS + r')\)$'),
}


APPLY = {'claude': claude_apply, 'codex': codex_apply, 'antigravity': antigravity_apply}


def confirmation_lines(screen):
    lines = screen.splitlines()
    messages = []
    for index, line in enumerate(lines):
        message = line.lstrip('⎿•● ').strip()
        if not (CONFIRMATION.search(message) or FAILED_CONFIRMATION.match(message)):
            continue
        if line.lstrip().startswith(('⎿', '•', '●')):
            # Exact alignment separates wrapped text from right-aligned notices.
            # Codex history can also wrap at column zero.
            indent = ' ' * line.index(message)
            codex_history = line.startswith('• ')
            for continuation in lines[index + 1:index + 4]:
                text = continuation.strip()
                if not text or text.startswith(('⎿', '•', '●', '❯', '›', '»', '>', '─')):
                    break
                aligned = continuation.startswith(indent) and continuation[len(indent)] != ' '
                codex_wrap = codex_history and not continuation[0].isspace()
                if not (aligned or codex_wrap):
                    break
                message += ' ' + text
        messages.append(message)
    return messages


def confirmation_matches(agent, message, expected, *, effort=None):
    match = CONFIRMED_MODEL.fullmatch(message)
    if not match:
        return False
    label = normalized_label(match[1]).removesuffix('.')
    expected = normalized_label(expected)
    wanted = codex_effort_id(effort) if effort else None
    if agent == 'codex':
        label = CODEX_RECEIPT_SCOPE.sub('', label)
        # The /model list shows "GPT-6.1 Terra" (every GPT name from 0.180.0), the receipt its slug "gpt-6.1-terra" (B1668).
        # Only the expected name is folded: "gpt-6.2-codex max" is a model and an effort, not "GPT-6.2 Codex Max".
        if label.startswith(slug := expected.replace(' ', '-')):
            expected = slug
    if agent == 'antigravity' and not wanted and expected.lower() == AGY_ORCHESTRATOR.lower() and AGY_ORCHESTRATOR_RECEIPT.fullmatch(label):
        return True
    if label == expected:
        # A Codex Advanced Reasoning choice needs an effort in the receipt.
        return agent != 'codex' or wanted not in codex_efforts.ADVANCED
    suffix = RECEIPT_EFFORT[agent].search(label)
    if suffix:
        label = label[:suffix.start()]
    if agent == 'claude':
        label = CLAUDE_RECEIPT_SCOPE.sub('', label)
        if expected == 'default (recommended)' and label.endswith(' (default)'):
            label = expected
    if label != expected:
        return False
    if suffix and wanted:
        return codex_effort_id(suffix[1]) == wanted
    return True


def codex_effort_model(text):
    panel = codex_panel(text)
    return panel[2] if panel and panel[0] == 'effort' else None


def recent(text, count=16):
    """Count text rows so a receipt above a blank area still qualifies. Keep blank rows as wrap boundaries."""
    lines = text.splitlines()
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].strip():
            count -= 1
            if count == 0:
                return '\n'.join(lines[index:])
    return text


def claude_switch_model(screen):
    menu = choice_state.claude_confirm_menu(screen)
    if not menu or menu['title'] != 'Switch model?' or not (body := CLAUDE_SWITCH_BODY.fullmatch(menu['body'])):
        return None
    model = body[1]
    if [(row['text'], row['selected']) for row in menu['options']] == [(f'Yes, switch to {model}', True),
                                                                       ('No, go back', False)]:
        return model
    return None


def switch_matches(switch_model, model_label):
    """Whether Claude's "Switch model?" dialog names the row Mak picked. Claude names the Default row's model with
    "(default)" ("Switch to Opus 5.5 (default)", 2.1.336), as its receipt does (see confirmation_matches)."""
    named, picked = normalized_label(switch_model), normalized_label(model_label)
    return named == picked or (picked == 'default (recommended)' and named.endswith(' (default)'))


CLAUDE_COMMAND_OUTPUT = re.compile(r'<local-command-stdout>((?:(?!</?local-command-stdout>).)*)</local-command-stdout>', re.S)


def claude_transcript_mark(entry):
    """Where the Claude transcript ends now, and when. Take it just before the key that confirms the switch. Claude
    appends each /model result there as a record of its own (checked on 2.1.336), so a new record is the receipt. The
    screen cannot tell: when the picker closes, Claude redraws old receipts from under it before the new one (B891)."""
    path = entry.get('transcript')
    if not path:
        return None
    try:
        # Claude stamps records in whole milliseconds, so round down: a record from after the key is never earlier.
        return {'path': path, 'offset': os.path.getsize(path), 'at': int(time.time() * 1000) / 1000}
    except OSError:
        return None


def claude_receipt_output(record, name='model'):
    """The output of the /model (or another) command in a receipt record, in one of the two shapes Claude 2.1.336 writes, or
    None: a user record whose content is exactly one command output ("Set model to ..."), or a system local_command record
    of that command ("Kept model as ...")."""
    if record.get('type') == 'user' and 'subtype' not in record:
        message = record.get('message')
        content = message.get('content') if isinstance(message, dict) and message.get('role') == 'user' else None
    elif record.get('type') == 'system' and record.get('subtype') == 'local_command':
        command = record.get('commandRun')
        content = record.get('content') if isinstance(command, dict) and command.get('command') == name else None
    else:
        return None
    match = CLAUDE_COMMAND_OUTPUT.fullmatch(content) if isinstance(content, str) else None
    return ' '.join(re.sub(r'\x1b\[[0-9;]*m', '', match[1]).replace('`', '').split()) if match else None


def claude_transcript_receipt(mark):
    """The first /model receipt that Claude wrote to the transcript after the mark, or None."""
    try:
        with open(mark['path'], 'rb') as stream:
            stream.seek(mark['offset'])
            data = stream.read()
    except OSError:
        return None
    for raw in data.split(b'\n')[:-1]:  # the last piece is still being written
        try:
            record = json.loads(raw)
            at = datetime.fromisoformat(record['timestamp'].replace('Z', '+00:00')).timestamp()
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
        if at < mark['at']:
            continue  # written late, from before the key: such as the "Kept model" of the last picker close
        line = claude_receipt_output(record)
        if line and CONFIRMED_MODEL.fullmatch(line):
            return line
    return None


def confirm_choice(entry, expected, effort, run, sleep, *, active=False):
    agent = entry['agent']
    before = picker_screen(entry, run)
    if not picker_open(agent, before):
        note = codex_version_note(entry) if agent == 'codex' else _agy_screen_detail(entry)
        raise PickerError('The model picker disappeared or could not be verified. Check the terminal view.' + note)
    kind = expected.get('kind', 'effort') if agent == 'codex' else 'models'
    if agent == 'codex' and (kind == 'advanced' or codex_kind(before) == 'advanced'):
        raise codex_advanced_refusal(entry, label=expected.get('model_label'))
    antigravity = parse_antigravity(before) if agent == 'antigravity' else None
    row = selected_row(antigravity['rows'] if antigravity else live_rows(agent, before, kind))
    if not row or (row['id'], row['label']) != (expected['id'], expected['selected']):
        raise PickerError('The picker selection changed before confirmation. Choose again.')
    if antigravity:
        check_antigravity_plan(antigravity, row)
    model_label = claude_model_name(row) if agent == 'claude' else expected.get('model_label', expected['selected'])
    if kind == 'effort' and (row['label'] == CODEX_MORE or codex_effort_model(before) != model_label):
        raise PickerError('The selected model changed before confirmation. Choose again.')
    # The whole visible panel (rows, numbers, labels, marks, cursor) must be the one the last key landed on.
    if agent == 'codex' and codex_signature(codex_panel(before)) != expected['signature']:
        raise PickerError('The picker selection changed before confirmation. Choose again.')
    if agent == 'codex':
        # s sets the level under the cursor, so that level is the one to confirm, whatever was asked (review r1 #4, #7).
        if not codex_efforts.known(row['label']):
            raise PickerError(f'Tether does not know the "{row["label"]}" effort. Choose it in the terminal view.'
                              + codex_version_note(entry))
        effort = codex_effort_id(row['label'])
    if agent != 'codex':
        check_current_model(row, active)
    if effort and agent != 'codex' and picker_effort(agent, before) != expected['effort']:
        raise PickerError('The effort changed before confirmation. Choose again.')
    previous = Counter(confirmation_lines(before))

    def confirmation(text):
        lines = confirmation_lines(recent(text))
        counts = Counter(confirmation_lines(text))
        return next((line for line in reversed(lines) if counts[line] > previous[line]), None)

    def settled(text):
        menu = choice_state.claude_confirm_menu(text)
        return not picker_open('claude', text) and (menu is None or menu['title'] != 'Switch model?')

    def confirm_key(key):
        try:
            press(entry, key, run=run)
        except subprocess.TimeoutExpired:
            if agent != 'claude':  # Claude's transcript says whether the key arrived, so read on (B1783).
                raise

    mark = claude_transcript_mark(entry) if agent == 'claude' else None
    # Claude and Codex use s for this session only, like the page promises.
    confirm_key('Enter' if agent == 'antigravity' else 's')
    result = {'applied': True}
    # A failed Claude capture must not skip the transcript read: without it, apply() would press Escape after Claude
    # had already confirmed (B1783).
    reads = partial(screen_reads, entry, run, sleep, COMMAND_TIMEOUT, skip_failed=agent == 'claude')

    def answer_screens():
        for screen in reads():
            yield screen
            if 'note' in result:  # Enter just confirmed the switch dialog: it gets its own wait, and at least one read
                yield from reads()
                return

    for screen in answer_screens():
        if agent == 'claude' and 'note' not in result and (switch_model := claude_switch_model(screen)):
            if not switch_matches(switch_model, model_label):
                # Esc cancels the dialog and returns to the picker (checked live on 2.1.336). Wait for the picker, so
                # apply()'s close() sees it and closes it; a lone Escape can take a moment to redraw.
                press(entry, 'Escape', run=run)
                back = wait_screen(entry, lambda text: picker_open(agent, text) and not claude_switch_model(text),
                                   run, sleep, REDRAW_TIMEOUT)
                if back is None:
                    raise PickerError(f'Claude asked to switch to {switch_model}, not {model_label}. Tether cancelled '
                                      'it, but the dialog may still be open. Check the terminal view.')
                raise PickerError(f'Claude asked to switch to {switch_model}, not {model_label}. Nothing changed.')
            # Receipts already visible in the dialog are history. Require a new receipt after Enter.
            previous |= Counter(confirmation_lines(screen))
            mark = claude_transcript_mark(entry) if mark else None  # Enter confirms the switch: the window starts here
            confirm_key('Enter')
            result['note'] = CLAUDE_SWITCH_NOTE
            continue
        message = claude_transcript_receipt(mark) if mark else None
        if message is None and (message := confirmation(screen)) and mark and CONFIRMED_MODEL.fullmatch(message):
            message = None  # with a transcript, a receipt on the screen can be an old one that Claude redrew
        if message:
            if not CONFIRMED_MODEL.fullmatch(message):
                raise PickerError(f'The terminal said: {message}')
            if not confirmation_matches(agent, message, model_label, effort=effort):
                if confirmation_matches(agent, message, model_label):
                    raise PickerError('The terminal confirmed a different effort. Check the terminal view.')
                raise PickerError('The terminal confirmed a different model. Check the terminal view.')
            # Claude can write the receipt before it clears the dialog or picker from the pane.
            if agent == 'claude':
                try:
                    screen = wait_screen(entry, settled, run, sleep, COMMAND_TIMEOUT, stable=True, strict=True)
                except PickerError:  # a failed capture shows nothing, so it never counts as a settled screen
                    screen = None
                if screen is None:
                    raise ModelSetUnsettled(f'Claude confirmed: {message}. Its model dialog did not close. '
                                            'Check the terminal view.')
            if agent == 'codex':
                result['confirmed_effort'] = effort
            return {**result, 'message': message}
    message = 'Could not confirm the model change. Check the terminal view.'
    if agent == 'claude':
        raise claude_picker_error(entry, message)
    raise PickerError(message)


CODEX_ERROR = re.compile(r'■ (\S.*)')


def codex_errors(screen):
    """The first row of each error that Codex drew in its history (history_cell::new_error_event, "■ message")."""
    return [match[1].strip() for line in screen.splitlines() if (match := CODEX_ERROR.fullmatch(line.rstrip()))]


def codex_type_choice(entry, model, effort, run, sleep, *, label=None, active=False):
    """Set the model and effort by typing /model <slug> --reasoning=<level> (B1345), where codex_typed() holds. Unlike
    the picker, the command names the model, so Max and Ultra are safe. active: keep the current model, so the command
    names none and Codex sets the level on the model it really uses. The receipt must name the slug and the level.
    Source: tui/src/chatwidget/model_command.rs and app/model_defaults.rs (session_model_confirmation), rust-v0.177.3
    and rust-v0.180.0."""
    import footer
    from terminal_input import UnconfirmedDelivery, submit
    row = codex_catalog_row(label, model) if label else None
    if row is None:
        raise PickerError(f'Codex {codex_version(entry)} does not list {label or "this model"} where Tether expects it. '
                          'Open the model list again.')
    level = codex_effort_id(effort) if effort else None
    if level and level not in row['efforts']:
        raise PickerError(f'{label} does not offer {codex_efforts.LABELS[level]} reasoning. Choose another level.')
    if active and not level:
        raise ValueError('Choose an effort.')
    command = ' '.join(('/model', *(() if active else (row['slug'],)), *((f'--reasoning={level}',) if level else ())))
    idle_for_model(entry, run, sleep)
    plan = codex_empty_box(entry, run)
    before = picker_screen(entry, run, strict=True)
    if not before:
        raise PickerError('Could not verify the Codex input box. Check the terminal view.')
    if active:
        # The command names no model, so check first that the tab still runs the model the menu showed (review r1 #2).
        now = footer.codex_screen(before).get('model')
        if not now:
            raise PickerError('Tether cannot read the model in the Codex footer, so it did not change the level. '
                              'Check the terminal view.')
        if now not in choice_state.codex_drawn_names(row['name']):
            raise PickerError(f'Codex now uses {now}, not {label}. Open the model list again.')
    receipts, errors = Counter(confirmation_lines(before)), Counter(codex_errors(before))
    unproven = None
    try:
        submit(entry, command, run)
    except UnconfirmedDelivery as exc:
        # After Enter, submit waits 2 s for an empty box, and the 2.5 s Max or Ultra animation can hide it (review r1
        # #3). Codex's receipt or error decides; with neither, the delivery stays unproven.
        unproven = exc
    for screen in screen_reads(entry, run, sleep, COMMAND_TIMEOUT, skip_failed=True):
        counts = Counter(codex_errors(screen))
        if error := next((line for line in reversed(codex_errors(recent(screen))) if counts[line] > errors[line]), None):
            raise PickerError(f'Codex did not change the model. It said: {error}')
        counts = Counter(confirmation_lines(screen))
        message = next((line for line in reversed(confirmation_lines(recent(screen))) if counts[line] > receipts[line]), None)
        if not message:
            continue
        if not CONFIRMED_MODEL.fullmatch(message):
            raise PickerError(f'The terminal said: {message}')
        if not confirmation_matches('codex', message, row['slug'], effort=level):
            if active and not confirmation_matches('codex', message, row['slug']):
                raise PickerError(f'Codex uses another model than {label} and set the level there: {message}. '
                                  'Check the terminal view.')
            if confirmation_matches('codex', message, row['slug']):
                raise PickerError('The terminal confirmed a different effort. Check the terminal view.')
            raise PickerError('The terminal confirmed a different model. Check the terminal view.')
        result = {'applied': True, 'message': message}
        # In Plan mode Codex sets the level for Plan mode only, but Ultra for both modes (app/model_defaults.rs).
        if plan and level != 'ultra':
            result['note'] = CODEX_PLAN_NOTE
        if tier := next((word for word in message.split() if word in codex_efforts.ADVANCED), None):
            codex_effort_settle(entry, tier, run, sleep)
        return result
    raise unproven or PickerError('Could not confirm the model change. Check the terminal view.')


CODEX_SETTLE_TRIES, CODEX_SETTLE_STEP = 50, 0.1


def codex_effort_settle(entry, effort, run, sleep):
    """Wait until the Codex footer shows the new Max or Ultra effort under a verified input box. After a change into
    those tiers, Codex 0.177.3 replaces the status row for 2.5 s with a "M A X" or "U L T R A" animation
    (tui/src/bottom_pane/effort_status_line.rs), and every write refuses that screen, so a second change at once would
    fail. The change itself is done: when the footer does not settle in 5 s, return and let the next write refuse."""
    import footer
    from terminal_input import codex_verified_capture
    for _ in range(CODEX_SETTLE_TRIES):
        styled, _lines, start, _width = codex_verified_capture(entry, run)
        if start is not None and footer.codex_screen(styled).get('effort') == effort:
            return True
        sleep(CODEX_SETTLE_STEP)
    return False


def apply(entry, model, effort=None, confirm=True, run=subprocess.run, sleep=time.sleep, *, label=None, active=False):
    """Choose a model (and effort) in the picker. With confirm=False the selection is moved and read, then cancelled."""
    if (label is not None and not isinstance(label, str)) or not isinstance(active, bool) or entry['agent'] == 'claude' and not label:
        raise ValueError('Choose a model first.')
    if entry.get('agent_channel') == 'acp':
        import agy_acp
        try:
            return agy_acp.set_model(entry, model, effort, label=label, active=active, confirm=confirm, run=run)
        except agy_acp.HostStale:
            raise
        except agy_acp.HostError as exc:
            raise PickerError(str(exc)) from exc
    if entry['agent'] == 'codex' and effort and not codex_efforts.known(effort):
        version = codex_version(entry) or 'this version'
        raise PickerError(f'Tether does not know the "{effort}" effort. Codex {version} may have added it. '
                          'Choose it in the terminal view.')
    if entry['agent'] == 'codex' and confirm and codex_typed(entry):
        return codex_type_choice(entry, model, effort, run, sleep, label=label, active=active)
    if entry['agent'] == 'codex' and effort and codex_effort_id(effort) in codex_efforts.ADVANCED:
        raise codex_advanced_refusal(entry, effort, label)
    if entry['agent'] == 'codex':
        # The count of models comes from the installed Codex's own catalog, once, before the first key (review r2 #3).
        entry = with_codex_catalog(entry)
    open_picker(entry, run, sleep)
    confirmed = False
    try:
        result = APPLY[entry['agent']](entry, model, effort, run, sleep, label=label, active=active)
        if not confirm:
            return {key: value for key, value in result.items() if key not in ('id', 'model_label', 'kind', 'signature')}
        result = confirm_choice(entry, result, effort, run, sleep, active=active)
        confirmed = True
        if entry.get('codex_plan_mode'):  # s changes the model for both modes, and the reasoning level for the mode you are in.
            result['note'] = CODEX_PLAN_NOTE
    except ModelSetUnsettled:
        confirmed = True
        raise
    finally:
        # After Claude confirms the change, an Escape read from a stale picker frame would land on the input box.
        if not (confirmed and entry['agent'] == 'claude'):
            close(entry, run, sleep)
    result.pop('confirmed_effort', None)
    return result



"""Read and drive each agent's /model picker so the page can offer plain tap-to-choose lists.

The agents draw very different pickers: Claude a long numbered, scrolling list with an effort slider (left/right);
Codex a numbered model list followed by a numbered reasoning-level list; Antigravity a searchable list with an effort
slider. This module opens the picker, reads it, moves the selection with arrow keys (checking the screen after every key),
and always closes it again. Nothing is chosen unless apply() is asked to confirm.
"""
import re
import subprocess
import time
from collections import Counter
import detection_rules
import paths

TMUX = paths.TMUX
POLL_INTERVAL = 0.025
REDRAW_TIMEOUT = 1.5
COMMAND_TIMEOUT = 3
MAX_STEPS = 40


class PickerError(RuntimeError):
    """The picker could not be read or driven; the message is safe to show the user."""


# ---- screen text -------------------------------------------------------------------------------------------------

def capture(entry, run=subprocess.run, history=80):
    result = run([TMUX, 'capture-pane', '-p', '-S', '-%d' % history, '-t', entry['id']], capture_output=True, text=True, timeout=5)
    return result.stdout


def visible(entry, run=subprocess.run):
    return run([TMUX, 'capture-pane', '-p', '-t', entry['id']], capture_output=True, text=True, timeout=5).stdout


def press(entry, *keys, run=subprocess.run):
    run([TMUX, 'send-keys', '-t', entry['id'], *keys], check=True, capture_output=True, timeout=5)


LEVEL_IN_NAME = detection_rules.pattern('common', 'MODEL_LEVEL_IN_NAME')
HINTS = {'claude': 'Esc to cancel', 'codex': 'esc back', 'antigravity': ('esc Go Back', 'Keyboard:')}  # a narrow pane cuts the end of the hint line


def picker_open(agent, text):
    """True while the picker's key hint is on the visible screen (headers can scroll out of view)."""
    tail = [line for line in text.splitlines() if line.strip()][-14:]
    hints = HINTS[agent] if isinstance(HINTS[agent], tuple) else (HINTS[agent],)
    return any(hint.lower() in ' '.join(line.strip().lower() for line in tail) for hint in hints)


def region(text, header):
    """The screen text from the newest picker header onward (older pickers stay in the scrollback)."""
    lines = text.splitlines()
    start = header_position(text, header)
    return lines[start:] if start >= 0 else []


# ---- parsers: one per agent --------------------------------------------------------------------------------------

NUMBERED = detection_rules.pattern('common', 'MODEL_NUMBERED', names=('mark', 'number', 'body'))


def numbered_rows(lines):
    rows = []
    for line in lines:
        match = NUMBERED.match(line)
        if not match:
            continue
        body = match['body'].rstrip()
        label = re.split(r'\s{2,}', body)[0]
        current = '✔' in label or '(current)' in label
        label = re.sub(r'\s*(✔|\(current\))', '', label).strip()
        rows.append({'id': match['number'], 'label': label, 'current': current, 'selected': match['mark'] in ('❯', '›', '>')})
    # A picker taller than the pane leaves older frames in the scrollback: the newest sighting of each row is the truth.
    latest = {}
    for row in rows:
        latest[row['id']] = row
    return sorted(latest.values(), key=lambda row: int(row['id']))


def parse_claude(text, on_screen=None):
    lines = region(text, 'Select model')
    rows = numbered_rows(lines)
    if not rows:
        return None
    if on_screen is not None:
        # The list is taller than the pane: lines that scrolled into history keep their first-drawn look, so only the rows
        # still on screen can say which one is selected (and what the effort slider reads).
        shown = region(on_screen, 'Select model') or on_screen.splitlines()
        marked = {row['id'] for row in numbered_rows(shown) if row['selected']}
        for row in rows:
            row['selected'] = row['id'] in marked
        lines = on_screen.splitlines()
    effort = claude_effort('\n'.join(lines))
    return {'kind': 'models', 'rows': rows, 'effort': effort}


def parse_codex_models(text):
    rows = numbered_rows(region(text, 'Select Model and Effort'))
    return {'kind': 'models', 'rows': rows, 'effort': None} if rows else None


def parse_codex_effort(text):
    rows = numbered_rows(region(text, 'Select Reasoning Level'))
    for row in rows:
        row['label'] = re.sub(r'\s*\(default\)', '', row['label']).strip()
    rows = [row for row in rows if not row['label'].lower().startswith('more reasoning')]
    return {'kind': 'effort', 'rows': rows} if rows else None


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


def parse_antigravity(text):
    lines = region(text, 'Switch Model')
    if not lines:
        return None
    rows, active = [], False
    for line in lines[1:]:
        stripped = line.strip()
        if stripped.startswith('Search:'):
            active = True
            continue
        if stripped.startswith(('Effort', 'Keyboard')):
            break
        if not active or not stripped or set(stripped) <= set('─━ '):
            continue
        selected = stripped.startswith('>')
        body = stripped[1:].strip() if selected else stripped
        current = bool(MODEL_CURRENT.search(body))  # the marker is cut short on a narrow pane
        label = re.sub(r'\s*\(curr\w*\)?\s*$', '', body).strip()
        rows.append({'id': label, 'label': label, 'current': current, 'selected': selected})
    return {'kind': 'models', 'rows': rows, 'effort': slider_level(lines)} if rows else None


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
    if entry['agent'] == 'codex':  # two steps; whichever header is newest is the one on screen
        step_two = header_position(text, 'Select Reasoning Level') > header_position(text, 'Select Model and Effort')
        result = parse_codex_effort(text) if step_two else parse_codex_models(text)
        if result and on_screen is not None:
            header = 'Select Reasoning Level' if step_two else 'Select Model and Effort'
            shown = region(on_screen, header) or on_screen.splitlines()
            marked = {row['id'] for row in numbered_rows(shown) if row['selected']}
            for row in result['rows']:
                row['selected'] = row['id'] in marked
        return result
    if entry['agent'] == 'claude':
        return parse_claude(text, on_screen)
    return PARSERS[entry['agent']](on_screen if on_screen is not None else text)


# ---- driving -----------------------------------------------------------------------------------------------------

def screen_reads(entry, run, sleep, timeout):
    """Read immediately, then poll within the time budget, even with a no-op sleep in tests."""
    deadline = time.monotonic() + timeout
    polls = round(timeout / POLL_INTERVAL)
    for index in range(polls + 1):
        yield visible(entry, run)
        remaining = deadline - time.monotonic()
        if index == polls or remaining <= 0:
            return
        sleep(min(POLL_INTERVAL, remaining))


def wait_screen(entry, matches, run, sleep, timeout, *, stable=False):
    previous = None
    for text in screen_reads(entry, run, sleep, timeout):
        if (not stable or text == previous) and matches(text):
            return text
        previous = text
    return None


def redraw(entry, key, run, sleep, *, slider_end=False):
    """Press a picker key and wait for two equal reads of the changed screen."""
    before = visible(entry, run)
    if not picker_open(entry['agent'], before):
        raise PickerError('The model picker disappeared. Check the terminal view.')
    press(entry, key, run=run)
    previous, changed = None, False
    for text in screen_reads(entry, run, sleep, REDRAW_TIMEOUT):
        if text != before:
            if text == previous:
                return text
            changed = True
        previous = text
    if slider_end and not changed:
        return before
    raise PickerError('The model picker did not finish redrawing. Check the terminal view.')


def snapshot(entry, run, on_screen=None):
    """Read the list from scrollback and the selected row from a live frame."""
    if on_screen is None:
        on_screen = visible(entry, run)
    if picker_open(entry['agent'], on_screen):
        return parse(entry, capture(entry, run), on_screen)
    return None


def selected_index(rows):
    marked = [index for index, row in enumerate(rows) if row['selected']]
    return marked[0] if len(marked) == 1 else None


def move_to(entry, target_id, run=subprocess.run, sleep=time.sleep, screen=None):
    """Press Up/Down until the row with this id is selected."""
    if screen is None:
        screen = snapshot(entry, run)
    for _ in range(MAX_STEPS):
        if not screen:
            raise PickerError('The picker disappeared. Try again.')
        rows = screen['rows']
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
        after = snapshot(entry, run, redraw(entry, direction, run, sleep))
        if not after or after['kind'] != screen['kind']:
            raise PickerError('The model picker changed while moving the selection.')
        screen = after
    raise PickerError('Could not reach that choice.')


ORDER = ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'extra high', 'max']


def rank(level):
    return ORDER.index(level) if level in ORDER else None


def slide(entry, direction, run, sleep, *, slider_end=False):
    screen = redraw(entry, direction, run, sleep, slider_end=slider_end)
    level = None
    if picker_open(entry['agent'], screen):
        if entry['agent'] == 'claude':
            level = claude_effort(screen)
        else:
            level = (parse_antigravity(screen) or {}).get('effort')
    if rank(level) is None:
        raise PickerError('Could not read the effort slider. Check the terminal view.')
    return level


def set_effort(entry, wanted, level, run, sleep):
    """Left/Right on a slider until its label matches the wanted level."""
    wanted = wanted.lower()
    for _ in range(len(ORDER) + 2):
        if level == wanted:
            return level
        if rank(level) is None or rank(wanted) is None:
            raise PickerError('Could not set the "%s" effort level.' % wanted)
        level = slide(entry, 'Right' if rank(wanted) > rank(level) else 'Left', run, sleep)
    raise PickerError('This model does not offer "%s" effort.' % wanted)


# The slider shows only the current level, never its ends. A press at an end changes nothing, and a slow redraw
# looks the same for a while: skip the press at a level that is always an end, and elsewhere wait the full redraw
# time before reading "no change" as the end.
ENDS = {'claude': ('low', 'max')}


def probe_levels(entry, previous, run, sleep):
    """The slider's levels in order, low to high: walk to the left end, then to the right end."""
    if rank(previous) is None:
        return []
    first, last = ENDS.get(entry['agent'], (None, None))
    for _ in range(8):
        if previous == first:
            break
        level = slide(entry, 'Left', run, sleep, slider_end=True)
        if level == previous:
            break
        if rank(level) > rank(previous):
            raise PickerError('The effort slider moved the wrong way. Check the terminal view.')
        previous = level
    levels = [previous]
    for _ in range(8):
        if levels[-1] == last:
            break
        level = slide(entry, 'Right', run, sleep, slider_end=True)
        if level == levels[-1]:
            break
        if rank(level) < rank(levels[-1]) or level in levels:
            raise PickerError('The effort slider moved the wrong way. Check the terminal view.')
        levels.append(level)
    return levels


def close(entry, run=subprocess.run, sleep=time.sleep):
    """Leave the picker whatever happened: Esc until its key hint is gone (never Enter)."""
    agent = entry['agent']
    screen = visible(entry, run)
    for _ in range(5):
        if screen is None or not picker_open(agent, screen):
            return
        press(entry, 'Escape', run=run)
        # Codex can return from the effort step to the model step before it exits.
        before = screen
        def closed_or_back(text):
            return not picker_open(agent, text) or (agent == 'codex' and text != before)
        screen = wait_screen(entry, closed_or_back, run, sleep, REDRAW_TIMEOUT, stable=True)


def open_picker(entry, run=subprocess.run, sleep=time.sleep):
    from terminal_input import empty_prompt, live_status, verify
    verify(entry, run)
    close(entry, run, sleep)  # a picker left open by an earlier attempt would look like an unsent draft
    state = live_status(entry, run)['state']
    if state != 'Idle':
        raise PickerError('The agent is %s. Change the model when it is idle.' % ('working' if state == 'Working' else 'waiting for you'))
    empty_prompt(entry, run)
    agent = entry['agent']
    marker = {'claude': '❯', 'codex': '›', 'antigravity': '>'}[agent]

    def command_ready(text):
        prompt = next((line for line in reversed(text.splitlines()) if line.startswith(marker)), '')
        return prompt[len(marker):].strip() == '/model' and not picker_open(agent, text)

    press(entry, '-l', '/model', run=run)
    if wait_screen(entry, command_ready, run, sleep, REDRAW_TIMEOUT, stable=True) is None:
        raise PickerError('Could not verify /model in the input box. Check the terminal view.')
    press(entry, 'Enter', run=run)  # exactly one Enter: a second would choose an item
    if wait_screen(entry, lambda text: picker_open(agent, text), run, sleep, COMMAND_TIMEOUT, stable=True) is not None:
        return
    close(entry, run, sleep)
    raise PickerError('The model picker did not open. Check the terminal view.')


# ---- Claude: a list taller than the pane, with wrap-around ---------------------------------------------------------

MORE = detection_rules.pattern('claude', 'MODEL_MORE', groups=1)


def claude_view(entry, run, on_screen=None):
    """Rows (labels from scrollback), the selected id if its row is on screen, the effort slider and the list length."""
    if on_screen is None:
        on_screen = visible(entry, run)
    if not picker_open('claude', on_screen):
        raise PickerError('The model picker disappeared. Check the terminal view.')
    history = capture(entry, run)
    lines = region(history, 'Select model')
    rows = {row['id']: row for row in numbered_rows(lines)}
    shown = numbered_rows(region(on_screen, 'Select model') or on_screen.splitlines())
    for row in shown:
        rows[row['id']] = dict(rows.get(row['id'], {}), **row)
    selected = selected_index(shown)
    if not lines or not rows or not shown or (selected is None and any(row['selected'] for row in shown)):
        raise PickerError('Could not read the model list. Use the terminal view.')
    marked = int(shown[selected]['id']) if selected is not None else None
    effort = claude_effort(on_screen)
    more = [int(match[1]) for line in lines if (match := MORE.search(line))]
    return {'rows': rows, 'marked': marked, 'effort': effort, 'hidden': more[-1] if more else 0}


class Cursor:
    """Where the selection is. The row can scroll off screen, so presses are counted and the visible marker corrects them."""

    def __init__(self, entry, run, sleep, rows, current, total):
        self.entry, self.run, self.sleep = entry, run, sleep
        self.rows, self.at, self.total = rows, current, total

    def look(self, on_screen=None):
        view = claude_view(self.entry, self.run, on_screen)
        for identifier, row in view['rows'].items():
            self.rows.setdefault(identifier, {'id': identifier, 'label': row['label'], 'current': row['current']})
        self.total = max(self.total, max((int(i) for i in self.rows), default=0))
        if view['marked'] is not None:
            self.at = view['marked']
        return view

    def step(self, direction):
        screen = redraw(self.entry, direction, self.run, self.sleep)
        self.at = self.at % self.total + 1 if direction == 'Down' else (self.at - 2) % self.total + 1
        return self.look(screen)

    def go(self, target):
        target = int(target)
        if not 1 <= target <= self.total:
            raise PickerError('That choice is not in the list any more.')
        for _ in range(self.total + 2):
            if self.at == target:
                return
            down = (target - self.at) % self.total
            self.step('Down' if down <= self.total - down else 'Up')
        raise PickerError('Could not reach that choice.')


def claude_start(entry, run, sleep):
    view = claude_view(entry, run)
    rows = {identifier: {'id': identifier, 'label': row['label'], 'current': row['current']} for identifier, row in view['rows'].items()}
    current = view['marked']
    if current is None:
        current = next((int(identifier) for identifier, row in rows.items() if row['current']), None)
    if current is None:
        raise PickerError('Could not tell which model is current.')
    total = max(int(identifier) for identifier in rows) + view['hidden']
    return Cursor(entry, run, sleep, rows, current, total), view


def claude_options(entry, run, sleep):
    cursor, view = claude_start(entry, run, sleep)
    start = cursor.at
    if cursor.total > 1:
        for _ in range(cursor.total):  # one full lap shows every row, hidden ones included
            cursor.step('Down')
        cursor.go(start)
    models = sorted(cursor.rows.values(), key=lambda row: int(row['id']))
    efforts = probe_levels(entry, cursor.look()['effort'], run, sleep)
    return {'agent': 'claude', 'models': models, 'efforts': efforts, 'current_effort': view['effort']}


def claude_apply(entry, model, effort, run, sleep):
    cursor, _ = claude_start(entry, run, sleep)
    cursor.go(model)
    view = cursor.look()
    if view['marked'] != int(model):
        raise PickerError('Could not see which model is selected. Widen the pane, then try again.')
    level = view['effort']
    if effort:
        if not level:
            raise PickerError('This model has no effort setting.')
        level = set_effort(entry, effort, level, run, sleep)
        if cursor.look()['marked'] != int(model):
            raise PickerError('The selected model changed while setting its effort.')
    return {'moved': True, 'selected': cursor.rows[str(cursor.at)]['label'], 'effort': level}


def options(entry, run=subprocess.run, sleep=time.sleep):
    """Open the picker, read the models and effort levels, close it again without choosing anything."""
    open_picker(entry, run, sleep)
    try:
        if entry['agent'] == 'claude':
            return claude_options(entry, run, sleep)
        screen = snapshot(entry, run)
        if not screen or screen['kind'] != 'models' or not screen['rows']:
            raise PickerError('Could not read the model list. Use the terminal view.')
        models = [{'id': row['id'], 'label': row['label'], 'current': row['current']} for row in screen['rows']]
        if entry['agent'] == 'antigravity':
            for model in models:
                model['effort'] = not LEVEL_IN_NAME.search(model['label'])  # "GPT-OSS 120B (Medium)" has no effort slider
        efforts, current_effort = [], None
        if entry['agent'] == 'codex':
            current = next((row for row in screen['rows'] if row['current']), None)
            if current:
                move_to(entry, current['id'], run, sleep, screen)
                second = snapshot(entry, run, redraw(entry, 'Enter', run, sleep))
                if second and second['kind'] == 'effort':
                    efforts = [row['label'].lower() for row in second['rows']]
                    current_effort = next((row['label'].lower() for row in second['rows'] if row['current']), None)
        else:
            current_effort = screen['effort']
            efforts = probe_levels(entry, current_effort, run, sleep)
            if not efforts and entry['agent'] == 'antigravity':  # the current model has no slider: read the levels from one that has
                capable = next((model for model in models if model.get('effort')), None)
                if capable:
                    landed = move_to(entry, capable['id'], run, sleep, screen)
                    efforts = probe_levels(entry, landed['effort'], run, sleep)
        return {'agent': entry['agent'], 'models': models, 'efforts': efforts, 'current_effort': current_effort}
    finally:
        close(entry, run, sleep)


def codex_apply(entry, model, effort, run, sleep):
    screen = snapshot(entry, run)
    if not screen or screen['kind'] != 'models':
        raise PickerError('Could not read the model list. Use the terminal view.')
    move_to(entry, model, run, sleep, screen)
    second = snapshot(entry, run, redraw(entry, 'Enter', run, sleep))
    if not second or second['kind'] != 'effort':
        raise PickerError('The reasoning-level step did not appear.')
    landed = second
    if effort:
        wanted = next((row for row in second['rows'] if row['label'].lower() == effort.lower()), None)
        if not wanted:
            raise PickerError('This model does not offer "%s" effort.' % effort)
        landed = move_to(entry, wanted['id'], run, sleep, second)
    selected = selected_index(landed['rows'])
    if selected is None:
        raise PickerError('Could not see which effort is selected.')
    return {'moved': True, 'selected': landed['rows'][selected]['label']}


def antigravity_apply(entry, model, effort, run, sleep):
    landed = move_to(entry, model, run, sleep)
    level = landed['effort']
    if effort and level:
        level = set_effort(entry, effort, level, run, sleep)
        landed = snapshot(entry, run)
        if not landed or not any(row['id'] == model and row['selected'] for row in landed['rows']):
            raise PickerError('The selected model changed while setting its effort.')
    return {'moved': True, 'selected': model, 'effort': level}


CONFIRMATION = detection_rules.pattern('common', 'MODEL_CONFIRMATION')


APPLY = {'claude': claude_apply, 'codex': codex_apply, 'antigravity': antigravity_apply}


def confirmation_lines(screen):
    return [line.lstrip('⎿•● ').strip() for line in screen.splitlines() if CONFIRMATION.search(line)]


def confirm_choice(entry, run, sleep):
    agent = entry['agent']
    before = visible(entry, run)
    if not picker_open(agent, before):
        raise PickerError('The model picker disappeared. Check the terminal view.')
    previous = Counter(confirmation_lines(before))

    def confirmation(text):
        tail = [line.strip() for line in text.splitlines() if line.strip()][-12:]
        lines = confirmation_lines('\n'.join(tail))
        counts = Counter(confirmation_lines(text))
        return next((line for line in reversed(lines) if counts[line] > previous[line]), None)

    # Claude and Codex use s for this session only, like the page promises.
    press(entry, 'Enter' if agent == 'antigravity' else 's', run=run)
    screen = wait_screen(entry, confirmation, run, sleep, COMMAND_TIMEOUT)
    if screen is not None:
        return confirmation(screen)
    if picker_open(agent, visible(entry, run)):
        raise PickerError('Could not confirm the model change. Check the terminal view.')
    return 'Done.'


def apply(entry, model, effort=None, confirm=True, run=subprocess.run, sleep=time.sleep):
    """Choose a model (and effort) in the picker. With confirm=False the selection is moved and read, then cancelled."""
    open_picker(entry, run, sleep)
    try:
        result = APPLY[entry['agent']](entry, model, effort, run, sleep)
        if not confirm:
            return result
        return {'applied': True, 'message': confirm_choice(entry, run, sleep)}
    finally:
        close(entry, run, sleep)

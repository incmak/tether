"""What Claude Code shows under and above its input box: the suggested next prompt, right-aligned notices
("Update installed · /restart to apply", "4% until auto-compact"), the effort badge, the mode line and background agents.
Read-only: it parses one capture of the pane."""
import json
from pathlib import Path
import re
import time

import codex_efforts
from model_picker import codex_effort_id
from choice_state import claude_question_open, terminal_columns
from terminal_input import (ANSI_SGR, CLAUDE_FOOTER_NOTICE, CLAUDE_SHELL_HINT, _codex_composer_end, claude_footer_focus,
                            claude_input_box_bottom, claude_shell_row, codex_composer_row, codex_unframed, dim_prompt_text)

RULE = re.compile(r'^─+')
EFFORT = re.compile(r'[○◔◐◕●]\s*(low|medium|high|xhigh|max)\b', re.I)
UPDATE = re.compile(r'update (?:installed|available)|/restart\b', re.I)
GOAL = re.compile(r'/goal active(?:\s*\(([^)]*)\))?', re.I)
SPINNER = re.compile(r'^\S\s+([A-Z][^()…]*…)\s*\((\d[^)]*)\)')
RUNNING = re.compile(r'^[● ] (\S.*?) · (\d[\dhms ]*\S)$')  # Claude blinks the ● of a running tool, so half the reads show a space
CALL = re.compile(r'^[● ] ([A-Z]\w*)\((.*)$')  # "● Bash(command…": the call shape of a running tool
CALL_TIME = re.compile(r'^\s+\((\d[\dhms ]*\S)(?: · timeout [^)]*)?\)$')  # "(1m 43s · timeout 8m 20s)" under its output
DENIED = re.compile(r'\d+ actions? not run · permission denied')
HEADS_UP = re.compile(r'^✦ (.+)$')
CHOICE = re.compile(r'(\d):\s+(.+?)(?=\s{2,}\d:|$)')
PICKER_ROW = re.compile(r'^❯\s*\d+\.\s')
PICKER_KEYS = re.compile(r'Enter to (?:select|confirm)|↑/↓ to navigate', re.I)
MORE = re.compile(r'^\s*↓ (\d+) more\b')
URL = re.compile(r'https?://\S+')
# The keys each card state takes (from the Claude Code UI), for when the card is taller than the screen and its key line is cut off.
CARD_KEYS = {
    'offer': [('1', 'Learn more'), ('2', 'Knew this already'), ('0', 'Dismiss')],
    'explained': [('1', 'Understood'), ('2', 'Chat in main session'), ('0', 'Dismiss')],
    'ready': [('1', 'Helpful'), ('2', 'Not helpful'), ('3', 'Didn’t read')],
}
AGENT = re.compile(r'^\s*([●◯○])\s+(\S+)(?:\s{2,}(.*?))?(?:\s{2,}(\d[\dhms ]*\S.*))?\s*$')
AGENT_LOOSE = re.compile(r'^\s*([●◯○])\s+(\S+)\s(.*)$')
# Claude 2.1.358 lists 5 agents under "main"; this row under them counts the rest (B1727).
MORE_AGENTS = re.compile(r'  ↓ [1-9]\d* more')
CODEX_CONTEXT = re.compile(r'\bContext\s+(\d+(?:\.\d+)?)%\s+(left|used)\b|(\d+(?:\.\d+)?)%\s+context\s+(left|used)\b', re.I)
CODEX_MODEL = re.compile(r'^\s*(' + codex_efforts.MODEL_NAME + r'|[\w.-]+)(?:\s+(default|' + codex_efforts.PATTERN + r'))?'
                         r'(?:\s+(fast|ultrafast))?\s+·', re.I)
CODEX_KEY_HINT = re.compile(r'(?:^|·)\s*esc\s+\S', re.I)


def codex_screen(screen):
    """Only the bottom status line, never percentages quoted in conversation text."""
    lines = ANSI_SGR.sub('', screen).splitlines()
    if (start := codex_composer_row(lines)) is not None:
        end = _codex_composer_end(lines, start)
        lines = codex_unframed(lines, start)
        status = [line.strip() for line in lines[end + 1:] if line.strip()][:-1]
        if len(status) > 1 and CODEX_MODEL.match(status[0]):
            # A verified composer footer can wrap the context field onto another physical row.
            lines = [*lines[:end], ' '.join(status)]
    for line in reversed(lines):
        if CODEX_KEY_HINT.search(line):
            continue  # a menu's key row ("enter default · s session · esc back"), never the status row
        context, model = CODEX_CONTEXT.search(line), CODEX_MODEL.match(line)
        if not model and not (context and re.match(r'^\s*(?:Context\s+)?\d', line, re.I)):
            continue
        result = {'model': model[1]} if model else {}
        if context:
            value, direction = float(context[1] or context[3]), context[2] or context[4]
            result['context'] = {'percent': max(0, min(100, 100 - value if direction.lower() == 'left' else value))}
        if model and model[2] and model[2].lower() != 'default':
            result['effort'] = codex_effort_id(model[2])
        if model and model[3]:
            result['tier'] = model[3].lower()
        credits = re.search(r'\bcredits(?: balance)?\s*:?\s+(\d+(?:\.\d+)?|unlimited)\b', line, re.I)
        if credits:
            result['credits'] = {'unlimited': True} if credits[1].lower() == 'unlimited' else {'balance': credits[1]}
        result['windows'] = [{'label': '5h' if match[1].lower() == '5h' else '168h',
                              'percent': 100 - float(match[2]) if (match[3] or '').lower() == 'left' else float(match[2]), 'resets_at': None}
                             for match in re.finditer(r'\b(5h|7d|weekly)\s+(\d+(?:\.\d+)?)%\s*(left|used)?', line, re.I)]
        return result
    return {}


def codex(report):
    """Expose Codex metrics through the same status/effort strip as Claude."""
    result = {key: report[key] for key in ('model', 'effort', 'tier', 'credits') if report.get(key) not in (None, '', {})}
    if isinstance(result.get('effort'), str):
        if result['effort'].strip().lower() == 'default':
            result.pop('effort')
        else:
            result['effort'] = codex_effort_id(result['effort'])
    context = report.get('context') or {}
    if context.get('percent') is not None:
        result['context'] = context
    result['windows'] = [window for window in report.get('windows', []) if window.get('percent') is not None]
    parts = [report['model']] if report.get('model') else []
    if context.get('percent') is not None:
        parts.append(f"ctx {context['percent']:.0f}%")
    result['status'] = ' | '.join(parts)
    return result


def input_anchor(plain):
    """Require both borders so a sent ❯ message or a picker is not an input box. A shell-mode box marks its input
    row with "!" (terminal_input.claude_shell_row)."""
    for at in range(len(plain) - 1, 0, -1):
        border = plain[at - 1].strip()
        if (not (plain[at].startswith('❯') or claude_shell_row(plain, at))
                or not border.startswith('─') and not border.endswith('─')):
            continue
        if not any(RULE.match(line.strip()) for line in plain[at + 1:]):
            continue
        if PICKER_ROW.match(plain[at]) and any(PICKER_KEYS.search(line) for line in plain[at:]):
            return None
        return at
    return None


def notice_line(line):
    """Known notices can sit closer to the left edge in narrow panes."""
    return line.startswith(' ') and bool(line.startswith(' ' * 12) or UPDATE.search(line) or GOAL.search(line)
        or '/effort' in line or re.search(r'\d+% until\b|new task\? /clear|/clear to save|paste again to', line))


def notice_continuation(previous, text):
    """A lowercase wrap continues an unfinished phrase, never a complete notice."""
    if text.startswith('/effort') and EFFORT.search(previous) and '/effort' not in previous:
        return True
    if text.startswith('/restart') and UPDATE.search(previous) and previous.endswith('·'):
        return True
    return bool(text[:1].islower() and not re.search(
        r'[.!?…:;·]$|(?:until auto-compact|context used|tokens|/effort|paste again to expand|'
        r'/restart(?: to apply)?|Restart to (?:apply|update))$', previous))


def notice_styles(lines):
    """First/last text colour and faint state per row; SGR state crosses rows."""
    dim, colour = False, None
    styles = []
    for line in lines:
        row = []
        for part in re.split(r'(\x1b\[[0-9;]*m)', line):
            if not ANSI_SGR.fullmatch(part):
                if part.strip():
                    row.append((dim, colour))
                continue
            codes = [int(code or 0) for code in part[2:-1].split(';')]
            at = 0
            while at < len(codes):
                code = codes[at]
                if code in (38, 48, 58) and at + 1 < len(codes):
                    count = 2 if codes[at + 1] == 5 else 4 if codes[at + 1] == 2 else 0
                    if code == 38:
                        colour = tuple(codes[at:at + count + 1])
                    at += count + 1
                    continue
                if code == 0:
                    dim, colour = False, None
                elif code in (2, 22):
                    dim = code == 2
                elif code == 39 or 30 <= code <= 37 or 90 <= code <= 97:
                    colour = None if code == 39 else (code,)
                at += 1
        styles.append((row[0], row[-1]) if row else (None, None))
    return styles


def parse(styled, *, visible_keys=False):
    lines = [line.rstrip() for line in styled.splitlines()]
    plain = [ANSI_SGR.sub('', line) for line in lines]
    # Claude's input box: a ❯ line right under a rule. A sent message in the chat history also starts with ❯, but has no rule above it.
    # When a dialog (a permission prompt) replaces the input box, no line qualifies, and the dialog is not read as the footer.
    at = input_anchor(plain)
    result = {'suggestion': '', 'notices': [], 'effort': '', 'mode': '', 'status': '', 'agents': [], 'update': '',
              'goal': '', 'tasks': [], 'ide': '', 'spinner': None, 'running': None, 'denied': None, 'heads_up': None,
              'observed': at is not None}
    if at is None:
        return result
    text = dim_prompt_text('\n'.join(lines[at:at + 1]))
    if text and text != 'Press up to edit queued messages' and not text.startswith('Try '):
        result['suggestion'] = text
    # Right-aligned lines just above the top rule: notices and the effort badge.
    top = at - 1
    start = top
    while start and plain[start - 1].startswith(' ') and plain[start - 1].strip():
        start -= 1
    styles = notice_styles(lines[:top])
    above = []
    notice_start = top
    for index in range(start, top):
        line, text = plain[index], plain[index].strip()
        if above and notice_continuation(above[-1], text) and styles[index - 1][1] == styles[index][0]:
            above[-1] += ' ' + text
        elif notice_line(line):
            if not above:
                notice_start = index
            above.append(text)
        else:
            above = []
            notice_start = top
    for item in above:
        effort = EFFORT.search(item)
        if effort and '/effort' in item:
            result['effort'] = effort[1].lower()
        else:
            # "◎ /goal active (10h) · ✔ Update installed · /restart": a new notice starts at a symbol after " · ".
            result['notices'] += [part.strip() for chunk in re.split(r'\s{3,}', item) for part in re.split(r' · (?=[^\x00-\x7f])', chunk) if part.strip()]
    # Under the bottom rule: status line, mode line, agents.
    below = plain[at + 1:]
    while below and not RULE.match(below[0].strip()):
        below = below[1:]
    shell = claude_shell_row(plain, at)
    for line in below[1:]:
        stripped = line.strip()
        # In shell mode the hint takes the place of the mode row: it is not a notice, and the mode stays unread.
        # As on the mode row, a known notice right of the hint is dropped.
        if (not stripped or re.search(r'paste again to expand', stripped, re.I)
                or result['agents'] and MORE_AGENTS.fullmatch(line.rstrip())
                or shell and CLAUDE_FOOTER_NOTICE.sub('', line).strip() == CLAUDE_SHELL_HINT):
            continue
        agent = AGENT.match(line)
        # A narrow pane puts one space after the name; the row is still an agent, not a notice.
        loose = None if agent else AGENT_LOOSE.match(line)
        if agent and agent[2] != '❯':
            result['agents'].append({'name': agent[2], 'task': (agent[3] or '').strip(), 'detail': (agent[4] or '').strip(), 'main': agent[1] == '●'})
        elif loose and loose[2] != '❯':
            result['agents'].append({'name': loose[2], 'task': loose[3].strip(), 'detail': '', 'main': loose[1] == '●'})
        elif stripped.startswith(('⏵', '⏸')) or 'shift+tab' in stripped or re.search(r'\bmode on\b', stripped):
            mode, *tasks = CLAUDE_FOOTER_NOTICE.sub('', line).strip().split(' · ')
            tasks = [re.sub(r'\s*\(shift\+tab to cycle\)', '', task) for task in tasks]
            # The cycle hint only ends the label. A hint anywhere else leaves the label unknown, so mode_key refuses it.
            # "⧉ …" is the IDE context (open file or selected lines), not background work.
            result['mode'] = mode.removesuffix(' (shift+tab to cycle)')
            result['tasks'] = [task.strip() for task in tasks if task.strip() and not task.strip().startswith('⧉')]
            result['ide'] = next((task.replace('⧉', '').strip() for task in tasks if task.strip().startswith('⧉')), '')
        elif not result['status']:
            result['status'] = stripped
        else:
            result['notices'] += [part.strip() for part in re.split(r'\s{3,}', stripped) if part.strip()]
    result['notices'] = [item for item in result['notices'] if not re.search(r'paste again to expand', item, re.I)]
    goal = next((GOAL.search(item) for item in result['notices'] if GOAL.search(item)), None)
    if goal:
        result['goal'] = goal[1] or 'active'
        result['notices'] = [item for item in result['notices'] if not GOAL.search(item)]
    transcript(plain[:notice_start], result, visible_keys=visible_keys)
    for item in result['notices'] + [result['status'], result['mode']]:
        if UPDATE.search(item):
            result['update'] = item
            break
    return result


MODES = ('default', 'accept', 'plan', 'auto', 'bypass')
# The exact mode labels Claude Code prints, after parse() drops a trailing '(shift+tab to cycle)'. mode_key also reads
# hook state with them.
MODE_LABELS = {'⏸ manual mode on': 'default', '⏵⏵ accept edits on': 'accept', '⏸ plan mode on': 'plan',
               '⏵⏵ auto mode on': 'auto', '⏵⏵ bypass permissions on': 'bypass'}
# The labels set_mode acts on: each was captured on screen and switched live (server/fixtures/claude_2.1.337_modes).
SWITCH_LABELS = {label: key for label, key in MODE_LABELS.items() if key != 'bypass'}
# Labels mode_screen can also verify, so that Stop can read the row (B1698, server/fixtures/claude_2.1.358_reply_text).
# set_mode presses no key on them.
STOP_LABELS = ('⏵⏵ bypass permissions on', "⏵⏵ don't ask on")
# The newest Claude Code version whose mode labels were captured and switched live.
CHECKED_MODES = '2.1.358'
# The whole mode row as shown: a label, the cycle hint only right after it, then ' · ' parts.
MODE_ROW = re.compile('(?P<label>' + '|'.join(map(re.escape, (*SWITCH_LABELS, *STOP_LABELS))) +
                      r')(?: \(shift\+tab to cycle\))?(?P<rest>(?: · .*)?)')
# The parts seen after the mode row's label in server/fixtures. Counts use the words of subagent_stop.TASK_COUNT, and
# "N background tasks", which 2.1.358 shows for tasks of different kinds, such as a shell and an agent (B1707).
MODE_SUFFIX_ACTIONS = ('esc to interrupt', '← for agents', '↓ to manage', '↓ to resume subagent', 'enter to view tasks',
                       '? for shortcuts', '/plan to plan first', '/tasks to see subagents')
MODE_SUFFIX_COUNT = r'\d+ (?:shells?|monitors?|(?:local |background )?agents?|background tasks)'
MODE_SUFFIX_COUNTS = re.compile(rf'{MODE_SUFFIX_COUNT}(?:, {MODE_SUFFIX_COUNT})*')


def mode_key(mode):
    """Return the key for an exact Claude mode label, or None. No label (older versions) and the hook state values
    'default' and 'dontAsk' mean default."""
    if (mode or '').lower() in ('', 'default', 'dontask'):
        return 'default'
    return MODE_LABELS.get(mode)


def known_mode_suffix(part, clipped):
    """A part after the mode label. clipped: the part ends the row and the row reaches the pane edge, so Claude may
    have cut it with '…', or right after a separator: '1 shell ·', 'esc to interrupt ·…'."""
    if part in MODE_SUFFIX_ACTIONS or MODE_SUFFIX_COUNTS.fullmatch(part):
        return True
    if clipped and part.endswith(' ·') and MODE_SUFFIX_COUNTS.fullmatch(part[:-2]):
        return True
    if clipped and part.endswith(' ·…'):
        return known_mode_suffix(part[:-3], False)
    stem = part.removesuffix('…').rstrip()
    if not clipped or stem == part:
        return False
    if not stem:
        return part == '…'  # no room for even one letter of the part (2.1.353 at 47 columns)
    # The start of a known action, or whole counts then the start of one more.
    if any(action.startswith(stem) for action in MODE_SUFFIX_ACTIONS):
        return True
    count = re.fullmatch(rf'(?:{MODE_SUFFIX_COUNT}, )*\d+(?: (.+))?', stem)
    return count is not None and (count[1] is None or any(
        word.startswith(count[1]) for word in ('shells', 'monitors', 'agents', 'local agents', 'background agents', 'background tasks')))


def _cut_task_count(part, room):
    """Claude 2.1.358 cuts the task counts with no '…' when they are the last part, and can drop whole words:
    "2 background", "1 shell, 1 monito", "1 shell, 1", "1 shell,".
    room: the columns from the row's end to the pane edge. Claude keeps 2 of them free, so only a count that does not
    fit in the rest can be cut."""
    match = re.fullmatch(rf'(?:{MODE_SUFFIX_COUNT}, )*(?P<count>(?P<number>\d+)\D*)', part)
    if not match or room < 0:
        return False
    number, count = match['number'], match['count']
    if count.endswith(','):  # the whole next count is gone: at least " 1 shell"
        return bool(re.fullmatch(MODE_SUFFIX_COUNT, count[:-1])) and len(' 1 shell') > room - 2
    # Only the words seen cut. "background tasks" are of different kinds: at least 2, and never after another count.
    words = {'0': (), '1': ('shell', 'monitor')}.get(number, ('shells', 'monitors'))
    if number not in ('0', '1') and count == part:
        words += ('background tasks',)
    return any(label.startswith(count) and len(label) - len(count) > room - 2
               for label in (f'{number} {word}' for word in words))


def _mode_like(stripped):
    return stripped.startswith(('⏵', '⏸')) or 'shift+tab' in stripped or re.search(r'\bmode on\b', stripped)


QUESTION_OPEN = 'Claude is asking a question. Answer it first, then switch the mode.'
AGENT_VIEW = "A background agent's own chat is open. Go back to the main chat, then switch the mode."


def mode_screen(styled):
    """parse() for the mode switch, which presses Shift+Tab. The input box must pass the shared Claude input box check.
    Under its closing rule every capture has the status rows
    (any number, a custom status line can use several), then exactly one mode row, then only agent rows, one MORE_AGENTS count row
    at their end, and the notices in CLAUDE_FOOTER_NOTICE, which take no key (B1701). The mode row
    must match MODE_ROW as shown, with known parts; only a row that reaches the pane edge (the bottom rule's width) may
    end in a part cut with '…'. A verified row is stored in 'mode_row'; any other shape sets 'mode_problem'.
    set_mode acts only on a verified row with one of SWITCH_LABELS."""
    result = parse(styled)
    if not result['observed']:
        return result
    if claude_question_open(styled):  # the footer still shows, but the dialog takes the keys (B1407)
        result['mode_problem'] = QUESTION_OPEN
        return result
    if claude_footer_focus(styled) == 'agent view':  # keys go to the agent's chat, not the main one (B1704)
        result['mode_problem'] = AGENT_VIEW
        return result
    plain = [ANSI_SGR.sub('', line).rstrip() for line in styled.splitlines()]
    at = input_anchor(plain)
    # The shared input box check (terminal_input.claude_input_box): a top rule, a closing rule as wide, no input or
    # menu hint inside or under the box, and only captured draft rows (empty or indented) inside it. parse() must have
    # read the footer under the same closing rule.
    bottom = claude_input_box_bottom(plain, at, draft_layout=True)
    loose = next((index for index in range(at + 1, len(plain)) if RULE.match(plain[index].strip())), None)
    if bottom is None or loose != bottom:
        result['mode_problem'] = 'Tether cannot verify the Claude input box.'
        return result
    width = terminal_columns(plain[bottom])
    rows = [line for line in plain[bottom + 1:] if CLAUDE_FOOTER_NOTICE.sub('', line).strip()]
    agent = [bool((AGENT.match(line) or AGENT_LOOSE.match(line) or [None] * 3)[2] not in (None, '❯')) for line in rows]
    modes = [index for index, line in enumerate(rows) if not agent[index] and _mode_like(line.strip())]
    if len(modes) > 1:
        result['mode_problem'] = 'The footer shows more than one permission mode row.'
        return result
    if any(RULE.match(line.strip()) for line in rows[:modes[0] if modes else len(rows)]):
        # A border among the status rows: a taller input box or another dialog, not a footer in any capture.
        result['mode_problem'] = 'Tether cannot verify the Claude input box.'
        return result
    under = agent[modes[0] + 1:] if modes else []
    if len(under) > 1 and under[-2] and MORE_AGENTS.fullmatch(rows[-1]):
        under = under[:-1]
    if not all(under):
        extra = next(line.strip() for index, line in enumerate(rows) if index > modes[0] and not agent[index])
        result['mode_problem'] = f'Unknown row under the permission mode: {extra!r}.'
        return result
    if not modes:
        return result
    row = CLAUDE_FOOTER_NOTICE.sub('', rows[modes[0]])      # a notice at the right end, such as "◐ medium · /effort"
    match = MODE_ROW.fullmatch(row.strip())
    if not match:
        if result['mode'] in SWITCH_LABELS:
            result['mode_problem'] = f'Unknown text in the permission mode row: {row.strip()!r}.'
        return result
    parts = match['rest'][3:].split(' · ') if match['rest'] else []
    # Claude 2.1.357 cuts '/plan to plan first' 3 columns before the pane edge; every older cut part ends 2 before it.
    at_edge = 0 <= width - terminal_columns(row) <= 3
    for index, part in enumerate(parts):
        last = index == len(parts) - 1
        if not (known_mode_suffix(part, at_edge and last)
                or last and _cut_task_count(part, width - terminal_columns(row))):
            result['mode_problem'] = f'Unknown text after the permission mode: {part!r}.'
            return result
    result['mode_row'] = row.strip()
    # A last part that is not whole was cut at the pane edge, with or without '…', and can hide the parts after it.
    result['mode_cut'] = bool(parts) and not known_mode_suffix(parts[-1], False)
    return result


def _changed(version, what):
    if version and version != CHECKED_MODES:
        return f'Claude Code {version} may have changed it; Tether checked the modes on {CHECKED_MODES}.'
    if version:
        return f'Tether does not know {what} on Claude Code {version}.'
    return f'A newer Claude Code version may have changed it; Tether checked the modes on {CHECKED_MODES}.'


def unknown_mode(mode, version=None):
    return f'Unknown permission mode {mode!r}. {_changed(version, "this label")} Use the terminal view.'


def set_mode(read, press, target, sleep=time.sleep, tries=6, version=None):
    """Press Shift+Tab until the footer shows the target mode. read() returns mode_screen(); press() sends one Shift+Tab.
    Waits for each press to land, so fast taps on the phone cannot skip past the mode you asked for.
    version: the running Claude Code version, named when a label is unknown."""
    if target not in SWITCH_LABELS.values():
        raise ValueError('Unknown mode.')
    def current_mode():
        result = read()
        mode = result.get('mode')
        # Keys go only to a screen with an exact mode line. No line can be a dialog, an agent bar or a clipped
        # footer: no capture shows a current Claude Code without one.
        if result.get('observed') is False or not mode:
            raise RuntimeError(f"Cannot read the permission mode. {_changed(version, 'this screen')} "
                               'Widen the pane or use the terminal view.')
        if result.get('mode_problem') in (QUESTION_OPEN, AGENT_VIEW):  # not a footer that a new version changed
            raise RuntimeError(result['mode_problem'])
        if result.get('mode_problem'):
            raise RuntimeError(f"{result['mode_problem']} {_changed(version, 'this footer')} Use the terminal view.")
        current = SWITCH_LABELS.get(mode)
        if current is None:
            raise RuntimeError(unknown_mode(mode, version))
        if not result.get('mode_row'):
            # Only mode_screen verifies the whole row as shown.
            raise RuntimeError(f"Cannot read the permission mode. {_changed(version, 'this screen')} "
                               'Widen the pane or use the terminal view.')
        return current

    current = current_mode()
    seen = [current]
    for _ in range(tries):
        if current == target:
            return {'mode': target}
        press()
        for _ in range(12):
            sleep(.15)
            now = current_mode()
            if now != current:
                break
        current = now
        if current in seen:
            break  # went all the way round
        seen.append(current)
    if current == target:
        return {'mode': target}
    if target == 'plan':
        # Claude leaves Plan out of the cycle in a session where /plan opens a sidebar (fullscreen, 110 columns or
        # more at the start). /plan TEXT starts a plan turn there and leaves the mode as it is (B1558).
        # The page shows this on one line until it is opened, so what to do comes first.
        raise RuntimeError('Send /plan and your task instead, for example /plan fix the login bug. '
                           'This Claude session has no Plan mode to switch to.')
    raise RuntimeError(f'{target.capitalize()} mode is not offered in this session. Modes found: {", ".join(seen)}.')


AGY_MODES = ('auto', 'plan', 'default', 'accept-edits')
AGY_CHECKED_MODES = '1.6.7'


def antigravity_mode_screen(styled):
    """Read Antigravity CLI's active permission mode from a verified idle or working composer screen (agy 1.6.3).

    A narrow pane drops the mode from the footer. Then the grey hint in the empty input box names auto, plan and
    accept-edits. Default has no hint, and neither has a session that still starts, so an empty box proves no mode.
    `composer` marks a verified composer that shows no status at all: Shift+Tab can only change the mode there.
    """
    from terminal_input import (AGY_BUSY_HINT, AGY_KNOWN_EFFORTS, AGY_ORCHESTRATOR_STATUS, AGY_QUEUE_FOOTERS,
                                AGY_TASKS_STATUS, _antigravity_composer, _antigravity_has_queue_row,
                                _antigravity_working_above, antigravity_hint_mode, antigravity_input_box, approval)

    unread = {'observed': False, 'mode': ''}
    plain = ANSI_SGR.sub('', styled)
    if approval(plain, agent='antigravity'):
        return unread
    rows = [line.rstrip() for line in plain.splitlines()]
    if antigravity_input_box(rows, busy_ok=True) is None:
        return unread
    box = _antigravity_composer(rows)
    if box is None:
        return unread
    start, _, footer_row = box
    working = _antigravity_working_above(rows, start)
    queued = _antigravity_has_queue_row(rows, start)
    if footer_row.startswith(AGY_BUSY_HINT):
        if working is not True or queued:
            return unread
        rest = footer_row[len(AGY_BUSY_HINT):]
    elif footer_row.startswith(AGY_QUEUE_FOOTERS):
        if not queued:
            return unread
        rest = next(footer_row[len(hint):] for hint in AGY_QUEUE_FOOTERS if footer_row.startswith(hint))
    elif working is not False or queued:
        return unread
    elif footer_row.startswith('? for shortcuts'):
        rest = footer_row[len('? for shortcuts'):]
    else:
        rest = footer_row
    if rest and not rest.startswith('  '):
        return unread
    status = rest.strip()
    tasks = AGY_TASKS_STATUS.fullmatch(status)
    base = tasks[1] if tasks else status
    parts = [part.strip() for part in base.split(' · ')]
    if base in AGY_ORCHESTRATOR_STATUS or len(parts) == 2 and parts[0] and parts[1] in AGY_KNOWN_EFFORTS:
        return {'observed': True, 'mode': 'default'}
    if (' · '.join(parts[1:]) in AGY_ORCHESTRATOR_STATUS
            or len(parts) == 3 and parts[1] and parts[2] in AGY_KNOWN_EFFORTS):
        if parts[0] in ('auto', 'plan', 'accept-edits'):
            return {'observed': True, 'mode': parts[0]}
        return {'observed': True, 'mode': '', 'mode_problem': f'Unknown Antigravity mode {parts[0]!r}.'}
    if status:
        return unread  # Not a status that Tether knows.
    if mode := antigravity_hint_mode(styled):
        return {'observed': True, 'mode': mode}
    return {**unread, 'composer': True}


def wait_antigravity_modes(read, sleep=time.sleep, now=time.monotonic, hold=3, limit=8):
    """Wait until a session that just started has its modes. Presses nothing.

    agy 1.6.3 shows its composer first, then a footer that reads as default, and up to 2 seconds later it adds auto to
    the Shift+Tab cycle and moves itself there. So auto on the screen, or any mode for `hold` seconds, means it is ready.
    """
    end = now() + limit
    mode = since = None
    while now() < end:
        seen = read().get('mode') or None
        if seen == 'auto':
            return
        if seen != mode:
            mode, since = seen, now()
        elif mode and now() - since >= hold:
            return
        sleep(.15)


def set_antigravity_mode(read, press, target, sleep=time.sleep, tries=6):
    """Press Shift+Tab until Antigravity's verified screen shows target mode (agy 1.6.3).

    A refusal must not leave another mode on, because accept-edits and auto approve by themselves. The modes form a
    ring, so a target that never shows ends where the switch began. A verified composer that hides its mode does not
    stop the ring; every other unreadable screen does.
    """
    if target not in AGY_MODES:
        raise ValueError('Unknown mode.')
    checked = f'Tether checked modes on Antigravity CLI {AGY_CHECKED_MODES}. Use the terminal view.'
    result = read()
    if result.get('mode_problem'):
        raise RuntimeError(f"{result['mode_problem']} {checked}")
    if result.get('composer'):
        raise RuntimeError('Cannot read Antigravity’s mode from the screen, so Tether did not change it. The pane may be '
                           f'too narrow to show it, or Antigravity may still be starting. {checked}')
    if not result.get('observed'):
        raise RuntimeError('Cannot read Antigravity’s mode from the screen. An Antigravity update may have changed it; '
                           + checked)
    start = current = result.get('mode')
    if start not in AGY_MODES:
        raise RuntimeError(f'Unknown Antigravity mode {start!r}. {checked}')
    if start == target:
        return {'mode': target}

    moved = ' Tether had already pressed Shift+Tab, so the mode may have changed. Check it in the terminal.'
    seen, unseen = [start], ''
    for _ in range(tries):
        press()
        for _ in range(12):
            sleep(.15)
            try:
                result = read()
            except RuntimeError as error:
                error.args = (str(error) + moved,)
                raise
            mode = result.get('mode')
            if mode in AGY_MODES and mode != current:
                break
        if mode not in AGY_MODES:
            if not result.get('composer') and not result.get('mode_problem'):
                raise RuntimeError('Cannot read Antigravity’s mode from the screen.' + moved + ' ' + checked)
            current = None
            unseen = result.get('mode_problem') or unseen or (
                f'Tether cannot see {target} mode in this pane. Make the pane wider and try again.')
            continue
        if mode == target:
            return {'mode': target}
        if mode == start and current != start:
            reason = unseen or (f'Antigravity does not offer {target} mode in this session now. '
                                f'Modes found: {", ".join(seen)}.')
            raise RuntimeError(f'{reason} The mode is still {start}.')
        current = mode
        if mode not in seen:
            seen.append(mode)
    if current == start:
        raise RuntimeError(f'Antigravity did not react to Shift+Tab. The mode is still {start}. {checked}')
    raise RuntimeError(f'Tether could not switch to {target} mode or back to {start}.' + moved)


def card_actions(lines, start):
    """Read every adjacent action row, including continuations of a wrapped label."""
    choices, end = [], start
    while end < len(lines):
        row = lines[end]
        if re.match(r'\s*\d:\s', row):
            choices += [(key, label.strip()) for key, label in CHOICE.findall(row.strip())]
        elif choices and row.startswith('  ') and row.strip() and not notice_line(row):
            key, label = choices[-1]
            choices[-1] = (key, label + row.strip())
        else:
            break
        end += 1
    return choices, end


def action_prefix(choices, state):
    # Ignore spaces at physical wraps; only the final visible label may be truncated.
    expected = CARD_KEYS[state]
    if not choices or len(choices) > len(expected):
        return False
    for index, ((key, label), (wanted_key, wanted_label)) in enumerate(zip(choices, expected)):
        label = re.sub(r'\s+', '', label).removesuffix('…')
        wanted_label = re.sub(r'\s+', '', wanted_label)
        if key != wanted_key or not label or (wanted_label != label and
                (index != len(choices) - 1 or not wanted_label.startswith(label))):
            return False
    return True


def heads_up(lines, *, visible_keys=False):
    """One ✦ card from Claude Code's suggestion feature, in any state:
    offer (Learn more / Knew this already / Dismiss), making ("Making your page…", no keys), ready (a page link),
    explained (sections under the headline), asked, failed ("Couldn't …" with 0: OK).
    The card must be the last thing above the input box; an older card higher up is history, not a question."""
    title, body, detail, options, more, end, in_detail = lines[0][2:].strip(), [], [], [], 0, len(lines), False
    inline = re.search(r'(?:\s+·)?\s+(?=\d:\s)', title)  # "Couldn't write that page · 0: OK"
    if inline:
        title, options = title[:inline.start()], [{'key': k, 'label': v.strip()} for k, v in CHOICE.findall(title[inline.end():])]
        lines = lines[:1]
    for offset, follow in enumerate(lines[1:], 1):
        if re.match(r'\s*\d:\s', follow):
            choices, end = card_actions(lines, offset)
            options = [{'key': key, 'label': label} for key, label in choices]
            break
        found = UP_MORE.match(follow) or MORE.match(follow)
        if found:
            more, end = int(found[1]), offset + 1
            break
        if notice_line(follow) or (follow.strip() and not follow.startswith('  ')):
            end = offset
            break
        if not follow.strip():
            in_detail = True  # the headline ends at the first blank line; sections follow
            if detail and detail[-1]:
                detail.append('')
            continue
        if in_detail and detail and detail[-1] and follow.startswith('    '):
            detail[-1] += ' ' + follow.strip()  # a wrapped bullet
        else:
            (detail if in_detail else body).append(follow.strip())
    rest = lines[end:]
    if any(line.strip() and not notice_line(line) and not MORE.match(line) and not UP_MORE.match(line) for line in rest):
        return None
    scroll = next((UP_MORE.match(line) or MORE.match(line) for line in rest if UP_MORE.match(line) or MORE.match(line)), None)
    if scroll:
        more = int(scroll[1])
    head = ' '.join([title] + body)
    state = ('making' if head.startswith(('Making your page', 'One moment')) else 'ready' if head.startswith('Learning page ready')
             else 'failed' if head.startswith(('Couldn', 'Not published')) else 'explained' if detail else 'offer')
    if options and state in CARD_KEYS:
        choices = [(option['key'], option['label']) for option in options]
        if state == 'offer' and action_prefix(choices, 'explained'):
            state = 'explained'
        if not action_prefix(choices, state):
            return None
        if visible_keys:
            # A clipped label or missing row can describe the card, but cannot authorize a key.
            options = [{'key': key, 'label': label} for (key, label), (_, shown) in zip(CARD_KEYS[state], choices)
                       if re.sub(r'\s+', '', label) == re.sub(r'\s+', '', shown)]
        else:
            options = [{'key': key, 'label': label} for key, label in CARD_KEYS[state]]
    elif visible_keys:
        options = options if state == 'failed' and options == [{'key': '0', 'label': 'OK'}] else []
    if not visible_keys and not options and more and state in CARD_KEYS:
        options = [{'key': key, 'label': label} for key, label in CARD_KEYS[state]]
    link = URL.search(' '.join([head] + detail))
    while detail and not detail[-1]:
        detail.pop()
    if not options and state not in ('making', 'failed'):
        return None
    return {'text': head, 'state': state, 'detail': detail, 'url': link[0].rstrip('.,)') if link else None, 'more': more, 'options': options}


def transcript(plain, result, *, visible_keys=False):
    """The live part of the screen above the input: the spinner, a running tool call and a Heads up card."""
    lines = plain[-40:]
    skip_to = 0
    for index, line in enumerate(lines):
        spinner = SPINNER.match(line)
        if spinner:
            result['spinner'] = {'verb': spinner[1], 'detail': spinner[2]}
        if index >= skip_to:
            found = running_tool(lines, index)
            if found:
                result['running'], skip_to = found
        denied = DENIED.search(line)
        if denied:
            reason = next((more.strip()[len('Reason:'):].strip() for more in lines[index + 1:index + 3] if more.strip().startswith('Reason:')), '')
            result['denied'] = {'text': denied[0], 'reason': reason}
    # Card headlines can remain visible above a long explanation. Tools still use only the last 40 rows.
    for index, line in enumerate(plain):
        if HEADS_UP.match(line):
            card = heads_up(plain[index:], visible_keys=visible_keys)
            if card:
                result['heads_up'] = card
    if not result['heads_up'] and not visible_keys:
        result['heads_up'] = clipped_card(plain)
    # A finished run leaves no spinner with an ellipsis, so a stale "Running" line is dropped with it.
    if not result['spinner']:
        result['running'] = None
        result['denied'] = None



def running_tool(lines, index):
    """A running tool call that starts at lines[index]: its title, time and command, and the index after its title.
    A narrow pane wraps the title ("● Testing the wrapper with no" / "  output · 19s"), so up to two more lines join it.
    A permission note ("⎿  1 action not run · permission denied") can come before the "⎿  $ command" line."""
    line = lines[index]
    call = CALL.match(line)
    if call:
        return running_call(lines, index, call)
    if not (line.startswith('● ') or (line.startswith('  ') and len(line) > 2 and line[2] != ' ' and (not index or not lines[index - 1].strip()))):
        return None
    head, end = line, index + 1
    while not RUNNING.match(head) and end < min(len(lines), index + 3) and lines[end].startswith('  ') and lines[end][2:3].strip() and '⎿' not in lines[end]:
        head += ' ' + lines[end].strip()
        end += 1
    running = RUNNING.match(head)
    if not running or end >= len(lines) or not lines[end].lstrip().startswith('⎿'):
        return None
    notes = [at for at in range(end, min(len(lines), end + 6)) if lines[at].lstrip().startswith('⎿')]
    at = next((at for at in notes if lines[at].split('⎿', 1)[1].strip().startswith('$')), notes[0])
    command = lines[at].split('⎿', 1)[1].strip()
    # A long command wraps onto indented lines below; join up to two of them, stopping at Claude's own hints.
    for more in lines[at + 1:at + 3]:
        if not more.startswith('    ') or not more.strip() or more.strip().startswith(('(ctrl+', '⎿', 'Reason:')):
            break
        command += ' ' + more.strip()
    return {'title': running[1], 'elapsed': running[2], 'command': command.removeprefix('$').strip()}, end


def running_call(lines, index, call):
    """The call shape: "● Bash(command" (wrapped onto indented lines, ending in ")"), "⎿  output", then a time line
    "(6s)" or "(1m 43s · timeout 8m 20s)". Only a running call has the time line."""
    command, end = call[2], index + 1
    while end < min(len(lines), index + 6) and lines[end].startswith('      ') and not command.endswith(')'):
        command += ' ' + lines[end].strip()
        end += 1
    if not command.endswith(')') or end >= len(lines) or not lines[end].lstrip().startswith('⎿'):
        return None
    for at in range(end, min(len(lines), end + 12)):
        if not lines[at].strip() or (at > end and not lines[at].startswith('    ')):
            return None
        elapsed = CALL_TIME.match(lines[at])
        if elapsed:
            return {'title': call[1], 'elapsed': elapsed[1], 'command': command[:-1].strip()}, end
    return None


UP_MORE = re.compile(r'^\s*↑ (\d+) more\b')


def clipped_card(lines):
    """An explained ✦ card taller than the screen: Claude Code scrolls it, so the ✦ headline is gone and a
    "↑ N more" line sits under the keys. Keep the visible part; card_note adds the full text from the store."""
    # Right-aligned notices ("2% until auto-compact") can sit between the card and the input box.
    rows = [(at, line) for at, line in enumerate(lines) if line.strip() and not notice_line(line)]
    if not rows:
        return None
    last = len(rows) - 1
    above = UP_MORE.match(rows[last][1])
    tail = rows[last][0] if above else len(lines)
    end = next((at for at, row in reversed(rows[:last] if above else rows) if re.match(r'\s*\d:\s', row)), None)
    if end is None:
        return None
    # Walk back to the first row of the same action block.
    while end and lines[end - 1].strip() and lines[end - 1].startswith('  ') and not notice_line(lines[end - 1]):
        end -= 1
    while end < tail and not re.match(r'\s*\d:\s', lines[end]):
        end += 1
    choices, after = card_actions(lines, end)
    if any(line.strip() and not notice_line(line) for line in lines[after:tail]):
        return None
    # A narrow pane drops the keys that do not fit ("0: Dismiss"), so the visible keys need only start the list.
    if not action_prefix(choices, 'explained'):
        return None
    choices = CARD_KEYS['explained']
    start = end
    while start and not (lines[start - 1].strip() and not lines[start - 1].startswith('  ')):
        start -= 1
    detail = []
    for follow in lines[start:end]:
        text = re.sub(r'\s+\[[-+]\]$', '', follow.strip())  # the collapse toggle at the right edge
        if not text:
            if detail and detail[-1]:
                detail.append('')
        elif follow.startswith('    ') and detail and detail[-1]:
            detail[-1] += ' ' + text  # a wrapped bullet
        else:
            detail.append(text)
    while detail and not detail[-1]:
        detail.pop()
    return {'text': 'Heads up', 'state': 'explained', 'detail': detail, 'url': None, 'more': int(above[1]) if above else 0,
            'options': [{'key': key, 'label': label.strip()} for key, label in choices], 'clipped': True}


CARD_STORE = Path.home() / '.claude' / 'plugins' / 'store'


def card_note(card, thread, store=None, *, screen=''):
    """Add the full explanation of an explained ✦ card, from Claude Code's own store (read-only), and the note that
    "Chat in main session" would put in the input box: the screen shows only part of a long explanation."""
    fragment = False
    if not card and screen:
        plain = [ANSI_SGR.sub('', line).rstrip() for line in screen.splitlines()]
        at = input_anchor(plain)
        rows = [row for row in plain[:at - 1] if row.strip() and not notice_line(row)] if at is not None else []
        fragment = bool(rows and (UP_MORE.match(rows[-1]) or (re.match(r'^\s*1:\s+U', rows[-1])
            and action_prefix(CHOICE.findall(rows[-1].strip()), 'explained'))))
    if not thread or (not card and not fragment) or (card and card.get('state') != 'explained'):
        return card
    for path in sorted((store or CARD_STORE).glob('cc-plugin-you-should-know_*.json')):
        try:
            sessions = json.loads(path.read_text()).get('sessions') or []
        except (OSError, ValueError, AttributeError):
            continue
        entry = next((item for item in sessions if isinstance(item, dict) and item.get('id') == thread), None)
        view = (entry or {}).get('view')
        if not isinstance(view, dict) or view.get('kind') != 'explained' or not isinstance(view.get('text'), str):
            continue
        line = view.get('line') or ''
        if not card:
            card = {'text': 'Heads up', 'state': 'explained', 'detail': [], 'url': None, 'more': 0,
                    'options': [{'key': key, 'label': label} for key, label in CARD_KEYS['explained']], 'clipped': True}
        if card.get('clipped'):
            card = dict(card, text=f"{entry.get('tag') or 'Heads up'} · {line}")
        elif line[:40] not in card['text']:
            continue  # the store moved on to another card
        quoted = '\n'.join('>' if not row else '> ' + row for row in f"{entry.get('tag') or 'Heads up'} · {line}\n\n{view['text'].strip()}".split('\n'))
        return dict(card, full=view['text'].strip(), note=f'Here is a note offered by a side agent:\n\n{quoted}\n\n')
    return card

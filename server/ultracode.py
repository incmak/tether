"""Claude's Ultracode: read whether it is on, and prove a change of it. It lasts for one session: a resume turns it off.

Proof comes only from the records that Claude itself writes (fixtures of 2.1.358 in test_ultracode.py), or from the word in
the top border of the prompt box. Everything else is unknown, never off.
"""
from datetime import datetime
import json
import os
import re
import subprocess
import time

import agents
import claude_probe
import footer
import model_picker
import terminal_input

SINCE = '2.1.284'
PLAIN_BORDER_SINCE = '2.1.358'  # checked live: a border without the word means off
HIDDEN = 'Not known: Tether cannot see the prompt box in the terminal.'
SEARCH = 32 * 1024 * 1024  # bytes of a transcript that the first read searches from its end
WAIT, POLL = 6, 0.2  # seconds
CHANGED = re.compile(r'(?:Set effort level to .* · )?Ultracode (on|off)\b.*')
_last = {}  # transcript -> (bytes read, (time in ms, on) of its last change or None)


def _change(raw):
    """(time in ms, on, receipt text) when this transcript line is Claude's own record of a change, else None.
    on is None after another model or effort change: the records do not say what that did to Ultracode."""
    if not any(word in raw for word in (b'ultra_effort_', b'Ultracode o', b'>Set model to ', b'>Set effort level to ')):
        return None
    try:
        record = json.loads(raw)
        at = int(datetime.fromisoformat(record['timestamp'].replace('Z', '+00:00')).timestamp() * 1000)
        if record.get('type') == 'attachment':
            on = {'ultra_effort_enter': True, 'ultra_effort_exit': False}.get(record['attachment']['type'])
            return None if on is None else (at, on, '')
        text = model_picker.claude_receipt_output(record, 'effort') or ''
    except (ValueError, TypeError, KeyError, AttributeError):
        return None
    if match := CHANGED.fullmatch(text):
        return at, match[1] == 'on', text
    return (at, None, '') if (text or model_picker.claude_receipt_output(record) or '').startswith('Set ') else None


def _lines(path, start):
    """The complete lines from start on, and the offset after them."""
    with open(path, 'rb') as stream:
        stream.seek(start)
        data = stream.read()
    end = data.rfind(b'\n') + 1
    return data[:end].splitlines(), start + end


def _recorded(path):
    """(time in ms, on) of the last change in the transcript, or None. Each call reads only what is new."""
    try:
        size = os.path.getsize(path)
        done, found = _last.get(path, (0, None))
        if size < done:
            done, found = 0, None
        lines, end = _lines(path, max(done, size - SEARCH))
    except (OSError, TypeError):  # a new chat has no file yet
        return None
    found = next((change[:2] for raw in reversed(lines) if (change := _change(raw))), found)
    _last[path] = end, found
    return found


def _border(entry, screen):
    """While Ultracode is on, the top border of the prompt box ends in the word. A chat name takes its place."""
    lines = screen.splitlines()
    bounds = terminal_input._claude_composer_bounds(lines, footer.input_anchor(lines))
    if bounds is None:
        return None, HIDDEN
    top = lines[bounds[0]].strip()
    if re.fullmatch('─+ ultracode ─+', top) and (entry.get('agent_name') or '').strip().lower() != 'ultracode':
        return True, ''
    if not top.strip('─') and not claude_probe.older(entry.get('agent_version') or '0.0.0', PLAIN_BORDER_SINCE):
        return False, ''
    return None, 'Not known: Claude does not show it for this chat.'


def refusal(entry, efforts=None):
    """Why this tab has no Ultracode, or ''. efforts: the levels of its model, None when the model is not known."""
    if claude_probe.older(entry.get('agent_version'), SINCE):
        return f'Ultracode needs Claude Code {SINCE} or later.'
    return 'This model has no Ultracode.' if efforts is not None and 'xhigh' not in efforts else ''


def state(entry, read_screen):
    """{'supported', 'state': on, 'reason'}. An unknown state is None, with the reason. read_screen is called only when no
    record of this process tells."""
    on, reason = _state(entry, read_screen)
    return {'supported': True, 'state': on, 'reason': reason}


def _state(entry, read_screen):
    found = _recorded(entry.get('transcript'))
    try:
        if found and found[1] is not None and found[0] >= agents.started_ms(entry['process_start']):
            return found[1], ''
    except (KeyError, TypeError, ValueError, OSError):
        pass  # start time not known: the record can be from before a resume
    try:
        return _border(entry, read_screen())
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return None, HIDDEN


def mark(entry):
    """Where the transcript ends now. Take it just before the command is typed."""
    path = entry.get('transcript')
    if not path or entry.get('pending_conversation'):
        raise model_picker.PickerError('This chat has no transcript yet, so Tether cannot prove the change. Send a message first.')
    try:
        offset = os.path.getsize(path)
    except FileNotFoundError:
        offset = 0
    return path, offset, int(time.time() * 1000)


def receipt(marked, on, sleep=time.sleep):
    """Claude's own words for the change after the mark, or None after WAIT seconds."""
    path, offset, since = marked
    deadline = time.monotonic() + WAIT
    while True:
        try:
            lines, offset = _lines(path, offset)
        except OSError:
            lines = []
        for change in filter(None, map(_change, lines)):
            if change[0] >= since and change[1] == on and change[2]:
                return change[2]
        if time.monotonic() >= deadline:
            return None
        sleep(POLL)

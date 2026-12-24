"""Interpret Teams card replies and apply call commands through injected collaborators."""
from dataclasses import dataclass
from datetime import datetime, time as wall_time, timedelta
import json
import os
import re
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import tether_zone
from urgent_call import DEFAULT_SETTINGS, DND_MAX

DEFAULT_WORKER_URL = 'http://127.0.0.1:7688'
ACTIONS = ('snooze', 'dnd', 'stop_today', 'calls_on', 'answer', 'unsure')
BYPASS = re.compile(r'^(?:send|agent):', re.IGNORECASE)
UNTIL_QUESTION = 'Until when? For example: no calls for 3 hours.'
# The worker refuses control characters and long questions; a refusal would skip the command check.
CONTROL = re.compile(r'[\x00-\x08\x0b-\x1f\x7f\ud800-\udfff]')
MAX_QUESTION = 600
SEND_HINT = "Or reply 'send: <your text>' to send it to the tab."
DEFAULT_QUESTION = ("Do you want me to change calls, or send this to the agent? "
                    "Reply 'send: <your text>' to send it.")


class BrainDown(Exception):
    """The worker returned no usable result. Its details can contain private text."""


class BrainBusy(BrainDown):
    """The worker could not acquire the brain lock in time."""


@dataclass(frozen=True)
class Command:
    action: str
    until: float | None = None  # Unix seconds
    question: str | None = None
    answer_text: str | None = None  # override only for a bypass
    local_now: datetime | None = None


def _response(value):
    if not isinstance(value, dict) or value.get('action') not in ACTIONS:
        raise BrainDown('Invalid command response.')
    action = value['action']
    if action in ('snooze', 'dnd') and 'minutes' in value:
        # The worker gives a span as minutes or an end as a local ISO time (call_worker.decision_schema).
        if type(value['minutes']) is not int or not 1 <= value['minutes'] <= 1440 or 'until' in value:
            raise BrainDown('Invalid command response.')
    if action == 'unsure' and 'question' in value and not isinstance(value['question'], str):
        raise BrainDown('Invalid command response.')
    return value


def classify(text, now_local_iso, question='', *, url=None):
    """question: what the card asked, so a bare "Yes" reads as its answer.
    Allow time for the brain lock and the command decision."""
    base = url or os.environ.get('TETHER_CALL_WORKER_URL') or DEFAULT_WORKER_URL
    question = CONTROL.sub(' ', question)[:MAX_QUESTION]
    try:
        request = Request(base.rstrip('/') + '/command',
                          data=json.dumps({'question': question, 'now_local': now_local_iso, 'text': text}).encode(),
                          headers={'Content-Type': 'application/json'}, method='POST')
        try:
            with urlopen(request, timeout=8) as response:
                return _response(json.loads(response.read(4096)))
        except HTTPError as exc:
            with exc:
                if exc.code == 503 and json.loads(exc.read(4096)).get('busy') is True:
                    raise BrainBusy('Command worker busy.') from None
            raise
    except BrainBusy:
        raise
    except Exception:
        raise BrainDown('Command worker unavailable.') from None


def _parse_until(value, zone):
    if not isinstance(value, str) or ('T' not in value and ' ' not in value):
        return None
    try:
        until = datetime.fromisoformat(value)
        if until.tzinfo is None:
            return tether_zone.wall_times(until, zone)[-1]
        return until.timestamp()
    except (ValueError, OSError, OverflowError):
        return None


def _next_day_start(local, start):
    day = local.date()
    daytime = wall_time.fromisoformat(start)
    while True:
        until = tether_zone.wall_times(datetime.combine(day, daytime), local.tzinfo)[-1]
        if until > local.timestamp():
            return until
        day += timedelta(days=1)


def interpret(text, *, now, zone, classify, question=''):
    match = BYPASS.match(text)
    if match:
        return Command('answer', answer_text=text[match.end():].lstrip())
    if len(text) > 200 or text.splitlines() != [text] or '```' in text or '~~~' in text:
        return Command('answer')
    local = datetime.fromtimestamp(now, zone)
    try:
        result = _response(classify(text, local.isoformat(), question))
    except BrainBusy:
        raise
    except Exception:
        raise BrainDown('Command worker unavailable.') from None

    action = result['action']
    if action in ('snooze', 'dnd'):
        if 'minutes' in result:
            until = now + result['minutes'] * 60
        elif action == 'snooze' and 'until' not in result:
            until = now + 120 * 60
        else:
            until = _parse_until(result.get('until'), zone)
        if until is not None and now < until <= now + DND_MAX:
            return Command(action, until=until, local_now=local)
        return Command('unsure', question=UNTIL_QUESTION)
    if action == 'stop_today':
        return Command(action, until=_next_day_start(local, DEFAULT_SETTINGS['day_start']), local_now=local)
    if action == 'unsure':
        asked = result.get('question', '').strip()
        return Command(action, question=f'{asked} {SEND_HINT}' if asked else DEFAULT_QUESTION)
    return Command(action)


def _format_until(until, local_now):
    local = datetime.fromtimestamp(until, local_now.tzinfo)
    return local.strftime('%H:%M') + (' tomorrow' if local.date() != local_now.date() else '')


def execute(command, target, *, planner, attention, settings):
    """Apply a non-answer command and return the card result."""
    action, until = command.action, command.until
    if action == 'unsure':
        return {'result': 'question', 'reason': command.question}
    if action == 'snooze':
        if not target.get('ask_id'):
            return {'result': 'failed', 'reason': 'This card is too old to snooze. Snooze in Tether.'}
        ask = attention.act(target['pane'], target['thread'], 'snooze', ask_id=target['ask_id'],
                            seconds=round(until - command.local_now.timestamp()))
        if not ask:
            return {'result': 'failed', 'reason': 'That ask is gone.'}
        reason = f"Snoozed until {_format_until(ask['snoozed_until'], command.local_now)}."
    elif action in ('dnd', 'stop_today', 'calls_on'):
        if planner is None:
            return {'result': 'failed', 'reason': 'Urgent calls are off.'}
        if action == 'calls_on':
            planner.calls_back_on()
            reason = 'Calls are back on.'
        else:
            if action == 'stop_today':
                start = settings.get('day_start', DEFAULT_SETTINGS['day_start'])
                if start != DEFAULT_SETTINGS['day_start']:
                    until = _next_day_start(command.local_now, start)
                # A fall-back day can put the next daytime start over 24 elapsed hours away (Q20).
                until = min(until, command.local_now.timestamp() + DND_MAX)
            planner.set_dnd(until)
            reason = f'No calls until {_format_until(until, command.local_now)}.'
    else:
        raise ValueError('Only call commands can be executed.')
    return {'result': 'command', 'reason': reason}

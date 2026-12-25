"""Claude: what a tab does, which model it uses and what waits in its queue. Package P2."""
import re
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Literal

from v2 import codec
from v2.codec import Obj
from v2.facts import EMPTY, Ask, Facts, newest
from v2.types import (Act, Action, Context, Controls, Fact, Held, Idle, Known, Model, Post, Turn, Unknown, Unsupported,
                      Working)
from v2.v1 import FAULTS, V1, Entry, delivered

INTERRUPTED = ('[Request interrupted by user]', '[Request interrupted by user for tool use]')
TASK = '<task-notification>'
# User records that start no turn. After a task report the answer of Claude starts it.
LOCAL = ('<system-reminder>', '<local-command', '<command-name>', '<bash-', TASK)
MODES = {'default': 'Manual', 'accept': 'Accept edits', 'plan': 'Plan', 'auto': 'Auto'}
ENDS: Mapping[str, Literal['limit', 'signed_out']] = {
    'rate_limit': 'limit', 'billing_error': 'limit', 'account_on_hold': 'limit', 'authentication_failed': 'signed_out'}
SEARCH = 32 * 1024 * 1024            # bytes of a transcript that are searched for the last state of Ultracode
ANSI = re.compile(r'\x1b\[[0-9;]*m')
PASTED = re.compile(r'\n?</?pasted_content\b[^>]*>\n?')
MODEL = re.compile(r'(?:Set model to|Kept model as) (.+?)(?: \(default\))?'
                   r'(?:$| for this session only| and saved as)(?:.* with (extra high|\w+) effort)?')
EFFORT = re.compile(r'(?:Set effort level to|Ultracode o.*Effort stays) (\w+)')
ULTRACODE = re.compile(r'(?:Set effort level to .* · )?Ultracode (on|off)\b')


def said(source: Obj, key: str = 'content') -> str:
    """The words of a message: a string, or the text blocks of a list."""
    return source.text(key) or '\n'.join(part.text('text') for part in source.items(key) if part.text('type') == 'text')


def tidy(text: str) -> str:
    return PASTED.sub('\n', text).strip()


def line(text: str) -> str:
    return ' '.join(ANSI.sub('', text).split())[:300]


def receipt(record: Obj) -> str:
    """The text of a slash-command receipt, or ''. facts() and controls.py share it."""
    text = record.text('content') if record.text('subtype') == 'local_command' else said(record.obj('message'))
    head, tag, rest = text.partition('<local-command-stdout>')
    return line(rest.partition('</local-command-stdout>')[0].replace('`', '')) if tag and not head.strip() else ''


def facts(before: Facts, record: Obj) -> Facts:
    """Pure fold of one transcript record. Runs for every tab."""
    match record.text('type'), record.text('subtype'):
        case 'user', _:
            return _prompted(before, record)
        case 'assistant', _:
            return _replied(before, record)
        case 'attachment', _:
            return _attached(before, record)
        case 'queue-operation', _:
            return replace(before, queue=_queued(before.queue, record))
        case 'system', 'local_command':
            return _changed(before, record)
        case 'system', 'turn_duration' if isinstance(before.turn, Working):
            return replace(before, turn=Idle(_at(record), 'done'))
        case _:
            return before


def _at(record: Obj) -> float:
    return codec.stamp(record.text('timestamp'))


def _prompted(before: Facts, record: Obj) -> Facts:
    text = said(record.obj('message')).strip()
    if text in INTERRUPTED:
        return replace(before, turn=Idle(_at(record), 'stopped'))
    if text.startswith('<local-command-stdout>'):
        return _changed(before, record)
    hidden = record.flag('isMeta') and not record.has('origin') and not record.has('turnOrigin')
    if not text or hidden or record.flag('isCompactSummary') or text.startswith(LOCAL):
        return before
    return replace(before, turn=Working(_at(record)))


def _replied(before: Facts, record: Obj) -> Facts:
    message, at, turn = record.obj('message'), _at(record), before.turn
    if record.flag('isApiErrorMessage'):
        return replace(before, turn=Idle(at, ENDS.get(record.text('error'), 'failed'), line(said(message))))
    if message.text('model') == '<synthetic>':
        return before
    match message.text('stop_reason'):
        case 'end_turn' | 'stop_sequence' | 'refusal':
            turn = Idle(at, 'done')
        case 'tool_use' if not isinstance(turn, Working):
            turn = Working(at)
    return replace(before, turn=turn, model=Known(message.text('model').removesuffix('[1m]'), at),
                   effort=Known(record.text('effort'), at) if record.has('effort') else before.effort)


def _attached(before: Facts, record: Obj) -> Facts:
    attachment = record.obj('attachment')
    match attachment.text('type'):
        case 'ultra_effort_enter' | 'ultra_effort_exit' as change:
            return replace(before, ultracode=Known(change == 'ultra_effort_enter', _at(record)))
        case 'hook_blocking_error' if attachment.text('hookEvent') == 'Stop':       # Claude goes on after its last word
            return replace(before, turn=Working(_at(record)))
        case _:
            return before


def _queued(queue: tuple[str, ...], record: Obj) -> tuple[str, ...]:
    text = record.text('content')
    match record.text('operation'):
        case 'enqueue':
            return (*queue, text)
        case 'dequeue':         # a prompt goes before the reports of background tasks
            gone = next((i for i, waiting in enumerate(queue) if not waiting.lstrip().startswith(TASK)), 0)
        case 'remove' if text in queue:
            gone = queue.index(text)
        case 'popAll':
            return ()
        case _:
            return queue
    return queue[:gone] + queue[gone + 1:]


def ultracode_before(path: str, end: int) -> Fact[bool]:
    """Its last record in front of the part of the transcript that v2 reads. After /clear there is none."""
    floor = max(0, end - SEARCH)
    with open(path, 'rb') as stream:
        stream.seek(floor)
        lines = (stream.read(end - floor) + stream.readline()).split(b'\n')
    for text in reversed(lines[1:] if floor else lines):
        if b'ultra_effort_' in text or b'Ultracode o' in text:
            found = facts(EMPTY, codec.parse(text)).ultracode
            if isinstance(found, Known):
                return found
    return Unknown('This chat has no record of it', 0.0)


def _changed(before: Facts, record: Obj) -> Facts:
    """What a receipt proves. It gives the model's name, not its id: controls() finds the id."""
    text, at = receipt(record), _at(record)
    if model := MODEL.match(text):
        before = replace(before, model=Known(model[1], at),
                         effort=Known(model[2].replace('extra high', 'xhigh'), at) if model[2] else before.effort)
    if effort := EFFORT.match(text):
        before = replace(before, effort=Known(effort[1], at))
    if ultracode := ULTRACODE.match(text):
        before = replace(before, ultracode=Known(ultracode[1] == 'on', at))
    return before


def _hook(v1: V1, tab: Entry) -> Obj:
    """The state that Tether's hook wrote. Empty before the first hook of a conversation."""
    try:
        return v1.hook_state(tab.thread)
    except FAULTS:
        return Obj(None)


def live(v1: V1, tab: Entry, facts: Facts, now: float) -> Facts:
    """Adds the cheap outside sources with newest()."""
    status, hook = v1.metrics(tab.thread), _hook(v1, tab)
    at, model = status.number('reported_at') or 0.0, status.obj('model').text('id').removesuffix('[1m]')
    context = status.obj('context_window')
    used, percent = context.number('total_input_tokens'), context.number('used_percentage')
    if model:
        facts = replace(facts, model=newest(facts.model, Known(model, at)))
    # Whole percents of the window that Claude fills, which can be smaller than the model's.
    if used and percent and (window := int(round(used * 100 / percent, -4))):
        facts = replace(facts, context=Known(Context(int(used), window), at))
    for effort, seen in ((status.obj('effort').text('level'), at), (hook.text('effort'), hook.number('effort_at') or 0.0)):
        if effort:
            facts = replace(facts, effort=newest(facts.effort, Known(effort, seen)))
    return replace(facts, effort=newest(facts.effort, v1.picked.get(tab.thread, facts.effort)))


def turn(v1: V1, tab: Entry, facts: Facts, now: float) -> Turn | Ask:
    try:
        registry = codec.parse(Path(tab.registry).read_bytes())
    except FAULTS:
        registry = Obj(None)
    status, at = registry.text('status'), (registry.number('statusUpdatedAt') or 0.0) / 1000
    if not status:
        return Ask('Claude has not reported its state', facts.turn.since)
    if status == 'waiting' or status == 'busy' and _hook(v1, tab).flag('waiting'):
        return Ask('Claude waits for an answer', at)
    busy, own = v1.claude_busy(tab, registry), facts.turn
    if isinstance(own, Working) and busy:
        return own
    if isinstance(own, Idle) and (not busy or own.since >= at):     # busy since before the turn ended: background work
        return own
    return Working(at) if busy else Idle(at, 'none')


def controls(v1: V1, tab: Entry, facts: Facts, screen: Fact[str], models: tuple[Model, ...]) -> Controls:
    target, model, effort, ultracode = v1.target(tab), facts.model, facts.effort, facts.ultracode
    settable = tab.writable and tab.channel == 'terminal' and not tab.slept
    if isinstance(model, Known):
        value = model.value
        for row in (row for row in models if value in (row.id, row.name)):
            model = replace(model, value=row.id)
            effort = effort if row.efforts else Unsupported(f'{row.name} has no effort setting.')
            ultracode = ultracode if row.ultracode else Unsupported(f'{row.name} has no Ultracode.')
    if tuple(int(part) for part in re.findall(r'\d+', tab.version)[:3]) < (2, 1, 284):
        ultracode = Unsupported('Ultracode needs Claude Code 2.1.284 or later.')
    change: Act = Post('/mobile/api/v2/controls', target) if settable else Unsupported('Tether cannot change this tab.')
    return Controls(
        model=model, effort=effort, ultracode=ultracode, mode=_mode(v1, tab, screen),
        modes=tuple(Action(label, 'plain', Post('/mobile/api/mode', {**target, 'mode': id}))
                    for id, label in MODES.items()) if settable else (),
        scope='chat', change=change)


def _mode(v1: V1, tab: Entry, screen: Fact[str]) -> Fact[str]:
    if not isinstance(screen, Known):
        return screen
    mode = v1.claude_mode(screen.value)
    if not mode:
        return Unknown(f'Cannot read the mode on this screen (Claude {tab.version})', screen.at)
    return Known(MODES.get(mode, 'Bypass permissions'), screen.at)


def queue(v1: V1, tab: Entry, facts: Facts, screen: Fact[str]) -> Fact[tuple[Held, ...]]:
    # An idle Claude sends its queue at once, so what is left then belongs to a session that was killed.
    waiting = () if isinstance(turn(v1, tab, facts, 0.0), Idle) else facts.queue
    texts = [delivered(text) or tidy(text) for text in waiting if text and not text.lstrip().startswith(TASK)]
    label = 'Take back' if len(texts) == 1 else 'Take back all'         # v1 takes the whole queue back at once
    back = (Action(label, 'plain', Post('/mobile/api/unqueue', v1.target(tab))),) if tab.writable else ()
    return Known(tuple(Held('queue', text, back if i == len(texts) else ()) for i, text in enumerate(texts, 1)),
                 facts.turn.since)


def models(rows: tuple[Obj, ...]) -> tuple[Model, ...]:
    return tuple(
        Model(row.text('resolvedModel'), row.text('displayName'), efforts := row.texts('supportedEffortLevels'),
              'xhigh' in efforts, 'Under "More models". Choose it in the terminal.' if row.flag('overflow') else '')
        for row in rows if row.text('value') != 'default')

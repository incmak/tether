"""Antigravity: what a tab does, which model it uses and what waits in its queue. Package P4."""
from dataclasses import replace
from typing import Literal

from v2 import codec
from v2.codec import Obj
from v2.facts import Ask, Facts, newest
from v2.types import (Action, Context, Controls, Fact, Held, Idle, Known, Model, Post, Turn, Unknown, Unsupported,
                      Working)
from v2.v1 import V1, Entry

BUSY = ('thinking', 'working', 'tool_use', 'running')
WORK = ('USER_INPUT', 'PLANNER_RESPONSE', 'GENERIC', 'SYSTEM_MESSAGE')      # a system message starts a turn too
MODES = {'auto': 'Auto', 'accept-edits': 'Accept edits', 'plan': 'Plan', 'default': 'Default'}
NO_REPORT = 'No status report from agy'


def facts(before: Facts, record: Obj) -> Facts:
    """Pure fold of one transcript record. Runs for every tab."""
    at, turn = codec.stamp(record.text('created_at')), before.turn
    if last := _end(record):
        turn = Idle(at, last, record.text('content') or record.text('error') if last == 'failed' else '')
    elif record.text('type') in WORK and not isinstance(turn, Working):
        turn = Working(at)
    return replace(before, turn=turn, model=Known(record.text('model'), at) if record.has('model') else before.model)


def _end(record: Obj) -> Literal['', 'done', 'stopped', 'failed']:
    """How this record ends the turn. '' = it does not."""
    match record.text('type'), record.text('status'):
        case 'ERROR_MESSAGE', _:
            return 'failed'
        case 'PLANNER_RESPONSE' | 'GENERIC', 'CANCELED':
            return 'stopped'
        case 'GENERIC', 'ERROR' if ': user denied permission ' in record.text('error'):
            return 'stopped'
        case 'PLANNER_RESPONSE', 'DONE' if not record.items('tool_calls'):
            return 'done'
        case _:
            return ''


def live(v1: V1, tab: Entry, facts: Facts, now: float) -> Facts:
    """Adds the cheap outside sources with newest()."""
    report = v1.agy_report(tab)
    at, model, context = report.number('reported_at'), report.obj('model').text('id'), report.obj('context_window')
    if at is None:
        return facts
    used, percent = context.number('total_input_tokens'), context.number('used_percentage')
    if used and percent:            # agy's percent counts to its own limit, often below context_window_size
        facts = replace(facts, context=Known(Context(int(used), round(used * 100 / percent)), at))
    if model and ' ' not in model:  # until agy knows the id, it reports the label here
        facts = replace(facts, model=newest(facts.model, Known(model, at)))
    return facts


def turn(v1: V1, tab: Entry, facts: Facts, now: float) -> Turn | Ask:
    report = v1.agy_report(tab)
    at, busy = report.number('reported_at'), report.text('agent_state') in BUSY
    if at is None:
        return Ask(NO_REPORT, facts.turn.since)
    if report.flag('tool_confirmation_pending'):
        return Ask('agy waits for an answer', at)
    match facts.turn:
        case Idle(last='done' | 'stopped') as ended:        # the report can still say `working` after Esc
            return ended
        case Idle() as ended if not busy:                   # after an error agy often tries again: then it is busy
            return ended
        case Working(since=since) as working if busy or at <= since:
            return working
    return Working(at) if busy else Idle(at, 'none')


def controls(v1: V1, tab: Entry, facts: Facts, screen: Fact[str], models: tuple[Model, ...]) -> Controls:
    styled, at = (screen.value, screen.at) if isinstance(screen, Known) else (
        '', v1.agy_report(tab).number('reported_at') or 0.0)
    mode = MODES.get(v1.agy_mode(tab, styled), '')
    target = {'session': tab.id, 'thread': tab.thread or None, 'holdEpoch': v1.epoch(tab)}
    settable = tab.writable and tab.channel == 'terminal' and not tab.slept
    return Controls(
        model=facts.model, effort=Unsupported('Part of the model name'),
        ultracode=Unsupported('Antigravity has no Ultracode.'),
        mode=Known(mode, at) if mode else Unknown('agy does not show its mode', 0.0),
        modes=tuple(Action(label, 'plain', Post('/mobile/api/mode', {**target, 'mode': id}))
                    for id, label in MODES.items()) if settable else (),
        scope='saved', change=Unsupported('Antigravity saves a model change for all chats. Change it in v1.'))


def queue(v1: V1, tab: Entry, facts: Facts, screen: Fact[str]) -> Fact[tuple[Held, ...]]:
    report = v1.agy_report(tab)
    at, count = report.number('reported_at'), report.number('pending_input_count')
    if at is None:
        return Unknown(NO_REPORT, 0.0)
    text = '1 message waits in agy' if count == 1 else f'{count} messages wait in agy'
    return Known((Held('queue', text, ()),) if count else (), at)


def models(rows: tuple[Obj, ...]) -> tuple[Model, ...]:
    return tuple(Model(row.text('id'), row.text('label'), (), False, '') for row in rows)

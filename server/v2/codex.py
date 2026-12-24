"""Codex: what a tab does, which model it uses and what waits in its queue. Package P3."""
from dataclasses import replace

from v2.codec import Obj, stamp
from v2.facts import Ask, Facts
from v2.types import (
    Act, Action, Context, Controls, Fact, Held, Idle, Known, Model, Post, Turn, Unknown, Unsupported, Working,
)
from v2.v1 import V1, Entry

NO_ULTRACODE = Unsupported('Codex has no Ultracode. Ultra is an effort level.')
NO_MODE = Unsupported('Tether cannot change the mode of Codex.')
PARTIAL = Unsupported('Codex shows only a part of this message. Take it back in the terminal.')


def facts(before: Facts, record: Obj) -> Facts:
    """Pure fold of one transcript record. Runs for every tab."""
    body = record.obj('payload')
    match record.text('type'), body.text('type'):
        case 'turn_context', _:
            return _level(before, body, body.text('effort') or body.text('reasoning_effort'), record)
        case 'event_msg', 'thread_settings_applied':
            settings = body.obj('thread_settings')
            return _level(before, settings, settings.text('reasoning_effort'), record)
        case 'event_msg', 'token_count':
            return _context(before, body.obj('info'), record)
        case 'event_msg', 'task_started':
            return replace(before, turn=Working(_at(record)))
        case 'event_msg', 'task_complete':
            return replace(before, turn=_ended(body.obj('error'), _at(record)))
        case 'event_msg', 'turn_aborted':
            return replace(before, turn=Idle(_at(record), 'stopped'))
        case _:
            return before


def _at(record: Obj) -> float:
    return stamp(record.text('timestamp'))


def _level(before: Facts, source: Obj, effort: str, record: Obj) -> Facts:
    model, at = source.text('model'), _at(record)
    return replace(before, model=Known(model, at) if model else before.model,
                   effort=Known(effort, at) if effort else before.effort)


def _context(before: Facts, info: Obj, record: Obj) -> Facts:
    used = info.obj('last_token_usage').number('total_tokens')
    window = info.number('model_context_window')
    if used is None or not window:      # Codex also writes token_count for the usage limits alone
        return before
    return replace(before, context=Known(Context(int(used), int(window)), _at(record)))


def _ended(error: Obj, at: float) -> Idle:
    if not error.raw:
        return Idle(at, 'done')
    limit = error.text('codex_error_info') == 'usage_limit_exceeded'
    return Idle(at, 'limit' if limit else 'failed', error.text('message'))


def live(v1: V1, tab: Entry, facts: Facts, now: float) -> Facts:
    """The rollout holds every fact that Codex gives."""
    return facts


def turn(v1: V1, tab: Entry, facts: Facts, now: float) -> Turn | Ask:
    seen = v1.codex_live(tab)
    if seen is None:                    # no hook report, or the rollout is newer than the report
        return facts.turn
    started = seen.number('started') or 0.0
    if seen.flag('waiting') or seen.has('approval'):
        return Ask('Codex waits for an answer.', started)
    if seen.flag('busy'):
        return Working(started)
    return facts.turn if isinstance(facts.turn, Idle) else Idle(started, 'none')


def controls(v1: V1, tab: Entry, facts: Facts, screen: Fact[str], models: tuple[Model, ...]) -> Controls:
    return Controls(facts.model, facts.effort, NO_ULTRACODE, NO_MODE, (), 'chat', _change(v1, tab))


def _change(v1: V1, tab: Entry) -> Act:
    """tabs.py puts its own reason here while a turn runs."""
    if tab.channel == 'acp':
        return Unsupported('Tether cannot change the model of an ACP tab.')
    if not tab.writable:
        return Unsupported('Tether cannot write to this tab.')
    return Post('/mobile/api/v2/controls', {'session': tab.id, 'thread': tab.thread, 'holdEpoch': v1.epoch(tab)})


def queue(v1: V1, tab: Entry, facts: Facts, screen: Fact[str]) -> Fact[tuple[Held, ...]]:
    """Codex keeps its queue in memory, so only the screen shows it."""
    if not isinstance(screen, Known):
        return screen
    rows = v1.codex_queue(tab, screen.value)
    if rows is None:
        return Unknown(f'Tether cannot read the queue of Codex {tab.version}.', screen.at)
    queued = [row for row in rows if row.text('kind') == 'queued']
    return Known(tuple(
        Held('queue', row.text('text'), (_take_back(v1, tab, row, len(queued)),) if row in queued[-1:] else ())
        for row in rows), screen.at)


def _take_back(v1: V1, tab: Entry, last: Obj, count: int) -> Action:
    """Codex gives back one message at a time, the newest first."""
    return Action('Take back', 'plain', PARTIAL if last.flag('partial') else Post('/mobile/api/unqueue', {
        'session': tab.id, 'thread': tab.thread or None, 'holdEpoch': v1.epoch(tab),
        'expect': last.text('text'), 'count': count}))


def models(rows: tuple[Obj, ...]) -> tuple[Model, ...]:
    return tuple(Model(row.text('slug'), row.text('name'), row.texts('efforts'), False, '') for row in rows)

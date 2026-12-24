"""Change model, effort or Ultracode, and prove it. Package P5.

This file presses keys in a terminal. It never types a form that saves Mak's default: `/model X` and
`/effort low|medium|high|xhigh|auto` in Claude. Claude's model and effort go through v1's picker, which presses `s`.
"""
import re
import time
from pathlib import Path

from v2 import claude, codex
from v2.codec import Obj
from v2.facts import EMPTY, Facts
from v2.store import Store
from v2.types import (
    Account,
    Change,
    Controls,
    Known,
    Outcome,
    Refused,
    SetModel,
    Settled,
    SetUltracode,
    Tab,
    Unconfirmed,
    Unsupported,
)
from v2.v1 import FAULTS, REFUSALS, UNSURE, V1, Entry, records

WAIT = 5.0
NO_RECEIPT = 'The agent did not confirm the change. Look at the terminal.'


def change(v1: V1, store: Store, pane: str, thread: str, epoch: str, change: Change) -> Outcome:
    try:
        tab = v1.entry(pane)
        name = _model_name(store, tab, change) if isinstance(change, SetModel) else _ultracode(store, tab)
        with v1.writing(pane, thread, {'holdEpoch': epoch}) as raw:
            if not v1.idle(raw):
                return Refused('You can change this when the turn ends.')
            mark, problem = _press(v1, tab, raw, change, name)
    except (*REFUSALS, *FAULTS) as error:
        return Refused(str(error))
    until = time.monotonic() + WAIT
    while time.monotonic() < until:
        for record in _since(tab.transcript, mark):
            if receipt := _receipt(tab, change, name, record):
                return Settled(receipt)
        time.sleep(0.2)
    return Unconfirmed(problem)


def _model_name(store: Store, tab: Entry, change: SetModel) -> str:
    """The name in the picker and in the receipt. RuntimeError = this tab may not change to it, and why."""
    if tab.channel == 'acp' or tab.slept or not tab.writable or tab.agent not in ('claude', 'codex'):
        raise RuntimeError('Tether cannot change the model of this tab.')
    match store.get(f'account/{tab.account}'):
        case Account(models=Known(value=models)):
            found = [model for model in models if model.id == change.model]
        case _:
            raise RuntimeError('Tether has no model list for this tab.')
    if len(found) != 1:
        raise RuntimeError(f'{change.model} is not in the model list.')
    model = found[0]
    if model.blocked:
        raise RuntimeError(model.blocked)
    if change.effort not in (model.efforts or ('',)):
        raise RuntimeError(f'{model.name} does not offer "{change.effort}" effort.')
    return model.name


def _ultracode(store: Store, tab: Entry) -> str:
    """RuntimeError = this tab may not use Ultracode, and why."""
    version = tuple(int(part) for part in re.findall(r'\d+', tab.version)[:3])
    if tab.agent != 'claude' or version < (2, 1, 284):
        raise RuntimeError('Ultracode needs Claude Code 2.1.284 or later.')
    if tab.slept or not tab.writable:
        raise RuntimeError('Tether cannot change this tab.')
    match store.get(f'tab/{tab.id}'):
        case Tab(controls=Controls(ultracode=Unsupported(why=why))):
            raise RuntimeError(why)
        case _:
            return ''


def _press(v1: V1, tab: Entry, raw: object, change: Change, name: str) -> tuple[int, str]:
    """The transcript size just before the keys, and what to say when no receipt follows."""
    match change:
        case SetModel(model=model, effort=effort) if tab.agent == 'claude':
            rows = v1.picker(raw).items('models')
            found = [row for row in rows if row.text('label') == name]
            if len(found) != 1:
                shown = ', '.join(row.text('label') for row in rows)
                raise RuntimeError(f'Claude shows no single "{name}". It shows: {shown}.')
            mark = _size(tab.transcript)
            try:
                v1.pick_model(raw, found[0].text('id'), effort, name, found[0].flag('current'))
            except FAULTS as error:                 # v1 raises the same error before and after the key that confirms
                return mark, str(error)
            return mark, NO_RECEIPT
        case SetModel(model=model, effort=effort):
            text = f'/model {model} --reasoning={effort}'
        case SetUltracode(on=on):
            text = '/effort ultracode' if on else '/effort ultracode off'
    mark = _size(tab.transcript)
    try:
        v1.type_command(raw, text)
    except UNSURE as error:
        return mark, str(error)
    return mark, NO_RECEIPT


def _size(transcript: str) -> int:
    """A new Claude conversation has a name but no file until its first record."""
    if not transcript:
        raise RuntimeError('This tab has no transcript, so Tether cannot prove a change.')
    return Path(transcript).stat().st_size if Path(transcript).exists() else 0


def _since(transcript: str, mark: int) -> list[Obj]:
    try:
        return [record for record, _ in records(transcript, mark, _size(transcript))[0]]
    except FAULTS:
        return []


def _receipt(tab: Entry, change: Change, name: str, record: Obj) -> str:
    """The text that proves this change, or ''. A receipt that saved a default proves another change."""
    if tab.agent == 'codex' and isinstance(change, SetModel):
        match codex.facts(EMPTY, record):
            case Facts(model=Known(value=change.model), effort=Known(value=change.effort)):
                return f'{name} · {change.effort}'
            case _:
                return ''
    text = claude.receipt(record)
    match change:
        case SetModel(effort=effort):
            wanted = rf'Set model to {re.escape(name)}(?: \(default\))? for this session only(?: with {effort} effort)?(?: · .*)?'
        case SetUltracode(on=on):
            wanted = 'Ultracode on .*' if on else r'Ultracode off\..*'
    return text if re.fullmatch(wanted, text) else ''

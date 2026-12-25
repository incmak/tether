"""Change model, effort or Ultracode, and prove it. Package P5.

This file presses keys in a terminal. It never types a form that saves Mak's default: `/model X` and
`/effort low|medium|high|xhigh|auto` in Claude. Claude's model and effort go through v1's picker, which presses `s`.
"""
import re
import time
from pathlib import Path

from v2 import claude, codex
from v2.codec import Obj
from v2.facts import EMPTY
from v2.store import Store
from v2.types import (
    Account,
    Change,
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
from v2.v1 import FAULTS, REFUSALS, UNSURE, UNTOUCHED, V1, Entry, records

WAIT = 5.0
NO_RECEIPT = 'The agent did not confirm the change. Look at the terminal.'


def change(v1: V1, store: Store, pane: str, thread: str, epoch: str, change: Change) -> Outcome:
    try:
        with v1.writing(pane, thread, {'holdEpoch': epoch}) as tab:
            name = _model_name(store, tab, change) if isinstance(change, SetModel) else _ultracode(store, tab)
            if not v1.idle(tab):
                return Refused('You can change this when the turn ends.')
            mark, problem = _press(v1, tab, change, name)
    except (*REFUSALS, *FAULTS) as error:
        return Refused(str(error))
    until = time.monotonic() + WAIT
    while time.monotonic() < until:
        for record in _since(tab.transcript, mark):
            if receipt := _receipt(tab, change, name, record, problem):
                if isinstance(change, SetModel) and change.effort:
                    v1.picked[thread] = Known(change.effort, time.time())
                return Settled(receipt)
        time.sleep(0.2)
    return Unconfirmed(problem)


def _model_name(store: Store, tab: Entry, change: SetModel) -> str:
    """The name in the picker and in the receipt. RuntimeError = this tab may not change to it, and why."""
    if tab.channel == 'acp' or tab.slept or not tab.writable or tab.agent not in ('claude', 'codex'):
        raise RuntimeError('Tether cannot change the model of this tab.')
    account = store.get(f'account/{tab.account}')
    if not isinstance(account, Account) or not isinstance(account.models, Known):
        raise RuntimeError('Tether has no model list for this tab.')
    found = [model for model in account.models.value if model.id == change.model]
    if len(found) != 1:
        raise RuntimeError(f'{change.model} is not in the model list.')
    model = found[0]
    if model.blocked:
        raise RuntimeError(model.blocked)
    if change.effort not in (model.efforts or ('',)):
        raise RuntimeError(f'{model.name} does not offer "{change.effort}" effort.')
    if tab.agent == 'codex' and not change.effort:         # without a level, /model would open Codex's own picker
        raise RuntimeError(f'Tether does not know the effort levels of {model.name}.')
    return model.name


def _ultracode(store: Store, tab: Entry) -> str:
    """RuntimeError = this tab may not use Ultracode, and why."""
    version = tuple(int(part) for part in re.findall(r'\d+', tab.version)[:3])
    if tab.agent != 'claude' or version < (2, 1, 284):
        raise RuntimeError('Ultracode needs Claude Code 2.1.284 or later.')
    if tab.slept or not tab.writable:
        raise RuntimeError('Tether cannot change this tab.')
    shown = store.get(f'tab/{tab.id}')
    if isinstance(shown, Tab) and isinstance(shown.controls.ultracode, Unsupported):
        raise RuntimeError(shown.controls.ultracode.why)
    return ''


def _press(v1: V1, tab: Entry, change: Change, name: str) -> tuple[int, str]:
    """The transcript size just before the keys, and what to say when no receipt follows."""
    match change:
        case SetModel(effort=effort) if tab.agent == 'claude':
            mark = _size(tab.transcript)
            try:
                v1.pick_model(tab, name, effort)
            except UNTOUCHED:
                raise
            except FAULTS as error:                 # v1 raises the same error before and after the key that confirms
                return mark, str(error)
            return mark, NO_RECEIPT
        case SetModel(model=model, effort=effort):
            text = f'/model {model} --reasoning={effort}'
        case SetUltracode(on=on):
            text = '/effort ultracode' if on else '/effort ultracode off'
    mark = _size(tab.transcript)
    try:
        v1.type_command(tab, text)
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


def _receipt(tab: Entry, change: Change, name: str, record: Obj, problem: str) -> str:
    """The text that proves this change, or ''. A receipt that saved a default proves another change. Claude names the
    effort only sometimes: without it, the receipt counts only after v1 read the level in the picker without a fault."""
    if tab.agent == 'codex' and isinstance(change, SetModel):
        now = codex.facts(EMPTY, record)
        proved = isinstance(now.model, Known) and isinstance(now.effort, Known) and (
            now.model.value, now.effort.value) == (change.model, change.effort)
        return f'{name} · {change.effort}' if proved else ''
    text = claude.receipt(record)
    match change:
        case SetModel(effort=effort):
            level = {'': '[a-z ]+', 'xhigh': '(?:xhigh|extra high)'}.get(effort, effort)
            unsaid = '?' if not effort or problem == NO_RECEIPT else ''
            wanted = (rf'Set model to {re.escape(name)}(?: \(default\))? for this session only'
                      rf'(?: with {level} effort){unsaid}(?: · .*)?')
        case SetUltracode(on=on):
            wanted = 'Ultracode on .*' if on else r'Ultracode off\..*'
    return text if re.fullmatch(wanted, text) else ''

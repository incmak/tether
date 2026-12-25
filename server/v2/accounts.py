"""Model lists and usage, checked in the background. Package P1."""
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TypeVar

from v2 import agy, claude, codex
from v2.codec import Obj
from v2.store import Store
from v2.types import Account, Agent, Fact, Known, Model, Unknown, Window, refreshed
from v2.v1 import FAULTS, V1

T = TypeVar('T')
log = logging.getLogger(__name__)
USAGE, MODELS, CLAUDE_MODELS, AFTER_RESET, SHARED = 300.0, 60.0, 600.0, 5.0, 10.0
NOT_YET = Unknown('Not checked yet', 0.0)
MODEL_ROWS: dict[Agent, Callable[[tuple[Obj, ...]], tuple[Model, ...]]] = {
    'claude': claude.models, 'codex': codex.models, 'antigravity': agy.models}


@dataclass
class Due:
    usage: float = 0.0              # when the next check is due, and when the last one started
    checked: float = 0.0
    models: float = 0.0


class Accounts:
    def __init__(self, v1: V1, store: Store) -> None:
        self._v1, self._store = v1, store
        self._due: dict[Agent, Due] = {agent: Due() for agent in MODEL_ROWS}

    def step(self, agent: Agent) -> None:
        """One check when it is due. May block 30 s."""
        due, now = self._due[agent], time.time()
        held = self._store.get(f'account/{agent}')
        before = held if isinstance(held, Account) else Account(agent, agent, NOT_YET, NOT_YET)
        after = before
        if now >= due.usage:
            due.checked, due.usage = now, now + USAGE       # a check() during the call can bring it forward again
            after = replace(after, usage=self._usage(after, now))
            if isinstance(after.usage, Known):
                resets = [window.resets_at + AFTER_RESET for window in after.usage.value if window.resets_at]
                due.usage = min([due.usage, *(at for at in resets if at > now)])
            self._store.put(f'account/{agent}', after)
        if now >= due.models:
            due.models = now + (CLAUDE_MODELS if agent == 'claude' else MODELS)
            after = replace(after, models=self._models(after, now))
            if not isinstance(after.models, Known) or after.models.problem:
                due.models = now + MODELS
            self._store.put(f'account/{agent}', after)

    def check(self, agent: Agent, apart: float) -> None:
        """Makes usage due, at least `apart` seconds after the last check."""
        if due := self._due.get(agent):
            due.usage = min(due.usage, max(time.time(), due.checked + apart))

    def _usage(self, before: Account, now: float) -> Fact[tuple[Window, ...]]:
        """`at` is the time of the agent's own report, not of this check."""
        try:
            got = self._v1.usage(before.agent, SHARED)
        except FAULTS as problem:
            return self._failed(before, before.usage, problem, now)
        report, error = got.obj('report'), got.text('error')
        at = report.number('reported_at')
        if at is None:
            return refreshed(before.usage, None, error or 'No reading yet', now)
        rows = ((row, row.number('percent')) for row in report.items('windows'))
        return Known(tuple(Window(row.text('label') or row.text('name'), used, row.number('resets_at'),
                                  row.text('name').partition('(')[2].rstrip(')') if row.text('scope') == 'model' else '')
                           for row, used in rows if used is not None), at, error)

    def _models(self, before: Account, now: float) -> Fact[tuple[Model, ...]]:
        try:
            got = MODEL_ROWS[before.agent](self._v1.models(before.agent))
            return refreshed(before.models, got or None, 'The agent gave an empty model list', now)
        except FAULTS as problem:
            return self._failed(before, before.models, problem, now)

    def _failed(self, before: Account, fact: Fact[T], problem: Exception, now: float) -> Fact[T]:
        after = refreshed(fact, None, str(problem) or repr(problem), now)
        if after != fact:           # once for each new reason
            log.warning('v2 check of %s failed: %r', before.id, problem)
        return after

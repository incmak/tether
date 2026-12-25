"""One pass over all panes: builds each Tab. Package P1."""
import logging
import time
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Protocol, TypeVar

from v2 import agy, cards, claude, codex, runs
from v2.accounts import Accounts
from v2.chats import Chats
from v2.codec import Obj
from v2.facts import EMPTY, Ask, Facts
from v2.store import Store
from v2.types import (Account, Act, Action, Agent, Asleep, Controls, Fact, Held, Idle, Known, Model, Post, Run, Tab,
                      Turn, Unknown, Unsupported, Waiting, Working)
from v2.v1 import FAULTS, V1, Entry, need

T = TypeVar('T')
log = logging.getLogger(__name__)
WATCHED, OTHERS = 2.0, 30.0         # seconds between two reads of a screen, and of a source that seldom changes
CARDS = 4                           # status cards in one pass: v1 captures the screen for each
CLOSED = Unknown('Open the tab to read it', 0.0)
NO_AGENT = Unsupported('This tab has no agent.')


class Reader(Protocol):             # what claude.py, codex.py and agy.py each give
    def live(self, v1: V1, tab: Entry, facts: Facts, now: float) -> Facts: ...
    def turn(self, v1: V1, tab: Entry, facts: Facts, now: float) -> Turn | Ask: ...
    def controls(self, v1: V1, tab: Entry, facts: Facts, screen: Fact[str], models: tuple[Model, ...]) -> Controls: ...
    def queue(self, v1: V1, tab: Entry, facts: Facts, screen: Fact[str]) -> Fact[tuple[Held, ...]]: ...


READERS: Mapping[Agent, Reader] = {'claude': claude, 'codex': codex, 'antigravity': agy}


@dataclass
class Pane:
    """What the passes keep for one conversation of a pane."""
    tab: Entry
    turn: Turn = EMPTY.turn
    facts: Facts = EMPTY
    seen: Turn | Ask = EMPTY.turn
    ended: bool = False             # the turn ended and no card was read since
    folder: str = ''
    screen: Fact[str] = CLOSED
    left: tuple[Held, ...] = ()     # text in the input box
    runs: tuple[Run, ...] = ()
    read: defaultdict[str, float] = field(default_factory=lambda: defaultdict(float))    # source -> when it was read last


def next_turn(before: Turn, seen: Turn, told: Turn) -> Turn:
    """The only writer of a turn. `told` is the transcript's own: its time is exact. Other sources give a new time with each report."""
    if seen == told or before.kind != seen.kind:
        return seen
    if isinstance(before, Idle) and isinstance(seen, Idle) and seen.last == 'none':
        return before                   # the source cannot tell how the turn ended
    if isinstance(before, Waiting) and isinstance(seen, Waiting) and before.prompt.id != seen.prompt.id:
        return seen
    return replace(seen, since=before.since)


class Tabs:
    def __init__(self, v1: V1, store: Store, chats: Chats, accounts: Accounts) -> None:
        self._v1, self._store, self._chats, self._accounts = v1, store, chats, accounts
        self._panes: dict[str, Pane] = {}
        self._groups: Mapping[str, str] = {}
        self._groups_read = 0.0
        self._needs: Mapping[tuple[str, str], Obj] = {}
        self._said: dict[tuple[str, str], str] = {}     # the last problem in the log, by pane and source

    def step(self) -> None:
        now, shown, entries = time.time(), self._chats.shown(), self._v1.entries()
        if now - self._groups_read >= OTHERS:
            self._groups = self._try('', 'stacks', self._v1.group_names, lambda _: self._groups)
            self._groups_read = now
        for gone in self._panes.keys() - {tab.id for tab in entries}:
            del self._panes[gone]
            self._store.put(f'tab/{gone}', None)
        self._needs = self._try('', 'open questions', self._v1.needs, lambda _: self._needs)
        panes = [self._look(tab, now) for tab in entries]
        waiting = [pane for pane in panes if self._needs_card(pane, pane.tab.id in shown, now)]
        waiting.sort(key=lambda pane: (pane.tab.id not in shown, pane.read['card']))
        for pane in panes:
            self._decide(pane, pane in waiting[:CARDS], now)
        self._read_runs(panes, shown, now)
        for pane in panes:
            self._publish(pane, pane.tab.id in shown, now)

    def _try(self, pane: str, source: str, read: Callable[[], T], failed: Callable[[str], T]) -> T:
        """One source that fails costs only its own fact. One log line for each change."""
        problem = ''
        try:
            value = read()
        except FAULTS as fault:
            problem = f'Tether cannot read the {source}: {fault}'
            value = failed(problem)
        if problem != self._said.get((pane, source), ''):
            self._said[pane, source] = problem
            log.warning('v2 tab %s: %s', pane, problem or f'reads the {source} again')
        return value

    def _due(self, pane: Pane, source: str, every: float, now: float) -> bool:
        if now - pane.read[source] < every:
            return False
        pane.read[source] = now
        return True

    def _look(self, tab: Entry, now: float) -> Pane:
        """What the sources without a screen say."""
        pane = self._panes.get(tab.id)
        if pane is None or (pane.tab.thread, pane.tab.agent) != (tab.thread, tab.agent):
            pane = self._panes[tab.id] = Pane(tab)
        pane.tab = tab
        if tab.agent == 'shell':
            pane.seen = Idle(0.0, 'none')
            return pane
        reader = READERS[tab.agent]
        pane.facts = self._try(tab.id, 'transcript', lambda: reader.live(self._v1, tab, self._chats.facts(tab), now),
                               lambda why: replace(EMPTY, turn=Unknown(why, 0.0)))
        if tab.slept:
            pane.seen = Asleep(tab.slept, Post('/mobile/api/sleep', {'action': 'wake', 'pane': tab.id, 'thread': tab.thread}))
        else:
            pane.seen = self._try(tab.id, 'state', lambda: reader.turn(self._v1, tab, pane.facts, now),
                                  _unread)
        pane.ended = isinstance(pane.seen, Idle) and (pane.ended or isinstance(pane.turn, Working))
        return pane

    def _needs_card(self, pane: Pane, watched: bool, now: float) -> bool:
        if pane.tab.agent == 'shell' or pane.tab.slept:
            return False
        return (pane.ended or isinstance(pane.seen, Ask) or isinstance(pane.turn, Waiting)
                or watched and now - pane.read['card'] >= WATCHED)

    def _decide(self, pane: Pane, card: bool, now: float) -> None:
        tab, before, seen = pane.tab, pane.turn, pane.seen
        if card:
            pane.read['card'], pane.ended = now, False
            ask = seen if isinstance(seen, Ask) else Ask('', seen.since)
            found = self._try(tab.id, 'screen', lambda: self._carded(pane, ask), lambda why: Unknown(why, ask.since))
            if isinstance(seen, Ask) or isinstance(found, Waiting):
                seen = found
        elif isinstance(before, Waiting) and not isinstance(seen, Asleep):
            seen = before                       # until a card shows that the question is gone
        if isinstance(seen, Ask):
            seen = before if before != EMPTY.turn else Unknown(seen.why, seen.since)
        pane.turn = next_turn(before, seen, pane.facts.turn)
        if isinstance(before, Working) and isinstance(pane.turn, Idle):
            self._accounts.check(tab.agent, 60.0)
            pane.read['runs'] = 0.0

    def _carded(self, pane: Pane, ask: Ask) -> Turn:
        card = self._v1.card(pane.tab)
        pane.left = self._left(pane.tab, card)
        return cards.waiting(self._v1, pane.tab, card, ask)

    def _left(self, tab: Entry, card: Obj) -> tuple[Held, ...]:
        """Text that an earlier send, or Mak in the terminal, left in the input box."""
        left = self._v1.left_text(tab, card)
        if not left.has('text'):
            return ()
        body = {**self._v1.target(tab), 'token': left.text('token')}
        return (Held('input', left.text('text'), () if tab.agent == 'antigravity' else (
            Action('Send it', 'main', Post('/mobile/api/input-draft', {**body, 'action': 'send'})),
            Action('Clear', 'plain', Post('/mobile/api/input-draft', {**body, 'action': 'clear'})))),)

    def _publish(self, pane: Pane, watched: bool, now: float) -> None:
        tab, facts, key = pane.tab, pane.facts, f'tab/{pane.tab.id}'
        if watched or self._due(pane, 'folder', OTHERS, now):
            pane.folder = self._try(tab.id, 'folder', lambda: self._v1.folder(tab), lambda _: pane.folder or tab.cwd)
        old, controls = self._store.get(key), _no_controls(NO_AGENT)
        ask = self._needs.get((tab.id, tab.thread)) or self._needs.get((tab.id, ''))
        held: Fact[tuple[Held, ...]] = Known((), 0.0)
        if tab.agent != 'shell':
            self._read_screen(pane, watched, now)
            controls, held = self._controls(pane), self._held(pane)
        if isinstance(old, Tab) and old.thread == tab.thread:
            controls = replace(controls, mode=_steady(old.controls.mode, controls.mode))
            held = _steady(old.held, held)
        self._store.put(key, Tab(
            id=tab.id, thread=tab.thread, agent=tab.agent, account=tab.account, name=tab.name, icon=tab.icon,
            project=tab.project, group=self._groups.get(tab.group, ''), order=tab.order, folder=pane.folder, turn=pane.turn,
            need=need(ask, tab.thread) if ask else None, controls=controls, context=NO_AGENT if tab.agent == 'shell' else facts.context, held=held, runs=pane.runs,
            send=self._send(tab, pane.turn), stop=self._stop(tab, pane.turn)))

    def _read_screen(self, pane: Pane, watched: bool, now: float) -> None:
        if not watched or pane.tab.slept or pane.tab.channel == 'acp':
            pane.screen, pane.left = CLOSED, ()
        elif self._due(pane, 'screen', WATCHED, now):
            styled = pane.tab.agent != 'codex'
            read: Callable[[], Fact[str]] = lambda: Known(self._v1.capture(pane.tab, styled), now)
            pane.screen = self._try(pane.tab.id, 'screen text', read, _unread)

    def _read_runs(self, panes: list[Pane], shown: frozenset[str], now: float) -> None:
        """One tab in the background per pass: the first listing of a long transcript takes a second."""
        def due(pane: Pane) -> bool:
            age = now - pane.read['runs']
            return age >= WATCHED if pane.tab.id in shown else age == now or (
                age >= OTHERS and any(run.state == 'running' for run in pane.runs))
        ready = sorted(filter(due, panes), key=lambda pane: pane.read['runs'])
        quiet = [pane for pane in ready if pane.tab.id not in shown]
        for pane in [pane for pane in ready if pane.tab.id in shown] + quiet[:1]:
            pane.read['runs'] = now
            self._list_runs(pane)

    def _list_runs(self, pane: Pane) -> None:
        pane.runs = self._try(pane.tab.id, 'tasks', lambda: runs.runs(self._v1, pane.tab), lambda _: pane.runs)

    def _controls(self, pane: Pane) -> Controls:
        tab, account = pane.tab, self._store.get(f'account/{pane.tab.agent}')
        models = account.models if isinstance(account, Account) else CLOSED
        controls = self._try(
            tab.id, 'settings', lambda: READERS[tab.agent].controls(
                self._v1, tab, pane.facts, pane.screen, models.value if isinstance(models, Known) else ()),
            lambda why: _no_controls(Unknown(why, 0.0)))
        if isinstance(controls.change, Post) and not isinstance(pane.turn, Idle):       # the only rule about the turn
            return replace(controls, change=Unsupported(
                pane.turn.why if isinstance(pane.turn, Unknown) else 'Available when this reply ends.'))
        return controls

    def _held(self, pane: Pane) -> Fact[tuple[Held, ...]]:
        tab = pane.tab
        queue = self._try(
            tab.id, 'queue', lambda: READERS[tab.agent].queue(self._v1, tab, pane.facts, pane.screen), _unread)
        return replace(queue, value=queue.value + pane.left) if isinstance(queue, Known) else queue

    def _send(self, tab: Entry, turn: Turn) -> Act:
        if tab.agent == 'shell':
            return NO_AGENT
        if isinstance(turn, Waiting):
            return Unsupported('Answer the question first.')
        if isinstance(turn, Asleep):
            return Unsupported('Wake this tab first.')
        if tab.channel == 'acp':
            return Unsupported('This Antigravity tab uses the structured (ACP) channel. Write to it in v1.')
        if not tab.writable:
            return Unsupported('Tether cannot write to this tab.')
        # No hold epoch, as in v1's page: it binds answers and keys. With it, the first message after an answer was refused.
        return Post('/mobile/api/message', {'session': tab.id, 'thread': tab.thread or None})

    def _stop(self, tab: Entry, turn: Turn) -> Act:
        if tab.agent == 'shell':
            return NO_AGENT
        if not isinstance(turn, Working):
            return Unsupported('Nothing is running.')
        if not tab.writable:
            return Unsupported('Tether cannot write to this tab.')
        # Codex proves the Esc by its own screen, the others by their state after it
        return Post('/mobile/api/key', {**self._v1.target(tab), 'key': 'Escape', **({} if tab.agent == 'codex' else {'stop': True})})


def _no_controls(why: Unknown | Unsupported) -> Controls:
    return Controls(why, why, why, why, (), 'chat', Unsupported(why.why))


def _unread(why: str) -> Unknown:
    return Unknown(why, 0.0)


def _steady(before: Fact[T], got: Fact[T]) -> Fact[T]:
    """A screen that is read again and says the same keeps its first time. A failed read keeps the value and says why."""
    match before, got:
        case Known(), Known() if (before.value, before.problem) == (got.value, got.problem):
            return before
        case Unknown(), Unknown() if before.why == got.why:
            return before
        case Known(), Unknown() if got.why != CLOSED.why:
            return replace(before, problem=got.why)
        case _:
            return got

"""Transcripts: the facts of every tab, the items of the chats that a page shows. Package P1."""
import logging
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace

from v2 import agy, agy_items, claude, claude_items, codex, codex_items, runs
from v2.codec import Obj
from v2.facts import EMPTY, Facts, Items, Open
from v2.store import CHAT_ITEMS, Store
from v2.types import Agent, Detail, Idle, Item, Note, Tab, Unknown
from v2.v1 import FAULTS, V1, Cursor, Entry, records

log = logging.getLogger(__name__)
KB = 1024
BACKGROUND, SHOWN = 256 * KB, 2048 * KB         # how far from the end of the file the reading starts
OLDER, RESULTS = 1024 * KB, 256 * KB            # one page of older records, and how far after it their results are read
END = 2 ** 53 - 1                               # behind every record; the page's largest exact number
KEEP = 300.0                                    # seconds that a chat stays in memory after the last viewer
FACTS: Mapping[Agent, Callable[[Facts, Obj], Facts]] = {
    'claude': claude.facts, 'codex': codex.facts, 'antigravity': agy.facts}
ITEMS: Mapping[Agent, Callable[[Open, Obj, int], Items]] = {
    'claude': claude_items.items, 'codex': codex_items.items, 'antigravity': agy_items.items}
DETAIL: Mapping[Agent, Callable[[str, Obj, Obj], Detail]] = {
    'claude': claude_items.detail, 'codex': codex_items.detail, 'antigravity': agy_items.detail}


class Miss(Exception):
    """The chat or the record is not there. mount.py answers with status and code."""
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code = status, code


@dataclass
class Follow:
    """The reading of one transcript. Without `items` it folds only the facts."""
    tab: Entry
    cursor: Cursor
    items: bool
    facts: Facts = EMPTY
    open: Open = field(default_factory=dict)
    unread: set[str] = field(default_factory=set)
    used: float = 0.0
    searched: bool = False          # for the last state of Ultracode, in front of the cursor's start


def _split(chat: str) -> tuple[str, str, str]:
    """Pane, thread, run. A workflow agent's run id holds a slash."""
    pane, _, rest = chat.partition('/')
    thread, _, run = rest.partition('/')
    return pane, thread, run


class Chats:
    def __init__(self, v1: V1, store: Store) -> None:
        self._v1, self._store = v1, store
        self._lock = threading.RLock()
        self._follows: dict[str, Follow] = {}
        self._viewers: Counter[str] = Counter()
        self._left: dict[str, float] = {}       # chats without a viewer -> when the last one left
        self._said: dict[str, str] = {}         # the last problem in the log, by chat or record type

    def facts(self, tab: Entry) -> Facts:
        if not tab.transcript:
            return EMPTY
        with self._lock:
            try:
                return self._pull(f'{tab.id}/{tab.thread}/', tab).facts
            except FileNotFoundError:           # the agent writes the file with the first message
                return EMPTY

    @contextmanager
    def showing(self, chat: str) -> Iterator[None]:
        """While it is open, step() keeps the chat up to date. The newest items are in the store before it yields."""
        if not chat:
            yield
            return
        with self._lock:
            self._viewers[chat] += 1
            self._left.pop(chat, None)
        try:
            self._refresh(chat)
            yield
        finally:
            with self._lock:
                self._viewers[chat] -= 1
                if self._viewers[chat] == 0:
                    del self._viewers[chat]
                    self._left[chat] = time.monotonic()

    def shown(self) -> frozenset[str]:
        with self._lock:
            return frozenset(_split(chat)[0] for chat in self._viewers)

    def step(self) -> None:
        old = time.monotonic() - KEEP
        with self._lock:
            for chat in [chat for chat, left in self._left.items() if left < old]:
                del self._left[chat]
                self._store.forget_chat(chat)
                if follow := self._follows.get(chat):
                    follow.items = False        # the next viewer reads the items again
            for chat in [chat for chat, follow in self._follows.items() if follow.used < old]:
                del self._follows[chat]
            chats = [*self._viewers, *self._left]
        for chat in chats:
            self._refresh(chat)

    def _refresh(self, chat: str) -> None:
        problem = ''
        try:
            follow = self._follows.get(chat)
            tab = follow.tab if follow else self._tab(chat)
            with self._lock:
                self._pull(chat, tab)
        except FileNotFoundError as fault:      # the agent writes the file with the first message
            problem = repr(fault)
        except (Miss, *FAULTS) as fault:
            problem = repr(fault)
            self._store.put(f'item/{chat}#unreadable', Note(END, 'unreadable', 0.0, 'error', 'Tether cannot read this chat', str(fault)))
        if not problem and self._said.get(chat):
            self._store.put(f'item/{chat}#unreadable', Note(END, 'unreadable', 0.0, 'plain', 'Tether reads this chat again', ''))
        self._say(chat, problem)

    def _say(self, about: str, problem: str) -> None:
        """One log line for each change."""
        if problem != self._said.get(about, ''):
            self._said[about] = problem
            log.warning('v2 chat %s: %s', about, problem or 'reads again')

    def _tab(self, chat: str) -> Entry:
        pane, thread, _ = _split(chat)
        try:
            tab = self._v1.entry(pane)
        except ValueError as gone:
            raise Miss(409, 'gone', 'This tab has ended.') from gone
        if tab.thread != thread:
            raise Miss(409, 'gone', 'This tab has a new conversation.')
        return tab

    def _path(self, chat: str, tab: Entry) -> str:
        run = _split(chat)[2]
        return runs.transcript(self._v1, tab, run) if run else tab.transcript

    def _pull(self, chat: str, tab: Entry) -> Follow:
        """Reads what is new. The caller holds the lock."""
        follow, main, wanted = self._follows.get(chat), not _split(chat)[2], chat in self._viewers or chat in self._left
        fresh = None
        if follow and follow.items == wanted and (not main or follow.cursor.path == tab.transcript):
            fresh = follow.cursor.read()
        if follow is None or fresh is None:
            cursor = Cursor(self._path(chat, tab), SHOWN if wanted else BACKGROUND)
            # The new window can miss the record that set the model or Ultracode. It has every waiting prompt again.
            known = replace(follow.facts, queue=()) if follow and follow.cursor.path == cursor.path else EMPTY
            follow = Follow(tab, cursor, wanted, known)
            self._follows[chat], fresh = follow, follow.cursor.read() or []
        follow.tab, follow.used = tab, time.monotonic()
        for record, _ in fresh:
            if not (main and record.flag('isSidechain')):
                try:
                    follow.facts = FACTS[tab.agent](follow.facts, record)
                except FAULTS as problem:
                    self._say(f'{tab.agent} {tab.version} record {record.text("type")}', repr(problem))
        if wanted and main and tab.agent == 'claude' and isinstance(follow.facts.ultracode, Unknown) and not follow.searched:
            follow.searched = True
            follow.facts = replace(follow.facts, ultracode=claude.ultracode_before(follow.cursor.path, follow.cursor.start))
        if wanted:
            changed = self._items(chat, tab, follow.open, follow.unread, fresh)
            for item in [*changed.values()][-CHAT_ITEMS:]:
                self._store.put(f'item/{chat}#{item.id}', item)
            if fresh:
                self._store.forget_chat(chat, CHAT_ITEMS)
        return follow

    def _items(self, chat: str, tab: Entry, open: Open, unread: set[str],
               fresh: Iterable[tuple[Obj, int]]) -> dict[str, Item]:
        """The changed items by id. A call that still waits when the turn has ended gets no result any more."""
        changed: dict[str, Item] = {}
        main = not _split(chat)[2]
        for record, n in fresh:
            if main and record.flag('isSidechain'):
                continue
            try:
                got = ITEMS[tab.agent](open, record, n)
            except FAULTS as problem:
                got = f'{record.text("type")} ({type(problem).__name__})'
            if not isinstance(got, str):
                changed.update((item.id, item) for item in got)
            elif got not in unread:
                unread.add(got)
                changed[f'unread.{got}'] = Note(n, f'unread.{got}', 0.0, 'unread', f'Unknown record: {got}', '')
                self._say(f'{tab.agent} {tab.version} record {got}', 'v2 does not know it')
        ended = self._ended(chat)
        for tool in open.values():
            if tool.at < ended:
                changed[tool.id] = replace(tool, state='unknown', note='No result recorded')
        return changed

    def _ended(self, chat: str) -> float:
        """When the last turn ended, 0 while one runs. The tab knows it better than its transcript: Esc can leave no record."""
        pane, thread, run = _split(chat)
        tab, follow = self._store.get(f'tab/{pane}'), self._follows.get(chat)
        turn = tab.turn if not run and isinstance(tab, Tab) and tab.thread == thread else follow.facts.turn if follow else None
        return turn.since if isinstance(turn, Idle) else 0.0

    def older(self, chat: str, before: int) -> tuple[tuple[Item, ...], int]:
        """The items before a byte offset, and where they start (0 = the start of the chat)."""
        tab = self._tab(chat)
        path, size = self._path(chat, tab), OLDER
        while True:
            start = max(0, before - size)
            found, _ = records(path, start, before + RESULTS)
            with self._lock:
                items = self._items(chat, tab, {}, set(), found)
            kept = tuple(sorted((item for item in items.values() if item.n < before), key=lambda item: item.n))
            if kept or not start:
                return kept, found[0][1] if start else 0
            size *= 4                           # one record can be larger than the window

    def detail(self, chat: str, id: str, call: int, result: int) -> Detail:
        tab = self._tab(chat)
        path = self._path(chat, tab)
        return DETAIL[tab.agent](id, _record(path, call), _record(path, result))


def _record(path: str, at: int) -> Obj:
    if at < 0:
        return Obj(None)
    for size in (64 * KB, 1024 * KB, 32 * 1024 * KB):       # most records are small, one with images is not
        found, _ = records(path, at, at + size)
        if found and found[0][1] == at:
            return found[0][0]
    raise Miss(404, 'no-record', 'The transcript has no record there.')

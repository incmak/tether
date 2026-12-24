"""Transcripts: the facts of every tab, the items of the chats that a page shows. Package P1."""
from collections.abc import Iterator
from contextlib import contextmanager

from v2.facts import EMPTY, Facts
from v2.store import Store
from v2.types import Detail, Item
from v2.v1 import V1, Entry


class Miss(Exception):
    """The chat or the record is not there. mount.py answers with status and code."""
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code = status, code


class Chats:
    def __init__(self, v1: V1, store: Store) -> None:
        self._v1, self._store = v1, store

    def facts(self, tab: Entry) -> Facts:
        return EMPTY

    @contextmanager
    def showing(self, chat: str) -> Iterator[None]:
        """While it is open, step() keeps the chat up to date. The newest items are in the store before it yields."""
        yield

    def shown(self) -> frozenset[str]:
        return frozenset()

    def older(self, chat: str, before: int) -> tuple[tuple[Item, ...], int]:
        return (), 0

    def detail(self, chat: str, id: str, call: int, result: int) -> Detail:
        raise Miss(404, 'no-record', 'Not built yet.')

    def step(self) -> None:
        return

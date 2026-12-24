"""The latest value of every key. The sequence number is the only log."""
import secrets
import threading
from dataclasses import dataclass
from typing import TypeAlias

from v2.types import Account, Item, Tab

Value: TypeAlias = Tab | Account | Item
CHAT_ITEMS = 400


@dataclass(frozen=True, slots=True)
class Row:
    key: str                        # 'tab/%12', 'account/claude', 'item/<chat key>#<item id>'
    seq: int
    value: Value | None             # None = the tab or account is gone


class Store:
    def __init__(self) -> None:
        self.epoch = secrets.token_hex(6)
        self._rows: dict[str, Row] = {}
        self._seq = 0
        self._changed = threading.Condition()

    def put(self, key: str, value: Value | None) -> None:
        with self._changed:
            before = self._rows.get(key)
            if (before.value if before else None) == value:
                return
            self._seq += 1
            self._rows[key] = Row(key, self._seq, value)
            self._changed.notify_all()

    def get(self, key: str) -> Value | None:
        with self._changed:
            row = self._rows.get(key)
            return row.value if row else None

    def after(self, seq: int, chat: str, chat_seq: int) -> tuple[list[Row], int]:
        """Tabs and accounts above seq, items of `chat` above chat_seq, in order; and the current number."""
        prefix = f'item/{chat}#'
        with self._changed:
            rows = [row for key, row in self._rows.items()
                    if (row.seq > chat_seq and key.startswith(prefix) if key.startswith('item/') else row.seq > seq)]
            return sorted(rows, key=lambda row: row.seq), self._seq

    def wait(self, seq: int, timeout: float) -> bool:
        """True when something changed after seq."""
        with self._changed:
            return self._changed.wait_for(lambda: self._seq > seq, timeout)

    def forget_chat(self, chat: str, keep: int = 0) -> None:
        """Drop the oldest items from memory. The page keeps its own copy: this is not a deletion."""
        prefix = f'item/{chat}#'
        with self._changed:
            keys = sorted((key for key in self._rows if key.startswith(prefix)), key=lambda key: self._rows[key].seq)
            for key in keys[:len(keys) - keep]:
                del self._rows[key]

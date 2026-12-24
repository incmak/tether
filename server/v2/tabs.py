"""One pass over all panes: builds each Tab. Package P1."""
from v2.accounts import Accounts
from v2.chats import Chats
from v2.store import Store
from v2.v1 import V1


class Tabs:
    def __init__(self, v1: V1, store: Store, chats: Chats, accounts: Accounts) -> None:
        self._v1, self._store, self._chats, self._accounts = v1, store, chats, accounts

    def step(self) -> None:
        return

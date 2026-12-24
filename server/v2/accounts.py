"""Model lists and usage, checked in the background. Package P1."""
from v2.store import Store
from v2.types import Agent
from v2.v1 import V1


class Accounts:
    def __init__(self, v1: V1, store: Store) -> None:
        self._v1, self._store = v1, store

    def step(self, agent: Agent) -> None:
        """One check when it is due. May block 30 s."""

    def check(self, agent: Agent, apart: float) -> None:
        """Makes usage due, at least `apart` seconds after the last check."""

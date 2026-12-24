"""Change model, effort or Ultracode, and prove it. Package P5."""
from v2.store import Store
from v2.types import Change, Outcome, Refused
from v2.v1 import V1


def change(v1: V1, store: Store, pane: str, thread: str, epoch: str, change: Change) -> Outcome:
    return Refused('Not built yet.')

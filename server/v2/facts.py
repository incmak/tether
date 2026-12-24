"""What the three agent files share: the facts of one transcript, and the two answers that need the status card."""
from dataclasses import dataclass
from typing import TypeAlias, TypeVar

from v2.types import Context, Fact, Item, Known, Tool, Turn, Unknown

T = TypeVar('T')

Items: TypeAlias = tuple[Item, ...] | str       # str = the name of a record type that v2 does not know
Open: TypeAlias = dict[str, Tool]               # tool calls that wait for a result, by call id (agy: by step number)


@dataclass(frozen=True, slots=True)
class Facts:
    """The fold of one transcript. It reads no clock, no screen and no other file."""
    turn: Turn
    model: Fact[str]
    effort: Fact[str]
    ultracode: Fact[bool]
    context: Fact[Context]
    queue: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Ask:
    """The source says that the agent waits, or it cannot tell. tabs.py reads v1's status card."""
    why: str
    since: float


NO_RECORD = Unknown('No record yet', 0.0)
EMPTY = Facts(NO_RECORD, NO_RECORD, NO_RECORD, NO_RECORD, NO_RECORD, ())


def newest(a: Fact[T], b: Fact[T]) -> Fact[T]:
    """The value that its source gave last. A known value beats an unknown one. This is the only "latest wins" rule."""
    if isinstance(b, Known) and (not isinstance(a, Known) or b.at > a.at):
        return b
    return a

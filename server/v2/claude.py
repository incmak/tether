"""Claude: what a tab does, which model it uses and what waits in its queue. Package P2."""
from v2.codec import Obj
from v2.facts import NO_RECORD, Ask, Facts
from v2.types import Controls, Fact, Held, Model, Turn, Unsupported
from v2.v1 import V1, Entry


def facts(before: Facts, record: Obj) -> Facts:
    """Pure fold of one transcript record. Runs for every tab."""
    return before


def live(v1: V1, tab: Entry, facts: Facts, now: float) -> Facts:
    """Adds the cheap outside sources with newest()."""
    return facts


def turn(v1: V1, tab: Entry, facts: Facts, now: float) -> Turn | Ask:
    return facts.turn


def controls(v1: V1, tab: Entry, facts: Facts, screen: Fact[str], models: tuple[Model, ...]) -> Controls:
    return Controls(facts.model, facts.effort, facts.ultracode, NO_RECORD, (), 'chat', Unsupported('Not built yet.'))


def queue(v1: V1, tab: Entry, facts: Facts, screen: Fact[str]) -> Fact[tuple[Held, ...]]:
    return NO_RECORD


def models(rows: tuple[Obj, ...]) -> tuple[Model, ...]:
    return ()


def receipt(record: Obj) -> str:
    """The text of a slash-command receipt, or ''. facts() and controls.py share it."""
    return ''

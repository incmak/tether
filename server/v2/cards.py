"""v1's status card as a Turn: Pick, Form or Look. Package P1."""
from v2.codec import Obj
from v2.facts import Ask
from v2.types import Turn, Unknown
from v2.v1 import V1, Entry


def waiting(v1: V1, tab: Entry, card: Obj, ask: Ask) -> Turn:
    return Unknown(ask.why, ask.since)

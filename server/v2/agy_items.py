"""Antigravity transcript records as chat items. Runs only for an opened chat. Package P4."""
from v2.codec import Obj
from v2.facts import Items, Open
from v2.types import Detail


def items(open: Open, record: Obj, n: int) -> Items:
    """The changed items, or the name of a record type that v2 does not know."""
    return ()


def detail(id: str, call: Obj, result: Obj) -> Detail:
    return Detail('', '', 'text', False, 0)

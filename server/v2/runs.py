"""Subagents, workflow agents, shells and monitors of a tab. Package P1."""
from v2.types import Run
from v2.v1 import V1, Entry


def runs(v1: V1, tab: Entry) -> tuple[Run, ...]:
    return ()


def transcript(v1: V1, tab: Entry, run: str) -> str:
    """The path of a run's own transcript."""
    return v1.worker_transcript(tab, run)

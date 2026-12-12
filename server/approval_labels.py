"""Resolve the one-time and reject choices in a terminal approval.

respond_approval answers "approve" and "reject" with these rows, and a push notification offers Approve and Deny only
when both rows resolve here, so a button never asks for a row the server cannot find (B967)."""
import re


APPROVAL_ONCE = re.compile(r'Yes(?:,\s*(?:proceed|allow once|allow this (?:time|request)))?(?:\s*\(y\))?\.?', re.I)
APPROVAL_REJECT = re.compile(r'(?:No\b|Reject\b|Cancel\b|Exit\b|Don.t trust\b|Do not trust\b)', re.I)


def one_time_index(texts, *, agy_once=None):
    """agy_once: the one-time row of an Antigravity chooser that terminal_input.approval read whole, row for row
    (terminal_input.AGY_CHOOSERS). Claude and Codex never print those labels, and another question may give the words
    another meaning, so they count nowhere else."""
    return next((i for i, text in enumerate(texts)
                 if APPROVAL_ONCE.fullmatch(text) or agy_once is not None and text == agy_once), None)


def reject_index(texts):
    return next((i for i, text in enumerate(texts) if APPROVAL_REJECT.match(text)), None)

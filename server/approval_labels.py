"""Resolve the one-time and reject choices in a terminal approval.

respond_approval answers "approve" and "reject" with these rows, and a push notification offers Approve and Deny only
when both rows resolve here, so a button never asks for a row the server cannot find (B967)."""
import re


APPROVAL_ONCE = re.compile(r'Yes(?:,\s*(?:proceed|allow once|allow this (?:time|request)))?(?:\s*\(y\))?\.?', re.I)
APPROVAL_REJECT = re.compile(r'(?:No\b|Reject\b|Cancel\b|Exit\b|Don.t trust\b|Do not trust\b)', re.I)
# Antigravity CLI 1.5.22 to 1.5.25 labels the one-time row of its "Run this command?" chooser so (live captures in
# fixtures/antigravity_1.5.25_approval). It counts only when terminal_input.approval read that whole chooser on an
# Antigravity pane: Claude and Codex never print it, and another question may give the words another meaning.
AGY_RUN_ONCE = 'Yes, run command'


def one_time_index(texts, *, agy_command=False):
    return next((i for i, text in enumerate(texts)
                 if APPROVAL_ONCE.fullmatch(text) or agy_command and text == AGY_RUN_ONCE), None)


def reject_index(texts):
    return next((i for i, text in enumerate(texts) if APPROVAL_REJECT.match(text)), None)

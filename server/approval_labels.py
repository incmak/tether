"""Resolve the one-time and reject choices in a terminal approval."""
import re


APPROVAL_ONCE = re.compile(
    r'(?i:Yes(?:,\s*(?:proceed|allow once|allow this (?:time|request)))?(?:\s*\(y\))?\.?)'
    r'|Yes, run command'
)
APPROVAL_REJECT = re.compile(r'(?:No\b|Reject\b|Cancel\b|Exit\b|Don.t trust\b|Do not trust\b)', re.I)


def one_time_index(texts):
    return next((i for i, text in enumerate(texts) if APPROVAL_ONCE.fullmatch(text)), None)


def reject_index(texts):
    return next((i for i, text in enumerate(texts) if APPROVAL_REJECT.match(text)), None)

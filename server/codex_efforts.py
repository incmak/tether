"""Codex reasoning efforts: the one list that Tether's Codex readers share (B1337).

Source: codex-rs rust-v0.177.3, protocol/src/openai_models.rs (ReasoningEffort and its as_str() wire names)
and tui/src/chatwidget/model_popups.rs (reasoning_effort_label, the picker labels). The receipt and the status
line use the wire name; the picker uses the label. Max and Ultra sit under "More reasoning…".

Codex adds levels between releases (0.177.3 added Persistent). A reader must still read a screen with a level
that is not in this list, and refuse only a write to that level. Add each new level here, once.
"""
import re

LABELS = {'none': 'None', 'minimal': 'Minimal', 'low': 'Low', 'medium': 'Medium', 'high': 'High',
          'xhigh': 'Extra high', 'max': 'Max', 'ultra': 'Ultra', 'persistent': 'Persistent'}
ADVANCED = ('max', 'ultra')
# Older Codex versions wrote "extra high" in the status line.
WORDS = tuple(sorted({*LABELS, 'extra high'}, key=len, reverse=True))
PATTERN = '|'.join(re.escape(word) for word in WORDS)


def wire(label):
    """The wire name for a picker label or a status word: "Extra high" -> "xhigh"."""
    level = ' '.join(label.casefold().split())
    return 'xhigh' if level == 'extra high' else level


def known(label):
    return wire(label) in LABELS

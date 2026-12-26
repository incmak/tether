"""Codex reasoning efforts and model names: the one list that Tether's Codex readers share (B1337).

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
# A model name as Codex draws it in its status row and /model list (B1668): "GPT-6.2-Sol", "GPT-6.1 Terra", and from
# 0.180.0 "GPT-6.2 Sol" and "GPT-5.6 Luna (US cross-region)" (tui/src/model_catalog.rs, format_model_display_name).
# Case matters, also inside a pattern that ignores it: every name word starts with a capital, and Codex draws the effort
# and the speed after it in lower case. A slug that is not in Codex's catalog ("gpt-6.2-sol") is not matched here.
MODEL_NAME = r'(?-i:GPT-(?:\d[\w.]*|Reserve)(?:[ -][A-Z][\w.]*)*(?: \([^()·]+\))?|Luna Reserve)'


def wire(label):
    """The wire name for a picker label or a status word: "Extra high" -> "xhigh"."""
    level = ' '.join(label.casefold().split())
    return 'xhigh' if level == 'extra high' else level


def known(label):
    return wire(label) in LABELS

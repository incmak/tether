"""Claude Code footer key hints in one case for every version (B1485).

Claude Code 2.1.346 writes the names of named keys in lower case ("enter to confirm · esc to cancel", "enter/space to
close"). The screen parsers compare hints in the case earlier versions used, so each reads both. Only Enter, Esc, Tab
and Space change: a single-letter key ("x to stop", "c to copy") stays as written, because a capital letter is a
different key (claude_dialog._key). Only a footer whose every part is a key hint changes; answer or output text that
merely contains a hint ("Press esc to close") stays as written, so it cannot pass for a footer.
"""

import re

KEYS = {'enter': 'Enter', 'esc': 'Esc', 'tab': 'Tab', 'space': 'Space'}
_HINT = re.compile(r'(?m)(^\s*|· )((?:enter|esc|tab|space)(?:/(?:enter|esc|tab|space))*)(?=\s+to\b)')


def earlier_case(text):
    """One footer (its wrapped rows may be joined by newlines) in the earlier case when every part is a key hint
    ("esc to close" -> "Esc to close"); any other text unchanged."""
    import claude_dialog  # claude_dialog imports this module

    return key_case(text) if claude_dialog.hints(' '.join(text.split())) else text


def key_case(text):
    """`text` with each lower-case named-key hint in the earlier case, ungated: only for a caller that then compares
    every part with its own exact list of hints."""
    return _HINT.sub(lambda m: m[1] + '/'.join(KEYS[key] for key in m[2].split('/')), text)


def footer_block(lines):
    """The rows after the last blank row: Claude draws a dialog's key hints below its body, after a blank row."""
    end = len(lines)
    while end and not lines[end - 1].strip():
        end -= 1
    start = end
    while start and lines[start - 1].strip():
        start -= 1
    return lines[start:end]


# The rule that opens a Claude panel starts at column 0: "▔", or "─" as around the input box (2.1.358, since 2026-12-25).
# It can carry a banner at its right end ("▔▔▔ ◐ medium · /effort ▔")
# or be a banner on its own (" You've used 87% … ▔"). Chat rows, prompts and notices never have this form.
_PANEL_RULE = re.compile(r'[▔─]{20,}|(?=.{40})(?:[▔─]+ \S.*| [^\s●❯⎿✻].*) [▔─]')


def panel_rule(line):
    return _PANEL_RULE.fullmatch(line.rstrip()) is not None

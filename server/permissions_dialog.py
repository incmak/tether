"""Pure parsing of Claude Code's /permissions dialog captures."""
import re

import claude_hints
import detection_rules


SGR = re.compile(r'\x1b\[([0-9;]*)m')
TAB_ROW = detection_rules.pattern('claude', 'PERMISSIONS_TAB_ROW', groups=1)
HINT = detection_rules.pattern('claude', 'PERMISSIONS_HINT')
TAB_NAMES = {'Recently blocked', 'Allow', 'Ask', 'Deny', 'Auto mode', 'Workspace'}
LIST_HINTS = {'↑/↓ to navigate', '↓ to navigate', '↓ to select', 'Enter to select', 'Enter to confirm'}


def highlighted_text(line, include_inverse=True):
    """Return text spans with a background or inverse, excluding color parameters."""
    background = inverse = False
    spans = []
    parts = []
    start = 0
    for match in SGR.finditer(line):
        if background or (include_inverse and inverse):
            parts.append(line[start:match.start()])
        codes = iter(int(code or 0) for code in match[1].split(';'))
        for code in codes:
            if code in (38, 48, 58):
                mode = next(codes, None)
                for _ in range(1 if mode == 5 else 3 if mode == 2 else 0):
                    next(codes, None)
                if code == 48:
                    background = True
            elif code == 0:
                background = inverse = False
            elif 40 <= code <= 47 or 100 <= code <= 107:
                background = True
            elif code == 49:
                background = False
            elif code in (7, 27):
                inverse = code == 7
        if not (background or (include_inverse and inverse)) and parts:
            spans.append(''.join(parts))
            parts = []
        start = match.end()
    if background or (include_inverse and inverse):
        parts.append(line[start:])
    if parts:
        spans.append(''.join(parts))
    return spans


# The body under the tab row, one form per tab, as Claude 2.1.318 to 2.1.358 draws it. The rule tabs and Workspace were
# captured. The filled Recently blocked list is taken from the dialog's source in 2.1.337: a notice can stand above it.
_INTRO = r'\n*(?P<intro>(?:[^\s❯›⌕│╭].*\n)+)'
_ROWS = r'\n(?P<rows>(?:(?:[❯›] |  ).*\n)+|No rules match ".*"\n)\n*'
_RULES = re.compile(_INTRO + r'(?:\n⌕ (?P<query>.*)\n|\n?╭─+╮\n│ ⌕ (?P<boxed>.*)│\n╰─+╯\n)' + _ROWS)
_WORKSPACE = re.compile(_INTRO + r'\nStarted in:.*\n(?: +\S.*\n)*' + _ROWS)
_BLOCKED = re.compile(r"(?:(?:Marks cleared|This row can['’]t be approved here): .*\n)?"
                      r'Commands auto mode recently blocked\.\s+Approving\s+adds\s+no\s+rule\.\n\s*\S')
_NO_BLOCKS = re.compile(r'No recent blocks\. Commands auto mode blocks will appear here\.')
_WORKSPACE_INTRO = 'Claude Code can read files in the workspace'


def _first_row(rows, name):
    """The list starts with its own first entry. A short pane scrolls that entry away and shows "↑ 4 more"."""
    top = re.sub(r'^\d+\. ', '', rows.split('\n')[0][2:].strip())
    return top == name or re.fullmatch(r'↑ \d+ more', top) is not None


def verified_body(tab, above, body):
    """True when the rows under the tab row are laid out as Claude draws this tab. A header and a footer alone do not
    prove what is between them, so keys need this too (B1499)."""
    shown = [line.rstrip() for line in body]
    if not claude_hints.panel_rule(above) or any(line and not line.startswith('  ') for line in shown):
        return False
    indent = min((len(line) - len(line.lstrip()) for line in shown if line), default=0)
    text = ''.join(line[indent:] + '\n' for line in shown)
    if tab == 'Recently blocked':
        return (_BLOCKED.match(text.lstrip('\n')) is not None
                or _NO_BLOCKS.fullmatch(' '.join(text.split())) is not None)
    found = (_WORKSPACE if tab == 'Workspace' else _RULES).fullmatch(text)
    if found is None:
        return False
    intro = ' '.join(found['intro'].split())
    if tab == 'Workspace':
        return intro.startswith(_WORKSPACE_INTRO) and _first_row(found['rows'], 'Add directory…')
    if not intro.startswith('Extra rules for auto mode.' if tab == 'Auto mode' else 'Claude Code '):
        return False
    # A typed search shows matching rules only, without the "Add a new rule…" row.
    searching = (found['query'] or found['boxed'] or '').strip() not in ('', 'type to search', 'Search…')
    return searching or _first_row(found['rows'], 'Add a new rule…')


def parse(screen: str, styled: str | None) -> dict | None:
    lines = SGR.sub('', screen).splitlines()
    rows = [index for index, line in enumerate(lines) if TAB_ROW.match(line)]
    if not rows:
        return None
    row = rows[-1]
    tabs = re.split(r'\s{2,}', lines[row].strip())[1:]
    tab_rows = 1
    if row + 1 < len(lines):
        following = lines[row + 1]
        first_tab = TAB_ROW.match(lines[row]).start(1)
        if following.strip() and len(following) - len(following.lstrip()) == first_tab:
            more = re.split(r' {2,}', following.strip())
            if set(more) <= TAB_NAMES.difference(tabs) and len(set(more)) == len(more):
                tabs.extend(more)  # the narrow pane continues the tab row at the first tab's column
                tab_rows += 1
    styled_lines = styled.splitlines() if styled else []
    styled_rows = [index for index, line in enumerate(styled_lines) if TAB_ROW.match(SGR.sub('', line))]
    styled_row = styled_rows[-1] if styled_rows else None
    styled_tabs = styled_lines[styled_row:styled_row + tab_rows] if styled_row is not None else []
    # The active tab has a background colour; once the list has focus, Claude shows it in inverse instead.
    tab = None
    for inverse in (False, True):
        marked_tabs = set(tabs).intersection(
            span.strip() for line in styled_tabs for span in highlighted_text(line, include_inverse=inverse))
        if marked_tabs:
            tab = next(iter(marked_tabs)) if len(marked_tabs) == 1 else None
            break
    start = row + tab_rows
    end = next((index for index in range(start, len(lines))
                if HINT.search(lines[index]) or LIST_HINTS.intersection(lines[index].strip().split(' · '))), len(lines))
    if any(line.strip() for line in lines[end + 1:]):
        return None  # A newer input box or other content makes this dialog history.
    body = lines[start:end]
    verified = verified_body(tab, lines[row - 1] if row else '', body)
    while body and not body[-1].strip():
        body.pop()
    indent = min((len(line) - len(line.lstrip()) for line in body if line.strip()), default=0)
    body = [line[indent:] if line.strip() else '' for line in body]
    marked_rows = []
    for index, line in enumerate(body):
        at = styled_row + tab_rows + index if styled_row is not None else len(styled_lines)
        if (line.lstrip().startswith(('❯', '›')) or
                at < len(styled_lines) and any(span.strip() for span in highlighted_text(styled_lines[at]))):
            marked_rows.append(index)
    return {'tabs': tabs, 'tab': tab, 'verified': verified, 'lines': body,
            'selected': marked_rows[0] if len(marked_rows) == 1 else None,
            'hint': lines[end].strip() if end < len(lines) else '',
            'empty': tab == 'Recently blocked' and any('No recent blocks' in line for line in body)}

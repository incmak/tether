"""Antigravity screens for tests of the send."""
import terminal_input as terminal


def with_draft(screen, text):
    """An agy capture with an empty composer, redrawn with `text` in it. The captures in antigravity_1.6.3_drafts
    prove the row breaks; this only spares the tests of the send one capture for each message."""
    rows = screen.splitlines()
    plain = [terminal.ANSI_SGR.sub('', row).rstrip() for row in rows]
    start, end, _ = terminal._antigravity_composer(plain)
    width = len(plain[start - 1])
    lines = text.rstrip('\n').replace('\t', '    ').split('\n')
    drawn = [row for line in lines for row in terminal._agy_wrapped(line, width - 3)]
    if len(lines) > 15:
        drawn = [f'[Pasted text #1 +{len(lines)} lines]']
    elif len(text) > 1000:
        drawn = [f'[Pasted text #1 {len(text)} chars]']
    elif len(drawn) > terminal.AGY_COMPOSER_ROWS:
        hidden = len(drawn) - terminal.AGY_COMPOSER_ROWS
        drawn = [f'↑ {hidden} more lines', *drawn[hidden:]]
    rows[start:end] = ['> ' + drawn[0], *('  ' + row for row in drawn[1:])]
    return '\n'.join(row.replace('? for shortcuts', ' ' * 15) for row in rows)

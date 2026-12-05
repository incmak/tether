"""Save and update the backlog claims of a tab that Tether closes."""
import re
import sys
import time

import backlog

LOCK_WAIT = 2.0
LOCK_POLL = 0.05
SESSION_REF = re.compile(r'\btmux \$[0-9]+\b')


def _open_items(lines):
    for at, line in enumerate(lines):
        item = backlog.ITEM.fullmatch(line)
        if item and item[1] == ' ' and (number := backlog.ID.search(line)):
            yield f'B{number[1]}', at, backlog._item_end(lines, at)


def capture(pane, chat):
    """Record the exact last Doing line of each open item this pane and chat own."""
    if not pane or not chat:
        return []
    try:
        lines = backlog._lines(backlog.read()['text'])
        claims = []
        for ref, at, end in _open_items(lines):
            doing = backlog._last_status(lines[at + 1:end], '- Doing:')
            if (doing and backlog.PANE_REF.findall(doing) == [pane]
                    and backlog.CHAT_REF.findall(doing) == [chat]):
                claims.append({'id': ref, 'doing': doing})
        return claims
    except Exception as error:
        print(f'backlog: could not capture claims: {error!r}', file=sys.stderr)
        return []


def _edit(current, claims, replacement):
    lines = backlog._lines(current)
    changed = []
    # Work from the end so all item offsets stay valid as lines are inserted or removed.
    for ref, at, end in reversed(list(_open_items(lines))):
        if ref not in claims:
            continue
        saved = claims[ref]
        doing = backlog._last_status(lines[at + 1:end], '- Doing:')
        if doing != saved and (doing is not None or replacement is None):
            continue
        new_line = replacement(saved) if replacement is not None else None
        if new_line == doing:
            continue
        if doing is None:
            lines.insert(at + 1, new_line)
        else:
            index = next(index for index in range(end - 1, at, -1) if lines[index] == doing)
            lines[index:index + 1] = [new_line] if new_line is not None else []
        changed.append(ref)
    if changed:
        backlog._replace(current, backlog.with_ids('\n'.join(lines) + '\n', current), audit_before=current)
    return list(reversed(changed))


def _change(claims, action, replacement=None):
    try:
        if not claims:
            return []
        by_id = {claim['id']: claim['doing'] for claim in claims}
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            with backlog._try_locked() as locked:
                if locked:
                    return _edit(backlog.read()['text'], by_id, replacement)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(LOCK_POLL, remaining))
            if time.monotonic() >= deadline:
                break
        print(f'backlog: could not {action} claims: the backlog lock is busy.', file=sys.stderr)
    except Exception as error:
        print(f'backlog: could not {action} claims: {error!r}', file=sys.stderr)
    return []


def release(claims):
    """Remove claims that still match the close snapshot. Return the IDs changed."""
    return _change(claims, 'release')


def restore(claims, old_pane, new_pane, session_id):
    """Restore claims still available to the reopened tab. Return the IDs changed."""
    def rebind(line):
        line = backlog.PANE_REF.sub(lambda match: f'pane {new_pane}' if match[1] == old_pane else match[0], line)
        return SESSION_REF.sub(lambda _: f'tmux {session_id}', line)

    return _change(claims, 'restore', rebind)

"""Save and update the backlog claims of a tab that Tether closes."""
import re
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar

import backlog

LOCK_WAIT = 2.0
LOCK_POLL = 0.05
SESSION_REF = re.compile(r'\btmux \$[0-9]+\b')
# B683 (not merged yet: backlog.HANDOFF there) reserves an item for a new tab with the handing tab's own Doing
# line plus this marker. The reservation must outlive the handing tab until the new tab runs start.
HANDOFF = ' · handoff to a new tab'
_deadline = ContextVar('backlog_claim_deadline', default=None)


@contextmanager
def budget(seconds=LOCK_WAIT):
    """Share one lock deadline across a close or an Undo/Redo step."""
    deadline = time.monotonic() + seconds
    outer = _deadline.get()
    token = _deadline.set(deadline if outer is None else min(outer, deadline))
    try:
        yield
    finally:
        _deadline.reset(token)


def _with_lock(action, change):
    try:
        deadline = _deadline.get()
        if deadline is None:
            deadline = time.monotonic() + LOCK_WAIT
        while True:
            with backlog._try_locked() as locked:
                if locked:
                    return change(backlog.read()['text'])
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


def _open_items(lines):
    for at, line in enumerate(lines):
        item = backlog.ITEM.fullmatch(line)
        if item and item[1] == ' ' and (number := backlog.ID.search(line)):
            yield f'B{number[1]}', at, backlog._item_end(lines, at)


def capture(pane, chat):
    """Record the exact last Doing line of each open item this pane and chat own. A line without a chat (an Antigravity
    tab writes none) is owned by its pane alone, as in backlog._names (B1453). chat: None when the pane cannot prove it;
    then only such lines match."""
    if not pane:
        return []

    def collect(current):
        lines = backlog._lines(current)
        claims = []
        for ref, at, end in _open_items(lines):
            doing = backlog._last_status(lines[at + 1:end], '- Doing:')
            if (doing and HANDOFF not in doing and backlog.PANE_REF.findall(doing) == [pane]
                    and backlog.CHAT_REF.findall(doing) in ([chat] if chat else [], [])):
                claims.append({'id': ref, 'doing': doing})
        return claims

    # No lock: the backlog is replaced atomically (os.replace), and the release compares the exact line under the
    # lock. A busy lock must not cost the capture: Undo needs the claims to move the line (B676 review 2).
    try:
        return collect(backlog.read()['text'])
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
    if not claims:
        return []

    def change(current):
        by_id = {claim['id']: claim['doing'] for claim in claims}
        return _edit(current, by_id, replacement)

    return _with_lock(action, change)


def release(claims):
    """Remove claims that still match the close snapshot. Return the IDs changed."""
    return _change(claims, 'release')


def rebind_doing(line, old_pane, new_pane, session_id):
    line = backlog.PANE_REF.sub(lambda match: f'pane {new_pane}' if match[1] == old_pane else match[0], line)
    return SESSION_REF.sub(lambda _: f'tmux {session_id}', line)


def restore(claims, old_pane, new_pane, session_id):
    """Restore claims still available to the reopened tab. Return the IDs changed."""
    return _change(claims, 'restore', lambda line: rebind_doing(line, old_pane, new_pane, session_id))


def gone(doing, panes, chats, waiting):
    """Whether the tab a Doing line names is gone, so its claim is free (B1457). Tether checks liveness instead of a
    lease timer: it knows its panes. panes: every live pane -> the chat it proves, or None. chats: the proven chats of
    all live panes. waiting: chats auto-resume may bring back. Anything unclear counts as alive."""
    if not doing.lstrip().startswith('- Doing:') or HANDOFF in doing:
        return False
    owner = backlog._doing_owner(doing.split(':', 1)[1].strip())
    found_panes = backlog.PANE_REF.findall(owner)
    found_chats = backlog.DOING_CHAT.findall(owner) or backlog.CHAT_REF.findall(owner)
    if len(found_panes) != 1 or len(found_chats) > 1:
        return False
    pane, chat = found_panes[0], (found_chats or [None])[0]
    if chat and (chat in chats or chat in waiting):
        return False
    if pane in panes:
        current = panes[pane]
        return bool(chat and current and current != chat)
    return True

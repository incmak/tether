"""Bind a screen approval to one request instance."""
from collections import OrderedDict
import hashlib
import os
import re
import secrets
import threading

import claude_hooks


PROCESS_NONCE = secrets.token_hex(16)
_LIMIT = 512
_sightings = OrderedDict()
_lock = threading.Lock()
_epoch = 0


def _anchor(entry):
    if entry.get('agent') in ('claude', 'codex'):
        thread = entry.get('thread')
        if not entry.get('ambiguous') and claude_hooks.valid_session(thread):
            try:
                state = claude_hooks.read_state(thread)
                if isinstance(state, dict) and state.get('session_id') == thread:
                    nonce = state.get('permission_nonce')
                    if isinstance(nonce, str) and re.fullmatch(r'[0-9a-f]{32}', nonce):
                        return nonce
            except (OSError, ValueError):
                pass
    elif entry.get('agent') == 'antigravity' and (path := entry.get('transcript')):
        try:
            # Discovery already resolves the transcript path for this conversation.
            info = os.stat(path)
            return f'{info.st_ino}:{info.st_size}:{info.st_mtime_ns}'
        except (OSError, ValueError):
            pass
    return 'none'


def _record(entry, text, *, answered=False, anchored=True):
    global _epoch
    pane = entry.get('id')
    if pane is None:
        return None
    key = (pane, entry.get('pane_pid'), entry.get('pane_start'))
    with _lock:
        anchor = _anchor(entry) if text and anchored else 'none'
        context = (entry.get('agent'), entry.get('thread'), entry.get('owner_pid'), entry.get('process_start'), anchor)
        seen = _sightings.get(key)
        if answered or seen is None or seen['text'] != text or seen['context'] != context:
            # Allocate across panes so a new or evicted key cannot reuse an old epoch.
            _epoch += 1
            seen = _sightings[key] = {'text': text, 'context': context, 'n': _epoch}
        _sightings.move_to_end(key)
        if len(_sightings) > _LIMIT:
            _sightings.popitem(last=False)
        if text:
            return hashlib.sha256(f"{text}\0{anchor}\0{PROCESS_NONCE}:{seen['n']}".encode()).hexdigest()
    return None


def observe(entry, text, *, anchored=True):
    """Return the instance ID, or record that no approval was visible.

    A folder-trust prompt is not a tool request: no hook fires for it, and Antigravity writes its first transcript
    records while it waits (B679 live probe). It is bound by the server epoch and the process context only."""
    return _record(entry, text, anchored=anchored)


def answered(entry):
    """Invalidate the ID as soon as Tether submits the answer."""
    _record(entry, None, answered=True)

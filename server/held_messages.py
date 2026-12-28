"""Messages that Tether keeps for a direct tab whose host started before hosts could queue (B1944).

Such a host refuses a message while its agent works. Tether keeps the message here instead, and sends it when the turn
ends (agy_acp.deliver_held). An entry belongs to one host start and one conversation: it is never sent to another.
Like the host queue (B1930), an entry is 'held' when it will not be sent by itself: after a failed send, or when its
host or conversation changed. A held entry waits until the person takes it back. The file survives a server restart.
"""
import json
import os
from threading import Lock
import time
import uuid

import paths

MAX_MESSAGES = 20
MAX_BYTES = 256 << 10
_LOCK = Lock()
_CACHE = {}  # path -> {pane: [entry]}


def _path():
    return paths.acp_runtime() / 'tether-held.json'


def _load():
    """The saved messages. RuntimeError when the file cannot be read: Tether then neither sends, replaces a host, nor
    writes over it, and tries the file again on the next call."""
    path = _path()
    if path in _CACHE:
        return _CACHE[path]
    try:
        raw = json.loads(path.read_text())
        data = {pane: [_entry(e) for e in entries] for pane, entries in raw.items() if isinstance(entries, list)}
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise RuntimeError('Tether could not read the queued messages of direct tabs.') from exc
    for entries in data.values():
        for entry in entries:
            if entry['sending']:  # the server stopped during this send: the agent may have it
                entry.update(sending=False, held=True, unsure=True)
    _CACHE[path] = data
    return data


def _entry(e):
    return {'id': str(e['id']), 'text': str(e['text']), 'time': float(e['time']), 'instance': str(e['instance']),
            'session': str(e['session']), 'held': bool(e['held']), 'sending': bool(e['sending']),
            'unsure': bool(e['unsure'])}


def _save(data):
    path = _path()
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    content = json.dumps({pane: entries for pane, entries in data.items() if entries})
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, 'w') as out:
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def entries(pane):
    with _LOCK:
        return [dict(e) for e in _load().get(pane, ())]


def waiting_panes():
    """Panes with a message that Tether still sends by itself."""
    with _LOCK:
        return [pane for pane, items in _load().items() if any(not e['held'] for e in items)]


def add(pane, instance, session, text, *, clock=time.time):
    """Keep one message. RuntimeError when it does not fit or cannot be saved: then Tether did not take it."""
    entry = {'id': f'tether-{uuid.uuid4().hex}', 'text': text, 'time': clock(), 'instance': instance,
             'session': session, 'held': False, 'sending': False, 'unsure': False}
    with _LOCK:
        data = _load()
        items = data.get(pane, [])
        if len(items) >= MAX_MESSAGES or len(json.dumps(items + [entry])) > MAX_BYTES:
            raise RuntimeError('Too much text waits in the queue. Cancel a queued message or wait for the turn to end.')
        data[pane] = items + [entry]
        try:
            _save(data)
        except OSError as exc:
            data[pane] = items
            raise RuntimeError('Tether could not save the queued message, so it did not take it.') from exc
    return entry['id']


def update(pane, ident, **fields):
    """Change one entry and save. False when the change could not be saved: it then holds in memory only."""
    with _LOCK:
        data = _load()
        for entry in data.get(pane, ()):
            if entry['id'] == ident:
                entry.update(fields)
        try:
            _save(data)
            return True
        except OSError:
            return False


def hold_all(pane):
    """Hold every message of this pane. False when the hold could not be saved: nothing changed then."""
    with _LOCK:
        data = _load()
        if not any(not e['held'] for e in data.get(pane, ())):
            return True
        before = [entry['held'] for entry in data[pane]]
        for entry in data[pane]:
            entry['held'] = True
        try:
            _save(data)
            return True
        except OSError:
            for entry, held in zip(data[pane], before):  # memory says what the file says: a retry saves again
                entry['held'] = held
            return False


def take(pane, ident=None, *, session):
    """Take back one entry of this session by id, or with no id every held one. Returns {'text', 'unsure'}, or None
    when the id is not here for this session. Refuses (RuntimeError) an entry that is being sent now."""
    with _LOCK:
        data = _load()
        items = data.get(pane, [])
        if ident is None:
            taken = [e for e in items if e['held'] and not e['sending'] and e['session'] == session]
        else:
            taken = [e for e in items if e['id'] == ident and e['session'] == session]
            if not taken:
                return None
            if taken[0]['sending']:
                raise RuntimeError('The agent is receiving this message now.')
        if taken:
            data[pane] = [e for e in items if e not in taken]
            try:
                _save(data)
            except OSError as exc:
                data[pane] = items
                raise RuntimeError('Tether could not save the change. Try again.') from exc
    return {'text': '\n\n'.join(e['text'] for e in taken), 'unsure': any(e['unsure'] for e in taken)}


def remove(pane, ident):
    with _LOCK:
        data = _load()
        data[pane] = [e for e in data.get(pane, ()) if e['id'] != ident]
        try:
            _save(data)
        except OSError:
            pass  # the message is sent; a restart now would show it as "Not sent", which says it may have arrived

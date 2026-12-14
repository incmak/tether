"""Personal notes, manual todos, and later action items for the user.

Stored separately from BACKLOG.md so agents never auto-pick these items.
The user can still start any item in an agent tab whenever they choose.

paths.TETHER/personal-notes/
  notes.json   active items, recently deleted items (kept 30 days), and next_id
  .lock        held for every read/write under fcntl.flock
"""
import contextlib
import fcntl
import hashlib
import json
import os
import tempfile
import time
from pathlib import Path

try:
    from . import paths
    from .projects import ProjectError, _sync_directory, invalid
except ImportError:
    import paths
    from projects import ProjectError, _sync_directory, invalid

KINDS = ('todo', 'note', 'later')
TITLE_LIMIT = 500
BODY_LIMIT = 10000
MAX_ITEMS = 2000
DELETED_AGE = 30 * 86400
MAX_FILE_BYTES = 8 * 1024 * 1024
# Reserve 64 KiB below MAX_FILE_BYTES so delete/clear_done can always add deleted_at without hitting 413.
SOFT_FILE_BYTES = MAX_FILE_BYTES - 65536


def folder():
    return paths.TETHER / 'personal-notes'


def _path():
    base = folder()
    path = base / 'notes.json'
    if base.is_symlink() or path.is_symlink():
        raise invalid('Personal notes is a link. Tether does not open it.')
    return path


def _deleted_path():
    base = folder()
    path = base / 'deleted.json'
    if base.is_symlink() or path.is_symlink():
        raise invalid('Personal notes trash is a link. Tether does not open it.')
    return path


def _open_lock():
    folder().mkdir(mode=0o700, parents=True, exist_ok=True)
    _path()
    _deleted_path()
    return os.open(folder() / '.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)


@contextlib.contextmanager
def _locked():
    handle = _open_lock()
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        os.close(handle)


def _empty():
    return {'next_id': 1, 'items': [], 'deleted': []}


def _load_deleted():
    path = _deleted_path()
    if not path.exists():
        return []
    raw = path.read_bytes()
    if not raw.strip():
        return []
    parsed = json.loads(raw.decode('utf-8'))
    return parsed if isinstance(parsed, list) else []


def _load():
    path = _path()
    deleted = _load_deleted()
    if not path.exists():
        return {'next_id': 1, 'items': [], 'deleted': deleted}
    raw = path.read_bytes()
    if len(raw) > MAX_FILE_BYTES:
        raise ProjectError(413, 'Personal notes file is too large.')
    if not raw.strip():
        return {'next_id': 1, 'items': [], 'deleted': deleted}
    data = json.loads(raw.decode('utf-8'))
    if not isinstance(data, dict):
        return {'next_id': 1, 'items': [], 'deleted': deleted}
    items = data.get('items') if isinstance(data.get('items'), list) else []
    legacy_deleted = data.get('deleted') if isinstance(data.get('deleted'), list) else []
    if legacy_deleted:
        seen = {item.get('id') for item in deleted if isinstance(item, dict)}
        deleted = deleted + [item for item in legacy_deleted if isinstance(item, dict) and item.get('id') not in seen]
    next_id = data.get('next_id')
    if not isinstance(next_id, int) or next_id < 1:
        next_id = 1
    return {'next_id': next_id, 'items': items, 'deleted': deleted}


def _atomic_write(path, payload):
    folder().mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder(), prefix=f'.{path.stem}-', suffix='.tmp')
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'wb') as out:
            out.write(payload)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
        _sync_directory(folder())
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _save(data, *, allow_shrink=False):
    active_doc = {'next_id': data['next_id'], 'items': data['items']}
    payload = json.dumps(active_doc, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    if not allow_shrink and len(payload) > MAX_FILE_BYTES:
        raise ProjectError(413, 'Personal notes file is too large. Delete some notes first.')
    deleted_payload = json.dumps(data['deleted'], ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    _atomic_write(_deleted_path(), deleted_payload)
    _atomic_write(_path(), payload)
    return payload


def _version(data):
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def _prune_deleted(data, now):
    cutoff = now - DELETED_AGE
    data['deleted'] = [item for item in data['deleted'] if (item.get('deleted_at') or 0) >= cutoff]


def _clean_title(value):
    if not isinstance(value, str):
        raise ValueError('Add a title for the note.')
    title = ' '.join(value.split())
    if not title:
        raise ValueError('Add a title for the note.')
    if len(title) > TITLE_LIMIT:
        raise ValueError(f'Keep the title under {TITLE_LIMIT} characters.')
    return title


def _clean_body(value):
    if value is None:
        return ''
    if not isinstance(value, str):
        raise ValueError('Details must be text.')
    body = value.replace('\r\n', '\n').strip()
    if len(body) > BODY_LIMIT:
        raise ValueError(f'Keep details under {BODY_LIMIT:,} characters.')
    return body


def _clean_kind(value):
    if value is None:
        return 'todo'
    if value not in KINDS:
        raise ValueError('Kind must be todo, note, or later.')
    return value


def _clean_link(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError('Invalid tab link.')
    pane = value.get('pane')
    if not isinstance(pane, str) or not pane.strip():
        raise ValueError('Invalid tab link.')
    out = {'pane': pane.strip()[:64]}
    for key in ('name', 'agent', 'thread'):
        raw = value.get(key)
        if isinstance(raw, str) and raw.strip():
            out[key] = raw.strip()[:120]
    return out


def _reply(data, extra=None):
    out = {'items': data['items'], 'deleted': data['deleted'], 'version': _version(data)}
    if extra:
        out.update(extra)
    return out


def listing(now=None):
    now = time.time() if now is None else now
    with _locked():
        data = _load()
        _prune_deleted(data, now)
        return _reply(data)


def add(title, body='', kind='todo', pinned=False, now=None):
    now = time.time() if now is None else now
    clean_title = _clean_title(title)
    clean_body = _clean_body(body)
    clean_kind = _clean_kind(kind)
    clean_pinned = bool(pinned)
    with _locked():
        data = _load()
        _prune_deleted(data, now)
        if len(data['items']) >= MAX_ITEMS:
            raise ProjectError(413, f'Personal notes is full ({MAX_ITEMS} items). Clear done items first.')
        item_id = f'N{data["next_id"]}'
        data['next_id'] += 1
        item = {
            'id': item_id,
            'rev': 1,
            'title': clean_title,
            'body': clean_body,
            'kind': clean_kind,
            'done': False,
            'pinned': clean_pinned,
            'created_at': int(now),
            'updated_at': int(now),
            'done_at': None,
            'link': None,
        }
        data['items'].insert(0, item)
        _save(data)
        return _reply(data, {'item': item})


def edit(item_id, fields, now=None):
    now = time.time() if now is None else now
    if not isinstance(item_id, str) or not item_id.strip():
        raise ValueError('Missing note ID.')
    with _locked():
        data = _load()
        _prune_deleted(data, now)
        target = next((item for item in data['items'] if item.get('id') == item_id), None)
        if target is None:
            raise ProjectError(404, 'That note is gone.')
        if 'expected_rev' in fields and fields['expected_rev'] is not None:
            if target.get('rev', 1) != fields['expected_rev']:
                raise ProjectError(409, 'This note was changed elsewhere. Reload and try again.')
        elif 'expected_updated_at' in fields and fields['expected_updated_at'] is not None:
            if target.get('updated_at') != fields['expected_updated_at']:
                raise ProjectError(409, 'This note was changed elsewhere. Reload and try again.')
        if 'title' in fields:
            target['title'] = _clean_title(fields['title'])
        if 'body' in fields:
            target['body'] = _clean_body(fields['body'])
        if 'kind' in fields:
            target['kind'] = _clean_kind(fields['kind'])
        if 'pinned' in fields:
            target['pinned'] = bool(fields['pinned'])
        if 'link' in fields:
            target['link'] = _clean_link(fields['link'])
        target['rev'] = int(target.get('rev', 1)) + 1
        target['updated_at'] = int(now)
        _save(data)
        return _reply(data, {'item': target})


def toggle(item_id, done, now=None):
    now = time.time() if now is None else now
    if not isinstance(item_id, str) or not item_id.strip():
        raise ValueError('Missing note ID.')
    with _locked():
        data = _load()
        _prune_deleted(data, now)
        target = next((item for item in data['items'] if item.get('id') == item_id), None)
        if target is None:
            raise ProjectError(404, 'That note is gone.')
        flag = bool(done)
        target['done'] = flag
        target['done_at'] = int(now) if flag else None
        target['rev'] = int(target.get('rev', 1)) + 1
        target['updated_at'] = int(now)
        _save(data)
        return _reply(data, {'item': target})


def delete(item_id, now=None):
    now = time.time() if now is None else now
    if not isinstance(item_id, str) or not item_id.strip():
        raise ValueError('Missing note ID.')
    with _locked():
        data = _load()
        _prune_deleted(data, now)
        idx = next((i for i, item in enumerate(data['items']) if item.get('id') == item_id), None)
        if idx is None:
            raise ProjectError(404, 'That note is gone.')
        removed = dict(data['items'].pop(idx))
        removed['deleted_at'] = int(now)
        data['deleted'].insert(0, removed)
        _save(data, allow_shrink=True)
        return _reply(data, {'deleted_item': removed})


def restore(item_id, now=None):
    now = time.time() if now is None else now
    if not isinstance(item_id, str) or not item_id.strip():
        raise ValueError('Missing note ID.')
    with _locked():
        data = _load()
        _prune_deleted(data, now)
        idx = next((i for i, item in enumerate(data['deleted']) if item.get('id') == item_id), None)
        if idx is None:
            raise ProjectError(404, 'That deleted note is gone.')
        restored = dict(data['deleted'].pop(idx))
        restored.pop('deleted_at', None)
        restored['rev'] = int(restored.get('rev', 1)) + 1
        restored['updated_at'] = int(now)
        data['items'].insert(0, restored)
        _save(data)
        return _reply(data, {'item': restored})


def clear_done(now=None):
    now = time.time() if now is None else now
    with _locked():
        data = _load()
        _prune_deleted(data, now)
        kept = []
        cleared_ids = []
        for item in data['items']:
            if item.get('done'):
                copy = dict(item)
                copy['deleted_at'] = int(now)
                data['deleted'].insert(0, copy)
                cleared_ids.append(item['id'])
            else:
                kept.append(item)
        data['items'] = kept
        if cleared_ids:
            _save(data, allow_shrink=True)
        return _reply(data, {'cleared_ids': cleared_ids})


def apply(body, now=None):
    action = body.get('action')
    if action == 'add':
        return add(body.get('title'), body.get('body', ''), body.get('kind', 'todo'), body.get('pinned', False), now=now)
    if action == 'edit':
        return edit(body.get('id'), body, now=now)
    if action == 'toggle':
        return toggle(body.get('id'), body.get('done', True), now=now)
    if action == 'delete':
        return delete(body.get('id'), now=now)
    if action == 'restore':
        return restore(body.get('id'), now=now)
    if action == 'clear_done':
        return clear_done(now=now)
    raise ValueError('Unknown personal notes action.')

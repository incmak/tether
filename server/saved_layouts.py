"""Saved layouts (B1211): named desktop layouts with their tabs, kept on the server so every device shares them.

A saved layout is the workspace Snap (ui/src/paneHistory.ts) plus a name. Each tab also keeps its dir, thread and
name, so the page can find it again after its pane id changed or the id now belongs to another tab (tmux reuses ids
after a restart). Each change is one operation on one layout under a lock, so two devices that edit different layouts
do not overwrite each other. A deleted layout comes back with `restore` (the page's Undo).
"""
import json
import math
import os
import re
import secrets
import threading
import time

try:
    from . import paths
except ImportError:
    import paths

PREFIX = '/mobile/api/saved-layouts'
ACTIONS = ('save', 'rename', 'update', 'delete', 'restore', 'opened')
MAX_LAYOUTS = 50
MAX_NAME = 60
MAX_SNAP = 16000  # bytes of JSON; panels with many items stay far below this
ID = re.compile(r'[a-f0-9]{12}')
PANE = re.compile(r'%[0-9]{1,9}')
SESSION = re.compile(r'\$[0-9]{1,9}')
SNAP_KEYS = {'desk', 'selected', 'count', 'stack', 'panes', 'focus', 'guests', 'cols', 'row', 'panels'}
_lock = threading.Lock()


class LayoutError(ValueError):
    def __init__(self, message, status=400, **extra):
        super().__init__(message)
        self.status = status
        self.extra = extra


def _file():
    return paths.CACHE / 'saved-layouts.json'


def _load():
    try:
        data = json.loads(_file().read_text())
    except (OSError, ValueError):
        return []
    rows = data.get('layouts') if isinstance(data, dict) else None
    return [row for row in rows if isinstance(row, dict) and isinstance(row.get('id'), str)] if isinstance(rows, list) else []


def _store(rows):
    file = _file()
    file.parent.mkdir(parents=True, exist_ok=True)
    temporary = file.with_suffix('.tmp')
    temporary.write_text(json.dumps({'layouts': rows}))
    os.replace(temporary, file)


def _text(value, limit, what, *, empty=False):
    if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise LayoutError('Invalid %s.' % what)
    if not empty and not value.strip():
        raise LayoutError('Invalid %s.' % what)
    return value


def clean_name(value):
    if not isinstance(value, str):
        raise LayoutError('Give the layout a name.')
    name = ' '.join(value.split())
    if not name:
        raise LayoutError('Give the layout a name.')
    if len(name) > MAX_NAME:
        raise LayoutError('A layout name is at most %d characters.' % MAX_NAME)
    if any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise LayoutError('A layout name cannot hold control characters.')
    return name


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def clean_snap(snap):
    """The page's Snap, with only known keys and bounded sizes. The page checks panels again when it shows them."""
    if not isinstance(snap, dict) or not set(snap) <= SNAP_KEYS:
        raise LayoutError('Invalid layout.')
    panes = snap.get('panes')
    count = snap.get('count')
    if not (isinstance(panes, list) and 1 <= len(panes) <= 4 and all(isinstance(id, str) and PANE.fullmatch(id) for id in panes)
            and len(set(panes)) == len(panes)):
        raise LayoutError('Invalid layout: tabs.')
    if type(count) is not int or count != len(panes):
        raise LayoutError('Invalid layout: count.')
    if not (isinstance(snap.get('desk'), str) and SESSION.fullmatch(snap['desk'])):
        raise LayoutError('Invalid layout: session.')
    if snap.get('selected') not in panes:
        raise LayoutError('Invalid layout: focus.')
    if type(snap.get('focus')) is not int or not 0 <= snap['focus'] < len(panes):
        raise LayoutError('Invalid layout: focus.')
    if not isinstance(snap.get('stack'), bool):
        raise LayoutError('Invalid layout: stack.')
    # The page keeps a guest after its tab leaves the layout, so guests, column edges and the row edge can hold stale
    # entries: drop what the page would not use, do not refuse the save.
    guests = snap.get('guests', [])
    if not isinstance(guests, list):
        raise LayoutError('Invalid layout: guests.')
    snap = {**snap, 'guests': [id for id in dict.fromkeys(guests) if id in panes]}
    cols = snap.get('cols')
    cols = {key: value for key, value in cols.items() if key in ('1', '2', '3', '4') and isinstance(value, list) and len(value) <= 3
            and all(_number(edge) and 0 <= edge <= 1 for edge in value)} if isinstance(cols, dict) else {}
    snap = {**snap, 'cols': cols}
    if 'row' in snap and not (_number(snap['row']) and 0 <= snap['row'] <= 1):
        snap = {key: value for key, value in snap.items() if key != 'row'}
    if 'panels' in snap and not isinstance(snap['panels'], dict):
        raise LayoutError('Invalid layout: panels.')
    clean = {key: snap[key] for key in SNAP_KEYS if key in snap}
    if len(json.dumps(clean)) > MAX_SNAP:
        raise LayoutError('This layout is too large to save.')
    return clean


def clean_tabs(tabs, panes):
    """One entry per tab of the layout: what finds the tab again, and its name for the list and search."""
    if not (isinstance(tabs, list) and len(tabs) == len(panes)):
        raise LayoutError('Invalid layout: tabs.')
    result = []
    for tab, pane in zip(tabs, panes):
        if not (isinstance(tab, dict) and tab.get('pane') == pane and set(tab) <= {'pane', 'name', 'dir', 'thread', 'session', 'agent'}):
            raise LayoutError('Invalid layout: tabs.')
        thread = tab.get('thread')
        if thread is not None:
            _text(thread, 200, 'tab')
        session = tab.get('session', '')
        if session and not (isinstance(session, str) and SESSION.fullmatch(session)):
            raise LayoutError('Invalid layout: tabs.')
        result.append({'pane': pane, 'name': _text(tab.get('name', ''), 200, 'tab name', empty=True),
                       'dir': _text(tab.get('dir', ''), 4096, 'tab folder', empty=True), 'thread': thread, 'session': session,
                       'agent': _text(tab.get('agent', ''), 20, 'tab agent', empty=True)})
    return result


def _clash(rows, name, other=None):
    folded = name.casefold()
    return next((row for row in rows if row['name'].casefold() == folded and row['id'] != other), None)


def _find(rows, layout_id):
    row = next((row for row in rows if row['id'] == layout_id), None) if isinstance(layout_id, str) else None
    if row is None:
        raise LayoutError('This layout is gone. Another device may have deleted it.', 404)
    return row


def listing():
    rows = _load()
    return {'layouts': sorted(rows, key=lambda row: -max(row.get('used', 0), row.get('updated', 0)))}


def apply(action, body, now=None):
    """Run one action and return the new listing, plus the layout it touched."""
    if action not in ACTIONS:
        raise LayoutError('Unknown action.', 404)
    if not isinstance(body, dict):
        raise LayoutError('Invalid request.')
    now = time.time() if now is None else now
    with _lock:
        rows = _load()
        if action == 'save':
            name = clean_name(body.get('name'))
            snap = clean_snap(body.get('snap'))
            tabs = clean_tabs(body.get('tabs'), snap['panes'])
            same = _clash(rows, name)
            replace = body.get('replace')
            if same and same['id'] != replace:
                raise LayoutError('A saved layout is already named “%s”.' % same['name'], 409, existing=same['id'])
            if replace is not None and not same:
                raise LayoutError('The layout to replace was renamed or deleted. Save it again.', 409)
            if same:
                same.update(name=name, snap=snap, tabs=tabs, updated=now)
                row = same
            else:
                if len(rows) >= MAX_LAYOUTS:
                    raise LayoutError('You can keep %d saved layouts. Delete one first.' % MAX_LAYOUTS)
                row = {'id': secrets.token_hex(6), 'name': name, 'snap': snap, 'tabs': tabs, 'created': now, 'updated': now, 'used': now}
                rows.append(row)
        elif action == 'restore':
            row = body.get('layout')
            if not (isinstance(row, dict) and isinstance(row.get('id'), str) and ID.fullmatch(row['id'])):
                raise LayoutError('Invalid request.')
            if any(item['id'] == row['id'] for item in rows):
                return {**listing(), 'layout': next(item for item in rows if item['id'] == row['id'])}
            name = clean_name(row.get('name'))
            if _clash(rows, name):
                raise LayoutError('A saved layout is already named “%s”. Rename it first.' % name, 409)
            if len(rows) >= MAX_LAYOUTS:
                raise LayoutError('You can keep %d saved layouts. Delete one first.' % MAX_LAYOUTS)
            snap = clean_snap(row.get('snap'))
            stamps = {key: row[key] if _number(row.get(key)) else now for key in ('created', 'updated', 'used')}
            row = {'id': row['id'], 'name': name, 'snap': snap, 'tabs': clean_tabs(row.get('tabs'), snap['panes']), **stamps}
            rows.append(row)
        else:
            row = _find(rows, body.get('id'))
            if action == 'rename':
                name = clean_name(body.get('name'))
                same = _clash(rows, name, row['id'])
                if same:
                    raise LayoutError('A saved layout is already named “%s”.' % same['name'], 409, existing=same['id'])
                row.update(name=name, updated=now)
            elif action == 'update':
                snap = clean_snap(body.get('snap'))
                row.update(snap=snap, tabs=clean_tabs(body.get('tabs'), snap['panes']), updated=now)
            elif action == 'opened':
                row['used'] = now
            elif action == 'delete':
                rows.remove(row)
        _store(rows)
        return {**listing(), 'layout': row}


def handles(path):
    path = path.split('?', 1)[0]
    return path == PREFIX or path in ['%s/%s' % (PREFIX, action) for action in ACTIONS]


def get(handler):
    handler.respond(200, listing())


def serve(handler, body):
    action = handler.path.split('?', 1)[0][len(PREFIX) + 1:]
    try:
        handler.respond(200, apply(action, body))
    except LayoutError as exc:
        handler.respond(exc.status, {'error': str(exc), **exc.extra})

"""Sidebar and tab choices (pins, order, pane-tab order, seen marks, ...) kept on the server so every device shares them.

Each save sends only the keys that changed; the newest value of a key wins. 'seen' merges per pane and keeps the latest time,
so two devices never undo each other's Done marks. 'drafts' ({conversation: {text, at, stamp?}}) keeps the newest edit
per conversation by (at, stamp time, stamp tab). An empty text is a cleared draft, kept for two days so an old copy
on another device cannot bring it back.
'repos' ({folder: [repo, ...]}) is the Changes panel's repository choice per parent folder; it merges per folder.
'hosts' ([{name, url}, ...]) is the host menu's other Tether servers; the newest list wins.
'timeZone' is the shared IANA time zone for Tether's clocks and schedules.
'files.pinned' ([~/folder, ...]) is the Files explorer's pinned places; the newest list wins. Device-only choices (open pane, text size) never come here.
"""
import json
import math
import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

if __package__:
    from . import paths
else:
    import paths

FILE = paths.CACHE / 'prefs.json'
KEYS = {'pinned': list, 'sidePins': list, 'order': list, 'paneOrder': dict, 'sort': str, 'seen': dict, 'collapsed': dict,
        'showPaths': bool, 'tmuxWords': bool, 'liveReplyPreview': bool, 'voiceOff': bool, 'voiceSound': bool, 'theme': str, 'scheme': str, 'drafts': dict,
        'archived': dict, 'archivedTabs': dict, 'hideHelpers': bool, 'shownHelpers': dict, 'autoResume': bool, 'layout': dict, 'repos': dict, 'files.pinned': list, 'hosts': list, 'sessionFolder': str,
        'colors': dict, 'groups': list, 'groupOf': dict, 'groupBy': str, 'waitingOrder': str, 'attention': bool, 'imagePromptTuned': bool, 'mainModel': str,
        'activity': bool, 'activityAgents': bool, 'uiUsage': bool, 'fridayActs': bool, 'task_auto_close': bool, 'timeZone': str,
        'sidebarUsageHidden': list, 'agyFullAuto': bool, 'projectMode': bool, 'projectsOff': list,
        'projectIcons': dict, 'projectAlerts': dict, 'projectParents': dict}
# What each project has: a lucide icon name, and the quietest alerts its tabs may send (push.PANE_LEVELS; all is not kept),
# and the project that it is part of.
PROJECT_VALUES = {'projectIcons': re.compile(r'[a-z0-9-]{1,40}'), 'projectAlerts': re.compile('important|urgent|off'), 'projectParents': re.compile(r'[0-9a-f]{12}')}
GROUP_ID = re.compile(r'[a-z0-9-]{1,40}')
MAX_STAMP_BROWSERS = 32
STAMP_ID = re.compile(r'[!-~]{1,128}')
MAX_SEEN = 500
MAX_DRAFTS = 200
MAX_DRAFT_TEXT = 20000
MAX_REPO_FOLDERS = 200
MAX_PINNED_FILES = 200
CLEARED_KEEP = 2 * 86400
_lock = threading.RLock()
LOCK = _lock  # undo.py holds it over an undo's check and change, so a save cannot slip in between


def _read(*, bounded=False):
    try:
        if bounded:
            from sleep_files import read_small
            data = json.loads(read_small(FILE, 8 * 1024 * 1024))
            if not isinstance(data, dict) or not isinstance(data.get('prefs'), dict):
                raise ValueError('Invalid preferences store.')
        else:
            data = json.loads(FILE.read_text())
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError):
        if bounded:
            raise
        return {}
    return data if isinstance(data, dict) else {}


class StoreUnreadable(RuntimeError):
    """The saved preferences exist but cannot be read, so a save would erase them."""


def _read_for_save():
    """The whole store before a save. A missing store is {}. A store that cannot be read refuses the save."""
    try:
        data = json.loads(FILE.read_text())
        if not isinstance(data, dict) or not isinstance(data.get('prefs', {}), dict):
            raise ValueError('Invalid preferences store.')
        return data
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise StoreUnreadable(f'Tether could not read {FILE.name}, so it saved nothing. Try again.') from exc
    except ValueError as exc:
        copy = _keep_broken()
        raise StoreUnreadable(f'{FILE.name} is damaged, so Tether saved nothing. Repair the file, or move it away to '
                              f'start with default settings. Copy: {copy or "could not be made"}.') from exc


def _keep_broken():
    """Copy the damaged store once, so a repair can go wrong safely. Returns the name of the copy, or None."""
    try:
        copy = FILE.with_name(f'{FILE.stem}.broken-{FILE.stat().st_mtime_ns}{FILE.suffix}')
        if not copy.exists():
            shutil.copy2(FILE, copy)
            print(f'{FILE.name} is damaged. Tether kept a copy as {copy.name} and saves no settings until it is '
                  'repaired.', file=sys.stderr, flush=True)
        return copy.name
    except OSError:
        return None


def _stored(data):
    prefs = data.get('prefs')
    prefs = prefs if isinstance(prefs, dict) else {}
    return {'prefs': {key: value for key, value in prefs.items() if isinstance(value, KEYS.get(key, ()))},
            'version': data['version'] if isinstance(data.get('version'), int) else 0}


def load(*, bounded=False):
    return _stored(_read(bounded=bounded))


def raw_prefs():
    """The saved prefs before load() drops values of the wrong type, so a guard can tell a bad value from a missing
    one. A missing store is {}; a broken store raises (bounded read)."""
    return _read(bounded=True).get('prefs', {})


ORIGIN = re.compile(r'https?://[a-z0-9.-]{1,253}(:[0-9]{1,5})?')


def host_origins():
    """The origins of the host menu's other Tether servers, for a frame-ancestors list. The user added each one, and
    each may show this Tether in a frame (ui/src/HostView.tsx), so this Tether's own frames must load inside it too.
    Only plain lower-case origins pass, so no value can add a CSP token."""
    hosts = load()['prefs'].get('hosts', [])
    found = []
    for item in hosts:
        url = item.get('url') if isinstance(item, dict) else None
        if isinstance(url, str) and ORIGIN.fullmatch(url.rstrip('/')) and url.rstrip('/') not in found:
            found.append(url.rstrip('/'))
    return found


def session_folder(value=None):
    """Resolve a new session's folder. Recheck at creation if a saved folder moved."""
    if value is None:
        value = load()['prefs'].get('sessionFolder', '')
    if not isinstance(value, str) or len(value) > 1024 or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError('Use an absolute folder path or a path that starts with ~/.')
    value = value.strip()
    if not value or value == '~':
        folder = paths.HOME
    elif value.startswith('~/'):
        folder = paths.HOME / value[2:]
    else:
        folder = Path(value)
        if not folder.is_absolute():
            raise ValueError('Use an absolute folder path or a path that starts with ~/.')
    if not folder.is_dir() or not os.access(folder, os.R_OK | os.X_OK):
        raise ValueError('The default session folder is unavailable. Choose an existing, accessible folder in Settings › General.')
    return str(folder.resolve())


def _validate_changes(changes):
    for key, value in changes.items():
        if key == 'sessionFolder':
            session_folder(value)
        if key not in KEYS or not isinstance(value, KEYS[key]) or (KEYS[key] is int and isinstance(value, bool)):
            raise ValueError('Invalid preference: %s.' % key)
        if key == 'timeZone':
            if __package__:
                from . import tether_zone
            else:
                import tether_zone
            if not tether_zone.valid(value):
                raise ValueError('Invalid preference: timeZone.')
        if key == 'files.pinned' and not (len(value) <= MAX_PINNED_FILES and all(isinstance(item, str) and 0 < len(item) <= 1024 for item in value)):
            raise ValueError('Invalid preference: %s.' % key)
        if key == 'projectsOff' and not (len(value) <= 500 and all(isinstance(item, str) and re.fullmatch(r'[0-9a-f]{12}', item) for item in value)):
            raise ValueError('Invalid preference: projectsOff.')
        if key in PROJECT_VALUES and not (len(value) <= 500 and all(re.fullmatch(r'[0-9a-f]{12}', item) and isinstance(choice, str)
                                                                    and PROJECT_VALUES[key].fullmatch(choice) for item, choice in value.items())):
            raise ValueError('Invalid preference: %s.' % key)
        if key == 'sidePins':
            if not (len(value) <= 40 and all(isinstance(item, dict) and set(item) <= {'pane', 'note'}
                    and isinstance(item.get('pane'), str) and 0 < len(item['pane']) <= 64
                    and ('note' not in item or isinstance(item['note'], str) and len(item['note']) <= 60)
                    for item in value) and len({item['pane'] for item in value}) == len(value)):
                raise ValueError('Invalid preference: sidePins.')
        if key == 'hosts':
            urls = set()
            if len(value) > 20:
                raise ValueError('Invalid preference: hosts.')
            for item in value:
                if not (isinstance(item, dict) and set(item) == {'name', 'url'}
                        and isinstance(item['name'], str) and 1 <= len(item['name'].strip()) <= 40
                        and all(ord(c) >= 32 and ord(c) != 127 for c in item['name'])
                        and isinstance(item['url'], str) and len(item['url']) <= 200):
                    raise ValueError('Invalid preference: hosts.')
                try:
                    url = urlsplit(item['url'])
                    valid = (url.scheme in ('http', 'https') and bool(url.hostname)
                             and url.username is None and url.password is None
                             and not url.query and not url.fragment and url.path in ('', '/'))
                    url.port  # Access validates the port, including its range.
                except ValueError:
                    raise ValueError('Invalid preference: hosts.') from None
                normalized = item['url'].rstrip('/')
                if not valid or normalized in urls:
                    raise ValueError('Invalid preference: hosts.')
                urls.add(normalized)
        if key == 'groupBy' and value not in ('custom', 'folder', 'agent', 'none'):
            raise ValueError('Invalid preference: groupBy.')
        if key == 'waitingOrder' and value not in ('oldest', 'newest'):
            raise ValueError('Invalid preference: waitingOrder.')
        if key == 'mainModel' and value not in ('auto', 'none', 'claude', 'codex'):
            raise ValueError('Invalid preference: mainModel.')
        if key == 'sidebarUsageHidden':
            if not (len(value) <= 64 and all(isinstance(item, str) and 0 < len(item) <= 128 for item in value)
                    and len(set(value)) == len(value)):
                raise ValueError('Invalid preference: sidebarUsageHidden.')


def _valid_id(value):
    return isinstance(value, str) and STAMP_ID.fullmatch(value) is not None


def _valid_stamp(value):
    return (isinstance(value, list) and len(value) == 2 and type(value[0]) is int
            and 0 <= value[0] <= 2**53 - 1 and (_valid_id(value[1]) or value == [0, '']))


def _stored_stamps(data):
    stamps = data.get('stamps')
    if not isinstance(stamps, dict):
        return {}
    return {key: {browser: stamp for browser, stamp in rows.items() if _valid_id(browser) and _valid_stamp(stamp)}
            for key, rows in stamps.items() if key in KEYS and isinstance(rows, dict)}


class InvalidDrafts(ValueError):
    def __init__(self, ids, message='Invalid draft.'):
        super().__init__(message)
        self.invalid = {'drafts': ids}


def save(changes, stamps=None, browser=None):
    """Merge changed keys and report duplicate or stale edits from this browser."""
    if not isinstance(changes, dict) or not changes:
        raise ValueError('Invalid preferences.')
    with _lock:
        data = _read_for_save()
        stored = _stored(data)
        prefs = stored['prefs']
        saved_stamps = _stored_stamps(data)
        skipped = []
        accepted = {}
        for key, value in changes.items():
            stamp = stamps.get(key) if _valid_id(browser) and isinstance(stamps, dict) else None
            if key in KEYS and key not in ('drafts', 'seen') and _valid_stamp(stamp):
                rows = saved_stamps.setdefault(key, {})
                previous = rows.get(browser)
                if previous is not None and previous >= stamp:
                    skipped.append(key)
                    continue
                rows[browser] = stamp
                if len(rows) > MAX_STAMP_BROWSERS:
                    oldest = min(rows, key=lambda client: (rows[client], client))
                    del rows[oldest]
            accepted[key] = value
        if not accepted:
            return {**stored, 'skipped': skipped}
        _validate_changes(accepted)
        for key, value in accepted.items():
            try:
                if key == 'colors':
                    value = {item: color for item, color in value.items()
                             if isinstance(item, str) and re.fullmatch(r'[$%][0-9]+', item)
                             and isinstance(color, str) and color in ('red', 'orange', 'yellow', 'green', 'blue', 'purple')}
                if key == 'groups':
                    value = [{'id': item['id'], 'name': item['name'].strip()} for item in value
                             if isinstance(item, dict) and isinstance(item.get('id'), str) and GROUP_ID.fullmatch(item['id'])
                             and isinstance(item.get('name'), str) and 1 <= len(item['name'].strip()) <= 40][:20]
                if key == 'groupOf':
                    value = {item: group for item, group in value.items()
                             if isinstance(item, str) and re.fullmatch(r'\$[0-9]+', item)
                             and isinstance(group, str) and GROUP_ID.fullmatch(group)}
                if key == 'seen':
                    merged = dict(prefs.get('seen') or {})
                    for pane, at in value.items():
                        if isinstance(at, (int, float)) and not isinstance(at, bool) and at > merged.get(pane, 0):
                            merged[pane] = at
                    # Keep the newest marks so the file stays small.
                    value = dict(sorted(merged.items(), key=lambda item: item[1])[-MAX_SEEN:])
                if key == 'drafts':
                    value = merge_drafts(prefs.get('drafts') or {}, value)
                if key == 'repos':
                    value = merge_repos(prefs.get('repos') or {}, value)
                prefs[key] = value
            except InvalidDrafts as exc:
                raise InvalidDrafts(sorted(exc.invalid['drafts'])[:MAX_DRAFTS], 'Invalid preference: drafts.') from None
            except (TypeError, ValueError):
                raise ValueError('Invalid preference: %s.' % key) from None
        stored['version'] += 1
        FILE.parent.mkdir(parents=True, exist_ok=True)
        temporary = FILE.with_suffix('.tmp')
        # Keep what this version does not know: another version of Tether can share the store.
        raw_stamps = data.get('stamps') if isinstance(data.get('stamps'), dict) else {}
        temporary.write_text(json.dumps({**data, **stored, 'prefs': {**data.get('prefs', {}), **prefs},
                                         'stamps': {**raw_stamps, **saved_stamps}}))
        os.replace(temporary, FILE)
        return {**stored, 'skipped': skipped} if stamps is not None or browser is not None else stored


def merge_repos(stored, incoming):
    """The Changes panel's repository choice per parent folder: {folder: [repo, ...]}. A folder sent with [] goes back to All repos.
    Only the folders sent change, so two devices that pick repos in different folders keep both. Raises ValueError for a bad entry."""
    merged = dict(stored)
    for folder, chosen in incoming.items():
        if not (isinstance(chosen, list) and len(folder) <= 1024 and len(chosen) <= 100
                and all(isinstance(item, str) and 0 < len(item) <= 1024 for item in chosen)):
            raise ValueError('Invalid repository choice.')
        merged.pop(folder, None)  # re-insert so the newest choice is kept when the list is trimmed
        if chosen:
            merged[folder] = chosen
    return dict(list(merged.items())[-MAX_REPO_FOLDERS:])


def _draft_order(entry):
    stamp = entry.get('stamp')
    return (entry['at'], *stamp) if _valid_stamp(stamp) else (entry['at'], 0, '')


def _valid_draft(entry):
    if not (isinstance(entry, dict) and isinstance(entry.get('text'), str) and len(entry['text']) <= MAX_DRAFT_TEXT
            and type(entry.get('at')) in (int, float)
            and ('stamp' not in entry or _valid_stamp(entry['stamp']))):
        return False
    try:
        return math.isfinite(entry['at'])
    except OverflowError:
        return False


def merge_drafts(stored, incoming, now=None):
    """Newest edit per conversation wins. Raises ValueError for a bad entry."""
    invalid = [pane for pane, entry in incoming.items() if not _valid_draft(entry)]
    if invalid:
        raise InvalidDrafts(invalid)
    now = now or time.time()
    merged = dict(stored)
    for pane, entry in incoming.items():
        previous = merged.get(pane)
        if previous is None or _draft_order(entry) > _draft_order(previous):
            merged[pane] = {key: entry[key] for key in ('text', 'at', 'stamp') if key in entry}
    kept = {pane: entry for pane, entry in merged.items() if entry['text'] or now - entry['at'] < CLEARED_KEEP}
    return dict(sorted(kept.items(), key=lambda item: item[1]['at'])[-MAX_DRAFTS:])

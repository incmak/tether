"""Private JSONL command history and its browser and Friday routes."""
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, timezone
from hashlib import sha256
from heapq import nlargest
import file_lock
import hmac
import json
import logging
import os
import re
import secrets
from tempfile import NamedTemporaryFile
import threading
import time
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

try:
    from . import auth, paths, tether_zone
except ImportError:
    import auth
    import paths
    import tether_zone


PATH = '/mobile/api/command-history'
FRIDAY_PATH = PATH + '/friday'
DELETE_PATH = PATH + '/delete'
COUNT_PATH = PATH + '/count'
FRIDAY_HEADER = 'X-Tether-Friday'
MAX_BYTES = 16 * 1024
ID = re.compile(r'[A-Za-z0-9_-]{8,64}')
CONFIRM = re.compile(r'[0-9a-f]{64}')
MONTH_FILE = re.compile(r'history-[0-9]{4}-(?:0[1-9]|1[0-2])\.jsonl')
# Staging copies a delete writes before it replaces month files, and the unnamed temp files of older versions.
STAGING = re.compile(r'\.staging-[A-Za-z0-9_]+\.jsonl|tmp[a-z0-9_]{8}')
# Stored times past this (the last day of year 9999, in ms) or before 1970 cannot be dates; such lines are unreadable.
MAX_TIME = 253402214400000
FRIDAY_KEYS = {'id', 'text', 'answer', 'call', 'turn', 'route', 'result', 'project'}
# rev: a random version that append gives each stored record, so a record saved again after a delete never repeats
# an earlier stored line (and its confirmation token, see line_token).
ENTRY_KEYS = FRIDAY_KEYS | {'time', 'channel', 'source', 'device', 'rev'}
CHANNELS = ('typed', 'dictation', 'conversation')
SOURCES = ('browser speech', 'backup recording', 'friday')
FAILED = ('refused', 'cancelled')
STATUSES = ('sent', 'queued', 'answered', *FAILED)
ROUTE_KEYS = {'kind', 'task', 'target', 'pane', 'conversation', 'ask'}
LOCK = threading.Lock()
LOG = logging.getLogger(__name__)


@contextmanager
def _locked():
    with LOCK:
        directory = paths.CONFIG / 'command'
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.chmod(0o700)
        with file_lock.exclusive(directory / '.lock'):
            yield directory


@contextmanager
def _reading():
    """Hold the store for readers that must not change it: no new folder, no mode change, no new lock file.

    Every writer of this version runs under LOCK in this process, or in another process (friday_agent.py) under
    file_lock.exclusive, which creates `.writer.lock` before the first write. So a store with `.writer.lock` takes the
    same lock (B605: a sandbox can not hold it, so a read never hangs on it), and a store without it has had no writer
    of this version: LOCK alone keeps the read whole. Only a process of an earlier version, during an update, writes
    without it; it only appends one line at a time."""
    with LOCK:
        directory = paths.CONFIG / 'command'
        if not directory.is_dir():
            yield None
            return
        legacy, writer = directory / '.lock', file_lock.writer_path(directory / '.lock')
        if not os.path.lexists(writer):
            yield directory
            return
        with file_lock.exclusive(writer, legacy=legacy if os.path.lexists(legacy) else False):
            yield directory


class Partial(Exception):
    """A delete stopped on an error after it had already removed some history."""

    def __init__(self, removed, unreadable=0):
        super().__init__(removed, unreadable)
        self.removed = removed
        self.unreadable = unreadable


class Leftover(OSError):
    """A delete could not remove a leftover staging copy, so it changed no month file."""


class Changed(Exception):
    """The entries a delete would remove are no longer the ones the person confirmed."""

    def __init__(self, matches):
        super().__init__(matches)
        self.matches = matches


def _valid_id(value):
    return isinstance(value, str) and ID.fullmatch(value) is not None


def _check_strings(fields, limits):
    for key, limit in limits.items():
        if key in fields and (not isinstance(fields[key], str) or len(fields[key]) > limit):
            raise ValueError(f'Invalid {key}.')


def _validate(entry):
    if not isinstance(entry, dict) or entry.keys() - ENTRY_KEYS:
        raise ValueError('Unknown history field.')
    if not _valid_id(entry.get('id')):
        raise ValueError('Invalid history id.')
    if entry.get('channel') not in CHANNELS or entry.get('source') not in SOURCES:
        raise ValueError('Invalid channel or source.')
    if 'turn' in entry and type(entry['turn']) is not int:
        raise ValueError('Invalid turn.')
    _check_strings(entry, {'text': 4000, 'answer': 4000, 'project': 200, 'call': 64, 'device': 200, 'rev': 32})
    if not (entry.get('text', '').strip() or entry.get('answer', '').strip()):
        raise ValueError('Enter text or an answer.')
    if 'route' in entry:
        route = entry['route']
        if not isinstance(route, dict) or route.keys() - ROUTE_KEYS:
            raise ValueError('Invalid route.')
        _check_strings(route, dict.fromkeys(route, 200))
    if 'result' in entry:
        result = entry['result']
        if (not isinstance(result, dict) or result.keys() - {'status', 'reason'}
                or result.get('status') not in STATUSES):
            raise ValueError('Invalid result.')
        _check_strings(result, {'reason': 500})


def _timestamp():
    return time.time_ns() // 1_000_000


def _month_file(directory, month):
    return directory / f'history-{month:%Y-%m}.jsonl'


def _month_files(directory):
    return sorted((path for path in directory.iterdir() if MONTH_FILE.fullmatch(path.name)),
                  reverse=True)


def _lines(path):
    unreadable = 0
    try:
        with path.open('rb') as file:
            for raw in file:
                try:
                    if len(raw) > MAX_BYTES:
                        raise ValueError('History line is too large.')
                    entry = json.loads(raw)
                    _validate(entry)
                    if type(entry.get('time')) is not int or not 0 <= entry['time'] <= MAX_TIME:
                        raise ValueError('Invalid time.')
                except (ValueError, RecursionError):
                    entry = None
                    unreadable += 1
                yield raw, entry
    finally:
        if unreadable:
            LOG.warning('Skipped %d unreadable command history lines in %s', unreadable, path.name)


def append(entry):
    _validate(entry)
    with _locked() as directory:
        entry = dict(entry, time=_timestamp(), rev=secrets.token_hex(8))
        line = (json.dumps(entry, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
        if len(line) > MAX_BYTES:
            raise ValueError('History entry is too large.')
        month = datetime.fromtimestamp(entry['time'] // 1000, timezone.utc).replace(day=1)
        current = _month_file(directory, month)
        previous = _month_file(directory, month.replace(year=month.year - 1, month=12) if month.month == 1
                               else month.replace(month=month.month - 1))
        for path in (current, previous):
            if path.exists():
                for _, saved in _lines(path):
                    if saved is not None and saved['id'] == entry['id']:
                        return saved
        fd = os.open(current, os.O_APPEND | os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, 'a+b') as file:
            os.fchmod(file.fileno(), 0o600)
            # A prior process may have stopped before writing the final newline.
            if file.tell():
                file.seek(-1, os.SEEK_END)
                if file.read(1) != b'\n':
                    file.write(b'\n')
            file.write(line)
        return entry


def _matches(entry, word):
    route = entry.get('route', {})
    return any(word in text.casefold() for text in (
        entry.get('text', ''), entry.get('answer', ''), route.get('target', ''), route.get('task', '')))


def _entry_key(entry):
    return entry['time'], entry['id']


def _cursor(before):
    # The representation stays internal to this API. Clients pass it back unchanged.
    stamp, sep, entry_id = before.partition(':')
    if not sep or not _valid_id(entry_id):
        raise ValueError('Invalid history cursor.')
    return int(stamp), entry_id


def search(query='', channel=None, failed=False, project=None, before=None, limit=50, tokens=False):
    with _reading() as directory:
        return _search(directory, query, channel, failed, project, before, limit, tokens)


def _search(directory, query, channel, failed, project, before, limit, tokens):
    older_than = _cursor(before) if before is not None else None
    limit = min(limit, 50)
    if limit <= 0:
        return {'entries': [], 'next': None}
    word = query.casefold()

    def matches(entry):
        return ((older_than is None or _entry_key(entry) < older_than)
                and (channel is None or entry['channel'] == channel)
                and (not failed or entry.get('result', {}).get('status') in FAILED)
                and (project is None or entry.get('project') == project)
                and (not word or _matches(entry, word)))

    entries = []
    for path in _month_files(directory) if directory else ():
        # With tokens, each entry carries the token of its stored line, for a row delete (see confirmation).
        candidates = ((dict(entry, token=line_token(raw)) if tokens else entry)
                      for raw, entry in _lines(path) if entry is not None and matches(entry))
        entries.extend(nlargest(limit + 1 - len(entries), candidates, key=_entry_key))
        if len(entries) > limit:
            moment, entry_id = _entry_key(entries[limit - 1])
            return {'entries': entries[:limit], 'next': f'{moment}:{entry_id}'}
    return {'entries': entries, 'next': None}


def _leftovers(directory):
    """Staging copies left by a delete that stopped part way (a crash, a failed cleanup, or an older version).

    They are never history: a month file is replaced in one step, so each leftover is a copy of lines that are still
    in a month file or that the person deleted. Nothing counts them. They can still hold private words, so the
    server removes them at start (clear_leftovers) and at the start of each delete (_clear_staging), before it
    changes a month file. Only this module writes in the folder, and only under the store lock, so no other writer's
    file matches."""
    return sorted(path for path in directory.iterdir() if STAGING.fullmatch(path.name))


def _clear_staging(directory, *, strict):
    """Remove the leftovers. strict (each delete): the first failure raises Leftover, before any month file changes,
    so a delete never answers success while a copy with private words stays (the list could then look empty with
    nothing left to delete). Else (server start) a failure is logged and the rest are still removed."""
    for path in _leftovers(directory):
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError as error:
            if strict:
                raise Leftover(str(error)) from error
            LOG.warning('Could not remove a command history staging file; the next delete or start removes it.')


def clear_leftovers():
    """Remove leftover staging copies once at server start. Never creates the store and never stops the start."""
    try:
        if not (paths.CONFIG / 'command').is_dir():
            return
        with _locked() as directory:
            _clear_staging(directory, strict=False)
    except OSError:
        LOG.warning('Could not clear command history staging files at start.')


def facets():
    with _reading() as directory:
        return _facets(directory)


def _facets(directory):
    projects = Counter()
    total = unreadable = 0
    oldest = newest = None
    for path in _month_files(directory) if directory else ():
        for _, entry in _lines(path):
            if entry is None:
                unreadable += 1
                continue
            total += 1
            project = entry.get('project')
            if project:
                projects[project] += 1
            moment = entry['time']
            if oldest is None or moment < oldest:
                oldest = moment
            if newest is None or moment > newest:
                newest = moment
    return {'total': total, 'projects': [{'name': name, 'count': projects[name]}
                                         for name in sorted(projects, key=str.casefold)],
            'oldest': oldest, 'newest': newest, 'unreadable': unreadable}


def line_token(raw):
    """SHA-256 of one stored line, without its line end. Any change of the record, even its words under the same
    time and id, gives another token."""
    return sha256(raw.rstrip(b'\r\n')).hexdigest()


def _matching(directory, matches):
    """The line tokens a delete removes and how many of those lines cannot be read. None (Everything) takes every
    line, unreadable ones too; a selector takes only readable entries it matches."""
    tokens, unreadable = [], 0
    for path in _month_files(directory):
        for raw, entry in _lines(path):
            if entry is None:
                if matches is None:
                    tokens.append(line_token(raw))
                    unreadable += 1
            elif matches is None or matches(entry):
                tokens.append(line_token(raw))
    return tokens, unreadable


def confirmation(tokens):
    """The token that confirms exactly these stored lines: SHA-256 of their sorted line tokens, one per line.

    The UI shows the count and sends this token back with the delete; ui/src/commandHistory.ts makes the same token
    from the line tokens of one row's entries (GET answers carry them)."""
    return sha256('\n'.join(sorted(tokens)).encode()).hexdigest()


def preview(matches):
    """How many entries a delete with this selector would remove, and the token that confirms exactly those.
    Reads only; None counts every entry."""
    with _reading() as directory:
        tokens, unreadable = _matching(directory, matches) if directory else ([], 0)
    return {'matches': len(tokens) - unreadable, 'unreadable': unreadable, 'confirm': confirmation(tokens)}


def count(matches):
    return preview(matches)['matches']


def _erase(matches, *, all_entries=False, confirm=None):
    """Delete the matching entries (all_entries: every line, unreadable ones too). Returns (entries, unreadable lines)
    removed.

    Each changed month is staged first; only then are month files replaced, so an error while staging changes
    nothing. An error after a month file changed raises Partial with what is already gone. A failure to remove a
    staging file afterwards does not undo the result: the next delete removes it."""
    removed = unreadable = 0
    touched = False
    staged = []
    with _locked() as directory:
        # The person confirmed these records. If any came, went or changed since, delete nothing.
        if confirm is not None:
            tokens, _ = _matching(directory, None if all_entries else matches)
            if not hmac.compare_digest(confirmation(tokens), confirm):
                raise Changed(len(tokens))
        _clear_staging(directory, strict=True)
        plans = []
        try:
            for path in _month_files(directory):
                if all_entries:
                    entries = bad = 0
                    for _, entry in _lines(path):
                        if entry is None:
                            bad += 1
                        else:
                            entries += 1
                    plans.append((path, None, entries, bad))
                    continue
                if not any(entry is not None and matches(entry) for _, entry in _lines(path)):
                    continue
                count = 0
                with NamedTemporaryFile(mode='wb', dir=directory, prefix='.staging-', suffix='.jsonl',
                                        delete=False) as output:
                    staged.append(output.name)
                    for raw, entry in _lines(path):
                        if entry is not None and matches(entry):
                            count += 1
                        else:
                            output.write(raw)
                    kept = output.tell()
                plans.append((path, output.name if kept else None, count, 0))
            for path, replacement, count, bad in plans:
                if replacement:
                    os.replace(replacement, path)
                else:
                    path.unlink()
                touched = True
                removed += count
                unreadable += bad
        except OSError as error:
            if touched:
                raise Partial(removed, unreadable) from error
            raise
        finally:
            for name in staged:
                try:
                    if os.path.exists(name):
                        os.unlink(name)
                except FileNotFoundError:
                    pass
                except OSError:
                    LOG.warning('Could not remove a command history staging file; the next delete removes it.')
    return removed, unreadable


def _delete(matches, *, all_entries=False, confirm=None):
    return _erase(matches, all_entries=all_entries, confirm=confirm)[0]


def _plural(count, one, many):
    return f'{count} {one if count == 1 else many}'


def _entries_selector(items):
    # Each shown record by its id and time, so a reused id in another month stays.
    if (not isinstance(items, list) or len(items) > 500
            or not all(isinstance(item, dict) and item.keys() == {'id', 'time'} and _valid_id(item['id'])
                       and type(item['time']) is int for item in items)):
        raise ValueError('Invalid history entries.')
    keys = {(item['time'], item['id']) for item in items}
    return lambda entry: _entry_key(entry) in keys


def _ids_selector(ids):
    ids = set(ids)
    return lambda entry: entry['id'] in ids


def _days_selector(first, last, zone):
    # Whole calendar days in this zone. Each entry's own local date decides, so a day that repeats an hour (clocks
    # back across midnight) never takes an entry from the day before.
    if not (isinstance(first, str) and isinstance(last, str) and tether_zone.valid(zone)):
        raise ValueError('Invalid days.')
    try:
        first, last = date.fromisoformat(first), date.fromisoformat(last)
    except ValueError:
        raise ValueError('Invalid days.') from None
    if first > last:
        raise ValueError('Invalid days.')
    zone = ZoneInfo(zone)
    return lambda entry: first <= datetime.fromtimestamp(entry['time'] / 1000, zone).date() <= last


def _range_selector(start_ms, end_ms):
    if type(start_ms) is not int or type(end_ms) is not int or start_ms > end_ms:
        raise ValueError('Invalid date range.')
    return lambda entry: start_ms <= entry['time'] <= end_ms


def _project_selector(project):
    if not isinstance(project, str):
        raise ValueError('Invalid project.')
    return lambda entry: entry.get('project') == project


def _keyword_selector(word):
    if not isinstance(word, str) or not word.strip():
        raise ValueError('Enter a keyword.')
    word = word.strip().casefold()
    return lambda entry: _matches(entry, word)


def delete_ids(ids):
    return _delete(_ids_selector(ids))


def delete_range(start_ms, end_ms):
    return _delete(_range_selector(start_ms, end_ms))


def delete_project(project):
    return _delete(_project_selector(project))


def delete_keyword(word):
    return _delete(_keyword_selector(word))


def delete_all():
    return _delete(None, all_entries=True)


def friday_token():
    # Readers take the same lock so they cannot see an empty file during creation.
    with _locked() as directory:
        path = directory / 'friday-token'
        try:
            return path.read_text(encoding='ascii').strip()
        except FileNotFoundError:
            pass
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return path.read_text(encoding='ascii').strip()
        secret = secrets.token_urlsafe(32)
        with os.fdopen(fd, 'w', encoding='ascii') as file:
            os.fchmod(file.fileno(), 0o600)
            file.write(secret)
        return secret


def _body(handler):
    size = int(handler.headers.get('Content-Length', '0'))
    if not 0 < size <= MAX_BYTES:
        raise ValueError('Invalid request size.')
    raw = handler.rfile.read(size)
    if len(raw) != size:
        raise ValueError('Incomplete request.')
    body = json.loads(raw)
    if not isinstance(body, dict):
        raise ValueError('Send a JSON object.')
    return body


def friday_authorized(handler):
    token = handler.headers.get(FRIDAY_HEADER, '')
    return (auth.is_loopback(handler.client_address[0])
            and not any(name in handler.headers for name in ('Origin', 'Cookie', 'X-Forwarded-For', 'Forwarded'))
            and bool(token) and hmac.compare_digest(token.encode(), friday_token().encode()))


def friday_post(handler):
    try:
        if not friday_authorized(handler):
            handler.respond(403, {'error': 'Friday access refused.'})
            return
        body = _body(handler)
        if body.keys() - FRIDAY_KEYS:
            raise ValueError('Unknown Friday history field.')
        entry = append(dict(body, channel='conversation', source='friday'))
    except (ValueError, RecursionError):
        handler.respond(400, {'error': 'Invalid history entry.'})
    except OSError:
        handler.respond(503, {'error': 'Command history is unavailable.'})
    else:
        handler.respond(200, {'ok': True, 'id': entry['id']})


def get(handler):
    query = parse_qs(urlsplit(handler.path).query, keep_blank_values=True)
    param = lambda name, default=None: query.get(name, [default])[0]
    try:
        # The list and its totals come from one read, so an entry added meanwhile is in both or in neither.
        with _reading() as directory:
            result = _search(directory, param('q', ''), param('channel') or None, param('failed') == '1',
                             param('project') or None, param('before') or None, 50, True)
            if param('facets') == '1':
                result['facets'] = _facets(directory)
    except ValueError:
        handler.respond(400, {'error': 'Invalid history search.'})
    except OSError:
        handler.respond(503, {'error': 'Command history is unavailable.'})
    else:
        handler.respond(200, result)


def handles(path):
    return path in (DELETE_PATH, COUNT_PATH)


def _delete_selector(body):
    fields = body.keys()
    if fields == {'ids'}:
        ids = body['ids']
        if not isinstance(ids, list) or len(ids) > 500 or not all(map(_valid_id, ids)):
            raise ValueError('Invalid history ids.')
        return _ids_selector(ids)
    if fields == {'entries'}:
        return _entries_selector(body['entries'])
    if fields == {'from', 'to', 'zone'}:
        return _days_selector(body['from'], body['to'], body['zone'])
    if fields == {'project'}:
        return _project_selector(body['project'])
    if fields == {'keyword'}:
        return _keyword_selector(body['keyword'])
    if fields == {'all'} and body['all'] is True:
        return None
    raise ValueError('Choose one way to delete history.')


def post(handler):
    try:
        body = _body(handler)
        if handler.path == COUNT_PATH:
            result = preview(_delete_selector(body))
        else:
            # A browser delete names the records the person saw: see _delete.
            confirm = body.pop('confirm', None)
            if not isinstance(confirm, str) or not CONFIRM.fullmatch(confirm):
                raise ValueError('Send the confirmation token.')
            matches = _delete_selector(body)
            removed, unreadable = _erase(matches, all_entries=matches is None, confirm=confirm)
            result = {'removed': removed, 'unreadable': unreadable}
    except Leftover:
        handler.respond(503, {'error': 'An old temporary copy of the history could not be removed, so nothing was '
                                       'deleted. Try again.'})
    except Partial as partial:
        parts = [_plural(partial.removed, 'entry', 'entries')] if partial.removed or not partial.unreadable else []
        if partial.unreadable:
            parts.append(_plural(partial.unreadable, 'unreadable line', 'unreadable lines'))
        verb = 'was' if partial.removed + partial.unreadable == 1 else 'were'
        handler.respond(503, {'error': f'{" and ".join(parts)} {verb} deleted before an error. Check what is left, '
                                       'then try again.',
                              'removed': partial.removed, 'unreadable': partial.unreadable})
    except Changed as changed:
        handler.respond(409, {'error': 'The history changed. Check the count and delete again.',
                              'matches': changed.matches})
    except (ValueError, RecursionError):
        handler.respond(400, {'error': 'Invalid history delete.'})
    except OSError:
        handler.respond(503, {'error': 'Command history is unavailable.'})
    else:
        handler.respond(200, result)

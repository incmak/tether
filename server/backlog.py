"""One backlog for the whole app, in Markdown, that the person and every agent share.

paths.TETHER/backlog/
  BACKLOG.md   the list. Items at the top are the person's inbox; "## name" starts a project's items.
  .lock        held for every change, by the server and by the agent command (they are separate processes)
  versions/    the last copies, so a bad overwrite can be undone by hand
  last-id      the highest ID ever saved, so no ID is given twice
  DONE.md      finished items moved out of BACKLOG.md when it grows near its limit, in file order, under their section
  ops.json     outbox intents, receipts and discards, written under .lock
  saves.json   recent backlog save keys, written under .lock
  github.json  items linked to a GitHub issue or pull request, and what was synced (backlog_github.py)
  github.lock  held while one sync talks to GitHub

Codex's sandbox gets write access to this folder only, so it holds nothing else. Agents change the list through
agent_backlog_cli.py. A saved version check catches anything that edits the file another way.

The sandbox cannot write the audit log (B303). audit.folder()/backlog-seen.json holds the last audited list and the
IDs of checked items in DONE.md; the server records the difference when it sees the files change. The sandbox can
write anything in the backlog folder, so the server cannot prove who made a change. The server sees only net changes,
and a change undone before observation leaves no trace."""
import contextlib
from collections import Counter, defaultdict
from functools import lru_cache
import fcntl
import hashlib
import json
import logging
import os
import re
import secrets
import stat
import threading
import time
from pathlib import Path

import audit
import op_log
import paths
import tether_zone
from projects import ProjectError, _read, _sync_directory, _write, invalid

# A backlog save is at most 4 MiB (projects_api.py BACKLOG_BODY_LIMIT).
# 800,000 characters need at most 3.2 MB in UTF-8 (4 bytes each), with room for the JSON around them.
# Stopgap: 400,000 filled up with 480 open items on 7 Dec 2026, so every add failed. B671 is the real fix.
LIMIT = 800000
# Past ARCHIVE_AT characters, finished items move to DONE.md, in file order, until the list is at ARCHIVE_TO or less.
# Agents read the whole list, so it stays short; LIMIT is room for a list with many open items.
ARCHIVE_AT, ARCHIVE_TO = 48000, 36000
ARCHIVE_READ = 32 * 1024 * 1024  # the server compares DONE.md up to this size (B303); it is about 220 KB in 2026
VERSIONS = 50
SAVE_KEY_AGE = 3600
SAVE_KEYS = 256
# The patterns below run on every line of a text the browser sends. Each runs in linear time: no match can start
# inside a run of spaces, and nothing lazy meets a trailing \s*. Long runs of spaces took seconds before (15 Nov 2026).
HEADING = re.compile(r'#{1,6}\s+(\S(?:.*\S)?|)\s*$')
ITEM = re.compile(r'[-*] \[([ xX])\] (.*)$')
SOURCE = re.compile(r'(?<!\s)\s*\((?:claude|codex)(?: · [^()·]+)*\)\s*$')
ID = re.compile(r'(?<!\s)\s+#B([0-9]+)\s*$')  # every item ends with its ID, like #B12. The UI gives IDs the same way (backlogItems.ts).
ID_QUERY = re.compile(r'#?[Bb]([0-9]+)')
STATUS = re.compile(r'\s+- (?:Doing|Done):')
PRIORITY = re.compile(r'  - Priority: yes *')
TARGET = re.compile(r'\s+- Target:(?: (.*))?$')
# The items this one waits on (B1458), exactly "  - Needs: B3, B4". A note like "Needs: access to B1 logs" stays a note.
NEEDS = re.compile(r'\s+- Needs: (B[0-9]+(?:, B[0-9]+)*)$')
HANDOFF = 'handoff to a new tab'
LOST = '- Claim lost:'  # a claim another tab took over (_lose); its tab cannot finish the item (_fence)
CHAT_ID = r'[A-Za-z0-9_-]{1,80}'
PANE_HINT = re.compile(r'pane (%[0-9]+)')
ARCHIVE_STAMP = re.compile(rf' \(moved {tether_zone.STAMP_PATTERN}\)$')
WORKTREE = re.compile(r'gitdir:\s*(.+?)/\.git/worktrees/')
_SEEN = 'backlog-seen.json'
_observed_files = None
_READ = object()  # _catch_up reads DONE.md itself
_busy_since = None
BUSY_LIMIT = 30.0
LOG = logging.getLogger(__name__)
SHA256 = re.compile(r'[0-9a-f]{64}')
MISSING_REF = 'Tether could not confirm the backlog item reference.'


def folder():
    return paths.TETHER / 'backlog'


def _path():
    path = folder() / 'BACKLOG.md'
    if folder().is_symlink() or path.is_symlink():
        raise invalid('The backlog is a link. Tether does not open it.')
    return path


def _ids(text):
    return [int(found[1]) for line in text.split('\n') if ITEM.fullmatch(line) and (found := ID.search(line))]


def _last_id():
    """The highest ID ever saved. Items can leave the list (moved to DONE.md, or deleted), so the list alone cannot
    say which IDs were given."""
    try:
        return int(_read(folder() / 'last-id', 32).strip() or 0)
    except ValueError:
        return 0


def _state(text):
    return {'text': text, 'version': hashlib.sha256(text.encode('utf-8', 'surrogatepass')).hexdigest(), 'limit': LIMIT,
            'next_id': max(_ids(text) + [_last_id()]) + 1, 'archived_done': _archived_needed(text)}


def _archived_needed(text):
    """The needed IDs that left the list for DONE.md ticked, like ['B3']. The UI cannot read DONE.md, so this tells it
    which of an item's needs are done although the list no longer shows them (B1458)."""
    if '- Needs: B' not in text:
        return []
    lines = _lines(text)
    missing = _needed(lines) - set(_ids(text))
    return [f'B{number}' for number in sorted(_archived_done(missing))]


def read():
    """The text and a version made from it. A file that grew too long is refused: showing part of it would make the
    next save drop the rest."""
    text = _read(_path(), LIMIT + 1)
    if len(text) > LIMIT:
        raise ProjectError(413, f'The backlog is over {LIMIT:,} characters. Shorten {_path()}.')
    return _state(text)


def _open_lock():
    folder().mkdir(mode=0o700, parents=True, exist_ok=True)
    _path()
    return os.open(folder() / '.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)


@contextlib.contextmanager
def _locked():
    handle = _open_lock()
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        os.close(handle)  # also releases the lock


@contextlib.contextmanager
def _try_locked():
    try:
        handle = _open_lock()
    except OSError:  # a worker can put a folder or a link at the lock path; treat it as a busy lock
        yield False
        return
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(handle)


def _ops_path():
    return folder() / 'ops.json'


def _add_ref(line):
    found = ID.search(line) if isinstance(line, str) else None
    return f'B{found[1]}' if found else None


def valid_add_reply(body):
    ref = _add_ref(body.get('line'))
    return ref is not None and ref == body.get('ref')


def _valid_op(key, record):
    if not op_log.valid_record(key, record) or record['path'] != op_log.BACKLOG_ADD:
        return False
    has_intent = bool({'pre', 'post', 'pre_file'} & record.keys())
    if op_log.is_discard(record):
        return not has_intent
    if not SHA256.fullmatch(record['sha256']):
        return False
    status, body = record.get('status'), record['body']
    if type(status) is not int:
        return False
    if status == 200:
        if not valid_add_reply(body):
            return False
    elif (status, body) != op_log.UNKNOWN_OUTCOME:
        return False
    if not has_intent:
        return True
    identity = record.get('pre_file', False)
    return (status == 200 and all(isinstance(record.get(key), str) and SHA256.fullmatch(record[key])
                                  for key in ('pre', 'post'))
            and (identity is None or isinstance(identity, list) and len(identity) == 4
                 and all(type(part) is int for part in identity)))


def _load_ops(*, strict=False):
    try:
        raw = _read_file(_ops_path(), missing=None)
        if raw is None:
            return {}
        data = json.loads(raw)
        records = data.get('ops') if isinstance(data, dict) else None
        if not isinstance(records, dict) or not all(_valid_op(key, record) for key, record in records.items()):
            raise ValueError('Invalid backlog journal.')
        return records
    except (OSError, ValueError, RecursionError) as exc:
        LOG.warning('Cannot read the backlog operation journal (%s).', type(exc).__name__)
        if strict:
            raise ProjectError(500, 'Tether cannot read the backlog operation journal.') from exc
        return {}


def _save_ops(records):
    op_log.save(_ops_path(), {'ops': records})


def _disk_hash():
    raw = _read_file(_path(), missing=None)
    return hashlib.sha256(raw).hexdigest() if raw is not None else None


def _disk_identity():
    """What a rewrite of the file changes, even one that puts the same bytes back. None: there is no file."""
    try:
        found = os.lstat(_path())
    except FileNotFoundError:
        return None
    return [found.st_ino, found.st_size, found.st_mtime_ns, found.st_ctime_ns]


def _recent_ops(now, *, strict=False):
    return {key: record for key, record in _load_ops(strict=strict).items()
            if 'pre' in record or op_log.is_live(record, now)}


def _settle_ops(records, now, *, key=None):
    """Resolve intents with the backlog lock held, before the next Tether write can change the evidence."""
    pending = [op for op, record in records.items() if 'pre' in record and (key is None or key == op)]
    if pending:
        current, identity = _disk_hash(), _disk_identity()
        for key in pending:
            record = records[key]
            pre, post, pre_file = record.pop('pre'), record.pop('post'), record.pop('pre_file')
            if current == post:
                # The original writer may have stopped before its directory sync. Keep the intent until this succeeds.
                _sync_directory(folder())
                record['at'] = now
            elif current == pre and pre_file is not None and identity is not None and identity == pre_file:
                # The same bytes in the same untouched file: the write never happened.
                del records[key]
            else:
                # A direct edit changed the file, or put the old bytes back after the write. Do not guess.
                record['at'] = now
                record['status'], record['body'] = op_log.UNKNOWN_OUTCOME
        _save_ops(records)


@contextlib.contextmanager
def lock_pending_op(key):
    """Under the ID lock, wait for the backlog only if this request must settle an intent."""
    with _locked() if 'pre' in (_load_ops().get(key) or {}) else contextlib.nullcontext():
        yield


def op_receipt(key, now):
    """Read the other store under the ID lock. lock_pending_op also holds .lock for an intent."""
    record = _load_ops().get(key)
    if record and 'pre' in record:
        records = _recent_ops(now, strict=True)
        _settle_ops(records, now, key=key)
        return records.get(key)
    if record and op_log.is_live(record, now):
        return record


def _keep(text):
    """Keep a copy unless the newest one matches. A failed copy never stops a save."""
    if not text.strip():
        return
    base = folder() / 'versions'
    try:
        base.mkdir(mode=0o700, exist_ok=True)
        names = sorted(base.glob('*.md'))
        if names and _read(names[-1]) == text:
            return
        _write(base / f'{time.time_ns()}.md', text)
        for old in sorted(base.glob('*.md'))[:-VERSIONS]:
            old.unlink(missing_ok=True)
    except OSError:
        pass


def _item_end(lines, at):
    """The end of an item and all its detail lines. Like the UI (backlogItems.ts parseBacklog), an indented line after
    a blank line still belongs to the item; trailing blank lines do not."""
    end = at + 1
    for index in range(at + 1, len(lines)):
        if lines[index].strip():
            if not lines[index][0].isspace():
                break
            end = index + 1
    return end


def _finished(text, everything, keep_since=None):
    """The finished top-level items to move, in file order: (moved [(section, block)], lines, the line numbers to drop).
    everything: all of them; else only until the text is at ARCHIVE_TO or less. keep_since: items done at or after
    this time stay, so the work board still shows them (board_items)."""
    lines = text.split('\n')
    size, moved, section, drop = len(text), [], 'Inbox', set()
    for at, line in enumerate(lines):
        heading = HEADING.fullmatch(line)
        if heading:
            section = heading[1]
            continue
        found = ITEM.fullmatch(line)
        if not found or found[1] == ' ':
            continue
        end = _item_end(lines, at)
        if keep_since is not None and (_done_time(lines[at:end]) or 0) >= keep_since:
            continue
        moved.append((section, lines[at:end]))
        gap = end
        while (at == 0 or not lines[at - 1].strip()) and gap < len(lines) and not lines[gap].strip():
            gap += 1  # no blank line is left where a blank-separated item was
        drop.update(range(at, gap))
        size -= sum(len(part) + 1 for part in lines[at:end])
        if not everything and size <= ARCHIVE_TO:
            break
    return moved, lines, drop


def _kept(text):
    """The length of the text after every finished item moves to DONE.md: the most the list must hold."""
    _, lines, drop = _finished(text, True)
    return len('\n'.join(line for at, line in enumerate(lines) if at not in drop))


def _archive(text, everything=False):
    """Move finished items in file order, with their detail lines, to DONE.md: past ARCHIVE_AT until the text is at
    ARCHIVE_TO or less, or all of them with everything. last-id keeps the moved IDs from being given again. DONE.md is
    written first: a failed write keeps the items in the list, never loses them."""
    if not everything and len(text) <= ARCHIVE_AT:
        return text
    moved, lines, drop = _finished(text, everything, None if everything else time.time() - WEEK)
    if not everything and len(text) - sum(len(lines[at]) + 1 for at in drop) > LIMIT:
        moved, lines, drop = _finished(text, everything)  # the list must fit: this week's finished items move too
    if not moved:
        return text
    stamp = tether_zone.stamp_exact()
    out, last = [], None
    for section, block in moved:
        if section != last:
            out += ['', f'## {section} (moved {stamp})']
            last = section
        out += block
    path = folder() / 'DONE.md'
    if path.is_symlink():
        raise invalid('The backlog archive is a link. Tether does not open it.')
    head = '' if path.exists() else '# Finished backlog items\n\nMoved here from BACKLOG.md, by hand (agent_backlog_cli.py archive) or when the list grew long.\n'
    handle = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(handle, 'a', encoding='utf-8') as archive:
        archive.write(head + '\n'.join(out) + '\n')
    return '\n'.join(line for at, line in enumerate(lines) if at not in drop)


def _replace(current, text, everything=False, audit_before=None, before_write=None, intent=None):
    # Every Tether writer passes here under the backlog lock. Queued adds settle intents before they get here.
    if intent is None:
        now = time.time()
        _settle_ops(_recent_ops(now), now)
    with contextlib.ExitStack() as stack:
        audited = _audit_writable()
        if audited:
            try:
                stack.enter_context(_audit_lock())
            except OSError:
                audited = False
        return _replace_audited(current, text, everything, audit_before, before_write, audited, intent)


def _replace_audited(current, text, everything, audit_before, before_write, audited, intent):
    # Catch up before _archive adds this write's items to DONE.md. Use the file on disk: the caller read `current`
    # before it held the audit lock, and a worker can replace the backlog lock.
    on_disk = _disk_text() if audited else None
    seen = _catch_up(on_disk) if on_disk is not None else None
    highest = max(_ids(current) + _ids(text) + [0])
    if highest > _last_id():
        _write(folder() / 'last-id', f'{highest}\n')
    edited = text
    text = _archive(text, everything)
    if len(text) > LIMIT:
        raise invalid(f'The backlog is full ({LIMIT:,} characters). Delete some items first.')
    _keep(current)  # an agent may have edited the file directly since the last copy
    if before_write:
        before_write()
    if intent is not None:
        op, response, records, now = intent
        path = _path()
        if not path.exists():
            _write(path, '', durable=True)
        pre, pre_file = _disk_hash(), _disk_identity()
        if pre is None or pre_file is None:
            raise OSError('The backlog disappeared before Tether could save the operation.')
        receipt = op.entry(response, 200, now)
        records[op.key] = dict(receipt, pre=pre, pre_file=pre_file,
                               post=hashlib.sha256(text.encode('utf-8')).hexdigest())
        _save_ops(records)
    with op_log.committing() if intent is not None else contextlib.nullcontext():
        _write(_path(), text, durable=intent is not None)
        if intent is not None:
            records[op.key] = receipt
            _save_ops(records)
        _keep(text)
        if audited:
            recorded = audit_before is None or _audit_changes(audit_before, edited)
            # Keep the old snapshot if the file changed after the caller read it, so observe() records the difference.
            if seen is not None and recorded and on_disk == current:
                # Only this write's own archived items join the seen set. Others stay for observe().
                moved = _audit_items(edited)[0].keys() - _audit_items(text)[0].keys()
                _save_seen(text, seen | moved)
        return _state(text)


def _audit_writable():
    try:
        place = audit.folder()
        while not place.exists() and place != place.parent:
            place = place.parent  # the audit folder is made on the first record
        return os.access(place, os.W_OK | os.X_OK)
    except OSError:
        return False


@contextlib.contextmanager
def _audit_lock(block=True):
    """Serialise catch-ups. The lock lives in the audit folder, which a sandboxed worker cannot write. The file is
    write-only (0200), so the worker cannot open it read-only to hold the lock either."""
    place = audit.folder()
    place.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle = os.open(place / '.backlog-seen.lock', os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o200)
    try:
        os.fchmod(handle, 0o200)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if block else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        with contextlib.suppress(OSError):
            os.close(handle)  # also releases the lock; an error here must not fail a saved action


def _save_seen(text, archived):
    try:
        _write(audit.folder() / _SEEN, json.dumps({'text': text, 'archived': sorted(archived)}))
    except Exception as exc:
        audit._warn(f'could not write the backlog snapshot ({type(exc).__name__}).')
        return False
    return True


def _catch_up(text, *, archive=_READ):
    """Record changes since the last audited list, and return the checked DONE.md IDs that the snapshot now holds, or
    None when it did not advance. The caller holds the audit lock. An archive write can be half done or fail half way
    (DONE.md has an item that BACKLOG.md still holds). Such an item is not counted as archived yet, so the next pass
    sees it leave the list for DONE.md."""
    try:
        path = audit.folder() / _SEEN
        old_archived = None
        if path.exists():
            seen = json.loads(_read(path))
            before, old_archived = seen['text'], set(seen['archived'])
        archived = _checked_archive(_read_archive() if archive is _READ else archive)
        if archived and old_archived is not None:
            # Defer only IDs that are new to the snapshot; the snapshot keeps the IDs it already holds.
            listed = _audit_items(text)[0].keys()
            archived = {ref: row for ref, row in archived.items() if ref not in listed or ref in (old_archived or ())}
        if archived is None:
            audit._warn('could not read the backlog archive; items that left the list count as removed.')
        if old_archived is not None:
            if before == text and (archived is None or old_archived == archived.keys()):
                return old_archived
            if not _audit_changes(before, text, observed=True, archived=archived or {}, old_archived=old_archived):
                # Keep the old snapshot. A later pass can repeat successful records, which is better than losing one.
                return None
    except Exception as exc:
        audit._warn(f'could not compare the backlog snapshot ({type(exc).__name__}).')
        return None
    # An unreadable archive keeps the old set, so its new entries still count once it can be read again. Items that
    # left the list meanwhile were recorded as removed; their archive entries must not count again later.
    refs = set(archived) if archived is not None else old_archived or set()
    if archived is None and old_archived is not None:
        refs |= _audit_items(before)[0].keys() - _audit_items(text)[0].keys()
    return refs if _save_seen(text, refs) else None


def _disk_text():
    try:
        text = _file_text(_read_file(_path(), 4 * LIMIT + 1))
    except OSError as exc:
        audit._warn(f'could not read the backlog for the audit ({type(exc).__name__}).')
        return None
    return text if len(text) <= LIMIT else None


def _read_file(path, limit=-1, *, missing=b''):
    # The sandbox can write in this folder. Refuse links and do not wait on pipes.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return missing
    with os.fdopen(fd, 'rb') as source:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f'{path.name} is not a regular file.')
        return source.read(limit)


def _file_text(contents):
    return contents.decode('utf-8', errors='replace').replace('\r\n', '\n').replace('\r', '\n')


def _read_archive():
    """DONE.md, or None when it cannot be read (not a regular file, or too large). Unrelated changes still record."""
    try:
        contents = _read_file(folder() / 'DONE.md', ARCHIVE_READ + 1)
    except OSError:
        return None
    return None if len(contents) > ARCHIVE_READ else contents


def _backlog_files():
    path = _path()
    # DONE.md can change while BACKLOG.md returns to the same bytes.
    return path, _read_file(path, 4 * LIMIT + 1), _read_archive()


def _seen_revision():
    # A CLI write can advance the snapshot between observations and invalidate the cached comparison.
    path = audit.folder() / _SEEN
    try:
        info = path.stat()
    except FileNotFoundError:
        return path, None
    return path, (info.st_dev, info.st_ino, info.st_mtime_ns)


def _backlog_lock_free(locked):
    """A sandboxed worker can hold the backlog lock without end. Wait BUSY_LIMIT seconds, then observe without it."""
    global _busy_since
    if locked:
        _busy_since = None
        return True
    now = time.monotonic()
    if _busy_since is None:
        _busy_since = now
    return now - _busy_since >= BUSY_LIMIT


def observe():
    """Catch up after a file change. A failed observation never fails an audit request, and a busy lock skips it."""
    global _observed_files
    try:
        if (_seen_revision(), _backlog_files()) == _observed_files:
            return
        with _audit_lock(block=False) as audit_locked, _try_locked() as locked:
            if not audit_locked or not _backlog_lock_free(locked):
                return
            revision, files = _seen_revision(), _backlog_files()
            if (revision, files) == _observed_files:
                return
            _, contents, archive = files
            text = _file_text(contents)
            if len(text) > LIMIT:
                raise OSError('The backlog is too long to observe.')
            if _catch_up(text, archive=archive) is not None:
                _observed_files = _seen_revision(), files
    except Exception as exc:
        audit._warn(f'could not observe the backlog ({type(exc).__name__}).')


def watch(stop=None, interval=2.0):
    if stop is None:
        stop = threading.Event()
    while True:
        observe()
        if stop.wait(interval):
            return


def with_ids(text, before=''):
    """Give each item without an ID the next free one, in file order. Text that already has IDs stays the same.
    before: the saved text this replaces. Its IDs count too, so an item deleted in the same save never gives its ID
    again, even before last-id exists."""
    lines = text.split('\n')
    next_id = max(_ids(text) + _ids(before) + [_last_id()]) + 1
    for at, line in enumerate(lines):
        if ITEM.fullmatch(line) and not ID.search(line):
            lines[at] = f'{line.rstrip()} #B{next_id}'
            next_id += 1
    return '\n'.join(lines)


def numbered():
    """read(), after giving IDs to items that have none: a list from before IDs, or an item typed into the file."""
    state = read()
    if with_ids(state['text']) == state['text']:
        return state
    try:
        with _locked():
            current = read()['text']
            fixed = with_ids(current)
            return _replace(current, fixed) if fixed != current else _state(current)
    except ProjectError:  # too full for the IDs: show it as it is
        return read()


def _save_receipts(path, now):
    try:
        data = json.loads(op_log.read_regular(path))
        receipts = data.get('saves') if isinstance(data, dict) else None
        if not isinstance(receipts, dict) or any(
            not op_log.UUID.fullmatch(key) or type(at) not in (int, float) or not 0 <= at < float('inf')
            for key, at in receipts.items()
        ):
            raise ValueError('Invalid save receipts.')
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError) as exc:
        LOG.warning('Ignoring unreadable backlog saves.json (%s).', type(exc).__name__)
        return {}
    return {key: at for key, at in receipts.items() if at > now - SAVE_KEY_AGE}


def save(text, version, key=None):
    """Replay a known save, or save over the version the person last saw and assign item IDs."""
    if not isinstance(text, str):
        raise invalid('Invalid backlog text.')
    if not isinstance(version, str):
        raise invalid('Reload the backlog and try again.')
    if key is not None and (not isinstance(key, str) or not op_log.UUID.fullmatch(key)):
        raise invalid('Invalid backlog save key.')
    if len(text) > LIMIT and _kept(text) > LIMIT:  # before the lock and the ID pass; finished items can move to DONE.md
        raise invalid(f'The backlog is full ({LIMIT:,} characters). Delete some items first.')
    with _locked():
        if key is not None:
            path = folder() / 'saves.json'
            now = time.time()
            receipts = _save_receipts(path, now)
            if key in receipts:
                return dict(read(), replayed=True)
        current = read()
        if current['version'] != version:
            raise ProjectError(409, 'The backlog changed while you were editing.')
        saved = _replace(current['text'], _met_needs(current['text'], with_ids(text, current['text'])),
                         audit_before=current['text'])
        if key is not None:
            receipts[key] = now
            newest = sorted(receipts, key=receipts.__getitem__)[-SAVE_KEYS:]
            try:
                op_log.save(path, {'saves': {key: receipts[key] for key in newest}})
            except OSError as exc:
                LOG.warning('Could not write backlog saves.json (%s).', type(exc).__name__)
        return saved


def archive_done(dry_run=False):
    """Move every finished item, with its detail lines, to DONE.md now. Returns (items moved, characters before, after)."""
    with _locked():
        current = read()['text']
        moved, lines, drop = _finished(current, True)
        after = _kept(current)
        if moved and not dry_run:
            after = len(_replace(current, current, everything=True)['text'])
        return len(moved), len(current), after


def _one_line(text):
    return ' '.join(text.split()) if isinstance(text, str) else ''


def _lines(text):
    lines = text.split('\n')
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def _section(lines, project):
    """The (start, end) lines of the inbox, or of a project's items. start is None when the project has no heading yet."""
    headings = [at for at, line in enumerate(lines) if HEADING.fullmatch(line)]
    if not project:
        return 0, headings[0] if headings else len(lines)
    for place, at in enumerate(headings):
        if HEADING.fullmatch(lines[at])[1].casefold() == project.casefold():
            return at + 1, headings[place + 1] if place + 1 < len(headings) else len(lines)
    return None, len(lines)


def _insert_at_end(lines, start, end, new):
    """Put new lines after the section's last line that is not blank, with a blank line before a following heading."""
    at = end
    while at > start and not lines[at - 1].strip():
        at -= 1
    lines[at:at] = new
    after = at + len(new)
    if after < len(lines) and lines[after].strip():
        lines.insert(after, '')


def _change(change, audit_action=True):
    with _locked():
        current = read()['text']
        lines = _lines(current)
        result = change(lines)
        _replace(current, with_ids('\n'.join(lines) + '\n', current), audit_before=current if audit_action else None)
    return result


def add_reply(line):
    ref = _add_ref(line)
    if ref is None:
        raise ProjectError(500, MISSING_REF)
    return {'line': line, 'ref': ref}


def _detail_line(text):
    """Ordinary detail text uses `- `, or `* ` when it would otherwise look like an explicit Target line."""
    plain = f'  - {text}'
    return f'  * {text}' if TARGET.fullmatch(plain) or NEEDS.fullmatch(plain) else plain


def _add_locked(item, source, project, details, *, target=None, literal=False, before_write=None, op=None, records=None, now=None,
                needs=None):
    item = _one_line(item)
    if not item:
        raise invalid('Write the item text.')
    if target is not None:
        target = _one_line(target)
        if not target:
            raise invalid('Write the target text.')
    current = read()['text']
    lines = _lines(current)
    numbers = _needs_numbers(needs or ())
    _known(lines, numbers, None)  # a new item: nothing waits on it yet, so it closes no cycle
    below = ([f'  - Target: {target}'] if target else []) + ([_needs_line(numbers)] if numbers else []) \
        + [_detail_line(text) for text in map(_one_line, details) if text]
    title = f'- [ ] {item}{f" ({source})" if source else ""}'
    # Task-source titles are data. A trailing #B12 in one cannot pick the item's ID.
    if literal and ID.search(title):
        suffix = with_ids('\n'.join([*lines, '- [ ] New item'])).split('\n')[-1]
        line = title + ID.search(suffix)[0]
    else:
        line = with_ids('\n'.join([*lines, title])).split('\n')[-1]
    start, end = _section(lines, project)
    if start is None:
        lines.extend([''] * bool(lines) + [f'## {project}', line, *below])
    else:
        _insert_at_end(lines, start, end, [line, *below])
    response = add_reply(line) if op else None
    _replace(current, with_ids('\n'.join(lines) + '\n', current), audit_before=current,
             before_write=(lambda: before_write(line)) if before_write else None,
             intent=(op, response, records, now) if op else None)
    return response if op else line


def add(item, source='', project='', details=(), *, target=None, literal=False, before_write=None, needs=None):
    """Add to a project or the inbox. needs: IDs of items it waits on (set_needs)."""
    with _locked():
        return _add_locked(item, source, project, details, target=target, literal=literal, before_write=before_write,
                           needs=needs)


def add_queued(op, prepare):
    """Check for replay before validating and applying a new queued add."""
    import reminders

    with _locked():
        now = time.time()
        records = _recent_ops(now, strict=True)
        _settle_ops(records, now, key=op.key)
        refusal = op_log.known_reply(op, records, now, reminders.op_receipt(op.key, now)) or op.age_refusal(now)
        if refusal:
            return refusal
        if len(records) >= op_log.LIMIT:
            return op_log.RECEIPTS_FULL
        # A new write changes the evidence for every outstanding intent.
        _settle_ops(records, now)
        item, source, details = prepare()
        return 200, _add_locked(item, source, '', details, literal=True, op=op, records=records, now=now)


def discard_op(key, route, created):
    import reminders

    with _locked():
        now = time.time()
        records = _recent_ops(now, strict=True)
        _settle_ops(records, now, key=key)
        other = reminders.op_receipt(key, now), reminders._path()
        return op_log.discard_record(key, route, created, now, records, _ops_path(), _save_ops, other)


def has_id(ref):
    """Check a task-source copy by ID, including items that moved to the archive."""
    number = int(ref[1:])
    with _locked():
        return number in _ids(read()['text']) or number in _ids(_read(folder() / 'DONE.md'))


def is_open(ref):
    """Check whether the item is still open in any project or the Inbox."""
    match = ID_QUERY.fullmatch(ref)
    if not match:
        return False
    with _locked():
        lines = read()['text'].split('\n')
        try:
            _by_id(lines, int(match[1]), need_open=True)
        except ProjectError:
            return False
    return True


def _open_items(lines, project, *, include_inbox=True):
    spans = [_section(lines, '')] if include_inbox else []
    if project:
        spans.append(_section(lines, project))
    for start, end in spans:
        for at in range(start or 0, end if start is not None else 0):
            found = ITEM.fullmatch(lines[at])
            if found and found[1] == ' ':
                yield at, _bare(found[2])


def _bare(text):
    """An item's words, without its ID and the record of who added it."""
    return SOURCE.sub('', ID.sub('', text))


def _last_status(lines, label):
    return next((line for line in reversed(lines) if line.lstrip().startswith(label)), None)


def _audit_items(text, *, blocks=None, unnumbered_blocks=None):
    lines = text.split('\n')
    items, unnumbered = {}, Counter()
    project = None
    for at, line in enumerate(lines):
        heading = HEADING.fullmatch(line)
        if heading:
            project = heading[1] or None
        elif item := ITEM.fullmatch(line):
            end = _item_end(lines, at)
            doing_line = _last_status(lines[at + 1:end], '- Doing:')
            doing = doing_line.split(':', 1)[1].strip() if doing_line else None
            stage = 'done' if item[1] != ' ' else 'building' if doing is not None else 'ready'
            snapshot = (project, _bare(item[2]).strip(), stage, doing)
            if number := ID.search(line):
                ref = f'B{number[1]}'
                items[ref] = snapshot
                if blocks is not None:
                    blocks[ref] = lines[at:end]
            else:
                unnumbered[snapshot] += 1
                if unnumbered_blocks is not None:
                    unnumbered_blocks[snapshot].append(lines[at:end])
    return items, unnumbered


def done_ids():
    """Completed items from both files. The current item wins during an archive write."""
    archive = folder() / 'DONE.md'
    if archive.is_symlink():
        raise invalid('The backlog archive is a link. Tether does not open it.')
    # Read the current list first: archive writes the destination before removing source items. Both files use the
    # bounded, non-blocking read of the audit snapshot (B303): a pipe or a huge file never stalls a listing. The
    # done check needs no next ID, so last-id is not read.
    text = _file_text(_read_file(_path(), 4 * LIMIT + 1))
    if len(text) > LIMIT:
        raise ProjectError(413, f'The backlog is over {LIMIT:,} characters. Shorten {_path()}.')
    contents = _read_file(archive, ARCHIVE_READ + 1)
    if len(contents) > ARCHIVE_READ:
        raise invalid(f'The backlog archive is over {ARCHIVE_READ:,} bytes. Tether does not read it.')
    return set(_done_in(_file_text(contents), text))


@lru_cache(maxsize=4)
def _done_in(archived, current):
    """The done IDs of the two texts. Every tab list asks, and the texts rarely change (B1735)."""
    items = _audit_items(archived)[0] | _audit_items(current)[0]
    return frozenset(ident for ident, item in items.items() if item[2] == 'done')


def _pane_hint(kind, block):
    if not block:
        return None
    if kind == 'backlog.add':
        source = SOURCE.search(ID.sub('', block[0]))
        if source and (pane := PANE_HINT.search(source[0])):
            return pane[1]
    if kind == 'backlog.done':
        done = _last_status(block[1:], '- Done:')
        dated = DONE_AT.fullmatch(done.rstrip()) if done else None
        source = SOURCE.search(dated[2]) if dated and dated[2] else None
        if source and source[0][0].isspace() and (pane := PANE_HINT.search(source[0])):
            return pane[1]
    if kind in ('backlog.start', 'backlog.done'):
        doing = _last_status(block[1:], '- Doing:')
        if doing:
            who = _doing_owner(doing.split(':', 1)[1].strip())
            if SOURCE.fullmatch(f'({who})') and (pane := PANE_HINT.search(who)):
                return pane[1]
    return None


def _checked_archive(contents):
    if contents is None:
        return None
    blocks = {}
    items, _ = _audit_items(_file_text(contents), blocks=blocks)
    return {ref: (row, blocks[ref]) for ref, row in items.items() if row[2] == 'done'}


def _audit_changes(before, after, *, observed=False, archived=None, old_archived=frozenset()):
    # The sheet saves a whole list, while the CLI and board change one item. Compare the intended items before
    # automatic archiving so the same action records once and archiving does not look like a deletion.
    archived = archived or {}
    new_archived = archived.keys() - old_archived
    if before == after and not new_archived:
        return True
    previous, unnumbered = _audit_items(before)
    blocks = {}
    unnumbered_blocks = defaultdict(list) if observed else None
    current, current_unnumbered = _audit_items(after, blocks=blocks if observed else None,
                                               unnumbered_blocks=unnumbered_blocks)
    added_unnumbered = current_unnumbered - unnumbered
    unnumbered -= current_unnumbered  # only items that left the unnumbered list can get an ID or be removed
    succeeded = True

    def record(kind, summary, *, block=(), **detail):
        nonlocal succeeded
        if observed:
            pane = _pane_hint(kind, block)
            actor = {'source': 'agent-cli', 'pane': pane} if pane else {'source': 'unknown'}
            detail.update(observed=True, actor=actor)
            summary += ' (seen in the file)'
        try:
            if audit.record(kind, summary, **detail) is None:
                succeeded = False
        except Exception as exc:
            succeeded = False
            audit._warn(f'could not record ({type(exc).__name__}).')

    by_title = defaultdict(list)
    if unnumbered:
        # An existing item can get its first ID during a write. Match unchanged items before matching a legacy
        # item whose stage or section changed, so a save neither invents an add nor loses that actual action.
        added = {ref: row for ref, row in current.items() if ref not in previous}
        for ref, row in added.items():
            if unnumbered[row]:
                previous[ref] = row
                unnumbered[row] -= 1
        for row, count in unnumbered.items():
            by_title[row[1]].extend([row] * count)
        # Same title in two projects: pair every item with one from its own project first, and only then pair the
        # rest across projects, so a done in one project and a move in another do not look like two moves.
        for same_project in (True, False):
            for ref, (project, title, _, _) in added.items():
                rows = by_title[title]
                at = next((at for at, row in enumerate(rows) if not same_project or row[0] == project), None)
                if ref not in previous and at is not None:
                    previous[ref] = rows.pop(at)
    for ref, (project, title, stage, doing) in current.items():
        short = audit.clip(title, 80)
        block = blocks.get(ref, ())
        started = 'handed to a new tab' if doing is not None and HANDOFF in doing else 'started'
        if ref not in previous:
            record('backlog.add', f'{ref} added: {short}', project=project, block=block)
            if observed and stage != 'ready':  # an add and a start or done that the server saw in one change
                record(f'backlog.{"start" if stage == "building" else "done"}',
                       f'{ref} {started if stage == "building" else "done"}: {short}', project=project, block=block)
            continue
        old_project, _, old_stage, old_doing = previous[ref]
        if project != old_project:
            record('backlog.move', f'{ref} moved: {short}', project=project,
                   from_project=old_project or 'Inbox', to_project=project or 'Inbox')
        if stage == 'building' and (stage != old_stage or doing != old_doing):
            record('backlog.start', f'{ref} {started}: {short}', project=project, block=block)
        elif stage == 'done' and stage != old_stage:
            record('backlog.done', f'{ref} done: {short}', project=project, block=block)
        elif stage == 'ready' and stage != old_stage:
            record('backlog.move', f'{ref} moved to Ready: {short}', project=project, from_stage=old_stage,
                   to_stage=stage)
    for ref, (project, title, stage, _) in previous.items():
        if ref in current:
            continue
        if ref not in new_archived:  # an entry the snapshot already held does not vouch for this removal
            record('backlog.remove', f'{ref} removed: {audit.clip(title, 80)}', project=project)
        elif stage != 'done':
            record('backlog.done', f'{ref} done: {audit.clip(title, 80)}', project=project, block=archived[ref][1])
    for ref in sorted(new_archived - previous.keys() - current.keys()):
        (project, title, _, _), block = archived[ref]
        project = ARCHIVE_STAMP.sub('', project or '')
        project = None if project == 'Inbox' else project
        record('backlog.add', f'{ref} added: {audit.clip(title, 80)}', project=project, block=block)
        record('backlog.done', f'{ref} done: {audit.clip(title, 80)}', project=project, block=block)
    if observed:
        for row, count in added_unnumbered.items():
            project, title, _, _ = row
            for block in unnumbered_blocks[row][-count:]:
                record('backlog.add', f'Added backlog item: {audit.clip(title, 80)}', project=project, block=block)
    for rows in by_title.values():
        for project, title, _, _ in rows:
            record('backlog.remove', f'Removed backlog item: {audit.clip(title, 80)}', project=project)
    return succeeded


def _by_id(lines, number, need_open):
    for at, line in enumerate(lines):
        found = ITEM.fullmatch(line)
        id_found = found and ID.search(line)
        if id_found and int(id_found[1]) == number:
            if need_open and found[1] != ' ':
                raise invalid(f'B{number} is already done.')
            return at
    raise invalid(f'No item B{number}. Run list to see the IDs.')


def _match(lines, query, project, need_open=True):
    """The one item that an ID names, anywhere in the list, or the one open item that the words name, in the inbox
    or this project. Never a guess between several."""
    query = _one_line(query).casefold()
    if not query:
        raise invalid('Write the item ID, like B12, or part of the item text.')
    by_id = ID_QUERY.fullmatch(query)
    if by_id:
        return _by_id(lines, int(by_id[1]), need_open)
    items = list(_open_items(lines, project))
    found = [at for at, text in items if text.casefold() == query] or [at for at, text in items if query in text.casefold()]
    if not found:
        raise invalid('No open item matches that. Run list to see them.')
    if len(found) > 1:
        raise invalid(f'{len(found)} open items match that. Use more of the item text.')
    return found[0]


def _target(details):
    """The item's measurable target from its detail lines, or ''."""
    found = ''
    for line in details:
        match = TARGET.fullmatch(line)
        if match and match[1]:
            text = match[1].strip()
            if text:
                found = text
    return found


def _set_target_lines(lines, at, target):
    """Replace any Target lines on this item and place the new one after leading Priority/Doing/Lost lines."""
    end = _item_end(lines, at)
    kept = [line for line in lines[at + 1:end] if not TARGET.fullmatch(line)]
    lines[at + 1:end] = kept
    pos = at + 1
    while pos < at + 1 + len(kept) and (
        PRIORITY.fullmatch(lines[pos]) or lines[pos].lstrip().startswith(('- Doing:', LOST))
    ):
        pos += 1
    lines.insert(pos, f'  - Target: {target}')


def add_detail(query, text=None, project='', pane='', chat='', *, target=None):
    """Add an indented line under an item, set its measurable target, or both.
    pane, chat: the calling tab, refused if it lost its claim (_fence)."""
    if text is None and target is None:
        raise invalid('Write the detail text or --target.')
    if text is not None:
        text = _one_line(text)
        if not text:
            raise invalid('Write the detail text.')
    if target is not None:
        target = _one_line(target)
        if not target:
            raise invalid('Write the target text.')

    def change(lines):
        at = _match(lines, query, project, need_open=False)
        _fence(lines, at, pane, chat)
        if target is not None:
            _set_target_lines(lines, at, target)
        if text is not None:
            lines.insert(_block_end(lines, at), _detail_line(text))
    _change(change, audit_action=False)


def set_target(query, target, project='', pane='', chat=''):
    """Set or replace the measurable target on an item."""
    add_detail(query, None, project, pane, chat, target=target)


def set_priority(query, on, project=''):
    """Set or clear the priority mark on an open item."""
    def change(lines):
        at = _match(lines, query, project)
        end = _item_end(lines, at)
        details = lines[at + 1:end]
        if on:
            if not any(map(PRIORITY.fullmatch, details)):
                lines.insert(at + 1, '  - Priority: yes')
        else:
            lines[at + 1:end] = [line for line in details if not PRIORITY.fullmatch(line)]
        return lines[at]
    return _change(change, audit_action=False)


def _needs(details):
    """The IDs an item's last Needs line names, like ['B3', 'B4'], in order."""
    found = next((match[1] for line in reversed(details) if (match := NEEDS.fullmatch(line))), '')
    return [f'B{number}' for number in dict.fromkeys(int(n) for n in re.findall(r'B([0-9]+)', found))]


def _needed(lines):
    """Every ID that some item's Needs line names."""
    return {int(n) for line in lines if (match := NEEDS.fullmatch(line)) for n in re.findall(r'B([0-9]+)', match[1])}


def _archived_done(numbers):
    """Of these IDs, the ones DONE.md holds ticked. An unreadable archive counts none: the items keep waiting."""
    if not numbers:
        return set()
    archived = _checked_archive(_read_archive()) or {}
    return {number for number in numbers if f'B{number}' in archived}


def _done_numbers(lines, wanted=None):
    """Of the wanted IDs (default: every needed ID), the finished ones: ticked in the list, or gone from it to DONE.md
    ticked. An open item, and one deleted without being done, are not finished: a cancelled item readies nothing, and
    reopening an item holds its dependents again (B1458)."""
    wanted = _needed(lines) if wanted is None else set(wanted)
    listed = {int(number[1]): found[1] != ' ' for line in lines
              if (found := ITEM.fullmatch(line)) and (number := ID.search(line))}
    return {n for n in wanted if listed.get(n)} | _archived_done(wanted - listed.keys())


def _met_needs(before, after):
    """A save that removes ticked items (Clear done, or deleting a done item) would lose the proof that they were done,
    and their dependents would wait again. Drop those IDs from the Needs lines instead: the need was met. An open item
    that a save removes stays in its dependents' Needs lines, so they keep waiting (B1458)."""
    if '- Needs: B' not in after:
        return after
    met = {int(number[1]) for line in _lines(before)
           if (found := ITEM.fullmatch(line)) and found[1] != ' ' and (number := ID.search(line))} - set(_ids(after))
    if not met:
        return after
    out = []
    for line in after.split('\n'):
        match = NEEDS.fullmatch(line)
        if match:
            left = [ref for ref in match[1].split(', ') if int(ref[1:]) not in met]
            if not left:
                continue
            line = _needs_line(int(ref[1:]) for ref in left)
        out.append(line)
    return '\n'.join(out)


def _waits_on(lines, at, done=None):
    """The needed items that are not done yet: [] when this item is ready."""
    found = _needs(lines[at + 1:_item_end(lines, at)])
    if not found:
        return []
    done = _done_numbers(lines, {int(ref[1:]) for ref in found}) if done is None else done
    return [ref for ref in found if int(ref[1:]) not in done]


def _waiting_error(lines, at, waiting, what):
    number = ID.search(lines[at])
    name = f'B{number[1]}' if number else 'This item'
    return invalid(f'{name} waits on {", ".join(waiting)}, which {"is" if len(waiting) == 1 else "are"} not done. '
                   f'{what} Run "needs {name} --none" only if the user says it no longer waits.')


def _needs_numbers(refs):
    numbers = []
    for ref in refs:
        for part in filter(None, re.split(r'[\s,]+', ref or '')):
            found = ID_QUERY.fullmatch(part)
            if not found:
                raise invalid(f'"{part}" is not an item ID. Write IDs like B12.')
            numbers.append(int(found[1]))
    if refs and not numbers:
        raise invalid('Name at least one item ID, like B12. To clear the list, use --none.')
    return list(dict.fromkeys(numbers))


def _needs_line(numbers):
    return '  - Needs: ' + ', '.join(f'B{number}' for number in numbers)


def _known(lines, numbers, own):
    """Refuse IDs that name no item, so a typo cannot make an item wait on nothing, and an item that waits on itself."""
    if own in numbers:
        raise invalid(f'B{own} cannot wait on itself.')
    unknown = set(numbers) - set(_ids('\n'.join(lines)))
    if unknown:
        archive = _read_archive()
        unknown -= set(_ids(_file_text(archive))) if archive is not None else set()
    if unknown:
        raise invalid(f'No item {", ".join(f"B{n}" for n in sorted(unknown))}. Run list or show to check the IDs.')


def _cycle(lines, own, numbers):
    """The chain that would wait on itself if item own waited on numbers, like [12, 3, 12], or None."""
    graph = {}
    for at, line in enumerate(lines):
        if ITEM.fullmatch(line) and (number := ID.search(line)):
            graph[int(number[1])] = [int(ref[1:]) for ref in _needs(lines[at + 1:_item_end(lines, at)])]
    graph[own] = list(numbers)
    stack, seen = [(own, [own])], set()
    while stack:
        node, path = stack.pop()
        for after in graph.get(node, ()):
            if after == own:
                return path + [own]
            if after not in seen:
                seen.add(after)
                stack.append((after, path + [after]))
    return None


def set_needs(query, refs, project='', pane='', chat=''):
    """Replace the list of items this open item waits on; an empty list clears it. Like Vercel Board's tasks needs:
    only an open item that no other tab holds, every ID must name an item, and no chain may wait on itself.
    Returns (item line, the IDs it still waits on)."""
    numbers = _needs_numbers(refs)

    def change(lines):
        at = _match(lines, query, project)
        _fence(lines, at, pane, chat)
        own = ID.search(lines[at])
        if not own:
            raise invalid('This item has no ID yet. Try again.')
        own = int(own[1])
        doing = _last_status(lines[at + 1:_item_end(lines, at)], '- Doing:')
        if doing:
            if _names(doing, pane, chat):
                raise invalid(f'B{own} is in progress by this tab. Change what it waits on only while no tab holds it: '
                              f'run release B{own} first.')
            raise invalid(f'B{own} is in progress by {_worker(doing.split(":", 1)[1].strip())}. '
                          'Change what it waits on only while no tab holds it.')
        _known(lines, numbers, own)
        loop = _cycle(lines, own, numbers)
        if loop:
            raise invalid('That would make items wait on each other: ' + ' -> '.join(f'B{n}' for n in loop) + '.')
        end = _item_end(lines, at)
        kept = [line for line in lines[at + 1:end] if not NEEDS.fullmatch(line)]
        lines[at + 1:end] = kept
        if numbers:
            pos = at + 1
            while pos < at + 1 + len(kept) and (
                    PRIORITY.fullmatch(lines[pos]) or TARGET.fullmatch(lines[pos])
                    or lines[pos].lstrip().startswith(('- Doing:', LOST))):
                pos += 1
            lines.insert(pos, _needs_line(numbers))
        return lines[at], _waits_on(lines, at)
    return _change(change, audit_action=False)


def _readied(lines, number):
    """The open items that needed B{number} and, now that it is done, wait on nothing."""
    done, out = None, []
    for at, line in enumerate(lines):
        item = ITEM.fullmatch(line)
        if item and item[1] == ' ' and f'B{number}' in _needs(lines[at + 1:_item_end(lines, at)]):
            done = _done_numbers(lines) if done is None else done
            if not _waits_on(lines, at, done):
                out.append(brief(line))
    return out


def reword(query, text, project=''):
    """Give an item new words. Its ID and the record of who added it stay."""
    text = _one_line(text)
    if not text:
        raise invalid('Write the item text.')

    def change(lines):
        at = _match(lines, query, project, need_open=False)
        line = lines[at]
        body = ITEM.fullmatch(line)[2]
        number = ID.search(body)
        source = SOURCE.search(ID.sub('', body))
        lines[at] = f'{line[:line.index("] ") + 2]}{text}{source[0].rstrip() if source else ""}{number[0] if number else ""}'
        return lines[at]
    return _change(change, audit_action=False)


def move(query, target, project=''):
    """Move an item and its details to the end of another project's items, or to the inbox when target is empty.
    A project heading left with no lines goes."""
    target = _clean(_one_line(target))

    def change(lines):
        at = _match(lines, query, project, need_open=False)
        block = lines[at:_block_end(lines, at)]
        del lines[at:at + len(block)]
        for heading in [at for at, line in enumerate(lines) if HEADING.fullmatch(line)][::-1]:
            start, end = _section(lines, HEADING.fullmatch(lines[heading])[1])
            if start == heading + 1 and not any(line.strip() for line in lines[start:end]):
                del lines[heading:end]
        while lines and not lines[-1].strip():
            lines.pop()
        start, end = _section(lines, target)
        if start is None:
            lines.extend([''] * bool(lines) + [f'## {target}', *block])
        else:
            _insert_at_end(lines, start, end, block)
        return block[0]
    return _change(change)


def _block_end(lines, at):
    at += 1
    while at < len(lines) and lines[at].strip() and lines[at][0].isspace():
        at += 1
    return at


def _drop_status(lines, at):
    """Remove the item's Doing and Done lines, after a blank line too (_item_end). Other details stay."""
    end = _item_end(lines, at)
    lines[at + 1:end] = [line for line in lines[at + 1:end] if not STATUS.match(line)]


def start(query, who, project='', notes=None, pane='', chat=''):
    """Mark an open item as in progress, by whom. A second start replaces the first. The item's detail lines go
    into notes, a list: read here, so an item that has no ID yet gives them too. pane, chat: the calling tab; a claim
    another tab held is recorded as lost (_lose)."""
    def change(lines):
        at = _match(lines, query, project)
        waiting = _waits_on(lines, at)
        if waiting:
            raise _waiting_error(lines, at, waiting, 'Take another item, or wait until those are done.')
        _lose(lines, at, pane, chat)
        _regain(lines, at, pane, chat)
        _drop_status(lines, at)
        if notes is not None:
            notes.extend(line for line in lines[at + 1:_item_end(lines, at)]
                         if line.strip() and not line.lstrip().startswith(LOST))
        lines.insert(at + 1, f'  - Doing: {_one_line(who) or "someone"}')
        return lines[at]
    return _change(change)


def claim_send(ref, who, expect):
    """Claim an item before the app sends it to a chat (B1489). expect: the Doing line the sender saw, or ''. An item
    that is done, waits, or has another Doing line now is refused, so nothing is sent. Gives the new Doing line, which
    send_settled needs, and the status lines that it replaced."""
    who = _one_line(who) or 'someone'
    pane = PANE_REF.search(who)
    pane, chats = pane[1] if pane else '', owner_chats(f'- Doing: {who}')
    made = {'claim': f'- Doing: {who} · send {secrets.token_hex(3)}'}

    def change(lines):
        try:
            at = _match(lines, ref, '')
        except ProjectError as error:  # say what did not happen too
            raise invalid(f'{error} Nothing was sent.') from None
        number = ID.search(lines[at])
        name = f'B{number[1]}' if number else 'This item'
        details = lines[at + 1:_item_end(lines, at)]
        doing = _last_status(details, '- Doing:')
        if (doing or '').strip() != _one_line(expect):
            now = f'is in progress by {_worker(doing.split(":", 1)[1].strip())}' if doing else 'is no longer in progress'
            raise invalid(f'{name} changed: it {now}. Nothing was sent. Open Send again.')
        waiting = _waits_on(lines, at)
        if waiting:
            raise invalid(f'{name} waits on {", ".join(waiting)}, which {"is" if len(waiting) == 1 else "are"} not done. '
                          'Nothing was sent.')
        made['previous'] = [line for line in details if STATUS.match(line)]
        _lose(lines, at, pane, chats[-1] if chats else '')
        _drop_status(lines, at)
        lines.insert(at + 1, f'  {made["claim"]}')
        return lines[at]
    _change(change)
    return made


def send_settled(ref, claim, who='', previous=()):
    """After claim_send. who: the message was sent, so the Doing line now names the chat that got it. No who: nothing
    was sent, so the claim goes and the replaced status lines come back. An item whose Doing line is no longer this
    claim, for example because the new tab already ran start, stays as it is."""
    who, claim = _one_line(who), _one_line(claim)
    if not isinstance(previous, (list, tuple)) or len(previous) > 20 or not all(
            isinstance(line, str) and STATUS.match(line) and '\n' not in line and '\r' not in line for line in previous):
        raise invalid('Invalid status lines.')

    def change(lines):
        at = _match(lines, ref, '', need_open=False)
        end = _item_end(lines, at)
        doing = _last_status(lines[at + 1:end], '- Doing:')
        if doing is None or doing.strip() != claim:
            return lines[at]
        if who:
            pane = PANE_REF.search(who)
            chats = owner_chats(f'- Doing: {who}')
            _regain(lines, at, pane[1] if pane else '', chats[-1] if chats else '')
            lines[lines.index(doing, at + 1)] = f'  - Doing: {who}'
            return lines[at]
        _drop_doing(lines, at, end)
        replaced = _last_status(list(previous), '- Doing:')
        if replaced:  # the record that claim_send added for the owner it replaced
            lost = f'{LOST} {_doing_owner(replaced.split(":", 1)[1].strip())}'
            end = _item_end(lines, at)
            lines[at + 1:end] = [line for line in lines[at + 1:end] if line.strip() != lost]
        lines[at + 1:at + 1] = previous
        return lines[at]
    _change(change)


def _claim_id(ref, pane, chat):
    found = ID_QUERY.fullmatch(_one_line(ref))
    if not found:
        raise invalid('Write the item ID, like B12.')
    if not pane and not chat:
        raise invalid('Run this command from an agent tab with a pane or chat ID.')
    return int(found[1])


def _drop_doing(lines, at, end):
    lines[at + 1:end] = [line for line in lines[at + 1:end] if not line.lstrip().startswith('- Doing:')]


def _lose(lines, at, pane, chat):
    """Before this tab replaces another tab's claim, record that claim as lost, so the other tab cannot finish the item
    or add to it later (_fence; Vercel Board's claim_lost, B1457). A handoff reservation is a planned move: no record."""
    doing = _last_status(lines[at + 1:_item_end(lines, at)], '- Doing:')
    if doing is None or HANDOFF in doing or _names(doing, pane, chat):
        return
    owner = _doing_owner(doing.split(':', 1)[1].strip())
    if PANE_REF.search(owner) or owner_chats(doing):
        lines.insert(at + 1, f'  {LOST} {owner}')


def _regain(lines, at, pane, chat):
    """start: this tab claims the item again, so its own records of a lost claim go."""
    if pane or chat:
        end = _item_end(lines, at)
        lines[at + 1:end] = [line for line in lines[at + 1:end]
                             if not (line.lstrip().startswith(LOST) and _names(line, pane, chat))]


def _fence(lines, at, pane, chat):
    """Refuse a tab whose claim on this item another tab took (_lose). Only start claims the item again (_regain)."""
    if not pane and not chat:
        return
    details = lines[at + 1:_item_end(lines, at)]
    if not any(line.lstrip().startswith(LOST) and _names(line, pane, chat) for line in details):
        return
    doing = _last_status(details, '- Doing:')
    number = ID.search(lines[at])
    now = f' It is in progress by {_worker(doing.split(":", 1)[1].strip())} now.' if doing else ''
    raise invalid(f'{"B" + number[1] if number else "This item"}: another tab took this item over and this tab lost its '
                  f'claim.{now} Do not finish it or add to it; tell the user, or run start to claim it again.')


def claim(ref):
    """The last Doing line of an open item, or None. The CLI asks Tether whether its tab is gone (hand, release)."""
    found = ID_QUERY.fullmatch(_one_line(ref))
    if not found:
        raise invalid('Write the item ID, like B12.')
    number = int(found[1])
    lines = _lines(read()['text'])
    at = _by_id(lines, number, need_open=True)
    return _last_status(lines[at + 1:_item_end(lines, at)], '- Doing:')


def claims(project=''):
    """The Doing lines of this project's open items (next)."""
    lines = _lines(numbered()['text'])
    found = (_last_status(lines[at + 1:_item_end(lines, at)], '- Doing:')
             for at, _ in _open_items(lines, project, include_inbox=False))
    return [doing for doing in found if doing]


def hand(ref, who, pane, chat, project='', note='', free=None):
    """Reserve an open item for a new tab. This tab owns the claim until the new tab starts it. free: a Doing line
    whose tab Tether found gone; an item that still has exactly that line is free to take."""
    number = _claim_id(ref, pane, chat)
    note = note.replace('\r', r'\r').replace('\n', r'\n')
    status = f'  - Doing: {_one_line(who)} · {HANDOFF}'
    if note:
        status += f' · note {note}'

    def change(lines):
        at = _by_id(lines, number, need_open=True)
        end = _item_end(lines, at)
        _fence(lines, at, pane, chat)
        waiting = _waits_on(lines, at)
        if waiting:
            raise _waiting_error(lines, at, waiting, 'Hand off another item.')
        doing = _last_status(lines[at + 1:end], '- Doing:')
        if doing and not _names(doing, pane, chat) and doing != free:
            worker = _worker(doing.split(':', 1)[1].strip())
            raise invalid(f'{ref} is in progress by {worker}. Take the next item.')
        _lose(lines, at, pane, chat)
        end = _item_end(lines, at)
        _drop_doing(lines, at, end)
        lines.insert(at + 1, status)
        return lines[at]
    return _change(change)


def release(ref, pane, chat, project='', free=None):
    """Drop this tab's claim on an open item, or a claim whose tab Tether found gone (free, as in hand)."""
    number = _claim_id(ref, pane, chat)

    def change(lines):
        at = _by_id(lines, number, need_open=True)
        _fence(lines, at, pane, chat)
        end = _item_end(lines, at)
        doing = _last_status(lines[at + 1:end], '- Doing:')
        if doing is None:
            raise invalid(f'{ref} is not in progress.')
        if not _names(doing, pane, chat) and doing != free:
            worker = _worker(doing.split(':', 1)[1].strip())
            raise invalid(f'{ref} is in progress by {worker}. Only that tab can release it. Once that tab is gone, any tab can.')
        _lose(lines, at, pane, chat)
        end = _item_end(lines, at)
        _drop_doing(lines, at, end)
        return lines[at]
    return _change(change)


def mark_done(query, project='', result='', who='', pane='', chat='', ready=None):
    """Tick an open item. A result, and who did it, go in a Done line under it. pane, chat: as in add_detail.
    ready, a list, gets the items this one readied, found under the same lock, so two done calls never both claim one."""
    result, who = _one_line(result), _one_line(who)

    def change(lines):
        at = _match(lines, query, project)
        _fence(lines, at, pane, chat)
        lines[at] = lines[at].replace('[ ]', '[x]', 1)
        _drop_status(lines, at)
        lines.insert(_item_end(lines, at), _done_line(result, who))
        number = ID.search(lines[at])
        if ready is not None and number:
            ready[:] = _readied(lines, int(number[1]))
        return lines[at]
    return _change(change)


def _done_line(result, who):
    """The Done line, dated, so the work board can show the item for a week (board_items)."""
    if not who and SOURCE.search(result or ''):
        who = 'unknown'  # else the result's own (codex · pane %N) would read as the who part (B303)
    return f'  - Done: {tether_zone.stamp_exact()} · {result or "finished"}{f" ({who})" if who else ""}'


def _open_block(lines, start, end):
    """The open items in these lines, with their details."""
    out, keep = [], False
    for line in lines[start:end]:
        found = ITEM.fullmatch(line)
        if found:
            keep = found[1] == ' '
        elif not line[:1].isspace():
            keep = False
        if keep and line.strip():
            out.append(line)
    return out


def list_open(project=''):
    """What an agent sees: the inbox and its own project. Other projects stay out."""
    lines = _lines(numbered()['text'])
    parts = []
    inbox = _open_block(lines, *_section(lines, ''))
    if inbox:
        parts.append('Inbox:\n' + '\n'.join(inbox))
    if project:
        start, end = _section(lines, project)
        items = _open_block(lines, start, end) if start is not None else []
        if items:
            parts.append(f'{project}:\n' + '\n'.join(items))
    return '\n\n'.join(parts) or 'No open items.'


def brief(line):
    """An item's line for an agent: "B12 Fix login". Who added it and the checkbox stay in the file (show prints them)."""
    found = ITEM.fullmatch(line)
    if not found:
        return line.strip()
    number = ID.search(found[2])
    return f'{"B" + number[1] + " " if number else ""}{_bare(found[2]).strip()}'


def _doing_owner(text):
    return text.partition(f' · {HANDOFF}')[0]


def _worker(who):
    """Who works on an item, short: "claude · pane %5". The tmux session and the chat stay in the file."""
    who = _doing_owner(who)
    parts = [part for part in who.split(' · ') if part and not part.startswith(('tmux ', 'chat '))]
    return ' · '.join(parts) or who.strip()


def _brief_block(lines, start, end):
    """One line for each open item in these lines: its ID and title, who works on it, and how many detail lines it has."""
    priority, others = [], []
    done = _done_numbers(lines)
    for at in range(start, end):
        found = ITEM.fullmatch(lines[at])
        if not found or found[1] != ' ':
            continue
        marked, doing, more = False, '', 0
        waiting = _waits_on(lines, at, done)
        for row in lines[at + 1:min(_item_end(lines, at), end)]:
            if not row.strip() or NEEDS.fullmatch(row):
                continue
            if PRIORITY.fullmatch(row):
                marked = True
            elif STATUS.match(row):
                doing = _worker(row.split(':', 1)[1].strip()) if row.lstrip().startswith('- Doing:') else doing
            elif not row.lstrip().startswith(LOST):
                more += 1
        (priority if marked else others).append(
            f'- {brief(lines[at])}' + (' [priority]' if marked else '') + (f' [doing: {doing}]' if doing else '')
            + (f' [waits on {", ".join(waiting)}]' if waiting else '')
            + (f' [{more} detail line{"s" if more > 1 else ""}]' if more else ''))
    return priority + others


def list_brief(project=''):
    """What an agent's `list` prints: the inbox and its own project, one line for each open item. The detail lines
    were two thirds of the full list (B74), and an agent needs them for the one item it works on: show prints them."""
    lines = _lines(numbered()['text'])
    parts = []
    inbox = _brief_block(lines, *_section(lines, ''))
    if inbox:
        parts.append('Inbox:\n' + '\n'.join(inbox))
    if project:
        start, end = _section(lines, project)
        items = _brief_block(lines, start, end) if start is not None else []
        if items:
            parts.append(f'{project}:\n' + '\n'.join(items))
    if not parts:
        return 'No open items.'
    if any('detail line' in part for part in parts):
        parts.append('The detail lines of an item: show B12.')
    return '\n\n'.join(parts)


def show(query, project=''):
    """One item with all its lines, as the file has them. An ID finds a finished item too."""
    lines = _lines(numbered()['text'])
    at = _match(lines, query, project, need_open=False)
    shown = '\n'.join(line for line in lines[at:_item_end(lines, at)] if line.strip())
    if ITEM.fullmatch(lines[at])[1] == ' ' and _needs(lines[at + 1:_item_end(lines, at)]):
        waiting = _waits_on(lines, at)
        shown += f'\nWaits on {", ".join(waiting)}.' if waiting else '\nReady: every item it needs is done.'
    return shown


def next_items(project='', free=(), waiting=None):
    """Open, unclaimed items in this project's section that wait on no open item (B1458), split by priority.
    numbered(): hand needs each item's ID.
    free: Doing lines whose tab Tether found gone; their items count as unclaimed. waiting: a list that gets the
    unclaimed items that wait, like "B5 Ship it (waits on B3)"."""
    lines = _lines(numbered()['text'])
    priority, candidates = [], []
    done = _done_numbers(lines)
    for at, _ in _open_items(lines, project, include_inbox=False):
        details = lines[at + 1:_item_end(lines, at)]
        doing = _last_status(details, '- Doing:')
        blocked = _waits_on(lines, at, done)
        if (not doing or doing in free) and blocked:
            if waiting is not None:
                waiting.append(f'{brief(lines[at])} (waits on {", ".join(blocked)})')
        elif not doing or doing in free:
            item = brief(lines[at]) + (' (its last tab is gone)' if doing else '')
            target = _target(details)
            if target:
                item += f' [target: {target}]'
            (priority if any(map(PRIORITY.fullmatch, details)) else candidates).append(item)
    return priority, candidates


SUMMARY_TITLE, SUMMARY_WORKER = 100, 40  # the start text's item line: the title, then who works on it


def summary(project, limit=5):
    """Open items from the inbox and the project for an agent's start text, marked items first."""
    try:
        lines = _lines(numbered()['text'])
    except (ProjectError, OSError):
        return [], 0
    priority, others = [], []
    done = _done_numbers(lines)
    for at, text in _open_items(lines, project):
        found = ID.search(lines[at])
        item = f'{"B" + found[1] + " " if found else ""}{text.strip()}'[:SUMMARY_TITLE]
        details = lines[at + 1:_item_end(lines, at)]
        marked = any(map(PRIORITY.fullmatch, details))
        if marked:
            item += ' [priority]'
        doing = _last_status(details, '- Doing:')
        if doing:  # after the cut, so a long title never hides it
            item += f' [doing: {_worker(doing.split(":", 1)[1].strip())[:SUMMARY_WORKER]}]'
        waiting = _waits_on(lines, at, done)
        if waiting:
            item += f' [waits on {", ".join(waiting)}]'
        (priority if marked else others).append(item)
    return (priority + others)[:limit], len(priority) + len(others)


def _clean(name):
    return re.sub(r'[^\w.\- ]+', '-', name).strip(' -')[:60]


def project_name(start=None):
    """The repository's folder name, the same from a subfolder or a worktree. No group for the home folder."""
    try:
        here = Path(start or os.getcwd()).resolve()
    except OSError:
        return ''
    home = Path(paths.HOME).resolve()
    if here == home:
        return ''
    for place in (here, *here.parents):
        if place == home:
            break
        marker = place / '.git'
        if marker.is_dir():
            return _clean(place.name)
        if marker.is_file():
            try:
                found = WORKTREE.match(marker.read_text(errors='replace'))
            except OSError:
                found = None
            return _clean(Path(found[1]).name if found else place.name)
    return _clean(here.name)


PANE_REF = re.compile(r'\bpane (%[0-9]+)\b')
CHAT_REF = re.compile(r'\bchat ([0-9A-Za-z-]{4,})\b')
DOING_CHAT = re.compile(rf' · chat ({CHAT_ID})(?= · |$)')


def owner_chats(text):
    """The chat ids a Doing or Claim lost line names. A CLI chat ID can contain underscores or have fewer than four
    characters (DOING_CHAT); other text uses CHAT_REF."""
    if text.lstrip().startswith('- Doing:'):
        text = _doing_owner(text)
    elif text.lstrip().startswith(LOST):
        text = text.split(':', 1)[1]
    else:
        return CHAT_REF.findall(text)
    return DOING_CHAT.findall(text) or CHAT_REF.findall(text)


def _names(text, pane, chat):
    """True when a record of who did it ("claude · tmux $3 · pane %12 · chat 019a…") names this tab. A record with a
    chat id must name this chat; a pane id alone counts only when the record has no chat id (tmux reuses pane ids)."""
    chats = owner_chats(text)
    if text.lstrip().startswith(('- Doing:', LOST)):
        text = _doing_owner(text) if text.lstrip().startswith('- Doing:') else text.split(':', 1)[1]
    if chats:
        return bool(chat) and chat in chats
    return bool(pane) and pane in PANE_REF.findall(text)


def linked(pane, chat, limit=6):
    """The backlog items that one tab works on, finished, or added: [{id, title, state}], state 'doing', 'added'
    or 'done', in that order. It only reads: items without an ID yet are left out."""
    try:
        lines = _lines(read()['text'])
    except (ProjectError, OSError):
        return []
    found = []
    for at, line in enumerate(lines):
        item = ITEM.fullmatch(line)
        number = item and ID.search(line)
        if not number:
            continue
        details = lines[at + 1:_block_end(lines, at)]
        done = item[1] != ' '
        source = SOURCE.search(ID.sub('', line))
        doing = not done and any(re.match(r'\s+- Doing:', row) and _names(row, pane, chat) for row in details)
        finished = done and any(re.match(r'\s+- Done:', row) and _names(row, pane, chat) for row in details)
        added = bool(source) and _names(source[0], pane, chat)
        state = 'doing' if doing else 'done' if finished else 'added' if added else ''
        if state:
            found.append({'id': f'B{number[1]}', 'title': _bare(item[2]).strip()[:140], 'state': state,
                          'open': not done})
    order = {'doing': 0, 'added': 1, 'done': 2}
    found.sort(key=lambda row: (order[row['state']], not row['open']))
    return found[:limit]


# The work board shows backlog items as cards (work_backlog.py). Only Ready, Building and Done fit an item:
# open, open with a Doing line, and ticked.
BOARD_STAGES = ('ready', 'building', 'done')
DONE_AT = re.compile(rf'\s+- Done: ({tether_zone.STAMP_PATTERN})(?: · (.*))?$')
DETAILS = 20  # detail lines a card carries, at most
WEEK = 7 * 86400


def _done_time(block):
    """When the item was done, from its last Done line (as _card reads it) if _done_line dated it, or None."""
    found = None
    for line in block[1:]:
        if STATUS.match(line) and line.strip().startswith('- Done:'):
            found = DONE_AT.fullmatch(line)
    if not found:
        return None
    try:
        return tether_zone.parse(found[1])
    except ValueError:
        return None


def _block_version(block):
    """A number for one item's lines (48 bits, so a browser keeps it exact). A change to the item changes it."""
    return int(hashlib.sha256('\n'.join(block).encode('utf-8', 'surrogatepass')).hexdigest()[:12], 16)


def _card(lines, at, area, rank, now):
    """One item as a card, or None: no ID, or done with no dated Done line or more than a week ago."""
    found = ITEM.fullmatch(lines[at])
    number = ID.search(lines[at])
    if not number:
        return None
    block = lines[at:_item_end(lines, at)]
    doing = done = target = None
    details = []
    for line in block[1:]:
        if not line.strip():
            continue
        if STATUS.match(line):
            kind, _, text = line.strip()[2:].partition(': ')
            if kind == 'Doing':
                doing = text.strip()
            else:
                dated = DONE_AT.fullmatch(line)
                done = (dated[2] or '') if dated else text.strip()
            continue
        if target_match := TARGET.fullmatch(line):
            if target_match[1] and target_match[1].strip():
                target = target_match[1].strip()
            continue
        if len(details) < DETAILS:
            details.append(re.sub(r'^[-*] (\[[ xX]\] )?', '', line.strip())[:300])
    finished, done_at = found[1] != ' ', _done_time(block)
    if finished and (done_at is None or now - done_at > WEEK):
        return None
    source = SOURCE.search(ID.sub('', found[2]))
    return {'id': f'B{number[1]}', 'area': area, 'title': _bare(found[2]).strip(), 'rank': rank,
            'stage': 'done' if finished else 'building' if doing is not None else 'ready',
            'source': source[0].strip()[1:-1] if source else '', 'doing': doing, 'done': done, 'doneAt': done_at,
            'target': target, 'details': details, 'version': _block_version(block)}


def board_items(now=None):
    """The backlog's items as work board cards, in file order. Reads only: a read never writes the file."""
    global _board
    text = read()['text']
    now = time.time() if now is None else now
    key = text, now // 60  # an item done a week ago leaves the board with the next minute
    saved, cards = _board
    if saved != key:
        cards = _board_cards(text.split('\n'), now)
        _board = key, cards
    return [dict(card) for card in cards]


_board = None, ()  # the last board: ((text, minute), cards)


def _board_cards(lines, now):
    area, cards = 'Inbox', []
    for at, line in enumerate(lines):
        heading = HEADING.fullmatch(line)
        if heading:
            area = heading[1] or 'Inbox'
        elif ITEM.fullmatch(line):
            card = _card(lines, at, area, len(cards), now)
            if card:
                cards.append(card)
    return cards


def set_stage(ref, stage, version, who='Mak'):
    """Move one item from the work board: ready (reopen, or stop Doing), building (a Doing line) or done (ticked, with
    a dated Done line). version: the card's version; the item must not have changed since. Returns the new card."""
    found = ID_QUERY.fullmatch(_one_line(ref).replace('-', '')) if isinstance(ref, str) else None
    if not found:
        raise invalid('Write a backlog ID like B12.')
    if stage not in BOARD_STAGES:
        raise invalid('A backlog item moves only to Ready, Building or Done.')
    if not isinstance(version, int) or isinstance(version, bool):
        raise invalid('Reload the board and try again.')
    number, who = int(found[1]), _one_line(who) or 'Mak'
    with _locked():
        current = read()['text']
        lines = _lines(current)
        at = _by_id(lines, number, need_open=False)
        if _block_version(lines[at:_item_end(lines, at)]) != version:
            raise ProjectError(409, f'B{number} changed since you loaded it. Reload and try again.')
        doing = any(line.lstrip().startswith('- Doing:') for line in lines[at + 1:_item_end(lines, at)])
        finished = ITEM.fullmatch(lines[at])[1] != ' '
        if stage == 'ready':
            lines[at] = re.sub(r'^([-*] \[)[xX](\] )', r'\1 \2', lines[at])
            _drop_status(lines, at)
        elif stage == 'building' and (finished or not doing):
            lines[at] = re.sub(r'^([-*] \[)[xX](\] )', r'\1 \2', lines[at])
            _drop_status(lines, at)
            lines.insert(at + 1, f'  - Doing: {who}')
        elif stage == 'done' and not finished:
            lines[at] = lines[at].replace('[ ]', '[x]', 1)
            _drop_status(lines, at)
            lines.insert(_item_end(lines, at), _done_line('', who))
        text = '\n'.join(lines) + '\n'
        if text != current:
            _replace(current, with_ids(text, current), audit_before=current)
    card = next((c for c in board_items() if c['id'] == f'B{number}'), None)
    return card or {'id': f'B{number}', 'stage': stage, 'gone': True}

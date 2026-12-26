"""Disk cache for resumable Claude transcript and subagent log scans."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
import zlib

PERSIST_STEP = 256 * 1024
MAX_AGE = 14 * 24 * 60 * 60
MAX_BYTES = 256 * 1024 * 1024
PRUNE_WRITES = 200
FORMAT = 2
CHECK_BYTES = 4096
_TASK_FIELDS = {'starts', 'calls', 'stop_calls', 'shell_stops', 'notifications',
                'completion_notices', 'refs', '_offset'}
_MAIN_FIELDS = {'model', 'context', 'title', '_notifications', '_offset'}
_PARSE_FIELDS = {'model', 'tokens', 'started', 'ended', 'tools', 'prompt', 'report', 'steps_cut',
                 'tool_ids', '_results', '_assistant', '_has_prompt', 'steps', '_offset', '_check'}
_TOOL_TEXT_FIELDS = {'id', 'name', 'title', 'status'}


def encode(kind, value):
    if kind == 'tasks':
        value = dict(value, refs=list(value['refs']))
        for field in ('shell_stops', 'completion_notices'):
            value[field] = list(value[field].items())
    elif kind == 'parse':
        value = dict(value, tool_ids=list(value['tool_ids']))
    return zlib.compress(json.dumps(value, separators=(',', ':')).encode(), level=1)


def _require(condition):
    if not condition:
        raise ValueError('Invalid subagents index')


def _strings(value, length=None):
    return (isinstance(value, list) and (length is None or len(value) == length)
            and all(isinstance(item, str) for item in value))


def _text_or_none(value):
    return value is None or isinstance(value, str)


def _time(value):
    if type(value) is not float:
        return False
    try:
        datetime.fromtimestamp(value, timezone.utc)
    except (OSError, OverflowError, ValueError):
        return False
    return True


def _notifications(value):
    _require(isinstance(value, dict))
    for row in value.values():
        _require(isinstance(row, list) and len(row) == 2
                 and row[0] in ('completed', 'failed', 'killed') and _text_or_none(row[1]))
    return {key: tuple(row) for key, row in value.items()}


def _tuple_map(rows, length, decode_value):
    _require(isinstance(rows, list))
    result = {}
    for row in rows:
        _require(isinstance(row, list) and len(row) == 2 and _strings(row[0], length))
        key = tuple(row[0])
        _require(key not in result)
        result[key] = decode_value(row[1])
    return result


def _shell_stop(value):
    _require(_time(value))
    return value


def _completion(value):
    _require(isinstance(value, list) and len(value) == 3
             and value[0] in ('finished', 'failed', 'stopped') and isinstance(value[1], str)
             and (value[2] is None or _time(value[2])))
    return tuple(value)


def _parse_step(step):
    _require(isinstance(step, dict) and step.get('kind') in ('text', 'tool'))
    if step['kind'] == 'text':
        _require(step.keys() == {'kind', 'text'} and isinstance(step['text'], str))
    else:
        _require(step.keys() - {'description', 'note'} == _TOOL_TEXT_FIELDS | {'kind', 'is_error'}
                 and all(isinstance(step[field], str) for field in _TOOL_TEXT_FIELDS)
                 and type(step['is_error']) is bool
                 and all(isinstance(step.get(field, ''), str) for field in ('description', 'note')))


def decode(kind, blob):
    value = json.loads(zlib.decompress(blob))
    fields = {'tasks': _TASK_FIELDS, 'main': _MAIN_FIELDS, 'parse': _PARSE_FIELDS}.get(kind)
    _require(isinstance(value, dict) and value.keys() == fields)
    _require(type(value['_offset']) is int and value['_offset'] >= 0)
    if kind == 'main':
        # The scan takes model directly from the transcript JSON.
        _require(value['context'] is None or type(value['context']) is int)
        _require(_text_or_none(value['title']))
        value['_notifications'] = _notifications(value['_notifications'])
        return value
    if kind == 'parse':
        _require(all(_text_or_none(value[field]) for field in ('model', 'prompt', 'report')))
        _require(value['tokens'] is None or type(value['tokens']) is int)
        _require(type(value['tools']) is int and value['tools'] >= 0)
        _require(isinstance(value['_check'], str) and len(value['_check']) == 64)
        _require(all(type(value[field]) is bool for field in ('steps_cut', '_assistant', '_has_prompt')))
        _require(all(value[field] is None or type(value[field]) in (str, int, float)
                     for field in ('started', 'ended')))
        _require(_strings(value['tool_ids']))
        _require(isinstance(value['_results'], dict))
        for ended in value['_results'].values():
            _require(isinstance(ended, dict) and ended.keys() - {'note'} == {'is_error'} and type(ended['is_error']) is bool
                     and isinstance(ended.get('note', ''), str))
        _require(isinstance(value['steps'], list) and len(value['steps']) <= 400)
        for step in value['steps']:
            _parse_step(step)
        value['tool_ids'] = set(value['tool_ids'])
        return value
    _require(isinstance(value['stop_calls'], dict))
    for field in ('starts', 'calls'):
        _require(isinstance(value[field], dict))
        for row in value[field].values():
            _require(isinstance(row, dict))
            _require('kind' not in row or row['kind'] in ('shell', 'monitor'))
            _require(all(_text_or_none(row.get(key)) for key in ('command', 'description')))
            if field == 'starts':
                _require('started' in row and _strings(row.get('_call_ids')))
    _require(_strings(value['refs']))
    value['refs'] = set(value['refs'])
    value['notifications'] = _notifications(value['notifications'])
    value['shell_stops'] = _tuple_map(value['shell_stops'], 2, _shell_stop)
    value['completion_notices'] = _tuple_map(value['completion_notices'], 3, _completion)
    return value


def file_stamp(info):
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


def content_check(path, offset):
    """Hash of the first and the last CHECK_BYTES before offset. A transcript rewritten in place keeps its inode
    and can grow past the saved size, so the stamps alone cannot show that a saved offset still applies."""
    digest = sha256(str(offset).encode())
    with open(path, 'rb') as stream:
        digest.update(stream.read(min(offset, CHECK_BYTES)))
        start = max(0, offset - CHECK_BYTES)
        stream.seek(start)
        tail = stream.read(offset - start)
    if len(tail) != offset - start:
        raise ValueError('Transcript is shorter than the saved offset')
    digest.update(tail)
    return digest.digest()


class IndexStore:
    def __init__(self, path, version):
        path = Path(path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        self._db = sqlite3.connect(path, timeout=1, check_same_thread=False)
        try:
            if self._db.execute('PRAGMA user_version').fetchone()[0] != FORMAT:
                # Another format: start empty. auto_vacuum takes effect on VACUUM, so prune can shrink the file.
                self._db.execute('DROP TABLE IF EXISTS scans')
                self._db.execute('PRAGMA auto_vacuum=INCREMENTAL')
                self._db.execute('VACUUM')
                self._db.execute(f'PRAGMA user_version={FORMAT}')
            if self._db.execute('PRAGMA journal_mode=WAL').fetchone()[0] != 'wal':
                raise sqlite3.OperationalError('Could not enable WAL for subagents index')
            self._db.execute("""
                CREATE TABLE IF NOT EXISTS scans (
                    key TEXT NOT NULL PRIMARY KEY, version TEXT NOT NULL, dev INTEGER NOT NULL, ino INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL, offset INTEGER NOT NULL,
                    used REAL NOT NULL, data BLOB NOT NULL, content BLOB NOT NULL
                )
            """)
            self._version = version
            self._db_lock = threading.Lock()
            self._condition = threading.Condition()
            self._pending = {}
            self._touches = set()
            self._persisted = {}  # Only the writer uses this map.
            self._busy = True  # Include startup prune in flush().
            self._closed = False
            self._writer = threading.Thread(target=self._run, name='subagents-index', daemon=True)
            self._writer.start()
        except Exception:
            self._db.close()
            raise

    def load(self, key, stamp):
        try:
            with self._db_lock:
                row = self._db.execute(
                    'SELECT version, dev, ino, mtime_ns, size, offset, data, content FROM scans WHERE key = ?',
                    (key,)).fetchone()
            if row is None:
                return None
            version, dev, ino, mtime, size, offset, blob, content = row
            if (version != self._version or (dev, ino) != stamp[:2]
                    or any(type(item) is not int for item in (dev, ino, mtime, size, offset))
                    or not 0 <= offset <= size <= stamp[3]):
                return None
            value = decode(key.split('\0', 1)[0], blob)
            if value['_offset'] != offset or content_check(key.split('\0', 2)[2], offset) != content:
                return None
            with self._condition:
                self._touches.add(key)
                self._condition.notify()
            return (mtime, size), value
        except Exception:
            # A damaged or unavailable cache must not affect transcript reads.
            return None

    def save(self, key, path, stamp, value, reset):
        """reset: the scan started from byte 0 because the file is new, replaced or rewritten. A saved row for the old
        contents must then go even when this scan is too small to save."""
        sample = None
        if PERSIST_STEP <= value['_offset'] <= stamp[3]:
            try:
                content = content_check(path, value['_offset'])
                if file_stamp(path.stat()) == stamp:
                    sample = (stamp, value, reset, content)
            except (OSError, ValueError):
                pass
        if sample is None and not reset:
            return
        with self._condition:
            queued = self._pending.get(key)
            if sample is None:
                sample = (None, None, True, None)  # Delete the row.
            elif queued is not None and queued[2]:
                sample = (*sample[:2], True, sample[3])
            self._pending[key] = sample
            self._condition.notify()

    def flush(self, timeout=5):
        with self._condition:
            return self._condition.wait_for(lambda: not (self._busy or self._pending or self._touches), timeout)

    def close(self):
        with self._condition:
            self._closed = True
            self._condition.notify_all()
        self._writer.join()
        with self._db_lock:
            self._db.close()

    def _run(self):
        writes = 0
        self._prune()
        while True:
            with self._condition:
                self._busy = False
                self._condition.notify_all()
                self._condition.wait_for(lambda: self._closed or self._pending or self._touches)
                if self._closed:
                    return
                self._busy = True
                key = next(iter(self._pending)) if self._pending else next(iter(self._touches))
                sample = self._pending.pop(key, None)
                touch = key in self._touches
                self._touches.discard(key)
            try:
                if sample is not None and self._write(key, *sample):
                    writes += 1
                    if writes == PRUNE_WRITES:
                        self._prune()
                        writes = 0
                elif touch:
                    with self._db_lock, self._db:
                        self._db.execute('UPDATE scans SET used = ? WHERE key = ?', (time.time(), key))
            except Exception:
                # Failed writes leave the last persisted offset available for a retry.
                pass

    def _write(self, key, stamp, value, reset, content):
        if value is None:
            with self._db_lock, self._db:
                self._db.execute('DELETE FROM scans WHERE key = ?', (key,))
            self._persisted.pop(key, None)
            return False
        offset = value['_offset']
        saved = self._persisted.get(key)
        if (not reset and saved is not None and saved[:2] == stamp[:2]
                and saved[2] <= stamp[3] and offset - saved[3] < PERSIST_STEP):
            return False
        blob = encode(key.split('\0', 1)[0], value)
        with self._db_lock, self._db:
            self._db.execute('INSERT OR REPLACE INTO scans VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                             (key, self._version, *stamp, offset, time.time(), blob, content))
        self._persisted[key] = (*stamp[:2], stamp[3], offset)
        return True

    def _prune(self):
        try:
            with self._db_lock, self._db:
                self._db.execute('DELETE FROM scans WHERE version != ? OR used < ?',
                                 (self._version, time.time() - MAX_AGE))
                rows = self._db.execute('SELECT key, dev, ino, size, offset, length(data) FROM scans '
                                        'ORDER BY used, key').fetchall()
            live, removed = [], []
            for key, dev, ino, size, offset, length in rows:
                if (not isinstance(key, str) or any(type(item) is not int for item in (dev, ino, size, offset))
                        or not 0 <= offset <= size):
                    removed.append((key,))
                    continue
                try:
                    os.stat(key.split('\0', 2)[2])
                except (FileNotFoundError, NotADirectoryError, IndexError, ValueError):
                    removed.append((key,))
                    continue
                except OSError:
                    pass  # A permission error does not tell us whether the transcript exists.
                live.append((key, (dev, ino, size, offset), length))
            total = sum(length for _, _, length in live)
            persisted = {}
            for key, saved, length in live:
                if total > MAX_BYTES:
                    removed.append((key,))
                    total -= length
                else:
                    persisted[key] = saved
            with self._db_lock, self._db:
                self._db.executemany('DELETE FROM scans WHERE key = ?', removed)
            # Free the pages, then hold the file itself to MAX_BYTES: page and index overhead come on top of rows.
            while True:
                with self._db_lock:
                    self._db.execute('PRAGMA incremental_vacuum').fetchall()
                    self._db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchall()
                    pages, = self._db.execute('PRAGMA page_count').fetchone()
                    page, = self._db.execute('PRAGMA page_size').fetchone()
                    if pages * page <= MAX_BYTES:
                        break
                    row = self._db.execute('SELECT key FROM scans ORDER BY used, key LIMIT 1').fetchone()
                    if row is None:
                        break
                    with self._db:
                        self._db.execute('DELETE FROM scans WHERE key = ?', row)
                    persisted.pop(row[0], None)
            self._persisted = persisted
        except Exception:
            pass

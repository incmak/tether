"""Run Tether watches without a model. Each script prints one line per new event.

The script must persist its source cursor in $TETHER_WATCH_STATE and must not
re-print old events when restarted. Tether restarts it after a backend restart.
The two retained event logs have consecutive, absolute line numbers. The
store records the number of lines preceding each file.
"""
from collections import deque
from contextlib import ExitStack, contextmanager, suppress
from functools import partial
import codecs
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata

import audit
import file_lock
import paths
import procinfo
from op_log import sync_directory

PATH = '/mobile/api/watches'
KIND = 'watch'
AGENTS = ('claude', 'codex', 'antigravity')
SPOOL_LIMIT = 5 * 1024 * 1024
STDERR_LIMIT = 256 * 1024
TICK = 2
PARK_AFTER = 30
HOUR = 3600
RUN_BACKOFF = (5, 30, 120, 600)
SEND_BACKOFF = (10, 30, 60)
UNCONFIRMED_TRIES = 3  # sends of one alert that Tether could not confirm
TERM_GRACE = 5
WATCH_ID = re.compile(r'W[1-9][0-9]*')
OUTCOME_ID = re.compile(r'O[1-9][0-9]*')
LOG = logging.getLogger(__name__)


class Refused(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def handles(path):
    return path.split('?', 1)[0] == PATH


def clean(text, *, tab=False):
    return ''.join(ch for ch in text if (tab and ch == '\t') or
                   unicodedata.category(ch) not in CONTROL)


CONTROL = frozenset(('Cc', 'Cf', 'Cs', 'Zl', 'Zp'))


def shorten(text, size):
    return text if len(text) <= size else text[:size - 1] + '…'


def _valid_text(text, *, tab=False):
    return isinstance(text, str) and clean(text, tab=tab) == text


def _private_dir(path, *, parents=False):
    path.mkdir(mode=0o700, parents=parents, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise OSError(f'Expected an owner-only directory at {path}')


def _open_private(path, flags, mode=0o600):
    return os.open(path, flags | os.O_NOFOLLOW, mode)


def _write_json(path, value):
    fd, temp = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=True, separators=(',', ':'))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        sync_directory(path)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temp)


def _read_json(path, default):
    try:
        with open(path, encoding='utf-8', opener=_open_private) as stream:
            return json.load(stream)
    except FileNotFoundError:
        return default


def _owner(entry, tmux):
    if not entry or entry.get('agent') not in AGENTS or entry.get('sleeping'):
        raise Refused('Run this command in a live Tether agent tab.', 403)
    return {'pane': entry['id'], 'tmux': tmux, 'agent': entry['agent'], 'thread': entry.get('thread')}


def _check_add(body, cwd):
    name, cmd = body.get('name'), body.get('cmd')
    if not _valid_text(name) or not 1 <= len(name) <= 60 or not name.strip():
        raise Refused('Use a name with 1 to 60 characters and no control characters.')
    if (not isinstance(cmd, str) or not 1 <= len(cmd) <= 4000 or not cmd.strip() or '\0' in cmd
            or re.search(r'[\ud800-\udfff]', cmd)):
        raise Refused('Use a shell command with 1 to 4000 characters and no NUL characters.')
    cwd = body.get('cwd', cwd)
    if not _valid_text(cwd, tab=True) or not os.path.isabs(cwd) or not os.path.isdir(cwd):
        raise Refused('Use an absolute path to an existing directory for the working directory.')
    gap = body.get('min_gap', 60)
    if type(gap) is not int or not 10 <= gap <= 86400:
        raise Refused('Use a minimum gap of 10 to 86400 seconds.')
    return {'name': name, 'cmd': cmd, 'cwd': cwd, 'min_gap': gap}


PUBLIC = ('id', 'name', 'cmd', 'cwd', 'pane', 'tmux', 'agent', 'thread', 'enabled', 'created', 'min_gap', 'state',
          'last_event_at', 'last_wake_at', 'delivered', 'written', 'restarts', 'last_error', 'offset',
          'previous_offset', 'outcome_id')


class Store:
    def __init__(self, root=None):
        self.root = Path(root).absolute() if root is not None else (paths.CACHE / 'watches').absolute()

    def directory(self, watch_id):
        return self.root / watch_id

    @contextmanager
    def locked(self):
        _private_dir(self.root, parents=True)
        with file_lock.exclusive(self.root / '.lock', legacy=False):
            yield _read_json(self.root / 'watches.json', {'next': 1, 'watches': {}})

    def save(self, data):
        _write_json(self.root / 'watches.json', data)

    def public(self, watch):
        path = self.directory(watch['id']) / 'events.log'
        return {**{key: watch.get(key) for key in PUBLIC}, 'spool': str(path)}

    def list(self, owner=None):
        with self.locked() as data:
            return [self.public(w) for w in data['watches'].values()
                    if owner is None or _owned(w, owner)]

    def add(self, body, owner, cwd, now, *, actor=None, outcome_id=None, enabled=True, created=None):
        fields = _check_add(body, cwd)
        if outcome_id is not None and (not isinstance(outcome_id, str) or OUTCOME_ID.fullmatch(outcome_id) is None):
            raise Refused('Use an outcome ID such as O1.')
        with self.locked() as data:
            watch_id = f"W{data['next']}"
            path = self.directory(watch_id)
            _private_dir(path)
            with _open_events(path):
                pass
            _private_dir(path / 'state')
            watch = dict(fields, **owner, id=watch_id, enabled=bool(enabled), created=now,
                         state='backoff' if enabled else 'off',
                         last_event_at=None, last_wake_at=None, delivered=0, written=0, restarts=0,
                         last_error='', offset=0, previous_offset=None, size=0, generation=0,
                         outcome_id=outcome_id)
            data['next'] += 1
            data['watches'][watch_id] = watch
            if created is not None:
                created.append(watch_id)
            self.save(data)
            _audit_action('add', watch, actor)
            return self.public(watch)

    def set_outcome(self, watch_id, outcome_id, owner=None, *, expected_outcome=None):
        if not isinstance(watch_id, str) or WATCH_ID.fullmatch(watch_id) is None:
            raise Refused('Use a watch ID such as W3.')
        if outcome_id is not None and (not isinstance(outcome_id, str) or OUTCOME_ID.fullmatch(outcome_id) is None):
            raise Refused('Use an outcome ID such as O1.')
        with self.locked() as data:
            watch = data['watches'].get(watch_id)
            if watch is None:
                raise Refused('Watch not found.', 404)
            if owner is not None and not _owned(watch, owner):
                raise Refused('This watch belongs to another tab. Adopt it before linking it.', 403)
            current = watch.get('outcome_id')
            if outcome_id is not None:
                if current not in (None, outcome_id):
                    raise Refused(f'Watch {watch_id} is already linked to outcome {current}.', 409)
            elif expected_outcome is not None and current != expected_outcome:
                return self.public(watch)
            if current != outcome_id:
                watch.pop('outcome_pending', None)
            watch['outcome_id'] = outcome_id
            self.save(data)
            return self.public(watch)

    def link_outcome(self, watch_id, outcome_id, *, owner=None, adopt=False, remove_old_id=None,
                     enable=False, actor=None):
        """Atomically link (and optionally adopt/enable) a watch to an outcome while releasing any prior watches."""
        if not isinstance(watch_id, str) or WATCH_ID.fullmatch(watch_id) is None:
            raise Refused('Use a watch ID such as W3.')
        if not isinstance(outcome_id, str) or OUTCOME_ID.fullmatch(outcome_id) is None:
            raise Refused('Use an outcome ID such as O1.')
        removed_dir = None
        removed_watch = None
        with self.locked() as data:
            watch = data['watches'].get(watch_id)
            if watch is None:
                raise Refused('Watch not found.', 404)
            if not adopt and owner is not None and not _owned(watch, owner):
                raise Refused('This watch belongs to another tab. Adopt it before linking it.', 403)
            current = watch.get('outcome_id')
            if current not in (None, outcome_id):
                raise Refused(f'Watch {watch_id} is already linked to outcome {current}.', 409)
            if adopt:
                if owner is None:
                    raise Refused('Run this command in a live Tether agent tab.', 403)
                directory = self.directory(watch_id)
                _set_owner(watch, owner)
                watch['owner_generation'] = watch.get('owner_generation', 0) + 1
                if watch['state'] == 'parked':
                    watch['state'] = ('failed' if watch.get('failed') else
                                      'running' if (directory / 'proc.json').exists() else 'backoff')
            if enable and not watch['enabled']:
                watch.update(enabled=True, state='backoff', restarts=0, last_error='')
            if current != outcome_id:
                watch.pop('outcome_pending', None)
            watch['outcome_id'] = outcome_id
            for other_id, other in list(data['watches'].items()):
                if other_id == watch_id:
                    continue
                if other_id == remove_old_id and other.get('outcome_id') in (None, outcome_id):
                    removed_dir = self.directory(other_id)
                    other.update(enabled=False, state='off', generation=other['generation'] + 1)
                    removed_watch = dict(other)
                    del data['watches'][other_id]
                elif other.get('outcome_id') == outcome_id:
                    other['outcome_id'] = None
                    other.pop('outcome_pending', None)
            try:
                self.save(data)
            finally:
                if removed_dir is not None:
                    persisted = _read_json(self.root / 'watches.json', {'watches': {}})
                    if remove_old_id not in (persisted.get('watches') or {}):
                        _reap(removed_dir)
                        if removed_dir.exists():
                            shutil.rmtree(removed_dir, ignore_errors=True)
            if adopt:
                _audit_action('adopt', watch, actor)
            if removed_watch is not None:
                _audit_action('remove', removed_watch, actor)
            return self.public(watch)

    def act(self, body, action, owner, *, actor=None):
        watch_id = body.get('id')
        if not isinstance(watch_id, str) or WATCH_ID.fullmatch(watch_id) is None:
            raise Refused('Use a watch ID such as W3.')
        with self.locked() as data:
            watch = data['watches'].get(watch_id)
            if watch is None:
                raise Refused('Watch not found.', 404)
            if owner is not None and action != 'adopt' and not _owned(watch, owner):
                raise Refused('This watch belongs to another tab. Adopt it before changing or reading it.', 403)
            directory = self.directory(watch_id)
            if action == 'logs':
                count = body.get('n', 50)
                if type(count) is not int or count < 1:
                    raise Refused('Use a positive line count.')
                return _logs(directory, watch, count)
            if action in ('off', 'remove'):
                _reap(directory)
                watch.update(enabled=False, state='off', generation=watch['generation'] + 1)
            if action == 'remove':
                del data['watches'][watch_id]
                self.save(data)
                if directory.exists():
                    shutil.rmtree(directory)
                _audit_action(action, watch, actor)
                return {'id': watch_id, 'removed': True}
            if action == 'on' and (not watch['enabled'] or watch.get('failed')):
                watch.update(enabled=True, state='backoff', restarts=0, last_error='')
                for key in ('failed', 'crash_alert', 'exits', 'restart_at', 'missing_since', 'retry_at', 'send_failures',
                            'unconfirmed', 'held'):
                    watch.pop(key, None)
            if action == 'adopt':
                # Agent and thread describe the original registration.
                _set_owner(watch, owner)
                watch['owner_generation'] = watch.get('owner_generation', 0) + 1
                if watch['state'] == 'parked':
                    watch['state'] = ('failed' if watch.get('failed') else
                                      'running' if (directory / 'proc.json').exists() else 'backoff')
            self.save(data)
            _audit_action(action, watch, actor)
            return self.public(watch)


def _audit_action(action, watch, actor):
    if actor is not None:
        verb = {'add': 'Added', 'on': 'Turned on', 'off': 'Turned off', 'remove': 'Removed', 'adopt': 'Adopted'}[action]
        audit.record(f'watch.{action}', f"{verb} watch {watch['id']} ({watch['name']})",
                     actor=actor, watch_id=watch['id'], name=watch['name'])


def _owned(watch, owner):
    return (watch['pane'], watch['tmux']) == (owner['pane'], owner['tmux'])


def get(handler, store):
    try:
        handler.respond(200, {'watches': store.list()})
    except (OSError, ValueError):
        LOG.exception('Could not read watches')
        handler.respond(500, {'error': 'Could not read Tether watches.'})


def post(handler, body, actor, *, store, tmux, tmux_id, entries, cwd, now=time.time, lock=None):
    """Call only after the normal HTTP write checks and checked_actor."""
    try:
        action = body.get('action')
        if not isinstance(action, str):
            raise Refused('Choose a watch action.')
        pane = actor.get('pane')
        if pane is None:
            if action not in ('on', 'off', 'remove') or set(body) - {'action', 'id'}:
                raise Refused('The browser can only turn a watch on or off, or remove it.', 403)
            return handler.respond(200, store.act(body, action, None, actor=actor))
        if action not in ('add', 'list', 'on', 'off', 'remove', 'logs', 'adopt'):
            raise Refused('Unknown watch action.')
        entry = next((row for row in entries() if row['id'] == pane), None) if tmux else None
        if not tmux or tmux != tmux_id():
            raise Refused('Tether could not verify the tmux server. Try again.', 503)
        owner = _owner(entry, tmux)
        if action == 'add':
            if body.get('pane', 'self') != 'self':
                raise Refused('Add a watch from its owner tab.')
            return handler.respond(200, store.add(body, owner, cwd(entry) if 'cwd' not in body else None, now(),
                                                 actor=actor))
        if action == 'list':
            if type(body.get('all', False)) is not bool:
                raise Refused('Use true or false for all watches.')
            return handler.respond(200, {'watches': store.list(None if body.get('all') else owner)})
        if action == 'adopt' and lock is not None:
            with lock:
                return handler.respond(200, store.act(body, action, owner, actor=actor))
        return handler.respond(200, store.act(body, action, owner, actor=actor))
    except Refused as exc:
        handler.respond(exc.status, {'error': str(exc)})
    except (OSError, ValueError):
        LOG.exception('Could not update watches')
        handler.respond(500, {'error': 'Could not update Tether watches.'})


def _tail(path, count):
    # A watch owns at most two files of each kind. Limit memory to the file size.
    try:
        with open(path, encoding='utf-8', errors='replace', opener=_open_private) as stream:
            return deque((line.rstrip('\n') for line in stream), maxlen=min(count, 2 * SPOOL_LIMIT))
    except FileNotFoundError:
        return deque()


def _logs(directory, watch, count):
    events = _tail(directory / 'events.log', count)
    if len(events) < count:
        previous = list(_tail(directory / 'events.1.log', count - len(events)))
        previous.extend(events)
        events = previous
    stderr = _tail(directory / 'stderr.log', count)
    if len(stderr) < count:
        previous_stderr = list(_tail(directory / 'stderr.1.log', count - len(stderr)))
        previous_stderr.extend(stderr)
        stderr = previous_stderr
    return {'id': watch['id'], 'stderr': list(stderr), 'events': list(events),
            'first_line': watch['written'] - len(events) + 1}


def _open_events(directory):
    return open(directory / 'events.log', 'a+b', opener=_open_private)


def _rotate(directory, watch, save):
    """Save the rotation intent before replacing the previous generation."""
    if watch['size'] <= SPOOL_LIMIT:
        return
    if not watch.get('rotating'):
        watch['rotating'] = True
        save()
    current = directory / 'events.log'
    if current.exists():
        os.replace(current, directory / 'events.1.log')
        sync_directory(current)
    watch.update(previous_offset=watch['offset'], offset=watch['written'], size=0)
    watch.pop('rotating')
    save()


def _append(directory, watch, lines, now, save):
    """Recover any fsynced lines left between the spool append and store update. Return committed lines."""
    if watch.get('rotating'):
        _rotate(directory, watch, save)
    recovered = []
    with _open_events(directory) as stream:
        if stream.seek(0, os.SEEK_END) < watch['size']:
            raise OSError('The watch event log is shorter than its saved cursor.')
        stream.seek(watch['size'])
        extra = stream.read()
        end = extra.rfind(b'\n') + 1
        if end < len(extra):
            stream.truncate(watch['size'] + end)
        payload = ''.join(line + '\n' for line in lines).encode('utf-8')
        if extra or payload:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if not (end or payload):
            return []
        if end:
            recovered = [clean(line, tab=True) for line in extra[:end].decode('utf-8', errors='replace').splitlines()]
        watch['written'] += extra[:end].count(b'\n') + len(lines)
        watch['size'] += end + len(payload)
        watch.update(last_event_at=now, exits=[])
        save()
    _rotate(directory, watch, save)
    # Keep the path named in the wake available even immediately after rotation.
    with _open_events(directory):
        pass
    return recovered + list(lines)


def _stderr(directory, chunk):
    current = directory / 'stderr.log'
    size = current.stat().st_size if current.exists() else 0
    while chunk:
        limit = STDERR_LIMIT - size
        if limit <= 0:
            os.replace(current, directory / 'stderr.1.log')
            size, limit = 0, STDERR_LIMIT
        with open(current, 'ab', opener=_open_private) as stream:
            stream.write(chunk[:limit])
        size += min(limit, len(chunk))
        chunk = chunk[limit:]


def _proc(pid):
    try:
        fields = procinfo.stat_fields(pid)
        return int(fields[2]), str(fields[19]), fields[0]
    except (FileNotFoundError, ProcessLookupError, KeyError):
        return None


def _group_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False


def _signal_group(pgid, sig):
    with suppress(ProcessLookupError):
        os.killpg(pgid, sig)


def _members(pgid):
    """Ignore zombies. Keep the child leader unreaped until its live group is gone."""
    for pid in procinfo.pids():
        info = _proc(pid)
        if info and info[0] == pgid and info[2] != 'Z':
            return True
    return False


def _terminate(records):
    """Prove each group first, then give all proved groups the same TERM grace."""
    pending = {}
    for record in records:
        pid, pgid, start = record['pid'], record['pgid'], record['start']
        live = _proc(pid)
        if pid == pgid and pid > 1 and live and live[:2] == (pgid, start):
            _signal_group(pgid, signal.SIGTERM)
            pending[pgid] = start
    deadline = time.monotonic() + TERM_GRACE
    while pending:
        for pgid, start in list(pending.items()):
            live = _proc(pgid)
            if (live and live[:2] != (pgid, start)) or not _group_alive(pgid) or not _members(pgid):
                del pending[pgid]
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if pending:
            time.sleep(min(.05, remaining))
    for pgid, start in pending.items():
        live = _proc(pgid)
        if live is None or live[:2] == (pgid, start):
            _signal_group(pgid, signal.SIGKILL)


def _reap(*directories):
    files = [directory / 'proc.json' for directory in directories]
    _terminate(record for path in files if (record := _read_json(path, None)) is not None)
    for path in files:
        path.unlink(missing_ok=True)


def _launch(watch, directory):
    """Gate execution until the process identity is on disk."""
    env = dict(os.environ, TETHER_WATCH_ID=watch['id'], TETHER_WATCH_STATE=str(directory / 'state'))
    reader, writer = os.pipe()
    process = None
    try:
        # If the backend dies before persisting proc.json, EOF makes the child exit without running CMD.
        process = subprocess.Popen(
            [sys.executable, '-I', '-S', '-c',
             'import os, sys; fd = int(sys.argv[1]); go = os.read(fd, 1); os.close(fd); '
             'go and os.execv("/bin/bash", ["/bin/bash", "-c", sys.argv[2]])',
             str(reader), watch['cmd']], cwd=watch['cwd'], env=env, pass_fds=(reader,),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        identity = _proc(process.pid)
        if not identity or identity[0] != process.pid:
            raise OSError('Could not verify the watch process group.')
        _write_json(directory / 'proc.json', {'pid': process.pid, 'pgid': identity[0], 'start': identity[1]})
        os.write(writer, b'go\n')
    except BaseException:
        if process is not None:
            _signal_group(process.pid, signal.SIGKILL)
            process.wait()
            process.stdout.close()
            process.stderr.close()
        raise
    finally:
        os.close(reader)
        os.close(writer)
    return Child(process)


class Child:
    def __init__(self, process):
        self.process = process
        self.decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        self.line = ''
        self.stdout, self.stderr = process.stdout, process.stderr
        self.stderr_tail = b''
        self.eof = False
        for stream in (self.stdout, self.stderr):
            os.set_blocking(stream.fileno(), False)

    @staticmethod
    def _read(stream):
        # Bound work per tick so one script cannot starve other watches.
        try:
            return os.read(stream.fileno(), 256 * 1024)
        except BlockingIOError:
            return None

    def drain(self, directory):
        chunk = self._read(self.stderr)
        if chunk:
            _stderr(directory, chunk)
            self.stderr_tail = (self.stderr_tail + chunk)[-4096:]
        if self.eof or (chunk := self._read(self.stdout)) is None:
            return []
        self.eof = not chunk
        parts = self.decoder.decode(chunk, final=self.eof).split('\n')
        lines = []
        for index, part in enumerate(parts):
            self.line = (self.line + clean(part, tab=True))[:501]
            if index < len(parts) - 1 or self.eof:
                if self.line:
                    lines.append(shorten(self.line, 500))
                self.line = ''
        return lines

    def exited(self):
        info = _proc(self.process.pid)
        return not info or info[2] == 'Z'

    def close(self):
        code = self.process.wait(timeout=5)
        self.stdout.close()
        self.stderr.close()
        return code

    def error(self, code):
        tail = self.stderr_tail.decode('utf-8', errors='replace').replace('\n', ' ').replace('\r', ' ')
        return shorten(clean(tail).strip()[-200:] or f'Exit status {code}.', 200)


def _event_files(watch, directory):
    first, last = watch['delivered'] + 1, watch['written']
    offset, previous = watch['offset'], watch['previous_offset']
    files = []
    if previous is not None and first <= offset:
        files.append(f'{directory / "events.1.log"} (lines {max(first - previous, 1)}-{offset - previous})')
    if last > offset:
        files.append(f'{directory / "events.log"} (lines {max(first - offset, 1)}-{last - offset})')
    expired = max(0, (previous or 0) - first + 1)
    loss = f' {expired} earlier event(s) expired from the log.' if expired else ''
    return last - first + 1, ', '.join(files), loss


def _alert(watch):
    """What the next alert covers. A new event or a crash makes it another alert."""
    return [watch['written'], bool(watch.get('crash_alert'))]


def _set_owner(watch, owner):
    watch.update(pane=owner['pane'], tmux=owner['tmux'])
    watch.pop('missing_since', None)
    for key in ('unconfirmed', 'held'):  # the new tab got none of the old tab's alerts
        watch.pop(key, None)


def _prompt(watch, directory):
    head = f"[Tether watch {watch['id']} {json.dumps(watch['name'], ensure_ascii=False)}]"
    outcome_id = watch.get('outcome_id')
    if watch.get('crash_alert'):
        cli = paths.agent_cli('agent_watch_cli.py')
        if outcome_id:
            return (f"{head} Outcome {outcome_id} watch stopped after 5 crashes. Last error: {watch['last_error']}. "
                    f"Fix it, then run: {cli} start {watch['id']}")
        return (f"{head} stopped after 5 crashes. Last error: {watch['last_error']}. "
                f"Fix it, then run: {cli} start {watch['id']}")
    count, files, loss = _event_files(watch, directory)
    if outcome_id:
        return (f'{head} Outcome {outcome_id} broke: {count} new event(s). Read them: {files}.{loss} '
                f'Run `tether outcome show {outcome_id}` for the goal and wired access, restore the outcome, '
                f'report status with `tether outcome report {outcome_id}`, then end your turn.')
    return (f'{head} {count} new event(s). Read them: {files}.'
            f'{loss} Handle them, then end your turn.')


def antigravity_prompt(entry, text):
    """Recognize the whole Tether prompt on Antigravity, which has no injected receipts."""
    if entry.get('agent') != 'antigravity' or not text.startswith('[Tether watch '):
        return False
    watch_id = r'W[1-9][0-9]*'
    outcome_id = r'O[1-9][0-9]*'
    name = r'"(?:[^"\\\r\n]|\\["\\])+"'
    directory = re.escape(str((paths.CACHE / 'watches').absolute()))
    cli = re.escape(paths.agent_cli('agent_watch_cli.py'))
    lines = r'\(lines [1-9][0-9]*-[1-9][0-9]*\)'
    rotated = rf'{directory}/(?P=id)/events\.1\.log {lines}'
    current = rf'{directory}/(?P=id)/events\.log {lines}'
    read_files = rf'(?:{rotated}(?:, {current})?|{current})\.'
    expired = r'(?: [1-9][0-9]* earlier event\(s\) expired from the log\.)?'
    wake = (rf'\[Tether watch (?P<id>{watch_id}) {name}\] '
            rf'([1-9][0-9]* new event\(s\)\. Read them: {read_files}{expired} Handle them, then end your turn\.'
            rf'|Outcome (?P<oid>{outcome_id}) broke: [1-9][0-9]* new event\(s\)\. Read them: {read_files}{expired} '
            r'Run `tether outcome show (?P=oid)` for the goal and wired access, restore the outcome, '
            r'report status with `tether outcome report (?P=oid)`, then end your turn\.'
            rf'|(?:Outcome {outcome_id} watch )?stopped after 5 crashes\. Last error: [^\r\n]{{1,200}}\. '
            rf'Fix it, then run: {cli} start (?P=id))')
    pointer = re.escape(str((paths.CACHE / 'prompt-files').absolute()))
    return (re.fullmatch(wake, text) is not None
            or re.fullmatch(rf"\[Tether watch {watch_id}\] Read the full text in '?{pointer}/[a-f0-9]{{32}}\.txt'?",
                            text) is not None)


class Runner:
    """Own process and send state for a single store."""

    def __init__(self, store, *, entries, fresh, tmux_id, status, fresh_status, lock, submit_locked,
                 track, send_gap, clock=time.time, launch=_launch, draft=None,
                 on_event=None, on_parked_wake=None, reread=None):
        self.store = store
        self.entries, self.fresh, self.reread, self.tmux_id = entries, fresh, reread, tmux_id
        self.status = status
        self.fresh_status, self.lock, self.submit_locked = fresh_status, lock, submit_locked
        self.track, self.send_gap, self.clock, self.launch, self.draft = track, send_gap, clock, launch, draft
        self.on_event, self.on_parked_wake = on_event, on_parked_wake
        self.child = {}
        self.lease = None
        self.thread = None
        self.stopping = threading.Event()

    def claim(self):
        if self.lease is not None:
            return True
        _private_dir(self.store.root, parents=True)
        with ExitStack() as lease:
            try:
                lease.enter_context(file_lock.exclusive(self.store.root / '.runner', legacy=False, blocking=False))
            except BlockingIOError:
                return False
            with self.store.locked():
                _reap(*(item for item in self.store.root.iterdir() if WATCH_ID.fullmatch(item.name)))
            self.lease = lease.pop_all()
        return True

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, name='watches', daemon=True)
            self.thread.start()

    def _run(self):
        try:
            while not self.stopping.is_set():
                try:
                    if self.claim():
                        self.tick()
                except Exception:
                    LOG.exception('Watch tick failed')
                self.stopping.wait(TICK)
        finally:
            self._close()

    def stop(self):
        self.stopping.set()
        if self.thread is not None:
            self.thread.join()
        else:
            self._close()

    def _close(self):
        if self.lease is None:
            return
        try:
            with self.store.locked() as data:
                _reap(*(self.store.directory(watch_id) for watch_id in self.child))
                for watch_id, (child, _, _) in self.child.items():
                    try:
                        if watch := data['watches'].get(watch_id):
                            self._drain(watch, child, self.clock(), partial(self.store.save, data))
                    except (OSError, ValueError):
                        LOG.exception('Could not save final events for watch %s', watch_id)
                    finally:
                        child.close()
            self.child.clear()
        finally:
            self.lease.close()
            self.lease = None

    def tick(self):
        if self.lease is None or self.stopping.is_set():
            return
        with self.store.locked() as data:
            ids = tuple(data['watches'])
            for watch_id in self.child.keys() - data['watches'].keys():
                child, _, _ = self.child.pop(watch_id)
                child.close()
        if not ids:
            return
        # An ID read on either side of discovery prevents binding a reused pane after a tmux restart.
        tmux = self.tmux_id()
        try:
            entries = {row['id']: row for row in self.entries()} if tmux else {}
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            LOG.exception('Could not discover watch owner tabs')
            entries = {}
        if tmux != self.tmux_id():
            tmux, entries = None, {}
        for watch_id in ids:
            if self.stopping.is_set():
                break
            try:
                entry, event_notice, parked_due = self._observe(watch_id, tmux, entries)
                if event_notice and self.on_event is not None:
                    try:
                        self.on_event(*event_notice)
                    except Exception:
                        LOG.exception('Outcome event callback failed for watch %s', watch_id)
                    else:
                        self._clear_outcome_pending(watch_id, event_notice[1][-1], event_notice[4])
                if entry and self.status(entry).get('state') == 'Idle':
                    self._wake(watch_id)
                elif parked_due and self.on_parked_wake is not None:
                    self._wake_parked(watch_id)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                LOG.exception('Watch %s could not advance', watch_id)

    def _clear_outcome_pending(self, watch_id, summary, event_at):
        with self.store.locked() as data:
            watch = data['watches'].get(watch_id)
            pending = watch.get('outcome_pending') if watch else None
            if pending and pending.get('summary') == summary and pending.get('event_at') == event_at:
                watch.pop('outcome_pending', None)
                self.store.save(data)

    def _observe(self, watch_id, tmux, entries):
        with self.store.locked() as data:
            watch = data['watches'].get(watch_id)
            if watch is None:
                return None, None, False
            before = dict(watch)
            save = partial(self.store.save, data)
            now = self.clock()
            directory = self.store.directory(watch_id)
            new_lines = []
            running = self.child.get(watch_id)
            if running and running[2] != watch['generation']:
                new_lines.extend(self._drain(watch, running[0], now, save))
                running[0].close()
                self.child.pop(watch_id)
                running = None
            if not watch['enabled']:
                return None, None, False
            if running:
                child, started, _ = running
                new_lines.extend(self._drain(watch, child, now, save))
                if now - started >= HOUR and watch['restarts']:
                    watch.update(exits=[], restarts=0)
                if child.exited():
                    _reap(directory)
                    new_lines.extend(self._drain(watch, child, now, save))
                    code = child.close()
                    del self.child[watch_id]
                    self._crash(watch, now, child.error(code), ran=now - started)
            else:
                new_lines.extend(_append(directory, watch, [], now, save))
                if not watch.get('failed') and now >= watch.get('restart_at', 0):
                    try:
                        self.child[watch_id] = self.launch(watch, directory), now, watch['generation']
                    except OSError as exc:
                        self._crash(watch, now, shorten(clean(str(exc)), 200))
            present = watch['tmux'] == tmux and watch['pane'] in entries
            if present:
                watch.pop('missing_since', None)
            else:
                watch.setdefault('missing_since', now)
            parked = now - watch.get('missing_since', now) >= PARK_AFTER
            watch['state'] = ('parked' if parked else 'failed' if watch.get('failed') else
                              'running' if watch_id in self.child else 'backoff')
            event_notice = None
            if watch.get('outcome_id'):
                if new_lines:
                    watch['outcome_pending'] = {'summary': new_lines[-1], 'event_at': now, 'reconcile': False}
                elif watch.get('crash_alert') and not before.get('crash_alert'):
                    msg = f"Watch {watch['id']} stopped after 5 crashes: {watch['last_error']}"
                    watch['outcome_pending'] = {'summary': msg, 'event_at': now, 'reconcile': False}
                elif not watch.get('outcome_pending') and (watch['written'] > watch['delivered'] or watch.get('crash_alert')):
                    candidates = []
                    if watch['written'] > watch['delivered']:
                        latest = list(_tail(directory / 'events.log', 1)) or list(_tail(directory / 'events.1.log', 1))
                        if latest:
                            ev_at = watch.get('last_event_at')
                            candidates.append((ev_at or 0, 0, latest[-1], ev_at or now))
                    if watch.get('crash_alert'):
                        crash_at = (watch.get('exits') or [None])[-1]
                        msg = f"Watch {watch['id']} stopped after 5 crashes: {watch['last_error']}"
                        candidates.append((crash_at or 0, 1, msg, crash_at or now))
                    if candidates:
                        _, _, summary, event_at = max(candidates)
                        watch['outcome_pending'] = {'summary': summary, 'event_at': event_at, 'reconcile': True}
                if pending := watch.get('outcome_pending'):
                    event_notice = (self.store.public(watch), [pending['summary']], now,
                                    pending.get('reconcile', False), pending['event_at'])
            if watch != before:
                save()
            entry = entries[watch['pane']] if present and self._due(watch, now) else None
            parked_due = (not present and bool(watch.get('outcome_id')) and self._parked_due(watch, now))
            return entry, event_notice, parked_due

    def _drain(self, watch, child, now, save):
        directory = self.store.directory(watch['id'])
        lines = child.drain(directory)
        return _append(directory, watch, lines, now, save)

    @staticmethod
    def _crash(watch, now, error, *, ran=0):
        if ran >= HOUR:
            watch.update(exits=[], restarts=0)
        exits = [at for at in watch.get('exits', []) if now - at < HOUR]
        exits.append(now)
        delay = RUN_BACKOFF[min(watch['restarts'], len(RUN_BACKOFF) - 1)]
        watch.update(exits=exits, restarts=watch['restarts'] + 1, last_error=error, restart_at=now + delay)
        if len(exits) >= 5:
            watch.update(failed=True, crash_alert=True)

    @staticmethod
    def _due(watch, now):
        last = watch['last_wake_at']
        return (watch['enabled'] and watch['state'] != 'parked'
                and (watch.get('crash_alert') or watch['written'] > watch['delivered'])
                and watch.get('held') != _alert(watch)
                and (last is None or now - last >= watch['min_gap']) and now >= watch.get('retry_at', 0))

    @staticmethod
    def _parked_due(watch, now):
        last = watch['last_wake_at']
        return (watch['enabled'] and watch['state'] == 'parked'
                and (watch.get('crash_alert') or watch['written'] > watch['delivered'])
                and (last is None or now - last >= watch['min_gap']) and now >= watch.get('retry_at', 0))

    def _wake_parked(self, watch_id):
        # Serialize automatic parked wakes with manual watch adoptions and pane sends.
        if not self.lock.acquire(timeout=TICK):
            return
        try:
            with self.store.locked() as data:
                if self.stopping.is_set():
                    return
                watch = data['watches'].get(watch_id)
                now = self.clock()
                if not watch or not watch.get('outcome_id') or not self._parked_due(watch, now):
                    return
                crash_before = bool(watch.get('crash_alert'))
                snapshot = dict(self.store.public(watch), crash_alert=crash_before)
                written_before = watch['written']
                generation_before = watch['generation']
                owner_gen_before = watch.get('owner_generation', 0)
                directory = self.store.directory(watch_id)
            try:
                new_owner = self.on_parked_wake(snapshot, directory, self.lock)
            except Exception:
                LOG.exception('Could not wake parked outcome watch %s', watch_id)
                with self.store.locked() as data:
                    watch = data['watches'].get(watch_id)
                    if watch is not None:
                        retries = watch.get('send_failures', 0)
                        delay = SEND_BACKOFF[retries] if retries < len(SEND_BACKOFF) else watch['min_gap']
                        watch.update(send_failures=retries + 1, retry_at=self.clock() + delay)
                        self.store.save(data)
                return
            with self.store.locked() as data:
                watch = data['watches'].get(watch_id)
                if (watch is None or watch['generation'] != generation_before
                        or watch.get('owner_generation', 0) != owner_gen_before or watch['state'] != 'parked'):
                    return
                now = self.clock()
                if not new_owner:
                    watch['retry_at'] = now + max(watch['min_gap'], 60)
                    self.store.save(data)
                    return
                _set_owner(watch, new_owner)
                watch.update(agent=new_owner.get('agent', watch['agent']), thread=new_owner.get('thread'))
                watch['state'] = ('failed' if watch.get('failed') else
                                  'running' if (directory / 'proc.json').exists() else 'backoff')
                watch['last_wake_at'] = now
                if crash_before:
                    watch.pop('crash_alert', False)
                else:
                    watch['delivered'] = max(watch['delivered'], written_before)
                watch.pop('send_failures', None)
                watch.pop('retry_at', None)
                self.store.save(data)
        finally:
            self.lock.release()

    def _wake_due(self, data, watch_id):
        """The watch, when its alert can go now: the watch is due and its tab had no alert a moment ago."""
        watch = data['watches'].get(watch_id)
        now = self.clock()
        if self.stopping.is_set() or not watch or not self._due(watch, now):
            return None
        last = data.get('pane_wakes', {}).get(f"{watch['tmux']}/{watch['pane']}", float('-inf'))
        return watch if now - last >= self.send_gap and self.tmux_id() == watch['tmux'] else None

    def _ready_entry(self, watch, listed=None):
        """The watch's tab from a fresh read, when it is idle and can take a message. listed: the tab from an earlier
        read, so only that tab is read again. A scan of every tab under SEND_LOCK holds up every send (B1796)."""
        pane, tmux = watch['pane'], watch['tmux']
        rows = self.reread([listed], [pane]) if listed and self.reread and listed['id'] == pane else self.fresh()
        entry = next((row for row in rows if row['id'] == pane), None)
        if (not entry or entry.get('agent') not in AGENTS or not entry.get('writable')
                or entry.get('sleeping') or entry.get('ambiguous') or entry.get('pending_conversation')
                or not entry.get('transcript') or self.tmux_id() != tmux):
            return None
        return entry if self.fresh_status(entry).get('state') == 'Idle' else None

    def _refuse_draft(self, entry):
        if self.draft and self.draft(entry):
            raise Refused('The tab has a draft.')

    def _send_failed(self, watch_id, watch, exc):
        retries = watch.get('send_failures', 0)
        delay = SEND_BACKOFF[retries] if retries < len(SEND_BACKOFF) else watch['min_gap']
        reason = '' if isinstance(exc, subprocess.SubprocessError) else f': {str(exc)[:200]}'
        LOG.warning('Watch %s alert not sent to %s (failure %d, next try in %ds): %s%s', watch_id, watch['pane'],
                    retries + 1, delay, type(exc).__name__, reason)
        watch.update(send_failures=retries + 1, retry_at=self.clock() + delay)

    def _settle_unconfirmed(self, watch_id, watch, entry):
        """Check the sends that Tether could not confirm. True: do not send now, because one arrived or the tries
        are used up."""
        attempts = watch.get('unconfirmed')
        if not attempts:
            return False
        import injected_prompts  # it imports this module
        try:
            bound = {receipt.get('delivery_id') for receipt in injected_prompts.bindings(entry).values()}
        except injected_prompts.ReceiptsUnreadable as exc:
            raise Refused('Tether could not check whether the last alert arrived.') from exc
        arrived = [attempt for attempt in attempts if attempt['id'] and attempt['id'] in bound]
        if arrived:
            for attempt in arrived:
                written, crash = attempt['alert']
                if crash:
                    watch.pop('crash_alert', None)
                else:
                    watch['delivered'] = max(watch['delivered'], written)
            watch['last_wake_at'] = max(attempt['at'] for attempt in arrived)
            for key in ('unconfirmed', 'held', 'send_failures', 'retry_at'):
                watch.pop(key, None)
            return True
        same = [attempt for attempt in attempts if attempt['alert'] == _alert(watch)]
        # Without a receipt (Antigravity) nothing can show that the alert is missing, so never send it twice.
        if len(same) >= UNCONFIRMED_TRIES or any(attempt['id'] is None for attempt in same):
            watch['held'] = _alert(watch)
            LOG.warning('Watch %s alert to %s stays unconfirmed after %d tries. Tether sends no more until a new event.',
                        watch_id, watch['pane'], len(same))
            return True
        return False

    def _wake_possible(self, watch_id):
        """The tab, checked before SEND_LOCK, or None. These reads can take seconds, and every chat send waits for
        that lock."""
        with self.store.locked() as data:
            watch = self._wake_due(data, watch_id)
            if watch is None:
                return None
            watch = dict(watch)
        entry = self._ready_entry(watch)
        if entry is None:
            return None
        try:
            self._refuse_draft(entry)
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
            with self.store.locked() as data:
                current = self._wake_due(data, watch_id)
                if current and (current['pane'], current['tmux']) == (watch['pane'], watch['tmux']):
                    self._send_failed(watch_id, current, exc)
                    self.store.save(data)
            return None
        return entry

    def _wake(self, watch_id):
        listed = self._wake_possible(watch_id)
        if listed is None:
            return
        # SEND_LOCK serializes pane writes and fresh status checks across Tether.
        if not self.lock.acquire(timeout=TICK):
            return
        try:
            with self.store.locked() as data:
                # The tab can change before the lock is ours, so check everything again.
                watch = self._wake_due(data, watch_id)
                entry = watch and self._ready_entry(watch, listed)
                if not entry:
                    return
                wire = ''
                try:
                    if self._settle_unconfirmed(watch_id, watch, entry):
                        self.store.save(data)
                        return
                    self._refuse_draft(entry)
                    text = _prompt(watch, self.store.directory(watch_id))
                    with self.track(entry, text, f"[Tether watch {watch_id}]", KIND) as wire:
                        # A confirmed queue receipt means the agent already accepted this wake.
                        self.submit_locked(wire, entry, exact=True, idle_only=True)
                except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
                    if getattr(exc, 'delivery', None) == 'unknown':  # terminal_input.UnconfirmedDelivery
                        from injected_prompts import DELIVERY_LINE  # it imports this module
                        receipt = DELIVERY_LINE.search(wire)
                        attempt = dict(id=receipt and receipt[1], alert=_alert(watch), at=self.clock())
                        watch['unconfirmed'] = [*watch.get('unconfirmed', ()), attempt][-10:]
                    self._send_failed(watch_id, watch, exc)
                else:
                    sent = watch['last_wake_at'] = self.clock()
                    gaps = data.get('pane_wakes', {})
                    data['pane_wakes'] = {key: at for key, at in gaps.items() if sent - at < self.send_gap}
                    data['pane_wakes'][f"{watch['tmux']}/{watch['pane']}"] = sent
                    if not watch.pop('crash_alert', False):
                        watch['delivered'] = watch['written']
                    for key in ('unconfirmed', 'held', 'send_failures', 'retry_at'):
                        watch.pop(key, None)
                self.store.save(data)
        finally:
            self.lock.release()

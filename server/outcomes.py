"""Standing outcomes for Tether projects and stacks.

A project (session @project bundle) or stack (group project bundle) can hold one or
more standing outcomes. Each outcome defines a condition to keep true, the wired
access/tools an agent needs, and an optional linked Tether watch (watches.py) that
wakes a tab whenever the outcome breaks.

Stored atomically in paths.TETHER / 'outcomes.json' with global IDs O1, O2, ...
"""
from contextlib import contextmanager, suppress
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
import unicodedata

import audit
import file_lock
import paths
from op_log import sync_directory

PATH = '/mobile/api/outcomes'
OUTCOME_ID = re.compile(r'O[1-9][0-9]*')
PROJECT_ID = re.compile(r'[0-9a-f]{12}')
WATCH_ID = re.compile(r'W[1-9][0-9]*')
SCOPES = ('project', 'stack')
STATUSES = ('unknown', 'holding', 'checking', 'broken')
AGENTS = ('claude', 'codex', 'antigravity')
TITLE_LIMIT = 80
TEXT_LIMIT = 4000
SUMMARY_LIMIT = 300
SPAWN_COOLDOWN_MIN = 300
CONTROL = frozenset(('Cc', 'Cf', 'Cs', 'Zl', 'Zp'))


class OutcomeError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def handles(path):
    return path.split('?', 1)[0] == PATH


def clean_line(text):
    return ''.join(ch for ch in str(text or '') if unicodedata.category(ch) not in CONTROL)


def shorten(text, limit):
    text = text.strip()
    return text if len(text) <= limit else text[:limit - 1] + '…'


def _valid_single_line(text, *, limit, label):
    if not isinstance(text, str) or clean_line(text) != text:
        raise OutcomeError(f'Use plain text with no control characters for {label}.')
    trimmed = text.strip()
    if not 1 <= len(trimmed) <= limit:
        raise OutcomeError(f'Use 1 to {limit} characters for {label}.')
    return trimmed


def _valid_multiline(text, *, limit, label, required=True):
    if not isinstance(text, str) or '\0' in text or re.search(r'[\ud800-\udfff]', text):
        raise OutcomeError(f'Use valid UTF-8 text with no NUL characters for {label}.')
    for ch in text:
        if ch not in ('\n', '\t') and unicodedata.category(ch) in CONTROL:
            raise OutcomeError(f'Use plain text without terminal control characters for {label}.')
    trimmed = text.strip()
    if required and not trimmed:
        raise OutcomeError(f'Enter {label}.')
    if len(trimmed) > limit:
        raise OutcomeError(f'Use at most {limit} characters for {label}.')
    return trimmed


def _valid_cwd(value):
    if value in (None, ''):
        return ''
    if not isinstance(value, str) or clean_line(value) != value or not os.path.isabs(value) or not os.path.isdir(value):
        raise OutcomeError('Use an absolute path to an existing directory for the working directory.')
    return value


def _valid_project(value):
    if not isinstance(value, str) or not PROJECT_ID.fullmatch(value):
        raise OutcomeError('Choose a valid project or stack.')
    return value


def _valid_watch(value):
    if value in (None, ''):
        return None
    if not isinstance(value, str) or not WATCH_ID.fullmatch(value):
        raise OutcomeError('Use a watch ID such as W3.')
    return value


def _valid_scope(value):
    if value is None:
        return 'project'
    if value not in SCOPES:
        raise OutcomeError('Choose project or stack for the scope.')
    return value


def _valid_agent(value):
    if value in (None, ''):
        return ''
    if value not in AGENTS:
        raise OutcomeError('Choose claude, codex or antigravity.')
    return value


def _valid_status(value):
    if value not in STATUSES:
        raise OutcomeError('Choose unknown, holding, checking or broken.')
    return value


def _private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise OSError(f'Expected an owner directory at {path}')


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
            data = json.load(stream)
            return data if isinstance(data, dict) else default
    except FileNotFoundError:
        return default


def _sort_key(item):
    oid = item.get('id', '')
    return int(oid[1:]) if isinstance(oid, str) and OUTCOME_ID.fullmatch(oid) else 0


def _check_watch_unique(data, watch_id, *, ignore_id=None):
    if not watch_id:
        return
    for oid, row in data['outcomes'].items():
        if oid != ignore_id and isinstance(row, dict) and row.get('watch_id') == watch_id:
            raise OutcomeError(f'Watch {watch_id} is already linked to outcome {oid}.', 409)


class Store:
    def __init__(self, root=None):
        self.root = Path(root).absolute() if root is not None else paths.TETHER.absolute()
        self.path = self.root / 'outcomes.json'
        self.lock_path = self.root / '.outcomes.lock'

    @contextmanager
    def locked(self):
        _private_dir(self.root)
        with file_lock.exclusive(self.lock_path, legacy=False):
            data = _read_json(self.path, {'next': 1, 'outcomes': {}})
            if not isinstance(data.get('outcomes'), dict) or not isinstance(data.get('next'), int):
                data = {'next': 1, 'outcomes': {}}
            yield data

    def save(self, data):
        _write_json(self.path, data)

    def _read_unlocked(self):
        if not self.path.is_file():
            return {}
        data = _read_json(self.path, {'next': 1, 'outcomes': {}})
        items = data.get('outcomes')
        return items if isinstance(items, dict) else {}

    def for_project(self, project_id):
        """Read-only lookup used by projects.render() and marks(). Never creates directories."""
        if not isinstance(project_id, str) or not PROJECT_ID.fullmatch(project_id):
            return []
        try:
            items = self._read_unlocked()
        except (OSError, ValueError):
            return []
        found = [dict(row) for row in items.values() if isinstance(row, dict) and row.get('project') == project_id]
        found.sort(key=_sort_key)
        return found

    def list(self, project=None):
        if project is not None:
            _valid_project(project)
        if not self.path.is_file():
            return []
        with self.locked() as data:
            rows = [dict(row) for row in data['outcomes'].values()
                    if project is None or row.get('project') == project]
        rows.sort(key=_sort_key)
        return rows

    def get(self, outcome_id):
        if not isinstance(outcome_id, str) or not OUTCOME_ID.fullmatch(outcome_id):
            raise OutcomeError('Use an outcome ID such as O1.')
        if not self.path.is_file():
            return None
        with self.locked() as data:
            found = data['outcomes'].get(outcome_id)
            return dict(found) if found is not None else None

    def add(self, body, now=None, *, actor=None, created=None):
        now = time.time() if now is None else now
        project = _valid_project(body.get('project'))
        scope = _valid_scope(body.get('scope'))
        title = _valid_single_line(body.get('title'), limit=TITLE_LIMIT, label='the outcome title')
        goal = _valid_multiline(body.get('goal'), limit=TEXT_LIMIT, label='the standing goal', required=True)
        access = _valid_multiline(body.get('access', ''), limit=TEXT_LIMIT, label='wired access', required=False)
        watch_id = _valid_watch(body.get('watch_id'))
        cwd = _valid_cwd(body.get('cwd'))
        agent = _valid_agent(body.get('agent'))
        auto_wake = body.get('auto_wake')
        if auto_wake is None:
            auto_wake = True
        elif type(auto_wake) is not bool:
            raise OutcomeError('Use true or false for auto_wake.')
        with self.locked() as data:
            _check_watch_unique(data, watch_id)
            oid = f"O{data['next']}"
            data['next'] += 1
            record = {
                'id': oid,
                'project': project,
                'scope': scope,
                'title': title,
                'goal': goal,
                'access': access,
                'watch_id': watch_id,
                'status': 'unknown',
                'status_summary': '',
                'auto_wake': auto_wake,
                'cwd': cwd,
                'agent': agent,
                'last_check_at': None,
                'last_broken_at': None,
                'last_spawn_at': None,
                'created': now,
                'updated': now,
            }
            data['outcomes'][oid] = record
            if created is not None:
                created.append(oid)
            self.save(data)
        _audit('add', record, actor)
        return dict(record)

    def edit(self, outcome_id, body, now=None, *, actor=None):
        if not isinstance(outcome_id, str) or not OUTCOME_ID.fullmatch(outcome_id):
            raise OutcomeError('Use an outcome ID such as O1.')
        now = time.time() if now is None else now
        with self.locked() as data:
            record = data['outcomes'].get(outcome_id)
            if record is None:
                raise OutcomeError('Outcome not found.', 404)
            if 'title' in body:
                record['title'] = _valid_single_line(body['title'], limit=TITLE_LIMIT, label='the outcome title')
            if 'goal' in body:
                record['goal'] = _valid_multiline(body['goal'], limit=TEXT_LIMIT, label='the standing goal', required=True)
            if 'access' in body:
                record['access'] = _valid_multiline(body['access'], limit=TEXT_LIMIT, label='wired access', required=False)
            if 'watch_id' in body:
                wid = _valid_watch(body['watch_id'])
                _check_watch_unique(data, wid, ignore_id=outcome_id)
                record['watch_id'] = wid
            if 'cwd' in body:
                record['cwd'] = _valid_cwd(body['cwd'])
            if 'agent' in body:
                record['agent'] = _valid_agent(body['agent'])
            if 'auto_wake' in body:
                if type(body['auto_wake']) is not bool:
                    raise OutcomeError('Use true or false for auto_wake.')
                record['auto_wake'] = body['auto_wake']
            record['updated'] = now
            self.save(data)
            updated = dict(record)
        _audit('edit', updated, actor)
        return updated

    def set_watch(self, outcome_id, watch_id, now=None, *, actor=None, cwd=None, agent=None, auto_wake=None):
        if not isinstance(outcome_id, str) or not OUTCOME_ID.fullmatch(outcome_id):
            raise OutcomeError('Use an outcome ID such as O1.')
        watch_id = _valid_watch(watch_id)
        now = time.time() if now is None else now
        with self.locked() as data:
            record = data['outcomes'].get(outcome_id)
            if record is None:
                raise OutcomeError('Outcome not found.', 404)
            _check_watch_unique(data, watch_id, ignore_id=outcome_id)
            record['watch_id'] = watch_id
            if cwd:
                record['cwd'] = _valid_cwd(cwd)
            if agent:
                record['agent'] = _valid_agent(agent)
            if auto_wake is not None:
                record['auto_wake'] = bool(auto_wake)
            record['updated'] = now
            self.save(data)
            updated = dict(record)
        _audit('attach', updated, actor)
        return updated

    def report(self, outcome_id, status, summary='', now=None, *, actor=None):
        if not isinstance(outcome_id, str) or not OUTCOME_ID.fullmatch(outcome_id):
            raise OutcomeError('Use an outcome ID such as O1.')
        status = _valid_status(status)
        if not isinstance(summary, str):
            raise OutcomeError('Use text for the summary.')
        summary = shorten(clean_line(summary), SUMMARY_LIMIT)
        now = time.time() if now is None else now
        with self.locked() as data:
            record = data['outcomes'].get(outcome_id)
            if record is None:
                raise OutcomeError('Outcome not found.', 404)
            record['status'] = status
            record['status_summary'] = summary
            record['last_check_at'] = now
            if status == 'broken':
                record['last_broken_at'] = now
            record['updated'] = now
            self.save(data)
            updated = dict(record)
        _audit('report', updated, actor)
        return updated

    def revert_watch(self, outcome_id, *, expected_watch_id, watch_id, cwd=None, agent=None):
        """Revert only the watch-attachment fields written by a failed attach, preserving newer reports."""
        if not isinstance(outcome_id, str) or not OUTCOME_ID.fullmatch(outcome_id):
            return None
        with self.locked() as data:
            record = data['outcomes'].get(outcome_id)
            if record is None or record.get('watch_id') != expected_watch_id:
                return dict(record) if record is not None else None
            record['watch_id'] = watch_id
            if cwd is not None:
                record['cwd'] = cwd
            if agent is not None:
                record['agent'] = agent
            self.save(data)
            return dict(record)

    def mark_broken(self, outcome_id, summary, now=None, *, event_at=None, reconcile=False, watch_id=None):
        """Called by watches.Runner when a linked watch emits or recovers break events."""
        if not isinstance(outcome_id, str) or not OUTCOME_ID.fullmatch(outcome_id):
            return None
        now = time.time() if now is None else now
        event_time = event_at if event_at is not None else now
        text = shorten(clean_line(summary or ''), SUMMARY_LIMIT)
        with self.locked() as data:
            record = data['outcomes'].get(outcome_id)
            if record is None:
                return None
            if watch_id is not None and record.get('watch_id') != watch_id:
                return dict(record)
            last_check = record.get('last_check_at')
            if last_check is not None:
                if reconcile and last_check >= event_time:
                    return dict(record)
                if not reconcile and last_check > event_time:
                    return dict(record)
            if reconcile and record.get('status') == 'broken':
                return dict(record)
            last_broken = record.get('last_broken_at')
            if last_broken is not None and last_broken > event_time:
                return dict(record)
            record['status'] = 'broken'
            if text:
                record['status_summary'] = text
            record['last_broken_at'] = event_time
            prev_updated = record.get('updated')
            record['updated'] = max(now, prev_updated) if isinstance(prev_updated, (int, float)) else now
            self.save(data)
            return dict(record)

    def mark_spawned(self, outcome_id, now=None):
        if not isinstance(outcome_id, str) or not OUTCOME_ID.fullmatch(outcome_id):
            return None
        now = time.time() if now is None else now
        with self.locked() as data:
            record = data['outcomes'].get(outcome_id)
            if record is None:
                return None
            record['status'] = 'checking'
            record['last_spawn_at'] = now
            record['updated'] = now
            self.save(data)
            return dict(record)

    def remove(self, outcome_id, *, actor=None):
        if not isinstance(outcome_id, str) or not OUTCOME_ID.fullmatch(outcome_id):
            raise OutcomeError('Use an outcome ID such as O1.')
        with self.locked() as data:
            record = data['outcomes'].pop(outcome_id, None)
            if record is None:
                raise OutcomeError('Outcome not found.', 404)
            self.save(data)
        _audit('remove', record, actor)
        return dict(record)


def _audit(action, record, actor):
    if actor is not None:
        verb = {'add': 'Added', 'edit': 'Edited', 'attach': 'Attached watch to',
                'report': 'Reported', 'remove': 'Removed', 'start': 'Started tab for'}.get(action, action)
        audit.record(f'outcome.{action}', f"{verb} outcome {record['id']} ({record['title']})",
                     actor=actor, outcome_id=record['id'], title=record['title'], project=record['project'])


def for_project(project_id):
    return Store().for_project(project_id)


def render_section(project_id, heading='## Standing outcomes'):
    """Render active standing outcomes for a project or stack prompt. Empty string when none exist."""
    items = for_project(project_id)
    if not items:
        return ''
    lines = [f'\n{heading}',
             'Keep these standing outcomes true. Run `tether outcome show <ID>` for details, '
             '`tether outcome attach <ID>` to own a watch, and `tether outcome report <ID>` after checking.']
    for item in items:
        meta_parts = [item['status']]
        if item.get('watch_id'):
            meta_parts.append(f"watch {item['watch_id']}")
        lines.append(f"\n#### {item['id']}: {item['title']} ({', '.join(meta_parts)})")
        lines.append(item['goal'])
        if item.get('access'):
            lines.append('Wired access:\n' + item['access'])
        if item.get('status_summary'):
            lines.append(f"Last status: {item['status_summary']}")
    return '\n'.join(lines) + '\n'


def tab_prompt(outcome, *, watch=None, adopted=False, events_text=None):
    """Build the initial prompt handed to an outcome tab when started from the UI or woken from a parked watch."""
    oid = outcome['id']
    lines = [f"You are the outcome tab for standing outcome {oid}: {outcome['title']}.",
             '',
             '## Standing goal',
             outcome['goal']]
    if outcome.get('access'):
        lines += ['', '## Wired access', outcome['access']]
    if events_text:
        lines += ['', '## Triggering watch event(s)', events_text]
    lines += ['', '## What to do']
    if watch and adopted:
        lines.append(f"- Watch {watch['id']} ({watch['name']}) is already attached to this tab.")
    elif watch:
        lines.append(f"- Adopt the existing watch to this tab first: `tether outcome attach {oid}` (links watch {watch['id']}).")
    else:
        lines.append(f"- Wire the access and attach an event-only watch to this tab: `tether outcome attach {oid} --watch-cmd 'SCRIPT'`.")
    lines.append('- Verify the standing goal right now and restore anything broken.')
    lines.append(f'- Report the current state when done: `tether outcome report {oid} --status holding|broken --summary "what you checked"`.')
    return '\n'.join(lines)

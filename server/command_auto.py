"""Finished-with-proof verifier and automation event feed (spec-v3 Section 7).

Provides:
- `has_positive_verified(text)`: validates a positive `Verified:` stamp using
  Tether's canonical `stamp.py` grammar, rejecting `Verified: none`,
  `Verified: none (...)`, empty/missing stamps, and negative-only stamps.
- `finished_with_proof(...)`: enforces all spec-v3 Section 7 and Astra finding #06
  proof bindings (positive commit stamp, matching reviewer approval commit and
  repository, no open ask, no newer commit, and matching deploy line when
  deployment is required).
- Bounded private JSONL automation event log at `paths.CONFIG / 'command' / 'auto-log.jsonl'`
  (mode 0o600, `file_lock.exclusive`, max 500 lines) with HTTP GET handler at
  `/mobile/api/command/auto`.
"""
from collections import OrderedDict
from contextlib import contextmanager, suppress
from datetime import datetime
import errno
import json
import logging
import math
import os
import re
import secrets
import stat
import threading
import time
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

try:
    from . import file_lock, paths, stamp, tether_zone
except ImportError:
    import file_lock
    import paths
    import stamp
    import tether_zone


PATH = '/mobile/api/command/auto'
LOG_NAME = 'auto-log.jsonl'
LOCK_NAME = '.auto-log.lock'
MAX_LINES = 500
MAX_BYTES = 16 * 1024
DEFAULT_LIMIT = 100
MAX_AT = 253402300799  # 9999-12-31T23:59:59Z, matches server/audit.py

EVENT_KEYS = frozenset({'id', 'at', 'task', 'summary', 'rule', 'status', 'undo'})
STATUSES = ('ok', 'applied', 'seen', 'failed', 'undone', 'skipped', 'conflict')
FAILED_STATUSES = frozenset({'failed', 'undone', 'skipped', 'conflict'})

_ID = re.compile(r'[A-Za-z0-9_-]{1,64}')
_COMMIT_HASH = re.compile(r'[0-9a-f]{7,64}')
_DEPLOY_COMMIT = re.compile(r'(?<![A-Za-z0-9_/.-])([0-9a-fA-F]{7,64})(?![A-Za-z0-9_/-])(?!\.[A-Za-z0-9])')
_SHOTS_FIELD = re.compile(r'\s*·\s*Shots:.*$')
_STAMP_ITEM = re.compile(r'([a-z][a-z-]*)\(([^()\n]+)\)')
_NEGATIVE_STAMP_KINDS = frozenset({'none', 'not-checked'})
_LOGGED_PROOF_RE = re.compile(r'\(([0-9a-fA-F]{7,64})\s+in\s+([^\r\n]+?)\)(?::|\s|$)')

LOCK = threading.Lock()
LOG = logging.getLogger(__name__)

_DIR_FLAGS = (
    os.O_RDONLY
    | getattr(os, 'O_DIRECTORY', 0)
    | getattr(os, 'O_NOFOLLOW', 0)
    | getattr(os, 'O_CLOEXEC', 0)
)
_READ_FLAGS = (
    os.O_RDONLY
    | getattr(os, 'O_NONBLOCK', 0)
    | getattr(os, 'O_NOFOLLOW', 0)
    | getattr(os, 'O_CLOEXEC', 0)
)
_APPEND_FLAGS = (
    os.O_APPEND
    | os.O_CREAT
    | os.O_RDWR
    | getattr(os, 'O_NOFOLLOW', 0)
    | getattr(os, 'O_NONBLOCK', 0)
    | getattr(os, 'O_CLOEXEC', 0)
)


def _now():
    return time.time()


def _local_midnight(now, tz=None):
    """Unix seconds at the first instant of today in Tether's configured timezone."""
    if tz is None:
        tz = tether_zone.zone()
    return tether_zone.day_start(datetime.fromtimestamp(now, tz).date(), tz=tz)


def _positive_stamp(text, *, line_start=False):
    """Return True only when `text` ends with a positive Tether Verified: stamp."""
    if not isinstance(text, str):
        return False
    normalized = text.replace('\r\n', '\n').replace('\r', '\n')
    pattern = stamp.LINE if line_start else stamp.FOUND
    found = pattern.findall(normalized)
    if not found:
        return False
    value = re.sub(r'\s+', ' ', found[-1]).strip()
    if not stamp.STAMP.fullmatch(value):
        return False
    if value == 'none' or value.startswith('none ('):
        return False
    items = _STAMP_ITEM.findall(value)
    if not items:
        return False
    if any(kind == 'none' or not detail.strip() for kind, detail in items):
        return False
    return any(kind not in _NEGATIVE_STAMP_KINDS for kind, _ in items)


def has_positive_verified(text: str) -> bool:
    """Return True only when a commit message or deploy line carries a positive Verified: stamp.

    Rejects `Verified: none`, `Verified: none (...)`, `Verified: none(...)`,
    empty `Verified:`, malformed stamps, negative-only stamps, and missing stamps.
    """
    return _positive_stamp(text, line_start=False)


def _normalize_hash(value):
    if not isinstance(value, str):
        return None
    lowered = value.lower()
    return lowered if _COMMIT_HASH.fullmatch(lowered) else None


def _commits_match(left, right):
    a = _normalize_hash(left)
    b = _normalize_hash(right)
    if a is None or b is None:
        return False
    return a == b or a.startswith(b) or b.startswith(a)


def _normalize_repo(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if '/' in text:
        return os.path.normpath(text)
    return text


def _same_repo(left, right):
    a = _normalize_repo(left)
    b = _normalize_repo(right)
    return a is not None and b is not None and a == b


def _extract_deploy_commit(deploy_line):
    """Extract the deployed commit hash from a single DEPLOYED.md line.

    Strips any trailing `Verified:` stamp and `Shots:` field first so commit
    hashes mentioned inside review/test notes cannot spoof the deployed revision.
    """
    if not isinstance(deploy_line, str):
        return None
    text = deploy_line.strip()
    if not text or '\n' in text or '\r' in text:
        return None
    head = stamp.FOUND.split(text, maxsplit=1)[0]
    head = _SHOTS_FIELD.sub('', head)
    match = _DEPLOY_COMMIT.search(head)
    return match.group(1).lower() if match else None


def finished_with_proof(
    *,
    commit_hash,
    commit_message,
    repo,
    reviewer_approved,
    reviewer_commit,
    open_ask,
    deploy_required=False,
    deploy_line=None,
    newer_commit=False,
    reviewer_repo=None,
    deploy_repo=None,
):
    """Verify whether finished work has full proof (spec-v3 Section 7 & Astra finding #06).

    Returns {'eligible': bool, 'reason': str, 'checks': dict[str, bool]}.
    """
    repo_ok = _normalize_repo(repo) is not None
    commit_ok = _normalize_hash(commit_hash) is not None
    verified_ok = _positive_stamp(commit_message, line_start=True)

    reviewer_repo_ok = reviewer_repo is None or _same_repo(repo, reviewer_repo)
    reviewer_commit_ok = _commits_match(commit_hash, reviewer_commit)
    reviewer_ok = (reviewer_approved is True) and reviewer_commit_ok and reviewer_repo_ok

    ask_ok = open_ask is False
    fresh_ok = newer_commit is False

    need_deploy = deploy_required is not False
    deploy_has_stamp = isinstance(deploy_line, str) and bool(stamp.FOUND.search(deploy_line))
    deploy_stamp_ok = (not deploy_has_stamp) or has_positive_verified(deploy_line)
    deploy_repo_ok = deploy_repo is None or _same_repo(repo, deploy_repo)
    deploy_commit = _extract_deploy_commit(deploy_line) if need_deploy else None
    deploy_commit_ok = (deploy_commit is not None) and _commits_match(commit_hash, deploy_commit)
    deploy_ok = (not need_deploy) or (deploy_commit_ok and deploy_stamp_ok and deploy_repo_ok)

    checks = {
        'repo': repo_ok,
        'commit_hash': commit_ok,
        'verified_stamp': verified_ok,
        'reviewer_approved': reviewer_ok,
        'no_open_ask': ask_ok,
        'no_newer_commit': fresh_ok,
        'deploy': deploy_ok,
    }

    reasons = []
    if not repo_ok:
        reasons.append('Repository identity is missing.')
    if not commit_ok:
        reasons.append('Commit hash must be at least 7 hex characters.')
    if not verified_ok:
        msg_status = (
            stamp.message_status(commit_message.replace('\r\n', '\n').replace('\r', '\n'))
            if isinstance(commit_message, str)
            else 'missing'
        )
        if msg_status == 'none':
            reasons.append('Commit has a Verified: none stamp.')
        else:
            reasons.append('Commit message has no positive Verified: stamp.')
    if not reviewer_ok:
        if reviewer_approved is not True:
            reasons.append('Reviewer has not approved this commit.')
        elif not reviewer_repo_ok:
            reasons.append('Reviewer approval is for a different repository.')
        else:
            reasons.append('Reviewer approval commit does not match commit hash.')
    if not ask_ok:
        reasons.append('An open ask is still waiting on you.')
    if not fresh_ok:
        reasons.append('A newer commit landed after the verified commit.')
    if not deploy_ok:
        if not isinstance(deploy_line, str) or not deploy_line.strip():
            reasons.append('Required deploy line is missing.')
        elif not deploy_repo_ok:
            reasons.append('Deploy line is for a different repository.')
        elif not deploy_stamp_ok:
            reasons.append('Deploy line has a negative or invalid Verified: stamp.')
        else:
            reasons.append('Deploy line does not name the verified commit.')

    eligible = all(checks.values())
    reason = 'All proof checks passed.' if eligible else ' '.join(reasons)
    return {'eligible': eligible, 'reason': reason, 'checks': checks}


# ---- automation event log store ----

def log_path():
    return paths.CONFIG / 'command' / LOG_NAME


@contextmanager
def _locked():
    with LOCK:
        parent = paths.CONFIG
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = parent / 'command'
        if os.path.islink(directory):
            raise OSError(errno.ELOOP, 'Refusing symlink automation store directory.', str(directory))
        directory.mkdir(mode=0o700, exist_ok=True)
        dir_fd = os.open(directory, _DIR_FLAGS)
        try:
            info = os.fstat(dir_fd)
            if not stat.S_ISDIR(info.st_mode):
                raise OSError(errno.ENOTDIR, 'Automation store path is not a directory.', str(directory))
            os.fchmod(dir_fd, 0o700)
            with file_lock.exclusive(LOCK_NAME, legacy=False, dir_fd=dir_fd):
                yield directory, dir_fd
        finally:
            os.close(dir_fd)


@contextmanager
def _reading():
    """Read the store without creating folders or lock files if absent."""
    with LOCK:
        directory = paths.CONFIG / 'command'
        try:
            dir_fd = os.open(directory, _DIR_FLAGS)
        except FileNotFoundError:
            yield None
            return
        try:
            info = os.fstat(dir_fd)
            if not stat.S_ISDIR(info.st_mode):
                raise OSError(errno.ENOTDIR, 'Automation store path is not a directory.', str(directory))
            if _check_regular_or_missing(dir_fd, LOG_NAME, directory / LOG_NAME) is None:
                yield None
                return
            try:
                lock_stat = os.lstat(LOCK_NAME, dir_fd=dir_fd)
            except FileNotFoundError:
                yield dir_fd
                return
            if stat.S_ISLNK(lock_stat.st_mode):
                raise OSError(errno.ELOOP, 'Refusing symlink automation lock file.', str(directory / LOCK_NAME))
            with file_lock.exclusive(LOCK_NAME, legacy=False, dir_fd=dir_fd):
                yield dir_fd
        finally:
            os.close(dir_fd)


def _validate_undo(undo):
    if undo is None or isinstance(undo, bool):
        return undo
    if isinstance(undo, str):
        if len(undo) > 200:
            raise ValueError('Invalid undo field.')
        return undo
    if isinstance(undo, dict):
        if len(undo) > 16 or not all(isinstance(key, str) and 1 <= len(key) <= 64 for key in undo):
            raise ValueError('Invalid undo field.')
        try:
            json.dumps(undo, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError('Invalid undo field.') from exc
        return undo
    raise ValueError('Invalid undo field.')


def _normalize_event(entry, *, for_read=False):
    if not isinstance(entry, dict) or entry.keys() - EVENT_KEYS:
        raise ValueError('Unknown automation event field.')

    at = entry.get('at')
    if at is None:
        if for_read:
            raise ValueError('Missing event timestamp.')
        at = _now()
    if type(at) not in (int, float) or not math.isfinite(at) or not 0 <= at <= MAX_AT:
        raise ValueError('Invalid event timestamp.')

    event_id = entry.get('id')
    if event_id is None:
        if for_read:
            raise ValueError('Missing event id.')
        event_id = f'{int(at * 1000):016d}-{secrets.token_hex(4)}'
    elif not isinstance(event_id, str) or _ID.fullmatch(event_id) is None:
        raise ValueError('Invalid event id.')

    task = entry.get('task', '')
    if task is None:
        task = ''
    if not isinstance(task, str) or len(task) > 200:
        raise ValueError('Invalid task.')

    summary = entry.get('summary')
    if not isinstance(summary, str) or not summary.strip() or len(summary) > 500:
        raise ValueError('Invalid summary.')

    rule = entry.get('rule')
    if not isinstance(rule, str) or not rule.strip() or len(rule) > 200:
        raise ValueError('Invalid rule.')

    status = entry.get('status', 'ok')
    if status is None:
        if for_read:
            raise ValueError('Missing status.')
        status = 'ok'
    if not isinstance(status, str) or status not in STATUSES:
        raise ValueError('Invalid status.')

    undo = _validate_undo(entry.get('undo'))

    return {
        'id': event_id,
        'at': at,
        'task': task,
        'summary': summary,
        'rule': rule,
        'status': status,
        'undo': undo,
    }


def _check_regular_or_missing(dir_fd, name, target):
    try:
        info = os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        raise OSError(errno.ELOOP, 'Refusing symlink automation log file.', str(target))
    if not stat.S_ISREG(info.st_mode):
        raise OSError(errno.EINVAL, 'Automation log is not a regular file.', str(target))
    return info


def _open_regular_read(dir_fd):
    fd = os.open(LOG_NAME, _READ_FLAGS, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, 'Automation log is not a regular file.', LOG_NAME)
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, 'rb')


def _read_raw_and_parsed(dir_fd):
    """Return (raw_lines, parsed_entries, unreadable_count, physical_lines) from an existing log file."""
    raw_lines = []
    parsed = []
    unreadable = 0
    physical_lines = 0
    try:
        stream = _open_regular_read(dir_fd)
    except FileNotFoundError:
        return raw_lines, parsed, unreadable, physical_lines
    with stream:
        for raw in stream:
            physical_lines += 1
            if not raw.strip():
                continue
            raw_lines.append(raw)
            try:
                if len(raw) > MAX_BYTES:
                    raise ValueError('Automation log line is too large.')
                loaded = json.loads(raw)
                parsed.append(_normalize_event(loaded, for_read=True))
            except (ValueError, RecursionError):
                unreadable += 1
    if unreadable:
        LOG.warning('Skipped %d unreadable automation log lines in %s', unreadable, LOG_NAME)
    return raw_lines, parsed, unreadable, physical_lines


def _open_temp_in_dir(dir_fd, prefix='.auto-log-', suffix='.tmp'):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    for _ in range(32):
        temp_name = f'{prefix}{secrets.token_hex(8)}{suffix}'
        try:
            fd = os.open(temp_name, flags, 0o600, dir_fd=dir_fd)
        except FileExistsError:
            continue
        try:
            os.fchmod(fd, 0o600)
        except BaseException:
            os.close(fd)
            with suppress(OSError):
                os.unlink(temp_name, dir_fd=dir_fd)
            raise
        return temp_name, fd
    raise OSError(errno.EEXIST, 'Could not create temporary automation log file.')


def _atomic_write_lines(directory, dir_fd, lines):
    target = directory / LOG_NAME
    _check_regular_or_missing(dir_fd, LOG_NAME, target)
    tmp_name = None
    try:
        tmp_name, tmp_fd = _open_temp_in_dir(dir_fd)
        try:
            with os.fdopen(tmp_fd, 'wb') as tmp:
                tmp_fd = None
                for raw in lines:
                    tmp.write(raw if raw.endswith(b'\n') else raw + b'\n')
                tmp.flush()
                os.fsync(tmp.fileno())
        finally:
            if tmp_fd is not None:
                os.close(tmp_fd)
        _check_regular_or_missing(dir_fd, LOG_NAME, target)
        os.replace(tmp_name, LOG_NAME, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        tmp_name = None
        with suppress(OSError):
            os.fsync(dir_fd)
    finally:
        if tmp_name is not None:
            with suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)


def append(entry):
    """Validate and append one automation event dict, enforcing mode 0o600 and MAX_LINES retention."""
    normalized = _normalize_event(entry, for_read=False)
    line = (json.dumps(normalized, ensure_ascii=False, separators=(',', ':'), allow_nan=False) + '\n').encode('utf-8')
    if len(line) > MAX_BYTES:
        raise ValueError('Automation event is too large.')

    with _locked() as (directory, dir_fd):
        raw_lines, parsed, _, physical_lines = _read_raw_and_parsed(dir_fd)
        for existing in parsed:
            if existing['id'] == normalized['id']:
                return existing

        if len(raw_lines) >= MAX_LINES or physical_lines >= MAX_LINES:
            kept = raw_lines[-(MAX_LINES - 1):]
            _atomic_write_lines(directory, dir_fd, [*kept, line])
            return normalized

        _check_regular_or_missing(dir_fd, LOG_NAME, directory / LOG_NAME)
        fd = os.open(LOG_NAME, _APPEND_FLAGS, 0o600, dir_fd=dir_fd)
        created = False
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise OSError(errno.EINVAL, 'Automation log is not a regular file.', str(directory / LOG_NAME))
            created = info.st_size == 0
            os.fchmod(fd, 0o600)
            payload = line
            if info.st_size > 0 and os.pread(fd, 1, info.st_size - 1) != b'\n':
                payload = b'\n' + line
            written = os.write(fd, payload)
            if written != len(payload):
                os.ftruncate(fd, info.st_size)
                raise OSError('Short write to automation log.')
            os.fsync(fd)
        finally:
            os.close(fd)
        if created:
            with suppress(OSError):
                os.fsync(dir_fd)
        return normalized


def record(task, summary, rule, *, status='ok', undo=None, at=None, event_id=None):
    """Convenience wrapper around append() for recording a single automation event."""
    payload = {
        'task': task,
        'summary': summary,
        'rule': rule,
        'status': status,
        'undo': undo,
    }
    if at is not None:
        payload['at'] = at
    if event_id is not None:
        payload['id'] = event_id
    return append(payload)


def append_event(task, summary, rule, *, status='ok', undo=None, at=None, event_id=None):
    """Record one automation event into the bounded private auto-log store."""
    return record(task, summary, rule, status=status, undo=undo, at=at, event_id=event_id)


def read_events(*, limit=DEFAULT_LIMIT, task=None, rule=None, status=None, since=None, now=None):
    """Read recent automation events (newest first) and today's handled count."""
    if type(limit) is not int or limit <= 0:
        raise ValueError('Invalid limit.')
    limit = min(limit, MAX_LINES)
    if status is not None and status not in STATUSES:
        raise ValueError('Invalid status.')
    if since is not None and (type(since) not in (int, float) or not math.isfinite(since) or since < 0):
        raise ValueError('Invalid since timestamp.')

    moment = _now() if now is None else now
    zone_name = tether_zone.name()
    today_start = _local_midnight(moment, ZoneInfo(zone_name))

    with _reading() as dir_fd:
        _, parsed, _, _ = _read_raw_and_parsed(dir_fd) if dir_fd is not None else ([], [], 0, 0)

    today_count = sum(
        1 for item in parsed
        if item['at'] >= today_start and item['status'] not in FAILED_STATUSES
    )

    indexed = list(enumerate(parsed))
    indexed.sort(key=lambda pair: (pair[1]['at'], pair[0]), reverse=True)

    entries = []
    for _, item in indexed:
        if task is not None and item['task'] != task:
            continue
        if rule is not None and item['rule'] != rule:
            continue
        if status is not None and item['status'] != status:
            continue
        if since is not None and item['at'] < since:
            continue
        entries.append(item)
        if len(entries) >= limit:
            break

    return {
        'entries': entries,
        'today_count': today_count,
        'today_start': today_start,
        'zone': zone_name,
    }


def handles(path):
    return isinstance(path, str) and path.split('?', 1)[0] == PATH


def get(handler):
    if not handles(handler.path):
        handler.respond(404, {'error': 'Not found'})
        return
    query = parse_qs(urlsplit(handler.path).query, keep_blank_values=True)
    param = lambda name, default=None: query.get(name, [default])[0]
    try:
        limit_raw = param('limit')
        limit = DEFAULT_LIMIT if limit_raw in (None, '') else int(limit_raw)
        since_raw = param('since')
        since = None if since_raw in (None, '') else float(since_raw)
        result = read_events(
            limit=limit,
            task=param('task') or None,
            rule=param('rule') or None,
            status=param('status') or None,
            since=since,
        )
    except ValueError as exc:
        handler.respond(400, {'error': str(exc)})
    except OSError:
        handler.respond(503, {'error': 'Automation log is unavailable.'})
    else:
        handler.respond(200, result)


# ---- live finished-with-proof background observer ----

def _nonempty_str(value):
    if isinstance(value, str) and value.strip():
        return value.strip()
    return ''


def _iter_approved_commits(approved_commits):
    if approved_commits is None:
        return []
    if isinstance(approved_commits, dict):
        if 'commit' in approved_commits or 'commit_hash' in approved_commits:
            return [approved_commits]
        flattened = []
        for worker, reviewers in approved_commits.items():
            if not isinstance(reviewers, dict):
                continue
            for reviewer, info in reviewers.items():
                if not isinstance(info, dict):
                    continue
                item = dict(info)
                item.setdefault('pane', worker)
                item.setdefault('reviewer', reviewer)
                flattened.append(item)
        return flattened
    return [item for item in approved_commits if isinstance(item, dict)]


def _extract_item_repo(item):
    repo = item.get('repo')
    if isinstance(repo, str):
        norm = _normalize_repo(repo)
        if norm is not None:
            return norm
    elif isinstance(repo, dict):
        for key in ('root', 'path', 'folder', 'name'):
            value = repo.get(key)
            if isinstance(value, str):
                norm = _normalize_repo(value)
                if norm is not None:
                    return norm
    folder = item.get('folder')
    if isinstance(folder, str):
        return _normalize_repo(folder)
    return None


def _item_task_ref(item, norm_commit):
    for key in ('task', 'ref', 'pane'):
        value = _nonempty_str(item.get(key))
        if value:
            return value
    return norm_commit[:12]


def _load_deploy_lines(deployed_fn):
    if deployed_fn is None:
        return []
    try:
        raw = deployed_fn()
    except Exception as exc:
        LOG.warning('deployed_fn failed; failing closed: %s', exc)
        return []
    if raw is None:
        return []
    if isinstance(raw, str):
        return raw.splitlines()
    try:
        return [line for line in raw if isinstance(line, str)]
    except TypeError:
        return []


def _find_deploy_line(deploy_lines, norm_commit):
    fallback = None
    for line in reversed(deploy_lines):
        text = line.strip()
        if not text or '\n' in text or '\r' in text:
            continue
        extracted = _extract_deploy_commit(text)
        if extracted is None or not _commits_match(norm_commit, extracted):
            continue
        has_stamp = bool(stamp.FOUND.search(text))
        if (not has_stamp) or has_positive_verified(text):
            return text
        if fallback is None:
            fallback = text
    return fallback


def _extract_logged_proof_key(entry):
    if not isinstance(entry, dict):
        return None
    summary = entry.get('summary')
    if isinstance(summary, str):
        match = _LOGGED_PROOF_RE.search(summary)
        if match:
            commit = _normalize_hash(match.group(1))
            repo = _normalize_repo(match.group(2))
            if commit and repo:
                return (repo, commit)
        commit_match = _DEPLOY_COMMIT.search(summary)
        if commit_match:
            commit = _normalize_hash(commit_match.group(1))
            if commit:
                return (None, commit)
    task = entry.get('task')
    if isinstance(task, str):
        commit = _normalize_hash(task.strip())
        if commit:
            return (None, commit)
    return None


def _format_finished_summary(ref_or_commit, norm_repo, norm_commit, commit_message):
    short_commit = norm_commit[:12]
    subject = ''
    for line in commit_message.splitlines():
        stripped = line.strip()
        if stripped:
            subject = stripped
            break
    tag = f'({short_commit} in {norm_repo})'
    if len(tag) <= 240:
        if subject:
            prefix = f'Finished with proof {tag}: '
            return (prefix + subject)[:500].rstrip()
        return f'Finished with proof: {ref_or_commit} {tag}'[:500].rstrip()
    return f'Finished with proof: {ref_or_commit} ({short_commit})'[:500].rstrip()


class FinishedObserver:
    """Throttled background observer that detects and logs finished-with-proof commits once."""

    INTERVAL = 30.0
    MAX_SEEN = MAX_LINES

    def __init__(self, *, interval=INTERVAL, max_seen=MAX_SEEN):
        self.interval = float(interval)
        self._max_seen = max(1, int(max_seen))
        self._lock = threading.Lock()
        self._last_run = None
        self._seen = OrderedDict()
        self._loaded_from_log = False

    def reset(self):
        with self._lock:
            self._last_run = None
            self._seen.clear()
            self._loaded_from_log = False

    def _remember_locked(self, key):
        if key in self._seen:
            self._seen.move_to_end(key)
            return
        while len(self._seen) >= self._max_seen:
            self._seen.popitem(last=False)
        self._seen[key] = True

    def _is_seen_locked(self, norm_repo, norm_commit):
        if (
            (norm_repo, norm_commit) in self._seen
            or (norm_repo, norm_commit[:12]) in self._seen
            or (norm_repo, norm_commit[:7]) in self._seen
        ):
            return True
        for seen_repo, seen_commit in self._seen:
            if (seen_repo is None or seen_repo == norm_repo) and _commits_match(seen_commit, norm_commit):
                return True
        return False

    def _ensure_seeded(self):
        with self._lock:
            if self._loaded_from_log:
                return
        try:
            existing = read_events(limit=MAX_LINES, rule='finished_with_proof')
        except (OSError, ValueError) as exc:
            LOG.warning('Could not read existing automation log for finished dedup: %s', exc)
            return
        pairs = []
        for entry in reversed(existing.get('entries') or []):
            if entry.get('status') in FAILED_STATUSES:
                continue
            key = _extract_logged_proof_key(entry)
            if key is not None:
                pairs.append(key)
        with self._lock:
            for key in pairs:
                self._remember_locked(key)
            self._loaded_from_log = True

    def observe_finished(
        self,
        entries,
        approved_commits,
        *,
        git_msg_fn,
        deployed_fn,
        open_asks_fn=None,
        newer_commit_fn=None,
        now=None,
    ):
        """Inspect approved commits at most once per INTERVAL and record newly proven work."""
        moment = _now() if now is None else float(now)
        with self._lock:
            if self._last_run is not None and (moment - self._last_run) < self.interval:
                return []
            self._last_run = moment

        self._ensure_seeded()

        items = _iter_approved_commits(approved_commits)
        if not items:
            return []

        deploy_lines = None
        logged = []

        for item in items:
            raw_commit = item.get('commit') if 'commit' in item else item.get('commit_hash')
            norm_commit = _normalize_hash(raw_commit)
            norm_repo = _extract_item_repo(item)
            if norm_commit is None or norm_repo is None:
                continue

            with self._lock:
                if self._is_seen_locked(norm_repo, norm_commit):
                    continue

            try:
                commit_msg = git_msg_fn(norm_repo, norm_commit)
            except Exception as exc:
                LOG.warning('git_msg_fn failed for %s@%s: %s', norm_repo, norm_commit[:12], exc)
                continue
            if not isinstance(commit_msg, str) or not commit_msg.strip():
                continue

            if open_asks_fn is None:
                open_ask = False
            else:
                try:
                    open_ask = bool(open_asks_fn(item))
                except Exception as exc:
                    LOG.warning('open_asks_fn failed; failing closed: %s', exc)
                    open_ask = True

            if newer_commit_fn is None:
                newer_commit = False
            else:
                try:
                    newer_commit = bool(newer_commit_fn(norm_repo, norm_commit))
                except Exception as exc:
                    LOG.warning('newer_commit_fn failed; failing closed: %s', exc)
                    newer_commit = True

            deploy_required = item.get('deploy_required', False)
            deploy_line = None
            if deploy_required is not False:
                if deploy_lines is None:
                    deploy_lines = _load_deploy_lines(deployed_fn)
                deploy_line = _find_deploy_line(deploy_lines, norm_commit)

            reviewer_approved = item.get('reviewer_approved', True)
            reviewer_commit = item.get('reviewer_commit', norm_commit)
            reviewer_repo = item.get('reviewer_repo')
            deploy_repo = item.get('deploy_repo')

            proof = finished_with_proof(
                commit_hash=norm_commit,
                commit_message=commit_msg,
                repo=norm_repo,
                reviewer_approved=reviewer_approved,
                reviewer_commit=reviewer_commit,
                open_ask=open_ask,
                deploy_required=deploy_required,
                deploy_line=deploy_line,
                newer_commit=newer_commit,
                reviewer_repo=reviewer_repo,
                deploy_repo=deploy_repo,
            )
            if proof['eligible'] is not True:
                continue

            with self._lock:
                if self._is_seen_locked(norm_repo, norm_commit):
                    continue
                self._remember_locked((norm_repo, norm_commit))

            ref_or_commit = _item_task_ref(item, norm_commit)
            summary = _format_finished_summary(ref_or_commit, norm_repo, norm_commit, commit_msg)
            try:
                saved = append_event(
                    task=ref_or_commit[:200],
                    summary=summary,
                    rule='finished_with_proof',
                    status='seen',
                )
            except (OSError, ValueError) as exc:
                LOG.warning('Could not record finished_with_proof event: %s', exc)
                with self._lock:
                    self._seen.pop((norm_repo, norm_commit), None)
                continue
            logged.append(saved)

        return logged

    observe = observe_finished


OBSERVER = FinishedObserver()


def observe_finished(
    entries,
    approved_commits,
    *,
    git_msg_fn,
    deployed_fn,
    open_asks_fn=None,
    newer_commit_fn=None,
    now=None,
):
    """Run the module-level FinishedObserver against approved commits."""
    return OBSERVER.observe_finished(
        entries,
        approved_commits,
        git_msg_fn=git_msg_fn,
        deployed_fn=deployed_fn,
        open_asks_fn=open_asks_fn,
        newer_commit_fn=newer_commit_fn,
        now=now,
    )

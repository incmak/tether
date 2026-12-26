"""Server-persisted Factory Goal Bays and task-to-goal overrides (spec-v3 Sections 4 & 6).

Stores user-owned bay renames, task-to-bay moves, and custom goal bays in
`paths.CONFIG / 'command' / 'groups.json'` (directory mode 0o700, file mode 0o600),
synchronized with `file_lock.exclusive` and updated atomically via
`NamedTemporaryFile` + `os.replace` without ever following symlinks.
"""
import contextlib
import errno
import json
import logging
import os
import re
import secrets
import stat
from tempfile import NamedTemporaryFile
import threading
import time
import unicodedata

try:
    from . import damaged_file, factory_labels, file_lock, paths
except ImportError:
    import damaged_file
    import factory_labels
    import file_lock
    import paths


PATH = '/mobile/api/factory/goals'
MAX_NAME = 48
MAX_SUMMARY = 120
MAX_SOURCE = 32
MAX_OVERRIDES = 500
MAX_ID = 128
MAX_PROJECT = 64
MAX_BODY = 256 * 1024
MAX_FILE_BYTES = 1024 * 1024

ACTIONS = (
    'rename', 'reset_rename', 'move', 'remove_move', 'create_bay', 'delete_bay',
    'suggest_labels', 'apply_ai_labels', 'clear_ai_labels',
)
STATE_KEYS = frozenset({'version', 'renames', 'moves', 'custom_bays', 'ai_labels', 'updated_at'})
_LEGACY_STATE_KEYS = frozenset({'version', 'renames', 'moves', 'custom_bays', 'updated_at'})
CUSTOM_BAY_KEYS = frozenset({'name', 'project'})
AI_LABEL_KEYS = frozenset({'name', 'summary', 'source', 'updated_at'})
_ACTION_KEYS = {
    'rename': frozenset({'action', 'bay_id', 'name', 'version'}),
    'reset_rename': frozenset({'action', 'bay_id', 'version'}),
    'move': frozenset({'action', 'task_id', 'bay_id', 'version'}),
    'remove_move': frozenset({'action', 'task_id', 'version'}),
    'create_bay': frozenset({'action', 'name', 'project', 'version'}),
    'delete_bay': frozenset({'action', 'bay_id', 'version'}),
    'suggest_labels': frozenset({'action', 'bays', 'agent', 'version'}),
    'apply_ai_labels': frozenset({'action', 'labels', 'clear_bay_ids', 'version'}),
    'clear_ai_labels': frozenset({'action', 'bay_ids', 'version'}),
}

BAY_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9:._-]{0,127}')
TASK_ID = re.compile(r'%[0-9]{1,19}|[A-Za-z0-9][A-Za-z0-9:._-]{0,127}')
PROJECT_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')
SOURCE_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,31}')

STORE_DIR_NAME = 'command'
STORE_FILE_NAME = 'groups.json'
LOCK_NAME = '.groups.lock'
TEMP_PREFIX = '.groups-'
TEMP_SUFFIX = '.tmp'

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

_LOCK = threading.Lock()
LOG = logging.getLogger(__name__)


class GoalError(ValueError):
    """Invalid request or capacity error for Factory goals."""

    status = 400

    def __init__(self, message, status=None, **extra):
        super().__init__(message)
        if status is not None:
            self.status = status
        self.extra = extra


class GoalConflict(GoalError):
    """Optimistic concurrency version mismatch (HTTP 409)."""

    status = 409

    def __init__(self, message='Goal bays changed elsewhere. Refresh and try again.', *,
                 expected=None, current=None, state=None):
        extra = {}
        if expected is not None:
            extra['expected_version'] = expected
        if current is not None:
            extra['current_version'] = current
        if state is not None:
            extra['state'] = state
        super().__init__(message, status=409, **extra)
        self.expected = expected
        self.current = current
        self.state = state


def handles(path):
    """Return True if the request path targets the Factory goals endpoint."""
    return isinstance(path, str) and path.split('?', 1)[0] == PATH


def store_path():
    """Return the path to `paths.CONFIG / 'command' / 'groups.json'`."""
    return paths.CONFIG / STORE_DIR_NAME / STORE_FILE_NAME


def _now():
    return time.time_ns() // 1_000_000


def _empty_state():
    return {
        'version': 0,
        'renames': {},
        'moves': {},
        'custom_bays': {},
        'ai_labels': {},
        'updated_at': 0,
    }


def _copy_state(state):
    return {
        'version': state['version'],
        'renames': dict(state['renames']),
        'moves': dict(state['moves']),
        'custom_bays': {bay_id: dict(meta) for bay_id, meta in state['custom_bays'].items()},
        'ai_labels': {bay_id: dict(meta) for bay_id, meta in state['ai_labels'].items()},
        'updated_at': state['updated_at'],
    }


def _has_control_chars(text):
    return any(ord(ch) < 32 or 0x7F <= ord(ch) <= 0x9F for ch in text)


def _clean_bay_id(value):
    if not isinstance(value, str) or len(value) > MAX_ID or not BAY_ID.fullmatch(value):
        raise GoalError('Invalid bay_id.')
    return value


def _clean_task_id(value):
    if not isinstance(value, str) or len(value) > MAX_ID or not TASK_ID.fullmatch(value):
        raise GoalError('Invalid task_id.')
    return value


def _clean_name(value):
    if not isinstance(value, str) or len(value) > MAX_NAME * 4 or _has_control_chars(value):
        raise GoalError(f'Name must be 1 to {MAX_NAME} printable characters.')
    cleaned = ' '.join(value.split())
    if not 1 <= len(cleaned) <= MAX_NAME:
        raise GoalError(f'Name must be 1 to {MAX_NAME} printable characters.')
    return cleaned


def _clean_project(value):
    if not isinstance(value, str) or len(value) > MAX_PROJECT or not PROJECT_ID.fullmatch(value):
        raise GoalError('Invalid project.')
    return value


def _clean_version(value):
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise GoalError('Version must be a non-negative integer.')
    return value


def _clean_summary(value):
    if not isinstance(value, str) or len(value) > MAX_SUMMARY * 4 or _has_control_chars(value):
        raise GoalError(f'Summary must be 1 to {MAX_SUMMARY} printable characters.')
    cleaned = ' '.join(value.split())
    if not 1 <= len(cleaned) <= MAX_SUMMARY:
        raise GoalError(f'Summary must be 1 to {MAX_SUMMARY} printable characters.')
    return cleaned


def _clean_source(value):
    if not isinstance(value, str) or len(value) > MAX_SOURCE or not SOURCE_ID.fullmatch(value):
        raise GoalError('Invalid AI label source.')
    return value


def _sanitize_ai_text(value, max_len, field_name):
    if not isinstance(value, str):
        raise GoalError(f'AI label {field_name} must be a non-empty string.')
    text = factory_labels._ANSI_RE.sub(' ', value[:max(max_len * 16, 4096)])
    chars = []
    for ch in text:
        cat = unicodedata.category(ch)
        if cat in ('Cf', 'Co', 'Cs'):
            continue
        if cat in ('Cc', 'Zl', 'Zp') or ord(ch) < 32 or 0x7F <= ord(ch) <= 0x9F:
            chars.append(' ')
        else:
            chars.append(ch)
    cleaned = ' '.join(''.join(chars).split())[:max_len].rstrip()
    if not cleaned:
        raise GoalError(f'AI label {field_name} must be 1 to {max_len} printable characters.')
    return cleaned


def _sanitize_ai_label(entry):
    if not isinstance(entry, dict):
        raise GoalError('Invalid AI label entry.')
    extra = entry.keys() - AI_LABEL_KEYS
    if extra:
        raise GoalError(f'Unknown AI label field: {sorted(extra)[0]}.')
    name = _sanitize_ai_text(entry.get('name'), MAX_NAME, 'name')
    summary = _sanitize_ai_text(entry.get('summary'), MAX_SUMMARY, 'summary')
    raw_source = entry.get('source', 'rules')
    if isinstance(raw_source, str):
        raw_source = raw_source.strip()
    source = _clean_source(raw_source)
    raw_ts = entry.get('updated_at')
    if raw_ts is None:
        updated_at = None
    elif type(raw_ts) is int and raw_ts >= 0:
        updated_at = raw_ts if raw_ts > 0 else None
    else:
        raise GoalError('Invalid AI label updated_at.')
    return {
        'name': name,
        'summary': summary,
        'source': source,
        'updated_at': updated_at,
    }


def _clean_bay_id_list(value, field_name='bay_ids'):
    if value is None:
        return None
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise GoalError(f'{field_name} must be a list of bay IDs.')
    if len(value) > MAX_OVERRIDES:
        raise GoalError(f'At most {MAX_OVERRIDES} bay IDs are allowed.')
    cleaned = []
    seen = set()
    for item in value:
        bay_id = _clean_bay_id(item)
        if bay_id not in seen:
            seen.add(bay_id)
            cleaned.append(bay_id)
    return cleaned


def _validate_loaded_state(data):
    if not isinstance(data, dict):
        raise ValueError('Invalid goals schema keys.')
    keys = set(data.keys())
    if keys != STATE_KEYS and keys != _LEGACY_STATE_KEYS:
        raise ValueError('Invalid goals schema keys.')
    version = data['version']
    updated_at = data['updated_at']
    if type(version) is not int or version < 0:
        raise ValueError('Invalid version.')
    if type(updated_at) is not int or updated_at < 0:
        raise ValueError('Invalid updated_at.')

    raw_renames = data['renames']
    raw_moves = data['moves']
    raw_custom = data['custom_bays']
    raw_ai_labels = data.get('ai_labels', {})
    if not (isinstance(raw_renames, dict) and isinstance(raw_moves, dict)
            and isinstance(raw_custom, dict) and isinstance(raw_ai_labels, dict)):
        raise ValueError('Invalid goals maps.')
    if (len(raw_renames) > MAX_OVERRIDES or len(raw_moves) > MAX_OVERRIDES
            or len(raw_custom) > MAX_OVERRIDES or len(raw_ai_labels) > MAX_OVERRIDES):
        raise ValueError('Goals store exceeds maximum overrides.')

    renames = {}
    for bay_id, name in raw_renames.items():
        renames[_clean_bay_id(bay_id)] = _clean_name(name)

    moves = {}
    for task_id, bay_id in raw_moves.items():
        moves[_clean_task_id(task_id)] = _clean_bay_id(bay_id)

    custom_bays = {}
    for bay_id, meta in raw_custom.items():
        clean_id = _clean_bay_id(bay_id)
        if not isinstance(meta, dict) or set(meta.keys()) != CUSTOM_BAY_KEYS:
            raise ValueError('Invalid custom bay entry.')
        custom_bays[clean_id] = {
            'name': _clean_name(meta['name']),
            'project': _clean_project(meta['project']),
        }

    ai_labels = {}
    for bay_id, meta in raw_ai_labels.items():
        clean_id = _clean_bay_id(bay_id)
        if not isinstance(meta, dict) or set(meta.keys()) != AI_LABEL_KEYS:
            raise ValueError('Invalid ai_label entry.')
        label_ts = meta['updated_at']
        if type(label_ts) is not int or label_ts < 0:
            raise ValueError('Invalid ai_label updated_at.')
        ai_labels[clean_id] = {
            'name': _clean_name(meta['name']),
            'summary': _clean_summary(meta['summary']),
            'source': _clean_source(meta['source']),
            'updated_at': label_ts,
        }

    return {
        'version': version,
        'renames': renames,
        'moves': moves,
        'custom_bays': custom_bays,
        'ai_labels': ai_labels,
        'updated_at': updated_at,
    }


def _damaged(for_write, why):
    """The empty state for a damaged store. A writer replaces the file next, so it first keeps a copy."""
    LOG.warning('Corrupt Factory goals store; falling back to empty default: %s', why)
    if for_write is not None:
        damaged_file.keep(for_write / STORE_FILE_NAME, why)
    return _empty_state()


def _read_state_from_dir(dir_fd, *, for_write=None):
    """Read and validate `groups.json` inside `dir_fd` without following symlinks.

    for_write: the store directory, when the caller will replace the file. An unreadable file then raises.
    """
    try:
        fd = os.open(STORE_FILE_NAME, _READ_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        return _empty_state()
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            LOG.warning('Refusing to follow symlink for Factory goals store.')
            if for_write is not None:
                raise
            return _empty_state()
        if for_write is not None:
            raise
        LOG.warning('Could not open Factory goals store: %s', exc)
        return _empty_state()

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            LOG.warning('Factory goals store is not a regular file.')
            if for_write is not None:
                raise OSError(errno.EINVAL, 'Store path is not a regular file.', STORE_FILE_NAME)
            return _empty_state()
        if info.st_size > MAX_FILE_BYTES:
            return _damaged(for_write, f'{info.st_size} bytes exceed the size limit')
        with os.fdopen(fd, 'rb') as stream:
            fd = None
            raw = stream.read(MAX_FILE_BYTES + 1)
    finally:
        if fd is not None:
            os.close(fd)

    if len(raw) > MAX_FILE_BYTES:
        return _damaged(for_write, 'it exceeds the size limit')
    try:
        parsed = json.loads(raw.decode('utf-8'))
        return _validate_loaded_state(parsed)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        return _damaged(for_write, exc)


def _write_state_atomic(directory, dir_fd, state):
    """Write `state` atomically to `groups.json` with mode 0o600, refusing symlinks."""
    target = directory / STORE_FILE_NAME
    try:
        info = os.lstat(STORE_FILE_NAME, dir_fd=dir_fd)
    except FileNotFoundError:
        info = None
    if info is not None:
        if stat.S_ISLNK(info.st_mode):
            raise OSError(errno.ELOOP, 'Refusing to overwrite symlink store file.', str(target))
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, 'Store path is not a regular file.', str(target))

    payload = (json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + '\n').encode('utf-8')
    temp_name = None
    try:
        with NamedTemporaryFile(mode='wb', dir=directory, prefix=TEMP_PREFIX, suffix=TEMP_SUFFIX,
                                delete=False) as tmp:
            temp_name = tmp.name
            os.fchmod(tmp.fileno(), 0o600)
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
        if os.path.islink(target):
            raise OSError(errno.ELOOP, 'Refusing to overwrite symlink store file.', str(target))
        os.replace(temp_name, target)
        temp_name = None
        with contextlib.suppress(OSError):
            os.fsync(dir_fd)
    finally:
        if temp_name is not None:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temp_name)


@contextlib.contextmanager
def _locked_write():
    """Create/tighten store directory (0o700) without following symlinks and take the exclusive file lock."""
    with _LOCK:
        parent = paths.CONFIG
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = parent / STORE_DIR_NAME
        if os.path.islink(directory):
            raise OSError(errno.ELOOP, 'Refusing symlink store directory.', str(directory))
        directory.mkdir(mode=0o700, exist_ok=True)
        dir_fd = os.open(directory, _DIR_FLAGS)
        try:
            info = os.fstat(dir_fd)
            if not stat.S_ISDIR(info.st_mode):
                raise OSError(errno.ENOTDIR, 'Store path is not a directory.', str(directory))
            if stat.S_IMODE(info.st_mode) != 0o700:
                os.fchmod(dir_fd, 0o700)
            with file_lock.exclusive(LOCK_NAME, legacy=False, dir_fd=dir_fd):
                yield directory, dir_fd
        finally:
            os.close(dir_fd)


@contextlib.contextmanager
def _locked_read():
    """Hold the store for readers without creating directories or lock files or following symlinks."""
    with _LOCK:
        directory = paths.CONFIG / STORE_DIR_NAME
        try:
            dir_fd = os.open(directory, _DIR_FLAGS)
        except FileNotFoundError:
            yield None
            return
        except OSError as exc:
            LOG.warning('Could not open Factory goals store directory: %s', exc)
            yield None
            return
        try:
            try:
                lock_stat = os.lstat(LOCK_NAME, dir_fd=dir_fd)
            except FileNotFoundError:
                yield dir_fd
                return
            if stat.S_ISLNK(lock_stat.st_mode):
                LOG.warning('Refusing symlink lock file in Factory goals store.')
                yield None
                return
            with file_lock.exclusive(LOCK_NAME, legacy=False, dir_fd=dir_fd):
                yield dir_fd
        finally:
            os.close(dir_fd)


def _check_version(state, expected):
    if expected is not None and state['version'] != expected:
        raise GoalConflict(
            f'Goal bays version mismatch: expected {expected}, current is {state["version"]}.',
            expected=expected,
            current=state['version'],
            state=_copy_state(state),
        )


def _commit(directory, dir_fd, state):
    state['version'] += 1
    state['updated_at'] = _now()
    _write_state_atomic(directory, dir_fd, state)


def load_state():
    """Load persisted goal bays state, returning an empty default on missing or corrupt files."""
    try:
        with _locked_read() as dir_fd:
            if dir_fd is None:
                return _empty_state()
            return _read_state_from_dir(dir_fd)
    except OSError as exc:
        LOG.warning('Could not read Factory goals store: %s', exc)
        return _empty_state()


def rename_bay(bay_id, name, version=None):
    """Persist a custom display name for `bay_id`. Returns `{'state', 'undo'}`."""
    bay_id = _clean_bay_id(bay_id)
    clean_name = _clean_name(name)
    expected = _clean_version(version)
    with _locked_write() as (directory, dir_fd):
        state = _read_state_from_dir(dir_fd, for_write=directory)
        _check_version(state, expected)
        previous = state['renames'].get(bay_id)
        if previous == clean_name:
            return {'state': _copy_state(state), 'undo': None}
        if bay_id not in state['renames'] and len(state['renames']) >= MAX_OVERRIDES:
            raise GoalError(f'At most {MAX_OVERRIDES} bay renames are allowed.')
        state['renames'][bay_id] = clean_name
        _commit(directory, dir_fd, state)
        if previous is None:
            undo = {'action': 'reset_rename', 'bay_id': bay_id}
        else:
            undo = {'action': 'rename', 'bay_id': bay_id, 'name': previous}
        return {'state': _copy_state(state), 'undo': undo}


def reset_rename(bay_id, version=None):
    """Remove a custom display name override for `bay_id`. Returns `{'state', 'undo'}`."""
    bay_id = _clean_bay_id(bay_id)
    expected = _clean_version(version)
    with _locked_write() as (directory, dir_fd):
        state = _read_state_from_dir(dir_fd, for_write=directory)
        _check_version(state, expected)
        previous = state['renames'].pop(bay_id, None)
        if previous is None:
            return {'state': _copy_state(state), 'undo': None}
        _commit(directory, dir_fd, state)
        return {
            'state': _copy_state(state),
            'undo': {'action': 'rename', 'bay_id': bay_id, 'name': previous},
        }


def move_task(task_id, bay_id, version=None):
    """Override the goal bay assignment for `task_id`. Returns `{'state', 'undo'}`."""
    task_id = _clean_task_id(task_id)
    bay_id = _clean_bay_id(bay_id)
    expected = _clean_version(version)
    with _locked_write() as (directory, dir_fd):
        state = _read_state_from_dir(dir_fd, for_write=directory)
        _check_version(state, expected)
        previous = state['moves'].get(task_id)
        if previous == bay_id:
            return {'state': _copy_state(state), 'undo': None}
        if task_id not in state['moves'] and len(state['moves']) >= MAX_OVERRIDES:
            raise GoalError(f'At most {MAX_OVERRIDES} task moves are allowed.')
        state['moves'][task_id] = bay_id
        _commit(directory, dir_fd, state)
        if previous is None:
            undo = {'action': 'remove_move', 'task_id': task_id}
        else:
            undo = {'action': 'move', 'task_id': task_id, 'bay_id': previous}
        return {'state': _copy_state(state), 'undo': undo}


def remove_move(task_id, version=None):
    """Clear a manual task-to-bay override for `task_id`. Returns `{'state', 'undo'}`."""
    task_id = _clean_task_id(task_id)
    expected = _clean_version(version)
    with _locked_write() as (directory, dir_fd):
        state = _read_state_from_dir(dir_fd, for_write=directory)
        _check_version(state, expected)
        previous = state['moves'].pop(task_id, None)
        if previous is None:
            return {'state': _copy_state(state), 'undo': None}
        _commit(directory, dir_fd, state)
        return {
            'state': _copy_state(state),
            'undo': {'action': 'move', 'task_id': task_id, 'bay_id': previous},
        }


def create_bay(name, project='all', version=None):
    """Create a custom goal bay. Returns `{'state', 'bay_id', 'undo'}`."""
    clean_name = _clean_name(name)
    clean_project = _clean_project(project)
    expected = _clean_version(version)
    with _locked_write() as (directory, dir_fd):
        state = _read_state_from_dir(dir_fd, for_write=directory)
        _check_version(state, expected)
        if len(state['custom_bays']) >= MAX_OVERRIDES:
            raise GoalError(f'At most {MAX_OVERRIDES} custom bays are allowed.')
        bay_id = f'custom::{secrets.token_hex(6)}'
        while bay_id in state['custom_bays'] or bay_id in state['renames'] or bay_id in state['ai_labels']:
            bay_id = f'custom::{secrets.token_hex(6)}'
        state['custom_bays'][bay_id] = {'name': clean_name, 'project': clean_project}
        _commit(directory, dir_fd, state)
        return {
            'state': _copy_state(state),
            'bay_id': bay_id,
            'undo': {'action': 'delete_bay', 'bay_id': bay_id},
        }


def delete_bay(bay_id, version=None):
    """Delete a custom goal bay and clear moves (and any rename) pointing to it."""
    bay_id = _clean_bay_id(bay_id)
    expected = _clean_version(version)
    with _locked_write() as (directory, dir_fd):
        state = _read_state_from_dir(dir_fd, for_write=directory)
        _check_version(state, expected)
        removed_bay = state['custom_bays'].pop(bay_id, None)
        if removed_bay is None:
            return {'state': _copy_state(state), 'cleared_moves': [], 'undo': None}
        cleared_moves = [task_id for task_id, target in state['moves'].items() if target == bay_id]
        for task_id in cleared_moves:
            del state['moves'][task_id]
        state['renames'].pop(bay_id, None)
        state['ai_labels'].pop(bay_id, None)
        _commit(directory, dir_fd, state)
        return {
            'state': _copy_state(state),
            'cleared_moves': cleared_moves,
            'undo': {
                'action': 'create_bay',
                'name': removed_bay['name'],
                'project': removed_bay['project'],
            },
        }


def apply_ai_labels(labels, version=None, *, clear_bay_ids=None):
    """Merge AI/rule labels into `state['ai_labels']` without ever modifying `state['renames']`.

    Returns `{'state', 'applied', 'undo'}`.
    """
    if not isinstance(labels, dict):
        raise GoalError('labels must be a JSON object.')
    if len(labels) > MAX_OVERRIDES:
        raise GoalError(f'At most {MAX_OVERRIDES} AI labels are allowed.')
    expected = _clean_version(version)
    clear_ids = _clean_bay_id_list(clear_bay_ids, 'clear_bay_ids')
    sanitized = {}
    for bay_id, entry in labels.items():
        clean_id = _clean_bay_id(bay_id)
        sanitized[clean_id] = _sanitize_ai_label(entry)

    with _locked_write() as (directory, dir_fd):
        state = _read_state_from_dir(dir_fd, for_write=directory)
        _check_version(state, expected)

        now = _now()
        next_ai = {bid: dict(meta) for bid, meta in state['ai_labels'].items()}
        removed = {}
        if clear_ids:
            for bid in clear_ids:
                if bid in next_ai and bid not in sanitized:
                    removed[bid] = next_ai.pop(bid)

        applied = {}
        previous = {}
        added_ids = []
        for bid, entry in sanitized.items():
            old = state['ai_labels'].get(bid)
            if old is not None and (old['name'], old['summary'], old['source']) == (
                entry['name'], entry['summary'], entry['source']
            ):
                continue
            final_entry = {
                'name': entry['name'],
                'summary': entry['summary'],
                'source': entry['source'],
                'updated_at': now if entry['updated_at'] is None else entry['updated_at'],
            }
            if old is not None:
                previous[bid] = dict(old)
            else:
                added_ids.append(bid)
            next_ai[bid] = final_entry
            applied[bid] = dict(final_entry)

        if len(next_ai) > MAX_OVERRIDES:
            raise GoalError(f'At most {MAX_OVERRIDES} AI labels are allowed.')

        if not applied and not removed:
            return {'state': _copy_state(state), 'applied': {}, 'undo': None}

        state['ai_labels'] = next_ai
        _commit(directory, dir_fd, state)

        restore = {**removed, **previous}
        if restore and added_ids:
            undo = {'action': 'apply_ai_labels', 'labels': restore, 'clear_bay_ids': added_ids}
        elif restore:
            undo = {'action': 'apply_ai_labels', 'labels': restore}
        else:
            undo = {'action': 'clear_ai_labels', 'bay_ids': added_ids}
        return {
            'state': _copy_state(state),
            'applied': applied,
            'undo': undo,
        }


def clear_ai_labels(bay_ids=None, version=None):
    """Clear AI/rule labels for `bay_ids` (or all when `bay_ids is None`). Returns `{'state', 'undo'}`."""
    expected = _clean_version(version)
    target_ids = _clean_bay_id_list(bay_ids, 'bay_ids')
    with _locked_write() as (directory, dir_fd):
        state = _read_state_from_dir(dir_fd, for_write=directory)
        _check_version(state, expected)
        removed = {}
        if target_ids is None:
            if state['ai_labels']:
                removed = {bid: dict(meta) for bid, meta in state['ai_labels'].items()}
                state['ai_labels'].clear()
        else:
            for bid in target_ids:
                prev = state['ai_labels'].pop(bid, None)
                if prev is not None:
                    removed[bid] = dict(prev)
        if not removed:
            return {'state': _copy_state(state), 'undo': None}
        _commit(directory, dir_fd, state)
        return {
            'state': _copy_state(state),
            'undo': {'action': 'apply_ai_labels', 'labels': removed},
        }


def _read_body(handler):
    try:
        size = int(handler.headers.get('Content-Length', '0'))
    except (TypeError, ValueError):
        raise GoalError('Invalid Content-Length.') from None
    if size <= 0:
        raise GoalError('Request body is required.')
    if size > MAX_BODY:
        handler.close_connection = True
        raise GoalError('Request body is too large.')
    raw = handler.rfile.read(size)
    if len(raw) != size:
        raise GoalError('Incomplete request body.')
    try:
        body = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise GoalError('Request body must be valid JSON.') from None
    if not isinstance(body, dict):
        raise GoalError('Send a JSON object.')
    return body


def _dispatch(body):
    if not isinstance(body, dict):
        raise GoalError('Send a JSON object.')
    action = body.get('action')
    if not isinstance(action, str) or action not in _ACTION_KEYS:
        raise GoalError('Unknown goal action.')
    extra = body.keys() - _ACTION_KEYS[action]
    if extra:
        raise GoalError(f'Unknown field: {sorted(extra)[0]}.')
    version = body.get('version')
    if action == 'rename':
        return rename_bay(body.get('bay_id'), body.get('name'), version=version)
    if action == 'reset_rename':
        return reset_rename(body.get('bay_id'), version=version)
    if action == 'move':
        return move_task(body.get('task_id'), body.get('bay_id'), version=version)
    if action == 'remove_move':
        return remove_move(body.get('task_id'), version=version)
    if action == 'create_bay':
        return create_bay(body.get('name'), project=body.get('project', 'all'), version=version)
    if action == 'delete_bay':
        return delete_bay(body.get('bay_id'), version=version)
    if action == 'suggest_labels':
        expected = _clean_version(version)
        if 'bays' not in body:
            raise GoalError('bays is required.')
        try:
            suggested = factory_labels.suggest_labels(body.get('bays'), agent=body.get('agent'))
        except ValueError as exc:
            raise GoalError(str(exc)) from None
        persisted = apply_ai_labels(suggested['labels'], version=expected)
        return {
            'ok': True,
            'state': persisted['state'],
            'source': suggested['source'],
            'applied': persisted['applied'],
            'undo': persisted['undo'],
        }
    if action == 'apply_ai_labels':
        persisted = apply_ai_labels(
            body.get('labels'),
            version=version,
            clear_bay_ids=body.get('clear_bay_ids'),
        )
        return {'ok': True, **persisted}
    cleared = clear_ai_labels(body.get('bay_ids'), version=version)
    return {'ok': True, **cleared}


def get(handler):
    """HTTP GET /mobile/api/factory/goals -> current persisted goal bays state."""
    try:
        state = load_state()
    except OSError:
        handler.respond(503, {'error': 'Goal bays are unavailable.'})
    else:
        handler.respond(200, state)


def post(handler, body=None):
    """HTTP POST /mobile/api/factory/goals -> apply one validated goal action."""
    try:
        payload = _read_body(handler) if body is None else body
        result = _dispatch(payload)
    except GoalConflict as exc:
        handler.respond(409, {
            'error': str(exc),
            'expected_version': exc.expected,
            'current_version': exc.current,
            'state': exc.state,
        })
    except (GoalError, ValueError, UnicodeError, RecursionError) as exc:
        handler.respond(400, {'error': str(exc) if isinstance(exc, GoalError) else 'Invalid goal request.'})
    except OSError:
        handler.respond(503, {'error': 'Goal bays are unavailable.'})
    else:
        handler.respond(200, {**result['state'], **result})

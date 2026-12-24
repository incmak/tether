"""Unified write authorization, HMAC read-back confirmation tokens, stale-target checks,
idempotent write receipts, and Command Center record validation (B356).

Zero third-party dependencies (Python standard library only).
"""
import base64
from collections import OrderedDict
import contextlib
import copy
import errno
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import threading
import time
from urllib.parse import parse_qs, urlsplit

try:
    from . import command_history, file_lock, paths
except ImportError:
    import command_history
    import file_lock
    import paths


PREFIX = '/mobile/api/command/'
CONFIRM_PATH = '/mobile/api/command/confirm'
FRIDAY_CONFIRM_PATH = '/mobile/api/command/friday-confirm'
RECEIPT_PATH = '/mobile/api/command/receipt'
RECORD_PATH = '/mobile/api/command/record'

TOKEN_TTL = 120
RECEIPT_TTL = 600
MAX_RECEIPTS = 500
MAX_TOKENS = 500
MAX_CONSUMED = 2000
MAX_BODY = command_history.MAX_BYTES
MAX_RECEIPT_BYTES = 16 * 1024
MAX_RECEIPT_STORE_BYTES = 10 * 1024 * 1024
DEFAULT_OP_WAIT_TIMEOUT = 15.0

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
_CLIP_PRIORITY_KEYS = frozenset((
    'body', 'text', 'result', 'answer', 'output', 'stdout', 'stderr', 'message', 'detail', 'error',
))
_CLIP_PRESERVE_KEYS = (
    'ok', 'op_id', 'kind', 'status', 'pane', 'thread', 'history_id', '_http_status', 'replayed', 'error',
)

OP_ID = re.compile(r'[A-Za-z0-9_-]{8,64}')
_TOKEN_VERSION = 'v1'
_NONCE_RE = re.compile(r'[A-Za-z0-9_-]{16,64}')
_DIGITS_RE = re.compile(r'[0-9]{1,20}')
_SIG_RE = re.compile(r'[A-Za-z0-9_-]{1,128}')

BINDING_FIELDS = frozenset((
    'pane',
    'thread',
    'hold_epoch',
    'ask_id',
    'approval_id',
    'revision',
    'choice',
    'text',
    'kind',
    'task_id',
))
_INT_BINDING_FIELDS = frozenset(('revision', 'hold_epoch', 'choice'))

RECORD_CHANNELS = ('typed', 'dictation')
RECORD_SOURCES = ('browser speech', 'backup recording')
RECORD_KEYS = frozenset(('id', 'channel', 'source', 'text', 'route', 'result', 'project', 'answer'))

_SECRET_PATTERNS = (
    re.compile(r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----'),
    re.compile(r'\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}\b'),
    re.compile(r'\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b'),
    re.compile(r'\b(?:AKIA|ASIA)[0-9A-Z]{16}\b'),
    re.compile(r'\bxox[baprs]-[A-Za-z0-9-]{16,}\b'),
    re.compile(r'\bAIza[0-9A-Za-z_-]{30,}\b'),
    re.compile(r'\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b'),
    re.compile(r'(?i)\b(?:Authorization\s*:\s*(?:Bearer|Basic)\s+\S{8,}|Bearer\s+[A-Za-z0-9._~+/=-]{20,})'),
    re.compile(r'(?i)(?:\bmobile_tmux_session=[A-Za-z0-9._~+/=-]{8,}|\bX-Tether-(?:Friday|Hook(?:-Mac)?)\s*:\s*\S{8,})'),
    re.compile(r'(?i)\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|private[_-]?key|session[_-]?token|auth[_-]?token)\s*[:=]\s*["\']?(?!(?:null|none|true|false|undefined|string|number|boolean|process\.env\b|os\.environ\b|\$[A-Z_]))[A-Za-z0-9._~+/=-]{12,}'),
    re.compile(r'(?i)\b(?:password|passwd)\s*=\s*["\']?(?!(?:null|none|true|false|undefined|process\.env\b|os\.environ\b|\$[A-Z_]))[^\s"\']{8,}'),
    re.compile(r'(?i)\bdata:audio/[a-z0-9.+-]+;base64,[A-Za-z0-9+/=]{16,}'),
)

_HMAC_KEY = secrets.token_bytes(32)
_TOKEN_LOCK = threading.Lock()
_ACTIVE_TOKENS = OrderedDict()
_CONSUMED_TOKENS = OrderedDict()

_RECEIPT_LOCK = threading.Lock()
_RECEIPTS = OrderedDict()
_INFLIGHT_OPS = {}


class StaleTarget(Exception):
    """Raised when a target pane is missing, sleeping, or no longer matches the bound identity."""

    status = 409

    def __init__(self, message='The target changed. Reload and try again.', *, status=409, reason=None):
        super().__init__(message)
        self.status = status
        self.reason = reason


class ConfirmError(Exception):
    """Raised when a read-back confirmation token is invalid, expired, replayed, or mismatched."""

    def __init__(self, message='Invalid confirmation token.', status=403, *, reason=None):
        super().__init__(message)
        self.status = status
        self.reason = reason


def reset_state():
    """Clear in-memory confirmation tokens, write receipts, and in-flight op claims (primarily for tests)."""
    with _TOKEN_LOCK:
        _ACTIVE_TOKENS.clear()
        _CONSUMED_TOKENS.clear()
    with _RECEIPT_LOCK:
        _RECEIPTS.clear()
        inflight = list(_INFLIGHT_OPS.values())
        _INFLIGHT_OPS.clear()
    for event in inflight:
        event.set()


def _now(now=None):
    if now is None:
        return time.time()
    if type(now) not in (int, float) or not math.isfinite(now) or now < 0:
        raise ValueError('Invalid timestamp.')
    return float(now)


def _strict_eq(left, right):
    return type(left) is type(right) and left == right


def _canonical_json(data):
    return json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode('utf-8')


def _normalize_binding(binding):
    if not isinstance(binding, dict):
        raise ConfirmError('Confirmation binding must be an object.', status=400, reason='invalid_binding')
    if binding.keys() - BINDING_FIELDS:
        raise ConfirmError('Unknown confirmation binding field.', status=400, reason='unknown_field')
    normalized = {}
    for key, value in binding.items():
        if value is None:
            continue
        if isinstance(value, str):
            limit = 4000 if key == 'text' else 512
            if len(value) > limit or (key != 'text' and '\0' in value):
                raise ConfirmError(f'Invalid {key} in confirmation binding.', status=400, reason='invalid_field')
            normalized[key] = value
        elif type(value) is int and key in _INT_BINDING_FIELDS:
            normalized[key] = value
        else:
            raise ConfirmError(f'Invalid {key} in confirmation binding.', status=400, reason='invalid_field')
    if not normalized:
        raise ConfirmError('Confirmation binding cannot be empty.', status=400, reason='empty_binding')
    return normalized


def _binding_digest(normalized):
    return hashlib.sha256(_canonical_json(normalized)).hexdigest()


def _sign(nonce, expires_ms, digest):
    message = f'{_TOKEN_VERSION}:{nonce}:{expires_ms}:{digest}'.encode('ascii')
    raw = hmac.new(_HMAC_KEY, message, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')


def _parse_token(token):
    if not isinstance(token, str) or not token or len(token) > 256:
        raise ConfirmError('Missing or malformed confirmation token.', status=400, reason='malformed')
    parts = token.split('.')
    if len(parts) != 4:
        raise ConfirmError('Malformed confirmation token.', status=400, reason='malformed')
    version, nonce, expires_raw, sig = parts
    if (version != _TOKEN_VERSION
            or _NONCE_RE.fullmatch(nonce) is None
            or _DIGITS_RE.fullmatch(expires_raw) is None
            or _SIG_RE.fullmatch(sig) is None):
        raise ConfirmError('Malformed confirmation token.', status=400, reason='malformed')
    return nonce, int(expires_raw), sig


def _prune_tokens_locked(current_now):
    for store in (_ACTIVE_TOKENS, _CONSUMED_TOKENS):
        expired = [nonce for nonce, item in store.items() if current_now >= item['expires']]
        for nonce in expired:
            del store[nonce]
    while len(_CONSUMED_TOKENS) > MAX_CONSUMED:
        _CONSUMED_TOKENS.popitem(last=False)


def issue_token(binding, now=None):
    """Issue a single-use HMAC-signed read-back confirmation token bound to `binding`."""
    normalized = _normalize_binding(binding)
    issued = _now(now)
    expires = issued + TOKEN_TTL
    expires_ms = int(math.floor(expires * 1000))
    digest = _binding_digest(normalized)
    nonce = secrets.token_urlsafe(18)
    sig = _sign(nonce, expires_ms, digest)
    token = f'{_TOKEN_VERSION}.{nonce}.{expires_ms}.{sig}'
    with _TOKEN_LOCK:
        _prune_tokens_locked(issued)
        while len(_ACTIVE_TOKENS) >= MAX_TOKENS:
            _ACTIVE_TOKENS.popitem(last=False)
        _ACTIVE_TOKENS[nonce] = {
            'digest': digest,
            'binding': normalized,
            'issued': issued,
            'expires': expires,
            'expires_ms': expires_ms,
            'sig': sig,
        }
    return {'token': token, 'expires': expires, 'binding': dict(normalized)}


def verify_and_consume(token, expected_binding, now=None):
    """Verify a single-use read-back confirmation token against `expected_binding` and consume it.

    Returns the verified binding dict. Raises ConfirmError (400/403/409) on malformed input,
    invalid HMAC signature, expiry, replay, or binding mismatch.
    """
    nonce, expires_ms, sig = _parse_token(token)
    expected = _normalize_binding(expected_binding)
    expected_digest = _binding_digest(expected)
    current_now = _now(now)

    with _TOKEN_LOCK:
        record = _ACTIVE_TOKENS.get(nonce)
        if record is not None:
            stored_sig = _sign(nonce, record['expires_ms'], record['digest'])
            if expires_ms != record['expires_ms'] or not hmac.compare_digest(sig, stored_sig):
                raise ConfirmError('Invalid confirmation token signature.', status=403, reason='bad_signature')
            if current_now >= record['expires']:
                del _ACTIVE_TOKENS[nonce]
                _prune_tokens_locked(current_now)
                raise ConfirmError('Confirmation expired. Read back and confirm again.', status=409, reason='expired')
            expected_sig = _sign(nonce, expires_ms, expected_digest)
            if (not hmac.compare_digest(sig, expected_sig)
                    or record['digest'] != expected_digest
                    or record['binding'] != expected):
                raise ConfirmError('Confirmation does not match this action.', status=409, reason='binding_mismatch')
            del _ACTIVE_TOKENS[nonce]
            _CONSUMED_TOKENS[nonce] = {
                'expires': record['expires'],
                'expires_ms': record['expires_ms'],
                'sig': stored_sig,
            }
            _prune_tokens_locked(current_now)
            return dict(record['binding'])

        consumed = _CONSUMED_TOKENS.get(nonce)
        if consumed is not None:
            if expires_ms != consumed['expires_ms'] or not hmac.compare_digest(sig, consumed['sig']):
                raise ConfirmError('Invalid confirmation token signature.', status=403, reason='bad_signature')
            _prune_tokens_locked(current_now)
            raise ConfirmError('Confirmation token was already used.', status=409, reason='replayed')

        _prune_tokens_locked(current_now)
        candidate_sig = _sign(nonce, expires_ms, expected_digest)
        if not hmac.compare_digest(sig, candidate_sig):
            raise ConfirmError('Invalid confirmation token signature.', status=403, reason='bad_signature')
        if current_now >= expires_ms / 1000.0:
            raise ConfirmError('Confirmation expired. Read back and confirm again.', status=409, reason='expired')
        raise ConfirmError('Confirmation token is no longer active.', status=409, reason='replayed')


def _live_hold_epoch(entry):
    if entry.get('hold_epoch') is not None:
        return entry['hold_epoch']
    if entry.get('holdEpoch') is not None:
        return entry['holdEpoch']
    status = entry.get('status')
    if isinstance(status, dict):
        if status.get('hold_epoch') is not None:
            return status['hold_epoch']
        if status.get('holdEpoch') is not None:
            return status['holdEpoch']
    return None


def _extract_ask_id(ask):
    if isinstance(ask, dict):
        return ask.get('id')
    if isinstance(ask, str):
        return ask
    return None


def _live_ask_id(entry):
    if 'ask_id' in entry and entry['ask_id'] is not None:
        return entry['ask_id']
    if 'ask' in entry:
        return _extract_ask_id(entry.get('ask'))
    status = entry.get('status')
    if isinstance(status, dict):
        if status.get('ask_id') is not None:
            return status['ask_id']
        return _extract_ask_id(status.get('ask'))
    return None


def _extract_approval_id(approval):
    if isinstance(approval, dict):
        if approval.get('id') is not None:
            return approval['id']
        if approval.get('approval_id') is not None:
            return approval['approval_id']
        return None
    if isinstance(approval, str):
        return approval
    return None


def _live_approval_id(entry):
    if 'approval_id' in entry and entry['approval_id'] is not None:
        return entry['approval_id']
    if 'approval' in entry:
        return _extract_approval_id(entry.get('approval'))
    status = entry.get('status')
    if isinstance(status, dict):
        if status.get('approval_id') is not None:
            return status['approval_id']
        return _extract_approval_id(status.get('approval'))
    return None


def check_identity(entry, *, thread=None, hold_epoch=None, ask_id=None, approval_id=None):
    """Verify `entry` is awake and matches the expected thread, hold epoch, ask, and approval.

    Raises StaleTarget (409) on any mismatch or missing/sleeping entry.
    Never falls back to another waiting pane.
    """
    if not isinstance(entry, dict):
        raise StaleTarget('That tab is no longer available. Reload and try again.', reason='missing_target')
    state_norm = str(entry.get('state') or '').strip().casefold()
    if entry.get('sleeping') or state_norm in ('sleeping', 'asleep'):
        raise StaleTarget('That tab is asleep. Wake it before acting on it.', reason='sleeping')
    if thread is not None and not _strict_eq(entry.get('thread'), thread):
        raise StaleTarget('That tab now holds another conversation. Reload and try again.', reason='thread_mismatch')
    if hold_epoch is not None and not _strict_eq(_live_hold_epoch(entry), hold_epoch):
        raise StaleTarget('That tab changed while waiting. Reload and try again.', reason='hold_epoch_mismatch')
    if ask_id is not None and not _strict_eq(_live_ask_id(entry), ask_id):
        raise StaleTarget('That ask changed or is no longer waiting on this tab.', reason='ask_mismatch')
    if approval_id is not None and not _strict_eq(_live_approval_id(entry), approval_id):
        raise StaleTarget('That approval prompt changed or is no longer waiting on this tab.', reason='approval_mismatch')
    return entry


def _validate_op_id(op_id):
    if not isinstance(op_id, str) or OP_ID.fullmatch(op_id) is None:
        raise ValueError('Invalid operation id.')
    return op_id


def _json_bytes(data):
    return json.dumps(data, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode('utf-8')


def _truncate_str(text, max_chars):
    if len(text) <= max_chars:
        return text
    if max_chars <= 0:
        return ''
    if max_chars == 1:
        return '…' if len(text.encode('utf-8')) > 3 else text[:1]
    clipped = text[:max_chars - 1] + '…'
    if len(clipped.encode('utf-8')) >= len(text.encode('utf-8')):
        return text[:max_chars]
    return clipped


def _max_str_len(value, *, priority_only=False, in_priority=False):
    if isinstance(value, str):
        return len(value) if (not priority_only or in_priority) else 0
    if isinstance(value, dict):
        best = 0
        for key, item in value.items():
            child_priority = in_priority or key in _CLIP_PRIORITY_KEYS
            best = max(best, _max_str_len(item, priority_only=priority_only, in_priority=child_priority))
        return best
    if isinstance(value, list):
        best = 0
        for item in value:
            best = max(best, _max_str_len(item, priority_only=priority_only, in_priority=in_priority))
        return best
    return 0


def _clip_strings(value, max_chars, *, priority_only=False, in_priority=False):
    if isinstance(value, str):
        if not priority_only or in_priority:
            return _truncate_str(value, max_chars)
        return value
    if isinstance(value, dict):
        return {
            key: _clip_strings(
                item,
                max_chars,
                priority_only=priority_only,
                in_priority=in_priority or key in _CLIP_PRIORITY_KEYS,
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [
            _clip_strings(item, max_chars, priority_only=priority_only, in_priority=in_priority)
            for item in value
        ]
    return value


def _binary_search_string_clip(data, limit, *, priority_only):
    hi = _max_str_len(data, priority_only=priority_only)
    if hi == 0:
        return None
    lowest = _clip_strings(data, 0, priority_only=priority_only)
    if len(_json_bytes(lowest)) > limit:
        return None
    lo = 0
    best = lowest
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = _clip_strings(data, mid, priority_only=priority_only)
        if len(_json_bytes(candidate)) <= limit:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _max_list_len(value):
    if isinstance(value, list):
        best = len(value)
        for item in value:
            best = max(best, _max_list_len(item))
        return best
    if isinstance(value, dict):
        best = 0
        for item in value.values():
            best = max(best, _max_list_len(item))
        return best
    return 0


def _clip_lists(value, max_items):
    if isinstance(value, list):
        return [_clip_lists(item, max_items) for item in value[:max_items]]
    if isinstance(value, dict):
        return {key: _clip_lists(item, max_items) for key, item in value.items()}
    return value


def _clip_receipt_payload(data, limit=MAX_RECEIPT_BYTES):
    clipped = _binary_search_string_clip(data, limit, priority_only=True)
    if clipped is not None:
        return clipped

    clipped = _binary_search_string_clip(data, limit, priority_only=False)
    if clipped is not None:
        return clipped

    max_items = _max_list_len(data)
    if max_items > 0:
        trimmed = _clip_strings(data, 256, priority_only=False)
        lo, hi = 0, max_items
        best = None
        while lo <= hi:
            mid = (lo + hi) // 2
            candidate = _clip_lists(trimmed, mid)
            if len(_json_bytes(candidate)) <= limit:
                best = candidate
                lo = mid + 1
            else:
                hi = mid - 1
        if best is not None:
            return best

    summary = {'_truncated': True}
    for key in _CLIP_PRESERVE_KEYS:
        if key in data and isinstance(data[key], (bool, int, float, str, type(None))):
            summary[key] = data[key]
    if len(_json_bytes(summary)) <= limit:
        return summary
    clipped_summary = _binary_search_string_clip(summary, limit, priority_only=False)
    return clipped_summary if clipped_summary is not None else {'ok': bool(data.get('ok')), '_truncated': True}


def _clone_result(result):
    if not isinstance(result, dict):
        raise ValueError('Receipt result must be a JSON object.')
    try:
        raw = _json_bytes(result)
    except (TypeError, ValueError) as exc:
        raise ValueError('Receipt result must be JSON-serializable.') from exc
    data = json.loads(raw)
    if len(raw) <= MAX_RECEIPT_BYTES:
        return data
    return _clip_receipt_payload(data, MAX_RECEIPT_BYTES)


def _prune_receipts_locked(current_now):
    expired = [op_id for op_id, item in _RECEIPTS.items() if current_now >= item['expires']]
    for op_id in expired:
        del _RECEIPTS[op_id]


def receipts_path():
    """Default JSON persistence path for write receipts."""
    return paths.CACHE / 'command-receipts.json'


def _check_regular_or_missing(dir_fd, name, target):
    try:
        info = os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        raise OSError(errno.ELOOP, 'Refusing symlink receipt file.', str(target))
    if not stat.S_ISREG(info.st_mode):
        raise OSError(errno.EINVAL, 'Receipt store path is not a regular file.', str(target))
    return info


def _open_temp_in_dir(dir_fd, prefix='.command-receipts-', suffix='.tmp'):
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
            with contextlib.suppress(OSError):
                os.unlink(temp_name, dir_fd=dir_fd)
            raise
        return temp_name, fd
    raise OSError(errno.EEXIST, 'Could not create temporary receipt file.')


def _read_receipt_bytes(dir_fd, name, target):
    fd = os.open(name, _READ_FLAGS, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, 'Receipt store path is not a regular file.', str(target))
        if info.st_size > MAX_RECEIPT_STORE_BYTES:
            raise ValueError('Receipt store exceeds size limit.')
        with os.fdopen(fd, 'rb') as stream:
            fd = None
            raw = stream.read(MAX_RECEIPT_STORE_BYTES + 1)
    finally:
        if fd is not None:
            os.close(fd)
    if len(raw) > MAX_RECEIPT_STORE_BYTES:
        raise ValueError('Receipt store exceeds size limit.')
    return raw


def _save_receipts_locked(*, path=None, current_now):
    _prune_receipts_locked(current_now)
    target = Path(path) if path is not None else receipts_path()
    directory = target.parent
    name = target.name
    if not name or name in ('.', '..'):
        raise ValueError('Invalid receipt path.')
    if os.path.islink(directory):
        raise OSError(errno.ELOOP, 'Refusing symlink receipt directory.', str(directory))
    directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.mkdir(mode=0o700, exist_ok=True)
    payload = {'version': 1, 'receipts': list(_RECEIPTS.values())}
    encoded = (json.dumps(payload, separators=(',', ':'), ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8')
    lock_name = f'{name}.lock'
    dir_fd = os.open(directory, _DIR_FLAGS)
    try:
        dir_info = os.fstat(dir_fd)
        if not stat.S_ISDIR(dir_info.st_mode):
            raise OSError(errno.ENOTDIR, 'Receipt store parent is not a directory.', str(directory))
        os.fchmod(dir_fd, 0o700)
        with file_lock.exclusive(lock_name, dir_fd=dir_fd):
            _check_regular_or_missing(dir_fd, name, target)
            temp_name = None
            try:
                temp_name, temp_fd = _open_temp_in_dir(dir_fd)
                try:
                    with os.fdopen(temp_fd, 'wb') as stream:
                        temp_fd = None
                        stream.write(encoded)
                        stream.flush()
                        os.fsync(stream.fileno())
                finally:
                    if temp_fd is not None:
                        os.close(temp_fd)
                _check_regular_or_missing(dir_fd, name, target)
                os.replace(temp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                temp_name = None
                with contextlib.suppress(OSError):
                    os.fsync(dir_fd)
            finally:
                if temp_name is not None:
                    with contextlib.suppress(OSError):
                        os.unlink(temp_name, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    return target


def _record_receipt_locked(op_id, cloned, recorded_at, *, persist=False, path=None):
    _prune_receipts_locked(recorded_at)
    existing = _RECEIPTS.get(op_id)
    if existing is not None:
        return copy.deepcopy(existing)
    while len(_RECEIPTS) >= MAX_RECEIPTS:
        _RECEIPTS.popitem(last=False)
    entry = {
        'op_id': op_id,
        'result': cloned,
        'recorded_at': recorded_at,
        'expires': recorded_at + RECEIPT_TTL,
    }
    _RECEIPTS[op_id] = entry
    if persist:
        _save_receipts_locked(path=path, current_now=recorded_at)
    return copy.deepcopy(entry)


def begin_op(op_id: str, now=None, wait_timeout: float = DEFAULT_OP_WAIT_TIMEOUT) -> tuple[str, dict | None]:
    """Claim an idempotent `op_id` for execution, or wait for a concurrent in-flight claim.

    Returns:
      ('replay', receipt_dict) if a completed unexpired receipt already exists (now or after waiting),
      ('proceed', None) once this caller holds the exclusive in-flight claim,
      ('in_progress', None) if another thread still holds `op_id` after `wait_timeout` seconds.
    """
    _validate_op_id(op_id)
    if type(wait_timeout) not in (int, float) or not math.isfinite(wait_timeout) or wait_timeout < 0:
        raise ValueError('Invalid wait timeout.')
    fixed_now = None if now is None else _now(now)
    deadline = time.monotonic() + float(wait_timeout)

    while True:
        current_now = fixed_now if fixed_now is not None else _now(None)
        with _RECEIPT_LOCK:
            _prune_receipts_locked(current_now)
            existing = _RECEIPTS.get(op_id)
            if existing is not None:
                return ('replay', copy.deepcopy(existing))
            inflight = _INFLIGHT_OPS.get(op_id)
            if inflight is None:
                _INFLIGHT_OPS[op_id] = threading.Event()
                return ('proceed', None)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            current_now = fixed_now if fixed_now is not None else _now(None)
            with _RECEIPT_LOCK:
                _prune_receipts_locked(current_now)
                existing = _RECEIPTS.get(op_id)
                if existing is not None:
                    return ('replay', copy.deepcopy(existing))
                if op_id not in _INFLIGHT_OPS:
                    _INFLIGHT_OPS[op_id] = threading.Event()
                    return ('proceed', None)
                return ('in_progress', None)

        inflight.wait(remaining)


def finish_op(op_id: str, result: dict, *, now=None, persist: bool = False, path=None) -> dict:
    """Record a bounded receipt for an in-flight `op_id` and wake any waiting duplicate callers."""
    _validate_op_id(op_id)
    try:
        cloned = _clone_result(result)
        recorded_at = _now(now)
    except BaseException:
        abort_op(op_id)
        raise

    event = None
    try:
        with _RECEIPT_LOCK:
            try:
                return _record_receipt_locked(op_id, cloned, recorded_at, persist=persist, path=path)
            finally:
                event = _INFLIGHT_OPS.pop(op_id, None)
    finally:
        if event is not None:
            event.set()


def abort_op(op_id: str) -> None:
    """Release an in-flight `op_id` claim without recording a receipt so waiters unblock cleanly."""
    if not isinstance(op_id, str):
        return
    with _RECEIPT_LOCK:
        event = _INFLIGHT_OPS.pop(op_id, None)
    if event is not None:
        event.set()


def record_receipt(op_id, result, now=None, *, persist=False, path=None):
    """Record an idempotent receipt for `op_id`.

    If an unexpired receipt already exists for `op_id`, returns the existing receipt without
    overwriting it. Oversized result payloads are clipped safely to stay within MAX_RECEIPT_BYTES.
    """
    _validate_op_id(op_id)
    cloned = _clone_result(result)
    recorded_at = _now(now)
    with _RECEIPT_LOCK:
        return _record_receipt_locked(op_id, cloned, recorded_at, persist=persist, path=path)


def get_receipt(op_id, now=None):
    """Return the unexpired receipt for `op_id`, or None if missing/expired."""
    _validate_op_id(op_id)
    current_now = _now(now)
    with _RECEIPT_LOCK:
        _prune_receipts_locked(current_now)
        entry = _RECEIPTS.get(op_id)
        return copy.deepcopy(entry) if entry is not None else None


def save_receipts(path=None, *, now=None):
    """Atomically persist unexpired in-memory receipts to JSON."""
    current_now = _now(now)
    with _RECEIPT_LOCK:
        return _save_receipts_locked(path=path, current_now=current_now)


def load_receipts(path=None, *, now=None):
    """Load unexpired receipts from JSON without creating missing directories or lock files."""
    current_now = _now(now)
    target = Path(path) if path is not None else receipts_path()
    directory = target.parent
    name = target.name
    if not name or name in ('.', '..'):
        raise ValueError('Invalid receipt path.')
    with _RECEIPT_LOCK:
        _prune_receipts_locked(current_now)
        try:
            dir_fd = os.open(directory, _DIR_FLAGS)
        except FileNotFoundError:
            return 0
        try:
            dir_info = os.fstat(dir_fd)
            if not stat.S_ISDIR(dir_info.st_mode):
                raise OSError(errno.ENOTDIR, 'Receipt store parent is not a directory.', str(directory))
            if _check_regular_or_missing(dir_fd, name, target) is None:
                return 0
            lock_name = f'{name}.lock'
            writer_name = file_lock.writer_path(lock_name)
            try:
                writer_info = os.lstat(writer_name, dir_fd=dir_fd)
            except FileNotFoundError:
                writer_info = None
            try:
                if writer_info is not None:
                    if stat.S_ISLNK(writer_info.st_mode):
                        raise OSError(errno.ELOOP, 'Refusing symlink receipt lock file.', str(directory / writer_name))
                    try:
                        os.lstat(lock_name, dir_fd=dir_fd)
                        has_legacy = True
                    except FileNotFoundError:
                        has_legacy = False
                    with file_lock.exclusive(
                        writer_name,
                        legacy=lock_name if has_legacy else False,
                        dir_fd=dir_fd,
                    ):
                        raw = _read_receipt_bytes(dir_fd, name, target)
                else:
                    raw = _read_receipt_bytes(dir_fd, name, target)
            except FileNotFoundError:
                return 0
        finally:
            os.close(dir_fd)
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get('version') != 1 or not isinstance(data.get('receipts'), list):
            raise ValueError('Invalid receipt store.')
        loaded = 0
        for row in data['receipts']:
            if not isinstance(row, dict):
                continue
            op_id = row.get('op_id')
            result = row.get('result')
            recorded_at = row.get('recorded_at')
            expires = row.get('expires')
            if (not isinstance(op_id, str) or OP_ID.fullmatch(op_id) is None
                    or not isinstance(result, dict)
                    or type(recorded_at) not in (int, float) or not math.isfinite(recorded_at)
                    or type(expires) not in (int, float) or not math.isfinite(expires)
                    or current_now >= expires):
                continue
            try:
                cloned = _clone_result(result)
            except ValueError:
                continue
            if op_id in _RECEIPTS:
                continue
            while len(_RECEIPTS) >= MAX_RECEIPTS:
                _RECEIPTS.popitem(last=False)
            _RECEIPTS[op_id] = {
                'op_id': op_id,
                'result': cloned,
                'recorded_at': float(recorded_at),
                'expires': float(expires),
            }
            loaded += 1
        return loaded


def looks_like_secret(value):
    """Return True when `value` contains credential material or raw audio data URIs."""
    if not isinstance(value, str) or not value:
        return False
    return any(pattern.search(value) is not None for pattern in _SECRET_PATTERNS)


def validate_record_entry(body):
    """Validate a browser typed/dictation Command Center record payload for command_history.append."""
    if not isinstance(body, dict):
        raise ValueError('Send a JSON object.')
    if body.keys() - RECORD_KEYS:
        raise ValueError('Unknown command record field.')
    entry_id = body.get('id')
    if not isinstance(entry_id, str) or OP_ID.fullmatch(entry_id) is None:
        raise ValueError('Invalid command record id.')
    channel = body.get('channel')
    if channel not in RECORD_CHANNELS:
        raise ValueError('Invalid command channel.')
    source = body.get('source', 'browser speech')
    if source not in RECORD_SOURCES:
        raise ValueError('Invalid command source.')

    limits = {'text': 4000, 'answer': 4000, 'project': 200}
    for key, limit in limits.items():
        if key in body:
            value = body[key]
            if not isinstance(value, str) or len(value) > limit:
                raise ValueError(f'Invalid {key}.')
            if looks_like_secret(value):
                raise ValueError('Secret-like payload refused.')

    if not (body.get('text', '').strip() or body.get('answer', '').strip()):
        raise ValueError('Enter text or an answer.')

    entry = {'id': entry_id, 'channel': channel, 'source': source}
    for key in ('text', 'answer', 'project'):
        if key in body:
            entry[key] = body[key]

    if 'route' in body:
        route = body['route']
        if not isinstance(route, dict) or route.keys() - command_history.ROUTE_KEYS:
            raise ValueError('Invalid route.')
        clean_route = {}
        for key, value in route.items():
            if not isinstance(value, str) or len(value) > 200:
                raise ValueError(f'Invalid route.{key}.')
            if looks_like_secret(value):
                raise ValueError('Secret-like payload refused.')
            clean_route[key] = value
        entry['route'] = clean_route

    if 'result' in body:
        result = body['result']
        if (not isinstance(result, dict)
                or result.keys() - {'status', 'reason'}
                or result.get('status') not in command_history.STATUSES):
            raise ValueError('Invalid result.')
        clean_result = {'status': result['status']}
        if 'reason' in result:
            reason = result['reason']
            if not isinstance(reason, str) or len(reason) > 500:
                raise ValueError('Invalid result.reason.')
            if looks_like_secret(reason):
                raise ValueError('Secret-like payload refused.')
            clean_result['reason'] = reason
        entry['result'] = clean_result

    return entry


def _header(handler, name):
    headers = getattr(handler, 'headers', None)
    if headers is None:
        return None
    value = headers.get(name)
    if value is not None:
        return value
    target = name.lower()
    for key, item in headers.items():
        if isinstance(key, str) and key.lower() == target:
            return item
    return None


def _has_friday_header(handler):
    return _header(handler, command_history.FRIDAY_HEADER) is not None


def _read_json_body(handler, max_bytes=MAX_BODY):
    raw_length = _header(handler, 'Content-Length')
    try:
        size = int(raw_length if raw_length is not None else '0')
    except (TypeError, ValueError) as exc:
        raise ValueError('Invalid Content-Length.') from exc
    if not 0 < size <= max_bytes:
        raise ValueError('Invalid request size.')
    raw = handler.rfile.read(size)
    if len(raw) != size:
        raise ValueError('Incomplete request.')
    body = json.loads(raw.decode('utf-8'))
    if not isinstance(body, dict):
        raise ValueError('Send a JSON object.')
    return body


def _bounded_binding_text(message):
    text = str(message or '')
    if len(text) <= 4000:
        return text
    digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
    return f'{text[:3934]}\n#{digest}'


def message_binding(pane, thread=None, message=None, *, kind='send', task_id=None):
    """Build the canonical confirmation binding for a pane message or backlog send."""
    binding = {'kind': kind, 'pane': pane}
    if isinstance(thread, str) and thread:
        binding['thread'] = thread
    if kind == 'backlog_send' and isinstance(task_id, str) and task_id.strip():
        cleaned = task_id.strip().lstrip('#')
        binding['task_id'] = cleaned.upper() if re.fullmatch(r'b\s*\d+', cleaned, re.I) else cleaned
        if binding['task_id'].startswith('B') and ' ' in binding['task_id']:
            binding['task_id'] = 'B' + binding['task_id'][1:].strip()
    elif message is not None:
        binding['text'] = _bounded_binding_text(message)
    return binding


def approval_binding(pane, approval_id, decision=None):
    """Build the canonical confirmation binding for an approval decision."""
    binding = {'kind': 'approval', 'pane': pane, 'approval_id': approval_id}
    if decision in ('approve', 'deny'):
        binding['text'] = decision
    return binding


def authorize_pane_write(
    entry,
    *,
    expected_thread=None,
    expected_hold_epoch=None,
    expected_ask_id=None,
    expected_approval_id=None,
    confirm_token=None,
    confirm_binding=None,
    op_id=None,
):
    """Unified authorization gate for spoken and typed pane writes (B356).

    Checks idempotent `op_id` receipts, live target identity, and single-use HMAC
    confirmation tokens before any write touches tmux.
    """
    op_claimed = False
    if op_id is not None:
        state, receipt = begin_op(op_id)
        if state == 'replay':
            return {'status': 'replay', 'receipt': receipt, 'op_claimed': False, 'verified_binding': None}
        if state == 'in_progress':
            raise StaleTarget('That action is already running. Wait a moment before retrying.', status=409, reason='in_progress')
        op_claimed = True
    try:
        check_identity(
            entry,
            thread=expected_thread,
            hold_epoch=expected_hold_epoch,
            ask_id=expected_ask_id,
            approval_id=expected_approval_id,
        )
        verified_binding = None
        if confirm_token is not None:
            verified_binding = verify_and_consume(confirm_token, confirm_binding)
    except BaseException:
        if op_claimed:
            abort_op(op_id)
        raise
    return {'status': 'proceed', 'op_claimed': op_claimed, 'verified_binding': verified_binding}


def handles(path):
    """Return True when `path` is one of the write_auth HTTP routes."""
    return isinstance(path, str) and path.split('?', 1)[0] in (CONFIRM_PATH, FRIDAY_CONFIRM_PATH, RECEIPT_PATH, RECORD_PATH)


def running(op_id):
    """True while the first request with this `op_id` still runs."""
    with _RECEIPT_LOCK:
        return op_id in _INFLIGHT_OPS


def get_receipt_http(handler):
    """HTTP handler for GET /mobile/api/command/receipt?op=<id>."""
    if _has_friday_header(handler):
        handler.respond(403, {'error': 'Friday access refused.'})
        return
    query = parse_qs(urlsplit(handler.path).query, keep_blank_values=True)
    values = query.get('op')
    if not values or len(values) != 1:
        handler.respond(400, {'error': 'Invalid operation id.'})
        return
    try:
        in_flight = running(values[0])  # read first: a request that ends in between is then found
        receipt = get_receipt(values[0])
    except ValueError:
        handler.respond(400, {'error': 'Invalid operation id.'})
        return
    handler.respond(200, {'found': receipt is not None, 'receipt': receipt, 'running': in_flight and receipt is None})


def post_record_http(handler, body=None):
    """HTTP handler for POST /mobile/api/command/record under normal browser auth."""
    if _has_friday_header(handler):
        handler.respond(403, {'error': 'Friday access refused.'})
        return
    try:
        payload = _read_json_body(handler, MAX_BODY) if body is None else body
        entry = validate_record_entry(payload)
        saved = command_history.append(entry)
    except (ValueError, UnicodeError, RecursionError) as exc:
        handler.respond(400, {'error': str(exc) or 'Invalid command record.'})
    except OSError:
        handler.respond(503, {'error': 'Command history is unavailable.'})
    else:
        handler.respond(200, {'ok': True, 'id': saved['id']})


def post_confirm_http(handler, body=None):
    """HTTP handler for POST /mobile/api/command/confirm."""
    if _has_friday_header(handler):
        handler.respond(403, {'error': 'Friday access refused.'})
        return
    try:
        payload = _read_json_body(handler, MAX_BODY) if body is None else body
        if not isinstance(payload, dict):
            raise ConfirmError('Send a JSON object.', status=400, reason='invalid_binding')
        binding = payload['binding'] if len(payload) == 1 and 'binding' in payload else payload
        issued = issue_token(binding)
    except ConfirmError as exc:
        handler.respond(exc.status, {'error': str(exc)})
    except (ValueError, UnicodeError, RecursionError):
        handler.respond(400, {'error': 'Invalid confirmation request.'})
    else:
        handler.respond(200, issued)


def friday_confirm_http(handler, body=None):
    """HTTP handler for POST /mobile/api/command/friday-confirm (Friday loopback token auth only)."""
    if not command_history.friday_authorized(handler):
        handler.respond(403, {'error': 'Friday access refused.'})
        return
    try:
        payload = _read_json_body(handler, MAX_BODY) if body is None else body
        if not isinstance(payload, dict):
            raise ConfirmError('Send a JSON object.', status=400, reason='invalid_binding')
        binding = payload['binding'] if len(payload) == 1 and 'binding' in payload else payload
        issued = issue_token(binding)
    except ConfirmError as exc:
        handler.respond(exc.status, {'error': str(exc)})
    except (ValueError, UnicodeError, RecursionError):
        handler.respond(400, {'error': 'Invalid confirmation request.'})
    else:
        handler.respond(200, issued)


def get(handler):
    """Dispatch GET requests handled by write_auth."""
    path = handler.path.split('?', 1)[0]
    if path == RECEIPT_PATH:
        get_receipt_http(handler)
    else:
        handler.respond(404, {'error': 'Not found'})


def post(handler, body=None):
    """Dispatch POST requests handled by write_auth."""
    path = handler.path.split('?', 1)[0]
    if path == RECORD_PATH:
        post_record_http(handler, body=body)
    elif path == CONFIRM_PATH:
        post_confirm_http(handler, body=body)
    else:
        handler.respond(404, {'error': 'Not found'})

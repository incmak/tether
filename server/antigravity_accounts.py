"""Detect Google account mismatches across running Antigravity tabs and explain model refusals.

Account identity prefers the non-screen channel: each running agy process holds an open file descriptor to its
own CLI log (`log/cli-*.log`), which records `applyAuthResult` and `Logging out current user`. The tmux start
header (`<email> (<plan>)`) is used as a fallback for the account and as the source of the plan name only when
the header parses cleanly without truncation. Raw email addresses never leave this module in warnings, caches,
logs or API replies.
"""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import threading
import time

import antigravity_models
import antigravity_provider
import paths
import procinfo


_PLANS_FILE = 'antigravity_plans.json'
_MAX_PLANS = 16
_PLAN_FRESH_SECONDS = 600
_LOG_HEAD_BYTES = 128 * 1024
_LOG_TAIL_BYTES = 512 * 1024
_LOG_FULL_BYTES = 1024 * 1024
_plan_lock = threading.Lock()

_ANSI = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)')
_EMAIL = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_APPLY_AUTH = re.compile(r'\bapplyAuthResult:\s*email=([^\s,]*),\s*authMethod=([^\s,]+)')
_OAUTH_OK = re.compile(r'\bOAuth:\s*authenticated successfully as\s+(\S+)')
_LOGOUT = re.compile(r'\bLogging out current user\b')
_HEADER_TITLE = re.compile(r'(?:^|\s)Antigravity CLI\s+\d+(?:\.\d+)+\s*$')
_LOGO_PREFIX = re.compile(r'^[ \t▀▄█▌▐░▒▓]+')
_HEADER_ACCOUNT = re.compile(
    r"^([A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)(.*)$"
)


def _default_root():
    return paths.HOME / '.gemini/antigravity-cli'


def _normalize_email(value):
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or any(ord(ch) < 32 for ch in cleaned) or not _EMAIL.fullmatch(cleaned):
        return None
    return cleaned.lower()


def _normalize_plan(value):
    if not isinstance(value, str):
        return None
    cleaned = ' '.join(value.split())
    if not cleaned or len(cleaned) > 120 or '@' in cleaned or any(ord(ch) < 32 for ch in cleaned):
        return None
    return cleaned


def _email_key(email):
    return sha256(email.encode('utf-8')).hexdigest()[:16]


def token_email(root=None):
    """Normalized lowercase email from antigravity-oauth-token, or None when missing/unreadable."""
    token_path = (Path(root) if root is not None else _default_root()) / 'antigravity-oauth-token'
    try:
        token = json.loads(token_path.read_text(encoding='utf-8'))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(token, dict):
        return None
    return _normalize_email(token.get('id_token_email'))


def _read_plans():
    try:
        raw = json.loads((paths.CACHE / _PLANS_FILE).read_text(encoding='utf-8'))
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(raw, dict):
        return {}
    result = {}
    for key, record in raw.items():
        if not isinstance(key, str) or not re.fullmatch(r'[0-9a-f]{16}', key) or not isinstance(record, dict):
            continue
        plan = _normalize_plan(record.get('plan'))
        stamp = record.get('at')
        if plan and type(stamp) in (int, float) and 0 <= stamp < float('inf'):
            result[key] = {'plan': plan, 'at': stamp}
    return result


def _write_plans(cache):
    paths.CACHE.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temp = tempfile.mkstemp(prefix=f'.{_PLANS_FILE}.', dir=paths.CACHE)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(cache, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, paths.CACHE / _PLANS_FILE)
    finally:
        Path(temp).unlink(missing_ok=True)


def _cached_plan_record(email):
    normalized = _normalize_email(email)
    if not normalized:
        return None
    with _plan_lock:
        return _read_plans().get(_email_key(normalized))


def cached_plan(email):
    """Look up the last known plan name for an email (keyed only by its hash)."""
    record = _cached_plan_record(email)
    return record['plan'] if record else None


def remember_plan(email, plan):
    """Store a plan name under a hash of the email so raw email addresses are never written to cache."""
    normalized = _normalize_email(email)
    clean_plan = _normalize_plan(plan)
    if not normalized or not clean_plan:
        return
    key = _email_key(normalized)
    now = time.time()
    with _plan_lock:
        cache = _read_plans()
        existing = cache.get(key)
        if existing and existing['plan'] == clean_plan and now - existing['at'] < _PLAN_FRESH_SECONDS:
            return
        cache[key] = {'plan': clean_plan, 'at': now}
        newest = sorted(cache, key=lambda item: cache[item]['at'])[-_MAX_PLANS:]
        try:
            _write_plans({item: cache[item] for item in newest})
        except OSError:
            pass


def _same_root(entry_root, target_root):
    if not entry_root:
        return True
    left, right = Path(entry_root), Path(target_root)
    if left == right:
        return True
    try:
        return left.resolve() == right.resolve()
    except (OSError, RuntimeError):
        return False


def _is_cli_log(path, root):
    if not path.is_absolute() or path.suffix != '.log' or not path.name.startswith('cli-'):
        return False
    return path.parent.name == 'log' and _same_root(path.parent.parent, root)


def _read_log_text(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                return None
            if info.st_size <= _LOG_FULL_BYTES:
                raw = stream.read()
            else:
                head = stream.read(_LOG_HEAD_BYTES)
                stream.seek(max(_LOG_HEAD_BYTES, info.st_size - _LOG_TAIL_BYTES))
                tail = stream.read(_LOG_TAIL_BYTES)
                # Drop any partial line at the seek boundary.
                _, _, tail = tail.partition(b'\n')
                raw = head + b'\n' + tail
    except OSError:
        return None
    return raw.decode('utf-8', errors='replace')


def parse_cli_log(text):
    """Return ('signed-in', email), ('signed-out', None), ('non-consumer', None), or None from agy's CLI log.

    Tracks the last auth event in the log so in-session /logout or re-login supersedes the startup account.
    """
    if not isinstance(text, str) or not text:
        return None
    state = None
    for line in text.splitlines():
        match = _APPLY_AUTH.search(line)
        if match:
            raw_email, method = match.group(1), match.group(2).strip().lower()
            if method != 'consumer':
                state = ('non-consumer', None)
                continue
            email = _normalize_email(raw_email)
            state = ('signed-in', email) if email else None
            continue
        if _LOGOUT.search(line):
            state = ('signed-out', None)
            continue
        oauth = _OAUTH_OK.search(line)
        if oauth and (state is None or state[0] != 'non-consumer'):
            email = _normalize_email(oauth.group(1))
            if email:
                state = ('signed-in', email)
    return state


def _log_account(pid, root):
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        targets = procinfo.resolved_fds(pid, Path(procinfo.ROOT))
    except OSError:
        return None
    logs = {target for target in targets if _is_cli_log(target, root)}
    if len(logs) != 1:
        return None
    text = _read_log_text(logs.pop())
    if text is None:
        return None
    return parse_cli_log(text)


def parse_start_header(screen):
    """Parse the last Antigravity start header (`<email>` or `<email> (<plan>)`) from a captured pane.

    Requires the Antigravity CLI version line accompanied by the block logo so quoted chat text is ignored.
    Refuses to guess truncated plan names (e.g. narrow panes cut off before the closing parenthesis).
    Returns (email, plan_or_None) or None.
    """
    if not isinstance(screen, str) or not screen:
        return None
    lines = [_ANSI.sub('', line) for line in screen.splitlines()]
    found = None
    for index, line in enumerate(lines):
        if not _HEADER_TITLE.search(line):
            continue
        window = lines[max(0, index - 6):index + 2]
        if not any('▄' in row and '▀' in row for row in window):
            continue
        if index + 1 >= len(lines):
            continue
        account_line = _LOGO_PREFIX.sub('', lines[index + 1]).strip()
        match = _HEADER_ACCOUNT.match(account_line)
        if not match:
            continue
        email = _normalize_email(match.group(1))
        if not email:
            continue
        rest = match.group(2).strip()
        if not rest:
            plan = None
        elif rest.startswith('('):
            if rest.endswith(')') and rest.count('(') == 1 and rest.count(')') == 1:
                plan = _normalize_plan(rest[1:-1])
            else:
                # Narrow terminal truncated the plan name before ')': keep the complete email, refuse to guess plan.
                plan = None
        else:
            continue
        found = (email, plan)
    return found


def _capture_pane(pane, run):
    if not isinstance(pane, str) or not re.fullmatch(r'%[0-9]+', pane):
        return None
    try:
        result = run([paths.TMUX, 'capture-pane', '-p', '-S', '-2000', '-t', pane],
                     capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return None
    if getattr(result, 'returncode', 1) != 0:
        return None
    return result.stdout if isinstance(result.stdout, str) else None


def tab_name(entry):
    return (entry.get('pane_name') or entry.get('agent_name') or entry.get('label')
            or entry.get('id') or 'Antigravity')


def tab_account(entry, *, run=subprocess.run, capture=None, root=None):
    """Read the Google account of one running Antigravity tab using the default shared token root.

    Returns {'email': str, 'plan': str | None, 'source': 'log' | 'header'} or None when not applicable
    (non-Google credential, isolated agy_root, sleeping, signed out) or unreadable.
    """
    if not isinstance(entry, dict) or entry.get('agent') != 'antigravity' or entry.get('sleeping'):
        return None
    if entry.get('agy_credential') is not None:
        return None
    target_root = Path(root) if root is not None else _default_root()
    if not _same_root(entry.get('agy_root'), target_root):
        return None

    def read_header():
        screen = capture(entry) if capture is not None else _capture_pane(entry.get('id'), run)
        return parse_start_header(screen) if screen else None

    log_state = _log_account(entry.get('owner_pid'), target_root)
    if log_state is not None:
        kind, email = log_state
        if kind != 'signed-in' or not email:
            return None
        record = _cached_plan_record(email)
        plan = record['plan'] if record else None
        fresh = record is not None and time.time() - record['at'] < _PLAN_FRESH_SECONDS
        if not fresh:
            header = read_header()
            if header and header[0] == email and header[1]:
                plan = header[1]
                remember_plan(email, plan)
        return {'email': email, 'plan': plan, 'source': 'log'}

    header = read_header()
    if header is None:
        return None
    email, plan = header
    if plan:
        remember_plan(email, plan)
    else:
        plan = cached_plan(email)
    return {'email': email, 'plan': plan, 'source': 'header'}


def _join_names(items):
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return f'{items[0]} and {items[1]}'
    return ', '.join(items[:-1]) + f' and {items[-1]}'


def _format_warning(mismatches, current_plan):
    if not mismatches:
        return None
    if len(mismatches) == 1:
        item = mismatches[0]
        tab_plan = item.get('plan')
        if tab_plan and current_plan:
            detail = f' ({tab_plan}; current sign-in is {current_plan})'
        elif tab_plan:
            detail = f' ({tab_plan})'
        elif current_plan:
            detail = f' (current sign-in is {current_plan})'
        else:
            detail = ''
        return (f'The Antigravity tab “{item["name"]}” runs on another Google account{detail}. '
                'Close it, or sign it in to the same account.')
    labels = [f'“{item["name"]}” ({item["plan"]})' if item.get('plan') else f'“{item["name"]}”' for item in mismatches]
    current_note = f' (current sign-in is {current_plan})' if current_plan else ''
    return (f'The Antigravity tabs {_join_names(labels)} run on another Google account{current_note}. '
            'Close them, or sign them in to the same account.')


def audit_accounts(entries, *, run=subprocess.run, capture=None, root=None):
    """Compare running Antigravity tabs against the shared OAuth token file.

    Returns {'current_plan': str | None, 'mismatches': list[dict], 'warning': str | None}.
    Never includes email addresses in its return value.
    """
    current = token_email(root)
    if not current:
        return {'current_plan': None, 'mismatches': [], 'warning': None}
    current_plan = cached_plan(current)
    mismatches = []
    for entry in entries or ():
        info = tab_account(entry, run=run, capture=capture, root=root)
        if info is None:
            continue
        if info['email'] == current:
            if info['plan'] and not current_plan:
                current_plan = info['plan']
            continue
        mismatches.append({'pane': entry.get('id'), 'name': tab_name(entry),
                           'plan': info['plan'], 'source': info['source']})
    return {'current_plan': current_plan, 'mismatches': mismatches,
            'warning': _format_warning(mismatches, current_plan)}


def mismatch_warning(entries, *, run=subprocess.run, capture=None, root=None):
    """Return one human-readable warning when any running Antigravity tab uses another Google account, else None."""
    return audit_accounts(entries, run=run, capture=capture, root=root)['warning']


def _format_models(rows):
    labels = [row.get('label') or row.get('id') for row in (rows or ())
              if isinstance(row, dict) and (row.get('label') or row.get('id'))]
    if not labels:
        return 'no models listed yet'
    if len(labels) <= 6:
        return ', '.join(labels)
    return ', '.join(labels[:4]) + f', … ({len(labels)} total)'


def model_refusal(model, rows, *, credential=None, entries=None, run=subprocess.run, capture=None, root=None,
                  changed=False):
    """Build an Antigravity model refusal naming what Tether saw (plan and model list) plus any account warning."""
    if not isinstance(model, str) or not model.strip():
        return 'Choose a model from the list.'
    display = antigravity_models.label_for(model) or model
    warning = None
    if credential == antigravity_provider.GEMINI_KEY:
        owner = 'the Gemini API key list'
    elif credential == antigravity_provider.VERTEX:
        owner = 'the Vertex AI list'
    else:
        if entries is not None:
            audit = audit_accounts(entries, run=run, capture=capture, root=root)
            current_plan, warning = audit['current_plan'], audit['warning']
        else:
            current_plan = cached_plan(token_email(root))
        owner = f"the {current_plan} account's list" if current_plan else "this account's list"
    prefix = 'The Antigravity sign-in changed: ' if changed else ''
    message = f'{prefix}{display} is not in {owner} ({_format_models(rows)}).'
    if warning:
        message = f'{message} {warning}'
    return message

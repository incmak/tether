"""Per-launch Antigravity hook and MCP folders bound to one Tether agent and conversation (B1427, B1439, B1446).

Antigravity CLI 1.5.30 rejects hooks in --settings, so Tether hands each agy tab
its own read-only folder via --add-dir containing .agents/hooks.json and (when
Tether's shared browser is available and not already configured with the matching
entry in <launch home>/.gemini/config/mcp_config.json) .agents/mcp_config.json.
Each folder lives under paths.agy_hooks() as pane-<digits>-<32hex> (dir 0500,
.agents 0500, hooks.json and mcp_config.json 0400), records its birth inode
identity at creation (both in @tether_agy_launch and in a private birth registry
under paths.CACHE), binds to the launched agy process (pid + start time) at launch
time (refusing every hook while that identity is unknown), binds to its first
conversation id, and verifies birth inodes before any cleanup chmod or unlink.
"""
from contextlib import ExitStack, contextmanager
import errno
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import shlex
import stat
import subprocess
import sys
import tempfile
import threading
import time

import file_lock
import paths
import procinfo

OPTION = '@tether_agy_launch'
PANE_RE = re.compile(r'^%([0-9]+)$')
NONCE_RE = re.compile(r'^[0-9a-f]{32}$')
DIR_RE = re.compile(r'^pane-([0-9]+)-([0-9a-f]{32})$')
CID_RE = re.compile(r'^[a-zA-Z0-9-]+$')
START_RE = re.compile(r'^[0-9]+(?:\.[0-9]{6})?$')
EVENTS = ('SessionStart', 'PreInvocation')
TIMEOUT = 5
HOOK_SCRIPT = Path(__file__).resolve().with_name('claude_hooks.py')
BROWSER_MCP_NAME = 'tether_browser'
BROWSER_MCP_SCRIPT = Path(__file__).resolve().with_name('agy_browser_mcp.py')
# Standard Playwright MCP browser tools to pre-allow in agy's settings.json (B1530).
# Workaround for agy CLI 1.5.32's two-stage confirmation hang (tool_confirmation_manager.go):
# pre-allowing stage 1 (McpTool) lets agy surface stage 2 (execute_url host approval) cleanly
# while keeping execute_url enforcement intact (verified live for both browser_navigate and
# browser_tabs action=new with url). Deliberately excludes every code-execution, host-file,
# and workspace-file-writing (filename) tool: browser_run_code_unsafe, browser_evaluate,
# browser_file_upload, browser_drop, browser_console_messages, browser_network_requests,
# browser_network_request, browser_take_screenshot, browser_snapshot, and browser_find.
BROWSER_MCP_ALLOW_TOOLS = (
    'browser_close',
    'browser_resize',
    'browser_handle_dialog',
    'browser_emulate_media',
    'browser_fill_form',
    'browser_press_key',
    'browser_type',
    'browser_navigate',
    'browser_navigate_back',
    'browser_click',
    'browser_drag',
    'browser_hover',
    'browser_select_option',
    'browser_tabs',
    'browser_wait_for',
)
BROWSER_MCP_ALLOW_RULES = tuple(f'mcp({BROWSER_MCP_NAME}/{tool})' for tool in BROWSER_MCP_ALLOW_TOOLS)
_BROWSER_MCP_WILDCARDS = frozenset({f'mcp({BROWSER_MCP_NAME}/*)', 'mcp(*)'})
_GLOBAL_MCP_TAIL = ('.gemini', 'config', 'mcp_config.json')
_AGY_SETTINGS_DIR_TAIL = ('.gemini', 'antigravity-cli')
_AGY_SETTINGS_NAME = 'settings.json'
_AGY_SETTINGS_BACKUP = 'settings.json.tether-bak'
_AGY_SETTINGS_LOCK_FILE = '.settings.json.tether-writer.lock'
_MAX_GLOBAL_MCP_BYTES = 1024 * 1024
_MAX_SETTINGS_BYTES = 4 * 1024 * 1024
_EXACT_BROWSER_MCP_KEYS = frozenset({'command', 'args'})
_SETTINGS_THREAD_LOCK = threading.Lock()
_UNSET = object()
_NO_SERVER_RE = re.compile(r'^no server running(?:\s+on\s+.+)?$', re.IGNORECASE)
_OPEN_DIR = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_NOFOLLOW', 0)
_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)
_OPEN_RO_FILE = os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | _NOFOLLOW
_MAX_ANCESTOR_DEPTH = 32
_SHELL_NAMES = frozenset({'sh', 'dash', 'bash', 'zsh', 'fish', 'ksh', 'csh', 'tcsh'})
_UNBOUND_REAP_GRACE = 5.0
_BIND_TIMEOUT = 3.0
_BIND_POLL = 0.025
_BIRTH_FILE = 'agy-hooks-birth.json'
_BIRTH_KEYS = ('dir_dev', 'dir_ino', 'agents_dev', 'agents_ino', 'hooks_dev', 'hooks_ino')
_PREPARED_SHELLS = {}  # str(launch_path) -> (pane_pid, pane_start) from prepare_launch


def _warn(message):
    """Best-effort stderr logging: a failing stderr write must never break a launch or close."""
    try:
        print(message, file=sys.stderr)
    except Exception:  # noqa: BLE001 - diagnostics must never escape
        pass


def parse_folder_name(name):
    """Return ('%N', nonce) for a Tether launch folder name, or None."""
    if not isinstance(name, str):
        return None
    match = DIR_RE.fullmatch(name)
    if not match:
        return None
    return f'%{match.group(1)}', match.group(2)


def _check_owned_dir(fd, path_label, *, allowed_uids=None):
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode):
        raise NotADirectoryError(f'Not a directory: {path_label}')
    uid = os.getuid()
    allowed = (uid,) if allowed_uids is None else allowed_uids
    if st.st_uid not in allowed:
        raise PermissionError(f'Directory not owned by current user: {path_label}')
    return st


def _trusted_parts(root):
    """Validate root lexically BEFORE any normalization: absolute path, no '.' or '..' components."""
    text = os.fspath(root)
    if not isinstance(text, str) or not text or not os.path.isabs(text) or '\x00' in text:
        raise ValueError(f'Hooks root must be absolute: {root}')
    raw_parts = [part for part in text.split('/') if part]
    if not raw_parts:
        raise ValueError('Hooks root cannot be /.')
    if any(part in ('.', '..') for part in raw_parts):
        raise ValueError(f'Hooks root must not contain relative components: {root}')
    if sys.platform == 'darwin' and raw_parts[0] in ('tmp', 'var'):
        raw_parts = ['private', *raw_parts]
    return Path('/' + '/'.join(raw_parts)), raw_parts


def _open_root(base=None, *, create=False):
    """Open paths.agy_hooks() safely from '/' with O_NOFOLLOW at every component.

    Rejects '..' and '.' before normalization, refuses any symlinked ancestor for both
    normal and Vertex environments, and never changes permissions on a redirected path.
    """
    raw_root = paths.agy_hooks() if base is None else base
    root, parts = _trusted_parts(raw_root)
    fd = os.open('/', _OPEN_DIR)
    try:
        slash_st = os.fstat(fd)
        if not stat.S_ISDIR(slash_st.st_mode):
            raise NotADirectoryError('Not a directory: /')
        uid = os.getuid()
        # Top-level system mounts (/tmp, /home) map host uid 0 to 65534 (overflowuid) inside Linux user namespaces.
        top_uids = (0, uid, 65534)
        ancestor_uids = (0, uid)
        last = len(parts) - 1
        for index, part in enumerate(parts):
            created_here = False
            try:
                next_fd = os.open(part, _OPEN_DIR, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(part, 0o700, dir_fd=fd)
                created_here = True
                next_fd = os.open(part, _OPEN_DIR, dir_fd=fd)
            os.close(fd)
            fd = next_fd
            allowed = None if (index == last or created_here) else (top_uids if index == 0 else ancestor_uids)
            st = _check_owned_dir(fd, part, allowed_uids=allowed)
            if index == 0 and st.st_uid == 65534 and (st.st_mode & 0o002) and not (st.st_mode & stat.S_ISVTX):
                raise PermissionError(f'Directory not owned by current user: {part}')
        if create:
            st = os.fstat(fd)
            if st.st_mode & 0o077:
                os.fchmod(fd, 0o700)
        return fd, root
    except BaseException:
        os.close(fd)
        raise


_LOCK_THREADS = threading.RLock()
_LOCK_DEPTH = 0


def _lock_path():
    paths.CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
    return paths.CACHE / 'agy-hooks.lock'


@contextmanager
def _hook_lock():
    """Reentrant thread + process exclusive lock for @tether_agy_launch and the birth registry."""
    global _LOCK_DEPTH
    with _LOCK_THREADS, ExitStack() as stack:
        if _LOCK_DEPTH == 0:
            stack.enter_context(file_lock.exclusive(_lock_path()))
        _LOCK_DEPTH += 1
        try:
            yield
        finally:
            _LOCK_DEPTH -= 1


def _birth_store_path():
    return paths.CACHE / _BIRTH_FILE


def _valid_birth(birth):
    if not isinstance(birth, dict):
        return False
    if not all(type(birth.get(key)) is int and birth[key] >= 0 for key in _BIRTH_KEYS):
        return False
    mcp_dev, mcp_ino = birth.get('mcp_dev'), birth.get('mcp_ino')
    if mcp_dev is None and mcp_ino is None:
        return True
    return type(mcp_dev) is int and mcp_dev >= 0 and type(mcp_ino) is int and mcp_ino >= 0


def _extract_birth(data):
    birth = {key: data[key] for key in _BIRTH_KEYS}
    if data.get('mcp_dev') is not None or data.get('mcp_ino') is not None:
        birth['mcp_dev'] = data['mcp_dev']
        birth['mcp_ino'] = data['mcp_ino']
    return birth


def _birth_key(base_st, name):
    return f'{base_st.st_dev}:{base_st.st_ino}:{name}'


def _read_birth_map():
    path = _birth_store_path()
    try:
        fd = os.open(path, _OPEN_RO_FILE)
    except FileNotFoundError:
        return {}
    except OSError:
        return {}
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return {}
        with os.fdopen(fd, 'r', encoding='utf-8') as stream:
            fd = -1
            data = json.load(stream)
    except (OSError, ValueError, RecursionError):
        return {}
    finally:
        if fd >= 0:
            os.close(fd)
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and _valid_birth(v)}


def _write_birth_map(entries):
    paths.CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = _birth_store_path()
    fd, tmp = tempfile.mkstemp(dir=paths.CACHE, prefix='.agy-birth-')
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            fd = -1
            json.dump(entries, stream, separators=(',', ':'), allow_nan=False)
            stream.flush()
        os.replace(tmp, target)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _save_birth(base_st, name, birth):
    try:
        with _hook_lock():
            entries = _read_birth_map()
            entries[_birth_key(base_st, name)] = dict(birth)
            _write_birth_map(entries)
    except OSError:
        pass


def _lookup_birth(base_st, name):
    try:
        with _hook_lock():
            return _read_birth_map().get(_birth_key(base_st, name))
    except OSError:
        return None


def _forget_birth(base_st, name):
    try:
        with _hook_lock():
            entries = _read_birth_map()
            if entries.pop(_birth_key(base_st, name), None) is not None:
                _write_birth_map(entries)
    except OSError:
        pass


def hook_command(launch_dir):
    """Canonical hook command written into a launch folder's .agents/hooks.json."""
    return shlex.join((paths.AGENT_PYTHON, str(HOOK_SCRIPT), 'agy', '--launch', str(launch_dir)))


def hooks_payload(launch_dir):
    """The .agents/hooks.json object for one per-launch folder."""
    command = hook_command(launch_dir)
    return {'tether': {event: [{'type': 'command', 'command': command, 'timeout': TIMEOUT}] for event in EVENTS}}


def _clean_abs_path(value):
    if not isinstance(value, (str, os.PathLike)):
        return None
    text = os.fspath(value)
    if (not isinstance(text, str) or not text or not os.path.isabs(text)
            or '\x00' in text or any(ord(ch) < 32 or ord(ch) == 127 for ch in text)):
        return None
    return text


def shared_browser_config():
    """Return (available, config_path) for Tether's live shared-browser CDP proxy.

    Requires an absolute server config path so the MCP launcher never falls back to child env.
    """
    try:
        import browser_cdp
        proxy = browser_cdp.PROXY
        if proxy is None or getattr(proxy, 'stopped', False) or getattr(proxy, 'owner', None) is not True:
            return False, None
        available, _ = proxy.availability()
        if not available:
            return False, None
        text = _clean_abs_path(getattr(proxy, 'config_path', None))
        if text is None:
            return False, None
        return True, Path(text)
    except Exception:  # noqa: BLE001 - browser lookup must never break an agy launch
        return False, None


def shared_browser_available():
    """True when Tether's shared-browser CDP proxy is running, owned by this server, and available."""
    return shared_browser_config()[0]


def mcp_payload(config_path):
    """The .agents/mcp_config.json object for one per-launch folder.

    Contains no credentials: agy_browser_mcp.py runs under isolated Python (-I),
    resolves and proves Tether's live shared-browser CDP endpoint from the explicit
    absolute server config path, strips inherited PLAYWRIGHT_MCP_* variables, and
    injects PLAYWRIGHT_MCP_CDP_ENDPOINT only into the Playwright child environment.
    """
    text = _clean_abs_path(config_path)
    if text is None:
        raise ValueError('Invalid shared browser config path.')
    return {
        'mcpServers': {
            BROWSER_MCP_NAME: {
                'command': paths.AGENT_PYTHON,
                'args': ['-I', str(BROWSER_MCP_SCRIPT), '--config', text],
            }
        }
    }


def global_mcp_config_path(home=None):
    """Path to Antigravity's global MCP config for one launch HOME (never written by Tether)."""
    base = paths.HOME if home is None else Path(home)
    return base.joinpath(*_GLOBAL_MCP_TAIL)


def _no_duplicate_keys(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f'Duplicate JSON key: {key}')
        obj[key] = value
    return obj


def _reject_json_constant(token):
    raise ValueError(f'Invalid JSON constant: {token}')


def _parse_finite_float(token):
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f'Non-finite JSON number: {token}')
    return value


def _open_global_mcp_file(path, *, owned_from=None):
    """Open path read-only walking every component from '/' with O_NOFOLLOW via dir_fd.

    Rejects relative paths, '.'/'..' components, control characters, and any symlink
    along the launch home, .gemini, config, or mcp_config.json itself. Returns an open
    regular file descriptor owned by the current user, or None on any refusal.
    """
    text = _clean_abs_path(path)
    if text is None:
        return None
    raw_parts = [part for part in text.split('/') if part]
    if not raw_parts or any(part in ('.', '..') for part in raw_parts):
        return None
    parts = list(raw_parts)
    min_owned = owned_from
    if sys.platform == 'darwin' and parts[0] in ('tmp', 'var'):
        parts.insert(0, 'private')
        if min_owned is not None:
            min_owned += 1
    dir_parts, filename = parts[:-1], parts[-1]
    uid = os.getuid()
    top_uids = (0, uid, 65534)
    ancestor_uids = (0, uid)
    fd = -1
    try:
        fd = os.open('/', _OPEN_DIR)
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            return None
        for index, part in enumerate(dir_parts):
            next_fd = os.open(part, _OPEN_DIR, dir_fd=fd)
            os.close(fd)
            fd = next_fd
            st = os.fstat(fd)
            if not stat.S_ISDIR(st.st_mode):
                return None
            if min_owned is not None and index >= min_owned:
                allowed = (uid,)
            elif index == 0:
                allowed = top_uids
            else:
                allowed = ancestor_uids
            if st.st_uid not in allowed:
                return None
            if index == 0 and st.st_uid == 65534 and (st.st_mode & 0o002) and not (st.st_mode & stat.S_ISVTX):
                return None
        file_fd = os.open(filename, _OPEN_RO_FILE, dir_fd=fd)
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    try:
        st = os.fstat(file_fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != uid or st.st_size > _MAX_GLOBAL_MCP_BYTES:
            os.close(file_fd)
            return None
        return file_fd
    except OSError:
        os.close(file_fd)
        return None


def _read_global_mcp_config(path, *, owned_from=None):
    fd = _open_global_mcp_file(path, owned_from=owned_from)
    if fd is None:
        return None
    try:
        with os.fdopen(fd, 'rb') as stream:
            fd = -1
            raw = stream.read(_MAX_GLOBAL_MCP_BYTES + 1)
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > _MAX_GLOBAL_MCP_BYTES:
        return None
    try:
        data = json.loads(
            raw.decode('utf-8'),
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_json_constant,
            parse_float=_parse_finite_float,
        )
    except (ValueError, UnicodeError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def has_matching_global_browser_mcp(config_path, *, home=None, global_mcp_config=None):
    """True iff Antigravity's global mcp_config.json is certain to load the exact expected
    tether_browser server (B1446). Read-only and strictly fail-closed:
    - Walks every path component with O_NOFOLLOW via dir_fd (no symlinked home/.gemini/config/file).
    - Strict JSON rejecting NaN/Infinity and duplicate keys at every level.
    - Exact 'mcpServers' key (no case-insensitive duplicate) with all object entries.
    - Exact 'tether_browser' key with no other key in mcpServers matching case-insensitively.
    - The 'tether_browser' entry has ONLY the exact case-sensitive keys 'command' and 'args',
      matching mcp_payload(config_path) identically.
    """
    try:
        expected = mcp_payload(config_path)['mcpServers'][BROWSER_MCP_NAME]
    except ValueError:
        return False
    if global_mcp_config is None:
        base = paths.HOME if home is None else Path(home)
        base_text = _clean_abs_path(base)
        if base_text is None:
            return False
        base_parts = [part for part in base_text.split('/') if part]
        if not base_parts or any(part in ('.', '..') for part in base_parts):
            return False
        target = Path(base_text).joinpath(*_GLOBAL_MCP_TAIL)
        owned_from = len(base_parts) - 1
    else:
        target = global_mcp_config
        owned_from = None
    data = _read_global_mcp_config(target, owned_from=owned_from)
    if data is None:
        return False
    if [key for key in data if key.casefold() == 'mcpservers'] != ['mcpServers']:
        return False
    servers = data.get('mcpServers')
    if not isinstance(servers, dict):
        return False
    if not all(isinstance(val, dict) for val in servers.values()):
        return False
    if [key for key in servers if key.casefold() == BROWSER_MCP_NAME.casefold()] != [BROWSER_MCP_NAME]:
        return False
    entry = servers[BROWSER_MCP_NAME]
    if set(entry.keys()) != _EXACT_BROWSER_MCP_KEYS:
        return False
    command = entry['command']
    args = entry['args']
    if type(command) is not str or command != expected['command']:
        return False
    if type(args) is not list or not all(type(item) is str for item in args):
        return False
    return args == expected['args']


def _write_all_fd(fd, raw):
    view = memoryview(raw)
    written = 0
    while written < len(raw):
        chunk = os.write(fd, view[written:])
        if chunk <= 0:
            raise OSError('Short write to settings file.')
        written += chunk


def _open_agy_settings_dir(home=None, *, create_dir=True):
    """Open <home>/.gemini/antigravity-cli safely from '/' with O_NOFOLLOW at every component.

    Never creates <home> itself and never follows symlinks along <home>, .gemini, or
    antigravity-cli. Returns an open directory fd owned by the current user, or None.
    """
    base = paths.HOME if home is None else Path(home)
    base_text = _clean_abs_path(base)
    if base_text is None:
        return None
    raw_parts = [part for part in base_text.split('/') if part]
    if not raw_parts or any(part in ('.', '..') for part in raw_parts):
        return None
    home_parts = list(raw_parts)
    min_owned = len(home_parts) - 1
    if sys.platform == 'darwin' and home_parts[0] in ('tmp', 'var'):
        home_parts.insert(0, 'private')
        min_owned += 1
    uid = os.getuid()
    top_uids = (0, uid, 65534)
    ancestor_uids = (0, uid)
    fd = -1
    try:
        fd = os.open('/', _OPEN_DIR)
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            return None
        for index, part in enumerate(home_parts):
            next_fd = os.open(part, _OPEN_DIR, dir_fd=fd)
            os.close(fd)
            fd = next_fd
            st = os.fstat(fd)
            if not stat.S_ISDIR(st.st_mode):
                return None
            if index >= min_owned:
                allowed = (uid,)
            elif index == 0:
                allowed = top_uids
            else:
                allowed = ancestor_uids
            if st.st_uid not in allowed:
                return None
            if index == 0 and st.st_uid == 65534 and (st.st_mode & 0o002) and not (st.st_mode & stat.S_ISVTX):
                return None
        for part in _AGY_SETTINGS_DIR_TAIL:
            try:
                next_fd = os.open(part, _OPEN_DIR, dir_fd=fd)
            except FileNotFoundError:
                if not create_dir:
                    return None
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                next_fd = os.open(part, _OPEN_DIR, dir_fd=fd)
            os.close(fd)
            fd = next_fd
            st = os.fstat(fd)
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
                return None
        result = fd
        fd = -1
        return result
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)


def _permission_rule_list(perms, key):
    """Return validated list of permission rule strings for key, or None on malformed data."""
    matches = [k for k in perms if k.casefold() == key]
    if not matches:
        return []
    if matches != [key]:
        return None
    value = perms[key]
    if value is None:
        return []
    if not isinstance(value, list) or not all(type(item) is str for item in value):
        return None
    return value


def ensure_browser_permissions(home=None, *, create_dir=True):
    """Pre-allow Tether's safe tether_browser MCP tools in <home>/.gemini/antigravity-cli/settings.json.

    B1530: In Antigravity CLI 1.5.32 default (non-auto) mode, URL-bearing Playwright MCP calls require
    stage-1 McpTool approval followed by stage-2 execute_url host approval on the same step index,
    and agy's TUI (tool_confirmation_manager.go) hangs on the second prompt. Pre-allowing the safe
    tether_browser MCP tools skips stage 1 while preserving execute_url host prompts.

    Fail-closed and idempotent:
    - Walks every component from '/' with O_NOFOLLOW (never follows symlinks).
    - Serializes writes with .settings.json.tether-writer.lock (0200).
    - Preserves all other settings keys and existing permissions.allow/deny/ask entries.
    - Never overrides explicit deny/ask entries (per-tool or wildcard) and never duplicates wildcard allow.
      agy itself decides Deny > Ask > Allow (antigravity.google/docs/cli/permissions), so an entry that this code
      does not recognize, for example with other spacing, still wins over the added allow rule.
    - A deleted allow rule comes back at the next launch. To opt out, add a deny or ask entry for the tool.
    - The rules stay when the shared browser is turned off. They name only Tether's own server.
    - Backs up an existing settings.json once to settings.json.tether-bak (O_CREAT|O_EXCL) before writing.
    - agy does not take the writer lock. Compares the file just before the replace and starts again once when agy
      wrote it meanwhile.
    Returns True only when settings.json was updated. A refusal logs one line with its reason.
    """
    dir_fd = _open_agy_settings_dir(home, create_dir=create_dir)
    if dir_fd is None:
        if create_dir:
            _warn('agy_hooks: browser permissions not added: the settings folder is a symlink, not yours or not readable')
        return False
    try:
        with _SETTINGS_THREAD_LOCK, file_lock.exclusive(_AGY_SETTINGS_LOCK_FILE, legacy=False, dir_fd=dir_fd):
            for _attempt in range(2):
                try:
                    return _add_browser_permissions(dir_fd)
                except _SettingsChanged:
                    continue
            raise _SettingsRefused('settings.json changed during the update')
    except _SettingsRefused as exc:
        _warn(f'agy_hooks: browser permissions not added: {exc}')
        return False
    except OSError as exc:
        _warn(f'agy_hooks: browser permissions not added: {type(exc).__name__} {errno.errorcode.get(exc.errno, "")}'.rstrip())
        return False
    finally:
        os.close(dir_fd)


class _SettingsRefused(Exception):
    """settings.json is not safe to change. The text is the reason and never quotes the file."""


class _SettingsChanged(Exception):
    """Another program wrote settings.json after this code read it."""


def _settings_version(dir_fd):
    try:
        st = os.stat(_AGY_SETTINGS_NAME, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def _add_browser_permissions(dir_fd):
    uid = os.getuid()
    read_version = _settings_version(dir_fd)
    original = None
    mode = 0o600
    file_fd = -1
    try:
        file_fd = os.open(_AGY_SETTINGS_NAME, _OPEN_RO_FILE, dir_fd=dir_fd)
    except FileNotFoundError:
        data = {}
    else:
        try:
            st = os.fstat(file_fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != uid or st.st_size > _MAX_SETTINGS_BYTES:
                raise _SettingsRefused('settings.json is not your own regular file, or it is too large')
            mode = stat.S_IMODE(st.st_mode)
            with os.fdopen(file_fd, 'rb') as stream:
                file_fd = -1
                original = stream.read(_MAX_SETTINGS_BYTES + 1)
        finally:
            if file_fd >= 0:
                os.close(file_fd)
        if len(original) > _MAX_SETTINGS_BYTES:
            raise _SettingsRefused('settings.json is too large')
        try:
            data = json.loads(
                original.decode('utf-8'),
                object_pairs_hook=_no_duplicate_keys,
                parse_constant=_reject_json_constant,
                parse_float=_parse_finite_float,
            )
        except (ValueError, UnicodeError, RecursionError):
            raise _SettingsRefused('settings.json is not valid JSON') from None
        if not isinstance(data, dict):
            raise _SettingsRefused('settings.json is not a JSON object')

    perm_keys = [k for k in data if k.casefold() == 'permissions']
    if not perm_keys:
        perms = {}
    elif perm_keys == ['permissions']:
        raw_perms = data['permissions']
        if raw_perms is None:
            perms = {}
        elif isinstance(raw_perms, dict):
            perms = raw_perms
        else:
            raise _SettingsRefused('"permissions" is not an object')
    else:
        raise _SettingsRefused('"permissions" has another spelling')

    allow = _permission_rule_list(perms, 'allow')
    deny = _permission_rule_list(perms, 'deny')
    ask = _permission_rule_list(perms, 'ask')
    if allow is None or deny is None or ask is None:
        raise _SettingsRefused('a permission list is not a list of strings')

    allow_set = {rule.strip() for rule in allow}
    blocked_set = {rule.strip() for rule in deny} | {rule.strip() for rule in ask}
    if blocked_set & _BROWSER_MCP_WILDCARDS:
        raise _SettingsRefused('a deny or ask entry covers every tool')
    if allow_set & _BROWSER_MCP_WILDCARDS:
        return False  # already allowed
    to_add = [rule for rule in BROWSER_MCP_ALLOW_RULES if rule not in allow_set and rule not in blocked_set]
    if not to_add:
        return False

    updated_perms = dict(perms)
    updated_perms['allow'] = [*allow, *to_add]
    updated = dict(data)
    updated['permissions'] = updated_perms
    encoded = (json.dumps(updated, indent=2, ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8')

    if original is not None:
        try:
            bak_fd = os.open(
                _AGY_SETTINGS_BACKUP,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW,
                mode,
                dir_fd=dir_fd,
            )
        except FileExistsError:
            pass
        else:
            try:
                os.fchmod(bak_fd, mode)
                _write_all_fd(bak_fd, original)
                os.fsync(bak_fd)
            except BaseException:
                try:
                    os.unlink(_AGY_SETTINGS_BACKUP, dir_fd=dir_fd)
                except OSError:
                    pass
                raise
            finally:
                os.close(bak_fd)

    tmp_name = f'.{_AGY_SETTINGS_NAME}.{secrets.token_hex(8)}.tmp'
    tmp_fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, mode, dir_fd=dir_fd)
    replaced = False
    try:
        try:
            os.fchmod(tmp_fd, mode)
            _write_all_fd(tmp_fd, encoded)
            os.fsync(tmp_fd)
        finally:
            os.close(tmp_fd)
        if _settings_version(dir_fd) != read_version:
            raise _SettingsChanged
        os.replace(tmp_name, _AGY_SETTINGS_NAME, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        replaced = True
    finally:
        if not replaced:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
    return True


def _write_readonly_json(agents_fd, filename, payload, partial_birth, dev_key, ino_key):
    raw = (json.dumps(payload, indent=2, allow_nan=False) + '\n').encode('utf-8')
    fd = os.open(filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600, dir_fd=agents_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f'{filename} is not a regular file')
        if st.st_uid != os.getuid():
            raise PermissionError(f'{filename} not owned by current user')
        partial_birth[dev_key] = st.st_dev
        partial_birth[ino_key] = st.st_ino
        view = memoryview(raw)
        written = 0
        while written < len(raw):
            written += os.write(fd, view[written:])
        os.fchmod(fd, 0o400)
    finally:
        os.close(fd)


def _remove_one(base_fd, name, expected_birth=None, *, partial=False):
    """Safely remove one pane-<digits>-<nonce> folder ONLY after verifying its recorded birth identity.

    Never chmods, unlinks, or rmdirs a directory or file whose (st_dev, st_ino) does not
    match expected_birth. When expected_birth is None, looks up the birth registry; if no
    birth identity is recorded, leaves the directory untouched.
    """
    if not DIR_RE.fullmatch(name):
        return False
    base_st = os.fstat(base_fd)
    birth = expected_birth if expected_birth is not None else _lookup_birth(base_st, name)
    if not isinstance(birth, dict):
        return False
    if not partial and not _valid_birth(birth):
        return False
    if partial and not (type(birth.get('dir_dev')) is int and type(birth.get('dir_ino')) is int):
        return False
    try:
        launch_fd = os.open(name, _OPEN_DIR, dir_fd=base_fd)
    except FileNotFoundError:
        _forget_birth(base_st, name)
        return False
    agents_fd = None
    has_hooks = False
    has_mcp = False
    try:
        lst = _check_owned_dir(launch_fd, name)
        if (lst.st_dev, lst.st_ino) != (birth['dir_dev'], birth['dir_ino']):
            return False
        # Verify .agents, hooks.json, and optional mcp_config.json inodes BEFORE any chmod or unlink!
        try:
            agents_fd = os.open('.agents', _OPEN_DIR, dir_fd=launch_fd)
        except FileNotFoundError:
            agents_fd = None
        if agents_fd is not None:
            ast = _check_owned_dir(agents_fd, f'{name}/.agents')
            if (ast.st_dev, ast.st_ino) != (birth.get('agents_dev'), birth.get('agents_ino')):
                return False
            try:
                hooks_fd = os.open('hooks.json', _OPEN_RO_FILE, dir_fd=agents_fd)
            except FileNotFoundError:
                hooks_fd = None
            if hooks_fd is not None:
                try:
                    hst = os.fstat(hooks_fd)
                    if (not stat.S_ISREG(hst.st_mode) or hst.st_uid != os.getuid()
                            or (hst.st_dev, hst.st_ino) != (birth.get('hooks_dev'), birth.get('hooks_ino'))):
                        return False
                    has_hooks = True
                finally:
                    os.close(hooks_fd)
            try:
                mcp_fd = os.open('mcp_config.json', _OPEN_RO_FILE, dir_fd=agents_fd)
            except FileNotFoundError:
                mcp_fd = None
            if mcp_fd is not None:
                try:
                    mst = os.fstat(mcp_fd)
                    if (not stat.S_ISREG(mst.st_mode) or mst.st_uid != os.getuid()
                            or (mst.st_dev, mst.st_ino) != (birth.get('mcp_dev'), birth.get('mcp_ino'))):
                        return False
                    has_mcp = True
                finally:
                    os.close(mcp_fd)
        elif not partial:
            return False

        # All existing objects match the recorded birth identity: now chmod and remove.
        if agents_fd is not None:
            os.fchmod(agents_fd, 0o700)
            if has_hooks:
                try:
                    os.unlink('hooks.json', dir_fd=agents_fd)
                except FileNotFoundError:
                    pass
            if has_mcp:
                try:
                    os.unlink('mcp_config.json', dir_fd=agents_fd)
                except FileNotFoundError:
                    pass
            os.close(agents_fd)
            agents_fd = None
        os.fchmod(launch_fd, 0o700)
        try:
            os.rmdir('.agents', dir_fd=launch_fd)
        except FileNotFoundError:
            pass
    finally:
        if agents_fd is not None:
            os.close(agents_fd)
        os.close(launch_fd)
    try:
        os.rmdir(name, dir_fd=base_fd)
    except FileNotFoundError:
        _forget_birth(base_st, name)
        return False
    _forget_birth(base_st, name)
    return True


def create_launch_dir(pane, *, base=None, nonce=None, include_browser_mcp=False, browser_config_path=None):
    """Create a read-only (0500/0400) per-launch folder bound to pane + nonce.

    Always writes .agents/hooks.json. When include_browser_mcp is true, also writes
    a credential-free .agents/mcp_config.json invoking agy_browser_mcp.py, which
    resolves and proves Tether's live shared-browser endpoint at MCP startup.
    Returns (launch_path, nonce, birth) where birth holds the exact (dev, ino) captured
    from the open descriptors at creation time.
    """
    match = PANE_RE.fullmatch(pane) if isinstance(pane, str) else None
    if not match:
        raise ValueError(f'Invalid pane id: {pane!r}')
    if nonce is None:
        nonce = secrets.token_hex(16)
    elif not isinstance(nonce, str) or not NONCE_RE.fullmatch(nonce):
        raise ValueError('Invalid launch nonce.')
    mcp_data = mcp_payload(config_path=browser_config_path) if include_browser_mcp else None
    base_fd, root = _open_root(base, create=True)
    base_st = os.fstat(base_fd)
    folder_name = f'pane-{match.group(1)}-{nonce}'
    launch_path = root / folder_name
    partial_birth = {}
    try:
        os.mkdir(folder_name, 0o700, dir_fd=base_fd)
        launch_fd = os.open(folder_name, _OPEN_DIR, dir_fd=base_fd)
        try:
            dir_st = _check_owned_dir(launch_fd, launch_path)
            partial_birth['dir_dev'] = dir_st.st_dev
            partial_birth['dir_ino'] = dir_st.st_ino
            os.mkdir('.agents', 0o700, dir_fd=launch_fd)
            agents_fd = os.open('.agents', _OPEN_DIR, dir_fd=launch_fd)
            try:
                agents_st = _check_owned_dir(agents_fd, launch_path / '.agents')
                partial_birth['agents_dev'] = agents_st.st_dev
                partial_birth['agents_ino'] = agents_st.st_ino
                _write_readonly_json(agents_fd, 'hooks.json', hooks_payload(launch_path),
                                     partial_birth, 'hooks_dev', 'hooks_ino')
                if mcp_data is not None:
                    _write_readonly_json(agents_fd, 'mcp_config.json', mcp_data,
                                         partial_birth, 'mcp_dev', 'mcp_ino')
                os.fchmod(agents_fd, 0o500)
            finally:
                os.close(agents_fd)
            os.fchmod(launch_fd, 0o500)
        finally:
            os.close(launch_fd)
        birth = _extract_birth(partial_birth)
        _save_birth(base_st, folder_name, birth)
        return launch_path, nonce, birth
    except BaseException:
        if partial_birth:
            try:
                _remove_one(base_fd, folder_name, partial_birth, partial=True)
            except OSError:
                pass
        raise
    finally:
        os.close(base_fd)


def _valid_pid_start(pid, start):
    return (type(pid) is int and pid > 1 and isinstance(start, str)
            and START_RE.fullmatch(start) is not None)


def _parse_record(raw):
    """Parse and validate a @tether_agy_launch JSON record, or return None."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    nonce = data.get('nonce')
    if not isinstance(nonce, str) or not NONCE_RE.fullmatch(nonce):
        return None
    if not _valid_birth(data):
        return None
    pane_pid, pane_start = data.get('pane_pid'), data.get('pane_start')
    if pane_pid is not None or pane_start is not None:
        if not _valid_pid_start(pane_pid, pane_start):
            return None
    agy_pid, agy_start = data.get('agy_pid'), data.get('agy_start')
    if agy_pid is not None or agy_start is not None:
        if not _valid_pid_start(agy_pid, agy_start):
            return None
    cid = data.get('conversation_id')
    if cid is not None:
        if agy_pid is None or not isinstance(cid, str) or not CID_RE.fullmatch(cid):
            return None
    return data


def _serialize_record(record):
    return json.dumps(record, separators=(',', ':'), allow_nan=False)


def _pane_shell_identity(pane, run):
    """Return (pane_pid, pane_start) for a live tmux pane, or (None, None) when unavailable."""
    result = run([paths.TMUX, 'display-message', '-p', '-t', pane, '#{pane_id}\t#{pane_pid}'],
                 capture_output=True, text=True, timeout=5)
    rc = getattr(result, 'returncode', 0)
    if isinstance(rc, int) and rc != 0:
        raise RuntimeError(f'tmux display-message exited {rc}')
    out = getattr(result, 'stdout', '')
    if not isinstance(out, str) or '\t' not in out:
        return None, None
    fields = out.rstrip('\r\n').split('\t')
    if len(fields) != 2 or not PANE_RE.fullmatch(fields[0]):
        return None, None
    found, pid_s = fields
    if found != pane or not pid_s.isdigit():
        raise RuntimeError(f'unexpected pane identity for {pane}')
    pane_pid = int(pid_s)
    try:
        pane_start = procinfo.start_ticks(pane_pid)
    except OSError:
        return None, None
    if not _valid_pid_start(pane_pid, pane_start):
        return None, None
    return pane_pid, pane_start


def _process_alive(pid, start):
    """True only when pid is currently alive with the exact recorded start time."""
    if not _valid_pid_start(pid, start):
        return False
    try:
        return procinfo.start_ticks(pid) == start
    except OSError:
        return False


def _argv_has_launch_dir(argv, launch_dir, *, allow_gemini_wrapper=False):
    """True when decoded argv carries --add-dir pointing at launch_dir."""
    if not argv:
        return False
    base = os.path.basename(argv[0])
    if base in _SHELL_NAMES:
        if not (allow_gemini_wrapper and len(argv) >= 2 and os.path.basename(argv[1]) == 'agy_gemini.sh'):
            return False
    if any(os.path.basename(arg) == HOOK_SCRIPT.name for arg in argv[1:3]):
        return False
    target = os.path.normpath(launch_dir)
    i = 1
    while i < len(argv):
        arg = argv[i]
        if arg == '--':
            break
        if arg == '--add-dir' and i + 1 < len(argv):
            if os.path.normpath(argv[i + 1]) == target:
                return True
            i += 2
            continue
        if arg.startswith('--add-dir='):
            if os.path.normpath(arg.split('=', 1)[1]) == target:
                return True
        i += 1
    return False


def _read_ancestor_chain(start_pid=None):
    """List of (pid, ppid, start_ticks, decoded_argv) walking upward from start_pid (default: parent)."""
    pid = os.getppid() if start_pid is None else start_pid
    chain = []
    seen = set()
    parents = procinfo.darwin_parents(1) if procinfo.DARWIN else None
    for _ in range(_MAX_ANCESTOR_DEPTH):
        if pid <= 1 or pid in seen:
            break
        seen.add(pid)
        try:
            if procinfo.DARWIN:
                ppid = parents.get(pid, 0)
                started = procinfo.start_ticks(pid)
            else:
                fields = procinfo.stat_fields(pid)
                ppid, started = int(fields[1]), fields[19]
            argv = [arg.decode(errors='replace') for arg in procinfo.argv(pid)]
        except (OSError, ValueError, IndexError):
            break
        chain.append((pid, ppid, started, argv))
        pid = ppid
    return chain


def _invoking_agy(launch_dir, pane_pid=None, pane_start=None, *, chain=None):
    """Identify the live agy ancestor (pid, start_ticks) that spawned this hook under pane_pid."""
    ancestors = _read_ancestor_chain() if chain is None else chain
    if not ancestors:
        return None
    if pane_pid is not None:
        pane_index = next(
            (idx for idx, (pid, _, st, _) in enumerate(ancestors) if pid == pane_pid and st == pane_start),
            None,
        )
        if pane_index is None:
            return None
        candidates = ancestors[:pane_index]
    else:
        candidates = ancestors
    for pid, _, started, argv in candidates:
        if _valid_pid_start(pid, started) and _argv_has_launch_dir(argv, launch_dir):
            return pid, started
    return None


def _process_table():
    """(pid -> parent, pid -> start ticks) of every process. Darwin gives no start ticks here."""
    if procinfo.DARWIN:
        return procinfo.darwin_parents(1), {}
    parents, starts = {}, {}
    for pid in procinfo.pids():
        try:
            fields = procinfo.stat_fields(pid)
            parents[pid] = int(fields[1])
            starts[pid] = fields[19]
        except (OSError, ValueError, IndexError):
            continue
    return parents, starts


def _find_launched_process(pane_pid, pane_start, launch_dir, table=None):
    """Find the live child/descendant (pid, start_ticks) under pane_pid carrying --add-dir launch_dir."""
    if not _valid_pid_start(pane_pid, pane_start) or not _process_alive(pane_pid, pane_start):
        return None
    try:
        parents, starts = _process_table() if table is None else table
    except (OSError, subprocess.SubprocessError):
        return None
    children = {}
    for pid, ppid in parents.items():
        children.setdefault(ppid, []).append(pid)
    # BFS from pane_pid so the outermost launched process (agy / agy_vertex.py / agy_gemini.sh) is found first.
    queue = list(children.get(pane_pid, ()))
    visited = set()
    while queue:
        pid = queue.pop(0)
        if pid in visited:
            continue
        visited.add(pid)
        try:
            argv = [arg.decode(errors='replace') for arg in procinfo.argv(pid)]
        except OSError:
            argv = []
        if _argv_has_launch_dir(argv, launch_dir, allow_gemini_wrapper=True):
            try:
                started = starts[pid] if pid in starts else procinfo.start_ticks(pid)
            except OSError:
                started = ''
            if _valid_pid_start(pid, started):
                return pid, started
        queue.extend(children.get(pid, ()))
    return None


def _pane_has_launch_process(pane_pid, pane_start, launch_dir):
    return _find_launched_process(pane_pid, pane_start, launch_dir) is not None


def remove_pane(pane, *, base=None):
    """Remove all birth-verified launch folders belonging to pane. Returns the number removed."""
    if not isinstance(pane, str) or not PANE_RE.fullmatch(pane):
        return 0
    try:
        base_fd, _ = _open_root(base, create=False)
    except (FileNotFoundError, OSError, ValueError):
        return 0
    removed = 0
    try:
        for name in os.listdir(base_fd):
            parsed = parse_folder_name(name)
            if parsed is not None and parsed[0] == pane:
                try:
                    if _remove_one(base_fd, name):
                        removed += 1
                except OSError:
                    pass
    finally:
        os.close(base_fd)
    return removed


def clear_launch(pane, run=None, *, base=None, only_if_present=False):
    """Remove launch folders for pane and clear its @tether_agy_launch option. Never raises."""
    removed = 0
    try:
        removed = remove_pane(pane, base=base)
    except Exception as exc:  # noqa: BLE001 - hook cleanup must never break any launch or close
        _warn(f'agy_hooks: could not remove launch folder for {pane}: {exc}')
    if run is not None and isinstance(pane, str) and PANE_RE.fullmatch(pane):
        if not only_if_present or removed:
            try:
                run([paths.TMUX, 'set-option', '-p', '-u', '-t', pane, OPTION],
                    capture_output=True, text=True, timeout=5)
            except Exception as exc:  # noqa: BLE001 - hook cleanup must never break any launch or close
                _warn(f'agy_hooks: could not unset {OPTION} for {pane}: {exc}')
    return removed


def prepare_launch(pane, run=subprocess.run, *, base=None, include_browser_mcp=_UNSET, browser_config_path=None,
                   home=None, global_mcp_config=None):
    """Create a per-launch hooks (+ optional shared-browser MCP) folder for pane and bind its birth identity.

    When include_browser_mcp is omitted and <home>/.gemini/config/mcp_config.json already defines
    a matching enabled tether_browser entry (B1446), omits the duplicate per-launch mcp_config.json.
    Never raises: on any error, logs best-effort, cleans up safely, and returns None so the
    launch proceeds without hooks rather than failing the tab.
    """
    if not isinstance(pane, str) or not PANE_RE.fullmatch(pane):
        return None
    try:
        pane_pid, pane_start = _pane_shell_identity(pane, run)
    except Exception as exc:  # noqa: BLE001 - hook setup must never break a launch
        _warn(f'agy_hooks: could not read pane identity for {pane}: {exc}')
        return None
    browser_mcp_active = False
    if include_browser_mcp is _UNSET:
        want_mcp, detected_cfg = shared_browser_config()
        cfg_path = detected_cfg if browser_config_path is None else browser_config_path
        if want_mcp and _clean_abs_path(cfg_path) is not None:
            browser_mcp_active = True
            if has_matching_global_browser_mcp(cfg_path, home=home, global_mcp_config=global_mcp_config):
                want_mcp = False
                cfg_path = None
    else:
        want_mcp = bool(include_browser_mcp)
        cfg_path = browser_config_path
        browser_mcp_active = want_mcp and _clean_abs_path(cfg_path) is not None
    if want_mcp and _clean_abs_path(cfg_path) is None:
        want_mcp = False
        cfg_path = None
    if browser_mcp_active:
        try:
            ensure_browser_permissions(home=home)
        except Exception as exc:  # noqa: BLE001 - settings update must never break a launch
            _warn(f'agy_hooks: could not update browser permissions for {pane}: {exc}')
    try:
        remove_pane(pane, base=base)
        launch_path, nonce, birth = create_launch_dir(
            pane, base=base, include_browser_mcp=want_mcp, browser_config_path=cfg_path,
        )
    except Exception as exc:  # noqa: BLE001 - hook setup must never break a launch
        _warn(f'agy_hooks: could not create launch folder for {pane}: {exc}')
        return None
    record = {
        'nonce': nonce,
        **birth,
        'pane_pid': pane_pid,
        'pane_start': pane_start,
        'agy_pid': None,
        'agy_start': None,
        'conversation_id': None,
    }
    try:
        result = run([paths.TMUX, 'set-option', '-p', '-t', pane, OPTION, _serialize_record(record)],
                     check=True, capture_output=True, text=True, timeout=5)
        rc = getattr(result, 'returncode', 0)
        if isinstance(rc, int) and rc != 0:
            raise RuntimeError(f'tmux set-option exited {rc}')
    except Exception as exc:  # noqa: BLE001 - hook setup must never break a launch
        _warn(f'agy_hooks: could not bind launch folder for {pane}: {exc}')
        try:
            remove_pane(pane, base=base)
        except Exception:  # noqa: BLE001 - never let secondary cleanup error escape
            pass
        return None
    _PREPARED_SHELLS[str(launch_path)] = (pane_pid, pane_start)
    return launch_path


def bind_launch_process(pane, launch_dir, run=subprocess.run, *, base=None,
                        timeout=_BIND_TIMEOUT, poll=_BIND_POLL, find_proc=None):
    """Bind the launched agy process (pid + start time) in @tether_agy_launch right after launch.

    Hooks refuse every invocation while agy_pid/agy_start is unknown, so a later process in
    the same pane can never claim a folder left by an agent that exited before its first hook.
    Best-effort: never raises into the launch path. Returns (agy_pid, agy_start) or None.
    """
    if launch_dir is None or not isinstance(pane, str) or not PANE_RE.fullmatch(pane):
        return None
    launch_key = os.fspath(launch_dir)
    cached_shell = _PREPARED_SHELLS.pop(launch_key, None)
    if find_proc is None and cached_shell == (None, None):
        return None
    parsed = parse_folder_name(os.path.basename(os.path.normpath(launch_key)))
    if parsed is None or parsed[0] != pane:
        return None
    bound_nonce = parsed[1]
    try:
        shown = run([paths.TMUX, 'display-message', '-p', '-t', pane, f'#{{pane_id}}\t#{{pane_pid}}\t#{{{OPTION}}}'],
                    capture_output=True, text=True, timeout=5)
        rc = getattr(shown, 'returncode', 0)
        out = getattr(shown, 'stdout', '')
        if (isinstance(rc, int) and rc != 0) or not isinstance(out, str):
            return None
        fields = out.rstrip('\r\n').split('\t', 2)
        if len(fields) != 3 or fields[0] != pane:
            return None
        record = _parse_record(fields[2])
        if record is None or not hmac.compare_digest(record['nonce'], bound_nonce):
            return None
        if record['agy_pid'] is not None:
            return record['agy_pid'], record['agy_start']
        pane_pid, pane_start = record['pane_pid'], record['pane_start']
        if pane_pid is None and find_proc is None:
            return None
        finder = _find_launched_process if find_proc is None else find_proc
        deadline = time.monotonic() + max(0.0, float(timeout))
        found = None
        while True:
            found = finder(pane_pid, pane_start, os.fspath(launch_dir))
            if found is not None or time.monotonic() >= deadline:
                break
            time.sleep(min(poll, max(0.0, deadline - time.monotonic())))
        if found is None or not _valid_pid_start(*found):
            return None
        with _hook_lock():
            latest = run([paths.TMUX, 'display-message', '-p', '-t', pane, f'#{{pane_id}}\t#{{{OPTION}}}'],
                         capture_output=True, text=True, timeout=5)
            lout = getattr(latest, 'stdout', '')
            if (isinstance(getattr(latest, 'returncode', 0), int) and latest.returncode != 0) or not isinstance(lout, str):
                return None
            lfields = lout.rstrip('\r\n').split('\t', 1)
            if len(lfields) != 2 or lfields[0] != pane:
                return None
            current = _parse_record(lfields[1])
            if current is None or not hmac.compare_digest(current['nonce'], bound_nonce):
                return None
            if current['agy_pid'] is not None:
                return current['agy_pid'], current['agy_start']
            updated = dict(current, agy_pid=found[0], agy_start=found[1])
            saved = run([paths.TMUX, 'set-option', '-p', '-t', pane, OPTION, _serialize_record(updated)],
                        capture_output=True, text=True, timeout=5)
            if isinstance(getattr(saved, 'returncode', 0), int) and saved.returncode != 0:
                return None
        return found
    except Exception as exc:  # noqa: BLE001 - launch binding must never break a launch
        _warn(f'agy_hooks: could not bind agy process for {pane}: {exc}')
        return None


def bind_launch_process_soon(pane, launch_dir, run=subprocess.run):
    """bind_launch_process on its own thread. It polls for up to _BIND_TIMEOUT until the agent runs, and a launch holds
    the server's send lock, so that wait held up every chat send (B1796). The binding checks the launch nonce, so a
    tab that closed or started again meanwhile is left alone. Not a daemon: a command that ends still finishes it."""
    try:
        threading.Thread(target=bind_launch_process, args=(pane, launch_dir), kwargs={'run': run},
                         name='agy-hooks-bind').start()
    except RuntimeError:  # no thread available
        bind_launch_process(pane, launch_dir, run=run)


def _is_no_server_error(stderr):
    """True only when tmux's stderr is the exact 'no server running' diagnostic (not a socket path match)."""
    if not isinstance(stderr, str):
        return False
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    return len(lines) == 1 and _NO_SERVER_RE.fullmatch(lines[0]) is not None


def _record_is_live(record, pane_pid_s, launch_path, *, is_alive=None, has_launch_proc=None):
    """True while the bound agy process (or a launching agy process before bind finishes) is still alive."""
    alive_fn = _process_alive if is_alive is None else is_alive
    if record['agy_pid'] is not None:
        return bool(alive_fn(record['agy_pid'], record['agy_start']))
    if record['pane_pid'] is not None:
        if pane_pid_s != str(record['pane_pid']) or not alive_fn(record['pane_pid'], record['pane_start']):
            return False
        proc_fn = _pane_has_launch_process if has_launch_proc is None else has_launch_proc
        return bool(proc_fn(record['pane_pid'], record['pane_start'], str(launch_path)))
    return False


def _shared_table_check():
    """_pane_has_launch_process for one cleanup pass: the panes share one process table. A scan per pane, every
    two seconds, kept the server busy (B1735). "No process" is checked again with a new scan before it counts."""
    table = []

    def check(pane_pid, pane_start, launch_dir):
        if not table:
            try:
                table.append(_process_table())
            except (OSError, subprocess.SubprocessError):
                return _pane_has_launch_process(pane_pid, pane_start, launch_dir)
        return (_find_launched_process(pane_pid, pane_start, launch_dir, table=table[0]) is not None
                or _pane_has_launch_process(pane_pid, pane_start, launch_dir))

    return check


def cleanup_stale(run=subprocess.run, *, base=None, is_alive=None, has_launch_proc=None, now=None):
    """Remove birth-verified launch folders whose pane or agent is no longer alive.

    Only tmux's exact 'no server running' diagnostic proves the tmux server is absent;
    any other tmux error preserves all folders. Never unsets a pane's option while keeping
    its folder under the launch grace period.
    """
    try:
        base_fd, root = _open_root(base, create=False)
    except (FileNotFoundError, OSError, ValueError):
        return 0
    try:
        names = [name for name in os.listdir(base_fd) if parse_folder_name(name) is not None]
        if not names:
            return 0
        try:
            result = run([paths.TMUX, 'list-panes', '-a', '-F', f'#{{pane_id}}\t#{{pane_pid}}\t#{{{OPTION}}}'],
                         capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return 0
        if has_launch_proc is None:
            has_launch_proc = _shared_table_check()
        stale_pane_records = {}  # (pane_id, nonce) -> birth dict (or None)
        malformed_panes = []
        dead_bound = set()
        if result.returncode == 0:
            active = set()
            for line in (result.stdout or '').splitlines():
                parts = line.split('\t', 2)
                if len(parts) != 3:
                    continue
                pane_id, pane_pid_s, raw_rec = parts
                if not PANE_RE.fullmatch(pane_id) or not raw_rec:
                    continue
                record = _parse_record(raw_rec)
                if record is None:
                    malformed_panes.append(pane_id)
                    continue
                folder_name = f'pane-{pane_id[1:]}-{record["nonce"]}'
                launch_path = root / folder_name
                if _record_is_live(record, pane_pid_s, launch_path,
                                   is_alive=is_alive, has_launch_proc=has_launch_proc):
                    active.add((pane_id, record['nonce']))
                else:
                    key = (pane_id, record['nonce'])
                    stale_pane_records[key] = _extract_birth(record)
                    if record['agy_pid'] is not None:
                        dead_bound.add(key)
        else:
            if _is_no_server_error(result.stderr):
                active = set()
            else:
                return 0
        removed = 0
        kept_under_grace = set()
        for name in names:
            parsed = parse_folder_name(name)
            if parsed is not None and parsed not in active:
                if now is not None and parsed not in dead_bound:
                    try:
                        st = os.stat(name, dir_fd=base_fd, follow_symlinks=False)
                        if now - st.st_mtime < _UNBOUND_REAP_GRACE:
                            kept_under_grace.add(parsed)
                            continue
                    except OSError:
                        pass
                try:
                    if _remove_one(base_fd, name, expected_birth=stale_pane_records.get(parsed)):
                        removed += 1
                except OSError:
                    pass
        panes_to_unset = list(malformed_panes) + [
            pane_id for (pane_id, nonce) in stale_pane_records
            if (pane_id, nonce) not in kept_under_grace
        ]
        for pane_id in panes_to_unset:
            try:
                run([paths.TMUX, 'set-option', '-p', '-u', '-t', pane_id, OPTION],
                    capture_output=True, text=True, timeout=5)
            except (OSError, subprocess.SubprocessError):
                pass
        return removed
    finally:
        os.close(base_fd)


def reap_exited(entries=(), run=subprocess.run, *, base=None, is_alive=None, has_launch_proc=None, now=None):
    """Sweep during normal server operation: check every existing launch folder's bound pid/agent."""
    try:
        base_fd, _ = _open_root(base, create=False)
    except (FileNotFoundError, OSError, ValueError):
        return 0
    try:
        has_any = any(parse_folder_name(name) is not None for name in os.listdir(base_fd))
    finally:
        os.close(base_fd)
    if not has_any:
        return 0
    return cleanup_stale(
        run=run, base=base, is_alive=is_alive, has_launch_proc=has_launch_proc,
        now=time.time() if now is None else now,
    )


def _default_tmux(*args):
    return subprocess.run([paths.TMUX, *args], capture_output=True, text=True, timeout=2)


def _verify_birth_files(base_fd, folder_name, raw_path, record):
    """Verify launch_dir, .agents, and hooks.json match birth (dev, ino), owner uid, and exact modes."""
    launch_fd = os.open(folder_name, _OPEN_DIR, dir_fd=base_fd)
    try:
        st = _check_owned_dir(launch_fd, folder_name)
        if stat.S_IMODE(st.st_mode) != 0o500:
            return False
        if (st.st_dev, st.st_ino) != (record['dir_dev'], record['dir_ino']):
            return False
        lst = os.lstat(raw_path)
        if stat.S_ISLNK(lst.st_mode) or (lst.st_dev, lst.st_ino) != (record['dir_dev'], record['dir_ino']):
            return False
        agents_fd = os.open('.agents', _OPEN_DIR, dir_fd=launch_fd)
        try:
            ast = _check_owned_dir(agents_fd, f'{folder_name}/.agents')
            if stat.S_IMODE(ast.st_mode) != 0o500:
                return False
            if (ast.st_dev, ast.st_ino) != (record['agents_dev'], record['agents_ino']):
                return False
            hooks_fd = os.open('hooks.json', _OPEN_RO_FILE, dir_fd=agents_fd)
            try:
                hst = os.fstat(hooks_fd)
                if not stat.S_ISREG(hst.st_mode) or hst.st_uid != os.getuid():
                    return False
                if stat.S_IMODE(hst.st_mode) != 0o400:
                    return False
                if (hst.st_dev, hst.st_ino) != (record['hooks_dev'], record['hooks_ino']):
                    return False
            finally:
                os.close(hooks_fd)
            has_mcp_birth = record.get('mcp_dev') is not None
            try:
                mcp_fd = os.open('mcp_config.json', _OPEN_RO_FILE, dir_fd=agents_fd)
            except FileNotFoundError:
                if has_mcp_birth:
                    return False
            else:
                try:
                    if not has_mcp_birth:
                        return False
                    mst = os.fstat(mcp_fd)
                    if not stat.S_ISREG(mst.st_mode) or mst.st_uid != os.getuid():
                        return False
                    if stat.S_IMODE(mst.st_mode) != 0o400:
                        return False
                    if (mst.st_dev, mst.st_ino) != (record['mcp_dev'], record['mcp_ino']):
                        return False
                finally:
                    os.close(mcp_fd)
        finally:
            os.close(agents_fd)
    finally:
        os.close(launch_fd)
    return True


def verify_launch(launch_dir, *, cid, env=os.environ, tmux=None, base=None, find_agy=None, is_alive=None):
    """Verify that the launch-bound agy process and conversation own launch_dir.

    Checks:
    1. Valid folder name, conversation id, TMUX + TMUX_PANE match.
    2. Trusted-anchor component-by-component O_NOFOLLOW walk from '/' (no '..' or symlinks).
    3. Pane @tether_agy_launch JSON matches nonce + birth (dev, ino) + exact 0500/0500/0400 modes.
    4. Launch-bound (agy_pid, agy_start) MUST already be recorded (refuses while unknown!), MUST
       still be alive, and MUST match the invoking agy process; binds first conversation_id only
       for that exact bound process, and retires dead launches cleanly after checking birth inodes.
    """
    if not isinstance(launch_dir, (str, os.PathLike)):
        return None
    if not isinstance(cid, str) or not CID_RE.fullmatch(cid):
        return None
    raw = os.fspath(launch_dir)
    if not raw or not os.path.isabs(raw) or '\x00' in raw:
        return None
    if any(part in ('.', '..') for part in raw.split('/') if part):
        return None
    parsed = parse_folder_name(os.path.basename(raw.rstrip('/')))
    if parsed is None:
        return None
    bound_pane, bound_nonce = parsed
    if not env.get('TMUX') or env.get('TMUX_PANE') != bound_pane:
        return None

    tmux_fn = _default_tmux if tmux is None else tmux
    alive_fn = _process_alive if is_alive is None else is_alive
    folder_name = f'pane-{bound_pane[1:]}-{bound_nonce}'

    try:
        with _hook_lock():
            try:
                shown = tmux_fn('display-message', '-p', '-t', bound_pane,
                                f'#{{pane_id}}\t#{{pane_pid}}\t#{{{OPTION}}}\t#{{pane_current_path}}')
            except (OSError, subprocess.SubprocessError):
                return None
            if shown.returncode != 0:
                return None
            fields = shown.stdout.rstrip('\r\n').split('\t', 3)
            if len(fields) != 4:
                return None
            live_pane, live_pane_pid, raw_record, pane_cwd = fields
            if live_pane != bound_pane:
                return None
            record = _parse_record(raw_record)
            if record is None or not hmac.compare_digest(record['nonce'], bound_nonce):
                return None

            # Refuse every hook while the launched agy process identity is unknown!
            if record['agy_pid'] is None or record['agy_start'] is None:
                return None

            if record['pane_pid'] is not None:
                if live_pane_pid != str(record['pane_pid']) or not alive_fn(record['pane_pid'], record['pane_start']):
                    return None

            try:
                base_fd, root = _open_root(base, create=False)
            except (OSError, ValueError):
                return None
            canonical_launch = str(root / folder_name)
            try:
                birth = _extract_birth(record)
                if not alive_fn(record['agy_pid'], record['agy_start']):
                    # The original bound agy process exited: retire record and birth-verified folder immediately.
                    try:
                        _remove_one(base_fd, folder_name, expected_birth=birth)
                    except OSError:
                        pass
                    try:
                        tmux_fn('set-option', '-p', '-u', '-t', bound_pane, OPTION)
                    except (OSError, subprocess.SubprocessError):
                        pass
                    return None

                if not _verify_birth_files(base_fd, folder_name, raw, record):
                    return None

                invoker = (find_agy or _invoking_agy)(canonical_launch, record['pane_pid'], record['pane_start'])
                if invoker is None or invoker != (record['agy_pid'], record['agy_start']):
                    return None

                if record['conversation_id'] is None:
                    bound_record = dict(record, conversation_id=cid)
                    try:
                        saved = tmux_fn('set-option', '-p', '-t', bound_pane, OPTION, _serialize_record(bound_record))
                    except (OSError, subprocess.SubprocessError):
                        return None
                    if saved.returncode != 0:
                        return None
                elif record['conversation_id'] != cid:
                    return None
            except OSError:
                return None
            finally:
                os.close(base_fd)
    except OSError:
        return None

    return {
        'pane': bound_pane,
        'nonce': bound_nonce,
        'launch_dir': canonical_launch,
        'pane_cwd': pane_cwd,
        'has_mcp': record.get('mcp_dev') is not None,
    }


def _is_same_dir(candidate, launch_dir):
    if not isinstance(candidate, str) or not candidate.startswith('/'):
        return False
    norm_c = os.path.normpath(candidate)
    norm_l = os.path.normpath(launch_dir)
    if norm_c == norm_l:
        return True
    try:
        if os.path.samefile(norm_c, norm_l):
            return True
    except OSError:
        pass
    try:
        return os.path.realpath(norm_c) == os.path.realpath(norm_l)
    except OSError:
        return False


def _is_existing_dir(path):
    if not isinstance(path, str) or not path.startswith('/') or '\x00' in path:
        return False
    try:
        return os.path.isdir(path)
    except OSError:
        return False


def resolve_project_cwd(data, launch_dir, pane_cwd=''):
    """Resolve the project folder from workspacePaths[0] when it is an existing project directory,
    else the pane folder; never reads data['cwd'] and never falls through to secondary workspaces.
    """
    workspaces = data.get('workspacePaths') if isinstance(data, dict) else None
    if isinstance(workspaces, list) and workspaces:
        first = workspaces[0]
        if _is_existing_dir(first) and not _is_same_dir(first, launch_dir):
            return first
    if isinstance(pane_cwd, str) and pane_cwd.startswith('/') and not _is_same_dir(pane_cwd, launch_dir):
        return pane_cwd
    return ''


def hooks_workspace_note(launch_dir, *, has_mcp=False):
    """Tell the model that the extra --add-dir workspace is Tether's hook folder, not a project."""
    what = (
        "Tether's per-session hooks (`.agents/hooks.json`) and shared-browser MCP config "
        "(`.agents/mcp_config.json`)"
        if has_mcp else
        "Tether's per-session hooks (`.agents/hooks.json`)"
    )
    return (
        f"Tether added `{launch_dir}` to your Active Workspaces only to load {what}. "
        "It is Tether's hook folder, not a project workspace. Ignore it when choosing "
        "files or workspaces and do not edit it."
    )

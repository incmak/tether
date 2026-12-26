"""Sign-in for new Antigravity panes. A running pane keeps its launch credential."""
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import uuid
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

import paths
import procinfo

PATH = '/mobile/api/antigravity-provider'
FILE = paths.CACHE / 'antigravity_provider.json'
KEY_FILE = paths.CONFIG / 'gemini-api-key'
CHOICES = ('google', 'gemini')
MODES = ('auto', 'accept-edits', 'plan', 'default')
USERNS_CLONE = Path('/proc/sys/kernel/unprivileged_userns_clone')
APPARMOR_USERNS = Path('/proc/sys/kernel/apparmor_restrict_unprivileged_userns')
APPARMOR_PROFILES = Path('/etc/apparmor.d')
APPARMOR_LOADED = Path('/sys/kernel/security/apparmor/profiles')
APPARMOR_POLICY_PROFILES = Path('/sys/kernel/security/apparmor/policy/profiles')
SANDBOX_UNAVAILABLE = 'Terminal sandbox unavailable'
_LOG_SCAN_BYTES = 65536
GEMINI_KEY = 'gemini-key'
BILLING = 'Gemini API key'
VERTEX = 'vertex'
VERTEX_BILLING = 'Vertex AI · Friday Google Cloud project'
CREDENTIAL_BILLING = {GEMINI_KEY: BILLING, VERTEX: VERTEX_BILLING}
FRIDAY_ENV = Path(os.environ.get('TETHER_FRIDAY_ENV') or paths.HOME / '.config/tether/friday.env')
VERTEX_HOME = Path(os.environ.get('TETHER_AGY_VERTEX_HOME') or paths.HOME / '.local/state/tether/agy-vertex-home')
VERTEX_MISSING = ('Vertex test tabs need GOOGLE_APPLICATION_CREDENTIALS and TETHER_FRIDAY_GCP_PROJECT '
                  'in ~/.config/tether/friday.env.')
VERTEX_TEST_ONLY = 'Vertex AI is only for test tabs: add --test --signin vertex.'
VERTEX_LAUNCHER = Path(__file__).with_name('agy_vertex.py').resolve()
VERTEX_IDENTITY_ARG = '--tether-vertex-identity'
MISSING_KEY = 'The Gemini API key is missing. Save it in Plan usage › Antigravity, or choose Google sign-in.'
UNCHECKED = 'Saved, but Google could not check it now.'
REFUSED = 'Google did not accept this key. Check it in Google AI Studio.'
MODELS_URL = 'https://generativelanguage.googleapis.com/v1beta/models?pageSize=1'
_lock = threading.Lock()


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # The key header goes only to the models endpoint.


open_models = build_opener(_NoRedirect()).open


def _choice():
    try:
        data = json.loads(FILE.read_text())
        provider, checked = data.get('provider'), data.get('checked') is True
    except (OSError, ValueError, AttributeError):
        return 'google', False
    return (provider if provider in CHOICES else 'google'), checked


def _key_set():
    try:
        fd = os.open(KEY_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            return stat.S_ISREG(info.st_mode) and info.st_size > 0
        finally:
            os.close(fd)
    except OSError:
        return False


def _write(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.{uuid.uuid4().hex}.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _write_choice(provider, checked):
    _write(FILE, json.dumps({'provider': provider, 'checked': checked}).encode())


def agy_binary():
    """Return the executable found by the provider's install check."""
    binary = shutil.which('agy')
    if binary:
        return binary
    local = paths.HOME / '.local/bin/agy'
    return str(local) if local.is_file() and os.access(local, os.X_OK) else None


def _read_sysctl(path):
    try:
        return Path(path).read_text(encoding='utf-8', errors='replace').strip()
    except OSError:
        return None


def _cli_log_path(credential=None):
    default = paths.HOME / '.gemini/antigravity-cli/cli.log'
    if credential == VERTEX:
        vertex = VERTEX_HOME / '.gemini/antigravity-cli/cli.log'
        if vertex.exists():
            return vertex
    return default


def _cli_log_sandbox_error(credential=None):
    """Return the sandbox-unavailable reason from agy's latest cli.log, or None."""
    log = _cli_log_path(credential)
    if not log.exists():
        return None
    try:
        # cli.log is a symlink to log/cli-YYYYMMDD_HHMMSS.log, so follow it and verify a regular file.
        fd = os.open(log, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                return None
            if info.st_size <= _LOG_SCAN_BYTES * 2:
                raw = stream.read()
            else:
                head = stream.read(_LOG_SCAN_BYTES)
                stream.seek(max(_LOG_SCAN_BYTES, info.st_size - _LOG_SCAN_BYTES))
                raw = head + b'\n' + stream.read(_LOG_SCAN_BYTES)
    except OSError:
        return None
    found = None
    for line in raw.decode('utf-8', errors='replace').splitlines():
        if SANDBOX_UNAVAILABLE in line:
            _, _, detail = line.partition(SANDBOX_UNAVAILABLE)
            found = detail.lstrip(': ').strip() or SANDBOX_UNAVAILABLE
    return found


def _profile_header(header):
    """Extract (profile_name, attachment_paths) from an AppArmor profile header line."""
    # Example: `profile agy /usr/local/bin/agy flags=(unconfined) {` or `/path/to/agy {`
    body = header.split('{', 1)[0].strip()
    if body.startswith('profile '):
        body = body[len('profile '):].strip()
    body = re.sub(r'\bflags\s*=\s*\([^)]*\)', '', body).strip()
    tokens = [match[1] or match[2] for match in re.finditer(r'"([^"]+)"|(\S+)', body)]
    name = tokens[0] if tokens else None
    attachments = [token for token in tokens if token.startswith('/')]
    return name, attachments


def _label_matches(label, names):
    """True when an AppArmor label names a loaded profile from `names` (not `unconfined`)."""
    return bool(label) and label != 'unconfined' and any(
        label == name or label.startswith(name + ' (') for name in names
    )


def _apparmor_policy_profile_loaded(names, *, profile_mtime_ns=None):
    """True when /sys/kernel/security/apparmor/policy/profiles confirms one of `names` is loaded and at least as new
    as the profile file on disk. Unlike /sys/kernel/security/apparmor/profiles (root-only on Linux),
    policy/profiles/*/name is world-readable."""
    try:
        with os.scandir(APPARMOR_POLICY_PROFILES) as entries:
            for entry in entries:
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    if profile_mtime_ns is not None and entry.stat(follow_symlinks=False).st_mtime_ns < profile_mtime_ns:
                        continue
                    with open(os.path.join(entry.path, 'name'), 'r', encoding='utf-8', errors='replace') as stream:
                        name = stream.read().strip()
                    if name and name != 'unconfined' and name in names:
                        return True
                except OSError:
                    continue
    except OSError:
        return False
    return False


def _apparmor_profile_loaded(names, candidates, *, profile_mtime_ns=None):
    """Require positive evidence that the kernel loaded one of `names` for `candidates`.
    Checks live running agy processes first, then /sys/kernel/security/apparmor/profiles if readable,
    then /sys/kernel/security/apparmor/policy/profiles/*/name (readable by non-root users).
    Returns False when loading cannot be confirmed so Tether falls back safely to Default mode."""
    proc = Path(procinfo.ROOT)
    uid = os.getuid()
    confirmed = False
    for pid in procinfo.pids(proc):
        try:
            if procinfo.uid(pid, proc) != uid:
                continue
            exe = os.readlink(proc / str(pid) / 'exe')
            if exe.endswith(' (deleted)'):
                exe = exe[:-len(' (deleted)')]
            if exe not in candidates:
                continue
            for rel in ('attr/apparmor/current', 'attr/current'):
                try:
                    label = (proc / str(pid) / rel).read_text(encoding='utf-8', errors='replace').strip()
                except OSError:
                    continue
                if not _label_matches(label, names):
                    return False
                confirmed = True
                break
        except OSError:
            continue
    if confirmed:
        return True
    try:
        loaded = APPARMOR_LOADED.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return _apparmor_policy_profile_loaded(names, profile_mtime_ns=profile_mtime_ns)
    return any(_label_matches(line.strip(), names) for line in loaded.splitlines())


def _strip_apparmor_comment(raw):
    """Strip an AppArmor `# ...` comment outside double quotes."""
    in_quote = False
    escaped = False
    for index, ch in enumerate(raw):
        if escaped:
            escaped = False
            continue
        if in_quote and ch == '\\':
            escaped = True
            continue
        if ch == '"':
            in_quote = not in_quote
            continue
        if ch == '#' and not in_quote:
            return raw[:index]
    return raw


def _find_unquoted(text, start, chars):
    """Return the first index >= start where text[index] is in chars outside double quotes, or -1."""
    in_quote = False
    escaped = False
    for index in range(start, len(text)):
        ch = text[index]
        if escaped:
            escaped = False
            continue
        if in_quote and ch == '\\':
            escaped = True
            continue
        if ch == '"':
            in_quote = not in_quote
            continue
        if not in_quote and ch in chars:
            return index
    return -1


def _apparmor_profile_rules(text, candidates):
    """Return (matched_names, depth1_statements) for top-level profiles matching any path in `candidates`.
    Only complete comma-terminated rules at depth 1 are returned, with delimiters recognized only outside quotes."""
    matched_names = set()
    statements = []
    outer_depth = 0
    in_match = False
    match_depth = 0
    buf = []
    for raw in text.splitlines():
        line = _strip_apparmor_comment(raw).strip()
        if not line:
            continue
        if in_match and match_depth == 1 and re.match(r'^include\b', line):
            buf.clear()
            continue
        pos = 0
        in_quote = False
        escaped = False
        while pos < len(line):
            if not in_match:
                idx = _find_unquoted(line, pos, '{}')
                if idx == -1:
                    break
                ch = line[idx]
                if outer_depth == 0 and ch == '{':
                    header = line[pos:idx]
                    name, attachments = _profile_header(header)
                    if any(path in candidates for path in attachments):
                        in_match = True
                        match_depth = 1
                        if name:
                            matched_names.add(name)
                        pos = idx + 1
                        continue
                    outer_depth = 1
                    pos = idx + 1
                    continue
                outer_depth = max(0, outer_depth - 1) if ch == '}' else outer_depth + 1
                pos = idx + 1
                continue
            ch = line[pos]
            pos += 1
            if escaped:
                escaped = False
                if match_depth == 1:
                    buf.append(ch)
                continue
            if in_quote:
                if ch == '\\':
                    escaped = True
                elif ch == '"':
                    in_quote = False
                if match_depth == 1:
                    buf.append(ch)
                continue
            if ch == '"':
                in_quote = True
                if match_depth == 1:
                    buf.append(ch)
            elif ch == '{':
                if match_depth == 1:
                    buf.clear()
                match_depth += 1
            elif ch == '}':
                if match_depth == 1:
                    # Do not grant on an unterminated (non-comma) fragment; still preserve deny checks.
                    tail = ''.join(buf).strip()
                    if tail and re.search(r'\bdeny\s+(?:audit\s+)?userns\b', tail):
                        statements.append(tail)
                    buf.clear()
                    in_match = False
                    match_depth = 0
                else:
                    match_depth -= 1
            elif match_depth == 1:
                if ch == ',':
                    stmt = ''.join(buf).strip()
                    if stmt:
                        statements.append(stmt)
                    buf.clear()
                else:
                    buf.append(ch)
        if in_match and match_depth == 1 and buf:
            buf.append(' ')
    return matched_names, statements


def _apparmor_allows_agy():
    """True when /etc/apparmor.d/agy is active (not disabled), matches the resolved agy_binary() path, positively
    grants userns at top-level profile depth (depth 1) without denying it, and the kernel has confirmed the profile
    is loaded. Never runs sudo."""
    binary = agy_binary()
    if not binary:
        return False
    try:
        candidates = {str(Path(binary).resolve())}
    except OSError:
        return False
    profile = APPARMOR_PROFILES / 'agy'
    if (APPARMOR_PROFILES / 'disable' / 'agy').exists():
        return False
    try:
        with profile.open('r', encoding='utf-8', errors='replace') as stream:
            info = os.fstat(stream.fileno())
            profile_mtime_ns = max(info.st_mtime_ns, info.st_ctime_ns)
            text = stream.read()
    except OSError:
        return False
    matched_names, statements = _apparmor_profile_rules(text, candidates)
    granted = False
    for stmt in statements:
        if re.fullmatch(r'(?:audit\s+)?deny\s+userns\b.*', stmt) or re.search(r'\bdeny\s+(?:audit\s+)?userns\b', stmt):
            return False
        if re.fullmatch(r'(?:audit\s+)?(?:allow\s+)?userns', stmt):
            granted = True
    if not (matched_names and granted):
        return False
    return _apparmor_profile_loaded(matched_names, candidates, profile_mtime_ns=profile_mtime_ns)


def sandbox_status(credential=None):
    """Detect whether agy's terminal sandbox works on this host (B1285). Never runs sudo."""
    linux = not procinfo.DARWIN and sys.platform.startswith('linux')
    if linux and _read_sysctl(USERNS_CLONE) == '0':
        return {'available': False, 'mode': 'default', 'reason': 'kernel.unprivileged_userns_clone = 0'}
    if reason := _cli_log_sandbox_error(credential):
        return {'available': False, 'mode': 'default', 'reason': reason}
    if linux and _read_sysctl(APPARMOR_USERNS) == '1' and not _apparmor_allows_agy():
        return {'available': False, 'mode': 'default',
                'reason': 'AppArmor restricts unprivileged user namespaces (kernel.apparmor_restrict_unprivileged_userns = 1)'}
    return {'available': True, 'mode': 'auto', 'reason': None}


def full_auto_enabled():
    """Settings › Agents › Antigravity full auto (synced pref agyFullAuto). It guards a permission bypass, so it fails
    closed: only a missing store or a missing key means on (the default). A broken store, or a saved value that is not
    true ('false', 0, null), keeps Auto mode. It reads the raw value: load() drops a non-bool value, which then looks
    unset and so on (B1404)."""
    import prefs_sync
    try:
        prefs = prefs_sync.raw_prefs()
        return 'agyFullAuto' not in prefs or prefs['agyFullAuto'] is True
    except (OSError, ValueError, RuntimeError):
        return False


def resolve_sandbox(credential=None, *, full_auto=False, checks=3, pause=.5, sleep=time.sleep):
    """Resolve agy's sandbox status with retries and stderr logging on every fallback (B1311).
    Every agy start path calls this helper regardless of full_auto."""
    status = sandbox_status(credential)
    for _ in range(max(0, checks - 1)):
        if status['mode'] == 'auto':
            break
        print(f"agy sandbox check said {status['mode']}: {status.get('reason')}; checking again",
              file=sys.stderr, flush=True)
        sleep(pause)
        status = sandbox_status(credential)
    if status['mode'] != 'auto':
        label = 'agy full auto' if full_auto else 'agy start'
        print(f"{label} fell back to {status['mode']}: {status.get('reason')}",
              file=sys.stderr, flush=True)
    return status


DEFAULT_FALLBACK_PREFIX = 'Started in Default:'
SANDBOX_FAILED_PREFIX = 'Sandbox failed after start:'
SANDBOX_UNCHECKED_PREFIX = 'Sandbox check could not run:'


def default_fallback_notice(status):
    """Single-line notice when an agy launch falls back from Auto to Default mode, or None."""
    if not isinstance(status, dict) or status.get('mode') == 'auto':
        return None
    raw = status.get('reason')
    cleaned = ''.join(ch if ord(ch) >= 32 and ord(ch) != 127 else ' ' for ch in (raw if isinstance(raw, str) else ''))
    reason = ' '.join(cleaned.split()) or 'terminal sandbox unavailable'
    return f'{DEFAULT_FALLBACK_PREFIX} {reason}'


def launch_notice_visible(notice, mode, *, is_acp=False):
    """Return `notice` when it applies to the pane's current mode, else None.
    A Default-mode fallback notice ("Started in Default: ...") hides once the user switches out of Default.
    Post-start sandbox notices ("Sandbox failed after start: ..." / "Sandbox check could not run: ...") stay visible in any mode (B1514, B1523)."""
    if not isinstance(notice, str) or not notice.strip():
        return None
    if notice.startswith(DEFAULT_FALLBACK_PREFIX):
        return notice if (mode == 'default' or (is_acp and mode is None)) else None
    return notice


def _status():
    sandbox = sandbox_status()
    provider, checked = _choice()
    key_set = _key_set()
    return {'provider': provider, 'key_set': key_set, 'key_checked': key_set and checked,
            'agy_installed': agy_binary() is not None, 'hint': UNCHECKED if key_set and not checked else None,
            'launch_mode': sandbox['mode'], 'sandbox_available': sandbox['available'],
            'sandbox_reason': sandbox['reason']}


def status():
    with _lock:
        return _status()


def _check_key(key):
    request = Request(MODELS_URL, headers={'x-goog-api-key': key})
    try:
        with open_models(request, timeout=10) as response:
            code = response.status
    except HTTPError as exc:
        code = exc.code
        exc.close()
    except (OSError, http.client.HTTPException):
        return False
    if code == 200:
        return True
    if code in (400, 401, 403):
        raise ValueError(REFUSED)
    return False  # 429, 5xx, a redirect or another answer does not say the key is wrong


def save_key(value):
    key = value.strip() if isinstance(value, str) else ''
    if not re.fullmatch(r'[!-~]{20,256}', key):
        raise ValueError('Enter a Gemini API key with 20–256 printable ASCII characters and no spaces.')
    checked = _check_key(key)
    with _lock:
        provider, was_checked = _choice()
        if KEY_FILE.is_symlink():
            raise OSError('The Gemini API key file is a symbolic link.')
        # Invalidate an old check before storing an unchecked replacement.
        if was_checked and not checked:
            _write_choice(provider, False)
        _write(KEY_FILE, key.encode('ascii'))
        if not was_checked:
            _write_choice(provider, checked)
        return _status()


def clear_key():
    with _lock:
        KEY_FILE.unlink(missing_ok=True)
        _write_choice('google', False)
        return _status()


def choose(provider):
    if provider not in CHOICES:
        raise ValueError('Choose Google sign-in or Gemini API key.')
    with _lock:
        key_set = _key_set()
        if provider == 'gemini' and not key_set:
            raise ValueError(MISSING_KEY)
        _, checked = _choice()
        _write_choice(provider, key_set and checked)
        return _status()


def launch(entry, *, guard=True):
    """The credential of a new agy tab from the Plan-usage choice. guard=False only for reads that run no paid turn
    (the model list); a launch is refused while the cost guard pauses the Gemini key (spend_guard.Paused)."""
    with _lock:
        if _choice()[0] == 'google':
            return None
        if not _key_set():
            raise RuntimeError(MISSING_KEY)
    if guard:
        import spend_guard
        spend_guard.check(spend_guard.GEMINI_KEY)
    return GEMINI_KEY


def vertex_env():
    values = {}
    try:
        for line in FRIDAY_ENV.read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            name, sep, value = line.partition('=')
            if sep:
                value = value.strip()
                if len(value) >= 2 and value[0] in "'\"" and value[-1] == value[0]:
                    value = value[1:-1]
                values[name.strip()] = value
        key = values.get('GOOGLE_APPLICATION_CREDENTIALS')
        project = values.get('TETHER_FRIDAY_GCP_PROJECT')
        if key and project and '\0' not in project and Path(key).is_file():
            return {'AGY_ADC_AUTH': 'true', 'GOOGLE_APPLICATION_CREDENTIALS': key,
                    'GOOGLE_CLOUD_QUOTA_PROJECT': project, 'GOOGLE_CLOUD_PROJECT': project,
                    'GOOGLE_CLOUD_LOCATION': 'global'}
    except (OSError, ValueError):
        pass
    raise RuntimeError(VERTEX_MISSING)


def vertex_identity():
    """Check the config in the launcher. Only the cache key leaves that process."""
    try:
        result = subprocess.run([sys.executable, '-I', str(VERTEX_LAUNCHER), VERTEX_IDENTITY_ARG],
                                capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode == 0 and re.fullmatch(rb'[0-9a-f]{16}\n', result.stdout):
        return result.stdout.rstrip().decode('ascii')
    return None


def google_ready():
    """True when the default HOME holds a signed-in Antigravity Google OAuth token."""
    try:
        token = json.loads((paths.HOME / '.gemini/antigravity-cli/antigravity-oauth-token').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    email = token.get('id_token_email') if isinstance(token, dict) else None
    return isinstance(email, str) and bool(email.strip())


def vertex_ready():
    return vertex_identity() is not None


def _pane_env(pid):
    if procinfo.DARWIN or not sys.platform.startswith('linux'):
        return {}
    proc = Path(procinfo.ROOT)
    try:
        if procinfo.uid(pid, proc) != os.getuid():
            return {}
        return {key: os.fsdecode(value) for raw in procinfo.environ(pid, proc) or ()
                for key, _, value in (raw.partition(b'='),) if key in (b'HOME', b'AGY_ADC_AUTH')}
    except OSError:
        return {}


def pane_root(pid):
    home = Path(_pane_env(pid).get(b'HOME', ''))
    return home / '.gemini/antigravity-cli' if home.is_absolute() else paths.ANTIGRAVITY


def pane_credential(pid):
    """Use the running process's argv and environment to identify its launch credential."""
    try:
        args = [arg.decode(errors='replace') for arg in procinfo.argv(pid)][1:]
    except OSError:
        args = []
    for index, arg in enumerate(args):
        if arg == '--':
            break
        if arg == '--settings' and index + 1 < len(args):
            value = args[index + 1]
        elif arg.startswith('--settings='):
            value = arg.split('=', 1)[1]
        else:
            continue
        try:
            settings = json.loads(value)
        except (ValueError, RecursionError):
            continue
        if isinstance(settings, dict) and settings.get('modelProvider') == 'gemini':
            return GEMINI_KEY
    env = _pane_env(pid)
    home = Path(env.get(b'HOME', ''))
    if env.get(b'AGY_ADC_AUTH') in ('true', '1') and home.is_absolute():
        try:
            if home.resolve() == VERTEX_HOME.resolve():
                return VERTEX
        except (OSError, RuntimeError):
            pass
    return None


def pane_mode(pid):
    """Read the explicit startup mode from --mode or --settings agentMode in the running agy argv, or None."""
    try:
        args = [arg.decode(errors='replace') for arg in procinfo.argv(pid)][1:]
    except OSError:
        return None
    cli_mode = None
    settings_mode = None
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == '--':
            break
        if arg == '--mode' and index + 1 < len(args):
            value = args[index + 1]
            index += 2
            if value in ('auto', 'accept-edits', 'plan'):
                cli_mode = value
        elif arg.startswith('--mode='):
            value = arg.split('=', 1)[1]
            index += 1
            if value in ('auto', 'accept-edits', 'plan'):
                cli_mode = value
        elif arg == '--settings' and index + 1 < len(args):
            raw = args[index + 1]
            index += 2
            try:
                data = json.loads(raw)
            except (ValueError, RecursionError):
                data = None
            if isinstance(data, dict) and 'agentMode' in data:
                val = data['agentMode']
                settings_mode = 'default' if val == '' else val if val in ('auto', 'accept-edits', 'plan') else None
        elif arg.startswith('--settings='):
            raw = arg.split('=', 1)[1]
            index += 1
            try:
                data = json.loads(raw)
            except (ValueError, RecursionError):
                data = None
            if isinstance(data, dict) and 'agentMode' in data:
                val = data['agentMode']
                settings_mode = 'default' if val == '' else val if val in ('auto', 'accept-edits', 'plan') else None
        else:
            index += 1
    return cli_mode or settings_mode


def post(handler, body, *, account_warning=None):
    import approval
    try:
        if not isinstance(body, dict):
            raise ValueError('Send a JSON object.')
        if body.keys() in ({'provider'}, {'provider', 'approval'}):
            # The Gemini API key makes every new Antigravity tab paid, so choosing it needs Mak's passkey (B1223).
            if body['provider'] == 'gemini':
                if not _key_set():
                    raise ValueError(MISSING_KEY)
                approval.require(handler, 'spend-raise', {'provider': 'gemini'}, body.get('approval'))
            result = choose(body['provider'])
        elif body.keys() == {'key'}:
            result = save_key(body['key'])
        elif body.keys() == {'clear'} and body['clear'] is True:
            result = clear_key()
        else:
            raise ValueError('Send exactly one of provider, key or clear: true.')
    except approval.ApprovalError as exc:
        approval.error(handler, exc)
    except ValueError as exc:
        handler.respond(400, {'error': str(exc)})
    except OSError:
        handler.respond(503, {'error': 'Could not update Antigravity sign-in on this server.'})
    else:
        warning = account_warning() if callable(account_warning) else account_warning
        if warning:
            result = dict(result, account_warning=warning)
        handler.respond(200, result)
        import antigravity_models
        antigravity_models.warm()

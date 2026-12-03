"""Save and switch Claude and Codex accounts with the ccswap CLI."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata

import accounts
import paths

AGENTS = ('claude', 'codex')
LOGIN_HOME_ENV = {'claude': 'CLAUDE_CONFIG_DIR', 'codex': 'CODEX_HOME'}
LOCKS = {agent: threading.Lock() for agent in AGENTS}
_stamp_lock = threading.Lock()
_snapshot = None
ANSI = re.compile(r'\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[ -/]*[@-Z\\-_])')


def redact(text, token):
    if token:
        text = text.replace(token, '[token]')
    return re.sub(r'sk-ant-\S*', '[token]', text)


def error_detail(result, token):
    for output in (result.stderr, result.stdout):
        if isinstance(output, bytes):
            output = output.decode('utf-8', errors='replace')
        lines = ANSI.sub('', output or '').strip().splitlines()
        if lines:
            return redact(lines[-1].strip(), token)[:200]
    return ''


def invoke(run, command, *, timeout=60, token=None, **kwargs):
    try:
        result = run(command, capture_output=True, text=True, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired as exc:
        raise ValueError(error_detail(exc, token) or 'ccswap timed out') from None
    except subprocess.CalledProcessError as exc:
        raise ValueError(error_detail(exc, token) or 'ccswap returned an error') from None
    except (OSError, UnicodeError, subprocess.SubprocessError):
        raise ValueError('Tether could not run ccswap') from None
    if result.returncode:
        raise ValueError(error_detail(result, token) or 'ccswap returned an error')
    return result.stdout


def switched_at(agent) -> float:
    try:
        return float(json.loads((paths.CACHE / 'account_switch.json').read_text()).get(agent, 0))
    except (OSError, ValueError, TypeError, AttributeError):
        return 0.0


def snapshot():
    """Passive reads never start ccswap: even `list` can rotate Claude credentials."""
    return _snapshot or {'available': bool(binary()), 'claude': [], 'codex': []}


def binary():
    if os.environ.get('TETHER_TEST_NO_CCSWAP') == '1':
        return None
    found = os.environ.get('MOBILE_TMUX_CCSWAP') or shutil.which('ccswap')
    fallback = paths.HOME / '.local/bin/ccswap'
    return found or (str(fallback) if fallback.exists() else None)


def window(raw, label):
    if not isinstance(raw, dict) or not isinstance(raw.get('pct'), (int, float)):
        return None
    return {'label': label, 'percent': round(float(raw['pct']), 1), 'resets_at': raw.get('resetsAt') if isinstance(raw.get('resetsAt'), str) else None}


def claude_account(raw):
    usage = raw.get('usage') if isinstance(raw.get('usage'), dict) else {}
    windows = [w for w in (window(usage.get('fiveHour'), '5h'), window(usage.get('sevenDay'), '7d')) if w]
    return {'number': raw['number'], 'email': raw.get('email'), 'org': raw.get('organizationName'), 'active': bool(raw.get('active')),
            'status': raw.get('usageStatus'), 'windows': windows}


def codex_account(raw):
    return {'number': raw['number'], 'email': raw.get('email'), 'plan': raw.get('planType'), 'active': bool(raw.get('active')),
            'disabled': bool(raw.get('disabled')), 'windows': []}


def listing(run=subprocess.run, *, token=None):
    """{'available': bool, 'claude': [...], 'codex': [...]}. Missing ccswap is not an error: the sheet then hides the list."""
    global _snapshot
    tool = binary()
    if not tool:
        return {'available': False, 'claude': [], 'codex': []}
    try:
        raw = invoke(run, [tool, 'list', '--json'], stdin=subprocess.DEVNULL, timeout=20, token=token)
    except ValueError as exc:
        raise RuntimeError(f'ccswap list failed: {exc}') from None

    def redact_fields(fields):
        return {key: redact(value, token) if isinstance(value, str) else value for key, value in fields.items()}

    try:
        data = json.loads(raw, object_hook=redact_fields if token else None)
        if not isinstance(data, dict):
            raise ValueError
    except (TypeError, ValueError):
        raise RuntimeError('ccswap list did not return an account list.') from None
    out = {'available': True}
    for agent, shape in (('claude', claude_account), ('codex', codex_account)):
        section = data.get(agent)
        rows = section.get('accounts') if isinstance(section, dict) else None
        out[agent] = [shape(a) for a in rows if isinstance(a, dict) and isinstance(a.get('number'), int)] if isinstance(rows, list) else []
    _snapshot = out
    return out


def require_tool():
    tool = binary()
    if not tool:
        raise ValueError('ccswap is not installed on the server.')
    return tool


def acquire(agent):
    lock = LOCKS[agent]
    if not lock.acquire(blocking=False):
        raise ValueError('Tether is saving a new account. Try again in a moment.')
    return lock


def record_switch(agent):
    # Both agents write the same stamp file.
    with _stamp_lock:
        stamps = {name: switched_at(name) for name in AGENTS}
        stamps[agent] = time.time()
        paths.CACHE.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile('w', dir=paths.CACHE, delete=False) as temporary:
            os.fchmod(temporary.fileno(), 0o600)
            json.dump(stamps, temporary)
        try:
            os.replace(temporary.name, paths.CACHE / 'account_switch.json')
        finally:
            if os.path.exists(temporary.name):
                os.unlink(temporary.name)
    if agent == 'claude':
        import claude_probe
        claude_probe._usage.update(at=0, report=None, error=None)
    else:
        import live_usage
        live_usage._cache.clear()


def switch(agent, number, run=subprocess.run):
    """Make saved account `number` the active one for every new and running Claude session (Codex sessions need a restart)."""
    if agent not in AGENTS:
        raise ValueError('Select Claude or Codex.')
    if not isinstance(number, int) or isinstance(number, bool) or not 0 < number < 100:
        raise ValueError('Select a saved account.')
    lock = acquire(agent)
    try:
        tool = require_tool()
        if not any(a['number'] == number for a in listing(run)[agent]):
            raise ValueError('That account is no longer saved. Reload the list.')
        command = [tool, *(['codex'] if agent == 'codex' else []), 'switch', str(number)]
        try:
            invoke(run, command, stdin=subprocess.DEVNULL)
        except ValueError as exc:
            raise ValueError(f'Could not switch: {exc}') from None
        record_switch(agent)
        return listing(run)
    finally:
        lock.release()


def add_from_home(agent, home, run=subprocess.run):
    """Save the new login, dispose of its private home, and return a login result."""
    try:
        read_account = getattr(accounts, agent)
        account = read_account(home)
        if not account:
            return 'failed', 'The sign-in did not leave a login Tether can save. Nothing changed.', None
        email = account['email']
        with LOCKS[agent]:
            live = read_account()
            try:
                command = [require_tool(), *(['codex'] if agent == 'codex' else [])]
                invoke(run, [*command, 'add'], stdin=subprocess.DEVNULL,
                       env=dict(os.environ, **{LOGIN_HOME_ENV[agent]: str(home)}))
            except ValueError as exc:
                return 'failed', f'Could not save {email}: {exc}. Nothing changed.', None
            if live:
                old = live['email']
                try:
                    invoke(run, [*command, 'add'], stdin=subprocess.DEVNULL)
                    message = f'Added {email}. {old} is still in use. Press Use to switch to it.'
                except ValueError as exc:
                    message = f'Saved {email}. Could not refresh the saved copy of {old}: {exc}.'
            else:
                try:
                    invoke(run, [*command, 'switch', email], stdin=subprocess.DEVNULL)
                except ValueError as exc:
                    message = f'Saved {email}. Could not make it the active account: {exc}. Press Use to switch to it.'
                else:
                    record_switch(agent)
                    message = f'Signed in as {email}.'
    finally:
        try:
            shutil.rmtree(home)
        except FileNotFoundError:
            pass
    try:
        listing(run)
    except RuntimeError:
        pass  # The save succeeded. Keep the last snapshot until the next refresh.
    return 'done', message, account


def add_token(agent, token, email=None, run=subprocess.run):
    if agent != 'claude':
        raise ValueError('Tokens and API keys can only be added for Claude.')
    if (not isinstance(token, str) or not 20 <= len(token) <= 4096
            or any(c.isspace() or unicodedata.category(c).startswith('C') for c in token)):
        raise ValueError('Paste the whole token or API key.')
    if email is not None and email != '':
        if (not isinstance(email, str) or len(email) > 320 or email.count('@') != 1 or token in email
                or any(unicodedata.category(c).startswith('C') for c in email)):
            raise ValueError('Email must contain one @, at most 320 characters, and no control characters.')
    lock = acquire(agent)
    try:
        command = [require_tool(), 'add-token', '-'] + (['--email', email] if email else [])
        try:
            invoke(run, command, token=token, input=token + '\n')
        except ValueError as exc:
            raise ValueError(f'Could not save the token: {exc}.') from None
        return listing(run, token=token)
    finally:
        lock.release()

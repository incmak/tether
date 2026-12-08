"""Optional urgent notifications through a configured argv, never a shell.

Configure paths.CONFIG/urgent-ping.json with command (a list of strings) and
an optional base_url. Run `python3 urgent_ping.py test` to check delivery.
"""
from collections import deque
import json
import os
import re
import subprocess
import sys
import threading
import time
from urllib.parse import quote, urlsplit

import paths
import teams_replies
import urgent_call

_LOCK = threading.Lock()
_PANES = {}
_SENT = deque()
_ALERTS = deque()  # Security alerts have their own limit, so routine pings cannot use it up.
_REMINDERS = deque()  # Reminders too: a busy hour of urgent asks must not drop a reminder.
BUTTON = '{label}|{url}'
LEGACY_BUTTON = 'Open the tab|{url}'


def _name(pane):
    """The tab's visible name (tmux @chat_name, else the session name), or '' when tmux cannot tell."""
    if not pane:
        return ''
    try:
        out = subprocess.run([paths.TMUX, 'display-message', '-p', '-t', pane, '#{?@chat_name,#{@chat_name},#{session_name}}'],
                             stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ''
    return out.stdout.strip()[:80] if out.returncode == 0 else ''


def _config():
    try:
        config = json.loads((paths.CONFIG / 'urgent-ping.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return config if isinstance(config, dict) else {}


def _url(base_url, pane):
    """Link to the tab inside the installed app's scope (/chat/).

    A link outside the scope (the old /mobile/#session= form) opens a browser tab instead of the installed app.
    A tmux pane (%N) links to /chat/open/N, which the server redirects to /chat/?session=%N. Chrome on Android
    only brings a running app to the front for a link in the open page's folder (/chat/?session=), so the app
    kept its last tab; a link in its own folder makes the app load it.
    """
    if not base_url:
        return ''
    base = base_url.rstrip('/') + '/chat/'
    if re.fullmatch(r'%\d{1,9}', pane or ''):
        return base + 'open/' + pane[1:]
    return base + ('?session=' + quote(pane, safe='') if pane else '')


def _argv(ask, security=False):
    config = _config()
    # The ping-off switch needs no passkey, so it must not silence a security alert.
    if config.get('enabled') is False and not security:
        return None
    command, base_url = config.get('command'), config.get('base_url', '')
    if (not isinstance(command, list) or not command or not isinstance(base_url, str)
            or any(not isinstance(arg, str) or '\0' in arg for arg in command) or not command[0]):
        return None
    pane = str(ask.get('pane') or '')
    # The button names what {url} opens: the tab, or the page a reminder or alert sets.
    values = {'{label}': ask.get('label') or ('Open the tab' if pane else 'Open Tether'),
              '{title}': 'Tether: ' + str(ask.get('name') or _name(pane) or pane),  # a reminder sets name and path
              '{question}': str(ask.get('next') or ''), '{pane}': pane,
              '{url}': base_url.rstrip('/') + ask['path'] if ask.get('path') and base_url else _url(base_url, pane)}
    argv = []
    for arg in command:
        if arg == LEGACY_BUTTON:  # saved before B1240: the label did not follow the link
            arg = BUTTON
        for placeholder, value in values.items():
            arg = arg.replace(placeholder, value)
        if '\0' in arg:
            return None
        argv.append(arg)
    return argv if argv[0] else None


def _run(argv, runner):
    try:
        return runner(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f'Urgent ping failed: {exc}', file=sys.stderr)
        return None


def send(ask, *, clock=time.monotonic, runner=subprocess.run):
    """Start a daemon worker, subject to per-pane and global rolling limits."""
    argv = _argv(ask)
    if argv is None:
        return False
    pane = ask.get('pane')
    with _LOCK:
        now = clock()
        while _SENT and _SENT[0] <= now - 3600:
            _SENT.popleft()
        for old in list(_PANES):
            if _PANES[old] <= now - 600:
                del _PANES[old]
        if pane in _PANES or len(_SENT) >= 6:
            print(f'Urgent ping rate limit: dropped pane {pane}', file=sys.stderr)
            return False
        # A BriskBot dm card in a known conversation: the answer comes back to this tab.
        reply_key = (teams_replies.open_key(pane, ask.get('thread'), ask_id=ask.get('id'))
                     if teams_replies.reader(_config()) is not None else None)
        if reply_key:
            argv = argv + ['--reply-key', reply_key]
        worker = threading.Thread(target=_run, args=(argv, runner), daemon=True)
        worker.start()
        _PANES[pane] = now
        _SENT.append(now)
    return True


def alert(text, *, clock=time.monotonic, runner=subprocess.run):
    """Send a security alert (passkey changes) even when urgent pings are switched off; at most 10 an hour."""
    argv = _argv({'pane': '', 'name': 'Passkeys', 'next': text}, security=True)
    if argv is None:
        return False
    with _LOCK:
        now = clock()
        while _ALERTS and _ALERTS[0] <= now - 3600:
            _ALERTS.popleft()
        if len(_ALERTS) >= 10:
            print('Security alert rate limit: dropped an alert', file=sys.stderr)
            return False
        threading.Thread(target=_run, args=(argv, runner), daemon=True).start()
        _ALERTS.append(now)
    return True


def remind(reminder, *, clock=time.monotonic, runner=subprocess.run):
    """Run a reminder ping in the caller's thread with its own limit (20 an hour) and a link to this reminder."""
    title = 'Reminder (late)' if reminder.get('late') else 'Reminder'
    path = '/chat/?go=reminders' + ('&reminder=' + quote(reminder['id'], safe='') if reminder.get('id') else '')
    argv = _argv({'pane': '', 'name': title, 'next': reminder.get('text') or '', 'path': path,
                  'label': 'Open reminder' if reminder.get('id') else 'Open reminders'})
    if argv is None:
        return True
    with _LOCK:
        now = clock()
        while _REMINDERS and _REMINDERS[0][0] <= now - 3600:
            _REMINDERS.popleft()
        if len(_REMINDERS) >= 20:
            print('Reminder ping rate limit: will try again', file=sys.stderr)
            return False
        # Reserve a slot while the command runs without holding the lock used by send() and alert().
        slot = (now, object())
        _REMINDERS.append(slot)

    ran = False

    try:
        env = dict(os.environ, TETHER_PING_KEY=f"{reminder['id']}:{reminder['occ']}")
        result = runner(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=60, env=env)
        ran = True
        return result.returncode == 0
    except subprocess.TimeoutExpired:
        ran = True
        print('Reminder ping timed out; not retried to avoid a duplicate', file=sys.stderr)
        return True
    except Exception as exc:
        print(f'Reminder ping failed: {exc}', file=sys.stderr)
        return False
    finally:
        if not ran:
            with _LOCK:
                if slot in _REMINDERS:
                    _REMINDERS.remove(slot)


def _teams_text(value):
    plain = ''.join(char if char.isprintable() else ' ' for char in value)
    # Teams parses extended Markdown. Only the Tether URL we supply should make a link.
    escaped = re.sub(r'([\\`*_\[\]()<>!|~&])', r'\\\1', plain)
    escaped = re.sub(r'\b(?:https?(?=://)|www(?=\.))', lambda match: match[0] + '\u200b', escaped, flags=re.I)
    return escaped.replace('@', '\u200b&#64;')


def ask_digest_argv(asks, now):
    """Build a plain message to the configured BriskBot 1:1 chat, or defer it."""
    config = _config()
    fields, command, base = (config.get(key) for key in ('fields', 'command', 'base_url'))
    if (config.get('enabled') is False or config.get('ask_digest_enabled') is False
            or config.get('preset') != 'briskbot' or not isinstance(fields, dict) or fields.get('space') != 'dm'
            or not isinstance(command, list) or len(command) < 2
            or any(not isinstance(arg, str) or '\0' in arg for arg in command)
            or not command[0] or os.path.basename(command[1]) != 'post-update.py'
            or command.count('--space') != 1 or command[command.index('--space') + 1:][:1] != ['dm']
            or not isinstance(base, str) or any(not char.isprintable() or char.isspace() or char in '\\<>()' for char in base)):
        return None
    try:
        url = urlsplit(base)
        if url.scheme not in ('http', 'https') or not url.hostname or url.username is not None or '?' in base or '#' in base:
            return None
        url.port  # Reject malformed ports.
    except ValueError:
        return None
    planner = urgent_call.Planner()
    blocks = planner.status(now)
    if planner.broken or blocks['dnd_until'] or blocks['hold_until']:
        return None
    argv = [*command[:2], 'Tether: Waiting on you', 'These tabs need your answer', '--space', 'dm', '--plain',
            '--topic', 'tether-blocking-asks']
    for ask in asks:
        link = _url(base, ask['pane'])
        argv += ['--line', f"Next|[{_teams_text(ask['name'])}]({link}) — {_teams_text(ask['next'])}"]
    return argv


def send_ask_digest(argv, *, runner=subprocess.run):
    """True for acceptance, False for a definite refusal, None for an unknown result."""
    try:
        result = runner(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    except (OSError, ValueError):
        print('Teams ask digest could not start. Will retry.', file=sys.stderr)
        return False
    except subprocess.SubprocessError:
        print('Teams ask digest delivery is unknown.', file=sys.stderr)
        return None
    if result.returncode == 0:
        return True
    # The direct chat command writes a line after the POST, even if curl reports no HTTP status.
    # A normal preflight exit (provider, arguments or rate limit) produces no stdout.
    status = result.stdout.strip().split(b'\n')[-1]
    if (result.returncode > 0 and b'subprocess.TimeoutExpired:' not in result.stderr
            and (not result.stdout or status in (b'400', b'401', b'403', b'404', b'413', b'429')
                 or result.stderr.startswith(b'teams_refused: '))):
        print('Teams ask digest was refused. Will retry.', file=sys.stderr)
        return False
    print('Teams ask digest delivery is unknown.', file=sys.stderr)
    return None


def run_test():
    """Run the configured test command in the foreground, shared by the API and CLI."""
    argv = _argv({'pane': '', 'name': 'Test', 'next': 'Test ping from Tether'})  # no real tab: the link opens Tether
    if argv is None:
        return {'ok': False, 'code': None, 'detail': 'Urgent ping is off: no valid urgent-ping.json config.'}
    try:
        result = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        detail = getattr(exc, 'stderr', None) or getattr(exc, 'stdout', None) or str(exc)
        if isinstance(detail, bytes):
            detail = detail.decode('utf-8', 'replace')
        return {'ok': False, 'code': None, 'detail': detail[-300:]}
    detail = result.stderr or result.stdout or b''
    if isinstance(detail, bytes):
        detail = detail.decode('utf-8', 'replace')
    return {'ok': result.returncode == 0, 'code': result.returncode, 'detail': detail[-300:]}


def test():
    """Run the same foreground test as Settings and show its result."""
    from autonomy_setup import test_ping
    try:
        result = test_ping()
    except ValueError as exc:
        print(str(exc))
        return 1
    if result['code'] is not None:
        print(f'Exit code: {result["code"]}')
        print('Stderr tail:\n' + result['detail'])
    else:
        print(result['detail'])
    return result['code'] if result['code'] is not None else 1


if __name__ == '__main__':
    if sys.argv[1:] == ['test']:
        sys.exit(test())
    sys.exit(__doc__)

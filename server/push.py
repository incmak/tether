"""Web Push notifications for agent state changes (finished, needs approval, needs input)."""
import base64
from contextlib import contextmanager
import errno
import file_lock
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlsplit
from uuid import uuid4
import attention
import injected_prompts
import needs
import paths
from notification_priority import classify

# A private copy of pywebpush lives here; system packages keep priority.
sys.path.append(str(paths.HOME / '.local/share/mobile-tmux/pylib'))
try:
    from cryptography.hazmat.primitives import serialization
    from py_vapid import Vapid02
    from pywebpush import WebPushException, webpush
except ImportError:  # Notifications are optional; the rest of the app must keep working without them.
    webpush = None

KEYS = paths.private_file('push_keys.json')
STORE = paths.CACHE / 'push_subscriptions.json'
MUTED = paths.CACHE / 'push_muted.json'
SETTINGS = paths.CACHE / 'push_settings.json'
DEFAULT_DELIVERY = {'urgent': 'sound', 'important': 'sound', 'low': 'off'}
PANE_LEVELS = ('all', 'important', 'urgent', 'off')
PANE_ID = re.compile(r'^%\d{1,6}$')
SUBJECT = os.environ.get('MOBILE_TMUX_PUSH_SUBJECT') or 'mailto:mobile-tmux@localhost'
PUSH_SERVICES = ('googleapis.com', 'push.services.mozilla.com', 'push.apple.com', 'notify.windows.com')
LOCK = threading.Lock()


def notification_title(entry):
    """The pane's own name followed by the session name."""
    # tmux_session is the session id ("$0"); the name is the label without its ":W.P" pane position.
    session = re.sub(r':\d+\.\d+$', '', entry.get('label') or '')
    pane = entry.get('pane_name') or entry.get('agent_name') or ''
    if session and pane and pane != session:
        return f'{pane} · {session}'
    return pane or session or entry.get('label') or 'Agent'


def available():
    return webpush is not None


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()


class KeyFileError(RuntimeError):
    """An existing VAPID key file cannot be read or is invalid."""


def _read_vapid_keys(path):
    try:
        stored = json.loads(path.read_text())
        if not isinstance(stored, dict):
            raise ValueError('The push key file must contain a JSON object.')
        pem, public = stored.get('private_pem'), stored.get('public')
        if not all(isinstance(key, str) and key for key in (pem, public)):
            raise ValueError('The push key file must contain non-empty private_pem and public strings.')
        return pem, public
    except FileNotFoundError:
        raise
    except (OSError, ValueError, RecursionError) as exc:
        raise KeyFileError(f'{path}: Tether does not replace an existing push key file.') from exc


def _new_vapid_identity():
    vapid = Vapid02()
    vapid.generate_keys()
    pem = vapid.private_pem().decode()
    return pem, b64url(vapid.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))


def _create_vapid_keys(path):
    pem, public = _new_vapid_identity()
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.' + path.name + '.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            json.dump({'private_pem': pem, 'public': public}, out)
            out.flush()
            os.fsync(out.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            return _read_vapid_keys(path)
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV, errno.EMLINK):
                raise
            try:
                return _read_vapid_keys(path)
            except FileNotFoundError:
                os.replace(temporary, path)
        try:
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError:
            pass
        return pem, public
    finally:
        Path(temporary).unlink(missing_ok=True)


def vapid_keys(path=KEYS):
    """Read the server's VAPID identity or create it on first use."""
    try:
        return _read_vapid_keys(path)
    except FileNotFoundError:
        pass
    with LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Older processes use replace without this lock until they restart. Only this version shares the lock.
        with file_lock.exclusive(path.with_name(path.name + '.lock'), legacy=False):
            try:
                return _read_vapid_keys(path)
            except FileNotFoundError:
                pass
            return _create_vapid_keys(path)


def valid_subscription(value):
    if not isinstance(value, dict) or not isinstance(value.get('endpoint'), str) or len(value['endpoint']) > 1000:
        return False
    keys = value.get('keys')
    if not isinstance(keys, dict) or not all(isinstance(keys.get(name), str) and 0 < len(keys[name]) < 200 for name in ('p256dh', 'auth')):
        return False
    parts = urlsplit(value['endpoint'])
    host = parts.hostname or ''
    # The server will POST to this address, so only the browsers' own push services are acceptable.
    return parts.scheme == 'https' and any(host == service or host.endswith('.' + service) for service in PUSH_SERVICES)


def load_strict(store=STORE):
    try:
        data = json.loads(store.read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError('Push subscriptions must be a JSON object.')
    return data


def load(store=STORE):
    try:
        return load_strict(store)
    except (OSError, ValueError):
        return {}


def save(data, store=STORE):
    store.parent.mkdir(parents=True, exist_ok=True)
    temporary = store.with_suffix('.tmp')
    temporary.write_text(json.dumps(data))
    temporary.chmod(0o600)
    temporary.replace(store)


@contextmanager
def _subscription_lock(store):
    """Serialize subscription writes in the server and Friday across each JSON replacement."""
    store.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(store.with_name(store.name + '.lock')):
        yield


def subscribe(subscription, store=STORE):
    if not valid_subscription(subscription):
        raise ValueError('Invalid push subscription.')
    with _subscription_lock(store):
        data = load(store)
        endpoint = subscription['endpoint']
        data[endpoint] = {'subscription': {'endpoint': endpoint, 'keys': subscription['keys']},
                          'created': int(time.time()), 'registration': uuid4().hex}
        save(data, store)


def unsubscribe(endpoint, store=STORE, *, if_current=None):
    """Remove an endpoint. A push failure may only remove the registration it tried."""
    with _subscription_lock(store):
        data = load(store)
        record = data.get(endpoint)
        if record is not None and (if_current is None or record == if_current):
            del data[endpoint]
            save(data, store)


def tmux_run(clock=time.monotonic, _cache={}):
    """Which tmux server run the pane ids belong to. tmux numbers panes again from %0 after a restart."""
    if clock() - _cache.get('at', float('-inf')) > 30:
        try:
            result = subprocess.run([paths.TMUX, 'display-message', '-p', '#{pid}:#{start_time}'], capture_output=True, text=True, timeout=3)
            _cache['run'] = result.stdout.strip() if result.returncode == 0 else ''
        except (OSError, subprocess.TimeoutExpired):
            _cache['run'] = ''
        _cache['at'] = clock()
    return _cache['run']


def _mutes(store):
    try:
        data = json.loads(store.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    result = {}
    for pane, value in data.items():
        if not isinstance(pane, str) or not PANE_ID.fullmatch(pane):
            continue
        # Old boolean mutes were stored as pane -> owning run. They become off.
        if isinstance(value, str):
            value = {'run': value, 'level': 'off'}
        if isinstance(value, dict) and isinstance(value.get('run'), str):
            level = value.get('level')
            if isinstance(level, bool):
                level = 'off' if level else 'all'
            if level in PANE_LEVELS:
                result[pane] = {'run': value['run'], 'level': level}
    return result


def pane_levels(store=MUTED, run=None):
    """Non-default pane levels, scoped to the tmux server run."""
    run = tmux_run() if run is None else run
    return {pane: value['level'] for pane, value in _mutes(store).items() if run and value['run'] == run}


def muted(store=MUTED, run=None):
    """Compatibility for old clients: only off counts as muted."""
    return sorted(pane for pane, level in pane_levels(store, run).items() if level == 'off')


def set_level(session, level, store=MUTED, run=None):
    if not isinstance(session, str) or not PANE_ID.fullmatch(session) or level not in PANE_LEVELS:
        raise ValueError('Invalid pane notification level.')
    run = tmux_run() if run is None else run
    if not run:
        raise ValueError('tmux is not running.')
    with LOCK:
        current = {pane: value for pane, value in _mutes(store).items() if value['run'] == run}
        if level == 'all':
            current.pop(session, None)
        else:
            current[session] = {'run': run, 'level': level}
        save(current, store)
        return {pane: value['level'] for pane, value in current.items()}


def set_muted(session, value, store=MUTED, run=None):
    if not isinstance(value, bool):
        raise ValueError('Invalid pane.')
    levels = set_level(session, 'off' if value else 'all', store, run)
    return sorted(pane for pane, level in levels.items() if level == 'off')


def delivery_settings(store=SETTINGS):
    data = load(store)
    return {level: data.get(level) if data.get(level) in ('sound', 'silent', 'off') else default
            for level, default in DEFAULT_DELIVERY.items()}


def set_delivery(settings, store=SETTINGS):
    if not isinstance(settings, dict) or not settings or any(
            level not in DEFAULT_DELIVERY or value not in ('sound', 'silent', 'off') for level, value in settings.items()):
        raise ValueError('Invalid notification settings.')
    with LOCK:
        current = delivery_settings(store)
        current.update(settings)
        save(current, store)
        return current


def allows(level, priority):
    return priority in {'all': ('urgent', 'important', 'low'), 'important': ('urgent', 'important'),
                        'urgent': ('urgent',), 'off': ()}.get(level, ())


# HTTP client errors that prove the request never reached the push service. Only these retry.
NOT_SENT = frozenset({'ConnectTimeout', 'NewConnectionError', 'NameResolutionError', 'ConnectionRefusedError',
                      'SSLError', 'ProxyError', 'gaierror', 'InvalidURL', 'InvalidSchema', 'MissingSchema'})


def _chain(exc, seen=None):
    """The error, its causes, and the errors it wraps (urllib3 keeps them in .reason and args)."""
    seen = set() if seen is None else seen
    if not isinstance(exc, BaseException) or id(exc) in seen:
        return
    seen.add(id(exc))
    yield exc
    for inner in (exc.__cause__, exc.__context__, getattr(exc, 'reason', None), *getattr(exc, 'args', ())):
        yield from _chain(inner, seen)


def maybe_delivered(exc):
    """True when an HTTP client error came after the request may have reached the push service: a lost answer
    (read timeout, peer closed the connection, broken response). The service may have accepted it, so a retry could
    show the notification twice. Errors that prove nothing was sent, and errors outside the HTTP client, return False."""
    kinds = {kind.__name__ for error in _chain(exc) for kind in type(error).__mro__}
    return 'RequestException' in kinds and not kinds & NOT_SENT


def send_all(payload, urgent=False, store=STORE, sender=None, *, endpoints=None, on_delivered=None, before_each=None):
    """Return the count and report each acceptance. Stop if before_each refuses the next endpoint."""
    sender = sender or webpush
    if sender is None:
        return 0
    pem, _ = vapid_keys()
    delivered = 0
    for endpoint, record in list(load(store).items()):
        if endpoints is not None and endpoint not in endpoints:
            continue
        if before_each is not None and not before_each(endpoint):
            break
        try:
            sender(subscription_info=record['subscription'], data=json.dumps(payload), vapid_private_key=Vapid02.from_pem(pem.encode()),
                   vapid_claims={'sub': SUBJECT}, ttl=3600, headers={'Urgency': 'high' if urgent else 'normal'}, timeout=10)
        except WebPushException as exc:
            if getattr(exc.response, 'status_code', None) in (404, 410):
                unsubscribe(endpoint, store, if_current=record)
        except (OSError, ValueError) as exc:
            if not maybe_delivered(exc):
                continue
            print(f'Web Push answer lost for one browser ({type(exc).__name__}); counted as delivered to avoid a duplicate',
                  file=sys.stderr)
            delivered += 1
            if on_delivered is not None:
                on_delivered(endpoint)
        else:
            delivered += 1
            if on_delivered is not None:
                on_delivered(endpoint)
    return delivered


SUMMARY_LIMIT = 180
RISKY = re.compile(r'\brm\b|\brmdir\b|\bdelete\b|\bdrop\b|\btruncate\b|--force\b|\bpush\b[^|;&]*\s-\w*f\b|reset\s+--hard|\bclean\s+-\w*f|'
                   r'\bdeploy|\bkill\b|\bsudo\b|\bdd\b|\bmkfs|\bchmod\b|\bchown\b|terraform\s+(?:apply|destroy)|kubectl\s+(?:delete|apply)|gcloud\b.*\b(?:delete|deploy)', re.I)


def quick_approval(approval):
    """The approval id when a notification may offer Approve and Deny: a live plain prompt where the screen parser found
    the one-time Yes and the No rows that respond_approval answers with (its `answers`). Plan menus and folder-trust
    prompts need the full view, so they get no buttons."""
    if not isinstance(approval, dict) or not approval.get('actionable') or not approval.get('id'):
        return None
    if approval.get('showWhole'):
        return None  # Approve only where the whole request is on screen (agy's 2-row command chooser, B1391 r1 #5)
    options = [option for option in approval.get('options') or [] if isinstance(option, dict)]
    texts = [str(option.get('text', '')) for option in options]
    answers = approval.get('answers') if isinstance(approval.get('answers'), dict) else {}
    label = {option.get('id'): str(option.get('text', '')) for option in options}
    once = answers.get('approve') in label
    reject_opt = next((o for o in options if o.get('id') == answers.get('reject')), None)
    deny = (re.match(r'No\b', label.get(answers.get('reject'), ''), re.I) is not None
            or (isinstance(reject_opt, dict) and reject_opt.get('kind') == 'reject_once'
                and isinstance(approval.get('acp'), dict)))  # Deny never picks Cancel or Exit.
    special = any(re.search(r'keep planning|trust|auto mode|manually approve', text, re.I) for text in texts)
    summary = ' '.join(re.sub(r'[\u2500-\u257f]', ' ', str(approval.get('text') or '')).split())
    # Risky or long requests are approved in the app, where the whole request is on screen.
    risky = len(summary) > SUMMARY_LIMIT or RISKY.search(summary)
    return approval['id'] if once and deny and not special and not risky else None


def approval_summary(text, limit=SUMMARY_LIMIT):
    """The request in one line, without the box drawing around it."""
    line = ' '.join(re.sub(r'[\u2500-\u257f]', ' ', str(text or '')).split())
    return line if len(line) <= limit else line[:limit - 1].rstrip() + '…'


def reply_summary(text, limit=160):
    """Plain text at the start of a reply, suitable for a notification."""
    text = str(text or '')
    # Tables: text before a table is the preview; a reply that starts with a table reads its rows as "cell · cell".
    lines = text.splitlines()
    first = next((index for index, line in enumerate(lines) if line.lstrip().startswith('|')), None)
    if first is not None and any(line.strip() for line in lines[:first]):
        lines = lines[:first]
    rows = []
    for line in lines:
        if line.lstrip().startswith('|'):
            cells = [cell.strip() for cell in line.strip().strip('|').split('|')]
            line = '' if all(re.fullmatch(r':?-{3,}:?', cell) for cell in cells if cell) else ' · '.join(cell for cell in cells if cell)
        rows.append(line)
    text = '\n'.join(rows)
    text = re.sub(r'(?ms)^\s*(`{3,}|~{3,})[^\n]*\n.*?(?:^\s*\1\s*$|\Z)', ' [code] ', text)
    text = re.sub(r'!?\[([^\]]*)\]\([^\n]*?\)', r'\1', text)
    text = re.sub(r'(?m)^\s*\[[^\]]+\]:\s+\S+.*$', '', text)
    text = re.sub(r'\[([^\]]+)\]\[[^\]]*\]', r'\1', text)
    text = re.sub(r'(?m)^\s*(?:#{1,6}\s+|[-*+•]\s+|\d+[.)]\s+|>\s*)', '', text)
    text = re.sub(r'(?m)^\s*(?:[-=*_]\s*){3,}$', '', text)
    text = re.sub(r'[*`~]', '', text)
    text = re.sub(r'(?<!\w)_|_(?!\w)', '', text)
    return approval_summary(text, limit)


class Notifier:
    """Turns agent state changes into notifications, once per change and never while the page is being watched."""

    MESSAGES = {'done': 'Finished', 'approval': 'Needs approval', 'input': 'Needs your input'}

    def __init__(self, send, watching=lambda session: False, settle=4, minimum_work=5, clock=time.monotonic, muted=lambda: (), reply=lambda entry: '', context=None, levels=lambda: {}, delivery=lambda: DEFAULT_DELIVERY, finished_low=lambda entry: False, project_level=lambda entry: 'all'):
        self.send, self.watching, self.settle, self.minimum_work, self.clock, self.muted = send, watching, settle, minimum_work, clock, muted
        self.reply, self.context, self.levels, self.delivery = reply, context, levels, delivery
        self.finished_low, self.project_level = finished_low, project_level
        self.seen = {}
        self.holds = needs.AutoBlockHold()

    def observe(self, entry, status, *, opened_by_tab=False):
        if not isinstance(status, dict):
            return
        if status.get('state') == 'Working' and status.get('backgroundWait') is True:
            # B1368: the turn ended and only a background agent runs. Count the turn as done, as the UI shows it.
            # A copy: the caller's status keeps Working for every other reader. Another state (auto_resume's
            # Stopped overlay) keeps its own meaning, as in paneState.shownState.
            status = dict(status, state='Idle')
        state, now = status.get('state'), self.clock()
        record = self.seen.setdefault(entry['id'], {'state': state, 'since': now, 'worked': None, 'sent': None})
        if state != record['state']:
            record['state'], record['since'] = state, now
        if state == 'Working':
            self.holds.forget(entry['id'])
            record['worked'] = record['worked'] if record['worked'] is not None else now
            record['sent'] = None
            return
        kind, token = None, None
        pending = {}
        if state == 'Approval':
            pending = status.get('approval') if isinstance(status.get('approval'), dict) else {}
            kind, token = 'approval', pending.get('text_id') or pending.get('id')
        elif state == 'Input needed':
            kind, token = 'input', (status.get('attention') or {}).get('id')
        elif state == 'Idle' and record['worked'] is not None and record['since'] - record['worked'] >= self.minimum_work:
            kind = 'done'
        if state == 'Idle' and kind is None and record['worked'] is not None and now - record['since'] >= self.settle:
            record['worked'] = None  # a turn too short to be worth a notification
        if self.holds.holding(entry['id'], token if kind in ('approval', 'input') else None, status, now):
            return
        if kind is None or now - record['since'] < self.settle or record['sent'] == (kind, token):
            return
        if kind == 'done':
            record['worked'] = None  # one chance: a skipped finish was seen or is old news, so it never goes later
        if self.watching(entry['id']) or entry['id'] in self.muted():
            return
        reply, records, unknown = '', [], False
        ask = status.get('attention') if isinstance(status.get('attention'), dict) else {}
        if kind == 'done' or (kind == 'input' and not (ask.get('question') or ask.get('text'))):
            try:
                if self.context:
                    reply, records = self.context(entry)
                else:
                    reply = self.reply(entry)
            except injected_prompts.ReceiptsUnreadable:
                unknown = True  # An unreadable prompt source counts as background. The notification is still sent.
            except Exception:  # A broken transcript must not prevent delivery.
                pass
        priority, preview = classify(kind, entry.get('agent'), records, reply, entry=entry, source_unknown=unknown)
        if kind == 'done' and priority == 'important' and (self.finished_low(entry) or opened_by_tab):
            priority = 'low'
        mode = self.delivery().get(priority, DEFAULT_DELIVERY[priority])
        # A project limits its tabs: a tab can be quieter than its project, not louder.
        if mode == 'off' or not allows(self.levels().get(entry['id'], 'all'), priority) or not allows(self.project_level(entry), priority):
            return
        payload = {'title': notification_title(entry), 'body': self.MESSAGES[kind], 'tag': 'session-' + entry['id'],
                   'session': entry['id'], 'priority': priority, 'silent': mode == 'silent', 'url': '/mobile/#session=' + quote(entry['id'], safe='')}
        if kind == 'done':
            if priority == 'urgent':
                if urgent := attention.urgent_text(reply):
                    payload['body'] = 'Urgent: ' + urgent
                else:
                    _, question = attention.reply_ask(reply)
                    payload['body'] = 'Needs you: ' + question if question else 'Needs you'
            elif skipped := attention.not_checked_text(reply):
                payload['body'] = 'Not checked: ' + skipped  # B1546: a partial check never reads as a full one
            elif summary := reply_summary(preview):
                payload['body'] = summary
        else:
            summary = (approval_summary(pending.get('text')) if kind == 'approval'
                       else reply_summary(ask.get('question') or ask.get('text')) or reply_summary(preview))
            if summary:
                payload['body'] += ': ' + summary
        quick = quick_approval(pending)
        if quick:
            # The service worker answers with this request instance's id.
            payload.update(approval=quick, thread=entry.get('thread'))
            if entry.get('agent') == 'antigravity' and entry.get('agent_channel') != 'acp':
                payload['deny'] = False  # Approve and Open only: a quick Deny is not bound to the verified chooser (B967).
            if 'holdEpoch' in status:
                payload['holdEpoch'] = status['holdEpoch']
        record['sent'] = (kind, token)  # only now: an open ask that was watched, muted or off goes when that ends
        self.send(payload, priority == 'urgent')

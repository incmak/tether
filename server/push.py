"""Web Push notifications for agent state changes (finished, needs approval, needs input)."""
import base64
from contextlib import contextmanager
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlsplit
from uuid import uuid4
import attention
import injected_prompts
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
TURNS = paths.CACHE / 'push_turns.json'
TURN_RETENTION = 7 * 86400
TURN_SENDS = 32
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


def vapid_keys(path=KEYS):
    """The server's VAPID identity, created on first use and kept private to the owner."""
    with LOCK:
        try:
            stored = json.loads(path.read_text())
            return stored['private_pem'], stored['public']
        except (OSError, ValueError, KeyError):
            pass
        vapid = Vapid02()
        vapid.generate_keys()
        pem = vapid.private_pem().decode()
        public = b64url(vapid.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps({'private_pem': pem, 'public': public}))
        temporary.chmod(0o600)
        temporary.replace(path)
        return pem, public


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
    fd = os.open(store.with_name(store.name + '.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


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
    """The approval id when a notification may offer Approve and Deny: a live plain prompt with a one-time Yes and a No.
    Plan menus and folder-trust prompts need the full view, so they get no buttons."""
    if not isinstance(approval, dict) or not approval.get('actionable') or not approval.get('id'):
        return None
    texts = [str(option.get('text', '')) for option in approval.get('options') or [] if isinstance(option, dict)]
    once = any(re.match(r'Yes\b', text, re.I) and not re.search(r'always|don.t ask|remember|auto|manually|trust', text, re.I) for text in texts)
    deny = any(re.match(r'No\b', text, re.I) for text in texts)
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

    def __init__(self, send, watching=lambda session: False, settle=4, minimum_work=5, clock=time.monotonic, muted=lambda: (), reply=lambda entry: '', context=None, levels=lambda: {}, delivery=lambda: DEFAULT_DELIVERY, finished_low=lambda entry: False, finished_at=lambda entry: None):
        self.send, self.watching, self.settle, self.minimum_work, self.clock, self.muted = send, watching, settle, minimum_work, clock, muted
        self.reply, self.context, self.levels, self.delivery = reply, context, levels, delivery
        self.finished_low = finished_low
        self.finished_at = finished_at  # Unix time of the transcript's latest reply, or None
        self.seen = {}
        self.turns_file = TURNS
        self.turns = load(self.turns_file)

    @staticmethod
    def _valid_turn(turn, cutoff):
        return (isinstance(turn, dict) and 'thread' in turn and type(turn.get('ended_at')) in (int, float)
                and isinstance(turn.get('sends'), list) and all(type(sent) in (int, float) for sent in turn['sends'])
                and max([turn['ended_at'], *turn['sends']]) >= cutoff)

    def _turn(self, entry, now):
        """The pane's proof for its current conversation: Mak's sends after the last turn end. Call with LOCK held."""
        cutoff = now - TURN_RETENTION
        self.turns = {pane: turn for pane, turn in self.turns.items() if self._valid_turn(turn, cutoff)}
        turn = self.turns.get(entry['id'])
        if turn is None or turn['thread'] != entry.get('thread'):
            turn = self.turns[entry['id']] = {'thread': entry.get('thread'), 'sends': [], 'ended_at': 0}
        return turn

    def _save_turns(self):
        try:
            save(self.turns, self.turns_file)
        except OSError as exc:
            print(f'Could not save push turn history: {exc}', file=sys.stderr)

    def user_delivery(self, entry):
        with LOCK:
            now = time.time()
            turn = self._turn(entry, now)
            turn['sends'] = [*turn['sends'], now][-TURN_SENDS:]
            self._save_turns()

    def _turn_end(self, entry, at):
        """End the turn at Unix time at. Return whether Mak sent a message to the tab during it.
        A send after at, such as one during the settle window, stays for the next turn."""
        with LOCK:
            turn = self._turn(entry, time.time())
            user_turn = any(turn['ended_at'] < sent <= at for sent in turn['sends'])
            turn['ended_at'] = max(turn['ended_at'], at)
            turn['sends'] = [sent for sent in turn['sends'] if sent > turn['ended_at']]
            self._save_turns()
            return user_turn

    def _reconcile(self, entry):
        """The first usable status after a restart is Idle, so this notifier did not see the last turn end.
        A reply written at or after a saved send shows that the turn with that send ended."""
        with LOCK:
            turn = self.turns.get(entry['id'])
            if not (self._valid_turn(turn, time.time() - TURN_RETENTION) and turn['thread'] == entry.get('thread')
                    and turn['sends']):
                return
            first = min(turn['sends'])
        try:
            finished = self.finished_at(entry)
        except Exception:  # an unreadable transcript keeps the proof
            return
        if type(finished) in (int, float) and finished >= first:
            self._turn_end(entry, finished)

    def observe(self, entry, status, *, opened_by_tab=False):
        if not isinstance(status, dict):
            return
        state, now = status.get('state'), self.clock()
        record = self.seen.get(entry['id'])
        if record is None:
            record = self.seen[entry['id']] = {'state': state, 'since': now, 'since_at': time.time(), 'worked': None,
                                               'sent': None, 'reconcile': True}
        if record['reconcile'] and state in ('Idle', 'Working', 'Approval', 'Input needed'):
            # Only Idle before any turn activity means a turn ended unseen. Unavailable and other states wait.
            record['reconcile'] = False
            if state == 'Idle':
                self._reconcile(entry)
        if state != record['state']:
            record['state'], record['since'], record['since_at'] = state, now, time.time()
        if state == 'Working':
            record['worked'] = record['worked'] if record['worked'] is not None else now
            record['sent'] = None
            return
        kind, token = None, None
        if state == 'Approval':
            kind, token = 'approval', (status.get('approval') or {}).get('id')
        elif state == 'Input needed':
            kind, token = 'input', (status.get('attention') or {}).get('id')
        elif state == 'Idle' and record['worked'] is not None and record['since'] - record['worked'] >= self.minimum_work:
            kind = 'done'
        if state == 'Idle' and kind is None and record['worked'] is not None and now - record['since'] >= self.settle:
            record['worked'] = None  # a turn too short to be worth a notification
            self._turn_end(entry, record['since_at'])
        if kind is None or now - record['since'] < self.settle or record['sent'] == (kind, token):
            return
        record['sent'] = (kind, token)
        user_turn = False
        if kind == 'done':
            record['worked'] = None
            user_turn = self._turn_end(entry, record['since_at'])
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
        if kind == 'done' and priority == 'important' and (self.finished_low(entry) or (opened_by_tab and not user_turn)):
            priority = 'low'
        mode = self.delivery().get(priority, DEFAULT_DELIVERY[priority])
        if mode == 'off' or not allows(self.levels().get(entry['id'], 'all'), priority):
            return
        payload = {'title': notification_title(entry), 'body': self.MESSAGES[kind], 'tag': 'session-' + entry['id'],
                   'session': entry['id'], 'priority': priority, 'silent': mode == 'silent', 'url': '/mobile/#session=' + quote(entry['id'], safe='')}
        pending = status.get('approval') if kind == 'approval' and isinstance(status.get('approval'), dict) else {}
        if kind == 'done':
            if priority == 'urgent':
                if urgent := attention.urgent_text(reply):
                    payload['body'] = 'Urgent: ' + urgent
                else:
                    _, question = attention.reply_ask(reply)
                    payload['body'] = 'Needs you: ' + question if question else 'Needs you'
            elif summary := reply_summary(preview):
                payload['body'] = summary
        else:
            summary = (approval_summary(pending.get('text')) if kind == 'approval'
                       else reply_summary(ask.get('question') or ask.get('text')) or reply_summary(preview))
            if summary:
                payload['body'] += ': ' + summary
        quick = quick_approval(pending)
        if quick:
            # The service worker answers with this exact id; the server refuses it once the prompt on screen changes.
            payload.update(approval=quick, thread=entry.get('thread'))
        self.send(payload, priority == 'urgent')

"""Attention mode: one "ask" per pane that waits on you, kept until you answer it, mark it handled or snooze it.

An ask starts when a turn ends with "Needs you: yes", or when the pane shows an approval, a plan or a question
(needs.summary). It clears when you send text to the pane, press Handled, or the next turn ends without
"Needs you: yes". A prompt ask also clears when it leaves the screen. A reply ask follows its conversation
when the conversation returns to a live pane. Opening the tab only marks it opened.
Urgent asks get a three-minute grace period before an unopened ask can send a Teams ping.
Full-auto blocking replies can get one daily Teams follow-up before the stale rule moves them to Later.
The state lives in one JSON file (paths.ATTENTION), written atomically, so asks survive a restart.
"""
from contextlib import contextmanager
from datetime import datetime
from functools import partial
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import audit
import damaged_file
import needs
import paths
import tether_zone
import urgent_ping
from notification_priority import status_line

PREFIX = '/mobile/api/attention'
ACTIONS = ('handled', 'snooze', 'opened', 'later', 'back')
SNOOZE = 24 * 3600
STALE = 24 * 3600
STALE_RETRY = 600
AUTOMATION_HISTORY = 7 * 86400
RETENTION = 30 * 86400
TURN_REFRESH_INTERVAL = 86400
TURN_HISTORY_LIMIT = 50
URGENT_GRACE = 180
AGENT_SEND_TTL = 600  # seconds an unstarted agent send protects an open reply ask from auto-clearing (B1405)
AGENT_END_GRACE = 60  # seconds after an agent turn ends to accept a late-flushed reply (B1405 r2 B2)
SEND_TRIES = 3  # an urgent ping or a daily summary that was not sent is tried again, at most this often
SEND_RETRY = 660  # seconds between tries: longer than one try, and than the ping limit of one per tab in 600 s
FOLLOWUP_LIMIT = 8
FOLLOWUP_RETRY = 3600
STORE_MAPS = ('asks', 'seen', 'turns', 'legacy', 'parked', 'deferred_alerts')
LIMIT = 160
CALL_LIMIT = 300
QUIET = 8  # seconds after you answer a prompt in which the same prompt, still on screen, does not start a new ask
AGENTS = ('claude', 'codex', 'antigravity')
ENDED = ('Idle', 'Stopped')  # the turn is over, so the transcript's last reply is final
PANE = re.compile(r'^%\d{1,6}$')
ASK_ID = re.compile(r'[0-9a-f]{12}')
LEAD = r'(?:(?:[-•>]|\d{1,2}[.)])\s*)?'  # a bullet, quote or list number before the label
NEXT = re.compile(r'^' + LEAD + r'Next:\s*(.+)$', re.I)
URGENT = re.compile(r'^' + LEAD + r'\**Urgent:\**\s*(.+)$', re.I)
BLOCKING_HEADING = 'what i need from you:'
# B1546: a line that says what a partial check skipped. A quote, code span or a mid-sentence phrase is not one.
NOT_CHECKED = re.compile(r'^' + LEAD + r'(?:\*\*|__)?Not checked(?:\*\*|__)?\s*:(?:\*\*|__)?\s*(.*)$', re.I)
LIST_ITEM = re.compile(r'^(?:[-*+•]|\d{1,2}[.)])\s+(.+)$')
ORDERED_ITEM = re.compile(r'^\d+[.)]\s+\S')
FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})(.*)$')


class AttentionError(Exception):
    pass


def _local_midnight(now, tz=None):
    """The first instant of today in the Tether zone."""
    if tz is None:
        tz = tether_zone.zone()
    return tether_zone.day_start(datetime.fromtimestamp(now, tz).date(), tz=tz)


def _clip(text):
    text = ' '.join(str(text or '').split())
    return text if len(text) <= LIMIT else text[:LIMIT - 1].rstrip() + '…'


def reply_ask(reply):
    """('yes' | 'no' | None, the "Next:" text): the reply's last line that starts with "Next:", else its last line."""
    status, lines = status_line(reply)
    plain = [re.sub(r'[*`]', '', line).strip() for line in lines]
    plain = [line for line in plain if line]
    found = next((match[1] for match in map(NEXT.match, reversed(plain)) if match), None)
    return status, _clip(found if found is not None else (plain[-1] if plain else ''))


def blocking_reply(reply):
    """Recognize the numbered action or decision section at the end of a non-urgent reply."""
    status, lines = status_line(reply)
    if status != 'yes' or urgent_text(reply):
        return False
    footer = []
    fence = ''
    for line in lines:
        if match := FENCE.match(line):
            if not fence:
                fence = match[1]
            elif match[1].startswith(fence) and not match[2].strip():
                fence = ''
        elif not fence and (plain := re.sub(r'[*`]', '', line).strip()):
            footer.append(plain)
    if fence or len(footer) < 3 or not NEXT.fullmatch(footer[-1]):
        return False
    heading = next((i for i in range(len(footer) - 2, -1, -1)
                    if footer[i].lstrip('# ').lower() == BLOCKING_HEADING), None)
    return heading is not None and heading + 1 < len(footer) - 1 and bool(ORDERED_ITEM.match(footer[heading + 1]))


def urgent_text(reply):
    """The last Urgent: question, without Markdown emphasis, or None."""
    for line in reversed(str(reply or '').splitlines()):
        match = URGENT.match(line.strip().replace('`', ''))
        if match:
            return _clip(re.sub(r'[*`]', '', match[1])) or None
    return None


def not_checked_text(reply):
    """What the reply's first "Not checked:" line says it skipped, or None. A bare label takes the list below it."""
    lines, fence = [], ''
    for line in str(reply or '').splitlines():
        if match := FENCE.match(line):
            if not fence:
                fence = match[1]
            elif match[1].startswith(fence) and not match[2].strip():
                fence = ''
            lines.append('')
        else:
            lines.append('' if fence else line.strip())
    for at, line in enumerate(lines):
        if not (match := NOT_CHECKED.match(line)):
            continue
        text = match[1]
        if not text.strip():
            rest = lines[at + 1:]
            while rest and not rest[0]:
                rest.pop(0)
            items = []
            for item in rest:
                if not (found := LIST_ITEM.match(item)):
                    break
                items.append(found[1])
            text = '; '.join(items) if items else (rest[0] if rest else '')
        return _clip(re.sub(r'[*`]', '', text)) or None
    return None


def call_text(reply):
    """The Urgent line directly above the final Needs you: yes line."""
    status, lines = status_line(reply)
    if status != 'yes':
        return None
    line = next((line.strip() for line in reversed(lines) if line.strip()), '')
    match = URGENT.match(line.replace('`', ''))
    if not match:
        return None
    text = ' '.join(re.sub(r'[*`]', '', match[1]).split())
    return (text if len(text) <= CALL_LIMIT else text[:CALL_LIMIT - 1].rstrip() + '…') or None


def _digest(text):
    return hashlib.sha256(str(text or '').encode('utf-8', 'replace')).hexdigest()[:24]


def age_text(seconds):
    if seconds < 3600:
        return f'{max(1, int(seconds // 60))} minutes'
    if seconds < 48 * 3600:
        hours = int(seconds // 3600)
        return '1 hour' if hours == 1 else f'{hours} hours'
    return f'{int(seconds // 86400)} days'


def _send_ping(ask, finish):
    """Start the ping. False: it did not start. None: finish(sent) gets the result from the ping's own thread."""
    def run(argv, **options):
        sent = False
        try:
            result = subprocess.run(argv, **options)
            sent = result.returncode == 0
            return result
        except subprocess.TimeoutExpired:
            sent = True  # it may have gone out: do not send it twice
            raise
        finally:
            finish(sent)
    return None if urgent_ping.send(ask, runner=run) else False


class Attention:
    """Live asks and dismissed prompts belong to panes. Turns read and parked reply asks belong to conversations.

    checked remembers the conversation and live turn-end marker for each pane with a successful reply read.
    latest ties the transcript's latest reply occurrence to that marker.
    """

    def __init__(self, path=None, clock=time.time, on_urgent=None, log=audit):
        self.path, self.clock = Path(path or paths.ATTENTION), clock
        self.on_urgent, self.log = on_urgent, log
        self.lock = threading.Lock()
        self._followup_running = False
        self._failed_moves, self._failed_undos = {}, {}
        self._alert_misses, self._seen_alert_misses, self._deferred_alert_misses = {}, {}, {}
        self.checked, self.latest, self.quiet = {}, {}, {}
        self._needs_save = False
        self._damaged = None  # why the file on disk could not be used; _save keeps a copy before it replaces it
        data = self._load()
        self.asks, self.seen, self.digest = data['asks'], data['seen'], data['digest']
        self.turns, self.parked, self.deferred_alerts = data['turns'], data['parked'], data['deferred_alerts']
        self.legacy, self.rules = data['legacy'], data['rules']
        self.undos = data['undos']
        self.followup = data['followup']

    def _load(self):
        try:
            data = json.loads(self.path.read_text())
            if not isinstance(data, dict) or any(not isinstance(data.get(key) or {}, dict) for key in STORE_MAPS):
                raise ValueError('unknown shape')
        except FileNotFoundError:
            data = {}
        except (OSError, ValueError, RecursionError) as exc:
            print(f'Attention: could not read the saved asks: {exc!r}', file=sys.stderr)
            data, self._damaged = {}, exc
        asks = {pane: ask for pane, ask in (data.get('asks') or {}).items()
                if isinstance(ask, dict) and PANE.match(str(pane))
                and ask.get('kind') in ('reply', 'approval', 'plan', 'question', 'alert')
                and isinstance(ask.get('since'), (int, float))}
        seen = {pane: value for pane, value in (data.get('seen') or {}).items() if isinstance(value, dict)}
        turns = {thread: value for thread, value in (data.get('turns') or {}).items()
                 if isinstance(value, dict) and isinstance(value.get('turn'), (str, int))
                 and isinstance(value.get('at'), (int, float))}
        for value in turns.values():
            latest = value['turn']
            history = value.get('history')
            if not isinstance(history, list):
                history = []
            older = [turn for turn in history if isinstance(turn, (str, int)) and turn != latest]
            value['history'] = older[-(TURN_HISTORY_LIMIT - 1):] + [latest]
        legacy = {thread: value for thread, value in (data.get('legacy') or {}).items()
                  if thread not in turns and isinstance(value, dict) and isinstance(value.get('reply'), str)
                  and isinstance(value.get('at'), (int, float))}
        now = self.clock()
        for value in (*seen.values(), *asks.values()):
            thread, reply = value.get('thread'), value.pop('reply', None)
            if isinstance(thread, str) and thread and isinstance(reply, str) and reply:
                self._needs_save = True
                if thread not in turns:
                    legacy.setdefault(thread, {'reply': reply, 'at': now})
        parked = {thread: ask for thread, ask in (data.get('parked') or {}).items()
                  if isinstance(ask, dict) and ask.get('kind') == 'reply' and ask.get('thread') == thread
                  and isinstance(ask.get('since'), (int, float)) and isinstance(ask.get('parked_at'), (int, float))}
        deferred_alerts = {pane: ask for pane, ask in (data.get('deferred_alerts') or {}).items()
                           if isinstance(ask, dict) and PANE.match(str(pane))
                           and ask.get('kind') == 'alert' and isinstance(ask.get('since'), (int, float))}
        for ask in (*asks.values(), *parked.values(), *deferred_alerts.values()):
            ask_id = ask.get('id')
            if not isinstance(ask_id, str) or not ASK_ID.fullmatch(ask_id):
                ask.update(id=secrets.token_hex(6), asked_at=ask['since'])
                self._needs_save = True
            elif type(ask.get('asked_at')) not in (int, float):
                ask['asked_at'] = ask['since']
                self._needs_save = True
            later = ask.get('later')
            if not isinstance(ask.get('moved'), list):
                # moved lists the saved rule moves of this occurrence. A rule-Later ask records at least its own.
                ask['moved'] = [later['entry']] if isinstance(later, dict) and later.get('by') == 'rule' and later.get('entry') else []
                self._needs_save = True
        rules = data.get('rules')
        stale = rules.get('stale') if isinstance(rules, dict) else None
        digest = data.get('digest') if isinstance(data.get('digest'), dict) else {}
        hour, tries, retry_at = digest.get('hour'), digest.get('tries'), digest.get('retry_at')
        followup = data.get('followup') if isinstance(data.get('followup'), dict) else {}
        day, retry = followup.get('day'), followup.get('retry_at')
        saved_undos = data.get('undos')
        if not isinstance(saved_undos, dict):
            saved_undos = {}
        undos = {entry_id: item for entry_id, item in saved_undos.items()
                 if isinstance(entry_id, str) and isinstance(item, dict)
                 and type(item.get('at')) in (int, float) and -float('inf') < item['at'] < float('inf')
                 and all(isinstance(item.get(key), str) for key in ('pane', 'thread', 'ask'))
                 and isinstance(item.get('actor'), dict)}
        return {'asks': asks, 'seen': seen, 'turns': turns, 'parked': parked, 'deferred_alerts': deferred_alerts,
                'legacy': legacy, 'undos': undos,
                'followup': {'day': day if isinstance(day, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', day) else '',
                             'retry_at': retry if type(retry) in (int, float) and 0 < retry < float('inf') else 0},
                'rules': {'stale': stale if isinstance(stale, bool) else True},
                'digest': {'enabled': digest.get('enabled') is True,
                           'hour': hour if isinstance(hour, int) and 0 <= hour <= 23 else 9,
                           'sent': digest.get('sent') if isinstance(digest.get('sent'), str) else None,
                           'day': digest.get('day') if isinstance(digest.get('day'), str) else None,
                           'tries': tries if type(tries) is int else 0,
                           'retry_at': retry_at if type(retry_at) in (int, float) else 0}}

    def _prune(self, now):
        changed = False
        for store, field in ((self.turns, 'at'), (self.parked, 'parked_at'), (self.legacy, 'at')):
            expired = [thread for thread, value in store.items()
                       if value[field] < now - RETENTION and not value.get('later')]
            for thread in expired:
                del store[thread]
            changed = bool(expired) or changed
        expired_undos = [entry_id for entry_id, item in self.undos.items() if item['at'] < now - AUTOMATION_HISTORY]
        for entry_id in expired_undos:
            del self.undos[entry_id]
            self._failed_undos.pop(entry_id, None)
        return changed or bool(expired_undos)

    def _save(self, now):
        """Write atomically and report whether the state reached disk."""
        self._prune(now)
        temp = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self._damaged:
                damaged_file.keep(self.path, self._damaged)
                self._damaged = None
            fd, temp = tempfile.mkstemp(prefix='.attention-', dir=self.path.parent)
            with os.fdopen(fd, 'w') as stream:
                json.dump({'version': 1, 'asks': self.asks, 'seen': self.seen, 'digest': self.digest,
                           'turns': self.turns, 'parked': self.parked, 'deferred_alerts': self.deferred_alerts,
                           'legacy': self.legacy, 'rules': self.rules, 'undos': self.undos,
                           'followup': self.followup}, stream)
            os.replace(temp, self.path)
            self._needs_save = False
        except OSError:
            if temp is not None:
                try:
                    os.unlink(temp)
                except OSError:
                    pass
            return False
        return True

    def _save_user(self, now):
        """Save a user write under the state lock and roll back pruning if it fails."""
        before = self.turns.copy(), self.parked.copy(), self.legacy.copy()
        before_undos = self.undos.copy(), self._failed_undos.copy()
        if not self._save(now):
            self.turns, self.parked, self.legacy = before
            self.undos, self._failed_undos = before_undos
            raise AttentionError('Could not save. Try again.')

    @staticmethod
    def public(ask):
        later = ask.get('later')
        return dict({key: ask.get(key) for key in ('id', 'asked_at', 'pane', 'thread', 'since', 'next', 'kind',
                                                  'opened', 'snoozed_until')},
                    urgent=ask.get('urgent', False),
                    later={key: later.get(key) for key in ('at', 'by', 'entry')} if later else None)

    @staticmethod
    def _matches_thread(ask, thread):
        stored = ask.get('thread') or None
        given = thread or None
        if stored == given:
            return True
        return ask.get('kind') == 'alert' and stored is None and (
            given is None or (isinstance(given, str) and given.startswith('pending-')))

    def ask(self, pane, thread=None, *, nonblocking=False):
        """The pane's ask for the session list, or None. Snoozed asks are included; snoozed_until says until when."""
        if not self.lock.acquire(blocking=not nonblocking):
            raise RuntimeError('Tether could not check the open question. Try again.')
        try:
            ask = self.asks.get(pane)
            return self.public(ask) if ask and self._matches_thread(ask, thread) else None
        finally:
            self.lock.release()

    @contextmanager
    def holding(self, pane, thread, ask_id, *, due=False):
        """Hold the lock and report whether the ask is current. With due, an ask in Later or still snoozed is not.

        Keep the body short (one tmux call). Do not call other Attention methods because the lock is not reentrant.
        """
        now = self.clock() if due else None
        with self.lock:
            ask = self.asks.get(pane)
            current = ask is not None and self._matches_thread(ask, thread) and ask['id'] == ask_id
            if current and due:
                current = not ask.get('later') and (ask.get('snoozed_until') or 0) <= now
            yield current

    def reply_identity(self, pane, thread):
        """The open reply ask and its transcript turn, read together."""
        with self.lock:
            ask = self.asks.get(pane)
            if ask and ask['kind'] == 'reply' and ask.get('thread') == thread and ask.get('turn') is not None:
                return self.public(ask), ask['turn']
        return None, None

    def waiting(self):
        """Asks in the queue, oldest first."""
        now = self.clock()
        with self.lock:
            asks = [self.public(ask) for ask in self.asks.values()
                    if not ask.get('later') and (not ask.get('snoozed_until') or ask['snoozed_until'] <= now)]
        return sorted(asks, key=lambda ask: ask['since'])

    def later_asks(self):
        with self.lock:
            asks = [self.public(ask) for ask in self.asks.values() if ask.get('later')]
        return sorted(asks, key=lambda ask: ask['later']['at'], reverse=True)

    def snoozed(self):
        now = self.clock()
        with self.lock:
            return sum(1 for ask in self.asks.values() if ask.get('snoozed_until') and ask['snoozed_until'] > now)

    def _start(self, pane, thread, kind, text, now):
        self.asks[pane] = {'id': secrets.token_hex(6), 'asked_at': now, 'pane': pane, 'thread': thread,
                           'since': now, 'next': _clip(text), 'kind': kind, 'opened': False, 'snoozed_until': None,
                           'later': None, 'stay': False, 'back_at': None}

    @staticmethod
    def _active_alert(ask, now):
        return bool(ask and ask.get('kind') == 'alert' and not ask.get('later')
                    and (ask.get('snoozed_until') or 0) <= now)

    def raise_alert(self, pane, thread, text, *, process_key=None, urgent=True, now=None):
        """Raise a persistent security/runtime alert ask on a pane (e.g. post-start sandbox failure, B1514)."""
        if not PANE.fullmatch(str(pane or '')):
            return None
        now = self.clock() if now is None else now
        thread = thread or None
        with self.lock:
            previous = self.asks.get(pane)
            if previous and previous.get('kind') == 'reply' and previous.get('thread'):
                self.parked[previous['thread']] = dict(previous, parked_at=now)
            if process_key:
                seen = self.seen.setdefault(pane, {'thread': thread})
                seen['sandbox_alert'] = process_key
                if thread is not None:
                    seen['thread'] = thread
            self._alert_misses.pop(pane, None)
            self._seen_alert_misses.pop(pane, None)
            self.deferred_alerts.pop(pane, None)
            self._deferred_alert_misses.pop(pane, None)
            self._start(pane, thread, 'alert', text, now)
            ask = self.asks[pane]
            ask['urgent'] = bool(urgent)
            if process_key:
                ask['process'] = process_key
            if urgent:
                ask.update(ping_due=now + URGENT_GRACE, pinged=False, ping_try=None)
            self._save(now)
            return self.public(ask)

    def was_alerted(self, pane, process_key):
        """True when this pane+process already raised a sandbox alert (survives restarts)."""
        if not process_key:
            return False
        with self.lock:
            return self.seen.get(pane, {}).get('sandbox_alert') == process_key

    @staticmethod
    def _end_snooze(ask, now):
        if ask.get('snoozed_until') and ask['snoozed_until'] <= now:
            ask.update(snoozed_until=None, back_at=now)
            return True
        return False

    def observe(self, entries, status_of, reply_of, finished_of=lambda entry: None, version_of=lambda entry: None,
                *, followup_for=lambda entry: None):
        """Start and clear asks from the live session list. Read (reply, turn id) from reply_of(entry) once the
        conversation is idle or stopped. Retry empty reads. After a successful read, read again only when the
        conversation, the live turn end finished_of(entry) or the transcript version version_of(entry) changes, so a
        record that was still being written is read again once it is complete. A reply without a turn id can start
        an ask only after the live turn end changed while this process runs; a file change alone is not enough.
        """
        now = self.clock()
        live = {}
        live_proc = {}
        moved, followups = False, []
        for entry in entries:
            pane = entry['id']
            if entry.get('agent') in AGENTS and PANE.fullmatch(pane) and not (entry.get('ambiguous') or entry.get('canary')):
                live[pane] = None if entry.get('pending_conversation') else (entry.get('thread') or None)
                if entry.get('owner_pid') is not None and entry.get('process_start'):
                    live_proc[pane] = f"{entry['owner_pid']}:{entry['process_start']}"
        with self.lock:
            changed = self._needs_save
            for thread in live.values():
                turn = self.turns.get(thread)
                if turn and turn['at'] < now - TURN_REFRESH_INTERVAL:
                    turn['at'] = now
                    changed = True
            changed = self._prune(now) or changed
            if self.undos:
                self._flush_undos(now)
            for store in (self.asks, self.seen):
                for pane in list(store):
                    thread = live.get(pane, False)
                    value = store[pane]
                    previous_thread = value.get('thread') or None
                    if store is self.asks and value.get('kind') == 'alert':
                        proc_key = live_proc.get(pane)
                        alert_proc = value.get('process')
                        if thread is not False and (not alert_proc or not proc_key or alert_proc == proc_key):
                            self._alert_misses.pop(pane, None)
                            if thread is not None and thread != previous_thread:
                                value['thread'] = thread
                                changed = True
                            continue
                        # Tolerate a one-tick discovery/owner_pid flicker before dropping a live alert (B1523).
                        misses = self._alert_misses.get(pane, 0) + 1
                        if misses < 2:
                            self._alert_misses[pane] = misses
                            continue
                        self._alert_misses.pop(pane, None)
                        del store[pane]
                        changed = True
                        continue
                    if store is self.seen and value.get('sandbox_alert'):
                        proc_key = live_proc.get(pane)
                        if thread is not False and (not proc_key or value['sandbox_alert'] == proc_key):
                            self._seen_alert_misses.pop(pane, None)
                            if thread is not None and thread != previous_thread:
                                value['thread'] = thread
                                changed = True
                            continue
                        misses = self._seen_alert_misses.get(pane, 0) + 1
                        if misses < 2:
                            self._seen_alert_misses[pane] = misses
                            continue
                        self._seen_alert_misses.pop(pane, None)
                        del store[pane]
                        changed = True
                        continue
                    # The pane went away, or it now runs another conversation.
                    if thread is not False and (thread is None or thread == previous_thread):
                        continue
                    if store is self.asks and value['kind'] == 'reply' and previous_thread:
                        self.parked[previous_thread] = dict(value, parked_at=now)
                    del store[pane]
                    changed = True
            for pane in list(self.deferred_alerts):
                thread = live.get(pane, False)
                value = self.deferred_alerts[pane]
                previous_thread = value.get('thread') or None
                proc_key = live_proc.get(pane)
                alert_proc = value.get('process')
                if thread is not False and (not alert_proc or not proc_key or alert_proc == proc_key):
                    self._deferred_alert_misses.pop(pane, None)
                    if thread is not None and thread != previous_thread:
                        value['thread'] = thread
                        changed = True
                    continue
                misses = self._deferred_alert_misses.get(pane, 0) + 1
                if misses < 2:
                    self._deferred_alert_misses[pane] = misses
                    continue
                self._deferred_alert_misses.pop(pane, None)
                del self.deferred_alerts[pane]
                changed = True
            for pane in self.latest.keys() - live.keys():
                del self.latest[pane]
                self.checked.pop(pane, None)
            for ask in self.asks.values():
                changed = self._end_snooze(ask, now) or changed
            for pane in list(self.deferred_alerts):
                alert = self.deferred_alerts[pane]
                changed = self._end_snooze(alert, now) or changed
                if (pane in live and pane not in self._deferred_alert_misses
                        and self._active_alert(alert, now)):
                    self.deferred_alerts.pop(pane)
                    previous = self.asks.get(pane)
                    if previous and previous.get('kind') == 'reply' and previous.get('thread'):
                        self.parked[previous['thread']] = dict(previous, parked_at=now)
                    alert['pane'] = pane
                    self.asks[pane] = alert
                    self._alert_misses.pop(pane, None)
                    changed = True
        for entry in entries:
            pane = entry['id']
            if pane not in live or live[pane] is None and entry.get('pending_conversation'):
                continue
            thread = entry.get('thread') or None
            status = status_of(entry) or {}
            summary = needs.summary(status)
            with self.lock:
                ask, seen = self.asks.get(pane), self.seen.setdefault(pane, {'thread': thread})
                if not summary and ask and ask['kind'] not in ('reply', 'alert'):
                    del self.asks[pane]  # the prompt left the screen: it was answered, here or in the terminal
                    ask = None
                    changed = True
                if not ask and thread in self.parked:
                    ask = self.parked.pop(thread)
                    ask.pop('parked_at')
                    ask['pane'] = pane
                    self._end_snooze(ask, now)
                    self.asks[pane] = ask
                    changed = True
                elif not ask and pane in self.deferred_alerts:
                    ask = self.deferred_alerts.pop(pane)
                    self._deferred_alert_misses.pop(pane, None)
                    ask['pane'] = pane
                    self._end_snooze(ask, now)
                    self.asks[pane] = ask
                    changed = True
                if summary:
                    if self._active_alert(ask, now):
                        continue
                    replaces_reply = ask and ask['kind'] == 'reply' and ask.get('later')
                    replaces_alert = (ask and ask['kind'] == 'alert'
                                      and seen.get('dismissed') != summary['text'] and self.quiet.get(pane, 0) <= now)
                    if ask and ask['kind'] not in ('reply', 'alert') and (ask['next'] != summary['text'] or ask['kind'] != summary['kind']):
                        ask.update(kind=summary['kind'], next=summary['text'])
                        changed = True
                    elif replaces_reply or replaces_alert or (not ask and seen.get('dismissed') != summary['text'] and self.quiet.get(pane, 0) <= now):
                        if replaces_alert:
                            self.deferred_alerts[pane] = ask
                            self._deferred_alert_misses.pop(pane, None)
                        self._start(pane, thread, summary['kind'], summary['text'], now)
                        self._alert_misses.pop(pane, None)
                        changed = True
                    continue
                if seen.pop('dismissed', None) is not None:
                    changed = True
            if status.get('state') not in ENDED:
                if status.get('state') == 'Working':
                    with self.lock:
                        ask = self.asks.get(pane)
                        mark = ask.get('agent_send') if ask and ask['kind'] == 'reply' else None
                        if (isinstance(mark, dict) and not mark.get('running') and 'ended_at' not in mark
                                and (ask.get('thread') or None) == thread
                                and type(mark.get('at')) in (int, float) and now < mark['at'] + AGENT_SEND_TTL):
                            mark['running'] = True
                            changed = True
                continue
            finished, version = finished_of(entry), version_of(entry)
            marker = (thread, finished, version)
            checked = self.checked.get(pane)
            if checked != marker:
                with self.lock:
                    if self._active_alert(self.asks.get(pane), now):
                        continue
                reply, turn_id = reply_of(entry)
                occurrence = (turn_id if turn_id is not None else finished) if reply else None
                if reply:
                    live_turn_ended = checked and checked[0] == thread and finished is not None and finished != checked[1]
                    if turn_id is not None or live_turn_ended:
                        changed = self.note_reply(pane, thread, reply, turn_id, now, finished=finished) or changed
                with self.lock:
                    if self._active_alert(self.asks.get(pane), now):
                        continue
                    self.latest[pane] = (marker, occurrence)
                    if reply:
                        self.checked[pane] = marker
                        ask = self.asks.get(pane)
                        if (occurrence is not None and ask and ask['kind'] == 'reply' and not ask.get('later')
                                and 'blocking' not in ask and (ask.get('thread') or None) == thread
                                and ask.get('occ', ask.get('turn')) == occurrence):
                            ask['blocking'] = blocking_reply(reply)
                            changed = True
            with self.lock:
                ask = self.asks.get(pane)
                mark = ask.get('agent_send') if ask and ask['kind'] == 'reply' else None
                if isinstance(mark, dict) and (ask.get('thread') or None) == thread:
                    if mark.get('running') is True:
                        # Turn ended without a new reply yet; keep a short grace for a late transcript flush.
                        mark['running'] = False
                        mark['ended_at'] = now
                        changed = True
                    elif type(mark.get('ended_at')) in (int, float) and now >= mark['ended_at'] + AGENT_END_GRACE:
                        ask.pop('agent_send', None)
                        changed = True
                ask = self._aged_reply(pane, marker, now)
                ask_id = ask['id'] if ask else None
                blocking = ask and ask.get('blocking')
                delivery = ask.get('followup') if blocking else None
            if ask_id is None or delivery == 'pending':
                continue
            if blocking:
                scope = True if delivery == 'sent' else followup_for(entry)
                if scope is not False:
                    if scope is not True or status.get('state') != 'Idle':
                        continue
                    if delivery != 'sent':
                        followups.append((entry, marker, ask_id))
                        continue
            moved = self._stale(pane, entry, marker, now, ask_id) or moved
        if changed:
            with self.lock:
                self._save(now)
        self.due_pings(now)
        if followups:
            self._start_followup(followups, now)
        return changed or moved

    def _aged_reply(self, pane, marker, now):
        """Return the latest live reply ask after its waiting period. The caller holds the lock."""
        thread = marker[0]
        ask = self.asks.get(pane)
        if (not ask or ask['kind'] != 'reply' or (ask.get('thread') or None) != thread
                or ask.get('later') or ask.get('stay') or ask.get('urgent') or (ask.get('snoozed_until') or 0) > now
                or self.checked.get(pane) != marker):
            return None
        turn = ask.get('turn')
        occurrence = ask.get('occ', turn)
        if occurrence is None or self.latest.get(pane) != (marker, occurrence):
            return None
        if turn is not None and self.turns.get(thread, {}).get('turn') != turn:
            return None
        if now - max(ask['asked_at'], ask.get('back_at') or 0) >= STALE:
            return ask
        return None

    def _stale(self, pane, entry, marker, now, ask_id):
        with self.lock:
            ask = self._aged_reply(pane, marker, now)
            if not self.rules['stale'] or not ask or ask['id'] != ask_id or ask.get('followup') == 'pending':
                return False
            asked_at = ask['asked_at']
            retry_at = self._failed_moves.get(ask_id)
            if retry_at is not None and now < retry_at:
                return False
            # Audit never takes the Attention lock. Keep the check, audit and state save together.
            since = now - AUTOMATION_HISTORY
            if ask.get('back_at') is not None:
                # A move from before this snooze ended belongs to a previous time in Later.
                since = max(since, ask['back_at'])
            try:
                page = self._query_log(text=ask_id, kinds=['auto.stale_ask'], since=since, limit=200)
                move = next((row for row in page['entries'] if row.get('detail', {}).get('ask') == ask_id), None)
                if move is None:
                    day = tether_zone.now(asked_at)
                    name = entry.get('pane_name') or entry.get('label') or entry.get('tmux_session') or pane
                    move = self.log.record('auto.stale_ask', f'Moved an ask from {day.day} {day:%b} to Later',
                                           actor={'source': 'server'}, pane=pane, thread=marker[0] or '', ask=ask_id,
                                           tab=name, rule='Stale ask')
            except OSError:
                move = None
            if move is not None:
                before = ask.copy()
                ask.update(later={'at': now, 'by': 'rule', 'entry': move['id']}, moved=[*ask.get('moved', []), move['id']][-20:])
                if self._save(now):
                    return True
                self.asks[pane] = before
            if retry_at is None:
                operation = 'log' if move is None else 'save'
                print(f'Attention: could not {operation} the move to Later for ask {ask_id}.', file=sys.stderr)
            self._failed_moves[ask_id] = now + STALE_RETRY
            return False

    def _start_followup(self, candidates, now):
        with self.lock:
            local = tether_zone.now(now)
            day = local.date().isoformat()
            if self._followup_running or day <= self.followup['day'] or now < self.followup['retry_at']:
                return
            wall = local.replace(hour=self.digest['hour'], minute=0, second=0, microsecond=0, tzinfo=None)
            slot = tether_zone.wall_times(wall, local.tzinfo)[0]
            if now < slot:
                return
            rows = []
            for entry, marker, ask_id in candidates:
                ask = self._aged_reply(entry['id'], marker, slot)
                if ask and ask['id'] == ask_id and not ask.get('followup'):
                    name = entry.get('pane_name') or entry.get('agent_name') or entry.get('label') or entry['id']
                    rows.append((ask, marker, dict(pane=entry['id'], name=_clip(name), next=ask['next'])))
            rows.sort(key=lambda row: (row[0]['asked_at'], row[0]['id']))
            rows = rows[:FOLLOWUP_LIMIT]
            if not rows or not (argv := urgent_ping.ask_digest_argv([row for _, _, row in rows], now)):
                return
            # Reserve the worker in memory. A restart before dispatch must leave these asks eligible.
            self._followup_running = True
        reserved = [(row['pane'], marker, ask['id']) for ask, marker, row in rows]
        try:
            threading.Thread(target=self._send_followup, args=(argv, reserved, day), daemon=True).start()
        except RuntimeError:
            with self.lock:
                self._followup_running = False
                self.followup['retry_at'] = self.clock() + FOLLOWUP_RETRY

    def _send_followup(self, argv, reserved, day):
        with self.lock:
            now = self.clock()
            asks = []
            for pane, marker, ask_id in reserved:
                ask = self._aged_reply(pane, marker, now)
                if not ask or ask['id'] != ask_id:
                    self._followup_running = False
                    return
                asks.append(ask)
            if tether_zone.now(now).date().isoformat() != day:
                self._followup_running = False
                return
            # Record possible dispatch immediately before calling the sender. If interrupted from here
            # until the result is saved, keep the ask visible without risking a duplicate.
            before = self.followup.copy()
            self.followup.update(day=day, retry_at=0)
            for ask in asks:
                ask['followup'] = 'pending'
            try:
                self._save_user(now)
            except AttentionError:
                self.followup = before
                for ask in asks:
                    del ask['followup']
                self._followup_running = False
                return
            ids = {ask['id'] for ask in asks}
        result = None
        try:
            result = urgent_ping.send_ask_digest(argv)
        finally:
            self._finish_followup(ids, before, result)

    def _finish_followup(self, ids, before, result):
        with self.lock:
            self._followup_running = False
            if result is None:
                return  # The command may have sent. Keep the asks visible and suppress an automatic resend.
            now = self.clock()
            asks = [ask for ask in (*self.asks.values(), *self.parked.values()) if ask['id'] in ids]
            if result is False:
                self.followup.update(day=before['day'], retry_at=now + FOLLOWUP_RETRY)
            for ask in asks:
                if result is True:
                    ask['followup'] = 'sent'
                else:
                    del ask['followup']
            if not self._save(now):
                # Keep the known outcome in memory and retry the write on the next observation.
                self._needs_save = True

    def note_reply(self, pane, thread, reply, turn_id, now=None, *, finished=None):
        """Apply a finished turn once per conversation, even if its pane changes."""
        if not reply:
            return False
        now = self.clock() if now is None else now
        occurrence = turn_id if turn_id is not None else finished
        with self.lock:
            ask = self.asks.get(pane)
            if self._active_alert(ask, now):
                return False
            if thread and turn_id is not None:
                previous = self.turns.get(thread)
                history = previous['history'] if previous else []
                if turn_id in history:
                    return False
                self.turns[thread] = {'turn': turn_id, 'history': (history + [turn_id])[-TURN_HISTORY_LIMIT:], 'at': now}
                legacy = self.legacy.pop(thread, None)
                if previous is None and legacy and legacy['reply'] == _digest(reply):
                    if ask and ask['kind'] == 'reply' and ask.get('thread') == thread:
                        ask.update(turn=turn_id, occ=occurrence)
                    return True
                if ask and ask.get('turn') == turn_id:
                    return True  # An open ask can outlast the stored turn's retention period.
            status, text = reply_ask(reply)
            if status == 'yes':
                urgent = urgent_text(reply)
                new_occurrence = not ask or ask['kind'] == 'alert' or ask.get('occ', ask.get('turn')) != occurrence
                is_new_urgent = urgent and (new_occurrence or not ask.get('urgent'))
                if not ask or ask['kind'] == 'alert':
                    if ask and ask['kind'] == 'alert':
                        self.deferred_alerts[pane] = ask
                        self._deferred_alert_misses.pop(pane, None)
                    self._start(pane, thread, 'reply', urgent or text, now)
                    self._alert_misses.pop(pane, None)
                    ask = self.asks[pane]
                elif new_occurrence:
                    ask.update(id=secrets.token_hex(6), asked_at=now, later=None, stay=False, back_at=None)
                    ask.pop('moved', None)
                    ask.pop('followup', None)
                ask.update(kind='reply', next=urgent or text, urgent=bool(urgent), opened=False, turn=turn_id,
                           occ=occurrence, blocking=blocking_reply(reply))
                call = call_text(reply)
                if call is None:
                    ask.pop('call', None)
                else:
                    ask['call'] = call
                if is_new_urgent:
                    ask.update(ping_due=now + URGENT_GRACE, pinged=False, ping_try=None)
                elif not urgent:
                    ask.pop('ping_due', None)
                ask.pop('agent_send', None)
            elif ask and ask['kind'] == 'reply':
                mark = ask.pop('agent_send', None)
                if isinstance(mark, dict):
                    if mark.get('running') is True:
                        by_agent = True
                    elif type(mark.get('ended_at')) in (int, float):
                        by_agent = now < mark['ended_at'] + AGENT_END_GRACE
                    else:
                        by_agent = type(mark.get('at')) in (int, float) and now < mark['at'] + AGENT_SEND_TTL
                else:
                    by_agent = False
                if not by_agent:
                    del self.asks[pane]  # a new turn without "Needs you: yes": you answered it, here or in the terminal
        return True

    def call_candidates(self, now=None):
        now = self.clock() if now is None else now
        with self.lock:
            return [dict(id=ask['id'], pane=pane, thread=ask.get('thread'), call=ask['call'],
                         grace_end=ask['ping_due'], opened=ask.get('opened', False),
                         snoozed=(ask.get('snoozed_until') or 0) > now, later=bool(ask.get('later')))
                    for pane, ask in self.asks.items()
                    if ask.get('call') and ask['kind'] == 'reply' and type(ask.get('ping_due')) in (int, float)]

    def mark_opened(self, pane, ask_id):
        """Mark the ask opened by its id. The pane is a hint: the ask may have moved to another pane."""
        for _ in range(3):  # the ask can move between the lookup and the write
            with self.lock:
                ask = self.asks.get(pane)
                if not ask or ask['id'] != ask_id:
                    pane, ask = next(((key, value) for key, value in self.asks.items() if value['id'] == ask_id),
                                     (None, None))
                if ask is None:
                    # Between panes the ask waits in the parked store.
                    parked = next((value for value in self.parked.values() if value.get('id') == ask_id), None)
                    if parked is None:
                        return False
                    before = parked.get('opened')
                    parked['opened'] = True
                    try:
                        self._save_user(self.clock())
                    except AttentionError:
                        parked['opened'] = before
                        raise
                    return self.public(parked)
                thread = ask.get('thread')
            result = self.act(pane, thread, 'opened', ask_id=ask_id)
            if result:
                return result
        return False

    def due_pings(self, now=None):
        """Send due urgent pings. Each try is saved first; an ask counts as pinged once its ping was sent."""
        now = self.clock() if now is None else now
        notifications = []
        changed = False
        with self.lock:
            for ask in self.asks.values():
                due = ask.get('ping_due')
                if due is None or due > now or ask.get('pinged'):
                    continue
                tries, retry_at = ask.get('ping_try') or (0, 0)
                if now < retry_at:
                    continue
                # Opened, snoozed or moved to Later during the grace: you already know, so no ping.
                snoozed = (ask.get('snoozed_until') or 0) > now
                sendable = ask.get('urgent') is True and ask.get('opened') is False and not snoozed and not ask.get('later')
                changed = True
                if sendable and tries < SEND_TRIES:
                    ask['ping_try'] = [tries + 1, now + SEND_RETRY]
                    notifications.append((self.public(ask), due))
                else:
                    ask['pinged'] = True
            if changed:
                self._save(now)
        for ask, due in notifications:
            finish = partial(self._ping_sent, ask['id'], due)
            try:
                sent = self.on_urgent(ask) if self.on_urgent else _send_ping(ask, finish)
            except Exception:  # A notification must never stop observation.
                sent = False
            if sent is not None:
                finish(sent)

    def _ping_sent(self, ask_id, due, sent):
        """Record a ping that went out. due tells a late result from the next urgent question of the same ask."""
        with self.lock:
            # By id: the ask can move to another pane, or wait between panes, while its ping goes out.
            ask = next((ask for ask in (*self.asks.values(), *self.parked.values()) if ask['id'] == ask_id), None)
            if sent and ask and ask.get('ping_due') == due:
                ask['pinged'] = True
                self._save(self.clock())

    @contextmanager
    def agent_delivery(self, pane, thread=None, *, definitely_unsent=()):
        """Protect an open reply ask across a non-Mak delivery and the turn it triggers (B1405)."""
        ask_id = None
        prior = None
        mark = None
        with self.lock:
            ask = self.asks.get(pane)
            if ask and ask['kind'] == 'reply' and (thread is None or (ask.get('thread') or None) == (thread or None)):
                now = self.clock()
                ask_id = ask['id']
                prior = ask.get('agent_send')
                mark = {'at': now, 'running': False}
                ask['agent_send'] = mark
                self._save(now)
        try:
            yield
        except definitely_unsent:
            if ask_id is not None:
                with self.lock:
                    ask = self.asks.get(pane)
                    if ask and ask['id'] == ask_id and ask.get('agent_send') is mark:
                        if prior is None:
                            ask.pop('agent_send', None)
                        else:
                            ask['agent_send'] = prior
                        self._save(self.clock())
            raise
        except BaseException:
            if ask_id is not None:
                with self.lock:
                    ask = self.asks.get(pane)
                    if ask and ask['id'] == ask_id and ask.get('agent_send') is mark:
                        now = self.clock()
                        mark['at'] = now
                        self._save(now)
            raise
        if ask_id is not None:
            with self.lock:
                ask = self.asks.get(pane)
                if ask and ask['id'] == ask_id and ask.get('agent_send') is mark:
                    now = self.clock()
                    mark['at'] = now
                    self._save(now)

    def clear(self, pane, thread=None, save=True, *, ask_id=None):
        """You answered the pane (any write that submits text to it). Returns True when an ask cleared."""
        now = self.clock()
        with self.lock:
            ask = self.asks.get(pane)
            if ask_id is not None and (not ask or ask['id'] != ask_id or not self._matches_thread(ask, thread)):
                return False
            self.quiet[pane] = now + QUIET
            if not ask or (thread is not None and not self._matches_thread(ask, thread)):
                return False
            self._forget(pane, ask)
            if save:
                self._save(now)
        return True

    def _forget(self, pane, ask):
        if ask['kind'] not in ('reply', 'alert'):
            # The prompt may stay on screen a moment longer (or for good, after Handled): do not raise it again.
            self.seen.setdefault(pane, {'thread': ask.get('thread')})['dismissed'] = ask['next']
        self._alert_misses.pop(pane, None)
        del self.asks[pane]

    def act(self, pane, thread, action, ask_id=None, entry_id=None, *, seconds=None):
        """Return the updated ask, False for a stale target, or None if there is no ask and no id was given."""
        now = self.clock()
        with self.lock:
            ask = self.asks.get(pane)
            if not ask:
                return False if ask_id is not None else None
            if not self._matches_thread(ask, thread) or ask_id is not None and ask_id != ask['id']:
                return False
            before = ask.copy()
            seen = self.seen.get(pane)
            before_seen = seen.copy() if seen is not None else None
            later = ask.get('later')
            if action == 'handled':
                self._forget(pane, ask)
            elif action == 'snooze':
                if seconds is not None and (type(seconds) not in (int, float) or not 60 <= seconds <= SNOOZE):
                    raise ValueError('Snooze for between one minute and 24 hours.')
                ask.update(snoozed_until=now + (SNOOZE if seconds is None else seconds), later=None)
            elif action == 'opened':
                if ask.get('opened'):
                    return self.public(ask)
                ask['opened'] = True
            elif action == 'later':
                ask.update(later={'at': now, 'by': 'you', 'entry': None}, snoozed_until=None)
            elif action == 'back':
                if not later:
                    return False if entry_id is not None else self.public(ask)
                rule = later['by'] == 'rule'
                if rule and (entry_id is None or entry_id != later.get('entry')):
                    return False
                if not rule and entry_id is not None:
                    return False  # A log row cannot put a manual move back in the queue.
                ask.update(stay=True, later=None)
                if rule:
                    previous_undo = self.undos.get(entry_id)
                    capture_actor = getattr(self.log, 'capture_actor', audit.capture_actor)
                    self.undos[entry_id] = {'at': now, 'pane': pane, 'thread': thread or '', 'ask': ask['id'],
                                            'actor': capture_actor()}
                try:
                    self._save_user(now)
                except AttentionError:
                    self.asks[pane] = before
                    if rule:
                        if previous_undo is None:
                            del self.undos[entry_id]
                        else:
                            self.undos[entry_id] = previous_undo
                    raise
                if rule:
                    self._flush_undos(now, only=entry_id)
                return self.public(ask)
            else:
                raise ValueError('Unknown action.')
            try:
                self._save_user(now)
            except AttentionError:
                self.asks[pane] = before
                if before_seen is None:
                    self.seen.pop(pane, None)
                else:
                    self.seen[pane] = before_seen
                raise
            return self.public(ask)

    def set_rules(self, stale):
        if not isinstance(stale, bool):
            raise ValueError('Choose on or off for the stale ask rule.')
        with self.lock:
            old = self.rules['stale']
            if old != stale:
                self.rules['stale'] = stale
                try:
                    self._save_user(self.clock())
                except AttentionError:
                    self.rules['stale'] = old
                    raise
                self.log.record('setting.automation', 'Changed the stale ask rule', old=old, new=stale)
        return {'stale': stale}

    def _query_log(self, **filters):
        page = self.log.query(**filters)
        if 'error' in page:
            raise OSError(page['error'])
        return page

    def _flush_undos(self, now, only=None):
        """Copy saved Undos to the audit log with the state lock held."""
        due = {entry_id: item for entry_id, item in self.undos.items()
               if entry_id == only or (only is None and self._failed_undos.get(entry_id, now) <= now)}
        if not due:
            return
        # Match by entry id only: a clock correction can date the line before its outbox item or its move.
        filters = {'kinds': ['auto.undo'], 'since': min(now, *(item['at'] for item in due.values())) - AUTOMATION_HISTORY,
                   'limit': 100}
        logged = set()
        can_append = False
        try:
            while True:
                page = self._query_log(**filters)
                for row in page['entries']:
                    entry_id = row.get('detail', {}).get('entry')
                    if entry_id in due:
                        logged.add(entry_id)
                if not page['next'] or len(logged) == len(due):
                    break
                filters['before'] = page['next']
            can_append = True
        except OSError:
            # Wait until the log can confirm which Undo lines already exist.
            pass

        dropped = False
        for entry_id, item in due.items():
            written = entry_id in logged
            if not written and can_append:
                try:
                    written = self.log.record('auto.undo', 'Put an ask back in the queue', actor=item['actor'],
                                              pane=item['pane'], thread=item['thread'], ask=item['ask'],
                                              entry=entry_id, rule='Stale ask') is not None
                except OSError:
                    pass
            if written:
                del self.undos[entry_id]
                self._failed_undos.pop(entry_id, None)
                dropped = True
            else:
                if entry_id not in self._failed_undos:
                    print(f'Attention: could not log Undo for move {entry_id}.', file=sys.stderr)
                self._failed_undos[entry_id] = now + STALE_RETRY
        if dropped:
            self._save(now)

    @staticmethod
    def _move_failed(row, asks):
        ask = asks.get(row.get('detail', {}).get('ask'))
        return ask is not None and row['id'] not in ask.get('moved', [])

    def _automation_today(self, midnight, page=None):
        """Count moves and collect their state under the same lock as the audit reads."""
        # Undo lines come from the whole log window, not from today only: a clock correction can date an Undo
        # before midnight while its move counts today. Home and the log then read the same lines.
        since = self.clock() - AUTOMATION_HISTORY
        if page is None:
            page = self._query_log(kinds=['automation'], since=since, limit=100)
        asks = {ask['id']: ask for ask in (*self.parked.values(), *self.asks.values())}
        moves, undone = set(), set(self.undos)
        while True:
            entries = page['entries']
            for row in entries:
                if row['kind'] == 'auto.undo':
                    undone.add(row.get('detail', {}).get('entry'))
                elif row['kind'] == 'auto.stale_ask' and row['at'] >= midnight and not self._move_failed(row, asks):
                    moves.add(row['id'])
            before = page['next']
            if not before:
                break
            page = self._query_log(kinds=['automation'], since=since, limit=100, before=before)
        # Active rule moves in state take precedence over Undo records.
        undone.difference_update(ask['later']['entry'] for ask in asks.values()
                                 if (ask.get('later') or {}).get('by') == 'rule')
        return len(moves - undone), undone, asks

    def handled_today(self):
        with self.lock:
            return self._automation_today(_local_midnight(self.clock()))[0]

    def automation_log(self):
        # Read the audit log and the Undo outbox under the same lock.
        with self.lock:
            now = self.clock()
            zone = tether_zone.name()
            today_start = _local_midnight(now, ZoneInfo(zone))
            page = self._query_log(kinds=['automation'], since=now - AUTOMATION_HISTORY, limit=100)
            handled_today, undone, asks = self._automation_today(today_start, page)
            entries = [self._move_row(row, undone, asks) if row['kind'] == 'auto.stale_ask' else row
                       for row in page['entries']]
        return {'entries': entries, 'handled_today': handled_today, 'today_start': today_start, 'zone': zone}

    def _move_row(self, row, undone, asks):
        if self._move_failed(row, asks):
            return dict(row, undone=False, undo=None, failed=True)
        ask = asks.get(row.get('detail', {}).get('ask'), {})
        pane, later = ask.get('pane'), ask.get('later') or {}
        target = None
        # The action route needs a live pane with a matching conversation.
        if later.get('by') == 'rule' and later.get('entry') == row['id'] and self.asks.get(pane) is ask:
            target = {'session': pane, 'thread': ask.get('thread'), 'ask': ask['id'], 'entry': row['id']}
        return dict(row, undone=row['id'] in undone, undo=target)

    def set_digest(self, enabled, hour):
        if not isinstance(enabled, bool) or not isinstance(hour, int) or isinstance(hour, bool) or not 0 <= hour <= 23:
            raise ValueError('Choose on or off and an hour from 0 to 23.')
        now = self.clock()
        with self.lock:
            before = self.digest.copy()
            self.digest.update(enabled=enabled, hour=hour)
            try:
                self._save_user(now)
            except AttentionError:
                self.digest = before
                raise
            return self.digest_settings()

    def digest_settings(self):
        return {'enabled': self.digest['enabled'], 'hour': self.digest['hour']}

    def digest_sent(self):
        """The summary from digest_due(confirm=True) went out: it does not come back that day."""
        with self.lock:
            self.digest['sent'] = self.digest['day']
            self._save(self.clock())

    def digest_due(self, now=None, confirm=False):
        """The daily summary notification, once a day at the chosen hour (Tether time), when something waits.

        confirm: the caller calls digest_sent() after a send that worked. Until then the summary comes back, at most
        SEND_TRIES times a day. Without confirm it counts as sent at once."""
        now = now or tether_zone.now()
        today = now.strftime('%Y-%m-%d')
        if not self.digest['enabled'] or now.hour < self.digest['hour'] or self.digest.get('sent') == today:
            return None
        epoch = self.clock()
        with self.lock:
            if confirm:
                tries = self.digest['tries'] if self.digest['day'] == today else 0
                if tries >= SEND_TRIES or tries and epoch < self.digest['retry_at']:
                    return None
                self.digest.update(day=today, tries=tries + 1, retry_at=epoch + SEND_RETRY)
            else:
                self.digest['sent'] = today
            self._save(epoch)
        asks = self.waiting()
        review_count = 0
        try:
            import lessons
            review = lessons.review(now=now.timestamp())
            if review['due']:
                review_count = review['total'] if review['reason'] == 'time' else review['new'] + review['disputed']
        except Exception:  # A lesson review must not stop the existing digest.
            pass
        if not asks and not review_count:
            if confirm:
                self.digest_sent()  # nothing to say today
            return None
        if asks:
            oldest = age_text(max(0, self.clock() - asks[0]['since']))
            count = len(asks)
            body = f'{count} tab{"s" if count != 1 else ""} wait{"" if count != 1 else "s"} on you, oldest {oldest}.'
            if review_count:
                body += f' {review_count} lesson{"s" if review_count != 1 else ""} to review.'
        else:
            body = f'Lessons to review: {review_count}.'
        return {'title': 'Waiting on you', 'body': body, 'tag': 'tether-attention', 'priority': 'important',
                'silent': False, 'url': '/chat/?go=attention'}


STORE = Attention()


def handles(path):
    path = path.split('?', 1)[0]
    return path == PREFIX or path in [f'{PREFIX}/{action}' for action in (*ACTIONS, 'digest', 'rules', 'log')]


def get(handler):
    path = handler.path.split('?', 1)[0]
    try:
        if path == PREFIX:
            payload = {'asks': STORE.waiting(), 'snoozed': STORE.snoozed(), 'digest': STORE.digest_settings(),
                       'later': STORE.later_asks(), 'rules': dict(STORE.rules)}
            try:
                payload['handled_today'] = STORE.handled_today()
            except OSError:
                payload.update(handled_today=None, log_error=True)
        elif path == f'{PREFIX}/log':
            payload = STORE.automation_log()
        else:
            handler.respond(404, {'error': 'Not found'})
            return
    except OSError:
        handler.respond(500, {'error': 'Tether could not read the audit log.'})
    else:
        handler.respond(200, payload)


def serve(handler, body, choose, store=None):
    """Dispatch attention actions and settings. Ask actions bind to the pane, thread and optional occurrence id."""
    store = store or STORE
    action = handler.path.split('?', 1)[0][len(PREFIX) + 1:]
    if action in ('digest', 'rules'):
        try:
            if action == 'digest':
                result = store.set_digest(body.get('enabled'), body.get('hour'))
            else:
                result = store.set_rules(body.get('stale'))
        except ValueError as exc:
            handler.respond(400, {'error': str(exc)})
        except AttentionError as exc:
            handler.respond(503, {'error': str(exc)})
        else:
            handler.respond(200, {action: result})
        return
    if action not in ACTIONS:
        handler.respond(404, {'error': 'Not found'})
        return
    pane, thread, ask_id, entry_id = body.get('session'), body.get('thread'), body.get('ask'), body.get('entry')
    if not isinstance(pane, str) or not PANE.match(pane) or not (thread is None or isinstance(thread, str)):
        handler.respond(400, {'error': 'Select a tab first.'})
        return
    if ((ask_id is not None and not isinstance(ask_id, str))
            or (entry_id is not None and not isinstance(entry_id, str))):
        handler.respond(400, {'error': 'Use an ask id.'})
        return
    try:
        entry = choose(pane)
    except ValueError:
        handler.respond(409, {'error': 'That tab has ended. Reload the list.'})
        return
    if (thread or None) != (entry.get('thread') or None):
        handler.respond(409, {'error': 'This tab changed conversations. Reload it and try again.'})
        return
    try:
        result = store.act(pane, thread, action, ask_id=ask_id, entry_id=entry_id)
    except AttentionError as exc:
        handler.respond(503, {'error': str(exc)})
        return
    if result is False:
        message = ('This ask changed. Reload and try again.' if ask_id is not None or action == 'back'
                   else 'This tab changed conversations. Reload it and try again.')
        handler.respond(409, {'error': message})
        return
    handler.respond(200, {'ask': result if action != 'handled' and result else None, 'waiting': len(store.waiting())})

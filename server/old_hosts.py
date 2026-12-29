"""Direct tabs whose host started before hosts could queue messages (B1944).

Such a host refuses a message while it works. Tether then keeps the message (held_messages) and this module sends it
when the turn ends. A direct Claude or Codex tab on such a host gets a new host by itself once it has been idle and
quiet for a minute, with the same checks as a restart: never with a turn, a question, a draft, a kept message,
background tasks or scheduled jobs.
"""
import subprocess
import sys
import threading
import time

import agy_acp
import held_messages
import pane_transition
import restart_tab

UPDATING = 'Tether is updating this tab. Send again in a few seconds.'
QUIET = 60.0  # idle with no change to the host's state for this long
SCAN_EVERY = 15.0
DELIVER_EVERY = 1.0
BACKOFF = 300.0  # after a refused or failed update, try that host again this much later
LEASE = 90.0  # longer than a restart takes: up to 30 s for the new host
MISSING = 30  # delivery rounds without the tab before its messages are held


def _log(message):
    print(f'Old direct host: {message}', file=sys.stderr, flush=True)


class Watcher:
    def __init__(self, *, entries, lock, draft, changed, run=subprocess.run, sleep=time.sleep,
                 clock=time.monotonic, pool=None, update=restart_tab.update_host):
        self._entries, self._lock, self._draft, self._changed = entries, lock, draft, changed
        self._run, self._sleep, self._clock, self._pool, self._update = run, sleep, clock, pool, update
        self._quiet = {}  # (pane, instance) -> (seq, since)
        self._retry = {}  # (pane, instance) -> when to try again
        self._missing = {}  # pane -> delivery rounds without its tab

    def deliver(self):
        """Send the next kept message of each tab whose turn has ended."""
        panes = held_messages.waiting_panes()
        if not panes:
            return
        entries = {entry['id']: entry for entry in self._entries()}
        for pane in panes:
            entry = entries.get(pane)
            if entry is None:
                self._missing[pane] = self._missing.get(pane, 0) + 1
                if self._missing[pane] >= MISSING:
                    self._missing.pop(pane, None)
                    held_messages.hold_all(pane)
                    _log(f'{pane} closed: its kept messages are held')
                continue
            self._missing.pop(pane, None)
            if entry.get('agent_channel') != agy_acp.CHANNEL:
                held_messages.hold_all(pane)  # the tab moved to the terminal: the person decides
                continue
            with self._lock:
                if pane_transition.reason(pane):
                    continue
                result = agy_acp.deliver_held(entry, pool=self._pool, run=self._run)
            if result:
                _log(f'{pane} kept message {result}')
            if result == 'sent':
                self._changed()

    def upgrade(self):
        """Replace the host of each direct Claude or Codex tab that cannot queue, once it is quiet."""
        now = self._clock()
        entries = list(self._entries())
        for entry in entries:
            if (entry.get('agent_channel') != agy_acp.CHANNEL or entry.get('agent') not in ('claude', 'codex')
                    or entry.get('sleeping')):
                continue
            pane = entry['id']
            try:
                _sess, snap = agy_acp._require_session(entry, pool=self._pool, fresh=True, run=self._run)
            except agy_acp.HostError:
                continue
            if 'queue' in snap:
                continue
            key = (pane, snap.get('instance'))
            if self._retry.get(key, 0) > now:
                continue
            quiet = (snap.get('state') == 'idle' and snap.get('turn') is None and not snap.get('pending')
                     and not snap.get('tasks'))
            seen = self._quiet.get(key)
            if not quiet or seen is None or seen[0] != snap.get('seq'):
                self._quiet[key] = (snap.get('seq'), now)
                continue
            if now - seen[1] < QUIET or self._busy(entry, snap, seen[0]):
                continue
            self._replace(entry, key, seen[0])

    def _busy(self, entry, snap, seq):
        """Something the update must not cut off: a turn, a question, tasks, a kept message or a draft, or any change
        to the host since the tab went quiet."""
        return (snap.get('state') != 'idle' or snap.get('turn') is not None or snap.get('pending') or snap.get('tasks')
                or snap.get('seq') != seq or 'queue' in snap or held_messages.entries(entry['id']) or self._draft(entry))

    def _replace(self, entry, key, seq):
        pane = entry['id']
        self._retry[key] = self._clock() + BACKOFF  # also after a start that left an old host
        self._quiet.pop(key, None)
        with self._lock:  # no send to this tab runs now, and the lease lets none start until it ends
            try:
                lease = pane_transition.claim(pane, UPDATING, LEASE)
            except pane_transition.Conflict:
                return
        # Check again: a send, a draft or a short turn may have come while this waited for the lock. Not under the lock:
        # this reads every tab, and every chat send waits for the lock (B1796). The lease keeps sends away from this tab.
        busy = True
        try:
            self._changed()
            entries = list(self._entries())
            entry = next((row for row in entries if row['id'] == pane and row.get('thread') == entry.get('thread')
                          and row.get('acp_instance') == entry.get('acp_instance')), None)
            _sess, snap = agy_acp._require_session(entry, pool=self._pool, fresh=True, run=self._run) if entry else (None, {})
            busy = bool(entry is None or snap.get('instance') != key[1] or self._busy(entry, snap, seq))
        except (agy_acp.HostError, RuntimeError, OSError) as exc:
            busy = exc
        finally:
            if busy:  # also after an error that _loop logs: the lease must not outlive this check
                lease.release()
        if busy:
            _log(f'{pane} not updated: it changed{f": {busy}" if busy is not True else ""}')
            return
        try:
            reply = self._update(entry, entries, run=self._run, sleep=self._sleep)
        except (restart_tab.Refused, pane_transition.Conflict, agy_acp.HostError, OSError, RuntimeError,
                ValueError, subprocess.SubprocessError) as exc:
            _log(f'{pane} not updated: {exc}')
            return
        finally:
            lease.release()
            self._changed()
        _log(f"{pane} updated{': ' + reply['warning'] if reply.get('warning') else ''}")

    def _loop(self, step, every):
        last = None
        while True:
            try:
                step()
                last = None
            except Exception as exc:  # the thread must keep running
                if repr(exc) != last:  # once per new error, not every second
                    _log(f'{step.__name__} failed: {exc!r}')
                last = repr(exc)
            self._sleep(every)

    def start(self):
        threading.Thread(target=self._loop, args=(self.deliver, DELIVER_EVERY), name='old-hosts-send',
                         daemon=True).start()
        threading.Thread(target=self._loop, args=(self.upgrade, SCAN_EVERY), name='old-hosts-update',
                         daemon=True).start()

"""Close helper tabs when their work ends (B55).

Agents start helper tabs (advisors, reviewers, task helpers) with agent_tab_cli. Before this module only the owner tab
closed them, and owners often forgot, so idle helpers piled up. The server now closes a helper when:
- its owner tab is gone, or the owner changed conversations (the helper no longer accepts its commands);
- it is a reviewer whose review link ended;
- it is an advisor or linked reviewer that has been idle for IDLE seconds (3 hours). A linked reviewer also needs
  a quiet worker with no work pending review. It stays open if the worker's review waits on Mak.
A task helper stays until its owner is gone: its result can matter to the user.
A tab that works, waits on a prompt, or that someone views stays open. Timers start fresh after a server restart.
Each close writes a tab.close audit record with its reason.
"""
from contextlib import nullcontext
import re
import subprocess
import sys
import time

import audit
import auto_resume
import backlog_release
import groups
import helper_tabs
import optimizations
import paths
import review_links
import task_tree
import terminal_input
from terminal_input import UUID

IDLE = 3 * 60 * 60      # three hours for advisors and linked reviewers
GRACE = 60              # owner gone, stale owner, or an ended review link
SWEEP = 30
QUIET = ('Idle', 'Shell')  # only a confirmed quiet state counts; Unavailable or Unknown never closes a tab
ADVISOR = ('advisor', 'second-advisor')
PANE = re.compile(r'%[0-9]+')
CLOSE_CHANGED = 'The helpers changed. Review the list again.'
CLOSE_FORMAT = '#{pid}:#{start_time}\t#{pane_id}\t#{session_id}\t#{pane_pid}'
BACKGROUND_TASK_COUNT = re.compile(r'\b\d+\s+(?:shells?|monitors?|(?:local |background )?agents?|background tasks?)\b')


class CloseUnconfirmed(RuntimeError):
    """The bound kill may have run before tmux lost its server."""


class BackgroundWork(helper_tabs.Stale):
    """The tab has running background work or an unreadable registry, so a guarded close refuses (B1372)."""


def background_work_hold(status, entry=None):
    """'background', 'unreadable', or None: the single check every close sweep and guarded close uses (B1372).

    Keeps tab-list display untouched (task_tree.state stays Idle for background shells and monitors). Checks:
    - closeHold on status ('background' from registry status shell/monitor, 'unreadable' from failed registry read
      or a /btw overlay hiding the screen without a readable registry);
    - backgroundWait on status (B1368: Claude background-agent wait);
    - live footer task counts (shells, monitors, agents) on status['tasks'];
    - entry-level discovery fail-closed markers (registry_unreadable, or Claude /btw with no registry)."""
    if isinstance(status, dict):
        hold = status.get('closeHold')
        if hold in ('unreadable', 'unsent'):
            return hold
        if hold:
            return 'background'
        if status.get('backgroundWait') is True:
            return 'background'
        tasks = status.get('tasks')
        if isinstance(tasks, (list, tuple)) and any(
                isinstance(item, str) and BACKGROUND_TASK_COUNT.search(item) for item in tasks):
            return 'background'
    if isinstance(entry, dict) and entry.get('agent') == 'claude':
        if entry.get('registry_unreadable'):
            return 'unreadable'
        if (not entry.get('registry') and isinstance(status, dict)
                and (status.get('attention') or {}).get('reason') == 'side'):
            return 'unreadable'
    return None


def has_background_work(status, entry=None):
    """Whether a close sweep or guarded close must leave this tab open (B1372)."""
    return background_work_hold(status, entry) is not None


def background_work_reason(status, entry=None, *, name=None):
    """Human-readable refusal reason when background_work_hold holds, else None."""
    hold = background_work_hold(status, entry)
    if hold is None:
        return None
    if name:
        if hold == 'unreadable':
            return f'Tether could not confirm that {name} is idle, so it stays open.'
        if hold == 'unsent':
            return f'{name} has a message that was not sent, so it stays open.'
        return f'{name} has running background work, so it stays open.'
    if hold == 'unreadable':
        return 'Tether could not confirm that the tab is idle. Close it after its work is done.'
    if hold == 'unsent':
        return 'That tab has a message that was not sent. Take the message back first.'
    return 'That tab has running background work. Close it after its work is done.'


def is_quiet(status, entry=None):
    """Idle or Shell, and no background work or unreadable-registry hold (B1372)."""
    return isinstance(status, dict) and status.get('state') in QUIET and not has_background_work(status, entry)


def close_pane(pane, run, *, guard=None, hold=None, server=None, idle=False):
    """The shared close: forget the resume record, end the pane, drop its review links."""
    if guard is None:
        auto_resume.forget_pane(pane, run=run)
    kill = auto_resume._bound(run, server) if server is not None else run
    with groups.closing(pane, run):  # its auto stack goes when empty or root-only
        with (hold() if hold is not None else nullcontext()):
            if guard is not None:
                guard()
            _close_acp_host(pane, run=run)
            try:
                kill([paths.TMUX, 'kill-pane', '-t', pane], check=True, capture_output=True, timeout=5)
            except auto_resume.ServerChanged as exc:
                if exc.may_have_run:
                    # tmux lost the server after the kill may have run: not a refusal. undo's CloseJournal then
                    # reads the outcome and keeps the pending Undo entry while it stays unknown.
                    raise CloseUnconfirmed('tmux did not confirm the close.') from exc
                raise helper_tabs.Stale(CLOSE_CHANGED) from exc
        if guard is not None:
            auto_resume.forget_pane(pane, run=run)
    release_reviews(pane, idle=idle)
    release_agy_hooks(pane)


def close_identity(entry):
    return (entry['id'], entry.get('tmux_session'), entry.get('agent'), helper_tabs.verified_thread(entry),
            entry.get('owner_pid'), entry.get('process_start'), entry.get('pane_pid'), entry.get('pane_start'),
            (entry['sleeping']['agent'], entry['sleeping']['thread']) if entry.get('sleeping') else None)


def close_bucket(status, entry=None):
    state = status.get('state')
    if state not in ('Idle', 'Shell', 'Working', 'Approval', 'Input needed'):
        return None
    if state == 'Shell':
        status = dict(status, state='Idle')
    if has_background_work(status, entry):
        return 'working'
    return 'idle' if task_tree.state(status) == 'idle' else 'working'


def close_matching_pane(pane, run, *, expected, bucket, server, fresh, status, recheck=None, hold=None):
    """Read the conversation and its state after Undo is ready, immediately before the kill."""
    def guard():
        entries = fresh()
        current = next((entry for entry in entries if entry['id'] == pane), None)
        if current is None or expected != close_identity(current):
            raise helper_tabs.Stale(CLOSE_CHANGED)
        info = status(current)
        if reason := background_work_reason(info, current):
            raise BackgroundWork(reason)
        if bucket != close_bucket(info, current):
            raise helper_tabs.Stale(CLOSE_CHANGED)
        if recheck is not None:
            recheck(entries, current, info)
        result = run([paths.TMUX, 'display-message', '-p', '-t', pane, CLOSE_FORMAT],
                     capture_output=True, text=True, timeout=5)
        identity = result.stdout.rstrip('\n').split('\t')
        if (result.returncode or len(identity) != 4 or identity[:3] != [server, pane, current['tmux_session']]
                or current.get('pane_pid') is not None and identity[3] != str(current['pane_pid'])):
            raise helper_tabs.Stale(CLOSE_CHANGED)

    close_pane(pane, run, guard=guard, hold=hold, server=server)


def release_reviews(pane, *, idle=False):
    try:
        review_links.close(pane, idle=idle)
    except OSError as exc:
        # The pane is gone even if its review record cannot be updated. Keep the close eligible for Undo.
        print(f'could not release review links for {pane}: {exc}', file=sys.stderr)


def _close_acp_host(pane, *, run=None):
    import agy_acp
    try:
        agy_acp.close_host(pane, run=run)
    except Exception:  # noqa: BLE001 - ACP close cleanup must never block pane close or Undo
        pass


def release_agy_hooks(pane):
    import agy_hooks
    try:
        agy_hooks.remove_pane(pane)
    except Exception as exc:  # noqa: BLE001 - hook cleanup must never block close or Undo
        # The pane is gone even if its per-launch hooks folder could not be removed.
        agy_hooks._warn(f'could not remove Antigravity hooks folder for {pane}: {exc}')


def _panes(run):
    """{pane: (helper record or None, role)} for every live tmux pane, from one tmux call."""
    result = run([paths.TMUX, 'list-panes', '-a', '-F', '#{pane_id}\t#{@tether_role}\t#{' + helper_tabs.OPTION + '}\t#{@group_by}'],
                 capture_output=True, text=True, timeout=5)
    if result.returncode:
        return None
    panes = {}
    for line in result.stdout.splitlines():
        pane, _, rest = line.partition('\t')
        role, _, raw = rest.partition('\t')
        if not PANE.fullmatch(pane):
            continue
        raw, _, group_by = raw.partition('\t')
        record = helper_tabs._record(raw)
        panes[pane] = (record, role, group_by)
    return panes


def _thread(entry):
    thread = entry.get('thread') if entry else None
    return thread if isinstance(thread, str) and UUID.fullmatch(thread) else None


def _owner(record):
    if record.get('moved_by') == 'user':
        return helper_tabs.placement_owner(record)
    return record.get('owner_pane'), record.get('owner_thread')


def quiet(entry, status, run):
    """Idle or Shell with no background work. A Codex tab that shows only its rate-limit model question also counts:
    nobody answers that in a helper tab, and the close presses no key (B1214). Any other prompt keeps the tab open."""
    info = status(entry)
    if is_quiet(info, entry):
        return True
    state = info.get('state') if isinstance(info, dict) else None
    if state != 'Input needed' or entry.get('agent') != 'codex':
        return False
    try:
        frame = terminal_input.capture(entry, run, styled=True)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
        return False
    return terminal_input.verified_numbered_menu(entry, frame, dialog='rate-nudge') is not None


def _idle_duration(limit):
    if limit < 60 * 60:
        return f'{limit // 60} minutes'
    return f'{limit // (60 * 60)} hours'


class Closer:
    def __init__(self, now=time.time, *, scope=None):
        self.now = now
        self.scope = scope
        self.active = {}     # pane -> last time it was busy, viewed or sent a message (or first seen)
        self.since = {}      # (pane, condition) -> when the close condition was first seen
        self.last_sweep = float('-inf')

    def _idle(self, pane, entry, record, status, watching, now, run):
        if entry is None:
            return 0
        if not quiet(entry, status, run) or watching(pane):
            self.active[pane] = now
            return 0
        base = self.active.setdefault(pane, now)
        sent = record.get('sent_at') if record else None
        if isinstance(sent, (int, float)) and not isinstance(sent, bool) and base < sent <= now:
            self.active[pane] = sent  # a new request to a reused helper restarts its timer
        return now - self.active[pane]

    def observe(self, entries, status, run, watching=lambda pane: False, log=None, lock=None, fresh=None, task_sweep=None):
        """Call often; it sweeps every SWEEP seconds. Returns [(pane, reason)] for the tabs it closed.

        lock is the server send lock and fresh an uncached status read: a helper that got a message or a prompt after
        the sweep read its state is never closed.
        """
        now = self.now()
        if now - self.last_sweep < SWEEP:
            return []
        self.last_sweep = now
        if task_sweep is not None:
            task_sweep()
        panes = _panes(run)
        if panes is None:
            return []
        by_id = {entry['id']: entry for entry in entries}
        links = review_links.link_states()  # one read: a close in this sweep drops links, not this view of them
        idle_limit, waiting = 30 * 60, set()
        if optimizations.enabled('keep-helpers-open'):
            idle_limit = IDLE
            try:
                waiting = review_links.escalated(entries)
            except OSError:
                pass
        worker_of = {}
        workers_by_reviewer = {}
        for worker, reviewers in links.items():
            for reviewer, state in reviewers.items():
                worker_of[reviewer] = worker
                workers_by_reviewer.setdefault(reviewer, {})[worker] = state
        idle = {pane: self._idle(pane, by_id.get(pane), record, status, watching, now, run)
                for pane, (record, _, _) in panes.items()}
        self.active = {pane: when for pane, when in self.active.items() if pane in panes}
        seen = set()
        closed = []
        for pane, (record, role, group_by) in panes.items():
            if record is None or pane not in by_id:
                continue  # not a helper, or a discovery miss
            found = self._reason(pane, record, role, by_id, panes, worker_of, idle, group_by,
                                 waiting=waiting, idle_limit=idle_limit)
            if found is None:
                continue
            condition, reason, wait = found
            key = (pane, condition)
            seen.add(key)
            if idle[pane] <= 0:
                self.since[key] = now  # a busy or viewed tab starts a fresh grace when it goes quiet
            started = self.since.setdefault(key, now)
            if idle[pane] <= 0 or now - started < wait:
                continue
            worker_pane = worker_of.get(pane)
            try:
                worker = by_id.get(worker_pane) if condition == 'idle' else None
                if not self._still_quiet(pane, (record, role, group_by), by_id[pane], fresh or status,
                                         watching, run, lock, worker, idle=condition == 'idle'):
                    self.active[pane] = self.since[key] = now  # it got work or a viewer: start both timers again
                    continue
            except (OSError, groups.GroupError, subprocess.SubprocessError, RuntimeError) as exc:
                print(f'helper close {pane} failed: {exc!r}', file=sys.stderr)
                continue
            self.active.pop(pane, None)
            closed.append((pane, reason))
            (log or (lambda text: print(text, file=sys.stderr)))(f'closed helper tab {pane}: {reason}')
            name = helper_tabs.visible_name(by_id[pane]) or pane
            detail = {'condition': condition}
            workers = workers_by_reviewer.get(pane)
            audit_role = role or ('reviewer' if workers else record.get('kind'))
            owner, _ = _owner(record)
            if isinstance(audit_role, str):
                detail['role'] = audit_role
            if isinstance(owner, str):
                detail['owner'] = owner
            if workers:
                detail['workers'] = sorted(workers)
                held = sorted(worker for worker, state in workers.items() if state == 'held')
                if len(held) == len(workers):
                    detail['link'] = 'held'
                elif held:
                    detail['link'] = 'partly held'
                    detail['held'] = held
                else:
                    detail['link'] = 'linked'
            elif audit_role == 'reviewer':
                detail['link'] = 'ended'
            try:
                audit.record_soon('tab.close', f'Closed helper tab {name}: {reason}',
                                  actor={'source': 'server'}, pane=pane, **detail)
            except Exception as exc:
                print(f'helper close audit failed: {exc!r}', file=sys.stderr)
        self.since = {key: when for key, when in self.since.items() if key in seen}
        try:
            import agy_hooks
            agy_hooks.reap_exited(entries, run=run)
        except Exception as exc:  # noqa: BLE001 - hook reaping must never disrupt helper sweep
            agy_hooks._warn(f'agy_hooks sweep failed: {exc!r}')
        return closed

    def _still_quiet(self, pane, placement, entry, status, watching, run, lock, worker=None, *, idle=False):
        """Under the send lock, close an unchanged helper if it and any linked worker are still quiet."""
        if lock is not None and not lock.acquire(timeout=2):
            return False
        try:
            with groups.LOCK(), helper_tabs.record_lock(), backlog_release.budget():
                def still_quiet():
                    current = _panes(run)
                    return (current is not None and current.get(pane) == placement
                            and quiet(entry, status, run) and not watching(pane)
                            and (worker is None or (is_quiet(status(worker), worker) and not watching(worker['id']))))

                if not still_quiet():
                    return False

                def recheck():
                    if not still_quiet() or (worker is not None and review_links.unreviewed_work(worker, entry, self.scope)):
                        raise helper_tabs.Stale('The helper is no longer quiet or is being viewed.')

                import undo  # here: undo.py imports this module
                closed = undo.capture_safe(pane, run, [entry])
                try:
                    undo.close_tab(pane, run, closed, helper_tabs.visible_name(entry) or pane,
                                   close=lambda: close_pane(pane, run, guard=recheck, idle=idle), idle=idle)
                except undo.CloseInterrupted as exc:
                    if exc.status == 409:
                        return False
                    if not exc.members:
                        raise
                    print(f'helper close {pane}: {exc}', file=sys.stderr)
                return True
        finally:
            if lock is not None:
                lock.release()

    def _reason(self, pane, record, role, by_id, panes, worker_of, idle, group_by='', *,
                waiting=frozenset(), idle_limit=IDLE):
        """(condition, reason, wait) when a close condition holds now, else None."""
        quiet = idle[pane]
        if record.get('kind') == 'own' and record.get('moved_by') == 'user':
            return None  # a helper kept open by Mak is now a separate task
        if task_tree.is_child(record, role, group_by):
            owner, bound = _owner(record)
            if owner not in panes:
                return 'owner-gone', 'its owner tab is gone', GRACE
            now_thread = _thread(by_id.get(owner))
            if bound and now_thread and bound != now_thread:
                return 'owner-moved', 'its owner tab changed conversations', GRACE
        worker = worker_of.get(pane)
        if role == 'reviewer' and worker is None:
            return 'unlinked', 'its review ended', GRACE
        if worker is not None:
            if worker in waiting:
                return None
            # A linked reviewer waits for the next turn; close it only when both tabs have been quiet a long time.
            if min(quiet, idle.get(worker, quiet)) >= idle_limit:
                worker_entry = by_id.get(worker)
                if worker_entry is not None and review_links.unreviewed_work(worker_entry, by_id[pane], self.scope):
                    return None
                return 'idle', f'the review has been idle for {_idle_duration(idle_limit)}', 0
            return None
        if role in ADVISOR and quiet >= idle_limit:
            return 'idle', f'the advisor has been idle for {_idle_duration(idle_limit)}', 0
        return None

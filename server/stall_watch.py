"""Observe-only stall and tool-loop watchdog for live agent tabs.

Never auto-kills, never auto-reprompts, never touches tmux, and never writes to disk.
"""
from collections import Counter
import os
import threading
import time

import factory
import helper_close

SILENT_SECONDS = int(os.environ.get('TETHER_STALL_SILENT_SECONDS', 15 * 60))
LOOP_WINDOW = 4
LOOP_MIN_REPEATS = 3
AGENTS = ('claude', 'codex', 'antigravity')
PROGRESS_TOOLS = frozenset({
    'Edit',
    'Write',
    'MultiEdit',
    'apply_patch',
    'write_to_file',
    'replace_file_content',
    'multi_replace_file_content',
})


def _norm_text(value):
    return ' '.join(str(value or '').split()).lower()


def _norm_pair(tool):
    return (_norm_text(tool.get('name')), _norm_text(tool.get('title')))


def _paid_route(entry):
    agent = entry.get('agent')
    if agent == 'antigravity':
        cred = entry.get('agy_credential')
        if cred == 'vertex':
            return 'antigravity:vertex'
        if cred == 'gemini-key':
            return 'antigravity:gemini-key'
    elif agent == 'codex' and entry.get('codex_profile') == 'foundry':
        return 'codex:foundry'
    return None


def _is_wait_exempt(pane_id, entry, info, wait_exempt_panes):
    if pane_id in wait_exempt_panes:
        return True
    if helper_close.background_work_hold(info, entry) is not None:
        return True
    if info.get('backgroundWait') is True:
        return True
    if bool(entry.get('tasks')) or bool(info.get('tasks')):
        return True
    entry_watches = entry.get('watches') or ()
    info_watches = info.get('watches') or ()
    if (any(isinstance(w, dict) and w.get('state') == 'running' for w in entry_watches)
            or any(isinstance(w, dict) and w.get('state') == 'running' for w in info_watches)):
        return True
    if bool(entry.get('crons')) or bool(info.get('crons')):
        return True
    return False


def detect_tool_loop(entry, readers):
    """Return a tool_loop alert dict for entry, or None."""
    tools = factory.recent_tools(entry, readers)
    if not tools:
        return None
    cut = 0
    for idx, tool in enumerate(tools):
        if not tool.get('error') and tool.get('name') in PROGRESS_TOOLS:
            cut = idx + 1
    completed = [tool for tool in tools[cut:] if tool.get('done') is True]
    if len(completed) < LOOP_WINDOW:
        return None
    window = completed[-LOOP_WINDOW:]
    if not all(tool.get('error') is True for tool in window):
        return None
    pairs = [_norm_pair(tool) for tool in window]
    top_pair, top_count = Counter(pairs).most_common(1)[0]
    if top_count >= LOOP_MIN_REPEATS:
        first_match = next(tool for tool, pair in zip(window, pairs) if pair == top_pair)
        tool_name = first_match.get('name') or 'Tool'
        count = top_count
        first_at = first_match.get('at')
    elif len({_norm_text(tool.get('name')) for tool in window}) == 1:
        tool_name = window[0].get('name') or 'Tool'
        count = LOOP_WINDOW
        first_at = window[0].get('at')
    else:
        return None
    return {
        'kind': 'tool_loop',
        'label': f'Tool loop · {count}× {tool_name}',
        'detail': f'Last {LOOP_WINDOW} completed tool calls failed ({count}× {tool_name}).',
        'tool': tool_name,
        'count': count,
        'since': first_at,
    }


def _transcript_mtime(entry):
    path = entry.get('transcript')
    if not path:
        return None
    try:
        return os.stat(path).st_mtime
    except (OSError, TypeError):
        return None


class StallWatch:
    """Thread-safe, observe-only tracker for stalled or looping agent panes."""

    def __init__(self, silent_seconds=None):
        self._lock = threading.Lock()
        self._silent_seconds = SILENT_SECONDS if silent_seconds is None else silent_seconds
        self._working = {}  # pane_id -> (thread, mono_since, wall_since)
        self._alerts = {}   # pane_id -> alert dict

    def observe(self, entries, status, readers, *, now=None, wall_now=None,
                wait_exempt_panes=None, spend_paused_routes=None):
        mono = time.monotonic() if now is None else now
        wall = time.time() if wall_now is None else wall_now
        exempt = set(wait_exempt_panes or ())
        paused_routes = set(spend_paused_routes or ())
        live = set()
        new_alerts = {}

        for entry in entries:
            try:
                pane_id = entry.get('id')
                if not pane_id:
                    continue
                live.add(pane_id)
                if entry.get('agent') not in AGENTS or entry.get('sleeping'):
                    with self._lock:
                        self._working.pop(pane_id, None)
                    continue
                info = status(entry)
                if not isinstance(info, dict) or info.get('state') != 'Working':
                    with self._lock:
                        self._working.pop(pane_id, None)
                    continue

                thread = entry.get('thread')
                with self._lock:
                    tracked = self._working.get(pane_id)
                    if tracked is None or tracked[0] != thread:
                        tracked = (thread, mono, wall)
                        self._working[pane_id] = tracked
                _, working_since, since_wall = tracked

                alert = detect_tool_loop(entry, readers)
                if alert is None and paused_routes:
                    route = _paid_route(entry)
                    if route in paused_routes:
                        alert = {
                            'kind': 'spend_breach',
                            'label': 'Spend limit reached',
                            'detail': f'Paid route {route} reached its daily limit.',
                        }
                if alert is None and not _is_wait_exempt(pane_id, entry, info, exempt):
                    elapsed = mono - working_since
                    if elapsed >= self._silent_seconds:
                        mtime = _transcript_mtime(entry)
                        if mtime is None:
                            quiet = elapsed
                        else:
                            mtime_quiet = wall - mtime
                            quiet = min(elapsed, mtime_quiet) if mtime_quiet >= self._silent_seconds else None
                        if quiet is not None:
                            mins = max(1, int(quiet // 60))
                            alert = {
                                'kind': 'silent_working',
                                'label': f'Silent {mins}m',
                                'detail': 'Working with no transcript or tool activity.',
                                'quiet_seconds': int(quiet),
                                'since': int(since_wall),
                            }
                if alert is not None:
                    new_alerts[pane_id] = alert
            except Exception:  # noqa: BLE001 - one bad pane must never break observation
                continue

        with self._lock:
            self._working = {pid: val for pid, val in self._working.items() if pid in live}
            self._alerts = new_alerts
            return {pid: dict(alert) for pid, alert in self._alerts.items()}

    def for_pane(self, pane_id):
        with self._lock:
            alert = self._alerts.get(pane_id)
            return dict(alert) if alert is not None else None

    def snapshot(self, live_panes=None):
        with self._lock:
            if live_panes is None:
                return {pid: dict(alert) for pid, alert in self._alerts.items()}
            allowed = set(live_panes)
            return {pid: dict(alert) for pid, alert in self._alerts.items() if pid in allowed}


WATCH = StallWatch()

"""Mobile transcript and message bridge to one existing Codex CLI thread."""
import child_python  # noqa: F401  First: the imports below keep the Python that child commands name.
import json_guard  # noqa: F401  Before any thread encodes JSON.
import bisect
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeout, wait
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime
from functools import lru_cache, partial
import gzip
import html
import hashlib
import errno
import hmac
import json
import logging
import math
import os
import re
import secrets
import socket
import sqlite3
import stat
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import traceback
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlsplit

from agents import claude_consume, claude_snapshot, discover, usage
from agents import records
import agents
import audit
import caller_pane
import answer_gate
import codex_messages
import codex_queue
import continuations
import coordinator
import file_cache
import injected_prompts
import pane_icons
import parser_store
import procinfo
import antigravity
import agy_acp
import claude_acp
import cleared_chats
import codex_acp
import agy_sandbox_watch
import antigravity_accounts
import antigravity_models
import antigravity_provider
from antigravity import snapshot as antigravity_snapshot, transcript_message as antigravity_message, window_active
from terminal_input import NAME_HELP, valid_name, fork_chat, new_window_after, ConversationChanged, DeliveryUnknown, DraftError, card_key, menu_choose, picker_choose, unqueue, DraftKept, clear_draft as terminal_clear_draft, type_text, live_status, capture, capture_screen, submit as terminal_submit, respond_approval, OpenTabToAnswer, plan_menu, start_agent, create_session, shell_snapshot, shell_submit, verify
from terminal_input import DeliveryUncertain, DraftUnverified, UnconfirmedDelivery, with_unsent_note
from terminal_input import DraftChanged, InputDraftNotReady, input_draft, send_input_draft
from terminal_input import TrustCardOpen, input_ready
from quota_notices import clean as clean_error, error_message, merge as merge_quota_notices
import tool_details
import subagents
import task_process
import subagent_stop
import activity
import broadcast
import catalog
import canary_fix
import captain
import captain_tab
import claude_probe
import claude_canary
import codex_canary
import codex_rollouts
import quiet_frames
import codex_models
import claude_hooks
import ask_bridge
import footer
import accounts
import live_usage
import plan_usage
import login_flow
import saved_accounts
import history
import chat_hidden
import live as live_state
from terminal_input import _agent_version as agent_version
from terminal_input import UUID, UNVERIFIED_RESUME, ResumeSyntaxError, resume_command, resume_session, resume_targets, rename_agent
from terminal_input import codex_rollout_mark, codex_rollout_state, fresh_codex_screen, transcript_busy
from terminal_input import stash_quiet_draft, restore_check, clear_unsent, prompt_draft
from terminal_input import ScreenPromptChanged, choose_permissions_tab, escape_sent, needs_prompt_file, screen_key_prompt, screen_stamp, tracked_tether_delivery, verify_screen_key
import model_picker
import prompt_actions
import notification_priority
import push
import shortcuts
import prefs_sync
import tether_zone
import tab_brief
import backlog
import backlog_github
import backlog_release
import outcomes
import outcomes_api
import codex_provider
import delegate
import worktrees
import agent_tabs
import self_close
import tab_tidy
import review_links
import review_scope
import foundry_spend
import transcribe
import tts
import voice_log
import friday_proxy
import live_mode
import attention
import friday_notes
import friday_ask
import friday_drafts
import friday_think
import reminders
import saved_layouts
import watches
import op_log
import task_sources
import suggest_groups
import suggest_names
import thread_started
import shell_log
import send_timing
import terminal_replies
import side_question
import reply_preview
import bang_run
import uploads
import media_files
import previews
import dev_previews
import repo_panel
import teams_replies
import call_commands
import urgent_ping
import file_thumbs
import files
import office_addon
import old_hosts
import auth
import needs
import select
import sys
import socket
import paths
import side_shells
import host_actions
import host_stats
import tmux_merge
import restart_tab
import sleep_state
import pane_transition
import sleep_tabs
import quick_tab
import tmux_names
import tmux_priority
import auto_resume
import auto_stacks
import window_size
import projects
import projects_api
import work_api
import work_feeds
import work_jira
import groups
import helper_close
import task_tree
import task_tree_answer
import task_tree_api
import task_tree_close
import helper_tabs
import groups_api
import ultracode
import undo
import undo_api
import upkeep_api
import urgent_call_api
import ops_agent
import undo_store
import codex_level
import commit_gate
import agent_catalog
import roles
import claude_advisor
import optimizations
import optimizations_metrics
import auto_merge
import collision_radar
import factory
import factory_goals
import factory_history
import stall_watch
import triage_context
import verification_receipts
import command_history
import command_auto
import command_router
import write_auth
import activity_time
import ui_usage
import feedback
import codex_trust
import autonomy
import approval
import approval_rules
import custom_layouts
import app_identity
import backgrounds
import codex_runs
import browser
import browser_api
import browser_container
import mac_browser
import browser_cdp
import updates

ROOT = Path(__file__).resolve().parent
KEEPALIVE = 10
UI_ASSETS = {name: (ROOT / name).read_text() for name in ('index.html', 'app.js')}
STATIC_ASSETS = {'/mobile/' + p.name: p.read_bytes() for p in [*(ROOT / 'vendor').glob('*.js'), ROOT / 'sw.js', ROOT / 'manifest.webmanifest', *ROOT.glob('*.png')]}
TERMINAL_ASSETS = {'html': (ROOT / 'termius.html').read_text(), 'js': (ROOT / 'termius.js').read_text()}
TERMINAL_IME_JS = (ROOT / 'terminal_ime.js').read_text()
CONFIG = paths.private_file('default_conversation.json')
TTYD_PORT = int(os.environ.get('MOBILE_TMUX_TTYD_PORT', '7682'))
MAIN_PORT = int(os.environ.get('MOBILE_TMUX_PORT', '7683'))
# Container response headers that act on the whole host or would let the container pick who frames it.
LIVE_DROPPED_HEADERS = {'set-cookie', 'set-cookie2', 'clear-site-data', 'content-security-policy',
                        'content-security-policy-report-only', 'x-frame-options', 'access-control-allow-origin',
                        'access-control-allow-credentials', 'refresh'}


RESPONSE_STATUS = re.compile(rb'HTTP/1\.[01] ([1-5][0-9][0-9])(?: [\x20-\x7e]*)?')
RESPONSE_FIELD = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+:[ \x21-\x7e]*")


def strict_response_code(head):
    """The status code of a response head (no blank line), or None when any part is malformed: a bare CR or LF, a
    tab, a folded line, a byte outside printable ASCII, or a bad field name. Browsers accept some of these forms, so
    a lenient parser here would let a header pass the filter unseen."""
    lines = head.split(b'\r\n')
    match = RESPONSE_STATUS.fullmatch(lines[0])
    if not match or not all(RESPONSE_FIELD.fullmatch(line) for line in lines[1:]):
        return None
    return int(match.group(1))


def live_ancestors(host):
    """The frame-ancestors source list for the live view: only Tether's main origin on the same host may frame it.
    That is https on the default port (tailscale serve) or the main port itself (a direct connection). The host menu's
    other Tether servers count too: one of them may show this Tether in a frame, and CSP checks every ancestor."""
    name = urlsplit('//' + host).hostname or ''
    if not re.fullmatch(r'[a-z0-9.-]{1,253}', name):
        return "'none'"
    return ' '.join(['https://%s http://%s:%d https://%s:%d' % (name, name, MAIN_PORT, name, MAIN_PORT)] + prefs_sync.host_origins())
SEND_LOCK = send_timing.SendLock()
SEND_FINISH = 10  # seconds a stop waits for a send; Antigravity's check after Enter alone takes up to 4
side_question.SEND_LOCK = SEND_LOCK  # the copy key waits for a message that Tether types
WATCHING = {}
WATCHED = {}
WATCHING_LOCK = threading.Lock()


def chat_folder(value):
    """Validate an explicit working folder before a tmux write."""
    if (not isinstance(value, str) or len(value) > 1024
            or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in value)):
        raise ValueError('Folder not found.')
    if value == '~' or value.startswith('~/'):
        value = str(paths.HOME) + value[1:]
    if not os.path.isabs(value):
        raise ValueError('Folder not found.')
    try:
        folder = os.path.realpath(value)
        if os.path.isdir(folder):
            return folder
    except (OSError, ValueError):
        pass
    raise ValueError('Folder not found.')


def watching(session):
    with WATCHING_LOCK:
        return WATCHING.get(session, 0) > 0 or time.monotonic() - WATCHED.get(session, float('-inf')) < 10


def notify(payload, urgent):
    threading.Thread(target=push.send_all, args=(payload, urgent), daemon=True).start()


def deliver_reminder_push(reminder):
    """Send Web Push to the occurrence's audience with the urgent delivery setting."""
    mode = push.delivery_settings().get('urgent', 'sound')
    if mode == 'off':
        return True

    def send(endpoints, accepted, before_each):
        push.send_all(reminders.payload(reminder, silent=mode == 'silent'), True, store=push.STORE,
                      endpoints=endpoints, on_delivered=accepted, before_each=before_each)

    return reminders.deliver_push(reminder, lambda: push.load_strict(push.STORE), send)


REMINDERS = reminders.Ticker({'push': deliver_reminder_push, 'ping': urgent_ping.remind})


def project_alerts(project):
    """The alert level that a project allows; one that is part of another follows that one. A failed read must not hide an alert."""
    try:
        saved = prefs_sync.load()['prefs']
        return saved.get('projectAlerts', {}).get(saved.get('projectParents', {}).get(project, project), 'all')
    except (OSError, ValueError, AttributeError):
        return 'all'


def tab_project_alerts(entry):
    try:
        return project_alerts(projects.session_project(entry.get('tmux_session'), create=False)[0])
    except (OSError, subprocess.SubprocessError, projects.ProjectError):
        return 'all'


def captain_push(project, job, text):
    if push.allows(project_alerts(project), 'important'):
        push.send_all({'title': 'Captain', 'body': text, 'tag': f'captain-{job}', 'priority': 'important', 'silent': False,
                       'go': 'captain', 'url': '/chat/?go=captain'}, False)


NOTIFIER = push.Notifier(notify, watching, levels=push.pane_levels, delivery=push.delivery_settings, project_level=tab_project_alerts,
                        context=lambda entry: notification_context(entry),
                        finished_low=lambda entry: review_links.in_parent_stage(entry['id'], entry.get('thread')))
WORK_WATCHER = work_api.Watcher(notify, delivery=push.delivery_settings)
# The worktree sweep (B210), the weekly clean-up check (B211) and the daily ops report (B212).
UPKEEP = upkeep_api.Upkeep(notify, push.delivery_settings)
AGY_SANDBOX_WATCH = agy_sandbox_watch.Watcher(
    run=subprocess.run,
    raise_alert=lambda *args, **kwargs: attention.STORE.raise_alert(*args, **kwargs),
    notify=lambda payload, urgent: notify(payload, urgent),
    delivery=push.delivery_settings,
    was_alerted=lambda pane, key: attention.STORE.was_alerted(pane, key),
    on_notice_set=lambda: forget_sessions(),
)


def review_alert(title, body, session, review=None):
    payload = {'title': title, 'body': body, 'tag': 'review-' + session, 'session': session,
               'priority': 'urgent', 'silent': False, 'url': '/mobile/#session=' + quote(session)}
    if review is not None:
        payload['review'] = review
    try:
        ops_agent.record_review(title, body, session, sessions())  # the daily ops report reads paused reviews
    except Exception as exc:  # the report's log must never stop an alert
        print(f'ops review log failed: {exc!r}', file=sys.stderr)
    notify(payload, True)


def roles_alert(title, body, go=None):
    """A role fell back to Auto because its agent is used up (B1203 decision 4A), sent once per used-up period; or,
    with go, a paid route paused at its daily limit: the push opens that Settings page (B1250)."""
    if go:
        notify({'title': title, 'body': body, 'tag': 'spend-' + re.sub(r'\W+', '-', title.lower()),
                'priority': 'important', 'silent': False, 'go': go, 'url': f'/chat/?go={go}'}, False)
        return
    notify({'title': title, 'body': body, 'tag': 'roles-auto', 'priority': 'important', 'silent': False,
            'url': '/chat/'}, False)


def auto_merge_alert(title, body, session):
    payload = {'title': title, 'body': body, 'tag': 'auto-merge-' + str(session), 'priority': 'important', 'silent': False}
    if session:
        # B25: a pane link is /chat/open/N, the route that brings a running installed app to that pane.
        number = re.fullmatch(r'%(\d{1,9})', str(session))
        payload.update(session=session, url=f'/chat/open/{number[1]}' if number else '/chat/')
    notify(payload, False)


def auto_merge_roots():
    """The repositories of the live agent tabs, for the trust ladder in Settings. Cached lookups only cost git once."""
    roots = []
    deadline = time.monotonic() + 2
    for entry in current_sessions():
        if entry.get('agent') not in factory.AGENTS or len(roots) >= 4:
            continue
        try:
            root = factory.repository(tab_folder(entry), deadline=deadline)
        except (OSError, KeyError, ValueError, TypeError):
            continue
        if root and root not in roots:
            roots.append(root)
    return roots


REVIEW_SOURCE_TAIL_BYTES = 8 * 1024 * 1024


def review_turn_open(entry):
    path = entry.get('transcript')
    return entry.get('agent') == 'codex' and isinstance(path, str) and transcript_busy(path)


def review_turn_source(entry, *, include_open=False):
    """Return the latest turn, with the preceding completion when a Tether wake ends the transcript."""
    def classify(records, **options):
        identify = partial(review_links.prompt_source, entry)
        return notification_priority.turn_source(entry.get('agent'), records, identify=identify,
                                                 distinguish_missing=True, with_time=True, require_receipts=True,
                                                 **options)

    result = classify(notification_records(entry, with_offset=True, require_read=True), include_open=include_open)
    if include_open:
        if entry.get('agent') == 'antigravity' and result[0] in injected_prompts.WAKE_KINDS:
            records, whole = _transcript_tail_records(entry, REVIEW_SOURCE_TAIL_BYTES, whole=True, require_read=True)
            return classify(records, include_open=True) if whole else ('unknown', *result[1:])
        return result
    if entry.get('agent') == 'antigravity':
        if result[0] in ('user', 'unknown', 'unknown-background', *injected_prompts.WAKE_KINDS):
            # Exports rewrite old steps out of order, so a tail can bring back an older prompt.
            # Only the whole export shows which prompt is newest.
            records, whole = _transcript_tail_records(entry, REVIEW_SOURCE_TAIL_BYTES, whole=True, require_read=True)
            if whole:
                result = classify(records, latest_turn=True)
                if result[0] in injected_prompts.WAKE_KINDS:
                    return (*result, classify(records, skip_wakes=True))
            elif result[0] == 'user':
                result = ('unknown', *result[1:])
    elif result[0] in ('unknown', 'unknown-background'):
        # latest_turn: a prompt after the latest reply starts a turn with no reply yet.
        # The wider tail must not credit an earlier turn's prompt to it.
        result = classify(_transcript_tail_records(entry, REVIEW_SOURCE_TAIL_BYTES, with_offset=True, require_read=True),
                          latest_turn=True)
    if result[0] in injected_prompts.WAKE_KINDS and entry.get('agent') != 'antigravity':
        records = _transcript_tail_records(entry, REVIEW_SOURCE_TAIL_BYTES, with_offset=True, require_read=True)
        result = classify(records, latest_turn=True)
        if result[0] not in injected_prompts.WAKE_KINDS:
            return result
        return (*result, classify(records, skip_wakes=True))
    return result


def review_wake_open(entry):
    return review_turn_source(entry, include_open=True)[0] in injected_prompts.WAKE_KINDS


def review_stall_notice(entry, saved_at, matches):
    """Check all native worker prompts for one saved notice, including turns with no reply."""
    agent = entry.get('agent')
    if agent not in ('claude', 'codex', 'antigravity') or entry.get('ambiguous'):
        return None
    found, uncertain = False, False

    def identify(record, text):
        nonlocal found, uncertain
        if matches(text):
            stamp = (dict(timestamp=record.get('created_at')) if agent == 'antigravity' else record)
            at = notification_priority._timestamp(stamp)
            if at is not None and at >= saved_at:
                found = True
            else:
                try:
                    receipt = injected_prompts.bound_receipt(entry, record)
                except injected_prompts.ReceiptsUnreadable:
                    uncertain = True
                else:
                    found = (receipt is not None and receipt['metadata']['prompt'] == 'review'
                             and receipt['at'] >= int(saved_at * 1000))
                    uncertain |= at is None and not found
        # In latest_user mode, the classifier keeps scanning past other prompts.
        return 'user' if found else 'tether'

    try:
        path = entry['transcript']
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), 'rb') as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                return None
            end = 0
            for offset, record, complete, length in history.records(stream, 0, before.st_size):
                end = offset + length
                if not complete or not isinstance(record, dict):
                    uncertain = True
                    continue
                if agent == 'codex':
                    record['_offset'] = offset  # Receipt binding uses the native line's byte position.
                notification_priority.turn_source(agent, [record], identify=identify, latest_user=True)
                if found:
                    break
            after = os.stat(path)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            return None
        if found:
            return True
        if not uncertain and end == before.st_size:
            return False
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        pass
    return None


REVIEW_GATE_LOG_CACHE = (None, ({}, 0))  # (path, metadata of both logs) -> (rows by identity, horizon)
REVIEW_GATE_LANDED = None  # loaded on the first read; maps confirmed log-row digests to True
REVIEW_GATE_LANDED_FILE = paths.CACHE / 'review-gate-landed.json'
REVIEW_GATE_LANDED_MAX = 4096
REVIEW_GATE_LANDED_BYTES = REVIEW_GATE_LANDED_MAX * 80 + 2  # 64 hex digits, the value, and JSON punctuation per entry
REVIEW_GATE_LANDED_LOCK = threading.Lock()
REVIEW_GATE_SECONDS = 1.5
REVIEW_GATE_AGENTS = ('claude', 'codex', 'antigravity')  # the sources whose gate rows name a conversation


def _review_gate_metadata(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise OSError('Commit gate log is not a regular file')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _read_review_gate_log(path):
    with open(path, 'rb', opener=lambda name, flags: os.open(name, flags | os.O_NONBLOCK)) as stream:
        info = os.fstat(stream.fileno())  # The writer can rotate the log between stat and open.
        if not stat.S_ISREG(info.st_mode):
            raise OSError('Commit gate log is not a regular file')
        return stream.read()


# Seconds between a commit-msg hook's `at` stamp and its append. Each Git call in the hook times out after 0.5 s, so a
# hook takes a few seconds at most; this bound is far above that.
REVIEW_GATE_LEGACY_SLACK = 600


def _review_gate_horizon(current, rotated):
    """B553: the time before which review binding rows may be missing from the two logs (0: none discarded)."""
    if rotated is None:
        marker = commit_gate.log_marker(current or b'')
        return marker['at'] if marker else 0  # A marker with no older file: that older file was removed.
    marker = commit_gate.log_marker(rotated)
    if marker:
        return marker['at']
    marker = commit_gate.log_marker(current or b'')
    if marker and 'horizon' in marker:
        return marker['horizon']
    # The older file was rotated before B553 wrote markers. Its first row was stamped at most a hook's run time before
    # the rotation that started that file, so rows of the file before it are older than this bound. It holds until
    # the next rotation writes a marker with a known horizon.
    for line in rotated.split(b'\n', 64)[:64]:
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        at = row.get('at') if isinstance(row, dict) else None
        if type(at) in (int, float) and math.isfinite(at) and at > 0:
            return at + REVIEW_GATE_LEGACY_SLACK
    return math.inf


def review_gate_records():
    """Return review binding rows by identity and the time before which history may be missing."""
    global REVIEW_GATE_LOG_CACHE
    path = commit_gate.log_path()
    sources = (path, path.with_name(path.name + '.1'))
    try:
        for _ in range(3):
            before = tuple(_review_gate_metadata(source) for source in sources)
            if before[0] is None and before[1] is not None:
                continue  # The writer has moved the log and has yet to create the new one.
            key = (path, *before)
            cached_key, result = REVIEW_GATE_LOG_CACHE
            if key == cached_key:
                return result
            try:
                current, rotated = (_read_review_gate_log(source) if mark else None
                                    for source, mark in zip(sources, before))
            except FileNotFoundError:
                continue
            after = tuple(_review_gate_metadata(source) for source in sources)
            if all((old and old[:2]) == (new and new[:2]) for old, new in zip(before, after)):
                break
        else:
            return {}, math.inf
    except OSError:
        return {}, math.inf

    records = {}
    seen = set()
    landings = {}  # B1019: the commit of each post-commit record; a record follows its commit-msg row in the log
    for data in (current, rotated):
        if not data:
            continue
        # Drop a partial last line and break ties by newest log order.
        for line in reversed(data.rpartition(b'\n')[0].split(b'\n')):
            if b'commit-msg' not in line and b'"landed"' not in line and b'"post-commit"' not in line:
                continue
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(row, dict):
                continue
            posted = row.get('event') == 'commit' and row.get('via') == 'post-commit'
            if posted:
                oid, landing = row.get('commit'), commit_gate.landing_key(row)
                if not landing or not isinstance(oid, str) or not commit_gate.GIT_OID.fullmatch(oid):
                    continue
                landings[landing] = oid  # B1857: a row that names a conversation is also a binding row below.
            tool = row.get('event') == 'landed'
            source = 'claude' if tool else row.get('source')
            session, folder, at = (row.get(field) for field in ('session', 'folder', 'at'))
            unplaced = tool and row.get('unplaced') is True  # B978: it names no worktree
            if (source not in REVIEW_GATE_AGENTS or not isinstance(session, str) or not review_links.UUID.fullmatch(session)
                    or not unplaced and (not isinstance(folder, str) or not os.path.isabs(folder))
                    or type(at) not in (int, float) or type(at) is float and not math.isfinite(at) or at <= 0):
                continue
            if unplaced:
                pass
            elif tool:
                count, oid = row.get('count'), row.get('commit')
                if (type(count) is not int or count < 1 or row.get('landed') not in ('verified', 'none', 'unknown', 'missing')
                        or '\0' in folder or not isinstance(oid, str) or not commit_gate.GIT_OID.fullmatch(oid)
                        or commit_gate.git_dir_key(row.get('git_dir')) is None):
                    continue
            elif not posted:
                head = row.get('head')
                if (row.get('via') != 'commit-msg' or row.get('verdict') == 'block'
                        or head is not None and not isinstance(head, str)):
                    continue
                landing = commit_gate.landing_key(row)
                row['commit'] = landings.pop(landing, None) if landing else None
            cache_key = hashlib.sha256(line).digest()
            if cache_key in seen:
                continue
            seen.add(cache_key)
            records.setdefault((source, session), []).append(dict(row, kind='tool' if tool else 'commit-msg',
                                                               cache_key=cache_key))
    for rows in records.values():
        rows.sort(key=lambda row: row['at'], reverse=True)
    result = records, _review_gate_horizon(current, rotated)
    if before == after:  # An append during the read can leave more rows to read on the next call.
        REVIEW_GATE_LOG_CACHE = key, result
    return result


@lru_cache(maxsize=256)
def _review_gate_lineage(path, size, mtime_ns, inode):
    # The hook replaces the file by a rename, so the inode changes on each write even when size and mtime do not.
    with open(path, 'rb', opener=lambda name, flags: os.open(name, flags | os.O_NONBLOCK)) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or (info.st_size, info.st_mtime_ns, info.st_ino) != (size, mtime_ns, inode):
            raise OSError('Hook state changed before it could be read')
        state = json.load(stream)
    if not isinstance(state, dict) or state.get('session_id') != path.stem:
        return ()
    lineage = state.get('lineage')
    if not claude_hooks.valid_lineage(lineage):
        return ()
    return sorted(reversed(lineage), key=lambda item: item['at'], reverse=True)


def review_gate_rows(entry, source, thread, threshold):
    records, horizon = review_gate_records()
    identity = (source, thread)
    rows = {row['cache_key']: row for row in records.get(identity, ())}
    owner = [entry.get('owner_pid'), entry.get('process_start')]
    if not claude_hooks.valid_process_identity(*owner):
        return list(rows.values()), horizon
    for key, candidates in records.items():
        if key == identity or candidates[0]['at'] <= threshold:
            continue
        path = paths.CACHE / 'hooks' / (key[1] + '.json')
        try:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                continue
            lineage = _review_gate_lineage(path, info.st_size, info.st_mtime_ns, info.st_ino)
        except (OSError, ValueError, RecursionError):
            continue
        for row in candidates:
            if row['at'] <= threshold:
                break
            chain = next((item['chain'] for item in lineage if item['at'] <= row['at']), ())
            if owner in chain:
                rows.setdefault(row['cache_key'], row)
    return sorted(rows.values(), key=lambda row: row['at'], reverse=True), horizon


def _read_review_gate_landed():
    try:
        with open(REVIEW_GATE_LANDED_FILE, 'rb',
                  opener=lambda name, flags: os.open(name, flags | os.O_NONBLOCK | os.O_NOFOLLOW)) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > REVIEW_GATE_LANDED_BYTES:
                return {}
            data = stream.read(REVIEW_GATE_LANDED_BYTES + 1)
        rows = json.loads(data) if len(data) <= REVIEW_GATE_LANDED_BYTES else None
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(rows, dict):
        return {}
    cache = {bytes.fromhex(key): True for key, value in rows.items()
             if value is True and re.fullmatch(r'[0-9a-fA-F]{64}', key)}
    return dict(list(cache.items())[-REVIEW_GATE_LANDED_MAX:])


def _write_review_gate_landed():
    path = REVIEW_GATE_LANDED_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='ascii', dir=path.parent,
                                             prefix=path.name + '.', delete=False) as stream:
                temporary = Path(stream.name)
                os.fchmod(stream.fileno(), 0o600)
                json.dump({key.hex(): True for key in REVIEW_GATE_LANDED}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    except OSError:
        pass  # The landing remains confirmed in memory.


def _review_gate_landed(row, *, deadline):
    """True, False, None or 'pending' (commit_gate.record_landed). Only a confirmed landing is cached."""
    global REVIEW_GATE_LANDED
    if time.monotonic() >= deadline:
        return None
    folder = row['folder']
    key = row['cache_key']
    if row.get('commit'):  # B1019: Git's post-commit hook recorded it
        return True if commit_gate.cached_git_dir_matches(folder, commit_gate.git_dir_key(row.get('git_dir'))) else None
    with REVIEW_GATE_LANDED_LOCK:
        if REVIEW_GATE_LANDED is None:
            REVIEW_GATE_LANDED = _read_review_gate_landed()
        cached = key in REVIEW_GATE_LANDED
    if cached:
        return True if commit_gate.cached_git_dir_matches(folder, commit_gate.git_dir_key(row.get('git_dir'))) else None
    landed = commit_gate.record_landed(row, deadline=deadline)
    if landed is True:
        with REVIEW_GATE_LANDED_LOCK:
            if key not in REVIEW_GATE_LANDED:
                if len(REVIEW_GATE_LANDED) >= REVIEW_GATE_LANDED_MAX:
                    del REVIEW_GATE_LANDED[next(iter(REVIEW_GATE_LANDED))]
                REVIEW_GATE_LANDED[key] = True
                _write_review_gate_landed()
    return landed


def _worktree_removed(row):
    """True only when the row's folder and Git directory are both gone. A moved worktree keeps its Git directory, and a
    path that cannot be read is not proof of removal."""
    for path in (row['folder'], row['git_dir']['path']):
        try:
            os.lstat(path)
            return False
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return False
    return True


def _review_target(entry):
    """Resolve a bound request, a post-verdict scope, or a new request's folder.

    A confirmed landing can select its folder. When a recorded landing's worktree was removed, the request's folder or
    the agent's folder takes its place only if its HEAD holds that commit (B1019). Skip a proven abort. When the newest eligible row is pending or
    uncertain, hold the request: neither that row nor an older worktree establishes where the work landed."""
    folder, after = entry.get('review_folder'), entry.get('review_after')
    follow_up = 'review_after' in entry
    unread = None
    if folder and not follow_up:
        return folder, commit_gate.git_dir_key(entry.get('review_git_dir'))
    source = entry.get('agent')
    thread = helper_tabs._thread(entry)
    started = entry.get('process_start')
    use_gate = after is not None if follow_up else started
    if source in REVIEW_GATE_AGENTS and thread and not entry.get('codex_unresolved') and use_gate:
        threshold = after
        if not follow_up:
            try:
                started_ms = agents.started_ms(started)
            except (OSError, TypeError, ValueError, OverflowError):
                started_ms = None
            threshold = started_ms / 1000 if started_ms is not None else None
        if threshold is not None:
            deadline = time.monotonic() + REVIEW_GATE_SECONDS
            rows, horizon = review_gate_rows(entry, source, thread, threshold)
            gap = horizon > threshold  # B553: rows after the threshold may be missing from the log
            for record in rows:
                if not record['at'] > threshold or gap and record['at'] < horizon:
                    break
                if record.get('unplaced') is True:
                    return review_links.ScopeUnconfirmed(record['cache_key'].hex(), reason='unplaced'), None
                candidate = record['folder']
                if record['kind'] == 'tool':
                    # commit_gate.landed() names the worktree only where the commit-msg hook wrote no row, so the
                    # row decides without a Git call. Its Git directory must still be the one the commit landed in.
                    landed = commit_gate.cached_git_dir_matches(candidate, commit_gate.git_dir_key(record['git_dir']))
                    if not landed:
                        try:
                            os.stat(candidate)
                        except FileNotFoundError:
                            # The landing is known, but its worktree is gone. Pin the identity if the fallback
                            # resolves back to that path.
                            unread = record
                            gap = False
                            break
                        except (OSError, ValueError):
                            pass
                        landed = None
                else:
                    landed = _review_gate_landed(record, deadline=deadline)
                    if landed is None and record.get('commit') and _worktree_removed(record):
                        if merged := next((path for path in (folder, agent_folder(entry)) if path and
                                           commit_gate.contains(path, record['commit'], deadline=deadline)), None):
                            if merged == folder:
                                return merged, commit_gate.git_dir_key(entry.get('review_git_dir'))
                            return merged, _fallback_git_dir(merged, record)
                if landed is False:
                    continue
                if landed is not True:
                    return review_links.ScopeUnconfirmed(record['cache_key'].hex(), folder=candidate,
                                                         git_dir=record.get('git_dir')), None
                if follow_up or review_scope.head(candidate):
                    return candidate, commit_gate.git_dir_key(record.get('git_dir'))
                unread = record
                gap = False  # The newest landed row is after the gap; the gap does not decide this request.
                break
            # A gap can hide Claude tool rows even without the ready hook. Keep the folder fallback for repositories
            # without that hook, where commits do not reliably write a binding row.
            if gap and commit_gate.hook_writes_rows(folder or agent_folder(entry), deadline=deadline) is not False:
                return review_links.ScopeUnconfirmed(f'log:{horizon!r}', reason='log'), None
    if folder:
        return folder, commit_gate.git_dir_key(entry.get('review_git_dir'))
    if after is not None:
        return folder, None
    fallback = agent_folder(entry)
    if unread is not None and fallback:
        return fallback, _fallback_git_dir(fallback, unread)
    return fallback, None


def _fallback_git_dir(path, row):
    """B524: the identity that binds the agent folder after the selected row's HEAD read failed, for example between a
    worktree move and the add of its replacement. A folder outside the row's folder (after symlinks) gets None, and
    review_scope_of reads its identity. A folder under it keeps the row's identity, unless one Git call finds a
    checkout whose top-level folder is strictly below the row's folder (a nested repository or linked worktree), a
    read before that call found the same Git directory (path, dev, ino) at a .git entry from the path up, each .git
    entry below that one is one Git passes over (commit_gate.passed_over) and is the same after the call, and the
    row's folder still holds the row's identity after it. The folder then keeps that checkout's identity, so a
    later swap at that path is not bound. A top-level folder at or above the row's folder is not a distinct checkout:
    after a move, Git can resolve the row's old path to the parent checkout."""
    try:
        path, root = os.path.realpath(path), os.path.realpath(row['folder'])
    except (OSError, TypeError, ValueError):
        return commit_gate.git_dir_key(row.get('git_dir'))
    below = root.rstrip(os.sep) + os.sep
    if path != root and not path.startswith(below):
        return None
    row_key = commit_gate.git_dir_key(row.get('git_dir'))
    # B524: read each .git entry below the row's folder once before the Git call, and let Git decide which folder is
    # the checkout. An entry must name the Git directory Git found, so a checkout swapped in after the read (another
    # inode) is not carried. Each entry Git passed over must be one that cannot be a Git directory, the same after the
    # call, so a real repository moved away for the call and back pins the row. Then the row's folder must still hold
    # the row's identity: a repository made at the old path after the row moved is not in the row's worktree.
    before = commit_gate.checkout_entries(path, root)
    found = commit_gate.live_checkout(path)
    if found is None or found[1] is None:
        return row_key
    try:
        top, git_dir = os.path.realpath(found[0]), (os.path.realpath(found[1][0]), *found[1][1:])
    except (OSError, TypeError, ValueError):
        return row_key
    if not top.startswith(below) or path != top and not path.startswith(top + os.sep):
        return row_key
    # Git starts from the deepest folder whose entry names its Git directory. With core.worktree, Git's top-level
    # folder can be another folder.
    named = [folder for folder, item in before.items() if item[0] in ('dir', 'file') and item[1] == git_dir]
    if not named:
        return row_key
    home = max(named, key=len)
    passed = {folder: item for folder, item in before.items() if folder.startswith(home + os.sep)}
    if not all(commit_gate.passed_over(item) for item in passed.values()):
        return row_key
    if commit_gate.checkout_entries(path, home) != passed:
        return row_key
    if row_key is not None and not commit_gate.cached_git_dir_matches(row['folder'], row_key):
        return row_key
    return found[1]


def review_folder(entry):
    folder, _ = _review_target(entry)
    return None if isinstance(folder, review_links.ScopeUnconfirmed) else folder


def review_location(entry):
    """B524: carry the selected folder and its Git directory identity into the next lookup."""
    folder, git_dir = _review_target(entry)
    if not folder or isinstance(folder, review_links.ScopeUnconfirmed):
        return None
    if git_dir is None:
        git_dir = commit_gate.live_git_dir_key(folder)
    return folder, dict(zip(('path', 'dev', 'ino'), git_dir)) if git_dir is not None else None


REVIEW_SCOPES = {}  # pane id -> ((folder, git dir key, work mark), monotonic time, scope)
REVIEW_SCOPE_AGE = 60


def review_scope_of(entry, *, light=False):
    """The review scope of a worker. A request that cannot be delivered (a draft in the reviewer's composer) is tried
    again on each monitor tick. The checklist run and the UI listing then repeat only when the work changed
    (review_scope.fingerprint: commit, base, status, tracked, staged and untracked files), or after REVIEW_SCOPE_AGE
    seconds. Idle close reads an uncached scope without the review request metadata."""
    folder, git_dir = _review_target(entry)
    if isinstance(folder, review_links.ScopeUnconfirmed):
        return folder
    # B524: a known identity must still match after the reads; an identity Git cannot read then is not verified, so
    # the scope is unreadable. With none known, read one now; when Git cannot read it either (a Git without
    # --path-format, as for rows with no identity), the scope keeps the path-only behavior of 4af0c5a3.
    if git_dir is None and folder:
        git_dir = commit_gate.live_git_dir_key(folder)
    mark = review_scope.fingerprint(folder)
    pane_id = entry.get('id')
    hit = False
    if light:
        found = review_scope.scope(folder, light=True)
    else:
        key, now = (folder, git_dir, mark), time.monotonic()
        cached = REVIEW_SCOPES.get(pane_id)
        hit = mark is not None and cached is not None and cached[0] == key and now - cached[1] < REVIEW_SCOPE_AGE
        found = cached[2] if hit else review_scope.scope(folder)
    if git_dir is not None and commit_gate.live_git_dir_key(folder) != git_dir:
        REVIEW_SCOPES.pop(pane_id, None)
        return None
    if found is not None:
        found = dict(found, mark=mark)
        if git_dir is not None:
            found['git_dir'] = dict(zip(('path', 'dev', 'ino'), git_dir))
    if light or hit:
        return found
    for pane in [pane for pane, item in REVIEW_SCOPES.items() if now - item[1] >= REVIEW_SCOPE_AGE]:
        del REVIEW_SCOPES[pane]
    if (mark is not None and found is not None and isinstance(found.get('commit'), str)
            and type(found.get('dirty')) is bool):
        REVIEW_SCOPES[pane_id] = (key, now, dict(found))
    else:
        REVIEW_SCOPES.pop(pane_id, None)
    return found


def review_commit(entry):
    folder, git_dir = _review_target(entry)
    if isinstance(folder, review_links.ScopeUnconfirmed):
        return None
    head = review_scope.head(folder)
    return head if git_dir is None or commit_gate.live_git_dir_key(folder) == git_dir else None


REVIEW_GIT_CALLBACKS = dict(scope=review_scope_of, commit=review_commit, folder=review_location)


def review_level(entry, *, strict=False):
    try:
        shown = codex_level._tmux('display-message', '-p', '-t', entry['id'], '#{@project}')
        value = shown.stdout.strip()
        pid = value if shown.returncode == 0 and autonomy.PROJECT_ID.fullmatch(value) else None
        if strict:
            if shown.returncode != 0 or value and pid is None:
                return 0
            return autonomy.resolve(pid, strict=True)['level']
        return autonomy.resolve(pid)['level']
    except Exception:
        return 0


def blocking_ask_owners():
    """Classify aged asks from one pane snapshot per observation, only when needed."""
    contexts = None
    levels = {}

    def owner(entry):
        """True for a personal Full-auto tab, False for other tabs, None for unreadable context."""
        nonlocal contexts
        if (entry.get('role') == 'advisor' or entry.get('helper') == 'reviewer'
                or entry.get('friday_draft') or entry.get('friday_ask')):
            return False
        if not helper_tabs.verified_thread(entry):
            return None
        if contexts is None:
            contexts = {}
            try:
                shown = codex_level._tmux('list-panes', '-a', '-F',
                                         '#{pane_id}\t#{session_id}\t#{@project}\t#{@tether_helper}')
            except (OSError, subprocess.SubprocessError):
                return None
            if shown.returncode == 0:
                for line in shown.stdout.splitlines():
                    pane, *context = line.split('\t', 3)
                    if len(context) == 3:
                        contexts[pane] = context if contexts.get(pane, context) == context else None
        context = contexts.get(entry['id'])
        if not context or context[0] != entry.get('tmux_session'):
            return None
        _, pid, raw = context
        if pid and not autonomy.PROJECT_ID.fullmatch(pid):
            return None
        if raw:
            record = helper_tabs._record(raw)
            if record is None:
                return None
            if helper_tabs.placement_owner(record)[0] is not None:
                return False
        if pid not in levels:
            levels[pid] = autonomy.resolve(pid or None)['level']
        return levels[pid] == 5

    return owner


def review_parent(entry, entries):
    try:
        exists, record = helper_tabs.load(entry['id'], subprocess.run)
        if exists and record is not None:
            pane, thread = record['owner_pane'], record.get('owner_thread')
            owner = next((item for item in entries if item['id'] == pane), None)
            if owner is None or owner.get('agent') == 'shell':
                return pane, thread
            if owner.get('agent') in ('claude', 'codex', 'antigravity'):
                live_thread = helper_tabs._thread(owner)
                if live_thread is None or thread in (None, live_thread):
                    return pane, live_thread or thread
    except Exception:
        pass
    return None


def review_turn_mark(entry):
    """The checkout that a worker's turn works in and its state, to tell whether the turn changed anything (B1281)."""
    found = review_location(entry)
    top = review_scope.git(found[0], 'rev-parse', '--show-toplevel') if found else None
    mark = review_work_mark(dict(entry, review_folder=found[0])) if top else None
    return f'{mark} {top.strip()}' if mark else None


def review_work_mark(entry):
    cwd = entry.get('review_folder') or entry.get('cwd')
    if not cwd:
        return None
    try:
        outputs = []
        for args in (['git', 'rev-parse', 'HEAD'], ['git', 'status', '--porcelain'], ['git', 'diff', 'HEAD']):
            result = subprocess.run(args, cwd=cwd, env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0'},
                                    capture_output=True, timeout=5)
            if result.returncode:
                return None
            outputs.append(result.stdout)
        return hashlib.sha256(b''.join(outputs)).hexdigest()
    except (OSError, subprocess.SubprocessError):
        return None


def _observe_push(entries):
    try:
        options = helper_tabs.read_panes(subprocess.run)
        opened = {pane for pane, option in options.items() if option.record and option.record['owner_pane'] != pane}
        tests = helper_tabs.test_panes(options)  # the live B1164 choice for this monitor pass
    except Exception as exc:
        opened = set()
        tests = set()
        print(f'push tab ownership read failed: {exc!r}', file=sys.stderr)
    sampled_status = {}
    for entry in entries:
        try:
            if entry.get('owner_pid') and entry.get('writable'):
                status = shared_status(entry)
                # B895: review-link recovery reads this sample, also for a test tab in a link.
                sampled_status[entry['id']] = status
                # B1164: a test tab reports only to its owner tab.
                if entry['id'] not in tests:
                    NOTIFIER.observe(entry, status, opened_by_tab=entry['id'] in opened)
        except Exception:  # one odd pane must never stop the monitor for everyone
            continue
    return sampled_status, tests


HELPER_CLOSER = helper_close.Closer(scope=lambda entry: review_scope_of(entry, light=True))
TASK_CLOSER = task_tree_close.Closer()
TASK_SEND_AT = {}
TASK_USER_AT = {}
TASK_AUTOMATED = {}
TASK_VIEW_AT = {}


def watch_chat(pane, step):
    """A chat view opened (1) or closed (-1): no push for its tab, and its auto-close timer starts again."""
    with WATCHING_LOCK:
        WATCHING[pane] = max(0, WATCHING.get(pane, 0) + step)
        TASK_VIEW_AT[pane] = time.monotonic()


def live_task_tree(entries=None, status=None):
    return task_tree_api.Tree(fresh_sessions() if entries is None else entries, subprocess.run, status or fresh_status,
                              attention.STORE.ask, review_links.escalated, fresh_entries=fresh_sessions)


def task_view(pane):
    with WATCHING_LOCK:
        last = WATCHED.get(pane)
        viewing = WATCHING.get(pane, 0) > 0 or (last is not None and time.monotonic() - last < 10)
        return viewing, max(last or 0, TASK_VIEW_AT.get(pane, 0))


def task_activity(entry):
    version = notification_version(entry)
    return (version, timeline(entry['id']), TASK_SEND_AT.get(entry['id'])) if version is not None else None


def task_close_sweep(entries):
    if not any(helper_tabs.PANE.fullmatch(entry['id']) for entry in entries):
        TASK_CLOSER.reset()
        return
    try:
        tree = live_task_tree(entries, shared_status)
        with SEND_LOCK:
            for activity in (TASK_SEND_AT, TASK_USER_AT, TASK_PROMPT_AT):
                for pane in activity.keys() - tree.options.keys():
                    activity.pop(pane, None)
            for key in list(TASK_AUTOMATED):
                if key[0] not in tree.options:
                    TASK_AUTOMATED.pop(key, None)
        with WATCHING_LOCK:
            for pane in TASK_VIEW_AT.keys() - tree.options.keys():
                TASK_VIEW_AT.pop(pane, None)
        unreadable = task_tree_close.clear_obsolete_marks(tree, SEND_LOCK, task_user_prompt_at)

        def read_prompt(entry):
            if entry['id'] in unreadable:
                raise injected_prompts.ReceiptsUnreadable('Task prompt source unavailable this tick')
            return task_user_prompt_at(entry)

        TASK_CLOSER.observe(tree, live_task_tree, enabled=lambda: prefs_sync.load()['prefs'].get('task_auto_close') is True,
                            lock=SEND_LOCK, activity=task_activity, viewed=task_view,
                            draft=lambda entry: _web_draft(entry['id']).strip() or any(prompt_draft(entry, subprocess.run)),
                            changed=forget_sessions, user_prompt_at=read_prompt)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        TASK_CLOSER.reset()
        print(f'task close sweep failed: {exc}', file=sys.stderr)


@contextmanager
def screen_write(entry, body):
    with ask_bridge.screen_reply(entry):
        if entry.get('agent') == 'claude':
            ask_bridge.pending.check_epoch(entry['id'], body)
        yield


def _listed_models(config, *, refresh=False):
    """The model menu without the terminal, so it takes no SEND_LOCK and opens while the agent works."""
    model = effort = None
    if config['agent'] == 'claude':
        metrics = agents.claude_metrics(config.get('thread'))
        model = (metrics.get('model') or {}).get('id')
        try:
            state = claude_hooks.read_state(config['thread'])
        except (OSError, ValueError, KeyError, TypeError):
            state = None
        effort = claude_hooks.with_effort({}, metrics, state).get('effort')
    elif config['agent'] == 'codex' and config.get('transcript') and not config.get('ambiguous'):
        state = history.read(config['transcript'], codex_state, codex_consume, with_offset=True)
        model, effort = state['model'], state.get('effort')
    result = model_picker.listed_options(config, model, effort, tab_folder(config), refresh)
    if config['agent'] == 'claude':
        efforts = next((row['efforts'] for row in result['models'] if row['current']), None)
        result['ultracode'] = {'supported': False} if agy_acp.is_acp(config) or ultracode.refusal(config, efforts) else ultracode.state(config, lambda: capture(config))
    return result


def _set_ultracode(config, body):
    """Claude's receipt for /effort ultracode, or an error. Never type another /effort word: Claude saves a level as the
    default for new sessions. Only the typing holds SEND_LOCK, so other tabs can send while Tether waits for the receipt."""
    on = body['ultracode']
    if config['agent'] != 'claude' or not isinstance(on, bool):
        raise ValueError('Ultracode is on or off, for Claude only.')
    if why := agy_acp.screen_write_refused(config) if agy_acp.is_acp(config) else ultracode.refusal(config):
        raise RuntimeError(why)
    unproven = None
    with SEND_LOCK, screen_write(config, body):
        pane_transition.check(config['id'])
        if live_status(config)['state'] != 'Idle':
            raise RuntimeError('You can change this when the turn ends.')
        marked = ultracode.mark(config)
        try:
            submit_locked('/effort ultracode' if on else '/effort ultracode off', config, exact=True)  # logs its failure
        except UnconfirmedDelivery as exc:
            unproven = exc
        except DraftUnverified as exc:
            if not exc.pasted:
                raise
            unproven = exc
    message = ultracode.receipt(marked, on)
    if message is None:
        raise unproven or RuntimeError('Claude did not confirm the change. Check the terminal view.')
    return message


def _mak_request(headers):
    client = headers.get('X-Tether-Client')
    if client is not None:
        return client == 'web'
    ua = headers.get('User-Agent') or ''
    return headers.get('X-Tether-Hook') is None and bool(audit._browser(ua.lower()))


def _mak_reply(headers, text, agent):
    """Mak's own reply from the Tether UI. A slash command or a ! shell line is not a reply to the agent.
    Antigravity gets a ! message as normal text (B1894; hasShellMode in ui/src/shellCommand.ts)."""
    commands = '/' if agent == 'antigravity' else ('/', '!')
    return isinstance(text, str) and not text.strip().startswith(commands) and _mak_request(headers)


def _mak_delivery(handler):
    """True when a delivery route (/message, /broadcast, /input-draft) came from Mak's browser or phone (B1405)."""
    if not answer_gate.from_mak(handler):
        return False
    # A real served request always carries a socket and identifies a browser; in-process test mocks omit both.
    if (getattr(handler, 'connection', None) is None
            and 'User-Agent' not in handler.headers and 'X-Tether-Client' not in handler.headers):
        return True
    return _mak_request(handler.headers)


_DEFINITELY_UNSENT = (
    DraftError, ConversationChanged, ask_bridge.ScreenReplyBlocked, TrustCardOpen, pane_transition.Conflict, ValueError,
)


@contextmanager
def _agent_delivery(entry, *, extra_unsent=()):
    """Mark a non-Mak delivery so later review-link and Needs-you watchers never treat its turn as Mak's (B1405)."""
    unsent = _DEFINITELY_UNSENT + extra_unsent
    pane = entry['id']
    thread = helper_tabs._thread(entry)
    with review_links.agent_delivery(pane, worker_thread=thread or '', definitely_unsent=unsent), \
            attention.STORE.agent_delivery(pane, entry.get('thread'), definitely_unsent=unsent):
        yield


def _agent_tab_send(config, message, state=None, *, sender=None):
    """An owner agent's send to its helper (agent_tab_cli send, test-tab reuse). The stamp is stored before the
    paste, so the helper's turn cannot read as Mak's (B1405)."""
    with _agent_delivery(config):
        return review_send(config, message, state, held=True, agent_message=True, sender=sender)


def _restart_saved_review(entry, headers):
    try:
        review_links.mak_reply(entry['id'], helper_tabs.verified_thread(entry), actor=audit.actor_from_request(headers))
    except Exception as exc:  # the send is already delivered: a failed restart or report must not fail it
        try:
            print(f"Could not restart the saved review for {entry['id']}: {exc}", file=sys.stderr, flush=True)
        except Exception:
            pass


def task_answer(body, tree, *, resume_check=None, headers=None):
    pane = body.get('pane')
    entry = tree.bound(pane, body.get('thread'))
    if pane not in tree.fields:
        raise helper_tabs.Stale('That tab is no longer a helper. Open its chat to reply.')

    def send_answer(config, text, state):
        restart = ({'on_sent': partial(_restart_saved_review, config, headers)}
                   if headers is not None and _mak_reply(headers, text, config['agent']) else {})
        return send_text(config, text, state, held=True, user=True, resume_check=resume_check, **restart)

    replied = (partial(_restart_saved_review, entry, headers)
               if headers is not None and _mak_request(headers) else None)
    with screen_write(entry, body):
        result = task_tree_answer.answer(body, entry, tree.run, fresh_status, send_answer,
                                         reply_turn=notification_reply_turn, on_replied=replied)
    if body.get('text') is not None:
        task_user_delivery(entry)
    else:
        TASK_SEND_AT[pane] = time.monotonic()
    attention.STORE.clear(pane, entry['thread'])
    return result


def review_input_empty(entry):
    """B1179: True only when a strict read shows the input box empty. An unreadable screen raises."""
    return input_draft(entry, strict=True) is None


def _git_commit_message(repo, commit_hash):
    """Return the full commit message for commit_hash in repo, or '' on any error."""
    if not isinstance(repo, str) or not repo.strip() or not isinstance(commit_hash, str):
        return ''
    rev = commit_hash.strip()
    if not rev or rev.startswith('-'):
        return ''
    try:
        result = subprocess.run(
            ['git', '-C', repo, 'log', '-1', '--format=%B', rev],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except Exception:
        return ''
    return result.stdout if result.returncode == 0 else ''


def _deployed_lines():
    """Return recent DEPLOYED.md text lines for finished-with-proof checks."""
    lines = []
    for item in factory.deployed():
        if isinstance(item, str):
            lines.append(item)
        elif isinstance(item, dict) and isinstance(item.get('text'), str):
            lines.append(item['text'])
    return lines


def _approval_observer_entries(entries, sampled_status):
    """Lazily attach already-sampled status/approval/hold_epoch to loud entries with zero extra I/O."""
    has_status = isinstance(sampled_status, dict) and bool(sampled_status)
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        status = sampled_status.get(entry.get('id')) if has_status else None
        if isinstance(status, dict):
            item = dict(entry, status=status)
            if 'approval' not in item and isinstance(status.get('approval'), dict):
                item['approval'] = status['approval']
            if 'holdEpoch' in status and 'hold_epoch' not in item:
                item['hold_epoch'] = status['holdEpoch']
            yield item
        else:
            yield entry


def _respond_approval_rule(entry, choice, approval_id):
    """Answer a rule-matched permission prompt through _command_approval bound to approval_id."""
    expected = {'approval_id': approval_id}
    if isinstance(entry, dict):
        hold_epoch = entry.get('hold_epoch')
        if hold_epoch is None:
            hold_epoch = entry.get('holdEpoch')
        if hold_epoch is None and isinstance(entry.get('status'), dict):
            hold_epoch = entry['status'].get('holdEpoch')
        if hold_epoch is not None:
            expected['hold_epoch'] = hold_epoch
    token = re.sub(r'[.!]+$', '', choice.strip()).strip().casefold() if isinstance(choice, str) else ''
    if token in ('allow once', 'allow_once'):
        body = 'approve'
    elif token in ('reject', 'cancel', 'decline'):
        body = 'deny'
    else:
        body = choice
    return _command_approval(entry, body, expected)


def _observe_approval_rules(loud, sampled_status=None):
    """Run approval_rules.OBSERVER against loud entries using already-sampled statuses."""
    entries = _approval_observer_entries(loud, sampled_status) if sampled_status else loud
    return approval_rules.OBSERVER.observe(
        entries,
        respond_fn=_respond_approval_rule,
        audit_fn=audit.record,
        auto_log_fn=command_auto.append_event,
    )


def _observe_command_auto(loud, *, approved_commits=None, now=None):
    """Run command_auto.OBSERVER against reviewer-approved commits."""
    threads_by_pane = {
        entry['id']: entry.get('thread')
        for entry in (loud or ())
        if isinstance(entry, dict) and entry.get('id')
    }

    def has_open_ask(item):
        pane = item.get('pane') if isinstance(item, dict) else None
        if not pane:
            return False
        thread = item.get('thread') if item.get('thread') is not None else threads_by_pane.get(pane)
        return bool(attention.STORE.ask(pane, thread))

    commits = review_links.approved_commits() if approved_commits is None else approved_commits
    return command_auto.OBSERVER.observe_finished(
        loud,
        commits,
        git_msg_fn=_git_commit_message,
        deployed_fn=_deployed_lines,
        open_asks_fn=has_open_ask,
        now=now,
    )


def monitor_notices():
    """Keep native quota notices even when the phone page is closed."""
    start_canary_fix = partial(canary_fix.start, folder_of=tab_folder, run=subprocess.run, lock=SEND_LOCK,
                               repo=Path(__file__).resolve().parent.parent)
    while True:
        try:
            entries = current_sessions()
        except Exception as exc:
            print(f'session discovery failed: {exc!r}', file=sys.stderr)
            time.sleep(2)
            continue
        sampled_status, tests = _observe_push(entries)
        # B1164: a test tab reports only to its owner tab.
        loud = [e for e in entries if e['id'] not in tests]
        fix = partial(start_canary_fix, entries=entries)
        try:
            claude_canary.CANARY.observe(entries, lambda payload: push.send_all(payload, False), fix=fix)
        except Exception as exc:
            print(f'Claude canary observe failed: {exc!r}', file=sys.stderr)
        try:
            codex_canary.CANARY.observe(entries, lambda payload: push.send_all(payload, False), fix=fix)
        except Exception as exc:
            print(f'Codex canary observe failed: {exc!r}', file=sys.stderr)
        REVIEW_PARSERS.prune({entry['id'] for entry in entries})
        send_review = partial(review_send, receipt=True)
        review_links.observe(entries, shared_status, send_review, last_reply,
                             alert=review_alert, work_mark=review_work_mark, turn_mark=review_turn_mark,
                             review_reply=review_reply,
                             turn_source=review_turn_source, level=review_level,
                             parent=lambda entry: review_parent(entry, entries),
                             fresh=fresh_status, request_send=send_review, worker_reply=auto_grant_worker_reply,
                             turn_reply=review_worker_reply, turn_open=review_turn_open,
                             wake_open=review_wake_open,
                             read_stall_notice=review_stall_notice, sampled_status=sampled_status,
                             input_empty=review_input_empty,
                             **REVIEW_GIT_CALLBACKS)
        try:
            # B213: each commit a reviewer approved is checked once. Observe mode records the decision and merges nothing.
            auto_merge.observe(entries, review_links.approved_commits(), agent_folder, auto_merge_alert,
                               current=review_links.approved_commits, claim=review_links.claim_approval)
        except Exception as exc:  # auto-merge must never stop the monitor
            print(f'auto-merge observe failed: {exc!r}', file=sys.stderr)
        try:
            attention.STORE.observe(loud, shared_status, notification_reply_turn,
                                    lambda entry: timeline(entry['id'])['finished'], notification_version,
                                    followup_for=blocking_ask_owners())
            digest = attention.STORE.digest_due(confirm=True)
            if digest:  # It counts as sent only when a browser accepted it.
                threading.Thread(target=lambda: push.send_all(digest, False) and attention.STORE.digest_sent(),
                                 daemon=True).start()
        except Exception as exc:  # Attention mode must never stop the monitor
            print(f'attention observe failed: {exc!r}', file=sys.stderr)
        try:
            _observe_approval_rules(loud, sampled_status)
        except Exception as exc:  # Approval rules must never stop the monitor
            print(f'approval rules observe failed: {exc!r}', file=sys.stderr)
        try:
            _observe_command_auto(loud)
        except Exception as exc:  # Finished-with-proof observer must never stop the monitor
            print(f'command auto observe failed: {exc!r}', file=sys.stderr)
        try:
            AGY_SANDBOX_WATCH.observe(entries, loud_panes={e['id'] for e in loud})
        except Exception as exc:  # post-start sandbox watch must never stop the monitor
            print(f'agy sandbox watch failed: {exc!r}', file=sys.stderr)
        try:
            verification_receipts.NOT_CHECKED.observe(loud, last_reply)
        except Exception as exc:  # not-checked cache must never stop the monitor
            print(f'not-checked observe failed: {exc!r}', file=sys.stderr)
        try:
            helper_fields = (helper_tabs.listing_fields(subprocess.run, entries)
                             if any(entry.get('agent') in stall_watch.AGENTS for entry in entries) else {})
        except Exception:
            helper_fields = {}
        try:
            owned_watches = (listing_watches()
                             if any(entry.get('agent') in stall_watch.AGENTS for entry in entries) else {})
        except Exception:
            owned_watches = {}
        try:
            enriched = [dict(entry, **helper_fields.get(entry['id'], {}),
                             **({'watches': owned_watches[entry['id']]} if owned_watches.get(entry['id']) else {}))
                        for entry in entries]
            wait_exempt = _wait_exempt_panes(enriched, shared_status)
            loud_enriched = [entry for entry in enriched if entry['id'] not in tests]
            stall_watch.WATCH.observe(loud_enriched, shared_status, FACTORY_READERS, wait_exempt_panes=wait_exempt)
        except Exception as exc:  # stall watch must never stop the monitor
            print(f'stall watch observe failed: {exc!r}', file=sys.stderr)
        try:
            collision_radar.RADAR.observe(loud, tab_folder, shared_status)
        except Exception as exc:  # collision radar must never stop the monitor
            print(f'collision radar observe failed: {exc!r}', file=sys.stderr)
        try:
            latest_outcome = coordinator.FEED.latest_outcome
            deliver = partial(coordinator.deliver, lock=SEND_LOCK, fresh=fresh_sessions, fresh_status=fresh_status,
                              latest_outcome=latest_outcome, submit_locked=submit_locked,
                              reported=partial(helper_tabs.mark_reported, run=subprocess.run))
            # B1164: a test tab reports only to its owner tab.
            coordinator.FEED.observe(loud, shared_status, deliver, latest_outcome,
                                     lock=SEND_LOCK, fresh=lambda: [e for e in fresh_sessions() if e['id'] not in tests])
        except Exception as exc:  # the coordinator feed must never stop the monitor
            print(f'coordinator feed failed: {exc!r}', file=sys.stderr)
        coordinator.FEED.parser_store.save()
        REVIEW_PARSERS.save()
        try:
            tab_brief.BRIEFER.observe(entries, shared_status, lambda entry: timeline(entry['id'])['finished'],
                                      brief_messages, apply_brief_name, brief_enabled)
        except Exception as exc:  # tab briefs must never stop the monitor
            print(f'tab brief observe failed: {exc!r}', file=sys.stderr)
        try:
            WORK_WATCHER.observe()
        except Exception as exc:  # the work board must never stop the monitor
            print(f'work watcher failed: {exc!r}', file=sys.stderr)
        try:
            activity_time.STORE.observe(entries, shared_status, tab_folder)
            activity_time.STORE.maybe_publish()
        except Exception as exc:  # activity time must never stop the monitor
            print(f'activity time failed: {exc!r}', file=sys.stderr)
        try:
            work_jira.MOVER.observe()
        except Exception as exc:  # Jira on Done must never stop the monitor
            print(f'work jira failed: {exc!r}', file=sys.stderr)
        try:
            work_feeds.POLLER.observe(current_sessions, subprocess.run, SEND_LOCK)
        except Exception as exc:  # work board feeds must never stop the monitor
            print(f'work feeds failed: {exc!r}', file=sys.stderr)
        try:
            HELPER_CLOSER.observe(entries, shared_status, subprocess.run, watching, lock=SEND_LOCK, fresh=fresh_status,
                                  task_sweep=lambda: task_close_sweep(entries))
        except Exception as exc:  # closing idle helper tabs must never stop the monitor
            print(f'helper close failed: {exc!r}', file=sys.stderr)
        UPKEEP.observe(entries, tab_folder, shared_status, subprocess.run, SEND_LOCK, current_sessions)  # catches its own errors
        time.sleep(2)


def display_text(text):
    text = continuations.unwrap(text)
    def fence(value, language=''):
        delimiter = '`' * max(3, max((len(part) + 1 for part in re.findall(r'`+', value)), default=3))
        return delimiter + language + '\n' + value + '\n' + delimiter

    def shell_command(match):
        command, result = match[1].strip(), match[2].strip()
        ticks = '`' * max(1, max((len(part) + 1 for part in re.findall(r'`+', command)), default=1))
        rendered = '! ' + ticks + ' ' + command + ' ' + ticks if '\n' not in command else '!\n\n' + fence(command, 'sh')
        exit_code = re.search(r'(?m)^Exit code:\s*(-?\d+)', result)
        output_header = re.search(r'(?m)^Output:[ \t]*(?:\r?\n)?', result)
        output = result[output_header.end():].strip('\r\n') if output_header else ''
        if output:
            rendered += '\n\n' + fence(output, 'text')
        if exit_code and exit_code[1] != '0':
            rendered += '\n\nExit code: ' + exit_code[1]
        elif not output_header and not exit_code and result:
            rendered += '\n\n' + fence(result, 'text')
        return rendered

    text = re.sub(r'<user_shell_command>\s*<command>(.*?)</command>\s*<result>(.*?)</result>\s*</user_shell_command>',
                  shell_command, text, flags=re.DOTALL)
    return _QUESTION_REPLY.sub(question_answers, text)


_QUESTION_REPLY = re.compile(r'<send_user_message_question_reply>(.*?)</send_user_message_question_reply>', re.DOTALL)


def question_answers(match):
    """The answers in Codex's record of an answered question."""
    try:
        return '\n'.join(item['answer'] for item in json.loads(match[1])
                         if isinstance(item, dict) and isinstance(item.get('answer'), str))
    except (ValueError, TypeError):
        return ''


def settings():
    """The saved default conversation (optional: a fresh install has none)."""
    try:
        saved = json.loads(CONFIG.read_text())
    except (OSError, ValueError):
        saved = {}
    return {'thread': saved.get('thread'), 'transcript': saved.get('transcript')}


STATUS_CACHE = {}  # entry id -> (when, status, codex_fresh)
STATUS_LOCK = threading.Lock()
STATUS_PANE_LOCKS = {}
FIRST_FRAMES = {}  # entry id -> the hold epoch from before load_screens captured it, for a pane with no status yet


def read_screen_status(entry, *, on_screen=None, run=None):
    """Read one status. A Claude pane also gets the hold epoch from before the screen capture."""
    options = {'run': run} if run else {}
    if entry.get('agent') == 'claude':
        if ask_bridge.enabled() or ask_bridge.pending.held(entry['id']):
            with ask_bridge.status_sample(entry) as (epoch, observe):
                status = live_status(entry, on_screen=observe, **options)
            return dict(status, holdEpoch=epoch)
        return live_status(entry, **options)
    return live_status(entry, on_screen=on_screen, **options) if on_screen else live_status(entry, **options)


def cached_status(entry, *, fresh=False):
    """Share one pane read and cache the Codex banner separately from the status fields."""
    with STATUS_LOCK:
        pane_lock = STATUS_PANE_LOCKS.setdefault(entry['id'], threading.Lock())
    with pane_lock:
        when, status, codex_fresh = STATUS_CACHE.get(entry['id'], (0.0, None, False))
        # A cached Claude status is stale as soon as its hold epoch is: a write with the old epoch is refused.
        stale = (status is not None and 'holdEpoch' in status
                 and status['holdEpoch'] != ask_bridge.pending.sample_epoch(entry))
        if status is None or fresh or stale or time.monotonic() - when > 1:
            codex_fresh = False

            def observe_banner(screen):
                nonlocal codex_fresh
                codex_fresh = fresh_codex_screen(screen)

            on_screen = observe_banner if entry.get('agent') == 'codex' else None
            before = FIRST_FRAMES.pop(entry['id'], None) if status is None else status
            quiet = quiet_frames.FRAMES.run(entry['id']) if before is not None and not fresh and not stale else None
            try:
                sampled = read_screen_status(entry, on_screen=on_screen, run=quiet)
                if quiet and sampled.get('holdEpoch') != before.get('holdEpoch'):
                    sampled = read_screen_status(entry, on_screen=on_screen)  # a new epoch needs a screen read after it
                status = auto_resume.overlay(entry, sampled)
            except (OSError, ValueError, KeyError, subprocess.SubprocessError):  # a pane that just closed must not fail the whole tab list
                status = {'state': 'Unavailable', 'approval': None}
            if (status.get('attention') or {}).get('askBridge'):
                STATUS_CACHE.pop(entry['id'], None)  # Keep question payloads in the bounded bridge store only.
            else:
                STATUS_CACHE[entry['id']] = (time.monotonic(), status, codex_fresh)
            track(entry['id'], status['state'])
        return status, codex_fresh


def shared_status(entry, *, fresh=False):
    """Cached pane status for callers that only need the status fields."""
    return cached_status(entry, fresh=fresh)[0]


def fresh_status(entry):
    """shared_status without the one-second cache: for a check that must see a prompt sent a moment ago."""
    return shared_status(entry, fresh=True)


TRANSITIONS = {}  # entry id -> {'state', 'since', 'finished'}: wall-clock times, so the phone can sort and mark finished turns


ACTIVE_STATES = ('Working', 'Approval', 'Input needed')  # the turn is not over while the agent waits on you


def track(identifier, state, now=None):
    """Remember when a pane changed state, and when its last turn ended (Working, Approval or Input needed, then anything calmer)."""
    now = now or time.time()
    seen = TRANSITIONS.get(identifier)
    if not seen:
        TRANSITIONS[identifier] = {'state': state, 'since': now, 'finished': None}
    elif seen['state'] != state:
        if seen['state'] in ACTIVE_STATES and state not in ACTIVE_STATES:
            seen['finished'] = now
        seen.update(state=state, since=now)


def timeline(identifier):
    seen = TRANSITIONS.get(identifier) or {}
    return {'since': seen.get('since'), 'finished': seen.get('finished')}


SESSIONS_CACHE = [0.0, []]
SESSIONS_LOCK = threading.Condition()
SESSIONS_REFRESHING = False
SESSIONS_GENERATION = [0]  # counts tmux writes (forget_sessions); a list built across one is not cached
SESSIONS_SCANS = [0]  # counts the scans that started
SESSIONS_LATEST = [0, []]  # the number and result of the last finished scan, cached or not
SESSIONS_TTL = 1.0
# One normal cache lifetime plus a 1.3–1.6 s discovery and room for a busy server.
SESSIONS_MAX_AGE = 4.0


def pane_identity(pane):
    """The chat that runs in a tmux pane now, for signed browser grants: (agent, pid, start, thread or None while
    the chat id is not known yet), or ('gone',) when the pane has no agent. signed_access.same_chat compares them."""
    entry = next((entry for entry in current_sessions() if entry['id'] == pane), None)
    if not entry or entry.get('agent') in (None, 'shell'):
        return ('gone',)
    thread = None if entry.get('pending_conversation') else entry.get('thread')
    return (entry.get('agent'), entry.get('owner_pid'), entry.get('process_start'), thread)


# The search menu's "Start a new tab" (quick_tab.py).
QUICK_ROUTER = quick_tab.Router()
QUICK_STARTER = quick_tab.Starter()


def quick_groups():
    try:
        return groups.all_groups()
    except Exception:  # a group read error leaves only the sessions' own places
        return {}


def fresh_sessions():
    return discover(settings(), subprocess.run)


def sessions(*, allow_stale=True, refresh=False):
    """Share one discovery. Readers can use a recent list while it runs.

    refresh asks for a new scan without invalidating the list for other callers.
    A scan that started after the call is fresh for this caller, however long it took and whatever was written
    since. Without this rule every waiter ran its own scan when scans were slow (B1735).
    """
    global SESSIONS_REFRESHING
    with SESSIONS_LOCK:
        wanted = SESSIONS_SCANS[0] + 1
    while True:
        with SESSIONS_LOCK:
            if SESSIONS_LATEST[0] >= wanted:
                return SESSIONS_LATEST[1]
            at, entries = SESSIONS_CACHE
            age = time.monotonic() - at
            if not refresh and at:
                if allow_stale and SESSIONS_REFRESHING and age <= SESSIONS_MAX_AGE:
                    return entries
                if age <= SESSIONS_TTL:
                    return entries  # within the one-second freshness, even while a scan (auto_resume) runs
            if SESSIONS_REFRESHING:
                SESSIONS_LOCK.wait()
                continue
            generation = SESSIONS_GENERATION[0]
            SESSIONS_REFRESHING = True
            SESSIONS_SCANS[0] += 1
            scan = SESSIONS_SCANS[0]

        try:
            entries = fresh_sessions()
            with SESSIONS_LOCK:
                current = generation == SESSIONS_GENERATION[0]
            if current:
                # Keep registry updates in discovery order without holding up cached reads.
                if not window_size.apply(subprocess.run, entries=entries):
                    window_size.log_failure()
            with SESSIONS_LOCK:
                SESSIONS_LATEST[:] = [scan, entries]
                if generation == SESSIONS_GENERATION[0]:
                    SESSIONS_CACHE[:] = [time.monotonic(), entries]
            return entries
        finally:
            with SESSIONS_LOCK:
                SESSIONS_REFRESHING = False
                SESSIONS_LOCK.notify_all()


def current_sessions():
    """Use the one-second cache for actions that depend on current pane data."""
    return sessions(allow_stale=False)


side_question.current_entries = current_sessions


def watch_auto_resume():
    auto_resume.watch(
        # A previous list can belong to a different tmux server. Recheck before resuming a saved chat.
        entries=partial(sessions, refresh=True), folder_of=agent_folder, status_of=shared_status,
        display_dir=lambda entry: home_path(tab_folder(entry)), on_change=forget_sessions,
    )


# These press keys on Claude's screen. A direct Claude tab has no such screen, so they are refused there.
CLAUDE_SCREEN_WRITES = frozenset(f'/mobile/api/{name}' for name in (
    'dialog', 'pick', 'type', 'clear-draft'))
# Writes that add, remove or rename tmux panes or sessions. After one succeeds, the next list must come from tmux,
# so a page that refreshes right away sees the new pane (or no longer sees the closed one).
TMUX_WRITES = {captain_tab.OPEN_PATH, sleep_tabs.PATH, coordinator.PATH, quick_tab.START_PATH, quick_tab.MOVE_PATH, '/mobile/api/split', '/mobile/api/fork', '/mobile/api/delegate', '/mobile/api/agent-tab', '/mobile/api/continue', '/mobile/api/review-link', '/mobile/api/resume', '/mobile/api/restart-tab', '/mobile/api/tab-channel', '/mobile/api/shell', '/mobile/api/session',
               '/mobile/api/tmux-sessions', '/mobile/api/rename', '/mobile/api/pane-name', coordinator.ROLE_PATH, '/mobile/api/pane-icon', '/mobile/api/pane-icon/draw', tab_brief.PATH, '/mobile/api/side-shell',
               '/mobile/api/side-shell/end', '/mobile/api/start', '/mobile/api/merge', '/mobile/api/auto-resume', '/mobile/api/review-stalled', undo_api.PATH} | groups_api.WRITES | task_tree_api.WRITES


def _web_draft(pane, *, bounded=False, scope=None):
    """Closing a pane must warn about its current and recoverable drafts. Sleep reads with a bounded wait.
    scope: read only the newest draft among these chat keys ([pane, thread] or [pane, None, agent], chatDrafts.ts)."""
    prefs = prefs_sync.load(bounded=True) if bounded else prefs_sync.load()
    drafts = prefs['prefs'].get('drafts') or {}
    latest_text, latest_at = '', 0
    for key, draft in drafts.items():
        if not isinstance(draft, dict) or not isinstance(draft.get('text'), str) or not draft['text'].strip():
            continue
        if key != pane or scope is not None:
            if not key.startswith('['):
                continue
            try:
                found = json.loads(key)
            except (ValueError, RecursionError):
                continue
            if not (isinstance(found, list) and found and found[0] == pane and
                    (len(found) == 2 and isinstance(found[1], str) or
                     len(found) == 3 and found[1] is None and isinstance(found[2], str))):
                continue
            if scope is not None and found not in scope:
                continue
        at = draft.get('at')
        at = at if isinstance(at, (int, float)) else 0
        if not latest_text or at >= latest_at:
            latest_text, latest_at = draft['text'], at
    return latest_text


# After its first thread arrives, an open page moves a draft from the tab's pre-thread keys within about 25 seconds
# (hooks.ts replaces a silent stream after that time). A page opened later offers that draft only under "Recover drafts".
EARLY_DRAFT_HOLD = 60
EARLY_DRAFTS = {}  # pane -> ((thread, text), when this state was first seen)


def _chat_draft(entry):
    """The unsent text of the tab's current chat. A draft that its message box does not show must not hold back a
    watch alert: one from an earlier conversation, or one left under a pre-thread key after the thread arrived."""
    pane, thread, scope = entry['id'], helper_tabs._thread(entry), tab_tidy.draft_scope(entry)
    if not thread:
        return _web_draft(pane, bounded=True, scope=scope)
    current = [pane, thread]
    # Read the early keys first: a draft that the page moves between these two reads then shows up in one of them.
    early = _web_draft(pane, bounded=True, scope=[key for key in scope if key != current])
    now, state = time.monotonic(), (thread, early)
    seen, since = EARLY_DRAFTS.get(pane, (None, now))
    if not early:
        EARLY_DRAFTS.pop(pane, None)
    elif seen != state:
        since = now
        EARLY_DRAFTS[pane] = state, since
    if text := _web_draft(pane, bounded=True, scope=[current]):
        return text
    return early if early and now - since < EARLY_DRAFT_HOLD else ''


def undo_env():
    """What undo.py reads: the live tabs, their state and unsent text, for its checks and its warnings."""
    return undo.Env(run=subprocess.run, entries=current_sessions, status=shared_status,
                    draft=lambda entry: prompt_draft(entry, subprocess.run), web_draft=_web_draft,
                    name_window=name_in_tmux, fresh=fresh_sessions)


def forget_sessions():
    with SESSIONS_LOCK:
        SESSIONS_CACHE[0] = 0.0
        SESSIONS_GENERATION[0] += 1


def forget_tab_state(pane, *, wait=True):
    forget_sessions()
    quiet_frames.FRAMES.forget()
    with STATUS_LOCK:
        pane_lock = STATUS_PANE_LOCKS.setdefault(pane, threading.Lock())
    if not pane_lock.acquire(blocking=wait):
        return  # A fresh status read already owns this pane's short-lived cache.
    try:
        STATUS_CACHE.pop(pane, None)
    finally:
        pane_lock.release()


def signed_grant_for(entry):
    proxy = browser_cdp.PROXY
    access = proxy.signed_access if proxy else None
    identity = (entry['agent'], entry['owner_pid'], entry['process_start'], entry['thread'])
    return access is not None and access.has_grant(entry['id'], identity, nonblocking=True)


def bind_restart_offer(offer):
    """Bind the restart offer to the moved pane's current chat."""
    forget_sessions()
    entry = next((item for item in current_sessions() if item['id'] == offer['pane']), None)
    offer['thread'] = entry.get('thread') if entry and not entry.get('pending_conversation') else None


def add_restart_target(moved):
    if offer := moved.get('restart'):
        offer['pane'] = moved['pane']
        bind_restart_offer(offer)


def listing_watches():
    """pane -> the watches it owns on this tmux server that are on: what the tab waits on besides its tabs (B1244)."""
    try:
        tmux = watch_tmux_id()
        if tmux is None:
            return {}
        owned = {}
        for watch in watches.Store().list():  # one read of the store per listing
            # A parked watch's tab is closed: its pane ID may belong to a new tab now.
            if watch.get('tmux') == tmux and watch.get('enabled') and watch.get('state') != 'parked':
                owned.setdefault(watch['pane'], []).append(
                    {key: watch.get(key) for key in ('id', 'name', 'state', 'last_event_at')})
        return owned
    except Exception:  # a watch store read error must not hide the session list
        return {}


_BROKEN_OUTCOMES_CACHE = {'sig': None, 'items': []}


def _broken_outcomes():
    """Cached broken standing outcomes, re-read only when outcomes.json changes."""
    global _BROKEN_OUTCOMES_CACHE
    store = outcomes.Store()
    try:
        info = store.path.stat()
        sig = (info.st_ino, info.st_size, info.st_mtime_ns)
    except OSError:
        _BROKEN_OUTCOMES_CACHE = {'sig': None, 'items': []}
        return []
    cached = _BROKEN_OUTCOMES_CACHE
    if cached['sig'] == sig:
        return list(cached['items'])
    try:
        items = [
            {
                'id': row['id'],
                'project': row.get('project', ''),
                'scope': row.get('scope', 'project'),
                'title': row.get('title', ''),
                'summary': row.get('summary', '') or row.get('goal', ''),
                'updated_at': row.get('updated_at', 0),
                'watch_id': row.get('watch_id'),
                'cwd': row.get('cwd', ''),
            }
            for row in store.list()
            if row.get('status') == 'broken'
        ]
    except Exception:  # an unreadable outcomes store must not hide the session list or poison cache
        return []
    _BROKEN_OUTCOMES_CACHE = {'sig': sig, 'items': items}
    return list(items)


def _wait_exempt_panes(entries, status_fn):
    """Panes legitimately waiting on a live Working child helper or linked reviewer."""
    working = set()
    for entry in entries:
        try:
            if not entry.get('sleeping') and (status_fn(entry) or {}).get('state') == 'Working':
                working.add(entry['id'])
        except Exception:
            continue
    exempt = set()
    for entry in entries:
        if entry['id'] in working:
            for key in ('owner', 'parent'):
                parent = entry.get(key)
                if isinstance(parent, str) and parent:
                    exempt.add(parent)
    try:
        for pane, reviewers in review_links.reviewed_by().items():
            if any(rev in working for rev in reviewers):
                exempt.add(pane)
    except Exception:
        pass
    return exempt


def _groups_of_lookup():
    try:
        found, _ = groups.list_layouts()
    except Exception:
        return lambda _entry: ''
    names = {}
    for session_id, group_list in found.items():
        for group in group_list or ():
            if isinstance(group, dict) and group.get('id') and group.get('name'):
                names[(session_id, group['id'])] = group['name']
    return lambda entry: names.get((entry.get('tmux_session'), entry.get('group')), '')


def build_listing():
    entries = sessions()
    # Each of these waits for one tmux command and needs no row, so they run while the rows are read (B1924).
    panes_read = LISTING_POOL.submit(helper_tabs.read_panes, subprocess.run)
    watches_read = LISTING_POOL.submit(listing_watches)
    groups_read = LISTING_POOL.submit(groups.list_layouts)
    rows = session_rows(entries)
    links = paused = held = stalls = {}
    try:
        links, paused, held = review_links.reviewed_by(), review_links.paused(), review_links.held()
        stalls = review_links.stalled({entry['id']: helper_tabs._thread(entry) for entry in entries})
    except Exception:  # a review-store read error must not hide the session list
        pass
    try:
        grants = review_links.grantable({entry['id']: helper_tabs._thread(entry) for entry in entries})
    except Exception:  # a review-store read error must not hide the session list
        grants = {}
    try:
        escalations = review_links.escalated(entries)
    except Exception:  # a review-store read error must not hide the session list
        escalations = set()
    try:
        options = panes_read.result()
        helper_fields = helper_tabs.listing_fields(subprocess.run, entries, options=options)
    except Exception:  # a helper record read error must not hide the session list
        options, helper_fields = {}, {}
    owned_watches = watches_read.result()
    by_id = {entry['id']: entry for entry in entries}
    row_threads = {entry['id']: helper_tabs._thread(entry) for entry in entries}
    try:
        review_summaries = verification_receipts.review_summary_for_listing(
            entries, threads=row_threads)
    except Exception:  # review summary must not hide the session list
        review_summaries = {}
    for row in rows:
        if owned_watches.get(row['id']):
            row['watches'] = owned_watches[row['id']]
        if links.get(row['id']):
            row['reviewers'] = links[row['id']]
        if row['id'] in review_summaries:
            row['review_summary'] = review_summaries[row['id']]
        if (not_checked := verification_receipts.NOT_CHECKED.for_pane(row['id'], row_threads.get(row['id']))):
            row['not_checked'] = not_checked
        row['reviewers_paused'] = paused.get(row['id'], [])
        row['reviewers_held'] = held.get(row['id'], [])
        if row['id'] in stalls:
            row['review_stalls'] = stalls[row['id']]
        if row['id'] in grants:
            row['review_grant'] = grants[row['id']]
        row.update(helper_fields.get(row['id'], {}))
        if row['id'] in escalations:
            row['escalated'] = True
        if 'task' in row and (digest := task_tree_answer.prompt_digest(by_id[row['id']], row,
                                                                       reply_turn=notification_reply_turn)):
            row['answer_digest'] = digest
    task_tree.annotate_done(rows, by_id, options, task_user_prompt_at, each=SESSION_ROW_POOL.map)
    listing = {'sessions': rows, 'default_thread': settings()['thread']}
    try:
        found_groups, unstacked_at = groups_read.result()
    except Exception:  # a group read error must not hide the session list
        found_groups, unstacked_at = {}, {}
    if found_groups:
        listing['groups'] = found_groups
    if unstacked_at:
        listing['unstacked_at'] = unstacked_at
    resume_notice = auto_resume.notice()
    if resume_notice['failed']:
        listing['auto_resume'] = resume_notice
    live_ids = {entry['id'] for entry in entries}
    active_collisions = collision_radar.RADAR.public(live_ids)['collisions']
    if active_collisions:
        listing['collisions'] = active_collisions
    broken = _broken_outcomes()
    if broken:
        listing['broken_outcomes'] = broken
    return listing


LISTING_CACHE = {'at': 0.0, 'generation': None, 'body': b'', 'tag': ''}
LISTING_WAIT = 3.0
LISTING_SLOW = 2.0  # a longer build is logged
LISTING_FIRST_WAIT = 9.0  # no earlier list to serve: answer before the phone's 10 s fetch timeout
LISTING_STALE_LIMIT = 60.0
LISTING_BUILD = {'future': None, 'generation': None}  # guarded by SESSIONS_LOCK


def _rebuild_listing(generation, future):
    started = time.perf_counter()
    try:
        body = json.dumps(build_listing()).encode()
        if (took := time.perf_counter() - started) > LISTING_SLOW:
            print('Slow session list build: %.1f s (B854).' % took, flush=True)
        tag = 'W/"%s"' % hashlib.sha256(body).hexdigest()[:20]
        with SESSIONS_LOCK:
            if SESSIONS_GENERATION[0] == generation:
                LISTING_CACHE.update(at=time.monotonic(), generation=generation, body=body, tag=tag)
    except BaseException as exc:
        future.set_exception(exc)
    else:
        future.set_result((body, tag))


class ListingLate(Exception):
    """No new session list within LISTING_FIRST_WAIT and no earlier list to serve (B854)."""


def _late(earlier):
    if earlier is None:
        raise ListingLate()
    return earlier


def sessions_listing():
    """Wait at most 3 s with a usable earlier list so slow panes or tmux writes don't hit the phone's 10 s timeout (B854).
    Without one, wait at most LISTING_FIRST_WAIT, then raise ListingLate."""
    started = time.perf_counter()
    earlier, deadline = None, started + LISTING_FIRST_WAIT
    while True:
        with SESSIONS_LOCK:
            generation = SESSIONS_GENERATION[0]
            future = LISTING_BUILD['future']
            running = future is not None and not future.done()
            if LISTING_CACHE.get('body'):
                cached = LISTING_CACHE['body'], LISTING_CACHE['tag']
                age = time.monotonic() - LISTING_CACHE['at']
                if LISTING_CACHE['generation'] == generation:
                    if age <= SESSIONS_TTL or (running and age <= SESSIONS_MAX_AGE):
                        return cached
                if earlier is None and age <= LISTING_STALE_LIMIT:
                    earlier = cached
                    deadline = min(deadline, started + LISTING_WAIT)
            if not running:
                future = Future()
                threading.Thread(target=_rebuild_listing, args=(generation, future),
                                 name='sessions-listing', daemon=True).start()
                LISTING_BUILD.update(future=future, generation=generation)
            build_generation = LISTING_BUILD['generation']

        timeout = max(0.0, deadline - time.perf_counter())
        if build_generation != generation:
            # A post-write reader needs a new build, even if the obsolete build fails. Not after its deadline.
            if not wait((future,), timeout=timeout).done or time.perf_counter() >= deadline:
                return _late(earlier)
            continue
        try:
            return future.result(timeout=timeout)
        except FutureTimeout:
            if future.done():
                return future.result()  # The build can itself raise TimeoutError.
            return _late(earlier)


def first_listing():
    """Start the first list while the rest of the startup runs, so the first page does not wait for all of it (B1938)."""
    try:
        sessions_listing()
    except Exception as exc:  # the next request builds it again
        print(f'The first session list failed: {exc!r}', file=sys.stderr, flush=True)


def etag_matches(header, tag):
    """If-None-Match against one weak tag (weak comparison, RFC 9110 13.1.2)."""
    if not header or not tag:
        return False
    plain = tag.removeprefix('W/')
    return any(part.strip() == '*' or part.strip().removeprefix('W/') == plain for part in header.split(','))


SESSION_ROW_POOL = ThreadPoolExecutor(max_workers=6, thread_name_prefix='session-row')
LISTING_POOL = ThreadPoolExecutor(max_workers=3, thread_name_prefix='listing')


def session_context_percent(entry):
    """Current context for a bound conversation, without a chat snapshot or a quota lookup."""
    thread = entry.get('thread')
    if not thread or entry.get('pending_conversation') or entry.get('ambiguous'):
        return None
    agent = entry.get('agent')
    if agent == 'codex':
        if entry.get('codex_binding') not in agents.BOUND:
            return None
        _, info = codex_rollout_state(entry.get('transcript'))
        return codex_context(info)['percent'] if info else None
    if agent == 'claude':
        report = agents.claude_report(thread)
    elif agent == 'antigravity':
        report = antigravity.current_report(entry)
    else:
        return None
    context = report.get('context_window')
    percent = context.get('used_percentage') if isinstance(context, dict) else None
    return min(100, percent) if type(percent) in (int, float) and 0 <= percent < math.inf else None


def session_row(entry):
    """One pane in the session list. `needs` is a one-line summary when the pane waits on the user (the desktop "Needs you" list)."""
    asleep = entry.get('sleeping')
    if asleep:
        status, context = {'state': 'Sleeping', 'approval': None}, None
    else:
        status, codex_fresh = cached_status(entry)
        context = None if codex_fresh else session_context_percent(entry)
    thread = sleep_state.identity(entry)[1]
    agy_mode = antigravity.active_mode(entry) if entry.get('agent') == 'antigravity' else None
    agy_launch_notice = (antigravity_provider.launch_notice_visible(
                             entry.get('agy_launch_notice'), agy_mode,
                             is_acp=entry.get('agent_channel') == agy_acp.CHANNEL)
                         if entry.get('agent') == 'antigravity' else None)
    stall = None if asleep else stall_watch.WATCH.for_pane(entry['id'])
    collision = None if asleep else collision_radar.RADAR.for_pane(entry['id'])
    return dict({key: entry.get(key) for key in ('id', 'tmux_session', 'label', 'agent', 'thread', 'writable', 'pane_name', 'tmux_pane_name', 'pane_icon', 'agent_name', 'codex_profile', 'worktree', 'group', 'role')},
                **agy_acp.row_fields(entry),
                **({'agy_mode': agy_mode} if agy_mode else {}),
                **({'agy_launch_notice': agy_launch_notice} if agy_launch_notice else {}),
                **({'agy_credential': entry['agy_credential']} if entry.get('agent') == 'antigravity' and entry.get('agy_credential') else {}),
                **({'coordinator': entry['coordinator']} if entry.get('coordinator') in coordinator.MODES else {}),
                **({'captain': entry['captain']} if entry.get('captain') else {}),
                **({'sleeping': sleep_state.public(entry)} if asleep else {}),
                **({'keep_awake': True} if entry.get('keep_awake') else {}),
                **({'stall': stall} if stall else {}),
                **({'collision': collision} if collision else {}),
                dir=home_path(tab_folder(entry)), **status, **timeline(entry['id']), needs=None if entry.get('canary') else needs.summary(status), context_percent=context,
                ask=None if asleep else attention.STORE.ask(entry['id'], thread),
                brief=tab_brief.public(tab_brief.STORE.get(thread)) if thread else None)


def brief_messages(entry):
    """The chat for a tab brief, from the transcript only (no screen capture): user prompts and text replies."""
    entry = sleep_state.read_entry(entry)
    if entry.get('agent') == 'claude':
        messages = claude_snapshot(entry, display_text)['messages']
    else:
        path = Path(entry.get('transcript') or '')
        messages = history.read(path, codex_state, codex_consume, with_offset=True)['messages'] if path.is_file() else []
    return injected_prompts.mark(entry, messages)


def _whole_chat(entry):
    """A Claude chat's first and latest messages. A long chat keeps its first ones packed (history.keep_tail)."""
    data = claude_snapshot(entry, display_text)
    first = history.unpack(data['archive'][0]) if data.get('archive') else []
    return injected_prompts.mark(entry, [*first, *data['messages']])


def brief_enabled():
    """Settings › Models & helpers › Main AI model = Local only keeps every chat on the server."""
    return prefs_sync.load()['prefs'].get('mainModel') != 'none'


def apply_brief_name(entry, name):
    """Name a tab with its AI name only when nobody named it: no agent name, and no Tether name other than the
    placeholder Tether gave it from the first prompt (@chat_name_auto). Checks the conversation again first."""
    pane = entry['id']
    entries = current_sessions()  # before SEND_LOCK: a scan of every tab can take seconds
    with SEND_LOCK:
        live = next((item for item in reread_tabs(entries, [pane]) if item['id'] == pane), None)
        if not live or live.get('thread') != entry.get('thread') or live.get('agent_name'):
            return False
        result = subprocess.run([paths.TMUX, 'display-message', '-p', '-t', pane,
                                 '#{@chat_name}\t#{@chat_name_auto}\t#{@chat_name_by}'], capture_output=True, text=True, timeout=5)
        if result.returncode:
            return False
        current, placeholder, by = (result.stdout.rstrip('\n').split('\t') + ['', ''])[:3]
        if by in ('user', 'cleared') or (current and current != placeholder):  # named or cleared by the person
            return False
        result = subprocess.run([paths.TMUX, 'set-option', '-p', '-t', pane, '@chat_name', name, ';',
                                 'set-option', '-p', '-t', pane, '@chat_name_at', str(int(time.time() * 1000)), ';',
                                 'set-option', '-p', '-t', pane, '@chat_name_auto', name], capture_output=True, timeout=5)
        if result.returncode:
            return False
        name_in_tmux(pane, name)
        forget_sessions()
        return True


def load_screens(entries):
    """Read the screens of quiet panes together before their rows are built (B1938). A pane with no status yet gets the
    hold epoch from before that capture, so cached_status can tell that a hold began after the screen was read."""
    entries = [entry for entry in entries if entry.get('owner_pid') and entry.get('writable')
               and entry.get('agent_channel') != agy_acp.CHANNEL]
    bridge, before = ask_bridge.enabled(), {}
    for entry in entries:
        if entry['id'] not in STATUS_CACHE:
            held = entry['agent'] == 'claude' and (bridge or ask_bridge.pending.held(entry['id']))
            before[entry['id']] = {'holdEpoch': ask_bridge.pending.sample_epoch(entry)} if held else {}
    captured = quiet_frames.FRAMES.load([entry['id'] for entry in entries], SESSION_ROW_POOL.map)
    FIRST_FRAMES.update({pane: before[pane] for pane in captured if pane in before})


def session_rows(entries):
    """Build session rows concurrently, preserving discovery order."""
    try:
        load_screens(entries)
    except Exception:  # each row then reads its own screen
        logging.getLogger(__name__).exception('Could not read the screens together.')
    return list(SESSION_ROW_POOL.map(session_row, entries))


def files_sessions():
    """Live panes and their folders, for the Files explorer's Places."""
    return [{'session': entry['id'], 'name': entry.get('pane_name') or entry.get('label') or entry.get('tmux_session'),
             'agent': entry.get('agent'), 'cwd': tab_folder(entry)} for entry in sessions()]


# Shown in a pane's top border when its window holds several panes. Claude writes "✳ topic" over the pane title,
# so the border reads Tether's own name first.
BORDER_FORMAT = ' #{?@chat_name,#{@chat_name},#{pane_title}} '


def name_in_tmux(pane, name):
    """Show a pane's Tether name in tmux too: a window with only this pane takes the name (and stops renaming itself);
    a window with several panes shows each pane's name in its border. An empty name gives the window back to tmux."""
    try:
        result = subprocess.run([paths.TMUX, 'display-message', '-p', '-t', pane, '#{window_panes}'], capture_output=True, text=True, timeout=5)
        count = int(result.stdout.strip())
    except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
        return
    if count == 1:
        command = (['rename-window', '-t', pane, name, ';', 'set-option', '-w', '-t', pane, 'automatic-rename', 'off'] if name
                   else ['set-option', '-w', '-t', pane, '-u', 'automatic-rename'])
    elif name:
        command = ['set-option', '-w', '-t', pane, 'pane-border-status', 'top', ';', 'set-option', '-w', '-t', pane, 'pane-border-format', BORDER_FORMAT]
    else:
        return
    subprocess.run([paths.TMUX, *command], capture_output=True, timeout=5)


def name_together(pane, name, from_session, keep_session=False, *, entries=None):
    """Keep one name per pane: the agent gets `/rename NAME`, and in a tmux session with only this pane the session
    and the pane share the name too unless keep_session is set. from_session: the user renamed the session
    (else the pane). Returns a note or ''."""
    entries = current_sessions() if entries is None else entries
    entry = next((e for e in entries if e['id'] == pane), None)
    if not entry or not name:
        return ''
    alone = sum(e.get('tmux_session') == entry.get('tmux_session') for e in entries) == 1
    if alone and from_session:
        subprocess.run([paths.TMUX, 'set-option', '-p', '-t', pane, '@chat_name', name, ';', 'set-option', '-p', '-t', pane,
                        '@chat_name_at', str(int(time.time() * 1000))], capture_output=True, timeout=5)
    elif alone and not keep_session and valid_name(name) and name != entry.get('label'):
        subprocess.run([paths.TMUX, 'rename-session', '-t', pane, name], capture_output=True, timeout=5)  # a taken name keeps the old one
    if from_session and not alone:
        return ''
    return rename_agent(entry, name)


@contextmanager
def name_write(entries, pane, body):
    entry = next((entry for entry in entries if entry['id'] == pane), None)
    if entry is None:
        yield
        return
    with screen_write(entry, body):
        if entry.get('agent') == 'claude' and ask_bridge.enabled() and body.get('thread') != entry.get('thread'):
            raise ask_bridge.HoldEpochChanged()
        yield


def resume_in_new_window(after, cwd, name, command, *, thread, owned):
    pane = new_window_after(after, subprocess.run, cwd=cwd)
    subprocess.run([paths.TMUX, 'set-option', '-p', '-t', pane, '@chat_name', name, ';',
                    'set-option', '-p', '-t', pane, '@chat_name_at', str(int(time.time() * 1000)), ';',
                    'set-option', '-p', '-t', pane, '@chat_name_auto', name],  # the chat's first prompt
                   check=True, capture_output=True, timeout=5)
    sleep_state.send_resume(subprocess.run, pane, thread, command, owned=owned)
    return pane


PANEL_WRITE = ContextVar('panel_write', default=None)
# The current pane list that a bound pane_write read under SEND_LOCK. The route's next choose() uses it once.
LOCKED_ENTRIES = ContextVar('locked_entries', default=None)


def choose(identifier=None, *, allow_stale=True, refresh=False, entries=None):
    panel = PANEL_WRITE.get()
    if entries is not None:
        pass  # The caller read the panes under its own lock.
    elif not refresh and (entries := LOCKED_ENTRIES.get()) is not None:
        LOCKED_ENTRIES.set(None)  # A later lookup in the same write sees the handler's own changes.
    elif refresh:
        entries = sessions(allow_stale=False, refresh=True)
    else:
        entries = sessions() if allow_stale and panel is None else current_sessions()
    if identifier is None:
        if not entries:
            raise ValueError('No tmux sessions found. Start one (tmux new -s work) and run an agent in it.')
        thread = settings()['thread']
        return next((entry for entry in entries if thread and sleep_state.identity(entry)[1] == thread), entries[0])
    entry = next((entry for entry in entries if entry['id'] == identifier), None)
    if not entry:
        raise ValueError('That session has ended. Select another tab.')
    if panel is not None:
        stack, body = panel
        stack.enter_context(screen_write(entry, body))
    return entry


def send_target(pane, thread, *, cached=True):
    """The pane a message goes to. A list under one second old answers at once. An older one does not wait for a
    scan of every tab, which took 5 to 12 seconds with 140 tabs open (B1735): only this pane is read, with a
    fresh process table. Every other case takes the full scan: a new, sleeping or shell pane, a changed
    conversation, and a Codex conversation that the pane does not prove itself, because another pane can rule
    out a Codex guess. cached=False: read the pane even when the list is that new."""
    with SESSIONS_LOCK:
        at, recent = SESSIONS_CACHE
        fresh = bool(at) and time.monotonic() - at <= SESSIONS_TTL
        rows = recent if fresh else SESSIONS_LATEST[1]
    listed = next((row for row in rows if row['id'] == pane), None)
    if (listed is not None and PANEL_WRITE.get() is None and not listed.get('sleeping')
            and listed.get('agent') in ('claude', 'codex', 'antigravity')):
        if cached and fresh and listed.get('thread') == thread:
            return listed
        try:
            found = next(iter(discover(settings(), subprocess.run, repair_zoom=False, pane_id=pane)), None)
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError, sqlite3.Error):
            found = None  # The full scan below gives the answer, or the reason.
        if (found is not None and not found.get('sleeping') and found.get('thread') == thread
                and all(found.get(key) == listed.get(key) for key in ('agent', 'pane_start'))
                and (found['agent'] != 'codex' or listed.get('thread') == thread
                     and found.get('codex_binding') in ('open', 'title') and not found.get('codex_unresolved'))):
            # Only a scan of every tab can tell that two panes share a label. The read has the newest names itself.
            return dict(found, label=listed['label']) if 'label' in listed else found
    config = choose(pane, allow_stale=False, refresh=not cached)
    if cached and config['agent'] in ('claude', 'codex') and thread != config.get('thread'):
        config = choose(pane, allow_stale=False, refresh=True)  # The list can predate a conversation change.
    return config


def _pane_gone(pane):
    """True only when tmux answers that it has no such pane."""
    shown = subprocess.run([paths.TMUX, 'display-message', '-p', '-t', pane, '#{pane_id}'],
                           capture_output=True, text=True, timeout=5)
    return shown.returncode == 0 and shown.stdout.strip() == ''


def reread_tabs(entries, panes):
    """A pane list read before SEND_LOCK, with the named panes read again under it, however new the list is. A scan of
    every tab under the lock holds up every chat send (B1796). A named pane that is gone leaves the list, and one that
    opened after the list was read joins it."""
    rows = {entry['id']: entry for entry in entries}
    # Only a lookup: it must not lock a pane's screen, or use up the list that the route's next choose() takes.
    panel, locked = PANEL_WRITE.set(None), LOCKED_ENTRIES.set(None)
    try:
        for pane in dict.fromkeys(panes):
            if not isinstance(pane, str) or not re.fullmatch(r'%[0-9]+', pane):
                continue
            if pane not in rows and _pane_gone(pane):
                continue  # an ended tab: a scan of every tab would only say the same
            try:
                rows[pane] = send_target(pane, rows.get(pane, {}).get('thread'), cached=False)
            except ValueError:
                rows.pop(pane, None)
    finally:
        LOCKED_ENTRIES.reset(locked)
        PANEL_WRITE.reset(panel)
    return list(rows.values())


AGY_ESCAPE_OLD_PAGE = 'This page is out of date, so Tether did not send Escape. Reload the page, then try again.'
SEND_CONVERSATION_CHANGED = 'This session changed conversations. Reload its tab before sending.'


AGY_STARTING = 20  # seconds in which a new agy process can still change its modes by itself


def _read_agy_mode(config):
    import terminal_input
    styled = capture(config, styled=True)
    terminal_input.refuse_agy_question_screen(config, terminal_input.ANSI_SGR.sub('', styled))
    return footer.antigravity_mode_screen(styled)


def _wait_new_agy_modes(config):
    try:
        if time.time() - procinfo.start_ms(config['process_start']) / 1000 < AGY_STARTING:
            footer.wait_antigravity_modes(lambda: _read_agy_mode(config))
    except (KeyError, TypeError, ValueError, OSError, RuntimeError, subprocess.SubprocessError):
        pass  # The switch reads the same screen again and gives the reason.


def _check_tab_write(entry, thread, *, bind=True):
    pane_transition.check(entry['id'])
    if entry.get('sleeping'):
        if bind:
            sleep_state.check_thread(entry, thread)
        raise pane_transition.Conflict(sleep_tabs.ASLEEP)


def _merge_panes(source):
    """The panes that a merge moves: one pane, or every pane of a session. A bad or gone source has none: the merge
    itself gives the reason."""
    if not isinstance(source, str) or not re.fullmatch(r'[%$][0-9]+', source):
        return []
    if source.startswith('%'):
        return [source]
    return subprocess.run([paths.TMUX, 'list-panes', '-s', '-t', source + ':', '-F', '#{pane_id}'],
                          capture_output=True, text=True, timeout=5).stdout.split()


def _live_write_target(config):
    """The pane with its current hold epoch, for write_auth's identity check. The pane list does not carry one."""
    if config.get('agent') != 'claude':
        return config
    return dict(config, holdEpoch=ask_bridge.pending.sample_epoch(config))


def _bound_panes(body):
    named = (body.get(field) for field in ('pane', 'session'))
    return [pane for pane in named if isinstance(pane, str) and re.fullmatch(r'%[0-9]+', pane)]


def _list_before_lock(body, bind):
    """The pane list for a bound write, read before it takes SEND_LOCK. None when the write names no pane."""
    return current_sessions() if bind and isinstance(body, dict) and _bound_panes(body) else None


def _check_pane_write(body, *, bind=False, entries=None):
    """Check a named pane under SEND_LOCK when the handler writes it. With bind, return the current pane list
    that the check read, or None. entries: a list read before the lock; the bound panes are read again."""
    if entries is not None:
        try:
            entries = reread_tabs(entries, _bound_panes(body))
        except (OSError, subprocess.SubprocessError) as exc:
            # The write has not started, so the reply must not warn about a delivery.
            raise RuntimeError('Tether could not check this tab, so it changed nothing. Try again.') from exc
    for field in ('pane', 'session', 'source', 'target', 'worker', 'reviewer'):
        pane = body.get(field)
        if isinstance(pane, str) and re.fullmatch(r'%[0-9]+', pane):
            pane_transition.check(pane)
            if bind and field in ('pane', 'session'):
                if entries is None:
                    entries = current_sessions()  # A stale list can miss a pane that just went to sleep.
                entry = next((row for row in entries if row['id'] == pane), None)
                if entry is not None:
                    _check_tab_write(entry, body.get('thread'))
    return entries


@contextmanager
def pane_write(body=None, *, bind=False):
    """Acquire SEND_LOCK and check pane transitions before writing to tmux."""
    listed = _list_before_lock(body, bind)
    with SEND_LOCK:
        token = LOCKED_ENTRIES.set(_check_pane_write(body, bind=bind, entries=listed) if isinstance(body, dict) else None)
        try:
            yield
        finally:
            LOCKED_ENTRIES.reset(token)


# The Factory view reads each agent tab's latest tool calls with the agent's own transcript parser (factory.py).
FACTORY_READERS = {
    'claude': (lambda: {'messages': []},
               lambda state, index, record: claude_consume(state['messages'], index, record, display_text, state=state)),
    'codex': (lambda: codex_state(), lambda state, index, record: codex_consume(state, index, record)),
    'antigravity': (antigravity.factory_state, antigravity.factory_consume),
}


def codex_state():
    return {'messages': [], 'dropped': 0, 'busy': False, 'busy_since': None,
            'usage': None, 'model': '', 'effort': '', 'tier': '', 'credits': None}


def codex_context(info):
    last = info.get('last_token_usage')
    tokens = last.get('total_tokens') if isinstance(last, dict) else None
    limit = info.get('model_context_window')
    percent = min(tokens, limit) / limit * 100 if type(tokens) is int and tokens >= 0 and type(limit) is int and limit > 0 else None
    return {'percent': percent, 'tokens': tokens, 'limit': limit, 'total_token_usage': info.get('total_token_usage')}


def transcript_time(stamp, *, require_timezone=False):
    """Epoch seconds for an ISO transcript timestamp, or None when it does not parse."""
    if not isinstance(stamp, str):
        return None
    try:
        when = datetime.fromisoformat(stamp[:-1] + '+00:00' if stamp.endswith('Z') else stamp)
        if require_timezone and when.tzinfo is None:
            return None
        return when.timestamp()
    except ValueError:
        return None


def codex_consume(state, index, entry, *, offset=None):
    """Fold one rollout record into the chat messages, busy flag and latest usage figures."""
    messages = state['messages']
    payload = entry.get('payload', {})
    kind = payload.get('type')
    if entry.get('type') == 'turn_context' and payload.get('model'):
        state['model'] = str(payload['model'])
        state['effort'] = payload.get('effort') or payload.get('reasoning_effort') or ''
    if entry.get('type') == 'event_msg' and kind == 'thread_settings_applied':
        # Settings commands write this at once, before the next turn_context.
        settings = payload.get('thread_settings')
        if not isinstance(settings, dict):
            return
        stamp = entry.get('timestamp')
        when = transcript_time(stamp)
        last_index, last_when = state.get('settings_at', (None, None))
        adjacent = last_index == index - 1 and when is not None and last_when is not None and abs(when - last_when) <= 2
        state['settings_at'] = (index, when)

        changes = {}
        model, effort = settings.get('model'), settings.get('reasoning_effort')
        if isinstance(model, str) and model:
            effort = effort if isinstance(effort, str) else ''
            if state['model'] and (model, effort) != (state['model'], state['effort']):
                changes['model'] = f'Model changed to {model}{" " + effort if effort else ""}.'
            state['model'], state['effort'] = model, effort

        service_tier = settings.get('service_tier')
        tier = 'fast' if service_tier in ('priority', 'fast') else 'ultrafast' if service_tier == 'ultrafast' else ''
        if last_index is not None and tier != state['tier']:
            changes['tier'] = {'fast': 'Fast mode on.', 'ultrafast': 'Ultrafast mode on.', '': 'Fast mode off.'}[tier]
        state['tier'] = tier

        # One choice can write adjacent records. Coalesce each kind of notice independently.
        notices = state.get('settings_notices', {}) if adjacent else {}
        for field, message in changes.items():
            for offset in range(1, min(len(messages), len(notices)) + 1):
                if messages[-offset]['id'] == notices.get(field):
                    del messages[-offset]
                    break
            notice = activity.notice(index if field == 'model' else f'{index}.tier', stamp, message)
            messages.append(notice)
            notices[field] = notice['id']
        state['settings_notices'] = notices
        return
    if entry.get('type') == 'event_msg':
        turn_id = payload.get('turn_id')
        if kind in ('error', 'warning'):
            text = error_message(payload)
            if text:
                messages.append({'id': str(index), 'role': 'assistant', 'kind': 'notice',
                                 'text': text, 'time': entry.get('timestamp')})
        if kind == 'token_count':
            info = payload.get('info')
            rates = account_rates(payload.get('rate_limits')) or {}
            windows = [{'label': f"{value['window_minutes'] / 60:g}h", 'percent': value.get('used_percent'),
                        'resets_at': value.get('resets_at')}
                       for key in ('primary', 'secondary') if isinstance((value := rates.get(key)), dict)
                       and isinstance(value.get('window_minutes'), (int, float)) and value.get('used_percent') is not None]
            previous = state['usage'] or ({}, [], None)
            context = codex_context(info) if isinstance(info, dict) and info else previous[0]
            # The stamp dates the allowance windows, so a record without account figures keeps the old one.
            state['usage'] = (context, windows if rates else previous[1], entry.get('timestamp') if rates else previous[2])
            if rates:
                state['credits'] = rates.get('credits')
        if kind == 'task_started':
            state['busy'] = True
            state['busy_since'] = transcript_time(entry.get('timestamp'))
            state['turn_id'] = turn_id
            state['turn_since'] = state['busy_since']
            state['turn_start'] = index
        elif kind in ('task_complete', 'turn_aborted'):
            # Each rollout holds one thread's turns, one at a time: a guardian review or a sub-agent has its own file.
            # So the end record closes the open turn of this file when the IDs match. root_turn_id does not tell a
            # user turn from a sub-turn: a sub-agent's user turns carry the root agent's turn there.
            # An end record for another turn leaves the open turn and its start as they are.
            started_id = state.get('turn_id')
            if not (started_id and turn_id and started_id != turn_id):
                if kind == 'task_complete':
                    duration = payload.get('duration_ms')
                    if (type(duration) is not int or duration < 0) and turn_id and turn_id == started_id:
                        started, ended = state.get('turn_since'), transcript_time(entry.get('timestamp'))
                        if started is not None and ended is not None and ended >= started:
                            duration = round((ended - started) * 1000)
                    activity.mark_worked(messages, duration, state.get('turn_start', 0),
                                         turn_error=payload.get('error') is not None)
                    # A direct tab gets no separate error event, so a failed turn's reason is only in this record.
                    failed = payload.get('error')
                    text = clean_error(failed['message']) if isinstance(failed, dict) and isinstance(failed.get('message'), str) else ''
                    last = messages[-1] if messages else {}
                    if text and not (last.get('kind') == 'notice' and last.get('text') == text):
                        messages.append(activity.notice(index, entry.get('timestamp'), text))
                state.pop('turn_id', None)
                state.pop('turn_since', None)
                state['turn_start'] = index + 1
            state['busy'] = False
            state['busy_since'] = None
    if entry.get('type') == 'compacted' or (entry.get('type') == 'response_item' and kind == 'compaction'):
        messages.append(activity.notice(index, entry.get('timestamp'), 'Context compacted.'))
        return
    if entry.get('type') == 'event_msg' and kind == 'turn_aborted':
        messages.append(activity.notice(index, entry.get('timestamp'), 'Turn ' + str(payload.get('reason') or 'aborted') + '.'))
        return
    if entry.get('type') == 'response_item' and kind in ('custom_tool_call', 'function_call'):
        tool = tool_details.summary(payload)
        if entry.get('timestamp'):
            tool['started'] = entry['timestamp']
        messages.append(dict(activity.action(f'{index}.0', entry.get('timestamp'), tool_details.chat_line(tool)), tool=tool))
        return
    if entry.get('type') == 'event_msg' and kind == 'item_completed':
        if tool := tool_details.mark_item(messages, payload.get('item') or {}):
            messages.append(dict(activity.action(f'{index}.0', entry.get('timestamp'), tool_details.chat_line(tool)), tool=tool))
        return
    if entry.get('type') == 'response_item' and kind in ('function_call_output', 'custom_tool_call_output'):
        tool_details.mark_result(messages, payload.get('call_id'), payload, time=entry.get('timestamp'))
        return
    if entry.get('type') == 'response_item' and kind == 'agent_message':
        peer = dict(payload, role='assistant')
        for at, part in enumerate(codex_messages.parts(peer)):
            messages.append({'id': f'{index}.peer.{at}', 'role': 'assistant', 'kind': 'peer',
                             'title': 'Agent message', 'text': part['text'], 'time': entry.get('timestamp')})
        return
    if entry.get('type') != 'response_item' or kind != 'message':
        return
    role = payload.get('role')
    if role not in ('user', 'assistant'):
        return
    pictures = len(codex_messages.copied_pictures(payload))
    for at, part in enumerate(codex_messages.parts(payload)):
        explicit_user = part.pop('_user', False)
        text = continuations.unwrap(part['text']) if explicit_user else display_text(part['text'])
        if explicit_user and (reply := _QUESTION_REPLY.fullmatch(text.strip())):
            text = question_answers(reply) or text  # Codex marks its own record of the answers as typed by the user.
        if role == 'assistant' and '<proposed_plan>' in text:
            text = _PLAN_TAG.sub('', text).strip()
        if not text.strip() or (not explicit_user and text.startswith('# AGENTS.md instructions')):
            continue
        message = dict(part, id=str(index) if at == 0 else f'{index}.{at}', text=text,
                       time=entry.get('timestamp'), phase=payload.get('phase'))
        if offset is not None and role == 'user' and not part.get('kind'):
            message['_record_id'] = injected_prompts.codex_id(offset, entry.get('timestamp'))
        if pictures and not part.get('kind'):
            message.update(images=pictures, image_key=payload['id'])
            pictures = 0
        messages.append(message)


# Codex wraps a finished plan in these tag lines. They are not part of the plan.
_PLAN_TAG = re.compile(r'(?m)^[ \t]*</?proposed_plan>[ \t]*(?:\n|\Z)')

# Consume a run of ordinary characters at once. Escape pairs stay indivisible.
_JSON_CWD = rb'"cwd":"([^"\\]*(?:\\.[^"\\]*)*)"'
_AGY_CWD = rb'"Cwd":"(?:\\")?(/[^"\\]+)'
_CODEX_CWD = re.compile(rb'"type":"turn_context","payload":\{.*?' + _JSON_CWD)


def claude_cwd(entry):
    """Where a Claude or Antigravity session is working now: its transcript records the folder, which changes as it moves around."""
    try:
        return file_cache.read(entry['transcript'],
                               _antigravity_folder if entry.get('agent') == 'antigravity' else _claude_folder)
    except (OSError, KeyError, ValueError):
        return None


def _claude_folder(transcript):
    return _last_folder(transcript, _JSON_CWD)


def _antigravity_folder(transcript):
    return _last_folder(transcript, _AGY_CWD)


def _last_folder(transcript, pattern):
    """The last folder that the transcript records."""
    with open(transcript, 'rb') as handle:
        size = handle.seek(0, 2)
        window = 131072
        while True:  # a long run of tool output can push the last folder record far from the end: widen until found
            handle.seek(max(0, size - window))
            found = re.findall(pattern, handle.read())
            if found or window >= size or window >= 33554432:
                break
            window *= 4
    return json.loads('"' + found[-1].decode('utf-8', 'ignore') + '"') if found else None


def codex_cwd(entry):
    """Where a Codex session works now: each turn records its folder, so a /cd shows from the next turn on."""
    try:
        with open(entry['transcript'], 'rb') as handle:
            size = handle.seek(0, 2)
            window = 262144
            while True:  # long tool output can push the last turn record far from the end, so widen the search until it is found
                handle.seek(max(0, size - window))
                found = _CODEX_CWD.findall(handle.read())
                if found or window >= size or window >= 33554432:
                    break
                window *= 4
        return json.loads('"' + found[-1].decode('utf-8', 'ignore') + '"') if found else None
    except (OSError, KeyError, ValueError):
        return None


def antigravity_model(entry, usage):
    """agy's status report can be minutes behind a model change, but its history notes every change on the next message
    ("changed setting `Model Selection` from A to B"); when that is newer than the report, show B."""
    try:
        reported = (usage or {}).get('reported_at') or 0
        path = entry['transcript']
        if os.stat(path).st_mtime <= reported:
            return None
        with open(path, 'rb') as handle:
            size = handle.seek(0, 2)
            handle.seek(max(0, size - 262144))
            found = re.findall(rb'Model Selection` from .{1,120}? to (.{1,120}?)\.\s+No need', handle.read())
        return found[-1].decode('utf-8', 'ignore') if found else None
    except (OSError, KeyError, ValueError, TypeError):
        return None


def antigravity_cwd(entry):
    """Antigravity reports its folder with every status update; its transcript only sometimes records one."""
    try:
        reported = json.loads((paths.CACHE / 'antigravity' / (entry['thread'] + '.json')).read_text())
        return reported.get('cwd') or None
    except (OSError, KeyError, ValueError):
        return None


def codex_session_folder(entry):
    """The one folder that a wrapped Codex /pwd reply may spell: the entry's current thread_cwd when it is set, else the
    cwd of the latest turn. An older turn never overrides thread_cwd: it predates a /cd until the next turn."""
    return entry.get('thread_cwd') or codex_cwd(entry)


def agent_folder(entry):
    """Where the agent itself says it is working."""
    if entry.get('sleeping'):
        return entry['sleeping']['cwd']
    agent = entry.get('agent')
    found = (claude_cwd(entry) if agent in ('claude', 'antigravity') else codex_cwd(entry) if agent == 'codex' else None) \
        or (antigravity_cwd(entry) if agent == 'antigravity' else None)
    return found or entry.get('thread_cwd') or entry.get('cwd')


def tab_folder(entry):
    """The folder a tab shows: where the agent works, except that a `!cd` made in the tab sticks until the agent moves somewhere else
    (agents often snap back to their start folder after a command, which must not undo the user's cd)."""
    folder = agent_folder(entry)
    shell = shell_log.moved(entry['id'])
    if shell and shell[3] in (None, str(entry.get('process_start'))) and (shell[2] is None or shell[2] == folder):
        return shell[0]
    return folder


def edit_file_path(body):
    """Resolve editor paths relative to the tab's folder, as chat file reads do."""
    text = body.get('path')
    if isinstance(text, str) and text and not text.startswith(('/', '~')):
        session = body.get('session')
        folder = tab_folder(choose(session if isinstance(session, str) else None, allow_stale=False)) or str(paths.HOME)
        text = os.path.join(folder, text)
    return text


def home_path(path):
    """A folder as shown to people: <home>/x becomes ~/x."""
    if not path:
        return ''
    home = str(Path.home())
    return '~' + path[len(home):] if path == home or path.startswith(home + '/') else path


RATES_FILE = paths.CACHE / 'codex_rates.json'
LAST_RATES = [None]
_RATES_LOCK = threading.Lock()


def account_rates(rates):
    """A token_count rate_limits record for Codex's account-wide `codex` limit, else None.

    Codex 0.177.3 sends one snapshot per limit id from the response headers and records only the last one, so a model
    with its own limit (another limit_id) writes that limit's figures into token_count. Codex's footer and /status, and
    the app-server's rateLimits, show the `codex` limit; a record without a limit_id comes from older Codex."""
    if not isinstance(rates, dict):
        return None
    limit = rates.get('limit_id')
    return rates if limit is None or (isinstance(limit, str) and limit.lower() == 'codex') else None


def recent_rates(limit=6, tail=400_000):
    """The newest account-wide allowance report found in the most recent Codex history files, as (windows, reported_at)."""
    open_tabs = [entry['transcript'] for entry in SESSIONS_CACHE[1]
                 if entry.get('agent') == 'codex' and entry.get('transcript')]
    newest, reported = [], None
    for path in codex_rollouts.newest(paths.CODEX / 'sessions', limit, also=open_tabs):
        try:
            with open(path, 'rb') as stream:
                stream.seek(0, 2)
                stream.seek(max(0, stream.tell() - tail))
                lines = stream.read().decode('utf-8', 'ignore').splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if '"token_count"' not in line or '"rate_limits"' not in line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            payload = entry.get('payload')
            if not isinstance(payload, dict) or payload.get('type') != 'token_count':
                continue
            rates = account_rates(payload.get('rate_limits'))
            if rates is None:
                continue
            stamp = plan_usage.epoch(entry.get('timestamp')) or 0
            if reported is not None and stamp <= reported:
                continue
            windows = []
            for key in ('primary', 'secondary'):
                value = rates.get(key)
                if isinstance(value, dict):
                    window = live_usage.codex_window(value.get('window_minutes'), value.get('used_percent'),
                                                     value.get('resets_at'), label=key)
                    if window is not None:
                        windows.append(window)
            if windows:
                newest, reported = plan_usage.headline(windows), stamp
    return newest, reported


def _saved_codex_usage():
    try:
        saved = json.loads(RATES_FILE.read_text())
        windows = []
        for value in saved['windows']:
            window = live_usage.codex_window(value.get('window_minutes'), value.get('percent'),
                                             value.get('resets_at'), label=value.get('label') or 'limit')
            if window is not None:
                windows.append(window)
        if windows:
            return live_usage.snapshot(windows, plan_usage.epoch(saved.get('reported_at')) or 0, 'saved')
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


USAGE_WAIT = 15  # seconds for all plan usage checks together; a slower one ends in its thread and saves its own reply
USAGE_EVERY = {'claude': 300, 'codex': 120, 'gemini': 600}  # seconds between background checks
USAGE_CHECKS = {'claude': lambda age: claude_probe.check_usage(age), 'codex': lambda age: live_usage.check(age),
                'gemini': lambda age: antigravity.check_gemini_usage(age)}


def watch_usage(agent):
    """Keep one agent's plan usage current without an open page. Each agent has its own thread, so a slow one delays no
    other. Most ticks only read the last reply: the check functions decide what is due and back off after a failure."""
    lock = saved_accounts.LOCKS.get(agent)
    while True:
        wait = 15
        try:
            if not (lock and lock.locked()):  # an account switch is writing the login that the check would read
                entry = USAGE_CHECKS[agent](USAGE_EVERY[agent])
                resets = [window.get('resets_at') or 0 for window in (entry.get('report') or {}).get('windows', [])]
                # A limit has reset since the last check. A reply can be a minute old, so one from just after the reset
                # does not settle it. A failed check keeps its backoff.
                if not entry.get('error') and any(entry['at'] - plan_usage.RETRY_AFTER < reset <= time.time() for reset in resets):
                    USAGE_CHECKS[agent](plan_usage.RETRY_AFTER)
        except Exception as exc:  # noqa: BLE001 - the watch lives as long as the server
            print(f'plan usage watch failed: agent={agent} {type(exc).__name__}', file=sys.stderr, flush=True)
            wait = USAGE_EVERY[agent]  # the check saved no result, so the next tick would start the agent again
        time.sleep(wait)


def _check_plan_usage(live_age):
    results = {}
    workers = [threading.Thread(target=lambda agent=agent, check=check: results.update({agent: check(live_age)}), daemon=True)
               for agent, check in USAGE_CHECKS.items()]
    for worker in workers:
        worker.start()
    deadline = time.monotonic() + USAGE_WAIT
    for worker in workers:
        worker.join(max(0, deadline - time.monotonic()))
    slow = {'error': 'The check is still running. The figures update when it ends.'}
    return {agent: error for agent in USAGE_CHECKS if (error := results.get(agent, slow).get('error'))}


def _claude_account_usage(switched):
    for account in saved_accounts.snapshot()['claude']:
        if not account.get('active') or not account.get('windows'):
            continue
        windows = []
        for window in account['windows']:
            session = window['label'] == '5h'
            windows.append(dict(window, resets_at=plan_usage.epoch(window.get('resets_at')),
                                name='Current session' if session else 'Current week (all models)',
                                period='session' if session else 'weekly', severity=None))
        return {'windows': plan_usage.headline(windows), 'reported_at': switched, 'source': 'account',
                'session_limit': True if any(window['period'] == 'session' for window in windows) else None}
    return None


def antigravity_account_warning():
    if not antigravity_accounts.token_email():
        return None
    try:
        entries = current_sessions()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return None
    return antigravity_accounts.mismatch_warning(entries, run=subprocess.run)


def usage_summary(live_age=None):
    """Return account allowances from the saved replies. Only live_age (Refresh) starts checks; watch_usage runs the others."""
    errors = _check_plan_usage(live_age) if live_age is not None else None
    claude = plan_usage.latest('claude')
    live = plan_usage.latest('codex')
    gemini = antigravity.gemini_usage_report()
    saved = _saved_codex_usage()
    windows, reported = recent_rates()
    rollout = live_usage.snapshot(windows, plan_usage.epoch(reported) or 0, 'saved') if windows else None
    switched = saved_accounts.switched_at('codex')
    codex = max((report for report in (live, saved, rollout) if report is not None and report['reported_at'] >= switched),
                key=lambda report: report['reported_at'], default=None)
    if claude is None and (switched := saved_accounts.switched_at('claude')):
        claude = _claude_account_usage(switched)
    if errors is None:
        # A figure newer than the failed check makes its reason out of date.
        errors = {agent: error for agent, report, (checked, error) in (
                      ('claude', claude, claude_probe.usage_status()), ('codex', codex, live_usage.usage_status()),
                      ('gemini', gemini, antigravity.gemini_usage_status()))
                  if error and checked >= max(saved_accounts.switched_at(agent), (report or {}).get('reported_at') or 0)}
    return {'claude': claude, 'codex': codex, 'gemini': gemini, 'accounts': accounts.summary(), 'live_errors': errors}


def codex_metrics(config, reported_usage, model='', effort='', credits=None, *, tier=''):
    """Rings for a Codex tab. Allowances are account-wide, so a tab that has not reported yet reuses the last report seen;
    the context figure falls back to the terminal footer ("Context 97% left") until the first turn is recorded."""
    context, windows, reported = reported_usage or ({}, [], None)
    inherited = False
    try:
        newest = json.loads(RATES_FILE.read_text())
        newest['windows']
    except (OSError, ValueError, KeyError, TypeError):
        newest = None
    live = plan_usage.latest('codex')
    if live and live['windows'] and live['reported_at'] > ((plan_usage.epoch(newest.get('reported_at')) or 0) if newest else 0):
        # A turn under a model's own limit writes no account-wide figure (account_rates), so the saved file can stay
        # days old while the sidebar's live check is current. The tab rings show the same newest report.
        newest = {'windows': live['windows'], 'reported_at': live['reported_at']}
    if windows and newest and newest['windows'] and (plan_usage.epoch(newest.get('reported_at')) or 0) > (plan_usage.epoch(reported) or 0):
        # An idle tab still holds the report from its last turn, maybe days old. The newest report wins, for the saved
        # file and for this tab's allowance rings; the context ring stays this tab's own.
        windows, reported, inherited = newest['windows'], newest.get('reported_at'), True
    elif windows:
        saved = json.dumps({'windows': windows, 'reported_at': reported})
        with _RATES_LOCK:
            if (str(RATES_FILE), saved) != LAST_RATES[0] or not RATES_FILE.exists():  # rewrite if the file moved or was deleted
                temporary = RATES_FILE.with_name(f'.{RATES_FILE.name}.{os.getpid()}.tmp')
                try:
                    RATES_FILE.parent.mkdir(parents=True, exist_ok=True)
                    temporary.write_text(saved)
                    os.replace(temporary, RATES_FILE)  # a reader never sees half a file
                    LAST_RATES[0] = (str(RATES_FILE), saved)
                except OSError:
                    temporary.unlink(missing_ok=True)
    elif newest:
        windows, reported, inherited = newest['windows'], newest.get('reported_at'), True
    else:
        windows, reported = recent_rates()
        inherited = bool(windows)
    try:
        screen = capture(config)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        screen = ''
    shown = footer.codex_screen(screen)
    if fresh_codex_screen(screen):
        context = {}  # /clear leaves the previous rollout in place until the next turn.
    if not model or model == shown.get('model'):
        effort = effort or shown.get('effort', '')
    model = model or shown.get('model', '')
    if context.get('percent') is None:
        context = shown.get('context', context)
    if not windows:
        windows = shown.get('windows', [])
    report = usage(context, windows, reported)
    report.update(model=model, effort=effort, tier=tier or shown.get('tier', ''),
                  credits=credits if credits is not None else shown.get('credits'))
    if inherited:
        stamp = reported
        try:
            stamp = datetime.fromisoformat(str(reported).replace('Z', '+00:00')).timestamp()
        except ValueError:
            pass
        report.update(allowance_inherited=any(report[key] for key in ('five_hour', 'weekly')), allowance_reported_at=stamp)
    return report


NOTIFICATION_TAIL_BYTES = 256 * 1024
NOTIFICATION_TAIL_MAX_BYTES = 32 * 1024 * 1024


def notification_records(entry, *, with_offset=False, require_read=False):
    """Read a bounded tail without tmux or history cache locks."""
    return _transcript_tail_records(entry, NOTIFICATION_TAIL_BYTES, with_offset=with_offset, require_read=require_read)


def _transcript_tail_records(entry, tail_bytes, *, whole=False, with_offset=False, require_read=False):
    """Read the last tail_bytes. With whole, also return whether the read started at the file start."""
    records, start = [], None
    if entry.get('agent') in ('claude', 'codex', 'antigravity') and not entry.get('ambiguous'):
        try:
            with open(entry['transcript'], 'rb') as stream:
                size = stream.seek(0, os.SEEK_END)
                start = max(0, size - tail_bytes)
                stream.seek(start)
                tail = stream.read(tail_bytes)
            offset = start
            if start:
                prefix, newline, tail = tail.partition(b'\n')  # discard a record clipped by the byte limit
                offset += len(prefix) + len(newline)
            for line in tail.splitlines(keepends=True):
                try:
                    record = json.loads(line)
                except (ValueError, UnicodeError):
                    record = None
                if isinstance(record, dict):
                    if with_offset and entry['agent'] == 'codex':
                        record['_offset'] = offset
                    records.append(record)
                offset += len(line)
        except (OSError, KeyError, ValueError) as exc:
            if require_read and isinstance(exc, OSError):
                raise injected_prompts.ReceiptsUnreadable(str(exc)) from exc
            records, start = [], None
    return (records, start == 0) if whole else records


TASK_PROMPT_AT = {}  # pane -> (the transcript state that was read, the time of its latest user prompt)
TRANSCRIPT_QUIET = 60  # seconds; by then the receipts of its prompts are bound


def _quiet_transcript(entry):
    """The state of a transcript with no write in the last minute, else None. The same state holds the same prompts."""
    if entry.get('ambiguous'):
        return None
    try:
        found = os.stat(entry['transcript'])
    except (OSError, KeyError, TypeError, ValueError):
        return None
    if time.time() - found.st_mtime < TRANSCRIPT_QUIET:
        return None
    return entry['transcript'], found.st_dev, found.st_ino, found.st_size, found.st_mtime_ns


def task_user_prompt_at(entry):
    """Distinguish a user prompt from a review or another Tether agent's delivery."""
    pane, thread = entry['id'], entry.get('thread')
    recent = TASK_AUTOMATED.get((pane, thread), ())

    def source(record, text):
        # An unbound delivery id has unknown provenance. A read error defers the whole check.
        if review := review_links.prompt_source(entry, record, text):
            return review
        timestamp = notification_priority._timestamp(record)
        if timestamp is not None and recent:
            digest = helper_tabs.digest(continuations.unwrap(text).strip())
            if any(saved == digest and start <= timestamp <= end for saved, start, end in recent):
                return 'tether'

    user_thread, sent = TASK_USER_AT.get(pane, (None, 0))
    sent = sent if user_thread == thread else 0
    key = _quiet_transcript(entry)
    if key:
        key = (*key, entry.get('agent'), thread, tuple(recent))
        if (saved := TASK_PROMPT_AT.get(pane)) and saved[0] == key:
            return max(saved[1], sent)
    try:
        _, at, _ = notification_priority.turn_source(
            entry.get('agent'), notification_records(entry, with_offset=True, require_read=True), identify=source,
            distinguish_missing=True, with_time=True, latest_user=True, require_receipts=True)
    except injected_prompts.ProvenanceUnknown as exc:
        exc.user_at = max(exc.user_at, sent)
        raise
    if key:
        TASK_PROMPT_AT[pane] = key, at or 0
    return max(at or 0, sent)


def notification_context(entry):
    tail_bytes = NOTIFICATION_TAIL_BYTES
    while True:
        records, whole = _transcript_tail_records(entry, tail_bytes, whole=True, with_offset=True, require_read=True)
        if (whole or tail_bytes >= NOTIFICATION_TAIL_MAX_BYTES or notification_priority.turn_source(
                entry['agent'], records, distinguish_missing=True) not in ('unknown', 'unknown-background')):
            break
        tail_bytes = min(tail_bytes * 4, NOTIFICATION_TAIL_MAX_BYTES)
    return notification_reply(entry, records), records


def notification_version(entry):
    """The transcript's size and change time.

    A reply read while its last record was still being written is read again once the file changes.
    """
    try:
        stat = os.stat(entry['transcript'])
        version = (stat.st_size, stat.st_mtime_ns)
    except (OSError, KeyError, TypeError, ValueError):
        version = None
    return version


def notification_reply(entry, records=None):
    """Use the chat parsers to extract the last reply from the bounded tail."""
    return notification_reply_turn(entry, records)[0]


def notification_reply_turn(entry, records=None):
    """Read the last reply and its record's stable turn id from one bounded tail.

    A reply without a turn id cannot start an ask on the first successful read after startup.
    It can start one after a later live turn end changes the finished marker.
    """
    records = notification_records(entry) if records is None else records
    try:
        latest_step, latest_text, latest_turn = None, '', None
        for index, record in reversed(list(enumerate(records))):
            if entry['agent'] == 'antigravity':
                message = antigravity_message(antigravity.full_reply(record, entry['transcript']), index, display_text)
                if message and message['role'] == 'assistant':
                    step = record.get('step_index')
                    turn = step if type(step) is int else None
                    position = index if turn is None else turn
                    if latest_step is None or position > latest_step:
                        latest_step, latest_text, latest_turn = position, message['text'], turn
                continue  # the chat orders by step; the newest version of a step wins
            state = codex_state()
            if entry['agent'] == 'claude':
                claude_consume(state['messages'], index, record, display_text)
            else:
                codex_consume(state, index, record)
            for message in reversed(state['messages']):
                if message.get('role') == 'assistant' and not message.get('kind'):
                    turn = record.get('uuid' if entry['agent'] == 'claude' else 'timestamp')
                    turn = turn if isinstance(turn, str) and turn else None
                    if turn is not None and entry['agent'] == 'codex':
                        payload = record.get('payload')
                        payload_id = payload.get('id') if isinstance(payload, dict) else None
                        if isinstance(payload_id, str) and payload_id:
                            turn = f'{turn}/{payload_id}'
                    return message['text'], turn
        return latest_text, latest_turn
    except Exception:  # A missing, malformed or changing transcript must not break the poll loop.
        return '', None


def codex_footer(config, metrics):
    result = footer.codex(metrics)
    goal = live_state.codex_goal(config)
    if goal:
        result.update(goal=goal['status'], goal_status=goal['status'])
    return result


def snapshot(config=None, *, screen=True):
    """The chat of a tab. Without `screen` it reads files only: the same rows, but no terminal capture and no Codex usage."""
    config = config or settings()
    direct = agy_acp.is_acp(config)
    row = agy_acp.row_fields(config)
    if direct and config['agent'] in agy_acp.ADAPTED and not config.get('transcript'):  # its host is still starting
        return {'messages': [], 'busy': False, 'thread': None, 'usage': usage(), 'agent': config['agent'], 'writable': False,
                'session': config.get('id'), **row}
    if config.get('agent') == 'claude':
        if screen and not direct:
            terminal_replies.capture_banner(config, lambda entry: capture_screen(entry, 2000))  # the banner scrolls away in a long session
        data = claude_snapshot(config, display_text)
        data = dict(data, messages=terminal_replies.merge(config, data['messages']))
        return dict(data, thread=config['thread'], agent='claude', writable=config['writable'], session=config['id'], **row)
    if config.get('agent') == 'antigravity' and config.get('transcript'):
        if screen and config.get('agy_credential') != antigravity_provider.VERTEX and config.get('agent_channel') != agy_acp.CHANNEL:
            terminal_replies.capture_banner(config, capture)
        data = antigravity_snapshot(config, display_text, records, usage)
        shown = antigravity_model(config, data.get('usage'))
        if shown:
            windows = [dict(w, active=window_active(w['label'], shown)) for w in data['usage']['windows']]
            metrics = data['usage']
            data = dict(data, usage=dict(metrics, **usage(metrics['context'], windows, metrics['reported_at']), model=shown))
        return dict(data, messages=terminal_replies.merge(config, data['messages'])) if isinstance(data.get('messages'), list) else data
    if config.get('agent') in ('shell', 'antigravity') or config.get('ambiguous'):
        metrics = usage()
        if billing := antigravity_provider.CREDENTIAL_BILLING.get(config.get('agy_credential')):
            metrics['billing'] = billing
        mode = antigravity.active_mode(config) if config.get('agent') == 'antigravity' else None
        agy_launch_notice = (antigravity_provider.launch_notice_visible(
                                 config.get('agy_launch_notice'), mode,
                                 is_acp=config.get('agent_channel') == agy_acp.CHANNEL)
                             if config.get('agent') == 'antigravity' else None)
        return {'messages': [], 'thread': None, 'agent': config['agent'], 'busy': False,
                'writable': False, 'session': config['id'], 'usage': metrics,
                **agy_acp.row_fields(config),
                **({'mode': mode} if mode else {}),
                **({'agy_launch_notice': agy_launch_notice} if agy_launch_notice else {}),
                'unsupported': ('Multiple Codex sessions share this directory; their conversation mapping is ambiguous. Use Termius until each is mapped explicitly.'
                                if config.get('ambiguous') else ''
                                if config.get('agent') == 'shell' or config.get('agent_channel') == agy_acp.CHANNEL else 'This session does not expose a supported chat transcript. Use Termius for this session.')}
    if screen and not direct:
        terminal_replies.capture_banner(config, capture)
    path = Path(config['transcript'])
    metrics = usage()
    if not path.is_file():
        metrics = codex_metrics(config, None) if screen else usage()
        return {'messages': terminal_replies.merge(config, merge_quota_notices(dict(config, agent='codex'), [])), 'busy': False, 'thread': config['thread'], 'usage': metrics, 'footer': codex_footer(config, metrics),
                'agent': 'codex', 'writable': config.get('writable', True), 'session': config.get('id'), **row}
    state = history.read(path, codex_state, codex_consume, with_offset=True)
    messages, busy, dropped, archive = state['messages'], state['busy'], state['dropped'], state.get('archive')
    try:
        cleared = screen and not direct and fresh_codex_screen(capture(config))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        cleared = False
    if cleared:  # /clear starts a new conversation that has no history file yet; the old one must not show through
        messages, busy, dropped, archive = [], False, 0, None
    if screen:
        metrics = codex_metrics(config, state['usage'], state.get('model', ''), state.get('effort', ''), state.get('credits'),
                                tier=state.get('tier', ''))
    return {'messages': terminal_replies.merge(config, merge_quota_notices(dict(config, agent='codex'), activity.group_actions(activity.merge(list(messages))))), 'dropped': dropped, 'archive': archive, 'busy': busy, 'thread': config['thread'], 'usage': metrics,
            'agent': 'codex', 'writable': config.get('writable', True), 'session': config.get('id'), 'footer': codex_footer(config, metrics), **row}


def marked_snapshot(entry, **options):
    asleep = entry.get('sleeping')
    data = sleeping_snapshot(entry) if asleep else snapshot(entry, **options)
    messages = data.get('messages')
    return dict(data, messages=injected_prompts.mark(sleep_state.read_entry(entry), messages)) if isinstance(messages, list) else data


def sleeping_snapshot(entry):
    config = sleep_state.read_entry(entry)
    data = {'messages': [], 'usage': usage()}
    path = config.get('transcript')
    if path and Path(path).is_file():
        if config['agent'] == 'claude':
            data = claude_snapshot(config, display_text)
            data['queued'] = []
        else:
            state = history.read(path, codex_state, codex_consume, with_offset=True)
            messages = activity.group_actions(activity.merge(list(state['messages'])))
            metrics = usage(*(state['usage'] or ({}, [], None)))
            metrics.update(model=state['model'], effort=state.get('effort', ''), tier=state.get('tier', ''),
                           credits=state.get('credits'))
            data = dict(messages=merge_quota_notices(config, messages), usage=metrics, dropped=state['dropped'], archive=state.get('archive'),
                        footer=footer.codex(metrics))
    return dict(data, thread=config['thread'], agent=config['agent'], writable=False, busy=False,
                session=entry['id'], sleeping=sleep_state.public(entry))


def last_reply_message(entry):
    """The message with the most recent assistant prose, or an empty one."""
    try:
        for message in reversed(snapshot(entry)['messages']):
            text = message.get('text')
            if (message.get('role') == 'assistant' and not message.get('kind')
                    and message.get('phase') != 'commentary' and isinstance(text, str) and text.strip()):
                return message
    except Exception:
        pass
    return {}


def last_reply(entry):
    """The most recent assistant prose for review prompts and stalled review recovery."""
    return last_reply_message(entry).get('text', '')


def reply_cut(entry, reply):
    """Whether agy cut the middle out of this last reply and Tether could not restore it (B1650)."""
    message = last_reply_message(entry)
    return message.get('text') == reply and message.get('reply_cut') is True


def last_turn(entry):
    """Return the message with the final prose only when the agent marked its turn complete and it follows a user
    message in the current conversation; else an empty one."""
    try:
        thread = helper_tabs.verified_thread(entry)
        if not thread:
            return {}
        data = snapshot(entry)
        if data.get('thread') != thread:
            return {}
        # worked_ms comes from the agent's own end record (Claude turn_duration, Codex task_complete). An interrupted
        # or aborted turn has none, and its notice or interrupt message comes after the prose.
        messages = (message for message in reversed(data['messages']) if message.get('phase') != 'commentary')
        final = next((message for message in messages if not (
            message.get('kind') == 'notice' and message.get('title') in agents.SYSTEM_NOTICES.values())), {})
        text = final.get('text')
        # agy's transcript has no end record; an ACP host reports a clean end of the last turn instead (B1477).
        ended = ('worked_ms' in final or entry.get('agent_channel') == agy_acp.CHANNEL
                 and agy_acp.finished_at(entry) is not None)
        if (final.get('role') == 'assistant' and not final.get('kind')
                and ended and not final.get('turn_error')
                and isinstance(text, str) and text.strip()):
            if any(message.get('role') == 'user' for message in messages):
                return final
    except Exception:
        pass
    return {}


def _end_review_turn(state, text='', *, interrupted=False):
    current = state.pop('current', None)
    if current is not None:
        state['replies'][current] = text
        if interrupted:
            state['interrupted'] = [*state.get('interrupted', ()), current]
    state['draft'] = ''


def _review_record(state, index, record, agent, *, request_key=None, clean=display_text):
    """Read prompts and final text from native records. Chat rows also contain activity and compact summaries."""
    messages = []
    if agent == 'claude':
        if any(record.get(flag) for flag in ('isSidechain', 'isMeta', 'isCompactSummary', 'isAutoCompactSummary')):
            return
        kind = record.get('type')
        if request_key is None and kind == 'user' and record.get('interruptedMessageId'):
            _end_review_turn(state, interrupted=True)
            return
        if kind == 'system' and record.get('subtype') == 'turn_duration':
            # A model's end_turn can still be followed by a blocking Stop hook.
            _end_review_turn(state, state['draft'])
            return
        if kind == 'attachment' and (record.get('attachment') or {}).get('type') == 'hook_blocking_error':
            state['draft'] = ''
            return
        if kind == 'assistant':
            if ('current' not in state or (record.get('message') or {}).get('stop_reason')
                    not in ('end_turn', 'stop_sequence')):
                return
        elif not agents.person_prompt(record):
            return
        claude_consume(messages, index, record, clean)
    else:
        payload = record.get('payload') or {}
        kind = payload.get('type')
        if record.get('type') == 'event_msg':
            if payload.get('root_turn_id', payload.get('turn_id')) == payload.get('turn_id'):
                if kind == 'task_complete':
                    _end_review_turn(state, state['draft'])
                elif kind in ('task_started', 'turn_aborted'):
                    _end_review_turn(state, interrupted=(request_key is None and kind == 'turn_aborted'
                                                         and payload.get('reason') == 'interrupted'))
            return
        if record.get('type') != 'response_item' or kind != 'message':
            return
        if payload.get('role') == 'assistant' and (
                'current' not in state or payload.get('phase') not in (None, 'final_answer')):
            return
        codex_consume({'messages': messages}, index, record)

    for message in messages:
        if message.get('kind'):
            continue
        text = message['text']
        if message['role'] == 'user':
            if request_key is None:
                if agent == 'claude' and kind == 'user' and text.strip() in (
                        '[Request interrupted by user]', '[Request interrupted by user for tool use]'):
                    _end_review_turn(state, interrupted=True)
                    continue
                match = review_links.REQUEST_PATTERN.search(text)
                request = match[1] if match else None
            else:
                request = request_key(text)
            # An unkeyed Claude queued message joins the running request.
            if (request is None and 'current' in state and agent == 'claude'
                    and message.get('delivery') == 'queued'):
                continue
            _end_review_turn(state)
            if request is not None:
                # A queued request may occur twice. The last delivery with the same id owns the reply.
                current = state['current'] = request
                replies = state['replies']
                replies.pop(current, None)
                replies[current] = review_links.REPLY_PENDING
                if len(replies) > review_links.MAX_LINKS:
                    replies.pop(next(iter(replies)))
                if 'interrupted' in state:
                    state['interrupted'] = [key for key in state['interrupted'] if key != current and key in replies]
        elif 'current' in state and text.strip():
            state['draft'] = text


REVIEW_PARSER_VERSION = 4  # Bump when the review parser state or transcript interpretation changes.
REVIEW_PARSERS = parser_store.ParserStore('review', REVIEW_PARSER_VERSION, pending=review_links.REPLY_PENDING)


AGY_FULL_REPLY_WAIT = 5  # seconds; up to 0.1 s in 881 conversations (agy 1.6.3 and earlier)


def _read_antigravity_rows(path):
    """Read a stable, complete Antigravity transcript export; None when incomplete, corrupt, too large, or changing."""
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), 'rb') as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size > REVIEW_SOURCE_TAIL_BYTES:
            return None
        raw = stream.read(REVIEW_SOURCE_TAIL_BYTES + 1)
    if len(raw) > REVIEW_SOURCE_TAIL_BYTES or (raw and not raw.endswith(b'\n')):
        return None
    rows = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, UnicodeDecodeError, RecursionError):
            return None
        if not isinstance(row, dict):
            return None
        rows.append(row)
    after = os.stat(path)
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
        return None
    rows = [antigravity.full_reply(row, path) for row in rows]
    if time.time() - before.st_mtime < AGY_FULL_REPLY_WAIT and any(row.get('reply_cut') for row in rows):
        return None  # agy writes the full text just after the cut one: the next read has it
    return rows


def _antigravity_review_state(rows, *, request_key=None, clean=display_text):
    """Parse Antigravity transcript rows into review replies and interrupted turns.
    Exports rewrite earlier step_index records out of order, so keep each step's newest version first."""
    steps = {}
    for index, record in enumerate(rows):
        if not isinstance(record, dict):
            continue
        step = record.get('step_index')
        numbered = type(step) is int
        position = step if numbered else index
        steps[(position, not numbered)] = (index, record)
    state = {'replies': {}, 'interrupted': []}
    current = None
    unfinished = (review_links.REPLY_PENDING, review_links.REPLY_BACKGROUND)
    running = {}  # background tasks of the current review request
    for _, (index, record) in sorted(steps.items()):
        kind = record.get('type')
        status = record.get('status')
        source = record.get('source')
        valid_user = kind == 'USER_INPUT' and record.get('source', 'USER_EXPLICIT') == 'USER_EXPLICIT'
        user_boundary = kind == 'USER_INPUT' or source == 'USER_EXPLICIT'
        if user_boundary:
            message = antigravity_message(record, index, clean) if valid_user else None
            if not message:
                if current is not None:
                    state['replies'].pop(current, None)
                    state['interrupted'] = [key for key in state['interrupted'] if key != current]
                elif request_key is not None:
                    state['replies'].pop('worker', None)
                    state['interrupted'] = [key for key in state['interrupted'] if key != 'worker']
                current = None
                continue
            if current is not None and state['replies'].get(current) in unfinished:
                state['replies'][current] = ''
            current = None
            running.clear()
            text = message['text']
            if request_key is None:
                match = review_links.REQUEST_PATTERN.search(text)
                request = match[1] if match else None
            else:
                request = request_key(text)
            if request is not None:
                current = request
                replies = state['replies']
                replies.pop(current, None)
                replies[current] = review_links.REPLY_PENDING
                if len(replies) > review_links.MAX_LINKS:
                    replies.pop(next(iter(replies)))
                state['interrupted'] = [key for key in state['interrupted'] if key != current and key in replies]
        elif current is not None:
            if (request_key is None and antigravity.track_tasks(running, record) and not running
                    and state['replies'].get(current) is review_links.REPLY_BACKGROUND):
                state['replies'][current] = review_links.REPLY_PENDING
            if status in ('CANCELED', 'CANCELLED'):
                if state['replies'].get(current) in unfinished:
                    state['replies'][current] = ''
                    if current not in state['interrupted']:
                        state['interrupted'].append(current)
                current = None
            elif kind == 'AGENT_RESPONSE' or (kind == 'PLANNER_RESPONSE' and not record.get('tool_calls')):
                message = antigravity_message(record, index, clean)
                if status in (None, 'DONE') and message and message['text'].strip():
                    # agy resumes by itself when its task ends, so only a verdict counts until then (B1537).
                    state['replies'][current] = (review_links.REPLY_BACKGROUND
                                                 if running and not review_links.is_verdict(message['text'])
                                                 else message['text'])
                else:
                    state['replies'][current] = review_links.REPLY_PENDING
            elif (kind == 'PLANNER_RESPONSE' and record.get('tool_calls')) or kind in ('GENERIC', 'ERROR_MESSAGE'):
                state['replies'][current] = review_links.REPLY_PENDING
    return state


def review_reply(entry, request_id):
    """Return the request's verdict or distinguish pending and interrupted turns."""
    try:
        agent = entry.get('agent')
        if agent in ('claude', 'codex') and not entry.get('ambiguous'):
            pane, path = entry['id'], str(entry['transcript'])
            with REVIEW_PARSERS.lock, history._lock_for(path):
                info = os.stat(path)
                key = (agent, path, info.st_dev, info.st_ino)
                state = REVIEW_PARSERS.advance(pane, key, info, lambda: {'replies': {}, 'draft': ''},
                                               partial(_review_record, agent=agent))
                if request_id in state.get('interrupted', ()):
                    return review_links.REPLY_INTERRUPTED
                return state['replies'].get(request_id)
        if agent == 'antigravity' and not entry.get('ambiguous') and entry.get('transcript'):
            path = str(entry['transcript'])
            with history._lock_for(path):
                rows = _read_antigravity_rows(path)
            if rows is None:
                return None
            state = _antigravity_review_state(rows)
            if state is None:
                return None
            if request_id in state['interrupted']:
                return review_links.REPLY_INTERRUPTED
            return state['replies'].get(request_id)
    except Exception:
        pass
    return None


def auto_grant_worker_reply(entry):
    return review_worker_reply(entry) if review_level(entry, strict=True) == 5 else None


def review_worker_reply(entry):
    """Read the latest finished turn's final reply, or None when it has no final reply."""
    agent = entry.get('agent')
    if agent not in ('claude', 'codex', 'antigravity') or entry.get('ambiguous'):
        return None
    try:
        path = entry['transcript']
        if agent == 'antigravity':
            rows = _read_antigravity_rows(path)
            if rows is None:
                return None
            state = _antigravity_review_state(rows, request_key=lambda _: 'worker')
            reply = state['replies'].get('worker') if state is not None else None
            return reply if isinstance(reply, str) and reply else None
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), 'rb') as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                return None
            start = max(0, before.st_size - REVIEW_SOURCE_TAIL_BYTES)
            stream.seek(start)
            tail = stream.read(REVIEW_SOURCE_TAIL_BYTES)
        if not tail.endswith(b'\n'):
            return None
        rows = [json.loads(line) for line in (tail.partition(b'\n')[2] if start else tail).splitlines()]
        reply = _finished_worker_review(rows, agent)
        after = os.stat(path)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) == (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            return reply or None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def _finished_worker_review(rows, agent):
    state = {'replies': {}, 'draft': ''}
    for index, row in enumerate(rows):
        if agent == 'claude':
            if any(row.get(flag) for flag in ('isSidechain', 'isMeta', 'isCompactSummary', 'isAutoCompactSummary')):
                continue
            kind = row.get('type')
            started = notification_priority._claude_turn_start(row, kind)
            activity = kind == 'assistant' or kind == 'user'
        else:
            payload = row.get('payload') or {}
            kind = payload.get('type')
            started = (row.get('type') == 'event_msg' and kind in ('task_started', 'turn_aborted')
                       and payload.get('root_turn_id', payload.get('turn_id')) == payload.get('turn_id'))
            activity = (row.get('type') == 'response_item' and
                        (payload.get('role') in ('assistant', 'user') or kind in ('function_call', 'function_call_output')))
        if started:
            state = {'replies': {}, 'draft': '', 'current': 'worker'}
        elif activity and 'current' not in state:
            state['replies'].clear()
        _review_record(state, index, row, agent, request_key=lambda _: 'worker')
    return state['replies'].get('worker') if 'current' not in state else None


def draft_reply_reader(entry, prompt):
    """Read the reply of the exact prompt sent after this transcript position."""
    path = entry['transcript']
    try:
        initial = os.stat(path)
    except FileNotFoundError:
        initial = None

    def new_state():
        return {'replies': {}, 'draft': ''}

    skill, _, words = prompt.partition(' ')

    def request_key(text):
        if text == prompt or (skill in friday_think.PLANNING_SKILLS and text == f'{skill} {words.strip()}'):
            return 'draft'
        return None

    cached = (dict(inode=initial.st_ino, offset=initial.st_size, index=0, state=new_state())
              if initial else None)
    consume = partial(_review_record, agent='claude', request_key=request_key, clean=lambda text: text)

    def read():
        nonlocal cached
        try:
            info = os.stat(path)
        except FileNotFoundError:
            return None
        if cached and (cached['inode'] != info.st_ino or cached['offset'] > info.st_size):
            raise RuntimeError('The draft transcript changed.')
        cached = history.advance(path, cached, new_state, consume, trim=False, info=info)
        reply = cached['state']['replies'].get('draft')
        return None if reply is review_links.REPLY_PENDING else reply

    return read


def friday_close_refusal(entry):
    """Why Friday may not close this chat, or None (B613).

    The rule of a group close's idle bucket (task_tree.state): the state is exactly Idle, with no approval,
    question, open ask (snoozed or later included) or escalated review. An open browser ask also needs the user.
    An allowlist: Stopped and unknown states stay open.
    """
    pane = entry['id']
    name = friday_drafts.chat_name(entry)
    row = dict(fresh_status(entry), ask=attention.STORE.ask(pane, entry.get('thread')),
               escalated=pane in review_links.escalated([entry]))
    proxy = browser_cdp.PROXY
    browser_ask = proxy is not None and any(ask.get('pane') == pane for ask in proxy.state()['asks'])
    if task_tree.state(row) == 'needs' or browser_ask:
        return f'{name} needs you, so it stays open.'
    if row.get('state') == 'Working':
        return f'{name} is working, so it stays open.'
    if reason := helper_close.background_work_reason(row, entry, name=name):
        return reason
    if row.get('state') != 'Idle':
        return f'{name} is not idle, so it stays open.'
    return None


def friday_draft_runtime():
    return friday_drafts.Runtime(entries=fresh_sessions, folder=tab_folder, status=fresh_status,
                                 send=partial(send_text, held=True, exact=True), reply_reader=draft_reply_reader,
                                 lock=SEND_LOCK, invalidate=forget_sessions, run=subprocess.run)


def _run_friday_sweeps(stop):
    # Run the jobs on this thread so shutdown can wait for the active sweep.
    runtime = replace(friday_draft_runtime(), spawn=lambda job: job())
    while not stop.is_set():
        friday_drafts.schedule_sweep(runtime=runtime)
        friday_think.schedule_sweep(runtime=runtime)
        if stop.wait(friday_drafts.SWEEP_INTERVAL):
            return


@contextmanager
def friday_sweeps():
    stop = threading.Event()
    worker = threading.Thread(target=_run_friday_sweeps, args=(stop,), name='friday-chat-sweeps', daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join()


def submit(message, config=None, *, user=False, on_sent=None, hold=None, expected_restore=None, clear=None):
    config = config or settings()
    resume_check = _prepare_resume_message(message, preload=True)
    options = {key: value for key, value in (
        ('on_sent', on_sent), ('hold', hold), ('expected_restore', expected_restore), ('clear', clear),
    ) if value is not None}
    with SEND_LOCK:
        return submit_locked(message, config, user=user, resume_check=resume_check, **options)


def _require_writable(config):
    if not config.get('writable', True):
        raise RuntimeError('Messaging is unavailable for this session. Use Termius.')


def _resume_cwd(config, *, shell_log_mode=False):
    try:
        if shell_log_mode:
            start = agent_folder(config)
            folder = shell_log.current(config['id'], start if os.path.isdir(start or '') else shell_log.HOME)
        else:
            folder = config.get('cwd')
        if folder and os.path.isabs(folder):
            return os.path.realpath(folder, strict=True)
    except OSError:
        pass
    raise pane_transition.Conflict('Tether could not verify the folder for the latest chat. Specify a chat id.')


def _prepare_resume_message(message, *, shell=False, pane=None, shell_log_mode=False, preload=False):
    try:
        threads, latest = resume_targets(message, shell=shell)
    except ResumeSyntaxError as exc:
        raise pane_transition.Conflict(str(exc)) from exc
    if not threads and not latest:
        return None
    entries = None
    if latest or preload:
        forget_sessions()
        entries = sessions()
    if latest:
        config = choose(pane, entries=entries)
        cwd = _resume_cwd(config, shell_log_mode=shell_log_mode)
        chats = history.all_chats()
        alternatives = []
        for form in latest:
            agent = form.split()[0]
            matches = history.search_chats(chats, agent=agent, dir=cwd, display_dir=lambda path:
                                           os.path.realpath(path) if path and os.path.isabs(path) else None)
            if (not matches or not matches[0]['time']
                    or len(matches) > 1 and matches[0]['time'] == matches[1]['time']):
                name = 'Claude' if agent == 'claude' else 'Codex'
                raise pane_transition.Conflict(f'Tether could not resolve the latest {name} chat in this folder. Specify a chat id.')
            target = matches[0]['id'].lower()
            if not UUID.fullmatch(target):
                raise pane_transition.Conflict(UNVERIFIED_RESUME)
            if form == 'codex exec':
                alternatives.append(f'codex exec resume {target}')
            else:
                alternatives.append(resume_command(target, agent=agent))
        raise pane_transition.Conflict(f"Use {' or '.join(alternatives)} for the latest chat here.")
    return threads, entries


def _resume_entries():
    """Refresh pane ownership under SEND_LOCK for a composer resume."""
    return discover(settings(), subprocess.run, repair_zoom=False)


def _check_resume_message(resume_check, entries, *, in_process=None):
    if resume_check is not None:
        threads, _ = resume_check
        for thread in threads:
            sleep_state.check_thread_owner(thread, entries, pane=in_process, run=subprocess.run)


def _send_error(exc):
    """The error for the journal. A tmux error repeats its arguments, which can hold typed text, so keep the subcommand."""
    if isinstance(exc, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
        command = exc.cmd if isinstance(exc.cmd, (list, tuple)) else []
        return f'{type(exc).__name__}: {" ".join(map(str, command[1:2]))}'
    return f'{type(exc).__name__}: {str(exc)[:200]}'


def _log_failed_send(config, message, exc, seconds):
    """One journal line for each send the terminal refused or could not confirm, whoever sent it: the chat, a watch, a
    coordinator or a review. It gives the message length, not its text."""
    cause = f' (cause: {_send_error(exc.__cause__)})' if exc.__cause__ else ''
    try:
        print(f'Send to {config["id"]} ({config.get("agent")}) failed after {seconds:.1f}s, {len(message)} characters, '
              f'load {os.getloadavg()[0]:.0f}: {_send_error(exc)}{cause}', file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass  # A closed journal must not replace the send's own error.


_GET_ID = re.compile(r'%[0-9]{1,6}|[A-Za-z0-9_.:-]{1,64}')


def _log_unavailable(path, query, exc):
    """One journal line when a GET route ends in the catch-all 503: the route, the pane or session, the error type,
    the tmux subcommand or errno, and the server line that raised. No message text, screen text or file paths."""
    try:
        if isinstance(exc, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
            reason = _send_error(exc)
        elif isinstance(exc, OSError):
            reason = type(exc).__name__ + (f': {errno.errorcode.get(exc.errno, exc.errno)}' if exc.errno is not None else '')
        else:
            reason = type(exc).__name__
        fields = parse_qs(query)
        ids = ' '.join(f'{key}={value}' for key in ('pane', 'session')
                       for value in fields.get(key, [])[:1] if _GET_ID.fullmatch(value))
        here = os.path.dirname(os.path.abspath(__file__)) + os.sep  # the deepest frame of Tether's own code
        frames = [frame for frame in traceback.extract_tb(exc.__traceback__)
                  if os.path.abspath(frame.filename).startswith(here)]
        last = frames[-1] if frames else None
        where = f' at {os.path.abspath(last.filename)[len(here):]}:{last.lineno} {last.name}' if last else ''
        print(f'GET {path}{" " + ids if ids else ""} unavailable, load {os.getloadavg()[0]:.0f}: {reason}{where}',
              file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass  # A closed journal must not replace the 503.


def settle_op(op_id, result):
    """Keep the answer of a send on disk, so a page can ask for it after a restart. A failed save never fails the send."""
    try:
        write_auth.finish_op(op_id, result, persist=True)
    except OSError as error:  # the receipt is in memory already: only a restart loses it
        logging.getLogger(__name__).warning('Could not save the receipt of a send: %s', error)


def _direct_clear(config, message):
    """True for /clear, /reset or /new in a direct Claude tab (B2011). The user's own command of that name stays theirs."""
    text = message.strip()
    command = cleared_chats.COMMAND.match(text)
    if not command or config.get('agent') != 'claude' or config.get('agent_channel') != agy_acp.CHANNEL:
        return False
    try:
        transcript = config.get('transcript')
        listed = catalog.claude_catalog(agent_folder(config), transcript, probe=False)['commands']
        theirs = {item['name'] for item in listed if item.get('kind') != 'builtin'}
        theirs.update(catalog.transcript_skills(transcript))  # the catalog hides one that has a built-in's name
    except Exception as exc:  # it can be the user's own command: Claude decides
        print(f"{command[0]} in {config['id']} not handled by Tether, commands unreadable: {exc!r}", file=sys.stderr, flush=True)
        return False
    if command[0][1:] in theirs:
        return False
    if text != command[0]:
        raise restart_tab.Refused(409, f'Send {command[0]} on its own, then send your message.')
    return True


def _clear_direct(config, *, hold=None, on_sent=None):
    """Start a fresh chat in this direct tab. The caller holds SEND_LOCK."""
    if hold is not None:
        with hold():
            pass
    try:
        restart_tab.clear(config, lambda: _whole_chat(config), run=subprocess.run)
    finally:
        forget_sessions()  # a refused clear can have replaced the host too
    TASK_SEND_AT[config['id']] = time.monotonic()
    if on_sent is not None:
        on_sent()
    return 'submitted'


def submit_locked(message, config, *, user=False, exact=False, reply_watch=None, resume_check=None,
                  on_sent=None, hold=None, expected_restore=None, idle_only=False, clear=False):
    """submit for a caller that holds SEND_LOCK already. reply_watch: the watch of the slash reply this send captures.
    on_sent: called before the caller releases SEND_LOCK, only when the terminal proved the delivery.
    clear: /clear in a direct Claude tab starts a fresh chat. It can raise restart_tab.Refused."""
    pane_transition.check(config['id'])
    _require_writable(config)
    if clear and not exact and _direct_clear(config, message):
        return _clear_direct(config, hold=hold, on_sent=on_sent)
    if resume_check is None and resume_targets(message)[0]:
        raise pane_transition.Conflict('Open the chat composer to resume a chat by id.')
    if resume_check is not None:
        _, entries = resume_check
        if entries is None:
            entries = _resume_entries()
            current = next((row for row in entries if row['id'] == config['id']), None)
            fields = ('agent', 'pane_pid', 'pane_start', 'owner_pid', 'process_start', 'thread', 'pending_conversation')
            if current is None or any(current.get(field) != config.get(field) for field in fields):
                raise pane_transition.Conflict(sleep_tabs.CHANGED)
            _check_tab_write(current, config.get('thread'))
            _require_writable(current)
        in_process = config['id'] if config.get('agent') in ('claude', 'codex', 'antigravity') else None
        _check_resume_message(resume_check, entries, in_process=in_process)
    pane = config['id']
    with ask_bridge.screen_reply(config):
        if hold is not None:
            # Refuse before staging continuation state or leaving scrollback.
            with hold():
                pass
        # A slash reply still settling on this pane would mix in this send's output.
        terminal_replies.note_send(config, keep=reply_watch)
        wrapped, marker = (message, None) if exact else continuations.prepare(config, message)
        if marker:
            continuations.stage(config, wrapped, marker)
        started = time.time()
        proof = {} if on_sent is not None else None
        terminal_options = {key: value for key, value in (
            ('proof', proof), ('hold', hold), ('expected_restore', expected_restore),
        ) if value is not None}
        if idle_only:
            terminal_options['idle_only'] = True
        with send_timing.phase('submit'), (nullcontext() if resume_check is None else sleep_state.reserve_resumes(
                resume_check[0], pane, run=subprocess.run, pending=True)):
            try:
                delivery = terminal_submit(config, wrapped, **terminal_options)
                send_timing.entered()
            except Exception as exc:
                if isinstance(exc, UnconfirmedDelivery):
                    send_timing.entered()
                _log_failed_send(config, wrapped, exc, time.time() - started)
                raise
    thread = helper_tabs.verified_thread(config)
    TASK_SEND_AT[pane] = time.monotonic()
    if user:
        task_user_delivery(config)
    elif thread:
        key = (pane, thread)
        # Match the delivery to a transcript prompt, including its time. A later identical Mak prompt is independent.
        task_delivery = (helper_tabs.digest(message.strip()), started, time.time() + 1)
        TASK_AUTOMATED[key] = (*TASK_AUTOMATED.get(key, ())[-15:], task_delivery)
    if marker:
        try:
            continuations.sent(config, marker)
        except OSError as exc:
            raise DeliveryUncertain(DeliveryUncertain.HANDOFF_MESSAGE) from exc
    if proof is not None and proof.get('delivered'):
        on_sent()
    return delivery


def task_user_delivery(entry):
    """Clear a conversation’s manual Done mark after a user message reaches it."""
    pane, thread = entry['id'], helper_tabs.verified_thread(entry)
    TASK_SEND_AT[pane] = time.monotonic()
    if not thread:
        return
    TASK_USER_AT[pane] = (thread, time.time())
    try:
        command = [paths.TMUX, 'display-message', '-p', '-t', pane, '#{pane_id}\t#{@tether_done}']
        shown = subprocess.run(command, capture_output=True, text=True, timeout=5)
        if shown.returncode == 0 and shown.stdout.rstrip('\n') == f'{pane}\t{thread}':
            task_tree.set_marks(pane, subprocess.run, done=None, done_at=None)
    except (OSError, subprocess.SubprocessError):
        pass  # The recorded user send still invalidates the mark.


AGENT_MESSAGE_PENDING = ('This Claude tab has not started its conversation yet, so Tether cannot mark a long message '
                         'as sent by an agent. Wait until the tab shows its conversation, then send again.')


def _claude_command(config, message):
    """B1343: a shell line, or a slash command whose name Claude accepts in this tab's folder: the documented commands
    and aliases, and the user, project and plugin commands and skills. Prose such as "/srv contains the reports." is a
    message. When the list cannot be read, a command-shaped name counts as a command, which keeps the plain paste."""
    text = message.lstrip()
    if text.startswith('!'):
        return True
    name = re.match(r'/([a-z][\w:.-]*)(?:\s|$)', text, re.I)
    if not name:
        return False
    try:
        listed = catalog.claude_catalog(agent_folder(config), config.get('transcript'), probe=False)['commands']
    except (OSError, ValueError, KeyError, TypeError):
        return True
    names = {alias.casefold() for item in listed for alias in [item.get('name') or '', *(item.get('aliases') or [])]}
    return name[1].casefold() in names


def send_text(config, message, state=None, *, held=False, user=False, exact=False, resume_check=None,
              on_sent=None, hold=None, expected_restore=None, clear=None):
    """The chat composer's guarded send to one pane. Returns 'submitted' on native confirmation, else 'queued' if the
    agent was working or 'submitted' if idle. Antigravity raises DeliveryUnknown if a prompt has no receipt.
    held: the caller already holds SEND_LOCK.
    exact: deliver an approved text without the composer's normalization or added context.
    on_sent: called while SEND_LOCK is still held, only when the terminal proved the delivery.
    clear: see submit_locked. Only the chat composer sets it, for a message from Mak."""
    if user and not held:  # outside SEND_LOCK: other tabs keep sending meanwhile
        ask_bridge.wait_applied(config, input_ready)
    if not state:
        with send_timing.phase('status'):
            state = live_status(config)['state']
    options = {key: value for key, value in (
        ('on_sent', on_sent), ('hold', hold), ('expected_restore', expected_restore), ('clear', clear),
    ) if value is not None}
    if not exact and config['agent'] == 'codex' and re.match(r'/ls(\s|$)', message.strip()):
        message = '!' + message.strip()[1:]   # Codex has no /ls; "!ls" runs it in the shell
    # Exact drafts read the transcript. A busy pane is still showing the current turn's output.
    wants_reply = (not exact and config['agent'] == 'codex' and not agy_acp.is_acp(config) and state != 'Working'
                   and terminal_replies.codex_local_command(message.strip()))
    if resume_check is None and not held:
        resume_check = _prepare_resume_message(message, preload=True)
    if held and resume_check is None and resume_targets(message)[0]:
        raise pane_transition.Conflict('Open the chat composer to resume a chat by id.')
    note = ''
    if not exact:
        # Record the note as told only after the send succeeds: a refused send keeps it for the retry (B1343).
        note = '' if message.strip().startswith(('/', '!')) else shell_log.folder_note(
            config['id'], agent_folder(config), record=False)
        message = note + message.strip()
    if wants_reply:
        with nullcontext() if held else SEND_LOCK:
            watch = terminal_replies.watch(config)  # before the starting screen: see terminal_replies.watch
            try:
                before = capture(config)
                mark = codex_rollout_mark(config.get('transcript'))
                delivery = submit_locked(message, config, user=user, reply_watch=watch, resume_check=resume_check,
                                         **options)
            except BaseException:
                terminal_replies.unwatch(config, watch)
                raise
        try:
            threading.Thread(target=terminal_replies.record, args=(config, before, capture),
                             kwargs={'mark': mark, 'watch': watch, 'command': message,
                                     'folder': lambda: codex_session_folder(config)}, daemon=True).start()
        except BaseException:
            terminal_replies.unwatch(config, watch)  # no recorder will release it
            raise
    elif not held and not exact and resume_check is None:
        delivery = submit(message, config, user=user, **options)
    else:
        with nullcontext() if held else SEND_LOCK:
            delivery = submit_locked(message, config, user=user, exact=exact, resume_check=resume_check, **options)
    if note:
        try:
            shell_log.folder_told(config['id'], agent_folder(config), note)
        except OSError:
            pass  # The agent has the message; the note may repeat once.
    return 'queued' if delivery == 'queued' or (state == 'Working' and delivery != 'submitted') else 'submitted'


AGENT_MESSAGE_POINTER = injected_prompts.AGENT_MESSAGE_POINTER  # a long agent-to-tab message sent as a file pointer (B1343)


def _agent_message_file(config, message):
    """B1343: (text, folder note) when an agent's message to a Claude tab goes as a file pointer, else None.
    Claude shows a long paste as "[Pasted text #N]" and can draw it too late to verify, so a long message goes to
    its own private file and Tether pastes and verifies a short pointer line. Codex and Antigravity keep the paste:
    their placeholder and scrolled-draft checks cover it. The decision counts what a paste would carry: the folder
    note, the message and any handoff wrapper."""
    if config.get('agent') != 'claude' or _claude_command(config, message):
        return None
    note = shell_log.folder_note(config['id'], agent_folder(config), record=False)
    text = note + message.strip()
    return (text, note) if needs_prompt_file(config, continuations.prepare(config, text)[0]) else None


def agent_send(config, message, state=None, *, resume_check=None, sender=None):
    """A coordinator's message to another tab: a long one goes to Claude as a file pointer, like agent_tab_cli send.
    A resume message keeps send_text and its resume check (B577). sender: the coordinator's name for the chat."""
    if resume_check is None and _agent_message_file(config, message) is not None:
        return review_send(config, message, state, held=True, agent_message=True, sender=sender)
    return send_text(config, message, state, held=True, resume_check=resume_check)


def review_send(config, message, state=None, *, receipt=False, held=False, ready=None, agent_message=False, sender=None):
    """Deliver a review around a quiet Claude draft, preserving ordinary send guards.
    agent_message: an agent's message to another tab (agent_tab_cli send); a long one goes to Claude as a file.
    sender: the sending tab's name, kept in the receipt so the chat can say who sent the long message (B1395)."""
    _require_writable(config)
    import spend_guard
    spend_guard.check_entry(config)
    config = dict(config, _review=True)
    # Reserve the screen across the stash, send, cleanup and restore.
    with ask_bridge.screen_reply(config), (nullcontext() if held else SEND_LOCK):
        if ready is not None and not ready():
            return None
        stashed = None
        delivery = None
        note = ''  # the folder note, recorded as told once the agent has it
        options = {'exact': True} if receipt else {}

        def prepare_draft():
            nonlocal stashed
            review_links.clear_unsent_request(config, message)
            if config.get('agent') == 'claude' and not agy_acp.is_acp(config):
                stashed = stash_quiet_draft(config)
                if stashed is not None:
                    options['expected_restore'] = stashed

        try:
            if receipt:
                note = shell_log.folder_note(config['id'], agent_folder(config), record=False)
                prompt = review_links.track_delivery(config, message, folder_note=note, prepare_draft=prepare_draft)
            elif agent_message and (pointer := _agent_message_file(config, message)):
                if not injected_prompts.keeps_receipts(config):
                    # Without a conversation there is no receipt, so the turn would read as Mak's after a restart.
                    raise RuntimeError(AGENT_MESSAGE_PENDING)
                text, note = pointer
                prompt = tracked_tether_delivery(config, text, AGENT_MESSAGE_POINTER, injected_prompts.AGENT_MESSAGE,
                                                 sender=sender, body=message.strip(), prepare_draft=prepare_draft,
                                                 keep_pasted=False)
                options['exact'] = True
            else:
                prepare_draft()
                prompt = nullcontext(message)
            with prompt as delivery:
                result = send_text(config, delivery, state, held=True, **options)
            if note:
                try:
                    shell_log.folder_told(config['id'], agent_folder(config), note)
                except OSError:
                    pass  # The agent has the message; the note may repeat once.
        except (DraftUnverified, UnconfirmedDelivery):
            raise
        except Exception as exc:
            if delivery is not None:
                try:
                    clear_unsent(config, delivery)  # sends no key to Antigravity (B1038)
                except (RuntimeError, OSError, subprocess.SubprocessError):
                    pass
            if stashed:
                try:
                    if not any(prompt_draft(config)):
                        verify(config)
                        subprocess.run([paths.TMUX, 'send-keys', '-t', config['id'], 'C-s'],
                                       check=True, capture_output=True, timeout=5)
                except (RuntimeError, OSError, subprocess.SubprocessError):
                    pass
            if (stashed or delivery is not None) and isinstance(exc, (OSError, subprocess.SubprocessError)):
                raise RuntimeError(with_unsent_note('Could not deliver the review message.', exc)) from exc
            raise
        if stashed:
            restore_check(config, stashed)
        return result


def finish_send():
    """B1688: a restart that lands between the paste and Enter leaves the text unsent in the tab's input box. Wait for the
    open sends, also the ones that wait for the lock (B1743), and keep the lock so that no other send starts before the
    process ends. Then hand the list of entered sends to the next server."""
    deadline = time.monotonic() + SEND_FINISH
    send_timing.wait_idle(SEND_FINISH)
    if SEND_LOCK.acquire(timeout=max(0, deadline - time.monotonic())):
        review_links.finish_deliveries(2)
        try:
            send_timing.save(paths.ENTERED_SENDS)
        except OSError as exc:
            logging.getLogger(__name__).warning('Could not save the entered sends: %s', exc)


def _task_stop_notice(config, task, body):
    """Use the normal Claude queue without disturbing a draft or a permission prompt."""
    title = task.get('title') or task.get('command') or task['kind']
    title = ' '.join(''.join(char if char.isprintable() else ' ' for char in title).split())[:80].rstrip()
    title = title.replace('"', "'") or task['kind']
    text = (f'[Tether] The user stopped background task "{title}" ({task["id"]}). '
            'Do not restart it or arm a new waiter for it unless the user asks.')
    try:
        with ask_bridge.screen_reply(config):
            if 'holdEpoch' in body:
                ask_bridge.pending.check_epoch(config['id'], body)
            state = fresh_status(config).get('state')
            if state not in ('Idle', 'Working'):
                raise RuntimeError('Claude is not at an idle prompt or able to queue a message.')
            with tracked_tether_delivery(config, text, '[Tether task stop]', injected_prompts.TASK_STOP) as wire:
                try:
                    delivery = send_text(config, wire, state, held=True, exact=True)
                except UnconfirmedDelivery:
                    raise  # Enter may have reached Claude.
                except (RuntimeError, ValueError, OSError, subprocess.SubprocessError):
                    try:
                        clear_unsent(config, wire)
                    except (RuntimeError, OSError, subprocess.SubprocessError):
                        pass
                    raise
        return {'notice': 'queued' if delivery == 'queued' else 'sent'}
    except DraftUnverified:
        return {'notice': 'not-sent', 'reason': 'Tether could not verify the stop notice before sending it.'}
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        reason = str(exc) if isinstance(exc, (RuntimeError, ValueError)) else 'Could not confirm delivery in the terminal.'
        return {'notice': 'not-sent', 'reason': reason}


def _stop_background_task(body):
    pane, thread = body.get('session'), body.get('thread')
    if not isinstance(pane, str) or not re.fullmatch(r'%[0-9]+', pane) or not isinstance(thread, str) or not thread:
        raise ValueError('Select a tab and its current conversation.')
    with SEND_LOCK:
        config = choose(pane, allow_stale=False)
        _check_tab_write(config, thread)
        if config['agent'] != 'claude':
            raise ValueError('Select a Claude conversation.')
        if thread != helper_tabs.verified_thread(config) or config.get('ambiguous') or not config.get('transcript'):
            raise pane_transition.Conflict(SEND_CONVERSATION_CHANGED)

        def check_identity():
            try:
                verify(config, identity_only=True)
            except ConversationChanged as exc:
                raise pane_transition.Conflict(str(exc)) from exc

        check_identity()
        task = body.get('task')
        result = live_state.stop_task(config, task, notify=partial(_task_stop_notice, config, body=body),
                                      check_identity=check_identity)
        # Claude records the signal as a failed exit. The list reads this record and shows Stopped.
        task_process.record(task_process.key(subagents._tasks_dir(config), task), confirmed=True)
        audit.record('task.stop', 'Stopped a background task', pane=pane, thread=thread, task=task,
                     notice=result['notice'])
        return result


@contextmanager
def ask_hold(pane, thread, ask_id, reason, *, due=False):
    """Hold the Attention lock while the ask is current, else raise RuntimeError(reason). A Teams answer makes its
    first paste under this hold, so no ask writer can change the ask between the check and the paste (B555).
    due: the ask must also be out of Later and not snoozed."""
    with attention.STORE.holding(pane, thread, ask_id, due=due) as current:
        if not current:
            raise RuntimeError(reason)
        yield


def teams_answer(text, item, *, classify=call_commands.classify, clock=time.time, zone=tether_zone.zone):
    """Apply a card command or deliver the answer through the broadcast guards."""
    ask_id = item.get('ask_id')
    if not ask_id:
        return {'result': 'failed', 'reason': 'This card is too old. Answer in Tether.'}
    pane, thread = item['pane'], item.get('thread')
    stale_reason = 'This card is for an older question. Answer in Tether.'
    stale_result = {'pane': pane, 'result': 'failed', 'reason': stale_reason}

    def current_ask():
        with attention.STORE.holding(pane, thread, ask_id) as current:
            return current

    hold = partial(ask_hold, pane, thread, ask_id, stale_reason)

    # Refuse an old card before the command model runs: an unsure or busy result would post a new reply box
    # for the old ask. The checks under SEND_LOCK below still catch a newer ask that arrives meanwhile.
    with SEND_LOCK:
        if not current_ask():
            return stale_result
    prefix = teams_replies.ANSWER_PREFIX
    if text.startswith(prefix):
        try:
            # A follow-up card asks its own question; the first card shows the ask's.
            question = item.get('question') or (attention.STORE.ask(pane, thread) or {}).get('next') or ''
            command = call_commands.interpret(text[len(prefix):], now=clock(), zone=zone(), classify=classify,
                                              question=question)
        except call_commands.BrainBusy:
            with SEND_LOCK:
                if not current_ask():
                    return stale_result
                return {'result': 'question', 'reason': "Tether is busy on a call. Reply again in a minute, "
                                                       "or 'send: <text>' to send it to the tab."}
        except call_commands.BrainDown:
            print('commands: brain down', file=sys.stderr)
        else:
            with SEND_LOCK:
                if not current_ask():
                    return stale_result
                if command.action != 'answer':
                    planner = PLANNER
                    settings = planner.settings() if planner is not None and command.action == 'stop_today' else {}
                    return {'pane': pane, **call_commands.execute(
                        command, item, planner=planner, attention=attention.STORE, settings=settings)}
            if command.answer_text is not None:
                if not command.answer_text:
                    return {'pane': pane, 'result': 'failed', 'reason': 'Enter an answer after the prefix.'}
                text = prefix + command.answer_text

    def send(entry, message, state):
        if not current_ask():
            raise RuntimeError(stale_reason)
        return send_text(entry, message, state, user=True, held=True, hold=hold)

    with SEND_LOCK:
        result = broadcast.deliver(text, [item], entries=current_sessions, status=live_status, send=send)['results'][0]
        if result['result'] in ('sent', 'sent_busy'):
            attention.STORE.clear(pane, thread, ask_id=ask_id)
        return stale_result if result.get('reason') == stale_reason else result


# Urgent Teams calls. The speech and intent models run in the loopback worker.
import briskbot_calls
import call_driver
import call_pin
import call_settings as CALL_SETTINGS
import urgent_call


def _call_log(event, **fields):
    print('Urgent call ' + json.dumps(dict(event=event, **fields)), file=sys.stderr, flush=True)


def _call_entry(pane, thread):
    return next((entry for entry in fresh_sessions() if entry['id'] == pane and entry.get('thread') == thread), None)


def _call_pane_state(pane, thread):
    entry = _call_entry(pane, thread)
    if entry is not None:
        return dict(entry, **live_status(entry), name=broadcast.title(entry), last_reply=last_reply(entry))
    return None


def _call_reply(pane, thread, ask_id, text):
    hold = partial(ask_hold, pane, thread, ask_id, 'The ask changed.', due=True)

    def send(entry, message, state):
        with hold():
            pass
        return send_text(entry, message, state, user=True, held=True, hold=hold)

    with SEND_LOCK:
        result = broadcast.deliver('[Answer from Teams call] ' + text, [{'pane': pane, 'thread': thread}],
                                   entries=fresh_sessions, status=live_status, send=send)['results'][0]
        if result['result'] in ('sent', 'sent_busy'):
            attention.STORE.clear(pane, thread, ask_id=ask_id)
        return result


def _call_approve(pane, thread, approval_id, action):
    with SEND_LOCK:
        entry = _call_entry(pane, thread)
        if (entry is None or not entry.get('writable') or entry.get('ambiguous')
                or push.quick_approval(live_status(entry).get('approval')) != approval_id):
            raise RuntimeError('The approval changed.')
        tab = broadcast.title(entry)

        def on_answer(answer):
            caption = 'Approved' if answer == 'approve' else 'Denied'
            audit.record('approval.' + answer, f'{caption} a permission prompt in {tab}',
                         tab=tab, action=answer, via='call', pane=pane, thread=thread)

        respond_approval(entry, approval_id, action, on_answer=on_answer)
        attention.STORE.clear(pane, thread)


def _call_summary(text):
    command = urgent_ping._config().get('command')
    if (not isinstance(command, list) or len(command) < 2
            or not all(isinstance(part, str) and part and '\0' not in part for part in command[:2])
            or Path(command[1]).name != 'post-update.py'):
        return
    argv = [*command[:2], 'Tether', text, '--space', 'dm', '--plain', '--force', '--topic', 'tether-call', '--no-collab']

    def post():
        try:
            result = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
            if result.returncode:
                _call_log('summary_failed', status=result.returncode)
        except (OSError, subprocess.SubprocessError) as exc:
            _call_log('summary_failed', error=type(exc).__name__)

    threading.Thread(target=post, daemon=True, name='urgent-call-summary').start()


PINS = call_pin.PinStore(paths.CALL_PIN, alert=urgent_ping.alert)
PLANNER = urgent_call.Planner(settings=CALL_SETTINGS.load, mark_opened=attention.STORE.mark_opened, log=_call_log)
DRIVER = call_driver.Driver(briskbot_calls.BriskBot(), call_driver.WorkerClient(), PLANNER, attention.STORE, PINS,
                            pane_state=_call_pane_state, send_reply=_call_reply, approve=_call_approve,
                            summary=_call_summary, log=_call_log)
PLANNER.place = DRIVER.place


def _start_calls():
    DRIVER.recover()
    urgent_call_api.configure(settings=CALL_SETTINGS, pins=PINS, planner=PLANNER, driver=DRIVER,
                              record=lambda kind, summary: audit.record(kind, summary))

    def tick():
        while True:
            try:
                with urgent_call_api.setup_lock:
                    now = time.time()
                    candidates = attention.STORE.call_candidates(now) if briskbot_calls.available() else []
                    PLANNER.tick(candidates, now=now)
            except Exception as exc:
                _call_log('tick_failed', error=type(exc).__name__)
            time.sleep(15)

    threading.Thread(target=tick, daemon=True, name='urgent-call-planner').start()


def broadcast_message(body, *, user=False):
    """POST /mobile/api/broadcast: one guarded broker for every multi-pane send (the Agents page and `tether broadcast`)."""
    def send(entry, text, state):
        with nullcontext() if user else _agent_delivery(entry):
            return send_text(entry, text, state, user=user)

    return broadcast.deliver(body.get('message'), body.get('panes'), via=body.get('via') or 'direct', master=body.get('master'), exclude=body.get('exclude'),
                             entries=current_sessions, status=live_status, send=send, cli=str(ROOT.parent / 'tether'))


DEFAULT_WINDOW = 150
MAX_WINDOW = 2000


def window_limit(query):
    try:
        return max(20, min(int(query.get('limit', [DEFAULT_WINDOW])[0]), MAX_WINDOW))
    except ValueError:
        return DEFAULT_WINDOW


def with_version(payload):
    """A frozen copy of the chat payload plus `version`, a short hash of it. A client that already shows this version
    passes it to the stream as `have`, and the stream answers `event: same` instead of sending the payload again (B63).
    The payload is serialized once: cached message objects can change in place while another thread reads them,
    so the version, the body sent and the delta base (B66) must all come from the same snapshot."""
    text = json.dumps(payload)
    frozen = json.loads(text)
    frozen['version'] = hashlib.sha1(text.encode()).hexdigest()[:20]
    return frozen


def chat_delta(old, new):
    """What changed from payload `old` to payload `new`, both with versions, for a stream that opted in (B66).
    The client applies it only to the screen that shows version `base`:
      set: top-level keys with a new value; unset: keys that went away;
      messages: new list = old[drop:drop + keep] + tail (absent when the list did not change).
    Values compare as JSON text: Python's == treats True and 1 as equal, the page does not."""
    delta = {'base': old['version'], 'version': new['version'], 'set': {}, 'unset': [key for key in old if key not in new]}
    before, after = old.get('messages'), new.get('messages')
    lists = isinstance(before, list) and isinstance(after, list)
    for key, value in new.items():
        if key == 'version' or (key == 'messages' and lists):
            continue
        if key not in old or json.dumps(old[key]) != json.dumps(value):
            delta['set'][key] = value
    if lists:
        was, now = [json.dumps(message) for message in before], [json.dumps(message) for message in after]
        if was != now:
            # The window slides: find where the new list starts in the old one, then how far the two agree.
            drop = was.index(now[0]) if now and now[0] in was else len(was)
            keep = 0
            while keep < len(now) and drop + keep < len(was) and was[drop + keep] == now[keep]:
                keep += 1
            delta['messages'] = {'drop': drop, 'keep': keep, 'tail': after[keep:]}
    return delta


# Mid-turn states: Claude still holds prompts sent meanwhile in its input queue.
QUEUE_STATES = ('Working', 'Approval', 'Input needed')
# A stale entry can show again after a backend restart clears this memory.
STALE_QUEUE = {}
STALE_QUEUE_LOCK = threading.Lock()
INPUT_DRAFT_AGENTS = {'claude': 'Claude', 'codex': 'Codex', 'antigravity': 'Antigravity'}
INPUT_DRAFT_SEEN = {}
INPUT_DRAFT_LOCK = threading.Lock()


def _draft_idle(state):
    return state['state'] == 'Idle' and not state.get('approval') and not state.get('attention')


def _forget_input_draft(pane):
    with INPUT_DRAFT_LOCK:
        INPUT_DRAFT_SEEN.pop(pane, None)


def _settled_input_draft(config, state, run, *, now=None):
    pane = config['id']
    # A Tether send pastes, checks and presses Enter under SEND_LOCK: skip a read that overlaps one. The poll never
    # takes the lock itself, so a slow capture cannot delay a send.
    if (config.get('sleeping') or not config.get('writable') or config['agent'] not in INPUT_DRAFT_AGENTS
            or config.get('agent_channel') == agy_acp.CHANNEL
            or not _draft_idle(state) or SEND_LOCK.locked()):
        _forget_input_draft(pane)
        return None
    try:
        draft = input_draft(config, run)
    except (OSError, subprocess.SubprocessError):
        draft = None  # A pane can close during the capture. Keep serving its chat.
    if draft is None or SEND_LOCK.locked():
        _forget_input_draft(pane)
        return None
    token = draft['token']
    sampled = (now or time.monotonic)()
    with INPUT_DRAFT_LOCK:
        previous, first = INPUT_DRAFT_SEEN.get(pane, (None, sampled))
        if token != previous:
            INPUT_DRAFT_SEEN.pop(pane, None)
            INPUT_DRAFT_SEEN[pane] = (token, sampled)
            if len(INPUT_DRAFT_SEEN) > 200:
                del INPUT_DRAFT_SEEN[next(iter(INPUT_DRAFT_SEEN))]
            return None
    if sampled - first >= 2.0:
        return dict(draft, text='\n'.join(draft['rows']))
    return None


def input_draft_action(config, action, token, run=subprocess.run, *, from_mak=True):
    """Read and act on a draft inside SEND_LOCK and screen_write."""
    if config.get('agent_channel') == agy_acp.CHANNEL:
        return 409, {'error': agy_acp.screen_write_refused(config)}
    name = INPUT_DRAFT_AGENTS.get(config['agent'])
    if not config.get('writable') or name is None:
        return 409, {'error': 'This session has no writable agent input box.'}
    if config['agent'] not in ('claude', 'codex'):
        return 409, {'error': f"Open the terminal to send or clear the text in {name}'s input box."}
    verify(config, run)
    draft = input_draft(config, run, strict=True)  # An unreadable screen raises: it is never "already empty".
    if draft is None:
        _forget_input_draft(config['id'])
        return 200, {'accepted': True, 'already': True}
    changed = {'error': f"The text in {name}'s input box changed. Check it and try again.", 'changed': True}
    if token != draft['token']:
        return 409, changed
    if not draft['complete']:
        return 409, {'error': f"Tether cannot read all of the text in {name}'s input box. Open the terminal to send it."}
    try:
        if action == 'send':
            if draft['command']:
                return 409, {'error': 'Open the terminal to run a command from the input box.'}
            if not _draft_idle(fresh_status(config)):
                raise InputDraftNotReady(config)
            with nullcontext() if from_mak else _agent_delivery(config, extra_unsent=(DraftChanged, InputDraftNotReady)):
                send_input_draft(config, draft['rows'], run)
            if from_mak:
                attention.STORE.clear(config['id'], config.get('thread'))
        else:
            terminal_clear_draft(config, run=run, input_token=token)
    except DraftChanged:
        return 409, changed
    _forget_input_draft(config['id'])
    verb = 'Sent' if action == 'send' else 'Cleared'
    audit.record('input_draft.' + action, f"{verb} the text in {name}'s input box",
                 pane=config['id'], thread=config.get('thread'))
    return 200, {'accepted': True}


def chat_payload(config, shell_mode=False, limit=DEFAULT_WINDOW, preview=False):
    """One chat view: the latest `limit` messages plus how many older ones were left out."""
    before = change_signature(config) if preview else None
    asleep = config.get('sleeping')
    shell = not asleep and config['agent'] == 'shell' and shell_mode
    read_codex_queue = not asleep and config['agent'] == 'codex' and not shell_mode and not agy_acp.is_acp(config)
    sampled = time.time() if config['agent'] == 'claude' else None
    screens = []
    if asleep or shell:
        state = {'state': 'Sleeping' if asleep else 'Shell', 'approval': None}
    else:
        status = read_screen_status(config, on_screen=screens.append if read_codex_queue else None)
        state = auto_resume.overlay(config, status)
    data = shell_snapshot(config) if shell else marked_snapshot(config)
    if not shell and isinstance(data.get('messages'), list):
        data = dict(data, messages=shell_log.merge(config['id'], data['messages']))
    if data.get('busy') and state['state'] == 'Idle':
        if config['agent'] == 'antigravity':
            data = dict(data, busy=False)  # the status already read agy's report and dropped a stale one (B1621)
        else:
            state['state'] = 'Working'
    if not asleep and agy_acp.is_acp(config):
        queued, taken = agy_acp.chat_queue(config)  # the host holds the queue, not the agent (B1930)
        data = dict(data, queued=queued, queue_taken=taken)
    elif config['agent'] == 'claude':
        transcript = config.get('transcript')
        queued = data.get('queued', ())
        if state['state'] not in QUEUE_STATES:
            # Claude drains its input queue when idle. A later enqueue can still appear in this snapshot.
            if state['state'] == 'Idle' and transcript:
                stale = set()
                for item in queued:
                    when = transcript_time(item.get('time'), require_timezone=True)
                    if when is not None and when < sampled:
                        stale.add(item['id'])
                with STALE_QUEUE_LOCK:
                    STALE_QUEUE[transcript] = stale
                    if len(STALE_QUEUE) > 200:
                        del STALE_QUEUE[next(iter(STALE_QUEUE))]
            queued = []
        else:
            stale = STALE_QUEUE.get(transcript, ()) if transcript else ()
            queued = [item for item in queued if item['id'] not in stale]
        data = dict(data, queued=queued[-50:])
    elif read_codex_queue:
        data = dict(data, queued=codex_queue.for_chat(config, screens[-1]) if screens else None)
    if not (config['agent'] == 'claude' and plan_menu(state.get('approval') or state.get('attention'))):
        data.pop('plan', None)
    if plan := (state.get('approval') or {}).get('plan'):  # a direct Codex tab sends its plan with the request
        data['plan'] = plan
    ask = data.pop('ask', None) if isinstance(data, dict) else None
    if ask and state.get('attention') and not state['attention'].get('options'):
        # The screen shows only the bottom of a tall question: show the whole question from the transcript.
        state = dict(state, attention=dict(state['attention'], ask=ask))
    data = continuations.decorate(config, data)
    early, messages = split_archived(data)
    earlier = len(early) + max(0, len(messages) - limit) if isinstance(messages, list) else 0
    dropped = data.pop('dropped', 0) if isinstance(data, dict) else 0
    data.pop('archive', None)
    if earlier:
        data = dict(data, messages=messages[-limit:])
    result = dict(data, earlier=earlier + dropped, limit=limit, max_limit=MAX_WINDOW, started=thread_started.started(sleep_state.read_entry(config)), **state)
    if (draft := _settled_input_draft(config, state, subprocess.run)) is not None:
        result['inputDraft'] = draft
    owner, started = config.get('owner_pid'), config.get('process_start')
    if result.get('writable') and result.get('agent') != 'shell' and owner and started:
        # The placeholder also identifies this process after its first thread id arrives.
        result['pending_thread'] = agents.pending_thread(owner, started)
    if config['agent'] == 'claude' and state['state'] == 'Working' and not agy_acp.is_acp(config):
        text = None
        try:
            screen, width = reply_preview.sample(config)
            bang = bang_run.extract(screen)
            if bang is not None:
                result['bang'] = bang
            if preview:
                text = reply_preview.extract(screen, width, messages or [])
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            text = None
        # Do not pair an old transcript snapshot with a block that just committed.
        if text and before == change_signature(config):
            result['preview'] = {'text': text}
    return result


def split_archived(data):
    """(rows that belong among the archived ones, the rest). Saved notices, shell results and continued history
    are placed by time. Those from before the first transcript row in memory land in front of it, but the
    archived rows (history.keep_tail) come between them."""
    messages = data.get('messages')
    if not data.get('archive') or not isinstance(messages, list):
        return [], messages
    first = next((at for at, row in enumerate(messages) if str(row.get('id'))[:1].isdigit()), len(messages))
    return messages[:first], messages[first:]


OLDER_PAGE = 60
OLDER_CHARS = 200_000  # a page of very long messages stops here, so every page stays quick on a phone link


def chat_parts(config, data):
    """The chat rows of a decorated snapshot in parts: one per packed chunk (history.keep_tail), oldest first, then the
    rows in memory. Returns (ids, rows): ids(at) is cheap, rows(at) unpacks part `at`. Part len(archive) is the rows in memory."""
    archive = data.get('archive') or []
    early, recent = split_archived(data)
    starts, placed = [], [[] for _ in archive]
    for chunk in archive:
        starts.append(max(activity.stamp(chunk[1]), starts[-1] if starts else 0))
    for row in early:
        placed[max(0, bisect.bisect_right(starts, activity.stamp(row.get('time'))) - 1)].append(row)
    entry = sleep_state.read_entry(config)

    def ids(at):
        return [row.get('id') for row in recent] if at == len(archive) else [*archive[at][0].split('\n'), *(row.get('id') for row in placed[at])]

    def rows(at):
        if at == len(archive):
            return recent
        return activity.insert_by_time(injected_prompts.mark(entry, history.unpack(archive[at])), placed[at])
    return ids, rows


def older_payload(config, thread, before, limit=OLDER_PAGE, until=None):
    """The page of chat rows just before the row with id `before`, in the order chat_payload shows them (B1931).
    A page has at most `limit` rows and about OLDER_CHARS of text.
    With `until`, every row back to that id and a few before it. `earlier` counts the rows before the page.
    None when the chat shows another conversation or no longer has the row: the client then starts over."""
    data = marked_snapshot(config, screen=False)
    if not isinstance(data.get('messages'), list) or (data.get('thread') or None) != (thread or None):
        return None
    data = continuations.decorate(config, dict(data, messages=shell_log.merge(config['id'], data['messages'])))
    archive = data.get('archive') or []
    ids, rows = chat_parts(config, data)

    def index(messages, identifier):
        return next((at for at, row in enumerate(messages) if row.get('id') == identifier), None)
    at = next((at for at in range(len(archive), -1, -1) if before in ids(at)), None)
    if at is None:
        return None
    page = rows(at)
    page = page[:index(page, before)]
    while at and (len(page) < limit if until is None else index(page, until) is None):
        at -= 1
        page = rows(at) + page
    if until is None:
        start, size = max(0, len(page) - limit), 0
        for place in range(len(page) - 1, start - 1, -1):
            size += len(page[place].get('text') or '')
            if size > OLDER_CHARS:
                start = min(place + 1, len(page) - 1)  # at least one row
                break
    elif (start := index(page, until)) is None:
        return None
    else:
        start = max(0, start - 10)
    return {'messages': page[start:], 'earlier': start + sum(len(ids(part)) for part in range(at)), 'thread': data.get('thread')}


def find_messages(messages, query, limit=60):
    """Messages whose text holds every word of the query (any case), newest first. `from_end` is the chat window
    needed to show the message (1 = the newest), so the UI can load it and scroll to it."""
    words = query.lower().split()
    if not words or not isinstance(messages, list):
        return {'matches': [], 'total': 0}
    found = []
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message.get('source') == injected_prompts.UNKNOWN_RECEIPT:
            continue  # Search labels results by speaker.
        text = str(message.get('text') or '')
        lower = text.lower()
        if all(word in lower for word in words):
            at = lower.find(words[0])
            start = max(0, at - 60)
            snippet = ' '.join(text[start:at + len(words[0]) + 120].split())
            match = {'id': message.get('id'), 'role': message.get('role'), 'kind': message.get('kind'), 'time': message.get('time'),
                     'from_end': len(messages) - index, 'snippet': ('…' if start else '') + snippet}
            if message.get('source') == 'tether':
                match['source'] = 'tether'
            found.append(match)
    return {'matches': found[:limit], 'total': len(found)}


def search_payload(config, query, shell_mode=False):
    shell = not config.get('sleeping') and config['agent'] == 'shell' and shell_mode
    data = shell_snapshot(config) if shell else marked_snapshot(config)
    messages = data.get('messages')
    if not shell and isinstance(messages, list):
        messages = shell_log.merge(config['id'], messages)
        data = continuations.decorate(config, dict(data, messages=messages))
        messages = data['messages']
        if data.get('archive'):  # rows packed away by history.keep_tail are searched too; a pick opens them through older (B1940)
            _, rows = chat_parts(config, data)
            messages = [row for at in range(len(data['archive']) + 1) for row in rows(at)]
    result = dict(find_messages(messages, query), max_limit=MAX_WINDOW)
    if config.get('sleeping'):
        result.update(writable=False, sleeping=sleep_state.public(config))
    return result


def change_signature(config):
    """Cheap fingerprint of everything a chat view is built from: history file and agent status file; no tmux subprocess."""
    asleep = config.get('sleeping')
    config = sleep_state.read_entry(config)
    parts = []
    for path in (config.get('transcript'), config.get('registry')):
        try:
            info = os.stat(path)
            parts.append((info.st_ino, info.st_mtime_ns, info.st_size))
        except (OSError, TypeError):
            parts.append(None)
    # sample_epoch also applies a release that is due, so an open stream sends the new epoch without a status read.
    epoch = ask_bridge.pending.sample_epoch(config) if config.get('agent') == 'claude' and not asleep else None
    acp_sig = None
    if config.get('agent_channel') == agy_acp.CHANNEL and not asleep:
        sess = agy_acp.POOL.connect(config['id'], expected_instance=config.get('acp_instance'))
        if sess is not None:
            snap = sess.snapshot()
            acp_sig = (snap.get('instance'), snap.get('state'), snap.get('seq'),
                       tuple(p.get('approval_id') for p in snap.get('pending', [])),
                       tuple((e.get('id'), e.get('held'), e.get('unsure')) for e in agy_acp.queue_entries(snap)),
                       tuple(snap.get('taken') or ()))  # B1942: a message queued and taken back between two checks
    return (*parts, injected_prompts.revision(config), epoch, asleep, acp_sig)


CHAT_UI_ROOT = Path(os.environ.get('TMUX_CHAT_DIST', str(Path(__file__).resolve().parent.parent / 'ui' / 'dist')))
CHAT_UI_TYPES = {'.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.png': 'image/png',
                 '.json': 'application/json', '.webmanifest': 'application/manifest+json', '.ico': 'image/x-icon', '.woff2': 'font/woff2',
                 '.wasm': 'application/wasm', '.mjs': 'text/javascript', '.onnx': 'application/octet-stream'}
CHAT_UI_TEXT_TYPES = {'.html', '.js', '.mjs', '.css', '.svg', '.json', '.webmanifest'}
CHAT_UI_GZIP_CACHE = {}
CHAT_UI_GZIP_LOCK = threading.Lock()
CHAT_UI_GZIP_LIMIT = 64 * 1024 * 1024
# Text bodies of at least GZIP_MIN bytes go out gzip-compressed when the client accepts it:
# API JSON is 4-6x smaller, which matters on a phone link. Only same-origin requests get gzip
# (Sec-Fetch-Site same-origin or none, or no header from curl and CLI clients). Tailscale-identity
# and proxy sign-in work without the SameSite=Strict cookie, so a cross-site page could otherwise
# send signed-in requests that reflect its input (files/search q) and time compressed sizes (BREACH).
# 'same-site' is not trusted: sibling hosts under the tailnet domain are other machines.
GZIP_SITES = (None, 'same-origin', 'none')
GZIP_TYPES = {'application/json', 'application/manifest+json', 'image/svg+xml',
              'text/html', 'text/javascript', 'text/css', 'text/plain', 'text/markdown'}
GZIP_MIN = 1024


def accepts_gzip(header, coding='gzip'):
    """True when an Accept-Encoding header allows `coding` (gzip by default), by name or through '*', with q > 0."""
    encodings = {}
    for token in (header or '').split(','):
        encoding, *parameters = token.split(';')
        quality = 1.0
        for parameter in parameters:
            name, separator, value = parameter.strip().partition('=')
            if name.lower() == 'q':
                try:
                    quality = float(value) if separator else 0.0
                except ValueError:
                    quality = 0.0
        encodings[encoding.strip().lower()] = quality
    return 0 < encodings.get(coding, encodings.get('*', 0)) <= 1


def _command_sessions(*, current=False):
    """Live session rows for Command Center routing and identity checks."""
    entries = current_sessions() if current else sessions()
    out = []
    for row in session_rows(entries):
        item = dict(row)
        if 'holdEpoch' in item and 'hold_epoch' not in item:
            item['hold_epoch'] = item['holdEpoch']
        out.append(item)
    return out


def _command_send(live_entry, message, expected=None):
    """Deliver a Command Center message to one verified tab, preserving any existing terminal draft."""
    if not isinstance(live_entry, dict):
        raise ValueError('Select a valid tab.')
    if not isinstance(message, str) or not message.strip():
        raise ValueError('Enter a message first.')
    pane = live_entry.get('id')
    if not isinstance(pane, str) or not re.fullmatch(r'%[0-9]+', pane):
        raise ValueError('Select a valid tab.')
    expected_map = expected if isinstance(expected, dict) else {}
    expected_thread = expected_map.get('thread') if expected_map.get('thread') is not None else live_entry.get('thread')
    expected_hold_epoch = expected_map.get('hold_epoch')
    if expected_hold_epoch is None:
        expected_hold_epoch = expected_map.get('holdEpoch')
    try:
        resume_check = _prepare_resume_message(message, preload=True)
    except pane_transition.Conflict as exc:
        raise write_auth.StaleTarget(str(exc)) from exc
    with SEND_LOCK:
        try:
            config = choose(pane, allow_stale=False)
        except ValueError as exc:
            raise write_auth.StaleTarget(f'Tab {pane} has ended. Reload and try again.') from exc
        try:
            _check_tab_write(config, expected_thread)
        except pane_transition.Conflict as exc:
            raise write_auth.StaleTarget(str(exc)) from exc
        if expected_thread != config.get('thread'):
            raise write_auth.StaleTarget(SEND_CONVERSATION_CHANGED)
        if not config.get('writable') or config.get('agent') == 'shell':
            raise RuntimeError('Messaging is unavailable for this session.')
        try:
            with ask_bridge.screen_reply(config):
                if config.get('agent') == 'claude' and (
                    ask_bridge.enabled() or expected_hold_epoch is not None or ask_bridge.pending.held(config['id'])
                ):
                    epoch_body = {'holdEpoch': expected_hold_epoch} if expected_hold_epoch is not None else {}
                    ask_bridge.pending.check_epoch(config['id'], epoch_body)
                delivery = send_text(config, message, user=True, held=True, resume_check=resume_check)
        except DeliveryUnknown:
            raise
        except ConversationChanged as exc:
            raise write_auth.StaleTarget(with_unsent_note(SEND_CONVERSATION_CHANGED, exc)) from exc
        except (pane_transition.Conflict, ask_bridge.HoldConflict, agy_acp.HostStale,
                ScreenPromptChanged, OpenTabToAnswer, TrustCardOpen) as exc:
            raise write_auth.StaleTarget(str(exc)) from exc
        except subprocess.SubprocessError as exc:
            raise RuntimeError(with_unsent_note(
                'Could not confirm delivery. Check the terminal before retrying.', exc)) from exc
    attention.STORE.clear(config['id'], config.get('thread'))
    return {'accepted': True, 'delivery': delivery, 'status': 'queued' if delivery == 'queued' else 'sent'}


def _command_approval(live_entry, body, expected=None):
    """Answer a non-showWhole permission prompt from Command Center, bound to its live approval_id."""
    if not isinstance(live_entry, dict):
        raise ValueError('Select a valid tab.')
    if not isinstance(body, str) or not body.strip():
        raise ValueError('Reply approve/yes or deny/no to answer this permission prompt.')
    token = re.sub(r'[.!]+$', '', body.strip()).strip().casefold()
    if token in ('yes', 'approve', 'allow'):
        action = 'approve'
    elif token in ('no', 'deny'):
        action = 'reject'
    else:
        raise ValueError('Reply approve/yes or deny/no, or open the Answer card to respond to this permission prompt.')
    pane = live_entry.get('id')
    if not isinstance(pane, str) or not re.fullmatch(r'%[0-9]+', pane):
        raise ValueError('Select a valid tab.')
    if command_router._is_show_whole_approval(live_entry):
        raise write_auth.StaleTarget('Open the Answer card to review and respond to this permission prompt.')
    expected_map = expected if isinstance(expected, dict) else {}
    expected_thread = expected_map.get('thread') if expected_map.get('thread') is not None else live_entry.get('thread')
    expected_hold_epoch = expected_map.get('hold_epoch')
    if expected_hold_epoch is None:
        expected_hold_epoch = expected_map.get('holdEpoch')
    live_approval_id = command_router._approval_id(live_entry)
    expected_approval_id = expected_map.get('approval_id')
    if expected_approval_id is None:
        expected_approval_id = live_approval_id
    if not isinstance(expected_approval_id, str) or not expected_approval_id:
        raise write_auth.StaleTarget('This permission prompt changed. Open the Answer card to review and respond.')
    if live_approval_id is not None and live_approval_id != expected_approval_id:
        raise write_auth.StaleTarget('This permission prompt changed. Reload and review it again.')
    with SEND_LOCK:
        try:
            config = choose(pane, allow_stale=False)
        except ValueError as exc:
            raise write_auth.StaleTarget(f'Tab {pane} has ended. Reload and try again.') from exc
        try:
            _check_tab_write(config, expected_thread)
        except pane_transition.Conflict as exc:
            raise write_auth.StaleTarget(str(exc)) from exc
        if expected_thread != config.get('thread'):
            raise write_auth.StaleTarget(SEND_CONVERSATION_CHANGED)
        if not config.get('writable') or config.get('agent') == 'shell':
            raise RuntimeError('Approvals are unavailable for this session.')
        if config.get('agent_channel') == agy_acp.CHANNEL:
            raise write_auth.StaleTarget('Open the Answer card to review and respond to this permission prompt.')
        try:
            with ask_bridge.screen_reply(config):
                if config.get('agent') == 'claude' and (
                    ask_bridge.enabled() or expected_hold_epoch is not None or ask_bridge.pending.held(config['id'])
                ):
                    epoch_body = {'holdEpoch': expected_hold_epoch} if expected_hold_epoch is not None else {}
                    ask_bridge.pending.check_epoch(config['id'], epoch_body)
                live = live_status(config)
                approval_card = live.get('approval') if isinstance(live, dict) else None
                if not isinstance(approval_card, dict) or not approval_card.get('id'):
                    raise write_auth.StaleTarget('This permission prompt is no longer waiting.')
                if approval_card.get('showWhole'):
                    raise write_auth.StaleTarget('Open the Answer card to review and respond to this permission prompt.')
                if approval_card.get('actionable') is False:
                    raise write_auth.StaleTarget('Open the Answer card to review and respond to this permission prompt.')
                if approval_card.get('id') != expected_approval_id:
                    raise write_auth.StaleTarget('This permission prompt changed. Reload and review it again.')
                tab = delegate.source_title(config, fallback=config['id'])

                def answer_record(answered):
                    kind = 'approval.approve' if answered == 'approve' else 'approval.deny'
                    summary = 'Approved' if answered == 'approve' else 'Denied'
                    audit.record(kind, f'{summary} a permission prompt in {tab}', tab=tab, action=answered)

                respond_approval(config, expected_approval_id, action, on_answer=answer_record)
        except write_auth.StaleTarget:
            raise
        except ConversationChanged as exc:
            raise write_auth.StaleTarget(with_unsent_note(SEND_CONVERSATION_CHANGED, exc)) from exc
        except (pane_transition.Conflict, ask_bridge.HoldConflict, agy_acp.HostStale,
                ScreenPromptChanged, OpenTabToAnswer, TrustCardOpen) as exc:
            raise write_auth.StaleTarget(str(exc)) from exc
        except subprocess.SubprocessError as exc:
            raise RuntimeError('Could not confirm approval delivery. Check the terminal before retrying.') from exc
    attention.STORE.clear(config['id'], config.get('thread'))
    return {'accepted': True, 'action': action, 'approval_id': expected_approval_id, 'status': 'answered'}


def _command_ask_action(live_entry, action):
    """Apply a Command Center handled/later queue action bound to one live tab and ask."""
    if action not in ('handled', 'later'):
        raise ValueError('Unknown queue action.')
    pane = live_entry.get('id')
    if not isinstance(pane, str) or not re.fullmatch(r'%[0-9]+', pane):
        raise ValueError('Select a valid tab.')
    expected_thread = live_entry.get('thread')
    ask = live_entry.get('ask')
    ask_id = ask.get('id') if isinstance(ask, dict) else live_entry.get('ask_id')
    # No SEND_LOCK: this types nothing. The attention store checks the thread and the ask under its own lock.
    try:
        config = choose(pane, allow_stale=False)
    except ValueError as exc:
        raise write_auth.StaleTarget('That tab has ended. Reload the list.') from exc
    try:
        _check_tab_write(config, expected_thread)
    except pane_transition.Conflict as exc:
        raise write_auth.StaleTarget(str(exc)) from exc
    if (expected_thread or None) != (config.get('thread') or None):
        raise write_auth.StaleTarget('This tab changed conversations. Reload it and try again.')
    try:
        result = attention.STORE.act(pane, expected_thread, action, ask_id=ask_id)
    except attention.AttentionError as exc:
        raise RuntimeError(str(exc)) from exc
    if result is False:
        raise write_auth.StaleTarget('This ask changed. Reload and try again.')
    return {'ask': result if action != 'handled' and result else None, 'waiting': len(attention.STORE.waiting())}


def _command_start(project, body, op_id=None):
    """Start a new agent tab from Command Center in a matching session or General/Triage."""
    req_id = (
        op_id
        if isinstance(op_id, str) and quick_tab.REQUEST.fullmatch(op_id)
        else secrets.token_urlsafe(12)
    )
    proj = project.strip() if isinstance(project, str) else ''
    proj_cf = proj.casefold()
    with pane_write():
        entries = current_sessions()
        all_groups = quick_groups()
        matched = None
        if proj_cf and proj_cf != 'all':
            matched = next(
                (
                    entry for entry in entries
                    if quick_tab.usable(entry)
                    and quick_tab.session_name(entry).casefold() == proj_cf
                ),
                None,
            )
        if matched is not None:
            start_body = {
                'request': req_id,
                'session': matched['tmux_session'],
                'group': '',
                'message': body,
            }
        else:
            start_body = {
                'request': req_id,
                'default': True,
                'message': body,
            }
        return QUICK_STARTER.start(start_body, entries, all_groups, agent_folder)


def _post_approval_rules(handler):
    """Parse POST /mobile/api/approval-rules and bind passkey verification to its exact payload."""
    try:
        size = int(handler.headers.get('Content-Length', '0') or 0)
    except (TypeError, ValueError):
        handler.respond(400, {'error': 'Invalid request.'})
        return
    if size <= 0:
        handler.respond(400, {'error': 'Invalid request.'})
        return
    if size > approval_rules.MAX_BYTES:
        handler.close_connection = True
        handler.respond(413, {'error': 'Request is too large.'})
        return
    raw = handler.rfile.read(size)
    if len(raw) != size:
        handler.respond(400, {'error': 'Incomplete request.'})
        return
    try:
        body = json.loads(raw.decode('utf-8'))
    except (ValueError, UnicodeError, RecursionError):
        handler.respond(400, {'error': 'Invalid JSON body.'})
        return
    if not isinstance(body, dict):
        handler.respond(400, {'error': 'Send a JSON object.'})
        return
    approval_rules.post(handler, require_passkey=approval_rules.passkey_checker(body), body=body)


def chat_image(source, config, query, key):
    """A picture from the transcript, or its small copy (size=small). source: tool_details.image or message_image."""
    where = query.get(key, [''])[0], int(query.get('n', ['0'])[0])
    if query.get('size') == ['small']:
        return tool_details.small_image(config, source, *where)
    return source(config, *where)


def small_file(path, kind):
    """The small copy of a picture file for the chat, or None: the caller then sends the file itself."""
    if not kind.startswith('image/'):
        return None
    try:
        with open(path, 'rb') as stream:
            st = os.fstat(stream.fileno())
            if st.st_size > files.IMAGE_LIMIT:
                return None
            name = file_thumbs.name_of(path, st, file_thumbs.CHAT_SIDE)
            return file_thumbs.get(name, file_thumbs.CHAT_SIDE, lambda: stream.read(files.IMAGE_LIMIT + 1))
    except OSError:
        return None


def connection_closed(connection):
    """True after a write or read on this socket failed because the other side closed it: it has no peer now."""
    try:
        connection.getpeername()
    except OSError:
        return True
    return False


class TetherHTTPServer(ThreadingHTTPServer):
    request_queue_size = 128  # the default of 5 refuses connections when many pages reload at once

    def handle_error(self, request, client_address):
        # A browser that left is normal. A lost connection to anything else keeps its traceback.
        if not (isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)) and connection_closed(request)):
            super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    timeout = 60  # a client that stalls mid-request must not hold a thread forever

    def parse_request(self):
        # Check Host before any route runs, for every method and both extra listeners (B1066: DNS rebinding).
        if not super().parse_request():
            return False
        # A header parse defect leaves only the fields before it, so a second Host could hide after it.
        status = 400 if self.headers.defects else auth.host_status(self.headers.get_all('Host', []))
        if status is None:
            return True
        data = (b'Tether does not answer this host name. To reach Tether through your own domain, add the name to '
                b'MOBILE_TMUX_ALLOWED_HOSTS and restart Tether.\n' if status == 403 else b'Bad request headers.\n')
        self.close_connection = True
        self.send_response(status)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Connection', 'close')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(data)
        return False

    def browser_left(self):
        """True when the error in hand is this browser's closed connection, not a lost tmux, agent or proxy pipe."""
        return (isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError))
                and connection_closed(self.connection))

    def respond(self, status, body, content_type='application/json', cache='no-store', headers=None):
        if status >= 500 and self.browser_left():
            self.close_connection = True
            return
        data = body if isinstance(body, bytes) else body.encode() if isinstance(body, str) else json.dumps(body).encode()
        if (self.command in ('POST', 'DELETE') and status < 300 and self.path.split('?', 1)[0] in TMUX_WRITES
                and not getattr(self, 'keep_sessions', False)):
            forget_sessions()
        headers = dict(headers or {})
        if self.command in ('POST', 'DELETE') and self.path != command_history.FRIDAY_PATH:
            try:
                undo_api.note_start(self.path.split('?', 1)[0], status, body)
                headers.update(undo_api.headers(status))  # the page offers Undo for the step this request made
            except (OSError, ValueError, subprocess.SubprocessError):
                pass  # undo must never break the answer
        if content_type in GZIP_TYPES and 'Content-Encoding' not in headers and status not in (204, 304):
            headers.setdefault('Vary', 'Accept-Encoding, Sec-Fetch-Site')
            request = getattr(self, 'headers', None) or {}
            if (len(data) >= GZIP_MIN and request.get('Sec-Fetch-Site') in GZIP_SITES
                    and accepts_gzip(request.get('Accept-Encoding'))):
                data = gzip.compress(data, compresslevel=6, mtime=0)
                headers['Content-Encoding'] = 'gzip'
        if (timing := send_timing.header()) is not None:
            headers['Server-Timing'] = timing
        self.send_response(status)
        self.send_header('Content-Type', content_type + '; charset=utf-8')
        if status != 304:  # a 304 may only repeat the 200's length (RFC 9110 8.6), so it sends none
            self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', cache)
        self.send_header('X-Content-Type-Options', 'nosniff')
        for name, value in headers.items():
            self.send_header(name, value)
        try:
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True  # the browser left: the work is done and no error answer can reach it

    def send_file(self, path, kind):
        """A media file with Range support, so a phone video can seek without loading the whole file."""
        size = path.stat().st_size
        try:
            span = media_files.byte_range(self.headers.get('Range'), size)
        except ValueError:
            self.send_response(416)
            self.send_header('Content-Range', 'bytes */%d' % size)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        start, end = span or (0, size - 1)
        self.send_response(206 if span else 200)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(max(0, end - start + 1)))
        self.send_header('Accept-Ranges', 'bytes')
        if span:
            self.send_header('Content-Range', 'bytes %d-%d/%d' % (start, end, size))
        self.send_header('Cache-Control', 'private, no-cache')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Disposition', files.disposition(path.name) if kind == media_files.DOWNLOAD else 'inline')
        if kind == media_files.TEXT:
            self.send_header('Content-Security-Policy', 'sandbox')
        self.end_headers()
        with open(path, 'rb') as stream:
            stream.seek(start)
            left = end - start + 1
            try:
                while left > 0 and (chunk := stream.read(min(left, 262144))):
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):  # the player stopped or seeked
                pass

    def stream_chat(self, identifier, shell_mode, limit=DEFAULT_WINDOW, lifetime=600, preview=False, have='', deltas=False):
        """Server-sent events: push a fresh chat payload whenever something the chat view depends on changes.
        have: the version the client already shows. When the first payload has that version, send `event: same`.
        deltas: after the first event, send `event: delta` (see chat_delta) when it is shorter than the payload."""
        config = choose(identifier)
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Accel-Buffering', 'no')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Connection', 'close')
        # One gzip stream per connection, flushed after each event: repeated keys and messages compress
        # well across events, and a sync flush hands each event to the client at once (B62).
        packer = None
        if accepts_gzip(self.headers.get('Accept-Encoding')) and self.headers.get('Sec-Fetch-Site') in GZIP_SITES:
            packer = zlib.compressobj(6, zlib.DEFLATED, 31)
            self.send_header('Content-Encoding', 'gzip')
        self.send_header('Vary', 'Accept-Encoding, Sec-Fetch-Site')
        self.end_headers()
        self.close_connection = True

        def send(data):
            self.wfile.write(packer.compress(data) + packer.flush(zlib.Z_SYNC_FLUSH) if packer else data)
        watched = config.get('id')
        watch_chat(watched, 1)
        started = discovered = full = wrote = time.monotonic()
        signature = last_body = last_payload = screen = None
        sampled = 0.0
        working = False
        try:
            send(b'retry: 2000\n\n')
            while time.monotonic() - started < lifetime:
                now = time.monotonic()
                try:
                    if now - discovered >= 2:
                        config, discovered = choose(identifier), now
                    current = change_signature(config)
                    screen_changed = False
                    if now - sampled >= (.3 if working else 1):
                        if config.get('sleeping'):
                            latest = None
                        else:
                            sampler = preview and working and config['agent'] == 'claude' and not agy_acp.is_acp(config)
                            latest = reply_preview.sample(config)[0] if sampler else capture(config)
                        screen_changed, screen, sampled = latest != screen, latest, now
                    if current != signature or screen_changed or now - full >= 5:
                        signature, full = current, now
                        payload = chat_payload(config, shell_mode, limit, preview=True) if preview else chat_payload(config, shell_mode, limit)
                        working = payload.get('state') == 'Working'
                        payload = with_version(payload)  # one frozen snapshot: version, body and delta base agree
                        body = json.dumps(payload)
                        if body != last_body:
                            sent = payload if deltas else None
                            if last_body is None and have and payload['version'] == have:
                                event = 'event: same\ndata: ' + json.dumps({'version': have})
                            else:
                                event = 'data: ' + body
                                if last_payload is not None:
                                    change = json.dumps(chat_delta(last_payload, sent))
                                    if len(change) < len(body):
                                        event = 'event: delta\ndata: ' + change
                            last_body, last_payload = body, sent
                            send((event + '\n\n').encode())
                            wrote = now
                except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError) as exc:
                    if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
                        raise
                    send(b'event: unavailable\ndata: {}\n\n')
                    wrote = now
                    time.sleep(1)
                if now - wrote >= KEEPALIVE:  # a named event: the page counts it as proof the stream is alive (comments are invisible to it)
                    send(b'event: idle\ndata: {}\n\n')
                    wrote = now
                self.wfile.flush()
                time.sleep(.1)  # stat is cheap; pane reads have a separate bounded cadence
            if packer:  # end the gzip stream so the client sees a clean close, not a cut one
                self.wfile.write(packer.flush())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return
        finally:
            watch_chat(watched, -1)

    def deny(self):
        """Answer and return True when the request is not signed in."""
        if (command_history.FRIDAY_HEADER in self.headers
                and self.path.split('?', 1)[0] in (command_history.PATH, command_history.DELETE_PATH,
                                                  command_history.COUNT_PATH,
                                                  write_auth.RECEIPT_PATH, write_auth.RECORD_PATH,
                                                  command_router.ROUTE_PATH, command_router.EXECUTE_PATH,
                                                  command_auto.PATH, factory_goals.PATH, captain.PATH, captain_tab.PATH, captain_tab.OPEN_PATH,
                                                  approval_rules.PATH,
                                                  '/mobile/api/message', friday_notes.TARGET_PATH)):
            self.respond(403, {'error': 'Friday access refused.'})
            return True
        if auth.signed_in(self.headers.get('Cookie')) or auth.tailscale_signed_in(self):
            return False
        if self.command == 'GET' and not self.path.startswith('/mobile/api/'):
            self.send_response(302)
            self.send_header('Location', '/mobile/login')
            self.send_header('Content-Length', '0')
            self.end_headers()
        else:
            self.respond(401, {'error': 'Sign in required.'})
        return True

    def login(self, error=''):
        self.respond(200 if not error else 401, auth.LOGIN_PAGE.replace('__ERROR__', error), 'text/html')

    def do_login(self):
        if not auth.same_origin(self.headers.get('Origin', ''), self.headers.get('Host', '')):
            self.respond(403, {'error': 'Reload the page and try again.'})
            return
        try:
            size = int(self.headers.get('Content-Length', '0') or 0)
        except ValueError:
            size = 0
        if not 0 < size <= 1024:
            self.respond(400, {'error': 'Invalid request.'})
            return
        candidate = parse_qs(self.rfile.read(size).decode('utf-8', 'ignore')).get('token', [''])[0]
        outcome = auth.attempt(auth.client_id(self.client_address[0], self.headers.get('X-Forwarded-For')), candidate)
        if outcome == 'ok':
            secure = self.headers.get('X-Forwarded-Proto') == 'https' or self.headers.get('Origin', '').startswith('https://')
            self.send_response(303)
            self.send_header('Set-Cookie', auth.cookie_header(secure))
            self.send_header('Location', '/chat/')  # the tmux-chat UI is the default; the old UI stays at /mobile/chat/
            self.send_header('Content-Length', '0')
            self.end_headers()
        else:
            self.login('Too many attempts. Try again in a few minutes.' if outcome == 'blocked' else 'That token is not right.')

    def proxy_terminal(self):
        """Pass /terminal/live/ (ttyd, the full interactive terminal) through to the local ttyd, WebSocket included, after sign-in."""
        origin = self.headers.get('Origin')
        if origin and not auth.same_origin(origin, self.headers.get('Host', '')):
            self.respond(403, {'error': 'Reload the page and try again.'})
            return
        try:
            upstream = socket.create_connection(('127.0.0.1', TTYD_PORT), timeout=5)
        except OSError:
            self.respond(503, {'error': 'The live terminal is not running. Start ttyd (see the README) to use Interact.'})
            return
        upgrading = 'upgrade' in self.headers.get('Connection', '').lower()
        lines = ['%s %s HTTP/1.1' % (self.command, self.path)]
        lines += ['%s: %s' % (key, value) for key, value in self.headers.items()
                  if key.lower() not in ('cookie', 'connection') or (key.lower() == 'connection' and upgrading)]
        if not upgrading:
            lines.append('Connection: close')
        self.pipe_upstream(upstream, lines)

    def proxy_browser_live(self, container):
        """Pass /browser/live/ (the Selkies client of the panel browser, WebSocket included) to the container's
        Unix socket. Only BrowserLiveOriginHandler calls this, on its own port: the container sends the page, so it
        must not share an origin with Tether's pages and APIs. Tether's cookie and identity headers stay here; the
        container's own password is added instead. live_head() filters the container's response headers."""
        origin = self.headers.get('Origin')
        if origin and not auth.same_origin(origin, self.headers.get('Host', '')):
            self.respond(403, {'error': 'Reload the page and try again.'})
            return
        secret = container.web_auth() if container is not None else None
        if secret is None:
            self.live_wait('The panel browser is not running.')
            return
        upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        upstream.settimeout(5)
        try:
            upstream.connect(str(container.web_sock))
        except OSError:
            upstream.close()
            self.live_wait('The panel browser is starting.')
            return
        upgrading = 'upgrade' in self.headers.get('Connection', '').lower()
        lines = ['%s %s HTTP/1.1' % (self.command, self.path)]
        lines += ['%s: %s' % (key, value) for key, value in self.headers.items()
                  if key.lower() not in ('cookie', 'authorization', 'connection', 'tailscale-user-login',
                                         'tailscale-user-name', 'tailscale-user-profile-pic')
                  or (key.lower() == 'connection' and upgrading)]
        lines.append('Authorization: ' + secret)
        if not upgrading:
            lines.append('Connection: close')  # one response per connection, so live_head() sees every head
        if self.pipe_upstream(upstream, lines, response_head=self.live_head) is False:
            self.live_wait('The panel browser is starting.')  # Selkies accepted but did not answer yet

    def live_head(self, head, upgraded=False):
        """The container's response head without headers that act on Tether's site, and with Tether's own frame rule.
        Cookies and Clear-Site-Data reach the whole host (all ports), so they could sign the person out or plant a
        cookie. pipe_upstream already refused malformed heads (strict_response_code), so each line is one header."""
        lines = head.decode('latin-1').split('\r\n')
        kept = [lines[0]] + [line for line in lines[1:] if line and line[0] not in ' \t' and ':' in line
                             and line.split(':', 1)[0].strip().lower() not in LIVE_DROPPED_HEADERS
                             and (upgraded or line.split(':', 1)[0].strip().lower() not in ('connection', 'keep-alive'))]
        if not upgraded:
            kept.append('Connection: close')  # one answer per connection: pipe_upstream stops reading the client
        kept.append('Content-Security-Policy: frame-ancestors ' + live_ancestors(self.headers.get('Host', '')))
        return ('\r\n'.join(kept) + '\r\n\r\n').encode('latin-1')

    def live_wait(self, text):
        """503 for the live view. The panel's frame shows this page, which loads the view again after 2 s."""
        if self.command != 'GET' or 'upgrade' in self.headers.get('Connection', '').lower():
            self.respond(503, {'error': text})
            return
        page = ('<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="2">'
                '<meta name="viewport" content="width=device-width">'
                '<style>body{margin:0;display:grid;place-items:center;height:100vh;font:13.5px system-ui,sans-serif;'
                'color:#6b6b6b;background:#fff}@media(prefers-color-scheme:dark){body{color:#a3a3a3;background:#1a1a1a}}'
                '</style><p role="status">%s Trying again…</p>' % html.escape(text))
        self.respond(503, page, 'text/html')

    def pipe_upstream(self, upstream, lines, body=False, response_head=None):
        """Relay an HTTP request and then pipe bytes, including WebSocket frames. response_head(head, upgraded) -> bytes,
        when given, rewrites the final response head (status line and headers, without the blank line)."""
        with upstream:
            upstream.sendall(('\r\n'.join(lines) + '\r\n\r\n').encode())
            if body:
                # Headers may prefetch body bytes into rfile. Drain them before raw recv.
                try:
                    if self.headers.get('Transfer-Encoding', '').lower() == 'chunked':
                        while True:
                            line = self.rfile.readline(8192)
                            size = int(line.split(b';', 1)[0], 16)
                            if size < 0 or not line.endswith(b'\r\n'):
                                return
                            upstream.sendall(line)
                            if size == 0:
                                while True:
                                    line = self.rfile.readline(8192)
                                    if not line or not line.endswith(b'\r\n'):
                                        return
                                    upstream.sendall(line)
                                    if line == b'\r\n':
                                        break
                                break
                            left = size + 2
                            while left:
                                data = self.rfile.read(min(left, 65536))
                                if not data:
                                    return
                                upstream.sendall(data)
                                left -= len(data)
                    else:
                        left = int(self.headers.get('Content-Length', '0'))
                        if left < 0:
                            return
                        while left:
                            data = self.rfile.read(min(left, 65536))
                            if not data:
                                return
                            upstream.sendall(data)
                            left -= len(data)
                except (ValueError, OSError):
                    return
            pair = {self.connection: upstream, upstream: self.connection}
            if response_head is not None:
                # Interim 1xx heads (100, 103) are dropped, so no header hides behind them. Only a 101 switch keeps
                # the client's side open; otherwise the answer flows one way and the client connection closes, so
                # the container cannot answer a later request on a reused connection with unfiltered headers.
                # The client connection carries one answer only. Returns False when no head came (closed, too
                # big or too slow) and nothing was sent, so the caller can answer.
                self.close_connection = True
                data = b''
                try:
                    upstream.settimeout(30)
                    while True:
                        while b'\r\n\r\n' not in data:
                            chunk = upstream.recv(65536)
                            if not chunk or len(data) + len(chunk) > 65536:
                                return False
                            data += chunk
                        head, data = data.split(b'\r\n\r\n', 1)
                        code = strict_response_code(head)
                        if code is None:
                            self.respond(502, {'error': 'The browser container sent a malformed answer.'})
                            return True
                        if not (100 <= code < 200 and code != 101):
                            break
                except OSError:
                    return False
                upgraded = code == 101
                try:
                    self.connection.sendall(response_head(head, upgraded) + data)
                except OSError:
                    return True
                if not upgraded:
                    pair = {upstream: self.connection}
            upstream.settimeout(None)
            try:
                while True:
                    ready, _, _ = select.select(list(pair), [], [], 600)
                    if not ready:
                        return
                    for source in ready:
                        data = source.recv(65536)
                        if not data:
                            return
                        pair[source].sendall(data)
            except OSError:
                return

    def proxy_office(self):
        config = office_addon.load()
        if config is None:
            self.respond(404, {'error': 'The Office editor add-on is not installed.', 'code': 'office-off'})
            return
        origin = self.headers.get('Origin')
        if origin and not auth.same_origin(origin, self.headers.get('Host', '')):
            self.respond(403, {'error': 'Reload the page and try again.'})
            return
        target = urlsplit(config['url'])
        try:
            upstream = socket.create_connection((target.hostname, target.port), timeout=5)
        except OSError:
            self.respond(503, {'error': 'The Office editor is not running.'})
            return
        lines = office_addon.office_upstream_head(self.command, self.path, self.headers, self.client_address[0])
        self.pipe_upstream(upstream, lines, body=True)

    def serve_chat_ui(self, path):
        """Serve the Tether UI from CHAT_UI_ROOT; API requests still need the sign-in cookie."""
        opened = re.fullmatch(r'/chat/open/(\d{1,9})/?', path)
        if opened:
            # B25: urgent pings link here, not to /chat/?session=. Chrome on Android only brings a running app to the
            # front when the link sits in the same folder as the open page; a link in its own folder makes it load.
            self.send_response(302)
            self.send_header('Location', '/chat/?session=%25' + opened.group(1))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        root = CHAT_UI_ROOT.resolve()
        target = (root / unquote(path[len('/chat/'):])).resolve()
        if root not in target.parents and target != root:
            self.respond(404, {'error': 'Not found'})
            return
        if not target.is_file():
            if root / 'assets' in (target, *target.parents):  # an old page asks for a file of an older build
                self.respond(404, {'error': 'Not found'})
                return
            target = root / 'index.html'  # single-page app: unknown paths load the app
        if not target.is_file():
            self.respond(404, {'error': 'The chat UI is not built yet.'})
            return
        kind = CHAT_UI_TYPES.get(target.suffix, 'application/octet-stream')
        cache = 'max-age=31536000, immutable' if target.parent.name == 'assets' else 'no-cache'
        if target.parent == root:
            try:
                named = app_identity.serve(target.name, target)
            except (OSError, ValueError):
                named = None  # a file the recolour cannot read goes out as built
            if named is not None:
                self.respond(200, named, kind, cache)
                return
        headers = {'Vary': 'Accept-Encoding'} if target.suffix in CHAT_UI_TEXT_TYPES else {}
        accept = self.headers.get('Accept-Encoding')
        brotli = target.with_name(target.name + '.br')
        # B26: the build writes .br files next to hashed assets (vite.config.ts). Brotli is about 20% smaller than
        # gzip for JS. Only hashed assets: the .br file is made from the same build, so it cannot go stale.
        if (target.suffix in CHAT_UI_TEXT_TYPES and target.parent.name == 'assets' and brotli.is_file()
                and accepts_gzip(accept, 'br')):
            data = brotli.read_bytes()
            headers['Content-Encoding'] = 'br'
        elif (target.suffix in CHAT_UI_TEXT_TYPES and accepts_gzip(accept)
                and target.stat().st_size >= GZIP_MIN):
            with CHAT_UI_GZIP_LOCK:
                info = target.stat()
                key = (target.resolve(), info.st_mtime_ns, info.st_size)
                data = CHAT_UI_GZIP_CACHE.get(key)
                if data is None:
                    data = gzip.compress(target.read_bytes(), compresslevel=6, mtime=0)
                    if sum(map(len, CHAT_UI_GZIP_CACHE.values())) + len(data) > CHAT_UI_GZIP_LIMIT:
                        CHAT_UI_GZIP_CACHE.clear()
                    if len(data) <= CHAT_UI_GZIP_LIMIT:
                        CHAT_UI_GZIP_CACHE[key] = data
            headers['Content-Encoding'] = 'gzip'
        else:
            data = target.read_bytes()
        self.respond(200, data, kind, cache, headers=headers)

    def do_GET(self):
        path = self.path.split('?', 1)[0]
        if path == mac_browser.PREFIX + 'connect':
            mac_browser.upgrade(self)
            return
        if path in ('/chat/v2', '/mobile/ui') or path.startswith('/chat/v2/'):  # old addresses of the removed v2 page
            query = urlsplit(self.path).query  # ?session= opens the same chat
            self.send_response(302)
            self.send_header('Location', '/chat/' + ('?' + query if query else ''))
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if path in ('/chat', '/', '/mobile', '/mobile/'):  # old home-screen icons open /mobile/: send them to the new UI
            self.send_response(301)
            self.send_header('Location', '/chat/')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if path.startswith('/chat/'):
            self.serve_chat_ui(path)
            return
        if path.startswith(previews.PREFIX):  # the link's token is the key: a sandboxed page sends no cookie
            previews.serve(self)
            return
        if path.startswith('/terminal/live/'):
            if not self.deny() and not answer_gate.gate(self, path=path):
                self.proxy_terminal()
            return
        if path == '/mobile/login':
            if auth.tailscale_signed_in(self):
                self.send_response(302)  # already signed in by Tailscale: skip the token page
                self.send_header('Location', '/chat/')
                self.send_header('Content-Length', '0')
                self.end_headers()
            else:
                self.login()
            return
        if path == friday_notes.FRIDAY_TARGET:
            friday_notes.friday_target(self, draft_runtime=friday_draft_runtime, close_refusal=friday_close_refusal)
            return
        if path == friday_think.FRIDAY_GRANT:
            friday_think.friday_grant(self, runtime_factory=friday_draft_runtime)
            return
        if path == friday_ask.STATUS_PATH:
            friday_ask.serve(self, runtime_factory=friday_draft_runtime)
            return
        if path not in ('/mobile/manifest.webmanifest', '/mobile/icon-192.png', '/mobile/icon-512.png', '/mobile/apple-touch-icon.png') and self.deny():
            return
        try:
            if path in ('/mobile/terminal/', '/mobile/terminal'):
                self.respond(200, TERMINAL_ASSETS['html'], 'text/html')
            elif path == '/mobile/termius.js':
                self.respond(200, TERMINAL_ASSETS['js'], 'text/javascript')
            elif path == '/mobile/terminal-ime.js':
                self.respond(200, TERMINAL_IME_JS, 'text/javascript')
            elif path in ('/mobile/chat/', '/mobile/chat'):
                self.respond(200, UI_ASSETS['index.html'], 'text/html')
            elif path == '/mobile/app.js':
                self.respond(200, UI_ASSETS['app.js'], 'text/javascript')
            elif path.startswith('/mobile/vendor/') and '/mobile/' + path.rsplit('/', 1)[1] in STATIC_ASSETS:
                self.respond(200, STATIC_ASSETS['/mobile/' + path.rsplit('/', 1)[1]], 'text/javascript', 'max-age=86400')
            elif path == '/mobile/sw.js':  # no cache: browsers must see service-worker updates
                self.respond(200, STATIC_ASSETS[path], 'text/javascript')
            elif path == '/mobile/manifest.webmanifest':
                self.respond(200, STATIC_ASSETS[path], 'application/manifest+json', 'max-age=86400')
            elif path in ('/mobile/icon-192.png', '/mobile/icon-512.png', '/mobile/apple-touch-icon.png'):
                self.respond(200, STATIC_ASSETS[path], 'image/png', 'max-age=86400')
            elif path.startswith('/mobile/api/icon/') and path.endswith('.svg'):
                svg = pane_icons.read(path[len('/mobile/api/icon/'):-4])
                self.respond(200, svg, 'image/svg+xml', 'max-age=300') if svg else self.respond(404, {'error': 'No such icon.'})
            elif path == '/mobile/api/shortcuts':
                self.respond(200, {'shortcuts': shortcuts.load()})
            elif path == '/mobile/api/prefs':
                with prefs_sync.LOCK:
                    saved = prefs_sync.load()
                    saved['zone'] = tether_zone.name()
                saved['prefs'].setdefault('task_auto_close', False)
                self.respond(200, saved)
            elif path == task_tree_api.PLAN:
                pane = parse_qs(urlsplit(self.path).query).get('pane', [None])[0]
                task_tree_api.get(self, pane, live_task_tree)
            elif path == undo_api.PATH:
                undo_api.get(self, undo_env(), SEND_LOCK)
            elif path == command_history.PATH:
                command_history.get(self)
            elif command_auto.handles(path):
                command_auto.get(self)
            elif path == write_auth.RECEIPT_PATH:
                write_auth.get_receipt_http(self)
            elif factory_goals.handles(path):
                factory_goals.get(self)
            elif captain.handles(path):
                captain.get(self)
            elif path == '/mobile/api/auto-resume':
                self.respond(200, auto_resume.notice())
            elif path == '/mobile/api/codex-provider':
                self.respond(200, codex_provider.status())
            elif path == antigravity_provider.PATH:
                payload = antigravity_provider.status()
                warning = antigravity_account_warning()
                if warning:
                    payload = dict(payload, account_warning=warning)
                self.respond(200, payload)
            elif path == '/mobile/api/update': self.respond(200, updates.payload())
            elif path == '/mobile/api/dev-preview':
                # For the preview drawer: the dev servers to pick from, and a hint for a preview that is open.
                try:
                    found = dev_previews.PREVIEWS.servers()
                except dev_previews.Refused:
                    found = []
                try:
                    used = dev_previews.PREVIEWS.assignments()
                except dev_previews.Refused:
                    used = {'assigned': [], 'free': 0}
                self.respond(200, dict(used, servers=found, previews=dev_previews.PREVIEWS.state()))
            elif path == '/mobile/api/host':
                self.respond(200, {'name': socket.gethostname().split('.')[0], 'resources': host_stats.enabled(), 'terminal': TTYD_PORT > 0, 'office': office_addon.enabled()})
            elif path == '/mobile/api/office/copy':
                if not office_addon.enabled():
                    self.respond(404, {'error': 'The Office editor add-on is not installed.', 'code': 'office-off'})
                else:
                    key = parse_qs(urlsplit(self.path).query).get('key', [''])[0]
                    self.respond(200, {'copy': office_addon.copy_for(key)})
            elif path == '/mobile/api/host-stats':
                result = host_stats.payload()
                self.respond(200, result) if result is not None else self.respond(404, {'error': 'Host resources are disabled.'})
            elif path == host_stats.GROUP_PATH:
                if not host_stats.enabled():
                    self.respond(404, {'error': 'Host resources are disabled.'})
                else:
                    group_id = parse_qs(urlsplit(self.path).query).get('id', [''])[0]
                    try:
                        self.respond(200, host_stats.group_detail(group_id))
                    except host_stats.UnknownGroup as exc:
                        self.respond(404, {'error': str(exc)})
            elif path == '/mobile/api/foundry-spend':
                self.respond(200, foundry_spend.report(codex_provider.status()['model']))
            elif path in ('/mobile/api/catalog', '/mobile/api/files'):
                query = parse_qs(urlsplit(self.path).query)
                config = choose(query.get('session', [None])[0])
                folder = tab_folder(config)
                if path == '/mobile/api/catalog':
                    # New task asks what another agent has in this tab's folder. The transcript belongs to the tab's own agent.
                    agent = query.get('agent', [config['agent']])[0]
                    if agent not in (config['agent'], 'claude', 'codex', 'antigravity'):
                        self.respond(400, {'error': 'Choose Claude, Codex or Antigravity.'})
                        return
                    self.respond(200, catalog.catalog(agent, folder, config.get('transcript') if agent == config['agent'] else None))
                else:
                    self.respond(200, {'files': catalog.find_files(folder, query.get('q', [''])[0][:200])})
            elif path == '/mobile/api/footer':
                config = choose(parse_qs(urlsplit(self.path).query).get('session', [None])[0])
                pane = config.get('id') if config['agent'] == 'claude' else None
                epoch = ask_bridge.pending.sample_epoch(config) if pane is not None else None
                screen_read_at = time.time()  # before capture: hooks during the read still win
                stamp = screen_stamp(config) if pane is not None else None
                direct = agy_acp.is_acp(config)
                screen = capture(config, styled=True) if config['agent'] == 'claude' and not direct else ''
                result = (agy_acp.footer_info(config) if direct
                          else footer.parse(screen) if config['agent'] == 'claude' else {})
                if config['agent'] == 'antigravity':
                    if not direct:
                        mode = None
                        if config.get('writable'):
                            try:
                                screen_mode = footer.antigravity_mode_screen(capture(config, styled=True))
                                if screen_mode.get('observed') and screen_mode.get('mode'):
                                    mode = screen_mode['mode']
                            except (RuntimeError, OSError, subprocess.SubprocessError):
                                pass
                        mode = mode or antigravity.active_mode(config)
                        result = {'mode': mode} if mode else {}
                if config['agent'] == 'codex' and direct and config.get('transcript'):
                    # The live mode and model come from the connection, and context and limits from the rollout.
                    state = history.read(config['transcript'], codex_state, codex_consume, with_offset=True)
                    result = {**codex_footer(config, codex_metrics(config, state['usage'], state['model'], state.get('effort', ''),
                                                                   state.get('credits'), tier=state.get('tier', ''))), **result}
                    if state['busy'] and isinstance(started := state.get('busy_since'), (int, float)) and started <= time.time():
                        result['spinner'] = {'verb': 'Working…', 'detail': claude_hooks.elapsed(started, time.time())}
                elif config['agent'] == 'codex' and not direct and not config.get('ambiguous'):
                    state = history.read(config['transcript'], codex_state, codex_consume, with_offset=True)
                    result = codex_footer(config, codex_metrics(config, state['usage'], state['model'], state.get('effort', ''),
                                                                state.get('credits'), tier=state.get('tier', '')))
                    live = claude_hooks.codex_live(config)
                    now = time.time()
                    working = live is not None and live['busy'] and not live['waiting']
                    if live is not None:
                        result.update(spinner=None, running=None)
                    if working and live['tool']:
                        tool = live['tool']
                        result['running'] = {'title': tool['title'], 'command': tool['command'],
                                             'elapsed': claude_hooks.elapsed(tool['started'], now)}
                    # The rollout's task_started is the turn start: a mid-turn prompt resets the hook's clock.
                    # Before the rollout writes it, the live hook's start is the best value.
                    if (state['busy'] and live is None) or working:
                        started = state.get('busy_since') if state['busy'] else None
                        if started is None and working:
                            started = live['started']
                        if isinstance(started, (int, float)) and started <= now:
                            result['spinner'] = {'verb': 'Working…', 'detail': claude_hooks.elapsed(started, now)}
                if config['agent'] == 'claude' and not config.get('ambiguous'):
                    metrics = agents.claude_metrics(config.get('thread'))
                    result = claude_hooks.overlay(config, result, screen_read_at=screen_read_at, metrics=metrics)
                    result['heads_up'] = footer.card_note(result.get('heads_up'), config.get('thread'), screen=screen)
                    if ask_bridge.pending.has_request(config):
                        result['heads_up'] = None
                    result['model'] = agents.claude_model(config.get('thread'), metrics=metrics)
                    result['advisor'] = claude_advisor.tab_state(claude_advisor.pane_mark(config.get('id')), result['model'])
                if epoch is not None:
                    result['holdEpoch'] = epoch
                if card := result.get('heads_up'):
                    kind, binding = screen_key_prompt(config, screen, heads_up=True)
                    if kind == 'heads-up' and screen_stamp(config) == stamp:
                        card.update(binding)
                self.respond(200, result)
            elif path == '/mobile/api/shell-output':
                query = parse_qs(urlsplit(self.path).query)
                config = choose(query.get('session', [None])[0])
                try:
                    self.respond(200, live_state.shell_output(config.get('thread') if config['agent'] == 'claude' else None, query.get('task', [None])[0]))
                except ValueError as exc:
                    self.respond(400, {'error': str(exc)})
            elif path == '/mobile/api/live':
                config = choose(parse_qs(urlsplit(self.path).query).get('session', [None])[0])
                if config['agent'] == 'claude':
                    result = dict(live_state.for_thread(config.get('thread')), thread=config.get('thread'))
                    if config.get('id'):
                        result['holdEpoch'] = ask_bridge.pending.sample_epoch(config)
                else:
                    result = {'goal': live_state.codex_goal(config), 'tasks': []}
                self.respond(200, result)
            elif path == '/mobile/api/accounts':
                try:
                    self.respond(200, saved_accounts.snapshot())
                except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
                    self.respond(502, {'error': str(exc) if isinstance(exc, RuntimeError) else 'Could not read saved accounts.'})
            elif path == '/mobile/api/login/state':
                try:
                    self.respond(200, login_flow.runner.state(parse_qs(urlsplit(self.path).query).get('agent', [None])[0]))
                except ValueError as exc:
                    self.respond(400, {'error': str(exc)})
            elif path == '/mobile/api/usage':
                live = parse_qs(urlsplit(self.path).query).get('live') == ['1']
                self.respond(200, usage_summary(live_age=30 if live else None))
            elif path == '/mobile/api/history/hidden':
                hidden = chat_hidden.load()
                index = history.all_chats()
                by_key = {chat['agent'] + ':' + chat['id']: chat for chat in index}
                directories = {}
                for chat in index:
                    folder = home_path(chat['cwd'])
                    directories[folder] = directories.get(folder, 0) + 1
                dirs = [{'dir': folder, 'count': directories.get(folder, 0)} for folder, _ in
                        sorted(hidden['dirs'].items(), key=lambda item: item[1], reverse=True)]
                chats = []
                for key, _ in sorted(hidden['chats'].items(), key=lambda item: item[1], reverse=True):
                    chat = by_key.get(key)
                    if chat is not None:
                        chats.append(dict(id=chat['id'], agent=chat['agent'], title=chat['title'],
                                          dir=home_path(chat['cwd']) or None, time=chat['time']))
                    if len(chats) == 200:
                        break
                self.respond(200, {'temporary': hidden['temporary'],
                                   'temporaryCount': sum(chat_hidden.is_temporary(chat['cwd']) for chat in index),
                                   'dirs': dirs, 'chats': chats})
            elif path == '/mobile/api/history':
                query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                try:
                    limit = int(query.get('limit', [30])[0])
                    if not 1 <= limit <= 100:
                        raise ValueError('Invalid limit.')
                except ValueError:
                    self.respond(400, {'error': 'Use a limit from 1 to 100.'})
                    return
                try:
                    offset = int(query.get('offset', [0])[0])
                    if offset < 0:
                        raise ValueError('Invalid offset.')
                except ValueError:
                    self.respond(400, {'error': 'Use an offset of 0 or more.'})
                    return
                agent = query.get('agent', ['all'])[0]
                state = query.get('state', ['all'])[0]
                if agent not in ('all', 'claude', 'codex') or state not in ('all', 'open', 'closed'):
                    self.respond(400, {'error': 'Use agent all, claude, or codex and state all, open, or closed.'})
                    return
                live = {chat: entry['id'] for entry in sessions() if (chat := sleep_state.identity(entry))[1]}
                index = history.all_chats()
                hidden = chat_hidden.load()
                hidden_count = (sum(chat['agent'] + ':' + chat['id'] in hidden['chats'] for chat in index)
                                + len(hidden['dirs']) + (hidden['temporary'] == 'hidden'
                                and any(chat_hidden.is_temporary(chat['cwd']) for chat in index)))
                index = [chat for chat in index if (chat['agent'], chat['id']) in live or not (
                    chat['agent'] + ':' + chat['id'] in hidden['chats']
                    or home_path(chat['cwd']) in hidden['dirs']
                    or hidden['temporary'] == 'hidden' and chat_hidden.is_temporary(chat['cwd']))]
                filters = dict(q=query.get('q', [''])[0][:200], state=state, live=live, display_dir=home_path)
                directory = query.get('dir', [None])[0]
                matches = history.search_chats(index, agent=agent, dir=directory, **filters)
                count_matches = history.search_chats(index, dir=directory, **filters)
                counts = {'all': len(count_matches),
                          'claude': sum(chat['agent'] == 'claude' for chat in count_matches),
                          'codex': sum(chat['agent'] == 'codex' for chat in count_matches)}
                directories = {}
                temporary_dirs = set()
                for chat in history.search_chats(index, agent=agent, **filters):
                    folder = home_path(chat['cwd'])
                    if folder:
                        directories[folder] = directories.get(folder, 0) + 1
                        if chat_hidden.is_temporary(chat['cwd']):
                            temporary_dirs.add(folder)
                dirs = [{'dir': folder, 'count': count, 'temporary': folder in temporary_dirs} for folder, count in
                        sorted(directories.items(), key=lambda item: (-item[1], item[0]))]
                chats = [dict(id=chat['id'], agent=chat['agent'], title=chat['title'],
                              dir=home_path(chat['cwd']) or None, time=chat['time'],
                              live=(chat['agent'], chat['id']) in live, pane=live.get((chat['agent'], chat['id'])))
                         for chat in matches[offset:offset + limit]]
                self.respond(200, {'chats': chats, 'total': len(matches),
                                   'next': offset + limit if offset + limit < len(matches) else None,
                                   'counts': counts, 'dirs': dirs, 'temporary': hidden['temporary'],
                                   'hiddenCount': hidden_count})
            elif path == '/mobile/api/push/config':
                self.respond(200, {'supported': push.available(), 'publicKey': push.vapid_keys()[1] if push.available() else None, 'muted': push.muted(), 'levels': push.pane_levels(), 'delivery': push.delivery_settings()})
            elif path == '/mobile/api/search':
                query = parse_qs(urlsplit(self.path).query)
                config = choose(query.get('session', [None])[0])
                self.respond(200, search_payload(config, query.get('q', [''])[0][:200], query.get('mode') == ['shell']))
            elif path == '/mobile/api/file':
                query = parse_qs(urlsplit(self.path).query)
                config = choose(query.get('session', [None])[0])
                try:
                    found, kind = media_files.resolve(query.get('path', [''])[0], tab_folder(config))
                except ValueError as exc:
                    self.respond(404, {'error': str(exc)})
                    return
                if query.get('size') == ['small'] and (data := small_file(found, kind)):
                    # An upload's name has a random id, so that file never changes. Any other file can.
                    fixed = found.is_relative_to(uploads.ROOT.resolve())
                    self.respond(200, data, 'image/webp', 'private, max-age=86400' if fixed else 'no-store')
                    return
                self.send_file(found, kind)
            elif path == '/mobile/api/worktree-info':
                query = parse_qs(urlsplit(self.path).query)
                try:
                    if 'session' in query:
                        folder = agent_folder(choose(query['session'][0]))
                        folder = folder if folder and os.path.isdir(folder) else str(paths.HOME)
                    else:
                        folder = prefs_sync.session_folder()
                    repo = worktrees.info(folder)
                except ValueError:
                    repo = None
                self.respond(200, {'repo': True, 'base': home_path(repo['base'])} if repo else {'repo': False})
            elif path in ('/mobile/api/repo/changes', '/mobile/api/repo/diff', '/mobile/api/repo/tree'):
                # The Changes and Files side panels. folder: the panel's folder (~/x); without it, the tab's own folder.
                query = parse_qs(urlsplit(self.path).query)
                folder = query.get('folder', [''])[0] or tab_folder(choose(query.get('session', [None])[0]))
                try:
                    if path == '/mobile/api/repo/changes':
                        self.respond(200, repo_panel.changes(folder))
                    elif path == '/mobile/api/repo/diff':
                        self.respond(200, repo_panel.diff(folder, query.get('repo', ['.'])[0], query.get('path', [''])[0]))
                    else:
                        self.respond(200, repo_panel.listing(folder, query.get('path', [''])[0]))
                except ValueError as exc:
                    self.respond(404, {'error': str(exc)})
            elif path.startswith(files.PREFIX):
                files.serve_get(self, path, files_sessions)
            elif path == '/mobile/api/tool-image':
                query = parse_qs(urlsplit(self.path).query)
                config = choose(query.get('session', [None])[0])
                try:
                    kind, data = chat_image(tool_details.image, sleep_state.read_entry(config), query, 'id')
                except ValueError as exc:
                    self.respond(404, {'error': str(exc)})
                    return
                # The image of a finished tool call never changes; the browser may keep it.
                self.respond(200, data, kind, 'private, max-age=86400')
            elif path == '/mobile/api/message-image':
                query = parse_qs(urlsplit(self.path).query)
                config = choose(query.get('session', [None])[0])
                try:
                    kind, data = chat_image(tool_details.message_image, sleep_state.read_entry(config), query, 'key')
                except ValueError as exc:
                    self.respond(404, {'error': str(exc)})
                    return
                self.respond(200, data, kind, 'private, max-age=86400')
            elif path == '/mobile/api/tool':
                query = parse_qs(urlsplit(self.path).query)
                config = choose(query.get('session', [None])[0])
                self.respond(200, tool_details.lookup(sleep_state.read_entry(config), query.get('id', [''])[0]))
            elif path == factory.PATH:
                query = parse_qs(urlsplit(self.path).query)
                days = factory.parse_days(query.get('days', [None])[0])
                live_entries = sessions()
                live_ids = {entry['id'] for entry in live_entries}
                self.respond(200, factory.payload(
                    live_entries, tab_folder, FACTORY_READERS, days=days,
                    stalls=stall_watch.WATCH.snapshot(live_ids),
                    collisions=collision_radar.RADAR.public(live_ids)['collisions'],
                ))
            elif path == collision_radar.PATH:
                live_ids = {entry['id'] for entry in sessions()}
                self.respond(200, collision_radar.RADAR.public(live_ids), cache='no-store')
            elif path == triage_context.PATH:
                query = parse_qs(urlsplit(self.path).query)
                raw_panes = query.get('panes', [''])[0]
                wanted = [p.strip() for p in raw_panes.split(',') if re.fullmatch(r'%[0-9]+', p.strip())][:triage_context.MAX_PANES] if raw_panes else None
                live_entries = sessions()
                try:
                    helper_fields = helper_tabs.listing_fields(subprocess.run, live_entries)
                except Exception:
                    helper_fields = {}
                self.respond(200, triage_context.build(
                    live_entries,
                    panes=wanted,
                    status_of=shared_status,
                    folder_of=tab_folder,
                    groups_of=_groups_of_lookup(),
                    collision_of=collision_radar.RADAR.for_pane,
                    helper_fields=helper_fields,
                ), cache='no-store')
            elif path == verification_receipts.PATH:
                query = parse_qs(urlsplit(self.path).query)
                raw_panes = query.get('panes', [''])[0]
                wanted = [p.strip() for p in raw_panes.split(',') if re.fullmatch(r'%[0-9]+', p.strip())][:verification_receipts.MAX_PANES] if raw_panes else None
                live_entries = sessions()
                self.respond(200, verification_receipts.build(
                    live_entries,
                    panes=wanted,
                    folder_of=tab_folder,
                    last_reply_of=last_reply,
                    readers=FACTORY_READERS,
                    deployed_lines=factory.deployed(),
                ), cache='no-store')
            elif path == '/mobile/api/subagents':
                query = parse_qs(urlsplit(self.path).query)
                config = choose(query.get('session', [None])[0])
                epoch = ask_bridge.pending.sample_epoch(config) if config['agent'] == 'claude' and config.get('id') else None
                result = subagents.listing(config)
                self.respond(200, dict(result, thread=config.get('thread'), holdEpoch=epoch) if epoch is not None else result)
            elif path == '/mobile/api/subagent':
                query = parse_qs(urlsplit(self.path).query)
                config = choose(query.get('session', [None])[0])
                self.respond(200, subagents.detail(config, query.get('id', [''])[0]))
            elif path == '/mobile/api/subagent-task':
                query = parse_qs(urlsplit(self.path).query)
                config = choose(query.get('session', [None])[0])
                self.respond(200, subagents.task(config, query.get('id', [''])[0]))
            elif path == '/mobile/api/subagent-tool':
                query = parse_qs(urlsplit(self.path).query)
                config = choose(query.get('session', [None])[0])
                self.respond(200, subagents.tool(config, query.get('agent', [''])[0], query.get('id', [''])[0]))
            elif path == '/mobile/api/chat':
                query = parse_qs(urlsplit(self.path).query)
                config = choose(query.get('session', [None])[0])
                if query.get('watch') == ['1']:
                    with WATCHING_LOCK:
                        WATCHED[config['id']] = time.monotonic()
                # A delivery check asks if a send is still open (B1625) and which sends reached Enter (B1659). Look
                # before the chat is read: when none is open, a message that arrived is in the chat that follows.
                sends = send_timing.report(config['id']) if query.get('sends') == ['1'] else {}
                payload = chat_payload(config, query.get('mode') == ['shell'], window_limit(query), preview=query.get('preview') == ['1'] and query.get('watch') == ['1'])
                self.respond(200, with_version(dict(payload, **sends) if sends else payload))
            elif path == '/mobile/api/older':
                query = parse_qs(urlsplit(self.path).query)
                config = choose(query.get('session', [None])[0])
                try:
                    limit = max(1, min(int(query.get('limit', [OLDER_PAGE])[0]), 200))
                except ValueError:
                    limit = OLDER_PAGE
                page = older_payload(config, query.get('thread', [''])[0], query.get('before', [''])[0], limit, query.get('until', [None])[0])
                if page is None:
                    self.respond(409, {'error': 'The chat changed. Its older messages load again.'})
                else:
                    self.respond(200, page)
            elif path == '/mobile/api/screen':
                query = parse_qs(urlsplit(self.path).query)
                config = choose(query.get('session', [None])[0])
                try:
                    lines = int(query.get('lines', [80])[0])
                except ValueError:
                    lines = 80
                self.respond(200, {'text': capture_screen(config, lines), 'session': config['id'], 'agent': config['agent']})
            elif browser_api.handles(path):
                browser_api.get(self)
            elif projects_api.handles(path):
                projects_api.get(self)
            elif work_api.handles(path):
                work_api.get(self, sessions=sessions)
            elif groups_api.handles(path):
                groups_api.get(self)
            elif app_identity.handles(path):
                app_identity.get(self)
            elif codex_level.handles(path):
                codex_level.get(self)
            elif audit.handles(path):
                audit.get(self)  # backlog.watch() keeps observed backlog changes at most 2 s behind (B303)
            elif commit_gate.handles(path):
                commit_gate.get(self)
            elif claude_advisor.handles(path):
                claude_advisor.get(self)
            elif agent_catalog.handles(path):
                self.respond(200, agent_catalog.build(usage_summary()))
            elif roles.handles(path):
                roles.get(self)
            elif optimizations.handles(path):
                optimizations.get(self)
            elif auto_merge.handles(path):
                auto_merge.get(self, auto_merge_roots())
            elif activity_time.handles(path):
                activity_time.get(self, path)
            elif ui_usage.handles(path):
                ui_usage.get(self)
            elif feedback.handles(path):
                feedback.get(self)
            elif upkeep_api.handles(path):
                upkeep_api.get(self)
            elif urgent_call_api.handles(path):
                urgent_call_api.get(self)
            elif autonomy.handles(path):
                autonomy.get(self)
            elif approval.handles(path):
                approval.get(self)
            elif approval_rules.handles(path):
                approval_rules.get(self)
            elif custom_layouts.handles(path):
                custom_layouts.get(self)
            elif backgrounds.handles(path):
                backgrounds.get(self)
            elif codex_runs.handles(path):
                codex_runs.get(self, choose)
            elif tts.handles(path):
                tts.get(self)
            elif friday_proxy.handles(path):
                friday_proxy.get(self)
            elif live_mode.handles(path):
                live_mode.get(self, lambda: session_rows(sessions()))
            elif attention.handles(path):
                attention.get(self)
            elif watches.handles(path):
                watches.get(self, watches.Store())
            elif outcomes_api.handles(path):
                outcomes_api.get(self, store=outcomes.Store(), watch_store=watches.Store(),
                                 entries=current_sessions, tmux_id=watch_tmux_id)
            elif reminders.handles(path):
                reminders.get(self)
            elif saved_layouts.handles(path):
                saved_layouts.get(self)
            elif friday_notes.handles(path):
                friday_notes.get(self, draft_runtime=friday_draft_runtime())
            elif friday_think.handles(path):
                friday_think.get(self, runtime=friday_draft_runtime())
            elif path == task_sources.PREFIX:
                task_sources.get(self)
            elif path == '/mobile/api/stream':
                query = parse_qs(urlsplit(self.path).query)
                self.stream_chat(query.get('session', [None])[0], query.get('mode') == ['shell'], window_limit(query), preview=query.get('preview') == ['1'], have=query.get('have', [''])[0][:64],
                                 deltas=query.get('delta') == ['1'])
            elif path == '/mobile/api/sessions':
                try:
                    body, tag = sessions_listing()
                except ListingLate:
                    self.respond(503, {'error': 'The session list is slow to build. Tether tries again in a few seconds.'}, cache='no-store')
                    return
                headers = {'ETag': tag, 'Vary': 'Accept-Encoding, Sec-Fetch-Site'}
                if etag_matches(self.headers.get('If-None-Match'), tag):
                    self.respond(304, b'', cache='no-cache', headers=headers)
                else:
                    self.respond(200, body, cache='no-cache', headers=headers)
            elif path == tab_brief.PATH:
                query = parse_qs(urlsplit(self.path).query)
                pane, thread = query.get('pane', [''])[0], query.get('thread', [''])[0]
                if not re.fullmatch(r'%[0-9]+', pane):
                    self.respond(400, {'error': 'Select a pane.'})
                else:
                    record = tab_brief.STORE.get(thread) if thread else None
                    self.respond(200, {'brief': tab_brief.public(record), 'enabled': brief_enabled(),
                                       'backlog': backlog.linked(pane, thread or None)}, cache='no-store')
            elif path == '/mobile/api/side-shells':
                self.respond(200, {'shells': side_shells.list_shells()})
            elif path == '/mobile/api/tmux-sessions':
                result = subprocess.run([paths.TMUX, 'list-sessions', '-F', '#{session_id}\t#{session_name}\t#{session_windows}'],
                                        capture_output=True, text=True, timeout=5)
                if result.returncode:
                    self.respond(200, {'sessions': []})
                else:
                    active = [line.split('\t', 2) for line in result.stdout.splitlines()]
                    self.respond(200, {'sessions': [{'id': item[0], 'name': item[1], 'windows': int(item[2])}
                                                     for item in active if len(item) == 3 and re.fullmatch(r'\$[0-9]+', item[0]) and item[1] != side_shells.SESSION]})
            else:
                self.respond(404, {'error': 'Not found'})
        except (OSError, ValueError, subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
            if self.browser_left():  # the browser closed the connection: no 503 goes out, so log none
                self.close_connection = True
                return
            _log_unavailable(path, urlsplit(self.path).query, error)
            self.respond(503, {'error': 'The conversation is currently unavailable.'})

    @send_timing.timed_post
    def do_POST(self):
        started = time.monotonic() if self.path == '/mobile/api/unqueue' else None
        if self.path == ask_bridge.HOOK_PATH:
            self.close_connection = True
            authenticated = auth.authenticate_hook(self.client_address[0], self.headers.get('X-Tether-Hook-Mac'),
                                                   self.rfile, self.headers.get('Content-Length'), ask_bridge.MAX_REGISTER)
            if authenticated is None:
                self.respond(403, {})
            else:
                body, reply_key = authenticated
                ask_bridge.serve(self, body, choose, reply_key=reply_key)
            return
        if self.path in ('/mobile/api/office/open', '/mobile/api/files/save'):
            text_save = self.path == '/mobile/api/files/save'
            if self.deny():
                return
            if not auth.same_origin(self.headers.get('Origin', ''), self.headers.get('Host', '')) or self.headers.get('X-Codex-Mobile') != '1':
                self.respond(403, {'error': 'Reload the page and try again.'})
                return
            if not text_save and not office_addon.enabled():
                self.respond(404, {'error': 'The Office editor add-on is not installed.', 'code': 'office-off'})
                return
            try:
                size = int(self.headers.get('Content-Length', '0'))
                if text_save and size <= 0:
                    self.close_connection = True
                    raise files.invalid('Send a JSON body.')
                if not 0 < size <= (3 * 1024 * 1024 if text_save else 65536):
                    if text_save:
                        self.close_connection = True
                        raise files.FilesError(413, 'too-large', 'That request is too large.')
                    self.respond(413, {'error': 'Request is too large.'})
                    return
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict) or (not text_save and type(body.get('mobile', False)) is not bool):
                    raise ValueError('Invalid request.')
                text = edit_file_path(body)
                if text_save:
                    self.respond(200, files.save_text(text, body.get('text'), body.get('base')))
                else:
                    self.respond(200, office_addon.open_document(text, os.environ.get('USER', ''), body.get('mobile', False),
                                                               body.get('lang', 'en'), body.get('theme', 'dark')))
            except files.FilesError as exc:
                self.respond(exc.status, {'error': str(exc), 'code': exc.code})
            except ValueError:
                if text_save:
                    files.answer_error(self, files.invalid('Send a valid JSON object with path, text and base.'))
                else:
                    self.respond(400, {'error': 'Invalid request.'})
            except OSError as exc:
                error = files.disk_error(exc)
                self.respond(error.status, {'error': str(error), 'code': error.code})
            return
        if self.path == mac_browser.PREFIX + 'exchange':
            mac_browser.exchange(self)
            return
        if self.path == command_history.FRIDAY_PATH:
            command_history.friday_post(self)
            return
        if self.path == friday_think.FRIDAY_TICKET:
            friday_think.friday_ticket(self, runtime_factory=friday_draft_runtime)
            return
        if self.path == write_auth.FRIDAY_CONFIRM_PATH:
            write_auth.friday_confirm_http(self)
            return
        if self.path == friday_ask.ASK_PATH:
            friday_ask.serve(self, runtime_factory=friday_draft_runtime)
            return
        if self.path == '/mobile/login':
            self.do_login()
            return
        if self.path.startswith(files.PREFIX):  # the Files explorer: same sign-in and CSRF checks as below
            if not self.deny():
                if auth.same_origin(self.headers.get('Origin', ''), self.headers.get('Host', '')) and self.headers.get('X-Codex-Mobile') == '1':
                    if not (answer_gate.early(self.path) and answer_gate.gate(self, path=self.path)):  # files/secrets
                        files.serve_post(self, self.path)
                else:
                    self.close_connection = True
                    self.respond(403, {'error': 'Reload the page and try again.'})
            return
        if self.path == '/mobile/ui':  # the version switch of an old open page: it changes nothing
            self.close_connection = True  # the body is not read
            self.send_response(303)
            self.send_header('Location', '/chat/')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if self.path != host_actions.PATH and self.path not in task_tree_api.WRITES and not backgrounds.handles(self.path) and self.path not in (captain.PATH, captain_tab.PATH, captain_tab.OPEN_PATH, sleep_tabs.PATH, factory_history.PATH, '/mobile/api/update', '/mobile/api/history/hide', '/mobile/api/file-check', '/mobile/api/preview', '/mobile/api/dev-preview', '/mobile/api/dev-preview/release', '/mobile/api/dev-preview/stop', ask_bridge.ANSWER_PATH, '/mobile/api/message', '/mobile/api/broadcast', '/mobile/api/approval', '/mobile/api/menu', '/mobile/api/pick', '/mobile/api/prompt-action', '/mobile/api/start', '/mobile/api/session', '/mobile/api/tmux-sessions', '/mobile/api/key', '/mobile/api/dialog', '/mobile/api/clear-draft', '/mobile/api/unqueue', '/mobile/api/mode', '/mobile/api/type',
                         '/mobile/api/input-draft', '/mobile/api/push/subscribe', '/mobile/api/push/unsubscribe', '/mobile/api/push/test', '/mobile/api/push/mute', '/mobile/api/push/level', '/mobile/api/push/settings', '/mobile/api/shortcuts', '/mobile/api/prefs', '/mobile/api/codex-provider', antigravity_provider.PATH, '/mobile/api/task-models', '/mobile/api/model-options', '/mobile/api/model', '/mobile/api/subagent-stop', '/mobile/api/rename', '/mobile/api/merge', suggest_groups.PATH, *quick_tab.PATHS, suggest_names.PATH, '/mobile/api/shell', '/mobile/api/upload', '/mobile/api/transcribe', '/mobile/api/split', '/mobile/api/fork', '/mobile/api/delegate', '/mobile/api/agent-tab', '/mobile/api/continue-preview', '/mobile/api/continue', '/mobile/api/review-stop', '/mobile/api/review-stalled', '/mobile/api/review-link', '/mobile/api/review-grant', '/mobile/api/resume', '/mobile/api/restart-tab', '/mobile/api/tab-channel', '/mobile/api/auto-resume', '/mobile/api/pane-name', coordinator.ROLE_PATH, '/mobile/api/pane-icon', '/mobile/api/pane-icon/draw', tab_brief.PATH, '/mobile/api/stop-task', '/mobile/api/side-shell', '/mobile/api/side-shell/end', '/mobile/api/login/start', '/mobile/api/login/code', '/mobile/api/login/cancel', '/mobile/api/accounts/refresh', '/mobile/api/accounts/switch', '/mobile/api/accounts/add-token') and not browser_api.handles(self.path) and not projects_api.handles(self.path) and not work_api.handles(self.path) and not groups_api.handles(self.path) and not codex_level.handles(self.path) and not roles.handles(self.path) and not agent_catalog.handles(self.path) and not commit_gate.handles(self.path) and not claude_advisor.handles(self.path) and not optimizations.handles(self.path) and not auto_merge.handles(self.path) and not app_identity.handles(self.path) and not codex_trust.handles(self.path) and not autonomy.handles(self.path) and not approval.handles(self.path) and not custom_layouts.handles(self.path) and not tts.handles(self.path) and not voice_log.handles(self.path) and not friday_proxy.handles(self.path) and not live_mode.handles(self.path) and not attention.handles(self.path) and not reminders.handles(self.path) and not saved_layouts.handles(self.path) and not friday_think.handles(self.path) and not watches.handles(self.path) and not outcomes_api.handles(self.path) and not friday_notes.handles(self.path) and not task_sources.handles(self.path) and not activity_time.handles(self.path) and not ui_usage.handles(self.path) and not feedback.handles(self.path) and not undo_api.handles(self.path) and not upkeep_api.handles(self.path) and not urgent_call_api.handles(self.path) and not command_history.handles(self.path) and not factory_goals.handles(self.path) and not approval_rules.handles(self.path) and not command_router.handles(self.path) and self.path not in (coordinator.PATH, op_log.DISCARD_PATH, write_auth.RECORD_PATH):
            self.respond(404, {'error': 'Not found'})
            return
        # Reject unauthenticated and cross-origin submissions.
        if self.deny():
            return
        origin = self.headers.get('Origin', '')
        host = self.headers.get('Host', '')
        if not auth.same_origin(origin, host) or self.headers.get('X-Codex-Mobile') != '1':
            self.respond(403, {'error': 'Reload the page and try again.'})
            return
        if answer_gate.early(self.path) and answer_gate.gate(self, path=self.path):
            return
        if self.path == host_actions.PATH:
            host_actions.post(self, host_stats.SAMPLER)
            return
        if self.path == factory_history.PATH:
            factory_history.post(self)
            return
        if factory_goals.handles(self.path):
            factory_goals.post(self)
            return
        if self.path == captain.PATH:
            captain.post(self)
            return
        if approval_rules.handles(self.path):
            _post_approval_rules(self)
            return
        if command_history.handles(self.path):
            command_history.post(self)
            return
        if self.path == write_auth.RECORD_PATH:
            write_auth.post_record_http(self)
            return
        if command_router.handles(self.path):
            if self.path.split('?', 1)[0] == command_router.ROUTE_PATH:
                command_router.post_route(self, _command_sessions, write_auth.issue_token)
            else:
                command_router.post_execute(
                    self,
                    partial(_command_sessions, current=True),
                    _command_send,
                    _command_ask_action,
                    write_auth_mod=write_auth,
                    history_mod=command_history,
                    start_fn=_command_start,
                    approval_fn=_command_approval,
                )
            return
        if browser_api.handles(self.path):
            browser_api.post(self)
            return
        if backgrounds.handles(self.path):
            backgrounds.post(self)
            return
        if projects_api.handles(self.path):
            projects_api.post(self)
            return
        if work_api.handles(self.path):
            work_api.post(self, sessions=current_sessions, status=shared_status, send=review_send, run=subprocess.run, lock=SEND_LOCK)
            return
        if groups_api.handles(self.path):
            def close_status(entry):
                pane = entry['id']
                return dict(fresh_status(entry), ask=attention.STORE.ask(pane, entry.get('thread')),
                            escalated=pane in review_links.escalated([entry]))

            groups_api.post(self, sessions=current_sessions, fresh=fresh_sessions, status=close_status,
                            lock=SEND_LOCK, changed=forget_sessions)
            return
        if undo_api.handles(self.path):
            undo_api.post(self, undo_env(), SEND_LOCK, bind_restart=bind_restart_offer)
            return
        if app_identity.handles(self.path):
            app_identity.post(self)
            return
        if codex_level.handles(self.path):
            codex_level.post(self)
            return
        if roles.handles(self.path):
            roles.post(self)
            return
        if agent_catalog.handles(self.path):
            agent_catalog.post(self, usage_summary)
            return
        if commit_gate.handles(self.path):
            commit_gate.post(self)
            return
        if claude_advisor.handles(self.path):
            claude_advisor.post(self)
            return
        if optimizations.handles(self.path):
            optimizations.post(self)
            return
        if auto_merge.handles(self.path):
            auto_merge.post(self, auto_merge_roots())
            return
        if activity_time.handles(self.path):
            activity_time.post(self, self.path, current_sessions, tab_folder)
            return
        if ui_usage.handles(self.path):
            ui_usage.post(self)
            return
        if feedback.handles(self.path):
            feedback.post(self)
            return
        if codex_trust.handles(self.path):
            codex_trust.post(self, choose=partial(choose, allow_stale=False), agent_folder=agent_folder, chat_folder=chat_folder,
                             session_folder=prefs_sync.session_folder)
            return
        if upkeep_api.handles(self.path):
            upkeep_api.post(self)
            return
        if urgent_call_api.handles(self.path):
            urgent_call_api.post(self)
            return
        if autonomy.handles(self.path):
            autonomy.post(self)
            return
        if custom_layouts.handles(self.path):
            custom_layouts.post(self)
            return
        if tts.handles(self.path):
            tts.post(self)
            return
        if voice_log.handles(self.path):
            voice_log.post(self)
            return
        if friday_proxy.handles(self.path):
            friday_proxy.post(self)
            return
        if live_mode.handles(self.path):
            live_mode.post(self)
            return
        if self.path == suggest_groups.PATH:
            suggest_groups.post(self)
            return
        if self.path == suggest_names.PATH:
            suggest_names.post(self)
            return
        if self.path == '/mobile/api/task-models':
            # claude_direct, codex_direct: New task offers the agent without a terminal screen.
            self.respond(200, dict(delegate.task_models(), **({} if claude_acp.refusal() else {'claude_direct': True}),
                                   **({} if codex_acp.refusal() else {'codex_direct': True})))
            return
        if self.path == '/mobile/api/upload':
            self.do_upload()
            return
        if self.path == '/mobile/api/transcribe':
            self.do_transcribe()
            return
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= (16384 if approval.handles(self.path) else 262144 if self.path in ('/mobile/api/shortcuts', '/mobile/api/prefs', '/mobile/api/delegate', '/mobile/api/agent-tab', coordinator.PATH, quick_tab.START_PATH) else 65536):
                self.respond(413, {'error': 'Message is too large.'})
                return
            body = json.loads(self.rfile.read(size))
            message = body.get('message') if isinstance(body, dict) else None
            if not isinstance(body, dict):
                raise ValueError('Invalid request.')
            if self.path == '/mobile/api/message':
                if not send_timing.open_send(body.get('session'), body.get('send')):
                    self.respond(503, {'error': 'Tether already has this message.', 'draft': False,
                                       'code': 'delivery-unconfirmed'})
                    return
            if answer_gate.handles(self.path, body) and (refused := answer_gate.refusal(self, body, path=self.path)):
                self.respond(*refused)
                return
            if watches.handles(self.path):
                self.watch_post(body)
                return
            if outcomes_api.handles(self.path):
                self.outcome_post(body)
                return
            if self.path == sleep_tabs.PATH:
                try:
                    reply = sleep_tabs.dispatch(body,
                                               discover=lambda run: discover(settings(), run, repair_zoom=False),
                                               discover_pane=lambda pane, run: next(iter(
                                                   discover({}, run, repair_zoom=False, pane_id=pane)), None),
                                               lock=SEND_LOCK, invalidate=lambda pane: forget_tab_state(pane, wait=False),
                                               web_draft=lambda pane: _web_draft(pane, bounded=True),
                                               browser_grant=signed_grant_for, run=subprocess.run,
                                               resize=lambda entries, run: window_size.apply(run, entries=entries))
                except (sleep_tabs.Refused, pane_transition.Conflict, ValueError) as exc:
                    self.respond(400 if isinstance(exc, ValueError) else 409, {'error': str(exc)})
                else:
                    self.keep_sessions = True  # The mutation already invalidated caches. The check is read-only.
                    self.respond(200, reply)
                return
            # A waking pane may already look like a new shell or agent during discovery.
            tidy = (self.path == agent_tabs.PATH and tab_tidy.handles(body)
                    or self.path == coordinator.PATH and body.get('action') in ('close', 'dismiss'))
            if not tidy:  # The tab tidy action checks its caller and target under SEND_LOCK and audits refusals.
                _check_pane_write(body)

            @contextmanager
            def pane_write(*, bind=False):
                listed = _list_before_lock(body, bind)
                with SEND_LOCK:
                    token = LOCKED_ENTRIES.set(_check_pane_write(body, bind=bind, entries=listed))
                    try:
                        yield
                    finally:
                        LOCKED_ENTRIES.reset(token)

            if self.path in task_tree_api.WRITES:
                answer = task_answer
                if self.path.endswith('/answer'):
                    answer = partial(task_answer, headers=self.headers,
                                     resume_check=_prepare_resume_message(body.get('text'), preload=True))
                task_tree_api.post(self, body, live_task_tree, pane_write(bind=True), answer, forget_sessions)
                return
            if approval.handles(self.path):
                approval.post(self, body)
                return
            if self.path == '/mobile/api/update':
                try:
                    self.respond(202, {'run': updates.start(body.get('version'))})
                except updates.UpdateRefused as error:
                    self.respond(error.status, {'error': str(error)})
                return
            if self.path == '/mobile/api/auto-resume':
                action = body.get('action')
                if action not in ('retry', 'dismiss'):
                    raise ValueError('Choose retry or dismiss.')
                count = auto_resume.retry() if action == 'retry' else auto_resume.dismiss()
                self.respond(200, {'count': count})
                return
            if self.path == '/mobile/api/history/hide':
                kind = body.get('kind')
                if kind == 'chat':
                    chat_hidden.set_chat(body.get('agent'), body.get('id'), body.get('hidden'))
                elif kind == 'dir':
                    chat_hidden.set_dir(body.get('dir'), body.get('hidden'))
                elif kind == 'temporary':
                    chat_hidden.set_temporary(body.get('mode'))
                else:
                    raise ValueError('Choose chat, dir, or temporary for kind.')
                self.respond(200, {'ok': True})
                return
            if self.path == agent_tabs.PATH:
                agent_tabs.serve(self, body, sessions=current_sessions, fresh=fresh_sessions, folder=agent_folder, snapshot=marked_snapshot,
                                 last_reply=last_reply, reply_cut=reply_cut, run=subprocess.run, lock=pane_write(bind='thread' in body), send_lock=SEND_LOCK,
                                 status=shared_status, send=_agent_tab_send, timeline=timeline,
                                 task_tree=live_task_tree, fresh_status=fresh_status, watching=watching,
                                 screen_write=screen_write, web_draft=partial(_web_draft, bounded=True),
                                 user_prompt_at=task_user_prompt_at, last_turn=last_turn, reread=reread_tabs)
                return
            if self.path == '/mobile/api/dev-preview':
                # Forward a dev server on this machine (http://localhost:5173/) on a preview port: dev_previews.py.
                try:
                    self.respond(200, dev_previews.PREVIEWS.open(body.get('port'), body.get('path') if isinstance(body.get('path'), str) else '/'))
                except dev_previews.Refused as exc:
                    self.respond(503 if exc.code in ('off', 'pool-full', 'unsupported', 'state') else 404, {'error': str(exc), 'code': exc.code})
                return
            if self.path == '/mobile/api/dev-preview/release':
                # The person frees the preview port of a dev server (the drawer, when every port is in use). Tether
                # never does this by itself: an open page of that dev server would reach the next one on the port.
                try:
                    dev_previews.PREVIEWS.release(body.get('port'))
                    self.respond(200, dict(dev_previews.PREVIEWS.assignments(), ok=True))
                except dev_previews.Refused as exc:
                    self.respond(503 if exc.code == 'state' else 404, {'error': str(exc), 'code': exc.code})
                return
            if self.path == '/mobile/api/dev-preview/stop':
                # The person stops dev servers from the drawer: one, several or all. Only dev servers are stopped,
                # never Tether, its services or an agent (dev_previews.process_kind).
                try:
                    expect = body.get('expect')
                    if isinstance(expect, dict):  # JSON keys are text: {"8000": "<id from the list>"}
                        try:
                            expect = {int(port): value for port, value in expect.items()}
                        except ValueError:
                            raise dev_previews.Refused('bad-port', 'Name the id that the list showed for each port.')
                    stopped = dev_previews.PREVIEWS.stop(body.get('ports'), expect, force=body.get('force') is True)
                    self.respond(200, {'results': [{'port': port, 'state': state} for port, state in stopped.items()]})
                except dev_previews.Refused as exc:
                    self.respond({'unsupported': 503, 'busy': 429}.get(exc.code, 400), {'error': str(exc), 'code': exc.code})
                return
            if self.path == coordinator.ROLE_PATH:
                self.respond(200, coordinator.browser_role(body, fresh=fresh_sessions, lock=pane_write(), run=subprocess.run,
                                                           status=fresh_status, send=partial(send_text, held=True)))
                return
            if self.path == captain_tab.PATH:
                captain_tab.serve(self, body, sessions=current_sessions, status=shared_status, last_reply=last_reply, run=subprocess.run)
                return
            if self.path == captain_tab.OPEN_PATH:
                with pane_write():
                    reply = captain_tab.open_tab(body, fresh_sessions(), subprocess.run)
                self.respond(201 if reply['new'] else 200, reply)
                return
            if self.path == coordinator.PATH:
                resume_check = _prepare_resume_message(body.get('message'), preload=True) if body.get('action') == 'send' else None
                coordinator.serve(self, body, sessions=current_sessions, fresh=fresh_sessions, lock=pane_write(bind='thread' in body),
                                  run=subprocess.run, status=shared_status, fresh_status=fresh_status,
                                  send=partial(agent_send, resume_check=resume_check),
                                  last_reply=last_reply, reply_cut=reply_cut, timeline=timeline, send_lock=SEND_LOCK, watching=watching,
                                  screen_write=screen_write, web_draft=partial(_web_draft, bounded=True),
                                  user_prompt_at=task_user_prompt_at, last_turn=last_turn, reread=reread_tabs)
                return
            if self.path == '/mobile/api/preview':
                try:
                    self.respond(200, previews.PREVIEWS.issue(body.get('path') if isinstance(body.get('path'), str) else '',
                                                              tab_folder(choose(body.get('session'), allow_stale=False))))
                except ValueError as exc:
                    self.respond(404, {'error': str(exc)})
                return
            if self.path == '/mobile/api/file-check':
                names = body.get('paths')
                if not isinstance(names, list) or len(names) > 200:
                    raise ValueError('Paths must be a list of at most 200 items.')
                self.respond(200, {'results': media_files.openable(names, tab_folder(choose(body.get('session'))))})
                return
            if self.path == '/mobile/api/prompt-action':
                with pane_write(bind=True), ExitStack() as stack:
                    # The ledger resolves the pane only after validation and replay checks.
                    token = PANEL_WRITE.set((stack, body))
                    try:
                        status, result = prompt_actions.ledger.perform(body, choose)
                    finally:
                        PANEL_WRITE.reset(token)
                self.respond(status, result)
                return
            if self.path == ask_bridge.ANSWER_PATH:
                with pane_write(bind='thread' in body):
                    session_id = body.get('session')
                    target, target_err, resolved = None, None, False
                    if isinstance(session_id, str):
                        try:
                            target = choose(session_id, allow_stale=False)
                        except Exception as exc:  # noqa: BLE001 - non-ACP errors handled by ask_bridge.serve
                            target_err = exc
                        resolved = True
                    if target is not None and target.get('agent_channel') == agy_acp.CHANNEL:
                        if agy_acp.is_agent_cli_request(self.headers):
                            self.respond(403, {'error': f'Only a browser request can answer a question from {agy_acp.agent_name(target)}.'})
                            return
                        _check_tab_write(target, body.get('thread'))
                        if body.get('thread') != target.get('thread'):
                            self.respond(409, {'error': SEND_CONVERSATION_CHANGED})
                            return
                        result = agy_acp.answer_question(target, body)
                        attention.STORE.clear(target['id'], target.get('thread'))
                        self.respond(200, result)
                        return

                    def _reuse_choose(pane_id, allow_stale=False):
                        if resolved and pane_id == session_id and allow_stale is False:
                            if target_err is not None:
                                raise target_err
                            return target
                        return choose(pane_id, allow_stale=allow_stale)

                    ask_bridge.serve(self, body, _reuse_choose)
                return
            if attention.handles(self.path):
                # No SEND_LOCK: this types nothing, and a slow pane list would hold up every send. The attention
                # store checks the thread and the ask under its own lock.
                entries = _check_pane_write(body, bind=True)
                attention.serve(self, body, partial(choose, allow_stale=False, entries=entries))
                return
            if self.path == op_log.DISCARD_PATH:
                op_log.discard(self, body)
                return
            if reminders.handles(self.path):
                reminders.serve(self, body)
                return
            if saved_layouts.handles(self.path):
                saved_layouts.serve(self, body)
                return
            if friday_notes.handles(self.path):
                friday_notes.serve(self, body, draft_runtime=friday_draft_runtime())
                return
            if friday_think.handles(self.path):
                friday_think.serve(self, body, runtime=friday_draft_runtime())
                return
            if task_sources.handles(self.path):
                task_sources.serve(self, body)
                return
            if self.path == '/mobile/api/message' and (not isinstance(message, str) or not message.strip()):
                self.respond(400, {'error': 'Enter a message first.'})
                return
            if self.path == '/mobile/api/broadcast':
                is_mak = _mak_delivery(self)
                result = broadcast_message(body, user=is_mak)
                if is_mak:
                    for row in result.get('results') or []:
                        if row.get('result') in ('sent', 'sent_busy'):
                            attention.STORE.clear(row.get('pane'))  # you answered that tab
                self.respond(200, result)
                return
            if self.path == '/mobile/api/accounts/refresh':
                self.respond(200, saved_accounts.listing())
                return
            if self.path == '/mobile/api/accounts/switch':
                self.respond(200, saved_accounts.switch(body.get('agent'), body.get('number')))
                return
            if self.path == '/mobile/api/accounts/add-token':
                self.respond(200, saved_accounts.add_token(body.get('agent'), body.get('token'), body.get('email')))
                return
            if self.path.startswith('/mobile/api/login/'):
                action, agent = self.path.rsplit('/', 1)[1], body.get('agent')
                if action == 'start':
                    result = login_flow.runner.start(agent, body.get('method'), body.get('email'), body.get('mode'))
                elif action == 'code':
                    result = login_flow.runner.code(agent, body.get('code'))
                else:
                    result = login_flow.runner.cancel(agent)
                self.respond(200, result)
                return
            if self.path == '/mobile/api/prefs':
                changes = body.get('changes')
                if (isinstance(changes, dict) and answer_gate.AUTHORITY_PREFS & changes.keys()
                        and (refused := answer_gate.refusal(self, body, path=self.path))):
                    self.respond(*refused)  # an agent cannot turn on its own full auto (B1379)
                    return
                try:
                    with prefs_sync.LOCK:  # the read before, the save and the record are one step for an undo (undo.run)
                        before = prefs_sync.load()['prefs']
                        saved = prefs_sync.save(body.get('changes'), body.get('stamps'), body.get('browser'))
                        saved['zone'] = tether_zone.name()
                        for key in ('order', 'paneOrder'):  # a drag that reorders sessions or tabs
                            if key in body['changes'] and key not in saved.get('skipped', ()):
                                undo.record_order(key, before.get(key), saved['prefs'].get(key))
                    tab_tidy.late_drafts(read=partial(_web_draft, bounded=True), run=subprocess.run)
                    if before.get('task_auto_close', False) != saved['prefs'].get('task_auto_close', False):
                        TASK_CLOSER.reset()
                    saved['prefs'].setdefault('task_auto_close', False)
                    if 'stamps' in body or 'browser' in body:
                        saved.setdefault('skipped', [])
                    self.respond(200, saved)
                except ValueError as exc:
                    reply = {'error': str(exc)}
                    if isinstance(exc, prefs_sync.InvalidDrafts):
                        reply['invalid'] = exc.invalid
                    self.respond(400, reply)
                return
            if self.path == '/mobile/api/codex-provider':
                codex_provider.post(self, body)
                return
            if self.path == antigravity_provider.PATH:
                antigravity_provider.post(self, body, account_warning=antigravity_account_warning)
                return
            if self.path == '/mobile/api/shortcuts':
                try:
                    self.respond(200, {'shortcuts': shortcuts.save(body.get('shortcuts'))})
                except ValueError as exc:
                    self.respond(400, {'error': str(exc)})
                return
            if self.path == '/mobile/api/stop-task':
                self.respond(200, _stop_background_task(body))
                return
            if self.path == '/mobile/api/shell':
                command = body.get('command')
                if not isinstance(command, str):
                    raise ValueError('Type a command after the !.')
                resume_check = _prepare_resume_message(command, shell=True, pane=body.get('session'), shell_log_mode=True)
                config = choose(body.get('session'), allow_stale=False) if resume_check is None else None
                with ExitStack() as running:
                    with SEND_LOCK:
                        if resume_check is not None:
                            entries = _resume_entries()
                            config = choose(body.get('session'), entries=entries)
                        _check_tab_write(config, body.get('thread'), bind='thread' in body)
                        if 'thread' in body and body['thread'] != config.get('thread'):
                            raise pane_transition.Conflict(sleep_tabs.CHANGED)
                        if resume_check is not None:
                            _check_resume_message(resume_check, entries)
                        lease = pane_transition.claim(config['id'], pane_transition.COMMAND, shell_log.TIMEOUT + 30)
                        running.callback(lease.release)
                        if resume_check is not None:
                            running.enter_context(sleep_state.reserve_resumes(resume_check[0], config['id'], run=subprocess.run))
                    start = agent_folder(config)
                    shell_log.run(config['id'], command, start, start, str(config.get('process_start')))
                    cwd = shell_log.short(shell_log.current(config['id'], start) or '')
                self.respond(200, {'accepted': True, 'cwd': cwd})
                return
            if self.path == '/mobile/api/rename':
                pane, name = body.get('pane'), body.get('name')
                if not isinstance(pane, str) or not re.fullmatch(r'%[0-9]+', pane):
                    self.respond(400, {'error': 'Select an active chat tab.'})
                    return
                if not valid_name(name):
                    self.respond(400, {'error': NAME_HELP})
                    return
                # One hold of SEND_LOCK from the read of the old names to the record: an undo (undo_api, which holds it
                # too) cannot run between them.
                listed = current_sessions()  # before the lock (B1796)
                with pane_write():
                    entries = reread_tabs(listed, [pane])
                    with name_write(entries, pane, body):
                        was = undo.session_of(pane)
                        pane_was = undo.name_state(pane)
                        result = subprocess.run([paths.TMUX, 'rename-session', '-t', pane, name], capture_output=True, text=True, timeout=5)
                        if not result.returncode:
                            note = name_together(pane, name, from_session=True, entries=entries)
                            if was:
                                undo.record_session_name(was[0], was[1], name)
                            undo.record_pane_name(pane, pane_was, (undo.name_state(pane) or {}).get('@chat_name', ''))
                if result.returncode:
                    self.respond(409, {'error': 'That name is already used.' if 'duplicate' in result.stderr else 'Could not rename the session.'})
                    return
                self.respond(200, {'session': pane, 'name': name, **({'note': note} if note else {})})
                return
            if self.path == '/mobile/api/merge':  # sidebar drag and drop: merge sessions, move or break out a pane
                with pane_write():
                    for pane in _merge_panes(body.get('source')):  # one can be a tab that still starts (B1796)
                        pane_transition.check(pane)
                    noted = undo.record_merge(body.get('kind'), body.get('source'), body.get('target'))
                    moved = tmux_merge.merge(body.get('kind'), body.get('source'), body.get('target'), keep=body.get('keep'))
                    noted(moved)
                    add_restart_target(moved)
                self.respond(200, moved)
                return
            if self.path in ('/mobile/api/session', '/mobile/api/tmux-sessions'):
                try:
                    if self.path == '/mobile/api/tmux-sessions' and 'cwd' in body:
                        if 'worktree' in body:
                            raise ValueError('Use cwd or worktree, not both.')
                        session_folder = chat_folder(body['cwd'])
                    else:
                        session_folder = prefs_sync.session_folder()
                except ValueError as exc:
                    self.respond(400, {'error': str(exc)})
                    return
            if self.path == '/mobile/api/session':
                with SEND_LOCK:
                    pane = create_session(body.get('name'), session_folder)
                self.respond(200, {'session': pane, 'label': body['name']})
                return
            if self.path == '/mobile/api/tmux-sessions':
                task = delegate.first_task(body['task']) if 'task' in body else None
                if 'worktree' in body:
                    if not valid_name(body.get('name')):
                        raise ValueError(NAME_HELP)
                    taken = subprocess.run([paths.TMUX, 'has-session', '-t', '=' + body['name']],
                                           capture_output=True, text=True, timeout=5)
                    if taken.returncode == 0:
                        raise ValueError('A session with that name already exists.')
                made = worktrees.from_body(body, session_folder)
                with SEND_LOCK, worktrees.keeping(made):
                    pane = create_session(body.get('name'), made['path'] if made else session_folder)
                    if made:
                        subprocess.run([paths.TMUX, 'set-option', '-p', '-t', pane, '@worktree', made['branch']],
                                       check=True, capture_output=True, timeout=5)
                    result = subprocess.run([paths.TMUX, 'display-message', '-p', '-t', pane, '#{session_id}'],
                                            check=True, capture_output=True, text=True, timeout=5)
                    # The session exists now: a failed first task must not hide it, so the reply says what failed.
                    failed = None
                    launch_info = {}
                    if task:
                        try:
                            delegate.launch_in(pane, task,
                                               **({'worktree_handle': made}
                                                  if made and task.get('agent') == 'antigravity' else {}),
                                               **({'launch_info': launch_info}
                                                  if task.get('agent') == 'antigravity' else {}))
                        except (OSError, ValueError, subprocess.SubprocessError) as exc:
                            failed = str(exc) or 'The first task did not start.'
                launch_notice = launch_info.get('fallback_notice')
                self.respond(201, {'session': result.stdout.strip(), 'name': body['name'], **({'pane': pane} if task else {}),
                                   **({'task_error': failed} if failed else {}),
                                   **({'launch_notice': launch_notice} if launch_notice else {}),
                                   **({'worktree': made} if made else {})})
                return
            if self.path == '/mobile/api/pane-name':
                pane, name = body.get('pane'), body.get('name')
                keep_session = body.get('keep_session', False)
                if not isinstance(pane, str) or not re.fullmatch(r'%[0-9]+', pane):
                    raise ValueError('Select a pane.')
                if not isinstance(name, str) or len(name.strip()) > 40 or any(ord(c) < 32 or ord(c) == 127 for c in name):
                    raise ValueError('Use up to 40 characters for the pane name.')
                if not isinstance(keep_session, bool):
                    raise ValueError('keep_session must be a boolean.')
                name = name.strip()
                # The time lets the newest name win against a later /rename in Claude or Codex (agents.list_panes).
                # @chat_name_by: 'user' marks the user's own name: Tether never renames that tab, and it names the stack
                # (auto_stacks). 'cleared' marks a name the user cleared: no stack name, but the AI name (tab_brief) stays off.
                command = (['set-option', '-p', '-t', pane, '@chat_name', name, ';', 'set-option', '-p', '-t', pane, '@chat_name_at', str(int(time.time() * 1000)),
                            ';', 'set-option', '-p', '-t', pane, auto_stacks.NAME_BY, 'user']
                           if name else ['set-option', '-p', '-t', pane, '-u', '@chat_name', ';', 'set-option', '-p', '-t', pane, '-u', '@chat_name_at',
                                         ';', 'set-option', '-p', '-t', pane, auto_stacks.NAME_BY, 'cleared'])
                command += [';', 'set-option', '-p', '-t', pane, '-u', '@chat_name_auto']  # the placeholder ends
                listed = current_sessions()  # before the lock (B1796)
                with pane_write():
                    entries = reread_tabs(listed, [pane])
                    with name_write(entries, pane, body):
                        name_was = undo.name_state(pane)
                        session_was = undo.session_of(pane)
                        result = subprocess.run([paths.TMUX, *command], capture_output=True, text=True, timeout=5)
                        if result.returncode:
                            raise RuntimeError('Could not rename the pane. It may have closed.')
                        name_in_tmux(pane, name)
                        note = name_together(pane, name, from_session=False, keep_session=keep_session, entries=entries)
                        undo.record_pane_name(pane, name_was, name)
                        session_now = undo.session_of(pane)
                        if session_was and session_now and session_now[1] != session_was[1]:
                            undo.record_session_name(session_was[0], session_was[1], session_now[1])
                self.respond(200, {'pane': pane, 'name': name, **({'note': note} if note else {})})
                return
            if self.path == tab_brief.PATH:
                # action 'write': ask the model now ("Write with AI"); 'save': the person's own description ('' clears).
                pane, thread, action = body.get('pane'), body.get('thread'), body.get('action')
                if not isinstance(pane, str) or not re.fullmatch(r'%[0-9]+', pane):
                    raise ValueError('Select a pane.')
                if action not in ('save', 'write'):
                    raise ValueError('Choose write or save.')
                # A fresh look at the pane, not the one-second cache: the chat may have just changed. No SEND_LOCK:
                # this writes only the brief store. apply_brief_name takes the lock and checks the chat again.
                forget_sessions()
                entry = next((item for item in current_sessions() if item['id'] == pane), None)
                if entry is None:
                    raise ValueError('That tab has closed.')
                _check_tab_write(entry, thread)
                if not thread or thread != entry.get('thread') or entry.get('pending_conversation'):
                    raise ValueError('The conversation changed. Reload and try again.')
                if entry.get('agent') not in ('claude', 'codex'):
                    raise ValueError('Tab briefs work for Claude and Codex tabs.')
                if action == 'save':
                    record = tab_brief.BRIEFER.save(thread, body.get('description'))
                else:
                    messages = brief_messages(entry)
                    record = tab_brief.BRIEFER.write(entry, messages, apply_brief_name, brief_enabled, manual=True)
                forget_sessions()
                self.respond(200, {'brief': tab_brief.public(record)})
                return
            if self.path == '/mobile/api/pane-icon/draw':
                # Claude draws a new icon (pane_icons.draw, a small model, about 10 s) and the pane wears it.
                pane, label, hint = body.get('pane'), body.get('label'), body.get('hint', '')
                if not isinstance(pane, str) or not re.fullmatch(r'%[0-9]+', pane):
                    raise ValueError('Select a pane.')
                if not isinstance(label, str) or not isinstance(hint, str) or len(hint) > 200:
                    raise ValueError('Use up to 200 characters to describe the icon.')
                icon = 'svg-' + pane_icons.draw(label, hint)
                with pane_write():
                    result = subprocess.run([paths.TMUX, 'set-option', '-p', '-t', pane, '@chat_icon', icon, ';',
                                             'set-option', '-p', '-t', pane, '@chat_icon_by', 'user'], capture_output=True, text=True, timeout=5)
                if result.returncode:
                    raise RuntimeError('Could not set the icon. The pane may have closed.')
                forget_sessions()
                self.respond(200, {'pane': pane, 'icon': icon})
                return
            if self.path == '/mobile/api/pane-icon':
                # icon: a lucide icon name or svg-<name> (pane_icons.py); '' shows the agent's own icon again.
                pane, icon = body.get('pane'), body.get('icon')
                if not isinstance(pane, str) or not re.fullmatch(r'%[0-9]+', pane):
                    raise ValueError('Select a pane.')
                if not isinstance(icon, str) or (icon and not agents.ICON.fullmatch(icon)):
                    raise ValueError('Pick an icon from the list.')
                # @chat_icon_by tells the agent the person picked it, so it leaves the icon alone (projects.render).
                command = (['set-option', '-p', '-t', pane, '@chat_icon', icon, ';', 'set-option', '-p', '-t', pane, '@chat_icon_by', 'user'] if icon
                           else ['set-option', '-p', '-t', pane, '-u', '@chat_icon', ';', 'set-option', '-p', '-t', pane, '-u', '@chat_icon_by'])
                with pane_write():
                    result = subprocess.run([paths.TMUX, *command], capture_output=True, text=True, timeout=5)
                if result.returncode:
                    raise RuntimeError('Could not set the icon. The pane may have closed.')
                forget_sessions()
                self.respond(200, {'pane': pane, 'icon': icon})
                return
            if self.path == '/mobile/api/side-shell':
                # A plain shell in the pane's folder, in Tether's own tmux session. pane: the shell the panel shows now.
                # folder: a Files explorer path ("Terminal here"); it must be a folder inside the files root, not a secret one.
                shell, new, folder = body.get('pane'), body.get('new') is True, body.get('folder')
                program = body.get('program')
                if program is not None and (program != 'btop' or not host_stats.enabled() or TTYD_PORT <= 0):
                    raise ValueError('Host terminal is unavailable.')
                if shell is not None and not (isinstance(shell, str) and side_shells.PANE.fullmatch(shell)):
                    raise ValueError('Select a shell.')
                folder = str(paths.HOME) if program else side_shells.folder_in_root(folder) if folder is not None else agent_folder(choose(body.get('session'), allow_stale=False))
                with pane_write():
                    pane = side_shells.open_shell(folder, shell, new, program=program, compact=body.get('compact') is True)
                self.respond(200, {'pane': pane})
                return
            if self.path == '/mobile/api/side-shell/end':
                with pane_write():
                    if 'pane' in body:
                        side_shells.end_shell(body.get('pane'))
                        response = {'ended': True}
                    else:
                        response = {'ended': True, 'panes': side_shells.end_shells(body.get('which'))}
                self.respond(200, response)
                return
            if self.path == '/mobile/api/split':
                pane, direction = body.get('session'), body.get('direction')
                if not isinstance(pane, str) or not re.fullmatch(r'%[0-9]+', pane) or direction not in ('right', 'down'):
                    raise ValueError('Select a pane and split right or down.')
                cwd = chat_folder(body['cwd']) if 'cwd' in body else None
                choose(pane, allow_stale=False)
                group = body.get('group')  # "+" in a group: "" = Unstacked, or a group id of the pane's session
                if group is not None:
                    try:
                        if group != '':
                            groups.find_in_session_of(pane, group)
                    except groups.GroupError as exc:
                        self.respond(exc.status, {'error': str(exc)})
                        return
                with pane_write():
                    new_pane = new_window_after(pane, subprocess.run, group=group, by_user=True,
                                                **({'cwd': cwd} if cwd is not None else {}))
                self.respond(201, {'pane': new_pane})
                return
            if self.path == '/mobile/api/review-link':
                listed = current_sessions()  # before the lock (B1796)
                with pane_write():
                    tabs = [pane for pane in (body.get('worker'), body.get('reviewer')) if isinstance(pane, str)]
                    result = agent_tabs.link_pair(body, reread_tabs(listed, tabs), last_reply, reset=True)
                self.respond(200, result)
                return
            if self.path == '/mobile/api/review-grant':
                worker, thread = body.get('worker'), body.get('thread')
                entry = next((entry for entry in fresh_sessions() if entry['id'] == worker), None)
                if entry is None or 'thread' not in body or helper_tabs._thread(entry) != thread:
                    raise ValueError('The worker conversation changed. Reload and try again.')
                self.respond(200, {'limit': review_links.grant(worker, thread, body.get('token'))})
                return
            if self.path == '/mobile/api/review-stop':
                worker, reviewer = agent_tabs.review_pair(body)
                self.respond(200, {'stopped': review_links.remove(worker, reviewer)})
                return
            if self.path == '/mobile/api/review-stalled':
                # Both tabs must still show the conversations of the stalled review (B1051). A new scan, not the
                # one-second cache: a conversation switch just before the click must refuse.
                if not all(isinstance(body.get(key), str) and re.fullmatch(r'%[0-9]+', body[key])
                           for key in ('worker', 'reviewer')):
                    raise ValueError('This review is no longer stalled.')
                by_id = {entry['id']: entry for entry in sessions(refresh=True)}
                worker, reviewer = by_id.get(body['worker']), by_id.get(body['reviewer'])
                if worker is None or reviewer is None:
                    raise ValueError('This review is no longer stalled.')
                review_links.resume_stalled(body.get('worker'), body.get('reviewer'), body.get('id'),
                                            body.get('action'), last_reply=last_reply, reviewer_entry=reviewer,
                                            conversations=(helper_tabs._thread(worker), helper_tabs._thread(reviewer)))
                self.respond(200, {'ok': True})
                return
            if self.path in ('/mobile/api/continue-preview', '/mobile/api/continue'):
                identifier = body.get('session')
                if not isinstance(identifier, str) or not re.fullmatch(r'%[0-9]+', identifier):
                    raise ValueError('Select a chat to continue.')
                # The preview only reads. Only the real handoff opens a pane.
                with nullcontext() if self.path.endswith('preview') else pane_write():
                    entries = current_sessions()
                    entry = next((item for item in entries if item['id'] == identifier), None)
                    if entry is None:
                        raise ValueError('That session has ended.')
                    _check_tab_write(entry, body.get('thread'))
                    if body.get('thread') != entry.get('thread'):
                        raise ValueError('The conversation changed. Reload before continuing.')
                    if self.path == '/mobile/api/continue':
                        existing = continuations.receipt(entry, body, entries)
                        if existing:
                            self.respond(200, {'pane': existing})
                            return
                    state = live_status(entry)['state']
                    data = continuations.decorate(entry, marked_snapshot(entry))
                    if data.get('busy') and entry['agent'] != 'antigravity':  # agy: live_status decides (B1621)
                        state = 'Working'
                    continuations.validate(entry, body, state)
                    goal = live_state.codex_goal(entry) if entry['agent'] == 'codex' else live_state.for_thread(entry.get('thread')).get('goal')
                    preview = continuations.preview(entry, body['target'], data.get('messages') or [], goal)
                    if self.path.endswith('preview'):
                        self.respond(200, preview)
                        return
                    if body.get('version') != preview['version']:
                        raise ValueError('The chat changed after the preview. Preview the handoff again.')
                    # Repeat process identity and live state immediately before opening the destination.
                    verify(entry)
                    if live_status(entry)['state'] != 'Idle':
                        raise ValueError('The chat started work. Wait until it is idle.')
                    fresh = choose(identifier, allow_stale=False)
                    if (fresh.get('owner_pid'), fresh.get('process_start'), fresh.get('thread')) != (entry.get('owner_pid'), entry.get('process_start'), entry.get('thread')):
                        raise ValueError('The agent changed. Reload before continuing.')
                    continuations.check_goal(live_state.codex_goal(entry) if entry['agent'] == 'codex' else live_state.for_thread(entry.get('thread')).get('goal'))
                    folder = agent_folder(entry)
                    new_pane = continuations.begin(entry, body, folder if folder and os.path.isdir(folder) else str(paths.HOME),
                        data.get('messages') or [], preview['brief'], subprocess.run)
                self.respond(201, {'pane': new_pane})
                return
            if self.path in quick_tab.PATHS:
                if self.path == quick_tab.ROUTE_PATH:
                    # No lock: the model call takes seconds and writes nothing.
                    self.respond(200, QUICK_ROUTER.route(body, sessions(), quick_groups(), agent_folder))
                    return
                with pane_write():
                    if self.path == quick_tab.START_PATH:
                        self.respond(201, QUICK_STARTER.start(body, current_sessions(), quick_groups(), agent_folder))
                    else:
                        moved = QUICK_STARTER.move(body, current_sessions(), quick_groups())
                        add_restart_target(moved)
                        self.respond(200, moved)
                return
            if self.path == '/mobile/api/delegate':
                arrived = time.monotonic()
                generation = SESSIONS_GENERATION[0]
                entries = current_sessions()
                delegate.check_place(body)
                job = body.pop('captain_job', None)  # Open as a tab: Captain gives the folder and the first message
                if job is not None:
                    body['cwd'], body['message'] = captain.get_captain().handoff(job)
                entry = delegate.validate(body, entries)
                folder = agent_folder(entry)
                chosen = chat_folder(body['cwd']) if 'cwd' in body else None
                made = worktrees.from_body(body, folder if folder and os.path.isdir(folder) else str(paths.HOME))
                acp_deadline = (arrived + (agy_acp.START_WORKTREE_TOTAL_TIMEOUT if made else agy_acp.START_TOTAL_TIMEOUT)
                                if body.get('channel') == agy_acp.CHANNEL else None)
                # stack: a new stack for the new tab (New stack with a first task). It goes away again when the start fails.
                stack = home = marker = None
                # Making a worktree takes a while, so read the list again, before the lock.
                with worktrees.keeping(made), nullcontext(current_sessions() if made else entries) as entries, \
                        captain.get_captain().taking(job) if job is not None else nullcontext(), pane_write():
                    if acp_deadline is not None and acp_deadline - time.monotonic() <= 0:
                        raise agy_acp.HostError(f'{agy_acp.start_name(body.get("agent"))} start timed out waiting for the write lock.')
                    if made or generation != SESSIONS_GENERATION[0]:
                        entries = reread_tabs(entries, [entry['id']])
                        entry = delegate.validate(body, entries)
                    if 'stack' in body or 'group' in body:
                        home = groups.pane_session(entry['id'])  # a direct start frees the lock: the tab can move or close
                    if 'stack' in body:
                        stack = groups.create(home, body['stack'], by_user=True)
                    elif 'group' in body:
                        groups.check_group(home, body['group'])
                    launch_info = {}
                    try:
                        place = {'cwd': made['path'], 'worktree': made['branch']} if made else {'cwd': chosen} if chosen else {}
                        if stack or 'group' in body:
                            place['group'] = stack['id'] if stack else body['group']
                            if place['group'] and acp_deadline is not None:  # the stack must stay while the host starts
                                marker = groups.start_begin(home, place['group'])
                        pane, name = delegate.start(entry, body, folder if folder and os.path.isdir(folder) else str(paths.HOME),
                                                    run=subprocess.run, recent=lambda: marked_snapshot(entry).get('messages') or [],
                                                    by_user=True,
                                                    **({'deadline': acp_deadline, 'send_lock': SEND_LOCK,
                                                        'reread': partial(reread_tabs, entries)} if acp_deadline is not None else {}),
                                                    **({'entries': entries, 'launch_info': launch_info, **({'worktree_handle': made} if made else {})}
                                                       if body.get('agent') == 'antigravity' else {}),
                                                    **place)
                    except Exception:
                        if stack:
                            try:
                                groups.remove(home, stack['id'])
                            except (groups.GroupError, OSError, subprocess.SubprocessError):
                                pass
                        raise
                    finally:
                        if marker is not None:
                            agent_tabs._end_start(home, marker, subprocess.run)
                warning = (antigravity_accounts.mismatch_warning(entries)
                           if body.get('agent') == 'antigravity' and antigravity_provider._choice()[0] == 'google'
                           else None)
                launch_notice = launch_info.get('fallback_notice')
                self.respond(201, {'pane': pane, 'name': name, **({'worktree': made} if made else {}),
                                   **({'group': stack} if stack else {}),
                                   **({'launch_notice': launch_notice} if launch_notice else {}),
                                   **({'warning': warning} if warning else {})})
                return
            if self.path == '/mobile/api/fork':
                pane = body.get('session')
                if not isinstance(pane, str) or not re.fullmatch(r'%[0-9]+', pane):
                    raise ValueError('Select a chat to copy.')
                entries = current_sessions()
                entry = next((item for item in entries if item['id'] == pane), None)
                if entry is None:
                    raise ValueError('That session has ended. Select another tab.')
                folder = agent_folder(entry)
                with pane_write():
                    new_pane, name = fork_chat(entry, entries, folder if folder and os.path.isdir(folder) else str(paths.HOME))
                self.respond(201, {'pane': new_pane, 'name': name})
                return
            if self.path == '/mobile/api/tab-channel':
                try:
                    with pane_write(bind=False):
                        reply = restart_tab.switch(body, sessions=lambda: discover(settings(), subprocess.run, repair_zoom=False),
                                                   forget_sessions=forget_sessions, run=subprocess.run)
                    forget_sessions()
                except restart_tab.Refused as exc:
                    self.respond(exc.status, {'error': str(exc)})
                    return
                self.respond(200, reply)
                return
            if self.path == '/mobile/api/restart-tab':
                # 200 carries either the restart result or {status: 'confirm', reasons, token, changed}.
                # Refusals keep their error status and do not change the pane.
                try:
                    with pane_write(bind=body.get('thread') is None):
                        reply = restart_tab.restart(body, sessions=lambda: discover(settings(), subprocess.run, repair_zoom=False),
                                                    forget_sessions=forget_sessions, run=subprocess.run)
                except restart_tab.Refused as exc:
                    self.respond(exc.status, {'error': str(exc)})
                    return
                self.respond(200, reply)
                return
            if self.path == '/mobile/api/resume':
                agent = body.get('agent', 'claude')
                if agent not in ('claude', 'codex'):
                    raise ValueError('Choose Claude or Codex.')
                if ('name' in body) == ('after' in body):
                    raise ValueError('Choose exactly one target: name or after.')
                if 'name' in body and not valid_name(body['name']):
                    raise ValueError(NAME_HELP)
                identifier = body.get('id')
                if not isinstance(identifier, str) or not UUID.fullmatch(identifier):
                    raise ValueError('Choose a valid chat id.')
                with pane_write(), sleep_state.reserve_resumes(
                        (identifier,), body.get('name') or 'History', run=subprocess.run) as owned:
                    entries = current_sessions()
                    try:
                        sleep_state.check_thread_owner(identifier, entries, run=subprocess.run, owned=owned)
                    except sleep_state.LiveOwner as exc:
                        # The startup argument can be stale after /clear. Keep the existing preference
                        # for a pane that may now hold the thread when that is the only binding evidence.
                        candidate = next((entry for entry in entries if identifier in entry.get('codex_candidates', ())),
                                         None) if agent == 'codex' and exc.entry.get('codex_binding') == 'resume' else None
                        self.respond(409, {'error': 'That chat is already open.', 'pane': candidate['id']}
                                     if candidate else {'error': str(exc), 'pane': exc.pane})
                        return
                    # A Codex pane that waits between candidate threads (agents.bind_codex) may show this chat: never open it twice.
                    # Point at the pane that surely shows it, then one that may, then a startup-argument or folder guess.
                    live = next((entry for entry in entries if sleep_state.identity(entry) == (agent, identifier)
                                 and entry.get('codex_binding') not in ('resume', 'guess')), None) or next(
                        (entry for entry in entries if agent == 'codex' and identifier in entry.get('codex_candidates', ())), None) or next(
                        (entry for entry in entries if sleep_state.identity(entry) == (agent, identifier)), None)
                    if live is not None:
                        self.respond(409, {'error': 'That chat is already open.', 'pane': live['id']})
                        return
                    chat = history.find_chat(identifier, agent=agent)
                    if chat is None:
                        self.respond(404, {'error': 'Chat not found.'})
                        return
                    cwd = chat['cwd'] if chat['cwd'] and os.path.isdir(chat['cwd']) else str(paths.HOME)
                    if 'after' in body and not any(entry['id'] == body['after'] for entry in entries):
                        raise ValueError('Choose a pane from the live session list to open the chat after.')
                    profile = codex_provider.launch_profile() if agent == 'codex' else None
                    command = resume_command(chat['id'], agent=agent, profile=profile)
                    try:
                        if 'name' in body:
                            name = body['name']
                            pane = resume_session(name, cwd, chat['id'], run=subprocess.run, agent=agent, profile=profile,
                                                  owned=owned)
                        else:
                            name = chat['title'][:60]
                            pane = resume_in_new_window(body['after'], cwd, name, command, thread=chat['id'], owned=owned)
                    except RuntimeError as exc:
                        if 'already exists' not in str(exc):
                            raise
                        self.respond(409, {'error': str(exc)})
                        return
                    result = subprocess.run([paths.TMUX, 'display-message', '-p', '-t', pane, '#{session_id}'],
                                            check=True, capture_output=True, text=True, timeout=5)
                try:
                    chat_hidden.set_chat(agent, chat['id'], False)
                except OSError as exc:  # The chat is open by now, so this must not report a failed resume.
                    print(f'Could not unhide a resumed chat: {exc}', file=sys.stderr, flush=True)
                self.respond(201, {'session': result.stdout.strip(), 'pane': pane, 'name': name})
                return
            if self.path == '/mobile/api/push/mute':
                self.respond(200, {'muted': push.set_muted(body.get('session'), body.get('muted'))})
                return
            if self.path == '/mobile/api/push/level':
                self.respond(200, {'levels': push.set_level(body.get('session'), body.get('level'))})
                return
            if self.path == '/mobile/api/push/settings':
                self.respond(200, {'delivery': push.set_delivery(body.get('delivery'))})
                return
            if self.path.startswith('/mobile/api/push/'):
                if not push.available():
                    raise RuntimeError('Push notifications are not installed on the server.')
                if self.path.endswith('/subscribe'):
                    push.subscribe(body.get('subscription'))
                elif self.path.endswith('/unsubscribe'):
                    if isinstance(body.get('endpoint'), str):
                        push.unsubscribe(body['endpoint'])
                else:
                    delivered = push.send_all({'title': 'Tether', 'body': 'Notifications are working.', 'tag': 'test', 'priority': 'important', 'url': '/mobile/'})
                    self.respond(200, {'accepted': True, 'delivered': delivered})
                    return
                self.respond(200, {'accepted': True})
                return
            if self.path == '/mobile/api/model' and 'ultracode' not in body:
                # Row IDs are positions. Require a label before looking up the pane.
                label = body.get('label')
                if not isinstance(label, str) or not label.strip():
                    raise ValueError('Refresh the page, then choose the model again.')
            if self.path == '/mobile/api/input-draft':
                session, thread, action, token = (body.get(key) for key in ('session', 'thread', 'action', 'token'))
                if (not isinstance(session, str) or not re.fullmatch(r'%[0-9]+', session) or 'thread' not in body
                        or action not in ('send', 'clear') or not isinstance(token, str) or not token):
                    raise ValueError('Invalid request.')
                try:
                    with SEND_LOCK:
                        config = choose(session, allow_stale=False)
                        with screen_write(config, body):
                            _check_tab_write(config, thread)
                            if thread != config.get('thread'):
                                raise ConversationChanged(SEND_CONVERSATION_CHANGED)
                            result = input_draft_action(config, action, token, subprocess.run, from_mak=_mak_delivery(self))
                except ConversationChanged:
                    self.respond(409, {'error': SEND_CONVERSATION_CHANGED})
                else:
                    self.respond(*result)
                return
            starting = self.path == '/mobile/api/start'
            shell_mode = self.path == '/mobile/api/message' and body.get('mode') == 'shell'
            session, thread = body.get('session'), body.get('thread')
            resume_check = _prepare_resume_message(message, shell=True, pane=session) if shell_mode else None
            config = None
            if resume_check is None:
                with send_timing.phase('choose'):
                    if self.path == '/mobile/api/message':
                        config = send_target(session, thread)
                    else:
                        config = choose(session, allow_stale=False)
            if starting or shell_mode:
                arrived = time.monotonic()
                agent = body.get('agent') if starting else None
                profile = codex_provider.launch_profile() if agent == 'codex' else None
                credential = antigravity_provider.launch(config) if agent == 'antigravity' else None
                with SEND_LOCK:
                    if resume_check is not None:
                        entries = _resume_entries()
                        config = choose(session, entries=entries)
                    _check_tab_write(config, thread)
                    if thread != config.get('thread'):
                        self.respond(409, {'error': SEND_CONVERSATION_CHANGED})
                        return
                    if starting:
                        if agent == 'antigravity' and body.get('channel') == agy_acp.CHANNEL:
                            if config['agent'] != 'shell':
                                raise ValueError('Choose an empty shell tab to start Antigravity.')
                            folder = config.get('cwd') or str(paths.HOME)
                            if credential not in (None, antigravity_provider.VERTEX):
                                raise ValueError(agy_acp.UNSUPPORTED_CREDENTIAL)
                            agy_acp.require_trusted(folder, credential=credential)
                            import terminal_input
                            if terminal_input.idle_shell_prompt(config, subprocess.run) is None:
                                raise RuntimeError('There is terminal input or an unrecognized shell prompt. Clear it before starting an agent.')
                            deadline = arrived + agy_acp.START_READY_TIMEOUT
                            if deadline - time.monotonic() <= 0:
                                raise agy_acp.HostError(f'{agy_acp.start_name(body.get("agent"))} start timed out waiting for the write lock.')
                            want_full_auto = delegate.agy_full_auto()
                            sandbox = terminal_input._sandbox_decision(credential, want_full_auto)
                            acp_full_auto = want_full_auto and sandbox['mode'] == 'auto'
                            fallback_notice = antigravity_provider.default_fallback_notice(sandbox)
                            cmd = agy_acp.host_command(folder, pane=config['id'], full_auto=acp_full_auto,
                                                       credential=credential)
                            subprocess.run([paths.TMUX, 'set-option', '-p', '-t', config['id'],
                                            '@agent_channel', agy_acp.CHANNEL],
                                           check=True, capture_output=True, timeout=5)
                            if fallback_notice:
                                subprocess.run([paths.TMUX, 'set-option', '-p', '-t', config['id'],
                                                '@agy_launch_notice', fallback_notice],
                                               check=False, capture_output=True, timeout=5)
                            else:
                                subprocess.run([paths.TMUX, 'set-option', '-p', '-u', '-t', config['id'],
                                                '@agy_launch_notice'],
                                               check=False, capture_output=True, timeout=5)
                            subprocess.run([paths.TMUX, 'set-option', '-p', '-u', '-t', config['id'],
                                            '@agy_launch_notice_proc'],
                                           check=False, capture_output=True, timeout=5)
                            try:
                                agy_acp.record_project_revision(config['id'], run=subprocess.run)
                                subprocess.run([paths.TMUX, 'send-keys', '-t', config['id'], '-l', cmd],
                                               check=True, capture_output=True, timeout=5)
                                subprocess.run([paths.TMUX, 'send-keys', '-t', config['id'], 'Enter'],
                                               check=True, capture_output=True, timeout=5)
                                remaining = deadline - time.monotonic()
                                if remaining <= 0:
                                    raise agy_acp.HostError('Antigravity ACP start timed out while waiting for readiness.')
                                with delegate.starting(config['id'], SEND_LOCK):
                                    agy_acp.wait_ready(config['id'], timeout=remaining, run=subprocess.run)
                            except Exception:
                                agy_acp.close_host(config['id'], run=subprocess.run)
                                agy_acp.clear_pane_markers(config['id'], run=subprocess.run)
                                raise
                            self.respond(200, {'accepted': True, 'channel': agy_acp.CHANNEL,
                                               'acp_note': agy_acp.FILE_EDITS_LABEL,
                                               **({'launch_notice': fallback_notice} if fallback_notice else {})})
                            return
                        if config.get('agent_channel') == agy_acp.CHANNEL:
                            agy_acp.clear_pane_markers(config['id'], run=subprocess.run)
                        notice = start_agent(config, agent, profile=profile, credential=credential)
                        launch_notice = notice if isinstance(notice, str) and notice else None
                        self.respond(200, {'accepted': True, **({'launch_notice': launch_notice} if launch_notice else {})})
                        return
                    if config['agent'] == 'shell':
                        with ask_bridge.screen_reply(config, possible_claude=True):
                            # The pane may have launched an agent while this request waited for SEND_LOCK.
                            live = config if resume_check is not None else next(
                                (entry for entry in fresh_sessions() if entry['id'] == config['id']), None)
                            if (not live or live['agent'] != 'shell' or live.get('pane_start') != config.get('pane_start')):
                                self.respond(409, {'error': 'The shell changed. Reload its tab before sending.'})
                                return
                            if resume_check is None:
                                shell_submit(live, message.strip())
                            else:
                                _check_resume_message(resume_check, entries)
                                with sleep_state.reserve_resumes(resume_check[0], live['id'], run=subprocess.run, pending=True):
                                    shell_submit(live, message.strip())
                        self.respond(200, {'accepted': True, 'delivery': 'shell'})
                        return
            else:
                _check_tab_write(config, thread)
                legacy_stop = self.path == '/mobile/api/subagent-stop' and 'thread' not in body and not (
                    config['agent'] == 'claude' and ask_bridge.enabled())
                if not legacy_stop and thread != config.get('thread'):
                    self.respond(409, {'error': SEND_CONVERSATION_CHANGED})
                    return
            if not config.get('writable'):
                raise RuntimeError('Messaging is unavailable for this session.')
            if self.path in CLAUDE_SCREEN_WRITES and config['agent'] in agy_acp.ADAPTED and agy_acp.is_acp(config):
                self.respond(409, {'error': agy_acp.screen_write_refused(config)})
                return
            if self.path == '/mobile/api/subagent-stop':
                with SEND_LOCK, screen_write(config, body):
                    pane_transition.check(config['id'])
                    result = subagent_stop.stop(config, body.get('id'))
                self.respond(200, result)
                return
            if self.path == '/mobile/api/model-options' and not model_picker.reads_terminal(config):
                self.respond(200, _listed_models(config, refresh=body.get('refresh') is True))
                return
            if self.path == '/mobile/api/model' and 'ultracode' in body:
                message = _set_ultracode(config, body)
                if choose(config['id'], refresh=True).get('thread') != thread:
                    self.respond(409, {'error': SEND_CONVERSATION_CHANGED})
                    return
                self.respond(200, {'applied': True, 'message': message, 'ultracode': body['ultracode']})
                return
            if self.path in ('/mobile/api/model-options', '/mobile/api/model'):
                with SEND_LOCK, screen_write(config, body):
                    pane_transition.check(config['id'])
                    if self.path == '/mobile/api/model-options':
                        result = model_picker.options(config)
                    else:
                        model, effort = body.get('model'), body.get('effort')
                        active = body.get('active', False)
                        if (not isinstance(model, str) or not model
                                or (effort is not None and not isinstance(effort, str))
                                or not isinstance(active, bool)):
                            raise ValueError('Choose a model first.')
                        result = model_picker.apply(config, model, effort or None, label=body['label'], active=active)
                self.respond(200, result)
                return
            if self.path == '/mobile/api/mode':
                if config['agent'] not in ('claude', 'antigravity') and not agy_acp.is_acp(config):
                    raise ValueError('Modes are for Claude, Antigravity and direct Codex sessions.')
                if (config['agent'] == 'antigravity' and config.get('agent_channel') != agy_acp.CHANNEL
                        and body.get('mode') in footer.AGY_MODES):
                    _wait_new_agy_modes(config)  # Before SEND_LOCK: other tabs can send meanwhile.
                with SEND_LOCK, screen_write(config, body):
                    pane_transition.check(config['id'])
                    if config.get('agent_channel') == agy_acp.CHANNEL:
                        result = agy_acp.set_mode(config, body.get('mode'))
                        self.respond(200, result)
                        return
                    verify(config)
                    press_btab = lambda: subprocess.run([paths.TMUX, 'send-keys', '-t', config['id'], 'BTab'],
                                                        check=True, capture_output=True, timeout=5)
                    if config['agent'] == 'antigravity':
                        # A pending approval or trust prompt refuses first, with its own message, before any read
                        # of the mode footer and before Shift+Tab (the other write routes do the same).
                        # busy_ok=True lets Shift+Tab cycle modes mid-turn while still refusing approvals and panels.
                        import terminal_input
                        terminal_input.prompt_draft(config, subprocess.run, busy_ok=True)
                        result = footer.set_antigravity_mode(lambda: _read_agy_mode(config), press_btab, body.get('mode'))
                    else:
                        def read_mode():
                            return footer.mode_screen(capture(config, styled=True))
                        result = footer.set_mode(read_mode, press_btab, body.get('mode'),
                                                 version=agent_version(config))
                self.respond(200, result)
                return
            if self.path == '/mobile/api/key':
                key = body.get('key')
                if key not in ('C-c', 'Up', 'Down', 'Left', 'Right', 'Enter', 'Escape', 'Tab', 'BTab', 'Space', 'y', 'n', 'r', 'f', *'0123456789'):
                    self.respond(400, {'error': 'Invalid key.'})
                    return
                with SEND_LOCK, screen_write(config, body):
                    pane_transition.check(config['id'])
                    if config['agent'] in agy_acp.ADAPTED and agy_acp.is_acp(config):
                        if key != 'Escape' or body.get('stop') is not True:
                            self.respond(409, {'error': agy_acp.screen_write_refused(config)})
                            return
                        agy_acp.stop_turn(config, turn=body.get('turn'))
                        self.respond(200, {'accepted': True, **agy_acp.take_unsent(config)})
                        return
                    elif config['agent'] == 'claude':
                        screen_prompt = body.get('screenPrompt')
                        if body.get('card') is True:
                            if not isinstance(screen_prompt, str) or not screen_prompt or key not in '0123456789':
                                raise ScreenPromptChanged(config)
                            card_key(config, key, screen_prompt=screen_prompt)
                        elif 'permissionsTab' in body:
                            if key != 'Right':
                                raise ScreenPromptChanged(config)
                            choose_permissions_tab(config, screen_prompt, body['permissionsTab'])
                        elif key == 'Escape' and body.get('stop') is True and screen_prompt is None:
                            from terminal_input import stop_turn
                            self.respond(200, {'accepted': True, **stop_turn(config, require_working=True)})
                            return
                        else:
                            verify(config)
                            kind = verify_screen_key(config, screen_prompt, key) if key != 'C-c' else None
                            try:
                                subprocess.run([paths.TMUX, 'send-keys', '-t', config['id'], key],
                                               check=True, capture_output=True, timeout=5)
                            finally:
                                if kind == 'approval' and key in ('Enter', 'Escape'):
                                    import approval_identity
                                    approval_identity.answered(config)
                            if key == 'Escape':
                                escape_sent(config)
                    elif config['agent'] == 'antigravity' and key == 'Escape' and body.get('stop') is True:
                        from terminal_input import stop_antigravity
                        if config.get('agent_channel') == agy_acp.CHANNEL:
                            stop_antigravity(config, turn=body.get('turn'))
                            self.respond(200, {'accepted': True, **agy_acp.take_unsent(config)})
                            return
                        else:
                            stop_antigravity(config)
                    elif config.get('agent_channel') == agy_acp.CHANNEL:
                        self.respond(409, {'error': agy_acp.screen_write_refused(config)})
                        return
                    elif config['agent'] == 'antigravity' and key == 'Escape' and body.get('escape') != 'key':
                        # B911: a page from before the Stop check sends Stop as a bare Escape. Pages now mark an
                        # intended Escape key, so refuse an unmarked one until the page reloads.
                        self.respond(409, {'error': AGY_ESCAPE_OLD_PAGE})
                        return
                    else:
                        verify(config)
                        if config['agent'] == 'antigravity':
                            from terminal_input import require_antigravity_key_screen
                            require_antigravity_key_screen(config, key, subprocess.run)
                        if key == 'r':
                            self.respond(400, {'error': 'Open Recently blocked first.'})
                            return
                        if key == 'f':
                            self.respond(400, {'error': 'Open a finished side question first.'})
                            return
                        if config['agent'] == 'codex':
                            # On the model picker only Cancel passes, bound to the card the user saw (review r2 #2).
                            # Every other key is bound to the card or the composer the user saw (B1334).
                            from terminal_input import codex_key_check, stop_codex, MenuChanged
                            revision = body.get('revision')
                            try:
                                if not (revision is None or isinstance(revision, str)
                                        and re.fullmatch('[a-f0-9]{64}', revision)):
                                    raise MenuChanged('The question changed or is no longer open.')
                                if key == 'Escape' and body.get('stop') is True:
                                    stop_codex(config, subprocess.run)
                                    self.respond(200, {'accepted': True})
                                    return
                                codex_key_check(config, key, revision, subprocess.run,
                                                screen_prompt=body.get('screenPrompt'))
                            except MenuChanged as exc:
                                self.respond(409, {'error': str(exc)})
                                return
                        subprocess.run([paths.TMUX, 'send-keys', '-t', config['id'], key],
                                       check=True, capture_output=True, timeout=5)
                self.respond(200, {'accepted': True})
                return
            if self.path == '/mobile/api/dialog':
                # One action of a Claude dialog card. claude_dialog reads the screen again and sends only keys the dialog offers.
                if config['agent'] != 'claude':
                    raise ValueError('Dialogs are for Claude sessions.')
                import claude_dialog
                try:
                    with SEND_LOCK, screen_write(config, body):
                        pane_transition.check(config['id'])
                        if not body.get('screenPrompt'):
                            raise ScreenPromptChanged(config)
                        verify(config)
                        claude_dialog.act(config, body, require_binding=True)
                except claude_dialog.Changed as exc:
                    self.respond(409, {'error': str(exc)})
                    return
                self.respond(200, {'accepted': True})
                return
            if self.path == '/mobile/api/menu':
                choice, label, answer = body.get('choice'), body.get('label'), body.get('answer')
                revision = body.get('revision')
                if (not isinstance(choice, int) or isinstance(choice, bool) or not (label is None or isinstance(label, str))
                        or not (answer is None or isinstance(answer, str) and (answer.strip() or not answer))
                        or not (revision is None or isinstance(revision, str) and re.fullmatch('[a-f0-9]{64}', revision))):
                    raise ValueError('Choose an option first.')
                if answer is not None and any(ord(c) < 32 and c not in '\n\t' or ord(c) == 127 for c in answer):
                    raise ValueError('The answer contains terminal control characters.')
                from terminal_input import MenuChanged, menu_refusal
                try:
                    with SEND_LOCK, screen_write(config, body):
                        pane_transition.check(config['id'])
                        if config.get('agent_channel') == agy_acp.CHANNEL and agy_acp.is_agent_cli_request(self.headers):
                            self.respond(403, {'error': f'Only a browser request can answer a question from {agy_acp.agent_name(config)}.'})
                            return
                        if revision is None:
                            raise MenuChanged(menu_refusal(config))
                        # False: a multi-select answer was typed or removed, and the question still waits for Done.
                        result = menu_choose(config, choice, label=label, answer=answer, revision=revision)
                        submitted = result is not False
                        if submitted and answer:
                            task_user_delivery(config)
                        # True: the transcript records the reply. A header proves nothing without the socket proof.
                        if result is True and _mak_request(self.headers) and answer_gate.from_mak(self):
                            _restart_saved_review(config, self.headers)
                except MenuChanged as exc:
                    self.respond(409, {'error': str(exc)})
                    return
                if submitted:
                    attention.STORE.clear(config['id'], config.get('thread'))
                self.respond(200, {'accepted': True})
                return
            if self.path == '/mobile/api/pick':
                from terminal_input import MenuChanged
                try:
                    with SEND_LOCK, screen_write(config, body):
                        pane_transition.check(config['id'])
                        revision, binding = body.get('revision'), body.get('screenPrompt')
                        if config['agent'] == 'claude' and revision is None and not binding:
                            raise ScreenPromptChanged(config)
                        picker_choose(config, body.get('row'), body.get('labels'), then=body.get('then', 'Enter'),
                                      heading=body.get('heading'), revision=revision,
                                      ticked=body.get('ticked'), screen_prompt=binding if config['agent'] == 'claude' else None)
                except MenuChanged as exc:
                    self.respond(409, {'error': str(exc)})
                    return
                if body.get('then', 'Enter') == 'Enter':
                    attention.STORE.clear(config['id'], config.get('thread'))
                self.respond(200, {'accepted': True})
                return
            if self.path == '/mobile/api/type':
                with SEND_LOCK, screen_write(config, body):
                    pane_transition.check(config['id'])
                    if config['agent'] == 'claude' and not isinstance(body.get('login_url'), str):
                        # Raw text on a Claude screen is a key press: "1" chooses row 1 of an approval. Only the
                        # sign-in code is typed, and type_text binds it to the sign-in prompt the card showed.
                        raise ScreenPromptChanged(config)
                    from terminal_input import MenuChanged
                    try:
                        type_text(config, body.get('text'), enter=body.get('enter') is True,
                                  login_url=body.get('login_url'), screen_prompt=body.get('screenPrompt'))
                    except MenuChanged as exc:  # a Codex screen that is not the one the user saw (B1170, B1334)
                        self.respond(409, {'error': str(exc)})
                        return
                    if body.get('enter') is True and not body.get('login_url'):
                        task_user_delivery(config)
                if body.get('enter') is True:
                    attention.STORE.clear(config['id'], config.get('thread'))
                self.respond(200, {'accepted': True})
                return
            if self.path == '/mobile/api/unqueue':
                try:
                    with SEND_LOCK, screen_write(config, body):
                        pane_transition.check(config['id'])
                        if agy_acp.is_acp(config):
                            if not isinstance(body.get('id'), str):
                                self.respond(409, {'error': 'Reload this page before you cancel a queued message.'})
                                return
                            text = agy_acp.unqueue(config, id=body['id'])['text']
                        elif config['agent'] == 'codex':
                            text = codex_queue.pull_back(config, body.get('expect'), body.get('count'), started=started)
                        else:
                            text = unqueue(config)
                except codex_queue.ClearIncomplete as exc:
                    self.respond(200, {'text': exc.text, 'kept': str(exc)})
                except DraftKept as exc:
                    self.respond(200, {'text': '', 'kept': str(exc)})
                else:
                    self.respond(200, {'text': text})
                return
            if self.path == '/mobile/api/clear-draft':
                with SEND_LOCK, screen_write(config, body):
                    pane_transition.check(config['id'])
                    terminal_clear_draft(config)
                self.respond(200, {'accepted': True})
                return
            if self.path == '/mobile/api/approval':
                op_id = body.get('op_id')
                confirm_token = body.get('confirm_token')
                op_claimed = False
                op_settled = False
                try:
                    if op_id is not None or confirm_token is not None:
                        decision = body.get('decision')
                        action_raw = body.get('action')
                        if decision is None and action_raw in ('approve', 'reject', 'deny'):
                            decision = 'approve' if action_raw == 'approve' else 'deny'
                        elif decision in ('approve', 'deny') and action_raw in ('approve', 'reject', 'deny'):
                            expected_action = 'approve' if decision == 'approve' else 'reject'
                            actual_action = 'approve' if action_raw == 'approve' else 'reject'
                            if expected_action != actual_action:
                                raise write_auth.ConfirmError(
                                    'Confirmation does not match this action.', status=409, reason='binding_mismatch'
                                )
                        confirm_binding = (
                            write_auth.approval_binding(config['id'], body.get('approval'), decision)
                            if confirm_token is not None
                            else None
                        )
                        auth_result = write_auth.authorize_pane_write(
                            _live_write_target(config),
                            expected_thread=thread,
                            expected_hold_epoch=body.get('holdEpoch'),
                            confirm_token=confirm_token,
                            confirm_binding=confirm_binding,
                            op_id=op_id,
                        )
                        if auth_result['status'] == 'replay':
                            receipt = auth_result['receipt'] or {}
                            payload = dict(receipt.get('result') or {'accepted': True})
                            status_code = payload.pop('_http_status', 200)
                            payload['replayed'] = True
                            self.respond(status_code, payload)
                            return
                        op_claimed = auth_result['op_claimed']
                    with SEND_LOCK, screen_write(config, body):
                        pane_transition.check(config['id'])
                        if config.get('agent_channel') == agy_acp.CHANNEL and agy_acp.is_agent_cli_request(self.headers):
                            self.respond(403, {'error': f'Only a browser request can answer an approval from {agy_acp.agent_name(config)}.'})
                            return
                        if config['agent'] == 'claude' and not body.get('approval'):
                            raise ScreenPromptChanged(config)
                        tab = delegate.source_title(config, fallback=config['id'])

                        def answer_record(action):
                            kind = 'approval.approve' if action == 'approve' else 'approval.deny'
                            summary = 'Approved' if action == 'approve' else 'Denied'
                            audit.record(kind, f'{summary} a permission prompt in {tab}', tab=tab, action=action)

                        extra_acp = ({
                            'option_id': body.get('option_id'),
                            'request_id': body.get('request_id'),
                            'tool_call_id': body.get('tool_call_id'),
                            'instance': body.get('instance'),
                        } if config.get('agent_channel') == agy_acp.CHANNEL else {})
                        respond_approval(config, body.get('approval'), body.get('action'), choice=body.get('choice'),
                                         feedback=body.get('feedback'), on_answer=answer_record, **extra_acp)
                        if body.get('feedback') is not None:
                            task_user_delivery(config)
                    attention.STORE.clear(config['id'], config.get('thread'))
                    payload = {'accepted': True}
                    if op_id is not None:
                        payload['op_id'] = op_id
                    if op_claimed:
                        settle_op(op_id, payload)
                        op_settled = True
                    self.respond(200, payload)
                except write_auth.ConfirmError as exc:
                    self.respond(exc.status, {'error': str(exc), 'reason': exc.reason})
                except write_auth.StaleTarget as exc:
                    self.respond(exc.status, {'error': str(exc), 'stale': True, 'reason': exc.reason})
                finally:
                    if op_claimed and not op_settled:
                        write_auth.abort_op(op_id)
            else:
                op_id = body.get('op_id') if self.path == '/mobile/api/message' else None
                confirm_token = body.get('confirm_token') if self.path == '/mobile/api/message' else None
                op_claimed = False
                op_settled = False
                try:
                    if self.path == '/mobile/api/message' and (op_id is not None or confirm_token is not None):
                        backlog_item = body.get('backlog_item')
                        if confirm_token is not None:
                            if isinstance(backlog_item, str) and backlog_item.strip():
                                confirm_binding = write_auth.message_binding(
                                    config['id'], config.get('thread'), kind='backlog_send', task_id=backlog_item
                                )
                            else:
                                confirm_binding = write_auth.message_binding(
                                    config['id'], config.get('thread'), message, kind='send'
                                )
                        else:
                            confirm_binding = None
                        auth_result = write_auth.authorize_pane_write(
                            _live_write_target(config),
                            expected_thread=thread,
                            expected_hold_epoch=body.get('holdEpoch'),
                            confirm_token=confirm_token,
                            confirm_binding=confirm_binding,
                            op_id=op_id,
                        )
                        if auth_result['status'] == 'replay':
                            receipt = auth_result['receipt'] or {}
                            payload = dict(receipt.get('result') or {'accepted': True})
                            status_code = payload.pop('_http_status', 200)
                            payload['replayed'] = True
                            self.respond(status_code, payload)
                            return
                        op_claimed = auth_result['op_claimed']
                    resume_check = _prepare_resume_message(message)
                    resume = {'resume_check': resume_check} if resume_check is not None else {}
                    is_mak = _mak_delivery(self)
                    # A header proves nothing: Mak-only side effects also need the socket proof. Without it the message still goes.
                    if self.path == '/mobile/api/message' and not shell_mode and is_mak and _mak_reply(self.headers, message, config['agent']):
                        resume['on_sent'] = partial(_restart_saved_review, config, self.headers)
                    if self.path == '/mobile/api/message' and is_mak and cleared_chats.COMMAND.match(message.strip()):
                        resume['clear'] = True
                    agy_acp.take_sent_queue_id()  # B1942: drop an id a failed earlier send left on this thread
                    try:
                        with nullcontext() if is_mak else _agent_delivery(config):
                            delivery = send_text(config, message, user=is_mak, **resume)
                    except restart_tab.Refused as exc:  # no fresh chat after /clear: the text says what the tab has now
                        self.respond(exc.status, {'error': str(exc)})
                        return
                    except ConversationChanged as exc:
                        if self.path != '/mobile/api/message':
                            raise
                        unsent = {'unsent': exc.unsent_note} if getattr(exc, 'unsent_note', '') else {}
                        self.respond(409, {'error': with_unsent_note(SEND_CONVERSATION_CHANGED, exc), **unsent})
                        return
                    except DeliveryUnknown as exc:
                        payload = {'error': str(exc), 'delivery': 'unknown', 'evidence': exc.evidence}
                        if op_id is not None:
                            payload['op_id'] = op_id
                        if op_claimed:
                            settle_op(op_id, dict(payload, _http_status=503))
                            op_settled = True
                        self.respond(503, payload)
                        return
                    except DeliveryUncertain as exc:
                        # Enter was pressed, so a replay gets this answer and sends nothing (B1658). The body is the
                        # one that the handler at the end of do_POST gives the first request.
                        if op_claimed:
                            settle_op(op_id, {'error': str(exc), 'draft': False,
                                              'code': 'delivery-unconfirmed', '_http_status': 503})
                            op_settled = True
                        raise
                    payload = {'accepted': True, 'delivery': delivery}
                    queue_id = agy_acp.take_sent_queue_id()
                    if queue_id is not None:  # B1942: the page binds its bubble to this host entry
                        payload['queue_id'] = queue_id
                    if op_id is not None:
                        payload['op_id'] = op_id
                    if op_claimed:  # before any other step: a later failure must not release a delivered send
                        settle_op(op_id, payload)
                        op_settled = True
                    if is_mak:
                        attention.STORE.clear(config['id'], config.get('thread'))  # you answered the tab
                    self.respond(200, payload)
                except write_auth.ConfirmError as exc:
                    self.respond(exc.status, {'error': str(exc), 'reason': exc.reason})
                except write_auth.StaleTarget as exc:
                    self.respond(exc.status, {'error': str(exc), 'stale': True, 'reason': exc.reason})
                finally:
                    if op_claimed and not op_settled:
                        write_auth.abort_op(op_id)
        except pane_transition.Conflict as exc:
            self.respond(409, {'error': str(exc)})
        except undo.CloseInterrupted as exc:
            task_tree_api.interrupted_response(self, exc)
        except captain.CaptainError as exc:
            self.respond(exc.status, {'error': str(exc)})
        except ask_bridge.HoldConflict as exc:
            self.respond(409, exc.response())
        except agy_acp.HostStale as exc:
            self.respond(409, {'error': str(exc)})
        except ScreenPromptChanged as exc:
            self.respond(409, {'error': str(exc)})
        except OpenTabToAnswer as exc:
            self.respond(409, {'error': str(exc), 'open': True})
        except TrustCardOpen as exc:  # a Codex folder trust card is on screen: nothing was sent (B1170)
            self.respond(409, {'error': str(exc)})
        except (ValueError, UnicodeError) as exc:
            self.respond(400, {'error': str(exc) if self.path in (*quick_tab.PATHS, coordinator.PATH, ask_bridge.ANSWER_PATH, '/mobile/api/start', '/mobile/api/approval', '/mobile/api/history/hide', '/mobile/api/session', '/mobile/api/tmux-sessions', '/mobile/api/broadcast', '/mobile/api/merge', '/mobile/api/model', '/mobile/api/shell', '/mobile/api/split', '/mobile/api/fork', '/mobile/api/delegate', '/mobile/api/agent-tab', '/mobile/api/continue-preview', '/mobile/api/continue', '/mobile/api/review-stop', '/mobile/api/review-stalled', '/mobile/api/review-link', '/mobile/api/review-grant', '/mobile/api/resume', '/mobile/api/restart-tab', '/mobile/api/tab-channel', '/mobile/api/auto-resume', '/mobile/api/pane-name', coordinator.ROLE_PATH, '/mobile/api/pane-icon', '/mobile/api/pane-icon/draw', tab_brief.PATH, '/mobile/api/mode', '/mobile/api/stop-task', '/mobile/api/side-shell', '/mobile/api/side-shell/end', '/mobile/api/menu', '/mobile/api/pick', '/mobile/api/push/mute', '/mobile/api/push/level', '/mobile/api/push/settings', '/mobile/api/login/start', '/mobile/api/login/code', '/mobile/api/login/cancel', '/mobile/api/accounts/refresh', '/mobile/api/accounts/switch', '/mobile/api/accounts/add-token') else 'Invalid message.'})
        except (OSError, RuntimeError, subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
            if self.browser_left():
                self.close_connection = True
                return
            # The journal keeps why a send was refused; the access log shows only "503".
            cause = f' (cause: {_send_error(exc.__cause__)})' if exc.__cause__ else ''
            print(f'{self.path} refused: {_send_error(exc)}{cause}', file=sys.stderr, flush=True)
            self.respond(503, {'error': str(exc) if isinstance(exc, RuntimeError) else with_unsent_note(
                                   'Could not confirm delivery. Check the terminal before retrying.', exc),
                               'draft': isinstance(exc, DraftError),
                               **({'code': 'draft-unverified'} if isinstance(exc, DraftUnverified) and exc.pasted else {}),
                               # Enter was pressed: the chat checks its transcript and offers no Retry (B1619).
                               **({'code': 'delivery-unconfirmed'} if isinstance(exc, DeliveryUncertain) else {}),
                               **({'unsent': exc.unsent_note} if getattr(exc, 'unsent_note', '') else {})})

    def do_PUT(self):
        self.respond(404, {'error': 'Not found'})

    def do_upload(self):
        """A raw file body for one session; the path of the saved copy goes back so the page can put it in the message."""
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= uploads.LIMIT:
                self.close_connection = True
                self.respond(413, {'error': 'That file is empty or too large (the limit is %d MB).' % (uploads.LIMIT // 1024 // 1024)})
                return
            config = choose(self.headers.get('X-Session'), allow_stale=False)
            if (self.headers.get('X-Thread') or None) != (config.get('thread') or None):  # tmux-chat sends '' for no thread
                self.respond(409, {'error': 'This session changed conversations. Reload its tab before attaching.'})
                return
            if not config.get('writable') or config['agent'] == 'shell':
                raise RuntimeError('Attachments need a running agent in this session.')
            data = self.rfile.read(size)
            target = uploads.save(unquote(self.headers.get('X-Filename', '')), data)
            self.respond(200, {'path': str(target), 'name': target.name, 'size': len(data)})
        except (ValueError, UnicodeError) as exc:
            self.respond(400, {'error': str(exc)})
        except (OSError, RuntimeError) as exc:
            self.respond(503, {'error': str(exc) if isinstance(exc, RuntimeError) else 'Could not save that file.'})

    def do_transcribe(self):
        """A raw audio body from the mic button; the text goes back for the draft. Nothing is typed into a pane."""
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= transcribe.LIMIT:
                self.close_connection = True
                self.respond(413, {'error': 'The recording is empty or too long.'})
                return
            audio = self.rfile.read(size)
            self.respond(200, transcribe.transcribe(audio, self.headers.get('Content-Type', ''), live=self.headers.get('X-Live') == '1', recording=self.headers.get('X-Recording', ''), phrase=self.headers.get('X-Live-Phrase') == '1', hinglish=self.headers.get('X-Hinglish') == '1'))
        except ValueError as exc:
            self.respond(400, {'error': str(exc)})
        except RuntimeError as exc:
            self.respond(503, {'error': str(exc)})

    def do_PATCH(self):
        if self.path.split('?', 1)[0] != friday_proxy.OFFER:
            self.respond(404, {'error': 'Not found'})
            return
        if self.deny():
            return
        if not auth.same_origin(self.headers.get('Origin', ''), self.headers.get('Host', '')) or self.headers.get('X-Codex-Mobile') != '1':
            self.respond(403, {'error': 'Reload the page and try again.'})
            return
        friday_proxy.patch(self)

    def do_DELETE(self):
        if self.path not in ('/mobile/api/tmux-sessions', '/mobile/api/session'):
            self.respond(404, {'error': 'Not found'})
            return
        if self.deny():
            return
        origin = self.headers.get('Origin', '')
        host = self.headers.get('Host', '')
        if not auth.same_origin(origin, host) or self.headers.get('X-Codex-Mobile') != '1':
            self.respond(403, {'error': 'Reload the page and try again.'})
            return
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 4096:
                self.respond(413, {'error': 'Invalid request.'})
                return
            body = json.loads(self.rfile.read(size))
            if self.path == '/mobile/api/session':
                pane = body.get('pane') if isinstance(body, dict) else None
                if not isinstance(pane, str) or not re.fullmatch(r'%[0-9]+', pane):
                    self.respond(400, {'error': 'Select an active chat tab.'})
                    return
                # if_idle (Friday, B613): close only the named chat, and only while it is idle and needs nothing.
                if_idle = body.get('if_idle', False)
                if type(if_idle) is not bool or (if_idle and not (isinstance(body.get('thread'), str)
                                                                    and body['thread'].strip())):
                    self.respond(400, {'error': 'Name the chat to close.'})
                    return
                with SEND_LOCK, backlog_release.budget():
                    pane_transition.check(pane)
                    rows = subprocess.run([paths.TMUX, 'list-panes', '-a', '-F', '#{pane_id}\t#{@tether_sleep}'],
                                          check=True, capture_output=True, text=True, timeout=5).stdout.splitlines()
                    active = {row.partition('\t')[0]: row.partition('\t')[2] for row in rows}
                    if pane not in active:
                        self.respond(404, {'error': 'That chat tab has already ended.'})
                        return
                    marker = sleep_state.parse(active[pane])
                    if marker and body.get('thread') != marker['thread']:
                        raise pane_transition.Conflict(sleep_tabs.CHANGED)
                    entry = None
                    entries = None
                    if 'thread' in body:
                        forget_sessions()
                        entries = current_sessions()
                        entry = next((item for item in entries if item['id'] == pane), None)
                        if entry and entry.get('sleeping'):
                            sleep_state.check_thread(entry, body.get('thread'))
                        elif entry is None or (body['thread'] or None) != (entry.get('thread') or None):
                            raise pane_transition.Conflict(sleep_tabs.CHANGED)
                    if if_idle and (refusal := friday_close_refusal(entry)):
                        self.respond(409, {'error': refusal})
                        return
                    options = helper_tabs.read_panes(subprocess.run)
                    if any(task_tree.is_child(row.record, row.role, row.group_by)
                           and helper_tabs.placement_owner(row.record)[0] == pane for row in options.values()):
                        entries = current_sessions() if entries is None else entries
                        by_id = {item['id']: item for item in entries}
                        placements = task_tree.placements(options, by_id)
                        if (any(field['task'] == pane for field in placements.values())
                                or pane in task_tree.pending_roots(options, by_id, placements)):
                            self.respond(409, {'error': 'This task has helpers. Open its task close dialog.'})
                            return
                    closed = undo.capture_safe(pane, entries=current_sessions if entries is None else entries)
                    name = (closed or {}).get('name') or delegate.source_title(entry or {}, fallback=pane)
                    close_fn = None
                    if if_idle:
                        expected = helper_close.close_identity(entry)

                        def if_idle_guard():
                            forget_sessions()
                            current = next((item for item in current_sessions() if item['id'] == pane), None)
                            if current is None or helper_close.close_identity(current) != expected:
                                raise helper_tabs.Stale(sleep_tabs.CHANGED)
                            if reason := friday_close_refusal(current):
                                raise helper_tabs.Stale(reason)

                        close_fn = lambda: helper_close.close_pane(pane, subprocess.run, guard=if_idle_guard)
                    undo.close_tab(pane, subprocess.run, closed, name, close=close_fn)
                    audit.record('tab.close', f'Closed tab {name}', pane=pane)
                self.respond(200, {'closed': pane})
                return
            identifier = body.get('session') if isinstance(body, dict) else None
            if not isinstance(identifier, str) or not re.fullmatch(r'\$[0-9]+', identifier):
                self.respond(400, {'error': 'Select an active tmux session.'})
                return
            with SEND_LOCK, backlog_release.budget():
                active = subprocess.run([paths.TMUX, 'list-sessions', '-F', '#{session_id}'],
                                        check=True, capture_output=True, text=True, timeout=5).stdout.splitlines()
                if identifier not in active:
                    self.respond(404, {'error': 'That tmux session has already ended.'})
                    return
                panes = undo.session_closing_panes(identifier, subprocess.run)
                for pane in panes:
                    pane_transition.check(pane)
                saved = undo.capture_session_safe(identifier, entries=current_sessions)
                def close_session():
                    auto_resume.forget_session(identifier, run=subprocess.run)
                    subprocess.run([paths.TMUX, 'kill-session', '-t', identifier], check=True,
                                   capture_output=True, timeout=5)

                undo.close_session(identifier, subprocess.run, saved, panes, close_session)
            self.respond(200, {'closed': identifier})
        except pane_transition.Conflict as exc:
            self.respond(409, {'error': str(exc)})
        except undo.CloseInterrupted as exc:
            task_tree_api.interrupted_response(self, exc)
        except (ValueError, UnicodeError):
            self.respond(400, {'error': 'Invalid request.'})
        except (OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError):
            self.respond(503, {'error': 'Could not close the tmux session.'})


    # Keep Share dispatch together: the existing routes remain the fallback.
    _get_without_share = do_GET
    _post_without_share = do_POST

    def do_GET(self):
        import share_api
        if not share_api.dispatch(self):
            self._get_without_share()

    def do_POST(self):
        if self.path in (agent_tabs.PATH, coordinator.PATH, captain_tab.PATH) or watches.handles(self.path) or outcomes_api.handles(self.path):
            # These routes set the audit actor only after checking the caller pane.
            self._post_without_share()
            return
        import share_api
        actor = checked_actor(self)
        if actor is None:
            return
        with audit.acting(**actor), undo_store.acting('user'), undo_store.step():
            if not share_api.dispatch(self):
                self._post_without_share()

    def watch_post(self, body):
        headers = self.headers
        cli = (headers.get('X-Tether-Client') == 'agent-cli' or 'X-Tether-Pane' in headers
               or 'X-Tether-Hook' in headers)
        tmux = None
        if cli:
            credential = headers.get('X-Tether-Hook', '')
            if (not auth.is_loopback(self.client_address[0]) or not credential
                    or not hmac.compare_digest(credential.encode(), auth.session_value().encode())):
                self.respond(403, {'error': 'Local hook authentication required.'})
                return
            tmux = watch_tmux_id()
        actor = checked_actor(self)
        if actor is None:
            return
        if cli and 'pane' not in actor:
            self.respond(403, {'error': caller_pane.NO_PANE_MESSAGE})
            return
        with audit.acting(**actor):
            watches.post(self, body, actor, store=watches.Store(), tmux=tmux, tmux_id=watch_tmux_id,
                         entries=fresh_sessions, cwd=tab_folder, lock=SEND_LOCK)

    def outcome_post(self, body):
        headers = self.headers
        cli = (headers.get('X-Tether-Client') == 'agent-cli' or 'X-Tether-Pane' in headers
               or 'X-Tether-Hook' in headers)
        tmux = None
        if cli:
            credential = headers.get('X-Tether-Hook', '')
            if (not auth.is_loopback(self.client_address[0]) or not credential
                    or not hmac.compare_digest(credential.encode(), auth.session_value().encode())):
                self.respond(403, {'error': 'Local hook authentication required.'})
                return
            tmux = watch_tmux_id()
        actor = checked_actor(self)
        if actor is None:
            return
        if cli and 'pane' not in actor:
            self.respond(403, {'error': caller_pane.NO_PANE_MESSAGE})
            return
        if cli:
            with audit.acting(**actor):
                outcomes_api.post(self, body, actor, store=outcomes.Store(), watch_store=watches.Store(),
                                  tmux=tmux, tmux_id=watch_tmux_id, entries=fresh_sessions, cwd=tab_folder,
                                  lock=SEND_LOCK, changed=forget_sessions)
        else:
            with audit.acting(**actor), undo_store.acting('user'), undo_store.step():
                outcomes_api.post(self, body, actor, store=outcomes.Store(), watch_store=watches.Store(),
                                  tmux=tmux, tmux_id=watch_tmux_id, entries=fresh_sessions, cwd=tab_folder,
                                  lock=SEND_LOCK, changed=forget_sessions)

    _delete_plain = do_DELETE

    def do_DELETE(self):
        actor = checked_actor(self)
        if actor is None:
            return
        with audit.acting(**actor), undo_store.acting('user'), undo_store.step():
            self._delete_plain()

    def do_HEAD(self):
        import share_api
        if not share_api.dispatch(self):
            self.send_error(404)


def checked_actor(handler):
    """The audit actor of a write, or None after a refusal. A signed-in request that claims a pane must come from
    that pane (caller_pane.gate). An unsigned claim is dropped, so the route answers its own sign-in error."""
    headers = getattr(handler, 'headers', {})
    actor = audit.actor_from_request(headers)
    if 'pane' not in actor:
        return actor
    if not (auth.signed_in(headers.get('Cookie')) or auth.tailscale_signed_in(handler)):
        return audit.actor_from_request({'User-Agent': headers.get('User-Agent')})
    return actor if caller_pane.gate(handler, actor['pane'], verify=caller_pane.verify) else None


def watch_tmux_id():
    return auto_resume.server_id()[1]


class OfficeOriginHandler(Handler):
    """Only proxy the editor; never serve Tether pages or APIs on this origin."""

    def do_GET(self):
        if not (auth.signed_in(self.headers.get('Cookie')) or auth.tailscale_signed_in(self)):
            self.respond(401, {'error': 'Sign in required.'})
            return
        self.proxy_office()

    do_POST = do_PUT = do_HEAD = do_DELETE = do_OPTIONS = do_PATCH = do_GET


class BrowserLiveOriginHandler(Handler):
    """The panel browser's live view (Selkies, /browser/live/) on its own port, so its origin differs from Tether's.
    A page from the container can then never read Tether's pages or call its APIs with the person's sign-in. This
    listener serves nothing else."""

    def __init__(self, *args, panel_browser, **kwargs):
        self.panel_browser = panel_browser
        super().__init__(*args, **kwargs)

    def do_GET(self):
        if not self.path.startswith(browser_container.LIVE_PREFIX):
            self.respond(404, {'error': 'Not found'})
            return
        if not (auth.signed_in(self.headers.get('Cookie')) or auth.tailscale_signed_in(self)):
            self.respond(401, {'error': 'Sign in required.'})
            return
        self.proxy_browser_live(self.panel_browser.container)

    do_POST = do_PUT = do_HEAD = do_DELETE = do_OPTIONS = do_PATCH = do_GET


def add_agy_browser_permissions():
    import agy_hooks
    try:
        if antigravity_provider.agy_binary() and agy_hooks.shared_browser_available():
            agy_hooks.ensure_browser_permissions()
    except Exception as exc:  # noqa: BLE001 - startup settings helper must never abort server boot
        agy_hooks._warn(f'agy_hooks browser permissions setup skipped: {type(exc).__name__}')


def start_browser_live_origin(host, panel_browser):
    if panel_browser.container is None:
        return None
    port = panel_browser.container.live_port
    try:
        http = TetherHTTPServer((host, port), partial(BrowserLiveOriginHandler, panel_browser=panel_browser))
    except OSError as exc:
        logging.getLogger(__name__).warning('Browser live view listener on port %d did not start: %s', port, type(exc).__name__)
        return None
    threading.Thread(target=http.serve_forever, name='browser-live-listener', daemon=True).start()
    return http


def start_dev_previews(host, port):
    """The pool of ports that forward dev servers (dev_previews.py). Tether's own ports are never forwarded."""
    office = office_addon.load() or {}
    own = {port, MAIN_PORT, TTYD_PORT, browser_container.LIVE_PORT, browser_container.SIGNED_LIVE_PORT,
           7697, office.get('editor_port'), urlsplit(office.get('url') or '').port}
    return dev_previews.start(host, port, denied={item for item in own if item})


def start_office_origin(host):
    config = office_addon.load()
    if config is None:
        return None
    try:
        http = TetherHTTPServer((host, config['editor_port']), OfficeOriginHandler)
    except OSError as exc:
        logging.getLogger(__name__).warning('Office editor listener did not start: %s', type(exc).__name__)
        return None
    threading.Thread(target=http.serve_forever, name='office-origin-listener', daemon=True).start()
    return http


def _load_startup_receipts():
    """Reload persisted op_id receipts on startup so idempotent retries survive restarts."""
    try:
        return write_auth.load_receipts()
    except (OSError, ValueError) as exc:
        logging.getLogger(__name__).warning('Could not load persisted write receipts on startup: %s', exc)
        return 0


if __name__ == '__main__':
    # Every file read gives up Python's lock, and a thread gets it back from a busy one only after this interval.
    # At the default 5 ms, a request that opens 1,000 small files takes seconds (B1735).
    sys.setswitchinterval(.0005)
    import fallback_recorder
    fallback_recorder.enable(os.environ.get('TETHER_FALLBACK_RECORDER') != '0')
    undo_store.enable()
    subagents.enable_store(paths.SUBAGENTS_INDEX)
    injected_prompts.initialize()
    audit.prune()
    import share_api
    share_api.get_store()  # Reconcile private storage before accepting requests.
    # Staging copies that a stopped delete left can hold private words.
    command_history.clear_leftovers()
    _load_startup_receipts()
    send_timing.load(paths.ENTERED_SENDS)
    import agy_hooks
    try:
        agy_hooks.cleanup_stale()
    except Exception as exc:
        agy_hooks._warn(f'agy_hooks startup cleanup skipped: {type(exc).__name__}')
    import atexit
    import browser
    import pane_view
    import detection_rules
    browser.LOG.setLevel(logging.INFO)
    browser.LOG.addHandler(logging.StreamHandler())
    browser.LOG.propagate = False
    detection_rules.save_last_good()
    panel_browsers = (('test', browser.BROWSER), ('signed', browser.SIGNED_BROWSER))
    if any(not 1 <= port <= 65535 for port in (browser_container.LIVE_PORT, browser_container.SIGNED_LIVE_PORT)):
        raise SystemExit('Set each browser live port to a number from 1 to 65535.')
    if browser_container.LIVE_PORT == browser_container.SIGNED_LIVE_PORT:
        raise SystemExit('The Test and Signed-in browsers need distinct live ports.')
    for name, panel_browser in panel_browsers:
        container = browser_container.default(name)
        if container is not None:
            panel_browser.use_container(container)
    atexit.register(browser.stop_all)
    atexit.register(coordinator.FEED.parser_store.save, force=True)
    atexit.register(coordinator.FEED.save, force=True)
    atexit.register(REVIEW_PARSERS.save, force=True)
    coordinator.FEED.load()
    pane_view.zoom_repair_all()
    paths.SCOPE_TMUX = bool(os.environ.get('INVOCATION_ID'))
    # A tmux server that this service starts takes its default-shell from $SHELL. systemd gives /bin/bash, so new panes
    # ran bash without the user's zsh setup (the claude/codex project launchers). Use the account's login shell.
    os.environ['SHELL'] = shell_log.login_shell()
    host = os.environ.get('MOBILE_TMUX_HOST', '127.0.0.1')
    port = int(os.environ.get('MOBILE_TMUX_PORT', '7683'))
    agy_acp.configure(host=host, port=port, server_script=str(Path(__file__).resolve()))
    auth.check_startup(host)
    ask_bridge.pending.attach(paths.ASK_RESERVATIONS)  # before the first request: a live hook keeps its pane reserved
    http = TetherHTTPServer((host, port), Handler)
    threading.Thread(target=first_listing, name='first-listing', daemon=True).start()
    print(child_python.described(), flush=True)
    login_flow.runner.sweep()
    browser_cdp.start(notify, agent_finder=lambda pane: next(
        (entry['agent'] for entry in sessions() if entry['id'] == pane), 'agent'), identity_finder=pane_identity,
        chat_finder=agents.live_chat)
    if auth.MODE == 'token':
        print('Mobile Tmux listening on http://%s:%d/mobile/ -- sign in with the token in %s' % (host, port, auth.TOKEN_FILE), flush=True)
        auth.token()
    try:
        optimizations.compile_launch()
    except OSError as exc:
        print(f'Optimization launch settings could not be saved: {type(exc).__name__}', file=sys.stderr)
    optimizations_metrics.start()
    threading.Thread(target=monitor_notices, daemon=True).start()
    threading.Thread(target=friday_proxy.check_stores, name='friday-stores', daemon=True).start()
    antigravity.ensure_status_line()
    add_agy_browser_permissions()
    antigravity_models.warm()
    codex_models.serve()  # this process runs `codex debug models`; hooks and CLIs only read its answers (B1322)
    roles.configure(usage=usage_summary, notify=roles_alert)
    for agent in USAGE_EVERY:
        threading.Thread(target=watch_usage, args=(agent,), name=f'usage-{agent}', daemon=True).start()
    REMINDERS.start()  # its own thread: a failing session scan never delays a reminder
    outcome_store = outcomes.Store()
    watch_runner = watches.Runner(
        watches.Store(), entries=current_sessions, fresh=fresh_sessions, reread=reread_tabs,
        tmux_id=watch_tmux_id, status=shared_status, fresh_status=fresh_status, lock=SEND_LOCK,
        submit_locked=submit_locked, track=tracked_tether_delivery,
        send_gap=review_links.SEND_GAP, draft=_chat_draft,
        on_event=outcomes_api.on_watch_event(outcome_store),
        on_parked_wake=outcomes_api.on_parked_wake(
            store=outcome_store, entries=fresh_sessions, folder_of=tab_folder, tmux_id=watch_tmux_id,
            changed=forget_sessions))
    atexit.register(watch_runner.stop)

    def stop_sends():
        started = time.monotonic()
        try:
            coordinator.FEED.save(force=True)
        except Exception as exc:
            print(f'Coordinator feed save on stop failed: {exc!r}', file=sys.stderr)
        http.socket.close()  # a new request fails at once, and the page sends its message again (B1743)
        watch_runner.stop()  # first: its thread can wait for the lock that finish_send keeps
        watched = time.monotonic() - started
        finish_send()
        try:
            coordinator.FEED.save(force=True)
        except Exception as exc:
            print(f'Coordinator feed final save on stop failed: {exc!r}', file=sys.stderr)
        print(f'Stop: watches {watched:.1f} s, all sends done at {time.monotonic() - started:.1f} s', flush=True)

    parser_store.install_sigterm_flush((coordinator.FEED.parser_store, REVIEW_PARSERS), cleanup=stop_sends)
    watch_runner.start()
    task_sources.start()
    threading.Thread(target=tmux_names.watch, daemon=True).start()  # tmux renames flow back into pane names
    threading.Thread(target=watch_auto_resume, daemon=True).start()
    old_hosts.Watcher(entries=current_sessions, lock=SEND_LOCK, draft=_chat_draft, changed=forget_sessions,
                      update=lambda entry, entries, **kw: restart_tab.update_host(
                          entry, discover(settings(), subprocess.run, repair_zoom=False), **kw)).start()  # B1944
    groups.HOLD = auto_resume.restoring  # no auto stack dissolves while saved tabs come back
    self_close.resume(subprocess.run, shared_status, sessions=current_sessions, lock=SEND_LOCK,
                      fresh=agent_tabs.self_close_fresh_status)
    threading.Thread(target=auto_stacks.watch, kwargs={'restoring': auto_resume.restoring}, daemon=True).start()  # empty and root-only auto stacks go
    threading.Thread(target=window_size.watch, daemon=True).start()
    if paths.SCOPE_TMUX:
        threading.Thread(target=tmux_priority.watch, name='tmux-priority', daemon=True).start()
    threading.Thread(target=backlog.watch, daemon=True).start()
    threading.Thread(target=backlog_github.watch, daemon=True).start()  # linked items sync with GitHub (B1459)
    threading.Thread(target=teams_replies.watch, args=(urgent_ping._config, teams_answer), daemon=True).start()
    captain.start(captain_push)
    _start_calls()
    backgrounds.upgrade_soon()  # small copies for photos saved before they existed
    office_addon.start_listener()
    start_office_origin(host)
    for _, panel_browser in panel_browsers:
        start_browser_live_origin(host, panel_browser)
    start_dev_previews(host, port)
    with friday_sweeps():
        http.serve_forever()

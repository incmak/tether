"""Persistent worker/reviewer links and one bounded watcher step.

B205: a review is bound to a commit. The request names HEAD of the worker's folder (link 'review_commit'); an APPROVED
reply is forwarded as approval only when it names that commit, the worker is idle and the folder is still at that
commit. A clean approved commit stays on the link as 'approved_commit' (see approved_commits).

B1267: a work turn asks the reviewer only when the worker reports the work done: its final reply does not end with
"Needs you: yes", and the folder holds a commit that no request named yet ('done_base') or the reply answers open
findings ('findings_open'), with no uncommitted changes. Resends, scope recovery, deferral probes and resume keep their
own triggers.

B1280: a DEFERRED reply to a request that followed open findings gives them no verdict, so they stay open. The deferral
wait still holds at the same work: most of these turns only say that the fix is not ready. A done reply that starts with
DISPUTED ends the wait at the same clean commit. The deferral limit still counts each DEFERRED.

B1281: a done turn that leaves uncommitted changes sends no request, so the worker gets one notice that says why, once
for each commit ('uncommitted_sent'). A turn that left the work as it was gets none: 'turn_mark' is the state of the
work folder, read while the worker is idle, before the turn can edit. Without that reading the notice goes out. The
notice is an ordinary Tether prompt: if the worker commits in its turn, the end of that turn asks for the review.

B978: when the commit gate cannot tell which commit a call made, the turn sends no request and the worker gets one
notice, once for each gate row ('unplaced_sent'). A reply that names the full hash places the commit in the gate log,
and the request follows.

B1895: such a hash is looked up only in the repository that the link expects, because a hash proves no repository. When
the lookup fails, the worker gets one more notice for that gate row ('unplaced_named_sent'), which says how to commit
so that the gate can tell.
"""
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata

import agents
import antigravity
import audit
import commit_gate
import continuations
import damaged_file
import helper_tabs
import injected_prompts
import notification_priority
import watches
import paths
import review_progress
import review_scope
import shell_log
from terminal_input import DeliveryUncertain, DraftError, DraftUnverified, UnconfirmedDelivery, tracked_tether_delivery
from terminal_input import _pending_draft, agy_draft_is, clear_own_agy_draft, clear_own_claude_draft

FILE = paths.CACHE / 'review-links.json'
USED_FILE = FILE.with_name(FILE.stem + '-used.json')
# Undo keeps snapshots for 24 hours (undo_store.MAX_AGE). Approvals older than 24 hours cannot claim.
USED_APPROVAL_TTL = 7 * 24 * 3600
MAX_USED_APPROVALS = 2000
MAX_LINKS = 50
MAX_SAVED_CAPS = 100
MAX_ROUNDS = 3
EXTRA_ROUNDS = 2
MAX_AUTO_ROUNDS = 11
# Counts that pause a review at MAX_ROUNDS: failed reviews, reviews of turns that changed nothing, and approvals
# that could not be verified for the current commit.
COUNTS = ('rounds', 'empty_rounds', 'stale_rounds')
LEGACY_CAP_DECISION = ('counts', 'limit', 'grant_rounds', 'mak_grants', 'grant_pending', 'grant_delivery_error', 'paused', 'unreadable',
                       'parent_stage', 'parent_missing', 'escalate', 'cap_reset', 'scope_recovery')
CAP_DECISION = (*LEGACY_CAP_DECISION, 'stale_paused')
AUTO_TASK_FIELDS = ('auto_started', 'auto_rounds', 'auto_findings')
# Parent evidence: the marker after delivery, the stamp before delivery, and the window renewed after an earlier turn.
PARENT_FIELDS = ('agent_prompt', 'parent_send_at', 'parent_window_at')
CAP_FIELDS = (*LEGACY_CAP_DECISION, 'restart', 'review_prompts', 'review_turn_at', *PARENT_FIELDS, 'feedback_turn')
LEGACY_COUNTS = (*COUNTS, 'round_sources')
UNOWNED = ''  # B268 saved records can predate reviewer identity.
SAVED_CAP_TTL = 24 * 60 * 60
# A Mak grant keeps a saved cap until the worker's next turn takes it. Drop it if that turn never comes.
GRANT_PENDING_TTL = 7 * 24 * 3600
IDLE_LOST_TTL = 7 * 24 * 3600
LATE_LOST = 60  # seconds before a late verdict that its worker cannot get goes to Mak
MAX_LATE_REVIEWS = 8  # per worker conversation
CAP_BLOCKED = 'This worker reached the review round cap. Mak or the parent must decide before linking a reviewer.'
CAP_ERROR = f'{CAP_BLOCKED} Mak can allow 2 more rounds from the paused review in Tether.'
REVIEWER_SEND = ('That tab is a reviewer. Tether sends each review request and counts the round. '
                 'Commit your work and end your turn with a clean tree; Tether then asks the reviewer. '
                 'To pause the review, use hold.')
UPGRADE_PAUSE = 'upgrade'
UPGRADE_ERROR = 'The review state from the upgrade needs attention. Stop any existing review link, then link the tabs again in the browser.'
DELIVERY_ERROR = 'Review feedback is being delivered. Try linking again.'
VERIFY_TICKS = 5  # ticks to wait for readable Git state at approval or after its follow-up
SCOPE_WAIT = 60  # seconds from the first failed scope read before the review pauses
SCOPE_BACKOFF = (2, 4, 8, 15)
SCOPE_RETRY_FIELDS = ('scope_ticks', 'scope_since', 'scope_retry_at', 'scope_attempt', 'scope_reset')


class ScopeUnconfirmed:
    """The worktree or its state is unverified. `attempt` identifies a gate row or gap for retries."""

    def __init__(self, attempt=None, reason=None, folder=None, git_dir=None):
        self.attempt = attempt if isinstance(attempt, str) and attempt else None
        self.reason = reason
        self.folder = folder
        self.git_dir = git_dir


SCOPE_UNCONFIRMED = ScopeUnconfirmed()  # an unconfirmed scope with no known attempt
SCOPE_UNREADABLE = ScopeUnconfirmed()  # Git could not establish whether held work changed
NAMED = re.compile(r'APPROVED[\s:,.(`*\u2013\u2014-]*(?:for\s+)?(?:commit\s+)?[`*]*([0-9a-f]{7,64})\b', re.I)
DEFERRED = re.compile(r'DEFERRED\b')
DISPUTED = re.compile(r'[\s*`]*DISPUTED\b')
MENTIONED_COMMIT = re.compile(r'\bcommit\s+[`*]*([0-9a-f]{7,64})\b', re.I)
FULL = re.compile(r'[0-9a-f]{40}|[0-9a-f]{64}')  # a short hash can match two commits; only a full one names a commit
FULL_IN_REPLY = re.compile(r'\b[0-9a-f]{40}\b')
PLAIN_PATH = re.compile(r'[ -~]+')
GRACE = 30
LOSS_TICKS = 30
START_WAIT = 300
AGENT_PROMPT_TTL = 600  # an agent prompt that started no turn in 10 minutes no longer blocks Mak's restart
AGENT_PROMPTS_LIMIT = 8  # cap per-worker list of pending agent stamps (B1405 r2 B1)
SEND_GAP = 6
DEFER_PROBE_GAP = 10
TRANSCRIPT_TAIL_BYTES = 256 * 1024
PENDING_IDLE_TICKS = 150  # about five minutes of Idle polls with an incomplete reply
BACKGROUND_IDLE_TICKS = 900  # about 30 minutes; agy resumed after at most 14 minutes in 734 such waits (B1537)
RESEND_TICKS = 60
STALL_NOTICE_WAIT_TICKS = 60
STALL_NOTICE_UNREADABLE_TICKS = 30
REPLY_PENDING = object()  # the request reached the transcript and its turn has yet to end
REPLY_BACKGROUND = object()  # the turn ended on a progress message while the reviewer's own background task runs
REPLY_INTERRUPTED = object()  # the transcript records a deliberate interruption
UNDELIVERED_SOURCE = 'review-undelivered'
UNDELIVERED_FIELDS = ('undelivered_notice_sent', 'undelivered_notice_error')
NON_WORK_REVIEW_SOURCES = ('review-summary', 'review-notice', 'review-stall', UNDELIVERED_SOURCE,
                           *injected_prompts.WAKE_KINDS)
MARKED_FEEDBACK = ('review-correction', 'review-grant', 'review-stall', UNDELIVERED_SOURCE)
UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
APPROVAL_FIELDS = ('approved_commit', 'approved_at', 'approved_folder', 'approved_repo', 'approved_request')
_lock = threading.Lock()
_last_sent = {}
_last_quiet_probe = {}  # cap key -> (notice time, transcript version) that _step_quiet_lost already checked
_last_turn_probe = {}  # link id -> (turn_at, transcript version) that _missed_turn already checked
_last_defer_probe = {}
_probe_lock = threading.Lock()  # for both maps above; taken inside _lock, never around it
_feedback_in_flight = {}
# Fields that a saved resend intent can restore on the link.
REQUEST_FIELDS = ('request_id', 'request_unchanged', 'request_scope', 'review_commit', 'review_clean',
                  'review_folder', 'review_git_dir', 'review_repo', 'reviewer_before', 'reviewer_busy_send', 'work_mark',
                  'empty_turn', 'last_review_request', 'scope_recovery_sent', 'stall_resent', 'after_findings')


def _has_worker(row):
    return (isinstance(row, dict) and isinstance(row.get('worker'), str)
            and (row.get('worker_thread') is None or isinstance(row['worker_thread'], str)))


def _is_cap(row):
    return _has_worker(row) and row.get('cap') is True


def _saved(row):
    return isinstance(row, dict) and isinstance(row.get('saved_at'), (int, float))


def _is_link(row):
    return (_has_worker(row) and not _is_cap(row) and not _saved(row)
            and isinstance(row.get('reviewer'), str))


def _cap_key(row):
    return row['worker'], row.get('worker_thread')


def _cap_for(rows, key):
    return next((row for row in rows if _is_cap(row) and _cap_key(row) == key), None)


def _new_cap(worker, thread, name=''):
    return dict(cap=True, worker=worker, worker_thread=thread, name=name or worker)


def _matches(row, worker, thread):
    return row['worker'] == worker and (thread is None or row.get('worker_thread') in (None, thread))


def _reviewer_key(row):
    reviewer = row.get('reviewer')
    thread = row.get('reviewer_thread') or ''
    return f'{reviewer}:{thread}' if isinstance(reviewer, str) else UNOWNED


def _clean_counts(values):
    return {field: values[field] for field in COUNTS if type(values.get(field)) is int and values[field] > 0}


def _clean_reviewer_counts(values):
    if not isinstance(values, dict):
        return {}
    return {key: counts for key, entry in values.items()
            if isinstance(entry, dict) and (counts := _clean_counts(entry))}


def _is_time(value):
    return type(value) is int or type(value) is float and math.isfinite(value)


def _is_late(late):
    if not (isinstance(late, dict) and isinstance(late.get('reviewer'), str)
            and helper_tabs.PANE.fullmatch(late['reviewer'])
            and isinstance(late.get('request'), str) and re.fullmatch(r'[0-9a-f]{8}', late['request'])
            and _is_time(late.get('at'))
            and ('reviewer_thread' not in late or isinstance(late['reviewer_thread'], str))
            and ('error' not in late or isinstance(late['error'], str))
            and late.get('paused', True) is True
            and ('commit' not in late or isinstance(late['commit'], str) and FULL.fullmatch(late['commit']))):
        return False
    return 'reply' not in late or (isinstance(late['reply'], str) and isinstance(late.get('source'), str)
                                   and _is_time(late.get('replied_at')))


def _is_full_hash(value):
    return isinstance(value, str) and FULL.fullmatch(value) is not None


def _sanitize(row):
    """Validate the values that migration and the watcher read from the store."""
    if not _has_worker(row):
        return row
    row = dict(row)
    row.pop('follow_up_ticks', None)  # obsolete idle-poll counter
    row.pop('approval_used', None)  # used approvals now live outside the link store
    for fields, check in (
        ((*COUNTS, 'limit', 'grant_rounds', 'mak_grants', 'parent_missing', 'confirm_ticks', 'lost_ticks', 'idle_ticks',
          'pending_idle_ticks', 'background_idle_ticks', 'scope_ticks', 'verify_ticks', 'deferrals', 'resend_ticks',
          'stall_notice_ticks', 'stall_notice_unreadable_ticks'),
         lambda value: type(value) is int and value >= 0),
        (('created', 'saved_at'), lambda value: type(value) in (int, float)),
        ((*PARENT_FIELDS, 'review_turn_at', 'upgrade_at', 'auto_started', 'stall_notice_at'), _is_time),
        (('scope_since', 'scope_retry_at', 'follow_up_checked_at', 'follow_up_untimed_at', 'held_at', 'resend_at'),
         lambda value: (type(value) is int or type(value) is float and math.isfinite(value)) and value >= 0),
        (('unreadable', 'pending_reset', 'pending_adoption', 'seen_working', 'upgrade_alerted',
          'upgrade_alert_deferred', 'stale_unreadable', 'grant_pending', 'request_unchanged', 'held', 'held_work',
          'source', 'initial_turn', 'findings_open', 'after_findings', 'turn_polled'),
         lambda value: type(value) is bool),
        (('name', 'escalate', 'cap_reset', 'scope_attempt', 'scope_reset', 'scope_recovery_sent', 'grant_delivery_error',
          'turn_mark', 'unplaced', 'unplaced_sent', 'unplaced_named', 'unplaced_named_sent'),
         lambda value: isinstance(value, str)),
        (('done_base', 'uncommitted', 'uncommitted_sent'), _is_full_hash),
        (('scope_retry_seen', 'working_since', 'turn_at'), _is_time),
    ):
        for field in fields:
            if field in row and not check(row[field]):
                row.pop(field)
    if not {'limit', 'grant_rounds'} <= row.keys():
        row.pop('mak_grants', None)
    if 'mak_grants' not in row:
        row.pop('grant_pending', None)
    paused = row.get('paused')
    if type(paused) is not bool and not (_is_cap(row) and paused == UPGRADE_PAUSE):
        row.pop('paused', None)
    for field in ('stale_paused', 'pause_alert_pending'):
        if not _is_cap(row) or row.get(field) is not True:
            row.pop(field, None)
    lost = row.get('reviewer_lost')
    if not (_is_cap(row) and isinstance(lost, dict) and isinstance(lost.get('reviewer'), str)
            and helper_tabs.PANE.fullmatch(lost['reviewer'])
            and isinstance(lost.get('reason'), str) and lost['reason'] in LOST_REASONS
            and _is_time(lost.get('at'))):
        row.pop('reviewer_lost', None)
    else:
        row['reviewer_lost'] = {field: value for field, value in lost.items()
                                if (_is_full_hash(value) if field == 'done_base' else value is True
                                    or field not in ('quiet', 'findings_open'))}
    late = row.pop('late_reviews', None)
    if _is_cap(row) and isinstance(late, list) and (late := [item for item in late if _is_late(item)]):
        row['late_reviews'] = late
    if _is_link(row) or _is_cap(row):
        row.setdefault('name', row['worker'])
    if _is_link(row):
        row.setdefault('agent', '')
        row.setdefault('reviewer_thread', None)
        row.setdefault('seen_working', False)
        for field in ('resend_from', 'stall_resent', 'stall_notice', 'stall_notice_sent'):
            if not isinstance(row.get(field), str) or not re.fullmatch(r'[0-9a-f]{8}', row[field]):
                row.pop(field, None)
        if 'resend_from' not in row:
            row.pop('resend_ticks', None)
            row.pop('resend_at', None)
        for field in ('stall_notice', 'stall_notice_sent'):
            if row.get(field) != row.get('stalled'):
                row.pop(field, None)
        for field in DIALOG_FIELDS:
            if row.get(field) is not True or 'reviewer_dialog' not in row:
                row.pop(field, None)
        if not _is_time(row.get('reviewer_blocked')):
            row.pop('reviewer_blocked', None)
        if row.get('reviewer_blocked_sent') is not True or 'reviewer_blocked' not in row:
            row.pop('reviewer_blocked_sent', None)
        if 'stall_notice_sent' not in row:
            row.pop('stall_notice_at', None)
        if 'stall_notice' not in row:
            row.pop('stall_notice_ticks', None)
            row.pop('stall_notice_unreadable_ticks', None)
        alert = row.get('stall_alert')
        if (not isinstance(alert, dict) or not isinstance(alert.get('id'), str)
                or alert['id'] != row.get('stalled') or not isinstance(alert.get('preview'), str)):
            row.pop('stall_alert', None)
    if 'stalled_preview' in row:
        stalled = row.get('stalled')
        if (not isinstance(row['stalled_preview'], str) or not isinstance(stalled, str)
                or not re.fullmatch(r'[0-9a-f]{8}', stalled)):
            row.pop('stalled_preview')
    error = row.pop('delivery_error', None)
    if (_is_link(row) and isinstance(error, dict) and error.get('pane') in (row['worker'], row['reviewer'])
            and isinstance(error.get('message'), str)):
        error = dict(error)
        request = error.pop('request', None)
        if error['pane'] == row['reviewer'] and (request := _delivery_request(request)) is not None:
            error['request'] = request
        row['delivery_error'] = error
    if 'counts' in row:
        row['counts'] = _clean_reviewer_counts(row['counts'])
    if ('auto_started' not in row or type(row.get('auto_rounds')) is not int
            or row['auto_rounds'] < 0 or not isinstance(row.get('auto_findings', {}), dict)):
        row.pop('auto_rounds', None)
        row.pop('auto_findings', None)
    if (type(row.get('auto_until')) is not int or not 0 < row['auto_until'] == row.get('limit')
            or 'mak_grants' not in row):
        row.pop('auto_until', None)
    approved = row.pop('approved_state', None)
    if (_is_link(row) and isinstance(approved, dict)
            and approved.keys() - {'folder', 'at', 'git_dir'} == {'commit', 'dirty', 'mark'}
            and (approved['commit'] is None or isinstance(approved['commit'], str))
            and (approved['dirty'] is None or type(approved['dirty']) is bool)
            and (approved['mark'] is None or isinstance(approved['mark'], str))
            and (approved.get('folder') is None or isinstance(approved['folder'], str))
            and ('at' not in approved or
                 (type(approved['at']) is int or type(approved['at']) is float and math.isfinite(approved['at']))
                 and approved['at'] >= 0)):
        # Older approvals used a different digest. Keep their commit and dirty state.
        if 'git_dir' in approved and not _is_git_dir(approved['git_dir']):
            approved = dict(approved)
            approved.pop('git_dir')
        folder = row.get('review_folder')
        row['approved_state'] = approved if 'folder' in approved else {
            **approved, 'mark': None, 'folder': folder if isinstance(folder, str) else None}
    if _is_link(row) and _cap_key(row) not in _feedback_in_flight:
        request = row.pop('resend_intent', None)
        if (row.get('resend_from') and not row.get('awaiting') and not row.get('delivery_error')
                and isinstance(request, dict) and isinstance(request.get('request_id'), str)
                and re.fullmatch(r'[0-9a-f]{8}', request['request_id'])):
            # A saved intent counts as sent. A missing resend reply stalls again, and the notice follows the alert.
            request = {field: request[field] for field in REQUEST_FIELDS if field in request}
            _record_request(row, request)
    for field, extra in (('request_scope', set()), ('deferred', {'wait'})):
        scope = row.pop(field, None)
        if (_is_link(row) and isinstance(scope, dict)
                and scope.keys() - {'git_dir'} == {'commit', 'dirty', 'mark', 'folder'} | extra
                and isinstance(scope['commit'], str)
                and (scope['dirty'] is None or type(scope['dirty']) is bool)
                and (scope['mark'] is None or isinstance(scope['mark'], str))
                and (scope['folder'] is None or isinstance(scope['folder'], str))
                and (not extra or scope['wait'] in ('commit', 'change'))):
            if 'git_dir' in scope and not _is_git_dir(scope['git_dir']):
                scope = dict(scope)
                scope.pop('git_dir')
            row[field] = scope
    correction = row.pop('stale_correction', None)
    if (_is_link(row) and isinstance(correction, dict)
            and correction.keys() == {'commit', 'now', 'request', 'requested'}
            and isinstance(correction['commit'], str) and FULL.fullmatch(correction['commit'])
            and (correction['now'] is None or isinstance(correction['now'], str) and FULL.fullmatch(correction['now']))
            and correction['now'] != correction['commit']
            and isinstance(correction['request'], str)
            and re.fullmatch(r'[0-9a-f]{8}|[0-9a-f]{64}', correction['request'])
            and type(correction['requested']) is bool):
        row['stale_correction'] = correction
    for field in ('review_folder', 'follow_up_folder', 'approved_folder', 'approved_request'):
        if not isinstance(row.get(field), str):
            row.pop(field, None)
    for folder, identity in (('review_folder', 'review_git_dir'), ('follow_up_folder', 'follow_up_git_dir')):
        if folder not in row or not _is_git_dir(row.get(identity)):
            row.pop(identity, None)
    for field in ('review_repo', 'approved_repo'):
        if not _is_repo(row.get(field)):
            row.pop(field, None)
    recovery = row.pop('scope_recovery', None)
    if (_is_cap(row) and not row.get('unreadable') and isinstance(recovery, dict)
            and recovery.keys() - {'git_dir'} == {'token', 'commit', 'folder', 'repo', 'turn', 'created'}
            and all(isinstance(recovery[field], str) and recovery[field] for field in ('token', 'commit', 'folder'))
            and FULL.fullmatch(recovery['commit']) and _is_repo(recovery['repo'])
            and _is_time(recovery['turn']) and _is_time(recovery['created']) and recovery['created'] >= 0):
        row['scope_recovery'] = {field: value for field, value in recovery.items()
                                 if field != 'git_dir' or _is_git_dir(value)}
    stage = row.pop('parent_stage', None)
    if (isinstance(stage, dict) and isinstance(stage.get('pane'), str) and isinstance(stage.get('notice'), str)
            and (stage.get('thread') is None or isinstance(stage['thread'], str))):
        stage = {**stage, 'thread': stage.get('thread'), 'sent': stage.get('sent') is True}
        if type(stage.get('failed')) is not int:
            stage.pop('failed', None)
        if not isinstance(stage.get('delivery_error'), str):
            stage.pop('delivery_error', None)
        row['parent_stage'] = stage
    restart = row.pop('restart', None)
    if isinstance(restart, dict):
        row['restart'] = _clean_counts(restart)
        if 'counts' in restart:
            row['restart']['counts'] = _clean_reviewer_counts(restart['counts'])
        row['restart'].update({field: restart[field] for field in ('paused', 'agent')
                               if type(restart.get(field)) is bool})
        row['restart'].update({field: restart[field] for field in ('at', 'agent_at')
                               if _is_time(restart.get(field))})
        if isinstance(restart.get('id'), str) and restart['id']:
            row['restart']['id'] = restart['id']
    elif restart is True:  # a restart without baseline counts from an older store
        row['restart'] = {}
    if not isinstance(row.get('agent_prompt_after'), str) or not row['agent_prompt_after']:
        row.pop('agent_prompt_after', None)
    raw_stamps = row.pop('agent_prompts', None)
    if isinstance(raw_stamps, list):
        valid_stamps = []
        for stamp in raw_stamps:
            if not isinstance(stamp, dict) or not _is_time(stamp.get('at')):
                continue
            item = {'at': stamp['at'], 'ttl': stamp['ttl'] if _is_time(stamp.get('ttl')) else stamp['at']}
            if stamp.get('pre') is True:
                item['pre'] = True
            if isinstance(stamp.get('after'), str) and stamp['after']:
                item['after'] = stamp['after']
            valid_stamps.append(item)
        if valid_stamps:
            row['agent_prompts'] = valid_stamps[-AGENT_PROMPTS_LIMIT:]
    prompts = row.pop('review_prompts', None)
    if isinstance(prompts, list):
        valid = [marker for marker in prompts if isinstance(marker, str) or
                 (isinstance(marker, list) and len(marker) == 2 and isinstance(marker[0], str)
                  and _is_time(marker[1]))]
        if valid:
            row['review_prompts'] = valid
    feedback = row.get('feedback_turn')
    if (not isinstance(feedback, dict) or type(feedback.get('sent_at')) not in (int, float)
            or feedback.get('phase') not in ('queued', 'pending', 'working')):
        row.pop('feedback_turn', None)
    return row


def _delivery_request(request):
    if (not isinstance(request, dict) or not isinstance(request.get('request_id'), str)
            or not re.fullmatch(r'[0-9a-f]{8}', request['request_id'])):
        return None
    for fields, check in (
        (('request_unchanged', 'review_clean', 'reviewer_busy_send', 'empty_turn'), lambda value: type(value) is bool),
        (('review_commit', 'review_folder', 'reviewer_before', 'last_review_request', 'scope_recovery_sent',
          'stall_resent'), lambda value: isinstance(value, str)),
        (('work_mark',), lambda value: value is None or isinstance(value, str)),
        (('review_git_dir',), _is_git_dir),
        (('review_repo',), _is_repo),
    ):
        if any(field in request and not check(request[field]) for field in fields):
            return None
    if 'request_scope' in request:
        scope = request['request_scope']
        if (not isinstance(scope, dict) or scope.keys() - {'git_dir'} != {'commit', 'dirty', 'mark', 'folder'}
                or not isinstance(scope['commit'], str) or type(scope['dirty']) not in (bool, type(None))
                or any(scope[field] is not None and not isinstance(scope[field], str) for field in ('mark', 'folder'))
                or 'git_dir' in scope and not _is_git_dir(scope['git_dir'])):
            return None
    return {field: request[field] for field in REQUEST_FIELDS if field in request}


def _counts_since(counts, baseline):
    return {field: count - baseline.get(field, 0) for field, count in counts.items()
            if count > baseline.get(field, 0)}


def _reviewer_counts_since(counts, baseline):
    return {reviewer: left for reviewer, own in counts.items()
            if (left := _counts_since(own, baseline.get(reviewer, {})))}


def _merge_counts(first, second):
    merged = dict(first)
    for reviewer, counts in second.items():
        own = merged.get(reviewer, {})
        merged[reviewer] = {field: max(own.get(field, 0), counts.get(field, 0)) for field in own.keys() | counts.keys()}
    if merged.get('agent_prompts'):
        merged['agent_prompt'] = max(s.get('ttl', s['at']) for s in merged['agent_prompts'])
    return merged


def _keep_latest_time(cap, field, rows):
    latest = max((row[field] for row in rows if field in row), default=None)
    if latest is not None:
        cap[field] = latest


def _migrate(rows, cutoff):
    """Preserve a single legacy row exactly. Multiple rows cannot share a review decision safely."""
    legacy = {}
    current = {}
    links = []
    for row in rows:
        if _is_cap(row):
            current[_cap_key(row)] = row
        elif _has_worker(row) and (_saved(row) or _is_link(row)):
            if not _saved(row) or row['saved_at'] > cutoff or _counts_at_limit(row, row):
                legacy.setdefault(_cap_key(row), []).append(row)
            if not _saved(row):
                link = {key: value for key, value in row.items() if key not in (*CAP_FIELDS, *LEGACY_COUNTS)}
                links.append(link)
        else:
            links.append(row)
    for key, peers in legacy.items():
        if key in current:
            continue
        name = next((row['name'] for row in peers if row.get('name') and row['name'] != key[0]), key[0])
        cap = _new_cap(*key, name)
        ambiguous = len(peers) > 1
        counts = {}
        for row in peers:
            reviewer = _reviewer_key(row)
            own = _clean_counts(row)
            restart = row.get('restart')
            if ambiguous and restart is not None and not restart.get('agent'):
                own = _counts_since(own, restart)
            if own:
                counts = _merge_counts(counts, {reviewer: own})
        if ambiguous:
            cap.update(paused=UPGRADE_PAUSE, upgrade_at=time.time())
            for field in PARENT_FIELDS:
                _keep_latest_time(cap, field, peers)
        else:
            row, = peers
            cap.update({field: row[field] for field in CAP_FIELDS if field in row})
            if 'restart' in cap:
                restart = cap['restart']
                cap['restart'] = {field: restart[field] for field in ('paused', 'agent') if field in restart}
                baseline = _clean_counts(restart)
                cap['restart']['counts'] = {_reviewer_key(row): baseline} if baseline else {}
        if counts:
            cap['counts'] = counts
        if ambiguous and any(not _saved(row) and isinstance(row.get('restart'), dict) and row['restart'].get('agent')
                             for row in peers):
            # An old watcher may have consumed the parent's marker. The flag is the only evidence of its turn.
            cap['restart'] = {'counts': cap.get('counts', {}),
                              'paused': bool(cap.get('paused') or cap.get('unreadable')), 'agent': True}
        if all(_saved(row) for row in peers):
            cap['saved_at'] = max(row['saved_at'] for row in peers)
        current[key] = cap
    return links + list(current.values())


def _load_rows():
    try:
        rows = json.loads(FILE.read_text())
        if not isinstance(rows, list):
            raise ValueError('not a list')
        return rows
    except FileNotFoundError:
        return []
    except (ValueError, RecursionError) as exc:
        damaged_file.keep(FILE, exc)  # the next write replaces the file
        return []


def _needs_migration(rows):
    keys = {_cap_key(row) for row in rows if _is_cap(row)}
    return any((_has_worker(row) and _saved(row) and not _is_cap(row)) or (_is_link(row) and
               (_cap_key(row) not in keys or any(field in row for field in (*CAP_FIELDS, *LEGACY_COUNTS)))) for row in rows)


def _read():
    rows = _load_rows()
    now = time.time()
    cutoff = now - SAVED_CAP_TTL
    migrate = _needs_migration(rows)
    rows = [_sanitize(row) for row in rows]
    if migrate or _needs_migration(rows):
        rows = _migrate(rows, cutoff)
    return [row for row in rows if not _is_cap(row) or not _saved(row)
            or row['saved_at'] > cutoff or _at_cap(row)
            or (row.get('grant_pending') and row['saved_at'] > now - GRANT_PENDING_TTL)
            or (row.get('reviewer_lost', {}).get('reason') == IDLE_REASON and row['saved_at'] > now - IDLE_LOST_TTL)
            or row.get('late_reviews')  # _step_late ends these
            or _cap_key(row) in _feedback_in_flight]


def _backup_legacy_store():
    backup = FILE.with_name(FILE.name + '.pre-b278')
    if backup.exists() or not _needs_migration(_load_rows()):
        return
    # Publish a complete copy once. If the copy fails, leave the original in place.
    with tempfile.NamedTemporaryFile(dir=FILE.parent) as copy, FILE.open('rb') as original:
        shutil.copyfileobj(original, copy)
        copy.flush()
        try:
            os.link(copy.name, backup)
        except FileExistsError:
            pass


def _write(rows, *, adopt=()):
    live = {}
    retained = [row for row in rows if not _is_cap(row)]
    for row in retained:
        if _is_link(row):
            live.setdefault(_cap_key(row), []).append(row)
    saved = []
    for row in rows:
        if not _is_cap(row):
            continue
        key = _cap_key(row)
        if key in adopt or row.get('pending_adoption'):
            _adopt_orphaned_counts(row, live.get(key, ()))
        if key in live:
            row.pop('saved_at', None)
            retained.append(row)
        elif (_saved(row) or key in _feedback_in_flight or
              (key[1] and any(row.get(field) for field in ('counts', 'paused', 'unreadable', 'reviewer_lost',
                                                       'late_reviews')))):
            if not _saved(row):
                row['saved_at'] = time.time()
            if key in _feedback_in_flight:
                retained.append(row)  # a concurrent stop must keep the row until delivery settles
            else:
                saved.append(row)
    saved.sort(key=lambda row: (bool(row.get('paused') or row.get('unreadable')), row['saved_at']))
    retained.extend(saved[max(0, len(saved) - MAX_SAVED_CAPS):])
    FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=FILE.parent,
                                         prefix=FILE.name + '.', delete=False) as stream:
            temporary = stream.name
            json.dump(retained, stream)
        _backup_legacy_store()
        os.replace(temporary, FILE)
        with _probe_lock:
            if _last_turn_probe:
                for key in _last_turn_probe.keys() - {_link_id(row) for row in retained if _is_link(row)}:
                    _last_turn_probe.pop(key, None)
            if _last_defer_probe:
                waiting = {_link_id(row) for row in retained if _is_link(row) and row.get('deferred')}
                for key in _last_defer_probe.keys() - waiting:
                    _last_defer_probe.pop(key, None)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def _check_delivery(worker, thread):
    if any(pane == worker and (thread is None or bound in (None, thread))
           for pane, bound in _feedback_in_flight):
        raise ValueError(DELIVERY_ERROR)


def _check_cap(rows, worker, thread):
    caps = [row for row in rows if _is_cap(row) and _matches(row, worker, thread)]
    if any(cap.get('paused') == UPGRADE_PAUSE for cap in caps):
        raise ValueError(UPGRADE_ERROR)
    blocked = [cap for cap in caps if _at_cap(cap)]
    if blocked:
        raise ValueError(CAP_ERROR if all(map(_grant_offered, blocked)) else CAP_BLOCKED)
    _check_delivery(worker, thread)


def check_cap(worker, thread):
    with _lock:
        _check_cap(_read(), worker, thread)


def _restartable(cap, key):
    return (_is_cap(cap) and _saved(cap) and _cap_key(cap) == key
            and cap.get('paused') != UPGRADE_PAUSE and _at_cap(cap))


def mak_reply(worker, thread, *, actor=None):
    """Restart saved caps after a browser reply to a verified conversation. The caller holds SEND_LOCK."""
    if not thread:
        return 0
    key = (worker, thread)
    # Decide under the store lock: a writer such as Stop Review can save the cap while this reply waits.
    with _lock:
        rows = _read()
        if key in _feedback_in_flight or any(_is_link(row) and _cap_key(row) == key for row in rows):
            return 0
        restarted = []
        for cap in rows:
            if _restartable(cap, key):
                _reset_cap(cap)
                restarted.append(cap)
        if restarted:
            _write(rows)
    for cap in restarted:
        audit.record('review.restart', f"Mak's reply restarted the review for {cap['name']}",
                     actor=actor if actor is not None else {'source': 'server'}, worker=worker)
    return len(restarted)


def _failed_rounds(cap):
    if 'auto_until' in cap:
        return cap.get('auto_rounds', cap['auto_until'])
    return max((entry.get('rounds', 0) + entry.get('empty_rounds', 0)
                for entry in cap.get('counts', {}).values()), default=0)


def _grant_state(cap):
    if cap.get('paused') == UPGRADE_PAUSE:
        raise ValueError(UPGRADE_ERROR)
    if cap.get('unreadable'):
        raise ValueError("The review is paused because Tether could not read the tab's commit.")
    if _stale_limit(cap):
        raise ValueError('The review is paused because consecutive approvals could not be verified.')
    if not _waiting_at_round_limit(cap):
        raise ValueError('This review is not at the round cap.')
    _check_delivery(*_cap_key(cap))
    failed = _failed_rounds(cap)
    token = f"{cap.get('cap_reset', '')}:{cap.get('mak_grants', 0)}:{failed}"
    return dict(rounds=failed, limit=_round_limit(cap), token=token, thread=cap.get('worker_thread'))


def _grant_offered(cap):
    """Offer Allow 2 more rounds only for a pause that _grant_state accepts (delivery aside, which clears itself)."""
    return (not cap.get('unreadable') and cap.get('paused') != UPGRADE_PAUSE and not _stale_limit(cap)
            and _waiting_at_round_limit(cap))


def _allow_more(cap, rounds, *, delivered=False):
    limit = rounds + EXTRA_ROUNDS
    cap.update(limit=limit, grant_rounds=rounds, mak_grants=cap.get('mak_grants', 0) + 1, grant_pending=True)
    for field in ('paused', 'pause_alert_pending', 'parent_stage', 'parent_missing', 'escalate', 'grant_delivery_error'):
        cap.pop(field, None)
    if delivered:
        cap.pop('grant_pending')
    if delivered or 'auto_until' in cap:
        cap['auto_until'] = limit
    if _saved(cap):
        cap['saved_at'] = time.time()
    return limit


def _audit_grant(cap, *, automatic=False):
    who = 'Tether' if automatic else 'Mak'
    after = f' after {cap["grant_rounds"]} rounds' if automatic else ''
    audit.record('review.grant', f'{who} allowed 2 more review rounds for {cap["name"]}{after}',
                 actor={'source': 'server'} if automatic else None, worker=cap['worker'],
                 reviewer=', '.join(sorted(cap['counts'])), limit=cap['limit'])


def grant(worker, worker_thread, expect):
    """Let Mak resume one conversation from its current review round cap."""
    if not isinstance(worker, str) or not re.fullmatch(r'%[0-9]+', worker):
        raise ValueError('Select a worker tab.')
    with _lock:
        rows = _read()
        cap = _cap_for(rows, (worker, worker_thread))
        if cap is None:
            raise ValueError('This conversation has no review cap.')
        state = _grant_state(cap)
        if expect != state['token']:
            raise ValueError('The review cap changed. Reload and try again.')
        limit = _allow_more(cap, state['rounds'])
        _write(rows)
        _audit_grant(cap)
        return limit


def grantable(threads=None):
    """List grantable caps, optionally restricted to the panes' current conversations."""
    with _lock:
        result = {}
        for cap in _read():
            if not _is_cap(cap) or not re.fullmatch(r'%[0-9]+', cap['worker']):
                continue
            worker, thread = _cap_key(cap)
            if threads is not None and (worker not in threads or threads[worker] != thread):
                continue
            try:
                result[worker] = _grant_state(cap)
            except ValueError:
                continue
        return result


def _binding_decision(cap):
    return {field: cap[field] for field in CAP_DECISION if field in cap and field not in ('counts', 'cap_reset')}


def _merge_turn_tracking(bound, unbound):
    first, second = bound.get('restart'), unbound.get('restart')
    if first is not None and second is not None:
        bound['restart'] = {
            'counts': _merge_counts(first.get('counts', {}), second.get('counts', {})),
            **{field: first.get(field, False) or second.get(field, False) for field in ('paused', 'agent')},
        }
    elif second is not None:
        bound['restart'] = second
    prompts = []
    for marker in [*bound.get('review_prompts', ()), *unbound.get('review_prompts', ())]:
        if marker not in prompts:
            prompts.append(marker)
    if prompts:
        bound['review_prompts'] = sorted(prompts, key=lambda marker: float('-inf') if isinstance(marker, str)
                                         else marker[1])
    for field in ('review_turn_at', *PARENT_FIELDS):
        _keep_latest_time(bound, field, (bound, unbound))
    for field in ('feedback_turn', 'cap_reset', 'scope_reset'):
        if field in unbound:
            bound.setdefault(field, unbound[field])


def _bind_worker(rows, worker, thread):
    """Pin links that were started before discovery knew the worker's thread."""
    if thread is None or (worker, None) in _feedback_in_flight or (worker, thread) in _feedback_in_flight:
        return False
    unbound = _cap_for(rows, (worker, None))
    if unbound is None:
        return False
    bound = _cap_for(rows, (worker, thread))
    pending_reset = unbound.pop('pending_reset', False)
    late = [*(bound or {}).get('late_reviews', ()), *unbound.get('late_reviews', ())]
    recovery = None
    if bound is None or pending_reset:
        if bound is not None:
            unbound.update({field: bound[field] for field in AUTO_TASK_FIELDS if field in bound})
            rows.remove(bound)
        unbound['worker_thread'] = thread
    else:
        rows.remove(unbound)
        first_counts, second_counts = bound.get('counts', {}), unbound.get('counts', {})
        decision = _binding_decision(unbound)
        conflict = bool(decision) and decision != _binding_decision(bound)
        if conflict:
            first, second = bound.get('restart', {}), unbound.get('restart', {})
            if not first.get('agent'):
                first_counts = _reviewer_counts_since(first_counts, first.get('counts', {}))
            if not second.get('agent'):
                second_counts = _reviewer_counts_since(second_counts, second.get('counts', {}))
            for field in (*CAP_DECISION, 'pause_alert_pending', 'restart', 'auto_until'):
                bound.pop(field, None)
            bound['paused'] = UPGRADE_PAUSE
            for field in PARENT_FIELDS:
                _keep_latest_time(bound, field, (bound, unbound))
        else:
            _merge_turn_tracking(bound, unbound)
            if unbound.get('pause_alert_pending'):
                bound['pause_alert_pending'] = True
        if bound.get('paused') == UPGRADE_PAUSE:
            bound['upgrade_at'] = min((cap['upgrade_at'] for cap in (bound, unbound) if 'upgrade_at' in cap),
                                      default=time.time())
            if unbound.get('upgrade_alerted'):
                bound['upgrade_alerted'] = True
        counts = _merge_counts(first_counts, second_counts)
        if counts:
            bound['counts'] = counts
        if conflict and (first.get('agent') and not _saved(bound) or second.get('agent') and not _saved(unbound)):
            bound['restart'] = {**_restart_state(bound), 'agent': True}
        if unbound.get('pending_adoption'):
            bound['pending_adoption'] = True
        recovery = bound.get('scope_recovery')
    if late:
        _cap_for(rows, (worker, thread))['late_reviews'] = late[-MAX_LATE_REVIEWS:]
    for link in rows:
        if not _is_link(link) or not _matches(link, worker, thread):
            continue
        if recovery is not None and link.get('worker_thread') is None:
            link['scope_recovery_sent'] = recovery['token']
        link['worker_thread'] = thread
    return True


def _move_counts(cap, previous, reviewer):
    counts = dict(cap['counts'])
    counts[reviewer] = counts.pop(previous)
    cap['counts'] = counts
    start = dict(cap.get('restart', {}).get('counts', {}))
    if previous in start:
        start[reviewer] = start.pop(previous)
        cap['restart'] = {**cap['restart'], 'counts': start}


def _adopt_counts(cap, link):
    """Bind anonymous saved counts or counts for this pane before its thread was known."""
    reviewer = _reviewer_key(link)
    counts = cap.get('counts', {})
    if reviewer in counts:
        return
    unbound = _reviewer_key(dict(reviewer=link['reviewer']))
    previous = unbound if unbound in counts else UNOWNED
    if previous in counts:
        _move_counts(cap, previous, reviewer)


def _adopt_orphaned_counts(cap, links):
    cap.pop('pending_adoption', None)
    if len(links) != 1:
        return
    if _cap_key(cap) in _feedback_in_flight:
        # The departing reviewer can still record a round under its old key.
        cap['pending_adoption'] = True
        return

    link, = links
    reviewer = _reviewer_key(link)
    counts = cap.get('counts', {})
    restart = cap.get('restart', {})
    baseline = restart.get('counts', {})
    if (counts.keys() | baseline.keys()) <= {reviewer}:
        return
    stale_owner = reviewer if reviewer in counts else max(
        counts, key=lambda owner: counts[owner].get('stale_rounds', 0), default=reviewer)

    def fold(entries):
        total = {field: sum(own.get(field, 0) for own in entries.values()) for field in ('rounds', 'empty_rounds')}
        total['stale_rounds'] = entries.get(stale_owner, {}).get('stale_rounds', 0)
        return {reviewer: total} if (total := _clean_counts(total)) else {}

    stale_limited = _stale_limit(cap)
    cap['counts'] = fold(counts)
    if 'counts' in restart:
        cap['restart'] = {**restart, 'counts': fold(baseline)}
    if stale_limited and not _stale_limit(cap):
        # Keep the pause reason when the surviving reviewer's own stale run replaces the exhausted run.
        cap['stale_paused'] = True
    if _pause_at_limit(cap, link):
        cap['pause_alert_pending'] = True


def add(*, worker, reviewer, reviewer_thread, name, agent, seen_working=False, worker_thread=None, reset=False,
        source=False, done_base=None):
    """source: the reviewer is the work tab that opened the worker (New task with Review on, --review-it).
    done_base: the commit the worker starts from (B1267). Its first done turn asks only for a newer commit. A link to a
    tab that already worked (agent_tab_cli link, --reviews-me) has none on purpose: it asks for the current commit."""
    now = time.time()
    link = dict(worker=worker, reviewer=reviewer, reviewer_thread=reviewer_thread, name=name, agent=agent,
                created=now, turn_at=now, seen_working=seen_working, worker_thread=worker_thread)
    if source:
        link['source'] = True
        if not seen_working:
            link['initial_turn'] = True
    if _is_full_hash(done_base):
        link['done_base'] = done_base
    key = _cap_key(link)
    with _lock:
        rows = _read()
        if reset:
            _check_delivery(worker, worker_thread)
        else:
            _check_cap(rows, worker, worker_thread)
            if worker_thread is None and any(
                    _matches(row, worker, None) and row.get('worker_thread') is not None
                    and (_is_cap(row) and (_saved(row) or row.get('counts'))
                         or _is_link(row) and row['reviewer'] == reviewer)
                    for row in rows if _is_cap(row) or _is_link(row)):
                raise ValueError("Wait for the worker's conversation to load before linking this reviewer.")
        _bind_worker(rows, worker, worker_thread)
        cap = _cap_for(rows, key)
        if not reset and cap is not None and cap.get('paused') == UPGRADE_PAUSE:
            raise ValueError(UPGRADE_ERROR)
        if reset and cap is not None:
            rows.remove(cap)
        if cap is None or reset:
            auto = {field: cap[field] for field in (*AUTO_TASK_FIELDS, 'late_reviews') if field in cap} if cap else {}
            cap = {**_new_cap(worker, worker_thread, name), **auto}
            if reset:
                cap['cap_reset'] = secrets.token_hex(8)
                if worker_thread is None:
                    cap['pending_reset'] = True
            rows.append(cap)
        cap.pop('reviewer_lost', None)  # the worker has a reviewer again
        if reviewer_thread is not None:
            _adopt_counts(cap, link)  # this reviewer's own counts from before its thread was known
        if (recovery := cap.get('scope_recovery')) is not None:
            link['scope_recovery_sent'] = recovery['token']
        links = [row for row in rows if _is_link(row)]
        remaining = [row for row in links if (row['worker'], row['reviewer']) != (worker, reviewer)]
        remaining = (remaining + [link])[-MAX_LINKS:]
        dropped = [row for row in links if row not in remaining]
        _keep_late(rows, dropped)
        adopt = {key} | {_cap_key(row) for row in dropped}
        _write([row for row in rows if _is_cap(row)] + remaining, adopt=adopt)
        audit.record('review.link', f'Linked reviewer {reviewer} to {name}', worker=worker, reviewer=reviewer)


def reviewed_by():
    return _reviewers()


def reviews(pane, thread, run):
    """Whether a live or held link makes this pane a reviewer tab for the given conversation."""
    with _lock:
        for row in _read():
            if not (_is_link(row) and row['reviewer'] == pane
                    and (thread is None or row.get('reviewer_thread') in (None, thread))):
                continue
            if row.get('source'):
                continue  # a work tab that reviews the tab it opened: its helper cannot send to it
            try:
                found, record = helper_tabs.load(row['worker'], run)
            except (RuntimeError, ValueError):
                return True  # Ownership could not be verified.
            if not found or record is None or record['owner_pane'] != pane:
                return True
        return False


def check_agent_send(entry, run, *, error=REVIEWER_SEND):
    if entry.get('helper') == 'reviewer' or reviews(entry['id'], helper_tabs._thread(entry), run):
        raise ValueError(error)


def link_states():
    """{worker: {reviewer: 'held' or 'linked'}} from one read, so the links and their hold state agree."""
    with _lock:
        result = {}
        for link in _read():
            if not _is_link(link) or not all(re.fullmatch(r'%[0-9]+', link[key]) for key in ('worker', 'reviewer')):
                continue
            states = result.setdefault(link['worker'], {})
            if states.get(link['reviewer']) != 'held':
                states[link['reviewer']] = 'held' if link.get('held') else 'linked'
        return result


def linked_worker_threads(worker, reviewer, reviewer_thread):
    """The worker conversations this reviewer conversation's links are bound to (None: not bound yet)."""
    if reviewer_thread is None:
        return set()
    with _lock:
        return {row.get('worker_thread') for row in _read()
                if _is_link(row) and row['worker'] == worker and row['reviewer'] == reviewer
                and row.get('reviewer_thread') in (None, reviewer_thread)}


def paused():
    return _reviewers(paused_only=True)


def held():
    return _reviewers(held_only=True)


def _current_pair(link, worker_thread, reviewer_thread):
    """The link belongs to the conversations that the worker and reviewer panes show now (an unbound side matches)."""
    return (link.get('worker_thread') in (None, worker_thread)
            and link.get('reviewer_thread') in (None, reviewer_thread))


def stalled(threads):
    """Stalled reviews grouped by worker pane, including previews after push delivery.

    threads maps each live pane to its current conversation. A stall from an earlier conversation of either tab is
    not listed: its card would answer a review that the tab no longer shows."""
    with _lock:
        result = {}
        for link in _read():
            if not _is_link(link) or not all(re.fullmatch(r'%[0-9]+', link[key]) for key in ('worker', 'reviewer')):
                continue
            if (link['worker'] not in threads or link['reviewer'] not in threads
                    or not _current_pair(link, threads[link['worker']], threads[link['reviewer']])):
                continue
            request_id = link.get('stalled')
            if not isinstance(request_id, str) or not re.fullmatch(r'[0-9a-f]{8}', request_id):
                continue
            preview = link.get('stalled_preview', link.get('stall_alert', {}).get('preview', ''))
            result.setdefault(link['worker'], []).append({'reviewer': link['reviewer'], 'id': request_id,
                                                          'preview': preview})
        return result


def _waits_on_mak(cap):
    """The review waits on Mak: an escalation not yet sent, or a pause that only Mak's answer ends.

    A pause that the parent tab still decides (`parent_stage`) or a pause for an agent upgrade does not.
    """
    if 'escalate' in cap or cap.get('grant_delivery_error') or (cap.get('parent_stage') or {}).get('delivery_error'):
        return True
    return ('parent_stage' not in cap and cap.get('paused') != UPGRADE_PAUSE
            and bool(cap.get('paused') or cap.get('unreadable') or _waiting_at_round_limit(cap)))


def unreviewed_work(worker, reviewer, scope):
    """Whether pending review work or a live Git change should keep this idle reviewer open."""
    worker_thread = helper_tabs._thread(worker)
    reviewer_thread = helper_tabs._thread(reviewer)
    with _lock:
        rows = _read()
        link = next((row for row in rows if _is_link(row) and _matches(row, worker['id'], worker_thread)
                     and row['reviewer'] == reviewer['id']
                     and (reviewer_thread is None or row.get('reviewer_thread') in (None, reviewer_thread))), None)
        if link is None:
            return False
        cap = _cap_for(rows, _cap_key(link)) or {}
    if link.get('deferred') or link.get('delivery_error'):
        return True
    if cap.get('paused') or _waits_on_mak(cap):
        return False
    # An approval follow-up is open until it is cleared, or until an unchanged completion after the verdict, whose
    # prompt has no time, may have been the approval's own turn.
    verdict_at = (link.get('approved_state') or {}).get('at')
    open_follow_up = link.get('approved_turn') and not (
        verdict_at is not None and link.get('follow_up_untimed_at', 0) > verdict_at)
    if (open_follow_up or any(link.get(key) for key in
                             ('seen_working', 'held_work', 'awaiting', 'stalled', 'request_id', 'resend_from'))
            or any(key.startswith('stale_') for key in link)):
        return True
    changed, target = _follow_up_change(link, worker, scope)
    return changed is True or isinstance(target, ScopeUnconfirmed) or changed is None and _replaced(link)


def _replaced(link):
    """True when the verdict's worktree path now holds another Git directory: the reviewer has not seen that worktree
    (B524). False when it is the same one, or when Git cannot read it: a removed worktree must not keep its reviewer."""
    before = link.get('approved_state')
    if before is None:  # the same legacy baseline as _follow_up_change
        before = dict(folder=link.get('review_folder'), git_dir=link.get('review_git_dir'))
    folder, git_dir = before.get('folder'), before.get('git_dir')
    if not isinstance(folder, str) or not _is_git_dir(git_dir):
        return False
    live = commit_gate.live_git_dir_key(folder)
    return live is not None and live != commit_gate.git_dir_key(git_dir)


def escalated(entries):
    """Live worker panes whose review waits on Mak (B400: a hidden helper tab shows again until Mak answers)."""
    threads = {entry['id']: helper_tabs._thread(entry) for entry in entries}
    with _lock:
        return {row['worker'] for row in _read()
                if _is_cap(row) and row['worker'] in threads and _waits_on_mak(row)
                and row.get('worker_thread') in (None, threads[row['worker']])}


def in_parent_stage(pane, thread=None):
    try:
        with _lock:
            return any(_is_cap(row) and _matches(row, pane, thread)
                       and isinstance(row.get('parent_stage'), dict) for row in _read())
    except OSError:
        return False


def blocks_sleep(pane, thread):
    """Inspect the same persisted rows as the gate, including detached caps and decision parents."""
    import review_gate
    # The store publishes by atomic rename. Avoid waiting for a store writer under SEND_LOCK.
    rows = review_gate.read_rows(FILE, allow_missing=True, limit=2 * 1024 * 1024)
    for row in rows:
        if _is_link(row) and pane in (row['worker'], row['reviewer']):
            return True
        if not _has_worker(row) or not (_is_cap(row) or _saved(row)):
            continue
        stage = row.get('parent_stage')
        if isinstance(stage, dict) and stage.get('pane') == pane:
            return True
        if _matches(row, pane, thread) and (stage or _waits_on_mak(row) or row.get('paused')):
            return True
    return False


def _reviewers(*, paused_only=False, held_only=False):
    with _lock:
        rows = _read()
        result = {}
        for link in rows:
            if not _is_link(link) or not all(re.fullmatch(r'%[0-9]+', link[key]) for key in ('worker', 'reviewer')):
                continue
            if held_only and not link.get('held'):
                continue
            if paused_only:
                cap = _cap_for(rows, _cap_key(link)) or {}
                if not (cap.get('paused') or cap.get('unreadable')):
                    continue
            reviewers = result.setdefault(link['worker'], [])
            if link['reviewer'] not in reviewers:
                reviewers.append(link['reviewer'])
        return result


def _is_repo(value):
    """A repository identity from review_scope.repo_identity."""
    return (isinstance(value, dict) and value.keys() == {'path', 'dev', 'ino'} and isinstance(value['path'], str)
            and type(value['dev']) is int and type(value['ino']) is int)


def _is_git_dir(value):
    return (isinstance(value, dict) and value.keys() == {'path', 'dev', 'ino'}
            and commit_gate.git_dir_key(value) is not None)


def _approval_key(link):
    return link.get('approved_commit'), link.get('approved_request')


def _valid_used_entry(entry):
    if not isinstance(entry, list) or len(entry) != 3:
        return False
    commit, request, used_at = entry
    return isinstance(commit, str) and FULL.fullmatch(commit) and isinstance(request, str) and _is_time(used_at)


def _read_used():
    """Read the used approvals. None means the ledger cannot be trusted."""
    try:
        entries = json.loads(USED_FILE.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return []
    except (OSError, ValueError, RecursionError):
        return None
    if isinstance(entries, list) and all(_valid_used_entry(entry) for entry in entries):
        return entries
    return None


def _write_used(entries):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=USED_FILE.parent,
                                         prefix=USED_FILE.name + '.', delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(entries, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, USED_FILE)
        directory = os.open(USED_FILE.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def approved_commits():
    """Return commit, time, folder, repository, request and used flag for each reviewer's clean approval.

    The folder and repository identify the checkout the review checked. Old approvals may lack a request ID.
    The used flag is true when the ledger contains the commit and request or the ledger cannot be read.
    """
    with _lock:
        result = {}
        used = _read_used()
        keys = {(commit, request) for commit, request, _ in used or ()}
        for link in _read():
            if _is_link(link) and isinstance(link.get('approved_commit'), str):
                result.setdefault(link['worker'], {})[link['reviewer']] = {
                    'commit': link['approved_commit'], 'at': link.get('approved_at'),
                    'folder': link.get('approved_folder'), 'repo': deepcopy(link.get('approved_repo')),
                    'request': link.get('approved_request'), 'used': used is None or _approval_key(link) in keys}
        return result


def worker_reviews(threads=None):
    """Read-only snapshot of linked reviewers grouped by worker pane.

    Reads the store once under `_lock` without mutating state. When `threads` is
    provided, skips links whose worker is absent from `threads`, always checks
    `worker_thread` (an unbound `None` still matches), and when the reviewer is
    also present requires `_current_pair` to match.
    """
    with _lock:
        rows = _read()
        caps = {}
        for row in rows:
            if _is_cap(row):
                caps[_cap_key(row)] = row
        result = {}
        for row in rows:
            if not _is_link(row):
                continue
            worker = row['worker']
            reviewer = row['reviewer']
            if threads is not None:
                if worker not in threads:
                    continue
                if row.get('worker_thread') not in (None, threads.get(worker)):
                    continue
                if reviewer in threads and not _current_pair(row, threads.get(worker), threads.get(reviewer)):
                    continue
            cap = caps.get(_cap_key(row)) or {}
            cap_counts = cap.get('counts') if isinstance(cap.get('counts'), dict) else {}
            rev_counts = cap_counts.get(_reviewer_key(row))
            if isinstance(rev_counts, dict):
                rounds = rev_counts.get('rounds', 0)
                empty_rounds = rev_counts.get('empty_rounds', 0)
            else:
                rounds = None
                empty_rounds = None
            unreadable = bool(cap.get('unreadable') or row.get('unreadable'))
            cap_paused_reason = cap.get('paused_reason')
            if unreadable:
                pause_reason = 'unreadable'
            elif isinstance(cap_paused_reason, str) and cap_paused_reason:
                pause_reason = cap_paused_reason
            else:
                pause_reason = None
            err = row.get('delivery_error')
            if isinstance(err, dict):
                delivery_error = err.get('message') if isinstance(err.get('message'), str) else None
            elif isinstance(err, str):
                delivery_error = err
            else:
                delivery_error = None
            stalled_id = row.get('stalled')
            result.setdefault(worker, []).append({
                'worker': worker,
                'reviewer': reviewer,
                'agent': row.get('agent') or '',
                'name': row.get('name') or '',
                'paused': bool(cap.get('paused') or unreadable),
                'pause_reason': pause_reason,
                'held': bool(row.get('held')),
                'awaiting': bool(row.get('awaiting')),
                'stalled': stalled_id if isinstance(stalled_id, str) and stalled_id else None,
                'stalled_preview': row.get('stalled_preview') if isinstance(row.get('stalled_preview'), str) else '',
                'approved_commit': row.get('approved_commit') if isinstance(row.get('approved_commit'), str) else None,
                'approved_at': row.get('approved_at') if isinstance(row.get('approved_at'), (int, float)) else None,
                'review_commit': row.get('review_commit') if isinstance(row.get('review_commit'), str) else None,
                'rounds': rounds,
                'rounds_failed': rounds,
                'empty_rounds': empty_rounds,
                'round_limit': _round_limit(cap),
                'escalated': bool(cap.get('escalate')),
                'delivery_error': delivery_error,
            })
        return result


def claim_approval(worker, reviewer, expected, max_age):
    """Claim all current approvals for the worker. Keep the claims across link replacement and Undo."""
    import review_gate

    with _lock:
        try:
            links = review_gate.links_for(worker, FILE)
        except review_gate.GateRefused:
            return False
        commit = expected.get('commit')
        if not isinstance(commit, str) or not FULL.fullmatch(commit) or not links:
            return False
        used = _read_used()
        if used is None:
            return False
        now = time.time()
        keys = {(used_commit, request) for used_commit, request, _ in used}
        approvals = {}
        for row in links:
            key = _approval_key(row)
            at = row.get('approved_at')
            if (key[0] != commit or not isinstance(key[1], str) or key in keys
                    or not _is_time(at) or at < now - max_age):
                return False
            approvals[key] = [*key, now]
        # approved_commits exposes the last row for a reviewer if the store has duplicates.
        link = next((link for link in reversed(links) if link['reviewer'] == reviewer), None)
        if link is None or expected != {key: link.get(f'approved_{key}')
                                        for key in ('commit', 'at', 'folder', 'repo', 'request')}:
            return False
        retained = [entry for entry in used if entry[2] > now - USED_APPROVAL_TTL]
        if len(retained) + len(approvals) > MAX_USED_APPROVALS:
            return False
        _write_used(retained + list(approvals.values()))
        return True


def _add_late(cap, link, request, **extra):
    late = {'reviewer': link['reviewer'], 'request': request, 'at': time.time(), **extra}
    if link.get('reviewer_thread'):
        late['reviewer_thread'] = link['reviewer_thread']
    if link.get('review_commit'):
        late['commit'] = link['review_commit']
    if _is_late(late):
        cap['late_reviews'] = [*cap.get('late_reviews', ()), late][-MAX_LATE_REVIEWS:]


def _keep_paused(cap, link, reviewer, last_reply, reply=None):
    """B1837: a paused review takes no verdict from this live link. Keep its answer, or its open request, for _step_late."""
    request = link.get('request_id')
    if reply is None and not request and 'send_reply' in link:  # Mak chose "Send latest reply"
        reply = last_reply(reviewer)
        if _digest(reply) != link['send_reply']:
            _raise_stall(link, secrets.token_hex(4), reply)
            return
    if reply and reply.strip():
        if DEFERRED.match(reply.strip()):
            return  # as in _read_late: a deferral has no findings, and the link stays
        _add_late(cap, link, request or secrets.token_hex(4), paused=True, reply=_bounded_reply(reply.strip(), reviewer),
                  replied_at=time.time(), source=_reply_source(reviewer))
    elif request and reply is None:
        _add_late(cap, link, request, paused=True)


def _keep_late(rows, links):
    """B885: these links end now. Keep each open request on its worker's cap, so _step_late reports the verdict."""
    for link in links:
        request, cap = link.get('request_id'), _cap_for(rows, _cap_key(link))
        if not link.get('awaiting') or not request or cap is None:
            continue
        _add_late(cap, link, request)


def remove(worker, reviewer=None):
    with _lock:
        rows = _read()
        stopped = [row for row in rows if _is_link(row) and row['worker'] == worker
                   and reviewer in (None, row['reviewer'])]
        if not stopped:
            return False
        _keep_late(rows, stopped)
        _write([row for row in rows if row not in stopped], adopt={_cap_key(row) for row in stopped})
        audit.record('review.stop', f"Stopped review for {stopped[0]['name']}", worker=worker,
                     **({'reviewer': reviewer} if reviewer else {}))
        return True


def hold(worker, reviewer=None):
    """Hold new requests on the matching links. Return True if any link matches."""
    return _set_hold(worker, reviewer, True)


def resume(worker, reviewer=None):
    """Release the hold on matching links. Return True if any link matches."""
    return _set_hold(worker, reviewer, False)


def _set_hold(worker, reviewer, holding):
    with _lock:
        rows = _read()
        links = [row for row in rows if _is_link(row) and row['worker'] == worker
                 and reviewer in (None, row['reviewer'])]
        if not links:
            return False
        if holding:
            changed = [link for link in links if not link.get('held')]
            if changed:
                at = time.time()
                for link in changed:
                    link.update(held=True, held_at=at)
                    if link['seen_working']:
                        link['held_work'] = True
        else:
            changed = []
            for link in links:
                error = link.get('delivery_error')
                legacy_error = error and error['pane'] == link['reviewer'] and 'request' not in error
                if not (legacy_error or 'held' in link or 'held_at' in link):
                    continue
                changed.append(link)
                link.pop('held', None)
                link.pop('held_at', None)
                if legacy_error:
                    for field in ('delivery_error', *UNDELIVERED_FIELDS):
                        link.pop(field, None)
        if changed:
            _write(rows)
            if not holding:
                with _probe_lock:
                    for link in changed:
                        _last_defer_probe.pop(_link_id(link), None)
            action, verb = ('hold', 'Held') if holding else ('resume', 'Resumed')
            audit.record(f'review.{action}', f"{verb} review for {changed[0]['name']}", worker=worker,
                         **({'reviewer': reviewer} if reviewer else {}))
        return True


def _without_pane(rows, pane):
    stopped = [row for row in rows if _is_link(row) and row['reviewer'] == pane]
    remaining = [row for row in rows if row not in stopped and
                 not (isinstance(row, dict) and row.get('worker') == pane)]
    return remaining, {_cap_key(row) for row in stopped}


def capture_close(pane):
    """Save links and the caps that closing this pane can remove or update, with their peer links."""
    with _lock:
        rows = _read()
        keys = {_cap_key(row) for row in rows if _is_link(row) and row['reviewer'] == pane}
        return [row for row in rows if (_is_cap(row) or _is_link(row))
                and (row['worker'] == pane or _cap_key(row) in keys)]


def _remap_counts(counts, reopened):
    merged = {}
    for key, values in counts.items():
        old, sep, thread = key.partition(':')
        new = reopened.get(old)
        if new and sep and thread in ('', new[1]):
            key = f'{new[0]}:{thread}'
        merged = _merge_counts(merged, {key: values})
    if merged.get('agent_prompts'):
        merged['agent_prompt'] = max(s.get('ttl', s['at']) for s in merged['agent_prompts'])
    return merged


def restore_close(snapshots, reopened, live_threads):
    """Restore review state with new pane IDs. Keep any newer review decision on a surviving worker."""
    def key(row):
        return _cap_key(row), row.get('reviewer')

    def participant(pane, thread):
        if pane in reopened:
            new, bound = reopened[pane]
            return new if thread in (None, bound) else None
        return pane if thread and live_threads.get(pane) == thread else None

    before = {}
    for snapshot in snapshots:
        for row in snapshot:
            before.setdefault(key(row), row)
    if not before:
        return True

    def decision(row):
        return {field: value for field, value in row.items() if field not in ('saved_at', 'pause_alert_pending', 'reviewer_lost',
                                                                               'late_reviews')}

    complete = True
    with _lock:
        rows = _read()
        # Closing a reviewer can move its counts to a surviving reviewer. Recreate that change
        # so undo can put the counts back without overwriting review activity since the close.
        after = deepcopy(list(before.values()))
        for pane in reopened:
            after, adopt = _without_pane(after, pane)
            for cap in after:
                if _is_cap(cap) and (_cap_key(cap) in adopt or cap.get('pending_adoption')):
                    _adopt_orphaned_counts(cap, [row for row in after
                                                 if _is_link(row) and _cap_key(row) == _cap_key(cap)])
        added, blocked = [], set()
        for saved in before.values():
            if not _is_cap(saved):
                continue
            old, thread = _cap_key(saved)
            worker = participant(old, thread)
            if old in reopened and _saved(saved):
                worker = reopened[old][0]  # saved caps can belong to a worker's earlier conversation
            if worker is None:
                blocked.add(_cap_key(saved))
                complete = False
                continue
            current = _cap_for(rows, (worker, thread))
            expected = _cap_for(after, (worker, thread)) if old not in reopened else None
            if ((worker, thread) in _feedback_in_flight
                    or current and (expected is None or decision(current) != decision(expected))):
                blocked.add(_cap_key(saved))
                complete = False
                continue
            cap = dict(saved, worker=worker)
            if old not in reopened:  # the watcher can have reported a late verdict since the close
                cap.pop('late_reviews', None)
                if current is not None and current.get('late_reviews'):
                    cap['late_reviews'] = current['late_reviews']
            if 'counts' in cap:
                cap['counts'] = _remap_counts(cap['counts'], reopened)
            if 'restart' in cap and 'counts' in cap['restart']:
                cap['restart'] = dict(cap['restart'], counts=_remap_counts(cap['restart']['counts'], reopened))
            if (stage := cap.get('parent_stage')) and stage['pane'] in reopened:
                if parent := participant(stage['pane'], stage['thread']):
                    cap['parent_stage'] = dict(stage, pane=parent)
            if current is not None:
                rows.remove(current)
            added.append(cap)
        for link in before.values():
            if not _is_link(link) or not ({link['worker'], link['reviewer']} & reopened.keys()):
                continue
            worker = participant(link['worker'], link.get('worker_thread'))
            reviewer = participant(link['reviewer'], link.get('reviewer_thread'))
            if (worker is None or reviewer is None or _cap_key(link) in blocked
                    or any(_is_link(row) and (row['worker'], row['reviewer']) == (worker, reviewer) for row in rows)):
                complete = False
                continue
            added.append(dict(link, worker=worker, reviewer=reviewer))
        if added:
            _write(rows + added)
    return complete


def _request_open(link):
    return any(link.get(field) for field in ('awaiting', 'deferred', 'resend_from', 'delivery_error', 'stalled'))


def _review_open(link):
    """Whether the worker still expects something from this reviewer: no review yet, or one without a final answer."""
    return 'last_review_request' not in link or bool(link.get('findings_open')) or _request_open(link)


def _note_lost(cap, link, reason):
    """B1539: keep the loss on the worker's cap until _send_lost tells the worker."""
    if cap is None or _cap_key(cap)[1] is None or not _review_open(link):
        return
    lost = {'reviewer': link['reviewer'], 'reason': reason, 'at': time.time()}
    if reason == IDLE_REASON and not _request_open(link):
        # B1567: nobody waits for this reviewer now. _step_quiet_lost waits for work that needs a review.
        earlier = cap.get('reviewer_lost')
        if earlier and not earlier.get('quiet'):
            return  # keep a notice that is already due
        lost.update({field: link[field] for field in ('done_base', 'findings_open') if link.get(field)}, quiet=True)
        if earlier and earlier.get('findings_open'):
            lost['findings_open'] = True
    cap['reviewer_lost'] = lost


def close(pane, *, idle=False):
    """idle: Tether closed the tab because nobody used it (helper_close), so an idle worker is not woken (B1567)."""
    closer = audit.capture_actor().get('pane')
    with _lock:
        rows = _read()
        remaining, adopt = _without_pane(rows, pane)
        for link in rows:
            # A worker that closes its own reviewer knows it.
            if _is_link(link) and link['reviewer'] == pane and closer != link['worker']:
                _note_lost(_cap_for(remaining, _cap_key(link)), link, IDLE_REASON if idle else CLOSED_REASON)
        if remaining != rows:
            _write(remaining, adopt=adopt)


def _from_parent(stage, pane, thread):
    # The watcher binds the stage to the parent's conversation before it sends the notice. Until then, nobody decides.
    return stage is not None and pane == stage['pane'] and thread is not None and thread == stage['thread']


def _parent_can_decide(cap):
    stage = cap['parent_stage']
    # A detached worker can get its grant after terminal delivery but before the watcher records the notice.
    return not _saved(cap) or stage.get('sent') or _feedback_in_flight.get(_cap_key(cap)) == stage


@contextmanager
def agent_delivery(worker, *, worker_thread=None, definitely_unsent=()):
    """Stamp live caps before a non-Mak delivery so a fast turn or mid-tick watcher cannot reset them (B1405).

    Appends a per-delivery stamp to cap['agent_prompts'] (capped at AGENT_PROMPTS_LIMIT) so concurrent or
    queued agent sends each keep their own pre-delivery timestamp. On a definite pre-delivery refusal
    (definitely_unsent), removes only this delivery's stamp while keeping parent_send_at for upgrade pauses.
    On delivery or an uncertain error, refreshes this stamp's TTL (preserving its pre-delivery `at` time).
    """
    saved = []
    with _lock:
        rows = _read()
        at = time.time()
        for cap in rows:
            if _is_cap(cap) and _matches(cap, worker, worker_thread) and not _saved(cap):
                restart_id = cap['restart'].get('id') if isinstance(cap.get('restart'), dict) else None
                stamp = {'at': at, 'ttl': at, 'pre': True}
                if restart_id is not None:
                    stamp['after'] = restart_id
                stamps = [*_pending_agent_prompts(cap, at=at), stamp]
                _sync_agent_prompts(cap, stamps)
                cap['parent_send_at'] = at
                saved.append((_cap_key(cap), stamp))
        if saved:
            _write(rows)

    def _refresh_ttl():
        if not saved:
            return
        with _lock:
            rows = _read()
            now = time.time()
            changed = False
            for key, stamp in saved:
                cap = _cap_for(rows, key)
                if cap is None or _saved(cap):
                    continue
                stamps = cap.get('agent_prompts')
                if not isinstance(stamps, list):
                    continue
                for item in stamps:
                    if item == stamp:
                        item['ttl'] = now
                        _sync_agent_prompts(cap, stamps)
                        changed = True
                        break
            if changed:
                _write(rows)

    try:
        yield
    except definitely_unsent:
        if saved:
            with _lock:
                rows = _read()
                changed = False
                for key, stamp in saved:
                    cap = _cap_for(rows, key)
                    if cap is None or _saved(cap):
                        continue
                    stamps = cap.get('agent_prompts')
                    if isinstance(stamps, list) and stamp in stamps:
                        remaining = list(stamps)
                        remaining.remove(stamp)
                        _sync_agent_prompts(cap, remaining)
                        changed = True
                if changed:
                    _write(rows)
        raise
    except BaseException:
        _refresh_ttl()
        raise
    _refresh_ttl()


def agent_prompt(worker, sender=None, sender_thread=None, *, worker_thread=None, stamped=False):
    """Mark an agent turn and let the parent grant two more rounds once per task.
    stamped: agent_delivery() covered this send. A second stamp here would outlive the agent's turn and hide Mak's
    next one. Saved caps get no stamp there, so they still get one here."""
    with _lock:
        rows = _read()
        marked = False
        now = time.time()
        for cap in rows:
            if not (_is_cap(cap) and _matches(cap, worker, worker_thread)):
                continue
            stage = cap.get('parent_stage')
            grant = 'limit' not in cap and _from_parent(stage, sender, sender_thread)
            if _saved(cap) and not (grant and _parent_can_decide(cap)):
                continue
            if stamped and not grant and not _saved(cap):
                continue
            if not stamped or _saved(cap):
                _sync_agent_prompts(cap, [*_pending_agent_prompts(cap, at=now), {'at': now, 'ttl': now}])
            if grant:
                cap['limit'] = MAX_ROUNDS + EXTRA_ROUNDS
                cap['grant_rounds'] = _failed_rounds(cap)
                for field in ('paused', 'parent_stage', 'parent_missing'):
                    cap.pop(field, None)
                if _saved(cap):
                    cap['saved_at'] = now
            marked = True
        if marked:
            _write(rows)
        return marked


def escalate(worker, sender, sender_thread=None, *, worker_thread=None):
    with _lock:
        rows = _read()
        waiting = [cap for cap in rows if _is_cap(cap) and _matches(cap, worker, worker_thread)
                   and _from_parent(cap.get('parent_stage'), sender, sender_thread)
                   and _parent_can_decide(cap)]
        if not waiting:
            raise ValueError('That tab has no review waiting on this tab.')
        for cap in waiting:
            cap['escalate'] = cap.pop('parent_stage')['notice']
        _write(rows)


def _clear_stall(link):
    for field in ('stalled', 'stalled_reply', 'stalled_preview', 'stall_alert', 'stall_notice', 'stall_notice_sent',
                  'stall_notice_ticks', 'stall_notice_at', 'stall_notice_unreadable_ticks'):
        link.pop(field, None)


def _clear_resend(link):
    for field in ('resend_from', 'resend_ticks', 'resend_at'):
        link.pop(field, None)


def _queue_resend(link, request_id, *, automatic=False):
    _clear_stall(link)
    link.pop('last_review_request', None)
    link.update(resend_from=request_id, resend_at=time.time())
    if automatic:
        link['resend_ticks'] = 0


def _raise_stall(link, request_id, reply):
    _clear_resend(link)
    _clear_stall(link)
    preview = (reply or '').strip().replace('\n', ' ')
    preview = preview[:120] + ('…' if len(preview) > 120 else '')
    link.update(stalled=request_id, stalled_reply=_digest(reply), stalled_preview=preview, stall_notice=request_id,
                awaiting=False, stall_alert={'id': request_id, 'preview': preview})


def resume_stalled(worker, reviewer, request_id, action, *, last_reply=None, reviewer_entry=None, conversations=None):
    """Answer a stalled review. conversations: (worker thread, reviewer thread) that the panes show now. The UI and push
    actions always pass it, so a stall of an earlier conversation of either tab refuses."""
    if not all(isinstance(pane, str) and re.fullmatch(r'%[0-9]+', pane)
               for pane in (worker, reviewer)) or not (
            isinstance(request_id, str) and re.fullmatch(r'[0-9a-f]{8}', request_id)):
        raise ValueError('This review is no longer stalled.')
    with _lock:
        links = _read()
        link = next((item for item in links if _is_link(item)
                     and item.get('worker') == worker and item.get('reviewer') == reviewer
                     and item.get('stalled') == request_id
                     and (conversations is None or _current_pair(item, *conversations))), None)
        if link is None:
            raise ValueError('This review is no longer stalled.')
        if action not in ('resend', 'latest'):
            raise ValueError('Choose resend or latest.')
        if action == 'latest' and (last_reply is None or reviewer_entry is None
                                   or _digest(last_reply(reviewer_entry)) != link.get('stalled_reply')):
            raise ValueError('The reviewer replied again. Open the tab.')
        if action == 'resend':
            _queue_resend(link, request_id)
        else:
            link['send_reply'] = link['stalled_reply']
            _clear_stall(link)
            link.pop('last_review_request', None)
            link.update(awaiting=True, reviewer_seen_working=True, idle_ticks=0)
            link.pop('request_id', None)
        _write(links)
        return dict(link)


def is_verdict(reply):
    """Whether a reviewer reply is a verdict by its form: an approval, a deferral or a findings report with IDs."""
    reply = reply.strip()
    return (reply.upper().startswith('APPROVED') or DEFERRED.match(reply) is not None
            or review_progress.parse(reply) is not None)


def _digest(text):
    return hashlib.sha256((text or '').encode()).hexdigest()


def _reply_source(reviewer):
    source = str(reviewer.get('transcript') or '')
    if source and reviewer.get('agent') == 'antigravity':
        source = str(antigravity.full_log(source))  # transcript.jsonl has long replies with the middle cut out
    return source


def _bounded_reply(reply, reviewer):
    if len(reply) <= 12000:
        return reply
    return reply[:12000] + f'\n\n[Cut at 12000 characters. Full reply: {_reply_source(reviewer)}]'


def _lost(link, reason, cap=None):
    """Drop the link after LOSS_TICKS. Pass the cap when the reviewer is lost: its worker is then told."""
    link['lost_ticks'] = link.get('lost_ticks', 0) + 1
    link['lost_reason'] = reason
    if link['lost_ticks'] < LOSS_TICKS:
        return link
    if cap is not None:
        _note_lost(cap, link, reason)
    return None


def _agent_prompt_fresh(cap, at=None):
    sent = cap.get('agent_prompt')
    return sent is not None and (time.time() if at is None else at) < sent + AGENT_PROMPT_TTL


def _sync_agent_prompts(cap, stamps):
    """Store the capped list of pending agent stamps and keep cap['agent_prompt'] in sync."""
    stamps = stamps[-AGENT_PROMPTS_LIMIT:]
    if stamps:
        cap['agent_prompts'] = stamps
        cap['agent_prompt'] = max(s.get('ttl', s['at']) for s in stamps)
    else:
        cap.pop('agent_prompts', None)
        cap.pop('agent_prompt', None)


def _pending_agent_prompts(cap, at=None):
    """Pending agent stamps still within AGENT_PROMPT_TTL at `at` (default now)."""
    now = time.time() if at is None else at
    stamps = cap.get('agent_prompts')
    if stamps:
        if not _agent_prompt_fresh(cap, now):
            return []
        return [dict(s) for s in stamps if now < s.get('ttl', s['at']) + AGENT_PROMPT_TTL]
    if _agent_prompt_fresh(cap, now):
        sent = cap['agent_prompt']
        return [{'at': sent, 'ttl': sent}]
    return []


def _stamp_newer_than_restart(stamp, start):
    """True when a pre-delivery stamp belongs to a turn that starts after `start`."""
    if not isinstance(start, dict):
        return False
    if stamp.get('after') is not None and stamp['after'] == start.get('id'):
        return True
    if stamp.get('pre') and _is_time(start.get('at')) and start['at'] < stamp['at']:
        return True
    return False


def _parent_sent(cap, at=None):
    """An upgrade pause also counts a parent send that started before delivery, and one that failed."""
    sent = max((cap[field] for field in ('parent_send_at', 'parent_window_at') if field in cap), default=None)
    at = time.time() if at is None else at
    return _agent_prompt_fresh(cap, at) or sent is not None and at < sent + AGENT_PROMPT_TTL


def _renew_parent_window(cap, started_at, finished_at, *, legacy_agent=False):
    """Carry parent evidence across a fresh completion during an upgrade pause."""
    sent = max((cap[field] for field in ('agent_prompt', 'parent_send_at') if field in cap), default=None)
    window = cap.get('parent_window_at')
    if window is not None and (sent is None or window >= sent):
        return False  # One send renews its window once. Its own turn can read with no start or before its marker.
    # A completion with no start time cannot show that it started after the send, so it carries the evidence too.
    carry = legacy_agent if sent is None else (not _is_time(started_at) or started_at < sent) and sent <= finished_at
    if not carry:
        return False
    # A timestamp cannot identify a queued parent turn if the watcher misses this completion
    # or the prompt stays queued beyond the renewed window.
    # The send time stays, so a later turn is judged from the send and the window renews only once.
    _keep_latest_time(cap, 'parent_window_at', (cap, {'parent_window_at': finished_at}))
    return True


def _round_limit(cap):
    if 'mak_grants' in cap:
        return cap['limit']
    return min(cap.get('limit', MAX_ROUNDS), MAX_ROUNDS + EXTRA_ROUNDS)


def _counts_at_limit(cap, counts, next_round=None):
    failed = [counts.get(key, 0) + (key == next_round) for key in ('rounds', 'empty_rounds')]
    if 'auto_until' in cap:
        return (_failed_rounds(cap) + (next_round in COUNTS) >= cap['auto_until']
                or counts.get('stale_rounds', 0) >= MAX_ROUNDS)
    if 'mak_grants' in cap:
        return (max(failed) >= _round_limit(cap) or sum(failed) >= cap['grant_rounds'] + EXTRA_ROUNDS
                or counts.get('stale_rounds', 0) >= MAX_ROUNDS)
    # Switching between changed and unchanged work cannot extend the grant, and a granted task never runs more
    # than MAX_ROUNDS + EXTRA_ROUNDS failed reviews for one reviewer.
    return max(failed) >= _round_limit(cap) or (
        'grant_rounds' in cap and sum(failed) >= min(cap['grant_rounds'] + EXTRA_ROUNDS, MAX_ROUNDS + EXTRA_ROUNDS)) or (
        counts.get('stale_rounds', 0) >= MAX_ROUNDS)  # approvals in a row that could not be verified


def _task_allowance_spent(cap):
    return 'auto_until' in cap and _failed_rounds(cap) >= cap['auto_until']


def _at_round_limit(cap):
    return cap.get('stale_paused', False) or _task_allowance_spent(cap) or any(
        _counts_at_limit(cap, counts) for counts in cap.get('counts', {}).values())


def _waiting_at_round_limit(cap):
    # An approval can spend the last task round without leaving work to review.
    return _at_round_limit(cap) and ('auto_until' not in cap or cap.get('paused') is True)


def _stale_limit(cap):
    return cap.get('stale_paused', False) or any(
        counts.get('stale_rounds', 0) >= MAX_ROUNDS for counts in cap.get('counts', {}).values())


def _at_cap(cap):
    # An unreadable pause can survive an agent relink. A round cap still requires a restart or grant.
    return (cap.get('paused') and not cap.get('unreadable')) or _at_round_limit(cap)


def _pause_at_limit(cap, link):
    if _at_round_limit(cap) and not cap.get('paused'):
        cap.update(paused=True, name=link['name'])
        return True
    return False


def _record_round(cap, link, field):
    """Stage the increment and its pause for the same locked write in _apply_step."""
    if _task_allowance_spent(cap):
        return _pause_at_limit(cap, link)
    reviewer = _reviewer_key(link)
    counts = cap.get('counts', {})
    own = dict(counts.get(reviewer, {}))
    if field != 'stale_rounds':
        own.pop('stale_rounds', None)  # findings end this reviewer's run of mismatched approvals
        _clear_restart_counts(cap, reviewer, ('stale_rounds',))
    own[field] = own.get(field, 0) + 1
    cap['counts'] = {**counts, reviewer: own}
    if 'auto_rounds' in cap:
        cap['auto_rounds'] += 1
    return _pause_at_limit(cap, link)


def _finding_binding(link):
    head, folder, repo = (link.get(field) for field in ('review_commit', 'review_folder', 'review_repo'))
    if (link.get('review_clean') is True and isinstance(head, str) and FULL.fullmatch(head)
            and isinstance(folder, str) and folder and _is_repo(repo)):
        return head, folder, repo
    return None


def _same_finding_scope(binding, scope):
    return (binding is not None and isinstance(scope, dict) and scope.get('dirty') is False
            and (scope.get('commit'), scope.get('folder')) == binding[:2])


def _verified_finding_scope(binding, scope):
    # Verify the repository through the live worktree's common Git directory.
    return _same_finding_scope(binding, scope) and _call(review_scope.repo_identity, binding[1]) == binding[2]


def _transcript_version(worker):
    try:
        info = os.stat(worker['transcript'])
    except (OSError, KeyError, TypeError, ValueError):
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _remember_findings(cap, link, worker, reviewer, live_scope, reply, *, empty=False, approved=False):
    thread = link.get('reviewer_thread')
    if 'auto_rounds' not in cap or thread is None:
        return False
    history = cap.get('auto_findings', {})
    if thread not in history and len(history) >= MAX_LINKS:
        return False
    previous = history.get(thread, {})
    binding = _finding_binding(link)
    worker_thread = helper_tabs.verified_thread(worker)
    if (worker_thread is None or worker_thread != link.get('worker_thread')
            or helper_tabs.verified_thread(reviewer) != thread or not _verified_finding_scope(binding, live_scope)):
        binding = None
    report = review_progress.parse(reply)
    if (approved and isinstance(previous, dict) and review_progress._ids(previous.get('open', []))
            and link.get('approved_commit') == link.get('review_commit') and reply):
        report = (set(), set(previous.get('open', ())), review_progress.needs_mak(reply))
    result, progress = review_progress.advance(previous, binding, report, empty)
    if progress:
        result['progress_reply'] = [link.get('request_id'), _digest(reply)]
    cap['auto_findings'] = {**history, thread: result}
    return progress


def _peer_links(rows, link):
    """Include links still waiting for the worker's conversation to bind."""
    worker, thread = _cap_key(link)
    return [row for row in rows if _is_link(row) and _matches(row, worker, thread)
            and row['reviewer'] != link['reviewer']]


def _peer_progress(cap, binding, peers, entries, review_reply):
    """Check each peer's progress or approval on this commit. None means a peer still owes its verdict."""
    waiting = False
    for peer in peers:
        entry = entries.get(peer['reviewer'])
        thread = peer['reviewer_thread']
        if (peer.get('worker_thread') != cap.get('worker_thread') or thread is None
                or helper_tabs.verified_thread(entry) != thread or _finding_binding(peer) != binding):
            return False
        request = peer.get('request_id') or peer.get('last_review_request')
        if not isinstance(request, str) or not re.fullmatch(r'[0-9a-f]{8}', request):
            return False
        text = _call(lambda entry: review_reply(entry, request), entry)
        if peer.get('awaiting') and (text is None or text is REPLY_PENDING or text is REPLY_BACKGROUND):
            waiting = True
            continue
        if not isinstance(text, str) or review_progress.needs_mak(text):
            return False
        if _named_commit(text.strip()) == binding[0]:
            if peer.get('awaiting') or peer.get('approved_commit') == binding[0]:
                continue
            return False
        previous = cap.get('auto_findings', {}).get(thread, {})
        if peer.get('awaiting'):
            _, progress = review_progress.advance(previous, binding, review_progress.parse(text),
                                                 peer.get('empty_turn') is True)
        else:
            progress = (isinstance(previous, dict)
                        and previous.get('progress_reply') == [request, _digest(text.strip())])
        if not progress:
            return False
    return None if waiting else True


def _clear_restart_counts(cap, reviewer, fields):
    restart = cap.get('restart')
    baseline = restart.get('counts', {}) if restart is not None else {}
    if reviewer in baseline:
        own = {field: count for field, count in baseline[reviewer].items() if field not in fields}
        cap['restart'] = {**restart, 'counts': {**baseline, reviewer: own}}


INTRO = ('Review its work: check the changes and the claims, then list what is wrong or missing. '
         'Start your reply with APPROVED if nothing is. Tether sends your reply to that tab.')
DEFERRAL_RULE = ('If there is nothing for you to review, start your reply with DEFERRED and give the reason in one '
                 'line: nothing changed since your last review and your verdict stands, or the tab says that the work '
                 'is not ready (for example it waits for a commit). Tether then counts no round and asks you again '
                 'after the next change or commit. Put no new findings in a DEFERRED reply. ')
# B1267: a request that carries the worker's answer to open findings at the same commit. The usual deferral rule would
# let the reviewer defer a dispute, and the commit would never get a verdict.
ANSWER_RULE = ('The tab answered your findings without a code change. Judge its reasons: approve this commit if they '
               'hold, or list the findings that still stand and why. Reply DEFERRED only when the reply says the fix '
               'is not ready yet. ')


REQUEST_POINTER = '[Tether review request]'
# Match the inline request or its file pointer. Allow a folder note and wrapped whitespace.
REQUEST_PATTERN = re.compile(
    r'(?:' + re.escape(REQUEST_POINTER)
    + r'|\[Tether review\]\s+The\s+\S+\s+tab\s+“.{0,300}?”\s+\(%[0-9]+\)\s+finished\s+a\s+turn\.\s+'
    + r'\s+'.join(re.escape(word) for word in INTRO.split()) + r')\s+Review\s+id:\s+([0-9a-f]{8})\.', re.S)
# B1688: the worker that a request names, and a request's file pointer in an input box, without its white space.
# Claude's pointer ends with the delivery line (B1049).
REQUEST_WORKER = re.compile(r'\[Tether review\] The \S+ tab “.{0,300}?” \((%[0-9]+)\) finished a turn\. ', re.S)
REQUEST_DRAFT = re.compile(re.escape(REQUEST_POINTER.replace(' ', ''))
                           + r"Reviewid:([0-9a-f]{8})\.Readthefulltextin.*?([0-9a-f]{32}\.txt)'?"
                           + r'(?:\[Tetherid([0-9a-f]{16})\])?')


def _follow_up_change(link, worker, scope):
    """Compare the verdict with one live scope. Return (changed or None, scope for the request)."""
    before = link.get('approved_state')
    if before is None:  # older links may only have the review's binding
        commit = link.get('approved_dirty') or link.get('review_commit')
        before = dict(commit=commit, dirty=False if commit and link.get('review_clean') else None,
                      folder=link.get('review_folder'), git_dir=link.get('review_git_dir'))
    folder, at = before.get('folder'), before.get('at')
    fields = ('commit', 'dirty', 'mark')
    held_work = link.get('held_work')
    unknown = (None, SCOPE_UNREADABLE if held_work else None)
    if not held_work and (at is None or scope is None) and all(before.get(field) is None for field in fields):
        return False, None  # no verdict baseline
    # With no saved folder, resolve it as the verdict's HEAD read did: the usual request rule.
    entry = dict(_review_entry(worker, folder, before.get('git_dir')), review_after=at) if folder else worker
    live = _call(scope, entry)
    if isinstance(live, ScopeUnconfirmed):
        return None, live
    if not isinstance(live, dict) or not isinstance(live.get('commit'), str):
        return unknown
    dirty, mark, before_mark = live.get('dirty'), live.get('mark'), before.get('mark')
    if type(dirty) is not bool or not isinstance(mark, str):
        return unknown
    if at is not None and folder and live.get('folder') and live['folder'] != folder:
        return True, live  # a newer gate record selected a worktree with no baseline
    changed = (before.get('commit') not in (None, live['commit'])
               or type(before.get('dirty')) is bool and dirty != before['dirty']  # a new or removed draft
               or before_mark is not None and not review_scope.same_work_mark(before_mark, mark))
    if not changed and any(before.get(field) is None for field in fields):
        return unknown
    return changed, live


def _wait_for_scope(link, cap, reply_effect, *, unconfirmed=False, settle=True, attempt=None, reason=None):
    """Retry this completion with bounded backoff, then pause if there is still no scope. With `settle` False the
    timeout changes nothing: a tick that could not read the worker's turn must not pause the cap. `attempt` names
    the unconfirmed commit attempt: a new one starts its own wait, whatever timer an earlier attempt left."""
    if attempt is not None and link.get('scope_attempt') != attempt:
        for key in SCOPE_RETRY_FIELDS:
            link.pop(key, None)
        link['scope_attempt'] = attempt
    now = time.time()
    since = link.get('scope_since')
    reset = cap.get('scope_reset')
    fresh_wait = since is None or link.get('scope_reset') != reset
    since = now if fresh_wait else min(since, now)  # A clock rollback must not stretch the wait.
    deadline = since + SCOPE_WAIT
    if now < deadline:
        failures = 0 if fresh_wait else link.get('scope_ticks', 0)
        delay = SCOPE_BACKOFF[min(failures, len(SCOPE_BACKOFF) - 1)]
        link.update(scope_ticks=failures + 1, scope_since=since, scope_retry_at=min(now + delay, deadline))
        if reset is None:
            link.pop('scope_reset', None)
        else:
            link['scope_reset'] = reset
    elif settle:
        _pause_unreadable_scope(link, cap)
        link['seen_working'] = False
        if unconfirmed:
            _clear_follow_up(link)
            reply_effect['unconfirmed_scope'] = reason or True
    return link


def _pause_unreadable_scope(link, cap):
    # A user turn or an agent turn that names a clean commit can retry the scope read.
    for key in ('review_commit', 'review_clean', 'review_folder', 'review_git_dir', 'review_repo', 'stale_commit',
                'stale_delivered', 'stale_unreadable', 'confirm_commit', 'follow_up_folder', 'follow_up_git_dir',
                *SCOPE_RETRY_FIELDS):
        link.pop(key, None)
    cap['unreadable'] = True
    cap.pop('scope_recovery', None)


def _clear_follow_up(link):
    for key in ('approved_turn', 'approved_before', 'approved_dirty', 'confirm_ticks', 'follow_up_untimed_at'):
        link.pop(key, None)


def _approval_follow_up(link, worker, scope, last_reply, feedback, source, started_at, finished_at, *, read_change=None):
    """Handle a completion after an approval. Return the scope only if the work changed, or ScopeUnconfirmed when a
    gate row cannot establish the worktree yet."""
    approved = link.get('approved_state') or {}
    at = approved.get('at', feedback['sent_at'] if feedback is not None else None)
    checked_at = link.get('follow_up_checked_at', 0)
    new_finish = finished_at is not None and at is not None and finished_at > max(at, checked_at)
    observed_finish = link['seen_working'] and (finished_at is None or finished_at > checked_at)
    # Some Codex and Antigravity transcripts have no completion timestamp.
    reply_mark = None
    if finished_at is None and 'approved_before' in link and worker.get('agent') in ('codex', 'antigravity'):
        reply_mark = _digest(last_reply(worker))
    new_reply = not link['seen_working'] and reply_mark is not None and reply_mark != link['approved_before']
    if not (observed_finish or new_finish or new_reply or link.get('confirm_ticks')):
        return None
    changed, target = read_change() if read_change is not None else _follow_up_change(link, worker, scope)
    if isinstance(target, ScopeUnconfirmed):
        return target  # The caller waits for the scope. This completion is not consumed and not marked checked.
    if target is not None:
        for key in SCOPE_RETRY_FIELDS:
            link.pop(key, None)
    if changed is None:
        link['confirm_ticks'] = link.get('confirm_ticks', 0) + 1
        if link['confirm_ticks'] < VERIFY_TICKS:
            return None
        # Give up on this turn after VERIFY_TICKS failed scope reads.
    if new_finish:
        link['follow_up_checked_at'] = finished_at
    approved_dirty = link.get('approved_dirty')
    if at is None or started_at is None and finished_at is None:
        # Preserve the observed-turn and reply-digest paths when the transcript has no times.
        handled_approval = finished_at is None and source in ('review-feedback', 'user')
    elif started_at is None:
        # The prompt has no time, so it may be an earlier queued prompt. Keep the marker; the idle guard
        # still lets the reviewer close once this checked completion left the work unchanged.
        handled_approval = False
        if not changed:
            link['follow_up_untimed_at'] = finished_at
    else:
        handled_approval = (source == 'review-feedback' and started_at >= at
                            or source == 'user' and started_at > at)
    if changed or handled_approval:
        _clear_follow_up(link)
    else:
        link.pop('confirm_ticks', None)
        if reply_mark is not None:
            link['approved_before'] = reply_mark  # do not recheck the same untimed completion
    link['seen_working'] = bool(changed)
    if not changed:
        return None
    folder = target.get('folder')
    if folder:
        _save_follow_up_folder(link, target)
    if (approved_dirty and folder == approved.get('folder', link.get('review_folder'))
            and target['commit'] != approved_dirty and target.get('dirty') is False):
        link['confirm_commit'] = approved_dirty
    return target


def _same_scope(before, target, *, commit_only=False):
    if (before is None or target is None or target.get('folder') != before['folder']
            or target['commit'] != before['commit']):
        return False
    old_git_dir, git_dir = before.get('git_dir'), target.get('git_dir')
    if (_is_git_dir(old_git_dir) and _is_git_dir(git_dir)
            and commit_gate.git_dir_key(old_git_dir) != commit_gate.git_dir_key(git_dir)):
        return False
    if commit_only:
        return True
    old_mark, mark = before['mark'], target.get('mark')
    return (target.get('dirty') is before['dirty'] and isinstance(old_mark, str) and isinstance(mark, str)
            and review_scope.same_work_mark(old_mark, mark))


def _named_commit(reply):
    """The commit an approval names right after APPROVED, in lower case, or None. A hash later in the reply does not
    count: only the start says what the approval is for."""
    found = NAMED.match(reply)
    return found[1].lower() if found else None


def _merge(old, updated, stored):
    """Apply the step's changes and keep fields changed only by another writer."""
    missing = object()
    merged = dict(stored)
    for key in set(old) | set(updated):
        if old.get(key, missing) == updated.get(key, missing):
            continue
        if key in PARENT_FIELDS and stored.get(key, missing) != old.get(key, missing):
            if key == 'parent_window_at':
                _keep_latest_time(merged, key, (stored, updated))  # Two watchers can renew the same window.
            continue
        if key == 'agent_prompts':
            before, after = old.get(key, []), updated.get(key, [])
            pending = [stamp for stamp in stored.get(key, []) if stamp not in before or stamp in after]
            pending.extend(stamp for stamp in after if stamp not in before and stamp not in pending)
            _sync_agent_prompts(merged, pending)
        elif key in ('review_prompts', 'late_reviews'):
            before, after = old.get(key, []), updated.get(key, [])
            pending = [marker for marker in stored.get(key, []) if marker not in before or marker in after]
            pending.extend(marker for marker in after if marker not in before and marker not in pending)
            if pending:
                merged[key] = pending
            else:
                merged.pop(key, None)
        elif key in updated:
            merged[key] = updated[key]
        else:
            merged.pop(key, None)
    if merged.get('agent_prompts'):
        merged['agent_prompt'] = max(s.get('ttl', s['at']) for s in merged['agent_prompts'])
    return merged


def _link_id(link):
    return link['worker'], link['reviewer'], link.get('created')


def _link_for(rows, link):
    return next((row for row in rows if _is_link(row) and _link_id(row) == _link_id(link)), None)


def _decision(cap):
    return tuple(cap.get(field) for field in (*CAP_DECISION, 'auto_until', 'auto_rounds', 'scope_reset'))


def _reviewer_ready(link, entries):
    reviewer = entries.get(link['reviewer'])
    thread = helper_tabs._thread(reviewer) if reviewer is not None else None
    return thread is not None and link.get('reviewer_thread') in (None, thread)


def _binding_pending(rows, key, entries):
    # A just-added browser reset wins before delivery only if it can bind to this conversation.
    worker, thread = key
    entry = entries.get(worker)
    if thread is None or entry is None or helper_tabs._thread(entry) != thread:
        return False
    unbound = _cap_for(rows, (worker, None))
    return bool(unbound and unbound.get('pending_reset') and any(
        _is_link(row) and _cap_key(row) == (worker, None) and _reviewer_ready(row, entries) for row in rows))


def _pending_work(link):
    return any(link.get(field) for field in ('seen_working', 'held_work', 'awaiting', 'request_id', 'resend_from'))


def _stall_notice_waits(link):
    return _pending_work(link) and link.get('stall_notice_ticks', 0) < STALL_NOTICE_WAIT_TICKS


def _delivery_target(rows, link, snapshot, entries, delivery):
    key = _cap_key(link)
    stored = _link_for(rows, link)
    cap = _cap_for(rows, key)
    if (stored is None or _cap_key(stored) != key or cap is None
            or _decision(cap) != _decision(snapshot) or _feedback_in_flight.get(key) not in (None, delivery)
            or _binding_pending(rows, key, entries)):
        return None, None
    return stored, cap


def _linked(link, snapshot, entries, *, delivery=None, blocking=None, notice=None, resend=None, peer_links=None,
            intent=None, prompt=None, feedback=None, request=False):
    """Check the link and decision again after the transcript reads and before terminal I/O."""
    with _lock:
        rows = _read()
        key = _cap_key(link)
        stored, cap = _delivery_target(rows, link, snapshot, entries, delivery)
        if stored is None or stored.get('delivery_error'):
            return False
        if (delivery is None or resend is not None) and stored.get('held'):
            return False
        if delivery is None and stored.get('resend_from'):
            return False  # Rebuild the request with the resend note on the next tick.
        if blocking is not None and _at_cap(blocking):
            return False
        if delivery is not None:
            # An automatic grant reserves delivery against the same peers it checked.
            if peer_links is not None and _peer_links(rows, link) != peer_links:
                return False
            # A competing tick may have consumed or replaced this request while its reply was read.
            if resend is not None:
                if stored.get('resend_from') != resend:
                    return False
            elif notice is not None:
                field, value = notice
                if stored.get(field) != value:
                    return False
                if field in NO_REQUEST_TAILS and (stored.get('held') or any(
                        row.get(f'{field}_sent') == value for row in _peer_links(rows, link))):
                    return False
                if field == 'stall_notice' and (_stall_notice_waits(stored) or stored.get('stall_alert')
                                                 or stored.get('stall_notice_sent')
                                                 or cap.get('feedback_turn') != snapshot.get('feedback_turn')):
                    return False
            elif request:
                if stored.get('awaiting') or stored.get('held') or stored.get('resend_from'):
                    return False
            elif not stored.get('awaiting') or any(stored.get(field) != link.get(field)
                    for field in ('request_id', 'send_reply', 'reviewer_before')):
                return False
            # The browser holds SEND_LOCK when it calls add. Never take that lock while holding _lock.
            if intent is not None:
                field, value = intent
                stored[field] = value
                if field == 'stall_notice_sent':
                    stored['stall_notice_at'] = feedback['sent_at']
                if feedback is not None:
                    _record_feedback(cap, prompt, feedback)
                _write(rows)
            _feedback_in_flight[key] = delivery
        return True


def _claim_undelivered_notice(link, snapshot, entries, delivery, error, intent, prompt, feedback):
    """Reserve just the worker notice while normal delivery remains blocked on this link."""
    with _lock:
        rows = _read()
        stored, cap = _delivery_target(rows, link, snapshot, entries, delivery)
        if (stored is None or stored.get('delivery_error') != error
                or any(field in stored for field in UNDELIVERED_FIELDS)
                or cap.get('feedback_turn') != snapshot.get('feedback_turn')):
            return False
        field, value = intent
        stored[field] = value
        _record_feedback(cap, prompt, feedback)
        _write(rows)
        _feedback_in_flight[_cap_key(link)] = delivery
    return True


def _cancel_send(link, delivery, intent, *, prompt=None, feedback=None, prior_feedback=None,
                 keep_reservation=False):
    key = _cap_key(link)
    with _lock:
        try:
            if intent is not None and _feedback_in_flight.get(key) is delivery:
                rows = _read()
                stored = _link_for(rows, link)
                field, value = intent
                cleared = stored is not None and stored.get(field) == value
                if cleared:
                    stored.pop(field)
                    if field == 'stall_notice_sent':
                        stored.pop('stall_notice_at', None)
                if feedback is not None and (cap := _cap_for(rows, key)) is not None:
                    prompts = cap.get('review_prompts', ())
                    if prompt in prompts:
                        cap['review_prompts'] = [marker for marker in prompts if marker != prompt]
                        if not cap['review_prompts']:
                            cap.pop('review_prompts')
                        cleared = True
                    if cap.get('feedback_turn') == feedback:
                        if prior_feedback is None:
                            cap.pop('feedback_turn')
                        else:
                            cap['feedback_turn'] = prior_feedback
                        cleared = True
                if cleared:
                    _write(rows)
        finally:
            if not keep_reservation:
                _release(key, delivery)


def finish_deliveries(timeout):
    """Wait until each message that left is recorded on its link, then stop every later write (B1688): a request that was
    sent and not recorded goes out again after a restart. The caller holds SEND_LOCK and the process is about to end."""
    deadline = time.monotonic() + timeout
    while _feedback_in_flight and time.monotonic() < deadline:
        time.sleep(.02)
    _lock.acquire(timeout=max(0, deadline - time.monotonic()))


def _release(key, delivery, *, writing=False):
    if _feedback_in_flight.get(key) is delivery:
        del _feedback_in_flight[key]
        if not writing:
            # A refused send has no round to write, but a concurrent stop may still need to transfer counts.
            rows = _read()
            cap = _cap_for(rows, key)
            if cap is not None and cap.get('pending_adoption'):
                _write(rows)


def _call(callback, entry):
    """An optional lookup for one worker. A missing callback or lookup error gives None."""
    if callback is None:
        return None
    try:
        return callback(entry)
    except Exception:
        return None


def _review_entry(worker, folder, git_dir=None):
    """Pass the request's folder to a Git lookup without changing the live pane entry."""
    if isinstance(folder, str) and folder:
        entry = dict(worker, review_folder=folder)
        if _is_git_dir(git_dir):
            entry['review_git_dir'] = dict(git_dir)
        else:
            entry.pop('review_git_dir', None)
        return entry
    if 'review_git_dir' in worker:
        return {key: value for key, value in worker.items() if key != 'review_git_dir'}
    return worker


def _location(value):
    if isinstance(value, str) and value:
        return value, None
    if isinstance(value, tuple) and len(value) == 2:
        folder, git_dir = value
        if isinstance(folder, str) and folder:
            return folder, dict(git_dir) if _is_git_dir(git_dir) else None
    return None, None


def _save_follow_up_folder(link, target):
    link['follow_up_folder'] = target['folder']
    if _is_git_dir(target.get('git_dir')):
        link['follow_up_git_dir'] = dict(target['git_dir'])
    else:
        link.pop('follow_up_git_dir', None)


def _clear_unreadable_scope(cap):
    if cap.pop('unreadable', None):
        cap['scope_reset'] = secrets.token_hex(8)
        cap.pop('scope_recovery', None)


def _drop_scope_recovery(cap):
    if cap.pop('scope_recovery', None) is not None:
        cap['scope_reset'] = secrets.token_hex(8)  # Retry timers for the old completion must expire with it.


def _reset_cap(cap, start=None, *, replayed=False, keep_agent_prompt=False):
    _drop_scope_recovery(cap)
    drop = ('parent_stage', 'parent_missing', 'grant_pending', 'grant_delivery_error', 'escalate')
    if not keep_agent_prompt:
        drop = ('agent_prompt', 'agent_prompts', 'agent_prompt_after', *drop)
    for field in drop:
        cap.pop(field, None)
    # Mak's answer restarts the ordinary review even when it cannot establish an automatic task.
    if not replayed or 'auto_until' not in cap:
        for field in ('limit', 'grant_rounds', 'mak_grants', 'auto_until'):
            cap.pop(field, None)
    if not replayed:
        cap.pop('auto_rounds', None)
        cap.pop('auto_findings', None)
    if start is None:
        cap.pop('restart', None)  # A saved cap has no live turn baseline.
    cap['counts'] = {} if start is None else _reviewer_counts_since(cap.get('counts', {}), start.get('counts', {}))
    cap.pop('stale_paused', None)
    if start is None or start.get('paused') or not _at_round_limit(cap):
        for field in ('paused', 'pause_alert_pending', 'upgrade_alerted', 'upgrade_alert_deferred', 'upgrade_at'):
            cap.pop(field, None)
        _clear_unreadable_scope(cap)
    cap['cap_reset'] = secrets.token_hex(8)


def _scope_recovery_expired(cap):
    recovery = cap['scope_recovery']
    now = time.time()
    created = min(recovery['created'], now)  # Clamp a saved time if the clock moved back.
    if created != recovery['created']:
        cap['scope_recovery'] = {**recovery, 'created': created}
    return now >= created + SCOPE_WAIT


def _expected_repository(link, worker):
    return link.get('review_repo') or link.get('approved_repo') or review_scope.repo_identity(worker.get('cwd'))


def _named_commits(worker, turn_reply):
    reply = _call(turn_reply, worker)
    return set(FULL_IN_REPLY.findall(reply.lower())) if isinstance(reply, str) else set()


def _named_scope(link, worker, scope, turn_reply, finished_at):
    """Check once per completion for a single named clean HEAD in the expected repository."""
    if not _is_time(finished_at) or link.get('scope_retry_seen') == finished_at:
        return None
    link['scope_retry_seen'] = finished_at
    named = _named_commits(worker, turn_reply)
    if len(named) != 1:
        return None
    commit, = named
    deferred = link.get('deferred')
    if isinstance(deferred, dict) and deferred.get('commit') == commit:
        return None
    expected = _expected_repository(link, worker)
    if expected is None:
        return None

    # Read the records first so a worktree that replaces a listed folder cannot supply its Git directory.
    records = _call(review_scope.worktree_git_dirs, expected['path'])
    listed = _call(review_scope.worktrees, expected['path'])
    if records is None or listed is None:
        return None
    folders = {folder for folder, oid in listed if oid == commit}
    if len(folders) != 1:
        return None
    folder, = folders
    if not PLAIN_PATH.fullmatch(folder) or _request_text(folder) != folder:
        return None  # The request must name the folder exactly as Git lists it.
    selected = commit_gate.git_dir_key(records.get(folder))
    if selected is None:
        return None
    target = _call(scope, _review_entry(worker, folder, records[folder]))
    if (not isinstance(target, dict) or target.get('commit') != commit
            or target.get('dirty') is not False or target.get('folder') != folder
            or commit_gate.git_dir_key(target.get('git_dir')) != selected):
        return None
    repo = review_scope.repo_identity(folder)
    if repo != expected or commit_gate.live_git_dir_key(folder) != selected:
        return None

    again = _call(review_scope.worktrees, expected['path'])
    records = _call(review_scope.worktree_git_dirs, expected['path'])
    if (again is None or {(path, oid) for path, oid in again if oid == commit} != {(folder, commit)}
            or records is None or commit_gate.git_dir_key(records.get(folder)) != selected):
        return None
    return {**target, 'repo': repo}


def _read_scope_recovery(link, worker, scope, recovery):
    """Recheck the stored worktree. Return SCOPE_UNREADABLE for a failed read or None for a mismatch."""
    folder, repo = recovery['folder'], recovery['repo']
    git_dir = recovery.get('git_dir')
    key = commit_gate.git_dir_key(git_dir)
    if key is None:
        return SCOPE_UNREADABLE  # Rows from before B524 have no worktree identity to verify.
    target = _call(scope, _review_entry(worker, folder, git_dir))
    if (not isinstance(target, dict) or not isinstance(target.get('commit'), str)
            or not isinstance(target.get('folder'), str) or type(target.get('dirty')) is not bool):
        live_key = commit_gate.live_git_dir_key(folder)
        return None if live_key is not None and live_key != key else SCOPE_UNREADABLE
    target_key = commit_gate.git_dir_key(target.get('git_dir'))
    if (target_key is not None and target_key != key) or target['folder'] != folder:
        return None
    actual = review_scope.repo_identity(target['folder'])
    expected = _expected_repository(link, worker)
    live_key = commit_gate.live_git_dir_key(folder)
    if live_key is not None and live_key != key:
        return None
    if target_key is None or live_key is None or actual is None or expected is None:
        return SCOPE_UNREADABLE
    if target['commit'] == recovery['commit'] and not target['dirty'] \
            and actual == expected == repo:
        return {**target, 'repo': repo}
    return None


def _probe_deferred(link, worker, scope, commit, folder):
    """Return the changed worktree and its Git directory for a commit wait, or the full scope for a change wait.
    The scope is ScopeUnconfirmed when a gate row shows a commit attempt that Git cannot confirm."""
    key = _link_id(link)
    now = time.monotonic()
    with _probe_lock:
        if now - _last_defer_probe.get(key, float('-inf')) < DEFER_PROBE_GAP:
            return None, None
        _last_defer_probe[key] = now
    deferred = link['deferred']
    if deferred['wait'] == 'commit':
        current, current_git_dir = _location(_call(folder, worker))
        if current:
            if current_git_dir is None and current == deferred['folder']:
                current_git_dir = deferred.get('git_dir')
            head = _call(commit, _review_entry(worker, current, current_git_dir))
            if isinstance(head, str) and head and (current != deferred['folder'] or head != deferred['commit']):
                return (current, current_git_dir), None
            if current == deferred['folder'] and _is_git_dir(deferred.get('git_dir')):
                live = commit_gate.live_git_dir_key(current)
                if live is not None and live != commit_gate.git_dir_key(deferred['git_dir']):
                    return (current, current_git_dir), None
        elif isinstance(target := _call(scope, worker), ScopeUnconfirmed):
            # The folder lookup gives no folder for a commit attempt that Git cannot confirm. That attempt is a
            # change to the work: the caller must retry and then alert, not wait in silence.
            return None, target
    else:
        target = _call(scope, worker)
        if isinstance(target, ScopeUnconfirmed):
            return None, target
        if (isinstance(target, dict) and isinstance(target.get('commit'), str) and target['commit']
                and isinstance(target.get('folder'), str) and target['folder']
                and type(target.get('dirty')) is bool and isinstance(target.get('mark'), str)
                and not _same_scope(deferred, target)):
            return None, target
    # This read shows no change and no commit attempt that Git cannot confirm. A scope timer on the link belongs to an
    # earlier attempt. Drop it: an expired timer would pause a later attempt on its first poll, before any retry.
    for field in SCOPE_RETRY_FIELDS:
        link.pop(field, None)
    return None, None


def _verdict_state(link, worker, scope, commit=None, verified_folder=None, verified_git_dir=None):
    """Read the verdict's worktree before delivery can start another worker turn. When the scope read fails, keep the
    approved commit and the worktree that the HEAD read just verified, so a later commit there is still a change.
    An unconfirmed gate row gives no verdict scope."""
    bound_folder = link.get('review_folder')
    folder = bound_folder or verified_folder
    git_dir = link.get('review_git_dir') if bound_folder else None
    if git_dir is None and folder == verified_folder:
        git_dir = verified_git_dir
    live = _call(scope, _review_entry(worker, folder, git_dir))
    if isinstance(live, ScopeUnconfirmed):
        return None
    live = live if isinstance(live, dict) else {}
    verdict = dict(commit=live.get('commit') or commit, dirty=live.get('dirty'), mark=live.get('mark'),
                   folder=folder or live.get('folder'))
    if _is_git_dir(live.get('git_dir')):
        git_dir = live['git_dir']
    # Keep the bound identity when Git could not read the scope.
    if _is_git_dir(git_dir):
        verdict['git_dir'] = dict(git_dir)
    return verdict


def _gate_verdict_state(live, folder, gate_key):
    """Build a named verdict only from a full scope read in the Git directory the gate selected."""
    if (isinstance(live, dict) and isinstance(live.get('commit'), str) and FULL.fullmatch(live['commit'])
            and type(live.get('dirty')) is bool and isinstance(live.get('mark'), str)
            and _is_git_dir(live.get('git_dir')) and commit_gate.git_dir_key(live['git_dir']) == gate_key):
        return dict(commit=live['commit'], dirty=live['dirty'], mark=live['mark'], folder=folder,
                    git_dir=dict(live['git_dir']))
    return None


def _request_text(value):
    # A field cannot start a new line or mimic the delimiter that the UI uses to find the worker's reply.
    value = value.replace('\r\n', '\n').removesuffix('\n')
    return value.replace('\n', ' ').replace('Its last reply:', r'Its last reply\:')


def _checklist_binding(result, folder):
    if not isinstance(result, dict):
        return ''
    if result.get('status') == 'unchecked':
        reason = result.get('reason')
        if isinstance(reason, str) and reason.strip():
            return f'Reliability checklist: not checked ({_request_text(reason)[:200]}). '
        return ''
    rows = result.get('rows')
    if result.get('status') != 'hit' or not isinstance(rows, list) or not rows:
        return ''
    fields = ('id', 'title', 'check', 'incident')
    if not all(isinstance(row, dict) and all(isinstance(row.get(key), str) and row[key].strip() for key in fields)
               for row in rows):
        return ''
    lines = [f'\nReliability checklist: this diff hits {len(rows)} row(s) of '
             'origin/main:docs/reliability-checklist.md. Confirm each check in your reply:']
    for row in rows[:8]:
        row_id, title, check, incident = (row[key] for key in fields)
        line = _request_text(f'- {row_id} {title}: {check} (Incident: {incident})')
        lines.append(line if len(line) <= 400 else f'{line[:399]}…')
    if len(rows) > 8:
        lines.append(f'- and {len(rows) - 8} more: run python3 scripts/checklist.py --repo {folder}')
    return '\n'.join(lines) + '\n'


def _can_send(entry, state, clear):
    return (state == 'Idle' or state == 'Working' and entry.get('agent') == 'claude') and clear(entry['id'])


def _send_message(entry, text, state, send, clear, *, accept_unknown=False, report_failure=False):
    if not _can_send(entry, state, clear):
        return False
    try:
        if send(entry, text, state) is False:
            return False
    except (DraftUnverified, DeliveryUncertain):
        raise
    except UnconfirmedDelivery:
        if report_failure:
            raise
        if not accept_unknown:
            return False
    except (DraftError, RuntimeError):
        if report_failure:
            raise
        return False
    _last_sent[entry['id']] = time.monotonic()
    return True


def _record_feedback(cap, prompt, feedback):
    if prompt is not None:
        cap['review_prompts'] = [*cap.get('review_prompts', ()), prompt]
    cap['feedback_turn'] = feedback


def _send_worker(link, cap, snapshot, worker, text, state, send, clear, entries, delivery,
                 *, kind=None, blocking=False, notice=None, peer_links=None, intent=None,
                 guarded_send=None, ready_state=None):
    prompt = feedback = None
    undelivered = notice is not None and notice[0] == 'delivery_error'
    # A later notice in this step must not release an earlier delivery's reservation.
    already_reserved = _feedback_in_flight.get(_cap_key(link)) is delivery

    def ready():
        nonlocal prompt, feedback
        if ready_state is not None and ready_state(worker)['state'] != state:
            return False
        sent_at = time.time()
        prompt = [kind, sent_at] if kind is not None else None
        feedback = {'sent_at': sent_at, 'phase': 'queued' if state == 'Working' else 'pending'}
        if undelivered:
            return _claim_undelivered_notice(link, snapshot, entries, delivery, notice[1], intent, prompt, feedback)
        return _linked(link, snapshot, entries, delivery=delivery, blocking=cap if blocking else None,
                       notice=notice, peer_links=peer_links, intent=intent, prompt=prompt, feedback=feedback)

    if not _can_send(worker, state, clear):
        return False
    if guarded_send is not None:
        def send(entry, message, state):
            return bool(guarded_send(entry, message, state, ready=ready))
    elif not ready():
        return False
    try:
        sent = _send_message(worker, text, state, send, clear, accept_unknown=intent is not None,
                             report_failure=undelivered)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        if not undelivered and not isinstance(exc, (DraftUnverified, DeliveryUncertain)):
            raise
        if not isinstance(exc, UnconfirmedDelivery):
            _cancel_send(link, delivery, intent, prompt=prompt, feedback=feedback,
                         prior_feedback=snapshot.get('feedback_turn'), keep_reservation=True)
        if undelivered:
            link['undelivered_notice_error'] = str(exc)
        else:
            link['delivery_error'] = {'pane': worker['id'], 'message': str(exc)}
        return False
    if not sent:
        _cancel_send(link, delivery, intent, prompt=prompt, feedback=feedback,
                     prior_feedback=snapshot.get('feedback_turn'), keep_reservation=already_reserved)
        return False
    _record_feedback(cap, prompt, feedback)
    if state == 'Working':
        link['worker_busy_send'] = True
        if notice is None:
            link['seen_working'] = True
    return True


def _send_correction(link, correction, cap, snapshot, entries, status, send, clear, delivery):
    worker = entries.get(link['worker'])
    if worker is None or helper_tabs._thread(worker) != link.get('worker_thread') or not _reviewer_ready(link, entries):
        return
    now = correction['now']
    detail = (f'This tab is now at {now}.' if now else
              "Tether could not read this tab's commit after the approval, so the approval cannot be checked.")
    end = (CORRECTION_PAUSED if _at_cap(cap) or cap.get('unreadable') else
           CORRECTION_REQUESTED if link['stale_correction']['requested'] else CORRECTION_WAIT)
    text = f"{CORRECTION_HEAD}{correction['commit']} only. {detail} {CORRECTION_ACTION} {end}"
    # Claude can receive the correction while working, after it may already have acted on the approval.
    if _send_worker(link, cap, snapshot, worker, text, status(worker)['state'], send, clear, entries, delivery,
                    kind='review-correction', notice=('stale_correction', correction)):
        link.pop('stale_correction')


def _recover_stall_notice(link, cap, worker, status, read_notice):
    """Reconcile a saved notice intent against the worker transcript before processing the link."""
    key = _cap_key(link)
    # The sent marker and pending notice coexist until the terminal delivery is resolved.
    notice = link.get('stall_notice')
    if (not notice or link.get('stall_notice_sent') != notice or worker is None
            or helper_tabs._thread(worker) != key[1]):
        return link, cap
    with _lock:
        if key in _feedback_in_flight:
            return link, cap
    sent_at = link.get('stall_notice_at')
    if sent_at is None:  # The previous store format kept the time only on the cap's prompt marker.
        sent_at = max((marker[1] for marker in cap.get('review_prompts', ())
                       if isinstance(marker, list) and marker[0] == 'review-stall'), default=None)
    found = None
    if read_notice is not None and sent_at is not None:
        def matches(text):
            match = _stall_message(_relay_text(text))
            return match is not None and match['request_id'] == notice

        found = read_notice(worker, sent_at, matches)
    if found is False and status(worker)['state'] != 'Idle':
        return link, cap

    fields = ('stall_notice', 'stall_notice_sent', 'stall_notice_at', 'stall_notice_unreadable_ticks')
    with _lock:
        rows = _read()
        stored = _link_for(rows, link)
        current = _cap_for(rows, key)
        if (stored is None or current is None or _cap_key(stored) != key or key in _feedback_in_flight
                or any(stored.get(field) != link.get(field) for field in fields)):
            return None, None
        unreadable = False
        if found is None:
            ticks = stored.get('stall_notice_unreadable_ticks', 0) + 1
            if ticks < STALL_NOTICE_UNREADABLE_TICKS:
                stored['stall_notice_unreadable_ticks'] = ticks
                if sent_at is not None:
                    stored['stall_notice_at'] = sent_at
                _write(rows)
                return stored, current
            unreadable = True
        stored.pop('stall_notice_unreadable_ticks', None)
        if found or unreadable:
            stored.pop('stall_notice')
            stored.pop('stall_notice_ticks', None)
            _write(rows)
            if unreadable:
                print(f'review stall notice counted as sent after {ticks} unreadable ticks: '
                      f'worker={key[0]} request={notice}', file=sys.stderr, flush=True)
            return stored, current  # Keep the prompt marker for normal turn tracking.

        # The guarded send will save a fresh intent and marker. Retire only this unused attempt's marker.
        stored.pop('stall_notice_sent')
        stored.pop('stall_notice_at', None)
        marker = ['review-stall', sent_at]
        prompts = current.get('review_prompts', ())
        if marker in prompts:
            current['review_prompts'] = [prompt for prompt in prompts if prompt != marker]
            if not current['review_prompts']:
                current.pop('review_prompts')
            if current.get('feedback_turn', {}).get('sent_at') == sent_at:
                current.pop('feedback_turn')
        _write(rows)
        return stored, current


def _send_stall_notice(link, request_id, cap, snapshot, entries, status, send, clear, delivery, request_send):
    worker = entries.get(link['worker'])
    if worker is None or helper_tabs._thread(worker) != link.get('worker_thread') or not _reviewer_ready(link, entries):
        return
    if _stall_notice_waits(link) or link.get('stall_alert') or link.get('stall_notice_sent'):
        return
    resent = STALL_RESENT if link.get('stall_resent') else ''
    text = f"{STALL_HEAD}{link['reviewer']} to review id {request_id}{resent}. {STALL_ACTION}{STALL_TAIL}"
    if _send_worker(link, cap, snapshot, worker, text, 'Idle', send, clear, entries, delivery,
                    kind='review-stall', notice=('stall_notice', request_id), intent=('stall_notice_sent', request_id),
                    guarded_send=request_send, ready_state=status):
        link.pop('stall_notice')
        link.pop('stall_notice_ticks', None)


def _send_undelivered_notice(link, error, cap, snapshot, entries, status, send, clear, delivery, request_send):
    if error['pane'] != link['reviewer'] or any(field in link for field in UNDELIVERED_FIELDS):
        return
    worker = entries.get(link['worker'])
    if (worker is None or helper_tabs._thread(worker) != link.get('worker_thread')
            or not _reviewer_ready(link, entries) or status(worker)['state'] != 'Idle'):
        return
    request_id = error.get('request', {}).get('request_id')
    subject = f'Review request {request_id}' if request_id else 'A review request'
    # A fixed reason, never the error text: the notice is pasted into the worker's composer, and an error such as
    # DraftUnverified says "press Enter", which the input-box reader takes for a picker hint and refuses (B895).
    text = f"{UNDELIVERED_HEAD}{subject} did not reach reviewer tab {link['reviewer']}: {UNDELIVERED_REASON} {UNDELIVERED_TAIL}"
    marker = request_id or 'unknown'
    if _send_worker(link, cap, snapshot, worker, text, 'Idle', send, clear, entries, delivery,
                    kind=UNDELIVERED_SOURCE, notice=('delivery_error', error), intent=('undelivered_notice_sent', marker),
                    guarded_send=request_send, ready_state=status):
        link['undelivered_notice_sent'] = marker


def _send_dialog_notice(link, cap, snapshot, entries, status, send, clear, delivery, request_send):
    """Tell the worker once that its reviewer waits on a dialog, so the request is not sent."""
    if link.get('reviewer_dialog_sent') or link.get('stalled'):
        return
    worker = entries.get(link['worker'])
    reviewer = entries.get(link['reviewer'])
    if (worker is None or reviewer is None or helper_tabs._thread(worker) != link.get('worker_thread')
            or not _reviewer_ready(link, entries) or status(reviewer)['state'] not in DIALOG_STATES):
        return
    text = f"{UNDELIVERED_HEAD}A review request did not reach reviewer tab {link['reviewer']}: {DIALOG_REASON} {UNDELIVERED_TAIL}"
    if _send_worker(link, cap, snapshot, worker, text, 'Idle', send, clear, entries, delivery,
                    kind=UNDELIVERED_SOURCE, notice=('reviewer_dialog', True), intent=('reviewer_dialog_sent', True),
                    guarded_send=request_send, ready_state=status):
        link['reviewer_dialog_sent'] = True


def _send_blocked_notice(link, cap, snapshot, entries, status, send, clear, delivery, request_send):
    """Tell the worker once that its request kept failing before Tether typed anything (B1688)."""
    since = link['reviewer_blocked']
    if link.get('reviewer_blocked_sent') or link.get('stalled') or time.time() - since < BLOCKED_AFTER:
        return
    worker = entries.get(link['worker'])
    if (worker is None or helper_tabs._thread(worker) != link.get('worker_thread')
            or not _reviewer_ready(link, entries)):
        return
    text = f"{UNDELIVERED_HEAD}A review request did not reach reviewer tab {link['reviewer']}: {BLOCKED_REASON} {UNDELIVERED_TAIL}"
    if _send_worker(link, cap, snapshot, worker, text, 'Idle', send, clear, entries, delivery,
                    kind=UNDELIVERED_SOURCE, notice=('reviewer_blocked', since), intent=('reviewer_blocked_sent', True),
                    guarded_send=request_send, ready_state=status):
        link['reviewer_blocked_sent'] = True


def _worker_told(link, field, value):
    """Whether this worker already got this notice (a NO_REQUEST_TAILS field), from any of its reviewer links."""
    with _lock:
        rows = _read()
    return any(row.get(f'{field}_sent') == value for row in (link, *_peer_links(rows, link)))


def _handle_unplaced(link, worker, scope, turn_reply, finished_at, attempt):
    """B978: the gate could not tell which commit the turn made. A reply that names the commit places it in the gate
    log, and the next tick reads it there. Otherwise this turn sends no request and the worker is told once. If it then
    names a commit that cannot be placed, it is told once what to do instead (B1895)."""
    found = _named_scope(link, worker, scope, turn_reply, finished_at)
    if found is not None and _is_git_dir(found.get('git_dir')):
        try:
            commit_gate.place_commit(helper_tabs._thread(worker), found)
            return link
        except OSError:
            pass  # tell the worker
    for key in SCOPE_RETRY_FIELDS:
        link.pop(key, None)
    link['seen_working'] = False
    link.pop('held_work', None)  # work from a hold is judged here too, so a later tick must not judge it again
    if finished_at is not None:
        link['follow_up_checked_at'] = finished_at  # an approval follow-up must not read this turn again
    if attempt is not None:
        if not _worker_told(link, 'unplaced', attempt):
            link['unplaced'] = attempt
        elif _named_commits(worker, turn_reply) and not _worker_told(link, 'unplaced_named', attempt):
            link['unplaced_named'] = attempt
    return link


def _turn_folder(link, worker):
    """The worker entry with the folder that the end of its next turn is judged in (B1281)."""
    if link.get('follow_up_folder'):
        return _review_entry(worker, link['follow_up_folder'], link.get('follow_up_git_dir'))
    approved = link.get('approved_state') or {}
    if link.get('approved_turn') and approved.get('folder'):
        return _review_entry(worker, approved['folder'], approved.get('git_dir'))
    return _review_entry(worker, None)


def _missed_turn(link, cap, worker, turn_source, turn_reads, key):
    """B1896: whether the transcript shows a finished turn that no poll saw Working. The caller then takes this poll as
    the one that saw it, so the next poll judges the turn by the normal rules. 'turn_at' is the finish of the last turn
    accounted for, or the first Idle poll after a Working one: the normal rules judge what finished before it. A link
    from before B1896 has none: its first read only sets it. An agent whose transcript has no finish times (Antigravity)
    is not covered. A readable turn goes to 'turn_reads', so this poll reads it once.
    A Tether wake that ends the transcript is not work, but the turn before it can be one that no poll saw (B1897). A
    poll can also see the wake Working before the transcript holds it, so such a turn counts after a Working poll too."""
    polled = link.get('turn_polled', False)
    version = _transcript_version(worker) if turn_source is not None else None
    known = link.get('turn_at')
    probe = known, version
    source = finished = None
    prior = ()
    if not (version is None or known is not None and version[3] <= known * 1e9
            or _last_turn_probe.get(_link_id(link)) == probe):
        if turn_reads.get(key) is None:
            read = turn_source(worker)
            turn_reads[key] = read if isinstance(read, tuple) else (read, None, None)
        source, _, finished, *prior = turn_reads[key]
        if not _is_time(finished) or known is not None and finished <= known:
            with _probe_lock:
                _last_turn_probe[_link_id(link)] = probe
            finished = None
    link.pop('turn_polled', None)
    if polled:
        link['turn_at'] = time.time()
    elif finished is not None:
        link['turn_at'] = finished
    if finished is None or known is None:
        return False
    started = None
    if source in injected_prompts.WAKE_KINDS:
        source, started, finished = prior[0][:3] if prior else (None, None, None)
        if (not _is_time(finished) or finished <= known
                or source in ('unknown', 'unknown-background', injected_prompts.UNKNOWN_RECEIPT)
                # '_step' judges a turn that ended inside a Working period it counted as work.
                or polled and link['seen_working']
                and finished >= link.get('working_since', link.get('created', float('inf')))):
            return False
    elif polled or link.get('initial_turn'):
        return False  # The first turn is already judged at an Idle poll, unless a wake hides it.
    feedback = cap.get('feedback_turn')
    if (feedback is not None and ['review-grant', feedback['sent_at']] in cap.get('review_prompts', ())
            and not (_is_time(started) and started >= feedback['sent_at'])):
        # A grant judges an idle worker's turn by its start: a turn from before the grant is not its work. '_step' does
        # that itself, unless a wake hides the turn: 'started' is set only then.
        return False
    # A wake can follow before the next poll. The turn's finish then still belongs to this Working period.
    link['working_since'] = min(link.get('working_since', finished), finished)
    return True


def _mark_before_turn(link, worker, status, turn_mark):
    """Read the folder once while the worker is idle, so that edits in the first seconds of a turn count (B1281)."""
    if (turn_mark is None or 'turn_mark' in link or link['seen_working'] or worker is None
            or 'delivery_error' in link or status(worker)['state'] != 'Idle'):
        return
    link['turn_mark'] = _call(turn_mark, _turn_folder(link, worker)) or ''  # '': unreadable, so not known


def _send_no_request_notice(field, link, cap, snapshot, entries, status, send, clear, delivery, request_send):
    """Tell the worker once why its done turn sent no review request: uncommitted changes ('uncommitted', B1281) or a
    commit that Tether could not place ('unplaced', B978), also not by the hash in its reply ('unplaced_named', B1895)."""
    value = link[field]
    if link.get('held') or _at_cap(cap) or cap.get('unreadable'):
        return
    worker = entries.get(link['worker'])
    if (worker is None or helper_tabs._thread(worker) != link.get('worker_thread')
            or not _reviewer_ready(link, entries)):
        return
    if _worker_told(link, field, value):
        link.pop(field)
        return
    text = f"{NO_REQUEST_HEAD}{link['reviewer']}{NO_REQUEST_TAILS[field]}"
    # No kind: the worker can commit in this turn, so it counts as work and its end can ask for the review.
    if _send_worker(link, cap, snapshot, worker, text, 'Idle', send, clear, entries, delivery,
                    notice=(field, value), intent=(f'{field}_sent', value),
                    guarded_send=request_send, ready_state=status):
        link.pop(field)
        link[f'{field}_sent'] = value


def _prompt_kind(marker):
    return marker if isinstance(marker, str) else marker[0]  # old stores have no send time


def _idle_source(link, cap, turn_read):
    source, started_at, finished_at = turn_read
    pending = cap.get('review_prompts', [])
    feedback = cap.get('feedback_turn')
    grant_marker = ['review-grant', feedback['sent_at']] if feedback else None
    if grant_marker not in pending:
        grant_marker = None
    observed = ('restart' in cap or link['seen_working'] or
                feedback and feedback['phase'] == 'working'
                and any([kind, feedback['sent_at']] in pending for kind in MARKED_FEEDBACK))
    fresh = finished_at is None or finished_at > cap.get('review_turn_at', float('-inf'))
    clipped = source in ('unknown', 'unknown-background')
    unbound = source == injected_prompts.UNKNOWN_RECEIPT
    user_after_stall = False
    # Use the prompt's time when visible. An earlier queued prompt can finish after a later send.
    turn_at = started_at if started_at is not None else finished_at
    # An unbound delivery id says nothing about which queued relay, if any, ran.
    if not unbound and fresh and (observed or finished_at is not None or not clipped):
        if source == 'user' and started_at is not None:
            # A later user prompt can finish between ticks, after the marked turn already ran.
            pending = [marker for marker in pending if isinstance(marker, str) or marker[1] >= started_at]
        for index, marker in enumerate(pending):
            if source != _prompt_kind(marker) and not (clipped and not link.get('worker_busy_send')):
                continue
            if (clipped and _prompt_kind(marker) == 'review-stall' and started_at is None
                    and not (feedback and feedback['phase'] == 'working'
                             and marker == ['review-stall', feedback['sent_at']])):
                continue
            if clipped and marker == grant_marker and feedback['phase'] != 'working':
                continue  # A new link can have seen_working set before it has observed a turn.
            if (not isinstance(marker, str) and
                    (turn_at is not None and turn_at < marker[1]
                     or finished_at is not None and finished_at < marker[1])):
                continue
            source = _prompt_kind(marker)
            pending = pending[:index] + pending[index + 1:]
            break
        if pending:
            cap['review_prompts'] = pending
        else:
            cap.pop('review_prompts', None)
    if feedback:
        sent_at = feedback['sent_at']
        after_send = ((turn_at is None or turn_at >= sent_at) and
                      (finished_at is None or finished_at >= sent_at))
        if grant_marker is not None:
            # A start time comes from a prompt with a reply. An old watcher may already have recorded its finish.
            if after_send and (source == 'review-grant' or _is_time(started_at)
                               or feedback['phase'] == 'working' and fresh):
                cap.pop('feedback_turn')
                pending = [marker for marker in pending if marker != grant_marker]
                if pending:
                    cap['review_prompts'] = pending
                else:
                    cap.pop('review_prompts', None)
                if source == 'user' and started_at is not None:
                    cap.setdefault('restart', _restart_state(cap))
                elif not unbound and source not in NON_WORK_REVIEW_SOURCES:
                    # Reuse the between-polls grant path for a link that never saw the worker Working.
                    source = 'review-grant'
        elif after_send and source in ('review-feedback', 'review-summary', *MARKED_FEEDBACK):
            cap.pop('feedback_turn')
        elif feedback['phase'] == 'queued':
            # An idle tick can be the end of the turn that was already running when we queued feedback.
            cap['feedback_turn'] = {**feedback, 'phase': 'pending'}
        elif (after_send and source == 'tether' and feedback['phase'] == 'pending'
              and (_is_time(started_at) or _is_time(finished_at))
              and not any(isinstance(marker, list) and marker[1] == sent_at for marker in pending)):
            # An ordinary Tether prompt, such as the notice about uncommitted changes, ran between two polls. Its turn
            # can hold work, so it takes the between-polls path of a grant (B1281).
            cap.pop('feedback_turn')
            source = 'review-grant'
        elif after_send and (feedback['phase'] == 'working' or source == 'user' and started_at is not None):
            cap.pop('feedback_turn')
            # Retire markers for feedback that no longer matches the latest turn.
            if not unbound and cap.get('review_prompts'):
                user_after_stall = (source == 'user' and started_at is None and ['review-stall', sent_at] in pending)
                cap['review_prompts'] = [marker for marker in cap['review_prompts']
                                         if not (isinstance(marker, list) and marker[0] in MARKED_FEEDBACK
                                                 and marker[1] == sent_at)]
                if not cap['review_prompts']:
                    cap.pop('review_prompts')
            if source == 'user' and (started_at is not None or user_after_stall):
                cap.setdefault('restart', _restart_state(cap))
            elif source == 'user' or clipped:
                source = 'review-feedback'
    if not pending and cap.get('paused') != UPGRADE_PAUSE:
        cap.pop('review_turn_at', None)
    elif pending and finished_at is not None and fresh:
        cap['review_turn_at'] = finished_at
    if cap.get('paused') == UPGRADE_PAUSE:
        # Only a new user prompt can release an upgrade pause. An old turn may still be running at migration.
        if source == 'unknown' or (source == 'user' and started_at is not None
                                   and started_at < cap.get('upgrade_at', float('-inf'))):
            return 'background', started_at, finished_at, clipped, False
    if source in ('unknown', 'unknown-background'):
        source = 'background' if source == 'unknown-background' else 'user'
    return source, started_at, finished_at, clipped, user_after_stall


def _restart_state(cap):
    return {'counts': cap.get('counts', {}), 'paused': bool(cap.get('paused') or cap.get('unreadable')),
            'at': time.time(), 'id': secrets.token_hex(6)}


PARENT_SUMMARY = (f'[Tether review] {MAX_ROUNDS} review rounds still found blocking problems. '
                  'Your parent tab decides the next step. Do not fix them in this turn.\n\nOpen findings:\n\n')
PARENT_SUMMARY_END = ('Reply with the open findings and what you tried. End with "Needs you: no" unless '
                      'a finding needs Mak (taste, new authority, or you disagree with the reviewer).')
PARENT_NOTICE = re.compile(r'^\[Tether review\] “[^\n]*” \((%[0-9]+)\) still has blocking review findings after '
                           rf'{MAX_ROUNDS} rounds\. Open findings: “')


def _parent_options(worker):
    cli = Path(__file__).resolve().with_name('agent_tab_cli.py')
    return (f'To allow 2 more rounds, send it the next step: python3 {cli} send --pane {worker} "<what to fix>". '
            f'To hand it to Mak: python3 {cli} escalate --pane {worker}.')


DISPUTE_RULE = ('Its findings are still open. To dispute them without a new commit, start your final reply with DISPUTED '
                'and give your reasons: Tether then asks the reviewer again. ')
DEFERRAL_END = 'Continue the work your instructions give. If nothing is left to do before that, stop and wait.'
FEEDBACK = (
    (re.compile(r'^\[Tether review\] Feedback from the reviewer tab \(%[0-9]+\):\n\n'),
     '\n\nFix what it raises, then stop and wait.'),
    (re.compile(r'^\[Tether review\] The reviewer tab \(%[0-9]+\) deferred this review:\n\n'), DEFERRAL_END),
    (re.compile(r'^\[Tether review\] Stopped after [0-9]+ review rounds: the reviewer tab \(%[0-9]+\) '
                r'still finds blocking problems\. Do not fix them in this turn\. Mak decides the next step\.'),
     'then end with "Needs you: yes".'),
    (re.compile(r'^\[Tether review\] Approved by the reviewer tab \(%[0-9]+\)'
                r'(?: for commit (?:[0-9a-f]{12}|[0-9a-f]{40}|[0-9a-f]{64})'
                r'(?: and its uncommitted changes)?)?:\n\n'),
     'the next step your instructions give for an approved review, then stop.'),
)
CORRECTION_HEAD = '[Tether review] Correction: the approval above is for commit '
CORRECTION_ACTION = 'Do not push, deploy or merge on that approval.'
CORRECTION_PAUSED = 'The review is paused: Mak decides.'
CORRECTION_REQUESTED = 'Tether asked the reviewer to review the current commit.'
CORRECTION_WAIT = 'Wait for the next review.'
STALL_HEAD = '[Tether review] Stalled review: Tether could not read the reply of reviewer '
STALL_RESENT = ' after one automatic resend'
STALL_ACTION = ('The review is not approved: do not push, deploy or merge on it. '
                'Mak has a "Review stalled" card to resend the request or forward the reviewer\'s latest reply. ')
STALL_TAIL = 'Tell Mak in one line that the review of this tab is stalled, then stop and wait.'
STALL_PROMPT = re.compile(rf'{re.escape(STALL_HEAD)}%[0-9]+ to review id (?P<request_id>[0-9a-f]{{8}})'
                          rf'(?:{re.escape(STALL_RESENT)})?\. {re.escape(STALL_ACTION + STALL_TAIL)}')
STALL_POINTER = '[Tether stalled review]'
STALL_POINTER_PATTERN = re.compile(
    rf'{re.escape(STALL_POINTER)} Review id: (?P<request_id>[0-9a-f]{{8}})\. Read the full text in .+')
UNDELIVERED_HEAD = '[Tether review] '
UNDELIVERED_REASON = 'Tether could not confirm that the reviewer tab got it.'
UNDELIVERED_TAIL = ('The review is not approved: do not push, deploy or merge on it. Tell Mak in one line that the '
                    'review request waits in the reviewer tab, then stop and wait. Do not type in the reviewer tab.')
# A reviewer that waits on a dialog or an approval cannot take a request. The worker hears it at once (B1214).
DIALOG_STATES = ('Approval', 'Input needed')
DIALOG_REASON = 'it waits on a dialog or an approval, so Tether cannot send the request.'
DIALOG_FIELDS = ('reviewer_dialog', 'reviewer_dialog_sent')
# A send that fails before the paste leaves no delivery error, so it was retried in silence for hours (B1688).
BLOCKED_AFTER = 60  # seconds
BLOCKED_REASON = ('each try failed for a minute, most likely because its input box holds unsent text. '
                  'Tether keeps trying.')
BLOCKED_FIELDS = ('reviewer_blocked', 'reviewer_blocked_sent')
UNDELIVERED_PROMPT = re.compile(
    rf'{re.escape(UNDELIVERED_HEAD)}(?:Review request [0-9a-f]{{8}}|A review request) did not reach reviewer tab '
    rf'%[0-9]+: [^\r\n]* {re.escape(UNDELIVERED_TAIL)}')
NO_REQUEST_HEAD = '[Tether review] No review request went to reviewer tab '
NO_REQUEST_TAILS = {
    # Another tab can have made the changes, so the text does not say whose they are (B1281).
    'uncommitted': (': the work folder had uncommitted changes when your turn ended. If they are your finished work, '
                    'commit them and end your turn. Tether then asks for the review. If they are not yours or not '
                    'finished, leave them as they are and say so in your reply. '
                    'Tether sends this once for each commit.'),
    'unplaced': (': Tether could not tell which commit your last git commit command made. If a commit is ready for '
                 'review, reply with its full 40-character hash and no other full hash. Its worktree must be clean and '
                 'still at that commit. Tether then asks for the review. If there is nothing to review, say so in your '
                 'reply. Tether can always tell when the command names the folder: git -C /full/path commit. '
                 'Tether sends this once for each such command.'),
    'unplaced_named': (': Tether could not use the commit hash in your reply. It looks only in the repository that it '
                       'expects for this review, for one full hash that is the current commit of one clean worktree. '
                       'If the commit is in another repository, a hash is not enough: a git commit command must name '
                       'the folder. If your commit is the latest one there and is not pushed, run: '
                       'git -C /full/path commit --amend --no-edit. If it is pushed, do not amend it: name the folder '
                       'in your next commit. Then end your turn, and Tether asks for the review. If there is nothing '
                       'to review, say so in your reply. Tether sends this once for each such command.'),
}
NO_REQUEST_PROMPT = re.compile(
    rf"{re.escape(NO_REQUEST_HEAD)}%[0-9]+(?:{'|'.join(map(re.escape, NO_REQUEST_TAILS.values()))})")
# Fixed texts only: never words from a screen or an error (B1539).
CLOSED_REASON = 'reviewer tab was closed'
IDLE_REASON = 'reviewer tab was idle'
LOST_REASONS = {
    'reviewer never started': 'it started no conversation within 5 minutes. It can wait on a startup screen, such as '
                              'folder trust. Do not answer that screen.',
    'reviewer conversation changed': 'its conversation changed.',
    'reviewer tab is gone': 'the tab is gone.',
    CLOSED_REASON: 'the tab was closed.',
    IDLE_REASON: 'Tether closed the tab because it was idle.',
}
GRANT_HEAD = '[Tether review] Mak allowed 2 more review rounds'
GRANT_ACTION = 'Fix the open findings from the last review, then stop and wait.'
GRANT_PROMPT = re.compile(
    rf'{re.escape(GRANT_HEAD)} \(limit [1-9][0-9]*\)\. {re.escape(GRANT_ACTION)}'
    r'(?: No reviewer tab is linked: start one with python3 [^\r\n]+/agent_tab_cli\.py start --reviews-me\.)?')

LOST_HEAD = re.compile(r'\[Tether review\] Reviewer tab %[0-9]+ no longer reviews this tab: ')
LOST_TAIL = re.compile(r'(?: Still linked: reviewer tab %[0-9]+(?:, %[0-9]+)*\.'
                       r'|and --cwd set to a folder that its agent already trusts, then end your turn\.)\Z')
LATE_HEAD = re.compile(r'\[Tether review\] Reviewer tab %[0-9]+ answered '
                       r'(?:after its review of this tab ended|while the review of this tab was paused)\.')
LATE_TAIL = ('This is not an approval to push, deploy or merge, whatever it says. '
             'Check each finding against your current work and fix what still applies.')

REVIEW_POINTERS = {
    # A lost reviewer, a late verdict or uncommitted changes: an ordinary Tether prompt, never the user's.
    'tether': '[Tether review notice]',
    'review-feedback': '[Tether review reply]',
    'review-summary': '[Tether review summary]',
    'review-correction': '[Tether review correction]',
    'review-notice': '[Tether review parent notice]',
    'review-grant': '[Tether review grant]',
    UNDELIVERED_SOURCE: '[Tether undelivered review request]',
}


def _lost_message(lost, others):
    text = (f'[Tether review] Reviewer tab {lost["reviewer"]} no longer reviews this tab: {LOST_REASONS[lost["reason"]]} '
            'Its review is not approved: do not push, deploy or merge on it. ')
    if others:
        return f'{text}Still linked: reviewer tab {", ".join(sorted(others))}.'
    cli = Path(__file__).resolve().with_name('agent_tab_cli.py')
    return (f'{text}If your work still needs a review, start another reviewer with python3 {cli} start --reviews-me '
            'and --cwd set to a folder that its agent already trusts, then end your turn.')


def _stall_message(text):
    text = text.rstrip()
    return STALL_PROMPT.fullmatch(text) or STALL_POINTER_PATTERN.fullmatch(text)


def _request_label(request_id):
    return f'{REQUEST_POINTER} Review id: {request_id}.'


def track_delivery(entry, text, *, folder_note, prepare_draft=None):
    """Keep the request ID and prompt source when the review text moves to a file."""
    request = REQUEST_PATTERN.match(text)
    if request:
        label = _request_label(request[1])
    elif stall := _stall_message(text):
        label = f"{STALL_POINTER} Review id: {stall['request_id']}."
    else:
        label = REVIEW_POINTERS.get(_relay_source(text), '[Tether review]')
    return tracked_tether_delivery(entry, folder_note + text, label, 'review', prepare_draft=prepare_draft)


def clear_unsent_request(entry, text):
    """Before the review request `text` goes to an Antigravity or Claude tab, remove an older request for the same worker
    that Tether left in the input box: a restart killed it before Enter (B1688), or Esc in Claude put it back (B1049).
    An ACP tab gets its prompts without an input box, so there is nothing to clear."""
    agent = entry.get('agent')
    if entry.get('agent_channel') == 'acp' or not (worker := REQUEST_WORKER.match(text)):
        return
    if agent == 'antigravity':
        cleared = clear_own_agy_draft(entry, lambda rows, width: _own_request_draft(
            rows, worker[1], lambda pointer, delivery_id: not delivery_id and agy_draft_is(rows, width, pointer)))
    elif agent == 'claude':
        # Claude gets a delivery line, and the receipt says that Tether sent this pointer in this conversation.
        cleared = clear_own_claude_draft(entry, lambda rows: _own_request_draft(
            rows, worker[1], lambda pointer, delivery_id: (
                delivery_id and getattr(rows, 'claude_wrap', False)
                and _pending_draft(rows, f'{pointer}\n\n[Tether id {delivery_id}]')
                and injected_prompts.sent(entry, pointer, delivery_id, 'review'))))
    else:
        return
    if cleared:
        print(f'Cleared an unsent Tether review request in {entry["id"]}', file=sys.stderr, flush=True)


def _own_request_draft(rows, worker, drawn):
    """True only when the box shows exactly the file pointer of a review request that Tether wrote for `worker`: the
    file is in Tether's own folder and holds the request with the id on the screen. `drawn(pointer, delivery_id)` says
    whether the agent draws the pointer as these rows."""
    shown = REQUEST_DRAFT.fullmatch(re.sub(r'\s', '', ''.join(rows)))
    if not shown:
        return False
    path = (paths.CACHE / 'prompt-files' / shown[2]).absolute()
    if not drawn(injected_prompts._pointer_line(str(path), _request_label(shown[1])), shown[3]):
        return False
    request = _relay_text(injected_prompts.prompt_file_text(shown[2]) or '')
    found, owner = REQUEST_PATTERN.match(request), REQUEST_WORKER.match(request)
    return bool(found and owner and found[1] == shown[1] and owner[1] == worker)


def prompt_source(entry, record, text):
    """Classify a native prompt for callers that decide who started a turn."""
    receipt = injected_prompts.bound_receipt(entry, record)
    if receipt is not None:
        kind = receipt['metadata']['prompt']
        if kind in injected_prompts.WAKE_KINDS:
            return kind
        return (_relay_source(text) if kind == 'review' else None) or 'tether'
    if watches.antigravity_prompt(entry, text):
        return watches.KIND
    if injected_prompts.has_delivery_id(text):
        return injected_prompts.UNKNOWN_RECEIPT
    if injected_prompts.keeps_receipts(entry) and not injected_prompts.is_legacy(
            record.get('timestamp'), injected_prompts.cutover_ms()):
        return None
    return _relay_source(text)


def _relay_text(text):
    return injected_prompts.strip_delivery_id(shell_log.strip_folder_note(continuations.unwrap(text)))


def _relay_source(text):
    text = _relay_text(text)
    for source, label in REVIEW_POINTERS.items():
        if text.startswith(f'{label} Read the full text in '):
            return source
    if text.startswith(PARENT_SUMMARY) and text.rstrip().endswith(PARENT_SUMMARY_END):
        return 'review-summary'
    if GRANT_PROMPT.fullmatch(text.rstrip()):
        return 'review-grant'
    notice = PARENT_NOTICE.match(text)
    if notice and text.rstrip().endswith(_parent_options(notice[1])):
        return 'review-notice'
    if (LOST_HEAD.match(text) and LOST_TAIL.search(text.rstrip())
            or LATE_HEAD.match(text) and text.rstrip().endswith(LATE_TAIL)
            or NO_REQUEST_PROMPT.fullmatch(text.rstrip())):
        return 'tether'
    if _stall_message(text):
        return 'review-stall'
    if UNDELIVERED_PROMPT.fullmatch(text.rstrip()):
        return UNDELIVERED_SOURCE
    if text.startswith(CORRECTION_HEAD) and any(text.rstrip().endswith(f'{CORRECTION_ACTION} {end}')
            for end in (CORRECTION_PAUSED, CORRECTION_REQUESTED, CORRECTION_WAIT)):
        return 'review-correction'
    if any(head.match(text) and text.rstrip().endswith(tail) for head, tail in FEEDBACK):
        return 'review-feedback'
    return None


def _parent_entry(stage, entries):
    entry = entries.get(stage['pane'])
    if entry is not None and entry.get('agent') in ('claude', 'codex', 'antigravity'):
        thread = helper_tabs._thread(entry)
        if thread is not None and stage['thread'] in (None, thread):
            return entry
    return None


def _findings_preview(findings):
    preview = findings.strip().replace('\n', ' ')
    return preview[:300] + ('…' if len(preview) > 300 else '')


def _parent_stage(worker, entries, reply, parent):
    owner = _call(parent, worker)
    if owner is None:
        return None
    pane, thread = owner
    entry = entries.get(pane)
    if entry is not None and entry.get('agent') != 'shell':
        live_thread = helper_tabs._thread(entry)
        if entry.get('agent') not in ('claude', 'codex', 'antigravity') or (
                live_thread is not None and thread not in (None, live_thread)):
            return None
        thread = live_thread or thread
    return dict(pane=pane, thread=thread, notice=_findings_preview(reply), sent=False)


def _send_parent_notice(cap, entries, status, send, clear):
    stage = cap.get('parent_stage')
    if stage is None or stage['sent'] or stage.get('delivery_error'):
        return
    entry = _parent_entry(stage, entries)
    if entry is None:
        return
    key = _cap_key(cap)
    worker = key[0]
    text = (f'[Tether review] “{cap["name"]}” ({worker}) still has blocking review findings after {MAX_ROUNDS} rounds. '
            f'Open findings: “{stage["notice"]}”\n\n{_parent_options(worker)}')
    state = status(entry)['state']
    if not _can_send(entry, state, clear):
        return
    delivery = stage
    with _lock:
        rows = _read()
        current = _cap_for(rows, key)
        if (current is None or _decision(current) != _decision(cap) or key in _feedback_in_flight
                or _binding_pending(rows, key, entries)):
            return
        _feedback_in_flight[key] = delivery
    try:
        sent_at = time.time()
        error = None
        try:
            sent = _send_message(entry, text, state, send, clear)
        except (DraftUnverified, DeliveryUncertain) as exc:
            error = str(exc)
            sent = False
        with _lock:
            rows = _read()
            current = _cap_for(rows, key)
            pending = current is not None and current.get('parent_stage') == stage
            if pending:
                if sent:
                    current['parent_stage']['sent'] = True
                elif error is not None:
                    current['parent_stage']['delivery_error'] = error
                else:
                    current['parent_stage']['failed'] = stage.get('failed', 0) + 1
            if sent:
                parent = _cap_for(rows, (entry['id'], helper_tabs._thread(entry))) or _cap_for(rows, (entry['id'], None))
                if parent is not None and not _saved(parent):
                    parent['review_prompts'] = [*parent.get('review_prompts', ()), ['review-notice', sent_at]]
            _release(key, delivery, writing=True)
            _write(rows)
        if pending and error is not None:
            return entry['id'], error
    finally:
        with _lock:
            _release(key, delivery)


def _send_grant(cap, entries, status, send, clear):
    if not cap.get('grant_pending') or cap.get('grant_delivery_error'):
        return
    key = _cap_key(cap)
    worker = entries.get(key[0])
    if worker is None or helper_tabs._thread(worker) != key[1]:
        return
    state = status(worker)['state']
    if state != 'Idle' or not _can_send(worker, state, clear):
        return
    delivery = object()
    with _lock:
        rows = _read()
        current = _cap_for(rows, key)
        if (current is None or _decision(current) != _decision(cap) or key in _feedback_in_flight
                or _binding_pending(rows, key, entries)):
            return
        linked = any(_is_link(row) and _cap_key(row) == key for row in rows)
        _feedback_in_flight[key] = delivery
    try:
        text = f'{GRANT_HEAD} (limit {cap["limit"]}). {GRANT_ACTION}'
        if not linked:
            cli = Path(__file__).resolve().with_name('agent_tab_cli.py')
            text += f' No reviewer tab is linked: start one with python3 {cli} start --reviews-me.'
        sent_at = time.time()
        error = None
        try:
            sent = _send_message(worker, text, state, send, clear)
        except (DraftUnverified, DeliveryUncertain) as exc:
            error = str(exc)
            sent = False
        if not sent and error is None:
            return
        with _lock:
            rows = _read()
            current = _cap_for(rows, key)
            if current is not None:
                if sent:
                    current.pop('grant_pending', None)
                    current['review_prompts'] = [*current.get('review_prompts', ()), ['review-grant', sent_at]]
                    current['feedback_turn'] = {'sent_at': sent_at, 'phase': 'pending'}
                else:
                    current['grant_delivery_error'] = error
                _release(key, delivery, writing=True)
                _write(rows)
        if current is not None and error is not None:
            return worker['id'], error
    finally:
        with _lock:
            _release(key, delivery)


def _quiet_lost_due(lost, worker, turn_source, turn_reply, last_reply, scope):
    """Whether the worker's finished turn would have asked the closed reviewer for a review: the rules of _step for a
    done turn (B1267). None when the turn cannot be read yet. A commit that Git cannot confirm counts as work."""
    read = 'user' if turn_source is None else _call(turn_source, worker)
    if read is None:
        return None
    source, _, finished_at, *prior = read if isinstance(read, tuple) else (read, None, None)
    if source in injected_prompts.WAKE_KINDS:
        # A wake alone is not new work. The turn before it can be, but its reply is not the latest one.
        source, _, finished_at = prior[0][:3] if prior else (None, None, None)
        if not _is_time(finished_at) or source in ('unknown', 'unknown-background'):
            return False
        turn_reply = None
    if source == injected_prompts.UNKNOWN_RECEIPT or source in NON_WORK_REVIEW_SOURCES:
        return False
    if _is_time(finished_at) and finished_at <= lost['at'] or _turn_ended_on_limit(worker):
        return False
    done = _done_report(worker, turn_reply, last_reply)
    if done is None:
        done = True if _is_time(finished_at) else None
    if not done:
        return done
    target = _call(scope, worker)
    return _done_scope(lost, target if isinstance(target, dict) and isinstance(target.get('commit'), str) else None)


def _step_quiet_lost(cap, entries, status, turn_source, turn_reply, last_reply, scope):
    """B1567: Tether closed an idle reviewer while its worker was idle. Hold the notice until a later turn of the worker
    leaves work that needs a review. Then _send_lost sends it."""
    lost = cap.get('reviewer_lost')
    if not lost or not lost.get('quiet'):
        return
    key = _cap_key(cap)
    worker = entries.get(key[0])
    if worker is None or helper_tabs._thread(worker) != key[1]:
        return
    # The transcript shows a turn that was too short for this poll to see, or that ran during a restart.
    version = _transcript_version(worker)
    probe = lost['at'], version
    if (version is None or version[3] <= lost['at'] * 1e9 or _last_quiet_probe.get(key) == probe
            or status(worker)['state'] != 'Idle'):
        return
    due = _quiet_lost_due(lost, worker, turn_source, turn_reply, last_reply, scope)
    if due is None:
        return
    if due and (status(worker)['state'] != 'Idle' or _transcript_version(worker) != version):
        return  # a turn started during the check: judge it when it ends
    _last_quiet_probe[key] = probe
    if not due:
        return
    with _lock:
        rows = _read()
        current = _cap_for(rows, key)
        if current is not None and current.get('reviewer_lost') == lost:
            current['reviewer_lost'].pop('quiet')
            cap['reviewer_lost'] = dict(current['reviewer_lost'])
            _write(rows)


def _send_lost(cap, entries, status, send, clear):
    """B1539: tell the worker that its reviewer cannot answer. Its turn counts as an ordinary Tether prompt, so a
    reviewer that the worker starts in it gets the request when it ends."""
    lost = cap.get('reviewer_lost')
    # The wait lets an Undo, a new link or the close of a whole stack settle first.
    if not lost or lost.get('quiet') or 0 <= time.time() - lost['at'] < GRACE:
        return
    key = _cap_key(cap)
    worker = entries.get(key[0])
    if worker is None or helper_tabs._thread(worker) != key[1]:
        return
    state = status(worker)['state']
    if state != 'Idle' or not _can_send(worker, state, clear):
        return
    delivery = object()
    with _lock:
        rows = _read()
        current = _cap_for(rows, key)
        if (current is None or current.get('reviewer_lost') != lost or key in _feedback_in_flight
                or _binding_pending(rows, key, entries)):
            return
        if _at_cap(current):  # A new reviewer would be refused. Mak already has the card for this pause.
            current.pop('reviewer_lost')
            _write(rows)
            return
        others = [row['reviewer'] for row in rows if _is_link(row) and _cap_key(row) == key]
        _feedback_in_flight[key] = delivery
    try:
        error = None
        try:
            if not _send_message(worker, _lost_message(lost, others), state, send, clear):
                return
        except (DraftUnverified, DeliveryUncertain) as exc:
            error = str(exc)
        with _lock:
            rows = _read()
            current = _cap_for(rows, key)
            if current is not None and current.get('reviewer_lost') == lost:
                current.pop('reviewer_lost')
                _release(key, delivery, writing=True)
                _write(rows)
        if error is not None:
            return worker['id'], error
    finally:
        with _lock:
            _release(key, delivery)


def _late_message(late):
    covers = f' It reviewed commit {late["commit"]}.' if 'commit' in late else ''
    when = 'while the review of this tab was paused' if late.get('paused') else 'after its review of this tab ended'
    return (f'[Tether review] Reviewer tab {late["reviewer"]} answered {when}.{covers} '
            f'Its answer:\n\n{late["reply"]}\n\n{LATE_TAIL}')


def _late_alert(cap, late, reason):
    covers = f' of commit {late["commit"][:12]}' if 'commit' in late else ''
    where = f' or in {late["source"]}' if late['source'] else ''
    when = 'while the review was paused' if late.get('paused') else 'after the review had ended'
    return ('Late review verdict',
            f'“{cap["name"]}”: reviewer tab {late["reviewer"]} finished its review{covers} {when}. '
            f'{reason} Read it in tab {late["reviewer"]}{where}.')


def _set_late(key, late, updated=None, delivery=None):
    """Replace or drop one stored late review, and end the delivery that did it."""
    with _lock:
        rows = _read()
        cap = _cap_for(rows, key)
        if cap is None or late not in cap.get('late_reviews', ()):
            return False
        kept = [updated if item == late else item for item in cap['late_reviews']]
        cap['late_reviews'] = [item for item in kept if item is not None]
        if not cap['late_reviews']:
            cap.pop('late_reviews')
        if delivery is not None:
            _release(key, delivery, writing=True)
        _write(rows)
        return True


def _step_late(cap, entries, status, send, clear, review_reply, notify):
    """B885, B1837: read the verdict of a review that ended or paused, then give it to its worker, or to Mak if that fails.
    It changes no approval, count or link, so the push gate stays as it is."""
    for late in cap.get('late_reviews', ()):
        if 'reply' not in late:
            late = _read_late(_cap_key(cap), late, entries, status, review_reply)
        if late is not None:
            _send_late(cap, late, entries, status, send, clear, notify)


def _read_late(key, late, entries, status, review_reply):
    """Store the verdict at once: Tether closes an idle reviewer that has no link."""
    reviewer, reply = entries.get(late['reviewer']), None
    if (review_reply is not None and reviewer is not None
            and late.get('reviewer_thread') in (None, helper_tabs._thread(reviewer))
            and status(reviewer)['state'] == 'Idle'):
        reply = review_reply(reviewer, late['request'])
    if isinstance(reply, str) and reply.strip():
        if late.get('paused') and DEFERRED.match(reply.strip()):
            _set_late(key, late)  # a deferral has no findings, and the link stays
            return None
        answered = {**late, 'reply': _bounded_reply(reply.strip(), reviewer), 'replied_at': time.time(),
                    'source': _reply_source(reviewer)}
        return answered if _set_late(key, late, answered) else None
    if reply is REPLY_INTERRUPTED or time.time() - late['at'] > SAVED_CAP_TTL:
        _set_late(key, late)  # there is no verdict to report
    return None


def _send_late(cap, late, entries, status, send, clear, notify):
    key = _cap_key(cap)
    worker = entries.get(key[0])
    waited = time.time() - late['replied_at']
    reason = None
    if 'error' in late:  # the tab can already hold it, so never send it again
        reason = f'Tether could not confirm its delivery to the tab. {late["error"]}'
    elif worker is None or helper_tabs._thread(worker) != key[1]:
        reason = 'The conversation that it reviewed is no longer open.'
    elif _at_cap(cap):
        reason = 'The review of that tab is paused, so the tab did not get it.'
    if reason is not None or waited > SAVED_CAP_TTL:
        if ('error' in late or waited > LATE_LOST) and notify(key[0], _late_alert(
                cap, late, reason or 'Tether could not deliver it to the tab.')):
            _set_late(key, late)
        return
    state = status(worker)['state']
    if state != 'Idle' or not _can_send(worker, state, clear):
        return
    delivery = object()
    with _lock:
        rows = _read()
        current = _cap_for(rows, key)
        if (current is None or late not in current.get('late_reviews', ()) or key in _feedback_in_flight
                or _at_cap(current) or _binding_pending(rows, key, entries)):
            return
        _feedback_in_flight[key] = delivery
    try:
        unsure = None
        try:
            if not _send_message(worker, _late_message(late), state, send, clear):
                return
        except (DraftUnverified, DeliveryUncertain) as exc:
            unsure = {**late, 'error': str(exc)}  # the next tick alerts Mak
        _set_late(key, late, unsure, delivery)
    finally:
        with _lock:
            _release(key, delivery)


def _step_parent(cap, entries, status, send, clear):
    """Advance or escalate a parent decision even after the last reviewer stops."""
    key = _cap_key(cap)
    worker = entries.get(key[0])
    if worker is not None and key[1] is not None and helper_tabs._thread(worker) != key[1]:
        return None
    stage = cap.get('parent_stage')
    if stage is not None and stage.get('delivery_error'):
        return None
    if stage is None and 'escalate' not in cap:
        return None
    updated = dict(cap)
    if stage is not None:
        entry = _parent_entry(stage, entries)
        if entry is None:
            updated['parent_missing'] = updated.get('parent_missing', 0) + 1
        else:
            updated.pop('parent_missing', None)
            if stage['thread'] is None:
                updated['parent_stage'] = {**stage, 'thread': entry['thread']}
    preview = updated.pop('escalate', None)
    if stage is not None and (updated.get('parent_missing', 0) >= LOSS_TICKS or stage.get('failed', 0) >= LOSS_TICKS):
        preview = stage['notice']
    if preview is not None:
        updated.pop('parent_stage', None)
        updated.pop('parent_missing', None)
    if updated != cap:
        with _lock:
            rows = _read()
            stored = _cap_for(rows, key)
            if (stored is None or _decision(stored) != _decision(cap) or key in _feedback_in_flight
                    or _binding_pending(rows, key, entries)):
                return None
            updated = _merge(cap, updated, stored)
            rows[rows.index(stored)] = updated
            _write(rows)
    if preview is not None:
        return key[0], _cap_alert(updated, preview)
    failed = _send_parent_notice(updated, entries, status, send, clear)
    if failed is not None:
        pane, error = failed
        return pane, _delivery_alert(updated, pane, error)


def _turn_ended_on_limit(worker):
    """Detect a terminal Claude limit or login error from the bounded transcript tail."""
    path = worker.get('transcript')
    if worker.get('agent') != 'claude' or not isinstance(path, str) or not path:
        return False
    try:
        with open(path, 'rb') as stream:
            end = stream.seek(0, os.SEEK_END)
            start = max(0, end - TRANSCRIPT_TAIL_BYTES)
            stream.seek(start)
            data = stream.read(end - start)
        if start:
            data = data.partition(b'\n')[2]  # The first line can start inside a record.
        last_assistant = {}
        for line in data.splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            if not isinstance(record, dict):
                return False
            if record.get('isSidechain') or record.get('isMeta'):
                continue
            if record.get('type') == 'assistant':
                last_assistant = record
            elif agents.person_prompt(record) or (
                    record.get('type') == 'user' and isinstance(record.get('scheduledTaskId'), str)):
                last_assistant = {}
        return (last_assistant.get('isApiErrorMessage') is True
                and last_assistant.get('error') in ('rate_limit', 'authentication_failed'))
    except (OSError, ValueError, AttributeError, TypeError, RecursionError):
        return False


def _step(link, cap, snapshot, entries, status, send, last_reply, awaiting, clear, delivery,
          work_mark, review_reply, turn_source, turn_reads, sources, level, parent, reply_effect,
          scope=None, commit=None, fresh=None, folder=None, request_send=None, worker_reply=None, turn_reply=None,
          *, recovery_status, wake_open, input_empty=None, peer_named_retry=False, turn_mark=None):
    key = _cap_key(link)
    worker = entries.get(link['worker'])
    reviewer = entries.get(link['reviewer'])
    if link['reviewer_thread'] is None:
        thread = reviewer.get('thread') if reviewer is not None else None
        if isinstance(thread, str) and UUID.fullmatch(thread):
            link['reviewer_thread'] = thread
            _adopt_counts(cap, link)
        else:
            if time.time() - link.get('created', 0) <= START_WAIT:
                return link
            link['lost_reason'] = 'reviewer never started'
            _note_lost(cap, link, link['lost_reason'])
            return None
    elif reviewer is not None and reviewer.get('thread') != link['reviewer_thread']:
        return _lost(link, 'reviewer conversation changed', cap)
    if worker is None or reviewer is None:
        if time.time() - link.get('created', 0) < GRACE:
            return link
        if worker is None:
            return _lost(link, 'worker tab is gone')
        return _lost(link, 'reviewer tab is gone', cap)
    thread = helper_tabs._thread(worker)
    if thread is not None and thread != link.get('worker_thread'):
        return _lost(link, 'worker conversation changed')
    link.pop('lost_ticks', None)
    link.pop('lost_reason', None)
    if error := link.get('delivery_error'):
        request = error.get('request')
        if error['pane'] == reviewer['id'] and request and review_reply is not None:
            reply = review_reply(reviewer, request['request_id'])
            if ((reply is REPLY_INTERRUPTED or isinstance(reply, str) and reply.strip())
                    and recovery_status(reviewer).get('state') == 'Idle'):
                _record_request(link, request)
                for field in ('delivery_error', *UNDELIVERED_FIELDS):
                    link.pop(field, None)
                # Save the request before the next step uses the normal guarded reply path.
        elif (error['pane'] == reviewer['id'] and 'request' not in error
              and recovery_status(reviewer).get('state') == 'Idle' and _call(input_empty, reviewer) is True):
            # B1179: Legacy or malformed errors have no request to match to a reply. An Idle reviewer with an
            # empty box means the old draft is gone. The normal send path still checks for a draft on the next tick.
            for field in ('delivery_error', *UNDELIVERED_FIELDS):
                link.pop(field, None)
        return link
    state = status(worker)['state']
    work_running = state == 'Working' and not wake_open(worker)
    if work_running:
        link['turn_polled'] = True  # not for a wake: it can hide a turn that no poll saw (B1897)
    turn_error = None
    if state == 'Idle':
        try:
            if _missed_turn(link, cap, worker, turn_source, turn_reads, key):
                state, work_running = 'Working', True
        except injected_prompts.ReceiptsUnreadable as error:
            turn_error = error  # stops this step only if a rule below needs the turn
    if state == 'Working':
        if link.pop('uncommitted', None):
            link['turn_mark'] = ''  # not told yet, so the end of this turn tells, also when it changes nothing
        for field in ('unplaced', 'unplaced_named'):
            link.pop(field, None)  # the end of this turn reads the gate log again
    on_hold = link.get('held', False)
    resumed_work = not on_hold and link.get('held_work', False)
    deferred = link.get('deferred')
    can_probe = state == 'Idle' and deferred is not None and not link.get('awaiting')
    recovery = cap.get('scope_recovery')
    pending_recovery = recovery is not None and link.get('scope_recovery_sent') != recovery['token']
    queued_resend = link.get('resend_from')
    if pending_recovery and work_running:
        _drop_scope_recovery(cap)
        link['seen_working'] = False  # The flag belongs to the completion the recovery was retrying.
        pending_recovery = False
    if key in turn_reads and turn_reads[key] is None and not (can_probe or pending_recovery or queued_resend):
        raise injected_prompts.ReceiptsUnreadable('Review turn source unavailable this tick')
    turn = key, cap.get('cap_reset')
    # A marker left by another turn must not block work.
    notice_turn = ((feedback := cap.get('feedback_turn')) is not None
                   and any([kind, feedback['sent_at']] in cap.get('review_prompts', ())
                           for kind in ('review-correction', 'review-stall', UNDELIVERED_SOURCE)))
    # Older watchers could queue a stall notice during the worker's previous turn.
    queued_stall_notice = (notice_turn and feedback['phase'] == 'queued'
                           and ['review-stall', feedback['sent_at']] in cap['review_prompts'])
    source = started_at = finished_at = None
    clipped = user_after_stall = False
    upgrade_paused = cap.get('paused') == UPGRADE_PAUSE
    between_ticks = state == 'Idle' and upgrade_paused and 'restart' not in cap
    read_turn = state == 'Idle' and (
        pending_recovery or queued_resend or between_ticks or 'restart' in cap or link['seen_working']
        or link.get('initial_turn')
        or resumed_work and cap.get('unreadable')
        or link.get('approved_turn') or cap.get('review_prompts') or cap.get('feedback_turn') or turn in sources)
    if read_turn and key not in turn_reads:
        turn_reads[key] = None
        try:
            if turn_error is not None:
                raise turn_error
            read = turn_source(worker) if turn_source is not None else (None if between_ticks else 'user')
        except injected_prompts.ReceiptsUnreadable:
            # A state probe can still run. Leave the cap's turn markers for the next readable tick.
            if not (can_probe or pending_recovery or queued_resend):
                raise
        else:
            turn_reads[key] = read if isinstance(read, tuple) else (read, None, None)
    turn_unavailable = key in turn_reads and turn_reads[key] is None
    turn_read = turn_reads.get(key)
    if turn_read and turn_read[0] in injected_prompts.WAKE_KINDS:
        prior = turn_read[3] if len(turn_read) > 3 else None
        turn_read = turn_read[:3]
        if prior and link['seen_working']:
            # Working is provisional until the transcript identifies the turn. A wake alone must not
            # revive old work, but a completion inside this Working period still belongs to the review.
            since = link.get('working_since', link.get('created', float('inf')))
            if (_is_time(prior[2]) and prior[2] >= since
                    and prior[0] not in ('unknown', 'unknown-background', injected_prompts.UNKNOWN_RECEIPT)):
                turn_read = prior
                turn_reply = None  # The latest reply belongs to the wake, so it cannot name the earlier scope.
    if pending_recovery and state == 'Idle' and (not turn_read or turn_read[0] not in injected_prompts.WAKE_KINDS):
        candidate, started, finished = turn_read or (None, None, None)
        if any(_is_time(stamp) and stamp > recovery['turn'] for stamp in (started, finished)):
            _drop_scope_recovery(cap)
            link['seen_working'] = True
        elif not _is_time(finished) or finished != recovery['turn']:
            if not _scope_recovery_expired(cap):
                return link
            _drop_scope_recovery(cap)
            link['seen_working'] = True
            if turn_unavailable or candidate == injected_prompts.UNKNOWN_RECEIPT:
                _pause_unreadable_scope(link, cap)
                return link
    if state == 'Idle' and read_turn and not turn_unavailable:
        if upgrade_paused or 'restart' in cap:
            # An agent send stamps the cap before/after delivery. Re-read so a mid-tick stamp blocks a cap reset.
            with _lock:
                stored = _cap_for(_read(), key)
            if stored is not None:
                for field in PARENT_FIELDS:
                    _keep_latest_time(cap, field, (cap, stored))
                if stored.get('agent_prompts'):
                    existing = cap.get('agent_prompts') or []
                    added = [s for s in stored['agent_prompts'] if s not in existing]
                    if added:
                        _sync_agent_prompts(cap, [*existing, *added])
        if upgrade_paused:
            candidate, started, finished = turn_read
            judged = snapshot.get('review_turn_at', float('-inf'))
            fresh_completion = _is_time(finished) and finished > max(judged, cap.get('upgrade_at', float('-inf')))
        if between_ticks:
            # This probe must leave the queued turn markers alone.
            if fresh_completion and _renew_parent_window(cap, started, finished):
                cap['review_turn_at'] = finished
            elif (candidate == 'user' and _is_time(started) and _is_time(finished)
                  and started >= cap.get('upgrade_at', float('inf'))
                  and finished > judged and not _parent_sent(cap, started)):
                source, started_at, finished_at = candidate, started, finished
                cap['restart'] = _restart_state(cap)
        elif turn_read[0] in injected_prompts.WAKE_KINDS:
            source, started_at, finished_at = turn_read
        else:
            if turn not in sources:
                sources[turn] = _idle_source(link, cap, turn_read)
            source, started_at, finished_at, clipped, user_after_stall = sources[turn]
            if user_after_stall:
                # The notice masked Working before the transcript identified the user turn.
                link['seen_working'] = True
    summary = source == 'review-summary'
    stall_turn = source == 'review-stall'
    # The worker's reply to a dialog notice is not new work, but the work it finished before still waits (B1214).
    dialog_turn = source == UNDELIVERED_SOURCE and bool(link.get('reviewer_dialog_sent')
                                                        or link.get('reviewer_blocked_sent'))
    if (queued_resend and source in ('user', 'tether', 'review-feedback') and not clipped
            and started_at is not None and finished_at is not None
            and finished_at >= started_at >= link.get('resend_at', float('inf'))):
        link['seen_working'] = True
    if state == 'Idle' and 'restart' in cap and not turn_unavailable:
        start = cap.pop('restart')
        start = start if isinstance(start, dict) else {}
        newer_agent = False
        if upgrade_paused:
            if start.get('agent') and not fresh_completion:
                # A parent turn was seen Working, but this read does not show its completion. Keep the evidence
                # until a completion after the pause is read.
                cap['restart'] = start
                by_agent = True
                finished_at = None
            elif fresh_completion and _renew_parent_window(cap, started_at, finished_at,
                                                          legacy_agent=start.get('agent', False)):
                by_agent = True
            elif _is_time(finished_at) and finished_at <= judged:
                by_agent = True  # A transcript can return a turn that was judged before.
            elif _is_time(started_at):
                # The latest turn may not be the one seen Working. Judge it by its own start.
                by_agent = _parent_sent(cap, started_at)
            else:
                by_agent = start.get('agent') or _parent_sent(cap)
            if by_agent and _is_time(finished_at):
                # Older watchers could consume the prompt marker before the agent turn ended.
                cap['review_turn_at'] = max(finished_at, cap.get('review_turn_at', float('-inf')))
        else:
            if _is_time(started_at):
                # Decide by pending agent stamps <= started_at; consume only those and keep later stamps for queued
                # turns. Never use parent_send_at here because it holds only the latest send (B1405 r2 B1).
                pending = _pending_agent_prompts(cap, at=started_at)
                matched = [s for s in pending if s['at'] <= started_at]
                later = [s for s in pending if s['at'] > started_at]
                by_agent = bool(matched) or (start.get('agent', False) and not _is_time(start.get('agent_at')))
            else:
                pending = _pending_agent_prompts(cap)
                matched = [s for s in pending if not _stamp_newer_than_restart(s, start)]
                later = [s for s in pending if _stamp_newer_than_restart(s, start)]
                by_agent = start.get('agent', False) or bool(matched)
            finished_id = start.get('id')
            if finished_id is not None and later:
                later = [{k: v for k, v in s.items() if not (k == 'after' and v == finished_id)} for s in later]
            newer_agent = bool(later)
            if not (source in NON_WORK_REVIEW_SOURCES or source == 'background' and cap.get('review_prompts')):
                _sync_agent_prompts(cap, later)
        # A clipped turn can request a review, but it cannot authorize a cap reset.
        if not by_agent and source == 'user' and not clipped:
            user_started = started_at if turn_read[0] == 'user' and _is_time(started_at) else None
            replayed = user_started is not None and user_started <= cap.get('auto_started', float('-inf'))
            _reset_cap(cap, start, replayed=replayed, keep_agent_prompt=not upgrade_paused and newer_agent)
            if user_after_stall:
                # Other reviewers of this worker must see the same turn after the shared cap resets.
                sources[key, cap['cap_reset']] = sources[turn]
            if not replayed and worker_reply is not None and user_started is not None:
                cap['auto_started'] = user_started
                created = link.get('created')
                if (not cap['counts'] and _is_time(created) and user_started > created and _is_time(finished_at)
                        and key[1] is not None and _call(helper_tabs.verified_thread, worker) == key[1]):
                    cap['auto_rounds'] = 0
    wake_turn = source in injected_prompts.WAKE_KINDS
    probe_only = turn_unavailable or wake_turn
    if (state == 'Idle' and not turn_unavailable and not wake_turn and link.pop('worker_busy_send', False)
            and not (summary or stall_turn or queued_stall_notice)):
        if any(_prompt_kind(marker) == 'review-summary' for marker in cap.get('review_prompts', ())):
            link['seen_working'] = False
        if not link.get('approved_turn') or finished_at is None:
            if not (can_probe or resumed_work):
                return link
            probe_only = True  # The queued notice says nothing about changes to the work.
        else:
            link['seen_working'] = False  # a queued approval needs transcript evidence for this completion
    if source in NON_WORK_REVIEW_SOURCES:
        if not (stall_turn or dialog_turn):
            link['seen_working'] = False
        if summary and 'limit' in cap and 'agent_prompt' in cap and not _agent_prompt_fresh(cap):
            now = time.time()
            stamps = cap.get('agent_prompts')
            if isinstance(stamps, list) and stamps:
                _sync_agent_prompts(cap, [dict(s, ttl=now) for s in stamps])
            else:
                cap['agent_prompt'] = now
    if work_running:
        link.setdefault('working_since', time.time())
        feedback = cap.get('feedback_turn')
        if feedback is not None:
            if feedback['phase'] == 'pending':
                cap['feedback_turn'] = {**feedback, 'phase': 'working'}
        elif (not link['seen_working'] or on_hold or upgrade_paused) and link['worker'] not in awaiting:
            # While held, seen_working can still be latched from a previous turn.
            cap.setdefault('restart', _restart_state(cap))
        if on_hold and link['worker'] not in awaiting and not notice_turn:
            link['seen_working'] = True  # Keep a work turn even while its earlier review is in flight.
    if work_running and isinstance(cap.get('restart'), dict) and not cap['restart'].get('agent'):
        eligible = [s for s in _pending_agent_prompts(cap) if not _stamp_newer_than_restart(s, cap['restart'])]
        if eligible:
            cap['restart'] = {**cap['restart'], 'agent': True, 'agent_at': eligible[0]['at']}
    if cap.get('paused') == UPGRADE_PAUSE:
        # Keep watching for a new Mak turn while all review requests and reply delivery are on hold.
        if not (turn_unavailable or stall_turn or wake_turn) and (state != 'Working' or work_running):
            link['seen_working'] = work_running
        return link
    if cap.get('grant_pending') or (state == 'Idle'
            and (feedback := cap.get('feedback_turn')) is not None
            and ['review-grant', feedback['sent_at']] in cap.get('review_prompts', ())):
        return link  # The grant's turn must start before work can go back to a reviewer.
    if on_hold and state == 'Idle' and not probe_only and not stall_turn and source != injected_prompts.UNKNOWN_RECEIPT:
        if ((link['seen_working'] or source == 'review-grant') and not link.get('held_work')
                and not _turn_ended_on_limit(worker)):
            # Later turn classifications can clear seen_working before this work gets a request.
            link['held_work'] = True
    if link.get('awaiting', False):
        if cap.get('unreadable'):
            _keep_paused(cap, link, reviewer, last_reply)
            link['awaiting'] = False
            return link
        reviewer_state = status(reviewer)['state']
        anchored = review_reply is not None and link.get('request_id')
        reply = review_reply(reviewer, link['request_id']) if anchored and reviewer_state == 'Idle' else None
        background = reply is REPLY_BACKGROUND
        pending = background or reply is REPLY_PENDING
        if _task_allowance_spent(cap):
            _pause_at_limit(cap, link)
            _keep_paused(cap, link, reviewer, last_reply)
            link['awaiting'] = False
        elif reviewer_state == 'Working':
            link['reviewer_seen_working'] = True
            link.pop('pending_idle_ticks', None)
            link.pop('background_idle_ticks', None)
        elif reviewer_state == 'Idle' and not pending and link.pop('reviewer_busy_send', False) and not anchored:
            return link
        elif reply is REPLY_INTERRUPTED:
            _raise_stall(link, link['request_id'], last_reply(reviewer))
        elif reviewer_state == 'Idle' and (
                pending or anchored and not reply or not anchored and not link.get('reviewer_seen_working', False)
                and _digest(last_reply(reviewer)) == link.get('reviewer_before')):
            if pending:
                # The transcript has the request. Give its turn longer to finish or show Working again.
                link.pop('idle_ticks', None)
                counter, limit = (('background_idle_ticks', BACKGROUND_IDLE_TICKS) if background
                                  else ('pending_idle_ticks', PENDING_IDLE_TICKS))
            else:
                counter, limit = 'idle_ticks', 30
            link[counter] = link.get(counter, 0) + 1
            if link[counter] >= limit:
                if anchored:
                    if link.get('stall_resent'):
                        _raise_stall(link, link['request_id'], last_reply(reviewer))
                    else:
                        _queue_resend(link, link['request_id'], automatic=True)
                link['awaiting'] = False
        elif reviewer_state == 'Idle':
            raw = reply if anchored else last_reply(reviewer)
            if not anchored and 'send_reply' in link and _digest(raw) != link['send_reply']:
                _raise_stall(link, secrets.token_hex(4), raw)
            else:
                reply = raw.strip()
                count = 'empty_rounds' if link.get('empty_turn') else 'rounds'
                approved = reply.upper().startswith('APPROVED')
                deferred = not approved and DEFERRED.match(reply)
                forwarded = False
                verdict = None
                bound = link.get('review_commit') if approved else None
                named = _named_commit(reply) if approved else None
                saved_git_dir = link.get('review_git_dir') if bound else None
                review_entry = _review_entry(worker, link.get('review_folder'), saved_git_dir) if bound else worker
                if (bound or named) and state != 'Idle':
                    # A working tab can still commit. The approval waits until the tab is idle.
                    return link
                # Resolve the worktree once, so the HEAD read and the saved baseline name the same folder.
                verified_folder, verified_git_dir = (
                    _location(_call(folder, review_entry)) if bound or named else (None, None))
                if bound and (saved_folder := link.get('review_folder')):
                    if verified_folder != saved_folder or saved_git_dir is not None:
                        verified_folder, verified_git_dir = saved_folder, saved_git_dir
                if verified_folder:
                    review_entry = _review_entry(worker, verified_folder, verified_git_dir)
                misnamed = bool(bound) and named != bound  # the full hash: a prefix can be ambiguous
                verified_key = commit_gate.git_dir_key(verified_git_dir)
                gate_key = verified_key if not bound else None
                if (bound or named) and (not verified_folder or verified_key is None):
                    # The next path-only read could resolve a gate row that the location lookup could not verify.
                    current, unverified = None, True
                elif gate_key is not None:
                    # The path-only HEAD read cannot verify a named approval against the gate's Git directory.
                    checked_scope = _call(scope, review_entry)
                    verdict = _gate_verdict_state(checked_scope, verified_folder, gate_key)
                    current = verdict['commit'] if verdict is not None else None
                    unverified = False
                    if verdict is None and not isinstance(checked_scope, ScopeUnconfirmed):
                        live_key = commit_gate.live_git_dir_key(verified_folder)
                        unverified = live_key is None or live_key == gate_key
                else:
                    current = _call(commit, review_entry) if bound else None
                    current = current if isinstance(current, str) else None
                    unverified = current is None and bool(bound) and not misnamed
                    if unverified:
                        live_key = commit_gate.live_git_dir_key(verified_folder)
                        unverified = live_key is None or live_key == verified_key
                # stale: the commit that the approval is for, when we cannot accept it ('' = it names none).
                stale = None
                if bound and (current != bound or misnamed):
                    stale = (named if named and FULL.fullmatch(named) else '') if misnamed else bound
                elif not bound and named and not (current and current == named):
                    stale = named  # no binding (no readable commit at the request), but the reply names a commit
                if approved and stale is None and gate_key is None:
                    verdict = _verdict_state(link, worker, scope,
                                             current if current and current == (bound or named) else None,
                                             verified_folder, verified_git_dir)
                    if (bound or named) and (verdict is None or not verdict['folder'] or not verdict.get('git_dir')):
                        verdict = None
                        stale, unverified = bound or named, True
                    elif verdict is None:
                        stale = bound or named or ''
                    elif (bound or named) and verdict['commit'] is not None and verdict['commit'] != (bound or named):
                        stale = bound or named
                if unverified and link.get('verify_ticks', 0) + 1 < VERIFY_TICKS:
                    # The commit or its worktree is unreadable. Ask again next tick.
                    link['verify_ticks'] = link.get('verify_ticks', 0) + 1
                    return link
                if bound or named:
                    # The cached state can be old. Refresh it after the Git reads and before the send.
                    live = _call(fresh, worker) if fresh is not None else {'state': state}
                    if not isinstance(live, dict) or live.get('state') != 'Idle':
                        return link
                    if stale is None and verified_key is not None:
                        live_key = commit_gate.live_git_dir_key(verified_folder)
                        if live_key != verified_key:
                            unverified = live_key is None
                            verdict = None
                            stale = bound or named
                if stale is not None:
                    # Not an approval of the current work and not a finding either: ask for a review of the current
                    # commit. The count stops a loop.
                    for key in APPROVAL_FIELDS:
                        link.pop(key, None)
                    link['stale_commit'] = stale
                    link['stale_unreadable'] = unverified
                    reply_effect['not_forwarded'] = stale
                    if verdict is not None and verdict['folder']:
                        _save_follow_up_folder(link, verdict)
                    _record_round(cap, link, 'stale_rounds')
                    link.pop('deferrals', None)
                    link['seen_working'] = True
                    link['awaiting'] = False
                elif approved:
                    uncommitted = bool(bound) and not link.get('review_clean')
                    covers = f' for commit {bound}' if bound else ''
                    condition = ''
                    next_step = 'Do'
                    if uncommitted:
                        covers += ' and its uncommitted changes'
                        condition = ('It covered uncommitted changes, so no commit is approved yet: commit the work '
                                     'in this turn, and Tether asks the reviewer to confirm that commit. ')
                    elif bound:
                        folder = link.get('review_folder')
                        location = "in this tab's worktree (`git rev-parse HEAD`)"
                        if folder and all(unicodedata.category(c)[0] != 'C'
                                          and unicodedata.category(c) not in ('Zl', 'Zp') for c in folder):
                            quoted = shlex.quote(folder)
                            location = f'in {quoted} (`git -C {quoted} rev-parse HEAD`)'
                        condition = (
                            f'The approval is for commit {bound} only. Before you push, deploy or merge, '
                            f'check that HEAD {location} is {bound}. '
                            'If HEAD is different or you cannot read it, do not act on this approval. '
                            'Stop and wait for the next review. ')
                        next_step = 'If HEAD is that hash, do'
                    text = (f"[Tether review] Approved by the reviewer tab ({link['reviewer']}){covers}:\n\n"
                            f'{_bounded_reply(reply, reviewer)}\n\nThe review is complete. {condition}'
                            f'{next_step} the next step your instructions give for an approved review, then stop.')
                    before = _digest(last_reply(worker)) if worker.get('agent') in ('codex', 'antigravity') else None
                    forwarded = _send_worker(link, cap, snapshot, worker, text, state, send, clear, entries, delivery)
                    if 'delivery_error' in link:
                        return link
                    if not forwarded:
                        pass  # not delivered: the same checks run again on the next tick
                    elif bound and (after_send := _call(commit, review_entry)) != bound:
                        # The tab has the approval text. A different commit or a failed read needs a new review.
                        for key in APPROVAL_FIELDS:
                            link.pop(key, None)
                        now = after_send if isinstance(after_send, str) and FULL.fullmatch(after_send) else None
                        link['stale_commit'] = bound
                        link['stale_delivered'] = True
                        link['stale_unreadable'] = now is None
                        request = link.get('request_id') or link.get('send_reply') or link.get('reviewer_before')
                        link['stale_correction'] = dict(commit=bound, now=now, request=request, requested=False)
                        _record_round(cap, link, 'stale_rounds')
                        link['seen_working'] = True
                        link['awaiting'] = False
                    else:
                        reviewer_key = _reviewer_key(link)
                        cap['counts'] = {owner: counts for owner, counts in cap.get('counts', {}).items()
                                         if owner != reviewer_key}
                        _clear_restart_counts(cap, reviewer_key, COUNTS)
                        _clear_follow_up(link)
                        for key in (*APPROVAL_FIELDS, 'stale_commit', 'stale_delivered',
                                    'confirm_commit', 'stale_unreadable', 'stale_correction'):
                            link.pop(key, None)
                        # Proof of an approved commit needs a clean tree and a reply at the transcript anchor of this
                        # request. "Send latest reply" has no anchor: that reply may answer an earlier request.
                        # The tree must also be clean now: it can change during the review with HEAD in place.
                        if bound and link.get('review_clean') and anchored and verdict['dirty'] is False:
                            now = _call(scope, review_entry)
                            if isinstance(now, dict) and now.get('commit') == bound and now.get('dirty') is False:
                                link['approved_commit'] = bound
                                link['approved_at'] = int(time.time())
                                link['approved_request'] = link['request_id']
                                # B368: auto-merge merges the worktree the request named, not the tab's cwd. A request
                                # with no saved worktree names none: a clean HEAD elsewhere does not show what was read.
                                named = link.get('review_folder')
                                if isinstance(named, str) and named and now.get('folder') == named:
                                    link['approved_folder'] = named
                                    # The same repository as when the request was sent: a checkout of another
                                    # repository can take the folder path in between. Read fresh, not from the cache.
                                    repo = link.get('review_repo')
                                    if _is_repo(repo) and review_scope.repo_identity(named) == repo:
                                        link['approved_repo'] = deepcopy(repo)
                        if 'auto_rounds' in cap:
                            cap['auto_rounds'] += 1
                            _remember_findings(cap, link, worker, reviewer, _call(scope, worker),
                                               reply if anchored else '', approved=True)
                        if uncommitted:
                            link['approved_dirty'] = bound
                        link['awaiting'] = False
                        link['approved_turn'] = True
                        if before is not None:
                            link['approved_before'] = before
                elif deferred and (_at_cap(cap) or link.get('deferrals', 0) < MAX_ROUNDS):
                    if not _at_cap(cap):
                        wait = 'change' if link.get('request_unchanged') else 'commit'
                        again = ('when the commit or the files change' if wait == 'change' else 'after the next commit')
                        text = (f"[Tether review] The reviewer tab ({link['reviewer']}) deferred this review:\n\n"
                                f'{_bounded_reply(reply, reviewer)}\n\nNo review round was counted. '
                                f'Tether asks the reviewer again {again}. '
                                f"{DISPUTE_RULE if link.get('after_findings') else ''}{DEFERRAL_END}")
                        requested = link.get('request_scope')
                        if not _send_worker(link, cap, snapshot, worker, text, state, send, clear,
                                            entries, delivery, blocking=True):
                            return link
                        link.pop('stall_resent', None)
                        link['deferrals'] = link.get('deferrals', 0) + 1
                        if requested is not None:
                            link['deferred'] = dict(requested, wait=wait)
                        link.pop('empty_turn', None)
                    if link.pop('after_findings', None):
                        link['findings_open'] = True  # B1280: a deferral gives the findings no verdict
                    link['awaiting'] = False
                else:
                    if _at_cap(cap):
                        _pause_at_limit(cap, link)
                        _keep_paused(cap, link, reviewer, last_reply, reply)
                        link['awaiting'] = False
                    else:
                        if not _can_send(worker, state, clear):
                            return link
                        own = cap.get('counts', {}).get(_reviewer_key(link), {})
                        stop = _counts_at_limit(cap, own, count)
                        setting = _call(level, worker) if stop or 'auto_rounds' in cap else None
                        tracked = anchored and setting == 5 and 'auto_rounds' in cap
                        current = _call(scope, worker) if tracked else None
                        binding = _finding_binding(link)
                        same_target = _same_finding_scope(binding, current)
                        automatic = (stop and same_target
                                     and cap['auto_rounds'] + 1 + EXTRA_ROUNDS <= MAX_AUTO_ROUNDS
                                     and not _stale_limit(cap))
                        review_entry = _review_entry(worker, link.get('review_folder'), link.get('review_git_dir'))
                        live_scope = _call(scope, review_entry)
                        evidence = dict(cap)
                        progress = _remember_findings(evidence, link, worker, reviewer,
                                                     live_scope if same_target else None, reply,
                                                     empty=count != 'rounds')
                        automatic = automatic and progress
                        peer_links = None
                        if automatic:
                            version = _transcript_version(worker)
                            live = _call(fresh or status, worker)
                            observed = live.get('state') if isinstance(live, dict) else None
                            state = observed or state
                            automatic = observed == 'Idle' and review_progress.ready(_call(worker_reply, worker))
                            if automatic:
                                with _lock:
                                    peer_links = _peer_links(_read(), link)
                                automatic = _peer_progress(cap, binding, peer_links, entries, review_reply)
                                if automatic is None:
                                    return link  # The existing request stays open while a peer finishes.
                            if automatic:
                                # The worker can change its worktree while its state and reply are read.
                                clean = _verified_finding_scope(binding, _call(scope, worker))
                                if not clean:
                                    evidence['auto_findings'][link['reviewer_thread']] = None
                                automatic = clean and version is not None and _transcript_version(worker) == version
                        verdict = _verdict_state(link, worker, lambda _: live_scope)
                        stage = None
                        findings = _bounded_reply(reply, reviewer)
                        if stop and not automatic:
                            failed = own.get('rounds', 0) + own.get('empty_rounds', 0) + 1
                            parent_level = 'limit' not in cap and setting in (4, 5)
                            capped = parent_level and failed >= MAX_ROUNDS + EXTRA_ROUNDS
                            stage = _parent_stage(worker, entries, reply, parent) if parent_level and not capped else None
                            limit = failed if capped else _round_limit(cap)
                            if stage is not None:
                                text = f'{PARENT_SUMMARY}{findings}\n\n{PARENT_SUMMARY_END}'
                            else:
                                text = (f"[Tether review] Stopped after {limit} review rounds: the reviewer tab "
                                        f"({link['reviewer']}) still finds blocking problems. Do not fix them in this turn. "
                                        f"Mak decides the next step.\n\nOpen findings:\n\n{findings}\n\n"
                                        'Reply with a short list of the open findings and what you tried, '
                                        'then end with "Needs you: yes".')
                        else:
                            text = (f"[Tether review] Feedback from the reviewer tab ({link['reviewer']}):\n\n"
                                    f'{findings}\n\nFix what it raises, then stop and wait.')
                        if not _send_worker(link, cap, snapshot, worker, text, state, send, clear,
                                            entries, delivery, kind='review-summary' if stage is not None else None,
                                            blocking=True,
                                            peer_links=peer_links if automatic else None):
                            return link
                        forwarded = True
                        if not stop or automatic:
                            # B1267: the worker may answer the findings without a new commit, for example to dispute
                            # one. Its next done turn asks the reviewer even at the same commit.
                            link['findings_open'] = True
                        for key in APPROVAL_FIELDS:
                            link.pop(key, None)
                        link.pop('stale_correction', None)
                        paused_now = _record_round(cap, link, count)
                        if 'auto_findings' in evidence:
                            cap['auto_findings'] = evidence['auto_findings']
                        link.pop('empty_turn', None)
                        if stop:
                            cap['name'] = link['name']
                            if automatic:
                                # The ordinary feedback above already tells the worker to fix the findings.
                                _allow_more(cap, cap['auto_rounds'], delivered=True)
                                reply_effect['auto_grant'] = True
                            elif stage is not None:
                                cap['parent_stage'] = stage
                            elif paused_now:
                                reply_effect['alert'] = (_findings_preview(reply), limit)
                        link['awaiting'] = False
                if forwarded:
                    link.pop('deferrals', None)
                    link.pop('stall_resent', None)
                if forwarded and verdict is not None:
                    # Preserve the last delivered verdict while a newer request waits for its own verdict.
                    link['approved_state'] = dict(verdict, at=cap['feedback_turn']['sent_at'])
                if forwarded and reply:
                    mentioned = MENTIONED_COMMIT.search(reply)
                    reply_effect['verdict'] = approved, named or (mentioned[1].lower() if mentioned else None)
        if not link['awaiting']:
            for key in ('wait_ticks', 'idle_ticks', 'pending_idle_ticks', 'background_idle_ticks', 'reviewer_before',
                        'reviewer_seen_working', 'retries', 'request_id', 'send_reply', 'verify_ticks'):
                link.pop(key, None)
        return link
    # Settle the answer first. A later tick can send work that was pending before the notice.
    if stall_turn and (notice_turn or not _pending_work(link)):
        return link
    if state == 'Idle' and source == injected_prompts.UNKNOWN_RECEIPT:
        # This completion cannot start a review. A later turn can still do so.
        link['seen_working'] = False
        probe_only = True
    if work_running:
        link.pop('initial_turn', None)
        if link['worker'] not in awaiting and not notice_turn:
            link['seen_working'] = True
    elif state == 'Idle':
        if link.get('initial_turn') and not probe_only and helper_tabs._thread(worker) is not None:
            initial = _call(turn_reply, worker) if turn_reply is not None else _call(last_reply, worker)
            if isinstance(initial, str) and initial.strip():
                link['seen_working'] = True
                link.pop('initial_turn', None)
        if not probe_only and source == 'review-grant':
            link['seen_working'] = True  # This turn can start and end between polls, including while held.
        if on_hold:
            return link  # Keep the completed turn and any follow-up or deferral for resume.
        probe, target = None, None
        recovery = cap.get('scope_recovery')
        if recovery is not None and link.get('scope_recovery_sent') != recovery['token'] \
                and _scope_recovery_expired(cap):
            # The limit covers the whole recovery: a busy reviewer, a failed recheck and a refused send. Past it,
            # this completion takes the normal path in this tick, never the saved target.
            _drop_scope_recovery(cap)
            link['seen_working'] = True
        turn_trigger = resumed_work or not probe_only and (link['seen_working']
                                                           or not stall_turn and link.get('approved_turn'))
        # B1267: a work turn asks for a review only when the worker reports the work done. Resume asks for the work
        # since the hold, as before. An approval that did not match the commit ('stale_commit') asks again for the
        # current commit: the reviewer, not the worker, must act. A resend, a scope recovery or a deferral probe still
        # runs below. A turn that is not done keeps the approval follow-up for the turn that is.
        done_turn = turn_trigger and not resumed_work and 'stale_commit' not in link
        done = done_turn and _done_report(worker, turn_reply, last_reply)
        if done is None and _is_time(finished_at):
            done = True  # The turn ended but its final reply cannot be read (a race, an ambiguous entry): the commit decides.
        if done_turn and not done:
            done_turn = turn_trigger = False
            if done is False:
                link['seen_working'] = False
        recovery = cap.get('scope_recovery')
        if recovery is not None and link.get('scope_recovery_sent') == recovery['token']:
            recovery = None
        if ((turn_trigger or can_probe or recovery is not None) and not cap.get('unreadable')
                and 'scope_retry_at' in link and link.get('scope_reset') == cap.get('scope_reset')):
            now = time.time()
            # A clock rollback can put the saved retry farther away than any backoff we set.
            if now < link['scope_retry_at'] <= now + SCOPE_BACKOFF[-1]:
                return link
        follow_up = turn_trigger and link.get('approved_turn')
        # A peer may have cleared the shared pause in this tick. Verify this link's target the same way.
        named_pause = cap.get('unreadable') or (
            peer_named_retry and cap.get('cap_reset') == snapshot.get('cap_reset'))
        retry_named_scope = turn_trigger and not probe_only and named_pause and _is_time(finished_at)

        def read_follow_up():
            found = _named_scope(link, worker, scope, turn_reply, finished_at)
            return (True, found) if found is not None else (None, SCOPE_UNREADABLE)

        if follow_up and recovery is None:
            if named_pause and not retry_named_scope:
                return link
            if resumed_work:
                link['seen_working'] = True  # Hold can preserve the turn after a later notice clears this flag.
            untimed = link.get('follow_up_untimed_at')
            target = _approval_follow_up(link, worker, scope, last_reply, feedback, source, started_at, finished_at,
                                         read_change=read_follow_up if retry_named_scope else None)
            if isinstance(target, ScopeUnconfirmed):
                if target.reason == 'unplaced':
                    return link if turn_unavailable else _handle_unplaced(link, worker, scope, turn_reply, finished_at,
                                                                          target.attempt)
                if retry_named_scope:
                    link['seen_working'] = False
                    return link
                return _wait_for_scope(link, cap, reply_effect, unconfirmed=target is not SCOPE_UNREADABLE,
                                       settle=not turn_unavailable, attempt=target.attempt, reason=target.reason)
            turn_trigger = target is not None
            if resumed_work and not turn_trigger and (
                    not link.get('approved_turn') or link.get('follow_up_untimed_at') != untimed):
                link.pop('held_work', None)  # A completed acknowledgement leaves no held work to review.
        resend = queued_resend
        if turn_trigger and recovery is None:
            # A limit or login error starts no review of its own. Work from a hold still needs a request.
            if not resumed_work and _turn_ended_on_limit(worker):
                link.pop('confirm_commit', None)
                link.pop('follow_up_folder', None)
                link.pop('follow_up_git_dir', None)
                link['seen_working'] = False  # turn_trigger means that the turn was readable
                return link
            if retry_named_scope and not follow_up:
                target = _named_scope(link, worker, scope, turn_reply, finished_at)
        if named_pause:
            if target is None:
                if turn_trigger and not turn_unavailable:
                    link['seen_working'] = False
                return link
            _clear_unreadable_scope(cap)
            for key in SCOPE_RETRY_FIELDS:
                link.pop(key, None)
            link['named_paused'] = True
        if not turn_trigger and recovery is None and (not resend or probe_only):
            # Probe path. The end of a deferral wait depends on the work state only: a commit or a file change that
            # Git shows releases it, however the last turn ended. Add no check of the turn here.
            if not can_probe:
                return link
            probe, target = _probe_deferred(link, worker, scope, commit, folder)
            if probe is None and target is None:
                return link
        # Both paths share only the pause checks from here: the cap, the reviewer's state and the scope read. The
        # upgrade pause and a pending grant returned above.
        if _at_cap(cap):
            if not turn_unavailable:
                _pause_at_limit(cap, link)
                link.pop('confirm_commit', None)
                link.pop('follow_up_folder', None)
                link.pop('follow_up_git_dir', None)
                link['seen_working'] = False
            return link
        reviewer_state = status(reviewer)['state']
        # A shared reviewer's dialog during another link's request belongs to that review; a stall card already
        # told the worker.
        if reviewer_state in DIALOG_STATES and clear(link['reviewer']) and not link.get('stalled'):
            link['reviewer_dialog'] = True
        else:
            for field in DIALOG_FIELDS:
                link.pop(field, None)
        ready = reviewer_state == 'Idle' or (
            recovery is None and not link.get('named_paused')
            and reviewer_state == 'Working' and reviewer.get('agent') == 'claude')
        if not ready and reviewer_state != 'Unavailable':
            for field in BLOCKED_FIELDS:  # the reviewer moved on; a later failure starts a new minute
                link.pop(field, None)
        if not ready or not clear(link['reviewer']) or recovery is not None and not reviewer.get('writable'):
            if recovery is not None and _scope_recovery_expired(cap):
                _drop_scope_recovery(cap)
                link['seen_working'] = True
            return link
        delivered = False
        if reviewer.get('writable'):
            probe_folder, probe_git_dir = probe or (None, None)
            was_bound = probe_folder is not None or 'review_commit' in link or 'follow_up_folder' in link
            if recovery is not None:
                target = _read_scope_recovery(link, worker, scope, recovery)
                if target is SCOPE_UNREADABLE:
                    return _wait_for_scope(link, cap, reply_effect)
                if target is None:
                    link['scope_recovery_sent'] = recovery['token']
                    link['seen_working'] = False
                    _clear_follow_up(link)
                    for key in ('confirm_commit', 'follow_up_folder', 'follow_up_git_dir', 'held_work', 'deferred',
                                *SCOPE_RETRY_FIELDS):
                        link.pop(key, None)
                    return link
            elif target is None:
                if probe_folder is not None:
                    entry = _review_entry(worker, probe_folder, probe_git_dir)
                else:
                    entry = _review_entry(worker, link.get('follow_up_folder'), link.get('follow_up_git_dir'))
                target = _call(scope, entry)
            unconfirmed = target if isinstance(target, ScopeUnconfirmed) else None
            if unconfirmed is not None and unconfirmed.reason == 'unplaced' and recovery is None and not resend:
                if not turn_trigger or turn_unavailable:
                    return link  # Only the end of a turn can tell the worker.
                return _handle_unplaced(link, worker, scope, turn_reply, finished_at, unconfirmed.attempt)
            named = False
            if unconfirmed is not None and recovery is None and turn_trigger and not probe_only and probe_folder is None:
                found = _named_scope(link, worker, scope, turn_reply, finished_at)
                if found is not None:
                    target = found
                    named = True
            if isinstance(target, ScopeUnconfirmed):
                if 'resend_ticks' in link:
                    return link
                return _wait_for_scope(link, cap, reply_effect, unconfirmed=True, settle=not turn_unavailable,
                                       attempt=target.attempt, reason=target.reason)
            target = target if isinstance(target, dict) and isinstance(target.get('commit'), str) else None
            if probe_folder and target is not None and (not target['commit'] or target.get('folder') != probe_folder):
                target = None
            if (recovery is None and not resend and deferred
                    and _same_scope(deferred, target, commit_only=deferred['wait'] == 'commit')
                    and not (done_turn and _disputes(link, worker, target, turn_reply, last_reply))):
                for key in SCOPE_RETRY_FIELDS:
                    link.pop(key, None)
                if not turn_unavailable:
                    link['seen_working'] = False
                return link
            if done_turn and recovery is None and not resend and not deferred and not _done_scope(link, target):
                # B1267: no new commit, or uncommitted changes. The next done turn with a new commit asks. A released
                # deferral asks as the probe path does: any change that Git shows ends its wait.
                for key in SCOPE_RETRY_FIELDS:
                    link.pop(key, None)
                link['seen_working'] = False
                # Kept until here: a turn that asks Mak a question can leave work for the done turn after it.
                before = link.pop('turn_mark', None)
                if turn_mark is not None:
                    link['turn_mark'] = _call(turn_mark, _review_entry(worker, target.get('folder'),
                                                                       target.get('git_dir'))) or ''
                if (target.get('dirty') is True and _is_full_hash(target.get('commit'))
                        and not _worker_told(link, 'uncommitted', target['commit'])
                        and (not before or before != link.get('turn_mark'))):
                    link['uncommitted'] = target['commit']  # B1281: the next tick tells the worker
                return link
            replaces_resend = recovery is not None or (turn_trigger and source != 'background')
            if (resend and not replaces_resend and target is not None
                    and target.get('folder') == link.get('review_folder') and _is_git_dir(link.get('review_git_dir'))
                    and commit_gate.git_dir_key(target.get('git_dir'))
                    != commit_gate.git_dir_key(link['review_git_dir'])):
                target = None  # A resend of the saved request cannot bind a replacement at its path.
            if recovery is None and target is not None and isinstance(target.get('folder'), str):
                # B368: the repository of this folder, read now, before the request names the commit and folder.
                repo = review_scope.repo_identity(target['folder'])
                expected = commit_gate.git_dir_key(target.get('git_dir'))
                if ((named or link.get('named_paused')) and repo != target['repo']
                        or expected is not None and commit_gate.live_git_dir_key(target['folder']) != expected):
                    target = None
                else:
                    target = {**target, 'repo': repo}
            if target is None and link.get('named_paused'):
                return link
            if target is None and named:
                if 'resend_ticks' in link:
                    return link
                return _wait_for_scope(link, cap, reply_effect, unconfirmed=True, settle=not turn_unavailable,
                                       attempt=unconfirmed.attempt, reason=unconfirmed.reason)
            if target is None and was_bound:
                if 'resend_ticks' in link:
                    return link
                # Only a turn can settle the timeout. A probe keeps the cap and the binding and reads again: a pause
                # here would block the probe after Git recovers, with a confirmed commit that nobody reviews.
                if turn_trigger:
                    return _wait_for_scope(link, cap, reply_effect)
                # The probe reads again after DEFER_PROBE_GAP and needs no timer. One that is left here is from an
                # earlier commit attempt and must not count against the next one.
                for key in SCOPE_RETRY_FIELDS:
                    link.pop(key, None)
                return link
            stale = link.get('stale_commit')
            if isinstance(stale, str) and stale and link.get('stale_unreadable'):
                if link.get('stale_delivered'):
                    binding = (f'Your approval of {stale[:12]} reached the tab. Tether could not read the tab\'s '
                               'commit after delivery. Review the current commit and confirm it if it passes. ')
                else:
                    binding = (f'Your approval of {stale[:12]} was not forwarded because Tether could not read the '
                               "tab's commit. Check the current commit before approving this review. ")
            else:
                binding = '' if not isinstance(stale, str) else (
                    f'Your approval of {stale[:12]} reached the tab after it had moved to another commit, so it does not '
                    'count for the current work. ' if stale and link.get('stale_delivered') else
                    f'Your approval of {stale[:12]} was not forwarded: this tab is not at that commit. ' if stale
                    else 'Your approval was not forwarded: it did not name the full commit hash right after APPROVED. ')
            if target is not None:
                if not named:
                    for key in SCOPE_RETRY_FIELDS:
                        link.pop(key, None)
                folder = shlex.quote(_request_text(str(target.get('folder') or '')))
                untracked = target.get('untracked')
                untracked_note = ''
                if isinstance(untracked, dict) and untracked.get('count', 0) > 0:
                    paths = untracked['paths'][:review_scope.MAX_UNTRACKED_PATHS]
                    names = ', '.join(shlex.quote(_request_text(path)) for path in paths)
                    remaining = untracked['count'] - len(paths)
                    more = f' (and {remaining} more)' if remaining > 0 else ''
                    untracked_note = (
                        f'Untracked files in the folder are not part of the commit and are not reviewed: {names}{more}. '
                        'If the commit needs one of them, do not approve. Run the tests and builds that support your '
                        'approval in a clean checkout of the commit, or cite a CI run of this hash. ')
                binding = (
                    f"Commit under review: {target['commit']} in {folder}"
                    + (' plus uncommitted changes' if target.get('dirty') else
                       '' if target.get('dirty') is False else ' (Tether could not read the status of its files)') + '. '
                    + (f'Read the review rules first: `git -C {folder} show origin/main:REVIEW.md`. '
                       if target.get('rules') else '')
                    + f"An approval counts only for this commit: start it with `APPROVED {target['commit']}` "
                    '(the full hash). '
                    # After the header: the review card (ui/src/reviewText.ts HEADER) reads the commit, status, rules
                    # and reply format as one fixed run of text.
                    + untracked_note
                    + binding
                    + _checklist_binding(target.get('checklist'), folder))
                confirm = link.get('confirm_commit')
                if isinstance(confirm, str) and link.get('review_folder') in (None, target.get('folder')):
                    binding += (f'You approved this work as commit {confirm[:12]} plus uncommitted changes. The tab '
                                'has committed since: check that this commit holds that work and nothing else. ')
                ui = target.get('ui')
                if ui is None and 'ui' in target:
                    binding += ('Tether could not list the changed UI files. Check the diff for UI changes yourself; '
                                'a UI change needs before and after screenshots at 320 px and 1280 px. ')
                elif isinstance(ui, list) and ui and all(isinstance(path, str) for path in ui):
                    separator = '\n' if binding.endswith('\n') else ' '
                    binding += (
                        f'This diff changes the UI ({len(ui)} file(s), for example {_request_text(ui[0])}). '
                        'Do not approve without before and after screenshots at 320 px and 1280 px for each changed '
                        "screen: the worker's reply must name the folder that holds them. Open the screenshots and "
                        f'check them against the claims.{separator}')
            # File names and checklist rows come from the repository. No control, format (direction marks, zero
            # width), surrogate, private or unassigned character and no line separator may reach the terminal.
            binding = ''.join(
                '?' if c != '\n' and (unicodedata.category(c)[0] == 'C' or unicodedata.category(c) in ('Zl', 'Zp'))
                else c for c in binding)
            agent = 'Claude' if link['agent'] == 'claude' else 'Codex'
            request_id = secrets.token_hex(4)
            mark = (work_mark(_review_entry(worker, target and target.get('folder'), target and target.get('git_dir')))
                    if work_mark is not None else None)
            empty = not resend and mark is not None and mark == link.get('work_mark')
            unchanged = (not resend and target is not None and isinstance(target.get('folder'), str)
                         and type(target.get('dirty')) is bool
                         and _same_scope(link.get('request_scope'), target))
            unchanged_note = 'No file and no commit changed since your last review request. ' if unchanged else ''
            after_findings = link.get('findings_open') is True or bool(resend) and link.get('after_findings') is True
            answer = unchanged and after_findings
            if worker_reply is not None and _call(level, worker) == 5:
                prior = cap.get('auto_findings', {}).get(link.get('reviewer_thread'))
                binding += review_progress.terms(prior.get('open', ()) if isinstance(prior, dict) else ())
            notes = (f'Tether resends this request: it could not read your reply to review id {resend}. '
                     'Review the work again and reply in full. ' if resend
                     else unchanged_note + (ANSWER_RULE if answer else DEFERRAL_RULE))
            quoted = last_reply(worker)
            # The reviewer judges the reasons in an answer to its findings, so it gets the whole answer.
            quoted = _bounded_reply(quoted, worker) if after_findings else quoted[:1500]
            text = (f"[Tether review] The {agent} tab “{link['name']}” ({link['worker']}) finished a turn. "
                    f'{INTRO} Review id: {request_id}. {binding}{notes}'
                    f"Its last reply:\n\n{quoted}\n\nTranscript: {worker.get('transcript', '')}")
            request = dict(request_id=request_id, request_unchanged=unchanged, work_mark=mark,
                           reviewer_before=_digest(last_reply(reviewer)))
            if after_findings:
                request['after_findings'] = True
            if empty:
                request['empty_turn'] = True
            if reviewer_state == 'Working':
                request['reviewer_busy_send'] = True
            if worker_reply is not None:
                request['last_review_request'] = request_id
            if recovery is not None:
                request['scope_recovery_sent'] = recovery['token']
            if target is not None:
                request['request_scope'] = {field: target.get(field) for field in ('commit', 'dirty', 'mark', 'folder')}
                request.update(review_commit=target['commit'], review_clean=target.get('dirty') is False)
                if isinstance(target.get('folder'), str):
                    request['review_folder'] = target['folder']
                    if _is_git_dir(target.get('git_dir')):
                        request['request_scope']['git_dir'] = dict(target['git_dir'])
                        request['review_git_dir'] = dict(target['git_dir'])
                    if _is_repo(target.get('repo')):
                        request['review_repo'] = deepcopy(target['repo'])
            if resend and not replaces_resend:
                if 'resend_ticks' in link:
                    request['stall_resent'] = request_id
                elif 'stall_resent' in link:
                    request['stall_resent'] = link['stall_resent']
            intent = ('resend_intent', request) if resend else None

            def ready():
                if ((named or link.get('named_paused')) and target is not None
                        and review_scope.repo_identity(target['folder']) != target.get('repo')):
                    return False  # A named target must still be in the verified repository when it is sent.
                # The Git directory check comes last, right before delivery: a worktree that replaces the target
                # during the repository read above has another Git directory.
                if (target is not None and _is_git_dir(target.get('git_dir'))
                        and commit_gate.live_git_dir_key(target['folder'])
                        != commit_gate.git_dir_key(target['git_dir'])):
                    return False
                return _linked(link, snapshot, entries, delivery=delivery, resend=resend,
                               intent=intent, request=not resend)

            try:
                if request_send is None:
                    if ready():
                        delivered = send(reviewer, text, reviewer_state) is not False
                else:
                    delivered = bool(request_send(reviewer, text, reviewer_state, ready=ready))
            except (DraftUnverified, DeliveryUncertain) as exc:
                if isinstance(exc, DraftUnverified):
                    _cancel_send(link, delivery, intent, keep_reservation=True)
                link['delivery_error'] = {'pane': reviewer['id'], 'message': str(exc), 'request': request}
            except UnconfirmedDelivery:
                # A named retry restarts a review only on a confirmed send.
                delivered = bool(resend) and not (named or link.get('named_paused'))
            except (DraftError, RuntimeError):
                link.setdefault('reviewer_blocked', time.time())
            if resend and not delivered and 'delivery_error' not in link:
                _cancel_send(link, delivery, intent)
        if not delivered and recovery is not None and _scope_recovery_expired(cap):
            _drop_scope_recovery(cap)
            link['seen_working'] = True
        if delivered:
            _last_sent[link['reviewer']] = time.monotonic()
            _record_request(link, request)
    return link


def _done_report(worker, turn_reply, last_reply):
    """B1267: False when the turn's final reply ends with "Needs you: yes" (the worker waits for Mak), True when it
    ends otherwise, None when the turn has no readable final reply yet. Tether's own rules teach only the "yes" line, so
    a reply without a status line reports done and the commit decides. For Claude, Codex and Antigravity, the final
    reply can be placed in the turn; for another agent only the commit decides."""
    if worker.get('agent') not in ('claude', 'codex', 'antigravity'):
        return True
    # turn_reply gives only this turn's final reply. The latest prose can belong to an earlier turn. A wake turn passes
    # no turn_reply: its reply is the latest state of the work.
    reply = _call(turn_reply if turn_reply is not None else last_reply, worker)
    if not isinstance(reply, str):
        return None
    return notification_priority.status_line(reply)[0] != 'yes'


def _done_scope(link, target):
    """B1267: a done turn needs no uncommitted changes and a commit that no request named yet, or an answer to open
    findings ('findings_open'), such as a dispute without a code change. A folder without a readable commit (target
    None) or an unreadable status (dirty None) cannot be checked: the request says so."""
    if target is None:
        return True
    return target.get('dirty') is not True and (link.get('findings_open') is True
                                                or target.get('commit') != link.get('done_base'))


def _disputes(link, worker, target, turn_reply, last_reply):
    """B1280: whether this done turn disputes findings that a deferral left open, at a clean commit."""
    if link.get('findings_open') is not True or target is None or target.get('dirty') is not False:
        return False
    reply = _call(turn_reply if turn_reply is not None else last_reply, worker)
    return isinstance(reply, str) and DISPUTED.match(reply) is not None


def _record_request(link, request):
    _clear_stall(link)
    _clear_resend(link)
    if 'scope_recovery_sent' in request:
        _clear_follow_up(link)
    for field in ('deferred', 'request_scope', 'stall_resent', 'pending_idle_ticks', 'background_idle_ticks',
                  'send_reply', 'stale_commit', 'stale_delivered', 'stale_unreadable', 'confirm_commit',
                  'follow_up_folder', 'follow_up_git_dir',
                  'review_folder', 'review_git_dir',
                  'review_repo', 'review_commit', 'review_clean', 'empty_turn', 'after_findings', 'held_work',
                  'named_paused', 'working_since',
                  *NO_REQUEST_TAILS, 'turn_mark', *BLOCKED_FIELDS, *SCOPE_RETRY_FIELDS):
        link.pop(field, None)
    link.update(request, seen_working=False, awaiting=True, reviewer_seen_working=False)
    link.pop('findings_open', None)  # B1267: this request carries the worker's answer to the findings
    if request.get('review_commit') and request.get('review_clean'):
        # B1267: the next done turn needs a newer commit. A review of uncommitted changes did not review this commit
        # alone, so a turn that leaves it clean asks.
        link['done_base'] = request['review_commit']
    if ('review_commit' in request and isinstance(correction := link.get('stale_correction'), dict)
            and correction.get('now') in (None, request['review_commit'])):
        link['stale_correction'] = {**correction, 'requested': True}


def _delivery_alert(row, pane, message):
    return 'Review needs you', f'“{row["name"]}” could not confirm review delivery to tab {pane}. {message}'


def _cap_alert(cap, preview=None, limit=None, *, unreadable=False):
    tap = _grant_offered(cap)
    if preview is not None:
        restart = ('Link the tabs again from Tether to restart reviews.' if _saved(cap)
                   else 'Answer in that tab to restart reviews.')
        return ('Review needs you',
                f'“{cap["name"]}”: the reviewer still found blocking problems after {limit or _round_limit(cap)} rounds. '
                f'{"Tap Allow 2 more rounds in Tether. " if tap else ""}{restart} Open findings: “{preview}”')
    if _stale_limit(cap):
        reason = "Tether could not read the tab's commit for the latest approval. " if unreadable else ''
        return ('Review needs you',
                f'“{cap["name"]}”: {MAX_ROUNDS} approvals in a row could not be verified for the current commit. '
                f'{reason}Answer in that tab to restart reviews.')
    if 'parent_stage' not in cap and 'escalate' not in cap:
        return ('Review paused', f'“{cap["name"]}” reached the round limit ({_round_limit(cap)} rounds). '
                + ('Tap Allow 2 more rounds in Tether or answer in that tab to restart reviews.' if tap
                 else 'Answer in that tab to restart reviews.'))
    return None


def _apply_step(old, updated, snapshot, cap, entries, delivery):
    """Commit one link step and its cap change together. A stopped link can still finish a reserved delivery."""
    with _lock:
        key = _cap_key(old)
        reserved = _feedback_in_flight.get(key) is delivery
        try:
            if old == updated and snapshot == cap:
                return False, None
            rows = _read()
            link = _link_for(rows, old)
            stored = _cap_for(rows, key)
            if (stored is None or link is None and not reserved
                    or link is not None and _cap_key(link) != key):
                return False, None
            if not reserved and (key in _feedback_in_flight or
                                 updated is not None and _binding_pending(rows, key, entries)):
                return False, None
            if stored.get('cap_reset') != snapshot.get('cap_reset'):
                return False, None
            if not reserved and link is not None and any(old.get(field) != link.get(field)
                    for field in ('resend_from', 'delivery_error')):
                return False, None
            if (not reserved and link is not None and updated is not None
                    and any(updated.get(field) and updated.get(field) != old.get(field)
                            for field in ('stalled', 'resend_from'))
                    and any(link.get(field) != old.get(field)
                            for field in ('awaiting', 'request_id', 'send_reply', 'resend_from', 'stalled'))):
                return False, None  # Another tick already handled this request.
            request_delivered = updated is not None and updated.get('awaiting') and not old.get('awaiting')
            if (link is not None and link.get('held') and not old.get('held') and not reserved
                    and updated is not None and 'lost_reason' not in updated and not request_delivered):
                # A hold raced with this tick. Keep observed work but leave any unsent request and cap decision
                # pending. A request already delivered above has to stay awaiting so its reply can be forwarded.
                if updated['seen_working'] and not link.get('held_work'):
                    link['held_work'] = True
                    _write(rows)
                return False, None
            if _decision(stored) != _decision(snapshot) and not reserved:
                if _decision(cap) != _decision(snapshot) or old.get('awaiting') and not (
                        updated is not None and updated.get('awaiting')):
                    # A grant or escalation raced with the decision. Re-read the same reply on the next tick.
                    return False, None
            if cap.get('cap_reset') != snapshot.get('cap_reset'):
                before_stamps = snapshot.get('agent_prompts') or []
                added_stamps = [s for s in (stored.get('agent_prompts') or []) if s not in before_stamps]
                mid_tick_agent = any(not _stamp_newer_than_restart(s, snapshot.get('restart')) for s in added_stamps)
                if not mid_tick_agent and not stored.get('agent_prompts'):
                    mid_tick_agent = any(
                        _is_time(stored.get(field))
                        and (not _is_time(snapshot.get(field)) or stored[field] > snapshot[field])
                        for field in ('agent_prompt', 'parent_send_at'))
                if mid_tick_agent:
                    # An agent delivery stamped the cap while this tick decided to reset it. Re-read on the next tick.
                    return False, None
            if link is not None:
                if updated is None:
                    if cap.get('reviewer_lost') == snapshot.get('reviewer_lost'):
                        _keep_late(rows, [link])  # the worker is lost, so the reviewer can still answer
                    rows.remove(link)
                else:
                    merged_link = _merge(old, updated, link)
                    if request_delivered:
                        merged_link.pop('held_work', None)
                        if reserved:
                            merged_link.pop('resend_intent', None)
                        if old.get('delivery_error'):
                            for field in UNDELIVERED_FIELDS:
                                merged_link.pop(field, None)
                    if not reserved and old.get('stale_correction') != link.get('stale_correction'):
                        # A request send must not restore a correction another tick has already retired.
                        merged_link.pop('stale_correction', None)
                        if 'stale_correction' in link:
                            merged_link['stale_correction'] = link['stale_correction']
                    rows[rows.index(link)] = merged_link
            merged = _merge(snapshot, cap, stored)
            if (reserved and updated is not None and merged.get('late_reviews')
                    and (not updated.get('awaiting') or updated.get('delivery_error'))):
                # The review was stopped while this step delivered its verdict. Keep what this step itself added.
                merged['late_reviews'] = [late for late in merged['late_reviews']
                                          if late['request'] != old.get('request_id')
                                          or late in cap.get('late_reviews', ())]
            rows[rows.index(stored)] = merged
            _release(key, delivery, writing=True)
            _write(rows, adopt={key} if updated is None else ())
            return True, merged
        finally:
            _release(key, delivery)


def _claim_upgrade_alerts(rows, entries, unavailable):
    """Return the alerts to send, and whether a deferral changed the rows."""
    alerts, deferred = [], False
    for cap in rows:
        if not _is_cap(cap) or cap.get('paused') != UPGRADE_PAUSE or cap.get('upgrade_alerted'):
            continue
        key = _cap_key(cap)
        if key in unavailable:
            continue
        worker = entries.get(key[0])
        current = helper_tabs._thread(worker) if worker is not None else None
        if key[1] is None:
            bound = [other for other in rows
                     if _is_cap(other) and other['worker'] == key[0] and other.get('worker_thread') is not None
                     and other.get('paused') == UPGRADE_PAUSE]
            # The current conversation's bound cap alerts, and the bind carries its marker.
            if any(other['worker_thread'] == current for other in bound):
                continue
            # Without a discovered thread the unbound cap may be the same conversation. It waits one poll for
            # discovery, then alerts whatever the other caps' alerts did. A second alert is better than none.
            if current is None and bound and not cap.get('upgrade_alert_deferred'):
                cap['upgrade_alert_deferred'] = deferred = True
                continue
        name = cap['name']
        if worker is not None and helper_tabs._thread(worker) == key[1]:
            name = worker.get('pane_name') or worker.get('agent_name') or worker.get('label') or name
        alerts.append((key, cap.get('upgrade_at'), ('Review needs you', f'“{name}”: {UPGRADE_ERROR}')))
    return alerts, deferred


def _send_stall_alert(link, notify):
    key = _cap_key(link)
    delivery = object()
    with _lock:
        current = _link_for(_read(), link)
        if (current is None or _cap_key(current) != key or key in _feedback_in_flight
                or not (pending := current.get('stall_alert'))):
            return
        _feedback_in_flight[key] = delivery
    try:
        preview = pending['preview']
        if notify(key[0], ('Review stalled',
                           f'“{current["name"]}”: Tether could not find the reviewer reply. '
                           f'Ask the reviewer again, or send its latest reply. Latest reply: “{preview}”'),
                  review={'worker': key[0], 'reviewer': current['reviewer'], 'id': pending['id']}):
            with _lock:
                rows = _read()
                stored = _link_for(rows, link)
                if stored is not None and stored.get('stall_alert') == pending:
                    stored.pop('stall_alert')
                    _write(rows)
    finally:
        with _lock:
            _release(key, delivery)


def observe(entries, status, send, last_reply, *, alert=None, work_mark=None, review_reply=None, turn_source=None,
            level=None, parent=None, scope=None, commit=None, fresh=None, folder=None, request_send=None,
            worker_reply=None, turn_reply=None, turn_open=None, wake_open=None, read_stall_notice=None,
            sampled_status=None, input_empty=None, turn_mark=None):
    """Callbacks run outside the store lock: send takes SEND_LOCK, while add already holds it.
    turn_mark reads the state of a worker's folder before a turn and at its end (B1281)."""
    sampled_status = sampled_status or {}

    def recovery_status(entry):
        # Recovery uses the monitor's existing status sample.
        return sampled_status.get(entry['id'], {})

    if turn_open is not None:
        def with_turn_state(read_status):
            def read(entry):
                result = read_status(entry)
                if isinstance(result, dict) and result.get('state') == 'Idle' and _call(turn_open, entry) is True:
                    return dict(result, state='Working')
                return result
            return read

        status = with_turn_state(status)
        recovery_status = with_turn_state(recovery_status)
        if fresh is not None:
            fresh = with_turn_state(fresh)
    try:
        by_pane = {entry['id']: entry for entry in entries}
        if not any(isinstance(pane, str) and pane.startswith('%') for pane in by_pane):
            return
        with _lock:
            rows = _read()
            bindable = set()
            for link in rows:
                if not _is_link(link) or link.get('worker_thread') is not None:
                    continue
                if _reviewer_ready(link, by_pane):
                    bindable.add(link['worker'])
            bound = False
            for worker in bindable & by_pane.keys():
                bound |= _bind_worker(rows, worker, helper_tabs._thread(by_pane[worker]))
            if bound or any(_is_cap(row) and row.get('pending_adoption')
                            and _cap_key(row) not in _feedback_in_flight for row in rows):
                _write(rows)
        links = [row for row in rows if _is_link(row)]
        stall_alerts = {_link_id(link): link for link in links if link.get('stall_alert')}
        upgrade_paused = {_cap_key(row) for row in rows if _is_cap(row) and row.get('paused') == UPGRADE_PAUSE}
        awaiting = {link['reviewer'] for link in links if link.get('awaiting')
                    and not link.get('delivery_error') and _cap_key(link) not in upgrade_paused}

        def clear(pane):
            return pane not in awaiting and time.monotonic() - _last_sent.get(pane, float('-inf')) >= SEND_GAP

        def notify(pane, message, **kwargs):
            if alert is not None and message is not None:
                try:
                    return alert(*message, pane, **kwargs) is not False
                except Exception:  # a failed notification must not lose other alerts
                    return False
            return False

        turn_reads = {}
        wake_reads = {}
        sources = {}
        unreadable_caps = set()

        def worker_on_wake(entry):
            if wake_open is None:
                return False
            pane = entry['id']
            if pane not in wake_reads:
                try:
                    wake_reads[pane] = wake_open(entry)
                except Exception:  # A read error must leave the Working evidence in place.
                    wake_reads[pane] = False
            return wake_reads[pane]

        for original in links:
            key = _cap_key(original)
            delivery = object()
            link = dict(original)
            reply_effect = {}
            try:
                with _lock:
                    rows = _read()
                    current = _link_for(rows, original)
                    snapshot = _cap_for(rows, key)
                if current is None or snapshot is None or _cap_key(current) != key:
                    continue
                current, snapshot = _recover_stall_notice(current, snapshot, by_pane.get(key[0]), fresh or status,
                                                          read_stall_notice)
                if current is None:
                    continue
                link = dict(current)
                cap = dict(snapshot)
                cap_version = key, snapshot.get('cap_reset')
                if snapshot.get('unreadable'):
                    unreadable_caps.add(cap_version)
                updated = _step(link, cap, snapshot, by_pane, status, send, last_reply, awaiting, clear,
                                delivery, work_mark, review_reply, turn_source,
                                turn_reads, sources, level, parent, reply_effect, scope, commit, fresh, folder,
                                request_send=request_send, worker_reply=worker_reply, turn_reply=turn_reply,
                                recovery_status=recovery_status, wake_open=worker_on_wake, input_empty=input_empty,
                                peer_named_retry=cap_version in unreadable_caps, turn_mark=turn_mark)
                if updated is not None:
                    _mark_before_turn(updated, by_pane.get(key[0]), status, turn_mark)
                if updated is not None and updated.pop('named_paused', False) and not cap.get('paused'):
                    if snapshot.get('unreadable'):
                        _pause_unreadable_scope(updated, cap)
                        if 'scope_reset' in snapshot:
                            cap['scope_reset'] = snapshot['scope_reset']
                        else:
                            cap.pop('scope_reset', None)
                    updated['seen_working'] = False
                if (updated is not None and not updated.get('delivery_error')
                        and 'resend_ticks' in current and 'resend_ticks' in updated):
                    updated['resend_ticks'] += 1
                    if updated['resend_ticks'] >= RESEND_TICKS:
                        latest = last_reply(by_pane[updated['reviewer']]) if updated['reviewer'] in by_pane else ''
                        _raise_stall(updated, updated['resend_from'], latest)
                if (notice := current.get('stall_notice')) and updated is not None and updated.get('stall_notice') == notice:
                    if _stall_notice_waits(updated):
                        updated['stall_notice_ticks'] = updated.get('stall_notice_ticks', 0) + 1
                # Only send notices that were already stored and still apply after this step.
                if (updated is not None and 'lost_reason' not in updated and (error := current.get('delivery_error'))
                        and updated.get('delivery_error') == error):
                    _send_undelivered_notice(updated, error, cap, snapshot, by_pane, fresh or status,
                                             send, clear, delivery, request_send)
                if (turn_reads.get(key, False) is not None and updated is not None
                        and 'lost_reason' not in updated and 'delivery_error' not in updated
                        and 'verdict' not in reply_effect):
                    if (correction := current.get('stale_correction')) and 'stale_correction' in updated:
                        _send_correction(updated, correction, cap, snapshot, by_pane, status, send, clear, delivery)
                    if ('delivery_error' not in updated and (notice := current.get('stall_notice'))
                            and updated.get('stall_notice') == notice):
                        _send_stall_notice(updated, notice, cap, snapshot, by_pane,
                                           fresh if fresh is not None else status, send, clear, delivery, request_send)
                    if current.get('reviewer_dialog') and updated.get('reviewer_dialog'):
                        _send_dialog_notice(updated, cap, snapshot, by_pane, fresh if fresh is not None else status,
                                            send, clear, delivery, request_send)
                    if current.get('reviewer_blocked') and updated.get('reviewer_blocked'):
                        _send_blocked_notice(updated, cap, snapshot, by_pane, fresh if fresh is not None else status,
                                             send, clear, delivery, request_send)
                    for field in NO_REQUEST_TAILS:
                        if (pending := current.get(field)) and updated.get(field) == pending:
                            _send_no_request_notice(field, updated, cap, snapshot, by_pane,
                                                    fresh if fresh is not None else status,
                                                    send, clear, delivery, request_send)
                if updated is not None and updated != current:
                    if not updated['seen_working']:
                        updated.pop('working_since', None)
                    updated.pop('wait_ticks', None)
                    updated.pop('retries', None)
                applied, merged = _apply_step(current, updated, snapshot, cap, by_pane, delivery)
            except Exception:  # one bad pane must not stop other reviews
                with _lock:
                    _release(key, delivery)
                continue
            if not applied:
                continue
            if reply_effect.get('auto_grant'):
                _audit_grant(merged, automatic=True)
            name = link['name']
            if 'verdict' in reply_effect or 'not_forwarded' in reply_effect:
                # B885: Tether asks the reviewer again after an approval of another commit. The log still shows it.
                approved, named = reply_effect.get('verdict') or (False, reply_effect['not_forwarded'])
                reviewer = by_pane[link['reviewer']]
                verdict = ('Approval not forwarded' if 'verdict' not in reply_effect else
                           'Approved review' if approved else 'Requested changes')
                audit.record('review.verdict', f'{verdict} for {name}', approved=approved,
                             actor={'source': 'server', 'pane': reviewer['id'], 'tab': reviewer.get('pane_name')},
                             worker=key[0], **({'commit': named[:12]} if named else {}))
            if updated is None:
                reason = link['lost_reason']
                print(f"review link removed: worker={key[0]} reviewer={link['reviewer']} name={name} reason={reason}",
                      file=sys.stderr, flush=True)
                notify(key[0], ('Review link lost', f'“{name}”: {reason}. Tether no longer reviews this tab.'))
            elif (error := updated.get('delivery_error')) and not current.get('delivery_error'):
                notify(error['pane'], _delivery_alert(updated, error['pane'], error['message']))
            elif (merged.get('paused') and not merged.get('pause_alert_pending')
                  and (not snapshot.get('paused') or 'alert' in reply_effect)):
                notify(key[0], _cap_alert(merged, *reply_effect.get('alert', ()),
                                       unreadable=updated.get('stale_unreadable', False)))
            elif merged.get('unreadable') and not snapshot.get('unreadable'):
                retry = ('Then answer in that tab, or let the agent end a turn that names the full hash '
                         'of a clean commit, to retry the review.')
                if reply_effect.get('unconfirmed_scope') == 'log':
                    message = ('Tether could not find the latest commit of that tab: the commit gate log no longer '
                               'reaches back to when the agent started, or Tether could not read it. Make a new '
                               'commit in the worktree you want reviewed.')
                elif reply_effect.get('unconfirmed_scope'):
                    message = ('Tether could not verify the latest Git commit attempt. '
                               'Enable the HEAD reflog in the worktree you want reviewed. '
                               'Make sure the Tether commit gate reads the final commit message. '
                               'Make a new commit there.')
                else:
                    message = ('Tether cannot read the commit in the folder of that tab, so it cannot tie the review '
                               'to a commit.')
                notify(key[0], ('Review needs you', f'“{name}”: {message} {retry}'))
            if updated is not None and updated.get('stalled') and updated['stalled'] != current.get('stalled'):
                reviewer = link['reviewer']
                print(f"review stalled: worker={key[0]} reviewer={reviewer} name={name}", file=sys.stderr, flush=True)
                stall_alerts[_link_id(updated)] = updated
        if alert is not None:
            for link in stall_alerts.values():
                try:
                    _send_stall_alert(link, notify)
                except Exception:
                    continue
        unavailable = {key for key, read in turn_reads.items() if read is None}
        with _lock:
            rows = _read()
            caps = [row for row in rows if _is_cap(row)]
            upgrade_alerts, deferred = _claim_upgrade_alerts(rows, by_pane, unavailable) if alert is not None else ([], False)
            # A fold can pause the cap outside a link step. Let any possible Mak restart settle before alerting.
            pause_alerts = [cap for cap in caps if alert is not None and 'restart' not in cap
                            and _cap_key(cap) not in unavailable and cap.pop('pause_alert_pending', False)]
            if deferred or upgrade_alerts or pause_alerts:
                _write(rows)
        for cap in pause_alerts:
            if cap.get('paused') is True:
                notify(cap['worker'], _cap_alert(cap))
        for key, upgrade_at, message in upgrade_alerts:
            # Success means the callback returned. Push delivery runs in a daemon thread and is not tracked here.
            if notify(key[0], message):
                with _lock:
                    stored_rows = _read()
                    stored = _cap_for(stored_rows, key)
                    if (stored is not None and stored.get('paused') == UPGRADE_PAUSE
                            and stored.get('upgrade_at') == upgrade_at):
                        stored['upgrade_alerted'] = True
                        _write(stored_rows)
        for cap in caps:
            if _cap_key(cap) in unavailable:
                continue
            try:
                current_status = fresh if fresh is not None else status
                _step_quiet_lost(cap, by_pane, current_status, turn_source, turn_reply, last_reply, scope)
                for send_pending in (_send_grant, _send_lost):
                    failed = send_pending(cap, by_pane, current_status, send, clear)
                    if failed is not None:
                        pane, error = failed
                        notify(pane, _delivery_alert(cap, pane, error))
                if (notice := _step_parent(cap, by_pane, status, send, clear)) is not None:
                    notify(*notice)
                _step_late(cap, by_pane, current_status, send, clear, review_reply, notify)
            except Exception:
                continue
    except Exception:  # disk and discovery errors must never stop the monitor
        return

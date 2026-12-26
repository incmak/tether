"""Verification receipts and review status summary (stdlib-only).

Separates Tether-verified signals (`tether_checked`: live git state, linked
review verdicts bound to commit hashes, and DEPLOYED.md match) from
self-reported agent signals (`agent_reported`: `Not checked:` declarations,
`Verified:` stamps with source, and recent test/lint/build/screenshot tool calls).
"""
from collections import OrderedDict
import os
import re
import subprocess
import threading
import time

try:
    from . import attention, command_auto, factory, helper_tabs, review_links, stamp
except ImportError:
    import attention
    import command_auto
    import factory
    import helper_tabs
    import review_links
    import stamp


PATH = '/mobile/api/verification'
MAX_PANES = 20
GIT_TTL = 30
HEAD_TTL = 5
GIT_TIMEOUT = 3
REQUEST_DEADLINE = 2.0
MAX_CACHE = 256
PREVIEW_LIMIT = 160
MAX_PROOF_TOOLS = 6

VERDICT_LABELS = {
    'approved': 'Approved',
    'approved_outdated': 'Outdated',
    'reviewing': 'Reviewing',
    'changes': 'Changes requested',
    'stalled': 'Stalled',
    'paused': 'Paused',
    'held': 'Held',
    'waiting': 'Waiting',
}

_STAMP_ITEM = re.compile(r'([a-z][a-z-]*)\(([^()\n]+)\)')
_PROOF_TOOL_RE = re.compile(
    r'\b(?:pytest|unittest|vitest|jest|mocha|cargo\s+test|go\s+test|'
    r'tests?|testing|lint(?:er|ing)?|eslint|ruff|flake8|mypy|pyright|'
    r'tsc|typecheck|build|vite|webpack|esbuild|screenshot|playwright|'
    r'verify|verification|surface_verifier)\b',
    re.I,
)

_cache_lock = threading.Lock()
_git_cache = OrderedDict()  # folder -> (monotonic_ts, info_dict)


def clear_cache():
    """Clear the bounded LRU git metadata cache."""
    with _cache_lock:
        _git_cache.clear()


def _clip(text, limit=PREVIEW_LIMIT):
    cleaned = ' '.join(str(text or '').split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit - 1].rstrip() + '…'


def _short(commit):
    if isinstance(commit, str) and commit.strip():
        return commit.strip()[:7]
    return None


def _pane_name(entry):
    if not isinstance(entry, dict):
        return ''
    return str(
        entry.get('pane_name')
        or entry.get('agent_name')
        or entry.get('label')
        or entry.get('id')
        or ''
    )


def _safe_status(status_of, entry):
    if not callable(status_of) or not isinstance(entry, dict):
        return None
    try:
        value = status_of(entry)
    except Exception:
        return None
    if isinstance(value, dict):
        state = value.get('state')
        return state if isinstance(state, str) else None
    return value if isinstance(value, str) else None


def _verdict_for(link, reviewer_state, head_commit=None):
    if link.get('stalled'):
        return 'stalled'
    if link.get('awaiting'):
        return 'reviewing'
    if link.get('paused'):
        return 'paused'
    if link.get('held'):
        return 'held'
    approved_commit = link.get('approved_commit')
    if approved_commit:
        target = head_commit or link.get('review_commit')
        if target and not command_auto._commits_match(approved_commit, target):
            return 'approved_outdated'
        return 'approved'
    rounds = link.get('rounds')
    if link.get('escalated') or (isinstance(rounds, int) and rounds > 0 and not approved_commit):
        return 'changes'
    return 'waiting'


def _aggregate_counts(verdicts):
    total = len(verdicts)
    approved = verdicts.count('approved')
    outdated = verdicts.count('approved_outdated')
    reviewing = verdicts.count('reviewing')
    changes = verdicts.count('changes')
    stalled = verdicts.count('stalled')
    paused = verdicts.count('paused')
    if stalled > 0:
        status, label = 'stalled', 'Review stalled'
    elif changes > 0:
        status = 'changes'
        label = 'Changes requested' if changes == 1 else f'{changes} changes requested'
    elif outdated > 0:
        status, label = 'outdated', 'Review outdated'
    elif reviewing > 0:
        status, label = 'reviewing', f'{reviewing} reviewing'
    elif approved == total and total > 0:
        status, label = 'approved', f'{approved}/{total} approved'
    elif approved > 0:
        status, label = 'partial', f'{approved}/{total} approved'
    elif paused > 0:
        status, label = 'paused', 'Reviews paused'
    else:
        status, label = 'waiting', f'{total} linked'
    return {
        'total': total,
        'approved': approved,
        'outdated': outdated,
        'reviewing': reviewing,
        'changes': changes,
        'stalled': stalled,
        'paused': paused,
        'status': status,
        'label': label,
    }


def _reviews_gate(summary):
    if not summary or summary['total'] == 0:
        return 'none', 'No reviewers'
    status = summary['status']
    if status == 'approved':
        return 'all_approved', summary['label']
    if status == 'waiting':
        return 'none', summary['label']
    return status, summary['label']


def review_summary_for_listing(entries, *, threads, status_of=None):
    """Non-blocking review summary per worker pane for `/mobile/api/sessions`.

    Performs zero git calls and zero blocking I/O.
    """
    grouped = review_links.worker_reviews(threads)
    if not grouped:
        return {}
    entry_by_id = {}
    for entry in entries or ():
        if isinstance(entry, dict) and isinstance(entry.get('id'), str):
            entry_by_id[entry['id']] = entry

    result = {}
    for worker_pane, links in grouped.items():
        if not links:
            continue
        reviewers = []
        verdicts = []
        for link in links:
            rev_pane = link.get('reviewer') or ''
            rev_entry = entry_by_id.get(rev_pane)
            rev_state = _safe_status(status_of, rev_entry) if rev_entry is not None else None
            verdict = _verdict_for(link, rev_state)
            verdicts.append(verdict)
            name = (_pane_name(rev_entry) if rev_entry else '') or link.get('name') or rev_pane
            preview_raw = link.get('stalled_preview') or link.get('delivery_error') or ''
            short_commit = _short(link.get('approved_commit') or link.get('review_commit'))
            label = f'Approved at {short_commit}' if verdict == 'approved' and short_commit else VERDICT_LABELS[verdict]
            reviewers.append({
                'pane': rev_pane,
                'name': name,
                'agent': (rev_entry.get('agent') if rev_entry else '') or 'unknown',
                'verdict': verdict,
                'label': label,
                'commit': short_commit,
                'preview': _clip(preview_raw),
            })
        agg = _aggregate_counts(verdicts)
        agg['reviewers'] = reviewers
        result[worker_pane] = agg
    return result


def _git_env():
    return {**os.environ, 'GIT_OPTIONAL_LOCKS': '0'}


def _time_left(deadline):
    if deadline is None:
        return GIT_TIMEOUT
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    return min(GIT_TIMEOUT, remaining)


def _count_dirty_porcelain_z(output):
    """Count dirty entries from `git status --porcelain=v1 -uno -z` output."""
    if not output:
        return 0
    tokens = output.split('\0')
    count = 0
    idx = 0
    length = len(tokens)
    while idx < length:
        token = tokens[idx]
        if not token:
            idx += 1
            continue
        count += 1
        if len(token) >= 2 and (token[0] in ('R', 'C') or token[1] in ('R', 'C')):
            idx += 2
        else:
            idx += 1
    return count


def _run_git(folder, args, run, deadline):
    timeout = _time_left(deadline)
    if timeout is None:
        return None
    try:
        proc = run(
            ['git', '-C', folder, *args],
            capture_output=True,
            text=True,
            errors='replace',
            timeout=timeout,
            env=_git_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if getattr(proc, 'returncode', 1) != 0:
        return None
    return proc.stdout if isinstance(proc.stdout, str) else ''


def _git_info(folder, run=subprocess.run, deadline=None):
    """Read bounded, cached git info for `folder`. Never caches partial/failed results.

    Re-reads `rev-parse HEAD` after `HEAD_TTL` seconds while keeping full
    `log`/`status` metadata cached for `GIT_TTL` when HEAD is unchanged.
    """
    if not isinstance(folder, str) or not folder.strip():
        return None
    now = time.monotonic()
    with _cache_lock:
        cached = _git_cache.get(folder)
        if cached is not None:
            ts, head_ts, info = cached
            if now - head_ts < HEAD_TTL and now - ts < GIT_TTL:
                _git_cache.move_to_end(folder)
                return info
            cached_ts, cached_info = ts, info
        else:
            cached_ts, cached_info = None, None

    if cached_info is not None and now - cached_ts < GIT_TTL:
        fresh_head = _run_git(folder, ['rev-parse', 'HEAD'], run, deadline)
        if fresh_head is None:
            with _cache_lock:
                _git_cache.pop(folder, None)
            return None
        fresh_head = fresh_head.strip() or None
        if fresh_head and fresh_head == cached_info['head_commit']:
            with _cache_lock:
                _git_cache[folder] = (cached_ts, time.monotonic(), cached_info)
                _git_cache.move_to_end(folder)
            return cached_info
        head_commit = fresh_head
    else:
        head_commit = None

    repo_root = _run_git(folder, ['rev-parse', '--show-toplevel'], run, deadline)
    if repo_root is None:
        return None
    repo_root = repo_root.strip() or None

    if head_commit is None:
        head_commit = _run_git(folder, ['rev-parse', 'HEAD'], run, deadline)
        if head_commit is None:
            return None
        head_commit = head_commit.strip() or None

    head_message = _run_git(folder, ['log', '-1', '--format=%B'], run, deadline)
    if head_message is None:
        return None

    status_out = _run_git(folder, ['status', '--porcelain=v1', '-uno', '-z'], run, deadline)
    if status_out is None:
        return None

    dirty_files = _count_dirty_porcelain_z(status_out)
    working_tree = 'dirty' if dirty_files > 0 else 'clean'

    info = {
        'repo_root': repo_root,
        'head_commit': head_commit,
        'head_short': _short(head_commit),
        'head_message': head_message,
        'working_tree': working_tree,
        'dirty_files': dirty_files,
    }
    stored_ts = time.monotonic()
    with _cache_lock:
        _git_cache[folder] = (stored_ts, stored_ts, info)
        _git_cache.move_to_end(folder)
        while len(_git_cache) > MAX_CACHE:
            _git_cache.popitem(last=False)
    return info


def _parse_verified_stamp(text, source='none'):
    if not isinstance(text, str) or not text:
        return {'present': False, 'positive': False, 'raw': None, 'items': [], 'source': 'none'}
    normalized = text.replace('\r\n', '\n').replace('\r', '\n')
    found = stamp.FOUND.findall(normalized)
    if not found:
        return {'present': False, 'positive': False, 'raw': None, 'items': [], 'source': 'none'}
    raw = re.sub(r'\s+', ' ', found[-1]).strip()
    items = [{'kind': kind, 'detail': detail.strip()} for kind, detail in _STAMP_ITEM.findall(raw)]
    positive = command_auto.has_positive_verified(normalized)
    return {'present': True, 'positive': positive, 'raw': raw, 'items': items, 'source': source}


def _match_deploy(head_commit, deployed_lines):
    if not head_commit or not deployed_lines:
        return {'deployed': False, 'commit': None, 'line': None}
    for entry in deployed_lines:
        if isinstance(entry, dict):
            dep_commit = entry.get('commit')
            if isinstance(dep_commit, str) and dep_commit.strip() and command_auto._commits_match(head_commit, dep_commit):
                text = entry.get('text')
                return {
                    'deployed': True,
                    'commit': _short(dep_commit),
                    'line': text.strip() if isinstance(text, str) else '',
                }
            continue
        if not isinstance(entry, str):
            continue
        dep_commit = command_auto._extract_deploy_commit(entry)
        if dep_commit and command_auto._commits_match(head_commit, dep_commit):
            return {
                'deployed': True,
                'commit': _short(dep_commit),
                'line': entry.strip(),
            }
    return {'deployed': False, 'commit': None, 'line': None}


def _extract_proof_tools(entry, readers):
    if not readers or not isinstance(entry, dict):
        return []
    try:
        tools = factory.recent_tools(entry, readers)
    except Exception:
        return []
    matched = []
    for tool in tools or ():
        if not isinstance(tool, dict):
            continue
        haystack = f"{tool.get('name') or ''} {tool.get('title') or ''}"
        if _PROOF_TOOL_RE.search(haystack):
            matched.append({
                'name': tool.get('name') or 'Tool',
                'title': _clip(tool.get('title') or '', 120),
                'at': tool.get('at'),
                'error': bool(tool.get('error')),
                'done': bool(tool.get('done')),
            })
    return matched[-MAX_PROOF_TOOLS:]


def _safe_call(fn, entry):
    if not callable(fn):
        return None
    try:
        return fn(entry)
    except Exception:
        return None


def build(
    entries,
    *,
    panes=None,
    status_of,
    folder_of,
    last_reply_of=None,
    readers=None,
    deployed_lines=None,
    run=subprocess.run,
):
    """Build detailed verification receipts for up to `MAX_PANES` panes."""
    entry_list = [e for e in (entries or ()) if isinstance(e, dict) and isinstance(e.get('id'), str)]
    entry_by_id = {e['id']: e for e in entry_list}
    threads = {e['id']: helper_tabs._thread(e) for e in entry_list}

    if panes is not None:
        wanted = []
        seen = set()
        for pane in panes:
            if pane in entry_by_id and pane not in seen:
                seen.add(pane)
                wanted.append(entry_by_id[pane])
                if len(wanted) >= MAX_PANES:
                    break
    else:
        wanted = entry_list[:MAX_PANES]

    grouped_reviews = review_links.worker_reviews(threads)
    deadline = time.monotonic() + REQUEST_DEADLINE
    folder_cache = {}
    receipts = {}

    for entry in wanted:
        pane = entry['id']
        folder = _safe_call(folder_of, entry)
        git = None
        if isinstance(folder, str) and folder.strip():
            if folder not in folder_cache:
                folder_cache[folder] = _git_info(folder, run=run, deadline=deadline)
            git = folder_cache[folder]

        head_commit = git['head_commit'] if git else None
        head_short = git['head_short'] if git else None
        head_message = git['head_message'] if git else ''
        working_tree = git['working_tree'] if git else 'unknown'
        dirty_files = git['dirty_files'] if git else 0

        links = grouped_reviews.get(pane) or []
        reviews = []
        verdicts = []
        for link in links:
            rev_pane = link.get('reviewer') or ''
            rev_entry = entry_by_id.get(rev_pane)
            rev_state = _safe_status(status_of, rev_entry) if rev_entry is not None else None
            verdict = _verdict_for(link, rev_state, head_commit=head_commit)
            verdicts.append(verdict)
            name = (_pane_name(rev_entry) if rev_entry else '') or link.get('name') or rev_pane
            preview_raw = link.get('stalled_preview') or link.get('delivery_error') or ''
            if verdict == 'approved' and not head_commit:
                label = 'Approved (HEAD unknown)'
                if not preview_raw:
                    preview_raw = 'HEAD unavailable to verify'
            else:
                label = VERDICT_LABELS[verdict]
            reviews.append({
                'reviewer_pane': rev_pane,
                'name': name,
                'agent': (rev_entry.get('agent') if rev_entry else '') or 'unknown',
                'verdict': verdict,
                'label': label,
                'commit': _short(link.get('approved_commit') or link.get('review_commit')),
                'head_commit': head_short if head_commit else '',
                'round': link.get('rounds'),
                'round_limit': link.get('round_limit', review_links.MAX_ROUNDS),
                'at': link.get('approved_at'),
                'preview': _clip(preview_raw),
                'live': rev_entry is not None,
            })

        agg = _aggregate_counts(verdicts) if verdicts else None
        reviews_gate, reviews_label = _reviews_gate(agg)
        if not head_commit and reviews_gate == 'all_approved':
            reviews_gate = 'unknown'
            reviews_label = "Can't confirm (git HEAD unavailable)"

        last_reply = _safe_call(last_reply_of, entry)
        last_reply_text = last_reply if isinstance(last_reply, str) else None
        not_checked = attention.not_checked_text(last_reply_text) if last_reply_text else None
        deploy_match = _match_deploy(head_commit, deployed_lines)

        verified_stamp = _parse_verified_stamp(head_message, source='commit')
        if not verified_stamp['present'] and last_reply_text:
            verified_stamp = _parse_verified_stamp(last_reply_text, source='last_reply')

        proof_tools = _extract_proof_tools(entry, readers)

        receipts[pane] = {
            'reviews': reviews,
            'tether_checked': {
                'head_commit': head_short,
                'working_tree': working_tree,
                'dirty_files': dirty_files,
                'reviews_gate': reviews_gate,
                'reviews_label': reviews_label,
                'deploy_match': deploy_match,
            },
            'agent_reported': {
                'not_checked': not_checked,
                'verified_stamp': verified_stamp,
                'proof_tools': proof_tools,
            },
        }

    return receipts


class NotCheckedCache:
    """Bounded in-memory cache of the latest conversation-bound `Not checked:` line per pane.

    Updated incrementally in `monitor_notices()` when a pane's transcript stat signature changes so
    `build_listing()` stays O(1) with zero transcript reads.
    """

    def __init__(self, max_entries=MAX_CACHE):
        self.max_entries = max_entries
        self._lock = threading.Lock()
        self._items = OrderedDict()  # pane_id -> (sig, thread, text)

    def observe(self, entries, last_reply_of, *, max_reads=8):
        if not callable(last_reply_of):
            return
        reads = 0
        live = set()
        for entry in entries or ():
            if not isinstance(entry, dict):
                continue
            pane = entry.get('id')
            if not isinstance(pane, str) or not pane:
                continue
            live.add(pane)
            if entry.get('agent') not in ('claude', 'codex', 'antigravity') or entry.get('sleeping'):
                continue
            path = entry.get('transcript')
            if not isinstance(path, str) or not path:
                continue
            thread = helper_tabs._thread(entry)
            if not thread:
                continue
            try:
                info = os.stat(path)
            except OSError:
                continue
            sig = (info.st_ino, info.st_size, info.st_mtime_ns)
            with self._lock:
                cached = self._items.get(pane)
                if cached and cached[0] == sig and cached[1] == thread:
                    self._items.move_to_end(pane)
                    continue
            if reads >= max_reads:
                continue
            reads += 1
            reply = _safe_call(last_reply_of, entry)
            text = attention.not_checked_text(reply) if isinstance(reply, str) and reply else None
            with self._lock:
                self._items[pane] = (sig, thread, text or '')
                self._items.move_to_end(pane)
                while len(self._items) > self.max_entries:
                    self._items.popitem(last=False)
        with self._lock:
            stale = [pane for pane in self._items if pane not in live]
            for pane in stale:
                del self._items[pane]

    def for_pane(self, pane, thread):
        if not pane or not thread:
            return None
        with self._lock:
            cached = self._items.get(pane)
        if not cached or cached[1] != thread or not cached[2]:
            return None
        return cached[2]


NOT_CHECKED = NotCheckedCache()

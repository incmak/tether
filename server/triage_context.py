"""Read-only context enrichment for the Tether triage surface (B1709-safe).

Adds per-pane lineage, repository/worktree blast radius, cached git shortstat,
and conservative lossless batch keys for human-clicked approval actions.
Never executes writes, never auto-answers prompts, and never batches
Antigravity/showWhole, truncated, oversized, or cross-repository approvals.
"""
from collections import OrderedDict
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time

PATH = '/mobile/api/triage-context'
MAX_PANES = 30
MAX_STATUS_SCAN = 80
MAX_CACHE_ENTRIES = 256
MAX_BATCH_TEXT = 4000
DIFF_TTL = 30
GIT_TIMEOUT = 3
REQUEST_DEADLINE = 2.0

EXTERNAL_CMD = re.compile(
    r'\b(git\s+push|rm\s+-rf|deploy|kubectl|terraform|docker\s+push|systemctl|'
    r'curl|ssh|scp|DROP\s+TABLE|DELETE\s+FROM|npm\s+publish|twine|gh\s+pr\s+merge)\b',
    re.IGNORECASE,
)

_FILES_RE = re.compile(r'(\d+)\s+files?\s+changed')
_INS_RE = re.compile(r'(\d+)\s+insertions?\(\+\)')
_DEL_RE = re.compile(r'(\d+)\s+deletions?\(-\)')
_YES_RE = re.compile(r'^(yes|allow|approve|ok|proceed|confirm|run|accept)\b', re.IGNORECASE)

_diff_cache = OrderedDict()
_wt_cache = OrderedDict()
_diff_lock = threading.Lock()


def _collapse(value):
    if not isinstance(value, str):
        return ''
    return ' '.join(value.split())


def _raw_str(value):
    return value if isinstance(value, str) else ''


def _cache_get(cache, key, ts):
    with _diff_lock:
        cached = cache.get(key)
        if cached is not None and ts - cached[0] < DIFF_TTL:
            cache.move_to_end(key)
            return cached[1], True
    return None, False


def _cache_get_stale(cache, key):
    with _diff_lock:
        cached = cache.get(key)
        if cached is not None:
            cache.move_to_end(key)
            return cached[1], True
    return None, False


def _cache_put(cache, key, ts, value):
    with _diff_lock:
        cache[key] = (ts, value)
        cache.move_to_end(key)
        while len(cache) > MAX_CACHE_ENTRIES:
            cache.popitem(last=False)


def _remaining_timeout(deadline):
    if deadline is None:
        return GIT_TIMEOUT
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return 0.0
    return min(GIT_TIMEOUT, remaining)


def _git_run(folder, args, run=subprocess.run, timeout=GIT_TIMEOUT):
    """Run a read-only git command with GIT_OPTIONAL_LOCKS=0 and bounded timeout."""
    if not folder or timeout <= 0:
        return None
    try:
        done = run(
            ['git', '-C', str(folder), *args],
            capture_output=True,
            text=True,
            timeout=min(GIT_TIMEOUT, timeout),
            env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0'},
        )
        if done.returncode == 0:
            return done.stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _format_shortstat(stdout):
    text = (stdout or '').strip()
    if not text:
        return ''
    files_match = _FILES_RE.search(text)
    if not files_match:
        return ''
    count = int(files_match.group(1))
    if count <= 0:
        return ''
    ins_match = _INS_RE.search(text)
    del_match = _DEL_RE.search(text)
    parts = [f'{count} {"file" if count == 1 else "files"}']
    deltas = []
    if ins_match:
        deltas.append(f'+{int(ins_match.group(1))}')
    if del_match:
        deltas.append(f'\u2212{int(del_match.group(1))}')
    if deltas:
        parts.append(' '.join(deltas))
    return ' \u00b7 '.join(parts)


def diff_stat(folder, run=subprocess.run, *, now=None, deadline=None):
    """Return compact git diff --shortstat string cached per folder for DIFF_TTL seconds."""
    if not folder:
        return ''
    key = str(folder)
    ts = time.monotonic() if now is None else now
    value, hit = _cache_get(_diff_cache, key, ts)
    if hit:
        return value
    timeout = _remaining_timeout(deadline)
    if timeout <= 0:
        stale, has_stale = _cache_get_stale(_diff_cache, key)
        return stale if has_stale else ''
    stdout = _git_run(key, ['diff', '--shortstat'], run=run, timeout=timeout)
    formatted = _format_shortstat(stdout) if stdout is not None else ''
    _cache_put(_diff_cache, key, ts, formatted)
    return formatted


def _repo_and_worktree(folder, run=subprocess.run, *, now=None, deadline=None):
    """Return (repo_root, is_worktree, worktree_branch) cached per folder for DIFF_TTL seconds."""
    if not folder:
        return None, False, ''
    key = str(folder)
    ts = time.monotonic() if now is None else now
    value, hit = _cache_get(_wt_cache, key, ts)
    if hit:
        return value
    timeout = _remaining_timeout(deadline)
    if timeout <= 0:
        stale, has_stale = _cache_get_stale(_wt_cache, key)
        return stale if has_stale else (None, False, '')
    shown = _git_run(
        key,
        ['rev-parse', '--path-format=absolute', '--git-dir', '--git-common-dir'],
        run=run,
        timeout=timeout,
    )
    repo_root = None
    is_worktree = False
    branch = ''
    lines = [line.strip() for line in (shown or '').splitlines() if line.strip()]
    if len(lines) >= 2:
        git_dir, common_dir = lines[0], lines[1]
        common_path = Path(common_dir)
        repo_root = str(common_path.parent if common_path.name == '.git' else common_path)
        is_worktree = git_dir != common_dir
        if is_worktree:
            branch_timeout = _remaining_timeout(deadline)
            if branch_timeout > 0:
                branch_out = _git_run(
                    key,
                    ['symbolic-ref', '--short', '-q', 'HEAD'],
                    run=run,
                    timeout=branch_timeout,
                )
                branch = (branch_out or '').strip()
    elif len(lines) == 1:
        common_path = Path(lines[0])
        repo_root = str(common_path.parent if common_path.name == '.git' else common_path)
    result = (repo_root, is_worktree, branch)
    _cache_put(_wt_cache, key, ts, result)
    return result


def _canonical_options(options):
    if not isinstance(options, (list, tuple)):
        return []
    out = []
    for opt in options:
        if isinstance(opt, dict):
            item = {
                'id': opt.get('id'),
                'text': opt.get('text'),
                'detail': opt.get('detail'),
                'kind': opt.get('kind'),
            }
            if 'label' in opt and opt.get('text') is None:
                item['label'] = opt.get('label')
            out.append(item)
        elif isinstance(opt, str):
            out.append({'id': None, 'text': opt, 'detail': None, 'kind': None})
    return out


def _has_yes_option(options):
    if not isinstance(options, (list, tuple)) or not options:
        return False
    for opt in options:
        if isinstance(opt, dict):
            kind = str(opt.get('kind') or opt.get('action') or '').strip().lower()
            if kind in ('yes', 'allow', 'approve'):
                return True
            label = str(opt.get('label') or opt.get('text') or opt.get('title') or '').strip()
            if label and _YES_RE.search(label):
                return True
        elif isinstance(opt, str):
            if _YES_RE.search(opt.strip()):
                return True
    return False


def canonical_batch_key(entry, info, repo_root, folder=None):
    """Compute a conservative, lossless batch key for an identical approval in the same repo.

    Returns (None, '', '') unless all safety checks pass.
    """
    if not isinstance(info, dict) or info.get('state') != 'Approval':
        return None, '', ''
    approval = info.get('approval')
    if not isinstance(approval, dict):
        return None, '', ''
    if approval.get('actionable') is not True:
        return None, '', ''
    approval_id = approval.get('id')
    if not isinstance(approval_id, str) or not approval_id.strip():
        return None, '', ''
    if approval.get('showWhole'):
        return None, '', ''
    if not isinstance(repo_root, str) or not repo_root.strip():
        return None, '', ''
    if approval.get('truncated'):
        return None, '', ''
    tool = _raw_str(approval.get('tool'))
    command = _raw_str(approval.get('command'))
    text = _raw_str(approval.get('text'))
    full_text = '\n'.join(part for part in (tool, command, text) if part and part.strip())
    if not full_text.strip():
        return None, '', ''
    if len(full_text) > MAX_BATCH_TEXT:
        return None, '', ''
    options = approval.get('options')
    if not _has_yes_option(options):
        return None, '', ''
    canon_options = _canonical_options(options)
    canonical = json.dumps(
        {
            'repo_root': repo_root,
            'tool': tool,
            'command': command,
            'text': text,
            'options': canon_options,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    digest = hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:24]
    short_text = _collapse(command or text or tool)
    if len(short_text) > 60:
        short_text = short_text[:59].rstrip() + '\u2026'
    label = f'{Path(repo_root).name}: {short_text}'
    return digest, label, full_text


def _prompt_text(info):
    if not isinstance(info, dict):
        return ''
    parts = []
    for key in ('approval', 'attention'):
        card = info.get(key)
        if isinstance(card, dict):
            for field in ('tool', 'command', 'text'):
                val = card.get(field)
                if isinstance(val, str) and val.strip():
                    parts.append(val)
    return '\n'.join(parts)


def _pane_name(entry):
    return entry.get('pane_name') or entry.get('agent_name') or entry.get('label') or entry['id']


def _mission_of(entry, by_id, groups_of, helper_fields=None):
    hf = (helper_fields or {}).get(entry.get('id'))
    if not isinstance(hf, dict):
        hf = {}
    for ref_key in ('owner', 'parent'):
        ref = entry.get(ref_key) or hf.get(ref_key)
        if isinstance(ref, str) and ref in by_id:
            return _pane_name(by_id[ref])
    task = entry.get('task') or hf.get('task')
    if isinstance(task, str) and task.strip():
        return task.strip()
    if callable(groups_of):
        group = groups_of(entry)
        if isinstance(group, str) and group.strip():
            return group.strip()
    session = entry.get('tmux_session') or entry.get('session_name')
    if isinstance(session, str) and session.strip():
        return session.strip()
    return ''


def _is_eligible_entry(entry):
    if not isinstance(entry, dict) or not entry.get('id'):
        return False
    if entry.get('sleeping') or entry.get('status') == 'sleeping' or entry.get('state') == 'sleeping':
        return False
    agent = entry.get('agent')
    if isinstance(agent, str) and agent.lower() in ('shell', 'bash', 'none'):
        return False
    return True


def _needs_triage(entry, info):
    state = info.get('state') if isinstance(info, dict) else None
    if state in ('Approval', 'Input needed'):
        return True
    if entry.get('ask') or entry.get('has_ask'):
        return True
    return False


_BLAST_LABELS = {
    'external': 'External',
    'worktree': 'Worktree',
    'shared_checkout': 'Main checkout',
    'unknown': 'Unknown',
}


def build(
    entries,
    *,
    panes=None,
    status_of,
    folder_of,
    groups_of=None,
    collision_of=None,
    helper_fields=None,
    run=subprocess.run,
):
    """Build per-pane triage context pack for waiting or explicitly requested panes."""
    deadline = time.monotonic() + REQUEST_DEADLINE
    by_id = {entry['id']: entry for entry in entries if isinstance(entry, dict) and entry.get('id')}
    info_cache = {}
    folder_meta_cache = {}
    folder_diff_cache = {}

    def get_info(entry):
        pane_id = entry['id']
        if pane_id not in info_cache:
            info_cache[pane_id] = status_of(entry) or {}
        return info_cache[pane_id]

    if panes is not None:
        wanted = set(panes)
        targets = [entry for entry in entries if entry.get('id') in wanted]
    else:
        targets = []
        scanned = 0
        for entry in entries:
            if not _is_eligible_entry(entry):
                continue
            if scanned >= MAX_STATUS_SCAN:
                break
            scanned += 1
            if _needs_triage(entry, get_info(entry)):
                targets.append(entry)

    out = {}
    for entry in targets[:MAX_PANES]:
        pane_id = entry['id']
        info = get_info(entry)
        folder = folder_of(entry) if callable(folder_of) else None
        repo_root = None
        is_worktree = False
        worktree_branch = ''
        stat = ''
        if folder:
            fkey = str(folder)
            if fkey not in folder_meta_cache:
                folder_meta_cache[fkey] = _repo_and_worktree(fkey, run=run, deadline=deadline)
            repo_root, is_worktree, worktree_branch = folder_meta_cache[fkey]
            if fkey not in folder_diff_cache:
                folder_diff_cache[fkey] = diff_stat(fkey, run=run, deadline=deadline)
            stat = folder_diff_cache[fkey]
        prompt_text = _prompt_text(info)
        if prompt_text and EXTERNAL_CMD.search(prompt_text):
            blast_radius = 'external'
        elif entry.get('worktree') or is_worktree:
            blast_radius = 'worktree'
        elif repo_root:
            blast_radius = 'shared_checkout'
        else:
            blast_radius = 'unknown'
        approval = info.get('approval') if isinstance(info, dict) else None
        approval_id = (
            approval.get('id')
            if isinstance(info, dict) and info.get('state') == 'Approval' and isinstance(approval, dict)
            else None
        )
        hold_epoch = info.get('holdEpoch') if isinstance(info, dict) and info.get('holdEpoch') is not None else entry.get('holdEpoch')
        batch_key, batch_label, batch_full_text = canonical_batch_key(entry, info, repo_root, folder=folder)
        out[pane_id] = {
            'pane': pane_id,
            'thread': entry.get('thread'),
            'hold_epoch': hold_epoch,
            'approval_id': approval_id,
            'mission': _mission_of(entry, by_id, groups_of, helper_fields=helper_fields),
            'slice': _pane_name(entry),
            'repo': Path(repo_root).name if repo_root else None,
            'repo_root': repo_root,
            'worktree': worktree_branch or entry.get('worktree') or '',
            'blast_radius': blast_radius,
            'blast_label': _BLAST_LABELS[blast_radius],
            'diff_stat': stat,
            'batch_key': batch_key,
            'batch_label': batch_label,
            'batch_full_text': batch_full_text,
            'collision': collision_of(pane_id) if callable(collision_of) else None,
        }
    return out

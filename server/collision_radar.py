"""Event-driven live file-collision radar for concurrent Tether agent tabs.

Detects when two or more live, non-sleeping, non-advisor/reviewer agent tabs touch
the same tracked files inside the same git repository:

1. Signal 1 (zero subprocesses): tail-reads each tab's transcript via
   `factory.tail_records()` with an LRU cache keyed by `(st_ino, st_size, st_mtime_ns)`
   and extracts edited file paths across Claude, Codex, and Antigravity.
2. Signal 2 (bounded git check): runs `git -C <folder> status --porcelain=v1 -uno`
   with `GIT_OPTIONAL_LOCKS=0` and `timeout=GIT_TIMEOUT` for at most
   `MAX_GIT_CHECKS` uncached folders per tick (`DIRTY_TTL = 45s`).

Observe-only: never kills, reprompts, or deletes anything. Writes its cache file
atomically (`0o600`) only when the collision payload changes.
"""
from collections import OrderedDict
import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time
import unicodedata

import paths

PATH = '/mobile/api/collisions'

ACTIVE_WINDOW = 30 * 60   # 30 minutes
DIRTY_TTL = 45            # seconds per folder
REPO_TTL = 300            # seconds per folder toplevel cache
MAX_GIT_CHECKS = 8        # max uncached git checks per observe() tick
GIT_TIMEOUT = 3           # seconds
TICK_BUDGET = 2.0         # total wall-clock seconds for all git calls per tick
CACHE_FRESH = 180         # seconds for prompt_lines
HEARTBEAT = 60            # seconds between keepalive writes for active collisions
MAX_TAIL_CACHE = 256
MAX_DIRTY_CACHE = 256
AGENTS = ('claude', 'codex', 'antigravity')
IGNORED_PREFIXES = (
    '.git/',
    'server/.work-notes/',
    'node_modules/',
    'ui/dist/',
    '__pycache__/',
)

CLAUDE_EDIT_TOOLS = frozenset({'Edit', 'Write', 'MultiEdit', 'NotebookEdit'})
CODEX_EDIT_TOOLS = frozenset({'Edit', 'Write', 'edit_file', 'write_file'})
CODEX_EXEC_TOOLS = frozenset({'exec', 'exec_command', 'shell'})
AGY_EDIT_TOOLS = frozenset({
    'write_to_file',
    'replace_file_content',
    'multi_replace_file_content',
    'Edit',
    'Write',
    'edit_file',
})

APPLY_PATCH_RE = re.compile(
    r'(?:^|\\n|["\'`])\*\*\* (?:Update|Add|Delete) File:[ \t]*(.+?)(?=\\r|\\n|[\r\n]|$)',
    re.MULTILINE,
)


def cache_path():
    return paths.CACHE / 'collisions.json'


def _git_env():
    return {**os.environ, 'GIT_OPTIONAL_LOCKS': '0'}


def _parse_timestamp(value):
    """Parse an ISO-8601 string or epoch number into Unix seconds, or None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value / 1000.0 if value > 1e12 else float(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        if text.endswith('Z'):
            text = text[:-1] + '+00:00'
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except ValueError:
        return None


def _parse_json_obj(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _extract_patch_paths(raw):
    """Extract file paths from Codex apply_patch string or dict payloads."""
    found = []
    if isinstance(raw, str):
        for match in APPLY_PATCH_RE.finditer(raw):
            candidate = match.group(1).strip()
            if candidate:
                found.append(candidate)
        return found
    if isinstance(raw, dict):
        for key in ('patch', 'input', 'arguments', 'command', 'cmd', 'text', 'content'):
            value = raw.get(key)
            if isinstance(value, str):
                found.extend(_extract_patch_paths(value))
            elif isinstance(value, (list, tuple)):
                for item in value:
                    if isinstance(item, str):
                        found.extend(_extract_patch_paths(item))
    return found


def _extract_from_tool(agent, name, args):
    """Return list of raw path strings from one tool call."""
    if not isinstance(name, str) or not name:
        return []
    found = []
    if agent == 'claude':
        if name in CLAUDE_EDIT_TOOLS:
            obj = _parse_json_obj(args)
            if obj:
                for key in ('file_path', 'path'):
                    value = obj.get(key)
                    if isinstance(value, str) and value.strip():
                        found.append(value.strip())
                        break
    elif agent == 'codex':
        leaf = name.rsplit('.', 1)[-1]
        if leaf == 'apply_patch' or leaf in CODEX_EXEC_TOOLS:
            found.extend(_extract_patch_paths(args))
            if not found:
                obj = _parse_json_obj(args)
                if obj:
                    found.extend(_extract_patch_paths(obj))
        elif leaf in CODEX_EDIT_TOOLS:
            obj = _parse_json_obj(args)
            if obj:
                for key in ('file_path', 'path'):
                    value = obj.get(key)
                    if isinstance(value, str) and value.strip():
                        found.append(value.strip())
                        break
    elif agent == 'antigravity':
        if name in AGY_EDIT_TOOLS:
            obj = _parse_json_obj(args)
            if obj:
                for key in ('TargetFile', 'AbsolutePath', 'file_path', 'path'):
                    value = obj.get(key)
                    if isinstance(value, str) and value.strip():
                        found.append(value.strip())
                        break
    return found


def _extract_record_edits(agent, record):
    """Extract (raw_path, epoch_or_None) tuples from one parsed JSONL record."""
    if not isinstance(record, dict):
        return []
    epoch = _parse_timestamp(record.get('timestamp'))
    found = []

    if agent == 'claude':
        if record.get('type') != 'assistant':
            return []
        message = record.get('message')
        content = message.get('content') if isinstance(message, dict) else None
        if not isinstance(content, list):
            return []
        for item in content:
            if not isinstance(item, dict) or item.get('type') != 'tool_use':
                continue
            for path_str in _extract_from_tool('claude', item.get('name'), item.get('input')):
                found.append((path_str, epoch))
        return found

    if agent == 'codex':
        payload = record.get('payload')
        if isinstance(payload, dict):
            p_type = payload.get('type')
            if p_type in ('function_call', 'custom_tool_call', 'tool_call'):
                raw_args = payload.get('arguments')
                if raw_args is None:
                    raw_args = payload.get('input')
                for path_str in _extract_from_tool('codex', payload.get('name'), raw_args):
                    found.append((path_str, epoch))
            elif p_type == 'message' and isinstance(payload.get('content'), list):
                for item in payload['content']:
                    if isinstance(item, dict) and item.get('type') in ('tool_use', 'tool_call', 'function_call'):
                        raw_args = item.get('input')
                        if raw_args is None:
                            raw_args = item.get('arguments')
                        for path_str in _extract_from_tool('codex', item.get('name'), raw_args):
                            found.append((path_str, epoch))
        if isinstance(record.get('tool_calls'), list):
            for item in record['tool_calls']:
                if not isinstance(item, dict):
                    continue
                fn = item.get('function') if isinstance(item.get('function'), dict) else item
                raw_args = fn.get('arguments')
                if raw_args is None:
                    raw_args = fn.get('input')
                for path_str in _extract_from_tool('codex', fn.get('name'), raw_args):
                    found.append((path_str, epoch))
        if record.get('type') in ('function_call', 'custom_tool_call', 'tool_call'):
            raw_args = record.get('arguments')
            if raw_args is None:
                raw_args = record.get('input')
            for path_str in _extract_from_tool('codex', record.get('name'), raw_args):
                found.append((path_str, epoch))
        return found

    if agent == 'antigravity':
        containers = []
        if isinstance(record.get('tool_calls'), list):
            containers.extend(record['tool_calls'])
        message = record.get('message')
        if isinstance(message, dict) and isinstance(message.get('tool_calls'), list):
            containers.extend(message['tool_calls'])
        if isinstance(record.get('content'), list):
            containers.extend(record['content'])
        if isinstance(message, dict) and isinstance(message.get('content'), list):
            containers.extend(message['content'])
        if isinstance(record.get('payload'), dict):
            payload = record['payload']
            containers.append(payload)
            if isinstance(payload.get('tool_calls'), list):
                containers.extend(payload['tool_calls'])
            if isinstance(payload.get('content'), list):
                containers.extend(payload['content'])
        if record.get('name'):
            containers.append(record)
        for item in containers:
            if not isinstance(item, dict):
                continue
            fn = item.get('function') if isinstance(item.get('function'), dict) else item
            name = fn.get('name') or item.get('tool_name') or item.get('name')
            raw_args = fn.get('arguments')
            if raw_args is None:
                raw_args = fn.get('args')
            if raw_args is None:
                raw_args = fn.get('input')
            if raw_args is None:
                raw_args = item.get('args')
            if raw_args is None:
                raw_args = item.get('input')
            for path_str in _extract_from_tool('antigravity', name, raw_args):
                found.append((path_str, epoch))
        return found

    return []


def _normalize_path(raw_path, resolve_base, toplevel, repo_root=None):
    """Resolve raw_path against resolve_base and express relative to toplevel (or repo_root)."""
    if not isinstance(raw_path, str):
        return None
    cleaned = raw_path.strip()
    if not cleaned:
        return None
    if cleaned.startswith('./'):
        cleaned = cleaned[2:]
    real_resolve = os.path.realpath(resolve_base) if resolve_base else ''
    real_toplevel = os.path.realpath(toplevel) if toplevel else ''
    real_repo = os.path.realpath(repo_root) if repo_root else ''
    if os.path.isabs(cleaned):
        real_target = os.path.realpath(cleaned)
    else:
        base = real_resolve or real_toplevel or real_repo
        if not base:
            return None
        real_target = os.path.realpath(os.path.join(base, cleaned))
    rel = None
    seen = set()
    for base in (real_toplevel, real_repo):
        if not base or base in seen:
            continue
        seen.add(base)
        try:
            candidate = os.path.relpath(real_target, base)
        except ValueError:
            continue
        if candidate not in ('', '.', '..') and not candidate.startswith('..' + os.sep):
            rel = candidate
            break
    if rel is None:
        return None
    rel = rel.replace(os.sep, '/')
    if rel.startswith('./'):
        rel = rel[2:]
    if any(rel.startswith(prefix) for prefix in IGNORED_PREFIXES):
        return None
    return rel


def _parse_porcelain_z_paths(output, toplevel, repo_root):
    """Parse `git status --porcelain=v1 -uno -z` stdout into normalized repo-relative paths."""
    found = set()
    tokens = (output or '').split('\x00')
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if len(entry) < 4:
            continue
        status_xy = entry[:2]
        dest = entry[3:]
        if 'R' in status_xy or 'C' in status_xy:
            if i < len(tokens):
                i += 1
        norm = _normalize_path(dest, toplevel, toplevel, repo_root)
        if norm:
            found.add(norm)
    return found


def _write_atomic(target, payload):
    target = Path(target)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix='.' + target.name + '-', dir=target.parent)
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(payload, handle, separators=(',', ':'))
        os.chmod(temp, 0o600)
        os.replace(temp, target)
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def _pane_state(entry, status):
    if callable(status):
        try:
            value = status(entry)
        except Exception:  # noqa: BLE001
            return str(entry.get('state') or '')
        if isinstance(value, dict):
            return str(value.get('state') or '')
        if isinstance(value, str):
            return value
        return str(entry.get('state') or '')
    pane_id = entry.get('id') or entry.get('pane')
    if isinstance(status, dict) and pane_id in status:
        value = status[pane_id]
        if isinstance(value, dict):
            return str(value.get('state') or '')
        if isinstance(value, str):
            return value
    return str(entry.get('state') or '')


def _remaining_timeout(deadline):
    if deadline is None:
        return GIT_TIMEOUT
    left = deadline - time.monotonic()
    if left <= 0:
        return None
    return min(GIT_TIMEOUT, left)


def _safe_repo(folder, run, deadline=None):
    import factory

    def wrapped(cmd, *args, **kwargs):
        left = _remaining_timeout(deadline)
        if left is None:
            raise subprocess.TimeoutExpired(cmd, 0)
        kwargs['env'] = _git_env()
        timeout = kwargs.get('timeout')
        kwargs['timeout'] = left if timeout is None else min(timeout, left)
        return run(cmd, *args, **kwargs)
    return factory.repository(folder, run=wrapped, deadline=deadline)


def _sanitize_text(value, limit):
    """Strip control/format/line-separator chars, replace newlines/backticks with spaces, truncate."""
    if value is None:
        return ''
    out = []
    for ch in str(value):
        if ch in ('\r', '\n', '\t', '`'):
            out.append(' ')
            continue
        if unicodedata.category(ch) in ('Cc', 'Cf', 'Zl', 'Zp'):
            continue
        out.append(ch)
    return ' '.join(''.join(out).split())[:limit]


_TOPLEVEL_UNKNOWN = object()


class CollisionRadar:
    """In-memory + lazily persisted live file-collision detector."""

    def __init__(self, store_path=None):
        self._store_path = Path(store_path) if store_path is not None else None
        self._lock = threading.Lock()
        self._tail_cache = OrderedDict()   # path -> (key, edits)
        self._dirty_cache = OrderedDict()  # folder -> (mono, set_of_rel_paths)
        self._repo_cache = OrderedDict()   # folder -> (mono, toplevel_or_None)
        self._at = 0
        self._collisions = []
        self._by_pane = {}
        self._saved_digest = None
        self._last_write = 0.0

    def _target_path(self):
        return self._store_path if self._store_path is not None else cache_path()

    def _transcript_edits(self, agent, path, folder, toplevel, repo_root, now):
        if not path:
            return set()
        try:
            info = os.stat(path)
        except (OSError, TypeError):
            return set()
        key = (info.st_ino, info.st_size, info.st_mtime_ns)
        with self._lock:
            cached = self._tail_cache.get(path)
            if cached and cached[0] == key:
                self._tail_cache.move_to_end(path)
                raw_edits = cached[1]
            else:
                raw_edits = None
        if raw_edits is None:
            import factory
            try:
                records = factory.tail_records(path)
            except OSError:
                return set()
            extracted = []
            for record in records:
                extracted.extend(_extract_record_edits(agent, record))
            raw_edits = extracted
            with self._lock:
                self._tail_cache[path] = (key, raw_edits)
                self._tail_cache.move_to_end(path)
                while len(self._tail_cache) > MAX_TAIL_CACHE:
                    self._tail_cache.popitem(last=False)
        cutoff = now - ACTIVE_WINDOW
        normalized = set()
        for raw_path, epoch in raw_edits:
            if epoch is not None and epoch < cutoff:
                continue
            norm = _normalize_path(raw_path, folder, toplevel, repo_root)
            if norm:
                normalized.add(norm)
        return normalized

    def _toplevel(self, folder, run, mono, deadline):
        with self._lock:
            cached = self._repo_cache.get(folder)
            if cached and (mono - cached[0]) < REPO_TTL:
                self._repo_cache.move_to_end(folder)
                return cached[1]
        left = _remaining_timeout(deadline)
        if left is None:
            return cached[1] if cached else _TOPLEVEL_UNKNOWN
        toplevel = None
        try:
            result = run(
                ['git', '-C', folder, 'rev-parse', '--path-format=absolute', '--show-toplevel'],
                capture_output=True,
                text=True,
                timeout=left,
                env=_git_env(),
            )
            if result.returncode == 0 and result.stdout.strip():
                toplevel = result.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return cached[1] if cached else _TOPLEVEL_UNKNOWN
        with self._lock:
            self._repo_cache[folder] = (mono, toplevel)
            self._repo_cache.move_to_end(folder)
            while len(self._repo_cache) > MAX_DIRTY_CACHE:
                self._repo_cache.popitem(last=False)
        return toplevel

    def _dirty_paths(self, folder, toplevel, repo_root, run, mono, budget, deadline):
        with self._lock:
            cached = self._dirty_cache.get(folder)
            if cached and (mono - cached[0]) < DIRTY_TTL:
                self._dirty_cache.move_to_end(folder)
                return cached[1], False
        if budget <= 0:
            return (cached[1] if cached else set()), False
        left = _remaining_timeout(deadline)
        if left is None:
            return (cached[1] if cached else set()), False
        found = set()
        try:
            result = run(
                ['git', '-C', folder, 'status', '--porcelain=v1', '-uno', '-z'],
                capture_output=True,
                text=True,
                timeout=left,
                env=_git_env(),
            )
            if result.returncode == 0:
                found = _parse_porcelain_z_paths(result.stdout, toplevel or folder, repo_root)
        except (OSError, subprocess.SubprocessError):
            found = cached[1] if cached else set()
        with self._lock:
            self._dirty_cache[folder] = (mono, found)
            self._dirty_cache.move_to_end(folder)
            while len(self._dirty_cache) > MAX_DIRTY_CACHE:
                self._dirty_cache.popitem(last=False)
        return found, True

    def observe(self, entries, folder_of, status=None, *, run=subprocess.run, now=None, mono=None):
        """Scan eligible panes, recompute collision groups, and persist on change or heartbeat."""
        now = time.time() if now is None else float(now)
        mono = time.monotonic() if mono is None else float(mono)
        budget = MAX_GIT_CHECKS
        deadline = time.monotonic() + TICK_BUDGET

        # First pass: collect eligible panes and count how many share each real checkout folder.
        eligible = []
        folder_counts = {}
        exclusivity_uncertain = False
        for entry in entries or ():
            if not isinstance(entry, dict):
                continue
            agent = entry.get('agent')
            if agent not in AGENTS:
                continue
            if entry.get('sleeping'):
                continue
            if entry.get('role') == 'advisor' or entry.get('helper') == 'reviewer':
                continue
            pane_id = entry.get('id') or entry.get('pane')
            if not pane_id:
                continue
            try:
                folder = folder_of(entry) if callable(folder_of) else entry.get('cwd')
            except Exception:  # noqa: BLE001
                folder = None
            if not isinstance(folder, str) or not folder.strip():
                continue
            real_folder = os.path.realpath(folder)
            toplevel = self._toplevel(folder, run, mono, deadline)
            if toplevel is _TOPLEVEL_UNKNOWN:
                exclusivity_uncertain = True
                toplevel = None
            checkout_key = os.path.realpath(toplevel) if toplevel else None
            if checkout_key:
                folder_counts[checkout_key] = folder_counts.get(checkout_key, 0) + 1
            eligible.append((entry, agent, pane_id, folder, real_folder, toplevel, checkout_key))

        # repo_root -> rel_path -> list of pane records
        by_repo = {}

        for entry, agent, pane_id, folder, real_folder, toplevel, checkout_key in eligible:
            repo_root = _safe_repo(folder, run, deadline=deadline)
            if not repo_root:
                continue
            effective_toplevel = toplevel or repo_root

            touched = set()
            touched.update(self._transcript_edits(agent, entry.get('transcript'), folder, effective_toplevel, repo_root, now))

            # Attribute dirty git files ONLY when checkout identity is confirmed for ALL eligible panes
            # AND exactly one eligible pane uses that resolved Git top-level.
            if not exclusivity_uncertain and checkout_key and folder_counts.get(checkout_key, 0) == 1:
                dirty, used_git = self._dirty_paths(folder, effective_toplevel, repo_root, run, mono, budget, deadline)
                if used_git:
                    budget -= 1
                touched.update(dirty)

            if not touched:
                continue

            record = {
                'pane': pane_id,
                'name': entry.get('pane_name') or entry.get('agent_name') or entry.get('label') or pane_id,
                'worktree': entry.get('worktree') or Path(effective_toplevel).name,
                'state': _pane_state(entry, status),
                'folder': folder,
                'real_folder': checkout_key or real_folder,
                'repo_root': repo_root,
                'files': touched,
            }
            repo_files = by_repo.setdefault(repo_root, {})
            for rel_path in touched:
                repo_files.setdefault(rel_path, []).append(record)

        collisions = []
        by_pane = {}

        for repo_root in sorted(by_repo):
            repo_files = by_repo[repo_root]
            overlapping_files = sorted(
                rel for rel, records in repo_files.items()
                if len({r['pane'] for r in records}) >= 2
            )
            if not overlapping_files:
                continue
            repo_name = Path(repo_root).name
            group_panes_map = {}
            for rel in overlapping_files:
                for rec in repo_files[rel]:
                    group_panes_map[rec['pane']] = rec
            group_panes = sorted(group_panes_map.values(), key=lambda r: r['pane'])
            real_folders = [r['real_folder'] for r in group_panes]
            same_checkout = len(real_folders) != len(set(real_folders))
            severity = 'high' if same_checkout else 'warn'

            collisions.append({
                'repo': repo_name,
                'repo_root': repo_root,
                'files': overlapping_files[:10],
                'file_count': len(overlapping_files),
                'severity': severity,
                'same_checkout': same_checkout,
                'panes': [
                    {
                        'pane': r['pane'],
                        'name': r['name'],
                        'worktree': r['worktree'],
                        'state': r['state'],
                        'folder': r['folder'],
                    }
                    for r in group_panes
                ],
            })

            for rec in group_panes:
                my_overlapping = sorted(
                    rel for rel in overlapping_files
                    if rec['pane'] in {other['pane'] for other in repo_files[rel]}
                )
                peer_ids = sorted({
                    other['pane']
                    for rel in my_overlapping
                    for other in repo_files[rel]
                    if other['pane'] != rec['pane']
                })
                peers = [group_panes_map[pid] for pid in peer_ids]
                peer_same = any(p['real_folder'] == rec['real_folder'] for p in peers)
                by_pane[rec['pane']] = {
                    'repo': repo_name,
                    'files': my_overlapping[:5],
                    'file_count': len(my_overlapping),
                    'severity': 'high' if peer_same else 'warn',
                    'same_checkout': peer_same,
                    'peers': [
                        {
                            'pane': p['pane'],
                            'name': p['name'],
                            'worktree': p['worktree'],
                            'state': p['state'],
                        }
                        for p in peers
                    ],
                }

        canonical = json.dumps({'collisions': collisions, 'by_pane': by_pane}, sort_keys=True, separators=(',', ':'))
        should_write = False
        with self._lock:
            self._at = int(now)
            self._collisions = collisions
            self._by_pane = by_pane
            changed = canonical != self._saved_digest
            heartbeat_due = bool(collisions) and (now - self._last_write) >= HEARTBEAT
            if changed or heartbeat_due:
                should_write = True
        if should_write:
            try:
                _write_atomic(self._target_path(), {
                    'at': int(now),
                    'collisions': collisions,
                    'by_pane': by_pane,
                })
            except OSError:
                pass
            else:
                with self._lock:
                    self._saved_digest = canonical
                    self._last_write = now
        return self.public()

    def for_pane(self, pane_id):
        with self._lock:
            info = self._by_pane.get(pane_id)
            return copy.deepcopy(info) if info is not None else None

    def public(self, live_panes=None):
        with self._lock:
            at = int(self._at)
            collisions = copy.deepcopy(self._collisions)
            by_pane = copy.deepcopy(self._by_pane)
        if live_panes is not None:
            allowed = set(live_panes)
            by_pane = {k: v for k, v in by_pane.items() if k in allowed}
            filtered = []
            for group in collisions:
                panes = [p for p in group['panes'] if p['pane'] in allowed]
                if len(panes) >= 2:
                    group = dict(group, panes=panes)
                    filtered.append(group)
            collisions = filtered
        return {'at': at, 'collisions': collisions, 'by_pane': by_pane}


RADAR = CollisionRadar()


def prompt_lines(pane_id, cache_path_override=None, now=None):
    """Return a concise warning line for pane_id if a fresh collision cache names it. Fail-open."""
    if not pane_id:
        return []
    try:
        target = Path(cache_path_override) if cache_path_override is not None else cache_path()
        data = json.loads(target.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            return []
        at = data.get('at')
        if not isinstance(at, (int, float)) or isinstance(at, bool):
            return []
        current = time.time() if now is None else float(now)
        if current - at > CACHE_FRESH:
            return []
        by_pane = data.get('by_pane')
        if not isinstance(by_pane, dict):
            return []
        info = by_pane.get(pane_id)
        if not isinstance(info, dict):
            return []
        peers = ', '.join(
            f"{_sanitize_text(p.get('name') or p.get('pane'), 40)} ({_sanitize_text(p.get('pane'), 40)})"
            for p in info.get('peers', ())
            if isinstance(p, dict)
        )
        files = ', '.join(_sanitize_text(f, 80) for f in info.get('files', ())[:3])
        repo = _sanitize_text(info.get('repo'), 40)
        severity = _sanitize_text(info.get('severity'), 16)
        if not peers or not files:
            return []
        return [
            f"File collision warning ({severity}): {peers} also editing {files} in {repo}. "
            "Coordinate or avoid overlapping edits."
        ]
    except Exception:  # noqa: BLE001 - hook must never stop a prompt
        return []

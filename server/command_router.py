"""Deterministic Command Center router and HTTP execution endpoints.

Routes user commands strictly deterministically with zero third-party dependencies:
- ``> ...``          -> read-only navigation
- ``? ...``          -> read-only status summary over live session entries
- ``@<ref> <body...>`` -> explicit target send (never falls back on missing ref)
- ``handled``/``later`` -> queue action on ``focused_pane`` (or confirmed guess)
- short reply words  -> guessed send to highest-priority waiting pane with read-back confirm
                        (or ``ambiguous`` when multiple waiting panes cannot be distinguished)
- ``start <ref>`` / ``new task: <desc>`` -> confirmed ``start_preview``
- plain text         -> read-only ``status`` fallback (never writes accidentally)
"""
from __future__ import annotations

import hashlib
import inspect
import json
import logging
import re
import secrets
from typing import Any

ROUTE_PATH = '/mobile/api/command/route'
EXECUTE_PATH = '/mobile/api/command/execute'

MAX_BODY_BYTES = 16 * 1024
MAX_TEXT_LEN = 4000
MAX_CANDIDATES = 3

GUESSED_REPLIES = frozenset({'yes', 'approve', 'allow', 'ship', 'ok', 'go', 'skip', 'no', 'deny'})
APPROVAL_REPLIES = frozenset({'approve', 'allow', 'deny'})
AMBIGUOUS_REPLIES = frozenset({'yes', 'ok', 'go', 'no', 'skip'})
QUEUE_ACTIONS = {
    'handled': 'handled',
    'mark handled': 'handled',
    'later': 'later',
    'mark later': 'later',
}

_PANE_RE = re.compile(r'^%\d+$')
_PANE_IN_TEXT_RE = re.compile(r'(?<![A-Za-z0-9_])(%\d+)(?![A-Za-z0-9_])')
_BACKLOG_ID_RE = re.compile(r'(?<![A-Za-z0-9_])#?(B\d+)(?![A-Za-z0-9_])', re.I)
_TICKET_ID_RE = re.compile(r'(?<![A-Za-z0-9_])([A-Z]{2,10}-\d+)(?![A-Za-z0-9_])')
_TASK_ID_ONLY_RE = re.compile(r'^(?:B\d+|[A-Z]{2,10}-\d+)$', re.I)
_TOKEN_RE = re.compile(r'[a-z0-9]+', re.I)
_AT_QUOTED_RE = re.compile(r'^@(["\'])(.+?)\1(?:\s*[:,]?\s*(.*))?$', re.S)
_AT_PLAIN_RE = re.compile(r'^@(\S+)(?:\s+(.*))?$', re.S)
_START_RE = re.compile(r'^start\s+(.+)$', re.I | re.S)
_NEW_TASK_RE = re.compile(r'^new\s+task\s*:\s*(.+)$', re.I | re.S)
_HISTORY_ID_RE = re.compile(r'[A-Za-z0-9_-]{8,64}')
_VALID_CHANNELS = ('typed', 'dictation', 'conversation')
_VALID_SOURCES = ('browser speech', 'backup recording', 'friday')

LOG = logging.getLogger(__name__)


class _PayloadTooLarge(ValueError):
    """Raised when an HTTP request body exceeds MAX_BODY_BYTES."""


def handles(path: str) -> bool:
    return isinstance(path, str) and path.split('?', 1)[0] in (ROUTE_PATH, EXECUTE_PATH)


def _load_write_auth():
    try:
        from . import write_auth
    except ImportError:
        import write_auth  # type: ignore[no-redef]
    return write_auth


def _load_history():
    try:
        from . import command_history
    except ImportError:
        import command_history  # type: ignore[no-redef]
    return command_history


def _clip(text: Any, limit: int) -> str:
    cleaned = ' '.join(str(text or '').split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit - 1].rstrip() + '…'


def _clip_utf8(text: Any, char_limit: int, byte_limit: int) -> str:
    clipped = _clip(text, char_limit)
    encoded = clipped.encode('utf-8')
    if len(encoded) <= byte_limit:
        return clipped
    ellipsis = '…'.encode('utf-8')
    budget = max(0, byte_limit - len(ellipsis))
    trimmed = encoded[:budget].decode('utf-8', errors='ignore').rstrip()
    return trimmed + '…' if trimmed else '…'


def _pane_id(entry: dict) -> str:
    for key in ('id', 'pane', 'session'):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ''


def _display_name(entry: dict) -> str:
    for key in ('pane_name', 'name', 'agent_name', 'label', 'tmux_pane_name', 'tmux_session'):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return _pane_id(entry)


def _pane_sort_key(pane: str) -> tuple[int, int, str]:
    if pane.startswith('%') and pane[1:].isdigit():
        return (0, int(pane[1:]), pane)
    return (1, 0, pane)


def _state_lower(entry: dict) -> str:
    value = entry.get('state')
    if not isinstance(value, str) or not value.strip():
        status = entry.get('status')
        if isinstance(status, str):
            value = status
        elif isinstance(status, dict):
            value = status.get('state') or ''
        else:
            value = ''
    return value.strip().casefold() if isinstance(value, str) else ''


def _is_sleeping(entry: dict) -> bool:
    return bool(entry.get('sleeping')) or _state_lower(entry) in ('sleeping', 'asleep')


def _is_show_whole_approval(entry: dict) -> bool:
    approval = entry.get('approval')
    if isinstance(approval, dict) and approval.get('showWhole'):
        return True
    status = entry.get('status')
    if isinstance(status, dict):
        nested = status.get('approval')
        if isinstance(nested, dict) and nested.get('showWhole'):
            return True
    return False


def _active_ask(entry: dict) -> dict | None:
    ask = entry.get('ask')
    if not isinstance(ask, dict):
        return None
    if ask.get('later'):
        return None
    return ask


def _ask_id(entry: dict) -> str | None:
    ask = entry.get('ask')
    if isinstance(ask, dict) and isinstance(ask.get('id'), str) and ask['id']:
        return ask['id']
    value = entry.get('ask_id')
    return value if isinstance(value, str) and value else None


def _approval_id(entry: dict) -> str | None:
    value = entry.get('approval_id')
    if isinstance(value, str) and value:
        return value
    approval = entry.get('approval')
    if isinstance(approval, dict):
        for key in ('id', 'approval_id'):
            aid = approval.get(key)
            if isinstance(aid, str) and aid:
                return aid
    status = entry.get('status')
    if isinstance(status, dict):
        sid = status.get('approval_id')
        if isinstance(sid, str) and sid:
            return sid
        nested = status.get('approval')
        if isinstance(nested, dict):
            for key in ('id', 'approval_id'):
                aid = nested.get(key)
                if isinstance(aid, str) and aid:
                    return aid
    return None


def _is_approval_prompt(entry: dict) -> bool:
    if _is_sleeping(entry):
        return False
    if _state_lower(entry) in ('approval', 'permission'):
        return True
    if isinstance(entry.get('approval'), dict) and entry['approval']:
        return True
    status = entry.get('status')
    if isinstance(status, dict) and isinstance(status.get('approval'), dict) and status['approval']:
        return True
    needs = entry.get('needs')
    if isinstance(needs, dict) and needs.get('kind') == 'approval':
        return True
    ask = _active_ask(entry)
    return bool(ask and ask.get('kind') == 'approval')


def _is_blocked(entry: dict) -> bool:
    if _is_sleeping(entry):
        return False
    if entry.get('blocked') is True:
        return True
    if _state_lower(entry) in ('approval', 'input needed', 'blocked', 'permission'):
        return True
    if isinstance(entry.get('approval'), dict) and entry['approval']:
        return True
    needs = entry.get('needs')
    if isinstance(needs, dict) and needs.get('kind') in ('approval', 'plan', 'question'):
        return True
    ask = _active_ask(entry)
    return bool(ask and (ask.get('kind') in ('approval', 'plan', 'question', 'alert') or ask.get('blocking') is True))


def _is_asking(entry: dict) -> bool:
    if _is_sleeping(entry) or _is_blocked(entry):
        return False
    if _active_ask(entry) is not None:
        return True
    if entry.get('asking') is True or entry.get('waiting') is True:
        return True
    if _state_lower(entry) in ('asking', 'waiting', 'needs you'):
        return True
    return isinstance(entry.get('ask_id'), str) and bool(entry['ask_id']) and not entry.get('later')


def _is_waiting(entry: dict) -> bool:
    return _is_blocked(entry) or _is_asking(entry)


def _is_urgent(entry: dict) -> bool:
    if entry.get('urgent') is True:
        return True
    ask = _active_ask(entry)
    return bool(ask and ask.get('urgent'))


def _is_working(entry: dict) -> bool:
    if _is_sleeping(entry) or _is_blocked(entry) or _is_asking(entry):
        return False
    return _state_lower(entry) in ('working', 'running', 'busy', 'thinking')


def _waiting_since(entry: dict) -> float:
    ask = _active_ask(entry)
    for source in (ask, entry):
        if not isinstance(source, dict):
            continue
        for key in ('since', 'asked_at', 'waiting_since'):
            value = source.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return float(value)
    return float('inf')


def _waiting_tier(entry: dict) -> tuple[int, int]:
    return (0 if _is_blocked(entry) else 1, 0 if _is_urgent(entry) else 1)


def _waiting_sort_key(entry: dict) -> tuple[int, int, float, tuple[int, int, str]]:
    blocked_rank, urgent_rank = _waiting_tier(entry)
    return (blocked_rank, urgent_rank, _waiting_since(entry), _pane_sort_key(_pane_id(entry)))


def _bucket(entry: dict) -> str:
    if _is_sleeping(entry):
        return 'sleeping'
    if _is_blocked(entry):
        return 'blocked'
    if _is_asking(entry):
        return 'asking'
    if _is_working(entry):
        return 'working'
    return 'idle'


def _extract_task_ids(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for match in _BACKLOG_ID_RE.finditer(text):
        code = match.group(1).upper()
        if code not in seen:
            seen.add(code)
            found.append(code)
    for match in _TICKET_ID_RE.finditer(text):
        code = match.group(1)
        if code not in seen:
            seen.add(code)
            found.append(code)
    return found


def _entry_task_ids(entry: dict) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for key in ('task', 'task_id', 'backlog', 'ref'):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            cleaned = value.strip().lstrip('#')
            norm = cleaned.upper() if _BACKLOG_ID_RE.fullmatch(cleaned) else cleaned
            if norm not in seen:
                seen.add(norm)
                found.append(norm)
    for key in ('pane_name', 'name', 'agent_name', 'label', 'tmux_pane_name', 'tmux_session'):
        value = entry.get(key)
        if isinstance(value, str) and value:
            for code in _extract_task_ids(value):
                if code not in seen:
                    seen.add(code)
                    found.append(code)
    brief = entry.get('brief')
    if isinstance(brief, dict):
        for key in ('title', 'summary', 'task'):
            value = brief.get(key)
            if isinstance(value, str) and value:
                for code in _extract_task_ids(value):
                    if code not in seen:
                        seen.add(code)
                        found.append(code)
    elif isinstance(brief, str) and brief:
        for code in _extract_task_ids(brief):
            if code not in seen:
                seen.add(code)
                found.append(code)
    return found


def _target_dict(entry: dict) -> dict:
    return {
        'pane': _pane_id(entry),
        'name': _display_name(entry),
        'thread': entry.get('thread'),
        'ask_id': _ask_id(entry),
    }


def _find_by_pane(entries: list[dict], pane: str) -> dict | None:
    target = pane.strip()
    return next((entry for entry in entries if _pane_id(entry) == target), None)


def _entry_exact_names(entry: dict) -> list[str]:
    names: list[str] = []
    for key in ('pane_name', 'name', 'agent_name', 'label', 'tmux_pane_name', 'tmux_session',
                'role', 'group', 'project', 'thread'):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            names.append(value.strip().casefold())
    return names


def _entry_tokens(entry: dict) -> set[str]:
    tokens: set[str] = set()
    for key in ('pane_name', 'name', 'agent_name', 'label', 'tmux_pane_name', 'tmux_session',
                'role', 'group', 'project'):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            for token in _TOKEN_RE.findall(value):
                tokens.add(token.casefold())
    return tokens


def _resolve_ref(ref: str, entries: list[dict]) -> list[dict]:
    """Resolve an explicit target ref against live entries using strict tiered matching."""
    cleaned = ref.strip()
    if not cleaned:
        return []

    # Pane IDs (%1, %12) match strictly by exact pane ID only.
    if cleaned.startswith('%'):
        return [entry for entry in entries if _pane_id(entry) == cleaned]

    needle = cleaned.lstrip('#')
    if not needle:
        return []
    needle_cf = needle.casefold()

    # Tier 1: Exact pane/task/name/label/session/group/project/thread match.
    exact: list[dict] = []
    for entry in entries:
        if _pane_id(entry).casefold() == needle_cf:
            exact.append(entry)
            continue
        if any(code.casefold() == needle_cf for code in _entry_task_ids(entry)):
            exact.append(entry)
            continue
        if needle_cf in _entry_exact_names(entry):
            exact.append(entry)
    if exact:
        return exact

    # Task IDs (B123, ENG-42) must never fall back to fuzzy/partial token matches.
    if _TASK_ID_ONLY_RE.fullmatch(needle):
        return []

    # Tier 2: Whole-token match inside display/session/group/project names.
    token_matches = [entry for entry in entries if needle_cf in _entry_tokens(entry)]
    if token_matches:
        return token_matches

    return []


def _parse_at_command(raw: str) -> tuple[str, str]:
    match = _AT_QUOTED_RE.match(raw)
    if match:
        return match.group(2).strip(), (match.group(3) or '').strip()
    match = _AT_PLAIN_RE.match(raw)
    if not match:
        return '', ''
    ref = match.group(1).rstrip(':,').strip()
    body = (match.group(2) or '').strip()
    return ref, body


def _sort_candidates(matches: list[dict]) -> list[dict]:
    return sorted(
        matches,
        key=lambda e: (
            0 if _is_waiting(e) else 1,
            _waiting_sort_key(e) if _is_waiting(e) else (2, 2, float('inf'), _pane_sort_key(_pane_id(e))),
        ),
    )


def _entry_detail_line(entry: dict) -> str:
    pane = _pane_id(entry)
    name = _display_name(entry)
    label = f'{pane} ({name})' if name and name != pane else pane or name
    bucket = _bucket(entry)
    detail = ''
    needs = entry.get('needs')
    ask = _active_ask(entry)
    if isinstance(needs, dict) and isinstance(needs.get('text'), str) and needs['text'].strip():
        detail = _clip(needs['text'], 100)
    elif ask and isinstance(ask.get('next'), str) and ask['next'].strip():
        detail = _clip(ask['next'], 100)
    if detail:
        return f'{label}: {bucket} — {detail}'
    return f'{label}: {bucket}'


def _collect_refs(entries: list[dict]) -> list[str]:
    refs: list[str] = []
    seen: set[str] = set()
    for entry in entries:
        pane = _pane_id(entry)
        if pane and pane not in seen:
            seen.add(pane)
            refs.append(pane)
        for code in _entry_task_ids(entry):
            if code not in seen:
                seen.add(code)
                refs.append(code)
    return refs


def _short_label(entry: dict) -> str:
    pane = _pane_id(entry)
    tasks = _entry_task_ids(entry)
    if tasks and pane:
        return f'{pane} {tasks[0]}'
    return pane or _display_name(entry)


def status_summary(query: str, entries: list[dict]) -> tuple[str, list[str]]:
    """Return a concise factual summary of live tabs plus referenced pane/task IDs."""
    text = (query or '').strip()
    items = list(entries or ())

    # 1. Explicit pane (%N) or task (#B123 / B123 / ENG-42) lookup inside the query.
    queried_panes = _PANE_IN_TEXT_RE.findall(text)
    queried_tasks = _extract_task_ids(text)
    if queried_panes or queried_tasks:
        matched: list[dict] = []
        seen_ids: set[int] = set()
        for ref in [*queried_panes, *queried_tasks]:
            for entry in _resolve_ref(ref, items):
                key = id(entry)
                if key not in seen_ids:
                    seen_ids.add(key)
                    matched.append(entry)
        if not matched:
            missing = ', '.join(dict.fromkeys([*queried_panes, *(f'#{t}' for t in queried_tasks)]))
            return f'No tab matches {missing}.', []
        lines = [_entry_detail_line(entry) for entry in matched[:5]]
        if len(matched) > 5:
            lines.append(f'+{len(matched) - 5} more')
        return '; '.join(lines) + '.', _collect_refs(matched)

    # 2. Classify all tabs into mutually exclusive live buckets.
    blocked = sorted([e for e in items if _bucket(e) == 'blocked'], key=_waiting_sort_key)
    asking = sorted([e for e in items if _bucket(e) == 'asking'], key=_waiting_sort_key)
    working = sorted([e for e in items if _bucket(e) == 'working'], key=lambda e: _pane_sort_key(_pane_id(e)))
    sleeping = sorted([e for e in items if _bucket(e) == 'sleeping'], key=lambda e: _pane_sort_key(_pane_id(e)))
    idle = sorted([e for e in items if _bucket(e) == 'idle'], key=lambda e: _pane_sort_key(_pane_id(e)))

    if not items:
        return 'No active tabs (0 blocked, 0 asking, 0 working, 0 sleeping).', []

    # 3. Category-focused query (blocked / asking / waiting / working / sleeping).
    q_cf = text.casefold()
    waiting_all = sorted(blocked + asking, key=_waiting_sort_key)
    category_map = (
        (('blocked', 'approval', 'approvals', 'stuck'), 'blocked', blocked),
        (('asking', 'asks', 'ask'), 'asking', asking),
        (('waiting', 'needs me', 'needs you'), 'waiting', waiting_all),
        (('working', 'running', 'busy', 'active'), 'working', working),
        (('sleeping', 'asleep', 'sleep'), 'sleeping', sleeping),
    )
    for keywords, label, group in category_map:
        if any(re.search(rf'\b{re.escape(word)}\b', q_cf) for word in keywords):
            if not group:
                summary = (
                    f'0 {label} ({len(blocked)} blocked, {len(asking)} asking, '
                    f'{len(working)} working, {len(sleeping)} sleeping).'
                )
                return summary, _collect_refs(blocked + asking)
            details = '; '.join(_entry_detail_line(e) for e in group[:5])
            suffix = f'; +{len(group) - 5} more' if len(group) > 5 else ''
            return f'{len(group)} {label}: {details}{suffix}.', _collect_refs(group)

    # 4. Direct tab-name lookup when the query names a live tab.
    if text and q_cf not in ('status', 'all', 'summary', 'overview', 'tabs'):
        named = _resolve_ref(text, items)
        if named:
            lines = [_entry_detail_line(entry) for entry in named[:5]]
            if len(named) > 5:
                lines.append(f'+{len(named) - 5} more')
            return '; '.join(lines) + '.', _collect_refs(named)

    # 5. General summary across all buckets.
    def _part(count: int, name: str, group: list[dict], show_labels: bool = False) -> str:
        if show_labels and group:
            tags = ', '.join(_short_label(e) for e in group[:3])
            extra = f' +{len(group) - 3}' if len(group) > 3 else ''
            return f'{count} {name} ({tags}{extra})'
        return f'{count} {name}'

    parts = [
        _part(len(blocked), 'blocked', blocked, show_labels=True),
        _part(len(asking), 'asking', asking, show_labels=True),
        _part(len(working), 'working', working, show_labels=False),
        _part(len(sleeping), 'sleeping', sleeping, show_labels=False),
    ]
    summary = ', '.join(parts)
    if idle:
        summary += f', {len(idle)} idle'
    summary += '.'
    referenced = blocked + asking if (blocked or asking) else items
    return summary, _collect_refs(referenced)


def route_command(
    text: str,
    entries: list[dict],
    *,
    focused_pane: str | None = None,
    project: str | None = None,
) -> dict:
    """Deterministically route command bar input against live session entries."""
    if not isinstance(text, str):
        raise ValueError('Command text must be a string.')

    items = list(entries or ())
    raw = text.strip()
    focused = focused_pane.strip() if isinstance(focused_pane, str) and focused_pane.strip() else None
    proj = project.strip() if isinstance(project, str) and project.strip() else ''

    if not raw:
        answer, refs = status_summary('', items)
        return {'kind': 'status', 'answer': answer, 'write': False, 'refs': refs}

    # 1. Navigate: `> ...` (read-only)
    if raw.startswith('>'):
        return {'kind': 'navigate', 'arg': raw[1:].strip(), 'write': False}

    # 2. Status query: `? ...` (read-only, never writes)
    if raw.startswith('?'):
        answer, refs = status_summary(raw[1:].strip(), items)
        return {'kind': 'status', 'answer': answer, 'write': False, 'refs': refs}

    # 3. Explicit target send: `@<ref> <body...>` (never falls back to waiting pane)
    if raw.startswith('@'):
        ref, body = _parse_at_command(raw)
        if not ref:
            return {'kind': 'bad_target', 'ref': '', 'write': False, 'error': 'Specify a tab after @.'}
        matches = _resolve_ref(ref, items)
        if not matches:
            return {
                'kind': 'bad_target',
                'ref': ref,
                'write': False,
                'error': f'No tab matches @{ref}.',
            }
        if len(matches) > 1:
            ordered = _sort_candidates(matches)
            result: dict[str, Any] = {
                'kind': 'ambiguous',
                'ref': ref,
                'write': False,
                'candidates': [_target_dict(entry) for entry in ordered[:MAX_CANDIDATES]],
                'error': f'Multiple tabs match @{ref}. Choose one.',
            }
            if body:
                result['body'] = body
            return result
        target_entry = matches[0]
        if not body:
            answer = f'{_entry_detail_line(target_entry)}. Add a message after @{ref} to send.'
            return {'kind': 'status', 'answer': answer, 'write': False, 'refs': _collect_refs([target_entry])}
        if _is_sleeping(target_entry):
            return {
                'kind': 'bad_target',
                'ref': ref,
                'write': False,
                'asleep': True,
                'error': 'Tab is asleep. Wake it first before sending.',
            }
        return {
            'kind': 'send',
            'write': True,
            'needs_confirm': False,
            'target': _target_dict(target_entry),
            'body': body,
        }

    # 4. Queue actions: `handled` / `later`
    normalized = re.sub(r'[.!]+$', '', raw).strip().casefold()
    action = QUEUE_ACTIONS.get(normalized)
    if action is not None:
        if focused is not None:
            focused_entry = _find_by_pane(items, focused)
            if focused_entry is None:
                return {
                    'kind': 'bad_target',
                    'ref': focused,
                    'write': False,
                    'error': f'Focused tab {focused} was not found.',
                }
            if _is_sleeping(focused_entry):
                return {
                    'kind': 'bad_target',
                    'ref': focused,
                    'write': False,
                    'asleep': True,
                    'error': 'Tab is asleep. Wake it first before sending.',
                }
            return {
                'kind': 'queue_action',
                'action': action,
                'write': True,
                'needs_confirm': False,
                'target': _target_dict(focused_entry),
            }
        waiting = sorted([e for e in items if _is_waiting(e)], key=_waiting_sort_key)
        if not waiting:
            return {
                'kind': 'bad_target',
                'ref': '',
                'write': False,
                'error': f'No focused or waiting tab to mark {action}.',
            }
        top_tier = [e for e in waiting if _waiting_tier(e) == _waiting_tier(waiting[0])]
        if len(top_tier) > 1:
            return {
                'kind': 'ambiguous',
                'ref': None,
                'write': False,
                'action': action,
                'candidates': [_target_dict(entry) for entry in top_tier[:MAX_CANDIDATES]],
                'error': f'Multiple tabs are waiting. Pick which tab to mark {action}.',
            }
        return {
            'kind': 'queue_action',
            'action': action,
            'write': True,
            'needs_confirm': True,
            'guessed': True,
            'target': _target_dict(top_tier[0]),
        }

    # 5. Guessed replies: yes, approve, allow, ship, ok, go, skip, no, deny
    if normalized in GUESSED_REPLIES:
        if focused is not None:
            focused_entry = _find_by_pane(items, focused)
            if focused_entry is None:
                return {
                    'kind': 'bad_target',
                    'ref': focused,
                    'write': False,
                    'error': f'Focused tab {focused} was not found.',
                }
            if _is_sleeping(focused_entry):
                return {
                    'kind': 'bad_target',
                    'ref': focused,
                    'write': False,
                    'asleep': True,
                    'error': 'Tab is asleep. Wake it first before sending.',
                }
            needs_confirm = not (_is_waiting(focused_entry) or _is_approval_prompt(focused_entry))
            return {
                'kind': 'send',
                'write': True,
                'needs_confirm': needs_confirm,
                'target': _target_dict(focused_entry),
                'body': raw,
            }

        waiting = sorted([e for e in items if _is_waiting(e)], key=_waiting_sort_key)
        if not waiting:
            return {
                'kind': 'bad_target',
                'ref': '',
                'write': False,
                'error': 'No waiting tab to reply to. Use @<tab> to target a specific tab.',
            }

        top_tier = [e for e in waiting if _waiting_tier(e) == _waiting_tier(waiting[0])]
        if len(top_tier) == 1:
            return {
                'kind': 'send',
                'write': True,
                'needs_confirm': True,
                'guessed': True,
                'target': _target_dict(top_tier[0]),
                'body': raw,
            }

        # Multiple waiting panes share the top priority tier (blocked/urgent).
        if normalized in APPROVAL_REPLIES:
            approvals = [e for e in top_tier if _is_approval_prompt(e)]
            if len(approvals) == 1:
                return {
                    'kind': 'send',
                    'write': True,
                    'needs_confirm': True,
                    'guessed': True,
                    'target': _target_dict(approvals[0]),
                    'body': raw,
                }
            if len(approvals) > 1:
                top_tier = approvals

        if normalized in AMBIGUOUS_REPLIES or _waiting_since(top_tier[0]) == _waiting_since(top_tier[1]):
            return {
                'kind': 'ambiguous',
                'ref': None,
                'write': False,
                'body': raw,
                'candidates': [_target_dict(entry) for entry in top_tier[:MAX_CANDIDATES]],
                'error': 'Multiple tabs are waiting. Pick a tab before sending.',
            }

        return {
            'kind': 'send',
            'write': True,
            'needs_confirm': True,
            'guessed': True,
            'target': _target_dict(top_tier[0]),
            'body': raw,
        }

    # 6. Start / new task preview (always confirms before starting a new tab)
    for pattern in (_START_RE, _NEW_TASK_RE):
        match = pattern.match(raw)
        if match and match.group(1).strip():
            return {
                'kind': 'start_preview',
                'write': True,
                'needs_confirm': True,
                'project': proj,
                'body': match.group(1).strip(),
            }

    # 7. Plain non-imperative text -> read-only status fallback (never writes)
    answer, refs = status_summary(raw, items)
    return {'kind': 'status', 'answer': answer, 'write': False, 'refs': refs}


def _read_json_body(handler) -> dict:
    try:
        size = int(handler.headers.get('Content-Length', '0') or 0)
    except (ValueError, TypeError):
        raise ValueError('Invalid Content-Length.') from None
    if size <= 0:
        raise ValueError('Empty request body.')
    if size > MAX_BODY_BYTES:
        raise _PayloadTooLarge('Request body is too large.')
    raw = handler.rfile.read(size)
    if len(raw) != size:
        raise ValueError('Incomplete request body.')
    try:
        data = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise ValueError('Send valid JSON.') from None
    if not isinstance(data, dict):
        raise ValueError('Send a JSON object.')
    return data


def _confirm_binding(decision: dict, entry: dict | None = None) -> dict:
    """Build a canonical confirmation binding using only write_auth.BINDING_FIELDS."""
    kind = decision.get('kind', '')
    if kind == 'queue_action' and decision.get('action'):
        kind = f'queue_action:{decision["action"]}'
    binding: dict[str, Any] = {'kind': kind}
    body = decision.get('body')
    if isinstance(body, str) and body:
        binding['text'] = body
    project = decision.get('project')
    if isinstance(project, str) and project:
        binding['task_id'] = project
    target = decision.get('target')
    if isinstance(target, dict) and target:
        for key in ('pane', 'thread', 'ask_id'):
            value = target.get(key)
            if isinstance(value, str) and value:
                binding[key] = value
    if isinstance(entry, dict):
        hold_epoch = entry.get('hold_epoch') if entry.get('hold_epoch') is not None else entry.get('holdEpoch')
        if hold_epoch is None and isinstance(entry.get('status'), dict):
            st = entry['status']
            hold_epoch = st.get('hold_epoch') if st.get('hold_epoch') is not None else st.get('holdEpoch')
        if (isinstance(hold_epoch, str) and hold_epoch) or type(hold_epoch) is int:
            binding['hold_epoch'] = hold_epoch
        aid = _approval_id(entry)
        if aid is not None:
            binding['approval_id'] = aid
    return binding


def _readback_text(decision: dict) -> str:
    kind = decision.get('kind')
    target = decision.get('target') or {}
    label = target.get('name') or target.get('pane') or 'tab'
    pane = target.get('pane')
    if pane and label != pane:
        label = f'{label} ({pane})'
    if kind == 'send':
        return f'Send "{decision.get("body", "")}" to {label}?'
    if kind == 'queue_action':
        return f'Mark {label} {decision.get("action", "")}?'
    if kind == 'start_preview':
        proj = decision.get('project')
        if proj:
            return f'Start new tab in {proj}: {decision.get("body", "")}?'
        return f'Start new tab: {decision.get("body", "")}?'
    return ''


def _validate_route_inputs(body: dict) -> tuple[str, str | None, str | None]:
    text = body.get('text')
    if not isinstance(text, str) or len(text) > MAX_TEXT_LEN:
        raise ValueError('Enter a valid command.')
    focused = body.get('focused_pane')
    if focused is not None and not isinstance(focused, str):
        raise ValueError('Invalid focused_pane.')
    project = body.get('project')
    if project is not None and not isinstance(project, str):
        raise ValueError('Invalid project.')
    return text, focused, project


def _expected_identity(body: dict) -> dict[str, Any]:
    sources: list[dict] = []
    for key in ('expected', 'target'):
        section = body.get(key)
        if section is not None:
            if not isinstance(section, dict):
                raise ValueError(f'Invalid {key}.')
            sources.append(section)
    sources.append(body)

    out: dict[str, Any] = {'pane': None, 'thread': None, 'hold_epoch': None, 'ask_id': None, 'approval_id': None}
    for field in out:
        for src in sources:
            if field in src and src[field] is not None:
                out[field] = src[field]
                break
    if out['hold_epoch'] is None:
        for src in sources:
            if 'holdEpoch' in src and src['holdEpoch'] is not None:
                out['hold_epoch'] = src['holdEpoch']
                break
    return out


def _accepts_positional(fn, count: int) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    positional = 0
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.VAR_POSITIONAL:
            return True
        if param.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD):
            positional += 1
    return positional >= count


def _accepts_kwarg(fn, name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == name and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _is_delivery_unknown(exc: BaseException) -> bool:
    return exc.__class__.__name__ == 'DeliveryUnknown' or getattr(exc, 'delivery', None) == 'unknown'


def _secret_checker(write_auth_mod=None):
    checker = getattr(write_auth_mod, 'looks_like_secret', None)
    if callable(checker):
        return checker
    try:
        fallback = getattr(_load_write_auth(), 'looks_like_secret', None)
    except ImportError:
        return None
    return fallback if callable(fallback) else None


def _redact_text(raw: str, checker, *, limit: int | None = None, byte_limit: int | None = None) -> str:
    if callable(checker) and checker(raw):
        return '[redacted]'
    if byte_limit is not None and limit is not None:
        clipped = _clip_utf8(raw, limit, byte_limit)
    elif limit is not None:
        clipped = _clip(raw, limit)
    else:
        clipped = raw
    if callable(checker) and checker(clipped):
        return '[redacted]'
    return clipped


def _respond_replay(handler, prior: Any) -> None:
    if (isinstance(prior, dict) and isinstance(prior.get('result'), dict)
            and 'recorded_at' in prior and 'expires' in prior):
        replayed = dict(prior['result'])
    elif isinstance(prior, dict):
        replayed = dict(prior)
    else:
        replayed = {'ok': True, 'result': prior}
    replayed['replayed'] = True
    replayed['idempotent_replay'] = True
    status_code = replayed.pop('_http_status', 200)
    handler.respond(status_code, replayed)


def _finish_receipt(wa, op_id: str | None, payload: dict, *, claimed: bool) -> None:
    if op_id is None:
        return
    finish_op = getattr(wa, 'finish_op', None) if claimed else None
    record_receipt = getattr(wa, 'record_receipt', None)
    try:
        if callable(finish_op):
            if _accepts_kwarg(finish_op, 'persist'):
                finish_op(op_id, dict(payload), persist=True)
            else:
                finish_op(op_id, dict(payload))
        elif callable(record_receipt):
            if _accepts_kwarg(record_receipt, 'persist'):
                record_receipt(op_id, dict(payload), persist=True)
            else:
                record_receipt(op_id, dict(payload))
    except (ValueError, OSError) as exc:
        LOG.warning('Could not record command receipt for %s: %s', op_id, exc)
        if claimed:
            abort_op = getattr(wa, 'abort_op', None)
            if callable(abort_op):
                abort_op(op_id)


def _delivery_unknown_history_status(history_mod) -> str:
    allowed = getattr(history_mod, 'STATUSES', None)
    if isinstance(allowed, (tuple, list, set, frozenset)):
        if 'unknown' in allowed:
            return 'unknown'
        if 'failed' in allowed:
            return 'failed'
        return 'refused'
    return 'unknown'


def _history_entry_id(op_id: str | None, *, reusable: bool) -> str:
    if reusable and isinstance(op_id, str) and _HISTORY_ID_RE.fullmatch(op_id):
        return op_id
    if reusable and isinstance(op_id, str) and op_id:
        digest = hashlib.sha256(op_id.encode('utf-8')).hexdigest()[:24]
        return f'op-{digest}'
    return f'cmd-{secrets.token_hex(8)}'


def _record_history(
    history_mod,
    *,
    text: str,
    decision: dict,
    status: str,
    reason: str | None = None,
    answer: str | None = None,
    project: str | None = None,
    op_id: str | None = None,
    reusable_id: bool = False,
    body: dict | None = None,
    write_auth_mod=None,
) -> str | None:
    if history_mod is None:
        return None
    req = body or {}
    checker = _secret_checker(write_auth_mod)
    channel = req.get('channel') if req.get('channel') in _VALID_CHANNELS else 'typed'
    source = req.get('source') if req.get('source') in _VALID_SOURCES else 'browser speech'

    entry: dict[str, Any] = {
        'id': _history_entry_id(op_id, reusable=reusable_id),
        'channel': channel,
        'source': source,
    }
    clipped_text = _redact_text(text, checker, limit=MAX_TEXT_LEN, byte_limit=6000) if text.strip() else ''
    clipped_answer = (
        _redact_text(answer, checker, limit=MAX_TEXT_LEN, byte_limit=6000)
        if isinstance(answer, str) and answer.strip()
        else ''
    )
    if clipped_text:
        entry['text'] = clipped_text
    if clipped_answer:
        entry['answer'] = clipped_answer
    if not clipped_text and not clipped_answer:
        entry['text'] = '(empty)'

    proj = (project or decision.get('project') or '').strip() if isinstance(project or decision.get('project') or '', str) else ''
    if proj:
        entry['project'] = _redact_text(proj, checker, limit=200)

    device = req.get('device')
    if isinstance(device, str) and device.strip():
        entry['device'] = _redact_text(device, checker, limit=200)

    route_info: dict[str, str] = {}
    kind = decision.get('kind')
    if isinstance(kind, str) and kind:
        route_info['kind'] = _redact_text(kind, checker, limit=200)
    target = decision.get('target') if isinstance(decision.get('target'), dict) else {}
    if isinstance(target.get('name'), str) and target['name']:
        route_info['target'] = _redact_text(target['name'], checker, limit=200)
    if isinstance(target.get('pane'), str) and target['pane']:
        route_info['pane'] = _redact_text(target['pane'], checker, limit=200)
    if isinstance(target.get('thread'), str) and target['thread']:
        route_info['conversation'] = _redact_text(target['thread'], checker, limit=200)
    if isinstance(target.get('ask_id'), str) and target['ask_id']:
        route_info['ask'] = _redact_text(target['ask_id'], checker, limit=200)
    ref = decision.get('ref')
    if isinstance(ref, str) and ref and 'target' not in route_info:
        route_info['target'] = _redact_text(ref, checker, limit=200)
    if kind == 'start_preview' and isinstance(decision.get('body'), str) and decision['body']:
        route_info['task'] = _redact_text(decision['body'], checker, limit=200)
    if route_info:
        entry['route'] = route_info

    result_info: dict[str, str] = {'status': status}
    if isinstance(reason, str) and reason.strip():
        result_info['reason'] = _redact_text(reason, checker, limit=500)
    entry['result'] = result_info

    try:
        saved = history_mod.append(entry)
    except (OSError, ValueError) as exc:
        LOG.warning('Could not record command history entry: %s', exc)
        return None
    return saved['id'] if isinstance(saved, dict) and 'id' in saved else entry['id']


def post_route(handler, sessions_fn, issue_token_fn=None, *, body: dict | None = None):
    """POST /mobile/api/command/route: deterministically preview/route a command."""
    try:
        req = _read_json_body(handler) if body is None else body
        if not isinstance(req, dict):
            raise ValueError('Send a JSON object.')
        text, focused, project = _validate_route_inputs(req)
        entries = list(sessions_fn())
        decision = route_command(text, entries, focused_pane=focused, project=project)
        if decision.get('needs_confirm'):
            target = decision.get('target')
            live_entry = _find_by_pane(entries, target['pane']) if isinstance(target, dict) and target.get('pane') else None
            binding = _confirm_binding(decision, live_entry)
            issuer = issue_token_fn if issue_token_fn is not None else _load_write_auth().issue_token
            issued = issuer(binding)
            if isinstance(issued, dict):
                decision['confirm_token'] = issued['token']
                if 'expires' in issued:
                    decision['confirm_expires'] = issued['expires']
                decision['confirm_binding'] = issued.get('binding', binding)
            else:
                decision['confirm_token'] = issued
            readback = _readback_text(decision)
            if readback:
                decision['readback'] = readback
    except _PayloadTooLarge as exc:
        handler.respond(413, {'error': str(exc)})
    except ValueError as exc:
        handler.respond(400, {'error': str(exc) or 'Invalid command route request.'})
    except OSError:
        handler.respond(503, {'error': 'Command routing is unavailable.'})
    except Exception as exc:
        if exc.__class__.__name__ == 'ConfirmError':
            handler.respond(getattr(exc, 'status', 400), {'error': str(exc) or 'Invalid confirmation binding.'})
            return
        raise
    else:
        handler.respond(200, decision)


def post_execute(
    handler,
    sessions_fn,
    send_fn,
    ask_action_fn,
    *,
    write_auth_mod=None,
    history_mod=None,
    start_fn=None,
    approval_fn=None,
    body: dict | None = None,
):
    """POST /mobile/api/command/execute: verify identity/confirmation, execute once, and log history."""
    try:
        req = _read_json_body(handler) if body is None else body
        if not isinstance(req, dict):
            raise ValueError('Send a JSON object.')
        text, focused, project = _validate_route_inputs(req)
        op_id = req.get('op_id')
        if op_id is not None:
            if not isinstance(op_id, str) or _HISTORY_ID_RE.fullmatch(op_id) is None:
                raise ValueError('Invalid op_id.')
        confirm_token = req.get('confirm_token')
        if confirm_token is not None and not isinstance(confirm_token, str):
            raise ValueError('Invalid confirm_token.')
        expected = _expected_identity(req)
    except _PayloadTooLarge as exc:
        handler.respond(413, {'error': str(exc)})
        return
    except ValueError as exc:
        handler.respond(400, {'error': str(exc) or 'Invalid command execute request.'})
        return

    wa = write_auth_mod if write_auth_mod is not None else _load_write_auth()
    hist = history_mod if history_mod is not None else _load_history()
    stale_exc_type = getattr(wa, 'StaleTarget', ())
    confirm_exc_type = getattr(wa, 'ConfirmError', ())

    # 1. Atomic idempotency claim: replay completed op_id or guard against concurrent in-flight execution.
    op_claimed = False
    op_settled = False
    if op_id is not None:
        begin_op = getattr(wa, 'begin_op', None)
        if callable(begin_op):
            state, prior = begin_op(op_id)
            if state == 'replay':
                _respond_replay(handler, prior)
                return
            if state == 'in_progress':
                handler.respond(409, {
                    'ok': False,
                    'error': 'This command is still running. Check the tab before retrying.',
                    'in_progress': True,
                })
                return
            op_claimed = True
        else:
            prior = wa.get_receipt(op_id)
            if prior is not None:
                _respond_replay(handler, prior)
                return

    try:
        # 2. Route against live entries.
        try:
            entries = list(sessions_fn())
            decision = route_command(text, entries, focused_pane=focused, project=project)
        except OSError:
            handler.respond(503, {'error': 'Sessions are unavailable.'})
            return

        kind = decision['kind']

        # 3. Handle read-only & non-executable outcomes.
        if kind in ('navigate', 'status'):
            history_id = _record_history(
                hist,
                text=text,
                decision=decision,
                status='answered',
                answer=decision.get('answer'),
                project=project,
                op_id=op_id,
                reusable_id=True,
                body=req,
                write_auth_mod=wa,
            )
            payload: dict[str, Any] = {'ok': True, **decision}
            if op_id is not None:
                payload['op_id'] = op_id
            if history_id is not None:
                payload['history_id'] = history_id
            _finish_receipt(wa, op_id, payload, claimed=op_claimed)
            op_settled = True
            handler.respond(200, payload)
            return

        if kind in ('bad_target', 'ambiguous'):
            reason = decision.get('error') or kind
            history_id = _record_history(
                hist,
                text=text,
                decision=decision,
                status='refused',
                reason=reason,
                project=project,
                op_id=op_id,
                reusable_id=False,
                body=req,
                write_auth_mod=wa,
            )
            if kind == 'bad_target' and (expected.get('pane') or confirm_token or decision.get('asleep')):
                payload = {
                    'ok': False,
                    'error': decision.get('error') or 'Target tab is no longer available.',
                    'stale': True,
                    'kind': kind,
                }
                if decision.get('asleep'):
                    payload['asleep'] = True
                if history_id is not None:
                    payload['history_id'] = history_id
                handler.respond(409, payload)
                return
            status_code = 404 if kind == 'bad_target' else 409
            payload = {'ok': False, **decision}
            if history_id is not None:
                payload['history_id'] = history_id
            handler.respond(status_code, payload)
            return

        # 4. Target lookup & stale identity check (409 on conflict).
        live_entry: dict | None = None
        if kind in ('send', 'queue_action'):
            target_pane = decision['target']['pane']
            if expected['pane'] is not None and expected['pane'] != target_pane:
                reason = f'Target changed from {expected["pane"]} to {target_pane}. Reload and try again.'
                history_id = _record_history(
                    hist,
                    text=text,
                    decision=decision,
                    status='refused',
                    reason=reason,
                    project=project,
                    op_id=op_id,
                    reusable_id=False,
                    body=req,
                    write_auth_mod=wa,
                )
                payload = {'ok': False, 'error': reason, 'stale': True, 'kind': kind}
                if history_id is not None:
                    payload['history_id'] = history_id
                handler.respond(409, payload)
                return

            live_entry = _find_by_pane(entries, target_pane)
            if live_entry is None:
                reason = f'Tab {target_pane} has ended. Reload and try again.'
                history_id = _record_history(
                    hist,
                    text=text,
                    decision=decision,
                    status='refused',
                    reason=reason,
                    project=project,
                    op_id=op_id,
                    reusable_id=False,
                    body=req,
                    write_auth_mod=wa,
                )
                payload = {'ok': False, 'error': reason, 'stale': True, 'kind': kind}
                if history_id is not None:
                    payload['history_id'] = history_id
                handler.respond(409, payload)
                return

            try:
                wa.check_identity(
                    live_entry,
                    thread=expected['thread'],
                    hold_epoch=expected['hold_epoch'],
                    ask_id=expected['ask_id'],
                    approval_id=expected['approval_id'],
                )
            except stale_exc_type as exc:
                reason = str(exc) or 'Target identity changed. Reload and try again.'
                history_id = _record_history(
                    hist,
                    text=text,
                    decision=decision,
                    status='refused',
                    reason=reason,
                    project=project,
                    op_id=op_id,
                    reusable_id=False,
                    body=req,
                    write_auth_mod=wa,
                )
                payload = {'ok': False, 'error': reason, 'stale': True, 'kind': kind}
                if history_id is not None:
                    payload['history_id'] = history_id
                handler.respond(409, payload)
                return

        # 4b. Fail-closed capability & full-card safety gates before consuming confirmation tokens.
        is_approval_send = kind == 'send' and isinstance(live_entry, dict) and _is_approval_prompt(live_entry)
        if is_approval_send and (_is_show_whole_approval(live_entry) or approval_fn is None):
            reason = 'Open the Answer card to review and respond to this permission prompt.'
            history_id = _record_history(
                hist,
                text=text,
                decision=decision,
                status='refused',
                reason=reason,
                project=project,
                op_id=op_id,
                reusable_id=False,
                body=req,
                write_auth_mod=wa,
            )
            payload = {'ok': False, 'error': reason, 'kind': kind}
            if history_id is not None:
                payload['history_id'] = history_id
            handler.respond(409, payload)
            return

        if kind == 'start_preview' and start_fn is None:
            reason = 'Starting tabs from the command bar is not enabled yet.'
            history_id = _record_history(
                hist,
                text=text,
                decision=decision,
                status='refused',
                reason=reason,
                project=project,
                op_id=op_id,
                reusable_id=False,
                body=req,
                write_auth_mod=wa,
            )
            payload = {'ok': False, 'error': reason, 'kind': 'start_preview'}
            if history_id is not None:
                payload['history_id'] = history_id
            handler.respond(501, payload)
            return

        # 5. Read-back confirmation verification for guessed/previewed writes.
        verified_binding: dict[str, Any] = {}
        if decision.get('needs_confirm'):
            if not confirm_token:
                reason = 'Confirmation token is required.'
                history_id = _record_history(
                    hist,
                    text=text,
                    decision=decision,
                    status='refused',
                    reason=reason,
                    project=project,
                    op_id=op_id,
                    reusable_id=False,
                    body=req,
                    write_auth_mod=wa,
                )
                payload = {'ok': False, 'error': reason, 'needs_confirm': True, 'kind': kind}
                if history_id is not None:
                    payload['history_id'] = history_id
                handler.respond(409, payload)
                return
            try:
                consumed = wa.verify_and_consume(confirm_token, _confirm_binding(decision, live_entry))
                if isinstance(consumed, dict):
                    verified_binding = consumed
            except confirm_exc_type as exc:
                reason = str(exc) or 'Confirmation token is invalid or expired.'
                history_id = _record_history(
                    hist,
                    text=text,
                    decision=decision,
                    status='refused',
                    reason=reason,
                    project=project,
                    op_id=op_id,
                    reusable_id=False,
                    body=req,
                    write_auth_mod=wa,
                )
                status_code = getattr(exc, 'status', 409)
                payload = {'ok': False, 'error': reason, 'needs_confirm': True, 'kind': kind}
                if history_id is not None:
                    payload['history_id'] = history_id
                handler.respond(status_code, payload)
                return

        verified_expected = dict(expected)
        for field in ('pane', 'thread', 'hold_epoch', 'ask_id', 'approval_id'):
            if verified_expected.get(field) is None and verified_binding.get(field) is not None:
                verified_expected[field] = verified_binding[field]
        if is_approval_send and isinstance(live_entry, dict) and verified_expected.get('approval_id') is None:
            live_aid = _approval_id(live_entry)
            if live_aid is not None:
                verified_expected['approval_id'] = live_aid

        # 6. Execute the write action.
        try:
            if kind == 'send':
                if is_approval_send:
                    if _accepts_positional(approval_fn, 3):
                        exec_result = approval_fn(live_entry, decision['body'], verified_expected)
                    else:
                        exec_result = approval_fn(live_entry, decision['body'])
                    hist_status = (
                        exec_result['status']
                        if isinstance(exec_result, dict) and exec_result.get('status') in ('sent', 'queued', 'answered')
                        else 'sent'
                    )
                else:
                    if send_fn is None:
                        raise RuntimeError('Send handler is unavailable.')
                    if _accepts_positional(send_fn, 3):
                        exec_result = send_fn(live_entry, decision['body'], verified_expected)
                    else:
                        exec_result = send_fn(live_entry, decision['body'])
                    hist_status = (
                        exec_result['status']
                        if isinstance(exec_result, dict) and exec_result.get('status') in ('sent', 'queued')
                        else 'sent'
                    )
            elif kind == 'queue_action':
                if ask_action_fn is None:
                    raise RuntimeError('Queue action handler is unavailable.')
                exec_result = ask_action_fn(live_entry, decision['action'])
                hist_status = 'answered'
            elif kind == 'start_preview':
                if _accepts_positional(start_fn, 3):
                    exec_result = start_fn(decision['project'], decision['body'], op_id)
                else:
                    exec_result = start_fn(decision['project'], decision['body'])
                hist_status = 'sent'
            else:
                raise ValueError(f'Unsupported command kind: {kind}')
        except Exception as exc:
            if stale_exc_type and isinstance(exc, stale_exc_type):
                reason = str(exc) or 'Target changed before execution.'
                history_id = _record_history(
                    hist,
                    text=text,
                    decision=decision,
                    status='refused',
                    reason=reason,
                    project=project,
                    op_id=op_id,
                    reusable_id=False,
                    body=req,
                    write_auth_mod=wa,
                )
                payload = {'ok': False, 'error': reason, 'stale': True, 'kind': kind}
                if history_id is not None:
                    payload['history_id'] = history_id
                handler.respond(409, payload)
                return
            if _is_delivery_unknown(exc):
                error_msg = str(exc) or 'Delivery unknown. Check the terminal before sending again.'
                hist_reason = error_msg if 'delivery unknown' in error_msg.casefold() else f'Delivery unknown: {error_msg}'
                history_id = _record_history(
                    hist,
                    text=text,
                    decision=decision,
                    status=_delivery_unknown_history_status(hist),
                    reason=hist_reason,
                    project=project,
                    op_id=op_id,
                    reusable_id=True,
                    body=req,
                    write_auth_mod=wa,
                )
                payload = {
                    'ok': False,
                    'error': error_msg,
                    'delivery': 'unknown',
                    'evidence': getattr(exc, 'evidence', None),
                    'kind': kind,
                }
                if op_id is not None:
                    payload['op_id'] = op_id
                if history_id is not None:
                    payload['history_id'] = history_id
                _finish_receipt(wa, op_id, dict(payload, _http_status=503), claimed=op_claimed)
                op_settled = True
                handler.respond(503, payload)
                return
            if isinstance(exc, ValueError):
                reason = str(exc) or 'Command execution rejected.'
                history_id = _record_history(
                    hist,
                    text=text,
                    decision=decision,
                    status='refused',
                    reason=reason,
                    project=project,
                    op_id=op_id,
                    reusable_id=False,
                    body=req,
                    write_auth_mod=wa,
                )
                payload = {'ok': False, 'error': reason, 'kind': kind}
                if history_id is not None:
                    payload['history_id'] = history_id
                handler.respond(400, payload)
                return
            if isinstance(exc, (OSError, RuntimeError)):
                reason = str(exc) or 'Command execution failed.'
                history_id = _record_history(
                    hist,
                    text=text,
                    decision=decision,
                    status='refused',
                    reason=reason,
                    project=project,
                    op_id=op_id,
                    reusable_id=False,
                    body=req,
                    write_auth_mod=wa,
                )
                payload = {'ok': False, 'error': reason, 'kind': kind}
                if history_id is not None:
                    payload['history_id'] = history_id
                handler.respond(503, payload)
                return
            raise

        # 7. Record history & idempotency receipt, then respond.
        history_id = _record_history(
            hist,
            text=text,
            decision=decision,
            status=hist_status,
            project=project,
            op_id=op_id,
            reusable_id=True,
            body=req,
            write_auth_mod=wa,
        )
        payload = {'ok': True, **decision, 'status': hist_status}
        if exec_result is not None:
            payload['result'] = exec_result
            if kind == 'start_preview':
                payload['started'] = exec_result
        if op_id is not None:
            payload['op_id'] = op_id
        if history_id is not None:
            payload['history_id'] = history_id
        _finish_receipt(wa, op_id, payload, claimed=op_claimed)
        op_settled = True
        handler.respond(200, payload)
    finally:
        if op_claimed and not op_settled:
            abort_op = getattr(wa, 'abort_op', None)
            if callable(abort_op):
                abort_op(op_id)


def post(
    handler,
    sessions_fn,
    send_fn=None,
    ask_action_fn=None,
    *,
    issue_token_fn=None,
    write_auth_mod=None,
    history_mod=None,
    start_fn=None,
    approval_fn=None,
    body: dict | None = None,
):
    """Dispatch POST /mobile/api/command/{route,execute}."""
    path = handler.path.split('?', 1)[0]
    if path == ROUTE_PATH:
        return post_route(handler, sessions_fn, issue_token_fn, body=body)
    if path == EXECUTE_PATH:
        return post_execute(
            handler,
            sessions_fn,
            send_fn,
            ask_action_fn,
            write_auth_mod=write_auth_mod,
            history_mod=history_mod,
            start_fn=start_fn,
            approval_fn=approval_fn,
            body=body,
        )
    handler.respond(404, {'error': 'Not found'})

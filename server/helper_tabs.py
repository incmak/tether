"""Owned helper tabs, guarded messages, and short turn polls.

Lock order for helper writes: server SEND_LOCK, Undo's run lock, stack
lock (thread then file), helper record lock (thread then file), then any
preference, review-store, or pane status locks used by the operation.
Status takes its lock-table mutex only to look up the pane lock. It releases
the mutex before taking the pane lock. Readers and the sort CLI can start
later in the order, but they must never take an earlier lock while holding
a later one. Delivery calls the send implementation with SEND_LOCK held.
"""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import file_lock
import hashlib
import json
import re
import subprocess
import sys
import threading
import time
import unicodedata

from antigravity_provider import GEMINI_KEY, VERTEX
import attention
import claude_hooks
import optimizations
import paths
from agents import BOUND
from terminal_input import UUID

OPTION = '@tether_helper'
PANE = re.compile(r'%[0-9]+')
AGENTS = ('claude', 'codex', 'antigravity')
MAX_REPLY = 100000
MAX_PROMPT = 8000
SETTLE = 3
NO_TURN_GRACE = 60
START_WAIT = 300
MISSING_GRACE = 10
_missing = {}
_RECORD_THREADS = threading.RLock()
_record_depth = 0


@contextmanager
def record_lock():
    """Serialize helper record transactions across threads and processes."""
    global _record_depth
    with _RECORD_THREADS, ExitStack() as stack:
        if _record_depth == 0:
            paths.TETHER.mkdir(mode=0o700, parents=True, exist_ok=True)
            stack.enter_context(file_lock.exclusive(paths.TETHER / 'helper-record.lock'))
        _record_depth += 1
        try:
            yield
        finally:
            _record_depth -= 1


class Stale(RuntimeError):
    pass


# The coordinator mark lives in @tether_role (coordinator._set). A helper cannot be the coordinator, so a tab never
# holds both a task placement and this mark: write_record refuses one side and coordinator claims refuse the other,
# both under record_lock.
COORDINATOR_MARKS = ('coordinator', 'coordinator-needs', 'coordinator-off')
COORDINATOR_IN_TASK = 'This tab is the coordinator. Release the coordinator role before you place it in a task.'


def placed(record):
    """True when the record puts its tab inside another tab's task."""
    return bool(record and record.get('kind') == 'helper')


def is_test(record):
    return record is not None and isinstance(record.get('test'), dict)


def _coordinator_mark(pane, run):
    try:
        result = run([paths.TMUX, 'display-message', '-p', '-t', pane, '#{pane_id}\t#{@tether_role}'],
                     capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError('Could not read the tab role.') from exc
    found, _, role = result.stdout.rstrip('\n').partition('\t')
    if result.returncode or found != pane:
        raise Stale('The helper record changed. Reload its tab.')
    return role in COORDINATOR_MARKS


def _thread(entry):
    thread = entry.get('thread')
    return thread if isinstance(thread, str) and UUID.fullmatch(thread) and not entry.get('pending_conversation') else None


def verified_thread(entry):
    """Return the conversation identity this entry can prove."""
    if entry is None:
        return None
    agent = entry.get('agent')
    if agent == 'claude' and not entry.get('registry') and entry.get('agent_channel') != 'acp':
        return None
    if agent == 'codex' and (entry.get('codex_binding') not in BOUND or entry.get('codex_unresolved')):
        return None
    return _thread(entry)


def new_record(caller):
    return {'owner_pane': caller['id'], 'owner_thread': verified_thread(caller),
            'helper_thread': None, 'sent_at': time.time(), 'before': None}


def visible_name(entry):
    return entry.get('pane_name') or entry.get('agent_name') or entry.get('label') or None


_ABSENT = object()


def _changed_fields(before, after):
    return [key for key in dict.fromkeys((*before, *after))
            if before.get(key, _ABSENT) != after.get(key, _ABSENT)]


def record_matches(current, before, after):
    """Compare the fields a write will change, or the whole record for creation or removal."""
    if current is None or before is None or after is None:
        return current == before
    return all(current.get(key, _ABSENT) == before.get(key, _ABSENT) for key in _changed_fields(before, after))


def write_record(pane, before, after, run, *, read=None):
    """Change only fields that differ in the two snapshots. Accept raw JSON for sort replay."""
    def fields(value):
        return json.loads(value) if isinstance(value, str) else value

    old, new = fields(before), fields(after)
    changes = _changed_fields(old or {}, new or {})
    with record_lock():
        found = (read or _read_raw)(pane, run)   # (exists, raw) or (exists, raw, @tether_role)
        exists, raw = found[:2]
        if not exists or raw and _record(raw) is None:
            raise Stale('The helper record changed. Reload its tab.')
        current = fields(raw or None)
        if not record_matches(current, old, new):
            raise Stale('The helper record changed. Reload its tab.')
        if not changes:
            return
        if placed(new) and not placed(old) and (found[2] in COORDINATOR_MARKS if len(found) > 2
                                                else _coordinator_mark(pane, run)):
            raise Stale(COORDINATOR_IN_TASK)
        args = ['-u', OPTION]
        if new is not None:
            current = current or {}
            for key in changes:
                if key in new:
                    current[key] = new[key]
                else:
                    current.pop(key, None)
            raw = after if isinstance(after, str) and current == new else json.dumps(
                current, separators=(',', ':'), allow_nan=False)
            args = [OPTION, raw]
        run([paths.TMUX, 'set-option', '-p', '-t', pane, *args], check=True, capture_output=True, timeout=5)


def _record(raw):
    try:
        record = json.loads(raw)
    except ValueError:
        return None
    if (not isinstance(record, dict) or not isinstance(record.get('owner_pane'), str)
            or not PANE.fullmatch(record['owner_pane'])
            or not isinstance(record.get('sent_at'), (int, float))
            or isinstance(record.get('sent_at'), bool)):
        return None
    if record.get('kind') not in ('helper', 'own'):
        record.pop('kind', None)
    home_pane = record.get('home_pane')
    if home_pane is not None and not (isinstance(home_pane, str) and PANE.fullmatch(home_pane)):
        record.pop('home_pane')
    home_thread = record.get('home_thread')
    if home_thread is not None and not (isinstance(home_thread, str) and UUID.fullmatch(home_thread)):
        record.pop('home_thread')
    name = record.get('opener_name')
    if not isinstance(name, str) or not 1 <= len(name) <= 40:
        record.pop('opener_name', None)
    reported = record.get('reported_at')
    if not isinstance(reported, (int, float)) or isinstance(reported, bool):
        record.pop('reported_at', None)
    return record


def mark_reported(pane, owner_pane, owner_thread, run, now=time.time):
    """Record that this tab's latest reply reached the tab that started it (B1244: "Waiting on" drops the tab).

    Display only: a refused or failed write leaves the tab listed and never fails the delivery."""
    try:
        with record_lock():
            exists, record = load(pane, run)
            if (not exists or record is None or record['owner_pane'] != owner_pane
                    or record.get('owner_thread') not in (None, owner_thread)):
                return False
            write_record(pane, record, dict(record, reported_at=now()), run)
            return True
    except (Stale, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        print(f'helper report mark failed for {pane}: {exc!r}', file=sys.stderr)
        return False


def placement_owner(record):
    """The pane and conversation used for placement, including legacy records."""
    if record.get('kind') == 'own':
        return None, None
    if record.get('home_pane'):
        return record['home_pane'], record.get('home_thread')
    return record['owner_pane'], record.get('owner_thread')


def _read_raw(pane, run):
    try:
        result = run([paths.TMUX, 'display-message', '-p', '-t', pane, '#{pane_id}\t#{@tether_helper}'],
                     capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError('Could not read the helper tab.') from exc
    found, _, raw = result.stdout.rstrip('\n').partition('\t')
    if result.returncode or found != pane:
        return False, ''
    return True, raw


def load(pane, run):
    found, raw = _read_raw(pane, run)
    return found, _record(raw)



@dataclass(frozen=True)
class PaneOptions:
    record: dict | None
    raw: str = ''
    role: str = ''
    group_by: str = ''
    session: str = ''
    done: str = ''
    reopened: str = ''
    done_at: str = ''
    done_by: str = ''


def read_panes(run):
    """Read placement and marks together for all panes on this tmux server."""
    names = ('pane_id', '@group_by', '@tether_role', OPTION, 'session_id',
             '@tether_done', '@tether_reopened', '@tether_done_at', '@tether_done_by')
    fmt = '\t'.join('#{' + name + '}' for name in names)
    command = [paths.TMUX, 'list-panes', '-a', '-F', fmt]
    result = run(command, capture_output=True, text=True, timeout=5)
    if result.returncode:
        raise subprocess.CalledProcessError(result.returncode, command)
    panes = {}
    for line in result.stdout.splitlines():
        parts = line.split('\t')
        if len(parts) != len(names) or not PANE.fullmatch(parts[0]):
            continue
        pane, group_by, role, raw, session, done, reopened, done_at, done_by = parts
        panes[pane] = PaneOptions(_record(raw), raw, role, group_by, session, done, reopened, done_at, done_by)
    return panes


def test_panes(options):
    """Test panes excluded from person-facing notifications for this monitor pass."""
    if not optimizations.enabled('quiet-test-tabs'):
        return set()
    return {pane for pane, option in options.items() if is_test(option.record)}


def listing_fields(run, entries, *, options=None):
    """Read the helper fields for each listing row in one tmux call."""
    import task_tree

    options = read_panes(run) if options is None else options
    by_id = {entry['id']: entry for entry in entries}
    tasks = task_tree.placements(options, by_id)
    fields = {}
    for pane, option in options.items():
        if pane not in by_id or option.record is None:
            continue
        record, group_by, role = option.record, option.group_by, option.role
        opener_pane = record['owner_pane']
        opener = by_id.get(opener_pane)
        live = opener is not None and opener_pane != pane and opener.get('agent') != 'shell'
        if live:
            bound, current = record.get('owner_thread'), _thread(opener)
            live = not (bound and current and bound != current)
        row = fields[pane] = {'opened_by': {'pane': opener_pane, 'live': live,
                                            'name': visible_name(opener) if live else record.get('opener_name')}}
        kind = record.get('kind')
        if live:
            row['parent'] = opener_pane
            if 'reported_at' in record:
                row['reported'] = record['reported_at']  # its latest reply reached the opener (B1244)
            if kind is None:
                row['owner'] = opener_pane
        if kind == 'helper':
            home_pane, home_thread = placement_owner(record)
            home = by_id.get(home_pane)
            if (home is not None and home_pane != pane and home.get('agent') != 'shell'
                    and home_thread is not None and _thread(home) == home_thread):
                row['owner'] = home_pane
        if group_by != 'user' and (kind == 'helper' or
                                  kind is None and role in ('reviewer', 'advisor', 'second-advisor')):
            row['helper'] = True
        if pane in tasks:
            row.update(tasks[pane])
        elif opener_pane != pane:
            row['from'] = dict(row['opened_by'], name=row['opened_by']['name'] or opener_pane)
        if record.get('moved_by') == 'user':
            row['moved_by'] = 'user'
    return fields


def follow(pane, record, by_id, run):
    """Move a record to the conversation /clear gave its owner or home tab (B1424). Changes `record` in place."""
    changes = {}
    for side in ('owner', 'home'):
        entry, bound = by_id.get(record.get(side + '_pane')), record.get(side + '_thread')
        seen = verified_thread(entry)
        if bound and seen and bound != seen and entry.get('agent') == 'claude' and claude_hooks.follows(seen, bound):
            changes[side + '_thread'] = seen
    if changes:
        write_record(pane, record, dict(record, **changes), run)
        record.update(changes)


def follow_all(run, entries, records):
    """follow() for each (pane, record). A failed write is tried again on the next pass."""
    by_id = {entry['id']: entry for entry in entries}
    for pane, record in records:
        if record is None:
            continue
        try:
            follow(pane, record, by_id, run)
        except (Stale, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            print(f'helper follow failed for {pane}: {exc!r}', file=sys.stderr)


def check(caller_pane, caller, helper, record, run, *, pane=None):
    # A discovery miss has no helper entry; retain the requested pane for owner binding.
    if record is None or record['owner_pane'] != caller_pane:
        raise ValueError('That tab is not a helper of this tab.')
    test = record.get('test')
    if (isinstance(test, dict) and test.get('agent') == 'antigravity' and helper is not None
            and helper.get('agent') == 'antigravity'):
        wanted = test.get('signin')
        actual = helper.get('agy_credential')
        if wanted == VERTEX and actual != VERTEX:
            raise Stale('That test tab is no longer running on Vertex AI. Start a new test tab.')
        if wanted == 'google' and actual is not None:
            raise Stale('That test tab is no longer running on Google sign-in. Start a new test tab.')
        if wanted == GEMINI_KEY and actual != GEMINI_KEY:
            raise Stale('That test tab is no longer running on the Gemini API key. Start a new test tab.')
    pane = helper['id'] if helper is not None else pane
    follow(pane, record, {caller_pane: caller}, run)
    bindings = {}
    for side, entry, subject, stale in (
            ('owner', caller, 'this tab', 'This tab changed conversations. Its helper tabs no longer accept its commands.'),
            ('helper', helper, 'that helper', 'That helper changed conversations. Start a new helper.')):
        if side == 'helper' and (entry is None or entry.get('agent') not in AGENTS):
            continue  # no agent runs there: no conversation to confirm; poll reports Missing, then gone
        key = side + '_thread'
        bound, seen = record.get(key), verified_thread(entry)
        if bound:
            if seen is None:
                raise RuntimeError(f"Tether cannot confirm {subject}'s conversation right now. Try again in a moment.")
            if seen != bound:
                print(f"helper check refused {pane} ({side}): bound {bound} seen {seen} agent {entry.get('agent')} "
                      f"binding {entry.get('codex_binding')} pending {bool(entry.get('pending_conversation'))}",
                      file=sys.stderr)
                raise Stale(stale)
        elif bound is None and seen is not None:
            bindings[key] = seen
    if bindings and verified_thread(helper) is not None:  # a refused or unconfirmed call writes nothing
        write_record(pane, record, dict(record, **bindings), run)
        record.update(bindings)


def _pane(body):
    pane = body.get('pane')
    if not isinstance(pane, str) or not PANE.fullmatch(pane):
        raise ValueError('Select a helper tab.')
    return pane


def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _helper(entries, pane):
    return next((entry for entry in entries
                 if entry['id'] == pane and entry.get('agent') in AGENTS), None)


def reply_ask_id(pane, thread):
    """The current reply ask's id for this pane and thread, or None."""
    if not thread:
        return None
    ask = attention.STORE.ask(pane, thread)
    return ask['id'] if ask and ask.get('kind') == 'reply' else None


def send_message(body, caller, entries, run, status, send, last_reply, lock, before_send=None, *, answered=False, clear_limit=None):
    """answered: refuse unless the helper is Idle and has replied since the last send (a reused test tab, B1149)."""
    pane = _pane(body)
    message = body.get('message')
    if not isinstance(message, str) or not 1 <= len(message.strip()) <= 20000:
        raise ValueError('Enter a message with 1 to 20000 characters.')
    if any(unicodedata.category(char) == 'Cc' and char not in '\n\t' for char in message):
        raise ValueError('The message contains terminal control characters.')
    with lock, record_lock():
        exists, record = load(pane, run)
        if not exists:
            raise ValueError('That session has ended. Select another tab.')
        original = dict(record) if record is not None else None
        helper = _helper(entries, pane)
        check(caller['id'], caller, helper, record, run, pane=pane)
        if helper is None:
            if record.get('helper_thread') is None and time.time() - record['sent_at'] < START_WAIT:
                raise RuntimeError('That helper is still starting. Try again in a moment.')
            raise ValueError('That session has ended. Select another tab.')
        thread = verified_thread(helper)
        if thread is None:  # no write and no delivery until its conversation is confirmed
            raise RuntimeError('That helper is still starting. Try again in a moment.')
        if not helper.get('writable'):
            raise RuntimeError('Messaging is unavailable for that helper.')
        state = status(helper)['state']
        if state == 'Unavailable':
            raise RuntimeError('Messaging is unavailable for that helper.')
        # The usage-limit menu asks nothing of the helper's owner: close it, then deliver as to an idle tab (B159).
        # The screen decides, not the state: a menu that just opened can still read as Idle.
        try:
            if not answered and clear_limit is not None and clear_limit(helper):
                state = 'Idle'
        except BaseException:  # a refused send also undoes the conversation bindings made by check()
            try:
                write_record(pane, record, original, run)
            except Exception:
                pass
            raise
        if state in ('Approval', 'Input needed'):
            raise RuntimeError('That helper waits on a prompt. Use wait to read it, then ask the user to answer it.')
        if answered and (state != 'Idle' or digest(last_reply(helper)) == record.get('before')):
            raise RuntimeError('That test tab is busy with another task. Wait for it, then start again.')
        previous = dict(record)
        record = dict(record, sent_at=time.time(), before=digest(last_reply(helper)))
        write_record(pane, previous, record, run)
        restore = original  # A refused send also undoes any conversation bindings made by check().
        try:
            # Inside the lock and before delivery, so the helper's turn cannot finish before this runs.
            if before_send is not None:
                before_send(helper)
            restore = previous  # Once delivery starts, keep the verified bindings even if it fails.
            ask_id = reply_ask_id(pane, thread)
            delivery = send(helper, message, state)
        except BaseException:
            try:
                write_record(pane, record, restore, run)
            except Exception:
                pass
            raise
    if ask_id is not None:
        attention.STORE.clear(pane, thread, ask_id=ask_id)
    return 200, {'sent': True, 'pane': pane, 'delivery': delivery}


def _approval_prompt(text, options):
    choices = []
    if isinstance(options, list):
        for position, option in enumerate(options, 1):
            if not isinstance(option, dict):
                continue
            label = option.get('text')
            if not isinstance(label, str) or not label.strip():
                continue
            number = option.get('id')
            if not isinstance(number, int):
                number = position
            choices.append(f'{number}. {label}')
    if not choices:
        return text[:MAX_PROMPT]
    choices = '\n'.join(choices)
    request_limit = MAX_PROMPT - len(choices) - 2
    if text and request_limit > 0:
        return text[:request_limit] + '\n\n' + choices
    return choices[:MAX_PROMPT]


def poll(body, caller, entries, run, status, last_reply, timeline, now=time.time, reply_cut=None):
    pane = _pane(body)
    running = {'status': 'running', 'pane': pane}
    with record_lock():
        exists, record = load(pane, run)
        if not exists:
            _missing.pop(pane, None)
            return {'status': 'gone', 'pane': pane}
        caller_pane = caller['id'] if caller is not None else body.get('session')
        if record is None or record['owner_pane'] != caller_pane:
            raise ValueError('That tab is not a helper of this tab.')
        if caller is None:
            raise RuntimeError('Could not read this tab. Try again.')
        helper = _helper(entries, pane)
        check(caller['id'], caller, helper, record, run, pane=pane)
        current = now()
        if helper is None:
            if record.get('helper_thread') is None and current - record['sent_at'] < START_WAIT:
                return dict(running, state='Starting')
            missing = _missing.setdefault(pane, current)
            if current - missing >= MISSING_GRACE:
                _missing.pop(pane, None)
                return {'status': 'gone', 'pane': pane}
            return dict(running, state='Missing')
        _missing.pop(pane, None)
    info = status(helper)
    state = info['state']
    if state in ('Approval', 'Input needed'):
        attention = (info.get('approval' if state == 'Approval' else 'attention') or {})
        text = attention.get('text') or ''
        if state == 'Approval':
            text = _approval_prompt(text, attention.get('options'))
        bridge = attention.get('askBridge')
        if state == 'Input needed' and isinstance(bridge, dict) and bridge.get('questions'):
            text += '\n' + json.dumps(bridge['questions'], ensure_ascii=False)
        return {'status': 'needs_input', 'pane': pane,
                'kind': 'approval' if state == 'Approval' else 'input', 'prompt': text[:MAX_PROMPT]}
    if state != 'Idle':
        return dict(running, state=state)
    seen = timeline(pane)
    if isinstance(seen.get('since'), (int, float)) and current - seen['since'] < SETTLE:
        return dict(running, state=state)
    reply = last_reply(helper)
    turn_seen = (isinstance(seen.get('finished'), (int, float)) and seen['finished'] >= record['sent_at']
                 or bool(reply.strip()) and digest(reply) != record.get('before'))
    if turn_seen:
        mark_reported(pane, caller['id'], verified_thread(caller), run, now)
        return {'status': 'finished', 'pane': pane, 'reply': reply[:MAX_REPLY],
                'truncated': len(reply) > MAX_REPLY or bool(reply_cut and reply_cut(helper, reply))}
    if current - record['sent_at'] >= NO_TURN_GRACE:
        return {'status': 'no_turn', 'pane': pane, 'state': state}
    return dict(running, state=state)

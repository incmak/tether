"""Close the calling tab once its turn ends, when the user asks it to ("close this tab").

A tab cannot end its own pane while it still writes the reply, so the server waits until the tab has been quiet for
STEADY seconds, then closes it through helper_close.close_pane, the same cleanup as other closes. A tab that keeps
working past WAIT seconds stays open. A pending close survives a server restart within the original WAIT window.
"""
import json
import math
import os
import sys
import tempfile
import threading
import time

import audit
import backlog_release
import damaged_file
import helper_close
import paths

WAIT = 600
STEADY = 3
POLL = 1
FILE = paths.CONFIG / 'self-close.json'

_pending = set()
_lock = threading.Lock()


def pending(pane, *, nonblocking=False):
    if not _lock.acquire(blocking=not nonblocking):
        raise RuntimeError('Tether could not check whether this tab is set to close. Try again.')
    try:
        return pane in _pending
    finally:
        _lock.release()


def _read():
    # The caller holds _lock across every read and write.
    try:
        records = json.loads(FILE.read_text(encoding='utf-8'))
        if not isinstance(records, dict) or not all(_valid(pane, record) for pane, record in records.items()):
            raise ValueError('invalid pending close records')
        return records
    except FileNotFoundError:
        return {}
    except (ValueError, OverflowError, RecursionError) as exc:
        damaged_file.keep(FILE, exc)  # the next write replaces the file
        return {}


def _valid(pane, record):
    if not helper_close.PANE.fullmatch(pane) or not isinstance(record, dict):
        return False
    at = record.get('at')
    thread = record.get('thread', False)
    owner = record.get('owner_pid')
    started = record.get('process_start')
    return (isinstance(record.get('agent'), str)
            and (thread is None or isinstance(thread, str))
            and (owner is None or type(owner) is int) and (started is None or isinstance(started, str))
            and isinstance(record.get('pending', False), bool)
            and type(at) in (int, float) and math.isfinite(at)
            and isinstance(record.get('actor'), dict))


def _identity(entry):
    """What binds a close to one tab: the agent process (pid and start time) and its conversation. tmux can give a
    new pane the old pane id, and a new process can reopen the same conversation."""
    started = entry.get('process_start')
    return dict(agent=entry.get('agent'), thread=entry.get('thread'),
                owner_pid=entry.get('owner_pid') if type(entry.get('owner_pid')) is int else None,
                process_start=str(started) if started is not None else None,
                pending=bool(entry.get('pending_conversation')))


def _match(identity, current):
    """'same', 'changed', or 'unsure': the same agent process shows a placeholder conversation for now (Codex discovery
    reports one until it binds the pane), so it is not yet proof of a change."""
    if current.get('agent') != identity.get('agent'):
        return 'changed'
    process = identity.get('owner_pid') is not None
    if process and (current.get('owner_pid'), str(current.get('process_start'))) != (
            identity['owner_pid'], identity.get('process_start')):
        return 'changed'
    if current.get('thread') == identity.get('thread'):
        return 'same'
    if process and current.get('pending_conversation'):
        return 'unsure'
    if process and identity.get('pending'):
        return 'same'  # the process asked before discovery bound its conversation
    return 'changed'


def _write(records):
    FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=FILE.parent,
                                         prefix=FILE.name + '.', delete=False) as stream:
            temporary = stream.name
            json.dump(records, stream)
        os.replace(temporary, FILE)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def _start(pane, job, start):
    _pending.add(pane)
    try:
        if start is None:
            threading.Thread(target=job, name=f'self-close {pane}', daemon=True).start()
        else:
            start(job)
    except Exception:
        _pending.discard(pane)
        raise


def schedule(entry, run, status, *, sessions, lock, fresh, start=None, sleep=time.sleep, now=time.monotonic,
             wall=time.time):
    pane = entry['id']
    with _lock:
        if pane not in _pending:
            at = wall()
            actor = audit.capture_actor()
            try:
                records = _read()
                records[pane] = dict(_identity(entry), at=at, actor=actor)
                _write(records)
            except OSError as exc:
                raise RuntimeError('Tether could not save the close for this tab. Try again.') from exc
            job = lambda: watch(entry, run, status, sessions=sessions, lock=lock, fresh=fresh, sleep=sleep, now=now,
                                wall=wall, deadline=at + WAIT, actor=actor, identity=records[pane])
            _start(pane, job, start)
    return {'closing': pane, 'when': 'after this reply ends'}


def resume(run, status, *, sessions, lock, fresh, start=None, sleep=time.sleep, now=time.monotonic, wall=time.time):
    """Start saved watches. Each waits for discovery and a real status before Unavailable can end it."""
    with _lock:
        try:
            records = _read()
        except OSError as exc:
            print(f'self close: could not read saved closes: {exc!r}', file=sys.stderr)
            return
        expired = [pane for pane, record in records.items() if pane not in _pending and wall() >= record['at'] + WAIT]
        for pane in expired:
            del records[pane]
            print(f'self close {pane}: the server was down past the wait, left open', file=sys.stderr)
        if expired:
            try:
                _write(records)
            except OSError as exc:
                print(f'self close: could not remove expired closes: {exc!r}', file=sys.stderr)
        for pane, record in records.items():
            if pane not in _pending:
                job = lambda pane=pane, record=record: _resume_watch(
                    pane, record, run, status, sessions=sessions, lock=lock, fresh=fresh, sleep=sleep, now=now, wall=wall)
                _start(pane, job, start)


def _resume_watch(pane, record, run, status, *, sessions, lock, fresh, sleep, now, wall):
    deadline = record['at'] + WAIT
    error = None
    while wall() < deadline:
        try:
            current = next((item for item in sessions() if item['id'] == pane), None)
            match = 'unsure' if current is None else _match(record, current)
            if match == 'changed':
                return _finish(pane, 'gone')
            if match == 'same' and status(current).get('state') not in (None, 'Unavailable', 'Unknown'):
                break
            error = None
        except Exception as exc:  # discovery can fail while the server starts: keep the close and look again
            error = exc
        sleep(POLL)
    else:
        return _finish(pane, 'failed', error) if error is not None else _finish(pane, 'timeout')
    return watch(current, run, status, sessions=sessions, lock=lock, fresh=fresh, sleep=sleep, now=now,
                 wall=wall, deadline=deadline, actor=record['actor'], identity=record)


def same_tab(entry, sessions, identity=None):
    """(live entry, 'same' | 'changed' | 'unsure') for this pane. 'changed' also covers a pane that ended."""
    current = next((item for item in sessions() if item['id'] == entry['id']), None)
    if current is None:
        return None, 'changed'
    return current, _match(identity or _identity(entry), current)


def _kill_guard(pane, run, identity, expired, still_quiet=lambda: True):
    """The close callback for undo.close_tab: runs after Undo saves its checkpoint and again inside close_pane
    immediately before kill-pane, so work that starts during bookkeeping keeps the tab open (B1372)."""
    import helper_tabs  # here: helper_tabs imports modules that import this one
    import procinfo

    def check():
        if expired():
            raise helper_tabs.Stale('The wait for this tab to finish ended.')
        owner = identity.get('owner_pid')
        if owner is not None:
            try:
                alive = procinfo.start_ticks(owner) == identity.get('process_start')
            except (OSError, IndexError, ValueError):
                alive = False
            if not alive:
                raise helper_tabs.Stale('The agent in this tab has ended.')
        if not still_quiet():
            raise helper_tabs.Stale('The tab started work again.')

    def close():
        check()
        helper_close.close_pane(pane, run, guard=check)
    return close


def _finish(pane, outcome, error=None):
    if outcome == 'gone':
        print(f'self close {pane}: the tab ended or changed first, left open', file=sys.stderr)
    elif outcome == 'timeout':
        print(f'self close {pane}: still working after {WAIT} s, left open', file=sys.stderr)
    elif outcome == 'failed':
        print(f'self close {pane} failed: {error!r}', file=sys.stderr)
    with _lock:
        if pane in _pending:
            _pending.discard(pane)
            try:
                records = _read()
                if pane in records:
                    del records[pane]
                    _write(records)
            except OSError as exc:
                print(f'self close {pane}: could not remove saved close: {exc!r}', file=sys.stderr)
    return outcome


def watch(entry, run, status, *, sessions, lock, fresh, sleep=time.sleep, now=time.monotonic, actor=None,
          deadline=None, wall=time.time, identity=None):
    """'closed', 'gone' (the pane ended or changed first), 'timeout' or 'failed'.
    The wait ends at the saved wall-clock deadline, and in this process also after the same time on the monotonic
    clock, so a wall clock set back cannot stretch it."""
    pane = entry['id']
    identity = identity or _identity(entry)
    outcome = 'timeout'
    try:
        if deadline is None:
            deadline = wall() + WAIT
        limit = now() + max(0.0, deadline - wall())
        expired = lambda: wall() >= deadline or now() >= limit
        quiet_since = None
        unavailable = False
        while not expired():
            sleep(POLL)
            info = status(entry)
            state = info.get('state')
            if expired():
                break
            if state == 'Unavailable':
                if unavailable:
                    outcome = 'gone'
                    break
                unavailable, quiet_since = True, None  # one bad read is not the end of the tab: look once more
                continue
            unavailable = False
            if not helper_close.is_quiet(info, entry):
                quiet_since = None
                continue
            quiet_since = now() if quiet_since is None else quiet_since
            if now() - quiet_since < STEADY:
                continue
            # The last check holds the send lock and reads the screen again, so a message sent a moment ago keeps the tab.
            if not lock.acquire(timeout=2):
                continue
            try:
                current, match = same_tab(entry, sessions, identity)
                if match == 'changed':
                    outcome = 'gone'
                    break
                if match == 'unsure' or not helper_close.is_quiet(fresh(current), current):
                    quiet_since = None
                    continue
                import undo  # here: undo.py imports helper_close, which this module imports
                import undo_store
                name = current.get('pane_name') or current.get('agent_name') or current.get('label') or ''
                busy_again = False

                def still_quiet():
                    nonlocal busy_again
                    live, live_match = same_tab(entry, sessions, identity)
                    if live_match == 'changed':
                        return False
                    if live_match == 'unsure' or not helper_close.is_quiet(fresh(live), live):
                        busy_again = True
                        return False
                    return True

                with undo_store.acting('agent', name), backlog_release.budget():
                    closed = undo.capture_safe(pane, run, [current])
                    try:
                        undo.close_tab(pane, run, closed, name or pane,
                                       close=_kill_guard(pane, run, identity, expired, still_quiet))
                    except undo.CloseInterrupted as exc:
                        if not exc.stale:
                            raise
                        if busy_again and not expired():
                            quiet_since = None
                            continue
                        outcome = 'timeout' if expired() else 'gone'
                        break
                    audit.record('tab.close', f"Closed tab {(closed or {}).get('name') or name or pane}",
                                 actor=actor, pane=pane)
                outcome = 'closed'
                break
            finally:
                lock.release()
    except Exception as exc:  # a failed close must not kill the server thread silently
        return _finish(pane, 'failed', exc)
    return _finish(pane, outcome)

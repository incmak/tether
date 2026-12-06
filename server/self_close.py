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
        print(f'self close: could not read saved closes: {exc!r}', file=sys.stderr)
        return {}


def _valid(pane, record):
    if not helper_close.PANE.fullmatch(pane) or not isinstance(record, dict):
        return False
    at = record.get('at')
    thread = record.get('thread', False)
    return (isinstance(record.get('agent'), str)
            and (thread is None or isinstance(thread, str))
            and type(at) in (int, float) and math.isfinite(at)
            and isinstance(record.get('actor'), dict))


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
                records[pane] = dict(agent=entry['agent'], thread=entry.get('thread'), at=at, actor=actor)
                _write(records)
            except OSError as exc:
                raise RuntimeError('Tether could not save the close for this tab. Try again.') from exc
            job = lambda: watch(entry, run, status, sessions=sessions, lock=lock,
                                fresh=fresh, sleep=sleep, now=now, wall=wall, deadline=at + WAIT, actor=actor)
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
            if current is not None:
                if not _same_identity(record, current):
                    return _finish(pane, 'gone')
                if status(current).get('state') not in (None, 'Unavailable', 'Unknown'):
                    break
            error = None
        except Exception as exc:  # discovery can fail while the server starts: keep the close and look again
            error = exc
        sleep(POLL)
    else:
        return _finish(pane, 'failed', error) if error is not None else _finish(pane, 'timeout')
    return watch(current, run, status, sessions=sessions, lock=lock, fresh=fresh, sleep=sleep, now=now,
                 wall=wall, deadline=deadline, actor=record['actor'])


def _same_identity(entry, current):
    return current.get('agent') == entry.get('agent') and current.get('thread') == entry.get('thread')


def same_tab(entry, sessions):
    """The live entry for this pane when it still runs the same agent and conversation, else None.
    tmux can reuse a pane id, and a pane can change conversations while the close waits."""
    current = next((item for item in sessions() if item['id'] == entry['id']), None)
    return current if current is not None and _same_identity(entry, current) else None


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
          deadline=None, wall=time.time):
    """'closed', 'gone' (the pane ended or changed first), 'timeout' or 'failed'."""
    pane = entry['id']
    outcome = 'timeout'
    try:
        if deadline is None:
            deadline = wall() + WAIT
        quiet_since = None
        while wall() < deadline:
            sleep(POLL)
            state = status(entry).get('state')
            if wall() >= deadline:
                break
            if state == 'Unavailable':
                outcome = 'gone'
                break
            if state not in helper_close.QUIET:
                quiet_since = None
                continue
            quiet_since = now() if quiet_since is None else quiet_since
            if now() - quiet_since < STEADY:
                continue
            # The last check holds the send lock and reads the screen again, so a message sent a moment ago keeps the tab.
            if not lock.acquire(timeout=2):
                continue
            try:
                current = same_tab(entry, sessions)
                if current is None:
                    outcome = 'gone'
                    break
                if fresh(current).get('state') not in helper_close.QUIET:
                    quiet_since = None
                    continue
                if wall() >= deadline:
                    break
                import undo  # here: undo.py imports helper_close, which this module imports
                import undo_store
                name = current.get('pane_name') or current.get('agent_name') or current.get('label') or ''
                with undo_store.acting('agent', name), backlog_release.budget():
                    closed = undo.capture_safe(pane, run, [current])
                    if wall() >= deadline:
                        break
                    undo.close_tab(pane, run, closed, name or pane)
                    audit.record('tab.close', f"Closed tab {(closed or {}).get('name') or name or pane}",
                                 actor=actor, pane=pane)
                outcome = 'closed'
                break
            finally:
                lock.release()
    except Exception as exc:  # a failed close must not kill the server thread silently
        return _finish(pane, 'failed', exc)
    return _finish(pane, outcome)

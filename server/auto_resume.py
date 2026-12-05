"""Remember open conversations and resume them once after a tmux server loss.

All terminal access is injected. The store lock covers only snapshot access;
discovery, terminal commands, transcript reads and sleeps run outside it.
One exception: _keys covers the last ownership check and the resume keys, and a close
(_forget) takes it too. So a close either runs before that check, and no keys go, or waits
until the keys are in and then removes the tab. Lock order: _keys, then _lock.
A restored shell that a tab claimed is not the chat until its keys are in: a close of it before then sends
the tab back to pending for a new pane (_detach).
Every close of a tab runs in the server process, so a thread lock is enough.

A pane or session id names a pane or session only on the tmux server that made it: a new server
starts again at %0 and $0. So every tmux command of a launch or a verify goes through _bound, which
makes tmux check the server id and run the command in one step. A saved pane id belongs to the saved
server; only tick moves that server on, and it clears the pane ids when it does. Tombstones of pane
and session ids carry the server of the close.
"""
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time

import groups
import history
import paths
import prefs_sync
import side_shells
from terminal_input import NAME_HELP, UUID, new_window_after, resume_command, valid_name

TICK = 2
CLOSE_AFTER = 3
VERIFY_SECS = 60
MAX_PASS = 20
GAP = 1.5
OPTIONS = ('@chat_name', '@chat_name_at', '@chat_name_auto', '@chat_name_by', '@chat_icon', '@chat_icon_by',
           '@project_rev', '@worktree', '@group', '@tether_role', '@group_by',
           '@tether_done', '@tether_reopened', '@tether_done_at', '@tether_done_by')
SESSION_OPTIONS = ('@project', '@groups')  # @groups: the session's groups (groups.py), so restored @group labels resolve
_STATES = ('open', 'pending', 'resuming', 'failed', 'deferred')
_FORMAT = '\t'.join('#{' + field + '}' for field in
                    ('pane_id', *OPTIONS, *SESSION_OPTIONS))
SHELLS = frozenset(('bash', 'dash', 'fish', 'ksh', 'sh', 'zsh'))
RESTORE_SECS = 30  # tmux-continuum restores its windows within this time of the server start
PROMPT_SECS = 5  # a new shell draws its prompt within this time; later output means a person typed or ran something
_RESTORED = '\t'.join('#{' + field + '}' for field in
                      ('pane_id', 'window_index', 'pane_index', 'pane_current_command', 'pane_current_path',
                       '@chat_name', '@tether_role', 'window_activity', 'start_time', 'pane_pid', 'pid', 'pane_in_mode',
                       'pane_synchronized', 'pane_input_off'))

_lock = threading.Lock()
_keys = threading.Lock()  # held from the last ownership check through the resume keys; _forget waits on it
_wake = threading.Event()
_tombstones = {}  # thread, or (server, pane or session id): expiry. Server None: the close's server is not known.
_cache = (None, {})
_DONE = 'tether-auto-resume-same-server'
_OTHER = 'tether-auto-resume-other-server'


class ServerChanged(Exception):
    """The tmux server is not the one that a launch or verify read its pane and session ids from."""


def _path():
    return paths.CACHE / 'open-tabs.json'


def _empty():
    return {'version': 1, 'server': None, 'tabs': {}}


def _number(value):
    return type(value) is int or type(value) is float and math.isfinite(value)


def _valid_tab(thread, tab):
    if not (isinstance(thread, str) and UUID.fullmatch(thread) and isinstance(tab, dict)
            and tab.get('thread') == thread and tab.get('agent') in ('claude', 'codex')
            and tab.get('state') in _STATES):
        return False
    strings = ('pane', 'session', 'session_id', 'folder', 'name', 'icon', 'error', 'transcript')
    return (all(isinstance(tab.get(key), str) for key in strings)
            and (tab.get('profile') is None or isinstance(tab['profile'], str))
            and isinstance(tab.get('order'), list) and len(tab['order']) == 2
            and all(type(value) is int for value in tab['order'])
            and all(type(tab.get(key)) is bool for key in ('working', 'stopped'))
            and _number(tab.get('started'))
            and (tab.get('missing_since') is None or _number(tab['missing_since']))
            and type(tab.get('offset')) is int and tab['offset'] >= 0
            and type(tab.get('reused', False)) is bool
            and type(tab.get('claimed', False)) is bool
            and all(isinstance(tab.get(key), dict) and all(
                opt in allowed and isinstance(value, str) and value
                for opt, value in tab[key].items())
                for key, allowed in (('options', OPTIONS), ('session_options', SESSION_OPTIONS))))


def _read():
    try:
        with _path().open(encoding='utf-8') as stream:
            saved = json.load(stream)
        if not (isinstance(saved, dict) and type(saved.get('version')) is int and saved['version'] == 1
                and isinstance(saved.get('tabs'), dict)
                and (saved.get('server') is None or isinstance(saved['server'], str)
                     and re.fullmatch(r'\d+:\d+', saved['server']))):
            return _empty()
        tabs = {thread: tab for thread, tab in saved['tabs'].items() if _valid_tab(thread, tab)}
        for tab in tabs.values():
            if tab['state'] == 'deferred':
                tab.update(state='pending', error='')
        return dict(version=1, server=saved.get('server'), tabs=tabs)
    except (OSError, ValueError, UnicodeError, RecursionError):
        return _empty()


def _write(saved):
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(saved, stream, allow_nan=False)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _edit(change):
    with _lock:
        saved = _read()
        before = json.dumps(saved, sort_keys=True)
        result = change(saved)
        if json.dumps(saved, sort_keys=True) != before:
            _write(saved)
        return result


def _tab(thread):
    with _lock:
        return _read()['tabs'].get(thread)


def saved_tab(pane):
    """The snapshot of an open Claude or Codex tab by its pane id, or None. undo.py reads it before a close."""
    if not isinstance(pane, str) or not pane:
        return None
    with _lock:
        return next((dict(tab) for tab in _read()['tabs'].values() if tab['pane'] == pane and not tab.get('claimed')), None)


def _update(thread, **fields):
    def change(saved):
        tab = saved['tabs'].get(thread)
        if tab is not None:
            tab.update(fields)
            return True
        return False
    return _edit(change)


def _tmux(run, *args, check=False):
    return run([paths.TMUX, *args], check=check, capture_output=True, text=True, timeout=5)


def _no_server(result, *, gone=False):
    """True when the tmux client found no server. gone: also when the server exited while the client talked to it.
    Only whole client lines count: other errors can quote a session name, and a name can read like these lines."""
    lines = result.stderr.lower().splitlines() if result.returncode else []
    return any(line.startswith('no server running')
               or line.startswith('error connecting to ') and line.endswith('(no such file or directory)')
               or gone and line in ('server exited unexpectedly', 'lost server', 'server exited')
               for line in lines)


def server_id(*, run=subprocess.run):
    try:
        result = _tmux(run, 'display-message', '-p', '#{pid}:#{start_time}')
        identifier = result.stdout.strip()
        if result.returncode == 0 and re.fullmatch(r'\d+:\d+', identifier):
            return 'up', identifier
        if _no_server(result):
            return 'none', None
    except (OSError, subprocess.SubprocessError):
        pass
    return 'unknown', None


def _quote(arg):
    """One argument for the tmux command parser, read back as the argv form reads it. A lone ; separates commands.
    No newline goes inside the quotes: after one, the parser drops indentation, comments and a backslash newline,
    and a comment would hide the closing quote. Outside the quotes, \\n is a newline."""
    if arg == ';':
        return arg
    return "'" + arg.replace("'", "'\\''").replace('\n', "'\\n'") + "'"


def _bound(run, server):
    """A run for tmux commands that act only on the tmux server with the id server ("pid:start_time").

    A check of the server before a command cannot stop it: the server can change between the two. So tmux checks
    the id and runs the command in one if-shell. The command then prints _DONE, which proves that it ran; another
    server prints _OTHER instead. _OTHER, or no server, raises ServerChanged. Any other result, also one with
    neither line, returns or raises as a tmux error does: the command may have run on this server."""
    if not (isinstance(server, str) and re.fullmatch(r'\d+:\d+', server)):
        raise ValueError('A tmux server id is needed.')

    def bound(argv, *, check=False, timeout=5, **_):
        if not argv or argv[0] != paths.TMUX:
            raise ValueError('Only tmux commands can be bound to a tmux server.')
        commands = ' '.join(map(_quote, argv[1:])) + ' ; display-message -p ' + _DONE
        result = run([paths.TMUX, 'if-shell', '-F', '#{==:#{pid}:#{start_time},' + server + '}', commands,
                      'display-message -p ' + _OTHER], capture_output=True, text=True, timeout=timeout)
        output, done = result.stdout, _DONE + '\n'
        if result.returncode == 0:
            if output == _OTHER + '\n':
                raise ServerChanged('The tmux server changed.')
            if output == done or output.endswith('\n' + done):
                return subprocess.CompletedProcess(argv, 0, output[:-len(done)], result.stderr)
            result = subprocess.CompletedProcess(argv, 1, output, 'tmux did not confirm the command.')
        elif _no_server(result, gone=True):
            raise ServerChanged('The tmux server stopped.')
        if check:
            raise subprocess.CalledProcessError(result.returncode, argv, output, result.stderr)
        return subprocess.CompletedProcess(argv, result.returncode, output, result.stderr)
    return bound


def _closed(server, *keys):
    """True when a close named one of these pane or session ids on this server, or on a server it could not tell."""
    return any((server, key) in _tombstones or (None, key) in _tombstones for key in keys if key)


def enabled():
    return prefs_sync.load()['prefs'].get('autoResume', True) is not False


def _entries(entries):
    return entries() if callable(entries) else entries


def _session(entry):
    return entry.get('label', '').rsplit(':', 1)[0]


def _eligible(entry):
    thread = entry.get('thread')
    return (entry.get('agent') in ('claude', 'codex') and entry.get('writable') is True
            and isinstance(thread, str) and UUID.fullmatch(thread)
            and not entry.get('pending_conversation') and not entry.get('friday_draft') and not entry.get('canary')
            and _session(entry) != side_shells.SESSION)


def _prune(now):
    for key in list(_tombstones):
        if _tombstones[key] <= now:
            del _tombstones[key]


def _blocked(entry, server):
    return entry.get('thread') in _tombstones or _closed(server, entry.get('id'), entry.get('tmux_session'))


def _archived(entry, prefs, display_dir):
    archived = prefs.get('archived', {})
    if archived.get(entry.get('tmux_session')) == _session(entry):
        return True
    tab = prefs.get('archivedTabs', {}).get(entry.get('id'))
    return (isinstance(tab, dict) and tab.get('dir') == display_dir(entry)
            and (not tab.get('thread') or not entry.get('thread') or tab['thread'] == entry['thread']))


def _pane_rows(*, run):
    result = _tmux(run, 'list-panes', '-a', '-F', _FORMAT, check=True)
    rows = {}
    for line in result.stdout.splitlines():
        fields = line.split('\t')
        if len(fields) == len(OPTIONS) + len(SESSION_OPTIONS) + 1:
            pane, *values = fields
            rows[pane] = dict(zip((*OPTIONS, *SESSION_OPTIONS), values))
    return rows


def _started(pid):
    """The start time of a process in seconds since the epoch, or None where /proc cannot tell.

    The boot time it builds on drifts from the wall clock by a few seconds, so compare two of these values
    with each other, not with a tmux time."""
    try:
        with open('/proc/%d/stat' % int(pid), encoding='ascii') as stream:
            ticks = int(stream.read().rsplit(')', 1)[1].split()[19])
        with open('/proc/stat', encoding='ascii') as stream:
            boot = next(int(line.split()[1]) for line in stream if line.startswith('btime '))
        return boot + ticks / os.sysconf('SC_CLK_TCK')
    except (OSError, ValueError, IndexError, StopIteration):
        return None


def _restoring(run, now):
    """True while tmux-continuum may still restore windows into a new tmux server."""
    result = _tmux(run, 'display-message', '-p', '#{start_time}\t#{@continuum-restore}')
    start, _, restore = result.stdout.strip().partition('\t')
    # A clock stepped back before the server start does not hold resumes back.
    return result.returncode == 0 and restore == 'on' and start.isdigit() and 0 <= now - int(start) < RESTORE_SECS


def _restored_shell(tab, *, run):
    """The idle shell that a tmux restore (tmux-resurrect or tmux-continuum) put where this tab's agent ran, or None.

    A restore brings back the windows but not the agents in them. Resuming into a new window would leave that
    shell as an empty duplicate tab. A match needs tmux-continuum restore on, the same session, window.pane
    position and folder, a shell in the foreground that takes keys (not in copy mode, not synchronized with
    other panes, input not disabled), and no @chat_name or @tether_role. The shell must have started
    within RESTORE_SECS of the tmux server, so a shell a person opens later does not match. Its window must have
    had no output after the prompt: a typed draft or a command updates window_activity.
    Returns (pane, (shell pid, window_activity)). The caller claims the pane with _claim. Right before the keys,
    _ours checks that the shell, the activity and the key state did not change.

    Known limits: a shell a person opens at that same position within RESTORE_SECS of the server start, or a
    draft typed within PROMPT_SECS of the shell start, looks like a restored shell. A restore slower than
    RESTORE_SECS, or a host without /proc (macOS), falls back to a new window and keeps the duplicate. A draft
    typed in the instant between the last check and the keys still gets Enter. When _ours refuses after the
    option writes, the tab ends as failed and Retry opens a new window. Output paused with Ctrl+S does not
    update window_activity, so a draft typed then also gets Enter.
    run must be bound to one tmux server (_bound): a new server reuses pane ids."""
    result = _tmux(run, 'list-panes', '-s', '-t', '=' + tab['session'] + ':', '-F', _RESTORED)
    restore = _tmux(run, 'show-options', '-gqv', '@continuum-restore')
    if result.returncode or restore.stdout.strip() != 'on':
        return None
    folder = os.path.realpath(tab['folder'])
    for line in result.stdout.splitlines():
        fields = line.split('\t')
        if len(fields) != 14:
            continue
        pane, window, index, command, cwd, name, role, activity, start, pid, server, *keys = fields
        if not ([window, index] == [str(part) for part in tab['order']]
                and command in SHELLS and cwd and os.path.realpath(cwd) == folder and not name and not role and keys == ['0', '0', '0']
                and activity.isdigit() and start.isdigit() and pid.isdigit() and server.isdigit()):
            continue
        shell, began = _started(pid), _started(server)
        if shell is None or began is None:
            continue
        after = shell - began  # seconds from the tmux server start to the shell start
        if 0 <= after <= RESTORE_SECS and -1 <= int(activity) - int(start) - after <= PROMPT_SECS:
            return pane, (pid, activity)
    return None


def _owns(thread, pane, server, *, reused, now):
    """True when the resuming tab still holds pane and no close named the pane, its session or the thread."""
    with _lock:
        _prune(now)
        tab = _read()['tabs'].get(thread)
        return (tab is not None and tab['state'] == 'resuming' and tab['pane'] == pane
                and bool(tab.get('reused')) == reused
                and thread not in _tombstones and not _closed(server, pane, tab['session_id']))


def _ours(thread, pane, seen, server, *, run, now):
    """True when the tab still claims the reused pane and tmux still shows the same idle shell in it.
    seen is (shell pid, window_activity) from _restored_shell: new output since then means a person typed."""
    if not _owns(thread, pane, server, reused=True, now=now):
        return False
    result = _tmux(run, 'display-message', '-p', '-t', pane,
                   '#{pane_pid}\t#{pane_current_command}\t#{window_activity}'
                   '\t#{pane_in_mode}\t#{pane_synchronized}\t#{pane_input_off}')
    fields = result.stdout.strip().split('\t')
    return (result.returncode == 0 and len(fields) == 6 and fields[1] in SHELLS
            and (fields[0], fields[2]) == seen and fields[3:] == ['0', '0', '0'])


def _claim(thread, pane, server, *, now):
    """Give a restored shell to a resuming tab. Refuse when another tab owns it or a close named it."""
    def change(saved):
        _prune(now)
        tab = saved['tabs'].get(thread)
        if (tab is None or tab['state'] != 'resuming' or _closed(server, pane)
                or any(other['pane'] == pane for other in saved['tabs'].values())):
            return False
        tab.update(pane=pane, reused=True, claimed=True)  # claimed until the keys go (launch, under _keys)
        return True
    return _edit(change)


def _detach(tab):
    """Send a tab back to pending when the restored shell it claimed closes or ends before the keys. That shell never
    ran the chat, whatever the tab's state (resuming, or failed before the keys), so the chat waits for a new pane."""
    tab.update(state='pending', error='', pane='', reused=False, claimed=False)


def _record(thread, pane, server, *, now):
    """Save the new pane on the resuming tab before any keys, so a close of that pane finds the tab.
    A close that named the pane first means the person closed this tab: drop it like _forget does."""
    def change(saved):
        _prune(now)
        tab = saved['tabs'].get(thread)
        if tab is None or tab['state'] != 'resuming':
            return False
        if _closed(server, pane) or thread in _tombstones:
            del saved['tabs'][thread]
            _tombstones.update({key: now + 30 for key in (thread, (server, pane))})
            return False
        tab.update(pane=pane, reused=False, claimed=False)
        return True
    return _edit(change)


def _drop_closed(thread, pane, server, *, now, error=None, state='failed'):
    """True when the tab is gone. A close that named its pane, session or thread during the launch drops it here,
    so the person sees no failure for a tab they closed. With error, a tab that no close named gets state and error
    in the same edit, so a close between the check and that change cannot be overwritten."""
    def change(saved):
        _prune(now)
        tab = saved['tabs'].get(thread)
        if tab is None:
            return True
        if tab['state'] == 'pending' and pane and tab['pane'] != pane:
            return True  # A close of the claimed shell sent the tab back to wait for a new pane (_detach).
        if thread not in _tombstones and not _closed(server, pane, tab['pane'], tab['session_id']):
            if error is not None:
                tab.update(state=state, error=error)
            return False
        del saved['tabs'][thread]
        _tombstones[thread] = now + 30
        if pane:
            _tombstones[(server, pane)] = now + 30
        return True
    return _edit(change)


def _launch_server(run):
    """The tmux server this launch may act on: the saved one, or None when tmux was down at the last tick and still
    is. Then only a new session may start, and it reports its own server. Otherwise raise ServerChanged: the next
    tick sees the change and clears the saved pane ids first."""
    with _lock:
        saved = _read()['server']
    kind, current = server_id(run=run)
    if saved is None and kind == 'none':
        return None
    if saved is not None and kind == 'up' and current == saved:
        return saved
    raise ServerChanged('The tmux server changed.')


def _new_session(tab, run, server):
    """Start the tab's tmux session. Returns (pane, server id). With no server, new-session starts one and reports
    its id in the same command; with a server, _bound keeps the session on it."""
    if not valid_name(tab['session']):
        raise ValueError(NAME_HELP)
    if server is None:
        result = run([*paths.tmux_new_session(), 'new-session', '-d', '-s', tab['session'], '-c', tab['folder'],
                      '-P', '-F', '#{pane_id}\t#{pid}:#{start_time}'], capture_output=True, text=True, timeout=5)
    else:
        result = _tmux(_bound(run, server), 'new-session', '-d', '-s', tab['session'], '-c', tab['folder'],
                       '-P', '-F', '#{pane_id}\t' + server)
    if result.returncode:
        raise RuntimeError('A session with that name already exists.' if 'duplicate session' in result.stderr
                           else 'Could not create the tmux session.')
    fields = result.stdout.strip().split('\t')
    if len(fields) != 2 or not re.fullmatch(r'%\d+', fields[0]) or not re.fullmatch(r'\d+:\d+', fields[1]):
        raise RuntimeError('Session creation could not be confirmed. Refresh the tabs before retrying.')
    return fields[0], fields[1]


def _adopt(server):
    """Save the server that a launch started, when tmux was down at the last tick. False when another is saved."""
    def change(saved):
        if saved['server'] not in (None, server):
            return False
        saved['server'] = server
        return True
    return _edit(change)


def _order(position):
    try:
        window, pane = position.split('.')
        return [int(window), int(pane)]
    except (AttributeError, ValueError):
        return [0, 0]


def tick(*, entries, folder_of, status_of, display_dir, run=subprocess.run,
         now=time.time, sleep=time.sleep, on_change=lambda: None):
    kind, identifier = server_id(run=run)
    if kind == 'unknown':
        return
    stamp = now()
    active = enabled()

    def loss(saved):
        if saved['server'] is not None and (kind == 'none' or saved['server'] != identifier):
            if not active:
                saved['tabs'].clear()
            else:
                for thread, tab in list(saved['tabs'].items()):
                    tab.update(pane='', session_id='', claimed=False)
                    if (tab['state'] == 'open' and tab['missing_since'] is not None
                            and stamp - tab['missing_since'] > CLOSE_AFTER):
                        del saved['tabs'][thread]
                    elif tab['state'] in ('open', 'resuming'):
                        tab.update(state='pending', missing_since=None, stopped=tab['stopped'] or tab['working'])
            saved['server'] = identifier
        elif saved['server'] is None and kind == 'up':
            saved['server'] = identifier
    _edit(loss)  # Persist the loss before any command can start a conversation.

    def turned_off(saved):
        # Off means nothing waits to come back: no notice, and a Retry cannot leave a tab pending for ever.
        for thread, tab in list(saved['tabs'].items()):
            if tab['state'] != 'open':
                del saved['tabs'][thread]
    if not active:
        _edit(turned_off)

    if kind == 'up':
        live = _entries(entries)
        if server_id(run=run) != ('up', identifier):
            return
        bound = _bound(run, identifier)
        try:
            rows = _pane_rows(run=bound)
        except ServerChanged:
            return  # The next tick sees the new server.
        prefs = prefs_sync.load()['prefs']
        archived_sessions = {_session(entry) for entry in live
                             if prefs.get('archived', {}).get(entry.get('tmux_session')) == _session(entry)}
        refreshed, archived = {}, set()
        for entry in live:
            if not _eligible(entry):
                continue
            thread = entry['thread']
            if _archived(entry, prefs, display_dir):
                archived.add(thread)
                continue
            folder = folder_of(entry) or ''
            try:
                working = status_of(entry).get('state') == 'Working'
            except (FileNotFoundError, ProcessLookupError):
                continue  # The pane process can exit after discovery.
            row = rows.get(entry['id'], {})
            refreshed[thread] = dict(
                thread=thread, agent=entry['agent'], profile=entry.get('codex_profile'), pane=entry['id'],
                session=_session(entry), session_id=entry.get('tmux_session', ''),
                order=_order(entry.get('position')),
                folder=folder, name=row.get('@chat_name') or entry.get('pane_name') or '',
                icon=entry.get('pane_icon') or '', options={opt: row[opt] for opt in OPTIONS if row.get(opt)},
                session_options={opt: row[opt] for opt in SESSION_OPTIONS if row.get(opt)},
                working=working, state='open', error='', started=0,
                missing_since=None, stopped=False, offset=0, transcript=entry.get('transcript') or '')

        # Terminal probes and cleanup must stay outside the snapshot lock.
        with _lock:
            tabs = _read()['tabs'].values()
            verifying = [tab for tab in tabs if tab['state'] == 'resuming' and tab['thread'] not in refreshed]
            # A claimed shell that ended before any keys never ran the chat: it waits for a new pane (_detach).
            ended = {tab['thread']: tab['pane'] for tab in tabs if tab.get('claimed')
                     and tab['state'] in ('resuming', 'failed') and tab['pane'] not in rows}
        failed = {}
        try:
            for tab in verifying:
                pane = tab['pane']
                age = stamp - tab['started']
                if tab['thread'] in ended:
                    continue
                elif pane not in rows:
                    failed[tab['thread']] = 'The resumed pane has ended.'
                elif age >= VERIFY_SECS:
                    entry = next((entry for entry in live if entry['id'] == pane), None)
                    if entry and entry.get('agent') == 'shell':
                        screen = _tmux(bound, 'capture-pane', '-p', '-t', pane).stdout
                        lines = [line.strip() for line in screen.splitlines() if line.strip()]
                        failed[tab['thread']] = lines[-1][:160] if lines else 'The resume command exited.'
                        if not tab.get('reused'):  # A restored shell was there before the resume; leave it.
                            _tmux(bound, 'kill-pane', '-t', pane)
                    elif age >= 5 * VERIFY_SECS or not entry or not entry.get('pending_conversation'):
                        failed[tab['thread']] = 'Could not verify the resumed conversation.'
        except ServerChanged:
            return

        def sync(saved):
            _prune(stamp)
            for thread in archived:
                saved['tabs'].pop(thread, None)
            for thread, fresh in refreshed.items():
                entry = next(entry for entry in live if entry.get('thread') == thread)
                if _blocked(entry, identifier):
                    continue
                old = saved['tabs'].get(thread, {})
                fresh.update(stopped=old.get('stopped', False), offset=old.get('offset', 0),
                             started=old.get('started', 0))
                if fresh['stopped']:
                    fresh['working'] = False
                saved['tabs'][thread] = fresh
            for thread, tab in list(saved['tabs'].items()):
                if tab['state'] == 'pending' and tab['session'] in archived_sessions:
                    del saved['tabs'][thread]
                    continue
                if thread in refreshed:
                    continue
                if tab['state'] == 'open':
                    if tab['missing_since'] is None:
                        tab['missing_since'] = stamp
                    elif stamp - tab['missing_since'] >= CLOSE_AFTER:
                        del saved['tabs'][thread]
                elif tab['state'] == 'resuming' and thread in failed:
                    tab.update(state='failed', error=failed[thread])
            for thread, pane in ended.items():
                tab = saved['tabs'].get(thread)
                if tab and tab.get('claimed') and tab['pane'] == pane and tab['state'] in ('resuming', 'failed'):
                    _detach(tab)
        _edit(sync)

    if active and launch(entries=entries, run=run, now=now, sleep=sleep):
        on_change()


def _options(tab, pane, session_id, *, run):
    # Set the name first: the tmux_names rename hook must see the saved name.
    options = tab['options']
    name = options.get('@chat_name') or tab['name']
    if name:
        _tmux(run, 'set-option', '-p', '-t', pane, '@chat_name', name, check=True)
    if tab['session_options'].get('@groups'):
        try:  # before the labels, so @group points to a real group
            groups.restore(session_id, tab['session_options']['@groups'], run)
        except (ValueError, OSError, subprocess.SubprocessError):
            pass  # the tab still resumes; it shows in Unstacked
    for opt in OPTIONS[1:]:
        if options.get(opt):
            _tmux(run, 'set-option', '-p', '-t', pane, opt, options[opt], check=True)
    if tab['session_options'].get('@project'):
        _tmux(run, 'set-option', '-t', session_id, '@project', tab['session_options']['@project'], check=True)
    if tab['name']:
        _tmux(run, 'rename-window', '-t', pane, tab['name'], check=True)
        _tmux(run, 'set-option', '-w', '-t', pane, 'automatic-rename', 'off', check=True)


def apply_options(tab, pane, session_id, *, run=subprocess.run):
    """Give a reopened pane the names, stack and project of a saved tab (undo.py)."""
    _options(tab, pane, session_id, run=run)


def launch(*, entries, run=subprocess.run, now=time.time, sleep=time.sleep):
    def select(saved):
        stamp = now()
        if any(tab['state'] == 'resuming' and 0 <= stamp - tab['started'] < VERIFY_SECS
               for tab in saved['tabs'].values()):
            return []
        pending = sorted((tab for tab in saved['tabs'].values() if tab['state'] == 'pending'),
                         key=lambda tab: (tab['session'], tab['order']))
        return [tab['thread'] for tab in pending[:MAX_PASS]]
    try:
        if _restoring(run, now()):
            return False  # The restore may still bring back the shells these tabs would reuse.
        selected = _edit(select)
    except Exception:
        return False  # Without a durable claim, no conversation may start.
    launched = False
    for index, thread in enumerate(selected):
        pane = server = None
        cleanup = False
        try:
            tab = _tab(thread)
            if tab is None or tab['state'] != 'pending':
                continue
            try:
                server = _launch_server(run)
            except ServerChanged:
                break  # The tab stays pending; the next tick sees the new server first.
            bound = _bound(run, server) if server else None
            try:
                listed = _entries(entries)
            except (OSError, subprocess.SubprocessError):
                continue  # Discovery failed, so nothing shows the thread is closed. The tab stays pending for the next tick.
            # discover reports a 'saved' row with no pane when tmux is down: that is not an open tab.
            live = next((entry for entry in listed if entry.get('thread') == thread and entry.get('id') != 'saved'), None)
            if live is not None:
                _update(thread, state='open', error='', missing_since=None, pane=live['id'], claimed=False,
                        session=_session(live), session_id=live.get('tmux_session', tab['session_id']))
                continue
            if tab['pane'] and bound and tab['pane'] in _pane_rows(run=bound):
                entry = next((entry for entry in listed if entry.get('id') == tab['pane']), None)
                if entry is None or entry.get('agent') != 'shell':
                    _update(thread, state='resuming', started=now(), error='', claimed=False)  # it runs something
                    continue
            if not os.path.isdir(tab['folder']):
                raise ValueError('Folder not found: ' + tab['folder'])
            chat = history.find_chat(thread, agent=tab['agent'])
            # The chat list hides some threads that can still resume, such as `codex exec` ones.
            if chat is None and not os.path.isfile(tab['transcript']):
                raise ValueError('Conversation not found.')
            command = resume_command(thread, agent=tab['agent'], profile=tab['profile'])
            if not _update(thread, state='resuming', started=now(), error=''):
                continue
            panes = []
            if bound:
                existing = _tmux(bound, 'list-panes', '-s', '-t', '=' + tab['session'] + ':', '-F', '#{pane_id}')
                panes = existing.stdout.splitlines() if existing.returncode == 0 else []
            restored = _restored_shell(tab, run=bound) if panes else None
            shell_pid = None
            if restored and _claim(thread, restored[0], server, now=now()):
                pane, shell_pid = restored  # Not ours to remove on failure: it was there before this launch.
            elif panes:
                pane = new_window_after(panes[-1], bound, cwd=tab['folder'], group=tab['options'].get('@group', ''))
                cleanup = True
                if not _record(thread, pane, server, now=now()):
                    _tmux(bound, 'kill-pane', '-t', pane)
                    continue  # Closed while the window opened.
            else:
                pane, server = _new_session(tab, run, server)
                if not _adopt(server):
                    raise ServerChanged('The tmux server changed.')
                bound = _bound(run, server)
                # The keys go right after the session starts, before any tab names its pane; the shell buffers them.
                # A close in those milliseconds only leaves a failed tab that Dismiss removes. So does a session
                # close before the window or session opens: no pane or session id links the tab to it yet (B940).
                _tmux(bound, 'send-keys', '-t', pane, '-l', command, ';', 'send-keys', '-t', pane, 'Enter', check=True)
                _record(thread, pane, server, now=now())
            session_id = _tmux(bound, 'display-message', '-p', '-t', pane, '#{session_id}', check=True).stdout.strip()
            if not re.fullmatch(r'\$\d+', session_id):
                raise RuntimeError('Could not read the tmux session of the resumed tab.')
            # A session close matches tabs by session id, so save it before the options and keys too.
            _update(thread, session_id=session_id)
            # For a new session the keys are in already. The launcher reads @project after the shell starts.
            _options(tab, pane, session_id, run=bound)
            if panes:
                # The project launcher needs the options before these shell keys.
                # A close waits on _keys, so the tab stays ours from this check until the keys are in.
                with _keys:
                    if shell_pid is not None:
                        if not _ours(thread, pane, shell_pid, server, run=bound, now=now()):
                            _drop_closed(thread, pane, server, now=now())  # A changed shell has no tombstone: it fails later.
                            continue  # Closed or replaced since the claim: leave the pane alone.
                        if not _update(thread, claimed=False):  # From here a close of this pane closes the chat.
                            continue
                        # One tmux command list, so no other client command runs between the text and Enter.
                        try:
                            _tmux(bound, 'send-keys', '-t', pane, '-l', command, ';', 'send-keys', '-t', pane, 'Enter',
                                  check=True)
                        except BaseException:
                            _update(thread, claimed=True)  # Before _keys ends: a waiting close finds no chat ran.
                            raise
                    elif not _owns(thread, pane, server, reused=False, now=now()):
                        _tmux(bound, 'kill-pane', '-t', pane)  # Closed since the window opened.
                        _drop_closed(thread, pane, server, now=now())
                        continue
                    else:
                        _tmux(bound, 'send-keys', '-t', pane, '-l', command, check=True)
                        _tmux(bound, 'send-keys', '-t', pane, 'Enter', check=True)
            transcript = tab['transcript'] or (chat or {}).get('transcript') or ''
            try:
                offset = os.path.getsize(transcript)
            except OSError:
                offset = 0
            _update(thread, pane=pane, session_id=session_id, transcript=transcript, offset=offset,
                    reused=shell_pid is not None)
            launched = True
        except Exception as exc:
            changed = isinstance(exc, ServerChanged)
            try:
                # A close during the launch is not a failure. Nor is a server change: the next tick sees the new
                # server and resumes the tab there.
                _drop_closed(thread, pane, server, now=now(), state='pending' if changed else 'failed',
                             error='' if changed else (str(exc).strip() or type(exc).__name__)[:160])
            except Exception:
                pass  # A failed save must not start the command or stop other tabs.
            if cleanup and pane:  # bound: on a changed server tmux refuses it
                try:
                    _tmux(bound, 'kill-pane', '-t', pane)
                except Exception:
                    pass
            if changed:
                break
        if index < len(selected) - 1:
            sleep(GAP)
    return launched


def _forget(*, pane=None, session_id=None, session_name=None, panes=(), server=None, now):
    """server: the tmux server of the closed pane or session, or None when it is not known."""
    def change(saved):
        _prune(now)
        # Saved pane and session ids belong to the saved server. A close on another server names other panes.
        here = server is None or server == saved['server']
        keys = {(server, key) for key in (pane, session_id, *panes) if key}
        sessions = {tab['session'] for tab in saved['tabs'].values()
                    if here and session_id is not None and tab['session_id'] == session_id}
        if session_name is not None:
            sessions.add(session_name)
        for thread, tab in list(saved['tabs'].items()):
            if here and pane and tab['pane'] == pane and tab.get('claimed'):
                _detach(tab)  # The person closed a restored shell that never got the keys, not the chat.
                continue
            if (here and (pane and tab['pane'] == pane or session_id is not None and tab['session_id'] == session_id)
                    or tab['state'] == 'pending' and tab['session'] in sessions):
                keys.add(thread)
                if tab['pane']:
                    # The pane is on the saved server. A close with no known server blocks it on every server.
                    keys.add((server if here else saved['server'], tab['pane']))
                del saved['tabs'][thread]
        _tombstones.update({key: now + 30 for key in keys})
    with _keys:  # A launch between its last check and its keys finishes first; one after this sees the change.
        _edit(change)


def _close_server(run):
    """The tmux server a close happens on, or None when tmux cannot tell."""
    kind, identifier = server_id(run=run)
    return identifier if kind == 'up' else None


def forget_pane(pane, *, run=subprocess.run, now=time.time):
    try:
        _forget(pane=pane, server=_close_server(run), now=now())
    except (OSError, subprocess.SubprocessError):
        pass


def forget_session(session_id, *, run=subprocess.run, now=time.time):
    # Install the session tombstone before the pane and name lookups can race discovery.
    try:
        server = _close_server(run)
        _forget(session_id=session_id, server=server, now=now())
        bound = _bound(run, server) if server else run  # Without an id, the closed ids get no server (_closed).
        result = _tmux(bound, 'display-message', '-p', '-t', session_id + ':', '#{session_name}')
        session_name = (result.stdout.strip() if result.returncode == 0 else '') or None
        panes = _tmux(bound, 'list-panes', '-s', '-t', session_id + ':', '-F', '#{pane_id}').stdout.splitlines()
        _forget(session_id=session_id, session_name=session_name, panes=panes, server=server, now=now())
    except (OSError, subprocess.SubprocessError, ServerChanged):
        pass


def _claude_prompt(record):
    if record.get('type') != 'user' or any(record.get(flag) is True for flag in (
            'isMeta', 'isSidechain', 'isCompactSummary', 'isVisibleInTranscriptOnly')):
        return False
    message = record.get('message')
    content = message.get('content') if isinstance(message, dict) else None
    if isinstance(content, str):
        return bool(content.strip())
    return isinstance(content, list) and any(
        isinstance(block, dict) and block.get('type') != 'tool_result' for block in content)


def new_turn(*, agent, transcript, offset):
    try:
        with open(transcript, 'rb') as stream:
            if stream.seek(0, 2) < offset:
                return False
            # An offset may point into an unfinished record. Only whole lines count.
            if offset:
                stream.seek(offset - 1)
                boundary = stream.read(1) == b'\n'
            else:
                boundary = True
            stream.seek(offset)
            data = stream.read(4 * 1024 * 1024)
        lines = data.split(b'\n')[:-1]
        if not boundary:
            lines = lines[1:]
        for line in lines:
            try:
                record = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(record, dict):
                continue
            if agent == 'claude' and _claude_prompt(record):
                return True
            payload = record.get('payload')
            if (agent == 'codex' and record.get('type') == 'event_msg'
                    and isinstance(payload, dict) and payload.get('type') == 'task_started'):
                return True
    except (OSError, ValueError, TypeError):
        pass
    return False


def overlay(entry, status):
    global _cache
    with _lock:
        try:
            info = _path().stat()
            key = (str(_path()), info.st_mtime_ns, info.st_size, info.st_ino)
        except OSError:
            key = None
        if _cache[0] != key:
            _cache = (key, _read()['tabs'])
        tab = _cache[1].get(entry.get('thread')) if key is not None else None
    if not tab or not tab['stopped']:
        return status
    if new_turn(agent=tab['agent'], transcript=tab['transcript'], offset=tab['offset']):
        def clear(saved):
            current = saved['tabs'].get(tab['thread'])
            if current and current['offset'] == tab['offset']:
                current['stopped'] = False
        _edit(clear)
        return status
    if status.get('state') in ('Approval', 'Input needed'):
        return status
    return dict(status, state='Stopped')


def restoring():
    """True while saved tabs wait to resume or are resuming. Their stacks must not look empty then (auto_stacks.watch)."""
    with _lock:
        return any(tab['state'] in ('pending', 'resuming') for tab in _read()['tabs'].values())


def notice():
    with _lock:
        tabs = [{key: tab[key] for key in ('thread', 'agent', 'name', 'folder', 'error', 'state')}
                for tab in _read()['tabs'].values() if tab['state'] == 'failed']
    return {'failed': len(tabs), 'tabs': tabs}


def retry():
    def change(saved):
        tabs = [tab for tab in saved['tabs'].values() if tab['state'] == 'failed']
        for tab in tabs:
            tab.update(state='pending', error='')
        return len(tabs)
    count = _edit(change)
    _wake.set()
    return count


def dismiss():
    def change(saved):
        threads = [thread for thread, tab in saved['tabs'].items() if tab['state'] == 'failed']
        for thread in threads:
            del saved['tabs'][thread]
        return len(threads)
    return _edit(change)


def watch(*, entries, folder_of, status_of, display_dir, on_change, run=subprocess.run):
    """Service-only watch. Tests call tick with fake terminal access instead."""
    while True:
        _wake.clear()
        try:
            tick(entries=entries, folder_of=folder_of, status_of=status_of,
                 display_dir=display_dir, on_change=on_change, run=run)
        except Exception as exc:
            print('Auto-resume: ' + str(exc), file=sys.stderr, flush=True)
        _wake.wait(TICK)

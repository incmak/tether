"""Sleep markers and conversation ownership shared by pane writers."""
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from threading import Lock
from time import monotonic

import pane_transition
import paths
import procinfo
from codex_provider import PROFILE_NAME
from terminal_input import UUID, resume_command

CHANGED = 'That tab now holds another chat. Reload and try again.'
OPTION = '@tether_sleep'
WAKING_ELSEWHERE = 'This chat is waking in another tab.'
ASLEEP_ELSEWHERE = 'This chat is asleep in another tab. Wake it there.'
KEEP_AWAKE = '@tether_keep_awake'
WAKE_SHELL = '@tether_wake_shell'
WAKE_NONCE = 'TETHER_WAKE_NONCE'
WAKE_FOLDER = 'TETHER_WAKE_FOLDER'
_BUILTIN_CD = f'builtin cd "${WAKE_FOLDER}" && '
_POSIX_CD = f'command cd "${WAKE_FOLDER}" && '
_WAKE_CD = {'bash': _BUILTIN_CD, 'zsh': _BUILTIN_CD, 'fish': _BUILTIN_CD, 'sh': _POSIX_CD, 'dash': _POSIX_CD}
_PANE_STATE_FORMAT = '#{pane_pid}\t#{pane_dead}\t#{@tether_sleep}'
_FORMAT_LITERAL = str.maketrans({'#': '#{a:35}', '}': '#}', ',': '#,'})
# tmux 3.4 expands ~ at the start of a word even inside double quotes (B577 round 12); \~ is a literal ~.
_TMUX_QUOTED = str.maketrans({'\\': r'\\', '"': r'\"', '$': r'\$', '~': r'\~', '\n': r'\n', '\r': r'\r'})
SLEEP_FIELDS = ('slept_at', 'freed_mb')
_PYTHON_NAME = re.compile(r'python3(?:\.\d+t?)?')


def placeholder_path(server_dir=Path(__file__).resolve().parent, home=None):
    """The script path Sleep starts the placeholder with, and the only one is_placeholder accepts. A release install
    names it through its managed `current` link (install.py): an update moves that link and prunes old releases
    (the tether script), so a tab put to sleep before an update still reads as the placeholder after it."""
    base = (paths.HOME if home is None else home) / '.local/share/tether'
    current = base / 'current'
    try:
        if (server_dir.parent.parent == (base / 'releases').resolve() and current.is_symlink()
                and current.resolve() == server_dir.parent):
            return str(current / 'server' / 'sleep_placeholder.py')
    except OSError:
        pass
    return str(server_dir / 'sleep_placeholder.py')


PLACEHOLDER = placeholder_path()
PUBLIC_FIELDS = ('agent', 'thread', 'profile', *SLEEP_FIELDS)
FIELDS = frozenset(('v', 'cwd', *PUBLIC_FIELDS))
_resume_lock = Lock()
_resume_reservations = {}
# B577 measured first screens at 1.8 s (Claude) and 0.9 s (Codex). Allow
# for a slower bind plus discovery, with the same 10 s budget as the resume probe.
RESUME_RESERVATION_SECONDS = 10


def literal(value):
    # tmux treats a trailing semicolon in an argv item as a command separator.
    return value[:-1] + r'\;' if value.endswith(';') else value


def directory(cwd):
    return literal(cwd.replace('#', '##'))  # tmux expands formats in -c


def valid_stats(stats):
    if not isinstance(stats, dict) or set(stats) != set(SLEEP_FIELDS):
        return False
    stamp, freed = stats['slept_at'], stats['freed_mb']
    return ((type(stamp) is int and stamp >= 0 or type(stamp) is float and stamp >= 0 and math.isfinite(stamp))
            and type(freed) is int and freed >= 0)


def _unique_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError('Duplicate marker field.')
    return value


def parse(raw):
    if not raw:
        return None
    try:
        data = json.loads(raw, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or set(data) != FIELDS:
        return None
    agent, thread, profile, cwd = (data[key] for key in ('agent', 'thread', 'profile', 'cwd'))
    if (type(data['v']) is int and data['v'] == 1 and agent in ('claude', 'codex')
            and isinstance(thread, str) and UUID.fullmatch(thread)
            and (profile is None or isinstance(profile, str) and PROFILE_NAME.fullmatch(profile))
            and isinstance(cwd, str) and os.path.isabs(cwd) and '\0' not in cwd
            and valid_stats({key: data[key] for key in SLEEP_FIELDS})):
        return data
    return None


def _option_json(value):
    # tmux's command parser escapes dollars in option values. Use JSON's own escape for them.
    return json.dumps(value, separators=(',', ':'), allow_nan=False).replace('$', r'\u0024')


def marker(agent, thread, profile, cwd, stats):
    return _option_json(dict(v=1, agent=agent, thread=thread, profile=profile, cwd=cwd, **stats))


def _runs_python(pid, program):
    """argv[0] names the Python that runs pid. An update can restart Tether with another Python (newer_python in the
    tether script), so a placeholder started before it may run under a different one: the kernel's exe decides."""
    if program == os.fsencode(sys.executable):
        return True
    try:
        exe = os.path.realpath(procinfo.exe(pid))
    except OSError:
        return False  # No /proc (macOS): only this server's own Python counts.
    named = os.fsdecode(program)
    return (os.path.isabs(named) and os.path.realpath(named) == exe
            and _PYTHON_NAME.fullmatch(os.path.basename(exe)) is not None)


def is_placeholder(pid):
    try:
        args = procinfo.argv(pid)
        # tmux execs python directly. A shell or another program carrying the path as data is insufficient.
        return len(args) >= 2 and args[1] == os.fsencode(PLACEHOLDER) and _runs_python(pid, args[0])
    except OSError:
        return False


def pane_state(run, pane, *, timeout=5):
    result = run([paths.TMUX, 'display-message', '-p', '-t', pane, _PANE_STATE_FORMAT],
                 capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        return None, True, ''
    fields = result.stdout.removesuffix('\n').split('\t', 2)
    if len(fields) != 3:
        return None, True, ''
    pid, dead, raw = fields
    return int(pid) if pid.isdigit() else None, dead == '1', raw


def set_marker(run, pane, raw):
    command = ['set-option', '-p', '-t', pane, OPTION, raw] if raw else ['set-option', '-pu', '-t', pane, OPTION]
    run([paths.TMUX, *command], check=True, capture_output=True, timeout=5)


def tmux_quote(word):
    return '"' + word.translate(_TMUX_QUOTED) + '"'


def tmux_equals(fmt, value):
    return '#{==:' + fmt + ',' + value.translate(_FORMAT_LITERAL) + '}'


def if_pane(run, pane, guard, command):
    return run([paths.TMUX, 'if-shell', '-F', '-t', pane, guard, command],
               check=True, capture_output=True, text=True, timeout=5).stdout.strip()


def if_pane_state(run, pane, pid, dead, marker, command):
    guard = tmux_equals(_PANE_STATE_FORMAT, f'{pid}\t{int(dead)}\t{marker}')
    return if_pane(run, pane, guard, command)


def _update_pane_option(run, pane, pid, dead, marker, option, raw):
    command = f'set-option -p -t {pane} {option} {tmux_quote(raw)}' if raw else f'set-option -pu -t {pane} {option}'
    # tmux skips the remaining commands in the branch if set-option fails.
    return if_pane_state(run, pane, pid, dead, marker,
                         command + f' ; display-message -p -t {pane} tether-option-updated') == 'tether-option-updated'


def update_marker(run, pane, pid, expected, raw):
    """Update a live pane's exact marker and prove the guarded command ran."""
    return _update_pane_option(run, pane, pid, False, expected, OPTION, raw)


def settle_marker(run, pane, pid, expected, raw, *, dead=False):
    """update_marker with a known outcome. A lost tmux reply leaves the outcome open, so read the pane again:
    True when it now holds raw, False when it still holds expected. Raise when tmux cannot tell or the pane changed."""
    try:
        return _update_pane_option(run, pane, pid, dead, expected, OPTION, raw)
    except (OSError, ValueError, subprocess.SubprocessError):
        state = pane_state(run, pane)
        if state == (pid, dead, raw):
            return True
        if state == (pid, dead, expected):
            return False
        raise


def publish_sleeper(run, pane, pid, nonce, commands):
    """Run commands (they set the marker) only on the live, unmarked placeholder that a restore started with nonce."""
    started = '#{m:*' + nonce + '*,#{pane_start_command}}'
    guard = '#{&&:' + started + ',' + tmux_equals(_PANE_STATE_FORMAT, f'{pid}\t0\t') + '}'
    # tmux skips the remaining commands in the branch if one fails.
    return if_pane(run, pane, guard,
                   commands + f' ; display-message -p -t {pane} tether-sleeper-published') == 'tether-sleeper-published'


def wake_cd(shell):
    if not os.path.isabs(shell) or os.path.basename(shell) not in _WAKE_CD:
        raise ValueError(f'Tether cannot wake tabs with the login shell {shell}.')
    return _WAKE_CD[os.path.basename(shell)]


def check_login_shell(shell):
    """Refuse a login shell that Wake cannot start: unsupported, missing, not a file, or not executable.
    Matching a running shell uses wake_cd only, so a shell replaced after Wake still matches."""
    prefix = wake_cd(shell)
    if not os.path.isfile(shell) or not os.access(shell, os.X_OK):
        raise ValueError(f'The login shell {shell} is missing or cannot run. Fix the tmux default-shell, then try again.')
    return prefix


def wake_argv(shell, thread, agent, profile=None, *, legacy=False):
    prefix = wake_cd(shell)
    resume = resume_command(thread, agent=agent, profile=profile)
    if os.path.basename(shell) == 'fish':
        quoted = "'" + shell.replace('\\', '\\\\').replace("'", "\\'") + "'"
    else:
        quoted = shlex.quote(shell)
    script = ('' if legacy else prefix) + f'{resume}; exec {quoted} -l'
    return shell, '-l', '-i', '-c', script


def _scripted_wake_argvs(shell, thread, agent, profile):
    current = wake_argv(shell, thread, agent, profile)
    yield current
    if current[-1].startswith(_POSIX_CD):
        # Records and processes created before the shell-specific prefix can still exist.
        yield (*current[:-1], _BUILTIN_CD + current[-1].removeprefix(_POSIX_CD))


def process_argv(pid):
    args = procinfo.argv(pid, Path(procinfo.ROOT))
    if args and args[-1] == b'':
        args = args[:-1]  # Linux cmdline terminates the last argument with NUL.
    return tuple(map(os.fsdecode, args))


@dataclass(frozen=True)
class WakeShell:
    marker: str
    argv: tuple
    nonce: str
    own_exit: str | None
    pid: int | None = None
    start: str | None = None


def remember_wake_shell(run, pane, record, *, pid, dead=False):
    return _update_pane_option(run, pane, pid, dead, record.marker, WAKE_SHELL, _option_json(vars(record)))


def _wake_option(run, pane):
    result = run([paths.TMUX, 'display-message', '-p', '-t', pane, '#{' + WAKE_SHELL + '}'],
                 capture_output=True, text=True, timeout=5)
    return json.loads(result.stdout) if result.returncode == 0 and result.stdout.strip() else None


def matches_wake_shell(record, pid):
    # The shell execs the fallback in the same process when the agent exits.
    return (process_argv(pid) in (record.argv, (record.argv[0], '-l'))
            and f'{WAKE_NONCE}={record.nonce}'.encode() in procinfo.environ(pid, Path(procinfo.ROOT)))


def read_wake_shell(run, pane, pid, start, raw, marker):
    if not start:
        return None
    try:
        value = _wake_option(run, pane)
        if isinstance(value, list):
            # Older scripted Wake recorded the exact process without a nonce.
            recorded, root, ticks, shell, own_exit = value
            if recorded == raw and root == pid and ticks == start and procinfo.start_ticks(pid) == start:
                argv = process_argv(pid)
                if argv in ((shell, '-l'), wake_argv(
                        shell, marker['thread'], marker['agent'], marker['profile'], legacy=True)):
                    return WakeShell(raw, argv, '', own_exit, pid, start)
            return None
        if not isinstance(value, dict):
            return None
        value.pop('prompt', None)  # Older records included a screen capture.
        record = WakeShell(**(value | {'argv': tuple(value['argv'])}))
        shell = record.argv[0]
        if (record.marker != raw or not re.fullmatch(r'[0-9a-f]{32}', record.nonce)
                or (record.argv != (shell, '-l') and record.argv not in
                    _scripted_wake_argvs(shell, marker['thread'], marker['agent'], marker['profile']))
                or not os.path.isabs(shell) or os.path.basename(shell) not in _WAKE_CD
                or record.own_exit not in (None, '', 'off', 'on', 'failed')
                or record.pid is None and record.start is not None
                or record.pid is not None and (record.pid != pid or record.start != start)
                or procinfo.start_ticks(pid) != start or not matches_wake_shell(record, pid)):
            return None
        return record
    except (OSError, ValueError, TypeError, KeyError, IndexError, RecursionError):
        return None


def forget_wake_shell(run, pane, pid):
    return _update_pane_option(run, pane, pid, False, '', WAKE_SHELL, '')


def _woke_running(entry, thread):
    from helper_tabs import verified_thread

    pid = entry.get('pane_pid')
    if not pid or entry.get('dead') or ((bound := verified_thread(entry)) and bound != thread):
        return False
    try:
        args = process_argv(pid)
    except ProcessLookupError:
        return False
    except FileNotFoundError:
        try:
            procinfo.stat_fields(pid, Path(procinfo.ROOT))
        except (FileNotFoundError, ProcessLookupError):
            return False
        except (OSError, ValueError, IndexError):
            pass
        return True
    except (OSError, ValueError, IndexError):
        return True  # The reservation stands until the process can be checked.
    if (entry.get('sleeping') or {}).get('thread') == thread:
        return False  # The published marker already owns this chat.
    if len(args) != 5 or args[1:4] != ('-l', '-i', '-c') or not os.path.isabs(args[0]):
        return False
    shell, _, _, _, script = args
    # Recover the optional provider, then compare the complete argv to the launcher's output.
    try:
        resume = script.removeprefix(wake_cd(shell)).removeprefix(_BUILTIN_CD)
        words = shlex.split(resume.split(';', 1)[0])
        profile = words[2] if len(words) == 5 and words[:2] == ['codex', '-p'] else None
        for agent, provider in (('claude', None), ('codex', profile)):
            if args in _scripted_wake_argvs(shell, thread, agent, provider):
                return True
            if args == wake_argv(shell, thread, agent, provider, legacy=True):
                return True
        return False
    except ValueError:
        return False


def _expire_resumes(owners=(), observed_at=None):
    now = monotonic()
    for thread, claim in list(_resume_reservations.items()):
        sent_at = claim.sent_at
        if sent_at is None:
            continue
        fresh = observed_at is None or observed_at >= sent_at
        if now - sent_at >= RESUME_RESERVATION_SECONDS or (fresh and (claim.pane, thread) in owners):
            del _resume_reservations[thread]


def observe_resume_owners(entries, *, observed_at=None):
    from helper_tabs import verified_thread

    with _resume_lock:
        if _resume_reservations:
            owners = {(entry['id'], thread.lower()) for entry in entries
                      if entry.get('agent') in ('claude', 'codex') and not entry.get('dead')
                      and (thread := verified_thread(entry))}
            _expire_resumes(owners, observed_at)


def _check_resume_reservation(thread, owned=None):
    reservation = _resume_reservations.get(thread)
    if reservation is not None and reservation is not owned:
        raise pane_transition.Conflict(f'A shell command is already resuming this chat in tab {reservation.pane}.')


@dataclass(eq=False)
class _ResumeReservation:
    pane: str
    sent_at: float | None = None
    submitted: bool = False


def _resume_panes(run):
    fmt = '#{pane_id}\t' + _PANE_STATE_FORMAT
    try:
        result = run([paths.TMUX, 'list-panes', '-a', '-F', fmt],
                     check=True, capture_output=True, text=True, timeout=2)
        result.check_returncode()
        rows = []
        for line in result.stdout.splitlines():
            pane, pid, dead, raw = line.split('\t', 3)
            if (not re.fullmatch(r'%[0-9]+', pane) or not re.fullmatch(r'[0-9]+', pid)
                    or int(pid) <= 0 or dead not in ('0', '1')):
                raise ValueError('Invalid tmux pane.')
            rows.append((pane, int(pid), dead == '1', raw))
        return rows
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        if (isinstance(exc, subprocess.CalledProcessError) and exc.returncode == 1 and re.fullmatch(
                r'(?:no server running on [^\r\n]+|error connecting to [^\r\n]+ \(No such file or directory\))\n?',
                exc.stderr or '')):
            return []  # Without a server, no pane can still own a launch.
        raise pane_transition.Conflict('Tether could not check the other tabs. Try again.') from exc


def _sent_resumes(threads):
    return {thread: claim for thread in threads
            if (claim := _resume_reservations.get(thread)) is not None and claim.sent_at is not None}


def _release_closed_resumes(claims, rows):
    live = {pane for pane, _, dead, _ in rows if not dead}
    for thread, claim in claims.items():
        if claim is _resume_reservations.get(thread) and claim.pane not in live:
            del _resume_reservations[thread]


@contextmanager
def reserve_resumes(threads, pane, *, run, pending=False):
    """Claim conversation ids. A terminal launch can outlast its send request."""
    threads = tuple(dict.fromkeys(thread.lower() for thread in threads))
    reservation = _ResumeReservation(pane)
    with _resume_lock:
        _expire_resumes()
        sent = _sent_resumes(threads)
    rows = _resume_panes(run) if sent else ()
    with _resume_lock:
        _release_closed_resumes(sent, rows)
        for thread in threads:
            _check_resume_reservation(thread)
        for thread in threads:
            _resume_reservations[thread] = reservation
    succeeded = False
    try:
        yield reservation
        succeeded = True
    finally:
        with _resume_lock:
            if reservation.submitted or succeeded and pending:
                reservation.sent_at = monotonic()
            else:
                for thread in threads:
                    del _resume_reservations[thread]


def send_resume(run, pane, thread, command, *, together=False, owned=None):
    """Submit a literal resume in a shell and keep its reservation during startup."""
    keys = ['send-keys', '-t', pane, '-l', command]
    enter = ['send-keys', '-t', pane, 'Enter']
    with (reserve_resumes((thread,), pane, run=run) if owned is None else nullcontext(owned)) as reservation:
        with _resume_lock:
            if _resume_reservations.get(thread.lower()) is not reservation:
                raise RuntimeError('The resume reservation changed.')
            reservation.pane = pane
        if together:
            run([paths.TMUX, *keys, ';', *enter], check=True, capture_output=True, timeout=5)
        else:
            run([paths.TMUX, *keys], check=True, capture_output=True, timeout=5)
            run([paths.TMUX, *enter], check=True, capture_output=True, timeout=5)
        reservation.submitted = True


def command():
    return literal(sys.executable), literal(PLACEHOLDER)


def identity(entry):
    """A conversation identity for read paths and duplicate checks."""
    chat = entry.get('sleeping') or entry
    return chat.get('agent'), chat.get('thread')


class LiveOwner(pane_transition.Conflict):
    def __init__(self, entry):
        self.entry = entry
        self.pane = entry['id']
        name = entry.get('pane_name') or entry.get('agent_name') or entry.get('label')
        tab = f'{name} ({self.pane})' if name else self.pane
        super().__init__(f'This chat already runs in tab {tab}.')


def check_thread_owner(thread, entries, *, pane=None, replacing=None, wake_marker='', retry_wake=False,
                       run=subprocess.run, owned=None):
    """Check all owners. Only an in-process send may skip a pane outright."""
    from helper_tabs import verified_thread

    key = thread.lower()
    with _resume_lock:
        _expire_resumes()
        reservation = _resume_reservations.get(key)
        sent = _sent_resumes((key,))
        if reservation and reservation.sent_at is None:
            _check_resume_reservation(key, owned)
    restart_owner = replacing if not wake_marker else None
    wake_slot = replacing if wake_marker else None
    retry_slot = wake_slot if retry_wake else None
    for entry in entries:
        if (entry is not restart_owner and entry is not retry_slot and entry['id'] not in (pane, 'saved')
                and not entry.get('dead')
                and entry.get('agent') in ('claude', 'codex') and verified_thread(entry) == thread):
            raise LiveOwner(entry)
    if any(entry['id'] != pane and entry is not restart_owner and entry is not retry_slot and _woke_running(entry, thread)
           for entry in entries):
        raise pane_transition.Conflict(WAKING_ELSEWHERE)
    if any(entry['id'] != pane and entry is not wake_slot and (saved := entry.get('sleeping'))
           and saved['thread'] == thread for entry in entries):
        raise pane_transition.Conflict(ASLEEP_ELSEWHERE)

    # Discovery can miss a pane whose root exited during respawn, or predate the send lock.
    rows = _resume_panes(run)
    for other, pid, dead, raw in rows:
        if other == pane:
            continue
        saved = parse(raw)
        if raw and saved is None:
            raise pane_transition.Conflict('Tether could not check the other tabs. Try again.')
        same_slot = (replacing is not None and other == replacing['id'] and pid == replacing.get('pane_pid')
                     and dead == bool(replacing.get('dead')) and raw == wake_marker)
        if saved and saved['thread'] == thread and not same_slot:
            raise pane_transition.Conflict(ASLEEP_ELSEWHERE)
        if same_slot and (not wake_marker or retry_wake):
            continue
        if _woke_running({'id': other, 'pane_pid': pid, 'dead': dead}, thread):
            raise pane_transition.Conflict(WAKING_ELSEWHERE)
    with _resume_lock:
        _release_closed_resumes(sent, rows)
        _check_resume_reservation(key, owned)


def check_thread(entry, thread):
    """Refuse a write naming any conversation other than the chat saved in the sleeper."""
    if entry.get('sleeping') and thread != entry['sleeping']['thread']:
        raise pane_transition.Conflict(CHANGED)


def read_entry(entry):
    asleep = entry.get('sleeping')
    return dict(entry, **asleep) if asleep else entry


def public(entry):
    return {key: entry['sleeping'][key] for key in PUBLIC_FIELDS}

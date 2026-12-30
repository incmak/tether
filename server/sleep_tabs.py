"""Deliberate sleep and wake for a pane bound to a Claude or Codex conversation."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout, wait
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from threading import Lock
import time
import uuid

import agents
import ask_bridge
import attention
import audit
import auto_resume
import captain_rules
import continuations
import delegate
import helper_close
import helper_tabs
import live
import needs
import pane_transition
import paths
import procinfo
import restart_tab
import review_gate
import review_links
import self_close
import sleep_state
import sleep_mcp
from sleep_files import Files, read_small
from sleep_state import if_pane, tmux_equals, tmux_quote
import subagents
import task_process
import terminal_input
import tmux_merge

PATH = '/mobile/api/sleep'
ASLEEP = 'This tab is asleep. Wake it first.'
CHANGED = sleep_state.CHANGED
PROBE_ERRORS = (OSError, ValueError, RuntimeError, KeyError, TypeError, IndexError,
                RecursionError, sqlite3.Error, subprocess.SubprocessError, review_gate.GateRefused)
GONE = (FileNotFoundError, ProcessLookupError)
WAKE_TIMEOUT = 8
SCREEN_SEPARATOR = ('The tab shows a line break character that Tether cannot place, so it did not put the tab '
                    'to sleep. Open the tab to check its input.')
SLEEP_TIMEOUT = 9
CHECK_TIMEOUT = 8
CHECK_TIMED_OUT = 'Tether could not check this tab in time. Try again.'
CHECK_RUNNING = 'A check is still running. Try again in a moment.'
WAKE_FAILED = 'Tether could not start the agent. The tab is still asleep. Try again.'
WAKE_DEAD = "The tab's shell ended at once. The tab is still asleep."
WAKE_WARNING = 'Wake did not finish. The tab is still asleep. Try Wake again.'
WAKE_MENU_WARNING = 'The agent shows a question before it opens the chat: {prompt}. Answer it in the terminal, then try Wake again.'
WAKE_STARTING_WARNING = 'The agent started, but its input is not ready. Check the tab’s terminal.'
WAKE_BINDING_WARNING = 'Tether could not recheck the open chat. The tab is still asleep. Try Wake again.'
WAKE_CLEANUP_WARNING = 'The tab started, but Tether could not clear its saved sleep state.'
WAKE_EXITED = 'The agent exited while the tab woke. The tab is still asleep. Check the terminal, then try Wake again.'
WAKE_UNKNOWN = 'Tether could not confirm whether Wake finished. Check the tab before you try again.'
WAKE_UNVERIFIED = 'Tether could not verify the Wake shell. Check the terminal. If it is an idle shell, exit it and try Wake again.'
# Measured MCP launch chains started within 2.3 seconds of their head.
HELPER_LAUNCH_SECONDS = 30
# The kernel records which launcher started a child: Claude and Codex start stdio MCP servers in the agent's
# session, and every tool command in a new session (setsid). A process can never rejoin a session it left, so a
# tool-launched lookalike of a configured MCP command fails the session check. On these versions both sides were
# verified (Claude live, 2026-12-05; Codex 0.172.0 source: rmcp-client stdio_server_launcher ProcessMode::NewGroup,
# core spawn and utils/pty NewSession), so an identified MCP launch may start any time after the agent, for example
# after a startup dialog or an MCP reconnect. Other versions keep the startup window.
LATE_MCP_VERSIONS = {'claude': ('2.1.332', '2.1.333', '2.1.336', '2.1.337'), 'codex': ('0.172.0',)}
ONLY_AGENTS = 'Only Claude and Codex tabs can sleep.'
CLOSED = 'That tab has closed.'
PROCESS_BLIND = "Tether cannot see this tab's background processes on this system, so it does not put it to sleep."
_check_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix='sleep-check')
_check_lock = Lock()
_check_jobs = []


class Refused(RuntimeError):
    pass


def _target(body):
    pane, thread = body.get('pane'), body.get('thread')
    if not isinstance(pane, str) or not tmux_merge.PANE.fullmatch(pane):
        raise ValueError('Choose a pane.')
    return pane, thread


def _entry(entries, pane):
    return next((entry for entry in entries if entry['id'] == pane), None)


DIRECT = 'A direct tab cannot sleep yet. Switch it to the terminal first.'
# Every server-side veto has one final read. A file-backed activity observation
# is valid only while every source it used still has the same identity and version.
BLOCKERS = {
    'closed': ('FINAL', CLOSED),
    'asleep': ('FINAL', ASLEEP),
    'agent': ('FINAL', ONLY_AGENTS),
    'identity': ('FINAL', CHANGED),
    'dead': ('FINAL', 'The pane has exited.'),
    'friday_draft': ('FINAL', 'This tab belongs to a Friday draft.'),
    'friday_ask': ('FINAL', 'This tab belongs to the Friday Ask helper.'),
    'keep_awake': ('FINAL', 'Keep awake is on for this tab.'),
    'busy': ('FINAL', 'The agent is busy or Tether could not confirm that it is idle.'),
    'permission': ('FINAL', 'Answer the pending approval first.'),
    'prompt': ('FINAL', 'Answer the pending prompt first.'),
    'tasks': ('FINAL', 'Stop the background tasks first.'),
    'crons': ('FINAL', 'This tab has scheduled jobs.'),
    'web_draft': ('FINAL', 'Clear or send the draft in Tether first.'),
    'page_draft': ('FINAL', 'Clear or send the draft in Tether first.'),  # Page edits reach this check through prefs sync.
    'ask': ('FINAL', 'Answer the open question first.'),
    'history': ('FINAL', 'Tether cannot find this chat’s history file.'),
    'subagents': ('FINAL', 'Wait for the subagents to finish.'),
    'background': ('FINAL', 'Stop the Monitor or background shells first.'),
    'mcp_call': ('FINAL', 'An MCP tool call still runs in the background. Wait for it to finish, stop it, '
                          'or restart the agent.'),
    'goal': ('FINAL', 'Pause or finish the active goal first.'),
    'review': ('FINAL', 'This tab participates in a review or a review decision.'),
    'coordinator': ('FINAL', 'This tab is marked as a coordinator.'),
    'helper': ('FINAL', 'This tab is a helper or has a task role.'),
    'owns_helper': ('FINAL', 'This tab owns helper or task tabs.'),
    'continuation': ('FINAL', 'This tab is part of a continuation.'),
    'browser_grant': ('FINAL', 'End signed browser access for this tab first.'),
    'self_close': ('FINAL', 'This tab is already set to close.'),
    'process': ('FINAL', PROCESS_BLIND),
    'mcp_config': ('FINAL', 'Tether could not verify this tab’s MCP configuration.'),
    'input': ('FINAL', 'There is unsent text in the agent input. Send or clear it first.'),
}


def _reason(key):
    return BLOCKERS[key][1]


def _status_blockers(status):
    if status.get('state') == 'Working':
        yield 'busy'
    hold = helper_close.background_work_hold(status)
    if hold in ('unreadable', 'unsent'):
        yield 'busy'
    elif hold == 'background':
        yield 'tasks'
    for item, key in (('approval', 'permission'), ('attention', 'prompt'), ('tasks', 'tasks'), ('crons', 'crons')):
        if status.get(item):
            yield key
    if status.get('state') not in ('Idle', 'Working'):
        yield 'busy'


def _transcript(entry):
    with closing(agents.codex_database()) if entry['agent'] == 'codex' else nullcontext() as db:
        transcript = agents.sleeping_transcript(entry, db)
    return transcript if transcript and Path(transcript).resolve() == Path(entry['transcript']).resolve() else ''


def _exe_is(pid, path, proc):
    """True when the running program is still the file at `path` (an update replaces the file)."""
    running, current = os.stat(proc / str(pid) / 'exe'), os.stat(path)
    return (running.st_dev, running.st_ino) == (current.st_dev, current.st_ino)


def _running_version(entry, proc):
    """The version of the agent program that runs now, or None.

    Claude: the live session registry of the running process. Codex: its executable. The rollout's session_meta names
    the version that created the chat, which a resume on another version keeps."""
    if entry['agent'] == 'claude':
        return terminal_input._agent_version(entry)
    try:
        link = procinfo.exe(entry['owner_pid'], proc)
        path = Path(link)
        if link.endswith(' (deleted)') or not path.is_absolute() or not _exe_is(entry['owner_pid'], path, proc):
            return None
        # Only a release version counts: a prerelease such as 0.172.0-alpha.5 is not the verified 0.172.0.
        triple = r'(?:x86_64|aarch64)-(?:unknown-linux-(?:musl|gnu)|apple-darwin)'
        if len(path.parts) >= 5 and path.parts[-4] == 'releases' and path.parts[-2:] == ('bin', 'codex'):
            # ~/.codex/packages/.../releases/0.174.0-x86_64-unknown-linux-musl/bin/codex
            found = re.fullmatch(rf'(\d+\.\d+\.\d+)-{triple}', path.parts[-3])
        elif (len(path.parts) >= 6 and path.parts[-2:] == ('bin', 'codex') and path.parts[-4] == 'vendor'
                and re.fullmatch(triple, path.parts[-3]) and path.parts[-5].startswith('codex-')
                and path.parts[-6] == '@openai'):
            # npm: .../@openai/codex-linux-x64/vendor/x86_64-unknown-linux-musl/bin/codex, version in package.json:
            # "0.172.0-linux-x64" (the platform package) or "0.172.0".
            package = path.parents[3] / 'package.json'
            if package.stat().st_size > 65536:
                return None
            text = json.loads(package.read_text()).get('version')
            platform = re.escape(path.parts[-5][len('codex-'):])
            found = re.fullmatch(rf'(\d+\.\d+\.\d+)(?:-{platform})?', text) if isinstance(text, str) else None
        else:
            return None
        return found[1] if found else None
    except (OSError, ValueError, AttributeError):
        return None


def _background_process(entry, entries, launches, *, check_time=lambda: None):
    root, owner = entry['pane_pid'], entry['owner_pid']
    if procinfo.DARWIN:
        raise OSError('No Linux cgroup.')
    cgroups = procinfo.read_text(Path(procinfo.ROOT) / str(root) / 'cgroup').splitlines()
    scope = Path(next((line[3:] for line in cgroups if line.startswith('0::')), ''))
    if not scope.is_absolute() or not scope.name.endswith('.scope') or '..' in scope.parts:
        raise OSError('No pane cgroup scope.')
    member_file = Path('/sys/fs/cgroup') / scope.relative_to('/') / 'cgroup.procs'
    members = {int(pid) for pid in procinfo.read_text(member_file).split()}
    if any(other['id'] != entry['id'] and other.get('pane_pid') in members for other in entries):
        raise OSError('More than one pane in the cgroup scope.')

    # Detached jobs can stay in the scope, stay in the pane session, or stay in the tree.
    processes, descendants = procinfo.pane_processes(root, members, check_time=check_time)
    if (processes.get(root, (None, None))[1] != entry['pane_start']
            or processes.get(owner, (None, None))[1] != entry['process_start']
            or owner not in descendants):
        raise ProcessLookupError('The pane process tree changed.')
    stdio = {}
    proc = Path(procinfo.ROOT)
    for pid in processes.keys() - {root, owner}:
        check_time()
        try:
            targets = tuple(procinfo.fd_target(pid, fd, proc) for fd in (0, 1))
        except GONE:
            try:
                procinfo.stat_fields(pid, proc)
            except GONE:
                del processes[pid]
                continue
            targets = ('', '')  # The process is alive, with closed stdio.
        stdio[pid] = targets
    parents = {pid: parent for pid, (parent, _) in processes.items()}
    heads = [pid for pid in stdio if parents[pid] == owner]
    allowed, late = set(), set()
    if heads:
        held = set()
        for fd in procinfo.fd_names(owner, proc):
            check_time()
            try:
                held.add(procinfo.fd_target(owner, fd, proc))
            except FileNotFoundError:
                continue  # The fd closed after the directory read.
        peers = (procinfo.unix_socket_peers() if any(target.startswith('socket:[')
                 for pid in heads for target in stdio[pid]) else {})

        def connected(target):
            if target.startswith('pipe:['):
                return target in held
            if target.startswith('socket:['):
                peer = peers.get(int(target[8:-1]))
                return peer is not None and f'socket:[{peer}]' in held
            return False

        child_count = Counter(parents.values())
        only_child = {parent: pid for pid, parent in parents.items() if child_count[parent] == 1}
        launch_ticks = HELPER_LAUNCH_SECONDS * os.sysconf('SC_CLK_TCK')

        session = int(procinfo.stat_fields(owner, proc)[3])
        version = _running_version(entry, proc)
        late_ok = version in LATE_MCP_VERSIONS.get(entry['agent'], ())

        def after(pid, start):
            return int(processes[pid][1]) - int(start)

        def in_session(pid):
            return int(procinfo.stat_fields(pid, proc)[3]) == session

        def process(pid):
            argv = sleep_state.process_argv(pid)
            exe = Path(procinfo.exe(pid, proc)).resolve(strict=True)
            return sleep_mcp.Process(pid, argv, exe)

        for head in heads:
            check_time()
            age = after(head, entry['process_start'])
            if age < 0 or not all(map(connected, stdio[head])):
                continue
            try:
                if not in_session(head):
                    continue
                chain = sleep_mcp.launch_chain(process(head), launches)
            except GONE:
                if not _process_alive(head, proc):
                    stdio.pop(head)
                continue
            if chain is None:
                continue
            if age > launch_ticks and not late_ok:
                late.add(head)
                continue
            allowed.add(head)
            parent = head
            depth = 0
            while chain and (pid := only_child.get(parent)) in stdio and pid not in allowed:
                check_time()
                if (stdio[pid] != stdio[head] or not 0 <= after(pid, processes[head][1]) <= launch_ticks
                        or not (late_ok or after(pid, entry['process_start']) <= launch_ticks)):
                    break
                try:
                    matches = in_session(pid) and sleep_mcp.chain_member(process(pid), chain, depth)
                except GONE:
                    if not _process_alive(pid, proc):
                        stdio.pop(pid)
                    break
                if not matches:
                    break
                try:
                    if procinfo.fd_target(pid, 2, proc) != procinfo.fd_target(head, 2, proc):
                        break
                except GONE:
                    if not _process_alive(pid, proc):
                        stdio.pop(pid)
                    break
                allowed.add(pid)
                parent = pid
                depth += 1
    for pid in sorted(stdio.keys() - allowed):
        try:
            argv = sleep_state.process_argv(pid)
        except OSError:
            argv = ()
        name = os.path.basename(argv[0]) if argv else ''
        if not name:
            try:
                name = procinfo.comm(pid, proc)
            except GONE:
                if not _process_alive(pid, proc):
                    continue
                raise
        name = ''.join(c for c in name if c.isprintable())[:40] or 'unknown'
        branch, seen = pid, set()
        while branch not in late and branch in parents and branch not in seen:
            seen.add(branch)
            branch = parents[branch]
        if branch in late:
            agent = {'claude': 'Claude Code', 'codex': 'Codex'}[entry['agent']]
            return (f'An MCP server in this tab ({name}) started more than {HELPER_LAUNCH_SECONDS} s after the agent. '
                    f'Tether verified late MCP launches only for {agent} {", ".join(LATE_MCP_VERSIONS[entry["agent"]])}, '
                    f'and {agent} {version or "of an unknown version"} may launch them differently. '
                    'Restart the agent in this tab to let it sleep.')
        return f'A process still runs in this tab ({name}). Stop it first.'
    return None


def _process_alive(pid, proc):
    try:
        procinfo.stat_fields(pid, proc)
    except GONE:
        return False
    return True


def _activity_blockers(entry, probe, watch):
    kwargs = {'watch': watch} if watch else {}
    known = probe(lambda: subagents.listing(entry, limit=False, strict=True, **kwargs),
                  'Tether could not check the subagents or background tasks.')
    if known and any(agent.get('state') == 'running' for agent in known['agents']):
        yield 'subagents'
    background = known and any(task.get('state') == 'running' for task in known['tasks'])
    if entry['agent'] == 'claude':
        recorded = probe(lambda: live.read(entry['transcript'], strict=True),
                         'Tether could not read the goal or task records.')
        goal = recorded and recorded['goal']
        if recorded:
            for task in recorded['tasks']:
                if task['state'] != 'running':
                    continue
                if task['kind'] != 'monitor' or not task.get('command') or task.get('started') is None:
                    background = True
                elif probe(lambda: task_process.running(entry['owner_pid'], task, task['started'], strict=True),
                           'Tether could not check the Monitor process.'):
                    background = True
        since = probe(lambda: subagents.owner_since(entry, strict=True), 'Tether could not check when the agent started.')
        calls = probe(lambda: live.mcp_calls(entry['transcript'], since), 'Tether could not read the MCP call records.')
        running = [call for call in calls or () if call['state'] == 'running']
        # A background MCP call ends with the Claude process that started it; one from before a restart is gone.
        if any(call['started'] is None or since is None or call['started'] >= since - 5 for call in running):
            yield 'mcp_call'
    else:
        goal = probe(lambda: live.codex_goal(entry, strict=True), 'Tether could not read the Codex goal.')
    if background:
        yield 'background'
    if goal and (goal.get('status') == 'active' or ('status' not in goal and not goal.get('met'))):
        yield 'goal'


def _role_blockers(entry, run):
    pane = entry['id']
    options = helper_tabs.read_panes(run)
    row = options.get(pane)
    if row is None:
        raise RuntimeError('Tab options are unavailable.')
    if row.role == agents.FRIDAY_DRAFT_ROLE:
        yield 'friday_draft'
    elif row.role == agents.FRIDAY_ASK_ROLE:
        yield 'friday_ask'
    elif row.role.startswith('coordinator'):
        yield 'coordinator'
    elif row.raw or row.role and not captain_rules.project_of(row.role):  # a Captain tab may sleep
        yield 'helper'
    if any(other.record and pane in (other.record.get('owner_pane'), helper_tabs.placement_owner(other.record)[0])
           for key, other in options.items() if key != pane):
        yield 'owns_helper'


def _other_reasons(entry, web_draft, browser_grant, run, probe, *, final=False, check_time=lambda: None):
    pane, thread = entry['id'], entry['thread']
    if probe(lambda: review_links.blocks_sleep(pane, thread), 'Tether could not check the review links.'):
        yield _reason('review')
    for blocker in probe(lambda: list(_role_blockers(entry, run)), 'Tether could not read the task placement.') or ():
        yield _reason(blocker)
    if probe(lambda: continuations.blocks_sleep(entry, check_time=check_time), 'Tether could not check the continuation links.'):
        yield _reason('continuation')
    if probe(lambda: web_draft(pane), 'Tether could not check the message draft.'):
        yield _reason('web_draft')
    if probe(lambda: attention.STORE.ask(pane, thread, nonblocking=final), 'Tether could not check the open question.'):
        yield _reason('ask')
    if entry['agent'] == 'claude' and ask_bridge.pending.blocks_sleep(entry):
        yield _reason('prompt')
    if probe(lambda: browser_grant(entry), 'Tether could not check signed browser access.'):
        yield _reason('browser_grant')
    if self_close.pending(pane, nonblocking=final):
        yield _reason('self_close')


def _watch_activity(entry, files):
    files.watch(entry['transcript'])
    files.watch(paths.CACHE / 'hooks' / (entry['thread'] + '.json'))
    if entry['agent'] == 'claude':
        files.watch(entry['registry'])
    else:
        # Detect a new index or goals file, or any write to an existing one, without opening SQLite under SEND_LOCK.
        files.watch(paths.CODEX)
        if path := agents.codex_database_path():
            files.database(path)
        for path in paths.CODEX.glob('goals_*.sqlite'):
            files.database(path)


@dataclass
class _Mcp:
    files: Files = field(default_factory=Files)
    cwd: str = ''
    thread_cwd: str | None = None
    launches: frozenset = frozenset()

    def read(self, entry, check_time=lambda: None):
        self.cwd = procinfo.cwd(entry['owner_pid'])
        self.thread_cwd = entry.get('thread_cwd')
        def watch(path):
            check_time()
            self.files.watch(path)
        self.launches = sleep_mcp.configured(entry['agent'], Path(self.cwd), watch, thread_cwd=self.thread_cwd)
        return self.launches

    def unchanged(self, entry, check_time):
        return (self.files.unchanged(check_time) and procinfo.cwd(entry['owner_pid']) == self.cwd
                and entry.get('thread_cwd') == self.thread_cwd)


def eligibility(entry, thread, *, entries, web_draft, browser_grant, run=subprocess.run, first=False,
                activity=None, mcp=None, check_time=lambda: None):
    """Return independent vetoes for the named live chat. Avoid reading a different chat's screen."""
    if entry is None:
        return [_reason('closed')]
    if entry.get('sleeping'):
        return [_reason('asleep')]
    if entry.get('dead'):
        return [_reason('dead')]
    if entry['agent'] not in ('claude', 'codex') or not isinstance(thread, str) or not terminal_input.UUID.fullmatch(thread):
        return [_reason('agent')]
    if entry.get('agent_channel') == 'acp':
        return [DIRECT]
    if entry.get('thread') != thread or entry.get('pending_conversation'):
        return [_reason('identity')]
    reasons = []

    def veto(reason):
        reasons.append(reason)
        if first:
            raise Refused(reason)

    def probe(read, reason):
        try:
            return read()
        except PROBE_ERRORS:
            veto(reason)
            return None

    for blocker in ('friday_draft', 'friday_ask', 'keep_awake', 'coordinator'):
        if entry.get(blocker):
            veto(_reason(blocker))
    if activity is not None:
        probe(lambda: _watch_activity(entry, activity), 'Tether could not check the activity sources.')
    verified = False
    try:
        terminal_input.verify(entry, run)
        _bounded_binding(entry, check_time)
    except PROBE_ERRORS as exc:
        veto(str(exc) if isinstance(exc, RuntimeError) else 'Tether could not verify the live conversation.')
    else:
        verified = True
        status = probe(lambda: terminal_input.live_status(entry, run, read_only=True), 'Tether could not read the agent status.')
        if status is not None:
            for blocker in _status_blockers(status):
                veto(_reason(blocker))
    transcript = probe(lambda: _transcript(entry), 'Tether could not check this chat’s history file.')
    if transcript == '':
        veto(_reason('history'))
    if transcript:
        for blocker in _activity_blockers(entry, probe, activity.watch if activity else None):
            veto(_reason(blocker))
    for reason in _other_reasons(entry, web_draft, browser_grant, run, probe, check_time=check_time):
        veto(reason)
    if mcp is None:
        mcp = _Mcp()
    launches = probe(lambda: mcp.read(entry, check_time), _reason('mcp_config'))
    if launches is not None:
        background = probe(lambda: _background_process(entry, entries, launches, check_time=check_time), _reason('process'))
        if background:
            veto(background)
    if verified:
        try:
            _idle_prompt(entry, run)
        except Refused as exc:
            if str(exc) not in reasons:
                veto(str(exc))
        try:
            _wake_login_shell(run, entry['id'])
        except Refused as exc:
            veto(str(exc))
    return reasons


def _bounded_binding(entry, check_time):
    owner, thread = entry['owner_pid'], entry['thread']
    proc = Path(procinfo.ROOT)
    if procinfo.comm(owner, proc) != entry['agent'] or procinfo.start_ticks(owner) != entry['process_start']:
        raise Refused(CHANGED)
    if entry['agent'] == 'claude':
        registry = json.loads(read_small(entry['registry'], 64 * 1024))
        if registry.get('sessionId') != thread or registry.get('pid') != owner:
            raise Refused(CHANGED)
        if registry.get('status') == 'busy':
            raise Refused(_reason('busy'))
        if registry.get('status') in terminal_input.CLAUDE_BACKGROUND_STATUSES:
            raise Refused(_reason('tasks'))
        if registry.get('status') == 'waiting':
            blocker = 'permission' if terminal_input.waiting_approval(registry, now=float('inf')) else 'prompt'
            raise Refused(_reason(blocker))
    else:
        rollouts = set()
        for fd in procinfo.fd_names(owner, proc):
            check_time()
            try:
                target = procinfo.fd_target(owner, fd, proc)
            except FileNotFoundError:
                continue  # An fd can close during the read. A unique live rollout must still prove the id.
            name = Path(target).name
            if name.startswith('rollout-') and '.jsonl' in name:
                rollouts.add(target)
        if len(rollouts) != 1 or not next(iter(rollouts)).endswith('-' + thread + '.jsonl'):
            raise Refused(CHANGED)
        if next(iter(rollouts)) != entry['transcript']:
            raise Refused(CHANGED)


_SLEEP_PANE_FORMAT = '\t'.join((
    '#{pane_pid}', '#{pane_in_mode}', '#{pane_dead}', '#{@tether_keep_awake}',
    '#{cursor_x}', '#{cursor_y}', '#{history_size}', '#{pane_width}', '#{pane_height}',
    '#{pane_input_off}', '#{@tether_input_guard}', '#{default-shell}', '#{@tether_sleep}',
))


def _wake_login_shell(run, pane):
    try:
        shell = restart_tab.default_shell(run, pane)
        sleep_state.check_login_shell(shell)
    except PROBE_ERRORS as exc:
        message = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else 'Tether could not check the login shell.'
        raise Refused(message) from exc
    return shell


def _sleep_frame(entry, run):
    pane = entry['id']
    # Adjacent commands in this queue observe the same tmux screen.
    result = run([paths.TMUX, 'display-message', '-p', '-t', pane, _SLEEP_PANE_FORMAT, ';',
                  'capture-pane', '-e', '-p', '-t', pane], check=True, capture_output=True, text=True, timeout=5)
    state, separator, frame = result.stdout.partition('\n')
    if not separator:
        raise Refused(CHANGED)
    return state, terminal_input.OSC.sub('', frame)


_INPUT_OPTION = '@tether_input_guard'
_INPUT_GUARD_SECONDS = 12


@contextmanager
def _hold_input(run, cleanup_run, pane):
    """Block tmux inputs until a checked command or the tmux watchdog restores them."""
    token = uuid.uuid4().hex
    guard = tmux_equals('#{@tether_input_guard}', token)
    release = f'select-pane -e -t {pane} ; set-option -pu -t {pane} {_INPUT_OPTION}'
    # run-shell expands string arguments when the timer is scheduled. Keep
    # the format literal until the delayed if-shell executes.
    delayed_guard = tmux_quote(guard.replace('#', '##'))
    recovery = f'if-shell -F -t {pane} {delayed_guard} {tmux_quote(release)}'
    # Schedule the watchdog in tmux before taking input off. The token protects
    # a later operation from an earlier watchdog, even across a Tether restart.
    take = (f'run-shell -bC -d {_INPUT_GUARD_SECONDS} -t {pane} {tmux_quote(recovery)} ; '
            f'set-option -p -t {pane} {_INPUT_OPTION} {token} ; select-pane -d -t {pane} ; '
            f"display-message -p -t {pane} '#{{pane_input_off}}'")
    try:
        if if_pane(run, pane, tmux_equals('#{pane_input_off}', '0'), take) != '1':
            raise Refused('This pane is not accepting terminal input. Enable it and try again.')
        yield token
    finally:
        if_pane(cleanup_run, pane, guard, release)


def _sleep_respawn_command(pane, folder):
    # if-shell parses this tmux command string. Only -c expands formats again.
    words = (folder.replace('#', '#{a:35}'), *sleep_state.command())
    args = ' '.join(map(tmux_quote, words))
    return f"respawn-pane -k -t {pane} -c {args} ; display-message -p -t {pane} '#{{pane_pid}}'"


def _checked_sleep_respawn(run, entry, folder, snapshot):
    pane = entry['id']
    state, _ = snapshot
    if _sleep_frame(entry, run) != snapshot:
        raise Refused(CHANGED)
    guard = tmux_equals(_SLEEP_PANE_FORMAT, state)
    pid = if_pane(run, pane, guard, _sleep_respawn_command(pane, folder))
    if not pid.isdigit() or pid == state.split('\t', 1)[0]:
        raise Refused(CHANGED)
    return int(pid)


def _final_sleep_check(entry, entries, run, check_time, *, files, mcp, web_draft, browser_grant, marker, input_token):
    pane = entry['id']

    def probe(read, reason):
        try:
            check_time()
            return read()
        except PROBE_ERRORS as exc:
            raise Refused(reason) from exc

    # A newly created pane can share the cgroup even if discovery did not see it.
    roots = run([paths.TMUX, 'list-panes', '-a', '-F', '#{pane_id}\t#{pane_pid}'],
                check=True, capture_output=True, text=True, timeout=5)
    current_roots = [dict(id=key, pane_pid=int(pid)) for key, pid in
                     (line.split('\t') for line in roots.stdout.splitlines())]
    current_roots += entries
    background = probe(lambda: _background_process(entry, current_roots, mcp.launches, check_time=check_time), PROCESS_BLIND)
    if background:
        raise Refused(background)
    if reason := next(_other_reasons(entry, web_draft, browser_grant, run, probe, final=True, check_time=check_time), None):
        raise Refused(reason)

    def check_files():
        if not files.unchanged(check_time):
            raise Refused('This chat’s history or activity changed during Sleep. Check it and try again.')

    def check_binding():
        try:
            if procinfo.start_ticks(entry['pane_pid']) != entry['pane_start']:
                raise Refused(CHANGED)
            _bounded_binding(entry, check_time)
        except Refused:
            raise
        except PROBE_ERRORS as exc:
            raise Refused(CHANGED) from exc

    check_files()
    if not mcp.unchanged(entry, check_time):
        raise Refused(_reason('mcp_config'))
    check_binding()

    snapshot = None

    def capture_frame(entry, run):
        nonlocal snapshot
        snapshot = _sleep_frame(entry, run)
        return snapshot[1]

    # Recheck binding and file stamps after the screen parser's reads, then prove
    # that the inspected screen still matches as the last read before respawn.
    check_time()
    _idle_prompt(entry, run, capture_frame=capture_frame)
    check_binding()
    check_files()
    if snapshot is None:
        raise Refused(CHANGED)
    state, _ = snapshot
    pid, mode, dead, keep, x, y, history, width, height, off, token, shell, raw = state.split('\t', 12)
    if not pid:
        raise Refused(_reason('closed'))
    if dead != '0':
        raise Refused(_reason('dead'))
    if raw != marker:
        raise Refused(_reason('asleep') if raw else CHANGED)
    if pid != str(entry['pane_pid']) or mode != '0' or off != '1' or token != input_token:
        raise Refused(CHANGED)
    if keep == '1':
        raise Refused(_reason('keep_awake'))
    try:
        sleep_state.check_login_shell(shell)
    except ValueError as exc:
        raise Refused(str(exc)) from exc
    if not all(value.isdigit() for value in (x, y, history, width, height)) or _sleep_frame(entry, run) != snapshot:
        raise Refused(CHANGED)
    return snapshot


def _idle_prompt(entry, run, *, capture_frame=None):
    try:
        status, draft = terminal_input.status_and_draft(entry, run, capture_frame=capture_frame)
    except terminal_input.DraftError as exc:
        raise Refused(_reason('input')) from exc
    except PROBE_ERRORS as exc:
        raise Refused(str(exc) if isinstance(exc, RuntimeError) else 'Tether could not confirm an empty input box.') from exc
    if status.get('reason') == 'line-separator':
        raise Refused(SCREEN_SEPARATOR)
    if blocker := next(_status_blockers(status), None):
        if status.get('state') == 'Unknown':
            versioned = {key: entry[key] for key in ('agent', 'agent_version') if key in entry}
            if 'agent_version' not in versioned:
                versioned['agent_version'] = terminal_input._agent_version(entry)
            raise Refused(str(terminal_input._unverified_restart_prompt(versioned, action='put the tab to sleep')))
        raise Refused(_reason(blocker))
    if draft is None or any(draft):
        raise Refused(_reason('input'))


def _cwd(entry, run):
    try:
        folder = procinfo.cwd(entry['owner_pid'])
    except OSError:
        folder = ''
    if not os.path.isdir(folder):
        folder = restart_tab._pane_format(run, entry['id'], '#{pane_current_path}')
    if not os.path.isabs(folder) or not os.path.isdir(folder):
        raise Refused('Tether could not find the tab folder.')
    return folder


def _processes(entry, run):
    table = procinfo.table(run, fresh=True)
    root = entry['pane_pid']
    if root not in table or entry['owner_pid'] not in agents.descendants(root, table):
        raise Refused('Tether could not find the tab process tree.')
    captured = {}
    for pid in agents.descendants(root, table):
        try:
            ticks = procinfo.start_ticks(pid)
            size = procinfo.rss_bytes(pid, run)
        except GONE:
            continue
        captured[pid] = ticks, max(size, 0)
    for pid, stamp in ((root, entry['pane_start']), (entry['owner_pid'], entry['process_start'])):
        if pid not in captured or captured[pid][0] != stamp:
            raise Refused(CHANGED)
    return captured


def _leftovers(captured):
    found = []
    for pid, (ticks, _) in captured.items():
        try:
            if procinfo.start_ticks(pid) == ticks:
                found.append(pid)
        except GONE:
            continue
        except OSError:
            found.append(pid)  # No proof it ended.
    return sorted(found)


def _keep_pane_on_exit(run, pane, value):
    option = ['-p', '-t', pane, 'remain-on-exit', value] if value else ['-pu', '-t', pane, 'remain-on-exit']
    run([paths.TMUX, 'set-option', *option], check=True, capture_output=True, timeout=5)


def _exit_option(run, pane):
    """Read the pane option. An empty string means inherited, None means already on."""
    if restart_tab._pane_format(run, pane, '#{remain-on-exit}') in ('1', 'on'):
        return None
    return run([paths.TMUX, 'show-options', '-pqv', '-t', pane, 'remain-on-exit'],
               check=True, capture_output=True, text=True, timeout=5).stdout.strip()


def _retain_on_exit(run, pane):
    own_exit = _exit_option(run, pane)
    if own_exit is not None:
        _keep_pane_on_exit(run, pane, 'on')
    return own_exit


def _mb(size):
    return size // (1024 * 1024)


@contextmanager
def _before(lock, deadline, clock):
    remaining = deadline - clock()
    if remaining <= 0 or not lock.acquire(timeout=remaining):
        raise Refused('Tether could not complete the tab change in time. Try again.')
    try:
        yield
    finally:
        lock.release()


def _bounded_run(run, deadline, clock):
    def invoke(command, *, timeout=5, **kwargs):
        remaining = deadline - clock()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(command, timeout)
        return run(command, timeout=min(timeout, remaining), **kwargs)
    return invoke


def sleep_tab(pane, thread, *, discover, lock, invalidate, web_draft, browser_grant, run, sleep, clock, now,
              deadline, cleanup_run):
    def check_time():
        if clock() >= deadline:
            raise TimeoutError('The final Sleep check timed out.')

    entries = discover()
    entry = _entry(entries, pane)
    files, mcp = Files(), _Mcp()
    if entry is not None:
        sleep_state.check_thread(entry, thread)
    if reasons := eligibility(entry, thread, entries=entries, web_draft=web_draft, browser_grant=browser_grant,
                              run=run, first=True, activity=files, mcp=mcp, check_time=check_time):
        raise Refused(reasons[0])
    agent = entry['agent']
    version = terminal_input._agent_version(entry)
    folder = _cwd(entry, run)
    saved = auto_resume.saved_tab(pane) or {}
    profile = entry.get('codex_profile', saved.get('profile') if saved.get('thread') == thread else None)
    if agent != 'codex':
        profile = None
    captured = _processes(entry, run)
    stats = {'slept_at': now(), 'freed_mb': _mb(sum(size for _, size in captured.values()))}
    raw = sleep_state.marker(agent, thread, profile, folder, stats)
    marker = sleep_state.parse(raw)
    if marker is None:
        raise Refused('Tether could not validate the tab’s saved settings.')
    asleep = {key: value for key, value in marker.items() if key != 'v'}
    asleep['transcript'] = _transcript(entry)
    if not asleep['transcript']:
        raise Refused('Tether cannot find this chat’s history file.')
    own_exit, lease = None, None
    preserve_dead = False

    try:
        with _before(auto_resume.transition_lock, deadline, clock):
            with _before(lock, deadline, clock):
                lease = pane_transition.claim(pane, pane_transition.SLEEPING, deadline - clock() + .85, clock=clock)
            previous = auto_resume.save_sleep(entry, asleep, run=run)
            marked = False
            try:
                # Drafts and process state can change while the snapshot is written.
                entries = discover()
                refreshed = _entry(entries, pane)
                if not refreshed or any(refreshed.get(key) != entry.get(key) for key in (
                        'agent', 'pane_pid', 'pane_start', 'owner_pid', 'process_start', 'thread', 'registry', 'transcript')):
                    raise Refused(CHANGED)
                terminal_input.verify(refreshed, run)
                own_exit = _retain_on_exit(run, pane)
                with _before(lock, deadline, clock):
                    lease.check()
                    pid, dead, current = sleep_state.pane_state(run, pane)
                    if pid != entry['pane_pid'] or dead:
                        raise Refused(CHANGED)
                    if current:
                        raise Refused(_reason('asleep'))
                    marked = True
                    marked = sleep_state.update_marker(run, pane, pid, '', raw)
                    if not marked:
                        raise Refused(CHANGED)
                    with _hold_input(run, cleanup_run, pane) as token:
                        snapshot = _final_sleep_check(dict(refreshed, agent_version=version), entries, run, check_time,
                                                      files=files, mcp=mcp, web_draft=web_draft,
                                                      browser_grant=browser_grant, marker=raw, input_token=token)
                        preserve_dead = True
                        parked_pid = _checked_sleep_respawn(run, refreshed, folder, snapshot)
            except PROBE_ERRORS:
                if not marked:
                    auto_resume.rollback_sleep(thread, previous)
                else:
                    pid, dead, current = sleep_state.pane_state(cleanup_run, pane)
                    original = (pid == entry['pane_pid'] and not dead
                                and entry['owner_pid'] in _leftovers({entry['owner_pid']: captured[entry['owner_pid']]}))
                    if not original:
                        preserve_dead = True
                        raise
                    preserve_dead = False
                    if current in ('', raw) and sleep_state.settle_marker(cleanup_run, pane, pid, current, ''):
                        auto_resume.rollback_sleep(thread, previous)
                raise

        def parked(remaining):
            pid, dead, current = sleep_state.pane_state(run, pane, timeout=min(5, remaining))
            if current != raw or pid != parked_pid:
                raise Refused(CHANGED)
            if dead:
                return 'dead'
            if sleep_state.is_placeholder(pid):
                return 'running'
            return None

        state = restart_tab.wait_for(parked, sleep, timeout=min(3, deadline - clock()), now=clock)
        if state == 'dead' and clock() < deadline:
            replacement = sleep_state.if_pane_state(run, pane, parked_pid, True, raw,
                                                     _sleep_respawn_command(pane, folder))
            if not replacement.isdigit() or int(replacement) == parked_pid:
                raise Refused(CHANGED)
            parked_pid = int(replacement)
            state = restart_tab.wait_for(parked, sleep, timeout=min(3, deadline - clock()), now=clock)
        if state != 'running':
            raise Refused('Tether could not confirm the sleeping pane.')
        preserve_dead = False

        leftover = list(captured)

        def ended(_remaining):
            nonlocal leftover
            leftover = _leftovers(captured)
            return not leftover

        # Leave time to publish the observed memory and restore the pane option.
        restart_tab.wait_for(ended, sleep, timeout=min(2, deadline - clock() - .5), now=clock)
        freed = _mb(sum(size for pid, (_, size) in captured.items() if pid not in leftover))
        if freed != stats['freed_mb']:
            stats['freed_mb'] = freed
            updated = sleep_state.marker(agent, thread, profile, folder, stats)
            if not sleep_state.settle_marker(run, pane, parked_pid, raw, updated):
                raise Refused(CHANGED)
            try:
                auto_resume.sleep_freed(thread, freed)
            except PROBE_ERRORS:
                sleep_state.settle_marker(run, pane, parked_pid, updated, raw)
                raise
    finally:
        try:
            if own_exit is not None and not preserve_dead:
                _keep_pane_on_exit(cleanup_run, pane, own_exit)
        finally:
            invalidate(pane)
            if lease is not None:
                lease.release()
    name = delegate.source_title(entry, fallback=pane)
    audit.record('tab.sleep', f'Slept tab {name} (freed {freed} MB)', pane=pane, agent=agent, thread=thread)
    reply = dict(pane=pane, slept=True, freed_mb=freed)
    if leftover:
        reply['warning'] = 'Tether could not confirm that these processes ended: ' + ', '.join(map(str, leftover))
    return reply


def _sleeping_target(entry, run):
    pid, dead, raw = sleep_state.pane_state(run, entry['id'])
    marker = sleep_state.parse(raw)
    if (pid == entry['pane_pid'] and dead == bool(entry.get('dead')) and marker
            and raw == entry.get('sleep_marker', raw)
            and all(entry['sleeping'][key] == marker[key] for key in marker if key != 'v')):
        start = entry.get('pane_start')
        if dead or sleep_state.is_placeholder(pid) and procinfo.start_ticks(pid) == start:
            return raw, None
        retry = sleep_state.read_wake_shell(run, entry['id'], pid, start, raw, marker)
        if retry is not None:
            return raw, retry
        raise Refused(WAKE_UNVERIFIED)
    raise Refused(CHANGED)


def _wake_chat(entry, thread):
    if entry is None:
        raise Refused(CLOSED)
    asleep = entry.get('sleeping')
    if not asleep:
        raise Refused('This tab is not asleep.')
    if asleep['thread'] != thread:
        raise Refused(CHANGED)
    if not os.path.isdir(asleep['cwd']):
        raise Refused('The saved tab folder no longer exists.')
    import spend_guard
    try:
        spend_guard.check_profile(asleep['agent'], asleep.get('profile'))  # a wake starts the paid process again
    except spend_guard.Paused as exc:
        raise Refused(str(exc)) from None
    return asleep


def _start_wake(entry, pane, asleep, raw, *, run, cleanup_run, sleep, clock, deadline):
    if _sleeping_target(entry, run) != (raw, None):
        raise Refused(CHANGED)
    login_shell = _wake_login_shell(run, pane)
    own_exit = _exit_option(run, pane)
    argv = sleep_state.wake_argv(login_shell, asleep['thread'], asleep['agent'], asleep['profile'])
    record = sleep_state.WakeShell(raw, argv, uuid.uuid4().hex, own_exit)
    try:
        recorded = sleep_state.remember_wake_shell(run, pane, record, pid=entry['pane_pid'], dead=bool(entry.get('dead')))
    except PROBE_ERRORS as exc:
        raise Refused(WAKE_FAILED) from exc
    if not recorded:
        raise Refused(CHANGED)

    with _hold_input(run, cleanup_run, pane) as token:
        if own_exit is not None:
            _keep_pane_on_exit(run, pane, 'on')
        fmt = '#{pane_pid}\t#{pane_dead}\t#{pane_input_off}\t#{@tether_input_guard}\t#{@tether_sleep}'
        guard = tmux_equals(fmt, '\t'.join((str(entry['pane_pid']), '1' if entry.get('dead') else '0',
                                               '1', token, raw)))
        folder = asleep['cwd'].replace('#', '#{a:35}')
        words = (folder, '-e', f'{sleep_state.WAKE_NONCE}={record.nonce}',
                 '-e', f"{sleep_state.WAKE_FOLDER}={asleep['cwd']}", *record.argv)
        command = f'respawn-pane -k -t {pane} -c ' + ' '.join(map(tmux_quote, words))
        try:
            if_pane(run, pane, guard, command)
        except PROBE_ERRORS:
            pass  # A timeout can arrive after tmux forked the shell.

        def login_started(remaining):
            pid, dead, current = sleep_state.pane_state(cleanup_run, pane, timeout=min(5, remaining))
            if current != raw:
                raise Refused(CHANGED)
            if pid is None or pid == entry['pane_pid']:
                return None
            if dead:
                raise Refused(WAKE_DEAD)
            try:
                if sleep_state.matches_wake_shell(record, pid):
                    return pid, procinfo.start_ticks(pid)
            except GONE:
                pass  # The next pane read can confirm that the shell died.
            return None

        ready = restart_tab.wait_for(login_started, sleep, timeout=min(1, deadline - clock()), now=clock)
        if ready is None:
            pid, dead, current = sleep_state.pane_state(cleanup_run, pane)
            if current == raw and pid == entry['pane_pid']:
                if own_exit is not None and not dead and sleep_state.is_placeholder(pid):
                    _keep_pane_on_exit(cleanup_run, pane, own_exit)
                raise Refused(WAKE_FAILED)
            if current == raw and dead:
                raise Refused(WAKE_DEAD)
            raise Refused(WAKE_UNVERIFIED)
        record = replace(record, pid=ready[0], start=ready[1])
        if not sleep_state.remember_wake_shell(run, pane, record, pid=ready[0]):
            raise Refused(CHANGED)
    return raw, asleep['agent'], ready, own_exit


def _wake_binding(entry):
    if entry['agent'] == 'codex' and not (
            entry.get('codex_binding') == 'open'
            or entry.get('codex_binding') == 'title' and entry.get('codex_title_read')
            and entry.get('codex_daemon_loaded')):
        return None
    return helper_tabs.verified_thread(entry)


def _retry_wake(entry, thread, asleep, raw, run):
    current, record = _sleeping_target(entry, run)
    agent = asleep['agent']
    bound = _wake_binding(entry)
    if (current != raw or record is None or entry['agent'] not in ('shell', agent)
            or bound and bound != thread):
        raise Refused(CHANGED)
    shell = entry['pane_pid'], entry['pane_start']
    if entry['agent'] == 'shell':
        processes = procinfo.table(run, fresh=True, strict=True)
        tree = agents.descendants(shell[0], processes)
        registered = agents._pane_registries(agents.claude_registries(processes), entry['id'], tree)
        _, live_agent = agents._pane_agent(shell[0], processes, tree, registered)
        if live_agent and live_agent != agent:
            raise Refused(CHANGED)
        if not live_agent and sleep_state.process_argv(shell[0]) == (record.argv[0], '-l'):
            command = terminal_input.resume_command(thread, agent=agent, profile=asleep['profile'])
            raise Refused(f'In the tab’s terminal, return to the saved folder and run `{command}`. Then try Wake again.')
    return raw, agent, shell, record.own_exit


class _Unfinished(Exception):
    pass


def _agent_running(owner):
    """True while the confirmed agent process still runs. A zombie has exited even before its shell reaps it."""
    pid, start = owner
    try:
        fields = procinfo.stat_fields(pid, Path(procinfo.ROOT))
    except GONE:
        return False
    except PROBE_ERRORS:
        return False  # Without proof that it runs, the tab stays asleep.
    return fields[19] == start and fields[0] not in ('Z', 'X')


def _put_back_marker(run, pane, pid, raw):
    """Put the sleep marker back on the Wake shell's pane, live or dead. True when tmux shows it there."""
    for dead in (False, True):
        try:
            if sleep_state.settle_marker(run, pane, pid, '', raw, dead=dead):
                return True
        except PROBE_ERRORS:
            return False
    return False


def _finish_wake(entry, pane, thread, start, *, discover, discover_pane, resize, run, probe_run, sleep, clock, lease,
                 deadline):
    raw, agent, shell, own_exit = start

    confirmed = resized = asking = None

    def awakened(_remaining):
        nonlocal confirmed, resized, asking
        confirmed = asking = None
        try:
            lease.check()
            entries = discover()
            current = _entry(entries, pane)
        except PROBE_ERRORS:
            return None
        if (not current or current['agent'] != agent or not current.get('owner_pid')
                or (current.get('pane_pid'), current.get('pane_start')) != shell):
            return None
        bound = _wake_binding(current)
        if bound is not None and bound != thread:
            raise Refused(CHANGED)
        owner = current['owner_pid'], current['process_start']
        if bound == thread:
            confirmed = owner
        try:
            if owner != resized:
                # Resize so the prompt rules can see the full input box.
                resize(entries, probe_run)
                resized = owner
            status = terminal_input.live_status(current, probe_run, read_only=True)
            prompt = status.get('attention')
            if status.get('approval') or prompt is not None and prompt.get('reason') != 'no-input-box':
                state = 'Approval' if status.get('approval') else 'Input needed'
                summary = needs.summary(dict(status, state=state))
                reply = dict(pane=pane, state='needs_input',
                             prompt=summary['text'] if summary else 'Waiting for your answer')
                if confirmed is None:
                    # A startup menu (for example Codex "Update available") shows before the agent opens
                    # the chat. Name it; the tab stays asleep until a later Wake verifies the chat.
                    asking = reply['prompt']
                    return None
                return reply
            if confirmed is None:
                return None
            if current.get('writable') and status.get('state') == 'Idle':
                terminal_input.empty_prompt(current, probe_run, read_only=True)
                return dict(pane=pane, state='awake')
        except PROBE_ERRORS:
            pass  # The binding and the screen can change while the agent starts.
        return None

    reply = restart_tab.wait_for(awakened, sleep, timeout=min(WAKE_TIMEOUT, deadline - clock()), now=clock)
    if not lease.active():
        confirmed = None
        reply = None
    warning = WAKE_BINDING_WARNING if confirmed else None
    awake = False
    try:
        pid, dead, current = sleep_state.pane_state(run, pane)
        if pid == shell[0] and dead and current == raw:
            raise Refused(WAKE_DEAD)
        if confirmed and not dead and current == raw and pid == shell[0]:
            fresh = discover_pane()
            if (fresh and fresh['agent'] == agent and fresh.get('sleep_marker') == raw
                    and (fresh.get('pane_pid'), fresh.get('pane_start')) == shell
                    and (fresh.get('owner_pid'), fresh.get('process_start')) == confirmed):
                bound = _wake_binding(fresh)
                if bound is not None and bound != thread:
                    raise Refused(CHANGED)
            else:
                bound = None
            if bound == thread and lease.active():
                try:
                    cleared = sleep_state.settle_marker(run, pane, shell[0], raw, '')
                except PROBE_ERRORS:
                    warning = WAKE_UNKNOWN  # Auto Resume follows the pane marker on its next tick.
                    raise
                if not cleared and sleep_state.pane_state(run, pane) == (shell[0], False, raw):
                    warning = WAKE_CLEANUP_WARNING  # The agent runs in its chat, but the pane still reads asleep.
                if cleared:
                    # tmux checks the shell, not its child. The agent must still run after the marker is gone;
                    # an exit after this check is an ordinary exit of an awake tab.
                    if not _agent_running(confirmed):
                        warning = WAKE_EXITED if _put_back_marker(run, pane, shell[0], raw) else WAKE_UNKNOWN
                        raise _Unfinished
                    warning = WAKE_CLEANUP_WARNING
                    try:
                        auto_resume.mark_awake(thread)
                    except PROBE_ERRORS:
                        if not _put_back_marker(run, pane, shell[0], raw):
                            warning = WAKE_UNKNOWN
                        raise
                    awake = True
                    if own_exit is not None:
                        _keep_pane_on_exit(run, pane, own_exit)
                    if sleep_state.forget_wake_shell(run, pane, shell[0]):
                        warning = None
    except Refused:
        raise
    except (_Unfinished, *PROBE_ERRORS):
        if confirmed and warning is None:
            warning = WAKE_BINDING_WARNING
    if not awake:
        reply = None
    name = delegate.source_title(entry, fallback=pane)
    audit.record('tab.wake', f'Woke tab {name}' if reply else f'Requested wake for tab {name}',
                 pane=pane, agent=agent, thread=thread, state=reply['state'] if reply else 'starting')
    if reply is None:
        reply = dict(pane=pane, state='starting', warning=WAKE_STARTING_WARNING if awake else
                     WAKE_MENU_WARNING.format(prompt=asking.rstrip('.?!')) if asking else WAKE_WARNING)
    if warning:
        reply['warning'] = warning
    return reply


def keep_awake(entry, thread, on, *, invalidate, run):
    if not entry or sleep_state.identity(entry)[1] != thread or entry.get('pending_conversation'):
        raise Refused(CHANGED)
    pane = entry['id']
    if entry.get('sleeping'):
        _sleeping_target(entry, run)
    else:
        terminal_input.verify(entry, run)
    option = ['-p', '-t', pane, sleep_state.KEEP_AWAKE, '1'] if on else ['-pu', '-t', pane, sleep_state.KEEP_AWAKE]
    run([paths.TMUX, 'set-option', *option], check=True, capture_output=True, timeout=5)
    invalidate(pane)
    auto_resume.keep_awake(pane, thread, on)
    audit.record('tab.keep_awake', f'Keep awake {"on" if on else "off"} for {delegate.source_title(entry, fallback=pane)}',
                 pane=pane, keep_awake=on)
    return dict(pane=pane, keep_awake=on)


def _check(items, *, discover, web_draft, browser_grant, run, clock):
    if not items:
        return dict(results=[])
    if not _check_lock.acquire(blocking=False):
        raise Refused(CHECK_RUNNING)
    try:
        if any(not job.done() for job in _check_jobs):
            raise Refused(CHECK_RUNNING)
        _check_jobs.clear()
        try:
            return _run_check(items, discover=discover, web_draft=web_draft, browser_grant=browser_grant,
                              run=run, clock=clock)
        finally:
            for job in _check_jobs:
                job.cancel()
    finally:
        _check_lock.release()


def _run_check(items, *, discover, web_draft, browser_grant, run, clock):
    deadline = clock() + CHECK_TIMEOUT
    run = _bounded_run(run, deadline, clock)
    discovery_error = None
    discovery = _check_pool.submit(discover, run)
    _check_jobs.append(discovery)
    try:
        entries = discovery.result(timeout=max(0, deadline - clock()))
    except FutureTimeout:
        entries, discovery_error = None, CHECK_TIMED_OUT
    except PROBE_ERRORS:
        entries = None
        discovery_error = CHECK_TIMED_OUT if clock() >= deadline else 'Tether could not read the current tabs.'

    def inspect(pane, thread):
        if clock() >= deadline:
            return [CHECK_TIMED_OUT]
        if blocked := pane_transition.reason(pane):
            return [blocked]
        def check_time():
            if clock() >= deadline:
                raise TimeoutError(CHECK_TIMED_OUT)

        reasons = eligibility(_entry(entries, pane), thread, entries=entries, web_draft=web_draft,
                              browser_grant=browser_grant, run=run, check_time=check_time)
        return reasons if clock() <= deadline else [CHECK_TIMED_OUT]

    targets = [(item.get('pane'), item.get('thread')) if isinstance(item, dict) else (None, None) for item in items]
    futures = [_check_pool.submit(inspect, pane, thread) if entries is not None
               and isinstance(pane, str) and tmux_merge.PANE.fullmatch(pane) else None for pane, thread in targets]
    jobs = [job for job in futures if job]
    _check_jobs.extend(jobs)
    done, _ = wait(jobs, timeout=max(0, deadline - clock()))
    results = []
    for (pane, _), job in zip(targets, futures):
        if not isinstance(pane, str) or not tmux_merge.PANE.fullmatch(pane):
            reasons = [CLOSED]
        elif discovery_error is not None:
            reasons = [discovery_error]
        elif job not in done:
            reasons = [CHECK_TIMED_OUT]
        else:
            reasons = job.result()
        results.append(dict(pane=pane, ok=not reasons, reasons=reasons))
    return dict(results=results)


def dispatch(body, *, discover, discover_pane, lock, invalidate, web_draft, browser_grant, resize, run=subprocess.run,
             sleep=time.sleep, clock=time.monotonic, now=time.time):
    action = body.get('action')
    if action == 'check':
        items = body.get('panes')
        if not isinstance(items, list) or len(items) > 200:
            raise ValueError('Choose a list of up to 200 tabs to check.')
        return _check(items, discover=discover, web_draft=web_draft, browser_grant=browser_grant, run=run,
                      clock=clock)
    if action not in ('sleep', 'wake', 'keep_awake'):
        raise ValueError('Choose check, sleep, wake or keep awake.')
    pane, thread = _target(body)
    if action == 'keep_awake' and type(body.get('on')) is not bool:
        raise ValueError('Choose whether to keep this tab awake.')
    deadline = clock() + SLEEP_TIMEOUT
    finish_deadline = deadline + .75
    lease = None
    try:
        pane_transition.check(pane)
        active_run = _bounded_run(run, deadline, clock)
        if action == 'sleep' and isinstance(thread, str) and terminal_input.UUID.fullmatch(thread):
            return sleep_tab(pane, thread, discover=lambda: discover(active_run), lock=lock, invalidate=invalidate,
                             web_draft=web_draft, browser_grant=browser_grant, run=active_run, sleep=sleep,
                             clock=clock, now=now, deadline=deadline, cleanup_run=_bounded_run(run, finish_deadline, clock))
        with _before(auto_resume.transition_lock, deadline, clock):
            entries = discover(active_run)
            entry = _entry(entries, pane)
            if entry and entry.get('sleeping') and thread != entry['sleeping']['thread']:
                raise Refused(CHANGED)
            if not isinstance(thread, str) or not terminal_input.UUID.fullmatch(thread):
                raise ValueError('Choose a valid chat id.')
            asleep = _wake_chat(entry, thread) if action == 'wake' else None
            finish_run = _bounded_run(run, finish_deadline, clock)
            with _before(lock, deadline, clock):
                pane_transition.check(pane)
                if action == 'keep_awake':
                    return keep_awake(entry, thread, body['on'], invalidate=invalidate, run=active_run)
                raw, retry = _sleeping_target(entry, active_run)
                sleep_state.check_thread_owner(thread, entries, replacing=entry, wake_marker=raw,
                                               retry_wake=retry is not None, run=active_run)
                lease = pane_transition.claim(pane, pane_transition.WAKING, finish_deadline - clock() + .1, clock=clock)
                if retry is None:
                    start = _start_wake(entry, pane, asleep, raw, run=active_run, cleanup_run=finish_run,
                                        sleep=sleep, clock=clock, deadline=deadline)
                else:
                    start = _retry_wake(entry, thread, asleep, raw, active_run)
        return _finish_wake(entry, pane, thread, start, discover=lambda: discover(active_run),
                            discover_pane=lambda: discover_pane(pane, finish_run),
                            resize=resize, run=finish_run, probe_run=active_run,
                            sleep=sleep, clock=clock, lease=lease, deadline=deadline)
    except (Refused, pane_transition.Conflict):
        raise
    except PROBE_ERRORS as exc:
        raise Refused(str(exc) if isinstance(exc, RuntimeError) else
                      'Tether could not confirm the tab change. Check the terminal before retrying.') from exc
    finally:
        if lease is not None:
            try:
                invalidate(pane)
            finally:
                lease.release()

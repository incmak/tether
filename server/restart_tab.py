"""Restart a moved agent, or return a confirmation for uncertain Codex background work. Switch a Claude tab between
the terminal and a direct connection (B1774)."""
import hmac
import json
import os
import re
import secrets
import shlex
import subprocess
from threading import Lock
import sys
import time
from time import monotonic, monotonic_ns
from uuid import uuid4

import audit
import auto_resume
import cleared_chats
import codex_provider
import codex_tasks
import delegate
import helper_close
import helper_tabs
import paths
import procinfo
import projects
import sleep_state
import terminal_input
import tmux_merge


_CONFIRM_SECRET = secrets.token_bytes(32)
_CONFIRM_LIFETIME_NS = 120 * 10**9
_CONFIRM_FORMAT = re.compile(r'([0-9a-f]{1,16})-[0-9a-f]{12}\.[0-9a-f]{32}')
_CONFIRM_LOCK = Lock()
_USED_CONFIRMS = {}


class Refused(RuntimeError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _confirm_token(identity, reasons, issued):
    payload = json.dumps([*identity, sorted(reasons), issued], separators=(',', ':')).encode()
    mac = hmac.digest(_CONFIRM_SECRET, payload, 'sha256')[:16].hex()
    return f'{issued}.{mac}'


def _consume_confirm(token, identity, reasons):
    match = _CONFIRM_FORMAT.fullmatch(token)
    if not match:
        return False
    stamp = int(match[1], 16)
    issued = token.partition('.')[0]
    if not hmac.compare_digest(token, _confirm_token(identity, reasons, issued)):
        return False
    with _CONFIRM_LOCK:
        now = monotonic_ns()
        for used, expires in list(_USED_CONFIRMS.items()):
            if now >= expires:
                del _USED_CONFIRMS[used]
        expires = stamp + _CONFIRM_LIFETIME_NS
        if not stamp <= now < expires or token in _USED_CONFIRMS:
            return False
        _USED_CONFIRMS[token] = expires
        return True


def _confirm_offer(body, confirmed, identity, reasons):
    """The confirm answer to send, or None when the person already said yes to these reasons."""
    if _consume_confirm(confirmed, identity, reasons):
        return None
    # Use a nonce so another offer at the same clock tick has a new token.
    issued = f'{monotonic_ns():x}-{secrets.token_hex(6)}'
    return {'status': 'confirm', 'reasons': reasons, 'token': _confirm_token(identity, reasons, issued),
            'changed': 'confirmed' in body}


def _pane_format(run, pane, fmt):
    return run([paths.TMUX, 'display-message', '-p', '-t', pane, fmt],
               check=True, capture_output=True, text=True, timeout=5).stdout.removesuffix('\n')


_tmux_literal = sleep_state.literal


def wait_for(probe, sleep, *, timeout, now=None):
    now = now or monotonic
    deadline = now() + timeout
    while (remaining := deadline - now()) > 0:
        result = probe(remaining)
        if result:
            return result
        pause = min(.1, deadline - now())
        if pause > 0:
            sleep(pause)
    return None


def _started(run, pane, commands, sleep, *, timeout=10, now=None, ready=lambda: True):
    def probe(remaining):
        try:
            result = run([paths.TMUX, 'display-message', '-p', '-t', pane, '#{pane_current_command}'],
                         capture_output=True, text=True, timeout=min(5, remaining))
            return result.returncode == 0 and result.stdout.strip() in commands and ready()
        except (OSError, subprocess.TimeoutExpired):
            return False
    return bool(wait_for(probe, sleep, timeout=timeout, now=now))


def default_shell(run, pane):
    shell = _pane_format(run, pane, '#{default-shell}')
    if not shell:
        raise RuntimeError('Tether could not find the default shell.')
    return shell


def respawn_resume(run, pane, folder, shell, thread, command, sleep, *, on_respawn=lambda: None, now=None,
                   ready=lambda: True):
    """Start the login shell so the user's launcher is available, then type the resume command."""
    run([paths.TMUX, 'respawn-pane', '-k', '-t', pane, '-c', sleep_state.directory(folder),
         _tmux_literal(shell), '-l'], check=True, capture_output=True, timeout=5)
    on_respawn()
    if not _started(run, pane, (os.path.basename(shell),), sleep, timeout=5, now=now, ready=ready):
        return False
    sleep_state.send_resume(run, pane, thread, command)
    return True


# Claude's footer shows these beside the mode with no task running.
PROMPT_HINTS = ('← for agents', '? for shortcuts')


def _require_idle(entry, run, action):
    """Refuse a restart or switch that would end work, lose a draft or lose the chat."""
    try:
        terminal_input.verify(entry, run)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        raise Refused(409, str(exc)) from exc
    status = terminal_input.live_status(entry, run)
    if status.get('approval') or status.get('attention'):
        raise Refused(409, 'Answer the agent first.')
    if status.get('state') != 'Idle':
        raise Refused(409, 'Wait until the agent finishes its turn.')
    if any(task not in PROMPT_HINTS for task in status.get('tasks') or ()):
        raise Refused(409, f'Stop its background tasks first: a {action} ends them.')
    hold = helper_close.background_work_hold(status, entry)
    if hold == 'background':
        raise Refused(409, f'Stop its background tasks first: a {action} ends them.')
    if hold == 'unreadable':
        raise Refused(409, 'Tether could not confirm that the tab is idle. Try again.')
    if hold == 'unsent':
        raise Refused(409, 'A message in this tab was not sent. Take it back first.')
    if status.get('crons'):
        raise Refused(409, f'This tab has scheduled jobs. A {action} ends them.')
    try:
        terminal_input.empty_prompt(entry, run, read_only=True)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        raise Refused(409, str(exc)) from exc
    if not os.path.isfile(entry.get('transcript') or ''):
        raise Refused(409, "Tether cannot find this chat's history file.")


def _folder(entry, run):
    try:
        folder = procinfo.cwd(entry['owner_pid'])
    except OSError:
        folder = ''
    if not os.path.isdir(folder):
        folder = _pane_format(run, entry['id'], '#{pane_current_path}')
    if not folder:
        raise RuntimeError('Tether could not find the tab folder.')
    return folder


def _start_direct(run, pane, agent, folder, shell, thread, command, sleep, *, notice=None, fresh=False):
    """Respawn the pane with the direct-connection host and wait until it has the chat open. fresh: the host opens a new
    chat instead of `thread`, and the reply names the new one."""
    import agy_acp
    reply = {'pane': pane, 'thread': thread, 'agent': agent, 'channel': agy_acp.CHANNEL, 'started': False,
             **({'launch_notice': notice} if notice else {})}
    # A fresh start does not claim the old chat, so the old chat can open from history at once.
    if not respawn_resume(run, pane, folder, shell, str(uuid4()) if fresh else thread, command, sleep):
        reply['warning'] = 'The tab restarted, but its shell did not start. Open the tab to check.'
        return reply
    options = [('@agent_channel', agy_acp.CHANNEL), ('@agy_launch_notice_proc', None)]
    options.insert(1, ('@agy_launch_notice', notice or None))
    for name, value in options:
        run([paths.TMUX, 'set-option', '-p', *(['-t', pane, name, value] if value else ['-u', '-t', pane, name])],
            check=False, capture_output=True, timeout=5)
    agy_acp.record_project_revision(pane, run=run)
    # The host runs on the agents' Python, which can differ from the server's.
    python_names = ('python3', os.path.basename(paths.AGENT_PYTHON), os.path.basename(os.path.realpath(paths.AGENT_PYTHON)))
    ready_sess = []

    def host_ready():
        allowed_after = agy_acp.pane_tree_pids(pane, run=run)
        if not allowed_after:
            return False
        found = agy_acp.POOL.connect(pane, allowed_pids=allowed_after, timeout=1.0)
        opened = found.snapshot().get('session_id') if found is not None else None
        if opened and (opened != thread if fresh else opened == thread):
            reply['thread'] = opened
            ready_sess.append(found)
            return True
        return False

    reply['started'] = _started(run, pane, python_names, sleep, timeout=30, ready=host_ready)
    if reply['started'] and ready_sess:
        run([paths.TMUX, 'set-option', '-p', '-t', pane, '@acp_socket', ready_sess[-1].socket_path],
            check=False, capture_output=True, timeout=5)
    else:
        reply['warning'] = (f'The tab restarted, but {agy_acp.start_name(agent)} did not become ready yet. '
                            'Open the tab to check.')
    return reply


def _codex_uncertain(entry, thread):
    """Refuse while a Codex terminal tab runs anything that ends with its process. Returns what Tether could not rule out."""
    try:
        work = codex_tasks.background_work(entry)
    except codex_tasks.Unchecked as exc:
        version = terminal_input._agent_version(entry) or 'unknown'
        raise Refused(409, f'Tether could not check this tab for Codex {version} background work: {exc}') from exc
    if work.get('turn'):
        raise Refused(409, 'Codex is running a turn. Wait until it finishes, then try again.')
    if work['terminals']:
        raise Refused(409, 'Stop its background terminals first: a restart ends them. '
                           'Type /stop in the tab, or /ps to see them.')
    if subagents := work['subagents']:
        name = subagents[0]['name']
        if len(subagents) > 1:
            member = f', including {name}' if name else ''
            raise Refused(409, f'{len(subagents)} Codex subagents are still working{member}. '
                               'A restart ends them. Wait until they finish.')
        label = f' ({name})' if name else ''
        raise Refused(409, f'A Codex subagent{label} is still working: a restart ends it. Wait until it finishes.')
    if cells := work['cells']:
        cell = cells[0]['cell']
        cell_thread = cells[0]['thread']
        if cell_thread != thread:
            name = cells[0]['name'] or cell_thread
            target = f'{name} (thread {cell_thread})' if name != cell_thread else name
            raise Refused(409, f'Codex subagent {name} has not collected Code Mode cell {cell}. '
                               f'Ask Codex to have {target} wait for cell {cell} in a new turn, then restart.')
        raise Refused(409, f'Codex has not collected Code Mode cell {cell}. '
                           f'Ask Codex to wait for cell {cell}, then restart.')
    if work['hooks']:
        raise Refused(409, 'A Codex hook is still running: a restart ends it. Try again when it finishes.')
    if reasons := work['blocked']:
        version = terminal_input._agent_version(entry) or 'unknown'
        raise Refused(409, f'Tether could not read all Codex history for this tab: {reasons[0]} (Codex {version})')
    return work['uncertain']


def _restart_direct(entry, run, sleep, *, why='', context=None):
    """Restart an idle direct tab's host on this server's code, with the same chat, model, effort and mode.
    context: start a new chat with this brief instead (see clear). When that start can still be going on, the reply has
    'unsure' and the old chat stays closed: two hosts must not share the tab."""
    import agy_acp
    pane, thread, agent = entry['id'], entry['thread'], entry['agent']
    adapted = agent in ('claude', 'codex')
    folder = _folder(entry, run)
    try:
        agy_acp.require_trusted(folder, credential=entry.get('agy_credential'), agent=agent)
    except ValueError as exc:
        raise Refused(409, str(exc)) from exc
    allowed_before = agy_acp.pane_tree_pids(pane, run=run)
    sess = (agy_acp.POOL.connect(pane, expected_instance=entry.get('acp_instance'), allowed_pids=allowed_before)
            if allowed_before else None)
    snap = sess.snapshot(fresh=True) if sess is not None else {}
    opts = snap.get('config_options') or []
    cur_model = next((o.get('currentValue') for o in opts if isinstance(o, dict) and o.get('id') == 'model'), None)
    cur_effort = (agy_acp._effort_option(opts) or {}).get('currentValue')
    cur_mode = agy_acp.current_mode(snap)
    if adapted and not cur_mode:
        raise Refused(409, MODE_UNKNOWN)
    # B4/B3: only pass --full-auto when cur_mode is unknown or 'auto', and check sandbox once here so
    # fallback sets @agy_launch_notice and returns launch_notice.
    fallback_notice = None
    acp_full_auto = False
    if agent == 'antigravity' and cur_mode in (None, 'auto'):
        import antigravity_provider
        want_full_auto = delegate.agy_full_auto()
        sandbox = terminal_input._sandbox_decision(entry.get('agy_credential'), want_full_auto)
        acp_full_auto = want_full_auto and sandbox['mode'] == 'auto'
        fallback_notice = antigravity_provider.default_fallback_notice(sandbox)
    choices = dict(model=cur_model, effort=cur_effort, mode=cur_mode, full_auto=acp_full_auto,
                   credential=entry.get('agy_credential'), agent=agent,
                   plan=agent == 'codex' and agy_acp.in_plan(snap))
    command = agy_acp.host_command(folder, pane=pane, resume=thread, **choices)
    shell = default_shell(run, pane)
    title = delegate.source_title(entry, fallback=pane)
    if adapted:
        _close_idle(pane, expected_instance=entry.get('acp_instance'), allowed_pids=allowed_before, run=run)
    if context:
        audit.record('tab.clear', f'Started a fresh chat in tab {title}', pane=pane, channel=agy_acp.CHANNEL)
        reply = _start_direct(run, pane, agent, folder, shell, thread,
                              agy_acp.host_command(folder, pane=pane, context=context, **choices), sleep, fresh=True)
        if reply['started']:
            return reply
        try:
            if not _host_gone(run, pane, shell):  # it may still start, or have become ready late
                _close_idle(pane, run=run)
        except Refused as exc:
            return {**reply, 'unsure': True, 'warning': f'Claude did not confirm the fresh chat in time. {exc}'}
        why = ' after a fresh chat did not start'
    audit.record('tab.restart', f'Restarted tab {title} (acp){why}', pane=pane, channel=agy_acp.CHANNEL)
    if not adapted:
        agy_acp.close_host(pane, expected_instance=entry.get('acp_instance'), allowed_pids=allowed_before, run=run)
    return _start_direct(run, pane, agent, folder, shell, thread, command, sleep, notice=fallback_notice)


def clear(entry, messages, *, run=subprocess.run, sleep=time.sleep):
    """/clear in an idle direct Claude tab: start a fresh chat in the same tab that knows what the old one was about
    (B2011). The old chat stays in history. messages() reads the old chat. Returns the new chat's id.

    The adapter refuses /clear, so Tether replaces the host. A tab that is busy, or a fresh chat that does not start,
    keeps the old chat."""
    pane, thread = entry['id'], entry.get('thread')
    if (entry.get('agent') != 'claude' or entry.get('agent_channel') != 'acp' or entry.get('pending_conversation')
            or entry.get('friday_think') or entry.get('friday_ask') or entry.get('friday_draft')
            or not isinstance(thread, str) or not terminal_input.UUID.fullmatch(thread)):
        raise Refused(409, 'This tab cannot start a fresh chat.')
    if not os.path.isfile(entry.get('transcript') or ''):
        raise Refused(409, 'This chat is already empty.')
    _require_idle(entry, run, 'clear')
    earlier = cleared_chats.load(cleared_chats.path(thread))
    context = cleared_chats.save(cleared_chats.brief(messages(), entry['transcript'], earlier))
    try:
        reply = _restart_direct(entry, run, sleep, context=context)
    except Refused:  # nothing started
        context.unlink(missing_ok=True)
        raise
    if reply.get('unsure'):  # the fresh host can still read the brief: it stays
        raise Refused(503, f"{reply['warning']} Open the tab to check.")
    context.unlink(missing_ok=True)  # the fresh chat's host moved it to the chat's id, or no fresh chat is left
    if reply['thread'] == thread:
        raise Refused(503, 'Claude did not start a fresh chat, so Tether opened the old one again.' if reply['started']
                      else 'Claude did not start a fresh chat. Open the tab to check.')
    try:
        helper_tabs.rebind(pane, thread, reply['thread'], run)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:  # the fresh chat is open already
        print(f'helper records not moved after /clear in {pane}: {exc!r}', file=sys.stderr, flush=True)
    return reply['thread']


def update_host(entry, entries, *, run=subprocess.run, sleep=time.sleep):
    """Replace the host of an idle direct Claude or Codex tab with one on this server's code (B1944). The same checks
    as a restart refuse it while the tab has a turn, a question, a draft, background tasks or scheduled jobs, and
    the old host closes only while it is idle."""
    # Check this tab's row in entries, a newer list than the one that chose it. The owner check knows the tab by it.
    thread = entry.get('thread')
    entry = next((row for row in entries if row['id'] == entry['id'] and row.get('thread') == thread
                  and row.get('acp_instance') == entry.get('acp_instance')), None)
    if entry is None:
        raise Refused(409, 'This tab changed. Tether checks it again later.')
    if (entry.get('agent_channel') != 'acp' or entry.get('agent') not in ('claude', 'codex') or entry.get('sleeping')
            or entry.get('friday_think') or entry.get('friday_ask') or entry.get('friday_draft')
            or entry.get('pending_conversation') or not isinstance(thread, str) or not terminal_input.UUID.fullmatch(thread)):
        raise Refused(409, 'This tab cannot update its direct connection.')
    sleep_state.check_thread_owner(thread, entries, replacing=entry, run=run)
    _require_idle(entry, run, 'restart')
    return _restart_direct(entry, run, sleep, why=' to update its direct connection')


def restart(body, *, sessions, forget_sessions, run=subprocess.run, sleep=time.sleep):
    pane, thread = body.get('pane'), body.get('thread')
    if not isinstance(pane, str) or not tmux_merge.PANE.fullmatch(pane):
        raise ValueError('Choose a pane.')
    if not isinstance(thread, str) or not terminal_input.UUID.fullmatch(thread):
        raise ValueError('Choose a valid chat id.')
    project, session = body.get('project'), body.get('session')
    # An empty project is the offer for a session that gets its project on the agent's next start.
    if (not isinstance(project, str) or (project and not projects.ID.fullmatch(project))
            or not isinstance(session, str) or not 0 < len(session) <= 200):
        raise ValueError('Choose a valid tab.')
    confirmed = body.get('confirmed', '')
    if not isinstance(confirmed, str) or len(confirmed) > 64:
        raise ValueError('Choose a valid restart confirmation.')
    forget_sessions()
    entries = list(sessions())
    entry = next((item for item in entries if item['id'] == pane), None)
    # A bound Friday helper cannot restart, so there is no replacement owner to check.
    if (entry is not None and (entry.get('friday_think') or entry.get('friday_ask'))
            and entry['agent'] in ('claude', 'codex')
            and entry.get('thread') == thread and not entry.get('pending_conversation')):
        sleep_state.check_thread(entry, thread)
        if entry.get('friday_ask'):
            raise Refused(409, 'The Friday Ask helper cannot restart.')
        raise Refused(409, 'Ask Friday to open a thinking chat again.')
    # Restart replaces this live owner. A separate live owner or sleep marker still vetoes it.
    sleep_state.check_thread_owner(thread, entries, replacing=entry, run=run)
    if entry is None:
        raise Refused(404, 'That tab has closed.')
    sleep_state.check_thread(entry, thread)
    agent = entry['agent']
    acp = entry.get('agent_channel') == 'acp'
    adapted = acp and agent in ('claude', 'codex')
    if agent not in ('claude', 'codex') and not acp:
        raise Refused(409, 'Only Claude and Codex tabs can restart.')
    if entry.get('thread') != thread or entry.get('pending_conversation'):
        raise Refused(409, 'That tab now holds another chat. Reload and try again.')
    if entry.get('friday_draft'):
        raise Refused(409, 'Ask Friday to make the prompt again.')
    info = tmux_merge.restart_info(run, pane, entry['tmux_session'])
    if info is None:
        raise Refused(409, "This tab already uses its session's project.")
    if info['project'] != project or info['session'] != session:
        raise Refused(409, 'This tab moved again. Reload and try again.')
    _require_idle(entry, run, 'restart')

    override = False
    if agent == 'codex' and not acp:
        if reasons := _codex_uncertain(entry, thread):
            if offer := _confirm_offer(body, confirmed, (pane, thread, project, session), reasons):
                return offer
            override = True

    if acp:
        return _restart_direct(entry, run, sleep)
    folder = _folder(entry, run)
    profile = None
    if agent == 'codex':
        saved = auto_resume.saved_tab(pane) or {}
        profile = saved['profile'] if 'profile' in saved else codex_provider.launch_profile()
        import spend_guard
        spend_guard.check_profile(agent, profile)  # a restart starts a paid Codex process again
    command = terminal_input.resume_command(thread, agent=agent, profile=profile)
    shell = default_shell(run, pane)
    title = delegate.source_title(entry, fallback=pane)
    suffix = ' without a full background-work check' if override else ''
    audit.record('tab.restart', f'Restarted tab {title}{suffix}', pane=pane)
    reply = {'pane': pane, 'thread': thread, 'agent': agent, 'started': False}
    if not respawn_resume(run, pane, folder, shell, thread, command, sleep):
        reply['warning'] = 'The tab restarted, but its shell did not start. Open the tab to check.'
        return reply
    reply['started'] = _started(run, pane, ('claude',) if agent == 'claude' else ('node', 'codex'), sleep)
    if not reply['started']:
        name = 'Claude' if agent == 'claude' else 'Codex'
        reply['warning'] = f'The tab restarted, but {name} did not start yet. Open the tab to check.'
    return reply


MODE_UNKNOWN = ('Tether could not read the permission mode of this tab, so it changed nothing. '
                'Close any menu in the tab, then try again.')
CLAUDE_EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')


def _terminal_choices(entry, run):
    """(model, effort, mode id) of an idle Claude terminal tab. Refuses when the screen does not show the mode: a
    guess could let a tab in plan mode write."""
    import agents
    import claude_acp
    import claude_hooks
    import footer
    metrics = agents.claude_metrics(entry['thread'])
    model = (metrics.get('model') or {}).get('id')
    try:
        state = claude_hooks.read_state(entry['thread'])
    except (OSError, ValueError, KeyError, TypeError):
        state = None
    effort = claude_hooks.with_effort({}, metrics, state).get('effort')
    screen = footer.mode_screen(terminal_input.capture(entry, run, styled=True))
    mode = footer.mode_key(screen['mode']) if screen.get('mode_row') and not screen.get('mode_problem') else None
    if not mode:
        raise Refused(409, MODE_UNKNOWN)
    return model, effort if effort in CLAUDE_EFFORTS else None, claude_acp.MODE_IDS.get(mode, mode)


def _terminal_command(agent, thread, model, effort, mode):
    if agent == 'codex':
        import codex_acp
        flags = [*(('-m', model) if model else ()),
                 *(('-c', f'model_reasoning_effort="{effort}"') if effort else ()), *codex_acp.MODE_FLAGS[mode]]
        return ' '.join([terminal_input.resume_command(thread, agent='codex'), *map(shlex.quote, flags)])
    command = terminal_input.resume_command(thread)
    # The mode is always named: without it Claude starts in the settings' default mode, which may ask less.
    for flag, value in (('--model', None if model == 'default' else model), ('--effort', effort),
                        ('--permission-mode', mode)):
        if value:
            command += f' {flag} {shlex.quote(value)}'
    return command


def _host_gone(run, pane, shell):
    """True only when the pane proves it: its shell is in front again and no host is left in its process tree."""
    import agy_acp
    try:
        front = _pane_format(run, pane, '#{pane_current_command}')
    except (OSError, subprocess.SubprocessError):
        return False
    tree = agy_acp.pane_tree_pids(pane, run=run)
    return front == os.path.basename(shell) and bool(tree) and not any(map(agy_acp.is_host_process, tree))


def _close_idle(pane, **options):
    """End a direct Claude or Codex tab's host, only while it is idle. Refuses, and the pane must not be respawned, otherwise."""
    import agy_acp
    try:
        agy_acp.close_host(pane, only_idle=True, **options)
    except agy_acp.HostError as exc:
        raise Refused(409, str(exc)) from exc


def switch(body, *, sessions, forget_sessions, run=subprocess.run, sleep=time.sleep):
    """Move an idle Claude or Codex tab between the terminal and a direct connection. The chat, model, effort and mode stay."""
    import agy_acp
    import claude_acp
    import codex_acp
    pane, thread, channel = body.get('pane'), body.get('thread'), body.get('channel')
    if not isinstance(pane, str) or not tmux_merge.PANE.fullmatch(pane):
        raise ValueError('Choose a pane.')
    if not isinstance(thread, str) or not terminal_input.UUID.fullmatch(thread):
        raise ValueError("Send this tab's first message, then switch it.")
    if channel not in ('tui', agy_acp.CHANNEL):
        raise ValueError('Choose terminal or direct.')
    confirmed = body.get('confirmed', '')
    if not isinstance(confirmed, str) or len(confirmed) > 64:
        raise ValueError('Choose a valid confirmation.')
    forget_sessions()
    entries = list(sessions())
    entry = next((item for item in entries if item['id'] == pane), None)
    sleep_state.check_thread_owner(thread, entries, replacing=entry, run=run)
    if entry is None:
        raise Refused(404, 'That tab has closed.')
    sleep_state.check_thread(entry, thread)
    agent = entry['agent']
    if agent not in ('claude', 'codex') or any(entry.get(key) for key in ('friday_think', 'friday_ask', 'friday_draft')):
        raise Refused(409, 'Only Claude and Codex tabs can switch between terminal and direct.')
    if entry.get('thread') != thread or entry.get('pending_conversation'):
        raise Refused(409, 'That tab now holds another chat. Reload and try again.')
    direct = agy_acp.is_acp(entry)
    if direct == (channel == agy_acp.CHANNEL):
        raise Refused(409, 'This tab already uses that connection.')
    name = agy_acp.agent_name(entry)
    if not direct and (why := (claude_acp if agent == 'claude' else codex_acp).refusal()):
        raise Refused(409, why)
    if entry.get('codex_profile'):
        raise Refused(409, codex_acp.PLAN_ONLY)
    _require_idle(entry, run, 'switch')
    folder = _folder(entry, run)
    shell = default_shell(run, pane)
    title = delegate.source_title(entry, fallback=pane)
    if direct:
        allowed = agy_acp.pane_tree_pids(pane, run=run)
        sess = agy_acp.POOL.connect(pane, expected_instance=entry.get('acp_instance'), allowed_pids=allowed) if allowed else None
        if sess is None:
            raise Refused(409, f'Tether could not reach {name} in this tab. Try again.')
        snap = sess.snapshot(fresh=True)
        opts = snap.get('config_options') or []
        model = next((o.get('currentValue') for o in opts if isinstance(o, dict) and o.get('id') == 'model'), None)
        effort = (agy_acp._effort_option(opts) or {}).get('currentValue')
        choices = (model, effort if agent == 'codex' or effort in CLAUDE_EFFORTS else None, agy_acp.current_mode(snap))
        if not choices[2] or agent == 'codex' and choices[2] not in codex_acp.MODE_FLAGS:
            raise Refused(409, MODE_UNKNOWN)
        if agent == 'codex' and agy_acp.in_plan(snap):  # a resumed terminal chat could start outside Plan mode
            raise Refused(409, codex_acp.IN_PLAN_MODE)
    else:
        try:
            agy_acp.require_trusted(folder, agent=agent)
        except ValueError as exc:
            raise Refused(409, str(exc)) from exc
        if agent == 'claude':
            choices = _terminal_choices(entry, run)
        else:
            choices = codex_acp.last_turn(entry['transcript'])
            if not choices[2]:
                raise Refused(409, 'This chat is in Plan mode or uses Codex permissions that a direct tab does not have. '
                                   'Change them in Codex, send a message, then switch.')
            # As in restart: what Tether cannot see could still run in this tab, so the person decides.
            if reasons := _codex_uncertain(entry, thread):
                if offer := _confirm_offer(body, confirmed, (pane, thread, 'tab-channel', channel, ''), reasons):
                    return offer
        _require_idle(entry, run, 'switch')  # again, right before the respawn: the agent can start a turn by itself
    if direct:
        _close_idle(pane, expected_instance=entry.get('acp_instance'), allowed_pids=allowed, run=run)
    audit.record('tab.channel', f"Switched tab {title} to {'the terminal' if direct else 'a direct connection'}",
                 pane=pane, channel=channel)
    warning = None
    if not direct:
        model, effort, mode = choices
        command = agy_acp.host_command(folder, pane=pane, resume=thread, model=model, effort=effort, mode=mode,
                                       agent=agent)
        reply = _start_direct(run, pane, agent, folder, shell, thread, command, sleep)
        if reply['started']:
            return reply
        warning = f'{name} did not start on a direct connection, so Tether opened this chat in the terminal again.'
        try:
            if not _host_gone(run, pane, shell):  # it may still start, or have become ready late
                _close_idle(pane, run=run)
        except Refused as exc:
            return {**reply, 'warning': f'{name} did not confirm the direct connection in time. {exc}'}
    agy_acp.clear_pane_markers(pane, run=run)
    reply = {'pane': pane, 'thread': thread, 'agent': agent, 'channel': 'tui', 'started': False}
    if respawn_resume(run, pane, folder, shell, thread, _terminal_command(agent, thread, *choices), sleep):
        reply['started'] = _started(run, pane, ('claude',) if agent == 'claude' else ('node', 'codex'), sleep)
    if not reply['started']:
        warning = f'The tab switched, but {name} did not start in the terminal yet. Open the tab to check.'
    return {**reply, **({'warning': warning} if warning else {})}

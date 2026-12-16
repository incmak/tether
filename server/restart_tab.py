"""Restart a moved agent, or return a confirmation for uncertain Codex background work."""
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
from threading import Lock
import time
from time import monotonic, monotonic_ns

import audit
import auto_resume
import codex_provider
import codex_tasks
import delegate
import helper_close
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
    acp = agent == 'antigravity' and entry.get('agent_channel') == 'acp'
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
    try:
        terminal_input.verify(entry, run)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        raise Refused(409, str(exc)) from exc
    status = terminal_input.live_status(entry, run)
    if status.get('approval') or status.get('attention'):
        raise Refused(409, 'Answer the agent first.')
    if status.get('state') != 'Idle':
        raise Refused(409, 'Wait until the agent finishes its turn.')
    if status.get('tasks'):
        raise Refused(409, 'Stop its background tasks first: a restart ends them.')
    hold = helper_close.background_work_hold(status, entry)
    if hold == 'background':
        raise Refused(409, 'Stop its background tasks first: a restart ends them.')
    if hold == 'unreadable':
        raise Refused(409, 'Tether could not confirm that the tab is idle. Try again.')
    if status.get('crons'):
        raise Refused(409, 'This tab has scheduled jobs. A restart ends them.')
    try:
        terminal_input.empty_prompt(entry, run, read_only=True)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        raise Refused(409, str(exc)) from exc
    if not os.path.isfile(entry.get('transcript') or ''):
        raise Refused(409, "Tether cannot find this chat's history file.")

    override = False
    if agent == 'codex':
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
        if reasons := work['uncertain']:
            identity = (pane, thread, project, session)
            override = _consume_confirm(confirmed, identity, reasons)
            if not override:
                # Use a nonce so another offer at the same clock tick has a new token.
                issued = f'{monotonic_ns():x}-{secrets.token_hex(6)}'
                return {'status': 'confirm', 'reasons': reasons, 'token': _confirm_token(identity, reasons, issued),
                        'changed': 'confirmed' in body}

    try:
        folder = procinfo.cwd(entry['owner_pid'])
    except OSError:
        folder = ''
    if not os.path.isdir(folder):
        folder = _pane_format(run, pane, '#{pane_current_path}')
    if not folder:
        raise RuntimeError('Tether could not find the tab folder.')
    if acp:
        import agy_acp
        try:
            agy_acp.require_trusted(folder, credential=entry.get('agy_credential'))
        except ValueError as exc:
            raise Refused(409, str(exc)) from exc
        allowed_before = agy_acp.pane_tree_pids(pane, run=run)
        sess = (agy_acp.POOL.connect(pane, expected_instance=entry.get('acp_instance'), allowed_pids=allowed_before)
                if allowed_before else None)
        snap = sess.snapshot(fresh=True) if sess is not None else {}
        opts = snap.get('config_options') or []
        cur_model = next((o.get('currentValue') for o in opts if isinstance(o, dict) and o.get('id') == 'model'), None)
        cur_effort = next((o.get('currentValue') for o in opts if isinstance(o, dict) and o.get('id') == 'thought_level'), None)
        cur_mode = agy_acp.current_mode(snap)
        # B4/B3: only pass --full-auto when cur_mode is unknown or 'auto', and check sandbox once here so
        # fallback sets @agy_launch_notice and returns launch_notice.
        fallback_notice = None
        acp_full_auto = False
        if cur_mode in (None, 'auto'):
            import antigravity_provider
            want_full_auto = delegate.agy_full_auto()
            sandbox = terminal_input._sandbox_decision(entry.get('agy_credential'), want_full_auto)
            acp_full_auto = want_full_auto and sandbox['mode'] == 'auto'
            fallback_notice = antigravity_provider.default_fallback_notice(sandbox)
        command = agy_acp.host_command(folder, pane=pane, resume=thread, model=cur_model, effort=cur_effort,
                                       mode=cur_mode, full_auto=acp_full_auto,
                                       credential=entry.get('agy_credential'))
        shell = default_shell(run, pane)
        title = delegate.source_title(entry, fallback=pane)
        audit.record('tab.restart', f'Restarted tab {title} (acp)', pane=pane, channel=agy_acp.CHANNEL)
        agy_acp.close_host(pane, expected_instance=entry.get('acp_instance'), allowed_pids=allowed_before, run=run)
        reply = {'pane': pane, 'thread': thread, 'agent': agent, 'channel': agy_acp.CHANNEL, 'started': False,
                 **({'launch_notice': fallback_notice} if fallback_notice else {})}
        if not respawn_resume(run, pane, folder, shell, thread, command, sleep):
            reply['warning'] = 'The tab restarted, but its shell did not start. Open the tab to check.'
            return reply
        run([paths.TMUX, 'set-option', '-p', '-t', pane, '@agent_channel', agy_acp.CHANNEL],
            check=False, capture_output=True, timeout=5)
        if fallback_notice:
            run([paths.TMUX, 'set-option', '-p', '-t', pane, '@agy_launch_notice', fallback_notice],
                check=False, capture_output=True, timeout=5)
        else:
            run([paths.TMUX, 'set-option', '-p', '-u', '-t', pane, '@agy_launch_notice'],
                check=False, capture_output=True, timeout=5)
        run([paths.TMUX, 'set-option', '-p', '-u', '-t', pane, '@agy_launch_notice_proc'],
            check=False, capture_output=True, timeout=5)
        agy_acp.record_project_revision(pane, run=run)
        python_names = ('python3', f'python{sys.version_info.major}.{sys.version_info.minor}')
        ready_sess = []

        def host_ready():
            allowed_after = agy_acp.pane_tree_pids(pane, run=run)
            if not allowed_after:
                return False
            found = agy_acp.POOL.connect(pane, allowed_pids=allowed_after, timeout=1.0)
            if found is not None and found.snapshot().get('session_id') == thread:
                ready_sess.append(found)
                return True
            return False

        reply['started'] = _started(run, pane, python_names, sleep, timeout=30, ready=host_ready)
        if reply['started'] and ready_sess:
            run([paths.TMUX, 'set-option', '-p', '-t', pane, '@acp_socket', ready_sess[-1].socket_path],
                check=False, capture_output=True, timeout=5)
        else:
            reply['warning'] = 'The tab restarted, but Antigravity ACP did not become ready yet. Open the tab to check.'
        return reply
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

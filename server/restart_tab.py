"""Restart a moved agent in its existing tmux pane."""
import os
import subprocess
import time
from time import monotonic

import audit
import auto_resume
import codex_provider
import codex_tasks
import delegate
import paths
import procinfo
import projects
import sleep_state
import terminal_input
import tmux_merge


class Refused(RuntimeError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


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
    forget_sessions()
    entries = list(sessions())
    entry = next((item for item in entries if item['id'] == pane), None)
    # A bound thinking tab cannot restart, so there is no replacement owner to check.
    if (entry is not None and entry.get('friday_think') and entry['agent'] in ('claude', 'codex')
            and entry.get('thread') == thread and not entry.get('pending_conversation')):
        sleep_state.check_thread(entry, thread)
        raise Refused(409, 'Ask Friday to open a thinking chat again.')
    # Restart replaces this live owner. A separate live owner or sleep marker still vetoes it.
    sleep_state.check_thread_owner(thread, entries, replacing=entry, run=run)
    if entry is None:
        raise Refused(404, 'That tab has closed.')
    sleep_state.check_thread(entry, thread)
    agent = entry['agent']
    if agent not in ('claude', 'codex'):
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
    if status.get('crons'):
        raise Refused(409, 'This tab has scheduled jobs. A restart ends them.')
    if agent == 'codex':
        try:
            terminals = codex_tasks.background_terminals(entry)
        except codex_tasks.Unchecked as exc:
            version = terminal_input._agent_version(entry) or 'unknown'
            raise Refused(409, f'Tether could not check this tab for Codex {version} background terminals, '
                               'so it did not restart it.') from exc
        if terminals:
            raise Refused(409, 'Stop its background terminals first: a restart ends them. '
                               'Type /stop in the tab, or /ps to see them.')
    try:
        terminal_input.empty_prompt(entry, run, read_only=True)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        raise Refused(409, str(exc)) from exc
    if not os.path.isfile(entry.get('transcript') or ''):
        raise Refused(409, "Tether cannot find this chat's history file.")

    try:
        folder = procinfo.cwd(entry['owner_pid'])
    except OSError:
        folder = ''
    if not os.path.isdir(folder):
        folder = _pane_format(run, pane, '#{pane_current_path}')
    if not folder:
        raise RuntimeError('Tether could not find the tab folder.')
    profile = None
    if agent == 'codex':
        saved = auto_resume.saved_tab(pane) or {}
        profile = saved['profile'] if 'profile' in saved else codex_provider.launch_profile()
    command = terminal_input.resume_command(thread, agent=agent, profile=profile)
    shell = default_shell(run, pane)
    audit.record('tab.restart', f'Restarted tab {delegate.source_title(entry, fallback=pane)}', pane=pane)
    reply = {'pane': pane, 'thread': thread, 'agent': agent, 'started': False}
    if not respawn_resume(run, pane, folder, shell, thread, command, sleep):
        reply['warning'] = 'The tab restarted, but its shell did not start. Open the tab to check.'
        return reply
    reply['started'] = _started(run, pane, ('claude',) if agent == 'claude' else ('node', 'codex'), sleep)
    if not reply['started']:
        name = 'Claude' if agent == 'claude' else 'Codex'
        reply['warning'] = f'The tab restarted, but {name} did not start yet. Open the tab to check.'
    return reply

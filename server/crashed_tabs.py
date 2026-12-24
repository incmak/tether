"""Tabs that a tab opened and whose agent no longer runs: the pane is back at an idle shell (B1673).

Every prompt waits for the hook that calls owned(), so this module stays light. It reads the process table only when
a tab of this owner shows a shell.
"""
import json
import re
import time

SHELLS = ('zsh', 'bash', 'sh', 'dash', 'fish', 'ksh', 'tcsh')
START_WAIT = 300  # the agent of a new tab may not run yet (helper_tabs.START_WAIT)
NAMED = 3
_FORMAT = '\t'.join('#{' + name + '}' for name in (
    'pane_id', 'pane_pid', 'pane_dead', 'pane_current_command', '@tether_sleep', '@tether_helper', '@chat_name'))


def idle_shell(pid, processes):
    """The shell runs and has no child. An ACP host, an updater or a launcher is a child, so such a tab is not idle."""
    return pid in processes and not any(parent == pid for parent, _ in processes.values())


def _opened_by(raw, pane, thread, now):
    """Whether this start record names the pane and its conversation as opener. close refuses any other conversation.
    A tab for a separate task (kind 'own') counts too: a backlog handoff is one. A tab that the user moved out of the
    task does not."""
    try:
        record = json.loads(raw)
    except ValueError:
        return False
    if not isinstance(record, dict) or record.get('owner_pane') != pane:
        return False
    if record.get('owner_thread') is not None and record['owner_thread'] != thread:
        return False
    if record.get('kind') == 'own' and record.get('moved_by') == 'user':
        return False
    sent = record.get('sent_at')
    return type(sent) in (int, float) and (bool(record.get('helper_thread')) or now - sent >= START_WAIT)


def owned(pane, thread, tmux, table=None, now=time.time):
    """[{'pane', 'name'}] of the tabs this pane's conversation opened that sit at an idle shell. tmux(*args) runs one
    tmux command."""
    shown = tmux('list-panes', '-a', '-F', _FORMAT)
    if shown.returncode:
        return []
    found = []
    for line in shown.stdout.splitlines():
        parts = line.split('\t', 6)
        if len(parts) != 7:
            continue
        target, pid, dead, command, sleep, raw, name = parts
        if (target != pane and pid.isdigit() and dead == '0' and command in SHELLS and not sleep
                and _opened_by(raw, pane, thread, now())):
            found.append((int(pid), {'pane': target, 'name': name}))
    if not found:
        return []
    if table is None:
        import procinfo
        table = procinfo.table
    processes = table(fresh=True, strict=True)
    return [row for pid, row in found if idle_shell(pid, processes)]


def line(pane, thread, tmux):
    """[one line for the owner's prompt], or [] when no owned tab is at a shell or a read fails."""
    if not re.fullmatch(r'%[0-9]+', pane):
        return []
    try:
        rows = owned(pane, thread, tmux)
    except Exception:  # noqa: BLE001 - a hook must never stop a prompt
        return []
    if not rows:
        return []
    names = ', '.join(f'{row["pane"]} "{row["name"][:40]}"' if row['name'] else row['pane'] for row in rows[:NAMED])
    more = f' and {len(rows) - NAMED} more (see `agent_tab_cli.py list`)' if len(rows) > NAMED else ''
    return [f'No agent runs in these tabs that you opened: {names}{more}. It crashed or someone closed it. Check '
            'whether the task is done. If not, restart it in a new tab or tell the user. '
            '`close --pane %N` closes the old tab.']

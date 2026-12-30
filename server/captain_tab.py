"""The Captain tab: a normal chat tab that is marked as the Captain of one project (@tether_role captain-<project id>).

open_tab: the person opens it from the sidebar. A project has one; Tether starts it when there is none.
serve: agent_captain_cli.py runs in that tab. It reads helpers and tabs and starts jobs. What only the person may do
(answer, approve, merge, pause, stop) is not here: captain.post has it, behind answer_gate."""
import hmac
import re
import threading
import time

import audit
import auth
import caller_pane
import captain
import captain_rules
import delegate
import needs
import paths
import projects
import undo_store
from terminal_input import new_window_after

PATH = '/mobile/api/captain-agent'
OPEN_PATH = '/mobile/api/captain-tab'
AGENTS = ('claude', 'codex', 'antigravity')
NAME, ICON = 'Captain', 'compass'
MAX_REPLY = 20000
NOT_CAPTAIN = 'This tab is not the Captain of a project. Open Captain in the Tether sidebar.'
PANE = re.compile(r'%[0-9]+')


def _mark(run, pane, project):
    options = {'@chat_name': NAME, '@chat_name_at': str(int(time.time() * 1000)), '@chat_icon': ICON, '@chat_icon_by': 'tether',
               '@tether_role': f'captain-{project}'}
    run([paths.TMUX, *' ; '.join(f'set-option -p -t {pane} {key} {value}' for key, value in options.items()).split(' ')],
        check=True, capture_output=True, text=True, timeout=5)


def _unmark(run, pane, name=None):
    run([paths.TMUX, 'set-option', '-p', '-u', '-t', pane, '@tether_role'], capture_output=True, text=True, timeout=5)
    if name:
        run([paths.TMUX, 'set-option', '-p', '-t', pane, '@chat_name', name], capture_output=True, text=True, timeout=5)


def follow(entry, pane, run):
    """The chat goes on with another agent in a new tab: that tab is the Captain now."""
    project = captain_rules.project_of(f'captain-{entry.get("captain")}')
    if project:
        _mark(run, pane, project)
        _unmark(run, entry['id'], 'Captain before')


def _project_of(entry, run, seen):
    session = entry.get('tmux_session')
    if session not in seen:
        try:
            seen[session] = projects.session_project(session, run, create=False)[0]
        except projects.ProjectError:
            seen[session] = None
    return seen[session]


STARTING = 20  # seconds until a new tab must run its agent; before that it still looks like a plain shell
_opening, _started = threading.Lock(), {}  # project: (pane, time)


def _starting(project, run):
    pane, at = _started.get(project, ('', 0))
    if not pane or time.monotonic() - at > STARTING:
        return None
    shown = run([paths.TMUX, 'display-message', '-p', '-t', pane, '#{pane_id}'], capture_output=True, text=True, timeout=5)
    return pane if shown.stdout.strip() == pane else None


def open_tab(body, entries, run):
    with _opening:  # two taps open one tab
        return _open_tab(body, entries, run)


def _open_tab(body, entries, run):
    """{'pane', 'thread', 'new'}. text: the first message, which only a new tab gets; the page sends it to an open one."""
    project, text, near = body.get('project'), body.get('text'), body.get('near')
    if text is not None and (not isinstance(text, str) or not text.strip() or len(text) > captain.MAX_TEXT):
        raise captain.CaptainError('Enter a message.')
    engine = captain.get_captain()
    with engine.lock:
        folder = engine._project(project)['repos'][0]['path']
    starting = _starting(project, run)
    for entry in entries:
        if entry.get('captain') == project:
            if entry.get('agent') in AGENTS or entry.get('sleeping'):
                return {'pane': entry['id'], 'thread': entry.get('thread'), 'new': False}
            if entry['id'] != starting:
                _unmark(run, entry['id'])  # its agent ended, so it is a plain shell
    if starting:
        if text is not None:
            raise captain.CaptainError('Captain is starting. Send it again in a moment.', 409)
        return {'pane': starting, 'thread': None, 'new': True}
    seen = {}
    source = (next((entry for entry in entries if entry['id'] == near and _project_of(entry, run, seen) == project), None)
              or next((entry for entry in entries if _project_of(entry, run, seen) == project), None)
              or next((entry for entry in entries if entry['id'] == near), None))
    if source is None:
        raise captain.CaptainError('Open a tab of this project first, so that Tether knows where Captain belongs.', 409)
    command = 'claude' if text is None else delegate.launch_command(source, 'claude', delegate.write_prompt(text.strip()), NAME)
    pane = new_window_after(source['id'], run, cwd=folder, group='', by_user=True, detached=True)
    _mark(run, pane, project)
    for keys in (['-l', command], ['Enter']):
        run([paths.TMUX, 'send-keys', '-t', pane, *keys], check=True, capture_output=True, text=True, timeout=5)
    _started[project] = (pane, time.monotonic())
    return {'pane': pane, 'thread': None, 'new': True}


# What the agent in the tab can ask

DOING = {'plan': 'Builder: writing the plan', 'look': 'Builder: finding the cause', 'review': 'Checker: reading the pull request',
         'build': 'Builder: finding the cause', 'test': 'Running the tests', 'check': 'Checker: reading the change',
         'ship': 'Sending the change to GitHub'}
GROUPS = (('Needs you', ('you', 'failed')), ('Working now', ('working', 'github')), ('Queue', ('queued',)), ('Paused', ('paused',)))


def line(job):
    state = job['state']
    if state == 'you':
        return 'waits for the person: ' + job['question']['text']
    if state == 'failed':
        return 'stopped by a problem: ' + (job['events'][-1]['text'] if job['events'] else '')
    if state == 'github':
        done, total = job['pr']['checks']
        return f'GitHub checks pull request {job["pr"]["number"]} ({done} of {total} passed)'
    if state == 'queued':
        return 'waits for a free helper'
    if state == 'paused':
        return 'paused' if job['step'] not in ('ship', 'merge') else 'ready, and the person said Not yet'
    if state == 'done':
        return job['result']
    last = f' ({job["live"][-1]["text"]})' if job['live'] else ''
    return ('Builder: changing ' + job['changing'] if job['changing'] and job['step'] == 'build' else DOING[job['step']]) + last


def block(rows):
    return '```captain\n' + '\n'.join(rows) + '\n```'


def status_text(jobs, tabs):
    """Counts, one line for each helper and tab, and the rows to paste."""
    out, rows, live = [], [], [job for job in jobs if job['state'] != 'done']
    for name, states in GROUPS:
        found = [job for job in live if job['state'] in states]
        waits = [tab for tab in tabs if tab['waits']] if name == 'Needs you' else []
        if not found and not waits:
            continue
        out.append(f'{name}: {len(found) + len(waits)}')
        out += [f'  job {job["id"]} {captain.named(job)}: {line(job)}' for job in found]
        out += [f'  tab {tab["pane"]} {tab["name"]}: {tab["waits"]}' for tab in waits]
        if name in ('Needs you', 'Working now'):
            shown = found[:3 if len(live) > 8 else 9]
            rows += [f'# {name}' + (f' | {len(shown)} of {len(found)}' if len(shown) < len(found) else ''),
                     *(f'job {job["id"]}' for job in shown), *(f'tab {tab["pane"]}' for tab in waits[:3])]
    working = [tab for tab in tabs if tab['state'] == 'Working']
    out += [f'Other tabs that work: {len(working)}', *(f'  tab {tab["pane"]} {tab["name"]}' for tab in working)] if working else []
    ended = [job for job in jobs if job['state'] == 'done'][-5:]
    out += ['Finished last:', *(f'  job {job["id"]} {captain.named(job)}: {job["result"]}' for job in ended)] if ended else []
    if len(live) > 8:
        rows.append('all')
    elif working and rows:
        rows += ['' if '# Working now' in rows else '# Working now', *(f'tab {tab["pane"]}' for tab in working[:3])]
    if not rows:
        return '\n'.join(['No helper works and nothing waits.', *out])
    return '\n'.join([*out, '', 'Rows for your reply:', block([row for row in rows if row])])


def show_text(job, detail):
    out = [f'job {job["id"]} {captain.named(job)}', f'Now: {line(job)}', f'Workflow: {captain.FLOWS[job["flow"]]["name"]}, step {job["step"]}',
           'What happened:', *(f'  {row["who"]}: {row["text"]}' for row in job['events'][-12:])]
    if detail['log']:
        out += ['Last actions:', *(f'  {row["text"]}' for row in detail['log'][-12:])]
    if detail['files']:
        out += ['Changed files:', *(f'  {row["name"]} +{row["plus"]} -{row["minus"]}' for row in detail['files'][:30])]
    if job['report']:
        out += ['Report:', job['report']]
    return '\n'.join([*out, '', 'Row for your reply:', block([f'job {job["id"]}'])])


def _tabs(project, caller, entries, status, run):
    seen = {}
    rows = []
    for entry in entries:
        if (entry['id'] == caller['id'] or entry.get('agent') not in AGENTS or entry.get('role') or entry.get('helper')
                or _project_of(entry, run, seen) != project):
            continue
        info = status(entry)
        waits = needs.summary(info)
        rows.append({'pane': entry['id'], 'name': entry.get('pane_name') or entry.get('agent_name') or entry['id'],
                     'state': info.get('state'), 'waits': f'{waits["kind"]}: {waits["text"]}' if waits else ''})
    return rows


def act(body, caller, entries, *, status, last_reply, run):
    project = caller.get('captain')
    if not project:
        raise captain.CaptainError(NOT_CAPTAIN, 403)
    engine, action = captain.get_captain(), body.get('action')
    with engine.lock:
        engine._project(project)
    jobs = [job for job in engine.state()['jobs'] if job['project'] == project]

    def mine():
        found = next((job for job in jobs if job['id'] == body.get('job')), None)
        if found is None:
            raise captain.CaptainError('This project has no job with that number. Run status.', 404)
        return found
    if action == 'status':
        return status_text(jobs, _tabs(project, caller, entries, status, run))
    if action == 'show':
        job = mine()
        return show_text(job, engine.detail(job['id']))
    if action == 'start':
        ident = engine.begin(project, {key: body.get(key) for key in ('title', 'task', 'workflow', 'repo', 'ref', 'pull_request')})
        return f'Started job {ident}. Tether asks the person before anything goes to GitHub.\n\nRow for your reply:\n' + block([f'job {ident}'])
    if action == 'tell':
        engine.tell(mine()['id'], body.get('text'), 'Captain')
        return 'The helper reads it at its next step.'
    if action == 'ready':
        job = mine()
        if job['state'] == 'you':
            return 'Its card is above the message box already. Only the person can press it.'
        if job['state'] != 'paused' or job['step'] not in ('ship', 'merge'):
            raise captain.CaptainError('This job is not ready: ' + line(job), 409)
        engine.resume(job['id'])
        return 'Its card comes back above the message box. Only the person can press it.'
    if action == 'tab':
        entry = next((entry for entry in entries if entry['id'] == body.get('pane')), None)
        if entry is None or entry.get('agent') not in AGENTS or _project_of(entry, run, {}) != project:
            raise captain.CaptainError('That is not an agent tab of this project.', 404)
        return captain.clip(last_reply(entry), MAX_REPLY) or 'That tab has no reply yet.'
    raise captain.CaptainError('Unknown Captain command.')


def serve(handler, body, *, sessions, status, last_reply, run):
    credential = handler.headers.get('X-Tether-Hook', '')
    if (not auth.is_loopback(handler.client_address[0]) or not credential
            or not hmac.compare_digest(credential.encode(), auth.session_value().encode())):
        handler.respond(403, {'error': 'Local hook authentication required.'})
        return
    claimed = body.get('session')
    if not caller_pane.gate(handler, claimed, verify=caller_pane.verify):
        return
    with audit.acting(source='agent-cli', pane=claimed), undo_store.acting('user'), undo_store.step():
        entries = sessions()
        caller = next((entry for entry in entries if entry['id'] == claimed), None)
        if caller is None:
            raise captain.CaptainError('That session has ended.', 409)
        handler.respond(200, {'text': act(body, caller, entries, status=status, last_reply=last_reply, run=run)})

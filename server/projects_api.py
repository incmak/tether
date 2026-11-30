"""HTTP routes for session projects (/mobile/api/projects/...). server.py checks sign-in, Origin and the
X-Codex-Mobile header before it calls these. The store is projects.py."""
import json
import re
from pathlib import Path
import sys
import subprocess
from urllib.parse import parse_qs, urlsplit

import advisor_log
import backlog
import op_log
import projects
import reminders

PREFIX = '/mobile/api/projects/'
BODY_LIMIT = 262144
BACKLOG_BODY_LIMIT = 2 << 20  # the whole backlog text in one save (backlog.LIMIT)
# Who added an item from the browser: the chat where the text was selected (agent_backlog_cli.py source).
SOURCE = re.compile(r"(claude|codex)(?: · (?:tmux \$[0-9]+|pane %[0-9]+|chat [A-Za-z0-9_-]{1,80}))*")


def handles(path):
    return path.startswith(PREFIX)


def _result(work):
    try:
        return 200, work()
    except projects.ProjectError as exc:
        return exc.status, {'error': str(exc)}
    except (ValueError, UnicodeError) as exc:
        return 400, {'error': str(exc) or 'Invalid request.'}
    except OSError:
        return 500, {'error': 'Tether could not read or write the project folder.'}


def _answer(handler, work):
    handler.respond(*_result(work))


def get(handler, run=subprocess.run, home=None):
    parts = urlsplit(handler.path)
    query = {key: values[0] for key, values in parse_qs(parts.query).items()}
    name = parts.path[len(PREFIX):]

    def work():
        if name == 'project':  # the Project sheet: the session's project, made on first look
            pid, session_name = projects.session_project(query.get('session'), run)
            projects.set_name(pid, session_name)
            return dict(projects.state(pid, home), session_name=session_name)
        if name == 'marks':  # the sidebar mark and the "restart to apply" badge
            return projects.marks(run, home)
        if name == 'note':
            return projects.read_note(query.get('project'), query.get('name'))
        if name == 'advisor-log':  # the Project sheet: each advisor ask, newest first, cut for the list
            return {'entries': advisor_log.listing(projects.bundle(query.get('project'))), 'keep': advisor_log.KEEP}
        if name == 'advisor-entry':  # one ask in full
            found = advisor_log.find(projects.bundle(query.get('project')), query.get('id'))
            if found is None:
                raise projects.ProjectError(404, 'That advisor entry is gone. The log keeps the last 200 asks.')
            # cut: the fields over limit characters (none for real asks; older entries have no list).
            return dict(found, cut=found.get('cut', []), limit=advisor_log.FULL)
        if name == 'backlog':  # command: what an agent runs, for the prompt the UI sends with an item
            return dict(backlog.numbered(), command=f'{sys.executable} {Path(__file__).resolve().with_name("agent_backlog_cli.py")}')
        raise projects.ProjectError(404, 'Not found')
    _answer(handler, work)


def post(handler, home=None):
    name = handler.path.split('?', 1)[0][len(PREFIX):]

    def read_body():
        size = int(handler.headers.get('Content-Length', '0') or 0)
        if not 0 < size <= (BACKLOG_BODY_LIMIT if name == 'backlog' else BODY_LIMIT):
            raise projects.ProjectError(413, 'Invalid request.')
        body = json.loads(handler.rfile.read(size))
        if not isinstance(body, dict):
            raise ValueError('Invalid request.')
        return body

    status, body = _result(read_body)
    if status != 200:
        handler.respond(status, body)
        return

    def work(reserve=None):
        if name == 'backlog':  # one list for the app, with no project id or revision
            return backlog.save(body.get('text'), body.get('version'))
        if name == 'backlog-add':  # Friday, or a selection in a chat: one item to the inbox, with no version to race on
            source, details = body.get('source', ''), body.get('details', [])
            if not isinstance(source, str) or source and not SOURCE.fullmatch(source):
                raise ValueError('Invalid source.')
            if not isinstance(details, list) or len(details) > 20 or not all(isinstance(text, str) for text in details):
                raise ValueError('Invalid details.')
            def added(line):
                found = backlog.ID.search(line)
                return {'line': line, 'ref': f'B{found[1]}' if found else ''}

            # A queued title cannot pick an ID that belongs to an older item.
            before_write = (lambda line: reserve(added(line))) if reserve is not None else None
            return added(backlog.add(body.get('text'), source, details=details,
                                     literal=reserve is not None, before_write=before_write))
        if name == 'backlog-start':  # Friday sent an item to a chat: mark who works on it
            return {'line': backlog.start(body.get('item'), body.get('who'))}
        pid = body.get('project')
        projects.bundle(pid)  # checks the id
        revision = body.get('revision')
        if name == 'instructions':
            projects.set_instructions(pid, body.get('text'), revision)
        elif name == 'budget':
            projects.set_budget(pid, body.get('chars'), revision)
        elif name == 'pin':
            projects.pin(pid, body.get('path'), body.get('mode'), revision, home)
        elif name == 'unpin':
            projects.unpin(pid, body.get('name'), revision)
        elif name == 'note':
            projects.write_note(pid, body.get('name'), body.get('text'))
        elif name == 'note-delete':
            projects.delete_note(pid, body.get('name'))
        elif name == 'seen':
            projects.mark_seen(pid)
        else:
            raise projects.ProjectError(404, 'Not found')
        if isinstance(body.get('session_name'), str) and len(body['session_name']) <= 64:  # for archives
            projects.set_name(pid, body['session_name'])
        return projects.state(pid, home)
    if name == 'backlog-add':
        op_log.respond(handler, body, lambda _op, reserve: _result(lambda: work(reserve)),
                       lookup=reminders.op_receipt, has_id=backlog.has_id)
    else:
        _answer(handler, work)

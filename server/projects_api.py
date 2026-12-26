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
import personal_notes
import projects

PREFIX = '/mobile/api/projects/'
BODY_LIMIT = 262144
BACKLOG_BODY_LIMIT = 4 << 20  # the whole backlog text in one save (backlog.LIMIT)
NOTE_BODY_LIMIT = 12 * projects.NOTE_LIMIT + 4096  # JSON can use two six-byte escapes per Unicode character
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
        if name == 'personal-notes':  # manual notes, personal todos, and later action items
            return personal_notes.listing()
        raise projects.ProjectError(404, 'Not found')
    _answer(handler, work)


def post(handler, home=None):
    name = handler.path.split('?', 1)[0][len(PREFIX):]

    def read_body():
        size = int(handler.headers.get('Content-Length', '0') or 0)
        limit = {'backlog': BACKLOG_BODY_LIMIT, 'note': NOTE_BODY_LIMIT}.get(name, BODY_LIMIT)
        if not 0 < size <= limit:
            raise projects.ProjectError(413, 'Invalid request.')
        body = json.loads(handler.rfile.read(size))
        if not isinstance(body, dict):
            raise ValueError('Invalid request.')
        return body

    status, body = _result(read_body)
    if status != 200:
        handler.respond(status, body)
        return

    if name == 'backlog-add':
        def prepare():
            source, details = body.get('source', ''), body.get('details', [])
            if not isinstance(source, str) or source and not SOURCE.fullmatch(source):
                raise ValueError('Invalid source.')
            if not isinstance(details, list) or len(details) > 20 or not all(isinstance(text, str) for text in details):
                raise ValueError('Invalid details.')
            return body.get('text'), source, details

        def add():
            item, source, details = prepare()
            return backlog.add_reply(backlog.add(item, source, details=details))

        def write(op):
            if op is None:
                return _result(add)
            status, result = _result(lambda: backlog.add_queued(op, prepare))
            return result if status == 200 else (status, result)

        status, result = op_log.apply(handler, body, write)
        # Legacy receipts passed through the old add route, which allowed an empty reference.
        if status == 200 and not backlog.valid_add_reply(result):
            status, result = 500, {'error': backlog.MISSING_REF}
        handler.respond(status, result)
        return

    def work():
        if name == 'backlog':  # one list for the app, with no project id or revision
            return backlog.save(body.get('text'), body.get('version'), key=body.get('save'))
        if name == 'backlog-start':  # Friday sent an item to a chat: mark who works on it
            return {'line': backlog.start(body.get('item'), body.get('who'))}
        if name == 'backlog-claim':  # before a send, then after it (B1489)
            if 'claim' not in body:
                return backlog.claim_send(body.get('item'), body.get('who'), body.get('expect'))
            backlog.send_settled(body.get('item'), body.get('claim'), body.get('who'), body.get('previous', []))
            return {}
        if name == 'personal-notes':  # manual notes, personal todos, and later action items
            return personal_notes.apply(body)
        pid = body.get('project')
        projects.bundle(pid)  # checks the id
        if name in ('note', 'note-delete'):
            note_revision = body.get('note_revision')
            if not isinstance(note_revision, str) or not re.fullmatch(r'[0-9a-f]{64}', note_revision):
                raise projects.ProjectError(409, 'Reopen the note before saving or deleting it.')
            if name == 'note':
                return projects.write_note(pid, body.get('name'), body.get('text'), note_revision)
            return projects.delete_note(pid, body.get('name'), note_revision)
        revision = body.get('revision')
        session_name = body.get('session_name')  # for archives
        archive_name = session_name if isinstance(session_name, str) and len(session_name) <= 64 else None
        if name == 'instructions':
            projects.set_instructions(pid, body.get('text'), revision, archive_name=archive_name)
        elif name == 'budget':
            projects.set_budget(pid, body.get('chars'), revision, archive_name=archive_name)
        elif name == 'pin':
            projects.pin(pid, body.get('path'), body.get('mode'), revision, home, archive_name=archive_name)
        elif name == 'unpin':
            projects.unpin(pid, body.get('name'), revision, archive_name=archive_name)
        elif name == 'seen':
            projects.mark_seen(pid, archive_name=archive_name)
        else:
            raise projects.ProjectError(404, 'Not found')
        return projects.state(pid, home)
    _answer(handler, work)

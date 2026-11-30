"""HTTP routes for session projects (/mobile/api/projects/...). server.py checks sign-in, Origin and the
X-Codex-Mobile header before it calls these. The store is projects.py."""
import json
import re
from pathlib import Path
import sys
import subprocess
from urllib.parse import parse_qs, urlsplit

import advisor_log
import areas
import backlog
import groups
import prefs_sync
import projects

PREFIX = '/mobile/api/projects/'
BODY_LIMIT = 262144
BACKLOG_BODY_LIMIT = 1 << 20  # the whole backlog text in one save (backlog.LIMIT)
# Who added an item from the browser: the chat where the text was selected (agent_backlog_cli.py source).
SOURCE = re.compile(r"(claude|codex)(?: · (?:tmux \$[0-9]+|pane %[0-9]+|chat [A-Za-z0-9_-]{1,80}))*")
CONTEXT_WRITES = {'instructions', 'budget', 'pin', 'unpin', 'note', 'note-delete', 'seen'}


def handles(path):
    return path.startswith(PREFIX)


def _answer(handler, work):
    try:
        handler.respond(200, work())
    except projects.ProjectError as exc:
        result = {'error': str(exc)}
        if exc.code:
            result['code'] = exc.code
        handler.respond(exc.status, result)
    except groups.GroupError as exc:
        handler.respond(exc.status, {'error': str(exc)})
    except (ValueError, UnicodeError) as exc:
        handler.respond(400, {'error': str(exc) or 'Invalid request.'})
    except OSError:
        handler.respond(500, {'error': 'Tether could not read or write the project folder.'})
    except subprocess.SubprocessError:
        handler.respond(503, {'error': 'Tether could not check the live session. Try again.'})


def get(handler, run=subprocess.run, home=None):
    parts = urlsplit(handler.path)
    query = {key: values[0] for key, values in parse_qs(parts.query).items()}
    name = parts.path[len(PREFIX):]

    def work():
        if name == 'project':  # the Project sheet: give a new session an id before the first save
            session_id = query.get('session')
            with groups.LOCK():
                pid, session_name = projects.session_project(session_id, run)
                folder = projects.bundle(pid)
                new_bundle = not folder.exists() and not projects.was_archived(pid)
                projects.set_name(pid, session_name)
                return dict(projects.state(pid, home, session_id=session_id, run=run),
                            session_name=session_name, new_bundle=new_bundle)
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


def _check_target(body, pid, folder, run):
    """Caller holds the archive and preference locks for the check and write."""
    if 'area' in body:
        area = areas.resolve_id(body['area'], prefs_sync.load())
        if area and area['pid'] == pid and folder.is_dir():
            return
        message = areas.REMOVED
    else:
        if body.get('session') is not None:
            try:
                if 'stack' in body:
                    stack = next((item for item in groups.read(body['session'], run)
                                  if item['id'] == body['stack']), None)
                    if stack and stack['project'] == pid and folder.is_dir():
                        return
                else:
                    current, _ = projects.session_project(body['session'], run, create=False)
                    if current == pid and (folder.is_dir() or (body.get('new_bundle') is True
                            and not folder.exists() and not projects.was_archived(pid))):
                        return
            except (projects.ProjectError, groups.GroupError) as exc:
                if exc.status != 404:
                    raise
        message = 'This context is no longer available. Close and reopen the sheet.'
    raise projects.ProjectError(409, message, code='context_removed')


def post(handler, home=None, run=subprocess.run):
    name = handler.path.split('?', 1)[0][len(PREFIX):]

    def work():
        size = int(handler.headers.get('Content-Length', '0') or 0)
        if not 0 < size <= (BACKLOG_BODY_LIMIT if name == 'backlog' else BODY_LIMIT):
            raise projects.ProjectError(413, 'Invalid request.')
        body = json.loads(handler.rfile.read(size))
        if not isinstance(body, dict):
            raise ValueError('Invalid request.')
        if name == 'backlog':  # one list for the app, with no project id or revision
            return backlog.save(body.get('text'), body.get('version'))
        if name == 'backlog-add':  # Friday, or a selection in a chat: one item to the inbox, with no version to race on
            source, details = body.get('source', ''), body.get('details', [])
            if not isinstance(source, str) or source and not SOURCE.fullmatch(source):
                raise ValueError('Invalid source.')
            if not isinstance(details, list) or len(details) > 20 or not all(isinstance(text, str) for text in details):
                raise ValueError('Invalid details.')
            line = backlog.add(body.get('text'), source, details=details)
            found = backlog.ID.search(line)
            return {'line': line, 'ref': f'B{found[1]}' if found else ''}
        if name == 'backlog-start':  # Friday sent an item to a chat: mark who works on it
            return {'line': backlog.start(body.get('item'), body.get('who'))}
        if name not in CONTEXT_WRITES:
            raise projects.ProjectError(404, 'Not found')
        pid = body.get('project')
        folder = projects.bundle(pid)
        with groups.LOCK(), prefs_sync.LOCK:
            _check_target(body, pid, folder, run)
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
            if isinstance(body.get('session_name'), str) and len(body['session_name']) <= 64:  # for archives
                projects.set_name(pid, body['session_name'])
            return projects.state(pid, home)
    _answer(handler, work)

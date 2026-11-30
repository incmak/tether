"""Sidebar group routes. server.py checks sign-in, Origin and X-Codex-Mobile."""
from contextlib import nullcontext
import json
import subprocess

import areas
import groups
import projects

PREFIX = '/mobile/api/areas/'
ASSIGN = PREFIX + 'assign'
REMOVE = PREFIX + 'remove'
CONTEXT = PREFIX + 'context'
BODY_LIMIT = 16384


def handles(path):
    return path.startswith(PREFIX)


def post(handler, run=subprocess.run, home=None, *, lock=None):
    try:
        size = int(handler.headers.get('Content-Length', '0') or 0)
        if not 0 < size <= BODY_LIMIT:
            raise projects.ProjectError(413, 'Invalid request.')
        body = json.loads(handler.rfile.read(size))
        if not isinstance(body, dict):
            raise ValueError('Invalid request.')
        path = handler.path.split('?', 1)[0]
        if path in (ASSIGN, REMOVE):
            with lock if lock is not None else nullcontext():
                if path == ASSIGN:
                    areas.assign(body.get('session'), body.get('group'), body.get('name'), run)
                    result = {'ok': True}
                else:
                    result = areas.remove(body.get('group'), body.get('members'), run)
        elif path == CONTEXT:
            pid = areas.context(body.get('group'))
            result = projects.state(pid, home)
            result.update(group_name=result['name'])
        else:
            raise projects.ProjectError(404, 'Not found')
    except (groups.GroupError, projects.ProjectError) as exc:
        handler.respond(exc.status, {'error': str(exc)})
    except ValueError as exc:
        handler.respond(400, {'error': str(exc) or 'Invalid request.'})
    except (OSError, subprocess.SubprocessError):
        handler.respond(503, {'error': 'The sidebar group is currently unavailable.'})
    else:
        handler.respond(200, result)

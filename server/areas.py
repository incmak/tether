"""Context for sidebar groups. Membership is the tmux session option @area."""
import re
import secrets
import subprocess

import paths
import prefs_sync
import projects

SESSION = re.compile(r'\$[0-9]+')
GONE = 'That session is gone. Refresh the list and try again.'
RENAMED = 'The session name changed. Refresh the list and try again.'


def normalize(value):
    return value if isinstance(value, str) and prefs_sync.GROUP_ID.fullmatch(value) else ''


def _tmux(run, *args):
    return run([paths.TMUX, *args], capture_output=True, text=True, timeout=5)


def _session(session_id, run, field):
    if not isinstance(session_id, str) or not SESSION.fullmatch(session_id):
        raise projects.invalid('Choose a session.')
    shown = _tmux(run, 'display-message', '-p', '-t', session_id + ':', '#{session_id}\t' + field)
    found, separator, value = shown.stdout.removesuffix('\n').partition('\t')
    if shown.returncode or not separator or found != session_id:
        raise projects.ProjectError(404, GONE)
    return value


def read(session_id, run=subprocess.run):
    """Return the group id, explicit no group ('-'), or unset ('')."""
    try:
        return normalize(_session(session_id, run, '#{@area}'))
    except (projects.ProjectError, OSError, subprocess.SubprocessError):
        return ''


def find(group_id, groups):
    """Only a single matching group can own context."""
    if not isinstance(group_id, str) or group_id == '-' or not prefs_sync.GROUP_ID.fullmatch(group_id):
        return None
    matches = [item for item in groups if isinstance(item, dict) and item.get('id') == group_id]
    if len(matches) == 1:
        name = matches[0].get('name')
        if isinstance(name, str) and 1 <= len(name.strip()) <= 40:
            return matches[0]
    return None


def assign(session_id, group_id_or_empty, expected_name, run=subprocess.run):
    if not isinstance(expected_name, str) or not expected_name:
        raise projects.invalid('Choose a session by its current name.')
    with prefs_sync.LOCK:
        if _session(session_id, run, '#{session_name}') != expected_name:
            raise projects.ProjectError(409, RENAMED)
        if group_id_or_empty != '' and not find(group_id_or_empty, prefs_sync.load()['prefs'].get('groups', [])):
            raise projects.invalid('Choose a sidebar group.')
        set_ = _tmux(run, 'set-option', '-t', session_id, '@area', group_id_or_empty or '-')
        if set_.returncode:
            if _session(session_id, run, '#{session_name}') != expected_name:
                raise projects.ProjectError(409, RENAMED)
            raise projects.ProjectError(500, 'Could not assign the session to the group.')


def context(group_id):
    with prefs_sync.LOCK:
        stored = prefs_sync.load()
        group = find(group_id, stored['prefs'].get('groups', []))
        if group is None:
            raise projects.invalid('Choose a sidebar group.')
        pid = prefs_sync.group_project(group)
        if not pid:
            pid = group['project'] = secrets.token_hex(6)
            prefs_sync._write(stored)
        (projects.bundle(pid) / 'notes').mkdir(mode=0o700, parents=True, exist_ok=True)
        projects.set_name(pid, group['name'])
        return pid


def resolve_id(group_id, groups):
    group = find(group_id, groups)
    pid = prefs_sync.group_project(group) if group else ''
    return {'pid': pid, 'name': group['name'], 'id': group_id} if pid else None


def resolve(session_id, run=subprocess.run):
    """Resolve a live session's explicit membership without making a bundle."""
    try:
        return resolve_id(read(session_id, run), prefs_sync.load()['prefs'].get('groups', []))
    except Exception:  # a group lookup must not stop a launch
        return None

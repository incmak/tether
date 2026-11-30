"""Context for sidebar groups. Membership is the tmux session option @area."""
import re
import secrets
import subprocess

import groups as stacks
import paths
import prefs_sync
import projects

SESSION = re.compile(r'\$[0-9]+')
GONE = 'That session is gone. Refresh the list and try again.'
RENAMED = 'The session name changed. Refresh the list and try again.'
REMOVED = 'This group was removed. Close and reopen the sheet.'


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


def remove(group_id, members, run=subprocess.run):
    if not isinstance(members, list) or any(
        not isinstance(member, dict)
        or not isinstance(member.get('session'), str) or not SESSION.fullmatch(member['session'])
        or not isinstance(member.get('name'), str) or not member['name']
        for member in members
    ):
        raise projects.invalid('Choose sessions by their current names.')

    failed = []

    def clear(session_id, expected_name=None):
        try:
            if expected_name is not None and _session(session_id, run, '#{session_name}') != expected_name:
                raise projects.ProjectError(409, RENAMED)
            if _session(session_id, run, '#{@area}') == group_id:
                result = _tmux(run, 'set-option', '-t', session_id, '@area', '-')
                if result.returncode:
                    raise projects.ProjectError(500, 'Could not remove the session from the group.')
        except projects.ProjectError as exc:
            failed.append({'session': session_id, 'error': str(exc)})
        except (OSError, subprocess.SubprocessError):
            failed.append({'session': session_id, 'error': 'Could not remove the session from the group.'})

    with stacks.LOCK(), prefs_sync.LOCK:
        stored = prefs_sync.load()
        groups = stored['prefs'].get('groups', [])
        if not find(group_id, groups):
            raise projects.invalid('Choose a sidebar group.')
        for member in members:
            clear(member['session'], member['name'])
        if failed:
            return {'ok': False, 'failed': failed}

        shown = _tmux(run, 'list-sessions', '-F', '#{session_id}\t#{@area}')
        if shown.returncode:
            error = shown.stderr.strip()
            empty = (error == 'no sessions' or error.startswith('no server running on ')
                     or error.startswith('error connecting to ') and error.endswith('(No such file or directory)'))
            if not empty:
                raise projects.ProjectError(503, 'Could not list the live sessions.')
        for line in shown.stdout.split('\n'):
            session_id, _, area_id = line.partition('\t')
            if area_id == group_id and SESSION.fullmatch(session_id):
                clear(session_id)
        if failed:
            return {'ok': False, 'failed': failed}

        stored['prefs']['groups'] = [item for item in groups if not isinstance(item, dict) or item.get('id') != group_id]
        pid = stored['groupProjects'].pop(group_id, '')
        # Unlink first, then archive: a crash between the two leaves an unlinked bundle, never a link to an archived pid.
        prefs_sync._write(stored)
        if pid:
            folder = projects.bundle(pid)
            try:
                projects.archive(pid)
            except OSError:
                return {'ok': False, 'error': 'archive_failed', 'path': str(folder)}
        return {'ok': True, 'failed': []}


def context(group_id):
    with stacks.LOCK(), prefs_sync.LOCK:
        stored = prefs_sync.load()
        group = find(group_id, stored['prefs'].get('groups', []))
        if group is None:
            raise projects.invalid('Choose a sidebar group.')
        pid = prefs_sync.group_project(group_id, stored)
        if not pid:
            pid = stored['groupProjects'][group_id] = secrets.token_hex(6)
            prefs_sync._write(stored)
        folder = projects.bundle(pid)
        if not folder.is_dir() and projects.was_archived(pid):
            raise projects.ProjectError(409, REMOVED, code='context_removed')
        (folder / 'notes').mkdir(mode=0o700, parents=True, exist_ok=True)
        projects.set_name(pid, group['name'])
        return pid


def resolve_id(group_id, stored):
    group = find(group_id, stored['prefs'].get('groups', []))
    pid = prefs_sync.group_project(group_id, stored) if group else ''
    return {'pid': pid, 'name': group['name'], 'id': group_id} if pid else None


def resolve(session_id, run=subprocess.run):
    """Resolve a live session's explicit membership without making a bundle."""
    try:
        return resolve_id(read(session_id, run), prefs_sync.load())
    except Exception:  # a group lookup must not stop a launch
        return None

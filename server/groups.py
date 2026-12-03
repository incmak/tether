"""Groups: named sets of tabs (tmux panes) inside one tmux session, each with its own agent context.

The session option @groups holds the list, in order, empty groups included:
  [{"id": "g1a2b3c4d", "name": "Home dashboard", "project": "<12-hex projects.py id or empty>", "color": "blue"}]
The reserved string "unstacked" in this list marks the position of Unstacked. Without it, Unstacked is last in the tab row.
"color" is optional. The laptop derives a color from the id until the user picks one.
"auto" is true for a stack Tether made (auto_stacks.py). Tether removes such a stack when its last tab closes or moves
out, and dissolves it when only its main session ("root") is left: the root goes to Unstacked (drop_if_alone).
"by": "user" marks a stack the user made or renamed (groups_api.py): a rename clears "auto" and sets it. Tether
never renames or removes a user stack. A stack with neither key was made before makers were recorded (2026-11-15);
Tether leaves it alone too.
The pane option @group holds a group id. A pane with no @group, or with an id that is not in @groups, is in Unstacked.
The pane option @group_by is "user" when the user moves a tab by hand (groups_api.py) or opens it with Delegate or
Quick create. Auto stacks never move a user-placed tab.
A group's context is a projects.py bundle, made on first use. Removing a group archives the bundle; nothing is deleted.
This module is the store and its rules. groups_api.py is the HTTP part."""
import contextlib
import json
import re
import secrets
import subprocess
import threading
import time
import unicodedata

try:
    import fcntl
except ImportError:  # Windows: the server is the only writer there
    fcntl = None

import paths
import projects

GROUP = re.compile(r'g[0-9a-f]{8}')
UNSTACKED = 'unstacked'
SESSION = re.compile(r'\$[0-9]+')
PANE = re.compile(r'%[0-9]+')
NAME_LIMIT = 40
RESERVED = {'unstacked', 'main'}  # names for the tabs in no stack; Main is the old name
COLORS = frozenset(('grey', 'blue', 'red', 'yellow', 'green', 'pink', 'purple', 'cyan', 'orange'))
_THREADS = threading.RLock()
_depth = 0


@contextlib.contextmanager
def _locked():
    """Hold for each read-modify-write of @groups. The server, the agent launcher (project_launch.py), auto-resume and
    tmux merge are separate processes, so a thread lock is not enough: the outermost holder also takes a file lock."""
    global _depth
    with _THREADS:
        handle = None
        if _depth == 0 and fcntl is not None:
            try:
                paths.CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
                handle = open(paths.CACHE / 'groups.lock', 'a')
                fcntl.flock(handle, fcntl.LOCK_EX)
            except OSError:
                if handle:
                    handle.close()
                # Without the file lock another process could write @groups between a read and a write: refuse.
                raise GroupError(503, LOCK_FAILED) from None
        _depth += 1
        try:
            yield
        finally:
            _depth -= 1
            if handle:
                handle.close()  # closing releases the lock


LOCK = _locked
GONE_TAB = 'That tab has ended.'
LOCK_FAILED = 'Tether could not lock the stacks. Try again.'
GONE_GROUP = 'That stack no longer exists.'
GONE_SESSION = 'That session has ended.'


STARTS = '@group_starts'  # session option: helper starts in flight, {token: [group id, until]} (start_begin)
START_LIMIT = 600  # seconds: a start marker that its process never ended (a crash) stops counting then
HOLD = None  # server.py: auto_resume.restoring. While it returns True, saved tabs come back: no stack is dissolved.


class GroupError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _tmux(run, *args):
    return run([paths.TMUX, *args], capture_output=True, text=True, timeout=5)


def _check(result, message='Could not save the stack.'):
    if result.returncode:
        raise GroupError(500, result.stderr.strip() or message)


def clean_name(value):
    """A trimmed group name, or GroupError(400). Unstacked is checked by the callers that make or rename a group."""
    if not isinstance(value, str):
        raise GroupError(400, 'Enter a stack name.')
    name = value.strip()
    if not 1 <= len(name) <= NAME_LIMIT:
        raise GroupError(400, f'Use 1 to {NAME_LIMIT} characters for the stack name.')
    if any(unicodedata.category(char)[0] == 'C' for char in name):
        raise GroupError(400, 'The stack name cannot have control characters.')
    return name


def _color(value):
    return value if isinstance(value, str) and value in COLORS else None


def _valid(item):
    if not isinstance(item, dict) or not isinstance(item.get('id'), str) or not GROUP.fullmatch(item['id']):
        return None
    try:
        name = clean_name(item.get('name'))
    except GroupError:
        return None
    project = item.get('project')
    group = {'id': item['id'], 'name': name,
             'project': project if isinstance(project, str) and projects.ID.fullmatch(project) else ''}
    if color := _color(item.get('color')):
        group['color'] = color
    if item.get('auto') is True:
        group['auto'] = True  # Tether made it
        if isinstance(item.get('root'), str) and PANE.fullmatch(item['root']):
            group['root'] = item['root']  # the main session it holds (auto_stacks.py)
    elif item.get('by') == 'user':
        group['by'] = 'user'  # the user made or renamed it. Neither: made before makers were recorded (2026-11-15)
    return group


def _parse_layout(text):
    """Named stacks and the optional position of Unstacked, from the same stored value."""
    try:
        data = json.loads(text) if text else []
    except ValueError:
        return [], None
    found, seen, position = [], set(), None
    for item in data if isinstance(data, list) else []:
        if item == UNSTACKED and position is None:
            position = len(found)
        group = _valid(item)
        if group and group['id'] not in seen:
            seen.add(group['id'])
            found.append(group)
    return found, position


def parse(text):
    """Named stacks only. Bad JSON reads as []; bad entries and repeated ids are dropped."""
    return _parse_layout(text)[0]


def _session_layout(session_id, run):
    """(session name, named stacks, position of Unstacked) of a live session, or GroupError(404)."""
    if not isinstance(session_id, str) or not SESSION.fullmatch(session_id):
        raise GroupError(400, 'Choose a session.')
    shown = _tmux(run, 'display-message', '-p', '-t', session_id + ':', '#{session_id}\t#{session_name}\t#{@groups}')
    found, _, rest = shown.stdout.rstrip('\n').partition('\t')
    if shown.returncode or found != session_id or '\t' not in rest:
        raise GroupError(404, GONE_SESSION)
    name, _, raw = rest.rpartition('\t')
    return name, *_parse_layout(raw)


def _session(session_id, run):
    name, groups, _ = _session_layout(session_id, run)
    return name, groups


def read(session_id, run=subprocess.run):
    return _session(session_id, run)[1]


def session_name(session_id, run=subprocess.run):
    return _session(session_id, run)[0]


def _maker(group):
    if group.get('auto'):
        return dict({'auto': True}, **({'root': group['root']} if group.get('root') else {}))
    return {'by': 'user'} if group.get('by') == 'user' else {}


def write(session_id, groups, run=subprocess.run):
    """Save named stacks and keep Unstacked between the surviving stacks."""
    _, previous, position = _session_layout(session_id, run)
    if position is not None:
        before = {g['id'] for g in previous[:position]}
        position = next((i for i, group in enumerate(groups) if group['id'] not in before), len(groups))
    _write_layout(session_id, groups, position, run)


def _write_layout(session_id, groups, position, run):
    if groups or position is not None:
        stored = []
        for group in groups:
            item = dict({'id': group['id'], 'name': group['name'], 'project': group.get('project') or ''}, **_maker(group))
            if color := _color(group.get('color')):
                item['color'] = color
            stored.append(item)
        if position is not None:
            stored.insert(position, UNSTACKED)
        _check(_tmux(run, 'set-option', '-t', session_id, '@groups', json.dumps(stored)))
    else:
        _check(_tmux(run, 'set-option', '-u', '-t', session_id, '@groups'))


def all_groups(run=subprocess.run):
    """{session id: [groups]} for every session that has groups, from one tmux call."""
    return list_layouts(run)[0]


def list_layouts(run=subprocess.run):
    """The named stacks and explicit Unstacked positions across all sessions, from one tmux call."""
    shown = _tmux(run, 'list-sessions', '-F', '#{session_id}\t#{@groups}')
    if shown.returncode:
        return {}, {}
    out, positions = {}, {}
    for line in shown.stdout.splitlines():
        session_id, _, raw = line.partition('\t')
        found, position = _parse_layout(raw)
        if not SESSION.fullmatch(session_id):
            continue
        if found:
            out[session_id] = found
        if position is not None:
            positions[session_id] = position
    return out, positions


def _find(groups, group_id):
    if not isinstance(group_id, str) or not GROUP.fullmatch(group_id):
        raise GroupError(400, 'Choose a stack.')
    group = next((g for g in groups if g['id'] == group_id), None)
    if group is None:
        raise GroupError(404, GONE_GROUP)
    return group


def _free_name(groups, name, keep=None):
    if name.lower() in RESERVED:
        raise GroupError(400, 'Unstacked and Main are kept for the tabs in no stack. Choose another name.')
    if any(g['name'].lower() == name.lower() and g['id'] != keep for g in groups):
        raise GroupError(409, 'A stack with that name exists.')


def _new_id(taken):
    while True:
        group_id = 'g' + secrets.token_hex(4)
        if group_id not in taken:
            return group_id


def _pane(pane, run):
    """(session id, @group) of a live pane, or GroupError(404)."""
    if not isinstance(pane, str) or not PANE.fullmatch(pane):
        raise GroupError(400, 'Choose a tab.')
    shown = _tmux(run, 'display-message', '-p', '-t', pane, '#{pane_id}\t#{session_id}\t#{@group}')
    fields = shown.stdout.rstrip('\n').split('\t')
    if shown.returncode or len(fields) != 3 or fields[0] != pane:
        raise GroupError(404, GONE_TAB)
    return fields[1], fields[2]


def _label(pane, group_id, run, by_user=False):
    if group_id:
        _check(_tmux(run, 'set-option', '-p', '-t', pane, '@group', group_id), 'Could not move the tab. It may have closed.')
    else:
        _check(_tmux(run, 'set-option', '-p', '-u', '-t', pane, '@group'), 'Could not move the tab. It may have closed.')
    if by_user:
        _check(_tmux(run, 'set-option', '-p', '-t', pane, BY, 'user'), 'Could not move the tab. It may have closed.')


BY = '@group_by'


def placed_by_user(pane, run=subprocess.run):
    """True when the user moved this tab by hand (to a stack or to Unstacked). Auto stacks leave such a tab alone."""
    shown = _tmux(run, 'display-message', '-p', '-t', pane, '#{' + BY + '}')
    return shown.returncode == 0 and shown.stdout.strip() == 'user'


def _pane_in(session_id, pane, run):
    if _pane(pane, run)[0] != session_id:
        raise GroupError(404, 'That tab is in another session. Refresh the list and try again.')


def create(session_id, name, run=subprocess.run, pane=None, by_user=False, auto=False, root=None):
    """Add a group at the end of the list. With pane, move that tab into it. by_user: the user asked (groups_api.py).
    auto: Tether made it for helper tabs (removed when it empties)."""
    name = clean_name(name)
    with LOCK():
        groups = read(session_id, run)
        _free_name(groups, name)
        if pane is not None:
            _pane_in(session_id, pane, run)
        # The bundle id is made here, so an agent launcher only reads @groups (context()).
        group = {'id': _new_id({g['id'] for g in groups}), 'name': name, 'project': secrets.token_hex(6)}
        if auto:
            group['auto'] = True
            if root:
                group['root'] = root
        elif by_user:
            group['by'] = 'user'
        write(session_id, groups + [group], run)
        if pane is not None:
            _label(pane, group['id'], run, by_user)
    return group


def rename(session_id, group_id, name, run=subprocess.run, by_user=True):
    """by_user (the Stacks sheet): the stack becomes the user's, so Tether never renames or removes it after that."""
    name = clean_name(name)
    with LOCK():
        groups = read(session_id, run)
        group = _find(groups, group_id)
        if not by_user and not group.get('auto'):
            raise GroupError(409, 'The user named that stack. Tether keeps its name.')
        _free_name(groups, name, keep=group_id)
        group['name'] = name
        if by_user:
            group.pop('auto', None)
            group.pop('root', None)
            group['by'] = 'user'
        write(session_id, groups, run)
    if group['project']:
        projects.set_name(group['project'], name)  # the name an archive shows
    return group


def set_color(session_id, group_id, color, run=subprocess.run):
    if not _color(color):
        raise GroupError(400, 'Choose a stack color.')
    with LOCK():
        groups = read(session_id, run)
        group = _find(groups, group_id)
        if group.get('color') != color:
            group['color'] = color
            write(session_id, groups, run)
    return group


def move(session_id, pane, group_id, run=subprocess.run, by_user=False, dissolve=True):
    """Put a tab in a group of its session. None or '' puts it in Unstacked. A Tether-made group that the tab leaves
    empty, or with only its root, goes away (drop_if_alone). dissolve=False: only an empty one goes (a batch of moves,
    auto_stacks_cleanup.py, whose later moves may still need the stack)."""
    with LOCK():
        groups = read(session_id, run)
        if group_id:
            _find(groups, group_id)
        found, old = _pane(pane, run)
        if found != session_id:
            raise GroupError(404, 'That tab is in another session. Refresh the list and try again.')
        _label(pane, group_id or '', run, by_user)
        if old and old != (group_id or ''):
            (drop_if_alone if dissolve else drop_if_empty)(session_id, old, run)


def _labels(session_id, run):
    shown = _tmux(run, 'list-panes', '-s', '-t', session_id + ':', '-F', '#{pane_id}\t#{@group}')
    _check(shown, GONE_SESSION)
    return {pane: label for pane, _, label in (line.partition('\t') for line in shown.stdout.splitlines())}


def _labelled(session_id, group_id, run):
    return [pane for pane, label in _labels(session_id, run).items() if label == group_id]


def stack_members(session_id, group_id, entries, run):
    """Effective stack membership for close and remove. A child follows its task."""
    import helper_tabs
    import task_tree

    labels = _labels(session_id, run)
    options = helper_tabs.read_panes(run)
    live = {entry['id']: entry for entry in entries if entry['id'] in labels}
    fields = task_tree.placements(options, live)
    members = {}
    for pane in labels:
        field = fields.get(pane, {})
        if labels.get(field.get('task', pane)) == group_id:
            members[pane] = field.get('task_depth', 0)
    pending = task_tree.pending_roots(options, live, fields)
    if any(labels.get(root) == group_id for root in pending) or starting(session_id, group_id, run):
        raise GroupError(409, 'A tab is still starting in this stack. Wait for it to appear and try again.')
    return members


def panes_in(session_id, group_id, run=subprocess.run):
    """The panes labelled with group_id in the session."""
    return _labelled(session_id, group_id, run)


def _archive(group):
    if group['project']:
        projects.archive(group['project'])


def ungroup(session_id, group_id, run=subprocess.run, by_user=False):
    """Move the group's tabs to Unstacked and drop the group. No agent stops. Its context bundle goes to the archive."""
    with LOCK():
        groups = read(session_id, run)
        group = _find(groups, group_id)
        for pane in _labelled(session_id, group_id, run):
            _label(pane, '', run, by_user)
        write(session_id, [g for g in groups if g['id'] != group_id], run)
    _archive(group)


def _starts(session_id, run):
    """{token: [group id, until]} of the helper starts in flight in the session, without expired ones. None when tmux
    fails or the value is not a marker list: unknown, so nothing may count as free (starting)."""
    shown = _tmux(run, 'show-options', '-qv', '-t', session_id, STARTS)
    if shown.returncode:
        return None
    try:
        data = json.loads(shown.stdout) if shown.stdout.strip() else {}
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    now = time.time()
    return {token: value for token, value in data.items() if isinstance(value, list) and len(value) == 2
            and isinstance(value[0], str) and isinstance(value[1], (int, float)) and value[1] > now}


def _save_starts(session_id, starts, run):
    if starts:
        _check(_tmux(run, 'set-option', '-t', session_id, STARTS, json.dumps(starts)))
    else:
        _tmux(run, 'set-option', '-u', '-t', session_id, STARTS)


def start_begin(session_id, group_id, run=subprocess.run):
    """agent_tabs._start_group, under LOCK: a helper start for group_id is in flight until start_end. The new tab gets
    its @group only after the launch, so meanwhile the stack may look empty or root-only: it must stay. A tmux option,
    not memory, so every process that drops stacks sees it. Returns the token for start_end."""
    with LOCK():
        starts = _starts(session_id, run)
        if starts is None:
            raise GroupError(500, 'Could not read the stack start markers.')
        token = _new_id(set(starts))
        starts[token] = [group_id, time.time() + START_LIMIT]
        _save_starts(session_id, starts, run)
    return token


def start_end(session_id, token, run=subprocess.run):
    with LOCK():
        starts = _starts(session_id, run)
        if starts is not None and starts.pop(token, None) is not None:
            _save_starts(session_id, starts, run)


def starting(session_id, group_id, run=subprocess.run):
    """True while a helper start for group_id is in flight, or when that is unknown (tmux failed, a bad marker value)."""
    starts = _starts(session_id, run)
    return starts is None or any(value[0] == group_id for value in starts.values())


def drop_if_empty(session_id, group_id, run=subprocess.run):
    """Remove a Tether-made group that has no tabs. True when it went. A user group, one with tabs, or one that a
    helper start is about to fill stays."""
    with LOCK():
        groups = read(session_id, run)
        group = next((g for g in groups if g['id'] == group_id), None)
        if group is None or not group.get('auto') or _labelled(session_id, group_id, run) \
                or starting(session_id, group_id, run):
            return False
        write(session_id, [g for g in groups if g['id'] != group_id], run)
    _archive(group)
    return True


def _alone(session_id, group, run):
    """The root pane when it is the only tab of a Tether-made group and Tether may move it, else None."""
    root = group.get('root')
    if not group.get('auto') or not root:
        return None
    if _labelled(session_id, group['id'], run) != [root] or placed_by_user(root, run):
        return None
    return root


def drop_if_alone(session_id, group_id, run=subprocess.run):
    """drop_if_empty, and dissolve a Tether-made group whose only tab is its main session (its "root"): the root goes to
    Unstacked and the group goes, as with no helpers (auto_stacks.py rule 2). It stays while a helper start for it is in
    flight, while auto-resume brings tabs back (HOLD: their stacks are back before their tabs, so even an empty one
    stays), or when the user placed the root by hand. True when it went."""
    with LOCK():
        groups = read(session_id, run)
        group = next((g for g in groups if g['id'] == group_id), None)
        if group is None or not group.get('auto') or (HOLD is not None and HOLD()) or starting(session_id, group_id, run):
            return False
        panes = _labelled(session_id, group_id, run)
        if panes:
            root = _alone(session_id, group, run)
            if root is None:
                return False
            _label(root, '', run)
        write(session_id, [g for g in groups if g['id'] != group_id], run)
    _archive(group)
    return True


def drop_lone_auto(run=subprocess.run):
    """drop_if_alone for every Tether-made group in all sessions (a tab closed). Returns [(session id, name)]."""
    dropped = []
    with LOCK():
        for session_id, found in all_groups(run).items():
            for group in found:
                try:
                    if group.get('auto') and drop_if_alone(session_id, group['id'], run):
                        dropped.append((session_id, group['name']))
                except GroupError:
                    break  # the session ended
    return dropped


@contextlib.contextmanager
def closing(pane, run=subprocess.run):
    """Around the close of a tab: afterwards, its Tether-made group goes when it is empty or holds only its root."""
    try:
        session_id, label = _pane(pane, run)
    except GroupError:
        session_id, label = None, ''
    yield
    if label:
        try:
            drop_if_alone(session_id, label, run)
        except (GroupError, OSError, subprocess.SubprocessError):
            pass  # the 30 s sweep (auto_stacks.watch) tries again


def remove(session_id, group_id, run=subprocess.run, *, entries=None, after_close=False):
    """Drop an empty group. after_close requires a complete preflight under LOCK before any kills."""
    with LOCK():
        try:
            _, groups, position = _session_layout(session_id, run)
            group = _find(groups, group_id)
        except GroupError as exc:
            if after_close and exc.status == 404:  # the last pane or the auto stack may be gone
                return None
            raise
        if not after_close:
            members = (_labelled(session_id, group_id, run) if entries is None
                       else stack_members(session_id, group_id, entries, run))
            if members:
                raise GroupError(409, 'The stack still has tabs. Move or close them first.')
        index = groups.index(group)
        groups.pop(index)
        _write_layout(session_id, groups, None if position is None else position - (index < position), run)
    _archive(group)
    return _remember_position(group, index, position), index


def _remember_position(group, index, position):
    """Keep a stack's side of Unstacked in its Undo record, separate from the live stack fields."""
    return dict(group, before_unstacked=position is None or index < position)


def reorder(session_id, ids, run=subprocess.run, *, include_position=False):
    """Put the stacks in the order of ids (the user dragged a stack). Ids of stacks that went meanwhile are skipped;
    stacks missing from ids (made meanwhile) keep their place after the listed ones. Returns the stacks in the new order."""
    if (not isinstance(ids, list) or not ids or ids.count(UNSTACKED) > 1
            or len(ids) - ids.count(UNSTACKED) > 50
            or not all(isinstance(i, str) and (i == UNSTACKED or GROUP.fullmatch(i)) for i in ids)):
        raise GroupError(400, 'Send the stack ids in their new order.')
    with LOCK():
        _, groups, previous = _session_layout(session_id, run)
        by_id = {g['id']: g for g in groups}
        listed = [by_id[i] for i in dict.fromkeys(ids) if i in by_id]
        if not listed:
            raise GroupError(404, 'Those stacks are gone. Refresh and try again.')
        order = listed + [g for g in groups if g not in listed]
        position = previous
        if UNSTACKED in ids:
            position = len(set(ids[:ids.index(UNSTACKED)]) & by_id.keys())
        if position == len(order) and previous is None:
            position = None
        if order != groups or position != previous:
            _write_layout(session_id, order, position, run)
    return (order, position if position is not None else len(order)) if include_position else order


def find_or_create(session_id, name, run=subprocess.run, auto=True):
    """The group with that name (any case), made (auto: as a Tether stack) when missing. Unstacked gives None."""
    name = clean_name(name)
    if name.lower() in RESERVED:
        return None
    with LOCK():
        found = next((g for g in read(session_id, run) if g['name'].lower() == name.lower()), None)
        return found or create(session_id, name, run, auto=auto)


def arrange(session_id, plan, run=subprocess.run, unstack=(), thread_of=lambda pane: None):
    """Apply suggested stacks: plan is [{"name": ..., "panes": [pane ids]}]. A stack with that name (any case) is reused,
    else made (as the user's). Each listed tab moves there as if the user moved it, and a helper tab goes with its owner.
    The tabs in unstack go to no stack (Unstacked). Other tabs stay where they are. A stack that the apply leaves empty
    is removed, unless a helper start is about to fill it. thread_of(pane): the conversation the tab holds now, or None.
    Returns the stacks that got tabs, in plan order."""
    import helper_tabs  # helper_tabs imports terminal_input, which imports groups

    if (not isinstance(plan, list) or len(plan) > 20 or not isinstance(unstack, (list, tuple)) or len(unstack) > 200
            or not plan and not unstack):
        raise GroupError(400, 'Send 1 to 20 stacks.')
    if not all(isinstance(pane, str) and PANE.fullmatch(pane) for pane in unstack):
        raise GroupError(400, 'Choose a tab.')
    wanted, seen = [], set()
    for item in plan:
        if not isinstance(item, dict) or not isinstance(item.get('panes'), list) or not 1 <= len(item['panes']) <= 200:
            raise GroupError(400, 'Each stack needs a name and its tabs.')
        name = clean_name(item.get('name'))
        if name.lower() in RESERVED:
            raise GroupError(400, 'Unstacked and Main are kept for the tabs in no stack. Choose another name.')
        panes = []
        for pane in item['panes']:
            if not isinstance(pane, str) or not PANE.fullmatch(pane):
                raise GroupError(400, 'Choose a tab.')
            if pane not in seen:
                seen.add(pane)
                panes.append(pane)
        wanted.append((name, panes))
    with LOCK():
        groups = read(session_id, run)
        live = _tmux(run, 'list-panes', '-s', '-t', session_id + ':', '-F', '#{pane_id}\t#{@group}\t#{@tether_helper}')
        _check(live, GONE_SESSION)
        old, owner = {}, {}
        for line in live.stdout.splitlines():
            pane, label, record = (line.split('\t', 2) + ['', ''])[:3]
            old[pane] = label
            found = helper_tabs._record(record) if record else None
            if found is None:
                continue
            link, linked_thread = helper_tabs.placement_owner(found)
            if link is not None and link != pane:
                known = thread_of(link)
                # The owner now holds another conversation: the link is broken, and this tab is its own root
                # (the same rule as auto_stacks.root_of).
                if not (linked_thread and known and known != linked_thread):
                    owner[pane] = link
        target = {}  # pane -> stack name ('' = Unstacked), from the plan; a tab that closed meanwhile is skipped
        for pane in unstack:
            if pane in old and pane not in seen:
                target[pane] = ''
        for name, panes in wanted:
            for pane in panes:
                if pane in old:
                    target[pane] = name

        def worker(pane):
            # A helper tab (reviewer, advisor, worker) follows its owner, at any depth, while the owner is in this session.
            seen = {pane}
            while owner.get(pane) in old and owner[pane] not in seen:
                pane = owner[pane]
                seen.add(pane)
            return pane
        for pane in old:
            root = worker(pane)
            if root != pane:
                if root in target:
                    target[pane] = target[root]
                else:
                    target.pop(pane, None)  # its owner stays where it is, so it stays too
        made, place = [], {}
        for name, _ in wanted:
            panes = [pane for pane in old if target.get(pane) == name]
            if not panes:
                continue
            group = next((g for g in groups if g['name'].lower() == name.lower()), None)
            if group is None:
                group = {'id': _new_id({g['id'] for g in groups}), 'name': name, 'project': secrets.token_hex(6), 'by': 'user'}
                groups.append(group)
                write(session_id, groups, run)
            for pane in panes:
                _label(pane, group['id'], run, by_user=True)
                place[pane] = group['id']
            made.append(group)
        for pane in old:
            if target.get(pane) == '':
                _label(pane, '', run, by_user=True)
                place[pane] = ''
        # A stack that this apply left with no tabs goes away; its context bundle goes to the archive.
        after = {pane: place[pane] if pane in place else label for pane, label in old.items()}
        emptied = {label for label in old.values() if label} - set(after.values())
        # A stack that a helper start is about to fill stays (the start marker, start_begin).
        gone = [g for g in groups if g['id'] in emptied and not starting(session_id, g['id'], run)]
        if gone:
            dropped = {g['id'] for g in gone}
            write(session_id, [g for g in groups if g['id'] not in dropped], run)
    for group in gone:
        _archive(group)
    return made


def free_name(groups, name):
    """name, or "name 2", "name 3"... : the first one that no group has (any case) and that is not reserved."""
    name, base, number = clean_name(name), clean_name(name), 2
    taken = {g['name'].lower() for g in groups} | RESERVED
    while name.lower() in taken:
        suffix = f' {number}'
        name = base[:NAME_LIMIT - len(suffix)].rstrip() + suffix
        number += 1
    return name


def create_unique(session_id, name, run=subprocess.run, root=None):
    """Auto stacks: a new Tether-made group under a free form of name ("Name 2" when "Name" is taken). root: the main
    session it is for."""
    with LOCK():
        return create(session_id, free_name(read(session_id, run), name), run, auto=True, root=root)


def of_root(session_id, root, run=subprocess.run):
    """The Tether-made group that holds root's family, or None."""
    return next((g for g in read(session_id, run) if g.get('auto') and g.get('root') == root), None)


def auto_move(session_id, pane, group_id, run=subprocess.run):
    """Auto stacks: put a tab in a group, unless the user placed it by hand. True when it moved."""
    with LOCK():
        if placed_by_user(pane, run):
            return False
        move(session_id, pane, group_id, run)
    return True


def pane_session(pane, run=subprocess.run):
    """The session id of a live pane, or GroupError(404)."""
    return _pane(pane, run)[0]


def check_group(session_id, group_id, run=subprocess.run):
    """GroupError unless group_id ('' = Unstacked) is a stack of the session."""
    if group_id:
        _find(read(session_id, run), group_id)


def group_of_pane(pane, run=subprocess.run):
    """(session id, group dict or None) of a live pane."""
    session_id, label = _pane(pane, run)
    if not label:
        return session_id, None
    return session_id, next((g for g in read(session_id, run) if g['id'] == label), None)


def find_in_session_of(pane, group_id, run=subprocess.run):
    """The group with that id in the live pane's session, or GroupError (400 bad id, 404 gone)."""
    session_id = _pane(pane, run)[0]
    return _find(read(session_id, run), group_id)


def context(session_id, group_id, run=subprocess.run):
    """The group's context bundle id, with its folder made. create() sets the id; a group saved without one (an old
    @groups value) gets one here, under the cross-process lock."""
    with LOCK():
        groups = read(session_id, run)
        group = _find(groups, group_id)
        if not group['project']:
            group['project'] = secrets.token_hex(6)
            write(session_id, groups, run)
    pid = group['project']
    (projects.bundle(pid) / 'notes').mkdir(mode=0o700, parents=True, exist_ok=True)
    projects.set_name(pid, group['name'])
    return pid


def merged(target, source):
    """Target groups, then source groups. A source name that a target group has (any case) gets a number:
    "Name 2", "Name 3", the first free one. A source id that the target has gets a new id.
    Returns (groups, {old source id: new id})."""
    out = [dict(g) for g in target]
    names = {g['name'].lower() for g in out}
    ids = {g['id'] for g in out}
    remap = {}
    for group in source:
        name, number = group['name'], 2
        while name.lower() in names:
            suffix = f' {number}'
            name = group['name'][:NAME_LIMIT - len(suffix)].rstrip() + suffix
            number += 1
        group_id = group['id'] if group['id'] not in ids else _new_id(ids | {g['id'] for g in source})
        remap[group['id']] = group_id
        names.add(name.lower())
        ids.add(group_id)
        out.append(dict(group, id=group_id, name=name))
    return out, remap


def merge_into(source, target, run=subprocess.run):
    """tmux_merge.merge_session, before the windows move: the target gets the source groups (merged), and source panes
    get the ids their groups have in the target. A source label with no source group is cleared, so no pane points
    to a group it was never in."""
    with LOCK():
        theirs, ours = read(target, run), read(source, run)
        labels = _tmux(run, 'list-panes', '-s', '-t', source + ':', '-F', '#{pane_id}\t#{@group}')
        _check(labels, GONE_SESSION)
        combined, remap = merged(theirs, ours)
        if ours:
            write(target, combined, run)
        for pane, _, label in (line.partition('\t') for line in labels.stdout.splitlines()):
            if label and remap.get(label) != label:
                _label(pane, remap.get(label, ''), run)


def restore(session_id, text, run=subprocess.run):
    """Add missing stacks on their saved side of Unstacked. Keep the order of stacks already in the session."""
    saved, position = _parse_layout(text)
    if not saved and position is None:
        return
    with LOCK():
        _, groups, current = _session_layout(session_id, run)
        ids, names = {g['id'] for g in groups}, {g['name'].lower() for g in groups}
        added = [g for g in saved if g['id'] not in ids and g['name'].lower() not in names]
        if position is None and current is None:
            if added:
                _write_layout(session_id, groups + added, None, run)
        elif added or (not groups and current is None):
            split = current if current is not None else len(groups)
            before = {g['id'] for g in saved[:position]}
            left = [g for g in added if g['id'] in before]
            right = [g for g in added if g['id'] not in before]
            _write_layout(session_id, [*groups[:split], *left, *groups[split:], *right], split + len(left), run)

"""Local agent commands share the browser's guarded tab launcher."""
import contextlib
from functools import partial
import hmac
import os
import re
import time
import subprocess

import agents
import antigravity_accounts
import antigravity_provider
import audit
import auth
import auto_resume
import auto_stacks
import backlog_release
import caller_pane
import codex_provider
import crashed_tabs
import delegate
import groups
import helper_tabs
import optimizations
import paths
import procinfo
import review_links
import roles
import self_close
import spend_guard
import tab_tidy
import task_tree
import task_tree_api
import undo
import undo_store
import worktrees
from terminal_input import UUID, clear_usage_limit_menu, live_status

PATH = '/mobile/api/agent-tab'
# ECMAScript whitespace used by trim() and \s in the tab linker.
_LINK_SPACE = ('\t\n\v\f\r \xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a'
               '\u2028\u2029\u202f\u205f\u3000\ufeff')
_TAB_SUFFIX = re.compile(f'[{_LINK_SPACE}]+tab$', re.IGNORECASE | re.ASCII)


def _link_length(text):
    return len(text.encode('utf-16-le', errors='surrogatepass')) // 2


def _link_names(entry):
    return [(entry.get(key) or '').strip(_LINK_SPACE) for key in ('pane_name', 'agent_name')]


def _tabs_named(text, entries):
    wanted = text.lower()
    return [entry for entry in entries if any(name.lower() == wanted for name in _link_names(entry))]


def _link_matches(text, entries):
    if helper_tabs.PANE.fullmatch(text):
        return [entry for entry in entries if entry['id'] == text]
    return _tabs_named(text, entries)


def link_target(text, entries, current):
    """Resolve reply text like tabTarget in ui/src/tabLinks.ts."""
    exact = text.strip(_LINK_SPACE)
    if not exact or _link_length(exact) > 80:
        return None
    others = [entry for entry in entries if current is None or entry['id'] != current['id']]
    found = _link_matches(exact, others)
    if not found:
        stripped = _TAB_SUFFIX.sub('', exact)
        if stripped and stripped != exact:
            found = _link_matches(stripped, others)
    if len(found) == 1:
        return found[0]
    here = [entry for entry in found if current is not None and entry.get('tmux_session') == current.get('tmux_session')]
    return here[0] if len(here) == 1 else None


# Inline code that reads as a file opens the file, not a tab (mediaPath in ui/src/MediaLink.tsx). This check is wider
# than mediaPath on purpose: a name it refuses is described in words, and a name it passes never opens a file.
_FILE_NAMES = {'Makefile', 'Dockerfile', 'README', 'LICENSE', 'Procfile', 'Gemfile', 'Justfile', 'CODEOWNERS'}
_FILE_SUFFIX = re.compile(r'\.[A-Za-z0-9]{0,9}[A-Za-z][A-Za-z0-9]{0,9}$')


def _code_trouble(name):
    """Why `name` in backticks would not reach the tab linker, or ''."""
    if '`' in name:
        return 'the name has a backtick, so it cannot sit in backticks'
    if '/' in name or (not any(char.isspace() for char in name)
                       and (name in _FILE_NAMES or _FILE_SUFFIX.search(name))):
        return f'"{name}" in backticks may open as a file, not a tab'
    if helper_tabs.PANE.fullmatch(name):
        return f'the name "{name}" reads as a pane ID, which links to that pane'
    return ''


def _tab_name(pane, caller, entries):
    if not isinstance(pane, str) or not helper_tabs.PANE.fullmatch(pane):
        raise ValueError('Choose a pane ID such as %12.')
    target = next((entry for entry in entries if entry['id'] == pane), None)
    if target is None:
        raise ValueError(f'No tab {pane} in Tether.')
    if pane == caller['id']:
        return {'pane': pane, 'name': None,
                'reason': 'this is your own tab; Tether does not link a tab in its own chat'}

    names = [name for name in _link_names(target) if name]
    for name in names:
        if not _code_trouble(name) and link_target(name, entries, caller) is target:
            return {'pane': pane, 'name': name}

    if not names:
        reason = 'the tab has no name'
    elif trouble := next(filter(None, map(_code_trouble, names)), ''):
        reason = trouble
    elif (length := next((length for length in map(_link_length, names) if length > 80), None)) is not None:
        reason = f'the name is {length} characters, over 80'
    else:
        others = [entry for entry in entries if entry['id'] != caller['id']]
        count = len(_tabs_named(names[0], others))
        reason = f'{count} tabs share the name "{names[0]}"'
    return {'pane': pane, 'name': None, 'reason': reason}


def review_pair(body):
    worker, reviewer = body.get('worker'), body.get('reviewer')
    if (not isinstance(worker, str) or not re.fullmatch(r'%[0-9]+', worker)
            or ('reviewer' in body and (not isinstance(reviewer, str)
                                      or not re.fullmatch(r'%[0-9]+', reviewer)))):
        raise ValueError('Select a tab to stop reviewing.')
    return worker, reviewer


def link_pair(body, entries, last_reply, *, reset=False):
    worker, reviewer = body.get('worker'), body.get('reviewer')
    for pane in (worker, reviewer):
        if not isinstance(pane, str) or not re.fullmatch(r'%[0-9]+', pane):
            raise ValueError('Select worker and reviewer tabs.')
    by_pane = {entry['id']: entry for entry in entries}
    if worker not in by_pane or reviewer not in by_pane:
        raise ValueError('That session has ended. Select another tab.')
    if worker == reviewer:
        raise ValueError('Choose different worker and reviewer tabs.')
    source, target = by_pane[worker], by_pane[reviewer]
    if any(entry.get('agent') not in ('claude', 'codex', 'antigravity') for entry in (source, target)):
        raise ValueError('Review needs Claude, Codex or Antigravity tabs.')
    if any(entry.get('agent') == 'antigravity' and entry.get('agy_credential') == antigravity_provider.VERTEX
           for entry in (source, target)):
        raise ValueError('Vertex AI test tabs cannot join review links.')
    links = review_links.reviewed_by()
    if reviewer in links.get(worker, []):
        if reviewer in review_links.held().get(worker, []):
            raise ValueError('That review link is on hold. The worker or reviewer tab can resume it, or you can stop it.')
        raise ValueError('That review link already exists.')
    pending, visited = [reviewer], set()
    while pending:
        pane = pending.pop()
        if pane == worker:
            raise ValueError('Those tabs cannot review each other.')
        if pane not in visited:
            visited.add(pane)
            pending.extend(links.get(pane, []))
    thread = target.get('thread')
    review_links.add(worker=worker, reviewer=reviewer,
                     reviewer_thread=thread if isinstance(thread, str) and UUID.fullmatch(thread) else None,
                     name=delegate.source_title(source), agent=source['agent'],
                     worker_thread=helper_tabs._thread(source), reset=reset,
                     seen_working=bool(last_reply(source).strip()) and live_status(source)['state'] != 'Working')
    return {'linked': True}


def self_close_fresh_status(entry):
    """Skip the status cache for the last check before a self close."""
    return auto_resume.overlay(entry, live_status(entry))


def close_tab(body, *, sessions, fresh, run, status, send_lock, **tidy):
    """Schedule a self-close or prove that another tab can close now."""
    if tab_tidy.handles(body):
        return tab_tidy.act(body, via='owner', lock=send_lock, fresh=fresh, run=run, status=status, **tidy)
    caller = next((entry for entry in fresh() if entry['id'] == body.get('session')), None)
    if caller is None:
        raise ValueError(tab_tidy.ENDED)
    return self_close.schedule(caller, run, status, sessions=sessions, lock=send_lock,
                               fresh=self_close_fresh_status)


def _start_home(body, caller, entries):
    """Resolve the placement owner. None means the new tab is a main tab."""
    if 'owner' not in body:
        return caller
    value = body['owner']
    if value == 'self':
        if delegate.normalize_review(body.get('review', False)) == 'new' or body.get('role'):
            raise ValueError('A reviewer or advisor needs an owner tab.')
        return None
    if not isinstance(value, str) or not helper_tabs.PANE.fullmatch(value):
        raise ValueError('Choose self or a pane ID like %12 for the owner.')
    if value == caller['id']:
        return caller
    home = next((entry for entry in entries if entry['id'] == value), None)
    session = caller.get('tmux_session')
    if (home is None or home.get('agent') not in ('claude', 'codex', 'antigravity')
            or not session or home.get('tmux_session') != session):
        raise ValueError('Choose an owner tab in this tmux session.')
    return home


@contextlib.contextmanager
def _start_group(body, caller, run, entries=(), *, branch=None):
    """Yield the group ID, tab name and helper record for a new tab."""
    home = _start_home(body, caller, entries)
    token = session_id = None
    with groups.LOCK():
        session_id, group_id, stack_goal = _pick_group(body, caller, home, run)
        if group_id:  # until the new tab has its @group, the stack must not look empty or root-only (groups.py)
            token = groups.start_begin(session_id, group_id, run)
    try:
        name = auto_stacks.helper_tab_name(role=body.get('role'), review=delegate.normalize_review(body.get('review', False)) == 'new',
                                           name=body.get('name'), branch=branch, stack=body.get('group'),
                                           message=body.get('message') or '', caller=caller, stack_goal=stack_goal)
        role = 'reviewer' if delegate.normalize_review(body.get('review', False)) == 'new' else body.get('role')
        owner = _owner(caller, home, entries, run, name=name, message=body.get('message'), role=role)
        yield group_id, name, owner
    finally:
        _end_start(session_id, token, run)


def _end_start(session_id, token, run):
    try:
        if token is not None:
            groups.start_end(session_id, token, run)
    except (groups.GroupError, OSError, subprocess.SubprocessError):
        pass  # the marker expires (groups.START_LIMIT)


def _owner(caller, home, entries, run, *, name=None, message=None, role=None):
    """Record the opener's authority and the new tab's placement."""
    home_pane = home['id'] if home is not None else None
    record = dict(helper_tabs.new_record(caller), kind='helper' if home is not None else 'own',
                  home_pane=home_pane)
    placement, _ = task_tree.classify(record, role, name, message, caller)
    if placement == 'separate':
        home = home_pane = None
    root = root_thread = None
    if home_pane is not None:
        by_id = {entry['id']: entry for entry in entries}
        by_id.setdefault(caller['id'], caller)
        root = auto_stacks.root_of(home_pane, lambda pane: by_id.get(pane, {}).get('thread'), run)
        root_thread = helper_tabs._thread(by_id.get(root, {}))
    name = helper_tabs.visible_name(caller)
    return dict(record, root_pane=root, root_thread=root_thread,
                kind='helper' if home is not None else 'own',
                home_pane=home_pane, home_thread=helper_tabs.verified_thread(home),
                opener_name=name[:40] if name else None)


def _pick_group(body, caller, home, run):
    """(session ID, group ID, stack goal). Place a helper with its owner, or start a main tab Unstacked."""
    goal = body.get('group') if isinstance(body.get('group'), str) else None
    unstacked = goal is not None and groups.clean_name(goal).lower() in groups.RESERVED
    named = auto_stacks.goal(goal) if goal and not unstacked else None
    if home is None:
        return None, '', named
    session_id, current = groups.group_of_pane(home['id'], run)
    if home['id'] != caller['id'] and groups.group_of_pane(caller['id'], run)[0] != session_id:
        raise ValueError('Choose an owner tab in this tmux session.')
    if unstacked or current is None:
        return session_id, '', named
    return session_id, current['id'], named or current['name']


def serve(handler, body, *, task_tree=None, **kwargs):
    """The agent's own steps (start, close) go in the undo history under its tab name; a failed start records
    nothing (undo_store.step)."""
    credential = handler.headers.get('X-Tether-Hook', '')
    if (not auth.is_loopback(handler.client_address[0]) or not credential
            or not hmac.compare_digest(credential.encode(), auth.session_value().encode())):
        handler.respond(403, {'error': 'Local hook authentication required.'})
        return
    claimed = body.get('session')
    if not caller_pane.gate(handler, claimed, verify=caller_pane.verify):
        return
    actor = {'source': 'agent-cli', 'pane': claimed}
    with audit.acting(**actor), undo_store.acting('user'), undo_store.step():
        caller = next((entry for entry in kwargs['sessions']() if entry['id'] == claimed), None) \
            if body.get('action') in ('start', 'close') and not tab_tidy.handles(body) else None
        if caller is None:
            return _serve(handler, body, task_tree=task_tree, **kwargs)
        name = caller.get('pane_name') or caller.get('agent_name') or caller.get('label') or ''
        with undo_store.acting('agent', name), undo_store.step():
            return _serve(handler, body, task_tree=task_tree, **kwargs)


def _mark_done(body, tree_factory):
    if body.get('self') is not True:
        raise ValueError('Run `done --self`: a tab marks only itself done.')
    if tree_factory is None:
        return 503, {'error': 'Tether could not read the task tree. Try again.'}
    try:
        tree = tree_factory()
        pane = body.get('session')
        entry = tree.entries.get(pane) if isinstance(pane, str) else None
        thread = helper_tabs.verified_thread(entry)
        if not thread:
            raise ValueError('This tab has no verified conversation yet.')
        if pane in tree.fields or task_tree.placement(pane, tree.options, tree.entries):
            raise ValueError('This is a helper tab. Its owner tab decides when the task is done.')
        task_tree_api.done({'pane': pane, 'thread': thread, 'done': True}, tree, by='agent')
    except helper_tabs.Stale as exc:
        return 409, {'error': str(exc)}
    return 200, {'done': True, 'pane': pane, 'by': 'agent'}


# The role a start fills (B1203 2c). The server sets it; a body cannot choose the role whose paid switch applies.
HELPER_ROLES = {'advisor': 'advisor', 'second-advisor': 'second'}


def _role_choice(role, caller_agent):
    try:
        return roles.pick(role, caller_agent)
    except roles.RoleError as exc:
        raise ValueError(str(exc)) from None


def _start_request(body, caller):
    request = dict(body, thread=caller.get('thread'))
    request.pop('credential', None)
    test = body.get('test') is True
    role = body.get('role')
    tier = body.get('tier') if body.get('review') == 'new' and body.get('tier') in roles.TIERS else None
    if 'tier' in body and tier is None:
        raise ValueError('Choose critical, normal or light for --tier (with --reviews-me).')
    request['launch_role'] = ('test' if test else tier if tier is not None
                              else 'normal' if body.get('review') == 'new'
                              else HELPER_ROLES.get(role, 'new-tabs') if isinstance(role, str) else 'new-tabs')
    caller_agent = caller['agent'] if caller.get('agent') in ('claude', 'codex', 'antigravity') else 'claude'
    if 'agent' not in body:
        if body.get('review') == 'new' and tier is not None:
            tier_choice = roles.read()['roles'][tier]
            if tier_choice['agent'] == 'none':
                raise ValueError(f'The {tier} reviewer role is off.')
            if tier_choice['agent'] == 'auto':
                if body.get('model') is None:
                    try:
                        request['agent'] = roles.auto_agent(tier, caller.get('agent'))
                    except roles.RoleError as exc:
                        raise ValueError(str(exc)) from None
                else:
                    request['agent'] = caller_agent
                if 'effort' not in body and tier_choice['effort'] != 'auto' and 'model' not in body:
                    request['effort'] = tier_choice['effort']
            else:
                request['agent'], signin = _role_choice(tier, caller_agent)
                if signin is not None and 'signin' not in body:
                    request['signin'] = signin
                if 'model' not in body and 'effort' not in body:
                    request.update(roles.role_launch(tier, request['agent'], request.get('signin')))
        elif body.get('review') == 'new' and body.get('model') is None:
            # Auto reviewer (3A): another agent than the worker, neither used up nor paid. A named model belongs to
            # the worker's agent, so a start with a model and no agent keeps that agent.
            try:
                request['agent'] = roles.auto_agent('normal', caller.get('agent'))
            except roles.RoleError as exc:
                raise ValueError(str(exc)) from None
        elif test:
            request['agent'], signin = _role_choice('test', caller_agent)
            if signin is not None and 'signin' not in body:
                request['signin'] = signin
            if 'model' not in body and 'effort' not in body:
                # The Test role's model and effort, when it names this agent (B1224 item 3).
                request.update(roles.role_launch('test', request['agent'], request.get('signin')))
        else:
            request['agent'] = caller_agent
    elif request['launch_role'] in ('advisor', 'second', *roles.TIERS):
        choice = roles.read()['roles'][request['launch_role']]
        if choice['agent'] == request['agent']:
            if 'signin' not in body and choice['signin'] != 'auto':
                request['signin'] = choice['signin']
            if request['launch_role'] in roles.TIERS and 'model' not in body and 'effort' not in body:
                request.update(roles.role_launch(request['launch_role'], request['agent'], request.get('signin')))
    if (request['launch_role'] in ('advisor', 'second') and request['agent'] == 'codex'
            and request.get('signin', codex_provider.chosen()) == 'foundry'):
        # The advisor command sends its stored model; a Foundry launch runs the model its profile names
        # (roles.launch_model), so the start drops it instead of failing (B1224 item 1).
        request.pop('model', None)
    if request['agent'] == 'antigravity':
        if not test and request.get('signin') == antigravity_provider.VERTEX:
            raise ValueError(antigravity_provider.VERTEX_TEST_ONLY)
    elif request['agent'] not in ('claude', 'codex'):
        raise ValueError('Choose Claude, Codex or Antigravity for the new task.')
    channel = body.get('channel')
    if channel is not None:
        if channel not in ('tui', 'acp'):
            raise ValueError('Choose tui or acp for --channel.')
        request['channel'] = channel
    return request


def _check_helper_send(helper, run):
    """Refuse a send that is not allowed. Read-only, so it can run before any key."""
    # An agent's task to a helper on a paid route (also a reused test tab) runs paid turns: the cost guard applies.
    try:
        spend_guard.check_entry(helper)
    except spend_guard.Paused as exc:
        raise ValueError(str(exc)) from None
    review_links.check_agent_send(helper, run)


def _clear_helper_limit(helper, run):
    _check_helper_send(helper, run)
    return clear_usage_limit_menu(helper, run)


def _test_start_check(body):
    if body.get('test') is not True:
        raise ValueError('Test must be true.')
    for flag, used in (('reviews-me' if body.get('review') == 'new' else 'review-it', body.get('review')),
                       ('role', 'role' in body), ('worktree', 'worktree' in body),
                       ('context', body.get('context') is True),
                       ('owner', 'owner' in body and body['owner'] != body.get('session'))):
        if used:
            raise ValueError(f'--test cannot be used with --{flag}.')


def _test_mark(request, body):
    # The request, not the body: a test start without --model or --effort takes the Test role's (B1224 item 3).
    mark = {'agent': request['agent'], 'model': request.get('model'), 'effort': request.get('effort'),
            'cwd': body.get('cwd')}
    if 'signin' in request:
        # Only when given: test tabs started before 2c have no sign-in in their mark and stay reusable.
        mark['signin'] = request['signin']
    if request.get('channel') == 'acp':
        mark['channel'] = 'acp'
    return mark


def _expected_agy_credential(request):
    signin = request.get('signin')
    if signin == 'google':
        return None
    if signin in (antigravity_provider.VERTEX, antigravity_provider.GEMINI_KEY):
        return signin
    return antigravity_provider.GEMINI_KEY if antigravity_provider._choice()[0] == 'gemini' else None


def _test_tabs(caller, entries, run):
    options = helper_tabs.read_panes(run)
    tabs = []
    for entry in entries:
        pane = entry['id']
        if (pane == caller['id'] or entry.get('tmux_session') != caller.get('tmux_session')
                or entry.get('agent') not in helper_tabs.AGENTS):
            continue
        option = options.get(pane)
        record = option.record if option is not None else None
        if helper_tabs.is_test(record) and record['owner_pane'] == caller['id']:
            tabs.append((entry, record))
    return tabs


def _crashed_tabs(caller, run):
    return crashed_tabs.owned(
        caller['id'], helper_tabs.verified_thread(caller),
        lambda *args: run([paths.TMUX, *args], capture_output=True, text=True, timeout=5),
        table=lambda **options: procinfo.table(run=run, **options))


def _from(caller, send):
    """send, with the sending tab's name for the receipt of a long message (B1395)."""
    return partial(send, sender=helper_tabs.visible_name(caller) or caller['id'])


def _reuse_test_tab(handler, body, caller, entries, *, run, status, send, last_reply, lock):
    request = _start_request(body, caller)
    mark = _test_mark(request, body)
    expected_agy = _expected_agy_credential(request) if request['agent'] == 'antigravity' else None
    owner_thread = helper_tabs.verified_thread(caller)
    free, stale_panes = [], []
    for entry, record in _test_tabs(caller, entries, run):
        if record['test'] != mark:
            continue
        if entry['agent'] == 'antigravity' and entry.get('agy_credential') != expected_agy:
            continue
        if (entry.get('agent_channel') == 'acp') != (request.get('channel') == 'acp'):
            continue
        thread = helper_tabs.verified_thread(entry)
        if thread is None:
            continue
        if record.get('helper_thread') not in (None, thread):
            stale_panes.append(entry['id'])
            continue
        if record.get('owner_thread') not in (None, owner_thread) or not entry.get('writable'):
            continue
        if status(entry)['state'] != 'Idle':
            continue
        reply = last_reply(entry)
        if reply.strip() and helper_tabs.digest(reply) != record.get('before'):
            free.append((entry, record))
    if not free:
        return None, stale_panes

    entry, _ = max(free, key=lambda pair: pair[1]['sent_at'])
    pane, name = entry['id'], helper_tabs.visible_name(entry)
    _, result = helper_tabs.send_message(
        {'pane': pane, 'message': body['message']}, caller, entries, run, status, _from(caller, send), last_reply, lock,
        before_send=lambda helper: _check_helper_send(helper, run), answered=True)
    review_links.agent_prompt(pane, sender=caller['id'], sender_thread=owner_thread,
                              worker_thread=helper_tabs._thread(entry) or '', stamped=True)
    audit.record('tab.reuse', f"Reused test tab {name} ({entry['agent']})", pane=pane)
    handler.respond(200, {'pane': pane, 'name': name, 'reused': True, 'test': True, 'delivery': result['delivery']})
    return True, stale_panes


CLAIM_LINES = 500


def _gone_claims(lines, entries, run):
    """For each backlog Doing line: True when Tether finds its tab gone (backlog_release.gone). Read-only."""
    if (not isinstance(lines, list) or len(lines) > CLAIM_LINES
            or not all(isinstance(line, str) and len(line) <= 4000 for line in lines)):
        raise ValueError(f'Send up to {CLAIM_LINES} Doing lines.')
    try:
        listed = run([paths.TMUX, 'list-panes', '-a', '-F', '#{pane_id}'], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        listed = None
    if listed is None or listed.returncode != 0:
        raise ValueError('Tether could not list the tmux panes.')
    panes = dict.fromkeys(line for line in listed.stdout.split() if helper_tabs.PANE.fullmatch(line))
    chats = set()
    for entry in entries:
        thread = helper_tabs.verified_thread(entry)
        chats.add(thread)
        # A resume binding is a startup argument that goes stale after /clear (agents.STRENGTH): it keeps its chat
        # held, but does not prove which chat the pane runs now.
        panes[entry['id']] = None if entry.get('codex_binding') == 'resume' else thread
    chats.discard(None)
    waiting = auto_resume.waiting_threads()
    return [backlog_release.gone(line, panes, chats, waiting) for line in lines]


def _working_tabs(caller, entries, status):
    session = caller.get('tmux_session')
    working, unknown = [], []
    for entry in entries:
        if (entry['id'] == caller['id'] or entry.get('tmux_session') != session or entry.get('sleeping')
                or entry.get('agent') not in ('claude', 'codex', 'antigravity')):
            continue
        state = (status(entry) or {}).get('state')
        if state in ('Idle', 'Approval', 'Input needed'):
            continue
        (working if state == 'Working' else unknown).append({
            'pane': entry['id'], 'agent': entry['agent'],
            'name': entry.get('pane_name') or entry.get('agent_name') or entry.get('label') or ''})
    return {'session': session, 'working': working, 'unknown': unknown}


START_WAIT = 25  # seconds; more than the shell's startup plus project_launch.UPDATE_WAIT
START_POLL = 0.25
START_STEADY = 1  # An agent that exits at once (a bad binary or option) did not start.


def _start_problem(pane, agent, run):
    """None when the agent runs in its new pane, else why not (B1077). A slow agent or one that shows a first-run or
    trust screen has a process, so it counts. Call without the pane write lock."""
    deadline = time.monotonic() + START_WAIT
    seen = since = None
    while True:
        try:
            pid = agents.running_agent(pane, run)
        except (OSError, subprocess.SubprocessError):
            pid = None  # Not read this time.
        now = time.monotonic()
        if pid is None or pid != seen:
            seen, since = pid, now
        elif now - since >= START_STEADY:
            return None
        if now >= deadline + (0 if pid is None else START_STEADY):
            break
        time.sleep(START_POLL)
    try:
        screen = run([paths.TMUX, 'capture-pane', '-p', '-J', '-t', pane], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        screen = ''
    output = '\n'.join([line.rstrip() for line in screen.splitlines() if line.strip()][-8:])[-1000:]
    return (f'{agent} is not running in the new tab {pane} after {START_WAIT} s. The tab is still open and its task did '
            f'not start. Look at it, or run close --pane {pane} before you start another. '
            + (f'Its last output:\n{output}' if output else 'It shows no output.'))


def _respond_started(handler, caller, request, run, result):
    """Answer a start: success only when the agent runs. A failed start keeps its tab, so the reply names it, but not
    its review link: that tab can neither review nor be reviewed. An ACP start already proved its host and prompt."""
    pane = result['pane']
    problem = None if request.get('channel') == 'acp' else _start_problem(pane, request['agent'], run)
    review = delegate.normalize_review(request.get('review', False))
    if problem and review == 'new':
        review_links.remove(caller['id'], pane)
    elif problem and review == 'source':
        review_links.remove(pane, caller['id'])
    handler.respond(*((502, {**result, 'error': problem}) if problem else (201, result)))


def _tab_links(caller, entries, run):
    """The caller's review links, test tabs and crashed tabs."""
    links = review_links.reviewed_by()
    held = review_links.held()
    by_pane = {entry['id']: entry for entry in entries}

    def row(pane, on_hold):
        entry = by_pane.get(pane, {})
        return {'pane': pane, 'name': entry.get('pane_name') or entry.get('agent_name') or entry.get('label') or '',
                'held': on_hold}

    pane = caller['id']
    return {
        'reviewing': [row(worker, pane in held.get(worker, ()))
                      for worker, reviewers in links.items() if pane in reviewers],
        'reviewers': [row(reviewer, reviewer in held.get(pane, ())) for reviewer in links.get(pane, [])],
        'tests': [{'pane': entry['id'], 'name': helper_tabs.visible_name(entry), 'agent': entry['agent']}
                  for entry, _ in _test_tabs(caller, entries, run)],
        'crashed': _crashed_tabs(caller, run)}


# The panes that each action reads from the list, by body field. Every other action reads only its caller.
READS = {'start': ('session', 'owner'), 'link': ('session', 'worker', 'reviewer'), 'escalate': ('session', 'pane')}


def _named_panes(body):
    values = (body.get(field) for field in READS.get(body.get('action'), ('session',)))
    return [value for value in values if isinstance(value, str)]


def _serve(handler, body, *, sessions, folder, snapshot, last_reply, run, lock, status, send, timeline, fresh=None,
           task_tree=None, send_lock=None, fresh_status=None,
           web_draft=None, watching=None, screen_write=None, user_prompt_at=None, last_turn=None, reply_cut=None,
           reread=None):
    # reread(entries, panes) reads the named panes again under the lock, in a list from before it. A scan of every tab
    # under the lock holds up every chat send (B1796). Without one, the whole list is read again.
    named, reread = reread, reread or (lambda entries, panes: sessions())
    # lock guards this request once (server.py passes a bound pane_write). send_lock is the Lock behind it: work that
    # outlives the request, such as close --self, takes it later with acquire(). Without one, lock is that Lock.
    waits = {} if send_lock is None else {'send_lock': send_lock}  # a direct start releases it while the host starts
    send_lock = lock if send_lock is None else send_lock
    arrived = time.monotonic()
    action = body.get('action')
    if tab_tidy.handles(body):
        tidy = dict(fresh=fresh or sessions, run=run, status=fresh_status or status, timeline=timeline,
                    last_turn=last_turn, user_prompt_at=user_prompt_at, web_draft=web_draft,
                    watching=watching, screen_write=screen_write, reread=named)
        result = (close_tab(body, sessions=sessions, send_lock=send_lock, **tidy) if action == 'close'
                  else tab_tidy.act(body, via='owner', lock=send_lock, **tidy))
        handler.respond(200, result)
        return
    if action in ('send', 'wait'):
        entries = sessions()
        caller = next((entry for entry in entries if entry['id'] == body.get('session')), None)
        try:
            if body['action'] == 'send':
                if caller is None:
                    raise ValueError('That session has ended. Select another tab.')
                result = helper_tabs.send_message(
                    body, caller, entries, run, status, _from(caller, send), last_reply, lock,
                    before_send=lambda helper: _check_helper_send(helper, run),
                    clear_limit=lambda helper: _clear_helper_limit(helper, run))
                # A prompt from another agent continues the worker's current review task (B189).
                pane = result[1]['pane']
                worker = next((entry for entry in entries if entry['id'] == pane), {})
                review_links.agent_prompt(pane, sender=caller['id'], sender_thread=helper_tabs.verified_thread(caller),
                                          worker_thread=helper_tabs._thread(worker) or '', stamped=True)
            else:
                handler.keep_sessions = True
                result = 200, helper_tabs.poll(body, caller, entries, run, status, last_reply, timeline, reply_cut=reply_cut)
        except helper_tabs.Stale as exc:
            result = 409, {'error': str(exc)}
        handler.respond(*result)
        return
    stale_tests = []
    if action == 'start' and 'test' in body:
        _test_start_check(body)
        entries = sessions()
        caller = next((entry for entry in entries if entry['id'] == body.get('session')), None)
        if caller is None:
            raise ValueError('That session has ended. Select another tab.')
        request = _start_request(body, caller)
        delegate.validate(request, entries)
        if optimizations.enabled('reuse-test-tabs'):
            try:
                reused, stale_tests = _reuse_test_tab(handler, body, caller, entries, run=run, status=status,
                                                      send=send, last_reply=last_reply, lock=lock)
            except helper_tabs.Stale as exc:
                handler.respond(409, {'error': str(exc)})
                return
            if reused:
                return
    if body.get('action') == 'start' and 'worktree' in body:
        entries = sessions()
        caller = next((entry for entry in entries if entry['id'] == body.get('session')), None)
        if caller is None:
            raise ValueError('That session has ended. Select another tab.')
        request = _start_request(body, caller)
        delegate.validate(request, entries)
        _start_home(body, caller, entries)  # before the worktree is made
        if 'group' in body:
            groups.clean_name(body['group'])  # before the worktree is made
        if 'cwd' in body and (not isinstance(body['cwd'], str) or not os.path.isabs(body['cwd'])
                              or not os.path.isdir(body['cwd'])):
            raise ValueError('Choose an absolute path to an existing directory.')
        directory = body['cwd'] if 'cwd' in body else folder(caller)
        directory = directory if directory and os.path.isdir(directory) else str(paths.HOME)
        made = worktrees.from_body(body, body.get('cwd', directory))
        # Making the worktree takes a while, so read the list again, before the lock.
        with worktrees.keeping(made), contextlib.nullcontext(sessions()) as entries, lock:
            acp_deadline = None
            if request.get('channel') == 'acp':
                import agy_acp
                acp_deadline = arrived + agy_acp.START_WORKTREE_TOTAL_TIMEOUT
                if acp_deadline - time.monotonic() <= 0:
                    raise agy_acp.HostError(f'{agy_acp.start_name(request["agent"])} start timed out waiting for the write lock.')
            fresh = reread(entries, _named_panes(body))
            caller = delegate.validate(request, fresh)
            launch_info = {}
            with _start_group(body, caller, run, fresh, branch=made['branch']) as (group, title, owner):
                pane, name = delegate.start(caller, request, directory, run=run,
                                            recent=lambda: snapshot(caller).get('messages') or [],
                                            cwd=made['path'], worktree=made['branch'],
                                            owner=owner, group=group,
                                            name=title,
                                            **({'deadline': acp_deadline, **waits,
                                               'reread': partial(reread, fresh)} if acp_deadline is not None else {}),
                                            **({'entries': fresh, 'worktree_handle': made, 'launch_info': launch_info}
                                               if request['agent'] == 'antigravity' else {}))
        audit.record('tab.start', f"Started tab {name} ({request['agent']})", pane=pane)
        undo.record_tab_start(pane, run)
        warning = (antigravity_accounts.mismatch_warning(fresh, run=run)
                   if request['agent'] == 'antigravity' and _expected_agy_credential(request) is None else None)
        launch_notice = launch_info.get('fallback_notice')
        _respond_started(handler, caller, request, run,
                         {'pane': pane, 'name': name, 'worktree': made,
                          **({'launch_notice': launch_notice} if launch_notice else {}),
                          **({'warning': warning} if warning else {})})
        return
    if body.get('action') == 'claims':
        handler.respond(200, {'gone': _gone_claims(body.get('lines'), (fresh or sessions)(), run)})
        return
    if body.get('action') in ('working', 'name'):
        # Read-only: discovery and a miss in the shared status cache can wait on tmux. Do not take the pane write lock.
        entries = sessions()
        caller = next((entry for entry in entries if entry['id'] == body.get('session')), None)
        if caller is None:
            raise ValueError('That session has ended. Select another tab.')
        handler.keep_sessions = True
        result = (_tab_name(body.get('pane'), caller, entries) if body['action'] == 'name'
                  else _working_tabs(caller, entries, status))
        handler.respond(200, result)
        return
    if action == 'list':
        # Read-only, like working and name above.
        entries = sessions()
        caller = next((entry for entry in entries if entry['id'] == body.get('session')), None)
        if caller is None:
            raise ValueError('That session has ended. Select another tab.')
        handler.keep_sessions = True
        handler.respond(200, _tab_links(caller, entries, run))
        return
    listed = sessions() if action not in ('done', 'close') else None
    with lock:
        if action != 'done':
            # Closing is final: the caller's and the target's conversations come from uncached discovery.
            entries = (fresh or sessions)() if action == 'close' else reread(listed, _named_panes(body))
            caller = next((entry for entry in entries if entry['id'] == body.get('session')), None)
            if caller is None:
                raise ValueError('That session has ended. Select another tab.')
        if action == 'done':
            result = _mark_done(body, task_tree)
        elif action == 'start':
            request = _start_request(body, caller)
            delegate.validate(request, entries)
            acp_deadline = None
            if request.get('channel') == 'acp':
                import agy_acp
                acp_deadline = arrived + agy_acp.START_TOTAL_TIMEOUT
                if acp_deadline - time.monotonic() <= 0:
                    raise agy_acp.HostError(f'{agy_acp.start_name(request["agent"])} start timed out waiting for the write lock.')
            if 'cwd' in body and (not isinstance(body['cwd'], str) or not os.path.isabs(body['cwd'])
                                  or not os.path.isdir(body['cwd'])):
                raise ValueError('Choose an absolute path to an existing directory.')  # before a stack is made
            directory = folder(caller)
            launch_info = {}
            with _start_group(body, caller, run, entries) as (group, title, owner):
                if body.get('test') is True:
                    owner = dict(owner, test=_test_mark(request, body))
                pane, name = delegate.start(caller, request,
                                            directory if directory and os.path.isdir(directory) else str(paths.HOME),
                                            run=run, recent=lambda: snapshot(caller).get('messages') or [],
                                            cwd=body.get('cwd'), owner=owner,
                                            group=group, name=title,
                                            **({'deadline': acp_deadline, **waits,
                                               'reread': partial(reread, entries)} if acp_deadline is not None else {}),
                                            **({'entries': entries, 'launch_info': launch_info}
                                               if request['agent'] == 'antigravity' else {}))
            audit.record('tab.start', f"Started tab {name} ({request['agent']})", pane=pane)
            undo.record_tab_start(pane, run)
            launch_notice = launch_info.get('fallback_notice')
            result = 201, {'pane': pane, 'name': name,
                           **({'launch_notice': launch_notice} if launch_notice else {})}
            if body.get('test') is True:
                result[1]['test'] = True
                if stale_tests:
                    result[1]['stale_tests'] = stale_tests
        elif action == 'link':
            if caller['id'] not in (body.get('worker'), body.get('reviewer')):
                raise ValueError('That review link is not on this tab.')
            result = 200, link_pair(body, entries, last_reply)
        elif action in ('stop', 'hold', 'resume'):
            worker, reviewer = review_pair(body)
            if caller['id'] != worker:
                if reviewer is None:
                    if caller['id'] not in review_links.reviewed_by().get(worker, []):
                        raise ValueError('That review link is not on this tab.')
                    reviewer = caller['id']
                elif reviewer != caller['id']:
                    raise ValueError('That review link is not on this tab.')
            if action == 'stop':
                result = 200, {'stopped': review_links.remove(worker, reviewer)}
            else:
                change, field = (review_links.hold, 'held') if action == 'hold' else (review_links.resume, 'resumed')
                if not change(worker, reviewer):
                    raise ValueError('That review link is not on this tab.')
                result = 200, {field: True}
        elif action == 'escalate':
            worker = next((entry for entry in entries if entry['id'] == body.get('pane')), {})
            review_links.escalate(body.get('pane'), caller['id'], caller.get('thread'),
                                  worker_thread=helper_tabs._thread(worker) or '')
            result = 200, {'escalated': True}
        elif action == 'close':
            result = 200, close_tab(body, sessions=sessions, fresh=lambda: entries, run=run, status=status,
                                    send_lock=send_lock)
        else:
            raise ValueError('Unknown action.')
    if action == 'start':
        # After the lock: this reads the account of every Antigravity tab.
        if (request['agent'] == 'antigravity' and _expected_agy_credential(request) is None
                and (warning := antigravity_accounts.mismatch_warning(entries, run=run))):
            result[1]['warning'] = warning
        _respond_started(handler, caller, request, run, result[1])
        return
    handler.respond(*result)

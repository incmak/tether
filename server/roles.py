"""Roles: which agent, sign-in, model and effort does each job (B1203 phase 2b).

One API for every role. The old stores stay the source for the fields they already hold, so old endpoints, hooks
and the UI keep working unchanged; CONFIG/roles.json holds only what is new:

  new-tabs, test                     the whole choice (new roles)
  background                         prefs mainModel (auto, claude, codex, none)
  lane                               codex-run.json (model, effort, fast) and the Codex level (read only here)
  advisor, second                    advisor.json main and second
  critical, normal, light            reviewers.json tiers
  every role                         the sign-in and the paid switch, in roles.json
  routes                             the daily limit of each paid sign-in, every day and for today only (B1250)

roles.json keeps the agent beside each sign-in. When the old store names another agent, the sign-in reads as auto:
a sign-in never applies to an agent it does not belong to. A read never calls an agent and never drops or rewrites a
stored value; a write checks the choice against the role's own agent only.

Phase 3a enforces the daily limits (limit_enforced is true): spend_guard.py counts each paid route's spend for the
Tether day and pauses new paid launches on a route at its limit. GET adds each route's spend row (`spend`); read()
itself stays a files-only read without counting, because every launch calls it.

Launches (2c): paid_allowed() is the one paid gate. pick() turns a role into the agent and sign-in of a tab that
Tether starts: 'same' is the asking tab's agent, 'last' is Claude, a used-up route falls back to Auto and Mak hears
it once, and Auto takes another agent, in ORDER, that is neither used up nor paid.
"""
import copy
import json
import math
import threading
import time

import advisor
import antigravity_models
import antigravity_provider
import audit
import autonomy
import codex_level
import codex_provider
import delegate
import paths
import prefs_sync


PATH = '/mobile/api/roles'
ROLES = ('new-tabs', 'test', 'background', 'lane', 'advisor', 'second', 'critical', 'normal', 'light')
OWN = ('new-tabs', 'test')
TIERS = ('critical', 'normal', 'light')
SIGNINS = {'claude': ('plan',), 'codex': ('plan', 'foundry'),
           'antigravity': ('google', antigravity_provider.GEMINI_KEY, antigravity_provider.VERTEX)}
PAID = frozenset({('codex', 'foundry'), ('antigravity', antigravity_provider.GEMINI_KEY),
                  ('antigravity', antigravity_provider.VERTEX)})
ROUTES = tuple(f'{agent}:{signin}' for agent, signin in sorted(PAID))
LIMIT_USD = 10.0
MAX_USD = 1000.0
# Which agents each role takes. The lane runs Antigravity in a helper tab (codex_level.py). 'last' is the agent of the last new tab; 'same' is the agent of the tab
# that asks; 'auto' lets Tether choose; 'none' turns the role off.
AGENTS = {
    'new-tabs': ('last', 'claude', 'codex', 'antigravity'),
    'test': ('same', 'claude', 'codex', 'antigravity'),
    'background': ('auto', 'claude', 'codex', 'none'),
    'lane': ('codex', 'antigravity'),
    'advisor': ('claude', 'codex', 'antigravity', 'none'),
    'second': ('claude', 'codex', 'antigravity', 'none'),
    **{tier: ('auto', 'claude', 'codex', 'antigravity', 'none') for tier in TIERS},
}
BACKGROUND_AGY_DISABLED = 'Gemini for background jobs needs a safe headless mode; not yet available'
CHOICE = ('agent', 'signin', 'model', 'effort', 'paid')
OWN_DEFAULT = {'new-tabs': {'agent': 'last', 'signin': 'auto', 'model': 'auto', 'effort': 'auto', 'paid': False},
               'test': {'agent': 'same', 'signin': 'auto', 'model': 'auto', 'effort': 'auto', 'paid': False}}
# Tether starts some tabs itself (work fixes, canary fixes). It has no last tab to copy, so 'last' means Claude:
# the agent those tabs use today.
LAST_FALLBACK = 'claude'
# Auto tries agents in the Agents-list order (decision 3A).
ORDER = ('claude', 'codex', 'antigravity')
# Mak (2026-12-10) ended the Vertex carry-over for Antigravity test tabs: every agent-started Antigravity tab
# uses Google sign-in by default, and Vertex runs only on explicit --test --signin vertex with Test paid on.
CARRIED_OVER = ()
_LOCK = threading.RLock()
# server.py sets these: the usage reader (used-up checks) and the push sender (the once-only notice).
_USAGE = None
_NOTIFY = None


class RoleError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def path():
    return paths.CONFIG / 'roles.json'


def _stored():
    """roles.json as stored, or empty. A bad file reads as empty and stays on disk untouched."""
    try:
        data = json.loads(path().read_text(encoding='utf-8', errors='replace'))
    except (OSError, ValueError):
        return {'roles': {}, 'routes': {}}
    if not isinstance(data, dict):
        return {'roles': {}, 'routes': {}}
    roles, routes = data.get('roles'), data.get('routes')
    return {'roles': roles if isinstance(roles, dict) else {}, 'routes': routes if isinstance(routes, dict) else {}}


def _usd(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
            and 1 <= value <= MAX_USD)


def _base(stored):
    """The every-day limit of one stored route row."""
    if not isinstance(stored, dict):
        return {'limit': True, 'usd': LIMIT_USD}
    limit, usd = stored.get('limit'), stored.get('usd')
    return {'limit': limit if isinstance(limit, bool) else True, 'usd': float(usd) if _usd(usd) else LIMIT_USD}


def _day(now=None):
    """The Tether day that the spend counter uses: a today-only limit ends when that count starts again."""
    import spend_guard
    return spend_guard.today(now)[1]


def _today(stored, day):
    """The today-only limit of one stored route row, or None when it is for another day or cannot be read.
    A read never rewrites the file: an old row stays until the next write of that route drops it."""
    today = stored.get('today') if isinstance(stored, dict) else None
    if not (isinstance(today, dict) and today.get('day') == day and isinstance(today.get('limit'), bool)
            and _usd(today.get('usd'))):
        return None
    return {'limit': today['limit'], 'usd': float(today['usd'])}


def _route(stored, now=None):
    """The limit in force now: today's limit while one is set for this Tether day, else the every-day limit.
    With a today-only limit the row also carries `every_day`, the limit that comes back at midnight."""
    base = _base(stored)
    today = _today(stored, _day(now))
    return base if today is None else dict(today, every_day=base)


def _signin(extra, agent):
    """The stored sign-in when it was saved for this agent and belongs to it, else auto."""
    signin = extra.get('signin')
    if extra.get('agent') == agent and signin in SIGNINS.get(agent, ()):
        return signin
    return 'auto'


def _own(role, extra):
    default = OWN_DEFAULT[role]
    agent = extra.get('agent') if extra.get('agent') in AGENTS[role] else default['agent']
    choice = dict(default, agent=agent)
    for key in ('model', 'effort'):
        value = extra.get(key)
        if extra.get('agent') == agent and isinstance(value, str) and (value == 'auto' or codex_level.SLUG.fullmatch(value)):
            choice[key] = value
    return choice


def _background():
    value = prefs_sync.load()['prefs'].get('mainModel')
    return value if value in AGENTS['background'] else 'auto'


def read(now=None):
    """Every role's choice and every paid route's limit in force now. Reads files only; never runs an agent."""
    stored = _stored()
    extras = {role: value if isinstance(value, dict) else {} for role, value in stored['roles'].items()}
    settings = advisor.read()
    reviewers = autonomy.read_reviewers()
    lane = codex_level.lane()
    roles = {}
    for role in ROLES:
        extra = extras.get(role, {})
        if role in OWN:
            choice = _own(role, extra)
        elif role == 'background':
            choice = {'agent': _background(), 'model': 'auto', 'effort': 'auto'}
        elif role == 'lane':
            choice = {**{key: lane[key] for key in ('agent', 'model', 'effort', 'fast')},
                      'level': codex_level.resolve()['global']}
        elif role in ('advisor', 'second'):
            choice = dict(settings['main' if role == 'advisor' else 'second'])
        else:
            choice = dict(reviewers[role])
        choice['signin'] = _signin(extra, choice['agent'])
        choice['paid'] = extra.get('paid') is True
        roles[role] = choice
    routes = {route: _route(stored['routes'].get(route), now) for route in ROUTES}
    return {'roles': roles, 'routes': routes, 'agents': {role: list(AGENTS[role]) for role in ROLES},
            'disabled_agents': disabled_agents(),
            'disabled_signins': disabled_signins(),
            'paid_signins': list(ROUTES), 'limit_enforced': True,
            'carried_over': [dict(row) for row in CARRIED_OVER]}


LANE_GOOGLE_ONLY = 'The implementer lane runs Antigravity on Google sign-in.'
REVIEWER_FREE_ONLY = 'A reviewer tab uses a free sign-in until the next update.'


def agent_disabled_reason(role, agent):
    """Why this agent cannot be chosen for this role yet, or None when allowed."""
    if role == 'background' and agent == 'antigravity':
        return BACKGROUND_AGY_DISABLED
    return None


def disabled_agents():
    """{role: {agent: reason}} for catalog agents shown as unavailable for a role."""
    out = {}
    for role in ROLES:
        blocked = {agent: reason for agent in SIGNINS if (reason := agent_disabled_reason(role, agent))}
        if blocked:
            out[role] = blocked
    return out


def signin_disabled_reason(role, agent, signin):
    """Why this role cannot launch on this (agent, signin) yet, or None when allowed."""
    if agent == 'antigravity' and signin == antigravity_provider.VERTEX and role != 'test':
        return antigravity_provider.VERTEX_TEST_ONLY
    if role == 'lane' and agent == 'antigravity' and signin != 'google':
        return LANE_GOOGLE_ONLY  # 'auto' too: it could mean the Gemini key
    if signin == 'auto':
        return None
    if role in TIERS and is_paid(agent, signin):
        return REVIEWER_FREE_ONLY
    return None


def disabled_signins():
    """{role: {'agent:signin': reason}} for every (role, agent, signin) combination that cannot launch yet."""
    out = {}
    for role in ROLES:
        blocked = {}
        for agent, signins in SIGNINS.items():
            if agent not in AGENTS[role]:
                continue
            for signin in signins:
                reason = signin_disabled_reason(role, agent, signin)
                if reason:
                    blocked[f'{agent}:{signin}'] = reason
        if blocked:
            out[role] = blocked
    return out


def resolve_agent(role, *, roles=None):
    """The agent a role names for a tab Tether starts itself: 'last' becomes Claude. 'auto' and 'none' stay."""
    agent = (roles or read()['roles'])[role]['agent']
    return LAST_FALLBACK if agent == 'last' else agent


def is_paid(agent, signin):
    return (agent, signin) in PAID


def plan_signin(agent):
    """The sign-in that Mak chose in Plan usage for this agent's new tabs."""
    if agent == 'codex':
        return codex_provider.chosen()
    if agent == 'antigravity':
        return antigravity_provider.GEMINI_KEY if antigravity_provider._choice()[0] == 'gemini' else 'google'
    return 'plan'


def paid_allowed(role, agent, signin, *, roles=None, plan_ok=True):
    """The one paid gate. A free sign-in passes; so does the sign-in Mak chose in Plan usage when plan_ok is true
    (non-reviewer roles). Any other paid sign-in passes only when the role names this agent and sign-in with its paid
    switch on. Only Mak turns that switch on (passkey); a request cannot name its own way past it."""
    if not is_paid(agent, signin):
        return True
    if plan_ok and role not in TIERS and plan_signin(agent) == signin:
        return True
    if role not in ROLES:
        return False
    choice = (roles or read()['roles'])[role]
    return choice['paid'] is True and choice['agent'] == agent and choice['signin'] == signin


def configure(*, usage=None, notify=None):
    """usage(): the server's usage summary. notify(title, body): a push to Mak."""
    global _USAGE, _NOTIFY
    _USAGE, _NOTIFY = usage, notify


def _used_up():
    """{(agent, signin): until} for the plan sign-ins whose usage window is full now. Without the server's usage
    reader nothing counts as used up: the launch then behaves as before 2c."""
    if _USAGE is None:
        return {}
    import agent_catalog
    usage, now = _USAGE() or {}, time.time()
    found = {}
    for agent, key, signin in (('claude', 'claude', 'plan'), ('codex', 'codex', 'plan'),
                               ('antigravity', 'gemini', 'google')):
        until = agent_catalog._used_up_until(((usage.get(key) or {}).get('windows')), now)
        if until is not None:
            found[(agent, signin)] = until
    return found


NOTICE_SLACK = 600


def _notices():
    return paths.CACHE / 'roles-notices.json'


def _tell_once(role, agent, signin, until):
    """Tell Mak once per used-up period that a role uses Auto (decision 4A). The marker is a file: a restart does
    not repeat the notice."""
    key, when = f'{role}|{agent}:{signin}', float(until)
    with _LOCK:
        try:
            seen = json.loads(_notices().read_text(encoding='utf-8'))
            seen = seen if isinstance(seen, dict) else {}
        except (OSError, ValueError):
            seen = {}
        old = seen.get(key)
        # Reports move the reset time by a fraction or a few seconds; a new used-up period resets hours later.
        if isinstance(old, (int, float)) and abs(old - when) < NOTICE_SLACK:
            return
        seen = {name: value for name, value in seen.items()
                if isinstance(value, (int, float)) and value > time.time()}
        seen[key] = when
        _notices().parent.mkdir(parents=True, exist_ok=True)
        autonomy._write(_notices(), json.dumps(seen, sort_keys=True) + '\n')
    import tether_zone
    text = (f'{agent.capitalize()} ({signin}) is used up until {tether_zone.stamp(until, "%a %H:%M")}. '
            f'The {role} role uses Auto until then.')
    audit.record('setting.roles', f'Role {role} uses Auto', old=f'{agent} · {signin}', new='auto')
    if _NOTIFY is not None:
        _NOTIFY('Role uses Auto', text)


def _route_of(agent, signin):
    """The sign-in a launch uses: 'auto' (or None) is the Plan-usage choice."""
    return plan_signin(agent) if signin in (None, 'auto') else signin


def _auto(role, exclude, used_up):
    for agent in ORDER:
        if agent == exclude or agent not in AGENTS[role]:
            continue
        signin = _route_of(agent, None)
        if not is_paid(agent, signin) and (agent, signin) not in used_up:
            return agent
    raise RoleError(409, f'No agent is free for the {role} role: the others are used up or paid. '
                         'Choose an agent with --agent, or wait for the usage to reset.')


def auto_agent(role, exclude):
    """Auto for one start: another agent than exclude, in ORDER, neither used up nor paid (decision 3A)."""
    return _auto(role, exclude, _used_up())


def pick(role, caller_agent):
    """(agent, signin) for a tab that this role starts; signin None means the Plan-usage choice. The caller checks
    a paid sign-in with paid_allowed() before the launch. Raises RoleError when the role is off or no agent is free."""
    roles = read()['roles']
    choice = roles[role]
    agent = choice['agent']
    if agent == 'none':
        raise RoleError(409, f'The {role} role is off.')
    agent = caller_agent if agent == 'same' else LAST_FALLBACK if agent == 'last' else agent
    signin = None if choice['signin'] == 'auto' else choice['signin']
    if role == 'test' and agent == 'antigravity' and signin == antigravity_provider.VERTEX:
        # Mak (2026-12-10): Vertex runs only on explicit --test --signin vertex; a stored Test-role choice of
        # Antigravity on Vertex moves to the Google sign-in while keeping the stored route for paid_allowed().
        signin = 'google'
    used_up = _used_up()
    if agent == 'auto':
        return _auto(role, caller_agent, used_up), None
    route = _route_of(agent, signin)
    if (agent, route) not in used_up:
        model, until = _model_used_up(choice, agent, signin)
        if until is None:
            return agent, signin
        # The role names a Claude model whose own window is full: Auto, like a used-up sign-in (B1224 item 2).
        _tell_once(role, agent, f'{route}, {model}', until)
        return _auto(role, agent, used_up), None
    _tell_once(role, agent, route, used_up[(agent, route)])
    return _auto(role, agent, used_up), None


def _model_used_up(choice, agent, signin):
    """(model name, until) when the role names a Claude model whose model-scoped window is full now, else
    (None, None). Only a model the role itself names counts: 'auto' runs Claude's default."""
    if _USAGE is None or agent != 'claude' or choice.get('agent') != agent:
        return None, None
    import agent_catalog
    import model_catalog
    slug = launch_model(agent, signin, choice.get('model', 'auto'))
    name = next((row['name'] for row in model_catalog.claude()['models'] if row['slug'] == slug), None)
    if name is None:
        return None, None
    windows = ((_USAGE() or {}).get('claude') or {}).get('windows')
    return name, agent_catalog._used_up_until(windows, time.time(), model=name)


def role_launch(role, agent, signin):
    """The model and effort a launch of this role passes: the role's own, when it names this agent (B1224 item 3)."""
    choice = read()['roles'][role]
    fields = {}
    if choice['agent'] != agent:
        return fields
    if agent == 'antigravity':
        default_effort = 'high' if role in ('advisor', 'second', *TIERS) else 'medium'
        model, effort = advisor.launch_choice(agent, choice['model'], choice['effort'],
                                              signin=signin or choice['signin'], default_effort=default_effort)
        if model is not None:
            fields['model'] = model
        elif effort is not None:
            fields['effort'] = effort
        return fields
    model = launch_model(agent, signin, choice['model'])
    if model is not None:
        fields['model'] = model
    if choice['effort'] != 'auto' and agent in ('claude', 'codex'):
        fields['effort'] = choice['effort']
    return fields


def launch_model(agent, signin, model, effort='auto'):
    """The model a launch passes for a stored role model, or None for the agent's own default. 'latest' is the
    catalog's newest model; a Foundry launch runs the model its profile names, so it passes none."""
    import model_catalog
    if agent == 'antigravity':
        return advisor.launch_choice('antigravity', model, effort, signin=signin)[0]
    if model == 'auto' or agent not in ('claude', 'codex'):
        return None
    if agent == 'codex' and _route_of(agent, signin) == 'foundry':
        return None
    if model == 'latest':
        latest = (model_catalog.claude() if agent == 'claude' else model_catalog.codex()).get('latest') or {}
        return latest.get('slug')
    return model


def _check_launch(agent, signin, model):
    """New tabs and test tabs launch through delegate: refuse a stored model that its launch check would refuse."""
    if agent not in ('claude', 'codex'):
        return
    value = launch_model(agent, signin, model)
    try:
        delegate._check_model(agent, value, delegate.task_models(codex_signin=_route_of(agent, signin)))
    except ValueError:
        raise RoleError(400, 'New tabs cannot start that model with this sign-in. Choose another model.') from None


def tether_tab():
    """Launch fields for a tab that Tether starts itself (work fix, triage, canary fix): the new-tabs role."""
    try:
        agent, signin = pick('new-tabs', LAST_FALLBACK)
    except RoleError as exc:
        raise ValueError(str(exc)) from None
    fields = {'agent': agent, 'launch_role': 'new-tabs'}
    if agent == 'antigravity' and signin == antigravity_provider.VERTEX:
        # Non-test tabs never run on Vertex (B1273 stage 2): fall back to Google sign-in.
        signin = 'google'
    if signin is not None:
        fields['signin'] = signin
    return dict(fields, **role_launch('new-tabs', agent, signin))


# ---- writes ----

def _agy_models(signin):
    credential = {'google': None, antigravity_provider.GEMINI_KEY: antigravity_provider.GEMINI_KEY,
                  antigravity_provider.VERTEX: antigravity_provider.VERTEX}[signin]
    import agent_catalog
    rows, loading = antigravity_models.state(credential)
    return agent_catalog.group_agy(rows), loading


def _check_model(agent, signin, model, effort):
    """Strict check of a model and effort against the role's own agent and sign-in."""
    if not isinstance(model, str) or not isinstance(effort, str):
        raise RoleError(400, 'Choose a model and an effort.')
    if agent in ('auto', 'same', 'last', 'none'):
        if model != 'auto' or effort != 'auto':
            raise RoleError(400, 'Choose an agent before a model or an effort.')
        return
    if agent == 'claude':
        if model == 'auto' and effort in ('auto', *delegate.EFFORTS):
            return
        if not advisor.valid_choice('claude', model, effort):
            raise RoleError(400, 'That Claude model or effort is not available.')
        return
    if agent == 'codex':
        if signin == 'foundry':
            _, _, foundry = codex_provider.readiness()
            if model not in ('auto', foundry) or (effort != 'auto' and effort not in codex_level.EFFORTS):
                raise RoleError(400, 'Azure Foundry runs only the model its profile names.')
            return
        if not advisor.valid_choice('codex', 'latest' if model == 'auto' else model, effort):
            raise RoleError(400, 'That Codex model or effort is not available.')
        return
    if model in ('auto', 'latest'):
        if effort not in ('auto', *delegate.EFFORTS):
            raise RoleError(400, 'Choose an effort.')
        return
    models, loading = _agy_models('google' if signin == 'auto' else signin)
    chosen = next((row for row in models if row['id'] == model), None)
    if chosen is None:
        raise RoleError(409 if loading else 400, 'The Antigravity model list is still loading. Try again in a minute.'
                        if loading else 'Antigravity does not list that model for this sign-in.')
    if effort != 'auto' and effort not in chosen['efforts']:
        raise RoleError(400, 'That model does not take this effort.')


def _check(role, choice):
    if role not in ROLES:
        raise RoleError(404, 'There is no such role.')
    keys = {*CHOICE, 'fast'} if role == 'lane' else set(CHOICE)
    if not isinstance(choice, dict) or set(choice) != keys:
        raise RoleError(400, 'Choose an agent, a sign-in, a model, an effort and the paid switch.')
    agent, signin = choice['agent'], choice['signin']
    blocked_agent = agent_disabled_reason(role, agent)
    if blocked_agent:
        raise RoleError(400, blocked_agent)
    if agent not in AGENTS[role]:
        raise RoleError(400, 'That agent cannot do this job.')
    if not isinstance(choice['paid'], bool):
        raise RoleError(400, 'Paid must be on or off.')
    if role == 'lane' and not isinstance(choice['fast'], bool):
        raise RoleError(400, 'Fast must be on or off.')
    if signin != 'auto' and signin not in SIGNINS.get(agent, ()):
        raise RoleError(400, 'That sign-in does not belong to this agent.')
    if role == 'background' and (signin != 'auto' or choice['paid']):
        raise RoleError(400, 'Background jobs use the agent’s own sign-in.')
    disabled = signin_disabled_reason(role, agent, signin)
    if disabled:
        raise RoleError(400, disabled)
    if role in OWN or (agent == 'antigravity' and role in ('lane', 'advisor', 'second', *TIERS)):
        _check_model(agent, signin, choice['model'], choice['effort'])
    if role in ('new-tabs', 'test'):
        _check_launch(agent, signin, choice['model'])


def raises_spend(role, choice, *, current=None):
    """True when the write lets the role use a paid route that the stored choice does not: paid turns on, or paid
    stays on while the agent or the sign-in changes. Mak's passkey approves one route, not the switch alone."""
    if choice.get('paid') is not True:
        return False
    old = (current or read())['roles'][role]
    return not (old['paid'] is True and old['agent'] == choice.get('agent') and old['signin'] == choice.get('signin'))


SCOPES = ('every-day', 'today')


def _higher(old, new):
    """True when new turns a limit off or raises its amount, also while the limit is off: a later switch on must
    not bring back an amount Mak did not approve."""
    return (old['limit'] and not new['limit']) or new['usd'] > old['usd']


def route_raises_spend(route, limit, usd, scope='every-day', now=None):
    """True when the write lets the route spend more than it may now, or more on a later day. A today-only write
    compares with the limit in force now. An every-day write compares with both: the limit in force now, and the
    every-day limit, so a today-only raise never carries over into an every-day limit without the passkey."""
    stored = _stored()['routes'].get(route)
    new = {'limit': limit, 'usd': float(usd)}
    old_base = _base(stored)
    return _higher(_route(stored, now), new) or (scope == 'every-day' and _higher(old_base, new))


def _write(data):
    autonomy._write(path(), json.dumps(data, sort_keys=True) + '\n')


def _value(choice):
    parts = [choice['agent'], choice['signin'], choice['model'], choice['effort'], 'paid on' if choice['paid'] else 'paid off']
    if 'fast' in choice:
        parts.append('fast on' if choice['fast'] else 'fast off')
    return ' · '.join(parts)


def set_role(role, choice):
    """Save one role. The old store keeps its fields (with its own checks and audit); roles.json keeps the rest."""
    _check(role, choice)
    with _LOCK:
        before = read()['roles'][role]
        if role == 'background':
            prefs_sync.save({'mainModel': choice['agent']})
        elif role == 'lane' and choice['agent'] == 'codex':
            with codex_level._SETTINGS_LOCK:
                old_run = codex_level.read_run()
                run = {'model': choice['model'], 'effort': choice['effort'], 'fast': choice['fast']}
                try:
                    codex_level.set_run(run)
                except codex_level.LevelError as error:
                    raise RoleError(error.status, str(error)) from None
                if old_run != run:
                    codex_level._record_setting('setting.codex_run', 'Codex run:', codex_level._run_value(old_run),
                                                codex_level._run_value(run))
        elif role in ('advisor', 'second'):
            with autonomy._SETTINGS_LOCK:
                settings = copy.deepcopy(advisor.read())
                slot = 'main' if role == 'advisor' else 'second'
                settings[slot] = {key: choice[key] for key in ('agent', 'model', 'effort')}
                current_roles = read()['roles']
                signins = {
                    'main': choice['signin'] if slot == 'main' else current_roles['advisor']['signin'],
                    'second': choice['signin'] if slot == 'second' else current_roles['second']['signin'],
                }
                # Turning the advisor off turns the second advisor off atomically in the same write.
                if role == 'advisor' and choice['agent'] == 'none' and settings['second']['agent'] != 'none':
                    settings['second'] = dict(advisor.OFF)
                    signins['second'] = 'auto'
                try:
                    autonomy._save_advisor({'main': settings['main'], 'second': settings['second']}, signins=signins)
                except advisor.LevelError as error:
                    raise RoleError(error.status, str(error)) from None
        elif role in TIERS:
            with autonomy._SETTINGS_LOCK:
                reviewers = copy.deepcopy(autonomy.read_reviewers())
                reviewers[role] = {key: choice[key] for key in ('agent', 'model', 'effort')}
                current_roles = read()['roles']
                signins = {tier: (choice['signin'] if tier == role else current_roles[tier]['signin']) for tier in TIERS}
                try:
                    autonomy._save_reviewers(reviewers, signins=signins)
                except (autonomy.LevelError, advisor.LevelError) as error:
                    raise RoleError(error.status, str(error)) from None
        stored = _stored()
        extra = {'agent': choice['agent'], 'signin': choice['signin'], 'paid': choice['paid']}
        if role in OWN:
            extra.update(model=choice['model'], effort=choice['effort'])
        if role == 'lane' and choice['agent'] == 'antigravity':
            # The hook that gives the lane's rules reads no model list, so keep the ID a start passes.
            launch, _ = advisor.launch_choice('antigravity', choice['model'], choice['effort'], signin='google',
                                              default_effort='medium')
            extra.update(model=choice['model'], effort=choice['effort'], launch=launch)
        stored['roles'][role] = extra
        if role == 'advisor' and choice['agent'] == 'none':
            stored['roles']['second'] = {'agent': 'none', 'signin': 'auto', 'paid': False}
        _write(stored)
        after = read()['roles'][role]
    if before != after:
        audit.record('setting.roles', f'Role {role} changed', old=_value(before), new=_value(after))
    return after


def _check_route(route, limit, usd, scope):
    if route not in ROUTES:
        raise RoleError(404, 'There is no such paid sign-in.')
    if not isinstance(limit, bool) or not _usd(usd):
        raise RoleError(400, f'Set the limit on or off and an amount from $1 to ${MAX_USD:.0f}.')
    if scope not in SCOPES:
        raise RoleError(400, 'Choose Today only or Every day.')


def _limit_text(row):
    text = f'{"on" if row["limit"] else "off"} · ${row["usd"]:g}'
    return text + f' today, then {_limit_text(row["every_day"])} every day' if 'every_day' in row else text


def set_route(route, limit, usd, scope='every-day', now=None):
    """Save a route's daily limit. 'every-day' sets the every-day limit and ends a today-only limit. 'today' sets the
    limit for this Tether day only; the every-day limit comes back at midnight (Tether time)."""
    _check_route(route, limit, usd, scope)
    with _LOCK:
        before = read(now)['routes'][route]
        stored = _stored()
        old = stored['routes'].get(route)
        new = {'limit': limit, 'usd': float(usd)}
        base = new if scope == 'every-day' else _base(old)
        row = dict(base)
        if scope == 'today' and new != base:
            row['today'] = dict(new, day=_day(now))
        stored['routes'][route] = row
        _write(stored)
        after = read(now)['routes'][route]
    if before != after:
        audit.record('setting.roles', f'Daily limit for {route} changed' + (' for today' if scope == 'today' else ''),
                     old=_limit_text(before), new=_limit_text(after))
    return after


# ---- HTTP ----

def handles(path_):
    return path_.split('?', 1)[0] == PATH


def spend_rows():
    """Each paid route's row: today's spend, the cap (or "No cap" with the limit off) and whether it is paused."""
    import spend_guard
    return {route: spend_guard.status(route) for route in ROUTES}


def get(handler):
    handler.respond(200, dict(read(), spend=spend_rows()))


def post(handler):
    """{role, choice} saves a role. {route, limit, usd, scope?} saves a daily limit, every day (the default) or for
    today only. Turning paid on, turning a limit off or raising it needs a passkey approval: an agent cannot raise what
    Tether spends."""
    import approval
    try:
        size = int(handler.headers.get('Content-Length', '0') or 0)
        if not 0 < size <= 4096:
            raise RoleError(413, 'Invalid request.')
        try:
            body = json.loads(handler.rfile.read(size))
        except (ValueError, UnicodeError):
            raise RoleError(400, 'Invalid request.') from None
        if not isinstance(body, dict):
            raise RoleError(400, 'Invalid request.')
        payload = {key: value for key, value in body.items() if key != 'approval'}
        if set(payload) == {'role', 'choice'}:
            role, choice = payload['role'], payload['choice']
            _check(role, choice)
            with _LOCK:
                if raises_spend(role, choice):
                    approval.require(handler, 'spend-raise', payload, body.get('approval'))
                set_role(role, choice)
        elif set(payload) in ({'route', 'limit', 'usd'}, {'route', 'limit', 'usd', 'scope'}):
            # The scope is part of the payload that the passkey signs: a today-only approval cannot save every day.
            # The server sets the end (this Tether day); a request cannot name its own.
            route, limit, usd = payload['route'], payload['limit'], payload['usd']
            scope = payload.get('scope', 'every-day')
            _check_route(route, limit, usd, scope)
            with _LOCK:
                now = time.time()
                if route_raises_spend(route, limit, usd, scope, now):
                    approval.require(handler, 'spend-raise', payload, body.get('approval'))
                set_route(route, limit, usd, scope, now)
        else:
            raise RoleError(400, 'Send a role and its choice, or a paid sign-in and its limit.')
        handler.respond(200, dict(read(), spend=spend_rows()))
    except approval.ApprovalError as exc:
        approval.error(handler, exc)
    except RoleError as exc:
        handler.respond(exc.status, {'error': str(exc)})
    except ValueError as exc:
        handler.respond(400, {'error': str(exc)})
    except OSError:
        handler.respond(500, {'error': 'Tether could not save the roles.'})

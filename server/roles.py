"""Roles: which agent, sign-in, model and effort does each job (B1203 phase 2b).

One API for every role. The old stores stay the source for the fields they already hold, so old endpoints, hooks
and the UI keep working unchanged; CONFIG/roles.json holds only what is new:

  new-tabs, test                     the whole choice (new roles)
  background                         prefs mainModel (auto, claude, codex, none)
  lane                               codex-run.json (model, effort, fast) and the Codex level (read only here)
  advisor, second                    advisor.json main and second
  critical, normal, light            reviewers.json tiers
  every role                         the sign-in and the paid switch, in roles.json
  routes                             the daily limit of each paid sign-in, in roles.json

roles.json keeps the agent beside each sign-in. When the old store names another agent, the sign-in reads as auto:
a sign-in never applies to an agent it does not belong to. A read never calls an agent and never drops or rewrites a
stored value; a write checks the choice against the role's own agent only.

Phase 2 stores the daily limits but does not enforce them (limit_enforced is false); phase 3 adds the cost guard.
"""
import copy
import json
import math
import threading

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
# Which agents each role takes in phase 2. Antigravity reviews and advises only after phase 3; the lane runs Codex
# only until phase 5. 'last' is the agent of the last new tab; 'auto' lets Tether choose; 'none' turns the role off.
AGENTS = {
    'new-tabs': ('last', 'claude', 'codex', 'antigravity'),
    'test': ('auto', 'claude', 'codex', 'antigravity'),
    'background': ('auto', 'claude', 'codex', 'none'),
    'lane': ('codex',),
    'advisor': ('claude', 'codex', 'none'),
    'second': ('claude', 'codex', 'none'),
    **{tier: ('auto', 'claude', 'codex', 'none') for tier in TIERS},
}
CHOICE = ('agent', 'signin', 'model', 'effort', 'paid')
OWN_DEFAULT = {'new-tabs': {'agent': 'last', 'signin': 'auto', 'model': 'auto', 'effort': 'auto', 'paid': False},
               'test': {'agent': 'auto', 'signin': 'auto', 'model': 'auto', 'effort': 'auto', 'paid': False}}
# Tether starts some tabs itself (work fixes, canary fixes). It has no last tab to copy, so 'last' means Claude:
# the agent those tabs use today.
LAST_FALLBACK = 'claude'
_LOCK = threading.RLock()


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


def _route(stored):
    if not isinstance(stored, dict):
        return {'limit': True, 'usd': LIMIT_USD}
    limit, usd = stored.get('limit'), stored.get('usd')
    return {'limit': limit if isinstance(limit, bool) else True, 'usd': float(usd) if _usd(usd) else LIMIT_USD}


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


def read():
    """Every role's choice and every paid route's limit. Reads files only; never runs an agent."""
    stored = _stored()
    extras = {role: value if isinstance(value, dict) else {} for role, value in stored['roles'].items()}
    settings = advisor.read()
    reviewers = autonomy.read_reviewers()
    run = codex_level.read_run()
    roles = {}
    for role in ROLES:
        extra = extras.get(role, {})
        if role in OWN:
            choice = _own(role, extra)
        elif role == 'background':
            choice = {'agent': _background(), 'model': 'auto', 'effort': 'auto'}
        elif role == 'lane':
            choice = {'agent': 'codex', 'model': run['model'], 'effort': run['effort'], 'fast': run['fast'],
                      'level': codex_level.resolve()['global']}
        elif role in ('advisor', 'second'):
            choice = dict(settings['main' if role == 'advisor' else 'second'])
        else:
            choice = dict(reviewers[role])
        choice['signin'] = _signin(extra, choice['agent'])
        choice['paid'] = extra.get('paid') is True
        roles[role] = choice
    routes = {route: _route(stored['routes'].get(route)) for route in ROUTES}
    return {'roles': roles, 'routes': routes, 'paid_signins': list(ROUTES), 'limit_enforced': False}


def resolve_agent(role, *, roles=None):
    """The agent a role names for a tab Tether starts itself: 'last' becomes Claude. 'auto' and 'none' stay."""
    agent = (roles or read()['roles'])[role]['agent']
    return LAST_FALLBACK if agent == 'last' else agent


def is_paid(agent, signin):
    return (agent, signin) in PAID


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
    if agent in ('auto', 'last', 'none'):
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
    if model == 'auto':
        if effort not in ('auto', *codex_level.EFFORTS):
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
    if agent not in AGENTS[role]:
        raise RoleError(400, 'Antigravity reviews and advises after the next update.' if agent == 'antigravity'
                        else 'That agent cannot do this job.')
    if not isinstance(choice['paid'], bool):
        raise RoleError(400, 'Paid must be on or off.')
    if signin != 'auto' and signin not in SIGNINS.get(agent, ()):
        raise RoleError(400, 'That sign-in does not belong to this agent.')
    if role == 'background' and (signin != 'auto' or choice['paid']):
        raise RoleError(400, 'Background jobs use the agent’s own sign-in.')
    if role in OWN:
        _check_model(agent, signin, choice['model'], choice['effort'])


def raises_spend(role, choice, *, current=None):
    """True when the write turns paid on for a role."""
    current = current or read()
    return choice.get('paid') is True and current['roles'][role]['paid'] is not True


def route_raises_spend(route, limit, usd, *, current=None):
    """True when the write turns a limit off or raises its amount."""
    old = (current or read())['routes'][route]
    return (old['limit'] and not limit) or (limit and usd > old['usd'])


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
        elif role == 'lane':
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
                settings['main' if role == 'advisor' else 'second'] = {
                    key: choice[key] for key in ('agent', 'model', 'effort')}
                try:
                    autonomy._save_advisor({'main': settings['main'], 'second': settings['second']})
                except advisor.LevelError as error:
                    raise RoleError(error.status, str(error)) from None
        elif role in TIERS:
            with autonomy._SETTINGS_LOCK:
                reviewers = copy.deepcopy(autonomy.read_reviewers())
                reviewers[role] = {key: choice[key] for key in ('agent', 'model', 'effort')}
                try:
                    autonomy._save_reviewers(reviewers)
                except (autonomy.LevelError, advisor.LevelError) as error:
                    raise RoleError(error.status, str(error)) from None
        stored = _stored()
        extra = {'agent': choice['agent'], 'signin': choice['signin'], 'paid': choice['paid']}
        if role in OWN:
            extra.update(model=choice['model'], effort=choice['effort'])
        stored['roles'][role] = extra
        _write(stored)
        after = read()['roles'][role]
    if before != after:
        audit.record('setting.roles', f'Role {role} changed', old=_value(before), new=_value(after))
    return after


def set_route(route, limit, usd):
    if route not in ROUTES:
        raise RoleError(404, 'There is no such paid sign-in.')
    if not isinstance(limit, bool) or not _usd(usd):
        raise RoleError(400, f'Set the limit on or off and an amount from $1 to ${MAX_USD:.0f}.')
    with _LOCK:
        before = read()['routes'][route]
        stored = _stored()
        stored['routes'][route] = {'limit': limit, 'usd': float(usd)}
        _write(stored)
        after = read()['routes'][route]
    if before != after:
        audit.record('setting.roles', f'Daily limit for {route} changed',
                     old=f'{"on" if before["limit"] else "off"} · ${before["usd"]:g}',
                     new=f'{"on" if after["limit"] else "off"} · ${after["usd"]:g}')
    return after


# ---- HTTP ----

def handles(path_):
    return path_.split('?', 1)[0] == PATH


def get(handler):
    handler.respond(200, read())


def post(handler):
    """{role, choice} saves a role. {route, limit, usd} saves a daily limit. Turning paid on, turning a limit off or
    raising it needs a passkey approval: an agent cannot raise what Tether spends."""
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
            if raises_spend(role, choice):
                approval.require(handler, 'spend-raise', payload, body.get('approval'))
            set_role(role, choice)
        elif set(payload) == {'route', 'limit', 'usd'}:
            route, limit, usd = payload['route'], payload['limit'], payload['usd']
            if route not in ROUTES:
                raise RoleError(404, 'There is no such paid sign-in.')
            if not isinstance(limit, bool) or not _usd(usd):
                raise RoleError(400, f'Set the limit on or off and an amount from $1 to ${MAX_USD:.0f}.')
            if route_raises_spend(route, limit, usd):
                approval.require(handler, 'spend-raise', payload, body.get('approval'))
            set_route(route, limit, usd)
        else:
            raise RoleError(400, 'Send a role and its choice, or a paid sign-in and its limit.')
        handler.respond(200, read())
    except approval.ApprovalError as exc:
        approval.error(handler, exc)
    except RoleError as exc:
        handler.respond(exc.status, {'error': str(exc)})
    except ValueError as exc:
        handler.respond(400, {'error': str(exc)})
    except OSError:
        handler.respond(500, {'error': 'Tether could not save the roles.'})

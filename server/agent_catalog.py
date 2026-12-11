"""One capability catalog for every agent: agent -> sign-ins -> models -> efforts (B1203 phase 2a).

Each adapter reports what it has. No plan rules live here: a model is listed when the agent lists it for that
sign-in, and it is used up when the agent's own quota report says so. Rows have one shape for every agent:

    {id, name, installed, signins: [{id, name, paid, current, status, hint, account, used_up_until, loading,
                                     default_model, models: [{id, name, efforts, launch, access, used_up_until}]}]}

status: ready, signed-out, not-set-up or used-up. access: ok, no-access, checking or error.
launch maps each effort to the ID that the agent takes ('' when the model has no effort choice).
"""
from datetime import datetime
import json
import re
import shutil
import time

import accounts
import antigravity
import antigravity_models
import antigravity_provider
import codex_provider
import model_catalog
import paths


PATH = '/mobile/api/agent-catalog'
AGENTS = ('claude', 'codex', 'antigravity')
NAMES = {'claude': 'Claude Code', 'codex': 'Codex', 'antigravity': 'Antigravity'}
# Agy model IDs carry the effort: "gemini-4-neon-high" is labelled "Gemini 4 Neon (High)".
_AGY_LABEL = re.compile(r'(.+?) \((Low|Medium|High|XHigh|Max)\)')
_EFFORT_ORDER = ('low', 'medium', 'high', 'xhigh', 'max', 'ultra')


def handles(path):
    return path.split('?', 1)[0] == PATH


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and value == value else None


# Usage windows that cover the whole account: Claude's session and all-models week, Codex's 5 h, week and other
# durations (period None). Claude also reports windows for one model ("7d Fable", scope 'model'): such a window
# limits that model only, never the sign-in.
ACCOUNT_PERIODS = (None, 'session', 'five_hour', 'weekly')
_SCOPE = re.compile(r'\(([^()]+)\)\s*$')


def _names_model(scope, name):
    return isinstance(name, str) and (name == scope or name.startswith(scope + ' '))


def _model_scope(window):
    """The model a window is limited to, or None. Reports since B1224 say the scope kind; an older report has only
    the name, where a "(Name)" suffix outside the account periods meant a model."""
    name = window.get('name')
    if not isinstance(name, str) or window.get('scope', 'model') != 'model' or (
            'scope' not in window and window.get('period') in ACCOUNT_PERIODS):
        return None
    scope = _SCOPE.search(name)
    return scope[1] if scope else None


def _used_up_until(windows, now, *, model=None):
    """The latest reset among windows that are full now, or None. model None: every window not limited to one
    model. That is the account-wide ones, a surface-scoped one, and one of an unknown kind: Tether cannot tell that
    such a window spares the launch, so it fails closed (B1224 item 2). A model name: the windows scoped to that
    model ("Fable" covers "Fable 5.2"). A full window without a future reset is not counted: an old report must not
    hold a sign-in as used up."""
    until = None
    for window in windows or []:
        if not isinstance(window, dict):
            continue
        scoped_to = _model_scope(window)
        if (scoped_to is not None) if model is None else (scoped_to is None or not _names_model(scoped_to, model)):
            continue
        percent, reset = _number(window.get('percent')), _number(window.get('resets_at'))
        if percent is not None and percent >= 100 and reset is not None and reset > now:
            until = max(until or reset, reset)
    return until


def _ordered(efforts):
    return sorted(efforts, key=lambda effort: _EFFORT_ORDER.index(effort) if effort in _EFFORT_ORDER else 99)


def group_agy(rows):
    """Group agy rows into models with efforts. "Gemini 4 Neon (High)" and "(Low)" become one model whose launch
    maps high and low to their IDs. A row whose ID or label does not fit stays a model of its own without an
    effort choice; so does every row of a group where one effort would map to two IDs."""
    groups, order = {}, []
    for row in rows:
        match = _AGY_LABEL.fullmatch(row['label'])
        if match:
            effort = match[2].lower()
            base = row['id'][:-len(effort) - 1] if row['id'].endswith('-' + effort) else row['id']
            key, name = (base, match[1]), match[1]
        else:
            effort, key, name = '', (row['id'], row['label']), row['label']
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append((effort, row['id'], name))
    models = []
    for key in order:
        members = groups[key]
        efforts = [effort for effort, _, _ in members]
        if len(members) > 1 and ('' in efforts or len(set(efforts)) != len(efforts)):
            models.extend({'id': model_id, 'name': row_name, 'efforts': [], 'launch': {'': model_id}}
                          for _, model_id, row_name in members)
            continue
        if len(members) == 1 and members[0][0] == '':
            models.append({'id': members[0][1], 'name': members[0][2], 'efforts': [], 'launch': {'': members[0][1]}})
            continue
        # The model ID is the agy ID without its effort, the same on every sign-in that lists the model.
        launch = {effort: model_id for effort, model_id, _ in members}
        models.append({'id': key[0], 'name': key[1], 'efforts': _ordered(launch), 'launch': launch})
    return models


def _signin(signin_id, name, *, paid, current, status, hint=None, account=None, used_up_until=None,
            loading=False, error=None, default_model=None, models=()):
    return {'id': signin_id, 'name': name, 'paid': paid, 'current': current, 'status': status, 'hint': hint,
            'account': account, 'used_up_until': used_up_until, 'loading': loading, 'error': error,
            'default_model': default_model, 'models': list(models)}


def _model(model_id, name, efforts, *, launch=None, access='ok', used_up_until=None):
    return {'id': model_id, 'name': name, 'efforts': list(efforts),
            'launch': launch if launch is not None else {effort: model_id for effort in efforts} or {'': model_id},
            'access': access, 'used_up_until': used_up_until}


def _status(account, used_up):
    return 'signed-out' if not account else 'used-up' if used_up else 'ready'


def claude(usage, now):
    catalog = model_catalog.claude()
    account = accounts.claude()
    windows = ((usage or {}).get('claude') or {}).get('windows')
    until = _used_up_until(windows, now)

    def model_until(name):
        found = [value for value in (until, _used_up_until(windows, now, model=name)) if value is not None]
        return max(found) if found else None

    # The model ID is the slug that the advisor and reviewer stores keep; launch holds the alias Claude Code takes.
    models = [_model(row['slug'], row['name'], row['efforts'], access=row.get('access', 'ok'),
                     used_up_until=model_until(row['name']),
                     launch={effort: row['launch'] for effort in row['efforts']} or {'': row['launch']})
              for row in catalog['models']]
    latest = (catalog.get('latest') or {}).get('slug')
    return {'id': 'claude', 'name': NAMES['claude'], 'installed': shutil.which('claude') is not None, 'signins': [
        _signin('plan', 'Claude account', paid=False, current=True, status=_status(account, until),
                hint=None if account else 'Sign in to Claude Code in Plan usage.',
                account=account, used_up_until=until, default_model=latest, models=models)]}


def codex(usage, now):
    catalog = model_catalog.codex()
    account = accounts.codex()
    until = _used_up_until(((usage or {}).get('codex') or {}).get('windows'), now)
    chosen = codex_provider.chosen()
    plan_models = [_model(row['slug'], row['name'], row['efforts'], used_up_until=until) for row in catalog['models']]
    ready, hint, model = codex_provider.readiness()
    same = next((row for row in catalog['models'] if row['slug'] == model), {})
    foundry_models = [_model(model, same.get('name', model), same.get('efforts', []))] if ready and model else []
    latest = (catalog.get('latest') or {}).get('launch')
    return {'id': 'codex', 'name': NAMES['codex'], 'installed': shutil.which('codex') is not None, 'signins': [
        _signin('plan', 'ChatGPT plan', paid=False, current=chosen == 'plan', status=_status(account, until),
                hint=None if account else 'Sign in to Codex in Plan usage.', account=account,
                used_up_until=until, default_model=latest, models=plan_models),
        _signin('foundry', 'Azure Foundry', paid=True, current=chosen == 'foundry',
                status='ready' if ready and model else 'not-set-up',
                hint=hint or (None if model else 'The Foundry profile names no model.'),
                default_model=model if ready else None, models=foundry_models)]}


def _agy_quota(now):
    """{label: reset epoch} for agy quota windows that are empty now, from the newest consumer report."""
    empty = {}
    for label, quota in (antigravity.account_quota().get('quota') or {}).items():
        if not isinstance(quota, dict):
            continue
        fraction, reset = _number(quota.get('remaining_fraction')), quota.get('reset_time')
        try:
            reset = datetime.fromisoformat(reset.replace('Z', '+00:00')).timestamp() if isinstance(reset, str) \
                else _number(reset)
        except (ValueError, OverflowError, OSError):
            reset = None
        if fraction is not None and fraction <= 0 and reset is not None and reset > now:
            empty[label] = reset
    return empty


def _agy_models(credential, empty=None):
    rows, loading = antigravity_models.state(credential)
    error = None
    if not rows and not loading:
        source = antigravity_models._source(credential)
        if source is not None:
            error = antigravity_models._failed.get(source[0])
    models = []
    for model in group_agy(rows):
        until = None
        for label, reset in (empty or {}).items():
            # A quota window can name one model; match it against every ID of this model and its name.
            names = ' '.join([model['name'], *model['launch'].values()])
            if antigravity.window_active(label, names):
                until = max(until or reset, reset)
        models.append(_model(model['id'], model['name'], model['efforts'], launch=model['launch'],
                             used_up_until=until))
    return models, loading, error


def _google_email():
    try:
        token = json.loads((paths.HOME / '.gemini/antigravity-cli/antigravity-oauth-token').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    email = token.get('id_token_email') if isinstance(token, dict) else None
    return email.strip() if isinstance(email, str) and email.strip() else None


def antigravity_agent(now):
    status = antigravity_provider.status()
    installed = status['agy_installed']
    current = None if status['provider'] == 'google' else antigravity_provider.GEMINI_KEY
    email = _google_email()
    signins = []
    if installed and email:
        models, loading, error = _agy_models(None, _agy_quota(now))
        open_models = [model for model in models if model['used_up_until'] is None]
        until = None if open_models or not models else min(model['used_up_until'] for model in models)
        default_model = open_models[0]['id'] if open_models else (models[0]['id'] if models else None)
        google = dict(status='used-up' if until else 'ready', account={'email': email, 'plan': None},
                      used_up_until=until, loading=loading, error=error, default_model=default_model, models=models)
    else:
        google = dict(status='signed-out', hint='Sign in to Antigravity in Plan usage.' if installed else None)
    signins.append(_signin('google', 'Google account', paid=False, current=current is None, **google))
    if installed and status['key_set']:
        models, loading, error = _agy_models(antigravity_provider.GEMINI_KEY)
        key = dict(status='ready', loading=loading, error=error,
                   default_model=models[0]['id'] if models else None, models=models, hint=status['hint'])
    else:
        key = dict(status='not-set-up', hint='No Gemini API key is saved.' if installed else None)
    signins.append(_signin(antigravity_provider.GEMINI_KEY, 'Gemini API key', paid=True,
                           current=current == antigravity_provider.GEMINI_KEY, **key))
    if installed and antigravity_provider.vertex_ready():
        models, loading, error = _agy_models(antigravity_provider.VERTEX)
        vertex = dict(status='ready', loading=loading, error=error,
                      default_model=models[0]['id'] if models else None, models=models)
    else:
        vertex = dict(status='not-set-up', hint=antigravity_provider.VERTEX_MISSING if installed else None)
    signins.append(_signin(antigravity_provider.VERTEX, 'Vertex AI', paid=True, current=False, **vertex))
    if not installed:
        for signin in signins:
            signin.update(status='not-set-up', hint='Antigravity (agy) is not installed on the server.')
    return {'id': 'antigravity', 'name': NAMES['antigravity'], 'installed': installed, 'signins': signins}


def recheck():
    """Refresh model access probes for Claude/Codex and model lists for Antigravity."""
    model_catalog.recheck()
    antigravity_models.recheck('all')


def post(handler, usage_fn):
    try:
        size = int(handler.headers.get('Content-Length', '0') or 0)
        if not 0 < size <= 1024:
            handler.respond(413, {'error': 'Invalid request.'})
            return
        body = json.loads(handler.rfile.read(size))
    except (ValueError, UnicodeError):
        handler.respond(400, {'error': 'Invalid request.'})
        return
    if not isinstance(body, dict) or body.get('action') != 'recheck':
        handler.respond(400, {'error': 'Send {"action": "recheck"}.'})
        return
    recheck()
    handler.respond(200, build(usage_fn()))


def build(usage=None, now=None):
    """The whole catalog. Slow parts run elsewhere: model lists come from caches and refresh in the background;
    only the Vertex setup check starts a short subprocess."""
    now = time.time() if now is None else now
    return {'agents': [claude(usage, now), codex(usage, now), antigravity_agent(now)], 'at': now}

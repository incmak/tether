"""Agent optimization choices, their API, and their compiled launch settings."""
from datetime import datetime, timezone
import json
import os
import re
import tempfile
import threading

import paths

PATH = '/mobile/api/optimizations'
VERSION = 1
AGENTS = ('claude', 'codex')
ABOVE_HIGH = ('xhigh', 'max', 'ultra')
# The effort a new tab starts at when its start gives none (Mak, 2026-12-09: medium for feature work with a clear scope
# and side jobs; delegate.REVIEW_EFFORT for reviewers). One line to change. A start with its own effort keeps it.
DEFAULT_EFFORT = 'medium'
EFFORT_ORDER = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra')
EFFORT_RULE = ('Effort: medium for feature work with a clear scope and for side jobs, high for bug fixes and all '
               'reviews, xhigh or max when a review or task requires it (say why).')
SWITCHABLE = ('launch', 'server')
SIMPLE_AND_RIGHT = 'simple-and-right'
# Mak, 2026-12-14: every new tab gets these lines unless the switch is off.
SIMPLE_AND_RIGHT_LINES = (
    'Make it as simple as possible, but not simpler. Prefer the smallest change that fully solves the problem; '
    'do not add layers, options or abstractions the task does not need.',
    'Aim for the best result, not the quickest: find the real cause and verify it.')
AMBITION = 'ambition'
# B1467, B1468, B1466 (2026-12-14): every new tab gets these lines unless the switch is off.
AMBITION_LINES = (
    'Go deeper, not bigger: before non-trivial work, name in one short block what a top expert would do, '
    'the rawest data to start from, the methods and tools, and what outside check besides you and the user proves it right.',
    'For product, writing or growth work, restate the job as a verb, not a deliverable, and run the fields it needs '
    'as concrete jobs, never role play; consider an advisor or helper tab when an outside field helps.',
    'State a measurable target before you start when the item has none, and check it before done.')
_LOCK = threading.Lock()

MEASURED = {
    'All claude.ai connectors': 2364,
    'claude.ai Google Drive': 740,
    'scrut': 133,
    'cloudflare': 6,
    'posthog': 4,
}
MEASURED_ON = '2026-12-07'

RULE_DESCRIPTION = 'This rule lives in AGENTS.md. Agents read it there. Tether shows it here but cannot switch it.'
GATE_DESCRIPTION = 'The master switch never changes this gate. Change it on its own settings page.'


def _item(id, agent, name, mechanism, key, value, *, default_on=True, measured_tokens=None):
    return dict(id=id, agent=agent, name=name, mechanism=mechanism, key=key, value=value,
                default_on=default_on, measured_tokens=measured_tokens)


def _metric(id, label, unit):
    return dict(id=id, label=label, unit=unit, better='lower', kind='measured')


def _optimization(id, name, kind, summary, description, *, source=None, settings_group=None,
                  not_covered=(), items=(), metrics=(), takes_effect=None):
    return dict(id=id, name=name, kind=kind, summary=summary, description=description, source=source,
                settings_group=settings_group, not_covered=list(not_covered), items=items, metrics=metrics,
                default_on=True, takes_effect=takes_effect or {'launch': 'new-tabs', 'server': 'live'}.get(kind))


def _group(id, name, about, *optimizations, switchable=True, credit=None):
    return dict(id=id, name=name, about=about, switchable=switchable, credit=credit, optimizations=optimizations)


CATALOG = (
    _group('context', 'Lean Context', 'Context and memory: keep every turn small.',
           _optimization(
               'early-trim', 'Early Trim', 'launch',
               'Compact the conversation at 200K tokens, not near the model limit.',
               'Each turn resends the whole conversation. A long tab pays for its full history on every turn. '
               'Early Trim compacts at 200K tokens, so long tabs cost less per turn. The tab keeps a summary of '
               'the earlier work.',
               not_covered=('Tabs that are already open keep their old limit until they restart.',
                            'A tab that you start with your own --settings or --autocompact keeps your value.'),
               items=(_item('claude-trim', 'claude', 'Claude Code compacts at 200K',
                            '--settings {"autoCompactWindow": 200000}', 'autoCompactWindow', 200000),
                      _item('codex-trim', 'codex', 'Codex compacts at 200K',
                            '-c model_auto_compact_token_limit=200000', 'model_auto_compact_token_limit', 200000)),
               metrics=(_metric('claude-context', 'Average context per Claude turn', 'tokens'),
                        _metric('codex-context', 'Average context per Codex turn', 'tokens'),
                        _metric('claude-over-200k', 'Claude turns above 200K', 'percent')))),
    _group('effort', 'Right-size', 'Models and effort: no more thinking than the job needs.',
           _optimization(
               'effort-ceiling', 'Effort by Job', 'launch',
               f'New tabs start at {DEFAULT_EFFORT} effort. Reviewers start at high. A start that asks for more gets it.',
               EFFORT_RULE + ' Extra high and max think much longer for each answer. Effort by Job sets only the '
               'level a tab starts at. It never blocks a higher level.',
               not_covered=('A start with its own effort keeps it: --effort for Claude Code, model_reasoning_effort '
                            'for Codex. Reviewer tabs start at high.',
                            'Inside a tab, /effort in Claude Code and the model picker in Codex change the level.'),
               items=(_item('claude-effort-cap', 'claude', f'Claude Code starts at {DEFAULT_EFFORT}',
                            f'--settings {{"effortLevel": "{DEFAULT_EFFORT}"}}', 'effortLevel', DEFAULT_EFFORT),
                      _item('codex-effort-cap', 'codex', f'Codex starts at {DEFAULT_EFFORT} when its config sets more',
                            f'-c model_reasoning_effort="{DEFAULT_EFFORT}"', 'effort_cap', DEFAULT_EFFORT),
                      _item('codex-plan-effort-cap', 'codex',
                            f'Codex Plan mode starts at {DEFAULT_EFFORT} when its config sets more',
                            f'-c plan_mode_reasoning_effort="{DEFAULT_EFFORT}"', 'plan_effort_cap', DEFAULT_EFFORT)),
               metrics=(_metric('claude-above-high', 'Claude turns above high effort', 'percent'),
                        _metric('codex-above-high', 'Codex turns above high effort', 'percent'))),
           _optimization(
               SIMPLE_AND_RIGHT, 'Simple and Right', 'server',
               'Every new tab is told to keep the work simple and to aim for the best result.',
               'Agents tend to build more than the job needs. Each new tab, in every project, starts with these '
               'lines: ' + ' '.join(SIMPLE_AND_RIGHT_LINES),
               not_covered=('Tabs that are already open keep their start text.',),
               takes_effect='new-tabs'),
           _optimization(
               AMBITION, 'Ambition', 'server',
               'Every new tab plans deeper work, frames product jobs as verbs with real fields, and sets a target.',
               'Helps agents go deeper without building more. Each new tab, in every project, starts with these '
               'lines: ' + ' '.join(AMBITION_LINES),
               not_covered=('Tabs that are already open keep their start text.',),
               takes_effect='new-tabs'),
           _optimization(
               'model-by-job', 'Model by Job', 'rule',
               'Opus does the work and Claude reviews at high effort. Sonnet does small side jobs. Fable only on request.',
               RULE_DESCRIPTION, source='AGENTS.md › Cost rules')),
    _group('tools', 'Light Toolbelt', 'Tools and connectors: carry only the tools agents use.',
           _optimization(
               'unplug-unused', 'Unplug the Unused', 'launch',
               'Switch off connectors that agents do not call.',
               'Each connector adds its tool names to every turn. Claude Code loads the full tool details only when '
               'an agent needs them, so the saving is small. Switch a connector off only when no agent here uses it.',
               not_covered=('A tab without a connector cannot call it. Switch the connector back on and start a new tab.',
                            'Connectors that you add later show here after the next scan.')),
           _optimization(
               'helper-calls', 'Lean Helper Calls', 'builtin',
               "Tether's own quick Claude calls start without claude.ai connectors.",
               'Tab names, tab briefs, pane icons, live mode and probes run short Claude Code calls with '
               'ENABLE_CLAUDEAI_MCP_SERVERS=false. This is built in. Switching it off would only add cost.',
               source='Tether server')),
    _group('waits', 'Quiet Wake', 'Waiting and wake-ups: wake agents and you only when something happens.',
           _optimization(
               'quiet-test-tabs', 'Quiet Test Tabs', 'server',
               'Test tabs report to the tab that started them, never to you.',
               'A test tab runs checks for another agent. Its replies go to that agent. You get no push, no Needs you '
               'and no call from it.', source='B1164'),
           _optimization(
               'quiet-autoblock', 'No Ping for Blocked Prompts', 'builtin',
               'No ping when auto mode blocks a permission prompt by itself.',
               "Claude Code's auto mode can deny a tool call without you. Tether waits a moment and sends no ping for "
               'that prompt. This is a fix for false pings, so it has no switch.', source='B1125'),
           _optimization(
               'event-watches', 'Event-only Watches', 'rule',
               'Agents wait with tether watch, which wakes them only on events, not with a polling Monitor.',
               "On 7 Dec a 30-minute Monitor woke one tab about 25 times with nothing new. Tether's project text tells "
               'agents to use tether watch for long waits. Tether shows the rule here but cannot switch it yet.',
               source='Tether project text › Watchers')),
    _group('tabs', 'Tab Recycling', 'Tabs and reviews: reuse helpers instead of starting new ones.',
           _optimization(
               'reuse-test-tabs', 'Reuse Test Tabs', 'server',
               'start --test sends the task to your idle test tab instead of a new one.',
               'Each new tab loads its whole start context again. In the 7 days before this change, agents started 125 '
               'test tabs.', source='B1149'),
           _optimization(
               'keep-helpers-open', 'Keep Reviewers Warm', 'server',
               'Linked reviewers and advisors stay open 3 hours, and while a review waits on you.',
               'A warm reviewer keeps its context, so the next review does not start from zero. In the 7 days before '
               'this change, agents started 316 reviewer tabs.', source='B1148'),
           _optimization(
               'review-round-cap', 'Review Round Cap', 'rule',
               'One review round for a normal fix, at most 3 for a risky one.',
               RULE_DESCRIPTION, source='AGENTS.md › Cost rules'),
           _optimization(
               'private-tmux', 'Private tmux for Probes', 'rule',
               'Live probes start agents in a private tmux server and close their whole process tree.',
               'A probe that only killed its tmux server left Codex daemons running (B632). The rule lives in '
               'AGENTS.md. Tether shows it here but cannot switch it.', source='AGENTS.md')),
    _group('proof', 'Proof Before Push', 'Verification and quality gates: show the work before it ships.',
           _optimization(
               'verified-stamps', 'Verified Stamps', 'safety',
               'Every commit and deploy says how it was checked. The commit gate reads the Verified line.',
               'Each commit message and deploy record ends with a Verified line that names the tests, screenshots and '
               'review. ' + GATE_DESCRIPTION, source='B189 · Commit gate', settings_group='gates'),
           _optimization(
               'review-gate', 'Exact-hash Review Gate', 'safety',
               'A push to main, a deploy or an auto-merge needs the hash that every live reviewer approved.',
               'An approval counts only for the commit it names. The master switch never changes this gate. '
               'It has no off switch.', source='review_gate.py'),
           _optimization(
               'auto-merge', 'Approved-only Auto-merge', 'safety',
               'Auto-merge needs the exact approved commit and a clean tree.',
               GATE_DESCRIPTION, source='Auto-merge', settings_group='gates'),
           _optimization(
               'screenshot-proof', 'Screenshot Proof', 'rule',
               'A UI commit shows screenshots at 320 px and 1280 px from the real built UI.',
               'This rule lives in AGENTS.md and the verify skill. Tether shows it here but cannot switch it.',
               source='AGENTS.md · verify skill'),
           _optimization(
               'no-flaky-tests', 'No Flaky Tests', 'rule',
               'A test that passes once and fails once is a failure. Fix the cause; never add a sleep or a retry.',
               'This rule lives in AGENTS.md. Tether shows it here but cannot switch it.',
               source='AGENTS.md › Flaky tests'),
           _optimization(
               'reliability-checklist', 'Reliability Checklist', 'rule',
               'Agents run the checklist before a review. Each incident adds a row.',
               'This rule lives in scripts/checklist.py and AGENTS.md. Tether shows it here but cannot switch it.',
               source='scripts/checklist.py'),
           switchable=False,
           credit='From the post How the Claude Code Team Thinks About Verification (Addy Osmani, 16 Nov 2026), '
                  'which Mak shared on 17 Nov.'),
)
_GROUPS = {group['id']: group for group in CATALOG}
_OPTIMIZATIONS = {opt['id']: (group, opt) for group in CATALOG for opt in group['optimizations']}
_BUCKET = {'group': 'groups', 'optimization': 'optimizations', 'item': 'items'}


def _object(value):
    return value if isinstance(value, dict) else {}


def read_json(path):
    try:
        return _object(json.loads(path.read_text(encoding='utf-8')))
    except (OSError, ValueError, RecursionError):
        return {}


def stage_json(path, data):
    """Prepare a mode-0600 file on the same filesystem, ready to replace path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(data, handle, separators=(',', ':'), ensure_ascii=True)
    except BaseException:
        os.unlink(temp)
        raise
    return path.with_name(os.path.basename(temp))


def write_json(path, data):
    temp = stage_json(path, data)
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def iso_now():
    return datetime.now(timezone.utc).isoformat()


def parse_time(value):
    try:
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return stamp if stamp.tzinfo is not None else None
    except (AttributeError, ValueError):
        return None


def _state_file():
    return paths.CONFIG / 'optimizations.json'


def _launch_file():
    return paths.CONFIG / 'optimizations-launch.json'


def _state():
    state = read_json(_state_file())
    changes = state.get('changes')
    if (type(state.get('version')) is not int or state['version'] != VERSION
            or not parse_time(state.get('created')) or not isinstance(changes, list)
            or ('master' in state and type(state['master']) is not bool)
            or any(not isinstance(state.get(bucket), dict)
                   or any(type(on) is not bool for on in state[bucket].values()) for bucket in _BUCKET.values())):
        return dict(version=VERSION, groups={}, optimizations={}, items={}, created=None, changes=[])
    return state


def _own(state, target, id=None, default=True):
    if target == 'master':
        return state.get('master', default)
    return state[_BUCKET[target]].get(id, default)


def _effective(state, group, opt):
    return (opt['kind'] not in SWITCHABLE
            or (_own(state, 'master') and _own(state, 'group', group['id'])
                and _own(state, 'optimization', opt['id'], opt['default_on'])))


def enabled(id):
    """Read a live server switch. Unreadable state uses the catalog default."""
    group, opt = _OPTIMIZATIONS[id]
    try:
        return _effective(_state(), group, opt)
    except Exception:
        return opt['default_on']


def _items(opt, inventory):
    if opt['id'] != 'unplug-unused':
        return opt['items']
    items = []
    for agent in AGENTS:
        names = inventory.get(agent)
        for name in names if isinstance(names, list) else ():
            if not isinstance(name, str):
                continue
            if agent == 'claude':
                key, value = 'deniedMcpServers', {'serverName': name}
                mechanism = '--settings ' + json.dumps({key: [value]}, ensure_ascii=False)
            else:
                key, value = f'mcp_servers.{name}.enabled', False
                mechanism = '-c ' + key + '=false'
            items.append(_item(f'connector:{agent}:{name}', agent, name, mechanism, key, value,
                               default_on=False, measured_tokens=MEASURED.get(name) if agent == 'claude' else None))
    return items


def _compile(state, inventory):
    claude = dict(settings={}, applied=[])
    codex = dict(config=[], effort_cap=None, plan_effort_cap=None, applied=[])
    for group, opt in _OPTIMIZATIONS.values():
        if opt['kind'] != 'launch' or not _effective(state, group, opt):
            continue
        for item in _items(opt, inventory):
            if not _own(state, 'item', item['id'], item['default_on']):
                continue
            key, value = item['key'], item['value']
            if item['agent'] == 'claude':
                claude['applied'].append(item['id'])
                if key == 'deniedMcpServers':
                    claude['settings'].setdefault(key, []).append(value)
                else:
                    claude['settings'][key] = value
            else:
                codex['applied'].append(item['id'])
                if key in ('effort_cap', 'plan_effort_cap'):
                    codex[key] = value
                else:
                    codex['config'].append([key, value])
    return dict(version=VERSION, claude=claude, codex=codex)


def compile_launch():
    """Server start and every POST. The first start also records `created`: the defaults take effect from then, so the
    results compare the days before it with the days after it (review B1184 round 1)."""
    import optimizations_metrics
    with _LOCK:
        if not _state_file().exists():
            write_json(_state_file(), dict(version=VERSION, created=iso_now(), changes=[], groups={}, optimizations={},
                                           items={}))
        write_json(_launch_file(), _compile(_state(), _object(optimizations_metrics.snapshot().get('inventory'))))


SERVER_NAME = re.compile(r'[A-Za-z0-9_-]+')


def _codex_layers(options):
    """The user config.toml and the -p profile file that this Codex launch loads (Codex 0.172.0 reads a profile from
    $CODEX_HOME/NAME.config.toml, as project_launch._instruction_config does). None when a file is unreadable."""
    from project_launch import _option, _toml

    if '--ignore-user-config' in options:
        return {}, {}
    home = paths.codex_mcp_path().parent
    user = _toml(home / 'config.toml')
    name = (_option(options, '-p', '--profile') or [''])[-1]
    if not name:
        return user, {}
    if not SERVER_NAME.fullmatch(name):
        return None, None
    return user, _toml(home / f'{name}.config.toml')


def _codex_args(compiled, args):
    from project_launch import _option_locations

    options = args[:args.index('--')] if '--' in args else args
    locations = {}
    for i, prefix in _option_locations(options, '-c', '--config'):
        key, sep, raw = options[i][len(prefix):].partition('=')
        if sep:
            locations[key.strip()] = (i, prefix, raw)
    user, profile = _codex_layers(options)
    readable = user is not None and profile is not None
    # A disabled entry for a server this launch does not define stops Codex at start ("invalid transport in
    # mcp_servers.NAME"), after exec, where no fallback can run. Switch off only servers that its config defines.
    servers = set(_object(user.get('mcp_servers'))) | set(_object(profile.get('mcp_servers'))) if readable else set()

    overrides, applied = [], []
    for key, value in compiled['config']:
        if key in locations:
            continue
        if key.startswith('mcp_servers.'):
            name = key[len('mcp_servers.'):-len('.enabled')]
            if not key.endswith('.enabled') or not SERVER_NAME.fullmatch(name) or name not in servers:
                continue
            item_id = f'connector:codex:{name}'
        elif key == 'model_auto_compact_token_limit':
            item_id = 'codex-trim'
        else:
            continue
        overrides.extend(('-c', f'{key}={json.dumps(value)}'))
        if item_id in compiled['applied']:
            applied.append(item_id)
    caps = (('model_reasoning_effort', 'effort_cap', 'codex-effort-cap'),
            ('plan_mode_reasoning_effort', 'plan_effort_cap', 'codex-plan-effort-cap'))
    for key, cap, item_id in caps:
        limit = compiled[cap]
        if not limit:
            continue
        if key in locations or not readable:
            continue  # An effort on the command line is the start's own choice (B1268). Unreadable config: add nothing.
        # Codex layers: the profile file, then config.toml.
        value = profile[key] if key in profile else user.get(key)
        if not _above(value, limit):
            continue
        overrides.extend(('-c', f'{key}={json.dumps(limit)}'))
        applied.append(item_id)
    return [*overrides, *args], applied


def _above(value, limit):
    return value in EFFORT_ORDER and EFFORT_ORDER.index(value) > EFFORT_ORDER.index(limit)


def optimization_args(agent, args):
    """Read only the compiled optimization choices. Return Claude settings or final Codex arguments."""
    compiled = read_json(_launch_file())
    version = compiled.get('version')
    if type(version) is not int or version != VERSION:
        return None
    entry = compiled.get(agent)
    if not isinstance(entry, dict) or not isinstance(entry.get('applied'), list) or not all(
        isinstance(id, str) for id in entry['applied']
    ):
        return None
    if agent == 'claude':
        if not isinstance(entry.get('settings'), dict):
            return None
        settings = entry['settings']
        applied = list(entry['applied'])
        options = args[:args.index('--')] if '--' in args else args
        for flag, key, item_id in (('--autocompact', 'autoCompactWindow', 'claude-trim'),
                                   ('--effort', 'effortLevel', 'claude-effort-cap')):
            if any(arg.partition('=')[0] == flag for arg in options):
                settings.pop(key, None)
                if item_id in applied:
                    applied.remove(item_id)
        return settings, applied
    pairs = entry.get('config')
    if (not isinstance(pairs, list) or any(not isinstance(pair, list) or len(pair) != 2
            or not isinstance(pair[0], str) or type(pair[1]) not in (int, bool) for pair in pairs)
            or any(cap not in entry or entry[cap] not in (*EFFORT_ORDER, None) for cap in ('effort_cap', 'plan_effort_cap'))):
        return None
    return _codex_args(entry, args)


def log_launch(agent, applied):
    """Launch accounting must never delay or stop a tab on a file error."""
    try:
        from optimizations_metrics import append_launch
        append_launch(dict(at=iso_now(), agent=agent, applied=applied))
    except Exception:
        pass


def _since(state, group, opt):
    if opt['kind'] not in SWITCHABLE:
        return None
    keys = [('master', None), ('group', group['id']), ('optimization', opt['id'])]
    values = {key: _own(state, *key) for key in keys}
    changes = [change for change in map(_object, state['changes'])
               if parse_time(change.get('at')) and type(change.get('on')) is bool
               and (change.get('target'), change.get('id')) in keys]
    # Relevant choices with no retained history keep their saved value. Other choices start at the catalog defaults.
    for change in changes:
        values[change['target'], change.get('id')] = True
    since = state['created'] if all(values.values()) else None
    for change in changes:
        before = all(values.values())
        values[change['target'], change.get('id')] = change['on']
        if not before and all(values.values()):
            since = change['at']
    return since


def _status(state, scan, launches, now):
    import optimizations_metrics as metrics

    inventory = _object(scan.get('inventory'))
    groups = []
    for group in CATALOG:
        rows = []
        for opt in group['optimizations']:
            id = opt['id']
            launch = opt['kind'] == 'launch'
            effective = _effective(state, group, opt)
            since = _since(state, group, opt)
            items = []
            for item in _items(opt, inventory):
                on = _own(state, 'item', item['id'], item['default_on'])
                usage = None
                if id == 'unplug-unused':
                    agent = item['agent']
                    name = re.sub(r'[^A-Za-z0-9_-]', '_', item['name']) if agent == 'claude' else item['name']
                    usage = scan.get('usage', {}).get(agent, {}).get(name, dict(calls_30d=0, sessions_30d=0))
                items.append({**{key: value for key, value in item.items() if key not in ('key', 'value')},
                              'switch': on, 'effective': effective and on, 'usage': usage})
            switch = _own(state, 'optimization', id, opt['default_on']) if opt['kind'] in SWITCHABLE else None
            item_ids = {item['id'] for item in items}
            # Old connector launches still count if the inventory no longer lists those names.
            launch_count = sum(any(item in item_ids or (id == 'unplug-unused' and item.startswith('connector:'))
                                   for item in row['applied']) for row in launches) if launch else None
            rows.append({**opt, 'items': items, 'switch': switch, 'effective': effective, 'since': since,
                         'note': ('Tether has not listed the connectors yet.'
                                  if id == 'unplug-unused' and not items
                                  and any(agent not in inventory for agent in AGENTS) else None),
                         'metrics': metrics.metrics_for(opt, state, summary=scan, since=since, now=now),
                         'launches_7d': launch_count})
        groups.append({**group, 'on': _own(state, 'group', group['id']) if group['switchable'] else True,
                       'optimizations': rows})
    return dict(master=_own(state, 'master'), groups=groups,
                measured_connectors=dict(measured_on=MEASURED_ON, agent_version='Claude Code 2.1.337',
                                         base_tokens=43087, rows=[dict(name=name, tokens=tokens)
                                                                 for name, tokens in MEASURED.items()]),
                # Count only launches that got an optimization: the log also has launches with none (review round 1).
                launches_7d={agent: sum(row['agent'] == agent and bool(row['applied']) for row in launches)
                             for agent in AGENTS},
                scanned_at=scan.get('scanned_at'), scan_error=scan.get('scan_error'))


def handles(path):
    return path == PATH


def get(handler):
    import optimizations_metrics as metrics

    now = datetime.now(timezone.utc)
    handler.respond(200, _status(_state(), metrics.snapshot(), metrics.recent_launches(now), now))


def _choice(body, inventory):
    if not isinstance(body, dict) or type(body.get('on')) is not bool:
        raise ValueError('Invalid request.')
    target, id = body.get('target'), body.get('id')
    if target == 'master' and id is None:
        return target, id, True
    if not isinstance(id, str):
        raise ValueError('Invalid request.')
    if target == 'group' and id in _GROUPS:
        if _GROUPS[id]['switchable']:
            return target, id, True
        raise ValueError('This one has no switch.')
    if target == 'optimization' and id in _OPTIMIZATIONS:
        opt = _OPTIMIZATIONS[id][1]
        if opt['kind'] in SWITCHABLE:
            return target, id, opt['default_on']
        raise ValueError('This one has no switch.')
    if target == 'item':
        for _, opt in _OPTIMIZATIONS.values():
            for item in _items(opt, inventory):
                if item['id'] == id:
                    return target, id, item['default_on']
    raise ValueError('Unknown optimization choice.')


def _save(state, compiled):
    # Prepare both files before publishing either. If publishing the state fails, restore the old compiled bytes.
    launch_path = _launch_file()
    previous = read_json(launch_path)
    launch_tmp = stage_json(launch_path, compiled)
    state_tmp = None
    try:
        state_tmp = stage_json(_state_file(), state)
        os.replace(launch_tmp, launch_path)
        try:
            os.replace(state_tmp, _state_file())
        except OSError:
            if previous:
                write_json(launch_path, previous)
            else:
                launch_path.unlink(missing_ok=True)
            raise
    finally:
        launch_tmp.unlink(missing_ok=True)
        if state_tmp is not None:
            state_tmp.unlink(missing_ok=True)


def post(handler):
    import codex_level
    import optimizations_metrics as metrics

    try:
        try:
            size = int(handler.headers.get('Content-Length', '0') or 0)
        except ValueError:
            size = 0
        if not 0 < size <= 4096:
            handler.close_connection = True
            raise ValueError('Invalid request.')
        encoded = handler.rfile.read(size)
        if len(encoded) != size:
            raise ValueError('Invalid request.')
        body = json.loads(encoded)
        with _LOCK:
            scan = metrics.snapshot()
            inventory = _object(scan.get('inventory'))
            target, id, default = _choice(body, inventory)
            state = _state()
            old, new = _own(state, target, id, default), body['on']
            now = datetime.now(timezone.utc)
            at = now.isoformat()
            state['created'] = state['created'] or at
            if target == 'master':
                state['master'] = new
            else:
                state[_BUCKET[target]][id] = new
            state['changes'] = [*state['changes'][-999:], dict(at=at, target=target, id=id, on=new)]
            _save(state, _compile(state, inventory))
            codex_level._record_setting('setting.optimizations', 'Agent optimizations', old, new)
        handler.respond(200, _status(state, scan, metrics.recent_launches(now), now))
    except (json.JSONDecodeError, UnicodeError, RecursionError):
        handler.respond(400, {'error': 'Invalid request.'})
    except ValueError as exc:
        handler.respond(400, {'error': str(exc)})
    except OSError:
        handler.respond(500, {'error': 'Tether could not save the optimization choice.'})

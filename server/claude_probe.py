"""Ask Claude Code itself what it offers through `claude -p` in SDK mode.

Both are control requests, so no message ever reaches the model (fixtures in fixtures/claude_2.1.339_usage). Hooks are
off, MCP servers are off and the session is not saved.
- initialize -> the exact slash commands and skills for a folder, and the signed-in account.
- get_usage -> the structured plan limits. skip_behaviors leaves out a report that first reads a week of transcripts
  and can take over a minute.
"""
from contextlib import contextmanager
from itertools import islice
import json
import os
import re
from pathlib import Path
import subprocess
import threading
import time

import paths
import plan_usage
import saved_accounts

COMMAND = ['claude', '-p', '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose',
           '--settings', '{"disableAllHooks":true}', '--no-session-persistence',
           '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}']
INIT_TTL = 600  # seconds a folder's command list stays fresh
USAGE_TIMEOUT = 30  # seconds; nearly all of a check is Claude Code starting
_lock = threading.Lock()
_init = {}  # folder -> {'at': time, 'result': dict | None, 'signature': dict, 'thread': Thread | None}
_usage = {'at': 0, 'report': None, 'error': None}  # the last attempt; 'failures' counts failed checks in a row
_usage_lock = threading.Lock()


@contextmanager
def _probe(cwd, timeout, command):
    env = dict(os.environ, ENABLE_CLAUDEAI_MCP_SERVERS='false', CLAUDE_CODE_AUTO_CONNECT_IDE='0')
    env.pop('TMUX', None)
    env.pop('TMUX_PANE', None)
    try:
        process = subprocess.Popen(command, cwd=cwd or None, env=env, text=True,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError as exc:
        raise RuntimeError('Could not start claude: %s' % exc) from exc
    timer = threading.Timer(timeout, process.kill)
    timer.start()
    try:
        yield process
    except (OSError, ValueError) as exc:
        raise RuntimeError('Claude did not answer: %s' % exc) from exc
    finally:
        timer.cancel()
        process.kill()
        process.wait()
        for pipe in (process.stdin, process.stdout):
            try:
                pipe.close()
            except OSError:
                pass


def _send(process, message):
    process.stdin.write(json.dumps(message) + '\n')
    process.stdin.flush()


def _control_request(process, request):
    _send(process, {'type': 'control_request', 'request_id': request['subtype'], 'request': request})


def _messages(process, request):
    while line := process.stdout.readline():
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if isinstance(message, dict):
            yield message
    raise RuntimeError('Claude stopped before it answered %s.' % request)


def _control_response(message, subtype):
    if message.get('type') == 'control_response':
        response = message.get('response') or {}
        if response.get('request_id') == subtype:
            if response.get('subtype') != 'success':
                raise RuntimeError(response.get('error') or 'Claude refused %s.' % subtype)
            return response.get('response') or {}
    return None


def _exchange(process, request):
    subtype = request['subtype']
    _control_request(process, request)
    for message in _messages(process, subtype):
        response = _control_response(message, subtype)
        if response is not None:
            return response


def ask(cwd, requests, timeout, command=COMMAND):
    """Send control requests in order; return {subtype: response}. Raises RuntimeError on failure or timeout."""
    with _probe(cwd, timeout, command) as process:
        return {request['subtype']: _exchange(process, request) for request in requests}


def summarize_init(reply):
    commands = []
    for item in reply.get('commands') or []:
        name = (item.get('name') or '').strip()
        if name:
            commands.append({'name': name, 'description': (item.get('description') or '').strip(), 'hint': (item.get('argumentHint') or '').strip()})
    # The "default" row repeats another row. "overflow" rows sit under "More models" in Claude's own picker.
    models = [{'id': item['resolvedModel'], 'label': item['displayName'], 'efforts': item.get('supportedEffortLevels') or [],
               'more': bool(item.get('overflow'))}
              for item in reply.get('models') or [] if item.get('value') != 'default' and item.get('resolvedModel') and item.get('displayName')]
    account = reply.get('account') or {}
    return {'commands': commands, 'models': models, 'version': reply.get('claude_code_version'),
            'account': {'email': account.get('email'), 'plan': account.get('subscriptionType')}}


def _command_signature(cwd):
    from catalog import json_file, plugin_folder

    bases = [paths.CLAUDE]
    if cwd:
        project = Path(cwd).resolve()
        ancestors = [project, *project.parents]
        root = next((folder for folder in ancestors if (folder / '.git').exists()), project)
        bases.extend(folder / '.claude' for folder in ancestors[:ancestors.index(root) + 1])
    settings = json_file(paths.CLAUDE / 'settings.json')
    enabled = (settings.get('enabledPlugins') or {}).items()
    for key, active in islice(enabled, 32):
        if active:
            folder = plugin_folder(key, limit=32)
            if folder:
                bases.append(folder)

    signature = {}
    for base in bases:
        for kind in ('skills', 'commands'):
            folder = base / kind
            try:
                signature[folder] = folder.stat().st_mtime_ns
                with os.scandir(folder) as children:
                    for child in islice(children, 256):
                        try:
                            signature[child.path] = child.stat().st_mtime_ns
                            if kind == 'skills' and child.is_dir():
                                skill = os.path.join(child.path, 'SKILL.md')
                                signature[skill] = os.stat(skill).st_mtime_ns
                        except OSError:
                            pass
            except OSError:
                pass
    return signature


def _refresh_init(cwd, signature):
    switched = saved_accounts.switched_at('claude')
    try:
        result = summarize_init(ask(cwd, [{'subtype': 'initialize'}], 20)['initialize'])
    except RuntimeError:
        result = None
    with _lock:
        if switched != saved_accounts.switched_at('claude'):
            _init.pop(cwd, None)  # this answer is for the account before the switch
            return
        old = _init.get(cwd)
        if result is None and old and old['signature'] in (signature, None):
            result = old['result']
        _init[cwd] = {'at': time.time(), 'result': result, 'signature': signature, 'thread': None}


def older(version, other):
    """Whether version is before other, both "2.1.358". False when one is not known."""
    a, b = (re.fullmatch(r'(\d+)\.(\d+)\.(\d+)', text or '') for text in (version, other))
    return bool(a and b) and tuple(map(int, a.groups())) < tuple(map(int, b.groups()))


def commands(cwd, wait=6.0, *, refresh=False, version=None):
    """Wait for the first list or a folder change. Refresh an expired list in the background.
    refresh: ask Claude again now; None when that fails. version: the Claude of the tab, so a failed read or a list from an
    older Claude is asked again too."""
    deadline, kept = time.monotonic() + wait, None
    with _lock:
        entry = _init.get(cwd)
        if entry and (refresh or version and not entry['result'] or older((entry['result'] or {}).get('version'), version)):
            entry['signature'] = None
            kept = entry['result'] if refresh else None
    while True:
        signature = _command_signature(cwd)
        with _lock:
            entry = _init.setdefault(cwd, {'at': 0, 'result': None, 'signature': None, 'thread': None})
            matches = entry['signature'] == signature
            if matches and time.time() - entry['at'] < INIT_TTL:
                return entry['result']
            thread = entry['thread']
            if thread is None:
                thread = threading.Thread(target=_refresh_init, args=(cwd, signature), daemon=True)
                entry['thread'] = thread
                thread.start()
            if matches and entry['result'] is not None:
                return entry['result']
        thread.join(max(0, deadline - time.monotonic()))
        with _lock:
            entry = _init.get(cwd)
            if entry and entry['signature'] == signature:
                return None if entry['result'] is kept else entry['result']
        if time.monotonic() >= deadline:
            return None


def _usage_window(row):
    kind = row['kind']
    scope = row.get('scope') or {}
    model = (scope.get('model') or {}).get('display_name')
    scoped = model or (scope.get('surface') or {}).get('display_name')
    if kind == 'session':
        label, name, period = '5h', 'Current session', 'session'
    elif kind == 'weekly_all':
        label, name, period = '7d', 'Current week (all models)', 'weekly'
    elif kind == 'weekly_scoped':
        label = f'7d {scoped}' if scoped else '7d scoped'
        name, period = f'Current week ({scoped})' if scoped else 'Current week', kind
    else:
        name = row['group'].capitalize() + ' limit'
        if scoped:
            name += f' ({scoped})'
        label, period = name, kind
    severity = row.get('severity')
    return {'label': label, 'name': name, 'percent': row['percent'], 'resets_at': plan_usage.epoch(row.get('resets_at')),
            'period': period, 'headline': row.get('is_active') is True,
            'severity': severity if isinstance(severity, str) else None,
            # What the limit covers: one model, one surface, or (None) the whole account. Used-up reads it (B1224).
            'scope': 'model' if model else 'surface' if scoped else None}


def _read_usage():
    """(reply, when Claude Code fetched the figures, version). The time is None when the account has no plan limits."""
    version = '(unknown version)'
    started = time.monotonic()
    with _probe(None, USAGE_TIMEOUT, COMMAND) as process:
        try:
            version = _exchange(process, {'subtype': 'initialize'}).get('claude_code_version') or version
            reply = _exchange(process, {'subtype': 'get_usage', 'skip_behaviors': True})
        except (RuntimeError, OSError) as exc:
            if time.monotonic() - started >= USAGE_TIMEOUT:
                raise RuntimeError(f'Claude Code {version} did not answer the usage check in {USAGE_TIMEOUT} seconds.') from exc
            if 'Unsupported control request' in str(exc):
                raise RuntimeError(f'Claude Code {version} does not support the usage check. Update Claude Code.') from exc
            raise RuntimeError(f'Claude Code {version} failed the usage check: {exc}') from exc
    if reply.get('rate_limits_available') is False:
        return reply, None, version
    # Claude Code can answer from a copy up to about a minute old. as_of is when that copy was fetched.
    breakdown = (reply.get('rate_limits') or {}).get('seven_day_breakdown') or {}
    received_at = time.time()
    return reply, min(plan_usage.epoch(breakdown.get('as_of')) or received_at, received_at), version


def check_usage(max_age):
    """Live Claude limits, at most max_age seconds old. One check at a time; others reuse its result."""
    with _usage_lock:
        switched = saved_accounts.switched_at('claude')
        now = time.time()
        checked_at = _usage['at'] if _usage['at'] >= switched else 0
        failures = _usage.get('failures', 0) if checked_at else 0
        if checked_at and now - checked_at < plan_usage.recheck_after(failures, max_age):
            return dict(_usage)
        report = plan_usage.latest('claude')
        if report is not None and now - report['reported_at'] < max_age:
            return {'at': report['reported_at'], 'report': report, 'error': None}
        error = None
        try:
            reply, fetched_at, version = _read_usage()
            if fetched_at is None:
                # An answer, not a failure: it stays valid for max_age.
                error = f'Claude Code {version} sent no plan usage. Plan limits apply to claude.ai subscriptions only.'
            else:
                limits = (reply.get('rate_limits') or {}).get('limits')
                if not isinstance(limits, list):
                    ending = 'Showing the last reply.' if report is not None else 'No reply yet.'
                    raise RuntimeError('Claude Code could not read plan usage just now. ' + ending)
                windows = plan_usage.headline([_usage_window(row) for row in limits])
                if switched == saved_accounts.switched_at('claude'):
                    new_report = {'windows': windows, 'reported_at': fetched_at, 'source': 'live', 'plan': None,
                                  'session_limit': any(window['period'] == 'session' for window in windows)}
                    plan_usage.save('claude', new_report)
                    report = new_report
            failures = 0
        except (RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            error = str(exc) if isinstance(exc, RuntimeError) else f'The Claude usage check failed: {exc!r}'
            failures += 1
            plan_usage.log_failure('claude', error, failures, time.time() - now)
        if switched == saved_accounts.switched_at('claude'):
            _usage.update(at=time.time(), report=report, error=error, failures=failures)
        return dict(_usage)


def usage_status():
    """Last attempt time and error without waiting for a running check."""
    entry = dict(_usage)
    return entry['at'], entry['error']

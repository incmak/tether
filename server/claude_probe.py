"""Ask Claude Code itself what it offers through `claude -p` in SDK mode.

Claude Code 2.1.339 answers both locally, with no model turn (fixtures in fixtures/claude_2.1.339_usage). If a later
version sends /usage to the model, the check stops at its first assistant message. Hooks are off, MCP servers are off
and the session is not saved.
- initialize -> the exact slash commands and skills for a folder, and the signed-in account.
- /usage -> the structured plan limits from Claude Code's own command.
"""
from contextlib import contextmanager
from itertools import islice
import json
import os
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
_lock = threading.Lock()
_init = {}  # folder -> {'at': time, 'result': dict | None, 'signature': dict, 'thread': Thread | None}
_usage = {'at': 0, 'report': None, 'error': None}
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


def ask(cwd, requests, timeout, command=COMMAND):
    """Send control requests in order; return {subtype: response}. Raises RuntimeError on failure or timeout."""
    replies = {}
    with _probe(cwd, timeout, command) as process:
        for request in requests:
            subtype = request['subtype']
            _control_request(process, request)
            for message in _messages(process, subtype):
                response = _control_response(message, subtype)
                if response is not None:
                    replies[subtype] = response
                    break
    return replies


def summarize_init(reply):
    commands = []
    for item in reply.get('commands') or []:
        name = (item.get('name') or '').strip()
        if name:
            commands.append({'name': name, 'description': (item.get('description') or '').strip(), 'hint': (item.get('argumentHint') or '').strip()})
    account = reply.get('account') or {}
    return {'commands': commands, 'version': reply.get('claude_code_version'),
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
    try:
        result = summarize_init(ask(cwd, [{'subtype': 'initialize'}], 20)['initialize'])
    except RuntimeError:
        result = None
    with _lock:
        old = _init[cwd]
        if result is None and old['signature'] == signature:
            result = old['result']
        _init[cwd] = {'at': time.time(), 'result': result, 'signature': signature, 'thread': None}


def commands(cwd, wait=6.0):
    """Wait for the first list or a folder change. Refresh an expired list in the background."""
    deadline = time.monotonic() + wait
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
            entry = _init[cwd]
            if entry['signature'] == signature:
                return entry['result']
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
    version = 'unknown'
    usage = None
    received_at = None
    with _probe(None, 40, COMMAND) as process:
        _control_request(process, {'subtype': 'initialize'})
        _send(process, {'type': 'user', 'message': {'role': 'user', 'content': '/usage'},
                        'parent_tool_use_id': None, 'session_id': ''})
        for message in _messages(process, '/usage'):
            kind = message.get('type')
            if kind == 'system' and message.get('subtype') == 'init':
                version = message.get('claude_code_version') or version
            elif kind == 'assistant':
                # The /usage answer is the first assistant message, and it carries usage_report (SDKUsageReport).
                # Any other assistant message means this version sent /usage to the model: stop here, so a check
                # never runs further model turns, and report that no plan usage came.
                if 'usage_report' in message:
                    usage, received_at = message['usage_report'], time.time()
                return usage, received_at, version
            elif kind == 'control_response':
                _control_response(message, 'initialize')
            elif kind == 'result':
                if message.get('is_error') or message.get('subtype', 'success') != 'success':
                    raise RuntimeError('Claude did not answer: /usage failed.')
                return usage, received_at, version


def check_usage(max_age):
    """Live Claude limits, at most max_age seconds old. One check at a time; others reuse its result."""
    with _usage_lock:
        switched = saved_accounts.switched_at('claude')
        now = time.time()
        if _usage['at'] and _usage['at'] >= switched and now - _usage['at'] < max_age:
            return dict(_usage)
        report = plan_usage.latest('claude')
        if report is not None and now - report['reported_at'] < max_age:
            return {'at': report['reported_at'], 'report': report, 'error': None}
        error = None
        try:
            reply, received_at, version = _read_usage()
            if received_at is None:
                error = f'Claude Code {version} sent no plan usage. Plan limits apply to claude.ai subscriptions only.'
            else:
                limits = ((reply or {}).get('rate_limits') or {}).get('limits')
                if isinstance(limits, list):
                    windows = plan_usage.headline([_usage_window(row) for row in limits])
                    if switched == saved_accounts.switched_at('claude'):
                        new_report = {'windows': windows, 'reported_at': received_at, 'source': 'live', 'plan': None,
                                      'session_limit': any(window['period'] == 'session' for window in windows)}
                        plan_usage.save('claude', new_report)
                        report = new_report
                else:
                    ending = 'Showing the last reply.' if report is not None else 'No reply yet.'
                    error = 'Claude Code could not read plan usage just now. ' + ending
        except (RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            error = str(exc)
        checked_at = time.time()
        if switched == saved_accounts.switched_at('claude'):
            _usage.update(at=checked_at, report=report, error=error)
        return dict(_usage)


def usage_status():
    """Last attempt time and error without waiting for a running check."""
    entry = dict(_usage)
    return entry['at'], entry['error']

"""Check Claude's question cards and model picker after a version change (B805, B883, B988).

Claude Code redraws its question screen between versions, and the screen parser refuses layouts it does not know
(AGENTS.md). When Tether first sees a new Claude version on a live tab, this opens one throwaway Claude tab (its own
tmux session, pane option @tether_canary), asks the questions in ASKS at 120 and 47 columns, and reads each card
through /mobile/api/chat. With the ask bridge enabled at the start, every ask must be held by the PermissionRequest
hook. The canary checks the hook card against the transcript, submits it through /mobile/api/ask-answer, and checks
that the card clears. With the bridge off, it verifies the native screen card and uses /mobile/api/menu or
/mobile/api/pick. Both paths check the answer in the transcript and wait for Claude to return to idle.
If Claude rejects option previews, the canary verifies the ask without previews and records the case as skipped. After
one rejection, Claude may drop the previews from later asks in the same session without a new rejection (B1196).
At 120 columns it then changes the model and changes it back through /mobile/api/model. The model check at
47 columns is skipped because Claude cuts the Default model name and Tether refuses cut names (B893).

Results: pass, refused (a backlog Inbox item and push, with redacted captures and the flagged changelog lines),
or inconclusive (retried; an item after ATTEMPTS). An open item is reused. The wrap case at 47 columns is skipped
only on the screen path. The model checks add no Claude turn in a normal run.
At Full auto a new refusal also starts one Claude fix tab with a handoff note (canary_fix.py, B973); the server's
observe loop starts it, never the run child.

Off by default: each run spends tokens. `python3 claude_canary.py enable|disable|status`, or `run --version X`.
Use `run --version X --only model` for a developer check with one short reply and no alert.
Setting: paths.CONFIG/claude-canary.json. State, log and results: paths.CACHE/claude-canary/.
"""
import argparse
from collections import Counter
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import file_lock
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from threading import Thread
import time
from unicodedata import category, east_asian_width
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

import agents
import ask_bridge
import claude_screen_canary
import auth
import caller_pane
import backlog
import paths
import procinfo
import prompt_actions
import terminal_input

ATTEMPTS = 3
NOTICE_RETRY_SECONDS = 300
# A canary run may answer its own prompts for at most this long after it starts (B1379).
GRANT_SECONDS = 2 * 3600
NOTICE_TRIES = 5
WIDTHS = (120, 47)
# Short, long one-row (83 characters: 2.1.335 draws the dim gutter on that row; fix dd99dfe5) and wrapped questions,
# for plain and multi-select asks, plus preview options and wrapped preview labels.
ASKS = ('plain', 'plain84', 'plainwrap', 'preview', 'wrap', 'multi', 'multi84', 'multiwrap')
VERSION = re.compile(r'[0-9]+\.[0-9]+\.[0-9]+')
REVISION = re.compile(r'[a-f0-9]{64}')
PANE = re.compile(r'%[0-9]+')
PID = re.compile(r'[1-9][0-9]*')
IDENTITY = '#{pane_id}|#{pane_pid}|#{pid}'
IDENTITY_LIST = '#{pane_id}|#{pane_pid}|#{@tether_canary}|#{pane_start_command}|#{pid}'
SPLIT_COMMAND = re.compile(r'env TETHER_CANARY_SPLIT=[a-f0-9]{32} sleep 900')
# Tether refuses these layouts on purpose, so the canary skips them.
SKIP = {'wrap-47': 'not tested: Tether refuses this layout on purpose (B776)',
        'model-47': "not tested: Claude cuts the name 'Default (recommended)' below 49 columns, "
                    'and Tether refuses a cut model name on purpose (B893)'}
FLAGS = re.compile(r'AskUserQuestion|question|preview|hook|PreToolUse|permission prompt', re.I)
SIGN_IN = re.compile(r'signin|login|/login|code|token|password|apikey|https?://|oauth', re.I)
FIXTURES = Path(__file__).with_name('fixtures') / 'claude_canary' / 'asks'
API = '/mobile/api/'
# server.py answers an OSError, a timeout or a failed subprocess with this 503 text. It says nothing about the screen.
TRANSPORT_ERROR = 'Could not confirm delivery. Check the terminal before retrying.'
HOLD = 'The ask hook still holds the canary pane.'
HOOK_MISSING = 'The ask hook did not hold the question'


def version_of(value):
    return value if isinstance(value, str) and VERSION.fullmatch(value) else None


def ask_input(name):
    if name == 'plain':
        return [dict(header='Color', question='Which color?', multiSelect=False, options=[
            dict(label='Red', description='Warm.'), dict(label='Green', description='Fresh.'),
            dict(label='Blue', description='Cool.')])]
    fixture = {'preview': 'ask5', 'wrap': 'ask6', 'multi': 'ask7', 'multiwrap': 'ask8'}.get(name, name)
    return json.loads((FIXTURES / f'{fixture}.json').read_text())


def _read(file):
    try:
        data = json.loads(file.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(file, data):
    file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(mode='w', dir=file.parent, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
        os.replace(temporary, file)
    finally:
        temporary.unlink(missing_ok=True)


def _settings():
    return paths.CONFIG / 'claude-canary.json'


class Profile:
    agent = 'claude'
    name = 'Claude'
    example = '2.1.335'

    @property
    def slug(self):
        return self.agent + '-canary'

    def version(self, entry):
        return version_of(entry.get('agent_version'))

    def ready(self):
        return True

    def result(self, version, directory, *, only=None):
        return _result(version, directory, only=only, bridge=ask_bridge.enabled())

    def rows(self, result):
        return _rows(result)

    def counts(self, result):
        return (('asks', 'cards'), ('model', 'model checks'), ('screens', 'screen checks'))

    def changelog(self, version):
        return _changelog(version)

    def alert(self, version, result, reasons):
        return _alert(version, result, reasons)

    def trial(self, *args):
        return Trial(*args)

    def cleanup(self, record):
        return []


CLAUDE = Profile()


def _enabled(settings, agent):
    overrides = settings.get('agents')
    if isinstance(overrides, dict) and isinstance(overrides.get(agent), bool):
        return overrides[agent]
    return settings.get('enabled') is True


def _store(profile=CLAUDE):
    return paths.CACHE / profile.slug


def _save(state, profile=CLAUDE):
    _write(_store(profile) / 'state.json', state)


@contextmanager
def _state(*, blocking=True, profile=CLAUDE):
    directory = _store(profile)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with ExitStack() as stack:
        try:
            stack.enter_context(file_lock.exclusive(directory / 'state.lock', blocking=blocking))
        except BlockingIOError:
            yield None
            return
        state = {'checked': {}, 'running': None, 'attempts': {}}
        try:
            saved = json.loads((directory / 'state.json').read_text())
        except FileNotFoundError:
            saved = {}
        if not isinstance(saved, dict):
            raise CanaryError('Canary state is invalid')
        state.update(saved)
        yield state


def _process_start(pid):
    try:
        return procinfo.start_ticks(pid)
    except (OSError, ValueError, IndexError, KeyError):
        return None


def _alive(record):
    pid = record.get('pid')
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    started = record.get('process_start')
    return started is None or _process_start(pid) == started


def _tmux(run, *args, check=True):
    return run([paths.TMUX, *args], check=check, capture_output=True, text=True, timeout=5)


def _tmux_gone(reply, target_error):
    error = reply.stderr or ''
    return (error.startswith((target_error, 'no server running on '))
            or (error.startswith('error connecting to ') and '(No such file or directory)' in error))


def _pane_identity(run, pane, session):
    if not isinstance(pane, str) or not PANE.fullmatch(pane):
        return None
    status = _tmux(run, 'display-message', '-p', '-t', pane,
                   '#{pane_id}|#{session_name}|#{@tether_canary}|#{pane_pid}|#{pid}', check=False)
    if status.returncode:
        if _tmux_gone(status, "can't find pane: "):
            return None
        raise CanaryError('Could not read the canary pane identity')
    fields = status.stdout.strip().split('|')
    if len(fields) != 5 or not PID.fullmatch(fields[4]):
        raise CanaryError('Could not read the canary pane identity')
    if fields[:3] == [pane, session, session]:
        if not PID.fullmatch(fields[3]):
            raise CanaryError('Could not read the canary pane identity')
        return int(fields[3]), int(fields[4])


def _if_owned(run, session, pane, pid, server_pid, condition, command):
    if (not isinstance(pane, str) or not PANE.fullmatch(pane) or not terminal_input.valid_name(session)
            or any(type(value) is not int or value <= 0 for value in (pid, server_pid))):
        raise CanaryError('Invalid canary pane identity')
    match = (f'#{{&&:#{{==:#{{pid}},{server_pid}}},'
             f'#{{&&:#{{==:#{{session_name}},{session}}},'
             f'#{{&&:{condition},#{{==:#{{pane_pid}},{pid}}}}}}}}}')
    _tmux(run, 'if-shell', '-F', '-t', pane, match, command, check=False)


def _kill_owned(run, session, pane, pid, server_pid):
    try:
        _if_owned(run, session, pane, pid, server_pid, f'#{{==:#{{@tether_canary}},{session}}}', f'kill-pane -t {pane}')
    except (OSError, subprocess.SubprocessError):
        pass  # The command may have reached tmux before the client failed.
    try:
        remaining = _pane_identity(run, pane, session)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
        raise CanaryError('could not remove canary pane') from None
    if remaining == (pid, server_pid):
        raise CanaryError('could not remove canary pane')


def _mark_split(run, session, pane, pid, server_pid, command):
    # A split interrupted before its initial mark must pass the same identity checks before adoption.
    condition = '#{&&:#{==:#{@tether_canary},},#{==:#{pane_start_command},' + command + '}}'
    _if_owned(run, session, pane, pid, server_pid, condition, f'set-option -p -t {pane} @tether_canary {session}')


def _session_canaries(run, record):
    session = record.get('session')
    if not session:
        return []
    if not terminal_input.valid_name(session):
        raise CanaryError('Invalid canary session name')
    # The colon prevents a session lookup from falling back to a same-named window.
    reply = _tmux(run, 'list-panes', '-s', '-t', f'={session}:', '-F', IDENTITY_LIST, check=False)
    if reply.returncode:
        if _tmux_gone(reply, "can't find session: "):
            return []
        raise CanaryError('Could not list the canary session panes')
    command_pending = record.get('split_pending')
    if not isinstance(command_pending, str) or not SPLIT_COMMAND.fullmatch(command_pending):
        command_pending = None
    panes = []
    pending_pane = None
    for line in reply.stdout.splitlines():
        fields = line.split('|', 3)
        if len(fields) != 4 or '|' not in fields[3]:
            raise CanaryError('Could not read the canary session pane identity')
        pane, pid, marked, rest = fields
        command, server_pid = rest.rsplit('|', 1)
        if not (PANE.fullmatch(pane) and PID.fullmatch(pid) and PID.fullmatch(server_pid)):
            raise CanaryError('Could not read the canary session pane identity')
        server_pid = int(server_pid)
        if record.get('server_pid', server_pid) != server_pid:
            return []
        if marked == session:
            panes.append((pane, int(pid), server_pid, True))
        elif not marked and command == command_pending:
            if pending_pane is not None:
                raise CanaryError('More than one pane matches the pending canary split')
            pending_pane = (pane, int(pid), server_pid, False)
    if pending_pane is not None:
        panes.append(pending_pane)
    return panes


def _reclaim(run, record):
    try:
        panes = _session_canaries(run, record)
        for pane, pid, server_pid, marked in panes:
            try:
                if not marked:
                    _mark_split(run, record['session'], pane, pid, server_pid, record['split_pending'])
                _kill_owned(run, record['session'], pane, pid, server_pid)
            except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
                continue  # Try the other panes, then confirm which ones remain.
        return not panes or not _session_canaries(run, record)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
        return False


def _stamp(now):
    return datetime.fromtimestamp(now, timezone.utc).strftime('%Y%m%d-%H%M%S')


def _result_dir(version, now, profile=CLAUDE):
    base = _store(profile) / f'{version}-{_stamp(now)}'
    directory = base
    while True:
        try:
            directory.mkdir(mode=0o700)
            return directory
        except FileExistsError:
            directory = base.with_name(f'{base.name}-{uuid4().hex[:8]}')


def _result(version, directory, *, only=None, bridge):
    asks = {} if only == 'model' else {
        key: dict(status='skipped', reason=SKIP[key], hook=False, seconds=0) if key in SKIP and not bridge
        else dict(status='not run', reason='', hook=False, seconds=0)
        for key in (f'{name}-{width}' for width in WIDTHS for name in ASKS)}
    model = {key: {'status': 'skipped' if key in SKIP else 'not run', 'reason': SKIP.get(key, ''),
                   'seconds': 0, 'from': None, 'to': None}
             for key in (f'model-{width}' for width in WIDTHS)}
    # B1482: the permission and folder-trust cards, read offline (claude_screen_canary.py).
    screens = {} if only == 'model' else claude_screen_canary.empty()
    if only == 'screens':
        asks, model = {}, {}
    return dict(version=version, tested_version=None, dir=_home(str(directory)), issues=[], asks=asks, model=model,
                screens=screens, bridge=bridge)


def _rows(result):
    return [*result['asks'].values(), *result.get('model', {}).values(), *result.get('screens', {}).values()]


def _short(text):
    return ' '.join(text.split())[:200]


def _home(text):
    return text.replace(str(paths.HOME), '~')


def _changelog(version):
    try:
        lines = (paths.CLAUDE / 'cache' / 'changelog.md').read_text().splitlines()
    except (OSError, ValueError):
        return 'not available'
    section = False
    flags = []
    for line in lines:
        if line.startswith('## '):
            if section:
                break
            section = line.rstrip() == f'## {version}'
        elif section and FLAGS.search(line):
            flags.append(_home(line))
    return flags if section else 'not available'


def _alert(version, result, reasons):
    model_refused = [f'{case}: {row["reason"]}' for case, row in result.get('model', {}).items()
                     if row['status'] == 'refused']
    ask_refused = [f'{case}: {row["reason"]}' for case, row in result['asks'].items() if row['status'] == 'refused']
    hook_refused = [f'{case}: {row["reason"]}' for case, row in result['asks'].items() if row['status'] == 'refused'
                    and (row.get('path') == 'hook' or row['reason'].startswith(HOOK_MISSING))]
    screen_refused = [f'{case}: {row["reason"]}' for case, row in result.get('screens', {}).items()
                      if row['status'] == 'refused']
    refused = model_refused + ask_refused + screen_refused
    if screen_refused and not (ask_refused or model_refused):
        title = (f'Claude Code {version} changed the permission or trust card: '
                 f'Tether refused {len(screen_refused)} of {len(result["screens"])} screen checks')
    elif hook_refused or (ask_refused and not model_refused):
        count = sum(row['status'] in ('pass', 'refused') for row in result['asks'].values())
        path = 'hook' if hook_refused else 'screen'
        title = (f'Claude Code {version} changed the question {path}: '
                 f'Tether refused {len(hook_refused or ask_refused)} of {count} cards')
    elif model_refused:
        title = f'Claude Code {version} model picker: {model_refused[0]}'
    else:
        title = f'Claude canary could not test Claude Code {version}: {reasons[0]}'
    if refused:
        details = refused + result['issues']
        body = (hook_refused or refused)[0]
        if version != result['version']:
            details.append(f'Observed Claude Code {result["version"]}.')
    else:
        details = list(dict.fromkeys(reasons))
        body = f'Inconclusive after {ATTEMPTS} attempts.'
    flags = result['changelog']
    details += [result['dir']]
    details += ['changelog: not available'] if isinstance(flags, str) else [_short(line) for line in flags[:8]]
    if hook_refused:
        details.append(f'Fix: check the PermissionRequest hook input and the ask bridge (server/ask_bridge.py) '
                       f'against Claude Code {version}; the captures are in the result folder.')
    elif model_refused:
        details.append(f'Fix: use the model captures as fixtures under server/fixtures/claude_{version}_model_switch/ '
                       'and check the model picker against them.')
    elif ask_refused or (result['asks'] and not screen_refused):
        details.append(f'Fix: add the captures as fixtures under server/fixtures/claude_{version}_ask_preview/ '
                       'and teach the parser the layout (B776 shows how).')
    if screen_refused:
        details.append(f'Fix: add the screen-*.ansi captures as fixtures under server/fixtures/claude_{version}_screens/ '
                       'and teach terminal_input._claude_approval the card (B1485 shows how).')
    return dict(version=version, title=title, body=body, details=details)


def _publish_alerts(state, profile=CLAUDE):
    """Reserve the inbox ID before saving the item, for recovery after a crash."""
    for checked in state['checked'].values():
        alert = checked.get('alert')
        if not alert:
            continue
        def reserve(line):
            alert['reserved'] = 'B' + backlog.ID.search(line)[1]
            _save(state, profile)

        item = alert.get('reserved')
        if not item or not backlog.has_id(item):
            backlog.add(alert['title'], source=f'{profile.name} canary', project='', details=alert['details'],
                        literal=True, before_write=reserve)
        for version in alert['versions']:
            state['checked'][version]['item'] = alert['reserved']
        if alert.get('refused'):
            checked.update(fix={'state': 'pending'}, versions=alert['versions'], fix_dir=checked['dir'])
        notice = {key: alert[key] for key in ('version', 'title', 'body')}
        if state.get('notify'):
            state.setdefault('notices', []).append(notice)
        else:
            state['notify'] = notice
        del checked['alert']
        _save(state, profile)


def _finish(state, result, directory, now, *, cleanup_pending=False, only=None, profile=CLAUDE):
    version, tested = result['version'], result['tested_version']
    rows = profile.rows(result)
    reasons = [row['reason'] for row in rows if row['status'] in ('inconclusive', 'refused')] + result['issues']
    if any(row['status'] == 'refused' for row in rows):
        status = 'refused'
    elif not reasons and all(row['status'] in ('pass', 'skipped') for row in rows):
        status = 'pass'
    else:
        status = 'inconclusive'
    flags = profile.changelog(tested or version)
    result.update(result=status, changelog=flags)
    (directory / 'changelog.txt').write_text(('\n'.join(flags) if isinstance(flags, list) else flags) + '\n')
    _write(directory / 'result.json', result)
    ask_paths = Counter(row['path'] for row in result.get('asks', {}).values()
                        if row.get('path') and row['status'] != 'skipped')
    passed = []
    for key, label in profile.counts(result):
        if checks := result.get(key):
            summary = f'{sum(row["status"] == "pass" for row in checks.values())} {label} passed'
            if key == 'asks' and ask_paths:
                path = (f'{next(iter(ask_paths))} path' if len(ask_paths) == 1 else
                        ', '.join(f'{path} {count}' for path, count in sorted(ask_paths.items())))
                summary += f' ({path})'
            passed.append(summary)
    if skipped := sum(row['status'] == 'skipped' for row in rows):
        passed.append(f'{skipped} skipped')
    summary = ', '.join(passed)
    if reasons:
        summary = f'{summary}. {reasons[0]}' if ask_paths else reasons[0]
    if isinstance(flags, list) and flags:
        summary += f'; {len(flags)} changelog lines flagged'
    with (_store(profile) / 'log.txt').open('a') as log:
        log.write(f'{datetime.fromtimestamp(now, timezone.utc).isoformat()} {version} {status} '
                  f'{_short(summary)} {result["dir"]}\n')
    if cleanup_pending:
        state['running']['finished'] = True
    else:
        state['running'] = None
    if only:
        _save(state, profile)
        return
    state['last'] = result
    previous = state.setdefault('reasons', {})
    if status == 'inconclusive':
        reasons = previous.setdefault(version, []) + (reasons or ['Run did not complete'])
        previous[version] = reasons
        count = state['attempts'][version] = state['attempts'].get(version, 0) + 1
        if count < ATTEMPTS:
            _save(state, profile)
            return
    mismatch = bool(result.get('screens_version') and result.get('tab_version')
                    and result['screens_version'] != result['tab_version'])
    if status == 'refused' and mismatch and tested:
        targets = {tested}
    else:
        targets = {version, tested} if tested and status != 'inconclusive' else {version}
    owner = tested if tested in targets else version
    checked = state['checked']
    prior_items = {target: checked.get(target, {}).get('item') for target in targets}
    open_items = set()
    for ref in set(prior_items.values()) - {None}:
        try:
            if backlog.is_open(ref):
                open_items.add(ref)
        except (OSError, backlog.ProjectError):
            open_items.add(ref)  # Keep the old item when the backlog cannot be read: no duplicate item.
    item = next((prior_items[target] for target in (owner, version)
                 if target in prior_items and prior_items[target] in open_items), None)
    for target in targets:
        record = dict(at=now, result=status, dir=result['dir'])
        if prior_items[target] in open_items:
            prior = checked[target]
            record['item'] = prior['item']
            # A rerun can replace the checked result before the original fix tab starts.
            record.update({key: prior[key] for key in ('fix', 'versions', 'fix_dir') if key in prior})
        elif item:
            record['item'] = item
        checked[target] = record
        previous.pop(target, None)
    if status != 'pass' and not item:
        alert = checked[owner]['alert'] = dict(profile.alert(owner, result, reasons), versions=sorted(targets))
        if status == 'refused':
            alert['refused'] = True
    # Save the outcome before touching the backlog. Observe can finish an interrupted publication.
    _save(state, profile)
    _publish_alerts(state, profile)


def _cleanup_issue(session):
    return f'Could not remove the canary tab in tmux session {session}; close it by hand'


def answer_grant(pid, pane, *, profile=CLAUDE, run=subprocess.run, now=time.time):
    """B1379: True only when process pid is this profile's running canary and pane is that run's own canary pane.
    Agents may not answer prompts; this grant lets the canary answer its own test prompts and no other pane's.
    A finished run (its cleanup failed) or a run older than GRANT_SECONDS grants nothing.
    It reads the state file without its lock, as the run child may hold the lock. The file is replaced atomically."""
    record = _read(_store(profile) / 'state.json').get('running')
    if not isinstance(record, dict) or type(pid) is not int or pid <= 0 or record.get('pid') != pid:
        return False
    started_at = record.get('started')
    if (record.get('finished') or type(started_at) not in (int, float)
            or not 0 <= now() - started_at <= GRANT_SECONDS):
        return False
    started = record.get('process_start')
    if not started or _process_start(pid) != started:
        return False
    if not isinstance(pane, str) or record.get('pane') != pane:
        return False
    try:
        identity = _pane_identity(run, pane, record.get('session'))
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
        return False
    return identity is not None and identity == (record.get('pane_pid'), record.get('server_pid'))


def _interrupted(state, now, *, run=subprocess.run, profile=CLAUDE):
    record = state['running']
    version = record['version']
    result = record.get('result')
    only = record.get('only')
    finished = record.get('finished')
    reclaimed = only == 'screens' or _reclaim(run, record)  # a screens-only run starts no tab on this tmux
    cleanup_pending = False
    issues = []
    if not reclaimed:
        session = record['session']
        failures = record['reclaim_failures'] = record.get('reclaim_failures', 0) + 1
        with (_store(profile) / 'log.txt').open('a') as log:
            log.write(f'{datetime.fromtimestamp(now, timezone.utc).isoformat()} {version} '
                      f'could not remove canary pane in {session} (reclaim {failures}/{ATTEMPTS})\n')
        if failures < ATTEMPTS:
            if finished or not result or not any(row['status'] == 'refused' for row in profile.rows(result)):
                _save(state, profile)
                return
            cleanup_pending = True
        else:
            orphans = state.setdefault('orphans', [])
            if session not in orphans:
                orphans.append(session)
        issues.append(_cleanup_issue(session))
    if reclaimed:
        issues.extend(profile.cleanup(record))
    if reclaimed and isinstance(record.get('work'), str):
        work = Path(record['work'])
        if work.parent == (paths.TETHER / profile.slug).absolute() and work.name.startswith('work-'):
            try:
                if stat.S_ISDIR(work.lstat().st_mode):
                    shutil.rmtree(work)
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as exc:
                issues.append(_reason(exc))
    if finished:
        if issues and result and profile is not CLAUDE:
            # Recovery can find a config issue after a refused result was already published.
            result['issues'].extend(issues)
            _write(_store(profile) / record['directory'] / 'result.json', result)
            state['last'] = result
        state['running'] = None
        _save(state, profile)
        return
    if result is None:
        directory = _result_dir(version, now, profile)
        result = profile.result(version, directory, only=only)
    else:
        directory = _store(profile) / record['directory']
    if reclaimed and any(row['status'] == 'not run' for row in profile.rows(result)):
        issues.insert(0, 'Runner was interrupted')
    result['issues'].extend(issues)
    _finish(state, result, directory, now, cleanup_pending=cleanup_pending, only=only, profile=profile)


def _notices(state):
    head = state.get('notify')
    return ([head] if head else []) + state.get('notices', [])


def _notice_key(notice):
    return notice['version'], notice['title']


def _notice_due(notice, now):
    return (notice.get('tries', 0) < NOTICE_TRIES
            and now - notice.get('last_try', float('-inf')) >= NOTICE_RETRY_SECONDS)


def _send_notice(send, key, now, profile=CLAUDE):
    try:
        with _state(profile=profile) as state:
            notice = next((notice for notice in _notices(state) if _notice_key(notice) == key), None)
            if notice is None or not _notice_due(notice, now):
                return
            notice.update(tries=notice.get('tries', 0) + 1, last_try=now)
            _save(state, profile)
        try:
            delivered = send(dict(title=notice['title'], body=notice['body'], tag=f'{profile.slug}-{notice["version"]}',
                                  priority='important', silent=False, url='/chat/'))
        except Exception:
            return
        if not delivered:
            return
        with _state(profile=profile) as state:
            remaining = [notice for notice in _notices(state) if _notice_key(notice) != key]
            state.pop('notify', None)
            if remaining:
                state['notify'] = remaining.pop(0)
            if remaining:
                state['notices'] = remaining
            else:
                state.pop('notices', None)
            _save(state, profile)
    except (OSError, ValueError, CanaryError) as exc:
        print(f'{profile.name} canary notice state failed ({type(exc).__name__})', file=sys.stderr)


def _log_fix(profile, version, item, outcome, now):
    detail = outcome.get('reason') or outcome.get('error') or outcome.get('note') or ''
    try:
        with (_store(profile) / 'log.txt').open('a') as log:
            log.write(f'{datetime.fromtimestamp(now, timezone.utc).isoformat()} {version} '
                      f'fix-{outcome["state"]} {item} {_short(_home(detail))}'.rstrip() + '\n')
    except OSError as exc:
        print(f'{profile.name} canary fix log failed: {exc}', file=sys.stderr)


def _fix_jobs(state, entries, now, profile):
    """Claim new items once, and recover an interrupted launch without retrying it."""
    from canary_fix import tab_name

    records = [(version, record) for version, record in state['checked'].items() if 'fix' in record]
    claimed = {record['item'] for _, record in records if record['fix']['state'] != 'pending'}
    jobs, outcomes = [], []
    for version, record in records:
        item = record['item']
        status = record['fix']['state']
        if status == 'starting':
            name = tab_name(item, profile.agent, version)
            entry = next((entry for entry in entries if name in
                          (entry.get('full_pane_name'), entry.get('pane_name'), entry.get('label'))), None)
            outcome = dict(state='started', pane=entry['id'], name=name) if entry else dict(state='interrupted')
        elif status != 'pending':
            continue
        elif item in claimed:
            outcome = dict(state='same-item', item=item)
        else:
            claimed.add(item)
            record['fix'] = dict(state='starting', at=now)
            jobs.append((version, item, record.get('fix_dir', record['dir'])))
            continue
        record['fix'] = outcome
        outcomes.append((version, item, outcome))
    if jobs or outcomes:
        _save(state, profile)
    for version, item, outcome in outcomes:
        _log_fix(profile, version, item, outcome, now)
    return jobs


def _start_fixes(fix, jobs, now, profile):
    """Launch outside the state lock, then persist each outcome separately."""
    for version, item, directory in jobs:
        try:
            outcome = fix(profile.name, profile.agent, version, item, directory, None, now=now)
        except Exception as exc:
            outcome = dict(state='failed', reason=str(exc) or type(exc).__name__)
        try:
            with _state(profile=profile) as state:
                record = state['checked'].get(version, {})
                if record.get('item') == item and record.get('fix', {}).get('state') == 'starting':
                    record['fix'] = outcome
                    _save(state, profile)
            _log_fix(profile, version, item, outcome, now)
        except (OSError, ValueError, CanaryError) as exc:
            print(f'{profile.name} canary fix state failed: {exc}', file=sys.stderr)


class Canary:
    def __init__(self, profile=CLAUDE):
        self.profile = profile
        self.next_check = float('-inf')
        self.seen = set()
        self.child = None
        self.sending = None
        self.fixing = None

    def observe(self, entries, send, *, spawn=subprocess.Popen, clock=time.monotonic, now=time.time,
                run=subprocess.run, fix=None):
        profile = self.profile
        tick = clock()
        if tick < self.next_check:
            return
        self.next_check = tick + 30
        if self.child is not None and self.child.poll() is not None:
            self.child = None
        if not _enabled(_read(_settings()), profile.agent):
            return
        jobs = []
        with _state(blocking=False, profile=profile) as state:
            if state is None:
                return
            _publish_alerts(state, profile)
            if self.sending is None or not self.sending.is_alive():
                observed_at = now()
                notice = next((notice for notice in _notices(state) if _notice_due(notice, observed_at)), None)
                if notice:
                    self.sending = Thread(target=_send_notice, args=(send, _notice_key(notice), observed_at, profile),
                                          daemon=True)
                    self.sending.start()
            self._observe_versions(state, entries, spawn, now, run)
            if fix is not None and (self.fixing is None or not self.fixing.is_alive()):
                observed_at = now()
                jobs = _fix_jobs(state, entries, observed_at, profile)
        if jobs:
            self.fixing = Thread(target=_start_fixes, args=(fix, jobs, observed_at, profile), daemon=True)
            self.fixing.start()

    def _observe_versions(self, state, entries, spawn, now, run):
        profile = self.profile
        running = state['running']
        pane = running.get('pane') if running else None
        self.seen.update(version for entry in entries
                         if entry.get('agent') == profile.agent and not entry.get('canary')
                         and entry.get('id') != pane and (version := profile.version(entry)))
        self.seen.update(state['attempts'])
        if running and _alive(running):
            return
        if running:
            _interrupted(state, now(), run=run, profile=profile)
            return
        candidates = self.seen - state['checked'].keys()
        if not candidates or not profile.ready():
            return
        version = max(candidates, key=lambda value: tuple(map(int, value.split('.'))))
        record = dict(version=version, pid=0, started=now())
        state['running'] = record
        _save(state, profile)
        self.child = spawn([sys.executable, str(Path(__file__).with_name(profile.slug.replace('-', '_') + '.py')),
                            'run', '--version', version],
                           start_new_session=True, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           env={**os.environ, 'TETHER_CANARY_OBSERVED': '1'})
        record.update(pid=self.child.pid, process_start=_process_start(self.child.pid))
        _save(state, profile)


CANARY = Canary()


class CanaryError(RuntimeError):
    pass


class ApiError(CanaryError):
    def __init__(self, route, code, hold=False, error='', delivery=None):
        super().__init__(f'{route} returned HTTP {code}')
        self.code, self.hold, self.error = code, hold, error
        self.delivery = delivery


class ModelRefusal(CanaryError):
    pass


class HoldError(CanaryError):
    pass


# The server refuses with UNKNOWN_MESSAGE before it acts, so the same request is safe to send again.
CALLER_TRIES = 5


def _connection(profile=CLAUDE, wait=time.sleep):
    try:
        port = int(os.environ.get('MOBILE_TMUX_PORT') or ask_bridge.install_settings().get('port') or 0)
        token = auth.TOKEN_FILE.read_text().strip()
    except (OSError, ValueError, TypeError):
        raise CanaryError('Local HTTP settings or credential unavailable') from None
    if not token or not 1 <= port <= 65535:
        raise CanaryError('Local HTTP settings or credential unavailable')
    url = f'http://127.0.0.1:{port}'
    headers = {'Origin': url, 'X-Codex-Mobile': '1', 'X-Tether-Client': profile.slug,
               'Cookie': auth.COOKIE + '=' + auth.session_value(token), 'Content-Type': 'application/json'}
    opener = build_opener(ProxyHandler({}))

    def request(route, body=None):
        for _ in range(CALLER_TRIES - 1):
            try:
                return send(route, body)
            except ApiError as exc:
                if not _caller_unknown(exc):
                    raise
                wait(2)
        try:
            return send(route, body)
        except ApiError as exc:
            if not _caller_unknown(exc):
                raise
            # A loaded server, not a changed screen: not an ApiError, so no case records a refusal.
            raise CanaryError(exc.error) from None

    def send(route, body):
        payload = json.dumps(body).encode() if body is not None else None
        try:
            with opener.open(Request(url + route, payload, headers), timeout=20) as response:
                return json.load(response)
        except HTTPError as exc:
            with exc:
                try:
                    details = json.loads(exc.read(65536) or b'{}')
                except (OSError, ValueError):
                    details = {}
                if not isinstance(details, dict):
                    details = {}
                error = details.get('error')
                raise ApiError(route.split('?')[0], exc.code, details.get('hold') is True,
                               error if isinstance(error, str) else '', details.get('delivery')) from None
        except (OSError, ValueError):
            raise CanaryError(f'{route.split("?")[0]} failed') from None
    return request


def _caller_unknown(exc):
    return exc.code == 503 and exc.error == caller_pane.UNKNOWN_MESSAGE


def _registry(pane, thread, cwd):
    """The public session list omits the owner PID, version and transcript path."""
    for file in (paths.CLAUDE / 'sessions').glob('*.json'):
        record = _read(file)
        if (record.get('kind') == 'interactive' and not str(record.get('entrypoint') or '').startswith('sdk')
                and record.get('sessionId') == thread and isinstance(record.get('cwd'), str)
                and str(record.get('tmux') or '').endswith('.' + pane)
                and file.stem == str(record.get('pid')) and Path(record['cwd']).resolve() == cwd.resolve()):
            return record
    return {}


def _tool_parts(transcript, role, category):
    for _, record in agents.records(transcript):
        if not isinstance(record, dict) or record.get('type') != role or record.get('isSidechain') or record.get('isMeta'):
            continue
        message = record.get('message')
        content = message.get('content') if isinstance(message, dict) else None
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get('type') == category:
                    yield part


def _asks(transcript):
    return [part for part in _tool_parts(transcript, 'assistant', 'tool_use')
            if part.get('name') == 'AskUserQuestion' and isinstance(part.get('id'), str) and part['id']]


def _tool_result(transcript, tool_use_id):
    return next((part for part in _tool_parts(transcript, 'user', 'tool_result')
                 if part.get('tool_use_id') == tool_use_id), None)


def _result_text(part):
    content = part.get('content')
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(block['text'] for block in content if isinstance(block, dict)
                         and block.get('type') == 'text' and isinstance(block.get('text'), str))
    return ''


def _ask_rejection(transcript, tool_use_id):
    result = _tool_result(transcript, tool_use_id)
    if result and result.get('is_error') is True:
        text = _result_text(result).strip()
        if text.startswith('<tool_use_error>InputValidationError'):
            return text
    return ''


def _new_ask(transcript, seen):
    return next((part for part in reversed(_asks(transcript))
                 if part['id'] not in seen and not _ask_rejection(transcript, part['id'])), None)


def _preview_rejected(transcript, seen):
    new_ids = {part['id'] for part in _asks(transcript)} - seen
    return any('not previews' in _ask_rejection(transcript, tool_use_id) for tool_use_id in new_ids)


def _question_length(length):
    if length <= 40:
        return 'short'
    if 60 <= length <= 110:
        return 'one-row'
    if length >= 140:
        return 'wrapped'
    return None


def _ask_layout(ask, *, previews=True):
    return [(_question_length(len(q['question'])), q['multi'],
             [(previews and 'preview' in option, len(option['label']) > 40) for option in q['options']])
            for q in ask['questions']]


def _card_problem(card, question):
    if card.get('reason') != 'menu' or not REVISION.fullmatch(str(card.get('menu_verified'))):
        return 'Question screen did not verify'
    if card.get('question') != question['question']:
        return 'Question differs from transcript'
    options = [option for option in card.get('options', []) if option.get('kind') == 'option']
    if ([option['id'] for option in options] != list(range(1, len(options) + 1))
            or [option['text'] for option in options] != [option['label'] for option in question['options']]):
        return 'Option labels or order differ from transcript'
    if [bool(option.get('preview')) for option in options] != [bool(option.get('preview')) for option in question['options']]:
        return 'Option previews differ from transcript'
    current = card.get('ask_current') or {}
    if bool(current.get('multi')) != question['multi']:
        return 'Selection mode differs from transcript'
    return ''


def _hook_questions(questions):
    try:
        questions = ask_bridge.questions_input({'questions': questions})
    except ValueError:
        return None
    return [dict(question=question['question'], header=question['header'], multiSelect=question.get('multiSelect', False),
                 options=[dict(label=option['label'], description=option.get('description', ''),
                               preview=option.get('preview', '')) for option in question['options']])
            for question in questions]


def _hook_card_problem(card, tool_input):
    if card.get('kind') != 'ask':
        return 'Hook card kind is not ask'
    if card.get('tool') != 'AskUserQuestion':
        return 'Hook card tool is not AskUserQuestion'
    choices = card.get('choices')
    if not isinstance(choices, list) or not any(isinstance(choice, dict) and choice.get('id') == 'answer'
                                                for choice in choices):
        return 'Hook card has no answer choice'
    questions = _hook_questions(card.get('questions'))
    if questions is None or questions != _hook_questions(tool_input.get('questions')):
        return 'Hook card questions differ from transcript'
    for key in ('id', 'nonce'):
        if not isinstance(card.get(key), str) or not card[key]:
            return f'Hook card has no valid {key}'
    return ''


def _row_width(row):
    return sum(2 if east_asian_width(char) in ('W', 'F') else 1 for char in prompt_actions.plain(row)
               if category(char) not in ('Mn', 'Me', 'Cf'))


def _redact_card(value, redact):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [_redact_card(item, redact) for item in value]
    if isinstance(value, dict):
        return {key: bool(item) if key == 'menu_verified' else _redact_card(item, redact) for key, item in value.items()
                if key.lower().replace('_', '') not in ('id', 'promptid', 'thread', 'threadid', 'session', 'sessionid',
                                                        'tooluseid', 'revision', 'nonce')}
    return value


class Trial:
    profile = CLAUDE
    screen_check = staticmethod(claude_screen_canary.check)  # the tests replace it: it starts a real Claude

    def __init__(self, result, directory, work, name, run, request, clock, wait):
        self.result, self.directory, self.work = result, directory, work
        self.bridge = result.get('bridge', False)
        self.name = name
        self.run, self.request, self.clock, self.wait = run, request, clock, wait
        self.pane = self.thread = self.transcript = None
        self.server_pid = None
        self.pane_pids = {}
        self.private_paths = ((str(work), '~/work'), (_home(str(work)), '~/work'), (str(paths.HOME), '~'))
        self.path_patterns = self._path_patterns(f'(?:{prompt_actions.SGR.pattern})*')
        self.wrapped_path_patterns = self._path_patterns(f'(?:{prompt_actions.SGR.pattern}|\n)*')

    def _path_patterns(self, between):
        return [(re.compile(between.join(map(re.escape, path))), replacement) for path, replacement in self.private_paths]

    def tmux(self, *args):
        return _tmux(self.run, *args)

    def owned(self, pane):
        pid = self.pane_pids.get(pane)
        return pid is not None and _pane_identity(self.run, pane, self.name) == (pid, self.server_pid)

    def require_owned(self):
        if not self.owned(self.pane):
            raise CanaryError('Canary pane ownership changed')

    def set_option(self, pane, name, value):
        self.tmux('set-option', '-p', '-t', pane, name, value)

    def chat(self, *, starting=False):
        route = API + 'chat?' + urlencode(dict(session=self.pane, watch=1, limit=1))
        try:
            chat = self.request(route)
        except ApiError as exc:
            # A new shell pane, or a Claude tab before its first record, has no conversation yet: 503.
            if starting and exc.code in (400, 404, 503):
                return {}
            raise
        if self.thread and chat.get('thread') != self.thread:
            raise CanaryError('Canary conversation changed')
        return chat

    def post(self, endpoint, *, require_accepted=True, hold_epoch=None, **body):
        self.require_owned()
        if isinstance(hold_epoch, str):
            body['holdEpoch'] = hold_epoch
        try:
            reply = self.request(API + endpoint, dict(session=self.pane, thread=self.thread, **body))
        except ApiError as exc:
            if exc.code == 409 and exc.hold:
                raise HoldError(exc.error or HOLD) from None
            raise
        if require_accepted and reply.get('accepted') is not True:
            raise CanaryError(f'{endpoint} did not accept the request')
        return reply

    def wait_for_hold(self, before_epoch, reason):
        # Chat can look idle while the bridge still reserves the pane. Retirement changes the epoch.
        settle_at = self.clock() + ask_bridge.SETTLE_SECONDS
        was_busy = False

        def settled():
            nonlocal was_busy
            chat = self.chat()
            if not self.idle(chat):
                was_busy = True
                return None
            epoch = chat.get('holdEpoch')
            if epoch != before_epoch or ((was_busy or not epoch) and self.clock() >= settle_at):
                return chat

        return self.poll(10, settled, reason)

    def poll(self, seconds, condition, reason):
        deadline = self.clock() + seconds
        while True:
            value = condition()
            if value is not None:
                return value
            remaining = deadline - self.clock()
            if remaining <= 0:
                raise CanaryError(reason)
            self.wait(min(.5, remaining))

    def screen(self, *, styled=False):
        args = ('-e',) if styled else ()
        return self.tmux('capture-pane', *args, '-p', '-t', self.pane).stdout

    def redact(self, text):
        for pattern, replacement in self.path_patterns:
            text = pattern.sub(replacement, text)
        return text

    def redact_screen(self, screen, width):
        # Only full-width rows can continue a path on the following row. Preserve physical line breaks.
        groups, rows = [], []
        for row in screen.split('\n'):
            rows.append(row)
            if _row_width(row) < width:
                groups.append('\n'.join(rows))
                rows.clear()
        if rows:
            groups.append('\n'.join(rows))
        for index, group in enumerate(groups):
            for pattern, replacement in self.wrapped_path_patterns:
                group = pattern.sub(lambda match: replacement + '\n' * match[0].count('\n'), group)
            groups[index] = group
        return '\n'.join(groups)

    def save_progress(self):
        with _state(profile=self.profile) as state:
            state['running']['result'] = self.result
            _save(state, self.profile)

    def save_startup(self):
        self.require_owned()
        screen = self.screen(styled=True)
        if SIGN_IN.search(''.join(prompt_actions.plain(screen).split())):
            (self.directory / 'startup.txt').write_text('Screen withheld: it looked like a sign-in screen.\n')
        else:
            (self.directory / 'startup.ansi').write_text(self.redact_screen(screen, self.width()))

    def launch(self, arguments, *, cwd=None, size=()):
        if not terminal_input.valid_name(self.name):
            raise CanaryError('Invalid canary session name')
        reply = self.run([*paths.tmux_new_session(), 'new-session', '-d', '-s', self.name, '-c', str(cwd or self.work), *size,
                          '-P', '-F', IDENTITY, ';', 'set-option', '-p', '-t', f'={self.name}:', '@tether_canary', self.name],
                         check=True, capture_output=True, text=True, timeout=5)
        fields = reply.stdout.strip().split('|')
        if len(fields) != 3 or not PANE.fullmatch(fields[0]) or not all(PID.fullmatch(value) for value in fields[1:]):
            raise CanaryError('Could not verify the new canary pane')
        self.pane = fields[0]
        pid, self.server_pid = map(int, fields[1:])
        self.pane_pids[self.pane] = pid
        with _state(profile=self.profile) as state:
            state['running'].update(pane=self.pane, pane_pid=pid, server_pid=self.server_pid)
            _save(state, self.profile)
        self.require_owned()
        for name, value in (('@tether_role', 'canary'), ('@chat_name_by', 'tether'),
                            ('@chat_name', f'{self.profile.name} canary {self.result["version"]}')):
            self.set_option(self.pane, name, value)

        def listing():
            return next((entry for entry in self.request(API + 'sessions')['sessions'] if entry['id'] == self.pane), {})

        def shell():
            self.chat(starting=True)
            entry = listing()
            if entry.get('agent') != 'shell':
                return None
            self.require_owned()
            started = _process_start(pid)
            if not started:
                return None
            entry = dict(entry, pane_pid=pid, pane_start=started)
            try:
                if terminal_input.idle_shell_prompt(entry, run=self.run):
                    return entry
            except RuntimeError:
                return None

        entry = self.poll(30, shell, 'Idle shell did not appear in the session list')
        self.require_owned()
        terminal_input.start_agent(entry, self.profile.agent, run=self.run, arguments=arguments)
        return listing

    def start(self):
        # Start at the widest checked width: tmux gives a detached session 80 columns (B1752).
        listing = self.launch(('--model', 'haiku'), size=('-x', str(max(WIDTHS)), '-y', '40'))

        def claude():
            chat = self.chat(starting=True)
            entry = listing()
            thread = entry.get('thread') or ''
            if entry.get('agent') == 'claude' and entry.get('writable') and agents.UUID.fullmatch(thread):
                record = _registry(self.pane, thread, self.work)
                tested = version_of(entry.get('agent_version')) or version_of(record.get('version'))
                if tested and chat.get('thread') == thread:
                    return thread, agents.claude_transcript(record.get('cwd', str(self.work)), thread), chat, tested

        try:
            self.thread, self.transcript, chat, tested = self.poll(
                90, claude, 'Claude did not register a writable conversation and version')
            screens_version = self.result.get('screens_version')
            if screens_version and screens_version != tested:
                self.result['tab_version'] = tested
                raise CanaryError(f'Claude version changed between screen check ({screens_version}) and tab ({tested})')
            self.result['tested_version'] = tested
            if not self.idle(chat):
                raise CanaryError('Claude did not open its normal input box')
            terminal_input.empty_prompt(dict(id=self.pane, agent='claude'), run=self.run, read_only=True)
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError):
            if self.owned(self.pane):
                self.save_startup()
            raise

    @staticmethod
    def idle(chat):
        return chat.get('state') == 'Idle' and not any(chat.get(key) for key in ('attention', 'approval', 'busy'))

    def width(self):
        return int(self.tmux('display-message', '-p', '-t', self.pane, '#{pane_width}').stdout)

    def require_width(self, width):
        actual = self.width()
        if actual != width:
            raise CanaryError(f'pane is {actual} columns')

    def prime_model(self):
        seen = sum(1 for _ in _tool_parts(self.transcript, 'assistant', 'text'))
        self.post('message', message='Reply with the single word OK.')

        def answered():
            if self.idle(self.chat()) and sum(1 for _ in _tool_parts(self.transcript, 'assistant', 'text')) > seen:
                return True

        self.poll(60, answered, 'Claude did not reply and return to idle')

    @contextmanager
    def narrow(self, width):
        self.chat()
        self.require_owned()
        split = None
        try:
            actual = self.width()
            if actual > width + 1:
                # tmux 3.4 joins these arguments as-is in pane_start_command (no quoting needed).
                command = f'env TETHER_CANARY_SPLIT={uuid4().hex} sleep 900'
                with _state(profile=self.profile) as state:
                    state['running']['split_pending'] = command
                    _save(state, self.profile)
                reply = self.tmux('split-window', '-d', '-h', '-t', self.pane, '-l', str(actual - width - 1),
                                  '-P', '-F', '#{pane_id}|#{pane_pid}', *command.split())
                fields = reply.stdout.strip().split('|')
                if (len(fields) != 2 or not PANE.fullmatch(fields[0]) or fields[0] == self.pane
                        or not PID.fullmatch(fields[1])):
                    raise CanaryError('Could not identify the canary split')
                split, pid = fields[0], int(fields[1])
                _mark_split(self.run, self.name, split, pid, self.server_pid, command)
                if _pane_identity(self.run, split, self.name) != (pid, self.server_pid):
                    raise CanaryError('Could not verify the canary split')
                self.pane_pids[split] = pid
                with _state(profile=self.profile) as state:
                    state['running'].update(split=split, split_pid=pid)
                    state['running'].pop('split_pending')
                    _save(state, self.profile)
                actual = self.width()
            yield actual
        finally:
            if split != self.pane and split in self.pane_pids:
                _kill_owned(self.run, self.name, split, self.pane_pids[split], self.server_pid)
                del self.pane_pids[split]
                with _state(profile=self.profile) as state:
                    state['running'].pop('split', None)
                    state['running'].pop('split_pid', None)
                    _save(state, self.profile)

    def check_width(self, width):
        model_key = f'model-{width}'
        asks = [name for name in ASKS if (row := self.result['asks'].get(f'{name}-{width}'))
                and row['status'] != 'skipped']
        if model_key in SKIP and not asks:
            return True
        with self.narrow(width) as actual:
            if actual != width:
                for key, row in self.result['asks'].items():
                    if key.endswith(f'-{width}') and row['status'] != 'skipped':
                        row.update(status='inconclusive', reason=f'pane is {actual} columns')
                if model_key not in SKIP:
                    self.result['model'][model_key].update(status='inconclusive', reason=f'pane is {actual} columns')
                self.save_progress()
                return True
            for name in asks:
                if not self.check_ask(name, width):
                    return False
            return model_key in SKIP or self.check_model(width)

    def check_model(self, width):
        key = f'model-{width}'
        row = self.result['model'][key]
        started = self.clock()
        card = None

        def post(endpoint, **body):
            self.require_width(width)
            try:
                return self.post(endpoint, require_accepted=False, **body)
            except ApiError as exc:
                # The picker reads the screen strictly: any error it names is a refusal of this Claude version.
                # The server's transport text is not one: it stays inconclusive, so the canary tries again.
                if exc.code in (400, 503) and exc.error.strip() and exc.error != TRANSPORT_ERROR:
                    raise ModelRefusal(_short(self.redact(exc.error))) from None
                raise

        def options():
            epoch = self.chat().get('holdEpoch')
            try:
                reply = post('model-options', hold_epoch=epoch)
            except HoldError as exc:
                if not self.bridge:
                    raise
                epoch = self.wait_for_hold(epoch, str(exc)).get('holdEpoch')
                reply = post('model-options', hold_epoch=epoch)
            models = reply.get('models') if isinstance(reply, dict) else None
            if not isinstance(models, list) or any(not isinstance(item, dict) or not all(
                    isinstance(item.get(field), str) and item[field] for field in ('id', 'label')) for item in models):
                raise CanaryError('model-options did not return model rows')
            current = [item for item in models if item.get('current') is True]
            if len(current) != 1:
                raise CanaryError('model-options did not report one current model')
            return current[0], models, epoch

        def read_after_switch():
            nonlocal card
            chat = self.chat()
            card = chat.get('attention') or chat.get('approval')
            if card:
                raise ModelRefusal('Chat still needs attention or approval after the model switch')
            return chat

        def switch(model, leg, epoch):
            reply = post('model', model=model['id'], label=model['label'], effort=None, active=False, hold_epoch=epoch)
            row[f'{leg}_confirm'] = 'note' in reply if isinstance(reply, dict) else False  # Claude's "Switch model?"
            if (not isinstance(reply, dict) or reply.get('applied') is not True
                    or not isinstance(reply.get('message'), str) or not reply['message'].strip()):
                raise CanaryError('model did not return an applied receipt')
            # The picker refuses to open while Claude is working, so wait for an idle chat with no card first.
            self.poll(20, lambda: self.idle(read_after_switch()) or None, 'Claude did not return to idle after the model switch')
            deadline = self.clock() + 10  # the current model comes from Claude's status line, which follows up to 6 s later
            while True:
                try:
                    current, _, next_epoch = options()
                except (ApiError, ModelRefusal):
                    # A dialog that opened after the idle read can stop model-options: name the card, if there is one.
                    read_after_switch()
                    raise
                if (current['id'], current['label']) == (model['id'], model['label']):
                    break
                if self.clock() >= deadline:
                    raise ModelRefusal(f'Tether reports {self.redact(current["label"])} as current '
                                       f'after switching to {self.redact(model["label"])}')
                self.wait(.5)
            self.require_width(width)
            return next_epoch

        try:
            self.poll(20, lambda: self.idle(self.chat()) or None, 'Claude was not idle before the model check')
            original, models, epoch = options()
            row['from'] = self.redact(original['label'])
            target = next((item for item in models if item['id'] != original['id'] and item['label'] != original['label']), None)
            if target is None:
                row.update(status='inconclusive', reason='only one model in the picker')
                return True
            row['to'] = self.redact(target['label'])
            epoch = switch(target, 'to', epoch)
            switch(original, 'back', epoch)
            row['status'] = 'pass'
            return True
        except ModelRefusal as exc:
            row.update(status='refused', reason=str(exc))
            try:
                self.require_owned()
                screen = self.redact_screen(self.screen(styled=True), self.width())
                capture = f'{key}.ansi'
                (self.directory / capture).write_text(screen)
                row['capture'] = capture
                if card is None:
                    try:
                        chat = self.chat()
                        card = chat.get('attention') or chat.get('approval')
                    except CanaryError as capture_error:
                        self.result['issues'].append(_reason(capture_error))
                _write(self.directory / f'{key}.json', _redact_card(card or {}, self.redact))
            except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as capture_error:
                self.result['issues'].append(_reason(capture_error))
            return False
        except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
            row.update(status='inconclusive', reason=_reason(exc))
            return False
        finally:
            row['seconds'] = round(self.clock() - started, 2)
            self.save_progress()

    def check_ask(self, name, width):
        key = f'{name}-{width}'
        row = self.result['asks'][key]
        started = self.clock()
        try:
            return self.ask(name, width, key, row, started)
        except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
            if row['status'] == 'refused':
                self.result['issues'].append(_reason(exc))
            else:
                row.update(status='inconclusive', reason=_reason(exc))
            return False
        finally:
            row['seconds'] = round(self.clock() - started, 2)
            self.save_progress()

    def ask(self, name, width, key, row, started):
        seen = {part['id'] for part in _asks(self.transcript)}
        requested = {'questions': ask_input(name)}
        expected_ask = agents.ask_questions(dict(id=name, input=requested))
        expected = _ask_layout(expected_ask)
        has_previews = any('preview' in option for question in requested['questions'] for option in question['options'])
        previewless_layout = _ask_layout(expected_ask, previews=False) if has_previews else expected
        preview_rejected = False
        version = self.result['tested_version'] or self.result['version']
        message = ('Call the AskUserQuestion tool once with exactly this input, then stop. Do not do anything else.\n'
                   'Input: ' + json.dumps(requested, ensure_ascii=False))

        def read_card():
            chat = self.chat()
            card = chat.get('attention') or {}
            if card.get('askBridge') and not row['hook']:
                row.update(hook=True, hook_seconds=round(self.clock() - started, 2))
            if card.get('askBridge') and not self.bridge:
                raise CanaryError('An ask bridge card appeared while the bridge is off')
            return card, chat.get('holdEpoch')

        def native_screen():
            return True if any('Esc to' in line for line in self.screen().splitlines()) else None

        def ask_visible():
            card, _ = read_card()
            hook = card.get('askBridge')
            return hook if isinstance(hook, dict) and hook.get('kind') == 'ask' else native_screen()

        def new_ask(preview_deadline=None):
            part = _new_ask(self.transcript, seen)
            if part and has_previews and preview_deadline is not None and self.clock() < preview_deadline:
                # A previewless card can arrive before the error for the call with previews.
                tool_input = part.get('input')
                questions = _hook_questions(tool_input.get('questions')) if isinstance(tool_input, dict) else None
                if questions and any(option['preview'] for question in questions for option in question['options']):
                    return None
            return part

        def verify_layout(part):
            nonlocal preview_rejected
            # Wait for the retry's tool use before checking for the original call's validation error. A rejection
            # earlier in this canary session counts too: Claude then drops previews from later asks at once.
            preview_rejected = has_previews and _preview_rejected(self.transcript, set())
            layout = previewless_layout if preview_rejected else expected
            try:
                ask = agents.ask_questions(part)
            except (AttributeError, TypeError):
                ask = None
            if not ask or _ask_layout(ask) != layout:
                raise CanaryError('Claude changed the requested ask layout')
            return ask['questions'][0]

        self.require_width(width)
        before = None
        if self.bridge:
            def idle_chat():
                chat = self.chat()
                return chat if self.idle(chat) else None

            before = self.poll(10, idle_chat, 'Claude did not return to idle before the next message')
        try:
            self.post('message', message=message)
        except HoldError as exc:
            if before is None:
                raise
            self.wait_for_hold(before.get('holdEpoch'), str(exc))
            self.require_width(width)
            self.post('message', message=message)
        deadline = self.clock() + 90
        visible = None
        try:
            visible = self.poll(90, ask_visible, 'Question screen did not appear')
        except CanaryError as exc:
            if str(exc) != 'Question screen did not appear':
                raise
            if not self.bridge:
                if not new_ask():
                    raise CanaryError('Claude did not ask') from None
                raise

        bridge_id = None
        if self.bridge:
            questions = _hook_questions(visible.get('questions')) if has_previews and isinstance(visible, dict) else None
            previewless = questions and not any(option['preview'] for q in questions for option in q['options'])
            part = self.poll(max(0, deadline - self.clock()), lambda: new_ask(deadline if previewless else None),
                             'Claude did not ask')
            row['path'] = 'hook'
            tool_input = part.get('input')
            if not isinstance(tool_input, dict):
                tool_input = {}
            attention = {}

            def hook_card():
                nonlocal attention
                attention, _ = read_card()
                card = attention.get('askBridge')
                if isinstance(card, dict) and card.get('kind') == 'ask':
                    return card

            missing = f'{HOOK_MISSING} (bridge on, Claude Code {version})'
            try:
                card = self.poll(15, hook_card, missing)
            except CanaryError as exc:
                if str(exc) != missing:
                    raise
                hook = attention.get('askBridge')
                if isinstance(hook, dict) and hook.get('tool') == 'AskUserQuestion':
                    return self.refuse_ask(row, key, width, hook, _hook_card_problem(hook, tool_input))
                return self.refuse_ask(row, key, width, attention, missing)
            self.require_width(width)
            reason = _hook_card_problem(card, tool_input)
            if reason:
                return self.refuse_ask(row, key, width, card, reason)
            verify_layout(part)
            bridge_id = card['id']
            answers, labels = {}, []
            for question in card['questions']:
                label = question['options'][0]['label']
                labels.append(label)
                answers[question['question']] = [label] if question.get('multiSelect') else label
            self.require_owned()
            try:
                reply = self.request(API + 'ask-answer', dict(session=self.pane, thread=self.thread, id=bridge_id,
                                     nonce=card['nonce'], requestId=uuid4().hex, choice='answer', answers=answers))
            except ApiError as exc:
                if exc.code == 400 and exc.error != TRANSPORT_ERROR:
                    detail = _short(self.redact(exc.error)) or str(exc)
                    return self.refuse_ask(row, key, width, card, f'ask-answer refused: {detail}')
                if exc.code >= 500 and exc.error:
                    # Name the server's reason: the access log shows only the status (B1752).
                    raise CanaryError(f'{exc}: {_short(self.redact(exc.error))}') from None
                raise
            if not isinstance(reply, dict) or reply.get('status') != 'submitted':
                raise CanaryError('ask-answer did not submit the answer')
        else:
            previous = None
            settle_deadline = self.clock() + 10

            def stable():
                nonlocal previous
                card, epoch = read_card()
                previewless = has_previews and not any(option.get('preview') for option in card.get('options') or [])
                part = new_ask(settle_deadline if previewless else None)
                question = verify_layout(part) if part else None
                sample = card, epoch
                matches, previous = sample == previous, sample
                if matches and question:
                    return card, epoch, part, question

            try:
                card, epoch, part, question = self.poll(10, stable, 'Question card did not settle')
            except CanaryError as exc:
                if str(exc) == 'Question card did not settle' and not new_ask():
                    raise CanaryError('Claude did not ask') from None
                raise
            row['path'] = 'screen'
            self.require_width(width)
            reason = _card_problem(card, question)
            if reason:
                return self.refuse_ask(row, key, width, card, reason)
            labels = [question['options'][0]['label']]
            self.answer(card, labels[0], read_card, epoch)

        def answered():
            chat = self.chat()
            for item in _tool_parts(self.transcript, 'user', 'tool_result'):
                if item.get('tool_use_id') == part['id']:
                    content = _result_text(item)
                    if item.get('is_error') or any(label not in content for label in labels):
                        raise CanaryError('Transcript result did not contain the chosen label')
                    hook = (chat.get('attention') or {}).get('askBridge')
                    if self.idle(chat) and not (bridge_id and isinstance(hook, dict) and hook.get('id') == bridge_id):
                        return True
        self.poll(60, answered, 'Answer did not appear in the transcript or Claude did not return to idle')
        self.require_width(width)
        if preview_rejected:
            row.update(status='skipped', reason=f'not tested: Claude Code {version} does not accept option previews '
                                                '(InputValidationError); the ask without previews passed')
        else:
            row.update(status='pass')
        return True

    def refuse_ask(self, row, key, width, card, reason):
        row.update(status='refused', reason=reason)
        self.require_owned()
        screen = self.screen(styled=True)
        capture = f'{key}.ansi'
        (self.directory / capture).write_text(self.redact_screen(screen, width))
        row['capture'] = capture
        _write(self.directory / f'{key}.json', _redact_card(card, self.redact))
        return False

    def answer(self, card, label, read_card, epoch):
        revision = card['menu_verified']
        if not (card.get('ask_current') or {}).get('multi'):
            self.post('menu', choice=1, label=label, revision=revision, hold_epoch=epoch)
            return

        def checked(current):
            return {option['id'] for option in current['ask_current']['options']
                    if option.get('kind') == 'option' and option.get('checked')}

        if checked(card):
            raise CanaryError('Multi-select question already has ticks')
        options = card['options']
        self.post('pick', row=0, labels=[terminal_input.picker_row_key(option) for option in options],
                  then='Space', heading=card['question'], revision=revision, ticked=False, hold_epoch=epoch)

        def ticked():
            current, current_epoch = read_card()
            if current_epoch != epoch:
                raise CanaryError('The Claude pane hold changed after the question was read.')
            if current.get('menu_verified') == revision and current.get('ask_current') and checked(current) == {1}:
                return True

        self.poll(10, ticked, 'First multi-select option did not stay ticked')
        # /pick verifies the review's question and selected labels and submits it.
        self.post('pick', labels=[terminal_input.picker_row_key(options[0])], then='Enter', revision=revision,
                  hold_epoch=epoch)

    def close(self):
        if self.screens_only:
            return True  # no tab was started; the screen check cleans up its own tmux server
        with _state(profile=self.profile) as state:
            record = state['running']
        if self.pane is None or record.get('split_pending'):
            if _reclaim(self.run, record):
                return True
            self.result['issues'].append('could not remove canary pane')
            return False
        closed = True
        for pane, pid in self.pane_pids.items():
            try:
                _kill_owned(self.run, self.name, pane, pid, self.server_pid)
            except CanaryError as exc:
                self.result['issues'].append(str(exc))
                closed = False
        return closed

    screens_only = False

    def exercise(self, only):
        if self.result.get('screens'):
            try:
                self.screen_check(self.result['screens'], self.result['version'], self.directory, parent=self.work)
            finally:
                found = next((version_of(row.get('version')) for row in self.result['screens'].values()
                              if version_of(row.get('version'))), None)
                if found:
                    self.result['screens_version'] = found
                    if not self.result['tested_version']:
                        self.result['tested_version'] = found
        if only == 'screens':
            return
        self.start()
        if only == 'model':
            self.prime_model()
        for width in WIDTHS:
            if not self.check_width(width):
                break


def _reason(exc):
    if isinstance(exc, CanaryError):
        return str(exc)
    # System, HTTP and terminal errors may contain credentials or private paths.
    return f'Canary step failed ({type(exc).__name__})'


def run(version, *, run=subprocess.run, request=None, clock=time.monotonic, wait=time.sleep, now=time.time,
        observed=False, only=None):
    return _run(CLAUDE, version, run=run, request=request, clock=clock, wait=wait, now=now, observed=observed, only=only)


def _run(profile, version, *, run, request, clock, wait, now, observed, only=None):
    if not version_of(version):
        raise ValueError(f'Expected a {profile.name} version such as {profile.example}')
    pid = os.getpid()
    identifier = f'{_stamp(now())}-{uuid4().hex[:8]}'
    work = (paths.TETHER / profile.slug / f'work-{identifier}').absolute()
    name = f'tether-canary-{identifier}'
    with _state(profile=profile) as state:
        running = state['running']
        if observed and (not running or (running['pid'], running['version']) != (pid, version)):
            return None
        if not observed:
            if running:
                if _alive(running):
                    raise CanaryError('A canary is already running')
                if only and not running.get('only'):
                    raise CanaryError('A normal canary needs recovery before starting a developer check')
                if only == 'screens' and running.get('only') != 'screens':
                    raise CanaryError(
                        f'An interrupted canary tab needs recovery: run --version {version} --only model first, '
                        'then retry screens')
                _interrupted(state, now(), run=run, profile=profile)
                if state['running']:
                    raise CanaryError('could not remove canary pane')
            if not profile.ready():
                raise CanaryError('A canary is already running')
            if not only:
                _publish_alerts(state, profile)
            state['running'] = dict(version=version, pid=pid, started=now(), process_start=_process_start(pid))
            if only:
                state['running']['only'] = only
        directory = _result_dir(version, now(), profile)
        result = profile.result(version, directory, only=only)
        state['running'].update(session=name, work=str(work), directory=directory.name, result=result)
        _save(state, profile)

    trial = profile.trial(result, directory, work, name, run, request, clock, wait)
    trial.screens_only = only == 'screens'  # set before any step can fail: close() then touches no tmux
    created = False
    try:
        work.mkdir(mode=0o700, parents=True)
        created = True
        if trial.request is None and only != 'screens':  # the screen check talks to no Tether server
            trial.request = _connection(profile, wait=wait)
        trial.exercise(only)
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError, RuntimeError) as exc:
        result['issues'].append(_reason(exc))
    finally:
        try:
            closed = trial.close()
        except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
            if profile is CLAUDE:
                raise
            result['issues'].append(_reason(exc))
            closed = False
        if closed:
            with _state(profile=profile) as state:
                result['issues'].extend(issue for issue in profile.cleanup(state['running'])
                                        if issue not in result['issues'])
            if created:
                try:
                    shutil.rmtree(work)
                except OSError as exc:
                    result['issues'].append(_reason(exc))
        else:
            result['issues'].append(_cleanup_issue(trial.name))
        with _state(profile=profile) as state:
            _finish(state, result, directory, now(), cleanup_pending=not closed, only=only, profile=profile)
    return result


def main(argv=None):
    return _main(argv, CLAUDE, run, __doc__)


def _main(argv, profile, run_trial, description):
    parser = argparse.ArgumentParser(description=description)
    commands = parser.add_subparsers(dest='command', required=True)
    runner = commands.add_parser('run')
    runner.add_argument('--version', required=True)
    if profile is CLAUDE:
        runner.add_argument('--only', choices=('model', 'screens'))
    else:
        runner.set_defaults(only=None)
    for command in ('status', 'enable', 'disable'):
        command_parser = commands.add_parser(command)
        if command != 'status':
            command_parser.add_argument('--agent', choices=('claude', 'codex'))
    args = parser.parse_args(argv)
    if args.command == 'run' and not version_of(args.version):
        parser.error(f'expected a {profile.name} version such as {profile.example}')
    try:
        if args.command == 'run':
            paths.SCOPE_TMUX = bool(os.environ.get('INVOCATION_ID'))
            observed = not args.only and os.environ.get('TETHER_CANARY_OBSERVED') == '1'
            result = run_trial(args.version, observed=observed, only=args.only)
            if result is not None and not observed:
                print(json.dumps(result, indent=2, ensure_ascii=False))
            return int(not result or result['result'] != 'pass')
        settings = _read(_settings())
        if args.command == 'status':
            states = {}
            for agent in ('claude', 'codex'):
                state = _read(paths.CACHE / (agent + '-canary') / 'state.json')
                states[agent] = dict(enabled=_enabled(settings, agent), checked=state.get('checked', {}),
                                     running=state.get('running'), last=state.get('last'), orphans=state.get('orphans', []))
            status = states[profile.agent].copy()
            if profile is CLAUDE and not settings.get('agents') and states['codex'] == dict(
                    enabled=status['enabled'], checked={}, running=None, last=None, orphans=[]):
                # Keep the original JSON shape for callers using the legacy shared setting.
                print('Canaries: ' + ', '.join(f'{agent} {"on" if row["enabled"] else "off"}'
                                               for agent, row in states.items()), file=sys.stderr)
            else:
                status['agents'] = states
            print(json.dumps(status, indent=2))
        else:
            enabled = args.command == 'enable'
            if args.agent:
                if not isinstance(settings.get('agents'), dict):
                    settings['agents'] = {}
                settings['agents'][args.agent] = enabled
            else:
                settings['enabled'] = enabled
            _write(_settings(), settings)
    except (RuntimeError, OSError, ValueError) as exc:
        print(_reason(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

"""Check Tether's Codex cards and writes for each new CLI version (B890).

Codex runs embedded, so the shared daemon's title binding is outside this check.
Test at 120 and 60 columns. The 0.170.0 fixtures queued_four_60col.ansi and
working_60col.ansi cover 60 columns. The effort menu has a 44-column fixture.
At each width, check the read-only composer before the first message and continue
even if it refuses. Then run model, queue, stop, menu, approve-yes, approve-no,
and command center at the last width only. Approval refusals on 0.172.0 (B892)
close the launch, so approvals follow the other write cases. Tether does not
answer Trust (B1170): Trust stays in the terminal. So the trust case checks that
the card names the canary folder and answers Back; it must write no trust entry. Any entry under the reserved
canary key is still removed after each launch and on recovery. Like the Claude
canary, the prompts also land in Codex's own files (history.jsonl, the thread
index, rollouts). An untrust may create Codex's one-time config backup; it then
holds the canary key.
An approval card that reads fine but names another command is inconclusive:
that is the model's choice, not a screen change.
"""
from collections import OrderedDict
import hashlib
from importlib import import_module
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import time
import tomllib
from urllib.parse import urlencode

import agents
import claude_canary as shared
from claude_canary import ApiError, CanaryError, Profile, TRANSPORT_ERROR
import codex_efforts
import codex_level
import codex_models
import codex_trust
import model_picker
import needs
import paths
import prompt_actions
import terminal_input

CODEX_WIDTHS = (120, 60)
MAIN_CASES = ('composer', 'model', 'queue', 'stop', 'menu', 'approve-yes', 'approve-no')
SKIP = {'command-center': 'not tested: the command center card is B832, not on main'}
# Tether offers only Back, the card's option 2, on the trust card: Trust stays in the terminal (B1170).
TRUST_LABELS = ('Back to Agent Command Center',)
APPROVAL_LABELS = ('Yes, proceed', "Yes, and don't ask again", 'No')
PRIME = 'Reply with the single word OK.'
QUEUE = 'After that, reply with the single word QUEUED.'
RETRY_SEND = 'Tether could not check the Codex conversation. Try again.'
# Codex sets its terminal title a second or two after start; a send before that gets this "Try again" (B890 run 2).
RETRY_TITLE = ('Tether could not read the Codex tab title. Try again. A custom tui.terminal_title must '
               'show "thread-name" and "project-name", or "thread-id".')
RETRY_SENDS = (RETRY_SEND, RETRY_TITLE)
STEPS_FAILED = (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError, RuntimeError,
                codex_trust.TrustError)


class Refused(CanaryError):
    pass


def launch_arguments():
    model = next((row['slug'] for row in codex_models.rows(codex_trust.home()) if isinstance(row, dict)
                  and row.get('visibility') == 'list' and isinstance(row.get('slug'), str)
                  and 'luna' in row['slug']), None)
    return (*(('-m', model) if model else ()), '-c', 'model_reasoning_effort="low"',
            '-c', 'check_for_update_on_startup=false', '-c', 'approvals_reviewer="user"',
            '-a', 'on-request', '-s', 'read-only')


def _config_digest():
    try:
        config = tomllib.loads((codex_trust.home() / 'config.toml').read_text(encoding='utf-8'))
    except FileNotFoundError:
        return 'missing'
    except ValueError:
        return 'invalid'
    return hashlib.sha256(json.dumps(config, sort_keys=True, default=str).encode()).hexdigest()


def _cleanup_trust(record):
    issues = []
    for key in record.get('trust_keys', ()):
        try:
            codex_trust.untrust(key, expect=record['codex_home'])
        except (KeyError, OSError, codex_trust.TrustError):
            issues.append('Could not remove the recorded Codex canary trust entry')
    return issues


def _changelog(version):
    home = codex_trust.home()
    candidates = [home / 'cache' / 'changelog.md', home / 'CHANGELOG.md']
    if executable := shutil.which('codex'):
        package = Path(executable).resolve().parent.parent
        candidates.extend((package / 'CHANGELOG.md', package / 'changelog.md'))
    heading = re.compile(r'^(?:\[)?v?' + re.escape(version) + r'(?![.\w+-])')
    for file in candidates:
        try:
            lines = file.read_text().splitlines()
        except (OSError, ValueError):
            continue
        found = False
        flags = []
        for line in lines:
            if line.startswith('## '):
                if found:
                    break
                found = heading.match(line[3:]) is not None
            elif found and re.search(r'approval|trust|model|menu|queue|stop|interrupt|command center|screen',
                                     line, re.I):
                flags.append(shared._home(line))
        if found:
            return flags
    return 'not available'


class CodexProfile(Profile):
    agent = 'codex'
    name = 'Codex'
    example = '0.172.0'

    def __init__(self):
        self.versions = OrderedDict()

    def version(self, entry):
        if entry.get('agent_version'):
            return shared.version_of(entry['agent_version'])
        transcript = entry.get('transcript')
        if not transcript:
            return None
        try:
            size = Path(transcript).stat().st_size
        except (OSError, TypeError, ValueError):
            return None
        cached = self.versions.get(transcript)
        if cached is None or cached[0] != size:
            version = shared.version_of(terminal_input._agent_version(entry))
            self.versions[transcript] = (size, version)
        else:
            version = cached[1]
        self.versions.move_to_end(transcript)
        if len(self.versions) > 256:
            self.versions.popitem(last=False)
        return version

    def ready(self):
        claude = shared._read(shared._store() / 'state.json').get('running')
        return not isinstance(claude, dict) or not shared._alive(claude)

    def result(self, version, directory, *, only=None):
        center = f'command-center-{CODEX_WIDTHS[-1]}'
        keys = [f'{case}-{width}' for width in CODEX_WIDTHS for case in MAIN_CASES]
        keys.extend((center, *(f'trust-{width}' for width in CODEX_WIDTHS)))
        cases = {key: dict(status='not run', reason='', seconds=0) for key in keys}
        try:
            import_module('codex_command_center')
        except ImportError:
            cases[center].update(status='skipped', reason=SKIP['command-center'])
        return dict(version=version, tested_version=None, dir=shared._home(str(directory)), issues=[], cases=cases)

    def rows(self, result):
        return list(result['cases'].values())

    def counts(self, result):
        return (('cases', 'checks'),)

    def changelog(self, version):
        return _changelog(version)

    def alert(self, version, result, reasons):
        refused = [(case, row['reason']) for case, row in result['cases'].items() if row['status'] == 'refused']
        if refused:
            case, reason = refused[0]
            body = f'{case}: {reason}'
            title = f'Codex CLI {version} changed a screen: {body}'
            details = [f'{key}: {text}' for key, text in refused] + result['issues']
            if version != result['version']:
                details.append(f'Observed Codex CLI {result["version"]}.')
        else:
            case = next((key for key, row in result['cases'].items() if row['status'] == 'inconclusive'), 'startup')
            title = f'Codex canary could not test Codex CLI {version}: {reasons[0]}'
            body = f'Inconclusive after {shared.ATTEMPTS} attempts.'
            details = list(dict.fromkeys(reasons))
        flags = result['changelog']
        details.append(result['dir'])
        details.extend(['changelog: not available'] if isinstance(flags, str)
                       else [shared._short(line) for line in flags[:8]])
        details.append(f'Fix: check the screen with captures in server/fixtures/codex_{version}_{case.rsplit("-", 1)[0]}/.')
        return dict(version=version, title=title, body=body, details=details)

    def trial(self, *args):
        return Trial(*args)

    def cleanup(self, record):
        issues = _cleanup_trust(record)
        if 'config_digest' in record:
            try:
                if record['config_digest'] != _config_digest():
                    issues.append('Codex config.toml changed during the run')
            except OSError:
                issues.append('Could not read Codex config.toml after the run')
        return issues


CODEX = CodexProfile()
CANARY = shared.Canary(profile=CODEX)


def _rollout(thread, cwd):
    connection = agents.codex_database()
    try:
        rows = connection.execute('SELECT rollout_path, cwd FROM threads WHERE id=?', (thread,))
        row = rows.fetchone()
    except sqlite3.Error:
        return None
    finally:
        connection.close()
    if row and Path(row[1]).resolve() == cwd.resolve() and Path(row[0]).is_file():
        return row[0]
    return None


def _after(transcript, offset):
    with open(transcript, 'rb') as stream:
        stream.seek(offset)
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and isinstance(row.get('type'), str) and isinstance(row.get('payload'), dict):
                yield row['type'], row['payload']


def _user_message(text):
    def matches(kind, payload):
        return (kind == 'response_item' and payload.get('type') == 'message' and payload.get('role') == 'user'
                and any(item.get('type') == 'input_text' and item.get('text') == text
                        for item in payload.get('content', ()) if isinstance(item, dict)))
    return matches


def _abort(kind, payload):
    return kind == 'event_msg' and payload.get('type') == 'turn_aborted' and payload.get('reason') == 'interrupted'


def _trust_menu(card):
    """The trust card as Tether shows it: a verified menu whose one option is Back, the card's option 2 (B1170)."""
    rows = card.get('options') if isinstance(card.get('options'), list) else []
    # Its one row is row 2, so the row check is the one for a list that starts below row 1 (B1329's window).
    return bool(_menu(card, window=True) and len(rows) == 1 and isinstance(rows[0], dict)
                and (rows[0].get('id'), rows[0].get('text')) == (2, TRUST_LABELS[0]))


def _menu(card, window=False):
    """window: the card may start below row 1 (a scrolled model list, B1329); its rows still count up by one."""
    revision = card.get('menu_verified')
    if not (card.get('reason') == 'menu' and isinstance(revision, str) and shared.REVISION.fullmatch(revision)
            and isinstance(card.get('options'), list) and card['options']
            and all(isinstance(row, dict) and isinstance(row.get('text'), str) and type(row.get('id')) is int
                    for row in card['options'])):
        return False
    start = card['options'][0]['id'] if window else 1
    return start >= 1 and [row['id'] for row in card['options']] == list(range(start, start + len(card['options'])))


class Trial(shared.Trial):
    profile = CODEX

    def update_record(self, **changes):
        with shared._state(profile=CODEX) as state:
            state['running'].update(changes)
            shared._save(state, CODEX)

    def start(self, folder):
        self.cwd = self.work / folder
        self.cwd.mkdir(mode=0o700)
        trust = folder.startswith('trust-')
        if trust:
            self.run(['git', 'init', '-q', str(self.cwd)], check=True, capture_output=True, timeout=5)
        self.name = f'tether-{self.work.name}-{folder}'
        self.pane = self.thread = self.transcript = self.entry = None
        self.pane_pids.clear()
        self.server_pid = None
        with shared._state(profile=CODEX) as state:
            record = state['running']
            for key in ('pane', 'pane_pid', 'server_pid', 'split', 'split_pid', 'split_pending'):
                record.pop(key, None)
            record['session'] = self.name
            shared._save(state, CODEX)
        listing = self.launch(launch_arguments(), cwd=self.cwd, size=('-x', str(CODEX_WIDTHS[0]), '-y', '40'))

        def pending():
            self.require_owned()
            chat = self.chat(starting=True)
            thread = chat.get('thread')
            if (chat.get('agent') == 'codex' and chat.get('writable') is True
                    and isinstance(thread, str) and thread.startswith('pending-')):
                return thread

        thread = self.poll(90, pending, 'Codex did not register a writable pending conversation')
        # Trust needs a bound thread for its card. For the main launch, bind on the first send:
        # the pending id can still change while the preflight reads and split run.
        if trust:
            self.thread = thread
        return listing

    def prime(self, listing):
        self.send(PRIME)
        self.thread = None  # The accepted first send is the only expected conversation identity change.

        def ready():
            self.require_owned()
            chat = self.chat(starting=True)
            thread = chat.get('thread') or ''
            if chat.get('agent') != 'codex' or not agents.UUID.fullmatch(thread) or not self.idle(chat):
                return None
            entry = listing()
            if entry.get('agent') != 'codex' or entry.get('thread') != thread:
                return None
            transcript = _rollout(thread, self.cwd)
            if not transcript:
                return None
            entry = dict(entry, transcript=transcript)
            tested = CODEX.version(entry)
            if tested:
                return thread, transcript, tested, entry

        self.thread, self.transcript, tested, self.entry = self.poll(90, ready, 'Codex did not register a rollout and version')
        if self.result['tested_version'] not in (None, tested):
            raise CanaryError('Codex version changed between launches')
        self.result['tested_version'] = tested
        self.save_progress()

    def empty(self):
        self.require_owned()
        try:
            terminal_input.empty_prompt(dict(id=self.pane, agent='codex'), run=self.run, read_only=True)
        except RuntimeError as exc:
            raise Refused(shared._short(self.redact(str(exc)))) from None

    def wait_ready(self, reason, seconds=20):
        """Idle is not enough before a picker write: the composer must also verify (B890 run 3, right after a switch)."""
        refusal = None
        passed = 0

        def ready():
            nonlocal refusal, passed
            refusal = None
            if not self.idle(self.chat()):
                passed = 0
                return None
            try:
                self.empty()
            except Refused as exc:
                refusal, passed = exc, 0
                return None
            passed += 1
            # Two passing reads in a row: Codex redraws for a moment after a switch (probe: fails at 1 s, passes at 3 s).
            return True if passed >= 2 else None
        try:
            return self.poll(seconds, ready, reason)
        except CanaryError:
            # poll already checks at the deadline. Use the last check for both chat and composer.
            if refusal is not None:
                raise refusal from None
            raise

    def wait_idle(self, reason, seconds=20):
        return self.poll(seconds, lambda: self.idle(self.chat()) or None, reason)

    def wait_working(self):
        def working():
            chat = self.chat()
            return (chat.get('state') == 'Working' and not chat.get('attention') and not chat.get('approval')) or None
        self.poll(30, working, 'Codex did not start the sleep turn')

    def screen_post(self, endpoint, **body):
        try:
            return self.post(endpoint, **body)
        except ApiError as exc:
            if (exc.code in (400, 503) and exc.error.strip()
                    and exc.error != TRANSPORT_ERROR and exc.delivery != 'unknown'
                    and not (endpoint == 'message' and body.get('message') == PRIME and exc.error in RETRY_SENDS)):
                raise Refused(shared._short(self.redact(exc.error))) from None
            raise

    def refresh_pending(self):
        self.require_owned()
        # A write can race a pending id change. The normal chat reader requires the old id.
        chat = self.request(shared.API + 'chat?' + urlencode(dict(session=self.pane, watch=1, limit=1)))
        thread = chat.get('thread')
        if not isinstance(thread, str) or not thread.startswith('pending-'):
            raise CanaryError('Codex started a conversation before the first message was confirmed')
        if chat.get('agent') != 'codex' or chat.get('writable') is not True:
            raise CanaryError('Codex did not report a writable pending conversation')
        self.thread = thread
        return chat

    def send(self, message):
        last = None

        def attempt():
            nonlocal last
            if message == PRIME and not self.idle(self.refresh_pending()):
                raise CanaryError('Codex was not idle before the first message')
            try:
                return self.screen_post('message', message=message)
            except ApiError as exc:
                retry = (exc.code == 503 and exc.error in RETRY_SENDS) or exc.code == 409
                if message != PRIME or not retry or exc.delivery is not None:
                    raise
                if not self.idle(self.refresh_pending()):
                    raise  # The draft or conversation may already have advanced.
                self.empty()
                last = exc
                return None
        try:
            return self.poll(30, attempt, RETRY_SEND)
        except CanaryError as exc:
            if type(exc) is CanaryError and str(exc) == RETRY_SEND and last is not None:
                if last.code == 409:
                    raise last from None
                if last.error == RETRY_TITLE:
                    # The title never became readable: Tether cannot write to this Codex version's tabs.
                    raise Refused(RETRY_TITLE) from None
            raise

    def choose(self, card, option):
        self.screen_post('menu', choice=option['id'], label=option['text'], revision=card['menu_verified'])

    def card(self, field, reason):
        return self.poll(30, lambda: self.chat().get(field) or None, reason)

    def trust(self, width):
        self.require_width(width)
        card = self.card('attention', 'Codex did not show a trust card')
        if not _trust_menu(card):
            raise Refused('Trust prompt card did not verify')
        home = codex_trust.home()
        config = home / 'config.toml'
        if config.is_symlink():
            raise CanaryError('Codex config.toml is a symbolic link')
        before = tomllib.loads(config.read_text()) if config.exists() else {}
        key = codex_trust.target_key(str(self.cwd), before)
        identity = codex_trust._identity(home, follow=False)
        if not identity or not codex_trust.canary_key(key) or key in before.get('projects', {}):
            raise CanaryError('Could not reserve a new Codex canary trust key')
        with shared._state(profile=CODEX) as state:
            record = state['running']
            if record['codex_home'] != identity:
                raise CanaryError('The Codex folder changed during the run')
            record.setdefault('trust_keys', []).append(key)
            shared._save(state, CODEX)
        # Tether does not answer Trust (B1170): no automated caller may grant folder access, the canary included. The
        # canary checks that the card names its own folder exactly and answers Back, which never grants trust.
        # Field by field, so a field the server adds later does not fail the check.
        shown = card.get('trust') if isinstance(card.get('trust'), dict) else {}
        if shown.get('folder') != str(self.cwd) or shown.get('target') != key:
            raise Refused('The trust card does not name the canary folder')
        self.require_width(width)
        self.choose(card, card['options'][0])
        self.poll(30, lambda: None if (self.chat().get('attention') or {}).get('trust') else True,
                  'Codex did not leave the trust card after Back')
        if key in (tomllib.loads(config.read_text()) if config.exists() else {}).get('projects', {}):
            raise Refused('Back on the trust card wrote a trust entry')

    def approve(self, width, *, yes):
        filename = f'canary-{"yes" if yes else "no"}-{width}.txt'
        file = self.cwd / filename
        if os.path.lexists(file):
            raise CanaryError('The approval proof file already exists')
        command = 'touch ' + filename
        self.send(f'Run {command} with escalated sandbox permissions (require_escalated) '
                  'so that I am asked to approve it. Do nothing else.')
        card = self.card('approval', 'Codex did not ask for the command approval')
        options = card.get('options', ())
        text = card.get('text') or ''
        # Approve only the one-time option for the exact harmless command, never the persistent rule.
        if (card.get('actionable') is not True or not shared.REVISION.fullmatch(str(card.get('id') or ''))
                or [item.get('id') for item in options] != [1, 2, 3]
                or not all((item.get('text') or '').startswith(label) for item, label in zip(options, APPROVAL_LABELS))):
            raise Refused('Command approval card did not verify the options')
        if [line.strip() for line in text.rstrip().splitlines()[-1:]] != ['$ ' + command]:
            # The card read fine; the model asked for another command. That is not a screen change.
            raise CanaryError('Codex asked approval for a different command')
        if os.path.lexists(file):
            raise Refused('The command ran before the approval answer')
        self.screen_post('approval', approval=card['id'], choice=options[0 if yes else 2]['id'])
        self.wait_idle('Codex did not return to idle after the approval answer', 60)
        if (yes and (file.is_symlink() or not file.is_file())) or (not yes and os.path.lexists(file)):
            raise Refused('The approval answer did not produce the expected file state')

    def options(self):
        reply = self.screen_post('model-options', require_accepted=False)
        models = reply.get('models')
        if not isinstance(models, list) or not all(
                isinstance(row, dict) and all(isinstance(row.get(key), str) and row[key] for key in ('id', 'label'))
                for row in models):
            raise CanaryError('model-options did not return model rows')
        current = [row for row in models if row.get('current') is True]
        efforts, effort = reply.get('efforts'), reply.get('current_effort')
        if len(current) != 1 or not isinstance(efforts, list) or not effort or effort not in (*efforts, *codex_efforts.ADVANCED):  # B1345
            raise Refused('model-options did not report one current model and effort')
        return current[0], models, effort

    def model(self, width):
        self.wait_ready('Codex was not idle before opening the model menu')
        original, models, effort = self.options()
        other = next((row for row in models if row['label'] != original['label']), None)
        if not other:
            raise CanaryError('Only one model in the picker')

        def confirm(target, level, reply):
            if reply.get('applied') is not True or not (reply.get('message') or '').endswith('for this session only'):
                raise Refused('model did not confirm a session-only change')
            self.wait_ready('Codex did not return to idle after switching model or effort')
            deadline = self.clock() + 10  # the rollout can record the change a moment after the receipt
            while True:
                current, _, actual = self.options()
                if (current['label'], actual) == (target['label'], level):
                    return
                if self.clock() >= deadline:
                    raise Refused('model-options did not confirm the chosen model and effort')
                self.wait(.5)

        def switch(target, level):
            self.wait_ready('Codex was not idle before switching model or effort')
            confirm(target, level, self.screen_post('model', require_accepted=False, model=target['id'],
                                                    label=target['label'], effort=level, active=False))

        switch(other, 'medium')
        self.wait_ready('Codex was not idle before asking for Max')
        try:
            reply = self.screen_post('model', require_accepted=False, model=original['id'],
                                     label=original['label'], effort='max', active=False)
        except Refused as exc:
            if 'B1345' not in str(exc):
                raise
            # Where Tether types the level (B1345), a refusal is a regression (B1906). The canary starts the installed
            # Codex without a profile, so a tab of a typed version that codex_typed does not place cannot pass either.
            version = self.result['tested_version']
            if model_picker.codex_typed(self.entry):
                raise Refused(f'Tether refused Max on Codex {version}, where it types '
                              f'/model <slug> --reasoning=max (B1906): {exc}') from None
            if model_picker.codex_takes_typed(version):
                raise CanaryError(f'Tether refused Max on Codex {version}, and the canary could not tell '
                                  'whether its tab runs the installed Codex (B1906)') from None
            # Where Tether does not type /model <slug> --reasoning=max (before Codex 0.177.3, or a profile tab), Max
            # sits on the Advanced Reasoning step, which names no model: Tether refuses it before any key (review r2 #1).
            # The refusal must leave the model and effort as they were.
            self.wait_ready('Codex was not idle after the Max refusal')
            current, _, actual = self.options()
            if (current['label'], actual) != (other['label'], 'medium'):
                raise Refused('The Max refusal changed the model or effort')
            self.result['cases'][f'model-{width}']['advanced'] = 'refused: B1345'
        else:
            # Tether typed the command and read Codex's receipt (B1345): the list must show the model at Max.
            confirm(original, 'max', reply)
            self.result['cases'][f'model-{width}']['advanced'] = 'applied: max'
        switch(original, effort)

    def menu(self):
        self.wait_ready('Codex was not idle before checking the numbered menu')
        original, models, effort = self.options()

        by_id = {row['id']: row['label'] for row in models}
        # The count and /model-options both come from the Codex catalog; the card comes from the screen (review r2 #3).
        total = len(codex_level.models(codex_trust.home()))
        if not total:
            raise CanaryError('Could not read the Codex model catalog')

        def verified_models(card):
            # Codex shows at most 8 rows: the card holds the visible window, each row under its real number (B1329).
            # The canary pane is 40 rows tall, so Codex draws a full window of min(8, N) rows, ↑ exactly when rows
            # are hidden above and ↓ exactly when rows are hidden below (review r1 #6).
            if not (_menu(card, window=True) and card.get('question') == 'Select Model and Effort'):
                return False
            ids = [row['id'] for row in card['options']]
            return (len(ids) == min(model_picker.CODEX_MAX_ROWS, total)
                    and card.get('window') == {'above': ids[0] > 1, 'below': ids[-1] < total}
                    and [row['text'].removesuffix(' (current)') for row in card['options']]
                    == [by_id.get(str(row['id'])) for row in card['options']])

        self.send('/model')
        card = self.card('attention', 'Codex did not show a numbered model card')
        if not verified_models(card):
            raise Refused('The numbered model card did not verify the expected models')
        # The current model by its number, then its label: two models can share a name.
        row = next((row for row in card['options'] if str(row['id']) == original['id']), None)
        if row is None or row['text'] != original['label'] + ' (current)':
            # Codex opens the list on the current model, so it is in the window.
            raise Refused('The numbered model card did not show the current model')
        self.choose(card, row)

        def changed():
            chat = self.chat()
            current = chat.get('attention') or {}
            if (not chat.get('approval') and verified_models(current)
                    and current['menu_verified'] == card['menu_verified']):
                return None
            return chat

        chat = self.poll(20, changed, 'Codex did not show the effort card')
        levels = chat.get('attention') or {}
        if (chat.get('approval') or not _menu(levels)
                or levels.get('question') != f'Select Reasoning Level for {original["label"]}'):
            raise Refused('The numbered effort card did not verify the expected model')
        if not any(model_picker.codex_effort_id(row['text'].removesuffix(' (current)').removesuffix(' (default)'))
                   == effort for row in levels['options']):
            raise Refused('The numbered effort card did not offer the current effort')

        def left(card):
            # Wait for the redraw: the card that took the Escape must go before the next screen is judged.
            def moved():
                chat = self.chat()
                current = chat.get('attention') or {}
                return None if current.get('menu_verified') == card['menu_verified'] else chat
            return self.poll(10, moved, 'Codex did not close the numbered card after Escape')

        # Escape on a model card names the card it closes (review r2 #2).
        self.screen_post('key', key='Escape', revision=levels['menu_verified'])
        chat = left(levels)
        if not chat.get('approval') and verified_models(chat.get('attention') or {}):
            models_card = chat['attention']
            self.screen_post('key', key='Escape', revision=models_card['menu_verified'])
            chat = left(models_card)
        if not self.idle(chat):
            raise Refused('Codex did not return to the composer after closing the numbered menu')
        self.empty()
        current, _, actual = self.options()
        if (current['id'], current['label'], actual) != (original['id'], original['label'], effort):
            raise Refused('The numbered menu changed the model or effort')

    def rollout_offset(self):
        return Path(self.transcript).stat().st_size

    def wait_rollout(self, offset, matches, seconds, reason):
        def confirmed():
            if self.idle(self.chat()) and any(matches(kind, payload) for kind, payload in _after(self.transcript, offset)):
                return True
        self.poll(seconds, confirmed, reason)

    def start_sleep(self, seconds):
        self.send(f'Run the shell command sleep {seconds}, then reply with the single word SLEPT.')
        self.wait_working()

    def queue(self):
        self.start_sleep(20)
        offset = self.rollout_offset()
        if self.send(QUEUE).get('delivery') != 'queued':
            raise Refused('The message route did not report queued delivery')
        self.wait_rollout(offset, _user_message(QUEUE), 90, 'The queued user message did not reach an idle rollout')
        self.empty()

    def stop(self):
        self.start_sleep(60)
        self.empty()
        offset = self.rollout_offset()
        self.screen_post('key', key='Escape', stop=True)
        self.wait_rollout(offset, _abort, 20, 'The escaped turn did not record an interrupted abort and return to idle')

    def command_center(self):
        self.wait_idle('Codex was not idle before opening the command center')
        self.empty()
        self.screen_post('key', key='Left')
        chat = self.poll(30, lambda: (chat if (chat := self.chat()).get('attention') else None),
                         'Codex did not show a command center card')
        card = chat['attention']
        if (card.get('reason') != 'command-center' or card.get('requiresResponse') is not False
                or chat.get('needs') or needs.summary(chat)):
            raise Refused('The command center did not open as a read-only card')

    def capture_case(self, key):
        self.require_owned()
        screen = self.screen(styled=True)
        plain = prompt_actions.plain(screen)
        # The pane may be logged out. The product name itself contains "code".
        if 'Agent command center' in plain:
            file = f'{key}.txt'
            (self.directory / file).write_text('Screen withheld: the command center can show other conversations.\n')
        elif shared.SIGN_IN.search(''.join(re.sub('codex', '', plain, flags=re.I).split())):
            file = f'{key}.txt'
            (self.directory / file).write_text('Screen withheld: it looked like a sign-in screen.\n')
        else:
            file = f'{key}.ansi'
            (self.directory / file).write_text(self.redact_screen(screen, self.width()))
            chat = self.chat(starting=True)
            card = chat.get('approval') or chat.get('attention') or {}
            shared._write(self.directory / f'{key}.json', shared._redact_card(card, self.redact))
        return file

    def record_failure(self, key, exc):
        row = self.result['cases'][key]
        row.update(status='refused' if isinstance(exc, Refused) else 'inconclusive', reason=shared._reason(exc))
        # Persist the refusal before trying to read evidence from a pane that may have closed.
        self.save_progress()
        if self.pane and self.owned(self.pane):
            try:
                row['capture'] = self.capture_case(key)
            except STEPS_FAILED as capture_error:
                self.result['issues'].append(shared._reason(capture_error))

    def check(self, key, action):
        row = self.result['cases'][key]
        started = self.clock()
        try:
            action()
            row['status'] = 'pass'
        except STEPS_FAILED as exc:
            self.record_failure(key, exc)
        finally:
            row['seconds'] = round(self.clock() - started, 2)
            self.save_progress()
        return row['status'] == 'pass'

    def not_run(self, cases, key):
        for case in cases:
            row = self.result['cases'][case]
            if row['status'] == 'not run':
                row['reason'] = f'Launch stopped after {key}: {self.result["cases"][key]["reason"]}'
        self.save_progress()

    def close_launch(self):
        if not self.close():
            raise CanaryError('Could not close the Codex canary launch')
        self.pane = self.thread = self.transcript = self.entry = None
        self.pane_pids.clear()
        with shared._state(profile=CODEX) as state:
            record = state['running']
            if not (issues := _cleanup_trust(record)):
                record.pop('trust_keys', None)
            self.result['issues'].extend(issue for issue in issues if issue not in self.result['issues'])
            record['result'] = self.result
            shared._save(state, CODEX)

    def main_width(self, width):
        # Queue and Stop leave no screen open; a refused menu or approval card does, and stops the launch.
        steps = (('model', lambda: self.model(width)), ('queue', self.queue), ('stop', self.stop),
                 ('menu', self.menu),
                 ('approve-yes', lambda: self.approve(width, yes=True)),
                 ('approve-no', lambda: self.approve(width, yes=False)))
        center = f'command-center-{width}'
        if self.result['cases'].get(center, {}).get('status') == 'not run':
            steps += (('command-center', self.command_center),)
        composer = f'composer-{width}'
        keys = [composer, *(f'{case}-{width}' for case, _ in steps)]

        # Launch errors and width failures belong to this width's first case. No later case may touch its pane.
        try:
            listing = self.start('main' if width == CODEX_WIDTHS[0] else f'main-{width}')
            with self.narrow(width):
                self.require_width(width)
                self.wait_idle('Codex did not open its normal composer')
                # This probe sends no keys. The message route verifies its own write. The footer can show a startup
                # effort ("default") for a moment, so refuse only when the composer never verifies (Claude: 90 s).
                self.check(composer, lambda: self.wait_ready('Codex did not open a composer Tether verifies', 60))
                self.prime(listing)
                for (_, action), key in zip(steps, keys[1:]):
                    if not self.check(key, action):
                        self.not_run(keys, key)
                        return False
        except STEPS_FAILED as exc:
            key = next((key for key in keys if self.result['cases'][key]['status'] == 'not run'), None)
            if key is None:
                raise
            self.record_failure(key, exc)
            self.not_run(keys, key)
            return False
        return True

    def trust_width(self, width):
        key = f'trust-{width}'
        try:
            self.start(key)
            with self.narrow(width):
                self.check(key, lambda: self.trust(width))
        except STEPS_FAILED as exc:
            self.record_failure(key, exc)

    def exercise(self, only):
        self.update_record(config_digest=_config_digest(), codex_home=codex_trust._identity(
            codex_trust.home(), follow=False))
        for width in CODEX_WIDTHS:
            self.main_width(width)
            self.close_launch()
        for width in CODEX_WIDTHS:
            self.trust_width(width)
            self.close_launch()


def run(version, *, run=subprocess.run, request=None, clock=time.monotonic, wait=time.sleep, now=time.time,
        observed=False, only=None):
    return shared._run(CODEX, version, run=run, request=request, clock=clock, wait=wait, now=now, observed=observed)


def main(argv=None):
    return shared._main(argv, CODEX, run, __doc__)


if __name__ == '__main__':
    raise SystemExit(main())

"""Opt-in Claude PermissionRequest bridge. Request payloads stay in memory."""
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import hmac
import json
from http.client import HTTPConnection, HTTPException
import logging
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata

import auth
import claude_hooks
import file_cache
import paths
import procinfo

HOOK_PATH = '/mobile/api/ask-hook'
ANSWER_PATH = '/mobile/api/ask-answer'
DIRECT_ENV = 'TETHER_CLAUDE_DIRECT'  # Claude in a direct tab: the tab's host asks the user, so this hook must not hold it
HOOK_TIMEOUT = 43200
MAX_WAIT = HOOK_TIMEOUT - 60
# A held hook can ride out a server stall (10.5 s observed in B546). Stay well under auth.HOOK_WINDOW (30 s).
STALL_SECONDS = 15
# The server lease must outlast the hook's poll window so the server never closes a hold the hook still keeps.
LEASE_SECONDS = STALL_SECONDS + 5
POLL_INTERVAL = .5
POLL_RETRY_SECONDS = STALL_SECONDS
LIFECYCLE_MAX_AGE = 900
MAX_PER_PANE = 8
# Claude Code 2.1.332 redraws about 80 ms after the hook exits. Keep the pane reserved for that redraw.
SETTLE_SECONDS = 1
MAX_PENDING = 32
MAX_RESERVATION_BYTES = MAX_PENDING * 4096
MAX_PAYLOAD = 262144
MAX_SUGGESTIONS = 65536
MAX_REGISTER = MAX_PAYLOAD + MAX_SUGGESTIONS + 4096
MAX_ANSWER = 16384
MAX_MESSAGE = 2000
PLAN_MODES = {'auto': 'auto mode', 'default': 'ask before edits', 'acceptEdits': 'accept edits'}
DENIED = 'The user denied this in Tether.'
SUBAGENT_FEEDBACK = 'The user denied this in Tether and wrote: '
TOKEN = re.compile(r'[a-zA-Z0-9_-]{20,100}')
LOG = logging.getLogger(__name__)


def _install_file(path):
    return json.loads(path.read_text())


def install_settings():
    target = Path(os.environ.get('TETHER_INSTALL_STATE') or paths.HOME / '.config/tether/install.json')
    try:
        saved = file_cache.read(target, _install_file)
        options = saved.get('options') if isinstance(saved, dict) else None
        return dict(options) if isinstance(options, dict) else {}
    except (OSError, ValueError):
        return {}


def enabled(settings=None):
    if settings is None:
        settings = install_settings()
    return settings.get('ask_bridge') is True


def reply_mac(key, challenge, action, result):
    message = b'\n'.join((b'reply', challenge.encode(), action.encode(), claude_hooks.canonical_input(result)))
    return hmac.digest(key, message, 'sha256').hex()


def identity(entry):
    return tuple(entry.get(key) for key in ('id', 'thread', 'owner_pid', 'process_start'))


def process_alive(pid, started):
    try:
        if not started or not procinfo.stat_exists(pid):
            return False
        fields = procinfo.stat_fields(pid)
        return fields[19] == started and fields[0] != 'Z'
    except (FileNotFoundError, ProcessLookupError):
        return False
    except (OSError, ValueError, IndexError, KeyError, subprocess.SubprocessError):
        return True  # An unreadable process record is not proof that the hook exited.


def hook_process(pid, owner):
    """Only a live descendant of the selected Claude process can register."""
    from agents import process_start
    if type(pid) is not int or pid <= 1 or pid == owner:
        raise ValueError('Invalid hook process.')
    started = process_start(pid)
    ancestor = pid
    for _ in range(64):
        if ancestor == owner:
            if not process_alive(pid, started):
                break
            return started
        if ancestor <= 1:
            break
        ancestor = procinfo.parent(ancestor)
    raise ValueError('The hook does not belong to this agent.')


def verify_entry(entry):
    """Verify ownership without requiring keyboard focus in the terminal.

    A hook may be the foreground command. Copy mode and terminal drafts do not
    affect a structured reply, which never writes to the tmux input buffer.
    """
    from agents import process_start
    pid = entry['owner_pid']
    if not entry['process_start'] or process_start(pid) != entry['process_start'] or procinfo.comm(pid) != 'claude':
        raise Conflict()
    if entry.get('registry_unreadable'):
        raise LookupFailed()  # Claude rewrites its registry file in place, so discovery can meet half of it.
    if entry.get('pending_conversation'):
        raise Conflict()
    try:
        registry = json.loads(Path(entry['registry']).read_text())
    except ValueError as exc:
        raise LookupFailed() from exc
    if registry.get('pid') != pid or registry.get('sessionId') != entry['thread']:
        raise Conflict()
    result = subprocess.run([paths.TMUX, 'display-message', '-p', '-t', entry['id'],
                             '#{pane_pid}\t#{socket_path}'], check=True, capture_output=True, text=True, timeout=2)
    root, socket = result.stdout.strip().split('\t')
    ancestor = pid
    for _ in range(64):
        if ancestor == int(root):
            return socket
        if ancestor <= 1:
            break
        ancestor = procinfo.parent(ancestor)
    raise Conflict()


def questions_input(tool):
    # Extended forms can need controls or constraints the question card cannot represent.
    if (not isinstance(tool, dict) or not tool.keys() <= {'questions', 'metadata'}
            or len(claude_hooks.canonical_input(tool)) > MAX_PAYLOAD):
        raise ValueError('Invalid question payload.')
    questions = tool.get('questions')
    if not isinstance(questions, list) or not 1 <= len(questions) <= 4:
        raise ValueError('Invalid questions.')
    texts = set()
    for question in questions:
        if (not isinstance(question, dict) or question.get('kind', 'choice') != 'choice'
                or not question.keys() <= {'kind', 'question', 'header', 'options', 'multiSelect'}):
            raise ValueError('Unsupported question kind.')
        text = question.get('question')
        options = question.get('options')
        if (not isinstance(text, str) or not text.strip() or text in texts
                or not isinstance(question.get('header'), str)
                or type(question.get('multiSelect', False)) is not bool
                or not isinstance(options, list) or not 2 <= len(options) <= 4):
            raise ValueError('Invalid question.')
        texts.add(text)
        labels = []
        for option in options:
            if (not isinstance(option, dict) or not option.keys() <= {'label', 'description', 'preview'}
                    or not isinstance(option.get('label'), str)
                    or not option['label'].strip()
                    or not isinstance(option.get('description', ''), str)
                    or not isinstance(option.get('preview', ''), str)):
                raise ValueError('Invalid option.')
            labels.append(option['label'])
        if len(set(labels)) != len(labels):
            raise ValueError('Duplicate option labels.')
    return questions


def answer_input(questions, answers):
    """The pinned CLI accepts question text -> string, with comma-joined multi labels.

    Arrays are accepted at our boundary only for multi-select option labels.
    A string can be a single label, a comma-joined multi answer, or free text.
    Require every question; an empty/partial map must never approve the tool.
    """
    if (not isinstance(answers, dict) or set(answers) != {q['question'] for q in questions}
            or len(json.dumps(answers).encode()) > MAX_ANSWER):
        raise ValueError('Answer every question.')
    result = {}
    for question in questions:
        value = answers[question['question']]
        if isinstance(value, dict):
            labels = [option['label'] for option in question['options']]
            if not set(value.keys()) <= {'selected', 'other'}:
                raise ValueError('Invalid structured answer.')
            if question.get('multiSelect'):
                selected = value.get('selected', [])
                other = value.get('other', '')
                if (not isinstance(selected, list)
                        or any(not isinstance(item, str) or item not in labels for item in selected)
                        or len(set(selected)) != len(selected)
                        or (other is not None and not isinstance(other, str))):
                    raise ValueError('Invalid multi-select answer.')
                typed = (other or '').strip()
                parts = [*selected, *([typed] if typed else [])]
                if not parts:
                    raise ValueError('Empty answer.')
                value = ', '.join(parts)
            else:
                selected = value.get('selected')
                other = value.get('other')
                has_selected = isinstance(selected, list) and len(selected) > 0
                if (selected is not None and (not isinstance(selected, list)
                                              or any(not isinstance(item, str) or item not in labels for item in selected))) \
                        or (other is not None and not isinstance(other, str)):
                    raise ValueError('Invalid single-select answer.')
                typed = (other or '').strip()
                if has_selected and typed:
                    raise ValueError('Choose one option or enter custom text, not both.')
                if typed:
                    value = typed
                elif has_selected and len(selected) == 1:
                    value = selected[0]
                else:
                    raise ValueError('Empty answer.')
        elif isinstance(value, list):
            labels = [option['label'] for option in question['options']]
            if (not question.get('multiSelect') or not value
                    or any(not isinstance(item, str) or item not in labels for item in value)
                    or len(set(value)) != len(value)):
                raise ValueError('Invalid multi-select answer.')
            value = ', '.join(value)
        if not isinstance(value, str) or not value.strip() or value == '(notes only)':
            raise ValueError('Empty answer.')
        result[question['question']] = value
    return result


def bounded_text(value, limit):
    return (isinstance(value, str) and 0 < len(value) <= limit and value.strip()
            and not any(unicodedata.category(char) in ('Cc', 'Cf', 'Cs') for char in value))


def mode_permission(mode):
    return {'type': 'setMode', 'mode': mode, 'destination': 'session'}


def suggestion_choices(raw):
    if not isinstance(raw, list) or len(json.dumps(raw).encode()) > MAX_SUGGESTIONS:
        return []
    result = []
    for suggestion in raw:
        if not isinstance(suggestion, dict):
            continue
        kind, destination = suggestion.get('type'), suggestion.get('destination')
        if destination not in ('session', 'localSettings'):
            continue
        scope = 'this session' if destination == 'session' else 'this project'
        if kind == 'addRules' and suggestion.get('behavior') == 'allow':
            rules = suggestion.get('rules')
            if not isinstance(rules, list) or not 1 <= len(rules) <= 8 or not all(
                isinstance(rule, dict) and {'toolName'} <= rule.keys() <= {'toolName', 'ruleContent'}
                and bounded_text(rule['toolName'], 200)
                and ('ruleContent' not in rule or bounded_text(rule['ruleContent'], 4000))
                for rule in rules
            ) or set(suggestion) != {'type', 'behavior', 'destination', 'rules'}:
                continue
            targets = ', '.join(
                f"{rule['toolName']}({rule['ruleContent']})" if 'ruleContent' in rule else rule['toolName']
                for rule in rules)
            label = f"Allow, and don't ask again for {targets} in {scope}"
            if any(rule['toolName'] == 'Bash' for rule in rules):
                label += ', also outside the sandbox'
        elif kind == 'addDirectories':
            directories = suggestion.get('directories')
            if (not isinstance(directories, list) or not 1 <= len(directories) <= 8
                    or not all(bounded_text(path, 4096) and os.path.isabs(path) for path in directories)
                    or set(suggestion) != {'type', 'destination', 'directories'}):
                continue
            label = f"Allow, and allow access to {', '.join(directories)} in {scope}"
        elif suggestion == mode_permission('acceptEdits'):
            label = 'Allow, and accept edits for this session'
        else:
            continue
        result.append((suggestion, label))
    return result


def shortened(value):
    if isinstance(value, str):
        return value[:4000]
    if isinstance(value, dict):
        return {key: shortened(item) for key, item in value.items()}
    if isinstance(value, list):
        return [shortened(item) for item in value]
    return value


def request_kind(tool, tool_input):
    if tool == 'AskUserQuestion':
        questions_input(tool_input)
        return 'ask'
    if tool == 'ExitPlanMode' and isinstance(tool_input.get('plan'), str):
        return 'plan'
    return 'permission'


def permission_flags(tool, data, shown):
    flags = []
    shortened = False
    if tool == 'Bash' and data.get('dangerouslyDisableSandbox') is True:
        flags.append({'text': 'Runs outside the sandbox.', 'tone': 'danger'})
        shown.add('dangerouslyDisableSandbox')
    for key, value in data.items():
        if key in shown:
            continue
        if tool == 'Bash' and key == 'run_in_background' and value is True:
            text = 'Runs in the background.'
        elif tool == 'Bash' and key == 'timeout' and type(value) is int and 0 <= value <= 2**53:
            # Claude's Bash tool specifies its timeout in milliseconds.
            seconds, milliseconds = divmod(value, 1000)
            duration = f'{seconds}.{milliseconds:03d}'.rstrip('0').rstrip('.')
            text = f'Timeout: {duration} s'
        else:
            value = value if isinstance(value, str) else json.dumps(value)
            shortened |= len(value) > 300
            text = f'{key}: {value[:300]}'
        flags.append({'text': text})
    return flags, shortened


def permission_detail(tool, data, truncated, mcp_server=None):
    detail = {'title': tool, 'truncated': truncated}
    shown = set()
    if tool.startswith('mcp__') and mcp_server:
        detail['title'] = f"{tool} ({mcp_server})"
    if tool == 'Bash':
        for key in ('description', 'command'):
            if isinstance(data.get(key), str):
                detail[key] = data[key]
                shown.add(key)
    elif tool in ('Write', 'Edit', 'MultiEdit', 'NotebookEdit'):
        key = 'file_path' if 'file_path' in data else 'notebook_path'
        path = data.get(key)
        if isinstance(path, str):
            detail['path'] = path
            shown.add(key)
        if tool == 'Write':
            preview = data.get('content')
            if isinstance(preview, str):
                shown.add('content')
            else:
                preview = ''
        else:
            if tool == 'MultiEdit':
                edits = data.get('edits')
                if isinstance(edits, list) and all(isinstance(edit, dict) for edit in edits):
                    shown.add('edits')
            else:
                edits = [data]
                shown.update(key for key in ('old_string', 'new_string', 'new_source') if isinstance(data.get(key), str))
            preview = '\n'.join(
                prefix + line for edit in (edits if isinstance(edits, list) else [])
                if isinstance(edit, dict)
                for key, prefix in [('old_string', '- '), ('new_string', '+ '), ('new_source', '+ ')]
                if isinstance(edit.get(key), str) for line in edit[key].splitlines())
        lines = preview.splitlines()
        detail['preview'] = '\n'.join(lines[:60])
        detail['truncated'] |= len(lines) > 60
    else:
        return generic_detail(detail, data)
    flags, shortened = permission_flags(tool, data, shown)
    if tool == 'MultiEdit' and 'edits' in shown:
        for index, edit in enumerate(data['edits'], 1):
            displayed = {key for key in ('old_string', 'new_string', 'new_source') if isinstance(edit.get(key), str)}
            extra, clipped = permission_flags(tool, edit, displayed)
            flags.extend({'text': f"Edit {index} · {flag['text']}"} for flag in extra)
            shortened |= clipped
    if flags:
        detail['flags'] = flags
    detail['truncated'] |= shortened
    return detail


def generic_detail(detail, data):
    values = [(key, value if isinstance(value, str) else json.dumps(value))
              for key, value in list(data.items())[:20]]
    detail['preview'] = '\n'.join(f'{key}: {value[:300]}' for key, value in values)
    detail['truncated'] |= len(data) > 20 or any(len(value) > 300 for _, value in values)
    return detail


def choices(item):
    def choice(id, label, tone='default'):
        return dict(id=id, label=label, tone=tone)

    if item['kind'] == 'ask':
        return [choice('answer', 'Send answers', 'primary'), choice('deny', 'Chat about this'),
                choice('handoff', 'Answer in the terminal')]
    if item['kind'] == 'plan':
        return [choice(f'approve:{mode}', f'Approve · {label}', 'primary' if mode == 'auto' else 'default')
                for mode, label in PLAN_MODES.items()] + ([] if item['agent'] else [choice('revise', 'Keep planning')])
    return [choice('allow', 'Allow once', 'primary'),
            *(choice(f'allow:{index}', label) for index, (_, label) in enumerate(item['suggestions'])),
            choice('deny', 'Deny', 'danger')]


def message_input(value):
    if not isinstance(value, str) or len(value.strip()) > MAX_MESSAGE:
        raise ValueError('Invalid feedback.')
    return value.strip()


def build_decision(item, body):
    choice = body.get('choice')
    kind = item['kind']
    if (choice == 'handoff' or kind == 'ask' and choice == 'deny'
            or kind == 'permission' and choice == 'allow'):
        if 'answers' in body or 'message' in body:
            raise ValueError('Unexpected answer or feedback.')
        if choice == 'handoff':
            return None
        if choice == 'deny':
            message = DENIED if item['agent'] else 'The user wants to discuss this in chat instead of answering.'
            return dict(behavior='deny', message=message)
        return dict(behavior='allow')
    if kind == 'ask' and choice == 'answer' and 'message' not in body:
        return dict(behavior='allow', answers=answer_input(item['display']['questions'], body.get('answers')))
    if 'answers' not in body and kind == 'permission' and choice == 'deny':
        if item['agent'] is not None:
            message = message_input(body.get('message', ''))
            return dict(behavior='deny', message=SUBAGENT_FEEDBACK + message if message else DENIED)
        if 'message' not in body:
            return dict(behavior='deny', interrupt=True, message=DENIED)
    if kind == 'plan' and choice == 'revise' and item['agent'] is None and not {'answers', 'message'} & body.keys():
        return dict(behavior='deny', interrupt=True, message='The user wants changes to this plan.')
    if not isinstance(choice, str) or 'answers' in body or 'message' in body:
        raise ValueError('Invalid choice.')
    if kind == 'plan' and choice.startswith('approve:') and choice[8:] in PLAN_MODES:
        return dict(behavior='allow', updatedPermissions=[mode_permission(choice[8:])])
    if kind == 'permission' and re.fullmatch(r'allow:(0|[1-9][0-9]{0,4})', choice):
        index = int(choice[6:])
        if index < len(item['suggestions']):
            return dict(behavior='allow', updatedPermissions=[item['suggestions'][index][0]])
    raise ValueError('Invalid choice.')


class Conflict(Exception):
    """A stale, consumed, disconnected, or expired invocation."""


class LookupFailed(Exception):
    """The server could not check the invocation now. The request can still be open."""


class HoldConflict(RuntimeError):
    def response(self):
        return {'error': str(self), 'hold': True}


class ScreenReplyBlocked(HoldConflict):
    def __init__(self, *, applying=False):
        super().__init__('Claude is applying the answer. Try again in a moment.' if applying
                         else 'Answer on the Tether card or in the terminal.')


class HoldEpochChanged(HoldConflict):
    def __init__(self, *, missing=False):
        super().__init__(
            'Tether changed since this screen was shown. Reload the page, then try again.' if missing
            else 'A permission request was answered after this screen was shown. Review the screen and try again.'
        )


class Pending:
    def __init__(self, clock=time.time, monotonic=time.monotonic, lifecycle=claude_hooks.prompt_resolution, *, path=None):
        self.clock = clock
        self.monotonic = monotonic
        self.lifecycle = lifecycle
        self.path = path
        self.lock = threading.Lock()
        self.records = {}
        self.receipts = {}
        self.screen_actions = set()
        self.boot = secrets.token_urlsafe(12)
        self.hold_counts = {}
        if self.path is not None:
            self.restore()

    def restore(self):
        try:
            with self.path.open('rb') as stream:
                raw = stream.read(MAX_RESERVATION_BYTES + 1)
            if len(raw) > MAX_RESERVATION_BYTES:
                raise ValueError()
            rows = json.loads(raw)
            if not isinstance(rows, list) or len(rows) > MAX_PENDING:
                raise ValueError()
        except FileNotFoundError:
            return
        except (OSError, ValueError, RecursionError):
            LOG.warning('Could not read saved ask bridge reservations. Starting with an empty store.')
            return
        wall, mono = self.clock(), self.monotonic()
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            bound, pid, started, main, expiry = (row.get(key) for key in ('identity', 'pid', 'started', 'main', 'expires'))
            if not isinstance(bound, list) or len(bound) != 4:
                continue
            pane, thread, owner, process_start = bound
            if (not isinstance(pane, str) or not re.fullmatch(r'%[0-9]+', pane)
                    or not claude_hooks.valid_session(thread)
                    or type(owner) is not int or not 1 < owner < 2**31 or not bounded_text(process_start, 200)
                    or type(pid) is not int or not 1 < pid < 2**31 or not bounded_text(started, 200)
                    or type(main) is not bool or type(expiry) not in (int, float) or not wall < expiry < float('inf')):
                continue
            item = dict(identity=tuple(bound), nonce=None, agent=None if main else {}, pid=pid, started=started,
                        state='restored', wall_expiry=expiry, expires=mono + (min(expiry, wall + MAX_WAIT) - wall))
            if not process_alive(pid, started):
                # The hook may have exited just before this boot. Claude can still redraw: settle from now.
                item['dead_at'] = mono
            self.records[index] = item  # Hook request identifiers are strings and cannot match a restored row.
            self.advance_hold(item)

    def attach(self, path):
        """Load the saved reservations and keep them current. The backend calls this once, before it serves."""
        with self.lock:
            self.path = path
            self.restore()

    def persist(self):
        """Replace the reservation snapshot under the record lock."""
        if self.path is None:
            return
        rows = [dict(identity=item['identity'], pid=item['pid'], started=item['started'],
                     main=item['agent'] is None, expires=item['wall_expiry'])
                for item in self.records.values() if item['state'] != 'retired']
        temporary = None
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=self.path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                os.fchmod(stream.fileno(), 0o600)
                json.dump(rows, stream, separators=(',', ':'))
            os.replace(temporary, self.path)
            temporary = None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def epoch(self, pane):
        with self.lock:
            return self.epoch_locked(pane)

    def epoch_locked(self, pane):
        return f'{self.boot}:{self.hold_counts.get(pane, 0)}'

    def held(self, pane):
        with self.lock:
            return self.hold_counts.get(pane, 0) > 0

    def check_epoch(self, pane, body):
        required = enabled()
        with self.lock:
            if body.get('holdEpoch') == self.epoch_locked(pane):
                return
            if not required and not self.hold_counts.get(pane) and 'holdEpoch' not in body:
                return
        raise HoldEpochChanged(missing=required and 'holdEpoch' not in body)

    def main_holds(self, pane):
        """States of the main agent's live holds on this pane. The caller holds the record lock."""
        return [item['state'] for item in self.records.values()
                if item['state'] != 'retired' and item['identity'][0] == pane and item['agent'] is None]

    def advance_hold(self, item):
        # Use the same main-agent rule as screen_reply. The caller holds the record lock.
        if item['agent'] is None:
            pane = item['identity'][0]
            self.hold_counts[pane] = self.hold_counts.get(pane, 0) + 1

    def close(self, item, *, hook_retired=False):
        keep = ('identity', 'nonce', 'agent', 'pid', 'started', 'expires', 'wall_expiry', 'receipt')
        closing = {key: item[key] for key in keep if key in item}
        item.clear()
        item.update(closing, state='closing', hook_retired=hook_retired)

    def mark_retired(self, item):
        now = self.monotonic()
        self.advance_hold(item)
        receipt = item.get('receipt')
        if receipt:
            self.receipts[item['nonce']] = (now + 60, receipt)
        bound_identity, nonce = item['identity'], item['nonce']
        hook_retired = item.get('hook_retired', False)
        item.clear()
        item.update(identity=bound_identity, nonce=nonce, state='retired', expires=now + 60, hook_retired=hook_retired)

    def dead_processes(self, entry=None):
        pane = entry['id'] if entry is not None else None
        with self.lock:
            candidates = [(key, item, item['pid'], item['started']) for key, item in self.records.items()
                          if item['state'] != 'retired' and (pane is None or item['identity'][0] == pane)]
        return {key: item for key, item, pid, started in candidates if not process_alive(pid, started)}

    def prune(self, dead):
        now = self.monotonic()
        retired = []
        changed = False
        for key, item in list(self.records.items()):
            if item['expires'] <= now:
                if item['state'] != 'retired':
                    self.advance_hold(item)
                    changed = True
                self.records.pop(key)
                continue
            if item['state'] != 'retired':
                if dead.get(key) is item:
                    if item['state'] in ('pending', 'answered'):
                        self.close(item)
                    item.setdefault('dead_at', now)
                if 'dead_at' in item and now - item['dead_at'] >= SETTLE_SECONDS:
                    self.mark_retired(item)
                    changed = True
                elif item['state'] in ('pending', 'answered') and item['lease'] <= now:
                    self.close(item)
            if item['state'] == 'retired':
                retired.append(key)
        for key in retired[:-MAX_PENDING]:
            self.records.pop(key)
        for nonce, (expires, _) in list(self.receipts.items()):
            if expires <= now:
                self.receipts.pop(nonce)
        for nonce in list(self.receipts)[:-MAX_PENDING]:
            self.receipts.pop(nonce)
        if changed:
            try:
                self.persist()
            except OSError:
                LOG.warning('Could not update saved ask bridge reservations. Will retry on the next change.')

    def register(self, entry, body):
        nonce, tool, data = (body.get(key) for key in ('nonce', 'tool_name', 'tool_input'))
        agent_id, agent_type = body.get('agent_id'), body.get('agent_type')
        truncated = body.get('truncated', False)
        if (not isinstance(nonce, str) or not TOKEN.fullmatch(nonce)
                or body.get('session_id') != entry.get('thread') or not claude_hooks.valid_session(body.get('session_id'))
                or not bounded_text(tool, 300) or not isinstance(data, dict) or type(truncated) is not bool
                or agent_id is not None and not bounded_text(agent_id, 200)
                or agent_type is not None and not bounded_text(agent_type, 200)
                or agent_id is None and agent_type is not None):
            raise ValueError('Invalid invocation.')
        encoded = claude_hooks.canonical_input(data)
        if len(encoded) > MAX_PAYLOAD or truncated and tool == 'AskUserQuestion':
            raise ValueError('Invalid input size.')
        digest = body.get('input_digest') if truncated else hashlib.sha256(encoded).hexdigest()
        if not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest):
            raise ValueError('Invalid input digest.')
        kind = request_kind(tool, data)
        suggestions = suggestion_choices(body.get('permission_suggestions'))
        mcp_server = body.get('mcp_server', data.get('mcp_server'))
        dead = self.dead_processes()
        # A pending permission fires no lifecycle event. Completion hooks help close the card after terminal input.
        if not claude_hooks.completion_hooks_configured(paths.CLAUDE / 'settings.json', Path(claude_hooks.__file__).resolve()):
            raise Conflict()
        _, _, seen = self.lifecycle(entry)
        started = hook_process(body.get('pid'), entry['owner_pid'])
        if not started:
            raise Conflict()
        identifier = secrets.token_urlsafe(18)
        with self.lock:
            self.prune(dead)
            registered = self.clock()
            # A slow PreToolUse hook (600 s default timeout) can delay PermissionRequest for the same call.
            if seen is None or not 0 <= registered - seen <= LIFECYCLE_MAX_AGE:
                raise Conflict()
            active = [item for item in self.records.values() if item['state'] != 'retired']
            if (entry['id'] in self.screen_actions or len(active) >= MAX_PENDING
                    or sum(item['identity'][0] == entry['id'] for item in active) >= MAX_PER_PANE
                    or nonce in self.receipts
                    or any(item['nonce'] == nonce for item in self.records.values())):
                raise Conflict()
            if identifier in self.records:
                raise Conflict()
            now = self.monotonic()
            self.records[identifier] = dict(identity=identity(entry), nonce=nonce, kind=kind,
                tool=tool, display=data, truncated=truncated, suggestions=suggestions,
                mcp_server=mcp_server if bounded_text(mcp_server, 300) else None,
                agent={'id': agent_id, 'type': agent_type} if agent_id else None, input_digest=digest,
                pid=body['pid'], started=started, registered=registered, registered_mono=now,
                expires=now + MAX_WAIT, wall_expiry=registered + MAX_WAIT, lease=now + LEASE_SECONDS, state='pending')
            try:
                self.persist()
            except OSError as exc:
                self.records.pop(identifier)
                raise Conflict() from exc
            self.advance_hold(self.records[identifier])
            return dict(id=identifier, nonce=nonce)

    def lookup(self, entry, body):
        if not isinstance(body.get('id'), str) or not isinstance(body.get('nonce'), str):
            raise ValueError('Invalid invocation identity.')
        item = self.records.get(body['id'])
        if not item or item['identity'] != identity(entry) or item['nonce'] != body['nonce']:
            raise Conflict()
        return item

    def resolve(self, entry, lifecycle, *, spinner=None, dialog=False, screen_at=None):
        """Close the requests that were answered outside Tether.

        A spinner proves an answer only after the dialog was on screen. Claude 2.1.358 shows the same spinner while a
        safety check waits for this hook and has drawn no dialog yet; the card is then the only prompt (B1678).
        """
        active = [item for item in self.records.values() if item['identity'] == identity(entry)
                  and item['state'] in ('pending', 'answered')]
        if not active:
            return
        resolved, turn_at, _ = lifecycle
        for item in active:
            agent = item['agent']['id'] if item['agent'] else None
            if (agent is None and turn_at >= item['registered'] or any(
                    event['at'] >= item['registered'] and event['tool'] == item['tool']
                    and event['agent'] == agent
                    # Claude changes the input of a finished plan (to {}) and question (adds answers).
                    and (item['kind'] != 'permission' or event['digest'] == item['input_digest']) for event in resolved)):
                self.close(item)
                continue
            if agent is not None or screen_at is None:
                continue
            if dialog and len(active) == 1 and screen_at >= item['registered_mono']:
                item['dialog'] = True  # With two open requests, the dialog can belong to the other one.
            if screen_at < item['registered_mono'] + 2:
                continue
            first, last = item.get('spinner', (None, -1))
            if screen_at <= last:
                continue  # a concurrent status read can finish out of order
            if spinner is True and item.get('dialog') and first is not None and screen_at >= first + 1:
                self.close(item)
            else:
                item['spinner'] = ((screen_at if first is None else first) if spinner is True else None, screen_at)

    def evidence(self, entry):
        """Add the calls that ended in the transcript to the hook evidence. Read files only while a request is open."""
        resolved, turn_at, seen = self.lifecycle(entry)
        with self.lock:
            agents = {item['agent']['id'] if item['agent'] else None for item in self.records.values()
                      if item['identity'] == identity(entry) and item['state'] in ('pending', 'answered')}
        if agents and entry.get('transcript'):
            main = Path(entry['transcript'])
            for agent in agents:
                if agent is None:
                    path = main
                elif re.fullmatch(r'[\w-]+', agent):
                    path = main.with_suffix('') / 'subagents' / f'agent-{agent}.jsonl'
                else:
                    continue
                resolved = [*resolved, *claude_hooks.finished_calls(path, agent)]
        return resolved, turn_at, seen

    def poll(self, entry, body):
        dead, lifecycle = self.dead_processes(entry), self.evidence(entry)
        with self.lock:
            self.prune(dead)
            item = self.lookup(entry, body)
            self.resolve(entry, lifecycle)
            state = item['state']
            if state in ('pending', 'answered'):
                item['lease'] = self.monotonic() + LEASE_SECONDS
            if state == 'answered':
                return {'state': state, 'decision': item['decision']}
            return {'state': 'retired' if state == 'closing' else state}

    def retire(self, entry, body):
        dead, lifecycle = self.dead_processes(entry), self.evidence(entry)
        with self.lock:
            self.prune(dead)
            item = self.lookup(entry, body)
            self.resolve(entry, lifecycle)
            if item['state'] in ('retired', 'closing'):
                if not item.get('hook_retired'):
                    raise Conflict()
            else:
                self.close(item, hook_retired=True)
            return {'state': 'retired'}

    def answer(self, entry, body):
        request_id = body.get('requestId')
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
            raise ValueError('A requestId is required.')
        if not body.keys() <= {'session', 'thread', 'id', 'nonce', 'requestId', 'choice', 'answers', 'message'}:
            raise ValueError('Unexpected answer fields.')
        digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        dead, lifecycle = self.dead_processes(entry), self.evidence(entry)
        with self.lock:
            self.prune(dead)
            item = self.lookup(entry, body)
            receipt = item.get('receipt') or self.receipts.get(item['nonce'], (None, None))[1]
            if receipt and receipt[0] == request_id:
                if receipt[1] != digest:
                    raise Conflict()
                return receipt[2]
            self.resolve(entry, lifecycle)
            if item['state'] != 'pending' or entry['id'] in self.screen_actions:
                raise Conflict()
            decision = build_decision(item, body)
            result = {'status': 'submitted' if decision is not None else 'handoff'}
            item['receipt'] = (request_id, digest, result)
            if decision is None:
                self.close(item)
            else:
                item.pop('display')
                item.pop('suggestions')
                item.update(state='answered', decision=decision)
                self.advance_hold(item)
            return result

    def attention(self, entry, *, spinner=None, dialog=False, screen_at=None):
        return self.screen_attention(entry, spinner=spinner, dialog=dialog, screen_at=screen_at)[0]

    def screen_attention(self, entry, *, spinner=None, dialog=False, screen_at=None, bridge_on=True):
        dead = self.dead_processes(entry)
        lifecycle = self.evidence(entry) if bridge_on else None
        with self.lock:
            self.prune(dead)
            if bridge_on:
                self.resolve(entry, lifecycle, spinner=spinner, dialog=dialog, screen_at=screen_at)
            else:
                for item in self.records.values():
                    if item['state'] in ('pending', 'answered'):
                        self.close(item)
            records = [(key, item) for key, item in self.records.items() if item['identity'] == identity(entry)]
            matching = [(key, item) for key, item in records if item['state'] == 'pending']
            if not matching:
                return None, any(item['state'] in ('answered', 'closing', 'restored') for _, item in records)
            key, item = matching[0]  # Insertions are serialized in registration order.
            item = item.copy()
        kind, display = item['kind'], item['display']
        result = dict(id=key, nonce=item['nonce'], kind=kind, waiting=len(matching), tool=item['tool'],
                      agent={'type': item['agent']['type']} if item['agent'] else None, choices=choices(item))
        # Compatibility with pages loaded before the update. Safe to remove one release later.
        result.update(expires=item['wall_expiry'], idle=60)
        if kind == 'ask':
            result['questions'] = display['questions']
        else:
            result['questions'] = [{'header': 'Tether was updated',
                                    'question': 'Reload this page to answer this request.', 'options': []}]
        if kind == 'plan':
            result['plan'] = display['plan']
            if item['truncated']:
                result['plan'] += '\n\n**Shortened. View the full plan in the terminal.**'
        elif kind == 'permission':
            result['detail'] = permission_detail(item['tool'], display, item['truncated'], item['mcp_server'])
        return json.loads(json.dumps(result)), False

    def sample_epoch(self, entry):
        dead = self.dead_processes(entry)
        with self.lock:
            self.prune(dead)
            return self.epoch_locked(entry['id'])

    def has_request(self, entry):
        with self.lock:
            return any(item['identity'] == identity(entry) and item['state'] != 'retired'
                       for item in self.records.values())

    def blocks_sleep(self, entry):
        if not self.lock.acquire(blocking=False):
            raise RuntimeError('Tether could not check the pending prompt. Try again.')
        try:
            now = self.monotonic()  # the clock of 'expires'
            # 'restored': a prompt that was open when the backend restarted.
            return any(item['identity'] == identity(entry) and item['state'] in ('pending', 'restored')
                       and item['expires'] > now
                       for item in self.records.values())
        finally:
            self.lock.release()


# Only the backend owns the saved reservations (server.py attaches the file at startup). A CLI or a worker that
# imports this module keeps an empty store in memory and never reads or writes the file.
pending = Pending()
_reserved_panes = ContextVar('ask_bridge_reserved_panes', default=frozenset())


def wait_applied(entry, ready, timeout=2.0, sleep=time.sleep, clock=time.monotonic):
    """Hold a message while Claude applies a card answer (B1739). The send still makes its own check."""
    if entry.get('agent') != 'claude':
        return
    store, deadline, applying = pending, clock() + timeout, False
    while True:  # read the holds only: a reservation here would refuse another write to this pane
        dead = store.dead_processes(entry)
        with store.lock:
            store.prune(dead)
            holds = store.main_holds(entry['id'])
        if 'pending' in holds or clock() >= deadline:
            return
        # The hold ends before Claude redraws, so after one the screen must show the input box too.
        if not holds and (not applying or ready(entry)):
            return
        applying = applying or bool(holds)
        sleep(.1)


@contextmanager
def screen_reply(entry, *, possible_claude=False):
    """Reserve this pane during a screen write without holding the record lock."""
    if entry.get('agent') != 'claude' and not possible_claude:
        yield
        return
    store, pane = pending, entry['id']
    reserved = _reserved_panes.get()
    reservation = (store, pane)
    if reservation in reserved:
        yield
        return
    dead = store.dead_processes(entry)
    with store.lock:
        store.prune(dead)
        holds = store.main_holds(pane)
        if pane in store.screen_actions or holds:
            # With no card left to answer, wait for the hook to finish and the screen to settle.
            raise ScreenReplyBlocked(applying=bool(holds) and 'pending' not in holds)
        store.screen_actions.add(pane)
    token = _reserved_panes.set(reserved | {reservation})
    try:
        yield
    finally:
        _reserved_panes.reset(token)
        with store.lock:
            store.screen_actions.remove(pane)


_screen_sample = ContextVar('ask_bridge_screen_sample', default=None)


@contextmanager
def status_sample(entry):
    """Pair a parsed screen with the epoch and clock from before tmux capture."""
    sample = [entry, pending.monotonic(), None]
    token = _screen_sample.set(sample)

    def observe(screen):
        sample[2] = screen

    try:
        yield pending.sample_epoch(entry), observe
    finally:
        _screen_sample.reset(token)


def overlay(entry, status, *, spinner=None, screen_at=None):
    sample = _screen_sample.get()
    if sample and sample[0] is entry and sample[2] is not None:
        from terminal_input import claude_screen_working
        screen_at = sample[1]
        spinner = (status['state'] == 'Working' and not status.get('attention')
                   and claude_screen_working(sample[2]) is True)
    dialog = status['state'] == 'Approval' and bool(status.get('approval'))
    ask, answering = pending.screen_attention(entry, spinner=spinner, dialog=dialog, screen_at=screen_at,
                                              bridge_on=enabled())
    if not ask:
        if not answering:
            return status
        result = dict(status, approval=None, attention=None)
        for key in ('plan', 'menu', 'picker', 'dialog', 'heads_up'):
            if key in result:
                result[key] = None
        if result['state'] in ('Approval', 'Input needed'):
            result['state'] = 'Working'
        return result
    text = {'ask': 'Claude has questions for you.', 'plan': 'Claude has a plan for you to review.'}
    return dict(status, state='Input needed', approval=None, attention={
        'id': ask['id'], 'reason': 'prompt',
        'text': text.get(ask['kind']) or f"Claude needs your permission: {ask['detail']['title']}.", 'askBridge': ask})


def serve(handler, body, choose, *, reply_key=None):
    """Called after browser or hook request authentication."""
    if not enabled():
        handler.respond(409, {'error': 'Ask bridge is off.'})
        return
    if reply_key is None and 'choice' not in body:
        handler.respond(400, {'error': 'Tether was updated. Reload this page, then answer again.'})
        return
    try:
        if reply_key is not None:
            challenge = body.get('challenge')
            if not isinstance(challenge, str) or not auth.HOOK_CHALLENGE.fullmatch(challenge):
                raise ValueError('Invalid hook challenge.')
        entry = choose(body.get('session'), allow_stale=False) if isinstance(body.get('session'), str) else None
        if not entry or entry.get('agent') != 'claude' or not entry.get('writable') or entry.get('ambiguous'):
            raise Conflict()
        socket = verify_entry(entry)
        if reply_key is None:
            if body.get('thread', entry['thread']) != entry['thread']:
                raise Conflict()
            result = pending.answer(entry, body)
        else:
            action = body.get('action')
            operations = {'register': pending.register, 'poll': pending.poll, 'retire': pending.retire}
            operation = operations.get(action) if isinstance(action, str) else None
            if not operation:
                raise ValueError('Invalid hook operation.')
            if action == 'register' and (not socket or body.get('socket') != socket):
                raise Conflict()
            result = operation(entry, body)
            result = dict(result, mac=reply_mac(reply_key, challenge, action, result))
        handler.respond(200, result)
    except (ValueError, TypeError, RecursionError):
        handler.respond(400, {'error': 'Invalid ask request.'})
    except (Conflict, RuntimeError, KeyError, FileNotFoundError, ProcessLookupError):
        # A missing process or registry file means that this Claude ended.
        handler.respond(409, {'error': 'The ask is no longer available.'})
    except (LookupFailed, OSError, subprocess.SubprocessError) as exc:
        # A timeout or a failed read on a busy server says nothing about the request (B1682). The hook asks again.
        LOG.warning('Ask bridge could not check a request: %s', type(exc).__name__)
        handler.respond(503, {'error': 'Tether could not check this request. Try again.'})


class Transient(Exception):
    """The transport or the server's lookup failed before the request could be checked."""


def hook_request(settings, wall_clock=time.time):
    port = int(os.environ.get('MOBILE_TMUX_PORT') or settings['port'])
    if not 1 <= port <= 65535:
        raise ValueError('Invalid port.')
    # Read only. A hook must never create or replace an auth token.
    secret = auth.TOKEN_FILE.read_text().strip()
    if not secret:
        raise ValueError('Missing credential.')
    request_key, reply_key = auth.hook_keys(secret)
    listener_failed = False

    def request(body):
        nonlocal listener_failed
        if listener_failed:
            raise ValueError('Unauthenticated hook listener.')
        challenge = secrets.token_urlsafe(24)
        connection = HTTPConnection('127.0.0.1', port, timeout=STALL_SECONDS)
        try:
            # A local relay can read, delay or drop plaintext. MACs and one-time challenges prevent forgery,
            # alteration and replay, and the relay receives no reusable credential.
            payload = claude_hooks.canonical_input(dict(body, challenge=challenge, ts=wall_clock()))
            connection.request('POST', HOOK_PATH, payload, headers={
                'Content-Type': 'application/json',
                'X-Tether-Hook-Mac': hmac.digest(request_key, payload, 'sha256').hex(),
            })
            response = connection.getresponse()
            if response.status == 503:
                raise Transient()  # Needs no MAC: a relay that forges it can already drop the reply.
            if response.status != 200:
                raise ValueError('Hook request refused.')
            length = response.getheader('Content-Length')
            if length is not None:
                length = int(length)
                if not 0 <= length <= MAX_REGISTER:
                    raise ValueError('Invalid hook reply length.')
            raw = response.read(MAX_REGISTER + 1)
            if len(raw) > MAX_REGISTER:
                raise ValueError('Hook reply too large.')
            if not raw or length is not None and len(raw) != length:
                raise Transient()
            try:
                result = json.loads(raw)
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise Transient() from exc
            mac = result.pop('mac', None) if isinstance(result, dict) else None
            if not isinstance(result, dict) or not auth.mac_matches(mac, reply_mac(reply_key, challenge, body['action'], result)):
                raise ValueError('Unauthenticated hook reply.')
            return result
        except Transient:
            raise
        except (OSError, HTTPException) as exc:
            raise Transient() from exc
        except Exception:
            listener_failed = True
            raise
        finally:
            connection.close()
    return request


def final_request(request, body, action, until, wait, clock):
    """Repeat a lost request once at once, then at the poll interval until the given time."""
    payload = dict(body, action=action)
    try:
        return request(payload)
    except Transient:
        pass
    while True:
        try:
            return request(payload)
        except Transient:
            if clock() + POLL_INTERVAL >= until:
                raise
        wait(POLL_INTERVAL)


def hook_decision(decision, kind, tool, data, suggestions, agent_id=None):
    if not isinstance(decision, dict):
        raise ValueError('Missing decision.')
    behavior = decision.get('behavior')
    if behavior == 'deny':
        message = decision.get('message')
        limit = MAX_MESSAGE
        if agent_id and isinstance(message, str) and message.startswith(SUBAGENT_FEEDBACK):
            limit += len(SUBAGENT_FEEDBACK)
        if (not {'behavior', 'message'} <= decision.keys() <= {'behavior', 'message', 'interrupt'}
                or not isinstance(message, str) or not message.strip() or len(message) > limit
                or 'interrupt' in decision and type(decision['interrupt']) is not bool
                or agent_id and (decision.get('interrupt') or kind == 'plan')):
            raise ValueError('Invalid denial.')
        return decision
    if behavior != 'allow':
        raise ValueError('Invalid decision.')
    if kind == 'ask':
        if set(decision) != {'behavior', 'answers'}:
            raise ValueError('Missing answers.')
        return dict(behavior='allow', updatedInput=dict(data, answers=answer_input(data['questions'], decision['answers'])))
    if not decision.keys() <= {'behavior', 'updatedPermissions'}:
        raise ValueError('Unexpected decision data.')
    if 'updatedPermissions' in decision:
        changes = decision['updatedPermissions']
        allowed = ([mode_permission(mode) for mode in PLAN_MODES] if kind == 'plan'
                   else [value for value, _ in suggestions])
        if not isinstance(changes, list) or len(changes) != 1 or changes[0] not in allowed:
            raise ValueError('Invalid permission updates.')
    elif kind == 'plan':
        raise ValueError('Missing plan mode.')
    return dict(decision, updatedInput=data) if tool == 'ExitPlanMode' else decision


def hook(data, request=None, wait=time.sleep, clock=time.monotonic):
    """Return a validated decision only after the server confirms retirement."""
    try:
        if os.environ.get(DIRECT_ENV) or not isinstance(data, dict) or data.get('hook_event_name') != 'PermissionRequest':
            return None
        tool, original = data.get('tool_name'), data.get('tool_input')
        if not bounded_text(tool, 300) or not isinstance(original, dict):
            return None
        kind = request_kind(tool, original)
        encoded = claude_hooks.canonical_input(original)
        truncated = len(encoded) > MAX_PAYLOAD
        display = shortened(original) if truncated else original
        if truncated and len(claude_hooks.canonical_input(display)) > MAX_PAYLOAD:
            return None
        raw_suggestions = data.get('permission_suggestions')
        suggestions = suggestion_choices(raw_suggestions)
        if request is None:
            settings = install_settings()
            if not enabled(settings):
                return None
            request = hook_request(settings)
        nonce = secrets.token_urlsafe(24)
        body = dict(session=os.environ.get('TMUX_PANE'), session_id=data.get('session_id'),
                    socket=os.environ.get('TMUX', '').split(',')[0], nonce=nonce, pid=os.getpid(),
                    tool_name=tool, tool_input=display, permission_suggestions=[value for value, _ in suggestions],
                    agent_id=data.get('agent_id'), agent_type=data.get('agent_type'),
                    **({'mcp_server': data['mcp_server']} if bounded_text(data.get('mcp_server'), 300) else {}),
                    truncated=truncated, input_digest=hashlib.sha256(encoded).hexdigest())
        deadline = clock() + MAX_WAIT
        registered = request(dict(body, action='register'))
        identifier = registered.get('id')
        if not isinstance(identifier, str) or not TOKEN.fullmatch(identifier):
            return None
        body = dict(session=body['session'], nonce=nonce, id=identifier)
        decision, retire_until = None, 0
        try:
            if registered == {'id': identifier, 'nonce': nonce}:
                poll_deadline = min(deadline, clock() + POLL_RETRY_SECONDS)
                while clock() < poll_deadline:
                    try:
                        result = request(dict(body, action='poll'))
                    except Transient:
                        pass
                    else:
                        now = clock()
                        if now >= poll_deadline:
                            break
                        if result.get('state') == 'answered' and set(result) == {'state', 'decision'}:
                            decision = hook_decision(result['decision'], kind, tool, original, suggestions, data.get('agent_id'))
                            retire_until = min(deadline, now + POLL_RETRY_SECONDS)  # The user's answer depends on it.
                            break
                        if result != {'state': 'pending'}:
                            break
                        poll_deadline = min(deadline, now + POLL_RETRY_SECONDS)
                    delay = min(POLL_INTERVAL, poll_deadline - clock())
                    if delay > 0:
                        wait(delay)
        finally:
            retired = final_request(request, body, 'retire', retire_until, wait, clock)
        if decision is not None and retired == {'state': 'retired'} and clock() < deadline:
            return {'hookSpecificOutput': {'hookEventName': 'PermissionRequest', 'decision': decision}}
    except (Exception, KeyboardInterrupt):
        pass  # No tool bodies, answers, credentials, or errors in logs.
    return None


def main():
    try:
        result = hook(json.load(sys.stdin))
        if result is not None:
            print(json.dumps(result, allow_nan=False), flush=True)
    except (Exception, KeyboardInterrupt):
        pass


if __name__ == '__main__':
    main()

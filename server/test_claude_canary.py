"""The canary runs against fake HTTP and tmux with a controlled clock."""
import unittest_isolated  # noqa: F401
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import agents
from backlog import is_open as backlog_item_is_open
import canary_fix
import claude_canary as canary
import paths
import push
import terminal_input

FIXTURES = Path(__file__).with_name('fixtures')
PREVIEWS = FIXTURES / 'claude_2.1.334_ask_preview'
REDRAWN = FIXTURES / 'claude_canary' / 'redrawn-preview-120.ansi'
VERSION = '2.1.336'
NEXT_VERSION = '2.1.337'
PREVIEW_REJECTION = "Only an option's label and description are shown here, not previews."
PANE, SPLIT, OTHER = '%1', '%2', '%3'
IDLE = '────────────\n❯\n────────────\n'
LOGIN_CODE = '1234-5678'
SERVER_PID = 300
OTHER_SESSION = 'tether-canary-20261203-112100-deadbeef'


class Clock:
    now = 1_733_200_000

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class World:
    def __init__(self, clock, *, version=VERSION, width=140, refusal=None, refusal_screen=REDRAWN, fail=None,
                 changed_ask=None, model_failure=None, model_width=120, bridge=False, preview_rejection=None,
                 late_preview_rejection=False, preemptive_wrap=False):
        self.clock, self.version, self.width, self.full_width = clock, version, width, width
        self.refusal, self.fail = refusal, fail
        self.refusal_screen = refusal_screen
        self.changed_ask = changed_ask
        self.preview_rejection = preview_rejection
        self.late_preview_rejection = late_preview_rejection
        self.preemptive_wrap = preemptive_wrap
        self.rejection = None
        self.retry_ask = None
        self.model_failure, self.model_width = model_failure, model_width
        self.model = '1'
        self.models = [('1', 'Haiku'), ('2', 'Haiku'), ('3', 'Sonnet'), ('4', 'Opus')]
        self.commands, self.writes, self.chat_reads = [], [], []
        self.running_records = []
        self.start_commands = {}
        self.split_commands = []
        self.session = None
        self.server_pid = SERVER_PID
        self.kill_blocked = False
        self.foreign_joined = False
        self.thread = str(uuid4())
        self.options = {OTHER: {'@tether_canary': OTHER_SESSION}}
        self.pane_pids = {PANE: 321, SPLIT: 322, OTHER: 323}
        self.agent, self.stage, self.count = 'shell', 'idle', 0
        self.bridge = bridge
        self.message_hold_at = None
        self.hook_card_at = None
        self.hold_epoch = 'fixture:1'

    def tmux(self, args, **_):
        _, command, *words = args
        self.commands.append(args[1:])
        pane = words[words.index('-t') + 1] if '-t' in words else None
        out, code = '', 0
        if command == 'new-session':
            self.session = words[words.index('-s') + 1]
            self.work = Path(words[words.index('-c') + 1])
            self.options[PANE] = {}
            out = PANE
            if words[words.index('-F') + 1] == '#{pane_id}|#{pane_pid}|#{pid}':
                running = canary._read(canary._store() / 'state.json')['running']
                assert running['session'] == self.session and running['work'] == str(self.work)
                assert 'pane' not in running
                # Detached sessions start at 80 columns unless the canary sizes them (B1752).
                assert words[words.index('-x'):words.index('-x') + 4] == ['-x', '120', '-y', '40']
                out = f'{PANE}|{self.pane_pids[PANE]}|{self.server_pid}'
                assert words[words.index(';'):] == [';', 'set-option', '-p', '-t', f'={self.session}:',
                                                    '@tether_canary', self.session]
                self.options[PANE]['@tether_canary'] = self.session
        elif command == 'set-option':
            self.options[pane][words[-2]] = words[-1]
        elif command == 'display-message' and words[-1] == '#{pane_width}':
            out = str(self.width)
        elif command == 'display-message' and words[-1] == '#{pane_pid}':
            out = str(self.pane_pids[pane])
        elif command == 'display-message':
            session = OTHER_SESSION if pane == OTHER and not self.foreign_joined else self.session
            fields = dict(pid=self.server_pid)
            if pane in self.options:
                fields.update(pane_id=pane, session_name=session, pane_pid=self.pane_pids[pane])
                fields.update(self.options[pane])
            out = re.sub(r'#\{([^}]+)\}', lambda match: str(fields.get(match[1], '')), words[-1])
        elif command == 'split-window':
            self.width -= int(words[words.index('-l') + 1]) + 1
            self.options[SPLIT] = {}
            out = SPLIT
            if words[words.index('-F') + 1] == '#{pane_id}|#{pane_pid}':
                running = canary._read(canary._store() / 'state.json')['running']
                assert running['split_pending'] and running['server_pid'] == self.server_pid
                self.start_commands[SPLIT] = ' '.join(words[words.index('-F') + 2:])
                assert self.start_commands[SPLIT] == running['split_pending']
                self.split_commands.append(self.start_commands[SPLIT])
                out = f'{SPLIT}|{self.pane_pids[SPLIT]}'
        elif command == 'capture-pane':
            out = self.screen()
        elif command == 'list-panes':
            assert words == ['-s', '-t', pane, '-F',
                             '#{pane_id}|#{pane_pid}|#{@tether_canary}|#{pane_start_command}|#{pid}']
            if pane == f'={self.session}:' and (panes := [key for key in self.options
                                                         if key != OTHER or self.foreign_joined]):
                out = '\n'.join(f'{key}|{self.pane_pids[key]}|{self.options[key].get("@tether_canary", "")}|'
                                f'{self.start_commands.get(key, "")}|{self.server_pid}' for key in panes)
            else:
                return subprocess.CompletedProcess(args, 1, '', f"can't find session: {pane[1:-1]}\n")
        elif command == 'if-shell':
            assert words[:3] == ['-F', '-t', pane]
            if pane not in self.options:
                return subprocess.CompletedProcess(args, 1, '', f"can't find pane: {pane}\n")
            session = OTHER_SESSION if pane == OTHER and not self.foreign_joined else self.session
            fields = dict(pid=self.server_pid, pane_pid=self.pane_pids[pane], session_name=session,
                          pane_start_command=self.start_commands.get(pane, ''))
            fields.update(self.options[pane])
            condition = re.sub(r'#\{([a-z_@]+)\}', lambda match: str(fields.get(match[1], '')), words[3])
            condition = re.sub(r'#\{==:([^,{}]*),([^,{}]*)\}',
                               lambda match: str(int(match[1] == match[2])), condition)
            while '#{&&:' in condition:
                condition, count = re.subn(r'#\{&&:([01]),([01])\}',
                                           lambda match: str(int(match[1] == match[2] == '1')), condition)
                assert count, condition
            assert condition in ('0', '1')
            if condition == '1':
                if words[4] == f'kill-pane -t {pane}':
                    if not self.kill_blocked:
                        del self.options[pane]
                        if pane == SPLIT:
                            self.width = self.full_width
                else:
                    assert words[4] == f'set-option -p -t {pane} @tether_canary {self.session}'
                    self.options[pane]['@tether_canary'] = self.session
        elif command == 'kill-pane':
            del self.options[pane]
            if pane == SPLIT:
                self.width = self.full_width
        elif command == 'kill-session':
            assert pane == '=' + self.session and self.options[PANE]['@tether_canary'] == self.session
            del self.options[PANE]
        else:
            raise AssertionError(args)
        return subprocess.CompletedProcess(args, code, out + '\n')

    def launch(self, entry, agent, *, run, arguments):
        assert (entry['agent'], agent, arguments) == ('shell', 'claude', ('--model', 'haiku'))
        assert (entry['pane_pid'], entry['pane_start']) == (321, 'start-tick')
        assert self.options[PANE] == {'@tether_canary': self.session, '@tether_role': 'canary', '@chat_name_by': 'tether',
                                      '@chat_name': f'Claude canary {VERSION}'}
        self.agent = agent
        self.stage = 'startup problem' if self.fail in ('login', 'login URL', 'wrapped code', 'startup error') else 'idle'
        folder = paths.CLAUDE / 'sessions'
        folder.mkdir(parents=True, exist_ok=True)
        (folder / '123.json').write_text(json.dumps(dict(pid=123, kind='interactive', entrypoint='cli',
            version=self.version, tmux=f'fake-tmux.{PANE}', cwd=str(self.work), sessionId=self.thread)))
        self.file = agents.claude_transcript(str(self.work), self.thread)
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.file.touch()

    def transcript(self, role, part):
        with self.file.open('a') as stream:
            stream.write(json.dumps(dict(type=role, message=dict(content=[part]))) + '\n')

    def wait(self, seconds):
        self.clock.advance(seconds)
        if self.rejection and self.clock() >= self.retry_ask_at - .5:
            self.transcript('user', self.rejection)
            self.rejection = None
        if self.retry_ask and self.clock() >= self.retry_ask_at:
            self.transcript('assistant', self.retry_ask)
            self.retry_ask = None

    def screen(self):
        if self.stage == 'model dialog':
            return f'\x1b[1mSwitch model?\x1b[0m\n{self.work}\n{paths.HOME}/private\n'
        if self.stage == 'startup problem':
            if self.fail == 'login':
                return f'Si\x1b[1mGN IN\x1b[0m to Claude from {self.work}\nOne-time code {LOGIN_CODE}\n'
            if self.fail == 'login URL':
                return f'Open ht\x1b[1mtps://example.invalid/{LOGIN_CODE}\x1b[0m\n'
            if self.fail == 'wrapped code':
                return 'Your co\nde: 123456\n'
            return f'Unable to open {self.work}'
        if self.stage not in ('menu', 'ticked'):
            return IDLE
        if self.refusal == (self.case, self.width):
            if self.fail == 'wrapped paths':
                screen = self.refusal_screen.read_text()
                for path, split, padding in ((str(paths.HOME), 8, ''), (str(self.work), len(str(paths.HOME)) + 2, '界')):
                    cells = self.width - split - (2 if padding else 0)
                    screen += f'{padding}{"x" * cells}{path[:split]}\x1b[1m\n{path[split:]}\x1b[0m/private\n'
                return screen
            if self.fail == 'styled paths':
                home = str(paths.HOME)
                return self.refusal_screen.read_text() + f'{home[:4]}\x1b[1m{home[4:]}/private\n' + \
                    f'{self.work.parent}/\x1b[0m{self.work.name}\n'
            return self.refusal_screen.read_text() + f'{paths.HOME}/private\n{self.work}\n'
        return 'Enter to select · Esc to cancel\n'

    def card(self):
        if self.refusal == (self.case, self.width):
            self.parser_entry = dict(agent='claude', id=PANE, thread=self.thread, transcript=str(self.file))
            self.verified = terminal_input.verified_numbered_menu(self.parser_entry, self.screen())
            assert not self.verified
            att = terminal_input.attention(self.parser_entry, self.screen(), False, now=self.clock(),
                                           styled_screen=self.screen())
            return dict(att or {}, id='private-card-id', internal={'promptId': 'private-prompt-id',
                        'value': str(self.work)})
        q = self.question
        options = [dict(id=i, text=option['label'], detail=option['description'], preview=option.get('preview', ''),
                        kind='option') for i, option in enumerate(q['options'], 1)]
        options.append(dict(id=len(options) + 1, text='Type something.', kind='free'))
        options.append(dict(id=len(options) + 1, text='Chat about this', kind='chat'))
        if self.fail == 'labels':
            options[0]['text'] += ' (changed)'
        return dict(reason='menu', menu_verified=self.revision, question=q['question'], options=options,
                    ask_current=dict(multi=q['multiSelect'], options=[dict(option, checked=i == 0 and self.stage == 'ticked')
                                                                     for i, option in enumerate(options)]))

    def hook_card(self):
        questions = json.loads(json.dumps(self.questions))
        for question in questions:
            question.setdefault('multiSelect', False)
            for option in question['options']:
                option.setdefault('description', '')
                option.setdefault('preview', '')
        if self.fail == 'hook labels':
            questions[0]['options'][0]['label'] += ' (changed)'
        return dict(kind='ask', tool='AskUserQuestion', id=f'bridge-{self.count}', nonce='private-nonce',
                    choices=[{'id': 'answer'}], questions=questions)

    def request(self, path, body=None):
        route = urlsplit(path)
        endpoint = route.path.removeprefix(canary.API)
        thread = self.thread if self.agent == 'claude' else None
        if endpoint == 'sessions':
            return {'sessions': [dict(id=PANE, agent=self.agent, thread=thread, writable=bool(thread))]}
        if endpoint == 'chat':
            query = parse_qs(route.query)
            assert query['watch'] == ['1'] and query['session'] == [PANE]
            self.chat_reads.append(self.clock())
            running = canary._read(canary._store() / 'state.json')['running']
            identity = {key: value for key, value in running.items()
                        if key in ('pane', 'pane_pid', 'server_pid', 'session', 'work', 'split', 'split_pid')}
            if not self.running_records or identity != self.running_records[-1]:
                self.running_records.append(identity)
            chat = dict(thread=thread, state='Idle', holdEpoch=self.hold_epoch)
            if self.agent == 'shell' and len(self.chat_reads) == 1:
                raise canary.ApiError('/mobile/api/chat', 503)  # a new shell pane has no conversation yet
            if self.stage == 'startup problem':
                return dict(chat, attention={'reason': 'login'}, state='Input needed')
            if self.stage in ('held', 'menu') and self.hook_card_at is not None and self.clock() >= self.hook_card_at:
                self.stage = 'held'
                return dict(chat, attention={'askBridge': self.hook_card()}, state='Input needed')
            if self.stage == 'settling':
                if self.clock() < self.message_hold_at + 1.5:
                    return dict(chat, state='Working', busy=True)
                self.stage = 'idle'
            if self.stage == 'model hold' and self.clock() >= self.message_hold_at + 1.5:
                self.stage = 'idle'
                chat['holdEpoch'] = self.hold_epoch = 'fixture:2'
            if self.stage == 'native opening':
                self.stage = 'menu'
            if self.stage in ('menu', 'ticked'):
                return dict(chat, attention=self.card(), state='Input needed')
            if self.stage == 'model dialog':
                key = 'approval' if self.model_failure == 'approval' else 'attention'
                return dict(chat, state='Input needed', **{key: {'id': 'private-card-id', 'text': str(self.work)}})
            if self.stage == 'model settling':
                self.stage = 'idle'
                return dict(chat, state='Working', busy=True)
            if self.stage == 'model busy':
                return dict(chat, state='Working', busy=True)
            if self.stage == 'priming' and self.clock() >= self.primed_at:
                self.transcript('assistant', dict(type='text', text='OK'))
                self.stage = 'idle'
            return chat
        assert body['session'] == PANE and body['thread'] == self.thread
        assert self.options[PANE].get('@tether_canary') == self.session
        if endpoint in ('menu', 'pick', 'model-options', 'model'):
            assert body['holdEpoch'] == self.hold_epoch
        self.writes.append((self.width, endpoint, body))
        if self.fail == 'hold' and endpoint in ('menu', 'pick'):
            raise canary.ApiError('/mobile/api/' + endpoint, 409, hold=True)
        model_failure = self.model_failure if self.width == self.model_width else None
        if endpoint == 'model-options':
            if self.fail == 'model hold' and self.message_hold_at is None:
                self.message_hold_at = self.clock()
                self.stage = 'model hold'
                raise canary.ApiError(path, 409, hold=True)
            if model_failure == 'server timeout options':
                raise canary.ApiError(path, 503, error=canary.TRANSPORT_ERROR)
            # The real picker opens only on an idle agent (model_picker.open_picker).
            if self.stage in ('model settling', 'model busy'):
                raise canary.ApiError(path, 503, error='The agent is working. Change the model when it is idle.')
            if self.stage == 'model dialog':
                raise canary.ApiError(path, 503, error='The agent is waiting for you. Change the model when it is idle.')
            assert self.stage == 'idle'
            models = self.models[:1] if model_failure == 'only one' else self.models
            return {'models': [dict(id=model, label=label, current=model == self.model) for model, label in models]}
        if endpoint == 'model':
            assert self.stage == 'idle'
            model, label = body['model'], body['label']
            assert body == dict(session=PANE, thread=self.thread, holdEpoch=self.hold_epoch, model=model, label=dict(self.models)[model],
                                effort=None, active=False)
            if model_failure == 'timeout':
                raise TimeoutError
            if model_failure == 'server timeout model':
                raise canary.ApiError(path, 503, error=canary.TRANSPORT_ERROR)
            if model_failure == 'connection':
                raise ConnectionError
            if model_failure == 'version refusal':
                raise canary.ApiError(path, 400, error=f'Claude Code {self.version} may have changed the model picker.')
            if model_failure == 'other model':
                raise canary.ApiError(path, 503, error='Claude asked to switch to Opus, not Sonnet. Nothing changed.')
            if model_failure in ('attention', 'route refusal', 'blocked options') or (model_failure == 'approval' and model == '1'):
                self.stage = 'model dialog'
                if model_failure == 'route refusal':
                    raise canary.ApiError(path, 503, error='Could not confirm the model change')
            else:
                self.stage = 'model busy' if model_failure == 'idle timeout' else 'model settling'
            if model_failure != 'wrong current':
                self.model = model
            return {'applied': True, 'message': f'Set model to {label} for this session only'}
        if endpoint == 'message':
            assert self.stage == 'idle'
            if self.fail == 'message hold' and self.count == 1 and self.message_hold_at is None:
                self.message_hold_at = self.clock()
                self.stage = 'settling'
                raise canary.ApiError(path, 409, hold=True)
            if body['message'] == 'Reply with the single word OK.':
                self.stage = 'priming'
                self.primed_at = self.clock() + .5
                return {'accepted': True}
            if self.fail == 'foreign join':
                self.foreign_joined = True
            questions = json.loads(body['message'].split('Input: ', 1)[1])['questions']
            self.case = next(name for name in canary.ASKS if questions == canary.ask_input(name))
            self.count += 1
            self.revision = f'{self.count:064x}'
            self.tool_id = f'tool-{self.count}'
            retry = self.preview_rejection is not None and self.case in ('preview', 'wrap')
            if retry and self.preemptive_wrap and self.case == 'wrap':
                # Claude 2.1.339 saw the rejection earlier in the session and drops the previews at once.
                retry = False
                for question in questions:
                    for option in question['options']:
                        option.pop('preview', None)
            if retry:
                rejected = dict(type='tool_use', id=self.tool_id, name='AskUserQuestion', input={'questions': questions})
                self.transcript('assistant', rejected)
                self.transcript('assistant', rejected)
                rejection = dict(type='tool_result', tool_use_id=self.tool_id, is_error=True,
                                 content=f' <tool_use_error>InputValidationError: {self.preview_rejection}'
                                         '</tool_use_error>')
                if self.late_preview_rejection:
                    self.rejection = rejection
                else:
                    self.transcript('user', rejection)
                for question in questions:
                    for option in question['options']:
                        option.pop('preview', None)
                self.tool_id += '-retry'
            if self.case == self.changed_ask:
                questions = canary.ask_input('plain')
            if self.fail == 'reworded' and self.case == 'plain':
                questions[0]['question'] = 'Which hue?'
            if self.fail == 'shortened' and self.case == 'plain84':
                questions[0]['question'] = 'Which option should we select?'
            if self.fail == 'single' and self.case == 'multi':
                questions[0]['multiSelect'] = False
            self.question = questions[0]
            if self.fail == 'trailing':
                questions = [dict(self.question, question=self.question['question'] + '  ', options=[
                    dict(option, label=option['label'] + '  ') for option in self.question['options']])]
            if self.fail != 'no ask':
                ask = dict(type='tool_use', id=self.tool_id, name='AskUserQuestion', input={'questions': questions})
                if retry:
                    self.retry_ask, self.retry_ask_at = ask, self.clock() + 1.5
                else:
                    self.transcript('assistant', ask)
                self.questions = questions
                if self.fail == 'delayed hook':
                    self.stage = 'menu'
                    self.hook_card_at = self.clock() + 2
                elif self.fail == 'held' or self.bridge and self.fail != 'missing hook':
                    self.stage = 'held'
                    self.hook_card_at = self.clock()
                else:
                    self.stage = 'native opening'
        elif endpoint == 'ask-answer':
            assert self.stage == 'held'
            if self.fail == 'answer refused':
                raise canary.ApiError(path, 400, error='Invalid choice.')
            if self.fail == 'answer transport':
                raise canary.ApiError(path, 400, error=canary.TRANSPORT_ERROR)
            if self.fail == 'answer unavailable':
                raise canary.ApiError(path, 503, error='Tether could not check this request. Try again.')
            if self.fail == 'answer status':
                return {'status': 'handoff'}
            self.transcript('user', dict(type='tool_result', tool_use_id=self.tool_id,
                                         content=json.dumps(body['answers'], ensure_ascii=False)))
            if self.fail != 'stale hook':
                self.stage = 'idle'
            return {'status': 'submitted'}
        elif endpoint == 'pick' and body['then'] == 'Space':
            assert self.stage == 'menu'
            self.stage = 'ticked'
        elif endpoint in ('menu', 'pick'):
            assert self.stage == ('menu' if endpoint == 'menu' else 'ticked')
            label = self.question['options'][0]['label']
            if self.fail == 'result':
                label, identifier = 'unrelated', self.tool_id
            elif self.fail == 'old result':
                identifier = 'previous'
            else:
                identifier = self.tool_id
            self.transcript('user', dict(type='tool_result', tool_use_id=identifier, content=[dict(type='text', text=label)]))
            self.stage = 'idle'
            if self.fail == 'unmarked':
                del self.options[PANE]['@tether_canary']
            if self.fail == 'reused server' and self.count == 1:
                self.server_pid += 1
        else:
            raise AssertionError(path)
        return {'accepted': True}


def _screens_pass(rows, version, directory, parent=None):
    for row in rows.values():
        row.update(status='pass', reason='')
    return rows


class CanaryTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = self.root / 'home'
        for key, value in dict(HOME=home, CONFIG=home / 'config', CACHE=home / 'cache',
                               TETHER=home / '.tether', CLAUDE=home / '.claude').items():
            self.enterContext(patch.object(paths, key, value))
        self.enterContext(patch.object(agents, 'HOME', home))
        self.enterContext(patch.object(paths, 'SCOPE_TMUX', False))
        self.bridge_enabled = self.enterContext(patch.object(canary.ask_bridge, 'enabled', return_value=False))
        self.screen_check = self.enterContext(patch.object(canary.Trial, 'screen_check', side_effect=_screens_pass))
        self.clock = Clock()
        self.items = []
        self.enterContext(patch.object(canary.backlog, 'add', side_effect=self.add))
        self.enterContext(patch.object(canary.backlog, 'has_id', side_effect=lambda item: item in self.items))
        self.enterContext(patch.object(canary.backlog, 'is_open', side_effect=lambda item: item in self.items))
        self.process_start = self.enterContext(patch.object(canary, '_process_start', return_value='start-tick'))
        self.kill = self.enterContext(patch.object(canary.os, 'kill', return_value=None))
        self.spawn = Mock(return_value=Mock(pid=999, poll=Mock(return_value=None)))
        self.notify = Mock(return_value=1)
        self.monitor = canary.Canary()

    def add(self, title, **kwargs):
        item = f'B{len(self.items) + 1}'
        kwargs['before_write'](f'- [ ] {title} #{item}')
        self.items.append(item)

    def state(self):
        return canary._read(canary._store() / 'state.json')

    def observe(self, *entries, advance=30, join=True, **kwargs):
        try:
            self.monitor.observe(entries, self.notify, spawn=self.spawn, clock=self.clock, now=self.clock, **kwargs)
            if join and (sending := self.monitor.sending) is not None:
                sending.join(timeout=5)
                self.assertFalse(sending.is_alive())
        finally:
            self.clock.advance(advance)

    def run_canary(self, *, kill_blocked=False, only=None, bridge=False, **kwargs):
        self.bridge_enabled.return_value = bridge
        world = World(self.clock, bridge=bridge, **kwargs)
        world.kill_blocked = kill_blocked
        with patch.object(terminal_input, 'idle_shell_prompt', return_value='$'), \
                patch.object(terminal_input, 'start_agent', side_effect=world.launch):
            result = canary.run(VERSION, run=world.tmux, request=world.request, clock=self.clock,
                                wait=world.wait, now=self.clock, only=only)
        return result, world

    def test_disabled_or_unreadable_config_never_starts(self):
        row = dict(id='%4', agent='claude', agent_version=VERSION)
        self.observe(row)
        canary.main(['disable'])
        self.observe(row)
        canary._settings().write_text('{malformed')
        self.observe(row)
        self.spawn.assert_not_called()
        self.assertFalse(canary._store().exists())

    def test_setting_and_status_are_private(self):
        canary.main(['enable'])
        self.assertEqual(canary._settings().stat().st_mode & 0o777, 0o600)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(canary.main(['status']), 0)
        self.assertEqual(json.loads(output.getvalue()), dict(enabled=True, checked={}, last=None, running=None, orphans=[]))

    def test_highest_new_live_version_starts_once_and_checked_versions_do_not_start(self):
        canary.main(['enable'])
        versions = ['2.1.49', VERSION, '99.0.0-dev', '100.1', '3.99.105', '9.9.9']
        rows = [dict(id=f'%{n}', agent='claude', agent_version=value) for n, value in enumerate(versions, 10)]
        rows[-2]['canary'] = True
        rows[-1]['agent'] = 'codex'
        self.observe(*rows)
        self.assertEqual(self.state()['running']['pid'], 999)
        args, options = self.spawn.call_args
        self.assertEqual(args[0][2:], ['run', '--version', VERSION])
        self.assertTrue(options['start_new_session'])
        self.assertEqual([options[key] for key in ('stdin', 'stdout', 'stderr')], [subprocess.DEVNULL] * 3)
        self.observe(*rows)
        self.spawn.assert_called_once()
        with canary._state() as state:
            state['running'] = None
            state['checked'] = {VERSION: {'result': 'pass'}}
            canary._save(state)
        self.observe(rows[1])
        self.assertEqual(self.spawn.call_args.args[0][-1], '2.1.49')
        with canary._state() as state:
            state['running'] = None
            state['checked']['2.1.49'] = {'result': 'pass'}
            canary._save(state)
        self.observe(*rows)
        self.assertEqual(self.spawn.call_count, 2)

    def test_throttle_skips_setting_reads(self):
        self.observe(advance=10)
        with patch.object(canary, '_read') as read:
            self.observe(advance=20)
            read.assert_not_called()

    def test_dead_and_reused_pids_count_as_inconclusive_and_send_one_alert(self):
        canary.main(['enable'])
        row = dict(id='%4', agent='claude', agent_version=VERSION)
        for attempt in range(1, 4):
            self.observe(*([row] if attempt == 1 else []))
            self.assertEqual(self.state()['running']['pid'], 999)
            self.kill.side_effect = ProcessLookupError if attempt != 2 else None
            self.process_start.return_value = 'other-process' if attempt == 2 else 'start-tick'
            self.observe(row)
            self.assertEqual(self.state()['attempts'][VERSION], attempt)
            self.assertIsNone(self.state()['running'])
            self.assertEqual(VERSION in self.state()['checked'], attempt == 3)
            self.notify.assert_not_called()
            self.kill.side_effect = None
            self.process_start.return_value = 'start-tick'
            self.monitor = canary.Canary()  # Persist retries across server restarts even if the original tab closed.
        self.observe(row)
        self.observe(row)
        self.assertEqual(self.items, ['B1'])
        self.assertEqual(self.state()['checked'][VERSION]['result'], 'inconclusive')
        self.notify.assert_called_once()
        self.assertEqual(self.notify.call_args.args[0]['tag'], f'claude-canary-{VERSION}')
        self.assertEqual(self.notify.call_args.args[0]['priority'], 'important')
        self.assertFalse(self.notify.call_args.args[0]['silent'])
        self.assertEqual(len((canary._store() / 'log.txt').read_text().splitlines()), 3)

    def test_repeated_inconclusive_alert_replaces_done_item_and_reuses_open_item(self):
        backlog = canary.backlog
        backlog.save('## Inbox\n- [x] Earlier failure #B919\n\n## Tether\n- [ ] Active failure #B920\n',
                     backlog.read()['version'])
        prior = {version: dict(item=item, fix={'state': 'started'}, versions=[version], fix_dir='earlier')
                 for version, item in ((VERSION, 'B919'), (NEXT_VERSION, 'B920'))}
        with canary._state() as state, patch.object(backlog, 'is_open', wraps=backlog_item_is_open):
            state['checked'].update(prior)
            for version in prior:
                for attempt in range(canary.ATTEMPTS):
                    directory = canary._result_dir(version, self.clock())
                    result = canary.CLAUDE.result(version, directory)
                    result['asks']['plain-120'].update(status='inconclusive', reason='Claude did not ask')
                    canary._finish(state, result, directory, self.clock())
                    if attempt + 1 < canary.ATTEMPTS:
                        self.assertEqual(state['checked'][version], prior[version])
            closed = state['checked'][VERSION]
            self.assertEqual((closed['result'], closed['item']), ('inconclusive', 'B1'))
            self.assertTrue({'fix', 'versions', 'fix_dir'}.isdisjoint(closed))
            active = state['checked'][NEXT_VERSION]
            self.assertEqual(active['result'], 'inconclusive')
            self.assertEqual({key: active[key] for key in prior[NEXT_VERSION]}, prior[NEXT_VERSION])
            self.assertEqual(state['notify']['version'], VERSION)
            self.assertFalse(state.get('notices'))
        self.assertEqual(self.items, ['B1'])
        canary.main(['enable'])
        fix = Mock()
        self.observe(fix=fix)
        self.notify.assert_called_once()
        fix.assert_not_called()

    def test_backlog_read_error_keeps_prior_item_and_saves_the_outcome(self):
        backlog = canary.backlog
        prior = dict(item='B919', fix={'state': 'started'}, versions=[VERSION], fix_dir='earlier')
        for error in (OSError('disk'), backlog.ProjectError('Backlog is too large', 413)):
            with self.subTest(error=type(error).__name__):
                with canary._state() as state, patch.object(backlog, 'is_open', side_effect=error):
                    state['checked'][VERSION] = dict(prior)
                    state['running'] = dict(version=VERSION, pid=1)
                    state['attempts'][VERSION] = canary.ATTEMPTS - 1
                    directory = canary._result_dir(VERSION, self.clock())
                    result = canary.CLAUDE.result(VERSION, directory)
                    result['asks']['plain-120'].update(status='inconclusive', reason='Claude did not ask')
                    canary._finish(state, result, directory, self.clock())
                saved = self.state()
                self.assertIsNone(saved['running'])
                record = saved['checked'][VERSION]
                self.assertEqual((record['result'], record['item']), ('inconclusive', 'B919'))
                self.assertNotIn('alert', record)
                self.assertEqual(self.items, [])

    def test_result_summary_counts_each_ask_path(self):
        with canary._state() as state:
            directory = canary._result_dir(VERSION, self.clock())
            result = canary.CLAUDE.result(VERSION, directory)
            result['asks'] = dict(first=dict(status='pass', path='hook'), second=dict(status='pass', path='screen'),
                                  retry=dict(status='skipped', path='hook'))
            result['model']['model-120']['status'] = 'pass'
            _screens_pass(result['screens'], VERSION, directory)
            canary._finish(state, result, directory, self.clock())
        self.assertIn('2 cards passed (hook 1, screen 1), 1 model checks passed, 4 screen checks passed, 2 skipped',
                      (canary._store() / 'log.txt').read_text())

    def test_interrupted_runner_reclaims_only_owned_panes_and_safe_work(self):
        canary.main(['enable'])
        self.kill.side_effect = ProcessLookupError
        for case in ('owned', 'changed server', 'outside work', 'symlink'):
            with self.subTest(case=case):
                world = World(self.clock)
                world.session = 'tether-canary-interrupted'
                world.options.update({pane: {'@tether_canary': world.session} for pane in (PANE, SPLIT)})
                base = paths.TETHER / 'claude-canary'
                work = base / f'work-{case}'
                if case == 'outside work':
                    work = paths.TETHER / 'work-outside'
                if case == 'symlink':
                    work.symlink_to(base / 'work-target', target_is_directory=True)
                    work.resolve().mkdir()
                else:
                    work.mkdir(parents=True, exist_ok=True)
                with canary._state() as state:
                    state['running'] = dict(version=VERSION, pid=999, pane=PANE, pane_pid=321, server_pid=SERVER_PID,
                                            split=SPLIT, split_pid=322, session=world.session, work=str(work))
                    state['attempts'].clear()
                    canary._save(state)
                if case == 'changed server':
                    world.server_pid += 1

                self.spawn.reset_mock()
                self.observe(run=world.tmux)
                self.spawn.assert_not_called()
                self.assertEqual(work.exists(), case in ('outside work', 'symlink'))
                self.assertEqual(set(world.options), {OTHER, PANE, SPLIT} if case == 'changed server' else {OTHER})
                result = self.state()['last']
                self.assertEqual(result['result'], 'inconclusive')
                self.assertIn('Runner was interrupted', result['issues'])
                self.observe(run=world.tmux)
                self.spawn.assert_called_once()

    def test_running_pane_and_marked_entries_are_ignored(self):
        canary.main(['enable'])
        self.observe(dict(id='%4', agent='claude', agent_version=VERSION))
        with canary._state() as state:
            state['running']['pane'] = PANE
            canary._save(state)
        self.observe(dict(id=PANE, agent='claude', agent_version=NEXT_VERSION),
                     dict(id=SPLIT, agent='claude', agent_version='8.8.8', canary=True))
        self.assertEqual(self.monitor.seen, {VERSION})

    def test_pass_answers_each_pair_from_transcript_and_saves_versions(self):
        result, world = self.run_canary(version=NEXT_VERSION)
        self.assertEqual((result['result'], result['tested_version']), ('pass', NEXT_VERSION))
        self.assertEqual(set(self.state()['checked']), {VERSION, NEXT_VERSION})
        self.assertEqual(len(result['asks']), len(canary.WIDTHS) * len(canary.ASKS))
        self.assertFalse(result['bridge'])
        self.assertTrue(all(row['status'] == 'pass' and row['path'] == 'screen' and not row['hook']
                            for key, row in result['asks'].items() if key not in canary.SKIP))
        self.assertEqual({key: row['status'] for key, row in result['asks'].items() if key in canary.SKIP},
                         {'wrap-47': 'skipped'})
        count = 0
        for width in canary.WIDTHS:
            writes = [(endpoint, body) for w, endpoint, body in world.writes if w == width]
            for name in (name for name in canary.ASKS if f'{name}-{width}' not in canary.SKIP):
                count += 1
                self.assertEqual(writes.pop(0)[0], 'message')
                endpoint, body = writes.pop(0)
                revision = f'{count:064x}'
                self.assertEqual(body['revision'], revision)
                q = canary.ask_input(name)[0]
                option = q['options'][0]
                if q['multiSelect']:
                    self.assertEqual((endpoint, body['then'], body['row'], body['ticked']), ('pick', 'Space', 0, False))
                    self.assertEqual(body['heading'], q['question'])
                    self.assertEqual(body['labels'][:3], [f'{item["label"]}\n{item["description"]}' for item in q['options']])
                    self.assertEqual(body['labels'][3:], ['Type something.', 'Chat about this'])
                    endpoint, body = writes.pop(0)
                    self.assertEqual((endpoint, body['then'], body['revision']), ('pick', 'Enter', revision))
                    self.assertEqual(body['labels'], [f'{option["label"]}\n{option["description"]}'])
                else:
                    self.assertEqual((endpoint, body['choice'], body['label']), ('menu', 1, option['label']))
            if width == 47:
                self.assertEqual(writes, [])
                self.assertEqual(result['model']['model-47'],
                                 {'status': 'skipped', 'reason': canary.SKIP['model-47'],
                                  'seconds': 0, 'from': None, 'to': None})
                continue
            identity = dict(session=PANE, thread=world.thread, holdEpoch='fixture:1')
            self.assertEqual(writes, [
                ('model-options', identity),
                ('model', dict(identity, model='3', label='Sonnet', effort=None, active=False)),
                ('model-options', identity),
                ('model', dict(identity, model='1', label='Haiku', effort=None, active=False)),
                ('model-options', identity),
            ])
            self.assertEqual(result['model'][f'model-{width}'],
                             {'status': 'pass', 'reason': '', 'seconds': 1, 'from': 'Haiku', 'to': 'Sonnet',
                              'to_confirm': False, 'back_confirm': False})
        self.assertIn(f'{VERSION} pass 15 cards passed (screen path), 1 model checks passed, 4 screen checks passed, 2 skipped',
                      (canary._store() / 'log.txt').read_text())
        self.assertEqual(world.model, '1')
        self.assertEqual(len([cmd for cmd in world.commands if cmd[-1].startswith('kill-pane -t ')]), 3)
        self.assertEqual(len(set(world.split_commands)), 2)
        for command in world.split_commands:
            self.assertRegex(command, r'^env TETHER_CANARY_SPLIT=[0-9a-f]{32} sleep 900$')
        base = dict(pane=PANE, pane_pid=321, server_pid=SERVER_PID, session=world.session, work=str(world.work))
        split = dict(base, split=SPLIT, split_pid=322)
        self.assertEqual([{key: record[key] for key in split if key in record} for record in world.running_records],
                         [base, split, base, split])
        self.assertEqual(world.options, {OTHER: {'@tether_canary': OTHER_SESSION}})
        self.assertFalse(world.work.exists())
        self.assertLessEqual(max(b - a for a, b in zip(world.chat_reads, world.chat_reads[1:])), 2)
        self.assertEqual(self.items, [])
        self.assertIsNone(self.state().get('notify'))

    def test_model_route_refusals_save_redacted_captures_and_name_the_step(self):
        for failure, width, reason in (
                ('route refusal', 120, 'Could not confirm the model change'),
                ('version refusal', 120, f'Claude Code {VERSION} may have changed the model picker.'),
                ('other model', 120, 'Claude asked to switch to Opus, not Sonnet. Nothing changed.')):
            with self.subTest(failure=failure), patch.object(paths, 'CACHE', self.root / failure):
                result, world = self.run_canary(model_failure=failure, model_width=width)
                self.assertEqual(result['result'], 'refused')
                key = f'model-{width}'
                row = result['model'][key]
                self.assertEqual((row['status'], row['reason'], row['capture']), ('refused', reason, f'{key}.ansi'))
                directory = paths.HOME / result['dir'].removeprefix('~/')
                screen = (directory / row['capture']).read_text()
                card = json.loads((directory / f'{key}.json').read_text())
                self.assertNotIn(str(paths.HOME), screen)
                self.assertEqual(card, {'text': '~/work'} if failure == 'route refusal' else {})  # 'other model': no card
                if failure == 'route refusal':
                    self.assertIn('\x1b[1mSwitch model?\x1b[0m\n~/work\n~/private', screen)
                self.assertIn((key + ': ' + reason), canary.backlog.add.call_args.args[0])
                self.assertEqual(self.state()['notify']['body'], f'{key}: {reason}')
                self.assertEqual([endpoint for w, endpoint, _ in world.writes if w == width and endpoint.startswith('model')],
                                 ['model-options', 'model'])
                self.assertEqual(set(world.options), {OTHER})

    def test_model_attention_and_approval_cards_refuse_both_legs(self):
        # The card is found while waiting for idle, before model-options is asked.
        for failure, width, last_write in (('attention', 120, 'model'),
                                           ('blocked options', 120, 'model'),
                                           ('approval', 120, 'model')):
            with self.subTest(failure=failure):
                result, world = self.run_canary(only='model', model_failure=failure, model_width=width)
                self.assertEqual(result['result'], 'refused')
                key = f'model-{width}'
                self.assertEqual(result['model'][key]['reason'], 'Chat still needs attention or approval after the model switch')
                directory = paths.HOME / result['dir'].removeprefix('~/')
                self.assertEqual(json.loads((directory / f'{key}.json').read_text()), {'text': '~/work'})
                self.assertEqual(world.writes[-1][1], last_write)
                self.assertEqual([body['model'] for w, endpoint, body in world.writes if w == width and endpoint == 'model'],
                                 ['3', '1'] if failure == 'approval' else ['3'])
                self.assertEqual(set(world.options), {OTHER})

    def test_one_model_is_inconclusive_without_a_switch(self):
        result, world = self.run_canary(model_failure='only one')
        self.assertEqual(result['result'], 'inconclusive')
        self.assertEqual(result['model']['model-120'], {'status': 'inconclusive', 'reason': 'only one model in the picker',
                                                        'seconds': 0, 'from': 'Haiku', 'to': None})
        self.assertEqual(result['model']['model-47']['status'], 'skipped')
        self.assertEqual([endpoint for w, endpoint, _ in world.writes if w == 120 and endpoint.startswith('model')],
                         ['model-options'])

    def test_model_transport_errors_and_idle_timeout_are_inconclusive(self):
        for failure, reason in (('timeout', 'Canary step failed (TimeoutError)'),
                                ('connection', 'Canary step failed (ConnectionError)'),
                                ('idle timeout', 'Claude did not return to idle after the model switch')):
            with self.subTest(failure=failure):
                result, world = self.run_canary(only='model', model_failure=failure)
                row = result['model']['model-120']
                self.assertEqual((result['result'], row['status'], row['reason']), ('inconclusive', 'inconclusive', reason))
                self.assertEqual(row['seconds'], 20 if failure == 'idle timeout' else 0)
                self.assertEqual([body['model'] for _, endpoint, body in world.writes if endpoint == 'model'], ['3'])

    def test_server_transport_error_on_a_model_route_is_inconclusive_and_files_nothing(self):
        for failure in ('server timeout options', 'server timeout model'):
            with self.subTest(failure=failure), patch.object(paths, 'CACHE', self.root / failure):
                canary.backlog.add.reset_mock()
                result, _ = self.run_canary(model_failure=failure)
                row = result['model']['model-120']
                self.assertEqual((result['result'], row['status']), ('inconclusive', 'inconclusive'))
                self.assertIn('HTTP 503', row['reason'])
                canary.backlog.add.assert_not_called()
                self.assertEqual(self.state()['attempts'], {VERSION: 1})
                self.assertNotIn(VERSION, self.state()['checked'])

    def test_model_receipt_with_wrong_current_row_is_refused(self):
        result, _ = self.run_canary(only='model', model_failure='wrong current')
        row = result['model']['model-120']
        self.assertEqual((result['result'], row['status']), ('refused', 'refused'))
        self.assertEqual(row['reason'], 'Tether reports Haiku as current after switching to Sonnet')

    def test_only_model_cli_primes_once_and_leaves_observer_state_alone(self):
        state = dict(running=None, checked={NEXT_VERSION: {'alert': {'versions': [NEXT_VERSION]}}},
                     attempts={VERSION: 2}, reasons={VERSION: ['previous reason']},
                     notify={'version': NEXT_VERSION}, notices=[{'version': VERSION}], last={'result': 'pass'})
        canary._save(state)
        world = World(self.clock)
        run = canary.run
        fake_run = Mock(side_effect=lambda version, **kwargs: run(
            version, run=world.tmux, request=world.request, clock=self.clock, wait=self.clock.advance,
            now=self.clock, **kwargs))
        output = io.StringIO()
        # main() reads INVOCATION_ID into paths.SCOPE_TMUX: pin both, so a test shell under systemd sees the same run.
        with patch.object(canary, 'run', fake_run), patch.object(terminal_input, 'idle_shell_prompt', return_value='$'), \
                patch.object(terminal_input, 'start_agent', side_effect=world.launch), redirect_stdout(output), \
                patch.dict(os.environ, {'INVOCATION_ID': ''}), patch.object(canary.paths, 'SCOPE_TMUX', False):
            self.assertEqual(canary.main(['run', '--version', VERSION, '--only', 'model']), 0)
        fake_run.assert_called_once_with(VERSION, observed=False, only='model')
        result = json.loads(output.getvalue())
        self.assertEqual(result['result'], 'pass')
        self.assertEqual(result['asks'], {})
        self.assertEqual({key: row['status'] for key, row in result['model'].items()},
                         {'model-120': 'pass', 'model-47': 'skipped'})
        self.assertEqual([(w, endpoint) for w, endpoint, _ in world.writes],
                         [(140, 'message')] + [(120, endpoint)
                                              for endpoint in ('model-options', 'model', 'model-options', 'model', 'model-options')])
        self.assertEqual([cmd[cmd.index('-l') + 1] for cmd in world.commands if cmd[0] == 'split-window'], ['19'])
        self.assertEqual(world.writes[0][2]['message'], 'Reply with the single word OK.')
        self.assertEqual(self.state(), state)
        canary.backlog.add.assert_not_called()
        directory = paths.HOME / result['dir'].removeprefix('~/')
        self.assertEqual(json.loads((directory / 'result.json').read_text()), result)
        self.assertIn(f'{VERSION} pass 1 model checks passed, 1 skipped', (canary._store() / 'log.txt').read_text())

    def test_interrupted_developer_run_does_not_record_a_failed_attempt(self):
        world = World(self.clock)
        with patch.object(terminal_input, 'idle_shell_prompt', return_value='$'), \
                patch.object(terminal_input, 'start_agent', side_effect=world.launch), \
                patch.object(canary.Trial, 'check_width', side_effect=SystemExit), \
                patch.object(canary.Trial, 'close', side_effect=SystemExit), self.assertRaises(SystemExit):
            canary.run(VERSION, run=world.tmux, request=world.request, clock=self.clock,
                       wait=self.clock.advance, now=self.clock, only='model')
        self.kill.side_effect = ProcessLookupError
        canary.main(['enable'])
        self.observe(run=world.tmux)
        self.assertEqual(self.state(), dict(running=None, checked={}, attempts={}))
        canary.backlog.add.assert_not_called()
        self.assertEqual(set(world.options), {OTHER})
        result = json.loads(next(canary._store().glob('*/result.json')).read_text())
        self.assertEqual((result['result'], result['issues']), ('inconclusive', ['Runner was interrupted']))

    def test_changed_real_screen_is_refused_redacted_and_alerted_once(self):
        result, world = self.run_canary(version=NEXT_VERSION, refusal=('preview', 120))
        original = (PREVIEWS / 'tall4-120.ansi').read_text()
        self.assertIsNotNone(terminal_input.verified_numbered_menu(world.parser_entry, original))
        self.assertIsNone(world.verified)
        self.assertEqual(result['result'], 'refused')
        self.assertEqual(result['asks']['preview-120']['status'], 'refused')
        self.assertEqual(result['asks']['wrap-120']['status'], 'not run')
        self.assertEqual([write[1] for write in world.writes], ['message', 'menu'] * canary.ASKS.index('preview') + ['message'])
        directory = paths.HOME / result['dir'].removeprefix('~/')
        capture = (directory / 'preview-120.ansi').read_text()
        card = json.loads((directory / 'preview-120.json').read_text())
        self.assertNotIn(str(paths.HOME), capture)
        self.assertIn('~/private', capture)
        self.assertIn('~/work', capture)
        self.assertNotIn('id', card)
        self.assertEqual(card['internal'], {'value': '~/work'})
        self.assertEqual(self.state()['checked'][NEXT_VERSION]['item'], 'B1')
        self.assertEqual(self.state()['checked'][VERSION]['item'], 'B1')
        title = canary.backlog.add.call_args.args[0]
        self.assertEqual(title, f'Claude Code {NEXT_VERSION} changed the question screen: Tether refused 1 of {canary.ASKS.index("preview") + 1} cards')
        self.run_canary(version=NEXT_VERSION, refusal=('preview', 120))
        canary.backlog.add.assert_called_once()
        canary.main(['enable'])
        self.observe()
        self.observe()
        self.notify.assert_called_once_with(dict(title=title, body='preview-120: Question screen did not verify',
                                                 tag=f'claude-canary-{NEXT_VERSION}', silent=False,
                                                 priority='important', url='/chat/'))

    def test_a_second_misread_with_a_valid_revision_is_also_refused(self):
        result, world = self.run_canary(fail='labels')
        self.assertEqual(result['asks']['plain-120']['status'], 'refused')
        self.assertEqual(result['asks']['plain-120']['reason'], 'Option labels or order differ from transcript')
        self.assertEqual([write[1] for write in world.writes], ['message'])

    def test_trailing_transcript_whitespace_still_passes(self):
        result, world = self.run_canary(fail='trailing')
        self.assertEqual(result['result'], 'pass')
        self.assertEqual(result['asks']['plain-120']['status'], 'pass')
        self.assertEqual(result['asks']['multi-47']['status'], 'pass')
        self.assertEqual(world.writes[1][2]['label'], 'Red')
        self.assertEqual(self.items, [])

    def test_replacing_requested_multi_and_preview_asks_is_inconclusive(self):
        for name in ('multi', 'preview'):
            with self.subTest(name=name):
                result, world = self.run_canary(changed_ask=name)
                row = result['asks'][f'{name}-120']
                self.assertEqual((row['status'], row['reason']), ('inconclusive', 'Claude changed the requested ask layout'))
                self.assertEqual(result['result'], 'inconclusive')
                self.assertEqual(world.writes[-1][1], 'message')
                self.assertEqual(self.items, [])

    def test_card_comparison_matches_native_fixtures_including_the_skipped_b776_layout(self):
        cases = {
            'preview': ('tall4-120', 'tall4-opt1-47'),
            'wrap': ('wrap3-120', 'wrap3-47', 'wrap3-opt3-47'),
            'multi': ('multi-120', 'multi-47'),
            'multiwrap': ('multiwrap-120', 'multiwrap-47'),
        }
        for name, files in cases.items():
            for capture in files:
                with self.subTest(capture=capture):
                    transcript = self.root / f'{capture}.jsonl'
                    tool = dict(type='tool_use', name='AskUserQuestion', id='ask',
                                input={'questions': canary.ask_input(name)})
                    transcript.write_text(json.dumps(dict(type='assistant', message=dict(content=[tool]))) + '\n')
                    frame = (PREVIEWS / f'{capture}.ansi').read_text()
                    entry = dict(agent='claude', id=PANE, transcript=str(transcript))
                    card = terminal_input.attention(entry, frame, False, now=self.clock(), styled_screen=frame)
                    expected = 'Question screen did not verify' if capture.startswith('wrap3') and capture.endswith('-47') else ''
                    question = agents.ask_questions(tool)['questions'][0]
                    self.assertEqual(canary._card_problem(card or {}, question), expected)

    def test_publication_recovers_after_the_backlog_write_without_adding_twice(self):
        def interrupted(title, **kwargs):
            self.add(title, **kwargs)
            raise OSError('interrupted after backlog save')

        with patch.object(canary.backlog, 'add', side_effect=interrupted):
            with self.assertRaises(OSError):
                self.run_canary(fail='labels')
        self.assertEqual(self.items, ['B1'])
        canary.main(['enable'])
        self.observe()
        self.notify.assert_called_once()
        canary.backlog.add.assert_not_called()
        self.assertEqual(self.state()['checked'][VERSION]['item'], 'B1')

    def test_notice_repeats_with_same_tag_after_post_notify_save_fails(self):
        self.run_canary(fail='labels')
        canary.main(['enable'])
        notice = self.state()['notify']
        replace = canary.os.replace

        def fail_save(source, destination):
            if self.notify.called:
                raise OSError('state save failed')
            replace(source, destination)

        with patch.object(canary.os, 'replace', side_effect=fail_save), patch.object(canary.sys, 'stderr', io.StringIO()):
            self.observe()
        queued = self.state()['notify']
        self.assertEqual({key: queued[key] for key in notice}, notice)
        self.assertEqual(queued['tries'], 1)
        self.clock.advance(270)
        self.observe()
        self.assertEqual([call.args[0]['tag'] for call in self.notify.call_args_list], [f'claude-canary-{VERSION}'] * 2)
        self.assertEqual(self.items, ['B1'])
        self.assertNotIn('notify', self.state())

    def test_five_push_failures_keep_the_notice_and_do_not_block_the_next(self):
        self.run_canary(fail='labels')
        canary.main(['enable'])
        self.notify.side_effect = OSError('push failed')
        for tries in range(1, 6):
            self.observe(advance=300)
            self.assertEqual(self.state()['notify']['tries'], tries)
        with canary._state() as state:
            state['notices'] = [dict(version=NEXT_VERSION, title='Next notice', body='New issue')]
            canary._save(state)
        self.notify.side_effect = None
        self.observe()
        self.assertEqual(self.notify.call_args.args[0]['title'], 'Next notice')
        self.observe(advance=300)
        self.observe()
        self.assertEqual(self.state()['notify']['tries'], 5)
        self.assertNotIn('notices', self.state())
        self.assertEqual(self.notify.call_count, 6)
        self.assertEqual(self.items, ['B1'])

    def test_narrow_starting_width_skips_120_but_checks_47(self):
        for starting_width in (80, 121):
            with self.subTest(starting_width=starting_width):
                result, world = self.run_canary(width=starting_width)
                self.assertEqual(result['result'], 'inconclusive')
                self.assertEqual(result['asks']['plain-120']['reason'], f'pane is {starting_width} columns')
                self.assertEqual({result['asks'][f'{name}-47']['status'] for name in canary.ASKS if f'{name}-47' not in canary.SKIP},
                                 {'pass'})
                self.assertEqual({width for width, _, _ in world.writes}, {47})
        self.assertNotIn(VERSION, self.state()['checked'])

    def test_width_mismatch_keeps_the_skipped_model_row(self):
        result, world = self.run_canary(width=48)
        self.assertEqual(result['result'], 'inconclusive')
        self.assertEqual(result['asks']['plain-47']['reason'], 'pane is 48 columns')
        self.assertEqual(result['model']['model-47']['status'], 'skipped')
        self.assertEqual(result['model']['model-47']['reason'], canary.SKIP['model-47'])
        self.assertEqual(world.writes, [])

    def test_missing_ask_wrong_result_and_login_are_inconclusive(self):
        for fail, reason in (('no ask', 'Claude did not ask'),
                             ('result', 'Transcript result did not contain the chosen label'),
                             ('old result', 'Answer did not appear in the transcript or Claude did not return to idle'),
                             ('login', 'Claude did not open its normal input box')):
            with self.subTest(fail=fail):
                result, world = self.run_canary(fail=fail)
                self.assertEqual(result['result'], 'inconclusive')
                if fail == 'login':
                    self.assertIn(reason, result['issues'])
                    self.assertEqual(world.writes, [])
                else:
                    self.assertEqual(result['asks']['plain-120']['reason'], reason)
                self.assertEqual(set(world.options), {OTHER})

    def test_result_path_uses_tilde_in_result_state_log_and_backlog(self):
        result, _ = self.run_canary(fail='labels')
        store = canary._store()
        file = next(store.glob('*/result.json'))
        folder = '~/' + str(file.parent.relative_to(paths.HOME))
        self.assertEqual(result['dir'], folder)
        self.assertEqual(json.loads(file.read_text())['dir'], folder)
        self.assertEqual(self.state()['checked'][VERSION]['dir'], folder)
        self.assertIn(folder, (store / 'log.txt').read_text())
        self.assertIn(folder, canary.backlog.add.call_args.kwargs['details'])
        for output in (file, store / 'state.json', store / 'log.txt'):
            self.assertNotIn(str(paths.HOME), output.read_text())

    def test_startup_capture_withholds_login_screen_and_one_time_code(self):
        for fail in ('login', 'login URL', 'startup error'):
            with self.subTest(fail=fail):
                self.run_canary(fail=fail)
                store = canary._store()
                if fail == 'startup error':
                    self.assertEqual(next(store.glob('*/startup.ansi')).read_text(), 'Unable to open ~/work\n')
                else:
                    self.assertEqual(list(store.glob('*/startup.ansi')), [])
                    for file in store.glob('*/startup.txt'):
                        self.assertEqual(file.read_text(), 'Screen withheld: it looked like a sign-in screen.\n')
                    self.assertEqual(len(list(store.glob('*/startup.txt'))), 1 if fail == 'login' else 2)
                for file in paths.HOME.rglob('*'):
                    if file.is_file() and not file.name.endswith('.writer.lock'):  # empty, write-only (B605)
                        self.assertNotIn(LOGIN_CODE, file.read_text(), file.name)

    def test_skipped_case_is_never_asked_and_raises_no_item(self):
        result, world = self.run_canary(version=NEXT_VERSION)
        self.assertEqual(result['result'], 'pass')
        self.assertEqual(result['asks']['wrap-47'], dict(status='skipped', hook=False, seconds=0,
                                                         reason='not tested: Tether refuses this layout on purpose (B776)'))
        self.assertEqual(result['asks']['wrap-120']['status'], 'pass')
        messages = [json.loads(body['message'].split('Input: ', 1)[1])['questions'][0]['question']
                    for width, endpoint, body in world.writes if width == 47 and endpoint == 'message']
        self.assertNotIn(canary.ask_input('wrap')[0]['question'], messages)
        self.assertEqual(len(messages), len(canary.ASKS) - 1)
        self.assertFalse((paths.HOME / result['dir'].removeprefix('~/') / 'wrap-47.ansi').exists())
        self.assertEqual(self.items, [])
        self.assertEqual(set(world.options), {OTHER})
    def test_bridge_off_does_not_answer_a_hook_card(self):
        result, world = self.run_canary(fail='held', width=120)
        self.assertEqual(result['result'], 'inconclusive')
        row = result['asks']['plain-120']
        self.assertIn('bridge is off', row['reason'])
        self.assertTrue(row['hook'])
        self.assertNotIn('path', row)
        self.assertEqual([endpoint for _, endpoint, _ in world.writes], ['message'])

    def test_screen_answer_hold_remains_inconclusive(self):
        result, _ = self.run_canary(fail='hold', width=120)
        row = result['asks']['plain-120']
        self.assertEqual((row['status'], row['path'], row['reason']), ('inconclusive', 'screen', canary.HOLD))

    def test_hook_answers_every_question_and_runs_wrap_at_47_columns(self):
        plain, multi = canary.ask_input('plain')[0], canary.ask_input('multi')[0]
        del plain['multiSelect'], plain['options'][0]['description']
        original_input = canary.ask_input
        with patch.object(canary, 'ask_input', side_effect=lambda name: [plain, multi] if name == 'plain' else
                          original_input(name)):
            result, world = self.run_canary(bridge=True)
        self.bridge_enabled.assert_called_once_with()
        self.assertTrue(result['bridge'])
        self.assertEqual(result['result'], 'pass')
        self.assertTrue(all(row['status'] == 'pass' and row['path'] == 'hook' and row['hook_seconds'] >= 0
                            for row in result['asks'].values()))
        self.assertEqual(result['asks']['wrap-47']['status'], 'pass')
        self.assertEqual(result['model']['model-47']['status'], 'skipped')
        answers = [body for _, endpoint, body in world.writes if endpoint == 'ask-answer']
        self.assertEqual(len(answers), 16)
        for number, body in enumerate(answers, 1):
            self.assertRegex(body['requestId'], r'^[0-9a-f]{32}$')
            self.assertEqual(body.keys(), {'session', 'thread', 'id', 'nonce', 'requestId', 'choice', 'answers'})
            self.assertEqual((body['session'], body['thread'], body['id'], body['nonce'], body['choice']),
                             (PANE, world.thread, f'bridge-{number}', 'private-nonce', 'answer'))
        self.assertEqual(len({body['requestId'] for body in answers}), 16)
        self.assertEqual(answers[0]['answers'], {plain['question']: plain['options'][0]['label'],
                                                multi['question']: [multi['options'][0]['label']]})
        self.assertTrue({'key', 'menu', 'pick'}.isdisjoint(endpoint for _, endpoint, _ in world.writes))
        self.assertIn('16 cards passed (hook path), 1 model checks passed, 4 screen checks passed, 1 skipped',
                      (canary._store() / 'log.txt').read_text())

    def test_rejected_previews_retry_on_both_paths_and_count_as_skipped(self):
        version = '2.1.339'
        reason = (f'not tested: Claude Code {version} does not accept option previews (InputValidationError); '
                  'the ask without previews passed')
        for bridge, late in ((True, False), (False, False), (True, True), (False, True)):
            with self.subTest(bridge=bridge, late_rejection=late):
                result, world = self.run_canary(version=version, bridge=bridge, preview_rejection=PREVIEW_REJECTION,
                                                late_preview_rejection=late)
                path = 'hook' if bridge else 'screen'
                self.assertEqual(result['result'], 'pass')
                expected = {'preview-120', 'preview-47', 'wrap-120'}
                if bridge:
                    expected.add('wrap-47')
                else:
                    self.assertEqual(result['asks']['wrap-47']['reason'], canary.SKIP['wrap-47'])
                self.assertEqual({key for key, row in result['asks'].items() if row['reason'] == reason}, expected)
                for key in expected:
                    row = result['asks'][key]
                    self.assertEqual((row['status'], row['path']), ('skipped', path))
                    self.assertGreaterEqual(row['seconds'], 1.5)
                preview = canary.ask_input('preview')[0]
                question, label = preview['question'], preview['options'][0]['label']
                answers = [body for width, endpoint, body in world.writes
                           if width == 120 and endpoint == ('ask-answer' if bridge else 'menu')]
                labels = [body['answers'].get(question) if bridge else body['label'] for body in answers]
                self.assertEqual(labels.count(label), 1)
                self.assertEqual(self.items, [])
                self.assertNotIn('alert', self.state()['checked'][version])
                self.assertIn(f'{VERSION} pass 12 cards passed ({path} path), 1 model checks passed, 4 screen checks passed, 5 skipped',
                              (canary._store() / 'log.txt').read_text().splitlines()[-1])

    def test_previews_dropped_after_an_earlier_rejection_are_skipped(self):
        result, world = self.run_canary(version='2.1.339', bridge=True, preview_rejection=PREVIEW_REJECTION,
                                        preemptive_wrap=True)
        self.assertEqual(result['result'], 'pass')
        for key in ('preview-120', 'wrap-120', 'preview-47', 'wrap-47'):
            row = result['asks'][key]
            self.assertEqual(row['status'], 'skipped', key)
            self.assertIn('does not accept option previews', row['reason'])
        self.assertEqual(self.items, [])

    def test_other_validation_errors_and_other_layout_changes_are_not_skipped(self):
        for rejection, changed_ask in (('An option has an invalid field.', None), (PREVIEW_REJECTION, 'preview')):
            with self.subTest(rejection=rejection):
                result, world = self.run_canary(bridge=True, preview_rejection=rejection, changed_ask=changed_ask)
                row = result['asks']['preview-120']
                self.assertEqual((row['status'], row['reason']),
                                 ('inconclusive', 'Claude changed the requested ask layout'))
                self.assertEqual(result['result'], 'inconclusive')
                self.assertEqual(world.writes[-1][1], 'message')

    def test_preview_rejection_fixture_selects_the_retry(self):
        transcript = FIXTURES / 'claude_2.1.339_ask_preview' / 'transcript.jsonl'
        rejected_id = 'toolu_01Qo8A8s9Bspy1GBr42aHMyZ'
        retry_id = 'toolu_018mMAgZkvZDHKBJ1maHv1BE'
        self.assertEqual(canary._new_ask(transcript, set())['id'], retry_id)
        self.assertIsNone(canary._new_ask(transcript, {retry_id}))
        self.assertTrue(canary._preview_rejected(transcript, set()))
        self.assertFalse(canary._preview_rejected(transcript, {rejected_id}))

    def test_hook_mismatch_and_missing_hook_refuse_without_screen_writes(self):
        for fail, reason, seconds in (
                ('hook labels', 'Hook card questions differ from transcript', 0),
                ('missing hook', f'The ask hook did not hold the question (bridge on, Claude Code {VERSION})', 15)):
            with self.subTest(fail=fail):
                result, world = self.run_canary(bridge=True, fail=fail, width=120)
                row = result['asks']['plain-120']
                self.assertEqual((row['status'], row['path'], row['reason']), ('refused', 'hook', reason))
                self.assertEqual(row['seconds'], seconds)
                self.assertEqual([endpoint for _, endpoint, _ in world.writes], ['message'])
                directory = paths.HOME / result['dir'].removeprefix('~/')
                self.assertTrue((directory / row['capture']).is_file())
                captured = (directory / 'plain-120.json').read_text()
                self.assertNotIn('nonce', captured)
                self.assertNotIn('private-nonce', captured)
        self.assertEqual(canary.backlog.add.call_args.args[0],
                         f'Claude Code {VERSION} changed the question hook: Tether refused 1 of 1 cards')
        self.assertEqual(canary.backlog.add.call_args.kwargs['details'][-1],
                         f'Fix: check the PermissionRequest hook input and the ask bridge (server/ask_bridge.py) '
                         f'against Claude Code {VERSION}; the captures are in the result folder.')

    def test_hook_card_requires_kind_tool_choice_and_identity(self):
        real_card = World.hook_card
        for key, value, reason in (('kind', 'plan', 'Hook card kind is not ask'),
                                   ('tool', 'ExitPlanMode', 'Hook card tool is not AskUserQuestion'),
                                   ('choices', [], 'Hook card has no answer choice'),
                                   ('id', '', 'Hook card has no valid id'),
                                   ('nonce', 1, 'Hook card has no valid nonce')):
            with self.subTest(key=key), patch.object(World, 'hook_card', lambda world: dict(real_card(world), **{key: value})):
                result, world = self.run_canary(bridge=True, width=120)
                row = result['asks']['plain-120']
                self.assertEqual((row['status'], row['reason']), ('refused', reason))
                self.assertEqual([endpoint for _, endpoint, _ in world.writes], ['message'])

    def test_submitted_hook_answer_requires_the_card_to_clear(self):
        result, world = self.run_canary(bridge=True, fail='stale hook', width=120)
        row = result['asks']['plain-120']
        self.assertEqual((row['status'], row['path'], row['seconds']), ('inconclusive', 'hook', 60))
        self.assertEqual([endpoint for _, endpoint, _ in world.writes], ['message', 'ask-answer'])

    def test_hook_appears_after_native_screen_without_using_screen_answer(self):
        result, world = self.run_canary(bridge=True, fail='delayed hook')
        row = result['asks']['plain-120']
        self.assertEqual((row['status'], row['path'], row['hook_seconds']), ('pass', 'hook', 2))
        self.assertEqual([endpoint for _, endpoint, _ in world.writes][:2], ['message', 'ask-answer'])

    def test_next_message_retries_hold_after_chat_returns_to_idle(self):
        result, world = self.run_canary(bridge=True, fail='message hold')
        self.assertEqual(result['result'], 'pass')
        self.assertEqual([endpoint for _, endpoint, _ in world.writes][:5],
                         ['message', 'ask-answer', 'message', 'message', 'ask-answer'])
        self.assertEqual(world.writes[2], world.writes[3])
        self.assertIn(world.message_hold_at + 1.5, world.chat_reads)

    def test_model_options_retries_with_the_released_hold_epoch(self):
        result, world = self.run_canary(bridge=True, fail='model hold')
        self.assertEqual(result['result'], 'pass')
        writes = [(endpoint, body['holdEpoch']) for _, endpoint, body in world.writes if endpoint.startswith('model')]
        self.assertEqual(writes[:3], [('model-options', 'fixture:1'), ('model-options', 'fixture:2'),
                                     ('model', 'fixture:2')])

    def test_bridge_on_without_a_transcript_ask_stays_inconclusive(self):
        result, world = self.run_canary(bridge=True, fail='no ask')
        row = result['asks']['plain-120']
        self.assertEqual((row['status'], row['reason'], row['seconds']), ('inconclusive', 'Claude did not ask', 90))
        self.assertNotIn('path', row)
        self.assertEqual([endpoint for _, endpoint, _ in world.writes], ['message'])

    def test_ask_answer_classifies_api_errors_and_unsubmitted_receipts(self):
        for fail, status, reason in (('answer refused', 'refused', 'ask-answer refused: Invalid choice.'),
                                     ('answer transport', 'inconclusive', '/mobile/api/ask-answer returned HTTP 400'),
                                     ('answer unavailable', 'inconclusive', '/mobile/api/ask-answer returned HTTP 503: '
                                      'Tether could not check this request. Try again.'),
                                     ('answer status', 'inconclusive', 'ask-answer did not submit the answer')):
            with self.subTest(fail=fail):
                result, _ = self.run_canary(bridge=True, fail=fail)
                row = result['asks']['plain-120']
                self.assertEqual((row['status'], row['path'], row['reason']), (status, 'hook', reason))

    def test_question_set_covers_short_long_row_and_wrapped_for_plain_and_multi(self):
        shapes = {(q['multiSelect'], 'short' if len(q['question']) < 40 else 'row' if len(q['question']) < 100 else 'wrapped')
                  for q in (canary.ask_input(name)[0] for name in canary.ASKS)}
        self.assertLessEqual({(multi, shape) for multi in (False, True) for shape in ('short', 'row', 'wrapped')}, shapes)
        self.assertEqual({len(canary.ask_input(name)[0]['question']) for name in ('plain84', 'multi84')}, {83, 84})

    def test_owner_marker_is_required_for_api_writes_and_session_cleanup(self):
        result, world = self.run_canary(fail='unmarked', width=120)
        self.assertEqual(result['asks'][canary.ASKS[1] + '-120']['reason'], 'Canary pane ownership changed')
        self.assertEqual([write[1] for write in world.writes], ['message', 'menu'])
        self.assertFalse(any(cmd[0] == 'kill-session' for cmd in world.commands))
        self.assertEqual(set(world.options), {PANE, OTHER})
        self.assertFalse(world.work.exists())

    def test_cleanup_kills_only_created_panes_when_a_foreign_pane_joins(self):
        result, world = self.run_canary(fail='foreign join')
        self.assertEqual(result['result'], 'pass')
        kills = []
        for index, command in enumerate(world.commands):
            if command[-1].startswith('kill-pane -t '):
                self.assertEqual(command[0], 'if-shell')
                target = command[-1].split()[-1]
                self.assertEqual(world.commands[index + 1][:3], ['display-message', '-p', '-t'])
                self.assertEqual(world.commands[index + 1][3], target)
                kills.append(target)
        self.assertEqual(kills, [SPLIT, SPLIT, PANE])
        self.assertFalse(any(cmd[0] in ('kill-pane', 'kill-session') for cmd in world.commands))
        self.assertEqual(world.options, {OTHER: {'@tether_canary': OTHER_SESSION}})

    def test_changelog_reads_tested_version_and_saves_only_flags(self):
        folder = paths.CLAUDE / 'cache'
        folder.mkdir(parents=True)
        flags = ['- Updated ASKUserQuestion', '- Reduced PREVIEW flicker', '- Adjusted a permission prompt']
        (folder / 'changelog.md').write_text('\n'.join([f'## {NEXT_VERSION}', flags[0], '- Better colors', *flags[1:],
                                                       '## 2.1.335', '- Hook support']))
        self.assertEqual(canary._changelog('2.1.335'), ['- Hook support'])
        self.assertEqual(canary._changelog('2.1.334'), 'not available')
        result, _ = self.run_canary(version=NEXT_VERSION)
        self.assertEqual(result['changelog'], flags)
        directory = paths.HOME / result['dir'].removeprefix('~/')
        self.assertEqual((directory / 'changelog.txt').read_text().splitlines(), flags)
        self.assertIn('3 changelog lines flagged', (canary._store() / 'log.txt').read_text())
        self.assertEqual(self.items, [])

    def test_connection_retries_a_failed_caller_check_and_never_reports_it_as_a_refusal(self):  # B1744
        token = self.root / 'test-token'
        token.write_text('fake test credential\n')
        route = canary.API + 'key'

        def unknown():
            body = json.dumps({'error': canary.caller_pane.UNKNOWN_MESSAGE}).encode()
            return HTTPError('http://127.0.0.1:5544' + route, 503, 'Unavailable', {}, io.BytesIO(body))

        opener, wait = Mock(), Mock()
        with patch.object(canary.auth, 'TOKEN_FILE', token), patch.object(canary, 'build_opener', return_value=opener), \
                patch.dict(os.environ, {'MOBILE_TMUX_PORT': '5544'}):  # a machine without an install has no port
            request = canary._connection(wait=wait)
        opener.open.side_effect = [unknown(), io.BytesIO(b'{"accepted": true}')]
        self.assertTrue(request(route, {'session': PANE})['accepted'])
        self.assertEqual((opener.open.call_count, wait.call_count), (2, 1))
        opener.open.reset_mock()
        opener.open.side_effect = [unknown() for _ in range(canary.CALLER_TRIES)]
        with self.assertRaises(canary.CanaryError) as caught:
            request(route, {'session': PANE})
        # The screen checks record a refusal only for an ApiError.
        self.assertNotIsInstance(caught.exception, canary.ApiError)
        self.assertEqual(opener.open.call_count, canary.CALLER_TRIES)

    def test_connection_uses_local_cookie_origin_and_no_proxy(self):
        token = self.root / 'test-token'
        token.write_text('fake test credential\n')
        opener = Mock()
        opener.open.return_value = io.BytesIO(b'{"accepted": true}')
        with patch.dict(canary.os.environ, MOBILE_TMUX_PORT='5544'), patch.object(canary.auth, 'TOKEN_FILE', token), \
                patch.object(canary, 'build_opener', return_value=opener) as build:
            request = canary._connection()
            self.assertTrue(request(canary.API + 'message', {'session': PANE})['accepted'])
        self.assertEqual(build.call_args.args[0].proxies, {})
        req = opener.open.call_args.args[0]
        self.assertEqual(req.full_url, 'http://127.0.0.1:5544/mobile/api/message')
        self.assertEqual(req.get_header('Origin'), 'http://127.0.0.1:5544')
        self.assertEqual(req.get_header('X-codex-mobile'), '1')
        self.assertEqual(req.get_header('X-tether-client'), 'claude-canary')
        self.assertEqual(req.get_header('Cookie'), canary.auth.COOKIE + '=' + canary.auth.session_value('fake test credential'))
        self.assertEqual(json.loads(req.data), {'session': PANE})
        route = canary.API + 'model'
        opener.open.side_effect = HTTPError('http://127.0.0.1:5544' + route, 503, 'Unavailable', {},
                                            io.BytesIO(b'{"error": "Could not confirm the model change"}'))
        with self.assertRaises(canary.ApiError) as error:
            request(route, {'session': PANE})
        self.assertEqual((error.exception.code, error.exception.error), (503, 'Could not confirm the model change'))

    def test_atomic_cleanup_leaves_reused_server_and_unmarked_panes(self):
        for fail in ('reused server', 'unmarked'):
            with self.subTest(fail=fail):
                result, world = self.run_canary(fail=fail, width=120)
                self.assertIn(PANE, world.options)
                self.assertEqual(result['asks']['plain84-120']['reason'], 'Canary pane ownership changed')
                self.assertEqual([command[0] for command in world.commands[-2:]], ['if-shell', 'display-message'])
                self.assertEqual(world.commands[-2][-1], f'kill-pane -t {PANE}')

    def test_recovery_finds_create_and_split_crashes_and_keeps_failed_reclaim(self):
        canary.main(['enable'])
        self.kill.side_effect = ProcessLookupError
        for case in ('create', 'split', 'blocked'):
            with self.subTest(case=case):
                world = World(self.clock)
                world.session = 'tether-canary-after-crash'
                work = paths.TETHER / 'claude-canary' / f'work-{case}'
                work.mkdir(parents=True)
                record = dict(version=VERSION, session=world.session, work=str(work))
                world.options[PANE] = {'@tether_canary': world.session}
                if case == 'split':
                    command = f'env TETHER_CANARY_SPLIT={uuid4().hex} sleep 900'
                    record.update(pane=PANE, pane_pid=321, server_pid=SERVER_PID, split_pending=command)
                    world.options[SPLIT] = {}
                    world.start_commands[SPLIT] = command
                if case == 'blocked':
                    world.kill_blocked = True
                with canary._state() as state:
                    state['running'] = record
                    canary._save(state)
                if case == 'blocked':
                    for failures in (1, 2):
                        self.observe(run=world.tmux)
                        self.assertEqual(self.state()['running']['reclaim_failures'], failures)
                        self.assertTrue(work.is_dir())
                        self.spawn.assert_not_called()
                    self.observe(run=world.tmux)
                    state = self.state()
                    issue = f'Could not remove the canary tab in tmux session {world.session}; close it by hand'
                    self.assertIn(issue, state['last']['issues'])
                    self.assertIn(world.session, state['orphans'])
                    self.assertEqual(state['attempts'][VERSION], 3)
                    self.assertEqual(state['last']['result'], 'inconclusive')
                    self.assertEqual(self.items, ['B1'])
                    self.assertIn(issue, canary.backlog.add.call_args.kwargs['details'])
                    output = io.StringIO()
                    with redirect_stdout(output):
                        canary.main(['status'])
                    self.assertIn(world.session, json.loads(output.getvalue())['orphans'])
                else:
                    self.observe(run=world.tmux)
                    self.assertEqual(set(world.options), {OTHER})
                    self.assertFalse(work.exists())
                self.assertIsNone(self.state()['running'])
                self.spawn.assert_not_called()

    def test_recovery_leaves_a_joined_pane_marked_for_another_run(self):
        canary.main(['enable'])
        command = f'env TETHER_CANARY_SPLIT={uuid4().hex} sleep 900'
        for marker in (OTHER_SESSION, '1'):
            with self.subTest(marker=marker):
                world = World(self.clock)
                world.session = 'tether-canary-20261203-112100-0123abcd'
                world.foreign_joined = True
                world.options = {PANE: {'@tether_canary': world.session}, SPLIT: {}, OTHER: {'@tether_canary': marker}}
                world.start_commands.update({SPLIT: command, OTHER: command})
                with canary._state() as state:
                    state['running'] = dict(version=VERSION, session=world.session, server_pid=SERVER_PID,
                                            split_pending=command)
                    canary._save(state)

                self.observe(run=world.tmux)

                self.assertEqual(world.options, {OTHER: {'@tether_canary': marker}})
                self.assertIsNone(self.state()['running'])
                self.assertFalse(any(cmd[0] == 'if-shell' and cmd[3] == OTHER for cmd in world.commands))

    def test_coverage_accepts_rewording_and_rejects_layout_changes(self):
        for fail, name, status in (('reworded', 'plain', 'pass'), ('shortened', 'plain84', 'inconclusive'),
                                   ('single', 'multi', 'inconclusive')):
            with self.subTest(fail=fail):
                result, world = self.run_canary(fail=fail)
                row = result['asks'][f'{name}-120']
                self.assertEqual((row['status'], row['reason']),
                                 (status, '' if status == 'pass' else 'Claude changed the requested ask layout'))
                if status == 'inconclusive':
                    self.assertEqual(world.writes[-1][1], 'message')

    def test_notice_waits_for_sender_and_retries_after_a_restart(self):
        self.run_canary(fail='labels')
        canary.main(['enable'])
        notice = self.state()['notify']
        with patch.object(canary, 'Thread', create=True) as thread:
            self.observe(join=False)
        self.assertEqual(self.state()['notify'], notice)
        self.notify.assert_not_called()
        thread.return_value.start.assert_called_once()
        self.assertTrue(thread.call_args.kwargs['daemon'])
        self.monitor = canary.Canary()
        entered, released = Event(), Event()

        def fail_after_release(_):
            entered.set()
            released.wait(timeout=5)
            raise OSError('send failed')

        self.notify.side_effect = fail_after_release
        self.observe(join=False)
        sending = self.monitor.sending
        try:
            self.assertTrue(entered.wait(timeout=5))
            self.assertEqual(self.state()['notify']['tries'], 1)
            self.observe(join=False)
            self.assertIs(self.monitor.sending, sending)
            self.notify.assert_called_once()
        finally:
            released.set()
            sending.join(timeout=5)
            self.assertFalse(sending.is_alive())
        self.assertEqual(self.state()['notify']['tries'], 1)
        self.notify.side_effect = None
        self.observe()
        self.notify.assert_called_once()
        self.clock.advance(210)
        self.observe()
        self.observe()
        self.assertEqual(self.notify.call_count, 2)
        self.assertNotIn('notify', self.state())

    def test_capture_redacts_styled_paths_and_withholds_wrapped_codes(self):
        with self.subTest('styled paths'):
            result, _ = self.run_canary(fail='styled paths', refusal=('preview', 120))
            directory = paths.HOME / result['dir'].removeprefix('~/')
            capture = (directory / 'preview-120.ansi').read_text()
            self.assertEqual(capture.rstrip().splitlines()[-2:], ['~/private', '~/work'])
        with self.subTest('wrapped code'):
            self.run_canary(fail='wrapped code')
            self.assertEqual(list(canary._store().glob('*/startup.ansi')), [])
            self.assertEqual(len(list(canary._store().glob('*/startup.txt'))), 1)
            for file in paths.HOME.rglob('*'):
                if file.is_file() and not file.name.endswith('.writer.lock'):  # empty, write-only (B605)
                    self.assertNotIn('123456', file.read_text(), file.name)

    def test_recovery_requires_a_unique_exact_pending_split_command(self):
        command = f'env TETHER_CANARY_SPLIT={uuid4().hex} sleep 900'
        for pending, start, duplicate in ((None, 'sleep 900', False), (True, 'sleep 900', False),
                                          (command, 'sleep 900', False), (command, command + '0', False),
                                          (command, command, True)):
            with self.subTest(pending=pending, start=start, duplicate=duplicate):
                world = World(self.clock)
                world.session = 'tether-canary-foreign-split'
                world.options[SPLIT] = {}
                world.start_commands[SPLIT] = start
                if duplicate:
                    world.foreign_joined = True
                    world.options[OTHER] = {}
                    world.start_commands[OTHER] = start
                record = dict(version=VERSION, session=world.session, server_pid=SERVER_PID)
                if pending is not None:
                    record['split_pending'] = pending
                with canary._state() as state:
                    state['running'] = record
                    canary._save(state)
                canary.main(['enable'])
                self.observe(run=world.tmux)
                self.assertIn(SPLIT, world.options)
                self.assertEqual(world.options[SPLIT], {})
                if duplicate:
                    self.assertEqual(world.options[OTHER], {})

    def test_refusal_survives_a_blocked_kill_and_later_recovery(self):
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted), patch.object(paths, 'CACHE', self.root / str(interrupted)):
                self.items.clear()
                if interrupted:
                    world = World(self.clock, refusal=('preview', 120), version=NEXT_VERSION)
                    with patch.object(terminal_input, 'idle_shell_prompt', return_value='$'), \
                            patch.object(terminal_input, 'start_agent', side_effect=world.launch), \
                            patch.object(canary.Trial, 'close', side_effect=SystemExit), self.assertRaises(SystemExit):
                        canary.run(VERSION, run=world.tmux, request=world.request, clock=self.clock,
                                   wait=self.clock.advance, now=self.clock)
                    world.kill_blocked = True
                    canary.main(['enable'])
                    self.kill.side_effect = ProcessLookupError
                    self.observe(run=world.tmux)
                else:
                    result, world = self.run_canary(kill_blocked=True, refusal=('preview', 120))
                    self.assertEqual(result['result'], 'refused')
                result = self.state()['last']
                issue = f'Could not remove the canary tab in tmux session {world.session}; close it by hand'
                directory = paths.HOME / result['dir'].removeprefix('~/')
                saved = json.loads((directory / 'result.json').read_text())
                self.assertEqual(saved['asks']['plain-120']['status'], 'pass')
                row = saved['asks']['preview-120']
                self.assertEqual(row['status'], 'refused')
                self.assertTrue((directory / row['capture']).is_file())
                self.assertIn(issue, saved['issues'])
                self.assertIn(issue, canary.backlog.add.call_args.kwargs['details'])
                self.assertEqual(self.items, ['B1'])
                world.kill_blocked = False
                canary.main(['enable'])
                self.kill.side_effect = ProcessLookupError
                self.observe(run=world.tmux)
                self.assertIsNone(self.state()['running'])
                self.assertEqual(set(world.options), {OTHER})
                self.assertEqual(self.state()['last'], saved)
                self.assertEqual(self.items, ['B1'])

    def test_zero_push_deliveries_keep_the_notice_for_retry(self):
        self.run_canary(fail='labels')
        canary.main(['enable'])
        endpoint = 'https://fcm.googleapis.com/fcm/send/test'
        store = self.root / 'subscriptions.json'
        push.save({endpoint: {'subscription': {'endpoint': endpoint}}}, store)
        sender = Mock(side_effect=ConnectionRefusedError)
        self.notify.side_effect = lambda payload: push.send_all(payload, store=store, sender=sender)
        with patch.object(push, 'vapid_keys', return_value=('test PEM', 'public')), \
                patch.object(push, 'Vapid02', create=True), patch.object(push, 'WebPushException', type('PushError', (Exception,), {}), create=True):
            self.observe(advance=300)
            self.assertEqual(self.state()['notify']['tries'], 1)
            sender.assert_called_once()
            sender.side_effect = None
            self.observe()
        self.assertNotIn('notify', self.state())
        self.assertEqual([json.loads(call.kwargs['data'])['tag'] for call in sender.call_args_list],
                         [f'claude-canary-{VERSION}'] * 2)

    def test_capture_redacts_home_and_work_paths_across_full_width_rows(self):
        home = str(paths.HOME)
        result, world = self.run_canary(refusal=('preview', 120), fail='wrapped paths')
        directory = paths.HOME / result['dir'].removeprefix('~/')
        saved = (directory / 'preview-120.ansi').read_text()
        rows = [row for row in saved.splitlines() if row.startswith(('x', '界'))]
        self.assertEqual(rows, ['x' * 112 + '~', '界' + 'x' * (116 - len(home)) + '~/work'])
        self.assertNotIn(home[8:], saved)
        self.assertNotIn(str(world.work)[len(home) + 2:], saved)

    # B1482: a read-only permission or trust card makes the canary refuse, and files an item.
    def test_a_refused_card_refuses_the_canary(self):
        canary.main(['enable'])

        def refuse(rows, version, directory, parent=None):
            _screens_pass(rows, version, directory)
            rows['trust-47'].update(status='refused', reason='Tether reads the trust card as read-only')
            return rows
        self.screen_check.side_effect = refuse
        result, _ = self.run_canary()
        self.assertEqual(result['result'], 'refused')
        self.assertIn('Tether reads the trust card as read-only', json.dumps(self.state()))

    def test_only_screens_starts_no_tab(self):
        result, world = self.run_canary(only='screens')
        self.assertEqual((result['asks'], result['model']), ({}, {}))
        self.assertEqual({row['status'] for row in result['screens'].values()}, {'pass'})
        self.assertEqual(self.screen_check.call_count, 1)

    def test_only_screens_needs_no_tether_server_or_tmux(self):  # r1 #5
        tmux = Mock(side_effect=AssertionError('real tmux'))
        with patch.object(canary, '_connection', side_effect=AssertionError('Tether server')):
            result = canary.run(VERSION, run=tmux, clock=self.clock, wait=lambda _: None, now=self.clock,
                                only='screens')
        self.assertEqual(result['result'], 'pass')
        tmux.assert_not_called()

    def test_only_screens_touches_no_tmux_when_the_work_folder_fails(self):  # r2 #4
        tmux = Mock(side_effect=AssertionError('real tmux'))
        canary.paths.TETHER.parent.mkdir(parents=True, exist_ok=True)
        canary.paths.TETHER.write_text('')  # a file: the work folder cannot be made
        with patch.object(canary, '_connection', side_effect=AssertionError('Tether server')):
            result = canary.run(VERSION, run=tmux, clock=self.clock, wait=lambda _: None, now=self.clock,
                                only='screens')
        self.assertNotEqual(result['result'], 'pass')
        tmux.assert_not_called()

    def test_an_interrupted_screens_run_is_recovered_without_tmux(self):  # r2 #4
        tmux = Mock(side_effect=AssertionError('real tmux'))
        with canary._state() as state:
            state['running'] = dict(version=VERSION, pid=1, started=0, process_start='gone', only='screens',
                                    session='tether-canary-x', work=str(self.root / 'nowork'),
                                    directory=canary._result_dir(VERSION, self.clock()).name,
                                    result=canary.CLAUDE.result(VERSION, self.root, only='screens'))
            canary._save(state)
            canary._interrupted(state, self.clock(), run=tmux)
            self.assertIsNone(state['running'])
        tmux.assert_not_called()

    def test_only_screens_records_another_installed_version(self):  # r2 #6
        def found(rows, version, directory, parent=None):
            _screens_pass(rows, version, directory)
            for row in rows.values():
                row['version'] = '2.1.347'
            return rows
        self.screen_check.side_effect = found
        result, _ = self.run_canary(only='screens')
        self.assertEqual(result['tested_version'], '2.1.347')

    def test_a_screen_refusal_alert_names_the_card(self):  # r1 #6
        result = canary.CLAUDE.result(VERSION, self.root, only='screens')
        _screens_pass(result['screens'], VERSION, self.root)
        result['screens']['trust-47'].update(status='refused', reason='read-only', capture='screen-trust-47.ansi')
        result.update(changelog=[])
        alert = canary._alert(VERSION, result, ['trust-47: read-only'])
        self.assertIn('permission or trust card', alert['title'])
        self.assertEqual(alert['body'], 'trust-47: read-only')
        self.assertTrue(any('claude_2.1.336_screens' in line for line in alert['details']))
        self.assertIn('trust-47', canary_fix.refused_rows(result))

    def test_only_model_runs_no_screen_check(self):
        result, _ = self.run_canary(only='model')
        self.assertEqual(result['screens'], {})
        self.screen_check.assert_not_called()

    def test_only_screens_does_not_recover_an_interrupted_model_run(self):  # B1494
        tmux = Mock(side_effect=AssertionError('real tmux'))
        self.kill.side_effect = ProcessLookupError
        with canary._state() as state:
            interrupted = dict(version=VERSION, pid=1, started=0, process_start='gone', only='model',
                               session='tether-canary-model', server_pid=SERVER_PID,
                               work=str(self.root / 'nowork'),
                               directory=canary._result_dir(VERSION, self.clock()).name,
                               result=canary.CLAUDE.result(VERSION, self.root, only='model'))
            state['running'] = interrupted
            canary._save(state)
        with patch.object(canary, '_connection', side_effect=AssertionError('Tether server')), \
                self.assertRaises(canary.CanaryError) as raised:
            canary.run(VERSION, run=tmux, clock=self.clock, wait=lambda _: None, now=self.clock, only='screens')
        self.assertIn(f'run --version {VERSION} --only model', str(raised.exception))
        self.assertIn('retry screens', str(raised.exception))
        tmux.assert_not_called()
        self.assertEqual(self.state()['running'], interrupted)

        # An interrupted screens run is still recovered by --only screens without touching real tmux.
        with canary._state() as state:
            state['running'] = dict(interrupted, only='screens',
                                    result=canary.CLAUDE.result(VERSION, self.root, only='screens'))
            canary._save(state)
        with patch.object(canary, '_connection', side_effect=AssertionError('Tether server')):
            result = canary.run(VERSION, run=tmux, clock=self.clock, wait=lambda _: None, now=self.clock,
                                only='screens')
        self.assertEqual(result['result'], 'pass')
        tmux.assert_not_called()

    def test_full_run_keeps_screen_version_when_tab_version_differs(self):  # B1494
        for name, screen_ver, tab_ver, refuse in (
            ('screen newer than tab', '2.1.345', VERSION, False),
            ('tab newer than screen', VERSION, '2.1.345', False),
            ('screen refused before tab changed', '2.1.345', VERSION, True),
        ):
            with self.subTest(name), patch.object(paths, 'CACHE', self.root / name.replace(' ', '-')):
                self.items.clear()
                canary.backlog.add.reset_mock()

                def check_screens(rows, version, directory, parent=None, sv=screen_ver, do_refuse=refuse):
                    _screens_pass(rows, version, directory)
                    for row in rows.values():
                        row['version'] = sv
                    if do_refuse:
                        rows['trust-47'].update(status='refused', reason='Tether reads the trust card as read-only')
                    return rows

                self.screen_check.side_effect = check_screens
                result, _ = self.run_canary(version=tab_ver)
                self.assertEqual(result['result'], 'refused' if refuse else 'inconclusive')
                self.assertEqual(result['screens_version'], screen_ver)
                self.assertEqual(result['tab_version'], tab_ver)
                self.assertEqual(result['tested_version'], screen_ver)
                self.assertEqual({row['version'] for row in result['screens'].values()}, {screen_ver})
                self.assertTrue(any(screen_ver in issue and tab_ver in issue for issue in result['issues']))
                if refuse:
                    self.assertIn(f'Claude Code {screen_ver} changed the permission or trust card',
                                  canary.backlog.add.call_args.args[0])
                    checked = self.state()['checked']
                    self.assertEqual(set(checked), {screen_ver})
                    self.assertEqual(checked[screen_ver]['versions'], [screen_ver])
                else:
                    self.assertEqual(self.state()['checked'], {})

        # Matching versions across screen check and tab still pass and record both requested and tested versions.
        with self.subTest('matching versions'), patch.object(paths, 'CACHE', self.root / 'matching'):
            def check_same(rows, version, directory, parent=None):
                _screens_pass(rows, version, directory)
                for row in rows.values():
                    row['version'] = '2.1.345'
                return rows

            self.screen_check.side_effect = check_same
            result, _ = self.run_canary(version='2.1.345')
            self.assertEqual(result['result'], 'pass')
            self.assertEqual(result['screens_version'], '2.1.345')
            self.assertEqual(result['tested_version'], '2.1.345')
            self.assertNotIn('tab_version', result)
            self.assertEqual(set(self.state()['checked']), {VERSION, '2.1.345'})

    def test_mismatched_screen_refusal_keeps_tab_version_retryable_and_ignores_tab_item(self):  # B1494 r1 #1
        def refuse_screens(rows, version, directory, parent=None):
            _screens_pass(rows, version, directory)
            for row in rows.values():
                row['version'] = '2.1.345'
            rows['trust-47'].update(status='refused', reason='Tether reads the trust card as read-only')
            return rows

        self.screen_check.side_effect = refuse_screens
        with self.subTest('observer retries tab version'), patch.object(paths, 'CACHE', self.root / 'retry-tab'):
            self.items.clear()
            canary.backlog.add.reset_mock()
            self.spawn.reset_mock()
            canary.main(['enable'])
            result, _ = self.run_canary(version=VERSION)
            self.assertEqual(result['result'], 'refused')
            self.assertEqual(set(self.state()['checked']), {'2.1.345'})
            self.observe(dict(id='%9', agent='claude', agent_version=VERSION))
            self.spawn.assert_called_once()
            self.assertEqual(self.spawn.call_args.args[0][-2:], ['--version', VERSION])

        with self.subTest('open tab item does not suppress screen alert'), \
                patch.object(paths, 'CACHE', self.root / 'prior-tab-item'):
            self.items = ['B900']
            canary.backlog.add.reset_mock()
            prior = dict(at=1, result='refused', dir='earlier', item='B900')
            with canary._state() as state:
                state['checked'][VERSION] = prior
                canary._save(state)
            result, _ = self.run_canary(version=VERSION)
            self.assertEqual(result['result'], 'refused')
            checked = self.state()['checked']
            self.assertEqual(checked[VERSION], prior)
            self.assertEqual(checked['2.1.345']['result'], 'refused')
            self.assertNotEqual(checked['2.1.345']['item'], 'B900')
            self.assertEqual(checked['2.1.345']['versions'], ['2.1.345'])
            self.assertEqual(checked['2.1.345']['fix'], {'state': 'pending'})
            canary.backlog.add.assert_called_once()
            self.assertIn('Claude Code 2.1.345 changed the permission or trust card',
                          canary.backlog.add.call_args.args[0])

    def test_sigterm_during_screen_check_keeps_screen_version_for_alert_and_fix(self):  # B1494 r1 #2
        def interrupted_refusal(rows, version, directory, parent=None):
            for row in rows.values():
                row['version'] = '2.1.346'
            rows['permission-120'].update(status='refused', reason='Tether reads the permission card as read-only')
            raise canary.claude_screen_canary.Terminated('SIGTERM')

        self.screen_check.side_effect = interrupted_refusal
        with self.assertRaises(canary.claude_screen_canary.Terminated):
            self.run_canary()
        last = self.state()['last']
        self.assertEqual(last['result'], 'refused')
        self.assertEqual(last['screens_version'], '2.1.346')
        self.assertEqual(last['tested_version'], '2.1.346')
        canary.backlog.add.assert_called_once()
        self.assertIn('Claude Code 2.1.346 changed the permission or trust card',
                      canary.backlog.add.call_args.args[0])
        self.assertEqual(self.state()['checked']['2.1.346']['fix'], {'state': 'pending'})
        self.assertNotIn('fix', self.state()['checked'].get(VERSION, {}))

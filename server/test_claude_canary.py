"""The canary runs against fake HTTP and tmux with a controlled clock."""
import unittest_isolated  # noqa: F401
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import re
import subprocess
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import agents
import claude_canary as canary
import paths
import push
import terminal_input

FIXTURES = Path(__file__).with_name('fixtures')
PREVIEWS = FIXTURES / 'claude_2.1.334_ask_preview'
REDRAWN = FIXTURES / 'claude_canary' / 'redrawn-preview-120.ansi'
VERSION = '2.1.336'
NEXT_VERSION = '2.1.337'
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
                 changed_ask=None):
        self.clock, self.version, self.width, self.full_width = clock, version, width, width
        self.refusal, self.fail = refusal, fail
        self.refusal_screen = refusal_screen
        self.changed_ask = changed_ask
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

    def screen(self):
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
            chat = dict(thread=thread, state='Idle')
            if self.agent == 'shell' and len(self.chat_reads) == 1:
                raise canary.ApiError('/mobile/api/chat', 503)  # a new shell pane has no conversation yet
            if self.fail == 'held' and self.stage in ('hook', 'menu'):
                self.stage = 'menu'
                return dict(chat, attention={'askBridge': {'id': 'bridge'}}, state='Input needed')
            if self.stage == 'startup problem':
                return dict(chat, attention={'reason': 'login'}, state='Input needed')
            if self.stage == 'hook':
                self.stage = 'menu'
                return dict(chat, attention={'askBridge': {'id': 'bridge'}}, state='Input needed')
            if self.stage in ('menu', 'ticked'):
                return dict(chat, attention=self.card(), state='Input needed')
            return chat
        assert body['session'] == PANE and body['thread'] == self.thread
        assert self.options[PANE].get('@tether_canary') == self.session
        self.writes.append((self.width, endpoint, body))
        if self.fail == 'hold' and endpoint in ('menu', 'pick'):
            raise canary.ApiError('/mobile/api/' + endpoint, 409, hold=True)
        if endpoint == 'message':
            assert self.stage == 'idle'
            if self.fail == 'foreign join':
                self.foreign_joined = True
            questions = json.loads(body['message'].split('Input: ', 1)[1])['questions']
            self.case = next(name for name in canary.ASKS if questions == canary.ask_input(name))
            self.count += 1
            self.revision = f'{self.count:064x}'
            self.tool_id = f'tool-{self.count}'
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
                self.transcript('assistant', dict(type='tool_use', id=self.tool_id, name='AskUserQuestion',
                                                 input={'questions': questions}))
                self.stage = 'hook'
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


class CanaryTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = self.root / 'home'
        for key, value in dict(HOME=home, CONFIG=home / 'config', CACHE=home / 'cache',
                               TETHER=home / '.tether', CLAUDE=home / '.claude').items():
            self.enterContext(patch.object(paths, key, value))
        self.enterContext(patch.object(agents, 'HOME', home))
        self.enterContext(patch.object(paths, 'SCOPE_TMUX', False))
        self.enterContext(patch.object(canary.ask_bridge, 'wait_seconds', return_value=5))
        self.clock = Clock()
        self.items = []
        self.enterContext(patch.object(canary.backlog, 'add', side_effect=self.add))
        self.enterContext(patch.object(canary.backlog, 'has_id', side_effect=lambda item: item in self.items))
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

    def run_canary(self, *, kill_blocked=False, **kwargs):
        world = World(self.clock, **kwargs)
        world.kill_blocked = kill_blocked
        with patch.object(terminal_input, 'idle_shell_prompt', return_value='$'), \
                patch.object(terminal_input, 'start_agent', side_effect=world.launch):
            result = canary.run(VERSION, run=world.tmux, request=world.request, clock=self.clock,
                                wait=self.clock.advance, now=self.clock)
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
        self.assertTrue(all(row['status'] == 'pass' and row['hook'] and row['hook_seconds'] >= 0
                            for row in result['asks'].values()))
        count = 0
        for width in canary.WIDTHS:
            writes = [(endpoint, body) for w, endpoint, body in world.writes if w == width]
            for name in sorted(canary.ASKS, key=lambda name: f'{name}-{width}' in canary.KNOWN):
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
            self.assertEqual(writes, [])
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

    def test_card_comparison_matches_native_fixtures_including_known_refusals(self):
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
                self.assertTrue(all(result['asks'][f'{name}-47']['status'] == 'pass' for name in canary.ASKS))
                self.assertEqual({width for width, _, _ in world.writes}, {47})
        self.assertNotIn(VERSION, self.state()['checked'])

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
                    if file.is_file():
                        self.assertNotIn(LOGIN_CODE, file.read_text(), file.name)

    def test_known_refusal_runs_last_counts_as_known_and_raises_no_item(self):
        result, world = self.run_canary(version=NEXT_VERSION, refusal=('wrap', 47),
                                        refusal_screen=PREVIEWS / 'wrap3-47.ansi')
        self.assertEqual(result['result'], 'pass')
        self.assertEqual(result['asks']['wrap-47']['status'], 'known')
        self.assertIn('B776', result['asks']['wrap-47']['reason'])
        self.assertTrue((paths.HOME / result['dir'].removeprefix('~/') / 'wrap-47.ansi').is_file())
        messages = [json.loads(body['message'].split('Input: ', 1)[1])['questions'][0]['question']
                    for width, endpoint, body in world.writes if width == 47 and endpoint == 'message']
        self.assertEqual(messages[-1], canary.ask_input('wrap')[0]['question'])
        self.assertEqual(len(messages), len(canary.ASKS))
        self.assertEqual(self.items, [])
        self.assertEqual(set(world.options), {OTHER})

    def test_known_refusal_rejects_changed_first_option_text(self):
        fixture = (PREVIEWS / 'wrap3-47.ansi').read_text()
        for index, (visible, replacement) in enumerate((('A very long option', 'A new bogus option'),
                                                        ('label that has to', 'label that can go'))):
            with self.subTest(visible=visible), patch.object(paths, 'CACHE', self.root / f'changed-label-{index}'):
                self.items.clear()
                screen = self.root / 'changed-label.ansi'
                redraw = fixture.replace(visible, replacement)
                self.assertNotEqual(redraw, fixture)
                screen.write_text(redraw)

                result, _ = self.run_canary(refusal=('wrap', 47), refusal_screen=screen)

                self.assertEqual(result['asks']['wrap-47']['status'], 'refused')
                self.assertEqual(result['asks']['wrap-47']['reason'], 'Question screen did not verify')
                self.assertEqual(result['result'], 'refused')
                self.assertEqual(self.items, ['B1'])

    def test_redrawn_screen_in_known_slot_is_refused_and_raises_one_item(self):
        result, _ = self.run_canary(refusal=('wrap', 47))
        self.assertEqual(result['asks']['wrap-47']['status'], 'refused')
        self.assertEqual(result['asks']['wrap-47']['reason'], 'Question screen did not verify')
        self.assertEqual(result['result'], 'refused')
        self.assertEqual(self.items, ['B1'])

    def test_a_hook_that_holds_the_question_is_inconclusive_not_refused(self):
        for fail in ('hold', 'held'):
            with self.subTest(fail=fail):
                result, world = self.run_canary(fail=fail, width=120)
                self.assertEqual(result['result'], 'inconclusive')
                self.assertEqual(result['asks']['plain-120']['reason'], canary.HOLD)
                self.assertNotIn('refused', {row['status'] for row in result['asks'].values()})
                self.assertEqual(set(world.options), {OTHER})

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

    def test_known_refusal_ignores_an_earlier_question_frame(self):
        frame = (PREVIEWS / 'wrap3-47.ansi').read_text()
        for option in ('❯  1. Unrelated\n', '❯   A different wrap\n 1.unrelated\n'):
            with self.subTest(option=option):
                screen = self.root / 'two-frames.ansi'
                screen.write_text(frame + '─' * 47 + '\n ☐ Other\n\nWhich other question?\n\n'
                                  + option + '─' * 47 + '\nEnter to select · Esc to cancel\n')
                result, _ = self.run_canary(refusal=('wrap', 47), refusal_screen=screen)
                self.assertEqual(result['asks']['wrap-47']['status'], 'refused')
                self.assertEqual(result['result'], 'refused')
                self.assertEqual(self.items, ['B1'])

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
                if file.is_file():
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

    def test_known_refusal_rejects_the_same_question_under_a_redrawn_tab(self):
        fixture = (PREVIEWS / 'wrap3-47.ansi').read_text()
        for tab in ('☐ Updated', '● Wrap'):
            with self.subTest(tab=tab):
                redraw = fixture.replace('☐ Wrap', tab)
                self.assertNotEqual(redraw, fixture)
                screen = self.root / 'redrawn-tab.ansi'
                screen.write_text(fixture + redraw)
                result, _ = self.run_canary(refusal=('wrap', 47), refusal_screen=screen)
                self.assertEqual(result['asks']['wrap-47']['status'], 'refused')
                self.assertEqual(result['result'], 'refused')
                self.assertEqual(self.items, ['B1'])

    def test_capture_redacts_home_and_work_paths_across_full_width_rows(self):
        home = str(paths.HOME)
        result, world = self.run_canary(refusal=('preview', 120), fail='wrapped paths')
        directory = paths.HOME / result['dir'].removeprefix('~/')
        saved = (directory / 'preview-120.ansi').read_text()
        rows = [row for row in saved.splitlines() if row.startswith(('x', '界'))]
        self.assertEqual(rows, ['x' * 112 + '~', '界' + 'x' * (116 - len(home)) + '~/work'])
        self.assertNotIn(home[8:], saved)
        self.assertNotIn(str(world.work)[len(home) + 2:], saved)

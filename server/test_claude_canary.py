"""The canary runs against fake HTTP and tmux with a controlled clock."""
import unittest_isolated  # noqa: F401
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import agents
import claude_canary as canary
import paths
import terminal_input

FIXTURES = Path(__file__).with_name('fixtures')
PREVIEWS = FIXTURES / 'claude_2.1.334_ask_preview'
REDRAWN = FIXTURES / 'claude_canary' / 'redrawn-preview-120.ansi'
VERSION = '2.1.336'
NEXT_VERSION = '2.1.337'
PANE, SPLIT, OTHER = '%1', '%2', '%3'
IDLE = '────────────\n❯\n────────────\n'


class Clock:
    now = 1_733_200_000

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class World:
    def __init__(self, clock, *, version=VERSION, width=140, refusal=None, fail=None):
        self.clock, self.version, self.width, self.full_width = clock, version, width, width
        self.refusal, self.fail = refusal, fail
        self.commands, self.writes, self.chat_reads = [], [], []
        self.session = None
        self.thread = str(uuid4())
        self.options = {OTHER: {'@tether_canary': '1'}}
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
        elif command == 'set-option':
            self.options[pane][words[-2]] = words[-1]
        elif command == 'display-message' and words[-1] == '#{pane_width}':
            out = str(self.width)
        elif command == 'display-message' and words[-1] == '#{pane_pid}':
            out = '321'
        elif command == 'display-message':
            session = 'another-session' if pane == OTHER else self.session
            out = f'{pane}|{session}|{self.options[pane].get("@tether_canary", "")}' if pane in self.options else ''
            code = int(pane not in self.options)
        elif command == 'split-window':
            self.width -= int(words[words.index('-l') + 1]) + 1
            self.options[SPLIT] = {}
            out = SPLIT
        elif command == 'capture-pane':
            out = self.screen()
        elif command == 'list-panes':
            assert pane == '=' + self.session
            out = '\n'.join(key for key in self.options if key != OTHER)
        elif command == 'kill-pane':
            assert pane == SPLIT and self.options[SPLIT]['@tether_canary'] == '1'
            del self.options[SPLIT]
            self.width = self.full_width
        elif command == 'kill-session':
            assert pane == '=' + self.session and self.options[PANE]['@tether_canary'] == '1'
            del self.options[PANE]
        else:
            raise AssertionError(args)
        return subprocess.CompletedProcess(args, code, out + '\n')

    def launch(self, entry, agent, *, run, arguments):
        assert (entry['agent'], agent, arguments) == ('shell', 'claude', ('--model', 'haiku'))
        assert (entry['pane_pid'], entry['pane_start']) == (321, 'start-tick')
        assert self.options[PANE] == {'@tether_canary': '1', '@tether_role': 'canary', '@chat_name_by': 'tether',
                                      '@chat_name': f'Claude canary {VERSION}'}
        self.agent = agent
        self.stage = 'login' if self.fail == 'login' else 'idle'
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
        if self.stage == 'login':
            return f'Sign in to Claude from {self.work}'
        if self.stage not in ('menu', 'ticked'):
            return IDLE
        if self.refusal == (self.case, self.width):
            return REDRAWN.read_text() + f'{paths.HOME}/private\n{self.work}\n'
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
            chat = dict(thread=thread, state='Idle')
            if self.agent == 'shell' and len(self.chat_reads) == 1:
                raise canary.ApiError('/mobile/api/chat', 503)  # a new shell pane has no conversation yet
            if self.fail == 'held' and self.stage in ('hook', 'menu'):
                self.stage = 'menu'
                return dict(chat, attention={'askBridge': {'id': 'bridge'}}, state='Input needed')
            if self.stage == 'login':
                return dict(chat, attention={'reason': 'login'}, state='Input needed')
            if self.stage == 'hook':
                self.stage = 'menu'
                return dict(chat, attention={'askBridge': {'id': 'bridge'}}, state='Input needed')
            if self.stage in ('menu', 'ticked'):
                return dict(chat, attention=self.card(), state='Input needed')
            return chat
        assert body['session'] == PANE and body['thread'] == self.thread
        assert self.options[PANE].get('@tether_canary') == '1'
        self.writes.append((self.width, endpoint, body))
        if self.fail == 'hold' and endpoint in ('menu', 'pick'):
            raise canary.ApiError('/mobile/api/' + endpoint, 409, hold=True)
        if endpoint == 'message':
            assert self.stage == 'idle'
            questions = json.loads(body['message'].split('Input: ', 1)[1])['questions']
            self.case = next(name for name in canary.ASKS if questions == canary.ask_input(name))
            self.count += 1
            self.revision = f'{self.count:064x}'
            self.tool_id = f'tool-{self.count}'
            self.question = questions[0]
            if self.case == 'plain':
                self.question['question'] += ' Pick one.'
                self.question['options'][0]['label'] = 'Red "one"'
            if self.fail != 'no ask':
                self.transcript('assistant', dict(type='tool_use', id=self.tool_id, name='AskUserQuestion',
                                                 input={'questions': [self.question]}))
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
        self.notify = Mock()
        self.monitor = canary.Canary()

    def add(self, title, **kwargs):
        item = f'B{len(self.items) + 1}'
        kwargs['before_write'](f'- [ ] {title} #{item}')
        self.items.append(item)

    def state(self):
        return canary._read(canary._store() / 'state.json')

    def observe(self, *entries, advance=30):
        self.monitor.observe(entries, self.notify, spawn=self.spawn, clock=self.clock, now=self.clock)
        self.clock.advance(advance)

    def run_canary(self, **kwargs):
        world = World(self.clock, **kwargs)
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
        self.assertEqual(json.loads(output.getvalue()), dict(enabled=True, checked={}, last=None, running=None))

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
        self.assertFalse(self.notify.call_args.args[1])
        self.assertEqual(len((canary._store() / 'log.txt').read_text().splitlines()), 3)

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
                    self.assertEqual((endpoint, body['choice'], body['label']),
                                     ('menu', 1, 'Red "one"' if name == 'plain' else option['label']))
            self.assertEqual(writes, [])
        self.assertEqual(len([cmd for cmd in world.commands if cmd[0] == 'kill-pane']), 2)
        self.assertEqual(world.options, {OTHER: {'@tether_canary': '1'}})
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
        directory = Path(result['dir'])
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
                                                 priority='important', url='/chat/'), False)

    def test_a_second_misread_with_a_valid_revision_is_also_refused(self):
        result, world = self.run_canary(fail='labels')
        self.assertEqual(result['asks']['plain-120']['status'], 'refused')
        self.assertEqual(result['asks']['plain-120']['reason'], 'Option labels or order differ from transcript')
        self.assertEqual([write[1] for write in world.writes], ['message'])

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
                    self.assertEqual(canary._card_problem(card or {}, tool['input']), expected)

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
                    self.assertIn('~/work', (Path(result['dir']) / 'startup.ansi').read_text())
                    self.assertEqual(world.writes, [])
                else:
                    self.assertEqual(result['asks']['plain-120']['reason'], reason)
                self.assertEqual(set(world.options), {OTHER})

    def test_known_refusal_runs_last_counts_as_known_and_raises_no_item(self):
        result, world = self.run_canary(version=NEXT_VERSION, refusal=('wrap', 47))
        self.assertEqual(result['result'], 'pass')
        self.assertEqual(result['asks']['wrap-47']['status'], 'known')
        self.assertIn('B776', result['asks']['wrap-47']['reason'])
        self.assertTrue((Path(result['dir']) / 'wrap-47.ansi').is_file())
        messages = [json.loads(body['message'].split('Input: ', 1)[1])['questions'][0]['question']
                    for width, endpoint, body in world.writes if width == 47 and endpoint == 'message']
        self.assertEqual(messages[-1], canary.ask_input('wrap')[0]['question'])
        self.assertEqual(len(messages), len(canary.ASKS))
        self.assertEqual(self.items, [])
        self.assertEqual(set(world.options), {OTHER})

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
        self.assertEqual((Path(result['dir']) / 'changelog.txt').read_text().splitlines(), flags)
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

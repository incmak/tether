"""Offline tests for the Codex canary. All pane, API and spawn operations are doubles."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)

from contextlib import nullcontext, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import ANY, Mock, call, patch

import claude_canary as shared
import codex_canary as canary
import codex_trust
import paths
import terminal_input

VERSION = '0.172.0'
FIXTURES = Path(__file__).with_name('fixtures') / 'codex_0.172.0_canary'
THREAD = '019c0000-1234-7000-abcd-123456789abc'
PENDING = 'pending-12-54'
IDLE = {'state': 'Idle'}
CHAT = shared.API + 'chat?session=%259&watch=1&limit=1'
MESSAGE = shared.API + 'message'
RUNTIME_REFUSAL = 'The approval changed. Reload and review it again.'
REV = 'a' * 64


def menu(question, labels, revision=REV):
    card = dict(id=revision, reason='menu', menu_verified=revision, question=question,
                options=[dict(id=index, text=label) for index, label in enumerate(labels, 1)])
    if question == 'Select Model and Effort':
        card['window'] = dict(above=False, below=False)  # the whole list fits: no ↑ or ↓
    return card


# The fields terminal_input.attention gives a verified trust card (TrustCardShapeTests checks it on a real frame).
TRUST_FIELDS = ('folder', 'target')


def trust_card(cwd, folder=None):
    folder = str(folder or cwd)
    # Tether offers only Back (option 2) on the trust card: Trust stays in the terminal (B1170).
    return dict(menu('Trust this folder?', canary.TRUST_LABELS), options=[dict(id=2, text=canary.TRUST_LABELS[0])],
                trust={'folder': folder, 'target': folder})


def option(model, effort):
    labels = ('Luna', 'Sol')
    return dict(agent='codex', current_effort=effort, efforts=['low', 'medium'],
                models=[dict(id=str(i), label=label, current=label == model) for i, label in enumerate(labels, 1)])


def pending_chat(thread=PENDING, **overrides):
    return {'state': 'Idle', 'agent': 'codex', 'thread': thread, 'writable': True, **overrides}


class CanaryTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ('CONFIG', 'CACHE', 'TETHER', 'CODEX'):
            self.enterContext(patch.object(paths, name, root / name.lower()))
        self.enterContext(patch.dict(os.environ, {'CODEX_HOME': str(paths.CODEX)}))
        paths.CODEX.mkdir()
        self.config = paths.CODEX / 'config.toml'
        self.config.write_text('model = "old"\n')
        self.home_id = codex_trust._identity(paths.CODEX, follow=False)
        self.profile = canary.CodexProfile()
        self.enterContext(patch.object(canary, 'import_module', side_effect=ModuleNotFoundError('codex_command_center')))
        # The Codex catalog the menu leg counts against: as many models as model-options lists, unless a test says.
        self.catalog = 2
        self.enterContext(patch.object(canary.codex_level, 'models', side_effect=lambda home=None: [{}] * self.catalog))
        self.now = 10000
        self.requests = Mock()
        self.subprocess = Mock(side_effect=AssertionError('Unexpected subprocess'))
        self.send = Mock(return_value=True)
        self.enterContext(patch.object(shared.backlog, 'has_id', return_value=False))
        self.items = self.enterContext(patch.object(shared.backlog, 'add',
                                       side_effect=lambda title, **kw: kw['before_write']('- [ ] title #B1')))
        self.enterContext(patch.object(shared, '_process_start', return_value=42))

    def clock(self):
        return self.now

    def wait(self, seconds):
        self.now += seconds

    def trial(self, *, thread=THREAD, width=120):
        store = shared._store(canary.CODEX)
        store.mkdir(parents=True)
        directory = shared._result_dir(VERSION, self.now, canary.CODEX)
        result = self.profile.result(VERSION, directory)
        work = paths.TETHER / 'codex-canary' / 'work-test'
        work.mkdir(parents=True)
        trial = canary.Trial(result, directory, work, 'canary-test', self.subprocess,
                             self.requests, self.clock, self.wait)
        trial.cwd = work / 'trust-120'
        trial.cwd.mkdir()
        trial.width = Mock(return_value=width)
        trial.owned = Mock(return_value=True)
        trial.pane, trial.thread = '%9', thread
        trial.pane_pids = {'%9': 12}
        trial.server_pid = 14
        trial.empty = Mock()
        trial.transcript = str(work / 'rollout.jsonl')
        Path(trial.transcript).touch()
        trial.entry = dict(id='%9', agent='codex', thread=thread, transcript=trial.transcript, codex_profile=None)
        with shared._state(profile=canary.CODEX) as state:
            state['running'] = dict(version=VERSION, result=result, directory=directory.name, work=str(work),
                                    codex_home=self.home_id, config_digest=canary._config_digest())
            shared._save(state, canary.CODEX)
        return trial

    def test_shared_settings_overrides_and_status(self):
        self.assertEqual(shared._store(canary.CODEX), paths.CACHE / 'codex-canary')
        self.assertEqual(shared._store(), paths.CACHE / 'claude-canary')
        shared._write(shared._settings(), {'tag': 'keep'})
        self.assertEqual(canary.main(['enable']), 0)
        self.assertEqual(shared.main(['disable', '--agent', 'codex']), 0)
        self.assertEqual(canary.main(['enable', '--agent', 'codex']), 0)
        self.assertEqual(shared.main(['disable', '--agent', 'claude']), 0)
        self.assertEqual(canary.main(['disable']), 0)
        self.assertEqual(shared._read(shared._settings()),
                         {'enabled': False, 'agents': {'codex': True, 'claude': False}, 'tag': 'keep'})
        for main in (shared.main, canary.main):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(['status']), 0)
            rows = json.loads(output.getvalue())['agents']
            self.assertFalse(rows['claude']['enabled'])
            self.assertTrue(rows['codex']['enabled'])
        shared._write(shared._settings(), {'enabled': True})
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as display:
            self.assertEqual(shared.main(['status']), 0)
        self.assertIn('claude on, codex on', display.getvalue())

    def test_observe_versions_and_excludes_canary_and_live_claude(self):
        shared.main(['enable'])
        transcript = paths.CODEX / 'rollout.jsonl'
        transcript.write_text(json.dumps(dict(type='session_meta', payload={'cli_version': VERSION})) + '\n')
        monitor = shared.Canary(profile=self.profile)
        entries = [
            dict(agent='codex', id='%1', transcript=str(transcript)),
            dict(agent='codex', id='%2', agent_version='0.171.0'),
            dict(agent='codex', id='%3', agent_version='99.0.0', canary=True),
            dict(agent='codex', id='%4', agent_version='90.0.0-dev'),
            dict(agent='claude', id='%5', agent_version='98.0.0'),
        ]
        spawn = Mock(return_value=SimpleNamespace(pid=4242, poll=lambda: None))
        shared._save({'running': {'pid': os.getpid(), 'process_start': 42}})
        with patch.object(terminal_input, '_agent_version', wraps=terminal_input._agent_version) as read:
            for _ in range(2):
                monitor.observe(entries, self.send, spawn=spawn, clock=self.clock, now=self.clock)
                self.wait(30)
            spawn.assert_not_called()
            self.assertEqual(read.call_count, 1)
            self.assertEqual(monitor.seen, {VERSION, '0.171.0'})
            with transcript.open('a') as stream:
                stream.write('{}\n')
            shared._save({'running': None})
            monitor.observe(entries, self.send, spawn=spawn, clock=self.clock, now=self.clock)
            self.assertEqual(read.call_count, 2)
        argv = spawn.call_args.args[0]
        self.assertEqual(Path(argv[1]).name, 'codex_canary.py')
        self.assertEqual(argv[2:], ['run', '--version', VERSION])
        self.assertEqual(shared._read(shared._store(canary.CODEX) / 'state.json')['running']['pid'], 4242)

    def test_observe_ignores_current_running_pane_and_respects_agent_switch(self):
        canary.main(['disable', '--agent', 'codex'])
        shared.main(['enable'])
        monitor = shared.Canary(self.profile)
        spawn = Mock()
        entry = dict(agent='codex', id='%9', agent_version=VERSION)
        monitor.observe([entry], self.send, spawn=spawn, clock=self.clock, now=self.clock)
        self.assertEqual(monitor.seen, set())
        canary.main(['enable', '--agent', 'codex'])
        self.wait(30)
        shared._save({'running': {'pane': '%9', 'pid': os.getpid(), 'process_start': 42}}, canary.CODEX)
        monitor.observe([entry], self.send, spawn=spawn, clock=self.clock, now=self.clock)
        self.assertEqual(monitor.seen, set())
        spawn.assert_not_called()

    def test_launch_uses_first_listed_luna_and_safe_arguments(self):
        cache = paths.CODEX / 'models_cache.json'
        cache.write_bytes((FIXTURES / cache.name).read_bytes())
        args = ('-c', 'model_reasoning_effort="low"', '-c', 'check_for_update_on_startup=false',
                '-c', 'approvals_reviewer="user"', '-a', 'on-request', '-s', 'read-only')
        self.assertEqual(canary.launch_arguments(), ('-m', 'gpt-6-luna', *args))
        for models in ({'models': [{'slug': 'luna', 'visibility': 'hide'}]}, {'models': 123}, {}):
            with self.subTest(models=models):
                cache.write_text(json.dumps(models))
                self.assertEqual(canary.launch_arguments(), args)

        trial = self.trial()
        trial.thread = None
        shell = dict(id='%9', agent='shell')
        self.requests.side_effect = [{'agent': 'shell'}, {'sessions': [shell]}]
        self.subprocess.side_effect = None
        self.subprocess.return_value = SimpleNamespace(stdout='%9|12|14')
        with patch.object(terminal_input, 'idle_shell_prompt', return_value='$'), \
                patch.object(terminal_input, 'start_agent') as launch:
            trial.launch(args, cwd=trial.cwd, size=('-x', '60', '-y', '40'))
        command = self.subprocess.call_args_list[0].args[0]
        self.assertIn('@tether_canary', command)
        self.assertEqual(command[command.index('-x'):command.index('-x') + 4], ['-x', '60', '-y', '40'])
        self.assertIn(call([paths.TMUX, 'set-option', '-p', '-t', '%9', '@tether_role', 'canary'],
                           check=True, capture_output=True, text=True, timeout=5), self.subprocess.call_args_list)
        launch.assert_called_once_with(dict(shell, pane_pid=12, pane_start=42), 'codex', run=self.subprocess,
                                       arguments=args)
        self.assertFalse(self.subprocess.call_args_list[0].kwargs.get('input'))

    def test_composer_refusal_keeps_prime_and_later_cases(self):
        self.check_main_composer(120, 'Tether cannot verify the Codex input box, so it did not restart the tab. '
                                     'Open the tab to check. A Codex update may have changed its screen.')

    def test_missing_composer_also_keeps_prime_and_later_cases(self):
        self.check_main_composer(60, 'Cannot find the Codex input box on screen. '
                                    'Open the pane in Terminals to see what it shows.')

    def test_composer_passes_before_prime_at_narrow_width(self):
        self.check_main_composer(60, None)

    def test_startup_composer_can_verify_at_the_deadline(self):
        self.check_main_composer(60, 'Could not verify the Codex input box.', recovers=True)

    def check_main_composer(self, width, reason, *, recovers=False):
        trial = self.trial()
        current = 'pending-13-55'
        pending = pending_chat(current)
        idle = dict(IDLE, agent='codex', thread=THREAD, writable=True)
        working = {'state': 'Working', 'agent': 'codex', 'thread': THREAD}
        transcript = Path(trial.transcript)
        transcript.write_text(json.dumps(dict(type='session_meta', payload={'cli_version': VERSION})) + '\n')
        def launch(*args, **kwargs):
            trial.pane = '%9'
            return lambda: dict(agent='codex', thread=THREAD)
        calls = Mock()
        calls.launch.side_effect = launch
        trial.launch = calls.launch
        trial.width.return_value = width
        for name in ('model', 'menu', 'queue', 'stop', 'approve'):
            setattr(trial, name, getattr(calls, name))
        del trial.empty  # Exercise the real read-only wrapper.
        refused = reason is not None and not recovers
        # Poll at startup and every half second through the 60-second deadline.
        if refused:
            probes = [RuntimeError(reason)] * 121
        elif recovers:
            probes = [RuntimeError(reason)] * 119 + [None, None]
        else:
            probes = [None, None]
        calls.empty.side_effect = probes
        trial.screen = Mock(return_value='Codex startup screen\n')
        calls.capture.side_effect = trial.capture_case
        trial.capture_case = calls.capture
        calls.request.side_effect = [pending_chat(), pending, pending, *([pending] * len(probes)),
                                     *([pending] if refused else []),
                                     pending, {'accepted': True, 'delivery': 'submitted'}, working, idle]
        trial.request = calls.request
        with patch.object(canary, '_rollout', return_value=str(transcript)) as rollout, \
                patch.object(terminal_input, 'empty_prompt', calls.empty):
            self.assertTrue(trial.main_width(width))
        folder = 'main' if width == 120 else f'main-{width}'
        rollout.assert_called_once_with(THREAD, trial.work / folder)
        probe = call.empty(dict(id='%9', agent='codex'), run=self.subprocess, read_only=True)
        self.assertEqual(calls.mock_calls, [
            call.launch(canary.launch_arguments(), cwd=trial.work / folder, size=('-x', '120', '-y', '40')),
            call.request(CHAT), call.request(CHAT), call.request(CHAT),
            *([call.request(CHAT), probe] * len(probes)),
            *([call.capture(f'composer-{width}'), call.request(CHAT)] if refused else []),
            call.request(CHAT), call.request(MESSAGE, dict(session='%9', thread=current, message=canary.PRIME)),
            call.request(CHAT), call.request(CHAT),
            call.model(width), call.queue(), call.stop(), call.menu(),
            call.approve(width, yes=True), call.approve(width, yes=False),
        ])
        row = trial.result['cases'][f'composer-{width}']
        self.assertEqual(row['seconds'], 60 if reason else .5)
        self.assertEqual(row['status'], 'refused' if refused else 'pass')
        self.assertEqual(row['reason'], reason if refused else '')
        self.assertEqual(row.get('capture'), f'composer-{width}.ansi' if refused else None)
        self.assertEqual((trial.directory / f'composer-{width}.ansi').is_file(), refused)
        self.assertEqual((trial.thread, trial.transcript, trial.result['tested_version']),
                         (THREAD, str(transcript), VERSION))
        # The Max leg asks model_picker.codex_typed about this entry (B1906).
        self.assertEqual((trial.entry['agent'], trial.entry['thread'], trial.entry['transcript']),
                         ('codex', THREAD, str(transcript)))

    def test_trust_60_starts_at_120_and_checks_width_inside_split(self):
        trial = self.trial()
        trial.width.side_effect = [120, 60, 60, 60]
        trial.chat = Mock(return_value=dict(agent='codex', thread=PENDING, writable=True))
        def launch(*args, **kwargs):
            trial.pane, trial.server_pid = '%9', 14
            trial.pane_pids[trial.pane] = 12
        trial.launch = Mock(side_effect=launch)
        trial.tmux = Mock(return_value=SimpleNamespace(stdout='%10|13'))
        calls = Mock()
        calls.require_width.side_effect = trial.require_width
        trial.require_width = calls.require_width
        trial.card = calls.card
        cards = []
        trial.card.side_effect = lambda *args: cards.append(trust_card(trial.cwd)) or cards[-1]
        trial.choose = calls.choose
        trial.wait_idle = Mock()
        self.subprocess.side_effect = None
        with patch.object(shared, '_mark_split') as mark, \
                patch.object(shared, '_pane_identity', return_value=(13, 14)), \
                patch.object(shared, '_kill_owned') as kill:
            trial.trust_width(60)
        self.assertEqual(trial.result['cases']['trust-60']['status'], 'pass')
        self.subprocess.assert_called_once_with(['git', 'init', '-q', str(trial.work / 'trust-60')],
                                                check=True, capture_output=True, timeout=5)
        self.assertEqual(trial.launch.call_args.kwargs['size'], ('-x', '120', '-y', '40'))
        trial.tmux.assert_called_once()
        self.assertEqual(trial.tmux.call_args.args[:8],
                         ('split-window', '-d', '-h', '-t', '%9', '-l', '59', '-P'))
        mark.assert_called_once_with(self.subprocess, trial.name, '%10', 13, 14, ANY)
        kill.assert_called_once_with(self.subprocess, trial.name, '%10', 13, 14)
        self.assertEqual(calls.mock_calls, [
            call.require_width(60), call.card('attention', 'Codex did not show a trust card'),
            call.require_width(60), call.choose(cards[0], cards[0]['options'][0]),
        ])
        self.assertEqual(trial.thread, PENDING)
        self.requests.assert_not_called()

    def test_trust_width_change_after_card_never_answers(self):
        trial = self.trial(thread=PENDING, width=60)
        trial.width.side_effect = [60, 120]
        self.requests.return_value = dict(thread=PENDING, attention=trust_card(trial.cwd))
        with self.assertRaisesRegex(canary.CanaryError, 'pane is 120 columns'):
            trial.trust(60)
        self.requests.assert_called_once_with(shared.API + 'chat?session=%259&watch=1&limit=1')

    def test_unverified_trust_refuses_without_write_and_closes(self):
        trial = self.trial(thread=PENDING)
        self.requests.return_value = dict(thread=PENDING, attention=dict(reason='menu', menu_verified=False))
        screen = (FIXTURES / 'trust-120.ansi').read_text()
        trial.screen = Mock(return_value=screen.replace('~/.tether/codex-canary-probe/work-fixture', str(trial.cwd)))
        self.assertFalse(trial.check('trust-120', lambda: trial.trust(120)))
        row = trial.result['cases']['trust-120']
        self.assertEqual((row['status'], row['reason']), ('refused', 'Trust prompt card did not verify'))
        self.assertNotIn(str(trial.work), (trial.directory / row['capture']).read_text())
        self.assertTrue(all(len(args) == 1 and 'chat?' in args[0] for args, _ in self.requests.call_args_list))
        with patch.object(shared, '_kill_owned') as kill:
            trial.close_launch()
        kill.assert_called_once_with(self.subprocess, 'canary-test', '%9', 12, 14)
        self.assertIsNone(trial.pane)

    def test_trust_card_answers_back_and_writes_no_trust(self):
        # Tether does not answer Trust (B1170): the canary checks the card names its folder, then answers Back.
        trial = self.trial(thread=PENDING)
        card = trust_card(trial.cwd)
        key = str(trial.cwd)
        original = self.config.read_bytes()

        def request(route, body=None):
            if route == shared.API + 'menu':
                self.assertEqual(body, dict(session='%9', thread=PENDING, choice=2, label=canary.TRUST_LABELS[0],
                                            revision=REV))
                saved = shared._read(shared._store(canary.CODEX) / 'state.json')
                self.assertEqual(saved['running']['trust_keys'], [key])
                return {'accepted': True}
            self.assertTrue(route.startswith(shared.API + 'chat?'))
            return dict(thread=PENDING, **({'attention': card} if not body and len(self.requests.call_args_list) == 1
                                           else IDLE))

        self.requests.side_effect = request
        self.assertTrue(trial.check('trust-120', lambda: trial.trust(120)))
        self.assertEqual(self.config.read_bytes(), original)
        with patch.object(shared, '_kill_owned') as kill:
            trial.close_launch()
        kill.assert_called_once_with(self.subprocess, 'canary-test', '%9', 12, 14)
        self.assertEqual(self.config.read_bytes(), original)

    def test_trust_card_for_another_folder_sends_no_answer(self):
        trial = self.trial(thread=PENDING)
        for name, card in (('other folder', trust_card(trial.cwd, folder=trial.work / 'elsewhere')),
                           ('no folder', {key: value for key, value in trust_card(trial.cwd).items() if key != 'trust'})):
            self.requests.reset_mock()
            self.requests.return_value = dict(thread=PENDING, attention=card)
            with self.subTest(name), self.assertRaisesRegex(canary.Refused, 'does not name the canary folder'):
                trial.trust(120)
            self.assertTrue(all('chat?' in args[0] for args, _ in self.requests.call_args_list))

    def test_back_that_writes_a_trust_entry_fails(self):
        trial = self.trial(thread=PENDING)
        card = trust_card(trial.cwd)
        original = self.config.read_bytes()

        def request(route, body=None):
            if route == shared.API + 'menu':
                self.config.write_bytes(original + f'\n[projects."{trial.cwd}"]\ntrust_level = "trusted"\n'.encode())
                return {'accepted': True}
            return dict(thread=PENDING, **({'attention': card} if len(self.requests.call_args_list) == 1 else IDLE))

        self.requests.side_effect = request
        with self.assertRaisesRegex(canary.Refused, 'wrote a trust entry'):
            trial.trust(120)
        with patch.object(shared, '_kill_owned'):
            trial.close_launch()
        self.assertEqual(self.config.read_bytes(), original)  # the reserved canary key is still removed on close
        with shared._state(profile=canary.CODEX) as state:
            self.assertNotIn('trust_keys', state['running'])
            self.assertEqual(self.profile.cleanup(state['running']), [])

    def test_interrupted_run_removes_trust_and_reports_other_config_changes(self):
        trial = self.trial(thread=PENDING)
        trial.update_record(trust_keys=[str(trial.cwd)])
        self.config.write_text(f'model = "user change"\n\n[projects."{trial.cwd}"]\ntrust_level = "trusted"\n')
        with patch.object(shared, '_reclaim', return_value=True), shared._state(profile=canary.CODEX) as state:
            shared._interrupted(state, self.now, run=self.subprocess, profile=canary.CODEX)
            self.assertIsNone(state['running'])
            self.assertEqual(state['last']['result'], 'inconclusive')
            self.assertIn('Codex config.toml changed during the run', state['last']['issues'])
        self.assertEqual(self.config.read_text(), 'model = "user change"\n')
        self.assertFalse(trial.work.exists())

    def test_untrust_keeps_other_bytes_and_refuses_unsafe_tables(self):
        trial = self.trial()
        key = str(trial.cwd)
        header = f'[projects."{key}"]'
        for newline in ('\n', '\r\n'):
            for suffix in ('', f'# Keep this comment{newline}[other]{newline}answer = 42{newline}'):
                prefix = f'[projects.other]{newline}trust_level = "untrusted"{newline}{newline}'
                original = f'{prefix}{newline}{header}{newline}{codex_trust.TRUSTED}{newline}{suffix}'.encode()
                self.config.write_bytes(original)
                codex_trust.untrust(key, expect=self.home_id)
                expected = (prefix + newline + suffix) if suffix else prefix
                self.assertEqual(self.config.read_bytes(), expected.encode())
                codex_trust.untrust(key, expect=self.home_id)
        for rejected_key, text in (
            ('/workspace/real', '[projects."/workspace/real"]\ntrust_level = "trusted"\n'),
            (str(trial.work.parent / 'unowned'), 'model = "old"\n'),
            (key, f'{header}\n{codex_trust.TRUSTED}\nextra = true\n'),
            (key, f'{header} # keep ]\n{codex_trust.TRUSTED}\n'),
            (key, f'[projects]\n"{key}" = {{ trust_level = "trusted" }}\n'),
            (key, f'body = """\n{header}\n{codex_trust.TRUSTED}\n"""\n{header}\n{codex_trust.TRUSTED}\n'),
        ):
            with self.subTest(key=rejected_key, text=text):
                self.config.write_text(text)
                with self.assertRaises(codex_trust.TrustError):
                    codex_trust.untrust(rejected_key, expect=self.home_id)
                self.assertEqual(self.config.read_text(), text)

    def test_mutation_can_only_approve_exact_command_and_reports_b892(self):
        trial = self.trial()
        probe = (FIXTURES / 'approval-120.chat.json').read_text().replace('canary-yes.txt', 'canary-yes-120.txt')
        card = json.loads(probe)
        trial.screen = Mock(return_value=(FIXTURES / 'approval-120.ansi').read_text())
        trial.chat = Mock(return_value=card)
        self.requests.side_effect = [{'accepted': True},
                                     canary.ApiError(shared.API + 'approval', 503, error=RUNTIME_REFUSAL)]
        self.assertFalse(trial.check('approve-yes-120', lambda: trial.approve(120, yes=True)))
        self.assertEqual(trial.result['cases']['approve-yes-120']['reason'], RUNTIME_REFUSAL)
        self.assertTrue((trial.directory / 'approve-yes-120.ansi').is_file())
        self.assertEqual(self.requests.call_args.args, (shared.API + 'approval', {
            'session': '%9', 'thread': THREAD, 'choice': 1, 'approval': card['approval']['id'],
        }))
        text = card['approval']['text']
        for extra in ('; echo wrong', '\nother continuation'):
            self.requests.reset_mock(side_effect=True)
            self.requests.return_value = {'accepted': True}
            card['approval']['text'] = text + extra
            # A card that reads fine but names another command is the model's choice: inconclusive, not refused.
            with self.assertRaisesRegex(canary.CanaryError, 'different command') as caught:
                trial.approve(120, yes=True)
            self.assertNotIsInstance(caught.exception, canary.Refused)
            self.requests.assert_called_once()  # Prompt only; no approval write.
        key = 'approve-yes-120'
        trial.result['cases'][key].update(status='not run', reason='')
        self.requests.reset_mock(side_effect=True)
        self.requests.return_value = {'accepted': True}
        self.assertFalse(trial.check(key, lambda: trial.approve(120, yes=True)))
        self.assertEqual(trial.result['cases'][key]['status'], 'inconclusive')
        card['approval']['text'] = text
        card['approval']['options'] = card['approval']['options'][:2]
        self.requests.reset_mock(side_effect=True)
        with self.assertRaisesRegex(canary.Refused, 'did not verify the options'):
            trial.approve(120, yes=True)
        self.requests.assert_called_once()

    def test_reject_uses_no_choice_and_leaves_no_file(self):
        trial = self.trial(width=60)
        probe = (FIXTURES / 'approval-120.chat.json').read_text().replace('canary-yes.txt', 'canary-no-60.txt')
        trial.chat = Mock(side_effect=[json.loads(probe), IDLE])
        self.requests.return_value = {'accepted': True}
        trial.approve(60, yes=False)
        self.assertEqual(self.requests.call_args.args[1]['choice'], 3)
        self.assertFalse((trial.cwd / 'canary-no-60.txt').exists())

    def test_model_legs_and_the_max_refusal(self):
        trial = self.trial()
        trial.chat = Mock(return_value=IDLE)
        self.enterContext(patch.object(canary.model_picker, 'codex_typed', return_value=False))
        trial.result['cases']['model-120'] = {}
        receipt = dict(applied=True, message='Model changed for this session only')
        refusal = canary.ApiError(shared.API + 'model', 503, error='Tether cannot set Max reasoning here (B1345).')
        # A Codex where Tether does not type the level: Max is refused (B1345) and leaves the model and effort as they
        # were (review r2 #1). The list can still name the old model just after a switch.
        self.requests.side_effect = [option('Luna', 'low'), receipt, option('Luna', 'low'), option('Sol', 'medium'),
                                     refusal, option('Sol', 'medium'), receipt, option('Luna', 'low')]
        trial.model(120)
        writes = [body for (route, body), _ in self.requests.call_args_list if route == shared.API + 'model']
        self.assertEqual([body['effort'] for body in writes], ['medium', 'max', 'low'])
        self.assertTrue(all(body['active'] is False for body in writes))
        trial.chat.assert_called()
        self.assertEqual(trial.result['cases']['model-120']['advanced'], 'refused: B1345')
        # From Codex 0.177.3 Tether types /model <slug> --reasoning=max: the list must then show the model at Max.
        self.requests.reset_mock()
        self.requests.side_effect = [option('Luna', 'low'), receipt, option('Sol', 'medium'),
                                     receipt, option('Sol', 'medium'), option('Luna', 'max'), receipt, option('Luna', 'low')]
        trial.model(120)
        writes = [body for (route, body), _ in self.requests.call_args_list if route == shared.API + 'model']
        self.assertEqual([(body['label'], body['effort']) for body in writes], [('Sol', 'medium'), ('Luna', 'max'), ('Luna', 'low')])
        self.assertEqual(trial.result['cases']['model-120']['advanced'], 'applied: max')

    def test_max_refusal_fails_where_tether_types_the_level(self):
        # B1906: on a tab where Tether types /model <slug> --reasoning=max, a B1345 refusal is a regression, not a pass.
        trial = self.trial()
        trial.chat = Mock(return_value=IDLE)
        trial.result['cases']['model-120'] = {}
        receipt = dict(applied=True, message='Model changed for this session only')
        refusal = canary.ApiError(shared.API + 'model', 503, error='Tether cannot set Max reasoning here (B1345).')
        for typed, version, error in ((True, '0.177.3', (canary.Refused, 'where it types /model')),
                                      (False, '0.180.0', (canary.CanaryError, 'could not tell')),
                                      (False, VERSION, None)):
            with self.subTest(typed=typed, version=version), \
                    patch.object(canary.model_picker, 'codex_typed', return_value=typed) as asked:
                trial.result['tested_version'] = version
                self.requests.reset_mock()
                self.requests.side_effect = [option('Luna', 'low'), receipt, option('Sol', 'medium'),
                                             refusal, option('Sol', 'medium'), receipt, option('Luna', 'low')]
                if error:
                    with self.assertRaisesRegex(*error) as caught:
                        trial.model(120)
                    self.assertEqual(isinstance(caught.exception, canary.Refused), typed)
                else:
                    trial.model(120)
                    self.assertEqual(trial.result['cases']['model-120']['advanced'], 'refused: B1345')
                asked.assert_called_with(trial.entry)

    def test_model_leg_fails_when_max_is_not_confirmed_or_moves_the_effort(self):
        trial = self.trial()
        trial.chat = Mock(return_value=IDLE)
        trial.result['cases']['model-120'] = {}
        receipt = dict(applied=True, message='Model changed for this session only')
        other = canary.ApiError(shared.API + 'model', 503, error='Could not read the model list.')
        refusal = canary.ApiError(shared.API + 'model', 503, error='Tether cannot set Max reasoning here (B1345).')
        for answer, after, reason in ((receipt, option('Sol', 'medium'), 'did not confirm the chosen model and effort'),
                                      (dict(applied=True, message='Model changed'), option('Luna', 'max'),
                                       'did not confirm a session-only change'),
                                      (other, option('Sol', 'medium'), 'Could not read the model list'),
                                      (refusal, option('Luna', 'medium'), 'changed the model or effort')):
            with self.subTest(reason=reason):
                self.requests.reset_mock()
                self.requests.side_effect = [option('Luna', 'low'), receipt, option('Sol', 'medium'), answer, *[after] * 30]
                with self.assertRaisesRegex(canary.Refused, reason):
                    trial.model(120)

    def test_numbered_menu_escapes_only_after_verified_cards(self):
        trial = self.trial()
        models = menu('Select Model and Effort', ('Luna (current)', 'Sol'))
        levels = menu('Select Reasoning Level for Luna', ('Low (default)', 'Medium'), 'b' * 64)
        for returns_to_models in (False, True):
            with self.subTest(returns_to_models=returns_to_models):
                trace = Mock()
                trace.chat.side_effect = [IDLE, IDLE, {'attention': models}, {'attention': levels},
                                          *([{'attention': models}] if returns_to_models else []), IDLE]
                trace.request.side_effect = lambda route, body: (option('Luna', 'low') if route.endswith('model-options')
                                                                  else {'accepted': True})
                trial.chat, trial.request, trial.empty = trace.chat, trace.request, trace.empty
                trial.menu()
                target = dict(session='%9', thread=THREAD)
                # Escape names the card it closes (review r2 #2).
                escape = call.request(shared.API + 'key', dict(target, key='Escape', revision='b' * 64))
                back = call.request(shared.API + 'key', dict(target, key='Escape', revision=REV))
                read_options = call.request(shared.API + 'model-options', target)
                self.assertEqual(trace.mock_calls, [
                    call.chat(), call.empty(), call.chat(), call.empty(), read_options,
                    call.request(shared.API + 'message', dict(target, message='/model')),
                    call.chat(), call.request(shared.API + 'menu', dict(target, choice=1, label='Luna (current)',
                                                                         revision=REV)),
                    call.chat(), escape, call.chat(),
                    *([back, call.chat()] if returns_to_models else []), call.empty(), read_options,
                ])

    NINE = ('Terra', 'Luna', 'Sol', 'Nova', 'Vega', 'Lyra', 'Orion', 'Atlas', 'Rigel')

    def listed(self, labels=NINE, current=2):
        self.catalog = len(labels)
        return dict(option('Luna', 'low'), models=[dict(id=str(i), label=label, current=i == current)
                                                   for i, label in enumerate(labels, 1)])

    def model_card(self, labels, start=1, current=2, above=False, below=False):
        card = menu('Select Model and Effort', [label + (' (current)' if i == current else '')
                                                for i, label in enumerate(labels, start)])
        card['options'] = [dict(option, id=option['id'] + start - 1) for option in card['options']]
        return dict(card, window=dict(above=above, below=below))

    def run_menu(self, trial, card, listed):
        levels = menu('Select Reasoning Level for Luna', ('Low (default)', 'Medium'), 'b' * 64)
        trace = Mock()
        trace.chat.side_effect = [IDLE, IDLE, {'attention': card}, {'attention': levels}, IDLE]
        trace.request.side_effect = lambda route, body: listed if route.endswith('model-options') else {'accepted': True}
        trial.chat, trial.request, trial.empty = trace.chat, trace.request, trace.empty
        trial.menu()
        return trace

    def test_numbered_menu_needs_the_whole_window_codex_shows(self):
        # Review r1 #6: 9 models fill 8 rows with ↓. Rows 1-2 with no mark are a partial card.
        trial = self.trial()
        for card in (self.model_card(self.NINE[:2]),                              # too few rows, no ↓
                     self.model_card(self.NINE[:8]),                              # 8 rows without ↓
                     self.model_card(self.NINE[1:], start=2, below=True),         # ↓ under the last model
                     self.model_card(self.NINE[1:], start=2)):                    # rows 2-9 without ↑
            with self.subTest(ids=[option['id'] for option in card['options']], window=card['window']):
                with self.assertRaisesRegex(canary.Refused, 'did not verify the expected models'):
                    self.run_menu(trial, card, self.listed())
        for card in (self.model_card(self.NINE[:8], below=True),
                     self.model_card(self.NINE[1:], start=2, above=True)):
            with self.subTest(ids=[option['id'] for option in card['options']], window=card['window']):
                trace = self.run_menu(trial, card, self.listed())
                self.assertIn(call.request(shared.API + 'menu', dict(session='%9', thread=THREAD, choice=2,
                                                                     label='Luna (current)', revision=REV)),
                              trace.mock_calls)

    def test_numbered_menu_counts_models_from_the_catalog(self):
        # Review r2 #3: a card cut to 8 rows does not verify, because the catalog says there are 9.
        trial = self.trial()
        for catalog, error in ((9, 'did not verify the expected models'), (0, 'Could not read the Codex model catalog')):
            with self.subTest(catalog=catalog):
                listed = self.listed()
                self.catalog = catalog
                with self.assertRaisesRegex(canary.CanaryError, error):
                    self.run_menu(trial, self.model_card(self.NINE[:8]), listed)

    def test_numbered_menu_finds_the_current_model_by_number(self):
        # Two models with one name: the current one is the row with its number, not the first label that matches.
        trial = self.trial()
        labels = ('Terra', 'Luna', 'Luna')
        listed = self.listed(labels, current=3)
        trace = self.run_menu(trial, self.model_card(labels, current=3), listed)
        self.assertIn(call.request(shared.API + 'menu', dict(session='%9', thread=THREAD, choice=3,
                                                             label='Luna (current)', revision=REV)), trace.mock_calls)

    def test_numbered_menu_matches_a_window_of_a_longer_list_by_row_number(self):
        # B1329: Codex shows 8 rows at most. The card holds the window, each row under its real number.
        trial = self.trial()
        window = self.model_card(self.NINE[1:], start=2, above=True)
        listed = self.listed()
        levels = menu('Select Reasoning Level for Luna', ('Low (default)', 'Medium'), 'b' * 64)
        trace = Mock()
        trace.chat.side_effect = [IDLE, IDLE, {'attention': window}, {'attention': levels}, IDLE]
        trace.request.side_effect = lambda route, body: listed if route.endswith('model-options') else {'accepted': True}
        trial.chat, trial.request, trial.empty = trace.chat, trace.request, trace.empty
        trial.menu()
        self.assertIn(call.request(shared.API + 'menu', dict(session='%9', thread=THREAD, choice=2,
                                                             label='Luna (current)', revision=REV)), trace.mock_calls)

        shifted = dict(window, options=[dict(option, id=option['id'] - 1) for option in window['options']])
        trace = Mock()
        trace.chat.side_effect = [IDLE, IDLE, {'attention': shifted}, IDLE, IDLE]
        trace.request.side_effect = lambda route, body: listed if route.endswith('model-options') else {'accepted': True}
        trial.chat, trial.request, trial.empty = trace.chat, trace.request, trace.empty
        with self.assertRaisesRegex(canary.Refused, 'did not verify the expected models'):
            trial.menu()
        self.assertNotIn(shared.API + 'menu', [c.args[0] for c in trace.request.call_args_list])

    def test_numbered_menu_refuses_and_captures_unexpected_screens(self):
        trial = self.trial()
        models = menu('Select Model and Effort', ('Luna (current)', 'Sol'))
        levels = menu('Select Reasoning Level for Luna', ('Low', 'Medium'), 'b' * 64)
        model_chat, effort_chat = {'attention': models}, {'attention': levels}
        trial.capture_case = Mock(return_value='menu-120.ansi')
        self.requests.side_effect = lambda route, body: (option('Luna', 'low') if route.endswith('model-options')
                                                         else {'accepted': True})
        cases = (
            ('unverified effort', [{'attention': dict(levels, menu_verified=False)}], 0),
            ('wrong model in effort card', [{'attention': dict(levels, question='Select Reasoning Level for Sol')}], 0),
            ('missing current effort', [{'attention': menu(levels['question'], ('Medium', 'High'), 'b' * 64)}], 0),
            ('unverified parent', [effort_chat, {'attention': dict(models, menu_verified=False)}], 1),
            ('changed parent choices', [effort_chat, {'attention': menu(models['question'], ('Luna', 'Other'))}], 1),
            ('approval instead of parent', [effort_chat, dict(model_chat, approval={'id': REV})], 1),
            ('composer did not return', [effort_chat, model_chat, {'state': 'Working'}], 2),
        )
        for name, chats, escapes in cases:
            with self.subTest(name=name):
                trial.chat = Mock(side_effect=[IDLE, IDLE, model_chat, *chats])
                self.requests.reset_mock()
                trial.capture_case.reset_mock()
                self.assertFalse(trial.check('menu-120', trial.menu))
                row = trial.result['cases']['menu-120']
                self.assertEqual((row['status'], row['capture']), ('refused', 'menu-120.ansi'))
                trial.capture_case.assert_called_once_with('menu-120')
                routes = [(route.removeprefix(shared.API), body) for (route, body), _ in self.requests.call_args_list]
                # No extra key or picker call after the refusal.
                self.assertEqual([route for route, _ in routes], ['model-options', 'message', 'menu', *['key'] * escapes])
                self.assertTrue(all(body['key'] == 'Escape' for route, body in routes if route == 'key'))

    def test_queue_needs_new_user_record_and_empty_composer(self):
        trial = self.trial()
        trial.chat = Mock(side_effect=[{'state': 'Working'}, IDLE])
        def request(route, body):
            if body['message'] != canary.QUEUE:
                return dict(accepted=True, delivery='submitted')
            Path(trial.transcript).write_text(json.dumps(dict(type='response_item', payload=dict(
                type='message', role='user', content=[dict(type='input_text', text=canary.QUEUE)]))) + '\n')
            return dict(accepted=True, delivery='queued')

        self.requests.side_effect = request
        trial.queue()
        self.assertEqual(self.requests.call_args.args[1]['message'], canary.QUEUE)
        trial.empty.assert_called_once()
        self.assertIn(canary.QUEUE, canary.prompt_actions.plain((FIXTURES / 'queue-120.ansi').read_text()))

    def test_stop_only_accepts_interrupted_abort_after_escape(self):
        trial = self.trial()
        transcript = Path(trial.transcript)

        def abort(reason):
            return json.dumps(dict(type='event_msg', payload=dict(type='turn_aborted', reason=reason))) + '\n'

        for reason in ('interrupted', 'other'):
            transcript.write_text(abort('interrupted'))
            trial.chat = Mock(side_effect=[{'state': 'Working'}, *([IDLE] * 42)])
            self.requests.reset_mock()
            def request(route, body):
                if route == shared.API + 'key':
                    self.assertEqual(body, dict(session='%9', thread=THREAD, key='Escape', stop=True))
                    with transcript.open('a') as stream:
                        stream.write(abort(reason))
                return dict(accepted=True)
            self.requests.side_effect = request
            with self.subTest(reason=reason):
                if reason == 'interrupted':
                    trial.stop()
                else:
                    with self.assertRaisesRegex(canary.CanaryError, 'did not record an interrupted abort'):
                        trial.stop()
        self.assertIn('Conversation interrupted', canary.prompt_actions.plain((FIXTURES / 'stop-120.ansi').read_text()))

    def test_center_skip_and_reader_contract_if_present(self):
        trial = self.trial()
        self.assertEqual(trial.result['cases']['command-center-60']['reason'], canary.SKIP['command-center'])
        with patch.object(canary, 'import_module', return_value=object()):
            self.assertEqual(self.profile.result(VERSION, trial.directory)['cases']['command-center-60']['status'],
                             'not run')
        trial.chat = Mock(side_effect=[IDLE, dict(IDLE, attention=dict(reason='command-center', requiresResponse=False))])
        self.requests.return_value = {'accepted': True}
        trial.command_center()
        self.requests.assert_called_once_with(shared.API + 'key', dict(session='%9', thread=THREAD, key='Left'))

    def test_local_changelog_filters_by_version_and_never_requires_codex_binary(self):
        cache = paths.CODEX / 'cache'
        cache.mkdir()
        with patch.object(canary.shutil, 'which', return_value=None):
            self.assertEqual(canary._changelog(VERSION), 'not available')
            (cache / 'changelog.md').write_text('## [0.172.0] - release\n- Changed the menu\n- Other work\n'
                                               '## 0.171.0\n- Old approval change\n')
            self.assertEqual(canary._changelog(VERSION), ['- Changed the menu'])
            self.assertEqual(canary._changelog('0.171.0'), ['- Old approval change'])

    def test_config_digest_ignores_whitespace_and_key_order(self):
        self.config.write_text('model = "old"\nsince = 2026-12-04\n')
        self.trial()
        self.config.write_text('since=2026-12-04\n\nmodel   =   "old" # Keep this comment\n')
        with shared._state(profile=canary.CODEX) as state:
            self.assertEqual(self.profile.cleanup(state['running']), [])

    def test_config_digest_distinguishes_missing_and_invalid_files(self):
        self.config.unlink()
        self.assertEqual(canary._config_digest(), 'missing')
        for invalid in (b'model =', b'\xff'):
            with self.subTest(invalid=invalid):
                self.config.write_bytes(invalid)
                self.assertEqual(canary._config_digest(), 'invalid')

    def test_config_value_issue_on_finished_pass_and_codex_alert_source_and_tag(self):
        trial = self.trial()
        for row in trial.result['cases'].values():
            row.update(status='pass')
        self.config.write_text('model = "user change"\n')
        with shared._state(profile=canary.CODEX) as state:
            trial.result['issues'] = self.profile.cleanup(state['running'])
            shared._finish(state, trial.result, trial.directory, self.now, profile=canary.CODEX)
        self.assertEqual(trial.result['result'], 'inconclusive')
        self.assertEqual(trial.result['issues'], ['Codex config.toml changed during the run'])
        self.items.assert_not_called()
        trial.result['cases']['approve-yes-120'].update(status='refused', reason=RUNTIME_REFUSAL)
        with shared._state(profile=canary.CODEX) as state:
            shared._finish(state, trial.result, trial.directory, self.now, profile=canary.CODEX)
            state_notice = state['notify']
        self.assertEqual(self.items.call_args.args[0],
                         f'Codex CLI {VERSION} changed a screen: approve-yes-120: {RUNTIME_REFUSAL}')
        self.assertEqual(self.items.call_args.kwargs['source'], 'Codex canary')
        self.assertIn(f'server/fixtures/codex_{VERSION}_approve-yes/', self.items.call_args.kwargs['details'][-1])
        shared._send_notice(self.send, shared._notice_key(state_notice), self.now, canary.CODEX)
        self.assertEqual(self.send.call_args.args[0]['tag'], f'codex-canary-{VERSION}')

    def test_prime_refreshes_pending_id_before_each_attempt_and_after_refusal(self):
        trial = self.trial(thread=PENDING)
        trace = Mock()
        trial.request, trial.empty = trace.request, trace.empty
        first, second, third, fourth = ('pending-13-55', 'pending-14-56', 'pending-15-57', 'pending-16-58')
        conflict = canary.ApiError(MESSAGE, 409)
        transient = canary.ApiError(MESSAGE, 503, error=canary.RETRY_SEND)
        title = canary.ApiError(MESSAGE, 503, error=canary.RETRY_TITLE)
        trace.request.side_effect = [pending_chat(first), conflict, pending_chat(second),
                                     pending_chat(second), transient, pending_chat(third),
                                     pending_chat(third), title, pending_chat(fourth),
                                     pending_chat(fourth), {'accepted': True}]
        self.assertTrue(trial.send(canary.PRIME)['accepted'])
        self.assertEqual(trace.mock_calls, [
            call.request(CHAT), call.request(MESSAGE, dict(session='%9', thread=first, message=canary.PRIME)),
            call.request(CHAT), call.empty(),
            call.request(CHAT), call.request(MESSAGE, dict(session='%9', thread=second, message=canary.PRIME)),
            call.request(CHAT), call.empty(),
            call.request(CHAT), call.request(MESSAGE, dict(session='%9', thread=third, message=canary.PRIME)),
            call.request(CHAT), call.empty(),
            call.request(CHAT), call.request(MESSAGE, dict(session='%9', thread=fourth, message=canary.PRIME)),
        ])
        self.assertEqual(trial.thread, fourth)

    def test_prime_stops_on_uuid_before_write_or_after_conflict(self):
        trial = self.trial(thread=PENDING)
        bound = pending_chat(THREAD)
        conflict = canary.ApiError(MESSAGE, 409)
        for after_conflict in (False, True):
            with self.subTest(after_conflict=after_conflict):
                self.requests.reset_mock()
                self.requests.side_effect = [pending_chat(), conflict, bound] if after_conflict else [bound]
                with self.assertRaisesRegex(canary.CanaryError, 'started a conversation before the first message'):
                    trial.send(canary.PRIME)
                self.assertEqual(self.requests.call_args_list, [
                    *([call(CHAT), call(MESSAGE, dict(session='%9', thread=PENDING, message=canary.PRIME))]
                      if after_conflict else []),
                    call(CHAT),
                ])
                trial.empty.assert_not_called()

    def test_prime_does_not_retry_when_pending_chat_is_working_or_has_a_draft(self):
        trial = self.trial(thread=PENDING)
        fault = canary.ApiError(MESSAGE, 503, error=canary.RETRY_SEND)
        draft = canary.Refused('There is an unsent draft in the agent input. Clear it, then send again.')
        for chat, empty_error, expected in ((pending_chat(state='Working'), None, fault),
                                            (pending_chat(), draft, draft)):
            with self.subTest(chat=chat, empty_error=empty_error):
                self.requests.reset_mock()
                self.requests.side_effect = [pending_chat(), fault, chat]
                trial.empty.side_effect = empty_error
                with self.assertRaises(type(expected)) as caught:
                    trial.send(canary.PRIME)
                self.assertIs(caught.exception, expected)
                self.assertEqual(self.requests.call_args_list, [
                    call(CHAT), call(MESSAGE, dict(session='%9', thread=PENDING, message=canary.PRIME)), call(CHAT),
                ])

    def test_prime_reports_title_refusal_or_conflict_at_retry_deadline(self):
        trial = self.trial(thread=PENDING)
        title = canary.ApiError(MESSAGE, 503, error=canary.RETRY_TITLE)
        conflict = canary.ApiError(MESSAGE, 409)

        def request(route, body=None):
            if route == CHAT:
                return pending_chat()
            raise failure

        self.requests.side_effect = request
        for failure, expected_type, reason in ((title, canary.Refused, canary.RETRY_TITLE),
                                               (conflict, canary.ApiError, str(conflict))):
            with self.subTest(code=failure.code):
                trial.empty.reset_mock()
                start = self.clock()
                with self.assertRaises(expected_type) as caught:
                    trial.send(canary.PRIME)
                self.assertEqual(str(caught.exception), reason)
                self.assertEqual(self.clock() - start, 30)
                self.assertEqual(trial.empty.call_count, 61)  # First probe plus two per second through the deadline.

    def test_send_does_not_retry_other_errors_or_later_messages(self):
        trial = self.trial(thread=PENDING)
        fault = canary.ApiError(MESSAGE, 503, error=canary.RETRY_SEND)
        for message, error, error_type in (
            (canary.PRIME, canary.ApiError(MESSAGE, 503, error='Other refusal'), canary.Refused),
            (canary.PRIME, canary.ApiError(MESSAGE, 503, error=canary.RETRY_SEND, delivery='unknown'), canary.ApiError),
            (canary.PRIME, canary.ApiError(MESSAGE, 503, error=shared.TRANSPORT_ERROR), canary.ApiError),
            (canary.PRIME, canary.ApiError(MESSAGE, 409, delivery='unknown'), canary.ApiError),
            (canary.PRIME, canary.ApiError(MESSAGE, 409, hold=True), canary.CanaryError),
            ('Later message', fault, canary.Refused),
            ('Later message', canary.ApiError(MESSAGE, 409), canary.ApiError),
        ):
            with self.subTest(message=message, code=error.code, error=error.error,
                              delivery=error.delivery, hold=error.hold):
                self.requests.reset_mock()
                prime = message == canary.PRIME
                self.requests.side_effect = [pending_chat(), error] if prime else [error]
                with self.assertRaises(error_type):
                    trial.send(message)
                self.assertEqual(self.requests.call_args_list, [
                    *([call(CHAT)] if prime else []),
                    call(MESSAGE, dict(session='%9', thread=PENDING, message=message)),
                ])

    def test_wait_ready_waits_for_composer_after_chat_goes_idle(self):
        trial = self.trial()
        trace = Mock()
        trial.chat, trial.empty = trace.chat, trace.empty
        trace.chat.side_effect = [{'state': 'Working'}, IDLE, IDLE, IDLE]
        trace.empty.side_effect = [canary.Refused('Cannot find the Codex input box on screen.'), None, None]
        start = self.clock()
        self.assertTrue(trial.wait_ready('Codex was not ready', seconds=1.5))
        self.assertEqual(self.clock() - start, 1.5)
        self.assertEqual(trace.mock_calls, [call.chat(), *([call.chat(), call.empty()] * 3)])

    def test_wait_ready_requires_two_consecutive_passing_reads(self):
        trial = self.trial()
        refusal = canary.Refused('Could not verify the Codex input box.')
        for label, chats, probes, expected_calls, elapsed in (
            ('stable', [IDLE, IDLE], [None, None], [call.chat(), call.empty()] * 2, .5),
            ('composer refused', [IDLE] * 4, [None, refusal, None, None], [call.chat(), call.empty()] * 4, 1.5),
            ('chat became busy', [IDLE, {'state': 'Working'}, IDLE, IDLE], [None] * 3,
             [call.chat(), call.empty(), call.chat(), *([call.chat(), call.empty()] * 2)], 1.5),
        ):
            with self.subTest(label=label):
                trace = Mock()
                trial.chat, trial.empty = trace.chat, trace.empty
                trace.chat.side_effect = chats
                trace.empty.side_effect = probes
                start = self.clock()
                self.assertTrue(trial.wait_ready('Codex was not ready'))
                self.assertEqual(trace.mock_calls, expected_calls)
                self.assertEqual(self.clock() - start, elapsed)

    def test_wait_ready_reports_the_composer_refusal_at_deadline(self):
        trial = self.trial()
        trial.chat = Mock(return_value=IDLE)
        del trial.empty  # Use the same read-only probe as the runner.
        earlier = RuntimeError('Cannot find the Codex input box on screen.')
        latest = RuntimeError('Could not verify the Codex input box.')
        start = self.clock()
        with patch.object(terminal_input, 'empty_prompt', side_effect=[earlier, earlier, latest]) as empty:
            with self.assertRaises(canary.Refused) as caught:
                trial.wait_ready('Codex was not ready', seconds=1)
        self.assertEqual(str(caught.exception), str(latest))
        self.assertEqual(self.clock() - start, 1)
        self.assertEqual(empty.call_args_list, [call(dict(id='%9', agent='codex'), run=self.subprocess,
                                                     read_only=True)] * 3)

    def test_wait_ready_reports_non_idle_at_deadline_even_after_a_composer_refusal(self):
        trial = self.trial()
        working = {'state': 'Working'}
        trial.chat = Mock(side_effect=[IDLE, working, working])
        trial.empty.side_effect = canary.Refused('Cannot find the Codex input box on screen.')
        start = self.clock()
        with self.assertRaises(canary.CanaryError) as caught:
            trial.wait_ready('Codex did not return to idle', seconds=1)
        self.assertIs(type(caught.exception), canary.CanaryError)
        self.assertEqual(str(caught.exception), 'Codex did not return to idle')
        self.assertEqual(self.clock() - start, 1)
        trial.empty.assert_called_once_with()

    def test_menu_refusal_runs_after_queue_and_stop_and_stops_only_later_cases(self):
        # Live run 4 on 0.172.0: the 60-column effort card wraps and Tether refuses it. Queue and Stop leave no screen
        # open, so they run first; the refused card stays open, so the approvals after it must not run.
        trial = self.trial()
        calls = Mock()
        def menu():
            calls.menu()
            raise canary.Refused('The numbered effort card did not verify the expected model')
        trial.start, trial.menu = calls.start, menu
        trial.wait_idle, trial.empty, trial.prime = Mock(), calls.empty, calls.prime
        trial.chat = calls.chat
        calls.chat.return_value = IDLE
        trial.model, trial.queue, trial.stop, trial.approve = calls.model, calls.queue, calls.stop, calls.approve
        trial.capture_case = Mock(return_value='capture.ansi')
        trial.close_launch, trial.trust = calls.close, calls.trust
        trial.narrow = lambda width: nullcontext()
        trial.require_width = Mock()
        trial.exercise(None)
        cases = trial.result['cases']
        for width in (120, 60):
            self.assertEqual([cases[f'{name}-{width}']['status'] for name in ('model', 'queue', 'stop', 'menu')],
                             ['pass', 'pass', 'pass', 'refused'])
            self.assertEqual([cases[f'approve-{answer}-{width}']['status'] for answer in ('yes', 'no')],
                             ['not run', 'not run'])
        calls.approve.assert_not_called()

    def test_launch_stops_at_refusal_then_checks_other_width_and_trust(self):
        trial = self.trial()
        calls = Mock()
        def approve(width, *, yes):
            calls.approve(width, yes=yes)
            raise canary.Refused(RUNTIME_REFUSAL)
        trial.start, trial.approve = calls.start, approve
        trial.wait_idle, trial.empty, trial.prime = Mock(), calls.empty, calls.prime
        trial.chat = calls.chat
        calls.chat.return_value = IDLE
        trial.model, trial.menu, trial.queue, trial.stop = calls.model, calls.menu, calls.queue, calls.stop
        trial.capture_case = Mock(return_value='capture.ansi')
        trial.close_launch = calls.close
        trial.trust = calls.trust
        trial.narrow = lambda width: nullcontext()
        trial.require_width = Mock()
        trial.exercise(None)
        self.assertEqual(calls.mock_calls, [
            call.start('main'), call.chat(), call.empty(), call.chat(), call.empty(),
            call.prime(calls.start.return_value),
            call.model(120), call.queue(), call.stop(), call.menu(),
            call.approve(120, yes=True), call.close(),
            call.start('main-60'), call.chat(), call.empty(), call.chat(), call.empty(),
            call.prime(calls.start.return_value),
            call.model(60), call.queue(), call.stop(), call.menu(),
            call.approve(60, yes=True), call.close(),
            call.start('trust-120'), call.trust(120), call.close(),
            call.start('trust-60'), call.trust(60), call.close(),
        ])
        self.assertEqual(trial.result['cases']['stop-60']['status'], 'pass')
        self.assertEqual(trial.result['cases']['approve-no-60']['status'], 'not run')
        self.assertIn(RUNTIME_REFUSAL, trial.result['cases']['approve-no-60']['reason'])

    def test_successful_launch_checks_command_center_only_after_last_width_approvals(self):
        trial = self.trial()
        trial.result['cases']['command-center-60'].update(status='not run', reason='')
        calls = Mock()
        for name in ('start', 'chat', 'empty', 'prime', 'model', 'menu', 'queue', 'stop', 'approve', 'command_center',
                     'trust'):
            setattr(trial, name, getattr(calls, name))
        calls.chat.return_value = IDLE
        trial.wait_idle = Mock()
        trial.close_launch = calls.close
        trial.narrow = lambda width: nullcontext()
        trial.require_width = Mock()
        trial.exercise(None)
        self.assertEqual(calls.mock_calls, [
            call.start('main'), call.chat(), call.empty(), call.chat(), call.empty(),
            call.prime(calls.start.return_value),
            call.model(120), call.queue(), call.stop(), call.menu(),
            call.approve(120, yes=True), call.approve(120, yes=False), call.close(),
            call.start('main-60'), call.chat(), call.empty(), call.chat(), call.empty(),
            call.prime(calls.start.return_value),
            call.model(60), call.queue(), call.stop(), call.menu(),
            call.approve(60, yes=True), call.approve(60, yes=False), call.command_center(), call.close(),
            call.start('trust-120'), call.trust(120), call.close(),
            call.start('trust-60'), call.trust(60), call.close(),
        ])

    def test_login_capture_withholds_screen_and_card(self):
        trial = self.trial()
        trial.screen = Mock(return_value='Sign in to Codex\nSecret code\n')
        self.assertEqual(trial.capture_case('trust-120'), 'trust-120.txt')
        self.assertFalse((trial.directory / 'trust-120.ansi').exists())
        self.assertFalse((trial.directory / 'trust-120.json').exists())
        self.requests.assert_not_called()


class TrustCardShapeTests(unittest.TestCase):
    """Review r2 finding 6: the canary's trust card has the fields that attention() gives a real verified card."""

    def test_the_fixture_matches_the_real_attention_shape(self):
        import re
        import terminal_input
        screen = (Path(__file__).with_name('fixtures') / 'codex_0.177.3_trust' / 'trust-120.ansi').read_text()
        plain = re.sub(r'\x1b\[[0-9;]*m', '', screen)
        entry = {'agent': 'codex', 'id': '%9', 'owner_pid': 41, 'process_start': 7}
        with patch.dict(terminal_input._attention_seen, clear=True):
            terminal_input.attention(entry, plain, False, now=0, styled_screen=screen)
            found = terminal_input.attention(entry, plain, False, now=4, styled_screen=screen)
        self.assertEqual(tuple(found['trust']), TRUST_FIELDS)
        self.assertEqual(tuple(trust_card('/srv/x')['trust']), TRUST_FIELDS)


if __name__ == '__main__':
    unittest.main()

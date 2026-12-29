"""Task launch tests use temporary prompt files and mocked processes, never live tmux."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, call, patch

import agent_tab_cli
import agent_tabs
import antigravity_models
import antigravity_provider
import delegate
import helper_close
import paths
import model_catalog
import server
from own_time import own_time

THREAD = '0f8fad5b-d9cb-469f-a165-70867728950e'

import spend_guard
# The Gemini-key launch passes the cost guard's ledger folder to the proxy (B1203 phase 3a).
def gemini_ledger():
    return f'{spend_guard.LEDGER_ENV}={shlex.quote(str(spend_guard.gemini_ledger()))} '


def entry(**extra):
    return dict({'id': '%12', 'agent': 'claude', 'thread': THREAD, 'writable': True,
                 'transcript': '/project/chat.jsonl'}, **extra)


def body(**extra):
    return dict({'session': '%12', 'thread': THREAD, 'agent': 'claude', 'message': 'Fix the bug'}, **extra)


class ValidationTests(unittest.TestCase):
    def test_optional_effort_must_be_supported(self):
        source = entry()
        for effort in (None, 'low', 'medium', 'high', 'xhigh', 'max'):
            self.assertIs(delegate.validate(body(effort=effort), [source]), source)
        for effort in ('auto', 'ultra', '', False, 1, [], {}, 'high; command'):
            with self.subTest(effort=effort), self.assertRaisesRegex(ValueError, '^Choose an effort from the list\\.$'):
                delegate.validate(body(effort=effort), [source])

    def test_ultra_is_supported_only_for_codex(self):
        source = entry()
        self.assertIs(delegate.validate(body(agent='codex', effort='ultra'), [source]), source)
        with self.assertRaisesRegex(ValueError, 'Choose an effort'):
            delegate.validate(body(agent='claude', effort='ultra'), [source])

    def test_optional_model_must_be_listed_for_the_target_agent(self):
        models = {'claude': [{'id': 'opus', 'label': 'Opus'}],
                  'codex': [{'id': 'test-codex', 'label': 'Test Codex'}]}
        source = entry()
        for agent, model in (('claude', 'opus'), ('codex', 'test-codex')):
            with self.subTest(agent=agent):
                self.assertIs(delegate.validate(body(agent=agent, model=model), [source], models=models), source)
        for model in ('unknown', 'test-codex', '', False, 1, [], {}):
            with self.subTest(model=model), self.assertRaisesRegex(ValueError, '^Choose a model from the list\\.$'):
                delegate.validate(body(model=model), [source], models=models)
        with patch.object(delegate, 'task_models', return_value=models) as load:
            delegate.validate(body(model='opus'), [source])
            load.assert_called_once_with()
        with patch.object(delegate, 'task_models') as load:
            for request in (body(), body(model=None)):
                self.assertIs(delegate.validate(request, [source]), source)
            load.assert_not_called()

    def test_antigravity_validation_uses_model_key_for_installation(self):
        source = entry()
        request = body(agent='antigravity', context=True, effort='max')
        with patch.object(delegate, 'task_models', return_value={'antigravity': []}) as load, \
                patch.object(delegate.antigravity_provider, 'launch', return_value=None) as launch:
            self.assertIs(delegate.validate(request, [source], models={'antigravity': []}), source)
            load.assert_not_called()
            launch.assert_called_once_with(source)
            launch.reset_mock()
            with self.assertRaisesRegex(ValueError, '^Antigravity is not installed on this server\\.$'):
                delegate.validate(request, [source], models={})
            load.assert_not_called()
            launch.assert_not_called()
            # Without a model, the install check reads the provider status, not the whole model list.
            with patch.object(delegate.antigravity_provider, 'status', return_value={'agy_installed': True}):
                self.assertIs(delegate.validate(request, [source]), source)
            with patch.object(delegate.antigravity_provider, 'status', return_value={'agy_installed': False}), \
                    self.assertRaisesRegex(ValueError, '^Antigravity is not installed on this server\\.$'):
                delegate.validate(request, [source])
            load.assert_not_called()

    def test_antigravity_validation_rejects_unlisted_models_and_unsupported_effort_and_allows_review(self):
        source = entry()
        with patch.object(delegate.antigravity_provider, 'launch', return_value=None) as launch:
            for extra, error in (({'model': 'gemini-test'}, "gemini-test is not in this account's list (no models listed yet)."),
                                 ({'model': 'opus'}, "opus is not in this account's list (no models listed yet)."),
                                 ({'effort': 'ultra'}, 'Choose an effort from the list.')):
                with self.subTest(extra=extra), self.assertRaises(ValueError) as raised:
                    delegate.validate(body(agent='antigravity', **extra), [source], models={'antigravity': []})
                self.assertEqual(str(raised.exception), error)
            launch.assert_not_called()
            models = {'antigravity': [{'id': 'gemini-test'}]}
            self.assertIs(delegate.validate(body(agent='antigravity', model='gemini-test'), [source], models), source)
            for review in ('source', 'new', True):
                with self.subTest(review=review):
                    self.assertIs(delegate.validate(body(agent='antigravity', review=review), [source], models), source)

    def test_antigravity_model_and_effort_are_mutually_exclusive(self):
        source = entry()
        error = r'^An Antigravity model sets its own effort\. Send the model or the effort, not both\.$'
        with patch.object(antigravity_models, 'models') as listing:
            for model, effort in (('gemini-4-hydrogen-low', 'high'), ('gemini-4-hydrogen-medium', 'medium')):
                request = body(agent='antigravity', model=model, effort=effort)
                with self.subTest(model=model):
                    with self.assertRaisesRegex(ValueError, error):
                        delegate.validate(request, [source])
                    with self.assertRaisesRegex(ValueError, error):
                        delegate.first_task(request)
            listing.assert_not_called()

    def test_agent_tab_entry_points_default_to_google_and_require_explicit_test_vertex(self):
        parsed = agent_tab_cli.arguments(['start', '--agent', 'antigravity', '--model', 'gemini-test', 'Task'])
        self.assertEqual((parsed['agent'], parsed['model']), ('antigravity', 'gemini-test'))
        self.assertNotIn('test', parsed)
        for test in (False, 'true', 1, None, True):
            with self.subTest(test=test):
                request = agent_tabs._start_request(body(agent='antigravity', test=test, credential='vertex'), entry())
                self.assertEqual(request['agent'], 'antigravity')
                self.assertNotIn('credential', request)
        request = agent_tabs._start_request(body(agent='antigravity', test=True, signin='vertex'), entry())
        self.assertEqual((request['signin'], request['launch_role']), (antigravity_provider.VERTEX, 'test'))
        self.assertNotIn('credential', request)
        request = agent_tabs._start_request(body(agent='codex', credential='vertex'), entry())
        self.assertNotIn('credential', request)
        request = agent_tabs._start_request({'message': 'Task', 'effort': 'high'}, entry(agent='antigravity'))
        self.assertEqual((request['agent'], request['effort']), ('antigravity', 'high'))
        self.assertNotIn('credential', request)

    def test_vertex_model_validation_uses_the_vertex_catalog_and_checks_ready(self):
        source = entry()
        request = body(agent='antigravity', test=True, launch_role='test', signin=antigravity_provider.VERTEX,
                       model='vertex-model')
        with (patch.object(agent_tabs.roles, 'paid_allowed', return_value=True),
              patch.object(antigravity_provider, 'vertex_ready', return_value=True) as ready,
              patch.object(antigravity_provider, 'status', return_value={'agy_installed': True}),
              patch.object(antigravity_provider, 'launch') as consumer,
              patch.object(antigravity_models, 'models', return_value=[{'id': 'vertex-model'}]) as models):
            self.assertIs(delegate.validate(request, [source]), source)
            delegate._check_launch_model('antigravity', request['model'], antigravity_provider.VERTEX)
            with self.assertRaisesRegex(ValueError, r'consumer-model is not in the Vertex AI list \(vertex-model\)\.'):
                delegate.validate(dict(request, model='consumer-model'), [source])
            self.assertEqual([call.args for call in models.call_args_list], [('vertex',)] * 3)
            ready.return_value = False
            models.reset_mock()
            with self.assertRaises(ValueError) as raised:
                delegate.validate(request, [source])
            self.assertEqual(str(raised.exception), antigravity_provider.VERTEX_MISSING)
            consumer.assert_not_called()
            models.assert_not_called()

    def test_ui_delegate_refuses_a_client_supplied_credential(self):
        for credential in ('vertex', 'gemini-key', None):
            with self.subTest(credential=credential), self.assertRaisesRegex(ValueError, 'Plan usage'):
                delegate.check_place(body(agent='antigravity', credential=credential))

    def test_worktree_refuses_new_reviewer_but_accepts_source_reviewer(self):
        source = entry()
        with self.assertRaises(ValueError) as raised:
            delegate.validate(body(worktree='feature/task', review='new'), [source])
        self.assertEqual(str(raised.exception), "A reviewer tab stays in this tab's folder, so it can see the work. Turn off the new worktree or the new tab review.")
        self.assertIs(delegate.validate(body(worktree='feature/task', review='source'), [source]), source)

    def test_normalize_review_accepts_only_the_documented_types(self):
        for value, expected in ((False, None), (True, 'source'), ('source', 'source'), ('new', 'new')):
            with self.subTest(value=value):
                self.assertEqual(delegate.normalize_review(value), expected)
                delegate.validate(body(review=value), [entry()])
        for value in (0, 1, None, 'false', '', [], {}, 1.0):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'Context and review'):
                delegate.normalize_review(value)

    def test_new_reviewer_requires_a_saved_writable_source_and_allows_empty_task(self):
        error = ('A reviewer tab needs a Claude, Codex or Antigravity chat with a saved conversation. '
                 'Send a first message, then try again.')
        for source in (entry(thread=None), entry(thread='pending-123-1'), entry(pending_conversation=True),
                       entry(transcript=None), entry(transcript=''), entry(writable=False),
                       entry(agent='shell')):
            with self.subTest(source=source), self.assertRaises(ValueError) as raised:
                delegate.validate(body(thread=source['thread'], review='new', context=True), [source])
            self.assertEqual(str(raised.exception), error)
        for agent in ('claude', 'codex', 'antigravity'):
            delegate.validate(body(review='new', message=' \n\t '), [entry(agent=agent)])
        for message in (None, 'x' * 20001, '\r'):
            with self.subTest(message=message), self.assertRaises(ValueError):
                delegate.validate(body(review='new', message=message), [entry()])

    def test_optional_name_is_bounded_and_has_no_controls(self):
        for name in (None, 1, '', '  ', 'x' * 61, 'name\n', '\tname', 'name\x7f'):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'tab name'):
                delegate.validate(body(name=name), [entry()])
        delegate.validate(body(name='  ' + 'x' * 60 + '  '), [entry()])

    def test_accepts_defaults_and_plain_tasks_from_shells(self):
        source = entry()
        self.assertIs(delegate.validate(body(), [source]), source)
        source = entry(agent='shell', thread=None, writable=False)
        self.assertIs(delegate.validate(body(thread=None), [source]), source)

    def test_rejects_bad_requests(self):
        for extra in ({'session': None}, {'session': '%1;pwd'}, {'session': '%99'},
                      {'thread': None}, {'agent': 'gemini'}, {'agent': []},
                      {'message': None}, {'message': ' \n\t '}, {'message': 'x' * 20001},
                      {'context': 1}, {'context': None}, {'review': 'false'}, {'review': 0}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                delegate.validate(body(**extra), [entry()])

    def test_rejects_controls_even_at_stripped_edges(self):
        for control in ('\0', '\r', '\x1b', '\x7f', '\x85', '\x9b'):
            with self.subTest(control=repr(control)), self.assertRaisesRegex(ValueError, 'control characters'):
                delegate.validate(body(message=control + 'task'), [entry()])
        delegate.validate(body(message='  Hello\n\tworld  '), [entry()])
        delegate.validate(body(message=' ' + 'x' * 20000 + ' '), [entry()])

    def test_thread_error_is_specific(self):
        with self.assertRaisesRegex(ValueError, '^This tab changed conversations. Reload it and try again.$'):
            delegate.validate(body(thread='stale'), [entry()])

    def test_context_requires_a_saved_supported_conversation(self):
        for source in (entry(thread=None), entry(thread='unsafe;command'), entry(pending_conversation=True),
                       entry(agent='shell')):
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, 'Context needs'):
                delegate.validate(body(thread=source['thread'], context=True), [source])
        for agent in ('claude', 'codex', 'antigravity'):
            delegate.validate(body(context=True), [entry(agent=agent)])

    def test_review_requires_writable_supported_source(self):
        for source in (entry(writable=False), entry(agent='shell')):
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, 'Review needs'):
                delegate.validate(body(review=True), [source])
        for agent in ('claude', 'codex', 'antigravity'):
            delegate.validate(body(thread=None, review=True), [entry(agent=agent, thread=None)])


class CheckPlaceTests(unittest.TestCase):
    def test_delegate_place_rules(self):
        for body in ({'cwd': '/a', 'worktree': 'b'}, {'stack': 'A', 'group': 'g0123abcd'}, {'group': 'Login'},
                     {'group': 3}, {'stack': 4}):
            with self.assertRaises(ValueError):
                delegate.check_place(body)
        for body in ({}, {'group': ''}, {'group': 'g0123abcd'}, {'stack': 'Login'}, {'cwd': '/a'}, {'worktree': 'b'}):
            delegate.check_place(body)

    def test_agent_tab_fields_stay_valid_in_validate(self):
        # An agent tab sends --stack as a name in "group", and may send cwd with a worktree.
        entries = [{'id': '%1', 'agent': 'claude', 'thread': None}]
        delegate.validate({'session': '%1', 'agent': 'claude', 'message': 'x', 'group': 'Login', 'cwd': '/a', 'worktree': 'b'}, entries)


class FirstTaskTests(unittest.TestCase):
    MODELS = {'claude': [{'id': 'opus', 'label': 'Opus'}], 'codex': [{'id': 'gpt-x', 'label': 'GPT X'}]}

    def test_first_task_accepts_clean_tasks_and_listed_models(self):
        self.assertEqual(delegate.first_task({'agent': 'claude', 'message': 'Fix\tit\nnow'}, self.MODELS),
                         {'agent': 'claude', 'message': 'Fix\tit\nnow'})
        self.assertEqual(delegate.first_task({'agent': 'codex', 'message': 'x', 'model': 'gpt-x'}, self.MODELS),
                         {'agent': 'codex', 'message': 'x', 'model': 'gpt-x'})

    def test_first_task_rejects_bad_values(self):
        for value in (None, [], {}, {'agent': 'gemini', 'message': 'x'}, {'agent': 'claude', 'message': ' '},
                      {'agent': 'claude', 'message': 'x' * 20001}, {'agent': 'claude', 'message': 'a\x1b[2J'},
                      {'agent': 'claude', 'message': 3}, {'agent': 'codex', 'message': 'x', 'model': 'opus'},
                      {'agent': 'claude', 'message': 'x', 'model': 1}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                delegate.first_task(value, self.MODELS)

    def test_antigravity_first_task_checks_installation_model_and_credential(self):
        task = {'agent': 'antigravity', 'message': 'Fix\tit\nnow'}
        models = dict(self.MODELS, antigravity=[])
        provider = delegate.antigravity_provider
        with patch.object(provider, 'launch', return_value=None) as launch:
            with self.assertRaisesRegex(ValueError, '^Antigravity is not installed on this server\\.$'):
                delegate.first_task(task, self.MODELS)
            with self.assertRaisesRegex(ValueError, r"^opus is not in this account's list \(no models listed yet\)\.$"):
                delegate.first_task(dict(task, model='opus'), models)
            launch.assert_not_called()
            self.assertEqual(delegate.first_task(task, models), task)
            launch.assert_called_once_with(None)
            listed = dict(models, antigravity=[{'id': 'gemini-test'}])
            task_with_model = dict(task, model='gemini-test')
            self.assertEqual(delegate.first_task(task_with_model, listed), task_with_model)
            launch.side_effect = RuntimeError(provider.MISSING_KEY)
            with self.assertRaises(ValueError) as raised:
                delegate.first_task(task, models)
            self.assertEqual(str(raised.exception), provider.MISSING_KEY)

    def test_antigravity_launch_in_checks_credential_again_and_types_gemini_command(self):
        import agy_hooks
        run = Mock()
        provider = delegate.antigravity_provider
        prompt = Path('/prompt folder/task.md')
        script = Path(delegate.__file__).with_name('agy_gemini.sh')
        key = Path('/key folder/key')
        message = '-Fix the bug\nCheck the result'
        nonce = 'a' * 32
        hooks_dir = paths.agy_hooks() / f'pane-40-{nonce}'
        with patch.object(provider, 'launch', side_effect=[None, provider.GEMINI_KEY]) as launch, \
                patch.object(provider, 'KEY_FILE', key), \
                patch.object(provider, 'sandbox_status', return_value={'available': True, 'mode': 'auto', 'reason': None}), \
                patch.object(delegate, 'write_prompt', return_value=prompt) as write, \
                patch.object(agy_hooks.secrets, 'token_hex', return_value=nonce):
            task = delegate.first_task({'agent': 'antigravity', 'message': message}, {'antigravity': []})
            self.assertEqual(delegate.launch_in('%40', task, run=run), '-Fix the bug')
        self.assertEqual([call.args for call in launch.call_args_list], [(None,), (None,)])
        write.assert_called_once_with(message)
        command = (f'HOME={shlex.quote(str(paths.HOME))} '
                   f'{gemini_ledger()}sh {shlex.quote(str(script))} {shlex.quote(str(key))} '
                   f'--tether-settings \'{{"modelProvider":"gemini","showFeedbackSurvey":false}}\' '
                   f'--mode auto --dangerously-skip-permissions --sandbox --add-dir {shlex.quote(str(hooks_dir))} '
                   f'-i "$(cat {shlex.quote(str(prompt))})"')
        self.assertEqual(run.call_args_list[-2].args[0][1:], ['send-keys', '-t', '%40', '-l', command])
        agy_hooks.remove_pane('%40')

    def test_antigravity_first_task_passes_effort_alone(self):
        import agy_hooks
        request = {'agent': 'antigravity', 'message': 'Task', 'effort': 'medium'}
        run = Mock()
        nonce = 'b' * 32
        hooks_dir = paths.agy_hooks() / f'pane-40-{nonce}'
        with patch.object(antigravity_provider, 'launch', return_value=None), \
                patch.object(antigravity_provider, 'sandbox_status', return_value={'available': False, 'mode': 'default', 'reason': 'blocked'}), \
                patch.object(delegate, 'write_prompt', return_value='/prompt.md'), \
                patch.object(agy_hooks.secrets, 'token_hex', return_value=nonce):
            task = delegate.first_task(request, {'antigravity': []})
            self.assertEqual(task, request)
            delegate.launch_in('%40', task, run=run)
        self.assertEqual(run.call_args_list[-2].args[0][1:],
                         ['send-keys', '-t', '%40', '-l',
                          f'HOME={shlex.quote(str(paths.HOME))} agy --settings \'{{"agentMode":"","showFeedbackSurvey":false}}\' --add-dir {shlex.quote(str(hooks_dir))} --effort medium -i "$(cat /prompt.md)"'])
        agy_hooks.remove_pane('%40')

    def test_launch_in_names_tab_writes_prompt_and_types_command(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        run = Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
        with patch.object(paths, 'CACHE', Path(temporary.name)), own_time(delegate, time=Mock(return_value=5)):
            name = delegate.launch_in('%40', {'agent': 'claude', 'message': ' Fix the bug '}, run=run)
        self.assertEqual(name, 'Fix the bug')
        calls = [call.args[0][1:] for call in run.call_args_list]
        self.assertEqual(calls[0], ['set-option', '-p', '-t', '%40', '@chat_name', name, ';',
                                    'set-option', '-p', '-t', '%40', '@chat_name_at', '5000'])
        path, = (Path(temporary.name) / 'delegate').glob('*.md')
        self.assertEqual(path.read_text(), 'Fix the bug')
        self.assertEqual(calls[1], ['send-keys', '-t', '%40', '-l', f'claude "$(cat {shlex.quote(str(path))})"'])
        self.assertEqual(calls[2], ['send-keys', '-t', '%40', 'Enter'])


class TaskModelsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(paths, HOME=self.root, CACHE=self.root / 'cache',
                                         CONFIG=self.root / 'config'))
        self.enterContext(patch.multiple(antigravity_provider, FILE=paths.CACHE / 'antigravity_provider.json',
                                         KEY_FILE=paths.CONFIG / 'gemini-api-key'))
        self.enterContext(patch.object(model_catalog.shutil, 'which', return_value=None))
        self.status = self.enterContext(patch.object(delegate.antigravity_provider, 'status',
                                                    return_value={'agy_installed': False}))

    def sign_in_antigravity(self):
        binary = self.root / '.local/bin/agy'
        binary.parent.mkdir(parents=True)
        binary.touch(mode=0o700)
        token = self.root / '.gemini/antigravity-cli/antigravity-oauth-token'
        token.parent.mkdir(parents=True)
        token.write_text(json.dumps({'id_token_email': 'delegate@example.test'}))
        self.status.return_value = {'agy_installed': True}

    def test_task_models_lists_antigravity_default_only_when_installed(self):
        with patch.object(delegate.codex_provider, 'chosen', return_value='foundry'):
            without = delegate.task_models()
            self.assertNotIn('antigravity', without)
            self.status.return_value = {'agy_installed': True}
            self.assertEqual(delegate.task_models(), dict(without, antigravity=[]))

    def test_cached_antigravity_models_are_listed_and_drive_launch_validation(self):
        self.sign_in_antigravity()
        model = 'gemini-4-hydrogen-low'
        rows = [{'id': model, 'label': 'Gemini 4 Hydrogen (Low)'}]
        paths.CACHE.mkdir()
        (paths.CACHE / 'antigravity_models.json').write_text(json.dumps({
            antigravity_models.identity(): {'models': rows, 'at': time.time()},
        }))
        request = body(agent='antigravity', model=model)
        source = entry()
        run = Mock()
        import agy_hooks
        nonce = 'c' * 32
        hooks_dir = paths.agy_hooks() / f'pane-13-{nonce}'
        with patch.object(antigravity_models, '_run') as refresh, \
                patch.object(delegate, 'new_window_after', return_value='%13'), \
                patch.object(delegate, 'write_prompt', return_value='/prompt.md'), \
                patch.object(agy_hooks.secrets, 'token_hex', return_value=nonce):
            listing = delegate.task_models()
            self.assertEqual(listing['antigravity'], rows)
            self.assertNotIn('antigravity_loading', listing)
            self.assertIs(delegate.validate(request, [source]), source)
            delegate.start(source, request, str(self.root), run=run)
            with self.assertRaisesRegex(ValueError, r"gemini-4-bogus is not in this account's list \(Gemini 4 Hydrogen \(Low\)\)\."):
                delegate.validate(dict(request, model='gemini-4-bogus'), [source])
            refresh.assert_not_called()
        self.assertEqual(run.call_args_list[-2].args[0][1:],
                         ['send-keys', '-t', '%13', '-l',
                          f'HOME={shlex.quote(str(paths.HOME))} agy --settings \'{{"agentMode":"","showFeedbackSurvey":false}}\' --add-dir {shlex.quote(str(hooks_dir))} --model {model} -i "$(cat /prompt.md)"'])
        agy_hooks.remove_pane('%13')
        # The sign-in changes after validate: the Gemini key has no list, so neither launch path may send the model.
        provider = delegate.antigravity_provider
        provider._write(provider.KEY_FILE, b'fake-gemini-key-aaaaaaaaaaaa')
        provider.choose('gemini')
        calls = len(run.call_args_list)
        with patch.object(antigravity_models, '_run', return_value=subprocess.CompletedProcess([], 1, b'')), \
                patch.object(delegate, 'new_window_after', return_value='%14') as window, \
                patch.object(delegate, 'write_prompt', return_value='/prompt.md'):
            with self.assertRaisesRegex(ValueError, 'sign-in changed'):
                delegate.start(source, request, str(self.root), run=run)
            window.assert_not_called()
            with self.assertRaisesRegex(ValueError, 'sign-in changed'):
                delegate.launch_in('%15', {'agent': 'antigravity', 'message': 'Fix it', 'model': model}, run=run)
            worker = antigravity_models._worker
            if worker is not None:
                worker.join(timeout=5)
        self.assertEqual(len(run.call_args_list), calls)

    def test_task_models_returns_loading_while_runner_is_in_background(self):
        self.sign_in_antigravity()
        started, release = threading.Event(), threading.Event()
        callers = []

        def refresh(argv, **kwargs):
            callers.append(threading.current_thread())
            started.set()
            if not release.wait(timeout=5):
                raise subprocess.TimeoutExpired(argv, 5)
            return subprocess.CompletedProcess(argv, 0, b'gemini-test\tGemini Test\n')

        with patch.object(antigravity_models, '_run', side_effect=refresh):
            try:
                listing = delegate.task_models()
                self.assertEqual(listing['antigravity'], [])
                self.assertIs(listing.get('antigravity_loading'), True)
                self.assertTrue(started.wait(timeout=5))
                self.assertIsNot(callers[0], threading.current_thread())
            finally:
                release.set()
                worker = antigravity_models._worker
                if worker is not None:
                    worker.join(timeout=5)
                    self.assertFalse(worker.is_alive())
            listing = delegate.task_models()
            self.assertEqual(listing['antigravity'], [{'id': 'gemini-test', 'label': 'Gemini Test'}])
            self.assertNotIn('antigravity_loading', listing)

    def test_task_models_sees_a_list_published_before_loading_is_read(self):
        self.status.return_value = {'agy_installed': True}
        rows = [{'id': 'gemini-test', 'label': 'Gemini Test'}]
        with patch.object(antigravity_models, 'state', return_value=(rows, False)) as state:
            listing = delegate.task_models()
        state.assert_called_once_with()
        self.assertEqual(listing['antigravity'], rows)
        self.assertNotIn('antigravity_loading', listing)
        with patch.object(antigravity_models, 'state', return_value=([], True)):
            listing = delegate.task_models()
        self.assertEqual((listing['antigravity'], listing['antigravity_loading']), ([], True))

    def test_cache_filters_hidden_models_sorts_priority_and_falls_back_to_slug(self):
        with tempfile.TemporaryDirectory() as home, \
                patch.object(delegate.codex_provider, 'chosen', return_value='plan'):
            cache = Path(home) / '.codex' / 'models_cache.json'
            cache.parent.mkdir()
            cache.write_text(json.dumps({'models': [
                {'slug': 'later', 'display_name': 'Later', 'visibility': 'list', 'priority': 5},
                {'slug': 'hidden', 'visibility': 'hide', 'priority': 0},
                {'slug': 'first', 'visibility': 'list', 'priority': 1},
            ]}))
            expected = {'claude': [{'id': model, 'label': label} for model, label in delegate.CLAUDE_MODELS],
                        'codex': [{'id': 'first', 'label': 'first'}, {'id': 'later', 'label': 'Later'}]}
            self.assertEqual(delegate.task_models(home), expected)
            with patch.object(delegate.codex_provider, 'chosen', return_value='foundry'):
                self.assertEqual(delegate.task_models(home), dict(expected, codex=[]))

    def test_catalog_rows_replace_version_rows_and_validate_with_legacy_choices(self):
        row = {'slug': 'claude-fable-6-1', 'name': 'Fable 6.1', 'efforts': list(delegate.EFFORTS)}
        with patch.object(model_catalog, 'claude', return_value={'models': [row]}), \
                patch.object(delegate.codex_provider, 'chosen', return_value='foundry'):
            models = delegate.task_models()
            self.assertEqual(models['claude'], [{'id': slug, 'label': name}
                                                for slug, name in delegate.CLAUDE_MODELS[:4]] +
                                               [{'id': row['slug'], 'label': row['name']}])
            for model in (row['slug'], *(slug for slug, _ in delegate.CLAUDE_MODELS)):
                delegate.validate(body(model=model), [entry()])

    def test_missing_or_invalid_cache_returns_no_codex_models(self):
        with tempfile.TemporaryDirectory() as home, \
                patch.object(delegate.codex_provider, 'chosen', return_value='plan'):
            self.assertEqual(delegate.task_models(home)['codex'], [])
            cache = Path(home) / '.codex' / 'models_cache.json'
            cache.parent.mkdir()
            for content in ('invalid JSON', '{}', '{"models": null}', '{"models": [null]}',
                            '{"models": [{"visibility": "list"}]}'):
                with self.subTest(content=content):
                    cache.write_text(content)
                    self.assertEqual(delegate.task_models(home)['codex'], [])


class LaunchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='delegate test ')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.enterContext(patch.object(paths, 'CACHE', self.root))
        self.enterContext(patch.object(delegate.review_links, 'FILE', self.root / 'review-links.json'))

    def test_names_use_first_line_and_cut_at_a_word_boundary(self):
        for message, expected in (
                ('  Fix\t the   bug\nIgnore this', 'Fix the bug'),
                ('a' * 32, 'a' * 32), ('a' * 33, 'a' * 32 + '…'),
                ('One two three four five six seven eight', 'One two three four five six…'),
                ('a' * 30 + ' longer word', 'a' * 30 + '…')):
            with self.subTest(message=message):
                self.assertEqual(delegate.task_name(message), expected)

    def test_reviewer_prompt_has_exact_instructions_with_optional_recent_turns(self):
        for agent in ('claude', 'codex'):
            for recent in ('', 'User: test this'):
                source = entry(agent=agent, pane_name='Fix this', label='Fallback')
                expected = (f'You are the reviewer of the {agent.title()} tab “Fix this” (%12) in this project.'
                            '\n\nWhat to check:\nCheck this')
                if recent:
                    expected += '\n\nIts recent turns, cut short:\n\n' + recent
                expected += ('\n\nIts full transcript (JSONL) is at /project/chat.jsonl. Read it when you review.'
                             '\n\nDo not change its work and do not send to that tab yourself. Reply only "Ready." now and stop. '
                             'Tether sends you a review request after that tab finishes a turn, and it sends your reply back to that tab.')
                with self.subTest(agent=agent, recent=recent):
                    self.assertEqual(delegate.reviewer_prompt(source, ' Check this ', recent), expected)
        self.assertIn('tab “Fallback”', delegate.reviewer_prompt(entry(label='Fallback'), '', ''))
        self.assertIn('What to check:\nCheck the work in that tab.', delegate.reviewer_prompt(entry(), '', ''))
        self.assertIn('tab “that tab”', delegate.reviewer_prompt(entry(), '', ''))

    def test_new_reviewer_reverses_link_and_always_reads_context(self):
        source = entry(pane_name='Source title')
        recent = Mock(return_value=[{'role': 'user', 'text': 'Recent task'}])
        with patch.object(delegate, 'new_window_after', return_value='%13'), \
                patch.object(delegate.review_links, 'add') as add:
            run = Mock()
            result = delegate.start(source, body(review='new', message='', context=False), '/project',
                                    run=run, recent=recent)
        self.assertEqual(result, ('%13', 'Review: Source title'))
        options = run.call_args_list[0].args[0]
        self.assertEqual(options[options.index('@tether_role') + 1], 'reviewer')
        self.assertNotIn('@chat_icon', options)
        recent.assert_called_once_with()
        prompt, = (self.root / 'delegate').glob('*.md')
        self.assertEqual(prompt.read_text(), delegate.reviewer_prompt(source, '', 'User: Recent task'))
        add.assert_called_once_with(worker='%12', reviewer='%13', reviewer_thread=None,
                                    name='Source title', agent='claude', seen_working=True, worker_thread=THREAD)

    def test_new_reviewer_checks_cap_again_at_launch(self):
        source = entry()
        request = body(review='new')
        delegate.validate(request, [source])
        with patch.dict(delegate.review_links._feedback_in_flight, {('%12', THREAD): object()}), \
                patch.object(delegate, 'new_window_after', return_value='%13') as window:
            with self.assertRaisesRegex(ValueError, 'Review feedback is being delivered'):
                delegate.start(source, request, '/project', run=Mock())
        window.assert_not_called()

    def test_reviewer_link_refusal_after_pane_creation_closes_the_pane(self):
        for review, error in (('new', ValueError('Review link refused.')),
                              ('source', RuntimeError('Review store failed.'))):
            with self.subTest(review=review), patch.object(delegate, 'new_window_after', return_value='%13'), \
                    patch.object(delegate.review_links, 'add', side_effect=error), \
                    patch.object(helper_close, 'close_pane') as close:
                run = Mock()
                with self.assertRaises(type(error)) as refused:
                    delegate.start(entry(), body(review=review), '/project', run=run)
                self.assertIs(refused.exception, error)
                close.assert_called_once_with('%13', run)
                self.assertEqual(run.call_args.args[0][1:], ['send-keys', '-t', '%13', 'Enter'])

    def test_failed_review_launch_at_capacity_keeps_all_existing_links(self):
        links = delegate.review_links
        for worker, reviewer in (('%20', '%21'), ('%22', '%23')):
            links.add(worker=worker, reviewer=reviewer, reviewer_thread=THREAD, name='Other work', agent='claude')
        before = links.FILE.read_bytes()

        for review, failed_key in (('new', '-l'), ('source', 'Enter')):
            with self.subTest(review=review), patch.object(links, 'MAX_LINKS', 2), \
                    patch.object(delegate, 'new_window_after', return_value='%13'), \
                    patch.object(helper_close, 'close_pane', side_effect=lambda pane, run: links.close(pane)):
                links.FILE.write_bytes(before)

                def run(argv, **kwargs):
                    if argv[1] == 'send-keys' and failed_key in argv:
                        raise subprocess.CalledProcessError(1, argv)

                with self.assertRaises(subprocess.CalledProcessError):
                    delegate.start(entry(), body(review=review), '/project', run=run)
                self.assertEqual(links.FILE.read_bytes(), before)

    def test_source_reviewer_link_starts_at_the_new_tab_commit(self):
        """B1267: the new tab's first done turn asks only for a commit newer than its start."""
        repo = self.root / 'repo'
        repo.mkdir()
        for argv in (['init', '-q'], ['-c', 'user.name=T', '-c', 'user.email=t@example.invalid',
                                     'commit', '-q', '--allow-empty', '-m', 'Start']):
            subprocess.run(['git', '-C', str(repo), *argv], check=True, capture_output=True)
        head = subprocess.run(['git', '-C', str(repo), 'rev-parse', 'HEAD'], check=True, capture_output=True,
                              text=True).stdout.strip()
        for cwd, expected in ((str(repo), head), (str(self.root), None)):
            with self.subTest(cwd=cwd), patch.object(delegate, 'new_window_after', return_value='%13'), \
                    patch.object(delegate.review_links, 'add') as add:
                delegate.start(entry(), body(review='source'), '/project', run=Mock(), cwd=cwd)
            self.assertEqual(add.call_args.kwargs['done_base'], expected)

    def test_source_reviewer_with_pending_thread_stays_unpinned(self):
        for thread in (None, 'pending-123-1'):
            with patch.object(delegate, 'new_window_after', return_value='%13'), \
                    patch.object(delegate.review_links, 'add') as add:
                delegate.start(entry(thread=thread), body(review='source'), '/project', run=Mock())
            add.assert_called_once_with(worker='%13', reviewer='%12', reviewer_thread=None,
                                        name='Fix the bug', agent='claude', source=True, done_base=None)

    def folder(self, name, *, git=None, claude_md=None):
        """git: 'dir' (a repository), 'file' (a linked worktree or submodule) or None. claude_md: its text."""
        top = self.root / name
        top.mkdir(parents=True)
        if git == 'file':
            (self.root / 'common' / name).mkdir(parents=True)
            (top / '.git').write_text(f'gitdir: {self.root / "common" / name}\n')
        elif git == 'dir':
            (top / '.git').mkdir()
            (top / '.git' / 'HEAD').write_text('ref: refs/heads/main\n')
        if claude_md is not None:
            (top / 'CLAUDE.md').write_text(claude_md)
            (top / 'AGENTS.md').write_text('# Guide\n')
        return top

    def launch(self, request, folder, **options):
        """Start with mocks. Returns the new pane's folder and the prompt text."""
        prompts = []
        with patch.object(delegate, 'new_window_after', return_value='%13') as window, \
                patch.object(delegate, 'write_prompt', side_effect=lambda text: prompts.append(text) or '/p.md'), \
                patch.object(delegate.review_links, 'add'), \
                patch.object(delegate, '_launch_credential', return_value=None):
            delegate.start(entry(), request, folder, run=Mock(), **options)
        return window.call_args.kwargs['cwd'], prompts[0]

    def test_claude_below_an_importing_claude_md_starts_beside_it_and_names_the_work_folder(self):
        # B1272: Claude Code asks "allow external imports" in each new folder below a CLAUDE.md that imports
        # @AGENTS.md: the import is outside that folder. A tab that automation starts waits on that dialog.
        # The workspace holds repositories but is not a repository itself.
        workspace = self.folder('workspace', claude_md='@AGENTS.md\n\n# Claude Code\n')
        review_folder = workspace / '.release-work' / '2026-11-29' / 'pr-review'
        core = self.folder('workspace/core', git='dir', claude_md='See @AGENTS.md.\n')
        tether = self.folder('tether', git='file', claude_md='@AGENTS.md\n')
        for top, work in ((workspace, review_folder), (core, core / 'src' / 'lib'), (tether, tether / 'server')):
            work.mkdir(parents=True)
            for how, request, folder, options in (
                    ('beside', body(), str(work), {}),
                    ('--cwd', body(), '/project', {'cwd': str(work)}),
                    ('reviewer', body(review='new', message='Check it'), str(work), {})):
                with self.subTest(work=str(work.relative_to(self.root)), how=how):
                    started, prompt = self.launch(request, folder, **options)
                    self.assertEqual(started, str(top))
                    self.assertIn(f'Work folder: {work}.', prompt)
                    self.assertIn('Relative paths in this task start from the work folder.', prompt)

    def test_claude_start_folder_is_unchanged_where_no_import_asks(self):
        workspace = self.folder('workspace', claude_md='@AGENTS.md\n')
        # A repository below the workspace: the tab stays in its own repository and keeps its .claude settings.
        backend = self.folder('workspace/backend', git='dir', claude_md='# Backend\n')
        (backend / 'api').mkdir()
        wide = self.folder('wide', git='dir', claude_md='@AGENTS.md\n')  # imports, but above the repository
        nested = self.folder('wide/inner', git='dir')
        (nested / 'deep').mkdir()
        quiet = self.folder('quiet', git='dir',
                            claude_md='Mail a@b.example.\n`@inline`\n```\n@fenced.md\n```\n')
        (quiet / 'sub').mkdir()
        plain = self.folder('plain/deep/x/y')
        # Not repositories: an empty .git folder (one sits in /tmp here) and a .git file with a missing gitdir.
        (self.root / 'plain' / '.git').mkdir()
        (self.root / 'plain' / 'deep' / 'x' / '.git').write_text('gitdir: /does/not/exist\n')
        home = self.folder('home', claude_md='@AGENTS.md\n')  # a CLAUDE.md in the home folder: never start there
        notes = self.folder('home/notes')
        for name, request, folder, options, expected in (
                ('workspace top', body(), str(workspace), {}, workspace),
                ('repository below it', body(), str(backend / 'api'), {}, backend / 'api'),
                ('repository top', body(), str(backend), {}, backend),
                ('import above the repository', body(), str(nested / 'deep'), {}, nested / 'deep'),
                ('no import', body(), str(quiet / 'sub'), {}, quiet / 'sub'),
                ('no CLAUDE.md', body(), str(plain), {}, plain),
                ('missing folder', body(), '/project', {}, '/project'),
                ('home', body(), str(notes), {}, notes),
                ('worktree', body(), '/project', {'cwd': str(workspace / 'tools'), 'worktree': 'feature/x'},
                 workspace / 'tools'),
                ('codex', body(agent='codex'), str(workspace / 'tools'), {}, workspace / 'tools'),
                ('antigravity', body(agent='antigravity'), str(workspace / 'tools'), {}, workspace / 'tools')):
            (workspace / 'tools').mkdir(exist_ok=True)
            with self.subTest(name), patch.object(paths, 'HOME', home):
                started, prompt = self.launch(request, folder, **options)
                self.assertEqual(started, str(expected))
                self.assertNotIn('Work folder:', prompt)

    def test_name_and_cwd_overrides_and_reviewer_default_names(self):
        for request, source, expected in (
                (body(name='  Custom name  ', cwd='/ignored'), entry(), 'Custom name'),
                (body(review='new'), entry(label='Fallback'), 'Review: Fallback'),
                (body(review='new'), entry(), 'Review: that tab'),
                (body(review='new'), entry(pane_name='x' * 80), 'Review: ' + 'x' * 52),
                (body(review='new', name='Explicit'), entry(), 'Explicit')):
            with self.subTest(request=request), patch.object(delegate, 'new_window_after', return_value='%13') as window, \
                    patch.object(delegate.review_links, 'add'):
                self.assertEqual(delegate.start(source, request, '/project', run=Mock(), cwd=str(self.root)),
                                 ('%13', expected))
                self.assertEqual(window.call_args.kwargs['cwd'], str(self.root))
        for cwd in ('relative', '/does/not/exist', 123, str(self.root / 'file')):
            with self.subTest(cwd=cwd), patch.object(delegate, 'new_window_after') as window:
                with self.assertRaisesRegex(ValueError, 'absolute path'):
                    delegate.start(entry(), body(), '/project', run=Mock(), cwd=cwd)
                window.assert_not_called()

    def test_helper_role_names_tab_after_source_and_sets_kept_icon(self):
        for role, source, expected in (
                ('advisor', entry(pane_name='Fix login'), 'Advisor: Fix login'),
                ('second-advisor', entry(label='Fallback'), 'Advisor 2: Fallback'),
                ('advisor', entry(pane_name='x' * 80), 'Advisor: ' + 'x' * 31)):
            run = Mock()
            with self.subTest(role=role), patch.object(delegate, 'new_window_after', return_value='%13'):
                self.assertEqual(delegate.start(source, body(role=role), '/project', run=run), ('%13', expected))
                options = run.call_args_list[0].args[0]
                self.assertEqual(options[options.index('@chat_name') + 1], expected)
                self.assertEqual(options[options.index('@chat_icon') + 1], 'lightbulb')
                self.assertEqual(options[options.index('@chat_icon_by') + 1], 'tether')
                self.assertEqual(options[options.index('@tether_role') + 1], role)
        self.assertNotIn('@chat_name_auto', options)
        run = Mock()
        with patch.object(delegate, 'new_window_after', return_value='%13'):
            delegate.start(entry(), body(), '/project', run=run)
        self.assertNotIn('@chat_icon', run.call_args_list[0].args[0])
        self.assertIn('@chat_name_auto', run.call_args_list[0].args[0])
        run = Mock()
        with patch.object(delegate, 'new_window_after', return_value='%13'):
            delegate.start(entry(), body(name='Chosen'), '/project', run=run)
        self.assertNotIn('@chat_name_auto', run.call_args_list[0].args[0])

    def test_helper_role_is_validated(self):
        source = entry(writable=True)
        for request, error in ((body(role='boss'), 'tab role'), (body(role='advisor', name='X'), 'helper role'),
                               (body(role='advisor', review='source'), 'helper role'),
                               (body(role='advisor', review='new'), 'helper role'),
                               (body(role=[]), 'tab role'), (body(role={}), 'tab role'), (body(role=1), 'tab role')):
            with self.subTest(request=request), self.assertRaisesRegex(ValueError, error):
                delegate.validate(dict(request, session='%12'), [source])
        self.assertIs(delegate.validate(dict(body(role='advisor'), session='%12'), [source]), source)

    def test_prompt_context_is_a_short_brief_for_every_pair(self):
        recent = 'User: hi\n\nAgent: hello'
        for source_agent, target in (('claude', 'claude'), ('claude', 'codex'), ('codex', 'claude'), ('codex', 'codex')):
            name = 'Claude' if source_agent == 'claude' else 'Codex'
            expected = (f'Context: this task comes from another {name} chat in this project. Its recent turns, cut short:\n\n'
                        'User: hi\n\nAgent: hello\n\nIts full transcript (JSONL) is at /project/chat.jsonl. '
                        'Read it only if the task needs more.\n\nTask:\nFix it')
            with self.subTest(source=source_agent, target=target):
                self.assertEqual(delegate.prompt_text(entry(agent=source_agent), 'Fix it', target, context=True, recent=recent), expected)
        self.assertEqual(delegate.prompt_text(entry(), 'Fix it', 'claude'), 'Fix it')
        self.assertEqual(delegate.prompt_text(entry(), ' Fix it ', 'codex', review=True),
                         'Fix it\n\nWhen you finish, stop and wait: a reviewer in another tab reads your work and may send follow-ups.')

    def test_brief_keeps_recent_text_turns_and_stays_small(self):
        messages = [{'role': 'user', 'text': f'question {n}'} for n in range(20)]
        messages += [{'role': 'tool', 'text': 'x' * 9000}, {'role': 'assistant', 'text': 'y' * 5000}, {'role': 'assistant', 'text': '  '}]
        text = delegate.brief(messages)
        lines = text.split('\n\n')
        self.assertEqual(len(lines), delegate.BRIEF_TURNS)
        self.assertEqual(lines[-1], 'Agent: ' + 'y' * delegate.BRIEF_EACH + '…')
        self.assertEqual(lines[0], 'User: question 15')
        self.assertNotIn('x' * 100, text)
        self.assertLessEqual(len(text), delegate.BRIEF_TOTAL + delegate.BRIEF_TURNS * 2)
        self.assertEqual(delegate.brief([{'role': 'user', 'text': 'z' * 600 + ' tail'}] * 10).count('User:'), 4)
        self.assertEqual(delegate.brief(None), '')

    def test_commands_quote_path_and_never_fork(self):
        path = self.root / "prompt's $(danger).md"
        suffix = f' "$(cat {shlex.quote(str(path))})"'
        name = "Fix 'quotes' $(danger)"
        self.assertEqual(delegate.launch_command(entry(), 'claude', path, name), 'claude' + suffix)
        self.assertEqual(delegate.launch_command(entry(), 'claude', path, name, context=True), 'claude' + suffix)
        self.assertEqual(delegate.launch_command(entry(), 'codex', path, name), 'codex' + suffix)
        self.assertEqual(delegate.launch_command(entry(), 'codex', path, name, profile='foundry'), 'codex -p foundry' + suffix)
        model = "model's $(danger); name"
        for agent, prefix in (('claude', 'claude --model '), ('codex', 'codex -m ')):
            with self.subTest(agent=agent):
                self.assertEqual(delegate.launch_command(entry(), agent, path, name, model=model),
                                 prefix + shlex.quote(model) + suffix)
                self.assertEqual(delegate.launch_command(entry(), agent, path, name, model=None), agent + suffix)
        self.assertEqual(delegate.launch_command(entry(), 'codex', path, name, profile='foundry', model=model),
                         'codex -p foundry -m ' + shlex.quote(model) + suffix)
        for profile in ('bad;command', '', 1):
            with self.subTest(profile=profile), self.assertRaises(ValueError):
                delegate.launch_command(entry(), 'codex', path, name, profile=profile)

    def pictures(self, *names, folder='uploads'):
        root = self.root / folder
        root.mkdir(exist_ok=True)
        self.enterContext(patch.object(delegate.terminal_input.uploads, 'ROOT', root))
        for name in names:
            (root / name).write_bytes(b'x')
        return [str(root / name) for name in names]

    def typed_pictures(self, command):
        """The pictures that Codex gets from a typed command, read by a real shell."""
        words = subprocess.run(['sh', '-c', 'codex() { printf "%s\\0" "$@"; }; ' + command], check=True,
                               capture_output=True, text=True).stdout.split('\0')[:-1]
        found = [word.removeprefix('--image=') for word in words if word.startswith('--image')]
        self.assertLessEqual(len(found), 1)
        return found[0].split(',') if found else [], words[-1]

    def test_a_codex_task_attaches_its_uploaded_pictures(self):
        # B1695: Codex keeps a path in its first prompt as text, so --image must attach the picture.
        first, second = self.pictures('0a1b2c3d-one.png', '4e5f6a7b-two.JPG', folder='up loads')
        message = f'Compare {first} with\n{second} and {first}'
        run = self.placement_run('')
        delegate.start(entry(), body(agent='codex', message=message), '/project', run=run)
        typed = next(call.args[0][-1] for call in run.call_args_list if '-l' in call.args[0])
        self.assertEqual(self.typed_pictures(typed), ([first, second], message))
        run = Mock()
        delegate.launch_in('%40', {'agent': 'codex', 'message': message}, run=run)
        typed = next(call.args[0][-1] for call in run.call_args_list if '-l' in call.args[0])
        self.assertEqual(self.typed_pictures(typed), ([first, second], message))

    def test_only_the_pictures_of_a_codex_task_are_attached(self):
        picture, other = self.pictures('0a1b2c3d-one.png', '4e5f6a7b-two.png')
        gone = picture.replace('one', 'gone')
        self.assertIsNone(delegate.write_pictures('codex', f'See {gone}, x{picture} and {picture}.bak'))
        for agent in ('claude', 'antigravity'):
            self.assertIsNone(delegate.write_pictures(agent, picture))
        self.assertEqual(delegate.write_pictures('codex', f'{gone} {picture}').read_text(), picture)
        # The turns of the source chat are context. Their pictures are not part of the task.
        run = self.placement_run('')
        delegate.start(entry(), body(agent='codex', message='Look at ' + picture, context=True), '/project', run=run,
                       recent=lambda: [{'role': 'user', 'text': 'Look at ' + other}])
        typed = next(call.args[0][-1] for call in run.call_args_list if '-l' in call.args[0])
        attached, prompt = self.typed_pictures(typed)
        self.assertEqual(attached, [picture])
        self.assertIn(other, prompt)
        [comma] = self.pictures('0a1b2c3d-one.png', folder='up,loads')
        self.assertIsNone(delegate.write_pictures('codex', comma))

    def test_agent_started_codex_hides_the_rate_limit_nudge(self):
        # B1214: nobody answers Codex's "Switch to <model>?" nudge in a tab an agent started.
        path = self.root / 'prompt.md'
        suffix = f' "$(cat {shlex.quote(str(path))})"'
        flag = ' -c notice.hide_rate_limit_model_nudge=true'
        self.assertEqual(delegate.launch_command(entry(), 'codex', path, 'Task', agent_started=True), 'codex' + flag + suffix)
        self.assertEqual(delegate.launch_command(entry(), 'codex', path, 'Task', profile='foundry', model='m', effort='high',
                                                 agent_started=True),
                         "codex -p foundry -m m -c model_reasoning_effort=high" + flag + suffix)
        for agent in ('claude', 'antigravity'):
            with self.subTest(agent=agent):
                self.assertNotIn('hide_rate_limit', delegate.launch_command(entry(), agent, path, 'Task', agent_started=True))

    def test_start_hides_the_nudge_only_in_tabs_an_agent_or_a_review_opens(self):
        def typed(**kwargs):
            run = self.placement_run('')
            with patch.object(delegate.helper_tabs, 'write_record'):
                delegate.start(entry(), body(agent='codex', **kwargs.pop('fields', {})), '/project', run=run, **kwargs)
            return ' '.join(' '.join(call.args[0]) for call in run.call_args_list if '-l' in call.args[0])
        source = entry()
        self.assertIn('hide_rate_limit_model_nudge=true', typed(owner=delegate.helper_tabs.new_record(source)))
        self.assertIn('hide_rate_limit_model_nudge=true', typed(fields={'review': 'new'}))
        self.assertNotIn('hide_rate_limit', typed(by_user=True))

    def test_commands_pass_and_quote_effort(self):
        path = self.root / 'prompt.md'
        suffix = f' "$(cat {shlex.quote(str(path))})"'
        for effort in ('high', 'ultra', "x; $(danger) 'quoted'"):
            self.assertEqual(delegate.launch_command(entry(), 'claude', path, 'Task', model='opus', effort=effort),
                             'claude --model opus --effort ' + shlex.quote(effort) + suffix)
            self.assertEqual(delegate.launch_command(entry(), 'codex', path, 'Task', profile='foundry',
                                                     model='test', effort=effort),
                             'codex -p foundry -m test -c ' + shlex.quote('model_reasoning_effort=' + effort) + suffix)

    def test_antigravity_command_quotes_prompt_path_and_options_in_both_sign_in_modes(self):
        provider = delegate.antigravity_provider
        path = Path('/prompt folder/task.md')
        key = Path("/key folder/it's private")
        script = Path(delegate.__file__).with_name('agy_gemini.sh')
        suffix = " -i \"$(cat '/prompt folder/task.md')\""
        model, effort = 'gemini model', 'max; $(ignored)'
        options = f' --model {shlex.quote(model)} --effort {shlex.quote(effort)}'
        home_prefix = f'HOME={shlex.quote(str(paths.HOME))} '
        gemini_auto_arg = '--tether-settings \'{"modelProvider":"gemini","showFeedbackSurvey":false}\''
        gemini_def_arg = '--tether-settings \'{"modelProvider":"gemini","agentMode":"","showFeedbackSurvey":false}\''
        with patch.object(provider, 'sandbox_status', return_value={'available': True, 'mode': 'auto', 'reason': None}):
            self.assertEqual(delegate.launch_command(entry(), 'antigravity', path, 'Task'), home_prefix + 'agy --mode auto --settings \'{"showFeedbackSurvey":false}\' --dangerously-skip-permissions --sandbox' + suffix)
            self.assertEqual(delegate.launch_command(entry(), 'antigravity', path, 'Task', model=model, effort=effort),
                             home_prefix + 'agy --mode auto --settings \'{"showFeedbackSurvey":false}\' --dangerously-skip-permissions --sandbox' + options + suffix)
            with patch.object(provider, 'KEY_FILE', key):
                self.assertEqual(delegate.launch_command(entry(), 'antigravity', path, 'Task', model=model,
                                                         effort=effort, credential=provider.GEMINI_KEY),
                                 f'{home_prefix}{gemini_ledger()}sh {shlex.quote(str(script))} {shlex.quote(str(key))} {gemini_auto_arg} --mode auto --dangerously-skip-permissions --sandbox' + options + suffix)
        with patch.object(provider, 'sandbox_status', return_value={'available': False, 'mode': 'default', 'reason': 'blocked'}):
            self.assertEqual(delegate.launch_command(entry(), 'antigravity', path, 'Task'),
                             home_prefix + 'agy --settings \'{"agentMode":"","showFeedbackSurvey":false}\'' + suffix)
            with patch.object(provider, 'KEY_FILE', key):
                self.assertEqual(delegate.launch_command(entry(), 'antigravity', path, 'Task', model=model,
                                                         effort=effort, credential=provider.GEMINI_KEY),
                                 f'{home_prefix}{gemini_ledger()}sh {shlex.quote(str(script))} {shlex.quote(str(key))} {gemini_def_arg}' + options + suffix)

    def test_launch_command_rejects_unknown_agents_and_unsupported_credentials(self):
        provider = delegate.antigravity_provider
        with self.assertRaisesRegex(ValueError, '^Choose a supported agent\\.$'):
            delegate.launch_command(entry(), 'gemini', '/prompt', 'Task')
        for agent, credential in (('claude', provider.GEMINI_KEY), ('codex', provider.GEMINI_KEY),
                                  ('antigravity', 'google')):
            with self.subTest(agent=agent), self.assertRaisesRegex(ValueError, 'supported Antigravity credential'):
                delegate.launch_command(entry(), agent, '/prompt', 'Task', credential=credential)

    def test_start_types_antigravity_command_and_writes_multiline_prompt(self):
        import agy_hooks
        source = entry()
        message = '-Fix the bug\nCheck the result'
        provider = delegate.antigravity_provider
        path = Path('/prompt folder/task.md')
        script = Path(delegate.__file__).with_name('agy_gemini.sh')
        key = Path('/key folder/key')
        nonce = 'd' * 32
        hooks_dir = paths.agy_hooks() / f'pane-13-{nonce}'
        add_dir = f' --add-dir {shlex.quote(str(hooks_dir))}'
        home_prefix = f'HOME={shlex.quote(str(paths.HOME))} '
        gemini_auto_arg = '--tether-settings \'{"modelProvider":"gemini","showFeedbackSurvey":false}\''
        gemini_def_arg = '--tether-settings \'{"modelProvider":"gemini","agentMode":"","showFeedbackSurvey":false}\''
        for credential, auto_base, default_base in (
                (None, home_prefix + 'agy --mode auto --settings \'{"showFeedbackSurvey":false}\' --dangerously-skip-permissions --sandbox', home_prefix + 'agy --settings \'{"agentMode":"","showFeedbackSurvey":false}\''),
                (provider.GEMINI_KEY,
                 f'{home_prefix}{gemini_ledger()}sh {shlex.quote(str(script))} {shlex.quote(str(key))} {gemini_auto_arg} --mode auto --dangerously-skip-permissions --sandbox',
                 f'{home_prefix}{gemini_ledger()}sh {shlex.quote(str(script))} {shlex.quote(str(key))} {gemini_def_arg}')):
            for available, base in ((True, auto_base), (False, default_base)):
                with self.subTest(credential=credential, available=available), \
                        patch.object(provider, 'launch', return_value=credential) as launch, \
                        patch.object(provider, 'sandbox_status', return_value={'available': available, 'mode': 'auto' if available else 'default', 'reason': None}), \
                        patch.object(provider, 'KEY_FILE', key), \
                        patch.object(delegate, 'write_prompt', return_value=path) as write, \
                        patch.object(delegate.codex_provider, 'launch_profile') as profile, \
                        patch.object(agy_hooks.secrets, 'token_hex', return_value=nonce):
                    run = self.placement_run('')
                    self.assertEqual(delegate.start(source, body(agent='antigravity', message=message, effort='max'),
                                                    '/project', run=run), ('%13', '-Fix the bug'))
                    launch.assert_called_once_with(source)
                    profile.assert_not_called()
                    write.assert_called_once_with(message)
                    command = f'{base}{add_dir} --effort max -i "$(cat {shlex.quote(str(path))})"'
                    self.assertEqual(run.call_args_list[-2].args[0][1:], ['send-keys', '-t', '%13', '-l', command])
                    self.assertEqual(run.call_args_list[-1].args[0][1:], ['send-keys', '-t', '%13', 'Enter'])
                    agy_hooks.remove_pane('%13')

    def test_start_refuses_missing_antigravity_key_before_any_tmux_call(self):
        run = Mock()
        provider = delegate.antigravity_provider
        with patch.object(provider, 'launch', side_effect=RuntimeError(provider.MISSING_KEY)), \
                self.assertRaises(ValueError) as raised:
            delegate.start(entry(), body(agent='antigravity'), '/project', run=run)
        self.assertEqual(str(raised.exception), provider.MISSING_KEY)
        run.assert_not_called()
        self.assertFalse((self.root / 'delegate').exists())

    def test_start_passes_model_and_effort_for_every_review_mode_and_agent(self):
        for agent in ('claude', 'codex'):
            for review in (False, 'source', 'new'):
                with self.subTest(agent=agent, review=review), \
                        patch.object(delegate, 'new_window_after', return_value='%13'), \
                        patch.object(delegate.codex_provider, 'launch_profile', return_value=None), \
                        patch.object(delegate.review_links, 'add'), \
                        patch.object(delegate, 'launch_command', return_value='launch') as launch:
                    delegate.start(entry(), body(agent=agent, review=review, model='selected', effort='high'),
                                   '/project', run=Mock())
                    self.assertEqual(launch.call_args.kwargs['model'], 'selected')
                    self.assertEqual(launch.call_args.kwargs['effort'], 'high')

    def test_reviewer_without_effort_starts_at_high_and_any_named_effort_passes(self):
        # B1268 (Mak, 2026-12-09): high for all reviews; xhigh or max when a review requires it; others keep the default.
        cases = [('claude', 'new', None, 'high'), ('codex', 'new', None, 'high'), ('claude', 'new', 'max', 'max'),
                 ('codex', 'new', 'xhigh', 'xhigh'), ('claude', False, None, None), ('codex', 'source', None, None),
                 ('claude', False, 'xhigh', 'xhigh')]
        for agent, review, effort, expected in cases:
            fields = dict(agent=agent, review=review, **({'effort': effort} if effort else {}))
            with self.subTest(**fields), \
                    patch.object(delegate, 'new_window_after', return_value='%13'), \
                    patch.object(delegate.codex_provider, 'launch_profile', return_value=None), \
                    patch.object(delegate.review_links, 'add'), \
                    patch.object(delegate, 'launch_command', return_value='launch') as launch:
                delegate.start(entry(), body(**fields), '/project', run=Mock())
                self.assertEqual(launch.call_args.kwargs['effort'], expected)

    def test_prompt_files_are_private_unique_and_old_files_are_pruned(self):
        directory = self.root / 'delegate'
        directory.mkdir(mode=0o755)
        old = directory / 'old.md'
        old.write_text('old')
        os.utime(old, (time.time() - 8 * 86400,) * 2)
        recent = directory / 'recent.md'
        recent.write_text('recent')
        first = delegate.write_prompt('task\nwith Unicode: ✓')
        second = delegate.write_prompt('second')
        self.assertNotEqual(first, second)
        self.assertRegex(first.name, r'^[a-f0-9]{32}\.md$')
        self.assertEqual(first.read_text(), 'task\nwith Unicode: ✓')
        self.assertEqual(first.stat().st_mode & 0o777, 0o600)
        self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())

    def test_start_creates_next_window_names_and_sends_only_to_worker(self):
        def result(argv, **kwargs):
            output = ('@3\t/source\n' if '#{window_id}\t#{pane_current_path}\t#{@group}' in argv
                      else 'latest\t120\t40\n' if argv[1] == 'display-message' else '%13\n')
            return subprocess.CompletedProcess(argv, 0, stdout=output, stderr='')
        run = Mock(side_effect=result)
        with patch.object(delegate.review_links, 'add') as add, own_time(delegate, time=Mock(return_value=123)):
            pane, name = delegate.start(entry(), body(review=True), '/project', run=run)
        self.assertEqual((pane, name), ('%13', 'Fix the bug'))
        calls = [call.args[0] for call in run.call_args_list]
        self.assertFalse(any('@group_by' in argv for argv in calls))
        self.assertEqual(calls[2][1:], ['new-window', '-a', '-t', '@3', '-c', '/project', '-P', '-F', '#{pane_id}'])
        self.assertEqual(calls[3][1:], ['set-option', '-p', '-t', '%13', '@chat_name', name, ';',
                                     'set-option', '-p', '-t', '%13', '@chat_name_at', '123000', ';',
                                     'set-option', '-p', '-t', '%13', '@chat_name_auto', name])
        path, = (self.root / 'delegate').glob('*.md')
        self.assertEqual(calls[4][1:], ['send-keys', '-t', '%13', '-l', f'claude "$(cat {shlex.quote(str(path))})"'])
        self.assertEqual(calls[5][1:], ['send-keys', '-t', '%13', 'Enter'])
        self.assertEqual(len(calls), 6)
        add.assert_called_once_with(worker='%13', reviewer='%12', reviewer_thread=THREAD, name=name, agent='claude',
                                    source=True, done_base=None)

    def test_user_placement_is_marked_before_launch(self):
        source_group = 'g0123abcd'
        for group, expected in ((None, source_group), ('g1234abcd', 'g1234abcd'), ('', '')):
            with self.subTest(group=group):
                run = self.placement_run(source_group)
                delegate.start(entry(), body(), '/project', run=run, group=group, by_user=True)
                calls = [call.args[0][1:] for call in run.call_args_list]
                marker = ['set-option', '-p', '-t', '%13', '@group_by', 'user']
                options = ['set-option', '-p', '-t', '%13', '@group', expected, ';', *marker] if expected else marker
                self.assertEqual(calls[3], options)
                first_send = next(i for i, args in enumerate(calls) if args[0] == 'send-keys')
                self.assertGreater(first_send, 3)
                self.assertFalse(any('@tether_helper' in args for args in calls))

    def test_helper_start_records_the_launched_agent(self):
        source = entry()
        owner = delegate.helper_tabs.new_record(source)
        run = self.placement_run('')
        with patch.object(delegate.helper_tabs, 'write_record') as write:
            delegate.start(source, body(agent='codex'), '/project', run=run, owner=owner)
        write.assert_called_once_with('%13', None, dict(owner, agent='codex'), run)

    def test_failed_user_placement_removes_the_new_pane_without_launching(self):
        for group in ('g0123abcd', ''):
            with self.subTest(group=group):
                run = self.placement_run('', mark_status=1)
                with self.assertRaisesRegex(RuntimeError, 'could not mark placement'):
                    delegate.start(entry(), body(), '/project', run=run, group=group, by_user=True)
                calls = [call.args[0][1:] for call in run.call_args_list]
                self.assertEqual(calls[-1], ['kill-pane', '-t', '%13'])
                self.assertFalse(any(args[0] == 'send-keys' for args in calls))

    def test_marking_timeout_preserves_the_error_if_cleanup_times_out(self):
        run = self.placement_run('')
        result = run.side_effect
        mark_error = subprocess.TimeoutExpired('set-option', 5)

        def time_out(argv, **kwargs):
            if '@group_by' in argv:
                raise mark_error
            if argv[1] == 'kill-pane':
                raise subprocess.TimeoutExpired('kill-pane', 5)
            return result(argv, **kwargs)

        run.side_effect = time_out
        with self.assertRaises(subprocess.TimeoutExpired) as caught:
            delegate.start(entry(), body(), '/project', run=run, by_user=True)
        self.assertIs(caught.exception, mark_error)
        calls = [call.args[0][1:] for call in run.call_args_list]
        self.assertEqual(calls[-1], ['kill-pane', '-t', '%13'])
        self.assertFalse(any(args[0] == 'send-keys' for args in calls))

    def placement_run(self, source_group, mark_status=0):
        def result(argv, **kwargs):
            output = (f'@3\t/source\t{source_group}\n' if '#{window_id}\t#{pane_current_path}\t#{@group}' in argv
                      else 'latest\t120\t40\n' if argv[1] == 'display-message' else '%13\n')
            status = mark_status if '@group_by' in argv else 0
            return subprocess.CompletedProcess(argv, status, stdout=output,
                                               stderr='could not mark placement' if status else '')
        return Mock(side_effect=result)

    def test_start_uses_selected_codex_profile_and_does_not_register_without_review(self):
        run = Mock()
        with patch.object(delegate, 'new_window_after', return_value='%13'), \
                patch.object(delegate.codex_provider, 'launch_profile', return_value='foundry') as profile, \
                patch.object(delegate.review_links, 'add') as add:
            delegate.start(entry(), body(agent='codex'), '/project', run=run)
        profile.assert_called_once_with()
        self.assertTrue(run.call_args_list[1].args[0][-1].startswith('codex -p foundry "$(cat '))
        add.assert_not_called()

    def test_worktree_sets_pane_option_in_name_call_and_new_window_path(self):
        def result(argv, **kwargs):
            output = ('@3\t/source\n' if '#{window_id}\t#{pane_current_path}\t#{@group}' in argv
                      else 'latest\t120\t40\n' if argv[1] == 'display-message' else '%13\n')
            return subprocess.CompletedProcess(argv, 0, stdout=output, stderr='')
        run = Mock(side_effect=result)
        with own_time(delegate, time=Mock(return_value=123)):
            delegate.start(entry(), body(), '/project', run=run, cwd=str(self.root), worktree='feature/foo')
        calls = [call.args[0] for call in run.call_args_list]
        self.assertEqual(calls[2][1:], ['new-window', '-a', '-t', '@3', '-c', str(self.root), '-P', '-F', '#{pane_id}'])
        self.assertEqual(calls[3][1:], ['set-option', '-p', '-t', '%13', '@chat_name', 'Fix the bug', ';',
                                     'set-option', '-p', '-t', '%13', '@chat_name_at', '123000', ';',
                                     'set-option', '-p', '-t', '%13', '@worktree', 'feature/foo', ';',
                                     'set-option', '-p', '-t', '%13', '@chat_name_auto', 'Fix the bug'])
        self.assertEqual(len(calls), 6)

    def test_invalid_profile_does_not_open_window_or_write_prompt(self):
        with patch.object(delegate.codex_provider, 'launch_profile', return_value='bad;command'), \
                patch.object(delegate, 'new_window_after') as window:
            with self.assertRaises(ValueError):
                delegate.start(entry(), body(agent='codex'), '/project', run=Mock())
        window.assert_not_called()
        self.assertFalse((self.root / 'delegate').exists())


class EndpointTests(unittest.TestCase):
    def test_task_models_needs_no_body_and_preserves_auth_guards(self):
        handler = object.__new__(server.Handler)
        handler.path = '/mobile/api/task-models'
        handler.command = 'POST'
        handler.headers = {'Host': 'phone.test', 'Origin': 'http://phone.test', 'X-Codex-Mobile': '1'}
        handler.deny = Mock(return_value=False)
        handler.respond = Mock()
        models = {'claude': [{'id': 'opus', 'label': 'Opus'}], 'codex': []}
        with patch.object(delegate, 'task_models', return_value=models) as load:
            handler.do_POST()
            handler.respond.assert_called_once_with(200, models)
            load.assert_called_once_with()
            load.reset_mock()
            for headers in ({'Origin': 'https://evil.test'}, {'X-Codex-Mobile': ''}):
                self.assertEqual(self.request({}, headers=headers, path=handler.path)[0], 403)
            handler.deny.return_value = True
            handler.respond.reset_mock()
            handler.do_POST()
            handler.respond.assert_not_called()
            load.assert_not_called()

    def request(self, payload, headers=None, denied=False, path='/mobile/api/delegate'):
        handler = object.__new__(server.Handler)
        handler.path = path
        handler.command = 'POST'
        encoded = json.dumps(payload).encode()
        handler.rfile = io.BytesIO(encoded)
        handler.headers = {'Host': 'phone.test', 'Origin': 'http://phone.test', 'X-Codex-Mobile': '1',
                           'Content-Length': str(len(encoded)), **(headers or {})}
        handler.deny = Mock(return_value=denied)
        handler.respond = Mock()
        handler.do_POST()
        return handler.respond.call_args.args

    def test_a_captain_job_opens_in_its_own_folder_and_stays_when_the_tab_does_not_start(self):
        entry = {'id': '%13', 'agent': 'claude', 'thread': 't', 'dir': '~', 'tmux_session': '$1'}
        with tempfile.TemporaryDirectory(dir=server.paths.HOME) as folder:
            jobs = server.captain.Captain(Path(folder) / 'state.json')
            jobs.data['jobs'] = [{'id': 1, 'project': 'a' * 12, 'state': 'you', 'title': 'Fix a', 'events': []}]
            with patch.object(server.captain, 'get_captain', return_value=jobs), patch.object(jobs, 'handoff', return_value=(folder, 'Go on.')) as handoff, \
                    patch.object(server, 'current_sessions', return_value=[entry]), patch.object(server, 'reread_tabs', return_value=[entry]), \
                    patch.object(server.delegate, 'start', side_effect=RuntimeError('tmux failed')) as start:
                body = {'session': '%13', 'thread': 't', 'agent': 'claude', 'context': False, 'review': False, 'captain_job': 1}
                self.assertGreaterEqual(self.request(body)[0], 400)
                self.assertEqual((jobs.data['jobs'][0]['state'], jobs.opening), ('you', set()))
                start.side_effect = None
                start.return_value = ('%30', 'Fix a')
                # The page's own folder and text do not count: Captain gives them.
                self.assertEqual(self.request({**body, 'cwd': '/', 'message': 'other'})[0], 201)
                self.assertEqual((start.call_args.kwargs['cwd'], start.call_args.args[1]['message']), (folder, 'Go on.'))
                self.assertEqual(jobs.data['jobs'][0]['result'], 'Goes on in a tab')
                handoff.side_effect = server.captain.CaptainError('Pause this job first.', 409)
                self.assertEqual(self.request(body), (409, {'error': 'Pause this job first.'}))

    def test_review_stop_returns_result_without_choose_or_tmux_writes(self):
        with patch.object(server, 'choose') as choose, \
                patch.object(server.subprocess, 'run') as run, \
                patch.object(server.review_links, 'remove') as remove:
            for stopped in (True, False):
                remove.return_value = stopped
                self.assertEqual(self.request({'worker': '%13'}, path='/mobile/api/review-stop'),
                                 (200, {'stopped': stopped}))
                remove.assert_called_with('%13', None)
        choose.assert_not_called()
        run.assert_not_called()

    def test_review_stop_rejects_bad_worker_with_specific_error(self):
        with patch.object(server.review_links, 'remove') as remove:
            for worker in (None, '', '13', '%13;pwd', '%13\n', 13, [], {}):
                with self.subTest(worker=worker):
                    self.assertEqual(self.request({'worker': worker}, path='/mobile/api/review-stop'),
                                     (400, {'error': 'Select a tab to stop reviewing.'}))
        remove.assert_not_called()

    def test_review_stop_accepts_a_pair_and_rejects_invalid_reviewer(self):
        with patch.object(server.review_links, 'remove', return_value=True) as remove:
            self.assertEqual(self.request({'worker': '%13', 'reviewer': '%12'}, path='/mobile/api/review-stop'),
                             (200, {'stopped': True}))
            remove.assert_called_once_with('%13', '%12')
            remove.reset_mock()
            for reviewer in (None, '', 12, '%12\n', []):
                self.assertEqual(self.request({'worker': '%13', 'reviewer': reviewer}, path='/mobile/api/review-stop'),
                                 (400, {'error': 'Select a tab to stop reviewing.'}))
            remove.assert_not_called()

    def test_review_stop_preserves_auth_guards(self):
        with patch.object(server.review_links, 'remove') as remove:
            for headers in ({'Origin': 'https://evil.test'}, {'X-Codex-Mobile': ''}):
                self.assertEqual(self.request({'worker': '%13'}, headers=headers,
                                              path='/mobile/api/review-stop')[0], 403)
            handler = object.__new__(server.Handler)
            handler.path = '/mobile/api/review-stop'
            handler.deny = Mock(return_value=True)
            handler.respond = Mock()
            handler.do_POST()
            handler.respond.assert_not_called()
        remove.assert_not_called()

    def test_sessions_adds_reviewers_and_survives_store_read_errors(self):
        rows = [{'id': '%13'}, {'id': '%12'}, {'id': '%20'}]
        handler = object.__new__(server.Handler)
        handler.path, handler.headers = '/mobile/api/sessions', {}
        handler.deny = Mock(return_value=False)
        handler.respond = Mock()

        def get():
            server.LISTING_CACHE.update(generation=None)  # a new list on each call, not the one-second shared one
            handler.do_GET()
            self.assertEqual(handler.respond.call_args.args[0], 200)
            return json.loads(handler.respond.call_args.args[1])
        with patch.object(server, 'sessions', return_value=rows), \
                patch.object(server, 'session_row', side_effect=lambda row: dict(row)), \
                patch.object(server, 'settings', return_value={'thread': THREAD}), \
                patch.object(server.groups, 'list_layouts', return_value=({}, {})), \
                patch.object(server.review_links, 'reviewed_by', return_value={'%13': ['%12', '%20'], '%12': []}) as reviewed_by, \
                patch.object(server.review_links, 'paused', return_value={'%13': ['%20']}) as paused, \
                patch.object(server.review_links, 'held', create=True, return_value={'%13': ['%12']}) as held:
            listing = get()
            reviewed_by.assert_called_once_with()
            paused.assert_called_once_with()
            held.assert_called_once_with()
            self.assertEqual(listing, {'sessions': [
                {'id': '%13', 'reviewers': ['%12', '%20'], 'reviewers_paused': ['%20'], 'reviewers_held': ['%12']},
                {'id': '%12', 'reviewers_paused': [], 'reviewers_held': []},
                {'id': '%20', 'reviewers_paused': [], 'reviewers_held': []}], 'default_thread': THREAD})
            empty = {'sessions': [dict(row, reviewers_paused=[], reviewers_held=[]) for row in rows],
                     'default_thread': THREAD}
            reviewed_by.reset_mock()
            reviewed_by.side_effect = OSError('disk')
            listing = get()
            reviewed_by.assert_called_once_with()
            self.assertEqual(listing, empty)
            reviewed_by.side_effect = None
            paused.side_effect = OSError('disk')
            self.assertEqual(get(), empty)
            paused.side_effect = None
            held.side_effect = OSError('disk')
            self.assertEqual(get(), empty)

    def test_route_bypasses_default_choose_and_holds_send_lock(self):
        source = entry()
        def start(config, request, folder, run, recent, *, by_user):
            self.assertTrue(server.SEND_LOCK.locked())
            self.assertIs(by_user, True)
            self.assertIs(config, source)
            self.assertEqual(request, body())
            self.assertEqual(folder, str(paths.HOME))
            self.assertIs(run, server.subprocess.run)
            return '%13', 'Fix the bug'
        with patch.object(server, 'sessions', return_value=[source]) as sessions, \
                patch.object(server, 'agent_folder', return_value='/missing/project'), \
                patch.object(server, 'choose') as choose, patch.object(delegate, 'start', side_effect=start):
            self.assertEqual(self.request(body()), (201, {'pane': '%13', 'name': 'Fix the bug'}))
        choose.assert_not_called()
        sessions.assert_called_once_with(allow_stale=False)

    def test_existing_project_folder_is_used(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(server, 'sessions', return_value=[entry()]), \
                patch.object(server, 'agent_folder', return_value=folder), \
                patch.object(delegate, 'start', return_value=('%13', 'Fix the bug')) as start:
            self.assertEqual(self.request(body())[0], 201)
            self.assertEqual(start.call_args.args[2], folder)

    def test_worktree_creation_is_outside_lock_and_reply_has_worktree(self):
        with tempfile.TemporaryDirectory() as folder:
            made = {'branch': 'feature/foo', 'path': folder}
            def make(request, base):
                self.assertFalse(server.SEND_LOCK.locked())
                self.assertEqual(base, folder)
                self.assertEqual(request['worktree'], 'feature/foo')
                return made
            def start(*args, **kwargs):
                self.assertTrue(server.SEND_LOCK.locked())
                self.assertEqual(kwargs['cwd'], folder)
                self.assertEqual(kwargs['worktree'], made['branch'])
                return '%13', 'task'
            with patch.object(server, 'sessions', return_value=[entry()]), \
                    patch.object(server, 'agent_folder', return_value=folder), \
                    patch.object(server.worktrees, 'from_body', side_effect=make), \
                    patch.object(delegate, 'start', side_effect=start):
                self.assertEqual(self.request(body(worktree='feature/foo')),
                                 (201, {'pane': '%13', 'name': 'task', 'worktree': made}))

    def test_worktree_thread_change_during_creation_does_not_launch(self):
        with tempfile.TemporaryDirectory() as folder:
            made = {'branch': 'feature/foo', 'path': folder}
            entries = [entry()]
            def make(request, base):
                entries[0] = dict(entries[0], thread='changed')
                return made
            with patch.object(server, 'current_sessions', side_effect=lambda: entries), \
                    patch.object(server, 'reread_tabs', side_effect=lambda listed, panes: listed), \
                    patch.object(server, 'agent_folder', return_value=folder), \
                    patch.object(server.worktrees, 'from_body', side_effect=make) as create, \
                    patch.object(delegate, 'start') as start:
                status, reply = self.request(body(worktree=made['branch']))
            start.assert_not_called()
            create.assert_called_once()
            self.assertEqual(status, 503)
            self.assertIn(folder, reply['error'])
            self.assertIn('This tab changed conversations', reply['error'])

    def test_worktree_session_ending_during_creation_does_not_launch(self):
        with tempfile.TemporaryDirectory() as folder:
            made = {'branch': 'feature/foo', 'path': folder}
            entries = [entry()]
            def make(request, base):
                entries.clear()
                return made
            with patch.object(server, 'current_sessions', side_effect=lambda: entries), \
                    patch.object(server, 'agent_folder', return_value=folder), \
                    patch.object(server.worktrees, 'from_body', side_effect=make) as create, \
                    patch.object(delegate, 'start') as start:
                status, reply = self.request(body(worktree=made['branch']))
            start.assert_not_called()
            create.assert_called_once()
            self.assertEqual(status, 503)
            self.assertIn(folder, reply['error'])
            self.assertIn('That session has ended', reply['error'])

    def test_worktree_validation_and_creation_refusals_do_not_launch(self):
        with patch.object(server, 'sessions', return_value=[entry()]), \
                patch.object(server.worktrees, 'from_body', side_effect=ValueError('Invalid branch.')) as make, \
                patch.object(server.subprocess, 'run') as run:
            self.assertEqual(self.request(body(worktree='bad', thread=None))[0], 400)
            make.assert_not_called()
            with patch.object(server, 'agent_folder', return_value=None):
                self.assertEqual(self.request(body(worktree='bad')), (400, {'error': 'Invalid branch.'}))
            self.assertEqual(make.call_args.args[1], str(paths.HOME))
        run.assert_not_called()

    def test_worktree_survives_failure_through_delegate_start(self):
        with tempfile.TemporaryDirectory() as folder:
            made = {'branch': 'feature/foo', 'path': folder}
            with patch.object(server, 'sessions', return_value=[entry()]), \
                    patch.object(server, 'agent_folder', return_value=folder), \
                    patch.object(server.worktrees, 'from_body', return_value=made), \
                    patch.object(delegate, 'new_window_after', return_value='%13'), \
                    patch.object(server.subprocess, 'run', side_effect=OSError('launch failed')) as run:
                status, reply = self.request(body(worktree='feature/foo'))
            self.assertEqual(status, 503)
            self.assertIn(folder, reply['error'])
            self.assertIn('agent did not start: launch failed', reply['error'])
            self.assertTrue(Path(folder).is_dir())
            self.assertFalse(any('remove' in call.args[0] for call in run.call_args_list))

    def test_body_cwd_must_be_a_real_folder(self):
        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as chosen, \
                patch.object(server, 'sessions', return_value=[entry()]), \
                patch.object(server, 'agent_folder', return_value=folder), \
                patch.object(delegate, 'start', return_value=('%13', 'task')) as start:
            self.assertEqual(self.request(body(cwd='/untrusted/body/path')), (400, {'error': 'Folder not found.'}))
            start.assert_not_called()
            self.assertEqual(self.request(body(cwd=chosen))[0], 201)
            self.assertEqual(start.call_args.args[2], folder)
            self.assertEqual(start.call_args.kwargs['cwd'], os.path.realpath(chosen))
            self.assertNotIn('group', start.call_args.kwargs)

    def test_stack_is_made_for_the_new_tab_and_removed_when_start_fails(self):
        stack = {'id': 'g0123abcd', 'name': 'Login'}
        with tempfile.TemporaryDirectory() as folder, patch.object(server, 'sessions', return_value=[entry()]), \
                patch.object(server, 'agent_folder', return_value=folder), \
                patch.object(server.groups, 'pane_session', return_value='$4'), \
                patch.object(server.groups, 'create', return_value=stack) as create, \
                patch.object(server.groups, 'remove') as remove, \
                patch.object(delegate, 'start', return_value=('%13', 'task')) as start:
            self.assertEqual(self.request(body(stack='Login')), (201, {'pane': '%13', 'name': 'task', 'group': stack}))
            create.assert_called_once_with('$4', 'Login', by_user=True)
            self.assertEqual(start.call_args.kwargs['group'], 'g0123abcd')
            remove.assert_not_called()
            start.side_effect = OSError('tmux failed')
            self.assertEqual(self.request(body(stack='Login'))[0], 503)
            remove.assert_called_once_with('$4', 'g0123abcd')

    def test_a_direct_start_keeps_its_stack_and_the_session_from_before_the_wait(self):
        # B1796: other work runs while the host starts, so the source tab can move or close before a failure.
        stack = {'id': 'g0123abcd', 'name': 'Login'}
        for outcome, status in ((('%13', 'task'), 201), (OSError('host failed'), 503)):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as folder, \
                    patch.object(server, 'sessions', return_value=[entry()]), \
                    patch.object(server, 'agent_folder', return_value=folder), \
                    patch.object(server.groups, 'pane_session', side_effect=['$4', server.groups.GroupError(400, 'gone')]), \
                    patch.object(server.groups, 'create', return_value=stack), \
                    patch('claude_acp.refusal', return_value=''), \
                    patch.object(server.groups, 'start_begin', return_value='mark') as begin, \
                    patch.object(server.groups, 'start_end') as end, \
                    patch.object(server.groups, 'remove') as remove, \
                    patch.object(delegate, 'start', side_effect=[outcome]) as start:
                reply = self.request(body(agent='claude', channel='acp', stack='Login'))
                self.assertEqual(reply[0], status, reply)
                begin.assert_called_once_with('$4', 'g0123abcd')
                self.assertEqual(end.call_args.args[:2], ('$4', 'mark'))
                self.assertEqual(remove.call_args_list, [] if status == 201 else [call('$4', 'g0123abcd')])
                self.assertIs(start.call_args.kwargs['reread'].func, server.reread_tabs)

    def test_existing_group_is_checked_and_passed(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(server, 'sessions', return_value=[entry()]), \
                patch.object(server, 'agent_folder', return_value=folder), \
                patch.object(server.groups, 'pane_session', return_value='$4'), \
                patch.object(server.groups, 'check_group') as check, \
                patch.object(server.groups, 'create') as create, \
                patch.object(delegate, 'start', return_value=('%13', 'task')) as start:
            self.assertEqual(self.request(body(group='g0123abcd'))[0], 201)
            check.assert_called_once_with('$4', 'g0123abcd')
            self.assertEqual(start.call_args.kwargs['group'], 'g0123abcd')
            create.assert_not_called()
            for bad in (body(group='bad'), body(group=3), body(stack=4), body(stack='x', group=''),
                        body(cwd=folder, worktree='feature/x')):
                start.reset_mock()
                self.assertEqual(self.request(bad)[0], 400)
                start.assert_not_called()

    def test_specific_validation_errors_and_auth_guards_prevent_launch(self):
        with patch.object(server, 'sessions', return_value=[entry()]), patch.object(delegate, 'start') as start:
            self.assertEqual(self.request(body(thread=None)),
                             (400, {'error': 'This tab changed conversations. Reload it and try again.'}))
            self.assertEqual(self.request(body(agent='bad'))[0], 400)
            for headers in ({'Origin': 'https://evil.test'}, {'X-Codex-Mobile': ''}):
                self.assertEqual(self.request(body(), headers=headers)[0], 403)
            handler = object.__new__(server.Handler)
            handler.path = '/mobile/api/delegate'
            handler.deny = Mock(return_value=True)
            handler.respond = Mock()
            handler.do_POST()
            handler.respond.assert_not_called()
        start.assert_not_called()

    def test_missing_antigravity_key_prevents_worktree_stack_and_session_creation(self):
        provider = delegate.antigravity_provider
        with patch.object(delegate, 'task_models', return_value={'antigravity': []}), \
                patch.object(provider, 'status', return_value={'agy_installed': True}), \
                patch.object(provider, 'launch', side_effect=RuntimeError(provider.MISSING_KEY)), \
                patch.object(server, 'sessions', return_value=[entry()]), \
                patch.object(server.prefs_sync, 'session_folder', return_value='/project'), \
                patch.object(server.worktrees, 'from_body') as worktree, \
                patch.object(server.groups, 'create') as stack, \
                patch.object(server, 'create_session') as session, \
                patch.object(server.subprocess, 'run') as run:
            error = (400, {'error': provider.MISSING_KEY})
            self.assertEqual(self.request(body(agent='antigravity', stack='New stack', worktree='feature/task')), error)
            task = {'agent': 'antigravity', 'message': 'Fix the bug'}
            self.assertEqual(self.request({'name': 'New session', 'task': task, 'worktree': 'feature/task'},
                                          path='/mobile/api/tmux-sessions'), error)
        worktree.assert_not_called()
        stack.assert_not_called()
        session.assert_not_called()
        run.assert_not_called()

    def test_accepts_20000_unicode_characters_in_json(self):
        with patch.object(server, 'sessions', return_value=[entry()]), \
                patch.object(server, 'agent_folder', return_value=None), \
                patch.object(delegate, 'start', return_value=('%13', 'task')):
            self.assertEqual(self.request(body(message='😀' * 20000))[0], 201)

    def test_success_expires_session_cache(self):
        handler = object.__new__(server.Handler)
        handler.path, handler.command = '/mobile/api/delegate', 'POST'
        handler.wfile = io.BytesIO()
        handler.send_response, handler.send_header, handler.end_headers = Mock(), Mock(), Mock()
        with patch.object(server, 'forget_sessions') as forget:
            handler.respond(201, {'pane': '%13', 'name': 'task'})
        forget.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()

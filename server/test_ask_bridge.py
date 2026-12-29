"""Bridge tests use captured Claude events and isolated HTTP and pane identities."""
import unittest_isolated  # noqa: F401
import contextlib
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import hmac
from http.client import HTTPConnection, IncompleteRead, RemoteDisconnected
import io
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import Mock, patch

import agents
import ask_bridge as bridge
import auth
import claude_hooks
import paths
import push
import server
import terminal_input
from own_time import own_time
from test_tts import handler

FIXTURES = Path(__file__).with_name('fixtures') / 'claude_2.1.332_permission_request'


def fixture(name):
    return json.loads((FIXTURES / (name + '.json')).read_text())


BASH = fixture('bash')
PLAN = fixture('plan')
ASK = fixture('ask-multi')
ENTRY = dict(id='%9', thread=BASH['session_id'], agent='claude', writable=True,
             owner_pid=123, process_start='start-1')
SOCKET = '/srv/project/tmux.sock'
IDENTIFIER = 'identifier-12345678901234567890'
SECRET = 'isolated-test-token'
PLAN_DENIAL = {'behavior': 'deny', 'interrupt': True, 'message': 'The user wants changes to this plan.'}


def output(decision):
    return {'hookSpecificOutput': {'hookEventName': 'PermissionRequest', 'decision': decision}}


def resolution(data, at):
    return dict(tool=data['tool_name'], digest=hashlib.sha256(
        claude_hooks.canonical_input(data['tool_input'])).hexdigest(), agent=data.get('agent_id'), at=at)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000
        self.serial = 0
        self.enterContext(patch.object(auth, '_hook_challenges', OrderedDict()))
        self.lifecycle = Mock(side_effect=lambda entry: (*self.resolution, self.now))
        self.resolution = ([], 0)
        self.store = bridge.Pending(lambda: self.now, lambda: self.now, lifecycle=self.lifecycle)
        claude = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'CLAUDE', claude))
        self.settings = claude / 'settings.json'
        self.completion = {event: [{'hooks': [{'type': 'command', 'command': f'python3 "{Path(claude_hooks.__file__).resolve()}"'}]}]
                           for event in claude_hooks.REQUIRED_COMPLETION_EVENTS}
        self.settings.write_text(json.dumps({'hooks': self.completion}))
        self.alive = self.enterContext(patch.object(bridge, 'process_alive', return_value=True))
        self.enterContext(patch.object(bridge, 'hook_process', return_value='hook-start'))

    def registration(self, data=BASH, entry=ENTRY, **extra):
        self.serial += 1
        return dict(data, session=entry['id'], session_id=entry['thread'], socket=SOCKET,
                    nonce=f'nonce-12345678901234567890-{self.serial}', pid=456, **extra)

    def register(self, data=BASH, entry=ENTRY, **extra):
        return self.store.register(entry, self.registration(data, entry, **extra))

    def answer(self, handle, choice, entry=ENTRY, **fields):
        return self.store.answer(entry, dict(handle, choice=choice, requestId='tap-1', **fields))

    def settle_hooks(self, *entries):
        with patch.object(bridge, 'process_alive', return_value=False):
            for entry in entries:
                self.store.sample_epoch(entry)
            self.now += bridge.SETTLE_SECONDS
            for entry in entries:
                self.store.sample_epoch(entry)

    def test_registration_requires_recent_matching_active_claude_hook_state(self):
        with tempfile.TemporaryDirectory() as folder:
            cache = Path(folder)
            self.store = bridge.Pending(lambda: self.now, lambda: self.now)
            status = {'state': 'Waiting for input', 'attention': {'id': 'screen'}}
            with patch.object(paths, 'CACHE', cache), patch.dict(os.environ, MOBILE_TMUX_CACHE=folder), \
                    patch.object(bridge, 'enabled', return_value=True), patch.object(bridge, 'pending', self.store):
                def refuse():
                    with self.assertRaises(bridge.Conflict):
                        self.register()
                    self.assertEqual(bridge.overlay(ENTRY, status), status)

                refuse()  # A session with only the bridge hook has no lifecycle file.
                hooks = cache / 'hooks'
                hooks.mkdir()
                target = hooks / (ENTRY['thread'] + '.json')
                state = dict(session_id=ENTRY['thread'], agent='claude')
                for fields in ({}, {'seen_at': self.now - 901}, {'seen_at': self.now + 1},
                               {'seen_at': True}, {'seen_at': self.now, 'ended': True},
                               {'seen_at': self.now, 'session_id': 'wrong'},
                               {'seen_at': self.now, 'agent': 'codex'}):
                    with self.subTest(fields=fields):
                        target.write_text(json.dumps(state | fields))
                        refuse()

                target.write_text('{')
                refuse()
                for data, age in ((BASH, 900), (fixture('subagent-bash'), 0)):
                    claude_hooks.capture(dict(data, session_id=ENTRY['thread'], hook_event_name='PreToolUse'),
                                         self.now - age)
                    handle = self.register(data)
                    self.assertEqual(bridge.overlay(ENTRY, status)['attention']['askBridge']['id'], handle['id'])
                    self.store.retire(ENTRY, handle)
                    target.unlink()

    def test_registration_requires_every_unconditional_completion_hook_and_a_readable_file(self):
        def refuses():
            with self.assertRaises(bridge.Conflict):
                self.register()
            self.assertIsNone(self.store.attention(ENTRY))

        command = self.completion['Stop']
        self.settings.write_text(json.dumps({'hooks': {'SessionStart': command, 'PreToolUse': command}}))
        refuses()
        for event in claude_hooks.REQUIRED_COMPLETION_EVENTS:
            with self.subTest(event=event):
                filtered = dict(self.completion, **{event: [dict(command[0], matcher='Bash')]})
                self.settings.write_text(json.dumps({'hooks': filtered}))
                refuses()
        self.settings.write_text('{')
        refuses()
        self.settings.write_text(json.dumps({'hooks': self.completion, 'disableAllHooks': True}))
        refuses()
        self.settings.write_text(json.dumps({'hooks': self.completion}))
        handle = self.register()
        self.assertEqual(self.store.attention(ENTRY)['id'], handle['id'])
        self.store.retire(ENTRY, handle)
        with patch.object(Path, 'open', side_effect=PermissionError):
            refuses()

    def test_completion_hooks_allow_the_managed_release_alias_but_refuse_another_script(self):
        repo = Path(claude_hooks.__file__).resolve().parent.parent
        alias = self.settings.parent / 'current'
        alias.symlink_to(repo, target_is_directory=True)

        def configure(location):
            script = location / 'server/claude_hooks.py'
            group = {'hooks': [{'type': 'command', 'command': f'python3 "{script}"'}]}
            self.settings.write_text(json.dumps({'hooks': {event: [group] for event in self.completion}}))

        configure(self.settings.parent / 'other')
        with self.assertRaises(bridge.Conflict):
            self.register()
        configure(alias)
        handle = self.register(fixture('subagent-bash'))
        self.assertEqual(self.store.attention(ENTRY)['id'], handle['id'])

    def test_completion_commands_require_live_executable_and_readable_script(self):
        folder = self.settings.parent / 'paths with spaces'
        folder.mkdir()
        interpreter = folder / 'python3'
        script = folder / 'claude_hooks.py'
        interpreter.touch()
        script.touch()

        def configured(command):
            group = {'hooks': [{'type': 'command', 'command': command}]}
            self.settings.write_text(json.dumps({'hooks': {event: [group] for event in self.completion}}))
            return claude_hooks.completion_hooks_configured(self.settings, script)

        quoted = f'"{interpreter}" "{script}"'
        self.assertFalse(configured(quoted))  # file exists but cannot execute
        interpreter.chmod(0o700)
        self.assertTrue(configured(quoted))
        interpreter.unlink()
        self.assertFalse(claude_hooks.completion_hooks_configured(self.settings, script))  # cached settings
        self.assertFalse(configured(f'/unavailable/python3 "{script}"'))
        self.assertTrue(configured(f'python3 "{script}"'))
        self.assertTrue(configured(f'/usr/bin/env python3 "{script}"'))
        script.unlink()
        self.assertFalse(claude_hooks.completion_hooks_configured(self.settings, script))
        self.assertFalse(configured('python3 "'))

    def test_concurrent_records_deliver_only_to_their_own_hook_and_show_oldest(self):
        first = self.register()
        child = fixture('subagent-bash')
        second = self.register(child)
        third = self.register(dict(child, agent_id='different-child'))
        self.assertEqual(self.store.attention(ENTRY)['id'], first['id'])
        self.assertEqual(self.store.attention(ENTRY)['waiting'], 3)
        self.answer(third, 'deny')
        self.assertEqual(self.store.poll(ENTRY, third), {'state': 'answered', 'decision': {
            'behavior': 'deny', 'message': 'The user denied this in Tether.'}})
        self.assertEqual(self.store.poll(ENTRY, second), {'state': 'pending'})
        self.answer(first, 'handoff')
        self.assertEqual(self.store.poll(ENTRY, first), {'state': 'retired'})
        card = self.store.attention(ENTRY)
        self.assertEqual((card['id'], card['waiting'], card['agent']), (second['id'], 1, {'type': child['agent_type']}))

    def test_caps_and_duplicate_nonce(self):
        body = dict(self.registration(), pid=457)
        first = self.store.register(ENTRY, body)
        with self.assertRaises(bridge.Conflict):
            self.store.register(ENTRY, body)
        for _ in range(bridge.MAX_PER_PANE - 1):
            self.register()
        with self.assertRaises(bridge.Conflict):
            self.register()
        for pane in range(10, 13):
            for _ in range(bridge.MAX_PER_PANE):
                self.register(entry=dict(ENTRY, id=f'%{pane}'))
        with self.assertRaises(bridge.Conflict):
            self.register(entry=dict(ENTRY, id='%13'))
        self.store.retire(ENTRY, first)
        with patch.object(bridge, 'process_alive', side_effect=lambda pid, _: pid != 457):
            self.store.sample_epoch(ENTRY)
            self.now += bridge.SETTLE_SECONDS
            self.store.sample_epoch(ENTRY)
        self.register(entry=dict(ENTRY, id='%13'))

    def test_id_nonce_process_and_conversation_bind_every_operation(self):
        handle = self.register()
        for changed in [dict(ENTRY, id='%10'), dict(ENTRY, thread='new'),
                        dict(ENTRY, owner_pid=124), dict(ENTRY, process_start='new')]:
            for use in (lambda: self.answer(handle, 'allow', changed), lambda: self.store.poll(changed, handle),
                        lambda: self.store.retire(changed, handle)):
                with self.assertRaises(bridge.Conflict):
                    use()
        for key in ('id', 'nonce'):
            with self.assertRaises(bridge.Conflict):
                self.answer(dict(handle, **{key: 'wrong'}), 'allow')
        with self.assertRaises(ValueError):
            self.store.register(ENTRY, dict(self.registration(), session_id='other'))

    def test_request_id_is_idempotent_only_for_the_same_body(self):
        handle = self.register()
        self.assertEqual(self.answer(handle, 'allow'), {'status': 'submitted'})
        self.assertEqual(self.answer(handle, 'allow'), {'status': 'submitted'})
        self.assertEqual(self.store.poll(ENTRY, handle), {'state': 'answered', 'decision': {'behavior': 'allow'}})
        self.assertEqual(self.answer(handle, 'allow'), {'status': 'submitted'})
        with self.assertRaises(bridge.Conflict):
            self.answer(handle, 'deny')
        with self.assertRaises(bridge.Conflict):
            self.store.answer(ENTRY, dict(handle, choice='allow', requestId='tap-2'))
        self.store.retire(ENTRY, handle)
        self.assertEqual(self.answer(handle, 'allow'), {'status': 'submitted'})
        self.assertFalse({'display', 'suggestions', 'decision'} & self.store.records[handle['id']].keys())

    def test_lost_answered_reply_leaves_decision_available_until_hook_retires(self):
        for tool, choice in ((BASH, 'allow'), (PLAN, 'approve:default')):
            handle = self.register(tool)
            self.answer(handle, choice)
            self.now += 4
            lost = self.store.poll(ENTRY, handle)
            self.assertEqual(lost['state'], 'answered')
            self.assertEqual(self.store.records[handle['id']]['state'], 'answered')
            self.now += 2  # The first poll also renewed the lease.
            self.assertEqual(self.store.poll(ENTRY, handle), lost)
            for _ in range(2):  # A dropped retirement acknowledgement is retryable.
                self.assertEqual(self.store.retire(ENTRY, handle), {'state': 'retired'})
            self.assertEqual(self.store.poll(ENTRY, handle), {'state': 'retired'})

    def test_retire_refuses_if_lifecycle_ended_the_already_polled_request(self):
        handle = self.register()
        self.answer(handle, 'allow')
        self.assertEqual(self.store.poll(ENTRY, handle)['state'], 'answered')
        self.now += 1
        self.resolution = ([resolution(BASH, self.now)], 0)
        with self.assertRaises(bridge.Conflict):
            self.store.retire(ENTRY, handle)
        self.assertEqual(self.store.poll(ENTRY, handle), {'state': 'retired'})

    def test_permission_suggestions_only_grant_the_displayed_allowlist(self):
        rules = BASH['permission_suggestions'][0]
        directories = fixture('bash-directories')['permission_suggestions'][0]
        mode = bridge.mode_permission('acceptEdits')
        bad = [None, {}, dict(rules, behavior='deny'), dict(rules, behavior='ask'),
               dict(rules, destination='userSettings'), dict(rules, destination='projectSettings'),
               dict(rules, type='removeRules'), dict(rules, type='replaceRules'), dict(rules, rules=[]),
               dict(rules, rules=[{'toolName': 'x' * 201}]),
               dict(rules, rules=[{'toolName': 'Bash', 'ruleContent': 'echo \u202ewrite'}]),
               dict(directories, directories=['relative']), dict(mode, mode='bypassPermissions'),
               dict(mode, mode='dontAsk'), dict(mode, mode='auto'), dict(mode, destination='localSettings')]
        handle = self.register(dict(BASH, permission_suggestions=[rules, *bad, directories, mode]))
        card = self.store.attention(ENTRY)
        self.assertEqual([c['id'] for c in card['choices']], ['allow', 'allow:0', 'allow:1', 'allow:2', 'deny'])
        self.assertIn('Bash(python3 -c "print(41+1)")', card['choices'][1]['label'])
        self.assertTrue(card['choices'][1]['label'].endswith(' in this project, also outside the sandbox'))
        self.assertIn('/srv/project in this session', card['choices'][2]['label'])
        self.assertEqual(card['choices'][3]['label'], 'Allow, and accept edits for this session')
        for choice in ('allow:3', 'allow:-1', 'allow:00', 'approve:auto'):
            with self.assertRaises(ValueError):
                self.answer(handle, choice)
        with self.assertRaises(ValueError):
            self.answer(handle, 'allow', updatedPermissions=[dict(mode, mode='bypassPermissions')])
        self.answer(handle, 'allow:1')
        self.assertEqual(self.store.poll(ENTRY, handle)['decision'],
                         {'behavior': 'allow', 'updatedPermissions': [directories]})

    def test_question_checks_and_answer_copy(self):
        handle = self.register(ASK)
        questions = ASK['tool_input']['questions']
        card = self.store.attention(ENTRY)
        self.assertEqual(card['questions'], questions)
        card['questions'].clear()
        self.assertEqual(self.store.attention(ENTRY)['questions'], questions)
        fruit, drink = questions
        labels = [option['label'] for option in fruit['options'][:2]]
        for invalid in ({}, {fruit['question']: labels}, {fruit['question']: ['unknown'], drink['question']: 'Tea'},
                        {fruit['question']: labels, drink['question']: ['Tea']},
                        {fruit['question']: labels, drink['question']: '(notes only)'}):
            with self.assertRaises(ValueError):
                self.answer(handle, 'answer', answers=invalid)
        self.answer(handle, 'answer', answers={fruit['question']: labels, drink['question']: 'A custom drink'})
        self.assertEqual(self.store.poll(ENTRY, handle)['decision'], {'behavior': 'allow', 'answers': {
            fruit['question']: ', '.join(labels), drink['question']: 'A custom drink'}})

    def test_option_preview_survives_the_bridge_without_changing_the_answer(self):
        ask = fixture('ask-multi')
        data = ask['tool_input']
        fruit, drink = data['questions']
        option = fruit['options'][0]
        option['preview'] = 'Name   | Color\nApple  | Red'
        handle = self.register(ask)
        self.assertEqual(self.store.attention(ENTRY)['questions'], data['questions'])
        answers = {fruit['question']: option['label'], drink['question']: 'A custom drink'}
        self.answer(handle, 'answer', answers=answers)
        decision = self.store.poll(ENTRY, handle)['decision']
        self.assertEqual(decision, {'behavior': 'allow', 'answers': answers})
        self.assertEqual(bridge.hook_decision(decision, 'ask', 'AskUserQuestion', data, []),
                         {'behavior': 'allow', 'updatedInput': dict(data, answers=answers)})
        option['preview'] = 'x' * bridge.MAX_PAYLOAD
        with self.assertRaisesRegex(ValueError, 'Invalid input size'):
            self.register(ask)

    def public_bridge_payloads(self):
        payloads = {}
        for number, (kind, prompt) in enumerate((('ask', ASK), ('plan', PLAN), ('permission', BASH)), start=10):
            entry = dict(ENTRY, id=f'%{number}')
            self.register(prompt, entry=entry)
            payloads[kind] = self.store.attention(entry)
        return payloads

    def test_public_payloads_keep_old_page_fields_for_each_kind(self):
        stand_in = {'header': 'Tether was updated', 'question': 'Reload this page to answer this request.', 'options': []}
        for kind, card in self.public_bridge_payloads().items():
            with self.subTest(kind=kind):
                self.assertEqual(card['kind'], kind)
                self.assertIsInstance(card['questions'], list)
                self.assertTrue(card['questions'])
                for question in card['questions']:
                    self.assertIsInstance(question['question'], str)
                    self.assertIsInstance(question['header'], str)
                    self.assertIsInstance(question['options'], list)
                self.assertEqual(card['questions'], ASK['tool_input']['questions'] if kind == 'ask' else [stand_in])
                self.assertIn(type(card['expires']), (int, float))
                self.assertEqual(card['expires'], self.now + bridge.MAX_WAIT)
                self.assertGreater(card['expires'] - self.now, 0)
                self.assertEqual(card['idle'], 60)

    def test_server_builds_plan_approval_modes(self):
        for mode in bridge.PLAN_MODES:
            handle = self.register(PLAN)
            self.answer(handle, f'approve:{mode}')
            self.assertEqual(self.store.poll(ENTRY, handle)['decision'],
                             {'behavior': 'allow', 'updatedPermissions': [bridge.mode_permission(mode)]})
        handle = self.register(PLAN)
        for choice in ('allow', 'deny', 'approve:bypassPermissions'):
            with self.assertRaises(ValueError):
                self.answer(handle, choice)

    def test_main_agent_deny_and_revise_refuse_any_message_field(self):
        for tool, choice, decision in (
            (BASH, 'deny', {'behavior': 'deny', 'message': bridge.DENIED, 'interrupt': True}),
            (PLAN, 'revise', PLAN_DENIAL),
        ):
            with self.subTest(choice=choice):
                handle = self.register(tool)
                for message in (None, '', '  ', 'Use a different approach.', 3):
                    with self.assertRaises(ValueError):
                        self.answer(handle, choice, message=message)
                self.assertEqual(self.answer(handle, choice), {'status': 'submitted'})
                self.assertEqual(self.store.poll(ENTRY, handle)['decision'], decision)

    def test_ask_chat_choice_keeps_its_denial_message(self):
        handle = self.register(ASK)
        self.assertEqual(self.answer(handle, 'deny'), {'status': 'submitted'})
        self.assertEqual(self.store.poll(ENTRY, handle)['decision'], {
            'behavior': 'deny', 'message': 'The user wants to discuss this in chat instead of answering.'})

    def test_subagent_feedback_never_interrupts(self):
        for feedback in ('Choose a smaller change.', 'x' * bridge.MAX_MESSAGE):
            tool = fixture('subagent-bash')
            handle = self.register(tool)
            self.assertEqual(self.answer(handle, 'deny', message=feedback), {'status': 'submitted'})
            decision = self.store.poll(ENTRY, handle)['decision']
            self.assertEqual(decision, dict(behavior='deny', message=bridge.SUBAGENT_FEEDBACK + feedback))
            self.assertEqual(bridge.hook_decision(decision, 'permission', 'Bash', tool['tool_input'], [], tool['agent_id']), decision)
        plan = self.register(dict(PLAN, agent_id='child'))
        with self.assertRaises(ValueError):
            self.answer(plan, 'revise')
        question = self.register(dict(ASK, agent_id='child'))
        self.assertEqual(self.answer(question, 'deny'), {'status': 'submitted'})
        self.assertEqual(self.store.poll(ENTRY, question)['decision'], {'behavior': 'deny', 'message': bridge.DENIED})

    def test_bash_and_file_details_disclose_unrecognized_flags(self):
        bash = bridge.permission_detail('Bash', dict(command='echo hi', description='Echo', run_in_background=True,
            timeout=1250, dangerouslyDisableSandbox=True, extra='x' * 301), False)
        self.assertEqual(bash['flags'], [{'text': 'Runs outside the sandbox.', 'tone': 'danger'},
            {'text': 'Runs in the background.'}, {'text': 'Timeout: 1.25 s'}, {'text': 'extra: ' + 'x' * 300}])
        self.assertTrue(bash['truncated'])
        for tool, body in (('Write', {'content': 'text'}), ('Edit', {'old_string': 'x', 'new_string': 'y'})):
            with self.subTest(tool=tool):
                detail = bridge.permission_detail(tool, dict(body, file_path='/srv/project/file', replace_all=True), False)
                self.assertEqual(detail['flags'], [{'text': 'replace_all: true'}])
        multi = bridge.permission_detail('MultiEdit', {'edits': [{'new_string': 'y', 'replace_all': True}]}, False)
        self.assertEqual(multi['flags'], [{'text': 'Edit 1 · replace_all: true'}])

    def test_permission_preview_shapes_and_shortening(self):
        self.assertEqual(bridge.permission_detail('Write', fixture('write')['tool_input'], False),
                         dict(title='Write', path='/srv/project/note.txt', preview='hello', truncated=False))
        self.assertEqual(bridge.permission_detail('MultiEdit', {
            'file_path': '/srv/project/note.txt', 'edits': [{'old_string': 'one\ntwo', 'new_string': 'three'}]
        }, False)['preview'], '- one\n- two\n+ three')
        self.assertEqual(bridge.permission_detail('NotebookEdit', {
            'notebook_path': '/srv/project/demo.ipynb', 'new_source': 'hello'
        }, False)['preview'], '+ hello')
        self.assertTrue(bridge.permission_detail('Write', {'content': '\n' * 61}, False)['truncated'])
        self.register(dict(BASH, tool_name='mcp__tools__read', tool_input={'query': 'x' * 301},
                           mcp_server='tools'))
        detail = self.store.attention(ENTRY)['detail']
        self.assertEqual(detail['title'], 'mcp__tools__read (tools)')
        self.assertTrue(detail['truncated'])
        self.assertEqual(detail['preview'], 'query: ' + 'x' * 300)

    def test_pending_poll_survives_server_stall_until_lease_expires(self):
        handle = self.register()
        self.assertEqual(self.store.poll(ENTRY, handle), {'state': 'pending'})
        self.now += 10.5
        self.assertEqual(self.store.poll(ENTRY, handle), {'state': 'pending'})
        self.now += bridge.LEASE_SECONDS
        self.assertEqual(self.store.poll(ENTRY, handle), {'state': 'retired'})

    def test_lease_death_and_hard_timeout_retire_without_output(self):
        renewed = self.register()
        expired = self.register()
        self.now += bridge.LEASE_SECONDS - 1
        self.store.poll(ENTRY, renewed)
        self.now += 1
        self.assertEqual(self.store.poll(ENTRY, expired), {'state': 'retired'})
        self.assertEqual(self.store.poll(ENTRY, renewed), {'state': 'pending'})
        self.answer(renewed, 'allow')
        self.alive.return_value = False
        self.assertEqual(self.store.poll(ENTRY, renewed), {'state': 'retired'})
        self.alive.return_value = True
        with patch.object(bridge, 'MAX_WAIT', 6):
            hard = self.register()
            self.now += 4
            self.store.poll(ENTRY, hard)
            self.now += 2
            with self.assertRaises(bridge.Conflict):
                self.store.poll(ENTRY, hard)

    def test_resolution_needs_later_timestamp_tool_digest_and_agent(self):
        child = fixture('subagent-bash')
        main = self.register()
        sub = self.register(child)
        hit = resolution(child, self.now)
        self.resolution = ([dict(hit, at=self.now - 1), dict(hit, agent=None),
                            dict(hit, tool='Write'), dict(hit, digest='wrong')], 0)
        self.assertEqual(self.store.attention(ENTRY)['waiting'], 2)
        self.resolution = ([hit], self.now - 1)
        self.assertEqual(self.store.poll(ENTRY, sub), {'state': 'retired'})
        self.assertEqual(self.store.poll(ENTRY, main), {'state': 'pending'})
        self.resolution = ([resolution(BASH, self.now)], 0)
        with self.assertRaises(bridge.Conflict):
            self.answer(main, 'allow')

    def test_truncated_display_keeps_original_digest_for_retirement(self):
        original = dict(BASH, tool_input={'command': 'x' * (bridge.MAX_PAYLOAD + 1)})
        handle = self.register(dict(original, tool_input=bridge.shortened(original['tool_input'])),
                               truncated=True, input_digest=resolution(original, self.now)['digest'])
        self.assertTrue(self.store.attention(ENTRY)['detail']['truncated'])
        self.resolution = ([resolution(original, self.now)], 0)
        self.assertEqual(self.store.poll(ENTRY, handle), {'state': 'retired'})

    def test_plan_completion_fixture_has_changed_input(self):
        complete = fixture('plan-completed')
        self.assertEqual(complete['session_id'], PLAN['session_id'])
        self.assertEqual(complete['tool_input'], {})
        self.assertNotEqual(PLAN['tool_input'], complete['tool_input'])
        handle = self.register(PLAN)
        self.resolution = ([resolution(complete, self.now)], 0)
        self.assertEqual(self.store.poll(ENTRY, handle), {'state': 'retired'})

    def test_question_answered_in_the_terminal_retires_although_claude_adds_answers(self):
        ask = fixture('ask-single')
        handle = self.register(ask)
        done = dict(ask, tool_input=dict(ask['tool_input'], answers={'Which color?': 'Blue'}))
        self.resolution = ([dict(resolution(done, self.now), agent='another-agent')], 0)
        self.assertEqual(self.store.poll(ENTRY, handle), {'state': 'pending'})
        self.resolution = ([resolution(done, self.now)], 0)
        self.assertEqual(self.store.poll(ENTRY, handle), {'state': 'retired'})

    def test_turn_event_only_retires_main_and_cancels_undelivered_answer(self):
        main = self.register()
        sub = self.register(fixture('subagent-bash'))
        self.answer(main, 'allow')
        self.resolution = ([], self.now)
        self.assertEqual(self.store.poll(ENTRY, main), {'state': 'retired'})
        self.assertEqual(self.store.poll(ENTRY, sub), {'state': 'pending'})

    def test_only_two_fresh_consecutive_spinners_retire_main(self):
        main = self.register()
        self.store.attention(ENTRY, dialog=True, screen_at=self.now)
        child = self.register(fixture('subagent-bash'))
        for offset, spinner in [(1, True), (2, True), (2.5, True), (3, None), (3.1, True), (3.9, True)]:
            self.assertEqual(self.store.attention(ENTRY, spinner=spinner, screen_at=self.now + offset)['waiting'], 2)
        card = self.store.attention(ENTRY, spinner=True, screen_at=self.now + 4.1)
        self.assertEqual((card['id'], card['waiting']), (child['id'], 1))
        self.assertEqual(self.store.poll(ENTRY, main), {'state': 'retired'})

    def test_a_spinner_retires_only_a_request_whose_own_dialog_was_shown(self):
        # B1678: Claude can wait for the hook before it draws a dialog. The card is then the only prompt.
        main = self.register()
        self.store.attention(ENTRY, dialog=True, screen_at=self.now - 1)
        child = self.register(fixture('subagent-bash'))
        self.store.attention(ENTRY, dialog=True, screen_at=self.now + 1)
        for offset in (3, 5, 60):
            self.assertEqual(self.store.attention(ENTRY, spinner=True, screen_at=self.now + offset)['waiting'], 2)
        for handle in (main, child):
            self.assertEqual(self.store.poll(ENTRY, handle), {'state': 'pending'})

    def test_a_prompt_approved_in_the_terminal_closes_while_the_command_runs(self):
        # B1678: captured frames. The dialog keeps the card; the running command closes it.
        handle = self.register()
        frames = FIXTURES.parent / 'claude_2.1.358_permission_hook'
        shown = (frames / 'dialog.txt').read_text()
        with patch.object(bridge, 'enabled', return_value=True), patch.object(bridge, 'pending', self.store), \
                patch.object(terminal_input, 'capture', side_effect=lambda *a, **k: shown), \
                patch.object(terminal_input, 'login_capture', return_value=''), \
                patch.object(terminal_input, 'login_progress', return_value=None), \
                patch.object(terminal_input, 'capture_quota_notices'):
            for _ in range(30):
                self.now += 10
                self.assertEqual(self.store.poll(ENTRY, handle), {'state': 'pending'})
                self.assertEqual(server.read_screen_status(ENTRY)['state'], 'Input needed')
            shown = (frames / 'approved_running.txt').read_text()
            self.now += 1
            self.assertEqual(server.read_screen_status(ENTRY)['state'], 'Input needed')
            self.now += 1
            self.assertEqual(server.read_screen_status(ENTRY)['state'], 'Working')

    def test_a_request_that_claude_holds_without_a_dialog_keeps_its_card(self):
        # B1678: captured frame. Claude draws the dialog only after this hook ends, so the card is the only prompt.
        handle = self.register()
        frame = (FIXTURES.parent / 'claude_2.1.358_permission_hook' / 'hook_before_dialog.txt').read_text()
        self.assertIs(terminal_input.claude_screen_working(frame), True)
        with patch.object(bridge, 'enabled', return_value=True), patch.object(bridge, 'pending', self.store), \
                patch.object(terminal_input, 'capture', return_value=frame), \
                patch.object(terminal_input, 'login_capture', return_value=''), \
                patch.object(terminal_input, 'login_progress', return_value=None), \
                patch.object(terminal_input, 'capture_quota_notices'):
            for _ in range(20):
                self.now += 3
                self.assertEqual(self.store.poll(ENTRY, handle), {'state': 'pending'})
                self.assertEqual(server.read_screen_status(ENTRY)['state'], 'Input needed')

    def transcript(self, path, *records):
        lines = []
        for kind, identifier, value in records:
            if kind == 'call':
                part = dict(type='tool_use', id=identifier, name=value['tool_name'], input=value['tool_input'])
            else:
                part = dict(type='tool_result', tool_use_id=identifier, is_error=True, content='Permission denied.')
            stamp = datetime.fromtimestamp(value if kind == 'end' else self.now, timezone.utc).isoformat()
            lines.append(json.dumps(dict(type='assistant' if kind == 'call' else 'user',
                                         timestamp=stamp.replace('+00:00', 'Z'), message={'content': [part]})))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('\n'.join(lines) + '\n')

    def test_a_call_that_claude_denied_itself_closes_from_the_transcript(self):
        # B1678: Claude's removal check denies an unanswered call after two minutes and runs no hook for it.
        child = fixture('subagent-bash')
        main = Path(self.enterContext(tempfile.TemporaryDirectory())) / (ENTRY['thread'] + '.jsonl')
        entry = dict(ENTRY, transcript=str(main))
        for data, path in ((BASH, main),
                           (child, main.with_suffix('') / 'subagents' / f"agent-{child['agent_id']}.jsonl")):
            with self.subTest(agent=data.get('agent_id')):
                handle = self.register(data, entry)
                other = dict(data, tool_input={'command': 'true'})
                for records in ([('call', 'a', data)],
                                [('call', 'a', data), ('end', 'a', self.now - 1)],
                                [('call', 'a', data), ('call', 'b', other), ('end', 'b', self.now + 1)],
                                [('call', 'a', data), ('call', 'b', data), ('end', 'b', self.now + 1)],
                                [('end', 'a', self.now + 1)]):
                    self.transcript(path, *records)
                    self.assertEqual(self.store.poll(entry, handle), {'state': 'pending'})
                self.transcript(path, ('call', 'a', data), ('end', 'a', self.now + 1))
                self.assertEqual(self.store.poll(entry, handle), {'state': 'retired'})
                self.settle_hooks(entry)

    def test_status_spinner_timestamps_use_the_bridge_clock(self):
        self.register()
        self.store.attention(ENTRY, dialog=True, screen_at=self.now)
        frame = (FIXTURES.parent / 'claude_2.1.331_working' / 'working.txt').read_text()
        working = {'state': 'Working', 'approval': None}
        with patch.object(bridge, 'enabled', return_value=True), patch.object(bridge, 'pending', self.store), \
                patch.object(terminal_input, 'capture', return_value=frame), \
                patch.object(terminal_input, 'login_capture', return_value=''), \
                patch.object(terminal_input, 'login_progress', return_value=None), \
                patch.object(terminal_input, '_live_status', return_value=working):
            self.now += 2
            self.assertEqual(server.read_screen_status(ENTRY)['state'], 'Input needed')
            self.now += 1
            self.assertEqual(server.read_screen_status(ENTRY)['state'], 'Working')

    def test_status_carries_bridge_and_push_notifies(self):
        handle = self.register()
        fallback = {'state': 'Approval', 'approval': {'id': 'screen', 'actionable': True}}
        with patch.object(bridge, 'enabled', return_value=True), patch.object(bridge, 'pending', self.store), \
                patch.object(terminal_input, 'capture', return_value=''), \
                patch.object(terminal_input, 'login_capture', return_value=''), \
                patch.object(terminal_input, 'login_progress', return_value=None), \
                patch.object(terminal_input, '_live_status', return_value=fallback):
            status = terminal_input.live_status(ENTRY)
            self.assertEqual(status['state'], 'Input needed')
            self.assertIsNone(status['approval'])
            self.assertEqual(status['attention']['id'], handle['id'])
            self.assertEqual(status['attention']['askBridge']['nonce'], handle['nonce'])
            with patch.object(Path, 'read_text', side_effect=FileNotFoundError):
                footer = claude_hooks.overlay(ENTRY, {'spinner': {'verb': 'Working'}, 'running': {}})
            self.assertIsNone(footer['spinner'])
            send = Mock()
            notifier = push.Notifier(send, settle=0, clock=lambda: 100)
            notifier.observe(ENTRY, status)
            notifier.observe(ENTRY, status)
            send.assert_called_once()
            self.assertIn('Claude needs your permission: Bash.', send.call_args.args[0]['body'])
        with patch.object(bridge, 'enabled', return_value=False), patch.object(bridge, 'pending', self.store):
            self.assertEqual(bridge.overlay(ENTRY, fallback)['state'], 'Working')
            with self.assertRaises(bridge.ScreenReplyBlocked), bridge.screen_reply(ENTRY):
                self.fail('Disabling the bridge released a live hook')
            self.settle_hooks(ENTRY)
            self.assertIs(bridge.overlay(ENTRY, fallback), fallback)

    def test_message_waits_while_the_hook_applies_an_answer_but_not_for_an_open_card(self):
        self.register()
        naps = []
        with patch.object(bridge, 'pending', self.store):
            bridge.wait_applied(ENTRY, Mock(), sleep=naps.append)
            self.assertEqual(naps, [])  # the card is open: the send is refused at once
            self.store.records[next(iter(self.store.records))]['state'] = 'closing'

            def nap(seconds):
                naps.append(seconds)
                if len(naps) == 3:
                    self.settle_hooks(ENTRY)

            ready = Mock(side_effect=[False, True])  # one frame still shows the answered question
            bridge.wait_applied(ENTRY, ready, sleep=nap)
            self.assertEqual(len(naps), 4)
            self.assertEqual(ready.call_count, 2)
            with bridge.screen_reply(ENTRY):
                pass

    def test_status_cache_does_not_retain_bridge_payloads(self):
        status = {'state': 'Input needed', 'attention': {'askBridge': self.register()}}
        with patch.object(server, 'STATUS_CACHE', {}), patch.object(server, 'live_status', return_value=status), \
                patch.object(bridge, 'pending', self.store):
            self.assertEqual(server.shared_status(ENTRY), dict(status, holdEpoch=self.store.epoch(ENTRY['id'])))
            self.assertNotIn(ENTRY['id'], server.STATUS_CACHE)


class HookTests(unittest.TestCase):
    def test_bridge_requires_only_the_explicit_opt_in(self):
        for options in ({}, {'hooks': True}, {'ask_bridge': 1}, {'ask_bridge': False, 'hooks': True}):
            self.assertFalse(bridge.enabled(options))
        for options in ({'ask_bridge': True}, {'ask_bridge': True, 'hooks': False},
                        {'ask_bridge': True, 'hooks': True}):
            self.assertTrue(bridge.enabled(options))

    def run_http_hook(self, secret, connection):
        settings = {'port': 8000, 'hooks': True, 'ask_bridge': True}
        run = bridge.hook
        with patch.object(bridge, 'HTTPConnection', return_value=connection), \
                patch.object(auth, 'TOKEN_FILE', Mock(read_text=Mock(return_value=secret))), \
                patch.object(bridge, 'install_settings', return_value=settings), \
                patch.object(bridge, 'hook', side_effect=lambda value: run(value, wait=Mock(), clock=lambda: 0)), \
                patch('sys.stdin', io.StringIO(json.dumps(BASH))), \
                contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()) as stderr:
            bridge.main()
        return stdout.getvalue(), stderr.getvalue()

    def test_server_down_hook_makes_one_bounded_request_and_never_sleeps(self):
        # Register uses one request with the stall budget as its timeout.
        port = 8000
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        token = home / 'token'
        token.write_text(SECRET)
        state = home / 'install.json'
        state.write_text(json.dumps({'options': {'ask_bridge': True, 'port': port}}))
        before = {p.relative_to(home): p.read_bytes() for p in home.rglob('*') if p.is_file()}
        hook = bridge.hook
        for error in (ConnectionRefusedError('closed port'), TimeoutError('no response')):
            transport = Mock(request=Mock(side_effect=error))
            wait = Mock()
            with self.subTest(error=error), \
                    patch.dict(os.environ, TETHER_INSTALL_STATE=str(state), MOBILE_TMUX_PORT=''), \
                    patch.object(auth, 'TOKEN_FILE', token), \
                    patch.object(bridge, 'HTTPConnection', return_value=transport) as connect, \
                    patch.object(bridge, 'hook', side_effect=lambda data: hook(data, wait=wait)), \
                    own_time(bridge, sleep=Mock()) as sleep, \
                    patch('sys.stdin', io.StringIO(json.dumps(BASH))), \
                    contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()) as stderr:
                bridge.main()
            connect.assert_called_once_with('127.0.0.1', port, timeout=bridge.STALL_SECONDS)
            transport.request.assert_called_once()
            method, path, payload = transport.request.call_args.args
            self.assertEqual((method, path, json.loads(payload)['action']), ('POST', bridge.HOOK_PATH, 'register'))
            transport.close.assert_called_once_with()
            wait.assert_not_called()
            sleep.assert_not_called()
            self.assertEqual((stdout.getvalue(), stderr.getvalue()), ('', ''))
            after = {p.relative_to(home): p.read_bytes() for p in home.rglob('*') if p.is_file()}
            self.assertEqual(after, before)

    def test_hook_sends_only_fresh_macs_and_signed_json_to_transport(self):
        request_key = hmac.digest(SECRET.encode(), b'tether-hook-request', 'sha256')
        reply_key = hmac.digest(SECRET.encode(), b'tether-hook-reply', 'sha256')
        challenges, actions = [], []

        def respond(method, path, raw, headers):
            self.assertEqual((method, path), ('POST', bridge.HOOK_PATH))
            self.assertEqual(set(headers), {'Content-Type', 'X-Tether-Hook-Mac'})
            self.assertNotIn(auth.session_value(SECRET), str(headers) + raw.decode())
            self.assertNotIn(SECRET, str(headers) + raw.decode())
            self.assertEqual(headers['X-Tether-Hook-Mac'], hmac.digest(request_key, raw, 'sha256').hex())
            body = json.loads(raw)
            self.assertEqual(raw, claude_hooks.canonical_input(body))
            self.assertIsInstance(body['ts'], float)
            challenge, action = body['challenge'], body['action']
            self.assertRegex(challenge, r'^[A-Za-z0-9_-]{32}$')
            self.assertNotIn(challenge, challenges)
            challenges.append(challenge)
            actions.append(action)
            result = {'register': {'id': IDENTIFIER, 'nonce': body['nonce']},
                      'poll': {'state': 'answered', 'decision': {'behavior': 'allow'}},
                      'retire': {'state': 'retired'}}[action]
            result['mac'] = bridge.reply_mac(reply_key, challenge, action, result)
            connection.getresponse.return_value = Mock(status=200, getheader=Mock(return_value=None), read=Mock(return_value=json.dumps(result).encode()))

        connection = Mock(request=Mock(side_effect=respond))
        self.assertEqual(self.run_http_hook(SECRET, connection), (json.dumps(output({'behavior': 'allow'})) + '\n', ''))
        self.assertEqual(actions, ['register', 'poll', 'retire'])

    def test_wrong_missing_replayed_and_wrong_action_reply_macs(self):
        _, reply_key = auth.hook_keys(SECRET)
        actions = ['register', 'poll', 'retire']
        for target in actions:
            for flaw in ('wrong', 'missing', 'replayed', 'other action'):
                with self.subTest(target=target, flaw=flaw):
                    calls = []

                    def respond(method, path, payload, **kwargs):
                        body = json.loads(payload)
                        action, challenge = body['action'], body['challenge']
                        calls.append(action)
                        result = {'register': {'id': IDENTIFIER, 'nonce': body.get('nonce')},
                                  'poll': {'state': 'answered', 'decision': {'behavior': 'allow'}},
                                  'retire': {'state': 'retired'}}[action]
                        if action == target and flaw == 'replayed':
                            challenge = 'A' * 32
                        mac_action = action
                        if action == target and flaw == 'other action':
                            mac_action = 'poll' if action == 'retire' else 'retire'
                        if action != target or flaw != 'missing':
                            result['mac'] = bridge.reply_mac(reply_key, challenge, mac_action, result)
                        if action == target and flaw == 'wrong':
                            result['mac'] = '0' * 64
                        connection.getresponse.return_value = Mock(status=200, getheader=Mock(return_value=None), read=Mock(return_value=json.dumps(result).encode()))

                    connection = Mock(request=Mock(side_effect=respond))
                    self.assertEqual(self.run_http_hook(SECRET, connection), ('', ''))
                    self.assertEqual(calls, actions[:actions.index(target) + 1])

    def test_transport_failures_retry_but_authentication_failures_end_all_requests(self):
        _, reply_key = auth.hook_keys(SECRET)
        for failure in ('bad mac', 'non-200'):
            with self.subTest(failure=failure):
                calls = []

                def respond(method, path, payload, **kwargs):
                    body = json.loads(payload)
                    action = body['action']
                    calls.append(action)
                    if action == 'register':
                        result = {'id': IDENTIFIER, 'nonce': body['nonce']}
                        result['mac'] = bridge.reply_mac(reply_key, body['challenge'], action, result)
                        connection.getresponse.return_value = Mock(status=200, getheader=Mock(return_value=None), read=Mock(return_value=json.dumps(result).encode()))
                    elif len(calls) == 2:
                        raise ConnectionRefusedError
                    elif len(calls) == 3:
                        connection.getresponse.side_effect = RemoteDisconnected
                    else:
                        connection.getresponse.side_effect = None
                        result = {'state': 'answered', 'decision': {'behavior': 'allow'}, 'mac': '0' * 64}
                        connection.getresponse.return_value = Mock(status=403 if failure == 'non-200' else 200,
                            getheader=Mock(return_value=None), read=Mock(return_value=json.dumps(result).encode()))

                connection = Mock(request=Mock(side_effect=respond))
                self.assertEqual(self.run_http_hook(SECRET, connection), ('', ''))
                self.assertEqual(calls, ['register', 'poll', 'poll', 'poll'])

    def test_only_a_503_is_a_temporary_refusal(self):
        for status in (400, 401, 403, 404, 409, 500, 503):
            with self.subTest(status=status):
                connection = Mock()
                connection.getresponse.return_value = Mock(status=status, getheader=Mock(return_value=None),
                                                           read=Mock(return_value=b'{"state":"answered"}'))
                with patch.object(bridge, 'HTTPConnection', return_value=connection), \
                        patch.object(auth, 'TOKEN_FILE', Mock(read_text=Mock(return_value=SECRET))):
                    request = bridge.hook_request({'port': 8000})
                    for _ in range(2):
                        with self.assertRaises(bridge.Transient if status == 503 else ValueError):
                            request({'action': 'poll'})
                self.assertEqual(connection.request.call_count, 2 if status == 503 else 1)

    def test_truncated_or_unparseable_http_bodies_are_transient(self):
        cases = ((b'{"state":"retired"}', '999', None), (b'', '0', None), (b'\xff', None, None),
                 (b'{', None, None), (None, '40', IncompleteRead(b'part', 36)))
        for raw, length, error in cases:
            with self.subTest(raw=raw, error=error):
                connection = Mock()
                connection.getresponse.return_value = Mock(status=200, getheader=Mock(return_value=length),
                                                           read=Mock(return_value=raw, side_effect=error))
                with patch.object(bridge, 'HTTPConnection', return_value=connection), \
                        patch.object(auth, 'TOKEN_FILE', Mock(read_text=Mock(return_value=SECRET))):
                    request = bridge.hook_request({'port': 8000})
                    for _ in range(2):
                        with self.assertRaises(bridge.Transient):
                            request({'action': 'poll'})
                self.assertEqual(connection.request.call_count, 2)

    def run_hook(self, data, poll, *, wait=None, clock=None, retire=None):
        calls = []

        def request(body):
            calls.append(body)
            if body['action'] == 'register':
                return {'id': IDENTIFIER, 'nonce': body['nonce']}
            if body['action'] == 'retire':
                return {'state': 'retired'} if retire is None else retire()
            return poll()

        options = dict(wait=wait or Mock(), clock=clock or (lambda: 0))
        run = bridge.hook
        with patch.object(bridge, 'hook', side_effect=lambda value: run(value, request, **options)), \
                patch('sys.stdin', io.StringIO(json.dumps(data))), \
                contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()) as stderr:
            bridge.main()
        self.assertEqual(stderr.getvalue(), '')
        return stdout.getvalue(), calls

    def test_exact_permission_output_for_each_kind_and_choice(self):
        single = fixture('ask-single')
        one = {single['tool_input']['questions'][0]['question']: 'Blue'}
        fruit, drink = ASK['tool_input']['questions']
        labels = [option['label'] for option in fruit['options'][:2]]
        multi = {fruit['question']: labels, drink['question']: 'My own answer'}
        cases = [
            (BASH, {'behavior': 'allow'}, {'behavior': 'allow'}),
            (BASH, {'behavior': 'allow', 'updatedPermissions': BASH['permission_suggestions']}, None),
            (fixture('bash-directories'), {'behavior': 'allow', 'updatedPermissions': fixture('bash-directories')['permission_suggestions'][:1]}, None),
            (fixture('write'), {'behavior': 'allow', 'updatedPermissions': [bridge.mode_permission('acceptEdits')]}, None),
            (fixture('subagent-bash'), {'behavior': 'allow'}, None),
            (BASH, {'behavior': 'deny', 'message': 'The user denied this in Tether.', 'interrupt': True}, None),
            (single, {'behavior': 'allow', 'answers': one},
             {'behavior': 'allow', 'updatedInput': dict(single['tool_input'], answers=one)}),
            (ASK, {'behavior': 'allow', 'answers': multi},
             {'behavior': 'allow', 'updatedInput': dict(ASK['tool_input'], answers=dict(multi, **{fruit['question']: ', '.join(labels)}))}),
            (ASK, {'behavior': 'deny', 'message': 'The user wants to discuss this in chat instead of answering.'}, None),
            (PLAN, PLAN_DENIAL, None),
        ]
        for mode in bridge.PLAN_MODES:
            change = {'behavior': 'allow', 'updatedPermissions': [bridge.mode_permission(mode)]}
            cases.append((PLAN, change, dict(change, updatedInput=PLAN['tool_input'])))
        for data, decision, expected in cases:
            with self.subTest(tool=data['tool_name'], decision=decision):
                stdout, calls = self.run_hook(data, lambda: {'state': 'answered', 'decision': decision})
                self.assertEqual(stdout, json.dumps(output(expected or decision)) + '\n')
                self.assertEqual([call['action'] for call in calls], ['register', 'poll', 'retire'])
                self.assertEqual(calls[0]['agent_id'], data.get('agent_id'))
                self.assertEqual(calls[0]['agent_type'], data.get('agent_type'))
                self.assertEqual(calls[0]['tool_input'], data['tool_input'])
                self.assertNotIn('tool_use_id', calls[0])

    def test_invalid_decisions_are_silent_including_bare_allow_for_ask_and_plan(self):
        for data, value in [(ASK, {'behavior': 'allow'}), (PLAN, {'behavior': 'allow'}),
                            (ASK, {'behavior': 'allow', 'answers': {}}),
                            (BASH, {'behavior': 'maybe'}), (BASH, {'behavior': 'deny', 'message': 4}),
                            (BASH, {'behavior': 'deny', 'message': 'No', 'interrupt': 1}),
                            (BASH, {'behavior': 'allow', 'updatedInput': {'command': 'different'}}),
                            (BASH, {'behavior': 'allow', 'updatedPermissions': [bridge.mode_permission('acceptEdits')]}),
                            (BASH, {'behavior': 'allow', 'updatedPermissions': ['bad']}),
                            (PLAN, {'behavior': 'allow', 'updatedPermissions': [bridge.mode_permission('bypassPermissions')]}),
                            (BASH, None)]:
            with self.subTest(tool=data['tool_name'], value=value):
                stdout, _ = self.run_hook(data, lambda: {'state': 'answered', 'decision': value})
                self.assertEqual(stdout, '')
        for result in ({}, [], {'state': 'retired'}, {'state': 'done'},
                       {'state': 'answered', 'decision': {'behavior': 'allow'}, 'tool_input': {}},
                       {'state': 'answered', 'answers': {'question': 'yes'}}):
            stdout, _ = self.run_hook(BASH, lambda: result)
            self.assertEqual(stdout, '')

    def test_oversized_plan_keeps_original_in_hook_and_oversized_ask_does_not_register(self):
        data = dict(PLAN, tool_input=dict(PLAN['tool_input'], plan='x' * bridge.MAX_PAYLOAD))
        decision = {'behavior': 'allow', 'updatedPermissions': [bridge.mode_permission('default')]}
        stdout, calls = self.run_hook(data, lambda: {'state': 'answered', 'decision': decision})
        self.assertEqual(json.loads(stdout), output(dict(decision, updatedInput=data['tool_input'])))
        self.assertTrue(calls[0]['truncated'])
        self.assertEqual(len(calls[0]['tool_input']['plan']), 4000)
        data = dict(ASK, tool_input=dict(ASK['tool_input'], metadata='x' * bridge.MAX_PAYLOAD))
        self.assertEqual(self.run_hook(data, Mock()), ('', []))

    def test_old_event_invalid_ask_and_bad_input_do_not_register(self):
        for data in (dict(ASK, hook_event_name='PreToolUse'), dict(ASK, tool_input={'questions': []}),
                     dict(ASK, tool_input={'questions': [{'kind': 'gated'}]}),
                     dict(ASK, tool_input=dict(ASK['tool_input'], gate='extra-control')),
                     dict(BASH, tool_input=[])):
            self.assertEqual(self.run_hook(data, Mock()), ('', []))

    def test_poll_cadence_timeout_and_late_reply(self):
        now = [0]
        def wait(delay):
            self.assertEqual(delay, .5)
            now[0] += delay
        with patch.object(bridge, 'MAX_WAIT', 2):
            stdout, calls = self.run_hook(BASH, lambda: {'state': 'pending'}, wait=wait, clock=lambda: now[0])
            self.assertEqual(stdout, '')
            self.assertEqual(now[0], 2)
            self.assertEqual([c['action'] for c in calls], ['register', 'poll', 'poll', 'poll', 'poll', 'retire'])

        def late():
            now[0] += bridge.MAX_WAIT
            return {'state': 'answered', 'decision': {'behavior': 'allow'}}
        self.assertEqual(self.run_hook(BASH, late, clock=lambda: now[0])[0], '')

    def test_poll_recovers_from_transient_failures_and_resets_its_budget(self):
        now = [0]
        def wait(delay):
            self.assertEqual(delay, .5)
            now[0] += delay

        answered = {'state': 'answered', 'decision': {'behavior': 'allow'}}
        replies = iter([(0, bridge.Transient), (0, bridge.Transient), (2, {'state': 'pending'}),
                        (2, bridge.Transient), (0, answered)])
        def poll():
            duration, reply = next(replies)
            now[0] += duration
            if reply is bridge.Transient:
                raise reply
            return reply

        stdout, calls = self.run_hook(BASH, poll, wait=wait, clock=lambda: now[0])
        self.assertEqual(stdout, json.dumps(output({'behavior': 'allow'})) + '\n')
        self.assertEqual([call['action'] for call in calls], ['register', *['poll'] * 5, 'retire'])

    def test_poll_gives_up_after_stall_budget_without_a_verified_reply(self):
        now = [0]
        def wait(delay):
            now[0] += delay

        poll = Mock(side_effect=bridge.Transient)
        stdout, calls = self.run_hook(BASH, poll, wait=wait, clock=lambda: now[0])
        self.assertEqual(stdout, '')
        self.assertEqual(now[0], bridge.STALL_SECONDS)
        polls = int(bridge.STALL_SECONDS / bridge.POLL_INTERVAL)
        self.assertEqual([call['action'] for call in calls], ['register', *['poll'] * polls, 'retire'])

        def late():
            now[0] += bridge.STALL_SECONDS
            return {'state': 'answered', 'decision': {'behavior': 'allow'}}
        self.assertEqual(self.run_hook(BASH, late, clock=lambda: now[0])[0], '')

    def test_retire_with_an_answer_retries_in_the_stall_budget_and_requires_verified_retirement(self):
        def run(replies, poll):
            now = [0]
            def wait(delay):
                now[0] += delay
            stdout, calls = self.run_hook(BASH, poll, retire=Mock(side_effect=replies), wait=wait, clock=lambda: now[0])
            self.assertEqual([call['action'] for call in calls[:2]], ['register', 'poll'])
            return stdout, len(calls) - 2, now[0]

        answered = lambda: {'state': 'answered', 'decision': {'behavior': 'allow'}}
        lost, allowed = bridge.Transient, json.dumps(output({'behavior': 'allow'})) + '\n'
        self.assertEqual(run([lost, {'state': 'retired'}], answered), (allowed, 2, 0))
        self.assertEqual(run([lost] * 4 + [{'state': 'retired'}], answered), (allowed, 5, 3 * bridge.POLL_INTERVAL))
        self.assertEqual(run([lost, {}], answered), ('', 2, 0))
        self.assertEqual(run([lost, ValueError, {'state': 'retired'}], answered), ('', 2, 0))
        stdout, retires, now = run(itertools.repeat(lost), answered)
        self.assertEqual((stdout, retires), ('', int(bridge.STALL_SECONDS / bridge.POLL_INTERVAL) + 1))
        self.assertLess(now, bridge.STALL_SECONDS)
        # Without an answer nothing depends on it, so Claude does not wait.
        self.assertEqual(run([lost, lost, {'state': 'retired'}], lambda: {'state': 'retired'}), ('', 2, 0))

    def test_register_poll_and_retire_errors_fail_silently(self):
        for reply in (None, [], {}, {'id': 'wrong'}, {'id': IDENTIFIER, 'nonce': 'wrong'}):
            request = Mock(return_value=reply)
            self.assertIsNone(bridge.hook(BASH, request))
            self.assertFalse(any(call.args[0]['action'] == 'poll' for call in request.call_args_list))
        register = Mock(side_effect=bridge.Transient)
        self.assertIsNone(bridge.hook(BASH, register))
        register.assert_called_once()
        for error in (TimeoutError, KeyboardInterrupt, ConnectionRefusedError):
            self.assertEqual(self.run_hook(BASH, Mock(side_effect=error))[0], '')
            self.assertEqual(self.run_hook(BASH, lambda: {'state': 'answered', 'decision': {'behavior': 'allow'}},
                                           retire=Mock(side_effect=error))[0], '')
        self.assertEqual(self.run_hook(BASH, lambda: {'state': 'answered', 'decision': {'behavior': 'allow'}},
                                       retire=lambda: {})[0], '')

    def test_verify_owner_registry_and_socket_without_keyboard_focus(self):
        entry = dict(ENTRY, registry='/isolated/registry.json')
        registry = {'pid': 123, 'sessionId': ENTRY['thread']}
        with patch.object(agents, 'process_start', return_value='start-1'), \
                patch.object(Path, 'read_text', side_effect=lambda *args: json.dumps(registry)), \
                patch.object(bridge.procinfo, 'comm', return_value='claude'), \
                patch.object(bridge.procinfo, 'parent', return_value=100), \
                patch.object(bridge.subprocess, 'run', return_value=Mock(stdout=f'100\t{SOCKET}\n')) as run:
            self.assertEqual(bridge.verify_entry(entry), SOCKET)
            self.assertEqual(run.call_args.args[0][-1], '#{pane_pid}\t#{socket_path}')
            registry['sessionId'] = 'other'
            with self.assertRaises(bridge.Conflict):
                bridge.verify_entry(entry)
            registry['sessionId'] = ENTRY['thread']
            unread = dict(entry, pending_conversation=True, registry_unreadable=True)
            for changed in (dict(entry, process_start='old'), dict(entry, pending_conversation=True),
                            dict(unread, process_start='old')):
                with self.assertRaises(bridge.Conflict):
                    bridge.verify_entry(changed)
            # B1682: Claude rewrites the registry in place, so half a file proves nothing about the chat.
            with self.assertRaises(bridge.LookupFailed):
                bridge.verify_entry(unread)
            with patch.object(Path, 'read_text', return_value='{"pid": 12'), self.assertRaises(bridge.LookupFailed):
                bridge.verify_entry(entry)

    def test_hook_process_must_be_live_descendant(self):
        with patch.object(agents, 'process_start', return_value='child-start'), \
                patch.object(bridge.procinfo, 'stat_fields', return_value=['S', *['0'] * 18, 'child-start']), \
                patch.object(bridge.procinfo, 'stat_exists', return_value=True), \
                patch.object(bridge.procinfo, 'parent', side_effect=lambda pid: {456: 124, 124: 123, 123: 1}[pid]):
            self.assertEqual(bridge.hook_process(456, 123), 'child-start')
            with self.assertRaises(ValueError):
                bridge.hook_process(456, 100)


class RouteTests(unittest.TestCase):
    setUp = StoreTests.setUp
    registration = StoreTests.registration
    register = StoreTests.register
    settle_hooks = StoreTests.settle_hooks
    answer = StoreTests.answer

    def post(self, path, body, address='127.0.0.1', *, entry=ENTRY, omit_thread=False, **headers):
        fields = {'session': entry['id']}
        if not omit_thread:
            fields['thread'] = entry['thread']
        value = handler(path, dict(fields, **body))
        value.client_address = (address, 1234)
        value.headers.update(headers)
        with patch.object(bridge, 'enabled', return_value=True), patch.object(bridge, 'pending', self.store), \
                patch.object(server, 'sessions', return_value=[entry]), patch.object(bridge, 'verify_entry', return_value=SOCKET):
            value.do_POST()
        return value.send_response.call_args.args[0], json.loads(value.wfile.getvalue())

    def test_browser_auth_and_write_checks_precede_bridge(self):
        handle = self.register()
        answer = dict(handle, choice='allow', requestId='once')
        value = handler(bridge.ANSWER_PATH, answer)
        value.deny.return_value = True
        with patch.object(bridge, 'serve') as serve:
            value.do_POST()
        serve.assert_not_called()
        for headers in [{'Origin': 'https://evil.test'}, {'X-Codex-Mobile': '0'}]:
            self.assertEqual(self.post(bridge.ANSWER_PATH, answer, **headers)[0], 403)
        self.assertEqual(self.post(bridge.ANSWER_PATH, dict(answer, thread='other'))[0], 409)
        self.assertEqual(self.post(bridge.ANSWER_PATH, answer)[0], 200)
        self.assertEqual(self.post(bridge.ANSWER_PATH, answer)[0], 200)
        self.assertEqual(self.post(bridge.ANSWER_PATH, dict(answer, requestId='again'))[0], 409)
        self.assertEqual(self.post(bridge.ANSWER_PATH, dict(answer, nonce={}))[0], 400)

    def test_old_answers_and_terminal_handoffs_refuse_without_consuming_any_kind(self):
        reload = {'error': 'Tether was updated. Reload this page, then answer again.'}
        ask_answers = {question['question']: question['options'][0]['label'] for question in ASK['tool_input']['questions']}
        cases = (
            (ASK, ask_answers, dict(choice='answer', answers=ask_answers)),
            (PLAN, {'Reload this page to answer this request.': 'Approve'}, dict(choice='approve:auto')),
            (BASH, {'Reload this page to answer this request.': 'Yes'}, dict(choice='allow')),
        )
        for prompt, old_answers, new_answer in cases:
            with self.subTest(tool=prompt['tool_name']):
                handle = self.register(prompt)
                epoch = self.store.epoch(ENTRY['id'])
                before = self.store.attention(ENTRY)
                for answers in (old_answers, None):
                    with self.subTest(terminal=answers is None):
                        self.assertEqual(self.post(bridge.ANSWER_PATH, dict(handle, answers=answers, requestId='once'),
                                                   omit_thread=True), (400, reload))
                        self.assertEqual(self.store.poll(ENTRY, handle), {'state': 'pending'})
                        self.assertEqual(self.store.attention(ENTRY), before)
                        self.assertEqual(self.store.epoch(ENTRY['id']), epoch)
                self.assertEqual(self.post(bridge.ANSWER_PATH, dict(handle, answers=old_answers)), (400, reload))
                self.assertEqual(self.post(bridge.ANSWER_PATH, dict(handle, requestId='once', **new_answer)),
                                 (200, {'status': 'submitted'}))
                self.assertEqual(self.store.poll(ENTRY, handle)['state'], 'answered')
                self.store.retire(ENTRY, handle)
                self.settle_hooks(ENTRY)

    def signed_post(self, body, *, address='127.0.0.1', raw=None, signed=None, mac=None, cookie=None, choose=None):
        raw = claude_hooks.canonical_input(body) if raw is None else raw
        request_key, _ = auth.hook_keys(SECRET)
        value = handler(bridge.HOOK_PATH)
        value.client_address = (address, 1234)
        value.rfile = io.BytesIO(raw)
        value.headers = {'Content-Length': str(len(raw))}
        if mac != 'omit':
            value.headers['X-Tether-Hook-Mac'] = mac or hmac.digest(request_key, signed if signed is not None else raw, 'sha256').hex()
        if cookie:
            value.headers.update(Cookie=cookie, Origin='https://phone.test', Host='phone.test', **{'X-Codex-Mobile': '1'})
        with patch.object(auth, 'TOKEN_FILE', Mock(read_text=Mock(return_value=SECRET))), \
                own_time(auth, time=lambda: self.now), \
                patch.object(bridge, 'enabled', return_value=True), patch.object(bridge, 'pending', self.store), \
                patch.object(server, 'choose', side_effect=choose, return_value=ENTRY), \
                patch.object(bridge, 'verify_entry', return_value=SOCKET):
            value.do_POST()
        value.deny.assert_not_called()
        return value.send_response.call_args.args[0], json.loads(value.wfile.getvalue())

    def test_hook_auth_refuses_wrong_missing_stale_nonlocal_browser_and_tampered_requests(self):
        data = dict(self.registration(), action='register', challenge='A' * 32, ts=self.now)
        cookie = auth.COOKIE + '=' + auth.session_value(SECRET)
        for bad in ({'mac': '0' * 64}, {'mac': 'omit'}, {'address': '192.0.2.10'}, {'mac': 'omit', 'cookie': cookie},
                    {'raw': claude_hooks.canonical_input(dict(data, socket='wrong')),
                     'signed': claude_hooks.canonical_input(data)}):
            with self.subTest(bad=bad.keys()):
                self.assertEqual(self.signed_post(data, **bad), (403, {}))
        for stamp in (self.now - 31, self.now + 31, True, str(self.now), None):
            with self.subTest(stamp=stamp):
                self.assertEqual(self.signed_post(dict(data, ts=stamp)), (403, {}))
        self.assertEqual(self.signed_post(data, raw=b'{'), (403, {}))
        self.assertIsNone(self.store.attention(ENTRY))

    def test_hook_auth_accepts_valid_mac_without_browser_headers_and_checks_socket(self):
        data = dict(self.registration(), action='register', challenge='A' * 32, ts=self.now - 30)
        self.assertEqual(self.signed_post(dict(data, socket='wrong', challenge='B' * 32))[0], 409)
        self.assertEqual(self.signed_post(dict(data, challenge='bad'))[0], 403)
        status, result = self.signed_post(data)
        self.assertEqual(status, 200)
        mac = result.pop('mac')
        _, reply_key = auth.hook_keys(SECRET)
        self.assertEqual(mac, bridge.reply_mac(reply_key, data['challenge'], 'register', result))

    def test_a_failed_lookup_is_temporary_and_changes_nothing_while_a_refusal_is_final(self):
        handle = self.register()
        challenges = (f'{number:032d}' for number in itertools.count())
        def ask(action, choose=None, **changes):
            body = dict(handle, session=ENTRY['id'], action=action, challenge=next(challenges), ts=self.now)
            status, result = self.signed_post(dict(body, **changes), choose=choose)
            return status, result.get('state')

        temporary = (subprocess.TimeoutExpired('ps', 5), subprocess.CalledProcessError(1, 'ps'),
                     BlockingIOError('fork'), bridge.LookupFailed())
        final = (ValueError('That session has ended.'), bridge.Conflict(), RuntimeError(), KeyError('registry'),
                 FileNotFoundError(), ProcessLookupError())
        for action in ('poll', 'retire'):
            for errors, expected in ((temporary, {503}), (final, {400, 409})):
                for error in errors:
                    with self.subTest(action=action, error=error), \
                            (self.assertLogs(bridge.LOG, 'WARNING') if errors is temporary else contextlib.nullcontext()):
                        status, state = ask(action, error)
                        self.assertIn(status, expected)
                        self.assertIsNone(state)
        # With a thread, the read under the send lock fails first (B1796). Without one, the bridge's own lookup fails.
        for named, logs in (({'thread': ENTRY['thread']}, contextlib.nullcontext()),
                            ({}, self.assertLogs(bridge.LOG, 'WARNING'))):
            with self.subTest(named=named), logs, patch.object(server, 'choose', side_effect=temporary[0]), \
                    patch.object(bridge, 'enabled', return_value=True), patch.object(bridge, 'pending', self.store):
                value = handler(bridge.ANSWER_PATH, dict(handle, session=ENTRY['id'], choice='allow',
                                                         requestId='tap', **named))
                value.do_POST()
                self.assertEqual(value.send_response.call_args.args[0], 503)
                self.assertIn(b'Try again.', value.wfile.getvalue())
                self.assertNotIn(b'delivery', value.wfile.getvalue())
        self.assertEqual(ask('poll'), (200, 'pending'))
        self.assertEqual(ask('poll', nonce='foreign-nonce-1234567890-abcdefg')[0], 409)
        self.answer(handle, 'allow')
        self.assertEqual(ask('poll'), (200, 'answered'))
        self.assertEqual(ask('retire'), (200, 'retired'))

    def test_challenge_cache_refuses_reuse_and_full_cache_until_window_and_skew_expires(self):
        first = dict(self.registration(), action='register', challenge='A' * 32, ts=self.now + auth.HOOK_WINDOW)
        second = dict(self.registration(), action='register', challenge='B' * 32, ts=self.now)
        with patch.object(auth, 'MAX_HOOK_CHALLENGES', 1), own_time(auth, monotonic=lambda: self.now):
            self.assertEqual(self.signed_post(first)[0], 200)
            self.assertEqual(self.signed_post(first), (403, {}))
            self.assertEqual(self.signed_post(second), (403, {}))
            self.now += 2 * auth.HOOK_WINDOW
            self.assertEqual(self.signed_post(first), (403, {}))
            self.assertEqual(self.signed_post(dict(second, ts=self.now)), (403, {}))
            self.now += 1
            self.assertEqual(self.signed_post(first), (403, {}))
            self.assertEqual(self.signed_post(dict(second, ts=self.now))[0], 200)

    def test_blocked_dialog_and_key_do_not_hold_the_other_panes_hook_lease(self):
        import claude_dialog
        fixture_root = Path(claude_dialog.__file__).with_name('fixtures')
        frame = (fixture_root / 'claude_dialog_mcp.ansi').read_text()
        dialog = claude_dialog.parse(frame)
        rows = claude_dialog._items(dialog)
        target = next(i for i, row in enumerate(rows) if not row['selected'])
        approval = (fixture_root / 'claude_2.1.337_screen_keys/approval-bash-120.ansi').read_text()
        act = claude_dialog.act
        pane_b = dict(ENTRY, id='%10', thread='pane-b')
        pane_a = dict(ENTRY, id='%11', thread='pane-a')
        for path, screen, fields in (
                ('/mobile/api/dialog', frame, {'title': dialog['title'], 'action': 'row', 'row': target, 'label': rows[target]['text']}),
                ('/mobile/api/key', approval, {'key': 'Enter'})):
            with self.subTest(path=path):
                waiting = self.register(entry=pane_b)
                body = self.registration(entry=pane_a)
                epoch = self.store.epoch(pane_a['id'])
                entered, release = threading.Event(), threading.Event()

                def tmux(argv, **_):
                    self.assertEqual(argv[1], 'send-keys')
                    entered.set()
                    release.wait()
                    raise subprocess.CalledProcessError(1, argv)

                with patch.object(server, 'verify'), patch.object(terminal_input, 'capture', return_value=screen), \
                        patch.object(claude_dialog, 'capture', return_value=screen), \
                        patch.object(claude_dialog, 'act', side_effect=lambda entry, body, **kw: act(entry, body, run=tmux, **kw)), \
                        patch.object(server.subprocess, 'run', side_effect=tmux), ThreadPoolExecutor(max_workers=1) as pool:
                    _, binding = terminal_input.screen_key_prompt(pane_a, screen)
                    fields = dict(fields, screenPrompt=binding['screenPrompt'])
                    write = pool.submit(self.post, path, dict(fields, holdEpoch=epoch), entry=pane_a)
                    write.add_done_callback(lambda _: entered.set())
                    try:
                        entered.wait()
                        self.assertFalse(write.done(), 'the route returned before the fake tmux write')
                        self.now += bridge.LEASE_SECONDS - 1
                        # Test the lock directly so a regression fails instead of deadlocking the poll.
                        self.assertTrue(self.store.lock.acquire(blocking=False), 'the write held the shared hook lock')
                        self.store.lock.release()
                        self.assertEqual(self.store.poll(pane_b, waiting), {'state': 'pending'})
                        with self.assertRaises(bridge.Conflict):
                            self.store.register(pane_a, body)
                        self.now += 2
                        self.assertEqual(self.store.poll(pane_b, waiting), {'state': 'pending'})
                    finally:
                        release.set()
                    self.assertEqual(write.result()[0], 503)
                self.store.retire(pane_b, waiting)
                new = self.store.register(pane_a, body)
                self.store.retire(pane_a, new)
                self.settle_hooks(pane_a, pane_b)

    def test_old_hello_route_is_gone(self):
        value = handler('/mobile/api/hook-hello?challenge=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA', method='GET')
        value.do_GET()
        self.assertEqual(value.send_response.call_args.args[0], 404)

    def test_legacy_query_uses_shared_chat_payload_for_poll_and_stream(self):
        card = {'state': 'Input needed', 'attention': {'askBridge': {'id': 'fixture'}}}
        for transport in ('chat', 'stream'):
            with self.subTest(transport=transport):
                value = handler(f'/mobile/api/{transport}?session=%259&legacy=1', method='GET')
                if transport == 'stream':
                    value.wfile = Mock()
                    value.wfile.write.side_effect = [None, BrokenPipeError()]
                with patch.object(server, 'choose', return_value=ENTRY), \
                        patch.object(server, 'capture', return_value=''), \
                        patch.object(server, 'change_signature', return_value=()), \
                        patch.object(server, 'chat_payload', return_value=card) as chat:
                    value.do_GET()
                chat.assert_called_once()
                self.assertNotIn('legacy', chat.call_args.kwargs)

    def test_bridge_route_accepts_payload_above_old_http_limit(self):
        data = self.registration(dict(PLAN, tool_input={'plan': 'x' * (80 * 1024)}))
        self.assertEqual(self.signed_post(dict(data, action='register', challenge='A' * 32, ts=self.now))[0], 200)

    def test_deny_and_revise_with_message_are_bad_requests(self):
        for prompt, choice in ((BASH, 'deny'), (PLAN, 'revise')):
            handle = self.register(prompt)
            answer = dict(handle, choice=choice, requestId='change')
            self.assertEqual(self.post(bridge.ANSWER_PATH, dict(answer, message=None))[0], 400)
            self.assertEqual(self.post(bridge.ANSWER_PATH, answer), (200, {'status': 'submitted'}))

    def test_pending_main_blocks_all_screen_routes(self):
        self.register()
        requests = self.screen_requests()
        for path, body, _ in requests:
            with self.subTest(path=path, body=body):
                self.assertEqual(self.post('/mobile/api/' + path, body),
                                 (409, {'error': 'Answer on the Tether card or in the terminal.', 'hold': True}))

    @staticmethod
    def screen_requests():
        return [
            ('key', {'key': 'Enter'}, 'run'),
            ('key', {'key': 'Escape', 'stop': True}, 'stop_turn'),
            ('key', {'key': '1', 'card': True, 'screenPrompt': 'card'}, 'card_key'),
            ('approval', {'approval': 'visible', 'choice': 1}, 'respond_approval'),
            ('menu', {'choice': 2, 'revision': 'a' * 64, 'answer': 'Custom'}, 'menu_choose'),
            ('pick', {'row': 1, 'then': 'Space', 'screenPrompt': 'picker'}, 'picker_choose'),
            ('dialog', {'action': 'key', 'key': 'Enter', 'screenPrompt': 'dialog'}, 'act'),
            ('type', {'text': 'a code', 'enter': True, 'login_url': 'https://claude.example/code'}, 'type_text'),
        ]

    def test_screen_writes_refuse_stale_or_missing_epoch_after_answer_and_retire(self):
        import claude_dialog
        methods = {
            'run': server.subprocess, 'stop_turn': terminal_input, 'act': claude_dialog,
        }
        stale = (409, {'error': str(bridge.HoldEpochChanged()), 'hold': True})
        approval = {'state': 'Approval', 'approval': {'id': 'visible', 'actionable': True}}
        with patch.object(server, 'live_status', return_value=approval), \
                patch.object(bridge, 'pending', self.store), patch.object(server, 'verify'), \
                patch.object(server, 'task_user_delivery'), patch.object(server.delegate, 'source_title'):
            # Bridge off and no hold yet: the status is the plain read, as on installs without the bridge.
            with patch.object(bridge, 'enabled', return_value=False):
                self.assertEqual(server.read_screen_status(ENTRY), approval)
                server.live_status.assert_called_with(ENTRY)
        with patch.object(server, 'live_status', return_value=approval), \
                patch.object(bridge, 'pending', self.store), patch.object(server, 'verify'), \
                patch.object(bridge, 'enabled', return_value=True), \
                patch.object(server, 'verify_screen_key'), \
                patch.object(server, 'task_user_delivery'), patch.object(server.delegate, 'source_title'):
            before = server.read_screen_status(ENTRY)['holdEpoch']
            signature = server.change_signature(ENTRY)
            with patch.object(server.subprocess, 'run') as run:
                self.assertEqual(self.post('/mobile/api/key', {'key': 'Enter', 'holdEpoch': before})[0], 200)
                run.assert_called_once()
            main = self.register()
            self.assertNotEqual(server.change_signature(ENTRY), signature)
            self.assertEqual(self.post(bridge.ANSWER_PATH, dict(main, requestId='allow', choice='allow'))[0], 200)
            answered = server.read_screen_status(ENTRY)['holdEpoch']
            self.assertNotEqual(answered, before)
            self.assertEqual(self.post('/mobile/api/key', {'key': 'Enter', 'holdEpoch': answered})[0], 409)
            self.store.retire(ENTRY, main)
            self.settle_hooks(ENTRY)
            fresh = server.read_screen_status(ENTRY)['holdEpoch']
            self.assertNotEqual(fresh, answered)
            for path, body, target in self.screen_requests():
                with self.subTest(path=path, body=body), patch.object(methods.get(target, server), target) as write:
                    write.return_value = {} if target == 'stop_turn' else None
                    route = '/mobile/api/' + path
                    self.assertEqual(self.post(route, dict(body, holdEpoch=before)), stale)
                    self.assertEqual(self.post(route, dict(body, holdEpoch=answered)), stale)
                    self.assertEqual(self.post(route, body),
                                     (409, {'error': str(bridge.HoldEpochChanged(missing=True)), 'hold': True}))
                    write.assert_not_called()
                    self.assertEqual(self.post(route, dict(body, holdEpoch=fresh))[0], 200)
                    write.assert_called_once()
            with patch.object(server.subprocess, 'run') as run:
                for epoch in (None, bridge.Pending().epoch(ENTRY['id'])):
                    self.assertEqual(self.post('/mobile/api/key', {'key': 'Enter', 'holdEpoch': epoch}), stale)
                run.assert_not_called()

    def test_hold_epoch_tracks_handoff_and_expiry_but_not_subagent_records(self):
        epoch = lambda: self.store.epoch(ENTRY['id'])
        start = epoch()
        child = self.register(fixture('subagent-bash'))
        self.assertEqual(epoch(), start)
        with patch.object(server, 'picker_choose') as picker:
            row = {'row': 0, 'then': 'Space', 'holdEpoch': start, 'revision': 'a' * 64, 'ticked': False}
            self.assertEqual(self.post('/mobile/api/pick', row)[0], 200)
            picker.assert_called_once()
        self.store.retire(ENTRY, child)
        self.assertEqual(epoch(), start)
        for exit_hold in ('handoff', 'lease', 'deadline', 'dead'):
            with self.subTest(exit_hold=exit_hold):
                prior = epoch()
                main = self.register()
                registered = epoch()
                self.assertNotEqual(registered, prior)
                if exit_hold == 'handoff':
                    self.assertEqual(self.post(bridge.ANSWER_PATH, dict(main, requestId='handoff', choice='handoff'))[0], 200)
                elif exit_hold in ('lease', 'deadline'):
                    self.now += bridge.LEASE_SECONDS if exit_hold == 'lease' else bridge.MAX_WAIT
                    self.store.attention(ENTRY)
                if exit_hold != 'deadline':
                    self.assertEqual(epoch(), registered)
                    with patch.object(server.subprocess, 'run') as run:
                        self.assertEqual(self.post('/mobile/api/key', {'key': 'Enter', 'holdEpoch': registered})[0], 409)
                        run.assert_not_called()
                    self.settle_hooks(ENTRY)
                self.assertNotEqual(epoch(), registered)
                self.assertEqual(self.post('/mobile/api/key', {'key': 'Enter', 'holdEpoch': prior})[0], 409)

    def test_status_does_not_pair_a_new_epoch_with_an_older_capture(self):
        before = self.store.epoch(ENTRY['id'])

        def capture_and_hold(*_, **__):
            main = self.register()
            self.store.retire(ENTRY, main)
            self.settle_hooks(ENTRY)
            return ''

        with patch.object(bridge, 'enabled', return_value=True), patch.object(bridge, 'pending', self.store), \
                patch.object(terminal_input, 'capture', side_effect=capture_and_hold), \
                patch.object(terminal_input, 'login_capture', return_value=''), \
                patch.object(terminal_input, 'login_progress', return_value=None), \
                patch.object(terminal_input, '_live_status', return_value={'state': 'Idle', 'approval': None}):
            self.assertEqual(server.read_screen_status(ENTRY)['holdEpoch'], before)
        self.assertNotEqual(self.store.epoch(ENTRY['id']), before)

    def test_helper_and_prompt_action_use_the_submitted_epoch(self):
        old = self.store.epoch(ENTRY['id'])
        self.store.retire(ENTRY, self.register())
        self.settle_hooks(ENTRY)
        fresh = self.store.epoch(ENTRY['id'])
        tree = Mock(fields={ENTRY['id']: {}}, bound=Mock(return_value=ENTRY))
        panel = dict(promptId='panel', expectedRevision='revision', actionId='close', requestId='request')
        helper = dict(pane=ENTRY['id'], digest='a' * 64, choice=1)
        with patch.object(server, 'live_task_tree', return_value=tree), \
                patch.object(server.task_tree_answer, 'answer', return_value={'ok': True}) as answer, \
                patch.object(server.prompt_actions, 'ledger', server.prompt_actions.Ledger()), \
                patch.object(terminal_input, 'verify') as verify, \
                patch.object(server.prompt_actions, 'read', return_value=None):
            for path, body in [('task-tree/answer', helper), ('prompt-action', panel)]:
                status, payload = self.post('/mobile/api/' + path, dict(body, holdEpoch=old))
                self.assertEqual((status, payload['error']), (409, str(bridge.HoldEpochChanged())))
                self.assertIs(payload.get('hold'), True)
            answer.assert_not_called()
            verify.assert_not_called()
            self.assertEqual(self.post('/mobile/api/task-tree/answer', dict(helper, holdEpoch=fresh))[0], 200)
            status, payload = self.post('/mobile/api/prompt-action', dict(panel, requestId='fresh', holdEpoch=fresh))
            self.assertEqual(status, 409)
            self.assertNotIn('hold', payload)
            answer.assert_called_once()
            verify.assert_called_once()

    def test_pending_main_allows_plain_chat(self):
        self.register()
        with patch.object(server, 'send_text', return_value='sent') as send:
            self.assertEqual(self.post('/mobile/api/message', {'message': 'Plain message.'})[0], 200)
            send.assert_called_once_with(ENTRY, 'Plain message.', user=True)

    def test_message_with_an_operation_id_checks_the_live_epoch(self):
        """The pane list carries no epoch, so a current epoch was refused as a changed tab (B1657)."""
        self.addCleanup(server.write_auth.reset_state)
        old = self.store.epoch(ENTRY['id'])
        self.store.hold_counts[ENTRY['id']] = 7
        fresh = self.store.epoch(ENTRY['id'])
        with patch.object(server, 'send_text', return_value='submitted') as send:
            status, payload = self.post('/mobile/api/message', {'message': 'Hi.', 'op_id': 'epoch-old', 'holdEpoch': old})
            self.assertEqual((status, payload.get('stale')), (409, True))
            send.assert_not_called()
            status, payload = self.post('/mobile/api/message', {'message': 'Hi.', 'op_id': 'epoch-new', 'holdEpoch': fresh})
            self.assertEqual((status, payload.get('delivery')), (200, 'submitted'))
            send.assert_called_once()

    def test_pending_bridge_does_not_intercept_interactive_terminal_websocket(self):
        self.register()
        value = handler('/terminal/live/?arg=%259', method='GET')
        value.headers.update(Connection='upgrade', Upgrade='websocket')
        value.pipe_upstream = Mock()
        with patch.object(bridge, 'enabled', return_value=True), patch.object(bridge, 'pending', self.store), \
                patch.object(bridge, 'screen_reply') as screen_reply, \
                patch.object(server.socket, 'create_connection') as upstream:
            value.do_GET()
        screen_reply.assert_not_called()
        socket, headers = value.pipe_upstream.call_args.args
        self.assertIs(socket, upstream.return_value)
        self.assertIn('Upgrade: websocket', headers)


class HttpRoundtripTests(unittest.TestCase):
    setUp = StoreTests.setUp

    def test_failed_lookups_and_a_cut_poll_keep_the_decision_and_a_replay_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            token = home / 'token'
            token.write_text('isolated-test-token')
            state = home / 'install.json'
            store = bridge.Pending(clock=lambda: self.now, monotonic=lambda: self.now,
                                   lifecycle=lambda entry: ([], 0, self.now))
            ready = threading.Event()
            entry = dict(ENTRY, owner_pid=os.getpid())
            hook_posts, answered = [], []
            lookups, hook_action = {'poll': 2, 'retire': 2}, threading.local()

            def choose(*_, **__):
                action = getattr(hook_action, 'value', None)
                if lookups.get(action):
                    lookups[action] -= 1
                    raise subprocess.TimeoutExpired('ps', 5)  # B1682
                return entry

            class QuietHandler(server.Handler):
                def log_message(self, *_):
                    pass

                def do_POST(self):
                    if self.path == bridge.HOOK_PATH:
                        raw = self.rfile.read(int(self.headers['Content-Length']))
                        hook_posts.append((self.headers, raw))
                        source = self.rfile
                        self.rfile = io.BytesIO(raw)
                        hook_action.value = json.loads(raw)['action']
                        try:
                            super().do_POST()
                        finally:
                            self.rfile = source
                            hook_action.value = None
                        return
                    super().do_POST()

                def respond(self, status, body, *args, **kwargs):
                    if self.path == bridge.HOOK_PATH and body.get('state') == 'answered':
                        answered.append(body['decision'])
                        if len(answered) == 1:
                            raw = claude_hooks.canonical_input(body)
                            self.send_response(200)
                            self.send_header('Content-Length', str(len(raw)))
                            self.end_headers()
                            self.wfile.write(raw[:len(raw) // 2])
                            self.close_connection = True
                            return
                    super().respond(status, body, *args, **kwargs)

            with ThreadingHTTPServer(('127.0.0.1', 0), QuietHandler) as httpd:
                state.write_text(json.dumps({'options': {'ask_bridge': True, 'hooks': False, 'port': httpd.server_port}}))
                env = dict(os.environ, MOBILE_TMUX_HOME=folder, MOBILE_TMUX_CONFIG=folder,
                           MOBILE_TMUX_PORT=str(httpd.server_port), TETHER_INSTALL_STATE=str(state),
                           TMUX_PANE=entry['id'], TMUX=SOCKET + ',0,0')
                worker = threading.Thread(target=httpd.serve_forever, kwargs={'poll_interval': .01})
                register = store.register

                def signal_registration(*args):
                    handle = register(*args)
                    ready.set()
                    return handle

                def files():
                    return {p.name: p.read_bytes() for p in home.iterdir()}

                before = files()
                with patch.object(bridge, 'pending', store), patch.object(bridge, 'enabled', return_value=True), \
                        patch.object(server, 'choose', side_effect=choose), patch.object(bridge, 'verify_entry', return_value=SOCKET), \
                        patch.object(auth, 'TOKEN_FILE', token), patch.object(auth, 'MODE', 'token'), \
                        patch.object(server.caller_pane, 'locate', return_value=None), \
                        patch.object(store, 'register', side_effect=signal_registration):
                    worker.start()
                    try:
                        with subprocess.Popen([sys.executable, bridge.__file__], stdin=subprocess.PIPE,
                                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env) as process:
                            try:
                                process.stdin.write(json.dumps(BASH))
                                process.stdin.close()
                                process.stdin = None
                                while not ready.wait(.02) and process.poll() is None:
                                    pass
                                self.assertTrue(ready.is_set(), f'hook exited without registering (code {process.returncode})')
                                card = store.attention(entry)
                                self.assertIsNotNone(card)
                                conn = HTTPConnection('127.0.0.1', httpd.server_port, timeout=3)
                                try:
                                    url = f'http://127.0.0.1:{httpd.server_port}'
                                    conn.request('POST', bridge.ANSWER_PATH, json.dumps(dict(
                                        session=ENTRY['id'], id=card['id'], nonce=card['nonce'],
                                        choice='allow:0', requestId='http-tap')), headers={
                                        'Origin': url, 'X-Codex-Mobile': '1',
                                        'Cookie': auth.COOKIE + '=' + auth.session_value()})
                                    response = conn.getresponse()
                                    self.assertEqual(response.status, 200)
                                    self.assertEqual(json.loads(response.read()), {'status': 'submitted'})
                                finally:
                                    conn.close()
                                stdout, stderr = process.communicate()
                                self.assertEqual((process.returncode, stderr), (0, ''))
                                self.assertEqual(json.loads(stdout), output({'behavior': 'allow',
                                                                             'updatedPermissions': BASH['permission_suggestions']}))
                                self.alive.return_value = False
                                store.attention(entry)
                                self.assertEqual(store.records[card['id']]['state'], 'closing')  # Claude may not have redrawn yet
                                self.now += bridge.SETTLE_SECONDS
                                store.attention(entry)
                                self.assertEqual(store.records[card['id']]['state'], 'retired')
                                self.assertEqual(lookups, {'poll': 0, 'retire': 0})
                                self.assertEqual(len(answered), 2)
                                self.assertEqual(*answered)
                                self.assertGreaterEqual(len(hook_posts), 4)
                                polls = [(headers, raw, json.loads(raw)) for headers, raw in hook_posts
                                         if json.loads(raw)['action'] == 'poll'][-2:]
                                self.assertNotEqual(polls[0][2]['challenge'], polls[1][2]['challenge'])
                                self.assertLess(polls[0][2]['ts'], polls[1][2]['ts'])
                                conn = HTTPConnection('127.0.0.1', httpd.server_port, timeout=3)
                                try:
                                    headers, raw, _ = polls[0]
                                    conn.request('POST', bridge.HOOK_PATH, raw, dict(headers))
                                    replay = conn.getresponse()
                                    self.assertEqual((replay.status, json.loads(replay.read())), (403, {}))
                                finally:
                                    conn.close()
                                for headers, _ in hook_posts:
                                    self.assertIn('X-Tether-Hook-Mac', headers)
                                    for unused in ('Cookie', 'Origin', 'X-Codex-Mobile', 'X-Tether-Hook'):
                                        self.assertNotIn(unused, headers)
                                self.assertEqual(files(), before)
                            finally:
                                if process.poll() is None:
                                    process.kill()
                    finally:
                        httpd.shutdown()
                        worker.join()


if __name__ == '__main__':
    unittest.main()

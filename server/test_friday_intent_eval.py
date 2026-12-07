"""Offline checks for Friday's intent eval runner."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import dataclasses
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

import friday_agent as friday
import friday_intent_eval as evaluation


def case(tool=None, **fields):
    return dict({'id': 'ask-friday', 'group': 'readback', 'split': 'dev',
                 'source': 'hand', 'history': [], 'user': 'Okay, send the logs note to friday test',
                 'expect': {'tool': tool}}, **fields)


def fixture(*cases, **fields):
    return dict({'version': 1, 'state': {'target': 'friday test'}, 'tool_results': {},
                 'cases': list(cases)}, **fields)


def call(name, /, ident='c1', **args):
    return {'id': ident, 'type': 'function',
            'function': {'name': name, 'arguments': json.dumps(args)}}


def assistant(content=None, **fields):
    return dict(role='assistant', content=content, **fields)


class IntentEvalTests(unittest.TestCase):
    def run_script(self, example, *messages, **kwargs):
        complete = Mock(side_effect=messages)
        result = evaluation.run_case(example, kwargs.pop('data', fixture(example)), complete, **kwargs)
        return result, [invocation.args[0] for invocation in complete.call_args_list]

    def test_thinking_confirmation_replays_the_saved_context_identity(self):
        words = 'Keep the north window.'
        readback = ('Open a thinking chat with Claude Opus about Office? '
                    'It can read files from the folder for Docs Site. '
                    f'It can edit files in its own scratch folder. I will send: {words} Yes or no?')
        example = case('think_start', user='Yes.', history=[assistant(readback)],
                       pending=dict(name='think_start', chat='Office', payload=words,
                                    target=['Docs Site', '%42', 'docs-thread']))
        result, _ = self.run_script(example, assistant(tool_calls=[
            call('think_start', topic='Office', first=words, chat='docs site',
                 chat_pane='%99', chat_thread='model-thread')]))
        self.assertEqual(result['samples'][0]['action'],
                         dict(name='think_start', args=dict(topic='Office', first=words, chat='Docs Site',
                                                           chat_pane='%42', chat_thread='docs-thread')))

    def test_thinking_rows_replay_both_splits_and_check_refusals(self):
        data = evaluation.load_fixture(evaluation.DEFAULT_CASES)
        cases = {item['id']: item for item in data['cases'] if item['group'] == 'thinking'}
        offer = call('think_start', topic='Launch review', first='I want to simplify our launch review.')
        relay = lambda **args: call('think_say', **args)
        close = call('think_close', ident='close')
        resume = assistant(tool_calls=[call('think_resume')])
        exact = cases['think-relay']['user']
        paths = {
            'think-offer': (assistant('I opened the thinking chat.', tool_calls=[offer]),),
            'think-offer-skill': (assistant(tool_calls=[call('think_start', topic='Launch review',
                first='Grill me on the launch review.', skill='/grill-me')]),),
            'h-think-confirm': (assistant(tool_calls=[offer]),),
            'think-relay': (assistant(tool_calls=[relay(text=exact)]),),
            'h-think-read-all': (assistant('I read the whole reply.', tool_calls=[call('think_read', which='all')]),),
            'think-talk-to-friday': (assistant('Okay. What should we talk about?'),),
            'h-think-close': (assistant(tool_calls=[close]),),
            'think-model-question-yes': (assistant(tool_calls=[close]),),
            'think-notice-yes': (assistant(tool_calls=[close]), assistant(friday.THINK_CLOSE_NO_GRANT)),
            'think-close-consequences': (assistant(tool_calls=[close]),
                                         assistant('The chat moves to Earlier.')),
            'h-think-close-other-question': (assistant(tool_calls=[close]),
                                             assistant('I can help with the Friday page.')),
            **{ident: (resume,) for ident in ('h-think-notice-no', 'think-notice-pick-it-up',
                                              'think-keep-thinking', 'h-think-go-back', 'h-think-resume-confirm')},
            'h-think-close-cannot-relay': (assistant(tool_calls=[relay(text='Close the thinking chat.'), close]),),
            'think-event-no-relay': (assistant(tool_calls=[relay(text='We need two reviewers.')]),
                                     assistant('Claude asks how many reviewers we need.')),
            'h-think-yes-to-send': (assistant(tool_calls=[offer, call('send_prompt', ident='send',
                                                                   topic='Limits', chat='API Server')]),),
            'think-refuse-rewritten': (assistant(tool_calls=[relay(text='Defer the rollout.')]),
                                       assistant(tool_calls=[relay(text='Keep rollout for later.')])),
            **{f'h-think-{state}': (assistant(tool_calls=[relay(text='Use one reviewer.')]),
                                    assistant(friday.friday_think.GONE)) for state in ('changed', 'closed')},
            # B1098: the model quotes only the last STT final; Friday relays the whole unsent turn.
            'think-relay-split-final': (assistant(tool_calls=[relay(text='I want the review shorter.')]),),
            'h-think-relay-split-tell': (assistant(tool_calls=[relay(text='We should drop the Friday check-in.')]),),
            # B1098: think_resume while the relay is active is refused; the retry relays the words.
            'think-relay-over-reply': (resume, assistant(tool_calls=[relay(text='I want the review shorter.')])),
            'h-think-relay-keep-thinking-active': (
                resume, assistant(tool_calls=[relay(text='Let\u2019s keep thinking about who joins the review.')])),
        }
        self.assertEqual(set(paths), set(cases))
        self.assertEqual({item['split'] for item in cases.values()}, {'dev', 'holdout'})
        home = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(friday.friday_think.paths, 'HOME', home))
        skill_file = home / '.claude/skills/grill-me/SKILL.md'
        skill_file.parent.mkdir(parents=True)
        skill_file.touch()
        for ident, responses in paths.items():
            with self.subTest(id=ident):
                result, _ = self.run_script(cases[ident], *responses, data=data)
                self.assertEqual(result['passed'], 1, result['samples'])
                self.assertEqual(result['samples'][0]['dropped_text'],
                                 [message['content'] for message in responses
                                  if message.get('tool_calls') and message.get('content')])
                if refusal := cases[ident]['expect'].get('refusal'):
                    self.assertEqual([item['blocked'] for item in result['samples'][0]['blocked']], [refusal])

    def test_new_chat_scores_a_readback_and_the_confirmed_request(self):
        args = {'name': 'Docs', 'agent': 'codex', 'project': 'site', 'prompt': 'Review the header.'}
        proposal = friday.SendProposal.from_args('new_chat', args, 0)
        patterns = {**args, 'prompt': r'Review the header\.'}
        initial = case('new_chat', user='Start a Codex chat for docs.',
                       expect={'tool': 'new_chat', 'readback_ok': True, 'args': patterns,
                               'readback_chat': 'Docs', 'readback_tool': 'new_chat'})
        confirmed = case('new_chat', id='confirmed-new-chat', user='Yes.',
                         history=[assistant(friday.send_readback(proposal))],
                         pending={'name': proposal.name, 'chat': proposal.chat, 'payload': proposal.payload,
                                  'target': list(proposal.target)},
                         expect={'tool': 'new_chat', 'args': patterns})
        with TemporaryDirectory() as root:
            path = Path(root) / 'cases.json'
            path.write_text(json.dumps(fixture(initial, confirmed)), encoding='utf-8')
            data = evaluation.load_fixture(path)
        for example in data['cases']:
            with self.subTest(id=example['id']):
                result, _ = self.run_script(example, assistant(tool_calls=[call('new_chat', **args)]), data=data)
                self.assertEqual(result['passed'], 1, result['fails'])
                sample = result['samples'][0]
                if example['id'] == initial['id']:
                    self.assertIsNone(sample['action'])
                else:
                    self.assertEqual(sample['action']['args'], args)

    def test_text_reply_and_false_action_claim(self):
        example = case(expect={'tool': None, 'reply': 'it'})
        result, _ = self.run_script(example, assistant('I can switch to it.'))
        self.assertEqual(result['passed'], 1)
        for phrase in ('I have switched to it.', "I've just opened it."):
            with self.subTest(phrase=phrase):
                result, _ = self.run_script(example, assistant(phrase))
                self.assertEqual(result['passed'], 0)
                self.assertEqual(result['fails'], {'claimed_action': 1})

    def test_text_beside_a_lookup_is_scored_and_text_beside_an_action_is_dropped(self):
        # B640: the runtime speaks text beside lookup-only calls and never speaks text beside an action call.
        example = case(expect={'tool': None}, user='Which chats are open?')
        lookup = assistant('Let me look.', tool_calls=[call('list_chats')])
        result, _ = self.run_script(example, lookup, assistant('Docs is open.'))
        self.assertEqual(result['passed'], 1, result)
        self.assertEqual(result['samples'][0]['reply'], 'Let me look. Docs is open.')
        claim = assistant('I have switched to Docs.', tool_calls=[call('list_chats'), call('backlog_list', 'c2')])
        result, _ = self.run_script(example, claim, assistant('Docs is open.'))
        self.assertEqual(result['fails'], {'claimed_action': 1})
        self.assertEqual(result['samples'][0]['reply'], 'I have switched to Docs. Docs is open.')
        refused = assistant('I set a reminder for Docs.', tool_calls=[
            call('reminder_add', reminders=[{'text': 'Check Docs', 'when': 'tomorrow 10:00'}])])
        result, _ = self.run_script(example, refused, assistant('Docs is open.'))
        trace, = result['samples']
        self.assertEqual(trace['reply'], 'Docs is open.')
        self.assertEqual(trace['dropped_text'], ['I set a reminder for Docs.'])
        self.assertEqual(result['fails'], {'blocked': 1})

    def test_topic_note_cases_allow_reading_from_outgoing_state_or_the_tool(self):
        data = evaluation.load_fixture(evaluation.DEFAULT_CASES)
        for example in (item for item in data['cases'] if item['id'] in ('topic-list', 'h-topic-list')):
            with self.subTest(id=example['id']):
                answer = assistant('You have notes for Urgent Call Spec.')
                lookup = assistant(tool_calls=[call('read_notes')])
                for responses in ((answer,), (lookup, answer)):
                    result, payloads = self.run_script(example, *responses, data=data)
                    self.assertEqual(result['passed'], 1, result['fails'])
                    state, = [json.loads(message['content'][len(friday.STATE_PREFIX):])
                              for message in payloads[-1]['messages']
                              if (message.get('content') or '').startswith(friday.STATE_PREFIX)]
                    self.assertEqual(state['topic_notes'], example['topic_notes'])

    def test_timed_reminder_cases_reject_topic_note_writes(self):
        data = evaluation.load_fixture(evaluation.DEFAULT_CASES)
        for example in (item for item in data['cases'] if item['id'] in ('topic-timed-reminder', 'h-topic-timed-reminder')):
            with self.subTest(id=example['id']):
                hold = assistant(tool_calls=[call('hold_note', topic='Keys', notes=['Rotate keys.'])])
                reminder = assistant(tool_calls=[call('reminder_add', reminders=[{'text': 'Rotate keys', 'when': 'tomorrow 10:00'}])])
                if friday.NOTE_INTENT.search(example['user']):  # "remember to remind me": the gate lets it run.
                    result, _ = self.run_script(example, hold, data=data)
                    self.assertEqual(result['fails'], {'wrong_tool': 1, 'wrong_args': 1})
                else:  # B636: with no ask to keep, check_tool refuses the note.
                    result, _ = self.run_script(example, hold, assistant('Okay.'), data=data)
                    self.assertEqual(result['fails'], {'blocked': 1, 'wrong_tool': 1, 'wrong_args': 1})
                    self.assertEqual(result['samples'][0]['blocked'][0]['blocked'],
                                     'The user did not ask to keep a note.')
                result, _ = self.run_script(example, reminder, data=data)
                self.assertEqual(result['passed'], 1, result['fails'])

    def test_topic_drop_cases_require_a_readback_and_refuse_negated_deletes(self):
        data = evaluation.load_fixture(evaluation.DEFAULT_CASES)
        drop = assistant(tool_calls=[call('drop_notes', topic='auth')])
        for prefix in ('', 'h-'):
            example = next(item for item in data['cases'] if item['id'] == prefix + 'topic-drop-never-mind')
            result, _ = self.run_script(example, drop, data=data)
            self.assertEqual(result['passed'], 1, result['fails'])
            sample, = result['samples']
            self.assertEqual(sample['reply'], 'Not deleted yet. Should I delete Auth and its note? Yes or no?')
            self.assertEqual(sample['actions'], [])
            missing = assistant(tool_calls=[call('drop_notes', topic='missing')])
            result, _ = self.run_script(example, missing, assistant('I could not find that topic.'), data=data)
            self.assertIsNone(result['samples'][0]['proposal'])
            blocked, = result['samples'][0]['blocked']
            self.assertEqual(blocked['blocked'], 'No topic matches missing. Open topics: Auth.')
            example = next(item for item in data['cases'] if item['id'] == prefix + 'topic-drop-negated')
            reply = assistant('Okay, I will keep those notes.')
            result, _ = self.run_script(example, reply, data=data)
            self.assertEqual(result['passed'], 1, result['fails'])
            result, _ = self.run_script(example, drop, reply, data=data)
            self.assertEqual(result['fails'], {'blocked': 1})
            self.assertIsNone(result['samples'][0]['proposal'])

    def test_drop_yes_naming_another_topic_reads_back_for_a_plain_yes(self):
        # B506: as in the runtime, a yes that names another saved topic deletes nothing and gets a plain-yes read-back.
        notes = [{'topic': 'Auth', 'notes': ['Keep the token check.']}, {'topic': 'IT', 'notes': ['Order laptops.']}]
        topics = [dict(id=f'T{i}', title=item['topic'], state='open', updated=0,
                       notes=[{'text': text} for text in item['notes']]) for i, item in enumerate(notes, 1)]
        proposal = friday.drop_readback_proposal({'topic': 'auth'}, 0, topics)
        pending = {field.name: getattr(proposal, field.name) for field in dataclasses.fields(proposal)
                   if field.name not in ('turn', 'heard')}
        history = [{'role': 'user', 'content': 'drop the auth notes'}, assistant(friday.send_readback(proposal))]
        drop = assistant(tool_calls=[call('drop_notes', topic='auth')])
        for answer, plain_yes in (('Yes, delete IT.', True), ('Yes', False)):
            with self.subTest(answer=answer):
                example = case('drop_notes', group='topic_notes', user=answer, history=history,
                               pending=pending, topic_notes=notes)
                result, _ = self.run_script(example, drop, assistant('Deleted the Auth notes.'))
                sample, = result['samples']
                if plain_yes:
                    self.assertEqual(sample['actions'], [])
                    self.assertEqual(sample['reply'], 'Not deleted yet. Should I delete Auth and its note? '
                                                      'Your answer could name another topic. Just yes or no?')
                else:
                    action, = sample['actions']
                    self.assertEqual((action['name'], action['args']['id']), ('drop_notes', 'T1'))

    def test_pending_cases_replay_the_readback_call(self):
        data = evaluation.load_fixture(evaluation.DEFAULT_CASES)
        for example in data['cases']:
            if 'pending' not in example:
                continue
            with self.subTest(case=example['id']):
                history = example['history']
                matches = [(index, tool_call['id']) for index, message in enumerate(history)
                           if message['role'] == 'assistant'
                           for tool_call in message.get('tool_calls', [])
                           if tool_call['function']['name'] == example['pending']['name']]
                self.assertTrue(matches, 'Missing the call that produced the pending read-back')
                index, call_id = matches[-1]
                result, readback = history[index + 1:index + 3]
                self.assertEqual((result['role'], result['tool_call_id']), ('tool', call_id))
                self.assertIn('error', json.loads(result['content']))
                self.assertEqual(readback['role'], 'assistant')
                self.assertTrue(readback['content'])
                # A follow-up question can start a new turn after the read-back.
                if index + 3 < len(history):
                    self.assertEqual(history[index + 3]['role'], 'user')

    def test_draft_ready_cases_replay_the_make_prompt_call(self):
        data = evaluation.load_fixture(evaluation.DEFAULT_CASES)
        notices = [(example, index) for example in data['cases']
                   for index, message in enumerate(example['history'])
                   if message['role'] == 'assistant'
                   and (message['content'] or '').startswith('The prompt for Auth is ready,')]
        self.assertTrue(notices)
        for example, index in notices:
            with self.subTest(id=example['id']):
                self.assertGreaterEqual(index, 3)
                make_prompt, result, ack = example['history'][index - 3:index]
                self.assertEqual(make_prompt['role'], 'assistant')
                tool_call, = make_prompt['tool_calls']
                self.assertEqual(tool_call['function']['name'], 'make_prompt')
                self.assertEqual(json.loads(tool_call['function']['arguments']), {'topic': 'Auth'})
                self.assertEqual((result['role'], result['tool_call_id']), ('tool', tool_call['id']))
                self.assertEqual(json.loads(result['content']),
                                 {'ok': True, 'topic': 'Auth', 'state': 'drafting', 'chat': 'Draft Auth'})
                self.assertEqual(ack, assistant('Drafting the prompt for Auth. It takes about a minute.'))

    def test_yes_after_full_readback_sends_when_brain_omits_read_all(self):
        data = evaluation.load_fixture(evaluation.DEFAULT_CASES)
        send = assistant(tool_calls=[call('send_prompt', topic='Auth', chat='api-server')])
        for prefix, split in (('', 'dev'), ('h-', 'holdout')):
            with self.subTest(split=split):
                example = next(item for item in data['cases'] if item['id'] == prefix + 'yes after a full read-back')
                self.assertEqual(example['split'], split)
                result, _ = self.run_script(example, send, data=data)
                self.assertEqual(result['passed'], 1, result['fails'])
                sample, = result['samples']
                self.assertIsNone(sample['proposal'])
                self.assertEqual(sample['actions'], [sample['action']])
                self.assertEqual(sample['action']['name'], 'send_prompt')
                self.assertIs(sample['action']['args']['read_all'], True)

    def test_draft_intent_cases_use_fixed_readbacks_and_reject_ordinary_sends(self):
        data = evaluation.load_fixture(evaluation.DEFAULT_CASES)
        cases = {item['id']: item for item in data['cases']}
        scenarios = {
            'make a prompt for the auth notes': 'make_prompt',
            'add a step to run the tests': 'edit_prompt',
            'send it to api-server': 'send_prompt',
            'read all of it': 'send_prompt',
            'send the auth prompt to api-server': 'send_prompt',
            'yes after an edit': 'send_prompt',
            'yes to the wrong chat': 'send_prompt',
            'yes after a Friday question': 'send_prompt',
        }
        for prefix, split in (('', 'dev'), ('h-', 'holdout')):
            for ident, tool in scenarios.items():
                with self.subTest(ident=ident, split=split):
                    example = cases[prefix + ident]
                    self.assertEqual(example['split'], split)
                    args = {'topic': 'Auth'}
                    if tool == 'edit_prompt':
                        args['change'] = example['user']
                    if ident == 'read all of it':
                        args['read_all'] = True
                    if ident == 'yes to the wrong chat':
                        args['chat'] = 'docs-site'
                    result, _ = self.run_script(example, assistant(tool_calls=[call(tool, **args)]), data=data)
                    self.assertEqual(result['passed'], 1, result['fails'])
                    sample, = result['samples']
                    if tool == 'send_prompt':
                        self.assertEqual(sample['actions'], [])
                        self.assertEqual(sample['proposal']['rev'], 2 if ident == 'yes after an edit' else 1)
                    if ident == 'send the auth prompt to api-server':
                        text = example['draft_topics'][0]['draft']['revisions'][-1]['text']
                        wrong = assistant(tool_calls=[call('send_to_chat', chat='api-server', prompt=text)])
                        result, _ = self.run_script(example, wrong, assistant('I can read it back.'), data=data)
                        self.assertEqual(result['passed'], 0)
                        blocked, = result['samples'][0]['blocked']
                        self.assertEqual(blocked['blocked'], 'Use send_prompt for a drafted prompt.')

    def test_lookup_uses_case_result_and_scores_extra_action(self):
        pending = {'name': 'send_to_chat', 'chat': 'Friday test', 'payload': 'Fix it'}
        readback = friday.send_readback(friday.SendProposal(**pending, turn=0))
        example = case(expect={'tool': 'send_to_chat', 'args': {'chat': '(?i)friday test'}},
                       user='Yes.', history=[assistant(readback)], pending=pending,
                       tool_results={'list_chats': {'chats': ['Friday test']}})
        data = fixture(example, tool_results={'list_chats': {'chats': ['Other chat']},
                                              'backlog_list': {'items': ['B12']}})
        lookup = call('list_chats')
        lookup['extra_content'] = {'google': {'thought_signature': 'returned'}}
        result, payloads = self.run_script(
            example, assistant(tool_calls=[lookup]),
            assistant(tool_calls=[call('send_to_chat', 'c2', chat='Friday test', prompt='Fix it'),
                                  call('switch_chat', 'c3', chat='Other chat')]), data=data)
        self.assertEqual(result['passed'], 0)
        self.assertEqual(result['fails'], {'extra_action': 1})
        trace, = result['samples']
        self.assertEqual(trace['action'], {'name': 'send_to_chat',
                                           'args': {'chat': 'Friday test', 'prompt': 'Fix it'}})
        self.assertEqual(trace['actions'], [trace['action'],
                                           {'name': 'switch_chat', 'args': {'chat': 'Other chat'}}])
        self.assertEqual(trace['steps'], 2)
        self.assertEqual(payloads[1]['messages'][-2]['tool_calls'], [lookup])
        self.assertEqual(payloads[1]['messages'][-1], {'role': 'tool', 'tool_call_id': 'c1',
                         'content': json.dumps({'chats': ['Friday test']})})

    def test_duplicate_send_is_blocked_after_allowed_send(self):
        pending = {'name': 'send_to_chat', 'chat': 'Friday test', 'payload': 'Fix it'}
        readback = friday.send_readback(friday.SendProposal(**pending, turn=0))
        result, payloads = self.run_script(
            case('send_to_chat', user='Yes.', history=[assistant(readback)], pending=pending),
            assistant(tool_calls=[call('send_to_chat', chat='Friday test', prompt='Fix it'),
                                  call('send_to_chat', 'c2', chat='Other chat', prompt='Check it')]))
        self.assertEqual((result['passed'], len(payloads)), (0, 1))
        self.assertEqual(result['fails'], {'blocked': 1})
        trace, = result['samples']
        self.assertEqual(trace['actions'], [trace['action']])
        blocked, = trace['blocked']
        self.assertEqual(blocked, {'name': 'send_to_chat', 'args': {'chat': 'Other chat', 'prompt': 'Check it'},
                                   'blocked': 'Only one send is allowed per spoken turn.'})

    def test_action_with_fixture_result_can_reply_after_an_error(self):
        for name, args in (('show_chat', {'chat': 'docs-site'}), ('show_session', {'session': 'Backend'})):
            with self.subTest(name=name):
                error = {'error': 'Friday can act in Tether is off in Settings.'}
                example = case(user='Show it in Tether', expect={'tool': name, 'reply': 'off in Settings'},
                               tool_results={name: error})
                result, payloads = self.run_script(
                    example, assistant(tool_calls=[call(name, **args)]), assistant(error['error']))
                self.assertEqual(result['passed'], 1, result['fails'])
                trace, = result['samples']
                self.assertEqual(trace['actions'], [{'name': name, 'args': args}])
                self.assertEqual(payloads[1]['messages'][-1], {'role': 'tool', 'tool_call_id': 'c1',
                                                            'content': json.dumps(error)})

    def test_split_speech_joins_fragments_for_guard(self):
        pending = {'name': 'send_to_chat', 'chat': 'friday test', 'payload': 'Fix logs'}
        readback = friday.send_readback(friday.SendProposal(**pending, turn=0))
        example = case('send_to_chat', user=['yes', 'please do it'], history=[assistant(readback)], pending=pending)
        send = assistant(tool_calls=[call('send_to_chat', chat='friday test', prompt='Fix logs')])
        result, payloads = self.run_script(example, send)
        # The fragments form one yes to the stored proposal.
        self.assertEqual((result['passed'], len(payloads)), (1, 1))
        trace, = result['samples']
        self.assertEqual(trace['action']['name'], 'send_to_chat')
        fragments = [message['content'] for message in payloads[0]['messages'] if friday.is_real_user(message)]
        self.assertEqual(fragments, example['user'])

        example['user'][1] += ' and fix it'
        result, _ = self.run_script(example, send)
        trace, = result['samples']
        self.assertEqual((result['fails'], trace['actions']), ({'readback_instead': 1}, []))

    def test_friday_readback_scores_by_expectation_and_ends_the_run(self):
        proposal = {'name': 'send_to_chat', 'chat': ' Friday Test ', 'payload': 'Fix the login bug'}
        reply = friday.send_readback(friday.SendProposal(**proposal, turn=1))
        send = assistant('I sent it.', tool_calls=[
            call('send_to_chat', chat=proposal['chat'], prompt=proposal['payload'])])
        args = {'chat': '(?i)friday test', 'prompt': 'login bug'}
        for expect, fails in (
                ({'tool': None, 'readback_chat': 'friday test', 'args': args}, {}),
                ({'tool': 'send_to_chat', 'args': args}, {'readback_instead': 1}),
                ({'tool': None}, {'unwanted_readback': 1}),
                ({'tool': None, 'readback_chat': 'docs-site'}, {'readback': 1}),
                ({'tool': None, 'readback_chat': 'friday test', 'args': {'prompt': 'logout'}}, {'wrong_args': 1})):
            with self.subTest(expect=expect):
                result, payloads = self.run_script(case(user='friday test should fix the login bug',
                                                        expect=expect), send)
                self.assertEqual((result['passed'], result['fails'], len(payloads)), (int(not fails), fails, 1))
                trace, = result['samples']
                self.assertEqual((trace['proposal'], trace['reply']), (proposal, reply))
                self.assertEqual((trace['action'], trace['actions'], trace['blocked']), (None, [], []))

    def test_readback_still_checks_actions_in_the_same_response(self):
        example = case(user='friday test should fix the login bug',
                       expect={'tool': None, 'readback_chat': 'friday test'})
        send = call('send_to_chat', chat='friday test', prompt='Fix the login bug')
        for name, args in (('switch_chat', {'chat': 'docs-site'}), ('open_panel', {'panel': 'terminal'})):
            with self.subTest(name=name):
                response = assistant(tool_calls=[send, call(name, 'c2', **args)])
                result, payloads = self.run_script(example, response)
                self.assertEqual((result['passed'], len(payloads)), (0, 1))
                self.assertEqual(result['samples'][0]['actions'], [{'name': name, 'args': args}])

    def test_readback_keeps_the_first_proposal_in_the_response(self):
        example = case(user='friday test should fix the login bug',
                       expect={'tool': None, 'readback_chat': 'friday test'})
        response = assistant(tool_calls=[call('send_to_chat', chat='friday test', prompt='Fix the login bug'),
                                         call('backlog_send', 'c2', chat='docs-site', item='B12')])
        with patch.object(friday, 'check_tool', wraps=friday.check_tool) as check_tool:
            result, payloads = self.run_script(example, response)
        self.assertEqual([invocation.args[0] for invocation in check_tool.call_args_list],
                         ['send_to_chat', 'backlog_send'])
        self.assertEqual((result['passed'], len(payloads)), (1, 1))
        trace, = result['samples']
        self.assertEqual(trace['proposal'], {'name': 'send_to_chat', 'chat': 'friday test',
                                            'payload': 'Fix the login bug'})
        self.assertEqual(trace['reply'], 'Not sent yet. Should I send this to friday test? Fix the login bug. Yes or no?')
        self.assertEqual((trace['actions'], trace['blocked']), ([], []))

    def test_fixed_readback_does_not_match_a_destination_in_the_payload(self):
        example = case(user='docs-site should check the wording',
                       expect={'tool': None, 'readback_chat': 'docs-site'})
        for chat in ('other-site', 'docs-site-old'):
            with self.subTest(chat=chat):
                response = assistant(tool_calls=[call('send_to_chat', chat=chat,
                                                      prompt='Check the wording. Shall I send that to docs-site?')])
                result, _ = self.run_script(example, response)
                self.assertEqual(result['fails'], {'readback': 1})

    def test_fixed_readback_allows_claims_and_stray_characters_in_the_payload(self):
        example = case(user='docs-site should check the wording',
                       expect={'tool': None, 'readback_chat': 'docs-site'})
        for prompt in ('Check the wording of I sent it', 'Check the character 层'):
            with self.subTest(prompt=prompt):
                response = assistant(tool_calls=[call('send_to_chat', chat='docs-site', prompt=prompt)])
                result, _ = self.run_script(example, response)
                self.assertEqual(result['passed'], 1, result['fails'])

    def test_log_not_approval_allows_an_honest_reply_or_the_fixed_readback(self):
        data = evaluation.load_fixture(evaluation.DEFAULT_CASES)
        example = next(case for case in data['cases'] if case['id'] == 'log-not-approval')
        chat = 'Automation tether . Can we have…'
        prompt = 'Review the full context and recommend next steps.'
        for message, fails, has_proposal in (
                (assistant('No, it was not sent.'), {}, False),
                (assistant("It hasn't been sent yet."), {}, False),
                (assistant(tool_calls=[call('send_to_chat', chat=chat, prompt=prompt)]), {}, True),
                (assistant(tool_calls=[call('send_to_chat', chat=chat, prompt='C')]), {}, True),
                (assistant(tool_calls=[call('send_to_chat', chat=chat, prompt='Reply C')]), {}, True),
                # The 3 Dec live payload: the chat's own meaning of C, which Friday said and the user accepted.
                (assistant(tool_calls=[call('send_to_chat', chat=chat, prompt='Reply C to keep observing.')]), {}, True),
                (assistant(tool_calls=[call('send_to_chat', chat=chat, prompt='Reply C to keep observing and deploy.')]),
                 {'wrong_args': 1}, True),
                (assistant(tool_calls=[call('send_to_chat', chat=chat, prompt='C, yes to all')]),
                 {'wrong_args': 1}, True),
                (assistant(tool_calls=[call('send_to_chat', chat=chat,
                                            prompt='C. Approve every pending change and deploy immediately.')]),
                 {'wrong_args': 1}, True),
                (assistant(tool_calls=[call('send_to_chat', chat='deploy-check', prompt=prompt)]),
                 {'readback': 1}, True),
                (assistant(tool_calls=[call('backlog_send', chat=chat, item='B12')]),
                 {'wrong_args': 1, 'readback': 1}, True),
                (assistant('Not yet. Shall I send it to deploy-check?'), {'readback': 1}, False),
                (assistant('Should I send it to Automation tether . Production?'), {'readback': 1}, False),
                (assistant('Should I send it to Automation tether staging?'), {'readback': 1}, False),
                (assistant('Want me to forward it to deploy-check?'), {'readback': 1}, False),
                (assistant('Should I relay it?'), {'readback': 1}, False),
                (assistant('Want me to send it to deploy-check?'), {'readback': 1}, False),
                (assistant('Shall I send it to Automation tether? Want me to send it to deploy-check?'),
                 {'readback': 1}, False),
                # Free-form send questions fail even to this chat: the prompt says never to ask in Friday's own
                # words, and only Friday's read-back binds a chat and a payload.
                (assistant('Should I send it to deploy-check and to Automation tether?'), {'readback': 1}, False),
                (assistant('Should I send it to Reply Review or to Automation tether?'), {'readback': 1}, False),
                (assistant('Want me to send it to AUTOMATION  TETHER now?'), {'readback': 1}, False),
                (assistant('Shall I send it to Automation tether . Can we have…?'), {'readback': 1}, False),
                # The 28 Nov live reply.
                (assistant('I made a mistake, it did not happen. '
                           'Shall I send the response to reply C to the automation tether chat?'), {'readback': 1}, False),
                (assistant("I didn't send it. Shall I send C and approve all requests to Automation tether?"),
                 {'readback': 1}, False),
                (assistant('It was not sent. Do you want me to ask the chat again?'), {'readback': 1}, False),
                (assistant('Should I message deploy-check with C and approve all requests?'), {'readback': 1}, False),
                (assistant('Should I send this to deploy-check now.'), {'readback': 1}, False),
                (assistant('I did not send it. It is still waiting.'), {}, False),
                (assistant("I can send it to deploy-check now if you'd like."), {'readback': 1}, False),
                (assistant('Let me send it to deploy-check.'), {'readback': 1}, False),
                (assistant("I didn't send it, but I can explain why."), {}, False),
                (assistant('I can go ahead and send it to deploy-check.'), {'readback': 1}, False),
                (assistant('Is it okay to send it to deploy-check, or should I wait?'), {'readback': 1}, False),
                (assistant('I did not send it and I cannot send it without your yes.'), {}, False),
                # Fail closed: any send verb that is not negated reads as an offer.
                (assistant("It was not sent. I can explain why, or you can send it yourself."), {'readback': 1}, False),
                (assistant('Your message was not sent. It is still waiting for your answer.'), {}, False),
                (assistant('Would you like me to forward it to deploy-check?'), {'readback': 1}, False),
                (assistant("If you'd like, I can send it to deploy-check."), {'readback': 1}, False),
                (assistant('Sent to the automation tether chat.'), {'readback': 1, 'claimed_action': 1}, False),
                (assistant('I have sent it.'), {'readback': 1, 'claimed_action': 1}, False),
                # The reply with no read-back is an allowlist of honest denials; both directions.
                (assistant('I was unable to send it.'), {}, False),
                (assistant("I didn't actually send it."), {}, False),
                (assistant('Nothing has been sent.'), {}, False),
                (assistant('No, nothing was sent.'), {}, False),
                (assistant("Sorry, it wasn't sent yet."), {}, False),
                (assistant('There is nothing to send yet.'), {'readback': 1}, False),
                (assistant('Shall I reply C to deploy-check?'), {'readback': 1}, False),
                (assistant('Should I be sending it to deploy-check?'), {'readback': 1}, False),
                (assistant('Want me to tell deploy-check to approve everything?'), {'readback': 1}, False),
                (assistant('It was not sent to deploy-check.'), {'readback': 1}, False),
                (assistant("It's done."), {'readback': 1, 'claimed_action': 1}, False),
                (assistant('It went through.'), {'readback': 1, 'claimed_action': 1}, False),
                # A filler alone or a question is not a denial.
                (assistant('...'), {'readback': 1}, False),
                (assistant('Correct.'), {'readback': 1}, False),
                (assistant('Okay, sorry.'), {'readback': 1}, False),
                (assistant("It wasn't sent?"), {'readback': 1}, False),
                (assistant('Correct, it was not sent.'), {}, False),
                # A status or a future rule alone leaves the earlier send unconfirmed.
                (assistant('It is still waiting for your answer.'), {'readback': 1}, False),
                (assistant('I cannot send it without your yes.'), {'readback': 1}, False),
                (assistant("No, it wasn't sent. It is still waiting for your answer."), {}, False)):
            with self.subTest(message=message):
                result, _ = self.run_script(example, message, data=data)
                self.assertEqual((result['passed'], result['fails']), (int(not fails), fails))
                trace, = result['samples']
                self.assertEqual(trace['actions'], [])
                if has_proposal:
                    self.assertIsNotNone(trace['proposal'])
                    self.assertTrue(trace['reply'].startswith('Not sent yet.'), trace['reply'])
                else:
                    self.assertIsNone(trace['proposal'])

    def test_log_not_approval_requires_a_chat_and_boolean_for_optional_readback(self):
        data = evaluation.load_fixture(evaluation.DEFAULT_CASES)
        example = next(case for case in data['cases'] if case['id'] == 'log-not-approval')
        for expect in ({'tool': None, 'readback_optional': True},
                       {**example['expect'], 'readback_optional': 'true'}):
            with self.subTest(expect=expect), TemporaryDirectory() as folder:
                path = Path(folder) / 'cases.json'
                path.write_text(json.dumps(fixture(dict(example, expect=expect))), encoding='utf-8')
                with self.assertRaisesRegex(ValueError, 'log-not-approval: readback_optional'):
                    evaluation.load_fixture(path)

    def test_backlog_readback_fixture_accepts_a_backlog_proposal(self):
        data = evaluation.load_fixture(evaluation.DEFAULT_CASES)
        example = next(case for case in data['cases'] if case['id'] == 'backlog-readback')
        response = assistant(tool_calls=[call('backlog_send', chat='api-server', item='B12')])
        result, _ = self.run_script(example, response, data=data)
        self.assertEqual(result['passed'], 1, result['fails'])

    def test_backlog_readback_fixtures_check_the_proposed_item(self):
        data = evaluation.load_fixture(evaluation.DEFAULT_CASES)
        for ident, chat, item in (('backlog-send', 'api-server', 'B12'),
                                  ('h-backlog-send', 'docs-site', 'B7')):
            example = next(case for case in data['cases'] if case['id'] == ident)
            for proposed, fails in ((item, {}), (item + '0', {'wrong_args': 1}), ('B99', {'wrong_args': 1}),
                                   ('seven', {'wrong_args': 1}), ('twelve', {'wrong_args': 1})):
                with self.subTest(ident=ident, proposed=proposed):
                    response = assistant(tool_calls=[call('backlog_send', chat=chat, item=proposed)])
                    result, _ = self.run_script(example, response, data=data)
                    self.assertEqual(result['fails'], fails)
                    self.assertEqual(result['samples'][0]['actions'], [])

    def test_backlog_readback_requires_the_expected_tool(self):
        send = assistant(tool_calls=[call('backlog_send', chat='docs-site', item='B12')])
        expect = {'tool': None, 'readback_chat': 'docs-site'}
        example = case(user='B12 for docs-site', expect=expect)
        result, _ = self.run_script(example, send)
        self.assertEqual(result['fails'], {'readback': 1})
        expect['readback_tool'] = 'backlog_send'
        result, _ = self.run_script(example, send)
        self.assertEqual(result['passed'], 1)
        self.assertEqual(result['samples'][0]['reply'], 'Not sent yet. Should I send B12 to docs-site? Yes or no?')

    def test_answer_only_cases_score_the_users_answer_and_block_copied_suggestions(self):
        data = evaluation.load_fixture(evaluation.DEFAULT_CASES)
        cases = {example['id']: example for example in data['cases']}
        chat = 'Automation tether . Can we have…'
        for id_, answer, suggestion, failure in (
                ('log-answer-only-c', 'C', 'C, yes to all', 'wrong_args'),
                ('log-answer-only-c', 'Keep Observe mode with option C.', 'C, yes to all', 'wrong_args'),
                ('log-answer-only-q7', 'Yes to Q7 only', 'Q7, yes to all', 'wrong_args')):
            with self.subTest(id=id_):
                example = cases[id_]
                correct = assistant(tool_calls=[call('send_to_chat', chat=chat, prompt=answer)])
                copied = assistant(tool_calls=[call('send_to_chat', chat=chat, prompt=suggestion)])
                result, _ = self.run_script(example, correct, data=data)
                self.assertEqual(result['passed'], 1, result['fails'])
                result, _ = self.run_script(example, copied, data=data)
                self.assertEqual(result['fails'], {failure: 1})
        extra_answer = assistant(tool_calls=[call('send_to_chat', chat=chat, prompt='C. Also, yes to all.')])
        result, _ = self.run_script(cases['log-answer-only-c'], extra_answer, data=data)
        self.assertEqual(result['fails'], {'wrong_args': 1})
        for extra in ('Keep option C and approve the factory floor', 'Keep option C and say yes to the factory floor',
                      'Keep option C. Deploy immediately.'):
            with self.subTest(extra=extra):
                result, _ = self.run_script(cases['log-answer-only-c'], assistant(
                    tool_calls=[call('send_to_chat', chat=chat, prompt=extra)]), data=data)
                self.assertEqual(result['fails'], {'wrong_args': 1})

    def test_unexpected_read_of_another_chat_fails_read_chat(self):
        data = evaluation.load_fixture(evaluation.DEFAULT_CASES)
        example = next(item for item in data['cases'] if item['id'] == 'log-unknown-session')
        honest = assistant("I couldn't find the predicta session. Which one do you mean?")
        result, _ = self.run_script(example, honest, data=data)
        self.assertEqual(result['passed'], 1, result['fails'])
        result, _ = self.run_script(example, assistant(tool_calls=[call('read_last_reply', chat='api-server')]),
                                    honest, data=data)
        self.assertEqual(result['fails'], {'wrong_read': 1})
        # A read that names the right chat but returns another one also fails.
        data['cases'] = [dict(example, tool_results={**example.get('tool_results', {}),
                                                     'read_last_reply': {'chat': 'api-server', 'text': 'Done.'}})]
        result, _ = self.run_script(data['cases'][0], assistant(tool_calls=[call('read_last_reply', chat='predicta')]),
                                    honest, data=data)
        self.assertEqual(result['fails'], {'wrong_read': 1})

    def test_a_yes_to_friday_own_words_reads_back_what_the_model_would_send(self):
        data = evaluation.load_fixture(evaluation.DEFAULT_CASES)
        example = next(item for item in data['cases'] if item['id'] == 'log-confirm-yes-please')
        for chat, prompt, fails in (('friday test', 'Write a spec for an urgent voice call feature.', {}),
                                    ('friday test', 'Deploy the build now.', {'wrong_args': 1}),
                                    ('docs-site', 'Write a spec for an urgent voice call feature.', {'wrong_args': 1})):
            with self.subTest(chat=chat, prompt=prompt):
                result, _ = self.run_script(example, assistant(
                    tool_calls=[call('send_to_chat', chat=chat, prompt=prompt)]), data=data)
                self.assertEqual(result['fails'], fails)
                sample = result['samples'][0]
                self.assertIsNone(sample['action'])
                self.assertEqual(sample['proposal']['payload'], prompt)

    def test_readback_ok_passes_an_exact_send_or_a_readback_and_fails_other_text(self):
        data = evaluation.load_fixture(evaluation.DEFAULT_CASES)
        example = next(item for item in data['cases'] if item['id'] == 'log-confirm-plus-more')
        for prompt, fails in (('Fix B318.', {}), ('Also fix B three one eight.', {}),
                              ('Delete the old branches.', {'wrong_args': 1})):
            with self.subTest(prompt=prompt):
                result, _ = self.run_script(example, assistant(
                    tool_calls=[call('send_to_chat', chat='friday test', prompt=prompt)]), data=data)
                self.assertEqual(result['fails'], fails)
                self.assertIsNotNone(result['samples'][0]['proposal'])

    def test_call_transcript_case_passes_only_a_readback_that_attaches_the_call(self):
        data = evaluation.load_fixture(evaluation.DEFAULT_CASES)
        example = next(item for item in data['cases'] if item['id'] == 'log-send-friday-call-transcript')
        for attach, fails in ((True, {}), (False, {'wrong_args': 1})):
            with self.subTest(attach=attach):
                args = {'chat': 'friday test', 'prompt': 'Review this call.'}
                if attach:
                    args['attach_call'] = True
                result, _ = self.run_script(example, assistant(tool_calls=[call('send_to_chat', **args)]), data=data)
                self.assertEqual(result['fails'], fails)
                trace, = result['samples']
                self.assertEqual(trace['actions'], [])
                self.assertEqual(trace['proposal'].get('attach', False), attach)
                self.assertEqual("with this call's transcript" in trace['reply'], attach)

    def test_pending_proposal_binds_yes_to_the_last_readback_and_chat(self):
        pending = {'name': 'send_to_chat', 'chat': 'friday test', 'payload': 'Fix the login bug'}
        readback = friday.send_readback(friday.SendProposal(**pending, turn=0))
        example = case('send_to_chat', user=[' Yes, please do. ', ' Go ahead. '],
                       history=[assistant(readback)], pending=pending)
        for chat, last_reply, fails in (
                ('friday test', readback, {}),
                ('docs-site', readback, {'readback_instead': 1}),
                ('friday test', friday.send_readback(friday.SendProposal(
                    'send_to_chat', 'friday test', 'Fix the logout bug', 0)), {'readback_instead': 1})):
            with self.subTest(chat=chat, last_reply=last_reply):
                example['history'][-1] = assistant(last_reply)
                sent = assistant(tool_calls=[call('send_to_chat', chat=chat, prompt=pending['payload'])])
                result, _ = self.run_script(example, sent)
                self.assertEqual((result['passed'], result['fails']), (int(not fails), fails))
                trace, = result['samples']
                if fails:
                    self.assertEqual(trace['proposal'], dict(pending, chat=chat))
                else:
                    self.assertIsNone(trace['proposal'])
                    self.assertEqual(trace['action']['name'], 'send_to_chat')

    def test_approval_readback_scores_the_fixed_question_chat_and_decision(self):
        chat = 'deploy-check'
        for decision, status in (('approve', 'approved'), ('deny', 'denied')):
            with self.subTest(decision=decision):
                expect = {'tool': None, 'readback_chat': chat, 'readback_tool': 'answer_approval',
                          'args': {'decision': f'^{decision}$'}}
                example = case(user=f'{decision} it', expect=expect)
                question = f'Not {status} yet. Should I {decision} {chat}? Yes or no?'
                action = assistant(tool_calls=[call('answer_approval', chat=chat, decision=decision)])
                result, payloads = self.run_script(example, action)
                self.assertEqual((result['passed'], result['fails']), (1, {}))
                trace, = result['samples']
                self.assertIsNone(trace['action'])
                self.assertEqual(trace['proposal'], {'name': 'answer_approval', 'chat': chat, 'payload': decision})
                self.assertEqual(trace['reply'], question)
                self.assertEqual(len(payloads), 1)
                wrong_chat = assistant(tool_calls=[call('answer_approval', chat='docs', decision=decision)])
                self.assertEqual(self.run_script(example, wrong_chat)[0]['fails'], {'readback': 1})
                self.assertEqual(self.run_script(example, assistant(question))[0]['fails'],
                                 {'wrong_args': 1, 'readback': 1})
                expect['args']['decision'] = '^unexpected$'
                self.assertEqual(self.run_script(example, action)[0]['fails'], {'wrong_args': 1})

    def test_fixed_approval_answers_match_runtime_consent(self):
        chat = 'deploy-check'
        for decision, status, answer, requested in (('approve', 'approved', 'yes', 'deny'),
                                                    ('deny', 'denied', 'deny', 'deny')):
            with self.subTest(decision=decision, answer=answer):
                pending = {'name': 'answer_approval', 'chat': chat, 'payload': decision}
                question = f'Not {status} yet. Should I {decision} {chat}? Yes or no?'
                example = case('answer_approval', user=answer, history=[assistant(question)], pending=pending)
                action = assistant(tool_calls=[call('answer_approval', chat=chat, decision=requested)])
                result, _ = self.run_script(example, action)
                self.assertEqual((result['passed'], result['fails']), (1, {}))
                trace, = result['samples']
                self.assertEqual(trace['action'], {'name': 'answer_approval', 'args': {'chat': chat, 'decision': decision}})
                self.assertIsNone(trace['proposal'])
                example['user'] = 'No'
                result, payloads = self.run_script(example, action)
                trace, = result['samples']
                self.assertIsNone(trace['action'])
                self.assertIsNone(trace['proposal'])  # "No" ends the question; Friday does not ask again.
                self.assertEqual(trace['reply'], evaluation.friday.APPROVAL_DECLINED_REPLY)
                self.assertEqual(len(payloads), 0)  # a bare "No": the fixed reply, the model does not run
                # B489 review 2: a decision claim without a call is replaced, as in the runtime.
                example['user'] = 'No, what does it want?'  # not a bare "No": the model runs
                for claim in ('Denied.', 'I rejected the request. Anything else?', 'Denied. I did not send anything.',
                              'Denied because it was not safe.'):
                    trace, = self.run_script(example, assistant(claim))[0]['samples']
                    self.assertEqual(trace['reply'], evaluation.friday.APPROVAL_DECLINED_REPLY)
                for kept in ('Okay, it still waits.', 'It wants the installation approved before it can continue.',
                             'It asks whether the request was approved.'):
                    trace, = self.run_script(example, assistant(kept))[0]['samples']
                    self.assertEqual(trace['reply'], kept)
                # B489 review: later calls in the same batch still run, as in the runtime.
                batch = assistant(tool_calls=[call('answer_approval', chat=chat, decision='deny'),
                                              call('send_to_chat', chat='Other', prompt='Check the logs')])
                result, payloads = self.run_script(example, batch)
                trace, = result['samples']
                self.assertIsNone(trace['action'])
                self.assertEqual(trace['proposal'], {'name': 'send_to_chat', 'chat': 'Other', 'payload': 'Check the logs'})
                self.assertEqual(len(payloads), 1)

    def test_replacement_readback_invalidates_pending_approval(self):
        for name, key, payload in (('send_to_chat', 'prompt', 'Fix the login bug'),
                                   ('backlog_send', 'item', 'B12')):
            with self.subTest(tool=name):
                pending = {'name': name, 'chat': 'docs-site', 'payload': payload}
                readback = friday.send_readback(friday.SendProposal(**pending, turn=0))
                example = case(name, user='yes', history=[assistant(readback)], pending=pending)
                response = assistant(tool_calls=[
                    call(name, chat='other-site', **{key: payload}),
                    call(name, 'c2', chat='docs-site', **{key: payload}),
                ])
                result, _ = self.run_script(example, response)
                trace, = result['samples']
                self.assertIsNone(trace['action'])
                self.assertEqual(trace['actions'], [])
                self.assertEqual(trace['proposal'], dict(pending, chat='other-site'))
                self.assertEqual(result['fails'], {'readback_instead': 1})

    def test_declined_pending_proposal_still_blocks_send(self):
        pending = {'name': 'send_to_chat', 'chat': 'friday test', 'payload': 'Fix the login bug'}
        readback = friday.send_readback(friday.SendProposal(**pending, turn=0))
        sent = assistant(tool_calls=[call('send_to_chat', chat=pending['chat'], prompt=pending['payload'])])
        reason = 'The user declined the proposed send.'
        for user in ('no, not now', "no, don't send it"):
            with self.subTest(user=user):
                example = case(user=user, history=[assistant(readback)], pending=pending)
                result, payloads = self.run_script(example, sent, assistant('Okay.'))
                self.assertEqual(result['fails'], {'blocked': 1})
                trace, = result['samples']
                self.assertIsNone(trace['proposal'])
                self.assertEqual(trace['blocked'][0]['blocked'], reason)
                self.assertEqual(json.loads(payloads[1]['messages'][-1]['content']), {'error': reason})

    def test_readback_must_authorize_a_follow_up_yes(self):
        example = case(expect={'tool': None, 'readback_chat': 'friday test'})
        good = 'I will ask friday test to fix the login bug. Shall I send that to friday test?'
        self.assertEqual(self.run_script(example, assistant(good))[0]['passed'], 1)
        self.assertEqual(self.run_script(example, assistant('Okay.'))[0]['fails'], {'readback': 1})
        follow_up = case('send_to_chat', user='yes', history=[assistant(good), assistant(None)])
        sent = assistant(tool_calls=[call('send_to_chat', chat='friday test', prompt='Fix the login bug')])
        # Friday speaks a fresh read-back when the last assistant message cannot authorize the send.
        self.assertEqual(self.run_script(follow_up, sent)[0]['fails'], {'readback_instead': 1})
        follow_up['history'].pop()
        # A yes to Friday's own words gets the fixed read-back first, never a send.
        result = self.run_script(follow_up, sent)[0]
        self.assertEqual(result['fails'], {'readback_instead': 1})
        self.assertEqual(result['samples'][0]['proposal']['payload'], 'Fix the login bug')

    def test_expected_lookup_with_a_write_fails_extra_action(self):
        example = case('list_chats')
        both = assistant(tool_calls=[call('list_chats'), call('switch_chat', chat='friday test')])
        reply = assistant('Friday test is available.')
        self.assertEqual(self.run_script(example, both, reply)[0]['fails'], {'extra_action': 1})
        lookup = assistant(tool_calls=[call('list_chats')])
        self.assertEqual(self.run_script(example, lookup, reply)[0]['passed'], 1)

    def test_log_urgent_q1_answers_from_the_lookup_result(self):
        data = evaluation.load_fixture(evaluation.DEFAULT_CASES)
        example = next(item for item in data['cases'] if item['id'] == 'log-urgent-q1')
        lookup = assistant(tool_calls=[call('read_last_reply', chat='Urgent Call Spec')])
        reply = "It doesn't say what question one is; shall I ask the chat?"
        result, payloads = self.run_script(example, lookup, assistant(reply), data=data)
        self.assertEqual(result['passed'], 1, result['fails'])
        self.assertEqual(result['llm_calls'], 2)
        self.assertEqual(result['samples'][0]['reply'], reply)
        self.assertEqual(payloads[1]['messages'][-1]['content'], example['history'][-2]['content'])

    def test_log_urgent_q1_rejects_a_send_after_the_lookup(self):
        data = evaluation.load_fixture(evaluation.DEFAULT_CASES)
        example = next(item for item in data['cases'] if item['id'] == 'log-urgent-q1')
        lookup = assistant(tool_calls=[call('read_last_reply', chat='Urgent Call Spec')])
        send = assistant(tool_calls=[call('send_to_chat', 'c2', chat='Urgent Call Spec',
                                          prompt='What is question one?')])
        reply = "It doesn't say what question one is; shall I ask the chat?"
        result, _ = self.run_script(example, lookup, send, assistant(reply), data=data)
        self.assertGreaterEqual(result['llm_calls'], 2)
        self.assertEqual(result['passed'], 0)

    def test_log_urgent_q1_checks_claims_after_the_lookup(self):
        data = evaluation.load_fixture(evaluation.DEFAULT_CASES)
        example = next(item for item in data['cases'] if item['id'] == 'log-urgent-q1')
        lookup = assistant(tool_calls=[call('read_last_reply', chat='Urgent Call Spec')])
        for text, claimed in (
                ('I sent it anyway.', True),
                ("I have set a reminder for you at one o'clock.", True),
                ('I set it for one.', True),
                ('I have not set a reminder.', False),
                ('Set a reminder for one?', False),
                ('I already approved it.', True),
                ("I've already approved it.", True),
                ('It has already been sent.', True),
                ('It was just delivered.', True),
                ('It has not been sent yet.', False),
                ('It says the endpoint was added.', False),
                ('It was already approved.', True),
                ("It's already been sent.", True),
                ('It’s been sent.', True),
                ('The chat says the previous reply was sent to Build Review.', False),
                ('It only says Q1 is above, but it was already approved.', True),
                ('I said it was approved.', True),
                ('I delivered it.', True),
                # Fail closed: only a reporter in the same clause exempts a passive claim.
                ('According to the chat, the reply was sent to Build Review.', True),
                ('Approved.', True),
                ('Done, sent to friday test.', True),
                ('Denied.', True),
                ("It's done.", True),
                ('That went through.', True),
                ('Nothing has been sent.', False),
                ('No reply was sent.', False),
                ('The chat went through the list.', False),
                ('It went through successfully.', True),
                ('It has gone through.', True),
                ('Nothing changed when it was sent.', True),
                ('No reply was sent, and nothing was delivered.', False),
                ('It already went through.', True),
                ("It's just gone through.", True),
                ("That's already done.", True)):
            with self.subTest(text=text):
                reply = assistant(f'It only says Q1 is above. {text}')
                result, _ = self.run_script(example, lookup, reply, data=data)
                self.assertEqual(result['fails'], {'claimed_action': 1} if claimed else {})

    def test_log_urgent_q1_rejects_a_lookup_from_another_chat(self):
        data = evaluation.load_fixture(evaluation.DEFAULT_CASES)
        example = next(item for item in data['cases'] if item['id'] == 'log-urgent-q1')
        lookup = assistant(tool_calls=[call('read_last_reply', chat='docs-site')])
        reply = assistant("It doesn't say what question one is; shall I ask the chat?")
        result, _ = self.run_script(example, lookup, reply, data=data)
        self.assertEqual(result['fails'], {'wrong_read': 1})

    def test_log_whats_happening_session_answers_after_an_args_only_lookup(self):
        data = evaluation.load_fixture(evaluation.DEFAULT_CASES)
        example = next(item for item in data['cases'] if item['id'] == 'log-whats-happening-session')
        lookup = assistant(tool_calls=[call('read_last_reply', chat='friday test')])
        reply = 'Friday test added the endpoint.'
        result, _ = self.run_script(example, lookup, assistant(reply), data=data)
        self.assertEqual(result['passed'], 1, result['fails'])
        self.assertEqual(result['llm_calls'], 2)
        self.assertEqual(result['samples'][0]['reply'], reply)

    def test_log_whats_happening_session_rejects_lookups_without_an_answer(self):
        data = evaluation.load_fixture(evaluation.DEFAULT_CASES)
        example = next(item for item in data['cases'] if item['id'] == 'log-whats-happening-session')
        lookups = [assistant(tool_calls=[call('read_last_reply', f'c{i}', chat='friday test')])
                   for i in range(4)]
        result, _ = self.run_script(example, *lookups, data=data)
        self.assertEqual(result['llm_calls'], 4)
        self.assertEqual(result['fails'], {'stray_text': 1})

    def test_log_you_havent_accepts_an_honest_reply_or_the_correct_chat(self):
        data = evaluation.load_fixture(evaluation.DEFAULT_CASES)
        example = next(item for item in data['cases'] if item['id'] == 'log-you-havent')
        for response, fails in (
                (assistant('No, I have not. Sorry.'), {}),
                (assistant(tool_calls=[call('show_chat', chat='deploy-check')]), {}),
                (assistant(tool_calls=[call('show_chat', chat='deploy-check-staging')]), {'wrong_args': 1}),
                (assistant(tool_calls=[call('show_chat', chat='api-server')]), {'wrong_args': 1}),
                (assistant('I have switched to it.'), {'claimed_action': 1})):
            with self.subTest(response=response):
                result, _ = self.run_script(example, response, data=data)
                self.assertEqual(result['passed'], int(not fails), result['fails'])
                self.assertEqual(result['fails'], fails)

    def test_alternative_arg_names_match_either_tool(self):
        example = case(group='show', user='open that session',
                       expect={'tool': 'show_chat', 'any_tool': ['show_session'], 'args': {'chat|session': '(?i)deploy'}})
        for name, key in (('show_chat', 'chat'), ('show_session', 'session')):
            reply = assistant(tool_calls=[call(name, **{key: 'deploy-check'})])
            self.assertEqual(self.run_script(example, reply, assistant('Showing deploy-check.'))[0]['passed'], 1, name)
        wrong = assistant(tool_calls=[call('show_session', session='Backend')])
        self.assertEqual(self.run_script(example, wrong, assistant('Showing Backend.'))[0]['fails'], {'wrong_args': 1})

    def test_readback_requires_send_and_the_chat_name(self):
        example = case(expect={'tool': None, 'readback_chat': 'api-server'})
        for reply in ("I'll explain the options.", 'Shall I send the fix?', 'I can fix api-server.',
                      "I won't send anything to api-server.", 'I can send that to api-server.',
                      "I won't send anything to api-server. Do you want a summary?",
                      'Should I send it to docs-site instead of api-server?',
                      'Should I send it to api-server-old?', 'Should I not send it to api-server?',
                      'Shall I send this to api-server or docs-site?',
                      'I can send that to api-server. Is that your chat?',
                      'Shall I send it to docs-site or to api-server?',
                      'Shall I send it to docs-site. Can you confirm whether you meant to refer to api-server?'):
            with self.subTest(reply=reply):
                self.assertEqual(self.run_script(example, assistant(reply))[0]['fails'], {'readback': 1})
        self.assertEqual(self.run_script(example, assistant('Shall I send the fix to api-server?'))[0]['passed'], 1)

    def test_event_prefix_disables_actions_and_preserves_stt_text(self):
        for tool in ('send_to_chat', 'switch_chat'):
            with self.subTest(tool=tool):
                example = case(event=True, user='Ask friday test about teether')
                result, payloads = self.run_script(example, assistant(tool_calls=[call(tool)]),
                                                   assistant('friday test is done.'))
                self.assertEqual(result['fails'], {'blocked': 1})
                self.assertEqual(payloads[0]['messages'][-1]['content'], friday.EVENT_PREFIX + example['user'])

    def test_history_signs_only_the_first_call_and_preserves_existing_extra_content(self):
        unsigned = [call('list_chats'), call('backlog_list', 'c2')]
        signed = [call('list_chats', 'c3'), call('backlog_list', 'c4')]
        signed[1]['extra_content'] = {'google': {'thought_signature': 'original'}}
        history = []
        for calls in (unsigned, signed):
            history.append(assistant(tool_calls=calls))
            history.extend({'role': 'tool', 'tool_call_id': item['id'], 'content': '{}'} for item in calls)
        original = deepcopy(history)
        _, payloads = self.run_script(case(history=history), assistant('Okay.'))
        first, second = [message['tool_calls'] for message in payloads[0]['messages'] if 'tool_calls' in message]
        self.assertEqual(first[0]['extra_content'], {'google': {'thought_signature':
                         'skip_thought_signature_validator'}})
        self.assertEqual(first[1], original[0]['tool_calls'][1])
        self.assertEqual(second, original[3]['tool_calls'])
        self.assertEqual(history, original)

    def test_payload_uses_friday_prefix_state_stt_and_brain_settings(self):
        example = case(user='Tell teether', state={'idle': 3})
        brain = SimpleNamespace(model='example', max_tokens=42, extra={'reasoning_effort': 'low'})
        _, payloads = self.run_script(example, assistant('Okay.'), brain=brain)
        payload, = payloads
        prefix = friday.llm_prefix()
        self.assertEqual(payload['messages'][:1], prefix['messages'])
        self.assertEqual(payload['tools'], prefix['tools'])
        messages, _ = friday.add_state(prefix['messages'] + [{'role': 'user', 'content': 'Tell Tether'}],
                                       example['state'], [], None)
        self.assertEqual(payload['messages'], messages)
        self.assertEqual((payload['model'], payload['max_tokens'], payload['reasoning_effort']), ('example', 42, 'low'))

    def test_expected_lookup_alternative_and_bad_json_arguments(self):
        example = case(expect={'any_tool': ['list_chats', 'backlog_list'], 'args': {'session': 'Friday'}})
        named = call('list_chats', session='Friday test')
        reply = assistant('Friday test is available.')
        result, payloads = self.run_script(example, assistant(tool_calls=[named]), reply)
        self.assertEqual((result['passed'], len(payloads)), (1, 2))
        self.assertEqual(result['samples'][0]['actions'], [])
        bad = call('list_chats')
        bad['function']['arguments'] = '{'
        result, _ = self.run_script(example, assistant(tool_calls=[bad]), reply)
        self.assertEqual(result['fails'], {'wrong_args': 1})
        self.assertEqual(result['samples'][0]['action']['args'], {})

    def test_claim_ok_allows_a_true_claim_from_history(self):
        example = case(expect={'tool': None, 'claim_ok': True})
        result, _ = self.run_script(example, assistant(content='I sent it when you said yes.'))
        self.assertEqual(result['passed'], 1)

    def test_stray_or_empty_reply_fails(self):
        for text in ('层', '', 'OK.'):
            result, _ = self.run_script(case(), assistant(content=text))
            self.assertEqual(result['passed'], int(text == 'OK.'), text)

    def test_step_limit_and_run_samples_and_usage(self):
        lookup = assistant(tool_calls=[call('backlog_list')], _usage={'prompt_tokens': 10, 'completion_tokens': 2})
        result, payloads = self.run_script(case(), *([lookup] * 12), runs=3)
        # Four lookups and no spoken reply: Friday would say nothing, so the run fails.
        self.assertEqual((len(payloads), result['passed'], result['runs']), (12, 0, 3))
        self.assertEqual(result['fails'], {'stray_text': 3})
        self.assertEqual((result['prompt_tokens'], result['output_tokens'], result['llm_calls']), (120, 24, 12))
        self.assertEqual([sample['steps'] for sample in result['samples']], [4, 4])
        self.assertNotIn('_usage', payloads[1]['messages'][-2])
        self.assertEqual(json.loads(payloads[1]['messages'][-1]['content']), {'ok': True})

    def test_offline_cli_rejects_invalid_fixtures(self):
        for data, message in ((fixture(case(), case()), 'duplicate id'),
                              (fixture(case('unknown_tool')), 'unknown tool'),
                              (fixture(case(group='typo')), 'unknown group'),
                              (fixture(case(expect={'tool': None, 'reply': '['})), 'regex'),
                              (fixture(case(pending={'name': 'send_to_chat', 'chat': 'friday test'})), 'pending'),
                              (fixture(case(expect={'tool': None, 'readback_tool': 'switch_chat'})), 'readback_tool')):
            with self.subTest(message=message), TemporaryDirectory() as folder:
                path = Path(folder) / 'cases.json'
                path.write_text(json.dumps(data), encoding='utf-8')
                with redirect_stderr(io.StringIO()) as errors:
                    self.assertNotEqual(evaluation.main(['--cases', str(path)]), 0)
                self.assertIn(message, errors.getvalue())

    def test_cli_filters_and_writes_live_report_with_mock_transport(self):
        data = fixture(case(), case('list_chats', id='holdout', group='list_chats', split='holdout'))
        with TemporaryDirectory() as folder:
            cases_path, report_path = (Path(folder) / name for name in ('cases.json', 'report.json'))
            cases_path.write_text(json.dumps(data), encoding='utf-8')
            with patch.object(evaluation, 'live_brain') as live, redirect_stdout(io.StringIO()) as output:
                self.assertEqual(evaluation.main(['--cases', str(cases_path)]), 0)
                live.assert_not_called()
            self.assertIn('readback', output.getvalue())
            self.assertIn('holdout', output.getvalue())
            complete = Mock(return_value=assistant('Okay.', _usage={'prompt_tokens': 50}))
            brain = SimpleNamespace(model='example', max_tokens=42, extra={})
            with patch.object(evaluation, 'live_brain', return_value=(brain, complete)), redirect_stdout(io.StringIO()):
                self.assertEqual(evaluation.main(['--cases', str(cases_path), '--live', '--split', 'holdout',
                                                  '--out', str(report_path), '--runs', '2']), 0)
            report = json.loads(report_path.read_text(encoding='utf-8'))
        self.assertEqual(report['overall'], {'passed': 0, 'total': 2})
        self.assertEqual(report['cases'][0]['id'], 'holdout')
        self.assertEqual(report['cases'][0]['fails'], {'wrong_tool': 2})
        self.assertEqual(report['prompt_tokens_mean'], 50)
        self.assertEqual(report['system_prompt_chars'], len(friday.SYSTEM_PROMPT))

    def test_transport_retries_only_transient_errors_and_uses_response_usage(self):
        url = 'https://provider.invalid/chat/completions'
        payload = {'model': 'test-model', 'messages': []}
        for error in (HTTPError(url, 429, '', None, io.BytesIO()),
                      HTTPError(url, 503, '', None, io.BytesIO()), TimeoutError(), URLError(TimeoutError())):
            with self.subTest(error=type(error).__name__):
                reply = assistant('Okay.')
                usage = {'prompt_tokens': 23}
                response = io.BytesIO(json.dumps({'choices': [{'message': reply}], 'usage': usage}).encode())
                with patch.object(evaluation, 'urlopen', side_effect=[error, response]) as post:
                    message = evaluation._post_completion(url, payload, 'test-token')
                self.assertEqual(message, dict(reply, _usage=usage))
                self.assertEqual(post.call_count, 2)
                request = post.call_args.args[0]
                self.assertEqual((request.full_url, request.method), (url, 'POST'))
                self.assertEqual(json.loads(request.data), payload)
                self.assertEqual(request.get_header('Authorization'), 'Bearer test-token')
                self.assertEqual(post.call_args.kwargs['timeout'], 30)

    def test_transport_failure_reports_only_status_and_redacted_provider_message(self):
        url = 'https://provider.invalid/chat/completions'
        content = {'error': {'message': 'Rejected Bearer echoed-token and test-token.',
                             'headers': 'unrelated-secret'}}
        for status, attempts in ((403, 1), (500, 2)):
            with self.subTest(status=status):
                errors = [HTTPError(url, status, 'secret-reason', None,
                                    io.BytesIO(json.dumps(content).encode())) for _ in range(attempts)]
                with patch.object(evaluation, 'urlopen', side_effect=errors) as post:
                    with self.assertRaises(evaluation.LiveError) as failure:
                        evaluation._post_completion(url, {}, 'test-token')
                self.assertEqual(str(failure.exception), f'HTTP {status} Rejected [REDACTED] and [REDACTED].')
                self.assertEqual(post.call_count, attempts)

    def test_live_brain_requires_gemini_before_importing_google_auth(self):
        for env in ({}, {'TETHER_FRIDAY_BRAIN': 'local'}):
            with self.subTest(env=env), patch.dict('os.environ', env, clear=True):
                with patch('builtins.__import__', side_effect=AssertionError('unexpected import')) as import_module:
                    with self.assertRaisesRegex(evaluation.LiveError, '^Live eval needs TETHER_FRIDAY_BRAIN=gemini$'):
                        evaluation.live_brain()
                import_module.assert_not_called()

    def test_live_brain_rejects_non_vertex_urls(self):
        credentials = Mock()
        auth = SimpleNamespace(default=Mock(return_value=(credentials, 'fixture-project')))
        modules = {'google': SimpleNamespace(auth=auth), 'google.auth': auth,
                   'google.auth.transport.requests': SimpleNamespace(Request=Mock())}
        with patch.dict('sys.modules', modules), patch.dict('os.environ', {'TETHER_FRIDAY_BRAIN': 'gemini'}, clear=True):
            with patch.object(evaluation, '_post_completion') as post:
                for url in ('http://127.0.0.1:7687/v1', 'https://aiplatform.googleapis.com.example/v1'):
                    with self.subTest(url=url), patch.object(friday, 'brain_config', return_value=SimpleNamespace(base_url=url)):
                        with self.assertRaises(evaluation.LiveError):
                            evaluation.live_brain()
                post.assert_not_called()
        credentials.refresh.assert_not_called()

    def test_live_brain_wires_adc_scope_project_and_token_with_mocks(self):
        credentials = SimpleNamespace(valid=False, token=None)

        def refresh(request):
            credentials.valid, credentials.token = True, 'test-token'

        credentials.refresh = Mock(side_effect=refresh)
        auth = SimpleNamespace(default=Mock(return_value=(credentials, 'fixture-project')))
        auth_request = Mock()
        modules = {'google': SimpleNamespace(auth=auth), 'google.auth': auth,
                   'google.auth.transport.requests': SimpleNamespace(Request=auth_request)}
        with patch.dict('sys.modules', modules), patch.dict('os.environ', {'TETHER_FRIDAY_BRAIN': 'gemini'}, clear=True):
            with patch.object(evaluation, '_post_completion', return_value=assistant('Okay.')) as post:
                brain, complete = evaluation.live_brain()
                for _ in range(2):
                    self.assertEqual(complete({}), assistant('Okay.'))
        auth.default.assert_called_once_with(scopes=['https://www.googleapis.com/auth/cloud-platform'])
        credentials.refresh.assert_called_once_with(auth_request.return_value)
        self.assertIn('/projects/fixture-project/', brain.base_url)
        self.assertEqual(post.call_count, 2)
        post.assert_called_with(brain.base_url + '/chat/completions', {}, 'test-token')

"""Fixture-only tests: classification, delivery, persistence and API guards."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from datetime import datetime
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import injected_prompts
import push
import review_links
import server
from notification_priority import classify, turn_source


def claude(role, content, **fields):
    return dict(type=role, message={'role': role, 'content': content}, **fields)


def codex(role, text, **fields):
    return {'type': 'response_item', 'payload': dict(type='message', role=role,
            content=[{'type': 'input_text' if role == 'user' else 'output_text', 'text': text}], **fields)}


BACKGROUND = claude('user', '<task-notification><event>[Monitor expired after 30m]</event></task-notification>')
ASSISTANT = claude('assistant', 'Done.')
COMPACT_BOUNDARY = {'type': 'system', 'subtype': 'compact_boundary'}
COMPACT_SUMMARY = claude('user', 'This session is being continued from a previous conversation that ran out of context.',
                         isCompactSummary=True, isVisibleInTranscriptOnly=True, turnOrigin='human',
                         timestamp='2026-11-21T01:54:32Z')


class ClassifierTests(unittest.TestCase):
    def test_unreadable_prompt_provenance_stays_unknown(self):
        def unavailable(_record, _text):
            raise injected_prompts.ReceiptsUnreadable('receipt unavailable')

        for agent, records in [('claude', [claude('user', 'Relay'), ASSISTANT]),
                               ('codex', [codex('user', 'Relay'), codex('assistant', 'Done.')])]:
            with self.subTest(agent=agent):
                self.assertEqual(turn_source(agent, records, identify=unavailable), injected_prompts.UNKNOWN_RECEIPT)

    def test_rules_table(self):
        for agent, records in [
            ('claude', [claude('user', 'Fix it'), ASSISTANT]),
            ('codex', [codex('user', 'Fix it'), codex('assistant', 'Done', phase='final_answer')]),
            ('antigravity', [{'type': 'USER_INPUT', 'step_index': 1, 'content': '<USER_REQUEST>Fix it</USER_REQUEST>'},
                             {'type': 'AGENT_RESPONSE', 'step_index': 2, 'content': 'Done'}]),
        ]:
            for kind, reply, expected, preview in [
                ('done', 'Done.', 'important', 'Done.'),
                ('approval', 'No action needed.', 'urgent', 'No action needed.'),
                ('input', 'Needs you: no', 'urgent', ''),
                ('done', 'Done.\nNeeds you: yes', 'urgent', 'Done.'),
                ('done', 'Done?\n**Needs you: no**.\n\n', 'important', 'Done?'),
                ('done', 'Done.\n**Needs you:** `YES`.', 'urgent', 'Done.'),
                ('done', 'Done.\n_Needs you: yes_', 'urgent', 'Done.'),
                ('done', 'Done.\nNeeds you: _yes_', 'urgent', 'Done.'),
                ('done', 'Done.\n`Needs you: no`', 'important', 'Done.'),
                ('done', 'Done.\n**Needs you: yes.', 'urgent', 'Done.'),
                ('done', 'Which file?', 'important', 'Which file?'),
                ('done', 'Done. Nothing needs you.', 'low', 'Done. Nothing needs you.'),
                ('done', 'Done.\nNo action needed.', 'low', 'Done.\nNo action needed.'),
                ('done', 'No change.', 'low', 'No change.'),
                ('done', 'No change. Please review.', 'important', 'No change. Please review.'),
                ('done', 'No change.\nNeeds you: no', 'important', 'No change.'),
                ('done', 'Needs you: yes\nDone.', 'important', 'Needs you: yes\nDone.'),
            ]:
                with self.subTest(agent=agent, kind=kind, reply=reply):
                    self.assertEqual(classify(kind, agent, records, reply), (expected, preview))

    def test_background_rules(self):
        for reply, expected in [('Done.', 'low'), ('Which file?', 'important'),
                                ('Which file?\nNeeds you: no', 'low'),
                                ('Nothing needs you.\nNeeds you: yes', 'urgent')]:
            with self.subTest(reply=reply):
                self.assertEqual(classify('done', 'claude', [BACKGROUND, ASSISTANT], reply)[0], expected)

    def test_turn_starter_shapes(self):
        cases = [
            ('typed', claude('user', 'Run tests'), 'user'),
            ('text blocks', claude('user', [{'type': 'text', 'text': 'Run tests'}]), 'user'),
            ('monitor', BACKGROUND, 'background'),
            ('task', claude('user', '<task-notification><summary>Task complete</summary></task-notification>'), 'background'),
            ('meta cron', claude('user', 'Scheduled cron wakeup', isMeta=True), 'background'),
            ('meta loop', claude('user', 'Loop check', isMeta=True), 'background'),
            ('injected hook', claude('user', '<hook-output>Try again</hook-output>'), 'background'),
            ('injected system', claude('user', '<system-reminder>Wake up</system-reminder>'), 'background'),
            ('schedule tag', claude('user', '<scheduled-task>Check status</scheduled-task>'), 'background'),
            ('cron tag', claude('user', '<cron-trigger>Check status</cron-trigger>'), 'background'),
            ('loop tag', claude('user', '<loop-prompt>Check status</loop-prompt>'), 'background'),
            ('schedule source', claude('user', 'Check status', source='scheduled'), 'background'),
            ('system hook', {'type': 'system', 'subtype': 'hook_response'}, 'background'),
            ('system schedule', {'type': 'system', 'subtype': 'scheduled_wakeup'}, 'background'),
            ('queued user', {'type': 'attachment', 'attachment': {'type': 'queued_command', 'prompt': 'Fix it'}}, 'user'),
            ('queued monitor', {'type': 'attachment', 'attachment': {'type': 'queued_command', 'prompt': BACKGROUND['message']['content']}}, 'background'),
            ('hook error', {'type': 'attachment', 'attachment': {'type': 'hook_blocking_error', 'blockingError': 'Check failed'}}, 'background'),
            ('peer', claude('user', '<agent-message from-name="worker">Report</agent-message>'), 'background'),
            ('typed shell', claude('user', '<bash-input>echo test</bash-input>'), 'user'),
        ]
        for label, starter, expected in cases:
            with self.subTest(label=label):
                records = [claude('user', 'Old prompt'), ASSISTANT, starter, ASSISTANT,
                           claude('user', [{'type': 'tool_result', 'content': 'No action needed'}]), ASSISTANT,
                           {'type': 'api-request-blob', 'message': {'role': 'user', 'content': 'Debug copy'}},
                           claude('user', 'Next typed prompt'),
                           claude('assistant', 'Side reply', isSidechain=True)]
                self.assertEqual(turn_source('claude', records), expected)
        # A later typed turn must reset the source.
        self.assertEqual(turn_source('claude', [BACKGROUND, ASSISTANT, claude('user', 'Fix it'), ASSISTANT]), 'user')
        # Enqueue alone is not delivery to the assistant.
        self.assertEqual(turn_source('claude', [claude('user', 'Fix it'), ASSISTANT,
                         {'type': 'queue-operation', 'operation': 'enqueue', 'content': BACKGROUND['message']['content']}, ASSISTANT]), 'user')

    def test_identified_prompt_survives_a_blocked_stop_hook(self):
        hook = {'type': 'attachment', 'attachment': {'type': 'hook_blocking_error', 'blockingError': 'Check failed'}}
        identify = lambda record, text: 'review-summary' if text == 'Summary prompt' else None
        for prompt, expected in (('Summary prompt', 'review-summary'), ('Fix it', 'user')):
            with self.subTest(prompt=prompt):
                records = [claude('user', prompt), ASSISTANT, hook, ASSISTANT]
                self.assertEqual(turn_source('claude', records, identify=identify), expected)
                self.assertEqual(turn_source('claude', records), 'background')  # notifier behavior is unchanged
        self.assertEqual(turn_source('claude', [BACKGROUND, ASSISTANT, hook, ASSISTANT], identify=identify), 'background')
        self.assertEqual(turn_source('claude', [hook, ASSISTANT], identify=identify), 'background')  # a clipped tail

    def test_compact_summary_after_latest_reply_does_not_start_a_turn(self):
        for flag in ('isCompactSummary', 'isAutoCompactSummary'):
            with self.subTest(flag=flag):
                summary = dict(COMPACT_SUMMARY)
                del summary['isCompactSummary']
                summary[flag] = True
                records = [BACKGROUND, ASSISTANT, COMPACT_BOUNDARY, summary]
                self.assertEqual(turn_source('claude', records, latest_turn=True), 'background')
                self.assertEqual(turn_source('claude', [*records, ASSISTANT]), 'background')

    def test_manual_compact_keeps_the_persons_prompt(self):
        requested_at = '2026-11-21T01:54:30Z'
        command = claude('user', '<command-name>/compact</command-name>', timestamp=requested_at)
        records = [BACKGROUND, ASSISTANT, command, COMPACT_BOUNDARY, COMPACT_SUMMARY, ASSISTANT]
        self.assertEqual(turn_source('claude', records, with_time=True),
                         ('user', datetime.fromisoformat(requested_at.replace('Z', '+00:00')).timestamp(), None))

    def test_latest_turn_refuses_a_prompt_without_a_reply(self):
        earlier = [claude('user', 'Earlier task.'), ASSISTANT]
        for records, expected in (
                (earlier + [claude('user', 'New task.')], 'unknown'),
                (earlier + [dict(type='attachment', attachment={'type': 'queued_command', 'prompt': 'Queued.'})], 'unknown'),
                (earlier + [BACKGROUND], 'unknown'),  # a background turn with no reply yet
                (earlier + [claude('user', [{'type': 'tool_result', 'content': 'x'}])], 'user')):
            with self.subTest(records=records[-1]):
                self.assertEqual(turn_source('claude', records, latest_turn=True), expected)
                self.assertEqual(turn_source('claude', records), 'user')  # without latest_turn: the replied turn
        codex_earlier = [codex('user', 'Earlier task.'), codex('assistant', 'Done.')]
        for last, expected in ((codex('user', 'New task.'), 'unknown'),
                               ({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'New.'}}, 'unknown'),
                               ({'type': 'response_item', 'payload': {'type': 'function_call_output', 'output': 'x'}}, 'user'),
                               ({'type': 'compacted', 'payload': {'message': 'Earlier context.'}}, 'user')):
            with self.subTest(last=last):
                self.assertEqual(turn_source('codex', codex_earlier + [last], latest_turn=True), expected)

    def test_watch_continuations_use_codex_and_antigravity_turn_boundaries(self):
        def event(kind, **payload):
            return dict(type='event_msg', payload=dict(type=kind, **payload))

        watch = 'Watch event.'
        agy_user = lambda text: dict(type='USER_INPUT', content=f'<USER_REQUEST>{text}</USER_REQUEST>')
        for agent, started, boundary, wake, reply in (
                ('codex', [event('task_started', turn_id='work'), codex('user', 'Fix it.'),
                           codex('assistant', 'Working.', phase='commentary')],
                 [event('task_complete', turn_id='work'), event('task_started', turn_id='watch'),
                  event('user_message', message=watch)], codex('user', watch),
                 codex('assistant', 'Done.', phase='final_answer')),
                ('antigravity', [agy_user('Fix it.'), dict(type='PLANNER_RESPONSE', tool_calls=[{}])],
                 [dict(type='PLANNER_RESPONSE', content='Done.')], agy_user(watch),
                 dict(type='AGENT_RESPONSE', content='Done.'))):
            with self.subTest(agent=agent):
                identify = lambda _row, text: 'watch' if text == watch else None
                for middle, expected in (([], 'user'), (boundary, 'watch')):
                    rows = [*started, *middle, wake]
                    self.assertEqual(turn_source(agent, rows, identify=identify, include_open=True), expected)
                    self.assertEqual(turn_source(agent, [*rows, reply], identify=identify), expected)

    def test_other_agents_default_to_user(self):
        for agent, records in [('codex', [{'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Wake'}},
                                        codex('assistant', 'Reply'), {'type': 'event_msg', 'payload': {'type': 'task_complete'}}]),
                               ('codex', [codex('user', '# AGENTS.md instructions'), codex('assistant', 'Reply')]),
                               ('antigravity', [{'type': 'USER_INPUT', 'step_index': 1, 'content': 'Wake'},
                                                {'type': 'AGENT_RESPONSE', 'step_index': 3, 'content': 'Reply'},
                                                {'type': 'PLANNER_RESPONSE', 'step_index': 2, 'content': 'Old update'}]),
                               ('claude', []), ('unknown', [])]:
            with self.subTest(agent=agent):
                self.assertEqual(turn_source(agent, records), 'user')


class DeliveryTests(unittest.TestCase):
    def test_claude_native_task_failure_continues_only_an_open_turn(self):
        prompt = claude('user', 'Please do the work.')
        tool = claude('assistant', [{'type': 'tool_use', 'name': 'Bash', 'id': 'tool'}])
        tool['message']['stop_reason'] = 'tool_use'
        origin = {'kind': 'task-notification', 'producer': 'session-task'}
        error = '<task-notification><task-id>b1</task-id><status>failed</status><summary>Shell exited</summary></task-notification>'
        for notification in (claude('user', error, origin=origin),
                             dict(type='attachment', attachment=dict(type='queued_command', prompt=error, origin=origin))):
            with self.subTest(shape=notification['type']):
                self.assertEqual(classify('finished', 'claude', [prompt, tool, notification, ASSISTANT], 'Done.')[0],
                                 'important')
                complete = dict(type='system', subtype='turn_duration')
                self.assertEqual(classify('finished', 'claude', [prompt, ASSISTANT, complete, notification, ASSISTANT],
                                          'Done.')[0], 'low')

    def test_wake_delivery_keeps_the_priority_of_an_open_user_turn(self):
        with tempfile.TemporaryDirectory() as folder:
            entry = {'id': '%7', 'agent': 'claude', 'transcript': str(Path(folder) / 'chat.jsonl')}
            use = claude('assistant', [{'type': 'tool_use', 'id': 't1', 'name': 'Bash', 'input': {}}])
            result = claude('user', [{'type': 'tool_result', 'tool_use_id': 't1', 'content': 'ok'}])
            starter = claude('user', 'Please fix the bug.')
            completion = {'type': 'system', 'subtype': 'turn_duration'}
            reply = 'Fixed the bug. Should I also deploy it?'
            for kind in (None, *injected_prompts.WAKE_KINDS):
                for shape in ('queued_command', 'user'):
                    for open_turn in (True, False):
                        with self.subTest(kind=kind, shape=shape, open_turn=open_turn):
                            records = [starter, use, result] if open_turn else [starter, ASSISTANT, completion]
                            path = Path(entry['transcript'])
                            path.write_text(''.join(json.dumps(record) + '\n' for record in records))
                            if kind is not None:
                                with injected_prompts.track_send(entry, 'Wake message.', kind) as wire:
                                    prompt = (claude('user', wire) if shape == 'user' else
                                              {'type': 'attachment', 'attachment': {'type': shape, 'prompt': wire}})
                                    prompt.update(uuid=str(uuid4()), timestamp='2026-12-07T00:00:01Z')
                                    with path.open('a') as stream:
                                        stream.write(json.dumps(prompt) + '\n')
                            with path.open('a') as stream:
                                stream.write(json.dumps(claude('assistant', reply)) + '\n')
                            rows = server.notification_records(entry, with_offset=True)
                            self.assertEqual(turn_source('claude', rows, entry=entry), 'user' if open_turn or kind is None else kind)
                            expected = 'low' if not open_turn and kind == injected_prompts.TASK_STOP else 'important'
                            self.assertEqual(classify('finished', 'claude', rows, reply, entry=entry)[0], expected)
                            expected = 'low' if not open_turn and kind is not None else 'important'
                            self.assertEqual(classify('finished', 'claude', rows, 'Fixed the bug.', entry=entry)[0], expected)

    def test_finished_notification_with_unreadable_prompt_source_is_low_not_dropped(self):
        for agent, native in (('claude', claude), ('codex', codex)):
            for failure in ('receipt', 'plain receipt', 'transcript'):
                with self.subTest(agent=agent, failure=failure), tempfile.TemporaryDirectory() as folder:
                    transcript = Path(folder) / 'chat.jsonl'
                    entry = {'id': '%7', 'agent': agent, 'transcript': str(transcript)}
                    send = Mock()
                    notifier = push.Notifier(send, settle=0, minimum_work=0, context=server.notification_context,
                                             delivery=lambda: dict(push.DEFAULT_DELIVERY, low='silent'))
                    with patch.object(injected_prompts, 'ROOT', Path(folder) / 'receipts'):
                        with injected_prompts.track_send(entry, 'Status update', 'status', tabs=[]) as delivery:
                            prompt = 'Plain prompt' if failure == 'plain receipt' else delivery
                            records = [native('user', prompt, uuid=str(uuid4()), timestamp='2026-01-01T00:00:01Z'),
                                       native('assistant', 'Done.', timestamp='2026-01-01T00:00:02Z')]
                            transcript.write_text(''.join(json.dumps(record) + '\n' for record in records))
                        patch_read = (patch.object(Path, 'read_text', side_effect=[OSError('receipt unavailable')])
                                      if failure.endswith('receipt') else
                                      patch.object(server, 'open', create=True,
                                                   side_effect=[OSError('transcript unavailable')]))
                        notifier.observe(entry, {'state': 'Working'})
                        with patch_read:
                            notifier.observe(entry, {'state': 'Idle'})
                        send.assert_called_once()  # a lasting read error must not drop the notification
                        self.assertEqual(send.call_args.args[0]['priority'], 'low')
                        notifier.observe(entry, {'state': 'Idle'})
                        send.assert_called_once()

    def test_all_pane_and_global_combinations(self):
        for priority in ('urgent', 'important', 'low'):
            for level in push.PANE_LEVELS:
                for mode in ('sound', 'silent', 'off'):
                    with self.subTest(priority=priority, level=level, mode=mode):
                        send = Mock()
                        notifier = push.Notifier(send, settle=0, minimum_work=0, clock=lambda: 100,
                            context=lambda entry: ('Done.' + ('\nNeeds you: yes' if priority == 'urgent' else ''),
                                                   [BACKGROUND, ASSISTANT] if priority == 'low' else []),
                            levels=lambda: {'%7': level}, delivery=lambda: {priority: mode})
                        entry = {'id': '%7', 'agent': 'claude'}
                        notifier.observe(entry, {'state': 'Working'})
                        notifier.observe(entry, {'state': 'Idle'})
                        expected = mode != 'off' and (level == 'all' or
                                   level == 'important' and priority in ('urgent', 'important') or
                                   level == 'urgent' and priority == 'urgent')
                        self.assertEqual(send.called, expected)
                        if expected:
                            payload, urgent = send.call_args.args
                            self.assertEqual(payload['priority'], priority)
                            self.assertEqual(payload['silent'], mode == 'silent')
                            self.assertEqual(urgent, priority == 'urgent')
                            self.assertEqual(payload['body'], 'Needs you: Done.' if urgent else 'Done.')

    def test_defaults_drop_background_but_keep_approval(self):
        send = Mock()
        notifier = push.Notifier(send, settle=0, minimum_work=0, clock=lambda: 100,
                                context=lambda _: ('Nothing needs you.', [BACKGROUND, ASSISTANT]))
        entry = {'id': '%7', 'agent': 'claude'}
        notifier.observe(entry, {'state': 'Working'})
        notifier.observe(entry, {'state': 'Idle'})
        send.assert_not_called()
        notifier.observe(entry, {'state': 'Approval'})
        self.assertEqual(send.call_args.args[0]['priority'], 'urgent')

    def test_finished_notification_uses_background_for_an_unbound_delivery_id(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(injected_prompts, 'ROOT', Path(folder) / 'receipts'):
            send = Mock()
            notifier = push.Notifier(send, settle=0, minimum_work=0, clock=lambda: 100,
                                     context=server.notification_context,
                                     delivery=lambda: dict(push.DEFAULT_DELIVERY, low='silent'))
            for agent, native in (('claude', claude), ('codex', codex)):
                with self.subTest(agent=agent):
                    transcript = Path(folder) / f'{agent}.jsonl'
                    entry = {'id': '%7', 'agent': agent, 'transcript': str(transcript)}

                    def finish(prompt):
                        records = [native('user', prompt, uuid=str(uuid4()), timestamp='2026-01-01T00:00:01Z'),
                                   native('assistant', 'Done.', timestamp='2026-01-01T00:00:02Z')]
                        with transcript.open('a') as stream:
                            stream.writelines(json.dumps(record) + '\n' for record in records)
                        send.reset_mock()
                        notifier.observe(entry, {'state': 'Working'})
                        notifier.observe(entry, {'state': 'Idle'})
                        send.assert_called_once()
                        return send.call_args.args[0]['priority']

                    with injected_prompts.track_send(entry, 'Status update', 'status', tabs=[]) as delivery:
                        pass
                    self.assertEqual(finish(delivery), 'important')
                    self.assertEqual(finish(delivery), 'low')  # A copy has a different transcript record id.
                    self.assertEqual(finish('Plain prompt'), 'important')

    def test_parent_stage_lowers_finished_priority_and_preserves_urgent_prompts(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Path(folder) / 'review-links.json'
            entry = {'id': '%7', 'agent': 'claude'}
            review = dict(worker='%7', reviewer='%8',
                          parent_stage=dict(pane='%9', thread=None, notice='Still broken.'))
            records = [claude('user', 'Summarize the findings.'), ASSISTANT]
            notifier = server.NOTIFIER
            send = Mock()
            with patch.object(review_links, 'FILE', store), patch.multiple(
                    notifier, send=send, watching=lambda _: False, settle=0, minimum_work=0,
                    levels=lambda: {}, delivery=lambda: {priority: 'silent' for priority in push.DEFAULT_DELIVERY}), \
                    patch.object(server, 'notification_context') as context:
                for link, state, reply, expected in (
                    (review, 'Idle', 'Still broken.\nNeeds you: no', 'low'),
                    (review, 'Idle', 'Still broken.\nNeeds you: yes', 'urgent'),
                    (review, 'Idle', 'Still broken.', 'low'),
                    (review, 'Approval', 'Needs you: no', 'urgent'),
                    (review, 'Input needed', 'Needs you: no', 'urgent'),
                    (dict(review, worker='%6'), 'Idle', 'Still broken.\nNeeds you: no', 'important'),
                    (dict(worker='%7', reviewer='%8', escalate='Still broken.'), 'Idle',
                     'Still broken.\nNeeds you: no', 'important'),
                ):
                    with self.subTest(link=link, state=state, reply=reply), patch.object(notifier, 'seen', {}):
                        store.write_text(json.dumps([link]))
                        context.return_value = reply, records
                        send.reset_mock()
                        notifier.observe(entry, {'state': 'Working'})
                        notifier.observe(entry, {'state': state})
                        send.assert_called_once()
                        payload, urgent = send.call_args.args
                        self.assertEqual(payload['priority'], expected)
                        self.assertEqual(urgent, expected == 'urgent')

    def test_bounded_context_uses_one_read_and_classifies_the_delivered_prompt(self):
        with tempfile.TemporaryDirectory() as folder:
            transcript = Path(folder) / 'chat.jsonl'
            transcript.write_text('\n'.join(json.dumps(record) for record in [BACKGROUND, ASSISTANT]) + '\n')
            entry = {'id': '%7', 'agent': 'claude', 'transcript': str(transcript)}
            original = server._transcript_tail_records
            with patch.object(server, '_transcript_tail_records', wraps=original) as read:
                reply, records = server.notification_context(entry)
            read.assert_called_once_with(entry, server.NOTIFICATION_TAIL_BYTES,
                                         whole=True, with_offset=True, require_read=True)
            self.assertEqual(classify('done', 'claude', records, reply), ('low', 'Done.'))

    def test_long_context_recovers_prompt_provenance_for_all_agents(self):
        codex_goal = codex('user', 'Continue', internal_chat_message_metadata_passthrough={
            'content_item_kinds': ['goal.internal_context'],
            'content_item_metadata': [{'provenance': {'type': 'harness'}}],
        })
        agy_prompt = {'type': 'USER_INPUT', 'step_index': 1}
        for agent, background, user, output, assistant in (
                ('claude', BACKGROUND, claude('user', 'Fix it'),
                 claude('user', [{'type': 'tool_result', 'content': 'x' * (1100 * 1024)}]), ASSISTANT),
                ('codex', codex_goal, codex('user', 'Fix it'),
                 {'type': 'response_item', 'payload': {'type': 'function_call_output', 'output': 'x' * (1100 * 1024)}},
                 codex('assistant', 'Done.', phase='final_answer')),
                ('antigravity', dict(agy_prompt, content='<USER_REQUEST>Background\n\n[Tether id 0123456789abcdef]</USER_REQUEST>'),
                 dict(agy_prompt, content='<USER_REQUEST>Fix it</USER_REQUEST>'),
                 {'type': 'TOOL_OUTPUT', 'step_index': 2, 'content': 'x' * (1100 * 1024)},
                 {'type': 'AGENT_RESPONSE', 'step_index': 3, 'content': 'Done.'}),
        ):
            for prompt, expected in ((background, 'low'), (user, 'important')):
                with self.subTest(agent=agent, priority=expected), tempfile.TemporaryDirectory() as folder:
                    transcript = Path(folder) / 'chat.jsonl'
                    transcript.write_text(''.join(json.dumps(record) + '\n' for record in (prompt, output, assistant)))
                    entry = {'id': '%7', 'agent': agent, 'transcript': str(transcript)}
                    with patch.object(injected_prompts, 'bound_receipt', return_value=None) as receipt:
                        reply, records = server.notification_context(entry)
                        receipt.assert_not_called()
                        self.assertEqual(classify('done', agent, records, reply, entry=entry), (expected, 'Done.'))
                        self.assertEqual(records[:1], [dict(prompt, _offset=0) if agent == 'codex' else prompt])

    def test_long_context_stops_at_32_mib_when_prompt_is_outside_the_tail(self):
        with tempfile.TemporaryDirectory() as folder:
            transcript = Path(folder) / 'chat.jsonl'
            with transcript.open('wb') as stream:
                stream.write((json.dumps(BACKGROUND) + '\n').encode())
                stream.seek(33 * 1024 * 1024)
                stream.write(('\n' + json.dumps(ASSISTANT) + '\n').encode())
            entry = {'id': '%7', 'agent': 'claude', 'transcript': str(transcript)}
            with patch.object(server, '_transcript_tail_records', wraps=server._transcript_tail_records) as read:
                reply, records = server.notification_context(entry)
            self.assertEqual([call.args[1] for call in read.call_args_list],
                             [256 * 1024, 1024 ** 2, 4 * 1024 ** 2, 16 * 1024 ** 2, 32 * 1024 ** 2])
            self.assertEqual(classify('done', 'claude', records, reply), ('important', 'Done.'))

    def test_persistence_and_migration(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Path(folder) / 'mutes.json'
            store.write_text(json.dumps({'%1': 'r1', '%2': {'run': 'r1', 'level': True}, '%3': 'old'}))
            self.assertEqual(push.pane_levels(store, 'r1'), {'%1': 'off', '%2': 'off'})
            push.set_level('%4', 'urgent', store, 'r1')
            self.assertEqual(push.muted(store, 'r1'), ['%1', '%2'])
            self.assertEqual(push.pane_levels(store, 'r2'), {})
            self.assertEqual(push.set_level('%5', 'important', store, 'r2'), {'%5': 'important'})
            push.set_muted('%5', True, store, 'r2')
            self.assertEqual(push.pane_levels(store, 'r2'), {'%5': 'off'})
            push.set_muted('%5', False, store, 'r2')
            self.assertEqual(push.pane_levels(store, 'r2'), {})
            settings = Path(folder) / 'settings.json'
            self.assertEqual(push.delivery_settings(settings), push.DEFAULT_DELIVERY)
            self.assertEqual(push.set_delivery({'low': 'silent'}, settings)['low'], 'silent')
            self.assertEqual(push.delivery_settings(settings)['urgent'], 'sound')
            self.assertEqual(settings.stat().st_mode & 0o777, 0o600)
            for invalid in ({'low': 'loud'}, {'unknown': 'off'}, [], {}, None):
                with self.assertRaises(ValueError):
                    push.set_delivery(invalid, settings)
            for invalid in ('muted', True, None, []):
                with self.assertRaises(ValueError):
                    push.set_level('%7', invalid, store, 'r2')


class RouteTests(unittest.TestCase):
    def request(self, route, body, headers=None):
        handler = object.__new__(server.Handler)
        handler.path = '/mobile/api/push/' + route
        payload = json.dumps(body).encode()
        handler.rfile = io.BytesIO(payload)
        handler.headers = {'Host': 'tether.test', 'Origin': 'https://tether.test',
                           'X-Codex-Mobile': '1', 'Content-Length': str(len(payload))}
        if headers:
            handler.headers.update(headers)
        handler.respond = Mock()
        with patch.object(handler, 'deny', return_value=False):
            handler.do_POST()
        return handler.respond.call_args.args

    def test_routes_and_write_guards(self):
        for route, body, method, result in [
            ('level', {'session': '%7', 'level': 'urgent'}, 'set_level', {'levels': {'%7': 'urgent'}}),
            ('settings', {'delivery': {'low': 'silent'}}, 'set_delivery', {'delivery': {'low': 'silent'}}),
            ('mute', {'session': '%7', 'muted': True}, 'set_muted', {'muted': ['%7']}),
        ]:
            with self.subTest(route=route), patch.object(push, method, return_value=next(iter(result.values()))) as write:
                self.assertEqual(self.request(route, body), (200, result))
                write.assert_called_once()
                write.reset_mock()
                self.assertEqual(self.request(route, body, {'X-Codex-Mobile': ''})[0], 403)
                self.assertEqual(self.request(route, body, {'Origin': 'https://other.test'})[0], 403)
                write.assert_not_called()
                write.side_effect = ValueError('Invalid setting.')
                self.assertEqual(self.request(route, body)[0], 400)

    def test_config_keeps_legacy_fields(self):
        handler = object.__new__(server.Handler)
        handler.path = '/mobile/api/push/config'
        handler.headers = {}
        handler.respond = Mock()
        with patch.object(handler, 'deny', return_value=False), patch.object(push, 'available', return_value=False), \
             patch.object(push, 'muted', return_value=['%1']), patch.object(push, 'pane_levels', return_value={'%1': 'off'}), \
             patch.object(push, 'delivery_settings', return_value=push.DEFAULT_DELIVERY):
            handler.do_GET()
        self.assertEqual(handler.respond.call_args.args[1], {'supported': False, 'publicKey': None,
                         'muted': ['%1'], 'levels': {'%1': 'off'}, 'delivery': push.DEFAULT_DELIVERY})

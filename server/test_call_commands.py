import unittest_isolated  # noqa: F401 (isolate before importing the server)
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from functools import partial
from io import BytesIO, StringIO
from itertools import count
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

import attention
import call_commands
import call_worker
import call_commands_eval
from own_time import own_time
import server
import teams_replies
import terminal_input as terminal


KOLKATA = ZoneInfo('Asia/Kolkata')
NEW_YORK = ZoneInfo('America/New_York')
TARGET = {'pane': '%7', 'thread': 'thread-a', 'ask_id': 'ask-a'}


def stamp(value):
    return datetime.fromisoformat(value).timestamp()


NOW = stamp('2026-11-22T14:40:00+05:30')


def interpret(action, *, now=NOW, zone=KOLKATA, **fields):
    return call_commands.interpret('short reply', now=now, zone=zone,
                                   classify=lambda *_: {'action': action, **fields})


class InterpretTest(unittest.TestCase):
    def test_bypasses_and_cheap_guards_do_not_call_worker(self):
        worker = mock.Mock(side_effect=AssertionError)
        for text, expected in (
            ('sEnD:  later', 'later'), ('AGENT: please\ncontinue', 'please\ncontinue'),
            ('x' * 201, None), ('thanks\n', None), ('a\u2028b', None),
            ('a ```code```', None), ('~~~code~~~', None),
        ):
            with self.subTest(text=text):
                command = call_commands.interpret(text, now=NOW, zone=KOLKATA, classify=worker)
                self.assertEqual((command.action, command.answer_text), ('answer', expected))
        worker.assert_not_called()

    def test_worker_gets_original_short_text_and_local_time(self):
        for zone, local in ((KOLKATA, '2026-11-22T14:40:00+05:30'),
                            (NEW_YORK, '2026-11-22T04:10:00-05:00')):
            with self.subTest(zone=zone):
                worker = mock.Mock(return_value={'action': 'answer'})
                text = 'x' * 200
                self.assertEqual(call_commands.interpret(text, now=NOW, zone=zone, classify=worker).action, 'answer')
                worker.assert_called_once_with(text, local, '')

    def test_snooze_default_and_valid_custom_minutes(self):
        for fields, minutes in (({}, 120), ({'minutes': 90}, 90), ({'minutes': 1}, 1), ({'minutes': 1440}, 1440)):
            with self.subTest(fields=fields):
                self.assertEqual(interpret('snooze', **fields).until, NOW + minutes * 60)

    def test_worker_span_formats_work_for_snooze_and_dnd(self):
        # call_worker allows minutes or a local ISO until for both actions ("no calls for 3 hours").
        for action in ('snooze', 'dnd'):
            with self.subTest(action=action):
                self.assertEqual(interpret(action, minutes=180).until, NOW + 180 * 60)
                self.assertEqual(interpret(action, until='2026-11-22T18:00').until, stamp('2026-11-22T18:00:00+05:30'))
                self.assertEqual(interpret(action, until='2026-11-23T14:40:01').question, call_commands.UNTIL_QUESTION)
                with self.assertRaises(call_commands.BrainDown):
                    interpret(action, minutes=30, until='2026-11-22T18:00')
        self.assertEqual(interpret('dnd').question, call_commands.UNTIL_QUESTION)

    def test_invalid_snooze_and_worker_schema_fail_privately(self):
        for value in (None, [], {'action': []}, {'action': 'private reply'}, {'action': 'unsure', 'question': []},
                      *({'action': action, 'minutes': value} for action in ('snooze', 'dnd') for value in (True, None, '90', 0, 1441, 1.5))):
            with self.subTest(value=value):
                with self.assertRaisesRegex(call_commands.BrainDown, '^Command worker unavailable\\.$'):
                    call_commands.interpret('private reply', now=NOW, zone=KOLKATA, classify=lambda *_: value)

    def test_dnd_accepts_future_local_time_or_offset_up_to_24_hours(self):
        for until, expected in (('2026-11-22T18:00', '2026-11-22T18:00:00+05:30'),
                                ('2026-11-22T12:30:00Z', '2026-11-22T18:00:00+05:30'),
                                ('2026-11-23T14:40:00+05:30', '2026-11-23T14:40:00+05:30')):
            with self.subTest(until=until):
                self.assertEqual(interpret('dnd', until=until).until, stamp(expected))

    def test_dnd_asks_back_for_missing_invalid_past_or_over_24_hours(self):
        for until in (None, [], '18:00', '2026-11-23', '2026-11-22T14:40',
                      '2026-11-22T14:39:59', '2026-11-23T14:40:01'):
            with self.subTest(until=until):
                command = interpret('dnd', until=until)
                self.assertEqual((command.action, command.question), ('unsure', call_commands.UNTIL_QUESTION))

    def test_stop_today_uses_next_daytime_start(self):
        for now, expected in (('2026-11-22T06:25:00+05:30', '2026-11-22T08:00:00+05:30'),
                              ('2026-11-22T08:00:00+05:30', '2026-11-23T08:00:00+05:30'),
                              ('2026-11-22T18:00:00+05:30', '2026-11-23T08:00:00+05:30')):
            with self.subTest(now=now):
                self.assertEqual(interpret('stop_today', now=stamp(now)).until, stamp(expected))

    def test_timed_commands_use_elapsed_hours_and_tether_dst_rules(self):
        now = stamp('2026-03-08T01:30:00-05:00')
        self.assertEqual(interpret('snooze', now=now, zone=NEW_YORK).until, stamp('2026-03-08T04:30:00-04:00'))
        self.assertEqual(interpret('dnd', now=now, zone=NEW_YORK, until='2026-03-08T02:45').until,
                         stamp('2026-03-08T03:45:00-04:00'))
        now = stamp('2026-11-01T00:30:00-04:00')
        self.assertEqual(interpret('dnd', now=now, zone=NEW_YORK, until='2026-11-01T01:45').until,
                         stamp('2026-11-01T01:45:00-05:00'))

    def test_unsure_keeps_a_question_or_supplies_the_default(self):
        self.assertEqual(interpret('unsure', question=' Which one? ').question,
                         "Which one? Or reply 'send: <your text>' to send it to the tab.")
        self.assertEqual(interpret('unsure').question, call_commands.DEFAULT_QUESTION)
        self.assertEqual(interpret('unsure', question='  ').question, call_commands.DEFAULT_QUESTION)

    def test_worker_request_path_payload_and_timeout(self):
        with mock.patch.dict('os.environ', {'TETHER_CALL_WORKER_URL': 'http://127.0.0.1:8765/'}), \
                mock.patch.object(call_commands, 'urlopen', return_value=BytesIO(b'{"action":"calls_on"}')) as open_url:
            self.assertEqual(call_commands.classify('Calls on', '2026-11-22T14:40:00+05:30', 'Merge?'), {'action': 'calls_on'})
        request, = open_url.call_args.args
        self.assertEqual(request.full_url, 'http://127.0.0.1:8765/command')
        self.assertEqual(request.get_method(), 'POST')
        self.assertEqual(json.loads(request.data), {'text': 'Calls on', 'now_local': '2026-11-22T14:40:00+05:30',
                                                    'question': 'Merge?'})
        self.assertEqual(open_url.call_args.kwargs, {'timeout': 8})

    def test_worker_accepts_a_question_with_control_characters_or_too_long(self):
        for question in ('Merge \x1b[31mPR 12\x1b[0m?\x00\ud800', 'x' * 900):
            with self.subTest(question=question[:20]), \
                    mock.patch.object(call_commands, 'urlopen', return_value=BytesIO(b'{"action":"calls_on"}')) as open_url:
                call_commands.classify('Calls on', '2026-11-22T14:40:00+05:30', question)
                self.assertTrue(call_worker.valid_request(json.loads(open_url.call_args.args[0].data), True))

    def test_only_explicit_worker_busy_response_survives_interpretation(self):
        for status, body, expected in ((503, b'{"busy":true}', 'BrainBusy'),
                                       (503, b'{"busy":1}', 'BrainDown'),
                                       (503, b'{', 'BrainDown'),
                                       (500, b'{"busy":true}', 'BrainDown')):
            with self.subTest(status=status, body=body):
                error = HTTPError('http://worker/command', status, '', {}, BytesIO(body))
                with mock.patch.object(call_commands, 'urlopen', side_effect=error), \
                     self.assertRaises(call_commands.BrainDown) as caught:
                    call_commands.interpret('later', now=NOW, zone=KOLKATA, classify=call_commands.classify)
                self.assertEqual(type(caught.exception).__name__, expected)

    def test_worker_errors_are_safe_to_print(self):
        for response in (ConnectionRefusedError(), TimeoutError('private reply'), BytesIO(b'{"action": "private reply"}'),
                         BytesIO(b'private reply')):
            with self.subTest(response_type=type(response)), mock.patch.object(call_commands, 'urlopen') as open_url:
                if isinstance(response, Exception):
                    open_url.side_effect = response
                else:
                    open_url.return_value = response
                with self.assertRaisesRegex(call_commands.BrainDown, '^Command worker unavailable\\.$') as caught:
                    call_commands.classify('private reply', '2026-11-22T14:40:00+05:30')
                self.assertTrue(caught.exception.__suppress_context__)


class ExecuteTest(unittest.TestCase):
    def setUp(self):
        self.planner = mock.Mock()
        self.attention = mock.Mock()

    def execute(self, command, target=TARGET, settings=None):
        return call_commands.execute(command, target, planner=self.planner, attention=self.attention, settings=settings or {})

    def test_snooze_uses_ask_identity_duration_and_applied_until(self):
        self.attention.act.return_value = {'snoozed_until': NOW + 90 * 60 + 60}
        self.assertEqual(self.execute(interpret('snooze', minutes=90)),
                         {'result': 'command', 'reason': 'Snoozed until 16:11.'})
        self.attention.act.assert_called_once_with('%7', 'thread-a', 'snooze', ask_id='ask-a', seconds=5400)
        self.planner.assert_not_called()

    def test_legacy_card_cannot_snooze_the_current_ask(self):
        target = {'pane': '%7', 'thread': 'thread-a'}
        self.attention.act.return_value = {'snoozed_until': NOW + 7200}
        self.assertEqual(self.execute(interpret('snooze'), target),
                         {'result': 'failed', 'reason': 'This card is too old to snooze. Snooze in Tether.'})
        self.attention.act.assert_not_called()

    def test_stale_card_snooze_leaves_the_newer_ask_alone(self):
        with tempfile.TemporaryDirectory() as folder:
            self.attention = attention.Attention(Path(folder) / 'attention.json', clock=lambda: NOW)
            self.attention.note_reply('%7', 'thread-a', 'Pick a plan.\nNeeds you: yes', 'first')
            old_id = self.attention.ask('%7', 'thread-a')['id']
            self.attention.note_reply('%7', 'thread-a', 'Pick another plan.\nNeeds you: yes', 'second')
            self.assertEqual(self.execute(interpret('snooze'), dict(TARGET, ask_id=old_id)),
                             {'result': 'failed', 'reason': 'That ask is gone.'})
            self.assertIsNone(self.attention.ask('%7', 'thread-a')['snoozed_until'])

    def test_dnd_and_stop_today_use_until_and_configured_start(self):
        command = interpret('dnd', until='2026-11-22T18:00')
        self.assertEqual(self.execute(command), {'result': 'command', 'reason': 'No calls until 18:00.'})
        self.planner.set_dnd.assert_called_once_with(stamp('2026-11-22T18:00:00+05:30'))
        command = interpret('stop_today')
        self.assertEqual(self.execute(command), {'result': 'command', 'reason': 'No calls until 08:00 tomorrow.'})
        self.assertEqual(self.execute(command, settings={'day_start': '09:30'}),
                         {'result': 'command', 'reason': 'No calls until 09:30 tomorrow.'})
        self.planner.set_dnd.assert_called_with(stamp('2026-11-23T09:30:00+05:30'))
        self.attention.act.assert_not_called()

    def test_stop_today_respects_24_hour_limit_across_dst(self):
        now = stamp('2026-10-31T08:00:00-04:00')
        command = interpret('stop_today', now=now, zone=NEW_YORK)
        self.assertEqual(self.execute(command), {'result': 'command', 'reason': 'No calls until 07:00 tomorrow.'})
        self.planner.set_dnd.assert_called_once_with(now + 86400)

    def test_calls_on_and_question(self):
        self.assertEqual(self.execute(interpret('calls_on')), {'result': 'command', 'reason': 'Calls are back on.'})
        self.planner.calls_back_on.assert_called_once_with()
        self.assertEqual(self.execute(interpret('unsure', question='Which one?')),
                         {'result': 'question', 'reason': 'Which one? ' + call_commands.SEND_HINT})
        self.attention.act.assert_not_called()
        self.planner.set_dnd.assert_not_called()

    def test_commands_that_need_a_planner_fail_when_it_is_missing(self):
        self.planner = None
        for action, fields in (('dnd', {'until': '2026-11-22T18:00'}), ('stop_today', {}), ('calls_on', {})):
            with self.subTest(action=action):
                self.assertEqual(self.execute(interpret(action, **fields)),
                                 {'result': 'failed', 'reason': 'Urgent calls are off.'})
        self.attention.act.assert_not_called()

    def test_attention_uses_default_and_boundaries_without_retargeting_a_snooze(self):
        with tempfile.TemporaryDirectory() as folder:
            store = attention.Attention(Path(folder) / 'attention.json', clock=lambda: NOW)
            store.note_reply('%7', 'thread-a', 'Pick a plan.\nNeeds you: yes', 'first')
            old_id = store.ask('%7', 'thread-a')['id']
            store.note_reply('%7', 'thread-a', 'Pick another plan.\nNeeds you: yes', 'second')
            new_id = store.ask('%7', 'thread-a')['id']
            self.assertFalse(store.act('%7', 'thread-a', 'snooze', ask_id=old_id, seconds=60))
            self.assertIsNone(store.ask('%7', 'thread-a')['snoozed_until'])
            for args, duration in (({}, 86400), ({'seconds': 60}, 60), ({'seconds': 86400}, 86400)):
                with self.subTest(args=args):
                    result = store.act('%7', 'thread-a', 'snooze', ask_id=new_id, **args)
                    self.assertEqual(result['snoozed_until'], NOW + duration)
            for seconds in (59, 86401, True, float('nan')):
                with self.subTest(seconds=seconds), self.assertRaises(ValueError):
                    store.act('%7', 'thread-a', 'snooze', ask_id=new_id, seconds=seconds)
            self.assertEqual(store.ask('%7', 'thread-a')['snoozed_until'], NOW + 86400)


class TeamsAnswerTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.store = attention.Attention(Path(folder) / 'attention.json', clock=lambda: NOW)
        self.target = self.card_for('Pick a plan.', 'first')
        self.entry = {'id': '%7', 'thread': 'thread-a', 'writable': True, 'agent': 'codex'}
        self.status = mock.Mock(return_value={'state': 'Idle'})
        self.send = mock.Mock(return_value='submitted')
        self.planner = mock.Mock()
        self.planner.settings.return_value = {'day_start': '10:00'}
        self.worker = mock.Mock()
        for patch in (mock.patch.object(server.attention, 'STORE', self.store),
                      mock.patch.object(server, 'PLANNER', self.planner),
                      mock.patch.object(server, 'sessions', return_value=[self.entry]),
                      mock.patch.object(server, 'live_status', self.status),
                      mock.patch.object(server, 'send_text', self.send)):
            self.enterContext(patch)

    def card_for(self, question, turn):
        self.store.note_reply('%7', 'thread-a', question + '\nNeeds you: yes', turn)
        return dict(TARGET, ask_id=self.store.ask('%7', 'thread-a')['id'])

    def submit(self, text, target=None):
        return server.teams_answer(teams_replies.ANSWER_PREFIX + text, self.target if target is None else target,
                                   classify=self.worker,
                                   clock=lambda: NOW, zone=lambda: KOLKATA)

    def test_brain_down_delivers_original_once_and_logs_no_reply_text(self):
        self.worker.side_effect = TimeoutError('private reply')
        stderr = StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(self.submit('private reply')['result'], 'sent')
        self.assertEqual(stderr.getvalue(), 'commands: brain down\n')
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args, (self.entry, '[Answer from Teams] private reply', 'Idle'))
        self.assertIsNone(self.store.ask('%7', 'thread-a'))

    def test_stale_card_answers_leave_the_newer_ask_and_send_nothing(self):
        self.worker.return_value = {'action': 'answer'}
        for text, turn in (('Use plan A.', 'second'), ('send: Use plan A.', 'third')):
            with self.subTest(text=text):
                # The current ask can change while the broadcast checks the pane.
                self.target = self.card_for(f'Pick a plan before {turn}.', turn + '-before')
                newer = None

                def status(_):
                    nonlocal newer
                    newer = self.card_for(f'Pick a plan for {turn}.', turn)
                    return {'state': 'Idle'}

                self.status.side_effect = status
                self.assertEqual(self.submit(text), {
                    'pane': '%7', 'result': 'failed', 'reason': 'This card is for an older question. Answer in Tether.',
                })
                self.send.assert_not_called()
                self.assertEqual(self.store.ask('%7', 'thread-a')['id'], newer['ask_id'])

    def test_card_answer_without_a_current_ask_sends_nothing(self):
        self.store.clear('%7', 'thread-a', ask_id=self.target['ask_id'])
        self.worker.return_value = {'action': 'answer'}
        self.assertEqual(self.submit('Use plan A.'), {
            'pane': '%7', 'result': 'failed', 'reason': 'This card is for an older question. Answer in Tether.',
        })
        self.send.assert_not_called()

    def test_current_card_answer_sends_and_clears_under_send_lock(self):
        self.worker.return_value = {'action': 'answer'}
        clear = self.store.clear

        def clear_ask(*args, **kwargs):
            self.assertTrue(server.SEND_LOCK.locked())
            self.assertEqual(kwargs['ask_id'], self.target['ask_id'])
            return clear(*args, **kwargs)

        def send(entry, message, state, **kwargs):
            self.assertTrue(server.SEND_LOCK.locked())
            self.assertTrue(kwargs.get('held'))
            return 'queued' if state == 'Working' else 'submitted'

        self.send.side_effect = send
        for turn, action, state, text, expected in (
            ('active', None, 'Idle', 'Use plan A.', 'sent'),
            ('snoozed', 'snooze', 'Working', 'send: Use plan A.', 'sent_busy'),
            ('parked', 'later', 'Idle', 'Use plan A.', 'sent'),
        ):
            with self.subTest(turn=turn):
                self.target = self.card_for(f'Pick a plan for {turn}.', turn)
                if action:
                    self.store.act('%7', 'thread-a', action, ask_id=self.target['ask_id'])
                self.status.return_value = {'state': state}
                with mock.patch.object(self.store, 'clear', side_effect=clear_ask):
                    self.assertEqual(self.submit(text)['result'], expected)
                self.assertIsNone(self.store.ask('%7', 'thread-a'))

    def test_legacy_card_refuses_answers_and_commands_before_classification(self):
        target = {'pane': '%7', 'thread': 'thread-a'}
        for text, action in (('Use plan A.', 'answer'), ('Snooze this.', 'snooze')):
            with self.subTest(action=action):
                self.worker.return_value = {'action': action}
                self.assertEqual(self.submit(text, target), {
                    'result': 'failed', 'reason': 'This card is too old. Answer in Tether.',
                })
                self.worker.assert_not_called()
                self.send.assert_not_called()
                ask = self.store.ask('%7', 'thread-a')
                self.assertEqual(ask['id'], self.target['ask_id'])
                self.assertIsNone(ask['snoozed_until'])

    def test_stale_card_commands_leave_the_planner_and_ask_unchanged(self):
        newer = self.card_for('Pick another plan.', 'second')
        for text, fields in (
            ('No calls for 2 hours', {'action': 'dnd', 'minutes': 120}),
            ('Stop calls today', {'action': 'stop_today'}),
            ('Turn calls back on', {'action': 'calls_on'}),
            ('Snooze this', {'action': 'snooze'}),
        ):
            with self.subTest(action=fields['action']):
                self.worker.return_value = fields
                self.assertEqual(self.submit(text), {
                    'pane': '%7', 'result': 'failed', 'reason': 'This card is for an older question. Answer in Tether.',
                })
                self.assertEqual(self.planner.mock_calls, [])
                self.send.assert_not_called()
                ask = self.store.ask('%7', 'thread-a')
                self.assertEqual(ask['id'], newer['ask_id'])
                self.assertIsNone(ask['snoozed_until'])

    def test_bypass_delivers_without_prefix_and_without_worker(self):
        self.assertEqual(self.submit('AgEnT: snooze the alarm')['result'], 'sent')
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args, (self.entry, '[Answer from Teams] snooze the alarm', 'Idle'))
        self.worker.assert_not_called()

    def test_busy_brain_asks_back_without_forwarding_the_command(self):
        error = HTTPError('http://worker/command', 503, '', {}, BytesIO(b'{"busy":true}'))
        self.worker.side_effect = call_commands.classify
        with mock.patch.object(call_commands, 'urlopen', side_effect=error):
            self.assertEqual(self.submit('No calls for three hours'), {
                'result': 'question',
                'reason': "Tether is busy on a call. Reply again in a minute, or 'send: <text>' to send it to the tab.",
            })
        self.send.assert_not_called()
        self.assertEqual(self.store.ask('%7', 'thread-a')['id'], self.target['ask_id'])

    def test_stale_card_is_refused_before_classification(self):
        # An unsure or busy answer would post a new reply box for the old ask.
        newer = self.card_for('Pick another plan.', 'second')
        error = HTTPError('http://worker/command', 503, '', {}, BytesIO(b'{"busy":true}'))
        for name, worker in (('unsure', {'return_value': {'action': 'unsure', 'question': 'Which?'}}),
                             ('busy', {'side_effect': call_commands.classify})):
            with self.subTest(name=name):
                self.worker.reset_mock(return_value=True, side_effect=True)
                self.worker.configure_mock(**worker)
                with mock.patch.object(call_commands, 'urlopen', side_effect=error) as opened:
                    self.assertEqual(self.submit('No calls for three hours'), {
                        'pane': '%7', 'result': 'failed', 'reason': 'This card is for an older question. Answer in Tether.',
                    })
                opened.assert_not_called()
                self.worker.assert_not_called()
                self.send.assert_not_called()
                self.assertEqual(self.store.ask('%7', 'thread-a')['id'], newer['ask_id'])

    def test_card_is_refused_if_the_ask_changes_during_classification(self):
        for action, response in (
            ('unsure', {'action': 'unsure', 'question': 'Which?'}),
            ('busy', None),
            ('dnd', {'action': 'dnd', 'minutes': 180}),
            ('answer', {'action': 'answer'}),
        ):
            with self.subTest(action=action):
                self.target = self.card_for('Pick a plan.', action + '-before')
                newer = None

                def classify(*args):
                    nonlocal newer
                    newer = self.card_for('Pick another plan.', action + '-after')
                    return call_commands.classify(*args) if response is None else response

                self.worker.side_effect = classify
                error = HTTPError('http://worker/command', 503, '', {}, BytesIO(b'{"busy":true}'))
                with mock.patch.object(call_commands, 'urlopen', side_effect=error):
                    self.assertEqual(self.submit('No calls for three hours'), {
                        'pane': '%7', 'result': 'failed', 'reason': 'This card is for an older question. Answer in Tether.',
                    })
                self.assertEqual(self.planner.mock_calls, [])
                self.status.assert_not_called()
                self.send.assert_not_called()
                self.assertEqual(self.store.ask('%7', 'thread-a')['id'], newer['ask_id'])

    def test_classifier_reads_the_answer_with_the_question_of_its_card(self):
        self.worker.return_value = {'action': 'unsure'}
        for extra, question in (({}, 'Pick a plan.'), ({'question': 'Until when?'}, 'Until when?')):
            with self.subTest(question=question):
                self.submit('Yes', dict(self.target, **extra))
                self.assertEqual(self.worker.call_args.args, ('Yes', '2026-11-22T14:40:00+05:30', question))

    def test_empty_bypass_keeps_the_ask(self):
        self.assertEqual(self.submit('send:  ')['result'], 'failed')
        self.send.assert_not_called()
        self.assertEqual(self.store.ask('%7', 'thread-a')['id'], self.target['ask_id'])

    def test_question_command_and_failed_command_keep_the_ask_and_do_not_send(self):
        self.worker.side_effect = [{'action': 'unsure'}, {'action': 'stop_today'}, {'action': 'snooze'}]
        self.assertEqual(self.submit('maybe?')['result'], 'question')
        self.assertEqual(self.submit('stop calling today')['reason'], 'No calls until 10:00 tomorrow.')
        with mock.patch.object(self.store, 'act', return_value=False):
            self.assertEqual(self.submit('later')['reason'], 'That ask is gone.')
        self.send.assert_not_called()
        self.assertEqual(self.store.ask('%7', 'thread-a')['id'], self.target['ask_id'])


class AskPasteCases:
    """B555: an answer from Teams pastes nothing once its ask changes. The real send path runs with a fake tmux."""
    stale = None

    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.store = attention.Attention(Path(folder) / 'attention.json', clock=lambda: NOW)
        self.store.note_reply('%7', 'thread-a', 'Pick a plan.\nNeeds you: yes', 'first')
        self.target = dict(TARGET, ask_id=self.store.ask('%7', 'thread-a')['id'])
        self.entry = {'id': '%7', 'thread': 'thread-a', 'writable': True, 'agent': 'codex'}
        self.worker = mock.Mock(return_value={'action': 'answer'})
        self.run = mock.Mock()
        self.folder_note = self.enterContext(mock.patch.object(server.shell_log, 'folder_note', return_value=''))
        self.prepare = self.enterContext(mock.patch.object(server.continuations, 'prepare',
                                                           side_effect=lambda _, message: (message, None)))
        self.leave_scrollback = self.enterContext(mock.patch.object(terminal, 'leave_scrollback'))
        for patch in (mock.patch.object(server.attention, 'STORE', self.store),
                      mock.patch.object(server, 'PLANNER', mock.Mock()),
                      mock.patch.object(server, 'sessions', return_value=[self.entry]),
                      mock.patch.object(server, 'fresh_sessions', return_value=[self.entry]),
                      mock.patch.object(server, 'live_status', return_value={'state': 'Idle'}),
                      mock.patch.object(server, 'agent_folder', return_value='/work'),
                      mock.patch.object(server, 'TASK_SEND_AT', {}),
                      mock.patch.object(server, 'task_user_delivery'),
                      mock.patch.object(server.helper_tabs, 'verified_thread', return_value='thread-a'),
                      mock.patch.object(server, 'terminal_submit', partial(terminal.submit, run=self.run)),
                      mock.patch.object(terminal, 'verify'),
                      # These tests are about the ask, not the typing guard (test_codex_0177_draft covers it).
                      mock.patch.object(terminal, '_typed_in_pane', return_value=False),
                      mock.patch.object(terminal, 'empty_prompt'),
                      mock.patch.object(terminal, 'capture', return_value=''),
                      mock.patch.object(terminal, 'prompt_draft', side_effect=self.read_draft),
                      own_time(terminal, sleep=mock.Mock(), monotonic=count(step=.05).__next__)):
            self.enterContext(patch)

    def read_draft(self, *_, **_options):
        loaded = ''
        for call in reversed(self.run.call_args_list):
            command = call.args[0][1]
            if command == 'send-keys':
                return []
            if command == 'load-buffer':
                loaded = call.kwargs['input'].decode()
                break
        return loaded.splitlines()

    def test_unconfirmed_delivery_fails_and_keeps_the_ask(self):
        def read(*args, **_options):
            if any(call.args[0][1] == 'send-keys' for call in self.run.call_args_list):
                raise RuntimeError('The input box is unreadable.')
            return self.read_draft(*args)

        with mock.patch.object(terminal, 'prompt_draft', side_effect=read), \
                mock.patch.object(self.store, 'clear', wraps=self.store.clear) as clear:
            result = self.submit()
        self.assertEqual(result['result'], 'failed')
        self.assertIn('unconfirmed', result['reason'])
        clear.assert_not_called()
        self.assertEqual(self.store.ask('%7', 'thread-a')['id'], self.target['ask_id'])
        self.assertEqual([call.args[0][-1] for call in self.run.call_args_list if call.args[0][1] == 'send-keys'],
                         ['Enter'])

    def test_unverified_paste_fails_and_keeps_the_ask(self):
        def read(*args, **_options):
            return ['A different draft.']

        with mock.patch.object(terminal, 'prompt_draft', side_effect=read), \
                mock.patch.object(self.store, 'clear', wraps=self.store.clear) as clear:
            result = self.submit()
        self.assertEqual(result['result'], 'failed')
        self.assertIn('could not verify the full draft', result['reason'])
        clear.assert_not_called()
        self.assertEqual(self.store.ask('%7', 'thread-a')['id'], self.target['ask_id'])
        self.assertIn('paste-buffer', [call.args[0][1] for call in self.run.call_args_list])
        self.assertNotIn('send-keys', [call.args[0][1] for call in self.run.call_args_list])

    def test_replacement_draft_after_enter_fails_and_keeps_the_ask(self):
        def read(*args, **_options):
            if any(call.args[0][-1] == 'Enter' for call in self.run.call_args_list):
                return ['The person typed a different draft.']
            return self.read_draft(*args)

        with mock.patch.object(terminal, 'prompt_draft', side_effect=read), \
                mock.patch.object(self.store, 'clear', wraps=self.store.clear) as clear:
            result = self.submit()
        self.assertEqual(result['result'], 'failed')
        self.assertIn('unconfirmed', result['reason'])
        clear.assert_not_called()
        self.assertEqual(self.store.ask('%7', 'thread-a')['id'], self.target['ask_id'])
        self.assertEqual([call.args[0][-1] for call in self.run.call_args_list if call.args[0][1] == 'send-keys'],
                         ['Enter'])

    def test_mismatched_long_send_receipt_fails_and_keeps_the_ask(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        transcript = Path(folder) / 'rollout.jsonl'
        fixture = Path(__file__).parent / 'tests' / 'fixtures' / 'started-codex.jsonl'
        meta, record = map(json.loads, fixture.read_text().splitlines())
        transcript.write_text(json.dumps(meta) + '\n')
        self.entry.update(transcript=str(transcript), agent_version='0.172.0')
        pasted = ''

        def run(command, **kwargs):
            nonlocal pasted
            if command[1] == 'load-buffer':
                pasted = kwargs['input'].decode()
            elif command[-1] == 'Enter':
                record['timestamp'] = datetime.now(timezone.utc).isoformat()
                record['payload']['content'][0]['text'] = pasted + ' altered'
                with transcript.open('a') as stream:
                    stream.write(json.dumps(record) + '\n')

        self.run.side_effect = run
        with mock.patch.object(terminal, 'prompt_draft',
                               side_effect=lambda *_, **_options: [f'[Pasted Content {len(pasted)} chars]']):
            result = self.submit('Detail ' * 200)
        self.assertEqual(result['result'], 'failed')
        self.assertIn('unconfirmed', result['reason'])
        self.assertEqual(self.store.ask('%7', 'thread-a')['id'], self.target['ask_id'])
        self.assertEqual([call.args[0][-1] for call in self.run.call_args_list if call.args[0][1] == 'send-keys'],
                         ['Enter'])

    def replace_ask(self):
        self.assertFalse(self.store.lock.locked())
        self.store.note_reply('%7', 'thread-a', 'Pick another plan.\nNeeds you: yes', 'second')
        newer = self.store.ask('%7', 'thread-a')
        self.assertNotEqual(newer['id'], self.target['ask_id'])
        return newer

    def assert_stale(self, result):
        self.assertEqual(result, self.stale)
        commands = [call.args[0][1] for call in self.run.call_args_list]
        self.assertNotIn('paste-buffer', commands)
        self.assertNotIn('send-keys', commands)

    def assert_refused_before_submit(self, result):
        self.assert_stale(result)
        self.prepare.assert_not_called()
        self.leave_scrollback.assert_not_called()
        self.run.assert_not_called()

    def check_replacement_during_folder_lookup(self, text):
        def folder_note(*_, **__):
            nonlocal newer
            newer = self.replace_ask()
            return ''

        newer = None
        self.folder_note.side_effect = folder_note
        self.assert_refused_before_submit(self.submit(text))
        self.assertIsNotNone(newer)
        self.assertEqual(self.store.ask('%7', 'thread-a'), newer)

    def test_ask_replaced_during_folder_lookup_sends_nothing(self):
        self.check_replacement_during_folder_lookup('Use plan A.')

    def test_ask_cleared_during_folder_lookup_sends_nothing(self):
        def folder_note(*_, **__):
            self.assertFalse(self.store.lock.locked())
            self.assertTrue(self.store.clear('%7', 'thread-a', ask_id=self.target['ask_id']))
            return ''

        self.folder_note.side_effect = folder_note
        self.assert_refused_before_submit(self.submit())
        self.assertIsNone(self.store.ask('%7', 'thread-a'))

    def test_ask_replaced_during_load_buffer_sends_nothing(self):
        def run(command, **_):
            nonlocal newer
            if command[1] == 'load-buffer':
                newer = self.replace_ask()

        newer = None
        self.run.side_effect = run
        self.assert_stale(self.submit())
        self.prepare.assert_called_once()
        self.assertIsNotNone(newer)
        self.assertEqual(self.store.ask('%7', 'thread-a'), newer)

    def test_current_ask_holds_lock_during_paste_and_enter_then_clears(self):
        def run(command, **_):
            self.assertEqual(self.store.lock.locked(), command[1] in ('paste-buffer', 'send-keys'))

        self.run.side_effect = run
        self.assertEqual(self.submit()['result'], 'sent')
        self.assertEqual([(call.args[0][1], call.args[0][-1]) for call in self.run.call_args_list
                          if call.args[0][1] in ('paste-buffer', 'send-keys')],
                         [('paste-buffer', '%7'), ('send-keys', 'Enter')])
        self.assertIsNone(self.store.ask('%7', 'thread-a'))


class TeamsAnswerPasteTest(AskPasteCases, unittest.TestCase):
    stale = {'pane': '%7', 'result': 'failed', 'reason': 'This card is for an older question. Answer in Tether.'}

    def submit(self, text='Use plan A.'):
        return server.teams_answer(teams_replies.ANSWER_PREFIX + text, self.target,
                                   classify=self.worker, clock=lambda: NOW, zone=lambda: KOLKATA)

    def test_bypass_ask_replaced_during_folder_lookup_sends_nothing(self):
        self.check_replacement_during_folder_lookup('send: Use plan A.')
        self.worker.assert_not_called()

    def check_card_answers_after(self, action):
        # A card still answers its ask after a snooze or a move to Later. Only the call answer needs a due ask.
        self.assertTrue(self.store.act('%7', 'thread-a', action, ask_id=self.target['ask_id']))
        self.assertEqual(self.submit()['result'], 'sent')
        self.assertEqual([call.args[0][1] for call in self.run.call_args_list
                          if call.args[0][1] in ('paste-buffer', 'send-keys')], ['paste-buffer', 'send-keys'])
        self.assertIsNone(self.store.ask('%7', 'thread-a'))

    def test_snoozed_card_answer_is_pasted(self):
        self.check_card_answers_after('snooze')

    def test_later_card_answer_is_pasted(self):
        self.check_card_answers_after('later')


class CallReplyPasteTest(AskPasteCases, unittest.TestCase):
    """The Teams call answer (_call_reply) also refuses an ask that went to Later or is snoozed."""
    stale = {'pane': '%7', 'name': '%7', 'agent': 'codex', 'result': 'failed', 'reason': 'The ask changed.'}

    def submit(self, text='Use plan A.'):
        return server._call_reply('%7', 'thread-a', self.target['ask_id'], text)

    def check_action_during_folder_lookup(self, action):
        ask_id = self.target['ask_id']

        def folder_note(*_, **__):
            self.assertTrue(self.store.act('%7', 'thread-a', action, ask_id=ask_id))
            return ''

        self.folder_note.side_effect = folder_note
        self.assert_refused_before_submit(self.submit())
        self.assertEqual(self.store.ask('%7', 'thread-a')['id'], ask_id)

    def test_ask_moved_to_later_during_folder_lookup_sends_nothing(self):
        self.check_action_during_folder_lookup('later')

    def test_ask_snoozed_during_folder_lookup_sends_nothing(self):
        self.check_action_during_folder_lookup('snooze')

    def test_ask_moved_to_later_during_load_buffer_sends_nothing(self):
        def run(command, **_):
            if command[1] == 'load-buffer':
                self.assertTrue(self.store.act('%7', 'thread-a', 'later', ask_id=self.target['ask_id']))

        self.run.side_effect = run
        self.assert_stale(self.submit())
        self.assertIsNotNone(self.store.ask('%7', 'thread-a')['later'])


class EvalTest(unittest.TestCase):
    def test_offline_fixture_and_rules_pass_without_network(self):
        out = StringIO()
        with mock.patch.object(call_commands, 'urlopen') as open_url, redirect_stdout(out):
            self.assertEqual(call_commands_eval.main([]), 0)
        open_url.assert_not_called()
        self.assertIn('Overall', out.getvalue())

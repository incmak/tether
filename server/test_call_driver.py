"""Replay gate callbacks and exercise the call state machine without phone or network."""
import unittest_isolated  # noqa: F401
from contextlib import nullcontext
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

import briskbot_calls
import call_driver
from call_audio import FIXED
from call_driver import Driver, RECORD, Session, WorkerError, speech_parts
import urgent_call

FIXTURES = Path(__file__).parent / 'fixtures' / 'urgent_call_gate'
DENY_ONLY_PROMPT = 'To approve, use Tether. Press 9 to deny, or press 0 to end.'


def fixture(name):
    return json.loads((FIXTURES / (name + '.json')).read_text())


def tone(sequence, key):
    code = {'#': 'pound', '*': 'star'}.get(key, 'tone' + key)
    return {'state': 'established', 'toneInfo': {'sequenceId': sequence, 'tone': code}}


class Clock:
    now = 0

    def __call__(self):
        return self.now

    def advance(self, delay):
        self.now += delay


class Bot:
    """Replay captured Graph events against the operations that caused them."""
    def __init__(self, clock, name='run'):
        events = fixture(name)
        self.clock = clock
        self.origin = events[0]['at']
        self.state = None
        self.at = 0
        self.pending = []
        self.sent = []
        self.requests = []
        self.next_op = 100
        self.play_after = {}
        self.records = []
        self.gate_tones = [e for e in events if 'toneInfo' in e and e['toneInfo']['sequenceId'] <= 11]
        self.gate_play = next((e for e in events if e.get('opStatus') == 'completed'), None)
        self.record_event = next((e for e in events if e.get('opType', '').endswith('recordOperation')), None)
        self.initial = [e for e in events if e.get('state') and 'toneInfo' not in e]
        for event in self.initial:
            self.schedule((event['at'] - self.origin) / 1000, event)

    def schedule(self, delay, event):
        self.pending.append((self.clock.now + delay, event))
        self.pending.sort(key=lambda value: value[0])

    def create(self):
        self.requests.append(('create', None))
        return 'test-call-id'

    def poll(self, call_id, after, timeout):
        if timeout < 1:
            raise briskbot_calls.BotError()  # A real request cannot finish in this time.
        batch = []
        while self.pending and self.pending[0][0] <= self.clock.now:
            _, event = self.pending.pop(0)
            self.at += 1
            self.state = event.get('state', self.state)
            batch.append(dict(event, seq=self.at))
        return dict(events=batch, state=self.state, seq=self.at)

    def request(self, action, call_id, *, payload=None, timeout=None):
        self.requests.append((action, payload))
        self.next_op += 1
        op = str(self.next_op)
        if action == 'play':
            self.sent.append(payload)
            gate = payload == b'gate' and self.gate_play and self.sent.count(payload) == 1
            template = (self.gate_play if gate else {})
            op = template.get('clientContext', op)
            self.schedule(.1, dict(template, clientContext=op, opStatus='completed'))
            if gate and self.gate_tones:
                for index, event in enumerate(self.gate_tones):
                    self.schedule(.8 + index / 100, event)
            for delay, event in self.play_after.get(payload, ()):
                self.schedule(delay, event)
        elif action == 'record':
            script = self.records.pop(0) if self.records else None
            if script is None:
                return {'op': op}
            template = self.record_event or {}
            op = template.get('clientContext', op) if self.requests.count(('record', RECORD)) == 1 else op
            if isinstance(script, str):
                body = dict(recordingLocation='https://recording.example/wav', recordingAccessToken='token', text=script,
                            resultInfo={'subcode': 0})
            elif isinstance(script, dict):
                body = dict(script)
                for delay, sequence, key in body.pop('tones', ()):
                    self.schedule(delay, tone(sequence, key))
            else:
                for sequence, key in script:
                    self.schedule(.1, tone(sequence, key))
                body = {'resultInfo': {'subcode': 8514}}
            self.schedule(.3, dict(template, clientContext=op, opStatus='completed', **body))
        return {'op': op}

    def recording(self, event, *, timeout=None):
        self.requests.append(('download', None))
        return event['text'].encode()


class DriverTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.ask = dict(id='ask-a', pane='%2', thread='thread-a', call='Fix the private queue?',
                        grace_end=0, opened=False, snoozed=False, later=False)
        self.live = dict(name='The tab', last_reply='The queue stalled. This is extra.\nUrgent: Fix the private queue?')
        self.attention = mock.Mock()
        self.attention.ask.return_value = self.ask
        self.attention.waiting.return_value = [self.ask]
        self.attention.call_candidates.return_value = [self.ask]
        self.attention.act.side_effect = lambda *a, **kw: {'snoozed_until': self.clock() + kw['seconds']}
        self.planner = mock.Mock()
        self.planner.status.return_value = {'live': None}
        self.planner.live_agenda.return_value = [self.ask['id']]
        self.planner.is_pending.side_effect = lambda live: live.startswith('pending:')
        self.worker = mock.Mock()
        self.worker.fixed.side_effect = lambda name: name.encode()
        self.worker.speak.side_effect = lambda text, **kw: text.encode()
        self.worker.transcribe.side_effect = lambda audio, **kw: audio.decode()
        self.pins = mock.Mock()
        self.pins.check.return_value = 'ok'
        self.send = mock.Mock(return_value={'result': 'sent'})
        self.approve = mock.Mock()
        self.summary = mock.Mock()
        self.log = mock.Mock()
        self.render_at = 0

    def make(self, name='run'):
        self.bot = Bot(self.clock, name)
        self.driver = Driver(self.bot, self.worker, self.planner, self.attention, self.pins, clock=self.clock,
                             monotonic=self.clock, poll=self.bot.poll, pause=self.clock.advance,
                             pane_state=lambda *args: self.live, send_reply=self.send, approve=self.approve,
                             summary=self.summary, log=self.log)
        return self.driver

    def run_session(self):
        fixed = {key: self.worker.fixed(key) for key in FIXED}
        self.session = Session(self.driver, 'test-call-id', [self.ask], fixed, False)
        self.run_on_clock(self.session)
        self.assertNotIn('session_error', [call.args[0] for call in self.log.call_args_list])
        return [data.decode() for data in self.bot.sent]

    def run_on_clock(self, session):
        """Render the voicemail sentence at render_at on the test clock, in the session thread."""
        poll, render = self.driver.poll, session._render_voicemail
        waiting = [render]

        def polled(*args):
            if waiting and self.clock.now >= self.render_at:
                waiting.pop()()
            return poll(*args)

        self.driver.poll = polled
        with mock.patch.object(session, '_render_voicemail'):
            session.run()
        self.driver.poll = poll

    def events(self):
        return [call.args[0] for call in self.log.call_args_list]

    def decision(self, **result):
        self.worker.decide.return_value = result

    def keypad(self, key, seq=20):
        return [(seq, key)]

    def stopped_record(self, key, text, seq=20, *, delay=.1):
        return dict(recordingLocation='https://recording.example/wav', text=text,
                    resultInfo={'subcode': 8514}, tones=[(delay, seq, key)])

    def quick(self):
        self.live['approval'] = dict(id='digest', actionable=True, text='Read private queue status',
                                     options=[{'text': 'Yes'}, {'text': 'No'}])

    SENTENCE = 'From The tab: Fix the private queue?'

    def test_declined_call_leaves_the_question_and_starts_the_hold(self):
        self.make('declined')
        self.assertEqual(self.run_session()[:3], ['gate', self.SENTENCE, 'gate'])
        self.planner.finish.assert_called_once_with('test-call-id', 'declined', told=[])
        self.log.assert_any_call('ended', call_id='test-call-id', outcome='declined', subcode=5002, ring=8, up=46)
        self.summary.assert_not_called()

    def test_voicemail_gets_the_question_once_and_counts_as_unanswered(self):
        self.make('unanswered')
        heard = self.run_session()
        self.assertEqual(heard[:3], ['gate', self.SENTENCE, 'gate'])
        self.assertEqual(heard.count(self.SENTENCE), 1)
        self.planner.finish.assert_called_once_with('test-call-id', 'unanswered', told=[])
        self.log.assert_any_call('voicemail', call_id='test-call-id', ask='ask-a')
        self.assertNotIn('private queue', str(self.log.call_args_list))

    def test_decline_code_after_a_full_ring_is_unanswered(self):
        self.make('unanswered')
        self.bot.pending = [(at, dict(event, resultInfo={'subcode': 5002}) if event['state'] == 'terminated' else event)
                            for at, event in self.bot.pending]
        self.run_session()
        self.planner.finish.assert_called_once_with('test-call-id', 'unanswered', told=[])

    def test_hung_up_before_the_question_is_unanswered(self):
        self.make('hungup')
        self.assertEqual(self.run_session(), ['gate'])
        self.assertNotIn(('hangup', None), self.bot.requests)
        self.planner.finish.assert_called_once_with('test-call-id', 'unanswered', told=[])

    def test_late_render_waits_for_the_next_repeat(self):
        self.make('unanswered')
        self.render_at = 55  # Established at 35, so after the repeat at 50.
        self.assertEqual(self.run_session()[:3], ['gate', 'gate', self.SENTENCE])

    def test_question_that_cannot_be_spoken_keeps_the_gate(self):
        def fail():
            self.worker.speak.side_effect = WorkerError()

        def close():
            self.live = None

        def replace():
            self.attention.ask.return_value = dict(self.ask, id='ask-new')

        def break_state():
            self.driver.pane_state = mock.Mock(side_effect=RuntimeError('private text'))

        for change, at, error in ((fail, 0, 'WorkerError'), (close, 0, None), (close, 40, None),
                                  (replace, 40, None), (break_state, 40, 'RuntimeError')):
            with self.subTest(change=change.__name__, at=at):
                self.setUp()
                self.make('unanswered')
                poll = self.bot.poll

                def polled(*args):
                    if self.clock.now >= at:
                        change()
                    return poll(*args)

                self.driver.poll = polled
                if at == 0:
                    change()
                self.assertEqual(set(self.run_session()), {'gate'})
                self.assertNotIn('voicemail', self.events())
                self.assertEqual(self.events().count('voicemail_error'), 1 if error else 0)
                if error:
                    self.log.assert_any_call('voicemail_error', call_id='test-call-id', error=error)
                self.planner.finish.assert_called_once_with('test-call-id', 'unanswered', told=[])

    def test_key_during_the_question_opens_the_ask(self):
        self.make()
        self.bot.gate_tones.clear()
        self.bot.play_after[self.SENTENCE.encode()] = [(.05, tone(1, '1'))]
        self.bot.records = [self.keypad('0')]
        heard = self.run_session()
        self.assertEqual(heard[:2], ['gate', self.SENTENCE])
        self.assertIn("Say your answer, then press hash.", heard[2])
        self.planner.finish.assert_called_once_with('test-call-id', 'answered', told=['ask-a'])

    def test_session_renders_the_question_in_its_own_thread(self):
        self.make('hungup')
        done = threading.Event()
        session = Session(self.driver, 'test-call-id', [self.ask], {'gate': b'gate'}, False)
        with mock.patch.object(session, '_render_voicemail', side_effect=lambda: done.set()) as render:
            session.run()
            self.assertTrue(done.wait(5))
        render.assert_called_once_with()

    def test_end_keys_at_the_gate_hang_up_without_opening_the_ask(self):
        for key in ('#', '0'):
            with self.subTest(key=key):
                self.clock.now = 0
                self.planner.finish.reset_mock()
                self.make()
                self.bot.gate_tones = [tone(1, key)]
                self.assertEqual(self.run_session(), ['gate', 'No changes.', 'bye'])
                self.assertNotIn(('record', RECORD), self.bot.requests)
                self.assertEqual(self.bot.requests[-1], ('hangup', None))
                self.planner.finish.assert_called_once_with('test-call-id', 'answered', told=[])

    def test_gate_key_opens_the_ask_and_zero_ends_without_transcribing(self):
        self.make()
        self.bot.records = [self.stopped_record('0', 'Do not transcribe this')]
        heard = self.run_session()
        self.assertEqual(heard[0], 'gate')
        self.assertEqual(heard[1], 'From The tab: Fix the private queue? The queue stalled. '
                         "Say your answer, then press hash. Or say 'more' for details.")
        self.assertIn(('record', dict(maxSeconds=60, initialSilence=5, maxSilence=2,
                                      stopTones=['#', '0', '1', '2', '3', '5', '9'], playBeep=True)),
                      self.bot.requests)
        self.assertNotIn(('download', None), self.bot.requests)
        self.worker.transcribe.assert_not_called()
        self.log.assert_any_call('action', call_id='test-call-id', tab='The tab', ask='ask-a', action='stop')
        self.assertEqual(heard[-2:], ['No changes.', 'bye'])
        self.planner.finish.assert_called_once_with('test-call-id', 'answered', told=['ask-a'])
        self.summary.assert_called_once_with('No changes.')
        self.assertEqual(self.bot.requests[-1], ('hangup', None))

    def test_hash_transcribes_the_recording_and_acts_on_the_answer(self):
        self.make()
        self.decision(action='answer', text='Use the private queue name')
        self.bot.records = [self.stopped_record('#', 'Use the queue'), self.keypad('1', 21)]
        heard = self.run_session()
        self.worker.transcribe.assert_called_once_with(b'Use the queue', timeout=20)
        self.worker.decide.assert_called_once_with(
            dict(tab='The tab', urgent=self.ask['call'], context='The queue stalled.',
                 last_reply=self.live['last_reply'], transcript='Use the queue', phase='turn', other_asks=0),
            timeout=10)
        self.send.assert_called_once_with('%2', 'thread-a', 'ask-a', 'Use the private queue name')
        self.assertEqual(heard[2:5], ['moment', "Send: 'Use the private queue name'? Say yes, then press hash. Or press 1.", 'Sent.'])
        self.log.assert_any_call('recorded', call_id='test-call-id', stopped='key', key='#',
                                 heard=True, subcode=8514, latency_ms=0)
        self.assertNotIn('Use the queue', str(self.log.call_args_list))

    def test_hash_with_empty_transcript_plays_misheard_and_listens_again(self):
        self.make()
        self.bot.records = [self.stopped_record('#', ''), self.keypad('0', 21)]
        self.assertEqual(self.run_session()[2:], ['moment', 'misheard', 'No changes.', 'bye'])
        self.assertEqual(self.bot.records, [])
        self.worker.transcribe.assert_called_once_with(b'', timeout=20)
        self.worker.decide.assert_not_called()
        self.log.assert_any_call('recorded', call_id='test-call-id', stopped='key', key='#',
                                 heard=False, subcode=8514, latency_ms=0)

    def test_yes_sends_once_and_no_sends_nothing(self):
        for confirmation, sends in (
                ('Yes!', True), ('no', False), ('yes but wait', False), (self.keypad('1'), True),
                (self.stopped_record('#', 'yes'), True), (self.keypad('#'), False)):
            with self.subTest(confirmation=confirmation):
                self.clock.now = 0
                self.send.reset_mock()
                self.summary.reset_mock()
                self.make()
                self.decision(action='answer', text='Use the private queue name')
                self.bot.records = ['private transcript', confirmation, self.keypad('0', 21)]
                heard = self.run_session()
                self.assertIn("Send: 'Use the private queue name'? Say yes, then press hash. Or press 1.", heard)
                self.assertEqual(heard[-2], 'Sent 1 answer.' if sends else 'No changes.')
                if sends:
                    self.send.assert_called_once_with('%2', 'thread-a', 'ask-a', 'Use the private queue name')
                else:
                    self.assertIn('Not sent.', heard)
                    self.send.assert_not_called()
                self.assertNotIn('private transcript', str(self.log.call_args_list))
                self.assertNotIn('Use the private queue name', str(self.log.call_args_list))

    def test_zero_stops_at_answer_confirmation(self):
        self.make()
        self.decision(action='answer', text='Use the queue')
        self.bot.records = ['private transcript', self.keypad('0'), 'unused']
        heard = self.run_session()
        self.assertEqual(heard[-3:], ["Send: 'Use the queue'? Say yes, then press hash. Or press 1.", 'No changes.', 'bye'])
        self.assertEqual(self.bot.records, ['unused'])
        self.send.assert_not_called()

    def test_unconfirmed_answer_warns_the_caller_and_does_not_count_as_sent(self):
        for result, speech, summary, outcome in (
                ({'result': 'failed', 'uncertain': True},
                 'Maybe sent. Tether pressed Enter but could not confirm it. Check the tab before you answer again.',
                 '1 maybe sent, check the tab.', 'unconfirmed'),
                ({'result': 'failed', 'reason': 'Tether did not press Enter.'},
                 'Not sent: Tether did not press Enter.', 'No changes.', 'skipped')):
            with self.subTest(result=result):
                self.clock.now = 0
                self.make()
                self.send.reset_mock(return_value=True)
                self.summary.reset_mock()
                self.log.reset_mock()
                self.send.return_value = result
                self.decision(action='answer', text='Use the private queue name')
                self.bot.records = ['private transcript', 'Yes!', self.keypad('0', 21)]
                heard = self.run_session()
                self.assertIn(speech, heard)
                self.assertIn('Back to The tab: Fix the private queue? Say your answer, then press hash.', heard)
                self.assertEqual(heard[-2], summary)
                self.summary.assert_called_once_with(summary)
                self.log.assert_any_call('ask_end', call_id='test-call-id', tab='The tab', ask='ask-a', outcome=outcome)
                self.assertEqual(self.send.call_count, 1)

    @mock.patch.object(call_driver, 'PHONE_APPROVALS', True)
    def test_summary_keeps_unconfirmed_answers_with_other_results(self):
        answer = dict(action='answer', text='Use the private queue name')
        uncertain = {'result': 'failed', 'uncertain': True}
        for first, results, summary in (
                ('answer', [{'result': 'sent'}, uncertain], 'Sent 1 answer, 1 maybe sent, check the tab.'),
                ('approve', [uncertain], '1 maybe sent, check the tab, approved 1.'),
                ('answer', [uncertain, uncertain], '2 maybe sent, check the tabs.')):
            with self.subTest(first=first, summary=summary):
                self.clock.now = 0
                self.summary.reset_mock()
                self.make()
                other = dict(self.ask, id='ask-b', pane='%3', thread='thread-b')
                self.planner.live_agenda.return_value = [self.ask['id'], other['id']]
                self.attention.call_candidates.return_value = [self.ask, other]
                self.attention.ask.side_effect = lambda pane, thread: other if pane == '%3' else self.ask
                self.send.side_effect = results
                next_ask = [self.keypad('1', 25)] if len(results) == 2 and results[0] == uncertain else []
                if first == 'approve':
                    self.quick()
                    self.bot.play_after[b'approve'] = [(.6, tone(20, '5'))]
                    self.bot.play_after[b'pin'] = [(i / 10 + .2, tone(21 + i, digit)) for i, digit in enumerate('4167')]
                    self.worker.decide.side_effect = [dict(action='approve'), answer]
                    self.bot.records = ['approve this', 'second answer', 'yes', self.keypad('0', 30)]
                else:
                    self.worker.decide.side_effect = [answer, answer]
                    self.bot.records = ['first answer', 'yes', *next_ask, 'second answer', 'yes', self.keypad('0', 30)]
                self.assertEqual(self.run_session()[-2], summary)
                self.summary.assert_called_once_with(summary)

    @mock.patch.object(call_driver, 'PHONE_APPROVALS', True)
    def test_spoken_approve_cannot_use_buffered_approval_tones(self):
        self.make()
        self.quick()
        self.decision(action='approve')
        self.bot.records = ['approve this transcript', self.keypad('0', 43)]
        self.bot.play_after[b'approve'] = [(0, tone(30, '5')), (0, tone(31, '9'))]
        self.run_session()
        self.pins.check.assert_not_called()
        self.approve.assert_not_called()

    @mock.patch.object(call_driver, 'PHONE_APPROVALS', True)
    def test_delayed_lower_tone_cannot_select_approval(self):
        self.make()
        self.bot.gate_tones = [tone(1, '1')]
        self.quick()
        self.decision(action='approve')
        self.bot.records = ['approve this transcript', self.keypad('0', 20)]
        self.bot.play_after[b'approve'] = [(.6, tone(7, '3')), (1.2, tone(6, '5'))]
        self.run_session()
        self.pins.usable.assert_not_called()
        self.approve.assert_not_called()
        self.log.assert_any_call('stale_tone', call_id='test-call-id')

    @mock.patch.object(call_driver, 'PHONE_APPROVALS', True)
    def test_delayed_choice_before_approval_prompt_end_is_ignored(self):
        self.make()
        self.quick()
        self.decision(action='approve')
        self.bot.records = ['approve this transcript', self.keypad('0', 40)]
        self.bot.play_after[b'approve'] = [(0, tone(31, '3')), (.6, tone(30, '5'))]
        self.run_session()
        self.pins.usable.assert_not_called()
        self.approve.assert_not_called()

    @mock.patch.object(call_driver, 'PHONE_APPROVALS', True)
    def test_delayed_pin_digit_cannot_replace_a_fresh_digit(self):
        self.make()
        self.quick()
        self.decision(action='approve')
        self.bot.records = ['approve this transcript']
        self.bot.play_after[b'approve'] = [(.6, tone(20, '5'))]
        self.bot.play_after[b'pin'] = [(0, tone(22, '9')), (.6, tone(21, '8')),
                                      (1.2, tone(23, '4')), (1.8, tone(24, '1')),
                                      (2.4, tone(25, '6')), (3, tone(26, '7'))]
        self.run_session()
        self.pins.check.assert_called_once_with('4167', 'test-call-id')

    def test_no_quick_approval(self):
        self.make()
        self.bot.records = [self.keypad('5'), self.keypad('0', 21)]
        self.assertIn('This one needs the tab.', self.run_session())
        self.approve.assert_not_called()

    def test_phone_approvals_off_ignores_five_after_spoken_approve(self):
        self.make()
        self.quick()
        self.decision(action='approve')
        self.bot.records = ['approve this transcript', self.keypad('0', 30)]
        for audio in (b'approve', DENY_ONLY_PROMPT.encode()):
            self.bot.play_after[audio] = [(.6, tone(20, '5'))]
        played = self.run_session()
        self.approve.assert_not_called()
        self.assertEqual(self.pins.mock_calls, [])
        self.assertNotIn('pin', played)
        self.assertNotIn('approve', played)
        self.assertIn(DENY_ONLY_PROMPT, played)
        self.assertEqual(self.bot.records, [])

    def test_phone_approvals_off_nine_denies_after_spoken_approve(self):
        self.make()
        self.quick()
        self.decision(action='approve')
        self.bot.records = ['approve this transcript']
        self.bot.play_after[DENY_ONLY_PROMPT.encode()] = [(.6, tone(20, '9'))]
        self.assertIn('Denied.', self.run_session())
        self.approve.assert_called_once_with('%2', 'thread-a', 'digest', 'reject')
        self.assertEqual(self.pins.mock_calls, [])

    def test_phone_approvals_off_zero_or_hash_stops_the_call(self):
        for key in '0#':
            with self.subTest(key=key):
                self.make()
                self.quick()
                self.bot.records = [self.keypad('5'), self.keypad('1', 30)]
                self.bot.play_after[DENY_ONLY_PROMPT.encode()] = [(.6, tone(21, key))]
                self.run_session()
                self.assertEqual(self.bot.records, [self.keypad('1', 30)])
                self.approve.assert_not_called()
                self.assertEqual(self.pins.mock_calls, [])

    @mock.patch.object(call_driver, 'PHONE_APPROVALS', True)
    def test_approval_requires_fresh_key_and_four_distinct_pin_tones(self):
        self.make()
        self.quick()
        self.decision(action='approve')
        self.bot.records = ['approve this transcript']
        self.bot.play_after[b'approve'] = [(.6, tone(20, '5'))]
        self.bot.play_after[b'pin'] = [(.1 + (i + 1) / 10, tone(sequence, key))
                                       for i, (sequence, key) in enumerate([(21, '4'), (21, '8'), (22, '1'), (23, '6'), (24, '7')])]
        self.run_session()
        self.pins.check.assert_called_once_with('4167', 'test-call-id')
        self.approve.assert_called_once_with('%2', 'thread-a', 'digest', 'approve')
        self.assertEqual([op for op, _ in self.bot.requests].count('record'), 1)
        self.assertNotIn('4167', str(self.log.call_args_list))
        self.assertNotIn('Read private queue status', str(self.log.call_args_list))
        self.assertNotIn('approve this transcript', str(self.log.call_args_list))

    @mock.patch.object(call_driver, 'PHONE_APPROVALS', True)
    def test_deny_needs_separate_key_but_no_pin(self):
        self.make()
        self.quick()
        self.bot.records = [self.keypad('9')]
        self.bot.play_after[b'approve'] = [(.6, tone(21, '9'))]
        self.assertIn('Denied.', self.run_session())
        self.approve.assert_called_once_with('%2', 'thread-a', 'digest', 'reject')
        self.pins.usable.assert_not_called()
        self.pins.check.assert_not_called()

    @mock.patch.object(call_driver, 'PHONE_APPROVALS', True)
    def test_changed_prompt_refuses_after_pin(self):
        self.make()
        self.quick()
        self.bot.records = [self.keypad('5'), self.keypad('0', 32)]
        self.bot.play_after[b'approve'] = [(.6, tone(21, '5'))]
        self.bot.play_after[b'pin'] = [(.4 + i / 10, tone(22 + i, key)) for i, key in enumerate('8651')]
        self.approve.side_effect = RuntimeError('private exception')
        self.assertIn('The prompt changed. Nothing was approved.', self.run_session())
        self.assertEqual(self.session.counts['approved'], 0)
        self.assertNotIn('private exception', str(self.log.call_args_list))

    @mock.patch.object(call_driver, 'PHONE_APPROVALS', True)
    def test_pin_timeout_discards_partial_digits(self):
        self.make()
        self.quick()
        self.bot.records = [self.keypad('5'), self.keypad('0', 30)]
        self.bot.play_after[b'approve'] = [(.6, tone(21, '5'))]
        self.bot.play_after[b'pin'] = [(.8, tone(22, '8')), (.9, tone(23, '6')), (21, tone(24, '5'))]
        self.run_session()
        self.pins.check.assert_not_called()
        self.approve.assert_not_called()

    def test_worker_down_refuses_before_create(self):
        self.make()
        self.worker.fixed.side_effect = WorkerError()
        with self.assertRaisesRegex(urgent_call.CallRefused, 'speech worker unavailable'):
            self.driver.place([self.ask])
        self.assertEqual(self.bot.requests, [])

    def test_dnd_during_preflight_releases_the_call_reservation(self):
        self.make()
        with tempfile.TemporaryDirectory() as folder:
            planner = urgent_call.Planner(Path(folder) / 'calls.json', clock=self.clock,
                                          place=self.driver.place, log=self.log)
            self.driver.planner = planner

            def health():
                planner.set_dnd(self.clock() + 3600)
                return True

            self.worker.health.side_effect = health
            with mock.patch.object(self.bot, 'create', side_effect=briskbot_calls.BotError(503)) as create:
                self.assertIsNone(planner.tick([self.ask])['placed'])
            create.assert_not_called()
            self.assertIsNone(planner.status()['live'])
            self.assertEqual(planner.status()['calls_today'], 0)
            self.log.assert_any_call('refused', call_id=mock.ANY, reason='paused')

    def test_live_call_requires_a_reserved_ask_after_preflight(self):
        other = dict(self.ask, id='ask-b', pane='%3')
        snoozed = dict(self.ask, snoozed=True)
        for change, agenda, candidates, rings in (
            ('snoozed', [self.ask], [snoozed], False),
            ('opened', [self.ask], [dict(self.ask, opened=True)], False),
            ('parked', [self.ask], [dict(self.ask, later=True)], False),
            ('gone', [self.ask], [], False),
            ('replaced', [self.ask], [dict(self.ask, id='new-ask')], False),
            ('one still due', [self.ask, other], [snoozed, other], True),
        ):
            with self.subTest(change=change):
                self.make()
                self.attention.call_candidates.return_value = agenda

                def health():
                    self.attention.call_candidates.return_value = candidates
                    return True

                self.worker.health.side_effect = health
                with mock.patch.object(threading, 'Thread'):
                    if rings:
                        self.assertEqual(self.driver.place(agenda), 'test-call-id')
                        self.assertEqual(self.bot.requests, [('create', None)])
                    else:
                        with self.assertRaisesRegex(urgent_call.CallRefused, '^asks gone$'):
                            self.driver.place(agenda)
                        self.assertEqual(self.bot.requests, [])

    def test_test_call_skips_mode_but_obeys_dnd_and_hold(self):
        self.make()
        self.attention.call_candidates.return_value = []
        with tempfile.TemporaryDirectory() as folder:
            planner = urgent_call.Planner(Path(folder) / 'calls.json', clock=self.clock,
                                          settings=lambda: {'mode': 'off'}, place=lambda _: 'declined-call')
            self.driver.planner = planner
            self.worker.health.side_effect = lambda: planner.set_dnd(self.clock() + 60) or True
            with mock.patch.object(self.bot, 'create', side_effect=briskbot_calls.BotError(403)) as create:
                with self.assertRaisesRegex(urgent_call.CallRefused, '^paused$'):
                    self.driver.test_call()
                create.assert_not_called()
                planner.calls_back_on()
                self.worker.health.side_effect = None
                with self.assertRaisesRegex(urgent_call.CallRefused, '^BriskBot HTTP 403$'):
                    self.driver.test_call()
                create.assert_called_once_with()

                planner.settings = lambda: {'mode': 'on'}
                self.assertEqual(planner.tick([self.ask])['placed'], 'declined-call')
                self.assertTrue(planner.finish('declined-call', 'declined'))
                with self.assertRaisesRegex(urgent_call.CallRefused, '^paused$'):
                    self.driver.test_call()
                create.assert_called_once_with()
        self.attention.call_candidates.assert_not_called()

    def test_placement_refusal_uses_status_only(self):
        self.make()
        with mock.patch.object(self.bot, 'create', side_effect=briskbot_calls.BotError(403)):
            with self.assertRaisesRegex(urgent_call.CallRefused, '^BriskBot HTTP 403$'):
                self.driver.place([self.ask])

    def test_mid_call_worker_error_uses_cached_failure(self):
        self.make()
        self.bot.records = ['reply']
        self.worker.decide.side_effect = WorkerError()
        self.assertEqual(self.run_session()[-1], 'failure')
        self.assertEqual(self.bot.requests[-1], ('hangup', None))
        self.send.assert_not_called()
        self.attention.act.assert_not_called()
        self.planner.finish.assert_called_once_with('test-call-id', 'answered', told=['ask-a'])

    def test_stt_failure_waits_for_moment_before_failure_cue(self):
        self.make()
        self.bot.records = ['reply']
        self.worker.transcribe.side_effect = WorkerError()
        request = self.bot.request

        def avoid_overlap(action, *args, **kwargs):
            if action == 'play' and kwargs['payload'] == b'failure' and self.bot.pending:
                raise briskbot_calls.BotError(409)
            return request(action, *args, **kwargs)

        self.bot.request = avoid_overlap
        self.assertEqual(self.run_session()[-2:], ['moment', 'failure'])
        self.send.assert_not_called()

    def test_call_cap_stops_waiting_for_a_record(self):
        self.make()
        # Each repeat opens a record operation. The final one never completes.
        for index in range(18):
            self.bot.records.append(self.keypad('3', 50 + index))
        request = self.bot.request

        def delayed_record(action, *args, **kwargs):
            response = request(action, *args, **kwargs)
            if action == 'record' and self.bot.pending:
                self.bot.pending = [(at + 70, event) for at, event in self.bot.pending]
            return response

        self.bot.request = delayed_record
        self.run_session()
        self.assertEqual(self.clock.now, self.session.established + 900)
        self.assertEqual(self.bot.requests[-1], ('hangup', None))
        self.summary.assert_called_once_with('No changes.')

    def test_gate_cap_hangs_up_without_asking(self):
        self.make()
        self.bot.gate_tones.clear()
        heard = self.run_session()
        self.assertEqual(heard, ['gate', self.SENTENCE] + ['gate'] * 8)
        self.assertGreaterEqual(self.clock.now, self.session.established + 150)
        self.assertNotIn('bot_error', self.events())
        self.planner.finish.assert_called_once_with('test-call-id', 'unanswered', told=[])
        self.assertEqual(self.bot.requests[-1], ('hangup', None))

    def test_snooze_and_summary(self):
        self.make()
        self.bot.records = [self.keypad('2')]
        self.assertIn('1 snoozed for 2 hours.', self.run_session())
        self.attention.act.assert_called_once_with('%2', 'thread-a', 'snooze', ask_id='ask-a', seconds=7200)
        self.summary.assert_called_once_with('1 snoozed for 2 hours.')

    def test_other_asks_require_opt_in_and_can_be_snoozed(self):
        self.make()
        other = dict(id='ask-b', pane='%3', thread='thread-b', next='Review the next item?', urgent=False)
        self.attention.waiting.return_value = [self.ask, other]
        self.attention.ask.side_effect = lambda pane, thread: other if pane == '%3' else self.ask
        self.bot.records = [self.keypad('1'), self.keypad('1', 21), self.keypad('2', 22)]
        heard = self.run_session()
        offered = next(i for i, line in enumerate(heard) if 'other ask waits' in line)
        self.assertIn('Review the next item?', heard[offered + 1])
        self.attention.act.assert_called_once_with('%3', 'thread-b', 'snooze', ask_id='ask-b', seconds=7200)

    def test_zero_ends_at_the_other_asks_offer(self):
        self.make()
        other = dict(id='ask-b', pane='%3', thread='thread-b', next='Review the next item?', urgent=False)
        self.attention.waiting.return_value = [self.ask, other]
        self.bot.records = [self.keypad('1'), self.keypad('0', 21), 'unused']
        self.assertEqual(self.run_session()[-3:], ["1 other ask waits. Press 1 to hear them, or press 0 to end.",
                                                   'No changes.', 'bye'])
        self.assertEqual(self.bot.records, ['unused'])

    def test_joins_new_live_agenda_ask(self):
        self.make()
        new = dict(self.ask, id='ask-new', pane='%3', thread='thread-new', call='New urgent question?')
        self.planner.live_agenda.return_value = [self.ask['id'], new['id']]
        self.attention.call_candidates.return_value = [self.ask, new]
        self.attention.ask.side_effect = lambda pane, thread: new if pane == '%3' else self.ask
        self.bot.records = [self.keypad('1'), self.keypad('0', 21)]
        heard = self.run_session()
        self.assertIn('And 1 more after this.', heard[1])
        self.assertIn('New urgent question?', heard[2])
        self.planner.finish.assert_called_once_with('test-call-id', 'answered', told=['ask-a', 'ask-new'])

    def test_dnd_only_applies_a_future_time_in_the_next_day(self):
        for until, allowed in (('1970-01-01T01:00:00+00:00', True), ('1970-01-03T01:00:00+00:00', False)):
            with self.subTest(until=until):
                self.clock.now = 0
                self.planner.set_dnd.reset_mock()
                self.make()
                self.decision(action='dnd', until=until)
                self.bot.records = ['Do not disturb until then', self.keypad('0')]
                spoken = self.run_session()
                if allowed:
                    self.planner.set_dnd.assert_called_once_with(3600)
                    self.assertTrue(any(line.startswith('No calls until') for line in spoken))
                else:
                    self.planner.set_dnd.assert_not_called()
                    self.assertIn('misheard', spoken)

    def test_one_gate_key_cannot_be_reused_as_turn_input(self):
        self.make()
        self.bot.records = [self.keypad('1', 1) + self.keypad('0', 30)]
        self.assertIn("From The tab:", self.run_session()[1])
        self.send.assert_not_called()
        self.approve.assert_not_called()

    def test_closed_tab_skips_without_opening_it(self):
        self.make()
        self.live = None
        heard = self.run_session()
        self.assertEqual(heard, ['gate', '%2 closed.', 'No changes.', 'bye'])
        self.planner.finish.assert_called_once_with('test-call-id', 'answered', told=[])

    def test_recover_hangs_up_only_a_real_call(self):
        self.make()
        for live in (None, 'pending:old', 'real-call-id'):
            self.planner.status.return_value = {'live': live}
            self.driver.recover()
        self.assertEqual(self.bot.requests, [('hangup', None)])

    def test_test_call_refuses_when_planner_is_live_and_never_writes(self):
        self.make()
        self.planner.status.return_value = {'live': 'existing'}
        with self.assertRaises(urgent_call.CallRefused):
            self.driver.test_call()
        self.planner.status.return_value = {'live': None}
        self.bot.records = [self.stopped_record('#', 'Hello there', delay=.8)]
        finished = threading.Event()
        session_run = self.driver._run

        def run(session):
            try:
                session_run(session)
            finally:
                finished.set()

        self.driver._run = run
        self.assertEqual(self.driver.test_call(), 'test-call-id')
        self.assertTrue(finished.wait(2))
        self.assertEqual(self.bot.sent[1], b'From Tether: This is a test call from Tether. '
                         b'Say a few words, then press hash, and I will repeat them.')
        self.assertIn(b'I heard: Hello there.', self.bot.sent)
        self.planner.finish.assert_not_called()
        self.send.assert_not_called()
        self.approve.assert_not_called()

    def test_test_call_replies_and_logs_how_the_recording_stopped(self):
        unheard = 'I did not hear anything. The test is done.'
        cases = (
            ('hello there', 'I heard: hello there.', dict(stopped='speech', heard=True, latency_ms=0, subcode=0)),
            ('', unheard, dict(stopped='speech', heard=False, latency_ms=0, subcode=0)),
            (self.keypad('1'), 'You pressed 1. The test is done.', dict(stopped='key', key='1', subcode=8514)),
            (self.keypad('#'), unheard, dict(stopped='key', key='#', heard=False, latency_ms=0, subcode=8514)),
            ([], unheard, dict(stopped='key', key=None, subcode=8514)),
            ({'resultInfo': {'subcode': 0}}, unheard, dict(stopped='silence', heard=False, latency_ms=0, subcode=0)),
            ({'resultInfo': None}, unheard, dict(stopped='silence', heard=False, latency_ms=0, subcode=None)),
        )
        for record, reply, fields in cases:
            with self.subTest(record=record):
                self.clock.now = 0
                self.log.reset_mock()
                self.make()
                self.bot.records = [record]
                fixed = {key: self.worker.fixed(key) for key in FIXED}
                session = Session(self.driver, 'test-call-id', [call_driver.TEST_ASK], fixed, True)
                session.run()
                self.assertEqual(self.bot.sent[-3:], [reply.encode(), b'No changes.', b'bye'])
                self.assertEqual([entry.args[0] for entry in self.log.call_args_list],
                                 ['started', 'recorded', 'ask_end', 'ended'])
                self.assertEqual(self.log.call_args_list[1], mock.call('recorded', call_id='test-call-id', **fields))

    def test_test_call_leaves_its_own_voicemail(self):
        self.make('unanswered')
        session = Session(self.driver, 'test-call-id', [call_driver.TEST_ASK], {'gate': b'gate'}, True)
        self.run_on_clock(session)
        self.assertEqual(self.bot.sent[:3], [b'gate', b'This was a Tether test call.', b'gate'])
        self.planner.finish.assert_not_called()

    def test_long_speech_keeps_all_words_and_obeys_worker_limit(self):
        first = 'A short sentence.'
        second = 'Longer words ' * 85 + 'end.'
        parts = list(speech_parts(first + ' ' + second))
        self.assertEqual(parts[0], first)
        self.assertTrue(all(0 < len(part) <= 600 for part in parts))
        self.assertEqual(' '.join(parts), first + ' ' + second)


class PlannerPlacementTests(unittest.TestCase):
    def test_a_real_uuid_call_id_is_not_a_pending_reservation(self):
        real_id = '00000000000040008000000000000000'
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'calls.json'
            reservations = []
            planner = urgent_call.Planner(path)

            def place(agenda):
                reservations.append(planner.status()['live'])
                saved = urgent_call.Planner(path)
                self.assertTrue(saved.is_pending(reservations[0]))
                return real_id

            planner.place = place
            now = planner.clock()
            ask = dict(id='a', pane='%1', call='Needs a reply', grace_end=now, opened=False, snoozed=False, later=False)
            self.assertEqual(planner.tick([ask])['placed'], real_id)
            saved = urgent_call.Planner(path)
            self.assertEqual(saved.status()['live'], real_id)
            self.assertFalse(saved.is_pending(real_id))

    def test_finish_can_arrive_before_create_returns_to_planner(self):
        progressed = threading.Event()
        with tempfile.TemporaryDirectory() as folder:
            planner = urgent_call.Planner(Path(folder) / 'calls.json')
            # Observe either a wait for registration or an early (incorrect) return.
            condition = getattr(planner, 'placement_done', threading.Condition(planner.lock))
            wait = condition.wait_for
            finished = []
            threads = []

            def waiting(predicate, timeout=None):
                progressed.set()
                return wait(predicate, timeout)

            def finish():
                finished.append(planner.finish('real-id', 'unanswered'))
                progressed.set()

            def place(agenda):
                threads.append(threading.Thread(target=finish))
                threads[0].start()
                return 'real-id' if progressed.wait(2) else None

            planner.place = place
            now = planner.clock()
            ask = dict(id='a', pane='%1', call='Needs a reply', grace_end=now, opened=False, snoozed=False, later=False)
            with mock.patch.object(condition, 'wait_for', side_effect=waiting):
                self.assertEqual(planner.tick([ask])['placed'], 'real-id')
                threads[0].join(2)
            self.assertEqual(finished, [True])
            self.assertIsNone(planner.status()['live'])


class BriskBotTests(unittest.TestCase):
    def test_missing_configuration_refuses_without_network(self):
        bot = briskbot_calls.BriskBot()
        with mock.patch.dict('os.environ', {}, clear=True), mock.patch.object(bot, 'fetch') as fetch:
            self.assertFalse(briskbot_calls.available())
            with self.assertRaisesRegex(urgent_call.CallRefused, '^BriskBot calls not configured$'):
                bot.create()
            fetch.assert_not_called()

    def test_call_and_recording_use_separate_tokens_and_https(self):
        bot = briskbot_calls.BriskBot()
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(bot, 'fetch') as fetch:
            token_file = Path(folder) / 'token'
            token_file.write_text('post-token\n')
            with mock.patch.dict('os.environ', BRISKBOT_URL='https://bot.example/',
                                 BRISKBOT_POST_TOKEN_FILE=str(token_file)):
                self.assertTrue(briskbot_calls.available())
                fetch.return_value = b'{"events": [], "seq": 7}'
                bot.request('events', 'call/id', after=7)
                args = fetch.call_args.args
                self.assertEqual(args[:3], ('https://bot.example/agent/call/events?id=call%2Fid&after=7',
                                             'post-token', 'GET'))
            bot.recording(dict(recordingLocation='https://record.example/audio', recordingAccessToken='record-token'))
            self.assertEqual(fetch.call_args.args, ('https://record.example/audio', 'record-token'))
            with self.assertRaises(briskbot_calls.BotError):
                bot.recording(dict(recordingLocation='http://record.example/audio', recordingAccessToken='record-token'))


class CallWiringTests(unittest.TestCase):
    def setUp(self):
        import server
        self.server = server
        self.entry = dict(id='%2', thread='t1', agent='codex', pane_name='Queue', writable=True)
        self.discover = self.enterContext(mock.patch.object(server, 'fresh_sessions', return_value=[self.entry]))
        self.status = self.enterContext(mock.patch.object(server, 'live_status', return_value={'state': 'Idle'}))
        self.store = self.enterContext(mock.patch.object(server.attention, 'STORE'))
        self.store.ask.return_value = dict(id='ask-a', later=None, snoozed_until=None)

    def test_planner_thread_starts_unconfigured_and_checks_config_on_every_tick(self):
        s = self.server
        with mock.patch.object(s.DRIVER, 'recover'), mock.patch.object(s.PLANNER, 'tick') as tick, \
             mock.patch.object(s.urgent_call_api, 'configure') as configure, \
             mock.patch.object(s.briskbot_calls, 'available', side_effect=[False, True, False]) as available, \
             mock.patch.object(s, 'threading') as threading_module, \
             mock.patch.object(s, 'time', wraps=s.time) as clock:
            clock.sleep.side_effect = [None, None, StopIteration]
            s._start_calls()
            thread = threading_module.Thread
            thread.return_value.start.assert_called_once_with()
            configure.assert_called_once_with(settings=s.CALL_SETTINGS, pins=s.PINS, planner=s.PLANNER, driver=s.DRIVER,
                                              record=mock.ANY)
            available.assert_not_called()
            with self.assertRaises(StopIteration):
                thread.call_args.kwargs['target']()
        self.assertEqual(available.call_count, 3)
        self.assertEqual(clock.sleep.call_args_list, [mock.call(15)] * 3)
        self.store.call_candidates.assert_called_once_with(mock.ANY)
        now = self.store.call_candidates.call_args.args[0]
        self.assertEqual(tick.call_count, 3)
        self.assertEqual([call.args[0] for call in tick.call_args_list], [[], self.store.call_candidates.return_value, []])
        self.assertEqual(tick.call_args_list[1].kwargs, {'now': now})

    def test_unconfigured_tick_expires_persisted_call_so_connect_can_succeed(self):
        s = self.server
        now = s.time.time()
        payload = dict(action='connect', url='https://bot.example', token='dummy-secret')
        for age in (urgent_call.CALL_MAX + 1, urgent_call.CALL_MAX - 1):
            with self.subTest(age=age), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'planner.json'
                place = mock.Mock(return_value='call-id')
                planner = urgent_call.Planner(path, clock=lambda: now, place=place)
                ask = dict(id='ask-a', pane='%2', grace_end=now - age, opened=False, snoozed=False, later=False)
                self.assertEqual(planner.tick([ask], now=now - age)['placed'], 'call-id')
                saved = urgent_call.Planner(path, clock=lambda: now, place=place)
                self.assertEqual(saved.status()['live'], 'call-id')
                place.reset_mock()
                config = Path(folder) / 'config/calls/briskbot.json'
                with mock.patch.object(s, 'PLANNER', saved), mock.patch.object(s.DRIVER, 'recover'), \
                     mock.patch.object(s, 'threading') as threads, mock.patch.object(s, 'time') as clock, \
                     mock.patch.object(s.urgent_call_api, '_parts', {}), mock.patch.object(s.approval, 'require'), \
                     mock.patch.object(s.urgent_call_api.call_setup, 'worker_state', return_value={'state': 'stopped'}), \
                     mock.patch.object(s.audit, 'record'), mock.patch.dict('os.environ', {}, clear=True), \
                     mock.patch.object(s.paths, 'CALLS_CONFIG', config, create=True):
                    clock.time.return_value = now
                    clock.sleep.side_effect = StopIteration
                    s._start_calls()
                    with self.assertRaises(StopIteration):
                        threads.Thread.call_args.kwargs['target']()
                    if age > urgent_call.CALL_MAX:
                        self.assertIsNone(urgent_call.Planner(path).status()['live'])
                        self.assertTrue(s.urgent_call_api.act(None, payload)['available'])
                    else:
                        with self.assertRaisesRegex(s.urgent_call_api.Refused, 'A call is live now') as error:
                            s.urgent_call_api.act(None, payload)
                        self.assertEqual(error.exception.status, 409)
                        self.assertFalse(config.exists())
                place.assert_not_called()
        self.store.call_candidates.assert_not_called()

    def test_send_rechecks_ask_and_thread_before_tether_broadcast(self):
        self.store.holding.side_effect = lambda pane, thread, ask_id, due: nullcontext(ask_id == 'ask-a' and due)
        with mock.patch.object(self.server, 'send_text', return_value='submitted') as send:
            self.assertEqual(self.server._call_reply('%2', 't1', 'old-ask', 'Answer')['reason'], 'The ask changed.')
            self.assertEqual(self.server._call_reply('%2', 'old-thread', 'ask-a', 'Answer')['result'], 'skipped')
            send.assert_not_called()
            self.assertEqual(self.server._call_reply('%2', 't1', 'ask-a', 'Answer')['result'], 'sent')
        send.assert_called_once_with(self.entry, '[Answer from Teams call] Answer', 'Idle', user=True, held=True,
                                     hold=mock.ANY)
        self.store.clear.assert_called_once_with('%2', 't1', ask_id='ask-a')

    def test_approve_rechecks_quick_digest_and_audits_inside_send_lock(self):
        self.status.return_value = dict(state='Approval', approval=dict(
            id='new-digest', actionable=True, text='Read the log', options=[{'text': 'Yes'}, {'text': 'No'}]))

        def responder(entry, digest, action, *, on_answer):
            self.assertTrue(self.server.SEND_LOCK.locked())
            on_answer('deny')

        with mock.patch.object(self.server, 'respond_approval', side_effect=responder) as respond, \
             mock.patch.object(self.server.audit, 'record') as record:
            for thread, digest in (('old-thread', 'new-digest'), ('t1', 'old-digest')):
                with self.assertRaises(RuntimeError):
                    self.server._call_approve('%2', thread, digest, 'approve')
            respond.assert_not_called()
            self.server._call_approve('%2', 't1', 'new-digest', 'reject')
            entry, digest, action = respond.call_args.args
            self.assertEqual((entry, digest, action), (self.entry, 'new-digest', 'reject'))
        record.assert_called_once_with('approval.deny', 'Denied a permission prompt in Queue',
                                       tab='Queue', action='deny', via='call', pane='%2', thread='t1')
        self.store.clear.assert_called_once_with('%2', 't1')

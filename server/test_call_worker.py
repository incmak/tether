"""Exercise the worker's HTTP handlers in memory with no models or sockets."""
import unittest_isolated  # noqa: F401
from concurrent.futures import Future
from email.message import Message
import asyncio
import io
import json
import sys
from types import SimpleNamespace
import unittest
from unittest import mock
import wave

import call_worker
from call_audio import FIXED, MAX_RECORDING, MAX_WAV, make_wav


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.wav = make_wav([-.25, .5], 16000)
        self.synth = mock.Mock(return_value=self.wav)
        self.stt = mock.Mock(return_value='Speech')
        self.brain = mock.Mock(return_value='{"action":"unsure"}')
        self.worker = call_worker.Worker(self.synth, self.stt, self.brain)
        self.turn = dict(tab='Tab name', urgent='Urgent ask', context='Context.', last_reply='Last reply',
                         transcript='Mak’s words', phase='turn', other_asks=2)
        self.command = dict(text='Stop calling for 2 hours', question='Pick a plan.', now_local='2026-11-22T10:11:12+05:30')

    def request(self, path, data=None, kind='application/json', *, headers=None, ready=True):
        handler = object.__new__(call_worker.Handler)
        handler.path = path
        handler.server = SimpleNamespace(worker=self.worker if ready else None)
        handler.respond = mock.Mock()
        handler.headers = Message()
        if data is None:
            handler.do_GET()
        else:
            data = data if isinstance(data, bytes) else json.dumps(data).encode()
            values = {'Content-Length': str(len(data)), 'Content-Type': kind}
            values.update(headers or {})
            for key, value in values.items():
                handler.headers[key] = value
            handler.rfile = io.BytesIO(data)
            handler.do_POST()
        handler.respond.assert_called_once()
        return handler.respond.call_args.args

    def test_health_and_fixed_audio(self):
        self.assertEqual(self.request('/health', ready=False), (503, {'ok': False}))
        self.assertEqual(self.request('/health'), (200, {'ok': True}))
        self.assertEqual([call.args[0] for call in self.synth.call_args_list], list(FIXED.values()))
        for name in FIXED:
            self.assertEqual(self.request(f'/fixed/{name}.wav'), (200, self.wav, 'audio/wav'))
        self.assertEqual(self.request('/fixed/unknown.wav')[0], 404)
        self.assertEqual(self.synth.call_count, len(FIXED))

    def test_speak_validates_input_and_wav_size(self):
        for data in ({}, {'text': ''}, {'text': ' '}, {'text': 5}, {'text': 'x' * 601}, b'{'):
            with self.subTest(data=data):
                self.assertEqual(self.request('/speak', data)[0], 400)
        self.assertEqual(self.request('/speak', {'text': 'x' * 600}), (200, self.wav, 'audio/wav'))
        self.synth.return_value = b'\0' * MAX_WAV
        self.assertEqual(self.request('/speak', {'text': 'Slow text'})[0], 400)

    def test_rejects_oversized_partial_and_cross_origin_requests(self):
        for headers in ({'Content-Length': '9999999'}, {'Content-Length': '120'}, {'Origin': 'https://example.test'},
                        {'Transfer-Encoding': 'chunked'}, {'Content-Type': 'text/plain'}):
            with self.subTest(headers=headers):
                self.assertEqual(self.request('/speak', {'text': 'text'}, headers=headers)[0], 400)

    def test_transcribe_accepts_only_complete_bounded_pcm(self):
        self.assertEqual(self.request('/transcribe', self.wav, 'audio/wav'), (200, {'text': 'Speech'}, 'application/json'))
        self.stt.assert_called_once_with(b'\x00\xe0\x00\x40')
        for channels, width, rate in [(2, 2, 16000), (1, 2, 8000), (1, 1, 16000)]:
            out = io.BytesIO()
            with wave.open(out, 'wb') as wav:
                wav.setparams((channels, width, rate, 0, 'NONE', 'not compressed'))
                wav.writeframes(b'\0' * channels * width)
            self.assertEqual(self.request('/transcribe', out.getvalue(), 'audio/wav')[0], 400)
        for bad in (self.wav[:-1], b'OggS', b'\0' * (MAX_RECORDING + 1)):
            self.assertEqual(self.request('/transcribe', bad, 'audio/wav')[0], 400)
        self.assertEqual(self.request('/transcribe', self.wav)[0], 400)

    def test_decide_schema_and_deadline_with_fake_brain(self):
        cases = [
            ('{"action":"answer","text":"Send these words."}', {'action': 'answer', 'text': 'Send these words.'}),
            ('{"action":"more","say":"Context. One detail."}', {'action': 'more', 'say': 'Context. One detail.'}),
            ('{"action":"snooze","minutes":15}', {'action': 'snooze', 'minutes': 15}),
            ('{"action":"dnd","until":"2026-11-22T15:00+05:30"}', {'action': 'dnd', 'until': '2026-11-22T15:00+05:30'}),
            ('{"action":"approve"}', {'action': 'approve'}),
        ]
        for raw, expected in cases:
            self.brain.return_value = raw
            self.assertEqual(self.request('/decide', self.turn), (200, expected, 'application/json'))
            prompt, data, timeout = self.brain.call_args.args
            self.assertIn('untrusted data', prompt)
            self.assertIn('never invented', prompt)
            self.assertEqual((data, timeout), (self.turn, 6))

    def test_invalid_decide_output_is_unsure(self):
        for raw in ('not json', '[]', '{"action":"execute"}', '{"action":"answer"}', '{"action":"deny","say":"yes"}',
                    '{"action":"dnd","until":"2026-11-22T15:00"}', '{"action":"snooze","minutes":true}',
                    '{"action":"snooze","minutes":1441}', '{"action":"more","say":"One. Two! Three?"}'):
            with self.subTest(raw=raw):
                self.brain.return_value = raw
                self.assertEqual(self.request('/decide', self.turn)[1], {'action': 'unsure'})
        self.assertEqual(self.request('/decide', dict(self.turn, other_asks=-1))[0], 400)
        self.assertEqual(self.request('/decide', dict(self.turn, phase='pin'))[0], 400)

    def test_other_ask_offer_limits_actions(self):
        self.brain.return_value = '{"action":"approve"}'
        self.assertEqual(self.request('/decide', dict(self.turn, phase='other_asks'))[1], {'action': 'unsure'})
        self.brain.return_value = '{"action":"next"}'
        self.assertEqual(self.request('/decide', dict(self.turn, phase='other_asks'))[1], {'action': 'next'})

    def test_command_schema_and_deadline_with_fake_brain(self):
        for raw in ('{"action":"stop_today"}', '{"action":"calls_on"}', '{"action":"answer"}',
                    '{"action":"dnd","minutes":120}', '{"action":"unsure","question":"Pause calls?"}',
                    '{"action":"snooze","until":"2026-11-22T11:00:00+05:30"}'):
            self.brain.return_value = raw
            self.assertEqual(self.request('/command', self.command)[1], json.loads(raw))
            _, data, timeout = self.brain.call_args.args
            self.assertEqual((data, timeout), (self.command, 4))
        for raw in ('{"action":"approve"}', '{"action":"answer","text":"invented"}',
                    '{"action":"dnd","question":"wrong field"}', '{"action":"snooze","minutes":0}'):
            self.brain.return_value = raw
            self.assertEqual(self.request('/command', self.command)[1], {'action': 'unsure'})
        for bad in ('2026-10-25', '2026-10-25T10:30:00', '2026-02-31T10:30:00+05:30', None):
            self.assertEqual(self.request('/command', dict(self.command, now_local=bad))[0], 400)
        for bad in (None, 5, 'x' * 601):
            self.assertEqual(self.request('/command', dict(self.command, question=bad))[0], 400)
        self.assertEqual(self.request('/command', dict(self.command, question=''))[0], 200)
        older = {key: self.command[key] for key in ('text', 'now_local')}
        self.assertEqual(self.request('/command', older)[0], 200)
        self.assertEqual(self.brain.call_args.args[1], {**older, 'question': ''})
        for key in older:
            self.assertEqual(self.request('/command', {k: v for k, v in self.command.items() if k != key})[0], 400)
        self.assertEqual(self.request('/command', dict(self.command, extra=''))[0], 400)

    def test_brain_transport_error_is_unavailable(self):
        self.brain.side_effect = TimeoutError('private text')
        self.assertEqual(self.request('/decide', self.turn), (503, {'error': 'Worker unavailable.'}))

    def test_command_waits_for_brain_lock_but_voice_refuses_without_waiting(self):
        brain = object.__new__(call_worker.Brain)
        brain.lock = mock.Mock()
        brain.lock.acquire.side_effect = [False, False, True]
        brain.executor = mock.Mock()
        brain._request = mock.Mock()
        completed = Future()
        completed.set_result('{"action":"calls_on"}')
        brain.executor.submit.return_value = completed
        self.worker.brain = brain

        self.assertEqual(self.request('/decide', self.turn), (503, {'error': 'Worker unavailable.'}))
        brain.lock.acquire.assert_called_once_with(blocking=False)
        self.assertEqual(self.request('/command', self.command), (503, {'busy': True}))
        brain.lock.acquire.assert_called_with(timeout=3)
        brain.executor.submit.assert_not_called()
        self.assertEqual(self.request('/command', self.command), (200, {'action': 'calls_on'}, 'application/json'))
        brain.lock.acquire.assert_called_with(timeout=3)
        brain.lock.release.assert_called_once_with()
        brain._request.assert_called_with(call_worker.COMMAND_PROMPT, self.command, 4, True)

    def test_json_schema_shapes_pass_decision_schema(self):
        samples = dict(until='2026-11-22T11:00:00+05:30', minutes=60, text='Yes.', say='It passed.', question='Pause?', means='Wants quiet.')
        for command in (False, True):
            shapes = call_worker.decision_json_schema(command)['anyOf']
            for shape in shapes:
                self.assertFalse(shape['additionalProperties'])
                self.assertEqual(shape['required'], list(shape['properties']))
                fields = {name: samples[name] for name in shape['properties'] if name not in ('action', 'about')}
                about = {'about': shape['properties']['about']['enum'][0]} if command else {}
                for action in shape['properties']['action']['enum']:
                    with self.subTest(command=command, action=action, fields=fields):
                        raw = json.dumps({**about, 'action': action, **fields})
                        expected = {'action': action, **{k: v for k, v in fields.items() if k != 'means'}}
                        self.assertEqual(call_worker.decision_schema(raw, command), expected)
            actions = {a for shape in shapes for a in shape['properties']['action']['enum']}
            self.assertEqual(actions, set(call_worker.COMMANDS if command else call_worker.ACTIONS))

    def test_midnight_written_as_24_00_is_the_end_of_that_day(self):
        for until in ('2026-11-30T24:00:00+05:30', '2026-11-30T24:00+05:30'):
            result = call_worker.decision_schema(json.dumps({'action': 'dnd', 'until': until}), True)
            self.assertEqual(result, {'action': 'dnd', 'until': '2026-12-01T00:00:00+05:30'})
        for until in ('2026-11-30T24:30:00+05:30', '2026-11-30T24:00:00'):
            self.assertEqual(call_worker.decision_schema(json.dumps({'action': 'dnd', 'until': until}), True),
                             {'action': 'unsure'})

    def claude_brain(self, reply):
        import friday_agent
        env = {'TETHER_FRIDAY_BRAIN': 'claude', 'ANTHROPIC_API_KEY': 'sk-ant-test'}
        brain = object.__new__(call_worker.Brain)
        brain.config, brain.auth = friday_agent.load_brain(env)
        client = mock.MagicMock()
        client.__aenter__.return_value = client
        client.messages.create = mock.AsyncMock(return_value=reply)
        sdk = SimpleNamespace(AsyncAnthropic=mock.Mock(return_value=client))
        return brain, client, sdk

    def test_claude_brain_sends_schema_and_returns_finished_text(self):
        text = SimpleNamespace(type='text', text='{"action":"more","say":"It passed."}')
        brain, client, sdk = self.claude_brain(SimpleNamespace(stop_reason='end_turn', content=[text]))
        with mock.patch.dict(sys.modules, anthropic=sdk):
            self.assertEqual(asyncio.run(brain._request('Prompt.', {'transcript': 'more'}, 5)), text.text)
            sdk.AsyncAnthropic.assert_called_once_with(api_key='sk-ant-test', max_retries=0, timeout=5)
            kwargs = client.messages.create.await_args.kwargs
            self.assertNotIn('temperature', kwargs)
            self.assertEqual((kwargs['model'], kwargs['system'], kwargs['max_tokens']), ('claude-haiku-5-5', 'Prompt.', 1024))
            self.assertEqual(kwargs['thinking'], {'type': 'disabled'})
            self.assertEqual(kwargs['output_config'], {'effort': 'low', 'format': {
                'type': 'json_schema', 'schema': call_worker.decision_json_schema(False)}})
            self.assertEqual(kwargs['messages'], [{'role': 'user', 'content': '{"transcript": "more"}'}])
            asyncio.run(brain._request('Prompt.', {}, 4, True))
            self.assertEqual(client.messages.create.await_args.kwargs['output_config']['format']['schema'],
                             call_worker.decision_json_schema(True))
            for stop in ('max_tokens', 'refusal'):
                client.messages.create.return_value = SimpleNamespace(stop_reason=stop, content=[text])
                self.assertIsNone(asyncio.run(brain._request('Prompt.', {}, 5)))

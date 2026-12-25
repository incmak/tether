import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import agents
import claude_probe
import model_picker
import paths
import saved_accounts
import terminal_input
import ultracode

FIXTURES = Path(__file__).with_name('fixtures')
OPUS_56, OPUS_46 = 'claude-opus-5-6', 'claude-opus-4-6'
STARTED = datetime(2026, 12, 25, 10, tzinfo=timezone.utc)
ON = 'Ultracode on (this session only): dynamic workflows on every task. Effort stays medium.'
OFF = 'Ultracode off. Effort stays medium.'
RULE = '─' * 60


def stamp(minutes):
    return (STARTED + timedelta(minutes=minutes)).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def command(text, minutes=1, name='effort'):
    return {'type': 'system', 'subtype': 'local_command', 'content': f'<local-command-stdout>{text}</local-command-stdout>',
            'commandRun': {'command': name, 'args': ''}, 'timestamp': stamp(minutes)}


def attachment(kind, minutes=1):
    return {'type': 'attachment', 'attachment': {'type': kind}, 'timestamp': stamp(minutes)}


def screen(border):
    return f'● ok\n\n{border}\n❯\xa0\n{RULE}\n  ? for shortcuts\n'


class UltracodeTests(unittest.TestCase):
    def setUp(self):
        self.transcript = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'chat.jsonl'
        self.enterContext(mock.patch.object(agents, 'started_ms', return_value=int(STARTED.timestamp() * 1000)))
        self.enterContext(mock.patch.object(ultracode, '_last', {}))
        self.entry = {'id': '%1', 'agent': 'claude', 'agent_version': '2.1.358', 'process_start': '1', 'transcript': str(self.transcript)}

    def write(self, *records):
        with self.transcript.open('a') as stream:
            stream.write(''.join(json.dumps(record) + '\n' for record in records))

    def state(self, border=f'{"─" * 40} my chat ─', **entry):
        return ultracode.state({**self.entry, **entry}, lambda: screen(border))['state']

    def test_the_last_record_of_this_process_wins(self):
        self.write(command(ON, 1))
        self.assertIs(self.state(), True)
        self.write(command(OFF, 2))
        self.assertIs(self.state(), False)
        self.write(attachment('ultra_effort_enter', 3))
        self.assertIs(self.state(), True)
        self.write({'type': 'user', 'message': {'role': 'user', 'content': 'hi'}, 'timestamp': stamp(4)})
        self.assertIs(self.state(), True)

    def test_after_another_model_or_effort_change_only_the_border_tells(self):
        for text, name in (('Set model to `Opus 5.6` for this session only with high effort', 'model'), ('Set effort level to high', 'effort')):
            self.write(command(ON, 1), command(text, 2, name))
            with self.subTest(name=name):
                self.assertIsNone(self.state())
                self.assertIs(self.state(RULE), False)

    def test_quoted_words_and_records_from_before_the_process_prove_nothing(self):
        quoted = f'<local-command-stdout>{ON}</local-command-stdout>'
        self.write(attachment('ultra_effort_enter', -1), command(ON, -1), command(ON, 1, name='model'),
                   {'type': 'user', 'message': {'role': 'user', 'content': f'see {quoted}'}, 'timestamp': stamp(1)},
                   {'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': quoted}]}, 'timestamp': stamp(1)})
        found = ultracode.state(self.entry, lambda: screen(f'{"─" * 40} my chat ─'))
        self.assertIsNone(found['state'])
        self.assertTrue(found['reason'])

    def test_the_prompt_border_tells_when_no_record_does(self):
        word = f'{"─" * 48} ultracode ─'
        self.assertIs(self.state(word), True)
        self.assertIs(self.state(RULE), False)
        self.assertIsNone(self.state(word, agent_name='ultracode'))
        self.assertIsNone(self.state(RULE, agent_version='2.1.357'))
        self.assertIsNone(ultracode.state(self.entry, lambda: 'Unknown screen\n')['state'])

    def test_receipt_takes_only_the_wanted_change_after_the_mark(self):
        self.write(command(ON, 1))
        with mock.patch.object(ultracode.time, 'time', return_value=(STARTED + timedelta(minutes=2)).timestamp()):
            marked = ultracode.mark(self.entry)
        self.write(command(OFF, 3), attachment('ultra_effort_enter', 3))
        with mock.patch.object(ultracode, 'WAIT', 0):
            self.assertIsNone(ultracode.receipt(marked, True))
            self.assertEqual(ultracode.receipt(marked, False), OFF)

    def test_mark_starts_at_zero_in_a_new_chat_and_refuses_an_unknown_path(self):
        self.assertEqual(ultracode.mark(self.entry)[:2], (str(self.transcript), 0))
        for entry in ({'transcript': None}, {'pending_conversation': True}):
            with self.assertRaises(model_picker.PickerError):
                ultracode.mark({**self.entry, **entry})


class ClaudeListTests(unittest.TestCase):
    def setUp(self):
        reply = json.loads((FIXTURES / 'claude_2.1.358_models/initialize.json').read_text())
        self.enterContext(mock.patch.object(claude_probe, '_init', {}))
        self.ask = self.enterContext(mock.patch.object(claude_probe, 'ask', return_value={'initialize': reply}))
        self.enterContext(mock.patch.object(subprocess, 'run', side_effect=AssertionError('no terminal')))
        self.entry = {'id': '%1', 'agent': 'claude', 'agent_version': '2.1.358'}

    def test_each_model_has_its_own_levels_and_only_the_current_older_model_is_listed(self):
        found = model_picker.listed_options(self.entry, OPUS_56, 'high')
        self.assertEqual([row['label'] for row in found['models']], ['Opus 5.6', 'Fable 5.2', 'Sonnet 5.6', 'Haiku 5.5'])
        self.assertEqual([row['label'] for row in found['models'] if row['current']], ['Opus 5.6'])
        self.assertEqual((found['efforts'], found['current_effort']), (['low', 'medium', 'high', 'xhigh', 'max'], 'high'))
        older = model_picker.listed_options(self.entry, OPUS_46)
        self.assertEqual(older['efforts'], ['low', 'medium', 'high', 'max'])
        self.assertTrue(ultracode.refusal(self.entry, older['efforts']))
        haiku = model_picker.listed_options(self.entry, 'claude-haiku-4-5-20251001')
        self.assertEqual([(row['label'], row['effort']) for row in haiku['models'] if row['current']], [('Haiku 4.5', False)])
        unknown = model_picker.listed_options(self.entry)
        self.assertFalse(any(row['current'] for row in unknown['models']))
        self.assertEqual(ultracode.refusal(self.entry), '')
        self.ask.assert_called_once()

    def test_a_refresh_or_a_newer_tab_asks_claude_again(self):
        model_picker.listed_options(self.entry)
        model_picker.listed_options(self.entry, refresh=True)
        self.assertEqual(self.ask.call_count, 2)
        model_picker.listed_options({**self.entry, 'agent_version': '2.1.359'})
        self.assertEqual(self.ask.call_count, 3)

    def test_a_failed_read_is_an_error_and_is_tried_again(self):
        good = self.ask.return_value
        self.ask.side_effect = RuntimeError('no answer')
        with self.assertRaises(model_picker.PickerError):
            model_picker.listed_options(self.entry)
        self.ask.side_effect = None
        self.assertTrue(model_picker.listed_options(self.entry)['models'])
        self.ask.side_effect = RuntimeError('no answer')
        with self.assertRaises(model_picker.PickerError):
            model_picker.listed_options(self.entry, refresh=True)
        self.assertEqual(claude_probe.commands(None), claude_probe.summarize_init(good['initialize']))  # the "/" menu keeps its list

    def test_an_account_switch_drops_the_list(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(paths, 'CACHE', Path(folder)):
            model_picker.listed_options(self.entry)
            saved_accounts.record_switch('claude')
            model_picker.listed_options(self.entry)
        self.assertEqual(self.ask.call_count, 2)


class SetUltracodeTests(unittest.TestCase):
    def setUp(self):
        import server
        self.server = server
        self.entry = {'id': '%1', 'agent': 'claude', 'agent_version': '2.1.358', 'thread': 't', 'transcript': '/work/chat.jsonl'}
        self.enterContext(mock.patch.object(server, 'screen_write'))
        self.enterContext(mock.patch.object(server.pane_transition, 'check'))
        self.live = self.enterContext(mock.patch.object(server, 'live_status', return_value={'state': 'Idle'}))
        self.submit = self.enterContext(mock.patch.object(server, 'submit_locked'))
        self.receipt = self.enterContext(mock.patch.object(ultracode, 'receipt', side_effect=self.unlocked))
        self.found = ON

    def unlocked(self, *_):
        self.assertFalse(self.server.SEND_LOCK.locked())
        return self.found

    def test_types_only_the_session_command_and_returns_the_receipt(self):
        for on, typed in ((True, '/effort ultracode'), (False, '/effort ultracode off')):
            self.assertEqual(self.server._set_ultracode(self.entry, {'ultracode': on}), ON)
            self.assertEqual(self.submit.call_args.args[0], typed)
            self.assertFalse(self.submit.call_args.kwargs.get('user'))  # a tab that is marked Done stays Done

    def test_no_receipt_is_no_success_and_a_receipt_settles_an_uncertain_send(self):
        self.submit.side_effect = terminal_input.UnconfirmedDelivery('not sure')
        self.assertEqual(self.server._set_ultracode(self.entry, {'ultracode': True}), ON)
        self.found = None
        with self.assertRaisesRegex(RuntimeError, 'not sure'):
            self.server._set_ultracode(self.entry, {'ultracode': True})
        self.submit.side_effect = None
        with self.assertRaisesRegex(RuntimeError, 'did not confirm'):
            self.server._set_ultracode(self.entry, {'ultracode': True})

    def test_refuses_before_typing(self):
        with self.assertRaises(ValueError):
            self.server._set_ultracode(self.entry, {'ultracode': 'on'})
        with self.assertRaisesRegex(RuntimeError, '2.1.284'):
            self.server._set_ultracode({**self.entry, 'agent_version': '2.1.283'}, {'ultracode': True})
        self.live.return_value = {'state': 'Working'}
        with self.assertRaisesRegex(RuntimeError, 'when the turn ends'):
            self.server._set_ultracode(self.entry, {'ultracode': True})
        self.submit.assert_not_called()


if __name__ == '__main__':
    unittest.main()

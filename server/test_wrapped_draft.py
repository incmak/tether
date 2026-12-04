import unittest_isolated  # noqa: F401
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import terminal_input as terminal


FIXTURES = Path(__file__).parent / 'fixtures' / 'claude_2.1.336_wrapped_draft'
THREAD = 'e864ad36-3495-42f0-8d75-2bee0342d7b5'
SOFT = 'Probe four: write a 400 word essay about forests.'
HARD = 'Probe four: write a 400 word essay about\nforests.'
QUEUED = 'Queued A: a note that is long enough to wrap on this screen.\nQueued B: short.'


class ClaudeDraftTextTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.history = self.directory / 'history.jsonl'
        self.entry = {'id': '%test', 'agent': 'claude', 'thread': THREAD}

    def write_history(self, *texts, thread=THREAD):
        self.history.write_text(''.join(json.dumps({'sessionId': thread, 'display': text}) + '\n' for text in texts))

    def rows(self, fixture):
        with patch.object(terminal, 'capture', return_value=(FIXTURES / fixture).read_text()):
            return terminal.prompt_draft(self.entry)

    def recover(self, fixture):
        return terminal.claude_draft_text(self.entry, self.rows(fixture), history=self.history)

    def test_soft_wrap_uses_one_line_from_prompt_history(self):
        self.write_history(SOFT)
        self.assertEqual(self.recover('soft_wrap.ansi'), SOFT)

    def test_same_screen_keeps_real_newline_from_prompt_history(self):
        self.history.write_bytes((FIXTURES / 'history.jsonl').read_bytes())
        self.assertEqual(self.rows('soft_wrap.ansi'), self.rows('hard_newline.ansi'))
        self.assertEqual(self.recover('hard_newline.ansi'), HARD)

    def test_wrapped_long_token_keeps_original_spacing(self):
        text = 'Fetch https://example.com/a/very/long/path/that/has/no/spaces/at/all/anywhere/in/it ok'
        self.write_history(text)
        self.assertEqual(self.recover('long_token.ansi'), text)

    def test_two_queued_messages_use_consecutive_transcript_entries(self):
        transcript = self.directory / 'transcript.jsonl'
        transcript.write_bytes((FIXTURES / 'transcript_queue.jsonl').read_bytes())
        self.entry['transcript'] = transcript
        self.assertEqual(self.recover('unqueue_two.ansi'), QUEUED)

    def test_no_matching_record_refuses_recovery(self):
        self.history.write_text('malformed JSON\nnull\n')
        self.assertIsNone(self.recover('soft_wrap.ansi'))

    def test_history_of_another_session_refuses_recovery(self):
        self.write_history(SOFT, thread='d532c3d4-6279-4509-9660-7a621c52ee83')
        self.assertIsNone(self.recover('soft_wrap.ansi'))

    def test_missing_or_invalid_thread_refuses_recovery(self):
        transcript = self.directory / 'transcript.jsonl'
        transcript.write_bytes((FIXTURES / 'transcript_queue.jsonl').read_bytes())
        self.entry['transcript'] = transcript
        del self.entry['thread']
        self.assertIsNone(self.recover('unqueue_two.ansi'))
        self.entry['thread'] = 'invalid'
        self.assertIsNone(self.recover('unqueue_two.ansi'))

    def test_two_distinct_matches_refuse_recovery(self):
        self.write_history(SOFT, HARD)
        self.assertIsNone(self.recover('soft_wrap.ansi'))

    def test_one_row_is_returned_without_reading_files(self):
        with patch('builtins.open') as read:
            self.assertEqual(terminal.claude_draft_text(self.entry, ['', 'one row', ''], history=self.history), 'one row')
        read.assert_not_called()

    def test_newline_inside_a_screen_row_is_not_a_match(self):
        self.write_history('Probe four: write\na 400 word essay about forests.')
        self.assertIsNone(self.recover('soft_wrap.ansi'))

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


def queue_operation(operation, **fields):
    return dict(type='queue-operation', operation=operation, **fields)


class ClaudeDraftTextTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.history = self.directory / 'history.jsonl'
        self.transcript = self.directory / 'transcript.jsonl'
        self.entry = {'id': '%test', 'agent': 'claude', 'thread': THREAD, 'transcript': self.transcript}

    def write_history(self, *texts, thread=THREAD):
        self.history.write_text(''.join(json.dumps({'sessionId': thread, 'display': text}) + '\n' for text in texts))

    def write_transcript(self, *records):
        self.transcript.write_text(''.join(json.dumps(record) + '\n' for record in records))

    def rows(self, fixture):
        with patch.object(terminal, 'capture', return_value=(FIXTURES / fixture).read_text()):
            return terminal.prompt_draft(self.entry)

    def recover(self, fixture):
        return self.recover_rows(self.rows(fixture))

    def recover_rows(self, rows):
        return terminal.claude_draft_text(self.entry, rows, history=self.history)

    def test_soft_wrap_uses_one_line_from_prompt_history(self):
        self.write_history(SOFT)
        self.assertEqual(self.recover('soft_wrap.ansi'), SOFT)

    def test_same_screen_keeps_real_newline_from_prompt_history(self):
        # Replay the history as it stood before the next prompt in the probe.
        with self.history.open('wb') as history:
            for line in (FIXTURES / 'history.jsonl').read_bytes().splitlines(keepends=True):
                history.write(line)
                if json.loads(line)['display'] == HARD:
                    break
        self.assertEqual(self.rows('soft_wrap.ansi'), self.rows('hard_newline.ansi'))
        self.assertEqual(self.recover('hard_newline.ansi'), HARD)

    def test_wrapped_long_token_keeps_original_spacing(self):
        text = 'Fetch https://example.com/a/very/long/path/that/has/no/spaces/at/all/anywhere/in/it ok'
        self.write_history(text)
        self.assertEqual(self.recover('long_token.ansi'), text)

    def test_two_queued_messages_match_before_and_after_pop_all(self):
        lines = (FIXTURES / 'transcript_queue.jsonl').read_bytes().splitlines(keepends=True)
        for state, records in (('pending', lines[:-2]), ('popped', lines)):
            with self.subTest(state=state):
                self.transcript.write_bytes(b''.join(records))
                self.assertEqual(self.recover('unqueue_two.ansi'), QUEUED)

    def test_no_matching_record_refuses_recovery(self):
        self.history.write_text('malformed JSON\nnull\n')
        self.assertIsNone(self.recover('soft_wrap.ansi'))

    def test_history_of_another_session_refuses_recovery(self):
        self.write_history(SOFT, thread='d532c3d4-6279-4509-9660-7a621c52ee83')
        self.assertIsNone(self.recover('soft_wrap.ansi'))

    def test_missing_or_invalid_thread_refuses_recovery(self):
        self.transcript.write_bytes((FIXTURES / 'transcript_queue.jsonl').read_bytes())
        del self.entry['thread']
        self.assertIsNone(self.recover('unqueue_two.ansi'))
        self.entry['thread'] = 'invalid'
        self.assertIsNone(self.recover('unqueue_two.ansi'))

    def test_two_distinct_matches_refuse_recovery(self):
        self.write_history(SOFT)
        self.write_transcript(queue_operation('enqueue', content=HARD))
        self.assertIsNone(self.recover('soft_wrap.ansi'))

    def test_same_text_from_both_sources_is_one_match(self):
        self.write_history(HARD)
        self.write_transcript(queue_operation('enqueue', content=HARD))
        self.assertEqual(self.recover('soft_wrap.ansi'), HARD)

    def test_one_row_is_returned_without_reading_files(self):
        with patch('builtins.open') as read:
            self.assertEqual(terminal.claude_draft_text(self.entry, ['', 'one row', ''], history=self.history), 'one row')
        read.assert_not_called()

    def test_newline_inside_a_screen_row_is_not_a_match(self):
        self.write_history('Probe four: write\na 400 word essay about forests.')
        self.assertIsNone(self.recover('soft_wrap.ansi'))

    def test_spaces_inside_a_screen_row_must_match(self):
        self.write_history('ab cd\nef')
        self.assertIsNone(self.recover_rows(['abc d', 'ef']))

    def test_missing_blank_row_refuses_recovery(self):
        self.write_history('ab cd\nef')
        self.assertIsNone(self.recover_rows(['ab cd', '', 'ef']))

    def test_matching_blank_row_keeps_real_line_breaks(self):
        self.write_history('ab\n\ncd')
        self.assertEqual(self.recover_rows(['ab', '', 'cd']), 'ab\n\ncd')

    def test_only_latest_prompt_of_this_session_can_match(self):
        self.history.write_bytes((FIXTURES / 'history.jsonl').read_bytes())
        self.assertIsNone(self.recover('hard_newline.ansi'))
        with self.history.open('a') as history:
            history.write(json.dumps({'sessionId': THREAD, 'display': HARD}) + '\n')
            history.write(json.dumps({'sessionId': 'another-session', 'display': SOFT}) + '\n')
        self.assertEqual(self.recover('hard_newline.ansi'), HARD)

    def test_removed_queue_item_cannot_match(self):
        self.write_transcript(queue_operation('enqueue', content=SOFT),
                              queue_operation('remove', content=SOFT),
                              queue_operation('enqueue', content='queued\nnow'))
        self.assertIsNone(self.recover('soft_wrap.ansi'))
        self.assertEqual(self.recover_rows(['queued', 'now']), 'queued\nnow')

    def test_other_session_and_sidechain_queue_records_are_ignored(self):
        self.write_transcript(queue_operation('enqueue', content=SOFT, sessionId='another-session'),
                              queue_operation('enqueue', content=HARD, isSidechain=True),
                              queue_operation('enqueue', content='queued\nnow', sessionId=THREAD))
        self.assertIsNone(self.recover('soft_wrap.ansi'))
        self.assertEqual(self.recover_rows(['queued', 'now']), 'queued\nnow')

    def test_dequeue_prefers_prompt_over_task_notification(self):
        notice = '<task-notification>\nDone\n</task-notification>'
        self.write_transcript(queue_operation('enqueue', content=notice),
                              queue_operation('enqueue', content=SOFT),
                              queue_operation('dequeue'))
        self.assertEqual(self.recover_rows(notice.splitlines()), notice)
        self.assertIsNone(self.recover('soft_wrap.ansi'))

    def test_pop_all_starts_a_new_batch_after_another_queue_operation(self):
        self.write_transcript(queue_operation('popAll', content=SOFT),
                              queue_operation('dequeue'),
                              queue_operation('popAll', content='queued\nnow'))
        self.assertEqual(self.recover_rows(['queued', 'now']), 'queued\nnow')
        self.assertIsNone(self.recover('soft_wrap.ansi'))

    def test_enqueue_after_pop_all_discards_the_batch(self):
        self.write_transcript(queue_operation('enqueue', content=SOFT),
                              queue_operation('popAll', content=SOFT),
                              queue_operation('enqueue', content='queued\nnow'))
        self.assertEqual(self.recover_rows(['queued', 'now']), 'queued\nnow')
        self.assertIsNone(self.recover('soft_wrap.ansi'))
        with self.transcript.open('a') as transcript:
            transcript.write(json.dumps(queue_operation('dequeue')) + '\n')
        self.assertIsNone(self.recover('soft_wrap.ansi'))

    def test_queue_records_outside_transcript_tail_cannot_match(self):
        self.write_transcript(queue_operation('enqueue', content=SOFT))
        padding = b'{"type":"assistant","padding":"' + b'x' * 1024 + b'"}\n'
        with self.transcript.open('ab') as transcript:
            transcript.write(padding * 8192)
        self.assertIsNone(self.recover('soft_wrap.ansi'))
        with self.transcript.open('a') as transcript:
            transcript.write(json.dumps(queue_operation('enqueue', content=SOFT)) + '\n')
        self.assertEqual(self.recover('soft_wrap.ansi'), SOFT)

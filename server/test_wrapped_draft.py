import unittest_isolated  # noqa: F401
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import terminal_input as terminal


FIXTURES = Path(__file__).parent / 'fixtures' / 'claude_2.1.336_wrapped_draft'
THREAD = 'e864ad36-3495-42f0-8d75-2bee0342d7b5'
UP_THREAD = '8d9ca11f-0257-40f2-befd-191452cecee2'
SOFT = 'Probe four: write a 400 word essay about forests.'
HARD = 'Probe four: write a 400 word essay about\nforests.'
QUEUED = ['Queued A: a note that is long enough to wrap on this screen.', 'Queued B: short.']
TURN_START = 1767225601000


def user_prompt(content, *, timestamp='2026-01-01T00:00:00Z', **fields):
    return dict(type='user', timestamp=timestamp, message={'content': content}, **fields)


def queue_operation(operation, content, **fields):
    return dict(type='queue-operation', operation=operation, content=content, **fields)


class ClaudeDraftTextTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.transcript = directory / 'transcript.jsonl'
        self.entry = {'id': '%test', 'agent': 'claude', 'thread': THREAD, 'transcript': self.transcript}

    def write_transcript(self, *records):
        self.transcript.write_text(''.join(json.dumps(record) + '\n' for record in records))

    def rows(self, fixture):
        with patch.object(terminal, 'capture', return_value=(FIXTURES / fixture).read_text()):
            return terminal.prompt_draft(self.entry)

    def recover(self, fixture, **kwargs):
        return self.recover_rows(self.rows(fixture), **kwargs)

    def recover_rows(self, rows, **kwargs):
        if not kwargs:
            kwargs = {'turn_start': TURN_START}
        return terminal.claude_draft_text(self.entry, rows, **kwargs)

    def test_soft_wrap_uses_one_line_from_last_typed_prompt(self):
        self.write_transcript(user_prompt(SOFT, sessionId=THREAD))
        self.assertEqual(self.recover('soft_wrap.ansi'), SOFT)

    def test_same_screen_keeps_real_newline_from_last_typed_prompt(self):
        content = [{'type': 'text', 'text': HARD}]
        self.transcript.write_text(json.dumps(user_prompt(content), separators=(',', ':')) + '\n')
        self.assertEqual(self.rows('soft_wrap.ansi'), self.rows('hard_newline.ansi'))
        self.assertEqual(self.recover('hard_newline.ansi'), HARD)

    def test_wrapped_long_token_keeps_original_spacing(self):
        text = 'Fetch https://example.com/a/very/long/path/that/has/no/spaces/at/all/anywhere/in/it ok'
        self.write_transcript(user_prompt(text))
        self.assertEqual(self.recover('long_token.ansi'), text)

    def test_no_matching_record_refuses_recovery(self):
        self.assertIsNone(self.recover('soft_wrap.ansi'))
        self.transcript.write_text('malformed JSON\nnull\n')
        self.assertIsNone(self.recover('soft_wrap.ansi'))

    def test_missing_or_invalid_thread_refuses_recovery(self):
        self.write_transcript(user_prompt(SOFT))
        del self.entry['thread']
        self.assertIsNone(self.recover('soft_wrap.ansi'))
        self.entry['thread'] = 'invalid'
        self.assertIsNone(self.recover('soft_wrap.ansi'))

    def test_reply_or_turn_end_disqualifies_typed_prompt(self):
        replies = (
            {'type': 'assistant'},
            {'type': 'system', 'subtype': 'turn_duration'},
            user_prompt([{'type': 'tool_result', 'content': 'result'}]),
        )
        for reply in replies:
            with self.subTest(reply=reply):
                self.write_transcript(user_prompt(SOFT), reply)
                self.assertIsNone(self.recover('soft_wrap.ansi'))

    def test_non_turn_records_do_not_disqualify_typed_prompt(self):
        self.write_transcript(user_prompt(SOFT),
                              {'type': 'attachment'},
                              {'type': 'api-request'},
                              {'type': 'last-prompt'})
        self.assertEqual(self.recover('soft_wrap.ansi'), SOFT)

    def test_older_matching_prompt_cannot_replace_last_typed_prompt(self):
        self.write_transcript(user_prompt(SOFT), user_prompt('a different prompt'))
        self.assertIsNone(self.recover('soft_wrap.ansi'))

    def test_stale_or_unreadable_prompt_timestamp_refuses_recovery(self):
        for timestamp in ('2025-12-31T23:59:59.999Z', 'unreadable', None):
            with self.subTest(timestamp=timestamp):
                self.write_transcript(user_prompt(SOFT, timestamp=timestamp))
                self.assertIsNone(self.recover('soft_wrap.ansi'))

    def test_sidechain_and_other_session_records_are_ignored(self):
        excluded = (
            user_prompt(HARD, isSidechain=True),
            user_prompt(HARD, sessionId=UP_THREAD),
            {'type': 'assistant', 'isSidechain': True},
            {'type': 'assistant', 'sessionId': UP_THREAD},
        )
        self.write_transcript(*excluded)
        self.assertIsNone(self.recover('soft_wrap.ansi'))
        self.write_transcript(user_prompt(SOFT), *excluded)
        self.assertEqual(self.recover('soft_wrap.ansi'), SOFT)

    def test_generated_and_multipart_user_records_are_not_typed_prompts(self):
        excluded = (
            user_prompt(HARD, isMeta=True),
            user_prompt(HARD, isCompactSummary=True),
            user_prompt(HARD, toolUseResult='result'),
            user_prompt(HARD, turnOrigin='scheduled'),
            user_prompt([{'type': 'text', 'text': SOFT}, {'type': 'image'}]),
        )
        for record in excluded:
            with self.subTest(record=record):
                self.write_transcript(record)
                self.assertIsNone(self.recover('soft_wrap.ansi'))
        for prefix in ('[Request interrupted', '<command-name>', '<local-command-', '<task-notification>',
                       '<bash-input>', '<bash-stdout>', '<bash-stderr>'):
            with self.subTest(prefix=prefix):
                self.write_transcript(user_prompt(prefix + '\nsecond row'))
                self.assertIsNone(self.recover_rows([prefix, 'second row']))

    def test_a_later_unreadable_user_record_ends_the_candidate(self):
        later = (
            user_prompt([{'type': 'text', 'text': 'look'}, {'type': 'image'}]),
            user_prompt('<command-name>/model</command-name>'),
            user_prompt([{'type': 'tool_result', 'content': 'ok'}]),
            user_prompt('[Request interrupted by user]'),
        )
        for record in later:
            with self.subTest(record=record):
                self.write_transcript(user_prompt(SOFT), record)
                self.assertIsNone(self.recover('soft_wrap.ansi'))
        self.write_transcript(user_prompt(SOFT), user_prompt('hook context', isMeta=True))
        self.assertEqual(self.recover('soft_wrap.ansi'), SOFT)

    def test_prompt_outside_transcript_tail_cannot_match(self):
        self.write_transcript(user_prompt(SOFT))
        padding = b'{"type":"attachment","padding":"' + b'x' * 1024 + b'"}\n'
        with self.transcript.open('ab') as transcript:
            transcript.write(padding * 8192)
        self.assertIsNone(self.recover('soft_wrap.ansi'))
        with self.transcript.open('a') as transcript:
            transcript.write(json.dumps(user_prompt(HARD)) + '\n')
        self.assertEqual(self.recover('soft_wrap.ansi'), HARD)

    def test_only_pop_all_after_up_can_match(self):
        transcript = (FIXTURES / 'transcript_up_and_stop.jsonl').read_bytes()
        first_pop = next(line for line in transcript.splitlines() if b'"popAll"' in line)
        self.transcript.write_bytes(transcript)
        self.entry['thread'] = UP_THREAD
        rows = ['Queued G: a note that is long enough to wrap on', 'this screen.', 'Queued H: short.']
        self.assertEqual(self.recover_rows(rows, popped_after=transcript.index(first_pop)),
                         'Queued G: a note that is long enough to wrap on this screen.\nQueued H: short.')
        self.assertIsNone(self.recover_rows(rows, popped_after=len(transcript)))

    def test_two_queued_messages_match_the_pop_all_after_up(self):
        transcript = (FIXTURES / 'transcript_queue.jsonl').read_bytes()
        first_pop = next(line for line in transcript.splitlines() if b'"popAll"' in line)
        self.transcript.write_bytes(transcript)
        self.assertEqual(self.recover('unqueue_two.ansi', popped_after=transcript.index(first_pop)),
                         'Queued A: a note that is long enough to wrap on this screen.\nQueued B: short.')

    def test_two_queued_messages_match_the_page_without_a_transcript(self):
        del self.entry['transcript']
        self.assertEqual(self.recover('unqueue_two.ansi', queued=QUEUED), '\n'.join(QUEUED))

    def test_extra_or_reordered_page_items_refuse_recovery(self):
        for queued in ([*QUEUED, 'Extra item'], QUEUED[::-1]):
            with self.subTest(queued=queued):
                self.assertIsNone(self.recover('unqueue_two.ansi', queued=queued))

    def test_equal_page_and_pop_all_candidates_count_as_one_match(self):
        self.write_transcript(*(queue_operation('popAll', text) for text in QUEUED))
        self.assertEqual(self.recover('unqueue_two.ansi', popped_after=0, queued=QUEUED), '\n'.join(QUEUED))

    def test_distinct_matching_page_and_pop_all_candidates_refuse_recovery(self):
        hard_wrap = QUEUED[0].replace('wrap on', 'wrap\non')
        self.write_transcript(queue_operation('popAll', hard_wrap), queue_operation('popAll', QUEUED[1]))
        self.assertEqual(self.recover('unqueue_two.ansi', popped_after=0), '\n'.join([hard_wrap, QUEUED[1]]))
        self.assertIsNone(self.recover('unqueue_two.ansi', popped_after=0, queued=QUEUED))

    def test_old_matching_pop_all_and_new_enqueue_cannot_match(self):
        self.write_transcript(queue_operation('popAll', HARD))
        offset = self.transcript.stat().st_size
        with self.transcript.open('a') as transcript:
            transcript.write(json.dumps(queue_operation('enqueue', HARD)) + '\n')
        self.assertIsNone(self.recover('hard_newline.ansi', popped_after=offset))

    def test_pop_all_skips_foreign_sidechain_and_partial_records(self):
        self.write_transcript(queue_operation('popAll', 'old batch'),
                              queue_operation('popAll', SOFT, sessionId=UP_THREAD),
                              queue_operation('popAll', SOFT, isSidechain=True),
                              queue_operation('popAll', 42),
                              queue_operation('popAll', HARD))
        self.assertEqual(self.recover('hard_newline.ansi', popped_after=1), HARD)

    def test_one_row_is_returned_without_reading_files(self):
        with patch('builtins.open') as read:
            self.assertEqual(self.recover_rows(['one row']), 'one row')
            self.assertEqual(self.recover_rows(['one row'], popped_after=0), 'one row')
        read.assert_not_called()

    def test_blank_edge_rows_require_a_record_even_with_one_text_row(self):
        self.assertIsNone(self.recover_rows(['', 'one row', '']))

    def test_extra_edge_newlines_refuse_recovery(self):
        for text in ('\n\nab\ncd', 'ab\ncd\n\n', '\n\nab\ncd\n\n'):
            with self.subTest(text=text):
                self.write_transcript(user_prompt(text))
                self.assertIsNone(self.recover_rows(['ab', 'cd']))

    def test_blank_rows_keep_real_line_breaks(self):
        for rows, text in ((['', 'ab'], '\nab'), (['ab', ''], 'ab\n'), (['ab', '', 'cd'], 'ab\n\ncd')):
            with self.subTest(rows=rows):
                self.write_transcript(user_prompt(text))
                self.assertEqual(self.recover_rows(rows), text)

    def test_all_blank_rows_refuse_recovery(self):
        self.write_transcript(user_prompt('\n'))
        self.assertIsNone(self.recover_rows(['', '']))

    def test_newline_inside_a_screen_row_is_not_a_match(self):
        self.write_transcript(user_prompt('Probe four: write\na 400 word essay about forests.'))
        self.assertIsNone(self.recover('soft_wrap.ansi'))

    def test_spaces_inside_a_screen_row_must_match(self):
        self.write_transcript(user_prompt('ab cd\nef'))
        self.assertIsNone(self.recover_rows(['abc d', 'ef']))

    def test_missing_blank_row_refuses_recovery(self):
        self.write_transcript(user_prompt('ab cd\nef'))
        self.assertIsNone(self.recover_rows(['ab cd', '', 'ef']))

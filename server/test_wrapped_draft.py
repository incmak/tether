import unittest_isolated  # noqa: F401
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import terminal_input as terminal
import injected_prompts


FIXTURES = Path(__file__).parent / 'fixtures' / 'claude_2.1.336_wrapped_draft'
THREAD = 'e864ad36-3495-42f0-8d75-2bee0342d7b5'
UP_THREAD = '8d9ca11f-0257-40f2-befd-191452cecee2'
SOFT = 'Probe four: write a 400 word essay about forests.'
HARD = 'Probe four: write a 400 word essay about\nforests.'


def user_prompt(content, **fields):
    return dict(type='user', message={'content': content}, **fields)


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
            kwargs = {'prompt_after': 0}
        return terminal.claude_draft_text(self.entry, rows, **kwargs)

    def test_soft_wrap_uses_one_line_from_prompt_after_escape(self):
        self.write_transcript(user_prompt(HARD, sessionId=THREAD))
        offset = self.transcript.stat().st_size
        with self.transcript.open('a') as transcript:
            transcript.write(json.dumps(user_prompt(SOFT, sessionId=THREAD)) + '\n')
        self.assertEqual(self.recover('soft_wrap.ansi', prompt_after=offset), SOFT)

    def test_same_screen_keeps_real_newline_from_prompt_after_escape(self):
        content = [{'type': 'text', 'text': HARD}]
        self.write_transcript(user_prompt(SOFT, sessionId=THREAD))
        offset = self.transcript.stat().st_size
        with self.transcript.open('a') as transcript:
            transcript.write(json.dumps(user_prompt(content), separators=(',', ':')) + '\n')
        self.assertEqual(self.rows('soft_wrap.ansi'), self.rows('hard_newline.ansi'))
        self.assertEqual(self.recover('hard_newline.ansi', prompt_after=offset), HARD)

    def test_wrapped_long_token_keeps_original_spacing(self):
        text = 'Fetch https://example.com/a/very/long/path/that/has/no/spaces/at/all/anywhere/in/it ok'
        self.write_transcript(user_prompt(text))
        self.assertEqual(self.recover('long_token.ansi'), text)

    def test_claude_reverse_video_cursor_does_not_become_draft_text(self):
        capture = FIXTURES.parent / 'claude_2.1.337_input_draft' / 'task-stop.ansi'
        screen = capture.read_text()
        wire = ('[Tether] The user stopped background task "Probe background shell" (b00000001). '
                'Do not restart it or arm a new waiter for it unless the user asks.\n\n[Tether id 0000000000000000]')
        for suffix in ('', ' '):
            with self.subTest(suffix=suffix), patch.object(terminal, 'capture',
                    return_value=screen.replace('\x1b[7m ', suffix + '\x1b[7m ')):
                draft = terminal.prompt_draft(self.entry)
                self.assertTrue(terminal._pending_draft(draft, wire + suffix))
                # A drawn space must be in the message. A space that is not drawn cannot be checked (B1389).
                self.assertEqual(terminal._pending_draft(draft, wire), not suffix)
                self.assertTrue(terminal._pending_draft(draft, wire + ' '))
                self.assertFalse(terminal._pending_draft(draft, wire + ' x'))

    def test_tracked_claude_queue_confirmation_requires_a_new_matching_enqueue(self):
        stamp = '2099-01-01T12:00:00Z'
        text = 'Task stopped.\n\n[Tether id 0000000000000000]'
        self.write_transcript(queue_operation('enqueue', text, timestamp=stamp, sessionId=THREAD))
        anchor = injected_prompts.anchor(self.entry)
        with self.transcript.open('a') as stream:
            for operation, content in [('enqueue', 'another message'), ('remove', text), ('enqueue', text)]:
                stream.write(json.dumps(queue_operation(operation, content, timestamp=stamp, sessionId=THREAD)) + '\n')
        self.assertEqual(terminal._confirm_transcript(self.entry, text, anchor, allow_queue=True), 'queued')
        with patch.object(terminal.time, 'monotonic', side_effect=[0, 6]):
            with self.assertRaises(terminal.DeliveryUncertain):
                terminal._confirm_transcript(self.entry, text + ' edited', anchor, allow_queue=True)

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

    def test_prompt_that_started_before_offset_cannot_match(self):
        self.write_transcript(user_prompt(SOFT))
        # Starting one byte into the old line still leaves valid JSON after the offset.
        self.transcript.write_bytes(b' ' + self.transcript.read_bytes())
        self.assertIsNone(self.recover('soft_wrap.ansi', prompt_after=1))

    def test_mark_from_a_replaced_or_shortened_transcript_cannot_match(self):
        """B572 review: an offset is valid only for the file it was taken from."""
        import os
        self.write_transcript(user_prompt('earlier prompt', sessionId=THREAD))
        info = self.transcript.stat()
        mark = (info.st_dev, info.st_ino, info.st_size)
        with self.transcript.open('a') as transcript:
            transcript.write(json.dumps(user_prompt(SOFT, sessionId=THREAD)) + '\n')
        self.assertEqual(self.recover('soft_wrap.ansi', prompt_after=mark), SOFT)
        replacement = self.transcript.with_name('replacement.jsonl')
        replacement.write_text(json.dumps(user_prompt('x' * info.st_size, sessionId=THREAD)) + '\n'
                               + json.dumps(user_prompt(HARD, sessionId=THREAD)) + '\n')
        os.replace(replacement, self.transcript)
        self.assertNotEqual(self.transcript.stat().st_ino, info.st_ino)
        self.assertIsNone(self.recover('hard_newline.ansi', prompt_after=mark))
        self.transcript.write_text('')
        self.assertIsNone(self.recover('hard_newline.ansi', prompt_after=(*mark[:2], 10 ** 9)))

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


FULL_ROW = Path(__file__).parent / 'fixtures' / 'claude_2.1.339_full_row_wrap'


class ClaudeFullRowWrapTests(unittest.TestCase):
    """B1204: after a row that fills the width, Claude's next row holds one column less (wrap-ansi trim: false)."""

    def draft(self, name):
        with patch.object(terminal, 'capture', return_value=(FULL_ROW / f'{name}.ansi').read_text()):
            return terminal.prompt_draft({'id': '%test', 'agent': 'claude'})

    def test_captured_drafts_match_their_messages(self):
        names = sorted(path.stem for path in FULL_ROW.glob('*.msg'))
        self.assertEqual(len(names), 11)
        for name in names:
            with self.subTest(name=name):
                draft = self.draft(name)
                self.assertEqual(draft.width, 43)
                self.assertTrue(draft.complete)
                message = (FULL_ROW / f'{name}.msg').read_text()
                self.assertTrue(terminal._pending_draft(draft, message))
                self.assertFalse(terminal._pending_draft(draft, message + ' x'))
                self.assertFalse(terminal._pending_draft(draft, message.replace('a', 'e', 1)))

    def test_canary_row_after_a_full_row_holds_one_column_less(self):
        draft = self.draft('canary-plain')
        self.assertEqual([len(row) for row in draft[-4:]], [35, 43, 35, 35])  # The probe capture rows.

    def test_carry_needs_a_full_row_before_a_space_break(self):
        x43, x42, a41 = 'x' * 43, 'x' * 42, 'a' * 41
        for rows, message, matches in (
                ([x43, a41, 'b'], f'{x43} {a41} b', True),
                ([x42, a41, 'b'], f'{x42} {a41} b', False),  # b fits after a 42-column row.
                ([x43, a41, 'b'], f'{x43}\n{a41} b', False),  # A newline opens a row with no break space.
                ([x43, 'a' * 42, 'b' * 41, 'c'], f'{x43} {"a" * 42} {"b" * 41} c', True),  # The carry chains.
                ([x43, 'a' * 42, 'b' * 41, 'c'], f'{x43} {"a" * 42}\n{"b" * 41} c', False),
                ([x43, 'a' * 42, 'a' * 18], f'{x43} {"a" * 60}', True),  # Hard wrap inside the carried row.
                ([x43, 'a' * 43, 'a' * 17], f'{x43} {"a" * 60}', False)):
            with self.subTest(rows=[len(row) for row in rows], message=message[-12:]):
                draft = terminal._DraftRows(rows, complete=True, height=len(rows), width=43, claude_wrap=True)
                self.assertEqual(terminal._pending_draft(draft, message), matches)

    def test_other_agents_keep_the_plain_rule(self):
        rows = ['x' * 43, 'a' * 41, 'b']
        draft = terminal._DraftRows(rows, complete=True, height=3, width=43)
        self.assertFalse(terminal._pending_draft(draft, ' '.join(rows)))

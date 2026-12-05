"""Stop restores Claude's interrupted draft without touching pre-existing text."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, call, patch

import terminal_input as terminal


BOX = '──────────\n❯\n──────────'
REAL_DROP = terminal.drop_double_escape
SCREENS = Path(__file__).with_name('fixtures') / 'claude_2.1.337_screen_keys'


class StopTurnTests(unittest.TestCase):
    def setUp(self):
        self.entry = {'id': '%stop', 'agent': 'claude'}
        self.run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=''))
        self.sleep = Mock()
        self.verify = self.enterContext(patch.object(terminal, 'verify'))
        self.drop = self.enterContext(patch.object(terminal, 'drop_double_escape', return_value=False))
        self.real_clear = terminal.clear_draft
        self.clear = self.enterContext(patch.object(terminal, 'clear_draft'))
        self.capture = self.enterContext(patch.object(terminal, 'capture', return_value=''))

    def stop(self):
        return terminal.stop_turn(self.entry, run=self.run, sleep=self.sleep)

    def assert_escape(self):
        self.verify.assert_called_once_with(self.entry, self.run)
        self.run.assert_called_once_with(
            [terminal.paths.TMUX, 'send-keys', '-t', '%stop', 'Escape'],
            check=True, capture_output=True, timeout=5)

    def prepare_transcript(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.entry['thread'] = 'e864ad36-3495-42f0-8d75-2bee0342d7b5'
        transcript = folder / 'transcript.jsonl'
        transcript.touch()
        self.entry['transcript'] = transcript
        return transcript

    def append_prompt(self, text):
        with self.entry['transcript'].open('a') as transcript:
            transcript.write(json.dumps({
                'type': 'user', 'sessionId': self.entry['thread'], 'message': {'content': text},
            }) + '\n')

    def test_restores_after_redraw_then_clears(self):
        text = 'whole message\n\nsecond line'
        transcript = self.prepare_transcript()
        self.run.side_effect = lambda *args, **kwargs: self.append_prompt(text)
        rows = ['whole message', '', 'second line']
        actions = Mock()
        actions.size.side_effect = terminal._claude_transcript_mark
        actions.attach_mock(self.run, 'run')
        with patch.object(terminal, '_claude_transcript_mark', actions.size), \
                patch.object(terminal, 'prompt_draft', side_effect=[[''], ['partial'], rows]):
            self.assertEqual(self.stop(), {'restored': text})
        self.assert_escape()
        self.assertEqual(actions.mock_calls, [call.size(self.entry),
            call.run([terminal.paths.TMUX, 'send-keys', '-t', '%stop', 'Escape'],
                     check=True, capture_output=True, timeout=5)])
        self.clear.assert_called_once_with(self.entry, self.run, expect=rows)
        self.assertEqual(self.sleep.call_count, 2)

    def test_stop_restores_current_prompt_on_third_read(self):
        text = 'whole message\nsecond line'
        self.prepare_transcript()
        self.append_prompt('whole message second line')

        def write_on_retry(_):
            if self.sleep.call_count == 4:
                self.append_prompt(text)

        self.sleep.side_effect = write_on_retry
        rows = ['whole message', 'second line']
        with patch.object(terminal, 'prompt_draft', side_effect=[[], rows, rows]):
            self.assertEqual(self.stop(), {'restored': text})
        self.assert_escape()
        self.clear.assert_called_once_with(self.entry, self.run, expect=rows)
        self.assertEqual(self.sleep.call_args_list, [call(.2)] * 4)

    def test_stop_keeps_a_draft_with_only_a_prompt_before_escape(self):
        self.prepare_transcript()
        self.append_prompt('whole message\n\nsecond line')
        rows = ['whole message', '', 'second line']
        with patch.object(terminal, 'prompt_draft', side_effect=[[], rows, rows]):
            self.assertEqual(self.stop(), {'restored': '', 'kept': terminal.KEPT_STOP})
        self.assert_escape()
        self.clear.assert_not_called()
        self.assertEqual(self.sleep.call_args_list, [call(.2)] * 7)

    def test_stop_keeps_multiline_draft_without_transcript_offset(self):
        self.prepare_transcript()
        self.run.side_effect = lambda *args, **kwargs: self.append_prompt('whole message\nsecond line')
        rows = ['whole message', 'second line']
        with patch.object(terminal, '_claude_transcript_mark', return_value=None), \
                patch.object(terminal, 'prompt_draft', side_effect=[[], rows, rows]):
            self.assertEqual(self.stop(), {'restored': '', 'kept': terminal.KEPT_STOP})
        self.assert_escape()
        self.clear.assert_not_called()
        self.assertEqual(self.sleep.call_args_list, [call(.2)] * 2)

    def test_a_draft_row_that_looks_like_a_rule_keeps_the_draft(self):
        """B572 review: a typed row that starts with ─ must not end the draft early and pass as one row."""
        for row in ('─ keep this line', '  ─ keep this line'):
            with self.subTest(row=row):
                self.run.reset_mock()
                self.clear.reset_mock()
                screen = f'──────────\n❯ first row\n{row}\n──────────'
                # Claude redraws: after the unverified draft, frames with no input box at all.
                screens = iter([BOX, screen, screen])
                self.capture.side_effect = lambda *args, **kwargs: next(screens, 'redrawing')
                self.verify.reset_mock()
                with patch.object(terminal, 'small_pane_reason', return_value=None):
                    self.assertEqual(self.stop(), {'restored': '', 'kept': terminal.KEPT_STOP})
                self.assert_escape()
                self.clear.assert_not_called()

    def test_a_verified_box_keeps_every_row(self):
        screen = '──────────\n❯ first row\n  second row\n──────────'
        self.capture.return_value = screen
        self.assertEqual(terminal.prompt_draft(self.entry, self.run, verified_box=True), ['first row', 'second row'])
        self.capture.return_value = '──────────\n❯ first row\n─ keep this line\n──────────'
        with self.assertRaises(terminal.UnverifiedBox):
            terminal.prompt_draft(self.entry, self.run, verified_box=True)

    def test_stop_keeps_draft_if_rows_change_or_cannot_be_read_before_clear(self):
        self.clear.side_effect = self.real_clear
        rows = ['whole message', 'second line']
        for latest in (['whole message', 'edited line'], RuntimeError('No input box')):
            with self.subTest(latest=latest), \
                    patch.object(terminal, 'prompt_draft', side_effect=[[], rows, rows, latest]):
                self.run.reset_mock()
                self.clear.reset_mock()
                self.prepare_transcript()
                self.run.side_effect = lambda *args, **kwargs: self.append_prompt('whole message\nsecond line')
                self.assertEqual(self.stop(), {'restored': '', 'kept': terminal.KEPT_STOP})
                self.clear.assert_called_once_with(self.entry, self.run, expect=rows)
                self.run.assert_called_once_with(
                    [terminal.paths.TMUX, 'send-keys', '-t', '%stop', 'Escape'],
                    check=True, capture_output=True, timeout=5)

    def test_unproven_restored_draft_stays_in_claude(self):
        self.prepare_transcript()
        self.run.side_effect = lambda *args, **kwargs: self.append_prompt('a different message')
        self.entry['agent_version'] = '2.1.336'
        drafts = [[''], ['wrapped', 'or multiline'], ['wrapped', 'or multiline']]
        with patch.object(terminal, 'prompt_draft', side_effect=drafts):
            self.assertEqual(self.stop(), {
                'restored': '',
                'kept': 'Draft kept in Claude. Stopped; Tether could not tell where the draft’s lines break, '
                        'so it stays in Claude’s input box. '
                        'Open the tab in Terminals to edit or send it. Tether checks this against '
                        'Claude’s transcript; Claude 2.1.336 may have changed it.',
            })
        self.assert_escape()
        self.clear.assert_not_called()
        self.assertEqual(self.sleep.call_args_list, [call(.2)] * 7)

    def test_stop_keeps_queued_text_without_a_matching_prompt(self):
        self.entry['thread'] = 'e864ad36-3495-42f0-8d75-2bee0342d7b5'
        self.entry['transcript'] = (Path(__file__).parent / 'fixtures' / 'claude_2.1.336_wrapped_draft'
                                    / 'transcript_queue.jsonl')
        rows = ['Queued A: a note that is long enough to wrap on', 'this screen.', 'Queued B: short.']
        with patch.object(terminal, 'prompt_draft', side_effect=[[], rows, rows]):
            result = self.stop()
        self.assertEqual(result['restored'], '')
        self.assertTrue(result['kept'].startswith('Draft kept in Claude.'))
        self.assert_escape()
        self.clear.assert_not_called()

    def test_empty_idle_box_stops_after_one_second(self):
        self.capture.return_value = '● The footer says esc to interrupt.\n' + BOX
        with patch.object(terminal, 'prompt_draft', return_value=['']):
            self.assertEqual(self.stop(), {'restored': ''})
        self.assert_escape()
        self.clear.assert_not_called()
        self.assertEqual(self.sleep.call_count, 5)

    def test_working_box_polls_for_two_seconds(self):
        self.capture.return_value = "✻ Beboppin'…\n" + BOX
        with patch.object(terminal, 'prompt_draft', return_value=[]):
            self.assertEqual(self.stop(), {'restored': ''})
        self.assertEqual(self.sleep.call_count, 10)
        self.clear.assert_not_called()

    def test_unknown_screen_keeps_waiting_for_restored_draft(self):
        with patch.object(terminal, 'prompt_draft', side_effect=[[]] * 6 + [['restored']] * 2):
            self.assertEqual(self.stop(), {'restored': 'restored'})
        self.capture.assert_called_once_with(self.entry, self.run)
        self.clear.assert_called_once_with(self.entry, self.run, expect=['restored'])

    def test_existing_terminal_draft_is_preserved(self):
        with patch.object(terminal, 'prompt_draft', return_value=['typed text']) as draft:
            self.assertEqual(self.stop(), {'restored': ''})
        self.assert_escape()
        draft.assert_called_once_with(self.entry, self.run)
        self.sleep.assert_not_called()
        self.clear.assert_not_called()

    def test_missing_or_small_input_still_gets_escape(self):
        for error in (RuntimeError('No input box'), terminal.PaneTooSmall('Too small')):
            with self.subTest(error=error), patch.object(terminal, 'prompt_draft', side_effect=error):
                self.run.reset_mock()
                self.verify.reset_mock()
                self.assertEqual(self.stop(), {'restored': ''})
                self.assert_escape()
        self.clear.assert_not_called()
        self.sleep.assert_not_called()

    def test_double_escape_is_dropped(self):
        self.drop.return_value = True
        with patch.object(terminal, 'prompt_draft', return_value=[]):
            self.assertEqual(self.stop(), {'restored': ''})
        self.run.assert_not_called()
        self.clear.assert_not_called()

    def test_only_a_sent_stop_counts_toward_double_escape(self):
        with patch.object(terminal, '_escape_seen', {}), patch.object(terminal.time, 'monotonic', return_value=10), \
                patch.object(terminal, 'drop_double_escape', REAL_DROP), patch.object(terminal, 'prompt_draft', return_value=[]):
            for name in ('idle', 'approval-bash-120', 'permissions-open-120'):
                self.capture.return_value = (SCREENS / (name + '.ansi')).read_text()
                with self.subTest(name=name), self.assertRaises(terminal.ScreenPromptChanged):
                    terminal.stop_turn(self.entry, run=self.run, sleep=self.sleep, require_working=True)
                self.run.assert_not_called()
                self.assertEqual(terminal._escape_seen, {})
            self.capture.return_value = (SCREENS / 'working.ansi').read_text()
            for _ in range(2):
                terminal.stop_turn(self.entry, run=self.run, sleep=self.sleep, require_working=True)
            self.run.assert_called_once()

    def test_other_agents_are_rejected(self):
        for agent in ('codex', 'antigravity'):
            self.entry['agent'] = agent
            with self.assertRaises(ValueError):
                self.stop()
        self.verify.assert_not_called()
        self.run.assert_not_called()

    def test_dim_placeholders_are_empty_but_restored_text_is_not(self):
        # Use the real styled parser; Claude restores ordinary, non-dim input.
        for placeholder in ('Try "edit a file"', 'A suggested next prompt'):
            self.capture.side_effect = [
                '──────────\n❯ \x1b[2m' + placeholder + '\x1b[22m\n──────────',
                '──────────\n❯ write about rivers\n──────────',
                '──────────\n❯ write about rivers\n──────────',
            ]
            self.assertEqual(self.stop(), {'restored': 'write about rivers'})
            self.clear.assert_called_with(self.entry, self.run, expect=['write about rivers'])


if __name__ == '__main__':
    unittest.main()

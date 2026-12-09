"""B1286: Claude Code 2.1.340 shell mode. A draft that starts with "!" turns the "❯" input marker into "!"."""
import unittest_isolated  # noqa: F401

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import bang_run
import footer
import injected_prompts
import reply_preview
import terminal_input as terminal
from own_time import own_time

FIXTURES = Path(__file__).parent / 'fixtures' / 'claude_2.1.340_shell_mode'
LONG = '! echo ' + ' '.join(f'word{n:02}' for n in range(1, 41)) + ' done'
FILL = '!' + 'x' * 110 + ' abcde'  # 116 text cells: one full row after the "!" marker


def screen(name):
    return (FIXTURES / f'{name}.ansi').read_text()


def plain(name):
    return terminal.ANSI_SGR.sub('', screen(name))


class ClaudeShellDraftTests(unittest.TestCase):
    entry = {'id': '%1800', 'agent': 'claude'}

    def draft(self, name):
        with patch.object(terminal, 'capture', return_value=screen(name)):
            return terminal.prompt_draft(self.entry)

    def test_shell_box_reads_the_draft_as_typed(self):
        for name, rows in (('shell_draft_120col', ['!echo hi']), ('shell_leading_space_120col', ['!  echo hi']),
                           ('shell_empty_120col', ['!']), ('idle_120col', [])):
            with self.subTest(name=name):
                draft = self.draft(name)
                self.assertEqual([row for row in draft if row], rows)
                self.assertTrue(getattr(draft, 'complete', True))

    def test_wrapped_shell_draft_matches_only_the_typed_message(self):
        draft = self.draft('shell_long_120col')
        self.assertEqual(len(draft), 3)
        self.assertTrue(terminal._pending_draft(draft, LONG))
        self.assertFalse(terminal._pending_draft(draft, LONG[1:]))  # the "!" is part of the message
        self.assertFalse(terminal._pending_draft(draft, LONG + ' more'))

    def test_shell_marker_takes_no_text_cell(self):
        # Live 2.1.340 at 120 columns: 116 text cells fit after "!", and one more character wraps.
        self.assertTrue(terminal._pending_draft(self.draft('shell_fill_120col'), FILL))
        wrapped = self.draft('shell_fill_wrap_120col')
        self.assertEqual(len(wrapped), 2)
        self.assertTrue(terminal._pending_draft(wrapped, FILL + 'f'))
        # "abcde" fits on the first row, so a screen that shows it on the next row is not this message.
        early = terminal._DraftRows([wrapped[0], 'abcde'], complete=True, height=2, width=wrapped.width,
                                    claude_wrap=True, claude_shell=True)
        self.assertFalse(terminal._pending_draft(early, FILL))

    def test_empty_shell_box_is_an_unsent_draft(self):
        # A plain message pasted into the shell box would run in the shell.
        with patch.object(terminal, 'capture', return_value=screen('shell_empty_120col')), \
                self.assertRaises(terminal.DraftError):
            terminal.empty_prompt(self.entry, read_only=True)

    def test_input_draft_card_reads_a_shell_command(self):
        with patch.object(terminal, 'capture', return_value=screen('shell_draft_120col')), \
                patch.object(terminal, 'verify'):
            card = terminal.input_draft(self.entry, strict=True)
        self.assertEqual(card['rows'], ['!echo hi'])
        self.assertTrue(card['complete'])
        self.assertTrue(card['command'])

    def test_shell_row_needs_the_whole_box(self):
        lines = plain('shell_draft_120col').splitlines()
        row = terminal.claude_prompt_row(lines)
        self.assertTrue(terminal.claude_shell_row(lines, row))
        hint = next(i for i, line in enumerate(lines) if line.strip() == terminal.CLAUDE_SHELL_HINT)
        for broken in (lines[:hint] + lines[hint + 1:],  # no shell-mode hint
                       lines[:row + 1] + lines[row + 2:]):  # no closing rule
            with self.subTest(broken=len(broken)):
                self.assertFalse(terminal.claude_shell_row(broken, row))
                # Without the shell box, the reader falls back to the old "❯" row and refuses the read.
                with patch.object(terminal, 'capture', return_value='\n'.join(broken)):
                    draft = terminal.prompt_draft(self.entry)
                self.assertFalse(draft.complete)
                self.assertFalse(terminal._pending_draft(draft, '!echo hi'))

    def test_sent_shell_command_in_history_is_not_the_box(self):
        lines = plain('shell_long_sent_120col').splitlines()
        row = terminal.claude_prompt_row(lines)
        self.assertTrue(lines[row].startswith('❯'))
        self.assertFalse(any(self.draft('shell_long_sent_120col')))


class ClaudeShellScreenTests(unittest.TestCase):
    def test_footer_and_attention_see_the_shell_box(self):
        for name in ('shell_draft_120col', 'shell_empty_120col', 'shell_long_120col', 'shell_working_120col'):
            with self.subTest(name=name):
                text = plain(name)
                lines = text.splitlines()
                self.assertIsNotNone(footer.input_anchor(lines))
                parsed = footer.parse(screen(name))
                self.assertTrue(parsed['observed'])
                self.assertNotIn(terminal.CLAUDE_SHELL_HINT, json.dumps(parsed))
                entry = {'id': '%1800', 'agent': 'claude'}
                self.assertIsNone(terminal.attention(entry, text, False, now=0, styled_screen=screen(name),
                                                     read_only=True))

    def test_reply_preview_and_bang_run_stop_at_the_shell_box(self):
        working = plain('shell_working_120col')
        self.assertTrue(working.splitlines()[terminal.claude_prompt_row(working.splitlines())].startswith('!'))
        self.assertNotIn('echo hi', json.dumps(reply_preview.extract(working, 120, [])))
        # A running "!" command with the next shell draft typed below it.
        running = plain('shell_running_120col').splitlines()
        box = plain('shell_draft_120col').splitlines()
        top = max(i for i, line in enumerate(running) if line.startswith('❯')) - 1
        shell = max(i for i, line in enumerate(box) if line.startswith('!')) - 1
        before = bang_run.extract('\n'.join(running))
        self.assertIsNotNone(before)
        self.assertEqual(bang_run.extract('\n'.join(running[:top] + box[shell:])), before)


class ClaudeShellSendTests(unittest.TestCase):
    entry = {'id': '%1800', 'agent': 'claude'}

    def setUp(self):
        self.enterContext(patch.object(terminal, 'verify'))
        self.enterContext(patch.object(terminal, 'small_pane_reason', return_value=None))
        self.now = 0.0

        def sleep(seconds):
            self.now += seconds

        self.enterContext(own_time(terminal, sleep=sleep, monotonic=lambda: self.now))

    def serve(self, *frames):
        """Serve the first frame until the first key, then each next frame after each key."""
        frames = list(frames)
        self.keys = []

        def capture(entry, run, *, styled=False, join_wrapped=False):
            text = screen(frames[0])
            return text if styled else terminal.ANSI_SGR.sub('', text)

        def run(command, **options):
            if command[1] == 'send-keys':
                self.keys.append(command[-1])
                if len(frames) > 1:
                    frames.pop(0)
            elif command[1] == 'paste-buffer' and len(frames) > 1:
                frames.pop(0)

        self.enterContext(patch.object(terminal, 'capture', side_effect=capture))
        return run

    def test_short_and_long_shell_commands_send(self):
        for message, draft, sent in (('!echo hi', 'shell_draft_120col', 'idle_120col'),
                                     (LONG, 'shell_long_120col', 'shell_long_sent_120col')):
            with self.subTest(message=message[:12]):
                run = self.serve('idle_120col', draft, sent)
                terminal.submit(self.entry, message, run)
                self.assertEqual(self.keys, ['Enter'])

    def test_message_without_its_bang_gets_no_enter(self):
        run = self.serve('idle_120col', 'shell_long_120col')
        with self.assertRaises(terminal.DraftUnverified):
            terminal.submit(self.entry, LONG[1:], run)
        self.assertNotIn('Enter', self.keys)

    def test_clear_leaves_shell_mode(self):
        # C-u leaves the "!" marker; Backspace on the empty shell box leaves shell mode.
        run = self.serve('shell_draft_120col', 'shell_draft_120col', 'shell_empty_120col', 'idle_120col')
        terminal.clear_draft(self.entry, run, expect=['!echo hi'])
        self.assertEqual(self.keys, ['C-e', 'C-u', 'BSpace'])


class ClaudeShellTranscriptTests(unittest.TestCase):
    def test_transcript_confirms_the_bash_input_record(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'session.jsonl'
            path.write_text('')
            entry = {'id': '%1800', 'agent': 'claude', 'transcript': str(path)}
            anchor = injected_prompts.anchor(entry)
            record = {'type': 'user', 'timestamp': '2099-01-01T00:00:00.000Z',
                      'message': {'role': 'user', 'content': '<bash-input> echo hi</bash-input>'}}
            path.write_text(json.dumps(record) + '\n')
            self.assertEqual(terminal._confirm_transcript(entry, '! echo hi', anchor), 'submitted')
            with self.assertRaises(terminal.DeliveryUncertain):
                terminal._confirm_transcript(entry, '! echo bye', anchor)


if __name__ == '__main__':
    unittest.main()

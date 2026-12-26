"""B1286: Claude Code 2.1.340 shell mode. A draft that starts with "!" turns the "❯" input marker into "!"."""
import unittest_isolated  # noqa: F401

import json
from contextlib import nullcontext
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import agents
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

    def test_busy_shell_box_reads_the_draft(self):
        # Live 2.1.340: while a "!" command runs, the "!" marker turns grey (246); the rules and the hint stay 211.
        draft = self.draft('shell_draft_busy_120col')
        self.assertEqual([row for row in draft if row], ['!echo during'])
        self.assertTrue(draft.complete)
        self.assertTrue(terminal._pending_draft(draft, '!echo during'))

    def test_claude_2_1_358_busy_shell_marker_is_a_lighter_grey(self):
        # Live 2.1.358 (B1627): during a turn the "!" marker is 248, not 246. Every "!" send was refused there.
        text = (FIXTURES.parent / 'claude_2.1.358_shell_mode' / 'shell_draft_busy_120col.ansi').read_text()
        with patch.object(terminal, 'capture', return_value=text):
            draft = terminal.prompt_draft(self.entry)
        self.assertEqual([row for row in draft if row], ['!echo hi'])
        self.assertTrue(draft.complete)
        self.assertTrue(terminal._pending_draft(draft, '!echo hi'))
        long = '!echo this shell command is long enough to wrap onto a second row'
        narrow = (FIXTURES.parent / 'claude_2.1.358_shell_mode' / 'shell_long_busy_59col.ansi').read_text()
        with patch.object(terminal, 'capture', return_value=narrow):
            draft = terminal.prompt_draft(self.entry)
        self.assertTrue(draft.complete)
        self.assertTrue(terminal._pending_draft(draft, long))
        self.assertFalse(terminal._pending_draft(draft, long[1:]))
        # A colour that no capture shows stays refused.
        other = text.replace('\x1b[38;5;248m!', '\x1b[38;5;250m!')
        self.assertNotEqual(other, text)
        lines = terminal.ANSI_SGR.sub('', other).split('\n')
        row = next(i for i, line in enumerate(lines) if line.startswith('!'))
        self.assertFalse(terminal.claude_shell_row(lines, row, other))

    def test_claude_2_1_337_shell_box_has_grey_rules(self):
        # Live 2.1.337 (most running tabs on 2026-12-10): the rules keep the normal box's grey 244; the "!" and the
        # hint are 211 as in 2.1.340. Requiring 211 rules refused a real send there.
        text = (FIXTURES.parent / 'claude_2.1.337_shell_mode' / 'shell_draft_120col.ansi').read_text()
        with patch.object(terminal, 'capture', return_value=text):
            draft = terminal.prompt_draft(self.entry)
        self.assertEqual([row for row in draft if row], ['!echo hi'])
        self.assertTrue(draft.complete)
        self.assertTrue(terminal._pending_draft(draft, '!echo hi'))
        # The two rules must still share one colour.
        rows = text.split('\n')
        mixed = '\n'.join(rows[:3] + [rows[3].replace('38;5;244', '38;5;211')] + rows[4:])
        self.assertNotEqual(mixed, text)
        lines = terminal.ANSI_SGR.sub('', mixed).split('\n')
        self.assertFalse(terminal.claude_shell_row(lines, 2, mixed))

    def test_wrapped_shell_draft_matches_only_the_typed_message(self):
        draft = self.draft('shell_long_120col')
        self.assertEqual(len(draft), 3)
        self.assertTrue(terminal._pending_draft(draft, LONG))
        self.assertFalse(terminal._pending_draft(draft, LONG[1:]))  # the "!" is part of the message
        self.assertFalse(terminal._pending_draft(draft, LONG + ' more'))

    def test_narrow_pane_shell_draft_wraps_like_typed(self):
        # Live 2.1.340 at 59 columns: three rows, each continuation indented two spaces.
        message = '! echo n59-draft ' + ' '.join(str(n) for n in range(1, 41)) + ' end'
        draft = self.draft('shell_long_59col')
        self.assertEqual(len(draft), 3)
        self.assertTrue(draft.complete)
        self.assertTrue(terminal._pending_draft(draft, message))
        self.assertFalse(terminal._pending_draft(draft, message.replace('1 2', '1  2')))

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

    def test_a_known_notice_under_the_hint_keeps_the_box(self):
        """B1701: "◐ medium · /effort" and the usage limit can take their own row under the shell-mode hint."""
        folder = Path(__file__).parent / 'fixtures' / 'claude_2.1.358_mode_notices'
        for name in ('shell_effort_48', 'shell_effort_same_row_48'):
            with self.subTest(name=name):
                text = (folder / f'{name}.ansi').read_text()
                with patch.object(terminal, 'capture', return_value=text):
                    draft = terminal.prompt_draft(self.entry)
                self.assertTrue(draft.complete)
                self.assertTrue(terminal._pending_draft(draft, '!echo hi'))
                parsed = footer.parse(text)
                self.assertNotIn('shell mode', ' '.join([parsed['status'], *parsed['notices']]))

    def test_shell_row_refuses_a_partial_layout(self):
        styled = screen('shell_draft_120col').split('\n')
        lines = terminal.ANSI_SGR.sub('', '\n'.join(styled)).split('\n')
        row = terminal.claude_prompt_row(lines)
        hint = max(i for i, line in enumerate(lines) if line.strip() == terminal.CLAUDE_SHELL_HINT)
        self.assertTrue(terminal.claude_shell_row(lines, row, '\n'.join(styled)))
        cases = {
            'extra rule above the hint': styled[:hint] + [styled[row + 1]] + styled[hint:],
            'a row after the hint': styled[:hint + 1] + ['  more text'] + styled[hint + 1:],
            'hint and marker not in the shell colour': [line.replace('38;5;211', '38;5;244') for line in styled],
            'marker in another colour': styled[:row] + ['\x1b[38;5;196m' + styled[row]] + styled[row + 1:],
            'blank row between the top rule and the marker': styled[:row] + [''] + styled[row:],
            'unindented panel row before the hint': styled[:hint] + ['Unrelated panel'] + styled[hint:],
        }
        for name, broken in cases.items():
            with self.subTest(name):
                text = '\n'.join(broken)
                broken_lines = terminal.ANSI_SGR.sub('', text).split('\n')
                at = max(i for i, line in enumerate(broken_lines) if terminal.CLAUDE_SHELL_ROW.match(line))
                self.assertFalse(terminal.claude_shell_row(broken_lines, at, text))
                with patch.object(terminal, 'capture', return_value=text):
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

    def test_stop_sees_a_working_turn_behind_the_shell_box(self):
        # Live 2.1.340: Stop needs the spinner above the box; a shell draft must not hide it.
        self.assertTrue(terminal.claude_screen_working(plain('shell_streaming_120col'), screen('shell_streaming_120col')))

    def test_stop_presses_no_key_when_the_shell_box_colours_differ(self):
        # The plain frame has the spinner and the layout; the styled frame is not the shell box (rules in 244).
        frame = screen('shell_streaming_120col').replace('38;5;211', '38;5;244')
        self.assertIsNone(terminal.claude_screen_working(terminal.ANSI_SGR.sub('', frame), frame))
        run = Mock()
        with patch.object(terminal, 'capture', return_value=frame), patch.object(terminal, 'verify'), \
                patch.object(terminal.ask_bridge, 'screen_reply', return_value=nullcontext()), \
                patch.object(terminal, 'drop_double_escape', return_value=False), \
                patch.object(terminal, 'escape_sent'), \
                self.assertRaises(terminal.ScreenPromptChanged):
            terminal.stop_turn({'id': '%0', 'agent': 'claude'}, run=run, require_working=True)
        self.assertFalse([call for call in run.call_args_list if 'send-keys' in call.args[0]])

    def test_stop_at_59_columns_presses_one_escape_on_the_tab(self):
        # Live 2.1.337 and 2.1.340 at 59 columns, a foreground tool running and a shell draft in the box:
        # Stop sent one Escape to the tab, the turn stopped and the draft stayed (2026-12-10).
        entry = {'id': '%1800', 'agent': 'claude'}
        for version, draft in (('2.1.337', '!echo stopdraft59'), ('2.1.340', '!echo stopdraft340')):
            with self.subTest(version=version):
                frame = (FIXTURES.parent / f'claude_{version}_shell_mode' / 'working_shell_draft_59col.ansi').read_text()
                self.assertTrue(terminal.claude_screen_working(terminal.ANSI_SGR.sub('', frame), frame))
                run = Mock()
                with patch.object(terminal, 'capture', return_value=frame), patch.object(terminal, 'verify'), \
                        patch.object(terminal.ask_bridge, 'screen_reply', return_value=nullcontext()), \
                        patch.object(terminal, 'drop_double_escape', return_value=False), \
                        patch.object(terminal, '_claude_transcript_mark', return_value=None), \
                        patch.object(terminal, 'escape_sent'):
                    self.assertEqual(terminal.prompt_draft(entry), [draft])
                    self.assertEqual(terminal.stop_turn(entry, run=run, require_working=True), {'restored': ''})
                keys = [call.args[0] for call in run.call_args_list if 'send-keys' in call.args[0]]
                self.assertEqual(keys, [[terminal.paths.TMUX, 'send-keys', '-t', '%1800', 'Escape']])

    def test_stop_waits_for_a_late_restore_while_claude_still_works(self):
        # B1739: under load Claude handled Escape after more than 2 s and then restored the prompt.
        self.stop_restores_after(16, working=True)

    def test_stop_waits_for_a_restore_drawn_after_the_spinner_is_gone(self):
        # B1739, live 2.1.358 at load 65: idle at 1.9 s, the prompt back in the box at 2.7 s.
        self.stop_restores_after(7, working=False)

    def stop_restores_after(self, reads, *, working):
        entry = {'id': '%1800', 'agent': 'claude'}
        drafts = [['']] * (reads + 1) + [['sleep 41']] * 2
        with patch.object(terminal, 'prompt_draft', side_effect=drafts), patch.object(terminal, 'verify'), \
                patch.object(terminal.ask_bridge, 'screen_reply', return_value=nullcontext()), \
                patch.object(terminal, 'drop_double_escape', return_value=False), \
                patch.object(terminal, '_claude_transcript_mark', return_value=None), \
                patch.object(terminal, 'escape_sent'), patch.object(terminal, 'capture', return_value=''), \
                patch.object(terminal, 'claude_screen_working', return_value=working), \
                patch.object(terminal, 'claude_draft_text', return_value='sleep 41'), \
                patch.object(terminal, 'clear_draft') as clear:
            self.assertEqual(terminal.stop_turn(entry, run=Mock(), sleep=Mock()), {'restored': 'sleep 41'})
        clear.assert_called_once()

    def test_tall_shell_draft_needs_no_attention(self):
        lines = plain('shell_long_120col').split('\n')
        row = max(i for i, line in enumerate(lines) if line.startswith('!'))
        tall = lines[:row + 1] + [f'  more{n:02}' for n in range(20)] + lines[row + 1:]
        self.assertTrue(terminal.claude_shell_row(tall, row + 0))
        entry = {'id': '%1800', 'agent': 'claude'}
        self.assertIsNone(terminal.attention(entry, '\n'.join(tall), False, now=0, read_only=True))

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
            return Mock(stdout='', stderr='')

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
    def setUp(self):
        # A refused record waits out the 5 s confirm deadline: give the module a clock the test controls.
        self.now = 0.0

        def sleep(seconds):
            self.now += seconds
        self.enterContext(own_time(terminal, sleep=sleep, monotonic=lambda: self.now))

    def test_transcript_confirms_the_bash_input_record(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'session.jsonl'
            path.write_text('')
            entry = {'id': '%1800', 'agent': 'claude', 'thread': 'shell-thread', 'transcript': str(path)}
            anchor = injected_prompts.anchor(entry)
            record = {'type': 'user', 'sessionId': 'shell-thread', 'timestamp': '2099-01-01T00:00:00.000Z',
                      'message': {'role': 'user', 'content': '<bash-input> echo hi</bash-input>'}}
            path.write_text(json.dumps(record) + '\n')
            self.assertEqual(terminal._confirm_transcript(entry, '! echo hi', anchor), 'submitted')
            with self.assertRaises(terminal.DeliveryUncertain):
                terminal._confirm_transcript(entry, '! echo bye', anchor)
            # Records Claude writes itself, or from another source/conversation, are not the person's command.
            # The same flags refuse a typed prompt (_transcript_prompt): one gate for both.
            for flag in ({'isMeta': True}, {'isSidechain': True}, {'isCompactSummary': True},
                         {'turnOrigin': 'scheduled'}, {'turnOrigin': 'peer'}, {'humanTurn': False},
                         {'isAutoCompactSummary': True}, {'scheduledTaskId': 'j1'},
                         {'isSystemInjected': True}, {'source': 'hook'}, {'source': 'cron'},
                         {'origin': {'kind': 'task-notification'}}, {'origin': {'kind': 'peer'}},
                         {'sessionId': 'other-thread'}, {'sessionId': None}):
                with self.subTest(flag=flag):
                    path.write_text('')
                    anchor = injected_prompts.anchor(entry)
                    path.write_text(json.dumps({**record, **flag}) + '\n')
                    with self.assertRaises(terminal.DeliveryUncertain):
                        terminal._confirm_transcript(entry, '! echo hi', anchor)


    def test_queue_record_without_the_bang_confirms_only_the_shell_command(self):
        # Live 2.1.358 (B1627): "!echo hi" waits in the queue as "echo hi", "!! echo hi" as "! echo hi".
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'session.jsonl'
            entry = {'id': '%1800', 'agent': 'claude', 'thread': 'shell-thread', 'transcript': str(path)}
            for message, content, queued in (('!echo hi', 'echo hi', True), ('! echo hi', 'echo hi', True),
                                             ('!! echo hi', '! echo hi', True), ('!echo hi', 'echo bye', False),
                                             ('echo hi', '!echo hi', False), ('!! echo hi', 'echo hi', False),
                                             ("!printf 'a\tb'", "printf 'a    b'", True), ("!printf 'a\tb'", "printf 'a\tb'", True),
                                             ('!', ' ', False), ('! ', ' ', False)):
                with self.subTest(message=message, content=content):
                    path.write_text('')
                    anchor = injected_prompts.anchor(entry)
                    path.write_text(json.dumps({'type': 'queue-operation', 'operation': 'enqueue', 'content': content,
                                                'sessionId': 'shell-thread',
                                                'timestamp': '2099-01-01T00:00:00.000Z'}) + '\n')
                    if queued:
                        self.assertEqual(terminal._confirm_transcript(entry, message, anchor, allow_queue=True), 'queued')
                    else:
                        with self.assertRaises(terminal.DeliveryUncertain):
                            terminal._confirm_transcript(entry, message, anchor, allow_queue=True)


class ClaudeShellHistoryTests(unittest.TestCase):
    def test_chat_keeps_the_command_as_typed_and_decodes_only_output(self):
        # Live 2.1.340: the input "echo \"a&b\" <<< x" is stored as typed; the output "a&b" as "a&amp;b".
        command = agents.task_notice("<bash-input> echo '&lt;' \"a&b\"</bash-input>", 0, None)
        self.assertEqual(command['text'], "! echo '&lt;' \"a&b\"")
        output = agents.task_notice('<bash-stdout>&lt;\na&amp;b</bash-stdout><bash-stderr></bash-stderr>', 1, None)
        self.assertEqual(output['text'], '<\na&b')


if __name__ == '__main__':
    unittest.main()

"""Stop restores Claude's interrupted draft without touching pre-existing text."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, call, patch

import footer
import terminal_input as terminal


BOX = '──────────\n❯\n──────────'
REAL_DROP = terminal.drop_double_escape
SCREENS = Path(__file__).with_name('fixtures') / 'claude_2.1.337_screen_keys'
REPLY = SCREENS.with_name('claude_2.1.358_reply_text')
FOCUS = SCREENS.with_name('claude_2.1.358_stop_focus')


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

    def test_empty_idle_box_stops_after_eight_idle_reads(self):
        self.capture.return_value = '● The footer says esc to interrupt.\n' + BOX
        with patch.object(terminal, 'prompt_draft', return_value=['']):
            self.assertEqual(self.stop(), {'restored': ''})
        self.assert_escape()
        self.clear.assert_not_called()
        self.assertEqual(self.sleep.call_count, 8)

    def test_working_box_polls_for_five_seconds(self):
        self.capture.return_value = "✻ Beboppin'…\n" + BOX
        with patch.object(terminal, 'prompt_draft', return_value=[]):
            self.assertEqual(self.stop(), {'restored': ''})
        self.assertEqual(self.sleep.call_count, 25)
        self.clear.assert_not_called()

    def test_a_hidden_input_box_restarts_the_idle_count(self):
        self.capture.return_value = BOX
        drafts = [[]] + [['']] * 7 + [RuntimeError('No input box')] + [['']] * 8
        with patch.object(terminal, 'prompt_draft', side_effect=drafts):
            self.assertEqual(self.stop(), {'restored': ''})
        self.assertEqual(self.sleep.call_count, 16)

    def test_unknown_screen_keeps_waiting_for_restored_draft(self):
        with patch.object(terminal, 'prompt_draft', side_effect=[[]] * 6 + [['restored']] * 2):
            self.assertEqual(self.stop(), {'restored': 'restored'})
        self.assertEqual(self.capture.call_count, 5)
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


class ReplyTextStopTests(unittest.TestCase):
    """B1290: Claude shows no spinner while it writes reply text. Real 2.1.358 captures."""
    THREAD = 'e864ad36-3495-42f0-8d75-2bee0342d7b5'

    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.registry = folder / '42.json'
        self.entry = {'id': '%stop', 'agent': 'claude', 'thread': self.THREAD, 'registry': str(self.registry)}
        self.enterContext(patch.object(terminal, 'verify'))
        self.enterContext(patch.object(terminal, '_escape_seen', {}))
        self.capture = self.enterContext(patch.object(terminal, 'capture'))
        self.status()

    def status(self, status='busy', thread=THREAD):
        self.registry.write_text(json.dumps({'pid': 42, 'sessionId': thread, 'status': status}))

    def frame(self, name):
        return (REPLY / (name + '.ansi')).read_text()

    def keys(self, frame):
        """The keys Stop sends on this frame, or None when it refuses."""
        self.capture.return_value = frame
        terminal._escape_seen.clear()
        run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=''))
        try:
            terminal.stop_turn(self.entry, run=run, sleep=Mock(), require_working=True)
        except terminal.ScreenPromptChanged:
            self.assertFalse([item for item in run.call_args_list if 'send-keys' in item.args[0]])
            return None
        return [item.args[0][-1] for item in run.call_args_list if 'send-keys' in item.args[0]]

    def plain(self, frame):
        return terminal.ANSI_SGR.sub('', frame)

    def with_mode_row(self, name, row):
        """The frame with another mode row. A row that ends in '…' must reach the pane edge, as Claude draws it."""
        lines = self.frame(name).split('\n')
        at = max(i for i, line in enumerate(lines) if self.plain(line).startswith(('  ⏵⏵ ', '  ⏸ ')))
        lines[at] = row
        return '\n'.join(lines)

    def test_reply_text_gets_one_escape(self):
        for name in ('text_120', 'text_agents_120', 'text_agents_48', 'text_plan_48', 'text_task_48', 'text_notice_120',
                     'text_notice_48', 'text_effort_48', 'draft_120', 'draft_48', 'draft_notice_120', 'draft_effort_48',
                     'shell_draft_120', 'shell_draft_48', 'shell_draft_notice_120',
                     # B1698: bypass permissions and don't ask mode.
                     'bypass_text_120', 'bypass_text_48', 'bypass_task_60', 'bypass_draft_48',
                     'dontask_text_120', 'dontask_text_48', 'dontask_task_48', 'dontask_draft_120'):
            with self.subTest(name=name):
                self.assertEqual(self.keys(self.frame(name)), ['Escape'])

    def test_reply_text_while_a_shell_and_an_agent_run_gets_one_escape(self):
        """B1707: the mode row reads "2 background tasks" or "3 background tasks"."""
        frame = (REPLY.with_name('claude_2.1.358_background_tasks') / 'reply_120.ansi').read_text()
        self.assertIn('background tasks', self.plain(frame))
        self.assertEqual(self.keys(frame), ['Escape'])

    def test_a_draft_and_a_row_cut_without_ellipsis_get_no_key(self):
        """B1707: the cut can hide "enter to view tasks", as a part cut with "…" can."""
        self.assertEqual(self.keys(self.frame('draft_48')), ['Escape'])
        for part in ('2', '2 background', '2 background task', '2 background tasks ·'):
            row = '  ⏸ manual mode on · ' + part
            with self.subTest(part=part):
                width = footer.terminal_columns(row) + 2
                frame = self.with_mode_row('draft_48', row).replace('─' * 48, '─' * width)
                self.assertTrue(footer.mode_screen(frame).get('mode_cut'))
                self.assertIsNone(self.keys(frame))

    def test_known_text_in_the_mode_row_does_not_block_stop(self):
        for name, row in (
                ('text_120', '  ⏵⏵ auto mode on (shift+tab to cycle) · ⧉ 2 · esc to interrupt'),
                ('text_120', '  ⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt' + ' ' * 38 + 'ctrl+g to edit in Vim'),
                ('text_120', '  ⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt · ⧉ app.py' + ' ' * 10 + '◐ medium · /effort'),
                ('text_120', '  ⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt · ⧉ app.py' + ' ' * 5
                 + 'tmux focus-events off · add…'),
                ('draft_120', '  ⏵⏵ auto mode on (shift+tab to cycle)' + ' ' * 50 + 'ctrl+y to paste deleted text'),
                ('text_task_48', '  ⏸ manual mode on · 2 shells, 1 monitor · es…'),
                ('text_task_48', '  ⏸ manual mode on · 1 shell · esc to interrupt ·…')):
            with self.subTest(row=row):
                frame = self.with_mode_row(name, row)
                if row.endswith('·…'):  # a pane of 52 columns
                    frame = frame.replace('─' * 48, '─' * 52)
                self.assertEqual(self.keys(frame), ['Escape'])

    def test_no_turn_gets_no_key(self):
        # The registry can still read busy just after a turn ends, so the screen alone must refuse these too.
        for name in ('ended_120', 'ended_48', 'ended_task_120', 'ended_draft_120', 'ended_draft_48', 'quote_120',
                     'prompt_120', 'prompt_48', 'interrupted_draft_120', 'interrupted_draft_48', 'interrupted_shell_120',
                     'interrupted_shell_48', 'bypass_fresh_120', 'bypass_ended_60', 'bypass_ended_task_48',
                     'bypass_interrupted_draft_48', 'bypass_quote_60', 'dontask_fresh_48', 'dontask_ended_task_48',
                     'dontask_interrupted_draft_120', 'dontask_quote_120'):
            for status in ('busy', 'idle', 'shell'):
                with self.subTest(name=name, status=status):
                    self.status(status)
                    self.assertIsNone(self.keys(self.frame(name)))
        self.status('idle')
        for name in ('text_120', 'draft_120', 'shell_draft_48', 'bypass_text_120', 'bypass_draft_48', 'dontask_text_48',
                     'dontask_draft_120'):
            with self.subTest(name=name):
                self.assertIsNone(self.keys(self.frame(name)))

    def test_an_unknown_mode_label_gets_no_key(self):
        for name in ('bypass_text_120', 'dontask_text_120'):
            for label in ('⏵⏵ bypass permission on', '⏵⏵ bypass permissions off', '⏵⏵ Bypass permissions on',
                          '⏸ bypass permissions on', "⏵⏵ don't ask", '⏵⏵ don’t ask on', "⏸ don't ask on",
                          '⏵⏵ new mode on'):
                with self.subTest(name=name, label=label):
                    row = f'  {label} (shift+tab to cycle) · esc to interrupt'
                    self.assertIsNone(self.keys(self.with_mode_row(name, row)))

    def test_the_registry_must_prove_this_turn(self):
        for name in ('text_120', 'draft_48', 'shell_draft_120'):
            frame = self.frame(name)
            with self.subTest(name=name, registry='another conversation'):
                self.status(thread='11111111-3495-42f0-8d75-2bee0342d7b5')
                self.assertIsNone(self.keys(frame))
            for text in ('{"status": "bu', '[]', '{}'):
                with self.subTest(name=name, registry=text):
                    self.registry.write_text(text)
                    self.assertIsNone(self.keys(frame))
            with self.subTest(name=name, registry='background agent wait'):
                self.status()
                with patch.object(terminal.claude_hooks, 'claude_busy', return_value=False):
                    self.assertIsNone(self.keys(frame))

    def test_a_draft_needs_reply_text_right_above_the_box(self):
        for name in ('draft_48', 'shell_draft_120'):
            lines = self.frame(name).split('\n')
            top = max(i for i, line in enumerate(lines) if self.plain(line).startswith('─')
                      and self.plain(lines[i + 1])[:1] in ('❯', '!'))
            for rows in (['✻ Waiting for 1 dynamic workflow to finish'], ['✻ Brewed for 8s · done 11:07 PM'],
                         ['∷ Interrupted · What should Claude do instead?'],
                         ['  ⎿  Interrupted · What should Claude do instead?'], ['❯ /model', '  ⎿  Set model to Haiku'],
                         [' ▝▝   ▝▝   /workspace/probe-repo']):
                with self.subTest(name=name, rows=rows):
                    self.assertIsNone(self.keys('\n'.join([*lines[:top], *rows, '', *lines[top:]])))

    def test_the_draft_and_the_dialog_come_from_the_last_frame(self):
        def run(before, frame):
            with patch.object(terminal, 'prompt_draft', return_value=before):
                return self.keys(frame)
        for name in ('ended_120', 'ended_48'):  # the draft went away after the first read
            with self.subTest(name=name):
                self.assertIsNone(run(['a draft'], self.frame(name)))
        self.assertIsNone(run(['a draft'], self.with_mode_row('text_120', '  ⏵⏵ auto mode on (shift+tab to cycle)')))
        self.assertEqual(run([], self.frame('draft_120')), ['Escape'])  # typed after the first read
        lines = self.frame('shell_draft_120').split('\n')
        top = max(i for i, line in enumerate(lines) if self.plain(line)[:2] in ('! ', '!\xa0')) - 1
        dialog = ['─' * 120, '  A question Tether does not know', '', '  ❯ 1. Yes', '    2. No', '']
        self.assertIsNone(run(['!echo hi'], '\n'.join([*lines[:top], *dialog, *lines[top:]])))

    def test_another_control_below_the_box_gets_no_key(self):
        # Escape closes the agent bar, leaves the tasks pill or cancels the wait here; it does not stop the turn.
        for name in ('pill_120', 'pill_48', 'bypass_pill_48', 'dontask_pill_48'):
            with self.subTest(name=name):
                self.assertIsNone(self.keys(self.frame(name)))
        # A draft hides "esc to interrupt", so a cut part can hide "enter to view tasks". Each row reaches the edge.
        for row in ('  ⏸ manual mode on · 1 background agent, 1 sh…', '  ⏵⏵ auto mode on · 2 shells, 1 monitor · ← f…',
                    '  ⏵⏵ auto mode on (shift+tab to cycle) · ← f…', '  ⏸ manual mode on · 2 shells, 1 monitor · en…',
                    '  ⏸ manual mode on · 2 shells, 1 monitor · e…', '  ⏸ manual mode on · 12 shells, 1 monitor · …',
                    '  ⏵⏵ auto mode on · 1 shell · enter to view tasks', '  ⏵⏵ auto mode on · esc to cancel',
                    '  ⏵⏵ auto mode on · a new control'):
            frame = self.with_mode_row('draft_48', row)
            with self.subTest(row=row):
                if row.endswith('…'):
                    self.assertTrue(footer.mode_screen(frame).get('mode_row'), 'the footer check must know this row')
                self.assertIsNone(self.keys(frame))
        folder = REPLY.parent
        paths = [path for path in (*folder.glob('claude_*_agent_bar/*.txt'),
                                   folder / 'claude_2.1.325_usage_limit/auto_continue.txt')
                 if any(hint in path.read_text() for hint in ('enter to view', 'to select', 'Esc to cancel'))
                 and not terminal.claude_screen_working(path.read_text())  # B1290 adds only the screens without a spinner
                 and terminal.claude_footer_focus(path.read_text()) != 'agent view']  # B1704: FooterFocusStopTests
        self.assertGreater(len(paths), 3)
        for path in paths:
            with self.subTest(path=path.name):
                self.assertIsNone(self.keys(path.read_text()))


class FooterFocusStopTests(unittest.TestCase):
    """B1700: with the tasks pill or an agent bar row focused, Escape only leaves it and the turn runs on.
    Real 2.1.358 captures."""
    THREAD = ReplyTextStopTests.THREAD

    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        registry = folder / '42.json'
        registry.write_text(json.dumps({'pid': 42, 'sessionId': self.THREAD, 'status': 'busy'}))
        self.entry = {'id': '%stop', 'agent': 'claude', 'thread': self.THREAD, 'registry': str(registry)}
        self.enterContext(patch.object(terminal, 'verify'))
        self.enterContext(patch.object(terminal, '_escape_seen', {}))

    def frame(self, name, folder=FOCUS):
        return (folder / (name + '.ansi')).read_text()

    def stop(self, *screens, redraws=0):
        """Press Stop. screens: the frame before any key, then after each key, which Claude draws `redraws` waits
        later. Returns (frame shown when each key went out, the result or None for a refusal). self.keys: the keys."""
        shown, waits, sent = [0], [0], []
        self.keys = []

        def sleep(_):
            if waits[0]:
                waits[0] -= 1
                shown[0] += not waits[0]

        def run(args, **_kwargs):
            if 'send-keys' in args:
                self.keys.append(args[-1])
                sent.append(shown[0])
                if shown[0] + 1 < len(screens):
                    waits[0] = redraws + 1
            return subprocess.CompletedProcess([], 0, stdout='')

        def capture(*_args, styled=False, **_kwargs):
            return screens[shown[0]] if styled else terminal.ANSI_SGR.sub('', screens[shown[0]])

        with patch.object(terminal, 'capture', side_effect=capture):
            try:
                return sent, terminal.stop_turn(self.entry, run=run, sleep=sleep, require_working=True)
            except terminal.ScreenPromptChanged:
                return sent, None

    def test_stop_leaves_the_control_then_interrupts(self):
        for focused, left in (('pill_120', 'pill_left_120'), ('pill_60', 'pill_left_120'), ('pill_48', 'pill_left_48'),
                              ('main_row_120', 'row_left_120'), ('agent_row_120', 'row_left_120'),
                              ('agent_row_48', 'row_left_48'), ('draft_pill_120', 'draft_left_120'),
                              ('draft_pill_48', 'draft_left_48')):
            for redraws in (0, 9):  # 9 waits: 2 s, as a loaded server took. The second Escape needs the new frame.
                with self.subTest(focused=focused, redraws=redraws):
                    terminal._escape_seen.clear()
                    sent, result = self.stop(self.frame(focused), self.frame(left), self.frame('pill_interrupted_120'),
                                             redraws=redraws)
                    self.assertEqual((sent, self.keys), ([0, 1], ['Escape', 'Escape']))
                    self.assertEqual(result, {'restored': ''})

    def test_a_plain_working_screen_still_gets_one_escape(self):
        for name in ('pill_left_120', 'pill_left_48', 'row_left_120', 'row_left_48', 'draft_left_120', 'draft_left_48'):
            with self.subTest(name=name):
                terminal._escape_seen.clear()
                self.assertEqual(self.stop(self.frame(name), self.frame('pill_interrupted_120'))[0], [0])

    def test_reply_text_can_start_while_the_control_closes(self):
        self.assertEqual(self.stop(self.frame('pill_120'), self.frame('text_120', REPLY),
                                   self.frame('ended_120', REPLY)), ([0, 1], {'restored': ''}))

    def test_a_control_that_stays_is_not_a_stop(self):
        for name in ('pill_120', 'draft_pill_48', 'agent_row_48'):
            with self.subTest(name=name):
                self.assertEqual(self.stop(self.frame(name)), ([0], None))
                self.assertEqual(self.keys, ['Escape'])

    def test_a_turn_that_ends_meanwhile_gets_no_second_escape(self):
        for ended in (self.frame('pill_interrupted_120'), self.frame('ended_120', REPLY), self.frame('prompt_120', REPLY)):
            self.assertEqual(self.stop(self.frame('pill_120'), ended), ([0], None))

    # B1704: the frames from an agent's own chat back to the main chat, and the keys between them.
    VIEWS = {
        'box_120': (('view_box_120', 'view_main_120', 'view_back_120'), ['Down', 'Enter']),
        'box_48': (('view_box_48', 'view_main_48', 'view_back_48'), ['Down', 'Enter']),
        'row_120': (('agent_view_120', 'view_main_120', 'view_back_120'), ['Up', 'Enter']),
        'row_48': (('agent_view_48', 'view_main_48', 'view_back_48'), ['Up', 'Enter']),
        'two_agents': (('view_two_2_120', 'view_two_1_120', 'view_two_main_120', 'view_two_back_120'),
                       ['Up', 'Up', 'Enter']),
        'draft': (('view_draft_box_120', 'view_draft_main_120', 'view_draft_back_120'), ['Down', 'Enter']),
        'pill_120': (('view_pill_box_120', 'view_pill_120', 'view_pill_main_120', 'view_pill_back_120'),
                     ['Down', 'Down', 'Enter']),
        'pill_48': (('view_pill_box_48', 'view_pill_48', 'view_pill_main_48', 'view_pill_back_48'),
                    ['Down', 'Down', 'Enter']),
    }

    def test_stop_goes_back_to_the_main_chat_before_it_interrupts(self):
        # In the agent's chat Escape stops the agent on screen, not this turn.
        for case, (names, keys) in self.VIEWS.items():
            left = 'draft_left_120' if case == 'draft' else 'row_left_120'
            for redraws in (0, 9):
                with self.subTest(case=case, redraws=redraws):
                    terminal._escape_seen.clear()
                    sent, result = self.stop(*map(self.frame, (*names, left, 'pill_interrupted_120')), redraws=redraws)
                    self.assertEqual(self.keys, [*keys, 'Escape', 'Escape'])
                    self.assertEqual(sent, list(range(len(self.keys))))
                    self.assertEqual(result, {'restored': ''})

    def test_no_escape_goes_out_while_the_agent_view_shows(self):
        for case, (names, keys) in self.VIEWS.items():
            for last in range(len(names) - 1):  # Claude ignores the key after this frame
                with self.subTest(case=case, last=names[last]):
                    self.assertEqual(self.stop(*map(self.frame, names[:last + 1]))[1], None)
                    self.assertEqual(self.keys, keys[:last + 1])

    def test_a_frame_that_the_key_does_not_explain_ends_the_way_back(self):
        lines = self.frame('view_two_1_120').split('\n')
        del lines[max(i for i, line in enumerate(lines) if 'general-purpose' in line)]
        gone = '\n'.join(lines)
        self.assertEqual(terminal._agent_view_focus(gone), (1, 2))
        for name, start, after, key in (
                ('an agent row went away', self.frame('view_two_2_120'), gone, 'Up'),
                ('two rows at once', self.frame('view_two_2_120'), self.frame('view_two_main_120'), 'Up'),
                ('the selection went away', self.frame('view_two_2_120'), self.frame('view_box_120'), 'Up'),
                ('an agent row, not main', self.frame('view_box_120'), self.frame('agent_view_120'), 'Down'),
                ('the main chat too early', self.frame('view_box_120'), self.frame('row_left_120'), 'Down'),
                ('an approval', self.frame('view_box_120'), self.frame('prompt_120', REPLY), 'Down')):
            with self.subTest(name=name):
                self.assertEqual(self.stop(start, after), ([0], None))
                self.assertEqual(self.keys, [key])

    def test_an_idle_main_chat_gets_no_escape(self):
        with patch.object(terminal.claude_hooks, 'claude_busy', return_value=False):
            self.assertEqual(self.stop(self.frame('view_box_120')), ([], None))
        # The registry can say busy for the agent alone; then the main chat itself shows no turn.
        self.assertEqual(self.stop(*map(self.frame, ('view_box_120', 'view_main_120', 'view_idle_back_120'))),
                         ([0, 1], None))
        self.assertEqual(self.keys, ['Down', 'Enter'])

    def test_an_agent_view_without_its_main_row_gets_no_key(self):
        for name in ('view_box_120', 'view_box_48'):
            frame = '\n'.join(line for line in self.frame(name).split('\n')
                              if not terminal.ANSI_SGR.sub('', line).rstrip().endswith('◯ main'))
            with self.subTest(name=name):
                self.assertEqual(terminal.claude_footer_focus(frame), 'agent view')
                self.assertEqual(self.stop(frame), ([], None))

    def test_the_agent_view_after_a_recent_escape_gets_no_key(self):
        with patch.object(terminal, 'drop_double_escape', return_value=True):  # the frame can be older than that key
            self.assertEqual(self.stop(self.frame('agent_view_120')), ([], None))

    def test_the_conversation_is_checked_before_each_key(self):
        # verify runs at the start and before each key: in the agent's chat, out of the bar or pill, and at the turn.
        view, _ = self.VIEWS['box_120']
        for names, keys in (((*view, 'row_left_120'), ['Down', 'Enter', 'Escape', 'Escape']),
                            (('pill_120', 'pill_left_120'), ['Escape', 'Escape'])):
            frames = [self.frame(name) for name in (*names, 'pill_interrupted_120')]
            for passed in range(len(keys) + 1):  # the pane changes after this many checks
                effects = [None] * passed + [terminal.ConversationChanged('changed')]
                with self.subTest(start=names[0], passed=passed), patch.object(terminal, 'verify', side_effect=effects):
                    terminal._escape_seen.clear()
                    with self.assertRaises(terminal.ConversationChanged):
                        self.stop(*frames)
                    self.assertEqual(self.keys, keys[:max(passed - 1, 0)])

    def test_a_recent_escape_is_not_sent_again_before_the_redraw(self):
        frames = [self.frame(name) for name in ('pill_120', 'pill_left_120', 'pill_interrupted_120')]
        with patch.object(terminal, 'drop_double_escape', return_value=True):
            self.assertEqual(self.stop(frames[0]), ([], None))
            with patch.object(terminal, 'claude_footer_focus', side_effect=['pill', '']):
                self.assertEqual(self.stop(*frames[1:]), ([0], {'restored': ''}))

    def test_a_prompt_restored_after_a_selected_row_is_returned(self):
        restored = self.frame('pill_interrupted_120').split('\n')
        row = max(i for i, line in enumerate(restored) if terminal.ANSI_SGR.sub('', line).startswith('❯'))
        restored[row] = '❯\xa0write about rivers'
        with patch.object(terminal, 'claude_draft_text', return_value='write about rivers'), \
                patch.object(terminal, 'clear_draft') as clear:
            sent, result = self.stop(self.frame('main_row_120'), self.frame('row_left_120'), '\n'.join(restored))
        self.assertEqual((sent, result), ([0, 1], {'restored': 'write about rivers'}))
        clear.assert_called_once()

    def test_focus_is_read_only_from_claudes_own_footer_rows(self):
        for name, focus in (('pill_48', 'pill'), ('draft_pill_120', 'pill'), ('main_row_120', 'row'),
                            ('agent_row_48', 'row'), ('agent_view_48', 'agent view'), ('pill_left_120', ''),
                            ('view_box_120', 'agent view'), ('view_box_48', 'agent view'),
                            ('view_pill_48', 'agent view'), ('view_back_48', 'row'),
                            ('draft_left_48', ''), ('row_left_48', '')):
            with self.subTest(name=name):
                self.assertEqual(terminal.claude_footer_focus(self.frame(name)), focus)
        frame = self.frame('draft_left_120')
        status = frame.replace('Haiku 5.5', '\x1b[7mHaiku 5.5 · enter to view\x1b[0m')  # the user's own status line
        self.assertNotEqual(status, frame)
        self.assertEqual(terminal.claude_footer_focus(status), '')
        colour = frame.replace('\x1b[38;5;44m1 shell', '\x1b[38;5;7m1 shell')  # colour 7, not reverse video
        self.assertNotEqual(colour, frame)
        self.assertEqual(terminal.claude_footer_focus(colour), '')


if __name__ == '__main__':
    unittest.main()

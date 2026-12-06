import unittest_isolated  # noqa: F401
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from own_time import own_time
import terminal_input as terminal
from prompt_actions import plain


FIXTURES = Path(__file__).parent / 'fixtures' / 'antigravity_1.5.22_working'
BUSY_FIXTURES = FIXTURES.with_name('antigravity_1.5.25_busy')
TASK_FIXTURES = FIXTURES.with_name('antigravity_1.5.25_tasks')


def capture(name, folder=FIXTURES):
    return (folder / (name + '.ansi')).read_text(encoding='utf-8')


def fixture_rows(name):
    return plain(capture(name)).rstrip().splitlines()


class AntigravityScreenWorkingTests(unittest.TestCase):
    def test_captured_screens(self):
        self.assertEqual(len(list(FIXTURES.glob('*.ansi'))), 34)
        for path in sorted(FIXTURES.iterdir()):
            if path.name == 'README.md':
                continue
            with self.subTest(frame=path.name):
                self.assertEqual(path.suffix, '.ansi')
                if path.stem.startswith(('working_', 'hook_working_')):
                    expected = True
                elif path.stem.startswith('idle_') or path.stem == 'hook_idle':
                    expected = False
                elif path.stem.startswith(('approval_', 'overlay_')):
                    expected = None
                else:
                    self.fail(f'Unknown capture group: {path.name}')
                self.assertIs(terminal.antigravity_screen_working(plain(capture(path.stem))), expected)

    def assert_edited_screen(self, expected, name, start, stop, *replacement):
        rows = fixture_rows(name)
        rows[start:stop] = replacement
        self.assertIs(terminal.antigravity_screen_working('\n'.join(rows)), expected)

    def test_status_row_must_touch_composer(self):
        status_row = fixture_rows('working_tool')[-5]
        self.assert_edited_screen(False, 'working_tool', -5, -4, '  ' + status_row)
        for row in ('', '● Running (sleep 30)', '▸ Thought for 5s, 303 tokens'):
            with self.subTest(row=row):
                self.assert_edited_screen(False, 'working_tool', -4, -4, row)
        reply = fixture_rows('idle_reply_is_status_row')[-6]
        self.assert_edited_screen(True, 'idle_reply_is_status_row', -6, -4, reply[2:])

    def test_queued_row_must_end_with_send_hint(self):
        queued = fixture_rows('working_queued')[-5]
        self.assert_edited_screen(False, 'working_queued', -5, -4,
                                  queued.removesuffix(' (alt+m to send immediately)'))

    def test_composer_and_task_panel_must_match(self):
        top_rule = fixture_rows('working_tool')[-4]
        self.assert_edited_screen(None, 'working_tool', -1, -1, '  ↑/↓ Navigate · enter Select')
        self.assert_edited_screen(None, 'working_tool', -1, None, 'my custom status line')
        self.assert_edited_screen(None, 'working_tool', -4, -3, top_rule[:-1])
        self.assert_edited_screen(None, 'working_tool', -3, -2, 'x')
        self.assert_edited_screen(None, 'working_loading_task_panel', -2, -1)

    def test_footer_is_optional(self):
        self.assert_edited_screen(True, 'working_tool', -1, None)


class AntigravityInputBoxTests(unittest.TestCase):
    def test_captured_composers(self):
        expected = {
            'approval_command': None,
            'approval_command_2': None,
            'hook_idle': (42, 43),
            'hook_working_generating': (11, 12),
            'idle_accept_edits_mode': (41, 42),
            'idle_after_escape': (41, 42),
            'idle_after_escape_draft': (41, 42),
            'idle_after_queued': (42, 43),
            'idle_after_queued_narrow50': (42, 43),
            'idle_draft_multirow': (40, 43),
            'idle_long_reply': (42, 43),
            'idle_mode_placeholder': (42, 43),
            'idle_narrow40': (41, 42),
            'idle_narrow50': (42, 43),
            'idle_reply_is_status_row': (34, 35),
            'idle_reply_quotes_status': (29, 30),
            'idle_shell_prints_status': (42, 43),
            'idle_start': (9, 10),
            'idle_task_panel': (17, 18),
            'idle_task_panel_reply': (39, 40),
            'overlay_help': None,
            'overlay_slash': (34, 35),
            'overlay_tasks': None,
            'working_accept_edits_mode': (42, 43),
            'working_loading_task_panel': (21, 22),
            'working_narrow40_title': (42, 43),
            'working_narrow40_working': (42, 43),
            'working_queued': (42, 43),
            'working_queued_two_narrow50': (42, 43),
            'working_reasoning_title': (42, 43),
            'working_tip_draft': (41, 42),
            'working_tip_narrow50': (42, 43),
            'working_tool': (15, 16),
            'working_tool_9s': (15, 16),
            'busy_after_clear': (37, 38),
            'busy_before_send': (11, 12),
            'busy_capped_draft': (17, 38),
            'busy_draft': (12, 13),
            'busy_narrow50': (19, 20),
            'busy_paste_chars': (37, 38),
            'busy_paste_lines': (37, 38),
            'busy_paste_lines_narrow50': (37, 38),
            'queued': (13, 14),
            'queued_draft': (36, 38),
            'queued_long': (13, 14),
            'queued_multiline': (13, 14),
            'queued_narrow50': (20, 21),
        }
        paths = [*sorted(FIXTURES.glob('*.ansi')), *sorted(BUSY_FIXTURES.glob('*.ansi'))]
        self.assertCountEqual([path.stem for path in paths], expected.keys())
        for path in paths:
            with self.subTest(frame=path.name):
                box = expected[path.stem]
                busy = path.parent == BUSY_FIXTURES or path.stem.startswith(('working_', 'hook_working_'))
                rows = plain(capture(path.stem, path.parent)).splitlines()
                self.assertEqual(terminal.antigravity_input_box(rows), None if busy else box)
                self.assertEqual(terminal.antigravity_input_box(rows, busy_ok=True), box)

    def test_busy_footer_requires_a_verified_composer_and_spinner(self):
        for name, offset, replacement in (
            ('working_tool', -5, '  ⣽  Running command... 2s'),
            ('working_tool', -2, '  invalid rule'),
            ('working_loading_task_panel', -3, '  invalid task row'),
            ('working_loading_task_panel', -2, '─' * 119),
        ):
            with self.subTest(frame=name, offset=offset):
                rows = fixture_rows(name)
                rows[offset] = replacement
                self.assertIsNone(terminal.antigravity_input_box(rows, busy_ok=True))

    def test_busy_readers_and_slash_commands_refuse_without_sending_keys(self):
        entry = {'id': '%agy', 'agent': 'antigravity'}
        for name in ('busy_before_send', 'queued'):
            with self.subTest(frame=name):
                run = Mock(return_value=Mock(stdout=capture(name, BUSY_FIXTURES)))
                with patch.object(terminal, 'verify'):
                    for action in (
                        lambda: terminal.prompt_draft(entry, run),
                        lambda: terminal.prompt_draft(entry, run, read_only=True),
                        lambda: terminal.empty_prompt(entry, run),
                        lambda: terminal.submit(entry, '/help', run),
                    ):
                        with self.assertRaisesRegex(RuntimeError, 'Antigravity is working'):
                            action()
                self.assertFalse(any(call.args[0][1] in ('paste-buffer', 'send-keys') for call in run.call_args_list))

    def test_busy_prompt_preserves_a_typed_draft(self):
        run = Mock(return_value=Mock(stdout=capture('busy_draft', BUSY_FIXTURES)))
        entry = {'id': '%agy', 'agent': 'antigravity'}
        with patch.object(terminal, 'verify'), self.assertRaises(terminal.DraftError):
            terminal.submit(entry, 'Keep working.', run)
        self.assertFalse(any(call.args[0][1] in ('paste-buffer', 'send-keys') for call in run.call_args_list))


class AntigravityBusyCleanupTests(unittest.TestCase):
    entry = {'id': '%agy', 'agent': 'antigravity'}

    def setUp(self):
        self.enterContext(patch.object(terminal, 'verify'))
        self.enterContext(own_time(terminal, sleep=Mock()))

    def pane(self, *frames):
        reads = iter(frames)
        return Mock(side_effect=lambda argv, **_: Mock(stdout=next(reads) if argv[1] == 'capture-pane' else ''))

    def assert_keys(self, run, *keys):
        self.assertEqual([call.args[0][2:] for call in run.call_args_list if call.args[0][1] == 'send-keys'],
                         [['-t', self.entry['id'], key] for key in keys])

    def test_clear_draft_clears_verified_busy_composers(self):
        for draft, empty in (
            ('busy_draft', 'busy_after_clear'),
            ('busy_paste_lines', 'busy_after_clear'),
            ('busy_paste_chars', 'busy_after_clear'),
            ('queued_draft', 'queued'),
        ):
            with self.subTest(frame=draft):
                run = self.pane(capture(draft, BUSY_FIXTURES), capture(empty, BUSY_FIXTURES))
                terminal.clear_draft(self.entry, run)
                self.assert_keys(run, 'C-e', 'C-u')

    def test_clear_draft_rechecks_busy_composer_after_backspace(self):
        tall = capture('busy_capped_draft', BUSY_FIXTURES)
        short = capture('busy_draft', BUSY_FIXTURES)
        run = self.pane(tall, short, short, capture('busy_after_clear', BUSY_FIXTURES))
        terminal.clear_draft(self.entry, run)
        self.assert_keys(run, 'C-e', 'C-u', 'BSpace', 'C-u')

    def test_clear_draft_refuses_busy_composer_with_unverified_spinner(self):
        rows = plain(capture('busy_draft', BUSY_FIXTURES)).rstrip().splitlines()
        rows[-6] = '  ' + rows[-6]
        run = self.pane('\n'.join(rows))
        with self.assertRaisesRegex(RuntimeError, 'Cannot verify the Antigravity input box'):
            terminal.clear_draft(self.entry, run)
        self.assert_keys(run)

    def test_clear_draft_stops_when_approval_appears_after_ctrl_u(self):
        run = self.pane(capture('busy_draft', BUSY_FIXTURES), capture('approval_command'))
        with self.assertRaisesRegex(RuntimeError, 'pending approval'):
            terminal.clear_draft(self.entry, run)
        self.assert_keys(run, 'C-e', 'C-u')

    def test_clear_unsent_clears_only_a_proved_paste_of_this_text(self):
        lines = 'another line\n' * 19
        capped = '\n'.join(' '.join(f'word{n}' for n in range(50)) for _ in range(8))  # the probe's paste
        for name, message, clears in (
            ('busy_paste_lines', lines + 'last line', True),
            ('busy_paste_lines', lines, False),
            ('busy_paste_lines_narrow50', lines + 'last line', True),
            ('busy_paste_chars', 'é' * 1489, True),
            ('busy_paste_chars', 'é' * 1488, False),
            ('busy_capped_draft', capped, False),  # hidden rows cannot be matched
            ('busy_capped_draft', capped + ' extra', False),
            ('busy_draft', 'After that, reply with the single word banana.', True),
            ('busy_draft', 'After that, reply with the single word banana. More.', False),
            ('busy_draft', 'Someone else typed this.', False),
        ):
            with self.subTest(frame=name, length=len(message), clears=clears):
                draft = capture(name, BUSY_FIXTURES)
                run = self.pane(draft, draft, capture('busy_after_clear', BUSY_FIXTURES))
                if clears:
                    terminal.clear_unsent(self.entry, message, run, pasted=True)
                else:
                    with self.assertRaisesRegex(RuntimeError, 'still in the Antigravity input box'):
                        terminal.clear_unsent(self.entry, message, run, pasted=True)
                self.assert_keys(run, *(('C-e', 'C-u') if clears else ()))

    def test_clear_unsent_without_proof_of_paste_keeps_a_matching_draft(self):
        # A send refused before its paste: the box holds someone's draft, even when its count matches.
        for name, message in (('busy_paste_lines', 'another line\n' * 19 + 'last line'),
                              ('busy_paste_chars', 'é' * 1489),
                              ('busy_draft', 'After that, reply with the single word banana.')):
            with self.subTest(frame=name):
                run = self.pane()
                terminal.clear_unsent(self.entry, message, run)
                run.assert_not_called()

    def test_clear_unsent_keeps_a_draft_that_changed_after_the_match(self):
        run = self.pane(capture('busy_paste_lines', BUSY_FIXTURES), capture('busy_draft', BUSY_FIXTURES))
        with self.assertRaisesRegex(RuntimeError, 'still in the Antigravity input box'):
            terminal.clear_unsent(self.entry, 'another line\n' * 19 + 'last line', run, pasted=True)
        self.assert_keys(run)

    def test_clear_with_expect_stops_when_a_later_read_is_not_what_is_left_of_the_draft(self):
        three = capture('queued_draft', BUSY_FIXTURES)
        for later in ('busy_draft', 'busy_paste_lines'):
            with self.subTest(later=later):
                run = self.pane(three, capture(later, BUSY_FIXTURES))
                draft = terminal.prompt_draft(self.entry, self.pane(three), busy_ok=True)
                with self.assertRaises(terminal.DraftChanged):
                    terminal.clear_draft(self.entry, run, expect=draft)
                self.assert_keys(run, 'C-e', 'C-u')

    def test_clear_with_expect_follows_a_draft_that_shrinks_from_the_end(self):
        two = capture('queued_draft', BUSY_FIXTURES)
        rows = plain(two).splitlines()
        start, end = terminal.antigravity_input_box(rows, busy_ok=True)
        rows[start + 1] = ''  # C-u emptied the last row
        run = self.pane(two, '\n'.join(rows), capture('queued', BUSY_FIXTURES))
        draft = terminal.prompt_draft(self.entry, self.pane(two), busy_ok=True)
        terminal.clear_draft(self.entry, run, expect=draft)
        self.assert_keys(run, 'C-e', 'C-u', 'BSpace')

    def test_submit_error_after_enter_carries_no_pasted_text(self):
        empty = capture('busy_before_send', BUSY_FIXTURES)
        failure = terminal.DeliveryUnknown({})
        with patch.object(terminal, 'antigravity_submit', side_effect=failure), self.assertRaises(
                terminal.DeliveryUnknown) as caught:
            terminal.submit(self.entry, 'Keep working.', self.pane(empty, empty))
        self.assertFalse(hasattr(caught.exception, 'pasted'))

    def test_clear_unsent_with_an_empty_box_sends_nothing(self):
        run = self.pane(capture('busy_before_send', BUSY_FIXTURES))
        terminal.clear_unsent(self.entry, 'Anything.', run, pasted=True)
        self.assert_keys(run)

    def test_submit_error_after_paste_carries_full_message(self):
        message = 'Keep working.\n\n[Tether id example]'
        empty = capture('busy_before_send', BUSY_FIXTURES)
        for previous in (None, 'earlier paste'):
            with self.subTest(previous=previous):
                failure = RuntimeError('An approval appeared during delivery. Check Termius before retrying.')
                if previous is not None:
                    failure.pasted = previous
                run = self.pane(empty, empty)
                with patch.object(terminal, 'antigravity_submit', side_effect=failure), \
                        self.assertRaises(RuntimeError) as caught:
                    terminal.submit(self.entry, message, run)
                self.assertIs(caught.exception, failure)
                self.assertIn('paste-buffer', [call.args[0][1] for call in run.call_args_list])
                self.assertEqual(getattr(caught.exception, 'pasted', None), previous or message)

    def test_submit_error_before_paste_has_no_pasted_message(self):
        draft = capture('busy_draft', BUSY_FIXTURES)
        run = self.pane(draft, draft)
        with self.assertRaises(terminal.DraftError) as caught:
            terminal.submit(self.entry, 'Keep working.', run)
        self.assertNotIn('paste-buffer', [call.args[0][1] for call in run.call_args_list])
        self.assertFalse(hasattr(caught.exception, 'pasted'))


class AntigravityTaskPanel1525Tests(unittest.TestCase):
    def test_captured_task_panels(self):
        expected = {
            'idle_task_120': ((16, 17), (16, 17), False, False),
            'idle_task_draft_120': ((16, 17), (16, 17), False, False),
            'idle_task_long_50': ((25, 26), (25, 26), False, False),
            'idle_two_tasks_40': ((26, 27), (26, 27), False, False),
            'idle_two_tasks_120': ((18, 19), (18, 19), False, False),
            'working_task_120': (None, (14, 15), True, True),
            'working_task_finished_120': (None, (23, 24), True, True),
            'overlay_tasks_120': (None, None, None, None),
            'overlay_tasks_40': (None, None, None, None),
        }
        paths = sorted(TASK_FIXTURES.glob('*.ansi'))
        self.assertCountEqual([path.stem for path in paths], expected.keys())
        for path in paths:
            with self.subTest(frame=path.name):
                box, busy_box, working, stop_state = expected[path.stem]
                screen = plain(capture(path.stem, TASK_FIXTURES))
                rows = screen.splitlines()
                self.assertEqual(terminal.antigravity_input_box(rows), box)
                self.assertEqual(terminal.antigravity_input_box(rows, busy_ok=True), busy_box)
                self.assertIs(terminal.antigravity_screen_working(screen), working)
                self.assertIs(terminal.antigravity_stop_state(screen), stop_state)

    def test_task_panel_lower_rule_must_match_composer(self):
        rows = plain(capture('idle_task_120', TASK_FIXTURES)).rstrip().splitlines()
        rows[-2] = rows[-2][:-1]
        self.assertIsNone(terminal.antigravity_input_box(rows))


class AntigravityLiveStatusTests(unittest.TestCase):
    def setUp(self):
        self.entry = {'id': '%agy', 'agent': 'antigravity', 'thread': 'thread',
                      'process_start': '1234', 'transcript': 'unused', 'writable': True}
        self.run = Mock(side_effect=AssertionError('status must not touch tmux'))
        self.enterContext(patch.object(terminal, 'capture_notices'))
        self.enterContext(patch.object(terminal, '_attention_seen', {}))
        self.enterContext(patch.object(terminal.prompt_actions, 'ledger'))
        self.enterContext(patch.object(terminal.prompt_actions, 'metadata',
                                       side_effect=AssertionError('status must not read pane metadata')))

    def status(self, name, report=None):
        with patch.object(terminal, 'current_report', return_value=report or {}):
            return terminal._live_status(self.entry, self.run, capture(name))

    def test_without_hook(self):
        for name, state in (
            ('working_tool', 'Working'),
            ('idle_reply_quotes_status', 'Idle'),
            ('idle_reply_is_status_row', 'Idle'),
        ):
            with self.subTest(frame=name):
                self.assertEqual(self.status(name)['state'], state)
        for name in ('overlay_slash', 'approval_command'):
            with self.subTest(frame=name):
                self.assertNotEqual(self.status(name)['state'], 'Working')

    def test_busy_report_is_an_independent_signal(self):
        self.assertEqual(self.status('idle_start', {'agent_state': 'working'})['state'], 'Working')

    def test_pending_confirmation_takes_precedence_over_working(self):
        result = self.status('working_tool', {'tool_confirmation_pending': True})
        self.assertEqual(result['state'], 'Approval')
        self.assertFalse(result['approval']['actionable'])

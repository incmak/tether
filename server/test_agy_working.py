import unittest_isolated  # noqa: F401
import json
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from agy_test_screens import with_draft
from own_time import own_time
import terminal_input as terminal
from prompt_actions import plain


FIXTURES = Path(__file__).parent / 'fixtures' / 'antigravity_1.5.22_working'
BUSY_FIXTURES = FIXTURES.with_name('antigravity_1.5.25_busy')
TASK_FIXTURES = FIXTURES.with_name('antigravity_1.5.25_tasks')
TASK_1529_FIXTURES = FIXTURES.with_name('antigravity_1.5.29_tasks')
QUEUE_FIXTURES = FIXTURES.with_name('antigravity_1.5.25_queue')
VERTEX_FIXTURES = FIXTURES.with_name('antigravity_1.5.25_vertex')
ONE_SPACE_FIXTURES = FIXTURES.with_name('antigravity_1.6.2_working')
BANNER_FIXTURES = FIXTURES.with_name('antigravity_1.6.3_working')
LATEST_FIXTURES = FIXTURES.with_name('antigravity_1.6.4_working')


def capture(name, folder=FIXTURES):
    return (folder / (name + '.ansi')).read_text(encoding='utf-8')


def fixture_rows(name):
    return plain(capture(name)).rstrip().splitlines()


class AntigravityScreenWorkingTests(unittest.TestCase):
    def test_one_space_after_the_spinner(self):
        # agy 1.6.2 draws "⣯ Generating..." with one space, 1.6.1 drew two (B1591).
        busy = {'generating', 'thought', 'tool', 'queue', 'task', 'steps', 'tip'}
        for folder, idle in ((ONE_SPACE_FIXTURES, ('stopped', 'task_idle')),
                             (LATEST_FIXTURES, ('stopped', 'task_idle')),
                             (BANNER_FIXTURES, ('stopped', 'task_idle', 'banner'))):
            names = [f'{state}_{width}' for state in (*busy, *idle) for width in (120, 50)]
            self.assertCountEqual([path.stem for path in folder.glob('*.ansi')], names)
            for name in names:
                screen = plain(capture(name, folder))
                working = name.rsplit('_', 1)[0] in busy
                with self.subTest(folder=folder.name, frame=name):
                    self.assertIs(terminal.antigravity_screen_working(screen), working)
                    self.assertIs(terminal.antigravity_stop_state(screen), working)
                    self.assertIs(terminal.antigravity_input_box(screen.splitlines()) is None, working)
                    start, end = terminal.antigravity_input_box(screen.splitlines(), busy_ok=True)
                    self.assertEqual((screen.splitlines()[start].rstrip(), end), ('>', start + 1))
        # A reply that quotes the row is indented, and only the row on the composer counts.
        rows = plain(capture('stopped_120', ONE_SPACE_FIXTURES)).splitlines()
        above = next(i for i, row in enumerate(rows) if 'Interrupted' in row)
        for at, quote in ((above, '  ⣯ Generating...'), (above - 1, '⣯ Generating...')):
            with self.subTest(quote=quote, row=at):
                self.assertIs(terminal.antigravity_screen_working('\n'.join(rows[:at] + [quote] + rows[at + 1:])), False)

    def test_old_working_report_loses_to_an_idle_screen(self):
        entry = {'id': '%42', 'agent': 'antigravity', 'thread': 't', 'owner_pid': 123, 'process_start': '42',
                 'writable': True}
        for name, age, state in (('stopped_120', 3600, 'Idle'), ('task_idle_50', 3600, 'Idle'),
                                 ('stopped_120', 1, 'Working'), ('tool_120', 3600, 'Working')):
            report = {'agent_state': 'working', 'reported_at': time.time() - age}
            run = Mock(return_value=Mock(stdout=capture(name, LATEST_FIXTURES)))
            with self.subTest(frame=name, age=age), patch.object(terminal, 'current_report', return_value=report):
                self.assertEqual(terminal.live_status(entry, run, read_only=True)['state'], state)

    def test_old_working_report_stays_on_a_footer_tether_does_not_know(self):
        entry = {'id': '%42', 'agent': 'antigravity', 'thread': 't', 'owner_pid': 123, 'process_start': '42',
                 'writable': True}
        report = {'agent_state': 'working', 'reported_at': time.time() - 3600}
        drafts = FIXTURES.with_name('antigravity_1.6.3_drafts')
        unknown = capture('stopped_120', LATEST_FIXTURES).replace('? for shortcuts', '  a new busy hint')
        for name, screen in (('queue2_32x40', capture('queue2_32x40', drafts)),
                             ('queue3_32x40', capture('queue3_32x40', drafts)), ('unknown footer', unknown)):
            with self.subTest(frame=name), patch.object(terminal, 'current_report', return_value=report):
                self.assertIsNone(terminal.antigravity_stop_state(plain(screen)))
                run = Mock(return_value=Mock(stdout=screen))
                self.assertEqual(terminal.live_status(entry, run, read_only=True)['state'], 'Working')

    def test_vertex_screen_status_before_during_and_after_a_turn(self):
        entry = {'id': '%42', 'agent': 'antigravity', 'thread': 'vertex-thread', 'agy_credential': 'vertex',
                 'owner_pid': 123, 'process_start': '42', 'writable': True}
        for name, state in (('idle-header', 'Idle'), ('busy-b00', 'Working'), ('b10', 'Idle')):
            with self.subTest(frame=name):
                screen = (VERTEX_FIXTURES / (name + '.txt')).read_text()
                run = Mock(return_value=Mock(stdout=screen))
                self.assertEqual(terminal.live_status(entry, run, read_only=True)['state'], state)

    def test_vertex_live_busy_screen_and_model_panel(self):
        # Live captures from the B1145 check (agy 1.5.25 on Vertex AI, ADC header).
        entry = {'id': '%42', 'agent': 'antigravity', 'thread': 'vertex-thread', 'agy_credential': 'vertex',
                 'owner_pid': 123, 'process_start': '42', 'writable': True}
        screen = (VERTEX_FIXTURES / 'busy-live.txt').read_text()
        self.assertEqual(terminal.live_status(entry, Mock(return_value=Mock(stdout=screen)), read_only=True)['state'], 'Working')
        import model_picker
        panel = model_picker.parse_antigravity((VERTEX_FIXTURES / 'model-panel.txt').read_text())
        self.assertEqual(len(panel['rows']), 13)
        self.assertEqual([row['label'] for row in panel['rows']][:2], ['Gemini 4 Carbon', 'Gemini 4 Neon'])

    def test_read_only_exact_draft_of_an_empty_idle_box_is_empty(self):
        # Closing a test tab reads its draft read-only (tab_tidy). agy 1.5.25 draws no placeholder (B1145).
        entry = {'id': '%42', 'agent': 'antigravity', 'thread': 't'}
        for folder, name in ((FIXTURES.with_name('antigravity_1.5.25_stop'), 'idle_start_w120.ansi'),
                             (FIXTURES.with_name('antigravity_1.5.25_stop'), 'idle_after_stop_w50.ansi'),
                             (VERTEX_FIXTURES, 'idle-header.txt'), (VERTEX_FIXTURES, 'b10.txt')):
            with self.subTest(screen=name):
                styled = (folder / name).read_text()
                self.assertEqual(terminal._captured_draft(entry, Mock(), styled, read_only=True, exact=True), [])
        draft = (FIXTURES.with_name('antigravity_1.5.25_stop') / 'idle_draft_w120.ansi').read_text()
        with self.assertRaises(terminal.DraftError):  # a long draft still cannot be copied exactly
            terminal._captured_draft(entry, Mock(), draft, read_only=True, exact=True)
        self.assertIsNone(terminal.antigravity_input_box(
            (VERTEX_FIXTURES / 'model-panel.txt').read_text().splitlines(), busy_ok=False))

    def test_busy_composer_cancel_hint_does_not_ask_for_input(self):
        screen = capture('busy_before_send', BUSY_FIXTURES)
        rows = plain(screen).rstrip().splitlines()
        self.assertTrue(rows[-1].startswith('esc to cancel'))
        self.assertFalse(terminal._has_input_hint(rows, 'antigravity'))
        self.assertTrue(terminal._has_input_hint(rows[-1:], 'antigravity'))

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
        # B1039 review: the queue footer still proves a queue, so an unhinted row is unknown, never idle.
        queued = fixture_rows('working_queued')[-5]
        self.assert_edited_screen(None, 'working_queued', -5, -4,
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

    def test_clear_unsent_never_reads_or_sends_keys(self):
        # Tether cannot prove which draft is in the box, so it keeps any text (coordinator cut, B1038).
        run = Mock(side_effect=AssertionError('no tmux call'))
        for message in ('another line\n' * 19 + 'last line', 'é' * 1489,
                        'After that, reply with the single word banana.'):
            terminal.clear_unsent(self.entry, message, run)
        run.assert_not_called()

    def fail_after_paste(self, message, *frames, failure=None):
        failure = failure or RuntimeError('An approval appeared during delivery. Check Termius before retrying.')
        empty = capture('busy_before_send', BUSY_FIXTURES)
        # Reads: empty_prompt, the paste check, submit's approval check (frames[0]), then the note's read.
        run = self.pane(empty, empty, frames[0], *frames)
        with patch.object(terminal, 'antigravity_submit', side_effect=failure), \
                self.assertRaises(type(failure)) as caught:
            terminal.submit(self.entry, message, run)
        self.assertIs(caught.exception, failure)
        self.assert_keys(run)  # the paste only: no clear key
        return failure, run

    def test_failure_after_paste_reports_kept_text_without_keys(self):
        lines = 'another line\n' * 19
        for name, message in (
            ('busy_paste_lines', lines + 'last line'),
            ('busy_paste_lines_narrow50', lines + 'last line'),
            ('busy_paste_chars', 'é' * 1489),
            ('busy_capped_draft', 'word ' * 400),
            ('busy_draft', 'After that, reply with the single word banana.'),
            ('queued_draft', 'Draft under a queued row.\nSecond line.'),
        ):
            with self.subTest(frame=name):
                failure, _ = self.fail_after_paste(message, capture(name, BUSY_FIXTURES))
                self.assertEqual(failure.unsent_note, terminal.UNSENT_KEPT)
                self.assertEqual(str(failure), 'An approval appeared during delivery. Check Termius before retrying. '
                                 + terminal.UNSENT_KEPT)

    def test_reviewer_counterexamples_send_zero_keys(self):
        # 1. Our 20-line paste, a failure before Enter, then a different 20-line paste: kept and reported.
        failure, _ = self.fail_after_paste('another line\n' * 19 + 'other text',
                                           capture('busy_paste_lines', BUSY_FIXTURES))
        self.assertEqual(failure.unsent_note, terminal.UNSENT_KEPT)
        # 2. A two-line draft that becomes other text: no clear loop runs, so no key can follow.
        failure, _ = self.fail_after_paste('Draft under a queued row.\nSecond line.',
                                           capture('busy_draft', BUSY_FIXTURES))
        self.assertEqual(failure.unsent_note, terminal.UNSENT_KEPT)

    def test_failure_after_paste_with_an_empty_or_unreadable_box(self):
        failure, _ = self.fail_after_paste('Short.', capture('busy_before_send', BUSY_FIXTURES))
        self.assertEqual((failure.unsent_note, str(failure)), ('', 'An approval appeared during delivery. '
                                                                   'Check Termius before retrying.'))
        rows = plain(capture('busy_draft', BUSY_FIXTURES)).rstrip().splitlines()
        rows[-6] = '  ' + rows[-6]
        failure, _ = self.fail_after_paste('Short.', '\n'.join(rows))
        self.assertEqual(failure.unsent_note, terminal.UNSENT_UNCHECKED)
        failure, _ = self.fail_after_paste('Short.', capture('busy_draft', BUSY_FIXTURES), failure=OSError(5, 'pipe'))
        self.assertEqual((failure.unsent_note, failure.args), (terminal.UNSENT_KEPT, (5, 'pipe')))

    def test_approval_after_paste_reports_an_unchecked_box_without_keys(self):
        # submit's own approval check after the paste (origin/main B350): the note cannot read the box under it.
        empty, ask = capture('busy_before_send', BUSY_FIXTURES), capture('approval_command')
        run = self.pane(empty, empty, ask, ask)
        with patch.object(terminal, 'antigravity_submit') as enter, \
                self.assertRaisesRegex(RuntimeError, 'An approval appeared during delivery') as caught:
            terminal.submit(self.entry, 'Keep working.', run)
        enter.assert_not_called()
        self.assertEqual(caught.exception.unsent_note, terminal.UNSENT_UNCHECKED)
        self.assertTrue(str(caught.exception).endswith(terminal.UNSENT_UNCHECKED))
        self.assert_keys(run)

    def test_command_failure_after_its_enter_has_no_note(self):
        # antigravity_command_submit presses Enter first: the command may have run, so the chat must not offer Clear.
        idle = capture('idle_start')
        for failure in (RuntimeError('An approval appeared during delivery. Check Termius before retrying.'),
                        terminal.PaneTooSmall(terminal.SIZE_HELP), subprocess.TimeoutExpired('tmux', 5)):
            with self.subTest(failure=type(failure).__name__):
                run = self.pane(idle, idle, idle)
                with patch.object(terminal, 'antigravity_command_submit', side_effect=failure), \
                        self.assertRaises(type(failure)) as caught:
                    terminal.submit(self.entry, '/help', run)
                self.assertFalse(hasattr(caught.exception, 'unsent_note'))
                self.assert_keys(run)

    def test_command_failure_between_paste_and_enter_has_the_note(self):
        idle, ask = capture('idle_start'), capture('approval_command')
        run = self.pane(idle, idle, ask, ask)
        with patch.object(terminal, 'antigravity_command_submit') as enter, \
                self.assertRaisesRegex(RuntimeError, 'An approval appeared during delivery') as caught:
            terminal.submit(self.entry, '/help', run)
        enter.assert_not_called()
        self.assertEqual(caught.exception.unsent_note, terminal.UNSENT_UNCHECKED)
        self.assert_keys(run)

    def test_paste_timeout_reads_the_box(self):
        # tmux may take a paste and still time out: the note reads the box instead of assuming either way.
        empty, draft = capture('busy_before_send', BUSY_FIXTURES), capture('busy_draft', BUSY_FIXTURES)
        reads = iter((empty, empty, draft, draft))

        def run(argv, **_):
            if argv[1] == 'paste-buffer':
                raise subprocess.TimeoutExpired('tmux', 5)
            return Mock(stdout=next(reads) if argv[1] == 'capture-pane' else '')
        run = Mock(side_effect=run)
        with patch.object(terminal, 'antigravity_submit') as enter, \
                self.assertRaises(subprocess.TimeoutExpired) as caught:
            terminal.submit(self.entry, 'Keep working.', run)
        enter.assert_not_called()
        self.assertEqual(caught.exception.unsent_note, terminal.UNSENT_KEPT)
        self.assert_keys(run)

    def test_failed_buffer_cleanup_keeps_the_send_error(self):
        # Codex review %1622: a slash command's paste timed out, then delete-buffer timed out too. The cleanup error
        # replaced the send error and its note: a 503 without `unsent`. A cleanup failure never replaces it.
        idle, draft = capture('idle_start'), capture('busy_draft', BUSY_FIXTURES)
        for message, frames in (('/help', (idle, idle, draft, draft)),
                                ('Keep working.', (capture('busy_before_send', BUSY_FIXTURES),) * 2 + (draft,) * 2)):
            with self.subTest(message=message):
                reads, paste = iter(frames), subprocess.TimeoutExpired('tmux', 5)

                def run(argv, **_):
                    if argv[1] == 'paste-buffer':
                        raise paste
                    if argv[1] == 'delete-buffer':
                        raise subprocess.TimeoutExpired('tmux delete-buffer', 5)
                    return Mock(stdout=next(reads) if argv[1] == 'capture-pane' else '')
                run = Mock(side_effect=run)
                with patch.object(terminal, 'antigravity_submit') as enter, \
                        patch.object(terminal, 'antigravity_command_submit') as command, \
                        self.assertRaises(subprocess.TimeoutExpired) as caught:
                    terminal.submit(self.entry, message, run)
                enter.assert_not_called()
                command.assert_not_called()
                self.assertIs(caught.exception, paste)
                self.assertEqual(caught.exception.unsent_note, terminal.UNSENT_KEPT)
                self.assertIn('delete-buffer', [call.args[0][1] for call in run.call_args_list])
                self.assert_keys(run)

    def test_failure_before_paste_or_after_enter_has_no_note(self):
        draft = capture('busy_draft', BUSY_FIXTURES)
        with self.assertRaises(terminal.DraftError) as caught:
            terminal.submit(self.entry, 'Keep working.', self.pane(draft, draft))
        self.assertFalse(hasattr(caught.exception, 'unsent_note'))
        empty = capture('busy_before_send', BUSY_FIXTURES)
        with patch.object(terminal, 'antigravity_submit', side_effect=terminal.DeliveryUnknown({})), \
                self.assertRaises(terminal.DeliveryUnknown) as caught:
            terminal.submit(self.entry, 'Keep working.', self.pane(empty, empty, empty))
        self.assertFalse(hasattr(caught.exception, 'unsent_note'))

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

    def status(self, name, report=None, *, folder=FIXTURES):
        with patch.object(terminal, 'current_report', return_value=report or {}):
            return terminal._live_status(self.entry, self.run, capture(name, folder))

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

    def test_clipped_queue_status_is_unknown_without_a_busy_hook(self):
        for name in ('h20_queued16_w120', 'h20_queued18_w50'):
            with self.subTest(frame=name):
                self.assertEqual(self.status(name, folder=QUEUE_FIXTURES)['state'], 'Unknown')
                report = {'agent_state': 'working'}
                self.assertEqual(self.status(name, report, folder=QUEUE_FIXTURES)['state'], 'Working')


class AntigravityQueue1525Tests(unittest.TestCase):
    ENTRY = {'id': '%agy', 'agent': 'antigravity', 'owner_pid': 4242, 'thread': 'agy-thread',
             'process_start': '1234', 'transcript': 'unused', 'writable': True}
    MESSAGE = 'Queued message number 16: reply with the word ok16.'

    def test_captured_queue_readings(self):
        expected = {
            'h20_queued14_w120': (True, True, (17, 18)),
            'h20_queued14_w50': (True, True, (17, 18)),
            'h20_queued15_w120': (True, True, (17, 18)),
            'h20_queued15_w50': (True, True, (17, 18)),
            'h20_queued16_w120': (None, None, (17, 18)),
            'h20_queued16_w50': (None, None, (17, 18)),
            'h20_queued17_w120': (None, None, (17, 18)),
            'h20_queued17_w50': (None, None, (17, 18)),
            'h20_queued18_w120': (None, None, (17, 18)),
            'h20_queued18_w50': (None, None, (17, 18)),
            'h20_queued24_w120': (None, None, (17, 18)),
            'h40_queued14_w120': (True, True, (27, 28)),
            'h40_queued14_w50': (True, True, (33, 34)),
            'h40_queued10_no_hint_w120': (None, None, None),
        }
        self.assertCountEqual([path.stem for path in QUEUE_FIXTURES.glob('*.ansi')], expected)
        for name, (working, stop, busy_box) in expected.items():
            screen = plain(capture(name, QUEUE_FIXTURES))
            with self.subTest(frame=name, reader='working'):
                self.assertIs(terminal.antigravity_screen_working(screen), working)
            with self.subTest(frame=name, reader='stop'):
                self.assertIs(terminal.antigravity_stop_state(screen), stop)
            with self.subTest(frame=name, reader='idle box'):
                self.assertIsNone(terminal.antigravity_input_box(screen.splitlines()))
            with self.subTest(frame=name, reader='busy box'):
                self.assertEqual(terminal.antigravity_input_box(screen.splitlines(), busy_ok=True), busy_box)

    def test_queue_under_an_unknown_row_is_unknown(self):
        # Review 1: a queue under a row that is not agy 1.5.25's status row must not read as idle.
        for name in ('h20_queued15_w50', 'h40_queued14_w120'):
            rows = plain(capture(name, QUEUE_FIXTURES)).splitlines()
            status = next(i for i, row in enumerate(rows) if terminal.AGY_STATUS_ROW.match(row))
            rows[status] = 'Thinking hard about it'
            screen = '\n'.join(rows)
            with self.subTest(frame=name):
                self.assertIsNone(terminal.antigravity_screen_working(screen))
                self.assertIsNone(terminal.antigravity_stop_state(screen))
                self.assertIsNone(terminal.antigravity_input_box(rows))
                self.assertIsNotNone(terminal.antigravity_input_box(rows, busy_ok=True))

    def test_clipped_tip_and_unverified_footers_refuse_input(self):
        screen = plain(capture('h40_queued14_w120', QUEUE_FIXTURES))
        tip = next(i for i, row in enumerate(screen.splitlines()) if row.startswith('└ Tip: '))
        rows = screen.splitlines()[tip:]
        self.assertIsNone(terminal.antigravity_screen_working('\n'.join(rows)))
        box = terminal.antigravity_input_box(rows, busy_ok=True)
        self.assertEqual(box, (16, 17))
        for footer in ('', '? for shortcuts', 'esc to cancel', '  Press up to edit queued messages disabled'):
            with self.subTest(footer=footer):
                self.assertIsNone(terminal.antigravity_input_box(rows[:18] + [footer], busy_ok=True))
        slash = rows[:18] + ['> /model', '  ↑/↓ Navigate · enter Select', 'esc to cancel']
        self.assertIsNone(terminal.antigravity_input_box(slash, busy_ok=True))
        tip_only = [rows[0], *rows[15:18], '? for shortcuts']
        self.assertIsNone(terminal.antigravity_screen_working('\n'.join(tip_only)))
        self.assertIsNone(terminal.antigravity_input_box(tip_only, busy_ok=True))

    def send(self, before, after, message, *, history_before=None, change_history=None, pane_root=False,
             idle_only=False):
        with TemporaryDirectory() as directory:
            history = Path(directory) / 'history.jsonl'
            if history_before is not None:
                history.write_bytes(history_before)
            enters = []

            def run(command, **_):
                if command[1] == 'send-keys':
                    enters.append(command[-1])
                    if change_history:
                        change_history(history)
                    return Mock()
                self.assertEqual(command[1], 'capture-pane')
                return Mock(stdout=after if enters else with_draft(plain(before), message))

            with (patch.object(terminal, 'verify'),
                  patch.object(terminal.time, 'sleep'),
                  patch.object(terminal.paths, 'ANTIGRAVITY', history.parent / 'other' if pane_root else history.parent),
                  patch.object(terminal.antigravity, 'live_entry', return_value=self.ENTRY) as live,
                  patch.object(terminal.antigravity, 'delivery_log', return_value=(None, -1, False))):
                entry = dict(self.ENTRY, agy_root=str(history.parent)) if pane_root else self.ENTRY
                try:
                    return terminal.antigravity_submit(entry, message, run, idle_only=idle_only)
                finally:
                    self.assertEqual(enters, [] if idle_only else ['Enter'])
                    self.assertTrue(live.call_args_list)
                    for call in live.call_args_list:
                        self.assertEqual(call.kwargs['root'], history.parent)

    def test_idle_only_submit_never_presses_enter_on_a_working_or_unverified_box(self):
        for frame in ('h20_queued14_w120', 'h20_queued16_w50'):
            with self.subTest(frame=frame):
                screen = capture(frame, QUEUE_FIXTURES)
                with self.assertRaises(terminal.DraftUnverified):
                    self.send(screen, screen, self.MESSAGE, idle_only=True)

    def test_queue_receipt_at_and_past_the_clip(self):
        for width in (120, 50):
            for number in (15, 16, 17, 18):
                with self.subTest(width=width, after=number):
                    before = capture(f'h20_queued{number - 1}_w{width}', QUEUE_FIXTURES)
                    after = capture(f'h20_queued{number}_w{width}', QUEUE_FIXTURES)
                    message = f'Queued message number {number}: reply with the word ok{number}.'
                    self.assertEqual(self.send(before, after, message), 'queued')

    def test_queue_receipt_refuses_a_changed_middle_row(self):
        for before_number in (14, 16):
            with self.subTest(before=before_number):
                before = capture(f'h20_queued{before_number}_w120', QUEUE_FIXTURES)
                after = plain(capture(f'h20_queued{before_number + 1}_w120', QUEUE_FIXTURES))
                after = after.replace('number 7: reply with the word ok7.\n', 'number 8: reply with the word ok8.\n')
                message = f'Queued message number {before_number + 1}: reply with the word ok{before_number + 1}.'
                with self.assertRaises(terminal.DeliveryUnknown):
                    self.send(before, after, message)

    def identical_queue(self):
        screen = plain(capture('h20_queued16_w120', QUEUE_FIXTURES))
        rows = screen.splitlines()
        rows[:15] = [f'▸ {self.MESSAGE}'] * 15
        return '\n'.join(rows)

    def history_line(self, *, thread='agy-thread', text=MESSAGE):
        return (json.dumps({'conversationId': thread, 'display': text}) + '\n').encode()

    def test_queue_receipt_checks_history_in_the_panes_root(self):
        screen = self.identical_queue()
        baseline = self.history_line(thread='other-thread')

        def append(path):
            with path.open('ab') as stream:
                stream.write(self.history_line())

        self.assertEqual(self.send(screen, screen, self.MESSAGE, history_before=baseline,
                                   change_history=append, pane_root=True), 'queued')

    def test_identical_clipped_rows_require_fresh_history(self):
        screen = self.identical_queue()
        line = self.history_line()
        baseline = self.history_line(thread='older-thread')

        def append(data):
            def write(path):
                with path.open('ab') as stream:
                    stream.write(data)
            return write

        def replace(path):
            replacement = path.with_suffix('.new')
            replacement.write_bytes(baseline + line)
            replacement.replace(path)

        self.assertEqual(self.send(screen, screen, self.MESSAGE, history_before=baseline,
                                   change_history=append(b'null\n' + line)), 'queued')
        for case, old, change in (
            ('missing file', None, append(line)),
            ('no new line', baseline, None),
            ('wrong thread', baseline, append(self.history_line(thread='other'))),
            ('wrong text', baseline, append(self.history_line(text='other'))),
            ('old matching line', line, append(baseline)),
            ('unterminated new line', baseline, append(line.rstrip(b'\n'))),
            ('offset inside an old line', b'{"unfinished":', append(line)),
            ('truncated file', baseline * 4, lambda path: path.write_bytes(line)),
            ('replaced file', baseline, replace),
            ('record beyond the read limit', baseline, append(b' ' * (1024 * 1024) + b'\n' + line)),
        ):
            with self.subTest(case=case), self.assertRaises(terminal.DeliveryUnknown):
                self.send(screen, screen, self.MESSAGE, history_before=old, change_history=change)


class AntigravityTaskAndSteps1529Tests(unittest.TestCase):
    def setUp(self):
        self.entry = {'id': '%agy29', 'agent': 'antigravity', 'thread': 'agy29-thread',
                      'process_start': '1234', 'transcript': 'unused', 'writable': True}
        self.run = Mock(side_effect=AssertionError('status must not touch tmux'))
        self.enterContext(patch.object(terminal, 'capture_notices'))
        self.enterContext(patch.object(terminal, '_attention_seen', {}))
        self.enterContext(patch.object(terminal.prompt_actions, 'ledger'))
        self.enterContext(patch.object(terminal.prompt_actions, 'metadata',
                                       side_effect=AssertionError('status must not read pane metadata')))

    def test_captured_1529_screens_readers_and_attention(self):
        expected = {
            'idle_1_task_120': ((16, 17), (16, 17), False, False, 'Idle', None),
            'idle_1_task_50': ((23, 24), (23, 24), False, False, 'Idle', None),
            'idle_1_task_draft_120': ((16, 17), (16, 17), False, False, 'Idle', None),
            'idle_1_long_task_120': ((27, 28), (27, 28), False, False, 'Idle', None),
            'idle_1_long_task_50': ((27, 28), (27, 28), False, False, 'Idle', None),
            'idle_3_tasks_120': ((23, 24), (23, 24), False, False, 'Idle', None),
            'idle_3_tasks_50': ((25, 26), (25, 26), False, False, 'Idle', None),
            'idle_5_tasks_120': ((18, 19), (18, 19), False, False, 'Idle', None),
            'busy_no_tasks_120': (None, (12, 13), True, True, 'Working', None),
            'busy_no_tasks_50': (None, (19, 20), True, True, 'Working', None),
            'busy_steps_no_tasks_120': (None, (21, 22), True, True, 'Working', None),
            'busy_steps_no_tasks_50': (None, (29, 30), True, True, 'Working', None),
            'busy_steps_queued_120': (None, (22, 23), True, True, 'Working', None),
            'busy_steps_queued_50': (None, (29, 30), True, True, 'Working', None),
            'busy_turn_with_tasks_120': (None, (25, 26), True, True, 'Working', None),
            'busy_turn_with_tasks_50': (None, (25, 26), True, True, 'Working', None),
            'busy_3_tasks_120': (None, (25, 26), True, True, 'Working', None),
            'busy_3_tasks_50': (None, (25, 26), True, True, 'Working', None),
            'busy_10steps_5tasks_120': (None, (24, 25), True, True, 'Working', None),
            'busy_queued_with_tasks_120': (None, (25, 26), True, True, 'Working', None),
            'busy_queued_with_tasks_50': (None, (25, 26), True, True, 'Working', None),
            'overlay_tasks_120': (None, None, None, None, 'Idle', 'panel'),
            'overlay_tasks_50': (None, None, None, None, 'Input needed', 'prompt'),
            'permission_120': (None, None, None, None, 'Approval', None),
            'permission_50': (None, None, None, None, 'Approval', None),
        }
        paths = sorted(TASK_1529_FIXTURES.glob('*.ansi'))
        self.assertCountEqual([path.stem for path in paths], expected.keys())
        for path in paths:
            with self.subTest(frame=path.name):
                box, busy_box, working, stop_state, state, attention_reason = expected[path.stem]
                raw = path.read_text(encoding='utf-8')
                screen = plain(raw)
                rows = screen.splitlines()
                self.assertEqual(terminal.antigravity_input_box(rows), box)
                self.assertEqual(terminal.antigravity_input_box(rows, busy_ok=True), busy_box)
                self.assertIs(terminal.antigravity_screen_working(screen), working)
                self.assertIs(terminal.antigravity_stop_state(screen), stop_state)
                now = [100.0]
                with own_time(terminal, monotonic=lambda: now[0]), patch.object(terminal, 'current_report', return_value={}):
                    terminal._attention_seen.clear()
                    terminal._live_status(self.entry, self.run, raw)
                    now[0] += terminal.ATTENTION_DELAY + 1
                    status = terminal._live_status(self.entry, self.run, raw)
                self.assertEqual(status['state'], state)
                if state == 'Approval':
                    self.assertTrue(status['approval']['actionable'])
                    # No transcript confirms the command here, so only No is offered (B1382).
                    self.assertEqual(status['approval']['answers'], {'approve': None, 'reject': 4})
                elif attention_reason is None:
                    self.assertIsNone(status.get('attention'))
                    self.assertIsNone(status.get('approval'))
                else:
                    self.assertEqual(status['attention']['reason'], attention_reason)
                if path.stem == 'overlay_tasks_120':
                    self.assertEqual(terminal.antigravity_panel([r.rstrip() for r in rows]),
                                     {'name': 'tasks', 'keys': ('Up', 'Down', 'Left', 'Right', 'Enter')})

    def test_captured_steps_checklist_layout_reads_as_working_and_refuses_uncaptured_indent(self):
        rule = '─' * 68
        screen = '\n'.join([
            '● Running (python3 probe.py) (ctrl+o to expand)',
            '⣿  1/5 steps · Running command... 16s',
            '  ⎿  ✓ Create worktree and inspect existing code',
            '     ● Capture agy 1.5.28 commands and live behavior',
            '     ○ Add command fixtures, data, and UI/server routing',
            '     ○ Add unit tests and verify live behavior',
            '     ○ Run UI checks, screenshots, commit, and write NOTES.md',
            rule,
            '> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)',
            rule,
            'esc to cancel                            auto · Gemini 4 Neon · high',
        ])
        rows = screen.splitlines()
        self.assertIsNone(terminal.antigravity_input_box(rows))
        self.assertEqual(terminal.antigravity_input_box(rows, busy_ok=True), (8, 9))
        self.assertIs(terminal.antigravity_screen_working(screen), True)
        self.assertIs(terminal.antigravity_stop_state(screen), True)
        self.assertFalse(terminal._has_input_hint(rows, 'antigravity'))
        now = [100.0]
        with own_time(terminal, monotonic=lambda: now[0]), patch.object(terminal, 'current_report', return_value={}):
            terminal._attention_seen.clear()
            terminal._live_status(self.entry, self.run, screen)
            now[0] += terminal.ATTENTION_DELAY + 1
            status = terminal._live_status(self.entry, self.run, screen)
        self.assertEqual(status, {'state': 'Working', 'approval': None})

        # Uncaptured 3-space spinner or column-0 "└" checklist layout must be refused.
        for label, bad_screen in (
            ('three-space spinner', screen.replace('⣿  1/5', '⣿   1/5', 1)),
            ('col-0 box drawing header', screen.replace('  ⎿  ✓', '└ ✓', 1).replace('\n     ', '\n  ')),
        ):
            with self.subTest(case=label):
                bad_rows = bad_screen.splitlines()
                self.assertIs(terminal.antigravity_screen_working(bad_screen), False)
                self.assertIsNone(terminal.antigravity_stop_state(bad_screen))
                self.assertIsNone(terminal.antigravity_input_box(bad_rows, busy_ok=True))

    def test_unknown_task_and_step_rows_are_refused(self):
        # Orphan "  ↓ 2 more" without task rows above it must be refused.
        rows = plain(capture('idle_5_tasks_120', TASK_1529_FIXTURES)).rstrip().splitlines()
        orphan_more = [row for row in rows if not terminal.AGY_TASK_ROW.match(row)]
        self.assertIsNone(terminal.antigravity_input_box(orphan_more))
        self.assertIsNone(terminal.antigravity_input_box(orphan_more, busy_ok=True))

        # Unknown row inside the task block must be refused.
        bad_task = list(rows)
        task_i = next(i for i, row in enumerate(bad_task) if terminal.AGY_TASK_ROW.match(row))
        bad_task[task_i] = '  ● [bad] unknown task row'
        self.assertIsNone(terminal.antigravity_input_box(bad_task))
        self.assertIsNone(terminal.antigravity_input_box(bad_task, busy_ok=True))

        # Unknown row inside a busy steps block must refuse busy composer & stop state.
        busy_rows = plain(capture('busy_10steps_5tasks_120', TASK_1529_FIXTURES)).rstrip().splitlines()
        step_i = next(i for i, row in enumerate(busy_rows) if row.startswith('     ● '))
        bad_step = busy_rows[:step_i] + ['     ? unexpected step marker'] + busy_rows[step_i + 1:]
        self.assertIs(terminal.antigravity_screen_working('\n'.join(bad_step)), False)
        self.assertIsNone(terminal.antigravity_stop_state('\n'.join(bad_step)))
        self.assertIsNone(terminal.antigravity_input_box(bad_step, busy_ok=True))

        # Orphan "     ⋮ 4 more" without a steps header must refuse.
        head_i = next(i for i, row in enumerate(busy_rows) if row.startswith('  ⎿  '))
        no_head = busy_rows[:head_i] + busy_rows[head_i + 1:]
        self.assertIs(terminal.antigravity_screen_working('\n'.join(no_head)), False)
        self.assertIsNone(terminal.antigravity_stop_state('\n'.join(no_head)))
        self.assertIsNone(terminal.antigravity_input_box(no_head, busy_ok=True))

        # Steps header clipped at row 0 (spinner scrolled off top) must read as unknown, not idle or working.
        clipped = busy_rows[head_i:]
        self.assertIsNone(terminal.antigravity_screen_working('\n'.join(clipped)))
        self.assertIsNone(terminal.antigravity_stop_state('\n'.join(clipped)))
        self.assertIsNone(terminal.antigravity_input_box(clipped, busy_ok=True))

        # Idle chat bullets ending right above the composer stay Idle (not Working or Unknown).
        idle_rows = plain(capture('idle_1_task_120', TASK_1529_FIXTURES)).rstrip().splitlines()
        top_rule = idle_rows.index('─' * 120)
        bullet_idle = idle_rows[:top_rule] + ['  ● bullet in assistant reply', '  ○ second bullet'] + idle_rows[top_rule:]
        self.assertIs(terminal.antigravity_screen_working('\n'.join(bullet_idle)), False)
        self.assertIs(terminal.antigravity_stop_state('\n'.join(bullet_idle)), False)
        self.assertIsNotNone(terminal.antigravity_input_box(bullet_idle))

    def test_read_only_draft_handles_empty_and_nonempty_composers_with_tasks(self):
        for name in ('idle_1_task_120', 'idle_1_task_50', 'idle_1_long_task_120',
                     'idle_1_long_task_50', 'idle_3_tasks_120', 'idle_3_tasks_50', 'idle_5_tasks_120'):
            with self.subTest(frame=name):
                styled = capture(name, TASK_1529_FIXTURES)
                self.assertEqual(terminal._captured_draft(self.entry, Mock(), styled, read_only=True), [])
        draft_styled = capture('idle_1_task_draft_120', TASK_1529_FIXTURES)
        self.assertEqual(terminal._captured_draft(self.entry, Mock(), draft_styled, read_only=True),
                         ['draft while task runs'])

    def test_agy_version_from_status_report_and_screen_changed_messages(self):
        import antigravity
        import antigravity_status
        import model_picker
        import paths as server_paths

        self.assertEqual(terminal.AGY_CHECKED_VERSION, '1.6.4')
        self.assertIn('Antigravity CLI 1.6.4', terminal.AGY_SCREEN_CHANGED)
        self.assertEqual(terminal.agy_screen_changed({'agent': 'antigravity'}), terminal.AGY_SCREEN_CHANGED)

        with TemporaryDirectory() as folder:
            root = Path(folder)
            with (patch.object(server_paths, 'CACHE', root),
                  patch.object(antigravity, 'CACHE', root / 'antigravity'),
                  patch.object(antigravity.procinfo, 'start_ms', return_value=0)):
                antigravity_status.capture({'conversation_id': self.entry['thread'], 'version': '1.6.4',
                                            'agent_state': 'idle'})
                self.assertEqual(terminal._agent_version(self.entry), '1.6.4')
                same_detail = terminal.agy_screen_changed(self.entry)
                self.assertEqual(same_detail, ' Tether does not recognize this Antigravity CLI 1.6.4 screen.')
                self.assertTrue(terminal.agy_unverified_box(self.entry).endswith(same_detail))

                antigravity_status.capture({'conversation_id': self.entry['thread'], 'version': '1.5.30',
                                            'agent_state': 'idle'})
                self.assertEqual(terminal._agent_version(self.entry), '1.5.30')
                detail = terminal.agy_screen_changed(self.entry)
                self.assertEqual(
                    detail,
                    ' Antigravity CLI 1.5.30 may have changed the screen. Tether recognizes Antigravity CLI 1.6.4.',
                )
                self.assertTrue(terminal.agy_unverified_box(self.entry).endswith(detail))
                self.assertTrue(str(terminal.AntigravityStopRefused(None, self.entry)).endswith(detail))
                self.assertEqual(model_picker._agy_screen_detail(self.entry), detail)

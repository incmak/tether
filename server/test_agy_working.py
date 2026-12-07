import unittest_isolated  # noqa: F401
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import terminal_input as terminal
from prompt_actions import plain


FIXTURES = Path(__file__).parent / 'fixtures' / 'antigravity_1.5.22_working'
BUSY_FIXTURES = FIXTURES.with_name('antigravity_1.5.25_busy')
TASK_FIXTURES = FIXTURES.with_name('antigravity_1.5.25_tasks')
QUEUE_FIXTURES = FIXTURES.with_name('antigravity_1.5.25_queue')
VERTEX_FIXTURES = FIXTURES.with_name('antigravity_1.5.25_vertex')


def capture(name, folder=FIXTURES):
    return (folder / (name + '.ansi')).read_text(encoding='utf-8')


def fixture_rows(name):
    return plain(capture(name)).rstrip().splitlines()


class AntigravityScreenWorkingTests(unittest.TestCase):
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
            'busy_before_send': (11, 12),
            'busy_draft': (12, 13),
            'busy_narrow50': (19, 20),
            'queued': (13, 14),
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
                return Mock(stdout=after if enters else plain(before))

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

    def test_idle_only_submit_clears_only_the_matching_paste(self):
        message = 'Tether watch text.'
        for frame, folder in (('busy_draft', BUSY_FIXTURES), ('h20_queued16_w50', QUEUE_FIXTURES)):
            screen = plain(capture(frame, folder)).splitlines()
            start, _ = terminal.antigravity_input_box(screen, busy_ok=True)
            for draft in (message, f'{message} An edit.', f' {message}'):
                with self.subTest(frame=frame, draft=draft):
                    rows = list(screen)
                    rows[start] = f'> {draft}'
                    keys = []

                    def run(command, **_):
                        if command[1] == 'send-keys':
                            keys.append(command[-1])
                            if keys[-1] == 'C-u':
                                rows[start] = '>'
                            return Mock()
                        self.assertEqual(command[1], 'capture-pane')
                        return Mock(stdout='\n'.join(rows))

                    with (patch.object(terminal, 'verify'), patch.object(terminal.time, 'sleep'),
                          patch.object(terminal.antigravity, 'live_entry', return_value=self.ENTRY),
                          patch.object(terminal.antigravity, 'delivery_log', return_value=(None, -1, False))):
                        with self.assertRaises(terminal.DraftUnverified):
                            terminal.antigravity_submit(self.ENTRY, message, run, idle_only=True)
                    self.assertEqual(keys, ['C-e', 'C-u'] if draft == message else [])

    def test_idle_only_submit_clears_a_verified_wrapped_paste(self):
        rows = plain(capture('h20_queued16_w50', QUEUE_FIXTURES)).splitlines()
        start, _ = terminal.antigravity_input_box(rows, busy_ok=True)
        first = 'Do not use tools. Write a long essay of about'
        second = '1500 words about the history of rivers and'
        third = 'towns. Write it all in your reply.'
        message = ' '.join((first, second, third))
        rows[start:start + 1] = [f'> {first}', f'  {second}', f'  {third}']
        keys = []

        def run(command, **_):
            if command[1] == 'send-keys':
                keys.append(command[-1])
                if keys[-1] == 'C-u':
                    rows[start:start + 3] = ['>']
                return Mock()
            self.assertEqual(command[1], 'capture-pane')
            return Mock(stdout='\n'.join(rows))

        with (patch.object(terminal, 'verify'), patch.object(terminal.time, 'sleep'),
              patch.object(terminal.antigravity, 'live_entry', return_value=self.ENTRY),
              patch.object(terminal.antigravity, 'delivery_log', return_value=(None, -1, False))):
            with self.assertRaises(terminal.DraftUnverified):
                terminal.antigravity_submit(self.ENTRY, message, run, idle_only=True)
        self.assertEqual(keys, ['C-e', 'C-u'])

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

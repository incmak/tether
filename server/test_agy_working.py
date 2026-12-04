import unittest_isolated  # noqa: F401
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import terminal_input as terminal
from prompt_actions import plain


FIXTURES = Path(__file__).parent / 'fixtures' / 'antigravity_1.5.22_working'


def capture(name):
    return (FIXTURES / (name + '.ansi')).read_text(encoding='utf-8')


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

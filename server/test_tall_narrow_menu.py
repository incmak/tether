"""Numbered menu cursors above the screen's last 30 rows."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import terminal_input as terminal


FIXTURES = Path(__file__).parent / 'fixtures'
BASH_16 = 'claude_2.1.332_narrow_menus/bash-16.ansi'
BASH_14 = 'claude_2.1.337_narrow_menus/bash-14.ansi'
MODEL_9 = 'codex_0.172.0_narrow_menus/model-9.ansi'


class TallNarrowMenuTests(unittest.TestCase):
    def test_captured_menus_keep_the_cursor_and_question(self):
        for path, question, cursor_text, item_count in (
            (BASH_16, 'Do you want to proceed?', '1. Yes', 4),
            (BASH_14, 'Do you want to proceed?', '1. Yes', 4),
            (MODEL_9, 'Selec t Model and Effor t', '1. GPT-', 8),
        ):
            with self.subTest(capture=path):
                agent, version, _ = path.split('_', 2)
                entry = {'id': '%test', 'agent': agent, 'agent_version': version}
                raw = (FIXTURES / path).read_text(encoding='utf-8')
                plain = terminal.prompt_actions.plain(raw)
                lines = plain.rstrip().splitlines()
                self.assertFalse(any(terminal.CURSOR_ITEM.match(line) for line in lines[-30:]))
                self.assertTrue(terminal.menu_open(agent, lines))
                with patch.dict(terminal._attention_seen, clear=True):
                    terminal.attention(entry, plain, False, now=0, styled_screen=raw)
                    found = terminal.attention(entry, plain, False, now=4, styled_screen=raw)
                self.assertIsNotNone(found)
                self.assertEqual(found['reason'], 'menu')
                self.assertIn(cursor_text, found['text'])
                if path == BASH_16:
                    # The existing rule-line path includes the command before the question.
                    self.assertTrue(found['question'].endswith(question))
                else:
                    self.assertEqual(found['question'], question)

                run = Mock()
                with patch.object(terminal, 'capture', return_value=raw) as capture:
                    picker = terminal.read_picker(entry, run)
                capture.assert_called_once_with(entry, run, styled=True)
                self.assertIsNotNone(picker)
                self.assertEqual(len(picker['items']), item_count)
                self.assertEqual([item['id'] for item in picker['items'] if item['selected']], [1])
                self.assertIsNone(terminal.verified_numbered_menu(entry, raw))

    def test_question_preview_card_starts_at_its_options(self):
        # Claude 2.1.334 question with a preview box: the cursor row is 2 rows above the tail. The preview rows sit
        # right of the option labels, so they belong to the menu, and the card starts at the options.
        raw = (FIXTURES / 'claude_2.1.334_ask_preview/long-120.ansi').read_text(encoding='utf-8')
        plain = terminal.prompt_actions.plain(raw)
        lines = plain.rstrip().splitlines()
        self.assertFalse(any(terminal.CURSOR_ITEM.match(line) for line in lines[-30:]))
        self.assertTrue(terminal.menu_open('claude', lines))
        entry = {'id': '%test', 'agent': 'claude', 'agent_version': '2.1.334'}
        with patch.dict(terminal._attention_seen, clear=True):
            terminal.attention(entry, plain, False, now=0, styled_screen=raw)
            found = terminal.attention(entry, plain, False, now=4, styled_screen=raw)
        self.assertEqual(found['reason'], 'menu')
        self.assertTrue(found['text'].startswith('❯ 1. Tall'))
        self.assertIn('  2. Short', found['text'])

    def test_claude_panel_close_keeps_captured_permission_menus_open(self):
        entry = {'id': '%test', 'agent': 'claude'}
        for path in (BASH_16, BASH_14):
            with self.subTest(capture=path):
                raw = (FIXTURES / path).read_text(encoding='utf-8')
                run = Mock()
                with patch.object(terminal, 'capture', return_value=terminal.prompt_actions.plain(raw)), \
                        patch.object(terminal.time, 'sleep'):
                    self.assertFalse(terminal.close_info_panel(entry, run))
                run.assert_not_called()

    def test_fixtures_with_cursor_in_tail_or_absent_keep_the_old_result(self):
        checked = 0
        for path in sorted(FIXTURES.rglob('*.ansi')):
            agent = path.relative_to(FIXTURES).parts[0].partition('_')[0]
            if agent not in ('claude', 'codex', 'antigravity'):
                continue
            raw = path.read_text(encoding='utf-8')
            lines = terminal.prompt_actions.plain(raw).rstrip().splitlines()
            cursor = next((i for i in reversed(range(len(lines))) if terminal.CURSOR_ITEM.match(lines[i])), -1)
            if 0 <= cursor < len(lines) - 30:
                continue
            with self.subTest(capture=path.relative_to(FIXTURES)):
                tail = lines[-30:]
                old = (sum(1 for line in tail if terminal.NUMBERED_ITEM.match(line)) >= 2
                       and terminal.cursor_in_menu(tail, terminal.PROMPT_MARKERS.get(agent))
                       and not (agent == 'claude' and terminal.claude_input_box(lines, cursor)))
                self.assertEqual(terminal.menu_window(lines), tail)
                self.assertEqual(terminal.menu_open(agent, lines), old)
                checked += 1
        self.assertGreater(checked, 0)

    def test_stale_numbered_rows_do_not_extend_the_window(self):
        for lower_rows in (
            ['● Done'] + ['  Chat history'] * 30 + ['❯ Draft'],
            ['  Usage panel'] + ['      Panel details'] * 30 + [' Esc to cancel'],
        ):
            with self.subTest(first_non_option=lower_rows[0]):
                lines = ['❯ 1. First', '  2. Second'] + lower_rows
                self.assertEqual(terminal.menu_window(lines), lines[-30:])
                self.assertFalse(terminal.menu_open('claude', lines))

    def test_interrupted_option_rows_do_not_extend_the_window(self):
        raw = (FIXTURES / BASH_16).read_text(encoding='utf-8')
        lines = terminal.prompt_actions.plain(raw).rstrip().splitlines()
        after_cursor = next(i for i, line in enumerate(lines) if terminal.CURSOR_ITEM.match(line)) + 1
        for boundary in ('', '          ', '● Done', '      ─────', '      ❯ Draft'):
            with self.subTest(boundary=boundary):
                changed = lines[:after_cursor] + [boundary] + lines[after_cursor:]
                self.assertEqual(terminal.menu_window(changed), changed[-30:])
                self.assertFalse(terminal.menu_open('claude', changed))

    def test_window_uses_the_label_columns_and_search_limit(self):
        options = ['   1. First', '      wrapped', ' ❯ 2. Second', '  3. Third'] + ['     wrapped'] * 30
        lines = ['Question?', '', '      indented note'] + options
        self.assertEqual(terminal.menu_window(lines), options)
        self.assertEqual(terminal.menu_window(lines, limit=31), lines[-30:])

    def test_antigravity_panel_close_keeps_a_tall_menu_open(self):
        entry = {'id': '%test', 'agent': 'antigravity'}
        # Derived Antigravity menu with a panel-like hint below its wrapped options.
        lines = ['> 1. First', '  2. Second'] + ['     wrapped'] * 30 + ['', ' esc Close']
        run = Mock()
        with patch.object(terminal, 'capture', side_effect=['\n'.join(lines), '']), \
                patch.object(terminal.time, 'sleep'):
            terminal.close_agy_panel(entry, run)
        run.assert_not_called()

    def test_antigravity_panel_close_ignores_a_cursor_above_chat(self):
        entry = {'id': '%test', 'agent': 'antigravity'}
        raw = (FIXTURES / 'antigravity_1.5.22_working/overlay_help.ansi').read_text(encoding='utf-8')
        # Use the captured help panel below its original input box.
        panel = terminal.prompt_actions.plain(raw).splitlines()[10:]
        screen = '\n'.join(['> 1. Old message', '● Done', *panel])
        run = Mock()
        with patch.object(terminal, 'capture', side_effect=[screen, '']), patch.object(terminal.time, 'sleep'):
            terminal.close_agy_panel(entry, run)
        run.assert_called_once_with([terminal.paths.TMUX, 'send-keys', '-t', '%test', 'Escape'],
                                    check=True, capture_output=True, timeout=5)

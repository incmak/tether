"""Numbered menu cursors above the screen's last 30 rows."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from pathlib import Path
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import terminal_input as terminal


FIXTURES = Path(__file__).parent / 'fixtures'
BASH_16 = 'claude_2.1.332_narrow_menus/bash-16.ansi'
BASH_14 = 'claude_2.1.337_narrow_menus/bash-14.ansi'
MODEL_9 = 'codex_0.172.0_narrow_menus/model-9.ansi'


class TallNarrowMenuTests(unittest.TestCase):
    def test_captured_menus_keep_the_cursor_and_question(self):
        # Codex wraps the title and model names at 9 columns; the rows join with spaces, as menus that fit the tail do.
        claude_items = lambda path_detail: [('Yes', ''), ('Yes, and', path_detail), ('Yes, and',
                                            'switch to auto mode · auto mode handles these prompts for you'), ('No', '')]
        bash_14 = claude_items('always allow access to /tmp /claude -1000/s /000000 000000/ scratch pad/b60 1cap from '
                               'this project')
        bash_14[1:3] = [('Yes,', 'and ' + bash_14[1][1]), ('Yes,', 'and ' + bash_14[2][1])]
        for path, question, cursor_text, items in (
            (BASH_16, 'Do you want to proceed?', '1. Yes', claude_items(
                'always allow access to /tmp/cla ude-1000/ -home-use r-workspa ces/00000 000-0000- 0000-0000 '
                '-00000000 0000/scra tchpad/b4 62/proj from this project')),
            # The clipped footer "Esc to canc…" ends the options: it is not the detail of "No".
            (BASH_14, 'Do you want to proceed?', '1. Yes', bash_14),
            (MODEL_9, 'Selec t Model and Effor t', '1. GPT-', [
                ('GPT-', '6.2- Sol (cur rent )'), ('GPT-', '6.2- Astr a'), ('GPT-', '6.1 Terr a'), ('GPT-', '6.1- Sol'),
                ('GPT-', '6- Astr a'), ('GPT-', '6- Sol'), ('GPT-', '6- Luna'), ('GPT-', '5.6- Luna')]),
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
                self.assertEqual([(item['text'], item['detail']) for item in picker['items']], items)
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
        # bash-16, long-120 and model-24 (a live /model picker at 24 columns whose "● High effort" row reads as
        # chat): origin/main sent Escape into each. bash-14: approval() already guards it.
        for path in (BASH_16, BASH_14, 'claude_2.1.334_ask_preview/long-120.ansi',
                     'claude_2.1.337_narrow_menus/model-24.ansi'):
            with self.subTest(capture=path):
                raw = (FIXTURES / path).read_text(encoding='utf-8')
                self.assertFalse(self.escape(entry, terminal.prompt_actions.plain(raw)))
        # Derived (review 1 of 6bf2c28d): the model-31 /model picker wrapped for a 28-column pane, with the effort
        # row of Claude 2.1.336 ("● High effort"), which reads as a chat line. The cursor row is above the tail.
        model = (FIXTURES / 'claude_2.1.332_narrow_menus/model-31.ansi').read_text(encoding='utf-8')
        rows = terminal.prompt_actions.plain(model).rstrip().splitlines()[:23]
        for number, (name, description) in enumerate((
                ('Default (…', 'Opus 5.5'), ('Opus 5.5 ✔', 'For complex work and everyday tasks'),
                ('Fable 5.2', 'For your toughest challenges'), ('Sonnet 5.5', 'Most efficient for simpler tasks'),
                ('Haiku 5.5', 'Fastest for quick answers')), 1):
            words = [description[i:i + 6] for i in range(0, len(description), 6)]
            rows.append(f"  {'❯' if number == 1 else ' '} {number}.  {name:<10}  {words[0]}")
            rows += [' ' * 20 + word for word in words[1:]]
        rows += ['    ▸   More mode…', '', '', '  ● High effort ←/→ to', '  adjust', '',
                 '  s to use this session', '  only · Enter to save ·', '  Esc to cancel']
        self.assertFalse(any(terminal.CURSOR_ITEM.match(line) for line in rows[-30:]))
        self.assertFalse(terminal.cursor_in_menu(rows, '❯'))
        self.assertFalse(self.escape(entry, '\n'.join(rows)))

    def escape(self, entry, screen):
        run = Mock()
        close = terminal.close_info_panel if entry['agent'] == 'claude' else terminal.close_agy_panel
        with patch.object(terminal, 'capture', side_effect=[screen, '']), patch.object(terminal.time, 'sleep'):
            close(entry, run)
        return any('Escape' in call.args[0] for call in run.call_args_list)

    def test_panel_close_never_presses_escape_with_a_numbered_cursor_on_screen(self):
        # Every captured Claude and Antigravity frame: Escape only where no numbered cursor row shows anywhere.
        closed = refused = 0
        for path in sorted(FIXTURES.rglob('*')):
            agent = path.relative_to(FIXTURES).parts[0].partition('_')[0]
            if path.suffix not in ('.ansi', '.txt') or agent not in ('claude', 'antigravity'):
                continue
            screen = terminal.prompt_actions.plain(path.read_text(encoding='utf-8'))
            cursor = any(terminal.CURSOR_ITEM.match(line) for line in screen.splitlines())
            with self.subTest(capture=path.relative_to(FIXTURES)):
                escaped = self.escape({'id': '%test', 'agent': agent}, screen)
                self.assertFalse(cursor and escaped)
                closed += escaped
                refused += cursor
        self.assertGreater(closed, 20)
        self.assertGreater(refused, 20)

    def test_tall_menu_cursor_moves_one_row_per_key(self):
        raw = (FIXTURES / BASH_16).read_text(encoding='utf-8')
        rows = terminal.prompt_actions.plain(raw).rstrip().splitlines()
        options = [i for i, line in enumerate(rows) if terminal.NUMBERED_ITEM.match(line)]
        state = {'cursor': 0, 'keys': []}

        def run(args, **_):
            if 'send-keys' in args:
                state['keys'].append(args[-1])
                step = {'Down': 1, 'Up': -1}.get(args[-1], 0)
                state['cursor'] = max(0, min(len(options) - 1, state['cursor'] + step))
            frame = list(rows)
            for number, index in enumerate(options):
                frame[index] = (' ❯ ' if number == state['cursor'] else '   ') + frame[index][3:]
            return SimpleNamespace(stdout='\n'.join(frame) + '\n')

        entry = {'id': '%test', 'agent': 'claude'}
        picker = terminal.read_picker(entry, run)
        labels = [terminal.picker_row_key(item) for item in picker['items']]
        heading = terminal.picker_heading(picker)
        with patch.object(terminal, 'verify'):
            # Down on the last row asks for rows past the screen: each move shows before the next key.
            terminal.picker_choose(entry, 3, labels, then='Down', heading=heading, run=run, sleep=lambda _: None)
            self.assertEqual(state['keys'], ['Down'] * 4)
            terminal.picker_choose(entry, 0, labels, then='Up', heading=heading, run=run, sleep=lambda _: None)
        self.assertEqual(state['keys'], ['Down'] * 4 + ['Up'] * 4)
        with patch.object(terminal, 'verify'), self.assertRaises(ValueError):
            terminal.picker_choose(entry, 1, labels, then='Enter', heading=heading, run=run, sleep=lambda _: None)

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

    def test_feedback_waits_while_a_question_with_numbered_prose_above_is_open(self):
        # Review 2 of 730decf5: on these frames the first numbered row is chat prose ("1. Send the task ..."). The
        # clipped-footer rule must not end the menu there, or the post-answer check reads no question and goes on.
        from test_plan_review import SCREEN
        for name in ('claude_2.1.335_ask_free/cursor1-120.ansi', 'claude_2.1.335_ask_free/freerow-empty-120.ansi',
                     'claude_2.1.335_ask_free/freerow-text-120.ansi', 'claude_2.1.335_ask_gutter/plain1-120.ansi'):
            with self.subTest(capture=name):
                question = terminal.prompt_actions.plain((FIXTURES / name).read_text(encoding='utf-8'))
                self.assertIsNotNone(terminal.menu_question(question.splitlines()[-30:]))
                approval = SCREEN.replace('❯ 1.', '  1.').replace('  3.', '❯ 3.')
                keys = []

                def run(args, **_):
                    if 'send-keys' in args:
                        keys.append(args[-1])
                    return SimpleNamespace(stdout=question if 'Enter' in keys else approval, returncode=0)

                entry = {'id': '%test', 'agent': 'claude', 'owner_pid': 1, 'writable': True}
                identifier = terminal.live_status(entry, run)['approval']['id']
                clock = iter(range(1000))
                with patch.object(terminal, 'verify'), patch.object(terminal, 'empty_prompt') as empty, \
                        patch.object(terminal, 'submit') as submit, \
                        patch.object(terminal.time, 'monotonic', side_effect=lambda: next(clock)), \
                        patch.object(terminal.time, 'sleep'), self.assertRaises(RuntimeError):
                    terminal.respond_approval(entry, identifier, choice=3, feedback='Change it', run=run)
                self.assertEqual(keys, ['Enter'])
                empty.assert_not_called()
                submit.assert_not_called()

    def test_wrapped_option_row_that_starts_with_a_dot_stays_in_the_menu(self):
        # Derived: a wrapped option row can start with "·" ("mode · auto" wraps there). At the label column it is
        # option text, as cursor_in_menu reads it.
        raw = (FIXTURES / BASH_16).read_text(encoding='utf-8')
        lines = terminal.prompt_actions.plain(raw).rstrip().splitlines()
        after_cursor = next(i for i, line in enumerate(lines) if terminal.CURSOR_ITEM.match(line)) + 1
        changed = lines[:after_cursor] + ['      · auto mode'] + lines[after_cursor:]
        self.assertEqual(terminal.menu_window(changed)[0], ' ❯ 1. Yes')
        self.assertTrue(terminal.menu_open('claude', changed))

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

    def test_antigravity_panel_close_refuses_an_old_cursor_row_above_chat(self):
        entry = {'id': '%test', 'agent': 'antigravity'}
        raw = (FIXTURES / 'antigravity_1.5.22_working/overlay_help.ansi').read_text(encoding='utf-8')
        # Use the captured help panel below its original input box.
        panel = terminal.prompt_actions.plain(raw).splitlines()[10:]
        screen = '\n'.join(['> 1. Old message', '● Done', *panel])
        run = Mock()
        with patch.object(terminal, 'capture', side_effect=[screen, '']), patch.object(terminal.time, 'sleep'):
            terminal.close_agy_panel(entry, run)
        # Rows that look like chat do not prove a menu is closed (Claude's "● High effort" row), so refuse.
        run.assert_not_called()
        # The same panel without the numbered row still closes.
        run = Mock()
        with patch.object(terminal, 'capture', side_effect=['\n'.join(['● Done', *panel]), '']), \
                patch.object(terminal.time, 'sleep'):
            terminal.close_agy_panel(entry, run)
        run.assert_called_once_with([terminal.paths.TMUX, 'send-keys', '-t', '%test', 'Escape'],
                                    check=True, capture_output=True, timeout=5)

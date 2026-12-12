"""Source-derived ANSI frames, not authenticated runtime captures.

Codex rust-v0.166.0: bottom_pane/{list_selection_view,multi_select_picker,
request_user_input/render}. Claude 2.1.318: question tabs at byte 318751843,
question renderer at 318764000, checkbox glyph table at 289538072.
Claude resume renderer at 324513007; qE filter at 301747028 (⌕ prefix).
Fixtures use public dummy labels. Every width is a physical terminal layout.
"""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest
from unittest.mock import Mock, patch

import agents
import antigravity
import choice_state
import terminal_input as terminal
from own_time import own_time


def styled(text, code='1;7'):
    return f'\x1b[{code}m{text}\x1b[0m'


def frame(width, rows, hint='enter select · esc back', header=None):
    header = header or [styled('Choices', '1'), '']
    footer = [styled(line, '2') for line in textwrap.wrap(hint, width - 2)]
    result = '\n'.join(header + rows + [''] + footer) + '\n'
    assert all(len(terminal.ANSI_SGR.sub('', row)) <= width for row in result.splitlines())
    return result


class ChoiceStateTests(unittest.TestCase):
    def setUp(self):
        terminal._attention_seen.clear()

    def attention(self, screen, agent):
        entry = {'id': '%choices', 'agent': agent}
        plain = terminal.ANSI_SGR.sub('', screen)
        terminal.attention(entry, plain, False, now=0, styled_screen=screen)
        return terminal.attention(entry, plain, False, now=4, styled_screen=screen)

    def test_codex_single_picker_and_dispatch_at_each_width(self):
        for width in (23, 40, 80):
            with self.subTest(width=width):
                terminal._attention_seen.clear()
                screen = frame(width, ['  Alpha', styled('› Beta'), '  Gamma'])
                result = choice_state.parse(screen, 'codex')
                self.assertEqual(result['selection'], 'single')
                self.assertEqual(result['focus'], 1)
                self.assertEqual([i['text'] for i in result['items']], ['Alpha', 'Beta', 'Gamma'])
                self.assertEqual(self.attention(screen, 'codex')['choice'], result)
                self.assertEqual(self.attention(screen, 'codex')['reason'], 'picker')

    def test_codex_multiselect_has_two_checks_independent_of_focus(self):
        for width in (23, 40, 80):
            with self.subTest(width=width):
                rows = ['  [x] Alpha', '  [ ] Beta', styled('› [ ] Gamma'), '  [x] Delta', '  [ ] Echo']
                screen = frame(width, rows, 'space toggle · ←/→ reorder · enter save · esc cancel')
                result = choice_state.parse(screen, 'codex')
                self.assertEqual(result['selection'], 'multi')
                self.assertEqual(result['focus'], 2)
                self.assertEqual([i['checked'] for i in result['items']], [True, False, False, True, False])
                self.assertIn('←/→ reorder', result['hints'])
                self.assertEqual(self.attention(screen, 'codex')['reason'], 'picker')

    def test_filter_tabs_and_counts_at_each_width(self):
        for width in (23, 40, 80):
            for agent, cursor in (('claude', '❯'), ('codex', '›')):
                with self.subTest(width=width, agent=agent):
                    terminal._attention_seen.clear()
                    header = [styled('Select session', '1'), '', styled('All', '4') + '  Local',
                              'Search: release', '']
                    screen = frame(width, ['↑ 12 more', '  Alpha', styled(cursor + ' Beta'), '↓ 7 more'],
                                   'Enter to select · Esc to cancel', header)
                    result = choice_state.parse(screen, agent)
                    self.assertEqual(result['filter'], 'release')
                    self.assertEqual(result['tabs'], [{'label': 'All', 'active': True}, {'label': 'Local', 'active': False}])
                    self.assertEqual((result['more_above'], result['more_below']), (12, 7))
                    self.assertEqual([i['text'] for i in result['items']], ['Alpha', 'Beta'])
                    self.assertEqual(self.attention(screen, agent)['choice'], result)

    def test_claude_three_question_tabs_and_multi_select_at_each_width(self):
        for width in (23, 40, 80):
            with self.subTest(width=width):
                terminal._attention_seen.clear()
                header = ['──────────', '☒ A  ' + styled('☐ B', '44') + '  ☐ C', '', 'Choose features?', '']
                screen = frame(width, [styled('❯ 1. ☒ Alpha', '1;38;5;75'), '  2. ☐ Beta',
                                       '  3. ☒ Gamma'],
                               'Space to toggle · Enter to confirm · Esc to cancel', header)
                result = choice_state.parse(screen, 'claude')
                self.assertEqual(result['selection'], 'multi')
                self.assertEqual([i['checked'] for i in result['items']], [True, False, True])
                self.assertEqual(result['tabs'], [{'label': 'A', 'active': False},
                                                 {'label': 'B', 'active': True},
                                                 {'label': 'C', 'active': False}])
                self.assertEqual(result['focus'], 0)
                found = self.attention(screen, 'claude')
                self.assertEqual(found['reason'], 'menu')
                self.assertFalse(found['menu_verified'])
                self.assertNotIn('options', found)
                self.assertNotIn('choice', found)

    def test_claude_resume_uses_the_source_filter_and_footer(self):
        for width in (23, 40, 80):
            with self.subTest(width=width):
                terminal._attention_seen.clear()
                header = [styled('Resume session', '1;36'), '╭' + '─' * (width - 2) + '╮',
                          '│ ⌕ release' + ' ' * (width - 12) + '│', '╰' + '─' * (width - 2) + '╯', '']
                screen = frame(width, [styled('❯ 1. Alpha', '1;36'), '  2. Beta'],
                               'ctrl+a show all projects · Type to search · Esc to cancel', header)
                result = choice_state.parse(screen, 'claude')
                self.assertEqual(result['filter'], 'release')
                self.assertEqual(result['focus'], 0)
                self.assertEqual(len(result['items']), 2)
                found = self.attention(screen, 'claude')
                self.assertFalse(found['menu_verified'])
                self.assertNotIn('choice', found)

    def test_numbered_menu_over_nine_keeps_ids_and_existing_fields(self):
        # Codex shows at most 8 model rows: a long list scrolls, and ↑ marks the rows above (review r2 #3).
        rows = ['↑', styled('› 5. Five')] + [f'  {i}. Option {i}' for i in range(6, 13)]
        screen = frame(80, rows, 'enter select · esc back', [styled('Select Model and Effort', '1'), ''])
        found = self.attention(screen, 'codex')
        self.assertTrue(found['menu_verified'])
        self.assertEqual([i['id'] for i in found['options']], list(range(5, 13)))
        self.assertEqual([i['id'] for i in found['choice']['items']], list(range(5, 13)))
        self.assertEqual(found['options'][0]['text'], 'Five')
        self.assertEqual(found['id'], self.attention(terminal.ANSI_SGR.sub('', screen), 'codex')['id'])
        # Twelve rows on one screen is not the Codex model picker: no card.
        long = frame(80, [styled('› 1. One')] + [f'  {i}. Option {i}' for i in range(2, 13)],
                     'enter select · esc back', [styled('Select Model and Effort', '1'), ''])
        self.assertFalse(self.attention(long, 'codex').get('menu_verified'))

    def test_numbered_prompt_refuses_a_heading_above_the_dialog(self):
        fixtures = Path(__file__).with_name('fixtures')
        dialog = (fixtures / 'codex_0.172.0_app_signin/calling-bullet.ansi').read_text()
        untitled = dialog.replace(styled('GitHub', '1'), 'GitHub')
        work = (fixtures / 'codex_0.170.0_working/working_tool.ansi').read_text().splitlines()
        status = next(row for row in work if terminal.ANSI_SGR.sub('', row).startswith('• Working ('))
        for outside in (status, '  ' + styled('A bold reply', '1')):
            with self.subTest(row=terminal.ANSI_SGR.sub('', outside)):
                screen = f'{outside}\x1b[0m\n\n{untitled}'
                self.assertIsNone(choice_state.numbered_prompt(screen, 'codex'))

    def test_numbered_prompt_requires_the_sign_in_layout(self):
        fixture = Path(__file__).with_name('fixtures') / 'codex_0.172.0_app_signin/calling-bullet.ansi'
        captured = fixture.read_text()
        title = '  ' + styled('GitHub', '1')
        # Start at the title so a missing style cannot change the five visible header rows.
        dialog = captured[captured.index(title):]
        self.assertIsNotNone(choice_state.numbered_prompt(dialog, 'codex'))
        edits = (
            ('footer', '\x1b[0;2m close', '\x1b[0;2m back'),
            ('title style', title, '  GitHub'),
            ('title indent', title, title[1:]),
            ('description', 'Sign in to GitHub on ChatGPT to use it in Codex.', 'Choose your workspace to continue.'),
            ('URL label', styled('URL', '2'), styled('Link', '2')),
            ('URL scheme', 'https://example.invalid/', 'http://example.invalid/'),
            ('instructions', 'then return here.', 'then close this window.'),
            ('choices', '2. Back', '2. Cancel'),
        )
        for part, original, replacement in edits:
            with self.subTest(part=part):
                screen = dialog.replace(original, replacement, 1)
                self.assertNotEqual(screen, dialog)
                self.assertIsNotNone(choice_state.parse(screen, 'codex'))
                self.assertIsNone(choice_state.numbered_prompt(screen, 'codex'))

    def test_numbered_prompt_reads_the_codex_rate_limit_nudge_at_each_width(self):
        # B1214: Codex 0.172.0's nudge left reviewer tabs on Input needed.
        folder = Path(__file__).with_name('fixtures') / 'codex_0.172.0_rate_nudge'
        for width in (120, 59, 47):
            with self.subTest(width=width):
                found = choice_state.numbered_prompt((folder / f'nudge_{width}.ansi').read_text(), 'codex')
                self.assertEqual(found['dialog'], 'rate-nudge')
                self.assertEqual(found['question'],
                                 'Approaching rate limits. Switch to gpt-6-luna for lower credit usage?')
                self.assertEqual([(o['id'], o['text'], o['selected']) for o in found['options']],
                                 [(1, 'Switch to gpt-6-luna', True), (2, 'Keep current model', False),
                                  (3, 'Keep current model (never show again)', False)])
        signin = Path(__file__).with_name('fixtures') / 'codex_0.172.0_app_signin/calling-bullet.ansi'
        self.assertEqual(choice_state.numbered_prompt(signin.read_text(), 'codex')['dialog'], 'app-signin')

    def test_numbered_prompt_refuses_a_changed_rate_limit_nudge(self):
        folder = Path(__file__).with_name('fixtures') / 'codex_0.172.0_rate_nudge'
        dialog = (folder / 'nudge_120.ansi').read_text()
        self.assertIsNotNone(choice_state.numbered_prompt(dialog, 'codex'))
        edits = (
            ('title', 'Approaching rate limits', 'Approaching usage limits'),
            ('question', 'for lower credit usage?', 'for lower usage?'),
            ('model', 'Switch to gpt-6-luna for', 'Switch to gpt 6 luna for'),
            ('switch option', '1. Switch to gpt-6-luna', '1. Switch to gpt-6-astr'),
            ('keep option', '2. Keep current model', '2. Keep current mode!'),
            ('never option', 'Keep current model (never show again)', 'Keep current model (never ask again) '),
            ('never detail', 'Hide future rate limit reminders', 'Show future rate limit reminders'),
            ('hints', '\x1b[0;2m back', '\x1b[0;2m quit'),
            ('ellipsis', 'Approaching rate limits', 'Approaching rate limi…'),
        )
        for part, original, replacement in edits:
            with self.subTest(part=part):
                self.assertIn(original, dialog)
                screen = dialog.replace(original, replacement, 1)
                self.assertIsNone(choice_state.numbered_prompt(screen, 'codex'))
        rows = dialog.splitlines()
        keep = next(index for index, row in enumerate(rows) if '2. Keep current model' in row)
        with self.subTest(part='extra option'):
            extra = rows[keep].replace('2. Keep current model', '4. Keep current model')
            self.assertIsNone(choice_state.numbered_prompt('\n'.join([*rows[:keep + 2], extra, *rows[keep + 2:]]),
                                                           'codex'))
        with self.subTest(part='detail on Keep'):
            detailed = rows[keep] + '  Stay on this model'
            self.assertIsNone(choice_state.numbered_prompt('\n'.join([*rows[:keep], detailed, *rows[keep + 1:]]),
                                                           'codex'))

    def test_numbered_prompt_refuses_hidden_choices(self):
        fixtures = Path(__file__).with_name('fixtures')
        for name in ('codex_0.169.0_model_menu.ansi', 'codex_0.170.0_menus/model-wide.ansi'):
            with self.subTest(frame=name):
                screen = (fixtures / name).read_text()
                self.assertNotEqual(choice_state.parse(screen, 'codex')['more_below'], 0)
                self.assertIsNone(choice_state.numbered_prompt(screen, 'codex'))
        # A native sign-in frame also loses its identity if the viewport shows hidden rows.
        model = (fixtures / 'codex_0.170.0_menus/model-wide.ansi').read_text().splitlines()
        scroll = next(row for row in model if terminal.ANSI_SGR.sub('', row).strip() == '↓')
        dialog = (fixtures / 'codex_0.172.0_app_signin/calling-bullet.ansi').read_text().splitlines()
        screen = '\n'.join([*dialog[:-1], scroll, dialog[-1]])
        self.assertNotEqual(choice_state.parse(screen, 'codex')['more_below'], 0)
        self.assertIsNone(choice_state.numbered_prompt(screen, 'codex'))

    def test_codex_effort_card_requires_continuations_at_the_detail_column(self):
        fixtures = Path(__file__).with_name('fixtures')
        screen = (fixtures / 'codex_0.172.0_model' / 'effort_wrapped_60.ansi').read_text()
        menu = choice_state.codex_numbered_menu(screen)
        self.assertEqual(menu['question'], 'Select Reasoning Level for GPT-6-Luna')
        self.assertEqual([option['text'] for option in menu['options']],
                         ['Low (current)', 'Medium (default)', 'High', 'Extra high', 'More reasoning…'])
        self.assertEqual([option['id'] for option in menu['options'] if option['selected']], [1])
        self.assertEqual(menu['options'][1]['detail'], 'Balances speed and reasoning depth for everyday tasks')
        plain = terminal.ANSI_SGR.sub('', screen)
        continuation = '\n' + ' ' * 23 + 'for everyday tasks'
        self.assertIn(continuation, plain)
        for indent in (22, 24):
            with self.subTest(indent=indent):
                shifted = plain.replace(continuation, '\n' + ' ' * indent + 'for everyday tasks')
                self.assertIsNone(choice_state.codex_numbered_menu(shifted))

    def test_existing_codex_effort_and_model_card_fixtures(self):
        fixtures = Path(__file__).with_name('fixtures')
        for name, verified in (
                ('codex_0.170.0_menus/effort-120.ansi', True),
                ('codex_0.170.0_menus/effort-44.ansi', True),
                ('codex_0.170.0_menus/more-120.ansi', True),
                # B1329: a window of a longer model list verifies when its ↓ mark and row numbers agree.
                ('codex_0.170.0_menus/model-wide.ansi', True),
                ('codex_0.172.0_replies/pwd_then_model_after.ansi', True),
                # Live 2026-12-07: details on one row at 120 columns, current level More reasoning.
                ('codex_0.172.0_model/effort_details_120.ansi', True),
                ('codex_0.172.0_narrow_menus/model-9.ansi', False)):
            with self.subTest(name=name):
                screen = (fixtures / name).read_text()
                self.assertIs(choice_state.codex_numbered_menu(screen) is not None, verified)

    def test_numbered_prompt_refuses_an_ellipsis_in_a_claude_question(self):
        fixture = Path(__file__).with_name('fixtures') / 'claude_2.1.332_ask_ellipsis/screen.ansi'
        screen = fixture.read_text()
        self.assertTrue(choice_state.ask_current(screen)['ellipsis'])
        self.assertIsNone(choice_state.numbered_prompt(screen, 'claude'))

    def test_numbered_prompt_refuses_an_ellipsis_in_a_codex_header(self):
        fixture = Path(__file__).with_name('fixtures') / 'codex_0.172.0_app_signin/calling-bullet.ansi'
        screen = fixture.read_text().replace('GitHub', 'GitH…')
        self.assertIsNotNone(choice_state.parse(screen, 'codex'))
        self.assertIsNone(choice_state.numbered_prompt(screen, 'codex'))

    def test_codex_request_user_input_with_wrapped_details(self):
        for width in (23, 40, 80):
            with self.subTest(width=width):
                screen = frame(width, [styled('› 1. Alpha'), '     First choice.', '  2. Beta', '     Second choice.'],
                               'tab to add notes | enter to submit answer | ←/→ to navigate questions | esc to interrupt',
                               ['Question 1/3', 'Choose an option.', ''])
                result = choice_state.parse(screen, 'codex')
                self.assertEqual(result['items'][0]['detail'], 'First choice.')
                self.assertEqual(len(result['items']), 2)
                self.assertIn('←/→ to navigate questions', result['hints'])

    def test_style_focus_reverse_colour_and_rgb(self):
        for code in ('7', '1;36', '1;38;5;75', '1;38;2;90;130;255', '48;2;50;50;50'):
            with self.subTest(code=code):
                result = choice_state.parse(frame(40, ['  Alpha', styled('  Beta', code), '  Gamma']), 'codex')
                self.assertEqual(result['focus'], 1)

    def test_checkbox_glyphs_are_not_disabled_flags(self):
        for yes, no in (('[x]', '[ ]'), ('☑', '☐'), ('☒', '☐'), ('✔', '☐'), ('◉', '◯'), ('[×]', '[ ]')):
            with self.subTest(glyph=yes):
                result = choice_state.parse(frame(40, [styled('› ' + yes + ' Alpha'), '  ' + no + ' Beta'],
                                                 'space toggle · enter save · esc cancel'), 'claude')
                self.assertEqual([i['checked'] for i in result['items']], [True, False])
                self.assertNotIn('disabled', result['items'][1])
                self.assertEqual(result['selection'], 'single' if yes == '◉' else 'multi')

    def test_checkbox_before_number_uses_the_visible_number(self):
        screen = frame(40, [styled('❯ ☒ 1. Alpha'), '  ☐ 2. Beta'],
                       'space toggle · enter save · esc cancel')
        result = choice_state.parse(screen, 'claude')
        self.assertEqual([i['id'] for i in result['items']], [1, 2])
        self.assertEqual([i['text'] for i in result['items']], ['Alpha', 'Beta'])

    def test_existing_captured_claude_frames_keep_every_visible_item(self):
        root = Path(__file__).parent
        for name, count in (('fixtures/claude_question_narrow.txt', 5),
                            ('test_fixtures/pickers/claude_rewind_150x39.txt', 3)):
            with self.subTest(name=name):
                screen = (root / name).read_text()
                result = choice_state.parse(screen, 'claude')
                self.assertEqual(len(result['items']), count)
        self.assertEqual(result['more_above'], 26)
        self.assertEqual(result['focus'], 2)

    def test_captured_native_codex_model_frame(self):
        screen = (Path(__file__).parent / 'test_fixtures/choices/codex_model_40.ansi').read_text()
        result = choice_state.parse(screen, 'codex')
        self.assertEqual([i['id'] for i in result['items']], list(range(1, 9)))
        self.assertEqual(result['focus'], 0)
        self.assertEqual(result['more_below'], -1)
        self.assertIsNone(result['filter'])

    def test_codex_question_option_counter_supplies_hidden_counts(self):
        screen = frame(40, ['  2. Tests', '  3. Review', styled('› 4. Refactor')],
                       'option 4/5 | tab to add notes | enter to submit answer | esc to interrupt')
        result = choice_state.parse(screen, 'codex')
        self.assertEqual((result['more_above'], result['more_below']), (1, 1))

    def test_picker_after_chat_uses_the_styled_heading_boundary(self):
        screen = '› 1. earlier question\n● earlier reply\n' + frame(40, [styled('› Alpha'), '  Beta'])
        self.assertEqual(choice_state.parse(screen, 'codex')['items'][0]['text'], 'Alpha')
        picker = choice_state.cursor_picker(screen, 'codex')
        self.assertNotIn('earlier', picker['text'])
        self.assertEqual(picker['items'][0]['text'], 'Alpha')

    def test_title_does_not_become_a_filter(self):
        screen = frame(40, [styled('› 1. Alpha'), '  2. Beta'],
                       header=['Older status facts', '', styled('Select Model', '1'), ''])
        self.assertIsNone(choice_state.parse(screen, 'codex')['filter'])

    def test_dim_description_does_not_disable_an_item(self):
        screen = frame(40, [styled('› Alpha'), '  Beta', styled('    A detail', '2'), '  Gamma (disabled)'])
        result = choice_state.parse(screen, 'codex')
        self.assertNotIn('disabled', result['items'][1])
        self.assertEqual(result['items'][1]['detail'], 'A detail')
        self.assertTrue(result['items'][2]['disabled'])

    def test_osc_links_and_attributes_across_rows(self):
        screen = frame(40, ['  Alpha', '\x1b[7m› \x1b]8;;https://example.com\x1b\\Beta\x1b]8;;\x1b\\',
                               '\x1b[27m  Gamma'])
        result = choice_state.parse(screen, 'codex')
        self.assertEqual(result['focus'], 1)
        self.assertEqual(result['items'][1]['text'], 'Beta')

    def test_overflow_arrow_is_explicitly_unknown(self):
        screen = frame(40, ['↑', styled('› Alpha'), '  Beta', '↓'])
        result = choice_state.parse(screen, 'codex')
        self.assertEqual((result['more_above'], result['more_below']), (-1, -1))

    def test_codex_immediate_filter_source_layout(self):
        screen = frame(40, [styled('› Alpha'), '  Beta'], header=[styled('Fields', '1'), '', 'release', ''])
        self.assertEqual(choice_state.parse(screen, 'codex')['filter'], 'release')

    def test_multi_preview_is_not_an_extra_item(self):
        screen = frame(40, [styled('› [x] Alpha'), '  [ ] Beta', '  [x] Gamma', '', '  Alpha · Gamma'],
                       'space toggle · enter save · esc cancel')
        self.assertEqual(len(choice_state.parse(screen, 'codex')['items']), 3)
        self.assertIsNone(choice_state.parse(screen.replace('Alpha · Gamma', 'Unfamiliar footer'), 'codex'))
        self.assertIsNone(choice_state.parse(frame(40, [styled('› [?] Alpha'), '  [?] Beta'],
                                                  'space toggle · enter save · esc cancel'), 'codex'))

    def test_unknown_ambiguous_old_and_clipped_frames_fail_closed(self):
        valid = frame(40, ['  Alpha', styled('› Beta'), '  Gamma'])
        frames = [valid.replace('esc back', 'esc ba'), valid.replace('Alpha', 'Al…'),
                  valid.replace('  Alpha', '› Alpha'), valid + '\n● Reply\n› \n',
                  valid.replace('Choices', '› conversation'),
                  '  Alpha\n' + styled('› Beta') + '\nenter select · esc back\n',
                  'Just prose.\nenter select · esc back\n',
                  frame(40, ['  Alpha', '  Beta']),
                  frame(40, [styled('› Alpha'), styled('  Beta')]),
                  valid.replace('  Gamma', '  Gamma\x1b[2J')]
        for screen in frames:
            with self.subTest(screen=repr(screen)):
                self.assertIsNone(choice_state.parse(screen, 'codex'))

    def test_clipped_frames_at_each_width(self):
        for width in (23, 40, 80):
            screen = frame(width, [styled('› Alpha'), '  Beta'])
            rows = screen.splitlines()
            for clipped in ('\n'.join(rows[:-1]), '\n'.join(rows[2:]), screen.replace('Alpha', 'Al…')):
                with self.subTest(width=width, screen=repr(clipped)):
                    self.assertIsNone(choice_state.parse(clipped, 'codex'))

    def test_live_status_uses_one_styled_frame(self):
        screen = frame(40, ['  Alpha', styled('› Beta'), '  Gamma'])
        entry = {'id': '%test', 'agent': 'codex', 'writable': True, 'owner_pid': 123}
        calls = []
        def run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, screen, '')
        with own_time(terminal, monotonic=Mock(return_value=0)):
            terminal.live_status(entry, run)
        calls.clear()
        with own_time(terminal, monotonic=Mock(return_value=4)):
            found = terminal.live_status(entry, run)
        self.assertEqual(found['attention']['choice']['focus'], 1)
        self.assertEqual(len(calls), 1)
        self.assertIn('-e', calls[0])

    def test_antigravity_unmatched_confirmation_stays_read_only(self):
        for width in (23, 40, 80):
            with self.subTest(width=width), tempfile.TemporaryDirectory() as folder:
                Path(folder, 'thread.json').write_text(json.dumps({
                    'conversation_id': 'thread', 'reported_at': 125, 'tool_confirmation_pending': True,
                }))
                entry = {'id': '%agy', 'agent': 'antigravity', 'thread': 'thread', 'process_start': '1234'}
                screen = frame(width, [styled('> Alpha'), '  Beta'])
                with patch.object(antigravity, 'CACHE', Path(folder)), \
                        patch.object(antigravity.procinfo, 'start_ms', return_value=125_000):
                    result = terminal._live_status(entry, None, terminal.ANSI_SGR.sub('', screen), styled_screen=screen)
                self.assertEqual(result['state'], 'Approval')
                self.assertEqual(result['approval']['actionable'], False)
                self.assertNotIn('attention', result)


class AntigravityWorkingStatusTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        cache = Path(folder.name)
        self.report = cache / 'thread.json'
        self.entry = {'id': '%agy-working', 'agent': 'antigravity', 'thread': 'thread',
                      'process_start': '1234', 'transcript': 'unused', 'writable': True}
        self.run_for_status = Mock(side_effect=AssertionError('status must not touch tmux'))
        for context in (patch.object(antigravity, 'CACHE', cache),
                        patch.object(antigravity.procinfo, 'start_ms', return_value=125_000)):
            context.start()
            self.addCleanup(context.stop)

    def assert_status(self, state):
        screen = 'The reply quotes Working (12s) and esc to interrupt.\n\n> Ask a question\n'
        status = terminal._live_status(self.entry, self.run_for_status, screen)
        self.assertEqual(status['state'], state)
        self.assertIsNone(status['approval'])
        snapshot = antigravity.snapshot(self.entry, lambda text: text, lambda _: (), agents.usage)
        self.assertIs(snapshot['busy'], state == 'Working')
        return snapshot

    def write_report(self, **overrides):
        self.report.write_text(json.dumps({
            'conversation_id': 'thread', 'reported_at': 125, 'agent_state': 'working', **overrides,
        }))

    def test_no_report_or_invalid_report_is_idle(self):
        self.assert_status('Idle')
        for contents in ('{', '[]'):
            with self.subTest(contents=contents):
                self.report.write_text(contents)
                self.assert_status('Idle')

    def test_current_busy_states(self):
        for state in ('thinking', 'working', 'tool_use', 'running'):
            with self.subTest(state=state):
                self.write_report(agent_state=state)
                self.assert_status('Working')

    def test_report_before_process_start_cannot_set_busy_or_approval(self):
        self.write_report(reported_at=124, tool_confirmation_pending=True,
                          context_window={'used_percentage': 10}, model={'display_name': 'Gemini'},
                          quota={'gemini-weekly': {'remaining_fraction': 0.75}})
        usage = self.assert_status('Idle')['usage']
        self.assertEqual(usage['context']['percent'], 10)
        self.assertEqual(usage['weekly']['percent'], 25)
        self.assertEqual(usage['model'], 'Gemini')

    def test_report_from_another_conversation_cannot_set_busy_or_approval(self):
        self.write_report(conversation_id='another-thread', tool_confirmation_pending=True)
        self.assert_status('Idle')

    def test_unreadable_process_start_cannot_set_busy_or_approval(self):
        self.write_report(tool_confirmation_pending=True)
        with patch.object(antigravity.procinfo, 'start_ms', side_effect=OSError):
            self.assert_status('Idle')


if __name__ == '__main__':
    unittest.main()

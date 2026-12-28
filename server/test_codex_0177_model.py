"""Codex 0.177.3 model and effort picker (B1337, B1329). Real captures: fixtures/codex_0.177.3_model/."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from pathlib import Path
import re
import subprocess
import unittest
from unittest.mock import patch

import choice_state
import codex_efforts
import footer
import model_picker
import prompt_actions
import terminal_input
import terminal_replies

FIXTURES = Path(__file__).with_name('fixtures') / 'codex_0.177.3_model'
COMPOSER = FIXTURES.with_name('codex_0.177.3_composer')
ENTRY = {'id': '%1', 'agent': 'codex', 'agent_version': '0.177.3'}
EFFORTS = ['low', 'medium', 'high', 'xhigh', 'persistent']


def plain(path):
    return prompt_actions.plain(path.read_text(encoding='utf-8')).rstrip() + '\n'


def effort_screen(width, *, at=2, invented=None):
    screen = plain(FIXTURES / f'effort-astra-{width}.ansi')
    if invented:
        screen = screen.replace('5. Persistent', f'5. {invented}'.ljust(len('5. Persistent')))
    if at != 2:
        screen = screen.replace('› 2. Medium', '  2. Medium').replace(f'\n  {at}. ', f'\n› {at}. ')
    if at == 6:
        screen = screen.replace('enter default · s session · esc back', 'enter select · esc back')
    return screen


def model_screen(width, at=2):
    screen = plain(COMPOSER / f'model-menu-{width}.ansi')
    return screen if at == 2 else screen.replace('› 2. ', '  2. ').replace(f'\n  {at}. ', f'\n› {at}. ')


MODELS = ['GPT-6.3-Astra', 'GPT-6.2-Sol', 'GPT-6.2-Astra', 'GPT-6.1 Terra', 'GPT-6.1-Sol', 'GPT-6-Astra', 'GPT-6-Sol',
          'GPT-6-Luna', 'GPT-5.6-Luna']


def window(width, at, *, top):
    """A live capture of the 9-model list: rows 1-8 with ↓ (top) or rows 2-9 with ↑, cursor moved to row `at`."""
    screen = plain(FIXTURES / f'models-{"top" if top else "back-at-2"}-{width}.ansi')
    return screen if at == 2 else screen.replace('› 2. ', '  2. ').replace(f'\n  {at}. ', f'\n› {at}. ')


CODEX_CLOSED = '› \n\n  ? for shortcuts\n'  # the composer: what follows an answered menu


def replay(case, *frames, width=120, widths=None):
    """frames[k] is the screen after k keys; a list gives successive reads, and its last frame repeats. A capture that
    asks for the pane width gets tether-width=W; widths={k: W or None} changes it after k keys (None: no answer)."""
    keys, reads, calls = [], {}, []

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[1] == 'send-keys':
            keys.append(argv[-1])
            case.assertLess(len(keys), len(frames), f'Unexpected keys: {keys}')
            return subprocess.CompletedProcess(argv, 0, stdout='')
        frame = frames[len(keys)]
        if isinstance(frame, list):
            count = reads[len(keys)] = reads.get(len(keys), 0) + 1
            frame = frame[min(count, len(frame)) - 1]
        size = (widths or {}).get(len(keys), width)
        if 'display-message' in argv and size is not None:
            frame += f'tether-width={size}\n'
        return subprocess.CompletedProcess(argv, 0, stdout=frame)

    run.calls = calls
    return run, keys


def assert_measured_before_each_key(case, calls):
    """Every key rests on the capture just before it, and that capture measured the pane width (review r1 #2)."""
    for index, argv in enumerate(calls):
        if argv[1] == 'send-keys':
            case.assertIn('display-message', calls[index - 1], f'{argv[-1]} followed an unmeasured read')


ADVANCED = '\n'.join(['', '  Advanced Reasoning', '  ⚠ Consumes usage limits faster', '', '',
                      '› 1. Max    For difficult problems · higher usage', '  2. Ultra  For demanding work · highest usage',
                      '', '  enter default · s session · esc back', ''])
ADVANCED_ULTRA = ADVANCED.replace('› 1. Max', '  1. Max').replace('  2. Ultra', '› 2. Ultra').replace(
    'enter default', 'enter apply')


class CodexEffortPanelTest(unittest.TestCase):
    def test_effort_panel_with_persistent_reads_at_both_widths(self):
        for width in (120, 60):
            with self.subTest(width=width):
                screen = effort_screen(width)
                self.assertEqual(model_picker.codex_kind(screen), 'effort')
                self.assertEqual(model_picker.codex_effort_model(screen), 'GPT-6.3-Astra')
                result = model_picker.parse(ENTRY, screen)
                self.assertEqual([model_picker.codex_effort_id(row['label']) for row in result['rows']], EFFORTS)
                self.assertEqual([row['label'] for row in result['cursor_rows']][-1], model_picker.CODEX_MORE)
                self.assertEqual(model_picker.live_row_id('codex', effort_screen(width, at=5), 'effort'), '5')

    def test_a_level_codex_adds_later_does_not_hide_the_panel(self):
        # Second input of the same kind: an invented level stands in for the next one Codex adds.
        for width in (120, 60):
            with self.subTest(width=width):
                screen = effort_screen(width, invented='Turbo')
                self.assertEqual(model_picker.codex_kind(screen), 'effort')
                rows = model_picker.parse(ENTRY, screen)['rows']
                self.assertEqual([row['label'] for row in rows][-1], 'Turbo')

    def test_effort_panel_still_needs_its_hint_and_one_selected_row(self):
        screen = effort_screen(120)
        for broken in (screen.replace('enter default · s session · esc back', 'enter select · esc back'),
                       screen.replace('enter default · s session · esc back', 'enter session · esc back'),
                       screen.replace('› 2. Medium', '  2. Medium'),
                       effort_screen(120, at=5).replace('  2. Medium', '› 2. Medium')):
            with self.subTest(hint=broken[-60:]):
                self.assertIsNone(model_picker.codex_kind(broken))


class CodexEffortReceiptTest(unittest.TestCase):
    def test_receipt_names_persistent(self):
        receipt = 'Model changed to gpt-6.3-astra persistent for this session only'
        self.assertTrue(model_picker.confirmation_matches('codex', receipt, 'GPT-6.3-Astra', effort='persistent'))
        self.assertFalse(model_picker.confirmation_matches('codex', receipt, 'GPT-6.3-Astra', effort='high'))
        self.assertFalse(model_picker.confirmation_matches('codex', receipt, 'GPT-6.2-Sol', effort='persistent'))

    def test_status_line_reads_persistent(self):
        for line in ('  GPT-6.3-Astra persistent · ~/work/main · Context 98% left',
                     '  GPT-6.3-Astra persistent fast · ~/work/main · Context 98% left'):
            with self.subTest(line=line):
                found = footer.codex_screen(line + '\n')
                self.assertEqual((found['model'], found['effort']), ('GPT-6.3-Astra', 'persistent'))
                self.assertIsNotNone(terminal_input.CODEX_STATUS_START.match(line.strip()))
                self.assertIsNotNone(terminal_input.CODEX_IDLE_MODEL.fullmatch(line.strip().split(' · ')[0]))

    def test_every_codex_level_is_a_status_word(self):
        for level in codex_efforts.LABELS:
            with self.subTest(level=level):
                line = f'GPT-6.3-Astra {level} · ~/work/main · Context 98% left'
                self.assertIsNotNone(terminal_input.CODEX_STATUS_START.match(line))
                self.assertIsNotNone(terminal_input.CODEX_IDLE_MODEL.fullmatch(line.split(' · ')[0]))
                self.assertEqual(footer.codex_screen('  ' + line + '\n').get('effort'), level)
                self.assertTrue(terminal_replies.is_noise('  ' + line))  # the status row never becomes reply text
                self.assertTrue(model_picker.confirmation_matches(
                    'codex', f'Model changed to gpt-6.3-astra {level} for this session only', 'GPT-6.3-Astra', effort=level))


class CodexEffortApplyTest(unittest.TestCase):
    def apply_frames(self, width, target):
        models, chosen = model_screen(width), model_screen(width, at=1)
        moves = [effort_screen(width, at=row) for row in range(3, target + 1)]
        return models, chosen, effort_screen(width), moves

    def test_apply_persistent_on_astra_at_both_widths(self):
        for width in (120, 60):
            with self.subTest(width=width), patch.object(model_picker, 'open_picker'):
                models, chosen, effort, moves = self.apply_frames(width, 5)
                receipt = '• Model changed to gpt-6.3-astra persistent for this session only\n\n›\n'
                run, keys = replay(self, models, chosen, effort, *moves, receipt)
                result = model_picker.apply(ENTRY, '1', 'persistent', run=run, sleep=lambda _: None)
                self.assertEqual(result, {'applied': True,
                                          'message': 'Model changed to gpt-6.3-astra persistent for this session only'})
                self.assertEqual(keys, ['Up', 'Enter', 'Down', 'Down', 'Down', 's'])

    def test_apply_a_known_level_beside_an_unknown_one(self):
        with patch.object(model_picker, 'open_picker'):
            models, chosen = model_screen(120), model_screen(120, at=1)
            effort = effort_screen(120, invented='Turbo')
            moved = effort_screen(120, at=3, invented='Turbo')
            receipt = '• Model changed to gpt-6.3-astra high for this session only\n\n›\n'
            run, keys = replay(self, models, chosen, effort, moved, receipt)
            self.assertTrue(model_picker.apply(ENTRY, '1', 'high', run=run, sleep=lambda _: None)['applied'])
            self.assertEqual(keys, ['Up', 'Enter', 'Down', 's'])

    def test_an_unknown_level_is_refused_before_any_key(self):
        for effort in ('turbo', 'Turbo', 'custom-7'):
            with self.subTest(effort=effort), patch.object(model_picker, 'open_picker') as opened:
                run, keys = replay(self, model_screen(120))
                with self.assertRaisesRegex(model_picker.PickerError, r'Codex 0\.177\.3') as error:
                    model_picker.apply(ENTRY, '1', effort, run=run, sleep=lambda _: None)
                self.assertIn(effort, str(error.exception))
                self.assertEqual(keys, [])
                opened.assert_not_called()

    def test_options_list_persistent_and_skip_an_unknown_level(self):
        for invented, expected in ((None, EFFORTS), ('Turbo', ['low', 'medium', 'high', 'xhigh'])):
            with self.subTest(invented=invented), patch.object(model_picker, 'open_picker'):
                models = model_screen(120).replace('\n↓\n', '\n')  # B1329 tests cover the scrolled list
                effort = effort_screen(120, invented=invented)
                effort = effort.replace('  6. More reasoning…   Max and Ultra consume usage limits faster\n', '')
                effort = effort.replace('Level for GPT-6.3-Astra', 'Level for GPT-6.2-Sol')  # the current model
                effort = effort.replace('2. Medium (default)  ', '2. Medium (default) (current)  ')
                run, keys = replay(self, models, effort, models, '›\n')
                result = model_picker.options(ENTRY, run=run, sleep=lambda _: None)
                self.assertEqual(result['efforts'], expected)
                self.assertEqual(result['current_effort'], 'medium')


class CodexModelListTest(unittest.TestCase):
    """B1329: Codex 0.177.3 lists 9 models in a window of 8 rows."""

    def test_captures_match_the_window_helper(self):
        for width in (120, 60):
            with self.subTest(width=width):
                self.assertEqual(window(width, 8, top=True), plain(FIXTURES / f'models-at-8-{width}.ansi'))
                self.assertEqual(window(width, 9, top=False), plain(FIXTURES / f'models-at-9-{width}.ansi'))

    def test_marks_are_read_with_the_rows(self):
        for width in (120, 60):
            with self.subTest(width=width):
                top, bottom = model_picker.codex_panel(window(width, 2, top=True)), model_picker.codex_panel(window(width, 9, top=False))
                self.assertEqual((top[2], [row['id'] for row in top[1]]), ({'↓'}, [str(n) for n in range(1, 9)]))
                self.assertEqual((bottom[2], [row['id'] for row in bottom[1]]), ({'↑'}, [str(n) for n in range(2, 10)]))

    def test_a_mark_out_of_place_refuses_the_panel(self):
        top = window(120, 2, top=True)
        for broken in (top.replace('\n↓\n', '\n'.join(['', '↓', '↓', ''])),           # two marks
                       top.replace('\n↓\n', '\n').replace('  1. GPT', '↓\n  1. GPT'),  # ↓ above the rows
                       top.replace('\n↓\n', '\n').replace('  3. GPT', '↑\n  3. GPT')): # ↑ between rows
            with self.subTest(broken=broken[-400:]):
                self.assertIsNone(model_picker.codex_panel(broken))

    def options(self, frames, width):
        current = effort_screen(width).replace('Level for GPT-6.3-Astra', 'Level for GPT-6.2-Sol')
        current = current.replace('2. Medium (default)  ', '2. Medium (default) (current)  ')
        current = '\n'.join(line for line in current.split('\n')  # the advanced step has its own tests
                             if not line.startswith('  6. More reasoning') and 'Max and Ultra' not in line)
        run, keys = replay(self, *frames, current, *frames[-1:], '›\n')
        with patch.object(model_picker, 'open_picker'):
            return model_picker.options(ENTRY, run=run, sleep=lambda _: None), keys

    def test_options_walk_down_to_the_ninth_model_and_back(self):
        for width in (120, 60):
            with self.subTest(width=width):
                frames = ([window(width, at, top=True) for at in range(2, 9)]
                          + [window(width, at, top=False) for at in range(9, 1, -1)])
                result, keys = self.options(frames, width)
                self.assertEqual([model['label'] for model in result['models']], MODELS)
                self.assertEqual([model['id'] for model in result['models'] if model['current']], ['2'])
                self.assertEqual(result['efforts'], EFFORTS)
                self.assertEqual(keys[:15], ['Down'] * 7 + ['Up'] * 7 + ['Enter'])

    def test_options_from_a_list_opened_scrolled_walk_up_first(self):
        # Second input of the same kind: the list opens on rows 2-9 (a real capture), so row 1 is hidden above.
        for width in (120, 60):
            with self.subTest(width=width):
                frames = ([window(width, 2, top=False), window(width, 1, top=True)]
                          + [window(width, at, top=True) for at in range(2, 9)]
                          + [window(width, at, top=False) for at in range(9, 1, -1)])
                result, keys = self.options(frames, width)
                self.assertEqual([model['label'] for model in result['models']], MODELS)
                self.assertEqual(keys[:17], ['Up'] + ['Down'] * 8 + ['Up'] * 7 + ['Enter'])

    def test_marks_that_contradict_the_numbers_refuse_before_a_key(self):
        top = window(120, 2, top=True)
        for broken in (top.replace('\n↓\n', '\n').replace('Select Model and Effort\n\n', 'Select Model and Effort\n↑\n'),
                       window(120, 2, top=False).replace('\n↑\n', '\n')):
            with self.subTest(broken=broken[-300:]):
                run, keys = replay(self, broken)
                with patch.object(model_picker, 'open_picker'), patch.object(model_picker, 'close'):
                    with self.assertRaises(model_picker.PickerError):
                        model_picker.options(ENTRY, run=run, sleep=lambda _: None)
                self.assertEqual(keys, [])

    def test_apply_the_ninth_model(self):
        for width in (120, 60):
            with self.subTest(width=width), patch.object(model_picker, 'open_picker'):
                frames = [window(width, at, top=True) for at in range(2, 9)] + [window(width, 9, top=False)]
                effort = effort_screen(width).replace('Level for GPT-6.3-Astra', 'Level for GPT-5.6-Luna')
                moved = effort_screen(width, at=3).replace('Level for GPT-6.3-Astra', 'Level for GPT-5.6-Luna')
                receipt = '• Model changed to gpt-5.6-luna high for this session only\n\n›\n'
                run, keys = replay(self, *frames, effort, moved, receipt)
                self.assertTrue(model_picker.apply(ENTRY, '9', 'high', run=run, sleep=lambda _: None)['applied'])
                self.assertEqual(keys, ['Down'] * 7 + ['Enter', 'Down', 's'])


class CodexEffortCardTest(unittest.TestCase):
    def test_numbered_effort_card_lists_persistent(self):
        for width in (120, 60):
            for at in (2, 5, 6):  # the default row, Persistent, and More reasoning with its select hint
                with self.subTest(width=width, at=at):
                    card = choice_state.codex_numbered_menu(effort_screen(width, at=at))
                    self.assertIsNotNone(card)
                    self.assertEqual(card['question'], 'Select Reasoning Level for GPT-6.3-Astra')
                    self.assertEqual([option['text'] for option in card['options']],
                                     ['Low', 'Medium (default)', 'High', 'Extra high', 'Persistent', model_picker.CODEX_MORE])
                    self.assertEqual([option['id'] for option in card['options'] if option['selected']], [at])


    def test_model_card_reads_each_window_with_its_real_numbers(self):
        for width in (120, 60):
            for top, ids in ((True, range(1, 9)), (False, range(2, 10))):
                with self.subTest(width=width, top=top):
                    card = choice_state.codex_numbered_menu(window(width, 2, top=top))
                    self.assertEqual(card['question'], 'Select Model and Effort')
                    self.assertEqual([option['id'] for option in card['options']], list(ids))
                    self.assertEqual([option['text'].removesuffix(' (current)') for option in card['options']],
                                     MODELS[ids[0] - 1:ids[-1]])
                    # The card's ↑/↓ buttons come from the styled capture.
                    raw = (FIXTURES / f'models-{"top" if top else "back-at-2"}-{width}.ansi').read_text(encoding='utf-8')
                    choice = choice_state.parse(raw, 'codex')
                    self.assertEqual([item['id'] for item in choice['items']], list(ids))
                    self.assertEqual((choice['more_above'] != 0, choice['more_below'] != 0), (not top, top))

    def test_picker_opened_on_the_ninth_model_starts_scrolled(self):
        # Live 2026-12-12: after a change to row 9, /model opens on rows 2-9 with ↑ and no ↓.
        for width in (120, 60):
            with self.subTest(width=width):
                raw = (FIXTURES / f'models-open-at-9-{width}.ansi').read_text(encoding='utf-8')
                screen = model_picker.parse(ENTRY, prompt_actions.plain(raw))
                self.assertEqual(screen['marks'], frozenset({'↑'}))
                self.assertEqual([row['id'] for row in screen['rows']], [str(i) for i in range(2, 10)])
                self.assertEqual([row['label'] for row in screen['rows'] if row['current']], ['GPT-5.6-Luna'])
                card = choice_state.codex_numbered_menu(raw)
                self.assertEqual([option['id'] for option in card['options']], list(range(2, 10)))

    def test_model_card_refuses_marks_that_do_not_fit(self):
        top, bottom = window(120, 2, top=True), window(120, 2, top=False)
        for broken in (top.replace('Select Model and Effort\n\n', 'Select Model and Effort\n↑\n'),  # ↑ with row 1
                       bottom.replace('\n↑\n', '\n'),                                                 # row 1 hidden, no ↑
                       effort_screen(120).replace('  enter default', '↓\n  enter default')):          # a mark on efforts
            with self.subTest(broken=broken[-300:]):
                self.assertIsNone(choice_state.codex_numbered_menu(broken))


class CodexEffortAnimationTest(unittest.TestCase):
    """After a change into Max or Ultra in the terminal, Codex replaces the status row with a 2.5 s "M A X" animation."""

    def frames(self, *names):
        return [(FIXTURES / f'settle-max-{name}-60.ansi').read_text(encoding='utf-8') for name in names]

    def test_the_animation_frame_does_not_verify_and_the_old_footer_does_not_count(self):
        before, animation, after = self.frames('before', 'animation', 'after')
        for frame, effort in ((before, 'high'), (animation, None), (after, 'max')):
            with patch.object(terminal_input, 'capture_with_width', lambda entry, run: (frame, 60)):
                _, _, start, _ = terminal_input.codex_verified_capture(ENTRY, None)
            self.assertEqual(start is not None, effort is not None)
            self.assertEqual(footer.codex_screen(frame).get('effort'), effort)

RECEIPT = '• Model changed to gpt-6.3-astra {} for this session only\n\n›\n'


class CodexWholePickerTest(unittest.TestCase):
    """Review r1: every key rests on one check of the whole visible picker, read from a capture with a measured width."""

    def apply(self, frames, model, effort, **widths):
        run, keys = replay(self, *frames, **widths)
        with patch.object(model_picker, 'open_picker'):
            try:
                return model_picker.apply(ENTRY, model, effort, run=run, sleep=lambda _: None), keys, run
            except model_picker.PickerError as error:
                return error, keys, run

    def persistent(self, width):
        moves = [effort_screen(width, at=row) for row in range(3, 6)]
        return [model_screen(width), model_screen(width, at=1), effort_screen(width), *moves, RECEIPT.format('persistent')]

    # Finding 1: the rows are checked as Codex drew them, before they are sorted or merged.
    def test_a_window_without_its_up_mark_takes_no_key(self):
        for width in (120, 60):
            with self.subTest(width=width):
                broken = window(width, 2, top=False).replace('\n↑\n', '\n')
                result, keys, _ = self.apply([broken], '2', 'high', width=width)
                self.assertIsInstance(result, model_picker.PickerError)
                self.assertEqual(keys, [])

    def test_two_cursor_rows_with_one_number_take_no_key(self):
        for width in (120, 60):
            with self.subTest(width=width):
                broken = window(width, 1, top=True).replace('\n  2. GPT-6.2-Sol', '\n› 1. GPT-6.2-Sol')
                result, keys, _ = self.apply([broken], '1', 'high', width=width)
                self.assertIsInstance(result, model_picker.PickerError)
                self.assertEqual(keys, [])

    def test_rows_out_of_order_take_no_key(self):
        # Second input of the same kind: every number appears once, but not in the order Codex draws.
        top = window(120, 1, top=True)
        three, four = (next(line for line in top.split('\n') if line.startswith(f'  {n}. ')) for n in (3, 4))
        broken = top.replace(three, '\0').replace(four, three).replace('\0', four)
        result, keys, _ = self.apply([broken], '1', 'high')
        self.assertIsInstance(result, model_picker.PickerError)
        self.assertEqual(keys, [])

    def test_scrollback_rows_do_not_join_the_live_window(self):
        history = window(120, 2, top=True) + window(120, 2, top=False)
        rows = model_picker.parse(ENTRY, history, window(120, 2, top=False))['rows']
        self.assertEqual([row['id'] for row in rows], [str(n) for n in range(2, 10)])

    # Finding 2: Up, Down, Enter, s and Escape each rest on a fresh capture whose width tmux measured.
    def test_every_key_rests_on_a_measured_capture(self):
        for width in (120, 60):
            with self.subTest(width=width):
                result, keys, run = self.apply(self.persistent(width), '1', 'persistent', width=width)
                self.assertEqual(keys, ['Up', 'Enter', 'Down', 'Down', 'Down', 's'])
                assert_measured_before_each_key(self, run.calls)

    def test_a_read_without_a_width_stops_the_next_key(self):
        expected = ['Up', 'Enter', 'Down', 'Down', 'Down', 's']
        for after in range(len(expected)):
            with self.subTest(after=expected[:after]):
                result, keys, _ = self.apply(self.persistent(120), '1', 'persistent', widths={after: None})
                self.assertIsInstance(result, model_picker.PickerError)
                self.assertEqual(keys, expected[:after])  # no key, and no Escape either

    def test_a_line_wider_than_the_measured_pane_stops_the_next_key(self):
        expected = ['Up', 'Enter', 'Down', 'Down', 'Down', 's']
        for after in range(len(expected)):
            with self.subTest(after=expected[:after]):
                result, keys, _ = self.apply(self.persistent(120), '1', 'persistent', widths={after: 60})
                self.assertIsInstance(result, model_picker.PickerError)
                self.assertEqual(keys, expected[:after])

    def test_escape_rests_on_a_measured_capture(self):
        frames = [window(120, at, top=True) for at in range(2, 9)] + [window(120, at, top=False) for at in range(9, 1, -1)]
        current = effort_screen(120).replace('Level for GPT-6.3-Astra', 'Level for GPT-6.2-Sol')
        current = current.replace('2. Medium (default)  ', '2. Medium (default) (current)  ')
        current = '\n'.join(line for line in current.split('\n')
                             if not line.startswith('  6. More reasoning') and 'Max and Ultra' not in line)
        run, keys = replay(self, *frames, current, *frames[-1:], '›\n')
        with patch.object(model_picker, 'open_picker'):
            model_picker.options(ENTRY, run=run, sleep=lambda _: None)
        self.assertEqual(keys[-2:], ['Escape', 'Escape'])
        assert_measured_before_each_key(self, run.calls)

    # Finding 4: s sets the row under the cursor, so that row must be a level Tether knows, even without a request.
    def test_no_request_and_the_cursor_on_an_unknown_level_stops_s(self):
        unknown = effort_screen(120, at=5, invented='Turbo')
        frames = [model_screen(120), model_screen(120, at=1), unknown, model_screen(120, at=1), '›\n']
        result, keys, _ = self.apply(frames, '1', None)
        self.assertRegex(str(result), r'"Turbo" effort.*Codex 0\.177\.3')
        self.assertEqual(keys, ['Up', 'Enter', 'Escape', 'Escape'])  # no s; the picker is closed again

    # A model-only change keeps the current level when it is one Tether can confirm.
    def test_a_model_only_change_that_keeps_high(self):
        frames = [model_screen(120), model_screen(120, at=1), effort_screen(120, at=3), RECEIPT.format('high')]
        result, keys, _ = self.apply(frames, '1', None)
        self.assertEqual(result, {'applied': True, 'message': RECEIPT.format('high')[2:].split('\n')[0]})
        self.assertEqual(keys, ['Up', 'Enter', 's'])


class CodexModelWindowCardTest(unittest.TestCase):
    """Finding 5: a verified model window keeps its real numbers through attention() and the /menu write."""

    def attention(self, raw):
        terminal_input._attention_seen.clear()
        plain_screen = terminal_input.ANSI_SGR.sub('', raw)
        terminal_input.attention(ENTRY, plain_screen, False, now=0, styled_screen=raw)
        return terminal_input.attention(ENTRY, plain_screen, False, now=4, styled_screen=raw)

    def test_attention_verifies_each_window(self):
        for width in (120, 60):
            for name, ids, above, below in (('models-top', range(1, 9), False, True),
                                            ('models-back-at-2', range(2, 10), True, False),
                                            ('models-open-at-9', range(2, 10), True, False),
                                            ('models-at-9', range(2, 10), True, False)):
                with self.subTest(width=width, name=name):
                    card = self.attention((FIXTURES / f'{name}-{width}.ansi').read_text(encoding='utf-8'))
                    self.assertRegex(card['menu_verified'] or '', '^[0-9a-f]{64}$')
                    self.assertEqual([option['id'] for option in card['options']], list(ids))
                    self.assertEqual(card['window'], {'above': above, 'below': below})

    def test_the_window_is_part_of_the_revision(self):
        top = (FIXTURES / 'models-top-120.ansi').read_text(encoding='utf-8')
        menu = choice_state.codex_numbered_menu(top)
        self.assertNotEqual(terminal_input.menu_digest(menu), terminal_input.menu_digest(dict(menu, window=None)))
        # Only a model window may start below row 1.
        self.assertIsNone(terminal_input.menu_digest(dict(menu, window=None, options=menu['options'][1:])))

    def test_menu_choose_moves_inside_a_scrolled_window(self):
        for width in (120, 60):
            with self.subTest(width=width):
                card = self.attention((FIXTURES / f'models-back-at-2-{width}.ansi').read_text(encoding='utf-8'))
                keys = []

                def run(argv, **kwargs):
                    if argv[1] == 'send-keys':
                        keys.append(argv[-1])
                        return subprocess.CompletedProcess(argv, 0, stdout='')
                    screen = CODEX_CLOSED if 'Enter' in keys else window(width, 2 + keys.count('Down'), top=False)
                    return subprocess.CompletedProcess(argv, 0, stdout=screen + (f'tether-width={width}\n' if 'display-message' in argv else ''))

                with patch.object(terminal_input, 'verify'):
                    terminal_input.menu_choose(ENTRY, 9, label='GPT-5.6-Luna', revision=card['menu_verified'], run=run,
                                               sleep=lambda _: None)
                self.assertEqual(keys, ['Down'] * 7 + ['Enter'])




CATALOG = [{'slug': slug, 'name': name, 'efforts': [], 'fast': False} for slug, name in (
    ('gpt-6.3-astra', 'GPT-6.3-Astra'), ('gpt-6.2-sol', 'GPT-6.2-Sol'), ('gpt-6.2-astra', 'GPT-6.2-Astra'),
    ('gpt-6.1-terra', 'GPT-6.1 Terra'), ('gpt-6.1-sol', 'GPT-6.1-Sol'), ('gpt-6-astra', 'GPT-6-Astra'),
    ('gpt-6-sol', 'GPT-6-Sol'), ('gpt-6-luna', 'GPT-6-Luna'), ('gpt-5.6-luna', 'GPT-5.6-Luna'))]
TWO_CURRENT = ('  1. GPT-6.3-Astra          ', '  1. GPT-6.3-Astra (current)  ')


def card_of(screen):
    menu = choice_state.codex_numbered_menu(screen)
    return menu, terminal_input.menu_digest(menu)


class CodexReviewRound3Test(unittest.TestCase):
    """Codex review round 2 of b6a3cbd7 (B1337 round 3)."""

    def setUp(self):
        self.enterContext(patch.object(terminal_input, 'verify'))
        self.enterContext(patch.object(model_picker, 'codex_model_total', return_value=None, create=True))

    def apply(self, frames, model, effort, *, label=None, **widths):
        run, keys = replay(self, *frames, **widths)
        with patch.object(model_picker, 'open_picker') as opened:
            try:
                result = model_picker.apply(ENTRY, model, effort, run=run, sleep=lambda _: None, label=label)
            except model_picker.PickerError as error:
                result = error
        return result, keys, opened

    # Finding 1: the Advanced Reasoning step names no model, so Tether refuses Max and Ultra (B1345).
    def test_max_and_ultra_are_refused_before_any_key(self):
        for effort, label, command in (
                ('max', 'GPT-6.3-Astra', '/model gpt-6.3-astra --reasoning=max'),
                ('Ultra', 'GPT-6.1 Terra', '/model gpt-6.1-terra --reasoning=ultra'),
                # A label the catalog does not list gets the general form, never a slug made from the label.
                ('max', 'GPT-7-Nova', '/model <model> --reasoning=max')):
            # A tab whose catalog may not be the installed one: Tether drives the picker, never the typed form (B1345).
            with self.subTest(effort=effort, label=label), patch('codex_level.models', return_value=CATALOG), \
                    patch.object(model_picker, 'installed_codex', return_value=False):
                result, keys, opened = self.apply(['›\n'], '1', effort, label=label)
                self.assertIsInstance(result, model_picker.PickerError)
                self.assertIn('B1345', str(result))
                self.assertIn(command, str(result))
                self.assertIn('Codex 0.177.3', str(result))
                self.assertNotIn('gpt-7-nova', str(result))
                opened.assert_not_called()
                self.assertEqual(keys, [])

    def test_a_model_only_change_on_max_stops_before_more_reasoning(self):
        for width in (120, 60):
            with self.subTest(width=width):
                frames = [model_screen(width), model_screen(width, at=1), effort_screen(width, at=6),
                          model_screen(width, at=1), '›\n']
                result, keys, _ = self.apply(frames, '1', None, width=width)
                self.assertIsInstance(result, model_picker.PickerError)
                self.assertIn('B1345', str(result))
                self.assertEqual(keys, ['Up', 'Enter', 'Escape', 'Escape'])  # no Enter on More reasoning, no s

    def test_confirm_refuses_s_on_the_advanced_panel(self):
        panel = model_picker.codex_panel(ADVANCED)
        expected = {'id': '1', 'selected': 'Max', 'kind': 'advanced', 'model_label': 'GPT-6.3-Astra',
                    'signature': model_picker.codex_signature(panel)}
        run, keys = replay(self, ADVANCED, RECEIPT.format('max'))
        with self.assertRaisesRegex(model_picker.PickerError, 'B1345'):
            model_picker.confirm_choice(ENTRY, expected, 'max', run, lambda _: None)
        self.assertEqual(keys, [])

    def test_the_advanced_card_takes_no_enter(self):
        _, revision = card_of(ADVANCED)
        # With the cursor on Ultra the hint reads "enter apply": no card verifies, and the screen still takes no key.
        self.assertIsNone(choice_state.codex_numbered_menu(ADVANCED_ULTRA))
        for screen, message in ((ADVANCED, 'B1345'), (ADVANCED_ULTRA, 'changed')):
            for width in (120, 60):
                with self.subTest(width=width, cursor=screen[60:90]):
                    run, keys = replay(self, screen, screen, width=width)
                    with self.assertRaisesRegex(terminal_input.MenuChanged, message):
                        terminal_input.menu_choose(ENTRY, 1, label='Max', revision=revision, run=run,
                                                   sleep=lambda _: None)
                    self.assertEqual(keys, [])

    # Finding 2: /menu, /pick and the card's Cancel rest on a measured capture of the whole card, bound to its revision.
    def test_menu_choose_needs_a_whole_card_or_a_measured_composer_after_enter(self):
        framed = plain(FIXTURES.parent / 'codex_0.180.0_plan_mode' / 'idle-120.ansi')
        frames = [window(120, 2 + k, top=False) for k in range(8)]
        _, revision = card_of(frames[0])
        # A redraw of the same list that lost its row 8, and a framed composer on a capture with no pane width.
        clipped = re.sub(r'\n  9\. [^\n]*', '', window(120, 8, top=False))
        self.assertNotEqual(clipped, window(120, 8, top=False))
        self.assertIsNotNone(terminal_input.verified_numbered_menu(ENTRY, clipped))  # reads as another menu
        for name, after, widths in (('clipped list', clipped, None), ('unmeasured composer', framed, {8: None})):
            # The installed Codex lists 9 models, so rows 2-8 with no ↓ mark are not the whole list.
            with self.subTest(name), patch.object(model_picker, 'codex_model_total', return_value=9):
                run, keys = replay(self, *frames, after, widths=widths)
                with self.assertRaisesRegex(terminal_input.DeliveryUncertain, 'question close'):
                    terminal_input.menu_choose(ENTRY, 9, label='GPT-5.6-Luna', revision=revision, run=run,
                                               sleep=lambda _: None)
                self.assertEqual(keys[-1], 'Enter')
        run, keys = replay(self, *frames, framed)
        self.assertIsNone(terminal_input.menu_choose(ENTRY, 9, label='GPT-5.6-Luna', revision=revision, run=run,
                                                     sleep=lambda _: None))

    def test_menu_choose_rests_each_key_on_a_measured_card(self):
        for width in (120, 60):
            frames = [window(width, 2 + k, top=False) for k in range(8)] + [CODEX_CLOSED]
            _, revision = card_of(frames[0])
            with self.subTest(width=width, case='measured'):
                run, keys = replay(self, *frames, width=width)
                terminal_input.menu_choose(ENTRY, 9, label='GPT-5.6-Luna', revision=revision, run=run,
                                           sleep=lambda _: None)
                self.assertEqual(keys, ['Down'] * 7 + ['Enter'])
                assert_measured_before_each_key(self, run.calls)
            for after in (0, 3, 7):
                for size in (None, width // 2):
                    with self.subTest(width=width, after=after, size=size):
                        run, keys = replay(self, *frames, width=width, widths={after: size})
                        with self.assertRaises(RuntimeError):
                            terminal_input.menu_choose(ENTRY, 9, label='GPT-5.6-Luna', revision=revision, run=run,
                                                       sleep=lambda _: None)
                        self.assertEqual(keys, ['Down'] * after)

    def test_cancel_needs_the_revision_of_a_measured_card(self):
        for width in (120, 60):
            for screen in (window(width, 2, top=False), effort_screen(width), ADVANCED):
                _, revision = card_of(screen)
                case = dict(width=width, heading=choice_state.codex_numbered_menu(screen)['question'])
                with self.subTest(**case, case='bound Escape'):
                    run, _ = replay(self, screen, width=width)
                    terminal_input.codex_key_check(ENTRY, 'Escape', revision, run)
                for key, given, size in (('Escape', None, width), ('Escape', 'f' * 64, width),
                                         ('Escape', revision, None), ('Escape', revision, 20),
                                         ('Enter', revision, width), ('Down', None, width), ('2', revision, width)):
                    with self.subTest(**case, key=key, revision=given and given[:4], size=size):
                        run, _ = replay(self, screen, width=size)
                        with self.assertRaises(terminal_input.MenuChanged):
                            terminal_input.codex_key_check(ENTRY, key, given, run)
        # Other screens keep their keys: the composer, and a Codex menu that is not the model picker.
        run, _ = replay(self, (COMPOSER / 'idle-120.ansi').read_text())
        terminal_input.codex_key_check(ENTRY, 'Enter', None, run)

    # Finding 3: one structural check for the panel and the card, and the count from the installed Codex's catalog.
    def test_two_current_markers_refuse_the_panel_and_the_card(self):
        for width in (120, 60):
            with self.subTest(width=width):
                broken = window(width, 2, top=True).replace(*TWO_CURRENT)
                self.assertIn('GPT-6.3-Astra (current)', broken)
                self.assertIsNone(model_picker.codex_panel(broken))
                self.assertIsNone(choice_state.codex_numbered_menu(broken))
                result, keys, _ = self.apply([broken], '1', 'high', width=width)
                self.assertIsInstance(result, model_picker.PickerError)
                self.assertEqual(keys, [])

    def test_nine_rows_refuse_the_card(self):
        for width in (120, 60):
            with self.subTest(width=width):
                top, back = window(width, 2, top=True), window(width, 2, top=False)
                ninth = back[back.index('  9. '):back.index('  enter select')]
                broken = top.replace('↓\n', ninth + '↓\n')
                self.assertIsNone(choice_state.codex_numbered_menu(broken))
                self.assertIsNone(model_picker.codex_panel(broken))

    def test_the_catalog_count_binds_the_scroll_marks(self):
        for width in (120, 60):
            top, back = window(width, 2, top=True), window(width, 2, top=False)
            cases = ((top, 9, True), (top.replace('\n↓\n', '\n'), 9, False), (top, 8, False),
                     (back, 9, True), (back, 10, False), (top.replace('\n↓\n', '\n'), None, True))
            for screen, total, ok in cases:
                with self.subTest(width=width, rows=screen.count('\n  ') and screen[-200:-150], total=total):
                    entry = dict(ENTRY, codex_model_total=total) if total else ENTRY
                    run, _ = replay(self, screen, width=width)
                    self.assertEqual(bool(model_picker.picker_screen(entry, run)), ok)
                    model_picker.codex_model_total.return_value = total
                    run, keys = replay(self, screen, screen, width=width)
                    menu, revision = card_of(screen)
                    if revision is None:
                        continue
                    if ok:
                        terminal_input.codex_key_check(ENTRY, 'Escape', revision, run)
                    else:
                        with self.assertRaises(terminal_input.MenuChanged):
                            terminal_input.codex_key_check(ENTRY, 'Escape', revision, run)
            model_picker.codex_model_total.return_value = None

    def test_apply_reads_the_count_once_and_holds_the_list_to_it(self):
        broken = window(120, 2, top=True).replace('\n↓\n', '\n')
        model_picker.codex_model_total.return_value = 9
        result, keys, _ = self.apply([broken], '1', 'high')
        self.assertIsInstance(result, model_picker.PickerError)
        self.assertEqual(keys, [])
        model_picker.codex_model_total.assert_called_once()

    def test_model_total_follows_the_installed_codex(self):
        import codex_models
        self.enterContext(patch.object(model_picker, 'codex_model_total', MODEL_TOTAL))
        self.assertIsNotNone(MODEL_TOTAL)
        with patch.object(codex_models, 'installed_version', return_value='0.177.3'), \
                patch('codex_level.models', return_value=CATALOG):
            self.assertEqual(model_picker.codex_model_total(ENTRY), 9)
            # A profile tab reads another catalog, and another Codex version another list: no count.
            self.assertIsNone(model_picker.codex_model_total(dict(ENTRY, codex_profile='work')))
            self.assertIsNone(model_picker.codex_model_total(dict(ENTRY, agent_version='0.172.0')))
            self.assertIsNone(model_picker.codex_model_total(dict(ENTRY, agent_version=None)))
        with patch.object(codex_models, 'installed_version', return_value='0.177.3'), \
                patch('codex_level.models', return_value=[]), \
                self.assertRaisesRegex(model_picker.PickerError, 'model list'):
            model_picker.codex_model_total(ENTRY)

    # Finding 4: Show more on the scrolled card is a bound write on the verified numbered card.
    def test_show_more_on_each_window(self):
        for width in (120, 60):
            for then, frames, expected in (
                    ('Up', [window(width, 2, top=False)] * 2, ['Up']),
                    ('Down', [window(width, 2 + k, top=True) for k in range(8)], ['Down'] * 7)):
                menu, revision = card_of(frames[0])
                labels = [terminal_input.picker_row_key(option) for option in menu['options']]
                row = 0 if then == 'Up' else len(labels) - 1
                with self.subTest(width=width, then=then):
                    run, keys = replay(self, *frames, width=width)
                    terminal_input.picker_choose(ENTRY, row, labels, then=then, run=run, sleep=lambda _: None,
                                                 heading='Select Model and Effort', revision=revision)
                    self.assertEqual(keys, expected)
                    assert_measured_before_each_key(self, run.calls)
                for given, size in ((None, width), (revision, None), ('f' * 64, width)):
                    with self.subTest(width=width, then=then, revision=given and given[:4], size=size):
                        run, keys = replay(self, *frames, width=size)
                        with self.assertRaises(RuntimeError):
                            terminal_input.picker_choose(ENTRY, row, labels, then=then, run=run, sleep=lambda _: None,
                                                         heading='Select Model and Effort', revision=given)
                        self.assertEqual(keys, [])


# The Usage menu with a model heading in the chat above it: the replay from Codex review round 3 #3.
USAGE_BELOW_HEADING = ('• The panel has this heading:\n\n  Select Model and Effort\n\n  Usage\n\n'
                       '› 1. View analytics\n  2. Redeem reset\n\n  enter open · esc back\n')


class CodexReviewRound4Test(unittest.TestCase):
    """Codex review round 3 of 7b6ecf3c: raw keys look at the active popup only (#3, the false positive)."""

    def setUp(self):
        self.enterContext(patch.object(terminal_input, 'verify'))
        self.enterContext(patch.object(model_picker, 'codex_model_total', return_value=None, create=True))

    def test_a_model_heading_in_the_chat_does_not_block_another_menu(self):
        for heading in ('Select Model and Effort', 'Select Reasoning Level for GPT-6.3-Astra', 'Advanced Reasoning'):
            screen = USAGE_BELOW_HEADING.replace('Select Model and Effort', heading)
            menu, revision = card_of(screen)
            self.assertEqual(menu['question'], 'Usage')
            self.assertFalse(terminal_input.codex_picker_shown(screen))
            bound = terminal_input.codex_screen_binding(ENTRY, screen)  # the card the user saw (B1334)
            for key in ('Escape', 'Enter', 'Down'):
                with self.subTest(heading=heading, key=key):
                    run, _ = replay(self, screen)
                    terminal_input.codex_key_check(ENTRY, key, None, run, screen_prompt=bound)
            with self.subTest(heading=heading, write='menu Enter'):
                run, keys = replay(self, screen, CODEX_CLOSED)
                terminal_input.menu_choose(ENTRY, 1, label='View analytics', revision=revision, run=run,
                                           sleep=lambda _: None)
                self.assertEqual(keys, ['Enter'])

    def test_the_model_picker_popup_is_still_found(self):
        broken = window(120, 2, top=True).replace(*TWO_CURRENT)
        for width in (120, 60):
            for screen in (window(width, 2, top=True), window(width, 9, top=False), effort_screen(width), ADVANCED,
                           ADVANCED_ULTRA, broken):
                with self.subTest(width=width, screen=screen[-60:]):
                    self.assertTrue(terminal_input.codex_picker_shown(screen))
                    menu = choice_state.codex_numbered_menu(screen)
                    revision = menu and terminal_input.menu_digest(menu)
                    for key, given in (('Enter', None), ('Down', None), ('Enter', revision), ('Escape', None)):
                        run, _ = replay(self, screen, width=width)
                        with self.assertRaises(terminal_input.MenuChanged):
                            terminal_input.codex_key_check(ENTRY, key, given, run)
                    if revision:
                        run, _ = replay(self, screen, width=width)
                        terminal_input.codex_key_check(ENTRY, 'Escape', revision, run)


MODEL_TOTAL = model_picker.__dict__.get('codex_model_total')


class CodexOpenerWidthTest(unittest.TestCase):
    """Finding 5: the Codex 0.172.0 opener (no frame rules) writes /model and Enter only on measured captures."""

    def setUp(self):
        folder = FIXTURES.with_name('codex_0.172.0_model')
        self.idle = (folder / 'fresh_default_60.ansi').read_text(encoding='utf-8')
        self.typed = plain(folder / 'fresh_default_60.ansi').split('› Ask Codex to do anything')[0] + '› /model\n'
        self.keys = []
        for name, value in (('verify', None), ('live_status', {'state': 'Idle'}), ('empty_prompt', [])):
            self.enterContext(patch.object(terminal_input, name, return_value=value))

    def fake(self, measured):
        def run(argv, **kwargs):
            if argv[1] == 'send-keys':
                self.keys.append(argv[-1])
                return subprocess.CompletedProcess(argv, 0, stdout='')
            screen = self.typed if self.keys else self.idle
            if '-e' not in argv:
                screen = terminal_input.ANSI_SGR.sub('', screen)
            if 'display-message' in argv and measured('-e' in argv):
                screen += 'tether-width=60\n'
            return subprocess.CompletedProcess(argv, 0, stdout=screen)
        return run

    def open(self, run):
        entry = dict(ENTRY, agent_version='0.172.0')
        with self.assertRaises(model_picker.PickerError) as caught:
            model_picker.open_picker(entry, run=run, sleep=lambda _: None)  # the fake never draws the picker
        return str(caught.exception)

    def test_both_writes_on_measured_captures(self):
        self.open(self.fake(lambda styled: True))
        self.assertEqual(self.keys, ['/model', 'Enter'])

    def test_no_width_before_the_command_sends_nothing(self):
        # Only the styled captures, the ones that authorize /model and Enter, lose the width.
        self.open(self.fake(lambda styled: not styled))
        self.assertEqual(self.keys, [])

    def test_no_width_on_the_typed_command_sends_no_enter(self):
        message = self.open(self.fake(lambda styled: not (styled and self.keys)))
        self.assertEqual(self.keys, ['/model'])
        self.assertIn('Could not verify /model', message)


if __name__ == '__main__':
    unittest.main()

"""Replay Claude Code 2.1.332 model picker frames without touching a terminal."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from pathlib import Path
import re
import subprocess
import unittest

import model_picker


FIXTURES = Path(__file__).parent / 'fixtures' / 'claude_2.1.332_model_picker'
ROW = re.compile(r'^  [ ❯] (?:\d+\.|▸) ', re.M)
ENTRY = {'agent': 'claude', 'id': '%1', 'agent_version': '2.1.332'}
LEVELS = ['Low', 'Medium', 'High', 'Xhigh', 'Max']


def short_frames():
    # The capture starts at row 2 and wraps from More to row 1 on the last Down.
    return [(FIXTURES / f'short_80x24_step{step}.txt').read_text() for step in (5, 0, 1, 2, 3, 4)]


def window_frames(visible_rows, *, more=True):
    tall = (FIXTURES / 'tall_120x40.txt').read_text()
    more_selected = (FIXTURES / 'tall_120x40_more.txt').read_text()
    rows = [line for line in tall.splitlines() if ROW.match(line)]
    if not more:
        rows.pop()
    frames = []
    for selected in range(len(rows)):
        start = max(0, selected - visible_rows + 1)
        end = start + visible_rows
        window = ['    ↑ %d more' % start] if start else []
        for index, line in enumerate(rows[start:end], start):
            window.append(line[:2] + ('❯' if index == selected else ' ') + line[3:])
        if end < len(rows):
            window.append('    ↓ %d more' % (len(rows) - end))
        template = more_selected if more and selected == len(rows) - 1 else tall
        first, *_, last = ROW.finditer(template)
        frames.append(template[:first.start()] + '\n'.join(window) + template[template.index('\n', last.end()):])
    return frames


class Pane:
    def __init__(self, frames, at=2):
        self.frames, self.at = frames, at
        self.effort = 1
        self.keys = []

    def __call__(self, argv, **kwargs):
        if argv[1] == 'send-keys':
            key = argv[-1]
            self.keys.append(key)
            if key in ('Down', 'Up'):
                offset = 1 if key == 'Down' else -1
                self.at = (self.at - 1 + offset) % len(self.frames) + 1
            elif key in ('Left', 'Right'):
                self.effort += 1 if key == 'Right' else -1
            else:
                raise AssertionError(f'Unexpected key {key}')
        text = self.frames[self.at - 1].replace('Medium effort (default)', f'{LEVELS[self.effort]} effort')
        return subprocess.CompletedProcess(argv, 0, stdout=text)


class ClaudeModelWindowTests(unittest.TestCase):
    def check_lap(self, frames):
        pane = Pane(frames)
        result = model_picker.claude_options(ENTRY, pane, lambda _: None)
        self.assertEqual([row['label'] for row in result['models']],
                         ['Default (recommended)', 'Opus 5.5', 'Fable 5.2', 'Sonnet 5.5', 'Haiku 5.5'])
        self.assertEqual([row for row in result['models'] if row['current']],
                         [{'id': '2', 'label': 'Opus 5.5', 'current': True}])
        self.assertEqual(result['efforts'], [level.lower() for level in LEVELS])
        self.assertEqual(pane.at, 2)
        self.assertEqual(pane.keys, ['Down'] * len(frames) + ['Left'] + ['Right'] * 4)

    def test_full_lap_in_captured_short_pane(self):
        self.check_lap(short_frames())

    def test_full_lap_in_two_row_window(self):
        self.check_lap(window_frames(2))

    def test_full_lap_in_tall_pane(self):
        frames = window_frames(6)
        frames[1] = (FIXTURES / 'tall_120x40.txt').read_text()
        frames[5] = (FIXTURES / 'tall_120x40_more.txt').read_text()
        self.check_lap(frames)

    def test_window_without_more_settles_at_the_last_model(self):
        frames = window_frames(2, more=False)
        self.check_lap(frames)
        pane = Pane(frames, at=1)
        result = model_picker.claude_apply(ENTRY, '5', None, pane, lambda _: None)
        self.assertEqual((result['id'], result['selected']), ('5', 'Haiku 5.5'))
        self.assertEqual(pane.keys, ['Up'])

    def test_up_wraps_from_first_row_to_more(self):
        pane = Pane(short_frames(), at=1)
        cursor, _ = model_picker.claude_start(ENTRY, pane, lambda _: None)
        self.assertIsNone(cursor.model_count)
        view = cursor.step('Up')
        self.assertEqual((view['marked'], cursor.model_count, view['effort']), (6, 5, None))
        self.assertEqual(pane.keys, ['Up'])

    def test_apply_reaches_hidden_model_without_a_lap(self):
        pane = Pane(short_frames())
        result = model_picker.claude_apply(ENTRY, '5', 'high', pane, lambda _: None, label='Haiku 5.5')
        self.assertEqual(result, {'moved': True, 'id': '5', 'selected': 'Haiku 5.5', 'effort': 'high'})
        self.assertEqual(pane.keys, ['Down', 'Down', 'Down', 'Right'])

    def test_apply_refuses_final_position_when_it_is_more(self):
        pane = Pane(short_frames(), at=1)
        with self.assertRaisesRegex(model_picker.PickerError, 'That choice is not in the list'):
            model_picker.claude_apply(ENTRY, '6', None, pane, lambda _: None)
        self.assertEqual(pane.keys, ['Up'])

    def test_lap_refuses_a_changed_total(self):
        frames = short_frames()
        frames[3] = frames[3].replace('↓ 2 more', '↓ 3 more')
        pane = Pane(frames)
        with self.assertRaisesRegex(model_picker.PickerError, r'Claude Code 2\.1\.332 may have changed the model picker'):
            model_picker.claude_options(ENTRY, pane, lambda _: None)
        self.assertEqual(pane.keys, ['Down', 'Down'])

    def test_frame_refuses_an_incorrect_up_hint(self):
        frames = short_frames()
        frames[3] = frames[3].replace('↑ 1 more', '↑ 2 more').replace('↓ 2 more', '↓ 1 more')
        pane = Pane(frames, at=4)
        with self.assertRaisesRegex(model_picker.PickerError, r'Claude Code 2\.1\.332 may have changed the model picker'):
            model_picker.claude_options(ENTRY, pane, lambda _: None)
        self.assertEqual(pane.keys, [])

    def test_look_keeps_a_settled_count_and_refuses_a_change(self):
        frames = short_frames()
        bottom = frames[5].replace('❯ ▸', '  ▸').replace('  5.', '❯ 5.')
        frames[4], hidden = bottom, frames[4]
        pane = Pane(frames, at=5)
        cursor, _ = model_picker.claude_start(ENTRY, pane, lambda _: None)
        self.assertEqual(cursor.model_count, 5)
        cursor.look(hidden)
        self.assertEqual(cursor.model_count, 5)
        with self.assertRaisesRegex(model_picker.PickerError, 'changed unexpectedly'):
            cursor.look(bottom.replace('▸   More models', '6.  Another model'))
        self.assertEqual(pane.keys, [])

    def test_lap_refuses_a_cursor_that_skips_a_position(self):
        frames = short_frames()
        frames[2] = frames[3]
        pane = Pane(frames)
        with self.assertRaisesRegex(model_picker.PickerError, 'changed unexpectedly'):
            model_picker.claude_options(ENTRY, pane, lambda _: None)
        self.assertEqual(pane.keys, ['Down'])

    def test_clipped_or_empty_hint_refuses_before_any_key(self):
        for broken in ('    ↓ 3 mor…', '    ↓ 0 more'):
            with self.subTest(broken=broken):
                frames = short_frames()
                frames[0] = frames[0].replace('    ↓ 3 more', broken)
                frames[1] = frames[1].replace('    ↓ 3 more', broken)
                pane = Pane(frames)
                with self.assertRaisesRegex(model_picker.PickerError, r'Claude Code 2\.1\.332 may have changed'):
                    model_picker.claude_apply(ENTRY, '3', None, pane, lambda _: None)
                self.assertEqual(pane.keys, [])

    def test_step_checks_the_window_on_the_frame_that_sends_the_key(self):
        pane = Pane(short_frames())
        cursor, _ = model_picker.claude_start(ENTRY, pane, lambda _: None)
        pane.frames[1] = pane.frames[1].replace('↓ 3 more', '↓ 4 more')
        with self.assertRaises(model_picker.PickerError):
            cursor.step('Up')
        self.assertEqual(pane.keys, [])

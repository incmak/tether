"""B1699: Codex puts the Plan mode label on the right of the hint row, alone while a draft is typed. Tether must verify
that box, before a send and after Enter, and press no key on a row that differs. Real captures:
fixtures/codex_*_plan_mode/."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from pathlib import Path
import unittest
from unittest.mock import patch

from own_time import own_time

import model_picker
import terminal_input
from test_codex_0177_draft import CODEX
from test_codex_no_hint import Screen, cursor, plain

VERSIONS = ('0.177.3', '0.180.0')
STATES = ('idle', 'draft', 'busy', 'busydraft', 'after', 'afterdraft', 'send-draft', 'send-sent')
MESSAGE = 'Reply with the single word OK.'


def load(version, state, width):
    folder = Path(__file__).with_name('fixtures') / f'codex_{version}_plan_mode'
    return (folder / f'{state}-{width}.ansi').read_text(encoding='utf-8')


def with_last_row(screen, row):
    lines = screen.split('\n')
    last = max(index for index, line in enumerate(lines) if 'Plan mode' in line)
    return '\n'.join([*lines[:last], row, *lines[last + 1:]])


class Sent(Screen):
    """Shows the real screen after Enter."""

    def __init__(self, before, draft, after, width):
        super().__init__(before, width, draft)
        self.after = after

    def __call__(self, command, **kwargs):
        result = super().__call__(command, **kwargs)
        if command[1] == 'send-keys' and command[-1] == 'Enter':
            self.typed, self.state = self.after, (1, 1, *cursor(self.after, self.width))
        return result


class CodexPlanModeTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(terminal_input, 'verify'))
        self.enterContext(patch.object(terminal_input, 'small_pane_reason', return_value=None))
        self.now = 1000.0
        self.enterContext(own_time(terminal_input, monotonic=lambda: self.now, sleep=self.sleep))

    def sleep(self, seconds):
        self.now += max(seconds, .01)

    def send(self, version, width, before=None, draft=None, after=None):
        run = Sent(before or load(version, 'idle', width), draft or load(version, 'send-draft', width),
                   after or load(version, 'send-sent', width), width)
        try:
            with patch('agents.codex_recheck', return_value=None):
                terminal_input.submit(dict(CODEX, agent_version=version), MESSAGE, run)
        finally:
            self.keys, self.pastes, self.pasted = run.keys, run.pastes, run.pasted

    def test_every_capture_is_a_verified_box(self):
        for version in VERSIONS:
            for state in STATES:
                for width in (40, 120):
                    with self.subTest(version=version, state=state, width=width):
                        styled = load(version, state, width).split('\n')
                        lines = plain(load(version, state, width))
                        start = terminal_input.codex_composer_row(lines, width)
                        self.assertIsNotNone(start)
                        self.assertIsNotNone(terminal_input._codex_draft_end(lines, styled, start, width=width))

    def test_a_message_is_sent_with_one_enter(self):
        for version in VERSIONS:
            for width in (40, 120):
                with self.subTest(version=version, width=width):
                    self.send(version, width)
                    self.assertEqual(self.pastes, [MESSAGE])
                    self.assertEqual(self.keys.count('Enter'), 1)

    def test_a_row_that_does_not_match_gets_no_key(self):
        before = load('0.180.0', 'idle', 40)
        self.assertEqual(plain(before)[-1], '  ← for agents                Plan mode')
        for row in ('  ← for agentsPlan mode', '  ← for agents Plan mode x', '  ← for agents x Plan mode',
                    '  ← for agents     Plan model', '  for agents      Plan mode',
                    '  ← for agents     Plan mode · ⚠ warning · f2', '  ← for agents     Plan mode ⚠1',
                    ' \x1b[38;5;5mPlan mode\x1b[39m', '  · \x1b[38;5;5mPlan mode\x1b[39m', ' · \x1b[38;5;5mPlan mode\x1b[39m',
                    '  \x1b[1m←\x1b[0m for agents   ·   \x1b[38;5;5mPlan mode\x1b[39m',
                    '  \x1b[1m←\x1b[0m for agents  \x1b[38;5;5mPlan mode\x1b[39m  ⚠ 1 · f2',
                    '                \x1b[38;5;5mPlan mode\x1b[39m'):  # bare: a popup or a disabled composer
            with self.subTest(row=row):
                with self.assertRaises(RuntimeError):
                    self.send('0.180.0', 40, before=with_last_row(before, row))
                self.assertEqual((self.keys, self.pasted), ([], False))

    def verdicts(self, screen):
        lines, styled = plain(screen), screen.split('\n')
        start = max(index for index, line in enumerate(lines) if line.startswith('›'))
        return (terminal_input.codex_composer_row(lines, 120),
                *(terminal_input._codex_draft_end(lines, styled, start, width=120, cursor=cursor(screen, 120), menu=menu)
                  is not None for menu in (False, True, 'command', 'arguments', 'after-space')),
                terminal_input.codex_input_box(lines, start, start + 1, slash_menu=True, width=120))

    def test_an_open_popup_reads_as_it_does_in_normal_mode(self):
        for version in VERSIONS:
            for name in ('model', 'status', 'at'):
                with self.subTest(version=version, popup=name):
                    screen = load(version, f'popup-{name}', 120)
                    self.assertEqual(plain(screen)[-1].strip(), 'Plan mode')
                    plan = self.verdicts(screen)
                    self.assertEqual(plan[1:], self.verdicts(load(version, f'popup-normal-{name}', 120))[1:])
                    if name == 'at':
                        self.assertEqual(plan[:-1], (None, False, False, False, False, False))

    def test_the_reasoning_panels_read_with_the_hint_of_either_mode(self):
        for version, hint in (('0.177.3', 'enter default'), ('0.180.0', 'enter scope')):
            for width in (40, 120):
                for name, kind in (('picker-effort', 'effort'), ('picker-advanced', 'advanced')):
                    with self.subTest(version=version, width=width, panel=name):
                        screen = '\n'.join(plain(load(version, name, width))).rstrip()
                        self.assertTrue(screen.endswith(f'{hint} · s session · esc back'))
                        self.assertEqual(model_picker.codex_kind(screen), kind)

    def test_the_scope_prompt_gets_no_key(self):
        screen = '\n'.join(plain(load('0.180.0', 'picker-scope', 120)))
        self.assertIn('Apply reasoning change', screen)
        self.assertIsNone(model_picker.codex_kind(screen))

    def test_a_change_in_plan_mode_says_where_the_level_applies(self):
        for plan_mode, note in ((True, model_picker.CODEX_PLAN_NOTE), (False, None)):
            with self.subTest(plan_mode=plan_mode), \
                    patch.object(model_picker, 'codex_model_total', return_value=None), \
                    patch.object(model_picker, 'open_picker',
                                 lambda entry, *args: entry.update(codex_plan_mode=plan_mode)), \
                    patch.object(model_picker, 'close'), \
                    patch.dict(model_picker.APPLY, codex=lambda *args, **kwargs: {}), \
                    patch.object(model_picker, 'confirm_choice', return_value={'applied': True}):
                self.assertEqual(model_picker.apply(dict(CODEX), '1').get('note'), note)

    def test_a_bare_label_under_a_hint_is_refused(self):
        rows = ['─' * 40, '› Ask Codex to do anything', '─' * 40, '  probe-1 medium · /tmp/wsample00', '  ← for agents',
                ' ' * 31 + 'Plan mode']
        self.assertIsNone(terminal_input.codex_composer_row(rows, 40))
        self.assertFalse(terminal_input.codex_input_box(rows, 1, 2, width=40))

    def test_typed_text_that_spells_the_label_is_not_a_footer(self):
        for version in VERSIONS:
            with self.subTest(version=version):
                screen = load(version, 'draft', 120)
                row = plain(screen)[-1]  # the label alone, without the color Codex gives it
                self.assertEqual(row.strip(), 'Plan mode (shift+tab to cycle)')
                with self.assertRaises(RuntimeError):
                    self.send(version, 120, before=with_last_row(screen, row))
                self.assertEqual((self.keys, self.pasted), ([], False))

    def test_an_unknown_screen_after_enter_is_not_reported_as_sent(self):
        after = load('0.180.0', 'send-sent', 120).replace('for agents', 'for others')
        with self.assertRaises(terminal_input.DeliveryUncertain):
            self.send('0.180.0', 120, after=after)
        self.assertEqual(self.keys.count('Enter'), 1)

    def test_the_queue_hint_beside_the_label_means_working(self):
        for version in VERSIONS:
            for width in (40, 120):
                with self.subTest(version=version, width=width):
                    footer = plain(load(version, 'busydraft', width))[-1]
                    self.assertTrue(terminal_input.codex_screen_working('› words\n\n' + footer))
                    rows = ['  Worked for 5s • 12:00', '', '› words', '', '  GPT-6.2-Sol medium · ~/x · Context 0% used', footer]
                    idle = lambda last: terminal_input._idle_status_rows(
                        'codex', '\n'.join([*rows[:-1], last]), {'~/x'}, 'x', 'main', 120)
                    self.assertTrue(idle('  ? for shortcuts'))  # without this baseline the next line proves nothing
                    self.assertFalse(idle(footer))


if __name__ == '__main__':
    unittest.main()

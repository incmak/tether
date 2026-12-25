"""B1334: a raw Codex key or typed text lands only on the screen the user acted on."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import unittest
from pathlib import Path
from unittest.mock import patch

import terminal_input as terminal

FIXTURES = Path(__file__).parent / 'fixtures'
ENTRY = {'id': '%1', 'agent': 'codex'}


def frame(folder, name):
    return (FIXTURES / folder / f'{name}.ansi').read_text(), int(name.rsplit('-', 1)[1])


class Pane:
    def __init__(self, *frames):
        self.frames, self.keys = list(frames), []

    def __call__(self, command, **kwargs):
        if 'send-keys' in command:
            self.keys.append(command[-1])
            return type('R', (), {'stdout': ''})()
        styled, width = self.frames.pop(0) if len(self.frames) > 1 else self.frames[0]
        if 'tether-width=#{pane_width}' in command:
            styled += f'tether-width={width}\n'
        return type('R', (), {'stdout': styled})()


@patch.object(terminal, 'verify', lambda *a, **k: None)
class CodexKeyBindingTests(unittest.TestCase):
    def setUp(self):
        self.idle = [frame('codex_0.177.3_composer', f'idle-{width}') for width in (120, 60)]
        self.working = frame('codex_0.177.3_composer', 'working-120')
        self.approval = [frame('codex_0.177.3_approval', f'approval-{width}') for width in (120, 60)]

    def bound(self, screen):
        return terminal.codex_screen_binding(ENTRY, terminal.prompt_actions.plain(screen[0]))

    def test_a_key_from_the_chat_needs_the_composer(self):
        for screen in self.idle:
            pane = Pane(screen)
            terminal.codex_key_check(ENTRY, 'Enter', None, pane)
        for screen in self.approval:  # the dialog opened after the page was drawn
            for key in ('Enter', 'Escape', 'y'):
                with self.subTest(key=key, width=screen[1]), self.assertRaises(terminal.MenuChanged):
                    terminal.codex_key_check(ENTRY, key, None, Pane(screen))
            terminal.codex_key_check(ENTRY, 'C-c', None, Pane(screen))  # Ctrl+C confirms nothing

    def test_a_card_key_needs_the_screen_of_that_card(self):
        wide, narrow = self.approval
        terminal.codex_key_check(ENTRY, 'Enter', None, Pane(wide), screen_prompt=self.bound(wide))
        for now in (self.idle[0], self.working):
            with self.subTest(now=now[1]), self.assertRaises(terminal.MenuChanged):
                terminal.codex_key_check(ENTRY, 'Enter', None, Pane(now), screen_prompt=self.bound(wide))
        moved = (wide[0].replace('›', ' ', 1), 120)
        with self.assertRaises(terminal.MenuChanged):
            terminal.codex_key_check(ENTRY, 'Enter', None, Pane(moved), screen_prompt=self.bound(wide))

    def test_stop_presses_escape_only_into_a_working_composer(self):
        pane = Pane(self.working)
        terminal.stop_codex(ENTRY, pane)
        self.assertEqual(pane.keys, ['Escape'])
        for screen in (*self.idle, *self.approval):
            pane = Pane(screen)
            with self.subTest(width=screen[1]), self.assertRaises(terminal.MenuChanged):
                terminal.stop_codex(ENTRY, pane)
            self.assertEqual(pane.keys, [])
        # Codex hides its status row while a reply streams: the transcript proves the turn.
        pane = Pane(self.idle[0])
        with patch.object(terminal, 'transcript_busy', return_value=True):
            terminal.stop_codex(ENTRY, pane)
        self.assertEqual(pane.keys, ['Escape'])

    def test_typed_text_sends_no_enter_into_a_dialog(self):
        pane = Pane(self.approval[0])
        with self.assertRaises(terminal.MenuChanged):
            terminal.type_text(ENTRY, 'y', enter=True, run=pane)
        self.assertEqual(pane.keys, [])
        # The dialog opens between the text and Enter.
        pane = Pane(self.idle[0], self.idle[0], self.idle[0], self.approval[0])
        with self.assertRaises(terminal.MenuChanged):
            terminal.type_text(ENTRY, 'hi', enter=True, run=pane)
        self.assertEqual(pane.keys, ['hi'])

    def test_typed_text_never_reaches_a_model_card(self):
        for width in (120, 60):
            screen = frame('codex_0.177.3_composer', f'model-menu-{width}')
            pane = Pane(screen)
            with self.subTest(width=width), self.assertRaises(terminal.MenuChanged):
                terminal.type_text(ENTRY, 's', enter=True, run=pane, screen_prompt=self.bound(screen))
            self.assertEqual(pane.keys, [])


if __name__ == '__main__':
    unittest.main()

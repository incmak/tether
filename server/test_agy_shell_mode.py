"""B1288: Antigravity 1.6.4 and messages that start with "!". A pasted "!" stays a normal draft, so it sends. A typed "!"
opens agy's bash mode, and Tether must refuse that box: it is not empty, and a plain message there would run in a shell."""
import unittest_isolated  # noqa: F401
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import terminal_input as terminal

FIXTURES = Path(__file__).with_name('fixtures') / 'antigravity_1.6.4_shell_mode'
ENTRY = {'id': '%1', 'agent': 'antigravity', 'agent_version': '1.6.4'}
PASTED = {
    'pasted_120': '!echo hi', 'pasted_40': '!echo hi',
    'pasted_long_59': '!echo ' + ' '.join(f'w{n:02}' for n in range(1, 31)),
    'pasted_long_40': '!echo ' + ' '.join(f'w{n:02}' for n in range(1, 11)),
}
SHELL = ('shell_empty_120', 'shell_text_120', 'shell_empty_59', 'shell_text_59', 'shell_empty_40', 'shell_text_40',
         'shell_text_busy_40')


class AgyShellModeTests(unittest.TestCase):
    def setUp(self):
        self.no_key = Mock(side_effect=AssertionError('no key'))
        for change in (patch.object(terminal, 'verify'), patch.object(terminal, 'AGY_COMMAND_BUDGET', 0),
                       patch.object(terminal, 'small_pane_reason', return_value=None)):
            change.start()
            self.addCleanup(change.stop)

    def on_screen(self, name):
        return patch.object(terminal, 'capture', return_value=(FIXTURES / f'{name}.ansi').read_text())

    def test_a_pasted_shell_line_is_a_normal_draft_that_can_get_enter(self):
        for name, message in PASTED.items():
            with self.subTest(name=name), self.on_screen(name):
                self.assertEqual(' '.join(terminal.prompt_draft(ENTRY, self.no_key)), message)
                terminal._agy_prompt_screen(ENTRY, self.no_key, message)
                with self.assertRaisesRegex(RuntimeError, 'does not show exactly this message'):
                    terminal._agy_prompt_screen(ENTRY, self.no_key, message[1:])

    def test_the_bash_mode_box_refuses_every_write(self):
        for name in SHELL:
            with self.subTest(name=name), self.on_screen(name):
                with self.assertRaisesRegex(RuntimeError, 'Cannot (find|verify) the Antigravity input box'):
                    terminal.prompt_draft(ENTRY, self.no_key)  # submit reads this before it pastes
                for message in ('ls', '!ls', '! ls'):
                    with self.assertRaisesRegex(RuntimeError, 'Cannot verify the Antigravity input box'):
                        terminal._agy_prompt_screen(ENTRY, self.no_key, message)
                with self.assertRaises(terminal.AntigravityScreenUnreadable):
                    terminal.require_antigravity_type_screen(ENTRY, self.no_key, enter=True)


if __name__ == '__main__':
    unittest.main()

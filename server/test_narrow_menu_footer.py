"""Wrapped key hints in captured numbered menus."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from pathlib import Path
import unittest
from unittest.mock import patch

import terminal_input


FIXTURES = Path(__file__).parent / 'fixtures'


def capture(agent, version, name):
    return (FIXTURES / f'{agent}_{version}_narrow_menus' / f'{name}.ansi').read_text()


class NarrowMenuFooterTests(unittest.TestCase):
    def test_menu_and_attention_at_both_widths(self):
        for agent, version, narrow, wide in (
            ('claude', '2.1.332', 'write-16', 'write-40'),
            ('claude', '2.1.332', 'model-31', 'model-44'),
            ('codex', '0.170.0', 'update-18', 'update-40'),
        ):
            entry = {'id': '%1', 'agent': agent, 'agent_version': version}
            for name in (narrow, wide):
                with self.subTest(agent=agent, capture=name):
                    raw = capture(agent, version, name)
                    plain = terminal_input.prompt_actions.plain(raw)
                    self.assertTrue(terminal_input.menu_open(agent, plain.splitlines()))
                    with patch.dict(terminal_input._attention_seen, clear=True):
                        terminal_input.attention(entry, plain, False, now=0, styled_screen=raw)
                        found = terminal_input.attention(entry, plain, False, now=4, styled_screen=raw)
                    self.assertIsNotNone(found)
                    self.assertEqual(found['reason'], 'menu')
                    # Neither width is a supported write surface for these menus.
                    self.assertIsNone(terminal_input.verified_numbered_menu(entry, raw))

    def test_unverified_footers_leave_chat_detection_in_place(self):
        raw = capture('claude', '2.1.332', 'write-16')
        plain = terminal_input.prompt_actions.plain(raw)
        prefix, footer = plain.rsplit('\n\n', 1)
        self.assertEqual(footer.splitlines(), [' Esc to cancel ', ' · Tab to amend'])
        for name, changed_footer in (
            ('non-hint text', ' Esc to cancel\n · Thinking…'),
            ('blank between rows', ' Esc to cancel\n\n · Tab to amend'),
            ('chat first', ' · Tab to amend\n Esc to cancel'),
            ('mixed indent', ' Esc to cancel\n  · Tab to amend'),
            ('later paragraph', ' Esc to cancel\n · Tab to amend\n\n Other text'),
        ):
            with self.subTest(case=name):
                lines = (prefix + '\n\n' + changed_footer).splitlines()
                self.assertFalse(terminal_input.cursor_in_menu(lines[-30:], '❯'))
                self.assertFalse(terminal_input.menu_open('claude', lines))

    def test_other_captured_footers_wrap_the_same_way(self):
        # Footers from other captures (Claude 2.1.329-2.1.330 questions, Codex 0.170.0 effort menu), wrapped before "·".
        raw = capture('claude', '2.1.332', 'write-16')
        prefix = terminal_input.prompt_actions.plain(raw).rsplit('\n\n', 1)[0]
        for footer in (' Enter to select\n · ↑/↓ to navigate\n · Esc to cancel',
                       ' Enter to select · Tab/Arrow keys to navigate\n · ctrl+g to edit in Vim\n · Esc to cancel',
                       ' enter select\n · esc back'):
            with self.subTest(footer=footer):
                lines = (prefix + '\n\n' + footer).splitlines()
                self.assertTrue(terminal_input.cursor_in_menu(lines[-30:], '❯'))
        # Only a whole footer seen in a capture counts. Clipped, unknown and chat rows refuse.
        for footer in (' Esc to cancel · Tab to amend\n · ctrl+e to explain',  # not seen in a capture
                       ' Enter to select · Tab/Arrow keys to navigate\n · ctrl+g to edit in',  # clipped
                       ' s to use this session only\n · Enter to save',  # clipped, no Esc hint
                       ' Esc to cancel\n · Thinking… (esc to interrupt)',
                       ' Tab to amend\n · ctrl+e to explain',  # no Esc or Enter key
                       ' Esc to cancel\n · Checking the tests',
                       ' Esc to cancel\n · Tab to',  # cut short
                       ' Tab to enter\n · Space to pause',  # "enter" only as a word, not a key
                       ' Esc to cancel\n · Tab to amend\n ● Checking…',
                       ' Esc to cancel\n · Tab to amend\n ✶ Working…',
                       ' Esc to cancel · Tab to amend\n · I am checking',  # "I" is not a key
                       ' Esc to cancel\n · Tab to am',  # clipped action word
                       ' Esc to cancel\n · a lot of work'):
            with self.subTest(footer=footer):
                lines = (prefix + '\n\n' + footer).splitlines()
                self.assertFalse(terminal_input.cursor_in_menu(lines[-30:], '❯'))

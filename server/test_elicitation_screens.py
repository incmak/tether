"""MCP elicitation screens of Claude Code 2.1.337 (B670).

No hook card exists for elicitation yet, so the screen card is the only way to see one from Tether.
A form or URL elicitation must never be silent; a screen that only shows the Elicitation hook spinner
has nothing to answer and must not raise a card.
"""
import unittest_isolated  # noqa: F401

import unittest
from pathlib import Path
from unittest import mock

import terminal_input

FIXTURES = Path(__file__).parent / 'fixtures/claude_2.1.337_elicitation'


def attention(name):
    entry = {'id': '%9' + name, 'agent': 'claude', 'thread': 'thread-' + name, 'name': 'probe'}
    plain = (FIXTURES / (name + '.txt')).read_text()
    styled = (FIXTURES / (name + '.ansi')).read_text()
    result = None
    # The parser keeps first sightings in a module cache: each case starts and ends with it empty.
    with mock.patch.dict(terminal_input._attention_seen, clear=True):
        # The first sight starts the settle clock and reports nothing; a later sight past ATTENTION_DELAY reports.
        first = terminal_input.attention(entry, plain, False, now=100.0, styled_screen=styled)
        assert not first, (name, first)
        result = terminal_input.attention(entry, plain, False, now=100.0 + terminal_input.ATTENTION_DELAY + 1,
                                          styled_screen=styled)
    return result


class ElicitationScreens(unittest.TestCase):
    def test_form_and_url_elicitation_raise_the_screen_card(self):
        for name, words in (('form_first', ('Name*:', 'Accept    Decline')),
                            ('form_field_focused', ('color:', '→ to expand')),
                            ('url_first', ('https://example.com/probe-sign-in', 'Accept    Decline'))):
            with self.subTest(name):
                result = attention(name)
                self.assertEqual(result.get('reason'), 'prompt')
                for word in words:
                    self.assertIn(word, result['text'])

    def test_no_card_when_nothing_waits_on_the_screen(self):
        # A form or URL held by the Elicitation hook shows only the spinner; after Esc the prompt is back.
        for name in ('hook_waiting_form', 'hook_waiting_url', 'form_after_esc'):
            with self.subTest(name):
                self.assertFalse(attention(name))

    def test_cases_leave_no_parser_state(self):
        before = dict(terminal_input._attention_seen)
        attention('form_first')
        self.assertEqual(terminal_input._attention_seen, before)


if __name__ == '__main__':
    unittest.main()

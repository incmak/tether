"""The Codex /model list past row 9, where Codex draws blanks in place of the number (B1717). Screens captured live."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import pathlib
import unittest

import choice_state
import model_picker
import terminal_input

FIXTURES = pathlib.Path(__file__).parent / 'fixtures' / 'codex_model_rows_past9'
NAMES_20 = ['GPT-6.3-Astra', 'GPT-6.2-Astra', 'GPT-6.2-Sol', 'GPT-6.1 Terra', 'GPT-6.1-Sol', 'GPT-6-Astra', 'GPT-6-Sol',
            'GPT-6-Luna', 'GPT-5.6-Luna'] + [f'GPT-Test-{number}' for number in range(10, 21)]


def screen(name):
    return (FIXTURES / f'{name}.ansi').read_text()


def plain(name):
    return terminal_input.ANSI_SGR.sub('', screen(name))


def ids_and_cursor(panel):
    kind, rows, _ = panel
    return kind, [int(row['id']) for row in rows], [row['label'] for row in rows if row['selected']]


class CodexModelRowsPast9Test(unittest.TestCase):
    def test_rows_past_9_take_the_next_numbers(self):
        for width in (120, 40):
            with self.subTest(width=width):
                name = f'0.180.0_w{width}_12models_row11'
                panel = model_picker.codex_panel(plain(name))
                self.assertEqual(ids_and_cursor(panel), ('models', list(range(4, 12)), ['GPT-Test-11']))
                menu = choice_state.codex_numbered_menu(screen(name))
                self.assertEqual([option['id'] for option in menu['options']], list(range(4, 12)))
                self.assertTrue(menu['options'][-1]['selected'])
                self.assertTrue(terminal_input.codex_picker_shown(plain(name)))

    def test_a_window_with_no_numbered_row_needs_the_catalog_names(self):
        text = plain('0.177.3_w120_20models_row17')
        self.assertIsNone(model_picker.codex_panel(text))
        self.assertTrue(terminal_input.codex_picker_shown(text))  # still a picker: no key without a verified card
        numbered = '\n'.join(choice_state.codex_number_rows(text.splitlines(), NAMES_20))
        self.assertEqual(ids_and_cursor(model_picker.codex_panel(numbered)),
                         ('models', list(range(10, 18)), ['GPT-Test-17']))
        self.assertEqual([len(line) for line in numbered.splitlines()], [len(line) for line in text.splitlines()])

    def test_an_unknown_name_stays_unnumbered(self):
        text = plain('0.177.3_w120_20models_row17')
        for names in ([], [name.replace('Test', 'Other') for name in NAMES_20], NAMES_20 + NAMES_20):
            with self.subTest(names=len(names)):
                self.assertEqual(choice_state.codex_number_rows(text.splitlines(), names), text.splitlines())

    def test_blank_numbers_count_only_from_row_9(self):
        lines = ['  8. One', '      Two']
        self.assertEqual(choice_state.codex_number_rows(lines), lines)


if __name__ == '__main__':
    unittest.main()

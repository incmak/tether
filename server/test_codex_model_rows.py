"""The Codex /model list past row 9, where Codex draws blanks in place of the number (B1717). Screens captured live."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import pathlib
import unittest
from unittest import mock

import choice_state
import codex_level
import codex_models
import model_picker
import terminal_input

FIXTURES = pathlib.Path(__file__).parent / 'fixtures' / 'codex_model_rows_past9'
CATALOG = ['GPT-6.3-Astra', 'GPT-6.2-Astra', 'GPT-6.2-Sol', 'GPT-6.1 Terra', 'GPT-6.1-Sol', 'GPT-6-Astra', 'GPT-6-Sol',
           'GPT-6-Luna', 'GPT-5.6-Luna'] + [f'GPT-{number}.1-Sol' for number in range(10, 21)]
NAMES = [choice_state.codex_drawn_names(name) for name in CATALOG]


def screen(name):
    return (FIXTURES / f'{name}.ansi').read_text()


def plain(name):
    return terminal_input.ANSI_SGR.sub('', screen(name))


def numbered(text, names=NAMES):
    return '\n'.join(choice_state.codex_number_rows(text.splitlines(), names))


def ids_and_cursor(panel):
    kind, rows, _ = panel
    return kind, [int(row['id']) for row in rows], [row['label'] for row in rows if row['selected']]


def window(*rows):
    return '\n'.join(['  Select Model and Effort', '', '↑', *rows, '↓', '  enter select · esc back'])


class CodexModelRowsPast9Test(unittest.TestCase):
    def test_rows_past_9_are_numbered_from_the_catalog(self):
        cases = (('0.180.0_w120_12models_row11', range(4, 12), 'GPT-11.1 Sol'),
                 ('0.180.0_w40_12models_row11', range(4, 12), 'GPT-11.1 Sol'),
                 ('0.177.3_w120_20models_row17', range(10, 18), 'GPT-17.1-Sol'))
        for name, ids, cursor in cases:
            with self.subTest(name=name):
                text = plain(name)
                self.assertEqual(ids_and_cursor(model_picker.codex_panel(numbered(text))), ('models', list(ids), [cursor]))
                self.assertEqual(list(map(len, numbered(text).splitlines())), list(map(len, text.splitlines())))

    def test_the_page_list_comes_from_the_catalog_with_the_row_positions(self):
        levels = ['low', 'medium', 'high', 'max', 'ultra']
        rows = [{'slug': 'gpt-6-sol', 'name': 'GPT-6-Sol', 'efforts': levels}, {'slug': 'gpt-6-luna', 'name': 'GPT-6-Luna', 'efforts': levels[:3]}]
        for version, name in (('0.177.3', 'GPT-6-Sol'), ('0.180.0', 'GPT-6 Sol')):
            entry = {'id': '%1', 'agent': 'codex', 'agent_version': version}
            with self.subTest(version=version), mock.patch.object(codex_level, 'models', return_value=rows), \
                    mock.patch.object(codex_models, 'installed_version', return_value=version):
                self.assertFalse(model_picker.reads_terminal(entry))
                self.assertTrue(model_picker.reads_terminal({**entry, 'codex_profile': 'work'}))
                self.assertTrue(model_picker.reads_terminal({**entry, 'agent_version': '0.1.0'}))
                found = model_picker.listed_options(entry, 'gpt-6-sol', 'ultra')
                # apply types /model <slug> --reasoning=<level>, so Max and Ultra are offered (B1345).
                self.assertEqual([(row['id'], row['current'], row['efforts']) for row in found['models']],
                                 [('1', True, levels), ('2', False, levels[:3])])
                self.assertEqual((found['models'][0]['label'], found['current_effort']), (name, 'ultra'))
        # A Codex before 0.177.3 does not take the typed form, so apply refuses Max and Ultra there and the list leaves them out.
        entry = {'id': '%1', 'agent': 'codex', 'agent_version': '0.172.0'}
        with mock.patch.object(codex_level, 'models', return_value=rows), \
                mock.patch.object(codex_models, 'installed_version', return_value='0.172.0'):
            found = model_picker.listed_options(entry, 'gpt-6-sol', 'ultra')
            self.assertEqual([row['efforts'] for row in found['models']], [levels[:3], levels[:3]])

    def test_without_the_catalog_the_list_is_refused_but_still_a_picker(self):
        for name in ('0.180.0_w120_12models_row11', '0.180.0_w40_12models_row11', '0.177.3_w120_20models_row17'):
            with self.subTest(name=name):
                self.assertIsNone(model_picker.codex_panel(plain(name)))
                self.assertIsNone(choice_state.codex_numbered_menu(screen(name)))
                self.assertTrue(terminal_input.codex_picker_shown(plain(name)))

    def test_a_row_the_catalog_does_not_confirm_refuses_the_list(self):
        nine = ['  8. GPT-6 Luna', '  9. GPT-5.6 Luna']
        cases = {
            'wrapped (current) under row 10': window(*nine, '      GPT-10.1 Sol', '      (current)', '›     GPT-11.1 Sol'),
            'unknown row 10': window(*nine, '›     GPT-99 Nova'),
            'row in the wrong position': window(*nine, '›     GPT-11.1 Sol'),
            'top row unknown, rest known': window('      GPT-99 Nova', '›     GPT-10.1 Sol', '      GPT-11.1 Sol'),
            'blank number after row 8': window('  7. GPT-6 Sol', '› 8. GPT-6 Luna', '      GPT-5.6 Luna'),
        }
        for case, text in cases.items():
            with self.subTest(case=case):
                self.assertIsNone(model_picker.codex_panel(numbered(text)))
                self.assertIsNone(choice_state.codex_numbered_menu(text))

    def test_a_tab_whose_catalog_may_differ_gets_no_names(self):
        models = [{'name': name} for name in CATALOG]
        with mock.patch.object(codex_level, 'models', return_value=models) as read, \
                mock.patch.object(codex_models, 'installed_version', return_value='0.180.0'):
            for other in ({'codex_profile': 'work'}, {'agent_version': '0.172.0'}, {'agent_version': None}):
                with self.subTest(other=other):
                    entry = model_picker.with_codex_catalog({'agent_version': '0.180.0', **other})
                    self.assertEqual((entry['codex_model_total'], entry['codex_model_names']), (None, []))
            read.assert_not_called()
            entry = model_picker.with_codex_catalog({'agent_version': '0.180.0'})
            self.assertEqual((entry['codex_model_total'], entry['codex_model_names']), (len(CATALOG), NAMES))
            read.assert_called_once()

    def test_drawn_names_follow_codex_0180(self):
        self.assertEqual(choice_state.codex_drawn_names('GPT-6.1-Sol'), {'GPT-6.1-Sol', 'GPT-6.1 Sol'})
        self.assertEqual(choice_state.codex_drawn_names('gpt-oss-120b'), {'gpt-oss-120b', 'GPT-oss-120b'})
        self.assertEqual(choice_state.codex_drawn_names('Claude'), {'Claude'})
        self.assertEqual(choice_state.codex_drawn_names('gpt-reserve'), {'gpt-reserve', 'Luna Reserve'})


if __name__ == '__main__':
    unittest.main()

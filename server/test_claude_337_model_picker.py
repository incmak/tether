"""B919: Claude Code 2.1.337 model picker captures. Every key the picker sends depends on picker_open(), so a changed
footer or a damaged list window must read as no open picker, and the real captures must still read."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from pathlib import Path
import subprocess
import unittest

import model_picker
from terminal_input import ANSI_SGR

FIXTURES = Path(__file__).parent / 'fixtures' / 'claude_2.1.337_model_picker'
ENTRY = {'agent': 'claude', 'id': '%1', 'agent_version': '2.1.337'}
MODELS = ['Default (recommended)', 'Opus 5.5', 'Fable 5.2', 'Sonnet 5.5', 'Haiku 5.5']


def screen(name):
    return ANSI_SGR.sub('', (FIXTURES / f'{name}.ansi').read_text())


def view(text):
    # A window without scroll hints also reads the scrollback, which is the same screen here.
    return model_picker.claude_view(ENTRY, lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, text, ''), text)


class Claude337Picker(unittest.TestCase):
    def test_full_list_reads_at_every_captured_width(self):
        # 80 columns and more add "↑/↓ to navigate · "; 60 and 49 wrap the footer without it.
        for name in ('120x40', '80x40', '78x40', '64x40', '60x40', '49x40'):
            with self.subTest(name):
                text = screen(name)
                self.assertTrue(model_picker.picker_open('claude', text))
                result = view(text)
                self.assertEqual([row['label'] for row in result['rows'].values()], MODELS)
                self.assertEqual((result['total'], result['model_count'], result['marked'], result['effort']),
                                 (6, 5, 5, 'medium'))

    def test_scroll_window_and_more_models_row(self):
        result = view(screen('120x14'))
        self.assertEqual((result['total'], result['model_count'], result['marked'], list(result['rows'])),
                         (6, None, 5, ['5']))
        result = view(screen('120x40-more'))
        self.assertEqual((result['total'], result['model_count'], result['marked'], result['effort']), (6, 5, 6, None))

    def test_expanded_more_models_is_not_an_open_picker(self):
        self.assertFalse(model_picker.picker_open('claude', screen('120x40-expanded')))

    def test_changed_footer_or_window_is_not_an_open_picker(self):
        full, short, narrow = screen('120x40'), screen('120x14'), screen('60x40')
        cases = {
            'unknown hint': (full, '↑/↓ to navigate', '↑/↓ to change tabs'),
            'line after footer': (full, 'Esc to cancel', 'Esc to cancel\n  extra hint'),
            'text after Esc to cancel': (full, 'Esc to cancel', 'Esc to cancel · Tab to switch'),
            'no blank line above footer': (full, 'to adjust\n\n', 'to adjust\n'),
            'receipt after footer': (full, 'Esc to cancel', 'Esc to cancel\n\n❯ /model\n  ⎿  Kept model as Haiku 5.5'),
            'cut wrap': (narrow, 'Esc to \n  cancel', 'Esc to '),
            'clipped hint below': (short, '↓ 1 more', '↓ 1 mo'),
            'clipped hint above': (short, '↑ 4 more', '↑ 4 mor'),
            'zero hint': (short, '↓ 1 more', '↓ 0 more'),
            'row out of place': (short, '5.  Haiku', '6.  Haiku'),
        }
        for name, (source, old, new) in cases.items():
            with self.subTest(name):
                self.assertIn(old, source)
                self.assertFalse(model_picker.picker_open('claude', source.replace(old, new)))

if __name__ == '__main__':
    unittest.main()

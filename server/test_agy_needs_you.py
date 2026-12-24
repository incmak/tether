"""O1: agy 1.6.0 ends the last row of an open chooser with "⚑ 1 needs you · alt+[ agents". Tether answers the choosers
again, on that row exactly as captured (fixtures/antigravity_1.6.0_approval). agy 1.6.1 renamed its models in that row
("Gemini Neon", before "Gemini 4 Neon"; fixtures/antigravity_1.6.1_approval); 1.6.2 to 1.6.4 draw the same row."""
import unittest_isolated  # noqa: F401

from pathlib import Path
import re
import unittest

import terminal_input as terminal
from prompt_actions import plain

FOLDER = Path(__file__).with_name('fixtures') / 'antigravity_1.6.0_approval'
RENAMED = FOLDER.with_name('antigravity_1.6.1_approval')
SAME_ROW = [FOLDER.with_name(f'antigravity_{version}_approval') for version in ('1.6.2', '1.6.3', '1.6.4')]
FLAG = '⚑ 1 needs you · alt+[ agents'
STATUS = 'auto · Gemini 4 Neon · medium'
# The MCP, URL and 2-row command choosers get Approve from the transcript, not from the screen alone.
REJECT = {'create': 2, 'edit': 2, 'access': 2, 'command_four': 4, 'command_short': 2, 'mcp': 4, 'url': 4}
FROM_SCREEN = ('create', 'edit', 'access', 'command_four')


def screen(name, folder=FOLDER):
    return '\n'.join(line.rstrip() for line in plain((folder / f'{name}.ansi').read_text()).splitlines())


def card(text):
    return terminal.approval(text, agent='antigravity')


def last_row(text, row):
    changed = re.sub(r'(?m)^.*' + re.escape(FLAG) + '$', lambda _: row, text, count=1)
    assert changed != text
    return changed


class NeedsYouRowTests(unittest.TestCase):
    def test_every_captured_chooser_is_answerable(self):
        for folder in (FOLDER, RENAMED, *SAME_ROW):
            for name, reject in REJECT.items():
                for width in (120, 50):
                    with self.subTest(folder=folder.name, name=name, width=width):
                        found = card(screen(f'{name}_{width}', folder))
                        self.assertTrue(found['actionable'])
                        self.assertEqual(found['answers']['reject'], reject)
                        self.assertEqual(found['answers']['approve'], 1 if name in FROM_SCREEN else None)

    def test_each_model_name_from_1_6_1_is_known_and_no_other(self):
        text = screen('command_four_85', RENAMED)
        self.assertEqual(card(text)['answers']['approve'], 1)
        for model, approve in (('Hydrogen', 1), ('Carbon', 1), ('Neon', 1), ('Helium', 1), ('Argon', None),
                               ('5 Neon', None), ('Neon 4', None), ('', None)):
            with self.subTest(model=model):
                status = f'Gemini {model} · low · {FLAG}'
                row = 'esc to cancel' + status.rjust(85 - len('esc to cancel'))
                self.assertEqual(card(last_row(text, row))['answers']['approve'], approve)

    def test_a_narrow_pane_cuts_the_hint(self):
        for width, approve in ((43, 1), (42, 1), (30, 1), (28, None)):
            with self.subTest(width=width):
                self.assertEqual(card(screen(f'command_four_{width}'))['answers']['approve'], approve)

    def test_any_other_last_row_refuses(self):
        def edge(text, width=120):
            return 'esc to cancel' + text.rjust(width - len('esc to cancel'))
        wide = {
            'two waiting': edge(f'{STATUS} · {FLAG.replace("1", "2")}'),
            'changed words': edge(f'{STATUS} · {FLAG.replace("agents", "approve all")}'),
            'text after it': edge(f'{STATUS} · {FLAG} · y allow all'),
            'text before it': edge(f'y allow all · {FLAG}'),
            'unknown model': edge(f'auto · Gemini 5 Neon · medium · {FLAG}'),
            'no separator': edge(f'{STATUS} {FLAG}'),
            'separator without a status': edge(f' · {FLAG}'),
            'short of the edge': edge(f'{STATUS} · {FLAG}', 119),
            'no hint': f'{STATUS} · {FLAG}'.rjust(120),
        }
        for name in FROM_SCREEN:
            text = screen(f'{name}_120')
            self.assertEqual(card(last_row(text, edge(FLAG)))['answers']['approve'], 1)  # the control
            for change, row in wide.items():
                with self.subTest(name=name, change=change):
                    self.assertIsNone(card(last_row(text, row))['answers']['approve'])
        narrow = screen('command_four_42')
        for change, row in {'shorter cut': 'esc to canc   ' + FLAG, 'other words': 'y allow all!  ' + FLAG}.items():
            with self.subTest(change=change):
                self.assertEqual(len(row), 42)
                self.assertIsNone(card(last_row(narrow, row))['answers']['approve'])

    def test_the_slash_menu_and_composer_do_not_take_it(self):
        row = 'esc to cancel' + f'{STATUS} · {FLAG}'.rjust(107)
        self.assertFalse(terminal._antigravity_menu_footer(row))
        self.assertFalse(terminal._antigravity_draft_footer(f'  {STATUS} · {FLAG}'))


if __name__ == '__main__':
    unittest.main()

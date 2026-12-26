"""A Codex model name with a space, such as "GPT-6.2 Sol" (B1668). Real captures: fixtures/codex_0.180.0_spaced_model/."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import codex_efforts
import footer
import model_picker
import terminal_input

FIXTURES = Path(__file__).with_name('fixtures') / 'codex_0.180.0_spaced_model'
IDLE = (('idle-120', 120, '01800', 'GPT-6.2 Sol'), ('idle-60', 60, '01800', 'GPT-6.1 Sol'),
        ('idle-0177-120', 120, '01773', 'GPT-6.1 Terra'), ('idle-0177-60', 60, '01773', 'GPT-6.1 Terra'))
NAMES = ('GPT-6.2-Sol', 'GPT-6.2 Sol', 'GPT-6.1 Terra', 'GPT-6', 'GPT-5.2 Codex Max', 'GPT-5.6 Luna (US cross-region)',
         'GPT-Reserve', 'Luna Reserve')


def load(name):
    return (FIXTURES / f'{name}.ansi').read_text(encoding='utf-8')


def draft(screen, width):
    run = lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, f'{width}\n', '')
    with patch.object(terminal_input, 'capture', return_value=screen.rstrip('\n') + f'\ntether-width={width}\n'), \
            patch.object(terminal_input, 'verify'), patch.object(terminal_input, 'small_pane_reason', return_value=None):
        return terminal_input.prompt_draft({'id': '%1', 'agent': 'codex'}, run)


class SpacedModelNameTest(unittest.TestCase):
    def test_idle_composer_verifies_as_empty(self):
        for name, width, version, model in IDLE:
            with self.subTest(name):
                styled = load(name)
                plain = terminal_input.ANSI_SGR.sub('', styled)
                found = draft(styled, width)
                self.assertEqual((list(found), found.complete), ([], True))
                self.assertTrue(terminal_input.codex_composer_ready(plain))
                folder = f'/tmp/x9999-codex-{version}-w{width}/sample-project-folder'
                self.assertTrue(terminal_input._idle_status_rows('codex', plain, {folder}, None, None, width))
                shown = footer.codex_screen(styled)
                self.assertEqual((shown['model'], shown['context']), (model, {'percent': 0}))

    def test_typed_copy_of_the_status_row_is_a_draft(self):
        for name, width in (('lookalike-120', 120), ('lookalike-60', 60)):
            with self.subTest(name):
                rows = list(draft(load(name), width))
                self.assertEqual((rows[0], rows[1], rows[-1]), ('keep this', '', '← for agents · ? for shortcuts'))
                self.assertTrue(rows[2].startswith('GPT-6.2 Sol default · /tmp/x9999-'))

    def test_a_footer_that_only_mentions_a_model_is_refused(self):
        styled = load('idle-120')
        for text in ('Use GPT-6.2 Sol default', 'GPT-6.2 Sol is default', 'GPT-6.2 sol default', 'Sol default',
                     'GPT-6.2 Sol default default', 'GPT-6.2 Sol (US · x) default'):
            changed = styled.replace('GPT-6.2 Sol default', text)
            self.assertNotEqual(changed, styled)
            with self.subTest(text), self.assertRaises(RuntimeError):
                draft(changed, 120)

    def test_name_effort_and_speed_stay_separate(self):
        for name in NAMES:
            for effort in ('', 'default', *codex_efforts.WORDS):
                for tier in ('', 'fast', 'ultrafast'):
                    row = ' '.join(filter(None, (name, effort, tier)))
                    with self.subTest(row=row):
                        shown = footer.codex_screen(f'  {row} · ~/x · Context 0% used')
                        wire = codex_efforts.wire(effort) if effort not in ('', 'default') else None
                        self.assertEqual((shown['model'], shown.get('effort'), shown.get('tier')),
                                         (name, wire, tier or None))
                        self.assertIsNotNone(terminal_input.CODEX_STATUS_START.match(f'{row} · ~/x'))
                        self.assertIsNotNone(terminal_input.CODEX_IDLE_MODEL.fullmatch(row))

    def test_receipt_names_the_slug(self):
        for name, label in (('switched-120', 'GPT-6 Luna'), ('switched-60', 'GPT-6.2 Sol')):
            with self.subTest(name):
                styled = load(name)
                self.assertEqual(footer.codex_screen(styled)['model'], label)
                receipt = next(line for line in model_picker.confirmation_lines(terminal_input.ANSI_SGR.sub('', styled))
                               if 'Model changed' in line)
                self.assertTrue(model_picker.confirmation_matches('codex', receipt, label, effort='high'))
                self.assertFalse(model_picker.confirmation_matches('codex', receipt, label, effort='low'))
                self.assertFalse(model_picker.confirmation_matches('codex', receipt, 'GPT-6.1 Terra', effort='high'))
        receipt = 'Model changed to gpt-6.2-sol-mini high for this session only'
        self.assertFalse(model_picker.confirmation_matches('codex', receipt, 'GPT-6.2 Sol', effort='high'))
        self.assertFalse(model_picker.confirmation_matches('codex', receipt, 'GPT-6.2', effort='high'))


if __name__ == '__main__':
    unittest.main()

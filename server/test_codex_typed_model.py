"""Codex model and effort by the typed /model <slug> --reasoning=<level> (B1345).
Real captures: fixtures/codex_0.177.3_typed_model/ (see its README) and codex_0.177.3_model/settle-max-*."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from pathlib import Path
import re
import subprocess
import unittest
from unittest.mock import patch

import codex_models
import model_picker
import prompt_actions
import terminal_input

FIXTURES = Path(__file__).with_name('fixtures') / 'codex_0.177.3_typed_model'
SETTLE = FIXTURES.with_name('codex_0.177.3_model')
ENTRY = {'id': '%1', 'agent': 'codex', 'agent_version': '0.177.3'}
LEVELS = ['low', 'medium', 'high', 'xhigh', 'max', 'ultra']
# The live catalog order: a model id is its row in this list.
CATALOG = [{'slug': name.lower().replace(' ', '-'), 'name': name, 'efforts': LEVELS if 'Luna' not in name else LEVELS[:5],
            'fast': False}
           for name in ('GPT-6.3-Astra', 'GPT-6.2-Astra', 'GPT-6.2-Sol', 'GPT-6.1 Terra', 'GPT-6.1-Sol', 'GPT-6-Astra',
                        'GPT-6-Sol', 'GPT-6-Luna', 'GPT-5.6-Luna')]
EMPTY_BOX = model_picker.codex_empty_box
ERROR_LINE = re.compile(r"■ Reasoning level 'ultra' is unavailable for gpt-6-luna\. Available: low, medium, high, xhigh, max\.\n")


def screen(name, folder=FIXTURES, *, styled=False):
    text = (folder / f'{name}.ansi').read_text(encoding='utf-8')
    return text if styled else prompt_actions.plain(text).rstrip() + '\n'


def width_of(name):
    return int(name.rsplit('-', 1)[1])


class Tab:
    """A Codex pane: `before` until the command is submitted, then `after` (a list: successive reads, the last repeats).
    No key reaches tmux; submit() records the typed text."""

    def __init__(self, case, before, after, width):
        self.case, self.before, self.after, self.width = case, before, after, width
        self.sent, self.reads = [], 0

    def run(self, argv, **kwargs):
        self.case.assertNotEqual(argv[1], 'send-keys', f'Unexpected key: {argv}')
        frame = self.before
        if self.sent:
            after = self.after if isinstance(self.after, list) else [self.after]
            self.reads += 1
            frame = after[min(self.reads, len(after)) - 1]
        if '-e' in argv and frame in STYLED:
            frame = STYLED[frame]  # a styled capture: the draft check tells typed text from the dim placeholder
        if 'display-message' in argv:
            frame += f'tether-width={self.width}\n'
        return subprocess.CompletedProcess(argv, 0, stdout=frame)

    def submit(self, entry, message, run):
        self.case.assertIs(entry, self.entry)
        self.sent.append(message)


class CodexTypedModelTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('codex_level.models', return_value=CATALOG))
        self.enterContext(patch.object(codex_models, 'installed_version', return_value='0.177.3'))
        self.enterContext(patch.object(model_picker, 'idle_for_model'))
        self.enterContext(patch.object(model_picker, 'COMMAND_TIMEOUT', 0.3))
        self.opened = self.enterContext(patch.object(model_picker, 'open_picker'))
        self.plan = self.enterContext(patch.object(model_picker, 'codex_empty_box', return_value=False))

    def apply(self, before, after, model, effort, *, label, active=False, entry=ENTRY, width=None):
        tab = Tab(self, screen(before) if before in FIXTURE_NAMES else before,
                  screen(after) if isinstance(after, str) and after in FIXTURE_NAMES else after,
                  width or width_of(before if before in FIXTURE_NAMES else after))
        tab.entry = entry = dict(entry)
        with patch.object(terminal_input, 'submit', tab.submit):
            try:
                result = model_picker.apply(entry, model, effort, run=tab.run, sleep=lambda _: None, label=label,
                                            active=active)
            except (model_picker.PickerError, terminal_input.DraftError) as error:
                result = error
        return result, tab.sent

    def test_typed_form_is_offered_from_0_177_3_on_the_installed_catalog_only(self):
        self.assertTrue(model_picker.codex_typed(ENTRY))
        for entry in ({**ENTRY, 'agent_version': '0.172.0'}, {**ENTRY, 'codex_profile': 'work'},
                      {**ENTRY, 'agent_channel': 'acp'}, {**ENTRY, 'agent_version': '0.180.0'},
                      {**ENTRY, 'agent': 'claude'}):
            with self.subTest(entry=entry):
                self.assertFalse(model_picker.codex_typed(entry))  # 0.180.0: not the installed version
        with patch.object(codex_models, 'installed_version', return_value='0.180.0'):
            self.assertTrue(model_picker.codex_typed({**ENTRY, 'agent_version': '0.180.0'}))

    def test_each_level_is_one_typed_command_confirmed_by_the_receipt(self):
        for before, after, model, label, effort, active, command, message in (
                ('idle-120', 'high-120', '3', 'GPT-6.2-Sol', 'high', True, '/model --reasoning=high',
                 'gpt-6.2-sol high'),
                ('high-120', 'max-120', '1', 'GPT-6.3-Astra', 'max', False, '/model gpt-6.3-astra --reasoning=max',
                 'gpt-6.3-astra max'),
                ('max-120', 'ultra-120', '1', 'GPT-6.3-Astra', 'Ultra', True, '/model --reasoning=ultra',
                 'gpt-6.3-astra ultra'),
                # 60 columns, and a model the list draws with a space (GPT-6.1 Terra).
                ('max-60', 'ultra-60', '4', 'GPT-6.1 Terra', 'ultra', True, '/model --reasoning=ultra',
                 'gpt-6.1-terra ultra'),
                ('ultra-60', 'medium-60', '3', 'GPT-6.2-Sol', 'medium', False, '/model gpt-6.2-sol --reasoning=medium',
                 'gpt-6.2-sol medium'),
                # Model only: Codex takes the model's default level, and the receipt names it.
                ('high-120', 'max-120', '1', 'GPT-6.3-Astra', None, False, '/model gpt-6.3-astra',
                 'gpt-6.3-astra max')):
            with self.subTest(after=after, effort=effort), \
                    patch.object(model_picker, 'codex_effort_settle', wraps=model_picker.codex_effort_settle) as settle:
                result, sent = self.apply(before, after, model, effort, label=label, active=active)
                self.assertEqual(result, {'applied': True, 'message': f'Model changed to {message} for this session only'})
                self.assertEqual(sent, [command])
                # Max and Ultra: the reply waits until the footer shows the level; the fixture's footer already does.
                tier = message.split()[-1]
                self.assertEqual([call.args[1] for call in settle.call_args_list], [tier] if tier in ('max', 'ultra') else [])
                self.opened.assert_not_called()

    def test_a_receipt_already_on_screen_is_not_proof(self):
        result, sent = self.apply('max-120', 'max-120', '1', 'max', label='GPT-6.3-Astra')
        self.assertIsInstance(result, model_picker.PickerError)
        self.assertIn('Could not confirm', str(result))
        self.assertEqual(sent, ['/model gpt-6.3-astra --reasoning=max'])

    def test_a_codex_error_is_reported_and_an_old_one_is_not(self):
        error = screen('error-120')
        self.assertRegex(error, ERROR_LINE)
        before = ERROR_LINE.sub('', error)
        luna = [{**row, 'efforts': LEVELS} for row in CATALOG]  # a catalog that lists Ultra where Codex has none
        with patch('codex_level.models', return_value=luna):
            result, sent = self.apply(before, error, '8', 'ultra', label='GPT-6-Luna', width=120)
            self.assertIsInstance(result, model_picker.PickerError)
            self.assertEqual(str(result), "Codex did not change the model. It said: Reasoning level 'ultra' is "
                                          'unavailable for gpt-6-luna. Available: low, medium, high, xhigh, max.')
            self.assertEqual(sent, ['/model gpt-6-luna --reasoning=ultra'])
            # The same error drawn before the command is not this command's answer.
            result, _ = self.apply(error, error, '8', 'ultra', label='GPT-6-Luna', width=120)
            self.assertIn('Could not confirm', str(result))

    def test_a_receipt_for_another_model_or_level_is_an_error(self):
        for before, after, model, label, effort, active, words in (
                # The tab runs GPT-6.2-Sol while Tether thought GPT-6.3-Astra: Codex set the level on its real model.
                ('idle-120', 'high-120', '1', 'GPT-6.3-Astra', 'high', True, 'Codex uses another model than GPT-6.3-Astra'),
                ('max-120', 'ultra-120', '1', 'GPT-6.3-Astra', 'max', False, 'different effort'),
                ('idle-120', 'high-120', '1', 'GPT-6.3-Astra', 'high', False, 'different model')):
            with self.subTest(words=words):
                result, sent = self.apply(before, after, model, effort, label=label, active=active)
                self.assertIsInstance(result, model_picker.PickerError)
                self.assertIn(words, str(result))
                self.assertEqual(len(sent), 1)

    def test_refusals_before_any_key(self):
        for model, label, effort, words in (
                ('8', 'GPT-6-Luna', 'ultra', 'GPT-6-Luna does not offer Ultra reasoning'),
                ('1', 'GPT-7-Nova', 'max', 'does not list GPT-7-Nova'),
                ('2', 'GPT-6.3-Astra', 'max', 'does not list GPT-6.3-Astra'),  # the label and the row disagree
                ('1', None, 'max', 'does not list this model')):
            with self.subTest(label=label, model=model):
                result, sent = self.apply('idle-120', 'max-120', model, effort, label=label)
                self.assertIsInstance(result, model_picker.PickerError)
                self.assertIn(words, str(result))
                self.assertEqual(sent, [])
        with self.assertRaisesRegex(ValueError, 'Choose an effort'):
            self.apply('idle-120', 'max-120', '1', None, label='GPT-6.3-Astra', active=True)

    def test_a_draft_is_refused_and_kept(self):
        self.enterContext(patch.object(model_picker, 'codex_empty_box', EMPTY_BOX))  # the real check
        self.enterContext(patch.object(terminal_input, 'verify'))
        result, sent = self.apply('draft-120', 'high-120', '1', 'max', label='GPT-6.3-Astra')
        self.assertIsInstance(result, terminal_input.DraftError)
        self.assertEqual(sent, [])
        # The empty box from the same session passes the same check.
        tab = Tab(self, screen('idle-120'), '', 120)
        self.assertFalse(EMPTY_BOX(ENTRY, tab.run))

    def test_plan_mode_note_except_for_ultra(self):
        self.plan.return_value = True
        result, _ = self.apply('idle-120', 'high-120', '3', 'high', label='GPT-6.2-Sol', active=True)
        self.assertEqual(result['note'], model_picker.CODEX_PLAN_NOTE)
        result, _ = self.apply('max-120', 'ultra-120', '1', 'ultra', label='GPT-6.3-Astra', active=True)
        self.assertNotIn('note', result)

    def test_after_max_the_reply_waits_for_the_footer(self):
        # Codex plays a 2.5 s "M A X" row after the change; the next write would refuse it (B1337).
        animation, settled = screen('settle-max-animation-60', SETTLE), screen('settle-max-after-60', SETTLE)
        tab = Tab(self, '', [animation, animation, settled], 60)
        tab.sent.append('typed')
        sleeps = []
        self.assertTrue(model_picker.codex_effort_settle(ENTRY, 'max', tab.run, sleeps.append))
        self.assertEqual(len(sleeps), 2)
        tab = Tab(self, '', [animation], 60)
        tab.sent.append('typed')
        self.assertFalse(model_picker.codex_effort_settle(ENTRY, 'max', tab.run, sleeps.append))

    def test_an_older_or_foreign_codex_keeps_the_refusal_without_a_key(self):
        for entry, why in (({**ENTRY, 'agent_version': '0.172.0'}, 'Tether types the level only from Codex 0.177.3'),
                           ({**ENTRY, 'codex_profile': 'work'}, 'may list other models than the installed Codex')):
            for effort in ('max', 'ultra'):
                with self.subTest(entry=entry, effort=effort), \
                        patch.object(codex_models, 'installed_version', return_value=entry['agent_version']):
                    result, sent = self.apply('idle-120', 'max-120', '1', effort, label='GPT-6.3-Astra', entry=entry)
                    self.assertIsInstance(result, model_picker.PickerError)
                    self.assertIn('B1345', str(result))
                    self.assertIn(why, str(result))
                    self.assertEqual(sent, [])
                    self.opened.assert_not_called()


FIXTURE_NAMES = {path.stem for path in FIXTURES.glob('*.ansi')}
STYLED = {screen(name): screen(name, styled=True) for name in FIXTURE_NAMES}


if __name__ == '__main__':
    unittest.main()

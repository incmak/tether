"""B1560: agy's Orchestrator model shows its planner in the footer. Real captures from agy 1.6.3."""
import unittest_isolated  # noqa: F401

from pathlib import Path
import unittest
from unittest import mock

import footer
import model_picker
import terminal_input as terminal
from prompt_actions import plain

CAPTURES = Path(__file__).with_name('fixtures') / 'antigravity_1.6.3_orchestrator'
FULL = 'Orchestrator · Gemini Neon · high'
UNKNOWN = ('Orchestrator · high', 'Orchestrator · Gemini Carbon · xhigh', 'Orchestrator · Gemini Helium · high',
           'Orchestrator · Gemini 4 Neon · high', 'Orchestrator · Gemini Neon', 'Orchestrator · Gemini Neon · ultra',
           'Orchestrator · Gemini Neon · high · enter to run', 'Orchestrator · Press Enter to confirm · high',
           'Orchestrator · Confirm with Return', 'Conductor')


PICKER = CAPTURES.parent / 'antigravity_1.6.4_orchestrator_picker'
MODELS = ['Gemini Neon', 'Gemini Carbon', 'Gemini Helium', 'Gemini Hydrogen', 'Orchestrator', 'Claude Opus 5.5',
          'Claude Sonnet 5.5']


def picker(name):
    return plain((PICKER / f'{name}.ansi').read_text())


def capture(name):
    return (CAPTURES / f'{name}.ansi').read_text()


class OrchestratorFooterTests(unittest.TestCase):
    def test_choosers_offer_their_answers_at_each_width(self):
        for name, reject in (('command_four_120', 4), ('command_four_85', 4), ('command_four_50', 4), ('create_120', 2)):
            with self.subTest(name):
                card = terminal.approval(plain(capture(name)), agent='antigravity')
                self.assertTrue(card['actionable'])
                # A command gets Approve from the transcript, not from the screen alone (B1382).
                self.assertEqual(card['answers'], {'approve': None if name.startswith('command') else 1, 'reject': reject})

    def test_a_chooser_with_an_unknown_status_offers_no_answer(self):
        screen = plain(capture('command_four_120'))
        self.assertIn(f'accept-edits · {FULL} · ⚑', screen)
        for status in (*(f'accept-edits · {status}' for status in UNKNOWN), f'yolo · {FULL}', 'yolo · Orchestrator'):
            with self.subTest(status):
                known = f'accept-edits · {FULL}'
                width = len(known) + 20  # Keep the capture's right edge: only the status text differs.
                changed = screen.replace(known.rjust(width), status.rjust(width))
                self.assertNotEqual(changed, screen)
                card = terminal.approval(changed, agent='antigravity') or {}
                self.assertFalse(card.get('actionable'))
                self.assertIsNone((card.get('answers') or {}).get('approve'))

    def test_mode_is_read_when_idle_working_and_with_a_task(self):
        cases = [(f'idle_{mode}_{width}', mode, False) for mode in footer.AGY_MODES for width in (120, 50)]
        cases += [(f'{state}_{mode}_{width}', mode, None) for state in ('working', 'task')
                  for mode in ('auto', 'accept-edits') for width in (120, 50)]
        cases += [('idle_carbon_medium_120', 'auto', False), ('idle_neon_xhigh_120', 'auto', False)]
        for name, mode, working in cases:
            with self.subTest(name):
                self.assertEqual(footer.antigravity_mode_screen(capture(name)), {'observed': True, 'mode': mode})
                if name.startswith('working'):
                    working = True
                if working is not None:
                    self.assertIs(terminal.antigravity_screen_working(plain(capture(name))), working)

    def test_an_unknown_mode_or_planner_gives_no_mode(self):
        screen = plain(capture('idle_auto_120'))
        for status in (f'yolo · {FULL}', 'yolo · Orchestrator'):
            with self.subTest(status):
                read = footer.antigravity_mode_screen(screen.replace(f'auto · {FULL}', status))
                self.assertEqual(read['mode'], '')
                self.assertEqual(read['mode_problem'], "Unknown Antigravity mode 'yolo'.")
        for status in UNKNOWN[1:]:
            with self.subTest(status):
                changed = screen.replace(f'auto · {FULL}', f'auto · {status}')
                self.assertNotEqual(changed, screen)
                self.assertFalse(footer.antigravity_mode_screen(changed).get('mode'))

    def test_the_status_list_holds_only_the_planners_the_picker_offers(self):
        for status in (FULL, 'Orchestrator', 'Orchestrator · Gemini Carbon · medium'):
            for mode in terminal.AGY_KNOWN_MODES:
                self.assertTrue(terminal._antigravity_known_status(mode + status), mode + status)
        self.assertTrue(terminal._antigravity_known_status(f'auto · {FULL} · 1 task(s) · /tasks'))
        for status in UNKNOWN:
            self.assertFalse(terminal._antigravity_known_status(f'auto · {status}'), status)


class OrchestratorPickerTests(unittest.TestCase):  # B1642
    def test_the_list_and_cursor_are_read_around_the_orchestrator_row(self):
        cases = [(f'orch_open_{width}', 'Orchestrator', None) for width in (120, 85, 50, 40, 32)]
        cases += [(f'plain_on_orch_{width}', 'Orchestrator', None) for width in (120, 50)]
        cases += [(f'orch_up1_{width}', 'Gemini Hydrogen', 'medium') for width in (120, 40)]
        cases += [(f'orch_down1_{width}', 'Claude Opus 5.5', None) for width in (120, 40)]
        cases += [('plain_open_40', 'Gemini Neon', 'medium')]
        for name, selected, effort in cases:
            with self.subTest(name):
                screen = model_picker.parse_antigravity(picker(name))
                self.assertEqual([row['label'] for row in screen['rows']], MODELS)
                self.assertEqual([row['label'] for row in screen['rows'] if row['selected']], [selected])
                self.assertEqual(screen['effort'], effort)

    def test_a_changed_orchestrator_panel_reads_as_no_list(self):
        screen = picker('orch_open_120')
        for old, new in (('  Executor ', '  Reviewer '), ('▸ Planner ', '▸ Critic '), ('←/→ Planner', '←/→ Effort'),
                         ('> Orchestrator', '> Orchestratorx')):
            with self.subTest(new):
                self.assertIn(old, screen)
                self.assertIsNone(model_picker.antigravity_panel(screen.replace(old, new)))
        planner, executor = (next(line for line in screen.splitlines() if role in line) for role in ('Planner ', 'Executor '))
        unfocused, both = planner.replace('▸', ' '), '▸' + executor[1:]
        mixed = {'two markers': screen.replace(executor, both), 'no marker': screen.replace(planner, unfocused),
                 'executor focus': screen.replace(planner, unfocused).replace(executor, both),
                 'slider': screen.replace(planner, '  Effort ○ Low ● Medium ○ High\n' + planner),
                 'plan note': screen.replace(planner, '  Paid plan · Available on paid plans.\n' + planner),
                 'locked': screen.replace(planner, '  Paid plan · Available on paid plans.\n' + planner).replace(
                     model_picker.AGY_ORCHESTRATOR_HINT, model_picker.AGY_LOCKED_HINT)}
        for name, changed in mixed.items():
            with self.subTest(name):
                self.assertNotEqual(changed, screen)
                self.assertIsNone(model_picker.antigravity_panel(changed))
        effort = picker('orch_up1_120')  # the Planner hint without its two rows
        self.assertIsNone(model_picker.antigravity_panel(effort.replace('←/→ Effort', '←/→ Planner  tab Next Field')))

    def test_the_receipt_that_names_both_roles_confirms_orchestrator(self):
        for name in ('receipt_120', 'receipt_32', 'receipt_carbon_120'):
            with self.subTest(name):
                message = model_picker.confirmation_lines(picker(name))[-1]
                self.assertTrue(model_picker.confirmation_matches('antigravity', message, 'Orchestrator'), message)
                self.assertFalse(model_picker.confirmation_matches('antigravity', message, 'Gemini Neon'), message)
                self.assertFalse(model_picker.confirmation_matches('antigravity', message, 'Orchestrator', effort='high'))
        for message in ('Model set to Orchestrator: Gemini Neon', 'Model set to Gemini Neon (High)',
                        'Model set to Orchestrator: Gemini Neon (High) plans'):
            with self.subTest(message):
                self.assertFalse(model_picker.confirmation_matches('antigravity', message, 'Orchestrator'))

    def test_an_effort_for_orchestrator_is_refused_without_a_slider_key(self):
        screen = model_picker.parse_antigravity(picker('orch_open_120'))
        entry = {'agent': 'antigravity'}
        with mock.patch.object(model_picker, 'move_to', return_value=screen), \
                mock.patch.object(model_picker, 'redraw') as key, \
                self.assertRaisesRegex(model_picker.PickerError, 'planner and executor'):
            model_picker.antigravity_apply(entry, 'Orchestrator', 'high', None, None, label='Orchestrator')
        key.assert_not_called()
        with mock.patch.object(model_picker, 'move_to', return_value={**screen, 'effort': 'medium'}), \
                mock.patch.object(model_picker, 'redraw') as key, \
                self.assertRaisesRegex(model_picker.PickerError, 'planner and executor'):
            model_picker.antigravity_apply(entry, 'Orchestrator', 'high', None, None, label='Orchestrator')
        key.assert_not_called()


if __name__ == '__main__':
    unittest.main()

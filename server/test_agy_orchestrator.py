"""B1560: agy's Orchestrator model shows its planner in the footer. Real captures from agy 1.6.3."""
import unittest_isolated  # noqa: F401

from pathlib import Path
import unittest

import footer
import terminal_input as terminal
from prompt_actions import plain

CAPTURES = Path(__file__).with_name('fixtures') / 'antigravity_1.6.3_orchestrator'
FULL = 'Orchestrator · Gemini Neon · high'
UNKNOWN = ('Orchestrator · high', 'Orchestrator · Gemini Carbon · xhigh', 'Orchestrator · Gemini Helium · high',
           'Orchestrator · Gemini 4 Neon · high', 'Orchestrator · Gemini Neon', 'Orchestrator · Gemini Neon · ultra',
           'Orchestrator · Gemini Neon · high · enter to run', 'Orchestrator · Press Enter to confirm · high',
           'Orchestrator · Confirm with Return', 'Conductor')


def capture(name):
    return (CAPTURES / f'{name}.ansi').read_text()


class OrchestratorFooterTests(unittest.TestCase):
    def test_choosers_offer_their_answers_at_each_width(self):
        for name, reject in (('command_four_120', 4), ('command_four_85', 4), ('command_four_50', 4), ('create_120', 2)):
            with self.subTest(name):
                card = terminal.approval(plain(capture(name)), agent='antigravity')
                self.assertTrue(card['actionable'])
                self.assertEqual(card['answers'], {'approve': 1, 'reject': reject})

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


if __name__ == '__main__':
    unittest.main()

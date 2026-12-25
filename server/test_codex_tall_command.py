"""B1729: a tall /command scrolls the input box, and Codex writes no prompt for it to the transcript. Only the empty box
after Enter can show that Codex took it. Screens: Codex 0.177.3 and 0.180.0, live at 60 columns by 40 rows."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from own_time import own_time

import terminal_input
from test_codex_0177_draft import CODEX
from test_codex_no_hint import Screen
from test_codex_startup import CASES, MESSAGE as SHORT, draft, empty, load

FIXTURES = Path(__file__).parent / 'fixtures'
MESSAGE = '/rename ' + '\n'.join(f'row {i}' for i in range(1, 34))


class CodexTallCommandTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(terminal_input, 'verify'))
        self.enterContext(patch.object(terminal_input, 'small_pane_reason', return_value=None))
        self.now = 1000.0
        self.enterContext(own_time(terminal_input, monotonic=lambda: self.now, sleep=self.sleep))

    def sleep(self, seconds):
        self.now += max(seconds, .01)

    def send(self, version, *, lands, message=MESSAGE, pasted=None, late_redraw=True):
        screens = {name: (FIXTURES / f'codex_{version}_tall_command' / f'{name}_60x40.ansi').read_text('utf-8')
                   for name in ('draft', 'sent')}
        screens['idle'] = empty(load(*next(case for case in CASES if case[0] == version and case[2] == 60))) + 'tether-width=60\n'
        screens['draft'] = pasted or screens['draft']
        self.keys, shown, late = [], ['idle'], []

        def run(command, **kwargs):
            if command[1] == 'paste-buffer':
                shown[0] = 'draft'
            elif command[1] == 'send-keys':
                self.keys.append(command[-1])
                if lands:
                    if late_redraw:
                        late.append('sent')  # Codex redraws a moment later: the next read still shows the draft.
                    else:
                        shown[0] = 'sent'
            elif command[1] == 'capture-pane' and late:
                stale, shown[0] = shown[0], late.pop()
                return Mock(stdout=screens[stale], returncode=0)
            return Mock(stdout=screens[shown[0]] if command[1] == 'capture-pane' else '', returncode=0)

        entry = dict(CODEX, agent_version=version, thread='pending-1-2', transcript='/nonexistent/pending-1-2.jsonl',
                     pending_conversation=True)
        proof = {}
        with patch('agents.codex_recheck', return_value=None):
            terminal_input.submit(entry, message, run, proof=proof)
        return proof

    def test_the_empty_box_confirms_a_tall_command(self):
        for version in ('0.177.3', '0.180.0'):
            with self.subTest(version=version):
                self.assertEqual(self.send(version, lands=True), {'delivered': True})
                self.assertEqual(self.keys, ['Enter'])

    def test_a_draft_that_stays_in_the_box_is_unconfirmed(self):
        for version in ('0.177.3', '0.180.0'):
            with self.subTest(version=version):
                with self.assertRaises(terminal_input.DeliveryUncertain):
                    self.send(version, lands=False)
                self.assertEqual(self.keys, ['Enter'])

    def test_a_collapsed_command_still_needs_the_transcript(self):
        message = '/rename ' + 'x' * 1005
        for version in ('0.177.3', '0.180.0'):
            with self.subTest(version=version):
                case = next(case for case in CASES if case[0] == version and case[2] == 60)
                label = draft(load(*case)).replace(SHORT, f'[Pasted Content {len(message)} chars]')
                with self.assertRaises(terminal_input.DeliveryUncertain):
                    self.send(version, lands=True, message=message, late_redraw=False, pasted=label + 'tether-width=60\n')
                self.assertEqual(self.keys, ['Enter'])

    def test_the_next_send_reads_a_status_that_took_the_hint_row(self):
        # B1762: after that /rename the empty box cuts the status at three rows above its hint. A draft blanks the
        # hint, so the status takes four rows. Anything else on the fourth row gets no Enter.
        for version in ('0.177.3', '0.180.0'):
            folder = FIXTURES / f'codex_{version}_tall_command'
            empty_box, filled = ((folder / f'{name}_60x40.ansi').read_text('utf-8') for name in ('next_empty', 'next'))
            rows = filled.split('\n')
            fourth = next(i for i, row in enumerate(rows) if '24row' in row)
            colour = rows[fourth][rows[fourth].index('\x1b[38;'):rows[fourth].index('24row')]
            entry = dict(CODEX, agent_version=version)
            run = Screen(empty_box, 60, filled)
            terminal_input.submit(entry, 'Reply OK 日本語', run)
            self.assertEqual(run.keys.count('Enter'), 1, run.keys)
            for label, row, above in (
                    ('a dim hint', '  \x1b[2mPaste pending.\x1b[0m', None),
                    ('a hint in another colour', '  \x1b[38;2;139;140;142mtab to queue message\x1b[39m', None),
                    ('the third row is still cut', f'  {colour}Paste pending.', '23row…')):
                with self.subTest(version=version, label=label):
                    changed = [*rows[:fourth], row, *rows[fourth + 1:]]
                    if above:
                        changed[fourth - 1] = changed[fourth - 1].replace('23row', above)
                    run = Screen(empty_box, 60, '\n'.join(changed))
                    with self.assertRaises(terminal_input.DraftUnverified):
                        terminal_input.submit(entry, 'Reply OK 日本語', run)
                    self.assertNotIn('Enter', run.keys)


if __name__ == '__main__':
    unittest.main()

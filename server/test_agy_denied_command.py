"""B1541: after a denied command, agy asks for the same command with a 6-row "Run this command?". Tether answers row 1
(Yes, once) and row 4 (No). The other four rows change agy's standing permissions: Tether never offers or presses them.
The captures are the real ones from agy 1.6.4 (fixtures/antigravity_1.6.4_denied), one for each cursor row."""
import unittest_isolated  # noqa: F401

from pathlib import Path
import unittest

import approval_identity
import push
import terminal_input as terminal
from prompt_actions import plain
from test_agy_file_approval import RUN_COMMANDS, ChooserHarness

FOLDER = Path(__file__).with_name('fixtures') / 'antigravity_1.6.4_denied'
STANDING = (2, 3, 5, 6)
# The version note on a tab that runs another version, and on a tab with no known version. Both must name 1.6.4 as the
# version Tether checked, so the tab's own version is never 1.6.4 here.
NOTES = {'1.7.0': r'knows this question from Antigravity CLI 1\.6\.4\. This tab runs Antigravity CLI 1\.7\.0\.',
         None: r'version of this tab is unknown\. Tether checked this question on Antigravity CLI 1\.6\.4\.'}
WIDTHS = (120, 50)
DENY_HERE = "No, and always deny for commands that start with 'touch' in this conversation"


def screen(width, row=1):
    name = f'command_{width}' + (f'_row{row}' if row > 1 else '')
    return '\n'.join(line.rstrip() for line in plain((FOLDER / f'{name}.ansi').read_text()).splitlines())


def card(text):
    return terminal.approval(text, agent='antigravity')


def changed(text, old, new):
    assert old in text, old
    return text.replace(old, new, 1)


def without_row(text, row):
    """The chooser without `row` (one line, 120 columns), its later rows renumbered."""
    lines = [line for line in text.splitlines() if not line.startswith(f'  {row}. ')]
    for number in range(row + 1, 7):
        lines = [line.replace(f'  {number}. ', f'  {number - 1}. ', 1) if line.startswith(f'  {number}. ') else line
                 for line in lines]
    return '\n'.join(lines)


# Screens agy did not draw: each must be read-only.
UNKNOWN = {
    'another command in row 2': (120, lambda t: changed(t, "that start with 'touch'\n", "that start with 'rm'\n")),
    'another command in row 5': (120, lambda t: changed(t, "'touch' in this conversation",
                                                       "'rm' in this conversation")),
    'another command in row 6': (120, lambda t: changed(t, "deny for commands that start with 'touch' (P",
                                                       "deny for commands that start with 'rm' (P")),
    'another Yes': (120, lambda t: changed(t, 'Yes, run command', 'Yes, run all commands')),
    'another No': (120, lambda t: changed(t, 'No, cancel', 'No, cancel everything')),
    'rows 4 and 5 swapped': (120, lambda t: changed(changed(changed(
        t, '4. No, cancel', '4. HOLD'), f'5. {DENY_HERE}', '5. No, cancel'), '4. HOLD', f'4. {DENY_HERE}')),
    'five rows': (120, lambda t: without_row(t, 6)),
    'five rows without row 5': (120, lambda t: without_row(t, 5)),
    'a seventh row': (120, lambda t: changed(t, '\n\n  ↑/↓', '\n  7. No, and stop\n\n  ↑/↓')),
    'a number twice': (120, lambda t: changed(t, '  6. No', '  5. No')),
    'another footer': (120, lambda t: changed(t, 'edit/expand command', 'edit/expand command · ctrl+r Review')),
    'an indented question': (120, lambda t: changed(t, '\nRun this command?', '\n  Run this command?')),
    'text after the chooser': (120, lambda t: t.rstrip() + '\nmore'),
    'an indented wrap': (50, lambda t: changed(t, "\nwith 'touch' in this", "\n     with 'touch' in this")),
    'a wrap where the word fits': (50, lambda t: changed(t, "commands that start\nwith 'touch' in",
                                                         "commands that\nstart with 'touch' in")),
    'a cut last row': (50, lambda t: changed(t, "(Persist to settings.json)\n\n", "(Persist to set\n\n")),
}


class DeniedCommandTests(ChooserHarness):
    def setUp(self):
        super().setUp()
        self.entry['agent_version'] = '1.7.0'

    def show_rows(self, width, start=1):
        """The card with the cursor on row `start`; each arrow then shows the real capture of the row it reaches."""
        self.command = RUN_COMMANDS[0]
        self.at = start
        self.width = width
        self.frames = None
        self.keys.clear()
        return terminal.live_status(self.entry, self.run_tmux)['approval']

    def run_tmux(self, command, **kwargs):
        if self.frames is not None:
            return super().run_tmux(command, **kwargs)
        if command[1] == 'send-keys':
            self.keys.append(command[-1])
            self.at += {'Down': 1, 'Up': -1}.get(command[-1], 0)
            return None
        self.frames = [screen(self.width, self.at)]
        try:
            return super().run_tmux(command, **kwargs)
        finally:
            self.frames = None

    def test_the_card_offers_the_one_time_rows_only(self):
        for width in WIDTHS:
            for row in range(1, 7):
                with self.subTest(width=width, row=row):
                    shown = self.show_rows(width, row)
                    self.assertTrue(shown['actionable'])
                    self.assertEqual([(o['id'], o['text']) for o in shown['options']],
                                     [(1, 'Yes, run command'), (4, 'No, cancel')])
                    self.assertEqual(shown['answers'], {'approve': 1, 'reject': 4})
                    self.assertEqual(shown['screenKeys'], [])
                    self.assertIn('touch /srv/agyrun/abcdefg/done.txt && sleep 1', shown['text'])
                    self.assertTrue(push.quick_approval(shown))

    def test_yes_and_no_reach_their_rows_from_every_row(self):
        for width in WIDTHS:
            for start in range(1, 7):
                for answer, target in (({'choice': 1}, 1), ({'action': 'approve'}, 1), ({'choice': 4}, 4)):
                    with self.subTest(width=width, start=start, answer=answer):
                        approval_identity.answered(self.entry)
                        shown = self.show_rows(width, start)
                        terminal.respond_approval(self.entry, shown['id'], run=self.run_tmux, **answer)
                        arrow = 'Down' if target > start else 'Up'
                        self.assertEqual(self.keys, [arrow] * abs(target - start) + ['Enter'])
                        self.assertEqual(self.at, target)

    def test_the_standing_rows_take_no_key(self):
        for width in WIDTHS:
            for start in range(1, 7):
                for row in STANDING:
                    with self.subTest(width=width, start=start, row=row):
                        shown = self.show_rows(width, start)
                        with self.assertRaisesRegex(RuntimeError, r'standing permissions.*' + NOTES['1.7.0']):
                            terminal.respond_approval(self.entry, shown['id'], choice=row, run=self.run_tmux)
                        self.assertEqual(self.keys, [])

    def test_an_unknown_variant_takes_no_key(self):
        for name, (width, change) in UNKNOWN.items():
            with self.subTest(name=name):
                text = change(screen(width))
                self.assertNotEqual(text, screen(width))
                found = card(text)
                self.assertFalse(found['actionable'])
                self.assertIsNone(found['answers']['approve'])
                shown = self.show(None, text)
                self.assertFalse(shown['actionable'])
                self.keys.clear()
                for answer in ({'choice': 1}, {'choice': 4}, {'choice': 5}, {'action': 'approve'}):
                    with self.assertRaisesRegex(RuntimeError, NOTES['1.7.0']):
                        terminal.respond_approval(self.entry, shown['id'], run=self.run_tmux, **answer)
                self.assertEqual(self.keys, [])

    def test_a_change_before_enter_sends_no_enter(self):
        shown = self.show(None, screen(120))
        self.keys.clear()
        real = self.run_tmux

        def run(command, **kwargs):
            if command[1] == 'capture-pane' and self.keys:  # after the first Down agy asks for another command
                self.frames = [screen(120, 2).replace("'touch'", "'rm'")]
            return real(command, **kwargs)
        with self.assertRaises(RuntimeError):
            terminal.respond_approval(self.entry, shown['id'], choice=4, run=run)
        self.assertEqual(self.keys, ['Down'])

    def test_no_raw_key_answers_it_and_the_refusal_names_1_6_4(self):
        screens = {f'{width} row {row}': screen(width, row) for width in WIDTHS for row in range(1, 7)}
        screens.update((name, change(screen(width))) for name, (width, change) in UNKNOWN.items())
        for width in WIDTHS:  # the pane is too short: the question, or the question and row 1, scrolled off
            text = screen(width)
            screens[f'{width} no question'] = text.partition('Run this command?\n')[2]
            screens[f'{width} last rows'] = text[text.index('  4. No, cancel'):]
        for version, note in NOTES.items():
            self.entry['agent_version'] = version
            for name, text in screens.items():
                with self.subTest(version=version, name=name):
                    with self.assertRaisesRegex(terminal.AntigravityCommandKeyRefused, note):
                        terminal.refuse_agy_question_screen(self.entry, text)
                    self.assertRegex(terminal.agy_screen_note(self.entry, text), note)

    def test_the_four_row_chooser_keeps_its_version(self):
        # Its rows have no "always deny", also when the command itself has these words.
        path = FOLDER.with_name('antigravity_1.6.4_approval') / 'command_four_120.ansi'
        text = plain(path.read_text())
        quoted = text.replace('Run this command?', '   echo always deny for commands\n\nRun this command?')
        self.assertNotEqual(quoted, text)
        for shown in (text, quoted):
            self.assertIn('question from Antigravity CLI 1.5.30.', terminal.agy_screen_note(self.entry, shown))

    def test_other_agents_do_not_read_it_as_an_antigravity_chooser(self):
        for agent in ('codex', 'claude'):
            with self.subTest(agent=agent):
                found = terminal.approval(screen(120), claude=agent == 'claude', agent=agent)
                self.assertFalse(found and found['_agy_denied'])


if __name__ == '__main__':
    unittest.main()

"""B1382: the 4-row and 6-row Antigravity command choosers offer Approve only when the screen shows the whole command of
this agy process's transcript (fixtures/antigravity_1.6.4_command)."""
import unittest_isolated  # noqa: F401

import json
from pathlib import Path

import push
import terminal_input as terminal
from test_agy_file_approval import ChooserHarness

FOLDER = Path(__file__).with_name('fixtures') / 'antigravity_1.6.4_command'
COMMANDS = json.loads((FOLDER / 'commands.json').read_text())
WHOLE = ('wrap_120', 'wrap_50', 'long_120', 'lines_120', 'lines_50', 'token_50', 'short_50')
CUT = ('long_50', 'long_50x20', 'many_120', 'many_50x20')


def capture(name):
    return (FOLDER / f'{name}.ansi').read_text()


class CommandRequestTests(ChooserHarness):
    def show_command(self, name, command):
        text = terminal.prompt_actions.plain(capture(name))
        self.show(name, '\n'.join(row.rstrip() for row in text.splitlines()))
        self.command = command
        return terminal.live_status(self.entry, self.run_tmux)['approval']

    def assert_no_only(self, card):
        self.assertTrue(card['actionable'])
        self.assertIsNone(card['answers']['approve'])
        self.assertEqual([option['text'] for option in card['options']], ['No, cancel'])
        self.assertIn(terminal.AGY_COMMAND_NOT_WHOLE, card['text'])
        self.assertIsNone(push.quick_approval(card))
        for choice, action in ((1, None), (2, None), (3, None), (None, 'approve')):
            with self.assertRaisesRegex(RuntimeError, r'Antigravity CLI 1\.6\.4'):
                terminal.respond_approval(self.entry, card['id'], choice=choice, action=action, run=self.run_tmux)
        self.assertEqual(self.keys, [])

    def test_a_whole_command_gets_approve_and_the_card_shows_it_exactly(self):
        for name in WHOLE:
            with self.subTest(name=name):
                card = self.show_command(name, COMMANDS[name])
                self.assertEqual(card['answers'], {'approve': 1, 'reject': 4})
                self.assertIn(f'{terminal.AGY_REQUEST_HEAD}\n{COMMANDS[name]}', card['text'])
                terminal.respond_approval(self.entry, card['id'], action='approve', run=self.run_tmux)
                self.assertEqual(self.keys, ['Enter'])

    def test_a_cut_or_unread_command_gets_no_only(self):
        self.entry['agent_version'] = '1.6.4'
        for name in CUT:
            with self.subTest(name=name):
                self.assert_no_only(self.show_command(name, COMMANDS[name]))

    def test_a_pane_under_34_columns_takes_no_answer(self):
        card = self.show_command('short_30', COMMANDS['short_50'])
        self.assertFalse(card['actionable'])

    def test_a_command_the_screen_does_not_show_gets_no_only(self):
        self.entry['agent_version'] = '1.6.4'
        wrapped, lines = COMMANDS['wrap_50'], COMMANDS['lines_120']
        for name, command in (('wrap_50', wrapped + ' && rm -r x'), ('wrap_50', wrapped[:-9]),
                              ('wrap_50', wrapped.replace('delta', 'gamma')), ('lines_120', lines + '\necho four'),
                              ('lines_120', lines.replace('\n', ' ')), ('wrap_50', None),
                              ('wrap_50', wrapped + '\u202e')):
            with self.subTest(name=name, command=command):
                self.assert_no_only(self.show_command(name, command))

    def test_a_request_frame_that_does_not_parse_takes_no_answer(self):
        six = (FOLDER.parent / 'antigravity_1.6.4_denied' / 'command_120.ansi').read_text()
        for name, raw in (('4-row', capture('short_50')), ('6-row', six)):
            screen = '\n'.join(row.rstrip() for row in terminal.prompt_actions.plain(raw).splitlines())
            for change, old, new in (('renamed title', '\nCommand\n', '\nRunner\n'),
                                     ('no head', 'Requesting permission for:', 'Wants:'),
                                     ('unknown row', 'Requesting permission for:', 'WARNING\nRequesting permission for:'),
                                     ('no indent', '\n   ', '\n')):
                with self.subTest(name=name, change=change):
                    changed = screen.replace(old, new)
                    self.assertNotEqual(changed, screen)
                    parsed = terminal.approval(changed, agent='antigravity') or {}
                    self.assertFalse(parsed.get('actionable'))

    def test_a_wrapped_row_never_stands_for_a_new_line(self):
        self.assertTrue(terminal._agy_rows_are(('   echo a', '   b'), 'echo a\nb'))
        for command in ('echo a   b', 'echo a    b'):
            self.assertFalse(terminal._agy_rows_are(('   echo a', '   b'), command))

    def test_no_still_answers_a_cut_command(self):
        card = self.show_command('many_120', COMMANDS['many_120'])
        for row in (2, 3, 4):  # the cursor moves down the four rows
            self.frames.append(self.frames[0].replace('> 1. ', '  1. ').replace(f'  {row}. ', f'> {row}. '))
        del self.frames[1]
        terminal.respond_approval(self.entry, card['id'], choice=4, run=self.run_tmux)
        self.assertEqual(self.keys, ['Down', 'Down', 'Down', 'Enter'])

    def test_the_expanded_editor_offers_nothing(self):
        for name in ('short_120_ctrlg', 'many_120_ctrlg'):
            with self.subTest(name=name):
                self.assertIsNone(terminal.antigravity_approval(terminal.prompt_actions.plain(capture(name))))

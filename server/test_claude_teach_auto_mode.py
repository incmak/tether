"""Claude's "Teach auto mode about your environment?" card (B1407): read it, answer it, and never paste under it."""
import unittest_isolated  # noqa: F401
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import choice_state
import footer
import terminal_input as terminal

FIXTURES = Path(__file__).with_name('fixtures')
OLD, NEW = FIXTURES / 'claude_2.1.346_teach_auto_mode', FIXTURES / 'claude_2.1.358_teach_auto_mode'
CARDS = (OLD / 'fullscreen-120.ansi', OLD / 'inline-120.ansi', NEW / 'fullscreen-120.ansi',
         NEW / 'fullscreen-second-47.ansi', NEW / 'named-120.ansi', NEW / 'named-inline-47.ansi', NEW / 'draft-120.ansi')
ENTRY = {'id': '%1407', 'agent': 'claude', 'thread': 'session'}
OPTIONS = ['Yes', 'Not now', "Don't show again"]


def frame(name):
    return (NEW / f'{name}.ansi').read_text()


CLOSED = '─' * 80 + '\n❯ \n' + '─' * 80 + '\n'  # the input box: what follows an answered menu


class TeachAutoModeTests(unittest.TestCase):
    def screen(self, *frames):
        """A run() that shows each frame once, then the last one, and records the keys and pastes."""
        frames, sent = list(frames), []

        def run(argv, **kwargs):
            if argv[1] in ('send-keys', 'paste-buffer'):
                sent.append(argv[-1] if argv[1] == 'send-keys' else 'paste')
            shown = ''
            if argv[1] == 'capture-pane':
                shown = frames.pop(0) if len(frames) > 1 else frames[0]
            return subprocess.CompletedProcess(argv, 0, stdout=shown, stderr='')
        return run, sent

    def test_the_card_is_a_question_with_three_choices_in_both_layouts(self):
        for path in CARDS:
            with self.subTest(f'{path.parent.name}/{path.name}'), patch.object(terminal, '_attention_seen', {}):
                styled = path.read_text()
                attention = terminal.attention(ENTRY, terminal.ANSI_SGR.sub('', styled), False, styled_screen=styled)
                self.assertEqual(attention['reason'], 'menu')
                self.assertTrue(attention['menu_verified'])
                self.assertEqual(attention['question'], 'Teach auto mode about your environment?\nAuto mode works better '
                                                        'when it knows your environment. Takes about a minute.')
                self.assertEqual([option['text'] for option in attention['options']], OPTIONS)
                kind, binding = terminal.screen_key_prompt(ENTRY, styled)
                self.assertEqual((kind, set(binding['screenKeys'])), ('menu', {'Up', 'Down', 'Enter', 'Escape'}))

    def test_an_ignored_enter_is_unconfirmed_though_the_input_box_shows_below(self):
        screen = terminal.ANSI_SGR.sub('', frame('fullscreen-120'))
        revision = terminal.menu_digest(choice_state.claude_confirm_menu(screen))
        with patch.object(terminal, 'verify'), self.assertRaisesRegex(terminal.DeliveryUncertain, 'question close'):
            terminal.menu_choose(ENTRY, 1, OPTIONS[0], run=lambda argv, **_: subprocess.CompletedProcess(argv, 0, screen),
                                 sleep=lambda _: None, revision=revision)

    def test_an_answer_moves_the_cursor_and_presses_enter_on_the_chosen_row(self):
        first, keys = frame('fullscreen-120'), []
        rows = [f'{index}. {text}' for index, text in enumerate(OPTIONS, 1)]
        plain = terminal.ANSI_SGR.sub('', first)

        def run(argv, **kwargs):
            if argv[1] == 'send-keys':
                keys.append(argv[-1])
            shown = plain
            for index, row in enumerate(rows):
                shown = shown.replace(('  ❯ ' if index == 0 else '    ') + row,
                                      ('  ❯ ' if index == keys.count('Down') else '    ') + row)
            return subprocess.CompletedProcess(argv, 0, stdout=CLOSED if 'Enter' in keys else shown)

        for choice, expected in ((1, ['Enter']), (2, ['Down', 'Enter']), (3, ['Down', 'Down', 'Enter'])):
            with self.subTest(choice), patch.object(terminal, 'verify'):
                keys.clear()
                revision = terminal.menu_digest(choice_state.claude_confirm_menu(plain))
                terminal.menu_choose(ENTRY, choice, OPTIONS[choice - 1], run=run, sleep=lambda _: None, revision=revision)
                self.assertEqual(keys, expected)

    def test_a_partly_matching_card_is_not_answered_and_gets_no_paste(self):
        card, rule = frame('fullscreen-120'), '─' * 120
        changed = {'narrow': frame('narrow-30'),
                   'another title': card.replace('Teach auto mode about your environment?', 'Teach auto mode?'),
                   'another key hint': card.replace('esc to cancel', 'esc to exit'),
                   'a longer key hint': card.replace('esc to cancel', 'esc to cancel · tab to amend'),
                   'cut option': card.replace("Don't show again", "Don't show…"),
                   'missing number': card.replace('2. ', '3. '),
                   'other rule width': card.replace(rule, rule[:-1], 1),
                   'other box rule': rule[:40].join(card.rsplit(rule, 2)[:2]) + rule + card.rsplit(rule, 1)[1],
                   'other named box rule': frame('named-120').replace(' my-task ─', ' my-tas ─')}
        for name, styled in changed.items():
            with self.subTest(name):
                self.assertNotEqual(styled, card)
                self.assertIsNone(choice_state.claude_confirm_menu(styled))
                self.assertEqual(terminal.screen_key_prompt(ENTRY, styled, self.screen(styled)[0]), (None, {}))
                run, sent = self.screen(styled)
                with patch.object(terminal, 'verify'), self.assertRaisesRegex(RuntimeError, 'cannot read, so Tether typed nothing'):
                    terminal.submit(ENTRY, 'hello', run)
                self.assertEqual(sent, [])

    def test_only_the_input_box_may_follow_the_card(self):
        card, rule = frame('fullscreen-120'), '─' * 120
        plain = terminal.ANSI_SGR.sub('', card).rstrip()
        for name, styled in {'chat row': plain + '\n● done', 'second dialog': plain + f'\n{rule}\n  Another?',
                             'no closing rule': plain[:plain.rindex(rule)].rstrip()}.items():
            with self.subTest(name):
                self.assertIsNone(choice_state.claude_confirm_menu(styled))
        self.assertIsNotNone(choice_state.claude_confirm_menu(plain))

    def test_a_send_while_the_card_shows_pastes_nothing_and_says_why(self):
        for path in CARDS:
            with self.subTest(f'{path.parent.name}/{path.name}'), patch.object(terminal, 'verify'):
                run, sent = self.screen(path.read_text())
                with self.assertRaisesRegex(RuntimeError, 'asking you to pick an option. Answer it above, then send again'):
                    terminal.submit(ENTRY, 'hello', run)
                self.assertEqual(sent, [])

    def test_a_card_that_opens_after_the_paste_gets_no_enter(self):
        # draft-120 shows the whole message under the card. Before B1407 Tether verified it, and Enter picked "Yes".
        for name, message in (('draft-120', 'half a draft'), ('fullscreen-120', 'half a draft')):
            with (self.subTest(name), patch.object(terminal, 'verify'), patch.object(terminal, 'PASTE_BUDGET', 0),
                  patch.object(terminal, '_typed_in_pane', return_value=False)):
                run, sent = self.screen(frame('answered-120'), frame(name))
                with self.assertRaises(terminal.DraftUnverified) as raised:
                    terminal.submit(ENTRY, message, run)
                self.assertEqual(sent, ['paste'])
                self.assertIn('Answer it or close it first', str(raised.exception))
                self.assertNotIn('press Enter to send', str(raised.exception))

    def test_a_draft_that_quotes_a_menu_does_not_hide_the_card(self):
        for name in ('draft-120', 'narrow-30'):
            with self.subTest(name), patch.object(terminal, 'verify'), patch.object(terminal, 'PASTE_BUDGET', 0), \
                    patch.object(terminal, '_typed_in_pane', return_value=False):
                under = frame(name)
                box = under.rindex('❯')
                line = under.index('\n', box)
                under = under[:box] + '❯\xa0look:\n  ❯ 1. Yes' + under[line:]
                self.assertTrue(choice_state.claude_question_open(under))
                run, sent = self.screen(frame('answered-120'), under)
                with self.assertRaisesRegex(terminal.DraftUnverified, 'Answer it or close it first'):
                    terminal.submit(ENTRY, 'look:\n❯ 1. Yes', run)
                self.assertEqual(sent, ['paste'])

    def test_a_card_without_the_input_box_on_screen_still_says_answer_it(self):
        lines = (OLD / 'inline-120.ansi').read_text().split('\n')
        top = max(i for i, line in enumerate(lines) if '─' * 120 in line)
        card = '\n'.join(lines[top:])
        self.assertIsNotNone(choice_state.claude_confirm_menu(card))
        with patch.object(terminal, 'verify'), patch.object(terminal, 'PASTE_BUDGET', 0), \
                patch.object(terminal, '_typed_in_pane', return_value=False):
            run, sent = self.screen(card)
            with self.assertRaisesRegex(RuntimeError, 'asking you to pick an option'):
                terminal.submit(ENTRY, 'hello', run)
            self.assertEqual(sent, [])
            run, sent = self.screen(frame('answered-120'), card)
            with self.assertRaisesRegex(terminal.DraftUnverified, 'Answer it or close it first'):
                terminal.submit(ENTRY, 'hello', run)
            self.assertEqual(sent, ['paste'])

    def test_an_approval_that_opens_after_the_paste_does_not_say_press_enter(self):
        approval = (FIXTURES / 'claude_2.1.358_screens' / 'canary_permission_120.ansi').read_text()
        with patch.object(terminal, 'verify'), patch.object(terminal, 'PASTE_BUDGET', 0), \
                patch.object(terminal, '_typed_in_pane', return_value=False):
            run, sent = self.screen(frame('answered-120'), approval)
            with self.assertRaisesRegex(terminal.DraftUnverified, 'Answer it or close it first'):
                terminal.submit(ENTRY, 'hello', run)
            self.assertEqual(sent, ['paste'])

    def test_the_mode_switch_and_unqueue_press_nothing_under_the_card(self):
        for path in (*CARDS, NEW / 'narrow-30.ansi'):
            with self.subTest(f'{path.parent.name}/{path.name}'):
                pressed = []
                with self.assertRaises(RuntimeError) as raised:
                    footer.set_mode(lambda: footer.mode_screen(path.read_text()), lambda: pressed.append('BTab'), 'default',
                                    sleep=lambda _: None)
                self.assertEqual(pressed, [])
                if 'inline' not in path.name and '30' not in path.name:
                    self.assertEqual(str(raised.exception), footer.QUESTION_OPEN)
        queued = frame('draft-120').replace('half a draft', terminal.QUEUE_HINT)
        run, sent = self.screen(queued)
        with patch.object(terminal, 'verify'), self.assertRaisesRegex(RuntimeError, 'asking you to pick an option'):
            terminal.unqueue(ENTRY, run, lambda _: None)
        self.assertEqual(sent, [])

    def test_text_that_only_quotes_the_card_does_not_block_a_send(self):
        box = frame('answered-120')
        self.assertFalse(choice_state.claude_question_open(box))
        plain = terminal.ANSI_SGR.sub('', box)
        rule = '─' * 120
        card = '\n'.join(['  ' + '─' * 100, '  Teach auto mode about your environment?', '', '  ❯ 1. Yes', '    2. Not now'])
        in_chat = plain.replace('● ok', '● ok\n' + card)
        in_draft = plain.replace(f'{rule}\n❯', f'{rule}\n❯ look:\n  ❯ 1. Yes\n    2. Not now', 1)
        at_edge = plain.replace('● ok', '● ok\n' + card.replace('  ' + '─' * 100, '─' * 40) + '\n● That was the old card')
        for name, screen in (('chat', in_chat), ('draft', in_draft), ('chat at the edge', at_edge)):
            with self.subTest(name):
                self.assertNotEqual(screen, plain)
                self.assertFalse(choice_state.claude_question_open(screen))


if __name__ == '__main__':
    unittest.main()

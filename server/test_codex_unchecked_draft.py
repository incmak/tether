"""B1181: a Codex version Tether has not checked. A message whose draft it cannot prove is refused before the paste, and
the error names the version. Codex 0.180.0 is checked: real captures in fixtures/codex_0.180.0_draft/."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
import unittest
from unittest.mock import patch

from own_time import own_time

import codex_wrap
import terminal_input
from test_codex_0177_draft import CODEX, FIXTURES as OLD, MESSAGES as OLD_MESSAGES, Pane, empty, load, width_of, with_rows
from test_codex_0177_frame import FakeTmux

NEW = OLD.with_name('codex_0.180.0_draft')
MESSAGES = json.loads((NEW / 'messages.json').read_text(encoding='utf-8'))
FRAMED = sorted(name for name in MESSAGES if not name.startswith('scrolled-'))
PICTURE = str(terminal_input.uploads.ROOT / '00000001-image.png')
GENERIC = str(terminal_input.DraftUnverified())


class Quiet(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(terminal_input, 'verify'))
        self.enterContext(patch.object(terminal_input, 'small_pane_reason', return_value=None))
        self.enterContext(own_time(terminal_input, sleep=lambda _: None))


class Codex0180DraftTest(Quiet):
    ENTRY = dict(CODEX, agent_version='0.180.0')

    def test_each_real_wrapped_draft_is_the_wrap_and_gets_one_enter(self):
        for name in FRAMED:
            message, width = MESSAGES[name], width_of(name)
            with self.subTest(name):
                draft = terminal_input.prompt_draft(self.ENTRY, FakeTmux(load(name, NEW), width))
                self.assertGreaterEqual(len(draft), 2)
                self.assertEqual([row.rstrip() for row in draft],
                                 [row.rstrip() for row in codex_wrap.rows(message, width - 3)])
                run = Pane(empty(name, NEW), width, load(name, NEW))
                terminal_input.submit(self.ENTRY, message, run)
                self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_a_changed_draft_gets_no_enter(self):
        for name in FRAMED:
            screen = load(name, NEW)
            head, tail = screen.rsplit('OK', 1)
            run = Pane(empty(name, NEW), width_of(name), head + 'NO' + tail)
            with self.subTest(name), self.assertRaises(terminal_input.DraftUnverified):
                terminal_input.submit(self.ENTRY, MESSAGES[name], run)
            self.assertNotIn('Enter', run.keys)

    def test_reads_a_real_scrolled_draft_as_its_tail(self):
        name = 'scrolled-paragraphs-120'
        draft = terminal_input.prompt_draft(self.ENTRY, FakeTmux(load(name, NEW), 120))
        self.assertTrue(draft.scrolled)
        self.assertTrue(terminal_input._long_draft('codex', draft, MESSAGES[name]))
        self.assertFalse(terminal_input._long_draft('codex', draft, MESSAGES[name].replace('End of the', 'End of a')))


class UncheckedVersionTest(Quiet):
    VERSIONS = {'0.177.4': 'Codex 0.177.4', 'v0.181.0': 'Codex 0.181.0', None: 'this Codex version'}

    def refuse(self, version, message, run):
        with self.assertRaises(terminal_input.DraftUnverified) as raised:
            terminal_input.submit(dict(CODEX, agent_version=version), message, run)
        self.assertNotIn('Enter', run.keys)
        return raised.exception

    def test_refuses_a_message_that_wraps_before_the_paste(self):
        for version, label in self.VERSIONS.items():
            for name, message in OLD_MESSAGES.items():
                if name == 'scrolled-60':
                    continue  # The next test.
                run = Pane(empty(name), width_of(name), load(name))
                with self.subTest(version=version, name=name):
                    error = self.refuse(version, message, run)
                    self.assertFalse(run.pasted)
                    self.assertFalse(error.pasted)
                    self.assertIn(f'did not paste this message, because it has not checked how {label} draws', str(error))

    def test_a_box_whose_rule_shows_the_wrap_width_still_checks_the_tail(self):
        # This capture has no footer below the closing rule, so the rule gives Tether the width on every version.
        # The tail matches, Enter goes once, and only the transcript confirms it (none here).
        name = 'scrolled-60'
        for version in self.VERSIONS:
            run = Pane(empty(name), 60, load(name))
            with self.subTest(version=version):
                with self.assertRaises(terminal_input.DeliveryUncertain):
                    terminal_input.submit(dict(CODEX, agent_version=version), OLD_MESSAGES[name], run)
                self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_refuses_only_pictures_before_the_paste(self):
        for version, label in self.VERSIONS.items():
            run = Pane(empty('two-rows-120'), 120)
            with self.subTest(version=version):
                self.assertIn(label, str(self.refuse(version, PICTURE, run)))
                self.assertFalse(run.pasted)

    def test_still_sends_what_needs_no_wrap_model(self):
        for version in self.VERSIONS:
            for message, rows in (('Reply with OK.', ['Reply with OK.']), ('First.\nLast line', ['First.', 'Last line'])):
                run = Pane(empty('two-rows-120'), 120, with_rows('two-rows-120', rows))
                with self.subTest(version=version, rows=rows):
                    terminal_input.submit(dict(CODEX, agent_version=version), message, run)
                    self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_a_text_that_collapses_into_a_label_still_gets_its_enter(self):
        run = Pane(empty('two-rows-120'), 120, with_rows('two-rows-120', ['[Pasted Content 1200 chars]']))
        with self.assertRaises(terminal_input.DeliveryUncertain):  # Only the transcript confirms it (none here).
            terminal_input.submit(dict(CODEX, agent_version='0.181.0'), 'word ' * 239 + 'done.', run)
        self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_a_draft_it_cannot_prove_after_the_paste_names_the_version(self):
        for version, label in self.VERSIONS.items():
            run = Pane(empty('two-rows-120'), 120, with_rows('two-rows-120', ['Reply with NO.']))
            with self.subTest(version=version):
                error = self.refuse(version, 'Reply with OK.', run)
                self.assertTrue(run.pasted)
                self.assertTrue(error.pasted)
                self.assertEqual(str(error), f'{GENERIC} Tether has not checked how {label} draws a long message.')

    def test_text_with_a_picture_stays_in_the_box_for_review(self):
        # Every version leaves this draft for "Review in terminal": here its error names the version too.
        run = Pane(empty('two-rows-120'), 120, with_rows('two-rows-120', ['[Image #1] Reply with OK.']))
        error = self.refuse('0.181.0', f'{PICTURE} Reply with OK.', run)
        self.assertTrue(run.pasted)
        self.assertIn('Codex 0.181.0', str(error))

    def test_a_resize_before_the_paste_predicts_with_the_new_width(self):
        # Tether resizes a small pane whose input box is hidden, then reads it again (review r1 of B1181).
        fits_120 = 'Reply with OK, and please add nothing else.'  # Two rows at 30 columns.
        wraps_60 = 'Reply with the single word OK. This sentence only makes the message wrap here.'
        cases = ((30, 120, 'two-rows-120', fits_120, True), (160, 60, 'three-rows-60', wraps_60, False))
        for before, after, name, message, sent in cases:
            run = Pane('A clipped panel\nNo input marker\n', before, with_rows(name, [message]))

            def resize(_run, run=run, name=name, after=after):
                run.screen, run.width = empty(name), after

            with self.subTest(before=before, after=after), \
                    patch.object(terminal_input, 'small_pane_reason', return_value='small'), \
                    patch.object(terminal_input.window_size, 'apply', side_effect=resize) as apply:
                if sent:
                    terminal_input.submit(dict(CODEX, agent_version='0.181.0'), message, run)
                else:
                    self.assertFalse(self.refuse('0.181.0', message, run).pasted)
                apply.assert_called_once()
                self.assertEqual((run.pasted, run.keys.count('Enter')), (sent, int(sent)))

    def test_without_a_pane_width_the_check_after_the_paste_decides(self):
        message = OLD_MESSAGES['two-rows-120']
        box = terminal_input._DraftRows([], complete=True, height=0)
        self.assertFalse(terminal_input._codex_unchecked_refusal(box, message, [message]))
        box.pane_width = 120
        self.assertTrue(terminal_input._codex_unchecked_refusal(box, message, [message]))

    def test_a_checked_version_keeps_its_own_errors(self):
        name = 'two-rows-120'
        error = self.refuse('0.177.3', OLD_MESSAGES[name], Pane(empty(name), 120, with_rows(name, ['Another draft'])))
        self.assertEqual(str(error), GENERIC)


if __name__ == '__main__':
    unittest.main()

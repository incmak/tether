"""B1226: a plain message to Antigravity gets Enter only on a screen that shows exactly that message."""
import unittest_isolated  # noqa: F401
import json
from pathlib import Path
import time
import unittest
from unittest.mock import Mock, patch

import terminal_input as terminal

DRAFTS = Path(__file__).with_name('fixtures') / 'antigravity_1.6.3_drafts'
OK = ' Reply with only: ok'
CAPPED = 'alpha beta gamma ' * 50 + OK
FORTY = '\n'.join(f'line {i}' for i in range(40))
SENT = {
    'short_36x45': 'Say ok only.', 'short_100x40': 'Say ok only.',
    'long900_36x40': 'word ' * 175 + OK, 'long3000_36x40': 'phrase ' * 430 + OK,
    'lines14_36x40': '\n'.join(f'line {i}' for i in range(14)) + OK,
    'lines16_36x45': '\n'.join(f'line {i}' for i in range(15)) + '\n' + OK,
    'capped_36x16': CAPPED, 'capped_60x16': CAPPED, 'capped_36x40': CAPPED,
    'file2_36x45': 'Reply with only ok, use no tools @nosuch',
    'emoji_60x16': 'Tests pass ✅ 👍🏽 ⚠️ ❤️ 😀 नमस्ते café “x” → y.' + OK, 'cjk_36x45': '請只回答 ok。' * 12,
    'busy2_36x30': 'Then say ok only.', 'busy3_36x30': '\n'.join(f'row {i}' for i in range(17)) + OK,
    'busy4_120x45': 'later ' * 60 + OK,
}
ENTRY = {'id': '%1', 'agent': 'antigravity', 'agent_version': '1.6.3'}


def screen(name):
    return (DRAFTS / f'{name}.ansi').read_text()


class PromptDraftTest(unittest.TestCase):
    def check(self, styled, message):
        with patch.object(terminal, 'verify'), patch.object(terminal, 'AGY_COMMAND_BUDGET', 0), \
                patch.object(terminal, 'capture', return_value=styled):
            return terminal._agy_prompt_screen(ENTRY, Mock(side_effect=AssertionError('no key')), message)

    def refused(self, styled, message, text='does not show exactly this message'):
        with self.assertRaisesRegex(RuntimeError, text):
            self.check(styled, message)

    def test_real_drafts_show_their_own_message_and_no_other(self):
        for name, message in SENT.items():
            with self.subTest(name=name):
                self.check(screen(name), message)
                self.refused(screen(name), 'Something else')
                if ' lines]' not in screen(name):  # a paste folded by lines shows only their number
                    self.refused(screen(name), message + ' and more')
                if '[Pasted' not in screen(name) and '↑' not in screen(name):
                    self.refused(screen(name), 'X' + message[1:])

    def test_text_typed_after_the_paste_refuses(self):
        self.refused(screen('foreign1_60x16'), 'Reply with only ok')
        self.refused(screen('foreign3_36x45'), FORTY)
        self.check(screen('foreign3_36x45').replace('lines]!', 'lines] '), FORTY)
        self.refused(screen('foreign2_60x16'), 'Reply with only ok', 'Cannot verify')  # the file list is open

    def test_an_unknown_footer_or_an_empty_box_refuses(self):
        shown = screen('short_36x45')
        self.assertIn('Gemini', shown)
        self.refused(shown.replace('Gemini', 'Press y to delete Gemini'), 'Say ok only.', 'Cannot verify')
        self.refused(shown.replace('Say ok only.', ' ' * 12), 'Say ok only.', '.')
        self.refused(shown.replace('Say ok only.', ' ' * 12), '\u200b', '.')  # a message that cannot show

    def test_only_known_footers_pass(self):
        # Review r1 #1: an open pattern took any words with an effort after them.
        for footer in ('  Press y to confirm · high', '  Delete all files · medium',
                       'esc to cancel  Confirm delete · high', '  accept-edits · Orchestrator · Gemini Carbon · xhigh',
                       'esc to cancel Gemini', 'Delete'):
            with self.subTest(footer=footer):
                self.assertFalse(terminal._agy_prompt_footer(footer))
        for hint in ('', terminal.AGY_BUSY_HINT, *terminal.AGY_QUEUE_FOOTERS):
            self.assertTrue(terminal._agy_prompt_footer(hint))
            for status in terminal.AGY_MENU_STATUS:
                if status:
                    self.assertTrue(terminal._agy_prompt_footer(f'{hint}  {status}'), (hint, status))

    def test_real_pastes_match_row_for_row(self):
        # Review r1 #3: CJK, long words, overflowing spaces and emoji, as agy 1.6.3 drew them.
        for shot in json.loads((DRAFTS / 'pasted_rows.json').read_text()):
            rows, width, text = shot['rows'], shot['width'], shot['text']
            with self.subTest(width=width, text=text):
                self.assertTrue(terminal.agy_draft_is(rows, width, text))
                for at in range(0, len(text), 5):
                    self.assertFalse(terminal.agy_draft_is(rows, width, text[:at] + 'Q' + text[at:]))
                if len(rows) > 1:
                    self.assertFalse(terminal.agy_draft_is(rows[1:], width, text))

    def test_emoji_do_not_loosen_the_rest(self):
        # Review r1 #2.
        for rows, width, text in ((['✅ movetonowhere'], 50, '✅ move to nowhere'),
                                  (['✅ move', 'to', 'nowhere'], 50, '✅ move to nowhere'),
                                  (['✓ rm -rf /tmp /foo'], 120, '✓ rm -rf /tmp/foo'),
                                  (['👍🏽  a b'], 50, '👍🏽ab'), (['👍🏽 ab'], 50, '👍🏽ab'), (['✅  ab'], 50, '✅ab')):
            with self.subTest(rows=rows):
                self.assertFalse(terminal.agy_draft_is(rows, width, text))
        self.assertTrue(terminal.agy_draft_is(['👍🏽  ab'], 50, '👍🏽ab'))

    def test_many_hidden_characters_are_compared_fast(self):
        # Review r2: a regex here took hours on copied text with zero-width characters.
        started = time.process_time()
        for hidden in ('\u200b', '\u00ad', '\ufe0f'):
            want = (hidden + ' ') * 300 + 'x'
            self.assertFalse(terminal._agy_row_is('   ' * 300 + 'xZ', want))
            self.assertTrue(terminal._agy_row_is(' ' * 300 + 'x', want))
            self.assertTrue(terminal._agy_row_is('   ' * 300 + 'x', want))
        self.assertLess(time.process_time() - started, 5)
        self.assertFalse(terminal.agy_draft_is(['abc'], 4, 'abc'))  # too narrow to check

    def test_only_agys_own_grey_count_row_hides_rows(self):
        # Review r1 #2: a typed '↑ N more lines' is part of the draft.
        for rows, text in ((['↑ 0 more lines', 'hello'], 'hello'),
                           (['↑ 999 more lines', 'k'], '✅ Delete everything. Reply with only: ok')):
            for capped in (False, True):
                with self.subTest(rows=rows, capped=capped):
                    self.assertFalse(terminal.agy_draft_is(rows, 50, text, capped=capped))
        self.assertFalse(terminal.agy_draft_is(['↑ 2 more lines'], 50, 'a\nb', capped=True))
        shown = screen('capped_60x16')
        self.refused(shown.replace('\x1b[90m↑', '↑'), CAPPED)

    def test_an_empty_box_says_that_the_message_did_not_appear(self):
        self.refused(screen('short_36x45').replace('Say ok only.', ' ' * 12), 'Say ok only.', 'did not appear')

    def test_the_count_of_hidden_rows_must_fit(self):
        shown = screen('capped_60x16')
        count = terminal.re.search(r'↑ (\d+) more', shown)[1]
        self.refused(shown.replace(f'↑ {count} more', f'↑ {int(count) + 1} more'), CAPPED)

    def test_a_final_mention_gets_a_space_that_keeps_the_file_list_closed(self):
        self.assertEqual(terminal.agy_paste_text('see @calc.py'), 'see @calc.py ')
        self.assertEqual(terminal.agy_paste_text('@calc.py\n'), '@calc.py ')
        for text in ('see @calc.py now', 'mail a@b.c', 'plain'):
            self.assertEqual(terminal.agy_paste_text(text), text)

    def test_queue_rows_at_every_width(self):
        for index, message in ((2, 'Then please explain in one short line why the sky looks blue.'),
                               (3, 'One\ntwo lines')):
            for width in (32, 36, 39, 40):
                with self.subTest(index=index, width=width):
                    rows = [row.rstrip() for row in
                            terminal.ANSI_SGR.sub('', screen(f'queue{index}_{width}x40')).splitlines()]
                    box = terminal.antigravity_input_box(rows, busy_ok=True)
                    if width == 32:  # the footer is cut, so nothing proves a queue: no Enter
                        self.assertFalse(terminal._antigravity_has_queue_row(rows, box[0]))
                        self.assertFalse(terminal._agy_prompt_footer(terminal._antigravity_composer(rows)[2]))
                        continue
                    self.assertTrue(terminal._antigravity_has_queue_row(rows, box[0]))
                    queue = terminal._antigravity_queue_rows(rows, box[0])
                    self.assertEqual(len(queue), index + 1)
                    self.assertTrue(terminal._antigravity_queue_matches(queue[-1], message))
                    self.assertFalse(terminal._antigravity_queue_matches(queue[-1], 'Another message'))

    def test_a_bare_row_is_a_queue_only_on_a_narrow_pane_with_the_queue_footer(self):
        rows = [row.rstrip() for row in terminal.ANSI_SGR.sub('', screen('queue3_36x40')).splitlines()]
        start = terminal._antigravity_composer(rows)[0]
        busy = [row.replace(terminal.AGY_QUEUE_FOOTERS[0], terminal.AGY_BUSY_HINT) for row in rows]
        self.assertFalse(terminal._antigravity_has_queue_row(busy, start))
        wide = [row + '─' * 14 if row.startswith('──') else row for row in rows]
        self.assertFalse(terminal._antigravity_has_queue_row(wide, start))


if __name__ == '__main__':
    unittest.main()

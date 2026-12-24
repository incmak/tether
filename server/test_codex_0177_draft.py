"""Codex 0.177.3 drafts that wrap (B1358). Real captures: fixtures/codex_0.177.3_draft/.

Codex 0.177.3 wraps its textarea with the same code as 0.172.0, so Tether checks each row against codex_wrap.rows.
Enter goes only after every row matches; any other row set refuses with no key.
"""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unicodedata
import unittest
from unittest.mock import patch

from own_time import own_time

import codex_wrap
import terminal_input
from test_codex_0177_frame import EMPTY_PROMPT, FakeTmux

FIXTURES = Path(__file__).with_name('fixtures') / 'codex_0.177.3_draft'
MESSAGES = json.loads((FIXTURES / 'messages.json').read_text(encoding='utf-8'))
FRAMED = sorted(name for name in MESSAGES if not name.startswith('scrolled-'))
CODEX = {'id': '%1', 'agent': 'codex', 'agent_version': '0.177.3'}
PROMPT = '\x1b[1m\x1b[39m›\x1b[0m '


def load(name):
    return (FIXTURES / f'{name}.ansi').read_text(encoding='utf-8').rstrip('\n') + '\n'


def stripped(rows):
    return [row.rstrip(' ') for row in rows]


def width_of(name):
    return int(name.rsplit('-', 1)[1])


def frame(name):
    """The styled lines of a capture and the indexes of its two composer rules."""
    lines = load(name).split('\n')
    plain = [terminal_input.ANSI_SGR.sub('', line) for line in lines]
    top, bottom = [index for index, row in enumerate(plain) if row.startswith('─')][-2:]
    return lines, top, bottom


def with_rows(name, rows):
    """The capture with the rows between its rules replaced by these draft rows, drawn as Codex draws them."""
    lines, top, bottom = frame(name)
    drawn = [(PROMPT if index == 0 else '  ') + row for index, row in enumerate(rows)]
    return '\n'.join(lines[:top + 1] + drawn + lines[bottom:])


def empty(name):
    lines, top, bottom = frame(name)
    return '\n'.join(lines[:top + 1] + [EMPTY_PROMPT] + lines[bottom:])


class Pane(FakeTmux):
    """Shows `typed` after the paste and the empty composer again after Enter."""

    def __call__(self, command, **kwargs):
        if command[1] == 'send-keys' and command[-1] == 'Enter':
            self.typed = None
        return super().__call__(command, **kwargs)


class CodexWrappedDraftTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(terminal_input, 'verify'))
        self.enterContext(patch.object(terminal_input, 'small_pane_reason', return_value=None))
        self.enterContext(own_time(terminal_input, sleep=lambda _: None))

    def test_reads_each_real_wrapped_draft(self):
        for name in FRAMED:
            message, width = MESSAGES[name], width_of(name)
            with self.subTest(name):
                draft = terminal_input.prompt_draft(CODEX, FakeTmux(load(name), width))
                self.assertTrue(draft.complete)
                self.assertTrue(draft.exact_codex_wrap)
                self.assertEqual(draft.width, width - 3)
                self.assertGreaterEqual(len(draft), 2)
                self.assertEqual([row.rstrip() for row in draft],
                                 [row.rstrip() for row in codex_wrap.rows(message, width - 3)])
                self.assertTrue(terminal_input._pending_draft(draft, message))

    def test_reads_a_real_scrolled_draft_as_its_tail(self):
        # 923 characters in a 22-row pane: Codex shows the end of the draft and a dim "↑" in the last column.
        message = MESSAGES['scrolled-60']
        draft = terminal_input.prompt_draft(CODEX, FakeTmux(load('scrolled-60'), 60))
        self.assertTrue(draft.scrolled)
        self.assertFalse(draft.complete)
        # The tail is checked with the wrap model, not the older row-by-row match (Codex review r1 #3).
        self.assertTrue(draft.exact_codex_wrap)
        self.assertEqual([row.rstrip() for row in draft],
                         [row.rstrip() for row in codex_wrap.rows(message, 57)[-len(draft):]])
        self.assertTrue(terminal_input._long_draft('codex', draft, message))
        # A tail of another message does not pass.
        self.assertFalse(terminal_input._long_draft('codex', draft, message.replace('else.', 'else!')))

    def test_reads_a_scrolled_draft_that_hides_one_row(self):
        # B1426: the paragraphs need 25 rows and Codex shows 24. The minimum row count (24) does not prove the overflow;
        # the exact rows do.
        name = 'scrolled-paragraphs-120'
        message = MESSAGES[name]
        draft = terminal_input.prompt_draft(CODEX, FakeTmux(load(name), 120))
        self.assertTrue(draft.scrolled)
        self.assertEqual((len(codex_wrap.rows(message, 117)), len(draft)), (25, 24))
        self.assertTrue(terminal_input._long_draft('codex', draft, message))
        visible = '\n'.join(message.split('\n')[1:])
        for case, other in {
            'changed end': message.replace('End of the long', 'End of a long'),
            'missing paragraph break': message.replace('\n\nEnd', '\nEnd'),
            'no hidden row': 'this line.\n' + visible,
        }.items():
            with self.subTest(case):
                self.assertFalse(terminal_input._long_draft('codex', draft, other))

    def test_submit_refuses_a_changed_scrolled_paragraph(self):
        name = 'scrolled-paragraphs-120'
        run = Pane(empty(name), 120, load(name).replace('Third paragraph asks', 'Third paragraph begs', 1))
        with self.assertRaises(terminal_input.DraftUnverified):
            terminal_input.submit(CODEX, MESSAGES[name], run)
        self.assertNotIn('Enter', run.keys)

    def test_submit_presses_enter_on_each_real_wrapped_draft(self):
        for name in FRAMED:
            run = Pane(empty(name), width_of(name), load(name))
            with self.subTest(name):
                terminal_input.submit(CODEX, MESSAGES[name], run)
                self.assertTrue(run.pasted)
                self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_submit_refuses_every_row_set_that_is_not_the_wrap(self):
        for name in ('canary-approve-yes-120', 'canary-queue-60', 'three-rows-60', 'long-word-120', 'path-60'):
            message, width = MESSAGES[name], width_of(name)
            rows = codex_wrap.rows(message, width - 3)
            head, moved = rows[0].rstrip().rsplit(' ', 1)
            changed = 'Z' if rows[1][-2] != 'Z' else 'Y'
            # An ambient pet reserves columns at the right of the textarea: the nearest narrower wrap that
            # draws other rows. A narrower wrap that draws the same rows is the same screen.
            narrower = (codex_wrap.rows(message, width - 3 - cut) for cut in range(1, 12))
            cases = {
                # The last word of row 1 moved down to row 2.
                'wrong wrap point': [head + ' ', moved + ' ' + rows[1], *rows[2:]],
                'changed character on row 2': [rows[0], rows[1][:-2] + changed + rows[1][-1], *rows[2:]],
                'missing last row': rows[:-1],
                'narrower textarea': next(narrow for narrow in narrower if stripped(narrow) != stripped(rows)),
            }
            for case, typed in cases.items():
                run = Pane(empty(name), width, with_rows(name, typed))
                with self.subTest(name, case=case):
                    with self.assertRaises(terminal_input.DraftUnverified):
                        terminal_input.submit(CODEX, message, run)
                    self.assertNotIn('Enter', run.keys)
            # The drawn rows of the wrap itself pass: each case above fails only for its change.
            run = Pane(empty(name), width, with_rows(name, rows))
            with self.subTest(name, case='the wrap'):
                terminal_input.submit(CODEX, message, run)
                self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_submit_confirms_a_real_scrolled_draft_in_the_transcript(self):
        # Mak, 2026-12-04: a paste taller than the composer goes through after a verified empty box and a tail that
        # matches. Only a new transcript record of the exact message confirms it; without one, delivery is uncertain.
        seed = (Path(__file__).with_name('tests') / 'fixtures' / 'started-codex.jsonl').read_text(encoding='utf-8')
        record = json.loads(seed.splitlines()[-1])
        clock = [1000.0]
        self.enterContext(own_time(terminal_input, monotonic=lambda: clock[0],
                                   sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)))
        cases = [(name, receipt) for name in ('scrolled-60', 'scrolled-paragraphs-120')
                 for receipt in ('matches', 'differs', 'missing')]
        for name, receipt in cases:
            message = MESSAGES[name]
            folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
            transcript = folder / 'rollout.jsonl'
            transcript.write_text(seed, encoding='utf-8')
            entry = dict(CODEX, transcript=str(transcript))

            class Sent(Pane):
                def __call__(self, command, **kwargs):
                    if command[1] == 'send-keys' and command[-1] == 'Enter' and receipt != 'missing':
                        text = message if receipt == 'matches' else message + ' extra'
                        stamp = datetime.fromtimestamp(time.time() + .01, timezone.utc).isoformat()
                        payload = dict(record['payload'], content=[{'type': 'input_text', 'text': text}])
                        with transcript.open('a', encoding='utf-8') as stream:
                            stream.write(json.dumps(dict(record, timestamp=stamp, payload=payload)) + '\n')
                    return super().__call__(command, **kwargs)

            run = Sent(empty(name), width_of(name), load(name))
            with self.subTest(name, receipt=receipt):
                if receipt == 'matches':
                    terminal_input.submit(entry, message, run)
                else:
                    with self.assertRaises(terminal_input.DeliveryUncertain):
                        terminal_input.submit(entry, message, run)
                self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_submit_refuses_a_scrolled_tail_that_starts_at_another_wrap_point(self):
        # The row above the first visible row ended one word later: the visible rows are not the wrap of this message.
        screen = load('scrolled-60').replace('padding so that the message wraps in the composer. This  \x1b[2m↑',
                                             'so that the message wraps in the composer. This' + ' ' * 10 + '\x1b[2m↑')
        run = Pane(empty('scrolled-60'), 60, screen)
        with self.assertRaises(terminal_input.DraftUnverified):
            terminal_input.submit(CODEX, MESSAGES['scrolled-60'], run)
        self.assertNotIn('Enter', run.keys)

    def test_unchecked_version_still_refuses_a_wrapped_draft(self):
        # A Codex version whose wrap code nobody checked has no wrap model (B1181): it refuses with no Enter.
        name = 'canary-approve-yes-120'
        run = Pane(empty(name), 120, load(name))
        with self.assertRaises(terminal_input.DraftUnverified):
            terminal_input.submit(dict(CODEX, agent_version='0.177.4'), MESSAGES[name], run)
        self.assertNotIn('Enter', run.keys)


STRIPPED = [chr(code) for code in range(0x110000) if unicodedata.category(chr(code)) == 'Cc' and chr(code) not in '\n\t']


class ControlCharacterTest(unittest.TestCase):
    """Codex review r1 #1. Codex removes every control character but newline and tab from a paste (sanitize_user_text in
    0.170.0, 0.172.0 and 0.177.3), and the wrap model draws none, so the rows cannot show that one is gone."""

    def setUp(self):
        self.enterContext(patch.object(terminal_input, 'verify'))
        self.enterContext(patch.object(terminal_input, 'small_pane_reason', return_value=None))
        self.enterContext(own_time(terminal_input, sleep=lambda _: None))

    def test_refuses_each_character_codex_strips_before_any_tmux_call(self):
        self.assertEqual(len(STRIPPED), 63)  # C0 but newline and tab, DEL, and C1 (U+0080 to U+009F)
        base = MESSAGES['canary-approve-yes-120']
        shapes = {'wrapped': lambda char: base[:60] + char + base[60:], 'one row': lambda char: 'Reply OK' + char,
                  'placeholder': lambda char: 'a' * 1001 + char}
        for version in sorted(terminal_input.CODEX_EXACT_WRAP_VERSIONS) + ['0.177.4']:
            for char in STRIPPED:
                for shape, message in shapes.items():
                    calls = []
                    with self.subTest(version=version, char=f'U+{ord(char):04X}', shape=shape):
                        with self.assertRaisesRegex(RuntimeError, 'control characters'):
                            terminal_input.submit(dict(CODEX, agent_version=version), message(char),
                                                  lambda command, **kwargs: calls.append(command))
                        self.assertEqual(calls, [])  # no load-buffer, no paste, no key

    def test_sends_a_wrapped_draft_with_characters_codex_keeps(self):
        # A ZWJ emoji, a combining accent and a tab are not control characters: Codex keeps them, and so does Tether.
        name = 'three-rows-120'
        for extra in ('👩‍💻', 'café', 'a\tb'):
            message = MESSAGES[name].replace('OK.', f'OK {extra}.', 1)
            run = Pane(empty(name), 120, with_rows(name, codex_wrap.rows(message, 117)))
            with self.subTest(extra=extra):
                terminal_input.submit(CODEX, message, run)
                self.assertEqual(run.keys.count('Enter'), 1, run.keys)


class Watched(Pane):
    """Also answers the typing check: the pane view's key stamp and the attached tmux clients."""

    def __init__(self, *args, clients='', stamp='', failing=()):
        super().__init__(*args)
        self.clients, self.stamp, self.failing = clients, stamp, failing

    def __call__(self, command, **kwargs):
        if command[1] in ('show-options', 'list-clients'):
            if command[1] in self.failing:
                raise subprocess.CalledProcessError(1, command, '', 'no server')
            return subprocess.CompletedProcess(command, 0, self.stamp if command[1] == 'show-options' else self.clients, '')
        return super().__call__(command, **kwargs)


class TypedDuringSendTest(unittest.TestCase):
    """Codex review r1 #2. A newline typed where the wrap falls, or a tab typed for a space, draws the same rows, so the
    screen cannot prove the draft. Enter also needs proof that nobody typed in the pane while Tether pasted."""

    NOW = 5000.5  # the send starts in second 5000

    def setUp(self):
        self.enterContext(patch.object(terminal_input, 'verify'))
        self.enterContext(patch.object(terminal_input, 'small_pane_reason', return_value=None))
        self.enterContext(own_time(terminal_input, sleep=lambda _: None, time=lambda: self.NOW))

    def send(self, name, **watch):
        run = Watched(empty(name), width_of(name), load(name), **watch)
        terminal_input.submit(CODEX, MESSAGES[name], run)
        return run

    def refuse(self, name, **watch):
        run = Watched(empty(name), width_of(name), load(name), **watch)
        with self.assertRaises(terminal_input.DraftUnverified) as raised:
            terminal_input.submit(CODEX, MESSAGES[name], run)
        self.assertNotIn('Enter', run.keys)
        return str(raised.exception)

    def test_a_key_from_a_terminal_on_this_window_refuses_enter(self):
        for name in FRAMED:
            with self.subTest(name):
                # client_activity is whole seconds: a key in the second the send started counts.
                for activity in (5000, 5001):
                    self.assertIn('typed in this terminal', self.refuse(name, clients=f'{activity}\t0\t1\n'))
        # The newline-at-the-wrap screen of the review is the wrap itself: only the typing check can refuse it.
        self.refuse('two-rows-120', clients='4990\t0\t\n5000\t0\t1\n')

    def test_a_key_from_the_pane_view_refuses_enter(self):
        for stamp in ('5000.0', '5000.9', '5003.25'):
            with self.subTest(stamp=stamp):
                self.assertIn('typed in this terminal', self.refuse('canary-queue-60', stamp=stamp + '\n'))

    def test_a_scrolled_draft_also_needs_no_typing(self):
        self.refuse('scrolled-60', clients='5000\t0\t1\n')

    def test_an_unreadable_answer_refuses_enter(self):
        for watch in ({'failing': ('show-options',)}, {'failing': ('list-clients',)}, {'stamp': 'soon\n'},
                      {'clients': 'x\t0\t1\n'}, {'clients': '5000\t0\n'}, {'clients': '4990\t0\t1\n\n'}):
            with self.subTest(**{key: str(value) for key, value in watch.items()}):
                self.assertIn('could not verify the full draft', self.refuse('canary-queue-60', **watch))

    def test_older_keys_other_windows_and_the_view_itself_still_send(self):
        quiet = {
            'no clients': {},
            'key before the send': {'clients': '4999\t0\t1\n', 'stamp': '4999.99\n'},
            'key on another window': {'clients': '5000\t0\t\n'},
            # A control client (the pane view) types with send-keys, which its stamp covers, not its activity.
            'control client': {'clients': '5000\t1\t1\n'},
        }
        for case, watch in quiet.items():
            with self.subTest(case):
                run = self.send('canary-queue-60', **watch)
                self.assertEqual(run.keys.count('Enter'), 1, run.keys)


if __name__ == '__main__':
    unittest.main()

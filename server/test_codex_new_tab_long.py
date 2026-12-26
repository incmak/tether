"""B1676: Codex shows a paste over 1,000 characters as a label, so only the transcript can confirm it. A new tab has no
transcript before its first message. The send finds it by the pane's own word, never by a guess."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from own_time import own_time

import terminal_input
from test_codex_0177_draft import CODEX
from test_codex_startup import CASES, MESSAGE as SHORT, Starting, load

MESSAGE = 'word ' * 239 + 'done.'
LABEL = f'[Pasted Content {len(MESSAGE)} chars]'
SENT, BEFORE = '2099-01-01T12:00:00.000Z', '2001-01-01T12:00:00.000Z'


def prompt(text, stamp=SENT):
    return json.dumps({'type': 'response_item', 'timestamp': stamp, 'payload': {
        'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': text}]}}) + '\n'


RULES = prompt('# AGENTS.md instructions for /srv/work\n\nBe short.')


class CodexNewTabLongTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.rollout = Path(folder.name, 'rollout-new.jsonl')
        self.enterContext(patch.object(terminal_input, 'verify'))
        self.enterContext(patch.object(terminal_input, 'small_pane_reason', return_value=None))
        self.now = 1000.0
        self.enterContext(own_time(terminal_input, monotonic=lambda: self.now, sleep=self.sleep))

    def sleep(self, seconds):
        self.now += max(seconds, .01)

    def send(self, case, found, *, ends=.2, hold=None):
        """found(seconds since the first look): what discovery says of the pane then."""
        version, _, width = case
        run = Starting(load(*case), width, lambda: self.now, ends=self.now + ends)
        run.waiting, run.typed = (text.replace(SHORT, LABEL) for text in (run.waiting, run.typed))
        entry = dict(CODEX, agent_version=version, thread='pending-1-2', transcript='/nonexistent/pending-1-2.jsonl',
                     pending_conversation=True)
        looks = []

        def recheck(asked, _):
            self.assertEqual(asked['id'], entry['id'])
            looks.append(self.now)
            answer = found(self.now - looks[0])
            if isinstance(answer, Exception):
                raise answer
            return answer

        self.proof, self.began = {}, self.now
        try:
            with patch('agents.codex_recheck', recheck):
                terminal_input.submit(entry, MESSAGE, run, proof=self.proof, hold=hold)
        finally:
            self.assertEqual(run.keys.count('Enter'), 1, run.keys)
            self.assertLess(self.now - self.began, 10)  # The page gives a send 10 seconds.

    def bound(self, kind='open', **changes):
        return {'thread': 'new', 'transcript': str(self.rollout), 'codex_binding': kind, **changes}

    def refused(self, found, message=terminal_input.DeliveryUncertain.ENTER_MESSAGE, **options):
        with self.assertRaises(terminal_input.DeliveryUncertain) as caught:
            self.send(CASES[0], found, **options)
        self.assertEqual(str(caught.exception), message)
        self.assertEqual(self.proof, {})

    def test_the_new_conversation_confirms_the_message(self):
        self.rollout.write_text(RULES + prompt(MESSAGE))
        for case in CASES:
            for kind in ('open', 'title'):
                with self.subTest(case=case, kind=kind):
                    self.send(case, lambda _: self.bound(kind))
                    self.assertEqual(self.proof, {'delivered': True})

    def test_the_send_waits_for_the_conversation_and_its_prompt(self):
        def found(seconds):
            if seconds < 1:
                return sqlite3.OperationalError('database is locked')
            if seconds < 2:
                return {'pending_conversation': True, 'thread': 'pending-1-2', 'transcript': '/nonexistent'}
            self.rollout.write_text(RULES + (prompt(MESSAGE) if seconds > 6 else ''))
            return self.bound()

        self.send(CASES[0], found, ends=6)
        self.assertEqual(self.proof, {'delivered': True})
        self.assertGreater(self.now - self.began, 6)

    def test_only_the_panes_own_word_and_this_prompt_count(self):
        self.rollout.write_text(prompt(MESSAGE))
        for name, answer in (('guess', self.bound('guess')), ('resume', self.bound('resume')), ('gone', None),
                             ('unresolved', self.bound('title', codex_unresolved=True)),
                             ('pending', self.bound('title', pending_conversation=True))):
            with self.subTest(name):
                self.refused(lambda _: answer)
        for name, text in (('older', prompt(MESSAGE, BEFORE)), ('other', prompt(MESSAGE + ' x')),
                           ('second', prompt('Other words.') + prompt(MESSAGE)), ('none', RULES)):
            with self.subTest(name):
                self.rollout.write_text(text)
                self.refused(lambda _: self.bound())

    def test_a_long_startup_says_that_codex_holds_the_message(self):
        self.refused(lambda _: None, terminal_input.DeliveryUncertain.STARTUP_MESSAGE, ends=60)

    def test_the_wait_is_outside_the_hold(self):
        self.rollout.write_text(RULES)
        held = []

        @contextmanager
        def hold():
            began = self.now
            yield
            held.append(self.now - began)

        self.refused(lambda _: self.bound(), hold=hold)
        self.assertTrue(held)
        self.assertLess(max(held), .1)


if __name__ == '__main__':
    unittest.main()

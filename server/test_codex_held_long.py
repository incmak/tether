"""B1680: Codex can hold a message over 1,000 characters: in its startup queue, or until the next tool call. The screen
shows only its first rows. Codex's own prompt history proves the second case. Real captures: fixtures/codex_*_held_long/."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from own_time import own_time

import codex_queue
import paths
import terminal_input
from terminal_input import ANSI_SGR, DeliveryUncertain
from test_codex_0177_draft import CODEX, Pane
from test_codex_0177_frame import EMPTY_PROMPT
from test_codex_new_tab_long import LABEL, MESSAGE, RULES, prompt

CASES = [(version, width) for version in ('0.177.3', '0.180.0') for width in (120, 60)]


def load(version, name, width):
    folder = Path(__file__).with_name('fixtures') / f'codex_{version}_held_long'
    return (folder / f'{name}-{width}.ansi').read_text(encoding='utf-8')


class Holding(Pane):
    """Shows `after` once Enter is pressed, and runs `taken` at that moment."""

    def __init__(self, before, after, width, taken=lambda: None):
        super().__init__(before, width, before.replace(EMPTY_PROMPT, EMPTY_PROMPT.split('\x1b[2m')[0] + LABEL))
        assert self.typed != before
        self.after, self.taken = after, taken

    def __call__(self, command, **kwargs):
        result = super().__call__(command, **kwargs)
        if command[1] == 'send-keys' and command[-1] == 'Enter':
            self.typed = self.after
            self.taken()
        return result


class CodexHeldLongTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.history = self.home / 'history.jsonl'
        self.rollout = self.home / 'rollout.jsonl'
        self.rollout.write_text(RULES)
        self.enterContext(patch.object(paths, 'CODEX', self.home))
        self.enterContext(patch.object(terminal_input, 'verify'))
        self.enterContext(patch.object(terminal_input, 'small_pane_reason', return_value=None))
        self.now = 1000.0
        self.enterContext(own_time(terminal_input, monotonic=lambda: self.now, sleep=self.sleep))

    def sleep(self, seconds):
        self.now += max(seconds, .01)

    def record(self, text=MESSAGE, thread='busy', end='\n'):
        with self.history.open('a') as stream:
            stream.write(json.dumps({'session_id': thread, 'ts': 1, 'text': text}) + end)

    def send(self, case, name='steer', *, before=None, after=None, taken=lambda: None, new=False):
        version, width = case
        before = before or load(version, 'busy', width)
        run = Holding(before, after or load(version, name, width), width, taken)
        entry = dict(CODEX, agent_version=version, thread='busy', transcript=str(self.rollout))
        if new:
            entry.update(thread='pending-1-2', transcript='/nonexistent/pending-1-2.jsonl', pending_conversation=True)
        began = self.now
        try:
            with patch('agents.codex_recheck', return_value=None):
                return terminal_input.submit(entry, MESSAGE, run)
        finally:
            self.assertEqual(run.keys.count('Enter'), 1, run.keys)
            self.waited = self.now - began
            self.assertLess(self.waited, 10)  # The page gives a send 10 seconds.

    def refused(self, message, *args, **options):
        with self.assertRaises(DeliveryUncertain) as caught:
            self.send(*args, **options)
        self.assertEqual(str(caught.exception), message)

    def test_the_captured_queues_are_read(self):
        for version, width in CASES:
            for name, kind in (('queued', 'queued'), ('steer', 'steer')):
                with self.subTest(version=version, width=width, name=name):
                    entries = codex_queue.parse(ANSI_SGR.sub('', load(version, name, width)), width)
                    self.assertEqual([(entry['kind'], entry['partial']) for entry in entries], [(kind, True)])
                    self.assertTrue(MESSAGE.startswith(entries[0]['prefix']))

    def test_an_indented_row_right_above_the_queue_is_still_refused(self):
        rows = ANSI_SGR.sub('', load('0.180.0', 'queued', 60)).splitlines()
        header = next(index for index, row in enumerate(rows) if row.startswith('• Queued'))
        rows[header - 2] = '    unknown row'
        self.assertIsNone(codex_queue.parse('\n'.join(rows), 60))

    def test_the_prompt_history_confirms_a_message_for_a_running_turn(self):
        for before in (False, True):
            for case in CASES:
                with self.subTest(case=case, before=before):
                    self.history.unlink(missing_ok=True)
                    if before:
                        self.record('Older words.')
                    self.send(case, taken=self.record)
                    self.assertLess(self.waited, 2)

    def test_an_earlier_prompt_that_lands_first_does_not_hide_the_proof(self):
        def taken():
            self.rollout.write_text(RULES + prompt('An earlier message.'))
            self.record()

        self.send(CASES[0], taken=taken)

    def test_only_a_new_exact_record_of_this_conversation_counts(self):
        def replaced():
            other = self.home / 'other.jsonl'
            other.write_text(self.history.read_text() + json.dumps({'session_id': 'busy', 'ts': 1, 'text': MESSAGE}) + '\n')
            other.replace(self.history)

        for name, taken in (
                ('older', lambda: None), ('other text', lambda: self.record(MESSAGE + ' x')),
                ('other conversation', lambda: self.record(thread='other')),
                ('not complete', lambda: self.record(end='')),
                ('shorter', lambda: self.history.write_text('{}\n')), ('replaced', replaced),
                ('gone', self.history.unlink)):
            with self.subTest(name):
                self.history.unlink(missing_ok=True)
                self.record()
                self.refused(DeliveryUncertain.QUEUED_MESSAGE, CASES[0], taken=taken)

    def test_a_startup_queue_is_named_but_not_claimed(self):
        for case in CASES:
            for new in (True, False):
                with self.subTest(case=case, new=new):
                    self.refused(DeliveryUncertain.QUEUED_MESSAGE, case, 'queued', new=new)

    def test_a_queue_that_does_not_prove_this_message_gets_the_general_text(self):
        for version, width in CASES:
            busy, steer = (load(version, name, width) for name in ('busy', 'steer'))
            other = steer.replace('word word', 'other word', 1)
            self.assertNotEqual(other, steer)
            typed = steer.replace(EMPTY_PROMPT, EMPTY_PROMPT.split('\x1b[2m')[0] + 'New words')
            for name, before, after in (('same entry before', steer, steer), ('other start', busy, other),
                                        ('no queue', busy, busy), ('new draft', busy, typed)):
                with self.subTest(version=version, width=width, name=name):
                    self.refused(DeliveryUncertain.ENTER_MESSAGE, (version, width), before=before, after=after)


if __name__ == '__main__':
    unittest.main()

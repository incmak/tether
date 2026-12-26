"""B1364: Codex takes Enter while it starts, holds the message in the box and sends it once when startup ends. A send
waits for that with no second Enter. Real captures: fixtures/codex_*_startup/."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from contextlib import contextmanager
from pathlib import Path
import unittest
from unittest.mock import patch

from own_time import own_time

import terminal_input
from test_codex_0177_draft import CODEX, Pane
from test_codex_0177_frame import EMPTY_PROMPT

MESSAGE = 'Reply with the single word OK.'
HINT = '\x1b[1mWaiting for startup\x1b[0m  · \x1b[1mesc\x1b[0m cancel'
READY = '\x1b[1m?\x1b[0m for shortcuts'
CASES = [(version, name, width) for version in ('0.177.3', '0.180.0') for name in ('starting', 'status-row')
         for width in (120, 60)]


def load(version, name, width):
    folder = Path(__file__).with_name('fixtures') / f'codex_{version}_startup'
    return (folder / f'{name}-{width}.ansi').read_text(encoding='utf-8')


def draft(waiting):
    return waiting.replace(HINT, READY)


def empty(waiting):
    rows = draft(waiting).split('\n')
    index = next(index for index, row in enumerate(rows) if MESSAGE in row)
    rows[index] = EMPTY_PROMPT
    return '\n'.join(rows)


class Starting(Pane):
    """After the first Enter Codex holds the message until `ends`; `then` is what the box shows from there."""

    def __init__(self, waiting, width, clock, *, ends, then=None):
        super().__init__(empty(waiting), width, draft(waiting))
        self.waiting, self.clock, self.ends, self.then = waiting, clock, ends, then
        self.held = False

    def __call__(self, command, **kwargs):
        if self.held and self.clock() >= self.ends:
            self.held, self.typed = False, self.then
        enter = command[1] == 'send-keys' and command[-1] == 'Enter'
        first = enter and 'Enter' not in self.keys
        result = super().__call__(command, **kwargs)
        if first:
            self.held, self.typed = True, self.waiting
        return result


class CodexStartupTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(terminal_input, 'verify'))
        self.enterContext(patch.object(terminal_input, 'small_pane_reason', return_value=None))
        self.now = 1000.0
        self.enterContext(own_time(terminal_input, monotonic=lambda: self.now, sleep=self.sleep))

    def sleep(self, seconds):
        self.now += max(seconds, .01)

    def pane(self, case, **options):
        version, _, width = case
        return dict(CODEX, agent_version=version), Starting(load(*case), width, lambda: self.now, **options)

    def test_a_held_message_is_confirmed_once_with_one_enter(self):
        for case in CASES:
            for seconds in (.2, 5):
                with self.subTest(case=case, seconds=seconds):
                    entry, run = self.pane(case, ends=self.now + seconds)
                    terminal_input.submit(entry, MESSAGE, run)
                    self.assertEqual(run.keys.count('Enter'), 1, run.keys)
                    self.assertFalse(run.held)

    def test_a_held_message_that_ends_in_a_file_name_is_confirmed_once(self):
        # Tether pastes a space after "@file" (B1672), and the held draft shows that text.
        message = MESSAGE.replace(' OK.', ' @a.')
        for case in CASES:
            with self.subTest(case=case):
                entry, run = self.pane(case, ends=self.now + 2)
                run.waiting, run.typed = (text.replace(MESSAGE, message) for text in (run.waiting, run.typed))
                terminal_input.submit(entry, message, run)
                self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_a_long_startup_says_that_codex_holds_the_message(self):
        for case in CASES:
            with self.subTest(case=case):
                began = self.now
                entry, run = self.pane(case, ends=self.now + 60)
                with self.assertRaises(terminal_input.DeliveryUncertain) as caught:
                    terminal_input.submit(entry, MESSAGE, run)
                self.assertEqual(str(caught.exception), terminal_input.DeliveryUncertain.STARTUP_MESSAGE)
                self.assertEqual(run.keys.count('Enter'), 1, run.keys)
                self.assertLess(self.now - began, 10)  # The page gives a send 10 seconds.

    def test_a_cancelled_hold_gets_enter_again(self):
        # Esc in the terminal leaves the draft in the box with the usual hint.
        for case in CASES:
            with self.subTest(case=case):
                entry, run = self.pane(case, ends=self.now + 2, then=draft(load(*case)))
                terminal_input.submit(entry, MESSAGE, run)
                self.assertEqual(run.keys.count('Enter'), 2, run.keys)

    def test_a_held_message_that_changed_gets_no_second_enter(self):
        for case in CASES:
            with self.subTest(case=case):
                began = self.now
                entry, run = self.pane(case, ends=self.now + 1,
                                       then=load(*case).replace(MESSAGE, 'Reply with other words.'))
                with self.assertRaises(terminal_input.DeliveryUncertain) as caught:
                    terminal_input.submit(entry, MESSAGE, run)
                self.assertIsInstance(caught.exception.__cause__, terminal_input.DraftUnverified)
                self.assertGreaterEqual(self.now - began, 1)
                self.assertEqual(run.keys.count('Enter'), 1, run.keys)

    def test_a_hint_first_seen_under_the_hold_is_waited_out_after_it(self):
        # The hold stops other writers, so the wait must not happen inside it. One frame has no box at the handoff.
        for case in CASES:
            with self.subTest(case=case):
                entry, run = self.pane(case, ends=self.now + 60)
                run.waiting = draft(load(*case))  # The first Enter shows nothing yet.
                held = []

                @contextmanager
                def hold():
                    began = self.now
                    if run.keys.count('Enter') == 1 and not hasattr(run, 'handoff'):
                        run.typed, run.handoff = load(*case), self.now + 1
                    yield
                    held.append(self.now - began)

                def sleep(seconds):
                    self.sleep(seconds)
                    if (at := getattr(run, 'handoff', None)) and self.now >= at:
                        run.typed = '\n' * 39 if self.now < at + .1 else None

                with patch.object(terminal_input.time, 'sleep', sleep):
                    terminal_input.submit(entry, MESSAGE, run, hold=hold)
                self.assertEqual(run.keys.count('Enter'), 1, run.keys)
                self.assertGreaterEqual(self.now, run.handoff)
                self.assertLess(max(held), .1)

    def test_a_startup_read_without_a_box_does_not_resize_the_pane(self):
        for case in CASES:
            version, _, width = case
            screen = '\n'.join('' if MESSAGE in row else row for row in load(*case).split('\n'))
            with self.subTest(case=case), patch.object(terminal_input, 'small_pane_reason', return_value='small'), \
                    patch.object(terminal_input.window_size, 'apply') as resize:
                with self.assertRaisesRegex(RuntimeError, 'while Codex starts') as caught:
                    terminal_input.prompt_draft(dict(CODEX, agent_version=version), Pane(screen, width), _startup=True)
                self.assertNotIsInstance(caught.exception, terminal_input.PaneTooSmall)
                resize.assert_not_called()

    def test_a_send_behind_a_held_message_pastes_nothing(self):
        for case in CASES:
            version, _, width = case
            with self.subTest(case=case):
                run = Pane(load(*case), width)
                with self.assertRaisesRegex(RuntimeError, 'Codex is still starting') as caught:
                    terminal_input.submit(dict(CODEX, agent_version=version), 'A second message.', run)
                self.assertNotIsInstance(caught.exception, terminal_input.UnconfirmedDelivery)
                self.assertFalse(run.pasted)
                self.assertNotIn('Enter', run.keys)

    def test_only_the_exact_styled_hint_in_the_last_row_counts(self):
        for case in CASES:
            screen = load(*case)
            with self.subTest(case=case):
                self.assertIsNotNone(terminal_input._codex_startup_screen(screen))
                for other in (screen.replace(HINT, 'Waiting for startup  · esc cancel'),
                              screen.replace(HINT, HINT.replace('startup', 'cloud')),
                              screen.replace(HINT, HINT + ' it'), screen.replace('  ' + HINT, HINT),
                              screen.rstrip('\n') + '\n  another row\n'):
                    self.assertNotEqual(other, screen)
                    self.assertIsNone(terminal_input._codex_startup_screen(other))


if __name__ == '__main__':
    unittest.main()

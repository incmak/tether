"""Permissions attention and guarded retry keys use saved screens and mocked writes."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import io
import json
from pathlib import Path
import unittest
from unittest.mock import ANY, Mock, call, patch

import antigravity
from own_time import own_time
import paths
import server
import terminal_input as terminal


FIXTURES = Path(__file__).parent / 'fixtures'


def frame(name, suffix='txt'):
    return (FIXTURES / f'claude_permissions_{name}.{suffix}').read_text()


class AntigravityStopTests(unittest.TestCase):
    # The same shape as a live Antigravity entry: no agent_version field (B911 review 1).
    ENTRY = {'id': '%45', 'agent': 'antigravity', 'thread': 'agy-thread', 'owner_pid': 4242, 'writable': True}
    BUSY = FIXTURES / 'antigravity_1.5.25_busy'
    WORKING = FIXTURES / 'antigravity_1.5.22_working'
    STOP = FIXTURES / 'antigravity_1.5.25_stop'
    IDLE = 'Antigravity already finished this turn, so Tether did not send Escape.'
    UNKNOWN = ('Tether cannot verify that Antigravity is working, so it did not send Escape. Open the tab to check. '
               'An Antigravity update may have changed the screen. Tether recognizes Antigravity CLI 1.5.25.')

    def setUp(self):
        self.tmux = Mock()
        self.enterContext(patch.object(terminal, 'verify', self.tmux.verify))
        self.enterContext(patch.object(terminal, 'capture', self.tmux.capture))

    def screen(self, path):
        self.tmux.reset_mock()
        self.tmux.capture.return_value = terminal.ANSI_SGR.sub('', path.read_text())

    def reads(self, entry):
        return [call.verify(entry, self.tmux.run), call.capture(entry, self.tmux.run, join_wrapped=True)]

    def refuses(self, entry, message):
        with self.assertRaises(terminal.ScreenPromptChanged) as caught:
            terminal.stop_antigravity(entry, self.tmux.run)
        self.assertEqual(str(caught.exception), message)
        self.assertEqual(self.tmux.mock_calls, self.reads(entry))

    def test_stop_sends_escape_only_after_reading_working_screen(self):
        working = [self.BUSY / name for name in ('busy_before_send.ansi', 'busy_narrow50.ansi', 'queued.ansi')]
        working += [self.WORKING / 'working_tool.ansi', *sorted(self.STOP.glob('working_*.ansi'))]
        for path in working:
            with self.subTest(fixture=path.name):
                self.screen(path)
                self.assertEqual(terminal.stop_antigravity(self.ENTRY, self.tmux.run), {})
                self.assertEqual(self.tmux.mock_calls, self.reads(self.ENTRY) + [
                    call.run([paths.TMUX, 'send-keys', '-t', '%45', 'Escape'],
                             check=True, capture_output=True, timeout=5)])

    def test_stop_refuses_idle_screens(self):
        idle = [self.WORKING / name for name in ('idle_after_escape.ansi', 'idle_narrow50.ansi',
                                                'idle_reply_quotes_status.ansi', 'idle_after_escape_draft.ansi')]
        idle += sorted(self.STOP.glob('idle_*.ansi'))
        for path in idle:
            with self.subTest(fixture=path.name):
                self.screen(path)
                self.refuses(self.ENTRY, self.IDLE)

    def test_stop_refuses_hidden_composer_with_version_hint(self):
        for name in ('approval_command.ansi', 'overlay_tasks.ansi'):
            with self.subTest(fixture=name):
                self.screen(self.WORKING / name)
                self.refuses(self.ENTRY, self.UNKNOWN)

    def test_stop_refuses_when_spinner_and_footer_disagree(self):
        # Review 1: one signal alone must not send Escape, and must not claim the turn finished either.
        for path in sorted(self.STOP.glob('working_*.ansi')):
            text = terminal.ANSI_SGR.sub('', path.read_text())
            rows = text.splitlines()
            footer = next(i for i in reversed(range(len(rows))) if rows[i].startswith('esc to cancel'))
            idle_footer = rows[:footer] + ['? for shortcuts' + rows[footer][len('esc to cancel'):]] + rows[footer + 1:]
            spinner = next(i for i, row in enumerate(rows) if terminal.AGY_STATUS_ROW.match(row.rstrip()))
            no_spinner = rows[:spinner] + rows[spinner + 1:]
            for label, changed in (('idle footer', idle_footer), ('no spinner', no_spinner)):
                with self.subTest(fixture=path.name, change=label):
                    self.assertIs(terminal.antigravity_screen_working('\n'.join(changed)), label == 'idle footer')
                    self.tmux.reset_mock()
                    self.tmux.capture.return_value = '\n'.join(changed)
                    self.refuses(self.ENTRY, self.UNKNOWN)

    def test_stop_refuses_unverified_queue_footer(self):
        # Review 2: the queue hint counts only whole, and only above a queue row. AGY_FOOTER alone reads a changed hint
        # as right-column text.
        hint = '  Press up to edit queued messages'
        for name in ('queued.ansi', 'queued_narrow50.ansi'):
            rows = terminal.ANSI_SGR.sub('', (self.BUSY / name).read_text()).splitlines()
            footer = next(i for i in reversed(range(len(rows))) if rows[i].startswith(hint))
            queue = next(i for i, row in enumerate(rows) if terminal.AGY_QUEUED_LAST.match(row.rstrip()))
            changes = {'no queue row': rows[:queue] + rows[queue + 1:],
                       'changed hint': rows[:footer] + [hint + ' disabled'] + rows[footer + 1:],
                       'busy hint over a queue row': rows[:footer] + ['esc to cancel'] + rows[footer + 1:]}
            for label, changed in changes.items():
                with self.subTest(fixture=name, change=label):
                    self.tmux.reset_mock()
                    self.tmux.capture.return_value = '\n'.join(changed)
                    self.refuses(self.ENTRY, self.UNKNOWN)

    def test_stale_busy_hook_does_not_override_idle_screen(self):
        self.screen(self.WORKING / 'idle_after_escape_draft.ansi')
        with patch.object(antigravity, 'current_report', return_value={'agent_state': 'working'}):
            self.refuses(self.ENTRY, self.IDLE)

    def test_stop_rejects_other_agents_before_reading(self):
        with self.assertRaises(ValueError):
            terminal.stop_antigravity(dict(self.ENTRY, agent='codex'), self.tmux.run)
        self.assertEqual(self.tmux.mock_calls, [])


class Clock:
    def __init__(self):
        self.now = 0

    def sleep(self, seconds):
        self.now += seconds

    def monotonic(self):
        return self.now


class CodexImageSubmitTests(unittest.TestCase):
    root = Path('/fixture/.cache/mobile-tmux/uploads')
    images = [str(root / '8a1502c4-image.png'), str(root / '12345678-second.jpg')]
    entry = {'id': '%45', 'agent': 'codex'}

    def setUp(self):
        self.enterContext(patch('uploads.ROOT', self.root))
        self.enterContext(patch.object(terminal, 'verify'))
        self.enterContext(patch.object(terminal, 'empty_prompt'))
        self.enterContext(patch.object(terminal, 'capture', return_value=''))
        clock = Clock()
        self.enterContext(own_time(terminal, sleep=clock.sleep, monotonic=clock.monotonic))
        self.visible = ['[Image #1] What is the progress?']
        self.enterContext(patch.object(terminal, 'prompt_draft', side_effect=lambda *_: self.visible))

    def test_pastes_images_and_text_separately_before_one_enter(self):
        images = self.images
        prompt = 'What is the progress?\nTell me what is still queued.'
        events = []

        def run(command, **options):
            if command[1] == 'load-buffer':
                events.append(('load', options['input'].decode()))
            elif command[1] == 'paste-buffer':
                events.append(('paste', command[command.index('-t') + 1]))
            elif command[1] == 'send-keys':
                events.append(('key', command[-1]))
                self.visible = []

        terminal.submit(self.entry, ' '.join([*images, prompt]), run)

        self.assertEqual(events, [('load', images[0]), ('paste', '%45'),
                                  ('load', ' '), ('paste', '%45'),
                                  ('load', images[1]), ('paste', '%45'),
                                  ('load', ' ' + prompt), ('paste', '%45'), ('key', 'Enter')])

    def test_sends_second_enter_if_the_same_attachment_draft_remains(self):
        enters = []

        def run(command, **options):
            if command[1] == 'send-keys':
                enters.append(command[-1])
                if len(enters) == 2:
                    self.visible = []

        terminal.submit(self.entry, f'{self.images[0]} What is the progress?', run)
        self.assertEqual(enters, ['Enter', 'Enter'])

    def test_does_not_send_enter_again_if_the_attachment_draft_changed(self):
        enters = []

        def run(command, **options):
            if command[1] == 'send-keys':
                enters.append(command[-1])
                self.visible = ['[Image #1] Other question.']

        with self.assertRaises(terminal.DraftError):
            terminal.submit(self.entry, f'{self.images[0]} What is the progress?', run)

        self.assertEqual(enters, ['Enter'])


class AntigravitySlashSubmitTests(unittest.TestCase):
    """B878: an Antigravity slash command gets Enter only right after a read that shows this command (agy 1.5.25)."""
    entry = {'id': '%45', 'agent': 'antigravity'}
    slash = FIXTURES / 'antigravity_1.5.25_slash'
    help_draft = slash / 'help_settled_w120.ansi'
    help_panel = slash / 'help_after_enter_w120.ansi'
    partial = slash / 'partial_settled_w120.ansi'
    empty = FIXTURES / 'antigravity_1.5.25_stop' / 'idle_start_w120.ansi'
    capture = call.capture(entry, ANY, styled=True, join_wrapped=True)
    verify = call.verify(entry, ANY)
    enter = call.run([paths.TMUX, 'send-keys', '-t', '%45', 'Enter'], check=True, capture_output=True, timeout=5)
    poll = (call.sleep(.05), verify, capture)

    def setUp(self):
        self.tmux = Mock()
        self.enterContext(patch.object(terminal, 'verify', self.tmux.verify))
        self.enterContext(patch.object(terminal, 'capture', self.tmux.capture))
        self.enterContext(patch.object(terminal, 'empty_prompt'))
        self.now = 0.0

        def sleep(seconds):
            self.tmux.sleep(seconds)
            self.now += seconds

        self.enterContext(own_time(terminal, sleep=sleep, monotonic=lambda: self.now))

    def submit(self, message, *screens):
        """The capture mock serves screens in order, then keeps showing the last one."""
        self.tmux.reset_mock()
        self.now = 0.0
        snapshots = list(screens)

        def capture(entry, run, *, styled=False, join_wrapped=False):
            screen = snapshots.pop(0) if len(snapshots) > 1 else snapshots[0]
            if isinstance(screen, Path):
                screen = screen.read_text()
            return screen if styled else terminal.ANSI_SGR.sub('', screen)

        self.tmux.capture.side_effect = capture
        terminal.submit(self.entry, message, self.tmux.run)

    def after_approval_read(self):
        events = self.tmux.mock_calls
        index = events.index(call.capture(self.entry, self.tmux.run))
        self.assertNotIn(self.enter, events[:index])
        # The last pause before the deadline is the time left; round away float noise.
        return [call.sleep(round(event.args[0], 6)) if event[0] == 'sleep' else event for event in events[index + 1:]]

    def assert_delivery(self, *expected):
        self.assertEqual(self.after_approval_read(), list(expected))

    def assert_refused(self, error, message):
        """No Enter, and the refusal came from a read at the end of the budget (a late paste gets its time)."""
        self.assertIn(message, str(error.exception))
        events = self.after_approval_read()
        self.assertNotIn(self.enter, events)
        reads = round(terminal.AGY_COMMAND_BUDGET / .05) - 1  # no read starts at the deadline
        self.assertEqual(events, [call.sleep(.2), self.verify, self.capture, *self.poll * reads, call.sleep(.05)])

    def test_reads_the_command_after_the_pause_before_enter(self):
        for name, message in (
            ('help_settled_w120', '/help'), ('help_settled_w50', '/help'),
            ('args_settled_w50', '/rename b878 probe name'), ('new_settled_w120', '/new'),
            ('cs_settled_w120', '/cs'), ('exitalias_settled_w120', '/quit'),
        ):
            with self.subTest(name=name):
                self.submit(message, self.empty, self.slash / f'{name}.ansi', self.help_panel)
                self.assert_delivery(call.sleep(.2), self.verify, self.capture, self.enter,
                                     call.sleep(.3), self.capture)

    def test_refuses_a_draft_that_differs_only_in_spaces_or_line_breaks(self):
        # Review 1: the old compact compare took these as the same command.
        for message, name in (('/rename b878probename', 'args_settled_w50'),
                              ('/rename b878 probe  name', 'args_settled_w50'),
                              ('/goal first line second line', 'multi_settled_w120')):
            with self.subTest(message=message):
                expected = 'The agent input changed during delivery'
                with self.assertRaises(terminal.DraftError) as error:
                    self.submit(message, self.empty, self.slash / f'{name}.ansi')
                self.assert_refused(error, expected)

    def test_refuses_a_command_that_wraps(self):
        # Review 2: live agy 1.5.25 drew the same rows for a space and a newline at the wrap (120 columns). At 50
        # columns agy breaks the 70-letter word on a full row, where a space would look the same too.
        for name in ('goal_settled_w120', 'goal_settled_w50'):
            with self.subTest(name=name):
                with self.assertRaises(terminal.DraftError) as error:
                    self.submit('/goal ' + 'x' * 70 + ' finish the river essay with a long tail of words', self.empty, self.slash / f'{name}.ansi')
                self.assert_refused(error, 'too long for Tether to check on screen')

    def test_menu_footer_may_show_the_status_column(self):
        screen = terminal.ANSI_SGR.sub('', self.help_draft.read_text())
        for status in ('Gemini 4 Hydrogen · high', 'accept-edits · Gemini 4 Hydrogen · high',
                       'Gemini 4 Hydrogen · high · 1 task(s) · /tasks'):
            with self.subTest(status=status):
                self.submit('/help', self.empty, screen.replace('esc to cancel', f'esc to cancel{" " * 40}{status}'),
                            self.help_panel)
                self.assert_delivery(call.sleep(.2), self.verify, self.capture, self.enter,
                                     call.sleep(.3), self.capture)

    def test_refuses_a_menu_with_an_unknown_row_or_legend(self):
        # Review 1: only the exact agy 1.5.25 menu layout may get Enter.
        screen = terminal.ANSI_SGR.sub('', self.help_draft.read_text())
        legend = '  ↑/↓ Navigate · enter Select · tab Complete'
        self.assertIn(legend, screen)
        for changed in (screen.replace(legend, '  ↑/↓ Navigate · enter Select workspace'),
                        screen.replace(legend, '  Run in a new workspace?\n' + legend),
                        screen.replace(legend, legend + '\n  /model'),
                        screen.replace('esc to cancel', 'esc to cancel · enter to confirm'),
                        # Review 2: AGY_FOOTER reads this as the right-hand status column.
                        screen.replace('esc to cancel', 'esc to cancel  Press Enter to confirm'),
                        screen.replace('esc to cancel', 'esc to cancel  Gemini 4 Hydrogen · press enter'),
                        # Review 3: arbitrary text ending in an effort label, and a model agy 1.5.25 did not show.
                        screen.replace('esc to cancel', 'esc to cancel  Press Enter to confirm · high'),
                        screen.replace('esc to cancel', 'esc to cancel  Gemini 5 Hydrogen · high')):
            with self.subTest(changed=changed.splitlines()[-6:]):
                with self.assertRaises(terminal.DraftError) as error:
                    self.submit('/help', self.empty, changed)
                self.assert_refused(error, 'Tether cannot verify the Antigravity command menu')
                self.assertTrue(str(error.exception).endswith(terminal.AGY_SCREEN_CHANGED))

    def test_no_read_starts_after_the_read_budget(self):
        # Review 1: each read takes 0.04 s here; a read that would start after the deadline must not happen.
        starts = []
        original = self.tmux.capture

        def slow(entry, run, **options):
            starts.append(self.now)
            self.now += .04
            return original.side_effect(entry, run, **options)

        with patch.object(terminal, 'capture', slow):
            with self.assertRaises(terminal.DraftError):
                self.submit('/help', self.empty, self.empty)
        deadline = .04 + .2 + terminal.AGY_COMMAND_BUDGET
        self.assertNotIn(self.enter, self.tmux.mock_calls)
        self.assertLessEqual(max(starts) + .04, deadline + 1e-9)  # the last read that runs also ends in time

    def test_verify_time_counts_against_the_read_budget(self):
        # Review 2: verify takes 0.01 s and a capture 0.04 s. No capture starts after the deadline, a match there
        # gives no Enter, and the last pause is never negative.
        starts, sleeps = [], []
        original = self.tmux.capture

        def slow_capture(entry, run, **options):
            starts.append(self.now)
            self.now += .04
            return original.side_effect(entry, run, **options)

        def slow_verify(*args, **options):
            self.now += .01

        # The paste shows only on the read after the deadline would have been.
        screens = [self.empty] * 9 + [self.help_draft]
        with patch.object(terminal, 'capture', slow_capture), patch.object(terminal, 'verify', slow_verify):
            self.tmux.sleep.side_effect = sleeps.append
            with self.assertRaises(terminal.DraftError):
                self.submit('/help', *screens)
        deadline = starts[1] - .01 + terminal.AGY_COMMAND_BUDGET  # the budget starts before the first verify
        self.assertNotIn(self.enter, self.tmux.mock_calls)
        self.assertEqual(len(starts), 9)  # the approval read and 8 reads; the 9th would start after the deadline
        self.assertLessEqual(max(starts), deadline + 1e-9)
        self.assertTrue(all(seconds >= 0 for seconds in sleeps), sleeps)

    def unsent(self, message):
        """Refused before the paste: nothing reaches the pane."""
        self.tmux.reset_mock()
        with self.assertRaises(terminal.DraftError) as error:
            terminal.submit(self.entry, message, self.tmux.run)
        self.assertEqual(self.tmux.mock_calls, [])
        return str(error.exception)

    def test_refuses_wide_characters_and_line_breaks_before_the_paste(self):
        # Review 3: agy wraps by terminal columns; 18 wide characters drew the same rows with a space or a newline
        # before "finish" (live, 50 columns). Coordinator: refuse wide, ambiguous-width and newline commands.
        for message in ('/goal ' + '界' * 18 + ' finish', '/goal ' + '界' * 18 + '\nfinish',
                        '/goal first line\nsecond line', '/rename b878 ±1', '/rename ｂ878', '/rename e\u0301'):
            with self.subTest(message=message):
                self.assertIn('Tether sent nothing', self.unsent(message))

    def test_narrow_non_ascii_keeps_the_column_check(self):
        # Neighbor: a narrow accented letter (width N, unlike é which is A) is one column, so the screen check still works.
        screen = (self.slash / 'args_settled_w50.ansi').read_text().replace('probe name', 'probe ñoño')
        self.submit('/rename b878 probe ñoño', self.empty, screen, self.help_panel)
        self.assert_delivery(call.sleep(.2), self.verify, self.capture, self.enter, call.sleep(.3), self.capture)

    def timed(self, message, screens, verify_cost, capture_cost):
        """Run submit with verify and capture taking time on the fake clock. Returns the capture start times."""
        starts = []
        original = self.tmux.capture

        def capture(entry, run, **options):
            starts.append(self.now)
            self.now += capture_cost(len(starts))
            return original.side_effect(entry, run, **options)

        def verify(*args, **options):
            self.now += verify_cost(len(starts))

        with patch.object(terminal, 'capture', capture), patch.object(terminal, 'verify', verify):
            self.submit(message, *screens)
        return starts

    def test_a_read_counts_only_if_it_starts_and_ends_before_the_deadline(self):
        # Review 3: the first verify took 0.81 s; a capture started at 0.78 s and ended at 0.82 s.
        # Coordinator: such reads do not count, so Enter does not go.
        budget = terminal.AGY_COMMAND_BUDGET
        cases = (('slow first verify', lambda reads: budget + .01 if reads == 1 else 0, lambda reads: 0),
                 ('read across the deadline', lambda reads: budget - .02 if reads == 1 else 0,
                  lambda reads: .04 if reads == 2 else 0))
        for label, verify_cost, capture_cost in cases:
            with self.subTest(label):
                with self.assertRaisesRegex(terminal.DraftError, 'in time, so it did not press Enter') as error:
                    self.timed('/help', [self.empty, self.help_draft], verify_cost, capture_cost)
                self.assertNotIn(self.enter, self.tmux.mock_calls)

    def test_a_read_that_ends_before_the_deadline_counts(self):
        # Neighbor: a read from 0.70 s to 0.74 s shows the command, so Enter goes once.
        starts = self.timed('/help', [self.empty, self.help_draft, self.help_panel],
                            lambda reads: .7 if reads == 1 else 0, lambda reads: .04 if reads == 2 else 0)
        self.assertEqual([round(start, 6) for start in starts[1:2]], [round(.2 + .7, 6)])
        self.assertEqual(self.tmux.mock_calls.count(self.enter), 1)

    def test_waits_for_a_late_paste_then_presses_enter_once(self):
        # Right after the paste agy 1.5.25 can show an empty box, a hidden box, or part of the text.
        self.submit('/help', self.empty, self.empty, self.help_panel, self.partial, self.help_draft, self.help_panel)
        self.assert_delivery(call.sleep(.2), self.verify, self.capture, *self.poll * 3, self.enter,
                             call.sleep(.3), self.capture)

    def test_refuses_partial_command_when_the_menu_highlights_a_different_command(self):
        for width in (120, 50):
            with self.subTest(width=width):
                with self.assertRaises(terminal.DraftError) as error:
                    self.submit('/mo', self.empty, self.slash / f'partial_settled_w{width}.ansi')
                self.assert_refused(error, 'highlights /model, not /mo,')
                self.assertNotIn(terminal.AGY_SCREEN_CHANGED, str(error.exception))

    def test_refuses_a_changed_draft(self):
        with self.assertRaises(terminal.DraftError) as error:
            self.submit('/help', self.empty, self.partial)
        self.assert_refused(error, 'The agent input changed during delivery')

    def test_refuses_an_unverified_menu_selection_with_the_version_hint(self):
        screen = terminal.ANSI_SGR.sub('', self.help_draft.read_text())
        for selection in ('  /help', '> /', '> /help\n> /model'):
            with self.subTest(selection=selection):
                menu = screen.replace('> /help  Show', f'{selection}  Show')
                with self.assertRaises(terminal.DraftError) as error:
                    self.submit('/help', self.empty, menu)
                self.assert_refused(error, 'Check the tab before you retry.')
                self.assertTrue(str(error.exception).endswith(terminal.AGY_SCREEN_CHANGED))

    def test_refuses_a_list_of_choices_under_the_composer(self):
        # `/model gemini` and `/model ` open agy's model list; Enter would pick its highlighted model.
        for message, name in (('/model gemini', 'modelarg_settled_w120'), ('/model ', 'modelsp_settled_w120')):
            with self.subTest(name=name):
                with self.assertRaises(terminal.DraftError) as error:
                    self.submit(message, self.empty, self.slash / f'{name}.ansi')
                self.assert_refused(error, 'Antigravity shows a list of choices for /model. Enter would pick')
                self.assertNotIn(terminal.AGY_SCREEN_CHANGED, str(error.exception))

    def test_refuses_a_hidden_composer(self):
        with self.assertRaises(RuntimeError) as error:
            self.submit('/help', self.empty, self.help_panel)
        self.assertEqual(str(error.exception), terminal.AGY_UNVERIFIED_BOX)
        self.assert_refused(error, terminal.AGY_UNVERIFIED_BOX)

    def test_refuses_an_empty_composer_before_the_first_enter(self):
        with self.assertRaises(terminal.DraftError) as error:
            self.submit('/help', self.empty, self.empty)
        self.assert_refused(error, 'The command did not reach the Antigravity input box')

    def test_refuses_approval_that_appears_during_the_pause_at_once(self):
        approval = FIXTURES / 'antigravity_1.5.22_working' / 'approval_command.ansi'
        with self.assertRaisesRegex(RuntimeError, 'An approval appeared during delivery'):
            self.submit('/help', self.help_draft, approval)
        self.assert_delivery(call.sleep(.2), self.verify, self.capture)

    def test_does_not_retry_if_the_composer_hides_or_empties_during_the_retry_pause(self):
        for screen in (self.help_panel, self.empty):
            with self.subTest(screen=screen.name):
                self.submit('/help', self.empty, self.help_draft, self.help_draft, screen)
                self.assert_delivery(call.sleep(.2), self.verify, self.capture, self.enter,
                                     call.sleep(.3), self.capture, call.sleep(.2), self.verify, self.capture)

    def test_retries_if_the_fresh_read_still_shows_the_same_command(self):
        self.submit('/help', self.empty, *[self.help_draft] * 3, self.help_panel)
        self.assert_delivery(call.sleep(.2), self.verify, self.capture, self.enter,
                             call.sleep(.3), self.capture, call.sleep(.2), self.verify, self.capture, self.enter,
                             call.sleep(.3), self.capture)

    def test_a_retry_reads_once_and_refuses_a_changed_draft(self):
        with self.assertRaisesRegex(terminal.DraftError, 'The agent input changed during delivery'):
            self.submit('/help', self.empty, self.help_draft, self.help_draft, self.partial)
        self.assert_delivery(call.sleep(.2), self.verify, self.capture, self.enter,
                             call.sleep(.3), self.capture, call.sleep(.2), self.verify, self.capture)

    def test_stops_after_four_enters_if_the_command_stays_in_the_composer(self):
        with self.assertRaisesRegex(terminal.DraftError, 'was not submitted'):
            self.submit('/help', self.empty, self.help_draft)
        attempt = [call.sleep(.2), self.verify, self.capture, self.enter, call.sleep(.3), self.capture]
        self.assert_delivery(*(attempt * 4))


class SubmitTimingTests(unittest.TestCase):
    entry = {'id': '%45', 'agent': 'claude'}
    message = 'Reply OK'

    def setUp(self):
        self.clock = Clock()
        self.enterContext(own_time(terminal, sleep=self.clock.sleep, monotonic=self.clock.monotonic))
        self.verify = self.enterContext(patch.object(terminal, 'verify'))
        self.enterContext(patch.dict(terminal.ENTER_SETTLE, {'claude': 0}))  # these tests time the polls, not the pause
        self.paste_delay = self.enter_delay = 0
        self.pasted = self.clears = float('inf')
        self.swallow = 0
        self.capture_cost = 0  # seconds one capture-pane takes on the fake clock
        self.enters = []
        self.commands = []

    def run_tmux(self, command, **options):
        operation = command[1]
        self.commands.append(operation)
        output = ''
        if operation == 'paste-buffer':
            self.pasted = self.clock.now + self.paste_delay
        elif operation == 'send-keys':
            self.assertEqual(command[-1], 'Enter')
            self.enters.append(self.clock.now)
            if len(self.enters) > self.swallow:
                self.clears = self.clock.now + self.enter_delay
        elif operation == 'capture-pane':
            self.clock.sleep(self.capture_cost)
            if not self.enters:
                self.clock_at_last_capture = self.clock.now
            draft = self.message if self.pasted <= self.clock.now < self.clears else ''
            output = f'──────\n❯ {draft}\n──────\n'
        return Mock(stdout=output)

    def test_fast_paste_and_enter_finish_with_no_sleep_or_redundant_capture(self):
        terminal.submit(self.entry, self.message, self.run_tmux)
        self.assertEqual(self.enters, [0])
        self.assertEqual(self.clock.now, 0)
        self.assertEqual(self.commands, ['load-buffer', 'capture-pane', 'paste-buffer', 'capture-pane',
                                         'send-keys', 'capture-pane'])
        self.assertEqual(self.verify.call_count, 2)

    def test_claude_enter_waits_the_settle_time_after_the_checks(self):
        # The old code paused 0.2 s after its reads, not 0.2 s from the paste: reads that take time must not shorten it.
        self.capture_cost = .05
        with patch.dict(terminal.ENTER_SETTLE, clear=True), patch.dict(terminal.ENTER_SETTLE, {'codex': 0}):
            terminal.submit(self.entry, self.message, self.run_tmux)
            last_read = self.clock_at_last_capture
            self.assertAlmostEqual(self.enters[0], last_read + .2)
        self.assertEqual(terminal.ENTER_SETTLE.get('codex', .2), 0)

    def test_antigravity_slash_command_keeps_the_old_waits_and_one_read(self):
        # The capture takes time too. Keep the full pauses and one read after Enter.
        self.capture_cost = .05

        def run(command, **options):
            result = self.run_tmux(command, **options)
            if command[1] == 'capture-pane':
                screen = AntigravitySlashSubmitTests.help_panel if self.enters else AntigravitySlashSubmitTests.help_draft
                result.stdout = screen.read_text()
            return result

        with patch.object(terminal, 'empty_prompt'):
            terminal.submit({'id': '%45', 'agent': 'antigravity'}, '/help', run)
        self.assertEqual(len(self.enters), 1)
        self.assertAlmostEqual(self.enters[0], .05 + .2 + .05)
        self.assertAlmostEqual(self.clock.now, .05 + .2 + .05 + .3 + .05)
        self.assertEqual(self.commands, ['load-buffer', 'paste-buffer', 'capture-pane', 'capture-pane',
                                         'send-keys', 'capture-pane'])

    def test_polls_for_slow_paste_and_enter(self):
        self.paste_delay, self.enter_delay = .13, .18
        terminal.submit(self.entry, self.message, self.run_tmux)
        self.assertEqual(len(self.enters), 1)
        self.assertAlmostEqual(self.enters[0], .15)
        self.assertAlmostEqual(self.clock.now, .35)

    def test_paste_slower_than_the_budget_still_gets_enter(self):
        # Under load the box can redraw late. Enter queues behind the paste, so a late redraw must not refuse the send.
        self.paste_delay = .3
        terminal.submit(self.entry, self.message, self.run_tmux)
        self.assertEqual(len(self.enters), 1)
        self.assertAlmostEqual(self.enters[0], .2)
        self.assertAlmostEqual(self.clock.now, .5)  # the old read point, not an early empty box

    def test_unseen_paste_with_a_swallowed_enter_gets_a_second_enter(self):
        self.paste_delay, self.swallow = .3, 1
        terminal.submit(self.entry, self.message, self.run_tmux)
        self.assertEqual(len(self.enters), 2)
        self.assertAlmostEqual(self.enters[0], .2)

    def test_missing_input_box_before_enter_waits_then_sends(self):
        def run(command, **kwargs):
            if command[1] == 'capture-pane' and self.clock.now < .1 and self.pasted != float('inf'):
                return Mock(stdout='redrawing')
            return self.run_tmux(command, **kwargs)

        terminal.submit(self.entry, self.message, run)
        self.assertEqual(len(self.enters), 1)
        self.assertAlmostEqual(self.enters[0], .1)

    def test_delayed_enter_clears_in_the_retry_window_without_another_enter(self):
        self.enter_delay = .44
        terminal.submit(self.entry, self.message, self.run_tmux)
        self.assertEqual(self.enters, [0])
        self.assertAlmostEqual(self.clock.now, .45)

    def submit_proof(self):
        proof = {}
        terminal.submit(self.entry, self.message, self.run_tmux, proof=proof)
        return proof

    def test_proof_needs_the_paste_seen_then_cleared(self):
        # B1071: a review restart follows only this proof. An accepted send without it stays accepted.
        self.assertEqual(self.submit_proof(), {'delivered': True})
        self.enters.clear()
        self.paste_delay = self.enter_delay = .44
        self.assertEqual(self.submit_proof(), {'delivered': True})  # seen late, cleared in the retry window

    def test_paste_that_never_shows_is_accepted_without_proof(self):
        self.paste_delay = 100  # the box reads empty before and after Enter
        self.assertEqual(self.submit_proof(), {})
        self.assertEqual(len(self.enters), 1)

    def test_unseen_paste_proves_delivery_once_a_retry_clears_it(self):
        self.paste_delay, self.swallow = .3, 1
        self.assertEqual(self.submit_proof(), {'delivered': True})
        self.assertEqual(len(self.enters), 2)

    def test_swallowed_enters_keep_the_four_attempt_limit_and_budget(self):
        self.swallow = 4
        with self.assertRaisesRegex(terminal.DraftError, 'was not submitted'):
            terminal.submit(self.entry, self.message, self.run_tmux)
        self.assertEqual(self.enters, [0, .5, 1.0, 1.5])
        self.assertAlmostEqual(self.clock.now, 1.8)

    def test_identity_change_after_paste_refuses_enter(self):
        self.verify.side_effect = [None, terminal.ConversationChanged('Conversation changed.')]
        with self.assertRaises(terminal.ConversationChanged):
            terminal.submit(self.entry, self.message, self.run_tmux)
        self.assertEqual(self.commands, ['load-buffer', 'capture-pane', 'paste-buffer'])
        self.assertFalse(self.enters)

    def test_review_submit_reports_unknown_delivery_when_the_read_after_enter_fails(self):
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                self.enters.clear()
                entry = dict(self.entry, agent=agent, _review=True)
                with patch.object(terminal, 'empty_prompt'), patch.object(terminal, 'wait_for_draft',
                                  side_effect=[[self.message], terminal.PaneTooSmall('Pane too small.')]):
                    with self.assertRaises(terminal.UnconfirmedDelivery):
                        terminal.submit(entry, self.message, self.run_tmux)
                self.assertEqual(len(self.enters), 1)

    def test_approval_appearing_after_paste_refuses_enter(self):
        def run(command, **kwargs):
            if command[1] == 'capture-pane' and self.pasted != float('inf'):
                return Mock(stdout='Do you want to proceed?\n❯ 1. Yes\n  2. No')
            return self.run_tmux(command, **kwargs)

        with self.assertRaisesRegex(RuntimeError, 'pending approval'):
            terminal.submit(self.entry, self.message, run)
        self.assertFalse(self.enters)


class NumberedDraftTests(unittest.TestCase):
    entry = {'id': '%1', 'agent': 'claude'}

    def setUp(self):
        self.enterContext(patch.dict(terminal._attention_seen, clear=True))
        self.screen = (FIXTURES / 'claude_numbered_draft.txt').read_text()

    def test_numbered_draft_does_not_show_a_menu_after_delay(self):
        terminal.attention(self.entry, self.screen, False, now=0)
        found = terminal.attention(self.entry, self.screen, False, now=100)
        self.assertNotEqual((found or {}).get('reason'), 'menu')

    def test_numbered_draft_returns_both_lines(self):
        with patch.object(terminal, 'capture', return_value=self.screen):
            self.assertEqual(terminal.prompt_draft(self.entry),
                             ['1. waiiting on me inside the chat i guess', '2. yes'])

    def test_named_rule_distinguishes_a_claude_numbered_draft_from_a_menu(self):
        lines = ['───────── Name ─', '❯ 1. text', '  2. more text', '────────────────']
        self.assertTrue(terminal.claude_input_box(lines, 1))
        self.assertFalse(terminal.menu_open('claude', lines))
        lines[1] = '› 1. text'
        self.assertTrue(terminal.menu_open('codex', lines))

    def test_named_rule_rejects_a_numbered_menu_with_a_heavy_rule(self):
        lines = ['───────── Name ─', '❯ 1. a', '  2. b', '━' * 16, '─' * 16]
        self.assertFalse(terminal.claude_input_box(lines, 1))

    def test_chat_about_this_under_rule_stays_a_menu(self):
        rule = '─' * 80
        for closing in ('', rule):
            with self.subTest(closing=closing):
                terminal._attention_seen.clear()
                screen = '\n'.join([rule, 'Pick one?', '  1. Red', '  2. Blue',
                                    '  3. Type something.', rule, '❯ 4. Chat about this',
                                    closing, 'Enter to select · ↑/↓ to navigate · Esc to cancel'])
                terminal.attention(self.entry, screen, False, now=0)
                self.assertEqual(terminal.attention(self.entry, screen, False, now=100)['reason'], 'menu')


class HeadsUpAttentionTests(unittest.TestCase):
    """A ✦ Heads up card is a side agent's note. Words in it ("before you press Enter") are not a terminal prompt."""
    entry = {'id': '%1', 'agent': 'claude'}

    def setUp(self):
        self.enterContext(patch.dict(terminal._attention_seen, clear=True))
        self.screen = (FIXTURES / 'claude_2.1.325_heads_up' / 'offer_press_enter.txt').read_text()

    def attention(self, screen):
        terminal.attention(self.entry, screen, False, now=0)
        return terminal.attention(self.entry, screen, False, now=100)

    def test_card_text_does_not_open_a_panel(self):
        self.assertIsNone(self.attention(self.screen))

    def test_reply_text_above_the_input_box_does_not_open_a_panel(self):
        for words in ('press Enter', 'press any key', 'Esc to cancel', '(y/n)'):
            with self.subTest(words=words):
                terminal._attention_seen.clear()
                screen = self.screen.replace('✦ Heads up · ', 'Note · ').replace('before you press Enter', f'then {words}')
                self.assertIsNone(self.attention(screen))

    def test_press_enter_without_an_input_box_still_opens_a_panel(self):
        screen = '\n'.join(self.screen.splitlines()[:-6] + ['', '  Press Enter to continue…'])
        self.assertEqual((self.attention(screen) or {}).get('reason'), 'prompt')


class FooterAttentionTests(unittest.TestCase):
    """Rows under a visible input box are Claude's footer. A key hint there is a notice, not a question."""
    entry = {'id': '%1', 'agent': 'claude'}

    def setUp(self):
        self.enterContext(patch.dict(terminal._attention_seen, clear=True))
        self.screen = (FIXTURES / 'claude_2.1.325_usage_limit' / 'auto_continue.txt').read_text()

    def attention(self, screen):
        terminal.attention(self.entry, screen, False, now=0)
        return terminal.attention(self.entry, screen, False, now=100)

    def test_usage_limit_that_continues_automatically_waits_on_nobody(self):
        self.assertIsNone(self.attention(self.screen))

    def test_other_key_hints_in_the_footer_wait_on_nobody(self):
        footer = '    Continuing automatically at 9:30pm · Esc to cancel · /usage-credits to continue now'
        for hint in ('Press Enter to continue', 'press any key to retry', '↑/↓ to navigate · (y/n)'):
            with self.subTest(hint=hint):
                terminal._attention_seen.clear()
                self.assertIsNone(self.attention(self.screen.replace(footer, '    ' + hint)))

    def test_the_same_hint_with_the_input_box_hidden_still_opens_a_panel(self):
        lines = self.screen.splitlines()
        box = next(index for index, line in enumerate(lines) if line.startswith('❯'))
        screen = '\n'.join(lines[:box - 1] + ['', '  Press Enter to continue · Esc to cancel'])
        self.assertEqual((self.attention(screen) or {}).get('reason'), 'prompt')


class PermissionsAttentionTests(unittest.TestCase):
    entry = {'id': '%permissions', 'agent': 'claude'}

    def setUp(self):
        self.enterContext(patch.dict(terminal._attention_seen, clear=True))

    def observe(self, name, now):
        return terminal.attention(self.entry, frame(name), False, now=now, styled_screen=frame(name, 'ansi'))

    def test_dialog_is_a_panel_without_chat_above_it(self):
        self.assertIsNone(self.observe('ask', 0))
        found = self.observe('ask', 4)
        self.assertEqual(found['reason'], 'permissions')
        self.assertFalse(found['requiresResponse'])
        self.assertTrue(found['text'].lstrip().startswith('Permissions  Recently blocked'))
        self.assertNotIn('Status:', found['text'])
        self.assertEqual(found['permissions']['tab'], 'Ask')

    def test_tab_switch_does_not_restart_initial_delay_or_change_shown_id(self):
        self.assertIsNone(self.observe('ask', 0))
        self.assertIsNone(self.observe('recently_blocked', 2))
        found = self.observe('recently_blocked', 3)
        self.assertIsNotNone(found)
        changed = self.observe('ask', 3.1)
        self.assertEqual(changed['id'], found['id'])
        self.assertEqual(changed['permissions']['tab'], 'Ask')

    def test_cursor_move_and_transient_redraw_keep_shown_id(self):
        self.observe('recently_blocked', 0)
        found = self.observe('recently_blocked', 4)
        header = '   Permissions  Recently blocked   Allow   Ask   Deny'
        screen = header + '\n   First\n   ❯ Second\n   Esc to cancel'
        moved = terminal.attention(self.entry, screen, False, now=4.1)
        self.assertEqual(moved['id'], found['id'])
        self.assertEqual(moved['permissions']['selected'], 1)
        self.assertIsNone(terminal.attention(self.entry, '❯ ', False, now=4.2))
        self.assertEqual(self.observe('ask', 4.3)['id'], found['id'])

    def test_other_agents_do_not_publish_permissions(self):
        for agent in ('codex', 'antigravity'):
            with self.subTest(agent=agent):
                entry = {'id': '%' + agent, 'agent': agent}
                terminal.attention(entry, frame('ask'), False, now=0)
                found = terminal.attention(entry, frame('ask'), False, now=4)
                self.assertNotEqual((found or {}).get('reason'), 'permissions')
                self.assertNotIn('permissions', found or {})


class PermissionsKeyRouteTests(unittest.TestCase):
    retry_frame = frame('recently_blocked', 'ansi').replace(
        'No recent blocks. Commands auto mode blocks will appear here.', '❯ Pending command').replace(
        '↓ to select', 'r to retry')

    def setUp(self):
        self.entry = {'id': '%12', 'thread': 'chat', 'agent': 'claude', 'writable': True}
        self.enterContext(patch.object(server, 'sessions', return_value=[self.entry]))
        self.verify = self.enterContext(patch.object(server, 'verify'))
        self.capture = self.enterContext(patch.object(terminal, 'capture'))
        self.run = self.enterContext(patch.object(server.subprocess, 'run'))

    def request(self, **extra):
        handler = object.__new__(server.Handler)
        handler.path = '/mobile/api/key'
        body = {'session': '%12', 'thread': 'chat', 'key': 'r', **extra}
        payload = json.dumps(body).encode()
        handler.rfile = io.BytesIO(payload)
        handler.headers = {'Host': 'phone.test', 'Origin': 'http://phone.test',
                           'X-Codex-Mobile': '1', 'Content-Length': str(len(payload))}
        handler.respond = Mock()
        handler.deny = Mock(return_value=False)
        handler.do_POST()
        return handler.respond.call_args.args

    def test_retry_refused_without_live_recently_blocked_tab(self):
        binding = terminal.screen_key_prompt(self.entry, self.retry_frame)[1]['screenPrompt']
        for screen in ('❯ ', frame('ask', 'ansi'), frame('recently_blocked'), frame('recently_blocked', 'ansi')):
            with self.subTest(screen=screen[-100:]):
                self.capture.return_value = screen
                self.assertEqual(self.request(screenPrompt=binding)[0], 409)
                self.run.assert_not_called()

    def test_other_agents_cannot_retry_even_with_dialog_text(self):
        self.capture.return_value = frame('recently_blocked', 'ansi')
        for agent in ('codex', 'antigravity', 'shell'):
            with self.subTest(agent=agent):
                self.entry['agent'] = agent
                self.assertEqual(self.request(), (400, {'error': 'Open Recently blocked first.'}))
        self.capture.assert_not_called()
        self.run.assert_not_called()

    def test_retry_uses_verified_live_styled_screen_under_lock(self):
        def capture(config, run, styled=False):
            self.assertIs(config, self.entry)
            self.assertTrue(styled)
            self.assertTrue(server.SEND_LOCK.locked())
            self.verify.assert_called_once_with(self.entry)
            return self.retry_frame

        self.capture.side_effect = capture
        binding = terminal.screen_key_prompt(self.entry, self.retry_frame)[1]['screenPrompt']
        self.assertEqual(self.request(screenPrompt=binding), (200, {'accepted': True}))
        self.capture.assert_called_once_with(self.entry, ANY, styled=True)
        self.run.assert_called_once_with([paths.TMUX, 'send-keys', '-t', '%12', 'r'],
                                         check=True, capture_output=True, timeout=5)

    def test_stale_conversation_refuses_retry_before_capture_or_write(self):
        self.assertEqual(self.request(thread='old')[0], 409)
        self.capture.assert_not_called()
        self.run.assert_not_called()


if __name__ == '__main__':
    unittest.main()

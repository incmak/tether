"""Permissions attention and guarded retry keys use saved screens and mocked writes."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from contextlib import contextmanager
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import ANY, Mock, call, patch

import antigravity
from own_time import own_time
import codex_wrap
import paths
import server
import terminal_input as terminal


FIXTURES = Path(__file__).parent / 'fixtures'
CODEX_MODEL_CAPTURES = FIXTURES / 'codex_0.172.0_model'
CODEX_REVIEW_POINTER_CAPTURES = FIXTURES / 'codex_0.170.0_review_pointer'


def frame(name, suffix='txt'):
    return (FIXTURES / f'claude_permissions_{name}.{suffix}').read_text()


class CodexComposerTests(unittest.TestCase):
    def test_fresh_default_composer_is_ready_at_both_widths(self):
        for width in (60, 120):
            with self.subTest(width=width):
                screen = (CODEX_MODEL_CAPTURES / f'fresh_default_{width}.ansi').read_text()
                self.assertTrue(terminal.codex_composer_ready(terminal.ANSI_SGR.sub('', screen)))

    def test_model_switch_redraw_is_not_a_verified_composer(self):
        screen = (CODEX_MODEL_CAPTURES / 'redraw_after_switch_60.ansi').read_text()
        self.assertFalse(terminal.codex_composer_ready(terminal.ANSI_SGR.sub('', screen)))

    def test_default_effort_must_be_a_single_complete_word(self):
        for effort, ready in (('default', True), ('defaulted', False), ('default default', False)):
            with self.subTest(effort=effort):
                screen = ('  Worked for 5s • 12:00\n\n› Ask Codex to do anything\n\n'
                          f'  GPT-6.2-Sol {effort} · ~/x · Context 0% used\n  ? for shortcuts\n')
                self.assertIs(terminal.codex_composer_ready(screen), ready)
                self.assertIs(terminal._idle_status_rows('codex', screen, {'~/x'}, '', '', 120), ready)


class AntigravityStopTests(unittest.TestCase):
    # The same shape as a live Antigravity entry: no agent_version field (B911 review 1).
    ENTRY = {'id': '%45', 'agent': 'antigravity', 'thread': 'agy-thread', 'owner_pid': 4242, 'writable': True}
    BUSY = FIXTURES / 'antigravity_1.5.25_busy'
    WORKING = FIXTURES / 'antigravity_1.5.22_working'
    STOP = FIXTURES / 'antigravity_1.5.25_stop'
    IDLE = 'Antigravity already finished this turn, so Tether did not send Escape.'
    UNKNOWN = ('Tether cannot verify that Antigravity is working, so it did not send Escape. Open the tab to check. '
               'An Antigravity update may have changed the screen. Tether recognizes Antigravity CLI 1.6.7.')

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
        # B1415 r1 #6: on a chooser the note names the version Tether checked agy's questions on, not
        # AGY_CHECKED_VERSION.
        # B1415 r3 #4: a question refuses before the working check, with its own message.
        on_question = ('Antigravity shows a question, so Tether did not send Escape. Answer it in the terminal. '
                       'The Antigravity CLI version of this tab is unknown. Tether checked this question on '
                       'Antigravity CLI 1.5.30.')
        for name, message in (('approval_command.ansi', on_question), ('overlay_tasks.ansi', self.UNKNOWN)):
            with self.subTest(fixture=name):
                self.screen(self.WORKING / name)
                self.refuses(self.ENTRY, message)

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
def codex_width_vectors():
    with (FIXTURES / 'codex_0.172.0_widths' / 'vectors.jsonl').open(encoding='utf-8') as fixture:
        for line in fixture:
            yield json.loads(line)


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
        self.enterContext(patch.object(terminal, 'empty_prompt', return_value=[]))
        self.enterContext(patch.object(terminal, 'capture', return_value=''))
        clock = Clock()
        self.enterContext(own_time(terminal, sleep=clock.sleep, monotonic=clock.monotonic))
        self.visible = ['[Image #1] What is the progress?']
        self.enterContext(patch.object(terminal, 'prompt_draft', side_effect=lambda *_, **__: self.visible))
        # These tests check Enter. test_codex_0177_frame checks the draft before each later paste on real screens.
        self.enterContext(patch.object(terminal, '_codex_parts_shown', return_value=True))

    def test_pastes_images_and_text_separately_but_keeps_the_unverified_draft(self):
        images = self.images
        prompt = 'What is the progress?\nTell me what is still queued.'
        self.visible = ['[Image #1] [Image #2]', *prompt.splitlines()]
        events = []

        def run(command, **options):
            if command[1] == 'load-buffer':
                events.append(('load', options['input'].decode()))
            elif command[1] == 'paste-buffer':
                events.append(('paste', command[command.index('-t') + 1]))
            elif command[1] == 'send-keys':
                events.append(('key', command[-1]))
                self.visible = []

        with self.assertRaises(terminal.DraftUnverified):
            terminal.submit(self.entry, ' '.join([*images, prompt]), run)

        self.assertEqual(events, [('load', images[0]), ('paste', '%45'),
                                  ('load', ' '), ('paste', '%45'),
                                  ('load', images[1]), ('paste', '%45'),
                                  ('load', ' ' + prompt), ('paste', '%45')])

    def test_unchanged_attachment_placeholder_cannot_authorize_enter(self):
        run = Mock()
        with self.assertRaises(terminal.DraftUnverified):
            terminal.submit(self.entry, f'{self.images[0]} What is the progress?', run)
        self.assertNotIn('send-keys', [record.args[0][1] for record in run.call_args_list])

    def test_changed_attachment_draft_cannot_authorize_enter(self):
        self.visible = ['[Image #1] Other question.']
        run = Mock()
        with self.assertRaises(terminal.DraftUnverified):
            terminal.submit(self.entry, f'{self.images[0]} What is the progress?', run)
        self.assertNotIn('send-keys', [record.args[0][1] for record in run.call_args_list])

    def test_rejected_hold_prevents_paste_and_enter(self):
        @contextmanager
        def hold():
            raise RuntimeError('The ask is stale.')
            yield

        run = Mock()
        with self.assertRaisesRegex(RuntimeError, 'The ask is stale.'):
            terminal.submit(self.entry, 'Use plan A.', run, hold=hold)

        self.assertEqual([call.args[0][1] for call in run.call_args_list], ['load-buffer', 'delete-buffer'])

    def test_hold_wraps_the_paste_and_the_final_read_with_enter(self):
        self.visible = ['What is the progress?']
        events = []

        @contextmanager
        def hold():
            events.append('hold')
            yield
            events.append('release')

        def run(command, **_):
            events.append(command[1])
            if command[1] == 'send-keys':
                self.visible = []
            return SimpleNamespace(stdout='')

        def read(*_, **__):
            events.append('read')
            return self.visible

        with patch.object(terminal, 'prompt_draft', side_effect=read):
            terminal.submit(self.entry, 'What is the progress?', run, hold=hold)

        # The check that nobody typed during the send runs inside the hold, after the last read, just before Enter.
        self.assertEqual(events[-7:], ['hold', 'read', 'show-options', 'list-clients', 'send-keys', 'release', 'read'])
        self.assertEqual(events[:4], ['load-buffer', 'hold', 'paste-buffer', 'release'])
        self.assertEqual(events.count('paste-buffer'), 1)

    def test_numbered_image_placeholder_does_not_prove_the_attachment(self):
        for index, path in enumerate(self.images, 1):
            with self.subTest(index=index):
                self.visible = [f'[Image #{index}] What is the progress?']
                run = Mock()
                with self.assertRaises(terminal.DraftUnverified):
                    terminal.submit(self.entry, f'{path} What is the progress?', run)
                self.assertNotIn('send-keys', [call.args[0][1] for call in run.call_args_list])

    def test_refuses_attachment_draft_that_matches_only_the_opening(self):
        self.visible = ['[Image #1] What is the progress?']
        run = Mock()
        with self.assertRaises(terminal.DraftUnverified):
            terminal.submit(self.entry, f'{self.images[0]} What is the progress? Show tests.', run)
        self.assertNotIn('send-keys', [call.args[0][1] for call in run.call_args_list])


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
            # A Vertex AI test tab: the footer shows Gemini 4 Carbon.
            ('carbon_help_settled_w120', '/help'), ('carbon_help_settled_w50', '/help'),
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
                       'Gemini 4 Hydrogen · high · 1 task(s) · /tasks',
                       'auto · Gemini 4 Neon · high', 'plan · Gemini 4 Neon · high',
                       'auto · Gemini 4 Neon · high · 1 task(s) · /tasks'):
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
                        screen.replace('esc to cancel', 'esc to cancel  Gemini 5 Hydrogen · high'),
                        # Orchestrator always names its planner's model before the effort (1.6.3): the list stays closed.
                        screen.replace('esc to cancel', 'esc to cancel  Orchestrator · medium'),
                        # An unknown mode prefix or effort must also refuse with the version hint.
                        screen.replace('esc to cancel', 'esc to cancel  yolo · Gemini 4 Neon · high'),
                        screen.replace('esc to cancel', 'esc to cancel  Gemini 4 Neon · ultra')):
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

    def test_a_failure_after_enter_is_an_unconfirmed_delivery(self):
        # B1658: the command may have run, so a replay of the same send must not press Enter again.
        approval = FIXTURES / 'antigravity_1.5.22_working' / 'approval_command.ansi'
        with self.assertRaises(terminal.DeliveryUncertain):
            self.submit('/help', self.empty, self.help_draft, approval)
        self.assertEqual(self.tmux.mock_calls.count(self.enter), 1)

        def timed_out(args, **options):
            if args[-1] == 'Enter':
                raise subprocess.TimeoutExpired(args, 5)

        with patch.object(self.tmux, 'run', side_effect=timed_out), self.assertRaises(terminal.DeliveryUncertain):
            self.submit('/help', self.empty, self.help_draft)

        def no_pane(args, **options):
            if args[-1] == 'Enter':
                raise subprocess.CalledProcessError(1, args, stderr=b"can't find pane: %45")

        # tmux sent no key, so this stays a refusal and a replay may send.
        with patch.object(self.tmux, 'run', side_effect=no_pane), self.assertRaises(subprocess.CalledProcessError):
            self.submit('/help', self.empty, self.help_draft)

    slash126 = FIXTURES / 'antigravity_1.5.26_slash'

    def test_agy_1_5_26_commands_get_one_enter(self):
        # Live agy 1.5.26 on Vertex AI: the same composer, menu and footer layout as 1.5.25.
        for name, message in (('args_settled_w120', '/rename b878 probe name'),
                              ('args_settled_w50', '/rename b878 probe name'), ('help_settled_w50', '/help')):
            with self.subTest(name=name):
                self.submit(message, self.empty, self.slash126 / f'{name}.ansi', self.help_panel)
                self.assert_delivery(call.sleep(.2), self.verify, self.capture, self.enter,
                                     call.sleep(.3), self.capture)

    def test_refuses_extra_spaces_after_the_prompt_separator(self):
        # Confirm round: the shared draft reader strips each row, so '>   /rename …' read as '/rename …' and got
        # one Enter. Live agy 1.5.26 opens no menu for it. The 1.5.25 neighbor adds one space to a real capture.
        screens = [self.slash126 / f'lead{n}_settled_w{width}.ansi' for n in (1, 2) for width in (120, 50)]
        plain = terminal.ANSI_SGR.sub('', (self.slash / 'args_settled_w50.ansi').read_text())
        self.assertIn('> /rename', plain)
        screens.append(plain.replace('> /rename', '>  /rename'))
        for screen in screens:
            with self.subTest(screen=getattr(screen, 'name', '1.5.25 args + 1 space')):
                with self.assertRaises(terminal.DraftError) as error:
                    self.submit('/rename b878 probe name', self.empty, screen)
                self.assert_refused(error, 'The agent input changed during delivery')

    def test_refuses_a_command_after_a_leading_space_before_the_paste(self):
        # submit takes ' /help' as a command, but agy opens no menu for it (live 1.5.26), so no screen proves what
        # Enter does.
        for message in (' /rename b878 probe name', '  /help', '\t/help'):
            with self.subTest(message=message):
                self.assertEqual(self.unsent(message), terminal.AGY_LEADING_SPACE)

    def test_plain_composer_refuses_an_unknown_footer(self):
        # Confirm round: without a menu the footer took free text ('Confirm with Return'), and Enter went.
        for base, status in ((self.slash / 'args_settled_w50.ansi', 'Gemini 4 Hydrogen · high'),
                             (self.slash126 / 'args_settled_w50.ansi', 'Gemini 4 Carbon · medium')):
            screen = terminal.ANSI_SGR.sub('', base.read_text())
            head, tail = screen.rsplit(status, 1)
            # ('Press Enter to confirm · high' already hides the box: INPUT_HINT in antigravity_input_box.)
            for footer in ('Confirm with Return', 'Workspace selection is active', 'Orchestrator · medium',
                           'yolo · Gemini 4 Neon · high', 'Gemini 4 Neon · ultra', status + ' · enter to run'):
                with self.subTest(base=base.parent.name, footer=footer):
                    with self.assertRaises(terminal.DraftError) as error:
                        self.submit('/rename b878 probe name', self.empty, head + footer + tail)
                    self.assert_refused(error, 'Tether cannot verify the Antigravity screen under the input box')
                    self.assertTrue(str(error.exception).endswith(terminal.AGY_SCREEN_CHANGED))
            with self.subTest(base=base.parent.name, footer='hint before the status'):
                # No capture shows the idle hint beside a draft, so it refuses too.
                with self.assertRaises(terminal.DraftError):
                    self.submit('/rename b878 probe name', self.empty, head.rstrip(' ') + '? for shortcuts' +
                                ' ' * 10 + status + tail)

    def test_plain_composer_accepts_the_known_status_forms(self):
        # Neighbor: the accept-edits, auto and plan modes and a task count are known footer forms.
        screen = terminal.ANSI_SGR.sub('', (self.slash / 'args_settled_w50.ansi').read_text())
        for status in ('accept-edits · Gemini 4 Hydrogen · high', 'Gemini 4 Hydrogen · high · 2 task(s) · /tasks',
                       'auto · Gemini 4 Neon · high', 'plan · Gemini 4 Neon · high',
                       'auto · Gemini 4 Neon · high · 2 task(s) · /tasks',
                       'auto · Orchestrator · Gemini Neon · high', 'accept-edits · Orchestrator'):
            with self.subTest(status=status):
                head, tail = screen.rsplit('Gemini 4 Hydrogen · high', 1)
                self.submit('/rename b878 probe name', self.empty, head + status + tail, self.help_panel)
                self.assert_delivery(call.sleep(.2), self.verify, self.capture, self.enter,
                                     call.sleep(.3), self.capture)

    menus128 = FIXTURES / 'antigravity_1.5.28_menus'

    def test_agy_1_5_28_captured_idle_footers_pass_status_and_stop(self):
        # B1304: every captured 1.5.28 mode (auto, plan, accept-edits, default) x model (Neon low/medium/high/xhigh,
        # Carbon medium, Hydrogen high) at 120 and 50 columns verifies as idle and passes the closed status list.
        idle_files = sorted(self.menus128.glob('*_idle_w*.ansi'))
        self.assertEqual(len(idle_files), 48)
        seen_statuses = set()
        for path in idle_files:
            with self.subTest(fixture=path.name):
                plain = terminal.ANSI_SGR.sub('', path.read_text())
                lines = plain.splitlines()
                rows = [line.rstrip() for line in lines]
                self.assertIsNotNone(terminal.antigravity_input_box(lines))
                self.assertIs(terminal.antigravity_stop_state(plain), False)
                comp = terminal._antigravity_composer(rows)
                self.assertIsNotNone(comp)
                footer = comp[2]
                self.assertTrue(footer.startswith('? for shortcuts'), footer)
                status = footer.removeprefix('? for shortcuts').strip()
                if '_accept_edits_idle_w50' in path.name:
                    # At 50 columns, accept-edits does not fit with a 2-space gap after "? for shortcuts".
                    self.assertEqual(status, '')
                else:
                    self.assertTrue(status, path.name)
                    self.assertTrue(terminal._antigravity_known_status(status), status)
                    self.assertTrue(terminal._antigravity_menu_footer(f'esc to cancel  {status}'), status)
                    self.assertTrue(terminal._antigravity_draft_footer(f'  {status}'), status)
                    seen_statuses.add(status)
        expected = {
            f'{mode}{model} · {effort}'
            for mode in ('', 'accept-edits · ', 'auto · ', 'plan · ')
            for model, effort in (
                ('Gemini 4 Neon', 'low'), ('Gemini 4 Neon', 'medium'),
                ('Gemini 4 Neon', 'high'), ('Gemini 4 Neon', 'xhigh'),
                ('Gemini 4 Carbon', 'medium'), ('Gemini 4 Hydrogen', 'high'),
            )
        }
        self.assertEqual(seen_statuses, expected)

    def test_agy_1_5_28_slash_and_draft_commands_get_one_enter(self):
        # B1304: live 1.5.28 captures of /help, /model and plain /rename drafts on Neon across modes and widths.
        cases = (
            ('neon_high_auto_help_menu_w120', '/help'),
            ('neon_high_auto_help_menu_w50', '/help'),
            ('neon_high_plan_help_menu_w120', '/help'),
            ('neon_high_plan_help_menu_w50', '/help'),
            ('neon_high_accept_edits_help_menu_w120', '/help'),
            ('neon_high_accept_edits_help_menu_w50', '/help'),
            ('neon_medium_accept_edits_help_menu_w50', '/help'),
            ('neon_high_auto_model_menu_w120', '/model'),
            ('neon_high_auto_draft_w120', '/rename b1304 probe'),
            ('neon_high_auto_draft_w50', '/rename b1304 probe'),
            ('neon_high_plan_draft_w120', '/rename b1304 probe'),
            ('neon_high_plan_draft_w50', '/rename b1304 probe'),
            ('neon_high_default_draft_w120', '/rename b1304 probe'),
            ('neon_high_default_draft_w50', '/rename b1304 probe'),
            ('neon_high_accept_edits_draft_w120', '/rename b1304 probe'),
            ('neon_high_accept_edits_draft_w50', '/rename b1304 probe'),
        )
        for name, message in cases:
            with self.subTest(name=name, message=message):
                self.submit(message, self.empty, self.menus128 / f'{name}.ansi', self.help_panel)
                self.assert_delivery(call.sleep(.2), self.verify, self.capture, self.enter,
                                     call.sleep(.3), self.capture)
        # Bare `/` slash menu open in auto mode on Neon: menu footer and highlighted row verify cleanly.
        for width in (120, 50):
            with self.subTest(slash_width=width):
                plain = terminal.ANSI_SGR.sub('', (self.menus128 / f'neon_high_auto_slash_w{width}.ansi').read_text())
                lines = plain.splitlines()
                rows = [line.rstrip() for line in lines]
                box = terminal.antigravity_input_box(lines)
                self.assertIsNotNone(box)
                self.assertEqual(terminal._antigravity_slash_menu(rows, box[1]), ['/add-dir'])

    def test_agy_1_5_28_unknown_model_mode_or_effort_refuses_with_version_hint(self):
        menu = terminal.ANSI_SGR.sub('', (self.menus128 / 'neon_high_auto_help_menu_w120.ansi').read_text())
        draft = terminal.ANSI_SGR.sub('', (self.menus128 / 'neon_high_auto_draft_w120.ansi').read_text())
        target = 'auto · Gemini 4 Neon · high'
        bad_statuses = (
            'auto · Gemini 5 Neon · high',
            'auto · Orchestrator · high',
            'auto · Claude Opus 5.5 · high',
            'yolo · Gemini 4 Neon · high',
            'default · Gemini 4 Neon · high',
            'bypass · Gemini 4 Neon · high',
            'auto · Gemini 4 Neon · ultra',
            'auto · Gemini 4 Neon · max',
            'auto · Gemini 4 Neon · high · enter to run',
        )
        for bad in bad_statuses:
            with self.subTest(kind='menu', status=bad):
                with self.assertRaises(terminal.DraftError) as error:
                    self.submit('/help', self.empty, menu.replace(target, bad))
                self.assert_refused(error, 'Tether cannot verify the Antigravity command menu')
                self.assertTrue(str(error.exception).endswith(terminal.AGY_SCREEN_CHANGED))
            with self.subTest(kind='draft', status=bad):
                with self.assertRaises(terminal.DraftError) as error:
                    self.submit('/rename b1304 probe', self.empty, draft.replace(target, bad))
                self.assert_refused(error, 'Tether cannot verify the Antigravity screen under the input box')
                self.assertTrue(str(error.exception).endswith(terminal.AGY_SCREEN_CHANGED))

    def test_agy_1_5_28_model_picker_and_help_panel_fixtures(self):
        import model_picker

        for name, expected_effort in (
            ('neon_high_auto_model_picker_w120', 'high'),
            ('neon_high_auto_model_picker_w50', 'high'),
            ('neon_medium_accept_edits_model_picker_w50', 'medium'),
        ):
            with self.subTest(picker=name):
                plain = terminal.ANSI_SGR.sub('', (self.menus128 / f'{name}.ansi').read_text())
                self.assertTrue(model_picker.antigravity_open(plain))
                parsed = model_picker.parse_antigravity(plain)
                self.assertIsNotNone(parsed)
                self.assertEqual(parsed['effort'], expected_effort)
                self.assertEqual(parsed['rows'][0], {'id': 'Gemini 4 Neon', 'label': 'Gemini 4 Neon',
                                                     'current': True, 'selected': True})
                self.assertEqual([row['id'] for row in parsed['rows']],
                                 ['Gemini 4 Neon', 'Gemini 4 Carbon', 'Gemini 4 Hydrogen',
                                  'Orchestrator', 'Claude Opus 5.5', 'Claude Sonnet 5.5'])
        for width in (120, 50):
            with self.subTest(help_panel=width):
                plain = terminal.ANSI_SGR.sub('', (self.menus128 / f'neon_high_auto_help_panel_w{width}.ansi').read_text())
                rows = [line.rstrip() for line in plain.splitlines()]
                self.assertEqual(terminal.antigravity_panel(rows),
                                 {'name': 'help', 'keys': ('Up', 'Down', 'Left', 'Right', 'Tab', 'Escape')})

    def test_agy_1_5_28_open_picker_verifies_highlighted_row_and_footer(self):
        import model_picker

        entry = {'id': '%45', 'agent': 'antigravity'}
        idle = terminal.ANSI_SGR.sub('', (self.menus128 / 'neon_high_auto_idle_w120.ansi').read_text())
        menu = terminal.ANSI_SGR.sub('', (self.menus128 / 'neon_high_auto_model_menu_w120.ansi').read_text())
        picker_screen = terminal.ANSI_SGR.sub('', (self.menus128 / 'neon_high_auto_model_picker_w120.ansi').read_text())

        def run_open(after_type):
            keys, frame = [], idle

            def run(argv, **kwargs):
                nonlocal frame
                if argv[1] == 'send-keys':
                    keys.append(argv[-1])
                    if argv[-1] == '/model':
                        frame = after_type
                    elif argv[-1] == 'Enter':
                        frame = picker_screen
                return subprocess.CompletedProcess(argv, 0, stdout=frame)

            with (patch.object(terminal, 'verify'), patch.object(terminal, 'empty_prompt'),
                  patch.object(terminal, 'live_status', return_value={'state': 'Idle'})):
                model_picker.open_picker(entry, run=run, sleep=lambda _: None)
            return keys

        self.assertEqual(run_open(menu), ['/model', 'Enter'])

        # Move only the menu highlight from /model to /example-skill-1 (keeping "> /model" in the composer).
        wrong_row = menu.replace('> /model            ', '  /model            ', 1).replace(
            '  /example-skill-1', '> /example-skill-1', 1)
        for label, bad_menu in (
            ('wrong highlighted row', wrong_row),
            ('unknown mode', menu.replace('auto · Gemini 4 Neon · high', 'yolo · Gemini 4 Neon · high')),
            ('unknown model', menu.replace('auto · Gemini 4 Neon · high', 'auto · Gemini 5 Neon · high')),
            ('unknown effort', menu.replace('auto · Gemini 4 Neon · high', 'auto · Gemini 4 Neon · ultra')),
        ):
            with self.subTest(case=label):
                keys, frame = [], idle

                def run(argv, **kwargs):
                    nonlocal frame
                    if argv[1] == 'send-keys':
                        keys.append(argv[-1])
                        if argv[-1] == '/model':
                            frame = bad_menu
                    return subprocess.CompletedProcess(argv, 0, stdout=frame)

                with (patch.object(terminal, 'verify'), patch.object(terminal, 'empty_prompt'),
                      patch.object(terminal, 'live_status', return_value={'state': 'Idle'})):
                    with self.assertRaises(model_picker.PickerError) as error:
                        model_picker.open_picker(entry, run=run, sleep=lambda _: None)
                self.assertEqual(keys, ['/model'])
                self.assertTrue(str(error.exception).endswith(terminal.AGY_SCREEN_CHANGED))

    def test_agy_1_5_28_model_picker_refuses_unknown_status_footer(self):
        import model_picker

        entry = {'id': '%45', 'agent': 'antigravity'}
        expected = {'id': 'Gemini 4 Neon', 'selected': 'Gemini 4 Neon', 'effort': 'high'}
        target = 'auto · Gemini 4 Neon · high'
        for width in (120, 50):
            panel = terminal.ANSI_SGR.sub('', (self.menus128 / f'neon_high_auto_model_picker_w{width}.ansi').read_text())
            self.assertIn(target, panel)
            # Captured layouts that omit the status footer remain valid.
            omitted = '\n'.join(line for line in panel.splitlines() if target not in line)
            with self.subTest(width=width, case='omitted footer'):
                self.assertTrue(model_picker.antigravity_open(omitted))
                self.assertIsNotNone(model_picker.parse_antigravity(omitted))
            for bad in ('yolo · Gemini 4 Neon · high', 'auto · Gemini 5 Neon · high',
                        'auto · Gemini 4 Neon · ultra', 'auto · Press Enter · high'):
                mutated = panel.replace(target, bad)
                with self.subTest(width=width, status=bad):
                    self.assertFalse(model_picker.antigravity_open(mutated))
                    self.assertIsNone(model_picker.parse_antigravity(mutated))
                    # Escape frame recognition stays intact so close() can cancel an open picker.
                    self.assertIsNotNone(model_picker.antigravity_picker_frame(mutated))
                    with (patch.object(model_picker, 'visible', return_value=mutated),
                          patch.object(model_picker, 'press') as press):
                        with self.assertRaises(model_picker.PickerError) as error:
                            model_picker.confirm_choice(entry, expected, 'high', Mock(), Mock(), active=True)
                    self.assertEqual(press.call_args_list, [])
                    self.assertTrue(str(error.exception).endswith(terminal.AGY_SCREEN_CHANGED))

    def test_retries_if_the_fresh_read_still_shows_the_same_command(self):
        self.submit('/help', self.empty, *[self.help_draft] * 3, self.help_panel)
        self.assert_delivery(call.sleep(.2), self.verify, self.capture, self.enter,
                             call.sleep(.3), self.capture, call.sleep(.2), self.verify, self.capture, self.enter,
                             call.sleep(.3), self.capture)

    def test_a_retry_reads_once_and_refuses_a_changed_draft(self):
        with self.assertRaises(terminal.DeliveryUncertain) as error:  # the first Enter may have run it (B1658)
            self.submit('/help', self.empty, self.help_draft, self.help_draft, self.partial)
        self.assertIn('The agent input changed during delivery', str(error.exception.__cause__))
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
        self.swallow = 0
        self.capture_cost = 0  # seconds one capture-pane takes on the fake clock
        self.reset_pane('claude')

    def reset_pane(self, agent, rendered_draft=None):
        self.entry = {'id': '%45', 'agent': agent}
        if agent == 'claude':
            self.entry['thread'] = 'claude-thread'
        self.rendered_draft = rendered_draft
        self.clock.now = 0
        self.pasted = self.clears = float('inf')
        self.enters = []
        self.commands = []
        self.reads_before_enter = []
        self.pane_options = {}
        self.stash_label = ''

    def input_screen(self, draft):
        if self.entry['agent'] == 'codex':
            menu = f'\x1b[1;7m› {draft}  what it does\x1b[0m\n\n' if draft[:1] == '/' and len(draft.split()) == 1 else '\n\n'
            return f'{menu}› {draft or "Ask Codex to do anything"}\n\n  ? for shortcuts\n'
        rule = '─' * 120
        return f'{rule}\n❯ {draft}\n{rule}\n{self.stash_label}\n'

    def run_tmux(self, command, **options):
        operation = command[1]
        self.commands.append(operation)
        output = ''
        if operation == 'set-option':
            if '-o' not in command or command[-2] not in self.pane_options:
                self.pane_options[command[-2]] = command[-1]
        elif operation == 'show-options':
            output = self.pane_options.get(command[-1], '')
        elif operation == 'paste-buffer':
            self.pasted = self.clock.now + self.paste_delay
        elif operation == 'send-keys':
            self.assertEqual(command[-1], 'Enter')
            self.enters.append(self.clock.now)
            if len(self.enters) > self.swallow:
                self.clears = self.clock.now + self.enter_delay
        elif operation == 'capture-pane':
            self.clock.sleep(self.capture_cost)
            if not self.enters:
                self.reads_before_enter.append(self.clock.now)
            draft = ''
            if self.pasted <= self.clock.now < self.clears:
                if self.rendered_draft is None:
                    first, *continuation = self.message.split('\n')
                    draft = '\n'.join([first, *('  ' + row if row else '' for row in continuation)])
                else:
                    draft = self.rendered_draft
            output = self.input_screen(draft)
        return Mock(stdout=output)

    def test_fast_paste_and_enter_finish_with_no_sleep_or_redundant_capture(self):
        terminal.submit(self.entry, self.message, self.run_tmux)
        self.assertEqual(self.enters, [0])
        self.assertEqual(self.clock.now, 0)
        self.assertEqual(self.commands, ['load-buffer', 'capture-pane', 'paste-buffer', 'capture-pane',
                                         'show-options', 'list-clients', 'send-keys', 'capture-pane'])
        self.assertEqual(self.verify.call_count, 2)

    def test_capture_joins_wraps_and_reads_width_in_one_tmux_command(self):
        screen = 'draft\ntether-width=43\n'
        run = Mock(return_value=SimpleNamespace(stdout=screen))
        self.assertEqual(terminal.capture(self.entry, run, styled=True, join_wrapped=True, draft_width=True), screen)
        run.assert_called_once_with(
            [paths.TMUX, 'capture-pane', '-e', '-J', '-p', '-t', self.entry['id'], ';',
             'display-message', '-p', '-t', self.entry['id'], 'tether-width=#{pane_width}'],
            check=True, capture_output=True, text=True, timeout=5)

    def test_claude_enter_waits_the_settle_time_after_the_checks(self):
        # The initial draft read starts the pause. The fresh read ends it.
        self.capture_cost = .05
        identity_checks = []
        self.verify.side_effect = lambda *args, **kwargs: identity_checks.append(self.clock.now)
        with patch.dict(terminal.ENTER_SETTLE, {'claude': .2}):
            terminal.submit(self.entry, self.message, self.run_tmux)
        _, initial_read, fresh_read = self.reads_before_enter
        self.assertEqual(len(identity_checks), 3)
        self.assertAlmostEqual(identity_checks[-1], initial_read + .2)
        self.assertAlmostEqual(fresh_read, initial_read + .2 + self.capture_cost)
        self.assertEqual(self.enters, [fresh_read])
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

    def test_antigravity_native_receipt_confirms_without_reading_the_composer_again(self):
        for replacement in ('', 'Different draft'):
            with self.subTest(replacement=replacement):
                self.reset_pane('antigravity')
                self.entry.update(owner_pid=10, process_start=1, thread='agy-thread', transcript='agy.jsonl')
                live = dict(self.entry)

                def screen(draft):
                    return f'────────────────────\n> {replacement if self.enters else draft}\n────────────────────\n'

                with patch.object(self, 'input_screen', side_effect=screen), \
                        patch.object(terminal, 'close_agy_panel'), \
                        patch.object(terminal.antigravity, 'live_entry', return_value=live), \
                        patch.object(terminal.antigravity, 'delivery_log', side_effect=[(1, 2, False), (1, 3, True)]):
                    self.assertEqual(terminal.submit(self.entry, self.message, self.run_tmux), 'submitted')
                self.assertEqual(len(self.enters), 1)
                self.assertEqual(self.commands[-1], 'send-keys')

    def test_polls_for_slow_paste_and_enter(self):
        self.paste_delay, self.enter_delay = .13, .18
        terminal.submit(self.entry, self.message, self.run_tmux)
        self.assertEqual(len(self.enters), 1)
        self.assertAlmostEqual(self.enters[0], .15)
        self.assertAlmostEqual(self.clock.now, .35)

    def test_paste_drawn_late_after_a_restart_is_sent(self):
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                self.reset_pane(agent)
                self.paste_delay = 1.4  # measured on Claude 2.1.357 just after /restart
                terminal.submit(self.entry, self.message, self.run_tmux)
                self.assertEqual(len(self.enters), 1)
                self.assertAlmostEqual(self.enters[0], 1.4)

    def test_paste_slower_than_the_budget_refuses_enter(self):
        self.paste_delay = terminal.PASTE_BUDGET + .1
        with self.assertRaisesRegex(terminal.DraftUnverified, 'did not press Enter'):
            terminal.submit(self.entry, self.message, self.run_tmux)
        self.assertEqual(self.enters, [])
        self.assertAlmostEqual(self.clock.now, terminal.PASTE_BUDGET)

    def submit_without_a_box_after_enter(self, message, record):
        """Send to a Claude tab whose input box is gone after Enter, with `record` written to its transcript."""
        self.message = message
        with tempfile.TemporaryDirectory() as folder:
            transcript = Path(folder) / 'chat.jsonl'
            transcript.write_text('')
            self.entry['transcript'] = str(transcript)

            def run(command, **options):
                if command[1] == 'capture-pane' and self.enters:
                    return Mock(stdout='restarting')
                result = self.run_tmux(command, **options)
                if command[1] == 'send-keys' and record:
                    stamp = datetime.now(timezone.utc).isoformat()
                    transcript.write_text(json.dumps(
                        {'timestamp': stamp, 'sessionId': 'claude-thread', **record}) + '\n')
                return result

            proof = {}
            terminal.submit(self.entry, message, run, proof=proof)
            return proof

    @staticmethod
    def command_record(name, args=''):
        # Claude 2.1.357 writes this record for a command before it runs.
        return {'type': 'system', 'subtype': 'local_command', 'isMeta': False, 'content':
                f'<command-name>{name}</command-name>\n<command-message>{name[1:]}</command-message>\n'
                f'<command-args>{args}</command-args>'}

    def test_restart_that_hides_the_box_is_confirmed_from_the_transcript(self):
        self.assertEqual(self.submit_without_a_box_after_enter('/restart', self.command_record('/restart')),
                         {'delivered': True})
        self.assertEqual(len(self.enters), 1)

    def test_user_command_records_confirm_a_command(self):
        # Claude 2.1.357 writes /compact, /model and skills as user records; a skill starts with <command-message>.
        for message, content in (
                ('/compact', '<command-name>/compact</command-name>\n            <command-message>compact'
                             '</command-message>\n            <command-args></command-args>'),
                ('/doctor prompt-audit', '<command-message>doctor</command-message>\n<command-name>/doctor'
                                         '</command-name>\n<command-args>prompt-audit</command-args>')):
            with self.subTest(message=message):
                self.reset_pane('claude')
                record = {'type': 'user', 'message': {'role': 'user', 'content': content}}
                self.assertEqual(self.submit_without_a_box_after_enter(message, record), {'delivered': True})
                for wrong in ({'type': 'user', 'message': {'role': 'assistant', 'content': content}},
                              {'type': 'system', 'subtype': 'informational', 'content': content}):
                    self.reset_pane('claude')
                    with self.assertRaises(terminal.DeliveryUncertain):
                        self.submit_without_a_box_after_enter(message, wrong)

    def test_a_late_paste_with_no_record_answers_before_the_chat_times_out(self):
        self.paste_delay = terminal.PASTE_BUDGET - .1
        with self.assertRaises(terminal.DeliveryUncertain):
            self.submit_without_a_box_after_enter('Where to watch', None)
        self.assertEqual(len(self.enters), 1)
        self.assertLessEqual(self.clock.now, terminal.SEND_BUDGET + .1)

    def test_plain_message_with_the_box_gone_is_confirmed_from_the_transcript(self):
        record = {'type': 'user', 'message': {'role': 'user', 'content': 'Where to watch'}}
        self.assertEqual(self.submit_without_a_box_after_enter('Where to watch', record), {'delivered': True})

    def test_plan_command_is_confirmed_from_its_plan_prompt(self):
        # Claude 2.1.358 with the plan sidebar shows and records "/plan TEXT" as "Plan: TEXT" (B1558).
        record = lambda text: {'type': 'user', 'message': {'role': 'user', 'content': text}}
        for message, text in (('/plan fix the login bug', 'Plan: fix the login bug'),
                              ('/plan   say hi  in\ttwo words.\n\nNo files.  ', 'Plan: say hi  in    two words.\n\nNo files.')):
            with self.subTest(message=message):
                self.reset_pane('claude')
                self.rendered_draft = message.replace('\t', '    ').replace('\n', '\n  ')  # Claude draws a tab as spaces.
                self.assertEqual(self.submit_without_a_box_after_enter(message, record(text)), {'delivered': True})
                self.assertEqual(len(self.enters), 1)
        self.rendered_draft = None
        for message, text in (('/plan fix the login bug', 'Plan: fix the logout bug'), ('/plan', 'Plan: '),
                              ('/plans fix it', 'Plan: fix it'), ('fix it', 'Plan: fix it')):
            with self.subTest(message=message):
                self.reset_pane('claude')
                with self.assertRaises(terminal.DeliveryUncertain):
                    self.submit_without_a_box_after_enter(message, record(text))

    def test_plan_command_is_confirmed_when_its_plan_box_empties(self):
        # Claude 2.1.358: Enter, "Plan: TEXT" in the box for 0.6 s, an empty box, and the record 11 s later (B1558).
        for message, redraw, empties, typed, delivered in (
                ('/plan fix the login bug', 'Plan: fix the login bug', .6, False, True),
                ('/plan fix the login bug', 'Plan: fix the login bug', 60, False, False),
                ('/plan fix the login bug', 'Plan: fix the login bug', .6, True, False),
                ('fix the login bug', 'my own question', .6, False, False)):
            with self.subTest(message=message, empties=empties, typed=typed):
                self.reset_pane('claude')
                self.receipt_log('claude')
                self.rendered_draft, self.enter_delay = message, empties

                def run(command, **kwargs):
                    if command[1] == 'send-keys':
                        self.rendered_draft = redraw
                    return self.run_tmux(command, **kwargs)

                with patch.object(terminal, '_typed_in_pane', side_effect=lambda *a, **k: typed and bool(self.enters)):
                    if delivered:
                        self.assertIsNone(terminal.submit(self.entry, message, run))
                        self.assertLess(self.clock.now, 2)
                    else:
                        with self.assertRaises(terminal.DeliveryUncertain):
                            terminal.submit(self.entry, message, run)
                self.assertEqual(len(self.enters), 1)

    def test_box_gone_without_a_matching_record_stays_unconfirmed(self):
        for message, record in (('/restart', None), ('/restart', self.command_record('/clear')),
                                ('/model opus', self.command_record('/model', 'sonnet')),
                                ('/restart', {**self.command_record('/restart'), 'isMeta': True})):
            with self.subTest(message=message, record=record):
                self.reset_pane('claude')
                with self.assertRaises(terminal.DeliveryUncertain):
                    self.submit_without_a_box_after_enter(message, record)
                self.assertEqual(len(self.enters), 1)

    def test_missing_input_box_before_enter_waits_then_sends(self):
        def run(command, **kwargs):
            if command[1] == 'capture-pane' and self.clock.now < .1 and self.pasted != float('inf'):
                return Mock(stdout='redrawing')
            return self.run_tmux(command, **kwargs)

        terminal.submit(self.entry, self.message, run)
        self.assertEqual(len(self.enters), 1)
        self.assertAlmostEqual(self.enters[0], .1)

    def assert_refuses_unverified_input(self, screen, original_error, question=False, note=''):
        def run(command, **kwargs):
            if command[1] == 'capture-pane' and self.pasted != float('inf'):
                return Mock(stdout=screen)
            return self.run_tmux(command, **kwargs)

        with self.assertRaises(terminal.DraftUnverified) as caught:
            terminal.submit(self.entry, self.message, run)

        self.assertIn('paste-buffer', self.commands)
        self.assertFalse(self.enters)
        # With a picker open, Enter would choose its row: the text must not say to press Enter (B1407).
        self.assertEqual(str(caught.exception), terminal.DraftUnverified.QUESTION if question else
                         'Tether pasted the message but could not verify the full draft, so it did not press Enter. '
                         'Review it in the tab and press Enter to send.' + note)
        self.assertNotIsInstance(caught.exception, terminal.DraftError)
        cause = caught.exception.__cause__
        self.assertIsInstance(cause, RuntimeError)
        self.assertEqual(str(cause), original_error)
        self.assertAlmostEqual(self.clock.now, terminal.PASTE_BUDGET)

    def test_claude_model_picker_after_paste_refuses_enter(self):
        picker = (FIXTURES / 'claude_2.1.332_model_picker' / 'tall_120x40.txt').read_text()
        with patch.object(self, 'message', '/model'):
            self.assert_refuses_unverified_input(
                picker, 'Claude is asking you to pick an option. Answer it above, then send again.', question=True)

    def test_claude_skill_arguments_before_enter(self):
        captured = (FIXTURES / 'claude_2.1.337_skill_draft' / 'grill-me_120x40.ansi').read_text()
        for words in ('Hello.', 'Check the second option.'):
            with self.subTest(words=words):
                self.reset_pane('claude')
                screen = captured.replace('Hello.', words)

                def run(command, **kwargs):
                    if command[1] == 'capture-pane' and self.pasted != float('inf') and not self.enters:
                        return Mock(stdout=screen)
                    return self.run_tmux(command, **kwargs)

                proof = {}
                terminal.submit(self.entry, f'/grill-me {words}', run, proof=proof)
                self.assertEqual(proof, {'delivered': True})
                self.assertEqual(len(self.enters), 1)

    def test_claude_skill_cursor_does_not_hide_a_changed_draft(self):
        captured = (FIXTURES / 'claude_2.1.337_skill_draft' / 'grill-me_120x40.ansi').read_text()
        for words in ('Different words.', 'Hello. '):
            with self.subTest(words=words):
                self.reset_pane('claude')
                screen = captured.replace('Hello.', words)

                def run(command, **kwargs):
                    if command[1] == 'capture-pane' and self.pasted != float('inf'):
                        return Mock(stdout=screen)
                    return self.run_tmux(command, **kwargs)

                with self.assertRaises(terminal.DraftUnverified):
                    terminal.submit(self.entry, '/grill-me Hello.', run)
                self.assertFalse(self.enters)

    def test_claude_model_picker_during_settle_refuses_enter(self):
        picker = (FIXTURES / 'claude_2.1.332_model_picker' / 'tall_120x40.txt').read_text()

        def run(command, **kwargs):
            if command[1] == 'capture-pane' and self.clock.now >= .2:
                return Mock(stdout=picker)
            return self.run_tmux(command, **kwargs)

        with patch.dict(terminal.ENTER_SETTLE, {'claude': .2}):
            try:
                with self.assertRaises(terminal.DraftUnverified):
                    terminal.submit(self.entry, self.message, run)
            finally:
                self.assertEqual(self.enters, [])
        self.assertAlmostEqual(self.clock.now, .2)

    def test_unrelated_first_draft_refuses_enter(self):
        for agent, unrelated in (('claude', 'Replace the title'), ('codex', 'Investigate a different issue'),
                                 ('codex', '[Pasted Content 1200 chars] extra text'),
                                 ('codex', 'extra text [Pasted Content 1200 chars]')):
            with self.subTest(agent=agent, unrelated=unrelated):
                self.reset_pane(agent, unrelated)
                try:
                    with self.assertRaisesRegex(terminal.DraftUnverified, 'could not verify the full draft'):
                        terminal.submit(self.entry, self.message, self.run_tmux)
                finally:
                    self.assertEqual(self.enters, [])

    def test_partial_or_extended_first_draft_refuses_enter(self):
        opening = 'Please check the latest completed build and '
        message = opening + 'summarize the results.'
        for agent in ('claude', 'codex'):
            for changed in (opening + 'publish the results.', message + ' Also send a copy.',
                            opening):
                with self.subTest(agent=agent, changed=changed):
                    self.reset_pane(agent, changed)
                    with self.assertRaises(terminal.DraftUnverified):
                        terminal.submit(self.entry, message, self.run_tmux)
                    self.assertEqual(self.enters, [])

    def test_unrelated_retry_draft_refuses_second_enter(self):
        self.swallow = 1

        def run(command, **kwargs):
            if command[1] == 'capture-pane' and self.clock.now >= .35:
                return Mock(stdout=self.input_screen(changed))
            return self.run_tmux(command, **kwargs)

        for agent in ('claude', 'codex'):
            message = 'Please check the latest completed build and summarize it.'
            for changed in ('Check a different task', 'Please check the latest completed build and publish it.',
                            message + ' Also send a copy.'):
                with self.subTest(agent=agent, changed=changed), patch.object(self, 'message', message):
                    self.reset_pane(agent)
                    with self.assertRaises(terminal.DeliveryUncertain):
                        terminal.submit(self.entry, self.message, run)
                    self.assertEqual(self.enters, [0])

    def test_same_count_placeholder_replacements_refuse_first_and_retry_enter(self):
        for agent, message, placeholder in (
                ('claude', 'one\ntwo\nthree', '[Pasted text #9 +2 lines]'),
                ('claude', 'red\ngreen', '[Pasted text #2 +1 lines]'),
                ('codex', 'one two', '[Pasted Content 7 chars]'),
                ('codex', 'red green', '[Pasted Content 9 chars]')):
            for retry in (False, True):
                with self.subTest(agent=agent, placeholder=placeholder, retry=retry), patch.object(self, 'message', message):
                    self.reset_pane(agent, None if retry else placeholder)
                    self.swallow = int(retry)

                    def run(command, **kwargs):
                        if retry and command[1] == 'capture-pane' and self.clock.now >= .35:
                            return Mock(stdout=self.input_screen(placeholder))
                        return self.run_tmux(command, **kwargs)

                    with self.assertRaises(terminal.DeliveryUncertain if retry else terminal.DraftUnverified):
                        terminal.submit(self.entry, message, run)
                    self.assertEqual(self.enters, [0] if retry else [])
                    self.assertEqual(self.commands.count('paste-buffer'), 1)

    def test_changed_hidden_rows_and_spaces_refuse_enter(self):
        for agent, message, rendered in (
                ('codex', 'Same first paragraph.\n\nKeep these lines.', 'Same first paragraph.\n\n  Different lines.'),
                ('codex', 'Hi\n\nKeep it.', 'Hi\n\n  Replace it.'),
                ('claude', 'resign', 're sign'),
                ('codex', 're sign', 'resign'),
                ('claude', 'Use  plan A.', 'Use plan A.'),
                ('codex', 'Use plan A.', 'Use  plan A.'),
                ('claude', 'First\nsecond', 'First second'),
                ('codex', 'First\n\nsecond', 'First\n  second'),
                ('claude', '[Pasted text #2]', '[Pasted text #2]'),
                ('codex', 'Read [Image #1]', 'Read [Image #1]')):
            with self.subTest(agent=agent, message=message, rendered=rendered):
                self.reset_pane(agent, rendered)
                try:
                    with self.assertRaisesRegex(RuntimeError, 'could not verify the full draft'):
                        terminal.submit(self.entry, message, self.run_tmux)
                finally:
                    self.assertEqual(self.enters, [])

    def receipt_log(self, agent):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(folder) / 'transcript.jsonl'
        fixture = (FIXTURES.parent / 'tests' / 'fixtures' / f'started-{agent}.jsonl').read_text()
        path.write_text(fixture)
        self.entry['transcript'] = str(path)
        records = list(map(json.loads, fixture.splitlines()))

        def append(text, *, when=None):
            timestamp = datetime.fromtimestamp(when or terminal.time.time() + .01, timezone.utc).isoformat()
            if agent == 'claude':
                record = dict(records[1], timestamp=timestamp, sessionId=self.entry['thread'])
                record['message'] = dict(record['message'], content=text)
            else:
                record = dict(records[-1], timestamp=timestamp)
                record['payload'] = dict(record['payload'], content=[{'type': 'input_text', 'text': text}])
            with path.open('a') as stream:
                stream.write(json.dumps(record) + '\n')

        return append

    def test_collapsed_claude_paste_requires_a_fresh_exact_transcript_record(self):
        for message, placeholder in (('a' * 801, '[Pasted text #1]'),
                                     ('one\ntwo\nthree\nfour', '[Pasted text #2 +3 lines]')):
            for receipt in ('matches', 'differs', 'missing', 'old timestamp', 'no transcript'):
                with self.subTest(placeholder=placeholder, receipt=receipt):
                    self.reset_pane('claude', placeholder)
                    self.entry['agent_version'] = '2.1.336'
                    append = self.receipt_log('claude')
                    append(message)  # Even an already recorded match with a current timestamp is old.
                    if receipt == 'no transcript':
                        del self.entry['transcript']

                    def run(command, **kwargs):
                        if command[1] == 'send-keys':
                            if receipt == 'matches':
                                append(f'\n\n<pasted_content id="349c">\n{message}\n</pasted_content id="349c">\n')
                            elif receipt == 'differs':
                                append(message + ' different')
                            elif receipt == 'old timestamp':
                                append(message, when=1)
                        return self.run_tmux(command, **kwargs)

                    if receipt == 'matches':
                        terminal.submit(self.entry, message, run)
                    else:
                        with self.assertRaises(terminal.DeliveryUncertain):
                            terminal.submit(self.entry, message, run)
                    self.assertEqual(len(self.enters), 1)
                    self.assertLessEqual(self.clock.now, 5)

    def test_scrolled_codex_paste_requires_its_visible_rows_and_a_fresh_rollout_record(self):
        fixture = (FIXTURES / 'codex_0.172.0_full_draft' / 'scroll.ansi').read_text()
        # Fit a 25-line draft in the same clipped composer shape, with the last 20 rows visible.
        rows = fixture.split('\n')[:-7]
        screen = '\n'.join(rows) + '\n\n'
        rows[2] += ' ' * (80 - 1 - len('› r30')) + '\x1b[2m↑'
        marked = '\n'.join(rows) + '\n\n'
        message = '\n'.join(f'r{i:02d}' for i in range(25, 50))
        for visible in ('matches', 'differs', 'no transcript', 'no mark'):
            with self.subTest(visible=visible):
                self.reset_pane('codex')
                self.entry['agent_version'] = '0.172.0'
                append = None
                if visible != 'no transcript':
                    append = self.receipt_log('codex')

                def run(command, **kwargs):
                    if command[1] == 'capture-pane':
                        if self.pasted != float('inf'):
                            body = screen if visible == 'no mark' else marked
                            if visible == 'differs':
                                body = body.replace('r37', 'foreign')
                            return Mock(stdout=body + 'tether-width=80\n')
                        result = self.run_tmux(command, **kwargs)
                        result.stdout = '\n' * 20 + result.stdout + 'tether-width=80\n'
                        return result
                    if command[1] == 'send-keys' and append:
                        append(message)
                    return self.run_tmux(command, **kwargs)

                if visible == 'matches':
                    terminal.submit(self.entry, message, run)
                    self.assertEqual(len(self.enters), 1)
                elif visible in ('differs', 'no mark'):
                    with self.assertRaises(terminal.DraftUnverified):
                        terminal.submit(self.entry, message, run)
                    self.assertEqual(self.enters, [])
                else:
                    with self.assertRaises(terminal.DeliveryUncertain):
                        terminal.submit(self.entry, message, run)
                    self.assertEqual(len(self.enters), 1)

    def test_footerless_codex_tail_needs_a_mark_and_enough_text_to_wrap(self):
        for width, message, shown, marked, sends in (
                (120, 'one\ntwo\nthree', ['two', 'three'], False, False),
                (43, 'one\ntwo\nthree\nfour\nfive', ['three', 'four', 'five'], False, False),
                (120, 'Use plan A.\nRun checks.', ['A.', 'Run checks.'], True, False),
                (43, 'Check option B.\nWrite a note.', ['B.', 'Write a note.'], True, False),
                (43, 'Check option B.\n' + 'x' * 40, ['B.', 'x' * 40], True, False),
                (43, 'aa' + 'x' * 40 + 'bb', ['x' * 40, 'bb'], True, False),
                (43, 'a' * 40 + 'b' * 40 + 'c' * 10, ['b' * 40, 'c' * 10], True, True),
                (43, 'a' * 22 + ' ' + 'b' * 21 + ' ' + 'c' * 20, ['b' * 21, 'c' * 20], True, True)):
            with self.subTest(width=width, message=message, marked=marked, sends=sends):
                self.reset_pane('codex')
                self.entry['agent_version'] = '0.172.0'
                append = self.receipt_log('codex')
                first, *rest = shown
                first = f'\x1b[1m›\x1b[0m {first}'
                if marked:
                    first += ' ' * (width - 3 - len(shown[0])) + '\x1b[2m↑'
                screen = '\n'.join([first, *('  ' + row for row in rest), '', f'tether-width={width}', ''])

                def run(command, **kwargs):
                    if command[1] == 'capture-pane' and self.pasted != float('inf'):
                        return Mock(stdout=screen)
                    if command[1] == 'send-keys':
                        append(message)
                    return self.run_tmux(command, **kwargs)

                if sends:
                    terminal.submit(self.entry, message, run)
                else:
                    with self.assertRaises(terminal.DraftUnverified):
                        terminal.submit(self.entry, message, run)
                self.assertIn('paste-buffer', self.commands)
                self.assertEqual(len(self.enters), int(sends))

    def test_live_codex_scrolled_draft_without_footer(self):
        fixture = (FIXTURES / 'codex_0.172.0_full_draft' / 'scroll-120x40.ansi').read_text()
        visible = [f'filler line {i}' for i in range(24)]
        message = '\n'.join(['Do not run tools. Reply with only the one word X.', *visible])
        self.reset_pane('codex')
        self.entry['agent_version'] = '0.172.0'
        screen = fixture + 'tether-width=120\n'
        draft = terminal.prompt_draft(self.entry, Mock(return_value=Mock(stdout=screen)))
        self.assertFalse(draft.complete)
        self.assertTrue(draft.scrolled)
        self.assertEqual(draft, visible)
        self.assertEqual(draft.width, 117)

        below = screen.replace('  filler line 23\n', '  filler line 23'.ljust(119) + '\x1b[2m↓\n')
        draft = terminal.prompt_draft(self.entry, Mock(return_value=Mock(stdout=below)))
        self.assertFalse(draft.complete)
        self.assertFalse(draft.scrolled)
        self.assertEqual(draft, visible)
        first, remaining = below.split('\x1b[2m↑', 1)
        top = visible[0]
        blank_first = screen.replace(top, ' ' * len(top), 1)
        accent, cjk = 'Café déjà vu naïve résumé', '漢' * 40

        def frame_with_first_row(row):
            old = top.ljust(117)
            new = row + ' ' * (117 - terminal._terminal_columns(row))
            return screen.replace(old, new, 1)

        for name, outgoing, frame, matches in (
                ('match', message, screen, True),
                ('blank first row', message.replace(top, '', 1), blank_first, True),
                ('accented wrap', '\n'.join(['é' * 117 + ' ' + accent, *visible[1:]]),
                 frame_with_first_row(accent), True),
                ('CJK wrap', '\n'.join(['a' * 117 + ' ' + cjk, *visible[1:]]),
                 frame_with_first_row(cjk), True),
                # Codex can break between CJK characters. At width 117 the
                # space leaves room for 39 of the 40 chars after it.
                ('wide CJK wrap', '\n'.join(['漢' * 19 + ' ' + cjk, *visible[1:]]),
                 frame_with_first_row('漢'), True),
                ('wide CJK wrap at a false boundary', '\n'.join(['漢' * 19 + ' ' + cjk, *visible[1:]]),
                 frame_with_first_row(cjk), False),
                ('zero-width U+A8FA', '\n'.join(['꣺' * 300 + 'x ' + top, *visible[1:]]),
                 screen, False),
                ('zero-width U+3164', '\n'.join(['ㅤ' * 300 + 'x ' + top, *visible[1:]]),
                 screen, False),
                ('Prepend U+0600', '\n'.join(['\u0600' * 300 + 'x', *visible[1:]]),
                 frame_with_first_row('x'), False),
                ('Prepend U+110BD', '\n'.join(['\U000110BD' * 300 + 'x', *visible[1:]]),
                 frame_with_first_row('x'), False),
                ('changed row', message.replace('filler line 12', 'different line 12'), screen, False),
                ('unknown mark', message, screen.replace('↑', '⇧'), False),
                ('unknown lower mark', message, below.replace('↓', '⇩'), False),
                ('wrong column', message, screen.replace(' \x1b[2m↑', '\x1b[2m↑'), False),
                ('rows above and below', message, below, False),
                ('only rows below', '\n'.join([*visible, 'Hidden last line']),
                 first.rstrip(' ') + remaining, False)):
            with self.subTest(name=name):
                self.reset_pane('codex')
                self.entry['agent_version'] = '0.172.0'
                append = self.receipt_log('codex')

                def run(command, **kwargs):
                    if command[1] == 'capture-pane':
                        if self.pasted != float('inf'):
                            return Mock(stdout=frame)
                        result = self.run_tmux(command, **kwargs)
                        result.stdout += 'tether-width=120\n'
                        return result
                    if command[1] == 'send-keys':
                        append(outgoing)
                    return self.run_tmux(command, **kwargs)

                if matches:
                    terminal.submit(self.entry, outgoing, run)
                    self.assertEqual(len(self.enters), 1)
                else:
                    with self.assertRaises(terminal.DraftUnverified):
                        terminal.submit(self.entry, outgoing, run)
                    self.assertEqual(self.enters, [])

        # The dim mark at the end of a blank row must not turn a foreign draft into a placeholder.
        self.reset_pane('codex')
        self.entry['agent_version'] = '0.172.0'
        run = Mock(return_value=Mock(stdout=blank_first))
        with self.assertRaises(terminal.DraftError):
            terminal.submit(self.entry, message, run)
        self.assertNotIn('paste-buffer', [call.args[0][1] for call in run.call_args_list])

    def test_live_codex_scrolled_drafts_at_width_120(self):
        ask = 'Do not run tools. Reply with only the one word {w}.'
        messages = (
            ('cjk', ask.format(w='CJKW120') + '\n' + '\n'.join(
                '漢字のテスト文です' * 6 + '漢字のテスト文' for _ in range(13))),
            ('emoji', ask.format(w='EMOJIW120') + '\n' + '\n'.join('👍' * 59 + '🎉' for _ in range(13))),
            ('accented', ask.format(w='ACCENTEDW120') + '\n' + '\n'.join(f'Café déjà vu {i}' for i in range(25))),
        )
        self.reset_pane('codex')
        self.entry['agent_version'] = '0.172.0'
        for name, message in messages:
            with self.subTest(name=name):
                screen = (FIXTURES / 'codex_0.172.0_widths' / f'scrolled-w120-{name}.ansi').read_text(encoding='utf-8')
                draft = terminal.prompt_draft(self.entry, Mock(return_value=Mock(stdout=screen)))
                self.assertTrue(draft.scrolled)
                self.assertEqual(draft.width, 117)
                self.assertTrue(terminal._long_draft('codex', draft, message))
                if name == 'cjk':
                    # The last character of the message is visible in the last captured row.
                    self.assertEqual(draft[-1][-1], '文')
                    self.assertFalse(terminal._long_draft('codex', draft, message[:-1] + '字'))

    def test_live_codex_scrolled_drafts_at_width_43(self):
        ask = 'Do not run tools. Reply with only the one word {w}.'
        messages = (
            ('cjk', ask.format(w='CJKW43') + '\n' + '\n'.join(
                '漢字のテスト文です' * 6 + '漢字のテスト文' for _ in range(13)), True),
            ('accented', ask.format(w='ACCENTEDW43') + '\n' + '\n'.join(f'Café déjà vu {i}' for i in range(25)), True),
            ('emoji', ask.format(w='EMOJIW43') + '\n' + '\n'.join('👍' * 59 + '🎉' for _ in range(13)), False),
        )
        self.reset_pane('codex')
        self.entry['agent_version'] = '0.172.0'
        for name, message, scrolled in messages:
            with self.subTest(name=name):
                fixture = FIXTURES / 'codex_0.172.0_widths' / f'scrolled-w43-{name}.ansi'
                draft = terminal.prompt_draft(self.entry, Mock(return_value=Mock(stdout=fixture.read_text('utf-8'))))
                self.assertEqual(draft.width, 40)
                self.assertFalse(draft.complete)
                # The emoji draft's exact fill leaves a blank insertion row with no footer.
                # The parser cannot prove the end of that composer from this frame.
                self.assertEqual(draft.scrolled, scrolled)
                self.assertEqual(terminal._long_draft('codex', draft, message), scrolled)
                self.assertFalse(terminal._long_draft('codex', draft, message[:-1] + '!'))

    def test_codex_composer_rows_match_the_rust_vectors(self):
        path = FIXTURES / 'codex_0.172.0_widths' / 'wrap_vectors.jsonl'
        with path.open(encoding='utf-8') as vectors:
            for index, line in enumerate(vectors, start=1):
                vector = json.loads(line)
                for width, expected in vector['rows'].items():
                    with self.subTest(vector=index, category=vector['class'], width=width):
                        self.assertEqual(codex_wrap.rows(vector['text'], int(width)), expected)

    def test_codex_refuses_enter_after_a_key_during_the_send_on_every_version(self):
        # B1358 r1: a newline typed at the wrap point draws the same rows, so no draft check can see it. Each Codex
        # version, listed for the exact wrap or not, refuses Enter after a key on the pane's window during the send.
        # An unlisted version sends no wrapped draft at all, so it sends one row (a trailing space draws nothing).
        for version in ('0.170.0', '0.172.0', '0.177.4', None):
            for typed in (True, False):
                with self.subTest(version=version, typed=typed):
                    listed = version in terminal.CODEX_EXACT_WRAP_VERSIONS
                    message = 'a foo-barbaz' if listed else self.message
                    self.reset_pane('codex', 'a foo-\n  barbaz' if listed else None)
                    self.entry['agent_version'] = version
                    activity = int(time.time()) + 1 if typed else int(time.time()) - 5

                    def run(command, **kwargs):
                        result = self.run_tmux(command, **kwargs)
                        if command[1] == 'capture-pane':
                            result.stdout += 'tether-width=13\n'
                        elif command[1] == 'list-clients':
                            result.stdout = f'{activity}\t0\t1\n'
                        return result

                    if typed:
                        with self.assertRaisesRegex(terminal.DraftUnverified, 'Someone typed'):
                            terminal.submit(self.entry, message, run)
                        self.assertEqual(self.enters, [])
                    else:
                        terminal.submit(self.entry, message, run)
                        self.assertEqual(self.enters, [0])

    def test_codex_compares_complete_drawn_rows_before_enter(self):
        for message, width, shown in (
                ('a foo-barbaz', 10, ['a foo-', 'barbaz']),
                ('a foo/barbaz', 10, ['a foo/', 'barbaz']),
                ('a foo–barbaz', 10, ['a foo–', 'barbaz']),
                ('a foo—barbaz', 10, ['a foo—', 'barbaz']),
                ('Then read /srv/var/docs/notes for more', 10, ['Then', 'read /srv/', 'var/docs/', 'notes for', 'more']),
                ('❤️' * 59, 117, ['❤️' * 58, '❤️']),
                ('👍🏽' * 59, 117, ['👍🏽' * 58, '👍🏽']),
                ('🇮🇳' * 59, 117, ['🇮🇳' * 58, '🇮🇳']),
                ('这' * 57 + '试，', 117, ['这' * 57, '试，']),
                ('ab\tcd  ', 10, ['ab cd']),
                ('abcdefghij', 10, ['abcdefghij', ''])):
            for matches in (True, False):
                with self.subTest(text=message[:20], matches=matches):
                    captured = shown if matches else [shown[0][:-1] + 'X', *shown[1:]]
                    self.reset_pane('codex', '\n'.join([captured[0], *('  ' + row if row else '' for row in captured[1:])]))
                    self.entry['agent_version'] = '0.172.0'

                    def run(command, **kwargs):
                        result = self.run_tmux(command, **kwargs)
                        if command[1] == 'capture-pane':
                            result.stdout += f'tether-width={width + 3}\n'
                        return result

                    if matches:
                        terminal.submit(self.entry, message, run)
                        self.assertEqual(self.enters, [0])
                    else:
                        with self.assertRaises(terminal.DraftUnverified):
                            terminal.submit(self.entry, message, run)
                        self.assertEqual(self.enters, [])

    def test_codex_checks_the_same_rows_after_enter(self):
        for message, rendered, retry in (
                # A newline is indistinguishable at the hyphen wrap. After an
                # exact fill it adds an insertion row and the check refuses.
                ('a foo-barbaz', 'a foo-\n  barbaz', True),
                ('abcdefghija', 'abcdefghij\n\n  a', False)):
            with self.subTest(message=message):
                initial = 'a foo-\n  barbaz' if retry else 'abcdefghij\n  a'
                self.reset_pane('codex', initial)
                self.entry['agent_version'] = '0.172.0'
                self.swallow = 1

                def run(command, **kwargs):
                    result = self.run_tmux(command, **kwargs)
                    if command[1] == 'capture-pane':
                        if len(self.enters) == 1:
                            result.stdout = self.input_screen(rendered)
                        result.stdout += 'tether-width=13\n'
                    return result

                if retry:
                    terminal.submit(self.entry, message, run)
                    self.assertEqual(len(self.enters), 2)
                else:
                    with self.assertRaises(terminal.DeliveryUncertain):
                        terminal.submit(self.entry, message, run)
                    self.assertEqual(len(self.enters), 1)

    def test_codex_wrap_requires_the_pinned_version_and_capture_width(self):
        for version, geometry, exact in (
                ('v0.172.0', 'tether-width=13\n', True),
                ('0.172.1', '', False),
                ('0.172.1', 'tether-width=13\n', False),  # B1323: the width binds the frame, not the wrap
                ('0.172.0', '', False)):
            with self.subTest(version=version, geometry=geometry):
                self.reset_pane('codex', 'a foo-\n  barbaz')
                self.entry['agent_version'] = version

                def run(command, **kwargs):
                    result = self.run_tmux(command, **kwargs)
                    if command[1] == 'capture-pane':
                        self.assertIn('tether-width=#{pane_width}', command)  # every Codex write measures the pane
                        result.stdout += geometry
                    return result

                if exact:
                    terminal.submit(self.entry, 'a foo-barbaz', run)
                    self.assertEqual(self.enters, [0])
                else:
                    with self.assertRaises(terminal.DraftUnverified):
                        terminal.submit(self.entry, 'a foo-barbaz', run)
                    self.assertEqual(self.enters, [])

    def test_codex_wrap_exception_refuses_enter(self):
        self.reset_pane('codex', 'a foo-\n  barbaz')
        self.entry['agent_version'] = '0.172.0'

        def run(command, **kwargs):
            result = self.run_tmux(command, **kwargs)
            if command[1] == 'capture-pane':
                result.stdout += 'tether-width=13\n'
            return result

        with patch.object(codex_wrap, 'rows', side_effect=ValueError('invalid range')) as wrap:
            with self.assertRaises(terminal.DraftUnverified) as refused:
                terminal.submit(self.entry, 'a foo-barbaz', run)
        wrap.assert_called_once_with('a foo-barbaz', 10)
        self.assertIsInstance(refused.exception.__cause__, ValueError)
        self.assertEqual(self.enters, [])

    def test_pending_draft_checks_whether_the_next_character_fits(self):
        for first, following, matches in (
                ('漢' * 58, '漢', True),
                ('漢' * 57, '漢' * 2, False),
                ('a' * 116, 'ab', False),
                ('a' * 117, 'a', True)):
            with self.subTest(first=first[0], length=len(first), following=following):
                draft = terminal._DraftRows([first, following], complete=True, height=2, width=117)
                self.assertEqual(terminal._pending_draft(draft, first + following), matches)

    def test_codex_short_cjk_draft_can_wrap_with_one_cell_left(self):
        self.reset_pane('codex', '漢' * 58 + '\n  漢')
        self.entry['agent_version'] = '0.172.0'

        def run(command, **kwargs):
            result = self.run_tmux(command, **kwargs)
            if command[1] == 'capture-pane':
                result.stdout += 'tether-width=120\n'
            return result

        terminal.submit(self.entry, '漢' * 59, run)
        self.assertEqual(self.enters, [0])

    def test_codex_cells_match_codex_for_mixed_scripts(self):
        for line, cells in (
                ('👨\u200d👩\u200d👧\u200d👦 🇮🇳🇺🇸 cafe\u0301', 10),
                ('🇮🇳🇺\t👍🏽 한\u200b', 7),
                ('का कि', 4),
                ('꣺ㅤﾠᅠ', 0),
                ('ᅟ', 2)):
            with self.subTest(line=line):
                self.assertEqual(terminal._codex_minimum_cells(line, 10**9), cells)
                if cells:
                    self.assertFalse(terminal._codex_draft_exceeds_rows(line, cells, 1))
                    # A single cluster occupies at most one row, even when it is wider.
                    self.assertEqual(terminal._codex_draft_exceeds_rows(line, cells - 1, 1), line != 'ᅟ')

    def test_codex_cell_bound_never_exceeds_the_real_codex_widths(self):
        for index, vector in enumerate(codex_width_vectors(), start=1):
            text = vector['text']
            with self.subTest(vector=index):
                cells = sum(terminal._codex_minimum_cells(line, 10**9) for line in text.split('\n'))
                self.assertLessEqual(cells, vector['cells'])
            for width in (43, 120):
                with self.subTest(vector=index, width=width):
                    self.assertFalse(terminal._codex_draft_exceeds_rows(text, width, vector['rows'][str(width)]))

    def test_codex_prepend_runs_do_not_prove_overflow(self):
        for prepend in ('\u0600', '\U000110BD'):
            with self.subTest(code_point=f'U+{ord(prepend):04X}'):
                self.assertFalse(terminal._codex_draft_exceeds_rows(prepend * 300 + 'x', 117, 2))

    def test_codex_cell_bound_proves_wide_text_overflow(self):
        curated = {vector['text']: vector for vector in codex_width_vectors() if vector.get('curated')}
        for text in ('漢' * 90, '👍🏽' * 70, '🇺🇸' * 70, '☺︎' * 100):
            for width in (43, 120):
                with self.subTest(cluster=text[:2], width=width):
                    self.assertTrue(terminal._codex_draft_exceeds_rows(
                        text, width, curated[text]['rows'][str(width)] - 1))
        for text in ('漢' * 90, '👍🏽' * 70, '🇺🇸' * 70, 'Café déjà vu naïve résumé ' * 12,
                     '한국어 문장입니다 ' * 30, 'क्षत्रिय ' * 40):
            with self.subTest(text=text[:30]):
                self.assertEqual(terminal._codex_minimum_cells(text, 10**9), curated[text]['cells'])

    def test_collapsed_codex_paste_uses_the_character_count_and_trims_only_the_outer_whitespace(self):
        self.reset_pane('codex', '[Pasted Content 1005 chars]')
        self.entry['agent_version'] = '0.172.0'
        append = self.receipt_log('codex')
        text = 'é' * 1001
        message = ' \t' + text + '\n '

        def run(command, **kwargs):
            if command[1] == 'send-keys':
                append(text)
            return self.run_tmux(command, **kwargs)

        terminal.submit(self.entry, message, run)
        self.assertEqual(len(self.enters), 1)

    def test_long_send_can_confirm_a_delayed_receipt_after_enter_times_out(self):
        self.reset_pane('claude', '[Pasted text #1]')
        append = self.receipt_log('claude')
        message = 'b' * 1200

        def run(command, **kwargs):
            result = self.run_tmux(command, **kwargs)
            if command[1] == 'send-keys':
                raise subprocess.TimeoutExpired(command, 5)
            return result

        def advance(seconds):
            self.clock.sleep(seconds)
            if self.clock.now == .05:
                append(message)

        with own_time(terminal, sleep=advance):
            terminal.submit(self.entry, message, run)
        self.assertEqual(self.enters, [0])
        self.assertAlmostEqual(self.clock.now, .05)

    def test_long_send_cannot_paste_over_an_existing_draft(self):
        for agent, version, draft in (('claude', '2.1.336', '[Pasted text #1]'),
                                      ('codex', '0.172.0', 'Someone else’s draft')):
            with self.subTest(agent=agent):
                self.reset_pane(agent)
                self.entry['agent_version'] = version

                def run(command, **kwargs):
                    if command[1] == 'capture-pane':
                        return Mock(stdout=self.input_screen(draft))
                    return self.run_tmux(command, **kwargs)

                with self.assertRaises(terminal.DraftError):
                    terminal.submit(self.entry, 'a' * 1200, run)
                self.assertNotIn('paste-buffer', self.commands)
                self.assertEqual(self.enters, [])

    def test_identical_stash_needs_a_transcript_record_before_reporting_success(self):
        for received in (False, True):
            with self.subTest(received=received):
                self.reset_pane('claude')
                self.swallow = 1  # After Enter the input box still shows the outgoing text.
                append = self.receipt_log('claude')

                def run(command, **kwargs):
                    if command[1] == 'send-keys' and received:
                        append(self.message)
                    return self.run_tmux(command, **kwargs)

                if received:
                    terminal.submit(self.entry, self.message, run, expected_restore=self.message)
                else:
                    with self.assertRaises(terminal.DeliveryUncertain):
                        terminal.submit(self.entry, self.message, run, expected_restore=self.message)
                self.assertEqual(len(self.enters), 1)

    def test_a_slow_claude_with_a_stash_gets_no_second_enter(self):
        # B1049: a second Enter reached Claude after it had restored the stash, so it submitted the person's own draft.
        # Live Claude 2.1.358 clears the box 0.3 to 0.6 s after Enter and writes its record 4.5 to 6.2 s after: the
        # send must not wait for the record.
        for delay in (.6, 2.5):
            with self.subTest(delay=delay):
                self.reset_pane('claude')
                self.enter_delay = delay
                self.receipt_log('claude')
                terminal.submit(self.entry, self.message, self.run_tmux, expected_restore='my own half-written question')
                self.assertEqual(len(self.enters), 1)
                self.assertLess(self.clock.now - self.enters[0], delay + .3)

    def test_a_stash_gets_no_second_enter_however_slow_claude_is(self):
        # B1690: the box cannot tell an ignored Enter from a slow Claude. The footer also shows a stash that this send
        # did not make: Tether was killed after Ctrl+S, or the person pressed it.
        label = '  ⏸ manual mode on · ? for shortcuts            draft stashed'
        wrapped = '  ⏸ manual mode\n   · draft\n     stashed'  # Under 20 columns (B1778).
        for stash, footer in (('my own half-written question', ''), (None, label), (None, wrapped)):
            for received in (True, False):
                with self.subTest(stash=stash, received=received):
                    self.reset_pane('claude')
                    self.stash_label = footer
                    self.swallow = 1
                    append = self.receipt_log('claude')

                    def run(command, **kwargs):
                        if command[1] == 'send-keys' and received:
                            append(self.message)
                        return self.run_tmux(command, **kwargs)

                    if received:
                        self.assertEqual(terminal.submit(self.entry, self.message, run, expected_restore=stash),
                                         'submitted')
                    else:
                        with self.assertRaises(terminal.DeliveryUncertain):
                            terminal.submit(self.entry, self.message, run, expected_restore=stash)
                    self.assertEqual(len(self.enters), 1)

    def test_a_stash_that_came_back_proves_the_submit_without_a_record(self):
        # B1732: the record waits for the prompt hooks and can miss the send budget. The footer changes at once.
        # B1771: Claude's "draft restored" notice can wait behind another notice, so only the gone label counts.
        waits = '  ⏸ manual mode on                      draft stashed'
        notice = '  ⏸ manual mode on         ctrl+y to paste deleted text'
        restored = '  ⏸ manual mode on                      draft restored'
        both = '  ⏸ manual mode on     draft stashed · draft restored'
        theirs = 'my own half-written question'
        menu = '    /model    Set the AI model for Claude Code'  # A "/" or "@" menu replaces the footer.
        wrapped = '  ⏸ manual mode\n   · draft\n     stashed'  # Under 20 columns.
        # paste: the footer from the paste on, when it differs from the one over the empty box.
        for before, after, box, typed, paste, delivered in (
                (waits, notice, theirs, False, None, True), (waits, restored, theirs, False, None, True),
                (waits, waits, theirs, False, None, False), (waits, both, theirs, False, None, False),
                (waits, '', theirs, False, None, False), (waits, notice, None, False, None, False),
                (waits, menu, theirs, False, None, False), (waits, wrapped, theirs, False, None, False),
                ('', restored, theirs, False, None, False), (restored, restored, theirs, False, '', False),
                ('', waits, theirs, False, waits, False), (waits, notice, theirs, True, None, False),
                # B1778: an "@" menu row that ends in "stashed" is no label; Enter only completes the file name.
                ('', '  ⏸ manual mode on · ? for shortcuts', 'check @dir/stashed', False, '    + dir/stashed', False)):
            with self.subTest(before=before, after=after, box=box, typed=typed):
                self.reset_pane('claude')
                self.stash_label = before
                self.swallow = 1  # The box keeps text in it, as after Claude restores the stash.
                self.receipt_log('claude')

                def run(command, **kwargs):
                    if paste is not None and command[1] == 'paste-buffer':
                        self.stash_label = paste
                    if command[1] == 'send-keys':
                        self.stash_label = after
                        if box:
                            self.rendered_draft = box
                    return self.run_tmux(command, **kwargs)

                with patch.object(terminal, '_typed_in_pane',
                                  side_effect=lambda *a, **k: typed and bool(self.enters)):
                    if delivered:
                        self.assertIsNone(terminal.submit(self.entry, self.message, run))
                    else:
                        with self.assertRaises(terminal.DeliveryUncertain):
                            terminal.submit(self.entry, self.message, run)
                if waits in (before, paste):
                    self.assertEqual(len(self.enters), 1)

    def test_a_stash_send_reports_a_message_that_claude_queued(self):
        self.reset_pane('claude')
        self.swallow = 1
        self.receipt_log('claude')

        def run(command, **kwargs):
            if command[1] == 'send-keys':
                stamp = datetime.fromtimestamp(terminal.time.time() + .01, timezone.utc).isoformat()
                record = {'type': 'queue-operation', 'operation': 'enqueue', 'timestamp': stamp,
                          'sessionId': self.entry['thread'], 'content': self.message}
                with open(self.entry['transcript'], 'a') as stream:
                    stream.write(json.dumps(record) + '\n')
            return self.run_tmux(command, **kwargs)

        self.assertEqual(terminal.submit(self.entry, self.message, run, expected_restore='my question'), 'queued')

    def test_an_ignored_enter_is_retried_without_a_stash(self):
        self.reset_pane('claude')
        self.swallow = 1
        self.receipt_log('claude')
        terminal.submit(self.entry, self.message, self.run_tmux)
        self.assertEqual(len(self.enters), 2)

    def test_live_codex_blank_rows_and_soft_and_hard_wrap_send(self):
        for name, message in (('blank', 'START  double   triple\n\n  indent END'),
                              ('soft', 'Word ' * 20 + 'END'),
                              ('hard', 'A' * 90 + 'END')):
            with self.subTest(name=name):
                fixture = (FIXTURES / 'codex_0.172.0_full_draft' / f'{name}.ansi').read_text()
                self.reset_pane('codex')

                def run(command, **kwargs):
                    if command[1] == 'capture-pane' and self.pasted != float('inf') and not self.enters:
                        return Mock(stdout=fixture + ('tether-width=80\n' if name != 'blank' else ''))
                    return self.run_tmux(command, **kwargs)

                if name != 'blank':
                    self.entry['agent_version'] = '0.172.0'
                terminal.submit(self.entry, message, run)
                self.assertEqual(self.enters, [0])

    def replay_codex_review_pointer(self, screen, width):
        def run(command, **kwargs):
            if command[1] == 'capture-pane' and self.pasted != float('inf') and not self.enters:
                geometry = f'tether-width={width + 3}\n' if command[-1] == 'tether-width=#{pane_width}' else ''
                return Mock(stdout=screen + geometry)
            return self.run_tmux(command, **kwargs)

        return run

    def test_live_codex_0_170_review_pointer_drafts_send_once(self):
        fixtures = json.loads((CODEX_REVIEW_POINTER_CAPTURES / 'messages.json').read_text())
        for name, case in fixtures.items():
            with self.subTest(name=name):
                self.reset_pane('codex')
                self.entry['agent_version'] = '0.170.0'
                screen = (CODEX_REVIEW_POINTER_CAPTURES / f'{name}.ansi').read_text()
                terminal.submit(self.entry, case['message'], self.replay_codex_review_pointer(screen, case['width']))
                self.assertEqual(self.enters, [0])

    def test_live_codex_0_170_review_pointer_refuses_incomplete_drafts(self):
        case = json.loads((CODEX_REVIEW_POINTER_CAPTURES / 'messages.json').read_text())['live_120']
        screen = (CODEX_REVIEW_POINTER_CAPTURES / 'live_120.ansi').read_text()
        for name, capture, message in (
                ('missing last row', screen.replace(f"  {case['rows'][-1]}\n", '', 1), case['message']),
                ('truncated second row', screen.replace(case['rows'][1], 'files/9c097a99', 1), case['message']),
                ('extra character', screen, case['message'] + '!')):
            with self.subTest(name=name):
                self.reset_pane('codex')
                self.entry['agent_version'] = '0.170.0'
                with self.assertRaises(terminal.DraftUnverified):
                    terminal.submit(self.entry, message, self.replay_codex_review_pointer(capture, case['width']))
                self.assertEqual(self.enters, [])

    def test_live_codex_review_pointer_refuses_when_version_is_unmodeled(self):
        case = json.loads((CODEX_REVIEW_POINTER_CAPTURES / 'messages.json').read_text())['live_120']
        screen = (CODEX_REVIEW_POINTER_CAPTURES / 'live_120.ansi').read_text()
        for version in ('0.169.0', None):
            with self.subTest(version=version):
                self.reset_pane('codex')
                self.entry['agent_version'] = version
                with self.assertRaises(terminal.DraftUnverified):
                    terminal.submit(self.entry, case['message'], self.replay_codex_review_pointer(screen, case['width']))
                self.assertEqual(self.enters, [])

    def test_live_codex_0_170_review_pointer_draft_rows_and_geometry(self):
        fixtures = json.loads((CODEX_REVIEW_POINTER_CAPTURES / 'messages.json').read_text())
        for name, case in fixtures.items():
            with self.subTest(name=name):
                self.reset_pane('codex')
                self.entry['agent_version'] = '0.170.0'
                screen = (CODEX_REVIEW_POINTER_CAPTURES / f'{name}.ansi').read_text()
                width = case['width']
                run = Mock(return_value=Mock(stdout=screen + f'tether-width={width + 3}\n'))
                draft = terminal.prompt_draft(self.entry, run)
                self.assertEqual(run.call_args.args[0][-1], 'tether-width=#{pane_width}')
                self.assertEqual(draft, case['rows'])
                self.assertIs(draft.exact_codex_wrap, True)
                self.assertEqual(draft.width, width)

    def test_replayed_newline_only_matches_when_the_wrap_is_provable(self):
        for name, message, explicit in (
                ('hard', 'A' * 90 + 'END', 'A' * 77 + '\n' + 'A' * 13 + 'END'),
                ('soft', 'Word ' * 20 + 'END', ' '.join(['Word'] * 15) + '\n' + 'Word ' * 5 + 'END')):
            fixture = (FIXTURES / 'codex_0.172.0_full_draft' / f'{name}.ansi').read_text()
            for width in (None, 80, 82):
                for after in (0, 1):
                    with self.subTest(name=name, width=width, after=after):
                        self.reset_pane('codex')
                        self.entry['agent_version'] = '0.172.0'
                        self.swallow = after
                        # Explicitly typing the newline makes the same two visible rows as in this capture.
                        expected_rows = explicit.split('\n')
                        screen = fixture + (f'tether-width={width}\n' if width else '')
                        self.assertEqual(terminal.prompt_draft(self.entry, Mock(return_value=Mock(stdout=screen))),
                                         expected_rows)

                        def run(command, **kwargs):
                            if (command[1] == 'capture-pane' and self.pasted != float('inf')
                                    and len(self.enters) == after):
                                return Mock(stdout=screen)
                            return self.run_tmux(command, **kwargs)

                        if after:
                            # The first Enter sees the original draft on one row. The replay replaces it afterward.
                            self.rendered_draft = message
                        if width == 80:
                            terminal.submit(self.entry, message, run)
                            self.assertEqual(len(self.enters), after + 1)
                        else:
                            error = terminal.DeliveryUncertain if after else terminal.DraftUnverified
                            try:
                                with self.assertRaises(error):
                                    terminal.submit(self.entry, message, run)
                            finally:
                                self.assertEqual(len(self.enters), after)

    def test_claude_draft_width_rejects_a_soft_wrap_where_the_word_fits(self):
        for word in ('under', '猫猫猫'):
            self.reset_pane('claude')
            first = 'A' * 33
            self.rendered_draft = f'{first}\n  {word}'
            border = '─' * 44  # Claude's 40-cell input can fit the space and either word.

            def run(command, **kwargs):
                result = self.run_tmux(command, **kwargs)
                if command[1] == 'capture-pane':
                    result.stdout = result.stdout.replace('──────', border)
                return result

            with self.subTest(word=word), self.assertRaises(terminal.DraftUnverified):
                terminal.submit(self.entry, f'{first} {word}', run)
            self.assertEqual(self.enters, [])

    def test_claude_hard_wrap_requires_a_full_row_when_width_is_known(self):
        for width, first, second, matches in ((80, 'A' * 76, 'BCD', True),
                                               (80, 'A' * 75, 'BCD', False),
                                               (90, 'X' * 86, 'YZ', True),
                                               (90, 'X' * 85, 'YZ', False)):
            with self.subTest(width=width, first=first):
                self.reset_pane('claude')

                def run(command, **kwargs):
                    if command[1] == 'capture-pane' and self.pasted != float('inf') and not self.enters:
                        return Mock(stdout=f'{"─" * width}\n❯ {first}\n  {second}\n{"─" * width}\n')
                    return self.run_tmux(command, **kwargs)

                if matches:
                    terminal.submit(self.entry, first + second, run)
                else:
                    with self.assertRaisesRegex(RuntimeError, 'could not verify the full draft'):
                        terminal.submit(self.entry, first + second, run)
                self.assertEqual(self.enters, [0] if matches else [])

    def test_codex_hard_wrap_uses_width_from_the_same_capture(self):
        for length in (76, 77):
            with self.subTest(length=length):
                self.reset_pane('codex', 'A' * length + '\n  Continued')
                self.entry['agent_version'] = '0.172.0'

                def run(command, **kwargs):
                    result = self.run_tmux(command, **kwargs)
                    if command[1] == 'capture-pane':
                        self.assertEqual(command[-1], 'tether-width=#{pane_width}')
                        result.stdout += 'tether-width=80\n'
                    return result

                message = 'A' * length + 'Continued'
                if length == 77:
                    terminal.submit(self.entry, message, run)
                else:
                    with self.assertRaises(terminal.DraftUnverified):
                        terminal.submit(self.entry, message, run)
                self.assertEqual(self.enters, [0] if length == 77 else [])

    def test_capture_shows_the_whole_codex_draft_including_blank_rows(self):
        blank = (FIXTURES / 'codex_0.172.0_full_draft' / 'blank.ansi').read_text()
        entry = {'agent': 'codex', 'id': '%45'}
        self.assertEqual(terminal.prompt_draft(entry, Mock(return_value=Mock(stdout=blank))),
                         ['START  double   triple', '', '  indent END'])

    def test_codex_review_pointer_draft_matches_the_complete_message(self):
        screen = (CODEX_MODEL_CAPTURES / 'review_pointer_draft_120.ansi').read_text()
        entry = {'agent': 'codex', 'id': '%45', 'agent_version': '0.172.0'}
        run = Mock(return_value=Mock(stdout=screen + 'tether-width=120\n'))
        message = ('[Tether review request] Review id: 3a0b6a74. Read the full text in '
                   '/srv/tet1/.cache/mobile-tmux/prompt-files/2d34140621ca4f68865a1f7a63916b64.txt'
                   '\n\n[Tether id 9058548ccb13b52a]')

        draft = terminal.prompt_draft(entry, run)

        self.assertTrue(draft.complete)
        self.assertTrue(terminal._pending_draft(draft, message))
        self.assertFalse(terminal._pending_draft(draft, message.replace('/tet1/', '/tet2/')))

    def test_scrolled_codex_composer_cannot_prove_a_match_even_for_its_visible_suffix(self):
        scrolled = (FIXTURES / 'codex_0.172.0_full_draft' / 'scroll.ansi').read_text()
        for start, screen in ((0, scrolled.replace('\x1b[1m›\x1b[0m', '›')), (30, scrolled),
                              (30, scrolled + '\n  ? for shortcuts\n')):
            with self.subTest(start=start, screen=screen[-25:]):
                self.reset_pane('codex')
                message = '\n'.join(f'r{i:02d}' for i in range(start, 55))

                def run(command, **kwargs):
                    if command[1] == 'capture-pane' and self.pasted != float('inf'):
                        return Mock(stdout=screen)
                    return self.run_tmux(command, **kwargs)

                try:
                    with self.assertRaisesRegex(RuntimeError, 'could not verify the full draft'):
                        terminal.submit(self.entry, message, run)
                finally:
                    self.assertEqual(self.enters, [])

    def test_codex_hidden_row_indicator_refuses_even_with_a_footer(self):
        for arrow in ('↑', '↓'):
            with self.subTest(arrow=arrow):
                self.reset_pane('codex')
                message = f'Show this text   {arrow}'
                screen = f'\x1b[1m›\x1b[0m Show this text   \x1b[2m{arrow}\x1b[0m\n\n  \x1b[1m?\x1b[0m for shortcuts\n'

                def run(command, **kwargs):
                    if command[1] == 'capture-pane' and self.pasted != float('inf'):
                        return Mock(stdout=screen)
                    return self.run_tmux(command, **kwargs)

                with self.assertRaises(terminal.DraftUnverified):
                    terminal.submit(self.entry, message, run)
                self.assertEqual(self.enters, [])

    def test_unmatched_or_unbound_placeholders_refuse_enter(self):
        codex_message = 'aé🙂e\u0301' * 250 + '\nxyz\t!'
        claude_message = '\n'.join(f'Check item {i}' for i in range(21))
        for agent, message, placeholder in (
                ('codex', codex_message, '[Pasted Content 1255 chars]'),
                ('codex', codex_message, '[Pasted Content 2506 chars]'),
                ('claude', claude_message, '[Pasted text #2 +21 lines]'),
                ('claude', claude_message, '[Pasted text #2 +19 lines]'),
                ('claude', claude_message, '[Pasted text #2 +20 lines] extra text'),
                ('claude', 'Long text ' * 120, '[Pasted text #2 +0 lines]'),
                ('claude', 'Read the image', '[Image #14]')):
            with self.subTest(agent=agent, placeholder=placeholder):
                self.reset_pane(agent, placeholder)
                with self.assertRaises(terminal.DraftUnverified):
                    terminal.submit(self.entry, message, self.run_tmux)
                self.assertEqual(self.enters, [])

    def test_exact_short_and_multiline_text_can_be_submitted(self):
        for agent, message in (('claude', 'Hi'), ('codex', 'Hi'),
                               ('claude', 'Hi\n\nPlease summarize the current work.'),
                               ('codex', 'Hi\n\nPlease summarize the current work.'),
                               ('codex', 'Check\nthis\n\nPlease summarize the current work.')):
            with self.subTest(agent=agent, message=message), patch.object(self, 'message', message):
                self.reset_pane(agent)
                terminal.submit(self.entry, message, self.run_tmux)
                self.assertEqual(self.enters, [0])

    def test_first_paragraph_only_refuses_enter_without_codex_blank_line(self):
        for agent, message in (('codex', 'Hi\nPlease summarize the current work.'),
                               ('claude', 'Hi\n\nPlease summarize the current work.')):
            with self.subTest(agent=agent):
                self.reset_pane(agent, 'Hi')
                with self.assertRaises(terminal.DraftUnverified):
                    terminal.submit(self.entry, message, self.run_tmux)
                self.assertEqual(self.enters, [])

    def test_codex_missing_input_box_after_paste_refuses_enter(self):
        self.entry = {'id': '%45', 'agent': 'codex'}
        self.assert_refuses_unverified_input('redrawing', 'Cannot find the Codex input box on screen. '
                                             'Open the pane in Terminals to see what it shows.',
                                             note=' Tether has not checked how this Codex version draws a long message.')

    def assert_delivery_unconfirmed(self, run):
        with self.assertRaisesRegex(RuntimeError, 'Tether pressed Enter but could not read the tab afterward, '
                                    'so delivery is unconfirmed. Check the tab before you retry\\.') as caught:
            terminal.submit(self.entry, self.message, run)
        self.assertIs(type(caught.exception), terminal.DeliveryUncertain)
        self.assertNotIsInstance(caught.exception, terminal.DraftError)
        self.assertEqual(self.enters, [0])

    def test_unreadable_screen_after_enter_leaves_delivery_unconfirmed(self):
        def run(command, **kwargs):
            if command[1] == 'capture-pane' and self.enters:
                return Mock(stdout='redrawing')
            return self.run_tmux(command, **kwargs)

        for agent, message in (('claude', 'Reply OK'), ('codex', 'Reply OK'), ('claude', '/model')):
            with self.subTest(agent=agent, message=message), patch.object(self, 'message', message):
                self.reset_pane(agent)
                self.assert_delivery_unconfirmed(run)
                self.assertAlmostEqual(self.clock.now, .3)

    def test_an_unread_box_after_enter_records_no_proof(self):
        # B1072: a box that could not be read is not an empty box, so it cannot restart a saved review.
        def run(command, **kwargs):
            if command[1] == 'capture-pane' and self.enters:
                return Mock(stdout='redrawing')
            return self.run_tmux(command, **kwargs)

        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                self.reset_pane(agent)
                proof = {}
                with self.assertRaises(terminal.DeliveryUncertain):
                    terminal.submit(self.entry, self.message, run, proof=proof)
                self.assertEqual(proof, {})

    def test_unverified_input_during_retry_window_leaves_delivery_unconfirmed(self):
        self.swallow = 1

        def run(command, **kwargs):
            if command[1] == 'capture-pane' and self.clock.now >= .35:
                return Mock(stdout='redrawing')
            return self.run_tmux(command, **kwargs)

        self.assert_delivery_unconfirmed(run)
        self.assertAlmostEqual(self.clock.now, .5)

    def test_failed_capture_after_enter_leaves_delivery_unconfirmed(self):
        for error in (OSError('tmux read failed'), subprocess.TimeoutExpired('capture-pane', 5)):
            def run(command, **kwargs):
                if command[1] == 'capture-pane' and self.enters:
                    raise error
                return self.run_tmux(command, **kwargs)

            with self.subTest(error=error):
                self.reset_pane('codex')
                self.assert_delivery_unconfirmed(run)

    def test_slash_command_that_opens_a_picker_is_sent(self):
        codex_resume = ('  Resume a previous session\n\n'
                        '› 1. First session\n  2. Second session\n\n'
                        '  enter select · esc back\n')
        for agent, message, picker in (
                ('claude', '/resume', (FIXTURES / 'claude_dialog_resume.ansi').read_text()),
                ('codex', '/resume', codex_resume),
                ('claude', '/model', (FIXTURES / 'claude_2.1.332_model_picker/tall_120x40.txt').read_text()),
                ('claude', '/model', (FIXTURES / 'claude_2.1.332_model_picker/short_80x24_step0.txt').read_text()),
                ('codex', '/model', (FIXTURES / 'codex_0.170.0_menus/model-wide.ansi').read_text())):

            def run(command, **kwargs):
                if command[1] == 'capture-pane' and self.enters:
                    return Mock(stdout=picker)
                return self.run_tmux(command, **kwargs)

            with self.subTest(agent=agent, message=message), patch.object(self, 'message', message):
                self.reset_pane(agent)
                self.assertIsNone(terminal.submit(self.entry, self.message, run))
                self.assertEqual(self.enters, [0])
                self.assertEqual(self.clock.now, 0)

    def test_picker_after_plain_message_leaves_delivery_unconfirmed(self):
        picker = (FIXTURES / 'claude_2.1.332_model_picker' / 'tall_120x40.txt').read_text()

        def run(command, **kwargs):
            if command[1] == 'capture-pane' and self.enters and self.clock.now == self.enters[-1]:
                return Mock(stdout=picker)
            return self.run_tmux(command, **kwargs)

        self.assert_delivery_unconfirmed(run)

    def test_picker_for_a_different_slash_command_leaves_delivery_unconfirmed(self):
        for agent, fixture in (
                ('claude', 'claude_2.1.332_model_picker/tall_120x40.txt'),
                ('codex', 'codex_0.170.0_menus/model-wide.ansi')):
            picker = (FIXTURES / fixture).read_text()

            def run(command, **kwargs):
                if command[1] == 'capture-pane' and self.enters:
                    return Mock(stdout=picker)
                return self.run_tmux(command, **kwargs)

            for message in ('/rename my-chat', '/resume'):
                with self.subTest(agent=agent, message=message), patch.object(self, 'message', message):
                    self.reset_pane(agent)
                    self.assert_delivery_unconfirmed(run)

    def test_unsafe_screen_after_either_enter_is_unconfirmed(self):
        failures = (
            RuntimeError('Respond to the pending approval before sending a message.'),
            terminal.PaneTooSmall(terminal.SIZE_HELP),
            ['A different draft'],
            ['[Pasted text #1 +3 lines]'],
            ['[Image #2]'],
        )
        for agent in ('claude', 'codex'):
            for after in (1, 2):
                for failure in failures:
                    with self.subTest(agent=agent, after=after, failure=failure):
                        self.reset_pane(agent)
                        self.swallow = after - 1

                        def read(*_, **_options):
                            if len(self.enters) == after:
                                if isinstance(failure, Exception):
                                    raise failure
                                return failure
                            return [self.message] if self.pasted == 0 else []

                        with patch.object(terminal, 'prompt_draft', side_effect=read):
                            try:
                                with self.assertRaises(terminal.DeliveryUncertain):
                                    terminal.submit(self.entry, self.message, self.run_tmux)
                            finally:
                                self.assertEqual(len(self.enters), after)

    def test_enter_timeout_is_unconfirmed_on_either_attempt(self):
        for after in (1, 2):
            with self.subTest(after=after):
                self.reset_pane('codex')
                self.swallow = after - 1

                def run(command, **kwargs):
                    result = self.run_tmux(command, **kwargs)
                    if command[1] == 'send-keys' and len(self.enters) == after:
                        raise subprocess.TimeoutExpired(command, 5)
                    return result

                try:
                    with self.assertRaises(terminal.DeliveryUncertain):
                        terminal.submit(self.entry, self.message, run)
                finally:
                    self.assertEqual(len(self.enters), after)

    def test_retry_read_error_cannot_be_hidden_by_a_later_read(self):
        for failure in (terminal.DraftUnverified(), terminal.DraftError('Unsent draft')):
            with self.subTest(failure=failure):
                self.reset_pane('codex')
                self.swallow = 1
                failed = False

                def read(*_, **_options):
                    nonlocal failed
                    if self.clock.now >= .35 and not failed:
                        failed = True
                        raise failure
                    return [self.message] if self.pasted == 0 and len(self.enters) < 2 else []

                with patch.object(terminal, 'prompt_draft', side_effect=read):
                    self.assert_delivery_unconfirmed(self.run_tmux)

    def test_each_enter_uses_a_strict_read_under_the_hold(self):
        self.swallow = 1
        events = []
        held = False

        @contextmanager
        def hold():
            nonlocal held
            held = True
            try:
                yield
            finally:
                held = False

        def run(command, **kwargs):
            if command[1] in ('capture-pane', 'send-keys'):
                events.append((command[1], held))
            return self.run_tmux(command, **kwargs)

        terminal.submit(self.entry, self.message, run, hold=hold)
        attempts = [events[i - 1:i + 1] for i, event in enumerate(events) if event[0] == 'send-keys']
        self.assertEqual(attempts, [[('capture-pane', True), ('send-keys', True)]] * 2)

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
        # B1071: a review restart follows only this proof.
        self.assertEqual(self.submit_proof(), {'delivered': True})
        self.reset_pane('claude')
        self.paste_delay, self.enter_delay = .13, .44
        self.assertEqual(self.submit_proof(), {'delivered': True})  # seen late, cleared in the retry window

    def test_paste_that_never_shows_is_refused_without_proof(self):
        self.reset_pane('codex')
        self.paste_delay = 100  # the box reads empty before and after Enter
        proof = {}
        with self.assertRaises(terminal.DraftUnverified):
            terminal.submit(self.entry, self.message, self.run_tmux, proof=proof)
        self.assertEqual(proof, {})
        self.assertEqual(self.enters, [])

    def test_unseen_paste_cannot_prove_delivery_with_a_retry(self):
        self.paste_delay, self.swallow = terminal.PASTE_BUDGET + .1, 1
        proof = {}
        with self.assertRaises(terminal.DraftUnverified):
            terminal.submit(self.entry, self.message, self.run_tmux, proof=proof)
        self.assertEqual(proof, {})
        self.assertEqual(self.enters, [])

    def test_swallowed_enters_keep_the_four_attempt_limit_and_budget(self):
        self.swallow = 4
        with self.assertRaises(terminal.DeliveryUncertain):
            terminal.submit(self.entry, self.message, self.run_tmux)
        self.assertEqual(self.enters, [0, .5, 1.0, 1.5])
        self.assertEqual(self.verify.call_count, 5)  # Before paste, then before all four Enters.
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

        with self.assertRaises(terminal.DraftUnverified) as caught:
            terminal.submit(self.entry, self.message, run)
        self.assertIn('pending approval', str(caught.exception.__cause__))
        self.assertFalse(self.enters)

    def test_unreadable_pane_after_paste_uses_the_draft_preserving_error(self):
        problem = terminal.PaneTooSmall(terminal.SIZE_HELP)
        with patch.object(terminal, 'prompt_draft', side_effect=([], problem)):
            with self.assertRaises(terminal.DraftUnverified) as caught:
                terminal.submit(self.entry, self.message, self.run_tmux)
        self.assertIs(caught.exception.__cause__, problem)
        self.assertIn('paste-buffer', self.commands)
        self.assertFalse(self.enters)


class SafeDialogChoiceTests(unittest.TestCase):
    def test_rate_nudge_takes_only_keep_current_model(self):
        # B1214: option 3 would write the user's Codex config, and option 1 would switch the model.
        frame = (Path(__file__).with_name('fixtures') / 'codex_0.172.0_rate_nudge/nudge_120.ansi').read_text()
        entry = {'agent': 'codex', 'id': '%2'}
        menu = terminal.verified_numbered_menu(entry, frame, dialog='rate-nudge')
        self.assertIsNotNone(menu)
        self.assertIsNone(terminal.verified_numbered_menu(entry, frame, dialog='app-signin'))
        self.assertIsNone(terminal.verified_numbered_menu({'agent': 'claude', 'id': '%2'}, frame, dialog='rate-nudge'))
        self.assertEqual(terminal.DIALOGS['rate-nudge'], (2, 'Keep current model'))
        revision = terminal.menu_digest(menu)
        run = Mock()
        for choice, label in ((1, 'Switch to gpt-6-luna'), (3, 'Keep current model (never show again)'),
                              (2, 'Back'), (3, 'Keep current model')):
            with self.subTest(choice=choice, label=label), self.assertRaisesRegex(ValueError, 'safe option'):
                terminal.menu_choose(entry, choice, label=label, revision=revision, run=run, dialog='rate-nudge')
        with self.assertRaisesRegex(ValueError, 'safe option'):
            terminal.menu_choose(entry, 2, label='Keep current model', revision=None, run=run, dialog='rate-nudge')
        run.assert_not_called()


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


class KeyRouteTests(unittest.TestCase):
    retry_frame = frame('recently_blocked', 'ansi').replace(
        'No recent blocks. Commands auto mode blocks will appear here.',
        'Commands auto mode recently blocked. Approving adds no rule.\n\n   ❯ 1. ✘ Pending command').replace(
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
        if body['key'] == 'Escape':
            body.setdefault('escape', 'key')  # B911: pages mark an intended Escape key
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
                self.capture.reset_mock()
                self.entry['agent'] = agent
                if agent == 'antigravity':
                    code, payload = self.request()
                    self.assertEqual(code, 409)
                    self.assertIn('Tether cannot read this Antigravity screen', payload['error'])
                    self.capture.assert_called_once_with(self.entry, ANY, styled=True)
                else:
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

    def test_antigravity_panels_only_send_offered_keys(self):
        self.entry['agent'] = 'antigravity'
        fixtures = FIXTURES / 'antigravity_1.5.25_panels'
        denied = {'error': 'This Antigravity panel does not offer that key. Open the terminal to use it.'}
        for name, allowed, refused in (
            ('help_49', ('Escape', 'Up', 'Down', 'Left', 'Right', 'Tab'), 'Enter'),
            ('help_120', ('Escape',), 'Enter'),
            ('usage_49', ('Escape', 'Up', 'Down'), 'Left'),
            ('usage_120', ('Escape',), 'Left'),
        ):
            for suffix in ('txt', 'ansi'):
                self.capture.return_value = (fixtures / f'{name}.{suffix}').read_text()
                for key in (*allowed, refused):
                    with self.subTest(fixture=name, suffix=suffix, key=key):
                        self.run.reset_mock()
                        result = self.request(key=key)
                        keys = [call.args[0] for call in self.run.call_args_list]
                        if key == refused:
                            self.assertEqual((result, keys), ((409, denied), []))
                        else:
                            self.assertEqual((result, keys), ((200, {'accepted': True}),
                                                             [[paths.TMUX, 'send-keys', '-t', '%12', key]]))

    def test_antigravity_panel_accepts_another_model_status(self):
        """The status row is shape, not one model: another model and effort, right-aligned to the same column."""
        self.entry['agent'] = 'antigravity'
        screen = (FIXTURES / 'antigravity_1.5.25_panels' / 'help_49.txt').read_text()
        old = 'Gemini 4 Hydrogen · high'
        row = next(line for line in screen.splitlines() if line.rstrip().endswith(old)).rstrip()
        new = 'Gemini 5 Flash · low'
        self.capture.return_value = screen.replace(row, ' ' * (len(row) - len(new)) + new)
        self.run.reset_mock()
        self.assertEqual(self.request(key='Escape'), (200, {'accepted': True}))
        self.assertEqual([call.args[0] for call in self.run.call_args_list],
                         [[paths.TMUX, 'send-keys', '-t', '%12', 'Escape']])

    def test_antigravity_panel_requires_complete_layout(self):
        self.entry['agent'] = 'antigravity'
        fixtures = FIXTURES / 'antigravity_1.5.25_panels'
        screen = (fixtures / 'help_49.txt').read_text()
        usage = (fixtures / 'usage_120.txt').read_text()
        header = ' general    commands    shortcuts'
        before_header = screen.split(header, 1)[0]
        for name, frame in (
            ('header separated from composer', screen.replace(header, '\n' + header)),
            ('header embedded in a longer row', screen.replace(header, header + ' for this project')),
            ('clipped just after header', before_header + ' ' + header),
            ('footer clipped', screen.replace('  esc Close', '')),
            ('usage separator missing inside a row', usage.replace('Bottom · ctrl+home', 'Bottom ctrl+home')),
            ('status missing', screen.replace('                         Gemini 4 Hydrogen · high', '')),
            ('status misaligned', screen.replace('                         Gemini', '  Gemini')),
            ('another row under the status', screen.rstrip() + '\nUnrelated text'),
        ):
            with self.subTest(frame=name):
                self.capture.return_value = frame
                self.run.reset_mock()
                status, payload = self.request(key='Escape')
                self.assertEqual((status, self.run.call_count), (409, 0))
                self.assertIn('Tether cannot read this Antigravity screen', payload['error'])


class AntigravityTrustKeyTests(unittest.TestCase):
    fixtures = FIXTURES / 'antigravity_1.5.25_trust'
    working_fixtures = FIXTURES / 'antigravity_1.5.22_working'
    entry = {'id': '%811', 'agent': 'antigravity', 'owner_pid': 811, 'writable': True}
    tool_approval = working_fixtures / 'approval_command.ansi'

    @staticmethod
    def require_escape(entry, run):
        terminal.require_antigravity_key_screen(entry, 'Escape', run)

    def test_guards_report_full_trust_cards_on_trust_captures(self):
        for width in (120, 50, 36):
            for suffix in ('txt', 'ansi'):
                for guard in (self.require_escape, terminal.require_antigravity_type_screen):
                    with self.subTest(width=width, suffix=suffix, guard=guard.__name__):
                        screen = (self.fixtures / f'trust_{width}.{suffix}').read_text()
                        run = Mock(return_value=SimpleNamespace(stdout=screen))
                        with self.assertRaisesRegex(terminal.ScreenPromptChanged, 'Answer with Yes or No in the chat'):
                            guard(self.entry, run)
                        run.assert_called_once_with([paths.TMUX, 'capture-pane', '-e', '-p', '-t', self.entry['id']],
                                                    check=True, capture_output=True, text=True, timeout=5)

    def test_guards_refuse_every_contiguous_trust_window(self):
        fixtures = sorted(path for path in self.fixtures.glob('trust_*.*') if path.suffix in ('.txt', '.ansi'))
        fixtures.append(FIXTURES / 'antigravity_1.5.24_trust' / 'trust_50.txt')
        for fixture in fixtures:
            rows = fixture.read_text().splitlines()
            for guard in (self.require_escape, terminal.require_antigravity_type_screen):
                with self.subTest(fixture=str(fixture.relative_to(FIXTURES)), guard=guard.__name__):
                    captured = SimpleNamespace(stdout='')

                    def run(command, **_):
                        self.assertEqual(command[1], 'capture-pane')
                        return captured

                    for start in range(len(rows)):
                        for end in range(start + 1, len(rows) + 1):
                            captured.stdout = '\n'.join(rows[start:end])
                            with self.assertRaises(terminal.ScreenPromptChanged, msg=f'rows {start}:{end}'):
                                guard(self.entry, run)

    def test_guards_refuse_partial_older_and_blank_trust_screens(self):
        screen = (self.fixtures / 'trust_50.txt').read_text()
        clipped = '\n'.join(line for line in screen.splitlines() if not line.startswith('Do you trust'))
        self.assertIsNone(terminal.approval(clipped))
        older = FIXTURES / 'antigravity_1.5.24_trust' / 'trust_50.txt'
        for case, frame in (
            ('clipped', clipped),
            ('options only', '> Yes, I trust this folder\n  No, exit\n'),
            ('yes only', '  ❯ Yes, I trust this folder  \n'),
            ('no only', '  › No, exit  \n'),
            ('question only', 'Do you trust the contents of this project?\n'),
            ('workspace only', '  Accessing workspace:  \n'),
            ('blank', ' \n\t\n'),
            ('1.5.24', older.read_text()),
        ):
            message = ('Answer with Yes or No in the chat' if case == '1.5.24'
                       else 'Tether cannot read this Antigravity screen')
            for guard in (self.require_escape, terminal.require_antigravity_type_screen):
                with self.subTest(case=case, guard=guard.__name__):
                    run = Mock(return_value=SimpleNamespace(stdout=frame))
                    with self.assertRaisesRegex(terminal.ScreenPromptChanged, message):
                        guard(self.entry, run)
                    self.assertEqual([call.args[0][1] for call in run.call_args_list], ['capture-pane'])

    def test_guards_allow_idle_and_busy_composers(self):
        busy_fixtures = sorted((FIXTURES / 'antigravity_1.5.25_busy').glob('*.ansi'))
        for fixture in (self.fixtures / 'after_yes_120.txt', *busy_fixtures):
            for guard in (self.require_escape, terminal.require_antigravity_type_screen):
                with self.subTest(fixture=fixture.name, guard=guard.__name__):
                    run = Mock(return_value=SimpleNamespace(stdout=fixture.read_text()))
                    self.assertIsNone(guard(self.entry, run))
                    run.assert_called_once_with([paths.TMUX, 'capture-pane', '-e', '-p', '-t', self.entry['id']],
                                                check=True, capture_output=True, text=True, timeout=5)

    def test_older_help_panel_allows_only_offered_keys_and_refuses_type(self):
        screen = (self.working_fixtures / 'overlay_help.ansi').read_text()
        run = Mock(return_value=SimpleNamespace(stdout=screen))
        self.assertIsNone(terminal.require_antigravity_key_screen(self.entry, 'Escape', run))
        self.assertIsNone(terminal.require_antigravity_key_screen(self.entry, 'Left', run))
        with self.assertRaisesRegex(terminal.ScreenPromptChanged, 'This Antigravity panel does not offer that key'):
            terminal.require_antigravity_key_screen(self.entry, 'Enter', run)
        with self.assertRaises(terminal.ScreenPromptChanged):
            terminal.require_antigravity_type_screen(self.entry, run)

    def test_tool_approval_refuses_raw_keys_and_type(self):
        # B1415: a raw key on "Run this command?" has no approval id; the card's buttons answer, Open terminal does the rest.
        run = Mock(return_value=SimpleNamespace(stdout=self.tool_approval.read_text()))
        with self.assertRaises(terminal.AntigravityCommandKeyRefused):
            terminal.require_antigravity_key_screen(self.entry, 'Escape', run)
        with self.assertRaises(terminal.ScreenPromptChanged):
            terminal.require_antigravity_type_screen(self.entry, run)

    def test_overlays_without_raw_key_evidence_refuse_keys(self):
        for name in ('overlay_slash.ansi', 'overlay_tasks.ansi'):
            with self.subTest(fixture=name):
                run = Mock(return_value=SimpleNamespace(stdout=(self.working_fixtures / name).read_text()))
                with self.assertRaises(terminal.ScreenPromptChanged):
                    terminal.require_antigravity_key_screen(self.entry, 'Escape', run)
                if name == 'overlay_slash.ansi':
                    self.assertIsNone(terminal.require_antigravity_type_screen(self.entry, run))
                else:
                    with self.assertRaises(terminal.ScreenPromptChanged):
                        terminal.require_antigravity_type_screen(self.entry, run)

    def test_guards_allow_task_panel_composers_and_refuse_tasks_overlays(self):
        fixtures = FIXTURES / 'antigravity_1.5.25_tasks'
        for fixture in sorted(fixtures.glob('*.ansi')):
            for guard in (self.require_escape, terminal.require_antigravity_type_screen):
                with self.subTest(fixture=fixture.name, guard=guard.__name__):
                    run = Mock(return_value=SimpleNamespace(stdout=fixture.read_text(encoding='utf-8')))
                    if fixture.stem.startswith('overlay_'):
                        with self.assertRaises(terminal.ScreenPromptChanged):
                            guard(self.entry, run)
                    else:
                        self.assertIsNone(guard(self.entry, run))
                    run.assert_called_once_with([paths.TMUX, 'capture-pane', '-e', '-p', '-t', self.entry['id']],
                                                check=True, capture_output=True, text=True, timeout=5)

    def test_live_status_exposes_no_raw_keys_for_antigravity_trust(self):
        for width in (120, 50, 36):
            with self.subTest(width=width):
                screen = (self.fixtures / f'trust_{width}.ansi').read_text()
                run = Mock(return_value=SimpleNamespace(stdout=screen))
                card = terminal.live_status(self.entry, run, read_only=True)['approval']
                self.assertEqual(card['screenKeys'], [])
                self.assertTrue(card['actionable'])
                self.assertEqual([option['text'] for option in card['options']],
                                 ['Yes, I trust this folder', 'No, exit'])

    def test_live_status_screen_keys_for_codex_trust_and_antigravity_tool_approval(self):
        codex_trust = 'Do you trust this folder?\n› Yes, I trust this folder\n  No, exit\n'
        self.assertTrue(terminal.approval(codex_trust)['_trust'])
        for agent, screen in (('codex', codex_trust), ('antigravity', self.tool_approval.read_text())):
            with self.subTest(agent=agent):
                run = Mock(return_value=SimpleNamespace(stdout=screen))
                card = terminal.live_status(dict(self.entry, agent=agent), run, read_only=True)['approval']
                self.assertTrue(card['actionable'])
                if agent == 'codex':
                    self.assertNotIn('screenKeys', card)
                else:  # B1415: an empty list makes the page offer Open terminal, not raw keys
                    self.assertEqual(card['screenKeys'], [])


if __name__ == '__main__':
    unittest.main()


class ClaudeLowerCaseFooterTests(unittest.TestCase):
    """Claude Code 2.1.346 writes its dialog key hints in lower case ("enter to confirm · esc to cancel")."""
    FIXTURES = Path(__file__).resolve().parent / 'fixtures'

    def card(self, screen):
        card = terminal.approval(screen, claude=True, agent='claude')
        self.assertIsNotNone(card)
        return card

    def test_2_1_346_trust_card_takes_keys(self):
        for suffix in ('txt', 'ansi'):
            with self.subTest(suffix=suffix):
                screen = (self.FIXTURES / 'claude_2.1.346_trust' / f'tether_tab_120.{suffix}').read_text()
                card = self.card(screen)
                self.assertTrue(card['_trust'])
                self.assertTrue(card['actionable'])
                self.assertEqual(card['_footer'], 'Enter to confirm · Esc to cancel')
                self.assertEqual([o['text'] for o in card['options']], ['No, exit', 'Yes, I trust this folder'])
                self.assertEqual(terminal.approval_keys(card), ['Up', 'Down', 'Enter', 'Escape'])

    def test_2_1_337_trust_card_is_unchanged(self):
        screen = (self.FIXTURES / 'claude_2.1.337_trust' / 'trust_80.txt').read_text()
        card = self.card(screen)
        self.assertTrue(card['actionable'])
        self.assertEqual(terminal.approval_keys(card), ['Up', 'Down', 'Enter', 'Escape'])

    def test_lower_case_permission_footer_matches_upper_case(self):
        upper = (self.FIXTURES / 'claude_2.1.337_screen_keys' / 'approval-bash-rule.txt').read_text()
        lower = upper.replace('Esc to cancel · Tab to amend', 'esc to cancel · tab to amend')
        self.assertNotEqual(upper, lower)
        a, b = self.card(upper), self.card(lower)
        self.assertTrue(a['actionable'])
        self.assertEqual((b['actionable'], b['_footer'], b['id']), (a['actionable'], a['_footer'], a['id']))
        self.assertEqual(terminal.approval_keys(b), terminal.approval_keys(a))

    def test_unknown_lower_case_footer_still_refuses(self):
        screen = (self.FIXTURES / 'claude_2.1.346_trust' / 'tether_tab_120.txt').read_text()
        screen = screen.replace('enter to confirm · esc to cancel', 'press any key to continue')
        self.assertFalse(self.card(screen)['actionable'])

    def test_cut_or_foreign_lower_case_footer_stays_read_only(self):
        base = (self.FIXTURES / 'claude_2.1.346_trust' / 'tether_tab_120.txt').read_text()
        for footer in ('enter to conf', 'esc to close', 'enter to confirm · foreign text', 'enter to select · esc to cancel'):
            with self.subTest(footer=footer):
                card = self.card(base.replace('enter to confirm · esc to cancel', footer))
                self.assertFalse(card['actionable'])
                self.assertEqual(terminal.approval_keys(card), [])

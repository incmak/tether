"""Permissions attention and guarded retry keys use saved screens and mocked writes."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import io
import json
from pathlib import Path
from types import SimpleNamespace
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
        # Not live-tested with polls (B826 review): Enter at .2 s, then one read .3 s later, even if the box empties early.
        self.capture_cost = .05
        with patch.object(terminal, 'empty_prompt'):  # the fake screen is Claude's; this test times the send
            terminal.submit({'id': '%45', 'agent': 'antigravity'}, '/help', self.run_tmux)
        self.assertEqual(len(self.enters), 1)
        self.assertAlmostEqual(self.enters[0], .05 + .2)  # a full 0.2 s after the approval read
        self.assertAlmostEqual(self.clock.now, .05 + .2 + .3 + .05)  # one read 0.3 s after Enter
        before_enter = self.commands[:self.commands.index('send-keys')]
        self.assertEqual(before_enter, ['load-buffer', 'paste-buffer', 'capture-pane'])  # one approval read, no polls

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


class KeyRouteTests(unittest.TestCase):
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

    def test_tool_approval_allows_keys_but_refuses_type(self):
        run = Mock(return_value=SimpleNamespace(stdout=self.tool_approval.read_text()))
        self.assertIsNone(terminal.require_antigravity_key_screen(self.entry, 'Escape', run))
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

    def test_live_status_omits_screen_keys_for_codex_trust_and_antigravity_tool_approval(self):
        codex_trust = 'Do you trust this folder?\n› Yes, I trust this folder\n  No, exit\n'
        self.assertTrue(terminal.approval(codex_trust)['_trust'])
        for agent, screen in (('codex', codex_trust), ('antigravity', self.tool_approval.read_text())):
            with self.subTest(agent=agent):
                run = Mock(return_value=SimpleNamespace(stdout=screen))
                card = terminal.live_status(dict(self.entry, agent=agent), run, read_only=True)['approval']
                self.assertTrue(card['actionable'])
                self.assertNotIn('screenKeys', card)


if __name__ == '__main__':
    unittest.main()

"""Claude's auto-block countdown postpones push and coordinator notifications."""
import unittest_isolated  # noqa: F401

from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import ask_bridge
import coordinator
import needs
import prompt_actions
import push
import terminal_input


FIXTURES = Path(__file__).with_name('fixtures')
AUTO_BLOCK = FIXTURES / 'claude_2.1.337_auto_block'
APPROVALS = FIXTURES / 'claude_2.1.332_approvals'
ENTRY = {'id': '%1125', 'agent': 'claude', 'transcript': 'fixture.jsonl'}
STATES = ('Approval', 'Input needed')
OUTCOME = {'kind': None, 'text': '', 'identity': ''}


class ParserTests(unittest.TestCase):
    def test_plain_and_styled_captures(self):
        expected = {'countdown-120': 62, 'countdown-last-second-120': 1,
                    'countdown-60': 107, 'denied-120': None}
        for path in sorted(AUTO_BLOCK.glob('*.txt')) + sorted(APPROVALS.glob('*.txt')):
            left = expected[path.stem] if path.parent == AUTO_BLOCK else None
            with self.subTest(capture=path.stem):
                plain = path.read_text(encoding='utf-8')
                styled = path.with_suffix('.ansi').read_text(encoding='utf-8')
                self.assertEqual(terminal_input.claude_auto_block(plain), left)
                self.assertEqual(terminal_input.claude_auto_block(prompt_actions.plain(styled)), left)

    def test_requires_the_exact_notice_at_the_tail_of_the_card(self):
        rows = (AUTO_BLOCK / 'countdown-120.txt').read_text(encoding='utf-8').splitlines()
        at = next(i for i, row in enumerate(rows) if row.lstrip().startswith('⚠'))
        notice = rows[at]
        without = rows[:at] + rows[at + 1:]
        command = next(i for i, row in enumerate(without) if row.startswith(' echo '))
        examples = {
            'command box': without[:command] + [notice] + without[command + 1:],
            'scrollback': [notice] + without,
            'approximate time': rows[:at] + [notice.replace('1:02', 'about 2 minutes')] + rows[at + 1:],
            'changed wording': rows[:at] + [notice.replace('will automatically block', 'will block')] + rows[at + 1:],
            'extra text': rows[:at + 1] + [' Extra text'] + rows[at + 1:],
        }
        for name, lines in examples.items():
            with self.subTest(name=name):
                screen = '\n'.join(lines)
                self.assertIsNotNone(terminal_input.approval(screen, True))
                self.assertIsNone(terminal_input.claude_auto_block(screen))

    def test_command_box_remains_excluded_without_advisory_rows(self):
        countdown = (AUTO_BLOCK / 'countdown-120.txt').read_text(encoding='utf-8')
        notice = next(row for row in countdown.splitlines() if row.lstrip().startswith('⚠'))
        ordinary = (FIXTURES / 'claude_2.1.337_screen_keys' / 'approval-bash-120.txt').read_text(encoding='utf-8')
        screen = ordinary.replace('\n touch probe-1\n', '\n' + notice + '\n')
        self.assertIn(notice, terminal_input.approval(screen, True)['text'])
        self.assertIsNone(terminal_input.claude_auto_block(screen))


class LiveStatusTests(unittest.TestCase):
    def status(self, path, kind=None):
        frame = path.read_text(encoding='utf-8')
        ask = {'id': 'request', 'kind': kind, 'detail': {'title': 'Bash'}} if kind else None

        def capture(command, **_):
            self.assertEqual(command[1], 'capture-pane')
            return SimpleNamespace(stdout=frame)

        entry = dict(ENTRY, owner_pid=1, process_start=1, writable=True)
        with patch.object(ask_bridge, 'enabled', return_value=bool(ask)), \
                patch.object(ask_bridge.pending, 'screen_attention', return_value=(ask, False)):
            return terminal_input.live_status(entry, capture, read_only=True)

    def test_holds_both_permission_paths_and_keeps_the_prompt_visible(self):
        for kind, state in ((None, 'Approval'), ('permission', 'Input needed')):
            with self.subTest(kind=kind):
                status = self.status(AUTO_BLOCK / 'countdown-120.ansi', kind)
                self.assertEqual(status['state'], state)
                self.assertEqual(status['autoBlock'], {'left': 62})
                self.assertIsNotNone(needs.summary(status))
                if kind is None:
                    self.assertTrue(status['approval']['actionable'])
                else:
                    self.assertEqual(status['attention']['askBridge']['id'], 'request')

    def test_ignores_bridge_questions_and_plans(self):
        for kind in ('ask', 'plan'):
            with self.subTest(kind=kind):
                status = self.status(AUTO_BLOCK / 'countdown-120.ansi', kind)
                self.assertEqual(status['state'], 'Input needed')
                self.assertEqual(status['attention']['askBridge']['kind'], kind)
                self.assertNotIn('autoBlock', status)

    def test_leaves_out_the_countdown_on_an_ordinary_approval(self):
        status = self.status(APPROVALS / 'bash-curl.ansi')
        self.assertEqual(status['state'], 'Approval')
        self.assertNotIn('autoBlock', status)


class HoldTests(unittest.TestCase):
    def test_deadline_stays_fixed_until_the_token_changes(self):
        hold = needs.AutoBlockHold()
        pane = ENTRY['id']
        first = prompt_status('Approval', left=20)
        smaller = prompt_status('Approval', left=1)
        self.assertTrue(hold.holding(pane, 'first', first, 100))
        self.assertTrue(hold.holding(pane, 'first', smaller, 101))
        self.assertTrue(hold.holding(pane, 'first', smaller, 129))
        self.assertFalse(hold.holding(pane, 'first', smaller, 130))
        self.assertFalse(hold.holding(pane, 'first', first, 131))
        second = prompt_status('Approval', token='second', left=0)
        self.assertTrue(hold.holding(pane, 'second', second, 131))
        self.assertFalse(hold.holding(pane, 'second', second, 141))

    def test_no_prompt_or_no_token_clears_the_deadline(self):
        valid = prompt_status('Approval', left=20)
        pane = ENTRY['id']
        for token, status in ((None, valid), ('first', {'state': 'Idle', 'autoBlock': {'left': 20}}),
                              ('first', {'state': 'Working'})):
            with self.subTest(token=token, status=status):
                hold = needs.AutoBlockHold()
                self.assertTrue(hold.holding(pane, 'first', valid, 100))
                self.assertFalse(hold.holding(pane, token, status, 101))
                # Forgotten: the same token with a countdown starts a new deadline.
                self.assertTrue(hold.holding(pane, 'first', valid, 130))

    def test_same_token_without_a_countdown_keeps_the_deadline(self):
        # One frame that does not parse, or the bridge card still pending after the deny, must not ping at once.
        pane = ENTRY['id']
        for status in [prompt_status('Approval'), prompt_status('Input needed')] + [
                prompt_status('Approval', left=value) for value in (-1, '1', 1.5, True)]:
            with self.subTest(status=status):
                hold = needs.AutoBlockHold()
                self.assertTrue(hold.holding(pane, 'first', prompt_status('Approval', left=20), 100))
                self.assertTrue(hold.holding(pane, 'first', status, 101))
                self.assertTrue(hold.holding(pane, 'first', status, 129))
                self.assertFalse(hold.holding(pane, 'first', status, 130))

    def test_new_token_without_a_countdown_is_not_held(self):
        pane = ENTRY['id']
        hold = needs.AutoBlockHold()
        self.assertTrue(hold.holding(pane, 'first', prompt_status('Approval', left=20), 100))
        self.assertFalse(hold.holding(pane, 'second', prompt_status('Approval', token='second'), 101))
        self.assertFalse(hold.holding(pane, 'first', prompt_status('Approval'), 102))


def prompt_status(state, token='first', left=None):
    if state == 'Approval':
        status = {'state': state, 'approval': {'id': token, 'text': 'Bash command\necho test'}}
    else:
        status = {'state': state, 'approval': None, 'attention': {
            'id': token, 'reason': 'prompt', 'text': 'Claude needs your permission: Bash.',
            'askBridge': {'id': token, 'kind': 'permission'},
        }}
    if left is not None:
        status['autoBlock'] = {'left': left}
    return status


class NotifierTests(unittest.TestCase):
    def test_delays_a_live_prompt_then_sends_once(self):
        for state, body in zip(STATES, ('Needs approval: Bash command echo test',
                                        'Needs your input: Claude needs your permission: Bash.')):
            with self.subTest(state=state):
                send, clock = Mock(), Mock(return_value=100)
                notifier = push.Notifier(send, settle=0, clock=clock)
                status = prompt_status(state, left=20)
                notifier.observe(ENTRY, status)
                clock.return_value = 129
                notifier.observe(ENTRY, status)
                send.assert_not_called()
                clock.return_value = 130
                notifier.observe(ENTRY, status)
                notifier.observe(ENTRY, status)
                send.assert_called_once()
                self.assertEqual(send.call_args.args[0]['body'], body)

    def test_prompt_that_leaves_does_not_send(self):
        for state in STATES:
            with self.subTest(state=state):
                send, clock = Mock(), Mock(return_value=100)
                notifier = push.Notifier(send, settle=0, clock=clock)
                notifier.observe(ENTRY, prompt_status(state, left=20))
                clock.return_value = 101
                notifier.observe(ENTRY, {'state': 'Working'})
                clock.return_value = 102
                notifier.observe(ENTRY, {'state': 'Idle'})
                clock.return_value = 130
                notifier.observe(ENTRY, {'state': 'Idle'})
                send.assert_not_called()

    def test_card_that_stays_after_the_countdown_left_waits_for_the_deadline(self):
        for state in STATES:
            with self.subTest(state=state):
                send, clock = Mock(), Mock(return_value=100)
                notifier = push.Notifier(send, settle=0, clock=clock)
                notifier.observe(ENTRY, prompt_status(state, left=20))
                for now in (101, 120, 129):
                    clock.return_value = now
                    notifier.observe(ENTRY, prompt_status(state))
                send.assert_not_called()
                clock.return_value = 130
                notifier.observe(ENTRY, prompt_status(state))
                notifier.observe(ENTRY, prompt_status(state))
                send.assert_called_once()

    def test_prompt_without_countdown_sends_immediately(self):
        for state in STATES:
            with self.subTest(state=state):
                send = Mock()
                notifier = push.Notifier(send, settle=0, clock=lambda: 100)
                notifier.observe(ENTRY, prompt_status(state))
                send.assert_called_once()

    def test_new_prompt_gets_its_own_deadline(self):
        for state in STATES:
            with self.subTest(state=state):
                send, clock = Mock(), Mock(return_value=100)
                notifier = push.Notifier(send, settle=0, clock=clock)
                notifier.observe(ENTRY, prompt_status(state, left=20))
                clock.return_value = 105
                next_prompt = prompt_status(state, token='second', left=20)
                notifier.observe(ENTRY, next_prompt)
                clock.return_value = 130
                notifier.observe(ENTRY, next_prompt)
                send.assert_not_called()
                clock.return_value = 135
                notifier.observe(ENTRY, next_prompt)
                send.assert_called_once()


class FeedTests(unittest.TestCase):
    def start_prompt(self, status):
        feed = coordinator.Feed()

        def event(info, now):
            return feed._event(ENTRY, info, lambda _: OUTCOME, now)

        self.assertIsNone(event({'state': 'Idle'}, 0))
        self.assertIsNone(event(status, 1))
        return event, 1 + coordinator.SETTLE

    def test_delays_a_live_prompt_then_reports_once(self):
        for state, text in zip(STATES, ('approval: Bash command · echo test',
                                        'question: Claude needs your permission: Bash.')):
            with self.subTest(state=state):
                status = prompt_status(state, left=20)
                event, start = self.start_prompt(status)
                self.assertIsNone(event(status, start))
                self.assertIsNone(event(status, start + 29))
                self.assertEqual(event(status, start + 30), {
                    'kind': 'needs', 'text': text, 'token': coordinator.prompt_identity(status),
                })
                self.assertIsNone(event(status, start + 31))

    def test_prompt_that_leaves_does_not_report(self):
        for state in STATES:
            with self.subTest(state=state):
                status = prompt_status(state, left=20)
                event, start = self.start_prompt(status)
                self.assertIsNone(event(status, start))
                self.assertIsNone(event({'state': 'Working'}, start + 1))
                self.assertIsNone(event({'state': 'Idle'}, start + 2))
                self.assertIsNone(event({'state': 'Idle'}, start + 30))

    def test_card_that_stays_after_the_countdown_left_waits_for_the_deadline(self):
        for state in STATES:
            with self.subTest(state=state):
                status = prompt_status(state, left=20)
                event, start = self.start_prompt(status)
                self.assertIsNone(event(status, start))
                bare = prompt_status(state)
                self.assertIsNone(event(bare, start + 1))
                self.assertIsNone(event(bare, start + 29))
                self.assertEqual(event(bare, start + 30)['token'], coordinator.prompt_identity(bare))
                self.assertIsNone(event(bare, start + 31))

    def test_prompt_without_countdown_reports_after_normal_settle(self):
        for state in STATES:
            with self.subTest(state=state):
                status = prompt_status(state)
                event, start = self.start_prompt(status)
                self.assertEqual(event(status, start)['kind'], 'needs')

    def test_new_prompt_gets_its_own_deadline(self):
        for state in STATES:
            with self.subTest(state=state):
                status = prompt_status(state, left=20)
                event, start = self.start_prompt(status)
                self.assertIsNone(event(status, start))
                next_prompt = prompt_status(state, token='second', left=20)
                self.assertIsNone(event(next_prompt, start + 1))
                next_start = start + 1 + coordinator.SETTLE
                self.assertIsNone(event(next_prompt, next_start))
                self.assertIsNone(event(next_prompt, start + 30))
                self.assertEqual(event(next_prompt, next_start + 30)['token'], coordinator.prompt_identity(next_prompt))

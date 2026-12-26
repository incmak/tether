"""The coordinator tab: commands and the status feed, with fake tmux options, statuses and sends."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import subprocess
import contextlib
from functools import partial
import http.client
from http.server import HTTPServer
import io
import json
import multiprocessing
import os
from pathlib import Path
from queue import Queue
import shlex
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import agent_coordinator_cli as cli
import attention
import audit
import caller_pane
import claude_hooks
import coordinator
import helper_tabs
import history
import injected_prompts
from own_time import own_time
import paths
import pane_transition
import review_links
import terminal_input as terminal

REVIEWER_SEND_ERROR = 'That tab is a reviewer. Only Tether sends it review requests, so it can count each round.'


class Tmux:
    """`tmux set-option` on @tether_role, written back to the entries as session discovery reads it."""

    def __init__(self, world):
        self.world, self.fail = world, False

    def __call__(self, args, **kwargs):
        assert args[0] == paths.TMUX and kwargs == dict(capture_output=True, text=True, timeout=5)
        if args[1:4] == ['display-message', '-p', '-t'] and args[5] == '#{pane_id}\t#{@tether_helper}':
            entry = next((entry for entry in self.world.entries if entry['id'] == args[4]), None)
            if entry and entry.get('record') is OSError:
                raise subprocess.TimeoutExpired(args, 5)
            if entry and entry.get('record') is LookupError:
                entry = None  # tmux answers, but not for this pane
            out = f"{args[4]}\t{entry.get('record', '')}\n" if entry else ''
            return type('Result', (), {'returncode': 0 if entry else 1, 'stdout': out})()
        unset = args[1:4] == ['set-option', '-p', '-u']
        assert unset and args[4:] == ['-t', args[5], '@tether_role'] or args[1:4] == ['set-option', '-p', '-t'] and args[5] == '@tether_role', args
        entry = next(entry for entry in self.world.entries if entry['id'] == (args[5] if unset else args[4]))
        if not self.fail:
            entry.pop('coordinator', None)
            if not unset:
                entry['coordinator'] = args[6].partition('-')[2] or 'all'
        return type('Result', (), {'returncode': int(self.fail), 'stdout': ''})()


def tab(pane, session='$0', agent='claude', **extra):
    return dict({'id': pane, 'tmux_session': session, 'agent': agent, 'writable': True, 'owner_pid': 1,
                 'pane_name': 'tab ' + pane[1:], 'transcript': 'tab-' + pane[1:] + '.jsonl'}, **extra)


class World:
    def __init__(self):
        self.entries = [tab('%1'), tab('%2'), tab('%3', agent='codex'), tab('%9', session='$1')]
        self.tmux = Tmux(self)
        self.states = {}
        self.replies = {'%2': 'Fixed the login test.\n\nNeeds you: no'}
        self.turns = {}
        self.outcomes = {}
        self.sent = []
        self.fail = None
        self.busy = False   # the fresh read under the send lock finds the coordinator at work
        self.now = 1000.0
        self.lock = threading.Lock()
        self.feed = coordinator.Feed(clock=lambda: self.now)
        self.deliver = partial(coordinator.deliver, lock=self.lock, fresh=lambda: self.fresh(),
                               fresh_status=self.fresh_status, latest_outcome=lambda entry: self.delivery_outcome(entry),
                               submit_locked=self.submit_locked)

    def fresh(self):
        return [entry.copy() for entry in self.entries]

    def marked(self):
        return {entry['id']: entry['coordinator'] for entry in self.entries if 'coordinator' in entry}

    def status(self, entry):
        state = self.states.get(entry['id'], 'Idle')
        return state if isinstance(state, dict) else {'state': state}

    def fresh_status(self, entry):
        assert self.lock.locked()
        if self.busy and entry['id'] == '%1':
            return {'state': 'Working'}
        return self.status(entry)

    def last_reply(self, entry):
        return self.replies.get(entry['id'], '')

    def outcome(self, entry):
        pane = entry['id']
        if pane in self.outcomes:
            return self.outcomes[pane]
        text = self.last_reply(entry)
        return {'kind': 'asks' if 'Needs you: yes' in text else 'done',
                'text': ' '.join(text.split()), 'identity': str(self.turns.get(pane, 0))}

    def delivery_outcome(self, entry):
        return self.outcome(entry)

    def change_role(self, pane='%2', thread='thread-2', mode='all', **extra):
        def fresh():
            assert self.lock.locked()
            return self.fresh()
        return coordinator.browser_role(dict(pane=pane, thread=thread, mode=mode, **extra),
                                        fresh=fresh, lock=self.lock, run=self.tmux,
                                        status=self.fresh_status, send=self.send)

    def send(self, entry, message, state=None, *, sender=None):
        assert self.lock.locked()
        if self.fail:
            raise self.fail
        self.sent.append((entry['id'], message))
        return 'submitted'

    def submit_locked(self, message, entry, *, exact=False):
        text = injected_prompts.strip_delivery_id(message)
        prefix = f'{coordinator.MARK} A coordinator update. Read the full text in '
        if text.startswith(prefix):
            path, = shlex.split(text.removeprefix(prefix))
            message = Path(path).read_text()
        self.send(entry, message)

    def act(self, caller_pane, *, entries=None, **body):
        entries = self.fresh() if entries is None else entries
        caller = next(entry for entry in entries if entry['id'] == caller_pane)
        return coordinator.act(body, caller, entries, fresh=self.fresh, lock=self.lock, run=self.tmux,
                               status=self.status, fresh_status=self.fresh_status, send=self.send, last_reply=self.last_reply,
                               timeline=lambda pane: {'finished': None})[1]

    def tick(self, seconds=2, *, entries=None):
        self.now += seconds
        self.feed.observe(self.fresh() if entries is None else entries, self.status, self.deliver, self.outcome,
                          lock=self.lock, fresh=self.fresh)

    def run_turn(self, pane, work=10):
        """One turn of `pane`: it works, then it is idle long enough to count."""
        self.states[pane] = 'Working'
        self.tick()
        self.turns[pane] = self.turns.get(pane, 0) + 1
        self.states[pane] = 'Idle'
        self.tick(work)
        self.tick(coordinator.SETTLE)


class Commands(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(review_links, 'FILE', Path(temporary) / 'review-links.json'))
        self.world = World()

    def test_claim_marks_the_tab_and_lists_only_its_session(self):
        result = self.world.act('%1', action='claim')
        self.assertEqual(self.world.marked(), {'%1': 'all'})
        self.assertEqual([row['pane'] for row in result['tabs']], ['%2', '%3'])
        self.assertIn('You are the coordinator', result['rules'])
        self.assertEqual(result['tabs'][0]['last_reply'], 'Fixed the login test. Needs you: no')

    def test_a_second_tab_needs_take(self):
        self.world.act('%1', action='claim')
        with self.assertRaisesRegex(ValueError, 'is the coordinator of this session'):
            self.world.act('%2', action='claim')
        self.world.act('%2', action='claim', take=True)
        self.assertEqual(self.world.marked(), {'%2': 'all'})

    def test_concurrent_claims_with_unmarked_snapshots_have_one_winner(self):
        start = threading.Barrier(2, timeout=2)
        results = Queue()

        def claim(pane):
            try:
                snapshot = self.world.fresh()
                start.wait()
                self.world.act(pane, entries=snapshot, action='claim')
                results.put((pane, None))
            except Exception as exc:
                results.put((pane, exc))

        write = self.world.tmux

        def slow_write(*args, **kwargs):
            time.sleep(0.02)
            return write(*args, **kwargs)

        with patch.object(self.world, 'tmux', slow_write):
            threads = [threading.Thread(target=claim, args=(pane,), daemon=True) for pane in ('%1', '%2')]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=2)
                self.assertFalse(thread.is_alive(), 'claim did not finish')
        outcomes = [results.get_nowait() for _ in threads]
        winners = [pane for pane, error in outcomes if error is None]
        errors = [error for _, error in outcomes if error is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ValueError)
        self.assertIn('is the coordinator of this session', str(errors[0]))
        self.assertEqual(self.world.marked(), {winners[0]: 'all'})

    def test_another_session_has_its_own_coordinator(self):
        self.world.act('%1', action='claim')
        self.world.act('%9', action='claim')
        self.assertEqual(self.world.marked(), {'%1': 'all', '%9': 'all'})

    def test_a_closed_coordinator_does_not_block_a_claim(self):
        self.world.act('%1', action='claim')
        self.world.entries = [entry for entry in self.world.entries if entry['id'] != '%1']
        self.world.act('%2', action='claim')

    def test_commands_need_the_role(self):
        for action in ('tabs', 'release', 'events', 'send', 'reply'):
            with self.assertRaisesRegex(ValueError, 'not the coordinator'):
                self.world.act('%2', action=action, pane='%3', message='x', events='off')

    def test_send_reaches_a_tab_of_the_session_only(self):
        self.world.entries[2].update(thread='3f8fad5b-d9cb-469f-a165-70867728950e', registry=True, codex_binding='open')
        self.world.act('%1', action='claim')
        self.assertEqual(self.world.act('%1', action='send', pane='%3', message='Also fix the logout test.')['sent'], True)
        self.assertEqual(self.world.sent, [('%3', 'Also fix the logout test.')])
        for pane, error in (('%9', 'not an agent tab of this session'), ('%1', 'this tab'), ('nope', 'Select a tab')):
            with self.assertRaisesRegex(ValueError, error):
                self.world.act('%1', action='send', pane=pane, message='x')
        with self.assertRaisesRegex(ValueError, 'control characters'):
            self.world.act('%1', action='send', pane='%2', message='a\x1bb')

    def test_send_refuses_linked_reviewer_and_delivers_to_normal_tab(self):
        review_links.add(worker='%3', reviewer='%2', reviewer_thread='0f8fad5b-d9cb-469f-a165-70867728950e',
                         name='Review the work', agent='codex')
        self.world.entries[2].update(thread='3f8fad5b-d9cb-469f-a165-70867728950e', registry=True, codex_binding='open')
        self.world.act('%1', action='claim')
        for thread in ('0f8fad5b-d9cb-469f-a165-70867728950e', None):
            with self.subTest(thread=thread):
                self.world.entries[1]['thread'] = thread
                with self.assertRaises(ValueError) as error:
                    self.world.act('%1', action='send', pane='%2', message='Review this.')
                self.assertEqual(str(error.exception), REVIEWER_SEND_ERROR)
        self.assertTrue(self.world.act('%1', action='send', pane='%3', message='Fix this.')['sent'])
        self.assertEqual(self.world.sent, [('%3', 'Fix this.')])

    def test_send_delivers_to_a_tab_that_reviews_its_own_helper(self):
        self.world.entries[1].update(thread='2f8fad5b-d9cb-469f-a165-70867728950e', registry=True, codex_binding='open')
        self.world.entries[2]['record'] = json.dumps(dict(owner_pane='%2', sent_at=1000))
        review_links.add(worker='%3', reviewer='%2', reviewer_thread=None, name='Review the work', agent='codex')
        self.world.act('%1', action='claim')

        self.assertTrue(self.world.act('%1', action='send', pane='%2', message='Follow up')['sent'])
        self.assertEqual(self.world.sent, [('%2', 'Follow up')])

    def test_send_refuses_a_reviewer_when_worker_ownership_is_unreadable(self):
        self.world.entries[2]['record'] = OSError  # The tmux read times out.
        review_links.add(worker='%3', reviewer='%2', reviewer_thread=None, name='Review the work', agent='codex')
        self.world.act('%1', action='claim')

        with self.assertRaises(ValueError) as error:
            self.world.act('%1', action='send', pane='%2', message='Review this.')
        self.assertEqual(str(error.exception), REVIEWER_SEND_ERROR)
        self.assertEqual(self.world.sent, [])

    def test_send_checks_reviewer_role_on_the_fresh_target(self):
        self.world.act('%1', action='claim')
        entries = self.world.fresh()
        self.world.entries[1]['helper'] = 'reviewer'
        with self.assertRaisesRegex(ValueError, 'That tab is a reviewer'):
            self.world.act('%1', entries=entries, action='send', pane='%2', message='Review this.')
        self.assertEqual(self.world.sent, [])

    def test_send_refuses_a_tab_that_waits_on_a_prompt(self):
        self.world.act('%1', action='claim')
        for state in ('Approval', 'Input needed'):
            self.world.states['%2'] = state
            with self.assertRaisesRegex(RuntimeError, 'waits on a prompt'):
                self.world.act('%1', action='send', pane='%2', message='go')
        self.assertEqual(self.world.sent, [])

    def test_send_marks_live_review_cap_so_worker_turn_does_not_reset_it(self):
        # B1405: a coordinator send is an agent delivery, so the worker's turn must not reset a live review cap.
        worker_thread = '1f8fad5b-d9cb-469f-a165-70867728950e'
        reviewer_thread = '2f8fad5b-d9cb-469f-a165-70867728950e'
        self.world.entries[1].update(thread=worker_thread, registry=True)
        self.world.act('%1', action='claim')
        with tempfile.TemporaryDirectory() as root, \
                patch.object(coordinator.review_links, 'FILE', Path(root) / 'review-links.json'):
            cap = dict(cap=True, worker='%2', worker_thread=worker_thread, name='tab 2',
                       paused=True, counts={'%9': {'rounds': coordinator.review_links.MAX_ROUNDS}},
                       cap_reset='original')
            link = dict(worker='%2', worker_thread=worker_thread, reviewer='%9', reviewer_thread=reviewer_thread,
                        name='tab 2', agent='codex', created=1.0, seen_working=False, awaiting=False)
            coordinator.review_links.FILE.write_text(json.dumps([cap, link]))
            body = self.world.act('%1', action='send', pane='%2', message='Check logs.')
            self.assertTrue(body['sent'], body)
            stored_cap = next(row for row in json.loads(coordinator.review_links.FILE.read_text()) if row.get('cap'))
            self.assertIn('agent_prompt', stored_cap)
            self.assertIn('parent_send_at', stored_cap)

    def test_send_refuses_peer_reply_ask_and_never_clears_it(self):
        peer_thread = '1f8fad5b-d9cb-469f-a165-70867728950e'
        other_thread = '2f8fad5b-d9cb-469f-a165-70867728950e'
        self.world.entries[2].update(thread=peer_thread, registry=True, codex_binding='open')
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        store = attention.Attention(Path(temporary) / 'attention.json')
        ask_reply = 'Which branch?\n\nNext: Reply 1A.\n\nNeeds you: yes'

        def seed(thread=peer_thread, turn=1):
            store.asks.clear()
            store.turns.clear()
            store.note_reply('%3', thread, ask_reply, turn, now=1000)
            self.assertIsNotNone(store.ask('%3', thread))

        with patch.object(attention, 'STORE', store):
            seed(peer_thread, turn=1)
            # Refused when caller is not coordinator.
            with self.assertRaisesRegex(ValueError, 'not the coordinator'):
                self.world.act('%1', action='send', pane='%3', message='Go ahead.')
            self.assertIsNotNone(store.ask('%3', peer_thread))

            self.world.act('%1', action='claim')

            # Refused when target waits on a reply ask; send is never called and ask stays.
            with self.assertRaises(RuntimeError) as ctx:
                self.world.act('%1', action='send', pane='%3', message='Go ahead.')
            self.assertEqual(str(ctx.exception), coordinator.COORDINATOR_USER_ASK_SEND)
            self.assertEqual(self.world.sent, [])
            self.assertIsNotNone(store.ask('%3', peer_thread))
            self.assertEqual(len(store.waiting()), 1)

            # Refused when target waits on a prompt.
            self.world.states['%3'] = 'Approval'
            with self.assertRaisesRegex(RuntimeError, 'waits on a prompt'):
                self.world.act('%1', action='send', pane='%3', message='Go ahead.')
            self.assertIsNotNone(store.ask('%3', peer_thread))
            self.world.states['%3'] = 'Idle'

            # Mismatched thread does not match the ask, so send proceeds and leaves the other ask untouched.
            seed(other_thread, turn=2)
            self.assertTrue(self.world.act('%1', action='send', pane='%3', message='Go ahead.')['sent'])
            self.assertIsNotNone(store.ask('%3', other_thread))

            # Unbound / pending target is refused and never bypasses the reply ask guard.
            seed(peer_thread, turn=3)
            sent_before = len(self.world.sent)
            self.world.entries[2]['pending_conversation'] = True
            with self.assertRaises(RuntimeError) as ctx:
                self.world.act('%1', action='send', pane='%3', message='Go ahead.')
            self.assertEqual(str(ctx.exception), coordinator.COORDINATOR_UNVERIFIED_SEND)
            self.assertEqual(len(self.world.sent), sent_before)
            self.assertIsNotNone(store.ask('%3', peer_thread))
            self.world.entries[2].pop('pending_conversation')

            saved_thread = self.world.entries[2].pop('thread')
            with self.assertRaises(RuntimeError) as ctx:
                self.world.act('%1', action='send', pane='%3', message='Go ahead.')
            self.assertEqual(str(ctx.exception), coordinator.COORDINATOR_UNVERIFIED_SEND)
            self.assertEqual(len(self.world.sent), sent_before)
            self.assertIsNotNone(store.ask('%3', peer_thread))
            self.world.entries[2]['thread'] = saved_thread

            # Once pending_conversation clears and thread is bound, the ask blocks coordinator sends again.
            with self.assertRaises(RuntimeError) as ctx:
                self.world.act('%1', action='send', pane='%3', message='Go ahead.')
            self.assertEqual(str(ctx.exception), coordinator.COORDINATOR_USER_ASK_SEND)
            self.assertIsNotNone(store.ask('%3', peer_thread))

    def test_send_keeps_ask_or_approval_added_during_delivery(self):
        peer_thread = '1f8fad5b-d9cb-469f-a165-70867728950e'
        self.world.entries[2].update(thread=peer_thread, registry=True, codex_binding='open')
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        store = attention.Attention(Path(temporary) / 'attention.json')
        approval_status = {'state': 'Approval', 'approval': {'text': 'Run deploy?'}}
        self.world.act('%1', action='claim')

        with patch.object(attention, 'STORE', store):
            base_send = self.world.send

            # 1. A reply ask arriving during delivery (with no ask before) stays and is not cleared.
            def add_reply_ask(entry, message, state=None, *, sender=None):
                store.note_reply('%3', peer_thread, 'Newer?\n\nNext: Reply 2B.\n\nNeeds you: yes', 2, now=1010)
                return base_send(entry, message, state, sender=sender)

            with patch.object(self.world, 'send', side_effect=add_reply_ask):
                self.assertTrue(self.world.act('%1', action='send', pane='%3', message='Go ahead.')['sent'])
            current = store.ask('%3', peer_thread)
            self.assertIsNotNone(current)
            self.assertEqual(current['next'], 'Reply 2B.')

            # 2. An approval prompt appearing during delivery (with no ask before) stays and is not dismissed.
            store.asks.clear()
            store.seen.clear()
            store.quiet.clear()

            def add_approval(entry, message, state=None, *, sender=None):
                store.observe([self.world.entries[2]], lambda _: approval_status, lambda _: ('', None))
                return base_send(entry, message, state, sender=sender)

            with patch.object(self.world, 'send', side_effect=add_approval):
                self.assertTrue(self.world.act('%1', action='send', pane='%3', message='Go ahead.')['sent'])
            current = store.ask('%3', peer_thread)
            self.assertIsNotNone(current)
            self.assertEqual(current['kind'], 'approval')
            self.assertIsNone(store.seen.get('%3', {}).get('dismissed'))
            self.assertNotIn('%3', store.quiet)

    def test_send_refuses_a_target_that_moves_after_validation(self):
        for change in ({'tmux_session': '$1'}, {'transcript': 'new-chat.jsonl'}):
            with self.subTest(change=change):
                world = World()
                world.act('%1', action='claim')
                status = world.status

                def move_after_status(entry):
                    info = status(entry)
                    world.entries[1].update(change)
                    return info

                with patch.object(world, 'status', move_after_status), self.assertRaisesRegex(ValueError, 'Run tabs again'):
                    world.act('%1', action='send', pane='%2', message='go')
                self.assertEqual(world.sent, [])

    def test_send_rechecks_the_caller_mark_chat_and_target_state(self):
        for check in ('caller mark', 'caller chat', 'read-only target', 'Approval', 'Input needed', 'Unavailable', 'Unknown'):
            with self.subTest(check=check):
                world = World()
                world.act('%1', action='claim')
                snapshot = world.fresh()
                if check == 'caller mark':
                    world.entries[0].pop('coordinator')
                elif check == 'caller chat':
                    world.entries[0]['transcript'] = 'new-chat.jsonl'
                elif check == 'read-only target':
                    world.entries[1]['writable'] = False
                else:
                    world.fresh_status = lambda entry: {'state': check}
                with self.assertRaises(RuntimeError):
                    world.act('%1', entries=snapshot, action='send', pane='%2', message='go')
                self.assertEqual(world.sent, [])

    def test_mark_writes_require_a_current_caller_and_role(self):
        world = self.world
        snapshot = world.fresh()
        world.entries[0]['transcript'] = 'new-chat.jsonl'
        with self.assertRaisesRegex(RuntimeError, 'started a new chat'):
            world.act('%1', entries=snapshot, action='claim')
        world.act('%1', action='claim')
        snapshot = world.fresh()
        world.act('%1', action='release')
        for action in ('release', 'events'):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, 'not the coordinator'):
                world.act('%1', entries=snapshot, action=action, events='off')
        self.assertEqual(world.marked(), {})

    def test_row_uses_wall_clock_to_measure_time_since_finish(self):
        for seconds in (30, 120):
            with self.subTest(seconds=seconds):
                row = coordinator.row(self.world.entries[1], self.world.status, self.world.last_reply,
                                      finished=time.time() - seconds)
                self.assertAlmostEqual(row['finished_seconds_ago'], seconds, delta=1)

    def test_tabs_shows_what_a_tab_waits_on(self):
        self.world.act('%1', action='claim')
        self.world.states['%2'] = {'state': 'Approval', 'approval': {'id': 'a1', 'text': 'Bash command\nrm -r build'}}
        self.world.replies['%3'] = 'Which branch?\n\nNeeds you: yes'
        rows = {row['pane']: row for row in self.world.act('%1', action='tabs')['tabs']}
        self.assertEqual(rows['%2']['waits_on'], 'approval: Bash command · rm -r build')
        self.assertEqual(rows['%3']['waits_on'], 'its last reply asks the user')

    def test_reply_is_bounded_and_events_and_release_change_the_mark(self):
        self.world.act('%1', action='claim', events='needs')
        self.world.replies['%2'] = 'x' * (coordinator.MAX_REPLY + 5)
        result = self.world.act('%1', action='reply', pane='%2')
        self.assertEqual((len(result['reply']), result['truncated']), (coordinator.MAX_REPLY, True))
        self.world.replies['%2'] = 'Short reply'
        for cut in (True, False):
            with self.subTest(cut=cut):
                entries = self.world.fresh()
                _, result = coordinator.act({'action': 'reply', 'pane': '%2'}, entries[0], entries, fresh=self.world.fresh,
                                            lock=self.world.lock, run=self.world.tmux, status=self.world.status,
                                            fresh_status=self.world.fresh_status, send=self.world.send,
                                            last_reply=self.world.last_reply, timeline=lambda pane: {'finished': None},
                                            reply_cut=lambda entry, reply: cut)
                self.assertEqual((result['reply'], result['truncated']), ('Short reply', cut))
        self.assertEqual(self.world.act('%1', action='tabs')['events'], 'needs')
        self.world.act('%1', action='events', events='off')
        self.assertEqual(self.world.marked(), {'%1': 'off'})
        with self.assertRaisesRegex(ValueError, 'all, needs or off'):
            self.world.act('%1', action='events', events='loud')
        self.world.act('%1', action='release')
        self.assertEqual(self.world.marked(), {})

    def test_a_broken_mark_or_a_shell_is_no_coordinator(self):
        self.world.entries[0]['coordinator'] = 'loud'
        self.world.entries[1].update(coordinator='all', agent='shell')
        self.assertEqual(coordinator.marks(self.world.entries), {})

    def test_a_helper_cannot_claim_and_a_tmux_failure_is_reported(self):
        self.world.entries[1]['helper'] = 'reviewer'
        with self.assertRaisesRegex(ValueError, 'reviewer or advisor'):
            self.world.act('%2', action='claim')
        self.world.tmux.fail = True
        with self.assertRaisesRegex(RuntimeError, 'Could not change the coordinator mark'):
            self.world.act('%1', action='claim')
        self.assertEqual(self.world.marked(), {})


class BrowserRole(unittest.TestCase):
    def setUp(self):
        self.world = World()
        self.world.entries[1]['thread'] = 'thread-2'

    def test_new_claim_sends_rules_and_take_reports_the_replaced_pane(self):
        for take in (False, True):
            with self.subTest(take=take):
                if take:
                    self.world.act('%2', action='release')
                    self.world.act('%1', action='claim', events='off')
                self.assertEqual(self.world.change_role(mode='needs', take=take),
                                 {'coordinator': '%2', 'events': 'needs', 'sent': True,
                                  'replaced': '%1' if take else None})
                self.assertEqual(self.world.marked(), {'%2': 'needs'})
                pane, delivery = self.world.sent[-1]
                self.assertEqual(pane, '%2')
                self.assertRegex(delivery, r'\n\n\[Tether id [0-9a-f]{16}\]$')
                self.assertEqual(injected_prompts.strip_delivery_id(delivery),
                                 '[Tether] The user made this tab the coordinator of this session in Tether.\n'
                                 + coordinator.rules())
        self.assertEqual(len(self.world.sent), 2)

    def test_a_send_failure_restores_each_previous_mark(self):
        for mode in ('off', None):
            with self.subTest(previous_mode=mode):
                if mode:
                    self.world.act('%1', action='claim', events=mode)
                else:
                    self.world.act('%1', action='release')
                self.world.fail = RuntimeError('Terminal draft')
                with self.assertRaisesRegex(RuntimeError, 'Terminal draft'):
                    self.world.change_role(take=True)
                self.assertEqual(self.world.marked(), {'%1': mode} if mode else {})
                self.assertFalse(self.world.lock.locked())

    def test_take_has_to_be_explicit_and_the_error_names_the_tab(self):
        self.world.act('%1', action='claim')
        for agent in ('claude', 'shell'):
            self.world.entries[0]['agent'] = agent
            for take in (False, 1):
                with self.subTest(agent=agent, take=take), self.assertRaisesRegex(
                        ValueError, r'`tab 1` \(%1\) is the coordinator'):
                    self.world.change_role(take=take)
        self.assertEqual(self.world.marked(), {'%1': 'all'})
        self.assertEqual(self.world.sent, [])

    def test_stale_and_missing_threads_are_refused(self):
        for thread in ('old-thread', None):
            with self.subTest(thread=thread), self.assertRaisesRegex(ValueError, 'That tab started a new chat. Try again.'):
                self.world.change_role(thread=thread)
        self.assertEqual(self.world.marked(), {})
        self.assertEqual(self.world.sent, [])

    def test_reviewer_and_advisor_tabs_are_refused(self):
        for role in ({'helper': 'reviewer'}, {'role': 'advisor'}):
            with self.subTest(role=role):
                with patch.dict(self.world.entries[1], role), self.assertRaisesRegex(ValueError, 'reviewer or advisor'):
                    self.world.change_role(take=True)
        self.assertEqual(self.world.marked(), {})

    def test_a_tab_inside_a_task_cannot_claim_in_either_path(self):
        # A tab the user moved into a task has no helper flag (group_by user); the live record still refuses it.
        moved = json.dumps({'owner_pane': '%1', 'sent_at': 1, 'kind': 'helper', 'moved_by': 'user'})
        for field in ({'record': moved}, {'task': '%1'}):
            with self.subTest(field=field), patch.dict(self.world.entries[1], field):
                with self.assertRaisesRegex(ValueError, 'inside a task'):
                    self.world.change_role(take=True)
                with self.assertRaisesRegex(ValueError, 'inside a task'):
                    self.world.act('%2', action='claim', take=True)
        self.assertEqual(self.world.marked(), {})
        self.assertEqual(self.world.sent, [])
        own = json.dumps({'owner_pane': '%1', 'sent_at': 1, 'kind': 'own', 'moved_by': 'user'})
        with patch.dict(self.world.entries[1], record=own):
            self.assertEqual(self.world.change_role()['coordinator'], '%2')

    def test_claim_refuses_when_the_placement_cannot_be_confirmed(self):
        # A timed-out read, a missing pane and a record that does not parse all leave the placement unknown.
        for record in (OSError, LookupError, '{"kind": "helper", "owner_pane": "%1"', '{"kind": "helper"}'):
            with self.subTest(record=record), patch.dict(self.world.entries[1], record=record):
                with self.assertRaisesRegex(ValueError, 'could not confirm'):
                    self.world.change_role(take=True)
                with self.assertRaisesRegex(ValueError, 'could not confirm'):
                    self.world.act('%2', action='claim', take=True)
        self.assertEqual(self.world.marked(), {})
        self.assertEqual(self.world.sent, [])
        with patch.dict(self.world.entries[1], record=''):
            self.assertEqual(self.world.change_role()['coordinator'], '%2')

    def test_every_mark_value_is_known_to_the_record_guard(self):
        written = []
        for mode in coordinator.MODES:
            coordinator._set(lambda args, **_: written.append(args[-1]) or type('R', (), {'returncode': 0})(), '%2', mode)
        self.assertEqual(sorted(written), sorted(helper_tabs.COORDINATOR_MARKS))

    def test_mode_change_and_release_send_nothing(self):
        self.world.act('%2', action='claim')
        for mode in ('off', 'needs', None):
            with self.subTest(mode=mode):
                self.assertEqual(self.world.change_role(mode=mode),
                                 {'coordinator': '%2' if mode else None, 'events': mode,
                                  'sent': False, 'replaced': None})
                self.assertEqual(self.world.marked(), {'%2': mode} if mode else {})
        self.assertEqual(self.world.sent, [])

    def test_claim_refuses_prompts_unavailable_and_unknown_states(self):
        for state in ('Approval', 'Input needed', 'Unavailable', 'Unknown', None):
            with self.subTest(state=state):
                self.world.states['%2'] = state
                with self.assertRaises(RuntimeError):
                    self.world.change_role()
                self.assertEqual(self.world.marked(), {})
        self.assertEqual(self.world.sent, [])

    def test_refused_take_preserves_both_marks_and_the_old_queue(self):
        for state, writable in (('Approval', True), ('Input needed', True), ('Unknown', True), ('Idle', False)):
            with self.subTest(state=state, writable=writable):
                world = World()
                world.entries[1].update(thread='thread-2', writable=writable)
                world.act('%1', action='claim')
                world.run_turn('%3')
                queue = world.feed.queues['%1']
                queued = queue['events'].copy()
                self.assertEqual(len(queued), 1)
                world.states['%2'] = state
                tmux = world.tmux

                def observe_after_mark(*args, **kwargs):
                    result = tmux(*args, **kwargs)
                    world.tick(0)
                    return result

                with patch.object(world, 'tmux', side_effect=observe_after_mark), self.assertRaises(RuntimeError):
                    world.change_role(take=True)
                self.assertEqual(world.marked(), {'%1': 'all'})
                self.assertEqual(world.feed.queues['%1']['events'], queued)
                self.assertEqual(world.sent, [])

    def test_failed_browser_and_command_takeovers_keep_queued_reports(self):
        for claim in ('browser', 'command'):
            with self.subTest(claim=claim):
                world = World()
                world.entries[1]['thread'] = 'thread-2'
                world.act('%1', action='claim')
                world.run_turn('%3')
                queued = world.feed.queues['%1']['events'].copy()
                self.assertEqual(len(queued), 1)
                snapshots = []

                def fail_while_observing(*args, **kwargs):
                    snapshots.append(world.fresh())
                    self.assertNotIn('%1', coordinator.marks(snapshots[-1]))
                    world.tick(0, entries=snapshots[-1])
                    raise RuntimeError('Takeover failed.')

                tmux = world.tmux

                def fail_new_mark(args, **kwargs):
                    if args[1:5] == ['set-option', '-p', '-t', '%2']:
                        fail_while_observing()
                    return tmux(args, **kwargs)

                if claim == 'browser':
                    with patch.object(world, 'send', side_effect=fail_while_observing), self.assertRaisesRegex(
                            RuntimeError, 'Takeover failed'):
                        world.change_role(take=True)
                else:
                    # The command returns its rules to the caller. Its new tmux mark can fail before that reply.
                    with patch.object(world, 'tmux', side_effect=fail_new_mark), self.assertRaisesRegex(
                            RuntimeError, 'Takeover failed'):
                        world.act('%2', action='claim', take=True)
                self.assertEqual(world.marked(), {'%1': 'all'})
                self.assertEqual(world.feed.queues['%1']['events'], queued)
                world.tick(0, entries=snapshots[-1])  # discovery may still cache the temporary marks
                self.assertEqual(world.feed.queues['%1']['events'], queued)
                world.tick(coordinator.JOIN)
                self.assertEqual([pane for pane, _ in world.sent], ['%1'])

    def test_a_working_tab_can_be_claimed_and_gets_the_rules_held(self):
        # A held send waits for the turn to end, like the coordinator's own messages to a working tab.
        for state in ('Working', 'Idle'):
            with self.subTest(state=state):
                world = World()
                world.entries[1]['thread'] = 'thread-2'
                world.states['%2'] = state
                self.assertTrue(world.change_role(mode='all')['sent'])
                self.assertEqual(world.marked(), {'%2': 'all'})
                self.assertEqual(len(world.sent), 1)

    def test_claim_rejects_invalid_modes_and_unsupported_panes(self):
        with self.assertRaisesRegex(ValueError, 'all, needs or off'):
            self.world.change_role(mode='loud')
        for agent in ('shell', 'antigravity'):
            with self.subTest(agent=agent), patch.dict(self.world.entries[1], agent=agent):
                with self.assertRaisesRegex(ValueError, 'Claude or Codex'):
                    self.world.change_role()
        self.assertEqual(self.world.marked(), {})


class TurnOutcome(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / 'transcript.jsonl'
        self.latest = coordinator.Feed().latest_outcome
        # Most tests check kind, text and identity; test_open_marks_a_turn_in_progress checks `open`.
        self.outcome = lambda entry: {key: value for key, value in self.latest(entry).items() if key != 'open'}

    def fixture(self, agent, count=None, *, name=None):
        source = Path(__file__).parent / 'fixtures' / 'coordinator_failed' / f'{name or agent}.jsonl'
        self.path.write_bytes(b''.join(source.read_bytes().splitlines(keepends=True)[:count]))
        return tab('%2', agent=agent, transcript=str(self.path))

    def append(self, *records):
        with self.path.open('a') as stream:
            for row in records:
                stream.write(json.dumps(row) + '\n')

    def test_open_marks_a_turn_in_progress(self):
        # open: a reply of the turn arrived and the turn has not ended. A prompt with no reply (a local command,
        # a sign-in) is not open, so the feed treats the last outcome as old on first sight.
        for agent, name, count, expected in (
                ('claude', 'claude_shell', 6, False),   # a tool_use reply with no text keeps the old identity
                ('claude', 'claude_shell', None, False),
                ('claude', 'claude_local_command', None, False),
                ('claude', 'claude_peer', 7, True),     # final text, no turn_duration yet (Stop hooks run)
                ('codex', 'codex_task_complete', 3, True),  # task_started
                ('codex', 'codex_task_complete', None, False),
                ('codex', 'codex', None, False)):          # turn_aborted
            with self.subTest(name=name, count=count):
                self.assertIs(self.latest(self.fixture(agent, count, name=name))['open'], expected)

    def test_claude_api_error_has_a_new_identity_even_after_a_good_reply(self):
        entry = self.fixture('claude', 3)
        self.assertEqual(self.outcome(entry), {'kind': 'done', 'identity': 'prompt-1', 'text': 'Done.'})
        failed = self.fixture('claude', 5)
        self.assertEqual(self.outcome(failed), {'kind': 'failed', 'identity': 'prompt-2',
                                                'text': 'You have reached your usage limit.'})

    def test_claude_task_notification_starts_a_new_turn(self):
        for kind, text in (('failed', 'API Error: Authentication failed.'), ('done', 'Second result.')):
            with self.subTest(kind=kind):
                entry = self.fixture('claude', 3, name='claude_notifications')
                first = self.outcome(entry)
                self.assertEqual(first['kind'], 'done')
                entry = self.fixture('claude', None if kind == 'failed' else 6, name='claude_notifications')
                if kind == 'done':
                    self.append({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': text}]}})
                second = self.outcome(entry)
                self.assertEqual((second['kind'], second['text']), (kind, text))
                self.assertNotEqual(first['identity'], second['identity'])
                self.assertEqual((first['identity'], second['identity']), ('notice-1', 'notice-2'))

    def test_claude_hidden_inputs_start_answered_turns(self):
        for name, text in (('claude_peer', 'Peer message result.'),
                           ('claude_idle_notice', 'Idle notice result.')):
            with self.subTest(name=name):
                before = self.outcome(self.fixture('claude', 3, name=name))
                after = self.outcome(self.fixture('claude', name=name))
                self.assertEqual((before['kind'], before['text']), ('done', 'First result.'))
                self.assertEqual((after['kind'], after['text']), ('done', text))
                self.assertNotEqual(before['identity'], after['identity'])

    def test_claude_shell_input_changes_outcome_only_when_answered(self):
        name = 'claude_shell'
        before = self.outcome(self.fixture('claude', 3, name=name))
        self.assertEqual(self.outcome(self.fixture('claude', 7, name=name)), before)
        answered = self.outcome(self.fixture('claude', 8, name=name))
        self.assertEqual((answered['kind'], answered['text']), ('done', 'Shell command result.'))
        self.assertNotEqual(before['identity'], answered['identity'])
        self.assertEqual(self.outcome(self.fixture('claude', name=name)), answered)

    def test_claude_local_model_command_without_answer_keeps_last_outcome(self):
        name = 'claude_local_command'
        before = self.outcome(self.fixture('claude', 3, name=name))
        self.assertEqual((before['kind'], before['text']), ('done', 'First result.'))
        self.assertEqual(self.outcome(self.fixture('claude', name=name)), before)

    def test_claude_answered_shell_input_recovers_from_interrupt(self):
        name = 'claude_interrupt_shell'
        before = self.outcome(self.fixture('claude', 3, name=name))
        interrupted = self.outcome(self.fixture('claude', 7, name=name))
        self.assertIsNone(interrupted['kind'])
        self.assertEqual(self.outcome(self.fixture('claude', 12, name=name)), interrupted)
        answered = self.outcome(self.fixture('claude', name=name))
        self.assertEqual((answered['kind'], answered['text']), ('done', 'Shell command result.'))
        self.assertNotIn(answered['identity'], (before['identity'], interrupted['identity']))

    def test_claude_skill_command_starts_a_turn_when_claude_answers(self):
        # Real shape (Claude Code 2.1): the command record, then the skill text as isMeta, then the reply.
        for reply, kind in (({'type': 'assistant', 'uuid': 'r', 'message': {'content': [{'type': 'text', 'text': 'Shots pass.'}]}}, 'done'),
                            ({'type': 'assistant', 'uuid': 'r', 'isApiErrorMessage': True,
                              'message': {'content': [{'type': 'text', 'text': 'API Error: Overloaded.'}]}}, 'failed')):
            with self.subTest(kind=kind):
                entry = self.fixture('claude', 3)
                before = self.outcome(entry)
                self.append({'type': 'user', 'uuid': 'skill', 'message': {
                                'content': '<command-message>verify</command-message>\n<command-name>/verify</command-name>'}},
                            {'type': 'user', 'uuid': 'skill-text', 'isMeta': True, 'message': {'content': [{'type': 'text', 'text': 'Skill body.'}]}},
                            reply)
                after = self.outcome(entry)
                self.assertEqual((after['kind'], after['identity']), (kind, 'skill'))
                self.assertNotEqual(after['identity'], before['identity'])

    def test_claude_non_prompt_records_keep_the_turn_identity(self):
        entry = self.fixture('claude', 3)
        prompt = {'type': 'user', 'uuid': 'non-prompt', 'message': {'content': 'Text outside a turn.'}}
        self.append(*(dict(prompt, **{flag: True}) for flag in (
            'isMeta', 'isSidechain', 'isCompactSummary', 'isAutoCompactSummary')),
            dict(prompt, message={'content': [{'type': 'tool_result', 'content': 'Tool output.'},
                                             {'type': 'text', 'text': 'Tool context.'}]}))
        self.assertEqual(self.outcome(entry), {'kind': 'done', 'identity': 'prompt-1', 'text': 'Done.'})

    def test_claude_scheduled_fire_and_queued_prompt_start_turns(self):
        for prompt in (
                {'type': 'user', 'isMeta': True, 'turnOrigin': 'scheduled', 'scheduledTaskId': 'job',
                 'message': {'role': 'user', 'content': 'Check the job.'}},
                {'type': 'attachment', 'attachment': {'type': 'queued_command', 'prompt': 'Check the job.'}}):
            with self.subTest(kind=prompt['type']):
                entry = self.fixture('claude', 3)
                self.append({'type': 'user', 'message': {'content': '[Request interrupted by user]'}},
                            dict(prompt, uuid='next'),
                            {'type': 'assistant', 'message': {'content': 'Checked.'}})
                self.assertEqual(self.outcome(entry), {'kind': 'done', 'identity': 'next', 'text': 'Checked.'})

    def test_claude_system_error_recovery_and_user_interrupt(self):
        entry = self.fixture('claude', 5)
        self.append({'type': 'assistant', 'uuid': 'retry-reply',
                     'message': {'content': [{'type': 'text', 'text': 'Which branch?\nNeeds you: yes'}]}})
        self.assertEqual(self.outcome(entry), {'kind': 'asks', 'identity': 'prompt-2',
                                               'text': 'Which branch? Needs you: yes'})
        self.append({'type': 'system', 'subtype': 'api_error', 'content': 'Authentication failed.'})
        self.assertEqual(self.outcome(entry), {'kind': 'failed', 'identity': 'prompt-2',
                                               'text': 'Authentication failed.'})
        self.append({'type': 'user', 'uuid': 'interrupt', 'message': {'content': [
            {'type': 'text', 'text': '[Request interrupted by user for tool use]'}]}})
        self.assertIsNone(self.outcome(entry)['kind'])

    def test_claude_system_error_reads_the_notice_message(self):
        entry = self.fixture('claude', 2)
        self.append({'type': 'system', 'subtype': 'error', 'message': 'Invalid credentials.'},
                    {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'name': 'Read'}]}})
        self.assertEqual(self.outcome(entry), {'kind': 'failed', 'identity': 'prompt-1',
                                               'text': 'Invalid credentials.'})

    def codex_event(self, kind, **fields):
        return {'type': 'event_msg', 'payload': dict(type=kind, **fields)}

    def test_codex_terminal_error_then_retry_and_interruption(self):
        entry = self.fixture('codex', 3)
        self.append(self.codex_event('error', message='API Error: Authentication failed.'))
        self.assertEqual(self.outcome(entry), {'kind': 'failed', 'identity': 'turn-2',
                                               'text': 'API Error: Authentication failed.'})
        self.append(self.codex_event('task_complete', turn_id='turn-2', root_turn_id='turn-2',
                                     last_agent_message='Authenticated.'))
        self.assertEqual(self.outcome(entry), {'kind': 'done', 'identity': 'turn-2', 'text': 'Authenticated.'})
        self.append(self.codex_event('task_started', turn_id='turn-3', root_turn_id='turn-3'),
                    self.codex_event('turn_aborted', turn_id='turn-3', root_turn_id='turn-3', reason='interrupted'))
        self.assertIsNone(self.outcome(entry)['kind'])

    def test_codex_real_abort_shape_and_non_interrupt_reason(self):
        entry = self.fixture('codex')
        self.assertIsNone(self.outcome(entry)['kind'])
        self.append(self.codex_event('task_started', turn_id='turn-3', root_turn_id='turn-3'),
                    self.codex_event('turn_aborted', turn_id='turn-3', root_turn_id='turn-3', reason='error'))
        self.assertEqual(self.outcome(entry), {'kind': 'failed', 'identity': 'turn-3', 'text': 'Turn error.'})

    def test_codex_task_complete_with_error_reports_a_failed_turn(self):
        entry = self.fixture('codex', 2, name='codex_task_complete')
        self.assertEqual(self.outcome(entry), {'kind': 'done', 'identity': 'turn-1', 'text': 'Done.'})
        self.fixture('codex', name='codex_task_complete')
        self.assertEqual(self.outcome(entry), {'kind': 'failed', 'identity': 'turn-2',
                                               'text': 'The requested model is unavailable.'})
        error_text = 'API Error: You have hit your usage limit.'
        self.append(self.codex_event('task_started', turn_id='turn-3'),
                    self.codex_event('task_complete', turn_id='turn-3', last_agent_message=None,
                                     error={'message': error_text, 'codex_error_info': 'usage_limit_exceeded'}))
        self.assertEqual(self.outcome(entry), {'kind': 'failed', 'identity': 'turn-3', 'text': error_text})

    def test_codex_task_complete_with_null_reply_and_no_error_is_done(self):
        entry = self.fixture('codex', 3, name='codex_task_complete')
        self.append(self.codex_event('task_complete', turn_id='turn-2', root_turn_id='turn-2',
                                     last_agent_message=None))
        self.assertEqual(self.outcome(entry), {'kind': 'done', 'identity': 'turn-2', 'text': ''})

    def test_codex_abort_reports_only_failure_reasons(self):
        reasons = {'interrupted': None, 'replaced': None, 'review_ended': None, 'budget_limited': 'failed'}
        for reason, kind in reasons.items():
            with self.subTest(reason=reason):
                entry = self.fixture('codex', 3)
                self.assertIsNone(self.outcome(entry)['kind'])
                self.append(self.codex_event('turn_aborted', turn_id='turn-2', root_turn_id='turn-2', reason=reason))
                self.assertEqual(self.outcome(entry), {'kind': kind, 'identity': 'turn-2',
                                                       'text': 'Turn budget_limited.' if kind else ''})

    def test_transcript_is_read_only_when_its_signature_changes(self):
        entry = self.fixture('codex', 2)
        initial = self.outcome(entry)
        with patch('builtins.open', side_effect=AssertionError('opened unchanged transcript')):
            self.assertEqual(self.outcome(entry), initial)
        with self.path.open('rb+') as stream:
            content = stream.read()
            stream.seek(0)
            stream.write(content.replace(b'Done.', b'Next.'))
        metadata = self.path.stat()
        os.utime(self.path, ns=(metadata.st_atime_ns, metadata.st_mtime_ns + 1000000))
        self.assertEqual(self.outcome(entry)['text'], 'Next.')


class OutcomeCache(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(history, '_states', type(history._states)()))
        self.enterContext(patch.object(history, '_last_thrash_warning', None))

    def fixture(self, agent):
        path = Path(__file__).parent / 'fixtures' / 'coordinator_failed' / f'{agent}.jsonl'
        lines = path.read_bytes().splitlines(keepends=True)
        end = 3 if agent == 'claude' else 2
        return lines[:end], lines[end:]

    def tabs(self, agent, count, lines):
        entries = []
        for i in range(count):
            path = self.folder / f'{agent}-{i}.jsonl'
            path.write_bytes(b''.join(lines))
            entries.append(tab(f'%{i}', agent=agent, transcript=str(path)))
        return entries

    def assert_incremental_poll(self, agent, count, *, chat_reads=0):
        initial, appended = self.fixture(agent)
        entries = self.tabs(agent, count, initial)
        latest = coordinator.Feed().latest_outcome
        parser = f'_{agent}_turn'
        with patch.object(coordinator, parser, wraps=getattr(coordinator, parser)) as consume:
            for entry in entries:
                self.assertEqual(latest(entry)['text'], 'Done.')
            self.assertEqual(consume.call_count, count * len(initial))
            consume.reset_mock()
            self.read_chats(chat_reads)
            for entry in entries:
                with open(entry['transcript'], 'ab') as stream:
                    stream.writelines(appended)
            for entry in entries:
                self.assertEqual(latest(entry)['kind'], 'failed' if agent == 'claude' else None)
            self.assertEqual(consume.call_count, count * len(appended))

    def read_chats(self, count):
        for i in range(count):
            path = self.folder / f'chat-{i}.jsonl'
            path.write_text('{"text":"Chat message."}\n')
            history.read(path, list, lambda state, index, record: state.append(record['text']))

    def test_busy_polls_parse_only_appended_records(self):
        for agent in ('claude', 'codex'):
            for count in (13, 30):
                with self.subTest(agent=agent, count=count):
                    self.assert_incremental_poll(agent, count)

    def test_chat_reads_do_not_evict_coordinator_parsers(self):
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                self.assert_incremental_poll(agent, 5, chat_reads=21)

    def test_coordinator_reads_leave_the_shared_lru_unchanged(self):
        self.read_chats(21)
        before = list(history._states.items())
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                feed = coordinator.Feed()
                for entry in self.tabs(agent, 30, self.fixture(agent)[0]):
                    self.assertEqual(feed.latest_outcome(entry)['text'], 'Done.')
                self.assertEqual(list(history._states.items()), before)

    def test_truncation_and_same_size_rewrite_reset_the_parser(self):
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                feed = coordinator.Feed()
                initial, appended = self.fixture(agent)
                entry, = self.tabs(agent, 1, initial + appended)
                pane = entry['id']
                path = Path(entry['transcript'])
                self.assertEqual(feed.latest_outcome(entry)['kind'], 'failed' if agent == 'claude' else None)
                old_parser = feed.parsers[pane][1]
                path.write_bytes(b''.join(initial))
                outcome = feed.latest_outcome(entry)
                self.assertEqual((outcome['kind'], outcome['text']), ('done', 'Done.'))
                self.assertIsNot(feed.parsers[pane][1], old_parser)

                old_parser = feed.parsers[pane][1]
                before = path.stat()
                path.write_bytes(b''.join(initial).replace(b'Done.', b'Next.'))
                os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1000000))
                self.assertEqual(feed.latest_outcome(entry), dict(outcome, text='Next.'))
                self.assertIsNot(feed.parsers[pane][1], old_parser)

    def test_path_change_replaces_the_panes_only_parser(self):
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                feed = coordinator.Feed()
                first, second = self.tabs(agent, 2, self.fixture(agent)[0])
                pane = first['id']
                self.assertEqual(feed.latest_outcome(first)['text'], 'Done.')
                old_parser = feed.parsers[pane][1]
                second_path = Path(second['transcript'])
                second_path.write_bytes(second_path.read_bytes().replace(b'Done.', b'Next.'))
                self.assertEqual(feed.latest_outcome(dict(second, id=pane))['text'], 'Next.')
                self.assertEqual(set(feed.parsers), {pane})
                self.assertIsNot(feed.parsers[pane][1], old_parser)

    def test_observe_prunes_closed_panes(self):
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                feed = coordinator.Feed()
                entries = self.tabs(agent, 2, self.fixture(agent)[0])
                for entry in entries:
                    feed.latest_outcome(entry)
                remaining = entries[:1]
                feed.observe(remaining, None, None, feed.latest_outcome, lock=threading.Lock(),
                             fresh=lambda: remaining)
                self.assertEqual(set(feed.parsers), {remaining[0]['id']})
                self.assertEqual(set(feed.outcomes), {remaining[0]['id']})


class Feed(unittest.TestCase):
    def setUp(self):
        self.world = World()
        self.world.act('%1', action='claim')
        self.world.tick()

    def wait_for_send(self):
        self.world.tick(coordinator.JOIN)
        self.world.tick(coordinator.GAP)

    def test_a_finished_turn_reaches_the_coordinator_once(self):
        self.world.run_turn('%2')
        self.assertEqual(self.world.sent, [])   # more updates may follow
        self.wait_for_send()
        self.assertEqual(len(self.world.sent), 1)
        pane, text = self.world.sent[0]
        self.assertEqual(pane, '%1')
        self.assertTrue(text.startswith(coordinator.MARK + ' 1 tab update.'))
        self.assertIn('- `tab 2` (%2) finished: Fixed the login test. Needs you: no', text)
        self.wait_for_send()
        self.assertEqual(len(self.world.sent), 1)

    def test_a_sent_finished_report_stamps_its_tab_and_a_prompt_does_not(self):
        stamps = []   # B1244: the tab stops "Waiting on" once its finished turn reached the coordinator
        self.world.deliver = partial(self.world.deliver, reported=lambda *args: stamps.append(args))
        self.world.states['%3'] = {'state': 'Approval', 'approval': {'id': 'a1', 'text': 'Bash command\nls'}}
        self.world.tick()
        self.world.tick(coordinator.SETTLE)
        self.wait_for_send()
        self.assertEqual(len(self.world.sent), 1)
        self.assertEqual(stamps, [])
        self.world.run_turn('%2')
        self.wait_for_send()
        self.assertEqual(len(self.world.sent), 2)
        self.assertEqual([stamp[:2] for stamp in stamps], [('%2', '%1')])

    def test_a_codex_tab_and_a_claude_tab_join_in_one_message(self):
        self.world.replies['%3'] = 'Which branch?\n\nNeeds you: yes'
        self.world.run_turn('%2')
        self.world.run_turn('%3')
        self.wait_for_send()
        self.assertEqual(len(self.world.sent), 1)
        self.assertIn('2 tab updates', self.world.sent[0][1])
        self.assertIn('`tab 3` (%3) finished and asks the user: Which branch?', self.world.sent[0][1])

    def test_a_short_turn_and_another_session_give_no_update(self):
        self.world.states['%2'] = 'Working'
        self.world.tick()
        self.world.states['%2'] = 'Idle'
        self.world.tick(2)
        self.world.run_turn('%9')
        self.wait_for_send()
        self.assertEqual(self.world.sent, [])

    def test_helpers_report_to_their_owner_not_to_the_coordinator(self):
        self.world.entries[1]['helper'] = 'reviewer'
        self.world.entries[2]['role'] = 'advisor'
        self.world.run_turn('%2')
        self.world.run_turn('%3')
        self.wait_for_send()
        self.assertEqual(self.world.sent, [])

    def test_a_new_prompt_is_an_update_but_one_that_was_there_is_not(self):
        self.world.states['%3'] = {'state': 'Input needed', 'attention': {'id': 'q0', 'question': 'Old question?'}}
        self.world.entries.append(tab('%4'))
        self.world.states['%4'] = {'state': 'Approval', 'approval': {'id': 'a0', 'text': 'Bash command\nls'}}
        self.world.tick()   # first sight of %4: its prompt is already in the tabs list
        self.world.states['%2'] = {'state': 'Approval', 'approval': {'id': 'a1', 'text': 'Bash command\nrm -r build'}}
        self.world.tick()
        self.world.tick(coordinator.SETTLE)
        self.wait_for_send()
        text = self.world.sent[0][1]
        self.assertIn('`tab 2` (%2) waits on the user: approval: Bash command · rm -r build', text)
        self.assertIn('`tab 3` (%3) waits on the user: question: Old question?', text)   # new since the claim
        self.assertNotIn('%4', text)

    def test_needs_mode_drops_finished_turns_and_off_drops_all(self):
        self.world.act('%1', action='events', events='needs')
        self.world.run_turn('%2')
        self.world.replies['%3'] = 'Which branch?\n\nNeeds you: yes'
        self.world.run_turn('%3')
        self.wait_for_send()
        self.assertEqual(len(self.world.sent), 1)
        self.assertNotIn('%2', self.world.sent[0][1])
        self.assertIn('%3', self.world.sent[0][1])
        self.world.act('%1', action='events', events='off')
        self.world.run_turn('%3')
        self.wait_for_send()
        self.assertEqual(len(self.world.sent), 1)

    def test_the_update_waits_while_the_coordinator_works(self):
        self.world.run_turn('%2')
        self.world.states['%1'] = 'Working'
        self.wait_for_send()
        self.assertEqual(self.world.sent, [])
        self.world.states['%1'] = 'Idle'
        self.world.tick()
        self.assertEqual(len(self.world.sent), 1)

    def test_a_failed_send_keeps_the_update_and_tries_again_later(self):
        self.world.run_turn('%2')
        queue = self.world.feed.queues['%1']
        events = queue['events'].copy()
        self.world.fail = RuntimeError('The input box holds a draft.')
        self.wait_for_send()
        self.assertEqual(queue['events'], events)
        self.assertIsNotNone(queue['retry_at'])
        self.world.fail = None
        self.world.tick()
        self.assertEqual(self.world.sent, [])   # not before the retry time
        self.world.tick(coordinator.RETRY)
        self.assertEqual(len(self.world.sent), 1)

    def test_guarded_send_failure_keeps_the_updates_without_retry(self):
        for failure in (terminal.DraftUnverified(), terminal.DeliveryUncertain()):
            with self.subTest(failure=failure):
                world = World()
                world.act('%1', action='claim')
                world.tick()
                world.run_turn('%2')
                queue = world.feed.queues['%1']
                events = queue['events'].copy()
                with patch.object(world, 'deliver', wraps=world.deliver) as deliver, \
                        contextlib.redirect_stderr(io.StringIO()) as log:
                    world.fail = failure
                    world.tick(coordinator.JOIN)
                    world.fail = None
                    world.replies['%2'] = 'Second turn from tab 2.'
                    world.run_turn('%2')
                    world.run_turn('%3')
                    world.tick(coordinator.RETRY)
                    world.tick(coordinator.RETRY)
                deliver.assert_called_once()
                self.assertEqual(world.sent, [])
                self.assertEqual(queue['events'][:1], events)
                self.assertEqual([event['pane'] for event in queue['events']], ['%2', '%2', '%3'])
                self.assertEqual(queue['events'][1]['text'], 'Second turn from tab 2.')
                self.assertEqual(queue['delivery_error'], str(failure))
                self.assertIsNone(queue['retry_at'])
                self.assertIn(str(failure), log.getvalue())
                self.assertFalse(world.lock.locked())
                with patch.object(coordinator, 'FEED', world.feed):
                    self.assertEqual(world.act('%1', action='tabs')['delivery_error'], str(failure))
                    world.entries[0]['transcript'] = 'new-chat.jsonl'
                    self.assertNotIn('delivery_error', world.act('%1', action='tabs'))

    def test_a_tab_that_works_again_or_answered_prompt_is_not_reported(self):
        self.world.run_turn('%2')
        self.world.states['%3'] = {'state': 'Approval', 'approval': {'id': 'a1', 'text': 'Bash command\nls'}}
        self.world.tick()
        self.world.tick(coordinator.SETTLE)
        self.world.states['%2'] = 'Working'
        self.world.states['%3'] = 'Working'
        self.wait_for_send()
        self.assertEqual(self.world.sent, [])

    def test_a_paused_queue_keeps_only_the_newest_max_events_updates(self):
        world = self.world
        world.run_turn('%2')
        world.fail = terminal.DeliveryUncertain()
        with contextlib.redirect_stderr(io.StringIO()):
            self.wait_for_send()
        total = coordinator.MAX_EVENTS + 5
        for i in range(10, 10 + total):
            pane = f'%{i}'
            world.entries.append(tab(pane))
            world.run_turn(pane)
        self.assertEqual([event['pane'] for event in world.feed.queues['%1']['events']],
                         [f'%{i}' for i in range(10 + total - coordinator.MAX_EVENTS, 10 + total)])
        self.assertEqual(world.sent, [])

    def test_turning_events_back_on_resumes_delivery_with_queued_updates(self):
        for failure in (terminal.DraftUnverified(), terminal.DeliveryUncertain()):
            with self.subTest(failure=failure):
                world = World()
                world.act('%1', action='claim')
                world.run_turn('%2')
                world.fail = failure
                with contextlib.redirect_stderr(io.StringIO()):
                    world.tick(coordinator.JOIN)
                world.run_turn('%3')
                world.fail = None
                with patch.object(coordinator, 'FEED', world.feed):
                    world.act('%1', action='events', events='off')
                    world.tick(coordinator.JOIN)
                    self.assertEqual(world.sent, [])
                    self.assertEqual([e['pane'] for e in world.feed.queues['%1']['events']], ['%2', '%3'])
                    world.act('%1', action='events', events='all')
                    self.assertEqual(world.act('%1', action='tabs')['delivery_error'], str(failure))
                    world.tick(coordinator.JOIN)
                    self.assertNotIn('delivery_error', world.act('%1', action='tabs'))
                self.assertEqual(len(world.sent), 1)
                self.assertIn('`tab 2` (%2)', world.sent[0][1])
                self.assertIn('`tab 3` (%3)', world.sent[0][1])

    def test_resume_during_append_preserves_the_latest_update_from_each_tab(self):
        for pane, expected in (
                ('%3', ['- `tab 2` (%2) finished: First reply.', '- `tab 3` (%3) finished: Latest reply.']),
                ('%2', ['- `tab 2` (%2) finished: Latest reply.'])):
            with self.subTest(pane=pane):
                world = World()
                world.act('%1', action='claim')
                world.replies['%2'] = 'First reply.'
                world.run_turn('%2')
                world.fail = terminal.DeliveryUncertain()
                with contextlib.redirect_stderr(io.StringIO()):
                    world.tick(coordinator.JOIN)
                world.fail = None

                class ResumeOnAppend(list):
                    def append(self, event):
                        world.act('%1', action='events', events='all')
                        super().append(event)

                queue = world.feed.queues['%1']
                queue['events'] = ResumeOnAppend(queue['events'])
                world.replies[pane] = 'Latest reply.'
                with patch.object(coordinator, 'FEED', world.feed):
                    world.run_turn(pane)
                    world.tick(coordinator.JOIN)
                [(_, report)] = world.sent
                self.assertEqual(report.splitlines()[1:], expected)

    def test_resume_coalesces_four_distinct_completions_from_one_tab_like_normal_delivery(self):
        world = self.world
        replies = ['First turn.', 'Second turn.', 'Third turn.', 'Fourth turn.']
        world.replies['%2'] = replies[0]
        world.run_turn('%2')
        world.fail = terminal.DeliveryUncertain()
        with contextlib.redirect_stderr(io.StringIO()):
            self.wait_for_send()
        for reply in replies[1:]:
            world.replies['%2'] = reply
            world.run_turn('%2')
        self.assertEqual([event['text'] for event in world.feed.queues['%1']['events']], replies)

        world.fail = None
        with patch.object(coordinator, 'FEED', world.feed):
            world.act('%1', action='events', events='all')
        self.wait_for_send()

        [(_, report)] = world.sent
        self.assertEqual(report.splitlines()[1:], ['- `tab 2` (%2) finished: Fourth turn.'])

    def test_release_stops_the_feed(self):
        self.world.act('%1', action='release')
        self.world.run_turn('%2')
        self.wait_for_send()
        self.assertEqual(self.world.sent, [])

    def test_an_absent_or_restarting_coordinator_drops_its_updates_after_hold(self):
        for shell in (False, True):
            with self.subTest(shell=shell):
                world = World()
                world.act('%1', action='claim')
                world.run_turn('%2')
                if shell:
                    world.entries[0].update(agent='shell', writable=False)
                else:
                    world.entries.pop(0)
                world.tick()
                world.tick(599)
                self.assertTrue(world.feed.queues['%1']['events'])
                world.tick(1)
                self.assertEqual((world.sent, world.feed.queues), ([], {}))

    def test_an_absent_coordinator_can_return_to_its_queue(self):
        self.world.run_turn('%2')
        entry = self.world.entries.pop(0)
        self.world.tick(coordinator.JOIN)
        self.assertTrue(self.world.feed.queues['%1']['events'])
        self.world.entries.insert(0, entry)
        self.world.tick()
        self.assertIn('tab 2', self.world.sent[0][1])

    def test_a_coordinator_that_cannot_write_keeps_its_queue(self):
        self.world.run_turn('%2')
        self.world.entries[0]['writable'] = False
        self.world.tick(coordinator.JOIN)
        self.assertEqual(self.world.sent, [])
        self.assertTrue(self.world.feed.queues['%1']['events'])
        self.world.entries[0]['writable'] = True
        self.world.tick()
        self.assertIn('tab 2', self.world.sent[0][1])

    def test_shell_gap_keeps_the_queue_and_observes_work_in_the_same_session(self):
        for queued in (True, False):
            with self.subTest(queued=queued):
                world = World()
                world.entries[0]['transcript'] = 'same.jsonl'
                world.act('%1', action='claim')
                world.tick()
                if queued:
                    world.run_turn('%2')
                world.states['%3'] = 'Working'
                world.tick()
                world.entries[0].update(agent='shell', transcript=None, writable=False)
                world.tick(10)
                world.turns['%3'] = 1   # the turn that finishes in the gap
                world.states['%3'] = 'Idle'
                world.tick()
                world.tick(coordinator.SETTLE)
                self.assertEqual(world.sent, [])
                world.entries[0].update(agent='claude', transcript='same.jsonl', writable=True)
                world.tick(coordinator.JOIN)
                self.assertEqual(len(world.sent), 1)
                self.assertIn('tab 3', world.sent[0][1])
                self.assertEqual('tab 2' in world.sent[0][1], queued)

    def test_unbound_coordinator_keeps_its_queue_until_its_chat_returns(self):
        for middle in (dict(agent='claude', transcript=None, pending_conversation=True),
                       dict(agent='claude', transcript='pending.jsonl', pending_conversation=True),
                       dict(agent='codex', transcript=None)):
            with self.subTest(middle=middle):
                world = World()
                entry = world.entries[0]
                entry['agent'] = middle['agent']
                world.act('%1', action='claim')
                world.tick()
                world.run_turn('%2')
                bound = entry.copy()
                entry.update(agent='shell', transcript=None, writable=False)
                world.tick()
                entry.update(middle, writable=True)
                world.tick(coordinator.JOIN)
                self.assertEqual(world.sent, [])
                self.assertTrue(world.feed.queues['%1']['events'])
                entry.pop('pending_conversation', None)
                entry.update(bound)
                world.tick()
                self.assertEqual(len(world.sent), 1)
                self.assertIn('tab 2', world.sent[0][1])

    def test_unbound_coordinator_is_away_until_hold_expires(self):
        for middle in (dict(transcript='pending.jsonl', pending_conversation=True), dict(transcript=None)):
            with self.subTest(middle=middle):
                world = World()
                world.act('%1', action='claim')
                world.run_turn('%2')
                world.entries[0].update(middle)
                world.tick()
                world.tick(coordinator.HOLD - 1)
                self.assertTrue(world.feed.queues['%1']['events'])
                world.tick(1)
                self.assertEqual((world.sent, world.feed.queues), ([], {}))

    def test_delivery_retries_an_unbound_coordinator_seen_under_the_lock(self):
        for middle in (dict(transcript='pending.jsonl', pending_conversation=True), dict(transcript=None)):
            with self.subTest(middle=middle):
                world = World()
                world.act('%1', action='claim')
                world.run_turn('%2')
                snapshot = world.fresh()
                world.entries[0].update(middle)
                queue = world.feed.queues['%1']
                self.assertIsNone(world.deliver('%1', queue, queue['events']))
                world.tick(coordinator.JOIN, entries=snapshot)
                self.assertEqual(world.sent, [])
                self.assertTrue(world.feed.queues['%1']['events'])
                world.entries[0] = snapshot[0]
                world.tick()
                self.assertEqual(len(world.sent), 1)

    def test_unbound_source_keeps_its_previous_turn_state(self):
        for middle in (dict(transcript='pending.jsonl', pending_conversation=True), dict(transcript=None)):
            with self.subTest(middle=middle):
                world = World()
                world.act('%1', action='claim')
                world.tick()
                world.states['%2'] = 'Working'
                world.tick()
                bound = world.entries[1].copy()
                world.entries[1].update(middle)
                world.states['%2'] = 'Unknown'
                world.tick(coordinator.MINIMUM_WORK)
                world.entries[1] = bound
                world.states['%2'] = 'Idle'
                world.turns['%2'] = 1
                world.tick()
                world.tick(coordinator.SETTLE)
                world.tick(coordinator.JOIN)
                self.assertEqual(len(world.sent), 1)
                self.assertIn('tab 2', world.sent[0][1])

    def test_unbound_source_keeps_its_queued_update(self):
        for middle in (dict(transcript='pending.jsonl', pending_conversation=True), dict(transcript=None)):
            with self.subTest(middle=middle):
                world = World()
                world.act('%1', action='claim')
                world.run_turn('%2')
                bound = world.entries[1].copy()
                world.entries[1].update(middle)
                world.tick(coordinator.JOIN)
                self.assertEqual(world.sent, [])
                world.entries[1] = bound
                world.tick()
                self.assertEqual(len(world.sent), 1)
                self.assertIn('tab 2', world.sent[0][1])

    def test_release_drops_an_existing_queue_immediately(self):
        for paused in (False, True):
            with self.subTest(paused=paused):
                world = World()
                world.act('%1', action='claim')
                world.run_turn('%2')
                if paused:
                    world.fail = terminal.DeliveryUncertain()
                    with contextlib.redirect_stderr(io.StringIO()):
                        world.tick(coordinator.JOIN)
                world.act('%1', action='release')
                world.tick(0)
                self.assertEqual((world.sent, world.feed.queues), ([], {}))

    def test_a_new_chat_after_a_shell_gap_drops_the_previous_chats_queue(self):
        self.world.entries[0]['transcript'] = 'first.jsonl'
        self.world.run_turn('%2')
        self.world.entries[0].update(agent='shell', transcript=None, writable=False)
        self.world.tick()
        self.assertTrue(self.world.feed.queues['%1']['events'])
        self.world.entries[0].update(agent='claude', transcript='another.jsonl', writable=True)
        self.world.tick(0)
        self.assertEqual(self.world.sent, [])
        self.assertFalse(self.world.feed.queues.get('%1', {}).get('events'))

    def test_failure_is_reported_once_per_turn_without_a_working_tick(self):
        for identity in ('first-failure', 'second-failure'):
            self.world.outcomes['%2'] = {'kind': 'failed', 'text': 'Check your credentials.', 'identity': identity}
            self.world.tick(coordinator.SETTLE)
            self.wait_for_send()
            count = 1 if identity == 'first-failure' else 2
            self.assertEqual(len(self.world.sent), count)
            self.assertIn('failed: Check your credentials.', self.world.sent[-1][1])
            self.wait_for_send()
            self.assertEqual(len(self.world.sent), count)

    def test_a_failure_from_before_the_first_sight_is_not_reported(self):
        # A server restart and a new claim both see the tabs for the first time; an old failure is no update.
        for restart in (False, True):
            with self.subTest(restart=restart):
                world = World()
                world.outcomes['%2'] = {'kind': 'failed', 'text': 'Old failure.', 'identity': 'old'}
                if restart:
                    world.act('%1', action='claim')
                    world.feed = coordinator.Feed(clock=lambda: world.now)
                else:
                    world.tick()
                    world.act('%1', action='claim')
                world.tick()
                world.tick(coordinator.SETTLE)
                world.tick(coordinator.JOIN)
                world.tick(coordinator.GAP)
                self.assertEqual(world.sent, [])
                world.outcomes['%2'] = {'kind': 'failed', 'text': 'New failure.', 'identity': 'new'}
                world.tick(coordinator.SETTLE)
                world.tick(coordinator.JOIN)
                world.tick(coordinator.GAP)
                self.assertEqual(len(world.sent), 1)
                self.assertIn('failed: New failure.', world.sent[0][1])

    def test_first_idle_after_an_unknown_or_unavailable_read_seeds_the_old_turn(self):
        for first in ('Unknown', 'Unavailable'):
            with self.subTest(first=first):
                world = World()
                world.outcomes['%2'] = {'kind': 'failed', 'text': 'Old failure.', 'identity': 'old'}
                world.states['%2'] = first
                world.act('%1', action='claim')
                world.tick()
                world.states['%2'] = 'Idle'
                world.tick()
                world.tick(coordinator.SETTLE)
                world.tick(coordinator.JOIN)
                self.assertEqual(world.sent, [])

    def test_first_working_after_an_unknown_read_reports_the_turn_when_it_ends(self):
        world = World()
        world.states['%2'] = 'Unknown'
        world.act('%1', action='claim')
        world.tick()
        world.states['%2'] = 'Working'
        world.outcomes['%2'] = {'kind': 'done', 'text': 'Partial text.', 'identity': 'new', 'open': True}
        world.tick()
        world.outcomes['%2'] = {'kind': 'done', 'text': 'Finished text.', 'identity': 'new'}
        world.states['%2'] = 'Idle'
        world.tick(coordinator.MINIMUM_WORK)
        world.tick(coordinator.SETTLE)
        world.tick(coordinator.JOIN)
        self.assertEqual(len(world.sent), 1)
        self.assertIn('finished: Finished text.', world.sent[0][1])

    def test_a_turn_running_at_first_sight_is_reported_when_it_ends(self):
        # The real parsers fix a turn's identity when it starts, so first sight during the turn sees its identity.
        for restart in (False, True):
            with self.subTest(restart=restart):
                world = World()
                world.states['%2'] = 'Working'
                world.outcomes['%2'] = {'kind': 'done', 'text': 'Partial text.', 'identity': 'running', 'open': True}
                if restart:
                    world.act('%1', action='claim')
                    world.feed = coordinator.Feed(clock=lambda: world.now)
                else:
                    world.tick()
                    world.act('%1', action='claim')
                world.tick()
                world.tick(coordinator.MINIMUM_WORK)
                world.outcomes['%2'] = {'kind': 'done', 'text': 'Finished text.', 'identity': 'running'}
                world.states['%2'] = 'Idle'
                world.tick()
                world.tick(coordinator.SETTLE)
                world.tick(coordinator.JOIN)
                world.tick(coordinator.GAP)
                self.assertEqual(len(world.sent), 1)
                self.assertIn('finished: Finished text.', world.sent[0][1])

    def test_first_known_running_state_reports_an_immediate_outcome(self):
        for state in ('Working', 'Approval', 'Input needed'):
            for kind, word in (('failed', 'failed'), ('done', 'finished')):
                with self.subTest(state=state, kind=kind):
                    world = World()
                    world.act('%1', action='claim')
                    world.states['%2'] = 'Unknown'
                    world.tick()
                    world.states['%2'] = state
                    world.tick(0)
                    world.outcomes['%2'] = {'kind': kind, 'text': 'Turn result.', 'identity': 'new'}
                    world.states['%2'] = 'Idle'
                    world.tick(0)
                    world.tick(coordinator.SETTLE)
                    world.tick(coordinator.JOIN)
                    world.tick(coordinator.GAP)
                    self.assertEqual(len(world.sent), 1)
                    self.assertIn(f'{word}: Turn result.', world.sent[0][1])

    def test_first_sight_of_a_waiting_tab_reports_no_old_turn(self):
        # A sign-in or approval prompt on first sight is not a new turn. Only an outcome identity that differs
        # from the one at first sight is reported.
        # A transcript with no closing record (no turn_duration, a Codex turn that ends on an error) still reads
        # as open, so open alone is no evidence that a turn runs.
        cases = [(state, kind, False) for state in ('Input needed', 'Approval', 'Working') for kind in ('done', 'failed')]
        cases += [(state, kind, True) for state in ('Input needed', 'Approval') for kind in ('done', 'failed')]
        for state, kind, still_open in cases:
                with self.subTest(state=state, kind=kind, open=still_open):
                    world = World()
                    world.act('%1', action='claim')
                    world.outcomes['%2'] = {'kind': kind, 'text': 'Old turn.', 'identity': 'old', 'open': still_open}
                    world.states['%2'] = 'Unknown'
                    world.tick()
                    world.states['%2'] = state
                    world.tick(0)
                    world.states['%2'] = 'Idle'
                    world.tick(0)
                    world.tick(coordinator.SETTLE)
                    world.tick(coordinator.JOIN)
                    world.tick(coordinator.GAP)
                    self.assertEqual([text for _, text in world.sent if 'Old turn.' in text], [])

    def test_first_sight_with_real_transcripts_reports_only_a_changed_outcome(self):
        # Real parsers: transcripts with no closing record read as open. A prompt that closes with the transcript
        # unchanged sends nothing. A turn that was running at the prompt and then ends is reported.
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = Path(__file__).parent / 'fixtures' / 'coordinator_failed'
        lines = lambda name, count: b''.join((source / f'{name}.jsonl').read_bytes().splitlines(keepends=True)[:count])
        codex_error = json.dumps({'type': 'event_msg', 'payload': {
            'type': 'error', 'turn_id': 'turn-2', 'root_turn_id': 'turn-2', 'message': 'Usage limit.'}}).encode() + b'\n'
        codex_done = json.dumps({'type': 'event_msg', 'payload': {
            'type': 'task_complete', 'turn_id': 'turn-2', 'root_turn_id': 'turn-2',
            'last_agent_message': 'Turn result.'}}).encode() + b'\n'
        cases = (
            ('claude reply, no turn_duration', 'claude', lines('claude_peer', 7), b'', 0),
            ('claude api error, no turn_duration', 'claude', lines('claude', 5), b'', 0),
            ('codex ends on error', 'codex', lines('codex', 3) + codex_error, b'', 0),
            ('codex turn runs at the prompt', 'codex', lines('codex', 3), codex_done, 1),
        )
        for name, agent, before, after, reports in cases:
            for state in ('Input needed', 'Approval'):
                with self.subTest(name=name, state=state):
                    path = folder / f'{agent}-{state[0]}-{len(before)}.jsonl'
                    path.write_bytes(before)
                    world = World()
                    real = coordinator.Feed(clock=lambda: world.now).latest_outcome
                    world.outcome = lambda entry: real(dict(entry, agent=agent, transcript=str(path)))
                    world.act('%1', action='claim')
                    world.states['%2'] = state
                    world.tick()
                    with path.open('ab') as stream:
                        stream.write(after)
                    world.states['%2'] = 'Idle'
                    world.tick(0)
                    world.tick(coordinator.SETTLE)
                    world.tick(coordinator.JOIN)
                    world.tick(coordinator.GAP)
                    self.assertEqual(len(world.sent), reports)

    def test_failed_turn_waits_for_idle_to_settle(self):
        self.world.states['%2'] = 'Working'
        self.world.outcomes['%2'] = {'kind': 'failed', 'text': 'Rate limit reached.', 'identity': 'failed'}
        self.world.tick()
        self.world.states['%2'] = 'Idle'
        self.world.tick()
        self.world.tick(coordinator.SETTLE - 1)
        self.assertFalse(self.world.feed.queues.get('%1', {}).get('events'))
        self.world.tick(1)
        self.wait_for_send()
        self.assertIn('failed: Rate limit reached.', self.world.sent[0][1])

    def test_report_words_and_mode_matrix(self):
        words = {'done': 'finished', 'asks': 'finished and asks the user',
                 'needs': 'waits on the user', 'failed': 'failed'}
        for mode, allowed in (('all', set(words)), ('needs', {'asks', 'needs', 'failed'}), ('off', set())):
            for kind, word in words.items():
                with self.subTest(mode=mode, kind=kind):
                    event = {'kind': kind, 'name': 'worker', 'pane': '%2', 'text': 'Example'}
                    self.assertIn(f'{word}: Example', coordinator.message([event], mode))
                    self.assertEqual(coordinator.wanted(event, mode), kind in allowed)
        self.assertIn('needs: tabs that wait on the user or failed', coordinator.rules())


    # Delivery checks everything again: a check made when the update was queued may be out of date.
    def test_a_changed_report_setting_applies_to_queued_updates(self):
        for mode in ('off', 'needs'):
            with self.subTest(mode=mode):
                self.world.act('%1', action='events', events='all')
                self.world.run_turn('%2')
                self.world.act('%1', action='events', events=mode)
                self.wait_for_send()
                self.assertEqual(self.world.sent, [])

    def test_a_coordinator_that_moves_after_the_snapshot_gets_no_report(self):
        for change in ({'tmux_session': '$1'}, {'transcript': 'new-chat.jsonl'}):
            with self.subTest(change=change):
                world = World()
                world.act('%1', action='claim')
                world.run_turn('%2')
                snapshot = world.fresh()
                world.entries[0].update(change)
                world.tick(coordinator.JOIN, entries=snapshot)
                self.assertEqual((world.sent, world.feed.queues), ([], {}))

    def test_a_coordinator_that_releases_or_turns_reports_off_after_the_snapshot_gets_no_report(self):
        for change in ({'action': 'release'}, {'action': 'events', 'events': 'off'}):
            with self.subTest(change=change):
                world = World()
                world.act('%1', action='claim')
                world.run_turn('%2')
                snapshot = world.fresh()
                world.act('%1', **change)
                world.tick(coordinator.JOIN, entries=snapshot)
                self.assertEqual(world.sent, [])
                self.assertFalse(any(queue['events'] for queue in world.feed.queues.values()))

    def test_needs_mode_set_after_the_snapshot_sends_only_the_request(self):
        self.world.run_turn('%2')
        self.world.replies['%3'] = 'Which branch?\n\nNeeds you: yes'
        self.world.run_turn('%3')
        snapshot = self.world.fresh()
        self.world.act('%1', action='events', events='needs')
        self.world.tick(coordinator.JOIN, entries=snapshot)
        self.assertEqual(len(self.world.sent), 1)
        self.assertIn('Reports are set to "needs"', self.world.sent[0][1])
        self.assertIn('%3', self.world.sent[0][1])
        self.assertNotIn('%2', self.world.sent[0][1])

    def test_working_clears_a_finished_event_even_before_the_send_window(self):
        self.world.run_turn('%2')
        queue = self.world.feed.queues['%1']
        self.assertEqual(len(queue['events']), 1)
        self.world.states['%2'] = 'Working'
        self.world.tick(1)
        self.assertEqual(queue['events'], [])
        self.world.states['%2'] = 'Idle'
        self.world.tick(1)  # this turn is too short for its own report
        self.wait_for_send()
        self.assertEqual(self.world.sent, [])

    def test_delivery_rebuilds_a_queued_turn_and_applies_the_current_mode(self):
        cases = (
            ('all', 'done', 'done', 'finished'),
            ('all', 'done', 'asks', 'finished and asks the user'),
            ('needs', 'asks', 'done', None),
            ('all', 'done', 'failed', 'failed'),
            ('needs', 'done', 'failed', 'failed'),
            ('all', 'done', None, None),
        )
        for mode, previous, current, word in cases:
            with self.subTest(mode=mode, previous=previous, current=current):
                world = World()
                world.act('%1', action='claim')
                world.tick()   # first sight: the turn below is new
                world.outcomes['%2'] = {'kind': previous, 'text': 'First turn.', 'identity': 'first'}
                world.run_turn('%2')
                world.act('%1', action='events', events=mode)
                world.replies['%2'] = 'Second turn.\nNeeds you: ' + ('yes' if current == 'asks' else 'no')
                # The next short turn finishes before the read under the delivery lock.
                def next_turn(entry):
                    outcome = {'kind': current, 'text': 'Second turn.', 'identity': 'second'}
                    world.outcomes[entry['id']] = outcome
                    return outcome

                with patch.object(world, 'delivery_outcome', side_effect=next_turn):
                    world.tick(coordinator.JOIN)
                if word:
                    self.assertEqual(len(world.sent), 1)
                    self.assertIn(f'{word}: Second turn.', world.sent[0][1])
                    self.assertNotIn('First turn.', world.sent[0][1])
                else:
                    self.assertEqual(world.sent, [])
                self.assertEqual(world.feed.queues['%1']['events'], [])
                world.tick(coordinator.JOIN + coordinator.GAP)
                self.assertEqual(len(world.sent), int(bool(word)))

    def test_a_prompt_that_changed_is_not_reported_as_the_old_one(self):
        self.world.states['%2'] = {'state': 'Approval', 'approval': {'id': 'a1', 'text': 'Bash command\nrm -r build'}}
        self.world.tick()
        self.world.tick(coordinator.SETTLE)     # approval a1 is queued
        self.world.tick(coordinator.JOIN - 3)
        self.world.states['%2'] = {'state': 'Input needed', 'attention': {'id': 'q1', 'question': 'Which branch?'}}
        self.world.tick(3)                      # the flush time, before question q1 settles
        self.assertEqual(self.world.sent, [])
        self.wait_for_send()
        self.assertEqual(len(self.world.sent), 1)
        self.assertNotIn('rm -r build', self.world.sent[0][1])
        self.assertIn('Which branch?', self.world.sent[0][1])

    def test_delivery_keeps_a_queued_approval_when_only_the_instance_changes(self):
        approval = {'id': 'a1', 'text_id': 'text1', 'text': 'Bash command\nls'}
        self.world.states['%2'] = {'state': 'Approval', 'approval': approval}
        self.world.tick()
        self.world.tick(coordinator.SETTLE)
        self.assertEqual(len(self.world.feed.queues['%1']['events']), 1)
        approval['id'] = 'a2'
        self.world.tick(coordinator.JOIN)
        self.assertEqual(len(self.world.sent), 1)
        self.assertIn('approval: Bash command · ls', self.world.sent[0][1])

    def approval(self, pane, command):
        """A Codex or fallback approval: it has no id, so only its content tells two prompts apart."""
        self.world.states[pane] = {'state': 'Approval', 'approval': {'id': None, 'text': 'Bash command\n' + command}}

    def test_a_prompt_without_an_id_that_changed_is_not_reported_as_the_old_one(self):
        self.approval('%2', 'OLD command')
        self.world.tick()
        self.world.tick(coordinator.SETTLE)     # OLD is queued
        self.world.tick(coordinator.JOIN - 3)
        self.approval('%2', 'NEW command')
        self.world.tick(3)                      # the flush time, before NEW settles
        self.assertEqual(self.world.sent, [])
        self.wait_for_send()
        self.assertEqual(len(self.world.sent), 1)
        self.assertNotIn('OLD command', self.world.sent[0][1])
        self.assertIn('NEW command', self.world.sent[0][1])

    def test_a_second_prompt_without_an_id_is_reported_and_the_same_one_is_not(self):
        self.approval('%2', 'OLD command')
        self.world.tick()
        self.world.tick(coordinator.SETTLE)
        self.wait_for_send()
        self.assertIn('OLD command', self.world.sent[-1][1])
        for command, count in (('OLD command', 1), ('NEW command', 2)):
            self.world.states['%2'] = 'Unknown'
            self.world.tick()
            self.approval('%2', command)
            self.world.tick()
            self.world.tick(coordinator.SETTLE)
            self.wait_for_send()
            self.assertEqual(len(self.world.sent), count)
        self.assertIn('NEW command', self.world.sent[-1][1])

    def test_a_prompt_that_only_wraps_again_gives_one_report(self):
        self.approval('%2', 'ls -a')
        self.world.tick()
        self.world.tick(coordinator.SETTLE)
        self.wait_for_send()
        self.world.states['%2']['approval']['text'] = 'Bash command ls\n-a'   # the pane is wider or narrower now
        self.world.tick()
        self.world.tick(coordinator.SETTLE)
        self.wait_for_send()
        self.assertEqual(len(self.world.sent), 1)

    def test_prompt_identity_uses_the_id_else_the_kind_and_content(self):
        identity = coordinator.prompt_identity
        self.assertIsNone(identity({'state': 'Idle'}))
        self.assertEqual(identity({'state': 'Approval', 'approval': {'id': 'a1', 'text': 'x'}}),
                         identity({'state': 'Approval', 'approval': {'id': 'a1', 'text': 'y'}}))
        same = {identity({'state': 'Approval', 'approval': {'id': None, 'text': text, 'options': [text]}})
                for text in ('Bash command ls  -a', 'Bash command\nls -a', 'Bash command\tls -a', ' Bash command\r\n ls -a\n')}
        self.assertEqual(len(same), 1)
        self.assertNotEqual(identity({'state': 'Approval', 'approval': {'id': None, 'text': 'ls'}}),
                            identity({'state': 'Approval', 'approval': {'id': None, 'text': 'rm'}}))
        self.assertNotEqual(identity({'state': 'Approval', 'approval': {'text': 'ls'}}),
                            identity({'state': 'Input needed', 'attention': {'text': 'ls'}}))

    def test_a_tab_of_unknown_state_keeps_its_update(self):
        self.world.run_turn('%2')
        for state in ('Unknown', 'Unavailable'):
            self.world.states['%2'] = state
            self.wait_for_send()
            self.assertEqual(self.world.sent, [])
        self.world.states['%2'] = 'Idle'
        self.world.tick()
        self.assertEqual(len(self.world.sent), 1)
        self.assertIn('%2', self.world.sent[0][1])

    def test_a_coordinator_that_moves_or_starts_a_new_chat_drops_its_updates(self):
        for change in ({'tmux_session': '$1'}, {'transcript': 'new-chat.jsonl'}):
            with self.subTest(change=change):
                world = self.world = World()
                world.act('%1', action='claim')
                world.tick()
                world.run_turn('%2')
                world.entries[0].update(change)
                world.entries.append(tab('%4', coordinator='all'))  # a new coordinator in session $0
                self.wait_for_send()
                self.assertEqual([pane for pane, _ in world.sent], [])

    def test_a_tab_that_moves_or_starts_a_new_chat_is_not_reported(self):
        for change in ({'tmux_session': '$1'}, {'transcript': 'new-chat.jsonl'}, {'helper': 'reviewer'}):
            with self.subTest(change=change):
                world = self.world = World()
                world.act('%1', action='claim')
                world.tick()
                world.run_turn('%2')
                world.entries[1].update(change)
                self.wait_for_send()
                self.assertEqual(world.sent, [])

    def test_a_coordinator_found_busy_under_the_send_lock_gets_the_update_later(self):
        self.world.run_turn('%2')
        self.world.busy = True
        self.wait_for_send()
        self.assertEqual(self.world.sent, [])
        self.world.busy = False
        self.world.tick()
        self.assertEqual(len(self.world.sent), 1)


class PromptReplay(unittest.TestCase):
    fixtures = Path(__file__).with_name('fixtures')
    codex = fixtures / 'codex_0.172.0_app_signin'

    def setUp(self):
        self.enterContext(patch.object(terminal, '_attention_seen', {}))
        self.enterContext(patch.object(terminal, 'capture_quota_notices'))
        self.enterContext(patch.object(terminal, 'transcript_busy', return_value=True))
        self.enterContext(patch.object(claude_hooks, 'codex_live', return_value=None))
        self.enterContext(patch.object(terminal, 'claude_registry', return_value={'status': 'busy'}))
        self.enterContext(own_time(terminal, monotonic=lambda: self.world.now))
        self.start_feed()

    def start_feed(self):
        terminal._attention_seen.clear()
        self.world = World()
        self.world.act('%1', action='claim')
        self.world.tick()

    def poll(self, pane, frame, seconds=2):
        entry = next(entry for entry in self.world.entries if entry['id'] == pane)

        def capture(argv, **kwargs):
            self.assertEqual(argv, [paths.TMUX, 'capture-pane', '-e', '-p', '-t', pane])
            return SimpleNamespace(stdout=frame)

        self.world.now += seconds
        info = terminal.live_status(entry, capture)
        self.world.states[pane] = info
        self.world.tick(0)
        return info

    def replay(self, pane, frames, seconds, samples_per_frame=1, interval=2):
        for index in range(seconds // interval):
            self.poll(pane, frames[index // samples_per_frame % len(frames)], interval)

    def test_codex_sign_in_reports_once_across_ten_minutes_of_redraws(self):
        frames = [(self.codex / f'calling-{glyph}.ansi').read_text() for glyph in ('bullet', 'circle')]
        # Fast polls see each flip. Polls that miss repaints can read the same glyph for several seconds.
        for interval, samples_per_frame in ((3, 1), (2, 12)):
            with self.subTest(interval=interval, samples_per_frame=samples_per_frame):
                self.start_feed()
                self.replay('%3', frames, 600, samples_per_frame, interval)
                self.assertEqual(len(self.world.sent), 1)
                _, report = self.world.sent[0]
                self.assertIn('waits on the user: question: Sign in to this app in your browser', report)
                next_prompt = frames[0].replace('GitHub', 'Example App')
                self.replay('%3', [next_prompt], 50)
                self.assertEqual(len(self.world.sent), 2)

    def test_claude_question_keeps_its_alert_across_resize_and_transcript_recovery(self):
        source = self.fixtures / 'claude_2.1.329_ask'
        frames = [(source / f'q2-{width}.ansi').read_text() for width in (120, 22)]
        with patch.object(terminal, '_open_claude_ask', return_value=None) as lookup:
            self.replay('%2', frames, 180, samples_per_frame=12)
            self.assertEqual(len(self.world.sent), 1)
            self.assertIn('question: Which color do you pick?', self.world.sent[0][1])
            old_id = coordinator.prompt_identity(self.world.states['%2'])
            lookup.return_value = {
                'id': 'color-ask', 'questions': [{
                    'header': 'Color', 'question': 'Which color do you pick?', 'multi': False,
                    'options': [{'label': 'Red', 'description': 'Warm color'},
                                {'label': 'Blue', 'description': 'Cool color'}],
                }],
            }
            self.replay('%2', frames, 60, samples_per_frame=12)
            self.assertTrue(self.world.states['%2']['attention']['menu_verified'])
            self.assertEqual(coordinator.prompt_identity(self.world.states['%2']), old_id)
            self.assertEqual(len(self.world.sent), 1)

    def test_same_prompt_reports_again_after_settled_work(self):
        frame = (self.codex / 'calling-bullet.ansi').read_text()
        working = (self.fixtures / 'codex_0.170.0_working/working_tool.ansi').read_text()
        self.replay('%3', [frame], 50)
        self.assertEqual(len(self.world.sent), 1)
        prompt = self.world.states['%3']['attention']
        self.assertIs(prompt['menu_verified'], False)
        self.assertNotIn('options', prompt)
        # An incomplete repaint has no verified prompt identity. The open rollout still says Working.
        partial = '\n'.join(frame.splitlines()[:-4])
        info = self.poll('%3', partial)
        self.assertEqual(info['state'], 'Working')
        self.assertIsNone(coordinator.prompt_identity(info))
        self.replay('%3', [frame], 50)
        self.assertEqual(len(self.world.sent), 1)
        self.assertEqual(self.poll('%3', working)['state'], 'Working')
        self.assertEqual(self.poll('%3', working, coordinator.SETTLE + 1)['state'], 'Working')
        self.replay('%3', [frame], 50)
        self.assertEqual(len(self.world.sent), 2)
        for _, report in self.world.sent:
            self.assertIn('waits on the user: question: Sign in to this app in your browser', report)

    def test_restart_seeds_the_open_prompt_without_an_alert(self):
        frame = (self.codex / 'calling-bullet.ansi').read_text()
        self.replay('%3', [frame], 50)
        self.assertEqual(len(self.world.sent), 1)
        self.world.feed = coordinator.Feed(clock=lambda: self.world.now)
        terminal._attention_seen.clear()
        self.replay('%3', [frame], 50)
        self.assertEqual(len(self.world.sent), 1)

    def test_same_prompt_reports_again_after_settled_idle_and_short_work(self):
        frame = (self.codex / 'calling-bullet.ansi').read_text()
        source = self.fixtures / 'codex_0.170.0_working'
        working = (source / 'working_tool.ansi').read_text()
        for name in ('idle_reply_quotes_status', 'idle_interrupted'):
            with self.subTest(frame=name):
                self.start_feed()
                self.replay('%3', [working], 10)
                self.replay('%3', [frame], 50)
                self.assertEqual(len(self.world.sent), 1)
                self.world.replies['%3'] = 'Sign-in stopped.'
                self.world.turns['%3'] = 2
                with patch.object(terminal, 'transcript_busy', return_value=False):
                    self.replay('%3', [(source / f'{name}.ansi').read_text()], 60)
                self.assertEqual(len(self.world.sent), 2)
                self.assertIn('finished: Sign-in stopped.', self.world.sent[-1][1])
                self.assertEqual(self.poll('%3', working)['state'], 'Working')
                self.replay('%3', [frame], 50)
                self.assertEqual(len(self.world.sent), 3)
                self.assertIn('waits on the user: question: Sign in to this app in your browser', self.world.sent[-1][1])

    def test_a_queued_prompt_survives_one_non_waiting_read(self):
        frame = (self.codex / 'calling-bullet.ansi').read_text()
        source = self.fixtures / 'codex_0.170.0_working'
        for state, other in (('Working', 'working_tool'), ('Idle', 'idle_interrupted')):
            with self.subTest(state=state):
                self.start_feed()
                self.replay('%3', [frame], 10)
                self.assertEqual(self.world.sent, [])
                with patch.object(terminal, 'transcript_busy', return_value=state == 'Working'):
                    info = self.poll('%3', (source / f'{other}.ansi').read_text(), coordinator.JOIN)
                self.assertEqual(info['state'], state)
                self.assertEqual(self.world.sent, [])
                self.poll('%3', frame)
                self.assertEqual(len(self.world.sent), 1)

    def test_settled_idle_retires_a_queued_prompt_before_the_same_text_reopens(self):
        frame = (self.codex / 'calling-bullet.ansi').read_text()
        idle = (self.fixtures / 'codex_0.170.0_working/idle_interrupted.ansi').read_text()
        self.world.states['%1'] = 'Working'
        self.replay('%3', [frame], 10)
        self.assertEqual([event['kind'] for event in self.world.feed.queues['%1']['events']], ['needs'])
        with patch.object(terminal, 'transcript_busy', return_value=False):
            self.replay('%3', [idle], 30)
        self.world.states['%1'] = 'Idle'
        self.poll('%3', frame)
        self.assertEqual(self.world.sent, [])
        self.replay('%3', [frame], 50)
        self.assertEqual(len(self.world.sent), 1)


class ServerSend(unittest.TestCase):
    """Coordinator sends use the server lock and keep terminal drafts in place."""
    entry = tab('%1', coordinator='all')
    source = tab('%2')

    def setUp(self):
        import server
        import terminal_input
        self.server, self.terminal = server, terminal_input
        self.stash = self.enterContext(patch.object(server, 'stash_quiet_draft'))
        self.enterContext(patch.object(server.continuations, 'prepare', side_effect=lambda entry, text: (text, None)))

    def fresh(self, state):
        def read(entry):
            self.assertTrue(self.server.SEND_LOCK.locked())
            return {'state': state} if entry == self.entry else {'state': 'Approval', 'approval': {'id': 'a1'}}
        return patch.object(self.server, 'fresh_status', side_effect=read)

    def deliver(self):
        event = {'pane': '%2', 'session': '$0', 'chat': self.source['transcript'], 'kind': 'needs', 'text': 'update',
                 'name': 'tab 2', 'token': ('approval', 'id', 'a1')}
        queue = {'session': '$0', 'chat': self.entry['transcript']}
        return coordinator.deliver('%1', queue, [event], lock=self.server.SEND_LOCK,
                                   fresh=lambda: [self.entry, self.source], fresh_status=self.server.fresh_status,
                                   latest_outcome=coordinator.FEED.latest_outcome, submit_locked=self.server.submit_locked)

    def test_a_draft_refuses_the_send_and_is_not_moved(self):
        with self.fresh('Idle'), patch.object(self.server, 'terminal_submit',
                                               side_effect=self.terminal.DraftError('draft')) as submit:
            with self.assertRaises(self.terminal.DraftError):
                self.deliver()
        submit.assert_called_once()
        self.stash.assert_not_called()
        self.assertFalse(self.server.SEND_LOCK.locked())

    def test_claude_feed_sends_private_pointer_and_keeps_the_receipt(self):
        clock = Mock()
        clock.monotonic.return_value = 0
        run = Mock(return_value=Mock(stdout=''))
        wire = []
        expected = coordinator.message([{'pane': '%2', 'kind': 'needs', 'text': 'update', 'name': 'tab 2'}], 'all')

        def read(*_, **_options):
            operation = run.call_args.args[0][1]
            if operation == 'paste-buffer':
                wire.append(run.call_args_list[0].kwargs['input'].decode())
                return wire[-1].splitlines()
            return []

        with tempfile.TemporaryDirectory() as folder, patch.object(paths, 'CACHE', Path(folder)), \
                patch.object(injected_prompts, 'ROOT', Path(folder) / 'receipts'), \
                patch.dict(self.entry, agent_version='2.1.336', transcript=str(Path(folder) / 'status.jsonl')), \
                self.fresh('Idle'), patch.object(self.terminal, 'verify'), \
                patch.object(self.terminal, 'prompt_draft', side_effect=read), \
                patch.object(self.server, 'terminal_submit', partial(self.terminal.submit, run=run)), \
                own_time(self.terminal, sleep=clock.sleep, monotonic=clock.monotonic):
            self.assertIsNotNone(self.deliver())
            text = injected_prompts.strip_delivery_id(wire[0])
            self.assertTrue(injected_prompts.has_delivery_id(wire[0]))
            self.assertIn('coordinator update', text)
            self.assertIn('Read', text)
            self.assertEqual(len(wire[0].splitlines()), 3)
            files = [path for path in Path(folder).rglob('*') if path.is_file() and path.read_text() == expected]
            self.assertEqual(len(files), 1)
            self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)
            self.assertIn(str(files[0]), text)
        self.assertEqual([call.args[0][-1] for call in run.call_args_list if call.args[0][1] == 'send-keys'], ['Enter'])

    def test_receipt_save_failure_refuses_coordinator_status(self):
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent), patch.dict(self.entry, agent=agent), self.fresh('Idle'), \
                    patch.object(injected_prompts, '_write', side_effect=OSError('disk full')) as write, \
                    patch.object(self.server, 'terminal_submit') as terminal:
                with self.assertRaisesRegex(RuntimeError, 'Could not save.*prompt receipt'):
                    self.deliver()
                write.assert_called()
                terminal.assert_not_called()
                self.assertFalse(self.server.SEND_LOCK.locked())

    def test_receipt_save_failure_refuses_rules_before_marking_coordinator(self):
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent), patch.object(injected_prompts, '_write', side_effect=OSError('disk full')):
                world = World()
                target, previous, *_ = world.entries
                target.update(agent=agent, thread='sample')
                previous['coordinator'] = 'needs'
                with patch.object(world, 'send', wraps=world.send) as send, \
                        patch.object(world, 'tmux', wraps=world.tmux) as tmux:
                    with self.assertRaisesRegex(RuntimeError, 'Could not save.*prompt receipt'):
                        world.change_role('%1', 'sample', take=True)
                    send.assert_not_called()
                    # Only the read-only placement check may run before the refusal: no mark changes.
                    self.assertEqual([c.args[0][1] for c in tmux.call_args_list if c.args[0][1] != 'display-message'], [])
                self.assertEqual(world.marked(), {'%2': 'needs'})
                self.assertFalse(world.lock.locked())

    def test_only_an_idle_coordinator_gets_the_update(self):
        for state, sent in (('Working', False), ('Approval', False), ('Unknown', False), ('Idle', True)):
            with self.subTest(state=state), self.fresh(state), \
                    patch.object(self.server, 'terminal_submit') as submit:
                self.assertEqual(self.deliver() is not None, sent)
                self.assertEqual(submit.called, sent)
        self.assertFalse(self.server.SEND_LOCK.locked())

    def test_read_only_coordinator_gets_no_status_and_cannot_claim_with_rules(self):
        with patch.dict(self.entry, writable=False), self.fresh('Idle'), \
                patch.object(self.server, 'terminal_submit') as terminal:
            self.assertIsNone(self.deliver())
            target = dict(self.entry, thread='sample')
            target.pop('coordinator')
            with self.assertRaisesRegex(RuntimeError, 'Messaging is unavailable'), \
                    patch.object(self.server, 'send_text', wraps=self.server.send_text) as send:
                coordinator.browser_role({'pane': '%1', 'thread': 'sample', 'mode': 'all'},
                                         fresh=lambda: [target], lock=self.server.SEND_LOCK, run=Mock(),
                                         status=self.server.fresh_status, send=partial(send, held=True))
            send.assert_not_called()
            terminal.assert_not_called()

    def test_coordinator_held_submit_rechecks_writable_at_the_shared_guard(self):
        with patch.dict(self.entry):
            def status(entry):
                if entry is self.entry:
                    entry['writable'] = False
                    return {'state': 'Idle'}
                return {'state': 'Approval', 'approval': {'id': 'a1'}}

            with patch.object(self.server, 'fresh_status', side_effect=status), \
                    patch.object(self.server, 'terminal_submit') as terminal:
                with self.assertRaisesRegex(RuntimeError, 'Messaging is unavailable'):
                    self.deliver()
                terminal.assert_not_called()

    def test_send_text_uses_the_lock_the_caller_already_holds(self):
        results = Queue()
        lock = threading.Lock()

        def send():
            try:
                with self.server.SEND_LOCK:
                    results.put(self.server.send_text(self.entry, '!status', 'Idle', held=True))
            except Exception as exc:
                results.put(exc)

        with patch.object(self.server, 'SEND_LOCK', lock), patch.object(self.server, 'terminal_submit') as terminal:
            thread = threading.Thread(target=send, daemon=True)
            thread.start()
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive(), 'send_text tried to acquire SEND_LOCK again')
            self.assertEqual(results.get_nowait(), 'submitted')
        terminal.assert_called_once_with(self.entry, '!status')


def post_coordinator_send(result, moved):
    """Use a child process so a deadlock cannot leave the suite's SEND_LOCK held."""
    import server

    caller = tab('%1', coordinator='all', transcript='caller.jsonl')
    target = tab('%2', transcript='target.jsonl', thread='2f8fad5b-d9cb-469f-a165-70867728950e', registry=True)
    fresh = [caller, dict(target, tmux_session='$1') if moved else target]
    with result, HTTPServer(('127.0.0.1', 0), server.Handler) as httpd, \
            tempfile.TemporaryDirectory() as temporary, \
            patch.object(review_links, 'FILE', Path(temporary) / 'review-links.json'), \
            patch.object(server.auth, 'token', return_value='test-token'), \
            patch.object(caller_pane, 'verify'), \
            patch.object(server, 'sessions', return_value=[caller, target]), \
            patch.object(server, 'fresh_sessions', return_value=fresh), \
            patch.object(server, 'shared_status', return_value={'state': 'Idle'}), \
            patch.object(server, 'fresh_status', return_value={'state': 'Idle'}), \
            patch.object(server, 'terminal_submit') as terminal:
        httpd.timeout = 3
        worker = threading.Thread(target=httpd.handle_request, daemon=True)
        worker.start()
        host, port = httpd.server_address
        credential = server.auth.session_value()
        client = http.client.HTTPConnection(host, port, timeout=2)
        try:
            client.request('POST', coordinator.PATH,
                           json.dumps({'action': 'send', 'session': '%1', 'pane': '%2', 'message': '!status'}),
                           {'Origin': f'http://{host}:{port}', 'X-Codex-Mobile': '1',
                            'Cookie': f'{server.auth.COOKIE}={credential}', 'X-Tether-Hook': credential})
            response = client.getresponse()
            result.send((response.status, json.loads(response.read()), [call.args for call in terminal.call_args_list],
                         server.SEND_LOCK.locked()))
        except TimeoutError:
            result.send(None)
        finally:
            client.close()


class SendRouteTests(unittest.TestCase):
    def post_send(self, *, moved=False):
        context = multiprocessing.get_context('spawn')
        reader, writer = context.Pipe(duplex=False)
        with reader, writer:
            child = context.Process(target=post_coordinator_send, args=(writer, moved))
            child.start()
            writer.close()
            try:
                self.assertTrue(reader.poll(6), 'Coordinator HTTP test process did not respond')
                result = reader.recv()
                self.assertIsNotNone(result, 'Coordinator HTTP request timed out; SEND_LOCK may be held twice')
                return result
            finally:
                child.join(timeout=1)
                if child.is_alive():
                    child.terminate()
                    child.join(timeout=1)

    def test_send_submits_to_the_target_and_releases_the_server_lock(self):
        status, body, calls, locked = self.post_send()
        self.assertEqual(status, 200, body)
        self.assertEqual((body['pane'], body['delivery']), ('%2', 'submitted'))
        self.assertEqual(calls, [(tab('%2', transcript='target.jsonl', thread='2f8fad5b-d9cb-469f-a165-70867728950e', registry=True), '!status')])
        self.assertFalse(locked)

    def test_send_refuses_a_target_that_moved_to_another_session(self):
        status, body, calls, locked = self.post_send(moved=True)
        self.assertIn(status, (400, 409), body)
        self.assertEqual(body['error'], 'That tab moved or started a new chat. Run tabs again.')
        self.assertEqual(calls, [])
        self.assertFalse(locked)


class HookRouteTests(unittest.TestCase):
    def setUp(self):
        import server

        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(review_links, 'FILE', Path(temporary) / 'review-links.json'))
        self.server = server
        self.world = World()
        self.world.entries[0]['coordinator'] = 'all'
        self.world.entries[1].update(thread='2f8fad5b-d9cb-469f-a165-70867728950e', registry=True, codex_binding='open')
        self.enterContext(patch.object(server.auth, 'session_value', return_value='test-credential'))
        self.verify = self.enterContext(patch.object(caller_pane, 'verify'))

    def request(self, action, *, session='%1', credential='test-credential', peer='127.0.0.1', headers=None,
                message='Status?'):
        handler = object.__new__(self.server.Handler)
        body = json.dumps({'action': action, 'session': session, 'pane': '%2', 'message': message}).encode()
        handler.command, handler.path = 'POST', coordinator.PATH
        handler.headers = {'Host': 'localhost', 'Origin': 'http://localhost', 'Content-Length': str(len(body)),
                           'X-Codex-Mobile': '1', 'X-Tether-Hook': credential,
                           'X-Tether-Client': 'agent-cli', 'X-Tether-Pane': '%9',
                           'Cookie': f'{self.server.auth.COOKIE}=test-credential', **(headers or {})}
        handler.client_address = (peer, 1234)
        handler.rfile = io.BytesIO(body)
        with patch.object(handler, 'respond') as respond:
            handler.do_POST()
        respond.assert_called_once()
        return respond.call_args.args

    def test_every_action_checks_the_caller_before_effects(self):
        with contextlib.ExitStack() as stack:
            server = self.server
            effects = [(server, 'sessions'), (server, 'fresh_sessions'), (server, 'SEND_LOCK'),
                       (server, 'send_text'),
                       (server.subprocess, 'run'), (server.worktrees, 'from_body'),
                       (server.audit, 'acting'), (server.audit, 'record'), (server.undo_store, 'step')]
            mocks = [stack.enter_context(patch.object(module, name)) for module, name in effects]
            for action in ('claim', 'release', 'events', 'tabs', 'reply', 'send', 'close', 'dismiss'):
                for claimed in ('%1', '%3'):
                    for error, status, message in (
                            (caller_pane.Mismatch, 403, caller_pane.MISMATCH_MESSAGE.format(claimed=claimed)),
                            (caller_pane.Unknown, 503, caller_pane.UNKNOWN_MESSAGE)):
                        with self.subTest(action=action, claimed=claimed, error=error):
                            self.verify.reset_mock()
                            self.verify.side_effect = error
                            self.assertEqual(self.request(action, session=claimed), (status, {'error': message}))
                            self.verify.assert_called_once()
                            self.assertEqual(self.verify.call_args.args[1], claimed)
            for effect in mocks:
                self.assertEqual(effect.mock_calls, [])

    def test_hook_credential_and_loopback_are_required_before_lookup(self):
        for credential, peer in (('', '127.0.0.1'), ('wrong', '127.0.0.1'), ('test-credential', '192.0.2.1')):
            with self.subTest(credential=credential, peer=peer):
                self.assertEqual(self.request('tabs', credential=credential, peer=peer),
                                 (403, {'error': 'Local hook authentication required.'}))
        self.verify.assert_not_called()

    def test_verified_caller_can_list_its_session_tabs(self):
        with patch.object(self.server, 'current_sessions', self.world.fresh), \
                patch.object(self.server, 'shared_status', self.world.status), \
                patch.object(self.server, 'last_reply', self.world.last_reply), \
                patch.object(self.server, 'timeline', return_value={}):
            status, body = self.request('tabs')
        self.assertEqual(status, 200, body)
        self.assertEqual({entry['pane'] for entry in body['tabs']}, {'%2', '%3'})

    def test_tidy_routes_audit_transition_refusals_under_the_send_lock(self):
        server = self.server
        lease = pane_transition.claim('%2', pane_transition.WAKING, 10)
        self.addCleanup(lease.release)

        scans = []

        def fresh():
            scans.append(server.SEND_LOCK.locked())
            return self.world.fresh()

        with patch.object(server, 'fresh_sessions', fresh), \
                patch.object(helper_tabs, 'load', return_value=(True, None)), patch.object(audit, 'record') as record:
            for action in ('close', 'dismiss'):
                with self.subTest(action=action):
                    scans.clear()
                    self.assertEqual(self.request(action), (409, {'error': pane_transition.WAKING}))
                    # B1796: a close reads the list again right before the kill, so its first scan needs no lock.
                    self.assertEqual(scans, [action == 'dismiss'])
                    self.assertEqual(record.call_args.args[0], 'tab.tidy')
                    self.assertEqual(record.call_args.kwargs['action'], action)
                    self.assertEqual(record.call_args.kwargs['outcome'], 'refused')
                    self.assertEqual(record.call_args.kwargs['authority'], 'coordinator')
                    self.assertFalse(server.SEND_LOCK.locked())
            self.assertEqual(record.call_count, 2)

    def test_tidy_routes_pass_current_turn_proof_lookups(self):
        for action, reply in (('close', {'closed': '%2'}), ('dismiss', {'accepted': True})):
            with self.subTest(action=action), patch.object(self.server.tab_tidy, 'act', return_value=reply) as act:
                self.assertEqual(self.request(action), (200, reply))
                self.assertIs(act.call_args.kwargs['user_prompt_at'], self.server.task_user_prompt_at)
                self.assertIs(act.call_args.kwargs['last_turn'], self.server.last_turn)

    def test_coordinator_dismisses_the_verified_dialog_through_the_hook(self):
        server = self.server
        self.world.entries[1].update(agent='codex', agent_version='0.172.0')
        frame = (Path(__file__).parent / 'fixtures/codex_0.172.0_app_signin/calling-circle.ansi').read_text()

        def choose(target, choice, **details):
            self.assertTrue(server.SEND_LOCK.locked())
            self.assertEqual((target['id'], choice, details['label']), ('%2', 2, 'Back'))
            menu = terminal.verified_numbered_menu(target, frame, dialog='app-signin')
            self.assertEqual(details['revision'], terminal.menu_digest(menu))

        with patch.object(server, 'fresh_sessions', self.world.fresh), \
                patch.object(server.auto_resume, 'server_id', return_value=('up', '17:30')), \
                patch.object(helper_tabs, 'load', return_value=(True, None)), \
                patch.object(audit, 'record'), \
                patch.object(terminal, 'capture', return_value=frame), \
                patch.object(terminal, 'menu_choose', side_effect=choose) as menu_choose:
            self.assertEqual(self.request('dismiss'), (200, {'accepted': True}))
        menu_choose.assert_called_once()
        self.assertFalse(server.SEND_LOCK.locked())

    def test_send_records_the_verified_actor(self):
        def send(entry, message, state, *, held, resume_check=None, sender=None):  # B577: a resume command checks Sleep first.
            audit.record('test.send', 'Sent a coordinator message', pane=entry['id'])
            return self.world.send(entry, message, state)

        with tempfile.TemporaryDirectory() as config, patch.object(audit.paths, 'CONFIG', Path(config)), \
                patch.dict(audit.KINDS, {'test.send': 'tabs'}), \
                patch.object(audit, '_tab_name', return_value=(None, None)), \
                patch.object(self.server, 'current_sessions', self.world.fresh), \
                patch.object(self.server, 'fresh_sessions', self.world.fresh), \
                patch.object(self.server, 'shared_status', self.world.status), \
                patch.object(self.server, 'fresh_status', self.world.fresh_status), \
                patch.object(self.server, 'SEND_LOCK', self.world.lock), \
                patch.object(self.server, 'send_text', send):
            status, body = self.request('send', headers={'X-Tether-Client': 'web'})
            self.assertEqual(status, 200, body)
            entries = audit.query()['entries']
        self.assertEqual([(entry['kind'], entry['actor']) for entry in entries],
                         [('test.send', {'source': 'agent-cli', 'pane': '%1'})])

    def test_a_long_send_to_claude_goes_as_a_file_pointer(self):
        # B1343: the coordinator takes the same pointer path as agent_tab_cli send. A short send keeps send_text.
        long = '\n'.join(f'Step {number}: check the coordinator path.' for number in range(6))
        with patch.object(self.server, 'current_sessions', self.world.fresh), \
                patch.object(self.server, 'fresh_sessions', self.world.fresh), \
                patch.object(self.server, 'shared_status', self.world.status), \
                patch.object(self.server, 'fresh_status', self.world.fresh_status), \
                patch.object(self.server, 'SEND_LOCK', self.world.lock), \
                patch.object(self.server.shell_log, 'folder_note', return_value=''), \
                patch.object(self.server, 'review_send', return_value='submitted') as review_send, \
                patch.object(self.server, 'send_text', return_value='submitted') as send_text:
            for message in (long, 'Status?'):
                with self.subTest(message=message[:8]):
                    status, body = self.request('send', message=message)
                    self.assertEqual(status, 200, body)
        self.assertEqual([(call.args[0]['id'], call.args[1], call.kwargs) for call in review_send.call_args_list],
                         [('%2', long, {'held': True, 'agent_message': True, 'sender': 'tab 1'})])  # B1395: the coordinator's name
        self.assertEqual([(call.args[0]['id'], call.args[1], call.kwargs['held']) for call in send_text.call_args_list],
                         [('%2', 'Status?', True)])
        # A resume message keeps send_text and its Sleep check (B577), also when it is long.
        check = object()
        with patch.object(self.server, 'review_send') as review_send, \
                patch.object(self.server, 'send_text', return_value='submitted') as send_text:
            self.server.agent_send(self.world.fresh()[1], long, 'Idle', resume_check=check)
        review_send.assert_not_called()
        self.assertIs(send_text.call_args.kwargs['resume_check'], check)


class BrowserRoleRoute(unittest.TestCase):
    def setUp(self):
        import server

        self.server = server
        self.world = World()
        self.world.entries[1]['thread'] = 'thread-2'
        self.world.lock = server.SEND_LOCK
        self.enterContext(patch.object(server.auth, 'token', return_value='test-token'))
        self.enterContext(patch.object(server, 'fresh_sessions', self.world.fresh))
        self.enterContext(patch.object(server, 'fresh_status', self.world.fresh_status))
        self.enterContext(patch.object(server.subprocess, 'run', self.world.tmux))
        self.send = self.enterContext(patch.object(server, 'send_text', side_effect=self.send_text))
        # The browser, in no tmux pane: coordinator-role is Mak's choice (B1379).
        self.enterContext(patch.object(server.caller_pane, 'locate', return_value=None))

    def send_text(self, entry, text, state, *, held):
        self.assertTrue(held)
        return self.world.send(entry, text, state)

    def post(self, *, cookie=True, origin='http://tether.test', header='1', thread='thread-2'):
        handler = object.__new__(self.server.Handler)
        body = json.dumps({'pane': '%2', 'thread': thread, 'mode': 'all'}).encode()
        handler.command = 'POST'
        handler.path = '/mobile/api/coordinator-role'
        handler.headers = {'Host': 'tether.test', 'Origin': origin, 'Content-Length': str(len(body)),
                           'X-Codex-Mobile': header}
        if cookie:
            handler.headers['Cookie'] = f'{self.server.auth.COOKIE}={self.server.auth.session_value()}'
        handler.client_address = ('127.0.0.1', 0)
        handler.rfile = io.BytesIO(body)
        with patch.object(handler, 'respond') as respond:
            handler.do_POST()
        respond.assert_called_once()
        return respond.call_args.args

    def test_browser_role_requires_cookie_origin_and_write_header(self):
        for headers in ({'cookie': False}, {'origin': 'http://not-tether.test'}, {'header': ''}):
            with self.subTest(headers=headers):
                status, *_ = self.post(**headers)
                self.assertIn(status, (401, 403))
        self.send.assert_not_called()
        self.assertEqual(self.world.marked(), {})
        self.assertEqual(self.post()[0], 200)
        self.send.assert_called_once()
        self.assertIn('/mobile/api/coordinator-role', self.server.TMUX_WRITES)

    def test_browser_role_shows_the_stale_thread_error(self):
        status, body = self.post(thread='old-thread')
        self.assertIn(status, (400, 409))
        self.assertEqual(body['error'], 'That tab started a new chat. Try again.')
        self.send.assert_not_called()

    def test_session_row_exposes_the_active_mode(self):
        entry = self.world.entries[1]
        with patch.object(self.server, 'shared_status', self.world.status), \
                patch.object(self.server, 'tab_folder', return_value='/'):
            self.assertIsNone(self.server.session_row(entry).get('coordinator'))
            for mode in ('all', 'needs', 'off'):
                with self.subTest(mode=mode):
                    entry['coordinator'] = mode
                    self.assertEqual(self.server.session_row(entry)['coordinator'], mode)


class Cli(unittest.TestCase):
    def test_tidy_commands_only_take_a_pane(self):
        for action in ('close', 'dismiss'):
            with self.subTest(action=action):
                self.assertEqual(cli.arguments([action, '--pane', '%2']), {'action': action, 'pane': '%2'})
                for args in ([], ['--pane', '%2', '2'], ['--pane', '%2', '--choice', '2']):
                    with self.assertRaises(ValueError):
                        cli.arguments([action, *args])

    def test_arguments(self):
        self.assertEqual(cli.arguments(['claim']), {'action': 'claim'})
        self.assertEqual(cli.arguments(['claim', '--events', 'needs', '--take']),
                         {'action': 'claim', 'events': 'needs', 'take': True})
        self.assertEqual(cli.arguments(['events', 'off']), {'action': 'events', 'events': 'off'})
        self.assertEqual(cli.arguments(['send', '--pane', '%2', 'go']), {'action': 'send', 'pane': '%2', 'message': 'go'})
        with patch('sys.stdin', io.StringIO('from stdin')):
            self.assertEqual(cli.arguments(['send', '--pane', '%2', '-'])['message'], 'from stdin')
        for bad in (['send', '--pane', '%2', ' '], ['events', 'loud'], []):
            with self.assertRaises(ValueError):
                cli.arguments(bad)

    def test_outside_a_tab_and_show(self):
        err = io.StringIO()
        with patch.dict('os.environ', {}, clear=True), contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(['tabs']), 1)
        self.assertIn('inside a Tether tab', err.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.show({'rules': 'RULES', 'tabs': []})
        self.assertTrue(out.getvalue().startswith('RULES\n'))
        self.assertNotIn('"rules"', out.getvalue())


class FeedPersistence(unittest.TestCase):
    def test_max_events_is_50(self):
        self.assertEqual(coordinator.MAX_EVENTS, 50)

    def test_save_is_noop_when_persistence_disabled(self):
        feed = coordinator.Feed(clock=lambda: 100.0, wall_clock=lambda: 1000.0)
        feed.queues['%1'] = {'events': [], 'sent_at': None, 'retry_at': None,
                             'session': '$0', 'chat': 'a.jsonl', 'away_since': None, 'mode': 'all'}
        with patch.object(paths, 'CACHE', Path(self.enterContext(tempfile.TemporaryDirectory()))):
            self.assertFalse(feed.save())
            self.assertFalse(coordinator.feed_path().exists())

    def test_save_and_load_round_trip(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store_file = folder / 'coordinator-feed.json'
        mono = [100.0]
        wall = [5000.0]
        feed = coordinator.Feed(clock=lambda: mono[0], store_path=store_file, wall_clock=lambda: wall[0])
        feed.queues['%1'] = {
            'session': '$0',
            'chat': 'coord.jsonl',
            'mode': 'needs',
            'delivery_error': 'draft present',
            'away_since': 80.0,
            'sent_at': 70.0,
            'retry_at': 120.0,
            'events': [
                {'pane': '%2', 'kind': 'needs', 'text': 'Approve', 'name': 'tab 2',
                 'session': '$0', 'chat': 't2.jsonl', 'token': ('approval', 'id', 'a1'), 'at': 90.0},
            ],
        }
        self.assertTrue(feed.save())
        self.assertTrue(store_file.exists())
        self.assertEqual(store_file.stat().st_mode & 0o777, 0o600)
        # Unchanged snapshot skips write unless forced.
        self.assertFalse(feed.save())
        self.assertTrue(feed.save(force=True))

        # Restore 30s later with a fresh monotonic clock.
        mono2 = [10.0]
        wall2 = [5030.0]
        restored = coordinator.Feed(clock=lambda: mono2[0], wall_clock=lambda: wall2[0])
        self.assertTrue(restored.load(store_file))
        q = restored.queues['%1']
        self.assertEqual(q['session'], '$0')
        self.assertEqual(q['chat'], 'coord.jsonl')
        self.assertEqual(q['mode'], 'needs')
        self.assertEqual(q['delivery_error'], 'draft present')
        self.assertIsNone(q['retry_at'])
        self.assertAlmostEqual(q['away_since'], 10.0 - 50.0)
        self.assertAlmostEqual(q['sent_at'], 10.0 - 60.0)
        self.assertEqual(len(q['events']), 1)
        ev = q['events'][0]
        self.assertEqual(ev['token'], ('approval', 'id', 'a1'))
        self.assertAlmostEqual(ev['at'], 10.0 - 40.0)

    def test_load_expires_past_hold_and_fails_open(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store_file = folder / 'coordinator-feed.json'
        # Missing file.
        self.assertFalse(coordinator.Feed(clock=lambda: 0.0, wall_clock=lambda: 1000.0).load(store_file))
        # Corrupt JSON.
        store_file.write_text('{not json', encoding='utf-8')
        self.assertFalse(coordinator.Feed(clock=lambda: 0.0, wall_clock=lambda: 1000.0).load(store_file))
        # Wrong version.
        store_file.write_text(json.dumps({'version': 99, 'saved_at': 1000.0, 'queues': {}}), encoding='utf-8')
        self.assertFalse(coordinator.Feed(clock=lambda: 0.0, wall_clock=lambda: 1000.0).load(store_file))
        # Expired past HOLD.
        feed = coordinator.Feed(clock=lambda: 100.0, store_path=store_file, wall_clock=lambda: 1000.0)
        feed.queues['%1'] = {'events': [], 'sent_at': None, 'retry_at': None,
                             'session': '$0', 'chat': 'a.jsonl', 'away_since': None, 'mode': 'all'}
        self.assertTrue(feed.save())
        late = coordinator.Feed(clock=lambda: 10.0, wall_clock=lambda: 1000.0 + coordinator.HOLD + 1)
        self.assertFalse(late.load(store_file))
        self.assertEqual(late.queues, {})

    def test_load_caps_events_to_max_events(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store_file = folder / 'coordinator-feed.json'
        events = [{'pane': f'%{i}', 'kind': 'done', 'name': f'tab {i}', 'text': f'e{i}',
                   'session': '$0', 'chat': 'c.jsonl', 'identity': f'id-{i}', 'at_wall': 1000.0}
                  for i in range(coordinator.MAX_EVENTS + 15)]
        store_file.write_text(json.dumps({
            'version': 1,
            'saved_at': 1000.0,
            'queues': {'%1': {'session': '$0', 'chat': 'c.jsonl', 'mode': 'all', 'events': events}},
        }), encoding='utf-8')
        restored = coordinator.Feed(clock=lambda: 10.0, wall_clock=lambda: 1005.0)
        self.assertTrue(restored.load(store_file))
        self.assertEqual(len(restored.queues['%1']['events']), coordinator.MAX_EVENTS)
        self.assertEqual(restored.queues['%1']['events'][0]['text'], 'e15')

    def test_load_drops_malformed_events_and_future_timestamps(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store_file = folder / 'coordinator-feed.json'
        wall_now = 1000.0

        # Future, bool, NaN, and Infinity top-level saved_at are rejected.
        for bad_saved_at in (wall_now + 60.0, True, float('nan'), float('inf'), 10**400, '1000'):
            with self.subTest(saved_at=bad_saved_at):
                store_file.write_text(json.dumps({
                    'version': 1,
                    'saved_at': bad_saved_at,
                    'queues': {},
                }, allow_nan=True), encoding='utf-8')
                self.assertFalse(coordinator.Feed(clock=lambda: 10.0, wall_clock=lambda: wall_now).load(store_file))

        # Malformed queues and events (including events: [{}] and future at_wall) are dropped.
        store_file.write_text(json.dumps({
            'version': 1,
            'saved_at': wall_now,
            'queues': {
                'bad-pane': {'session': '$0', 'chat': 'c.jsonl', 'mode': 'all', 'events': []},
                '%9': {'session': '$0', 'chat': 'c.jsonl', 'mode': 'loud', 'events': []},
                '%8': {'session': 123, 'chat': 'c.jsonl', 'mode': 'all', 'events': []},
                '%7': {'session': '$0', 'chat': 'c.jsonl', 'mode': 'all', 'events': 'not-a-list'},
                '%1': {
                    'session': '$0',
                    'chat': 'c.jsonl',
                    'mode': 'all',
                    'events': [
                        {},
                        'bad',
                        {'pane': 'bad', 'kind': 'done', 'name': 't', 'text': 'x', 'at_wall': wall_now},
                        {'pane': '%2', 'kind': 'unknown', 'name': 't', 'text': 'x', 'at_wall': wall_now},
                        {'pane': '%2', 'kind': 'done', 'name': 1, 'text': 'x', 'at_wall': wall_now},
                        {'pane': '%2', 'kind': 'done', 'name': 't', 'text': None, 'at_wall': wall_now},
                        {'pane': '%2', 'kind': 'done', 'name': 't', 'text': 'future', 'at_wall': wall_now + 60.0},
                        {'pane': '%2', 'kind': 'done', 'name': 't', 'text': 'old', 'at_wall': wall_now - coordinator.HOLD - 1},
                        {'pane': '%2', 'kind': 'done', 'name': 't', 'text': 'missing-id', 'at_wall': wall_now},
                        {'pane': '%2', 'kind': 'needs', 'name': 't', 'text': 'bad-tok', 'session': '$0', 'chat': 'c.jsonl', 'token': 'not-a-list', 'at_wall': wall_now},
                        {'pane': '%2', 'kind': 'done', 'name': 'tab 2', 'text': 'good',
                         'session': '$0', 'chat': 'c.jsonl', 'identity': 'id-good', 'at_wall': wall_now - 5.0},
                    ],
                },
            },
        }), encoding='utf-8')
        restored = coordinator.Feed(clock=lambda: 10.0, wall_clock=lambda: wall_now)
        self.assertTrue(restored.load(store_file))
        self.assertEqual(set(restored.queues), {'%1'})
        self.assertEqual([ev['text'] for ev in restored.queues['%1']['events']], ['good'])

    def test_concurrent_save_and_observe_do_not_raise(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store_file = folder / 'coordinator-feed.json'
        mono = [100.0]
        wall = [5000.0]
        feed = coordinator.Feed(clock=lambda: mono[0], store_path=store_file, wall_clock=lambda: wall[0])
        lock = threading.Lock()
        errors = []
        stop = threading.Event()
        entries = [tab('%1', coordinator='all'), tab('%2'), tab('%3')]

        def observer():
            try:
                for i in range(100):
                    if stop.is_set():
                        break
                    mono[0] = 100.0 + i
                    wall[0] = 5000.0 + i
                    active = entries if i % 2 == 0 else [entries[0], entries[1]]
                    feed.observe(active, lambda _e: {'state': 'Idle'},
                                 lambda *_a, **_kw: ([], []),
                                 lambda _e: {'kind': None, 'text': '', 'identity': ''},
                                 lock=lock, fresh=lambda: active)
            except Exception as exc:
                errors.append(exc)
                stop.set()

        def saver():
            try:
                for _ in range(100):
                    if stop.is_set():
                        break
                    feed.save(force=True)
            except Exception as exc:
                errors.append(exc)
                stop.set()

        threads = [threading.Thread(target=observer), threading.Thread(target=saver)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(store_file.exists())
        data = json.loads(store_file.read_text(encoding='utf-8'))
        self.assertEqual(data['version'], 1)


class AntigravityPeer(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.temp = Path(temporary)
        self.enterContext(patch.object(review_links, 'FILE', self.temp / 'review-links.json'))
        self.world = World()
        self.agy_thread = '4f8fad5b-d9cb-469f-a165-70867728950e'
        self.agy = tab('%4', agent='antigravity', thread=self.agy_thread)
        self.world.entries.append(self.agy)
        self.world.replies['%4'] = 'Implemented the patch.\n\nNeeds you: no'

    def test_antigravity_cannot_claim_coordinator_role(self):
        with self.assertRaisesRegex(ValueError, 'Only a Claude or Codex tab'):
            self.world.act('%4', action='claim')
        with self.assertRaisesRegex(ValueError, 'Only a Claude or Codex tab'):
            self.world.change_role(pane='%4', thread=self.agy_thread, mode='all')
        self.agy['coordinator'] = 'all'
        self.assertEqual(coordinator.marks(self.world.entries), {})

    def test_coordinator_lists_reads_and_sends_to_verified_antigravity_peer(self):
        for coord_pane in ('%1', '%3'):  # Claude and Codex coordinators
            with self.subTest(coordinator=coord_pane):
                self.world.sent.clear()
                self.world.act(coord_pane, action='claim', take=True)
                tabs = self.world.act(coord_pane, action='tabs')['tabs']
                self.assertIn('%4', [row['pane'] for row in tabs])
                agy_row = next(row for row in tabs if row['pane'] == '%4')
                self.assertEqual(agy_row['agent'], 'antigravity')
                self.assertEqual(agy_row['last_reply'], 'Implemented the patch. Needs you: no')

                replied = self.world.act(coord_pane, action='reply', pane='%4')
                self.assertEqual(replied['pane'], '%4')
                self.assertEqual(replied['reply'], 'Implemented the patch.\n\nNeeds you: no')

                sent = self.world.act(coord_pane, action='send', pane='%4', message='Check the diff.')
                self.assertTrue(sent['sent'])
                self.assertEqual(self.world.sent, [('%4', 'Check the diff.')])

    def test_send_refuses_unverified_ambiguous_and_reply_asking_antigravity_peer(self):
        self.world.act('%1', action='claim')
        store = attention.Attention(self.temp / 'attention.json')
        ask_reply = 'Should I commit?\n\nNext: Reply 1A.\n\nNeeds you: yes'
        store.note_reply('%4', self.agy_thread, ask_reply, 1, now=1000)

        with patch.object(attention, 'STORE', store):
            # Reply ask blocks coordinator send and is never cleared.
            with self.assertRaises(RuntimeError) as ctx:
                self.world.act('%1', action='send', pane='%4', message='Continue.')
            self.assertEqual(str(ctx.exception), coordinator.COORDINATOR_USER_ASK_SEND)
            self.assertIsNotNone(store.ask('%4', self.agy_thread))
            self.assertEqual(self.world.sent, [])

            # Pending conversation is refused as unverified.
            self.agy['pending_conversation'] = True
            with self.assertRaises(RuntimeError) as ctx:
                self.world.act('%1', action='send', pane='%4', message='Continue.')
            self.assertEqual(str(ctx.exception), coordinator.COORDINATOR_UNVERIFIED_SEND)
            self.assertIsNotNone(store.ask('%4', self.agy_thread))
            self.agy.pop('pending_conversation')

            # Ambiguous entry is refused as unverified.
            self.agy['ambiguous'] = True
            with self.assertRaises(RuntimeError) as ctx:
                self.world.act('%1', action='send', pane='%4', message='Continue.')
            self.assertEqual(str(ctx.exception), coordinator.COORDINATOR_UNVERIFIED_SEND)
            self.assertIsNotNone(store.ask('%4', self.agy_thread))
            self.agy.pop('ambiguous')

            # Missing thread is refused as unverified.
            self.agy.pop('thread')
            with self.assertRaises(RuntimeError) as ctx:
                self.world.act('%1', action='send', pane='%4', message='Continue.')
            self.assertEqual(str(ctx.exception), coordinator.COORDINATOR_UNVERIFIED_SEND)
            self.assertIsNotNone(store.ask('%4', self.agy_thread))
            self.assertEqual(self.world.sent, [])

    def test_latest_outcome_parses_antigravity_records(self):
        log = self.temp / 'agy.jsonl'
        entry = tab('%4', agent='antigravity', transcript=str(log))
        feed = coordinator.Feed(clock=lambda: 100.0)

        def write(rows):
            log.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
            return feed.latest_outcome(entry)

        # USER_INPUT followed by PLANNER_RESPONSE with tool_calls keeps turn open and does NOT emit done.
        outcome = write([
            {'type': 'USER_INPUT', 'step_index': 1, 'content': '<USER_REQUEST>Run checks</USER_REQUEST>'},
            {'type': 'PLANNER_RESPONSE', 'step_index': 2, 'content': 'Checking now.', 'tool_calls': [{'name': 'run_command'}]},
        ])
        self.assertIsNone(outcome['kind'])
        self.assertEqual(outcome['identity'], '1')
        self.assertEqual(outcome['text'], '')
        self.assertTrue(outcome['open'])

        # Direct unit check verifies prose from tool_calls step is stored in draft, not kind='done'.
        state = {'kind': None, 'text': '', 'identity': ''}
        coordinator._antigravity_turn(state, 0, {'type': 'USER_INPUT', 'step_index': 1, 'content': 'Run checks'})
        coordinator._antigravity_turn(state, 1, {'type': 'PLANNER_RESPONSE', 'step_index': 2, 'content': 'Checking now.',
                                                  'tool_calls': [{'name': 'run_command'}]})
        self.assertIsNone(state['kind'])
        self.assertEqual(state['draft'], 'Checking now.')
        self.assertTrue(state['active'])

        # Final PLANNER_RESPONSE closes the turn with the same identity.
        outcome = write([
            {'type': 'USER_INPUT', 'step_index': 1, 'content': '<USER_REQUEST>Run checks</USER_REQUEST>'},
            {'type': 'PLANNER_RESPONSE', 'step_index': 2, 'content': 'Checking now.', 'tool_calls': [{'name': 'run_command'}]},
            {'type': 'PLANNER_RESPONSE', 'step_index': 3, 'content': 'All checks passed.'},
        ])
        self.assertEqual(outcome['kind'], 'done')
        self.assertEqual(outcome['identity'], '1')
        self.assertEqual(outcome['text'], 'All checks passed.')
        self.assertFalse(outcome['open'])

        # Empty content without tool_calls does not clobber earlier text.
        outcome = write([
            {'type': 'USER_INPUT', 'step_index': 1, 'content': '<USER_REQUEST>Run checks</USER_REQUEST>'},
            {'type': 'PLANNER_RESPONSE', 'step_index': 2, 'content': 'Partial reply.'},
            {'type': 'PLANNER_RESPONSE', 'step_index': 3, 'content': '   '},
        ])
        self.assertEqual(outcome['kind'], 'done')
        self.assertEqual(outcome['text'], 'Partial reply.')

        # AGENT_RESPONSE asking the user produces kind='asks'.
        outcome = write([
            {'type': 'USER_INPUT', 'step_index': 10, 'content': '<USER_REQUEST>Deploy?</USER_REQUEST>'},
            {'type': 'AGENT_RESPONSE', 'step_index': 11, 'content': 'Deploy to prod?\n\nNeeds you: yes'},
        ])
        self.assertEqual(outcome['kind'], 'asks')
        self.assertEqual(outcome['identity'], '10')
        self.assertFalse(outcome['open'])

        # Repeated step_index without USER_INPUT replaces earlier text cleanly.
        outcome = write([
            {'type': 'PLANNER_RESPONSE', 'step_index': 20, 'content': 'Draft text.'},
            {'type': 'PLANNER_RESPONSE', 'step_index': 20, 'content': 'Replaced text.'},
        ])
        self.assertEqual(outcome['kind'], 'done')
        self.assertEqual(outcome['identity'], '20')
        self.assertEqual(outcome['text'], 'Replaced text.')

        # Rewritten older step_index does NOT overwrite a newer reply.
        outcome = write([
            {'type': 'USER_INPUT', 'step_index': 21, 'content': '<USER_REQUEST>First</USER_REQUEST>'},
            {'type': 'PLANNER_RESPONSE', 'step_index': 22, 'content': 'Newest reply.'},
            {'type': 'PLANNER_RESPONSE', 'step_index': 21, 'content': 'Stale rewrite.'},
            {'type': 'USER_INPUT', 'step_index': 20, 'content': '<USER_REQUEST>Older</USER_REQUEST>'},
        ])
        self.assertEqual(outcome['kind'], 'done')
        self.assertEqual(outcome['identity'], '21')
        self.assertEqual(outcome['text'], 'Newest reply.')
        self.assertFalse(outcome['open'])

        # ERROR_MESSAGE (real Antigravity record shape) sets kind='failed' and active=False.
        outcome = write([
            {'type': 'USER_INPUT', 'step_index': 30, 'content': '<USER_REQUEST>Go</USER_REQUEST>'},
            {'type': 'ERROR_MESSAGE', 'step_index': 31, 'content': 'Backend timeout.'},
        ])
        self.assertEqual(outcome['kind'], 'failed')
        self.assertEqual(outcome['identity'], '30')
        self.assertEqual(outcome['text'], 'Backend timeout.')
        self.assertFalse(outcome['open'])

        # Cancelled turns clear draft and emit kind=None, ignoring stray later replies until next USER_INPUT.
        for cancel_record in (
            {'type': 'CANCELLED', 'step_index': 42},
            {'type': 'PLANNER_RESPONSE', 'step_index': 42, 'status': 'CANCELLED'},
            {'type': 'PLANNER_RESPONSE', 'step_index': 42, 'status': 'CANCELED'},
            {'type': 'PLANNER_RESPONSE', 'step_index': 42, 'cancelled': True},
        ):
            with self.subTest(cancel=cancel_record):
                cancel_state = {'kind': None, 'text': '', 'identity': ''}
                coordinator._antigravity_turn(cancel_state, 0, {'type': 'USER_INPUT', 'step_index': 40, 'content': 'Go'})
                coordinator._antigravity_turn(cancel_state, 1, {'type': 'PLANNER_RESPONSE', 'step_index': 41,
                                                                 'content': 'In progress.', 'tool_calls': [{'name': 'bash'}]})
                coordinator._antigravity_turn(cancel_state, 2, cancel_record)
                self.assertIsNone(cancel_state['kind'])
                self.assertEqual(cancel_state['text'], '')
                self.assertEqual(cancel_state['draft'], '')
                self.assertFalse(cancel_state['active'])
                self.assertTrue(cancel_state['interrupted'])

                # A stray reply in the same cancelled turn must not emit done.
                coordinator._antigravity_turn(cancel_state, 3, {'type': 'PLANNER_RESPONSE', 'step_index': 43,
                                                                 'content': 'Late reply.'})
                self.assertIsNone(cancel_state['kind'])
                self.assertEqual(cancel_state['text'], '')

                outcome = write([
                    {'type': 'USER_INPUT', 'step_index': 40, 'content': '<USER_REQUEST>Go</USER_REQUEST>'},
                    {'type': 'PLANNER_RESPONSE', 'step_index': 41, 'content': 'Working.', 'tool_calls': [{'name': 'bash'}]},
                    cancel_record,
                ])
                self.assertIsNone(outcome['kind'])
                self.assertEqual(outcome['text'], '')
                self.assertFalse(outcome['open'])

    def test_observe_delivers_antigravity_peer_updates(self):
        self.world.act('%1', action='claim')
        self.world.tick()
        self.world.run_turn('%4', work=10)
        self.world.tick(coordinator.JOIN)
        self.assertEqual(len(self.world.sent), 1)
        pane, msg = self.world.sent[0]
        self.assertEqual(pane, '%1')
        self.assertIn('`tab 4` (%4) finished', msg)
        self.assertIn('Implemented the patch.', msg)


if __name__ == '__main__':
    unittest.main()

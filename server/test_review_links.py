"""Watcher transitions use isolated stores and mocked sends, never live panes."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from contextlib import contextmanager, nullcontext
from copy import deepcopy
import hashlib
import importlib.util
import io
from itertools import product
import json
import os
import stat
import time
from datetime import datetime, timezone
from pathlib import Path
from functools import partial
import re
import signal
import shlex
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import ANY, Mock, call, patch
from uuid import uuid4

import agent_tabs
import audit
import commit_gate
import delegate
import helper_close
import injected_prompts
import parser_store
import paths
import review_links
import review_scope
import server
import terminal_input
import undo
from own_time import own_time
from test_commit_msg_hook import HOLD_COMMIT_HOOK, held_commit
from test_notification_priority import ASSISTANT, BACKGROUND, COMPACT_BOUNDARY, COMPACT_SUMMARY, claude, codex
from test_review_scope import GitEntryCalls, ReviewGateLayout, after_git_call, inject_git_entry_read, swap_git_object
from terminal_input import DeliveryUncertain, DraftError, DraftUnverified


THREAD = '0f8fad5b-d9cb-469f-a165-70867728950e'
WORKER_THREAD = '17b9c72a-a916-46a0-bc10-bc41a8c6249a'
PARENT_THREAD = 'b9f98ea7-fffc-42fe-b94e-8d231cf3b019'
FINDINGS = 'Still broken: the lock is not released.'
DEFERRED_RULE = ('If there is nothing for you to review, start your reply with DEFERRED and give the reason in one '
                 'line: nothing changed since your last review and your verdict stands, or the tab says that the work '
                 'is not ready (for example it waits for a commit). Tether then counts no round and asks you again '
                 'after the next change or commit. Put no new findings in a DEFERRED reply. ')
EMPTY_REQUEST = 'No file and no commit changed since your last review request. '
DEFERRAL_END = 'Continue the work your instructions give. If nothing is left to do before that, stop and wait.'
# The UI card (ui/src/Messages.tsx REVIEW_REQUEST) reads the request with this regex.
REVIEW_REQUEST = (r'^\[Tether review\] The (\S+) tab “([^”]*)” \((%\d+)\) finished a turn\.'
                  r'[\s\S]*?Its last reply:\s*([\s\S]*?)\s*Transcript: (\S*)'
                  r'( This is the last round: your reply stays here\.)?\s*$')
CLAUDE_DONE = {'type': 'system', 'subtype': 'turn_duration'}
LONG_REVIEW_OUTPUT = 300 * 1024
CLIPPED_REVIEW_OUTPUT = 9 * 1024 * 1024
REVIEW_TRANSCRIPT_AGENTS = ('claude', 'codex', 'antigravity')
MAX_APPROVAL_AGE = 24 * 3600


def claude_final(text):
    record = claude('assistant', text)
    record['message']['stop_reason'] = 'end_turn'
    return record


def write_records(path, records, mode='w'):
    with path.open(mode) as transcript:
        transcript.writelines(json.dumps(record) + '\n' for record in records)


def legacy_prompt(record):
    key = 'created_at' if record.get('type') == 'USER_INPUT' else 'timestamp'
    return dict(record, **{key: datetime.now(timezone.utc).isoformat()})


def guard_subprocess(test):
    for name in ('run', 'Popen'):
        process = test.enterContext(patch.object(
            subprocess, name, side_effect=AssertionError(f'unexpected subprocess.{name}')))
        # Monitor observers can catch the exception. The attempted call must still fail the test.
        test.addCleanup(process.assert_not_called)


def isolate_notice_monitor(test):
    guard_subprocess(test)
    test.enterContext(patch.object(server.helper_tabs, 'read_panes', return_value={}))
    test.enterContext(patch.object(server, 'listing_watches', return_value={}))
    # A status that another test cached for the same pane id replaces this test's status. After a second it also
    # makes the quiet-pane reader list the tmux windows (B1792).
    test.enterContext(patch.dict(server.STATUS_CACHE, clear=True))
    test.enterContext(patch.object(server.quiet_frames.FRAMES, 'run', return_value=None))
    # Keep the monitor loop real. Other observers can read or write panes,
    # start background jobs, or change shared state between tests.
    for observer in (
        server.NOTIFIER, server.auto_merge, server.attention.STORE, server.coordinator.FEED,
        server.stall_watch.WATCH, server.collision_radar.RADAR,
        server.verification_receipts.NOT_CHECKED,
        server.tab_brief.BRIEFER, server.WORK_WATCHER, server.activity_time.STORE, server.work_jira.MOVER,
        server.work_feeds.POLLER, server.HELPER_CLOSER, server.UPKEEP,
    ):
        test.enterContext(patch.object(observer, 'observe'))
    test.enterContext(patch.object(server.attention.STORE, 'digest_due', return_value=None))
    test.enterContext(patch.object(server.activity_time.STORE, 'maybe_publish'))


def parent_send():
    """An owner agent's send to worker %13, as agent_tabs delivers it (B1405)."""
    with review_links.agent_delivery('%13', worker_thread=WORKER_THREAD):
        pass


class ReviewLocationTests(unittest.TestCase):
    def test_normalizes_callback_location(self):
        folder = '/worktree'
        identity = {'path': '/repo/.git/worktrees/worktree', 'dev': 1, 'ino': 2}
        for value, expected in (
            (folder, (folder, None)),
            ((folder, identity), (folder, identity)),
            ((folder, {'path': 'relative', 'dev': 1, 'ino': 2}), (folder, None)),
            (None, (None, None)),
            ('', (None, None)),
            (('', identity), (None, None)),
            ((folder,), (None, None)),
            ([folder, identity], (None, None)),
        ):
            with self.subTest(value=value):
                self.assertEqual(review_links._location(value), expected)
        _, returned = review_links._location((folder, identity))
        self.assertIsNot(returned, identity)


class ReviewLinksTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.file = Path(temporary.name) / 'cache' / 'review-links.json'
        self.enterContext(patch.object(review_links, 'FILE', self.file))
        self.used_file = self.file.with_name('review-links-used.json')
        self.enterContext(patch.object(review_links, 'USED_FILE', self.used_file))
        receipts = Path(temporary.name) / 'receipts'
        self.enterContext(patch.object(injected_prompts.paths, 'CACHE', receipts))
        self.enterContext(patch.object(injected_prompts, 'ROOT', receipts / 'injected'))
        # Existing mock sends have no receipts. Timed historical fixtures precede the cutover.
        injected_prompts._write(receipts / 'injected-since.json', {'since_ms': 4_102_444_800_000})
        self.enterContext(patch.object(review_links, '_last_sent', {}))
        self.enterContext(patch.object(review_links, '_last_defer_probe', {}))
        self.enterContext(patch.object(review_links, '_last_quiet_probe', {}))
        self.enterContext(patch.object(review_links, '_last_turn_probe', {}))
        self.enterContext(patch.object(review_links, '_feedback_in_flight', {}))
        # B368: the repository of each review folder. Fixture folders are not real checkouts.
        self.repos = {}
        self.enterContext(patch.object(review_links.review_scope, 'repo_identity',
                                       side_effect=lambda folder: deepcopy(self.repos.get(folder))))
        self.worktrees = []
        self.list_worktrees = self.enterContext(patch.object(review_links.review_scope, 'worktrees',
                                                              side_effect=lambda git_dir: self.worktrees))
        self.git_dirs = {}
        self.worktree_records = self.enterContext(patch.object(
            review_links.review_scope, 'worktree_git_dirs', side_effect=lambda git_dir: {
                folder: dict(self.git_dirs[folder]) for folder, _ in self.worktrees or () if folder in self.git_dirs
            }))
        live_git_dir_key = commit_gate.live_git_dir_key
        self.enterContext(patch.object(commit_gate, 'live_git_dir_key', side_effect=lambda folder:
                                       commit_gate.git_dir_key(self.git_dirs[folder]) if folder in self.git_dirs
                                       else live_git_dir_key(folder)))
        self.clock = self.enterContext(own_time(review_links, monotonic=Mock(return_value=1000)))
        transcript = Path(temporary.name) / 'worker.jsonl'
        transcript.touch()
        self.worker = dict(id='%13', agent='codex', thread=WORKER_THREAD, transcript=str(transcript))
        self.reviewer = dict(id='%12', agent='claude', thread=THREAD, writable=True)
        self.states = {'%13': 'Idle', '%12': 'Idle'}
        self.status = Mock(side_effect=lambda entry: {'state': self.states[entry['id']]})
        self.send = Mock()
        self.alert = Mock()
        self.work_mark = None
        self.review_reply = None
        self.input_empty = None
        self.turn_source = None
        self.wake_open = None
        # B1267: the worker reports the work done, so a turn with a new commit asks for a review.
        self.final_reply = 'I fixed it.\n\nNeeds you: no'
        self.turn_reply = lambda entry: self.final_reply
        self.request_send = None
        self.scope = None
        self.commit = None
        self.folder = None
        self.fresh = None
        self.level = None
        self.parent = None
        self.entries = [self.worker, self.reviewer]
        self.reply = Mock(return_value='I fixed it.')
        self.add()

    def add(self, *, keep_late=False, **extra):
        # A subtest starts again on the same pair: the open request of the one before is not part of it (B885).
        with nullcontext() if keep_late else patch.object(review_links, '_keep_late'):
            review_links.add(**dict({'worker': '%13', 'reviewer': '%12', 'reviewer_thread': THREAD,
                                     'name': 'Fix the bug', 'agent': 'codex', 'reset': True}, **extra))

    def rows(self):
        return json.loads(self.file.read_text())

    def links(self):
        # Legacy fixtures and existing behavioral assertions use a joined view of the watcher state.
        rows = self.rows()
        caps = {(row['worker'], row.get('worker_thread')): row for row in rows
                if isinstance(row, dict) and row.get('cap') is True}
        joined, saved = [], []
        for row in rows:
            if isinstance(row, dict) and row.get('cap') is True:
                if 'saved_at' in row:
                    counts = list(row.get('counts', {}).values())
                    fields = {key: value for key, value in row.items() if key not in ('cap', 'name', 'counts')}
                    saved.append({**fields, **(counts[0] if len(counts) == 1 else {})})
            elif isinstance(row, dict) and isinstance(row.get('worker'), str):
                cap = caps.get((row['worker'], row.get('worker_thread')), {})
                fields = {key: value for key, value in cap.items()
                          if key not in ('cap', 'worker', 'worker_thread', 'name', 'saved_at', 'pending_reset', 'counts')}
                counts = cap.get('counts', {}).get(review_links._reviewer_key(row), {})
                joined.append({**row, **fields, **counts, **({'paused': True} if cap.get('unreadable') else {})})
            else:
                joined.append(row)
        return saved + joined

    def observe(self, *, entries=None, elapsed=6, turn_open=None, **states):
        self.clock.return_value += elapsed
        self.states.update(states)
        review_links.observe(entries if entries is not None else self.entries,
                             self.status, self.send, self.reply, alert=self.alert, work_mark=self.work_mark,
                             review_reply=self.review_reply, turn_source=self.turn_source,
                             level=self.level, parent=self.parent,
                             scope=self.scope, commit=self.commit, fresh=self.fresh, folder=self.folder,
                             turn_reply=self.turn_reply, request_send=self.request_send, turn_open=turn_open,
                             wake_open=self.wake_open, input_empty=self.input_empty,
                             read_stall_notice=server.review_stall_notice, turn_mark=self.turn_mark,
                             sampled_status={pane: {'state': state} for pane, state in self.states.items()})

    turn_mark = None

    def test_idle_review_forwards_anchored_reply_before_unrelated_turn(self):
        path, request = self.review_transcript()
        self.reply.return_value = 'Unrelated reply'
        write_records(path, [claude('user', request), claude_final('APPROVED fine'), CLAUDE_DONE,
                             claude('user', 'Other request'), claude_final('Unrelated reply'), CLAUDE_DONE])
        self.observe()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.worker)
        self.assertIn('APPROVED fine', self.send.call_args.args[1])
        self.assertNotIn('Unrelated reply', self.send.call_args.args[1])
        self.assertFalse(self.links()[0]['awaiting'])
        self.assertNotIn('request_id', self.links()[0])

    def test_unkeyed_queued_message_keeps_approval_forwardable_once_after_watcher_restart(self):
        self.bind()
        self.repos['/work/my tree'] = self.REPO
        path, request = self.review_transcript()
        link, = self.links()
        self.assertTrue(link['awaiting'])
        self.assertEqual(link['review_commit'], self.HASH)
        self.enterContext(patch.object(paths, 'PARSERS', self.file.parent / 'parsers'))
        store = parser_store.ParserStore('review', server.REVIEW_PARSER_VERSION, pending=review_links.REPLY_PENDING)
        write_records(path, [claude('user', request)])
        with patch.object(server, 'REVIEW_PARSERS', store):
            self.assertIs(server.review_reply(self.reviewer, link['request_id']), review_links.REPLY_PENDING)
        store.save()

        # A queued Claude message without a review id belongs to the running request.
        queued = {'type': 'attachment', 'isSidechain': False, 'renderedRole': 'system', 'version': '2.1.335',
                  'attachment': {'type': 'queued_command', 'prompt': 'Continue the existing review.',
                                 'commandMode': 'prompt', 'origin': {'kind': 'human'}, 'humanTurn': True}}
        write_records(path, [queued, claude_final(f'APPROVED {self.HASH}'), CLAUDE_DONE], mode='a')
        self.send.assert_not_called()

        restart = parser_store.ParserStore(store.name, store.version, pending=store.pending)
        self.assertIn(self.reviewer['id'], restart.records)
        with patch.object(server, 'REVIEW_PARSERS', restart), \
                patch.object(review_links, '_feedback_in_flight', {}), \
                patch.object(review_links, '_last_sent', {}), \
                patch.object(review_links, '_last_defer_probe', {}):
            self.observe()
            self.send.assert_called_once_with(self.worker, ANY, 'Idle')
            self.assertTrue(self.send.call_args.args[1].startswith(f'[Tether review] Approved by the reviewer tab '
                                                                  f'(%12) for commit {self.HASH}:'))
            for _ in range(3):
                self.observe()
            self.send.assert_called_once()

        link, = self.links()
        self.assertEqual(link['approved_commit'], self.HASH)
        self.assertFalse(link['awaiting'])

    def test_busy_review_forwards_queued_request_reply_on_first_idle(self):
        self.observe(**{'%12': 'Working'})
        path, request = self.review_transcript()
        self.assertTrue(self.links()[0]['reviewer_busy_send'])
        self.reply.return_value = 'Unrelated reply'
        write_records(path, [claude('user', 'Existing task'),
                             {'type': 'attachment', 'attachment': {'type': 'queued_command', 'prompt': request}},
                             claude_final('APPROVED mid-turn'), CLAUDE_DONE,
                             claude('user', 'Other request'), claude_final('Unrelated reply'), CLAUDE_DONE])
        self.observe(**{'%12': 'Idle'})
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.worker)
        self.assertIn('APPROVED mid-turn', self.send.call_args.args[1])
        self.assertNotIn('Unrelated reply', self.send.call_args.args[1])
        self.assertFalse(self.links()[0]['awaiting'])
        self.assertNotIn('reviewer_busy_send', self.links()[0])
        self.assertNotIn('request_id', self.links()[0])

    def test_busy_review_waits_until_request_reaches_conversation(self):
        self.review_reply = Mock(return_value=None)
        self.observe(**{'%12': 'Working'})
        self.request_review()
        request_id = self.links()[0]['request_id']
        self.send.reset_mock()
        self.reply.reset_mock()
        self.reply.return_value = 'Unrelated reply'
        self.observe(**{'%12': 'Idle'})
        self.review_reply.assert_called_once_with(self.reviewer, request_id)
        self.send.assert_not_called()
        self.reply.assert_not_called()
        self.assertTrue(self.links()[0]['awaiting'])
        self.assertEqual(self.links()[0]['idle_ticks'], 1)
        self.review_reply.return_value = 'Fix the regression.'
        self.observe()
        self.assertEqual(self.send.call_args.args[0], self.worker)
        self.assertIn('Fix the regression.', self.send.call_args.args[1])
        self.assertNotIn('Unrelated reply', self.send.call_args.args[1])
        self.assertFalse(self.links()[0]['awaiting'])
        self.assertNotIn('request_id', self.links()[0])

    def test_missing_or_empty_anchored_reply_resends_after_30_idle_ticks(self):
        for reply in (None, ''):
            with self.subTest(reply=reply):
                self.add()
                self.bind()
                self.work_mark = lambda entry: 'same work'
                self.alert.reset_mock()
                self.review_reply = Mock(return_value=reply)
                self.request_review()
                request_id = self.links()[0]['request_id']
                self.send.reset_mock()
                self.reply.reset_mock()
                self.reply.return_value = 'Unrelated reply'
                self.observe(**{'%12': 'Working'})
                for tick in range(1, 30):
                    self.observe(**{'%12': 'Idle'})
                    self.assertTrue(self.links()[0]['awaiting'])
                    self.assertEqual(self.links()[0]['idle_ticks'], tick)
                refreshed = self.deliver_resend(request_id)
                self.assertNotIn('empty_turn', refreshed)
                self.assertFalse(refreshed['request_unchanged'])
                self.assertNotIn('stalled', refreshed)

    def deliver_resend(self, request_id):
        self.observe()
        self.observe()
        self.alert.assert_not_called()
        self.send.assert_called_once()
        reviewer, text, _ = self.send.call_args.args
        self.assertEqual(reviewer, self.reviewer)
        self.assertIn(f'Tether resends this request: it could not read your reply to review id {request_id}. '
                      'Review the work again and reply in full.', text)
        self.assertNotIn(EMPTY_REQUEST, text)
        link, = self.links()
        self.assertTrue(link['awaiting'])
        self.assertNotEqual(link['request_id'], request_id)
        self.send.reset_mock()
        return link

    def test_pending_review_resends_then_stalls_after_idle_limit_since_working(self):
        path, request = self.review_transcript()
        request_id = self.links()[0]['request_id']
        write_records(path, [claude('user', request)])
        self.reply.return_value = 'Last reviewer reply'

        for _ in range(149):
            self.observe(elapsed=2)
        for _ in range(150):
            self.observe(elapsed=2, **{'%12': 'Working'})
        for _ in range(149):
            self.observe(elapsed=2, **{'%12': 'Idle'})
            self.assertTrue(self.links()[0]['awaiting'])
        self.alert.assert_not_called()

        refreshed = self.deliver_resend(request_id)
        self.review_reply = lambda entry, request_id: review_links.REPLY_PENDING
        for _ in range(149):
            self.observe(elapsed=2)
        self.alert.assert_not_called()
        self.observe(elapsed=2)
        self.assert_raised_stall(refreshed['request_id'], 'Last reviewer reply')
        self.observe()
        self.assert_stall_notice(refreshed['request_id'], resent=True)

    def test_reviewer_with_a_background_task_gets_half_an_hour_then_one_resend(self):
        # B1537: the progress message is not sent to the worker, and a task that never ends does not hold the link.
        self.bind()
        self.review_reply = lambda entry, request_id: review_links.REPLY_BACKGROUND
        self.request_review()
        request_id = self.links()[0]['request_id']
        self.send.reset_mock()
        while self.links()[0].get('background_idle_ticks', 0) < review_links.BACKGROUND_IDLE_TICKS - 1:
            self.observe(elapsed=2)
        self.send.assert_not_called()
        self.alert.assert_not_called()
        self.assertNotIn('pending_idle_ticks', self.links()[0])
        self.assertNotIn('background_idle_ticks', self.deliver_resend(request_id))

    def test_worker_notice_retries_after_second_stall_and_watcher_restart(self):
        self.reply.return_value = '  Latest reviewer\nreply  '
        request_id = self.stall_review()
        self.assert_raised_stall(request_id, 'Latest reviewer reply')
        self.send.side_effect = DraftError('Keep the draft.')
        self.observe()
        self.assert_stall_notice(request_id, resent=True)
        self.send.reset_mock(side_effect=True)
        with patch.object(review_links, '_last_sent', {}), patch.object(review_links, '_feedback_in_flight', {}):
            self.observe()
            self.observe()
            self.assert_stall_notice(request_id, resent=True)
        self.assertEqual(self.alert.call_count, 1)
        self.assertNotIn('stall_notice', self.links()[0])

    def test_stall_notice_waits_for_busy_worker_and_yields_to_new_request(self):
        for held in (False, True):
            with self.subTest(held=held):
                self.add()
                self.worker['agent'] = 'claude'
                self.turn_source = None
                self.bind()
                self.stall_review()
                if held:
                    review_links.hold('%13', '%12')
                started = review_links.time.time()
                self.observe(**{'%13': 'Working'})
                self.send.assert_not_called()
                self.bind(self.NEXT)
                self.turn_source = lambda entry: ('user', started, started + 1)
                self.observe(**{'%13': 'Idle'})
                if held:
                    self.send.assert_not_called()
                    review_links.resume('%13', '%12')
                    self.observe()
                self.observe()
                self.send.assert_called_once()
                self.assertEqual(self.send.call_args.args[0], self.reviewer)
                self.assertIn(f'Commit under review: {self.NEXT}', self.send.call_args.args[1])
                self.assertNotIn('stall_notice', self.links()[0])

    def test_queued_stall_prompt_does_not_hide_an_earlier_work_turn(self):
        self.bind()
        request_id = self.stall_review()
        sent_at = review_links.time.time()
        rows = self.rows()
        link, cap = rows
        link.update(seen_working=True, worker_busy_send=True)
        link.pop('stall_notice')
        cap.update(review_prompts=[['review-stall', sent_at]],
                   feedback_turn={'sent_at': sent_at, 'phase': 'queued'})
        self.file.write_text(json.dumps(rows))
        self.bind(self.NEXT)
        self.turn_source = lambda entry: ('user', sent_at - 1, sent_at + 1)
        self.observe()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertIn(f'Commit under review: {self.NEXT}', self.send.call_args.args[1])
        self.assertNotEqual(self.links()[0]['request_id'], request_id)

    def test_stall_notice_rechecks_idle_inside_the_guarded_send(self):
        self.bind()
        self.stall_review()
        self.fresh = lambda entry: {'state': self.states[entry['id']]}

        def guarded(entry, text, state, *, ready):
            if entry is self.worker:
                self.states['%13'] = 'Working'
            if not ready():
                return False
            self.send(entry, text, state)
            return True

        self.request_send = guarded
        self.observe()
        self.send.assert_not_called()
        self.observe()
        self.bind(self.NEXT)
        self.observe(**{'%13': 'Idle'})
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertIn(f'Commit under review: {self.NEXT}', self.send.call_args.args[1])

    def replay_stall_notice_intent(self):
        request_id = self.stall_review()

        def stop_before_send(entry, text, state, *, ready):
            self.assertIs(entry, self.worker)
            self.assertTrue(ready())
            raise OSError('Watcher stopped before writing to the terminal.')

        # Save the actual intent and exit before the mock terminal takes a write.
        self.request_send = stop_before_send
        self.observe()
        self.send.assert_not_called()
        self.request_send = None
        link, = self.links()
        self.assertEqual(link['stall_notice'], request_id)
        self.assertEqual(link['stall_notice_sent'], request_id)
        return request_id, link['feedback_turn']['sent_at']

    def test_restarted_watcher_sends_unsent_stall_notice_once(self):
        request_id, _ = self.replay_stall_notice_intent()
        with patch.object(review_links, '_last_sent', {}), patch.object(review_links, '_feedback_in_flight', {}):
            for _ in range(3):
                self.observe()
        self.assert_stall_notice(request_id, resent=True)
        link, = self.links()
        self.assertNotIn('stall_notice', link)
        self.assertEqual(link['stall_notice_sent'], request_id)

    def test_restarted_watcher_requires_current_stall_prompt_and_waits_for_idle(self):
        request_id, sent_at = self.replay_stall_notice_intent()
        # A matching assistant reply, an older prompt, and a prompt for another stall prove nothing.
        text = self.stall_notice_text(request_id, resent=True)
        wrong_id = '00000000' if request_id != '00000000' else 'ffffffff'
        write_records(Path(self.worker['transcript']), [
            dict(codex('user', text), timestamp=datetime.fromtimestamp(sent_at - 1, timezone.utc).isoformat()),
            legacy_prompt(codex('assistant', text)),
            legacy_prompt(codex('user', self.stall_notice_text(wrong_id, resent=True))),
        ])
        with patch.object(review_links, '_last_sent', {}), patch.object(review_links, '_feedback_in_flight', {}):
            self.observe(**{'%13': 'Working'})
            self.send.assert_not_called()
            self.assertEqual(self.links()[0]['stall_notice'], request_id)
            self.observe(**{'%13': 'Idle'})
        self.assert_stall_notice(request_id, resent=True)

    def test_restarted_watcher_clears_stall_notice_already_in_worker_transcript(self):
        request_id, sent_at = self.replay_stall_notice_intent()
        text = self.stall_notice_text(request_id, resent=True)
        write_records(Path(self.worker['transcript']), [
            legacy_prompt(codex('user', text + '\n\n[Tether id 0123456789abcdef]')),
            legacy_prompt(codex('user', 'An unrelated later prompt')),
        ])
        # A saved round-2 intent has its timestamp on the cap marker only.
        rows = self.rows()
        rows[0].pop('stall_notice_at')
        self.file.write_text(json.dumps(rows))
        with patch.object(review_links, '_last_sent', {}), patch.object(review_links, '_feedback_in_flight', {}):
            self.observe()
            self.observe()
        self.send.assert_not_called()
        link, = self.links()
        self.assertNotIn('stall_notice', link)
        self.assertEqual(link['stall_notice_sent'], request_id)
        self.assertIn(['review-stall', sent_at], link['review_prompts'])

    def test_watcher_leaves_in_flight_stall_notice_to_the_active_send(self):
        request_id = self.stall_review()

        def guarded_send(entry, text, state, *, ready):
            self.assertTrue(ready())
            with patch.object(server, 'review_stall_notice') as read_notice:
                self.observe()
                read_notice.assert_not_called()
            self.send.assert_not_called()
            self.assertEqual(self.links()[0]['stall_notice'], request_id)
            return self.send(entry, text, state)

        self.request_send = guarded_send
        self.observe()
        self.assert_stall_notice(request_id, resent=True)
        self.assertNotIn('stall_notice', self.links()[0])

    def test_restarted_watcher_accepts_bound_review_receipt_for_stall_notice(self):
        request_id, _ = self.replay_stall_notice_intent()
        text = self.stall_notice_text(request_id, resent=True)
        with injected_prompts.track_send(self.worker, text, 'review') as wire:
            write_records(Path(self.worker['transcript']), [codex('user', wire)])
        with patch.object(review_links, '_last_sent', {}), patch.object(review_links, '_feedback_in_flight', {}):
            self.observe()
        self.send.assert_not_called()
        self.assertNotIn('stall_notice', self.links()[0])
        self.assertEqual(self.links()[0]['stall_notice_sent'], request_id)

    def test_restarted_watcher_counts_thirty_unreadable_stall_notice_ticks(self):
        request_id, sent_at = self.replay_stall_notice_intent()
        path = Path(self.worker['transcript'])
        self.worker['transcript'] = str(path.with_suffix('.missing'))
        self.turn_source = server.review_turn_source
        with patch('review_links.sys.stderr', new_callable=io.StringIO) as stderr:
            for until in (15, 29):
                # Drop in-memory state between batches to prove the count lives in the store.
                with patch.object(review_links, '_last_sent', {}), patch.object(review_links, '_feedback_in_flight', {}):
                    for _ in range(self.links()[0].get('stall_notice_unreadable_ticks', 0), until):
                        self.observe()
                link, = self.links()
                self.assertEqual(link['stall_notice_unreadable_ticks'], until)
                self.assertEqual(link['stall_notice'], request_id)
                self.send.assert_not_called()
            self.assertEqual(stderr.getvalue(), '')
            self.observe()
            link, = self.links()
            self.assertNotIn('stall_notice', link)
            self.assertNotIn('stall_notice_unreadable_ticks', link)
            self.assertEqual(link['stall_notice_sent'], request_id)
            self.assertIn(['review-stall', sent_at], link['review_prompts'])
            self.worker['transcript'] = str(path)
            self.observe()
            self.observe()
        self.send.assert_not_called()
        self.assertEqual(stderr.getvalue().splitlines(), [
            f'review stall notice counted as sent after 30 unreadable ticks: worker=%13 request={request_id}'])

    def test_restarted_watcher_rechecks_stall_notice_when_transcript_recovers(self):
        for arrived in (False, True):
            with self.subTest(arrived=arrived):
                self.add()
                request_id, _ = self.replay_stall_notice_intent()
                path = Path(self.worker['transcript'])
                self.worker['transcript'] = str(path.with_suffix('.missing'))
                with patch.object(review_links, '_last_sent', {}), patch.object(review_links, '_feedback_in_flight', {}):
                    self.observe()
                    self.send.assert_not_called()
                    self.assertEqual(self.links()[0]['stall_notice_unreadable_ticks'], 1)
                    self.worker['transcript'] = str(path)
                    write_records(path, [legacy_prompt(codex('user', self.stall_notice_text(request_id, resent=True)))]
                                  if arrived else [])
                    self.observe()
                    self.observe()
                if arrived:
                    self.send.assert_not_called()
                else:
                    self.assert_stall_notice(request_id, resent=True)
                self.assertNotIn('stall_notice', self.links()[0])
                self.assertNotIn('stall_notice_unreadable_ticks', self.links()[0])

    def test_stall_notice_write_failure_after_send_does_not_send_again(self):
        request_id = self.stall_review()
        write = review_links._write
        self.send.side_effect = lambda entry, text, state: write_records(
            Path(entry['transcript']), [legacy_prompt(codex('user', text))])

        def fail_after_send(*args, **kwargs):
            if self.send.called:
                raise OSError('Store write failed after the notice reached the worker.')
            return write(*args, **kwargs)

        with patch.object(review_links, '_write', side_effect=fail_after_send):
            self.observe()
        self.assert_stall_notice(request_id, resent=True)
        with patch.object(review_links, '_last_sent', {}), patch.object(review_links, '_feedback_in_flight', {}):
            self.observe()
            self.observe()
        self.assert_stall_notice(request_id, resent=True)

    def test_stall_notice_saves_its_prompt_and_feedback_before_terminal_write(self):
        self.bind()
        self.worker['agent'] = 'antigravity'
        request_id = self.stall_review()
        write = review_links._write
        before_send = []

        def send_notice(entry, text, state):
            before_send.extend(self.links())
            write_records(Path(entry['transcript']), [
                {'type': 'USER_INPUT', 'step_index': 1, 'content': f'<USER_REQUEST>{text}</USER_REQUEST>',
                 'created_at': datetime.now(timezone.utc).isoformat()}])

        self.send.side_effect = send_notice

        def fail_after_send(*args, **kwargs):
            if before_send:
                raise OSError('Store write failed after the notice reached the worker.')
            return write(*args, **kwargs)

        with patch.object(review_links, '_write', side_effect=fail_after_send):
            self.observe()
        self.assert_stall_notice(request_id, resent=True)
        link, = before_send
        self.assertEqual(link['stall_notice_sent'], request_id)
        feedback = link['feedback_turn']
        self.assertEqual(feedback['phase'], 'pending')
        self.assertIn(['review-stall', feedback['sent_at']], link['review_prompts'])

        self.send.reset_mock(side_effect=True)
        self.turn_source = lambda entry: ('unknown', None, None)
        with patch.object(review_links, '_last_sent', {}), patch.object(review_links, '_feedback_in_flight', {}):
            self.request_review()
        self.send.assert_not_called()
        link, = self.links()
        self.assertNotIn('review_prompts', link)
        self.assertNotIn('feedback_turn', link)
        self.assertFalse(link['seen_working'])

    def test_refused_stall_notice_rolls_back_only_its_own_prompt_and_feedback(self):
        for refusal in (False, DraftError('Keep the draft.'), RuntimeError('Pane too small.')):
            with self.subTest(refusal=refusal):
                self.add()
                self.bind()
                self.send.reset_mock(side_effect=True, return_value=True)
                self.turn_source = None
                request_id = self.stall_review()
                rows = self.rows()
                older = ['review-correction', review_links.time.time() - 1]
                prior_feedback = {'sent_at': older[1], 'phase': 'pending'}
                rows[1].update(review_prompts=[older], feedback_turn=prior_feedback)
                self.file.write_text(json.dumps(rows))
                self.turn_source = lambda entry: ('background', None, None)
                before_send = []

                def reject(*args):
                    before_send.extend(self.links())
                    if refusal is False:
                        return False
                    raise refusal

                self.send.side_effect = reject
                self.observe()
                link, = before_send
                marker = ['review-stall', link['feedback_turn']['sent_at']]
                self.assertIn(marker, link['review_prompts'])
                self.assertEqual(link['stall_notice_sent'], request_id)
                link, = self.links()
                self.assertNotIn('stall_notice_sent', link)
                self.assertEqual(link['stall_notice'], request_id)
                self.assertEqual(link['review_prompts'], [older])
                self.assertEqual(link['feedback_turn'], prior_feedback)

    def test_refused_stall_notice_rolls_back_its_marker_after_the_card_resumes(self):
        self.bind()
        request_id = self.stall_review()

        def refuse(*args):
            review_links.resume_stalled('%13', '%12', request_id, 'resend')
            return False

        self.send.side_effect = refuse
        self.observe()
        link, = self.links()
        self.assertEqual(link['resend_from'], request_id)
        self.assertNotIn('stall_notice_sent', link)
        self.assertNotIn('review_prompts', link)
        self.assertNotIn('feedback_turn', link)

    def test_unknown_delivery_does_not_repeat_stall_notice_or_resend(self):
        for notice, guarded in product((False, True), repeat=2):
            with self.subTest(notice=notice, guarded=guarded):
                self.add()
                self.bind()
                self.send.reset_mock(side_effect=True)
                self.alert.reset_mock()
                self.worker['agent'] = 'antigravity' if notice else 'codex'
                self.reviewer['agent'] = 'claude' if notice else 'antigravity'
                self.request_send = None
                if notice:
                    request_id = self.stall_review()
                else:
                    self.request_review()
                    for _ in range(30):
                        self.observe()
                    self.send.reset_mock()
                    request_id = 'b2c3d4e5'

                def guarded_send(*args, ready):
                    return self.send(*args) if ready() else False

                self.request_send = guarded_send if guarded else None
                self.send.side_effect = (terminal_input.DeliveryUnknown({'after': 1}) if guarded
                                         else terminal_input.UnconfirmedDelivery('Read after Enter failed.'))
                with patch.object(review_links.secrets, 'token_hex', return_value=request_id):
                    self.observe()
                self.send.reset_mock(side_effect=True)
                with patch.object(review_links, '_last_sent', {}), patch.object(review_links, '_feedback_in_flight', {}):
                    self.observe()
                self.send.assert_not_called()
                link, = self.links()
                if notice:
                    self.assertEqual(link['stall_notice_sent'], request_id)
                    self.assertIn(['review-stall', link['feedback_turn']['sent_at']], link['review_prompts'])
                else:
                    self.assertTrue(link['awaiting'])
                    self.assertEqual(link['request_id'], request_id)
                    self.assertEqual(link['stall_resent'], request_id)
                    for _ in range(29):
                        self.observe()
                    self.assert_raised_stall(request_id, 'I fixed it.')

    def test_stall_notice_waits_at_most_sixty_ticks_for_pending_work_across_restart(self):
        for held, clipped in ((False, False), (True, True)):
            with self.subTest(held=held, clipped=clipped):
                self.add()
                self.alert.reset_mock()
                self.send.reset_mock()
                self.states.update({'%13': 'Idle', '%12': 'Idle'})
                self.turn_source = None
                self.bind()
                request_id = self.stall_review()
                if held:
                    review_links.hold('%13', '%12')
                self.bind(self.NEXT)
                self.turn_source = Mock(return_value=('user', None, None))
                self.observe(**{'%13': 'Working', '%12': 'Input needed'})
                self.observe(**{'%13': 'Idle'})
                for _ in range(28):
                    self.observe()
                self.send.assert_not_called()
                self.assertEqual(self.links()[0]['stall_notice_ticks'], 30)
                with patch.object(review_links, '_last_sent', {}), patch.object(review_links, '_feedback_in_flight', {}):
                    for _ in range(30):
                        self.observe()
                    self.send.assert_not_called()
                    self.assertEqual(self.links()[0]['stall_notice_ticks'], 60)
                    self.observe(**{'%13': 'Working'})
                    self.send.assert_not_called()
                    self.observe(**{'%13': 'Idle'})
                self.assert_stall_notice(request_id, resent=True)

                self.send.reset_mock()
                self.observe(**{'%13': 'Working'})
                self.turn_source.return_value = ('unknown' if clipped else 'review-stall', None, None)
                self.observe(**{'%13': 'Idle'})
                self.send.assert_not_called()
                link, = self.links()
                self.assertTrue(link['seen_working'])
                self.assertEqual(bool(link.get('held_work')), held)
                self.assertNotIn('feedback_turn', link)
                if held:
                    review_links.resume('%13', '%12')
                self.observe(**{'%12': 'Idle'})
                self.send.assert_called_once_with(self.reviewer, ANY, 'Idle')
                self.assertIn(f'Commit under review: {self.NEXT}', self.send.call_args.args[1])
                self.assertNotIn('stall_notice', self.links()[0])
                self.turn_source = None

    def test_stall_notice_answer_preserves_queued_resend_and_pending_work(self):
        self.bind()
        request_id = self.stall_review()
        self.observe()
        self.assert_stall_notice(request_id, resent=True)
        # The card can queue a resend before the notice answer ends.
        review_links.resume_stalled('%13', '%12', request_id, 'resend')
        rows = self.rows()
        rows[0].update(seen_working=True, held_work=True)
        self.file.write_text(json.dumps(rows))
        self.send.reset_mock()
        self.turn_source = lambda entry: ('review-stall', None, None)
        self.observe(**{'%12': 'Input needed'})
        self.send.assert_not_called()
        link, = self.links()
        self.assertTrue(link['seen_working'])
        self.assertTrue(link['held_work'])
        self.assertEqual(link['resend_from'], request_id)
        self.observe(**{'%12': 'Idle'})
        self.send.assert_called_once_with(self.reviewer, ANY, 'Idle')
        self.assertIn(f'read your reply to review id {request_id}', self.send.call_args.args[1])

    def test_stall_alert_retries_after_restart_before_sending_notice(self):
        self.alert.side_effect = [RuntimeError('Push service unavailable.'), False]
        self.reply.return_value = '  The stalled\nreply.  '
        request_id = self.stall_review()
        self.alert.assert_called_once()
        self.observe()
        self.assertEqual(self.alert.call_count, 2)
        self.send.assert_not_called()
        self.alert.reset_mock(side_effect=True)
        self.reply.return_value = 'A different reply after restart.'
        with patch.object(review_links, '_last_sent', {}), patch.object(review_links, '_feedback_in_flight', {}):
            self.observe()
            self.assert_raised_stall(request_id, 'The stalled reply.')
            self.observe()
            self.assert_stall_notice(request_id, resent=True)
            self.observe()
        self.assert_stall_notice(request_id, resent=True)
        self.alert.assert_called_once()

    def test_new_work_delivery_clears_failed_stall_alert_and_notice(self):
        self.bind()
        self.alert.return_value = False
        self.stall_review()
        self.bind(self.NEXT)
        self.observe(**{'%13': 'Working'})
        self.send.assert_not_called()
        self.alert.reset_mock(return_value=True)
        self.observe(**{'%13': 'Idle'})
        self.observe()
        self.send.assert_called_once()
        self.assertIn(f'Commit under review: {self.NEXT}', self.send.call_args.args[1])
        self.alert.assert_not_called()
        self.assertNotIn('stall_alert', self.links()[0])
        self.assertNotIn('stall_notice', self.links()[0])

    def test_overlapping_stall_ticks_do_not_repeat_alert_or_worker_notice(self):
        self.review_reply = lambda entry, request_id: None
        self.request_review()
        request_id = self.links()[0]['request_id']
        self.send.reset_mock()
        for _ in range(29):
            self.observe()
        resent = self.deliver_resend(request_id)
        for _ in range(29):
            self.observe()

        def overlap(entry):
            self.reply.side_effect = None
            self.observe()
            self.observe()
            return 'I fixed it.'

        def overlap_alert(*args, **kwargs):
            self.observe()
            self.send.assert_not_called()

        self.reply.side_effect = overlap
        self.alert.side_effect = overlap_alert
        self.observe()
        self.observe()
        self.assert_raised_stall(resent['request_id'], 'I fixed it.')
        self.assert_stall_notice(resent['request_id'], resent=True)

    def assert_raised_stall(self, request_id, preview):
        link, = self.links()
        self.assertFalse(link['awaiting'])
        self.assertEqual(link['stalled'], request_id)
        self.assertNotIn('request_id', link)
        self.assertNotIn('pending_idle_ticks', link)
        self.alert.assert_called_once_with('Review stalled',
            '“Fix the bug”: Tether could not find the reviewer reply. '
            f'Ask the reviewer again, or send its latest reply. Latest reply: “{preview}”', '%13',
            review={'worker': '%13', 'reviewer': '%12', 'id': request_id})

    def assert_stall_notice(self, request_id, *, resent=False):
        self.send.assert_called_once_with(self.worker, self.stall_notice_text(request_id, resent=resent), 'Idle')

    @staticmethod
    def stall_notice_text(request_id, *, resent=False):
        suffix = ' after one automatic resend' if resent else ''
        return (f'[Tether review] Stalled review: Tether could not read the reply of reviewer %12 to review id '
                f'{request_id}{suffix}. The review is not approved: do not push, deploy or merge on it. '
                'Mak has a "Review stalled" card to resend the request or forward the reviewer\'s latest reply. '
                'Tell Mak in one line that the review of this tab is stalled, then stop and wait.')

    def test_approved_resend_ends_chain_and_new_work_can_resend(self):
        self.bind()
        self.request_review()
        request_id = self.links()[0]['request_id']
        self.send.reset_mock()
        for _ in range(29):
            self.observe()
        self.deliver_resend(request_id)
        self.finish_review(f'APPROVED {self.HASH}')
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.worker)
        self.assertIn(f'APPROVED {self.HASH}', self.send.call_args.args[1])
        self.assertNotIn('stall_resent', self.links()[0])
        self.bind(self.NEXT)
        self.request_review()
        request_id = self.links()[0]['request_id']
        self.send.reset_mock()
        for _ in range(29):
            self.observe()
        self.deliver_resend(request_id)

    def test_undelivered_automatic_resend_raises_stall_after_sixty_ticks(self):
        for held in (True, False):
            with self.subTest(held=held):
                self.add()
                self.alert.reset_mock()
                self.review_reply = lambda entry, request_id: None
                self.request_review()
                request_id = self.links()[0]['request_id']
                self.send.reset_mock()
                if held:
                    review_links.hold('%13', '%12')
                for _ in range(30 + 59):
                    self.observe(**{'%13': 'Idle' if held else 'Working'})
                self.alert.assert_not_called()
                self.send.assert_not_called()
                self.observe()
                self.assert_raised_stall(request_id, 'I fixed it.')
                self.observe(**{'%13': 'Idle' if held else 'Input needed'})
                if not held:
                    self.send.assert_not_called()
                    self.turn_source = lambda entry: 'review-notice'
                    self.observe(**{'%13': 'Idle', '%12': 'Input needed'})
                    self.observe()
                self.assert_stall_notice(request_id)

    def test_queued_resend_survives_watcher_restart(self):
        self.bind()
        self.request_review()
        request_id = self.links()[0]['request_id']
        self.send.reset_mock()
        for _ in range(29):
            self.observe()
        self.observe()
        self.send.side_effect = DraftError('Keep the reviewer draft.')
        self.observe()
        self.send.reset_mock(side_effect=True)
        with patch.object(review_links, '_last_sent', {}), patch.object(review_links, '_feedback_in_flight', {}):
            self.deliver_resend(request_id)

    def test_refused_resend_and_notice_release_their_intents(self):
        self.bind()
        self.request_review()
        first_id = self.links()[0]['request_id']
        self.send.reset_mock()
        for _ in range(30):
            self.observe()
        with patch.object(review_links, '_write', side_effect=OSError('Cannot save the intent')):
            self.observe()
        self.send.assert_not_called()

        def refuse(*args, ready):
            self.assertTrue(ready())
            return False

        self.request_send = refuse
        with patch.object(review_links.secrets, 'token_hex', return_value='a1b2c3d4'):
            self.observe()
        self.assertEqual(self.links()[0]['resend_from'], first_id)
        self.assertNotIn('resend_intent', self.links()[0])
        self.request_send = None
        with patch.object(review_links.secrets, 'token_hex', return_value='b2c3d4e5'):
            resent = self.deliver_resend(first_id)
        for _ in range(29):  # deliver_resend has already polled the resent request once.
            self.observe()
        self.send.assert_not_called()
        self.send.return_value = False
        self.observe()
        self.assert_stall_notice(resent['request_id'], resent=True)
        self.assertNotIn('stall_notice_sent', self.links()[0])
        self.send.reset_mock(return_value=True)
        self.observe()
        self.observe()
        self.assert_stall_notice(resent['request_id'], resent=True)

    def test_overlapping_resend_ticks_deliver_one_request(self):
        self.bind()
        self.request_review()
        request_id = self.links()[0]['request_id']
        self.send.reset_mock()
        for _ in range(30):
            self.observe()

        def overlap(entry, text, state):
            self.send.side_effect = None
            self.observe()

        self.send.side_effect = overlap
        self.deliver_resend(request_id)

    def test_resend_write_failure_after_send_recovers_the_same_request(self):
        for guarded in (False, True):
            with self.subTest(guarded=guarded):
                self.add()
                self.bind()
                self.request_review()
                self.send.reset_mock()
                self.alert.reset_mock()
                for _ in range(30):
                    self.observe()
                write = review_links._write
                resend_id = 'b2c3d4e5'

                def fail_after_send(*args, **kwargs):
                    if self.send.called:
                        raise OSError('Store write failed after the resend reached the reviewer.')
                    return write(*args, **kwargs)

                if guarded:
                    def request_send(*args, ready):
                        if not ready():
                            return False
                        self.send(*args)
                        return True

                    self.request_send = request_send
                with patch.object(review_links, '_write', side_effect=fail_after_send), \
                        patch.object(review_links.secrets, 'token_hex', return_value=resend_id):
                    self.observe()
                self.send.assert_called_once()
                self.assertIn(f'Review id: {resend_id}.', self.send.call_args.args[1])
                self.request_send = None
                self.send.reset_mock()
                with patch.object(review_links, '_last_sent', {}), patch.object(review_links, '_feedback_in_flight', {}):
                    for _ in range(29):
                        self.observe()
                    link, = self.links()
                    self.assertTrue(link['awaiting'])
                    self.assertEqual(link['request_id'], resend_id)
                    self.assertEqual(link['stall_resent'], resend_id)
                    self.assertEqual(link['review_commit'], self.HASH)
                    self.assertEqual(link['review_folder'], '/work/my tree')
                    self.send.assert_not_called()
                    self.observe()
                    self.assert_raised_stall(resend_id, 'I fixed it.')
                    self.observe()
                    self.assert_stall_notice(resend_id, resent=True)

    def test_resend_recovery_matches_normal_delivery_for_each_request_kind(self):
        request_id = 'b2c3d4e5'
        for kind in ('automatic', 'UI', 'new work'):
            with self.subTest(kind=kind):
                self.add()
                self.bind()
                if kind == 'UI':
                    old_id = self.stall_review()
                    review_links.resume_stalled('%13', '%12', old_id, 'resend')
                    expected_resend = old_id
                else:
                    self.request_review()
                    for _ in range(30):
                        self.observe()
                    expected_resend = request_id if kind == 'automatic' else None
                if kind == 'new work':
                    self.bind(self.NEXT)
                    self.observe(**{'%13': 'Working'})
                    self.states['%13'] = 'Idle'
                queued = self.file.read_bytes()
                self.send.reset_mock()
                with patch.object(review_links.secrets, 'token_hex', return_value=request_id):
                    self.observe()
                self.send.assert_called_once_with(self.reviewer, ANY, 'Idle')
                expected, = (row for row in self.rows() if row.get('reviewer') == '%12')
                self.assertEqual(expected.get('stall_resent'), expected_resend)

                self.file.write_bytes(queued)
                self.send.reset_mock()
                write = review_links._write

                def fail_after_send(*args, **kwargs):
                    if self.send.called:
                        raise OSError('Store write failed after the request reached the reviewer.')
                    return write(*args, **kwargs)

                with patch.object(review_links, '_last_sent', {}), \
                        patch.object(review_links, '_write', side_effect=fail_after_send), \
                        patch.object(review_links.secrets, 'token_hex', return_value=request_id):
                    self.observe()
                self.send.assert_called_once_with(self.reviewer, ANY, 'Idle')
                with patch.object(review_links, '_last_sent', {}), patch.object(review_links, '_feedback_in_flight', {}):
                    recovered, = (row for row in review_links._read() if row.get('reviewer') == '%12')
                for row in (recovered, expected):  # B1896: the failed write also lost the poll's own turn baseline
                    row.pop('turn_at')
                    row.pop('turn_polled', None)
                self.assertEqual(recovered, expected)

    def test_background_turn_keeps_resend_note_and_does_not_count_as_empty(self):
        for source in ('background', 'unknown-background'):
            with self.subTest(source=source):
                self.add()
                self.bind()
                self.work_mark = lambda entry: 'same work'
                self.turn_source = lambda entry: source
                self.request_review()
                request_id = self.links()[0]['request_id']
                self.send.reset_mock()
                for _ in range(30):
                    self.observe()
                self.observe(**{'%13': 'Working'})
                self.send.assert_not_called()
                self.states['%13'] = 'Idle'
                self.deliver_resend(request_id)
                link, = self.links()
                self.assertFalse(link['request_unchanged'])
                self.assertNotIn('empty_turn', link)
                self.assertEqual(link['stall_resent'], link['request_id'])

    def test_untimed_turn_resends_current_commit_in_the_current_worktree(self):
        for manual in (False, True):
            with self.subTest(manual=manual):
                self.add()
                self.worker['agent'] = 'antigravity'
                self.turn_source = None
                self.bind()
                self.send.reset_mock()
                if manual:
                    request_id = self.stall_review()
                    review_links.resume_stalled('%13', '%12', request_id, 'resend')
                else:
                    self.request_review()
                    request_id = self.links()[0]['request_id']
                    self.send.reset_mock()
                    for _ in range(30):
                        self.observe()
                old_scope = self.scope(self.worker)
                folder, commit = '/work/other tree', self.NEXT
                identity = self.git_directory(folder)
                self.scope = lambda entry: (old_scope if entry.get('review_folder') == old_scope['folder']
                                            else dict(old_scope, commit=commit, folder=folder, git_dir=identity))
                self.turn_source = lambda entry: ('user', None, None)
                self.observe()
                self.send.assert_called_once()
                self.assertIn(f"Commit under review: {commit} in '{folder}'", self.send.call_args.args[1])
                self.assertIn(f'read your reply to review id {request_id}', self.send.call_args.args[1])

    def test_new_worker_turn_replaces_undelivered_resend(self):
        for held in (False, True):
            with self.subTest(held=held):
                self.add()
                self.bind()
                self.work_mark = lambda entry: 'same work'
                self.send.reset_mock()
                self.alert.reset_mock()
                self.request_review()
                request_id = self.links()[0]['request_id']
                self.send.reset_mock()
                for _ in range(30):
                    self.observe()
                if held:
                    review_links.hold('%13', '%12')
                self.bind(self.NEXT)
                for _ in range(2):
                    self.observe(**{'%13': 'Working'})
                self.assertEqual(self.links()[0]['resend_from'], request_id)
                self.send.assert_not_called()
                self.alert.assert_not_called()
                if not held:
                    self.send.return_value = False
                self.observe(**{'%13': 'Idle'})
                if held:
                    self.send.assert_not_called()
                    review_links.resume('%13', '%12')
                else:
                    self.assertEqual(self.links()[0]['resend_from'], request_id)
                    self.send.reset_mock(return_value=True)
                self.observe()
                self.send.assert_called_once()
                self.assertIn(f'Commit under review: {self.NEXT}', self.send.call_args.args[1])
                self.assertIn(f'read your reply to review id {request_id}', self.send.call_args.args[1])
                self.assertNotIn(EMPTY_REQUEST, self.send.call_args.args[1])
                self.assertNotIn('empty_turn', self.links()[0])
                self.assertNotIn('stall_resent', self.links()[0])

    def test_worker_turn_between_ticks_replaces_undelivered_resend(self):
        self.bind()
        self.request_review()
        request_id = self.links()[0]['request_id']
        self.send.reset_mock()
        for _ in range(30):
            self.observe()
        self.bind(self.NEXT)
        now = review_links.time.time()
        self.turn_source = lambda entry: ('user', now + 1, now + 2)
        self.observe()
        self.send.assert_called_once()
        self.assertIn(f'Commit under review: {self.NEXT}', self.send.call_args.args[1])
        self.assertIn(f'read your reply to review id {request_id}', self.send.call_args.args[1])
        self.assertNotIn('stall_resent', self.links()[0])

    def test_deliberate_interrupt_raises_stall_without_resend(self):
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                self.add()
                self.alert.reset_mock()
                self.send.reset_mock()
                path, request = self.review_transcript(agent)
                request_id = self.links()[0]['request_id']
                records = ([claude('user', request),
                            dict(claude('user', '[Request interrupted by user]'), interruptedMessageId='msg_1')]
                           if agent == 'claude' else
                           [codex('user', request), {'type': 'event_msg', 'payload': {
                               'type': 'turn_aborted', 'turn_id': 'turn-1', 'reason': 'interrupted'}}])
                write_records(path, records)
                self.observe()
                self.assert_raised_stall(request_id, 'I fixed it.')
                self.observe()
                self.assert_stall_notice(request_id)

    def test_worker_stall_notice_turn_preserves_cap_and_starts_no_review(self):
        for agent in ('claude', 'codex', 'antigravity'):
            with self.subTest(agent=agent):
                self.add()
                self.worker['agent'] = agent
                self.send.reset_mock()
                request_id = self.stall_review()
                rows = self.rows()
                cap = next(row for row in rows if row.get('cap'))
                self.set_counts(cap, '%12', rounds=2, empty_rounds=1, stale_rounds=1)
                self.file.write_text(json.dumps(rows))
                self.observe()
                self.assert_stall_notice(request_id, resent=True)
                text = self.send.call_args.args[1]
                if agent == 'claude':
                    records = [legacy_prompt(claude('user', text)), claude_final('Stalled.'), CLAUDE_DONE]
                elif agent == 'codex':
                    records = [legacy_prompt(codex('user', text)), codex('assistant', 'Stalled.')]
                else:
                    records = [dict(type='USER_INPUT', step_index=1, content=f'<USER_REQUEST>{text}</USER_REQUEST>'),
                               dict(type='AGENT_RESPONSE', step_index=2, content='Stalled.')]
                with patch.object(server, 'notification_records', return_value=records):
                    source = server.review_turn_source(self.worker)
                    self.assertEqual(source[0], 'review-stall')
                    if agent == 'antigravity':
                        self.assertIsNone(source[1])
                    self.turn_source = server.review_turn_source
                    self.request_review()
                    self.observe()
                self.assert_stall_notice(request_id, resent=True)
                link, = self.links()
                self.assertEqual((link['rounds'], link['empty_rounds'], link['stale_rounds']), (2, 1, 1))
                for key in ('feedback_turn', 'review_prompts', 'restart'):
                    self.assertNotIn(key, link)
                self.turn_source = None

    def replay_antigravity_turns_after_stall_notice(self, *, poll_between):
        self.add()
        self.worker['agent'] = 'antigravity'
        self.turn_source = None
        self.bind()
        request_id = self.stall_review()
        rows = self.rows()
        cap = next(row for row in rows if row.get('cap'))
        self.set_counts(cap, '%12', rounds=2, empty_rounds=1, stale_rounds=1)
        self.file.write_text(json.dumps(rows))
        self.observe()
        self.assert_stall_notice(request_id, resent=True)
        notice = self.send.call_args.args[1]
        self.send.reset_mock()

        self.turn_source = server.review_turn_source
        path = Path(self.worker['transcript'])
        records = [dict(type='USER_INPUT', step_index=1, content=f'<USER_REQUEST>{notice}</USER_REQUEST>')]
        with patch.object(server, 'notification_records', return_value=records):
            write_records(path, records)
            self.observe(**{'%13': 'Working'})
            records.append(dict(type='AGENT_RESPONSE', step_index=2, content='Stalled.'))
            write_records(path, records)
            if poll_between:
                self.observe(**{'%13': 'Idle'})
                self.send.assert_not_called()

            records.append(dict(type='USER_INPUT', step_index=3, content='<USER_REQUEST>Fix the bug.</USER_REQUEST>'))
            write_records(path, records)
            self.observe(**{'%13': 'Working'})
            self.bind(self.NEXT)
            records.append(dict(type='AGENT_RESPONSE', step_index=4, content='Fixed.'))
            write_records(path, records)
            self.observe(**{'%13': 'Idle'})

    def test_antigravity_user_turn_after_stall_notice_requests_review_with_or_without_idle_poll(self):
        states = []
        for poll_between in (False, True):
            self.replay_antigravity_turns_after_stall_notice(poll_between=poll_between)
            link, = self.links()
            states.append({key: link[key] for key in ('rounds', 'empty_rounds', 'stale_rounds', 'restart',
                                                      'review_prompts', 'feedback_turn', 'seen_working')
                           if key in link})
            cap, = (row for row in self.rows() if row.get('cap'))
            states[-1]['counts'] = cap['counts']
            with self.subTest(poll_between=poll_between):
                self.send.assert_called_once()
                self.assertEqual(self.send.call_args.args[0], self.reviewer)
                self.assertIn(f'Commit under review: {self.NEXT}', self.send.call_args.args[1])
        self.assertEqual(states[0], states[1])

    def test_relay_source_requires_exact_stall_notice_head_and_tail(self):
        for resent in (False, True):
            text = self.stall_notice_text('1234abcd', resent=resent)
            self.assertEqual(review_links._relay_source(text), 'review-stall')
            self.assertIsNone(review_links._relay_source(text.replace('Stalled review:', 'A stalled review:')))
            self.assertIsNone(review_links._relay_source(text.replace('stop and wait.', 'keep working.')))

    def test_stalled_alert_preview_strips_flattens_and_bounds_the_reply(self):
        for reply, preview in [('  First line\nSecond line  ', 'First line Second line'),
                               ('x' * 120, 'x' * 120),
                               ('x' * 121, 'x' * 120 + '…'), ('', '')]:
            with self.subTest(reply=reply):
                self.add()
                self.alert.reset_mock()
                self.reply.return_value = reply
                self.stall_review()
                self.assertTrue(self.alert.call_args.args[1].endswith(f'Latest reply: “{preview}”'))
                self.assertIn('stalled_reply', self.links()[0])

    def test_stalled_preview_and_digest_use_the_same_reply_snapshot(self):
        self.review_reply = Mock(return_value=None)
        self.request_review()
        request_id = self.links()[0]['request_id']
        self.send.reset_mock()
        for _ in range(29):
            self.observe()
        request_id = self.deliver_resend(request_id)['request_id']
        for _ in range(29):
            self.observe()
        self.reply.side_effect = ['The reply Mak saw.', 'A newer reply.']
        with patch('review_links.sys.stderr', new_callable=io.StringIO):
            self.observe()
        self.assertTrue(self.alert.call_args.args[1].endswith('Latest reply: “The reply Mak saw.”'))
        self.reply.side_effect = None
        self.reply.return_value = 'The reply Mak saw.'
        updated = review_links.resume_stalled('%13', '%12', request_id, 'latest',
                                              last_reply=self.reply, reviewer_entry=self.reviewer)
        self.assertTrue(updated['awaiting'])

    def threads(self, **changed):
        """The panes' current conversations, as build_listing passes them to stalled()."""
        return {'%13': WORKER_THREAD, '%12': THREAD, '%22': THREAD, '%21': THREAD, **changed}

    def test_stalled_card_and_actions_follow_the_current_conversations(self):
        request_id = self.stall_review()
        self.assertEqual([item['id'] for item in review_links.stalled(self.threads())['%13']], [request_id])
        for side in ('%13', '%12'):
            with self.subTest(switched=side):
                self.assertEqual(review_links.stalled(self.threads(**{side: 'another-thread'})), {})
                self.assertEqual(review_links.stalled({k: v for k, v in self.threads().items() if k != side}), {})
                worker_thread, reviewer_thread = ('another-thread', THREAD) if side == '%13' else (WORKER_THREAD, 'another-thread')
                for action in ('resend', 'latest'):
                    with self.assertRaisesRegex(ValueError, 'no longer stalled'):
                        review_links.resume_stalled('%13', '%12', request_id, action, last_reply=self.reply,
                                                    reviewer_entry=self.reviewer,
                                                    conversations=(worker_thread, reviewer_thread))
        self.assertEqual(self.links()[0]['stalled'], request_id)
        updated = review_links.resume_stalled('%13', '%12', request_id, 'resend',
                                              conversations=(WORKER_THREAD, THREAD))
        self.assertNotIn('stalled', updated)

    def test_stalled_listing_keeps_preview_after_push_delivery(self):
        self.alert.side_effect = RuntimeError('Push service unavailable.')
        self.reply.return_value = '  First line\n' + 'x' * 120 + '  '
        request_id = self.stall_review()
        preview = 'First line ' + 'x' * 109 + '…'
        expected = {'%13': [{'reviewer': '%12', 'id': request_id, 'preview': preview}]}
        self.assertIn('stall_alert', self.links()[0])
        self.assertEqual(review_links.stalled(self.threads()), expected)
        self.alert.reset_mock(side_effect=True)
        self.observe()
        self.assert_raised_stall(request_id, preview)
        self.assertNotIn('stall_alert', self.links()[0])
        self.assertEqual(review_links.stalled(self.threads()), expected)

    def test_stalled_listing_clears_after_either_resume_action(self):
        for action in ('resend', 'latest'):
            with self.subTest(action=action):
                self.add()
                request_id = self.stall_review()
                self.assertEqual(review_links.stalled(self.threads())['%13'][0]['id'], request_id)
                updated = review_links.resume_stalled('%13', '%12', request_id, action,
                                                      last_reply=self.reply, reviewer_entry=self.reviewer)
                self.assertNotIn('stalled_preview', updated)
                self.assertEqual(review_links.stalled(self.threads()), {})

    def test_stalled_listing_reads_legacy_links_with_or_without_pending_push(self):
        legacy = dict(worker='%13', reviewer='%12', stalled='1234abcd', stalled_reply='digest')
        pending = dict(legacy, reviewer='%22', stalled='5678abcd',
                       stall_alert={'id': '5678abcd', 'preview': 'Pending push.'})
        self.file.write_text(json.dumps([legacy, pending]))
        self.assertEqual(review_links.stalled(self.threads()), {'%13': [
            {'reviewer': '%12', 'id': '1234abcd', 'preview': ''},
            {'reviewer': '%22', 'id': '5678abcd', 'preview': 'Pending push.'},
        ]})

    def test_stalled_listing_filters_invalid_panes_and_cleans_invalid_previews(self):
        link = dict(worker='%13', reviewer='%12', stalled='1234abcd', stalled_preview=['Bad type.'])
        rows = [link, dict(link, worker='13'), dict(link, reviewer='%12x'),
                dict(link, reviewer='%21', stalled='BAD', stalled_preview='Invalid id.'),
                dict(worker='%13', reviewer='%22', stalled_preview='Missing id.')]
        self.file.write_text(json.dumps(rows))
        cleaned = (row for row in review_links._read() if 'reviewer' in row)
        self.assertTrue(all('stalled_preview' not in row for row in cleaned))
        self.assertEqual(review_links.stalled(self.threads()), {'%13': [
            {'reviewer': '%12', 'id': '1234abcd', 'preview': ''},
        ]})

    def test_anchored_reply_on_tick_29_forwards_without_stalling(self):
        self.review_reply = Mock(return_value=None)
        self.request_review()
        self.send.reset_mock()
        for _ in range(28):
            self.observe()
        self.review_reply.return_value = 'Fix the regression.'
        self.observe()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.worker)
        self.assertIn('Fix the regression.', self.send.call_args.args[1])
        self.assertFalse(self.links()[0]['awaiting'])
        self.assertNotIn('stalled', self.links()[0])
        self.alert.assert_not_called()

    def stall_review(self):
        self.review_reply = Mock(return_value=None)
        self.request_review()
        with patch('review_links.sys.stderr', new_callable=io.StringIO):
            for _ in range(31):
                self.observe()
            request_id = self.links()[0]['request_id']
            for _ in range(30):
                self.observe()
        self.send.reset_mock()
        return request_id

    def test_resume_stalled_resend_queues_a_fresh_request_for_idle_worker(self):
        self.bind()
        self.work_mark = lambda entry: 'same work'
        request_id = self.stall_review()
        self.assertEqual(self.links()[0]['stall_notice'], request_id)
        updated = review_links.resume_stalled('%13', '%12', request_id, 'resend')
        self.assertEqual(updated, next(row for row in self.rows() if row.get('reviewer') == '%12'))
        self.assertNotIn('stalled', updated)
        self.assertNotIn('stalled_reply', updated)
        self.assertNotIn('stall_notice', updated)
        self.send.assert_not_called()
        updated['name'] = 'Local copy'
        self.assertEqual(self.links()[0]['name'], 'Fix the bug')
        self.observe(**{'%13': 'Input needed'})
        self.send.assert_not_called()
        with patch.object(review_links.secrets, 'token_hex', return_value='b2c3d4e5'):
            self.observe(**{'%13': 'Idle'})
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertIn('Review id: b2c3d4e5.', self.send.call_args.args[1])
        self.assertIn(f'could not read your reply to review id {request_id}', self.send.call_args.args[1])
        self.assertNotIn(EMPTY_REQUEST, self.send.call_args.args[1])
        self.assertNotIn('empty_turn', self.links()[0])
        self.assertNotEqual(self.links()[0]['request_id'], request_id)
        self.assertTrue(self.links()[0]['awaiting'])
        self.assertNotIn('stalled', self.links()[0])
        before = self.file.read_bytes()
        with self.assertRaisesRegex(ValueError, '^This review is no longer stalled\\.$'):
            review_links.resume_stalled('%13', '%12', request_id, 'resend')
        self.assertEqual(self.file.read_bytes(), before)

    def test_new_review_delivery_clears_stalled_only_after_successful_send(self):
        self.stall_review()
        link, = self.links()
        link['send_reply'] = link['stalled_reply']
        self.file.write_text(json.dumps([link]))
        self.send.side_effect = DraftError('Keep the draft.')
        self.request_review()
        self.assertIn('stalled', self.links()[0])
        self.assertIn('stalled_reply', self.links()[0])
        self.assertIn('send_reply', self.links()[0])
        self.assertFalse(self.links()[0]['awaiting'])
        self.send.side_effect = None
        self.observe()
        self.assertNotIn('stalled', self.links()[0])
        self.assertNotIn('stalled_reply', self.links()[0])
        self.assertNotIn('send_reply', self.links()[0])
        self.assertTrue(self.links()[0]['awaiting'])

    def test_resume_stalled_latest_re_stalls_if_reply_changes_before_forwarding(self):
        for working in (False, True):
            with self.subTest(working=working):
                self.add()
                self.reply.return_value = 'The reply Mak saw.'
                with patch.object(review_links.secrets, 'token_hex', return_value='a1b2c3d4'):
                    request_id = self.stall_review()
                review_links.resume_stalled('%13', '%12', request_id, 'latest',
                                            last_reply=self.reply, reviewer_entry=self.reviewer)
                self.alert.reset_mock()
                if working:
                    self.observe(**{'%12': 'Working'})
                    self.send.assert_not_called()
                    self.assertTrue(self.links()[0]['awaiting'])
                self.reply.return_value = '  A newer reply.\nCheck this instead.  '
                with patch.object(review_links.secrets, 'token_hex', return_value='b2c3d4e5'), \
                        patch('review_links.sys.stderr', new_callable=io.StringIO):
                    self.observe(**{'%12': 'Idle'})
                self.send.assert_not_called()
                link, = self.links()
                self.assertFalse(link['awaiting'])
                self.assertEqual(link['stalled'], 'b2c3d4e5')
                self.assertNotIn('send_reply', link)
                self.alert.assert_called_once_with('Review stalled',
                    '“Fix the bug”: Tether could not find the reviewer reply. '
                    'Ask the reviewer again, or send its latest reply. '
                    'Latest reply: “A newer reply. Check this instead.”', '%13',
                    review={'worker': '%13', 'reviewer': '%12', 'id': 'b2c3d4e5'})
                before = self.file.read_bytes()
                for action in ('resend', 'latest'):
                    with self.assertRaisesRegex(ValueError, '^This review is no longer stalled\\.$'):
                        review_links.resume_stalled('%13', '%12', request_id, action,
                                                    last_reply=self.reply, reviewer_entry=self.reviewer)
                    self.assertEqual(self.file.read_bytes(), before)
                self.observe()
                self.observe()
                self.assert_stall_notice('b2c3d4e5', resent=True)
                updated = review_links.resume_stalled('%13', '%12', 'b2c3d4e5', 'latest',
                                                      last_reply=self.reply, reviewer_entry=self.reviewer)
                self.assertTrue(updated['awaiting'])

    def test_resume_stalled_latest_forwards_approval_or_feedback_with_existing_round_rules(self):
        cases = [('APPROVED fine', 1, False), ('Fix the regression.', 1, False),
                 ('APPROVED at limit', review_links.MAX_ROUNDS, False),
                 ('Still needs fixes.', review_links.MAX_ROUNDS, True)]
        for reply, rounds, pauses in cases:
            with self.subTest(reply=reply):
                self.add()
                self.reply.return_value = reply
                request_id = self.stall_review()
                link, = self.links()
                link.update(rounds=rounds, empty_rounds=1)
                self.file.write_text(json.dumps([link]))
                updated = review_links.resume_stalled('%13', '%12', request_id, 'latest',
                                                      last_reply=self.reply, reviewer_entry=self.reviewer)
                self.assertEqual(updated, next(row for row in self.rows() if row.get('reviewer') == '%12'))
                self.assertNotIn('stalled', updated)
                self.assertNotIn('stalled_reply', updated)
                self.assertNotIn('request_id', updated)
                self.assertTrue(updated['awaiting'])
                self.assertEqual(updated['send_reply'], link['stalled_reply'])
                self.assertTrue(updated['reviewer_seen_working'])
                self.assertEqual(updated['idle_ticks'], 0)
                self.send.assert_not_called()
                self.reply.return_value = reply
                self.review_reply.reset_mock()
                self.observe(**{'%12': 'Input needed'})
                self.send.assert_not_called()
                self.observe(**{'%12': 'Idle'})
                self.review_reply.assert_not_called()
                self.reply.assert_any_call(self.reviewer)
                self.assertFalse(self.links()[0]['awaiting'])
                self.assertNotIn('send_reply', self.links()[0])
                if pauses:
                    self.send.assert_not_called()
                    self.assertTrue(self.links()[0]['paused'])
                    self.assertEqual(self.links()[0]['rounds'], rounds)
                else:
                    self.send.assert_called_once()
                    self.assertEqual(self.send.call_args.args[0], self.worker)
                    self.assertIn(reply, self.send.call_args.args[1])
                    if reply.startswith('APPROVED'):
                        self.assertIn('Approved by the reviewer tab', self.send.call_args.args[1])
                        self.assertNotIn('rounds', self.links()[0])
                        self.assertNotIn('empty_rounds', self.links()[0])
                    else:
                        self.assertIn('Feedback from the reviewer tab', self.send.call_args.args[1])
                        self.assertEqual(self.links()[0]['rounds'], rounds + 1)
                        self.assertEqual(self.links()[0]['empty_rounds'], 1)

    def test_resume_stalled_latest_refuses_changed_reply_without_changing_store(self):
        request_id = self.stall_review()
        before = self.file.read_bytes()
        for reply in ('A newer reply.', ' I fixed it. ', ''):
            with self.subTest(reply=reply):
                self.reply.return_value = reply
                with self.assertRaisesRegex(ValueError, '^The reviewer replied again\\. Open the tab\\.$'):
                    review_links.resume_stalled('%13', '%12', request_id, 'latest',
                                                last_reply=self.reply, reviewer_entry=self.reviewer)
                self.assertEqual(self.file.read_bytes(), before)
                self.send.assert_not_called()

    def test_resume_stalled_rejects_stale_identity_without_changing_store(self):
        request_id = self.stall_review()
        before = self.file.read_bytes()
        for worker, reviewer, identifier in [('%13', '%12', '00000000'),
                                             ('%14', '%12', request_id),
                                             ('%13', '%14', request_id)]:
            with self.subTest(worker=worker, reviewer=reviewer, identifier=identifier):
                with self.assertRaisesRegex(ValueError, '^This review is no longer stalled\\.$'):
                    review_links.resume_stalled(worker, reviewer, identifier, 'resend')
                self.assertEqual(self.file.read_bytes(), before)
        self.add()
        before = self.file.read_bytes()
        with self.assertRaisesRegex(ValueError, '^This review is no longer stalled\\.$'):
            review_links.resume_stalled('%13', '%12', request_id, 'resend')
        self.assertEqual(self.file.read_bytes(), before)

    def test_resume_stalled_rejects_bad_arguments_without_changing_store(self):
        request_id = self.stall_review()
        before = self.file.read_bytes()
        for key, values in [('worker', [None, '', '13', '%13;pwd', '%13\n', 13, [], {}]),
                            ('reviewer', [None, '', '12', '%12;pwd', '%12\n', 12, [], {}]),
                            ('request_id', [None, '', 'A1B2C3D4', 'a1b2c3d', 'a1b2c3d45',
                                            'a1b2c3d4\n', 'zzzzzzzz', 12345678, [], {}]),
                            ('action', [None, '', 'stop', 'RESEND', [], {}])]:
            for value in values:
                with self.subTest(key=key, value=value):
                    arguments = dict(worker='%13', reviewer='%12', request_id=request_id, action='resend')
                    arguments[key] = value
                    with self.assertRaises(ValueError) as error:
                        review_links.resume_stalled(**arguments)
                    if key == 'action':
                        self.assertEqual(str(error.exception), 'Choose resend or latest.')
                    self.assertEqual(self.file.read_bytes(), before)

    def stalled_request(self, payload, *, headers=None, denied=False):
        handler = object.__new__(server.Handler)
        handler.path = '/mobile/api/review-stalled'
        handler.command = 'POST'
        encoded = json.dumps(payload).encode()
        handler.rfile = io.BytesIO(encoded)
        handler.headers = {'Host': 'phone.test', 'Origin': 'http://phone.test', 'X-Codex-Mobile': '1',
                           'Content-Length': str(len(encoded)), **(headers or {})}
        handler.headers = {key: value for key, value in handler.headers.items() if value is not None}
        handler.deny = Mock(return_value=denied)
        handler.respond = Mock()
        handler.do_POST()
        return handler.respond

    def test_review_stalled_endpoint_queues_actions_without_tmux_writes(self):
        self.assertIn('/mobile/api/review-stalled', server.TMUX_WRITES)
        for action in ('resend', 'latest'):
            with self.subTest(action=action):
                self.add()
                request_id = self.stall_review()
                with patch.object(server, 'choose') as choose, \
                        patch.object(server, 'review_send') as send, \
                        patch.object(server.subprocess, 'run') as run, \
                        patch.object(server, 'sessions', return_value=[self.worker, self.reviewer]), \
                        patch.object(server, 'last_reply', self.reply):
                    response = self.stalled_request(
                        {'worker': '%13', 'reviewer': '%12', 'id': request_id, 'action': action})
                response.assert_called_once_with(200, {'ok': True})
                choose.assert_not_called()
                send.assert_not_called()
                run.assert_not_called()
                self.assertNotIn('stalled', self.links()[0])
                self.assertEqual(bool(self.links()[0]['awaiting']), action == 'latest')
                self.assertEqual(self.links()[0].get('resend_from'), request_id if action == 'resend' else None)
                self.send.assert_not_called()

    def test_review_stalled_endpoint_refuses_changed_reply_without_changing_store(self):
        request_id = self.stall_review()
        before = self.file.read_bytes()
        with patch.object(server, 'sessions', return_value=[self.worker, self.reviewer]), \
                patch.object(server, 'last_reply', return_value='A newer reply.') as reply:
            response = self.stalled_request(
                {'worker': '%13', 'reviewer': '%12', 'id': request_id, 'action': 'latest'})
        response.assert_called_once_with(400, {'error': 'The reviewer replied again. Open the tab.'})
        reply.assert_called_once_with(self.reviewer)
        self.assertEqual(self.file.read_bytes(), before)
        self.send.assert_not_called()

    def test_review_stalled_endpoint_preserves_auth_origin_and_header_guards(self):
        request_id = self.stall_review()
        payload = {'worker': '%13', 'reviewer': '%12', 'id': request_id, 'action': 'resend'}
        before = self.file.read_bytes()
        for headers in ({'Origin': 'https://evil.test'}, {'Origin': ''}, {'X-Codex-Mobile': None}):
            with self.subTest(headers=headers):
                self.stalled_request(payload, headers=headers).assert_called_once_with(
                    403, {'error': 'Reload the page and try again.'})
                self.assertEqual(self.file.read_bytes(), before)
        self.stalled_request(payload, denied=True).assert_not_called()
        self.assertEqual(self.file.read_bytes(), before)

    def test_review_stalled_endpoint_returns_specific_errors_without_changing_store(self):
        request_id = self.stall_review()
        payload = {'worker': '%13', 'reviewer': '%12', 'id': request_id, 'action': 'resend'}
        before = self.file.read_bytes()
        for changes, error in [({'id': '00000000'}, 'This review is no longer stalled.'),
                               ({'worker': '%14'}, 'This review is no longer stalled.'),
                               ({'worker': '%13;pwd'}, 'This review is no longer stalled.'),
                               ({'id': None}, 'This review is no longer stalled.'),
                               ({'action': 'stop'}, 'Choose resend or latest.'),
                               ({'worker': ['%13']}, 'This review is no longer stalled.'),
                               ({'reviewer': {'id': '%12'}}, 'This review is no longer stalled.'),
                               ({'worker': None}, 'This review is no longer stalled.')]:
            with self.subTest(changes=changes), \
                    patch.object(server, 'sessions', return_value=[self.worker, self.reviewer]):
                self.stalled_request({**payload, **changes}).assert_called_once_with(400, {'error': error})
                self.assertEqual(self.file.read_bytes(), before)
        # B1051: a tab that now shows another conversation cannot answer the old stall, by card or by push.
        for switched in (dict(self.worker, thread='another-thread'), dict(self.reviewer, thread='another-thread')):
            panes = [switched if pane['id'] == switched['id'] else pane for pane in (self.worker, self.reviewer)]
            for action in ('resend', 'latest'):
                with self.subTest(switched=switched['id'], action=action), \
                        patch.object(server, 'sessions', return_value=panes), patch.object(server, 'last_reply', self.reply):
                    self.stalled_request({**payload, 'action': action}).assert_called_once_with(
                        400, {'error': 'This review is no longer stalled.'})
                    self.assertEqual(self.file.read_bytes(), before)

    def test_review_stalled_endpoint_reads_fresh_conversations_not_the_cache(self):
        request_id = self.stall_review()
        payload = {'worker': '%13', 'reviewer': '%12', 'id': request_id, 'action': 'resend'}
        before = self.file.read_bytes()
        for switched in (dict(self.worker, thread='another-thread'), dict(self.reviewer, thread='another-thread')):
            fresh = [switched if pane['id'] == switched['id'] else pane for pane in (self.worker, self.reviewer)]
            with self.subTest(switched=switched['id']), \
                    patch.object(server, 'SESSIONS_CACHE', [time.monotonic(), [self.worker, self.reviewer]]), \
                    patch.object(server, 'fresh_sessions', return_value=fresh), \
                    patch.object(server.window_size, 'apply'):
                self.stalled_request(payload).assert_called_once_with(400, {'error': 'This review is no longer stalled.'})
                self.assertEqual(self.file.read_bytes(), before)

    def test_old_link_without_request_id_uses_last_reply(self):
        self.request_review()
        link, = self.links()
        link.pop('request_id')
        self.file.write_text(json.dumps([link]))
        self.review_reply = Mock(return_value='APPROVED anchored')
        self.reply.return_value = 'APPROVED legacy'
        self.send.reset_mock()
        self.observe()
        self.review_reply.assert_not_called()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.worker)
        self.assertIn('APPROVED legacy', self.send.call_args.args[1])
        self.assertFalse(self.links()[0]['awaiting'])

    def test_review_reply_length_keeps_12000_characters_and_reports_cuts(self):
        for approved in (False, True):
            for size in (3500, 12000, 15000):
                for transcript in ('/project/reviewer.jsonl', ''):
                    with self.subTest(approved=approved, size=size, transcript=transcript):
                        self.add()
                        self.reviewer.pop('transcript', None)
                        if transcript:
                            self.reviewer['transcript'] = transcript
                        self.review_reply = Mock(return_value=None)
                        self.request_review()
                        self.send.reset_mock()
                        prefix = 'APPROVED ' if approved else 'Fix '
                        self.review_reply.return_value = prefix + 'x' * (size - len(prefix))
                        self.observe()
                        self.send.assert_called_once()
                        self.assertEqual(self.send.call_args.args[0], self.worker)
                        if size == 15000:
                            body = prefix + 'x' * (12000 - len(prefix))
                            body += f'\n\n[Cut at 12000 characters. Full reply: {transcript}]'
                        else:
                            body = prefix + 'x' * (size - len(prefix))
                        if approved:
                            expected = ('[Tether review] Approved by the reviewer tab (%12):\n\n'
                                        + body + '\n\nThe review is complete. Do the next step your '
                                        'instructions give for an approved review, then stop.')
                        else:
                            expected = ('[Tether review] Feedback from the reviewer tab (%12):\n\n'
                                        + body + '\n\nFix what it raises, then stop and wait.')
                        self.assertEqual(self.send.call_args.args[1], expected)

    def test_feedback_waits_for_workers_review_reply_before_reaching_worker(self):
        for review_reply in ('APPROVED', 'Needs a worker test.'):
            with self.subTest(review_reply=review_reply):
                self.add()
                self.send.reset_mock()
                worker = dict(self.worker, id='%20')
                self.worker['writable'] = True
                entries = [self.worker, self.reviewer, worker]
                self.states.update({'%13': 'Idle', '%12': 'Idle', '%20': 'Idle'})
                replies = {'%13': 'Work done.', '%12': 'Old review.', '%20': 'Other work done.'}
                self.reply.side_effect = lambda entry: replies[entry['id']]
                self.request_review()
                review_links.add(worker='%20', reviewer='%13', reviewer_thread=WORKER_THREAD,
                                 name='Other task', agent='codex', seen_working=True)
                self.observe(entries=entries)
                self.assertEqual([call.args[0]['id'] for call in self.send.call_args_list], ['%12', '%13'])
                replies['%12'] = 'Fix the original task.'
                self.observe(entries=entries, **{'%13': 'Working'})
                self.assertEqual(self.send.call_count, 2)
                self.assertTrue(self.links()[0]['awaiting'])
                self.assertNotIn('wait_ticks', self.links()[0])

                replies['%13'] = review_reply
                self.observe(entries=entries, **{'%13': 'Idle'})
                self.assertTrue(self.links()[0]['awaiting'])
                self.assertFalse(self.links()[1]['awaiting'])
                self.assertEqual(self.send.call_count, 3)
                self.assertEqual(self.send.call_args.args[0], worker)
                self.assertIn(review_reply, self.send.call_args.args[1])

                def send(entry, text, state):
                    if entry['id'] == '%13':
                        replies['%13'] = 'READY'
                self.send.side_effect = send
                self.observe(entries=entries)
                self.assertEqual(self.send.call_args.args[0], self.worker)
                self.assertIn('Fix the original task.', self.send.call_args.args[1])
                self.assertFalse(self.links()[0]['awaiting'])
                self.assertFalse(self.links()[1]['awaiting'])
                self.send.side_effect = None
                review_links.remove('%20')

    def test_shared_reviewer_gets_one_request_until_first_reply_is_read(self):
        self.add(seen_working=True)
        worker = dict(self.worker, id='%20')
        self.states['%20'] = 'Idle'
        entries = [self.worker, self.reviewer, worker]
        self.add(worker='%20', seen_working=True)
        self.observe(entries=entries)
        self.send.assert_called_once()
        first, second = self.links()
        self.assertTrue(first['awaiting'])
        self.assertTrue(second['seen_working'])
        self.assertNotIn('wait_ticks', second)
        self.assertNotIn('retries', second)
        self.observe(entries=entries)
        self.assertEqual(self.send.call_count, 1)
        self.reply.return_value = 'APPROVED'
        self.observe(entries=entries)
        self.assertFalse(self.links()[0]['awaiting'])
        self.assertTrue(self.links()[1]['seen_working'])
        self.assertEqual(self.send.call_count, 2)
        self.observe(entries=entries, elapsed=0)
        self.assertEqual(self.send.call_count, 3)
        self.assertIn('(%20) finished a turn.', self.send.call_args.args[1])

    def test_review_turn_does_not_request_review_of_reviewers_work(self):
        link, = self.links()
        link.update(rounds=2, paused=True)
        self.file.write_text(json.dumps([link]))
        worker = dict(self.worker, id='%20')
        self.worker['writable'] = True
        self.states['%20'] = 'Idle'
        entries = [self.worker, self.reviewer, worker]
        review_links.add(worker='%20', reviewer='%13', reviewer_thread=WORKER_THREAD,
                         name='Other task', agent='codex', seen_working=True)
        self.observe(entries=entries)
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.worker)
        self.observe(entries=entries, **{'%13': 'Working'})
        self.assertFalse(self.links()[0]['seen_working'])
        self.assertEqual(self.links()[0]['rounds'], 2)
        self.assertTrue(self.links()[0]['paused'])
        self.assertTrue(self.links()[1]['reviewer_seen_working'])
        self.reply.return_value = 'APPROVED'
        self.observe(entries=entries, **{'%13': 'Idle'})
        self.observe(entries=entries)
        self.assertEqual(self.send.call_count, 2)
        self.assertFalse(self.links()[0]['seen_working'])

    def test_send_gap_blocks_request_and_feedback_until_six_seconds(self):
        self.assertEqual(review_links.SEND_GAP, 6)
        for feedback in (False, True):
            with self.subTest(feedback=feedback):
                self.add(seen_working=True)
                self.send.reset_mock()
                link, = self.links()
                if feedback:
                    link.update(awaiting=True, reviewer_seen_working=True)
                    self.file.write_text(json.dumps([link]))
                pane = '%13' if feedback else '%12'
                review_links._last_sent[pane] = self.clock.return_value
                self.observe(elapsed=5)
                self.send.assert_not_called()
                self.assertNotIn('wait_ticks', self.links()[0])
                self.assertNotIn('retries', self.links()[0])
                self.observe(elapsed=1)
                self.send.assert_called_once()
                self.assertEqual(self.send.call_args.args[0]['id'], pane)
                self.assertEqual(review_links._last_sent[pane], self.clock.return_value)
                self.assertNotIn('wait_ticks', self.links()[0])

    def test_guard_wait_holds_for_1000_ticks_then_delivers(self):
        for feedback in (False, True):
            with self.subTest(feedback=feedback):
                self.add(seen_working=True)
                self.send.reset_mock()
                link, = self.links()
                if feedback:
                    link.update(awaiting=True, reviewer_seen_working=True)
                    self.file.write_text(json.dumps([link]))
                pane = '%13' if feedback else '%12'
                review_links._last_sent[pane] = self.clock.return_value
                for _ in range(1000):
                    self.observe(elapsed=0)
                self.assertTrue(self.links()[0]['awaiting' if feedback else 'seen_working'])
                self.send.assert_not_called()
                self.observe()
                self.send.assert_called_once()
                self.assertEqual(self.send.call_args.args[0]['id'], pane)

    def test_reviewed_by_reads_once_under_lock_and_skips_malformed_rows(self):
        links = [*self.links(), {'worker': '%20', 'reviewer': '%21'}, None, [], {},
                 {'worker': [], 'reviewer': '%12'}, {'worker': '%30'},
                 {'worker': '%31', 'reviewer': 12}, {'worker': 'bad', 'reviewer': '%12'},
                 {'worker': '%32', 'reviewer': '%12\n'}]
        def read():
            self.assertTrue(review_links._lock.locked())
            return links
        with patch.object(review_links, '_read', side_effect=read) as read_store:
            self.assertEqual(review_links.reviewed_by(), {'%13': ['%12'], '%20': ['%21']})
        read_store.assert_called_once_with()

    def test_linked_worker_threads_reads_links_of_one_reviewer_conversation_under_lock(self):
        link, cap = self.rows()
        links = [dict(link, worker='%20', reviewer='%21', reviewer_thread=THREAD, worker_thread=WORKER_THREAD),
                 {'worker': '%20', 'reviewer': '%21'},  # not bound to a reviewer conversation yet: counts
                 {'worker': '%20', 'reviewer': '%21', 'reviewer_thread': PARENT_THREAD, 'worker_thread': 'z'},
                 {'worker': '%20', 'reviewer': '%22', 'worker_thread': 'x'},
                 dict(cap, worker='%20', worker_thread='y'), None, {'worker': '%20', 'reviewer': 21}]
        def read():
            self.assertTrue(review_links._lock.locked())
            return links
        with patch.object(review_links, '_read', side_effect=read) as reads:
            self.assertEqual(review_links.linked_worker_threads('%20', '%21', THREAD), {WORKER_THREAD, None})
            # A link of an earlier reviewer conversation in the same pane does not count.
            self.assertEqual(review_links.linked_worker_threads('%20', '%21', PARENT_THREAD), {'z', None})
            self.assertEqual(review_links.linked_worker_threads('%13', '%21', THREAD), set())
            self.assertEqual(reads.call_count, 3)
            self.assertEqual(review_links.linked_worker_threads('%20', '%21', None), set())  # unverified reviewer
            self.assertEqual(reads.call_count, 3)

    def test_paused_reads_once_under_lock_and_skips_unpaused_or_malformed_rows(self):
        link, cap = self.rows()
        links = [link, dict(link), dict(cap, paused=True), {'worker': '%20', 'reviewer': '%21'},
                 dict(cap, worker='%20', unreadable=True),
                 {'worker': '%20', 'worker_thread': WORKER_THREAD, 'reviewer': '%22'}, None, [], {},
                 {'worker': [], 'reviewer': '%12', 'unreadable': True},
                 {'worker': '%30', 'reviewer': '%12\n', 'unreadable': True}]
        def read():
            self.assertTrue(review_links._lock.locked())
            return links
        with patch.object(review_links, '_read', side_effect=read) as read_store:
            self.assertEqual(review_links.paused(), {'%13': ['%12'], '%20': ['%21']})
        read_store.assert_called_once_with()

    def test_remove_drops_every_matching_link_and_keeps_other_rows_under_lock(self):
        link, cap = self.rows()
        other = dict(link, worker='%20')
        other_cap = dict(cap, worker='%20')
        self.file.write_text(json.dumps([link, other, dict(link, reviewer='%21'), None, {}, cap, other_cap]))
        write_store = review_links._write

        def write(rows, **kwargs):
            self.assertTrue(review_links._lock.locked())
            write_store(rows, **kwargs)

        with patch.object(review_links, '_write', side_effect=write) as write_mock:
            self.assertTrue(review_links.remove('%13'))
        write_mock.assert_called_once_with([other, None, {}, cap, other_cap], adopt={('%13', None)})
        self.assertEqual(self.rows(), [other, None, {}, other_cap])

    def test_remove_missing_worker_returns_false_without_writing(self):
        with patch.object(review_links, '_write') as write:
            self.assertFalse(review_links.remove('%99'))
        write.assert_not_called()
        self.assertEqual(review_links.reviewed_by(), {'%13': ['%12']})

    def test_pairs_are_unique_and_reviewers_keep_store_order_without_duplicates(self):
        self.add(reviewer='%21')
        self.add(name='Replacement')
        self.assertEqual([(link['reviewer'], link['name']) for link in self.links()],
                         [('%21', 'Fix the bug'), ('%12', 'Replacement')])
        self.file.write_text(json.dumps(self.links() + self.links()))
        self.assertEqual(review_links.reviewed_by(), {'%13': ['%21', '%12']})
        self.assertTrue(review_links.remove('%13', '%21'))
        self.assertEqual(review_links.reviewed_by(), {'%13': ['%12']})
        self.assertFalse(review_links.remove('%13', '%21'))
        self.assertTrue(review_links.remove('%13'))
        self.assertEqual(self.links(), [])

    def test_unpinned_reviewer_waits_for_uuid_then_sends_to_busy_claude(self):
        self.add(reviewer_thread=None, seen_working=True)
        for thread in (None, 'pending-123-1', 'pending-123-2', 'not-a-uuid', THREAD.upper()):
            self.reviewer['thread'] = thread
            self.observe()
            self.assertIsNone(self.links()[0]['reviewer_thread'])
            self.send.assert_not_called()
        self.reviewer['thread'] = THREAD
        self.observe(**{'%12': 'Working'})
        self.assertEqual(self.links()[0]['reviewer_thread'], THREAD)
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[2], 'Working')
        self.observe(**{'%12': 'Idle'})
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.observe()
        self.assertEqual(self.send.call_count, 1)

    def test_unpinned_reviewer_expires_only_after_start_wait(self):
        self.assertEqual(review_links.START_WAIT, 300)
        with own_time(review_links, time=Mock(return_value=1000)):
            self.add(reviewer_thread=None, seen_working=True)
        self.reviewer['thread'] = 'pending-1-1'
        for now in (1031, 1299, 1300):
            with own_time(review_links, time=Mock(return_value=now)):
                self.observe()
            self.assertEqual(len(self.links()), 1)
        with own_time(review_links, time=Mock(return_value=1301)):
            self.observe()
        self.assertEqual(self.links(), [])
        self.send.assert_not_called()

    def test_several_reviewers_receive_each_workers_turn(self):
        self.add(reviewer='%21')
        reviewer = dict(self.reviewer, id='%21')
        self.states['%21'] = 'Idle'
        for state in ('Working', 'Idle'):
            self.states['%13'] = state
            review_links.observe([self.worker, self.reviewer, reviewer], self.status, self.send, self.reply,
                                 turn_reply=self.turn_reply)
        self.assertEqual([call.args[0]['id'] for call in self.send.call_args_list], ['%12', '%21'])

    def test_store_fields_atomic_replace_and_bound(self):
        link, cap = self.rows()
        self.assertEqual(set(link), {'worker', 'reviewer', 'reviewer_thread', 'name', 'agent',
                                     'created', 'seen_working', 'turn_at', 'worker_thread'})
        self.assertIn('cap_reset', cap)
        self.assertFalse(link['seen_working'])
        self.assertIsNone(link['worker_thread'])
        self.assertIsInstance(link['created'], float)
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        with patch.object(review_links.os, 'replace', wraps=review_links.os.replace) as replace:
            for index in range(51):
                review_links.add(worker=f'%{index + 20}', reviewer='%12', reviewer_thread=THREAD, name='task', agent='claude')
        self.assertEqual(replace.call_count, 51)
        self.assertEqual(len(self.links()), 50)
        self.assertEqual(self.links()[0]['worker'], '%21')
        self.assertEqual(list(self.file.parent.iterdir()), [self.file])

    def test_three_finished_workers_share_one_reviewer_without_losing_delayed_feedback(self):
        workers = [self.worker, dict(self.worker, id='%20'), dict(self.worker, id='%21')]
        entries = [*workers, self.reviewer]
        for worker in workers[1:]:
            self.add(worker=worker['id'])
        replies = {worker['id']: f"Work from {worker['id']}" for worker in workers}
        replies['%12'] = 'Previous reviewer reply.'
        self.reply.side_effect = lambda entry: replies[entry['id']]
        requests, feedback = [], {}
        outstanding = None

        def send(entry, text, state):
            nonlocal outstanding
            if entry['id'] == '%12':
                self.assertIsNone(outstanding, 'A second review request opened before the first finished.')
                matches = [worker['id'] for worker in workers if f"({worker['id']}) finished" in text]
                self.assertEqual(len(matches), 1)
                outstanding = matches[0]
                requests.append(outstanding)
            else:
                self.assertEqual(entry['id'], outstanding)
                self.assertIn(f'Feedback only for {outstanding}.', text)
                for worker in workers:
                    if worker['id'] != outstanding:
                        self.assertNotIn(f"Feedback only for {worker['id']}.", text)
                self.assertNotIn(outstanding, feedback)
                feedback[outstanding] = text
                outstanding = None

        self.send.side_effect = send

        def tick(**states):
            self.observe(entries=entries, **states)
            self.assertLessEqual(sum(bool(link.get('awaiting')) for link in self.links()), 1)

        # Unavailable, not Approval: a dialog in the reviewer sends each worker a notice (B1214).
        tick(**{worker['id']: 'Working' for worker in workers}, **{'%12': 'Unavailable'})
        tick(**{worker['id']: 'Idle' for worker in workers})
        # All three requests survive more than the former fifteen-minute limit.
        for _ in range(160):
            tick()
        self.send.assert_not_called()
        self.assertTrue(all(link['seen_working'] for link in self.links()))
        tick(**{'%12': 'Idle'})
        for worker in workers:
            pane = worker['id']
            self.assertEqual(outstanding, pane)
            tick(**{'%12': 'Working', pane: 'Approval'})
            replies['%12'] = f'Feedback only for {pane}.'
            tick(**{'%12': 'Idle'})
            # Feedback also survives more than fifteen minutes while its worker is blocked.
            for _ in range(160):
                tick()
            self.assertEqual(outstanding, pane)
            self.assertNotIn(pane, feedback)
            tick(**{pane: 'Idle'})
            self.assertIn(pane, feedback)
            tick()
        self.assertEqual(requests, [worker['id'] for worker in workers])
        self.assertEqual(set(feedback), {worker['id'] for worker in workers})
        self.assertIsNone(outstanding)
        self.assertEqual(self.send.call_count, 6)

    def test_working_to_idle_sends_once_per_turn_with_exact_text(self):
        self.observe(**{'%13': 'Working'})
        self.send.assert_not_called()
        self.assertTrue(self.links()[0]['seen_working'])
        self.assertNotIn('request_id', self.links()[0])
        self.assertEqual(self.links()[0]['worker_thread'], WORKER_THREAD)
        self.observe(**{'%13': 'Idle'})
        request_id = self.links()[0].get('request_id')
        self.assertRegex(request_id or '', r'^[0-9a-f]{8}$')
        self.send.assert_called_once_with(self.reviewer,
            '[Tether review] The Codex tab “Fix the bug” (%13) finished a turn. '
            'Review its work: check the changes and the claims, then list what is wrong or missing. '
            'Start your reply with APPROVED if nothing is. Tether sends your reply to that tab. '
            f'Review id: {request_id}. {DEFERRED_RULE}'
            f'Its last reply:\n\nI fixed it.\n\nTranscript: {self.worker["transcript"]}', 'Idle')
        pattern = (r'^\[Tether review\] The (\S+) tab “([^”]*)” \((%\d+)\) finished a turn\.'
                   r'[\s\S]*?Its last reply:\s*([\s\S]*?)\s*Transcript: (\S*)'
                   r'( This is the last round: your reply stays here\.)?\s*$')
        match = re.match(pattern, self.send.call_args.args[1])
        self.assertIsNotNone(match)
        self.assertEqual(match.groups()[:5],
                         ('Codex', 'Fix the bug', '%13', 'I fixed it.', self.worker['transcript']))
        self.assertFalse(self.links()[0]['seen_working'])
        self.assertTrue(self.links()[0]['awaiting'])
        self.assertFalse(self.links()[0]['reviewer_seen_working'])
        self.observe()
        self.observe()
        self.assertEqual(self.send.call_count, 1)
        self.observe(**{'%13': 'Working'})
        self.observe(**{'%13': 'Idle'})
        self.assertEqual(self.send.call_count, 1)  # no new request while awaiting
        self.reply.return_value = 'APPROVED'
        self.observe(**{'%12': 'Working'})
        self.observe(**{'%12': 'Idle'})
        self.assertNotIn('request_id', self.links()[0])
        self.observe(**{'%13': 'Working'})
        self.observe(**{'%13': 'Idle'})
        self.assertEqual(self.send.call_count, 2)

    def test_claude_review_requests_use_structured_terminal_errors(self):
        cases = (
            ('session limit', {'isApiErrorMessage': True, 'error': 'rate_limit'},
             "You've hit your session limit · resets 12:50pm", False),
            ('login expired', {'isApiErrorMessage': True, 'error': 'authentication_failed'},
             'Login expired · Please run /login', False),
            ('server error', {'isApiErrorMessage': True, 'error': 'server_error'}, 'API Error', True),
            ('normal reply', {}, 'I fixed it.', True),
            ('limit in prose', {}, 'The test prints "usage limit reached".', True),
            ('no API error flag', {'error': 'rate_limit'}, 'I fixed it.', True),
            ('unreadable transcript', None, 'I fixed it.', True),
            ('malformed transcript', {'isApiErrorMessage': True, 'error': 'rate_limit'},
             "You've hit your weekly limit", True),
        )
        self.worker['agent'] = 'claude'
        for index, (case, fields, reply, sent) in enumerate(cases):
            with self.subTest(case=case):
                transcript = self.file.parent / f'claude-{index}.jsonl'
                self.worker['transcript'] = str(transcript)
                if fields is not None:
                    record = {'type': 'assistant', 'message': {'role': 'assistant',
                              'content': [{'type': 'text', 'text': reply}]}, **fields}
                    transcript.write_text(json.dumps(record) + '\n'
                                          + ('{\n' if case == 'malformed transcript' else '{"type":"system"}\n'))
                self.reply.return_value = reply
                self.add(agent='claude')
                self.send.reset_mock()
                self.observe(**{'%13': 'Working'})
                self.assertTrue(self.links()[0]['seen_working'])
                self.observe(**{'%13': 'Idle'})
                self.assertFalse(self.links()[0]['seen_working'])
                self.assertEqual(self.send.call_count, int(sent))
                if sent:
                    self.assertIn('finished a turn.', self.send.call_args.args[1])

    def test_claude_next_turn_is_reviewed_after_usage_limit(self):
        self.add(agent='claude')
        transcript = self.file.parent / 'claude.jsonl'
        self.worker.update(agent='claude', transcript=str(transcript))
        transcript.write_text('{"type":"assistant","isApiErrorMessage":true,"error":"rate_limit"}\n')
        self.observe(**{'%13': 'Working'})
        self.observe(**{'%13': 'Idle'})
        self.observe()
        self.send.assert_not_called()
        self.assertFalse(self.links()[0]['seen_working'])

        self.observe(**{'%13': 'Working'})
        with transcript.open('a') as stream:
            stream.write('{"type":"user","message":{"role":"user","content":"continue"}}\n'
                         '{"type":"assistant","message":{"role":"assistant","content":"I fixed it."}}\n')
        self.observe(**{'%13': 'Idle'})
        self.send.assert_called_once()
        self.assertIn('finished a turn.', self.send.call_args.args[1])

    def test_claude_limit_detection_uses_only_current_turn_in_bounded_tail(self):
        transcript = self.file.parent / 'claude.jsonl'
        worker = dict(self.worker, agent='claude', transcript=str(transcript))
        transcript.write_bytes(b'x' * review_links.TRANSCRIPT_TAIL_BYTES + b'\n'
                               b'{"type":"assistant","isApiErrorMessage":true,"error":"rate_limit"}\n'
                               b'{"type":"assistant","isSidechain":true}\n')
        self.assertTrue(review_links._turn_ended_on_limit(worker))
        with transcript.open('a') as stream:
            stream.write('{"type":"user","message":{"role":"user","content":"continue"}}\n')
        self.assertFalse(review_links._turn_ended_on_limit(worker))

    def test_idle_to_idle_does_not_send_or_rewrite(self):
        self.observe()  # record the first worker thread
        with patch.object(review_links, '_write') as write:
            self.observe()
            self.observe()
        write.assert_not_called()
        self.send.assert_not_called()

    def test_worker_approval_and_input_do_not_finish_turn(self):
        self.observe(**{'%13': 'Working'})
        for state in ('Approval', 'Input needed', 'Unavailable'):
            self.observe(**{'%13': state})
            self.send.assert_not_called()
            self.assertTrue(self.links()[0]['seen_working'])
        self.observe(**{'%13': 'Idle'})
        self.send.assert_called_once()

    def test_reviewer_approval_input_unavailable_or_unwritable_retries(self):
        self.observe(**{'%13': 'Working'})
        for state in ('Approval', 'Input needed', 'Unavailable'):
            self.observe(**{'%13': 'Idle', '%12': state})
            # B1214: a dialog in the reviewer gets one worker notice; the request itself waits.
            for call in self.send.call_args_list:
                self.assertEqual(call.args[0], self.worker)
                self.assertIn('did not reach reviewer tab %12: it waits on a dialog', call.args[1])
            self.assertLessEqual(self.send.call_count, 1)
            self.assertTrue(self.links()[0]['seen_working'])
        self.send.reset_mock()
        self.reviewer['writable'] = False
        self.observe(**{'%12': 'Idle'})
        self.send.assert_not_called()
        self.reviewer['writable'] = True
        self.observe()
        self.send.assert_called_once()

    def test_working_codex_reviewer_waits_until_idle(self):
        self.reviewer['agent'] = 'codex'
        self.observe(**{'%13': 'Working'})
        self.observe(**{'%13': 'Idle', '%12': 'Working'})
        self.send.assert_not_called()
        self.assertTrue(self.links()[0]['seen_working'])
        self.observe(**{'%12': 'Idle'})
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[2], 'Idle')

    def test_request_waits_1000_ticks_for_approval_and_uses_current_reply(self):
        self.observe(**{'%13': 'Working', '%12': 'Approval'})
        for _ in range(1000):
            self.observe(**{'%13': 'Idle'})
        self.assertTrue(self.links()[0]['seen_working'])
        # B1214: the worker hears once that the reviewer waits on a dialog; 1000 ticks send no second notice.
        self.send.assert_called_once_with(self.worker, ANY, 'Idle')
        self.assertEqual(review_links._relay_source(self.send.call_args.args[1]), review_links.UNDELIVERED_SOURCE)
        self.assertIn('did not reach reviewer tab %12: it waits on a dialog', self.send.call_args.args[1])
        self.assertTrue(self.links()[0]['reviewer_dialog_sent'])
        self.send.reset_mock()
        self.reply.return_value = 'Latest worker reply.'
        self.observe(**{'%12': 'Idle'})
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertIn('Latest worker reply.', self.send.call_args.args[1])
        self.assertNotIn('reviewer_dialog', self.links()[0])
        self.assertNotIn('reviewer_dialog_sent', self.links()[0])

    def test_reviewer_dialog_notice_turn_keeps_the_request_for_the_idle_reviewer(self):
        # B1214: the Codex rate-limit nudge left reviewers on "Input needed" and the link waited in silence.
        self.observe(**{'%13': 'Working', '%12': 'Input needed'})
        self.observe(**{'%13': 'Idle'})
        self.send.assert_not_called()  # The first blocked tick stores the dialog; the next one sends.
        self.observe()
        self.send.assert_called_once_with(self.worker, ANY, 'Idle')
        notice = self.send.call_args.args[1]
        self.send.reset_mock()
        # The worker answers the notice in its own turn. That turn is not new work and the request still waits.
        self.turn_source = Mock(return_value=(review_links.UNDELIVERED_SOURCE, None, None))
        self.observe(**{'%13': 'Working'})
        self.observe(**{'%13': 'Idle'})
        self.observe()
        self.send.assert_not_called()
        self.assertTrue(self.links()[0]['seen_working'])
        self.reply.return_value = 'Work before the notice.'
        self.observe(**{'%12': 'Idle'})
        self.send.assert_called_once_with(self.reviewer, ANY, 'Idle')
        self.assertNotIn(notice, self.send.call_args.args[1])
        # A dialog while the reviewer holds this request is part of that review: no notice.
        self.send.reset_mock()
        for _ in range(3):
            self.observe(**{'%12': 'Input needed'})
        self.send.assert_not_called()
        self.assertNotIn('reviewer_dialog', self.links()[0])

    def test_request_that_keeps_failing_tells_the_worker_once_after_a_minute(self):
        # B1688: an unsent request in an Antigravity reviewer's box blocked every retry for 70 minutes, and no tab heard it.
        def send(entry, text, state):
            if entry is self.reviewer and self.blocked:
                raise DraftError('There is an unsent draft in the agent input.')

        def sent_to(entry):
            return [call.args[1] for call in self.send.call_args_list if call.args[0] is entry]

        self.blocked = True
        self.send.side_effect = send
        with own_time(review_links, time=Mock(return_value=1000)) as now:
            self.request_review()
            now.return_value = 1059
            self.observe()
            self.assertEqual(sent_to(self.worker), [])
            now.return_value = 1060
            self.observe()
            notice, = sent_to(self.worker)
            self.assertIn('did not reach reviewer tab %12: each try failed for a minute', notice)
            self.assertEqual(review_links._relay_source(notice), review_links.UNDELIVERED_SOURCE)
            # The worker answers the notice in its own turn. That turn is not new work and the request still waits.
            self.turn_source = Mock(return_value=(review_links.UNDELIVERED_SOURCE, None, None))
            self.observe(**{'%13': 'Working'})
            self.observe(**{'%13': 'Idle'})
            now.return_value = 2000
            self.observe()
            self.assertEqual(len(sent_to(self.worker)), 1)
            self.assertTrue(self.links()[0]['seen_working'])
            self.blocked = False
            self.send.reset_mock()
            self.observe()
        self.assertEqual(len(sent_to(self.reviewer)), 1)
        link = self.links()[0]
        self.assertTrue(link['awaiting'])
        for field in review_links.BLOCKED_FIELDS:
            self.assertNotIn(field, link)

    def test_a_reviewer_that_moves_on_starts_a_new_minute(self):
        self.send.side_effect = DraftError('There is an unsent draft in the agent input.')
        self.reviewer['agent'] = 'antigravity'
        self.request_review()
        self.assertIn('reviewer_blocked', self.links()[0])
        self.observe(**{'%12': 'Unavailable'})
        self.assertIn('reviewer_blocked', self.links()[0])
        self.observe(**{'%12': 'Working'})
        self.assertNotIn('reviewer_blocked', self.links()[0])

    def test_draft_and_runtime_errors_retry_and_success_resets_retries(self):
        self.observe(**{'%13': 'Working'})
        self.send.side_effect = [DraftError('draft'), RuntimeError('unavailable'), None]
        for count in (1, 2):
            self.observe(**{'%13': 'Idle'})
            self.assertTrue(self.links()[0]['seen_working'])
            self.assertNotIn('retries', self.links()[0])
            self.assertNotIn('%12', review_links._last_sent)
        self.observe()
        self.assertEqual(review_links._last_sent['%12'], self.clock.return_value)
        self.assertFalse(self.links()[0]['seen_working'])
        self.assertNotIn('retries', self.links()[0])
        self.observe()
        self.assertEqual(self.send.call_count, 3)

    def test_request_retries_1000_failures_then_delivers(self):
        for failure in (DraftError('draft'), RuntimeError('unavailable'), 'unwritable'):
            with self.subTest(failure=failure):
                self.add(seen_working=True)
                self.send.reset_mock(side_effect=True)
                self.reviewer['writable'] = failure != 'unwritable'
                self.send.side_effect = None if failure == 'unwritable' else failure
                for _ in range(1000):
                    self.observe()
                self.assertTrue(self.links()[0]['seen_working'])
                self.assertEqual(self.send.call_count, 0 if failure == 'unwritable' else 1000)
                self.send.side_effect = None
                self.reviewer['writable'] = True
                self.reply.return_value = 'Newest worker reply.'
                self.observe()
                self.assertTrue(self.links()[0]['awaiting'])
                self.assertIn('Newest worker reply.', self.send.call_args.args[1])

    def test_live_link_from_before_the_saved_cap_finishes_its_review_after_an_upgrade(self):
        # The store shape of a link that was awaiting a review when the backend restarted with the saved cap.
        for counts, reply, rounds in (({}, 'APPROVED', None), ({}, FINDINGS, 1),
                                      ({'rounds': 4, 'limit': 5, 'grant_rounds': 3}, FINDINGS, 5)):
            with self.subTest(counts=counts, reply=reply):
                self.add_parent()
                self.add()
                self.send.reset_mock()
                self.alert.reset_mock()
                self.request_review()
                link = self.links()[0]
                self.assertTrue(link['awaiting'])
                link.update(counts)
                self.file.write_text(json.dumps([link]))
                self.finish_review(reply)
                link = self.links()[0]
                self.assertEqual(len(self.links()), 1)
                self.assertFalse(link['awaiting'])
                self.assertEqual(link.get('rounds'), rounds)
                self.assertEqual(self.send.call_args.args[0], self.worker)
                if rounds == 5:  # the granted rounds are spent: Mak decides, not the parent
                    self.assertTrue(link['paused'])
                    self.assertNotIn('parent_stage', link)
                    self.assert_mak_alert(rounds=5)
                else:
                    self.assertNotIn('paused', link)
                    self.alert.assert_not_called()

    def request_review(self):
        self.observe(**{'%13': 'Working'})
        self.observe(**{'%13': 'Idle'})

    def request_through_resume(self):
        """B1267: a done turn asks only for a new clean commit. Resume still asks for the work since the hold, so it is
        the way to a request for unchanged or uncommitted work."""
        self.observe(**{'%13': 'Working'})
        self.assertTrue(review_links.hold('%13'))
        self.observe(**{'%13': 'Idle'})
        self.assertTrue(review_links.resume('%13'))
        self.observe()

    def test_hold_latches_two_turns_and_resumes_with_one_request(self):
        self.bind(self.NEXT)
        self.turn_source = Mock(return_value='background')
        rows = self.rows()
        rows[0]['approved_commit'] = self.HASH
        self.set_counts(rows[1], '%12', rounds=1, empty_rounds=1, stale_rounds=1)
        self.file.write_text(json.dumps(rows))
        self.observe(**{'%13': 'Working'})
        self.assertTrue(review_links.hold('%13', '%12'))

        self.observe(**{'%13': 'Idle'})
        self.reply.return_value = 'The second fix is ready.'
        self.request_review()
        self.send.assert_not_called()
        self.assertTrue(self.links()[0]['seen_working'])
        self.assertEqual(review_links.paused(), {})
        cap = self.links()[0]
        for field in review_links.COUNTS:
            self.assertEqual(cap[field], 1)
        self.assertTrue(review_links.resume('%13', '%12'))
        self.observe()
        self.observe()
        self.send.assert_called_once()
        recipient, message, _ = self.send.call_args.args
        self.assertEqual(recipient, self.reviewer)
        self.assertIn(f'Commit under review: {self.NEXT}', message)
        self.assertIn('The second fix is ready.', message)
        for field in (*review_links.COUNTS, 'approved_commit'):
            self.assertEqual(self.links()[0][field], cap[field])

    def test_resume_without_work_waits_for_the_next_turn(self):
        self.assertTrue(review_links.hold('%13'))
        self.observe()
        self.assertTrue(review_links.resume('%13'))
        self.observe()
        self.send.assert_not_called()
        self.request_review()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)

    def assert_resumed_work_after(self, source, *, error=None, hold_during_work=False):
        self.bind()
        if error:
            self.worker['agent'] = 'claude'
        self.turn_source = Mock(return_value='background')
        if hold_during_work:
            self.observe(**{'%13': 'Working'})
        self.assertTrue(review_links.hold('%13', '%12'))
        if not hold_during_work:
            self.request_review()
        self.turn_source.return_value = source
        if error:
            self.end_worker_turn_on(error)
        self.request_review()
        self.send.assert_not_called()
        self.head = self.NEXT
        self.assertTrue(review_links.resume('%13', '%12'))
        self.observe()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertIn(f'Commit under review: {self.NEXT}', self.send.call_args.args[1])
        self.observe()
        self.send.assert_called_once()

    def test_resume_reviews_held_work_after_review_notice(self):
        self.assert_resumed_work_after('review-notice')

    def test_resume_reviews_held_work_after_review_summary(self):
        self.assert_resumed_work_after('review-summary')

    def test_resume_reviews_held_work_after_unknown_receipt(self):
        self.assert_resumed_work_after(injected_prompts.UNKNOWN_RECEIPT)

    def test_resume_reviews_held_work_after_usage_limit(self):
        self.assert_resumed_work_after('background', error='rate_limit')

    def test_hold_captures_work_already_latched_when_hold_starts(self):
        self.assert_resumed_work_after('review-notice', hold_during_work=True)

    def test_resume_ignores_non_work_turns_when_no_work_was_held(self):
        for source in ('review-notice', 'review-summary', injected_prompts.UNKNOWN_RECEIPT):
            with self.subTest(source=source):
                self.add()
                self.turn_source = Mock(return_value=source)
                self.assertTrue(review_links.hold('%13', '%12'))
                self.request_review()
                self.assertTrue(review_links.resume('%13', '%12'))
                self.observe()
                self.observe()
                self.send.assert_not_called()

    def test_resume_does_not_request_review_for_only_a_usage_limit_turn(self):
        self.worker['agent'] = 'claude'
        self.assertTrue(review_links.hold('%13', '%12'))
        self.end_worker_turn_on('rate_limit')
        self.request_review()
        self.assertTrue(review_links.resume('%13', '%12'))
        self.observe()
        self.observe()
        self.send.assert_not_called()

    def test_unheld_link_uses_ordinary_turn_tracking_after_a_refused_request(self):
        self.turn_source = Mock(return_value='background')
        self.reviewer['writable'] = False
        self.request_review()
        self.send.assert_not_called()
        self.turn_source.return_value = 'review-summary'
        self.request_review()
        self.reviewer['writable'] = True

        self.observe()

        self.send.assert_not_called()

    def test_resume_reviews_work_observed_while_an_earlier_request_is_in_flight(self):
        self.bind()
        self.turn_source = Mock(return_value='background')
        self.request_review()
        self.assertTrue(self.links()[0]['awaiting'])
        self.assertTrue(review_links.hold('%13', '%12'))
        self.request_review()
        self.turn_source.return_value = 'review-notice'
        self.request_review()
        self.finish_review(FINDINGS)
        self.assertEqual(self.send.call_args.args[0], self.worker)
        self.send.reset_mock()
        self.head = self.NEXT
        self.assertTrue(review_links.resume('%13', '%12'))
        self.observe()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertIn(f'Commit under review: {self.NEXT}', self.send.call_args.args[1])

    def test_resumed_work_is_sent_on_first_idle_with_queued_feedback(self):
        self.worker['agent'] = 'claude'
        self.bind()
        self.turn_source = Mock(return_value='background')
        self.request_review()
        self.assertTrue(review_links.hold('%13', '%12'))
        self.request_review()
        self.observe(**{'%13': 'Working'})
        self.finish_review(FINDINGS)
        self.assertTrue(self.links()[0]['worker_busy_send'])
        self.send.reset_mock()
        self.assertTrue(review_links.resume('%13', '%12'))

        self.observe(**{'%13': 'Idle'})

        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)

    def test_held_work_keeps_the_reviewer_open_and_retries_until_delivery(self):
        self.turn_source = Mock(return_value='background')
        self.assertTrue(review_links.hold('%13', '%12'))
        self.request_review()
        self.turn_source.return_value = 'review-summary'
        self.request_review()
        self.assertTrue(review_links.unreviewed_work(self.worker, self.reviewer, self.scope))
        self.assertTrue(review_links.resume('%13', '%12'))
        self.send.side_effect = RuntimeError('Reviewer input refused the request')
        self.observe()
        self.send.assert_called_once()
        self.assertFalse(self.links()[0].get('awaiting'))
        self.send.reset_mock(side_effect=True)
        self.observe()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.finish_review(FINDINGS)
        self.send.reset_mock()
        self.observe()
        self.observe()
        self.send.assert_not_called()

    def test_resumed_work_waits_to_retry_an_unconfirmed_scope(self):
        self.bind()
        self.turn_source = Mock(return_value='background')
        self.assertTrue(review_links.hold('%13', '%12'))
        self.request_review()
        self.turn_source.return_value = 'review-notice'
        self.request_review()
        self.assertTrue(review_links.resume('%13', '%12'))
        read = self.scope
        self.scope = Mock(return_value=review_links.SCOPE_UNCONFIRMED)

        with own_time(review_links, time=Mock(return_value=1000)) as wall:
            self.observe()
            self.send.assert_not_called()
            self.observe()
            self.scope.assert_called_once()
            wall.return_value = self.links()[0]['scope_retry_at']
            self.scope.side_effect = read
            self.observe()

        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)

    def test_stopping_a_link_discards_its_pending_work(self):
        self.turn_source = Mock(return_value='background')
        self.assertTrue(review_links.hold('%13', '%12'))
        self.request_review()
        self.assertTrue(review_links.resume('%13', '%12'))
        self.assertTrue(review_links.remove('%13', '%12'))
        self.add(reset=False)

        self.observe()

        self.send.assert_not_called()

    def test_hold_and_resume_are_idempotent_and_preserve_saved_review_state(self):
        self.bind()
        self.request_review()
        self.finish_review(f'APPROVED {self.HASH}')
        original = self.rows()
        with tempfile.TemporaryDirectory() as folder, patch.object(audit.paths, 'CONFIG', Path(folder)):
            self.assertTrue(review_links.hold('%13'))
            held = self.rows()
            self.assertEqual(review_links.held(), {'%13': ['%12']})
            self.assertIs(review_links._read()[0]['held'], True)
            self.assertEqual(review_links._read()[0]['held_at'], held[0]['held_at'])
            self.assertGreaterEqual(held[0]['held_at'], 0)
            self.assertTrue(review_links.hold('%13'))
            self.assertEqual(self.rows(), held)
            self.assertEqual(review_links.reviewed_by(), {'%13': ['%12']})
            self.assertEqual(review_links.approved_commits()['%13']['%12']['commit'], self.HASH)
            self.assertEqual(review_links.linked_worker_threads('%13', '%12', THREAD), {WORKER_THREAD})
            self.assertEqual(review_links.paused(), {})
            self.assertTrue(review_links.resume('%13', '%12'))
            self.assertTrue(review_links.resume('%13', '%12'))
            self.assertEqual(self.rows(), original)
            self.assertFalse(review_links.hold('%13', '%99'))
            self.assertFalse(review_links.resume('%99'))
            events = [(event['kind'], event['detail'])
                      for event in audit.query(kinds=['review.hold', 'review.resume'])['entries']]
        self.assertCountEqual(events, [('review.resume', {'worker': '%13', 'reviewer': '%12'}),
                                       ('review.hold', {'worker': '%13'})])

    def test_hold_sanitizer_drops_invalid_types_and_times(self):
        link = dict(worker='%13', reviewer='%12')
        for held, held_at in (('true', '1'), (1, True), (None, -1), ([], float('inf')), ({}, float('nan'))):
            with self.subTest(held=held, held_at=held_at):
                clean = review_links._sanitize(dict(link, held=held, held_at=held_at, held_work=held))
                self.assertNotIn('held', clean)
                self.assertNotIn('held_at', clean)
                self.assertNotIn('held_work', clean)
        clean = review_links._sanitize(dict(link, held=False, held_at=0))
        self.assertIs(clean['held'], False)
        self.assertEqual(clean['held_at'], 0)

    def test_hold_forwards_and_counts_in_flight_findings(self):
        self.bind()
        self.turn_source = Mock(return_value='background')
        self.request_review()
        for rounds in range(1, review_links.MAX_ROUNDS + 1):
            with self.subTest(rounds=rounds):
                self.assertTrue(review_links.hold('%13', '%12'))
                self.send.reset_mock()
                self.finish_review(f'Fix branch {rounds}.')
                self.observe()
                self.send.assert_called_once()
                recipient, message, _ = self.send.call_args.args
                self.assertEqual(recipient, self.worker)
                self.assertIn(f'Fix branch {rounds}.', message)
                at_limit = rounds == review_links.MAX_ROUNDS
                self.assertEqual('Stopped after' in message, at_limit)
                link, = self.links()
                self.assertEqual(link['rounds'], rounds)
                self.assertEqual(link.get('paused', False), at_limit)
                self.assertTrue(link['held'])
                self.assertFalse(link['awaiting'])
                # A round-limit pause shows while the link is held: Mak must still see it.
                self.assertEqual(review_links.paused(), {'%13': ['%12']} if at_limit else {})
                self.assertTrue(review_links.resume('%13', '%12'))
                self.bind(f'{rounds:040x}')  # B1267: the fix turn commits
                self.request_review()
                self.assertEqual(self.send.call_count, 1 if at_limit else 2)
        self.assertEqual(review_links.paused(), {'%13': ['%12']})

    def test_hold_forwards_in_flight_approval_and_resets_counts(self):
        self.bind()
        self.request_review()
        rows = self.rows()
        self.set_counts(rows[1], '%12', rounds=1, empty_rounds=1, stale_rounds=1)
        self.file.write_text(json.dumps(rows))
        self.assertTrue(review_links.hold('%13', '%12'))
        self.send.reset_mock()

        self.finish_review(f'APPROVED {self.HASH}')
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.worker)
        self.assertIn(f'APPROVED {self.HASH}', self.send.call_args.args[1])
        self.assertFalse(self.rows()[1].get('counts'))
        self.assertTrue(self.links()[0]['held'])
        self.assertFalse(self.links()[0]['awaiting'])
        self.assertEqual(review_links.approved_commits()['%13']['%12']['commit'], self.HASH)

    def test_mak_turn_restarts_the_cap_while_held_after_a_background_turn(self):
        self.bind()
        self.capped_worker(paused=True, rounds=review_links.MAX_ROUNDS)
        self.assertTrue(review_links.hold('%13', '%12'))
        self.turn_source = Mock(return_value='background')
        self.request_review()
        self.assertTrue(self.links()[0]['paused'])
        self.assertTrue(self.links()[0]['seen_working'])

        self.turn_source.return_value = 'user'
        self.request_review()
        self.send.assert_not_called()
        link, = self.links()
        self.assertTrue(link['held'])
        self.assertTrue(link['seen_working'])
        self.assertNotIn('paused', link)
        self.assertNotIn('restart', link)
        self.assertNotIn('rounds', link)
        self.assertTrue(review_links.resume('%13', '%12'))
        self.observe()
        self.observe()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)

    def test_resume_during_mak_turn_preserves_the_restart_baseline(self):
        self.bind()
        self.capped_worker(paused=True, rounds=review_links.MAX_ROUNDS)
        self.turn_source = Mock(return_value='user')
        self.observe(**{'%13': 'Working'})
        self.assertTrue(review_links.hold('%13', '%12'))
        self.assertTrue(review_links.resume('%13', '%12'))
        self.observe(**{'%13': 'Idle'})
        self.send.assert_called_once()
        self.assertNotIn('paused', self.links()[0])
        self.assertNotIn('rounds', self.links()[0])

    def test_held_agent_turn_longer_than_prompt_ttl_preserves_the_cap(self):
        self.capped_worker(paused=True, rounds=review_links.MAX_ROUNDS)
        self.turn_source = Mock(return_value='user')
        self.assertTrue(review_links.hold('%13', '%12'))
        self.assertTrue(review_links.agent_prompt('%13'))
        self.observe(**{'%13': 'Working'})
        self.assertTrue(self.links()[0]['restart']['agent'])
        later = time.time() + review_links.AGENT_PROMPT_TTL + 60
        with patch.object(review_links.time, 'time', return_value=later):
            self.observe(**{'%13': 'Idle'})
            self.assertTrue(review_links.resume('%13', '%12'))
            self.observe()
        self.send.assert_not_called()
        self.assertTrue(self.links()[0]['paused'])

    def test_audit_verdict_records_forwarded_reply_once_across_poll_retries(self):
        self.reviewer['pane_name'] = 'Reviewer'
        commit = 'a1b2c3d4' * 5
        self.commit = Mock(return_value=commit)
        self.review_reply = Mock()
        for approved, reply in ((True, f'APPROVED {commit}'), (False, f'Fix the lock in commit {commit}.')):
            with self.subTest(approved=approved), tempfile.TemporaryDirectory() as folder, \
                    patch.object(audit.paths, 'CONFIG', Path(folder)):
                self.add()
                self.scope = None
                self.request_review()
                self.locate_unbound_verdict(commit)
                self.review_reply.return_value = reply
                self.send.side_effect = DraftError('draft')
                self.observe()
                self.assertEqual(audit.query(kinds=['review.verdict'])['entries'], [])
                self.send.side_effect = None
                for _ in range(3):
                    self.observe()
                entry, = audit.query(kinds=['review.verdict'])['entries']
                self.assertEqual(entry['actor'], {'source': 'server', 'pane': '%12', 'tab': 'Reviewer'})
                self.assertEqual(entry['detail'], {'worker': '%13', 'approved': approved, 'commit': commit[:12]})

    def review_transcript(self, agent='claude'):
        self.review_reply = server.review_reply
        path = self.file.with_name('reviewer.jsonl')
        self.reviewer.update(agent=agent, transcript=str(path))
        self.request_review()
        request = self.send.call_args.args[1]
        self.send.reset_mock()
        return path, request

    def test_long_claude_review_waits_for_turn_end_despite_idle_polls(self):
        path, request = self.review_transcript()
        tool = {'type': 'tool_use', 'name': 'Bash', 'id': 'tool-1', 'input': {'command': 'run-checks'}}
        records = [
            claude('user', request, timestamp='2026-11-15T12:00:00Z'),
            claude('assistant', 'I will check the change.'),
            claude('assistant', [tool], timestamp='2026-11-15T12:11:00Z'),
        ]
        records[-1]['message']['stop_reason'] = 'tool_use'
        write_records(path, records)
        self.observe(elapsed=660, **{'%12': 'Working'})
        for _ in range(31):
            self.observe(**{'%12': 'Idle'})
        self.send.assert_not_called()
        self.alert.assert_not_called()
        self.assertTrue(self.links()[0]['awaiting'])

        write_records(path, [claude_final(FINDINGS)], 'a')
        self.observe()
        self.send.assert_not_called()
        write_records(path, [dict(CLAUDE_DONE, durationMs=850000)], 'a')
        self.observe()
        self.observe()
        self.send.assert_called_once()
        self.assertIn(FINDINGS, self.send.call_args.args[1])
        self.assertNotIn('Ran ', self.send.call_args.args[1])

    def test_claude_review_crosses_compaction_and_uses_verdict(self):
        path, request = self.review_transcript()
        records = [
            claude('user', request),
            claude('assistant', [{'type': 'tool_use', 'name': 'Bash', 'id': 'tool-1',
                                  'input': {'command': 'run-checks'}}]),
            {'type': 'system', 'subtype': 'compact_boundary'},
            claude('user', 'Summary of the review so far.', isCompactSummary=True, isVisibleInTranscriptOnly=True),
            claude_final(FINDINGS),
            dict(CLAUDE_DONE, durationMs=420000),
        ]
        write_records(path, records)
        self.observe()
        self.send.assert_called_once()
        self.assertIn(FINDINGS, self.send.call_args.args[1])
        self.assertNotIn('Ran ', self.send.call_args.args[1])

    def test_claude_review_uses_verdict_after_a_blocked_stop(self):
        path, request = self.review_transcript()
        blocked = {'type': 'attachment', 'attachment': {'type': 'hook_blocking_error', 'blockingError': 'Continue'}}
        write_records(path, [claude('user', request), claude_final('APPROVED too early'), blocked])
        self.observe()
        self.send.assert_not_called()
        write_records(path, [claude_final(FINDINGS), CLAUDE_DONE], 'a')
        self.observe()
        self.send.assert_called_once()
        self.assertIn(FINDINGS, self.send.call_args.args[1])

    def test_codex_review_waits_for_task_complete(self):
        path, request = self.review_transcript('codex')
        event = lambda kind: {'type': 'event_msg', 'payload': {'type': kind, 'turn_id': 'turn-1'}}
        records = [
            event('task_started'),
            codex('user', request),
            codex('assistant', 'I will check the change.', phase='commentary'),
            codex('assistant', FINDINGS, phase='final_answer'),
        ]
        write_records(path, records)
        self.observe()
        self.send.assert_not_called()
        write_records(path, [event('task_complete')], 'a')
        self.observe()
        self.send.assert_called_once()
        self.assertIn(FINDINGS, self.send.call_args.args[1])

    def test_busy_claude_reviewer_skips_first_idle_reply(self):
        self.observe(**{'%13': 'Working', '%12': 'Working'})
        self.observe(**{'%13': 'Idle'})
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[2], 'Working')
        self.assertTrue(self.links()[0]['reviewer_busy_send'])
        self.observe()
        self.assertTrue(self.links()[0]['reviewer_busy_send'])
        self.reply.reset_mock()
        self.reply.return_value = 'Old turn reply.'
        self.observe(**{'%12': 'Idle'})
        self.reply.assert_not_called()
        self.assertNotIn('reviewer_busy_send', self.links()[0])
        self.assertTrue(self.links()[0]['awaiting'])
        self.reply.return_value = 'Actual review reply.'
        self.observe()
        self.assertEqual(self.send.call_count, 2)
        self.assertIn('Actual review reply.', self.send.call_args.args[1])

    def test_busy_claude_worker_feedback_settles_before_review_without_resetting_rounds(self):
        for shows_working in (False, True):
            with self.subTest(shows_working=shows_working):
                self.add()
                self.worker['agent'] = 'claude'
                self.states.update({'%13': 'Idle', '%12': 'Idle'})
                self.send.reset_mock()
                self.request_review()
                link, = self.links()
                link['rounds'] = 1
                self.file.write_text(json.dumps([link]))
                self.observe(**{'%12': 'Working'})
                # A new worker turn starts before the feedback; retain its round marker.
                link, = self.links()
                link['seen_working'] = True
                self.file.write_text(json.dumps([link]))
                self.observe(**{'%13': 'Working'})
                self.finish_review()
                self.assertEqual(self.send.call_count, 2)
                self.assertEqual(self.send.call_args.args[2], 'Working')
                self.assertEqual(self.links()[0]['rounds'], 2)
                self.assertTrue(self.links()[0]['worker_busy_send'])
                if shows_working:
                    self.observe()
                    self.assertTrue(self.links()[0]['worker_busy_send'])
                self.reply.reset_mock()
                self.observe(**{'%13': 'Idle'})
                self.reply.assert_not_called()
                self.assertEqual(self.send.call_count, 2)
                self.assertNotIn('worker_busy_send', self.links()[0])
                self.observe(**{'%13': 'Working'})  # queued fix starts after the transient Idle
                self.assertEqual(self.links()[0]['rounds'], 2)
                self.observe(**{'%13': 'Idle'})
                self.assertEqual(self.send.call_count, 3)
                self.assertEqual(self.send.call_args.args[0], self.reviewer)
                self.assertEqual(self.links()[0]['rounds'], 2)

    def test_busy_claude_worker_can_finish_between_ticks(self):
        self.worker['agent'] = 'claude'
        self.request_review()
        self.observe(**{'%13': 'Working'})
        self.finish_review()
        self.assertEqual(self.links()[0]['rounds'], 1)
        self.observe(**{'%13': 'Idle'})
        self.assertEqual(self.send.call_count, 2)
        self.observe()
        self.assertEqual(self.send.call_count, 3)
        self.assertEqual(self.links()[0]['rounds'], 1)

    def test_old_wait_and_retry_fields_drop_on_next_state_change(self):
        for feedback in (False, True):
            with self.subTest(feedback=feedback):
                self.add(seen_working=True)
                self.send.reset_mock()
                link, = self.links()
                link.update(wait_ticks=10000, retries=10000)
                if feedback:
                    link.update(awaiting=True, reviewer_seen_working=True)
                self.file.write_text(json.dumps([link]))
                pane = '%13' if feedback else '%12'
                self.observe(**{pane: 'Approval'})
                self.send.assert_not_called()
                self.observe(**{pane: 'Idle'})
                self.send.assert_called_once()
                self.assertNotIn('wait_ticks', self.links()[0])
                self.assertNotIn('retries', self.links()[0])

    def test_review_send_subprocess_failure_preserves_pending_state_and_other_links(self):
        self.add(seen_working=True)
        worker = dict(self.worker, id='%20')
        reviewer = dict(self.reviewer, id='%21')
        self.states.update({'%20': 'Idle', '%21': 'Idle'})
        self.add(worker='%20', reviewer='%21', seen_working=True)
        self.send.side_effect = server.review_send
        for failure in (OSError('gone'), subprocess.TimeoutExpired('tmux', 5)):
            with self.subTest(failure=failure), \
                    patch.object(server.review_links, 'clear_unsent_request', return_value=False), \
                    patch.object(server, 'stash_quiet_draft', return_value=None), \
                    patch.object(server, 'send_text', side_effect=[failure, None]), \
                    patch.object(server, 'clear_unsent', side_effect=failure):
                self.observe(entries=[self.worker, self.reviewer, worker, reviewer])
                first, second = self.links()
                self.assertTrue(first['seen_working'])
                self.assertEqual(first['worker_thread'], WORKER_THREAD)
                self.assertTrue(second['awaiting'])
                # Replace only the delivered second link for the next failure case.
                self.add(worker='%20', reviewer='%21', seen_working=True)
        self.send.side_effect = None
        self.observe(entries=[self.worker, self.reviewer, worker, reviewer])
        self.assertTrue(self.links()[0]['awaiting'])

    def test_review_request_delivery_failure_waits_for_the_person(self):
        for failure in (DraftUnverified(), DraftUnverified(too_long=True), DeliveryUncertain()):
            with self.subTest(failure=failure):
                self.add()
                self.send.reset_mock()
                self.alert.reset_mock()
                self.send.side_effect = [failure, None]
                self.request_review()
                self.observe()
                self.request_review()
                attempts = [call for call in self.send.call_args_list if call.args[0] == self.reviewer]
                self.assertEqual(len(attempts), 1)
                link, = self.links()
                self.assertTrue(link['seen_working'])
                self.assertFalse(link.get('awaiting'))
                error = link['delivery_error']
                self.assertEqual(error, {'pane': '%12', 'message': str(failure), 'request': {
                    'request_id': review_links.REQUEST_PATTERN.match(attempts[0].args[1])[1],
                    'request_unchanged': False, 'work_mark': None, 'reviewer_before': review_links._digest('I fixed it.'),
                }})
                self.alert.assert_called_once()
                title, body, pane = self.alert.call_args.args
                self.assertEqual((title, pane), ('Review needs you', '%12'))
                self.assertIn(str(failure), body)

    def test_undelivered_review_request_recovers_from_its_transcript_reply(self):
        for failure in (DraftUnverified(), DeliveryUncertain()):
            with self.subTest(failure=failure):
                self.add()
                self.bind()
                self.send.reset_mock()
                self.send.side_effect = [failure]
                path = self.file.with_name('reviewer.jsonl')
                self.reviewer['transcript'] = str(path)
                self.review_reply = server.review_reply
                self.request_review()
                request = self.send.call_args.args[1]
                saved = self.links()[0]['delivery_error']['request']
                self.send.reset_mock(side_effect=True)
                write_records(path, [claude('user', request), claude_final(FINDINGS), CLAUDE_DONE])

                self.status.reset_mock()
                self.observe()
                self.status.assert_not_called()
                link, = self.links()
                self.assertEqual(link['request_id'], saved['request_id'])
                self.assertEqual(link['request_scope'], saved['request_scope'])
                self.observe()

                link, = self.links()
                self.assertNotIn('delivery_error', link)
                self.assertEqual(link['review_commit'], self.HASH)
                self.send.assert_called_once()
                self.assertEqual(self.send.call_args.args[0], self.worker)
                self.assertIn(FINDINGS, self.send.call_args.args[1])

    def test_undelivered_review_request_waits_for_an_idle_reviewer_and_matching_reply(self):
        self.send.side_effect = DraftUnverified()
        path, request = self.review_transcript()
        error = self.links()[0]['delivery_error']
        request_id = error['request']['request_id']
        wrong_id = 'ffffffff' if request_id != 'ffffffff' else 'eeeeeeee'
        self.send.side_effect = None
        for state, text, reply in (('Idle', request.replace(request_id, wrong_id, 1), FINDINGS),
                                   ('Idle', request, None), ('Working', request, FINDINGS)):
            with self.subTest(state=state, matching=text == request, reply=reply):
                records = [claude('user', text)]
                if reply is not None:
                    records.extend([claude_final(reply), CLAUDE_DONE])
                write_records(path, records)
                self.observe(**{'%12': state, '%13': 'Working'})
                self.assertEqual(self.links()[0]['delivery_error'], error)
                self.send.assert_not_called()

    def test_undelivered_review_request_recovers_a_transcript_interruption(self):
        self.send.side_effect = DraftUnverified()
        path, request = self.review_transcript()
        request_id = self.links()[0]['delivery_error']['request']['request_id']
        self.send.side_effect = None
        write_records(path, [claude('user', request),
                             dict(claude('user', '[Request interrupted by user]'), interruptedMessageId='msg_1')])
        self.observe()
        self.observe()
        link, = self.links()
        self.assertNotIn('delivery_error', link)
        self.assertEqual(link['stalled'], request_id)
        self.assertNotIn('resend_from', link)
        self.send.assert_not_called()

    def test_uncertain_review_resend_does_not_restore_its_intent_without_a_reply(self):
        self.bind()
        self.request_review()
        for _ in range(30):
            self.observe()
        self.assertIn('resend_ticks', self.links()[0])

        self.send.side_effect = DeliveryUncertain()
        self.observe()
        error = self.links()[0]['delivery_error']
        self.send.reset_mock(side_effect=True)
        for _ in range(review_links.RESEND_TICKS):
            self.observe(**{'%13': 'Working'})

        link, = self.links()
        self.assertEqual(link['delivery_error'], error)
        self.assertFalse(link.get('awaiting'))
        self.assertNotIn('stalled', link)
        self.send.assert_not_called()

    def test_undelivered_review_notice_is_guarded_and_sent_once_to_the_idle_worker(self):
        self.send.side_effect = DraftUnverified()
        path, request = self.review_transcript()
        error = self.links()[0]['delivery_error']
        request_id = error['request']['request_id']
        self.send.side_effect = None
        self.worker['agent'] = 'claude'  # The ordinary guarded path can send to a working Claude tab.
        self.observe(**{'%13': 'Working'})
        self.send.assert_not_called()

        def guarded_send(entry, text, state, *, ready):
            if ready():
                self.send(entry, text, state)
                self.observe()  # An overlapping poll must not send the notice again.
                return True
            return False

        self.request_send = guarded_send
        self.observe(**{'%13': 'Idle'})
        self.observe()
        self.send.assert_called_once()
        entry, notice, state = self.send.call_args.args
        self.assertEqual((entry, state), (self.worker, 'Idle'))
        reason = 'Tether could not confirm that the reviewer tab got it.'
        self.assertIn(f'Review request {request_id} did not reach reviewer tab %12: {reason} The review is not approved',
                      notice)
        # The notice is pasted into a composer: no screen hint such as "press Enter", or the reader refuses it (B895).
        import terminal_input
        self.assertIn('press Enter', error['message'])
        self.assertIsNone(terminal_input.INPUT_HINT.search(notice))
        self.assertIn('Do not type in the reviewer tab.', notice)
        self.assertEqual(review_links._relay_source(notice), 'review-undelivered')
        self.assertEqual(self.links()[0]['undelivered_notice_sent'], request_id)
        self.assertEqual(self.links()[0]['delivery_error'], error)

        write_records(path, [claude('user', request), claude_final(FINDINGS), CLAUDE_DONE])
        self.turn_source = lambda _: review_links._relay_source(notice)
        self.observe(**{'%13': 'Working'})
        self.send.reset_mock()
        self.observe(**{'%13': 'Idle'})
        self.observe()
        self.send.assert_called_once()
        self.assertIn(FINDINGS, self.send.call_args.args[1])
        self.assertNotIn('undelivered_notice_sent', self.links()[0])
        self.assertNotIn('review_prompts', self.links()[0])

    def test_undelivered_review_notice_failure_keeps_the_request_and_can_recover(self):
        for failure in (DraftUnverified(), DeliveryUncertain(), RuntimeError('Worker delivery failed.')):
            with self.subTest(failure=failure):
                self.add()
                self.send.side_effect = DraftUnverified()
                path, request = self.review_transcript()
                error = self.links()[0]['delivery_error']
                self.send.side_effect = failure
                self.observe()
                self.observe()
                self.send.assert_called_once()
                self.assertEqual(self.links()[0]['delivery_error'], error)
                self.assertEqual(self.links()[0]['undelivered_notice_error'], str(failure))

                self.send.reset_mock(side_effect=True)
                write_records(path, [claude('user', request), claude_final(FINDINGS), CLAUDE_DONE])
                self.observe()
                self.observe()
                self.send.assert_called_once()
                self.assertIn(FINDINGS, self.send.call_args.args[1])
                for field in ('delivery_error', 'undelivered_notice_sent', 'undelivered_notice_error'):
                    self.assertNotIn(field, self.links()[0])

    def legacy_reviewer_delivery_error_rows(self):
        rows = [{'worker': '%276',
                 'reviewer': '%277',
                 'reviewer_thread': '83c750c3-0a77-4c71-9388-e813aac302f4',
                 'name': 'B347 Friday thinking partner',
                 'agent': 'claude',
                 'created': 1796026001.066161,
                 'seen_working': True,
                 'worker_thread': '8f001cd2-e6aa-4bd8-8606-ba42ae76aead',
                 'awaiting': False,
                 'work_mark': 'e8a41d18cbbdc819818acbfd16fe6427f8c976a094147db4f136c1cc34005cd4',
                 'follow_up_checked_at': 1796613440.614,
                 'request_unchanged': False,
                 'review_commit': '048c2c3c0de60b09010e680fc53453f1a2595cb9',
                 'review_clean': True,
                 'review_folder': '/srv/apps/tether-b347',
                 'last_review_request': 'b9fa7701',
                 'review_repo': {'path': '/srv/apps/tether/.git', 'dev': 66305, 'ino': 36440177},
                 'review_git_dir': {'path': '/srv/apps/tether/.git/worktrees/tether-b347', 'dev': 66305, 'ino': 36707661},
                 'approved_state': {'commit': '048c2c3c0de60b09010e680fc53453f1a2595cb9',
                                    'dirty': False,
                                    'mark': '592cfd5a1f7cf7b36eb81ee91673cb5335be9b385141024809992be32bece67c:99ae27e3135c042cb57be1db6ce5ceffa7da28088c27ea8585721aec81b21aad',
                                    'folder': '/srv/apps/tether-b347',
                                    'git_dir': {'path': '/srv/apps/tether/.git/worktrees/tether-b347',
                                                'dev': 66305,
                                                'ino': 36707661},
                                    'at': 1796637901.4323676},
                 'request_scope': {'commit': '048c2c3c0de60b09010e680fc53453f1a2595cb9',
                                   'dirty': False,
                                   'mark': '592cfd5a1f7cf7b36eb81ee91673cb5335be9b385141024809992be32bece67c:99ae27e3135c042cb57be1db6ce5ceffa7da28088c27ea8585721aec81b21aad',
                                   'folder': '/srv/apps/tether-b347',
                                   'git_dir': {'path': '/srv/apps/tether/.git/worktrees/tether-b347',
                                               'dev': 66305,
                                               'ino': 36707661}},
                 'working_since': 1796637947.481572},
                {'worker': '%276',
                 'reviewer': '%278',
                 'reviewer_thread': '01a20b0a-45f6-7e51-9928-49864750e10b',
                 'name': 'B347 Friday thinking partner',
                 'agent': 'claude',
                 'created': 1796026006.5925734,
                 'seen_working': True,
                 'worker_thread': '8f001cd2-e6aa-4bd8-8606-ba42ae76aead',
                 'review_commit': '3d8a2a3bc58b5032c33c9e3fa3f2c05d11077576',
                 'review_folder': '/srv/apps/tether-b347',
                 'review_repo': {'path': '/srv/apps/tether/.git', 'dev': 66305, 'ino': 36440177},
                 'review_clean': True,
                 'awaiting': False,
                 'work_mark': '81ed3c4cd6c92955cbfe0305f670e52d0fc6208d14b76673b43e1fe78aaf72ac',
                 'request_unchanged': False,
                 'follow_up_checked_at': 1796366922.73,
                 'last_review_request': '034601ce',
                 'review_git_dir': {'path': '/srv/apps/tether/.git/worktrees/tether-b347', 'dev': 66305, 'ino': 36707661},
                 'held_work': True,
                 'undelivered_notice_sent': 'unknown',
                 'delivery_error': {'pane': '%278',
                                    'message': 'Tether pasted the message but could not verify the full draft, so it did '
                                               'not press Enter. Review it in the tab and press Enter to send.'},
                 'approved_state': {'commit': '3d8a2a3bc58b5032c33c9e3fa3f2c05d11077576',
                                    'dirty': False,
                                    'mark': '3e4964c7c1bd73c0a7f9d42d10565472624d11ccb50f723f7a80810db95a9467:1a488374cd9b4d4e01a89e7131252e03b0618fbe11274e45b1e4a2820ccc663f',
                                    'folder': '/srv/apps/tether-b347',
                                    'git_dir': {'path': '/srv/apps/tether/.git/worktrees/tether-b347',
                                                'dev': 66305,
                                                'ino': 36707661},
                                    'at': 1796588843.0968525},
                 'request_scope': {'commit': '3d8a2a3bc58b5032c33c9e3fa3f2c05d11077576',
                                   'dirty': False,
                                   'mark': '3e4964c7c1bd73c0a7f9d42d10565472624d11ccb50f723f7a80810db95a9467:1a488374cd9b4d4e01a89e7131252e03b0618fbe11274e45b1e4a2820ccc663f',
                                   'folder': '/srv/apps/tether-b347',
                                   'git_dir': {'path': '/srv/apps/tether/.git/worktrees/tether-b347',
                                               'dev': 66305,
                                               'ino': 36707661}}},
                {'cap': True,
                 'worker': '%276',
                 'worker_thread': '8f001cd2-e6aa-4bd8-8606-ba42ae76aead',
                 'name': 'B347 Friday thinking partner',
                 'counts': {'%277:83c750c3-0a77-4c71-9388-e813aac302f4': {'rounds': 1}},
                 'cap_reset': '7e97be3b8ca4fe3f',
                 'scope_reset': 'd4684d803085fe29',
                 'auto_rounds': 1,
                 'auto_started': 1796628745.909,
                 'auto_findings': {'83c750c3-0a77-4c71-9388-e813aac302f4': None},
                 'feedback_turn': {'sent_at': 1796637901.4323676, 'phase': 'working'}}]
        peer, blocked, _ = rows
        self.file.write_text(json.dumps(rows))
        self.worker.update(id='%276', agent='claude', thread=blocked['worker_thread'])
        self.reviewer.update(id='%278', agent='codex', thread=blocked['reviewer_thread'])
        peer_entry = dict(id='%277', agent='codex', thread=peer['reviewer_thread'], writable=True)
        self.entries = [self.worker, self.reviewer, peer_entry]
        self.states = {entry['id']: 'Idle' for entry in self.entries}
        folder = peer['review_folder']
        self.git_dirs[folder] = peer['review_git_dir']
        self.repos[folder] = peer['review_repo']
        self.bind(peer['review_commit'], folder=folder, mark=peer['request_scope']['mark'])
        self.folder = lambda entry: (folder, self.git_dirs[folder])
        # The worker can finish the already delivered notice without doing new work for the peer.
        # The blocked link still has held_work from before the notice.
        self.turn_source = lambda entry: review_links.UNDELIVERED_SOURCE
        return rows

    def test_legacy_reviewer_delivery_error_clears_when_the_reviewer_is_idle_with_an_empty_box(self):
        peer, _, _ = self.legacy_reviewer_delivery_error_rows()
        self.input_empty = lambda entry: True

        self.observe()
        link = next(row for row in self.rows() if row.get('reviewer') == '%278')
        self.assertNotIn('delivery_error', link)
        self.assertNotIn('undelivered_notice_sent', link)
        self.send.assert_not_called()

        self.observe()
        self.send.assert_called_once_with(self.reviewer, ANY, 'Idle')
        request = self.send.call_args.args[1]
        self.assertIn(f"Commit under review: {peer['review_commit']}", request)
        self.assertIn(f"Transcript: {self.worker['transcript']}", request)
        self.assertNotIn('Tether resends this request', request)

    def test_legacy_reviewer_delivery_error_stays_without_idle_and_an_empty_box(self):
        for case, state, input_empty in (
            ('working', 'Working', Mock(return_value=True)),
            ('draft', 'Idle', Mock(return_value=False)),
            ('unreadable', 'Idle', Mock(side_effect=RuntimeError('Unreadable input box'))),
            ('no callback', 'Idle', None),
        ):
            with self.subTest(case=case):
                _, blocked, _ = self.legacy_reviewer_delivery_error_rows()
                self.send.reset_mock()
                self.states['%278'] = state
                self.input_empty = input_empty

                self.observe()
                self.observe()

                link = next(row for row in self.rows() if row.get('reviewer') == '%278')
                self.assertEqual(link['delivery_error'], blocked['delivery_error'])
                self.assertEqual(link['undelivered_notice_sent'], blocked['undelivered_notice_sent'])
                self.send.assert_not_called()
                if case == 'working':
                    input_empty.assert_not_called()
                elif input_empty is not None:
                    self.assertEqual(input_empty.call_args_list, [call(self.reviewer), call(self.reviewer)])

    def test_legacy_delivery_uncertain_clears_and_the_next_turn_requests_review(self):
        self.bind()
        rows = self.rows()
        rows[0]['delivery_error'] = {'pane': '%12', 'message': DeliveryUncertain.ENTER_MESSAGE}
        self.file.write_text(json.dumps(rows))
        self.input_empty = Mock(return_value=True)

        self.observe()
        self.assertNotIn('delivery_error', self.links()[0])
        self.input_empty.assert_called_once_with(self.reviewer)
        self.send.assert_not_called()

        # This link has no held work or observed completion, so the next worker turn triggers the request.
        self.request_review()
        self.send.assert_called_once_with(self.reviewer, ANY, 'Idle')
        self.assertIn(f'Commit under review: {self.HASH}', self.send.call_args.args[1])

    def test_legacy_worker_delivery_error_stays_with_an_idle_reviewer_and_an_empty_box(self):
        rows = self.rows()
        error = {'pane': '%13', 'message': DeliveryUncertain.ENTER_MESSAGE}
        rows[0]['delivery_error'] = error
        self.file.write_text(json.dumps(rows))
        self.input_empty = Mock(return_value=True)

        self.observe()

        self.assertEqual(self.links()[0]['delivery_error'], error)
        self.input_empty.assert_not_called()
        self.send.assert_not_called()

    def test_resume_clears_legacy_reviewer_delivery_error_and_notice_fields(self):
        for holding in (True, False):
            with self.subTest(holding=holding):
                self.add()
                rows = self.rows()
                rows[0].update(delivery_error={'pane': '%12', 'message': DeliveryUncertain.ENTER_MESSAGE},
                               undelivered_notice_sent='unknown', undelivered_notice_error='Notice delivery failed.')
                self.file.write_text(json.dumps(rows))
                if holding:
                    self.assertTrue(review_links.hold('%13', '%12'))
                    self.assertIn('delivery_error', self.links()[0])

                self.assertTrue(review_links.resume('%13', '%12'))

                link, = self.links()
                for field in ('held', 'held_at', 'delivery_error', *review_links.UNDELIVERED_FIELDS):
                    self.assertNotIn(field, link)
                self.send.assert_not_called()

    def test_resume_keeps_worker_delivery_errors_and_reviewer_errors_with_requests(self):
        for error in (
            {'pane': '%13', 'message': DeliveryUncertain.ENTER_MESSAGE},
            {'pane': '%12', 'message': DeliveryUncertain.ENTER_MESSAGE, 'request': {'request_id': 'b4dbaaed'}},
        ):
            with self.subTest(error=error):
                self.add()
                rows = self.rows()
                rows[0].update(delivery_error=error, undelivered_notice_sent='b4dbaaed')
                self.file.write_text(json.dumps(rows))
                self.assertTrue(review_links.hold('%13', '%12'))

                self.assertTrue(review_links.resume('%13', '%12'))

                link, = self.links()
                self.assertNotIn('held', link)
                self.assertEqual(link['delivery_error'], error)
                self.assertEqual(link['undelivered_notice_sent'], 'b4dbaaed')
                self.send.assert_not_called()

    def test_legacy_and_malformed_delivery_errors_remain_frozen_and_notify_worker(self):
        # Without the empty-box check, legacy and malformed errors stay frozen.
        error = {'pane': '%12', 'message': 'The request could not be sent.'}
        self.review_reply = Mock(return_value=FINDINGS)
        for fields in ({}, {'request': {'request_id': 'WRONG'}}, {'request': 'b4dbaaed'},
                       {'request': {'request_id': 'b4dbaaed', 'request_scope': []}}):
            with self.subTest(fields=fields):
                self.add()
                self.send.reset_mock()
                rows = self.rows()
                rows[0]['delivery_error'] = {**error, **fields}
                self.file.write_text(json.dumps(rows))
                self.observe()
                self.observe()
                self.review_reply.assert_not_called()
                self.send.assert_called_once()
                self.assertIn('A review request did not reach reviewer tab %12', self.send.call_args.args[1])
                self.assertEqual(self.links()[0]['delivery_error'], error)
                self.assertEqual(self.links()[0]['undelivered_notice_sent'], 'unknown')

    def test_claude_review_request_sends_private_pointer_and_keeps_its_review_id(self):
        transcript = self.file.parent / 'reviewer.jsonl'
        self.reviewer.update(agent_version='2.1.336', transcript=str(transcript))
        self.send.side_effect = partial(server.review_send, receipt=True)
        wire = None

        def run(command, **kwargs):
            nonlocal wire
            if command[1] == 'load-buffer':
                wire = kwargs['input'].decode()
            return Mock(stdout='')

        tmux = Mock(side_effect=run)

        def read(*_, **_options):
            return wire.splitlines() if tmux.called and tmux.call_args.args[0][1] == 'paste-buffer' else []

        with patch.object(server, 'stash_quiet_draft', return_value=None), \
                patch.object(server, 'terminal_submit', partial(terminal_input.submit, run=tmux)), \
                patch.object(server.shell_log, 'folder_note', return_value=''), \
                patch.object(terminal_input, 'verify'), \
                patch.object(terminal_input, 'prompt_draft', side_effect=read), \
                own_time(terminal_input, sleep=Mock()):
            self.request_review()
        link, = self.links()
        self.assertTrue(link.get('awaiting'), link.get('delivery_error'))
        expected = self.send.call_args.args[1]
        self.assertIn('\n\nI fixed it.\n\nTranscript:', expected)
        self.assertTrue(injected_prompts.has_delivery_id(wire))
        self.assertEqual(len(wire.splitlines()), 3)
        self.assertIn('review request', wire)
        self.assertIn('Read', wire)
        files = [path for path in injected_prompts.paths.CACHE.rglob('*') if path.is_file() and path.read_text() == expected]
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)
        self.assertIn(str(files[0]), wire)
        self.assertEqual([call.args[0][-1] for call in tmux.call_args_list if call.args[0][1] == 'send-keys'], ['Enter'])
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_text('\n'.join(map(json.dumps, [claude('user', wire), claude_final('Needs a test.'), CLAUDE_DONE])) + '\n')
        self.assertEqual(server.review_reply(self.reviewer, link['request_id']), 'Needs a test.')

    def test_review_relay_does_not_retry_approval_seen_after_enter(self):
        self.send.side_effect = server.review_send
        run = Mock(return_value=Mock(stdout=''))

        def read(*_, **_options):
            operation = run.call_args.args[0][1] if run.called else None
            if operation == 'send-keys':
                raise RuntimeError('Respond to the pending approval before sending a message.')
            if operation == 'paste-buffer':
                return run.call_args_list[0].kwargs['input'].decode().splitlines()
            return []

        with patch.object(server, 'stash_quiet_draft', return_value='Saved draft'), \
                patch.object(server, 'terminal_submit', partial(terminal_input.submit, run=run)), \
                patch.object(server, 'clear_unsent') as clear, \
                patch.object(server, 'restore_check') as restore, \
                patch.object(server, 'prompt_draft', return_value=['Saved draft']), \
                patch.object(server.shell_log, 'folder_note', return_value=''), \
                patch.object(terminal_input, 'verify'), \
                patch.object(terminal_input, 'prompt_draft', side_effect=read), \
                own_time(terminal_input, sleep=Mock()):
            self.request_review()
            self.observe(**{'%13': 'Working'})
        self.send.assert_called_once()
        self.assertIn('unconfirmed', self.links()[0]['delivery_error']['message'])
        clear.assert_not_called()
        restore.assert_not_called()

    def test_review_pointer_accounts_for_context_and_folder_note_before_the_receipt(self):
        entry = dict(self.reviewer, agent_version='2.1.336', transcript=str(self.file.parent / 'worker.jsonl'))
        text = 'Review this change.'
        note = '[Working directory changed. Follow the task in this folder.] '
        context = '<tether_handoff_context id="00000000000000000000000000000000">\n"Details"\n</tether_handoff_context>\n\n'

        def prepare(_, message):
            return context + message, 'handoff-id'

        with patch.object(server, 'stash_quiet_draft', return_value=None), \
                patch.object(server.shell_log, 'folder_note', return_value=note), \
                patch.object(server.continuations, 'prepare', side_effect=prepare), \
                patch.object(server.continuations, 'sent') as sent, \
                patch.object(server, 'terminal_submit') as submit:
            server.review_send(entry, text, 'Idle', receipt=True)

        wire = submit.call_args.args[1]
        self.assertEqual(len(wire.splitlines()), 3)
        self.assertTrue(injected_prompts.has_delivery_id(wire))
        files = [path for path in injected_prompts.paths.CACHE.rglob('*')
                 if path.is_file() and path.read_text() == context + note + text]
        self.assertEqual(len(files), 1)
        self.assertIn(str(files[0]), wire)
        sent.assert_called_once_with(dict(entry, _review=True), 'handoff-id')

    def test_review_replies_keep_short_text_and_store_each_long_reply_in_its_own_file(self):
        entry = dict(self.reviewer, agent_version='2.1.335')
        short = 'a' * 800
        long = '[Tether review] Feedback from the reviewer tab (%12):\n\n' + '😀' * 401 + '\n\nFix what it raises, then stop and wait.'
        with patch.object(server, 'stash_quiet_draft', return_value=None), \
                patch.object(server.shell_log, 'folder_note', return_value=''), \
                patch.object(server, 'terminal_submit') as submit:
            server.review_send(entry, short, 'Idle', receipt=True)
            self.assertEqual(submit.call_args.args[1], short)
            for _ in range(2):
                server.review_send(entry, long, 'Idle', receipt=True)
        wires = [call.args[1] for call in submit.call_args_list[1:]]
        self.assertEqual(len(set(wires)), 2)
        for wire in wires:
            self.assertTrue(wire.startswith('[Tether review reply] Read the full text in '))
            path, = shlex.split(wire.partition('Read the full text in ')[2])
            self.assertEqual(Path(path).read_text(), long)
            self.assertEqual(Path(path).stat().st_mode & 0o777, 0o600)
            self.assertEqual(review_links.prompt_source(entry, {}, wire), 'review-feedback')

    def test_review_request_retries_an_ordinary_runtime_error(self):
        self.send.side_effect = [RuntimeError('Terminal unavailable.'), None]
        self.request_review()
        self.assertTrue(self.links()[0]['seen_working'])
        self.observe()
        self.assertEqual(self.send.call_count, 2)
        self.assertTrue(self.links()[0]['awaiting'])
        self.alert.assert_not_called()

    def test_stall_notice_pointer_keeps_the_request_id_for_receipt_recovery(self):
        request_id = 'abcdef12'
        text = (f"{review_links.STALL_HEAD}%12 to review id {request_id}. "
                f"{review_links.STALL_ACTION}{review_links.STALL_TAIL}")
        entry = dict(self.worker, agent='claude', agent_version='2.1.336',
                     transcript=str(self.file.parent / 'worker.jsonl'))
        note = 'Long folder note ' * 40
        with review_links.track_delivery(entry, text, folder_note=note) as wire:
            shown = review_links._relay_text(wire)
            self.assertEqual(review_links._stall_message(shown)['request_id'], request_id)
            self.assertEqual(review_links._relay_source(wire), 'review-stall')
            self.assertNotEqual(review_links._stall_message(shown.replace(request_id, '12345678'))['request_id'],
                                request_id)

    def test_overlapping_ticks_do_not_retry_an_unconfirmed_review_request(self):
        failure = DeliveryUncertain()

        def overlap(entry, text, state):
            self.send.side_effect = None
            self.observe()
            raise failure

        self.send.side_effect = overlap
        self.request_review()
        self.observe()
        attempts = [call for call in self.send.call_args_list if call.args[0] == self.reviewer]
        self.assertEqual(len(attempts), 1)
        self.assertEqual(self.links()[0]['delivery_error']['message'], str(failure))

    def finish_review(self, reply='Needs a regression test.'):
        self.reply.return_value = reply
        self.anchored_reply = reply
        self.observe(**{'%12': 'Working'})
        self.observe(**{'%12': 'Idle'})

    def capped_worker(self, rounds=5, **fields):
        self.add(worker_thread=WORKER_THREAD)
        rows = self.rows()
        cap = next(row for row in rows if row.get('cap'))
        if rounds:
            self.set_counts(cap, '%12', rounds=rounds - 1, empty_rounds=1)
        cap.update(fields)
        self.file.write_text(json.dumps(rows))
        return cap

    def send_grant_and_stop_review(self):
        self.capped_worker(limit=5, grant_rounds=3, paused=True)
        token = review_links.grantable()['%13']['token']
        review_links.grant('%13', WORKER_THREAD, token)
        self.observe()
        self.send.assert_called_once()
        worker, prompt, _ = self.send.call_args.args
        self.assertEqual(worker, self.worker)
        self.assertIn('Mak allowed 2 more review rounds', prompt)
        sent_at = self.links()[0]['feedback_turn']['sent_at']
        self.assertTrue(review_links.remove('%13', '%12'))
        self.send.reset_mock()
        self.turn_source = server.review_turn_source
        self.scope = Mock(return_value={'commit': 'a' * 40, 'dirty': False})
        return sent_at, prompt

    def replacement_reviewer(self, *, new_tab):
        reviewer = dict(self.reviewer, id='%21', thread=PARENT_THREAD)
        self.entries = [self.worker, reviewer]
        self.states['%21'] = 'Idle'
        if new_tab:
            with (patch.object(delegate, 'new_window_after', return_value='%21'),
                  patch.object(delegate, 'write_prompt', return_value=self.file.parent / 'review.txt')):
                delegate.start(self.worker, {'agent': 'claude', 'review': 'new', 'message': ''},
                               str(self.file.parent), run=Mock())
        else:
            with patch.object(agent_tabs, 'live_status', self.status):
                agent_tabs.link_pair({'worker': '%13', 'reviewer': '%21'}, self.entries, self.reply)
        return reviewer

    def assert_grant_review_requested(self, reviewer, *, limit=7, mak_grants=1):
        self.send.assert_called_once()
        target, message, state = self.send.call_args.args
        self.assertEqual((target, state), (reviewer, 'Idle'))
        self.assertRegex(message, REVIEW_REQUEST)
        self.assertIn('a' * 40, message)
        link, = self.links()
        self.assertEqual((link.get('limit'), link.get('mak_grants')), (limit, mak_grants))
        self.assertNotIn('feedback_turn', link)
        self.assertNotIn('review_prompts', link)
        self.assertNotIn('review_turn_at', link)
        self.assertTrue(link['awaiting'])

    def test_grant_reviews_after_worker_starts_a_new_reviewer_mid_turn(self):
        sent, prompt = self.send_grant_and_stop_review()
        transcript = Path(self.worker['transcript'])

        def record(role, text, offset):
            return dict(codex(role, text), timestamp=datetime.fromtimestamp(int(sent) + offset, timezone.utc).isoformat())

        write_records(transcript, [record('user', prompt, 1)])
        self.states['%13'] = 'Working'
        reviewer = self.replacement_reviewer(new_tab=True)
        write_records(transcript, [record('assistant', 'Ready for review.', 2)], mode='a')
        with injected_prompts.track_send(self.worker, 'A later Tether relay.', 'tether') as delivery:
            write_records(transcript, [record('user', delivery, 3), record('assistant', 'Still ready.', 4)], mode='a')
        self.assertEqual(self.turn_source(self.worker), ('tether', int(sent) + 3, int(sent) + 4))
        self.observe(**{'%13': 'Idle'})
        self.assert_grant_review_requested(reviewer)
        self.observe()
        self.send.assert_called_once()

    def test_grant_reviews_after_worker_links_an_existing_reviewer_mid_turn(self):
        self.worker.update(agent='claude', registry='/r')
        sent, _ = self.send_grant_and_stop_review()
        self.states['%13'] = 'Working'
        reviewer = self.replacement_reviewer(new_tab=False)
        self.assertFalse(self.links()[0]['seen_working'])  # No watcher tick saw this link Working.
        started = int(sent) + 1
        write_records(Path(self.worker['transcript']), [
            claude('user', 'A scheduled prompt.', source='scheduled',
                   timestamp=datetime.fromtimestamp(started, timezone.utc).isoformat()),
            claude_final('Done.') | {'timestamp': datetime.fromtimestamp(started + 1, timezone.utc).isoformat()},
            CLAUDE_DONE,
        ])
        self.assertEqual(self.turn_source(self.worker), ('background', started, started + 1))
        self.observe(**{'%13': 'Idle'})
        self.assert_grant_review_requested(reviewer)

    def test_grant_turn_finished_between_held_ticks_stays_pending_for_review(self):
        self.bind()
        self.capped_worker(limit=5, grant_rounds=3, paused=True)
        self.assertTrue(review_links.hold('%13', '%12'))
        token = review_links.grantable()['%13']['token']
        review_links.grant('%13', WORKER_THREAD, token)
        self.observe()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.worker)
        sent_at = self.links()[0]['feedback_turn']['sent_at']
        self.send.reset_mock()
        self.turn_source = Mock(return_value=('background', sent_at + 1, sent_at + 2))

        self.observe()
        self.send.assert_not_called()
        self.assertTrue(self.links()[0]['seen_working'])
        self.assertNotIn('feedback_turn', self.links()[0])
        self.turn_source.return_value = 'review-notice'
        self.request_review()
        self.assertTrue(review_links.resume('%13', '%12'))
        self.observe()
        self.observe()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)

    def test_grant_does_not_review_the_old_commit_without_post_grant_work(self):
        self.worker.update(agent='claude', registry='/r')
        sent, _ = self.send_grant_and_stop_review()
        self.replacement_reviewer(new_tab=True)
        transcript = Path(self.worker['transcript'])
        started = int(sent) - 20
        for finished in (started + 1, int(sent) + 1):
            with self.subTest(finished=finished):
                write_records(transcript, [
                    claude('user', 'Old work.', timestamp=datetime.fromtimestamp(started, timezone.utc).isoformat()),
                    claude_final('Done.') | {'timestamp': datetime.fromtimestamp(finished, timezone.utc).isoformat()},
                    CLAUDE_DONE,
                ])
                self.assertEqual(self.turn_source(self.worker), ('user', started, finished))
                self.observe()
                self.send.assert_not_called()
                self.assertEqual(self.links()[0]['review_prompts'], [['review-grant', sent]])

        write_records(transcript, [])
        self.assertEqual(self.turn_source(self.worker), ('unknown', None, None))
        self.observe()
        self.send.assert_not_called()
        self.scope.assert_not_called()
        self.assertEqual(self.links()[0]['review_prompts'], [['review-grant', sent]])
        self.assertEqual(self.links()[0]['feedback_turn'], {'phase': 'pending', 'sent_at': sent})

    def test_grant_waits_on_a_finish_without_a_start_until_work_is_observed(self):
        self.worker.update(agent='claude', registry='/r')
        sent, _ = self.send_grant_and_stop_review()
        reviewer = self.replacement_reviewer(new_tab=True)
        transcript = Path(self.worker['transcript'])
        finished = int(sent) + 1
        reply = claude_final('Done.') | {'timestamp': datetime.fromtimestamp(finished, timezone.utc).isoformat()}
        write_records(transcript, [reply, CLAUDE_DONE])
        self.assertEqual(self.turn_source(self.worker), ('unknown', None, finished))
        self.observe()
        self.send.assert_not_called()
        self.assertEqual(self.links()[0]['review_prompts'], [['review-grant', sent]])

        self.observe(**{'%13': 'Working'})
        wakeup = {'type': 'system', 'subtype': 'scheduled_wakeup'}
        write_records(transcript, [wakeup, reply, CLAUDE_DONE])
        self.assertEqual(self.turn_source(self.worker), ('background', None, finished))
        self.observe(**{'%13': 'Idle'})
        self.send.assert_not_called()  # The worker went idle but the transcript still shows the same finish.
        self.assertEqual(self.links()[0]['feedback_turn'], {'phase': 'working', 'sent_at': sent})

        finished += 2
        reply['timestamp'] = datetime.fromtimestamp(finished, timezone.utc).isoformat()
        write_records(transcript, [wakeup, reply, CLAUDE_DONE])
        self.assertEqual(self.turn_source(self.worker), ('background', None, finished))
        self.observe()
        self.assert_grant_review_requested(reviewer)

    def test_mak_prompt_after_grant_restarts_the_cap_and_requests_review(self):
        self.worker.update(agent='claude', registry='/r')
        sent, _ = self.send_grant_and_stop_review()
        reviewer = self.replacement_reviewer(new_tab=True)
        self.observe(**{'%13': 'Working'})
        old_cap, = (row for row in self.rows() if row.get('cap'))
        self.assertTrue(old_cap['counts'])
        started = int(sent) + 1
        write_records(Path(self.worker['transcript']), [
            claude('user', 'Start the review over.', timestamp=datetime.fromtimestamp(started, timezone.utc).isoformat()),
            claude_final('Done.') | {'timestamp': datetime.fromtimestamp(started + 1, timezone.utc).isoformat()},
            CLAUDE_DONE,
        ])
        self.assertEqual(self.turn_source(self.worker), ('user', started, started + 1))
        self.observe(**{'%13': 'Idle'})
        self.assert_grant_review_requested(reviewer, limit=None, mak_grants=None)
        cap, = (row for row in self.rows() if row.get('cap'))
        self.assertNotEqual(cap['cap_reset'], old_cap['cap_reset'])
        self.assertFalse(cap.get('counts'))
        self.assertNotIn('grant_rounds', cap)

    def test_grant_stuck_in_the_store_resumes_when_the_watcher_restarts(self):
        sent, finished = 1000, 1010
        # An earlier backend already read this completion and kept the grant pending.
        self.file.write_text(json.dumps([
            dict(worker='%13', worker_thread=WORKER_THREAD, reviewer='%12', reviewer_thread=THREAD,
                 name='Fix the bug', agent='codex', created=1005, seen_working=True),
            dict(cap=True, worker='%13', worker_thread=WORKER_THREAD, name='Fix the bug', limit=7,
                 grant_rounds=5, mak_grants=1, counts={f'%12:{THREAD}': {'rounds': 5}},
                 feedback_turn={'phase': 'pending', 'sent_at': sent}, review_prompts=[['review-grant', sent]],
                 review_turn_at=finished),
        ]))
        spec = importlib.util.spec_from_file_location('restarted_review_links', review_links.__file__)
        restarted = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(restarted)
        restarted.FILE = self.file
        with own_time(restarted, time=self.clock, monotonic=self.clock):
            restarted.observe(self.entries, self.status, self.send, self.reply,
                              turn_source=lambda _: ('tether', 1007, finished),
                              scope=lambda _: {'commit': 'a' * 40, 'dirty': False}, turn_reply=self.turn_reply)
        self.assert_grant_review_requested(self.reviewer)

    def test_mak_grants_rounds_six_through_nine_in_two_steps(self):
        self.capped_worker(limit=5, grant_rounds=3, paused=True)
        self.add_parent()
        with patch.object(audit, '_folder', return_value=self.file.parent / 'audit'):
            for failed, limit in ((5, 7), (7, 9)):
                self.alert.reset_mock()
                state = review_links.grantable()['%13']
                self.assertEqual((state['rounds'], state['limit']), (failed, failed))
                self.assertEqual(review_links.grant('%13', WORKER_THREAD, state['token']), limit)
                self.observe()
                prompt = self.send.call_args.args[1]
                self.assertEqual(prompt, f'[Tether review] Mak allowed 2 more review rounds (limit {limit}). '
                                 'Fix the open findings from the last review, then stop and wait.')
                sent = self.links()[0]['feedback_turn']['sent_at']
                self.turn_source = Mock(return_value=('review-grant', sent + 1, sent + 2))
                self.observe()  # The grant turn ended between polls.
                self.assertTrue(self.links()[0]['awaiting'])
                self.finish_review(FINDINGS)
                self.assertNotIn('paused', self.links()[0])
                self.assertIn('Fix what it raises', self.send.call_args.args[1])
                self.turn_source.return_value = 'review-feedback'
                self.request_review()
                self.finish_review(FINDINGS)
                self.assert_mak_stop(rounds=limit)
                link = self.links()[0]
                self.assertEqual(link['rounds'] + link['empty_rounds'], limit)
                self.assertEqual(link['mak_grants'], (limit - 5) // 2)
            records = [json.loads(line) for path in audit._folder().glob('*.jsonl')
                       for line in path.read_text().splitlines()]
            grants = [record['detail'] for record in records if record['kind'] == 'review.grant']
            self.assertEqual(grants, [{'worker': '%13', 'reviewer': f'%12:{THREAD}', 'limit': limit}
                                      for limit in (7, 9)])

    def test_saved_cap_with_pending_grant_expires_after_its_own_limit(self):
        for age, kept in ((review_links.SAVED_CAP_TTL + 60, True), (review_links.GRANT_PENDING_TTL + 60, False)):
            with self.subTest(age=age):
                review_links.FILE.unlink(missing_ok=True)
                self.capped_worker(rounds=8, limit=5, grant_rounds=3, paused=True)
                review_links.close('%12')
                state = review_links.grantable()['%13']
                review_links.grant('%13', WORKER_THREAD, state['token'])
                rows = json.loads(review_links.FILE.read_text())
                for row in rows:
                    if row.get('saved_at'):
                        row['saved_at'] = time.time() - age
                review_links.FILE.write_text(json.dumps(rows))
                self.assertEqual(any(row.get('grant_pending') for row in review_links._read()), kept)

    def test_link_refusal_offers_the_grant_only_when_grant_accepts_it(self):
        # B629: a stale-approval cap refuses a link, and grant() refuses it too, so the error must not offer it.
        cases = (('round cap', dict(rounds=5), True),
                 ('stale approvals', dict(rounds=0, stale_rounds=review_links.MAX_ROUNDS), False))
        for label, counts, offered in cases:
            with self.subTest(cap=label):
                review_links.FILE.unlink(missing_ok=True)
                self.capped_worker(rounds=0)
                rows = self.rows()
                cap = next(row for row in rows if row.get('cap'))
                self.set_counts(cap, '%12', **counts)
                cap['paused'] = True
                self.file.write_text(json.dumps(rows))
                review_links.close('%12')
                with self.assertRaisesRegex(ValueError, 'reached the review round cap') as caught:
                    self.add(reviewer='%21', worker_thread=WORKER_THREAD, reset=False)
                self.assertEqual('2 more rounds' in str(caught.exception), offered)
                self.assertEqual('%13' in review_links.grantable(), offered)

    def test_saved_cap_can_receive_prompt_and_relink_after_grant(self):
        self.capped_worker(rounds=8, limit=5, grant_rounds=3, paused=True)
        review_links.close('%12')
        with self.assertRaisesRegex(ValueError, 'Mak can allow 2 more rounds'):
            self.add(reviewer='%21', worker_thread=WORKER_THREAD, reset=False)
        state = review_links.grantable()['%13']
        self.assertEqual(state['rounds'], 8)
        self.assertEqual(review_links.grant('%13', WORKER_THREAD, state['token']), 10)
        self.send.assert_not_called()
        self.worker['agent'] = 'claude'
        self.observe(entries=[self.worker], **{'%13': 'Working'})
        self.send.assert_not_called()
        self.send.side_effect = DraftError('unsent draft')
        self.observe(entries=[self.worker], **{'%13': 'Idle'})
        self.assertTrue(self.links()[0]['grant_pending'])
        self.send.side_effect = None
        self.observe(entries=[dict(self.worker, thread=THREAD)])
        self.assertEqual(self.send.call_count, 1)
        self.observe(entries=[self.worker])
        self.assertIn('No reviewer tab is linked:', self.send.call_args.args[1])
        self.assertTrue(self.send.call_args.args[1].endswith('/agent_tab_cli.py start --reviews-me.'))
        self.assertEqual(review_links._relay_source(self.send.call_args.args[1]), 'review-grant')
        self.assertNotIn('grant_pending', self.links()[0])
        self.observe(entries=[self.worker])
        self.assertEqual(self.send.call_count, 2)
        self.add(reviewer='%21', worker_thread=WORKER_THREAD, reset=False)
        self.assertEqual(review_links.reviewed_by(), {'%13': ['%21']})
        self.assertEqual((self.links()[0]['rounds'], self.links()[0]['limit']), (7, 10))

    def test_mak_grant_refusals_leave_cap_unchanged(self):
        stage = dict(pane='%11', thread=PARENT_THREAD, notice=FINDINGS, sent=True)
        for rounds, fields, reason in (
            (2, {}, 'not at the round cap'),
            (5, {'paused': review_links.UPGRADE_PAUSE}, 'upgrade'),
            (5, {'unreadable': True}, 'could not read'),
            (5, {'counts': {f'%12:{THREAD}': {'rounds': 5, 'stale_rounds': 3}},
                 'limit': 7, 'grant_rounds': 5, 'mak_grants': 1}, 'approvals could not be verified'),
            (5, {'parent_stage': stage}, 'feedback is being delivered'),
        ):
            with self.subTest(reason=reason):
                self.capped_worker(rounds, **fields)
                before = self.file.read_bytes()
                deliveries = {('%13', WORKER_THREAD): stage} if 'parent_stage' in fields else {}
                with patch.object(review_links, '_feedback_in_flight', deliveries):
                    self.assertEqual(review_links.grantable(), {})
                    with self.assertRaisesRegex(ValueError, reason):
                        review_links.grant('%13', WORKER_THREAD, 'bad token')
                self.assertEqual(self.file.read_bytes(), before)
        with self.assertRaisesRegex(ValueError, 'no review cap'):
            review_links.grant('%13', THREAD, 'bad token')

    def test_mak_grant_ends_parent_wait_and_refuses_replayed_token(self):
        stage = dict(pane='%11', thread=PARENT_THREAD, notice=FINDINGS, sent=False)
        self.capped_worker(4, paused=True, parent_stage=stage, parent_missing=1, escalate=FINDINGS)
        state = review_links.grantable()['%13']
        with self.assertRaisesRegex(ValueError, 'cap changed'):
            review_links.grant('%13', WORKER_THREAD, 'old token')
        self.assertEqual(review_links.grant('%13', WORKER_THREAD, state['token']), 6)
        self.assertFalse({'paused', 'parent_stage', 'parent_missing', 'escalate'} & self.links()[0].keys())
        before = self.file.read_bytes()
        with self.assertRaises(ValueError):
            review_links.grant('%13', WORKER_THREAD, state['token'])
        self.assertEqual(self.file.read_bytes(), before)

    def test_bound_grant_prompt_preserves_cap_and_mak_prompt_resets_it(self):
        for agent in REVIEW_TRANSCRIPT_AGENTS:
            with self.subTest(agent=agent):
                self.capped_worker(rounds=4, paused=True)
                self.send.reset_mock()
                self.worker['agent'] = agent
                self.worker['writable'] = True
                self.worker['transcript'] = str(self.file.parent / f'grant-{agent}.jsonl')
                if agent == 'claude':
                    self.worker['registry'] = '/r'
                self.turn_source = server.review_turn_source
                token = review_links.grantable()['%13']['token']
                review_links.grant('%13', WORKER_THREAD, token)
                self.observe()
                prompt = self.send.call_args.args[1]
                with injected_prompts.track_send(self.worker, prompt, 'review') as delivery:
                    self.write_worker_turn(delivery)
                self.assertEqual(self.turn_source(self.worker)[0], 'review-grant')
                self.request_review()
                self.assertEqual(self.links()[0]['mak_grants'], 1)
                self.assertTrue(self.links()[0]['awaiting'])
                self.finish_review(FINDINGS)
                with injected_prompts.track_send(self.worker, self.send.call_args.args[1], 'review') as delivery:
                    self.write_worker_turn(delivery, mode='w' if agent == 'antigravity' else 'a')
                self.request_review()
                self.write_worker_turn('Please start over.', mode='w' if agent == 'antigravity' else 'a')
                self.assertEqual(self.turn_source(self.worker)[0], 'user')
                self.request_review()
                self.assertFalse({'mak_grants', 'grant_rounds', 'limit', 'rounds'} & self.links()[0].keys())

    def test_reviewer_reply_returns_exact_feedback_once_and_next_turn_gets_reviewed(self):
        self.request_review()
        self.finish_review('  Needs a regression test.\n ')
        self.assertEqual(self.send.call_count, 2)
        self.send.assert_called_with(self.worker,
            '[Tether review] Feedback from the reviewer tab (%12):\n\n'
            'Needs a regression test.\n\nFix what it raises, then stop and wait.', 'Idle')
        self.reply.assert_called_with(self.reviewer)
        self.assertEqual(self.links()[0]['rounds'], 1)
        self.assertFalse(self.links()[0]['awaiting'])
        self.observe()
        self.observe()
        self.assertEqual(self.send.call_count, 2)
        self.request_review()
        self.assertEqual(self.send.call_count, 3)
        self.assertEqual(self.send.call_args.args[0], self.reviewer)

    def test_open_codex_feedback_turn_does_not_request_review_on_false_idle(self):
        self.request_review()
        self.finish_review()
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args.args[0], self.worker)
        self.send.reset_mock()
        self.observe(**{'%13': 'Working'})

        rows = self.rows()
        cap = next(row for row in rows if row.get('cap'))
        feedback = cap['feedback_turn']
        self.assertEqual(feedback['phase'], 'working')
        cap['review_prompts'] = [['review-feedback', feedback['sent_at']]]
        self.file.write_text(json.dumps(rows))
        self.turn_source = Mock(return_value='review-feedback')
        turn_open = Mock(side_effect=lambda entry: entry == self.worker)

        self.observe(turn_open=turn_open, **{'%13': 'Idle'})
        self.send.assert_not_called()
        current = next(row for row in self.rows() if row.get('cap'))
        for field in ('counts', 'feedback_turn', 'review_prompts'):
            self.assertEqual(current[field], cap[field], field)

        turn_open.side_effect = None
        turn_open.return_value = False
        self.observe(turn_open=turn_open)
        self.observe(turn_open=turn_open)
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertIn('finished a turn.', self.send.call_args.args[1])

    def test_invalid_turn_open_result_leaves_idle_unchanged(self):
        for turn_open in (Mock(side_effect=OSError('rollout unreadable')), Mock(return_value=1)):
            with self.subTest(turn_open=turn_open):
                self.add()
                self.send.reset_mock()
                self.observe(**{'%13': 'Working'})
                self.observe(turn_open=turn_open, **{'%13': 'Idle'})
                self.send.assert_called_once()
                self.assertEqual(self.send.call_args.args[0], self.reviewer)

    def test_open_codex_reviewer_turn_defers_reply_delivery(self):
        self.reviewer['agent'] = 'codex'
        self.request_review()
        self.send.reset_mock()
        self.reply.return_value = 'APPROVED'

        self.observe(turn_open=lambda entry: entry == self.reviewer)
        self.send.assert_not_called()
        self.assertTrue(self.links()[0]['awaiting'])

        self.observe(turn_open=lambda entry: False)
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.worker)

    def test_claude_compaction_during_feedback_preserves_the_review_cap(self):
        self.worker['agent'] = 'claude'
        self.turn_source = server.review_turn_source
        records = []
        self.enterContext(patch.object(server, 'notification_records', return_value=records))
        wall_clock = self.enterContext(own_time(review_links, time=Mock()))
        initial_time = datetime(2026, 11, 21, 1, 54, 30, tzinfo=timezone.utc).timestamp()
        limit = review_links.MAX_ROUNDS

        for origin in ('task_notification', 'human'):
            with self.subTest(turnOrigin=origin):
                self.file.write_text('[]')
                wall_clock.return_value = initial_time
                self.add(agent='claude', worker_thread=WORKER_THREAD)
                self.alert.reset_mock()
                records[:] = [claude('user', 'Fix the lock.', timestamp='2026-11-21T01:54:28Z'),
                              dict(claude_final('Fixed.'), timestamp='2026-11-21T01:54:29Z'), CLAUDE_DONE]
                self.request_review()
                self.finish_review(FINDINGS)
                self.assertEqual(self.links()[0]['rounds'], 1)
                for failed in range(2, limit + 1):
                    entry, feedback, _ = self.send.call_args.args
                    self.assertEqual(entry, self.worker)
                    self.assertIn('Fix what it raises, then stop and wait.', feedback)
                    sent_at = wall_clock.return_value
                    prompt = claude('user', f'\n\n<pasted_content id="e29c">\n{feedback}\n</pasted_content id="e29c">\n',
                                    timestamp=datetime.fromtimestamp(sent_at + 179, timezone.utc).isoformat())
                    summary = dict(COMPACT_SUMMARY, turnOrigin=origin,
                                   timestamp=datetime.fromtimestamp(sent_at + 2, timezone.utc).isoformat())
                    wall_clock.return_value = sent_at + 180
                    final = dict(claude_final('Fixed the review findings.'),
                                 timestamp=datetime.fromtimestamp(wall_clock.return_value, timezone.utc).isoformat())
                    records.extend([prompt, COMPACT_BOUNDARY, summary, final, CLAUDE_DONE])
                    self.request_review()
                    self.assertEqual(self.links()[0].get('rounds', 0), failed - 1)
                    self.finish_review(FINDINGS)
                    self.assertEqual(self.links()[0].get('rounds', 0), failed)
                self.assert_mak_stop(rounds=limit)
                self.assertEqual(review_links.paused(), {'%13': ['%12']})

    def test_claude_compaction_keeps_the_review_summary_source(self):
        self.worker['agent'] = 'claude'
        prompt = claude('user', f'{review_links.PARENT_SUMMARY}{FINDINGS}\n\n{review_links.PARENT_SUMMARY_END}',
                        timestamp='2026-11-21T01:57:29Z')
        records = [prompt, COMPACT_BOUNDARY, COMPACT_SUMMARY, claude_final('Open findings.'), CLAUDE_DONE]
        with patch.object(server, 'notification_records', return_value=records):
            self.assertEqual(server.review_turn_source(self.worker)[0], 'review-summary')

    def test_claude_pasted_review_feedback_keeps_its_source(self):
        self.worker['agent'] = 'claude'
        prompt = legacy_prompt(claude('user', '\n\n<pasted_content id="e29c">\n'
                                      '[Tether review] Feedback from the reviewer tab (%12):\n\n'
                                      f'{FINDINGS}\n\nFix what it raises, then stop and wait.\n'
                                      '</pasted_content id="e29c">\n'))
        with patch.object(server, 'notification_records', return_value=[prompt, claude_final('Fixed.'), CLAUDE_DONE]):
            self.assertEqual(server.review_turn_source(self.worker)[0], 'review-feedback')

    def test_review_turn_shorter_than_a_tick_is_seen_by_a_changed_reply(self):
        self.request_review()
        self.reply.return_value = 'Missing a test.'  # the reviewer never shows Working between ticks
        self.observe()
        self.send.assert_called_with(self.worker, '[Tether review] Feedback from the reviewer tab (%12):\n\n'
                                     'Missing a test.\n\nFix what it raises, then stop and wait.', 'Idle')
        self.assertFalse(self.links()[0]['awaiting'])

    def test_unchanged_idle_reviewer_gives_up_after_30_ticks(self):
        self.request_review()
        calls = self.send.call_count
        for _ in range(29):
            self.observe()
        self.assertTrue(self.links()[0]['awaiting'])
        self.observe()
        self.assertFalse(self.links()[0]['awaiting'])
        self.assertNotIn('reviewer_before', self.links()[0])
        self.assertEqual(self.send.call_count, calls)
        self.assertNotIn('stalled', self.links()[0])
        self.alert.assert_not_called()

    def test_feedback_is_stripped_without_cut_below_limit(self):
        self.request_review()
        self.finish_review(' \n' + 'x' * 4000 + '\n ')
        self.send.assert_called_with(self.worker,
            '[Tether review] Feedback from the reviewer tab (%12):\n\n'
            + 'x' * 4000 + '\n\nFix what it raises, then stop and wait.', 'Idle')

    def test_approved_reply_reaches_worker_with_exact_text(self):
        for reply in ('APPROVED', '  approved: all checks pass.\n', 'Approved with notes'):
            with self.subTest(reply=reply):
                self.add()
                self.send.reset_mock()
                self.request_review()
                self.finish_review(reply)
                self.assertEqual(self.send.call_count, 2)
                self.send.assert_called_with(self.worker,
                    '[Tether review] Approved by the reviewer tab (%12):\n\n'
                    + reply.strip() + '\n\nThe review is complete. Do the next step your instructions give '
                    'for an approved review, then stop.', 'Idle')
                self.assertFalse(self.links()[0]['awaiting'])
                self.assertTrue(self.links()[0]['approved_turn'])
                self.assertEqual(self.links()[0]['approved_before'], review_links._digest(self.reply(self.worker)))
                self.assertEqual(self.links()[0].get('rounds', 0), 0)

    def fail_to_limit(self, findings=FINDINGS):
        """Run reviews until the limit. Every review still finds a blocking problem."""
        for _ in range(review_links.MAX_ROUNDS):
            self.request_review()
            self.finish_review(findings)

    def add_parent(self, level=5, entry=None):
        if entry is None:
            entry = dict(id='%11', agent='codex', thread=PARENT_THREAD, writable=True)
            self.entries.append(entry)
            self.states['%11'] = 'Idle'
        self.level = Mock(return_value=level)
        self.parent = Mock(return_value=(entry['id'], entry['thread']))
        return entry

    def assert_mak_alert(self, rounds=3):
        self.alert.assert_called_once_with(
            'Review needs you',
            f'“Fix the bug”: the reviewer still found blocking problems after {rounds} rounds. '
            f'Tap Allow 2 more rounds in Tether. Answer in that tab to restart reviews. Open findings: “{FINDINGS}”',
            '%13',
        )

    def assert_mak_stop(self, rounds=3, reviewer='%12'):
        self.send.assert_called_with(
            self.worker,
            f'[Tether review] Stopped after {rounds} review rounds: the reviewer tab ({reviewer}) still finds '
            f'blocking problems. Do not fix them in this turn. Mak decides the next step.\n\n'
            f'Open findings:\n\n{FINDINGS}\n\nReply with a short list of the open findings and what you tried, '
            'then end with "Needs you: yes".',
            'Idle',
        )
        self.assert_mak_alert(rounds)
        link, = self.links()
        self.assertTrue(link['paused'])
        self.assertNotIn('parent_stage', link)

    def assert_parent_notice(self, entry, preview=FINDINGS, state='Idle'):
        cli = Path(review_links.__file__).resolve().with_name('agent_tab_cli.py')
        self.send.assert_called_with(
            entry,
            '[Tether review] “Fix the bug” (%13) still has blocking review findings after 3 rounds. '
            f'Open findings: “{preview}”\n\n'
            f'To allow 2 more rounds, send it the next step: python3 {cli} send --pane %13 "<what to fix>". '
            f'To hand it to Mak: python3 {cli} escalate --pane %13.',
            state,
        )

    def test_level_three_with_live_parent_uses_unchanged_mak_copy(self):
        self.add_parent(level=3)
        self.fail_to_limit()
        self.assert_mak_stop()
        self.level.assert_called_once_with(self.worker)
        self.parent.assert_not_called()

    def test_levels_four_and_five_send_only_to_the_worker_and_parent_at_round_three(self):
        for level in (4, 5):
            with self.subTest(level=level):
                self.file.write_text('[]')
                self.add()
                self.send.reset_mock()
                self.entries = [self.worker, self.reviewer]
                parent = self.add_parent(level=level)
                self.fail_to_limit()
                self.send.assert_any_call(
                    self.worker,
                    '[Tether review] 3 review rounds still found blocking problems. Your parent tab decides '
                    f'the next step. Do not fix them in this turn.\n\nOpen findings:\n\n{FINDINGS}\n\n'
                    'Reply with the open findings and what you tried. End with "Needs you: no" unless '
                    'a finding needs Mak (taste, new authority, or you disagree with the reviewer).',
                    'Idle',
                )
                self.assert_parent_notice(parent)
                link, = self.links()
                self.assertEqual(link['rounds'], 3)
                self.assertTrue(link['paused'])
                self.assertFalse(link['awaiting'])
                self.assertEqual(link['parent_stage'], dict(pane='%11', thread=PARENT_THREAD,
                                                           notice=FINDINGS, sent=True))
                self.request_review()  # The worker answers the findings.
                self.assertEqual(self.send.call_count, 7)
                self.alert.assert_not_called()
                self.level.assert_called_once_with(self.worker)
                self.parent.assert_called_once_with(self.worker)

    def test_parent_notice_retries_busy_draft_and_send_gap_then_sends_once(self):
        parent = self.add_parent()
        self.states['%11'] = 'Working'
        findings = 'Some\n' + 'x' * 400
        self.fail_to_limit(findings)
        self.assertFalse(self.links()[0]['parent_stage']['sent'])
        self.assertEqual(self.send.call_count, 6)
        review_links._last_sent['%11'] = self.clock.return_value
        self.observe(elapsed=5, **{'%11': 'Idle'})
        self.assertEqual(self.send.call_count, 6)
        self.send.side_effect = DraftError('Keep the draft.')
        self.observe(elapsed=1)
        self.assertFalse(self.links()[0]['parent_stage']['sent'])
        self.send.side_effect = None
        self.observe()
        self.assert_parent_notice(parent, preview='Some ' + 'x' * 295 + '…')
        self.assertTrue(self.links()[0]['parent_stage']['sent'])
        self.observe()
        self.assertEqual(self.send.call_count, 8)
        self.alert.assert_not_called()

    def test_unconfirmed_parent_notice_stays_pending_without_retry(self):
        parent = self.add_parent()
        self.states['%11'] = 'Working'
        self.fail_to_limit()
        self.send.reset_mock()
        failure = DeliveryUncertain()
        self.send.side_effect = [failure, None]
        self.observe(**{'%11': 'Idle'})
        for _ in range(review_links.LOSS_TICKS + 1):
            self.observe()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], parent)
        stage = self.links()[0]['parent_stage']
        self.assertFalse(stage['sent'])
        self.assertEqual(stage['delivery_error'], str(failure))
        self.alert.assert_called_once()
        self.assertIn(str(failure), self.alert.call_args.args[1])

    def test_parent_notice_refused_by_the_terminal_goes_to_mak(self):
        for error in (RuntimeError('Pane too small.'), DraftError('Keep the draft.')):
            with self.subTest(error=type(error).__name__):
                self.file.write_text('[]')
                self.add()
                self.alert.reset_mock()
                self.send.side_effect = None
                self.entries = [self.worker, self.reviewer]
                parent = self.add_parent()
                self.send.side_effect = lambda entry, *args: (_ for _ in ()).throw(error) if entry is parent else None
                self.fail_to_limit()  # the first refusal comes on the limit tick
                for _ in range(review_links.LOSS_TICKS - 2):
                    self.observe(elapsed=review_links.SEND_GAP)
                self.alert.assert_not_called()
                self.assertEqual(self.links()[0]['parent_stage']['failed'], review_links.LOSS_TICKS - 1)
                self.observe(elapsed=review_links.SEND_GAP)  # the last refusal
                self.observe(elapsed=review_links.SEND_GAP)
                self.assert_mak_alert()
                link, = self.links()
                self.assertTrue(link['paused'])
                self.assertNotIn('parent_stage', link)

    def test_working_claude_parent_can_receive_notice(self):
        parent = self.add_parent()
        parent['agent'] = 'claude'
        self.states['%11'] = 'Working'
        self.fail_to_limit()
        self.assert_parent_notice(parent, state='Working')
        self.assertTrue(self.links()[0]['parent_stage']['sent'])

    def test_parent_can_grant_two_rounds_before_or_after_the_findings_reply(self):
        for summary_finished in (False, True):
            with self.subTest(summary_finished=summary_finished):
                self.add()
                self.alert.reset_mock()
                self.entries = [self.worker, self.reviewer]
                parent = self.add_parent()
                self.turn_source = Mock(return_value='user')
                self.fail_to_limit()
                if summary_finished:
                    self.request_review()
                self.assertTrue(review_links.agent_prompt('%13', parent['id'], parent['thread']))
                link, = self.links()
                self.assertEqual((link['rounds'], link['limit']), (3, 5))
                self.assertNotIn('parent_stage', link)
                self.assertNotIn('paused', link)
                if not summary_finished:
                    summary = next(call.args[1] for call in reversed(self.send.call_args_list)
                                   if call.args[0] == self.worker)
                    records = [legacy_prompt(codex('user', summary)), codex('assistant', 'Open findings.')]
                    self.turn_source = server.review_turn_source
                    with patch.object(server, 'notification_records', return_value=records):
                        self.request_review()
                    self.assertFalse(self.links()[0]['awaiting'])
                self.request_review()
                self.assertTrue(self.links()[0]['awaiting'])
                self.finish_review()
                self.assertEqual(self.links()[0]['rounds'], 4)
                self.assertIn('Fix what it raises', self.send.call_args.args[1])
                self.request_review()
                self.finish_review(FINDINGS)
                self.assert_mak_stop(rounds=5)
                self.assertEqual(self.links()[0]['rounds'], 5)
                review_links.agent_prompt('%13', parent['id'], parent['thread'])
                self.request_review()
                self.assertTrue(self.links()[0]['paused'])
                self.assertEqual(self.links()[0]['limit'], 5)
                self.assertEqual(self.links()[0]['rounds'], 5)
                self.assert_mak_alert(rounds=5)

    def test_parent_can_grant_as_soon_as_it_receives_notice(self):
        parent = self.add_parent()
        self.send.side_effect = lambda entry, *_: (
            review_links.agent_prompt('%13', parent['id'], parent['thread']) if entry == parent else None)
        self.fail_to_limit()
        link, = self.links()
        self.assertEqual(link['limit'], 5)
        self.assertNotIn('paused', link)
        self.assertNotIn('parent_stage', link)

    def test_parent_grant_during_watcher_tick_keeps_the_observed_working_turn(self):
        parent = self.add_parent()
        self.fail_to_limit()
        self.request_review()  # the findings summary ends before the next step starts
        status = self.status.side_effect

        def grant_during_status(entry):
            if entry == self.worker:
                review_links.agent_prompt('%13', parent['id'], parent['thread'])
            return status(entry)

        self.status.side_effect = grant_during_status
        self.observe(**{'%13': 'Working'})
        self.status.side_effect = status
        self.observe(**{'%13': 'Idle'})
        self.assertTrue(self.links()[0]['awaiting'])
        self.assertEqual(self.links()[0]['rounds'], 3)
        self.alert.assert_not_called()

    def test_grant_during_first_summary_idle_keeps_the_next_turn_reviewable(self):
        parent = self.add_parent()
        self.fail_to_limit()
        summary = next(call.args[1] for call in reversed(self.send.call_args_list) if call.args[0] == self.worker)
        records = [legacy_prompt(codex('user', summary)), codex('assistant', 'Open findings.')]
        self.turn_source = server.review_turn_source
        self.enterContext(patch.object(server, 'notification_records', return_value=records))
        self.observe(**{'%13': 'Working'})
        status = self.status.side_effect

        def grant_on_idle(entry):
            if entry == self.worker:
                review_links.agent_prompt('%13', parent['id'], parent['thread'])
            return status(entry)

        self.status.side_effect = grant_on_idle
        self.observe(**{'%13': 'Idle'})
        self.status.side_effect = status
        self.assertFalse(self.links()[0]['awaiting'])
        self.assertEqual((self.links()[0]['rounds'], self.links()[0]['limit']), (3, 5))
        self.assertNotIn('paused', self.links()[0])
        self.observe()
        self.assertFalse(self.links()[0]['awaiting'])
        records.extend([codex('user', 'Fix the missing lock.'), codex('assistant', 'Fixed the lock.')])
        self.request_review()
        self.assertTrue(self.links()[0]['awaiting'])
        self.finish_review()
        self.assertEqual(self.links()[0]['rounds'], 4)

    def test_grant_while_the_findings_summary_is_working_reviews_only_the_next_turn(self):
        for agent, message in (('claude', claude), ('codex', codex)):
            with self.subTest(agent=agent):
                self.add()
                self.entries = [self.worker, self.reviewer]
                parent = self.add_parent()
                self.worker['agent'] = agent
                if agent == 'codex':
                    self.work_mark = Mock(return_value='same tree')
                    self.request_review()
                    self.finish_review()
                self.fail_to_limit()
                failed = 4 if agent == 'codex' else 3
                summary = next(call.args[1] for call in reversed(self.send.call_args_list)
                               if call.args[0] == self.worker)
                if agent == 'claude':
                    records = [legacy_prompt({'type': 'attachment', 'attachment': {'type': 'queued_command', 'prompt': summary}})]
                else:
                    records = [legacy_prompt({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': summary}})]
                    self.work_mark.return_value = 'changed tree'
                self.turn_source = server.review_turn_source
                with patch.object(server, 'notification_records', return_value=records):
                    self.observe(**{'%13': 'Working'})
                    review_links.agent_prompt('%13', parent['id'], parent['thread'])
                    records.append(message('assistant', 'Open findings.'))
                    self.send.reset_mock()
                    self.observe(**{'%13': 'Idle'})
                    self.send.assert_not_called()
                    self.assertFalse(self.links()[0]['awaiting'])
                    self.assertEqual(sum(self.links()[0].get(key, 0) for key in ('rounds', 'empty_rounds')), failed)
                    records.extend([message('user', 'Fix the missing lock.'), message('assistant', 'Fixed the lock.')])
                    self.request_review()
                    self.assertTrue(self.links()[0]['awaiting'])
                    self.finish_review(FINDINGS)
                    self.assertEqual(sum(self.links()[0].get(key, 0) for key in ('rounds', 'empty_rounds')), failed + 1)
                    if failed == 4:
                        self.assert_mak_stop(rounds=5)

    def test_findings_summary_keeps_the_grant_after_watcher_memory_is_lost(self):
        parent = self.add_parent()
        self.fail_to_limit()
        summary = next(call.args[1] for call in reversed(self.send.call_args_list) if call.args[0] == self.worker)
        records = [legacy_prompt(codex('user', summary))]
        self.turn_source = server.review_turn_source
        self.states['%13'] = 'Working'
        review_links.agent_prompt('%13', parent['id'], parent['thread'])
        review_links._last_sent.clear()  # the persisted cap survives a watcher restart
        with patch.object(server, 'notification_records', return_value=records):
            self.observe()
            later = time.time() + review_links.AGENT_PROMPT_TTL + 1
            with patch.object(review_links.time, 'time', return_value=later):
                records.append(codex('assistant', 'Open findings.'))
                self.observe(**{'%13': 'Idle'})
                self.assertFalse(self.links()[0]['awaiting'])
                records.extend([codex('user', 'Fix the missing lock.'), codex('assistant', 'Fixed the lock.')])
                self.request_review()
                self.finish_review()
                self.assertEqual(self.links()[0]['rounds'], 4)

    def test_mak_prompt_queued_during_stopped_summary_reviews_only_the_next_turn(self):
        for agent, message in (('claude', claude), ('codex', codex)):
            with self.subTest(agent=agent):
                self.add()
                self.alert.reset_mock()
                self.worker['agent'] = agent
                self.fail_to_limit()
                summary = self.send.call_args.args[1]
                records = [legacy_prompt(message('user', summary))]
                self.turn_source = server.review_turn_source
                with patch.object(server, 'notification_records', return_value=records):
                    self.observe(**{'%13': 'Working'})
                    records.append(message('assistant', 'Open findings.'))
                    self.send.reset_mock()
                    self.observe(**{'%13': 'Idle'})
                    self.send.assert_not_called()
                    self.assertTrue(self.links()[0]['paused'])
                    records.extend([message('user', 'Fix the missing lock.'), message('assistant', 'Fixed the lock.')])
                    self.request_review()
                    self.assertTrue(self.links()[0]['awaiting'])
                    self.finish_review()
                    self.assertEqual(self.links()[0]['rounds'], 1)

    def test_clipped_findings_summary_cannot_spend_a_granted_round(self):
        hook = {'type': 'attachment', 'attachment': {'type': 'hook_blocking_error', 'hookName': 'Stop'}}
        for agent, message, prefix in (('claude', claude, []), ('claude', claude, [hook]), ('codex', codex, [])):
            with self.subTest(agent=agent, hook=bool(prefix)):
                self.add()
                self.entries = [self.worker, self.reviewer]
                self.worker['agent'] = agent
                parent = self.add_parent()
                self.fail_to_limit()
                self.turn_source = server.review_turn_source
                self.observe(**{'%13': 'Working'})
                review_links.agent_prompt('%13', parent['id'], parent['thread'])
                self.send.reset_mock()
                records = [*prefix, message('assistant', 'Open findings.')]
                with patch.object(server, 'notification_records', return_value=records):
                    self.observe(**{'%13': 'Idle'})
                    self.send.assert_not_called()
                    self.assertEqual(self.links()[0]['rounds'], 3)
                    records[:] = [message('user', 'Fix the lock.'), message('assistant', 'Fixed.')]
                    self.request_review()
                    self.finish_review()
                    self.assertEqual(self.links()[0]['rounds'], 4)
                    records[:] = [message('user', 'Review feedback.'), message('assistant', 'Fixed.')]
                    self.request_review()  # the turn that follows the review feedback
                    self.finish_review()
                    self.assertEqual(self.links()[0]['rounds'], 5)
                    self.request_review()  # the turn that reports the remaining findings to Mak
                    records[:] = [message('user', 'Mak starts another task.'), message('assistant', 'Done.')]
                    self.request_review()
                    self.finish_review()
                    self.assertEqual(self.links()[0]['rounds'], 1)

    def test_parent_grant_cannot_come_from_another_pane_or_a_different_thread(self):
        self.add_parent()
        self.turn_source = Mock(return_value='user')
        self.fail_to_limit()
        self.request_review()
        for sender, thread in (('%14', PARENT_THREAD), ('%11', THREAD)):
            with self.subTest(sender=sender, thread=thread):
                review_links.agent_prompt('%13', sender, thread)
                self.request_review()
                link, = self.links()
                self.assertTrue(link['paused'])
                self.assertIn('parent_stage', link)
                self.assertNotIn('limit', link)
        self.alert.assert_not_called()

    def test_parent_grant_while_unlinked_preserves_the_five_round_cap_on_relink(self):
        for prior, remaining, reviewer in ((3, 2, '%12'), (4, 1, '%12'), (4, 1, '%21')):
            with self.subTest(prior=prior, reviewer=reviewer):
                self.file.write_text('[]')
                self.add()
                self.entries = [self.worker, self.reviewer]
                self.alert.reset_mock()
                parent = self.add_parent()
                self.fail_to_limit()
                self.request_review()  # finish the summary
                if prior == 4:
                    link, = self.links()
                    link['empty_rounds'] = 1
                    self.file.write_text(json.dumps([link]))
                self.assertTrue(review_links.remove('%13', '%12'))
                self.assertEqual(review_links.reviewed_by(), {})
                self.assertEqual(review_links.paused(), {})
                for sender, thread, worker_thread in (('%15', parent['thread'], WORKER_THREAD),
                                                       (parent['id'], THREAD, WORKER_THREAD),
                                                       (parent['id'], parent['thread'], THREAD)):
                    review_links.agent_prompt('%13', sender, thread, worker_thread=worker_thread)
                    with self.assertRaisesRegex(ValueError, 'Mak or the parent'):
                        self.add(worker_thread=WORKER_THREAD, reset=False)
                review_links.agent_prompt('%13', parent['id'], parent['thread'], worker_thread=WORKER_THREAD)
                if reviewer != '%12':
                    self.entries.append(dict(self.reviewer, id=reviewer))
                    self.states[reviewer] = 'Idle'
                self.add(reviewer=reviewer, worker_thread=WORKER_THREAD, reset=False)
                self.assertEqual(self.links()[0]['grant_rounds'], prior)
                self.assertEqual(sum(self.links()[0].get(field, 0) for field in review_links.COUNTS), 5 - remaining)
                for _ in range(remaining):
                    self.request_review()
                    self.reply.return_value = FINDINGS
                    self.observe(**{reviewer: 'Working'})
                    self.observe(**{reviewer: 'Idle'})
                self.assertIn('Stopped after 5 review rounds', self.send.call_args.args[1])
                self.assert_mak_alert(5)
                self.assertTrue(self.links()[0]['paused'])
                self.assertEqual(self.links()[0].get('rounds', 0) + self.links()[0].get('empty_rounds', 0), 5)
                self.assertTrue(review_links.remove('%13'))
                with self.assertRaisesRegex(ValueError, 'Mak or the parent'):
                    self.add(worker_thread=WORKER_THREAD, reset=False)

    def test_paused_cap_survives_reviewer_close_and_expiry(self):
        for reviewer in ('%12', '%21'):
            for close in (False, True):
                with self.subTest(reviewer=reviewer, close=close):
                    self.file.write_text('[]')
                    self.add()
                    self.fail_to_limit()
                    if close:
                        review_links.close('%12')
                    else:
                        self.assertTrue(review_links.remove('%13'))
                        review_links.close('%12')
                    record, = self.links()
                    later = record['saved_at'] + review_links.SAVED_CAP_TTL + 1
                    with own_time(review_links, time=lambda: later):
                        with self.assertRaisesRegex(ValueError, 'Mak or the parent'):
                            self.add(reviewer=reviewer, worker_thread=WORKER_THREAD, reset=False)
                        review_links.close('%13')
                        self.add(reviewer=reviewer, worker_thread=WORKER_THREAD, reset=False)
                    link, = self.links()
                    self.assertNotIn('rounds', link)

    def test_saved_counts_follow_the_reviewer_pane_and_thread_on_relink(self):
        for counts in ((3, 1), (1, 3)):
            with self.subTest(counts=counts):
                self.file.write_text('[]')
                self.add(worker_thread=WORKER_THREAD)
                self.add(reviewer='%21', worker_thread=WORKER_THREAD, reset=False)
                rows = self.rows()
                cap = next(row for row in rows if row.get('cap'))
                cap.update(limit=5, grant_rounds=3)
                self.set_counts(cap, '%12', rounds=counts[0], empty_rounds=counts[1])
                self.file.write_text(json.dumps(rows))
                review_links.remove('%13')
                record, = self.links()
                self.assertEqual((record['rounds'], record['empty_rounds']), counts)
                self.assertEqual((record['limit'], record['grant_rounds']), (5, 3))
                for reviewer, thread in (('%22', THREAD), ('%12', PARENT_THREAD), ('%12', THREAD)):
                    self.add(reviewer=reviewer, reviewer_thread=thread, worker_thread=WORKER_THREAD, reset=False)
                    link, = self.links()
                    self.assertEqual((link.get('rounds', 0), link.get('empty_rounds', 0)), counts)
                    self.assertEqual((link['limit'], link['grant_rounds']), (5, 3))
                    review_links.remove('%13', reviewer)

    def test_saved_cap_budget_evicts_unpaused_records_first(self):
        with patch.object(review_links, 'MAX_SAVED_CAPS', 2, create=True), \
                own_time(review_links, time=iter(range(1000, 1100)).__next__):
            for pane, rounds in (('%13', 3), ('%20', 1), ('%21', 2)):
                self.add(worker=pane, worker_thread=WORKER_THREAD)
                links = self.links()
                links[-1].update(rounds=rounds, paused=rounds == 3)
                self.file.write_text(json.dumps(links))
                self.assertTrue(review_links.remove(pane))
            self.assertEqual({link['worker'] for link in self.links()}, {'%13', '%21'})
            with self.assertRaisesRegex(ValueError, 'Mak or the parent'):
                self.add(worker_thread=WORKER_THREAD, reset=False)
            later = max(link['saved_at'] for link in self.links()) + review_links.SAVED_CAP_TTL
            with own_time(review_links, time=lambda: later):
                self.add(worker='%21', worker_thread=WORKER_THREAD, reset=False)
            self.assertNotIn('rounds', self.links()[-1])

    def test_full_saved_cap_store_accepts_live_links_and_evicts_oldest_paused_cap(self):
        self.file.write_text('[]')
        with patch.object(review_links, 'MAX_SAVED_CAPS', 2), \
                own_time(review_links, time=iter(range(1000, 1100)).__next__):
            for pane in ('%20', '%21', '%22'):
                self.add(worker=pane, worker_thread=WORKER_THREAD, reset=False)
                links = self.links()
                links[-1].update(rounds=3, paused=True)
                self.file.write_text(json.dumps(links))
                if pane == '%22':
                    self.assertEqual(review_links.reviewed_by(), {'%22': ['%12']})
                    self.assertEqual(len(self.links()), 3)
                self.assertTrue(review_links.remove(pane))
            self.assertEqual({link['worker'] for link in self.links()}, {'%21', '%22'})
            for pane in ('%21', '%22'):
                with self.assertRaisesRegex(ValueError, 'Mak or the parent'):
                    self.add(worker=pane, worker_thread=WORKER_THREAD, reset=False)
            self.add(worker='%20', worker_thread=WORKER_THREAD, reset=False)
            self.assertEqual(review_links.reviewed_by(), {'%20': ['%12']})

    def test_expired_saved_caps_cannot_raise_the_count_of_duplicate_rows(self):
        for second_age in (0, review_links.SAVED_CAP_TTL + 1):
            with self.subTest(second_age=second_age), own_time(review_links, time=lambda: 100_000):
                rows = [dict(worker='%13', worker_thread=WORKER_THREAD,
                             saved_at=99_999 - review_links.SAVED_CAP_TTL, rounds=4, limit=5, grant_rounds=3),
                        dict(worker='%13', worker_thread=WORKER_THREAD,
                             saved_at=100_000 - second_age, empty_rounds=1)]
                self.file.write_text(json.dumps(rows))
                self.add(worker_thread=WORKER_THREAD, reset=False)
                link, = self.links()
                self.assertNotIn('rounds', link)
                self.assertEqual(link.get('empty_rounds', 0), 0 if second_age else 1)

    def test_below_cap_relink_continues_from_the_saved_round_count(self):
        for _ in range(2):
            self.request_review()
            self.finish_review()
        self.assertTrue(review_links.remove('%13', '%12'))
        self.add(worker_thread=WORKER_THREAD, reset=False)
        self.assertEqual(self.links()[0]['rounds'], 2)
        self.request_review()
        self.finish_review(FINDINGS)
        self.assert_mak_stop()

    def test_relinking_the_reviewer_during_a_feedback_turn_keeps_the_round_count(self):
        # B281: the turn that acts on feedback is not Mak's restart, also when the reviewer is relinked during it.
        for agent, relink_while_working in product(('codex', 'claude'), (True, False)):
            with self.subTest(agent=agent, relink_while_working=relink_while_working):
                self.file.write_text('[]')
                self.worker['agent'] = agent
                self.states.update({'%13': 'Idle', '%12': 'Idle'})
                self.send.reset_mock()
                self.alert.reset_mock()
                self.add(worker_thread=WORKER_THREAD, reset=False)
                for _ in range(2):
                    self.request_review()
                    self.finish_review()
                if relink_while_working:
                    self.observe(**{'%13': 'Working'})  # the worker acts on the second findings
                    self.observe()
                self.assertTrue(review_links.remove('%13', '%12'))
                self.add(worker_thread=WORKER_THREAD, reset=False)
                self.assertEqual(self.links()[0]['rounds'], 2)
                self.observe(**{'%13': 'Working'})  # the new link sees the feedback turn run
                self.observe(**{'%13': 'Idle'})  # the feedback turn ends; the new link asks for review 3
                self.assertEqual(self.links()[0]['rounds'], 2)
                self.finish_review(FINDINGS)
                self.assert_mak_stop()

    def test_replacement_reviewer_continues_at_round_three_in_either_order(self):
        for stop, limit in (('before add', 3), ('before add', 5), ('after add', 3), ('close after add', 3)):
            with self.subTest(stop=stop, limit=limit):
                self.file.write_text('[]')
                self.entries = [self.worker, self.reviewer, dict(self.reviewer, id='%21')]
                self.states.update({'%13': 'Idle', '%12': 'Idle', '%21': 'Idle'})
                self.turn_source = None
                self.level = lambda _: limit
                self.add(worker_thread=WORKER_THREAD, reset=False)
                for _ in range(2):
                    self.request_review()
                    self.finish_review()
                    self.turn_source = lambda _: 'review-feedback'
                self.assert_one_cap(2)
                if limit == 5:
                    rows = self.rows()
                    next(row for row in rows if row.get('cap')).update(limit=5, grant_rounds=3)
                    self.file.write_text(json.dumps(rows))

                if stop == 'before add':
                    self.assertTrue(review_links.remove('%13', '%12'))
                self.add(reviewer='%21', worker_thread=WORKER_THREAD, reset=False)
                if stop == 'after add':
                    self.assertTrue(review_links.remove('%13', '%12'))
                if stop == 'close after add':
                    review_links.close('%12')

                self.alert.reset_mock()
                for rounds in range(3, limit + 1):
                    self.request_review()
                    self.send.reset_mock()
                    self.reply.return_value = FINDINGS
                    self.observe(**{'%21': 'Working'})
                    self.observe(**{'%21': 'Idle'})
                    if rounds == limit:
                        self.assert_mak_stop(rounds, reviewer='%21')
                    else:
                        self.send.assert_called_once()
                        self.assertIn('Feedback from the reviewer tab (%21)', self.send.call_args.args[1])
                        self.alert.assert_not_called()
                    self.assert_one_cap(rounds, reviewer='%21')

    def test_overlapping_reviewers_keep_separate_counts_until_only_one_remains(self):
        for own_count in (0, 1):
            with self.subTest(own_count=own_count):
                self.file.write_text('[]')
                for pane in ('%12', '%21', '%22'):
                    self.add(reviewer=pane, worker_thread=WORKER_THREAD, reset=False)
                self.entries = [self.worker, self.reviewer, *(dict(self.reviewer, id=pane) for pane in ('%21', '%22'))]
                self.states.update({'%21': 'Idle', '%22': 'Idle'})
                rows = self.rows()
                cap = next(row for row in rows if row.get('cap'))
                self.set_counts(cap, '%12', rounds=2)
                if own_count:
                    self.set_counts(cap, '%21', rounds=own_count)
                self.file.write_text(json.dumps(rows))

                review_links.remove('%13', '%12')
                self.observe()
                by_reviewer = {link['reviewer']: link.get('rounds', 0) for link in self.links()}
                self.assertEqual(by_reviewer, {'%21': own_count, '%22': 0})
                self.assert_one_cap(2)

                review_links.remove('%13', '%22')
                self.observe()
                cap, = (row for row in self.rows() if row.get('cap'))
                self.assertEqual(cap['counts'], {f'%21:{THREAD}': {'rounds': 2 + own_count}})

    def test_granted_replacement_folds_all_counts_and_their_restart_baselines(self):
        self.add(worker_thread=WORKER_THREAD)
        self.add(reviewer='%22', worker_thread=WORKER_THREAD, reset=False)
        rows = self.rows()
        cap = next(row for row in rows if row.get('cap'))
        cap.update(limit=5, grant_rounds=3)
        self.set_counts(cap, '%12', rounds=3, stale_rounds=1)
        self.set_counts(cap, '%22', empty_rounds=2)
        self.set_counts(cap.setdefault('restart', {}), '%12', rounds=2, stale_rounds=1)
        self.set_counts(cap['restart'], '%22', empty_rounds=2)
        self.file.write_text(json.dumps(rows))
        review_links.remove('%13')

        self.add(reviewer='%21', worker_thread=WORKER_THREAD, reset=False)
        cap, = (row for row in self.rows() if row.get('cap'))
        self.assertEqual(cap['counts'], {f'%21:{THREAD}': {'rounds': 3, 'empty_rounds': 2, 'stale_rounds': 1}})
        self.assertEqual(cap['restart']['counts'],
                         {f'%21:{THREAD}': {'rounds': 2, 'empty_rounds': 2, 'stale_rounds': 1}})
        self.assertEqual(review_links.paused(), {'%13': ['%21']})

    def test_replacement_without_counts_takes_the_largest_stale_run_and_its_baseline(self):
        self.add(worker_thread=WORKER_THREAD)
        self.add(reviewer='%22', worker_thread=WORKER_THREAD, reset=False)
        rows = self.rows()
        cap = next(row for row in rows if row.get('cap'))
        cap.update(limit=5, grant_rounds=3)
        self.set_counts(cap, '%12', rounds=3, stale_rounds=1)
        self.set_counts(cap, '%22', empty_rounds=1, stale_rounds=2)
        self.set_counts(cap.setdefault('restart', {}), '%12', rounds=2, stale_rounds=1)
        self.set_counts(cap['restart'], '%22', empty_rounds=1)
        self.file.write_text(json.dumps(rows))
        review_links.remove('%13')

        self.add(reviewer='%21', worker_thread=WORKER_THREAD, reset=False)
        cap, = (row for row in self.rows() if row.get('cap'))
        self.assertEqual(cap['counts'], {f'%21:{THREAD}': {'rounds': 3, 'empty_rounds': 1, 'stale_rounds': 2}})
        self.assertEqual(cap['restart']['counts'], {f'%21:{THREAD}': {'rounds': 2, 'empty_rounds': 1}})

    def count_one_overlapping_review(self, **first_counts):
        self.add(worker_thread=WORKER_THREAD)
        rows = self.rows()
        self.set_counts(next(row for row in rows if row.get('cap')), '%12', **first_counts)
        self.file.write_text(json.dumps(rows))
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Idle'
        self.turn_source = lambda _: 'review-feedback'
        self.add(reviewer='%21', worker_thread=WORKER_THREAD, reset=False)
        self.assertTrue(review_links.hold('%13', '%12'))
        self.request_review()
        self.reply.return_value = FINDINGS
        self.observe(**{'%21': 'Working'})
        self.observe(**{'%21': 'Idle'})
        self.assert_one_cap(1, reviewer='%21')

    def test_stopping_overlapping_reviewer_pauses_at_three_without_more_feedback(self):
        self.count_one_overlapping_review(rounds=2)
        self.request_review()
        self.assertTrue(next(link for link in self.links() if link['reviewer'] == '%21')['awaiting'])
        self.assertTrue(review_links.remove('%13', '%12'))

        cap, = (row for row in self.rows() if row.get('cap'))
        self.assertEqual(cap['counts'], {f'%21:{THREAD}': {'rounds': 3}})
        self.assertEqual(review_links.paused(), {'%13': ['%21']})
        self.send.reset_mock()
        self.observe(**{'%21': 'Working'})
        self.observe(**{'%21': 'Idle'})
        self.request_review()
        self.send.assert_not_called()
        self.alert.assert_called_once_with(
            'Review paused', '“Fix the bug” reached the round limit (3 rounds). '
            'Tap Allow 2 more rounds in Tether or answer in that tab to restart reviews.', '%13')

    def test_closing_overlapping_reviewer_keeps_empty_rounds_separate_and_stops_on_next_findings(self):
        self.count_one_overlapping_review(rounds=1, empty_rounds=1)
        review_links.close('%12')
        cap, = (row for row in self.rows() if row.get('cap'))
        self.assertEqual(cap['counts'], {f'%21:{THREAD}': {'rounds': 2, 'empty_rounds': 1}})
        self.assertEqual(review_links.paused(), {})

        self.request_review()
        self.send.reset_mock()
        self.reply.return_value = FINDINGS
        self.observe(**{'%21': 'Working'})
        self.observe(**{'%21': 'Idle'})
        self.assert_mak_stop(reviewer='%21')
        self.assert_one_cap(3, reviewer='%21')
        self.request_review()
        self.send.assert_called_once()
        self.assert_mak_alert()

    def test_stopping_overlapping_reviewer_pauses_at_five_and_still_accepts_a_grant(self):
        self.add(worker_thread=WORKER_THREAD)
        self.add(reviewer='%21', worker_thread=WORKER_THREAD, name='Surviving review', reset=False)
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Idle'
        self.turn_source = lambda _: 'review-feedback'
        rows = self.rows()
        cap = next(row for row in rows if row.get('cap'))
        cap.update(limit=5, grant_rounds=3)
        self.set_counts(cap, '%12', rounds=3)
        self.set_counts(cap, '%21', empty_rounds=2)
        self.file.write_text(json.dumps(rows))
        self.assertTrue(review_links.hold('%13', '%12'))
        self.request_review()
        self.assertTrue(next(link for link in self.links() if link['reviewer'] == '%21')['awaiting'])
        self.assertTrue(review_links.remove('%13', '%12'))

        cap, = (row for row in self.rows() if row.get('cap'))
        self.assertEqual(cap['counts'], {f'%21:{THREAD}': {'rounds': 3, 'empty_rounds': 2}})
        self.assertEqual(cap['name'], 'Surviving review')
        self.assertIs(cap['paused'], True)
        with self.assertRaisesRegex(ValueError, 'Mak can allow 2 more rounds'):
            self.add(reviewer='%22', worker_thread=WORKER_THREAD, reset=False)
        self.send.reset_mock()
        self.reply.return_value = FINDINGS
        self.observe(**{'%21': 'Working'})
        self.observe(**{'%21': 'Idle'})
        self.request_review()
        self.send.assert_not_called()
        self.alert.assert_called_once_with(
            'Review paused', '“Surviving review” reached the round limit (5 rounds). '
            'Tap Allow 2 more rounds in Tether or answer in that tab to restart reviews.', '%13')
        state = review_links.grantable()['%13']
        self.assertEqual(state['rounds'], 5)
        self.assertEqual(review_links.grant('%13', WORKER_THREAD, state['token']), 7)

    def test_survivor_keeps_its_own_stale_run_and_baseline(self):
        for stale in (0, 1):
            with self.subTest(stale=stale):
                self.file.write_text('[]')
                self.add(worker_thread=WORKER_THREAD)
                self.add(reviewer='%21', worker_thread=WORKER_THREAD, reset=False)
                rows = self.rows()
                cap = next(row for row in rows if row.get('cap'))
                self.set_counts(cap, '%12', rounds=1, stale_rounds=2)
                self.set_counts(cap, '%21', rounds=1, stale_rounds=stale)
                self.set_counts(cap.setdefault('restart', {}), '%12', stale_rounds=2)
                self.set_counts(cap['restart'], '%21', rounds=1, stale_rounds=stale)
                self.file.write_text(json.dumps(rows))

                self.assertTrue(review_links.remove('%13', '%12'))
                cap, = (row for row in self.rows() if row.get('cap'))
                kept = {'stale_rounds': stale} if stale else {}
                self.assertEqual(cap['counts'], {f'%21:{THREAD}': {'rounds': 2, **kept}})
                self.assertEqual(cap['restart']['counts'], {f'%21:{THREAD}': {'rounds': 1, **kept}})

    def test_folding_a_stale_cap_keeps_the_pause_and_refuses_a_grant(self):
        for paused in (False, True):
            with self.subTest(paused=paused):
                self.file.write_text('[]')
                self.add(worker_thread=WORKER_THREAD)
                self.add(reviewer='%21', worker_thread=WORKER_THREAD, reset=False)
                rows = self.rows()
                cap = next(row for row in rows if row.get('cap'))
                cap['paused'] = paused
                self.set_counts(cap, '%12', rounds=2, stale_rounds=3)
                self.set_counts(cap, '%21', rounds=1)
                self.file.write_text(json.dumps(rows))

                self.assertTrue(review_links.remove('%13', '%12'))
                cap, = (row for row in self.rows() if row.get('cap'))
                self.assertEqual(cap['counts'], {f'%21:{THREAD}': {'rounds': 3}})
                self.assertEqual(review_links.paused(), {'%13': ['%21']})
                self.assertEqual(review_links.grantable(), {})
                with self.assertRaisesRegex(ValueError, 'consecutive approvals could not be verified'):
                    review_links.grant('%13', WORKER_THREAD, '')

    def test_in_flight_feedback_folds_once_into_a_survivor_with_counts(self):
        self.count_one_overlapping_review(rounds=1)
        self.assertTrue(review_links.resume('%13', '%12'))
        self.request_review()
        during_send = []

        def stop_on_send(entry, *_):
            if entry == self.worker:
                stopped = review_links.remove('%13', '%12')
                cap, = (row for row in self.rows() if row.get('cap'))
                during_send.append((stopped, cap['counts'], cap.get('pending_adoption')))

        self.send.reset_mock()
        self.send.side_effect = stop_on_send
        self.finish_review(FINDINGS)
        self.assertEqual(during_send, [(True, {f'%12:{THREAD}': {'rounds': 1},
                                              f'%21:{THREAD}': {'rounds': 1}}, True)])
        self.send.assert_called_once()
        self.request_review()
        self.send.assert_called_once()
        cap, = (row for row in self.rows() if row.get('cap'))
        self.assertEqual(cap['counts'], {f'%21:{THREAD}': {'rounds': 3}})
        self.assertNotIn('pending_adoption', cap)
        self.assertEqual(review_links.paused(), {'%13': ['%21']})
        self.alert.assert_called_once()

    def test_a_reviewer_with_a_live_sibling_takes_its_own_counts_from_before_its_thread_was_known(self):
        self.file.write_text('[]')
        self.add(worker_thread=WORKER_THREAD, reset=False)
        rows = self.rows()
        cap = next(row for row in rows if row.get('cap'))
        cap['counts'] = {'%21:': {'rounds': 2}, review_links.UNOWNED: {'rounds': 1}}
        self.file.write_text(json.dumps(rows))
        self.add(reviewer='%21', worker_thread=WORKER_THREAD, reset=False)
        cap = next(row for row in self.rows() if row.get('cap'))
        self.assertEqual(cap['counts'], {f'%21:{THREAD}': {'rounds': 2}, review_links.UNOWNED: {'rounds': 1}})

    def ready_siblings(self, rounds, *, level=3, reverse=False):
        self.file.write_text('[]')
        sibling = dict(self.reviewer, id='%21')
        self.entries = [self.worker, self.reviewer, sibling]
        self.states.update({'%13': 'Idle', '%12': 'Idle', '%21': 'Idle'})
        self.add_parent(level)
        reviewers = ('%21', '%12') if reverse else ('%12', '%21')
        for reviewer in reviewers:
            self.add(reviewer=reviewer, worker_thread=WORKER_THREAD, seen_working=True, reset=False)
        rows = self.rows()
        cap = next(row for row in rows if row.get('cap'))
        if rounds:
            for reviewer in reviewers:
                self.set_counts(cap, reviewer, rounds=rounds)
        if level == 5:
            cap.update(limit=5, grant_rounds=3)
        self.file.write_text(json.dumps(rows))

        def findings(entry, _request_id):
            if entry['id'] == reviewers[1]:
                # A slow transcript read lets the send gap expire before the second reviewer sends.
                self.clock.return_value += review_links.SEND_GAP
            return FINDINGS

        self.review_reply = findings
        self.observe()
        self.assertTrue(all(link['awaiting'] for link in self.links()))
        self.send.reset_mock()
        self.alert.reset_mock()
        return reviewers

    def test_same_tick_findings_share_one_round_per_worker_conversation(self):
        for (level, starting_rounds), reverse in product(((5, 4), (3, 2)), (False, True)):
            with self.subTest(level=level, reverse=reverse):
                first, _ = self.ready_siblings(starting_rounds, level=level, reverse=reverse)
                for _ in range(3):
                    self.observe()
                self.send.assert_called_once()
                self.assertEqual(self.send.call_args.args[0], self.worker)
                self.assertIn(f'Stopped after {level} review rounds: the reviewer tab ({first})',
                              self.send.call_args.args[1])
                self.assert_mak_alert(level)
                self.assertEqual([link['rounds'] for link in self.links()], [level, starting_rounds])
                self.assertTrue(all(link['paused'] and not link['awaiting'] for link in self.links()))
                self.assert_one_cap(level, first)

    def test_sibling_approval_preserves_the_other_reply_at_the_cap(self):
        replies = {'rounds': FINDINGS, 'stale_rounds': f'APPROVED {self.NEXT}', 'empty_rounds': ''}
        for count, blocking_reply in replies.items():
            for limit in (3, 5):
                for approval_first in (False, True):
                    for same_tick in (False, True):
                        with self.subTest(count=count, limit=limit, approval_first=approval_first, same_tick=same_tick):
                            self.bind()
                            first, second = self.ready_siblings(0)
                            approver, blocker = (first, second) if approval_first else (second, first)
                            rows = self.rows()
                            cap = next(row for row in rows if row.get('cap'))
                            blocking_link = next(row for row in rows if row.get('reviewer') == blocker)
                            if count == 'empty_rounds':
                                # A completed review without an anchor can return an empty reply for an empty turn.
                                blocking_link.pop('request_id')
                                blocking_link.update(empty_turn=True, reviewer_seen_working=True)
                            if limit == 5:
                                parent = self.entries[-1]
                                grant_count = 'rounds' if count == 'stale_rounds' else count
                                self.set_counts(cap, blocker, **{grant_count: 3})
                                cap.update(paused=True, parent_stage=dict(
                                    pane=parent['id'], thread=parent['thread'], notice=FINDINGS, sent=True))
                                self.file.write_text(json.dumps(rows))
                                self.assertTrue(review_links.agent_prompt('%13', parent['id'], parent['thread']))
                                rows = self.rows()
                                cap = next(row for row in rows if row.get('cap'))
                                self.assertEqual((cap['limit'], cap['grant_rounds']), (5, 3))
                            self.set_counts(cap, blocker, **{count: (3 if count == 'stale_rounds' else limit) - 1})
                            self.file.write_text(json.dumps(rows))

                            approval = f'APPROVED {self.HASH}'
                            expected_alert = (
                                '“Fix the bug”: 3 approvals in a row could not be verified for the current commit. '
                                'Answer in that tab to restart reviews.' if count == 'stale_rounds' else
                                f'“Fix the bug”: the reviewer still found blocking problems after {limit} rounds. '
                                f'Tap Allow 2 more rounds in Tether. Answer in that tab to restart reviews. '
                                f'Open findings: “{blocking_reply}”'
                            )
                            before_second = []

                            def on_read(entry, request_id=None):
                                if entry['id'] == second:
                                    before_second.append((review_links.paused(), self.alert.call_args_list.copy()))
                                    self.clock.return_value += review_links.SEND_GAP
                                return approval if entry['id'] == approver else blocking_reply

                            self.reply.side_effect = lambda entry: on_read(entry) if entry['id'] == blocker else 'Worker'
                            self.review_reply = Mock(side_effect=on_read)
                            if not same_tick:
                                self.observe(**{second: 'Working'})
                            self.observe(**{second: 'Idle'})
                            self.review_reply = Mock()
                            self.observe()
                            self.reply.side_effect = None

                            worker_sends = [call.args[1] for call in self.send.call_args_list if call.args[0] == self.worker]
                            approved = f'Approved by the reviewer tab ({approver})'
                            stopped = f'Stopped after {limit} review rounds: the reviewer tab ({blocker})'
                            expected = [approved] if count == 'stale_rounds' else (
                                [approved, stopped] if approval_first else [stopped, approved])
                            self.assertEqual(len(worker_sends), len(expected))
                            for text, prefix in zip(worker_sends, expected):
                                self.assertIn(prefix, text.splitlines()[0])
                            self.assertTrue(any(approval in text for text in worker_sends))
                            self.assertEqual(review_links.approved_commits()['%13'][approver]['commit'], self.HASH)
                            self.assertEqual(review_links.paused(), {'%13': [first, second]})
                            cap = next(row for row in self.rows() if row.get('cap'))
                            self.assertEqual(cap['counts'][review_links._reviewer_key(blocking_link)][count],
                                             3 if count == 'stale_rounds' else limit)
                            self.alert.assert_called_once_with('Review needs you', expected_alert, '%13')
                            if not approval_first:
                                self.assertEqual(before_second, [({'%13': [first, second]}, self.alert.call_args_list)])

    def test_sibling_approval_preserves_an_already_counted_reply_below_the_cap(self):
        for stop_blocker in (False, True):
            # B1267: only a new commit asks for a review of updated work. An edit without a commit asks nothing.
            for change in (None, 'commit'):
                with self.subTest(stop_blocker=stop_blocker, change=change):
                    self.bind()
                    blocker, approver = self.ready_siblings(0)
                    replies = {blocker: FINDINGS}
                    self.review_reply = lambda entry, _: replies.get(entry['id'])
                    self.observe()
                    self.assert_one_cap(1)
                    if stop_blocker:
                        self.assertTrue(review_links.remove('%13', blocker))
                    if change:
                        self.head = self.NEXT
                        rows = self.rows()
                        link = next(row for row in rows if row.get('reviewer') == approver)
                        link.update(awaiting=False, seen_working=True)
                        self.file.write_text(json.dumps(rows))
                        self.observe()  # request a review of the updated work
                    replies[approver] = f'APPROVED {self.head}'
                    self.observe()
                    self.assertIn(replies[approver], self.send.call_args.args[1])
                    if stop_blocker:
                        cap, = (row for row in self.rows() if row.get('cap'))
                        self.assertFalse(cap.get('counts'))  # the sole reviewer cleared the entry it adopted
                    else:
                        self.assert_one_cap(1, blocker)
                    self.alert.assert_not_called()

    def test_reviewer_reply_matrix_keeps_counts_with_the_reviewer(self):
        replies = {'rounds': FINDINGS, 'empty_rounds': '', 'stale_rounds': f'APPROVED {self.NEXT}',
                   'approval': f'APPROVED {self.HASH}'}
        for limit, reverse, same_tick, final in product((3, 5), (False, True), (False, True), (False, True)):
            for reply_a, reply_b in product(replies, repeat=2):
                kinds = {'%12': reply_a, '%21': reply_b}
                with self.subTest(limit=limit, reverse=reverse, same_tick=same_tick, final=final, kinds=kinds):
                    self.bind()
                    first, second = self.ready_siblings(0, level=limit, reverse=reverse)
                    rows = self.rows()
                    cap = next(row for row in rows if row.get('cap'))
                    expected = {}
                    for link in (row for row in rows if row.get('reviewer')):
                        reviewer = link['reviewer']
                        kind = kinds[reviewer]
                        start = {'rounds': 1, 'stale_rounds': 1}
                        if kind == 'empty_rounds':
                            link.pop('request_id')
                            link.update(empty_turn=True, reviewer_seen_working=True)
                            start = {'empty_rounds': 1, 'stale_rounds': 1}
                        if final and kind != 'approval':
                            start[kind] = (3 if kind == 'stale_rounds' else limit) - 1
                        self.set_counts(cap, reviewer, **start)
                        expected[reviewer] = start
                    self.file.write_text(json.dumps(rows))

                    def reply(entry, _request=None):
                        if entry['id'] == second:
                            self.clock.return_value += review_links.SEND_GAP
                        return replies[kinds[entry['id']]] if entry['id'] in kinds else 'Worker'

                    self.review_reply = reply
                    self.reply.side_effect = reply
                    if not same_tick:
                        self.observe(**{second: 'Working'})
                    self.observe(**{second: 'Idle'})
                    self.reply.side_effect = None

                    paused = False
                    sent = []
                    for reviewer in (first, second):
                        kind = kinds[reviewer]
                        own = expected[reviewer]
                        if kind == 'approval':
                            own.clear()
                            sent.append(reviewer)
                        elif kind == 'stale_rounds':
                            own[kind] += 1
                            paused |= final
                        elif not paused:
                            own[kind] += 1
                            own.pop('stale_rounds')
                            sent.append(reviewer)
                            paused |= final
                    for link in self.links():
                        self.assertEqual({k: link[k] for k in review_links.COUNTS if k in link},
                                         expected[link['reviewer']])
                        self.assertEqual(link.get('paused', False), paused)
                    worker_sends = [call.args[1].splitlines()[0] for call in self.send.call_args_list
                                    if call.args[0] == self.worker]
                    self.assertEqual(len(worker_sends), len(sent))
                    for text, reviewer in zip(worker_sends, sent):
                        self.assertIn(f'({reviewer})', text)
                    self.assertEqual(self.alert.call_count, int(paused))

    def test_sibling_findings_leave_a_run_of_mismatched_approvals_intact(self):
        for limit, empty_turn in product((3, 5), (False, True)):
            with self.subTest(limit=limit, empty_turn=empty_turn):
                self.bind()
                approver, sibling = self.ready_siblings(0, level=limit)
                if empty_turn:
                    rows = self.rows()
                    next(row for row in rows if row.get('reviewer') == sibling)['empty_turn'] = True
                    self.file.write_text(json.dumps(rows))
                self.review_reply = lambda entry, _: f'APPROVED {self.NEXT}' if entry['id'] == approver else FINDINGS
                self.observe()
                self.alert.assert_not_called()
                for _ in range(4):  # two more review requests and mismatched approvals from A
                    self.observe(**{sibling: 'Working'})
                self.assertEqual(review_links.paused(), {'%13': [approver, sibling]})
                self.assertEqual(self.links()[0].get('stale_rounds'), 3)
                self.assertEqual(self.links()[1]['empty_rounds' if empty_turn else 'rounds'], 1)
                self.alert.assert_called_once()

    def test_approval_clears_its_counts_while_a_sibling_stays_pending(self):
        for limit, count, stalled in product((3, 5), ('rounds', 'empty_rounds'), (False, True)):
            with self.subTest(limit=limit, count=count, stalled=stalled):
                self.bind()
                approver, sibling = self.ready_siblings(0, level=limit)
                rows = self.rows()
                cap = next(row for row in rows if row.get('cap'))
                self.set_counts(cap, approver, **{count: limit - 1})
                if stalled:
                    link = next(row for row in rows if row.get('reviewer') == sibling)
                    link.update(idle_ticks=29, stall_resent=link['request_id'])
                self.file.write_text(json.dumps(rows))
                self.review_reply = lambda entry, _: f'APPROVED {self.HASH}' if entry['id'] == approver else None
                self.observe(**{sibling: 'Working'})
                if stalled:
                    self.observe(**{sibling: 'Idle'})
                    self.assertTrue(self.links()[1].get('stalled'))
                else:
                    self.assertTrue(review_links.remove('%13', sibling))
                self.assertNotIn(count, self.links()[0])
                self.alert.reset_mock()
                if stalled:
                    self.states[sibling] = 'Working'
                self.request_review()  # worker's response to approval
                self.bind(self.NEXT)  # B1267: the next task ends with a new commit
                self.request_review()  # worker starts its next task
                link = self.links()[0]
                self.assertTrue(link['awaiting'])
                self.review_reply = Mock(return_value=FINDINGS)
                self.send.reset_mock()
                self.finish_review(FINDINGS)
                self.assertIn('Feedback from', self.send.call_args.args[1])
                self.assertEqual(self.links()[0]['rounds'], 1)
                self.alert.assert_not_called()

    def test_first_approval_preserves_other_reviewers_counts(self):
        for limit, reverse, count in product((3, 5), (False, True), review_links.COUNTS):
            with self.subTest(limit=limit, reverse=reverse, count=count):
                self.bind()
                self.ready_siblings(0, level=limit, reverse=reverse)
                rows = self.rows()
                cap = next(row for row in rows if row.get('cap'))
                self.set_counts(cap, '%12', **{count: 1})
                next(row for row in rows if row.get('reviewer') == '%12')['awaiting'] = False
                self.file.write_text(json.dumps(rows))
                self.review_reply = Mock(return_value=f'APPROVED {self.HASH}')
                self.observe()
                self.assertIn('Approved by the reviewer tab (%21)', self.send.call_args.args[1])
                by_reviewer = {link['reviewer']: link for link in self.links()}
                self.assertEqual(by_reviewer['%12'].get(count), 1)
                self.assertNotIn(count, by_reviewer['%21'])
                self.alert.assert_not_called()

    def set_counts(self, cap, reviewer, **counts):
        key = review_links._reviewer_key(dict(reviewer=reviewer, reviewer_thread=THREAD))
        cap.setdefault('counts', {})[key] = counts

    def assert_one_cap(self, rounds, reviewer='%12'):
        caps = [row for row in self.rows() if row.get('cap') is True]
        self.assertEqual(len(caps), 1)
        key = review_links._reviewer_key(dict(reviewer=reviewer, reviewer_thread=THREAD))
        self.assertEqual(caps[0]['counts'][key]['rounds'], rounds)
        for row in self.rows():
            if row.get('reviewer'):
                self.assertFalse(set((*review_links.CAP_FIELDS, *review_links.COUNTS)) & row.keys())

    def test_both_siblings_count_below_the_cap(self):
        self.ready_siblings(0)
        self.observe()
        self.assertEqual(self.send.call_count, 2)
        self.assertTrue(all(call.args[0] == self.worker and 'Feedback from' in call.args[1]
                            for call in self.send.call_args_list))
        self.assertEqual([link['rounds'] for link in self.links()], [1, 1])
        self.assert_one_cap(1)
        self.alert.assert_not_called()

    def test_refused_feedback_releases_the_round_for_a_sibling_in_the_same_tick(self):
        for failure in (DraftError('Terminal rejected the text.'), RuntimeError('Send failed.')):
            with self.subTest(failure=type(failure).__name__):
                first, second = self.ready_siblings(2)
                delivered = []

                def send(entry, text, _state):
                    if entry == self.worker and f'({first})' in text:
                        raise failure
                    delivered.append(text)

                self.send.side_effect = send
                self.observe()
                text, = delivered
                self.assertIn(f'Stopped after 3 review rounds: the reviewer tab ({second})', text)
                self.assert_one_cap(3, second)
                self.assert_mak_alert()
                self.send.side_effect = None

    def test_browser_reset_while_reading_third_reply_prevents_stale_stop(self):
        for level, pending in ((3, False), (5, False), (3, True), (5, True)):
            with self.subTest(level=level, pending_thread=pending):
                self.file.write_text('[]')
                self.add(worker_thread=WORKER_THREAD)
                self.review_reply = None
                self.entries = [self.worker, self.reviewer]
                self.add_parent(level)
                self.add(reviewer='%21', worker_thread=WORKER_THREAD, reset=False)
                self.request_review()
                prior = self.rows()
                cap = next(row for row in prior if row.get('cap'))
                for reviewer in ('%12', '%21'):
                    self.set_counts(cap, reviewer, rounds=level - 1)
                if level == 5:
                    cap.update(limit=5, grant_rounds=3)
                self.file.write_text(json.dumps(prior))
                self.entries.append(dict(self.reviewer, id='%22'))
                self.states['%22'] = 'Idle'

                def reset_on_read(*_):
                    entries = [dict(entry, thread=None) if entry == self.worker and pending else entry
                               for entry in self.entries]
                    with server.SEND_LOCK:
                        server.agent_tabs.link_pair(
                            {'worker': '%13', 'reviewer': '%22'}, entries, self.reply, reset=True)
                    return FINDINGS

                self.review_reply = Mock(side_effect=reset_on_read)
                self.send.reset_mock()
                self.alert.reset_mock()
                with patch.object(server.agent_tabs, 'live_status', self.status):
                    self.observe()

                self.review_reply.assert_called_once()
                self.assertEqual(review_links.reviewed_by(), {'%13': ['%12', '%21', '%22']})
                self.send.assert_not_called()
                self.alert.assert_not_called()
                if not pending:
                    for link in self.links():
                        self.assertFalse({'rounds', 'paused', 'parent_stage'} & link.keys())

                self.review_reply.side_effect = None
                self.review_reply.return_value = FINDINGS
                self.observe()
                worker_sends = [call.args[1] for call in self.send.call_args_list if call.args[0] == self.worker]
                self.assertEqual(len(worker_sends), 1)
                self.assertIn('Feedback from the reviewer tab', worker_sends[0])
                self.assertEqual([link.get('rounds', 0) for link in self.links()], [1, 0, 0])
                self.alert.assert_not_called()

    def test_upgrade_pauses_with_live_progress_and_an_older_saved_cap(self):
        for level in (3, 5):
            with self.subTest(level=level):
                sibling = dict(self.reviewer, id='%21')
                self.entries = [self.worker, self.reviewer, sibling]
                self.states['%21'] = 'Idle'
                self.add_parent(level)
                now = time.time()
                # Captured on origin/main with B linked before A stopped. B then restarted, received its first
                # finding, and started this review. Use relative timestamps for the saved-cap TTL.
                live = dict(worker='%13', worker_thread=WORKER_THREAD, reviewer='%21', reviewer_thread=THREAD,
                            name='Fix the bug', agent='codex', created=now - 30, seen_working=False, work_mark=None,
                            awaiting=True, rounds=1, request_id='55c16497', reviewer_seen_working=False,
                            reviewer_before='9743695e94520be194c308560d5ae462dece7df744e296c805d2d2cc7162b824')
                old = dict(worker='%13', worker_thread=WORKER_THREAD, saved_at=now - 10, rounds=level, paused=True)
                if level == 5:
                    live.update(review_prompts=[['review-summary', now - 25]], agent_prompt=now - 20)
                    old.update(limit=5, grant_rounds=3, review_prompts=live['review_prompts'], agent_prompt=now - 20)
                self.file.write_text(json.dumps([live, old]))
                self.review_reply = Mock(return_value=FINDINGS)
                self.send.reset_mock()
                self.alert.reset_mock()
                self.observe()
                self.send.assert_not_called()
                self.alert.assert_called_once()
                self.assertEqual(self.upgrade_cap()['counts'],
                                 {f'%21:{THREAD}': {'rounds': 1}, review_links.UNOWNED: {'rounds': level}})

    def test_upgrade_keeps_a_saved_only_cap_on_relink(self):
        saved = dict(worker='%13', worker_thread=WORKER_THREAD, saved_at=time.time(), rounds=3, paused=True)
        self.file.write_text(json.dumps([saved]))
        for reviewer in ('%12', '%21'):
            with self.assertRaisesRegex(ValueError, 'Mak or the parent'):
                self.add(reviewer=reviewer, worker_thread=WORKER_THREAD, reset=False)
        self.assertEqual(self.links(), [saved])
        with patch.object(review_links, '_write', wraps=review_links._write) as write:
            self.assertEqual(review_links.reviewed_by(), {})
            write.assert_not_called()
        self.add(worker_thread=WORKER_THREAD, reset=True)
        self.assertNotIn('rounds', self.links()[0])

    def legacy_pair(self, first, second):
        common = dict(worker='%13', worker_thread=WORKER_THREAD, reviewer_thread=THREAD,
                      name='Old tab name', agent='codex', created=time.time())
        return [dict(common, reviewer=pane, **fields)
                for pane, fields in (('%12', first), ('%21', second))]

    def upgrade_cap(self):
        cap, = (row for row in self.rows() if row.get('cap'))
        self.assertEqual(cap['paused'], 'upgrade')
        return cap

    def test_upgrade_pauses_conflicting_unreadable_notices_and_grants_once(self):
        for first, second in (
                (dict(rounds=1, paused=True, unreadable=True), dict(rounds=2)),
                (dict(rounds=3, paused=True, parent_stage=dict(pane='%11', thread=PARENT_THREAD, notice=FINDINGS)),
                 dict(rounds=2, empty_rounds=2)),
                (dict(rounds=3, limit=5, grant_rounds=3), dict(rounds=2, empty_rounds=2))):
            with self.subTest(first=first, second=second):
                rows = self.legacy_pair(first, second)
                rows[0].update(awaiting=True, request_id='12345678')
                rows[1]['seen_working'] = True
                worker = dict(self.worker, pane_name='Visible worker name', label='Secondary label')
                parent = dict(id='%11', thread=PARENT_THREAD, agent='codex')
                self.entries = [worker, self.reviewer, dict(self.reviewer, id='%21'), parent]
                self.states.update({'%21': 'Idle', '%11': 'Idle'})
                self.review_reply = Mock(return_value='APPROVED')
                self.turn_source = lambda _: 'background'
                self.file.write_text(json.dumps(rows))
                self.alert.reset_mock()
                self.send.reset_mock()

                for _ in range(10):
                    self.observe()
                self.send.assert_not_called()
                self.review_reply.assert_not_called()
                self.alert.assert_called_once()
                title, body, pane = self.alert.call_args.args
                self.assertEqual((title, pane), ('Review needs you', '%13'))
                self.assertIn('Visible worker name', body)
                self.assertIn('upgrade', body)
                self.assertIn('browser', body)
                cap = self.upgrade_cap()
                self.assertFalse((set(review_links.CAP_FIELDS) - {'counts', 'paused'}) & cap.keys())
                self.assertFalse(review_links.in_parent_stage('%13', WORKER_THREAD))
                with self.assertRaisesRegex(ValueError, 'no review waiting'):
                    review_links.escalate('%13', '%11', PARENT_THREAD, worker_thread=WORKER_THREAD)
                review_links.agent_prompt('%13', '%11', PARENT_THREAD, worker_thread=WORKER_THREAD)
                self.assertNotIn('limit', self.upgrade_cap())

                spec = importlib.util.spec_from_file_location('restarted_review_links', review_links.__file__)
                restarted = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(restarted)
                restarted.FILE = self.file
                restarted.observe(self.entries, self.status, self.send, self.reply, alert=self.alert,
                                  turn_source=self.turn_source, review_reply=self.review_reply)
                self.alert.assert_called_once()
                self.send.assert_not_called()

                self.assertTrue(review_links.remove('%13', '%12'))
                with server.SEND_LOCK, patch.object(server.agent_tabs, 'live_status', self.status):
                    server.agent_tabs.link_pair({'worker': '%13', 'reviewer': '%12'}, self.entries,
                                               self.reply, reset=True)
                cap, = (row for row in self.rows() if row.get('cap'))
                self.assertFalse({'paused', 'counts', 'upgrade_alerted'} & cap.keys())

    def test_upgrade_measures_each_reviewer_against_its_own_restart_baseline(self):
        for field, limit, reverse in product(('rounds', 'empty_rounds'), (3, 5), (False, True)):
            with self.subTest(field=field, limit=limit, reverse=reverse):
                grant = {'limit': 5, 'grant_rounds': 3} if limit == 5 else {}
                rows = self.legacy_pair(
                    {field: limit - 2, 'restart': {field: limit - 2}, **grant},
                    {field: limit, 'restart': {field: limit - 1}, **grant},
                )
                if reverse:
                    rows.reverse()
                self.file.write_text(json.dumps(rows))
                self.turn_source = lambda _: 'background'
                self.alert.reset_mock()
                self.observe()
                self.assertEqual(self.upgrade_cap()['counts'], {f'%21:{THREAD}': {field: 1}})
                self.alert.assert_called_once()

    def test_upgrade_pause_clears_after_a_new_mak_turn(self):
        self.file.write_text(json.dumps(self.legacy_pair(dict(rounds=1), dict(empty_rounds=2))))
        self.turn_source = lambda _: 'background'
        self.observe()
        self.upgrade_cap()
        self.request_review()
        self.upgrade_cap()
        self.send.assert_not_called()

        upgrade_at = self.upgrade_cap()['upgrade_at']
        for source in (('user', upgrade_at - 1, upgrade_at + 1), ('unknown', None, None)):
            self.turn_source = lambda _: source
            self.request_review()
            self.upgrade_cap()
            self.send.assert_not_called()

        self.turn_source = lambda _: 'user'
        self.request_review()
        self.send.assert_called_once()
        self.assertTrue(self.links()[0]['awaiting'])
        self.assertEqual(review_links.paused(), {})
        cap, = (row for row in self.rows() if row.get('cap'))
        self.assertFalse({'upgrade_alerted', 'upgrade_at'} & cap.keys())
        self.assertFalse(cap.get('counts'))
        self.alert.assert_called_once()

    def test_binding_merges_compatible_counts_or_pauses_on_conflict(self):
        for conflict, reverse, same_reviewer in product((False, True), repeat=3):
            with self.subTest(conflict=conflict, reverse=reverse, same_reviewer=same_reviewer):
                self.entries = [self.worker, self.reviewer, dict(self.reviewer, id='%21')]
                self.states['%21'] = 'Idle'
                self.turn_source = lambda _: 'background'
                rows = self.legacy_pair(dict(rounds=1), dict(rounds=1))
                rows[1].pop('worker_thread')
                if same_reviewer:
                    rows[1].update(reviewer='%12', rounds=2, empty_rounds=1)
                if conflict:
                    rows[1].update(paused=True, limit=5, grant_rounds=3)
                if reverse:
                    rows.reverse()
                self.file.write_text(json.dumps(rows))
                self.alert.reset_mock()
                self.send.reset_mock()

                self.observe()
                self.observe()
                cap, = (row for row in self.rows() if row.get('cap'))
                self.assertEqual(cap['worker_thread'], WORKER_THREAD)
                expected = ({f'%12:{THREAD}': {'rounds': 2, 'empty_rounds': 1}} if same_reviewer else
                            {f'%12:{THREAD}': {'rounds': 1}, f'%21:{THREAD}': {'rounds': 1}})
                self.assertEqual(cap['counts'], expected)
                self.assertEqual(cap.get('paused'), 'upgrade' if conflict else None)
                self.assertNotIn('limit', cap)
                self.assertEqual(self.alert.call_count, int(conflict))
                self.send.assert_not_called()

    def test_binding_new_unbound_reviewer_keeps_bound_decision_and_epoch(self):
        self.enterContext(own_time(review_links, time=self.clock))
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Idle'
        for grant in ({}, dict(limit=5, grant_rounds=3)):
            with self.subTest(grant=grant):
                self.file.write_text('[]')
                review_links._last_sent.clear()
                self.send.reset_mock()
                self.add(worker_thread=WORKER_THREAD)
                self.request_review()
                self.send.assert_called_once()
                rows = self.rows()
                cap = next(row for row in rows if row.get('cap'))
                cap.update(review_turn_at=self.clock.return_value, **grant)
                self.assertFalse(cap.get('counts'))
                self.file.write_text(json.dumps(rows))
                self.add(reviewer='%21', worker_thread=None, reset=False)
                self.observe(entries=[dict(self.worker, thread=None), *self.entries[1:]])
                self.assertEqual(review_links.linked_worker_threads('%13', '%21', THREAD), {None})
                self.send.reset_mock()
                self.alert.reset_mock()

                self.observe()
                bound, = (row for row in self.rows() if row.get('cap'))
                self.assertEqual(bound, cap)
                self.assertEqual(review_links.linked_worker_threads('%13', '%21', THREAD), {WORKER_THREAD})
                self.assertEqual(review_links.paused(), {})
                self.send.assert_not_called()
                self.alert.assert_not_called()

    def test_binding_merges_turn_tracking_without_a_decision_conflict(self):
        self.enterContext(own_time(review_links, time=self.clock))
        feedback = dict(sent_at=996, phase='queued')
        first_baseline = dict(counts={f'%12:{THREAD}': {'rounds': 2}}, paused=True)
        second_baseline = dict(counts={f'%21:{THREAD}': {'empty_rounds': 1}}, agent=True)
        for baselines in ((first_baseline, second_baseline), (first_baseline, None), (None, second_baseline)):
            with self.subTest(baselines=baselines):
                self.clock.return_value = 1000
                first = dict(cap=True, worker='%13', worker_thread=WORKER_THREAD, review_turn_at=997,
                             review_prompts=[['review-summary', 995], 'review-notice', ['review-feedback', 994]],
                             agent_prompt=995, feedback_turn=feedback, cap_reset='bound')
                second = dict(cap=True, worker='%13', worker_thread=None, review_turn_at=999,
                              review_prompts=['review-notice', ['review-summary', 995], ['review-notice', 993]],
                              agent_prompt=998, feedback_turn=dict(sent_at=999, phase='pending'), cap_reset='unbound')
                for cap, baseline in zip((first, second), baselines):
                    if baseline is not None:
                        cap['restart'] = baseline
                links = self.legacy_pair({}, {})
                links[1]['worker_thread'] = None
                self.file.write_text(json.dumps([*links, first, second]))
                self.states['%21'] = 'Idle'
                self.observe(entries=[*self.entries, dict(self.reviewer, id='%21')], **{'%13': 'Starting'})

                bound, = (row for row in self.rows() if row.get('cap'))
                expected = baselines[0] or baselines[1]
                if all(baselines):
                    expected = dict(counts={**first_baseline['counts'], **second_baseline['counts']},
                                    paused=True, agent=True)
                self.assertEqual(bound['restart'], expected)
                self.assertEqual(bound['review_prompts'], [
                    'review-notice', ['review-notice', 993], ['review-feedback', 994], ['review-summary', 995]])
                self.assertEqual((bound['review_turn_at'], bound['agent_prompt']), (999, 998))
                self.assertEqual((bound['feedback_turn'], bound['cap_reset']), (feedback, 'bound'))
                self.assertEqual(review_links.paused(), {})
                self.alert.assert_not_called()

    def test_binding_conflict_keeps_only_counts_since_each_restart(self):
        self.enterContext(own_time(review_links, time=self.clock))
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Idle'
        prompts = [['review-feedback', 1001]]
        feedback = dict(sent_at=1001, phase='working')
        for field, reverse in (('rounds', False), ('empty_rounds', True)):
            with self.subTest(field=field, reverse=reverse):
                self.clock.return_value = 1000
                # The explicit unbound pause is a decision; the restart baseline is turn tracking.
                rows = self.legacy_pair(
                    {field: 3, 'restart': {field: 2}, 'limit': 5, 'grant_rounds': 3, 'agent_prompt': 998,
                     'review_prompts': prompts, 'feedback_turn': feedback, 'review_turn_at': 997},
                    {field: 2, 'restart': {field: 2}, 'paused': False, 'agent_prompt': 999},
                )
                rows[1]['worker_thread'] = None
                self.file.write_text(json.dumps(rows[::-1] if reverse else rows))
                self.alert.reset_mock()
                self.observe(elapsed=0, **{'%13': 'Working'})
                self.turn_source = Mock(return_value=('user', 995, 1005))
                self.observe(**{'%13': 'Idle'})

                cap = self.upgrade_cap()
                self.assertEqual(cap['counts'], {f'%12:{THREAD}': {field: 1}})
                self.assertEqual(cap['agent_prompt'], 999)
                self.assertEqual(cap['review_prompts'], prompts)
                self.assertEqual(cap['feedback_turn'], feedback)
                self.assertGreaterEqual(cap['review_turn_at'], 997)
                self.assertFalse({'limit', 'grant_rounds', 'restart'} & cap.keys())
                self.alert.assert_called_once()
                self.send.assert_not_called()

    def test_legacy_saved_counts_follow_a_sole_reviewer_across_relinks(self):
        for named in (False, True):
            with self.subTest(named=named):
                saved = dict(worker='%13', worker_thread=WORKER_THREAD, saved_at=time.time(),
                             rounds=1, empty_rounds=1)
                if named:
                    saved.update(reviewer='%12', reviewer_thread=THREAD)
                self.file.write_text(json.dumps([saved]))
                owner = '%12' if named else '%21'
                for pane, thread in (('%21', THREAD), ('%12', THREAD), (owner, PARENT_THREAD), (owner, THREAD)):
                    self.add(reviewer=pane, reviewer_thread=thread, worker_thread=WORKER_THREAD, reset=False)
                    link, = self.links()
                    self.assertEqual((link.get('rounds', 0), link.get('empty_rounds', 0)), (1, 1))
                    self.assertTrue(review_links.remove('%13', pane))

    def test_upgrade_keeps_both_counts_without_the_highest_totals_grant(self):
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                live = dict(worker='%13', worker_thread=WORKER_THREAD, reviewer='%12', reviewer_thread=THREAD,
                            name='Fix the bug',
                            rounds=2, empty_rounds=1, stale_rounds=1, limit=5, grant_rounds=3)
                sibling = dict(live, reviewer='%21', rounds=1, empty_rounds=2, stale_rounds=2)
                sibling.pop('limit')
                sibling.pop('grant_rounds')
                self.file.write_text(json.dumps([sibling, live] if reverse else [live, sibling]))
                review_links._write(review_links._read())
                self.assertEqual({link['reviewer']: tuple(link[field] for field in review_links.COUNTS)
                                  for link in self.links()}, {'%12': (2, 1, 1), '%21': (1, 2, 2)})
                self.assertNotIn('grant_rounds', self.upgrade_cap())

    def test_upgrade_copies_shared_fields_only_from_a_single_legacy_row(self):
        now = time.time()
        values = {
            'limit': (3, 5), 'grant_rounds': (2, 3), 'paused': (True, False), 'unreadable': (True, False),
            'parent_stage': (
                dict(pane='%11', notice='First notice', thread=PARENT_THREAD, sent=True),
                dict(pane='%22', notice='Second notice', thread=THREAD, sent=False),
            ),
            'parent_missing': (1, 2), 'escalate': ('first escalation', 'second escalation'),
            'cap_reset': ('first reset', 'second reset'),
            'grant_delivery_error': ('first grant error', 'second grant error'),
            'restart': (dict(paused=True, agent=True), dict(paused=False)),
            'review_prompts': ([['review-summary', now - 10]], [['review-notice', now - 5]]),
            'review_turn_at': (now - 8, now - 3), 'agent_prompt': (now - 11, now - 6),
            'parent_send_at': (now - 12, now - 7), 'parent_window_at': (now - 9, now - 4),
            'feedback_turn': (dict(sent_at=now - 2, phase='pending'), dict(sent_at=now - 1, phase='queued')),
        }
        # Scope recovery is only valid on a cap row. No legacy link can carry one.
        fields = tuple(field for field in review_links.CAP_FIELDS
                       if field not in ('counts', 'mak_grants', 'grant_pending', 'scope_recovery'))
        link = dict(worker='%13', worker_thread=WORKER_THREAD, name='Fix the bug')

        # Exercise all fields together, then omit each field in turn from each source.
        for first_missing, second_missing in [(None, None)] + [(field, None) for field in fields] + [
                (None, field) for field in fields]:
            first = {field: values[field][0] for field in fields if field != first_missing}
            second = {field: values[field][1] for field in fields if field != second_missing}
            for first_kind, second_kind in (
                    (dict(reviewer='%12'), dict(reviewer='%21')),
                    (dict(reviewer='%12'), dict(saved_at=now - 1)),
                    (dict(saved_at=now - 2), dict(saved_at=now - 1))):
                with self.subTest(first_missing=first_missing, second_missing=second_missing,
                                  first_kind=first_kind, second_kind=second_kind):
                    rows = [dict(link, rounds=3, **first_kind, **first), dict(link, rounds=2, **second_kind, **second)]
                    for row, expected in zip(rows, (first, second)):
                        self.file.write_text(json.dumps([row]))
                        cap, = (row for row in review_links._read() if row.get('cap'))
                        shared = {field: cap[field] for field in fields if field in cap}
                        if 'restart' in shared:
                            shared['restart'] = {key: value for key, value in shared['restart'].items()
                                                 if key != 'counts'}
                        self.assertEqual(shared, expected)
                    for order in (rows, rows[::-1]):
                        self.file.write_text(json.dumps(order))
                        cap, = (row for row in review_links._read() if row.get('cap'))
                        shared = {field: cap[field] for field in fields if field in cap}
                        expected = {'paused': 'upgrade', **{field: max(row[field] for row in order if field in row)
                                                            for field in review_links.PARENT_FIELDS}}
                        if any('saved_at' not in row and row.get('restart', {}).get('agent') for row in order):
                            # A live row's agent flag is the only evidence of a parent turn whose marker was consumed.
                            expected['restart'] = {'paused': True, 'agent': True}
                            shared['restart'] = {key: value for key, value in shared['restart'].items()
                                                 if key != 'counts'}
                        self.assertEqual(shared, expected)

    def test_legacy_store_queries_leave_the_file_for_the_next_write(self):
        link = dict(self.rows()[0], worker_thread=WORKER_THREAD, paused=True,
                    parent_stage=dict(pane='%21', thread=THREAD, notice=FINDINGS, sent=True),
                    approved_commit='a' * 40)
        original = json.dumps([link], indent=2).encode()
        self.file.write_bytes(original)
        before = self.file.stat().st_mtime_ns
        backup = self.file.with_name('review-links.json.pre-b278')
        self.assertEqual(review_links.reviewed_by(), {'%13': ['%12']})
        self.assertEqual(review_links.paused(), {'%13': ['%12']})
        self.assertTrue(review_links.in_parent_stage('%13', WORKER_THREAD))
        self.assertEqual(review_links.approved_commits()['%13']['%12']['commit'], 'a' * 40)
        with (patch.object(server, 'sessions', return_value=self.entries),
              patch.object(server, 'session_rows', side_effect=lambda entries: [dict(entry) for entry in entries]),
              patch.object(server, 'settings', return_value={'thread': None}),
              patch.object(server.groups, 'all_groups', return_value={}),
              patch.object(server.auto_resume, 'notice', return_value={'failed': False})):
            worker, _ = server.build_listing()['sessions']
        self.assertEqual(worker['reviewers'], ['%12'])
        self.assertEqual(worker['reviewers_paused'], ['%12'])
        self.assertEqual(self.file.stat().st_mtime_ns, before)
        self.assertEqual(self.file.read_bytes(), original)
        self.assertFalse(backup.exists())
        self.add(worker_thread=WORKER_THREAD, reviewer='%22')
        self.assertEqual(backup.read_bytes(), original)
        self.assertTrue(any(row.get('cap') for row in self.rows()))

        # Even if the old server writes another legacy file, keep the first backup.
        self.file.write_text(json.dumps([dict(link, rounds=1)]))
        self.assertTrue(review_links.remove('%13', '%12'))
        self.assertEqual(backup.read_bytes(), original)

    def test_single_row_upgrade_keeps_restart_for_either_legacy_reviewer(self):
        for reviewer in ('%12', '%21'):
            with self.subTest(reviewer=reviewer):
                self.states.update({'%13': 'Idle', '%12': 'Idle', '%21': 'Idle'})
                row = dict(worker='%13', worker_thread=WORKER_THREAD, reviewer=reviewer, reviewer_thread=THREAD,
                           name='Fix the bug', agent='codex', seen_working=True, created=time.time(), rounds=3,
                           paused=True, restart={'rounds': 3, 'paused': True})
                self.file.write_text(json.dumps([row]))
                entries = [self.worker, dict(self.reviewer, id=reviewer)]
                self.send.reset_mock()
                self.observe(entries=entries)
                self.send.assert_called_once()
                self.assertEqual(review_links.paused(), {})
                self.assertTrue(self.links()[0]['awaiting'])
                self.review_reply = Mock(return_value=FINDINGS)
                self.observe(entries=entries)
                self.assert_one_cap(1, reviewer)
                self.review_reply = None

    def test_upgrade_keeps_counts_without_accepting_a_legacy_restart_as_shared(self):
        for limit in (3, 5):
            for reverse in (False, True):
                for source, progress in (('user', 0), ('user', 1), ('background', 0), (None, 0)):
                    with self.subTest(limit=limit, reverse=reverse, source=source, progress=progress):
                        # The first reviewer reached the old cap, then disappeared from discovery. The second
                        # reviewer still had the old count and was the only one to see Mak start a new task.
                        first = dict(worker='%13', worker_thread=WORKER_THREAD, reviewer='%12', reviewer_thread=THREAD,
                                     name='Fix the bug', agent='codex', seen_working=False, created=time.time(),
                                     rounds=limit, paused=True)
                        if limit == 5:
                            first.update(limit=5, grant_rounds=3)
                        second = dict(first, reviewer='%21', seen_working=source is not None, rounds=limit - 1,
                                      paused=False)
                        if source is not None:
                            second['restart'] = dict(rounds=limit - 1 - progress, empty_rounds=0, stale_rounds=0,
                                                     paused=False)
                        self.file.write_text(json.dumps([second, first] if reverse else [first, second]))
                        entries = [self.worker, dict(self.reviewer, id='%21')]
                        self.states['%21'] = 'Idle'
                        self.turn_source = lambda _: source
                        self.review_reply = Mock(return_value=FINDINGS)
                        self.send.reset_mock()
                        self.alert.reset_mock()

                        self.observe(entries=entries)
                        self.observe(entries=entries)
                        expected = {f'%12:{THREAD}': {'rounds': limit}}
                        remaining = limit - 1 if source is None else progress
                        if remaining:
                            expected[f'%21:{THREAD}'] = {'rounds': remaining}
                        self.assertEqual(self.upgrade_cap()['counts'], expected)
                        self.send.assert_not_called()
                        self.alert.assert_called_once()

    def test_upgrade_keeps_a_queued_parent_prompt_from_legacy_reviewers(self):
        self.enterContext(own_time(review_links, time=self.clock))
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Idle'
        ttl = review_links.AGENT_PROMPT_TTL
        for case in ('browser relink', 'TTL elapsed', 'earlier turn first', 'parent finishes after TTL'):
            with self.subTest(case=case):
                self.clock.return_value = 1000
                first = dict(rounds=3, paused=True, agent_prompt=999)
                second = dict(empty_rounds=3, paused=True, agent_prompt=999)
                if case == 'TTL elapsed':
                    second.pop('agent_prompt')  # One reviewer already consumed its copy.
                    second.update(restart=dict(empty_rounds=2, paused=True), seen_working=True)
                self.file.write_text(json.dumps(self.legacy_pair(first, second)))
                self.send.reset_mock()
                self.alert.reset_mock()
                self.turn_source = Mock(return_value=('background', None, None))
                self.observe(elapsed=0, **{'%13': 'Working'})
                if case == 'earlier turn first':
                    self.turn_source.return_value = ('user', 995, 1001)
                    self.observe(elapsed=2, **{'%13': 'Idle'})
                    self.assertEqual(self.upgrade_cap().get('agent_prompt'), 999)
                    self.send.assert_not_called()
                    self.observe(elapsed=1, **{'%13': 'Working'})
                self.turn_source.return_value = ('user', 1004, 1005)
                elapsed = 6
                if case == 'parent finishes after TTL':
                    self.turn_source.return_value = ('user', 1004, 999 + ttl + 1)
                    elapsed = ttl + 2
                self.observe(elapsed=elapsed, **{'%13': 'Idle'})
                self.observe()
                self.send.assert_not_called()
                self.assertEqual(self.upgrade_cap()['agent_prompt'], 999)
                self.alert.assert_called_once()

                if case == 'browser relink':
                    self.add(worker_thread=WORKER_THREAD)
                    self.assertEqual(review_links.paused(), {})
                elif case == 'TTL elapsed':
                    self.turn_source.return_value = ('user', 999 + ttl + 1, 999 + ttl + 2)
                    self.observe(elapsed=ttl)
                    self.assertEqual(review_links.paused(), {})

    def test_upgrade_judges_an_untimed_turn_against_the_kept_parent_marker(self):
        # Antigravity turns have no prompt time. A watched turn inside the marker window stays an agent turn;
        # a watched Mak turn after the window clears the pause.
        self.enterContext(own_time(review_links, time=self.clock))
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Idle'
        ttl = review_links.AGENT_PROMPT_TTL
        for label, start in (('inside the window', 1002), ('after the window', 999 + ttl + 1)):
            with self.subTest(label=label):
                self.clock.return_value = 1000
                self.file.write_text(json.dumps(self.legacy_pair(dict(rounds=3, paused=True, agent_prompt=999),
                                                                 dict(empty_rounds=3, paused=True, agent_prompt=999))))
                self.send.reset_mock()
                self.turn_source = Mock(return_value=('background', None, None))
                self.observe(elapsed=0)
                self.upgrade_cap()
                self.turn_source.return_value = 'user'
                self.observe(elapsed=start - 1000, **{'%13': 'Working'})
                self.observe(**{'%13': 'Idle'})
                self.observe()
                if start > 999 + ttl:
                    self.assertEqual(review_links.paused(), {})
                    self.assertFalse(self.rows()[-1].get('counts'))
                else:
                    self.assertEqual(self.upgrade_cap()['agent_prompt'], 999)
                    self.send.assert_not_called()

    def test_upgrade_reads_a_parent_marker_recorded_during_the_tick(self):
        # The parent records its marker before it sends the prompt. A turn readable in this tick must see it.
        self.enterContext(own_time(review_links, time=self.clock))
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Idle'
        for observed in (False, True):
            with self.subTest(observed=observed):
                self.clock.return_value = 1000
                self.file.write_text(json.dumps(self.legacy_pair(dict(rounds=1), dict(empty_rounds=2))))
                self.send.reset_mock()
                self.turn_source = Mock(return_value=('background', None, None))
                self.observe(elapsed=0)
                self.upgrade_cap()
                if observed:
                    self.observe(**{'%13': 'Working'})

                def parent_turn(worker):
                    review_links.agent_prompt('%13', worker_thread=WORKER_THREAD)
                    now = review_links.time.time()
                    return ('user', now + 0.1, now + 0.9)
                self.turn_source = Mock(side_effect=parent_turn)
                self.observe(**{'%13': 'Idle'})
                self.observe()
                self.assertIn('agent_prompt', self.upgrade_cap())
                self.send.assert_not_called()

    def test_upgrade_judges_a_timed_turn_by_its_own_start_not_an_earlier_agent_flag(self):
        # A parent turn seen Working inside the window can end before a Mak turn that starts after it.
        self.enterContext(own_time(review_links, time=self.clock))
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Idle'
        ttl = review_links.AGENT_PROMPT_TTL
        for label, start in (('Mak after the window', 999 + ttl + 0.1), ('parent inside the window', 999 + ttl - 0.4)):
            with self.subTest(label=label):
                self.clock.return_value = 1000
                self.file.write_text(json.dumps(self.legacy_pair(dict(rounds=3, paused=True, agent_prompt=999),
                                                                 dict(empty_rounds=3, paused=True, agent_prompt=999))))
                self.send.reset_mock()
                self.turn_source = Mock(return_value=('background', None, None))
                self.observe(elapsed=0)
                self.observe(elapsed=ttl - 1.5, **{'%13': 'Working'})
                self.turn_source.return_value = ('user', start, 999 + ttl + 0.9)
                self.observe(elapsed=2, **{'%13': 'Idle'})
                self.observe()
                if label == 'Mak after the window':
                    self.assertEqual(review_links.paused(), {})
                else:
                    self.assertEqual(self.upgrade_cap()['agent_prompt'], 999)
                    self.send.assert_not_called()

    def test_upgrade_keeps_a_live_agent_flag_when_the_marker_was_consumed(self):
        # Old watchers popped the parent's marker and kept only restart.agent while its turn ran.
        self.enterContext(own_time(review_links, time=self.clock))
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Idle'
        for path in ('migration', 'conflicting bind'):
            with self.subTest(path=path):
                self.clock.return_value = 1000
                rows = self.legacy_pair(dict(rounds=3, restart=dict(rounds=1, agent=True)),
                                        dict(empty_rounds=2, restart=dict(empty_rounds=1, agent=True)))
                if path == 'conflicting bind':
                    rows[0].update(limit=5, grant_rounds=3)
                    rows[1].update(worker_thread=None, paused=False)
                self.file.write_text(json.dumps(rows))
                self.send.reset_mock()
                self.turn_source = Mock(return_value=('user', None, 1001))
                self.observe(elapsed=0, **{'%13': 'Working'})
                self.observe(**{'%13': 'Idle'})
                self.observe()
                self.upgrade_cap()
                self.send.assert_not_called()

    def test_upgrade_alerts_once_for_bound_and_unbound_caps_of_one_conversation(self):
        self.enterContext(own_time(review_links, time=self.clock))
        late = [dict(self.reviewer, id=pane) for pane in ('%22', '%23')]
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states.update({'%21': 'Idle', '%22': 'Idle', '%23': 'Idle'})
        self.turn_source = Mock(return_value=('background', None, None))
        hidden = [dict(self.worker, thread=None), *self.entries[1:]]
        found = [*self.entries, *late]
        # Each case lists the discovery result of each poll. A one-poll gap must not send a second alert.
        for reverse, gap, polls in ((False, 'none', (None, found, found)), (True, 'none', (None, found, found)),
                                    (False, 'first poll', (hidden, found, found)),
                                    (False, 'after the bound alert', (None, hidden, found, found))):
            with self.subTest(reverse=reverse, discovery_gap=gap):
                self.clock.return_value = 1000
                rows = self.legacy_pair(dict(rounds=1), dict(empty_rounds=2))
                rows += [dict(row, reviewer=pane, worker_thread=None)
                         for row, pane in zip(self.legacy_pair(dict(rounds=1), dict(empty_rounds=1)), ('%22', '%23'))]
                self.file.write_text(json.dumps(rows[::-1] if reverse else rows))
                self.alert.reset_mock()
                self.observe(elapsed=0, entries=polls[0])
                for entries in polls[1:]:
                    self.observe(entries=entries)
                self.alert.assert_called_once()
                self.assertTrue(self.upgrade_cap()['upgrade_alerted'])

    def test_parent_send_stamp_marks_live_caps_and_survives_a_bind(self):
        self.enterContext(own_time(review_links, time=self.clock))
        self.clock.return_value = 1000
        rows = [dict(row, worker_thread=WORKER_THREAD) for row in self.rows() if not row.get('cap')]
        rows += [dict(cap=True, worker='%13', worker_thread=WORKER_THREAD, name='Live', parent_send_at=900),
                 dict(cap=True, worker='%13', worker_thread=None, name='Saved', saved_at=990)]
        self.file.write_text(json.dumps(rows))
        parent_send()
        caps = {row['name']: row for row in self.rows() if row.get('cap')}
        self.assertEqual(caps['Live']['parent_send_at'], 1000)
        self.assertNotIn('parent_send_at', caps['Saved'])
        # The newest stamp and the newest parent marker survive a bind, whichever side holds them.
        for bound, unbound in ((dict(parent_send_at=1001), dict(agent_prompt=999)),
                               (dict(agent_prompt=999), dict(parent_send_at=1001))):
            for conflict in (False, True):
                with self.subTest(bound=bound, unbound=unbound, conflict=conflict):
                    rows = [dict(cap=True, worker='%13', worker_thread=WORKER_THREAD, name='Bound', **bound),
                            dict(cap=True, worker='%13', worker_thread=None, name='Unbound', **unbound,
                                 **(dict(limit=5) if conflict else {}))]
                    review_links._bind_worker(rows, '%13', WORKER_THREAD)
                    cap, = rows
                    self.assertEqual((cap.get('agent_prompt'), cap.get('parent_send_at')), (999, 1001))

    def test_upgrade_holds_for_a_parent_turn_after_a_failed_send(self):
        # The send failed after the stamp, or the parent's turn started before agent_prompt() ran.
        self.enterContext(own_time(review_links, time=self.clock))
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Idle'
        self.clock.return_value = 1000
        self.file.write_text(json.dumps(self.legacy_pair(dict(rounds=3), dict(empty_rounds=2))))
        self.observe(elapsed=0)
        self.clock.return_value = 1001
        parent_send()
        for source in (('user', 1002, 1004), ('user', 1001 + review_links.AGENT_PROMPT_TTL - 1, 1700)):
            with self.subTest(source=source):
                self.turn_source = Mock(return_value=source)
                self.observe(**{'%13': 'Working'})
                self.observe(**{'%13': 'Idle'})
                self.assertEqual(self.upgrade_cap()['paused'], 'upgrade')
                self.send.assert_not_called()
        # A Mak turn that starts after the window clears the pause.
        self.turn_source = Mock(return_value=('user', 1001 + review_links.AGENT_PROMPT_TTL, 1800))
        self.observe(**{'%13': 'Working'})
        self.observe(**{'%13': 'Idle'})
        self.assertFalse([row for row in self.rows() if row.get('cap') and row.get('paused') == 'upgrade'])

    def test_upgrade_does_not_clear_on_a_replayed_turn_it_already_judged(self):
        # A transcript reader can return the last completion again after a background turn without a reply.
        self.enterContext(own_time(review_links, time=self.clock))
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Idle'
        for replay in (('user', 999, 1003), ('user', None, 1003)):
            with self.subTest(replay=replay):
                self.clock.return_value = 1000
                self.file.write_text(json.dumps(self.legacy_pair(
                    dict(rounds=3, restart=dict(rounds=1, agent=True)),
                    dict(empty_rounds=2, restart=dict(empty_rounds=1, agent=True)))))
                self.send.reset_mock()
                self.turn_source = Mock(return_value=('user', 999, 1003))
                self.observe(elapsed=0, **{'%13': 'Working'})
                self.observe(**{'%13': 'Idle'})
                self.assertEqual(self.upgrade_cap()['review_turn_at'], 1003)
                self.turn_source.return_value = replay
                self.observe(**{'%13': 'Working'})
                self.observe(**{'%13': 'Idle'})
                self.observe()
                self.upgrade_cap()
                self.send.assert_not_called()

    def test_upgrade_agent_flag_without_a_marker_holds_the_pause_for_one_turn(self):
        # The flag without a marker comes from an older watcher. Its turn's owner is unknown, so the pause holds
        # until the next Mak turn. A flag from a saved cap never crosses a bind.
        self.enterContext(own_time(review_links, time=self.clock))
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Idle'
        for path in ('migration', 'saved bound cap', 'old watcher tracked a parent turn'):
            with self.subTest(path=path):
                self.clock.return_value = 1000
                self.send.reset_mock()
                rows = self.legacy_pair(dict(rounds=3, restart=dict(rounds=1, agent=True)),
                                        dict(empty_rounds=2, restart=dict(empty_rounds=1, agent=True)))
                if path == 'saved bound cap':
                    rows[0].update(limit=5, grant_rounds=3, saved_at=999)
                    del rows[0]['reviewer']
                    rows[1].update(worker_thread=None, paused=False, restart=dict(empty_rounds=1))
                self.file.write_text(json.dumps(rows))
                paused = lambda: [row for row in self.rows() if row.get('cap') and row.get('paused') == 'upgrade']
                if path == 'old watcher tracked a parent turn':
                    # The previous watcher paused at 1000, saw the parent turn Working and consumed the marker.
                    self.observe(elapsed=0)
                    rows = self.rows()
                    cap, = (row for row in rows if row.get('cap'))
                    cap['restart'] = dict(review_links._restart_state(cap), agent=True)
                    cap.pop('agent_prompt', None)
                    self.file.write_text(json.dumps(rows))
                    self.turn_source = Mock(return_value=('user', 1002, 1005))
                    self.observe(**{'%13': 'Idle'})
                else:
                    self.turn_source = Mock(return_value=('user', 1001, 1002))
                    self.observe(elapsed=0, **{'%13': 'Working'})
                    self.observe(**{'%13': 'Idle'})
                if path == 'saved bound cap':
                    self.assertFalse(paused())
                    continue
                self.assertTrue(paused())
                self.assertFalse(self.send.called)
                after = self.upgrade_cap()['parent_window_at'] + review_links.AGENT_PROMPT_TTL
                self.clock.return_value = after + 5
                self.turn_source = Mock(return_value=('user', after, after + 2))
                self.observe(**{'%13': 'Working'})
                self.observe(**{'%13': 'Idle'})
                self.assertFalse(paused())

    def test_upgrade_agent_flag_survives_a_read_without_its_completion(self):
        # An older watcher saw a parent turn Working at 1002 and consumed its marker. Reads that do not show a
        # completion after the pause must keep that evidence until the parent turn's completion is read.
        self.enterContext(own_time(review_links, time=self.clock))
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Idle'
        for first_read in (('unknown', None, None), ('user', None, None), ('user', 990, 999), ('background', 995, 998)):
            with self.subTest(first_read=first_read):
                self.clock.return_value = 1000
                self.send.reset_mock()
                self.file.write_text(json.dumps(self.legacy_pair(dict(rounds=3), dict(empty_rounds=2))))
                self.turn_source = Mock(return_value=('background', None, None))
                self.observe(elapsed=0, **{'%13': 'Idle'})
                rows = self.rows()
                cap, = (row for row in rows if row.get('cap'))
                cap['restart'] = dict(review_links._restart_state(cap), agent=True)
                cap.pop('agent_prompt', None)
                self.file.write_text(json.dumps(rows))
                self.turn_source = Mock(return_value=first_read)
                self.observe(**{'%13': 'Idle'})
                self.turn_source = Mock(return_value=('user', 1002, 1004))
                self.observe(**{'%13': 'Idle'})
                self.observe(**{'%13': 'Idle'})
                self.assertEqual(self.upgrade_cap()['paused'], 'upgrade')
                self.send.assert_not_called()
                # The next Mak turn after the parent window clears the pause.
                after = self.upgrade_cap()['parent_window_at'] + review_links.AGENT_PROMPT_TTL
                self.clock.return_value = after + 5
                self.turn_source = Mock(return_value=('user', after, after + 2))
                self.observe(**{'%13': 'Working'})
                self.observe(**{'%13': 'Idle'})
                self.assertFalse([row for row in self.rows() if row.get('cap') and row.get('paused') == 'upgrade'])

    def test_upgrade_agent_flag_spent_on_an_earlier_turn_still_covers_the_queued_parent_turn(self):
        # An older watcher saw a turn Working while a parent prompt was queued, set the flag and consumed the
        # marker. The flag cannot say which turn was the parent's, so spending it opens a parent window.
        self.enterContext(own_time(review_links, time=self.clock))
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Idle'
        for seen in ('between polls', 'Working'):
            with self.subTest(parent_turn_seen=seen):
                self.clock.return_value = 1000
                self.send.reset_mock()
                self.file.write_text(json.dumps(self.legacy_pair(dict(rounds=3), dict(empty_rounds=2))))
                self.turn_source = Mock(return_value=('background', None, None))
                self.observe(elapsed=0, **{'%13': 'Idle'})
                rows = self.rows()
                cap, = (row for row in rows if row.get('cap'))
                cap['restart'] = dict(review_links._restart_state(cap), agent=True)
                cap.pop('agent_prompt', None)
                self.file.write_text(json.dumps(rows))
                self.clock.return_value = 1004
                self.turn_source = Mock(return_value=('user', 1001, 1004))
                self.observe(**{'%13': 'Idle'})
                self.clock.return_value = 1006
                self.turn_source = Mock(return_value=('user', 1005, 1006))
                if seen == 'Working':
                    self.observe(**{'%13': 'Working'})
                self.observe(**{'%13': 'Idle'})
                self.observe(**{'%13': 'Idle'})
                self.assertEqual(self.upgrade_cap()['paused'], 'upgrade')
                self.send.assert_not_called()
                self.assertGreaterEqual(self.upgrade_cap()['parent_window_at'], 1004)
                # A Mak turn that starts after the window clears the pause.
                after = self.upgrade_cap()['parent_window_at'] + review_links.AGENT_PROMPT_TTL
                self.clock.return_value = after + 5
                self.turn_source = Mock(return_value=('user', after, after + 2))
                self.observe(**{'%13': 'Working'})
                self.observe(**{'%13': 'Idle'})
                self.assertFalse([row for row in self.rows() if row.get('cap') and row.get('paused') == 'upgrade'])

    def test_upgrade_parent_evidence_survives_a_turn_that_started_before_it(self):
        self.enterContext(own_time(review_links, time=self.clock))
        self.enterContext(own_time(sys.modules[__name__], time=self.clock))
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Idle'
        ttl = review_links.AGENT_PROMPT_TTL
        earlier_end = 1002 + ttl + 5
        for evidence, seen, first_read in product(('stamp', 'marker', 'both', 'flag'),
                                                   ('Working', 'between polls'),
                                                   ('completion', 'none', 'replay', 'untimed start')):
            # A legacy flag requires a Working poll by the old watcher. Its stored restart forces that path.
            if evidence == 'flag' and seen == 'between polls':
                continue
            with self.subTest(evidence=evidence, seen=seen, first_read=first_read):
                self.clock.return_value = 1000
                self.file.write_text(json.dumps(self.legacy_pair(dict(rounds=3), dict(empty_rounds=2))))
                self.send.reset_mock()
                self.turn_source = Mock(return_value=('background', None, None))
                self.observe(elapsed=0, **{'%13': 'Idle'})
                self.assertEqual(self.upgrade_cap()['upgrade_at'], 1000)

                self.turn_source.return_value = ('user', 1001, None)
                if seen == 'Working':
                    self.observe(elapsed=1, **{'%13': 'Working'})
                self.clock.return_value = 1002
                if evidence in ('stamp', 'both'):
                    parent_send()
                if evidence in ('marker', 'both'):
                    review_links.agent_prompt('%13', worker_thread=WORKER_THREAD)
                if evidence == 'flag':
                    rows = self.rows()
                    cap, = (row for row in rows if row.get('cap'))
                    cap['restart']['agent'] = True
                    self.file.write_text(json.dumps(rows))
                elif seen == 'Working':
                    self.observe(elapsed=0, **{'%13': 'Working'})

                self.clock.return_value = earlier_end
                if first_read == 'none':
                    self.turn_source.return_value = ('unknown', None, None)
                    self.observe(elapsed=0, **{'%13': 'Idle'})
                # Review round 7: a completion can carry a finish time and no start time.
                self.turn_source.return_value = ('user', None if first_read == 'untimed start' else 1001, earlier_end)
                self.observe(elapsed=0.25, **{'%13': 'Idle'})
                if first_read == 'replay':
                    self.observe(elapsed=0.25, **{'%13': 'Idle'})

                self.clock.return_value = earlier_end + 1
                self.turn_source.return_value = ('user', earlier_end + 1, None)
                if seen == 'Working':
                    self.observe(elapsed=0, **{'%13': 'Working'})
                self.clock.return_value = earlier_end + 3
                self.turn_source.return_value = ('user', earlier_end + 1, earlier_end + 3)
                self.observe(elapsed=0, **{'%13': 'Idle'})
                self.send.assert_not_called()
                cap, = (row for row in self.rows() if row.get('cap'))
                self.assertEqual(cap.get('paused'), 'upgrade')
                self.assertEqual(cap['parent_window_at'], earlier_end)
                if evidence in ('marker', 'both'):
                    self.assertEqual(cap['agent_prompt'], 1002)

                after = cap['parent_window_at'] + ttl + 1
                self.clock.return_value = after
                self.turn_source.return_value = ('user', after, None)
                if seen == 'Working':
                    self.observe(elapsed=0, **{'%13': 'Working'})
                self.turn_source.return_value = ('user', after, after + 2)
                self.observe(elapsed=2, **{'%13': 'Idle'})
                self.assertEqual(review_links.paused(), {})

    def test_upgrade_parent_window_is_judged_from_the_send_not_the_renewal(self):
        # Review round 8: a Claude queued prompt reads with the queue time as its start. That turn started after the
        # send, so it is the parent's own turn; it must not renew the window a second time.
        self.enterContext(own_time(review_links, time=self.clock))
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Idle'
        ttl = review_links.AGENT_PROMPT_TTL
        earlier_end = 1002 + ttl + 5
        # Round 9: the parent's own turn can also read with no start, or start before its post-delivery marker.
        for seen, parent_start, marker in product(('Working', 'between polls'), (1003, None), (None, 1004)):
            with self.subTest(seen=seen, parent_start=parent_start, marker=marker):
                self.clock.return_value = 1000
                self.file.write_text(json.dumps(self.legacy_pair(dict(rounds=3), dict(empty_rounds=2))))
                self.send.reset_mock()
                self.turn_source = Mock(return_value=('background', None, None))
                self.observe(elapsed=0, **{'%13': 'Idle'})
                self.clock.return_value = 1002
                parent_send()
                if marker is not None:
                    self.clock.return_value = marker
                    review_links.agent_prompt('%13', worker_thread=WORKER_THREAD)
                self.clock.return_value = earlier_end
                self.turn_source = Mock(return_value=('user', 1001, earlier_end))
                self.observe(**{'%13': 'Idle'})
                self.clock.return_value = earlier_end + 3
                self.turn_source = Mock(return_value=('user', parent_start, earlier_end + 3))
                if seen == 'Working':
                    self.observe(**{'%13': 'Working'})
                self.observe(**{'%13': 'Idle'})
                self.assertEqual(self.upgrade_cap()['paused'], 'upgrade')
                self.send.assert_not_called()
                # Mak's turn starts 1 s after the one renewed window ends.
                mak = earlier_end + ttl + 1
                self.clock.return_value = mak + 2
                self.turn_source = Mock(return_value=('user', mak, mak + 2))
                if seen == 'Working':
                    self.observe(**{'%13': 'Working'})
                self.observe(**{'%13': 'Idle'})
                self.assertEqual(review_links.paused(), {})

    def test_upgrade_parent_window_renews_once(self):
        self.enterContext(own_time(review_links, time=self.clock))
        self.enterContext(own_time(sys.modules[__name__], time=self.clock))
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Idle'
        self.clock.return_value = 1000
        self.file.write_text(json.dumps(self.legacy_pair(dict(rounds=3), dict(empty_rounds=2))))
        self.turn_source = Mock(return_value=('background', None, None))
        self.observe(elapsed=0)
        self.clock.return_value = 1002
        review_links.agent_prompt('%13', worker_thread=WORKER_THREAD)
        self.clock.return_value = 1004

        # The unrelated user turn started after the marker and before the newer stamp.
        earlier_end = 1004 + review_links.AGENT_PROMPT_TTL + 5
        earlier_turn = ('user', 1003, earlier_end)

        def read_after_parent_send(_worker):
            parent_send()
            self.clock.return_value = earlier_end + 1
            self.turn_source.side_effect = None
            return earlier_turn

        self.turn_source.side_effect = read_after_parent_send
        self.turn_source.return_value = earlier_turn
        for elapsed in (0, 1, 2):
            self.observe(elapsed=elapsed)
            cap = self.upgrade_cap()
            self.assertEqual(cap['parent_window_at'], earlier_end)
            self.assertEqual(cap['review_turn_at'], earlier_end)

        self.turn_source.return_value = ('user', earlier_end + 5, earlier_end + 7)
        self.observe(elapsed=1, **{'%13': 'Working'})
        self.observe(elapsed=2, **{'%13': 'Idle'})
        self.assertEqual(self.upgrade_cap()['parent_window_at'], earlier_end)
        self.send.assert_not_called()

        # The transcript now shows Mak's new turn. The earlier user completion is no longer returned.
        after = earlier_end + review_links.AGENT_PROMPT_TTL + 1
        self.clock.return_value = after + 2
        self.turn_source.return_value = ('user', after, after + 2)
        self.observe(elapsed=0)  # B1896: no poll saw this turn, so the next poll judges it
        self.observe(elapsed=1)
        self.assertEqual(review_links.paused(), {})

    def test_upgrade_alert_for_an_unbound_cap_waits_only_for_the_current_conversation(self):
        self.enterContext(own_time(review_links, time=self.clock))
        self.turn_source = Mock(return_value=('background', None, None))
        for alerted, calls, gap, old_fails in ((True, 1, False, False), (False, 2, False, False),
                                               (True, 1, True, False), (False, 2, True, False), (False, 4, True, True)):
            with self.subTest(old_cap_alerted=alerted, discovery_gap=gap, old_alert_fails=old_fails):
                self.clock.return_value = 1000
                old = dict(cap=True, worker='%13', worker_thread='old-thread', name='Old', paused='upgrade',
                           upgrade_at=990, saved_at=990, upgrade_alerted=alerted)
                rows = [dict(row, reviewer=pane, worker_thread=None)
                        for row, pane in zip(self.legacy_pair(dict(rounds=1), dict(empty_rounds=1)), ('%22', '%23'))]
                self.file.write_text(json.dumps([old, *rows]))
                self.alert.reset_mock()
                entries = [dict(self.worker, thread=None), *self.entries[1:]] if gap else None
                # The old conversation's alert can keep failing. The unbound alert must not wait on it.
                def push(title, text, *args, **kwargs):
                    if old_fails and '“Old”' in text:
                        raise RuntimeError('push failed')
                self.alert.side_effect = push
                self.observe(elapsed=0, entries=entries)
                self.observe(entries=entries)
                if old_fails:
                    self.observe(entries=entries)
                self.assertEqual(self.alert.call_count, calls)
                unbound, = (row for row in self.rows() if row.get('cap') and row['worker_thread'] is None)
                self.assertTrue(unbound['upgrade_alerted'])

    def test_upgrade_pause_clears_for_a_timed_mak_turn_between_idle_ticks(self):
        self.enterContext(own_time(review_links, time=self.clock))
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Idle'
        for label, source, marker in (
                ('new Mak turn', ('user', 1002, 1004), {}),
                ('starts at upgrade', ('user', 1000, 1004), {}),
                ('old Mak turn', ('user', 999, 1004), {}),
                ('queued parent', ('user', 1002, 1004), dict(agent_prompt=999)),
                ('queued parent finishes after TTL', ('user', 1002, 1604), dict(agent_prompt=999)),
                ('already seen', ('user', 1002, 1004), dict(review_turn_at=1004)),
                ('background', ('background', 1002, 1004), {}),
                ('clipped', ('unknown', 1002, 1004), {}),
                ('untimed', 'user', {}),
                ('missing finish', ('user', 1002, None), {}),
        ):
            with self.subTest(label=label):
                self.clock.return_value = 1000
                rows = self.legacy_pair(dict(rounds=1), dict(empty_rounds=2))
                self.file.write_text(json.dumps(rows))
                self.turn_source = Mock(return_value=('background', None, None))
                self.alert.reset_mock()
                self.observe(elapsed=0)
                self.upgrade_cap()
                rows = self.rows()
                next(row for row in rows if row.get('cap')).update(marker)
                self.file.write_text(json.dumps(rows))
                self.turn_source.reset_mock()
                self.turn_source.return_value = source
                elapsed = 606 if label == 'queued parent finishes after TTL' else 6
                self.observe(elapsed=elapsed)
                self.turn_source.assert_called_once_with(self.worker)
                if label in ('new Mak turn', 'starts at upgrade'):
                    cap, = (row for row in self.rows() if row.get('cap'))
                    self.assertEqual(review_links.paused(), {})
                    self.assertFalse({'upgrade_alerted', 'upgrade_at'} & cap.keys())
                    self.assertFalse(cap.get('counts'))
                    self.assertIn('cap_reset', cap)
                else:
                    cap = self.upgrade_cap()
                    self.assertEqual({field: cap.get(field) for field in marker}, marker)
                self.alert.assert_called_once()
                self.send.assert_not_called()

    def test_upgrade_alerts_once_before_discovery_and_keeps_the_alert_on_binding(self):
        self.enterContext(own_time(review_links, time=self.clock))
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Idle'
        self.turn_source = Mock(return_value=('background', None, None))
        for bind in (False, True):
            with self.subTest(bind=bind):
                self.clock.return_value = 1000
                rows = self.legacy_pair(dict(rounds=1), dict(empty_rounds=2))
                for row in rows:
                    row['worker_thread'] = None
                self.file.write_text(json.dumps(rows))
                self.alert.reset_mock()
                undiscovered = [dict(self.worker, thread=None, pane_name='Worker tab'), *self.entries[1:]]
                self.observe(entries=undiscovered, elapsed=0)
                self.observe(entries=undiscovered)
                self.alert.assert_called_once()
                self.assertIn('Worker tab', self.alert.call_args.args[1])
                cap = self.upgrade_cap()
                self.assertIsNone(cap['worker_thread'])
                self.assertTrue(cap['upgrade_alerted'])
                if bind:
                    # Binding to a newer paused cap must keep the alert and time of the unresolved cap.
                    rows = self.rows()
                    rows.append(dict(cap=True, worker='%13', worker_thread=WORKER_THREAD,
                                     paused='upgrade', upgrade_at=1003))
                    self.file.write_text(json.dumps(rows))
                    self.observe()
                    cap = self.upgrade_cap()
                    self.assertEqual((cap['worker_thread'], cap['upgrade_at']), (WORKER_THREAD, 1000))
                    self.assertTrue(cap['upgrade_alerted'])
                    self.alert.assert_called_once()
                self.send.assert_not_called()

    def test_upgrade_retries_failed_alert_until_one_success_across_watcher_restart(self):
        self.enterContext(own_time(review_links, time=self.clock))
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Idle'
        self.turn_source = Mock(return_value=('background', None, None))
        for failures in (1, 2):
            with self.subTest(failures=failures):
                self.clock.return_value = 1000
                self.file.write_text(json.dumps(self.legacy_pair(dict(rounds=1), dict(empty_rounds=2))))
                successful = Mock()
                self.alert.reset_mock()

                def alert(*args):
                    if self.alert.call_count <= failures:
                        raise OSError('cannot queue alert')
                    successful(*args)

                self.alert.side_effect = alert
                for _ in range(failures):
                    self.observe()
                    successful.assert_not_called()
                    self.assertFalse(self.upgrade_cap().get('upgrade_alerted'))
                self.observe()
                successful.assert_called_once()
                self.assertEqual(self.alert.call_count, failures + 1)
                self.assertTrue(self.upgrade_cap()['upgrade_alerted'])

                spec = importlib.util.spec_from_file_location('restarted_review_links', review_links.__file__)
                restarted = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(restarted)
                restarted.FILE = self.file
                with own_time(restarted, time=self.clock, monotonic=self.clock):
                    restarted.observe(self.entries, self.status, self.send, self.reply, alert=self.alert,
                                      turn_source=self.turn_source)
                successful.assert_called_once()
                self.assertEqual(self.alert.call_count, failures + 1)
                self.send.assert_not_called()

    def test_binding_keeps_live_unbound_progress_and_pauses_on_conflicting_saved_cap(self):
        for limit in (3, 5):
            with self.subTest(limit=limit):
                self.states.update({'%13': 'Idle', '%12': 'Idle'})
                live = dict(worker='%13', reviewer='%12', reviewer_thread=None, name='Fix the bug', agent='codex',
                            seen_working=True, created=time.time(), rounds=1, paused=False)
                saved = dict(worker='%13', worker_thread=WORKER_THREAD, saved_at=time.time(), rounds=limit, paused=True)
                if limit == 5:
                    saved.update(limit=5, grant_rounds=3)
                self.file.write_text(json.dumps([live, saved]))
                self.turn_source = lambda _: 'background'
                self.send.reset_mock()
                self.alert.reset_mock()
                self.observe()
                self.send.assert_not_called()
                self.alert.assert_called_once()
                cap = self.upgrade_cap()
                self.assertEqual(cap['counts'], {f'%12:{THREAD}': {'rounds': 1},
                                                 review_links.UNOWNED: {'rounds': limit}})
                self.assertNotIn('limit', cap)

    def test_malformed_legacy_fields_do_not_stop_healthy_reviews_or_listing(self):
        for bad in (dict(review_prompts=None), dict(parent_stage='broken'),
                    dict(rounds='3', grant_rounds=[], restart={'rounds': {}},
                         review_prompts=[None, ['review-summary', 'never']])):
            with self.subTest(bad=bad):
                self.states.update({'%13': 'Idle', '%12': 'Idle'})
                live = dict(worker='%13', worker_thread=WORKER_THREAD, reviewer='%12', reviewer_thread=THREAD,
                            name='Fix the bug', agent='codex', seen_working=True, created=time.time())
                self.file.write_text(json.dumps([dict(live, worker='%20', reviewer='%21', **bad), [], live]))
                self.assertEqual(review_links.reviewed_by(), {'%20': ['%21'], '%13': ['%12']})
                self.assertFalse(review_links.in_parent_stage('%20', WORKER_THREAD))
                self.send.reset_mock()
                self.observe()
                self.send.assert_called_once()
                self.assertIn('finished a turn', self.send.call_args.args[1])

    def test_agent_link_during_feedback_keeps_the_conversation_rounds(self):
        for limit in (3, 5):
            with self.subTest(limit=limit):
                self.file.write_text('[]')
                self.entries = [self.worker, self.reviewer]
                self.states.update({'%13': 'Idle', '%12': 'Idle', '%21': 'Idle'})
                self.review_reply = None
                self.add(worker_thread=WORKER_THREAD)
                parent = self.add_parent(limit)
                for _ in range(2):
                    self.request_review()
                    self.finish_review()
                if limit == 5:
                    self.request_review()
                    self.finish_review()  # summary at round three
                    self.request_review()
                    self.assertTrue(review_links.agent_prompt('%13', parent['id'], parent['thread']))
                    self.request_review()
                    self.finish_review()  # fourth finding
                self.observe(**{'%13': 'Working'})
                self.entries.append(dict(self.reviewer, id='%21'))
                with patch.object(server.agent_tabs, 'live_status', self.status):
                    server.agent_tabs.link_pair({'worker': '%13', 'reviewer': '%21'}, self.entries, self.reply)
                self.observe()  # B sees the still-running fix for the first time
                self.observe(**{'%13': 'Idle'})
                self.send.reset_mock()
                self.alert.reset_mock()
                self.review_reply = lambda entry, _: FINDINGS if entry is self.reviewer else None
                self.finish_review(FINDINGS)
                self.assert_one_cap(limit)
                self.send.assert_called_once()
                self.assertIn(f'Stopped after {limit} review rounds: the reviewer tab (%12)', self.send.call_args.args[1])
                self.assert_mak_alert(rounds=limit)
                self.assertEqual(review_links.paused(), {'%13': ['%12', '%21']})

    def stopped_review_prompt(self, agent, limit, *, legacy=False):
        self.file.write_text('[]')
        self.entries = [self.worker, self.reviewer]
        self.states.update({'%13': 'Idle', '%12': 'Idle'})
        self.worker.update(agent=agent, transcript=str(self.file.parent / 'worker.jsonl'))
        self.turn_source = None
        self.alert.reset_mock()
        self.add(agent=agent, worker_thread=WORKER_THREAD)
        parent = self.add_parent(limit)
        self.fail_to_limit()
        if limit == 5:
            summary = next(call.args[1] for call in reversed(self.send.call_args_list) if call.args[0] == self.worker)
            self.write_worker_turn(summary)
            self.turn_source = server.review_turn_source
            self.request_review()
            self.turn_source = None
            self.assertTrue(review_links.agent_prompt('%13', parent['id'], parent['thread']))
            self.alert.reset_mock()
            for _ in range(2):
                self.request_review()
                self.finish_review(FINDINGS)
        self.assert_mak_stop(rounds=limit)
        stop = self.send.call_args.args[1]
        if legacy:
            row, = self.links()
            row.pop('feedback_turn')
            self.file.write_text(json.dumps([row]))
        self.send.reset_mock()
        self.turn_source = server.review_turn_source
        return stop

    def write_worker_turn(self, prompt, output_size=0, *, hook_blocked=False, mode='w'):
        agent = self.worker['agent']
        now = int(time.time())
        started_at, finished_at = now + 1, now + 2
        if agent == 'antigravity':
            records = [legacy_prompt(dict(type='USER_INPUT', step_index=1, content=f'<USER_REQUEST>{prompt}</USER_REQUEST>'))]
            if output_size:
                records.append(dict(type='PLANNER_RESPONSE', step_index=2, content='x' * output_size))
            records.append(dict(type='AGENT_RESPONSE', step_index=3, content='Done.'))
            started_at = finished_at = None
        else:
            message = claude if agent == 'claude' else codex
            records = [message('user', prompt)]
            if output_size:
                records.append(message('assistant', 'x' * output_size))
            if hook_blocked:
                records.append(dict(type='attachment', attachment={'type': 'hook_blocking_error'}))
            records.append(message('assistant', 'Done.'))
            records[0]['timestamp'] = datetime.fromtimestamp(started_at, timezone.utc).isoformat()
            if agent == 'claude':
                records[0]['uuid'] = str(uuid4())
            records[-1]['timestamp'] = datetime.fromtimestamp(finished_at, timezone.utc).isoformat()
        write_records(Path(self.worker['transcript']), records, mode)
        if output_size:
            # The normal notification reader starts inside the large output record.
            self.assertEqual(server.notification_records(self.worker), records[2:])
        return started_at, finished_at

    def assert_stopped_review(self, limit):
        self.observe()  # An extra idle tick must not reinterpret the same turn.
        self.send.assert_not_called()
        self.assert_one_cap(limit)
        self.assertEqual(review_links.paused(), {'%13': ['%12']})
        self.assertEqual(review_links.escalated(self.entries), {'%13'})
        self.assertNotIn('restart', self.links()[0])

    def assert_reviews_restarted(self):
        self.request_review()
        self.send.assert_called_once()
        self.assertTrue(self.links()[0]['awaiting'])
        self.assertEqual(review_links.paused(), {})
        self.assertEqual(review_links.escalated(self.entries), set())
        self.finish_review()
        self.assert_one_cap(1)

    def test_watcher_restart_during_stopped_feedback_preserves_cap_until_mak_answers(self):
        for agent, limit in product(REVIEW_TRANSCRIPT_AGENTS, (3, 5)):
            with self.subTest(agent=agent, limit=limit):
                stop = self.stopped_review_prompt(agent, limit)
                self.write_worker_turn(stop, CLIPPED_REVIEW_OUTPUT)
                self.observe(**{'%13': 'Working'})  # persist the running turn before the restart
                self.assertEqual(self.links()[0]['feedback_turn']['phase'], 'working')
                with patch.object(review_links, '_last_sent', {}), patch.object(review_links, '_feedback_in_flight', {}):
                    self.observe(**{'%13': 'Idle'})  # the stop turn finishes after the watcher restarts
                    self.assert_stopped_review(limit)
                    self.write_worker_turn('Mak starts another task.')
                    self.assert_reviews_restarted()

    def test_unread_stop_prompt_preserves_an_upgraded_cap_without_a_delivery_marker(self):
        for agent, limit in product(REVIEW_TRANSCRIPT_AGENTS, (3, 5)):
            with self.subTest(agent=agent, limit=limit):
                stop = self.stopped_review_prompt(agent, limit, legacy=True)
                before, = self.links()
                _, finished_at = self.write_worker_turn(stop, CLIPPED_REVIEW_OUTPUT)
                self.assertEqual(self.turn_source(self.worker), ('unknown', None, finished_at))
                self.request_review()
                self.assert_stopped_review(limit)
                after, = self.links()
                for field in ('cap_reset', 'limit', 'grant_rounds'):
                    self.assertEqual(after.get(field), before.get(field), field)
                self.write_worker_turn('Mak starts another task.')
                self.assert_reviews_restarted()

    def test_long_stop_turn_preserves_an_upgraded_cap_without_a_delivery_marker(self):
        for agent, limit in product(REVIEW_TRANSCRIPT_AGENTS, (3, 5)):
            with self.subTest(agent=agent, limit=limit):
                stop = self.stopped_review_prompt(agent, limit, legacy=True)
                times = self.write_worker_turn(stop, LONG_REVIEW_OUTPUT)
                self.assertEqual(self.turn_source(self.worker), ('review-feedback', *times))
                self.request_review()
                self.assert_stopped_review(limit)

    def test_long_mak_turn_restarts_a_paused_cap(self):
        for agent in REVIEW_TRANSCRIPT_AGENTS:
            with self.subTest(agent=agent):
                self.stopped_review_prompt(agent, 3, legacy=True)
                times = self.write_worker_turn('Mak asks to fix the findings.', LONG_REVIEW_OUTPUT)
                self.assertEqual(self.turn_source(self.worker), ('user', *times))
                self.assert_reviews_restarted()

    def test_wider_tail_does_not_skip_a_background_prompt_without_a_reply(self):
        # B289 review r2/r3: a scheduled prompt or wakeup starts a turn that aborts after long tool output.
        for start in (claude('user', '<scheduled-task>Check CI.</scheduled-task>', isSystemInjected=True),
                      dict(type='system', subtype='scheduled_wakeup', content='Wake up.')):
            with self.subTest(start=start.get('subtype') or 'user'):
                self.stopped_review_prompt('claude', 3, legacy=True)
                write_records(Path(self.worker['transcript']), [
                    claude('user', 'An earlier task from Mak.'), claude('assistant', 'Done.'), start,
                    claude('user', [{'type': 'tool_result', 'tool_use_id': 't1', 'content': 'x' * LONG_REVIEW_OUTPUT}]),
                ])
                self.assertEqual(self.turn_source(self.worker)[0], 'unknown')
                self.request_review()
                self.assert_stopped_review(3)

    def test_antigravity_stop_turn_without_a_reply_keeps_the_cap(self):
        # B289 review r3: the whole export is read, but the stop turn ends in an error with no reply.
        stop = self.stopped_review_prompt('antigravity', 3, legacy=True)
        write_records(Path(self.worker['transcript']), [
            dict(type='USER_INPUT', step_index=1, content='<USER_REQUEST>An earlier task from Mak.</USER_REQUEST>'),
            dict(type='AGENT_RESPONSE', step_index=2, content='Done.'),
            dict(type='USER_INPUT', step_index=3, content=f'<USER_REQUEST>{stop}</USER_REQUEST>'),
            dict(type='ERROR_MESSAGE', step_index=4, content='x' * LONG_REVIEW_OUTPUT),
        ])
        self.assertEqual(self.turn_source(self.worker)[0], 'unknown')
        self.request_review()
        self.assert_stopped_review(3)

    def test_antigravity_prompt_from_a_partial_export_does_not_restart(self):
        # B289 review r2: the older Mak step is rewritten inside the normal tail; the stop prompt is beyond 8 MiB.
        stop = self.stopped_review_prompt('antigravity', 3, legacy=True)
        write_records(Path(self.worker['transcript']), [
            dict(type='USER_INPUT', step_index=1, content='<USER_REQUEST>An earlier task from Mak.</USER_REQUEST>'),
            dict(type='AGENT_RESPONSE', step_index=2, content='Done.'),
            dict(type='USER_INPUT', step_index=3, content=f'<USER_REQUEST>{stop}</USER_REQUEST>'),
            dict(type='PLANNER_RESPONSE', step_index=4, content='x' * CLIPPED_REVIEW_OUTPUT),
            dict(type='USER_INPUT', step_index=1, content='<USER_REQUEST>An earlier task from Mak.</USER_REQUEST>'),
            dict(type='AGENT_RESPONSE', step_index=5, content='Done.'),
        ])
        self.assertEqual(server.notification_priority.turn_source(
            'antigravity', server.notification_records(self.worker), distinguish_missing=True), 'user')
        self.assertEqual(self.turn_source(self.worker)[0], 'unknown')
        self.request_review()
        self.assert_stopped_review(3)
        # A partial export cannot show which prompt is newest, even when a new prompt and reply are in the tail.
        # The handoff rule: a clipped prompt keeps the cap. Mak can still restart reviews from Tether.
        with open(self.worker['transcript'], 'a') as stream:
            for record in (dict(type='USER_INPUT', step_index=6, content='<USER_REQUEST>Mak asks again.</USER_REQUEST>'),
                           dict(type='AGENT_RESPONSE', step_index=7, content='Done.')):
                stream.write(json.dumps(record) + '\n')
        self.assertEqual(self.turn_source(self.worker)[0], 'unknown')
        self.assert_stopped_review(3)
        self.write_worker_turn('Mak asks again.')  # a whole export: the newest prompt is known
        self.assert_reviews_restarted()

    def test_wider_tail_does_not_credit_an_earlier_mak_prompt_to_a_turn_without_a_reply(self):
        # B289 review: the stop turn aborts after long tool output, before any assistant record.
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                stop = self.stopped_review_prompt(agent, 3, legacy=True)
                message = claude if agent == 'claude' else codex
                if agent == 'claude':
                    output = claude('user', [{'type': 'tool_result', 'tool_use_id': 't1', 'content': 'x' * LONG_REVIEW_OUTPUT}])
                else:
                    output = {'type': 'response_item',
                              'payload': {'type': 'function_call_output', 'call_id': 't1', 'output': 'x' * LONG_REVIEW_OUTPUT}}
                write_records(Path(self.worker['transcript']), [
                    message('user', 'An earlier task from Mak.'), message('assistant', 'Done.'),
                    message('user', stop), output,
                ])
                self.assertEqual(self.turn_source(self.worker)[0], 'unknown')
                self.request_review()
                self.assert_stopped_review(3)

    def test_out_of_order_antigravity_export_does_not_restart_from_an_older_prompt(self):
        # B289 review: an older Mak step is rewritten after the clipped stop prompt.
        stop = self.stopped_review_prompt('antigravity', 3, legacy=True)
        write_records(Path(self.worker['transcript']), [
            dict(type='USER_INPUT', step_index=1, content='<USER_REQUEST>An earlier task from Mak.</USER_REQUEST>'),
            dict(type='AGENT_RESPONSE', step_index=2, content='Done.'),
            dict(type='USER_INPUT', step_index=3, content=f'<USER_REQUEST>{stop}</USER_REQUEST>'),
            dict(type='PLANNER_RESPONSE', step_index=4, content='x' * CLIPPED_REVIEW_OUTPUT),
            dict(type='USER_INPUT', step_index=1, content='<USER_REQUEST>An earlier task from Mak.</USER_REQUEST>'),
            dict(type='PLANNER_RESPONSE', step_index=5, content='x' * LONG_REVIEW_OUTPUT),
            dict(type='AGENT_RESPONSE', step_index=6, content='Done.'),
        ])
        self.assertEqual(self.turn_source(self.worker)[0], 'unknown')
        self.request_review()
        self.assert_stopped_review(3)

    def test_second_unread_turn_preserves_the_cap(self):
        for agent in REVIEW_TRANSCRIPT_AGENTS:
            with self.subTest(agent=agent):
                stop = self.stopped_review_prompt(agent, 3, legacy=True)
                for prompt in (stop, 'Mak asks to fix the findings.'):
                    self.write_worker_turn(prompt, CLIPPED_REVIEW_OUTPUT)
                    self.request_review()
                    self.assert_stopped_review(3)

    def test_task_stop_does_not_start_a_review_or_reset_rounds(self):
        self.add(agent='claude', worker_thread=WORKER_THREAD)
        self.worker.update(agent='claude', registry='session-registry')
        rows = self.rows()
        cap = next(row for row in rows if row.get('cap'))
        self.set_counts(cap, '%12', rounds=1)
        self.file.write_text(json.dumps(rows))
        self.turn_source = server.review_turn_source
        self.send.reset_mock()
        with injected_prompts.track_send(self.worker, '[Tether] The user stopped a monitor.', 'task-stop') as wire:
            self.write_worker_turn(wire, mode='a')
        self.assertEqual(self.turn_source(self.worker)[0], 'task-stop')
        self.request_review()
        self.send.assert_not_called()
        self.assertEqual(self.links()[0]['rounds'], 1)

    def test_unread_work_turn_requests_review_without_resetting_rounds(self):
        for agent in REVIEW_TRANSCRIPT_AGENTS:
            with self.subTest(agent=agent):
                self.add(agent=agent, worker_thread=WORKER_THREAD)
                rows = self.rows()
                cap = next(row for row in rows if row.get('cap'))
                self.set_counts(cap, '%12', rounds=1)
                self.file.write_text(json.dumps(rows))
                self.worker.update(agent=agent, transcript=str(self.file.parent / 'worker.jsonl'))
                self.turn_source = server.review_turn_source
                self.send.reset_mock()
                self.write_worker_turn('Fix the remaining finding.', CLIPPED_REVIEW_OUTPUT)
                self.request_review()
                self.send.assert_called_once()
                self.assertTrue(self.links()[0]['awaiting'])
                self.assertEqual(self.links()[0].get('rounds'), 1)
                self.assertEqual(self.links()[0].get('cap_reset'), cap.get('cap_reset'))

    def test_long_hook_blocked_stop_turn_recovers_review_feedback(self):
        stop = self.stopped_review_prompt('claude', 3, legacy=True)
        times = self.write_worker_turn(stop, LONG_REVIEW_OUTPUT, hook_blocked=True)
        self.assertEqual(self.turn_source(self.worker), ('review-feedback', *times))
        self.request_review()
        self.assert_stopped_review(3)

    def test_visible_stop_prompt_preserves_an_upgraded_cap_without_a_delivery_marker(self):
        self.fail_to_limit()
        stop = self.send.call_args.args[1]
        legacy, = self.links()
        legacy.pop('feedback_turn', None)
        self.file.write_text(json.dumps([legacy]))
        self.turn_source = server.review_turn_source
        records = [legacy_prompt(codex('user', stop)), codex('assistant', 'Open findings.')]
        self.send.reset_mock()
        with patch.object(server, 'notification_records', return_value=records):
            self.request_review()
            self.send.assert_not_called()
            self.assertEqual(review_links.paused(), {'%13': ['%12']})
            records.extend([codex('user', 'Mak starts another task.'), codex('assistant', 'Done.')])
            self.request_review()
        self.send.assert_called_once()
        self.assertEqual(review_links.paused(), {})

    def test_unresolved_browser_link_does_not_block_ready_reviewer_or_its_own_timeout(self):
        self.add(worker_thread=WORKER_THREAD)
        self.request_review()
        sibling = dict(self.reviewer, id='%21', thread=None)
        self.states['%21'] = 'Idle'
        pending_entries = [dict(self.worker, thread=None), self.reviewer, sibling]
        with server.SEND_LOCK, patch.object(server.agent_tabs, 'live_status', self.status):
            server.agent_tabs.link_pair({'worker': '%13', 'reviewer': '%21'}, pending_entries, self.reply, reset=True)
        self.send.reset_mock()
        self.finish_review()
        self.send.assert_called_once()
        self.assertIn('Feedback from the reviewer tab (%12)', self.send.call_args.args[1])
        with patch.object(review_links.time, 'time', return_value=time.time() + review_links.START_WAIT + 1):
            self.observe()
        self.assertEqual(review_links.reviewed_by(), {'%13': ['%12']})
        self.assert_one_cap(1)

    def test_caps_on_the_same_pane_are_isolated_between_worker_threads(self):
        self.add(worker_thread=WORKER_THREAD, seen_working=True)
        self.observe()
        live, = self.links()
        live.update(rounds=1)
        other = dict(worker='%13', worker_thread=THREAD, saved_at=time.time(), rounds=5, limit=5,
                     grant_rounds=3, paused=True)
        self.file.write_text(json.dumps([other, live]))
        self.finish_review(FINDINGS)
        self.assertEqual(self.links()[0], other)
        self.assertEqual(self.links()[1]['rounds'], 2)
        self.add(reviewer='%22', worker_thread=WORKER_THREAD, reset=True)
        self.assertEqual(self.links()[0], other)
        with self.assertRaisesRegex(ValueError, 'Mak or the parent'):
            review_links.check_cap('%13', THREAD)

    def test_mak_turn_restarts_the_cap_with_a_stopped_sibling(self):
        self.add(worker_thread=WORKER_THREAD)
        self.add(reviewer='%21', worker_thread=WORKER_THREAD, reset=False)
        rows = self.rows()
        cap = next(row for row in rows if row.get('cap'))
        for reviewer in ('%12', '%21'):
            self.set_counts(cap, reviewer, rounds=2)
        self.file.write_text(json.dumps(rows))
        self.assertTrue(review_links.remove('%13', '%21'))
        self.request_review()  # Mak starts a new task with one reviewer still linked.
        cap, = (row for row in self.rows() if row.get('cap'))
        self.assertFalse(cap.get('counts'))

        self.send.reset_mock()
        self.finish_review(FINDINGS)
        self.send.assert_called_once()
        self.assertIn('Feedback from the reviewer tab', self.send.call_args.args[1])
        self.assertEqual(self.links()[0]['rounds'], 1)
        self.alert.assert_not_called()

    def test_mak_turn_restarts_the_cap_with_a_live_sibling(self):
        for discovery in ('present', 'missing at Idle', 'missing whole turn'):
            with self.subTest(discovery=discovery):
                self.file.write_text('[]')
                self.add(worker_thread=WORKER_THREAD)
                self.add(reviewer='%21', worker_thread=WORKER_THREAD, reset=False)
                sibling = dict(self.reviewer, id='%21')
                self.entries = [self.worker, self.reviewer, sibling]
                self.states['%21'] = 'Idle'

                def keep_sibling_draft(entry, *_):
                    if entry == sibling:
                        raise DraftError('Keep the draft.')

                self.send.side_effect = keep_sibling_draft
                self.fail_to_limit(FINDINGS)
                self.request_review()  # the reply to the round limit
                without_sibling = [self.worker, self.reviewer]
                self.observe(entries=without_sibling if discovery == 'missing whole turn' else self.entries,
                             **{'%13': 'Working'})  # Mak starts a new task
                entries = self.entries if discovery == 'present' else without_sibling
                self.observe(entries=entries, **{'%13': 'Idle'})
                self.assertTrue(self.links()[0]['awaiting'])
                for link in self.links():
                    self.assertFalse({'rounds', 'paused', 'restart'} & link.keys())

                self.send.reset_mock()
                self.alert.reset_mock()
                self.finish_review(FINDINGS)
                worker_sends = [call.args[1] for call in self.send.call_args_list if call.args[0] == self.worker]
                feedback, = worker_sends
                self.assertIn('Feedback from the reviewer tab', feedback)
                self.assertEqual([link.get('rounds', 0) for link in self.links()], [1, 0])
                self.assert_one_cap(1)
                self.alert.assert_not_called()

    def test_parent_notice_reaches_parent_with_an_idle_surviving_reviewer(self):
        for decision in ('grant', 'escalate'):
            with self.subTest(decision=decision):
                self.file.write_text('[]')
                self.turn_source = None
                self.entries = [self.worker, self.reviewer]
                parent = self.add_parent()
                self.states['%11'] = 'Working'
                self.add(worker_thread=WORKER_THREAD)
                self.add(reviewer='%21', worker_thread=WORKER_THREAD, reset=False)
                sibling = dict(self.reviewer, id='%21')
                self.entries.append(sibling)
                self.states['%21'] = 'Idle'

                def hold_siblings_draft(entry, *_):
                    if entry == sibling:
                        raise DraftError('Keep the draft.')

                self.send.side_effect = hold_siblings_draft
                self.review_reply = lambda entry, _: FINDINGS if entry == self.reviewer else None
                self.fail_to_limit(FINDINGS)
                self.assertFalse(self.links()[0]['parent_stage']['sent'])
                self.assertFalse(self.links()[1].get('awaiting'))
                self.assertTrue(review_links.remove('%13', '%12'))
                self.turn_source = lambda _: 'review-summary'
                self.request_review()  # The worker finishes the findings summary while the parent is still busy.
                self.send.side_effect = None

                self.send.reset_mock()
                self.alert.reset_mock()
                self.observe(**{'%21': 'Idle', '%11': 'Idle'})
                self.assert_parent_notice(parent)
                self.assertTrue(review_links.in_parent_stage('%13', WORKER_THREAD))
                self.observe()
                self.send.assert_called_once()
                self.alert.assert_not_called()
                if decision == 'grant':
                    review_links.agent_prompt('%13', parent['id'], parent['thread'], worker_thread=WORKER_THREAD)
                    review_links.check_cap('%13', WORKER_THREAD)
                    self.assertEqual(review_links.paused(), {})
                else:
                    review_links.escalate('%13', parent['id'], parent['thread'])
                    self.observe()
                    self.assert_mak_alert()
                    self.assertFalse(review_links.in_parent_stage('%13', WORKER_THREAD))

    def test_parent_stage_outlives_the_capped_reviewer_at_levels_four_and_five(self):
        # B283 (B278 review r2, finding 3): reviewer A reaches the cap while the parent is busy, then stops. Reviewer B
        # never paused: its draft blocked every request. The parent stage belongs to the worker conversation's cap row,
        # so the parent gets the notice, or Mak gets the alert, while B stays linked.
        for level, outcome in ((5, 'notice'), (4, 'notice'), (5, 'parent gone')):
            with self.subTest(level=level, outcome=outcome):
                self.file.write_text('[]')
                self.turn_source = None
                self.send.reset_mock(side_effect=True)
                self.entries = [self.worker, self.reviewer]
                parent = self.add_parent(level=level)
                self.states['%11'] = 'Working'
                self.add(worker_thread=WORKER_THREAD)
                self.add(reviewer='%21', worker_thread=WORKER_THREAD, reset=False)
                sibling = dict(self.reviewer, id='%21')
                self.entries.append(sibling)
                self.states['%21'] = 'Idle'
                draft = [True]

                def hold_siblings_draft(entry, *_):
                    if entry == sibling and draft[0]:
                        raise DraftError('Keep the draft.')

                self.send.side_effect = hold_siblings_draft
                self.review_reply = lambda entry, _: FINDINGS if entry == self.reviewer else None
                self.fail_to_limit(FINDINGS)
                self.assertFalse(self.links()[0]['parent_stage']['sent'])
                self.assertTrue(review_links.remove('%13', '%12'))
                self.turn_source = lambda _: 'review-summary'
                self.request_review()  # The worker finishes the findings summary while the parent is still busy.
                self.send.reset_mock()
                self.alert.reset_mock()
                if outcome == 'parent gone':
                    self.entries.remove(parent)
                draft[0] = False  # B's draft clears as the parent becomes idle.
                self.observe(**{'%11': 'Idle'})
                for _ in range(review_links.LOSS_TICKS * 4):
                    self.observe()
                to_parent = [call for call in self.send.call_args_list if call.args[0] == parent]
                if outcome == 'notice':
                    self.assertEqual(len(to_parent), 1, self.send.call_args_list)
                    self.assert_parent_notice(parent)
                    self.alert.assert_not_called()
                    self.assertTrue(review_links.in_parent_stage('%13', WORKER_THREAD))
                else:
                    self.assertEqual(to_parent, [])
                    self.assert_mak_alert()
                    self.assertFalse(review_links.in_parent_stage('%13', WORKER_THREAD))

    def test_parent_grant_reopens_the_shared_cap_for_both_reviewers(self):
        parent = self.add_parent()
        self.add(worker_thread=WORKER_THREAD)
        self.add(reviewer='%21', worker_thread=WORKER_THREAD, reset=False)
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Idle'
        rows = self.rows()
        cap = next(row for row in rows if row.get('cap'))
        for reviewer in ('%12', '%21'):
            self.set_counts(cap, reviewer, rounds=3)
        cap.update(paused=True, parent_stage=dict(pane=parent['id'], thread=parent['thread'], notice=FINDINGS, sent=True))
        self.file.write_text(json.dumps(rows))

        review_links.agent_prompt('%13', parent['id'], parent['thread'], worker_thread=WORKER_THREAD)
        review_links.check_cap('%13', WORKER_THREAD)
        self.request_review()
        self.assertCountEqual([call.args[0]['id'] for call in self.send.call_args_list], ['%12', '%21'])
        self.states['%21'] = 'Working'
        self.finish_review(FINDINGS)
        self.assertEqual([link['rounds'] for link in self.links()], [4, 3])
        self.alert.assert_not_called()

    def test_parent_grant_during_siblings_reply_keeps_the_shared_cap_open(self):
        parent = self.add_parent()
        self.add(worker_thread=WORKER_THREAD)
        self.add(reviewer='%21', worker_thread=WORKER_THREAD, reset=False)
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Working'
        self.review_reply = lambda entry, _: FINDINGS if entry == self.reviewer else None
        self.fail_to_limit(FINDINGS)
        self.assert_parent_notice(parent)

        def grant_on_reply(*_):
            review_links.agent_prompt('%13', parent['id'], parent['thread'], worker_thread=WORKER_THREAD)
            return FINDINGS

        self.review_reply = grant_on_reply
        self.observe(**{'%21': 'Idle'})
        self.assertEqual(review_links.paused(), {})
        self.alert.assert_not_called()

    def test_stop_during_feedback_cannot_relink_before_the_count_is_saved(self):
        for _ in range(2):
            self.request_review()
            self.finish_review()
        self.request_review()
        stopped = []

        def stop_on_send(entry, *_):
            if entry == self.worker:
                stopped.append(review_links.remove('%13', '%12'))
                with self.assertRaisesRegex(ValueError, 'Review feedback is being delivered'):
                    self.add(worker_thread=WORKER_THREAD, reset=False)
        self.send.side_effect = stop_on_send
        self.finish_review()
        self.assertEqual(stopped, [True])
        record, = self.links()
        self.assertEqual(record['rounds'], 3)
        self.assertTrue(record['paused'])
        self.assertEqual(review_links.reviewed_by(), {})
        with self.assertRaisesRegex(ValueError, 'Mak or the parent'):
            self.add(worker_thread=WORKER_THREAD, reset=False)

    def test_stop_during_final_feedback_passes_the_saved_round_to_the_surviving_reviewer(self):
        for delivered in (True, False):
            with self.subTest(delivered=delivered):
                self.file.write_text('[]')
                self.states.update({'%13': 'Idle', '%12': 'Idle', '%21': 'Idle'})
                self.entries = [self.worker, self.reviewer, dict(self.reviewer, id='%21')]
                self.send.reset_mock(side_effect=True)
                self.alert.reset_mock()
                self.turn_source = None
                self.add(worker_thread=WORKER_THREAD, reset=False)
                for _ in range(2):
                    self.request_review()
                    self.finish_review()
                    self.turn_source = lambda _: 'review-feedback'
                self.request_review()
                self.add(reviewer='%21', worker_thread=WORKER_THREAD, reset=False)
                during_send = []

                def stop_on_send(entry, *_):
                    if entry == self.worker:
                        stopped = review_links.remove('%13', '%12')
                        cap, = (row for row in self.rows() if row.get('cap'))
                        during_send.append((stopped, cap['counts']))
                        if not delivered:
                            raise DraftError('Keep the draft.')

                self.send.side_effect = stop_on_send
                self.finish_review(FINDINGS)
                self.assertEqual(during_send, [(True, {f'%12:{THREAD}': {'rounds': 2}})])
                if delivered:
                    self.assert_mak_stop()
                self.send.reset_mock(side_effect=True)
                self.request_review()
                if delivered:
                    self.send.assert_not_called()
                    self.assert_mak_alert()
                else:
                    self.reply.return_value = FINDINGS
                    self.observe(**{'%21': 'Working'})
                    self.observe(**{'%21': 'Idle'})
                    self.assert_mak_stop(reviewer='%21')
                self.assertEqual(review_links.paused(), {'%13': ['%21']})
                cap, = (row for row in self.rows() if row.get('cap'))
                self.assertEqual(cap['counts'], {f'%21:{THREAD}': {'rounds': 3}})

    def test_stop_during_final_feedback_alert_gives_browser_restart(self):
        for starting_rounds, limit in ((2, 3), (4, 5)):
            with self.subTest(limit=limit):
                self.add(worker_thread=WORKER_THREAD)
                self.alert.reset_mock()
                self.request_review()
                link, = self.links()
                link.update(rounds=starting_rounds, limit=limit)
                self.file.write_text(json.dumps([link]))
                self.send.side_effect = lambda entry, *_: review_links.remove('%13') if entry == self.worker else None
                self.finish_review()
                self.alert.assert_called_once()
                self.assertIn('Link the tabs again from Tether', self.alert.call_args.args[1])
                self.assertNotIn('Answer in that tab', self.alert.call_args.args[1])

    def test_browser_reset_cannot_pass_a_claim_waiting_for_send_lock(self):
        for level in (3, 5):
            with self.subTest(level=level):
                self.file.write_text('[]')
                self.entries = [self.worker, self.reviewer]
                self.add_parent(level)
                self.entries.append(dict(self.reviewer, id='%22'))
                self.states['%22'] = 'Idle'
                self.review_reply = None
                self.add(worker_thread=WORKER_THREAD)
                self.add(reviewer='%21', worker_thread=WORKER_THREAD, reset=False)
                self.request_review()
                prior = self.rows()
                cap = next(row for row in prior if row.get('cap'))
                for reviewer in ('%12', '%21'):
                    self.set_counts(cap, reviewer, rounds=level - 1)
                if level == 5:
                    cap.update(limit=5, grant_rounds=3)
                self.file.write_text(json.dumps(prior))
                self.send.reset_mock()
                self.alert.reset_mock()
                holding_lock, claimed = threading.Event(), threading.Event()
                order = []

                def reset():
                    return server.agent_tabs.link_pair(
                        {'worker': '%13', 'reviewer': '%22'}, self.entries, self.reply, reset=True)

                def browser():
                    with server.SEND_LOCK:
                        holding_lock.set()
                        if claimed.wait(5):
                            try:
                                reset()
                            except ValueError as error:
                                order.append(str(error))
                            else:
                                order.append('reset')

                class ObservedSendLock(type(server.SEND_LOCK)):
                    def __enter__(self):
                        if threading.current_thread() is threading.main_thread() and self.locked():
                            order.append('claimed')
                            claimed.set()
                        return super().__enter__()

                terminal = Mock(side_effect=lambda *_: order.append('sent'))
                reader = threading.Thread(target=browser)
                with (patch.object(server, 'SEND_LOCK', ObservedSendLock()),
                      patch.object(server.agent_tabs, 'live_status', self.status),
                      patch.object(server, 'agent_folder', return_value='/project'),
                      patch.object(server.shell_log, 'folder_note', return_value=''),
                      patch.object(server.continuations, 'prepare', side_effect=lambda _, msg: (msg, None)),
                      patch.object(server, 'terminal_submit', terminal)):
                    reader.start()
                    try:
                        self.assertTrue(holding_lock.wait(5))
                        self.send.side_effect = lambda entry, text, state: (
                            server.review_send(entry, text, state) if entry == self.worker else None)
                        self.finish_review(FINDINGS)
                    finally:
                        claimed.set()
                        reader.join(5)
                        self.send.side_effect = None

                    self.assertFalse(reader.is_alive())
                    self.assertEqual(order, ['claimed', 'Review feedback is being delivered. Try linking again.', 'sent'])
                    terminal.assert_called_once()
                    self.assertEqual([link['rounds'] for link in self.links()], [level, level - 1])
                    self.assert_mak_alert(level)
                    with server.SEND_LOCK:
                        self.assertEqual(reset(), {'linked': True})
                self.assertTrue(all('rounds' not in link for link in self.links()))
                self.send.reset_mock()
                self.alert.reset_mock()
                self.review_reply = Mock(return_value=FINDINGS)
                self.observe()  # The newly linked reviewer receives a fresh request.
                self.send.reset_mock()
                self.observe()
                self.send.assert_called_once()
                self.assertIn('Feedback from the reviewer tab (%22)', self.send.call_args.args[1])
                self.assert_one_cap(1, '%22')
                self.alert.assert_not_called()

    def test_browser_reset_retries_after_a_failed_or_refused_delivery(self):
        for failure in (DraftError('Keep the draft.'), RuntimeError('Could not send.'),
                        ValueError('Delivery raised an unexpected error.')):
            with self.subTest(failure=type(failure).__name__):
                self.file.write_text('[]')
                self.add(worker_thread=WORKER_THREAD)
                self.send.side_effect = None
                self.request_review()
                self.send.reset_mock()
                refusals = []

                def fail_send(*_):
                    try:
                        self.add(reviewer='%22', worker_thread=WORKER_THREAD, reset=True)
                    except ValueError as error:
                        refusals.append(str(error))
                    raise failure

                self.send.side_effect = fail_send
                self.finish_review(FINDINGS)
                self.send.assert_called_once()
                self.assertEqual(refusals, ['Review feedback is being delivered. Try linking again.'])
                link, = self.links()
                self.assertTrue(link['awaiting'])
                self.assertNotIn('rounds', link)
                self.add(reviewer='%22', worker_thread=WORKER_THREAD, reset=True)
                self.assertEqual(review_links.reviewed_by(), {'%13': ['%12', '%22']})

    def test_a_paused_review_stays_paused_below_the_granted_cap(self):
        for stale in (False, True):
            with self.subTest(stale=stale):
                self.file.write_text('[]')
                self.add(worker_thread=WORKER_THREAD)
                link, = self.links()
                link.update(rounds=3, limit=5, grant_rounds=3, paused=True)
                if stale:
                    link['stale_rounds'] = 3
                self.file.write_text(json.dumps([link]))
                self.turn_source = lambda _: 'background'
                self.send.reset_mock()
                self.request_review()
                self.send.assert_not_called()
                self.assertTrue(self.links()[0]['paused'])
                self.turn_source = lambda _: 'user'
                self.request_review()
                self.send.assert_called_once()
                self.assertNotIn('paused', self.links()[0])

    def test_mak_prompt_restarts_at_either_stage_with_the_original_limit(self):
        for grant in (False, True):
            with self.subTest(grant=grant):
                self.add()
                self.entries = [self.worker, self.reviewer]
                parent = self.add_parent()
                self.turn_source = Mock(return_value='user')
                self.fail_to_limit()
                self.request_review()
                if grant:
                    review_links.agent_prompt('%13', parent['id'], parent['thread'])
                    for _ in range(2):
                        self.request_review()
                        self.finish_review()
                    self.request_review()
                self.request_review()  # Mak sends a new task.
                link, = self.links()
                self.assertTrue(link['awaiting'])
                for key in ('paused', 'parent_stage', 'rounds', 'empty_rounds', 'limit', 'grant_rounds'):
                    self.assertNotIn(key, link)

    def test_approval_after_grant_clears_own_counts_and_keeps_the_grant(self):
        parent = self.add_parent()
        self.fail_to_limit()
        review_links.agent_prompt('%13', parent['id'], parent['thread'])
        self.request_review()
        self.finish_review('APPROVED')
        link, = self.links()
        self.assertTrue(link['approved_turn'])
        self.assertEqual((link['limit'], link['grant_rounds']), (5, 3))
        for key in ('parent_stage', *review_links.COUNTS):
            self.assertNotIn(key, link)

    def test_missing_or_stale_parent_and_callback_errors_use_mak_path(self):
        for failure in ('no record', 'new thread', 'unsupported agent', 'level error', 'parent error'):
            with self.subTest(failure=failure):
                self.add()
                self.alert.reset_mock()
                self.entries = [self.worker, self.reviewer]
                parent = self.add_parent()
                if failure == 'no record':
                    self.parent.return_value = None
                elif failure == 'new thread':
                    parent['thread'] = THREAD
                elif failure == 'unsupported agent':
                    parent['agent'] = 'unknown'
                elif failure == 'level error':
                    self.level.side_effect = OSError('Could not read level')
                else:
                    self.parent.side_effect = OSError('Could not read parent')
                self.fail_to_limit()
                self.assert_mak_stop()

    def test_parent_missing_on_limit_tick_can_return_or_time_out(self):
        for level, returns in ((4, True), (5, False)):
            with self.subTest(level=level, returns=returns):
                self.file.write_text('[]')
                self.add()
                self.alert.reset_mock()
                self.entries = [self.worker, self.reviewer]
                parent = self.add_parent(level=level)
                self.entries.remove(parent)
                self.parent = lambda entry: server.review_parent(entry, self.entries)
                with patch.object(server.helper_tabs, 'load', return_value=(True, dict(
                        owner_pane=parent['id'], owner_thread=parent['thread']))):
                    self.fail_to_limit()
                self.alert.assert_not_called()
                self.assertEqual(self.links()[0]['parent_missing'], 1)
                self.assertFalse(self.links()[0]['parent_stage']['sent'])
                for _ in range(review_links.LOSS_TICKS - 2):
                    self.observe()
                self.alert.assert_not_called()
                if returns:
                    self.entries.append(parent)
                    self.observe()
                    self.assert_parent_notice(parent)
                    self.assertNotIn('parent_missing', self.links()[0])
                    self.alert.assert_not_called()
                else:
                    self.observe()
                    self.assert_mak_alert()
                    self.assertNotIn('parent_stage', self.links()[0])

    def test_unmatched_parent_binds_its_conversation_before_receiving_the_notice(self):
        parent = self.add_parent()
        parent.update(thread='pending-process', pending_conversation=True)
        self.parent = lambda entry: server.review_parent(entry, self.entries)
        with patch.object(server.helper_tabs, 'load', return_value=(True, dict(
                owner_pane=parent['id'], owner_thread=None))):
            self.fail_to_limit()
        self.assertEqual(self.links()[0]['parent_missing'], 1)
        self.assertFalse(self.links()[0]['parent_stage']['sent'])
        parent.update(thread=PARENT_THREAD, pending_conversation=False)
        self.observe()
        self.assert_parent_notice(parent)
        self.assertEqual(self.links()[0]['parent_stage']['thread'], PARENT_THREAD)
        review_links.agent_prompt('%13', parent['id'], THREAD)
        self.assertTrue(self.links()[0]['paused'])
        self.alert.assert_not_called()

    def test_grant_on_parent_discovery_recovery_does_not_restore_the_parent_stage(self):
        parent = self.add_parent()
        self.entries.remove(parent)
        self.fail_to_limit()
        self.entries.append(parent)
        status = self.status.side_effect

        def grant_on_recovery(entry):
            if entry == self.worker:
                review_links.agent_prompt('%13', parent['id'], parent['thread'])
            return status(entry)

        self.status.side_effect = grant_on_recovery
        self.send.reset_mock()
        self.observe()
        self.send.assert_not_called()
        self.assertNotIn('parent_stage', self.links()[0])
        self.assertNotIn('parent_missing', self.links()[0])
        self.assertEqual(self.links()[0]['limit'], 5)

    def test_unbound_parent_stage_takes_no_grant_or_escalation(self):
        parent = self.add_parent()
        self.entries.remove(parent)
        self.parent.return_value = parent['id'], None  # the helper record does not name the owner's conversation
        self.fail_to_limit()
        self.assertIsNone(self.links()[0]['parent_stage']['thread'])
        for thread in (parent['thread'], 'a-replacement-conversation'):
            review_links.agent_prompt('%13', parent['id'], thread)
            link, = self.links()
            self.assertNotIn('limit', link)
            self.assertTrue(link['paused'])
            with self.assertRaisesRegex(ValueError, 'That tab has no review waiting on this tab.'):
                review_links.escalate('%13', parent['id'], thread)
        self.entries.append(parent)
        self.observe()  # the watcher binds the stage to the live parent and sends the notice
        self.assertEqual(self.links()[0]['parent_stage']['thread'], parent['thread'])
        self.assert_parent_notice(parent)
        review_links.agent_prompt('%13', parent['id'], parent['thread'])
        self.assertEqual(self.links()[0]['limit'], 5)

    def test_parent_leaving_or_changing_thread_escalates_once(self):
        for failure in ('pane gone', 'changed thread', 'parent also reviewer'):
            with self.subTest(failure=failure):
                self.add()
                self.alert.reset_mock()
                self.entries = [self.worker, self.reviewer]
                parent = self.add_parent(entry=self.reviewer if failure == 'parent also reviewer' else None)
                self.fail_to_limit()
                if failure == 'pane gone':
                    self.entries.remove(parent)
                elif failure == 'changed thread':
                    parent['thread'] = THREAD
                else:
                    self.entries.remove(parent)
                self.observe()  # one missed discovery tick is not a lost parent
                self.alert.assert_not_called()
                self.assertIn('parent_stage', self.links()[0])
                for _ in range(review_links.LOSS_TICKS):
                    self.observe()
                self.assert_mak_alert()
                self.assertTrue(self.links()[0]['paused'])
                self.assertNotIn('parent_stage', self.links()[0])

    def test_parent_ok_or_escalate_after_all_reviewers_stop(self):
        for decision in ('grant', 'immediate grant', 'escalate', 'missing'):
            with self.subTest(decision=decision):
                self.file.write_text('[]')
                self.add()
                self.entries = [self.worker, self.reviewer]
                parent = self.add_parent()
                self.states[parent['id']] = 'Working'
                self.fail_to_limit()
                self.assertFalse(self.links()[0]['parent_stage']['sent'])
                review_links.remove('%13')
                self.send.reset_mock()
                self.alert.reset_mock()
                def grant():
                    review_links.agent_prompt('%13', parent['id'], parent['thread'], worker_thread=WORKER_THREAD)

                if decision == 'missing':
                    self.entries.remove(parent)
                if decision == 'immediate grant':
                    self.send.side_effect = lambda entry, *_: grant() if entry == parent else None
                for _ in range(review_links.LOSS_TICKS + 1):
                    self.observe(**{parent['id']: 'Idle'})
                self.send.side_effect = None
                if decision in ('grant', 'immediate grant'):
                    self.assert_parent_notice(parent)
                    self.send.assert_called_once()
                    self.alert.assert_not_called()
                    if decision == 'grant':
                        grant()
                    self.assertEqual(self.links()[0]['limit'], 5)
                    review_links.check_cap('%13', WORKER_THREAD)
                else:
                    if decision == 'escalate':
                        self.assert_parent_notice(parent)
                        self.send.assert_called_once()
                        review_links.escalate('%13', parent['id'], parent['thread'])
                        self.observe()
                    else:
                        self.send.assert_not_called()
                    self.alert.assert_called_once()
                    self.assertIn('Link the tabs again from Tether', self.alert.call_args.args[1])
                self.assertFalse(review_links.in_parent_stage('%13', WORKER_THREAD))
                self.assertEqual(review_links.reviewed_by(), {})

    def test_old_stopped_escalation_cannot_alert_for_a_new_conversation(self):
        parent = self.add_parent()
        self.fail_to_limit()
        review_links.escalate('%13', parent['id'], parent['thread'])
        review_links.remove('%13')
        self.worker['thread'] = PARENT_THREAD
        self.add(worker_thread=PARENT_THREAD, reset=False)
        self.parent = None
        self.fail_to_limit()
        self.assert_mak_alert()

    def test_parent_missing_for_a_few_ticks_keeps_the_parent_stage(self):
        parent = self.add_parent()
        self.fail_to_limit()
        self.entries.remove(parent)
        for _ in range(review_links.LOSS_TICKS - 1):
            self.observe()
        self.entries.append(parent)
        self.observe()
        self.assertNotIn('parent_missing', self.links()[0])
        self.entries.remove(parent)
        for _ in range(review_links.LOSS_TICKS - 1):
            self.observe()
        self.alert.assert_not_called()
        self.assertIn('parent_stage', self.links()[0])

    def test_parent_notice_does_not_restart_the_parents_own_review_loop(self):
        parent = self.add_parent()
        parent['agent'] = 'claude'
        reviewer = dict(id='%14', agent='codex', thread=THREAD, writable=True)
        self.entries.append(reviewer)
        self.states['%14'] = 'Idle'
        review_links.add(worker=parent['id'], reviewer='%14', reviewer_thread=THREAD,
                         name='Parent work', agent='claude')
        child, own = self.links()
        own.update(rounds=5, paused=True, limit=5)
        self.file.write_text(json.dumps([child, own]))
        self.fail_to_limit()
        self.assert_parent_notice(parent)
        notice = self.send.call_args.args[1]
        records = [BACKGROUND, ASSISTANT]
        self.turn_source = server.review_turn_source
        self.send.reset_mock()
        with patch.object(server, 'notification_records', return_value=records):
            self.observe(**{'%11': 'Working'})
            self.observe(**{'%11': 'Idle'})
            self.assertTrue(self.links()[1]['paused'])
            prefixed = '[Working directory changed to /work. Run commands and resolve relative paths there.] ' + notice
            records.extend([legacy_prompt({'type': 'attachment', 'attachment': {'type': 'queued_command', 'prompt': prefixed}}),
                            ASSISTANT])
            self.observe(**{'%11': 'Working'})
            self.observe(**{'%11': 'Idle'})
            self.send.assert_not_called()
            self.assertEqual((self.links()[1]['paused'], self.links()[1]['limit']), (True, 5))
            records.extend([claude('user', notice.splitlines()[0] + '\nMak sends a fresh task.'), ASSISTANT])
            self.observe(**{'%11': 'Working'})
            self.observe(**{'%11': 'Idle'})
        self.assertNotIn('paused', self.links()[1])
        self.assertNotIn('limit', self.links()[1])
        self.assertTrue(self.links()[1]['awaiting'])
        self.assertEqual(self.send.call_args.args[0], reviewer)

    def test_parent_notice_turn_with_a_clipped_transcript_keeps_the_parents_loop_paused(self):
        parent = self.add_parent()
        parent['agent'] = 'claude'
        reviewer = dict(id='%14', agent='codex', thread=THREAD, writable=True)
        self.entries.append(reviewer)
        self.states['%14'] = 'Idle'
        review_links.add(worker=parent['id'], reviewer='%14', reviewer_thread=THREAD,
                         name='Parent work', agent='claude')
        child, own = self.links()
        own.update(rounds=5, paused=True, limit=5)
        self.file.write_text(json.dumps([child, own]))
        self.states['%11'] = 'Working'
        self.fail_to_limit()
        self.assert_parent_notice(parent, state='Working')
        self.turn_source = server.review_turn_source
        self.send.reset_mock()
        records = [BACKGROUND, ASSISTANT]
        with patch.object(server, 'notification_records', return_value=records):
            self.observe(**{'%11': 'Working'})
            self.observe(**{'%11': 'Idle'})
            self.assertTrue(self.links()[1]['paused'])
            records[:] = [ASSISTANT]  # a large tool result pushed the notice out of the tail
            self.observe(**{'%11': 'Working'})
            self.observe(**{'%11': 'Idle'})
            self.send.assert_not_called()
            self.assertEqual((self.links()[1]['paused'], self.links()[1]['limit']), (True, 5))
            records[:] = [claude('user', 'Mak starts another task.'), ASSISTANT]
            self.observe(**{'%11': 'Working'})
            self.observe(**{'%11': 'Idle'})
        self.assertTrue(self.links()[1]['awaiting'])
        self.assertNotIn('paused', self.links()[1])

    def test_visible_mak_prompt_restarts_with_a_parent_notice_still_pending(self):
        parent = self.add_parent()
        reviewer = dict(id='%14', agent='claude', thread=THREAD, writable=True)
        self.entries.append(reviewer)
        self.states['%14'] = 'Idle'
        review_links.add(worker=parent['id'], reviewer='%14', reviewer_thread=THREAD,
                         name='Parent work', agent='codex')
        child, own = self.links()
        own.update(rounds=5, paused=True, limit=5, grant_rounds=3)
        self.file.write_text(json.dumps([child, own]))
        self.fail_to_limit()
        self.assert_parent_notice(parent)
        self.turn_source = server.review_turn_source
        records = [codex('user', 'Mak starts another task.'), codex('assistant', 'Done.')]
        with patch.object(server, 'notification_records', return_value=records):
            self.observe(**{'%11': 'Working'})
            self.observe(**{'%11': 'Idle'})
        own = self.links()[1]
        self.assertTrue(own['awaiting'])
        self.assertNotIn('limit', own)

    def test_notice_finishes_between_ticks_and_does_not_mask_a_later_long_prompt(self):
        for agent, message, short_mak in (('claude', claude, False), ('claude', claude, True),
                                          ('codex', codex, False), ('codex', codex, True)):
            with self.subTest(agent=agent, short_mak=short_mak):
                self.file.write_text('[]')
                self.add()
                self.entries = [self.worker, self.reviewer]
                self.states.update({'%13': 'Idle', '%12': 'Idle'})
                parent = self.add_parent()
                transcript = self.file.parent / 'parent.jsonl'
                parent.update(agent=agent, transcript=str(transcript))
                self.entries.append(dict(id='%14', agent='codex', thread=THREAD, writable=True))
                self.states['%14'] = 'Idle'
                review_links.add(worker=parent['id'], reviewer='%14', reviewer_thread=THREAD,
                                 name='Parent work', agent=agent)
                child, own = self.links()
                own.update(rounds=5, paused=True, limit=5)
                self.file.write_text(json.dumps([child, own]))
                with own_time(review_links, time=lambda: 1000):
                    self.fail_to_limit()
                notice = self.send.call_args.args[1]
                self.turn_source = server.review_turn_source
                write_records(transcript, [
                    dict(message('user', 'Earlier Mak prompt.'), timestamp='1970-01-01T00:16:39Z'),
                    dict(message('assistant', 'Done.'), timestamp='1970-01-01T00:16:40.500Z'),
                ])
                self.observe()  # Mak's earlier prompt finished after Tether sent the notice
                self.assertIn('review_prompts', self.links()[1])
                write_records(transcript, [
                    dict(message('user', notice), timestamp='1970-01-01T00:16:40.750Z'),
                    dict(message('assistant', 'Read.'), timestamp='1970-01-01T00:16:41Z'),
                ], 'a')
                if short_mak:
                    write_records(transcript, [
                        dict(message('user', 'Mak asks a short question.'), timestamp='1970-01-01T00:16:42Z'),
                        dict(message('assistant', 'Answered.'), timestamp='1970-01-01T00:16:43Z'),
                    ], 'a')
                self.observe()  # the notice and any short Mak turn ended without a Working tick
                self.assertTrue(self.links()[1]['paused'])
                self.assertNotIn('review_prompts', self.links()[1])
                self.observe(**{'%11': 'Working'})
                reply = dict(message('assistant', 'Done.'), timestamp='1970-01-01T00:16:45Z')
                write_records(transcript, [
                    dict(message('user', 'Mak asks for more work.'), timestamp='1970-01-01T00:16:44Z'),
                    message('assistant', 'x' * LONG_REVIEW_OUTPUT), reply,
                ], 'a')
                self.assertEqual(server.notification_records(parent), [reply])
                self.observe(**{'%11': 'Idle'})
                own = self.links()[1]
                self.assertNotIn('limit', own)
                self.assertTrue(own['awaiting'])
                self.assertNotIn('review_prompts', own)

    def test_clipped_reply_from_before_notice_was_sent_cannot_consume_its_marker(self):
        for agent, message in (('claude', claude), ('codex', codex)):
            with self.subTest(agent=agent):
                self.file.write_text('[]')
                self.add()
                self.entries = [self.worker, self.reviewer]
                parent = self.add_parent()
                transcript = self.file.parent / 'parent.jsonl'
                parent.update(agent=agent, transcript=str(transcript))
                self.entries.append(dict(id='%14', agent='codex', thread=THREAD, writable=True))
                self.states['%14'] = 'Idle'
                review_links.add(worker=parent['id'], reviewer='%14', reviewer_thread=THREAD,
                                 name='Parent work', agent=agent)
                self.observe(**{'%11': 'Working'})
                self.states['%11'] = 'Idle'  # the old turn ended before the notice was sent
                with own_time(review_links, time=lambda: 1000):
                    self.fail_to_limit()
                own = self.links()[1]
                own.update(seen_working=True)
                self.file.write_text(json.dumps([self.links()[0], own]))
                self.turn_source = server.review_turn_source
                for at, pending in ((999, True), (1001, False)):
                    write_records(transcript, [
                        message('user', 'A prompt beyond the review tail.'),
                        message('assistant', 'x' * CLIPPED_REVIEW_OUTPUT),
                        dict(message('assistant', 'Reply.'), timestamp=datetime.fromtimestamp(at, timezone.utc).isoformat()),
                    ])
                    self.assertEqual(self.turn_source(parent), ('unknown', None, at))
                    self.observe()  # B1896: no poll saw this turn, so the next poll judges it
                    self.observe()
                    self.assertEqual(bool(self.links()[1].get('review_prompts')), pending)

    def test_escalate_during_the_tick_stops_the_pending_parent_notice(self):
        parent = self.add_parent()
        self.states[parent['id']] = 'Working'
        self.fail_to_limit()
        self.assertFalse(self.links()[0]['parent_stage']['sent'])
        status = self.status.side_effect

        def escalate_mid_tick(entry):
            if entry['id'] == '%13' and 'parent_stage' in self.links()[0]:
                review_links.escalate('%13', parent['id'], parent['thread'])
            return status(entry)
        self.status.side_effect = escalate_mid_tick
        self.send.reset_mock()
        self.observe(**{parent['id']: 'Idle'})
        self.assertFalse(any(call.args[0] is parent for call in self.send.call_args_list))
        self.observe()
        self.assert_mak_alert()
        self.assertTrue(self.links()[0]['paused'])

    def test_parent_can_also_be_the_reviewer(self):
        self.add_parent(entry=self.reviewer)
        self.fail_to_limit()
        self.observe()  # The parent has finished the final review.
        self.assert_parent_notice(self.reviewer)
        review_links.agent_prompt('%13', self.reviewer['id'], self.reviewer['thread'])
        self.request_review()
        self.assertTrue(self.links()[0]['awaiting'])
        self.alert.assert_not_called()

    def test_empty_round_limit_goes_to_parent_and_grant_stops_at_five_in_all(self):
        for next_mark in ('same tree', 'changed tree'):
            with self.subTest(next_mark=next_mark):
                self.add()
                self.alert.reset_mock()
                self.entries = [self.worker, self.reviewer]
                parent = self.add_parent()
                self.work_mark = Mock(return_value='same tree')
                self.request_review()
                self.finish_review()
                self.fail_to_limit()
                self.assert_parent_notice(parent)
                self.assertEqual(self.links()[0]['empty_rounds'], 3)
                self.assertEqual(self.links()[0]['rounds'], 1)
                self.alert.assert_not_called()
                review_links.agent_prompt('%13', parent['id'], parent['thread'])
                self.work_mark.side_effect = [next_mark]
                self.request_review()  # 4 failed reviews so far: the grant leaves one under the cap of 5
                self.finish_review(FINDINGS)
                self.assert_mak_stop(rounds=5)

    def test_parent_stage_is_skipped_when_no_round_is_left_under_the_total_cap(self):
        for level in (3, 4, 5):
            with self.subTest(level=level):
                self.file.write_text('[]')
                self.add()
                self.alert.reset_mock()
                self.entries = [self.worker, self.reviewer]
                parent = self.add_parent(level=level)
                self.work_mark = Mock(return_value='same tree')
                self.request_review()
                links = self.links()
                links[0].update(rounds=2, empty_rounds=2)  # 4 failed reviews before this one
                self.file.write_text(json.dumps(links))
                self.finish_review(FINDINGS)  # the 5th failed review in all
                self.assert_mak_stop(rounds=3 if level == 3 else 5)
                self.assertFalse(any(call.args[0] is parent for call in self.send.call_args_list))

    def test_stored_limit_is_clamped_for_both_counters(self):
        for key in ('rounds', 'empty_rounds'):
            with self.subTest(key=key):
                self.assertTrue(review_links._counts_at_limit({'limit': 99}, {key: 5}))
                self.assertTrue(review_links._counts_at_limit({'limit': 99}, {key: 4}, key))
                self.assertFalse(review_links._counts_at_limit({'limit': 99}, {key: 4}))

    def test_escalation_alerts_on_next_tick_and_keeps_review_paused(self):
        parent = self.add_parent()
        self.fail_to_limit()
        self.assertEqual(review_links.escalated([self.worker, self.reviewer]), set(), 'the parent tab decides first')
        with self.assertRaisesRegex(ValueError, 'That tab has no review waiting on this tab.'):
            review_links.escalate('%13', '%14', PARENT_THREAD)
        review_links.escalate('%13', parent['id'], parent['thread'])
        self.assertEqual(review_links.escalated([self.worker, self.reviewer]), {'%13'})
        self.alert.assert_not_called()
        self.request_review()
        self.observe()
        self.assert_mak_alert()
        link, = self.links()
        self.assertTrue(link['paused'])
        self.assertNotIn('parent_stage', link)
        self.assertNotIn('escalate', link)
        # The alert is sent, but the review still waits on Mak: the helper tab stays shown until he answers.
        self.assertEqual(review_links.escalated([self.worker, self.reviewer]), {'%13'})

    def test_third_failed_review_asks_mak_with_the_findings_instead_of_a_third_fix(self):
        self.assertEqual(review_links.MAX_ROUNDS, 3)
        self.fail_to_limit()
        reviews = [call for call in self.send.call_args_list if call.args[0] == self.reviewer]
        to_worker = [call.args[1] for call in self.send.call_args_list if call.args[0] == self.worker]
        self.assertEqual(len(reviews), review_links.MAX_ROUNDS)
        self.assertEqual(len(to_worker), review_links.MAX_ROUNDS)
        fixes = [text for text in to_worker if 'Fix what it raises' in text]
        self.assertEqual(len(fixes), review_links.MAX_ROUNDS - 1)
        ask = to_worker[-1]
        self.assertNotIn('Fix what it raises', ask)
        self.assertIn(f'Stopped after {review_links.MAX_ROUNDS} review rounds', ask)
        self.assertIn('Still broken: the lock is not released.', ask)
        self.assertIn('Do not fix them in this turn.', ask)
        self.assertTrue(ask.rstrip().endswith('then end with "Needs you: yes".'))
        link = self.links()[0]
        self.assertTrue(link['paused'])
        self.assertFalse(link['awaiting'])
        self.assertEqual(link['rounds'], review_links.MAX_ROUNDS)
        self.alert.assert_called_once()
        title, body, session = self.alert.call_args.args
        self.assertEqual((title, session), ('Review needs you', '%13'))
        self.assertIn('Still broken: the lock is not released.', body)
        self.assertIn(f'after {review_links.MAX_ROUNDS} rounds', body)
        # The worker answers the ask (a turn caused by Tether, not a new task): no fourth review.
        self.request_review()
        self.observe()
        self.assertEqual(self.send.call_count, 2 * review_links.MAX_ROUNDS)
        self.assertTrue(self.links()[0]['paused'])
        self.assertEqual(review_links.paused(), {'%13': ['%12']})

    def test_an_approval_in_round_three_still_completes_the_review(self):
        for _ in range(review_links.MAX_ROUNDS - 1):
            self.request_review()
            self.finish_review()
        self.request_review()
        self.finish_review('APPROVED')
        self.assertIn('Approved by the reviewer tab', self.send.call_args.args[1])
        self.assertNotIn('paused', self.links()[0])
        self.alert.assert_not_called()

    def test_a_prompt_from_mak_restarts_a_paused_review(self):
        self.turn_source = Mock(return_value='user')
        self.fail_to_limit()
        self.request_review()  # the ask turn
        count = self.send.call_count
        self.request_review()  # Mak answers in the worker tab
        self.assertNotIn('rounds', self.links()[0])
        self.assertNotIn('paused', self.links()[0])
        self.assertEqual(review_links.paused(), {})
        self.assertEqual(self.send.call_count, count + 1)
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertTrue(self.links()[0]['awaiting'])
        self.turn_source.assert_called_with(self.worker)

    def test_persons_summary_paste_resumes_paused_review_but_bound_relay_does_not(self):
        summary = review_links.PARENT_SUMMARY + '\n\nCheck the rows.\n\n' + review_links.PARENT_SUMMARY_END
        for agent, native in (('claude', claude), ('codex', codex)):
            with self.subTest(agent=agent):
                transcript = self.file.parent / f'{agent}.jsonl'
                self.stopped_review_prompt(agent, 3)
                self.worker['transcript'] = str(transcript)
                now = int(time.time())
                stamp = lambda seconds: datetime.fromtimestamp(now + seconds, timezone.utc).isoformat()
                with patch.object(injected_prompts.paths, 'CACHE', self.file.parent / 'post-cutover'), \
                        patch.object(injected_prompts, 'ROOT', self.file.parent / agent), \
                        own_time(injected_prompts, time_ns=lambda: now * 1_000_000_000):
                    injected_prompts.initialize()
                    with injected_prompts.track_send(self.worker, summary, 'review') as delivery:
                        write_records(transcript, [dict(native('user', delivery), uuid=THREAD, timestamp=stamp(1)),
                                                   dict(native('assistant', 'Read.'), timestamp=stamp(2))])
                    self.assertEqual(self.turn_source(self.worker)[0], 'review-summary')
                    self.request_review()
                    self.assertTrue(self.links()[0]['paused'])
                    self.send.assert_not_called()
                    write_records(transcript, [dict(native('user', summary), uuid=WORKER_THREAD, timestamp=stamp(3)),
                                               dict(native('assistant', 'Read again.'), timestamp=stamp(4))], 'a')
                    self.assertEqual(self.turn_source(self.worker)[0], 'user')
                    self.request_review()
                    self.assertNotIn('paused', self.links()[0])
                    self.assertTrue(self.links()[0]['awaiting'])

    def paused_receipt_relay(self, agent, case='relay'):
        self.stopped_review_prompt(agent, review_links.MAX_ROUNDS)
        path = self.file.parent / f'paused-{agent}-{case}.jsonl'
        self.worker['transcript'] = str(path)
        injected_prompts._write(injected_prompts.paths.CACHE / 'injected-since.json', {'since_ms': 0})
        summary = review_links.PARENT_SUMMARY + 'Check the rows.\n\n' + review_links.PARENT_SUMMARY_END
        return path, summary, injected_prompts._file(path)

    def assert_paused_relay_tick(self, *, deferred=False, source='review-summary'):
        self.observe(**{'%13': 'Working'})
        before = next(row for row in self.rows() if row.get('cap'))
        self.turn_source = Mock(wraps=server.review_turn_source)
        self.observe(**{'%13': 'Idle'})
        self.turn_source.assert_called_once_with(self.worker)
        after = next(row for row in self.rows() if row.get('cap'))
        self.assertEqual((after.get('paused'), after['counts']), (True, before['counts']))
        self.send.assert_not_called()
        if deferred:
            self.assertEqual(after, before)
            with self.assertRaises(injected_prompts.ReceiptsUnreadable):
                server.review_turn_source(self.worker)
        else:
            self.assertEqual(server.review_turn_source(self.worker)[0], source)

    def test_watch_receipt_preserves_review_allowance_and_starts_no_request(self):
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                path, _, _ = self.paused_receipt_relay(agent, 'watch')
                write_records(path, [])
                with injected_prompts.track_send(self.worker, '[Tether watch] New events.', 'watch') as delivery:
                    self.write_worker_turn(delivery)
                self.assert_paused_relay_tick(source='watch')
                self.assertEqual(server.task_user_prompt_at(self.worker), 0)

    def test_watch_completion_does_not_start_an_active_review(self):
        self.bind(self.NEXT)
        self.turn_source = Mock(wraps=server.review_turn_source)
        self.observe(**{'%13': 'Working'})
        with injected_prompts.track_send(self.worker, '[Tether watch] New events.', 'watch') as delivery:
            self.write_worker_turn(delivery)
        self.observe(**{'%13': 'Idle'})
        self.send.assert_not_called()
        self.assertFalse(self.links()[0]['seen_working'])

    def assert_review_after_wake_overtakes_idle(self, kind, *, wake_working=False, read_error=False):
        if kind == injected_prompts.TASK_STOP:
            self.worker.update(agent='claude', registry='session-registry')
            self.add(agent='claude', worker_thread=WORKER_THREAD)
        self.bind(self.NEXT)
        self.turn_source = server.review_turn_source
        self.wake_open = server.review_wake_open
        error = injected_prompts.ReceiptsUnreadable('transcript unreadable')
        with patch.object(server, 'notification_records', side_effect=error) if read_error else nullcontext():
            self.observe(**{'%13': 'Working'})
        self.assertTrue(self.links()[0]['seen_working'])
        _, finished = self.write_worker_turn('Please fix the bug.')
        message = claude if self.worker['agent'] == 'claude' else codex
        path = Path(self.worker['transcript'])
        text = ('[Tether] The user stopped a monitor.' if kind == injected_prompts.TASK_STOP
                else '[Tether watch] New events.')
        with injected_prompts.track_send(self.worker, text, kind) as delivery:
            prompt = dict(message('user', delivery), uuid=str(uuid4()),
                          timestamp=datetime.fromtimestamp(finished + 1, timezone.utc).isoformat())
            write_records(path, [prompt], 'a')
        if wake_working:
            self.assertTrue(server.review_wake_open(self.worker))
            self.observe(**{'%13': 'Working'})
            self.assertTrue(self.links()[0]['seen_working'])
            self.send.assert_not_called()
        # B1267: the wake turn's reply is the latest state of the work, so its "Needs you:" line decides.
        self.reply.return_value = 'Wake handled.\n\nNeeds you: no'
        reply = dict(message('assistant', self.reply.return_value),
                     timestamp=datetime.fromtimestamp(finished + 2, timezone.utc).isoformat())
        write_records(path, [reply], 'a')
        for _ in range(4):
            self.observe(**{'%13': 'Idle'})
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0]['id'], '%12')

    def test_watch_before_first_idle_preserves_pending_review(self):
        self.assert_review_after_wake_overtakes_idle('watch')

    def test_working_tick_in_watch_preserves_pending_review(self):
        self.assert_review_after_wake_overtakes_idle('watch', wake_working=True)

    def test_task_stop_before_first_idle_preserves_pending_review(self):
        self.assert_review_after_wake_overtakes_idle(injected_prompts.TASK_STOP)

    def test_working_tick_in_task_stop_preserves_pending_review(self):
        self.assert_review_after_wake_overtakes_idle(injected_prompts.TASK_STOP, wake_working=True)

    def test_task_stop_with_unreadable_transcript_on_working_preserves_pending_review(self):
        self.assert_review_after_wake_overtakes_idle(injected_prompts.TASK_STOP, read_error=True)

    def test_working_task_stop_alone_does_not_request_review(self):
        self.worker.update(agent='claude', registry='session-registry')
        self.add(agent='claude', worker_thread=WORKER_THREAD)
        self.bind(self.NEXT)
        self.turn_source = server.review_turn_source
        self.wake_open = server.review_wake_open
        with injected_prompts.track_send(self.worker, '[Tether] The user stopped a monitor.',
                                         injected_prompts.TASK_STOP) as delivery:
            self.write_worker_turn(delivery)
        self.observe(**{'%13': 'Working'})
        self.assertFalse(self.links()[0]['seen_working'])
        self.observe(**{'%13': 'Idle'})
        self.send.assert_not_called()

    def assert_review_after_midturn_wake(self, kind, *, working_before=False, working_after=True):
        self.worker.update(agent='claude', registry='session-registry')
        self.add(agent='claude', worker_thread=WORKER_THREAD)
        self.bind(self.NEXT)
        self.turn_source = server.review_turn_source
        self.wake_open = server.review_wake_open
        path = Path(self.worker['transcript'])
        now = int(time.time())

        def stamped(record, offset):
            return dict(record, uuid=str(uuid4()), timestamp=datetime.fromtimestamp(now + offset, timezone.utc).isoformat())

        def tool_call(number, offset):
            tool = claude('assistant', [{'type': 'tool_use', 'id': f't{number}', 'name': 'Bash', 'input': {}}])
            tool['message']['stop_reason'] = 'tool_use'
            result = claude('user', [{'type': 'tool_result', 'tool_use_id': f't{number}', 'content': 'ok'}])
            return [stamped(tool, offset), stamped(result, offset + 1)]

        write_records(path, [stamped(claude('user', 'Please fix the bug.'), 1), *tool_call(1, 2)])
        if working_before:
            self.observe(**{'%13': 'Working'})
            self.assertTrue(self.links()[0]['seen_working'])
        if kind is not None:
            with injected_prompts.track_send(self.worker, 'Wake message.', kind) as wire:
                queued = {'type': 'attachment', 'attachment': {'type': 'queued_command', 'prompt': wire,
                                                                 'origin': {'kind': 'human'}, 'commandMode': 'prompt'}}
                write_records(path, [stamped(queued, 4)], 'a')
            if kind == injected_prompts.TASK_STOP:
                # Stopping the process also queues a native Claude task notification at a tool boundary.
                notification = {'type': 'attachment', 'attachment': {
                    'type': 'queued_command', 'origin': {'kind': 'task-notification', 'producer': 'session-task'},
                    'prompt': '<task-notification><task-id>b1</task-id><status>failed</status>'
                              '<summary>Shell exited</summary></task-notification>'}}
                write_records(path, [stamped(notification, 4.5)], 'a')
        if working_after:
            self.assertFalse(server.review_wake_open(self.worker))
            self.observe(**{'%13': 'Working'})
            self.assertTrue(self.links()[0]['seen_working'])
        write_records(path, [*tool_call(2, 5), stamped(claude_final('Fixed the bug. Should I deploy it?'), 7),
                             stamped(CLAUDE_DONE, 8)], 'a')
        self.assertEqual(server.review_turn_source(self.worker), ('user', now + 1, now + 7))
        for _ in range(4):
            self.observe(**{'%13': 'Idle'})
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0]['id'], '%12')

    def test_midturn_wake_keeps_the_review_when_the_first_working_tick_is_after_delivery(self):
        for kind in (None, *injected_prompts.WAKE_KINDS):
            with self.subTest(kind=kind):
                self.assert_review_after_midturn_wake(kind)
                self.send.reset_mock()

    def test_midturn_wake_keeps_the_review_when_working_already_recorded(self):
        for kind in (None, *injected_prompts.WAKE_KINDS):
            with self.subTest(kind=kind):
                self.assert_review_after_midturn_wake(kind, working_before=True, working_after=False)
                self.send.reset_mock()

    def assert_unreadable_watch_check_keeps_review(self, error):
        self.bind(self.NEXT)
        self.turn_source = server.review_turn_source
        self.wake_open = Mock(side_effect=error)
        self.observe(**{'%13': 'Working'})
        self.observe(**{'%13': 'Working'})
        self.assertTrue(self.links()[0]['seen_working'])
        self.wake_open = server.review_wake_open
        self.write_worker_turn('Please fix the bug.')
        for _ in range(3):
            self.observe(**{'%13': 'Idle'})
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0]['id'], '%12')

    def test_unreadable_transcript_on_working_keeps_the_review(self):
        self.assert_unreadable_watch_check_keeps_review(injected_prompts.ReceiptsUnreadable('transcript missing'))

    def test_missing_transcript_field_on_working_keeps_the_review(self):
        self.assert_unreadable_watch_check_keeps_review(TypeError('no transcript'))

    def test_working_watch_does_not_reuse_old_work(self):
        self.bind(self.NEXT)
        self.turn_source = server.review_turn_source
        self.wake_open = server.review_wake_open
        self.write_worker_turn('An earlier task already finished.')
        with injected_prompts.track_send(self.worker, '[Tether watch] New events.', 'watch') as delivery:
            self.write_worker_turn(delivery, mode='a')
        self.observe(**{'%13': 'Working'})
        self.assertFalse(self.links()[0]['seen_working'])
        self.observe(**{'%13': 'Idle'})
        self.send.assert_not_called()

    def test_receipt_save_refuses_review_send_and_keeps_pause(self):
        for agent, error in product(('claude', 'codex'), (OSError, injected_prompts.ReceiptsUnreadable)):
            with self.subTest(agent=agent, error=error.__name__):
                path, summary, receipt = self.paused_receipt_relay(agent)
                write_records(path, [])
                with injected_prompts.track_send(self.worker, summary, 'review') as delivery:
                    self.write_worker_turn(delivery)
                receipt.unlink()  # The replay models a prior relay whose receipt was lost.
                send = lambda *args: server.review_send(*args, receipt=True)
                with patch.object(injected_prompts, '_write', side_effect=error('receipt unavailable')), \
                        patch.object(server, 'stash_quiet_draft', return_value=None) as stash, \
                        patch.object(server, 'terminal_submit') as terminal, \
                        patch.object(server, 'clear_unsent') as clear, \
                        patch.object(server.shell_log, 'folder_note', return_value=''), \
                        patch.object(server, 'agent_folder', return_value='/srv/project'):
                    refused = not review_links._send_message(self.worker, summary, 'Idle', send, lambda _: True)
                    self.assert_paused_relay_tick(source='unknown-receipt')
                    self.assertTrue(refused)
                    stash.assert_not_called()
                    terminal.assert_not_called()
                    clear.assert_not_called()

    def test_scan_missing_transcript_defers_paused_review_and_binds_on_recovery(self):
        for agent, operation in product(('claude', 'codex'), ('open', 'stat')):
            with self.subTest(agent=agent, operation=operation):
                path, summary, receipt = self.paused_receipt_relay(agent, operation)
                self.write_worker_turn('Prior prompt')
                with injected_prompts.track_send(self.worker, summary, 'review') as delivery:
                    pass
                self.assertEqual(injected_prompts.bindings(self.worker), {})
                self.write_worker_turn(delivery, mode='a')
                before = receipt.read_bytes()
                original = getattr(Path, operation)

                def missing(file, *args, **kwargs):
                    if file == path:
                        raise FileNotFoundError('transcript temporarily unavailable')
                    return original(file, *args, **kwargs)

                with patch.object(Path, operation, missing):
                    self.assert_paused_relay_tick(deferred=True)
                    self.assertEqual(receipt.read_bytes(), before)
                self.assert_paused_relay_tick()
                self.assertEqual(len(injected_prompts.bindings(self.worker)), 1)

    def test_replaced_transcript_binds_relay_and_keeps_pause(self):
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                path, summary, _ = self.paused_receipt_relay(agent)
                self.write_worker_turn('Prior prompt')
                with injected_prompts.track_send(self.worker, summary, 'review') as delivery:
                    self.write_worker_turn(delivery, mode='a')
                copy = path.with_suffix('.copy')
                copy.write_bytes(path.read_bytes())
                self.assertNotEqual(copy.stat().st_ino, path.stat().st_ino)
                copy.replace(path)
                self.assert_paused_relay_tick()
                self.assertEqual(len(injected_prompts.bindings(self.worker)), 1)

    def test_aged_out_receipt_keeps_paused_review_paused(self):
        for agent, native in (('claude', claude), ('codex', codex)):
            with self.subTest(agent=agent):
                path, summary, receipt = self.paused_receipt_relay(agent)
                self.write_worker_turn('Prior prompt')
                now = time.time_ns()
                with own_time(injected_prompts, time_ns=lambda: now):
                    with injected_prompts.track_send(self.worker, summary, 'review') as delivery:
                        pass
                    self.write_worker_turn('Unrelated turn', mode='a')
                    now += 8 * 24 * 60 * 60 * 1_000_000_000
                    self.assertEqual(injected_prompts.bindings(self.worker), {})
                    self.assertEqual(json.loads(receipt.read_text())['receipts'], [])
                    _, finished_at = self.write_worker_turn(delivery, mode='a')
                    self.assert_paused_relay_tick(source='unknown-receipt')
                    self.assert_stopped_review(review_links.MAX_ROUNDS)
                    self.assertFalse(self.links()[0]['seen_working'])

                    stamp = lambda seconds: datetime.fromtimestamp(finished_at + seconds, timezone.utc).isoformat()
                    write_records(path, [dict(native('user', 'Please try again.'), uuid=THREAD, timestamp=stamp(1)),
                                         dict(native('assistant', 'Done.'), timestamp=stamp(2))], 'a')
                    self.request_review()
                    self.send.assert_called_once()
                    self.assertTrue(self.links()[0]['awaiting'])
                    self.assertNotIn('paused', self.links()[0])

    def test_persons_raw_relay_paste_with_delivery_id_keeps_review_paused(self):
        for agent, kind in product(('claude', 'codex'), ('review-summary', 'review-correction')):
            with self.subTest(agent=agent, marker=kind):
                _, summary, _ = self.paused_receipt_relay(agent, kind)
                rows = self.rows()
                cap = next(row for row in rows if row.get('cap'))
                marker = [kind, cap['feedback_turn']['sent_at']]
                cap['review_prompts'] = [marker]
                self.file.write_text(json.dumps(rows))

                self.write_worker_turn(summary + '\n\n[Tether id 0123456789abcdef]')
                self.assertEqual(injected_prompts.bindings(self.worker), {})
                self.assert_paused_relay_tick(source='unknown-receipt')
                self.assertEqual(self.links()[0]['review_prompts'], [marker])
                self.assert_stopped_review(review_links.MAX_ROUNDS)

    def test_unbound_delivery_id_skips_review_until_a_new_turn(self):
        self.worker['transcript'] = str(self.file.parent / 'active-review.jsonl')
        self.turn_source = server.review_turn_source
        self.write_worker_turn('Status update\n\n[Tether id 0123456789abcdef]')
        self.request_review()
        self.observe()
        self.send.assert_not_called()
        self.assertFalse(self.links()[0]['seen_working'])

        self.write_worker_turn('Please review my changes.', mode='a')
        self.request_review()
        self.send.assert_called_once()
        self.assertTrue(self.links()[0]['awaiting'])

    def test_binding_write_error_preserves_receipt_and_pause(self):
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                _, summary, receipt = self.paused_receipt_relay(agent)
                with injected_prompts.track_send(self.worker, summary, 'review') as delivery:
                    self.write_worker_turn(delivery)
                before = receipt.read_bytes()
                with patch.object(injected_prompts, '_write', side_effect=OSError('disk full')) as write:
                    self.assert_paused_relay_tick()
                    write.assert_called()
                    self.assertEqual(receipt.read_bytes(), before)
                self.assertEqual(len(injected_prompts.bindings(self.worker)), 1)

    def test_unreadable_receipts_or_transcript_leave_paused_review_untouched(self):
        summary = review_links.PARENT_SUMMARY + '\n\nCheck the rows.\n\n' + review_links.PARENT_SUMMARY_END
        for failure in ('receipts', 'invalid JSON', 'scanner', 'tail', 'missing tail'):
            with self.subTest(failure=failure):
                self.stopped_review_prompt('claude', 3)
                transcript = self.file.parent / f'{failure}.jsonl'
                self.worker['transcript'] = str(transcript)
                now = datetime.now(timezone.utc).isoformat()
                with injected_prompts.track_send(self.worker, summary, 'review') as delivery:
                    write_records(transcript, [dict(claude('user', delivery), uuid=THREAD, timestamp=now),
                                               dict(claude('assistant', 'Read.'), timestamp=now)])
                receipt = injected_prompts._file(transcript)
                before = receipt.read_bytes()
                target = receipt if failure in ('receipts', 'invalid JSON') else transcript
                path_open = Path.open

                def open_path(path, *args, **kwargs):
                    if path == target:
                        raise PermissionError('read temporarily unavailable')
                    return path_open(path, *args, **kwargs)

                if failure == 'invalid JSON':
                    receipt.write_text('{')
                    unavailable = nullcontext()
                elif failure in ('tail', 'missing tail'):
                    error = (FileNotFoundError if failure == 'missing tail' else PermissionError)('tail unavailable')

                    def open_tail(*args, **kwargs):
                        nonlocal error
                        if error is not None:
                            raised, error = error, None
                            raise raised
                        return open(*args, **kwargs)

                    unavailable = patch.object(server, 'open', open_tail, create=True)
                else:
                    unavailable = patch.object(Path, 'open', open_path)

                errors = []

                def read_turn(entry):
                    try:
                        return server.review_turn_source(entry)
                    except Exception as exc:
                        errors.append(exc)
                        raise

                self.turn_source = read_turn
                self.observe(**{'%13': 'Working'})
                saved = self.file.read_bytes()
                self.alert.reset_mock()
                with unavailable:
                    self.observe(**{'%13': 'Idle'})
                    self.assertEqual(self.file.read_bytes(), saved)
                    self.assertEqual((self.links()[0]['paused'], self.links()[0]['rounds']), (True, 3))
                    self.send.assert_not_called()
                    self.alert.assert_not_called()
                    error, = errors
                    self.assertIsInstance(error, injected_prompts.ReceiptsUnreadable)
                if failure == 'invalid JSON':
                    receipt.write_bytes(before)
                self.assertEqual(self.turn_source(self.worker)[0], 'review-summary')
                self.observe()
                self.assertEqual((self.links()[0]['paused'], self.links()[0]['rounds']), (True, 3))
                self.send.assert_not_called()

    def test_unreadable_between_ticks_turn_leaves_upgrade_pause_untouched(self):
        self.stopped_review_prompt('claude', 3)
        rows = self.rows()
        for row in rows:
            if row.get('cap'):
                row.update(paused='upgrade', upgrade_at=time.time())
            else:
                row['seen_working'] = True
        self.file.write_text(json.dumps(rows))
        self.turn_source = Mock(side_effect=OSError('turn unavailable'))
        self.alert.reset_mock()
        self.observe()
        self.assertEqual(self.rows(), rows)
        self.assertEqual(self.links()[0]['paused'], 'upgrade')
        self.send.assert_not_called()
        self.alert.assert_not_called()

    def test_background_turns_do_not_restart_or_reset_rounds(self):
        # A Monitor event, a finished background shell or a scheduled job is not a new task from Mak.
        self.turn_source = Mock(return_value='background')
        self.request_review()
        self.finish_review()
        self.request_review()  # fix 1, reviewed
        self.finish_review()
        self.assertEqual(self.links()[0]['rounds'], 2)
        self.request_review()  # fix 2 (a feedback turn)
        self.finish_review()  # third failed review: ask Mak
        self.assertTrue(self.links()[0]['paused'])
        self.request_review()  # the ask turn
        count = self.send.call_count
        for _ in range(3):
            self.request_review()  # background turns
        self.assertEqual(self.send.call_count, count)
        self.assertTrue(self.links()[0]['paused'])
        self.assertEqual(self.links()[0]['rounds'], review_links.MAX_ROUNDS)

    def test_background_turn_below_the_limit_keeps_the_round_count(self):
        self.turn_source = Mock(return_value='background')
        self.request_review()
        self.finish_review()
        self.request_review()  # fix 1
        self.finish_review('APPROVED')  # forwarded; resets the count
        self.turn_source.return_value = 'review-feedback'
        self.request_review()  # approval turn
        self.turn_source.return_value = 'background'
        self.request_review()  # a background turn: reviewed, counts from zero
        self.finish_review()
        self.assertEqual(self.links()[0]['rounds'], 1)
        self.request_review()  # fix
        self.request_review()  # background turn while rounds is 1
        self.assertEqual(self.links()[0]['rounds'], 1)

    def test_a_prompt_from_another_agent_does_not_restart_a_paused_review(self):
        # An orchestrator tab that sends "continue" is not Mak: the review stays paused until Mak answers.
        self.turn_source = Mock(return_value='user')
        self.fail_to_limit()
        self.request_review()  # the ask turn
        count = self.send.call_count
        review_links.agent_prompt('%13')
        self.assertIsInstance(self.links()[0]['agent_prompt'], float)
        self.request_review()
        self.assertEqual(self.send.call_count, count)
        self.assertTrue(self.links()[0]['paused'])
        self.assertNotIn('agent_prompt', self.links()[0])
        self.request_review()  # then Mak answers
        self.assertNotIn('paused', self.links()[0])
        self.assertEqual(self.send.call_args.args[0], self.reviewer)

    def test_agent_prompt_marks_only_links_of_that_worker(self):
        self.add(worker='%20', reviewer='%21')
        self.assertTrue(review_links.agent_prompt('%20'))
        self.assertFalse(review_links.agent_prompt('%99'))
        marks = {link['worker']: 'agent_prompt' in link for link in self.links()}
        self.assertEqual(marks, {'%13': False, '%20': True})

    def test_an_old_agent_prompt_does_not_block_maks_restart(self):
        self.turn_source = Mock(return_value='user')
        self.fail_to_limit()
        self.request_review()  # the ask turn
        review_links.agent_prompt('%13')
        link, = self.links()
        link['agent_prompt'] -= review_links.AGENT_PROMPT_TTL + 1
        self.file.write_text(json.dumps([link]))
        self.request_review()  # Mak answers much later
        self.assertNotIn('paused', self.links()[0])
        self.assertEqual(self.send.call_args.args[0], self.reviewer)

    def test_an_agent_turn_longer_than_the_ttl_still_does_not_restart(self):
        self.turn_source = Mock(return_value='user')
        self.fail_to_limit()
        self.request_review()  # the ask turn
        count = self.send.call_count
        review_links.agent_prompt('%13')
        self.observe(**{'%13': 'Working'})
        later = time.time() + review_links.AGENT_PROMPT_TTL + 60
        with patch.object(review_links.time, 'time', return_value=later):
            self.observe(**{'%13': 'Working'})
            self.observe(**{'%13': 'Idle'})
        self.assertEqual(self.send.call_count, count)
        self.assertTrue(self.links()[0]['paused'])
        self.assertEqual(self.links()[0]['rounds'], review_links.MAX_ROUNDS)

    def test_an_agent_prompt_during_a_running_turn_is_saved_on_its_snapshot(self):
        self.turn_source = Mock(return_value='user')
        self.fail_to_limit()
        self.request_review()  # the ask turn
        count = self.send.call_count
        self.observe(**{'%13': 'Working'})  # the snapshot is saved before the agent prompt arrives
        self.assertNotIn('agent', self.links()[0]['restart'])
        review_links.agent_prompt('%13')
        self.observe(**{'%13': 'Working'})
        self.observe(**{'%13': 'Working'})
        self.assertTrue(self.links()[0]['restart']['agent'])
        later = time.time() + review_links.AGENT_PROMPT_TTL + 60
        with patch.object(review_links.time, 'time', return_value=later):
            self.observe(**{'%13': 'Idle'})
        self.assertEqual(self.send.call_count, count)
        self.assertTrue(self.links()[0]['paused'])

    def test_agent_prompt_stamped_mid_tick_still_prevents_live_cap_reset(self):
        # B1405: an agent send that stamps the cap while observe() is reading the turn must not reset the live cap.
        self.turn_source = Mock(return_value='user')
        self.fail_to_limit()
        self.request_review()  # the ask turn
        count = self.send.call_count
        self.observe(**{'%13': 'Working'})

        def turn_with_mid_tick_agent(_worker):
            review_links.agent_prompt('%13', worker_thread=self.worker['thread'])
            return 'user'

        self.turn_source = Mock(side_effect=turn_with_mid_tick_agent)
        self.observe(**{'%13': 'Idle'})
        self.assertEqual(self.send.call_count, count)
        self.assertTrue(self.links()[0]['paused'])
        self.assertEqual(self.links()[0]['rounds'], review_links.MAX_ROUNDS)

    def test_limit_reached_during_maks_turn_counts_only_that_turn(self):
        # Mak starts a new task at two failed rounds; the third failed review lands during that turn.
        self.turn_source = Mock(return_value='user')
        for agent in ('codex', 'claude'):
            with self.subTest(agent=agent):
                self.add()
                self.worker['agent'] = agent
                self.states.update({'%13': 'Idle', '%12': 'Idle'})
                for _ in range(review_links.MAX_ROUNDS - 1):
                    self.request_review()
                    self.finish_review()
                self.request_review()  # fix 2: review 3 requested
                self.assertTrue(self.links()[0]['awaiting'])
                self.observe(**{'%13': 'Working'})  # Mak's new prompt
                self.finish_review()  # review 3 fails during that turn
                if agent == 'claude':  # a busy Claude tab takes the ask at once, so the link is paused mid-turn
                    self.assertTrue(self.links()[0]['paused'])
                self.observe(**{'%13': 'Idle'})
                self.observe()
                link = self.links()[0]
                self.assertEqual(link.get('rounds', 0), 1)
                self.assertNotIn('paused', link)
                self.assertEqual(review_links.paused(), {})

    def test_approval_before_limit_allows_feedback_on_new_work(self):
        for round_number in range(1, review_links.MAX_ROUNDS):
            self.request_review()
            self.finish_review()
            self.assertEqual(self.links()[0]['rounds'], round_number)
        self.request_review()
        self.finish_review('APPROVED')
        self.assertNotIn('rounds', self.links()[0])
        self.assertNotIn('paused', self.links()[0])
        self.request_review()  # the approval follow-up needs no review
        self.assertNotIn('approved_turn', self.links()[0])
        self.request_review()
        self.finish_review()
        self.assertEqual(self.links()[0]['rounds'], 1)
        self.assertEqual(self.send.call_args.args[0], self.worker)
        self.assertEqual(self.send.call_count, 2 * review_links.MAX_ROUNDS + 2)

    def test_stored_awaiting_link_at_limit_pauses_without_feedback(self):
        self.request_review()
        link, = self.links()
        link['rounds'] = review_links.MAX_ROUNDS
        self.file.write_text(json.dumps([link]))
        self.send.reset_mock()
        self.finish_review()
        self.send.assert_not_called()
        link, = self.links()
        self.assertTrue(link['paused'])
        self.assertFalse(link['awaiting'])
        self.assertEqual(link['rounds'], review_links.MAX_ROUNDS)
        for key in ('wait_ticks', 'idle_ticks', 'reviewer_before', 'reviewer_seen_working', 'retries'):
            self.assertNotIn(key, link)

    def test_single_reviewer_approval_clears_rounds_below_the_cap(self):
        self.request_review()
        link, = self.links()
        link.update(rounds=review_links.MAX_ROUNDS - 1)
        self.file.write_text(json.dumps([link]))
        self.finish_review('APPROVED')
        self.assertNotIn('rounds', self.links()[0])
        self.assertNotIn('paused', self.links()[0])

    def test_feedback_turn_consumes_marker_once_and_does_not_reset_rounds(self):
        self.request_review()
        self.finish_review()
        self.observe(**{'%13': 'Working'})
        self.observe()
        self.assertEqual(self.links()[0]['rounds'], 1)
        self.observe(**{'%13': 'Idle'})
        self.finish_review('APPROVED')
        self.assertNotIn('rounds', self.links()[0])

    def test_awaiting_link_consumes_other_reviewers_feedback_turn(self):
        self.add(reviewer='%21')
        reviewer = dict(self.reviewer, id='%21')
        self.states['%21'] = 'Idle'
        entries = [self.worker, self.reviewer, reviewer]
        self.observe(entries=entries, **{'%13': 'Working'})
        self.observe(entries=entries, **{'%13': 'Idle'})
        rows = self.rows()
        cap = next(row for row in rows if row.get('cap'))
        self.set_counts(cap, '%21', rounds=2)
        self.file.write_text(json.dumps(rows))
        self.observe(entries=entries, **{'%12': 'Working'})
        self.observe(entries=entries, **{'%12': 'Idle'})  # only the first reviewer sends feedback
        self.assertEqual([link['rounds'] for link in self.links()], [1, 2])
        self.observe(entries=entries, **{'%13': 'Working'})
        self.observe(entries=entries)
        self.observe(entries=entries, **{'%13': 'Approval'})
        self.observe(entries=entries, **{'%13': 'Working'})
        self.assertEqual([link['rounds'] for link in self.links()], [1, 2])
        self.assertNotIn('restart', self.links()[1])
        self.assertTrue(self.links()[1]['awaiting'])
        self.observe(entries=entries, **{'%13': 'Idle', '%21': 'Working'})
        self.observe(entries=entries, **{'%21': 'Idle'})
        self.assertTrue(self.links()[1]['paused'])
        self.assertEqual([link['rounds'] for link in self.links()], [1, 3])
        self.observe(entries=entries, **{'%13': 'Working'})  # the findings summary turn
        self.observe(entries=entries, **{'%13': 'Idle'})
        self.observe(entries=entries, **{'%13': 'Working'})  # a new user turn
        self.observe(entries=entries, **{'%13': 'Idle'})
        for link in self.links():
            self.assertNotIn('rounds', link)
            self.assertNotIn('paused', link)

    def test_new_user_turn_resets_rounds_even_while_awaiting_review(self):
        self.request_review()
        link, = self.links()
        link.update(rounds=3, paused=True)
        self.file.write_text(json.dumps([link]))
        self.observe(**{'%13': 'Working'})
        self.assertEqual(self.links()[0]['rounds'], 3)  # decided when the turn ends
        self.observe(**{'%13': 'Idle'})
        self.assertNotIn('rounds', self.links()[0])
        self.assertNotIn('paused', self.links()[0])
        self.assertTrue(self.links()[0]['awaiting'])

    def test_old_capped_link_resets_on_new_work(self):
        link, = self.links()
        link['rounds'] = review_links.MAX_ROUNDS
        self.file.write_text(json.dumps([link]))
        self.request_review()
        self.assertNotIn('rounds', self.links()[0])
        self.finish_review()
        self.assertEqual(self.links()[0]['rounds'], 1)

    def test_new_work_resets_all_links_and_not_each_working_tick(self):
        self.add(reviewer='%21')
        reviewer = dict(self.reviewer, id='%21')
        self.states['%21'] = 'Idle'
        self.file.write_text(json.dumps([dict(link, rounds=3, paused=True) for link in self.links()]))
        entries = [self.worker, self.reviewer, reviewer]
        self.observe(entries=entries, **{'%13': 'Working'})
        self.observe(entries=entries)
        self.assertEqual([link['rounds'] for link in self.links()], [3, 3])  # decided when the turn ends
        self.observe(entries=entries, **{'%13': 'Idle'})
        for link in self.links():
            self.assertNotIn('rounds', link)
            self.assertNotIn('paused', link)

    def test_two_reviewers_never_reset_each_others_feedback_rounds(self):
        self.add(reviewer='%21')
        reviewer = dict(self.reviewer, id='%21')
        self.states['%21'] = 'Idle'
        entries = [self.worker, self.reviewer, reviewer]
        turns = []
        def send(entry, text, state):
            self.states[entry['id']] = 'Working'
            turns.append(entry['id'])
        self.send.side_effect = send
        self.observe(entries=entries, **{'%13': 'Working'})
        self.observe(entries=entries, **{'%13': 'Idle'})
        for _ in range(50):
            if not turns:
                break
            pane = turns.pop(0)
            self.observe(entries=entries)
            self.observe(entries=entries, **{pane: 'Idle'})
        self.assertEqual(turns, [], 'automatic review loop did not stop')
        feedback = [call for call in self.send.call_args_list if call.args[0] == self.worker]
        counts = [link['rounds'] for link in self.links()]
        self.assertEqual(sum(counts), len(feedback))
        self.assertEqual(max(counts), review_links.MAX_ROUNDS)
        self.assertTrue(all(link['paused'] for link in self.links()))
        calls = self.send.call_count
        self.observe(entries=entries)
        self.observe(entries=entries)
        self.assertEqual(self.send.call_count, calls)

    def test_feedback_waits_for_worker_idle(self):
        for state in ('Working', 'Approval', 'Input needed', 'Unavailable'):
            with self.subTest(state=state):
                self.add()
                self.send.reset_mock()
                self.states['%12'] = 'Idle'
                self.request_review()
                self.observe(**{'%13': state})
                self.finish_review()
                for _ in range(1000):
                    self.observe()
                self.assertEqual(self.send.call_count, 1)
                self.assertTrue(self.links()[0]['awaiting'])
                self.observe(**{'%13': 'Idle'})
                self.assertEqual(self.send.call_count, 2)
                self.assertEqual(self.send.call_args.args[0], self.worker)
                self.assertEqual(self.links()[0]['rounds'], 1)

    def test_feedback_holds_for_1000_approval_ticks_and_uses_current_reply(self):
        self.request_review()
        self.observe(**{'%13': 'Approval'})
        self.finish_review()
        for _ in range(1000):
            self.observe()
        self.assertTrue(self.links()[0]['awaiting'])
        self.assertEqual(self.links()[0].get('rounds', 0), 0)
        self.reply.return_value = 'Newest feedback.'
        self.observe(**{'%13': 'Idle'})
        self.assertEqual(self.send.call_count, 2)
        self.assertIn('Newest feedback.', self.send.call_args.args[1])

    def test_feedback_draft_and_runtime_errors_retry_without_counting_a_round(self):
        self.request_review()
        self.send.reset_mock()
        self.send.side_effect = [DraftError('draft'), RuntimeError('unavailable'), None]
        self.finish_review()
        self.assertTrue(self.links()[0]['awaiting'])
        self.assertEqual(self.links()[0].get('rounds', 0), 0)
        self.assertNotIn('%13', review_links._last_sent)
        self.observe()
        self.assertTrue(self.links()[0]['awaiting'])
        self.assertNotIn('%13', review_links._last_sent)
        self.observe()
        self.assertEqual(review_links._last_sent['%13'], self.clock.return_value)
        self.assertEqual(self.send.call_count, 3)
        self.assertFalse(self.links()[0]['awaiting'])
        self.assertEqual(self.links()[0]['rounds'], 1)
        self.assertNotIn('retries', self.links()[0])

    def test_unverified_feedback_keeps_the_review_reply_pending_without_retry(self):
        self.request_review()
        self.send.reset_mock()
        failure = DraftUnverified()
        self.send.side_effect = [failure, None]
        self.finish_review()
        self.observe()
        self.send.assert_called_once()
        link, = self.links()
        self.assertTrue(link['awaiting'])
        self.assertEqual(link.get('rounds', 0), 0)
        self.assertEqual(link['delivery_error'], {'pane': '%13', 'message': str(failure)})
        self.alert.assert_called_once()
        self.assertIn(str(failure), self.alert.call_args.args[1])

    def test_unconfirmed_review_grant_stays_pending_without_retry(self):
        self.capped_worker(limit=5, grant_rounds=3, paused=True)
        token = review_links.grantable()['%13']['token']
        review_links.grant('%13', WORKER_THREAD, token)
        failure = DeliveryUncertain()
        self.send.side_effect = [failure, None]
        self.observe()
        self.observe()
        self.send.assert_called_once()
        link, = self.links()
        self.assertTrue(link['grant_pending'])
        self.assertEqual(link['grant_delivery_error'], str(failure))
        self.alert.assert_called_once()
        self.assertIn(str(failure), self.alert.call_args.args[1])

    def test_feedback_retries_1000_failures_then_delivers(self):
        for failure in (DraftError('draft'), RuntimeError('unavailable')):
            with self.subTest(failure=failure):
                self.add()
                self.send.reset_mock(side_effect=True)
                self.request_review()
                self.send.reset_mock()
                self.send.side_effect = failure
                self.finish_review()
                for _ in range(999):
                    self.observe()
                self.assertTrue(self.links()[0]['awaiting'])
                self.assertEqual(self.send.call_count, 1000)
                self.assertEqual(self.links()[0].get('rounds', 0), 0)
                self.send.side_effect = None
                self.reply.return_value = 'Latest feedback.'
                self.observe()
                self.assertFalse(self.links()[0]['awaiting'])
                self.assertEqual(self.links()[0]['rounds'], 1)
                self.assertIn('Latest feedback.', self.send.call_args.args[1])

    def test_old_link_without_review_loop_fields_completes_a_round(self):
        link, = self.links()
        self.assertNotIn('awaiting', link)
        self.assertNotIn('reviewer_seen_working', link)
        self.assertNotIn('rounds', link)
        self.request_review()
        self.finish_review()
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.links()[0]['rounds'], 1)

    def test_missing_worker_survives_grace_then_counts_loss(self):
        with own_time(review_links, time=Mock(return_value=1000)):
            self.add()
        original = self.links()
        for now in (1001, 1029):
            with own_time(review_links, time=Mock(return_value=now)):
                self.observe(entries=[self.reviewer])
            self.assertEqual(self.links(), original)
        with own_time(review_links, time=Mock(return_value=1030)):
            self.observe(entries=[self.reviewer])
        self.assertEqual(self.links()[0]['lost_ticks'], 1)
        self.status.assert_not_called()
        self.send.assert_not_called()
        self.reply.assert_not_called()

    def test_missing_reviewer_survives_within_grace(self):
        with own_time(review_links, time=Mock(return_value=1000)):
            self.add()
        original = self.links()
        with own_time(review_links, time=Mock(return_value=1001)):
            review_links.observe([self.worker], self.status, self.send, self.reply)
        self.assertEqual(self.links(), original)
        self.status.assert_not_called()
        self.send.assert_not_called()

    def test_changed_reviewer_thread_counts_loss_even_with_missing_worker(self):
        for entries in ([self.worker, dict(self.reviewer, thread='new-thread')],
                        [dict(self.reviewer, thread='new-thread')]):
            with own_time(review_links, time=Mock(return_value=1000)):
                self.add()
                review_links.observe(entries, self.status, self.send, self.reply)
            self.assertEqual(self.links()[0]['lost_ticks'], 1)
            self.assertEqual(self.links()[0]['lost_reason'], 'reviewer conversation changed')
        self.status.assert_not_called()
        self.send.assert_not_called()
        self.reply.assert_not_called()

    def test_malformed_created_defaults_without_stopping_other_links(self):
        link, = self.links()
        bad = dict(link, worker='%99', created='invalid')
        self.file.write_text(json.dumps([bad, link]))
        self.observe(**{'%13': 'Working'})
        self.assertNotIn('created', self.links()[0])
        self.assertEqual(self.links()[0]['lost_reason'], 'worker tab is gone')
        self.assertTrue(self.links()[1]['seen_working'])

    def test_worker_thread_is_pinned_once_known_and_changes_count_loss(self):
        for thread in (None, 'pending-123-1', 'not-a-uuid', WORKER_THREAD.upper()):
            self.worker['thread'] = thread
            self.observe(**{'%13': 'Working'})
            self.assertIsNone(self.links()[0]['worker_thread'])
        self.worker['thread'] = WORKER_THREAD
        self.observe()
        self.assertEqual(self.links()[0]['worker_thread'], WORKER_THREAD)
        for thread in ('pending-123-2', None, 'not-a-uuid'):
            self.worker['thread'] = thread
            self.observe()
            self.assertEqual(self.links()[0]['worker_thread'], WORKER_THREAD)
        self.worker['thread'] = THREAD
        self.observe(**{'%13': 'Idle'})
        self.assertEqual(self.links()[0]['lost_ticks'], 1)
        self.assertEqual(self.links()[0]['lost_reason'], 'worker conversation changed')
        self.send.assert_not_called()

    def test_reply_is_cut_to_1500_and_claude_label_is_used(self):
        review_links.add(worker='%13', reviewer='%12', reviewer_thread=THREAD, name='task', agent='claude')
        self.reply.return_value = 'x' * 4001
        self.observe(**{'%13': 'Working'})
        self.observe(**{'%13': 'Idle'})
        text = self.send.call_args.args[1]
        self.assertIn('The Claude tab “task”', text)
        self.assertIn('\n\n' + 'x' * 1500 + '\n\nTranscript:', text)
        self.assertNotIn('x' * 4001, text)

    def test_bad_link_or_callback_does_not_stop_other_links(self):
        self.file.write_text(json.dumps([{}, *self.links()]))
        self.observe(**{'%13': 'Working'})
        self.observe(**{'%13': 'Idle'})
        self.send.assert_called_once()
        with patch.object(review_links, '_read', side_effect=OSError('disk')):
            self.observe()
        with patch.object(review_links, '_write', side_effect=OSError('disk')):
            self.observe(**{'%13': 'Working'})
        self.status.side_effect = RuntimeError('bad pane')
        self.observe()

    def test_callback_can_add_link_without_deadlock_or_lost_update(self):
        self.observe(**{'%13': 'Working'})
        def send(*args):
            self.assertFalse(review_links._lock.locked())
            review_links.add(worker='%20', reviewer='%12', reviewer_thread=THREAD, name='other', agent='claude')
        self.send.side_effect = send
        self.observe(**{'%13': 'Idle'})
        self.assertEqual([link['worker'] for link in self.links()], ['%13', '%20'])
        self.assertFalse(self.links()[0]['seen_working'])

    def test_store_survives_reloading_and_no_change_does_not_write(self):
        self.observe(**{'%13': 'Working'})
        saved = self.file.read_text()
        with patch.object(review_links, '_write') as write:
            self.observe()
        write.assert_not_called()
        self.assertEqual(self.file.read_text(), saved)
        self.observe(**{'%13': 'Idle'})
        self.send.assert_called_once()

    def test_bad_observations_require_30_ticks_and_alert_once(self):
        cases = (
            ([self.reviewer], 'worker tab is gone'),
            ([self.worker], 'reviewer tab is gone'),
            ([self.worker, dict(self.reviewer, thread=WORKER_THREAD)], 'reviewer conversation changed'),
            ([dict(self.worker, thread=THREAD), self.reviewer], 'worker conversation changed'),
        )
        self.assertEqual(review_links.LOSS_TICKS, 30)
        for entries, reason in cases:
            with self.subTest(reason=reason):
                self.file.write_text('[]')
                self.add(seen_working=True)
                link, = self.links()
                link.update(created=0, worker_thread=WORKER_THREAD, awaiting=True)
                self.file.write_text(json.dumps([link]))
                self.alert.reset_mock()
                for tick in range(1, 30):
                    self.observe(entries=entries)
                    self.assertEqual(self.links()[0]['lost_ticks'], tick)
                    self.assertEqual(self.links()[0]['lost_reason'], reason)
                    self.alert.assert_not_called()
                with patch('review_links.sys.stderr', new_callable=io.StringIO) as stderr:
                    self.observe(entries=entries)
                self.assertEqual(review_links.reviewed_by(), {})
                # B1539: only a lost reviewer leaves a notice for the worker.
                notice = self.lost_notice()
                self.assertEqual(notice and notice['reason'], reason if reason.startswith('reviewer') else None)
                self.assertEqual(stderr.getvalue(),
                    f'review link removed: worker=%13 reviewer=%12 name=Fix the bug reason={reason}\n')
                self.alert.assert_called_once_with('Review link lost',
                    f'“Fix the bug”: {reason}. Tether no longer reviews this tab.', '%13')
                self.observe(entries=entries)
                self.assertEqual(self.alert.call_count, 1)
        self.status.assert_not_called()
        self.send.assert_not_called()
        self.reply.assert_not_called()

    def test_healthy_observation_resets_loss_without_extra_writes(self):
        link, = self.links()
        link.update(created=0, worker_thread=WORKER_THREAD)
        self.file.write_text(json.dumps([link]))
        for _ in range(29):
            self.observe(entries=[self.reviewer])
        self.observe()
        self.assertNotIn('lost_ticks', self.links()[0])
        self.assertNotIn('lost_reason', self.links()[0])
        with patch.object(review_links, '_write') as write:
            self.observe()
        write.assert_not_called()
        self.observe(entries=[self.reviewer])
        self.assertEqual(self.links()[0]['lost_ticks'], 1)
        self.alert.assert_not_called()

    def test_failed_discovery_does_not_read_or_change_links(self):
        original = self.file.read_text()
        for entries in ([], [{'id': 'saved'}]):
            with patch.object(review_links, '_read') as read:
                self.observe(entries=entries)
            read.assert_not_called()
            self.assertEqual(self.file.read_text(), original)
        self.status.assert_not_called()
        self.send.assert_not_called()
        self.reply.assert_not_called()

    def test_start_wait_expiry_alert_uses_reason_from_step_copy(self):
        self.add(reviewer_thread=None)
        self.reviewer['thread'] = None
        with own_time(review_links, time=Mock(return_value=self.links()[0]['created'] + 301)), \
                patch('review_links.sys.stderr', new_callable=io.StringIO) as stderr:
            self.observe()
        self.assertEqual(self.links(), [])
        self.assertIn('reason=reviewer never started', stderr.getvalue())
        self.alert.assert_called_once_with('Review link lost',
            '“Fix the bug”: reviewer never started. Tether no longer reviews this tab.', '%13')

    def lost_notice(self):
        """B1539: the pending notice on the worker's cap."""
        return next((row.get('reviewer_lost') for row in self.rows() if row.get('cap') is True), None)

    def later(self, seconds):
        real = time.time
        return own_time(review_links, time=lambda: real() + seconds)

    def worker_texts(self):
        return [call.args[1] for call in self.send.call_args_list if call.args[0]['id'] == '%13']

    def stuck_reviewer(self):
        """A reviewer that waits on a startup screen has no conversation. Its link expires while the worker works."""
        self.add(reviewer_thread=None, worker_thread=WORKER_THREAD, seen_working=True)
        self.reviewer['thread'] = None
        with self.later(review_links.START_WAIT + 1), patch('review_links.sys.stderr', new_callable=io.StringIO):
            self.observe(**{'%13': 'Working'})
        self.assertEqual(review_links.reviewed_by(), {})

    def test_worker_is_told_once_that_its_reviewer_never_started(self):
        self.stuck_reviewer()
        self.assertEqual(self.lost_notice()['reason'], 'reviewer never started')
        with self.later(review_links.START_WAIT + 60):
            self.observe()
            self.assertEqual(self.worker_texts(), [])  # the worker is in a turn
            self.observe(**{'%13': 'Idle'})
            self.observe()
            self.observe()
        text, = self.worker_texts()
        self.assertIn('[Tether review] Reviewer tab %12 no longer reviews this tab: it started no conversation', text)
        self.assertIn('do not push, deploy or merge', text)
        self.assertIn('agent_tab_cli.py start --reviews-me', text)
        self.assertNotIn('\n', text)
        self.assertEqual(review_links._relay_source(text), 'tether')
        self.assertIsNone(self.lost_notice())

    def test_reviewer_started_in_the_notice_turn_gets_the_finished_work(self):
        self.stuck_reviewer()
        with self.later(review_links.START_WAIT + 60):
            self.observe(**{'%13': 'Idle'})
            self.assertEqual(len(self.worker_texts()), 1)
            self.send.reset_mock()
            self.request_send = Mock(side_effect=lambda entry, text, state, **guard: guard['ready']())
            self.turn_source = lambda entry: 'tether'
            self.reviewer['thread'] = THREAD
            self.bind()
            self.observe(**{'%13': 'Working'})
            self.add(reviewer_thread=None, worker_thread=WORKER_THREAD, seen_working=True, reset=False)
            self.observe(**{'%13': 'Working'})
            self.observe(**{'%13': 'Idle'})
        link, = self.links()
        self.assertTrue(link['awaiting'])
        self.assertEqual(link['review_commit'], self.HASH)

    def test_closed_reviewer_tells_the_worker_only_while_a_review_is_open(self):
        def told(closer='%77', **fields):
            self.add(worker_thread=WORKER_THREAD)
            rows = self.rows()
            next(row for row in rows if row.get('reviewer')).update(fields)
            self.file.write_text(json.dumps(rows))
            with review_links.audit.acting('agent-cli', pane=closer):
                review_links.close('%12')
            return self.lost_notice() is not None

        answered = dict(last_review_request='0123abcd')
        self.assertTrue(told())  # never asked
        self.assertTrue(told(closer=None))
        self.assertTrue(told(**answered, awaiting=True, request_id='0123abcd'))
        self.assertTrue(told(**answered, findings_open=True))
        self.assertFalse(told(**answered))
        self.assertFalse(told(closer='%13'))  # the worker closed it

    def test_closed_reviewer_notice_waits_and_a_new_link_or_undo_drops_it(self):
        self.add(worker_thread=WORKER_THREAD)
        snapshot = review_links.capture_close('%12')
        review_links.close('%12')
        self.observe(entries=[self.worker])
        self.assertEqual(self.worker_texts(), [])
        self.assertTrue(review_links.restore_close([snapshot], {'%12': ('%21', THREAD)}, {'%13': WORKER_THREAD}))
        self.assertIsNone(self.lost_notice())
        self.assertEqual(review_links.reviewed_by(), {'%13': ['%21']})
        review_links.close('%21')
        self.assertIsNotNone(self.lost_notice())
        self.add(worker_thread=WORKER_THREAD, reset=False)
        self.assertIsNone(self.lost_notice())
        self.add(worker_thread=WORKER_THREAD)
        self.assertTrue(review_links.remove('%13'))  # an explicit stop stays silent
        self.assertIsNone(self.lost_notice())

    def test_lost_reviewer_notice_retries_a_refused_send_and_names_the_remaining_reviewer(self):
        self.add(worker_thread=WORKER_THREAD)
        self.add(worker_thread=WORKER_THREAD, reviewer='%21', reviewer_thread=WORKER_THREAD, reset=False)
        review_links.close('%12')
        self.send.return_value = False
        with self.later(review_links.GRACE + 1):
            self.observe(entries=[self.worker])
            self.assertIsNotNone(self.lost_notice())
            self.send.return_value = None
            self.observe(entries=[self.worker])
        self.assertIn('Still linked: reviewer tab %21.', self.worker_texts()[-1])
        self.assertNotIn('start --reviews-me', self.worker_texts()[-1])
        self.assertIsNone(self.lost_notice())

    def test_lost_reviewer_notice_is_dropped_at_the_round_limit(self):
        self.capped_worker()
        review_links.close('%12')
        self.assertIsNotNone(self.lost_notice())
        with self.later(review_links.GRACE + 1):
            self.observe(entries=[self.worker])
        self.assertEqual(self.worker_texts(), [])
        self.assertIsNone(self.lost_notice())

    def test_malformed_lost_reviewer_notice_is_dropped(self):
        good = {'reviewer': '%12', 'reason': review_links.CLOSED_REASON, 'at': 1.0}
        cap = {'cap': True, 'worker': '%13', 'worker_thread': WORKER_THREAD, 'name': 'x'}
        self.assertEqual(review_links._sanitize({**cap, 'reviewer_lost': good})['reviewer_lost'], good)
        for bad in (True, {}, {**good, 'reviewer': 'x'}, {**good, 'reason': 'words from a screen'},
                    {**good, 'reason': []}, {**good, 'at': None}):
            self.assertNotIn('reviewer_lost', review_links._sanitize({**cap, 'reviewer_lost': bad}), bad)
        quiet = {**good, 'reason': review_links.IDLE_REASON, 'quiet': True, 'done_base': self.HASH}
        self.assertEqual(review_links._sanitize({**cap, 'reviewer_lost': quiet})['reviewer_lost'], quiet)
        damaged = {**good, 'quiet': 1, 'findings_open': [], 'done_base': True}
        self.assertEqual(review_links._sanitize({**cap, 'reviewer_lost': damaged})['reviewer_lost'], good)

    def late_reviews(self):
        """B885: the open requests that outlived their link."""
        return [late for row in self.rows() if row.get('cap') is True for late in row.get('late_reviews', ())]

    def open_review(self):
        """The reviewer works on a request for HASH."""
        self.add(worker_thread=WORKER_THREAD)
        self.bind()
        self.request_review()
        link, = self.links()
        self.assertTrue(link['awaiting'])
        self.send.reset_mock()
        self.observe(**{'%12': 'Working'})
        return link

    def assert_no_approval(self):
        self.assertFalse(any(row.get(field) for row in self.rows()
                             for field in ('approved_commit', 'approved_state', 'approved_request')))

    def test_findings_that_arrive_after_the_review_was_stopped_reach_the_worker_once(self):
        self.open_review()
        self.assertTrue(review_links.remove('%13', '%12'))
        self.observe()
        self.assertEqual(self.worker_texts(), [])  # no verdict yet
        self.anchored_reply = FINDINGS
        self.observe(**{'%12': 'Idle', '%13': 'Working'})
        # Tether closes an unlinked reviewer soon after it goes quiet. The verdict is already stored.
        for _ in range(3):
            self.observe(entries=[self.worker], **{'%13': 'Idle'})
        text, = self.worker_texts()
        self.assertIn(FINDINGS, text)
        self.assertIn(self.HASH, text)
        self.assertIn('after its review of this tab ended', text)
        self.assertEqual(review_links._relay_source(text), 'tether')
        self.assertEqual(self.late_reviews(), [])
        self.assert_no_approval()
        self.alert.assert_not_called()

    def test_late_approval_of_an_earlier_commit_is_delivered_and_approves_nothing(self):
        self.open_review()
        self.head = 'b' * 40  # the worker moved on, then ended the review
        review_links.remove('%13')
        self.anchored_reply = f'APPROVED {self.HASH}'
        for _ in range(3):
            self.observe(**{'%12': 'Idle'})
        text, = self.worker_texts()
        self.assertIn(f'APPROVED {self.HASH}', text)
        self.assertIn('not an approval to push, deploy or merge', text)
        self.assertFalse(any('reviewer' in row for row in self.rows()))
        self.assert_no_approval()

    def test_approval_that_the_worker_moved_past_is_reported_in_the_activity_log(self):
        self.open_review()
        self.head = 'b' * 40
        self.anchored_reply = f'APPROVED {self.HASH}'
        with patch.object(review_links.audit, 'record') as record:
            self.observe(**{'%12': 'Idle'})
        verdict, = [item for item in record.call_args_list if item.args[0] == 'review.verdict']
        self.assertIn('Approval not forwarded', verdict.args[1])
        self.assertFalse(verdict.kwargs['approved'])
        self.assertEqual(verdict.kwargs['commit'], self.HASH[:12])
        self.assert_no_approval()

    def test_stop_without_an_open_request_stays_quiet(self):
        self.open_review()
        self.anchored_reply = FINDINGS
        self.observe(**{'%12': 'Idle'})
        self.assertEqual(len(self.worker_texts()), 1)
        review_links.remove('%13')
        self.assertEqual(self.late_reviews(), [])
        for _ in range(3):
            self.observe()
        self.assertEqual(len(self.worker_texts()), 1)
        self.alert.assert_not_called()

    def test_late_verdict_goes_to_mak_when_the_worker_cannot_get_it(self):
        def gone():
            return [self.reviewer]

        def moved():
            return [dict(self.worker, thread=PARENT_THREAD), self.reviewer]

        def paused():
            rows = self.rows()
            next(row for row in rows if row.get('cap'))['paused'] = True
            self.file.write_text(json.dumps(rows))
            return self.entries

        for case in (gone, moved, paused):
            with self.subTest(case=case.__name__):
                self.alert.reset_mock()
                self.open_review()
                review_links.remove('%13')
                entries = case()
                self.reviewer['transcript'] = '/logs/reviewer.jsonl'
                self.anchored_reply = FINDINGS
                self.observe(entries=entries, **{'%12': 'Idle'})
                with self.later(review_links.LATE_LOST + 1):
                    self.alert.return_value = None
                    self.observe(entries=entries)
                    self.observe(entries=entries)
                self.alert.assert_called_once()
                title, body, pane = self.alert.call_args.args
                self.assertEqual((title, pane), ('Late review verdict', '%13'))
                self.assertIn('/logs/reviewer.jsonl', body)
                self.assertEqual(self.worker_texts(), [])
                self.assertEqual(self.late_reviews(), [])

    def test_verdict_after_the_worker_conversation_changed_goes_to_mak(self):
        self.open_review()
        moved = [dict(self.worker, thread=PARENT_THREAD), self.reviewer]
        for _ in range(review_links.LOSS_TICKS):
            self.observe(entries=moved, **{'%12': 'Working'})
        self.assertFalse(any('reviewer' in row for row in self.rows()))
        self.alert.reset_mock()
        self.anchored_reply = FINDINGS
        self.observe(entries=moved, **{'%12': 'Idle'})
        with self.later(review_links.LATE_LOST + 1):
            self.observe(entries=moved)
            self.observe(entries=moved)
        self.alert.assert_called_once()
        self.assertEqual(self.alert.call_args.args[0], 'Late review verdict')
        self.assertEqual(self.worker_texts(), [])

    def test_late_verdict_survives_a_refused_send_a_new_link_and_expiry(self):
        self.open_review()
        review_links.remove('%13')
        self.anchored_reply = FINDINGS
        self.send.return_value = False
        for _ in range(3):
            self.observe(**{'%12': 'Idle'})
        self.assertEqual(self.late_reviews()[0]['reply'], FINDINGS)
        self.add(keep_late=True, worker_thread=WORKER_THREAD, reviewer='%21', reviewer_thread=PARENT_THREAD)
        self.assertEqual(len(self.late_reviews()), 1)
        review_links.remove('%13')
        self.alert.assert_not_called()
        with self.later(review_links.SAVED_CAP_TTL + 60):
            self.observe()
            self.observe()
        self.alert.assert_called_once()
        self.assertEqual(self.late_reviews(), [])

    def test_stopped_review_without_a_verdict_expires_quietly(self):
        for end in ('interrupted', 'expired'):
            with self.subTest(end=end):
                self.open_review()
                review_links.remove('%13')
                self.assertEqual(len(self.late_reviews()), 1)
                if end == 'interrupted':
                    self.anchored_reply = review_links.REPLY_INTERRUPTED
                with self.later(review_links.SAVED_CAP_TTL + 60 if end == 'expired' else 0):
                    self.observe(**{'%12': 'Idle'})
                self.assertEqual(self.late_reviews(), [])
        self.assertEqual(self.worker_texts(), [])
        self.alert.assert_not_called()

    def test_replaced_link_keeps_its_open_request(self):
        link = self.open_review()
        self.add(keep_late=True, worker_thread=WORKER_THREAD)
        late, = self.late_reviews()
        self.assertEqual(late['request'], link['request_id'])

    def test_stop_during_the_delivery_of_a_verdict_does_not_deliver_it_twice(self):
        self.open_review()
        self.anchored_reply = FINDINGS
        self.send.side_effect = lambda *args, **kwargs: review_links.remove('%13') and None
        for _ in range(3):
            self.observe(**{'%12': 'Idle'})
        self.assertFalse(any('reviewer' in row for row in self.rows()))
        self.assertEqual(len(self.worker_texts()), 1)
        self.assertEqual(self.late_reviews(), [])

    def test_undo_of_a_reviewer_close_does_not_repeat_a_late_verdict(self):
        self.open_review()
        review_links.remove('%13')
        self.add(keep_late=True, worker_thread=WORKER_THREAD, reviewer='%21', reviewer_thread=PARENT_THREAD,
                 reset=False)
        self.anchored_reply = FINDINGS
        self.observe(**{'%12': 'Idle', '%13': 'Working', '%21': 'Idle'})
        snapshot = review_links.capture_close('%21')
        review_links.close('%21')
        self.observe(**{'%13': 'Idle'})
        self.assertEqual(self.late_reviews(), [])
        self.assertTrue(review_links.restore_close([snapshot], {'%21': ('%22', PARENT_THREAD)},
                                                   {'%13': WORKER_THREAD}))
        self.assertEqual(self.late_reviews(), [])

    def test_late_and_lost_notices_reset_no_review_count(self):
        # Review of B885: Antigravity keeps no receipts, so these notices looked like a prompt from Mak (R10).
        late = review_links._late_message({'reviewer': '%12', 'request': 'abcdef12', 'at': 1, 'commit': self.HASH,
                                           'reply': FINDINGS})
        lost = {'reviewer': '%12', 'reason': 'reviewer tab is gone', 'at': 1}
        paused = review_links._late_message({'reviewer': '%12', 'request': 'abcdef12', 'at': 1, 'paused': True,
                                             'reply': FINDINGS})
        self.assertIn('while the review of this tab was paused', paused)
        texts = {'late': late, 'paused': paused, 'lost': review_links._lost_message(lost, []),
                 'lost, one left': review_links._lost_message(lost, ['%14', '%15']),
                 'file': f'{review_links.REVIEW_POINTERS["tether"]} Read the full text in /srv/late.txt'}
        for agent, (name, text) in product(REVIEW_TRANSCRIPT_AGENTS, texts.items()):
            if name == 'file' and agent != 'antigravity':
                continue  # their receipt holds the source
            with self.subTest(agent=agent, notice=name):
                self.add(worker_thread=WORKER_THREAD)
                rows = self.rows()
                cap = next(row for row in rows if row.get('cap'))
                self.set_counts(cap, '%12', rounds=2)
                self.file.write_text(json.dumps(rows))
                self.worker.update(agent=agent, writable=True,
                                   transcript=str(self.file.parent / f'{name}-{agent}.jsonl'))
                if agent == 'claude':
                    self.worker['registry'] = '/r'
                self.turn_source = server.review_turn_source
                with injected_prompts.track_send(self.worker, text, 'review') as delivery:
                    self.write_worker_turn(delivery)
                self.assertEqual(self.turn_source(self.worker)[0], 'tether')
                self.request_review()
                link, = self.links()
                self.assertEqual(link['rounds'], 2)
                self.assertTrue(link['awaiting'])  # the work of that turn still gets its review
                self.write_worker_turn('Please start over.', mode='w' if agent == 'antigravity' else 'a')
                self.assertEqual(self.turn_source(self.worker)[0], 'user')

    def test_uncertain_late_delivery_is_never_sent_again(self):
        for failure in (DraftUnverified(), DeliveryUncertain()):
            with self.subTest(failure=type(failure).__name__):
                self.open_review()
                review_links.remove('%13', '%12')
                self.anchored_reply = FINDINGS
                self.send.side_effect = failure
                self.alert.reset_mock()
                self.alert.return_value = False  # the alert fails too
                for _ in range(4):
                    self.observe(**{'%12': 'Idle', '%13': 'Idle'})
                self.assertEqual(len(self.worker_texts()), 1)
                self.assertEqual(len(self.late_reviews()), 1)
                self.alert.return_value = None
                self.alert.reset_mock()
                self.observe()
                self.observe()
                self.alert.assert_called_once()
                self.assertIn('could not confirm', self.alert.call_args.args[1])
                self.assertEqual(self.late_reviews(), [])
                self.assertEqual(len(self.worker_texts()), 1)
                self.send.side_effect = None
                self.anchored_reply = None

    # B1837: the link stays, but its paused review takes no verdict.
    PAUSES = {'unreadable': {'unreadable': True}, 'paused': {'paused': True},
              'round cap': {'counts': {'rounds': review_links.MAX_ROUNDS}},
              'allowance': {'auto_until': 5, 'auto_rounds': 5, 'mak_grants': 1, 'limit': 5, 'grant_rounds': 3,
                            'counts': {'rounds': 5}}}

    def pause_open_review(self, case):
        link = self.open_review()
        self.alert.reset_mock()
        rows = self.rows()
        cap = next(row for row in rows if row.get('cap'))
        fields = dict(self.PAUSES[case])
        if counts := fields.pop('counts', None):
            self.set_counts(cap, '%12', **counts)
        cap.update(fields)
        self.file.write_text(json.dumps(rows))
        return link, deepcopy(cap.get('counts', {}))

    def test_findings_of_a_live_reviewer_are_reported_once_while_the_review_is_paused(self):
        for case, still_working in product(self.PAUSES, (True, False)):
            with self.subTest(case=case, still_working=still_working):
                link, counts = self.pause_open_review(case)
                if still_working:
                    self.observe(**{'%12': 'Working'})
                self.anchored_reply = FINDINGS
                for _ in range(3):
                    self.observe(**{'%12': 'Idle'})
                late = [call for call in self.alert.call_args_list if call.args[0] == 'Late review verdict']
                self.assertEqual(late, [])
                with self.later(review_links.LATE_LOST + 1):
                    self.observe()
                    self.observe()
                late = [call.args[1] for call in self.alert.call_args_list if call.args[0] == 'Late review verdict']
                if case == 'unreadable':  # the worker can still take the findings
                    text, = self.worker_texts()
                    self.assertIn(FINDINGS, text)
                    self.assertIn('while the review of this tab was paused', text)
                    self.assertEqual(review_links._relay_source(text), 'tether')
                    self.assertEqual(late, [])
                else:
                    self.assertEqual(self.worker_texts(), [])
                    body, = late
                    self.assertIn('while the review was paused', body)
                    self.assertIn('%12', body)
                self.assertEqual(self.late_reviews(), [])
                self.assertFalse(self.links()[0]['awaiting'])
                self.assertEqual(self.links()[0]['reviewer'], link['reviewer'])
                self.assertEqual(next(row for row in self.rows() if row.get('cap')).get('counts', {}), counts)
                self.assert_no_approval()

    def test_paused_approval_of_a_live_reviewer_approves_nothing(self):
        self.pause_open_review('unreadable')
        self.anchored_reply = f'APPROVED {self.HASH}'
        for _ in range(3):
            self.observe(**{'%12': 'Idle'})
        text, = self.worker_texts()
        self.assertIn('not an approval to push, deploy or merge', text)
        self.assert_no_approval()

    def test_findings_of_a_paused_review_reach_the_worker_when_the_pause_ends(self):
        self.pause_open_review('paused')
        self.anchored_reply = FINDINGS
        self.observe(**{'%12': 'Idle'})
        self.assertEqual(self.late_reviews()[0]['reply'], FINDINGS)
        rows = self.rows()
        next(row for row in rows if row.get('cap')).pop('paused')
        self.file.write_text(json.dumps(rows))
        self.observe()
        self.observe()
        text, = self.worker_texts()
        self.assertIn(FINDINGS, text)
        self.assertEqual(self.late_reviews(), [])

    def test_uncertain_delivery_of_paused_findings_is_never_sent_again(self):
        self.pause_open_review('unreadable')
        self.anchored_reply = FINDINGS
        self.send.side_effect = DeliveryUncertain()
        for _ in range(4):
            self.observe(**{'%12': 'Idle'})
        self.assertEqual(len(self.worker_texts()), 1)
        late = [call for call in self.alert.call_args_list if call.args[0] == 'Late review verdict']
        self.assertEqual(len(late), 1)
        self.assertEqual(self.late_reviews(), [])

    def test_latest_reply_that_mak_forwards_into_a_paused_review_is_kept(self):
        for case in ('unreadable', 'allowance', 'paused'):
            for same in (True, False):
                with self.subTest(case=case, same=same):
                    self.pause_open_review(case)
                    rows = self.rows()
                    link = next(row for row in rows if row.get('reviewer'))
                    link.pop('request_id')
                    link['send_reply'] = review_links._digest(FINDINGS)
                    self.file.write_text(json.dumps(rows))
                    self.reply.return_value = FINDINGS if same else 'A newer answer.'
                    self.observe(**{'%12': 'Idle', '%13': 'Idle'})
                    self.observe()
                    stalled = self.links()[0].get('stalled')
                    if same:
                        self.assertIsNone(stalled)
                        kept = [late['reply'] for late in self.late_reviews()]
                        sent = [text for text in self.worker_texts() if FINDINGS in text]
                        self.assertEqual(len(kept) + len(sent), 1)
                    else:
                        self.assertIsNotNone(stalled)
                        self.assertEqual(self.late_reviews(), [])

    def test_deferral_in_a_paused_review_is_not_kept_as_findings(self):
        """B1844: "Send latest reply" and an open request drop a deferral in the same way."""
        deferral = '  DEFERRED: waiting for the commit.'
        for case, forwarded in product(self.PAUSES, (True, False)):
            with self.subTest(case=case, forwarded=forwarded):
                self.send.reset_mock()
                link, counts = self.pause_open_review(case)
                if forwarded:
                    rows = self.rows()
                    row = next(row for row in rows if row.get('reviewer'))
                    row.pop('request_id')
                    row['send_reply'] = review_links._digest(deferral)
                    self.file.write_text(json.dumps(rows))
                    self.reply.return_value = deferral
                else:
                    self.anchored_reply = deferral
                for _ in range(3):
                    self.observe(**{'%12': 'Idle', '%13': 'Idle'})
                with self.later(review_links.LATE_LOST + 1):
                    self.observe()
                    self.observe()
                self.assertEqual(self.late_reviews(), [])
                self.assertEqual(self.worker_texts(), [])
                self.assertNotIn('Late review verdict', [call.args[0] for call in self.alert.call_args_list])
                kept, = self.links()
                self.assertEqual(kept['reviewer'], link['reviewer'])
                self.assertFalse(kept['awaiting'])
                self.assertIsNone(kept.get('stalled'))
                self.assertEqual(next(row for row in self.rows() if row.get('cap')).get('counts', {}), counts)
                self.assert_no_approval()
                self.anchored_reply = None

    def test_late_reviews_of_two_writers_are_both_kept(self):
        first, second = ({'reviewer': pane, 'request': request, 'at': 1.0}
                         for pane, request in (('%12', '0123abcd'), ('%21', 'abcd0123')))
        self.assertEqual(review_links._merge({}, {'late_reviews': [first]}, {'late_reviews': [second]}),
                         {'late_reviews': [second, first]})

    def test_malformed_late_review_is_dropped(self):
        good = {'reviewer': '%12', 'request': '0123abcd', 'at': 1.0}
        answered = {**good, 'commit': self.HASH, 'reply': FINDINGS, 'replied_at': 2.0, 'source': '/logs/x.jsonl'}
        cap = {'cap': True, 'worker': '%13', 'worker_thread': WORKER_THREAD, 'name': 'x'}
        bad = [True, {}, {**good, 'paused': 'yes'}, {**good, 'reviewer': 'x'}, {**good, 'request': 7}, {**good, 'at': None},
               {**good, 'commit': 'short'}, {**good, 'reply': 'x'}, {**answered, 'source': None}]
        self.assertEqual(review_links._sanitize({**cap, 'late_reviews': [good, *bad, answered]})['late_reviews'],
                         [good, answered])
        for value in (bad, 'x', {}):
            self.assertNotIn('late_reviews', review_links._sanitize({**cap, 'late_reviews': value}))

    def test_pause_alerts_once_and_explicit_remove_does_not_alert(self):
        self.add(seen_working=True)
        link, = self.links()
        link['rounds'] = review_links.MAX_ROUNDS
        self.file.write_text(json.dumps([link]))
        self.observe()
        self.alert.assert_called_once_with('Review paused',
            '“Fix the bug” reached the round limit (3 rounds). '
            'Tap Allow 2 more rounds in Tether or answer in that tab to restart reviews.', '%13')
        self.observe()
        self.assertTrue(review_links.remove('%13'))
        self.observe()
        self.assertEqual(self.alert.call_count, 1)

    def test_alert_failure_keeps_store_changes_and_other_alerts(self):
        link, = self.links()
        link.update(created=0, lost_ticks=29)
        self.file.write_text(json.dumps([link, dict(link, worker='%20')]))
        self.alert.side_effect = RuntimeError('push failed')
        with patch('review_links.sys.stderr', new_callable=io.StringIO):
            self.observe(entries=[self.reviewer])
        self.assertEqual(self.links(), [])
        self.assertEqual(self.alert.call_count, 2)
        self.assertEqual([call.args[2] for call in self.alert.call_args_list], ['%13', '%20'])

    def test_failed_store_write_never_alerts(self):
        link, = self.links()
        link.update(created=0, lost_ticks=29)
        self.file.write_text(json.dumps([link]))
        with patch.object(review_links, '_write', side_effect=OSError('disk')):
            self.observe(entries=[self.reviewer])
        self.assertEqual(self.links(), [link])
        self.alert.assert_not_called()

    def test_approval_followup_is_skipped_then_next_turn_is_reviewed(self):
        self.request_review()
        self.finish_review('APPROVED')
        self.send.reset_mock()
        self.observe()  # approval has not started yet
        self.assertTrue(self.links()[0]['approved_turn'])
        self.request_review()
        self.send.assert_not_called()
        self.assertFalse(self.links()[0]['seen_working'])
        self.assertNotIn('approved_turn', self.links()[0])
        self.assertNotIn('approved_before', self.links()[0])
        self.request_review()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)

    def test_approval_followup_shorter_than_tick_is_skipped(self):
        for agent in ('codex', 'antigravity'):
            with self.subTest(agent=agent):
                self.add()
                self.worker['agent'] = agent
                self.turn_source = lambda entry: ('review-feedback', None, None)
                self.request_review()
                self.finish_review('APPROVED')
                self.send.reset_mock()
                self.reply.return_value = f'Approved next step is done in {agent}.'
                self.observe()
                self.send.assert_not_called()
                self.assertNotIn('approved_turn', self.links()[0])
                self.assertNotIn('approved_before', self.links()[0])
                self.request_review()
                self.send.assert_called_once()
                self.assertEqual(self.send.call_args.args[0], self.reviewer)

    def test_approval_retries_draft_and_runtime_errors(self):
        self.request_review()
        self.send.reset_mock()
        self.send.side_effect = [DraftError('draft'), RuntimeError('gone'), None]
        self.finish_review('APPROVED')
        for _ in range(2):
            self.assertTrue(self.links()[0]['awaiting'])
            self.assertNotIn('approved_turn', self.links()[0])
            self.assertNotIn('approved_state', self.links()[0])
            self.assertNotIn('%13', review_links._last_sent)
            self.observe()
        self.assertFalse(self.links()[0]['awaiting'])
        self.assertTrue(self.links()[0]['approved_turn'])
        self.assertEqual(self.send.call_count, 3)

    def test_approval_uses_feedback_delivery_gate(self):
        self.request_review()
        self.observe(**{'%13': 'Approval'})
        self.finish_review('APPROVED')
        self.assertTrue(self.links()[0]['awaiting'])
        self.observe(**{'%13': 'Working'})  # Codex cannot accept a busy send
        self.assertTrue(self.links()[0]['awaiting'])
        self.worker['agent'] = 'claude'
        review_links._last_sent['%13'] = self.clock.return_value
        self.observe(elapsed=5)
        self.assertTrue(self.links()[0]['awaiting'])
        self.observe(elapsed=1)
        self.assertFalse(self.links()[0]['awaiting'])
        self.assertTrue(self.links()[0]['worker_busy_send'])
        self.send.assert_called_with(self.worker,
            '[Tether review] Approved by the reviewer tab (%12):\n\nAPPROVED\n\n'
            'The review is complete. Do the next step your instructions give for an approved review, then stop.',
            'Working')
        self.observe(**{'%13': 'Idle'})
        self.observe()
        self.assertEqual(self.send.call_count, 2)
        self.assertNotIn('approved_turn', self.links()[0])
        self.request_review()
        self.assertEqual(self.send.call_count, 3)

    def test_empty_turns_use_own_limit_and_alert(self):
        self.work_mark = Mock(return_value='same tree')
        self.request_review()
        self.finish_review()
        self.assertEqual(self.links()[0]['rounds'], 1)
        for count in range(1, review_links.MAX_ROUNDS + 1):
            self.request_review()
            self.assertTrue(self.links()[0]['empty_turn'])
            self.finish_review()
            self.assertEqual(self.links()[0]['rounds'], 1)
            self.assertEqual(self.links()[0]['empty_rounds'], count)
            self.assertNotIn('empty_turn', self.links()[0])
        self.assertTrue(self.links()[0]['paused'])  # the third empty review asked Mak
        self.request_review()  # the ask turn: no review
        self.assertEqual(self.work_mark.call_count, 4)
        self.alert.assert_called_once()
        self.assertEqual(self.alert.call_args.args[0], 'Review needs you')
        self.observe()
        self.assertEqual(self.alert.call_count, 1)
        self.observe(**{'%13': 'Working'})  # a new prompt from Mak resets both limits when its turn ends
        self.assertEqual(self.links()[0]['empty_rounds'], review_links.MAX_ROUNDS)
        self.observe(**{'%13': 'Idle'})
        self.assertNotIn('rounds', self.links()[0])
        self.assertNotIn('empty_rounds', self.links()[0])
        self.assertEqual(self.links()[0]['work_mark'], 'same tree')

    def test_changed_or_unknown_mark_counts_as_work(self):
        for mark in ('new tree', None):
            with self.subTest(mark=mark):
                self.add()
                self.work_mark = Mock(return_value='old tree')
                self.request_review()
                self.finish_review()
                self.work_mark.return_value = mark
                self.request_review()
                self.assertNotIn('empty_turn', self.links()[0])
                self.assertEqual(self.links()[0]['work_mark'], mark)
                self.finish_review()
                self.assertEqual(self.links()[0]['rounds'], 2)
                self.assertNotIn('empty_rounds', self.links()[0])

    def test_work_mark_is_only_stored_on_successful_request(self):
        self.work_mark = Mock(return_value='tree')
        self.observe(**{'%13': 'Working'})
        self.work_mark.assert_not_called()
        self.observe(**{'%13': 'Idle', '%12': 'Approval'})
        self.work_mark.assert_not_called()
        self.send.side_effect = DraftError('draft')
        self.observe(**{'%12': 'Idle'})
        self.work_mark.assert_called_once_with(self.worker)
        self.assertNotIn('work_mark', self.links()[0])
        self.send.side_effect = None
        self.observe()
        self.assertEqual(self.links()[0]['work_mark'], 'tree')
        self.finish_review()
        self.assertEqual(self.work_mark.call_count, 2)

    def test_awaiting_empty_round_limit_pauses_and_late_approval_keeps_it_paused(self):
        self.request_review()
        link, = self.links()
        link.update(empty_rounds=review_links.MAX_ROUNDS)
        self.file.write_text(json.dumps([link]))
        self.finish_review()
        self.assertTrue(self.links()[0]['paused'])
        self.assertEqual(self.alert.call_count, 1)
        link, = self.links()
        link.update(awaiting=True, reviewer_seen_working=True, rounds=2, work_mark='tree')
        self.file.write_text(json.dumps([link]))
        self.send.reset_mock()
        self.finish_review('APPROVED')
        self.send.assert_called_once()
        self.assertIn('Approved by the reviewer tab', self.send.call_args.args[1])
        link, = self.links()
        self.assertFalse(set(review_links.COUNTS) & link.keys())
        self.assertTrue(link['paused'])
        self.assertEqual(link['work_mark'], 'tree')
        self.assertEqual(self.alert.call_count, 1)
        with self.assertRaisesRegex(ValueError, 'Mak or the parent'):
            review_links.check_cap('%13', WORKER_THREAD)

    def test_notice_monitor_fake_pane_tick_preserves_seeded_link(self):
        isolate_notice_monitor(self)
        link, = self.links()
        link['created'] = 0
        self.file.write_text(json.dumps([link]))
        entry = {'id': '%1', 'agent': 'claude', 'thread': 'conversation', 'owner_pid': 1, 'writable': True}
        with patch.object(server, 'sessions', return_value=[entry]), \
                patch.object(server, 'live_status', return_value={'state': 'Idle'}), \
                own_time(server, sleep=Mock(side_effect=StopIteration)):
            with self.assertRaises(StopIteration):
                server.monitor_notices()
        self.assertEqual(self.links(), [dict(link, lost_ticks=1, lost_reason='worker tab is gone')])

    # B205: reviews bound to a commit

    HASH = '1f0e' * 10
    NEXT = '2a9d' * 10
    REPO = {'path': '/srv/project/.git', 'dev': 2049, 'ino': 77}

    def git_directory(self, folder):
        return self.git_dirs.setdefault(folder, dict(path=f'{folder}/.git', dev=1, ino=len(self.git_dirs) + 1))

    def locate_unbound_verdict(self, commit, folder='/work/my tree'):
        identity = self.git_directory(folder)
        self.folder = lambda entry: (folder, identity)
        self.scope = lambda entry: (dict(commit=commit, dirty=False, mark='worktree fingerprint',
                                         folder=folder, git_dir=identity)
                                    if entry.get('review_folder') == folder else None)

    def bind(self, commit=None, *, dirty=False, rules=True, mark='worktree fingerprint', **scope_fields):
        """The worker's folder is at `commit`. The request and the approval check read it from here."""
        self.head = commit or self.HASH
        folder = scope_fields.get('folder', '/work/my tree')
        identity = self.git_directory(folder) if folder else None
        self.scope = lambda entry: {'commit': self.head, 'dirty': dirty, 'folder': folder, 'git_dir': identity,
                                    'rules': rules, 'mark': mark, **scope_fields}
        self.commit = lambda entry: self.head
        # As in the server: the reviewer's reply is read at the transcript anchor of the request.
        self.anchored_reply = None
        self.review_reply = lambda entry, request_id: self.anchored_reply

    def finished_turn(self, reply, commit, *, dirty=False):
        """B1267: the worker ends a turn at `commit` with `reply` as its final reply in the real transcript."""
        self.turn_reply = server.review_worker_reply
        self.bind(commit, dirty=dirty)
        if self.worker['agent'] == 'claude':
            records = [claude('user', 'Work on it.'), claude_final(reply), CLAUDE_DONE]
        elif self.worker['agent'] == 'antigravity':
            path = Path(self.worker['transcript'])
            step = len(path.read_bytes().splitlines()) if path.exists() else 0
            records = [dict(type='USER_INPUT', step_index=step, content='<USER_REQUEST>Work on it.</USER_REQUEST>'),
                       dict(type='PLANNER_RESPONSE', step_index=step + 1, status='DONE', source='MODEL', content=reply)]
        else:
            def event(kind):
                return {'type': 'event_msg', 'payload': {'type': kind}}
            records = [event('task_started'), codex('user', 'Work on it.'),
                       codex('assistant', reply, phase='final_answer'), event('task_complete')]
        write_records(Path(self.worker['transcript']), records, 'a')
        self.reply.return_value = reply  # the latest reply that a request quotes
        self.request_review()

    def requests(self):
        return [call.args[1] for call in self.send.call_args_list if call.args[0] is self.reviewer]

    def test_turn_that_needs_mak_sends_no_request(self):
        rows = self.file.read_bytes()
        for agent, reply in product(('claude', 'codex'), ('Which option do you want?\n\nNeeds you: yes',
                                                          'Which option?\n\n**Needs you:** yes')):
            with self.subTest(agent=agent, reply=reply):
                self.file.write_bytes(rows)
                self.send.reset_mock()
                self.worker['agent'] = agent
                self.finished_turn(reply, self.HASH)
                self.send.assert_not_called()
                self.assertFalse(self.links()[0]['seen_working'])
                # The turn that reports the work done asks once, Markdown or not.
                self.finished_turn('Committed the fix.\n\n**Needs you:** no', self.HASH)
                self.assertEqual(len(self.requests()), 1)
                self.assertIn(f'Commit under review: {self.HASH}', self.requests()[0])
                self.observe()
                self.assertEqual(len(self.requests()), 1)

    def test_reply_without_a_status_line_lets_the_commit_decide(self):
        """Tether's own rules teach only "Needs you: yes": a worker without them (no autonomy hook) still gets reviews."""
        rows = self.file.read_bytes()
        for agent, reply in product(('claude', 'codex'), ('I fixed it.', 'Needs you: no\n\nOne more note.')):
            with self.subTest(agent=agent, reply=reply):
                self.file.write_bytes(rows)
                self.send.reset_mock()
                self.worker['agent'] = agent
                self.finished_turn(reply, self.HASH)
                self.assertEqual(len(self.requests()), 1)
                self.finished_turn(reply, self.HASH)  # no new commit
                self.assertEqual(len(self.requests()), 1)

    def test_finished_turn_with_an_unreadable_reply_lets_the_commit_decide(self):
        rows, source = self.file.read_bytes(), self.turn_source
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                self.file.write_bytes(rows)
                self.turn_source = source
                self.send.reset_mock()
                self.worker['agent'] = agent
                self.finished_turn('Committed.\n\nNeeds you: yes', self.HASH)
                self.send.assert_not_called()
                with patch.object(server, 'review_worker_reply', return_value=None):  # an ambiguous transcript
                    self.finished_turn('Committed.\n\nNeeds you: yes', self.NEXT)  # no end time: it waits
                    self.send.assert_not_called()
                    self.assertTrue(self.links()[0]['seen_working'])
                    self.turn_source = lambda entry: ('user', 100.0, 101.0)  # the turn ended
                    self.observe()
                self.assertEqual(len(self.requests()), 1)
                self.assertIn(f'Commit under review: {self.NEXT}', self.requests()[0])

    def test_done_turn_without_a_new_clean_commit_sends_no_request(self):
        rows = self.file.read_bytes()
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                self.file.write_bytes(rows)
                self.send.reset_mock()
                self.worker['agent'] = agent
                self.finished_turn('Committed the work.\n\nNeeds you: no', self.HASH)
                self.finished_turn('I checked the docs.\n\nNeeds you: no', self.HASH)  # no new commit
                self.assertEqual(len(self.requests()), 1)
                self.finish_review(FINDINGS)
                for commit, dirty in ((self.HASH, True), (self.NEXT, True)):
                    self.finished_turn('I fixed the findings.\n\nNeeds you: no', commit, dirty=dirty)
                    self.assertEqual(len(self.requests()), 1, (commit, dirty))
                    self.assertFalse(self.links()[0]['seen_working'])
                self.finished_turn('I committed the fix.\n\nNeeds you: no', self.NEXT)
                self.assertEqual(len(self.requests()), 2)
                self.assertIn(f'Commit under review: {self.NEXT}', self.requests()[1])

    def notices(self):
        return [call.args[1] for call in self.send.call_args_list if call.args[0] is self.worker
                and call.args[1].startswith(review_links.NO_REQUEST_HEAD)]

    def test_done_turn_with_uncommitted_changes_tells_the_worker_once(self):
        """B1281: the worker hears why no request went out, and a commit in the notice's own turn asks as usual."""
        rows = self.file.read_bytes()
        for agent in ('claude', 'codex', 'antigravity'):
            with self.subTest(agent=agent):
                Path(self.worker['transcript']).unlink(missing_ok=True)
                self.file.write_bytes(rows)
                self.send.reset_mock()
                self.worker['agent'] = agent
                self.finished_turn('I fixed it.\n\nNeeds you: no', self.HASH, dirty=True)
                for _ in range(5):
                    self.observe()
                self.assertEqual(self.requests(), [])
                notice, = self.notices()
                self.assertIn('reviewer tab %12: the work folder had uncommitted changes', notice)
                self.assertEqual(review_links._relay_source(notice), 'tether')
                counts = [(row.get('counts'), row.get('cap_reset')) for row in self.rows() if row.get('cap')]
                self.turn_source = lambda entry: 'tether'
                # The notice's own turn, and later turns on this commit, bring no second notice.
                for reply in ('Those changes are not mine.', 'Still not mine.\n\nNeeds you: no'):
                    self.finished_turn(reply, self.HASH, dirty=True)
                    for _ in range(5):
                        self.observe()
                self.assertEqual(len(self.notices()), 1)
                self.assertEqual([(row.get('counts'), row.get('cap_reset')) for row in self.rows() if row.get('cap')],
                                 counts)
                self.finished_turn('Committed.\n\nNeeds you: no', self.NEXT)
                self.assertEqual(len(self.requests()), 1)
                self.assertIn(f'Commit under review: {self.NEXT}', self.requests()[0])
                self.assertNotIn('uncommitted', self.links()[0])
                self.finish_review(FINDINGS)
                # A new commit under review is a new state.
                self.finished_turn('I fixed the findings.\n\nNeeds you: no', self.NEXT, dirty=True)
                for _ in range(3):
                    self.observe()
                self.assertEqual((len(self.notices()), len(self.requests())), (2, 1))
                self.turn_source = None

    def test_unplaced_commit_tells_the_worker_once_and_a_named_hash_asks(self):
        """B978: the gate could not tell which commit the turn made. The turn does not end in silence or in an alert
        to the user, and the hash in the worker's reply starts the review."""
        rows, bind = self.file.read_bytes(), self.bind

        def held_turn(reply):
            def held_bind(commit, *, dirty=False):
                bind(commit, dirty=dirty)
                self.scope = lambda entry: review_links.ScopeUnconfirmed('gate row', reason='unplaced')
            with patch.object(self, 'bind', held_bind):
                self.finished_turn(reply, self.NEXT)

        for approved in (False, True):
            with self.subTest(approved=approved):
                self.file.write_bytes(rows)
                self.send.reset_mock()
                self.turn_source = None
                if approved:
                    self.finished_turn('Committed the work.\n\nNeeds you: no', self.HASH)
                    self.finish_review(f'APPROVED {self.HASH}')
                    self.send.reset_mock()
                held_turn('Committed.\n\nNeeds you: no')
                for _ in range(4):
                    self.observe()
                self.assertEqual(self.requests(), [])
                notice, = self.notices()
                self.assertIn('could not tell which commit', notice)
                self.assertEqual(review_links._relay_source(notice), 'tether')
                self.assertFalse([row for row in self.rows() if row.get('cap') and row.get('unreadable')])
                self.assertNotIn('scope_retry_at', self.links()[0])

                # A reply with no hash brings no second notice, and no request for another folder.
                self.turn_source = lambda entry: 'tether'
                held_turn('Nothing to review.\n\nNeeds you: no')
                for _ in range(4):
                    self.observe()
                self.assertEqual((len(self.notices()), self.requests()), (1, []))

                # The hash places the commit in the gate log. The next read selects its worktree.
                found = {'commit': self.NEXT, 'folder': '/work/my tree', 'dirty': False,
                         'git_dir': self.git_directory('/work/my tree'), 'repo': None}

                def place(session, target):
                    self.assertEqual((session, target), (server.helper_tabs._thread(self.worker), found))
                    bind(self.NEXT)
                with (patch.object(review_links, '_named_scope', return_value=found),
                      patch.object(review_links.commit_gate, 'place_commit', side_effect=place) as place_commit):
                    held_turn(f'It is {self.NEXT}.\n\nNeeds you: no')
                    for _ in range(4):
                        self.observe()
                place_commit.assert_called_once()
                request, = self.requests()
                self.assertIn(f'Commit under review: {self.NEXT}', request)
                self.assertEqual(len(self.notices()), 1)

    def test_named_hash_that_finds_no_commit_tells_the_worker_what_to_do_once(self):
        """B1895: the commit is in another repository, so the hash alone cannot place it. The worker hears that once
        for each command, never a request for another folder and never silence."""
        attempt = 'gate row'

        def unplaced(entry):
            return review_links.ScopeUnconfirmed(attempt, reason='unplaced')

        def turn(reply):
            self.unseen_turn(reply, self.NEXT, scope=unplaced)
            return len(self.notices())

        rows = self.file.read_bytes()
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                attempt = 'gate row'
                Path(self.worker['transcript']).write_text('')
                self.file.write_bytes(rows)
                self.send.reset_mock()
                self.worker['agent'] = agent
                self.observe()
                self.assertEqual(turn(f'Committed {self.NEXT}.\n\nNeeds you: no'), 1)  # the first notice comes first
                self.assertEqual(turn('Nothing to review.\n\nNeeds you: no'), 1)
                self.assertEqual(turn(f'It is {self.NEXT}.\n\nNeeds you: no'), 2)
                notice = self.notices()[1]
                self.assertIn('git -C /full/path commit --amend --no-edit', notice)
                self.assertEqual(review_links._relay_source(notice), 'tether')
                self.assertEqual(turn(f'It is {self.NEXT}, as I said.\n\nNeeds you: no'), 2)
                attempt = 'next gate row'
                self.assertEqual(turn('Committed.\n\nNeeds you: no'), 3)
                self.assertIn('could not tell which commit', self.notices()[2])
                self.assertEqual(turn(f'It is {self.NEXT} or {self.HASH}.\n\nNeeds you: no'), 4)
                self.assertIn('--amend', self.notices()[3])
                self.assertEqual(self.requests(), [])

    def unseen_turn(self, reply, commit, *, prompt='Work on it.', scope=None, passes=4):
        """B1896: a whole turn between two polls. No poll sees the worker Working; only its transcript shows the turn."""
        self.turn_source = server.review_turn_source
        self.turn_reply = server.review_worker_reply
        self.wake_open = server.review_wake_open
        self.bind(commit)
        if scope is not None:
            self.scope = scope
        stamp = datetime.now(timezone.utc).isoformat()
        if self.worker['agent'] == 'claude':
            records = [claude('user', prompt), claude_final(reply), CLAUDE_DONE]
        else:
            records = [{'type': 'event_msg', 'payload': {'type': 'task_started'}}, codex('user', prompt),
                       codex('assistant', reply, phase='final_answer'),
                       {'type': 'event_msg', 'payload': {'type': 'task_complete'}}]
        write_records(Path(self.worker['transcript']), [dict(record, timestamp=stamp) for record in records], 'a')
        self.reply.return_value = reply
        for _ in range(passes):
            self.observe(**{'%13': 'Idle'})

    def test_commit_in_a_turn_between_two_polls_asks_once(self):
        rows = self.file.read_bytes()
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                Path(self.worker['transcript']).write_text('')
                self.file.write_bytes(rows)
                self.send.reset_mock()
                self.worker['agent'] = agent
                self.observe()
                self.unseen_turn('Committed.\n\nNeeds you: no', self.HASH)
                request, = self.requests()
                self.assertIn(f'Commit under review: {self.HASH}', request)
                # The findings' own turn can be as short.
                self.finish_review(FINDINGS)
                self.unseen_turn('Fixed.\n\nNeeds you: no', self.NEXT)
                self.assertEqual(len(self.requests()), 2)
                self.assertIn(f'Commit under review: {self.NEXT}', self.requests()[1])

    def test_unplaced_commit_in_a_turn_between_two_polls_tells_the_worker_once(self):
        self.worker['agent'] = 'claude'

        def unplaced(entry):
            return review_links.ScopeUnconfirmed('gate row', reason='unplaced')
        self.observe()
        self.unseen_turn('Committed.\n\nNeeds you: no', self.NEXT, scope=unplaced)
        notice, = self.notices()
        self.assertIn('could not tell which commit', notice)
        # The reply to the notice can be as short. It names no commit.
        self.unseen_turn('Nothing to review.\n\nNeeds you: no', self.NEXT, prompt=notice, scope=unplaced)
        self.assertEqual((len(self.notices()), self.requests()), (1, []))

    def test_turn_between_two_polls_without_new_work_asks_nothing(self):
        self.worker['agent'] = 'claude'
        self.observe()
        self.unseen_turn('Committed.\n\nNeeds you: no', self.HASH)
        self.finish_review(FINDINGS)
        self.send.reset_mock()
        self.unseen_turn('Which one?\n\nNeeds you: yes', self.NEXT)
        self.assertEqual(self.requests(), [])
        with patch.object(review_links, 'prompt_source', return_value='watch'):
            self.unseen_turn('Nothing new.\n\nNeeds you: no', self.NEXT)
        self.assertEqual(self.requests(), [])
        self.unseen_turn('Done.\n\nNeeds you: no', self.NEXT)
        self.assertEqual(len(self.requests()), 1)
        self.finish_review(f'APPROVED {self.NEXT}')
        self.unseen_turn('Pushed.\n\nNeeds you: no', self.NEXT)
        self.assertEqual(len(self.requests()), 1)

    def wake_turn(self, kind='watch', *, early=False, open_polls=0, reply='Nothing new.\n\nNeeds you: no'):
        """B1897: a Tether wake turn after the worker's last turn. open_polls: the polls that see it Working.
        early: one more poll sees Working before the transcript holds the wake (live: 0.4 to 1.6 s)."""
        message = claude if self.worker['agent'] == 'claude' else codex
        path = Path(self.worker['transcript'])

        def add(record):
            write_records(path, [dict(record, uuid=str(uuid4()), timestamp=datetime.now(timezone.utc).isoformat())], 'a')
        if early:
            self.observe(**{'%13': 'Working'})
        with injected_prompts.track_send(self.worker, '[Tether] A wake.', kind) as delivery:
            add(message('user', delivery))
        for _ in range(open_polls):
            self.assertTrue(server.review_wake_open(self.worker))
            self.observe(**{'%13': 'Working'})
            self.assertEqual(self.requests(), [])
        self.reply.return_value = reply
        add(message('assistant', reply))
        self.assertEqual(server.review_turn_source(self.worker)[0], kind)
        for _ in range(5):
            self.observe(**{'%13': 'Idle'})

    def test_commit_turn_and_a_wake_between_two_polls_ask_once(self):
        """B1897: the wake is the last turn in the transcript, but the commit turn before it still needs a review."""
        rows = self.file.read_bytes()
        cases = [('codex', 'watch'), *(('claude', kind) for kind in injected_prompts.WAKE_KINDS)]
        for (agent, kind), early, open_polls, first in product(cases, (False, True), (0, 1, 3), (False, True)):
            with self.subTest(agent=agent, kind=kind, early=early, open_polls=open_polls, first=first):
                Path(self.worker['transcript']).write_text('')
                self.file.write_bytes(rows)
                self.send.reset_mock()
                self.worker.update(agent=agent, registry='session-registry')
                if first:  # the first turn of a tab that its reviewer opened
                    self.file.write_text(json.dumps([{**row, 'initial_turn': True} if not row.get('cap') else row
                                                     for row in self.rows()]))
                else:
                    self.observe(**{'%13': 'Idle'})
                self.unseen_turn('Committed.\n\nNeeds you: no', self.NEXT, passes=0)
                self.wake_turn(kind, early=early, open_polls=open_polls)
                request, = self.requests()
                self.assertIn(f'Commit under review: {self.NEXT}', request)
                # A later wake brings no second request, also not after the answer.
                self.wake_turn(kind, early=early)
                self.assertEqual(len(self.requests()), 1)
                self.finish_review(f'APPROVED {self.NEXT}')
                self.wake_turn(kind, early=early)
                self.assertEqual(len(self.requests()), 1)

    def test_wake_between_two_polls_without_new_work_asks_nothing(self):
        for agent, early, open_polls in product(('claude', 'codex'), (False, True), (0, 1)):
            with self.subTest(agent=agent, early=early, open_polls=open_polls):
                self.setUp()
                self.worker['agent'] = agent
                self.observe(**{'%13': 'Idle'})
                self.unseen_turn('Committed.\n\nNeeds you: no', self.HASH)
                self.finish_review(f'APPROVED {self.HASH}')
                self.send.reset_mock()
                # A turn with no new commit, then a wake.
                self.unseen_turn('Explained.\n\nNeeds you: no', self.HASH, passes=0)
                self.wake_turn(early=early, open_polls=open_polls)
                self.assertEqual(self.requests(), [])
                # A wake alone does not judge a commit that no turn made.
                self.bind(self.NEXT)
                self.wake_turn(early=early, open_polls=open_polls)
                self.assertEqual(self.requests(), [])
                self.assertFalse(self.links()[0]['seen_working'])
                # The next turn with a new commit still asks.
                self.unseen_turn('Committed more.\n\nNeeds you: no', self.NEXT)
                self.assertEqual(len(self.requests()), 1)

    def test_wake_after_a_granted_turn_between_two_polls_keeps_the_grant_usable(self):
        """B1897: the turn after a grant asks once. A turn from before the grant does not."""
        for agent, early, open_polls, granted in product(('claude', 'codex'), (False, True), (0, 1), (True, False)):
            with self.subTest(agent=agent, early=early, open_polls=open_polls, granted=granted):
                self.setUp()
                self.worker.update(agent=agent, registry='session-registry')
                self.observe(**{'%13': 'Idle'})
                self.unseen_turn('Committed.\n\nNeeds you: no', self.HASH)
                self.finish_review(f'APPROVED {self.HASH}')
                self.send.reset_mock()
                sent = time.time() + (0 if granted else 30)
                rows = self.rows()
                cap = next((row for row in rows if row.get('cap')), None)
                if cap is None:
                    cap = dict(cap=True, worker='%13', worker_thread=rows[0]['worker_thread'], name='Fix the bug',
                               counts={f'%12:{THREAD}': {'rounds': 5}})
                    rows.append(cap)
                cap.update(limit=7, grant_rounds=5, mak_grants=1, feedback_turn={'phase': 'pending', 'sent_at': sent},
                           review_prompts=[['review-grant', sent]])
                self.file.write_text(json.dumps(rows))
                self.unseen_turn('Committed.\n\nNeeds you: no', self.NEXT, passes=0)
                self.wake_turn(early=early, open_polls=open_polls)
                cap = next(row for row in self.rows() if row.get('cap'))
                if granted:
                    request, = self.requests()
                    self.assertIn(f'Commit under review: {self.NEXT}', request)
                    self.assertNotIn('feedback_turn', cap)
                    self.assertNotIn('review_prompts', cap)
                else:
                    self.assertEqual(self.requests(), [])
                    self.assertEqual(cap['review_prompts'], [['review-grant', sent]])

    def test_wake_seen_working_while_the_worker_reviews_another_tab_keeps_its_commit_turn(self):
        """B1897: such a Working poll sets no 'seen_working', so the normal rules do not judge the turn before the wake."""
        for agent, commit in product(('claude', 'codex'), (self.NEXT, self.HASH)):
            with self.subTest(agent=agent, commit=commit):
                self.setUp()
                self.worker.update(agent=agent, registry='session-registry')
                self.observe(**{'%13': 'Idle'})
                self.unseen_turn('Committed.\n\nNeeds you: no', self.HASH)
                self.finish_review(f'APPROVED {self.HASH}')
                self.send.reset_mock()
                self.unseen_turn('Committed.\n\nNeeds you: no', commit, passes=0)
                rows = self.rows()
                other = dict(next(row for row in rows if not row.get('cap')), worker='%14', worker_thread='other-thread',
                             reviewer='%13', reviewer_thread=WORKER_THREAD, awaiting=True, request_id='0123abcd')
                self.file.write_text(json.dumps([*rows, other]))
                self.observe(**{'%13': 'Working'})
                link = next(row for row in self.rows() if row.get('worker') == '%13' and not row.get('cap'))
                self.assertTrue(link['turn_polled'])
                self.assertFalse(link['seen_working'])
                self.file.write_text(json.dumps([row for row in self.rows() if row.get('worker') == '%13']))
                self.wake_turn()
                self.assertEqual(len(self.requests()), int(commit == self.NEXT))

    def test_a_poll_that_saw_the_turn_or_an_old_link_is_not_judged_twice(self):
        self.worker['agent'] = 'claude'
        # A link from before B1896 has no baseline. The turn that its transcript ends with is not new.
        rows = self.rows()
        rows[0].pop('turn_at', None)
        self.file.write_text(json.dumps(rows))
        self.unseen_turn('Committed.\n\nNeeds you: no', self.HASH)
        self.assertEqual(self.requests(), [])
        self.observe(**{'%13': 'Working'})
        self.unseen_turn('Which one?\n\nNeeds you: yes', self.NEXT)
        self.assertEqual(self.requests(), [])
        self.assertFalse(self.links()[0]['seen_working'])
        # An idle worker with an unchanged transcript costs no read and no store write.
        stored = self.file.stat().st_mtime_ns
        self.turn_source = Mock(wraps=server.review_turn_source)
        self.observe()
        self.observe()
        self.turn_source.assert_not_called()
        self.assertEqual(self.file.stat().st_mtime_ns, stored)

    def test_working_without_a_reply_does_not_hide_the_next_short_turn(self):
        stored = self.rows()
        stored[0]['done_base'] = self.HASH
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                Path(self.worker['transcript']).write_text('')
                self.file.write_text(json.dumps(stored))
                self.send.reset_mock()
                self.worker['agent'] = agent
                self.unseen_turn('Nothing new.\n\nNeeds you: no', self.HASH)
                # For example /compact: Working, then Idle with no new reply in the transcript.
                self.observe(**{'%13': 'Working'})
                for _ in range(3):
                    self.observe(**{'%13': 'Idle'})
                self.assertEqual(self.requests(), [])
                self.assertFalse(self.links()[0]['seen_working'])
                self.unseen_turn('Committed.\n\nNeeds you: no', self.NEXT)
                request, = self.requests()
                self.assertIn(f'Commit under review: {self.NEXT}', request)

    def test_unplaced_commit_from_a_hold_is_judged_once_after_resume(self):
        self.assertTrue(review_links.hold('%13', '%12'))
        self.finished_turn('Committed.\n\nNeeds you: no', self.NEXT)
        self.scope = lambda entry: review_links.ScopeUnconfirmed('gate row', reason='unplaced')
        self.assertTrue(self.links()[0]['held_work'])
        self.assertTrue(review_links.resume('%13', '%12'))
        with patch.object(review_links, '_named_scope', return_value=None) as named:
            for _ in range(6):
                self.observe()
        named.assert_called_once()
        self.assertEqual((len(self.notices()), self.requests()), (1, []))

    def test_no_uncommitted_notice_when_the_worker_waits_or_git_is_unreadable(self):
        rows = self.file.read_bytes()
        for reply, dirty in (('Which one?\n\nNeeds you: yes', True), ('Done.\n\nNeeds you: no', None),
                             ('Done.\n\nNeeds you: no', False)):
            with self.subTest(reply=reply, dirty=dirty):
                self.file.write_bytes(rows)
                self.send.reset_mock()
                self.finished_turn(reply, self.HASH, dirty=dirty)
                for _ in range(3):
                    self.observe()
                self.assertEqual(self.notices(), [])

    def test_no_uncommitted_notice_for_a_turn_that_changed_nothing(self):
        marks = {'now': 'before'}
        self.turn_mark = lambda entry: marks['now']
        self.bind(self.HASH, dirty=True)
        self.observe()  # idle: the folder is read before the turn
        self.finished_turn('I read the code.\n\nNeeds you: no', self.HASH, dirty=True)
        for _ in range(3):
            self.observe()
        self.assertEqual(self.notices(), [])
        # The work of a turn that asked Mak counts for the done turn after it.
        self.bind(self.HASH, dirty=True)
        self.observe(**{'%13': 'Working'})
        marks['now'] = 'after'
        self.finished_turn('Is this right?\n\nNeeds you: yes', self.HASH, dirty=True)
        self.observe()
        self.assertEqual(self.notices(), [])
        self.finished_turn('Good.\n\nNeeds you: no', self.HASH, dirty=True)
        for _ in range(3):
            self.observe()
        self.assertEqual(len(self.notices()), 1)

    def test_edit_before_the_first_working_poll_brings_the_uncommitted_notice(self):
        """The folder is read once, while the worker is idle, so a fast first edit is not taken as the start state."""
        self.turn_mark = Mock(return_value='clean')
        self.bind(self.HASH)
        for _ in range(4):
            self.observe()
        self.turn_mark.assert_called_once()
        self.turn_mark.return_value = 'edited'  # before any poll sees Working
        for _ in range(2):
            self.finished_turn('Tests pass.\n\nNeeds you: no', self.HASH, dirty=True)
            for _ in range(3):
                self.observe()
            self.assertEqual(len(self.notices()), 1)

    def test_uncommitted_check_reads_the_folder_that_the_turn_is_judged_in(self):
        """After an approval in another worktree, both readings use that worktree, not the tab's own folder."""
        marks = {'/work/my tree': 'clean', None: 'the tab folder'}
        self.turn_mark = Mock(side_effect=lambda entry: marks[entry.get('review_folder')])
        for agent in ('claude', 'codex', 'antigravity'):
            for field in ('follow_up_folder', 'approved_state'):
                with self.subTest(agent=agent, field=field):
                    self.worker['agent'] = agent
                    link = {'seen_working': False, field: '/work/my tree', 'approved_turn': True}
                    if field == 'approved_state':
                        link[field] = {'folder': '/work/my tree', 'commit': self.HASH}
                    review_links._mark_before_turn(link, self.worker, self.status, self.turn_mark)
                    self.assertEqual(link['turn_mark'], 'clean')
        self.bind(self.HASH, dirty=True)
        self.finished_turn('Done.\n\nNeeds you: no', self.HASH, dirty=True)
        self.assertEqual(self.turn_mark.call_args.args[0]['review_folder'], '/work/my tree')

    def test_turn_mark_names_the_checkout_and_its_state(self):
        with tempfile.TemporaryDirectory() as root:
            for name in ('main', 'wt'):
                folder = Path(root, name)
                (folder / 'sub').mkdir(parents=True)
                (folder / 'file').write_text('one')
                for args in (['init', '-q'], ['add', '.'], ['-c', 'user.name=t', '-c', 'user.email=t@t', '-c',
                             'core.hooksPath=/dev/null', 'commit', '-qm', 'one', '--date', '2026-01-01T00:00:00Z']):
                    subprocess.run(['git', *args], cwd=folder, check=True, capture_output=True,
                                   env={**os.environ, 'GIT_COMMITTER_DATE': '2026-01-01T00:00:00Z'})
            def mark(folder):
                return server.review_turn_mark({'agent': 'antigravity', 'cwd': root, 'review_folder': f'{root}/{folder}'})
            clean = mark('wt')
            self.assertEqual(clean, mark('wt/sub'))
            self.assertNotEqual(clean, mark('main'))  # the same commit and state in another checkout
            Path(root, 'wt', 'file').write_text('two')
            self.assertNotEqual(clean, mark('wt'))
            self.assertIsNone(server.review_turn_mark({'agent': 'antigravity', 'review_folder': root}))

    def test_uncommitted_notice_answered_between_two_polls_is_a_full_turn(self):
        """No poll sees Working: the delivery mark is cleared, a commit asks, and Mak's next prompt resets the rounds."""
        rows = self.file.read_bytes()
        for agent, timed, commits in (('claude', True, True), ('codex', True, False), ('antigravity', False, True),
                                      ('antigravity', False, False)):
            with self.subTest(agent=agent, timed=timed, commits=commits):
                Path(self.worker['transcript']).unlink(missing_ok=True)
                self.file.write_bytes(rows)
                self.send.reset_mock()
                self.worker['agent'] = agent
                self.turn_source = None
                self.finished_turn('I fixed it.\n\nNeeds you: no', self.HASH, dirty=True)
                self.observe()
                self.assertEqual(len(self.notices()), 1)
                cap = next(row for row in self.rows() if row.get('cap'))
                sent_at = cap['feedback_turn']['sent_at']
                self.assertEqual(cap['feedback_turn']['phase'], 'pending')
                self.turn_source = lambda entry: ('tether', sent_at + .1 if timed else None, sent_at + .5)
                self.bind(self.NEXT if commits else self.HASH, dirty=not commits)
                self.reply.return_value = 'Done.\n\nNeeds you: no'
                for _ in range(3):
                    self.observe()
                self.assertNotIn('feedback_turn', next(row for row in self.rows() if row.get('cap')))
                self.assertEqual((len(self.requests()), len(self.notices())), (int(commits), 1))
                if commits:
                    continue
                saved = self.rows()
                cap = next(row for row in saved if row.get('cap'))
                cap['counts'] = {review_links._reviewer_key(self.links()[0]): {'rounds': 2}}
                self.file.write_text(json.dumps(saved))
                self.observe(**{'%13': 'Working'})
                now = self.clock.return_value
                self.turn_source = lambda entry: ('user', now if timed else None, now + 1)
                self.observe(**{'%13': 'Idle'})
                self.assertFalse(next(row for row in self.rows() if row.get('cap')).get('counts'))

    def test_antigravity_notice_turn_between_two_polls_with_real_records(self):
        """Antigravity records have only created_at, in whole seconds, and the real reader decides (review round 2)."""
        rows, path = self.file.read_bytes(), Path(self.worker['transcript'])
        self.worker['agent'] = 'antigravity'

        def stamp(at):
            return datetime.fromtimestamp(int(at), timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

        def turn(step, text, reply, at):
            return [dict(step_index=step, source='USER_EXPLICIT', type='USER_INPUT', status='DONE', created_at=stamp(at),
                         content=f'<USER_REQUEST>{text}</USER_REQUEST>'),
                    dict(step_index=step + 1, source='MODEL', type='PLANNER_RESPONSE', status='DONE',
                         created_at=stamp(at + 2), content=reply)]

        def cap():
            return next(row for row in self.rows() if row.get('cap'))

        for commits in (True, False):
            with self.subTest(commits=commits):
                path.unlink(missing_ok=True)
                self.file.write_bytes(rows)
                self.send.reset_mock()
                self.turn_source = None
                self.finished_turn('I fixed it.\n\nNeeds you: no', self.HASH, dirty=True)
                self.observe()
                notice, = self.notices()
                sent_at = cap()['feedback_turn']['sent_at']
                self.turn_source = server.review_turn_source
                # An earlier Tether prompt is still the latest turn: the notice has not run yet.
                write_records(path, turn(1, notice, 'Done.\n\nNeeds you: no', sent_at - 60))
                self.observe()
                self.assertEqual(cap()['feedback_turn']['phase'], 'pending')
                write_records(path, turn(3, notice, 'Done.\n\nNeeds you: no', sent_at), 'a')
                self.assertEqual(server.review_turn_source(self.worker), ('tether', int(sent_at) + 1, None))
                self.bind(self.NEXT if commits else self.HASH, dirty=not commits)
                self.reply.return_value = 'Done.\n\nNeeds you: no'
                for _ in range(3):
                    self.observe()
                self.assertNotIn('feedback_turn', cap())
                self.assertEqual((len(self.requests()), len(self.notices())), (int(commits), 1))
                if commits:
                    continue
                saved = self.rows()
                row = next(row for row in saved if row.get('cap'))
                row['counts'] = {review_links._reviewer_key(self.links()[0]): {'rounds': 2}}
                self.file.write_text(json.dumps(saved))
                self.observe(**{'%13': 'Working'})
                write_records(path, turn(5, 'Fix the other bug.', 'Which one?\n\nNeeds you: yes', sent_at + 30), 'a')
                self.assertEqual(server.review_turn_source(self.worker), ('user', None, None))
                self.observe(**{'%13': 'Idle'})
                self.assertFalse(cap().get('counts'))

    def test_uncommitted_notice_rechecks_the_other_reviewers_under_the_store_lock(self):
        other = dict(id='%14', agent='claude', thread=str(uuid4()), writable=True)
        self.entries.append(other)
        self.states['%14'] = 'Idle'
        self.add(reviewer='%14', reviewer_thread=other['thread'], reset=False)
        self.finished_turn('Done.\n\nNeeds you: no', self.HASH, dirty=True)
        with patch.object(review_links, '_worker_told', return_value=False):  # both read before either was told
            for _ in range(5):
                self.observe()
        self.assertEqual(len(self.notices()), 1)

    def test_no_uncommitted_notice_for_a_held_stopped_or_restarted_worker(self):
        rows = self.file.read_bytes()
        for change in ('held', 'stopped', 'working'):
            with self.subTest(change=change):
                self.file.write_bytes(rows)
                self.send.reset_mock()
                self.finished_turn('Done.\n\nNeeds you: no', self.HASH, dirty=True)
                self.assertEqual(self.links()[0]['uncommitted'], self.HASH)  # stored; the next tick would send
                if change == 'working':
                    self.observe(**{'%13': 'Working'})
                    self.assertNotIn('uncommitted', self.links()[0])
                else:
                    (review_links.hold if change == 'held' else review_links.remove)('%13')
                for _ in range(3):
                    self.observe()
                self.assertEqual(self.notices(), [])
                self.states['%13'] = 'Idle'

    def test_turn_that_starts_before_the_uncommitted_notice_does_not_lose_it(self):
        self.turn_mark = Mock(return_value='clean')
        self.bind(self.HASH)
        self.observe()
        self.turn_mark.return_value = 'edited'
        self.finished_turn('Done.\n\nNeeds you: no', self.HASH, dirty=True)
        self.assertEqual(self.links()[0]['uncommitted'], self.HASH)
        self.observe(**{'%13': 'Working'})  # the next prompt starts first, and its turn changes nothing
        self.assertEqual(self.notices(), [])
        self.finished_turn('I read the code.\n\nNeeds you: no', self.HASH, dirty=True)
        for _ in range(3):
            self.observe()
        self.assertEqual(len(self.notices()), 1)
        self.finished_turn('I read more.\n\nNeeds you: no', self.HASH, dirty=True)
        for _ in range(3):
            self.observe()
        self.assertEqual(len(self.notices()), 1)

    def test_two_reviewers_bring_one_uncommitted_notice(self):
        other = dict(id='%14', agent='claude', thread=str(uuid4()), writable=True)
        self.entries.append(other)
        self.states['%14'] = 'Idle'
        self.add(reviewer='%14', reviewer_thread=other['thread'], reset=False)
        self.finished_turn('Done.\n\nNeeds you: no', self.HASH, dirty=True)
        for _ in range(5):
            self.observe()
        self.assertEqual(len(self.notices()), 1)
        self.assertTrue(all('uncommitted' not in link for link in self.links()))

    def test_refused_uncommitted_notice_is_sent_later(self):
        self.finished_turn('Done.\n\nNeeds you: no', self.HASH, dirty=True)
        self.request_send = Mock(return_value=False)  # an unsent draft in the worker's box
        self.observe()
        self.assertEqual(self.notices(), [])
        self.assertNotIn('uncommitted_sent', self.links()[0])
        self.request_send = None
        for _ in range(3):
            self.observe()
        self.assertEqual(len(self.notices()), 1)

    def test_store_accepts_only_full_hashes_for_commits(self):
        link = {'worker': '%13', 'reviewer': '%12'}
        for field in ('done_base', 'uncommitted', 'uncommitted_sent'):
            self.assertEqual(review_links._sanitize({**link, field: self.HASH})[field], self.HASH)
            for bad in (self.HASH[:12], self.HASH + '\n', 'HEAD', '', None, 1):
                self.assertNotIn(field, review_links._sanitize({**link, field: bad}), (field, bad))
        self.add(done_base=self.HASH[:12])
        self.assertNotIn('done_base', self.links()[-1])
        cap = {'cap': True, 'worker': '%13', 'worker_thread': WORKER_THREAD, 'name': 'x', 'reviewer_lost': {
            'reviewer': '%12', 'reason': review_links.IDLE_REASON, 'at': 1.0, 'quiet': True, 'done_base': 'HEAD'}}
        self.assertNotIn('done_base', review_links._sanitize(cap)['reviewer_lost'])

    def test_review_it_link_asks_only_for_a_commit_newer_than_its_start(self):
        rows = self.file.read_bytes()
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                self.file.write_bytes(rows)
                self.send.reset_mock()
                self.worker['agent'] = agent
                link, = self.links()
                self.file.write_text(json.dumps([dict(link, done_base=self.HASH)]))  # as delegate.start saves it
                self.finished_turn('I read the code. No change was needed.\n\nNeeds you: no', self.HASH)
                self.send.assert_not_called()
                self.finished_turn('Committed the fix.\n\nNeeds you: no', self.NEXT)
                self.assertEqual(len(self.requests()), 1)
                self.assertIn(f'Commit under review: {self.NEXT}', self.requests()[0])
        review_links.add(worker='%91', reviewer='%92', reviewer_thread=None, name='New tab', agent='claude',
                         source=True, done_base=self.HASH)
        self.assertEqual(next(row for row in self.links() if row['worker'] == '%91')['done_base'], self.HASH)

    def test_reply_to_open_findings_reaches_the_reviewer_without_a_new_commit(self):
        """A worker that disputes a finding and changes no code still reports done: the reviewer must see the reply,
        or the commit never gets an approval."""
        rows = self.file.read_bytes()
        dispute = 'Finding 1 is wrong: the lock is released in the finally block.'
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                self.file.write_bytes(rows)
                self.send.reset_mock()
                self.worker['agent'] = agent
                self.finished_turn('Committed the work.\n\nNeeds you: no', self.HASH)
                self.finish_review(FINDINGS)
                self.finished_turn('Should I rewrite the lock?\n\nNeeds you: yes', self.HASH)  # not done: nothing
                self.finished_turn(f'{dispute}\n\nNeeds you: no', self.HASH, dirty=True)  # not clean: nothing
                self.assertEqual(len(self.requests()), 1)
                self.finished_turn(f'{dispute}\n\nNeeds you: no', self.HASH)
                self.assertEqual(len(self.requests()), 2)
                self.assertIn(f'Commit under review: {self.HASH}', self.requests()[1])
                self.assertIn(dispute, self.requests()[1])
                # The reviewer judges the dispute; the usual rule would let it defer, and no verdict would come.
                self.assertIn(review_links.ANSWER_RULE, self.requests()[1])
                self.assertNotIn(review_links.DEFERRAL_RULE, self.requests()[1])
                self.assertNotIn(review_links.ANSWER_RULE, self.requests()[0])
                self.assertNotIn('findings_open', self.links()[0])
                self.finished_turn(f'{dispute}\n\nNeeds you: no', self.HASH)  # one answer, one request
                self.assertEqual(len(self.requests()), 2)
                self.finish_review(f'APPROVED {self.HASH}')
                self.assertEqual(self.links()[0]['approved_commit'], self.HASH)
                self.finished_turn('Approved. Nothing left.\n\nNeeds you: no', self.HASH)
                self.assertEqual(len(self.requests()), 2)

    def test_second_dispute_after_a_deferred_answer_asks_again_at_the_same_commit(self):
        """B1280: DEFERRED gives the findings no verdict. They stay open, and a disputed reply asks again."""
        rows = self.file.read_bytes()
        dispute = 'DISPUTED: finding 1 is wrong, the finally block releases the lock.\n\nNeeds you: no'
        for agent in ('claude', 'codex', 'antigravity'):
            with self.subTest(agent=agent):
                self.file.write_bytes(rows)
                self.send.reset_mock()
                self.worker['agent'] = agent
                self.finished_turn('Committed the work.\n\nNeeds you: no', self.HASH)
                self.finish_review('DEFERRED: not ready.')  # no findings yet, so there is nothing to dispute
                self.assertNotIn('DISPUTED', self.send.call_args.args[1])
                self.finished_turn(dispute, self.HASH)
                self.assertEqual(len(self.requests()), 1)
                self.finished_turn('Committed more.\n\nNeeds you: no', self.NEXT)
                self.finish_review(FINDINGS)
                self.finished_turn('Finding 1 is wrong.\n\nNeeds you: no', self.NEXT)
                self.assertEqual(len(self.requests()), 3)
                self.finish_review('DEFERRED: the fix is not ready.')
                notice = self.send.call_args.args[1]
                self.assertIn('start your final reply with DISPUTED', notice)
                self.assertTrue(notice.endswith(DEFERRAL_END))
                self.assertTrue(self.links()[0]['findings_open'])
                self.finished_turn('The fix waits for a test run.\n\nNeeds you: no', self.NEXT)  # no dispute
                self.finished_turn(dispute.replace('no', 'yes'), self.NEXT)  # waits for Mak
                self.assertEqual(len(self.requests()), 3)
                self.finished_turn(dispute, self.NEXT)
                self.assertEqual(len(self.requests()), 4)
                self.assertIn(review_links.ANSWER_RULE, self.requests()[3])
                self.assertIn('DISPUTED: finding 1 is wrong', self.requests()[3])
                self.finish_review(f'APPROVED {self.NEXT}')
                link, = self.links()
                self.assertEqual(link['approved_commit'], self.NEXT)
                self.assertNotIn('findings_open', link)

    def test_dispute_after_a_deferred_partial_fix_needs_a_clean_commit(self):
        self.finished_turn('Committed the work.\n\nNeeds you: no', self.HASH)
        self.finish_review(FINDINGS)
        self.finished_turn('Committed half of the fix.\n\nNeeds you: no', self.NEXT)
        self.finish_review('DEFERRED: half of the fix is missing.')
        self.assertEqual(self.links()[0]['deferred']['wait'], 'commit')
        dispute = '**DISPUTED**: the other half is not needed.\n\nNeeds you: no'
        self.finished_turn(dispute, self.NEXT, dirty=True)
        self.assertEqual(len(self.requests()), 2)
        self.finished_turn(dispute, self.NEXT)
        self.assertEqual(len(self.requests()), 3)
        self.assertIn(f'Commit under review: {self.NEXT}', self.requests()[2])

    def test_resent_answer_keeps_the_findings_open_after_a_deferral(self):
        self.finished_turn('Committed the work.\n\nNeeds you: no', self.HASH)
        self.finish_review(FINDINGS)
        self.finished_turn('Finding 1 is wrong.\n\nNeeds you: no', self.HASH)
        rows = self.rows()
        link = next(row for row in rows if row.get('reviewer') == '%12')
        review_links._queue_resend(link, link['request_id'], automatic=True)
        link['awaiting'] = False
        self.file.write_text(json.dumps(rows))
        self.observe()
        self.assertIn('Tether resends this request', self.requests()[-1])
        self.finish_review('DEFERRED: not ready.')
        self.assertTrue(self.links()[0]['findings_open'])

    def test_disputes_that_are_always_deferred_reach_the_round_limit(self):
        self.finished_turn('Committed the work.\n\nNeeds you: no', self.HASH)
        self.finish_review(FINDINGS)
        for count in range(review_links.MAX_ROUNDS + 1):
            self.assertEqual(self.links()[0]['rounds'], 1)
            self.finished_turn('DISPUTED: the finding is wrong.\n\nNeeds you: no', self.HASH)
            self.assertEqual(len(self.requests()), count + 2)
            self.finish_review('DEFERRED: no verdict.')
        self.assertEqual(self.links()[0]['rounds'], 2)

    def test_answer_to_findings_is_quoted_past_1500_characters(self):
        self.finished_turn('w' * 2000 + '\n\nNeeds you: no', self.HASH)
        self.assertNotIn('w' * 1501, self.requests()[0])
        self.finish_review(FINDINGS)
        self.finished_turn('w' * 13000 + '\n\nNeeds you: no', self.HASH)
        self.assertIn('w' * 12000 + '\n\n[Cut at 12000 characters. Full reply: ' + self.worker['transcript'],
                      self.requests()[1])

    def test_findings_fix_and_commit_send_one_request_per_reported_commit(self):
        rows = self.file.read_bytes()
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                self.file.write_bytes(rows)
                self.send.reset_mock()
                self.worker['agent'] = agent
                self.finished_turn('Committed the work.\n\nNeeds you: no', self.HASH)
                self.finish_review(FINDINGS)
                self.finished_turn('Still fixing.\n\nNeeds you: yes', self.HASH, dirty=True)
                self.finished_turn('Committed the fix.\n\nNeeds you: no', self.NEXT)
                self.finish_review(f'APPROVED {self.NEXT}')
                self.finished_turn('Nothing left to do.\n\nNeeds you: no', self.NEXT)
                self.assertEqual([text.split('Commit under review: ')[1][:40] for text in self.requests()],
                                 [self.HASH, self.NEXT])
                self.assertEqual(self.links()[0]['approved_commit'], self.NEXT)
                self.alert.assert_not_called()

    def test_commit_deferral_holds_across_turn_sources_and_background_edits(self):
        self.bind()
        self.work_mark = Mock(return_value='initial tree')
        self.request_review()
        self.finish_review(FINDINGS)
        self.turn_source = lambda entry: 'review-feedback'
        self.work_mark.return_value = 'edits from feedback'
        self.bind(mark='edits from feedback')
        self.request_through_resume()
        self.finish_review('DEFERRED: the work is still in progress.')
        self.send.assert_called_with(self.worker, '[Tether review] The reviewer tab (%12) deferred this review:\n\n'
                                     'DEFERRED: the work is still in progress.\n\nNo review round was counted. '
                                     'Tether asks the reviewer again after the next commit. '
                                     f'{review_links.DISPUTE_RULE}{DEFERRAL_END}', 'Idle')
        self.assertEqual(self.links()[0]['rounds'], 1)
        self.assertEqual(self.links()[0]['deferred']['wait'], 'commit')
        self.send.reset_mock()
        for source in ('review-feedback', 'background', 'user'):
            with self.subTest(source=source):
                self.turn_source = lambda entry: source
                self.bind(mark=f'edit during {source}')
                self.work_mark.return_value = f'edit during {source}'
                self.request_review()
                self.send.assert_not_called()
                self.assertFalse(self.links()[0]['seen_working'])
                self.assertNotIn('paused', self.links()[0])
        self.alert.assert_not_called()

    def test_commit_during_deferral_notice_turn_requests_review_and_clears_wait(self):
        self.bind()
        self.request_review()
        self.finish_review('DEFERRED: waiting for the commit.')
        self.assertIn('deferred', self.links()[0])
        self.send.reset_mock()
        self.turn_source = lambda entry: 'review-feedback'
        self.head = self.NEXT
        self.send.side_effect = DraftError('reviewer draft')
        self.request_review()
        self.assertIn('deferred', self.links()[0])
        self.send.reset_mock(side_effect=True)
        self.observe()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertIn(f'Commit under review: {self.NEXT}', self.send.call_args.args[1])
        self.assertNotIn('deferred', self.links()[0])

    def defer_between_polls(self, agent, wait):
        self.add()
        self.bind(mark='original tree')
        self.send.reset_mock(side_effect=True)
        self.states.update({'%13': 'Idle', '%12': 'Idle'})
        Path(self.worker['transcript']).write_text('')
        self.worker['agent'] = agent
        self.worker_reply = 'Before the notice.'
        self.reply.side_effect = lambda entry: self.worker_reply if entry is self.worker else self.anchored_reply or ''
        self.turn_source = lambda entry: 'review-feedback'
        self.request_review()
        if wait == 'change':
            self.finish_review(FINDINGS)
            self.request_through_resume()
        self.finish_review('DEFERRED: waiting for the work.')
        self.anchored_reply = None
        notice = self.send.call_args.args[1]
        self.assertEqual(self.links()[0]['deferred']['wait'], wait)
        self.notice_at = self.links()[0]['feedback_turn']['sent_at']
        self.send.reset_mock()
        self.folder = Mock(return_value='/work/my tree')
        self.commit = Mock(wraps=self.commit)
        self.scope = Mock(wraps=self.scope)
        self.turn_source = Mock(return_value='background')
        return notice

    def change_deferred_work(self, wait):
        if wait == 'commit':
            self.head = self.NEXT
        else:
            self.scope.return_value = dict(commit=self.HASH, dirty=True, mark='edited file', folder=self.folder.return_value)

    def assert_deferred_request(self, commit, folder='/work/my tree'):
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertIn(f'Commit under review: {commit} in {shlex.quote(folder)}', self.send.call_args.args[1])
        self.assertNotIn('deferred', self.links()[0])

    def test_idle_deferral_probes_the_current_worktree(self):
        old, new = '/work/my tree', '/work/another tree'
        for wait, head in product(('commit', 'change'), (self.HASH, self.NEXT)):
            with self.subTest(wait=wait, head=head):
                self.defer_between_polls('claude', wait)
                self.folder.return_value = new
                heads = {old: self.HASH, new: head}
                self.commit.side_effect = lambda entry: heads[entry.get('review_folder', new)]

                def scope(entry):
                    selected = entry.get('review_folder', new)
                    return dict(commit=heads[selected], dirty=False, mark='original tree', folder=selected)

                self.scope.side_effect = scope

                self.observe()

                self.assert_deferred_request(head, new)
                if wait == 'commit':
                    self.folder.assert_called_once_with(self.worker)
                    self.commit.assert_called_once_with(dict(self.worker, review_folder=new))
                    self.scope.assert_called_once_with(dict(self.worker, review_folder=new))
                else:
                    self.scope.assert_called_once_with(self.worker)

    def test_idle_deferral_probes_after_a_later_claude_or_codex_turn(self):
        for agent, wait in product(('claude', 'codex'), ('commit', 'change')):
            with self.subTest(agent=agent, wait=wait):
                notice = self.defer_between_polls(agent, wait)
                self.change_deferred_work(wait)
                self.turn_source = server.review_turn_source
                if agent == 'claude':
                    def timestamp(offset):
                        return datetime.fromtimestamp(self.notice_at + offset, timezone.utc).isoformat()

                    records = [claude('user', notice, timestamp=timestamp(1)),
                               claude('assistant', 'Changed the work.', timestamp=timestamp(2)),
                               dict(BACKGROUND, timestamp=timestamp(3)),
                               claude('assistant', 'Background task finished.', timestamp=timestamp(4))]
                    expected_source = 'background'
                else:
                    records = [codex('user', notice), codex('assistant', 'Changed the work.'),
                               codex('user', 'Check status.'), codex('assistant', 'Done.')]
                    expected_source = 'user'
                write_records(Path(self.worker['transcript']), records)
                self.assertEqual(self.turn_source(self.worker)[0], expected_source)
                self.assertEqual(self.links()[0]['feedback_turn']['phase'], 'pending')

                self.observe()
                self.observe()

                self.assert_deferred_request(self.NEXT if wait == 'commit' else self.HASH)

    def test_idle_antigravity_deferral_probes_with_repeated_reply_or_clipped_export(self):
        for wait, clipped in product(('commit', 'change'), (False, True)):
            with self.subTest(wait=wait, clipped=clipped):
                notice = self.defer_between_polls('antigravity', wait)
                self.change_deferred_work(wait)
                self.turn_source = server.review_turn_source
                records = [dict(type='USER_INPUT', step_index=1, content=f'<USER_REQUEST>{notice}</USER_REQUEST>')]
                if clipped:
                    records.append(dict(type='PLANNER_RESPONSE', step_index=2, content='x' * CLIPPED_REVIEW_OUTPUT))
                records.append(dict(type='AGENT_RESPONSE', step_index=3, content=self.worker_reply))
                write_records(Path(self.worker['transcript']), records)
                if clipped:
                    self.assertEqual(self.turn_source(self.worker)[0], 'unknown')

                self.observe()
                self.observe()

                self.assert_deferred_request(self.NEXT if wait == 'commit' else self.HASH)

    def test_idle_deferral_probes_when_the_turn_source_cannot_be_read(self):
        self.defer_between_polls('claude', 'commit')
        self.head = self.NEXT
        self.turn_source.side_effect = injected_prompts.ReceiptsUnreadable('Transcript unavailable')

        self.observe()

        self.assert_deferred_request(self.NEXT)

    def end_worker_turn_on(self, error):
        Path(self.worker['transcript']).write_text(
            json.dumps({'type': 'assistant', 'isApiErrorMessage': True, 'error': error}) + '\n')
        self.assertTrue(review_links._turn_ended_on_limit(self.worker))

    def test_idle_deferral_probe_requests_changed_work_after_a_limit_or_login_error(self):
        # The end of a deferral wait depends on the work state only, not on how the last turn ended.
        for wait, error in product(('commit', 'change'), ('rate_limit', 'authentication_failed')):
            with self.subTest(wait=wait, error=error):
                self.defer_between_polls('claude', wait)
                self.end_worker_turn_on(error)
                self.change_deferred_work(wait)

                self.observe()

                self.assert_deferred_request(self.NEXT if wait == 'commit' else self.HASH)

    def test_failed_turn_starts_no_request_but_the_probe_releases_changed_deferred_work(self):
        for wait, error in product(('commit', 'change'), ('rate_limit', 'authentication_failed')):
            with self.subTest(wait=wait, error=error):
                self.defer_between_polls('claude', wait)
                self.observe(**{'%13': 'Working'})
                self.assertTrue(self.links()[0]['seen_working'])
                self.end_worker_turn_on(error)
                self.change_deferred_work(wait)

                self.observe(**{'%13': 'Idle'})

                # The failed turn itself still starts no review.
                self.send.assert_not_called()
                self.assertFalse(self.links()[0]['seen_working'])
                self.assertIn('deferred', self.links()[0])

                self.observe()

                self.assert_deferred_request(self.NEXT if wait == 'commit' else self.HASH)

    def test_limit_or_login_error_with_unchanged_deferred_work_sends_no_request(self):
        for wait, working in product(('commit', 'change'), (False, True)):
            with self.subTest(wait=wait, working=working):
                self.defer_between_polls('claude', wait)
                if working:
                    self.observe(**{'%13': 'Working'})
                self.end_worker_turn_on('rate_limit')

                self.observe(**{'%13': 'Idle'})
                self.observe(elapsed=review_links.DEFER_PROBE_GAP)

                self.send.assert_not_called()
                self.assertEqual(self.links()[0]['deferred']['wait'], wait)

    def test_idle_deferral_probe_after_a_limit_error_still_respects_the_cap(self):
        self.defer_between_polls('claude', 'commit')
        rows = self.rows()
        self.set_counts(next(row for row in rows if row.get('cap')), '%12', rounds=review_links.MAX_ROUNDS)
        self.file.write_text(json.dumps(rows))
        self.end_worker_turn_on('rate_limit')
        self.head = self.NEXT

        self.observe()

        self.send.assert_not_called()

    def observe_working_during_deferral(self, wait):
        self.defer_between_polls('claude', wait)
        self.observe(**{'%13': 'Working'})
        self.assertTrue(self.links()[0]['seen_working'])
        rows = self.rows()
        cap = next(row for row in rows if row.get('cap'))
        self.set_counts(cap, '%12', rounds=1, stale_rounds=1)
        cap.update(cap_reset='previous reset', review_turn_at=self.notice_at, agent_prompt=self.notice_at,
                   parent_send_at=self.notice_at, parent_window_at=self.notice_at)
        cap.pop('restart', None)
        cap.update(restart={'counts': deepcopy(cap['counts']), 'paused': False},
                   review_prompts=[['review-summary', self.notice_at]])
        self.file.write_text(json.dumps(rows))
        self.turn_source.side_effect = injected_prompts.ReceiptsUnreadable('Transcript unavailable')

    def saved_review_cap(self):
        return json.dumps(next(row for row in self.rows() if row.get('cap')))

    def test_seen_working_deferral_requests_changed_work_with_unreadable_turn(self):
        for wait in ('commit', 'change'):
            with self.subTest(wait=wait):
                self.observe_working_during_deferral(wait)
                self.change_deferred_work(wait)
                cap = self.saved_review_cap()

                self.observe(**{'%13': 'Idle'})
                self.observe()
                self.observe()

                self.assert_deferred_request(self.NEXT if wait == 'commit' else self.HASH)
                self.scope.assert_called_once()
                if wait == 'commit':
                    self.folder.assert_called_once_with(self.worker)
                    self.commit.assert_called_once_with(dict(self.worker, review_folder='/work/my tree',
                                                             review_git_dir=self.git_dirs['/work/my tree']))
                self.assertFalse(self.links()[0]['seen_working'])
                self.assertEqual(self.saved_review_cap(), cap)

    def test_seen_working_deferral_keeps_unchanged_work_and_handles_recovered_turn(self):
        for wait in ('commit', 'change'):
            with self.subTest(wait=wait):
                self.observe_working_during_deferral(wait)
                cap = self.saved_review_cap()
                read = self.commit if wait == 'commit' else self.scope

                self.observe(elapsed=0, **{'%13': 'Idle'})
                self.observe(elapsed=9)

                read.assert_called_once()
                self.send.assert_not_called()
                self.assertTrue(self.links()[0]['seen_working'])
                self.assertEqual(self.saved_review_cap(), cap)

                self.turn_source.side_effect = None
                self.turn_source.return_value = ('review-feedback', self.notice_at + 1, self.notice_at + 2)
                self.observe(elapsed=0)

                self.send.assert_not_called()
                self.assertFalse(self.links()[0]['seen_working'])
                self.assertNotIn('restart', self.links()[0])
                self.assertNotIn('feedback_turn', self.links()[0])
                self.assertIn('deferred', self.links()[0])
                self.assertEqual(self.links()[0]['rounds'], 1)

    def test_unreadable_turn_only_releases_deferred_link_in_either_order(self):
        for deferred_first in (True, False):
            with self.subTest(deferred_first=deferred_first):
                review_links.close('%21')
                self.observe_working_during_deferral('commit')
                self.change_deferred_work('commit')
                other = dict(self.reviewer, id='%21')
                self.states[other['id']] = 'Idle'
                self.add(reviewer=other['id'], worker_thread=WORKER_THREAD, seen_working=True, reset=False)
                rows = self.rows()
                if not deferred_first:
                    self.file.write_text(json.dumps(rows[::-1]))
                links = {row['reviewer']: row for row in self.rows() if 'reviewer' in row}
                self.assertEqual(list(links), ['%12', '%21'] if deferred_first else ['%21', '%12'])
                cap = self.saved_review_cap()

                self.observe(entries=[*self.entries, other], **{'%13': 'Idle'})

                self.turn_source.assert_called_once_with(self.worker)
                self.send.assert_called_once()
                self.assertEqual(self.send.call_args.args[0], self.reviewer)
                self.assertIn(f'Commit under review: {self.NEXT}', self.send.call_args.args[1])
                self.assertEqual(next(row for row in self.rows() if row.get('reviewer') == '%21'), links['%21'])
                self.assertEqual(self.saved_review_cap(), cap)

    def test_deferral_probes_when_its_notice_was_queued_while_working(self):
        self.worker['agent'] = 'claude'
        self.bind()
        self.request_review()
        self.anchored_reply = 'DEFERRED: waiting for the commit.'
        self.observe(**{'%13': 'Working'})
        self.assertTrue(self.links()[0]['worker_busy_send'])
        self.assertEqual(self.links()[0]['deferred']['wait'], 'commit')
        self.send.reset_mock()
        self.head = self.NEXT
        self.folder = Mock(return_value='/work/my tree')
        self.turn_source = Mock(return_value='background')

        self.observe(**{'%13': 'Idle'})

        self.folder.assert_called_once_with(self.worker)
        self.assert_deferred_request(self.NEXT)

    def test_hold_does_not_record_a_queued_deferral_notice_as_work(self):
        self.worker['agent'] = 'claude'
        self.bind()
        self.request_review()
        self.assertTrue(review_links.hold('%13', '%12'))
        self.anchored_reply = 'DEFERRED: waiting for the commit.'
        self.observe(**{'%13': 'Working'})
        self.assertTrue(self.links()[0]['worker_busy_send'])
        self.assertIn('deferred', self.links()[0])

        self.observe(**{'%13': 'Idle'})

        self.assertNotIn('held_work', self.links()[0])

    def test_seen_working_deferral_probes_when_receipt_does_not_bind(self):
        self.defer_between_polls('claude', 'change')
        self.observe(**{'%13': 'Working'})
        self.change_deferred_work('change')
        self.turn_source.return_value = injected_prompts.UNKNOWN_RECEIPT

        self.observe(**{'%13': 'Idle'})

        self.scope.assert_called_once_with(self.worker)
        self.assert_deferred_request(self.HASH)

    def test_deferral_probes_when_an_approval_follow_up_cannot_request_review(self):
        for turn in ('no completion', 'unreadable approved scope', 'unchanged approved scope', 'unreadable turn'):
            with self.subTest(turn=turn):
                self.defer_between_polls('claude', 'change')
                old_folder = '/work/approved tree'
                approved = dict(commit=self.HASH, dirty=False, mark='original tree', folder=old_folder,
                                at=self.notice_at)
                rows = self.rows()
                link = next(row for row in rows if row.get('reviewer') == '%12')
                link.update(approved_turn=True, approved_state=approved)
                self.file.write_text(json.dumps(rows))
                self.change_deferred_work('change')
                changed_scope = self.scope.return_value
                self.scope.side_effect = lambda entry: (
                    (None if turn == 'unreadable approved scope' else approved)
                    if entry.get('review_folder') == old_folder else changed_scope)
                if turn == 'unreadable turn':
                    self.turn_source.side_effect = injected_prompts.ReceiptsUnreadable('Transcript unavailable')
                elif turn != 'no completion':
                    self.turn_source.return_value = ('review-feedback', self.notice_at + 1, self.notice_at + 2)

                self.observe()

                self.assertIn(self.worker, [call.args[0] for call in self.scope.call_args_list])
                self.assert_deferred_request(self.HASH)

    def test_unreadable_turn_keeps_pending_stale_correction_and_cap(self):
        self.defer_between_polls('claude', 'commit')
        self.turn_source.side_effect = injected_prompts.ReceiptsUnreadable('Transcript unavailable')
        rows = self.rows()
        link = next(row for row in rows if row.get('reviewer') == '%12')
        correction = dict(commit=self.HASH, now=self.NEXT, request='12345678', requested=False)
        link['stale_correction'] = correction
        self.file.write_text(json.dumps(rows))
        cap = self.saved_review_cap()

        self.observe()

        self.send.assert_not_called()
        self.assertEqual(self.links()[0]['stale_correction'], correction)
        self.assertEqual(self.saved_review_cap(), cap)

        self.turn_source.side_effect = None
        self.observe()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.worker)
        self.assertIn('Correction:', self.send.call_args.args[1])
        self.assertNotIn('stale_correction', self.links()[0])

    def test_unreadable_turn_keeps_deferral_and_seen_working_at_round_cap(self):
        self.observe_working_during_deferral('commit')
        self.change_deferred_work('commit')
        rows = self.rows()
        self.set_counts(next(row for row in rows if row.get('cap')), '%12', rounds=review_links.MAX_ROUNDS)
        self.file.write_text(json.dumps(rows))
        cap = self.saved_review_cap()

        self.observe(**{'%13': 'Idle'})

        self.send.assert_not_called()
        self.assertIn('deferred', self.links()[0])
        self.assertTrue(self.links()[0]['seen_working'])
        self.assertEqual(self.saved_review_cap(), cap)

    def test_unreadable_turn_does_not_pause_cap_when_deferred_scope_retry_expires(self):
        self.observe_working_during_deferral('commit')
        self.change_deferred_work('commit')
        rows = self.rows()
        link = next(row for row in rows if row.get('reviewer') == '%12')
        link.update(scope_since=1, scope_ticks=4, scope_retry_at=61)
        self.file.write_text(json.dumps(rows))
        cap = self.saved_review_cap()
        self.scope.side_effect = OSError('Git is unavailable')

        with own_time(review_links, time=Mock(return_value=100)):
            self.observe(**{'%13': 'Idle'})
            self.send.assert_not_called()
            self.assertIn('deferred', self.links()[0])
            self.assertTrue(self.links()[0]['seen_working'])
            self.assertEqual(self.saved_review_cap(), cap)

            self.scope.side_effect = None
            self.observe(elapsed=review_links.DEFER_PROBE_GAP)

        self.assert_deferred_request(self.NEXT)
        self.assertEqual(self.saved_review_cap(), cap)

    def test_idle_deferral_probe_waits_for_an_unconfirmed_gate_row_and_then_requests(self):
        # B527: a gate row that cannot establish the worktree holds the request. The deferral stays until it can.
        self.defer_between_polls('claude', 'commit')
        self.head = self.NEXT
        self.scope.side_effect = lambda entry: review_links.SCOPE_UNCONFIRMED

        with own_time(review_links, time=Mock(return_value=self.notice_at + 1)) as wall:
            self.observe(elapsed=0)
            self.send.assert_not_called()
            self.assertIn('deferred', self.links()[0])
            self.assertIn('scope_retry_at', self.links()[0])

            self.scope.side_effect = None
            wall.return_value += 10
            self.observe(elapsed=10)

        self.assert_deferred_request(self.NEXT)

    def test_idle_deferral_probe_retries_and_alerts_for_an_unconfirmed_commit_attempt(self):
        # As in production: for an unconfirmed gate row the folder lookup gives None and the scope gives the marker.
        for wait in ('commit', 'change'):
            with self.subTest(wait=wait):
                self.defer_between_polls('claude', wait)
                self.alert.reset_mock()
                self.folder.return_value = None
                self.scope.side_effect = lambda entry: review_links.SCOPE_UNCONFIRMED

                with own_time(review_links, time=Mock(return_value=self.notice_at + 1)) as wall:
                    self.observe(elapsed=0)
                    self.send.assert_not_called()
                    self.alert.assert_not_called()
                    self.assertIn('scope_retry_at', self.links()[0])

                    wall.return_value += review_links.SCOPE_WAIT
                    self.observe(elapsed=review_links.SCOPE_WAIT)

                self.send.assert_not_called()
                self.alert.assert_called_once()
                self.assertEqual(self.alert.call_args.args[0], 'Review needs you')
                self.assertIn('could not verify the latest Git commit attempt', self.alert.call_args.args[1])

    def test_idle_deferral_probe_requests_after_an_unconfirmed_commit_attempt_is_confirmed(self):
        for wait in ('commit', 'change'):
            with self.subTest(wait=wait):
                self.defer_between_polls('claude', wait)
                self.folder.return_value = None
                self.scope.side_effect = lambda entry: review_links.SCOPE_UNCONFIRMED

                with own_time(review_links, time=Mock(return_value=self.notice_at + 1)) as wall:
                    self.observe(elapsed=0)
                    self.send.assert_not_called()

                    self.folder.return_value = '/work/my tree'
                    self.head = self.NEXT
                    self.scope.side_effect = None
                    self.scope.return_value = dict(commit=self.NEXT, dirty=False, mark='new tree', folder='/work/my tree')
                    wall.return_value += 10
                    self.observe(elapsed=10)

                self.assert_deferred_request(self.NEXT)

    def test_idle_deferral_probe_requests_after_a_scope_read_failure_longer_than_the_scope_wait(self):
        # A probe must not pause the review for a read failure: the pause would block it after Git recovers.
        for wait in ('commit', 'change'):
            with self.subTest(wait=wait):
                self.defer_between_polls('claude', wait)
                self.alert.reset_mock()
                cap = self.saved_review_cap()
                self.head = self.NEXT
                self.scope.side_effect = OSError('Git is unavailable')

                with own_time(review_links, time=Mock(return_value=self.notice_at + 1)) as wall:
                    self.observe(elapsed=0)
                    for _ in range(3):
                        wall.return_value += review_links.SCOPE_WAIT
                        self.observe(elapsed=review_links.SCOPE_WAIT)
                    self.send.assert_not_called()
                    self.alert.assert_not_called()
                    self.assertIn('deferred', self.links()[0])
                    self.assertEqual(self.saved_review_cap(), cap)

                    self.scope.side_effect = None
                    self.scope.return_value = dict(commit=self.NEXT, dirty=False, mark='new tree', folder='/work/my tree')
                    wall.return_value += review_links.DEFER_PROBE_GAP
                    self.observe(elapsed=review_links.DEFER_PROBE_GAP)

                self.assert_deferred_request(self.NEXT)

    def unconfirmed_attempt(self):
        self.folder.return_value = None
        self.scope.side_effect = lambda entry: review_links.SCOPE_UNCONFIRMED

    def second_attempt_gets_its_own_scope_wait(self, wait, wall):
        """A new unconfirmed attempt starts after the first timer would have expired. It must get its own retries."""
        self.alert.reset_mock()
        cap = self.saved_review_cap()
        self.unconfirmed_attempt()
        wall.return_value += review_links.SCOPE_WAIT + 30
        self.observe(elapsed=review_links.SCOPE_WAIT + 30)
        self.send.assert_not_called()
        self.alert.assert_not_called()
        self.assertEqual(self.saved_review_cap(), cap)
        self.assertIn('scope_retry_at', self.links()[0])

        # Git confirms the second attempt.
        self.folder.return_value = '/work/my tree'
        self.head = self.NEXT
        self.scope.side_effect = None
        self.scope.return_value = dict(commit=self.NEXT, dirty=False, mark='new tree', folder='/work/my tree')
        wall.return_value += 10
        self.observe(elapsed=10)
        self.alert.assert_not_called()
        self.assert_deferred_request(self.NEXT)

    def test_second_commit_attempt_after_an_aborted_one_gets_its_own_scope_wait(self):
        for wait in ('commit', 'change'):
            with self.subTest(wait=wait):
                self.defer_between_polls('claude', wait)
                unchanged = self.scope.return_value
                with own_time(review_links, time=Mock(return_value=self.notice_at + 1)) as wall:
                    self.unconfirmed_attempt()
                    self.observe(elapsed=0)
                    self.assertIn('scope_since', self.links()[0])

                    # The attempt is aborted: the work is as it was at the deferral.
                    self.folder.return_value = '/work/my tree'
                    self.scope.side_effect = None
                    self.scope.return_value = unchanged
                    wall.return_value += 10
                    self.observe(elapsed=10)
                    self.send.assert_not_called()
                    self.assertNotIn('scope_since', self.links()[0])

                    self.second_attempt_gets_its_own_scope_wait(wait, wall)

    def test_commit_attempt_after_a_scope_read_outage_gets_its_own_scope_wait(self):
        for wait in ('commit', 'change'):
            with self.subTest(wait=wait):
                self.defer_between_polls('claude', wait)
                with own_time(review_links, time=Mock(return_value=self.notice_at + 1)) as wall:
                    # An earlier unconfirmed attempt left a timer. Then Git shows a new HEAD but the scope read fails.
                    self.unconfirmed_attempt()
                    self.observe(elapsed=0)
                    self.assertIn('scope_since', self.links()[0])
                    self.folder.return_value = '/work/my tree'
                    self.head = self.NEXT
                    self.scope.side_effect = OSError('Git is unavailable')
                    wall.return_value += 10
                    self.observe(elapsed=10)
                    self.send.assert_not_called()
                    self.assertNotIn('scope_since', self.links()[0])
                    self.head = self.HASH

                    self.second_attempt_gets_its_own_scope_wait(wait, wall)

    def unconfirmed_attempt_named(self, attempt):
        self.folder.return_value = None
        self.scope.side_effect = lambda entry: review_links.ScopeUnconfirmed(attempt)

    def test_second_commit_attempt_with_no_poll_between_gets_its_own_scope_wait(self):
        # No poll sees the gap between the attempts. Only the identity of the gate row tells them apart.
        for wait in ('commit', 'change'):
            with self.subTest(wait=wait):
                self.defer_between_polls('claude', wait)
                self.alert.reset_mock()
                cap = self.saved_review_cap()
                with own_time(review_links, time=Mock(return_value=self.notice_at + 1)) as wall:
                    self.unconfirmed_attempt_named('first attempt')
                    self.observe(elapsed=0)
                    first = self.links()[0]['scope_since']
                    self.assertEqual(self.links()[0]['scope_attempt'], 'first attempt')

                    # The first attempt aborts and a second one starts after the first timer has expired.
                    self.unconfirmed_attempt_named('second attempt')
                    wall.return_value += review_links.SCOPE_WAIT + 30
                    self.observe(elapsed=review_links.SCOPE_WAIT + 30)
                    self.send.assert_not_called()
                    self.alert.assert_not_called()
                    self.assertEqual(self.saved_review_cap(), cap)
                    self.assertEqual(self.links()[0]['scope_attempt'], 'second attempt')
                    self.assertGreater(self.links()[0]['scope_since'], first)

                    # Git confirms the second attempt.
                    self.folder.return_value = '/work/my tree'
                    self.head = self.NEXT
                    self.scope.side_effect = None
                    self.scope.return_value = dict(commit=self.NEXT, dirty=False, mark='new tree', folder='/work/my tree')
                    wall.return_value += 10
                    self.observe(elapsed=10)

                self.alert.assert_not_called()
                self.assert_deferred_request(self.NEXT)
                self.assertNotIn('scope_attempt', self.links()[0])

    def test_one_named_commit_attempt_keeps_its_scope_wait_and_alerts_once(self):
        for wait in ('commit', 'change'):
            with self.subTest(wait=wait):
                self.defer_between_polls('claude', wait)
                self.alert.reset_mock()
                self.unconfirmed_attempt_named('one attempt')
                with own_time(review_links, time=Mock(return_value=self.notice_at + 1)) as wall:
                    self.observe(elapsed=0)
                    first = self.links()[0]['scope_since']
                    wall.return_value += 20
                    self.observe(elapsed=20)
                    self.assertEqual(self.links()[0]['scope_since'], first)  # the same attempt does not restart the wait
                    self.alert.assert_not_called()

                    wall.return_value += review_links.SCOPE_WAIT
                    self.observe(elapsed=review_links.SCOPE_WAIT)

                self.send.assert_not_called()
                self.alert.assert_called_once()
                self.assertIn('could not verify the latest Git commit attempt', self.alert.call_args.args[1])

    def test_scope_attempt_survives_the_store_only_as_text(self):
        self.assertEqual(review_links._sanitize(dict(worker='%13', reviewer='%12', scope_attempt='abc'))['scope_attempt'], 'abc')
        self.assertNotIn('scope_attempt', review_links._sanitize(dict(worker='%13', reviewer='%12', scope_attempt=7)))

    def test_unreadable_turn_does_not_pause_cap_when_an_unconfirmed_gate_row_times_out(self):
        self.observe_working_during_deferral('commit')
        self.change_deferred_work('commit')
        rows = self.rows()
        next(row for row in rows if row.get('reviewer') == '%12').update(scope_since=1, scope_ticks=4, scope_retry_at=61)
        self.file.write_text(json.dumps(rows))
        cap = self.saved_review_cap()
        self.scope.side_effect = lambda entry: review_links.SCOPE_UNCONFIRMED

        with own_time(review_links, time=Mock(return_value=100)):
            self.observe(**{'%13': 'Idle'})
            self.send.assert_not_called()
            self.assertIn('deferred', self.links()[0])
            self.assertTrue(self.links()[0]['seen_working'])
            self.assertEqual(self.saved_review_cap(), cap)

            self.scope.side_effect = None
            self.observe(elapsed=review_links.DEFER_PROBE_GAP)

        self.assert_deferred_request(self.NEXT)
        self.assertEqual(self.saved_review_cap(), cap)

    def test_idle_deferral_probes_unchanged_work_immediately_and_throttles_later_reads(self):
        for wait in ('commit', 'change'):
            with self.subTest(wait=wait):
                self.defer_between_polls('claude', wait)
                read = self.commit if wait == 'commit' else self.scope
                inode = self.file.stat().st_ino
                self.observe(elapsed=0)
                read.assert_called_once()
                self.send.assert_not_called()
                self.assertEqual(self.file.stat().st_ino, inode)

                self.change_deferred_work(wait)
                self.observe(elapsed=9)
                read.assert_called_once()
                self.send.assert_not_called()

                self.observe(elapsed=1)
                self.assertEqual(read.call_count, 2)
                self.assert_deferred_request(self.NEXT if wait == 'commit' else self.HASH)

    def test_idle_deferral_probes_background_writer_without_a_worker_turn(self):
        for wait, commit_lands in product(('commit', 'change'), (False, True)):
            with self.subTest(wait=wait, commit_lands=commit_lands):
                self.defer_between_polls('codex', wait)
                self.observe(elapsed=0)
                self.send.assert_not_called()
                if commit_lands:
                    self.head = self.NEXT
                else:
                    self.change_deferred_work('change')

                self.observe(elapsed=10)
                self.observe()

                if wait == 'commit' and not commit_lands:
                    self.send.assert_not_called()
                    self.assertIn('deferred', self.links()[0])
                    self.scope.assert_not_called()
                else:
                    self.assert_deferred_request(self.NEXT if commit_lands else self.HASH)

    def test_hold_preserves_deferral_until_resume(self):
        for wait in ('commit', 'change'):
            with self.subTest(wait=wait):
                self.defer_between_polls('codex', wait)
                self.observe(elapsed=0)  # A pre-hold probe starts the throttle window.
                self.send.assert_not_called()
                for lookup in (self.commit, self.scope):
                    lookup.reset_mock()
                state = self.links()[0]['deferred']
                self.assertTrue(review_links.hold('%13', '%12'))
                self.change_deferred_work(wait)
                self.observe(elapsed=0)
                self.observe(elapsed=0)
                self.send.assert_not_called()
                self.commit.assert_not_called()
                self.scope.assert_not_called()
                self.assertEqual(self.links()[0]['deferred'], state)
                self.assertTrue(review_links.resume('%13', '%12'))
                self.observe(elapsed=0)
                self.assert_deferred_request(self.NEXT if wait == 'commit' else self.HASH)

    def test_idle_deferral_probes_only_readable_state_and_recovers(self):
        for lookup, result in (('folder', None), ('commit', None), ('changed_folder_head', None),
                               ('scope', None), ('scope', {'commit': None}), ('scope', {'mark': None}),
                               ('scope', {'dirty': None}), ('scope', {'folder': None})):
            wait = 'change' if lookup == 'scope' else 'commit'
            with self.subTest(lookup=lookup, result=result):
                self.defer_between_polls('claude', wait)
                self.change_deferred_work(wait)
                folder = '/work/another tree' if lookup == 'changed_folder_head' else '/work/my tree'
                self.folder.return_value = folder
                if lookup == 'changed_folder_head':
                    self.scope.return_value = dict(commit=self.NEXT, dirty=False, mark='tree', folder=folder)
                read = self.commit if lookup == 'changed_folder_head' else getattr(self, lookup)
                if isinstance(result, dict):
                    recovered = read.return_value
                    read.return_value = {**recovered, **result}
                else:
                    read.side_effect = OSError('Git is unavailable')

                self.observe(elapsed=0)
                self.send.assert_not_called()
                self.assertIn('deferred', self.links()[0])

                read.side_effect = None
                if isinstance(result, dict):
                    read.return_value = recovered
                self.observe(elapsed=10)
                self.assert_deferred_request(self.NEXT if wait == 'commit' else self.HASH, folder)

    def test_idle_commit_probe_waits_for_the_selected_worktree_scope(self):
        self.defer_between_polls('claude', 'commit')
        self.head = self.NEXT
        selected = '/work/another tree'
        self.folder.return_value = selected
        # A prior scope timeout can have removed the request binding while the deferral remains.
        rows = self.rows()
        next(row for row in rows if row.get('reviewer') == '%12').pop('review_commit')
        self.file.write_text(json.dumps(rows))

        with own_time(review_links, time=Mock(return_value=self.notice_at + 1)) as wall:
            self.observe(elapsed=0)  # The scope callback still gives the original worktree.
            self.send.assert_not_called()
            self.assertIn('deferred', self.links()[0])
            self.assertNotIn('scope_since', self.links()[0])  # a probe starts no scope timer for a failed read

            self.scope.return_value = dict(commit=self.NEXT, dirty=False, mark='new tree', folder=selected)
            wall.return_value += 10
            self.observe(elapsed=10)

        self.assert_deferred_request(self.NEXT, selected)

    def test_idle_deferral_probes_again_when_reviewer_is_ready(self):
        for wait, blocked in product(('commit', 'change'), ('draft', 'working')):
            with self.subTest(wait=wait, blocked=blocked):
                self.reviewer['agent'] = 'codex'
                self.defer_between_polls('claude', wait)
                self.change_deferred_work(wait)
                sent = []
                if blocked == 'draft':
                    self.send.side_effect = DraftError('reviewer draft')
                else:
                    self.states['%12'] = 'Working'

                self.observe(elapsed=0)
                self.assertEqual(self.send.call_count, int(blocked == 'draft'))
                self.assertIn('deferred', self.links()[0])
                self.assertFalse(self.links()[0]['seen_working'])

                self.send.reset_mock(side_effect=True)
                self.send.side_effect = lambda *args: sent.append(args)
                self.observe(elapsed=9, **{'%12': 'Idle'})
                self.send.assert_not_called()
                self.observe(elapsed=1)
                self.observe()

                self.assert_deferred_request(self.NEXT if wait == 'commit' else self.HASH)
                self.assertEqual(len(sent), 1)

    def test_idle_deferral_probe_respects_the_cap_and_keeps_counts(self):
        for wait, unreadable in product(('commit', 'change'), (False, True)):
            with self.subTest(wait=wait, unreadable=unreadable):
                self.defer_between_polls('claude', wait)
                self.change_deferred_work(wait)
                rows = self.rows()
                cap = next(row for row in rows if row.get('cap'))
                self.set_counts(cap, '%12', rounds=1 if unreadable else review_links.MAX_ROUNDS)
                if unreadable:
                    cap['unreadable'] = True
                self.file.write_text(json.dumps(rows))

                self.observe()

                self.send.assert_not_called()
                self.assertIn('deferred', self.links()[0])
                self.assertTrue(self.links()[0].get('paused', False))
                self.assertEqual(next(row for row in self.rows() if row.get('cap'))['counts'], cap['counts'])
                if not unreadable:
                    self.assertTrue(next(row for row in self.rows() if row.get('cap'))['paused'])

    def test_idle_deferral_probe_throttle_is_dropped_when_the_wait_or_link_ends(self):
        for close in (False, True):
            with self.subTest(close=close):
                self.defer_between_polls('claude', 'commit')
                self.observe()
                self.commit.assert_called_once()
                if close:
                    review_links.close('%12')
                else:
                    self.head = self.NEXT
                    self.request_review()
                    self.assert_deferred_request(self.NEXT)
                self.assertFalse(review_links._last_defer_probe)

    def test_request_note_and_deferral_wait_follow_the_request_scope(self):
        for before, after, unchanged in (('tree:old-base', 'tree:new-base', True),
                                         ('untracked:before', 'untracked-edit:before', False),
                                         ('index:before', 'staged-edit:before', False),
                                         (None, 'tree', False), ('tree', None, False)):
            with self.subTest(before=before, after=after):
                self.add()
                self.bind(mark=before, dirty=True)
                self.work_mark = lambda entry: 'same legacy mark'
                self.turn_source = lambda entry: 'review-feedback'
                self.request_through_resume()
                self.finish_review(FINDINGS)
                self.bind(mark=after, dirty=True)
                self.request_through_resume()
                self.assertEqual(EMPTY_REQUEST in self.send.call_args.args[1], unchanged)
                self.finish_review('DEFERRED')
                self.assertEqual(self.links()[0]['deferred']['wait'], 'change' if unchanged else 'commit')

    def test_request_with_no_previous_scope_has_no_unchanged_note(self):
        self.work_mark = lambda entry: 'same legacy mark'
        self.request_review()
        self.finish_review(FINDINGS)
        self.bind()
        self.turn_source = lambda entry: 'review-feedback'
        self.request_review()
        self.assertNotIn(EMPTY_REQUEST, self.send.call_args.args[1])
        self.finish_review('DEFERRED')
        self.assertEqual(self.links()[0]['deferred']['wait'], 'commit')

    def test_request_scope_unchanged_flag_is_validated_on_read(self):
        self.bind()
        self.request_review()
        rows = self.rows()
        link = next(row for row in rows if row.get('reviewer') == '%12')
        link['request_unchanged'] = 'true'
        self.file.write_text(json.dumps(rows))
        self.assertNotIn('request_unchanged', next(row for row in review_links._read() if row.get('reviewer') == '%12'))

    def test_empty_feedback_turn_defers_until_the_files_change(self):
        self.bind(mark='tree:base')
        self.work_mark = Mock(return_value='tree')
        self.request_review()
        self.finish_review(FINDINGS)
        self.turn_source = lambda entry: 'review-feedback'
        self.send.reset_mock()
        self.request_review()  # B1267: a done turn that answers open findings asks, even with no new commit
        self.assertIn(EMPTY_REQUEST + review_links.ANSWER_RULE + 'Its last reply:', self.send.call_args.args[1])
        self.finish_review('DEFERRED\nThe last verdict stands.')  # The rule still lets a reviewer defer.
        self.assertIn('No review round was counted. Tether asks the reviewer again when the commit or the files '
                      f'change. {review_links.DISPUTE_RULE}{DEFERRAL_END}', self.send.call_args.args[1])
        link, = self.links()
        self.assertEqual(link['rounds'], 1)
        self.assertNotIn('empty_rounds', link)
        self.assertEqual(link['deferred']['wait'], 'change')
        self.send.reset_mock()
        for mark in ('tree:base', 'tree:updated-base', 'tree:updated-base'):
            self.bind(mark=mark)
            self.request_review()
            self.send.assert_not_called()
        self.bind(mark='new-tree:updated-base')
        self.request_review()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertNotIn('deferred', self.links()[0])
        self.alert.assert_not_called()

    def test_change_deferral_compares_the_scope_named_at_request_time(self):
        self.bind(mark='before')
        self.work_mark = Mock(return_value='before')
        self.turn_source = lambda entry: 'review-feedback'
        self.request_review()
        self.finish_review(FINDINGS)
        self.request_through_resume()
        self.bind(mark='changed while reviewer was working')
        self.finish_review('DEFERRED')
        self.assertEqual(self.links()[0]['deferred']['mark'], 'before')
        self.send.reset_mock()
        self.request_review()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)

    def test_change_deferral_requires_both_marks_and_matching_dirty_state(self):
        for old_mark, mark, dirty in ((None, 'tree', False), ('tree', None, False), ('tree', 'tree', True)):
            with self.subTest(old_mark=old_mark, mark=mark, dirty=dirty):
                self.add()
                self.bind(mark=old_mark or 'tree')
                self.work_mark = Mock(return_value='same legacy mark')
                self.turn_source = lambda entry: 'review-feedback'
                self.request_review()
                self.finish_review(FINDINGS)
                self.request_through_resume()
                self.finish_review('DEFERRED')
                self.assertEqual(self.links()[0]['deferred']['wait'], 'change')
                if old_mark is None:
                    # A stored wait from an earlier version can still have an unknown baseline.
                    rows = self.rows()
                    next(row for row in rows if row.get('reviewer') == '%12')['deferred']['mark'] = None
                    self.file.write_text(json.dumps(rows))
                self.bind(mark=mark, dirty=dirty)
                self.send.reset_mock()
                self.request_review()
                self.send.assert_called_once()
                self.assertEqual(self.send.call_args.args[0], self.reviewer)

    def test_unreadable_scope_after_deferral_keeps_request_pending_until_readable(self):
        for unreadable in (None, {'commit': None}):
            with self.subTest(unreadable=unreadable):
                self.add()
                self.bind(mark='tree')
                self.work_mark = Mock(return_value='tree')
                self.turn_source = lambda entry: 'review-feedback'
                self.request_review()
                self.finish_review(FINDINGS)
                self.request_through_resume()
                self.finish_review('DEFERRED')
                self.assertEqual(self.links()[0]['deferred']['wait'], 'change')
                self.scope = Mock(return_value=unreadable)
                self.send.reset_mock()
                with own_time(review_links, time=Mock(return_value=1000)) as clock:
                    self.request_review()
                    self.send.assert_not_called()
                    self.assertTrue(self.links()[0]['seen_working'])
                    self.assertEqual(self.links()[0]['scope_retry_at'], 1002)
                    self.bind(mark='new tree')
                    clock.return_value = 1002
                    self.observe()
                self.send.assert_called_once()
                self.assertEqual(self.send.call_args.args[0], self.reviewer)

    def test_deferrals_do_not_break_the_stale_approval_cap(self):
        self.bind()
        self.turn_source = lambda entry: 'review-feedback'
        self.request_review()
        for count in range(1, review_links.MAX_ROUNDS + 1):
            self.finish_review(f'APPROVED {self.NEXT}')
            self.assertEqual(self.links()[0]['stale_rounds'], count)
            self.assertNotIn('deferrals', self.links()[0])
            if count < review_links.MAX_ROUNDS:
                self.observe()
                self.finish_review('DEFERRED: waiting for a commit.')
                self.assertEqual(self.links()[0]['stale_rounds'], count)
                self.head = f'{count:040x}'
                self.request_review()
        self.assertTrue(self.links()[0]['paused'])
        self.alert.assert_called_once()

    def test_deferral_preserves_approval_fields_and_reviewer_counts(self):
        self.bind()
        self.repos['/work/my tree'] = self.REPO
        self.request_review()
        self.finish_review(f'APPROVED {self.HASH}')
        self.turn_source = lambda entry: 'review-feedback'
        self.request_review()  # the approval's unchanged follow-up
        self.head = self.NEXT
        self.request_review()
        rows = self.rows()
        cap = next(row for row in rows if row.get('cap'))
        self.set_counts(cap, '%12', rounds=1, empty_rounds=1)
        self.file.write_text(json.dumps(rows))
        fields = ('approved_commit', 'approved_at', 'approved_folder', 'approved_repo', 'approved_state',
                  'rounds', 'empty_rounds')
        before = {field: self.links()[0][field] for field in fields}
        with patch.object(audit, 'record') as audit_record:
            self.finish_review('DEFERRED: the old approval remains.')
        audit_record.assert_not_called()
        self.assertEqual({field: self.links()[0].get(field) for field in fields}, before)
        self.alert.assert_not_called()

    def test_repeated_deferrals_on_new_commits_reach_the_round_cap(self):
        self.bind()
        self.turn_source = lambda entry: 'review-feedback'
        for rounds in range(review_links.MAX_ROUNDS):
            for streak in range(review_links.MAX_ROUNDS + 1):
                self.head = f'{rounds * (review_links.MAX_ROUNDS + 1) + streak:040x}'
                self.request_review()
                self.finish_review('DEFERRED: waiting again.')
                link, = self.links()
                if streak < review_links.MAX_ROUNDS:
                    self.assertEqual(link.get('rounds', 0), rounds)
                    self.assertEqual(link['deferrals'], streak + 1)
                    self.assertIn('deferred this review', self.send.call_args.args[1])
                else:
                    self.assertEqual(link['rounds'], rounds + 1)
                    self.assertNotIn('deferrals', link)
                    self.assertIn('Feedback from the reviewer tab' if rounds < review_links.MAX_ROUNDS - 1 else
                                  'Stopped after 3 review rounds', self.send.call_args.args[1])
        self.assertTrue(self.links()[0]['paused'])
        self.alert.assert_called_once()

    def test_deferral_notice_turn_preserves_the_cap_and_counts(self):
        self.bind()
        self.request_review()
        self.finish_review('DEFERRED')
        notice = self.send.call_args.args[1]
        self.assertIn('deferred this review', notice)
        self.worker['agent'] = 'claude'
        sent = self.links()[0]['feedback_turn']['sent_at']
        prompt = claude('user', notice, timestamp=datetime.fromtimestamp(sent + 1, timezone.utc).isoformat())
        source = review_links.prompt_source(self.worker, prompt, notice)
        self.assertEqual(source, 'review-feedback')
        rows = self.rows()
        cap = next(row for row in rows if row.get('cap'))
        self.set_counts(cap, '%12', rounds=review_links.MAX_ROUNDS)
        cap.update(paused=True, restart={'counts': deepcopy(cap['counts']), 'paused': True})
        self.file.write_text(json.dumps(rows))
        self.turn_source = lambda entry: (source, sent + 1, sent + 2)
        self.send.reset_mock()
        self.request_review()
        self.assertEqual(self.links()[0]['rounds'], review_links.MAX_ROUNDS)
        self.assertTrue(self.links()[0]['paused'])
        self.assertNotIn('restart', self.links()[0])
        self.send.assert_not_called()

    def test_only_uppercase_deferred_at_the_start_is_a_deferral(self):
        cases = ('DEFERRED', '  DEFERRED: reason  ', 'DEFERRED\nreason',
                 'deferred', 'DEFERREDX', 'Not approved. DEFERRED', f'APPROVED {self.HASH}')
        for index, reply in enumerate(cases):
            with self.subTest(reply=reply):
                self.add()
                self.bind()
                self.request_review()
                self.finish_review(reply)
                link, = self.links()
                if index < 3:
                    self.assertEqual(link.get('deferrals'), 1)
                    self.assertNotIn('rounds', link)
                elif index < 6:
                    self.assertEqual(link['rounds'], 1)
                    self.assertNotIn('deferrals', link)
                else:
                    self.assertEqual(link['approved_commit'], self.HASH)
                    self.assertNotIn('deferrals', link)

    def test_deferral_at_the_cap_or_with_unreadable_cap_sends_nothing(self):
        for flags in ({}, {'paused': True}, {'unreadable': True}):
            with self.subTest(flags=flags):
                self.add(worker_thread=WORKER_THREAD)
                self.bind()
                self.request_review()
                rows = self.rows()
                cap = next(row for row in rows if row.get('cap'))
                self.set_counts(cap, '%12', rounds=review_links.MAX_ROUNDS)
                cap.update(flags)
                self.file.write_text(json.dumps(rows))
                self.send.reset_mock()
                self.finish_review('DEFERRED')
                self.send.assert_not_called()
                self.alert.assert_not_called()
                self.assertFalse(self.links()[0]['awaiting'])
                self.assertEqual(next(row for row in self.rows() if row.get('cap')), cap)

    def test_untimed_codex_and_antigravity_turns_can_leave_a_deferral(self):
        for agent in ('codex', 'antigravity'):
            with self.subTest(agent=agent):
                self.worker['agent'] = agent
                self.add()
                self.bind()
                self.turn_source = lambda entry: ('review-feedback', None, None)
                self.request_review()
                self.finish_review('DEFERRED: waiting for changes.')
                self.send.reset_mock()
                self.request_review()
                self.send.assert_not_called()
                if agent == 'codex':
                    self.head = self.NEXT
                else:
                    self.scope = lambda entry: dict(commit=self.HASH, folder='/work/another tree')
                self.request_review()
                self.send.assert_called_once()
                self.assertEqual(self.send.call_args.args[0], self.reviewer)

    def test_deferral_state_is_validated_and_survives_close_restore(self):
        self.bind(dirty=True, mark='tree')
        self.request_through_resume()
        self.finish_review('DEFERRED')
        scope = dict(commit=self.HASH, dirty=True, mark='tree', folder='/work/my tree',
                     git_dir=self.git_dirs['/work/my tree'])
        deferred = dict(scope, wait='commit')
        snapshot = review_links.capture_close('%12')
        review_links.close('%12')
        self.assertTrue(review_links.restore_close([snapshot], {'%12': ('%21', THREAD)}, {'%13': WORKER_THREAD}))
        link = next(row for row in review_links._read() if row.get('reviewer') == '%21')
        self.assertEqual(link['deferred'], deferred)
        self.assertEqual(link['request_scope'], scope)
        self.assertEqual(link['deferrals'], 1)
        for field, value in (('deferred', dict(deferred, wait='user')), ('deferred', dict(deferred, dirty=0)),
                             ('request_scope', dict(scope, mark=[])), ('request_scope', dict(scope, commit=None)),
                             ('deferrals', True), ('deferrals', -1)):
            with self.subTest(field=field, value=value):
                self.assertNotIn(field, review_links._sanitize({**link, field: value}))

    def test_deferral_scope_loads_with_optional_git_directory_identity(self):
        scope = dict(commit=self.HASH, dirty=False, mark='tree', folder='/work/my tree')
        deferred = dict(scope, wait='commit')
        row, = self.links()
        for fields, expected in (
            ({'git_dir': self.REPO}, {'git_dir': self.REPO}),
            ({'git_dir': dict(self.REPO, dev='2049')}, {}),
            ({'git_dir': dict(path=self.REPO['path'], dev=self.REPO['dev'])}, {}),
            ({}, {}),
        ):
            with self.subTest(fields=fields):
                self.file.write_text(json.dumps([
                    dict(row, request_scope={**scope, **fields}, deferred={**deferred, **fields}),
                ]))
                link = next(row for row in review_links._read() if row.get('reviewer') == '%12')
                self.assertEqual(
                    {key: link.get(key) for key in ('request_scope', 'deferred')},
                    {'request_scope': {**scope, **expected}, 'deferred': {**deferred, **expected}},
                )

    def test_same_scope_compares_git_directory_identity_when_both_are_known(self):
        baseline = dict(commit=self.HASH, dirty=False, mark='tree', folder='/work/my tree')
        bound = dict(baseline, git_dir=self.REPO)
        for commit_only in (True, False):
            for before, target, same in (
                (bound, dict(baseline, git_dir=dict(self.REPO)), True),
                (bound, dict(baseline, git_dir=dict(self.REPO, ino=78)), False),
                (bound, baseline, True),
                (baseline, bound, True),
                (bound, dict(baseline, mark='edited file'), commit_only),
                (dict(baseline, mark='edited file'), bound, commit_only),
            ):
                with self.subTest(commit_only=commit_only, before=before, target=target):
                    self.assertEqual(review_links._same_scope(before, target, commit_only=commit_only), same)

    def test_deferral_without_a_named_scope_still_counts_toward_the_streak(self):
        self.request_review()
        self.finish_review('DEFERRED')
        link, = self.links()
        self.assertNotIn('deferred', link)
        self.assertEqual(link.get('deferrals'), 1)
        self.turn_source = lambda entry: 'review-feedback'
        self.send.reset_mock()
        self.folder = Mock(return_value='/work/my tree')
        self.commit = Mock(return_value=self.NEXT)
        self.scope = Mock(return_value=dict(commit=self.NEXT, dirty=False, mark='tree', folder='/work/my tree'))
        self.observe()
        self.folder.assert_not_called()
        self.commit.assert_not_called()
        self.scope.assert_not_called()
        self.send.assert_not_called()
        self.request_review()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)

    def test_deferral_draft_retries_and_delivers_one_notice(self):
        self.bind()
        self.request_review()
        self.send.reset_mock()
        self.send.side_effect = DraftError('worker draft')
        self.finish_review('DEFERRED: waiting for a commit.')
        self.assertTrue(self.links()[0]['awaiting'])
        self.assertNotIn('deferrals', self.links()[0])
        self.send.reset_mock(side_effect=True)
        self.observe()
        self.observe()
        self.send.assert_called_once()
        self.assertIn('deferred this review', self.send.call_args.args[1])
        self.assertFalse(self.links()[0]['awaiting'])
        self.assertEqual(self.links()[0]['deferrals'], 1)

    def test_request_names_the_commit_the_rules_and_the_approval_form(self):
        self.bind()
        self.request_review()
        text = self.send.call_args.args[1]
        request_id = self.links()[0]['request_id']
        self.assertIn(f"Review id: {request_id}. Commit under review: {self.HASH} in '/work/my tree'. "
                      "Read the review rules first: `git -C '/work/my tree' show origin/main:REVIEW.md`. "
                      f'An approval counts only for this commit: start it with `APPROVED {self.HASH}` (the full hash). '
                      f'{DEFERRED_RULE}Its last reply:\n\nI fixed it.', text)
        self.assertEqual(self.links()[0]['review_commit'], self.HASH)
        self.assertTrue(self.links()[0]['review_clean'])
        self.assertEqual(re.match(REVIEW_REQUEST, text).groups()[:5],
                         ('Codex', 'Fix the bug', '%13', 'I fixed it.', self.worker['transcript']))

    def test_request_lists_checklist_rows_and_still_matches_the_review_card(self):
        self.bind(checklist={'status': 'hit', 'rows': [
            {'id': 'R3', 'title': 'Launch tabs', 'check': 'Start a tab.\r\nCheck the prompt.', 'incident': 'B188'},
            {'id': 'R4', 'title': 'Check Its last reply', 'check': 'Keep it in the card.', 'incident': 'B205'},
        ]}, ui=['ui/index.html'])
        self.request_review()
        text = self.send.call_args.args[1]
        self.assertIn('Reliability checklist: this diff hits 2 row(s) of origin/main:docs/reliability-checklist.md. '
                      'Confirm each check in your reply:\n'
                      '- R3 Launch tabs: Start a tab. Check the prompt. (Incident: B188)\n', text)
        self.assertIn('- R4 Check Its last reply\\: Keep it in the card. (Incident: B205)\n'
                      'This diff changes the UI (1 file(s), for example ui/index.html). ', text)
        self.assertIn(f'check them against the claims.\n{DEFERRED_RULE}Its last reply:', text)
        self.assertEqual(re.match(REVIEW_REQUEST, text).groups()[:5],
                         ('Codex', 'Fix the bug', '%13', 'I fixed it.', self.worker['transcript']))

    def test_request_explains_unknown_ui_paths_and_omits_empty_or_missing_lists(self):
        sentence = ('Tether could not list the changed UI files. Check the diff for UI changes yourself; '
                    'a UI change needs before and after screenshots at 320 px and 1280 px. ')
        for fields in ({'ui': None}, {'ui': []}, {}):
            with self.subTest(fields=fields):
                self.add()
                self.bind(**fields)
                self.request_review()
                text = self.send.call_args.args[1]
                expected = sentence if fields == {'ui': None} else ''
                self.assertIn(f'`APPROVED {self.HASH}` (the full hash). {expected}{DEFERRED_RULE}Its last reply:', text)

    def test_request_replaces_binding_controls_and_passes_the_terminal_guard(self):
        # The second and third sets: review round 2, finding 5 (direction marks and other format characters).
        for characters in ('\x1b\x00\x7f\u202e', '\t\x85\u2028\u2029\u2066\u2069', '\u200f\u200e\u061c',
                           '\u200b\ufeff\u2060\ue000'):
            with self.subTest(characters=repr(characters)):
                self.add()
                self.bind(folder=f'/work/tree{characters}', ui=[f'ui/src/App{characters}.tsx'],
                          checklist={'status': 'hit', 'rows': [
                              dict(id='R1', title=f'Safe{characters} title', check='Check', incident='B1'),
                          ]})
                self.request_review()
                text = self.send.call_args.args[1]
                replaced = '?' * len(characters)
                self.assertIn(f"'/work/tree{replaced}'", text)
                self.assertIn(f'Safe{replaced} title', text)
                self.assertIn(f'ui/src/App{replaced}.tsx', text)
                self.assertTrue(all(character not in text for character in characters))
                self.assertEqual(re.match(REVIEW_REQUEST, text).groups()[:5],
                                 ('Codex', 'Fix the bug', '%13', 'I fixed it.', self.worker['transcript']))
                run = Mock(side_effect=RuntimeError('Reached mocked tmux'))
                with self.assertRaisesRegex(RuntimeError, 'Reached mocked tmux'):
                    terminal_input.submit(self.reviewer, text, run=run)

    def test_request_caps_checklist_rows_and_line_length(self):
        rows = [dict(id=f'R{i}', title='Title', check='x' * 400, incident='B10') for i in range(1, 11)]
        self.bind(checklist={'status': 'hit', 'rows': rows})
        self.request_review()
        text = self.send.call_args.args[1]
        self.assertIn('hits 10 row(s)', text)
        lines = [line for line in text.splitlines() if line.startswith('- R')]
        self.assertEqual([line.split()[1] for line in lines], [f'R{i}' for i in range(1, 9)])
        self.assertTrue(all(len(line) == 400 and line.endswith('…') for line in lines))
        self.assertIn("- and 2 more: run python3 scripts/checklist.py --repo '/work/my tree'\n"
                      f'{DEFERRED_RULE}Its last reply:', text)

    def test_request_explains_an_unchecked_checklist_before_it_asks_for_screenshots(self):
        reason = 'x' * 250
        self.bind(checklist={'status': 'unchecked', 'reason': 'timed out\n' + reason},
                  ui=['server/app.js', 'ui/src/Composer.tsx'])
        self.request_review()
        self.assertIn(f'Reliability checklist: not checked (timed out {reason[:190]}). '
                      'This diff changes the UI (2 file(s), for example server/app.js). '
                      'Do not approve without before and after screenshots at 320 px and 1280 px for each changed '
                      "screen: the worker's reply must name the folder that holds them. Open the screenshots and "
                      f'check them against the claims. {DEFERRED_RULE}Its last reply:', self.send.call_args.args[1])

    def test_request_omits_clear_absent_and_malformed_checklist_results(self):
        results = ({'status': 'clear'}, {'status': 'absent'}, 'hit', {'status': []},
                   {'status': 'hit', 'rows': [{}]}, {'status': 'unchecked', 'reason': 42},
                   {'status': 'hit', 'rows': [dict(id='R1', title=' ', check='Check', incident='B1')]})
        for result in results:
            with self.subTest(result=result):
                self.add()
                self.bind(checklist=result, ui=[])
                self.send.reset_mock()
                self.request_review()
                self.send.assert_called_once()
                self.assertIn(f'`APPROVED {self.HASH}` (the full hash). {DEFERRED_RULE}Its last reply:',
                              self.send.call_args.args[1])

    def test_request_says_uncommitted_changes_and_omits_rules_the_repository_does_not_have(self):
        self.bind(dirty=True, rules=False)
        self.request_through_resume()  # B1267: a done turn asks only for a clean commit
        text = self.send.call_args.args[1]
        self.assertIn(f"Commit under review: {self.HASH} in '/work/my tree' plus uncommitted changes. An approval", text)
        self.assertNotIn('REVIEW.md', text)
        self.assertFalse(self.links()[0]['review_clean'])

    def test_unreadable_folder_sends_the_unbound_request_and_forwards_approval_as_before(self):
        for scope in (lambda entry: None, Mock(side_effect=OSError('git')), lambda entry: {'dirty': False}):
            with self.subTest(scope=scope):
                self.add()
                self.send.reset_mock()
                self.scope = scope
                self.commit = Mock(return_value=None)
                self.request_review()
                self.assertNotIn('Commit under review', self.send.call_args.args[1])
                self.assertNotIn('review_commit', self.links()[0])
                self.finish_review('APPROVED')
                self.send.assert_called_with(self.worker,
                    '[Tether review] Approved by the reviewer tab (%12):\n\nAPPROVED\n\n'
                    'The review is complete. Do the next step your instructions give for an approved review, then stop.',
                    'Idle')
                self.assertNotIn('approved_commit', self.links()[0])
                self.commit.assert_not_called()  # no commit named, none to compare

    def test_unbound_approval_that_names_a_commit_the_tab_is_not_at_is_not_forwarded(self):
        # Review round 2, finding 1: the request was not bound, git answers again, the reply approves an old commit.
        self.scope = lambda entry: None
        self.head = self.NEXT
        self.commit = lambda entry: self.head
        self.request_review()
        self.locate_unbound_verdict(self.NEXT)
        self.finish_review(f'APPROVED {self.HASH}')
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.links()[0]['stale_commit'], self.HASH)
        self.observe()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertIn(f'Review id: {self.links()[0]["request_id"]}. Commit under review: {self.NEXT}',
                      self.send.call_args.args[1])
        self.assertIn(f'Your approval of {self.HASH[:12]} was not '
                      f'forwarded: this tab is not at that commit. {DEFERRED_RULE}Its last reply:',
                      self.send.call_args.args[1])
        self.finish_review(f'APPROVED {self.NEXT}')  # names the commit the tab is at: forwarded, not recorded
        self.assertEqual(self.send.call_args.args[0], self.worker)
        self.assertNotIn('approved_commit', self.links()[0])

    def test_approval_of_the_current_clean_commit_is_forwarded_and_recorded(self):
        for reply in (f'APPROVED {self.HASH}', f'APPROVED `{self.HASH}`: fine',
                      f'Approved for commit {self.HASH.upper()}. Tests pass.'):
            with self.subTest(reply=reply):
                self.add()
                self.send.reset_mock()
                self.bind()
                self.repos['/work/my tree'] = self.REPO
                self.request_review()
                request = self.links()[0]['request_id']
                with patch.object(review_links.time, 'time', return_value=1700000000.9):
                    self.finish_review(reply)
                self.send.assert_called_with(self.worker,
                    f'[Tether review] Approved by the reviewer tab (%12) for commit {self.HASH}:\n\n'
                    + reply + f'\n\nThe review is complete. The approval is for commit {self.HASH} only. '
                    "Before you push, deploy or merge, check that HEAD in '/work/my tree' "
                    f"(`git -C '/work/my tree' rev-parse HEAD`) is {self.HASH}. "
                    'If HEAD is different or you cannot read it, do not act on this approval. '
                    'Stop and wait for the next review. If HEAD is that hash, do the next step your instructions '
                    'give for an approved review, then stop.', 'Idle')
                self.assertEqual(review_links._relay_source(self.send.call_args.args[1]), 'review-feedback')
                link = self.links()[0]
                self.assertEqual((link['approved_commit'], link['approved_at'], link['approved_folder']),
                                 (self.HASH, 1700000000, '/work/my tree'))
                self.assertEqual(review_links.approved_commits(),
                                 {'%13': {'%12': {'commit': self.HASH, 'at': 1700000000, 'folder': '/work/my tree',
                                                  'repo': self.REPO, 'request': request, 'used': False}}})

    def test_clean_approval_uses_the_worktree_when_the_bound_folder_is_missing(self):
        commit = '1f0e' * 16
        self.bind(commit, folder=None)
        self.request_review()
        self.locate_unbound_verdict(commit, '/work/a different tree')
        self.finish_review(f'APPROVED {commit}')
        text = self.send.call_args.args[1]
        self.assertIn(f'for commit {commit}:', text)
        self.assertIn(f"HEAD in this tab's worktree (`git rev-parse HEAD`) is {commit}.", text)
        self.assertNotIn('/work/a different tree', text)
        self.assertEqual(review_links._relay_source(text), 'review-feedback')
        # B368: the request named no worktree, so the approval names none: auto-merge waits.
        self.assertEqual(review_links.approved_commits()['%13']['%12']['folder'], None)

    def test_approved_folder_is_saved_reloaded_and_replaced_with_each_approval(self):
        self.bind()
        self.request_review()
        self.finish_review(f'APPROVED {self.HASH}')
        old = review_links.approved_commits()['%13']['%12']
        claimed_at = old['at'] + 1
        with own_time(review_links, time=lambda: claimed_at):
            self.assertTrue(review_links.claim_approval(
                '%13', '%12', {k: v for k, v in old.items() if k != 'used'}, MAX_APPROVAL_AGE))
        self.assertEqual(json.loads(self.file.read_text())[0]['approved_folder'], '/work/my tree')
        # A second approval whose clean read names no folder must not keep the old folder.
        self.bind(self.NEXT)
        self.request_review()
        request = self.links()[0]['request_id']
        self.scope = lambda entry: {'commit': self.NEXT, 'dirty': False, 'mark': 'worktree fingerprint'}
        self.finish_review(f'APPROVED {self.NEXT}')
        self.assertEqual(review_links.approved_commits()['%13']['%12'],
                         {'commit': self.NEXT, 'at': ANY, 'folder': None, 'repo': None, 'request': request, 'used': False})
        self.assertEqual(json.loads(self.used_file.read_text()), [[old['commit'], old['request'], claimed_at]])

    def test_undo_of_an_awaiting_review_cannot_reuse_the_same_anchored_approval(self):
        self.bind()
        self.request_review()
        link = self.links()[0]
        self.assertTrue(link['awaiting'])
        request = link['request_id']
        snapshot = review_links.capture_close('%13')
        self.review_reply = Mock(side_effect=lambda entry, request_id: (
            self.anchored_reply if request_id == request else None))
        first_at = 1_800_000_000
        with own_time(review_links, time=lambda: first_at):
            self.finish_review(f'APPROVED {self.HASH}')
            approval = review_links.approved_commits()['%13']['%12']
            self.assertEqual((approval['request'], approval['at'], approval['used']), (request, first_at, False))
            self.assertTrue(review_links.claim_approval(
                '%13', '%12', {k: v for k, v in approval.items() if k != 'used'}, MAX_APPROVAL_AGE))
            review_links.close('%13')
        ledger = self.used_file.read_bytes()

        self.anchored_reply = None
        self.send.reset_mock()
        self.review_reply.reset_mock()
        self.worker['id'] = '%14'
        self.states['%14'] = 'Idle'
        self.assertTrue(review_links.restore_close([snapshot], {'%13': ('%14', WORKER_THREAD)}, {'%12': THREAD}))
        self.assertTrue(self.links()[0]['awaiting'])
        forwarded_at = first_at + 10
        with own_time(review_links, time=lambda: forwarded_at):
            self.finish_review(f'APPROVED {self.HASH}')
            self.review_reply.assert_called_with(self.reviewer, request)
            self.send.assert_called_once()
            self.assertEqual(self.send.call_args.args[0], self.worker)
            restored = review_links.approved_commits()['%14']['%12']
            self.assertEqual(restored, dict(approval, at=forwarded_at, used=True))
            self.assertFalse(review_links.claim_approval(
                '%14', '%12', {k: v for k, v in restored.items() if k != 'used'}, MAX_APPROVAL_AGE))
        self.assertEqual(self.used_file.read_bytes(), ledger)

    def test_approved_folder_is_saved_only_when_the_clean_read_names_the_requested_worktree(self):
        self.bind()
        self.request_review()
        self.scope = lambda entry: {'commit': self.HASH, 'dirty': False, 'folder': '/work/other tree',
                                    'mark': 'worktree fingerprint'}
        self.finish_review(f'APPROVED {self.HASH}')
        self.assertEqual(review_links.approved_commits()['%13']['%12']['folder'], None)

    def test_a_stored_approval_without_a_valid_folder_lists_none(self):
        link = dict(self.rows()[0], approved_commit='a' * 40, approved_at=5)
        for stored in ({}, {'approved_folder': 7}, {'approved_folder': None}):
            with self.subTest(stored=stored):
                self.file.write_text(json.dumps([dict(link, **stored)]))
                self.assertEqual(review_links.approved_commits(), {'%13': {'%12': {'commit': 'a' * 40, 'at': 5,
                                                                                   'folder': None, 'repo': None,
                                                                                   'request': None, 'used': False}}})
        self.file.write_text(json.dumps([dict(link, approved_folder='/work/b')]))
        self.assertEqual(review_links.approved_commits()['%13']['%12']['folder'], '/work/b')
        # A stored repository identity must have exactly path, dev and ino, with integer dev and ino.
        for repo in ({'path': '/srv/a/.git'}, {**self.REPO, 'dev': '1'}, {**self.REPO, 'ino': True},
                     {**self.REPO, 'extra': 1}, ['/srv/a/.git', 1, 2], 'x'):
            with self.subTest(repo=repo):
                self.file.write_text(json.dumps([dict(link, approved_folder='/work/b', approved_repo=repo)]))
                self.assertIsNone(review_links.approved_commits()['%13']['%12']['repo'])
        self.file.write_text(json.dumps([dict(link, approved_folder='/work/b', approved_repo=self.REPO)]))
        self.assertEqual(review_links.approved_commits()['%13']['%12']['repo'], self.REPO)

    def test_approved_repo_is_the_repository_of_the_request_read_again_at_the_approval(self):
        self.bind()
        self.repos['/work/my tree'] = self.REPO
        self.request_review()
        self.assertEqual(self.links()[0]['review_repo'], self.REPO)
        self.finish_review(f'APPROVED {self.HASH}')
        self.assertEqual(json.loads(self.file.read_text())[0]['approved_repo'], self.REPO)
        self.assertEqual(review_links.approved_commits()['%13']['%12']['repo'], self.REPO)
        # Another checkout takes the folder path during the review: same path, another repository.
        for other in ({**self.REPO, 'ino': self.REPO['ino'] + 1}, {**self.REPO, 'path': '/srv/b/.git'}, None):
            with self.subTest(other=other):
                self.bind(self.NEXT)
                self.repos['/work/my tree'] = self.REPO
                self.request_review()
                self.repos['/work/my tree'] = other
                self.scope = lambda entry: {'commit': self.NEXT, 'dirty': False, 'folder': '/work/my tree',
                                            'mark': 'worktree fingerprint'}
                self.finish_review(f'APPROVED {self.NEXT}')
                approval = review_links.approved_commits()['%13']['%12']
                self.assertEqual((approval['commit'], approval['folder'], approval['repo']),
                                 (self.NEXT, '/work/my tree', None))
                self.assertNotIn('approved_repo', self.links()[0])

    def test_the_request_saves_the_repository_read_before_delivery(self):
        # Another repository takes the folder path while the request is delivered: the saved identity is the one
        # read with the scope that named the commit and folder, before the send.
        other = {**self.REPO, 'ino': self.REPO['ino'] + 1}
        self.bind()
        self.repos['/work/my tree'] = self.REPO
        self.send.side_effect = lambda *args, **kwargs: self.repos.update({'/work/my tree': other})
        self.request_review()
        self.send.side_effect = None
        self.assertTrue(self.send.called)
        self.assertEqual(self.links()[0]['review_repo'], self.REPO)
        self.finish_review(f'APPROVED {self.HASH}')
        self.assertIsNone(review_links.approved_commits()['%13']['%12']['repo'])

    def test_a_request_whose_repository_cannot_be_read_saves_no_repository(self):
        self.bind()
        self.request_review()  # self.repos has no entry: the identity is unreadable
        self.assertNotIn('review_repo', self.links()[0])
        self.repos['/work/my tree'] = self.REPO  # readable later does not count: the request did not see it
        self.finish_review(f'APPROVED {self.HASH}')
        self.assertIsNone(review_links.approved_commits()['%13']['%12']['repo'])

    def test_approval_of_uncommitted_work_is_forwarded_but_not_recorded_as_an_approved_commit(self):
        self.bind()
        self.request_review()
        self.finish_review(f'APPROVED {self.HASH}')
        self.assertEqual(self.links()[0]['approved_commit'], self.HASH)
        self.bind(dirty=True)
        self.request_through_resume()  # B1267: only resume asks for a review of uncommitted work
        self.finish_review(f'APPROVED {self.HASH}')
        text = self.send.call_args.args[1]
        self.assertIn(f'(%12) for commit {self.HASH} and its uncommitted changes:', text)
        self.assertIn('Tether asks the reviewer to confirm that commit.', text)
        self.assertNotIn('rev-parse HEAD', text)
        self.assertEqual(review_links._relay_source(text), 'review-feedback')
        self.assertNotIn('approved_commit', self.links()[0])
        self.assertEqual(review_links.approved_commits(), {})

    def test_approval_for_an_older_commit_is_not_forwarded_and_the_new_commit_is_reviewed(self):
        self.bind()
        self.request_review()
        self.head = self.NEXT  # the worker committed while the reviewer read the old commit
        self.finish_review(f'APPROVED {self.HASH}')
        self.assertEqual(self.send.call_count, 1)  # nothing reached the worker
        link = self.links()[0]
        self.assertEqual((link['stale_commit'], link['stale_rounds']), (self.HASH, 1))
        self.assertFalse(link['awaiting'])
        self.assertNotIn('approved_turn', link)
        self.assertNotIn('approved_commit', link)
        self.assertNotIn('rounds', link)
        self.observe()
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertIn(f'Commit under review: {self.NEXT} in', self.send.call_args.args[1])
        self.assertIn(f'Your approval of {self.HASH[:12]} was not forwarded: this tab is not at that commit. '
                      f'{DEFERRED_RULE}Its last reply:', self.send.call_args.args[1])
        link = self.links()[0]
        self.assertEqual(link['review_commit'], self.NEXT)
        self.assertNotIn('stale_commit', link)
        self.finish_review(f'APPROVED {self.NEXT}')
        self.assertEqual(self.send.call_args.args[0], self.worker)
        self.assertIn(f'for commit {self.NEXT}:', self.send.call_args.args[1])
        self.assertEqual(self.links()[0]['approved_commit'], self.NEXT)
        self.assertNotIn('stale_rounds', self.links()[0])

    def test_later_findings_or_stale_approval_clear_every_approval_field(self):
        for verdict in ('The lock is not released.', f'APPROVED {self.HASH}', f'APPROVED {self.NEXT}'):
            with self.subTest(verdict=verdict):
                self.add()
                self.send.reset_mock(side_effect=True)
                self.bind()
                self.request_review()
                self.finish_review(f'APPROVED {self.HASH}')
                approved = review_links.approved_commits()['%13']['%12']
                self.assertEqual(approved['commit'], self.HASH)
                self.assertTrue(review_links.claim_approval(
                    '%13', '%12', {k: v for k, v in approved.items() if k != 'used'}, MAX_APPROVAL_AGE))
                self.assertIn('approved_folder', self.links()[0])

                self.bind(self.NEXT)
                self.request_review()
                if verdict == f'APPROVED {self.NEXT}':
                    self.send.side_effect = lambda entry, text, state: (
                        setattr(self, 'head', self.HASH) if entry is self.worker else None)
                self.finish_review(verdict)
                self.assertFalse(set(review_links.APPROVAL_FIELDS) & self.links()[0].keys())
                self.assertEqual(review_links.approved_commits(), {})

    def test_findings_clear_the_approval_but_keep_a_claim_made_during_delivery(self):
        self.bind()
        self.request_review()
        self.finish_review(f'APPROVED {self.HASH}')
        expected = review_links.approved_commits()['%13']['%12']
        expected.pop('used')
        self.bind(self.NEXT)
        self.request_review()
        claim = Mock(wraps=review_links.claim_approval)
        claimed_at = expected['at'] + 1

        def send(entry, text, state):
            if entry is self.worker:
                with own_time(review_links, time=lambda: claimed_at):
                    self.assertTrue(claim('%13', '%12', expected, MAX_APPROVAL_AGE))

        self.send.side_effect = send
        self.finish_review(FINDINGS)
        claim.assert_called_once()
        self.assertFalse(set(review_links.APPROVAL_FIELDS) & self.links()[0].keys())
        self.assertEqual(json.loads(self.used_file.read_text()),
                         [[expected['commit'], expected['request'], claimed_at]])

    def test_approval_that_names_another_commit_is_not_forwarded(self):
        self.bind()
        self.request_review()
        self.finish_review(f'APPROVED {self.NEXT}: looks right')  # the tab never left HASH
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.links()[0]['stale_commit'], self.NEXT)
        self.observe()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertIn(f'Your approval of {self.NEXT[:12]} was not forwarded', self.send.call_args.args[1])

    def test_findings_for_an_older_commit_still_reach_the_worker(self):
        self.bind()
        self.request_review()
        self.head = self.NEXT
        self.finish_review('The lock is not released.')
        self.assertEqual(self.send.call_args.args[0], self.worker)
        self.assertIn('Feedback from the reviewer tab (%12)', self.send.call_args.args[1])
        self.assertEqual(self.links()[0]['rounds'], 1)

    def test_approval_must_name_the_commit_right_after_approved(self):
        # Review round 1, findings 1 and 3: a wrong hash of letters only, a hash later in the line, or no hash.
        # Review round 6, finding 3: a short hash can match two commits, so only the full hash names the commit.
        short = 'Your approval was not forwarded: it did not name the full commit hash right after APPROVED. '
        cases = {'APPROVED deadbeefcafe': short, f'APPROVED {self.HASH[:12]}': short, f'APPROVED {self.HASH[:39]}': short,
                 f'APPROVED {self.NEXT}': f'Your approval of {self.NEXT[:12]} was not forwarded: this tab is not at that commit. ',
                 f'APPROVED for the older commit {self.NEXT[:12]}':
                     'Your approval was not forwarded: it did not name the full commit hash right after APPROVED. ',
                 'APPROVED': 'Your approval was not forwarded: it did not name the full commit hash right after APPROVED. ',
                 f'APPROVED. I read {self.HASH[:12]}.':
                     'Your approval was not forwarded: it did not name the full commit hash right after APPROVED. '}
        for reply, note in cases.items():
            with self.subTest(reply=reply):
                self.add()
                self.send.reset_mock()
                self.bind()
                self.request_review()
                self.finish_review(reply)
                self.assertEqual(self.send.call_count, 1)  # nothing reached the worker
                self.assertNotIn('approved_commit', self.links()[0])
                self.assertEqual(self.links()[0]['stale_rounds'], 1)
                self.observe()
                self.assertEqual(self.send.call_args.args[0], self.reviewer)
                self.assertIn(note + EMPTY_REQUEST + DEFERRED_RULE + 'Its last reply:', self.send.call_args.args[1])

    def test_latest_reply_of_a_stalled_bound_review_needs_the_commit_and_is_never_commit_proof(self):
        # Review round 1, finding 3 and round 2, finding 2: "Send latest reply" has no transcript anchor. The reply
        # may answer an earlier request (for example a review of the same commit with uncommitted changes).
        for reply, forwarded in (('APPROVED', False), (f'APPROVED {self.HASH}', True)):
            with self.subTest(reply=reply):
                self.add()
                self.bind()
                self.reply.return_value = reply
                request_id = self.stall_review()
                self.assertEqual(self.links()[0]['review_commit'], self.HASH)
                self.assertTrue(self.links()[0]['review_clean'])
                review_links.resume_stalled('%13', '%12', request_id, 'latest',
                                            last_reply=self.reply, reviewer_entry=self.reviewer)
                self.send.reset_mock()
                self.observe(**{'%12': 'Idle'})
                self.assertNotIn('approved_commit', self.links()[0])
                self.assertEqual(review_links.approved_commits(), {})
                if forwarded:
                    self.assertEqual(self.send.call_args.args[0], self.worker)
                    self.assertIn(f'for commit {self.HASH}:', self.send.call_args.args[1])
                else:
                    self.send.assert_not_called()
                    self.assertEqual(self.links()[0]['stale_commit'], '')

    def test_bound_approval_waits_until_a_working_claude_worker_is_idle(self):
        # Review round 1, finding 4: a working tab can commit before it reads a queued approval.
        self.worker['agent'] = 'claude'
        self.bind()
        self.request_review()
        self.commit = Mock(side_effect=lambda entry: self.head)
        self.reply.return_value = self.anchored_reply = f'APPROVED {self.HASH}'
        self.observe(**{'%12': 'Working'})
        self.observe(**{'%12': 'Idle', '%13': 'Working'})
        self.observe()
        self.assertEqual(self.send.call_count, 1)  # the approval is not queued into the running turn
        self.commit.assert_not_called()
        self.assertTrue(self.links()[0]['awaiting'])
        self.head = self.NEXT  # the running turn committed
        self.observe(**{'%13': 'Idle'})
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.links()[0]['stale_commit'], self.HASH)
        self.assertNotIn('approved_commit', self.links()[0])
        self.observe()
        self.assertIn(f'Commit under review: {self.NEXT} in', self.send.call_args.args[1])

    def test_turn_that_starts_during_the_commit_read_holds_the_approval(self):
        # Review round 3, finding 2: idle at the first check, working when the commit read returns.
        self.worker['agent'] = 'claude'
        self.bind()
        self.request_review()
        live = {'state': 'Idle'}
        def read_commit(entry):
            live['state'] = 'Working'  # the user sends a prompt while git runs
            return self.head
        self.commit = read_commit
        self.fresh = lambda entry: dict(live)
        self.finish_review(f'APPROVED {self.HASH}')
        self.observe()
        self.assertEqual(self.send.call_count, 1)  # only the request: the approval waits
        self.assertTrue(self.links()[0]['awaiting'])
        self.assertNotIn('approved_commit', self.links()[0])

    def test_commit_that_moves_before_delivery_gets_a_review_of_the_new_commit(self):
        # Review round 4, finding 3: HEAD moved during the fresh state read. The text for the old commit went out,
        # and the review counted as complete with no review of the new commit.
        self.bind()
        self.request_review()
        request_id = self.links()[0]['request_id']
        def fresh(entry):
            self.head = self.NEXT
            return {'state': 'Idle'}
        self.fresh = fresh
        self.finish_review(f'APPROVED {self.HASH}')
        self.assertEqual(self.send.call_args.args[0], self.worker)
        link = self.links()[0]
        self.assertNotIn('approved_turn', link)
        self.assertNotIn('approved_commit', link)
        self.assertEqual((link['stale_commit'], link['stale_rounds']), (self.HASH, 1))
        self.assertEqual(self.send.call_count, 2)  # approval and request only
        self.assertEqual(link['stale_correction'],
                         dict(commit=self.HASH, now=self.NEXT, request=request_id, requested=False))
        self.fresh = None
        self.anchored_reply = None
        self.observe(elapsed=review_links.SEND_GAP - 1)
        self.assertEqual(self.send.call_count, 3)
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        request = self.send.call_args.args[1]
        self.assertIn(f'Commit under review: {self.NEXT} in', request)
        # Review round 5, finding 1: the approval did reach the tab; the request must not say it was not forwarded.
        self.assertIn(f'Your approval of {self.HASH[:12]} reached the tab after it had moved to another commit, so it '
                      f'does not count for the current work. {DEFERRED_RULE}Its last reply:', request)
        self.assertNotIn('was not forwarded', request)
        self.assertNotIn('stale_delivered', self.links()[0])
        self.observe(elapsed=1)
        self.send.assert_called_with(self.worker,
            f'[Tether review] Correction: the approval above is for commit {self.HASH} only. '
            f'This tab is now at {self.NEXT}. Do not push, deploy or merge on that approval. '
            'Tether asked the reviewer to review the current commit.', 'Idle')
        self.assertNotIn('stale_correction', self.links()[0])
        self.assertEqual(self.links()[0]['stale_rounds'], 1)
        self.observe()
        self.assertEqual(self.send.call_count, 4)

    def test_commit_unreadable_after_delivery_asks_for_confirmation(self):
        for failure in (None, subprocess.TimeoutExpired('git', 5)):
            with self.subTest(failure=failure):
                self.add()
                self.send.reset_mock()
                self.bind()
                self.request_review()
                self.commit = Mock(side_effect=[self.HASH, failure])
                self.finish_review(f'APPROVED {self.HASH}')
                self.assertEqual(self.send.call_count, 2)
                self.assertEqual(self.send.call_args.args[0], self.worker)
                self.assertEqual(review_links.approved_commits(), {})

                scope = self.scope
                self.scope = lambda entry: None
                with own_time(review_links, time=lambda: 1000):
                    self.observe()  # the retry waits for a readable scope
                self.assertEqual(self.send.call_count, 3)
                self.send.assert_called_with(self.worker,
                    f'[Tether review] Correction: the approval above is for commit {self.HASH} only. '
                    "Tether could not read this tab's commit after the approval, so the approval cannot be checked. "
                    'Do not push, deploy or merge on that approval. Wait for the next review.', 'Idle')
                self.scope = scope  # git can read the same commit again
                with own_time(review_links, time=lambda: 1002):
                    self.observe()
                self.assertEqual(self.send.call_count, 4)
                self.assertEqual(self.send.call_args.args[0], self.reviewer)
                text = self.send.call_args.args[1]
                self.assertIn(f'Commit under review: {self.HASH} in', text)
                self.assertIn(f'Your approval of {self.HASH[:12]} reached the tab. Tether could not read the tab\'s '
                              'commit after delivery. Review the current commit and confirm it if it passes.', text)
                self.assertNotIn('moved to another commit', text)

    def test_commit_unreadable_after_delivery_at_the_round_limit_asks_the_user(self):
        self.bind()
        self.request_review()
        for _ in range(review_links.MAX_ROUNDS):
            self.commit = Mock(side_effect=[self.HASH, None])
            self.finish_review(f'APPROVED {self.HASH}')
            self.observe()
        self.assertEqual(self.send.call_count, 3 * review_links.MAX_ROUNDS)
        self.assertEqual(self.send.call_args.args[0], self.worker)
        text = self.send.call_args.args[1]
        self.assertTrue(text.endswith('The review is paused: Mak decides.'))
        self.assertEqual(review_links.paused(), {'%13': ['%12']})
        self.alert.assert_called_once_with('Review needs you',
            '“Fix the bug”: 3 approvals in a row could not be verified for the current commit. '
            'Tether could not read the tab\'s commit for the latest approval. Answer in that tab to restart reviews.',
            '%13')
        self.turn_source = lambda entry: (review_links._relay_source(text), None, None)
        self.observe(**{'%13': 'Working'})
        self.observe(**{'%13': 'Idle'})
        self.assertEqual(self.links()[0]['stale_rounds'], review_links.MAX_ROUNDS)
        self.assertTrue(self.links()[0]['paused'])
        self.assertNotIn('restart', self.links()[0])

    def test_correction_uses_each_workers_send_and_transcript_rules(self):
        for agent in ('claude', 'codex', 'antigravity'):
            with self.subTest(agent=agent):
                self.add(agent=agent)
                self.bind()
                self.worker['agent'] = agent
                self.request_review()
                self.commit = Mock(side_effect=[self.HASH, self.NEXT])
                self.finish_review(f'APPROVED {self.HASH}')
                rows = self.rows()
                cap = next(row for row in rows if row.get('cap'))
                self.set_counts(cap, '%12', rounds=2, stale_rounds=1)
                self.file.write_text(json.dumps(rows))
                approved = self.send.call_count
                self.head = self.NEXT
                self.anchored_reply = None
                self.observe(**{'%13': 'Working'})
                if agent == 'claude':
                    self.assertEqual(self.send.call_count, approved + 1)
                    self.assertEqual(self.send.call_args.args[2], 'Working')
                    self.assertTrue(self.send.call_args.args[1].endswith('Wait for the next review.'))
                else:
                    self.assertEqual(self.send.call_count, approved)
                    self.observe(**{'%13': 'Idle'})
                    self.assertEqual(self.send.call_count, approved + 2)
                    self.assertEqual(self.send.call_args.args[2], 'Idle')
                text = self.send.call_args.args[1]
                entry = self.worker
                if agent == 'claude':
                    records = [{'type': 'attachment', 'attachment': {'type': 'queued_command', 'prompt': text}},
                               ASSISTANT]
                elif agent == 'codex':
                    records = [codex('user', text), codex('assistant', 'Done')]
                else:
                    records = [
                        dict(type='USER_INPUT', step_index=1, content=f'<USER_REQUEST>{text}</USER_REQUEST>'),
                        dict(type='AGENT_RESPONSE', step_index=2, content='Done'),
                    ]
                records[0] = legacy_prompt(records[0])
                with patch.object(server, 'notification_records', return_value=records):
                    self.assertEqual(server.review_turn_source(entry)[0], 'review-correction')
                    self.turn_source = server.review_turn_source
                    self.observe(**{'%13': 'Working'})
                    self.observe(**{'%13': 'Idle'})
                    self.observe()
                    self.turn_source = None
                link = self.links()[0]
                self.assertEqual((link['rounds'], link['stale_rounds']), (2, 1))
                for key in ('stale_correction', 'restart', 'feedback_turn', 'review_prompts'):
                    self.assertNotIn(key, link)
                self.assertEqual(self.send.call_count, approved + 2)

    def test_unmatched_correction_turn_does_not_block_later_reviews(self):
        # Antigravity gives no prompt start time, so a correction turn can end with the source read as 'user'.
        for agent in ('antigravity', 'codex'):
            with self.subTest(agent=agent):
                self.add(agent=agent)
                self.bind()
                self.worker['agent'] = agent
                self.request_review()
                self.commit = Mock(side_effect=[self.HASH, self.NEXT])
                self.finish_review(f'APPROVED {self.HASH}')
                self.head = self.NEXT
                self.anchored_reply = None
                self.observe(elapsed=0)
                self.observe()
                self.assertTrue(self.send.call_args.args[1].startswith('[Tether review] Correction'))
                self.turn_source = lambda entry: ('user', None, None)
                self.observe(**{'%13': 'Working'})
                self.observe(**{'%13': 'Idle'})
                self.assertFalse(any(marker[0] == 'review-correction'
                                     for marker in self.links()[0].get('review_prompts', ())))
                self.turn_source = None
                self.finish_review('Needs a regression test.')
                before = self.send.call_count
                self.head = 'c3' * 20  # B1267: the fix turn commits
                for state in ('Working', 'Idle', 'Working', 'Idle'):
                    self.observe(**{'%13': state})
                sent = [call.args[0]['id'] for call in self.send.call_args_list[before:]]
                self.assertIn('%12', sent)  # the fix turn is reviewed again

    def test_newer_verdict_retires_a_pending_correction(self):
        for reply in (f'APPROVED {self.NEXT}', 'The race still exists.'):
            with self.subTest(reply=reply):
                self.add()
                self.bind()
                self.request_review()
                self.commit = Mock(side_effect=[self.HASH, self.NEXT])
                self.finish_review(f'APPROVED {self.HASH}')
                self.head = self.NEXT
                self.commit = lambda entry: self.head
                self.observe(elapsed=0)  # send the new request while the worker's send gap still applies
                self.assertTrue(self.links()[0]['stale_correction']['requested'])
                self.anchored_reply = reply
                self.observe()  # both could be sent now; the verdict supersedes the correction
                self.assertEqual(self.send.call_args.args[0], self.worker)
                self.assertIn(reply, self.send.call_args.args[1])
                self.assertNotIn('stale_correction', self.links()[0])
                self.observe()
                self.assertEqual(self.send.call_count, 4)
                self.send.reset_mock()

    def test_pending_correction_send_checks_the_link_after_reading_status(self):
        self.bind()
        self.request_review()
        self.commit = Mock(side_effect=[self.HASH, None])
        self.finish_review(f'APPROVED {self.HASH}')
        self.scope = lambda entry: None

        def stopped(entry):
            # The worker status read for the correction comes after the normal review step.
            if self.status.call_count == 3:
                review_links.remove('%13', '%12')
            return {'state': 'Idle'}

        self.status.reset_mock()
        self.status.side_effect = stopped
        self.observe()
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(review_links.reviewed_by(), {})

    def test_overlapping_ticks_cannot_deliver_the_same_correction(self):
        self.bind()
        self.request_review()
        self.commit = Mock(side_effect=[self.HASH, None])
        self.finish_review(f'APPROVED {self.HASH}')
        self.scope = lambda entry: None

        def overlap(entry, text, state):
            self.send.side_effect = None
            self.observe()

        self.send.side_effect = overlap
        self.observe()
        self.assertEqual(self.send.call_count, 3)
        self.assertNotIn('stale_correction', self.links()[0])
        self.assertEqual(self.links()[0]['stale_rounds'], 1)

    def test_unconfirmed_correction_stays_pending_without_retry(self):
        self.bind()
        self.request_review()
        self.commit = Mock(side_effect=[self.HASH, None])
        self.finish_review(f'APPROVED {self.HASH}')
        self.scope = lambda entry: None
        correction = self.links()[0]['stale_correction']
        self.send.reset_mock()
        failure = DeliveryUncertain()
        self.send.side_effect = [failure, None]
        self.observe()
        self.observe()
        self.send.assert_called_once()
        self.assertTrue(self.send.call_args.args[1].startswith('[Tether review] Correction:'))
        link, = self.links()
        self.assertEqual(link['stale_correction'], correction)
        self.assertEqual(link['delivery_error'], {'pane': '%13', 'message': str(failure)})
        self.alert.assert_called_once()
        self.assertIn(str(failure), self.alert.call_args.args[1])

    def test_sanitizer_drops_malformed_stale_corrections(self):
        valid = dict(commit=self.HASH, now=self.NEXT, request='1234abcd', requested=False)
        row = self.links()[0]
        for correction in ([], dict(valid, now=self.HASH), dict(valid, now=self.NEXT[:12]),
                           dict(valid, commit=123), dict(valid, request='bad'), dict(valid, requested=1),
                           {key: value for key, value in valid.items() if key != 'now'}):
            with self.subTest(correction=correction):
                self.assertNotIn('stale_correction', review_links._sanitize(dict(row, stale_correction=correction)))
        self.assertEqual(review_links._sanitize(dict(row, stale_correction=valid))['stale_correction'], valid)

    def test_unbound_approval_that_names_a_commit_needs_a_readable_commit(self):
        # Review round 5, finding 2: the request was not bound and git cannot read HEAD at the reply.
        self.scope = lambda entry: None
        self.commit = Mock(return_value=None)
        self.request_review()
        self.finish_review(f'APPROVED {self.HASH}')
        for _ in range(review_links.VERIFY_TICKS):
            self.observe()
        self.assertTrue(all(call.args[0] == self.reviewer for call in self.send.call_args_list))  # never the worker
        self.assertIn(f'Your approval of {self.HASH[:12]} was not forwarded because Tether could not read the tab\'s '
                      'commit. Check the current commit before approving this review.', self.send.call_args.args[1])
        self.add()
        self.send.reset_mock()
        self.request_review()
        self.finish_review('APPROVED')  # names no commit: forwarded as before
        self.assertEqual(self.send.call_args.args[0], self.worker)

    def test_tree_that_became_dirty_during_the_review_gives_no_proof(self):
        # Review round 5, finding 3: clean at the request, edited during the review, HEAD in place.
        self.bind()
        self.request_review()
        self.scope = lambda entry: {'commit': self.HASH, 'dirty': True, 'folder': '/work/my tree', 'rules': True}
        self.finish_review(f'APPROVED {self.HASH}')
        self.assertEqual(self.send.call_args.args[0], self.worker)
        self.assertNotIn('approved_commit', self.links()[0])
        for unknown in (lambda entry: None, lambda entry: {'commit': self.HASH}, Mock(side_effect=OSError('git'))):
            with self.subTest(scope=unknown):
                self.add()
                self.bind()
                self.request_review()
                self.scope = unknown  # a status that cannot be read is not clean
                self.finish_review(f'APPROVED {self.HASH}')
                self.assertNotIn('approved_commit', self.links()[0])

    def test_one_failed_read_does_not_lose_the_confirmation_of_the_commit(self):
        # Review round 5, finding 4.
        for short_turn in (False, True):
            with self.subTest(short_turn=short_turn):
                self.add()
                self.bind(dirty=True)
                self.request_through_resume()  # B1267: only resume asks for uncommitted work
                self.finish_review(f'APPROVED {self.HASH}')
                count = self.send.call_count
                self.bind(self.NEXT)
                working, fails = self.scope, [True]
                self.scope = lambda entry: None if fails and fails.pop() else working(entry)
                if short_turn:
                    self.reply.return_value = 'Committed.'
                    self.observe()
                else:
                    self.request_review()
                self.assertEqual(self.send.call_count, count)  # the first read failed
                self.assertEqual(self.links()[0]['approved_dirty'], self.HASH)
                self.observe()
                self.observe()
                self.assertEqual(self.send.call_count, count + 1)
                self.assertIn(f'You approved this work as commit {self.HASH[:12]} plus', self.send.call_args.args[1])

    def test_status_timeout_does_not_lose_the_confirmation_of_the_commit(self):
        # Review round 6, finding 1: HEAD was readable and the status was not; that counted as dirty.
        self.bind(dirty=True)
        self.request_through_resume()  # B1267: only resume asks for uncommitted work
        self.finish_review(f'APPROVED {self.HASH}')
        count = self.send.call_count
        self.bind(self.NEXT)
        clean, fails = self.scope, [True]
        self.scope = lambda entry: {**clean(entry), 'dirty': None} if fails and fails.pop() else clean(entry)
        self.request_review()
        self.assertEqual(self.send.call_count, count)
        self.assertEqual(self.links()[0]['approved_dirty'], self.HASH)
        self.observe()
        self.observe()
        self.assertEqual(self.send.call_count, count + 1)
        self.assertIn(f'You approved this work as commit {self.HASH[:12]} plus', self.send.call_args.args[1])

    def test_unknown_status_is_never_clean(self):
        self.bind(dirty=None)
        self.request_review()
        self.assertIn(f"Commit under review: {self.HASH} in '/work/my tree' (Tether could not read the status of its "
                      'files). ', self.send.call_args.args[1])
        self.assertFalse(self.links()[0]['review_clean'])
        self.finish_review(f'APPROVED {self.HASH}')
        self.assertEqual(self.send.call_args.args[0], self.worker)
        self.assertNotIn('approved_commit', self.links()[0])

    def test_proof_read_at_another_commit_gives_no_proof(self):
        # The pre-send scope agrees with HEAD. Only the post-send proof read sees a different commit.
        self.bind()
        self.request_review()
        before = self.scope(self.worker)
        self.scope = Mock(side_effect=[before, dict(before, commit=self.NEXT)])
        self.finish_review(f'APPROVED {self.HASH}')
        self.assertEqual(self.send.call_args.args[0], self.worker)
        self.assertNotIn('approved_commit', self.links()[0])

    def test_link_removed_during_the_scope_read_sends_no_request(self):
        # Review round 5, finding 5.
        def scope(entry):
            review_links.remove('%13', '%12')
            return {'commit': self.HASH, 'dirty': False, 'folder': '/work', 'rules': False}
        self.scope = scope
        self.request_review()
        self.observe()
        self.send.assert_not_called()
        self.assertEqual(self.links(), [])

    def test_hold_during_scope_read_prevents_request_and_keeps_the_turn(self):
        self.bind(self.NEXT)
        read = self.scope

        def scope(entry):
            review_links.hold('%13', '%12')
            return read(entry)

        self.scope = scope
        self.request_review()
        self.send.assert_not_called()
        self.assertTrue(self.links()[0]['seen_working'])
        self.assertEqual(review_links.held(), {'%13': ['%12']})
        self.scope = read
        self.assertTrue(review_links.resume('%13', '%12'))
        self.observe()
        self.observe()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)

    def test_hold_preserves_approval_follow_up_until_resume(self):
        self.bind()
        self.request_review()
        self.finish_review(f'APPROVED {self.HASH}')
        self.anchored_reply = None
        self.send.reset_mock()
        self.assertTrue(review_links.hold('%13', '%12'))
        self.head = self.NEXT
        self.reply.return_value = 'Committed the follow-up.'
        self.scope = Mock(wraps=self.scope)
        self.observe()
        self.observe()
        self.send.assert_not_called()
        self.scope.assert_not_called()
        self.assertTrue(self.links()[0]['approved_turn'])
        self.assertTrue(review_links.resume('%13', '%12'))
        self.observe()
        self.observe()
        self.send.assert_called_once()
        self.assertIn(f'Commit under review: {self.NEXT}', self.send.call_args.args[1])
        self.assertEqual(self.links()[0]['approved_commit'], self.HASH)

    def test_hold_during_approval_follow_up_keeps_the_completion_pending(self):
        self.bind()
        self.request_review()
        self.finish_review(f'APPROVED {self.HASH}')
        self.send.reset_mock()
        self.head = self.NEXT
        self.reply.return_value = 'Committed the follow-up.'
        read = self.scope
        self.turn_source = Mock(return_value='review-feedback')

        def scope(entry):
            review_links.hold('%13', '%12')
            return read(entry)

        self.scope = scope
        self.observe()
        self.send.assert_not_called()
        self.assertTrue(self.links()[0]['approved_turn'])
        self.scope = read
        self.turn_source.return_value = 'review-notice'
        self.reply.return_value = f'APPROVED {self.HASH}'  # The notice supplies no new reply to the follow-up.
        self.observe()
        self.assertTrue(review_links.resume('%13', '%12'))
        self.observe()
        self.send.assert_called_once()
        self.assertIn(f'Commit under review: {self.NEXT}', self.send.call_args.args[1])

    def test_hold_after_delivery_does_not_queue_the_delivered_work_again(self):
        self.turn_source = Mock(return_value='background')
        apply_step = review_links._apply_step

        def apply_after_hold(*args):
            self.assertTrue(review_links.hold('%13', '%12'))
            return apply_step(*args)

        self.observe(**{'%13': 'Working'})
        with patch.object(review_links, '_apply_step', side_effect=apply_after_hold):
            self.observe(**{'%13': 'Idle'})
        self.send.assert_called_once()
        self.assertTrue(self.links()[0].get('awaiting'))
        self.assertEqual(review_links.held(), {'%13': ['%12']})
        self.finish_review(FINDINGS)
        self.send.reset_mock()
        self.assertTrue(review_links.resume('%13', '%12'))
        self.observe()
        self.send.assert_not_called()

    def test_work_approved_while_uncommitted_is_reviewed_again_when_the_tab_commits_it(self):
        # Agents usually commit after the approval. That commit has no approval, so auto-merge finds nothing.
        self.bind(dirty=True)
        self.request_through_resume()  # B1267: only resume asks for uncommitted work
        self.finish_review(f'APPROVED {self.HASH}')
        self.assertIn('The review is complete. It covered uncommitted changes, so no commit is approved yet: commit '
                      'the work in this turn, and Tether asks the reviewer to confirm that commit. Do the next step',
                      self.send.call_args.args[1])
        self.assertEqual(self.links()[0]['approved_dirty'], self.HASH)
        self.bind(self.NEXT)  # the follow-up turn commits: a new commit and a clean tree
        self.request_review()
        text = self.send.call_args.args[1]
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertIn(f'Commit under review: {self.NEXT} in', text)
        self.assertIn(f'You approved this work as commit {self.HASH[:12]} plus uncommitted changes. The tab has '
                      'committed since: check that this commit holds that work and nothing else. '
                      f'{DEFERRED_RULE}Its last reply:', text)
        self.finish_review(f'APPROVED {self.NEXT}')
        link = self.links()[0]
        self.assertEqual(link['approved_commit'], self.NEXT)
        self.assertNotIn('approved_dirty', link)
        self.assertNotIn('confirm_commit', link)
        self.assertNotIn('uncommitted changes', self.send.call_args.args[1])
        count = self.send.call_count
        self.request_review()  # the follow-up leaves the approved work as it was
        self.assertEqual(self.send.call_count, count)

    def test_clean_approval_then_new_commit_requests_review_on_normal_and_short_turns(self):
        for short in (False, True):
            with self.subTest(short=short):
                self.add()
                self.bind()
                self.request_review()
                self.finish_review(f'APPROVED {self.HASH}')
                count = self.send.call_count
                self.bind(self.NEXT)
                if short:
                    self.reply.return_value = 'Committed.'
                    self.observe()
                    self.observe()
                else:
                    self.request_review()
                self.assertEqual(self.send.call_count, count + 1)
                self.assertEqual(self.send.call_args.args[0], self.reviewer)
                self.assertIn(f'Commit under review: {self.NEXT}', self.send.call_args.args[1])
                self.assertNotIn('You approved this work as commit', self.send.call_args.args[1])

    def test_edit_during_approval_delivery_is_reviewed_at_its_commit(self):
        self.bind(mark='before delivery')
        live = self.scope(self.worker)
        self.scope = lambda entry: live
        self.request_review()

        def send(entry, text, state):
            if entry == self.worker:
                live.update(dirty=True, mark='after delivery')

        self.send.side_effect = send
        self.finish_review(f'APPROVED {self.HASH}')
        self.assertNotIn('approved_commit', self.links()[0])
        self.request_review()
        self.assertEqual(self.send.call_count, 2)  # B1267: the edit asks nothing until the worker commits it
        live.update(commit=self.NEXT, dirty=False, mark='committed')
        self.request_review()
        self.assertEqual(self.send.call_count, 3)
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertIn(f'Commit under review: {self.NEXT}', self.send.call_args.args[1])

    def test_late_push_only_turn_checks_scope_once_and_clears_follow_up(self):
        self.bind()
        self.request_review()
        self.finish_review(f'APPROVED {self.HASH}')
        finish = self.links()[0]['approved_state']['at']
        self.turn_source = Mock(return_value=('user', finish - 1, finish))
        self.scope = Mock(wraps=self.scope)
        for _ in range(review_links.VERIFY_TICKS * 2):
            self.observe()
        self.scope.assert_not_called()
        self.assertTrue(self.links()[0]['approved_turn'])  # kept for a follow-up turn that starts later
        self.assertEqual(self.send.call_count, 2)
        # It finishes between polls, keeps the same reply text, and only pushes.
        self.turn_source.return_value = ('review-feedback', finish + 1, finish + 2)
        self.observe()
        self.observe()
        self.scope.assert_called_once()
        self.assertEqual(self.send.call_count, 2)
        self.assertNotIn('approved_turn', self.links()[0])
        self.assertEqual(self.links()[0]['follow_up_checked_at'], finish + 2)
        self.bind(self.NEXT)
        self.request_review()  # the next turn commits and is reviewed as usual
        self.assertEqual(self.send.call_count, 3)
        self.assertEqual(self.send.call_args.args[0], self.reviewer)

    def test_untimed_review_notice_checks_scope_once_and_keeps_follow_up(self):
        self.bind()
        self.request_review()
        self.finish_review(f'APPROVED {self.HASH}')
        self.turn_source = Mock(return_value='review-notice')
        self.reply.return_value = 'Handled a review notice.'
        self.scope = Mock(wraps=self.scope)
        self.observe()
        self.observe()
        self.scope.assert_called_once()
        self.assertTrue(self.links()[0]['approved_turn'])

        self.turn_source.return_value = 'review-feedback'
        self.reply.return_value = 'Pushed the approved commit.'
        self.observe()
        self.assertEqual(self.scope.call_count, 2)
        self.assertNotIn('approved_turn', self.links()[0])
        self.assertEqual(self.send.call_count, 2)

    def test_follow_up_detects_changes_in_the_approved_folder(self):
        self.bind()
        self.request_review()
        self.finish_review(f'APPROVED {self.HASH}')
        bound = self.scope(self.worker)
        other = dict(bound, commit='c' * 40, folder='/work/other')
        self.scope = lambda entry: bound if entry.get('review_folder') == bound['folder'] else other
        self.request_review()
        self.assertEqual(self.send.call_count, 2)

        # Only the approved folder changed. The request names that folder.
        self.bind('c3' * 20)  # B1267: a request needs a new commit
        self.request_review()
        self.finish_review(f'APPROVED {"c3" * 20}')
        bound = dict(bound, commit=self.NEXT)
        other = dict(other, commit=self.HASH)
        self.scope = lambda entry: bound if entry.get('review_folder') == bound['folder'] else other
        self.reviewer['writable'] = False
        self.request_review()
        self.assertEqual(self.send.call_count, 4)
        self.reviewer['writable'] = True
        self.observe()
        self.assertEqual(self.send.call_count, 5)
        self.assertIn(f"Commit under review: {self.NEXT} in '/work/my tree'", self.send.call_args.args[1])

    def test_clean_approval_then_dirty_tree_requests_review(self):
        self.bind()
        self.request_review()
        self.finish_review(f'APPROVED {self.HASH}')
        count = self.send.call_count
        self.bind(dirty=True)
        self.request_through_resume()  # B1267: only resume asks for uncommitted work
        self.assertEqual(self.send.call_count, count + 1)
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertIn(f"Commit under review: {self.HASH} in '/work/my tree' plus uncommitted changes",
                      self.send.call_args.args[1])

    def test_dirty_approval_then_further_edit_requests_review(self):
        self.bind(dirty=True, mark='approved tree')
        self.work_mark = Mock(return_value='unchanged empty-turn mark')
        self.request_review()
        self.finish_review(f'APPROVED {self.HASH}')
        count = self.send.call_count
        self.bind(dirty=True, mark='edited tree')
        self.request_through_resume()  # B1267: only resume asks for uncommitted work
        self.assertEqual(self.send.call_count, count + 1)
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertIn(f'Commit under review: {self.HASH}', self.send.call_args.args[1])
        self.assertNotIn('You approved this work as commit', self.send.call_args.args[1])

    def test_saved_approval_with_an_old_mark_still_tracks_the_commit(self):
        for moved in (False, True):
            with self.subTest(moved=moved):
                self.add()
                self.bind(dirty=True)
                self.request_through_resume()  # B1267: only resume asks for uncommitted work
                self.finish_review(f'APPROVED {self.HASH}')
                rows = self.rows()
                link = next(row for row in rows if 'reviewer' in row)
                link['approved_state'] = dict(commit=self.HASH, dirty=True, mark='old format digest')
                self.file.write_text(json.dumps(rows))

                # B1267: a done turn asks only for a new clean commit
                self.bind(self.NEXT if moved else self.HASH, dirty=not moved, mark='scope digest')
                count = self.send.call_count
                self.request_review()
                self.assertEqual(self.send.call_count, count + int(moved))

    def test_unbound_approval_requests_review_only_for_a_changed_mark(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                self.add()
                self.scope = Mock(return_value=None)
                self.request_review()
                # Git was unreadable at the request. It recovered before the unbound verdict.
                live = dict(commit=self.HASH, dirty=True, mark='reviewed tree', folder='/work/unbound')
                self.scope.return_value = live
                self.finish_review('APPROVED')
                count = self.send.call_count
                if changed:
                    # B1267: the worker commits the edit: a done turn asks only for a new clean commit
                    self.scope.return_value = dict(live, commit=self.NEXT, dirty=False, mark='edited tree')
                self.request_review()
                self.assertEqual(self.send.call_count, count + int(changed))
                if changed:
                    self.assertEqual(self.send.call_args.args[0], self.reviewer)

    def test_clean_approval_then_push_with_same_commit_and_mark_skips_review(self):
        self.bind(mark='same tree')
        self.request_review()
        with own_time(review_links, time=lambda: 1000.5):
            self.finish_review(f'APPROVED {self.HASH}')
        count = self.send.call_count
        self.reply.return_value = 'Pushed.'
        self.request_review()
        self.observe()
        self.assertEqual(self.send.call_count, count)
        self.assertNotIn('approved_turn', self.links()[0])
        self.assertEqual(self.links()[0]['approved_state'],
                         dict(commit=self.HASH, dirty=False, mark='same tree', folder='/work/my tree',
                              git_dir=self.git_dirs['/work/my tree'], at=1000.5))

    def test_push_that_updates_the_base_keeps_the_same_work(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(server, 'REVIEW_SCOPES', {}):
            def git(*args):
                return subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                                       '-c', 'commit.gpgsign=false', *args], cwd=folder, capture_output=True,
                                      check=True, text=True).stdout.strip()
            git('init')
            git('commit', '--allow-empty', '-m', 'Base')
            git('commit', '--allow-empty', '-m', 'Reviewed work')
            head = git('rev-parse', 'HEAD')
            self.bind(head)
            self.worker['review_folder'] = folder
            self.scope = server.review_scope_of
            for dirty in (False, True):
                with self.subTest(dirty=dirty):
                    self.add()
                    git('update-ref', 'refs/remotes/origin/main', 'HEAD^')
                    if dirty:
                        (Path(folder) / 'notes.txt').write_text('Reviewed draft\n')
                    self.request_review()
                    self.finish_review(f'APPROVED {head}')
                    count = self.send.call_count
                    mark = self.scope(self.worker)['mark']
                    git('update-ref', 'refs/remotes/origin/main', 'HEAD')  # the local effect of a push to main
                    self.assertNotEqual(mark, self.scope(self.worker)['mark'])
                    self.request_review()
                    self.assertEqual(self.send.call_count, count)
                    self.assertFalse(review_links.unreviewed_work(self.worker, self.reviewer, self.scope))

    def test_forwarded_feedback_replaces_the_approval_as_idle_close_baseline(self):
        self.bind()
        self.request_review()
        self.finish_review(f'APPROVED {self.HASH}')
        self.bind(self.NEXT)
        self.request_review()
        self.assertIn(f'Commit under review: {self.NEXT} in', self.send.call_args.args[1])
        self.assertTrue(review_links.unreviewed_work(self.worker, self.reviewer, self.scope))
        for _ in range(61):  # the reviewer never replies to either request
            self.observe()
        stalled = self.links()[0]['stalled']
        self.assertTrue(review_links.unreviewed_work(self.worker, self.reviewer, self.scope))
        review_links.resume_stalled('%13', '%12', stalled, 'resend')
        self.observe()
        self.finish_review('Needs a regression test.')
        self.assertFalse(review_links.unreviewed_work(self.worker, self.reviewer, self.scope))
        self.bind(self.HASH)  # the worker moved again and nobody reviewed it
        self.assertTrue(review_links.unreviewed_work(self.worker, self.reviewer, self.scope))

    def test_dirty_approval_waits_for_a_clean_commit_after_partial_commit_or_unreadable_or_unchanged_tree(self):
        for after in ('partial commit', 'unreadable', 'unchanged'):
            with self.subTest(after=after):
                self.add()
                self.bind(dirty=True)
                self.request_through_resume()  # B1267: only resume asks for uncommitted work
                self.finish_review(f'APPROVED {self.HASH}')
                count = self.send.call_count
                if after == 'unreadable':
                    self.scope = lambda entry: None  # unreadable
                elif after == 'partial commit':
                    self.bind(self.NEXT, dirty=True)  # committed a part, more changes are open
                self.request_review()  # the follow-up turn
                if after == 'unreadable':
                    for _ in range(review_links.VERIFY_TICKS):  # git stays unreadable: Tether stops asking
                        self.observe()
                # B1267: a partial commit leaves changes open, so the turn asks nothing yet
                self.assertEqual(self.send.call_count, count)
                self.assertNotIn('approved_dirty', self.links()[0])
                self.assertNotIn('confirm_ticks', self.links()[0])
                self.bind('c3' * 20)
                self.request_review()  # the turn that commits the rest is reviewed as usual
                self.assertEqual(self.send.call_count, count + 1)
                self.assertEqual(self.send.call_args.args[0], self.reviewer)
                self.assertIn(f'Commit under review: {"c3" * 20}', self.send.call_args.args[1])
                self.assertNotIn('You approved this work as commit', self.send.call_args.args[1])

    def test_commit_in_a_follow_up_turn_shorter_than_a_tick_is_reviewed(self):
        self.bind(dirty=True)
        self.request_through_resume()  # B1267: only resume asks for uncommitted work
        self.finish_review(f'APPROVED {self.HASH}')
        count = self.send.call_count
        self.bind(self.NEXT)
        self.reply.return_value = 'Committed.'  # the worker replied; no Working state was seen
        self.observe()
        self.observe()
        self.assertEqual(self.send.call_count, count + 1)
        self.assertIn(f'Commit under review: {self.NEXT} in', self.send.call_args.args[1])

    def test_commit_that_moves_during_the_send_gives_no_proof(self):
        self.bind()
        self.request_review()
        self.send.side_effect = lambda entry, text, state: setattr(self, 'head', self.NEXT) if entry is self.worker else None
        self.finish_review(f'APPROVED {self.HASH}')
        self.assertEqual(self.send.call_args.args[0], self.worker)
        self.assertIn(f'for commit {self.HASH}:', self.send.call_args.args[1])  # the text names the commit
        self.assertNotIn('approved_commit', self.links()[0])
        self.assertEqual(review_links.approved_commits(), {})

    def test_bound_approval_needs_a_fresh_idle_state_not_the_cached_one(self):
        # Review round 2, finding 3: the cached state said Idle while the tab was working.
        self.worker['agent'] = 'claude'
        self.bind()
        self.request_review()
        live = {'state': 'Working'}
        self.fresh = Mock(side_effect=lambda entry: dict(live))
        self.commit = Mock(side_effect=lambda entry: self.head)
        self.finish_review(f'APPROVED {self.HASH}')  # the cached state of the worker is Idle
        self.observe()
        self.assertEqual(self.send.call_count, 1)
        self.fresh.assert_called_with(self.worker)
        self.assertTrue(self.links()[0]['awaiting'])
        self.fresh = Mock(side_effect=OSError('pane closed'))  # an unreadable state is not Idle
        self.observe()
        self.assertEqual(self.send.call_count, 1)
        live['state'] = 'Idle'
        order = []
        self.fresh = Mock(side_effect=lambda entry: order.append('state') or dict(live))
        self.commit = Mock(side_effect=lambda entry: order.append('commit') or self.head)
        self.send.side_effect = lambda *args: order.append('send')
        self.observe()
        # Review round 3, finding 2: the state is read after the commit, right before the send; the commit is read
        # once more after the send, for the proof.
        self.assertEqual(order, ['commit', 'state', 'send', 'commit'])
        self.assertEqual(self.send.call_args.args[0], self.worker)
        self.assertEqual(self.links()[0]['approved_commit'], self.HASH)

    def test_bound_approval_waits_for_codex_turn_open_at_fresh_status(self):
        self.bind()
        self.request_review()
        self.send.reset_mock()
        self.anchored_reply = f'APPROVED {self.HASH}'
        fresh_result = {'state': 'Idle', 'approval': None}
        turn_open = Mock(return_value=False)

        def fresh(entry):
            turn_open.return_value = True  # The turn starts after the cached status read.
            return fresh_result

        self.fresh = Mock(side_effect=fresh)
        self.observe(turn_open=turn_open)
        self.fresh.assert_called_once_with(self.worker)
        self.assertEqual(fresh_result, {'state': 'Idle', 'approval': None})
        self.send.assert_not_called()
        self.assertTrue(self.links()[0]['awaiting'])

        self.fresh = Mock(return_value=fresh_result)
        turn_open.return_value = False
        self.observe(turn_open=turn_open)
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.worker)
        self.assertEqual(self.links()[0]['approved_commit'], self.HASH)

    def test_unbound_approval_still_reaches_a_working_claude_worker(self):
        self.worker['agent'] = 'claude'
        self.request_review()
        self.reply.return_value = 'APPROVED'
        self.observe(**{'%12': 'Working'})
        self.observe(**{'%12': 'Idle', '%13': 'Working'})
        self.assertEqual(self.send.call_args.args[0], self.worker)
        self.assertEqual(self.send.call_args.args[2], 'Working')

    def test_failed_scope_read_does_not_drop_the_binding_of_a_bound_link(self):
        # Review round 1, finding 2: stale approval of A, then a failed read, then a second approval of A at B.
        self.bind()
        self.request_review()
        self.head = self.NEXT
        self.finish_review(f'APPROVED {self.HASH}')
        working = self.scope
        self.scope = Mock(return_value=None)  # git does not answer on the retry
        with own_time(review_links, time=Mock(return_value=1000)) as clock:
            self.observe()
            waiting = self.links()[0]
            for now in (1000, 1001):
                clock.return_value = now
                self.observe()
                self.assertEqual(self.links()[0], waiting)
            self.scope.assert_called_once_with(self.worker)
            self.assertEqual(waiting['scope_since'], 1000)
            self.assertEqual(waiting['scope_retry_at'], 1002)
            self.assertEqual(self.send.call_count, 1)
            self.assertEqual(waiting['stale_commit'], self.HASH)
            self.scope = working
            clock.return_value = 1002
            self.observe()
        self.assertIn(f'Commit under review: {self.NEXT} in', self.send.call_args.args[1])
        self.assertTrue({'scope_ticks', 'scope_since', 'scope_retry_at'}.isdisjoint(self.links()[0]))
        self.finish_review(f'APPROVED {self.HASH}')  # the reviewer repeats the old approval
        self.assertTrue(all(call.args[0] == self.reviewer for call in self.send.call_args_list))

    def test_legacy_scope_count_starts_a_new_window_and_clock_rollback_allows_a_read(self):
        self.bind()
        self.request_review()
        self.head = self.NEXT
        self.finish_review(f'APPROVED {self.HASH}')
        rows = self.rows()
        next(row for row in rows if review_links._is_link(row))['scope_ticks'] = 29
        self.file.write_text(json.dumps(rows))
        readable = self.scope(self.worker)
        self.scope = Mock(return_value=None)
        self.send.reset_mock()
        with own_time(review_links, time=Mock(return_value=1000)) as clock:
            self.observe()
            link = self.links()[0]
            self.assertEqual(link['review_commit'], self.HASH)
            self.assertEqual(link['scope_ticks'], 1)
            self.assertEqual(link['scope_since'], 1000)
            self.assertEqual(link['scope_retry_at'], 1002)
            self.send.assert_not_called()
            self.alert.assert_not_called()

            clock.return_value = 987  # exactly 15 seconds before the scheduled read
            self.observe()
            self.scope.assert_called_once_with(self.worker)
            clock.return_value = 986
            self.scope.return_value = readable
            self.send.side_effect = RuntimeError('reviewer has a draft')
            self.observe()
            self.assertEqual(self.scope.call_count, 2)
            self.send.assert_called_once()
            link = self.links()[0]
            self.assertFalse(link['awaiting'])
            self.assertTrue({'scope_ticks', 'scope_since', 'scope_retry_at'}.isdisjoint(link))

    def test_clock_rollback_cannot_stretch_the_scope_wait(self):
        self.bind()
        self.request_review()
        self.head = self.NEXT
        self.finish_review(f'APPROVED {self.HASH}')
        self.scope = Mock(return_value=None)
        with own_time(review_links, time=Mock(return_value=1000)) as clock:
            self.observe()
            self.assertEqual(self.links()[0]['scope_since'], 1000)
            clock.return_value = 500  # the clock moves back by 500 s
            self.observe()
            self.assertEqual(self.links()[0]['scope_since'], 500)
            for now in range(515, 560, 15):
                clock.return_value = now
                self.observe()
                self.assertEqual(self.links()[0]['review_commit'], self.HASH)
            clock.return_value = 560
            self.observe()
            link = self.links()[0]
            self.assertNotIn('review_commit', link)
            self.assertTrue({'scope_ticks', 'scope_since', 'scope_retry_at'}.isdisjoint(link))
            self.alert.assert_called()

    def test_sanitizer_validates_scope_retry_timestamps(self):
        for field in ('scope_since', 'scope_retry_at'):
            for value in (True, None, '1000', [], -1, -0.25, float('inf'), float('-inf'), float('nan')):
                with self.subTest(field=field, value=value):
                    self.assertNotIn(field, review_links._sanitize({'worker': '%13', field: value}))
            for value in (0, 1000, 1000.25, 10 ** 400):
                with self.subTest(field=field, value=value):
                    self.assertEqual(review_links._sanitize({'worker': '%13', field: value})[field], value)

    def test_commit_unreadable_for_long_pauses_the_review_and_asks_the_user(self):
        # Review round 2, finding 1: a timeout cannot show that an approval is for the current commit.
        self.bind()
        self.request_review()
        self.head = self.NEXT
        self.finish_review(f'APPROVED {self.HASH}')  # stale: a new request is due
        self.scope = Mock(return_value=None)
        self.send.reset_mock()
        with own_time(review_links, time=Mock(return_value=1000)) as clock:
            for now, retry_at in ((1000, 1002), (1002, 1006), (1006, 1014), (1014, 1029),
                                  (1029, 1044), (1044, 1059), (1059, 1060)):
                clock.return_value = now
                self.observe()
                self.assertEqual(self.links()[0]['scope_retry_at'], retry_at)
            self.assertEqual(self.scope.call_count, 7)
            self.send.assert_not_called()
            self.alert.assert_not_called()
            clock.return_value = 1060
            self.observe()
        self.assertEqual(self.scope.call_count, 8)
        self.send.assert_not_called()  # no unbound request went out
        link = self.links()[0]
        self.assertTrue(link['paused'])
        for key in ('review_commit', 'review_clean', 'review_folder', 'stale_commit',
                    'scope_ticks', 'scope_since', 'scope_retry_at'):
            self.assertNotIn(key, link)
        self.alert.assert_called_once_with('Review needs you',
            '“Fix the bug”: Tether cannot read the commit in the folder of that tab, so it cannot tie the review '
            'to a commit. Then answer in that tab, or let the agent end a turn that names the full hash of a '
            'clean commit, to retry the review.', '%13')
        self.observe()
        self.observe(**{'%13': 'Working'})  # a background turn does not restart
        self.turn_source = lambda entry: 'background'
        self.observe(**{'%13': 'Idle'})
        self.send.assert_not_called()
        self.turn_source = lambda entry: 'user'  # the user answers: reviews restart, without the old binding
        self.request_review()
        self.send.assert_called_once()
        self.assertNotIn('Commit under review', self.send.call_args.args[1])
        self.assertNotIn('unreadable', self.links()[0])
        self.assertNotIn('paused', self.links()[0])
        self.assertIn('scope_reset', self.links()[0])
        self.commit = lambda entry: self.NEXT  # git answers again
        self.locate_unbound_verdict(self.NEXT)
        self.finish_review(f'APPROVED {self.HASH}')  # the reviewer repeats the old approval
        self.assertTrue(all(call.args[0] == self.reviewer for call in self.send.call_args_list))
        self.assertEqual(self.links()[0]['stale_commit'], self.HASH)

    def unreadable_review(self):
        self.worker['cwd'] = '/work/my tree'
        self.repos[self.worker['cwd']] = self.REPO
        git_dir = self.git_dirs[self.worker['cwd']] = dict(path='/work/my tree/.git', dev=1, ino=2)
        self.turn_source = lambda entry: ('background', 100, 101)
        self.reply.return_value = f'Committed {self.NEXT}.\n\nNeeds you: no'
        self.turn_reply = Mock(side_effect=self.reply)
        self.scope = Mock(return_value=dict(commit=self.NEXT, dirty=False, folder=self.worker['cwd'], git_dir=git_dir))
        self.worktrees = [(self.worker['cwd'], self.NEXT)]
        rows = self.rows()
        next(row for row in rows if row.get('cap'))['unreadable'] = True
        self.file.write_text(json.dumps(rows))

    def test_agent_names_full_clean_commit_to_retry_unreadable_scope(self):
        self.unreadable_review()
        self.request_review()
        self.assertNotIn('unreadable', self.links()[0])
        self.assertEqual(self.links()[0]['review_commit'], self.NEXT)
        self.send.assert_called_once()
        self.assertIn(f'Commit under review: {self.NEXT}', self.send.call_args.args[1])
        self.alert.assert_not_called()

    def named_sibling(self, *, unreadable=False, sibling='/work/sibling'):
        if unreadable:
            self.unreadable_review()
        else:
            created = max(link['created'] for link in self.links())
            self.turn_source = lambda entry: ('user', created + 1, created + 2)
            self.worker['cwd'] = '/work/main'
            self.repos[self.worker['cwd']] = self.REPO
            self.reply.return_value = f'Committed {self.NEXT}.\n\nNeeds you: no'
            self.turn_reply = Mock(side_effect=self.reply)
            self.scope = Mock()
        self.repos[sibling] = self.REPO
        git_dir = self.git_dirs[sibling] = dict(path='/work/main/.git/worktrees/sibling', dev=1, ino=3)
        live = dict(commit=self.NEXT, dirty=False, folder=sibling, git_dir=git_dir)
        self.scope.return_value = review_links.ScopeUnconfirmed('gate row', folder=sibling, git_dir=git_dir)
        self.scope.side_effect = lambda entry: live if entry.get('review_folder') == sibling else self.scope.return_value
        self.worktrees = [(self.worker['cwd'], self.HASH), (sibling, self.NEXT)]
        return live

    def assert_named_sibling_requested(self, live, *, reviewers=('%12',)):
        self.assertEqual([call.args[0]['id'] for call in self.send.call_args_list], list(reviewers))
        for call in self.send.call_args_list:
            folder = shlex.quote(live['folder'])
            self.assertIn(f"Commit under review: {live['commit']} in {folder}", call.args[1])
        for link in self.links():
            self.assertEqual(link['review_commit'], live['commit'])
            self.assertEqual(link['review_folder'], live['folder'])
            self.assertEqual(link['review_git_dir'], live['git_dir'])
            self.assertEqual(link['review_repo'], self.REPO)
            for field in ('scope_since', 'unreadable', 'paused', 'named_paused'):
                self.assertNotIn(field, link)
        self.assert_no_named_recovery()
        self.alert.assert_not_called()

    def assert_no_named_recovery(self):
        cap = next(row for row in self.rows() if row.get('cap'))
        self.assertNotIn('scope_recovery', cap)

    def assert_named_retry_paused(self):
        link, = self.links()
        self.assertTrue(link['unreadable'])
        self.assertFalse(link['seen_working'])
        self.assertFalse(link.get('awaiting'))
        for field in ('scope_since', 'scope_retry_at', 'named_paused'):
            self.assertNotIn(field, link)
        self.assert_no_named_recovery()
        self.alert.assert_not_called()

    def test_user_turn_names_sibling_when_gate_cannot_confirm(self):
        live = self.named_sibling()
        self.request_review()
        self.assert_named_sibling_requested(live)
        scoped = dict(self.worker, review_folder=live['folder'], review_git_dir=live['git_dir'])
        self.assertEqual(self.scope.call_args_list, [call(self.worker), call(scoped)])
        self.assertEqual(self.list_worktrees.call_args_list, [call(self.REPO['path'])] * 2)

    def test_user_turn_does_not_retarget_after_refused_send_and_listing_change(self):
        live = self.named_sibling()
        self.send.side_effect = [False, True]
        other = '/work/other'
        self.repos[other] = self.REPO
        self.git_dirs[other] = self.git_directory(other)
        self.scope.side_effect = lambda entry: {
            live['folder']: live,
            other: dict(live, folder=other, git_dir=self.git_dirs[other]),
        }.get(entry.get('review_folder'), self.scope.return_value)

        with own_time(review_links, time=Mock(return_value=self.turn_source(self.worker)[2] + 1)) as clock:
            self.request_review()
            self.send.assert_called_once()
            self.assertIn(f"Commit under review: {live['commit']} in {live['folder']}", self.send.call_args.args[1])
            self.assertFalse(self.links()[0].get('awaiting'))
            self.assert_no_named_recovery()
            self.send.reset_mock()
            self.list_worktrees.reset_mock()

            self.worktrees = [(other, live['commit'])]
            clock.return_value += 1
            self.observe()

            self.assert_named_request_waiting()
            self.assertEqual(self.links()[0]['scope_since'], clock.return_value)
            self.list_worktrees.assert_not_called()
            self.alert.assert_not_called()

            clock.return_value += review_links.SCOPE_WAIT
            self.observe(elapsed=review_links.SCOPE_WAIT)

        self.send.assert_not_called()
        self.assertTrue(self.links()[0]['unreadable'])
        self.assertFalse(self.links()[0]['seen_working'])
        self.assert_no_named_recovery()
        self.alert.assert_called_once()
        self.assertIn('could not verify the latest Git commit attempt', self.alert.call_args.args[1])

    def test_named_request_send_failure_keeps_an_existing_scope_wait(self):
        self.named_sibling()
        _, started_at, finished_at = self.turn_source(self.worker)
        self.reply.return_value = 'The fix is ready.\n\nNeeds you: no'
        self.send.return_value = False
        with own_time(review_links, time=Mock(return_value=finished_at + 1)) as clock:
            self.request_review()
            since = self.links()[0]['scope_since']
            self.reply.return_value = f'Committed {self.NEXT}.\n\nNeeds you: no'
            self.turn_source = lambda entry: ('background', started_at + 2, finished_at + 2)
            clock.return_value = self.links()[0]['scope_retry_at']

            self.request_review()

            self.send.assert_called_once()
            self.assertEqual(self.links()[0]['scope_since'], since)
            self.assert_no_named_recovery()
            clock.return_value = since + review_links.SCOPE_WAIT
            self.observe(elapsed=review_links.SCOPE_WAIT)

        self.send.assert_called_once()
        self.assertTrue(self.links()[0]['unreadable'])
        self.alert.assert_called_once()

    def test_named_retry_refuses_ambiguous_hashes_and_listings(self):
        rows = self.file.read_bytes()
        for unreadable, case in product((False, True), ('two hashes', 'two folders', 'zero folders')):
            with self.subTest(unreadable=unreadable, case=case):
                self.file.write_bytes(rows)
                self.send.reset_mock()
                live = self.named_sibling(unreadable=unreadable)
                if case == 'two hashes':
                    self.reply.return_value = f'Committed {self.NEXT}. Previous HEAD: {self.HASH}.\n\nNeeds you: no'
                elif case == 'two folders':
                    self.worktrees.append(('/work/other', live['commit']))
                else:
                    self.worktrees.pop()

                self.request_review()

                self.send.assert_not_called()
                if unreadable:
                    self.assert_named_retry_paused()
                else:
                    self.assert_named_request_waiting()

    def test_user_turn_waits_when_named_sibling_changes_git_directory_before_send(self):
        live = self.named_sibling()
        folder = live['folder']
        key = commit_gate.git_dir_key(live['git_dir'])
        replacement = (key[0], key[1], key[2] + 1)
        with patch.object(commit_gate, 'live_git_dir_key', side_effect=[key, replacement]) as live_key:
            self.request_review()

        self.assert_named_request_waiting()
        self.assertEqual(self.links()[0]['scope_attempt'], 'gate row')
        self.assertEqual(live_key.call_args_list, [call(folder), call(folder)])

    def test_user_turn_waits_when_named_sibling_changes_repository_before_send(self):
        live = self.named_sibling()
        folder = live['folder']
        repositories = iter([self.REPO, {**self.REPO, 'ino': self.REPO['ino'] + 1}])
        with patch.object(review_scope, 'repo_identity', side_effect=lambda path:
                          next(repositories) if path == folder else self.repos.get(path)) as repo_identity:
            self.request_review()

        self.assert_named_request_waiting()
        self.assertEqual(repo_identity.call_args_list.count(call(folder)), 2)
        self.assertNotIn('review_repo', self.links()[0])
        self.assert_no_named_recovery()

    def test_between_ticks_user_turn_names_sibling_when_gate_cannot_confirm(self):
        self.bind()
        self.request_review()
        self.send.reset_mock()
        for _ in range(30):
            self.observe()
        self.assertFalse(self.links()[0]['seen_working'])
        self.assertIn('resend_from', self.links()[0])
        live = self.named_sibling()
        now = review_links.time.time()
        self.turn_source = lambda entry: ('user', now + 1, now + 2)

        self.observe()

        self.assert_named_sibling_requested(live)

    def test_background_turn_names_gate_sibling_while_unreadable(self):
        live = self.named_sibling(unreadable=True)
        self.request_review()
        self.assert_named_sibling_requested(live)
        self.assertEqual(self.list_worktrees.call_args_list, [call(self.REPO['path'])] * 2)

    def test_unreadable_review_finds_named_sibling_from_another_head(self):
        live = self.named_sibling(unreadable=True)
        self.scope.return_value = dict(commit=self.HASH, dirty=False, folder=self.worker['cwd'])
        self.request_review()
        self.assert_named_sibling_requested(live)
        self.assertEqual(self.list_worktrees.call_args_list, [call(self.REPO['path'])] * 2)

    def test_user_turn_finds_named_sibling_when_gate_has_no_folder(self):
        live = self.named_sibling()
        self.scope.return_value = review_links.ScopeUnconfirmed(reason='log')
        self.request_review()
        self.assert_named_sibling_requested(live)
        self.assertEqual(self.list_worktrees.call_args_list, [call(self.REPO['path'])] * 2)
        scoped = dict(self.worker, review_folder=live['folder'], review_git_dir=live['git_dir'])
        self.assertEqual(self.scope.call_args_list, [call(self.worker), call(scoped)])

    def test_worktree_fallback_counts_distinct_folders(self):
        live = self.named_sibling()
        self.worktrees = [(self.worker['cwd'], self.HASH), (live['folder'], self.NEXT), (live['folder'], self.NEXT)]
        self.scope.return_value = review_links.ScopeUnconfirmed(reason='log')

        self.request_review()

        self.assert_named_sibling_requested(live)

    def test_worktree_fallback_refuses_when_the_failed_first_folder_also_lists_the_named_head(self):
        # Two worktrees hold the named HEAD. The gate's folder failed its read, so picking the other one is a guess.
        for first_scope in (None, 'other commit'):
            with self.subTest(first_scope=first_scope):
                live = self.named_sibling()
                first = self.worker['cwd']
                pending = review_links.ScopeUnconfirmed('gate row', folder=first)
                other = dict(commit=self.HASH, dirty=False, folder=first) if first_scope else None
                self.scope.side_effect = lambda entry: {None: pending, first: other, live['folder']: live}[
                    entry.get('review_folder')]
                self.worktrees = [(first, self.NEXT), (live['folder'], self.NEXT)]
                self.send.reset_mock()

                self.request_review()

                self.send.assert_not_called()
                self.assertFalse(any(read.args[0].get('review_folder') == live['folder']
                                     for read in self.scope.call_args_list))
                self.assertIn('scope_since', self.links()[0])

    def test_unreadable_review_finds_named_sibling_for_both_reviewers(self):
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Idle'
        self.add(reviewer='%21', reset=False)
        live = self.named_sibling(unreadable=True)
        self.scope.return_value = dict(commit=self.HASH, dirty=False, folder=self.worker['cwd'])
        self.request_review()
        self.assert_named_sibling_requested(live, reviewers=('%12', '%21'))
        self.assertEqual(self.list_worktrees.call_args_list, [call(self.REPO['path'])] * 4)

    def assert_named_request_waiting(self):
        self.send.assert_not_called()
        link, = self.links()
        self.assertIn('scope_since', link)
        self.assertNotIn('review_commit', link)
        self.assertFalse(link.get('awaiting'))

    def test_worktree_fallback_refuses_a_scope_at_another_named_head(self):
        live = self.named_sibling()
        self.scope.return_value = review_links.ScopeUnconfirmed(reason='log')
        other_head = 'a2f1' * 10
        live['commit'] = other_head

        self.request_review()

        self.assert_named_request_waiting()

    def test_worktree_fallback_refuses_a_scope_from_another_git_directory(self):
        live = self.named_sibling()
        self.scope.return_value = review_links.ScopeUnconfirmed(reason='log')
        folder = live['folder']
        replacement = {**live['git_dir'], 'ino': 4}

        def scope(entry):
            if entry.get('review_folder') != folder:
                return self.scope.return_value
            self.git_dirs[folder] = replacement
            return dict(live, git_dir=replacement)

        self.scope.side_effect = scope
        self.request_review()

        self.assert_named_request_waiting()

    def test_worktree_fallback_refuses_replacement_during_listing(self):
        live = self.named_sibling()
        self.scope.return_value = review_links.ScopeUnconfirmed('gate row')
        folder, recorded = live['folder'], live['git_dir']

        def list_worktrees(git_dir):
            replacement = {**recorded, 'ino': recorded['ino'] + 1}
            self.git_dirs[folder] = live['git_dir'] = replacement
            return self.worktrees

        self.list_worktrees.side_effect = list_worktrees
        self.request_review()

        self.assert_named_request_waiting()
        self.assertEqual(self.scope.call_args_list, [
            call(self.worker), call(dict(self.worker, review_folder=folder, review_git_dir=recorded)),
        ])

    def test_worktree_fallback_refuses_when_the_second_records_read_changes_identity(self):
        live = self.named_sibling()
        self.scope.return_value = review_links.ScopeUnconfirmed('gate row')
        folder, recorded = live['folder'], live['git_dir']
        self.worktree_records.side_effect = [{folder: recorded}, {folder: {**recorded, 'ino': recorded['ino'] + 1}}]

        self.request_review()

        self.assert_named_request_waiting()
        self.assertEqual(self.list_worktrees.call_args_list, [call(self.REPO['path'])] * 2)
        self.assertEqual(self.worktree_records.call_args_list, [call(self.REPO['path'])] * 2)

    def test_worktree_fallback_refuses_without_a_record_for_the_listed_folder(self):
        self.named_sibling()
        self.scope.return_value = review_links.ScopeUnconfirmed('gate row')
        self.worktree_records.side_effect = None
        self.worktree_records.return_value = {}

        self.request_review()

        self.assert_named_request_waiting()
        self.scope.assert_called_once_with(self.worker)

    def test_named_retry_refuses_non_printable_ascii_paths(self):
        rows = self.file.read_bytes()
        for unreadable, suffix in product((False, True), ('\u200b', 'é', '\udcff', '\t')):
            with self.subTest(unreadable=unreadable, suffix=suffix):
                self.file.write_bytes(rows)
                self.send.reset_mock()
                self.named_sibling(unreadable=unreadable, sibling=f'/work/path-{suffix}')

                self.request_review()

                self.send.assert_not_called()
                if unreadable:
                    self.assert_named_retry_paused()
                else:
                    self.assert_named_request_waiting()

    def test_named_retry_refuses_path_changed_by_request_formatter(self):
        rows = self.file.read_bytes()
        for unreadable in (False, True):
            with self.subTest(unreadable=unreadable):
                self.file.write_bytes(rows)
                self.send.reset_mock()
                folder = '/work/Its last reply: tree'
                self.named_sibling(unreadable=unreadable, sibling=folder)
                self.worktrees = [(folder, self.NEXT)]

                self.request_review()

                self.send.assert_not_called()
                self.assertNotIn('review_commit', self.links()[0])
                if unreadable:
                    self.assert_named_retry_paused()
                else:
                    self.assert_named_request_waiting()

    def test_worktree_fallback_refuses_when_the_second_listing_changes_selection(self):
        rows = self.file.read_bytes()
        for case in ('another worktree', 'another HEAD'):
            with self.subTest(case=case):
                self.file.write_bytes(rows)
                self.send.reset_mock()
                self.list_worktrees.reset_mock()
                live = self.named_sibling()
                self.scope.return_value = review_links.ScopeUnconfirmed(reason='log')
                if case == 'another worktree':
                    again = [*self.worktrees, ('/work/other', self.NEXT)]
                else:
                    again = [(self.worker['cwd'], self.HASH), (live['folder'], self.HASH)]
                self.list_worktrees.side_effect = [self.worktrees, again]

                self.request_review()

                self.assert_named_request_waiting()
                self.assertEqual(self.list_worktrees.call_args_list, [call(self.REPO['path'])] * 2)

    def test_paused_named_retry_refuses_failed_worktree_verification(self):
        rows = self.file.read_bytes()
        for case in ('dirty', 'wrong commit', 'scope key', 'missing record', 'live key', 'repository',
                     'second listing', 'second record'):
            with self.subTest(case=case):
                self.file.write_bytes(rows)
                self.send.reset_mock()
                live = self.named_sibling(unreadable=True)
                folder, git_dir = live['folder'], live['git_dir']
                changed = dict(git_dir, ino=git_dir['ino'] + 1)
                records = {folder: git_dir}
                again = self.worktrees
                live_key = git_dir
                if case == 'dirty':
                    live['dirty'] = True
                elif case == 'wrong commit':
                    live['commit'] = self.HASH
                elif case == 'scope key':
                    live['git_dir'] = changed
                elif case == 'missing record':
                    records = {}
                elif case == 'live key':
                    live_key = changed
                elif case == 'repository':
                    self.repos[folder] = dict(self.REPO, ino=self.REPO['ino'] + 1)
                elif case == 'second listing':
                    again = [(folder, self.HASH)]
                second_records = {folder: changed} if case == 'second record' else records
                with (patch.object(review_scope, 'worktree_git_dirs', side_effect=[records, second_records]),
                      patch.object(review_scope, 'worktrees', side_effect=[self.worktrees, again]),
                      patch.object(commit_gate, 'live_git_dir_key', return_value=commit_gate.git_dir_key(live_key))):
                    self.request_review()

                self.send.assert_not_called()
                self.assert_named_retry_paused()

    def test_named_retry_only_allows_a_deferral_for_another_commit(self):
        rows = self.file.read_bytes()
        for unreadable, same_hash in product((False, True), (False, True)):
            with self.subTest(unreadable=unreadable, same_hash=same_hash):
                self.file.write_bytes(rows)
                self.send.reset_mock()
                review_links._last_sent.clear()
                live = self.named_sibling(unreadable=unreadable)
                deferred = dict(commit=self.NEXT if same_hash else self.HASH, dirty=False,
                                mark='previous', folder=self.worker['cwd'], wait='commit')
                rows_with_deferral = self.rows()
                next(row for row in rows_with_deferral if row.get('reviewer') == '%12')['deferred'] = deferred
                self.file.write_text(json.dumps(rows_with_deferral))

                self.request_review()

                if not same_hash:
                    self.assert_named_sibling_requested(live)
                elif unreadable:
                    self.send.assert_not_called()
                    self.assert_named_retry_paused()
                else:
                    self.assert_named_request_waiting()

    def assert_named_scope_waits_then_pauses(self):
        _, _, finished = self.turn_source(self.worker)
        with own_time(review_links, time=Mock(return_value=finished + 1)) as clock:
            self.request_review()
            link, = self.links()
            self.assertEqual(link['scope_since'], clock.return_value)
            self.assertNotIn('unreadable', link)
            self.alert.assert_not_called()
            self.send.assert_not_called()

            clock.return_value += review_links.SCOPE_WAIT
            self.observe(elapsed=review_links.SCOPE_WAIT)

        self.assertTrue(self.links()[0]['unreadable'])
        self.alert.assert_called_once()
        self.send.assert_not_called()

    def test_user_turn_without_named_head_keeps_scope_wait(self):
        self.named_sibling()
        self.reply.return_value = 'Committed the fix.\n\nNeeds you: no'
        self.assert_named_scope_waits_then_pauses()
        self.list_worktrees.assert_not_called()

    def test_listed_named_sibling_must_have_a_verified_clean_head(self):
        rows = self.file.read_bytes()
        for case in ('dirty', 'moved HEAD', 'different Git directory', 'different repository'):
            with self.subTest(case=case):
                self.file.write_bytes(rows)
                self.alert.reset_mock()
                self.list_worktrees.reset_mock()
                live = self.named_sibling()
                self.scope.return_value = review_links.ScopeUnconfirmed(reason='log')
                if case == 'dirty':
                    live['dirty'] = True
                elif case == 'moved HEAD':
                    live['commit'] = self.HASH
                elif case == 'different Git directory':
                    self.git_dirs[live['folder']] = {**live['git_dir'], 'ino': 4}
                else:
                    self.repos[live['folder']] = {**self.REPO, 'ino': 78}
                self.assert_named_scope_waits_then_pauses()
                self.list_worktrees.assert_called_once_with(self.REPO['path'])
                self.assertIn(call(dict(self.worker, review_folder=live['folder'],
                                        review_git_dir=self.git_dirs[live['folder']])), self.scope.call_args_list)

    def test_listed_named_sibling_must_be_unique(self):
        self.named_sibling()
        self.scope.return_value = review_links.ScopeUnconfirmed(reason='log')
        self.worktrees.append(('/work/other', self.NEXT))

        self.assert_named_scope_waits_then_pauses()

        self.list_worktrees.assert_called_once_with(self.REPO['path'])
        self.assertTrue(all('review_folder' not in read.args[0] for read in self.scope.call_args_list))

    def test_worktree_listing_unavailable_keeps_scope_wait(self):
        rows = self.file.read_bytes()
        for error in (None, OSError('cannot list')):
            with self.subTest(error=error):
                self.file.write_bytes(rows)
                self.alert.reset_mock()
                self.list_worktrees.reset_mock()
                self.named_sibling()
                self.scope.return_value = review_links.ScopeUnconfirmed(reason='log')
                self.worktrees = None
                self.list_worktrees.side_effect = error or (lambda git_dir: self.worktrees)
                self.assert_named_scope_waits_then_pauses()
                self.list_worktrees.assert_called_once_with(self.REPO['path'])

    def test_duplicate_listing_refuses_even_when_gate_folder_is_at_the_named_head(self):
        live = self.named_sibling()
        live['dirty'] = True
        self.worktrees.append(('/work/other', self.NEXT))
        self.assert_named_scope_waits_then_pauses()
        self.list_worktrees.assert_called_once_with(self.REPO['path'])
        self.assertTrue(all('review_folder' not in read.args[0] for read in self.scope.call_args_list))

    def test_short_long_and_adjacent_hashes_do_not_list_worktrees(self):
        rows = self.file.read_bytes()
        for reply in (self.NEXT[:12], 'a2f1' * 16, f'x{self.NEXT}'):
            with self.subTest(reply=reply):
                self.file.write_bytes(rows)
                self.alert.reset_mock()
                self.named_sibling()
                self.reply.return_value = f'Committed {reply}.\n\nNeeds you: no'
                self.assert_named_scope_waits_then_pauses()
                self.list_worktrees.assert_not_called()

    def test_agent_retry_needs_a_finished_time_even_when_the_reply_names_clean_head(self):
        self.unreadable_review()
        for turn in (('background', 100, None), ('background', 100, True), ('background', 100, '101')):
            with self.subTest(turn=turn):
                self.turn_source = Mock(return_value=turn)
                self.request_review()
                link, = self.links()
                self.assertTrue(link['unreadable'])
                self.assertNotIn('scope_retry_seen', link)
                self.assertNotIn('scope_recovery', link)
        # B1267 reads the final reply for its done line. The named retry reads nothing: no scope_retry_seen above.
        self.scope.assert_not_called()
        self.send.assert_not_called()

    def test_agent_scope_recovery_checks_the_saved_repository_before_the_pane_folder(self):
        initial_rows = self.file.read_bytes()
        for field in ('review_repo', 'approved_repo'):
            with self.subTest(field=field):
                self.file.write_bytes(initial_rows)
                review_links._last_sent.clear()
                self.unreadable_review()
                self.worker['cwd'] = '/other'
                self.repos['/other'] = {**self.REPO, 'ino': self.REPO['ino'] + 1}
                rows = self.rows()
                link = next(row for row in rows if row.get('reviewer') == '%12')
                link[field] = self.REPO
                link['awaiting'] = False
                self.file.write_text(json.dumps(rows))

                self.send.reset_mock()
                self.request_review()

                self.assertNotIn('unreadable', self.links()[0])
                self.assertEqual(self.links()[0]['review_commit'], self.NEXT)
                self.send.assert_called_once()

    def test_agent_retries_unreadable_candidate_for_both_reviewers(self):
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Idle'
        self.add(reviewer='%21', reset=False)
        self.unreadable_review()
        candidate = '/work/sibling'
        self.repos[candidate] = self.REPO
        oid = 'a2f1' * 10
        self.reply.return_value = f'Clean HEAD: `{oid.upper()}`.\n\nNeeds you: no'
        git_dir = self.git_dirs[candidate] = dict(path='/work/sibling/.git', dev=1, ino=3)
        live = dict(commit=oid, dirty=False, folder=candidate, git_dir=git_dir)
        self.worktrees.append((candidate, oid))
        pending = review_links.ScopeUnconfirmed('gate row', folder=candidate, git_dir=git_dir)
        self.scope.side_effect = lambda entry: live if entry.get('review_folder') == candidate else pending
        rows = self.rows()
        next(row for row in rows if row.get('reviewer') == '%21').update(
            scope_since=1, scope_ticks=4, scope_retry_at=61, scope_attempt='gate row')
        self.file.write_text(json.dumps(rows))

        self.request_review()

        self.assertEqual({call.args[0]['id'] for call in self.send.call_args_list}, {'%12', '%21'})
        self.assertEqual(self.send.call_count, 2)
        for link in self.links():
            self.assertNotIn('unreadable', link)
            self.assertEqual(link['review_commit'], oid)
            self.assertEqual(link['review_folder'], candidate)
        self.assert_no_named_recovery()
        for link in (row for row in self.rows() if review_links._is_link(row)):
            self.assertTrue(set(review_links.SCOPE_RETRY_FIELDS).isdisjoint(link))
        self.alert.assert_not_called()

    def test_agent_scope_recovery_skips_a_peer_bound_to_another_repository(self):
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Idle'
        self.add(reviewer='%21', reset=False)
        self.unreadable_review()
        other_repo = {**self.REPO, 'ino': self.REPO['ino'] + 1}
        rows = self.rows()
        next(row for row in rows if row.get('reviewer') == '%21').update(
            approved_repo=other_repo,
            deferred=dict(commit=self.HASH, dirty=False, mark='previous', folder='/other', wait='commit'))
        self.file.write_text(json.dumps(rows))
        # The ordinary deferral probe still observes the unchanged work in the peer's repository.
        self.folder = Mock(return_value='/other')
        self.commit = Mock(return_value=self.HASH)

        self.request_review()
        self.folder.assert_not_called()
        self.observe()

        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertIn(f"Commit under review: {self.NEXT} in '/work/my tree'", self.send.call_args.args[1])
        peer = next(link for link in self.links() if link['reviewer'] == '%21')
        self.assertEqual(peer['approved_repo'], other_repo)
        self.assertNotIn('review_commit', peer)
        self.folder.assert_called_once_with(self.worker)
        self.assert_no_named_recovery()
        self.alert.assert_not_called()

    def test_agent_scope_recovery_checks_the_pane_repository_for_an_unbound_peer(self):
        self.entries.append(dict(self.reviewer, id='%21'))
        self.states['%21'] = 'Idle'
        self.add(reviewer='%21', reset=False)
        self.unreadable_review()
        self.worker['cwd'] = '/other'
        self.repos['/other'] = {**self.REPO, 'ino': self.REPO['ino'] + 1}
        rows = self.rows()
        next(row for row in rows if row.get('reviewer') == '%12')['review_repo'] = self.REPO
        self.file.write_text(json.dumps(rows))

        self.request_review()
        self.observe()

        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertIn(f"Commit under review: {self.NEXT} in '/work/my tree'", self.send.call_args.args[1])
        peer = next(link for link in self.links() if link['reviewer'] == '%21')
        self.assertNotIn('review_commit', peer)
        self.alert.assert_not_called()

    def test_paused_named_retry_requires_idle_reviewer_in_the_verifying_tick(self):
        live = self.named_sibling(unreadable=True)
        self.states['%12'] = 'Working'

        self.request_review()

        self.send.assert_not_called()
        self.assert_named_retry_paused()
        self.scope.assert_called_once_with(dict(self.worker, review_folder=live['folder'],
                                                review_git_dir=live['git_dir']))
        self.scope.reset_mock()

        self.observe(**{'%12': 'Idle'})

        self.scope.assert_not_called()
        self.send.assert_not_called()
        self.assert_named_retry_paused()

    def test_paused_named_retry_repauses_on_failed_git_directory_recheck(self):
        live = self.named_sibling(unreadable=True)
        folder = live['folder']
        key = commit_gate.git_dir_key(live['git_dir'])
        with patch.object(commit_gate, 'live_git_dir_key',
                          side_effect=[key, (key[0], key[1], key[2] + 1)]) as live_key:
            self.request_review()

        self.assertEqual(live_key.call_args_list, [call(folder), call(folder)])
        self.send.assert_not_called()
        self.assert_named_retry_paused()
        self.observe()
        self.send.assert_not_called()
        self.assert_named_retry_paused()

    def test_named_retry_refuses_repository_change_at_send_guard(self):
        rows = self.file.read_bytes()
        for unreadable in (False, True):
            with self.subTest(unreadable=unreadable):
                self.file.write_bytes(rows)
                self.send.reset_mock()
                live = self.named_sibling(unreadable=unreadable)

                def send_after_repository_change(reviewer, prompt, state, *, ready):
                    self.repos[live['folder']] = dict(self.REPO, ino=self.REPO['ino'] + 1)
                    if not ready():
                        return False
                    self.send(reviewer, prompt, state)
                    return True

                self.request_send = Mock(side_effect=send_after_repository_change)
                self.request_review()

                self.request_send.assert_called_once()
                self.assertNotIn('review_commit', self.links()[0])
                self.send.assert_not_called()
                if unreadable:
                    self.assert_named_retry_paused()

    def test_named_retry_refuses_worktree_replaced_during_send_guard_repository_read(self):
        # Review confirm round: a replacement with the same commit and repository but another Git directory took the
        # folder while the guard read the repository identity. The Git directory check must run after that read.
        rows = self.file.read_bytes()
        for unreadable in (False, True):
            with self.subTest(unreadable=unreadable):
                self.file.write_bytes(rows)
                self.send.reset_mock()
                live = self.named_sibling(unreadable=unreadable)
                folder = live['folder']
                read_repo = review_links.review_scope.repo_identity

                def replace_during_read(path):
                    found = read_repo(path)
                    if path == folder:
                        self.git_dirs[folder] = dict(live['git_dir'], ino=live['git_dir']['ino'] + 100)
                    return found

                def send_after_guard(reviewer, prompt, state, *, ready):
                    with patch.object(review_links.review_scope, 'repo_identity', side_effect=replace_during_read):
                        if not ready():
                            return False
                    self.send(reviewer, prompt, state)
                    return True

                self.request_send = Mock(side_effect=send_after_guard)
                self.request_review()

                self.request_send.assert_called_once()
                self.assertNotIn('review_commit', self.links()[0])
                self.send.assert_not_called()
                if unreadable:
                    self.assert_named_retry_paused()

    def test_paused_named_retry_does_not_record_unconfirmed_resend(self):
        self.named_sibling(unreadable=True)
        request_id = 'a1b2c3d4'
        rows = self.rows()
        next(row for row in rows if row.get('reviewer') == '%12')['resend_from'] = request_id
        self.file.write_text(json.dumps(rows))

        def unconfirmed_resend(reviewer, prompt, state, *, ready):
            self.assertIn(f'could not read your reply to review id {request_id}', prompt)
            self.assertTrue(ready())
            raise terminal_input.UnconfirmedDelivery('Read after Enter failed.')

        self.request_send = Mock(side_effect=unconfirmed_resend)
        self.request_review()

        self.request_send.assert_called_once()
        link, = self.links()
        self.assertNotIn('request_id', link)
        self.assertNotIn('review_commit', link)
        self.assert_named_retry_paused()

    def observe_legacy_scope_recovery(self):
        """Load a recovery saved by an earlier watcher, then process the first Idle tick."""
        self.observe(**{'%13': 'Working'})
        target = self.scope.return_value
        rows = self.rows()
        cap = next(row for row in rows if row.get('cap'))
        cap.pop('restart', None)
        cap.pop('unreadable', None)
        cap['scope_reset'] = 'legacy reset'
        cap['scope_recovery'] = dict(token='legacy', commit=target['commit'], folder=target['folder'],
                                     repo=self.REPO, git_dir=target['git_dir'], turn=self.turn_source(self.worker)[2],
                                     created=review_links.time.time())
        self.file.write_text(json.dumps(rows))
        self.observe(**{'%13': 'Idle'})

    def test_busy_reviewer_uses_normal_scope_when_ready_after_recovery_deadline(self):
        self.unreadable_review()
        recovered = self.scope.return_value
        current = dict(commit=self.HASH, dirty=False, folder='/work/next')
        self.repos[current['folder']] = self.REPO
        self.states['%12'] = 'Waiting'

        with own_time(review_links, time=Mock(return_value=1000)) as clock:
            self.observe_legacy_scope_recovery()
            self.scope.side_effect = lambda entry: recovered if entry.get('review_folder') else current
            clock.return_value = 1059
            self.observe()
            self.assertIn('scope_recovery', self.links()[0])
            self.send.assert_not_called()

            self.scope.reset_mock()
            clock.return_value = 1061
            self.observe(**{'%12': 'Idle'})

        self.send.assert_called_once()
        self.assertIn(f'Commit under review: {self.HASH} in /work/next', self.send.call_args.args[1])
        self.scope.assert_called_once_with(self.worker)
        self.assertNotIn('scope_recovery', self.links()[0])

    def test_paused_named_retry_repauses_and_does_not_retry_failed_delivery(self):
        rows = self.file.read_bytes()
        for request_send in (False, True):
            with self.subTest(request_send=request_send):
                self.file.write_bytes(rows)
                self.send.reset_mock(side_effect=True)
                live = self.named_sibling(unreadable=True)
                self.request_send = Mock() if request_send else None
                delivery = self.request_send if request_send else self.send
                delivery.side_effect = [False, True]

                self.request_review()

                delivery.assert_called_once()
                self.assertIn(f"Commit under review: {live['commit']} in {live['folder']}", delivery.call_args.args[1])
                self.assert_named_retry_paused()
                self.observe()
                delivery.assert_called_once()
                self.assert_named_retry_paused()

    def test_refused_recovery_send_uses_normal_scope_when_delivery_resumes_after_deadline(self):
        self.unreadable_review()
        recovered = self.scope.return_value
        current = dict(commit=self.HASH, dirty=False, folder='/work/next')
        self.repos[current['folder']] = self.REPO
        self.request_send = Mock(return_value=False)

        with own_time(review_links, time=Mock(return_value=1000)) as clock:
            self.observe_legacy_scope_recovery()
            self.request_send.assert_called_once()
            self.assertIn(f"Commit under review: {self.NEXT} in '/work/my tree'", self.request_send.call_args.args[1])
            self.assertIn('scope_recovery', self.links()[0])
            self.assertFalse(self.links()[0].get('awaiting'))

            self.scope.side_effect = lambda entry: recovered if entry.get('review_folder') else current
            self.request_send.return_value = True
            clock.return_value = 1061
            self.observe()

        self.assertEqual(self.request_send.call_count, 2)
        self.assertIn(f'Commit under review: {self.HASH} in /work/next', self.request_send.call_args.args[1])
        link, = self.links()
        self.assertTrue(link['awaiting'])
        self.assertNotIn('scope_recovery', link)

    def test_refused_scope_recovery_send_retries_normal_scope_after_expiry(self):
        self.unreadable_review()
        recovered = self.scope.return_value
        current = dict(commit=self.HASH, dirty=False, folder='/work/next')
        self.repos[current['folder']] = self.REPO
        self.request_send = Mock(side_effect=[False, False, True])

        with own_time(review_links, time=Mock(return_value=1000)) as clock:
            self.observe_legacy_scope_recovery()
            self.assertIn('scope_recovery', self.links()[0])
            self.scope.side_effect = lambda entry: recovered if entry.get('review_folder') else current
            clock.return_value = 1061
            self.observe()

            self.assertEqual(self.request_send.call_count, 2)
            self.assertIn(f'Commit under review: {self.HASH} in /work/next', self.request_send.call_args.args[1])
            link, = self.links()
            self.assertNotIn('scope_recovery', link)
            self.assertFalse(link.get('awaiting'))
            self.scope.reset_mock()
            self.observe()

        self.scope.assert_called_once_with(self.worker)
        self.assertEqual(self.request_send.call_count, 3)
        self.assertIn(f'Commit under review: {self.HASH} in /work/next', self.request_send.call_args.args[1])
        self.assertTrue(self.links()[0]['awaiting'])

    def test_scope_recovery_retries_delivery_errors_only_within_the_limit(self):
        for error in (DraftError, RuntimeError):
            with self.subTest(error=error.__name__):
                self.add()
                self.unreadable_review()
                self.request_send = Mock(side_effect=error('Could not deliver'))

                with own_time(review_links, time=Mock(return_value=1000)) as clock:
                    self.observe_legacy_scope_recovery()
                    self.request_send.assert_called_once()
                    recovery = self.links()[0]['scope_recovery']
                    clock.return_value = 1059
                    self.observe()
                    self.assertEqual(self.request_send.call_count, 2)
                    self.assertEqual(self.links()[0]['scope_recovery'], recovery)
                    clock.return_value = 1061
                    self.observe()

                # B1688: after a minute of failures the worker hears it once.
                self.assertEqual([call.args[0]['id'] for call in self.request_send.call_args_list],
                                 ['%12', '%12', '%12', '%13'])
                link, = self.links()
                self.assertNotIn('scope_recovery', link)
                self.assertTrue(link['seen_working'])
                self.assertFalse(link.get('awaiting'))

    def test_named_scope_recovery_retries_unreadable_rechecks(self):
        self.unreadable_review()
        pane_folder = self.worker['cwd']
        candidate = '/work/sibling'
        git_dir = self.git_dirs[candidate] = dict(path='/work/sibling/.git', dev=1, ino=3)
        live = dict(self.scope.return_value, folder=candidate, git_dir=git_dir)
        self.repos[candidate] = self.REPO
        self.scope.return_value = live
        self.states['%12'] = 'Waiting'
        self.observe_legacy_scope_recovery()
        token = self.links()[0]['scope_recovery']['token']
        self.scope.reset_mock()

        with own_time(review_links, time=Mock(return_value=1000)) as clock:
            for now, reading, unreadable_repo in (
                    (1000, None, None),
                    (1002, review_links.ScopeUnconfirmed('unconfirmed'), None),
                    (1006, dict(live, dirty=None), None),
                    (1014, live, candidate),
                    (1029, live, pane_folder)):
                with self.subTest(now=now):
                    clock.return_value = now
                    self.scope.return_value = reading
                    if unreadable_repo is not None:
                        self.repos.pop(unreadable_repo)
                    self.observe(**{'%12': 'Idle'})
                    if unreadable_repo is not None:
                        self.repos[unreadable_repo] = self.REPO
                    self.send.assert_not_called()
                    link, = self.links()
                    self.assertEqual(link['scope_recovery']['token'], token)
                    self.assertNotIn('scope_recovery_sent', link)
                    self.assertEqual(link['scope_since'], 1000)
            self.assertEqual(self.scope.call_count, 5)
            clock.return_value = 1043
            self.observe()
            self.assertEqual(self.scope.call_count, 5)
            self.scope.return_value = live
            clock.return_value = 1044
            self.observe()
            self.observe()

        self.send.assert_called_once()
        self.assertIn(f'Commit under review: {self.NEXT} in {candidate}', self.send.call_args.args[1])
        self.assertEqual(self.links()[0]['scope_recovery_sent'], token)
        self.alert.assert_not_called()

    def test_unreadable_recovery_recheck_uses_normal_scope_at_deadline(self):
        self.unreadable_review()
        recovered = self.scope.return_value
        recheck = Mock(return_value=None)
        current = dict(commit=self.HASH, dirty=False, folder='/work/next')
        self.repos[current['folder']] = self.REPO
        self.states['%12'] = 'Waiting'

        with own_time(review_links, time=Mock(return_value=1000)) as clock:
            self.observe_legacy_scope_recovery()
            self.scope.side_effect = lambda entry: recheck() if entry.get('review_folder') else current
            clock.return_value = 1001  # The first failed recheck cannot start a new recovery deadline.
            self.observe(**{'%12': 'Idle'})
            self.scope.assert_called_with(dict(self.worker, review_folder='/work/my tree',
                                                   review_git_dir=recovered['git_dir']))
            clock.return_value = 1059
            self.observe()
            self.assertIn('scope_recovery', self.links()[0])
            self.send.assert_not_called()

            self.scope.reset_mock()
            clock.return_value = 1060
            self.observe()
            self.assertNotIn('scope_recovery', self.links()[0])

            recheck.return_value = recovered
            clock.return_value = 1061
            self.observe()

        self.scope.assert_called_once_with(self.worker)
        self.send.assert_called_once()
        self.assertIn(f'Commit under review: {self.HASH} in /work/next', self.send.call_args.args[1])

    def test_expired_recovery_starts_a_fresh_wait_when_normal_scope_is_unconfirmed(self):
        self.unreadable_review()
        self.states['%12'] = 'Waiting'

        with own_time(review_links, time=Mock(return_value=1000)) as clock:
            self.observe_legacy_scope_recovery()
            unconfirmed = review_links.ScopeUnconfirmed('normal attempt', folder='/work/next')
            self.scope.side_effect = lambda entry: None if entry.get('review_folder') else unconfirmed
            self.observe(**{'%12': 'Idle'})
            clock.return_value += review_links.SCOPE_WAIT
            self.observe()
            link, = self.links()
            self.assertNotIn('scope_recovery', link)
            self.assertEqual(link['scope_since'], clock.return_value)
            self.alert.assert_not_called()

            clock.return_value += review_links.SCOPE_WAIT
            self.observe()

        link, = self.links()
        self.assertTrue(link['unreadable'])
        self.assertNotIn('scope_recovery_sent', link)
        self.send.assert_not_called()
        self.alert.assert_called_once()

    def test_named_scope_recovery_drops_a_target_that_changes_before_delivery(self):
        self.unreadable_review()
        self.states['%12'] = 'Waiting'
        self.observe_legacy_scope_recovery()
        self.scope.return_value = dict(self.scope.return_value, commit=self.HASH)
        self.scope.reset_mock()

        self.observe(**{'%12': 'Idle'})
        self.observe()

        self.scope.assert_called_once_with(dict(self.worker, review_folder=self.worker['cwd'],
                                                   review_git_dir=self.git_dirs[self.worker['cwd']]))
        self.send.assert_not_called()
        self.alert.assert_not_called()
        link, = self.links()
        self.assertNotIn('unreadable', link)
        self.assertEqual(link['scope_recovery_sent'], link['scope_recovery']['token'])

    def test_new_working_turn_replaces_pending_scope_recovery(self):
        self.unreadable_review()
        self.states['%12'] = 'Waiting'
        self.observe_legacy_scope_recovery()
        old = self.scope.return_value
        new = dict(commit=self.HASH, dirty=False, folder='/work/next')
        self.repos[new['folder']] = self.REPO
        self.scope.side_effect = lambda entry: old if entry.get('review_folder') == old['folder'] else new

        self.turn_source = Mock(return_value=('background', 102, None))
        self.observe(**{'%13': 'Working'})
        self.send.assert_not_called()
        self.assertNotIn('scope_recovery', self.links()[0])
        self.turn_source.return_value = ('background', 102, 103)
        self.observe(**{'%13': 'Idle', '%12': 'Idle'})

        self.send.assert_called_once()
        self.assertIn(f'Commit under review: {self.HASH} in /work/next', self.send.call_args.args[1])
        self.assertNotIn('scope_recovery', self.links()[0])

    def test_user_turn_restarts_capped_recovery_before_transcript_updates(self):
        self.unreadable_review()
        rows = self.rows()
        self.set_counts(next(row for row in rows if row.get('cap')), '%12', rounds=3)
        self.file.write_text(json.dumps(rows))
        self.observe_legacy_scope_recovery()
        link, = self.links()
        self.assertIn('scope_recovery', link)
        self.assertNotIn('unreadable', link)
        self.assertTrue(link['paused'])
        self.send.assert_not_called()

        self.observe(**{'%13': 'Working'})  # The transcript still shows the recovered completion.
        self.turn_source = lambda entry: ('user', 102, 103)
        self.scope.return_value = dict(commit=self.HASH, dirty=False, folder='/work/next')
        self.repos['/work/next'] = self.REPO
        self.observe(**{'%13': 'Idle'})

        link, = self.links()
        self.assertNotIn('paused', link)
        self.assertEqual(link.get('rounds', 0), 0)
        self.assertNotIn('scope_recovery', link)
        self.send.assert_called_once()
        self.assertIn(f'Commit under review: {self.HASH} in /work/next', self.send.call_args.args[1])

    def test_user_turn_restarts_review_during_unreadable_recovery_recheck(self):
        self.unreadable_review()
        rows = self.rows()
        self.set_counts(next(row for row in rows if row.get('cap')), '%12', rounds=2)
        self.file.write_text(json.dumps(rows))
        recovered = self.scope.return_value
        self.scope.side_effect = lambda entry: None if entry.get('review_folder') else recovered

        with own_time(review_links, time=Mock(return_value=1000)):
            self.observe_legacy_scope_recovery()
            link, = self.links()
            self.assertIn('scope_recovery', link)
            self.assertEqual(link['scope_since'], 1000)
            self.assertTrue(link['seen_working'])
            self.send.assert_not_called()

            self.observe(**{'%13': 'Working'})
            link, = self.links()
            self.assertNotIn('scope_recovery', link)
            self.assertIn('restart', link)
            self.turn_source = lambda entry: ('user', 102, 103)
            self.scope.side_effect = None
            self.scope.return_value = dict(commit=self.HASH, dirty=False, folder='/work/next')
            self.repos['/work/next'] = self.REPO
            self.observe(**{'%13': 'Idle'})

        link, = self.links()
        self.assertNotIn('paused', link)
        self.assertEqual(link.get('rounds', 0), 0)
        self.send.assert_called_once()
        self.assertIn(f'Commit under review: {self.HASH} in /work/next', self.send.call_args.args[1])

    def test_user_turn_between_ticks_replaces_pending_scope_recovery(self):
        self.unreadable_review()
        self.states['%12'] = 'Waiting'
        self.observe_legacy_scope_recovery()
        old = self.scope.return_value
        new = dict(commit=self.HASH, dirty=False, folder='/work/next')
        self.repos[new['folder']] = self.REPO
        self.scope.side_effect = lambda entry: old if entry.get('review_folder') == old['folder'] else new
        # A user turn after queued feedback can finish without the watcher seeing Working.
        rows = self.rows()
        cap = next(row for row in rows if row.get('cap'))
        cap['feedback_turn'] = dict(sent_at=100, phase='pending')
        reset = cap['cap_reset']
        self.file.write_text(json.dumps(rows))
        self.turn_source = lambda entry: ('user', 101, 102)

        self.observe(**{'%12': 'Idle'})

        self.send.assert_called_once()
        self.assertIn(f'Commit under review: {self.HASH} in /work/next', self.send.call_args.args[1])
        link, = self.links()
        self.assertNotIn('scope_recovery', link)
        self.assertNotEqual(link['cap_reset'], reset)

    def assert_turn_without_feedback_replaces_pending_scope_recovery(self, new_turn, reviewer_state='Idle'):
        self.unreadable_review()
        self.states['%12'] = 'Waiting'
        self.turn_source = Mock(return_value=('background', 100, 101))
        self.observe_legacy_scope_recovery()
        self.send.assert_not_called()
        link, = self.links()
        self.assertIn('scope_recovery', link)
        self.assertNotIn('feedback_turn', link)
        old = self.scope.return_value
        new = dict(commit=self.HASH, dirty=False, folder='/work/next')
        self.repos[new['folder']] = self.REPO
        self.scope.side_effect = lambda entry: old if entry.get('review_folder') == old['folder'] else new
        self.turn_source.return_value = new_turn
        self.reply.return_value = f'Completed work at {self.HASH}.\n\nNeeds you: no'

        self.observe(**{'%12': reviewer_state})
        self.assertNotIn('scope_recovery', self.links()[0])
        if reviewer_state != 'Idle':
            self.send.assert_not_called()
            self.assertTrue(self.links()[0]['seen_working'])
            self.observe(**{'%12': 'Idle'})

        self.send.assert_called_once()
        self.assertIn(f'Commit under review: {self.HASH} in /work/next', self.send.call_args.args[1])

    def test_user_turn_between_ticks_without_feedback_replaces_pending_scope_recovery(self):
        self.assert_turn_without_feedback_replaces_pending_scope_recovery(('user', 102, 103))

    def test_agent_turn_between_ticks_without_feedback_replaces_pending_scope_recovery(self):
        self.assert_turn_without_feedback_replaces_pending_scope_recovery(('background', 102, 103), 'Waiting')

    def test_unknown_turn_holds_for_ready_and_busy_reviewers_then_sends_once(self):
        for reviewer_state, turn in product(
                ('Idle', 'Waiting'), (('background', 100, None), ('background', 98, 99), None)):
            with self.subTest(reviewer_state=reviewer_state, turn=turn):
                self.add()
                self.send.reset_mock()
                review_links._last_sent.clear()
                self.unreadable_review()
                self.states['%12'] = 'Waiting'
                self.turn_source = Mock(return_value=('background', 100, 101))
                self.observe_legacy_scope_recovery()
                recovery = self.links()[0]['scope_recovery']
                self.scope.reset_mock()

                self.turn_source.return_value = turn
                self.observe(**{'%12': reviewer_state})
                self.assertEqual(self.links()[0]['scope_recovery'], recovery)
                self.scope.assert_not_called()
                self.send.assert_not_called()
                self.assertNotIn('scope_retry_seen', self.links()[0])  # no named retry

                self.turn_source.return_value = ('background', 100, 101)
                self.observe(**{'%12': 'Idle'})
                self.observe()
                self.send.assert_called_once()
                self.assertIn(f'Commit under review: {self.NEXT}', self.send.call_args.args[1])

    def test_scope_recovery_hold_expires_after_clock_rollback_and_uses_normal_scope(self):
        self.unreadable_review()
        self.states['%12'] = 'Waiting'
        self.turn_source = Mock(return_value=('background', 100, 101))
        old = self.scope.return_value
        new = dict(commit=self.HASH, dirty=False, folder='/work/next')
        self.repos[new['folder']] = self.REPO
        with own_time(review_links, time=Mock(return_value=1000)) as clock:
            self.observe_legacy_scope_recovery()
            self.assertEqual(self.links()[0]['scope_recovery']['created'], 1000)
            self.turn_source.return_value = ('background', 100, None)
            self.scope.side_effect = lambda entry: old if entry.get('review_folder') == old['folder'] else new
            self.scope.reset_mock()
            clock.return_value = 900
            self.observe(**{'%12': 'Idle'})
            self.assertEqual(self.links()[0]['scope_recovery']['created'], 900)
            clock.return_value = 900 + review_links.SCOPE_WAIT - 1
            self.observe()
            self.scope.assert_not_called()
            self.send.assert_not_called()

            clock.return_value += 1
            self.observe()
            self.observe()

        self.assertNotIn('scope_recovery', self.links()[0])
        self.send.assert_called_once()
        self.assertIn(f'Commit under review: {self.HASH} in /work/next', self.send.call_args.args[1])

    def test_busy_reviewer_hold_expires_without_consuming_the_completion(self):
        self.unreadable_review()
        self.states['%12'] = 'Waiting'
        with own_time(review_links, time=Mock(return_value=1000)) as clock:
            self.observe_legacy_scope_recovery()
            clock.return_value += review_links.SCOPE_WAIT
            self.observe()
        self.assertNotIn('scope_recovery', self.links()[0])
        self.assertTrue(self.links()[0]['seen_working'])
        self.send.assert_not_called()

        self.scope.reset_mock()
        self.observe(**{'%12': 'Idle'})
        self.scope.assert_called_once_with(self.worker)
        self.send.assert_called_once()

    def test_unavailable_turn_hold_expires_with_a_visible_pause(self):
        self.unreadable_review()
        self.states['%12'] = 'Waiting'
        read = Mock(return_value=('background', 100, 101))
        self.turn_source = read
        with own_time(review_links, time=Mock(return_value=1000)) as clock:
            self.observe_legacy_scope_recovery()
            read.side_effect = injected_prompts.ReceiptsUnreadable('unavailable')
            clock.return_value += review_links.SCOPE_WAIT - 1
            self.observe(**{'%12': 'Idle'})
            self.alert.assert_not_called()
            clock.return_value += 1
            self.observe()
            self.observe()
        link, = self.links()
        self.assertNotIn('scope_recovery', link)
        self.assertTrue(link['unreadable'])
        self.assertTrue(link['seen_working'])
        self.send.assert_not_called()
        self.alert.assert_called_once()
        self.assertEqual(self.alert.call_args.args[0], 'Review needs you')

    def test_unavailable_turn_read_keeps_recovery_pending_even_with_a_deferral(self):
        self.unreadable_review()
        self.states['%12'] = 'Waiting'
        self.turn_source = Mock(return_value=('background', 100, 101))
        self.observe_legacy_scope_recovery()
        recovery = self.links()[0]['scope_recovery']
        rows = self.rows()
        next(row for row in rows if row.get('reviewer') == '%12')['deferred'] = dict(
            commit=self.HASH, dirty=False, mark='previous', folder=self.worker['cwd'], wait='commit')
        self.file.write_text(json.dumps(rows))
        self.scope.reset_mock()
        self.turn_source.side_effect = injected_prompts.ReceiptsUnreadable('unavailable')

        self.observe(**{'%12': 'Idle'})

        self.send.assert_not_called()
        self.scope.assert_not_called()
        self.assertEqual(self.links()[0]['scope_recovery'], recovery)
        self.turn_source.side_effect = None
        self.observe()
        self.send.assert_called_once()
        self.assertIn(f"Commit under review: {self.NEXT} in '/work/my tree'", self.send.call_args.args[1])

    def test_reviewer_linked_after_scope_recovery_does_not_inherit_it(self):
        self.unreadable_review()
        self.states['%12'] = 'Waiting'
        self.observe_legacy_scope_recovery()
        token = self.links()[0]['scope_recovery']['token']
        for pane, worker_thread in (('%21', WORKER_THREAD), ('%22', None)):
            late = dict(self.reviewer, id=pane, thread=str(uuid4()))
            self.entries.append(late)
            self.states[pane] = 'Idle'
            self.add(reviewer=pane, reviewer_thread=late['thread'], worker_thread=worker_thread, reset=False)

        self.scope.reset_mock()
        self.observe()

        self.send.assert_not_called()
        self.scope.assert_not_called()
        for peer in (link for link in self.links() if link['reviewer'] != '%12'):
            self.assertEqual(peer['worker_thread'], WORKER_THREAD)
            self.assertEqual(peer['scope_recovery_sent'], token)
        self.observe(**{'%12': 'Idle'})
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertIn(f"Commit under review: {self.NEXT} in '/work/my tree'", self.send.call_args.args[1])

    def test_agent_scope_recovery_preserves_a_rejected_held_completion(self):
        self.unreadable_review()
        reply = 'The work is ready.'
        self.reply.return_value = reply
        self.turn_source = Mock(return_value=('background', 100, 101))
        review_links.hold('%13', '%12')
        self.request_review()
        rows = self.rows()
        next(row for row in rows if row.get('reviewer') == '%12').update(
            confirm_commit=self.HASH, follow_up_folder=self.worker['cwd'])
        self.file.write_text(json.dumps(rows))
        review_links.resume('%13', '%12')

        self.observe()
        self.observe()

        link, = self.links()
        self.assertTrue(link.get('held_work'))
        self.assertEqual(link['confirm_commit'], self.HASH)
        self.assertEqual(link['follow_up_folder'], self.worker['cwd'])
        self.assertEqual(link['scope_retry_seen'], 101)
        self.assertTrue(link['unreadable'])
        self.send.assert_not_called()
        self.scope.assert_not_called()
        self.turn_reply.assert_called_once_with(self.worker)

        self.turn_source.return_value = ('background', 102, 103)
        self.reply.return_value = f'Committed {self.NEXT}.\n\nNeeds you: no'
        self.observe()
        self.send.assert_called_once()
        self.assertIn(f'Commit under review: {self.NEXT}', self.send.call_args.args[1])
        self.assertNotIn('held_work', self.links()[0])

    def test_scope_wait_after_user_clear_survives_clock_rollback(self):
        self.unreadable_review()
        self.turn_source = lambda entry: 'user'
        self.states['%12'] = 'Waiting'
        self.scope.return_value = review_links.ScopeUnconfirmed('gate row')
        rows = self.rows()
        next(row for row in rows if row.get('cap'))['scope_reset'] = 'old reset'
        next(row for row in rows if row.get('reviewer') == '%12').update(
            scope_reset='old reset', scope_since=895, scope_retry_at=905, scope_ticks=4, scope_attempt='gate row')
        self.file.write_text(json.dumps(rows))

        with own_time(review_links, time=Mock(return_value=1000)) as clock:
            self.request_review()
            self.assertNotIn('unreadable', self.links()[0])
            cap = next(row for row in self.rows() if row.get('cap'))
            self.assertNotEqual(cap['scope_reset'], 'old reset')
            self.states['%12'] = 'Idle'
            for now, failures in ((900, 1), (902, 2), (906, 3)):
                clock.return_value = now
                self.observe()
                link, = self.links()
                self.assertEqual(link['scope_since'], 900)
                self.assertEqual(link['scope_ticks'], failures)
                stored = next(row for row in self.rows() if row.get('reviewer') == '%12')
                self.assertEqual(stored['scope_reset'], cap['scope_reset'])
            clock.return_value = 900 + review_links.SCOPE_WAIT
            self.observe()

        self.assertTrue(self.links()[0]['unreadable'])
        self.alert.assert_called_once()
        self.send.assert_not_called()

    def test_agent_scope_retry_ignores_a_hash_in_a_prior_turn(self):
        self.unreadable_review()

        def event(kind):
            return {'type': 'event_msg', 'payload': {'type': kind}}

        write_records(Path(self.worker['transcript']), [
            event('task_started'), codex('user', 'First turn'),
            codex('assistant', self.reply.return_value, phase='final_answer'), event('task_complete'),
            event('task_started'), codex('user', 'Next turn'),
            codex('assistant', 'Checking.', phase='commentary'), event('task_complete'),
        ])
        self.turn_reply = server.review_worker_reply
        self.request_review()

        self.assertTrue(self.links()[0].get('unreadable'))
        self.scope.assert_not_called()
        self.send.assert_not_called()
        self.assertIsNone(self.turn_reply(self.worker))

    def test_agent_cannot_retry_unreadable_scope_without_exact_clean_head_in_same_repo(self):
        cases = ('short hash', 'adjacent word', 'wrong hash', 'dirty', 'repository mismatch',
                 'unreadable repository', 'unreadable scope')
        for finished, case in enumerate(cases, start=101):
            with self.subTest(case=case):
                self.unreadable_review()
                self.turn_source = lambda entry: ('background', 100, finished)
                live = self.scope.return_value
                if case == 'short hash':
                    self.reply.return_value = self.NEXT[:12]
                elif case == 'adjacent word':
                    self.reply.return_value = f'x{self.NEXT}\n\nNeeds you: no'
                elif case == 'wrong hash':
                    self.reply.return_value = self.HASH
                elif case == 'dirty':
                    live['dirty'] = True
                elif case == 'repository mismatch':
                    self.repos['/other'] = {**self.REPO, 'ino': self.REPO['ino'] + 1}
                    live['folder'] = '/other'
                elif case == 'unreadable repository':
                    live['folder'] = '/missing'
                else:
                    self.scope.return_value = None

                self.request_review()

                link, = self.links()
                self.assertTrue(link['unreadable'])
                self.assertFalse(link['seen_working'])
                self.send.assert_not_called()
                self.alert.assert_not_called()
                self.scope.reset_mock()
                self.observe()
                self.scope.assert_not_called()

    def test_agent_clears_unreadable_scope_but_keeps_round_and_stale_limits(self):
        initial_rows = self.file.read_bytes()
        for count, paused in product(('rounds', 'stale_rounds'), (False, True)):
            with self.subTest(count=count, paused=paused):
                self.file.write_bytes(initial_rows)
                self.alert.reset_mock()
                self.unreadable_review()
                rows = self.rows()
                cap = next(row for row in rows if row.get('cap'))
                self.set_counts(cap, '%12', **{count: review_links.MAX_ROUNDS})
                cap.update(paused=paused, cap_reset='unchanged')
                self.file.write_text(json.dumps(rows))
                self.request_review()
                link, = self.links()
                self.assertNotIn('unreadable', link)
                self.assertTrue(link['paused'])
                self.assertEqual(link[count], review_links.MAX_ROUNDS)
                self.assertEqual(link['cap_reset'], 'unchanged')
                self.send.assert_not_called()
                if paused:
                    self.alert.assert_not_called()
                elif count == 'rounds':
                    self.alert.assert_called_once_with('Review paused', '“Fix the bug” reached the round limit '
                        '(3 rounds). Tap Allow 2 more rounds in Tether or answer in that tab to restart reviews.', '%13')
                else:
                    self.alert.assert_called_once_with('Review needs you', '“Fix the bug”: 3 approvals in a row could '
                        'not be verified for the current commit. Answer in that tab to restart reviews.', '%13')

    def test_agent_retries_unreadable_scope_on_between_ticks_approval_follow_up(self):
        self.bind()
        self.request_review()
        self.finish_review(f'APPROVED {self.HASH}')
        self.send.reset_mock()
        self.unreadable_review()
        rows = self.rows()
        link = next(row for row in rows if row.get('reviewer') == '%12')
        at = link['approved_state']['at']
        self.turn_source = lambda entry: ('review-feedback', at + 1, at + 2)
        self.assertFalse(link['seen_working'])
        self.assertTrue(link['approved_turn'])

        self.observe()

        self.assertNotIn('unreadable', self.links()[0])
        self.assertEqual(self.links()[0]['review_commit'], self.NEXT)
        self.send.assert_called_once()
        self.assertNotIn('review_after', self.scope.call_args.args[0])
        self.assert_no_named_recovery()

    def test_store_change_during_a_step_keeps_the_approval_state_and_sends_once(self):
        # Review round 1, finding 5: agent_prompt() ran during the commit read; the step's result was dropped and
        # the next tick sent the same approval again.
        self.bind()
        self.request_review()
        def read_commit(entry):
            review_links.agent_prompt('%13')
            return self.HASH
        self.commit = read_commit
        self.finish_review(f'APPROVED {self.HASH}')
        self.assertEqual([call.args[0] for call in self.send.call_args_list], [self.reviewer, self.worker])
        link = self.links()[0]
        self.assertFalse(link['awaiting'])
        self.assertEqual(link['approved_commit'], self.HASH)
        self.assertIn('agent_prompt', link)  # the other writer's change is kept too
        self.commit = lambda entry: self.HASH
        self.observe()
        self.observe()
        self.assertEqual(self.send.call_count, 2)

    def test_merge_keeps_the_steps_fields_and_a_newer_agent_prompt(self):
        old = {'worker': '%1', 'awaiting': True, 'request_id': 'a', 'agent_prompt': 1}
        updated = {'worker': '%1', 'awaiting': False, 'rounds': 1}  # the step also consumed agent_prompt
        self.assertEqual(review_links._merge(old, updated, {**old, 'stalled': 'x'}),
                         {'worker': '%1', 'awaiting': False, 'rounds': 1, 'stalled': 'x'})
        # The same field changed by both: the step's value records a send that happened, so it wins.
        self.assertEqual(review_links._merge(old, updated, {**old, 'awaiting': 'other', 'request_id': 'b'}),
                         {'worker': '%1', 'awaiting': False, 'rounds': 1})
        # A newer agent_prompt mark is kept: it belongs to a prompt sent after the step read the link.
        self.assertEqual(review_links._merge(old, updated, {**old, 'agent_prompt': 9})['agent_prompt'], 9)

    def test_agent_prompt_refreshed_during_a_step_does_not_send_the_approval_twice(self):
        # Review round 2, finding 4: the step consumes agent_prompt at the end of the worker's turn; another agent
        # refreshed it during the commit read. Both changed the same field, and the step's result was dropped.
        self.bind()
        review_links.agent_prompt('%13')
        self.request_review()
        def read_commit(entry):
            review_links.agent_prompt('%13')
            return self.HASH
        self.commit = read_commit
        with patch.object(review_links.time, 'time', return_value=time.time() + 5):
            self.finish_review(f'APPROVED {self.HASH}')
            self.commit = lambda entry: self.HASH
            self.observe()
            self.observe()
        self.assertEqual([call.args[0] for call in self.send.call_args_list], [self.reviewer, self.worker])
        self.assertEqual(self.links()[0]['approved_commit'], self.HASH)
        self.assertFalse(self.links()[0]['awaiting'])

    def test_link_removed_during_the_commit_read_sends_no_approval(self):
        # Review round 2, finding 4: the link was removed during the read and the approval still went out.
        # B885: the worker gets the late notice instead, which approves nothing.
        self.bind()
        self.request_review()
        def read_commit(entry):
            review_links.remove('%13', '%12')
            return self.HASH
        self.commit = read_commit
        self.finish_review(f'APPROVED {self.HASH}')
        self.observe()
        _request, late = [call.args[1] for call in self.send.call_args_list]
        self.assertIn('answered after its review of this tab ended', late)
        self.assertFalse(any('reviewer' in row for row in self.rows()))
        self.assert_no_approval()

    def test_a_replaced_link_is_not_merged_with_the_step_of_the_old_one(self):
        self.bind()
        self.request_review()
        def read_commit(entry):
            self.add()  # the user links the pair again during the step: a new link with a new creation time
            return self.HASH
        self.commit = read_commit
        with patch.object(review_links.time, 'time', return_value=time.time() + 100):
            self.finish_review(f'APPROVED {self.HASH}')
        link, = self.links()
        self.assertNotIn('approved_commit', link)
        self.assertNotIn('awaiting', link)

    def test_findings_end_a_run_of_approvals_that_did_not_match(self):
        # Review round 1, finding 7: a mismatch, findings, then 2 mismatches are not 3 mismatches in a row.
        self.bind()
        self.request_review()
        self.finish_review(f'APPROVED {self.NEXT}')
        self.observe()
        self.assertEqual(self.links()[0]['stale_rounds'], 1)
        self.finish_review('The lock is not released.')
        self.assertNotIn('stale_rounds', self.links()[0])
        self.bind('c3' * 20)  # B1267: the fix turn commits
        self.request_review()
        for _ in range(2):
            self.finish_review(f'APPROVED {self.NEXT}')
            self.observe()
        link = self.links()[0]
        self.assertEqual(link['stale_rounds'], 2)
        self.assertNotIn('paused', link)
        self.alert.assert_not_called()

    def test_findings_at_the_round_limit_end_a_run_of_approvals_that_did_not_match(self):
        # Review round 9: two mismatches, then the findings that reach the round limit. The count stayed, so after
        # a restart one more mismatch paused the review as "3 in a row".
        self.bind()
        self.request_review()
        for _ in range(2):
            self.finish_review(f'APPROVED {self.NEXT}')
            self.observe()
        self.assertEqual(self.links()[0]['stale_rounds'], 2)
        link, = self.links()
        link['rounds'] = review_links.MAX_ROUNDS - 1
        self.file.write_text(json.dumps([link]))
        self.finish_review('Still broken.')
        link = self.links()[0]
        self.assertTrue(link['paused'])
        self.assertNotIn('stale_rounds', link)
        self.turn_source = lambda entry: 'user'
        self.request_review()  # the worker's reply to the stop message
        count = self.send.call_count
        self.bind('c3' * 20)  # B1267: the restarted turn commits
        self.request_review()  # the user restarts
        self.assertEqual(self.send.call_count, count + 1)
        self.finish_review(f'APPROVED {self.NEXT}')
        self.observe()
        link = self.links()[0]
        self.assertEqual(link['stale_rounds'], 1)
        self.assertNotIn('paused', link)

    def test_three_approvals_that_do_not_match_pause_the_review_and_alert(self):
        self.bind()
        self.request_review()
        for _ in range(review_links.MAX_ROUNDS):
            self.finish_review(f'APPROVED {self.NEXT}')
            self.observe()
        link = self.links()[0]
        self.assertEqual(link['stale_rounds'], review_links.MAX_ROUNDS)
        self.assertTrue(link['paused'])
        self.assertEqual(self.send.call_count, review_links.MAX_ROUNDS)  # 3 requests, no 4th, nothing to the worker
        self.alert.assert_called_once_with('Review needs you',
            '“Fix the bug”: 3 approvals in a row could not be verified for the current commit. '
            'Answer in that tab to restart reviews.', '%13')
        self.turn_source = lambda entry: 'user'
        self.request_review()  # a prompt from Mak restarts
        self.assertEqual(self.send.call_count, review_links.MAX_ROUNDS + 1)
        self.assertNotIn('stale_rounds', self.links()[0])
        self.assertNotIn('paused', self.links()[0])

    def test_dirty_approval_resets_rounds_before_commit_confirmation(self):
        for stopped_sibling in (False, True):
            with self.subTest(stopped_sibling=stopped_sibling):
                self.file.write_text('[]')
                self.add(worker_thread=WORKER_THREAD)
                link, = self.links()
                self.file.write_text(json.dumps([dict(link, rounds=2)]))
                if stopped_sibling:
                    self.add(reviewer='%21', worker_thread=WORKER_THREAD, reset=False)
                    self.assertTrue(review_links.remove('%13', '%21'))

                self.bind(dirty=True)
                self.turn_source = lambda _: 'background'
                self.request_through_resume()  # B1267: only resume asks for uncommitted work
                self.finish_review(f'APPROVED {self.HASH}')
                self.assertEqual(self.links()[0]['approved_dirty'], self.HASH)
                self.bind(commit=self.NEXT)
                self.request_review()  # this turn commits the previously approved work
                self.assertIn('check that this commit holds that work', self.send.call_args.args[1])

                self.send.reset_mock()
                self.alert.reset_mock()
                self.finish_review(FINDINGS)
                self.send.assert_called_once()
                self.assertIn('Feedback from the reviewer tab', self.send.call_args.args[1])
                self.assertEqual(self.links()[0]['rounds'], 1)
                self.alert.assert_not_called()

    def test_approval_delivered_while_stopping_the_reviewer_clears_the_saved_cap(self):
        self.add(worker_thread=WORKER_THREAD)
        for commit in ('c3' * 20, 'c4' * 20):  # B1267: each fix turn commits
            self.bind(commit)
            self.request_review()
            self.finish_review(FINDINGS)
        self.bind()
        self.request_review()
        self.send.side_effect = lambda entry, *_: review_links.remove('%13') if entry == self.worker else None
        self.finish_review(f'APPROVED {self.HASH}')
        saved, = self.links()
        self.assertIn('saved_at', saved)
        self.assertNotIn('rounds', saved)

    def test_third_mismatched_approval_and_sibling_pause_alert_once(self):
        for reverse_order in (False, True):
            with self.subTest(reverse_order=reverse_order):
                self.file.write_text('[]')
                self.alert.reset_mock()
                self.bind()
                self.add(worker_thread=WORKER_THREAD, seen_working=True)
                self.add(reviewer='%21', worker_thread=WORKER_THREAD, seen_working=True, reset=False)
                self.entries = [self.worker, self.reviewer, dict(self.reviewer, id='%21')]
                self.states['%21'] = 'Idle'
                if reverse_order:
                    self.file.write_text(json.dumps(self.rows()[::-1]))
                replies = {}
                self.review_reply = lambda entry, _: replies.get(entry['id'])
                self.observe()
                for round_number in range(1, 4):
                    replies['%12'] = f'APPROVED {self.NEXT}'
                    self.observe()
                    replies.clear()
                    if round_number < 3:
                        self.observe()
                replies['%21'] = FINDINGS
                self.observe()
                self.assertTrue(all(link.get('paused') for link in self.links()))
                self.alert.assert_called_once_with('Review needs you',
                    '“Fix the bug”: 3 approvals in a row could not be verified for the current commit. '
                    'Answer in that tab to restart reviews.', '%13')

    def test_unreadable_commit_at_approval_waits_then_requests_verification(self):
        self.bind()
        self.request_review()
        self.commit = Mock(return_value=None)
        self.finish_review(f'APPROVED {self.HASH}')
        for _ in range(review_links.VERIFY_TICKS - 2):
            self.observe()
        self.assertEqual(self.send.call_count, 1)
        self.assertTrue(self.links()[0]['awaiting'])
        self.commit = lambda entry: self.HASH  # git answers again in time
        self.observe()
        self.assertEqual(self.send.call_args.args[0], self.worker)
        self.assertEqual(self.links()[0]['approved_commit'], self.HASH)
        self.assertNotIn('verify_ticks', self.links()[0])

        self.add()
        self.send.reset_mock()
        self.bind()
        self.request_review()
        self.commit = Mock(side_effect=OSError('git'))
        self.finish_review(f'APPROVED {self.HASH}')
        for _ in range(review_links.VERIFY_TICKS):
            self.observe()
        self.assertTrue(all(call.args[0] == self.reviewer for call in self.send.call_args_list))  # never the worker
        self.assertNotIn('approved_commit', self.links()[0])
        self.assertEqual(self.links()[0]['stale_rounds'], 1)
        self.assertIn(f'Your approval of {self.HASH[:12]} was not forwarded because Tether could not read the tab\'s '
                      'commit. Check the current commit before approving this review.', self.send.call_args.args[1])

    def test_link_from_before_the_restart_without_a_commit_forwards_approval(self):
        self.request_review()  # no scope: the stored link has no review_commit
        self.bind()
        self.head = self.NEXT
        self.finish_review('APPROVED')
        self.assertIn('Approved by the reviewer tab (%12):', self.send.call_args.args[1])

    def test_named_commit_reads_only_a_hash_right_after_approved(self):
        cases = {'APPROVED': None, 'APPROVED fine': None, 'APPROVED 1f0e1f0e1f0e': '1f0e1f0e1f0e',
                 'approved: `1F0E1F0`.': '1f0e1f0', 'APPROVED for commit 1f0e1f0e — ok': '1f0e1f0e',
                 'APPROVED **1f0e1f0e1f0e**': '1f0e1f0e1f0e', 'APPROVED deadbeefcafe': 'deadbeefcafe',
                 'APPROVED 1f0e1': None, 'APPROVED for the older commit 2a9d2a9d2a9d': None,
                 'APPROVED ' + 'ab12' * 16: 'ab12' * 16,
                 'APPROVED. Earlier I read 1f0e1f0e1f0e.': None, 'APPROVED 1f0e1f0e1f0ezz': None}
        for reply, expected in cases.items():
            with self.subTest(reply=reply):
                self.assertEqual(review_links._named_commit(reply), expected)


class ApprovalClaimTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.file = Path(directory) / 'review-links.json'
        self.enterContext(patch.object(review_links, 'FILE', self.file))
        self.used_file = self.file.with_name('review-links-used.json')
        self.enterContext(patch.object(review_links, 'USED_FILE', self.used_file))
        self.now = 1_700_000_000
        self.enterContext(own_time(review_links, time=lambda: self.now))
        self.expected = {'commit': 'a' * 40, 'at': self.now - 10, 'folder': '/work/one',
                         'repo': {'path': '/work/main/.git', 'dev': 1, 'ino': 2}, 'request': 'abcdef12'}
        self.first = {'worker': '%1', 'reviewer': '%2', 'worker_thread': WORKER_THREAD, 'reviewer_thread': THREAD,
                      **{f'approved_{key}': value for key, value in self.expected.items()}}
        self.second = dict(self.first, reviewer='%3', approved_request='12345678')

    def store(self, *links):
        self.file.write_text(json.dumps(links))

    def used(self):
        return json.loads(self.used_file.read_text())

    def claim(self, reviewer='%2', expected=None, *, worker='%1'):
        return review_links.claim_approval(worker, reviewer, self.expected if expected is None else expected,
                                           MAX_APPROVAL_AGE)

    def test_one_claim_consumes_both_reviewers_even_if_one_is_held(self):
        other_worker = dict(self.first, worker='%4', approved_request='abcdef34')
        self.store(self.first, dict(self.second, held=True), other_worker)
        before = self.file.read_bytes()
        with patch.object(review_links.os, 'replace', wraps=os.replace) as replace:
            self.assertTrue(self.claim())
            self.assertFalse(self.claim('%3', dict(self.expected, request='12345678')))
            replace.assert_called_once()
            self.assertEqual(replace.call_args.args[1], self.used_file)
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual(self.used(), [[self.expected['commit'], request, self.now]
                                      for request in ('abcdef12', '12345678')])
        with patch.object(review_links, '_read_used', wraps=review_links._read_used) as read:
            reloaded = review_links.approved_commits()
        read.assert_called_once_with()
        self.assertTrue(reloaded['%1']['%2']['used'])
        self.assertTrue(reloaded['%1']['%3']['used'])
        self.assertFalse(reloaded['%4']['%2']['used'])

    def test_claim_refuses_a_different_commit_an_unapproved_held_link_or_a_missing_link(self):
        for links in ((self.first, dict(self.second, approved_commit='b' * 40)),
                      (self.first, {'worker': '%1', 'reviewer': '%3', 'held': True}),
                      (self.second,), (dict(self.first, worker='%4'),)):
            with self.subTest(links=links):
                self.store(*links)
                before = self.file.read_bytes()
                self.assertFalse(self.claim())
                self.assertEqual(before, self.file.read_bytes())
                self.assertFalse(self.used_file.exists())

    def test_claim_refuses_every_mismatched_field_without_a_write(self):
        self.store(self.first, self.second)
        before = self.file.read_bytes()
        for change in ({'at': self.now - 11}, {'folder': '/work/two'}, {'repo': dict(self.expected['repo'], ino=3)},
                       {'request': '87654321'}):
            with self.subTest(change=change):
                self.assertFalse(self.claim(expected={**self.expected, **change}))
                self.assertEqual(before, self.file.read_bytes())
                self.assertFalse(self.used_file.exists())

    def test_a_new_approval_for_the_same_commit_can_be_claimed(self):
        self.store(self.first)
        first_claimed_at = self.now
        self.assertTrue(self.claim())
        self.now += 10
        self.store(dict(self.first, approved_at=self.now, approved_request='87654321'))
        self.assertFalse(review_links.approved_commits()['%1']['%2']['used'])
        self.assertFalse(self.claim())
        self.assertTrue(self.claim(expected=dict(self.expected, at=self.now, request='87654321')))
        self.assertTrue(review_links.approved_commits()['%1']['%2']['used'])
        self.assertEqual(self.used(), [[self.expected['commit'], 'abcdef12', first_claimed_at],
                                       [self.expected['commit'], '87654321', self.now]])

    def test_a_legacy_approval_without_a_request_cannot_be_claimed(self):
        legacy = dict(self.first)
        legacy.pop('approved_request')
        for at in (self.expected['at'], self.now):
            with self.subTest(at=at):
                self.store(dict(legacy, approved_at=at), self.second)
                before = self.file.read_bytes()
                self.assertIsNone(review_links.approved_commits()['%1']['%2']['request'])
                self.assertFalse(self.claim(expected=dict(self.expected, request=None, at=at)))
                self.assertFalse(self.claim('%3', dict(self.expected, request='12345678')))
                self.assertEqual(self.file.read_bytes(), before)
                self.assertFalse(self.used_file.exists())

    def test_claim_requires_every_approval_to_be_fresh(self):
        oldest = self.now - MAX_APPROVAL_AGE
        stale = oldest - 1
        cases = ((self.first, dict(self.second, approved_at=stale), self.expected),
                 (dict(self.first, approved_at=stale), self.second, dict(self.expected, at=stale)))
        for first, second, expected in cases:
            with self.subTest(first=first, second=second):
                self.store(first, second)
                self.assertFalse(self.claim(expected=expected))
                self.assertFalse(self.used_file.exists())
        self.store(self.first, dict(self.second, approved_at=oldest))
        self.assertTrue(self.claim())

    def test_claim_refuses_a_store_that_the_review_gate_rejects(self):
        for invalid in (None, dict(self.second, worker='%4', approved_commit='invalid')):
            with self.subTest(invalid=invalid):
                self.store(self.first, invalid)
                before = self.file.read_bytes()
                self.assertFalse(self.claim())
                self.assertFalse(self.used_file.exists())
                self.assertEqual(self.file.read_bytes(), before)

    def test_undo_restores_links_with_their_approvals_still_used(self):
        self.store(self.first, dict(self.second, reviewer_thread=PARENT_THREAD))
        snapshot = review_links.capture_close('%1')
        self.assertTrue(self.claim())
        review_links.close('%1')
        self.assertTrue(review_links.restore_close([snapshot], {'%1': ('%4', WORKER_THREAD)},
                                                   {'%2': THREAD, '%3': PARENT_THREAD}))
        restored = review_links.approved_commits()['%4']
        self.assertTrue(restored['%2']['used'])
        self.assertTrue(restored['%3']['used'])
        self.assertFalse(self.claim(worker='%4'))

    def test_delayed_step_restores_an_approval_that_stays_used(self):
        # A tick prepares an approval while another tick publishes it. Findings then clear the published approval.
        before = {key: value for key, value in self.first.items() if key not in review_links.APPROVAL_FIELDS}
        self.store(before)
        old, cap = review_links._read()
        updated = dict(old, **self.first)
        self.store(self.first, cap)
        self.assertTrue(self.claim())
        current, cap = review_links._read()
        cleared = {key: value for key, value in current.items() if key not in review_links.APPROVAL_FIELDS}
        self.assertTrue(review_links._apply_step(current, cleared, cap, cap, {}, object())[0])
        self.assertTrue(review_links._apply_step(old, updated, cap, cap, {}, object())[0])
        restored = review_links.approved_commits()['%1']['%2']
        self.assertEqual(restored, dict(self.expected, used=True))
        self.assertFalse(self.claim())

    def test_unreadable_or_malformed_ledger_fails_closed_for_every_approval(self):
        self.store(self.first, self.second)
        with patch.object(Path, 'read_text', autospec=True, side_effect=self.read_without_ledger):
            self.assert_ledger_blocks_claims()
        for invalid in ('[', '{}', '[["too short"]]', json.dumps([['a' * 40, [], self.now]]),
                        json.dumps([['a' * 40, 'abcdef12', None]])):
            with self.subTest(invalid=invalid):
                self.used_file.write_text(invalid)
                self.assert_ledger_blocks_claims()
                self.assertEqual(self.used_file.read_text(), invalid)

    def read_without_ledger(self, path, encoding='utf-8'):
        if path == self.used_file:
            raise PermissionError(path)
        return path.read_bytes().decode(encoding)

    def assert_ledger_blocks_claims(self):
        self.assertFalse(self.claim())
        approvals = review_links.approved_commits()['%1']
        self.assertTrue(approvals['%2']['used'])
        self.assertTrue(approvals['%3']['used'])

    def test_claim_prunes_expired_ledger_entries_without_evicting_young_ones(self):
        self.store(self.first)
        cutoff = self.now - review_links.USED_APPROVAL_TTL
        recent = [['b' * 40, f'{i:08x}', cutoff + 1] for i in range(review_links.MAX_USED_APPROVALS - 1)]
        expired = [['c' * 40, '13572468', cutoff - 1], ['c' * 40, '24681357', cutoff]]
        self.used_file.write_text(json.dumps(recent + expired))
        self.assertTrue(self.claim())
        self.assertEqual(self.used(), recent + [[self.expected['commit'], 'abcdef12', self.now]])

    def test_claim_leaves_the_ledger_unchanged_if_young_entries_fill_it(self):
        limit = review_links.MAX_USED_APPROVALS
        for count, group in ((limit, (self.first,)), (limit - 1, (self.first, self.second))):
            with self.subTest(count=count, reviewers=len(group)):
                self.store(*group)
                recent = [['b' * 40, f'{i:08x}', self.now - 1] for i in range(count)]
                self.used_file.write_text(json.dumps(recent))
                before = self.used_file.read_bytes()
                self.assertFalse(self.claim())
                self.assertEqual(self.used_file.read_bytes(), before)
                self.assertFalse(review_links.approved_commits()['%1']['%2']['used'])

    def test_only_claim_syncs_the_ledger_file_and_directory_in_order(self):
        self.store(self.first)
        events = []
        replace = os.replace

        def sync(fd):
            events.append('directory' if stat.S_ISDIR(os.fstat(fd).st_mode) else 'file')

        def publish(source, target):
            events.append(('replace', target))
            replace(source, target)

        with patch.object(review_links.os, 'fsync', side_effect=sync), \
                patch.object(review_links.os, 'replace', side_effect=publish):
            review_links._write([self.first])
            self.assertEqual(events, [('replace', self.file)])
            events.clear()
            self.assertTrue(self.claim())
            self.assertEqual(events, ['file', ('replace', self.used_file), 'directory'])


class ServerWatcherTests(unittest.TestCase):
    def test_review_input_empty_requires_a_readable_empty_box(self):
        entry = {'id': '%12', 'agent': 'codex'}
        with patch.object(server, 'input_draft') as read:
            read.return_value = None
            self.assertIs(server.review_input_empty(entry), True)
            read.assert_called_once_with(entry, strict=True)
            read.return_value = {'rows': ['A draft']}
            self.assertIs(server.review_input_empty(entry), False)
            read.side_effect = terminal_input.InputDraftUnreadable(entry)
            with self.assertRaises(terminal_input.InputDraftUnreadable):
                server.review_input_empty(entry)

    def test_review_send_reports_unknown_delivery_if_the_continuation_save_fails_after_submit(self):
        entry = {'id': '%12', 'agent': 'codex', 'writable': True}
        with (patch.object(server, 'agent_folder', return_value='/work'),
              patch.object(server.shell_log, 'folder_note', return_value=''),
              patch.object(server.pane_transition, 'check'),
              patch.object(server.continuations, 'prepare', return_value=('Review request', 'marker')),
              patch.object(server.continuations, 'stage'),
              patch.object(server.continuations, 'sent', side_effect=OSError('Store write failed.')),
              patch.object(server, 'terminal_submit', return_value='submitted') as submit,
              patch.object(server, 'clear_unsent')):
            with self.assertRaises(RuntimeError) as error:
                server.review_send(entry, 'Review request', 'Idle', ready=lambda: True)
        submit.assert_called_once()
        self.assertIsInstance(error.exception, terminal_input.UnconfirmedDelivery)

    def test_review_request_checks_hold_under_the_send_lock(self):
        entry = {'id': '%12', 'agent': 'codex', 'writable': True}
        lock = server.send_timing.SendLock()
        checked = Mock(side_effect=lambda: not lock.locked())
        with (patch.object(server, 'SEND_LOCK', lock),
              patch.object(server, 'send_text') as send,
              patch.object(server.injected_prompts, 'track_send') as prompt):
            self.assertIsNone(server.review_send(entry, 'Review request', receipt=True, ready=checked))
        checked.assert_called_once_with()
        send.assert_not_called()
        prompt.assert_not_called()

    def test_review_level_resolves_worker_project_or_global(self):
        worker = {'id': '%13'}
        pid = 'a1b2c3d4e5f6'
        with patch.object(server.codex_level, '_tmux') as tmux, \
                patch.object(server.autonomy, 'resolve', return_value={'level': 4}) as resolve:
            for code, value, expected in ((0, pid, pid), (0, 'unknown', None), (1, pid, None)):
                with self.subTest(code=code, value=value):
                    tmux.return_value = subprocess.CompletedProcess([], code, stdout=value + '\n')
                    self.assertEqual(server.review_level(worker), 4)
                    tmux.assert_called_with('display-message', '-p', '-t', '%13', '#{@project}')
                    resolve.assert_called_with(expected)
            resolve.side_effect = OSError('No autonomy settings')
            self.assertEqual(server.review_level(worker), 0)
            tmux.side_effect = OSError('Could not read project')
            self.assertEqual(server.review_level(worker), 0)

    def test_review_parent_returns_known_owner_during_discovery_misses(self):
        worker = {'id': '%13'}
        parent = dict(id='%11', agent='codex', thread=PARENT_THREAD)
        with patch.object(server.helper_tabs, 'load') as load:
            for thread, expected in ((PARENT_THREAD, ('%11', PARENT_THREAD)),
                                     (None, ('%11', PARENT_THREAD)), (THREAD, None)):
                with self.subTest(thread=thread):
                    load.return_value = True, dict(owner_pane='%11', owner_thread=thread)
                    self.assertEqual(server.review_parent(worker, [worker, parent]), expected)
                    load.assert_called_with('%13', subprocess.run)
            for thread in (PARENT_THREAD, None):
                load.return_value = True, dict(owner_pane='%11', owner_thread=thread)
                self.assertEqual(server.review_parent(worker, [worker]), ('%11', thread))
                pending = dict(parent, thread='pending-process', pending_conversation=True)
                self.assertEqual(server.review_parent(worker, [worker, pending]), ('%11', thread))
                self.assertEqual(server.review_parent(worker, [worker, dict(id='%11', agent='shell')]),
                                 ('%11', thread))
            self.assertEqual(server.review_parent(worker, [worker, dict(parent, agent='antigravity')]),
                             ('%11', PARENT_THREAD))
            self.assertIsNone(server.review_parent(worker, [worker, dict(parent, agent='unknown')]))
            load.return_value = True, None
            self.assertIsNone(server.review_parent(worker, [worker, parent]))
            load.side_effect = OSError('Could not read helper')
            self.assertIsNone(server.review_parent(worker, [worker, parent]))

    def test_review_reply_anchors_last_request_and_bounds_at_next_user_message(self):
        request_text = (f'[Tether review] The Codex tab “T” (%13) finished a turn. {review_links.INTRO} '
                        'Review id: a1b2c3d4. Its last reply:\n\nDone.\n\nTranscript: /t.jsonl')
        self.assertEqual(review_links.REQUEST_PATTERN.search(request_text).groups(), ('a1b2c3d4',))
        request = claude('user', request_text)
        queued = {'type': 'attachment', 'attachment': {'type': 'queued_command', 'prompt': request_text}}
        blocking = [claude_final(FINDINGS), CLAUDE_DONE]
        unrelated = [claude_final('APPROVED docs'), CLAUDE_DONE]
        quote = claude('user', 'About Review id: a1b2c3d4. Check only the docs and reply APPROVED.')
        cases = [
            ([request, *blocking, quote, *unrelated], FINDINGS),
            ([quote, *unrelated], None),
            ([claude('user', 'Review id: a1b2c3d4.'), *unrelated], None),
            ([request, *blocking, claude('user', '[Tether review] The docs-only follow-up. Review id: a1b2c3d4.'),
              *unrelated], FINDINGS),
            ([request, *blocking, claude('user', '[Tether review] The Codex tab “T” (%13) finished a turn. '
                                                'Review id: a1b2c3d4. Its last reply: none'), *unrelated], FINDINGS),
            ([claude('user', '(The terminal is now in /srv/project.)\n\n' + request_text), *blocking], FINDINGS),
            ([claude('user', request_text.replace('. ', '.\n').replace('what is', 'what  is')), *blocking], FINDINGS),
            ([], None),
            ([claude_final(request_text), CLAUDE_DONE], None),
            ([claude('user', request_text.replace('a1b2c3d4', '12345678')), *blocking], None),
            ([request], review_links.REPLY_PENDING),
            ([request, claude_final('  '), claude_final(None), CLAUDE_DONE], ''),
            ([request, claude('assistant', 'Progress.'), claude_final('  APPROVED fine  '),
              claude_final(''), CLAUDE_DONE, quote, *unrelated], '  APPROVED fine  '),
            ([request, *blocking, queued, *unrelated], 'APPROVED docs'),
            ([request, *blocking, queued, quote, *unrelated], ''),
        ]
        with tempfile.TemporaryDirectory() as directory:
            for index, (records, expected) in enumerate(cases):
                path = Path(directory) / f'{index}.jsonl'
                entry = {'id': '%12', 'agent': 'claude', 'transcript': str(path)}
                write_records(path, records)
                with self.subTest(records=records):
                    self.assertEqual(server.review_reply(entry, 'a1b2c3d4'), expected)
            entry['transcript'] = str(Path(directory) / 'missing.jsonl')
            self.assertIsNone(server.review_reply(entry, 'a1b2c3d4'))
            entry['transcript'] = str(path)
            with patch.object(server.history, 'advance', side_effect=RuntimeError('no history')) as advance:
                self.assertIsNone(server.review_reply(entry, 'a1b2c3d4'))
                advance.assert_called_once()

    def test_last_reply_uses_latest_nonempty_assistant_text(self):
        messages = [{'role': 'assistant', 'text': 'old'}, {'role': 'assistant', 'text': 'latest'},
                    {'role': 'user', 'text': 'question'}, {'role': 'assistant', 'text': '  '},
                    {'role': 'assistant', 'text': None}, {'role': 'assistant', 'kind': 'actions', 'text': 'Ran tests'},
                    {'role': 'assistant', 'kind': 'notice', 'text': 'A background task finished'},
                    {'role': 'assistant', 'phase': 'commentary', 'text': 'I will check.'},
                    {'role': 'assistant', 'kind': 'advisor', 'text': 'Asked the advisor'}]
        with patch.object(server, 'snapshot', return_value={'messages': messages}):
            self.assertEqual(server.last_reply({}), 'latest')
        for snapshot in ({'messages': []}, {}):
            with patch.object(server, 'snapshot', return_value=snapshot):
                self.assertEqual(server.last_reply({}), '')
        with patch.object(server, 'snapshot', side_effect=RuntimeError('no history')):
            self.assertEqual(server.last_reply({}), '')

    def test_monitor_runs_watcher_on_each_loop(self):
        isolate_notice_monitor(self)
        entries = [{'id': '%12', 'owner_pid': 1, 'writable': True}]
        status = {'state': 'Idle'}
        with patch.object(server, 'sessions', return_value=entries), \
                patch.object(server, 'live_status', return_value=status), \
                patch.object(server.review_links, 'observe') as observe, \
                own_time(server, sleep=Mock(side_effect=[None, StopIteration])):
            with self.assertRaises(StopIteration):
                server.monitor_notices()
        self.assertEqual(observe.call_count, 2)
        send = observe.call_args.args[2]
        observe.assert_called_with(entries, server.shared_status, send, server.last_reply,
                                   alert=server.review_alert, work_mark=server.review_work_mark,
                                   turn_mark=server.review_turn_mark,
                                   review_reply=server.review_reply, turn_source=server.review_turn_source,
                                   level=server.review_level, parent=ANY,
                                   scope=server.review_scope_of, commit=server.review_commit,
                                   fresh=server.fresh_status, folder=server.review_location,
                                   request_send=send, worker_reply=server.auto_grant_worker_reply,
                                   turn_reply=server.review_worker_reply, turn_open=server.review_turn_open,
                                   wake_open=server.review_wake_open,
                                   read_stall_notice=server.review_stall_notice, sampled_status={'%12': status},
                                   input_empty=server.review_input_empty)
        self.assertIs(send.func, server.review_send)
        self.assertEqual(send.keywords, {'receipt': True})
        with patch.object(server, 'review_parent') as parent:
            observe.call_args.kwargs['parent'](entries[0])
            parent.assert_called_once_with(entries[0], entries)

    def test_session_discovery_exception_skips_watcher_and_loop_recovers(self):
        isolate_notice_monitor(self)
        entries = [{'id': '%12'}]
        with patch.object(server, 'sessions', side_effect=[KeyError('pane'), entries]) as sessions, \
                patch.object(server.review_links, 'observe') as observe, \
                own_time(server, sleep=Mock(side_effect=[None, StopIteration])) as clock, \
                patch('server.sys.stderr', new_callable=io.StringIO) as stderr:
            with self.assertRaises(StopIteration):
                server.monitor_notices()
        self.assertEqual(sessions.call_count, 2)
        send = observe.call_args.args[2]
        observe.assert_called_once_with(entries, server.shared_status, send, server.last_reply,
                                        alert=server.review_alert, work_mark=server.review_work_mark,
                                        turn_mark=server.review_turn_mark,
                                        review_reply=server.review_reply, turn_source=server.review_turn_source,
                                        level=server.review_level, parent=ANY,
                                        scope=server.review_scope_of, commit=server.review_commit,
                                        fresh=server.fresh_status, folder=server.review_location,
                                        request_send=send, worker_reply=server.auto_grant_worker_reply,
                                        turn_reply=server.review_worker_reply, turn_open=server.review_turn_open,
                                        wake_open=server.review_wake_open,
                                        read_stall_notice=server.review_stall_notice, sampled_status={},
                                        input_empty=server.review_input_empty)
        self.assertEqual([call.args for call in clock.call_args_list], [(2,), (2,)])
        self.assertEqual(stderr.getvalue(), "session discovery failed: KeyError('pane')\n")

    def test_review_alert_uses_native_payload_keys(self):
        guard_subprocess(self)
        with patch.object(server, 'sessions', return_value=[]), patch.object(server, 'notify') as notify:
            server.review_alert('Review link lost', 'Tab vanished.', '%13')
        notify.assert_called_once_with({
            'title': 'Review link lost', 'body': 'Tab vanished.', 'tag': 'review-%13', 'session': '%13',
            'priority': 'urgent', 'silent': False, 'url': '/mobile/#session=%2513',
        }, True)

    def test_review_alert_includes_review_actions_only_when_given(self):
        guard_subprocess(self)
        review = {'worker': '%13', 'reviewer': '%12', 'id': 'a1b2c3d4'}
        with patch.object(server, 'sessions', return_value=[]), patch.object(server, 'notify') as notify:
            server.review_alert('Review stalled', 'Reply not found.', '%13', review=review)
        notify.assert_called_once_with({
            'title': 'Review stalled', 'body': 'Reply not found.', 'tag': 'review-%13', 'session': '%13',
            'priority': 'urgent', 'silent': False, 'url': '/mobile/#session=%2513', 'review': review,
        }, True)

    def test_work_mark_tracks_tree_and_head_in_real_repository(self):
        with tempfile.TemporaryDirectory() as folder:
            def git(*args):
                return subprocess.run(['git', *args], cwd=folder, capture_output=True, check=True)
            git('init')
            path = Path(folder) / 'work.txt'
            path.write_text('initial\n')
            git('add', 'work.txt')
            git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                '-c', 'commit.gpgsign=false', 'commit', '-m', 'Initial')
            entry = {'cwd': folder}
            initial = server.review_work_mark(entry)
            self.assertIsInstance(initial, str)
            self.assertEqual(initial, server.review_work_mark(entry))
            path.write_text('edited\n')
            edited = server.review_work_mark(entry)
            self.assertNotEqual(initial, edited)
            git('add', 'work.txt')
            git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                '-c', 'commit.gpgsign=false', 'commit', '-m', 'Edit')
            committed = server.review_work_mark(entry)
            self.assertNotEqual(initial, committed)
            self.assertNotEqual(edited, committed)
        with tempfile.TemporaryDirectory() as folder:
            self.assertIsNone(server.review_work_mark({'cwd': folder}))
        self.assertIsNone(server.review_work_mark({}))

    def test_work_mark_uses_bounded_read_only_git_commands_and_handles_errors(self):
        with patch.object(server.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, b'output')) as run:
            self.assertIsInstance(server.review_work_mark({'cwd': '/project'}), str)
        self.assertEqual([call.args[0] for call in run.call_args_list],
            [['git', 'rev-parse', 'HEAD'], ['git', 'status', '--porcelain'], ['git', 'diff', 'HEAD']])
        for call in run.call_args_list:
            self.assertEqual(call.kwargs['cwd'], '/project')
            self.assertEqual(call.kwargs['timeout'], 5)
            self.assertEqual(call.kwargs['env']['GIT_OPTIONAL_LOCKS'], '0')
            self.assertTrue(call.kwargs['capture_output'])
        for failure in (OSError('missing'), subprocess.TimeoutExpired('git', 5)):
            with patch.object(server.subprocess, 'run', side_effect=failure):
                self.assertIsNone(server.review_work_mark({'cwd': '/project'}))
        with patch.object(server.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, b'')):
            self.assertIsNone(server.review_work_mark({'cwd': '/project'}))

    def test_scope_reads_head_dirty_state_and_rules_in_a_real_repository(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / 'work'
            def git(*args, cwd=folder):
                env = {**os.environ, 'GIT_OPTIONAL_LOCKS': '0'}
                return subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                                       '-c', 'commit.gpgsign=false', *args], cwd=cwd, capture_output=True, check=True,
                                      text=True, timeout=5, env=env).stdout.strip()
            git('init', '-b', 'main', str(folder), cwd=root)
            self.assertIsNone(review_scope.scope(folder))  # no commit yet
            (folder / 'work.txt').write_text('one\n')
            git('add', '.')
            git('commit', '-m', 'One')
            first = git('rev-parse', 'HEAD')
            self.assertEqual(review_scope.scope(folder),
                             {'commit': first, 'dirty': False, 'folder': str(folder), 'rules': False, 'ui': [],
                              'untracked': {'paths': [], 'count': 0},
                              'checklist': {'status': 'absent', 'rows': [], 'paths': [],
                                            'reason': 'origin/main is not a readable commit'}})
            (folder / 'REVIEW.md').write_text('rules\n')
            target = review_scope.scope(folder)
            self.assertIs(target['dirty'], False)
            self.assertEqual(target['untracked'], {'paths': ['REVIEW.md'], 'count': 1})
            git('add', '.')
            git('commit', '-m', 'Rules')
            self.assertFalse(review_scope.scope(folder)['rules'])  # on the branch only: main does not have it yet
            second = git('rev-parse', 'HEAD')
            git('update-ref', 'refs/remotes/origin/main', second)
            self.assertEqual(review_scope.scope(folder),
                             {'commit': second, 'dirty': False, 'folder': str(folder), 'rules': True, 'ui': [],
                              'untracked': {'paths': [], 'count': 0},
                              'checklist': {'status': 'absent', 'rows': [], 'paths': [], 'base': second,
                                            'reason': 'origin/main has no docs/reliability-checklist.md'}})
            self.assertEqual(review_scope.head(folder), second)
            (folder / 'work.txt').write_text('two\n')
            changed_ui = ['server/app.js', 'server/index.html', 'ui/index.html', 'ui/package.json',
                          'ui/public/logo.png', 'ui/src/App.tsx', 'ui/vite.config.ts']
            for name in changed_ui + ['ui/test_cards.js', 'ui/tests/cards.js', 'docs/guide.md', 'server/app.json']:
                file = folder / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text('new\n')
            target = review_scope.scope(folder)
            self.assertTrue(target['dirty'])
            self.assertEqual(target['checklist']['status'], 'absent')
            self.assertIn('ui/tests/cards.js', target['checklist']['paths'])
            self.assertEqual(target['ui'], changed_ui)
            self.assertEqual(server.review_commit({'cwd': str(folder)}), second)
            self.assertEqual(server.review_scope_of({'cwd': str(folder)})['commit'], second)
        with tempfile.TemporaryDirectory() as folder:
            self.assertIsNone(review_scope.scope(folder))
            self.assertIsNone(review_scope.head(folder))
        self.assertIsNone(review_scope.head(None))
        self.assertIsNone(server.review_scope_of({}))

    def test_scope_uses_bounded_read_only_git_commands_and_handles_errors(self):
        done = subprocess.CompletedProcess([], 0, (('1f0e' * 10) + '\n').encode())
        status = subprocess.CompletedProcess([], 0, ('# branch.oid ' + '1f0e' * 10 + '\n# branch.head main\n').encode())
        missing = subprocess.CompletedProcess([], 1, b'')
        root = subprocess.CompletedProcess([], 0, b'/project\n')
        none = subprocess.CompletedProcess([], 0, b'')
        results = [status, done, missing, root, missing, none, none, none]
        with patch.object(review_scope.subprocess, 'run', side_effect=results) as run:
            self.assertEqual(review_scope.scope('/project'),
                             {'commit': '1f0e' * 10, 'dirty': False, 'folder': '/project', 'rules': True, 'ui': [],
                              'untracked': {'paths': [], 'count': 0},
                              'checklist': {'status': 'absent', 'rows': [], 'paths': [],
                                            'reason': 'origin/main is not a readable commit'}})
        # Review round 6, finding 2: one command gives the commit and the status, so they are from the same moment.
        self.assertEqual([call.args[0] for call in run.call_args_list],
            [['git', 'status', '--porcelain=v2', '--branch', '--untracked-files=normal'],
             ['git', 'cat-file', '-e', 'origin/main:REVIEW.md'],
             ['git', 'rev-parse', '--verify', '--quiet', 'origin/main'],
             ['git', 'rev-parse', '--show-toplevel'],
             ['git', 'rev-parse', '--verify', '--quiet', 'origin/main'],
             # B542 review 1, finding 2: a clean scope reads the UI files of the commit it names, not of HEAD.
             ['git', 'ls-tree', '-r', '-z', '--name-only', '1f0e' * 10, '--', *review_scope.UI_SPECS]])
        record = b'1 .M N... 100644 100644 100644 ' + b'a' * 40 + b' ' + b'b' * 40 + b' work.txt\n'
        changed = subprocess.CompletedProcess([], 0, status.stdout + record)
        with patch.object(review_scope.subprocess, 'run', return_value=changed):
            self.assertIs(review_scope.scope('/project')['dirty'], True)
        # B542 review 1, finding 3: a record that is cut off or has an unknown form is never read as clean.
        # Review 2, finding 1: a quoted path that does not close or holds an unknown escape is not a path either.
        for broken in (b'1\n', b'1 .M N... 100644 100644 100644 a b work.txt\n', b'X unknown\n', record[:-1],
                       b'? "unclosed.txt\n', b'? "bad\\q.txt"\n', b'? a"b.txt\n', b'? "a"b"\n',
                       record[:-10] + b'"open.txt\n'):
            with self.subTest(broken=broken), patch.object(review_scope.subprocess, 'run',
                                                           return_value=subprocess.CompletedProcess(
                                                               [], 0, status.stdout + broken)):
                target = review_scope.scope('/project')
                self.assertEqual(target['commit'], '1f0e' * 10)
                self.assertIsNone(target['dirty'])
                self.assertIsNone(target['untracked'])
                self.assertIsNone(review_scope.scope('/project', light=True)['dirty'])
        untracked = subprocess.CompletedProcess([], 0, status.stdout + b'? new.txt\n')
        with patch.object(review_scope.subprocess, 'run', return_value=untracked):
            target = review_scope.scope('/project')
            self.assertIs(target['dirty'], False)
            self.assertEqual(target['untracked'], {'paths': ['new.txt'], 'count': 1})
        # Review round 7: git exits with 0 and a warning when it cannot read a folder; that status is partial.
        partial = subprocess.CompletedProcess([], 0, status.stdout, b"warning: could not open directory 'x/': Permission denied\n")
        def warned(args, **options):
            return partial if args[1] == 'status' else done
        with patch.object(review_scope.subprocess, 'run', side_effect=warned):
            found = review_scope.scope('/project')
        self.assertEqual((found['commit'], found['dirty']), ('1f0e' * 10, None))

        for call in run.call_args_list:
            self.assertEqual(call.kwargs['cwd'], '/project')
            self.assertEqual(call.kwargs['timeout'], 5)
            self.assertEqual(call.kwargs['env']['GIT_OPTIONAL_LOCKS'], '0')
        for failure in (OSError('missing'), subprocess.TimeoutExpired('git', 5)):
            with patch.object(review_scope.subprocess, 'run', side_effect=failure):
                self.assertIsNone(review_scope.scope('/project'))
                self.assertIsNone(review_scope.head('/project'))
        # HEAD is readable but the status is not: the review stays bound, and the tree does not count as clean.
        def status_fails(args, **options):
            if args[1] == 'status':
                raise subprocess.TimeoutExpired('git', 5)
            return done
        with patch.object(review_scope.subprocess, 'run', side_effect=status_fails):
            found = review_scope.scope('/project')
        self.assertEqual((found['commit'], found['dirty']), ('1f0e' * 10, None))  # unknown, never clean
        sha256 = subprocess.CompletedProcess([], 0, ('ab12' * 16 + '\n').encode())
        with patch.object(review_scope.subprocess, 'run', return_value=sha256):
            self.assertEqual(review_scope.head('/project'), 'ab12' * 16)
        with patch.object(review_scope.subprocess, 'run',
                          return_value=subprocess.CompletedProcess([], 0, b'1f0e1f0e\n')):
            self.assertIsNone(review_scope.head('/project'))  # a short hash is not a commit id


    def test_scope_with_an_unreadable_folder_in_a_real_repository_is_not_clean(self):
        import review_scope
        with tempfile.TemporaryDirectory() as folder:
            def git(*args):
                return subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                                       '-c', 'commit.gpgsign=false', *args], cwd=folder, capture_output=True, check=True)
            git('init', '-b', 'main')
            (Path(folder) / 'work.txt').write_text('one\n')
            git('add', '.')
            git('commit', '-m', 'One')
            self.assertIs(review_scope.scope(folder)['dirty'], False)
            hidden = Path(folder) / 'hidden'
            hidden.mkdir()
            (hidden / 'new.txt').write_text('x\n')
            hidden.chmod(0)
            try:
                if os.access(hidden, os.R_OK):
                    self.skipTest('this user can read every folder')
                self.assertIsNone(review_scope.scope(folder)['dirty'])
            finally:
                hidden.chmod(0o700)  # before the temporary folder is removed
            target = review_scope.scope(folder)
            self.assertIs(target['dirty'], False)
            self.assertEqual(target['untracked'], {'paths': ['hidden/'], 'count': 1})

    def test_scope_lists_untracked_files_when_the_repository_hides_them(self):
        import review_scope
        with tempfile.TemporaryDirectory() as folder:
            def git(*args):
                return subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                                       '-c', 'commit.gpgsign=false', *args], cwd=folder, capture_output=True, check=True)
            git('init', '-b', 'main')
            (Path(folder) / 'work.txt').write_text('one\n')
            git('add', '.')
            git('commit', '-m', 'One')
            git('config', 'status.showUntrackedFiles', 'no')
            self.assertFalse(review_scope.scope(folder)['dirty'])
            (Path(folder) / 'untracked.txt').write_text('new\n')
            target = review_scope.scope(folder)
            self.assertIs(target['dirty'], False)
            self.assertEqual(target['untracked'], {'paths': ['untracked.txt'], 'count': 1})

    def test_checklist_reads_base_rows_in_a_real_repository_and_bounds_the_checker(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)

            def git(*args):
                subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=Test', '-c', 'commit.gpgsign=false',
                                *args], cwd=root, check=True, capture_output=True, timeout=5,
                               env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0'})

            git('init', '-q')
            rules = folder / 'docs' / 'reliability-checklist.md'
            rules.parent.mkdir()
            rules.write_text('## R1: Work file\n- Paths: `^work\\.txt$`\n- Check: Open the file.\n- Incident: B1\n')
            git('add', '.')
            git('commit', '-qm', 'Base')
            with patch.object(review_scope.subprocess, 'run', wraps=subprocess.run) as run:
                self.assertEqual(review_scope.checklist(folder)['status'], 'absent')
                run.assert_called_once()
            git('update-ref', 'refs/remotes/origin/main', 'HEAD')
            (folder / 'other.txt').write_text('different file\n')
            clear = review_scope.checklist(folder)
            self.assertEqual((clear['status'], clear['rows'], clear['paths']), ('clear', [], ['other.txt']))
            (folder / 'work.txt').write_text('changed work\n')
            rules.write_text('# Branch removes the rules\n')
            hit = review_scope.checklist(folder)
            self.assertEqual(hit['status'], 'hit')
            self.assertEqual([(row['id'], row['files']) for row in hit['rows']], [('R1', ['work.txt'])])

            real_run = subprocess.run

            def time_out_checker(command, **options):
                if command[0] == 'git':
                    return real_run(command, **options)
                self.assertEqual(command, [review_scope.sys.executable, str(review_scope.CHECKER),
                                           '--json', '--repo', root])
                self.assertEqual(options['timeout'], 15)
                self.assertEqual(options['env']['GIT_OPTIONAL_LOCKS'], '0')
                self.assertTrue(options['capture_output'])
                raise subprocess.TimeoutExpired(command, 15)

            with patch.object(review_scope.subprocess, 'run', side_effect=time_out_checker):
                self.assertEqual(review_scope.checklist(folder),
                                 {'status': 'unchecked', 'rows': [], 'paths': [], 'reason': 'checker timed out'})

    def test_checklist_marks_bad_subprocess_results_unchecked(self):
        results = (subprocess.CompletedProcess([], 0, b''), subprocess.CompletedProcess([], 1, b'[]'),
                   subprocess.CompletedProcess([], 2, b'{"status":"unknown"}'),
                   subprocess.CompletedProcess([], 3, b'{"status":"clear"}'), OSError('unavailable'))
        base = subprocess.CompletedProcess([], 0, b'1f0e' * 10 + b'\n')
        with patch.object(review_scope, 'git_result', return_value=base):
            for result in results:
                with self.subTest(result=result), patch.object(review_scope.subprocess, 'run', side_effect=[result]):
                    actual = review_scope.checklist('/project')
                    self.assertEqual((actual['status'], actual['rows'], actual['paths']), ('unchecked', [], []))
                    self.assertTrue(actual['reason'])

    def test_failed_base_ref_lookup_is_unchecked_and_ui_paths_are_unknown(self):
        failures = (subprocess.TimeoutExpired('git', 5), subprocess.CompletedProcess([], 128, b''))
        root = subprocess.CompletedProcess([], 0, b'/project\n')
        for failure in failures:
            with self.subTest(failure=failure):
                with patch.object(review_scope.subprocess, 'run', side_effect=[failure]):
                    result = review_scope.checklist('/project')
                self.assertEqual(result['status'], 'unchecked')
                self.assertIn('origin/main', result['reason'])
                with patch.object(review_scope.subprocess, 'run', side_effect=[root, failure]):
                    self.assertIsNone(review_scope.ui_paths('/project'))

    def test_ui_paths_are_unknown_when_either_file_listing_fails(self):
        root = subprocess.CompletedProcess([], 0, b'/project\n')
        base = subprocess.CompletedProcess([], 0, b'1f0e' * 10 + b'\n')
        diff = subprocess.CompletedProcess([], 0, b'ui/index.html\x00')
        fail = subprocess.CompletedProcess([], 128, b'')
        for results in ([root, base, base, fail], [root, base, base, diff, subprocess.TimeoutExpired('git', 5)]):
            with self.subTest(results=results):
                with patch.object(review_scope.subprocess, 'run', side_effect=results):
                    self.assertIsNone(review_scope.ui_paths('/project'))

    def test_scope_is_computed_once_per_work_state_while_a_request_is_retried(self):
        # Each failed delivery repeats the request step, and the scope with it. The checklist subprocess and the
        # UI listing must not run on each monitor tick.
        entry = {'id': '%13', 'cwd': '/project'}
        marks = ['m1']
        found = {'commit': 'c' * 40, 'dirty': False, 'folder': '/project', 'rules': False,
                 'checklist': {'status': 'clear', 'rows': [], 'paths': []}, 'ui': []}
        with patch.object(server, 'REVIEW_SCOPES', {}), \
                patch.object(server, 'agent_folder', return_value='/project'), \
                patch.object(server.review_scope, 'fingerprint', side_effect=lambda folder: marks[0]) as mark, \
                patch.object(server.review_scope, 'scope', side_effect=lambda folder: dict(found)) as scope, \
                patch.object(server.time, 'monotonic', return_value=1000.0) as clock:
            for _ in range(50):
                self.assertEqual(server.review_scope_of(entry), dict(found, mark='m1'))
            self.assertEqual(scope.call_count, 1)
            mark.assert_called_with('/project')
            server.review_scope_of(entry)['commit'] = 'changed by the caller'
            self.assertEqual(server.review_scope_of(entry)['commit'], 'c' * 40)
            marks[0] = 'm2'  # a commit or an edit
            self.assertEqual(server.review_scope_of(entry)['mark'], 'm2')
            self.assertEqual(scope.call_count, 2)
            clock.return_value += server.REVIEW_SCOPE_AGE  # origin/main may have moved
            server.review_scope_of(entry)
            self.assertEqual(scope.call_count, 3)
            marks[0] = None  # git cannot read the work: nothing is reused
            server.review_scope_of(entry)
            server.review_scope_of(entry)
            self.assertEqual(scope.call_count, 5)
            self.assertNotIn('%13', server.REVIEW_SCOPES)
            marks[0] = 'm3'
            scope.side_effect = lambda folder: None  # no readable commit: not cached
            self.assertIsNone(server.review_scope_of(entry))
            self.assertIsNone(server.review_scope_of(entry))
            self.assertEqual(scope.call_count, 7)

    def make_repository(self, root, *, origin=True, files=(('server/app.py', 'x = 1\n'),)):
        folder = Path(root) / 'work'
        def git(*args):
            return subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                                   '-c', 'commit.gpgsign=false', *args], cwd=folder if folder.exists() else root,
                                  capture_output=True, check=True, text=True).stdout.strip()
        git('init', '-q', '-b', 'main', str(folder))
        for name, text in files:
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(text)
        git('add', '-A')
        git('commit', '-q', '-m', 'Start')
        if origin:
            git('init', '-q', '--bare', '-b', 'main', str(Path(root) / 'origin.git'))
            git('remote', 'add', 'origin', str(Path(root) / 'origin.git'))
            git('push', '-q', 'origin', 'main')
        return folder, git

    def test_fingerprint_changes_with_everything_a_scope_reads(self):
        # Review round 2, finding 1: the cache key missed an edit of an untracked file and a new file in an
        # untracked folder, so a retried request went out with an old checklist result and UI list.
        with tempfile.TemporaryDirectory() as root:
            folder, git = self.make_repository(root)
            seen = [review_scope.fingerprint(folder)]
            self.assertIsInstance(seen[0], str)
            self.assertEqual(review_scope.fingerprint(folder), seen[0])  # nothing changed
            self.assertEqual(review_scope.fingerprint(folder / 'server'), seen[0])  # a subfolder is the same work
            def changed(step):
                found = review_scope.fingerprint(folder)
                self.assertNotIn(found, seen, step)
                seen.append(found)
            (folder / 'tools').mkdir()
            (folder / 'tools/stop.sh').write_text('echo stop\n')
            changed('new untracked file')
            (folder / 'tools/stop.sh').write_text('tmux kill-server\n')
            changed('untracked file edited')
            # Review round 3, finding 1: same size, modification time put back (cp -p, touch -r).
            before = os.stat(folder / 'tools/stop.sh')
            time.sleep(0.02)
            (folder / 'tools/stop.sh').write_text('tmux kill-SERVER\n')
            os.utime(folder / 'tools/stop.sh', ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertEqual(os.stat(folder / 'tools/stop.sh').st_mtime_ns, before.st_mtime_ns)
            changed('same size and modification time')
            (folder / 'ui/src').mkdir(parents=True)
            (folder / 'ui/src/a.tsx').write_text('a\n')
            changed('untracked folder')
            (folder / 'ui/src/new.tsx').write_text('b\n')
            changed('new file in an untracked folder')
            (folder / 'server/app.py').write_text('x = 2\n')
            changed('tracked edit')
            git('add', 'server/app.py')
            changed('staged')
            (folder / 'server/app.py').write_text('x = 1\n')
            changed('working copy differs from the index')
            git('commit', '-q', '-m', 'Next')
            changed('commit')
            git('push', '-q', 'origin', 'main')
            changed('origin/main moved')
        with tempfile.TemporaryDirectory() as plain:
            self.assertIsNone(review_scope.fingerprint(plain))
        self.assertIsNone(review_scope.fingerprint(None))
        with patch.object(review_scope.subprocess, 'run', side_effect=subprocess.TimeoutExpired('git', 5)):
            self.assertIsNone(review_scope.fingerprint('/project'))

    def test_fingerprint_matches_the_buffered_digest(self):
        for origin in (True, False):
            with self.subTest(origin=origin), tempfile.TemporaryDirectory() as root:
                folder, git = self.make_repository(root, origin=origin)
                tracked = folder / 'server/app.py'
                tracked.write_text('x = 2\n')
                git('add', 'server/app.py')
                tracked.write_text('x = 3\n')
                (folder / 'untracked file').write_text('untracked\n')

                def buffered(*args):
                    return subprocess.run(['git', *args], cwd=folder, capture_output=True)

                base = buffered('rev-parse', '--verify', '--quiet', 'origin/main')
                expected_base = hashlib.sha256(base.stdout + bytes([base.returncode & 255])).hexdigest()
                expected = hashlib.sha256()
                for command in (('rev-parse', 'HEAD'), ('status', '--porcelain', '-z', '--untracked-files=all'),
                                ('diff', '--no-ext-diff', '--no-textconv', '--text', 'HEAD'),
                                ('diff', '--no-ext-diff', '--no-textconv', '--text', '--cached', 'HEAD'),
                                ('ls-files', '--others', '--exclude-standard', '-z')):
                    result = buffered(*command)
                    self.assertEqual((result.returncode, result.stderr), (0, b''))
                    expected.update(result.stdout + b'\0\0')
                for name in result.stdout.split(b'\0'):
                    if name:
                        found = os.lstat(os.path.join(os.fsencode(folder), name))
                        expected.update(b'%d:%d:%d:%d;' %
                                        (found.st_size, found.st_mtime_ns, found.st_ctime_ns, found.st_ino))
                self.assertEqual(review_scope.fingerprint(folder), f'{expected.hexdigest()}:{expected_base}')

    def test_fingerprint_reads_large_diffs_in_bounded_chunks(self):
        with tempfile.TemporaryDirectory() as root:
            folder, git = self.make_repository(root)
            large = folder / 'large.txt'
            large.write_bytes((b'x' * 63 + b'\n') * (48 * 1024))
            staged_size = large.stat().st_size
            git('add', 'large.txt')
            with large.open('ab') as file:
                file.write(b'worktree change\n')
            total = 0

            def read(fd, size):
                nonlocal total
                self.assertLessEqual(size, 64 * 1024)
                chunk = os.read(fd, size)
                total += len(chunk)
                return chunk

            with patch.object(review_scope, 'os', Mock(wraps=os, environ=os.environ, read=read)):
                self.assertIsInstance(review_scope.fingerprint(folder), str)
            self.assertGreater(total, 2 * staged_size)

    def test_fingerprint_rejects_failed_streamed_commands(self):
        with tempfile.TemporaryDirectory() as root:
            folder, _ = self.make_repository(root)
            popen, run = subprocess.Popen, subprocess.run

            def wait_for_git(*args, timeout=None, **kwargs):
                return run(*args, **kwargs)

            # The clock stands still, so load cannot use up the budget of a real git command. Only the fake diff
            # moves it: `clock` lists the times read after the diff starts, and the last one stays.
            limit = review_scope.TIMEOUT
            for case, script, exit_code, clock in (
                ('start failure', None, None, (0,)),
                ('stderr', 'import sys; sys.stderr.buffer.write(b"x" * (1024 * 1024)); print("partial")', 0, (0,)),
                ('nonzero exit', 'print("partial"); raise SystemExit(7)', 7, (0,)),
                ('busy pipes', 'import os\nwhile True: os.write(1, b"x" * 65536)', -signal.SIGKILL, (0, limit)),
                ('closed pipes', 'import os; os.close(1); os.close(2); fd, writer = os.pipe(); os.read(fd, 1)',
                 -signal.SIGKILL, (limit - .01,)),
            ):
                child, times = None, list(clock)

                def start(argv, **kwargs):
                    nonlocal child
                    if argv[:2] != ['git', 'diff']:
                        return popen(argv, **kwargs)
                    if script is None:
                        raise OSError('could not start git')
                    child = popen([sys.executable, '-c', script], **kwargs)
                    return child

                def monotonic():
                    if child is None:
                        return 0
                    return times.pop(0) if len(times) > 1 else times[0]

                with self.subTest(case=case), patch.object(subprocess, 'Popen', start), \
                        patch.object(subprocess, 'run', wait_for_git), \
                        patch.object(review_scope, 'time', Mock(monotonic=monotonic)):
                    self.assertIsNone(review_scope.fingerprint(folder))
                    if script is not None:
                        self.assertIsNotNone(child)
                        self.assertEqual(child.returncode, exit_code)
                        self.assertTrue(child.stdout.closed)
                        self.assertTrue(child.stderr.closed)
                        with self.assertRaises(ChildProcessError):
                            os.waitpid(child.pid, os.WNOHANG)

    def test_cached_scope_is_not_reused_after_an_untracked_edit_in_a_real_repository(self):
        with tempfile.TemporaryDirectory() as root:
            folder, _ = self.make_repository(root, files=(('docs/reliability-checklist.md',
                '## R1: Stop\n- Paths: `\\.sh$`\n- Text: `kill-server`\n- Check: c\n- Incident: i\n'),
                ('app.py', 'value = 1\n')))
            (folder / 'app.py').write_text('value = 2\n')  # Request working-tree metadata.
            (folder / 'stop.sh').write_text('echo stop\n')
            (folder / 'ui').mkdir()
            (folder / 'ui/notes.txt').write_text('n\n')
            entry = {'id': '%13', 'cwd': str(folder)}
            with patch.object(server, 'REVIEW_SCOPES', {}), patch.object(server, 'agent_folder', return_value=str(folder)):
                first = server.review_scope_of(entry)
                self.assertEqual((first['checklist']['status'], first['ui']), ('clear', []))
                (folder / 'stop.sh').write_text('tmux kill-server\n')
                (folder / 'ui/src').mkdir()
                (folder / 'ui/src/new.tsx').write_text('x\n')
                second = server.review_scope_of(entry)
                self.assertEqual(second['checklist']['status'], 'hit')
                self.assertEqual(second['ui'], ['ui/src/new.tsx'])

    def test_scope_marks_track_staged_and_untracked_edits_with_the_same_head_and_status(self):
        with tempfile.TemporaryDirectory() as root, patch.object(server, 'REVIEW_SCOPES', {}):
            folder, git = self.make_repository(root)
            tracked = folder / 'server/app.py'
            untracked = folder / 'notes.txt'
            entry = {'id': '%13', 'review_folder': str(folder)}
            tracked.write_text('x = 2\n')
            git('add', 'server/app.py')
            untracked.write_text('notes\n')
            # The working copy and status stay identical. Only the staged content changes.
            tracked.write_text('x = 3\n')
            status = git('status', '--porcelain')
            initial = server.review_scope_of(entry)
            tracked.write_text('x = 4\n')
            git('add', 'server/app.py')
            tracked.write_text('x = 3\n')
            self.assertEqual(git('status', '--porcelain'), status)
            staged = server.review_scope_of(entry)
            untracked.write_text('more notes\n')
            self.assertEqual(git('status', '--porcelain'), status)
            edited = server.review_scope_of(entry)
            self.assertEqual({(scope['commit'], scope['dirty']) for scope in (initial, staged, edited)},
                             {(initial['commit'], True)})
            self.assertEqual(len({scope.get('mark') for scope in (initial, staged, edited)}), 3)

    def test_ui_paths_without_a_base_ref_lists_what_git_can_see_or_says_unknown(self):
        # Review round 2, finding 3: no origin/main gave [] before the untracked files were listed.
        with tempfile.TemporaryDirectory() as root:
            folder, git = self.make_repository(root, origin=False)
            self.assertEqual(review_scope.ui_paths(folder), [])  # no UI files in this repository: nothing to ask
            (folder / 'ui/src').mkdir(parents=True)
            (folder / 'ui/src/new.tsx').write_text('x\n')
            self.assertEqual(review_scope.ui_paths(folder), ['ui/src/new.tsx'])
            git('add', '-A')
            self.assertEqual(review_scope.ui_paths(folder), ['ui/src/new.tsx'])  # staged
            git('commit', '-q', '-m', 'UI')
            # Committed, and no base to compare with: a UI repository with an unknown diff.
            self.assertIsNone(review_scope.ui_paths(folder))
            (folder / 'ui/src/new.tsx').write_text('y\n')
            self.assertEqual(review_scope.ui_paths(folder), ['ui/src/new.tsx'])

    def test_ui_paths_with_a_base_ref_include_staged_changes(self):
        with tempfile.TemporaryDirectory() as root:
            folder, git = self.make_repository(root, files=(('ui/src/a.tsx', 'a\n'), ('ui/test_a.cjs', 't\n')))
            self.assertEqual(review_scope.ui_paths(folder), [])
            (folder / 'ui/src/a.tsx').write_text('staged\n')
            (folder / 'ui/test_a.cjs').write_text('changed test\n')
            git('add', '-A')
            (folder / 'ui/src/a.tsx').write_text('a\n')  # the working copy is back; the next commit still changes it
            self.assertEqual(review_scope.ui_paths(folder), ['ui/src/a.tsx'])
            # Review round 3, finding 2: a lock file change alone changes the shipped UI.
            git('commit', '-q', '-m', 'UI')
            git('checkout', '-q', '--', '.')  # the working copy equals the commit again
            git('push', '-q', 'origin', 'HEAD:main')
            self.assertEqual(review_scope.ui_paths(folder), [])
            for name in ('ui/pnpm-workspace.yaml', 'ui/.pnpmfile.cjs', 'ui/.pnpmfile.mjs', 'ui/.npmrc'):
                with self.subTest(name=name):
                    config = folder / name
                    config.write_text('\n')
                    self.assertEqual(review_scope.ui_paths(folder), [name])
                    config.unlink()
            (folder / 'ui/pnpm-lock.yaml').write_text('{}\n')
            self.assertEqual(review_scope.ui_paths(folder), ['ui/pnpm-lock.yaml'])
            git('add', '-A')
            git('commit', '-q', '-m', 'Lock')
            self.assertEqual(review_scope.ui_paths(folder), ['ui/pnpm-lock.yaml'])
            # Review round 4, finding 1: the commit holds the UI change; a staged revert must not hide it.
            git('rm', '-q', '-f', 'ui/pnpm-lock.yaml')
            self.assertEqual(review_scope.ui_paths(folder), ['ui/pnpm-lock.yaml'])
            git('reset', '-q', '--hard')
            # Review round 4, finding 3: the React layouts import the server's manifest.
            (folder / 'server').mkdir(exist_ok=True)
            (folder / 'server/ui_manifest.json').write_text('{}\n')
            self.assertEqual(review_scope.ui_paths(folder), ['server/ui_manifest.json', 'ui/pnpm-lock.yaml'])

    def test_fingerprint_changes_for_a_tracked_edit_when_git_converts_the_text(self):
        # Review round 4, finding 2: with a textconv driver the diff, and so the digest, stayed the same.
        with tempfile.TemporaryDirectory() as root:
            folder, git = self.make_repository(root, files=(('ui/src/App.tsx', 'one\n'), ('.gitattributes', '*.tsx diff=same\n')))
            git('config', 'diff.same.textconv', 'echo same #')
            first = review_scope.fingerprint(folder)
            (folder / 'ui/src/App.tsx').write_text('const page = lazy(() => import("./Page"))\n')
            second = review_scope.fingerprint(folder)
            self.assertNotEqual(first, second)
            git('add', '-A')
            (folder / 'ui/src/App.tsx').write_text('one\n')
            self.assertNotIn(review_scope.fingerprint(folder), (first, second))  # staged text differs


class ApprovalTurnFixture(unittest.TestCase):
    def setUp(self):
        private = self.enterContext(tempfile.TemporaryDirectory(prefix="b286-"))
        self.root = Path(private)
        self.store = self.root / "review-links.json"
        self.now = 1000.0
        self.worker = {
            "id": "%13", "agent": "claude", "thread": WORKER_THREAD, "writable": True,
        }
        self.reviewer = {
            "id": "%12", "agent": "codex", "thread": THREAD, "writable": True,
        }
        self.send = Mock()
        self.verdict = None
        self.worker_reply = "Done.\n\nNeeds you: no"  # B1267: the worker reports the work done
        self.latest_reviewer_reply = "Ready."
        self.reviewer_state = "Idle"
        self.turn_reply = None
        self.request_send = None
        self.turn_source = ("user", 980.0, 990.0)
        self.turn_started_at = None
        self.next_turn_source = "user"
        self.enterContext(patch.object(review_links, "FILE", self.store))
        self.enterContext(patch.object(review_links, "_last_sent", {}))
        self.enterContext(patch.object(review_links, "_feedback_in_flight", {}))
        self.enterContext(patch.object(review_links.audit, "record"))
        self.enterContext(own_time(review_links, time=lambda: self.now, monotonic=lambda: self.now))
        review_links.add(
            worker=self.worker["id"], reviewer=self.reviewer["id"],
            worker_thread=WORKER_THREAD, reviewer_thread=THREAD,
            name="B286 test", agent="claude",
        )

    def observe(self, worker_state="Idle", *, reviewer_state=None):
        self.now += 10
        if worker_state == "Working" and self.turn_started_at is None:
            self.turn_started_at = self.now
        elif worker_state == "Idle" and self.turn_started_at is not None:
            self.turn_source = (self.next_turn_source, self.turn_started_at, self.now - 1)
            self.turn_started_at = None
            self.next_turn_source = "user"

        def status(entry):
            if entry["id"] == self.worker["id"]:
                return {"state": worker_state}
            return {"state": self.reviewer_state if reviewer_state is None else reviewer_state}

        review_links.observe(
            [self.worker, self.reviewer], status, self.send,
            lambda entry: self.worker_reply if entry["id"] == self.worker["id"] else self.latest_reviewer_reply,
            alert=getattr(self, 'alert', None), work_mark=self.work_mark, scope=self.scope, commit=self.commit, fresh=status,
            review_reply=lambda entry, request_id: self.verdict,
            turn_source=lambda entry: self.turn_source, folder=getattr(self, 'folder', None),
            turn_reply=self.turn_reply, request_send=self.request_send,
        )

    def worker_turn(self):
        self.observe("Working")
        self.observe()

    def resume_turn(self):
        """B1267: a done turn asks only for a new clean commit. Resume asks for the work since the hold, so it reaches a
        review of uncommitted work."""
        self.observe("Working")
        self.assertTrue(review_links.hold(self.worker["id"]))
        self.observe()
        self.assertTrue(review_links.resume(self.worker["id"]))
        self.observe()

    def deliver_approval(self, commit):
        sent_before = self.send.call_count
        self.verdict = f"APPROVED {commit}"
        self.observe()
        self.verdict = None
        new_messages = self.send.call_args_list[sent_before:]
        if any(call.args[0] == self.worker for call in new_messages):
            self.next_turn_source = "review-feedback"

    def sends_without_notices(self):
        """The messages other than the notice about uncommitted changes (B1281)."""
        return [call for call in self.send.call_args_list
                if not call.args[1].startswith(review_links.NO_REQUEST_HEAD)]

    def assert_follow_up_requested(self):
        self.assertEqual(len(self.sends_without_notices()), 3)
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        return self.send.call_args.args[1]

    def reviewer_should_stay_open(self):
        return review_links.unreviewed_work(self.worker, self.reviewer, self.scope)

    def assert_edit_waits_for_commit(self, folder=None):
        """B1267: an edit after the approval asks nothing, and the reviewer stays linked. The worker's commit of the
        edit asks once."""
        self.assertEqual(len(self.sends_without_notices()), 2)
        self.assertTrue(self.reviewer_should_stay_open())
        folder = Path(folder or self.saved_link().get("review_folder") or self.reviewed)
        self.git("add", "-A", cwd=folder)
        head = self.commit_in(folder, "Commit the edit")
        self.worker_turn()
        text = self.assert_follow_up_requested()
        self.assertIn(f"Commit under review: {head} in {shlex.quote(str(folder))}. An approval", text)
        return text


class ApprovalTurnWorktreeTests(ReviewGateLayout, ApprovalTurnFixture):
    def setUp(self):
        super().setUp()
        self.start = self.root / "start"
        self.reviewed = self.root / "reviewed worktree"
        self.gate_log = self.root / "gate.log"
        self.git("init", "-q", "-b", "main", str(self.start), cwd=self.root)
        self.start_check = self.gate_fields(self.start, "Start", unborn=True)
        self.git("commit", "-qm", "Start", "--allow-empty")
        self.git("worktree", "add", "-qb", "reviewed", str(self.reviewed))
        self.commit_in(self.reviewed, "Reviewed commit")
        self.worker.update(cwd=str(self.start), process_start="1234")
        self.enterContext(patch.object(server.paths, "COMMIT_GATE_LOG", self.gate_log))
        self.enterContext(patch.object(server.agents, "started_ms", return_value=900_000))
        self.enterContext(patch.object(server, "REVIEW_GATE_LOG_CACHE", (None, ({}, 0))))
        self.enterContext(patch.object(server, "REVIEW_GATE_LANDED_FILE", self.root / "review-gate-landed.json"))
        self.enterContext(patch.object(server, "REVIEW_GATE_LANDED", None))
        self.enterContext(patch.object(server, "REVIEW_SCOPES", {}))
        # B1871: a landing check that runs out of its 1.5 s holds the request until the next poll. These tests poll once
        # and check what follows a finished landing check, so the load of the host must not end it early.
        self.enterContext(patch.object(server, "REVIEW_GATE_SECONDS", 600))
        self.scope = server.REVIEW_GIT_CALLBACKS["scope"]
        self.commit = server.REVIEW_GIT_CALLBACKS["commit"]
        self.folder = server.REVIEW_GIT_CALLBACKS["folder"]
        self.work_mark = server.review_work_mark

    def git(self, *args, cwd=None):
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        return subprocess.run(
            [
                "git", "-c", "user.name=B286 Test", "-c", "user.email=test@example.invalid",
                "-c", "commit.gpgsign=false", "-c", f"core.hooksPath={os.devnull}", *args,
            ],
            cwd=cwd or self.start, env=env, capture_output=True, check=True,
            text=True, timeout=10,
        ).stdout.strip()

    def gate_fields(self, folder, message="Blocked attempt", *, unborn=False):
        path = Path(self.git("rev-parse", "--absolute-git-dir", cwd=folder))
        info = path.stat()
        key = commit_gate._message_key(create=True)
        return {
            "folder": str(folder), "head": None if unborn else self.git("rev-parse", "HEAD", cwd=folder),
            "tree": self.git("write-tree", cwd=folder), "reflog": self.reflog_position(folder),
            "git_dir": {"path": str(path), "dev": info.st_dev, "ino": info.st_ino},
            "messages": [commit_gate._message_digest(key, message)],
        }

    def record_gate_check(self, **fields):
        record = {
            "event": "check", "via": "commit-msg", "source": "claude",
            "session": WORKER_THREAD, "at": self.now + 0.1, **fields,
        }
        with self.gate_log.open("a", encoding="utf-8") as log:
            log.write(json.dumps(record) + "\n")

    def commit_in(self, folder, message):
        self.record_gate_check(**self.gate_fields(folder, message))
        self.git("commit", "-qm", message, "--allow-empty", cwd=folder)
        return self.git("rev-parse", "HEAD", cwd=folder)

    def approve_reviewed_worktree(self, *, earlier_gate_points_to_start=False):
        if self.git("status", "--porcelain", "--untracked-files=no", cwd=self.reviewed):
            self.resume_turn()  # B1267: only resume asks for a review of uncommitted work
        else:
            self.worker_turn()
        self.assertEqual(self.send.call_count, 1)
        self.assertIn(f"in {shlex.quote(str(self.reviewed))}", self.send.call_args.args[1])
        if earlier_gate_points_to_start:
            self.record_gate_check(**self.start_check)
        head = self.git("rev-parse", "HEAD", cwd=self.reviewed)
        self.deliver_approval(head)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args.args[0], self.worker)
        return head

    def make_tracked_file(self):
        path = self.reviewed / "tracked.txt"
        path.write_text("Committed content.\n", encoding="utf-8")
        self.git("add", path.name, cwd=self.reviewed)
        self.commit_in(self.reviewed, "Add tracked file")
        return path

    def another_worktree(self):
        folder = self.root / "third worktree"
        self.git("worktree", "add", "-qb", "third", str(folder), "reviewed")
        return folder

    def saved_link(self):
        rows = review_links._read()
        return next(row for row in rows if row.get("reviewer") == self.reviewer["id"])

    def replace_reviewed_worktree(self, *, during_move=None, same_commit=False):
        before = self.git("rev-parse", "HEAD", cwd=self.reviewed)
        self.git("worktree", "move", str(self.reviewed), str(self.root / "moved"))
        if during_move is not None:
            during_move()
        self.git("worktree", "add", "-qb", "replacement", str(self.reviewed), before if same_commit else "main")
        replacement = self.git("rev-parse", "HEAD", cwd=self.reviewed)
        if same_commit:
            self.assertEqual(replacement, before)
        else:
            self.assertNotEqual(replacement, before)
        return replacement

    def pause_for_named_recovery(self):
        rows = review_links._read()
        next(row for row in rows if review_links._is_cap(row))["unreadable"] = True
        review_links._write(rows)
        head = self.git("rev-parse", "HEAD", cwd=self.reviewed)
        self.next_turn_source = "background"
        self.turn_reply = lambda _: f"Committed {head}.\n\nNeeds you: no"
        return head

    def store_legacy_named_recovery(self):
        head = self.pause_for_named_recovery()
        self.observe("Working")
        rows = review_links._read()
        cap = next(row for row in rows if review_links._is_cap(row))
        cap.pop("restart", None)
        cap.pop("unreadable")
        cap["scope_recovery"] = dict(
            token="legacy", commit=head, folder=str(self.reviewed), repo=review_scope.repo_identity(str(self.reviewed)),
            git_dir=self.gate_fields(self.reviewed)["git_dir"], turn=self.now + 9, created=self.now + 10,
        )
        review_links._write(rows)
        self.observe(reviewer_state="Waiting")
        return head

    def test_recovery_holds_a_replacement_with_the_same_commit_and_common_directory(self):
        head = self.store_legacy_named_recovery()
        self.send.assert_not_called()
        cap = next(row for row in review_links._read() if review_links._is_cap(row))
        recovery = cap["scope_recovery"]
        self.assertEqual(recovery.get("git_dir"), self.gate_fields(self.reviewed)["git_dir"])
        self.replace_reviewed_worktree(same_commit=True)
        self.assertEqual(review_scope.repo_identity(str(self.reviewed)), recovery["repo"])
        with patch.object(self, "scope", wraps=self.scope) as scope:
            self.observe()
        scope.assert_called_once_with(dict(self.worker, review_folder=str(self.reviewed),
                                           review_git_dir=recovery["git_dir"]))
        self.send.assert_not_called()
        self.assertEqual(self.saved_link()["scope_recovery_sent"], recovery["token"])
        self.assertNotIn("review_commit", self.saved_link())
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.reviewed), head)

    def worker_turn_with_busy_reviewer(self):
        self.observe("Working")
        self.observe(reviewer_state="Waiting")

    def test_old_recovery_row_loads_and_waits_for_a_fresh_scope(self):
        head = self.store_legacy_named_recovery()
        caps = review_links._read()
        cap = next(row for row in caps if review_links._is_cap(row))
        recovery = cap["scope_recovery"]
        recovery.pop("git_dir", None)
        self.store.write_text(json.dumps(caps))
        loaded = next(row for row in review_links._read() if review_links._is_cap(row))
        self.assertEqual(loaded["scope_recovery"], recovery)

        self.observe()
        self.send.assert_not_called()
        self.assertNotIn("review_commit", self.saved_link())
        self.now += review_links.SCOPE_WAIT
        self.observe()
        self.send.assert_called_once()
        self.assertEqual(self.saved_link()["review_commit"], head)
        self.assertEqual(self.saved_link()["review_git_dir"], self.gate_fields(self.reviewed)["git_dir"])

    def test_old_recovery_row_does_not_bind_a_replacement_worktree(self):
        self.store_legacy_named_recovery()
        rows = review_links._read()
        cap = next(row for row in rows if review_links._is_cap(row))
        cap["scope_recovery"].pop("git_dir", None)
        self.store.write_text(json.dumps(rows))
        self.replace_reviewed_worktree(same_commit=True)
        self.observe()
        self.send.assert_not_called()
        self.assertNotIn("review_commit", self.saved_link())

    def test_named_retry_refuses_worktree_replaced_during_listing(self):
        self.pause_for_named_recovery()
        list_worktrees = review_scope.worktrees

        # The old worktree keeps its HEAD after the move. Give the moved worktree another HEAD so that the
        # replacement is the only listed one at the named commit. The first Git record still names the old key.
        def once(git_dir):
            listing.side_effect = None
            self.replace_reviewed_worktree(same_commit=True)
            self.git("reset", "--keep", "main", cwd=self.root / "moved")
            return list_worktrees(git_dir)

        with patch.object(review_scope, "worktrees", wraps=list_worktrees, side_effect=once) as listing:
            self.worker_turn()
        self.send.assert_not_called()
        self.assertNotIn("review_commit", self.saved_link())
        cap = next(row for row in review_links._read() if review_links._is_cap(row))
        self.assertTrue(cap.get("unreadable"))
        self.assertNotIn("scope_recovery", cap)

    def test_named_retry_uses_git_record_instead_of_identity_already_carried_by_its_entry(self):
        head = self.pause_for_named_recovery()
        old_key = self.gate_fields(self.reviewed)["git_dir"]
        self.worker.update(review_folder=str(self.reviewed), review_git_dir=old_key)
        self.replace_reviewed_worktree(same_commit=True)
        self.git("reset", "--keep", "main", cwd=self.root / "moved")

        self.worker_turn()

        new_key = self.gate_fields(self.reviewed)["git_dir"]
        self.assertNotEqual(old_key, new_key)
        self.send.assert_called_once()
        self.assertEqual(self.saved_link()["review_commit"], head)
        self.assertEqual(self.saved_link()["review_git_dir"], new_key)
        cap = next(row for row in review_links._read() if review_links._is_cap(row))
        self.assertNotIn("scope_recovery", cap)

    def test_named_retry_rechecks_identity_after_the_repository_read(self):
        self.pause_for_named_recovery()
        read_repo = review_scope.repo_identity

        def replace_then_read(folder):
            if folder == str(self.reviewed):
                self.replace_reviewed_worktree(same_commit=True)
            return read_repo(folder)

        with patch.object(review_scope, "repo_identity", side_effect=replace_then_read):
            self.worker_turn_with_busy_reviewer()
        cap = next(row for row in review_links._read() if review_links._is_cap(row))
        self.assertTrue(cap.get("unreadable"))
        self.assertNotIn("scope_recovery", cap)

    def stall_current_request(self, reply):
        rows = review_links._read()
        link = next(row for row in rows if review_links._is_link(row))
        request_id = link["request_id"]
        review_links._raise_stall(link, request_id, reply)
        review_links._write(rows)
        self.send.reset_mock()
        return request_id

    def test_bound_approval_rejects_a_replacement_with_the_same_commit(self):
        self.worker_turn()
        head = self.replace_reviewed_worktree(same_commit=True)
        self.send.reset_mock()
        self.deliver_approval(head)
        self.send.assert_not_called()
        self.assertNotIn("approved_commit", self.saved_link())

    def test_stalled_latest_approval_rejects_a_replacement_with_the_same_commit(self):
        self.worker_turn()
        reply = f'APPROVED {self.saved_link()["review_commit"]}'
        request_id = self.stall_current_request(reply)
        self.replace_reviewed_worktree(same_commit=True)
        review_links.resume_stalled("%13", "%12", request_id, "latest", last_reply=lambda _: reply,
                                    reviewer_entry=self.reviewer, conversations=(WORKER_THREAD, THREAD))
        with patch.object(review_links, "VERIFY_TICKS", 1):
            self.latest_reviewer_reply = reply
            self.observe()
        self.send.assert_not_called()
        self.assertNotIn("approved_state", self.saved_link())

    def test_stalled_resend_preserves_the_saved_worktree_identity(self):
        self.worker["cwd"] = str(self.reviewed)
        self.worker.pop("process_start")
        self.worker_turn()
        request_id = self.stall_current_request("")
        self.replace_reviewed_worktree(same_commit=True)
        review_links.resume_stalled("%13", "%12", request_id, "resend", conversations=(WORKER_THREAD, THREAD))
        self.observe()
        self.send.assert_not_called()
        self.assertEqual(self.saved_link()["resend_from"], request_id)

    def test_replayed_resend_keeps_both_worktree_identity_fields(self):
        self.worker_turn()
        request_id = self.stall_current_request("")
        review_links.resume_stalled("%13", "%12", request_id, "resend", conversations=(WORKER_THREAD, THREAD))
        git_dir = self.gate_fields(self.reviewed)["git_dir"]
        replayed = []

        def read_durable_intent(*args, ready):
            reserved = ready()
            with patch.object(review_links, "_feedback_in_flight", {}):
                replayed.append(self.saved_link())
            return reserved

        self.request_send = Mock(side_effect=read_durable_intent)
        self.observe()
        self.request_send.assert_called_once()
        link, = replayed
        self.assertNotEqual(link["request_id"], request_id)
        self.assertEqual(link.get("review_git_dir"), git_dir)
        self.assertEqual(link["request_scope"]["git_dir"], git_dir)

    def test_identity_refusal_expires_a_recovery_during_the_send(self):
        self.store_legacy_named_recovery()
        ready_results = []

        def replace_before_send(*args, ready):
            self.now += review_links.SCOPE_WAIT
            self.replace_reviewed_worktree(same_commit=True)
            accepted = ready()
            ready_results.append(accepted)
            return accepted

        self.request_send = Mock(side_effect=replace_before_send)
        self.observe()
        self.assertEqual(ready_results, [False])
        self.assertNotIn("review_commit", self.saved_link())
        self.assertTrue(self.saved_link()["seen_working"])
        cap = next(row for row in review_links._read() if review_links._is_cap(row))
        self.assertNotIn("scope_recovery", cap)

    def test_findings_do_not_save_a_replacement_as_the_verdict_baseline(self):
        self.worker_turn()
        head = self.replace_reviewed_worktree(same_commit=True)
        self.verdict = FINDINGS
        self.observe()
        self.assertEqual(self.send.call_args.args[0], self.worker)
        state = self.saved_link().get("approved_state")
        self.assertTrue(state is None or state["commit"] != head)

    def test_verdict_pins_the_verified_folder_when_the_link_has_no_saved_folder(self):
        target = self.scope(self.worker)
        self.replace_reviewed_worktree(same_commit=True)
        state = review_links._verdict_state({}, self.worker, self.scope, verified_folder=target["folder"],
                                            verified_git_dir=target["git_dir"])
        self.assertTrue(state is None or state["commit"] is None)

    def test_deferral_probe_pins_fresh_location_through_the_commit_and_scope_reads(self):
        self.worker["cwd"] = str(self.reviewed)
        self.worker.pop("process_start")
        self.defer_review()
        selected = self.another_worktree()
        self.worker["cwd"] = str(selected)
        locate = self.folder

        def locate_then_replace(entry):
            location = locate(entry)
            self.git("worktree", "move", str(selected), str(self.root / "moved"))
            self.git("worktree", "add", "-q", "--detach", str(selected), "third")
            return location

        with patch.object(self, "folder", side_effect=locate_then_replace):
            self.observe()
        self.send.assert_not_called()
        self.assertIn("deferred", self.saved_link())

    def test_deferral_probe_pins_the_scope_read_after_a_verified_commit(self):
        self.worker["cwd"] = str(self.reviewed)
        self.worker.pop("process_start")
        self.defer_review()
        self.git("commit", "-qm", "Commit that releases the deferral", "--allow-empty", cwd=self.reviewed)
        read_commit = self.commit

        def read_then_replace(entry):
            head = read_commit(entry)
            self.assertEqual(self.replace_reviewed_worktree(same_commit=True), head)
            return head

        with patch.object(self, "commit", side_effect=read_then_replace):
            self.observe()
        self.send.assert_not_called()
        self.assertIn("deferred", self.saved_link())

    def assert_unborn_gate_head_falls_back_to_gitfile(self, *, linked, search_only):
        outer = self.root / "outer"
        nested = outer / "nested"
        self.git("init", "-q", str(outer))
        self.gate_log.write_text("", encoding="utf-8")
        self.record_gate_check(**self.gate_fields(outer, "Outer gate commit", unborn=True))
        outer_head = self.commit_in_without_gating(outer, "Outer gate commit")
        if linked:
            self.git("worktree", "add", "-qb", "nested", str(nested), cwd=outer)
        else:
            self.git("init", "-q", "--separate-git-dir", str(self.root / "nested.git"), str(nested))
        nested_head = self.commit_in_without_gating(nested, "Nested change")
        git_dir = Path(self.git("rev-parse", "--absolute-git-dir", cwd=nested))
        if search_only:
            modes = git_dir.stat().st_mode & 0o777
            self.addCleanup(git_dir.chmod, modes)
            git_dir.chmod(0o111)
        else:
            gitfile = nested / ".git"
            gitfile.write_bytes(gitfile.read_bytes().rstrip(b"\r\n") + b"\0junk\n")
        self.worker["cwd"] = str(nested)
        self.assertEqual(self.scope(self.worker)["commit"], outer_head)  # Confirm the real gate row before HEAD moves.
        self.git("symbolic-ref", "HEAD", "refs/heads/unborn", cwd=outer)
        self.assertIsNone(review_scope.head(str(outer)))
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=nested), nested_head)

        self.worker_turn()

        self.send.assert_called_once()
        self.assertIn(f"Commit under review: {nested_head} in {shlex.quote(str(nested))}", self.send.call_args.args[1])
        self.assertEqual(self.saved_link()["review_commit"], nested_head)

    def commit_in_without_gating(self, folder, message):
        self.git("commit", "-qm", message, "--allow-empty", cwd=folder)
        return self.git("rev-parse", "HEAD", cwd=folder)

    def test_unborn_gate_head_falls_back_to_linked_worktree_gitfile_with_nul(self):
        self.assert_unborn_gate_head_falls_back_to_gitfile(linked=True, search_only=False)

    def test_unborn_gate_head_falls_back_to_separate_gitfile_with_nul(self):
        self.assert_unborn_gate_head_falls_back_to_gitfile(linked=False, search_only=False)

    def test_unborn_gate_head_falls_back_past_invalid_dot_git(self):
        for layout in ("directory-head", "dangling-git-link", "looping-git-link"):
            with self.subTest(layout=layout):
                outer = self.root / layout
                nested = outer / "nested"
                self.git("init", "-q", str(outer))
                self.gate_log.write_text("", encoding="utf-8")
                self.record_gate_check(**self.gate_fields(outer, "Outer gate commit", unborn=True))
                outer_head = self.commit_in_without_gating(outer, "Outer gate commit")
                self.git("worktree", "add", "-qb", "nested", str(nested), cwd=outer)
                nested_head = self.commit_in_without_gating(nested, "Nested change")
                sub = nested / "sub"
                sub.mkdir()
                dot_git = sub / ".git"
                if layout == "directory-head":
                    for marker in ("HEAD", "objects", "refs"):
                        (dot_git / marker).mkdir(parents=True)
                elif layout == "dangling-git-link":
                    dot_git.symlink_to(sub / "missing")
                else:
                    dot_git.symlink_to(".git")
                self.worker["cwd"] = str(sub)
                self.assertEqual(self.scope(self.worker)["commit"], outer_head)
                self.git("symbolic-ref", "HEAD", "refs/heads/unborn", cwd=outer)
                self.assertIsNone(review_scope.head(str(outer)))
                if layout == "looping-git-link" and review_scope.head(str(sub)) is None:
                    # Newer Git versions (such as 2.56) refuse a looping .git symlink instead of skipping it.
                    self.assertIsNone(self.scope(self.worker))
                    continue
                self.assertEqual(self.git("rev-parse", "HEAD", cwd=sub), nested_head)

                self.send.reset_mock()
                # Start a separate review so the first layout cannot leave a pending request for the second.
                review_links.add(worker=self.worker["id"], reviewer=self.reviewer["id"],
                                 worker_thread=WORKER_THREAD, reviewer_thread=THREAD,
                                 name="B524 nested review", agent="claude", reset=True)
                self.worker_turn()
                self.send.assert_called_once()
                self.assertIn(f"Commit under review: {nested_head} in {shlex.quote(str(nested))}",
                              self.send.call_args.args[1])
                self.assertEqual(self.saved_link()["review_commit"], nested_head)

    @unittest.skipIf(os.geteuid() == 0 or not hasattr(os, "O_PATH"), "requires non-root Linux O_PATH")
    def test_unborn_gate_head_falls_back_to_search_only_linked_git_directory(self):
        self.assert_unborn_gate_head_falls_back_to_gitfile(linked=True, search_only=True)

    @unittest.skipIf(os.geteuid() == 0 or not hasattr(os, "O_PATH"), "requires non-root Linux O_PATH")
    def test_unborn_gate_head_falls_back_to_search_only_separate_git_directory(self):
        self.assert_unborn_gate_head_falls_back_to_gitfile(linked=False, search_only=True)

    def defer_review(self, wait="commit"):
        self.enterContext(patch.object(review_links, "_last_defer_probe", {}))
        self.worker_turn()
        if wait == "change":
            self.verdict = FINDINGS
            self.observe()
            self.next_turn_source = "review-feedback"
            self.resume_turn()  # B1267: a request at an unchanged scope comes only from resume
            self.assertIn(EMPTY_REQUEST, self.send.call_args.args[1])
        self.verdict = "DEFERRED: waiting for the work."
        self.observe()
        self.verdict = None
        self.assertEqual(self.saved_link()["deferred"]["wait"], wait)
        self.send.reset_mock()

    def defer_review_and_replace_worktree_at_same_commit(self, wait):
        self.make_tracked_file()
        # Select the live cwd so the old commit-gate row cannot pin the moved worktree.
        self.worker.update(cwd=str(self.reviewed))
        self.worker.pop("process_start")
        before = self.scope(self.worker)
        self.defer_review(wait)
        self.git("worktree", "move", str(self.reviewed), str(self.root / "moved"))
        self.git("worktree", "add", "-q", "--detach", str(self.reviewed), before["commit"])
        replacement = self.scope(self.worker)
        for field in ("folder", "commit", "dirty", "mark"):
            self.assertEqual(replacement[field], before[field], field)
        self.assertNotEqual(replacement["git_dir"], before["git_dir"])
        return replacement

    def test_commit_deferral_releases_for_replacement_worktree_at_same_commit(self):
        replacement = self.defer_review_and_replace_worktree_at_same_commit("commit")
        self.observe()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertIn(f'Commit under review: {replacement["commit"]} in {shlex.quote(replacement["folder"])}',
                      self.send.call_args.args[1])
        link = self.saved_link()
        self.assertNotIn("deferred", link)
        self.assertEqual(link["review_git_dir"], replacement["git_dir"])
        self.assertEqual(link["request_scope"]["git_dir"], replacement["git_dir"])

    def test_change_deferral_releases_for_replacement_worktree_with_same_mark(self):
        self.defer_review_and_replace_worktree_at_same_commit("change")
        self.observe()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertNotIn(EMPTY_REQUEST, self.send.call_args.args[1])
        self.assertNotIn("deferred", self.saved_link())

    def test_commit_deferral_holds_when_replacement_git_directory_is_unreadable(self):
        replacement = self.defer_review_and_replace_worktree_at_same_commit("commit")
        deferred = self.saved_link()["deferred"]
        self.scope = Mock(wraps=self.scope)
        with patch.object(commit_gate, "live_git_dir_key", return_value=None):
            self.assertEqual(self.commit(self.worker), replacement["commit"])
            self.observe()
        self.scope.assert_not_called()
        self.send.assert_not_called()
        self.assertEqual(self.saved_link()["deferred"], deferred)

    def unreadable_git_dir(self, folder):
        live_key = commit_gate.live_git_dir_key

        def identity(path, **kwargs):
            return None if path == str(folder) else live_key(path, **kwargs)

        return patch.object(commit_gate, "live_git_dir_key", side_effect=identity)

    def assert_commit_wait_held(self, before):
        after = self.saved_link()
        with self.subTest(effect="delivery"):
            self.assertEqual(self.send.call_count, 0, "The probe sent a review request")
        for field in ("review_commit", "request_scope", "deferred"):
            with self.subTest(effect=field):
                self.assertEqual(after.get(field), before[field])

    def test_commit_wait_keeps_gate_identity_when_row_head_read_fails(self):
        self.defer_review()
        before = self.saved_link()
        outer, nested, row_key = self.nested_gate_row("above-top")
        top = nested / "subdir"
        self.git("config", "core.worktree", str(top), cwd=nested)
        self.assertEqual(self.git("rev-parse", "--show-toplevel", cwd=nested), str(top))
        self.assertNotEqual(commit_gate.live_git_dir_key(str(nested)), row_key)
        self.worker["cwd"] = str(nested)
        with self.failed_row_head_read(outer, simulate=True):
            self.assertIsNone(server.review_scope_of(self.worker))
        with self.failed_row_head_read(outer, simulate=True):
            self.observe()
        self.assert_commit_wait_held(before)

    def assert_commit_wait_held_after_unreadable_gate_commit(self, folder):
        self.defer_review()
        before = self.saved_link()
        head = self.commit_in(folder, "New gated commit")
        self.assertNotEqual(head, before["review_commit"])
        self.assertEqual(self.commit(self.worker), head)
        with self.unreadable_git_dir(folder):
            self.observe()
        self.assert_commit_wait_held(before)

    def test_commit_wait_keeps_same_worktree_when_gate_identity_is_unreadable(self):
        self.assert_commit_wait_held_after_unreadable_gate_commit(self.reviewed)

    def test_commit_wait_keeps_wait_when_new_worktree_gate_identity_is_unreadable(self):
        self.assert_commit_wait_held_after_unreadable_gate_commit(self.another_worktree())

    def test_commit_wait_releases_for_a_verified_gated_commit(self):
        self.defer_review()
        head = self.commit_in(self.reviewed, "New gated commit")
        row = server.review_gate_records()[0]["claude", WORKER_THREAD][0]
        self.assertEqual(row["folder"], str(self.reviewed))
        self.assertIsNotNone(row["git_dir"])
        self.observe()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertIn(f"Commit under review: {head} in {shlex.quote(str(self.reviewed))}",
                      self.send.call_args.args[1])
        link = self.saved_link()
        self.assertNotIn("deferred", link)
        self.assertEqual(link["review_commit"], head)
        self.assertEqual(link["review_git_dir"], row["git_dir"])
        self.assertEqual(link["request_scope"]["git_dir"], row["git_dir"])

    @contextmanager
    def unreadable_identity_after(self, owner, name):
        read = getattr(owner, name)
        live_identity = commit_gate.live_git_dir_key
        fail_next = False
        failed_folders = []

        def read_then_arm(*args, **kwargs):
            nonlocal fail_next
            result = read(*args, **kwargs)
            fail_next = True
            return result

        def identity(folder, **kwargs):
            nonlocal fail_next
            if fail_next:
                fail_next = False
                failed_folders.append(folder)
                return None
            return live_identity(folder, **kwargs)

        with (patch.object(owner, name, side_effect=read_then_arm) as step,
              patch.object(commit_gate, "live_git_dir_key", side_effect=identity)):
            yield
        step.assert_called_once()
        self.assertEqual(failed_folders, [str(self.reviewed)])

    def test_deferred_follow_up_rejects_replaced_worktree(self):
        approved = self.approve_reviewed_worktree()
        identity = self.gate_fields(self.reviewed)["git_dir"]
        self.observe("Working")
        self.git("commit", "-qm", "Follow-up", "--allow-empty", cwd=self.reviewed)
        self.observe(reviewer_state="Working")
        self.assertEqual(self.send.call_count, 2)
        link = self.saved_link()
        self.assertEqual(link["follow_up_folder"], str(self.reviewed))
        replacement = self.replace_reviewed_worktree()
        self.observe()
        with self.subTest("deferred identity"):
            self.assertEqual(link.get("follow_up_git_dir"), identity)
        with self.subTest("delivery"):
            self.assertEqual(self.saved_link().get("review_commit"), approved)
            self.assertEqual(self.send.call_count, 2)
            self.assertNotIn(replacement, self.send.call_args.args[1])

    def test_first_request_is_unbound_when_row_head_read_crosses_replacement(self):
        folder = str(self.reviewed)
        self.worker["cwd"] = folder
        row, = server.review_gate_records()[0]["claude", WORKER_THREAD]
        row_key = commit_gate.git_dir_key(row["git_dir"])
        read_head = review_scope.head
        gap_reads = []
        replacement = None

        def head(path):
            nonlocal replacement
            if path != folder or gap_reads:
                return read_head(path)
            replacement = self.replace_reviewed_worktree(during_move=lambda: gap_reads.append(read_head(path)))
            return gap_reads[0]

        with patch.object(review_scope, "head", side_effect=head):
            self.worker_turn()
        self.assertEqual(gap_reads, [None])
        replacement_key = commit_gate.live_git_dir_key(folder)
        self.assertIsNotNone(replacement_key)
        self.assertNotEqual(replacement_key, row_key)
        self.send.assert_called_once()
        self.assertNotIn("Commit under review:", self.send.call_args.args[1])
        link = self.saved_link()
        self.assertNotIn("review_commit", link)
        self.assertNotIn("review_git_dir", link)
        self.deliver_approval(replacement)
        self.assertNotIn("approved_commit", self.saved_link())

    def test_first_request_binds_nested_checkout_when_row_head_read_fails(self):
        outer = self.root / "outer"
        nested = outer / "nested"
        self.git("init", "-q", str(outer))
        self.git("init", "-q", str(nested))
        self.git("commit", "-qm", "Nested change", "--allow-empty", cwd=nested)
        nested_head = self.git("rev-parse", "HEAD", cwd=nested)
        self.gate_log.write_text("", encoding="utf-8")
        self.record_gate_check(**self.gate_fields(outer, "Outer change", unborn=True))
        self.git("commit", "-qm", "Outer change", "--allow-empty", cwd=outer)
        self.worker["cwd"] = str(nested)
        read_head = review_scope.head
        row_reads = []

        def head(path):
            if path == str(outer) and not row_reads:
                row_reads.append(None)
                return None
            return read_head(path)

        with patch.object(review_scope, "head", side_effect=head):
            self.worker_turn()
        self.assertIn(None, row_reads, "Expected a failed HEAD read for the gate row")
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertIn(f"Commit under review: {nested_head} in {shlex.quote(str(nested))}",
                      self.send.call_args.args[1])
        link = self.saved_link()
        self.assertEqual(link["review_commit"], nested_head)
        key = commit_gate.live_git_dir_key(str(nested))
        self.assertIsNotNone(key)
        self.assertEqual(link["review_git_dir"], dict(zip(("path", "dev", "ino"), key)))

    def test_first_request_is_unbound_when_git_resolves_row_path_to_parent(self):
        folder = self.start / "nested worktree"
        self.git("worktree", "add", "-qb", "nested", str(folder))
        self.gate_log.write_text("", encoding="utf-8")
        self.commit_in(folder, "Nested change")
        parent_head = self.git("rev-parse", "HEAD")
        self.worker["cwd"] = str(folder)
        read_head = review_scope.head
        read_checkout = commit_gate.live_checkout
        gap_reads = []
        tops = []

        def head(path):
            if path != str(folder) or gap_reads:
                return read_head(path)
            self.git("worktree", "move", path, str(self.root / "moved-nested"))
            result = read_head(path)
            gap_reads.append(result)
            self.assertIsNone(result)
            folder.mkdir()
            return result

        def checkout(path):
            found = read_checkout(path)
            if path == str(folder.resolve()):
                tops.append(None if found is None else found[0])
            return found

        with (patch.object(review_scope, "head", side_effect=head),
              patch.object(commit_gate, "live_checkout", side_effect=checkout)):
            self.worker_turn()
        self.assertEqual(gap_reads, [None])
        self.assertIn(str(self.start.resolve()), tops)
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertNotIn("Commit under review:", self.send.call_args.args[1])
        link = self.saved_link()
        self.assertNotIn("review_commit", link)
        self.assertNotIn("review_git_dir", link)
        self.deliver_approval(parent_head)
        self.assertNotIn("approved_commit", self.saved_link())

    def test_first_request_is_unbound_when_nested_lookup_goes_stale(self):
        outer = self.root / "outer"
        nested = outer / "nested"
        self.git("init", "-q", str(outer))
        self.git("init", "-q", str(nested))
        self.git("commit", "-qm", "Nested change", "--allow-empty", cwd=nested)
        nested_head = self.git("rev-parse", "HEAD", cwd=nested)
        self.gate_log.write_text("", encoding="utf-8")
        self.record_gate_check(**self.gate_fields(outer, "Outer change", unborn=True))
        self.git("commit", "-qm", "Outer change", "--allow-empty", cwd=outer)
        self.worker["cwd"] = str(nested)
        read_head = review_scope.head
        read_checkout = commit_gate.live_checkout
        row_reads = []
        replacement_head = None

        def head(path):
            if path == str(outer) and not row_reads:
                row_reads.append(None)
                return None
            return read_head(path)

        def checkout(path):
            nonlocal replacement_head
            found = read_checkout(path)
            if path == str(nested.resolve()) and replacement_head is None:
                self.assertIsNotNone(found)
                self.assertEqual(found[0], path)
                self.assertIsNotNone(found[1])
                outer.rename(self.root / "moved-outer")
                self.git("init", "-q", str(outer))
                self.git("commit", "-qm", "Replacement outer", "--allow-empty", cwd=outer)
                nested.mkdir()
                replacement_head = self.git("rev-parse", "HEAD", cwd=nested)
            return found

        with (patch.object(review_scope, "head", side_effect=head),
              patch.object(commit_gate, "live_checkout", side_effect=checkout)):
            self.worker_turn()
        self.assertIn(None, row_reads, "Expected a failed HEAD read for the gate row")
        self.assertIsNotNone(replacement_head)
        self.assertNotEqual(replacement_head, nested_head)
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertNotIn("Commit under review:", self.send.call_args.args[1])
        link = self.saved_link()
        self.assertNotIn("review_commit", link)
        self.assertNotIn("review_git_dir", link)
        self.deliver_approval(replacement_head)
        self.assertNotIn("approved_commit", self.saved_link())

    def test_first_request_is_unbound_when_repository_appears_after_row_moves(self):
        folder = self.start / "nested worktree"
        nested = folder / "sub"
        self.git("worktree", "add", "-qb", "nested", str(folder))
        self.gate_log.write_text("", encoding="utf-8")
        self.commit_in(folder, "Row change")
        nested.mkdir()
        self.worker["cwd"] = str(nested)
        row_key = commit_gate.live_git_dir_key(str(folder))
        self.assertIsNotNone(row_key)
        read_head = review_scope.head
        gap_reads = []

        def head(path):
            if path != str(folder) or gap_reads:
                return read_head(path)
            self.git("worktree", "move", path, str(self.root / "moved-nested"))
            result = read_head(path)
            gap_reads.append(result)
            self.assertIsNone(result)
            self.git("worktree", "add", "-qb", "nested-replacement", path, "main")
            self.git("init", "-q", str(nested))
            self.git("commit", "-qm", "New nested change", "--allow-empty", cwd=nested)
            return result

        with patch.object(review_scope, "head", side_effect=head):
            self.worker_turn()
        self.assertEqual(gap_reads, [None])
        replacement_key = commit_gate.live_git_dir_key(str(folder))
        self.assertIsNotNone(replacement_key)
        self.assertNotEqual(replacement_key[2], row_key[2])
        found = commit_gate.live_checkout(str(nested))
        self.assertIsNotNone(found)
        self.assertEqual(found[0], str(nested.resolve()))
        self.assertIsNotNone(found[1])
        self.assertNotEqual(found[1][2], row_key[2])
        replacement_head = self.git("rev-parse", "HEAD", cwd=nested)
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertNotIn("Commit under review:", self.send.call_args.args[1])
        link = self.saved_link()
        self.assertNotIn("review_commit", link)
        self.assertNotIn("review_git_dir", link)
        self.deliver_approval(replacement_head)
        self.assertNotIn("approved_commit", self.saved_link())

    def test_first_request_is_unbound_when_nested_checkout_swaps_after_git(self):
        outer = self.root / "outer"
        nested = outer / "nested"
        self.git("init", "-q", str(outer))
        self.git("init", "-q", str(nested))
        self.git("commit", "-qm", "Nested change", "--allow-empty", cwd=nested)
        nested_head = self.git("rev-parse", "HEAD", cwd=nested)
        self.gate_log.write_text("", encoding="utf-8")
        self.record_gate_check(**self.gate_fields(outer, "Outer change", unborn=True))
        self.git("commit", "-qm", "Outer change", "--allow-empty", cwd=outer)
        self.worker["cwd"] = str(nested)
        row_key = commit_gate.live_git_dir_key(str(outer))
        old_key = commit_gate.live_git_dir_key(str(nested))
        self.assertIsNotNone(row_key)
        self.assertIsNotNone(old_key)
        read_head = review_scope.head
        read_git = commit_gate._git
        row_reads = []
        git_reads = []

        def head(path):
            if path == str(outer) and not row_reads:
                row_reads.append(None)
                return None
            return read_head(path)

        def git(folder, *args, **kwargs):
            result = read_git(folder, *args, **kwargs)
            if "--show-toplevel" in args and not git_reads:
                self.assertIsNotNone(result)
                self.assertEqual(result.returncode, 0)
                git_reads.append(os.fsdecode(result.stdout).splitlines())
                nested.rename(outer / "moved-nested")
                self.git("init", "-q", str(nested))
                self.git("commit", "-qm", "Replacement nested", "--allow-empty", cwd=nested)
            return result

        with (patch.object(review_scope, "head", side_effect=head),
              patch.object(commit_gate, "_git", side_effect=git)):
            self.worker_turn()
        self.assertIn(None, row_reads, "Expected a failed HEAD read for the gate row")
        self.assertEqual(git_reads, [[str(nested.resolve()), old_key[0]]])
        self.assertEqual(commit_gate.live_git_dir_key(str(outer)), row_key)
        new_key = commit_gate.live_git_dir_key(str(nested))
        self.assertIsNotNone(new_key)
        self.assertEqual(new_key[0], old_key[0])
        self.assertNotEqual(new_key[2], old_key[2])
        replacement_head = self.git("rev-parse", "HEAD", cwd=nested)
        self.assertNotEqual(replacement_head, nested_head)
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertNotIn("Commit under review:", self.send.call_args.args[1])
        link = self.saved_link()
        self.assertNotIn("review_commit", link)
        self.assertNotIn("review_git_dir", link)
        self.deliver_approval(replacement_head)
        self.assertNotIn("approved_commit", self.saved_link())

    def test_first_request_is_unbound_when_entry_swaps_after_its_read(self):
        outer = self.root / "outer"
        nested = outer / "nested"
        self.git("init", "-q", str(outer))
        self.git("init", "-q", str(nested))
        self.git("commit", "-qm", "Nested change", "--allow-empty", cwd=nested)
        nested_head = self.git("rev-parse", "HEAD", cwd=nested)
        self.gate_log.write_text("", encoding="utf-8")
        self.record_gate_check(**self.gate_fields(outer, "Outer change", unborn=True))
        self.git("commit", "-qm", "Outer change", "--allow-empty", cwd=outer)
        self.worker["cwd"] = str(nested)
        row_key = commit_gate.live_git_dir_key(str(outer))
        old_key = commit_gate.live_git_dir_key(str(nested))
        self.assertIsNotNone(row_key)
        self.assertIsNotNone(old_key)
        read_head = review_scope.head
        read_entry = commit_gate._read_git_entry
        row_reads, snapshots = [], []

        def head(path):
            if path == str(outer) and not row_reads:
                row_reads.append(None)
                return None
            return read_head(path)

        def read_then_swap(dot_git):
            result = read_entry(dot_git)
            if dot_git == str(nested / ".git") and not snapshots:
                snapshots.append(result[1])
                nested.rename(outer / "moved-nested")
                self.git("init", "-q", str(nested))
                self.git("commit", "-qm", "Replacement nested", "--allow-empty", cwd=nested)
            return result

        with (patch.object(review_scope, "head", side_effect=head),
              patch.object(commit_gate, "_read_git_entry", side_effect=read_then_swap)):
            self.worker_turn()
        self.assertIn(None, row_reads, "Expected a failed HEAD read for the gate row")
        self.assertEqual(snapshots, [old_key])
        self.assertEqual(commit_gate.live_git_dir_key(str(outer)), row_key)
        new_key = commit_gate.live_git_dir_key(str(nested))
        self.assertIsNotNone(new_key)
        self.assertEqual(new_key[0], old_key[0])
        self.assertNotEqual(new_key[2], old_key[2])
        replacement = self.git("rev-parse", "HEAD", cwd=nested)
        self.assertNotEqual(replacement, nested_head)
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertNotIn("Commit under review:", self.send.call_args.args[1])
        link = self.saved_link()
        self.assertNotIn("review_commit", link)
        self.assertNotIn("review_git_dir", link)
        self.deliver_approval(replacement)
        self.assertNotIn("approved_commit", self.saved_link())

    def test_first_request_binds_nested_checkout_with_symlinked_git(self):
        read_head = review_scope.head
        for layout in ("symlink", "empty-directory"):
            with self.subTest(layout=layout):
                outer = self.root / f"outer-{layout}"
                nested = outer / "nested"
                sub = nested / "sub"
                self.git("init", "-q", str(outer))
                self.git("init", "-q", str(nested))
                self.git("commit", "-qm", "Nested change", "--allow-empty", cwd=nested)
                sub.mkdir()
                checkout = nested
                if layout == "symlink":
                    checkout = self.root / "outside"
                    self.git("init", "-q", str(checkout))
                    self.git("commit", "-qm", "Outside change", "--allow-empty", cwd=checkout)
                    (sub / ".git").symlink_to(checkout / ".git", target_is_directory=True)
                else:
                    (sub / ".git").mkdir()
                expected_head = self.git("rev-parse", "HEAD", cwd=checkout)
                expected_key = commit_gate.live_git_dir_key(str(checkout))
                self.assertIsNotNone(expected_key)
                self.record_gate_check(**self.gate_fields(outer, "Outer change", unborn=True))
                self.git("commit", "-qm", "Outer change", "--allow-empty", cwd=outer)
                self.worker["cwd"] = str(sub)
                self.send.reset_mock()
                row_reads = []

                def head(path):
                    if path == str(outer) and not row_reads:
                        row_reads.append(None)
                        return None
                    return read_head(path)

                with (patch.object(review_links, "FILE", self.root / f"links-{layout}.json"),
                      patch.object(review_links, "_last_sent", {}),
                      patch.object(review_scope, "head", side_effect=head)):
                    review_links.add(worker=self.worker["id"], reviewer=self.reviewer["id"],
                                     worker_thread=WORKER_THREAD, reviewer_thread=THREAD,
                                     name="B286 test", agent="claude")
                    self.worker_turn()
                    link = self.saved_link()
                self.assertIn(None, row_reads, "Expected a failed HEAD read for the gate row")
                self.send.assert_called_once()
                self.assertEqual(self.send.call_args.args[0], self.reviewer)
                self.assertIn(f"Commit under review: {expected_head} in {shlex.quote(str(sub))}",
                              self.send.call_args.args[1])
                self.assertEqual(link["review_commit"], expected_head)
                self.assertEqual(link["review_git_dir"], dict(zip(("path", "dev", "ino"), expected_key)))

    def test_first_request_binds_nested_checkout_with_stale_commondir(self):
        read_head = review_scope.head
        for layout in ("missing-target", "objects-without-refs"):
            with self.subTest(layout=layout):
                outer = self.root / f"outer-{layout}"
                nested = outer / "nested"
                sub = nested / "subdir"
                self.git("init", "-q", str(outer))
                self.git("init", "-q", str(nested))
                self.git("commit", "-qm", "Nested change", "--allow-empty", cwd=nested)
                dot_git = sub / ".git"
                dot_git.mkdir(parents=True)
                common = self.root / f"common-{layout}"
                if layout == "objects-without-refs":
                    (common / "objects").mkdir(parents=True)
                (dot_git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
                (dot_git / "commondir").write_bytes(os.fsencode(common))

                git_dir = nested / ".git"
                self.assertEqual(self.git("rev-parse", "--absolute-git-dir", cwd=sub), str(git_dir))
                expected_head = self.git("rev-parse", "HEAD", cwd=nested)
                info = git_dir.stat()
                expected_dir = {"path": str(git_dir.resolve()), "dev": info.st_dev, "ino": info.st_ino}
                self.record_gate_check(**self.gate_fields(outer, "Outer change", unborn=True))
                self.git("commit", "-qm", "Outer change", "--allow-empty", cwd=outer)
                self.worker["cwd"] = str(sub)
                self.send.reset_mock()
                row_reads = []

                def head(path):
                    if path == str(outer) and not row_reads:
                        row_reads.append(None)
                        return None
                    return read_head(path)

                with (patch.object(review_links, "FILE", self.root / f"links-{layout}.json"),
                      patch.object(review_links, "_last_sent", {}),
                      patch.object(review_scope, "head", side_effect=head)):
                    review_links.add(worker=self.worker["id"], reviewer=self.reviewer["id"],
                                     worker_thread=WORKER_THREAD, reviewer_thread=THREAD,
                                     name="B286 test", agent="claude")
                    self.worker_turn()
                    link = self.saved_link()
                self.assertIn(None, row_reads, "Expected a failed HEAD read for the gate row")
                self.send.assert_called_once()
                self.assertEqual(self.send.call_args.args[0], self.reviewer)
                self.assertIn(f"Commit under review: {expected_head} in {shlex.quote(str(sub))}",
                              self.send.call_args.args[1])
                self.assertEqual(link["review_commit"], expected_head)
                self.assertEqual(link["review_git_dir"], expected_dir)

    def test_first_request_is_unbound_when_commondir_is_replaced_during_its_read(self):
        outer = self.root / "outer"
        nested = outer / "nested"
        deeper = nested / "deeper"
        self.git("init", "-q", str(outer))
        self.record_gate_check(**self.gate_fields(outer, "Outer change", unborn=True))
        self.git("commit", "-qm", "Outer change", "--allow-empty", cwd=outer)
        self.git("init", "-q", str(nested))
        self.git("commit", "-qm", "Nested change", "--allow-empty", cwd=nested)
        nested_head = self.git("rev-parse", "HEAD", cwd=nested)
        self.git("init", "-q", str(deeper))
        self.git("commit", "-qm", "Deeper change", "--allow-empty", cwd=deeper)
        deeper_head = self.git("rev-parse", "HEAD", cwd=deeper)
        dot_git = deeper / ".git"
        commondir = dot_git / "commondir"
        commondir.write_bytes(os.fsencode(dot_git) + b"\n")
        bad_common = self.root / "bad-common"
        (bad_common / "objects").mkdir(parents=True)
        replacement = self.root / "replacement-commondir"
        replacement.write_bytes(os.fsencode(bad_common) + b"\n")
        self.assertNotEqual(deeper_head, nested_head)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=deeper), deeper_head)
        self.worker["cwd"] = str(deeper)
        read_head = review_scope.head
        row_reads = []

        def head(path):
            if path == str(outer):
                result = read_head(path) if row_reads else None
                row_reads.append(result)
                return result
            return read_head(path)

        calls = GitEntryCalls(after_git_call("lstat", commondir), lambda: swap_git_object(commondir, replacement))
        with (patch.object(review_scope, "head", side_effect=head), inject_git_entry_read(dot_git, calls)):
            self.worker_turn()
        self.assertIn(None, row_reads, "Expected a failed HEAD read for the landed gate row")
        self.assertIsNotNone(calls.injected, "The replacement point must be reached")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=deeper), nested_head)
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        request = self.send.call_args.args[1]
        link = self.saved_link()
        self.assertEqual(("Commit under review:" in request, nested_head in request,
                          link.get("review_commit"), link.get("review_git_dir")), (False, False, None, None))

    def test_first_request_is_unbound_when_repo_read_crosses_replacement(self):
        head = self.git("rev-parse", "HEAD", cwd=self.reviewed)
        read = server.review_scope.repo_identity

        def replace_then_read(folder):
            self.assertEqual(folder, str(self.reviewed))
            self.replace_reviewed_worktree()
            return read(folder)

        with patch.object(server.review_scope, "repo_identity", side_effect=replace_then_read) as repo:
            self.worker_turn()
            repo.assert_called_once()
        self.assertEqual(self.send.call_count, 1)
        self.assertNotIn("Commit under review:", self.send.call_args.args[1])
        self.assertNotIn("review_commit", self.saved_link())
        self.deliver_approval(head)
        self.assertNotIn("approved_commit", self.saved_link())

    def test_bound_request_waits_when_repo_read_crosses_replacement(self):
        approved = self.approve_reviewed_worktree()
        self.observe("Working")
        self.git("commit", "-qm", "Follow-up", "--allow-empty", cwd=self.reviewed)
        read = server.review_scope.repo_identity

        def replace_then_read(folder):
            self.assertEqual(folder, str(self.reviewed))
            self.replace_reviewed_worktree()
            return read(folder)

        with patch.object(server.review_scope, "repo_identity", side_effect=replace_then_read) as repo:
            self.observe()
            repo.assert_called_once()
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.saved_link()["review_commit"], approved)
        self.assertIn("scope_retry_at", self.saved_link())

    def test_first_request_is_unbound_when_repo_check_cannot_read_identity(self):
        head = self.git("rev-parse", "HEAD", cwd=self.reviewed)
        with self.unreadable_identity_after(review_scope, "repo_identity"):
            self.worker_turn()
        self.assertEqual(self.send.call_count, 1)
        self.assertNotIn("Commit under review:", self.send.call_args.args[1])
        self.assertNotIn("review_commit", self.saved_link())
        self.deliver_approval(head)
        self.assertNotIn("approved_commit", self.saved_link())

    def test_bound_request_waits_when_repo_check_cannot_read_identity(self):
        approved = self.approve_reviewed_worktree()
        self.observe("Working")
        self.commit_in(self.reviewed, "Follow-up commit")
        with self.unreadable_identity_after(review_scope, "repo_identity"):
            self.observe()
        self.assertEqual(self.send.call_count, 2)
        link = self.saved_link()
        self.assertEqual(link["review_commit"], approved)
        self.assertIn("scope_retry_at", link)

    def replace_during_work_mark_read(self):
        read = self.work_mark
        git_dir = self.gate_fields(self.reviewed)["git_dir"]

        def replace_then_read(entry):
            self.assertEqual(entry.get("review_folder"), str(self.reviewed))
            self.assertEqual(entry.get("review_git_dir"), git_dir)
            self.replace_reviewed_worktree()
            return read(entry)

        return patch.object(self, "work_mark", side_effect=replace_then_read)

    def test_first_request_waits_when_work_mark_read_crosses_replacement(self):
        head = self.git("rev-parse", "HEAD", cwd=self.reviewed)
        with self.replace_during_work_mark_read() as mark:
            self.worker_turn()
            mark.assert_called_once()
        self.assertEqual(self.send.call_count, 0)
        self.assertNotIn("review_commit", self.saved_link())
        self.observe()
        self.send.assert_not_called()
        self.assertNotIn("review_commit", self.saved_link())
        self.assertIn("scope_retry_at", self.saved_link())
        replacement = self.commit_in(self.reviewed, "Confirmed work in the replacement")
        self.observe()
        self.send.assert_called_once()
        self.assertIn(f"Commit under review: {replacement} in {shlex.quote(str(self.reviewed))}",
                      self.send.call_args.args[1])
        self.deliver_approval(head)
        self.assertNotIn("approved_commit", self.saved_link())

    def test_bound_request_waits_when_work_mark_read_crosses_replacement(self):
        approved = self.approve_reviewed_worktree()
        self.observe("Working")
        self.git("commit", "-qm", "Follow-up", "--allow-empty", cwd=self.reviewed)
        with self.replace_during_work_mark_read() as mark:
            self.observe()
            mark.assert_called_once()
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.saved_link()["review_commit"], approved)
        self.observe()
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.saved_link()["review_commit"], approved)
        self.assertIn("scope_retry_at", self.saved_link())

    def test_first_request_waits_when_late_check_cannot_read_identity(self):
        head = self.git("rev-parse", "HEAD", cwd=self.reviewed)
        with self.unreadable_identity_after(self, "work_mark"):
            self.worker_turn()
        self.send.assert_not_called()
        self.assertNotIn("review_commit", self.saved_link())
        self.observe()
        self.send.assert_called_once()
        self.assertIn(f"Commit under review: {head}", self.send.call_args.args[1])
        self.assertEqual(self.saved_link()["review_commit"], head)

    def test_stale_approval_checks_deferred_follow_up_identity(self):
        self.worker_turn()
        head = self.git("rev-parse", "HEAD", cwd=self.reviewed)
        identity = self.gate_fields(self.reviewed)["git_dir"]
        read = self.scope

        def commit_then_read(entry):
            self.git("commit", "-qm", "Commit after the approval HEAD read", "--allow-empty", cwd=self.reviewed)
            return read(entry)

        with patch.object(self, "scope", side_effect=commit_then_read):
            self.deliver_approval(head)
        link = self.saved_link()
        self.assertEqual(link["stale_commit"], head)
        self.assertEqual(link["follow_up_folder"], str(self.reviewed))
        self.replace_reviewed_worktree()
        self.observe()
        with self.subTest("deferred identity"):
            self.assertEqual(link.get("follow_up_git_dir"), identity)
        with self.subTest("delivery"):
            self.assertEqual(self.send.call_count, 1)
            self.assertEqual(self.saved_link()["review_commit"], head)

    def test_follow_up_baselines_reject_replaced_worktree(self):
        self.approve_reviewed_worktree()
        link = self.saved_link()
        legacy = dict(link)
        legacy.pop("approved_state")
        self.replace_reviewed_worktree()
        for label, baseline in (("verdict", link), ("legacy binding", legacy)):
            with self.subTest(baseline=label):
                self.assertEqual(review_links._follow_up_change(baseline, self.worker, self.scope), (None, None))

    def test_unreadable_verdict_keeps_bound_worktree_identity(self):
        self.worker_turn()
        head = self.git("rev-parse", "HEAD", cwd=self.reviewed)
        identity = self.gate_fields(self.reviewed)["git_dir"]
        with patch.object(self, "scope", return_value=None):
            self.deliver_approval(head)
        link = self.saved_link()
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(link["approved_state"].get("git_dir"), identity)
        self.replace_reviewed_worktree()
        self.assertEqual(review_links._follow_up_change(link, self.worker, self.scope), (None, None))

    def test_verdict_takes_identity_from_live_scope_without_a_saved_one(self):
        head = self.git("rev-parse", "HEAD", cwd=self.reviewed)
        identity = self.gate_fields(self.reviewed)["git_dir"]
        self.assertEqual(commit_gate.live_git_dir_key(str(self.reviewed)), commit_gate.git_dir_key(identity))
        initial_rows = review_links._read()
        baselines = {}
        for request in ("bound", "unbound"):
            with (self.subTest(request=request),
                  patch.object(review_links, "FILE", self.root / f"{request}-review-links.json"),
                  patch.object(self, "next_turn_source", "user")):
                review_links._write(initial_rows)
                self.send.reset_mock()
                if request == "bound":
                    self.worker_turn()
                    rows = review_links._read()
                    link = next(row for row in rows if row.get("reviewer") == self.reviewer["id"])
                    self.assertEqual(link["review_folder"], str(self.reviewed))
                    self.assertEqual(link["review_commit"], head)
                    self.assertEqual(link.pop("review_git_dir"), identity)
                    review_links._write(rows)
                else:
                    with patch.object(self, "scope", return_value=None):
                        self.worker_turn()
                    self.assertNotIn("review_commit", self.saved_link())
                    self.assertNotIn("Commit under review:", self.send.call_args.args[1])
                self.send.assert_called_once()
                self.assertNotIn("review_git_dir", self.saved_link())
                self.deliver_approval(head)
                self.assertEqual(self.send.call_count, 2)
                self.assertEqual(self.send.call_args.args[0], self.worker)
                link = baselines[request] = self.saved_link()
                self.assertEqual(link["approved_state"]["commit"], head)
                self.assertEqual(link["approved_state"]["folder"], str(self.reviewed))
                self.assertEqual(link["approved_state"].get("git_dir"), identity)

        self.replace_reviewed_worktree()
        for request, link in baselines.items():
            with self.subTest(request=request, after_replacement=True):
                self.assertEqual(review_links._follow_up_change(link, self.worker, self.scope), (None, None))

    def test_idle_close_keeps_reviewer_when_worktree_was_replaced(self):
        self.approve_reviewed_worktree()
        self.worker_turn()  # The turn that received the approval ended without changes.
        self.assertEqual(self.send.call_count, 2)
        self.assertFalse(self.reviewer_should_stay_open())

        with self.subTest(worktree="unreadable"):
            self.assertTrue(self.reviewed.is_dir())
            with patch.object(commit_gate, "live_git_dir_key", return_value=None):
                self.assertFalse(self.reviewer_should_stay_open())

        self.replace_reviewed_worktree()
        with self.subTest(worktree="replaced"):
            self.assertTrue(self.reviewer_should_stay_open())

        with self.subTest(worktree="replaced, legacy link"):
            rows = review_links._read()
            link = next(row for row in rows if row.get("reviewer") == self.reviewer["id"])
            link["approved_state"].pop("git_dir")
            link.pop("review_git_dir")
            with patch.object(review_links, "FILE", self.root / "legacy-review-links.json"):
                review_links._write(rows)
                self.assertTrue(self.reviewer_should_stay_open())

        with self.subTest(worktree="removed"):
            self.git("worktree", "remove", str(self.reviewed))
            self.assertFalse(self.reviewed.exists())
            self.assertFalse(self.reviewer_should_stay_open())

    def test_worktree_identities_load_only_when_valid(self):
        folder = str(self.reviewed)
        identity = self.gate_fields(self.reviewed)["git_dir"]
        baseline = {"commit": self.git("rev-parse", "HEAD", cwd=self.reviewed), "dirty": False,
                    "mark": None, "folder": folder, "at": self.now}
        rows = review_links._read()
        link = next(row for row in rows if row.get("reviewer") == self.reviewer["id"])
        link.update(review_folder=folder, follow_up_folder=folder,
                    review_git_dir=identity, follow_up_git_dir=identity,
                    approved_state=dict(baseline, git_dir=identity))
        review_links._write(rows)
        saved = self.saved_link()
        with self.subTest("valid identities"):
            self.assertEqual(saved.get("review_git_dir"), identity)
            self.assertEqual(saved.get("follow_up_git_dir"), identity)
            self.assertEqual(saved.get("approved_state"), dict(baseline, git_dir=identity))

        for value in ([], {"path": folder}, dict(identity, path="relative"), dict(identity, extra=1),
                      dict(identity, dev=True), dict(identity, ino=False), dict(identity, dev=-1),
                      dict(identity, ino=-1), dict(identity, ino="1")):
            with self.subTest(invalid=value):
                link.update(review_git_dir=value, follow_up_git_dir=value, approved_state=dict(baseline, git_dir=value))
                review_links._write(rows)
                saved = self.saved_link()
                self.assertNotIn("review_git_dir", saved)
                self.assertNotIn("follow_up_git_dir", saved)
                self.assertEqual(saved["approved_state"], baseline)

        link.pop("review_folder")
        link.update(follow_up_folder=42, review_git_dir=identity, follow_up_git_dir=identity, approved_state=baseline)
        review_links._write(rows)
        saved = self.saved_link()
        with self.subTest("orphan identities"):
            self.assertNotIn("review_git_dir", saved)
            self.assertNotIn("follow_up_git_dir", saved)
            self.assertEqual(saved["approved_state"], baseline)

    def test_normal_request_binds_worktree_identity_and_forwards_approval(self):
        head = self.approve_reviewed_worktree()
        link = self.saved_link()
        identity = self.gate_fields(self.reviewed)["git_dir"]
        self.assertEqual(link["review_commit"], head)
        self.assertEqual(link["review_folder"], str(self.reviewed))
        self.assertEqual(link["review_repo"], server.review_scope.repo_identity(str(self.reviewed)))
        self.assertEqual(link["approved_commit"], head)
        self.assertEqual(link.get("review_git_dir"), identity)
        self.assertEqual(link["approved_state"].get("git_dir"), identity)

    # Round 1 real Git cases.
    def test_unchanged_follow_up_skips_review_after_gate_worktree_changes(self):
        self.approve_reviewed_worktree(earlier_gate_points_to_start=True)
        self.worker_turn()
        self.assertEqual(self.send.call_count, 2)

    def test_tracked_edit_in_approved_worktree_waits_for_its_commit(self):
        path = self.make_tracked_file()
        self.git("merge", "--ff-only", "reviewed")
        self.approve_reviewed_worktree(earlier_gate_points_to_start=True)
        self.observe("Working")
        path.write_text("Follow-up edit.\n", encoding="utf-8")
        self.observe()
        self.assert_edit_waits_for_commit()

    def test_idle_guard_keeps_reviewer_for_new_edit_in_approved_worktree(self):
        path = self.make_tracked_file()
        self.git("merge", "--ff-only", "reviewed")
        self.approve_reviewed_worktree(earlier_gate_points_to_start=True)
        path.write_text("New work for review.\n", encoding="utf-8")
        self.assertTrue(self.reviewer_should_stay_open())

    def test_staged_only_edit_waits_for_its_commit(self):
        path = self.make_tracked_file()

        def stage_and_restore_working_copy(text):
            path.write_text(text, encoding="utf-8")
            self.git("add", path.name, cwd=self.reviewed)
            path.write_text("Committed content.\n", encoding="utf-8")

        stage_and_restore_working_copy("Reviewed staged content.\n")
        staged = self.git("diff", "--cached", "HEAD", cwd=self.reviewed)
        status = self.git("status", "--porcelain", cwd=self.reviewed)
        working_diff = self.git("diff", "HEAD", cwd=self.reviewed)
        self.approve_reviewed_worktree()
        self.observe("Working")
        stage_and_restore_working_copy("Different staged content.\n")
        self.assertNotEqual(self.git("diff", "--cached", "HEAD", cwd=self.reviewed), staged)
        self.assertEqual(self.git("status", "--porcelain", cwd=self.reviewed), status)
        self.assertEqual(self.git("diff", "HEAD", cwd=self.reviewed), working_diff)
        self.observe()
        self.assert_edit_waits_for_commit()

    def test_edit_to_existing_untracked_file_waits_for_its_commit(self):
        path = self.reviewed / "untracked.txt"
        path.write_text("Reviewed content.\n", encoding="utf-8")
        self.approve_reviewed_worktree()
        self.observe("Working")
        path.write_text("New untracked content.\n", encoding="utf-8")
        self.observe()
        self.assert_edit_waits_for_commit()

    def test_idle_guard_keeps_reviewer_after_edit_to_already_dirty_tree(self):
        path = self.make_tracked_file()
        path.write_text("Reviewed draft.\n", encoding="utf-8")
        self.approve_reviewed_worktree()
        path.write_text("New draft for review.\n", encoding="utf-8")
        self.assertTrue(self.reviewer_should_stay_open())

    # Round 2 worktree routing and partial Git read cases.
    def test_pending_commit_waits_for_landing_before_requesting_approval(self):
        previous_head = self.git("rev-parse", "HEAD", cwd=self.reviewed)
        self.observe("Working")
        hooks = self.root / "hooks"
        hooks.mkdir()
        gate = (
            f"import sys\nsys.path.insert(0, {str(Path(commit_gate.__file__).parent)!r})\n"
            f"import commit_gate\ncommit_gate._source_session = lambda *_: ('claude', {WORKER_THREAD!r})\n"
            f"code, _ = commit_gate.commit_msg(sys.argv[1], now={self.now + 0.1!r})\nsys.exit(code)\n"
        )
        hook = hooks / "commit-msg"
        hook.write_text(f'#!/bin/sh\n{shlex.quote(sys.executable)} -c {shlex.quote(gate)} "$1" || exit 2\n'
                        f"{HOLD_COMMIT_HOOK}\n")
        hook.chmod(0o755)
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   MOBILE_TMUX_CACHE=str(server.paths.CACHE), TETHER_COMMIT_GATE_LOG=str(self.gate_log))
        command = ["git", "-c", "user.name=B286 Test", "-c", "user.email=test@example.invalid",
                   "-c", "commit.gpgsign=false", "-c", f"core.hooksPath={hooks}",
                   "commit", "--allow-empty", "-qm", "Pending review commit"]
        folder = shlex.quote(str(self.reviewed))
        with held_commit(command, cwd=self.reviewed, env=env) as git:
            row = json.loads(self.gate_log.read_text().splitlines()[-1])
            self.assertEqual(row["git_pid"], git.pid)
            self.assertEqual(commit_gate.record_landed(row), "pending")
            self.observe()
            self.send.assert_not_called()

        current_head = self.git("rev-parse", "HEAD", cwd=self.reviewed)
        self.assertNotEqual(current_head, previous_head)
        self.assertIs(commit_gate.record_landed(row), True)
        self.observe()  # same completed turn, now with proof of the landing
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertIn(f"Commit under review: {current_head} in {folder}", self.send.call_args.args[1])
        self.deliver_approval(previous_head)
        self.send.assert_called_once()
        self.observe()
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertIn(f"Commit under review: {current_head} in {folder}", self.send.call_args.args[1])
        self.deliver_approval(current_head)
        approved = review_links.approved_commits()[self.worker['id']][self.reviewer['id']]
        self.assertEqual(approved['commit'], current_head)
        self.assertEqual(approved['folder'], str(self.reviewed))

    def test_unconfirmed_follow_up_retries_the_same_completion(self):
        folder = self.another_worktree()
        previous = self.approve_reviewed_worktree()
        self.observe("Working")
        self.record_gate_check(folder=str(folder))  # a legacy row cannot prove a landing
        for _ in range(review_links.VERIFY_TICKS):
            self.observe()
        self.assertEqual(self.send.call_count, 2)
        approved = review_links.approved_commits()[self.worker['id']][self.reviewer['id']]
        self.assertEqual(approved['commit'], previous)
        self.assertTrue(self.reviewer_should_stay_open())

        head = self.commit_in(folder, "A confirmed follow-up")
        for _ in range(2):
            self.observe()
        text = self.assert_follow_up_requested()
        self.assertIn(f"Commit under review: {head} in {shlex.quote(str(folder))}", text)

    def test_unconfirmed_request_needs_git_proof_before_retry_can_send(self):
        folder = self.root / 'worktree without reflog'
        self.git('init', '-q', '-b', 'main', str(folder))
        self.git('config', 'core.logAllRefUpdates', 'false', cwd=folder)
        self.git('commit', '--allow-empty', '-qm', 'Base without reflog', cwd=folder)
        self.record_gate_check(folder=str(folder))  # legacy attempt with no landing proof
        self.alert = Mock()

        for count in (1, 2):  # a new user turn without Git proof still cannot send a request
            self.worker_turn()
            self.now += review_links.SCOPE_WAIT
            self.observe()
            self.send.assert_not_called()
            self.assertFalse(self.reviewer_should_stay_open())  # the ordinary idle rules apply after the pause
            self.assertEqual(self.alert.call_count, count)

        self.observe('Working')
        self.commit_in(folder, 'Commit still has no reflog')
        self.observe()
        self.now += review_links.SCOPE_WAIT
        self.observe()
        self.send.assert_not_called()
        self.assertFalse(review_links.approved_commits())
        self.assertTrue(any(row.get('unreadable') for row in json.loads(self.store.read_text())))

        self.git('config', 'core.logAllRefUpdates', 'true', cwd=folder)
        self.observe('Working')
        head = self.commit_in(folder, 'Commit with landing evidence')
        self.observe()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        self.assertIn(f'Commit under review: {head} in {shlex.quote(str(folder))}', self.send.call_args.args[1])
        recovery = (
            'Review needs you',
            '“B286 test”: Tether could not verify the latest Git commit attempt. '
            'Enable the HEAD reflog in the worktree you want reviewed. '
            'Make sure the Tether commit gate reads the final commit message. '
            'Make a new commit there. Then answer in that tab, or let the agent end a turn that names the full hash '
            'of a clean commit, to retry the review.',
            self.worker['id'],
        )
        self.assertEqual([notice.args for notice in self.alert.call_args_list], [recovery] * 3)

    def test_named_clean_head_recovers_paused_review_in_real_candidate_worktree(self):
        self.record_gate_check(**self.gate_fields(self.reviewed), at=time.time())
        self.git('reflog', 'expire', '--expire=never', '--all', cwd=self.reviewed)
        pending = self.scope(self.worker)
        self.assertIsInstance(pending, review_links.ScopeUnconfirmed)
        self.assertEqual(pending.folder, str(self.reviewed))
        self.alert = Mock()
        self.worker_turn()
        self.now += review_links.SCOPE_WAIT
        self.observe()
        self.send.assert_not_called()
        self.alert.assert_called_once()

        head = self.git('rev-parse', 'HEAD', cwd=self.reviewed)
        self.worker_reply = f'Completed commit `{head}`.\n\nNeeds you: no'
        transcript = self.root / 'worker.jsonl'
        write_records(transcript, [claude('user', 'Report the clean commit'), claude_final(self.worker_reply),
                                   CLAUDE_DONE])
        self.worker['transcript'] = str(transcript)
        self.turn_reply = server.review_worker_reply
        self.next_turn_source = 'background'
        self.worker_turn()
        self.send.assert_called_once()
        self.alert.assert_called_once()
        cap = next(row for row in review_links._read() if review_links._is_cap(row))
        self.assertNotIn('scope_recovery', cap)
        self.assertEqual(self.saved_link()['review_git_dir'], self.gate_fields(self.reviewed)['git_dir'])
        self.assertEqual(self.saved_link()['review_repo'], review_scope.repo_identity(str(self.reviewed)))
        self.assertIn(f'Commit under review: {head} in {shlex.quote(str(self.reviewed))}.',
                      self.send.call_args.args[1])
        self.assertFalse(any(row.get('unreadable') for row in json.loads(self.store.read_text())))
        self.assertIsInstance(self.scope(self.worker), review_links.ScopeUnconfirmed)

    def test_request_with_missing_gate_history_alerts_then_retries_after_a_commit(self):
        rotated = self.gate_log.with_name(self.gate_log.name + '.1')
        rotated.write_text('{"at":950,"event":"rotated"}\n')
        self.gate_log.write_text('{"at":1000,"event":"rotated"}\n')
        # B553: the hold needs the ready hook, so that the new commit below writes a row and ends it.
        commit_gate.install_hook(str(self.start), gate=Path(commit_gate.__file__).resolve(), python=sys.executable)
        self.alert = Mock()

        self.worker_turn()
        self.send.assert_not_called()
        self.alert.assert_not_called()
        self.now += review_links.SCOPE_WAIT
        self.observe()
        self.send.assert_not_called()
        self.alert.assert_called_once_with(
            'Review needs you',
            '“B286 test”: Tether could not find the latest commit of that tab: the commit gate log no longer '
            'reaches back to when the agent started, or Tether could not read it. Make a new commit in the worktree '
            'you want reviewed. Then answer in that tab, or let the agent end a turn that names the full hash '
            'of a clean commit, to retry the review.',
            self.worker['id'],
        )

        self.observe('Working')
        head = self.commit_in(self.reviewed, 'Commit after log rotation')
        self.observe()
        self.send.assert_called_once()
        self.assertIn(f'Commit under review: {head} in {shlex.quote(str(self.reviewed))}', self.send.call_args.args[1])

    def test_bound_approval_uses_its_worktree_after_a_newer_unconfirmed_row(self):
        self.worker_turn()
        previous = self.git('rev-parse', 'HEAD', cwd=self.reviewed)
        self.assertIn(f'Commit under review: {previous}', self.send.call_args.args[1])
        self.record_gate_check(folder=str(self.another_worktree()))
        self.deliver_approval(previous)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args.args[0], self.worker)
        approved = review_links.approved_commits()[self.worker['id']][self.reviewer['id']]
        self.assertEqual(approved['commit'], previous)
        self.assertEqual(approved['folder'], str(self.reviewed))

    def test_unbound_approval_cannot_use_an_unconfirmed_gate_row(self):
        with patch.object(self, 'scope', return_value=None):
            self.worker_turn()
        self.send.assert_called_once()
        self.assertNotIn('Commit under review:', self.send.call_args.args[1])
        self.record_gate_check(folder=str(self.another_worktree()))
        self.verdict = 'APPROVED'
        self.observe()
        self.send.assert_called_once()
        self.assertFalse(review_links.approved_commits())

    def test_commit_request_names_worktree_with_untracked_edit(self):
        self.git("merge", "--ff-only", "reviewed")
        self.approve_reviewed_worktree(earlier_gate_points_to_start=True)
        self.observe("Working")
        path = self.reviewed / "notes.txt"
        path.write_text("New work in the approved worktree.\n", encoding="utf-8")
        self.observe()
        self.assertEqual(self.send.call_count, 2)  # B1267: the edit asks nothing
        self.commit_in(self.reviewed, "Commit other work")
        self.worker_turn()
        text = self.assert_follow_up_requested()
        expected_folder = shlex.quote(str(self.reviewed))
        self.assertIn(f"in {expected_folder}. An approval counts only for this commit: start it with `APPROVED ", text)
        self.assertIn("(the full hash). Untracked files", text)
        self.assertIn("not reviewed: notes.txt.", text)

    def test_new_commit_in_another_worktree_after_clean_approval_requests_review(self):
        folder = self.another_worktree()
        self.approve_reviewed_worktree()
        self.observe("Working")
        head = self.commit_in(folder, "Follow-up commit in another worktree")
        self.observe()
        self.observe()
        text = self.assert_follow_up_requested()
        self.assertIn(f"Commit under review: {head} in {shlex.quote(str(folder))}", text)

    def test_pending_and_stalled_review_in_another_worktree_keeps_reviewer(self):
        folder = self.another_worktree()
        self.approve_reviewed_worktree()
        self.worker_turn()
        self.assertEqual(self.send.call_count, 2)
        self.observe("Working")
        head = self.commit_in(folder, "Commit in another worktree")
        self.observe()
        text = self.assert_follow_up_requested()
        self.assertIn(f"Commit under review: {head} in {shlex.quote(str(folder))}", text)
        pending_keeps_reviewer = self.reviewer_should_stay_open()

        for _ in range(61):
            self.observe()
        rows = json.loads(self.store.read_text(encoding="utf-8"))
        link = next(row for row in rows if row.get("reviewer") == self.reviewer["id"])
        self.assertTrue(link.get("stalled"))
        stalled_keeps_reviewer = self.reviewer_should_stay_open()
        with self.subTest(phase="pending"):
            self.assertTrue(pending_keeps_reviewer)
        with self.subTest(phase="stalled"):
            self.assertTrue(stalled_keeps_reviewer)

    def test_fingerprint_read_recovers_and_dirty_edit_waits_for_its_commit(self):
        path = self.reviewed / "notes.txt"
        path.write_text("Reviewed draft.\n", encoding="utf-8")
        self.approve_reviewed_worktree()
        self.observe("Working")
        path.write_text("A changed untracked draft after approval.\n", encoding="utf-8")
        with patch.object(server.review_scope, "fingerprint", return_value=None):
            self.observe()
        self.observe()
        self.observe()
        self.assert_edit_waits_for_commit()

    def test_follow_up_commit_is_reviewed_after_one_missing_approval_fingerprint(self):
        self.worker_turn()
        approved_head = self.git("rev-parse", "HEAD", cwd=self.reviewed)
        review_scope = server.review_scope
        fingerprint = review_scope.fingerprint
        first_read = True

        def miss_first_read(folder):
            nonlocal first_read
            if first_read:
                first_read = False
                return None
            return fingerprint(folder)

        with patch.object(review_scope, "fingerprint", side_effect=miss_first_read):
            self.deliver_approval(approved_head)
        # A watcher that defers an incomplete verdict can retry the same reply.
        self.deliver_approval(approved_head)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args.args[0], self.worker)

        self.observe("Working")
        head = self.commit_in(self.reviewed, "Follow-up commit")
        for _ in range(review_links.VERIFY_TICKS + 1):
            self.observe()
        text = self.assert_follow_up_requested()
        self.assertIn(f"Commit under review: {head}", text)
        self.assertTrue(self.reviewer_should_stay_open())

    def test_follow_up_reads_git_status_again_after_one_failed_read(self):
        self.approve_reviewed_worktree()
        self.observe("Working")
        head = self.commit_in(self.reviewed, "Follow-up commit")
        review_scope = server.review_scope
        git = review_scope.git
        status_reads = 0

        def fail_first_status_read(folder, *args, **kwargs):
            nonlocal status_reads
            if args[:2] == ("status", "--porcelain=v2"):
                status_reads += 1
                if status_reads == 1:
                    return None
            return git(folder, *args, **kwargs)

        with patch.object(review_scope, "git", side_effect=fail_first_status_read):
            for _ in range(review_links.VERIFY_TICKS + 1):
                self.observe()
        self.assertGreater(status_reads, 1, "Retry must read Git status again")
        self.assertIn(f"Commit under review: {head}", self.assert_follow_up_requested())

    def approve_after_one_failed_read(self, owner, attribute):
        if self.git("status", "--porcelain", "--untracked-files=no", cwd=self.reviewed):
            self.resume_turn()  # B1267: only resume asks for a review of uncommitted work
        else:
            self.worker_turn()
        head = self.git("rev-parse", "HEAD", cwd=self.reviewed)
        read = getattr(owner, attribute)
        first_read = True

        def fail_first_read(*args, **kwargs):
            nonlocal first_read
            if first_read:
                first_read = False
                return None
            return read(*args, **kwargs)

        with patch.object(owner, attribute, side_effect=fail_first_read):
            self.deliver_approval(head)
        # Allow the watcher to defer the verdict until the read recovers.
        self.deliver_approval(head)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args.args[0], self.worker)
        return head

    def test_follow_up_commit_is_reviewed_after_one_failed_approval_scope_read(self):
        self.approve_after_one_failed_read(self, "scope")
        self.observe("Working")
        head = self.commit_in(self.reviewed, "Follow-up commit")
        for _ in range(review_links.VERIFY_TICKS + 1):
            self.observe()
        self.assertIn(f"Commit under review: {head}", self.assert_follow_up_requested())

    def test_dirty_to_clean_follow_up_is_reviewed_without_saved_fingerprint(self):
        draft = self.make_tracked_file()
        draft.write_text("Reviewed uncommitted draft.\n", encoding="utf-8")
        head = self.approve_after_one_failed_read(server.review_scope, "fingerprint")
        self.observe("Working")
        draft.write_text("Committed content.\n", encoding="utf-8")
        for _ in range(review_links.VERIFY_TICKS + 1):
            self.observe()
        self.assertIn(f"Commit under review: {head}", self.assert_follow_up_requested())

    def named_approval_without_bound_request(self):
        row = server.review_gate_records()[0]["claude", WORKER_THREAD][0]
        self.assertEqual(row["folder"], str(self.reviewed))
        self.assertIsNotNone(row["git_dir"])
        with self.unreadable_git_dir(self.reviewed):
            self.worker_turn()
        self.send.assert_called_once()
        self.assertNotIn("Commit under review:", self.send.call_args.args[1])
        self.assertNotIn("review_commit", self.saved_link())
        return self.git("rev-parse", "HEAD", cwd=self.reviewed), row["git_dir"]

    def test_named_approval_reads_verdict_scope_with_gate_identity(self):
        head, identity = self.named_approval_without_bound_request()
        with patch.object(self, "scope", wraps=self.scope) as scope:
            self.deliver_approval(head)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args.args[0], self.worker)
        state = self.saved_link()["approved_state"]
        self.assertEqual(state["commit"], head)
        self.assertEqual(state["folder"], str(self.reviewed))
        self.assertEqual(state["git_dir"], identity)
        self.assertIs(state["dirty"], False)
        scope.assert_called_once_with(dict(self.worker, review_folder=str(self.reviewed), review_git_dir=identity))

    def assert_stale_named_approval(self, head, *, unreadable):
        link = self.saved_link()
        with self.subTest(effect="no approval sent to the worker"):
            self.send.assert_called_once()
        with self.subTest(effect="stale commit and reason"):
            self.assertEqual(link.get("stale_commit"), head)
            self.assertIs(link.get("stale_unreadable"), unreadable)
        for field in ("approved_state", "follow_up_folder", "follow_up_git_dir", "verify_ticks"):
            with self.subTest(field=field):
                self.assertNotIn(field, link)

    def assert_stale_named_approval_requests_review(self, head, folder):
        for _ in range(review_links.VERIFY_TICKS + 1):
            self.observe()
        requests = [call.args[1] for call in self.send.call_args_list if call.args[0] == self.reviewer]
        self.assertEqual(len(requests), 2, "The reviewer did not get a new request")
        self.assertIn(f"Commit under review: {head} in {shlex.quote(str(folder))}", requests[-1])
        return requests[-1]

    def test_named_approval_rejects_nested_folder_with_outer_gate_identity(self):
        self.named_approval_without_bound_request()
        outer, nested, outer_key = self.nested_gate_row("above-top")
        self.git("config", "core.worktree", str(nested / "subdir"), cwd=nested)
        self.worker["cwd"] = str(nested)
        head = self.git("rev-parse", "HEAD", cwd=nested)
        with self.failed_row_head_read(outer, simulate=True):
            folder, identity = self.folder(self.worker)
            self.assertEqual(folder, str(nested))
            self.assertEqual(commit_gate.git_dir_key(identity), outer_key)
        with self.failed_row_head_read(outer, simulate=True):
            self.deliver_approval(head)
        self.assert_stale_named_approval(head, unreadable=False)

        self.observe("Working")
        next_head = self.commit_in(nested, "Follow-up nested commit")
        # The next scope must also work when the gate log has rotated since the commit.
        self.gate_log.replace(self.gate_log.with_suffix(".log.1"))
        self.gate_log.touch()
        self.assert_stale_named_approval_requests_review(next_head, nested)

    def test_named_approval_keeps_reviewer_for_edit_after_identity_times_out(self):
        path = self.make_tracked_file()
        head, _ = self.named_approval_without_bound_request()
        with self.unreadable_git_dir(self.reviewed):
            for tick in range(1, review_links.VERIFY_TICKS + 1):
                self.deliver_approval(head)
                if tick < review_links.VERIFY_TICKS:
                    with self.subTest(tick=tick):
                        link = self.saved_link()
                        self.assertNotIn("stale_commit", link)
                        self.assertEqual(link.get("verify_ticks"), tick)
        self.assert_stale_named_approval(head, unreadable=True)
        self.observe("Working")
        path.write_text("Follow-up edit.\n", encoding="utf-8")
        with self.subTest(effect="request after tracked edit"):
            self.assert_stale_named_approval_requests_review(head, self.reviewed)
        self.assertTrue(self.reviewer_should_stay_open())

    def test_named_approval_recovers_identity_and_tracked_edit_waits_for_its_commit(self):
        path = self.make_tracked_file()
        head, identity = self.named_approval_without_bound_request()
        with self.unreadable_git_dir(self.reviewed):
            self.deliver_approval(head)
        with self.subTest(effect="pending approval"):
            self.send.assert_called_once()
            self.assertEqual(self.saved_link().get("verify_ticks"), 1)
        self.deliver_approval(head)
        link = self.saved_link()
        with self.subTest(effect="approval delivered once after recovery"):
            self.assertEqual([call.args[0] for call in self.send.call_args_list], [self.reviewer, self.worker])
            self.assertIn(f"APPROVED {head}", self.send.call_args.args[1])
            self.assertNotIn("verify_ticks", link)
        with self.subTest(effect="full verdict baseline"):
            state = link.get("approved_state", {})
            self.assertEqual(state.get("commit"), head)
            self.assertIs(type(state.get("dirty")), bool)
            self.assertIsInstance(state.get("mark"), str)
            self.assertEqual(state.get("git_dir"), identity)

        self.observe("Working")
        path.write_text("Follow-up edit.\n", encoding="utf-8")
        for _ in range(review_links.VERIFY_TICKS + 1):
            self.observe()
        self.assert_edit_waits_for_commit()

    def test_named_approval_rejects_replacement_at_same_commit_on_first_tick(self):
        head, identity = self.named_approval_without_bound_request()
        locate = self.folder
        selected = []

        def locate_then_replace(entry):
            location = locate(entry)
            selected.append(location)
            self.replace_reviewed_worktree(same_commit=True)
            return location

        with patch.object(self, "folder", side_effect=locate_then_replace):
            self.deliver_approval(head)
        self.assertEqual(selected, [(str(self.reviewed), identity)])
        self.assertNotEqual(commit_gate.live_git_dir_key(str(self.reviewed)), commit_gate.git_dir_key(identity))
        self.assert_stale_named_approval(head, unreadable=False)

        self.observe("Working")
        next_head = self.commit_in(self.reviewed, "Follow-up replacement commit")
        self.assert_stale_named_approval_requests_review(next_head, self.reviewed)

    def test_named_approval_retries_unreadable_verdict_scope_then_goes_stale(self):
        head, _ = self.named_approval_without_bound_request()
        # The location read succeeds, but a later scope read can still fail.
        with patch.object(self, "scope", return_value=None):
            self.deliver_approval(head)
            with self.subTest(effect="first tick waits for Git"):
                self.assertEqual(self.saved_link().get("verify_ticks"), 1)
            for _ in range(review_links.VERIFY_TICKS - 1):
                self.deliver_approval(head)
        self.assert_stale_named_approval(head, unreadable=True)
        request = self.assert_stale_named_approval_requests_review(head, self.reviewed)
        self.assertIn("Tether could not read the tab's commit", request)

    def assert_approval_waits_for_missing_location(self, head, tick):
        self.assertEqual(self.commit(self.worker), head)
        self.send.reset_mock()
        with (patch.object(self, "folder", return_value=None),
              patch.object(self, "commit", wraps=self.commit) as commit,
              patch.object(self, "scope", return_value=None)):
            for attempt in range(1, review_links.VERIFY_TICKS):
                tick()
                with self.subTest(attempt=attempt):
                    self.send.assert_not_called()
                    link = self.saved_link()
                    self.assertEqual(link.get("verify_ticks"), attempt)
                    self.assertNotIn("stale_commit", link)
                    self.assertNotIn("approved_commit", link)
                    self.assertNotIn("approved_state", link)
            tick()

        self.send.assert_not_called()
        commit.assert_not_called()
        link = self.saved_link()
        self.assertEqual(link.get("stale_commit"), head)
        self.assertIs(link.get("stale_unreadable"), True)
        for field in ("approved_commit", "approved_state", "verify_ticks"):
            self.assertNotIn(field, link)

    def test_named_approval_retries_when_location_is_missing_but_head_is_readable(self):
        head, _ = self.named_approval_without_bound_request()
        self.assert_approval_waits_for_missing_location(head, lambda: self.deliver_approval(head))

    def test_legacy_bound_approval_retries_when_location_is_missing_but_head_is_readable(self):
        self.worker_turn()
        rows = review_links._read()
        request = next(row for row in rows if row.get("reviewer") == self.reviewer["id"])
        request.pop("review_folder")
        request.pop("review_git_dir")
        review_links._write(rows)
        head = request["review_commit"]
        self.assert_approval_waits_for_missing_location(head, lambda: self.deliver_approval(head))

    def test_stalled_latest_named_approval_retries_when_location_is_missing(self):
        head, _ = self.named_approval_without_bound_request()
        reply = f"APPROVED {head}"
        request_id = self.stall_current_request(reply)
        self.latest_reviewer_reply = reply
        review_links.resume_stalled("%13", "%12", request_id, "latest", last_reply=lambda _: reply,
                                    reviewer_entry=self.reviewer, conversations=(WORKER_THREAD, THREAD))
        self.assert_approval_waits_for_missing_location(head, self.observe)

    def test_bound_approval_keeps_the_saved_identity_in_each_git_lookup(self):
        self.worker_turn()
        request = self.saved_link()
        entry = dict(self.worker, review_folder=str(self.reviewed))
        bound_entry = dict(entry, review_git_dir=request["review_git_dir"])
        with (patch.object(self, "folder", wraps=self.folder) as folder,
              patch.object(self, "commit", wraps=self.commit) as commit,
              patch.object(self, "scope", wraps=self.scope) as scope):
            self.deliver_approval(request["review_commit"])
        folder.assert_called_once_with(bound_entry)
        self.assertEqual([call.args for call in commit.call_args_list], [(bound_entry,), (bound_entry,)])
        self.assertEqual([call.args for call in scope.call_args_list], [(bound_entry,), (bound_entry,)])
        self.assertEqual(self.saved_link()["approved_commit"], request["review_commit"])

    def test_bound_approval_without_saved_folder_uses_the_fresh_location_identity(self):
        self.worker_turn()
        rows = review_links._read()
        request = next(row for row in rows if row.get("reviewer") == self.reviewer["id"])
        request.pop("review_folder")
        request.pop("review_git_dir")
        review_links._write(rows)
        entry = dict(self.worker, review_folder=str(self.reviewed), review_git_dir=request["request_scope"]["git_dir"])
        with (patch.object(self, "commit", wraps=self.commit) as commit,
              patch.object(self, "scope", wraps=self.scope) as scope):
            self.deliver_approval(request["review_commit"])
        self.assertEqual([call.args for call in commit.call_args_list], [(entry,), (entry,)])
        self.assertEqual([call.args for call in scope.call_args_list], [(entry,), (entry,)])
        self.assertEqual(self.saved_link()["approved_commit"], request["review_commit"])

    def test_named_approval_of_unbound_request_can_review_a_follow_up_commit(self):
        self.worker["cwd"] = str(self.reviewed)
        self.gate_log.write_text("", encoding="utf-8")
        approved_head = self.git("rev-parse", "HEAD", cwd=self.reviewed)
        self.assertEqual(self.commit(self.worker), approved_head)

        with patch.object(self, "scope", return_value=None):
            self.worker_turn()
            self.assertEqual(self.send.call_count, 1)
            self.assertNotIn("Commit under review:", self.send.call_args.args[1])
            self.deliver_approval(approved_head)
        # The watcher can defer approval until it can read the full scope.
        self.deliver_approval(approved_head)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args.args[0], self.worker)

        self.observe("Working")
        self.git("commit", "-qm", "Follow-up commit", "--allow-empty", cwd=self.reviewed)
        new_head = self.git("rev-parse", "HEAD", cwd=self.reviewed)
        for _ in range(review_links.VERIFY_TICKS + 1):
            self.observe()
        folder = shlex.quote(str(self.reviewed))
        self.assertIn(f"Commit under review: {new_head} in {folder}", self.assert_follow_up_requested())

    def approve_named_without_scope(self):
        head = self.git("rev-parse", "HEAD", cwd=self.reviewed)
        self.assertEqual(self.commit(self.worker), head)
        with patch.object(self, "scope", return_value=None):
            self.worker_turn()
            self.assertEqual(self.send.call_count, 1)
            self.assertNotIn("Commit under review:", self.send.call_args.args[1])
            self.deliver_approval(head)
        # The watcher can retry an approval after it recovers the scope.
        self.deliver_approval(head)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args.args[0], self.worker)
        return head

    def test_unchanged_push_after_named_approval_of_unbound_request_skips_review(self):
        self.worker["cwd"] = str(self.reviewed)
        self.gate_log.write_text("", encoding="utf-8")
        remote = self.root / "local-remote.git"
        self.git("init", "-q", "--bare", str(remote), cwd=self.root)
        self.git("remote", "add", "local-test", str(remote), cwd=self.reviewed)
        head = self.approve_named_without_scope()
        before = server.review_scope.fingerprint(self.reviewed)
        self.observe("Working")
        self.git("push", "-q", "local-test", "HEAD:refs/heads/main", cwd=self.reviewed)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.reviewed), head)
        self.assertEqual(server.review_scope.fingerprint(self.reviewed), before)
        for _ in range(review_links.VERIFY_TICKS + 1):
            self.observe()
        self.assertEqual(self.send.call_count, 2)

    def test_named_approval_keeps_the_worktree_used_to_verify_its_hash(self):
        self.approve_named_without_scope()
        self.observe("Working")
        # This commit uses Git directly and leaves the older gate record in place.
        self.git("commit", "-qm", "Follow-up work", "--allow-empty", cwd=self.reviewed)
        head = self.git("rev-parse", "HEAD", cwd=self.reviewed)
        self.assertEqual(self.commit(self.worker), head)
        for _ in range(review_links.VERIFY_TICKS + 1):
            self.observe()
        self.assertIn(f"Commit under review: {head} in {shlex.quote(str(self.reviewed))}",
                      self.assert_follow_up_requested())

    def test_named_approval_reviews_commit_in_verified_worktree_after_gate_log_rotates(self):
        # Both worktrees start at the approved commit. The gate record identifies the reviewed one.
        self.git("merge", "--ff-only", "reviewed")
        self.assertEqual(server.review_folder(self.worker), str(self.reviewed))
        self.approve_named_without_scope()

        self.observe("Working")
        head = self.commit_in(self.reviewed, "Follow-up commit in the verified worktree")
        # The previous log started before the verdict and still contains the follow-up commit.
        rotated = self.gate_log.with_suffix(".log.1")
        rotated.write_bytes(b'{"at":900,"event":"rotated"}\n' + self.gate_log.read_bytes())
        self.gate_log.write_text(json.dumps({'at': self.now + 1, 'event': 'rotated'}) + '\n')
        for _ in range(review_links.VERIFY_TICKS + 1):
            self.observe()
        folder = shlex.quote(str(self.reviewed))
        self.assertIn(f"Commit under review: {head} in {folder}", self.assert_follow_up_requested())

    def test_rejected_gate_check_preserves_review_of_worktree_with_edit(self):
        path = self.make_tracked_file()
        alternate = self.another_worktree()
        head = self.approve_reviewed_worktree()
        self.observe("Working")
        self.record_gate_check(**self.gate_fields(alternate), verdict="block")
        path.write_text("Actual follow-up edit in the reviewed worktree.\n", encoding="utf-8")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=alternate), head)
        self.assertEqual(self.git("status", "--porcelain", cwd=alternate), "")
        self.observe()
        # B1267: the edit asks nothing. The blocked check in the other worktree does not hide it from the reviewer.
        self.assert_edit_waits_for_commit(self.reviewed)

    def test_idle_close_skips_the_checklist_subprocess(self):
        from test_helper_close import MockPanes

        self.git("update-ref", "refs/remotes/origin/main", "HEAD", cwd=self.reviewed)
        self.approve_reviewed_worktree()
        self.worker_turn()
        self.assertEqual(self.send.call_count, 2)

        self.enterContext(patch.object(undo, "capture_safe", return_value=None))
        self.enterContext(patch.object(helper_close.auto_resume, "forget_pane"))
        self.enterContext(patch.object(helper_close.groups, "closing", return_value=nullcontext()))
        panes = MockPanes(self.worker, self.reviewer)
        entries = [self.worker, self.reviewer]
        lock = threading.Lock()
        checker = str(server.review_scope.CHECKER)
        launches = []
        popen = subprocess.Popen

        def idle(entry):
            return {"state": "Idle"}

        def record_launch(args, *positional, **kwargs):
            if len(args) > 1 and str(args[1]) == checker:
                phase = "under the send lock" if lock.locked() else "before the send lock"
                launches.append(phase)
            return popen(args, *positional, **kwargs)

        closer = server.HELPER_CLOSER
        with patch.multiple(closer, now=lambda: self.now, active={}, since={}, last_sweep=float("-inf")):
            closer.observe(entries, idle, panes, lock=lock, fresh=idle, log=lambda text: None)
            self.now += helper_close.IDLE + 1
            with patch.object(subprocess, "Popen", side_effect=record_launch):
                closer.observe(entries, idle, panes, lock=lock, fresh=idle, log=lambda text: None)

        self.assertEqual(panes.closed, [self.reviewer["id"]])
        self.assertEqual(launches, [], "Idle close must skip the checklist subprocess")



class ApprovalTurnTimingFixture(ApprovalTurnFixture):
    HEAD = "a" * 40
    NEXT = "b" * 40

    def setUp(self):
        super().setUp()
        self.live = {
            "commit": self.HEAD, "dirty": False, "mark": "original work",
            "folder": str(self.root / "reviewed worktree"),
        }
        identity = dict(path=self.live["folder"] + "/.git", dev=1, ino=2)
        self.live["git_dir"] = identity
        self.enterContext(patch.object(commit_gate, "live_git_dir_key",
                                       return_value=commit_gate.git_dir_key(identity)))
        self.scope = lambda entry: dict(self.live)
        self.commit = lambda entry: self.live["commit"]
        self.work_mark = lambda entry: self.live["mark"]

    def approve_current_work(self):
        if self.live.get("dirty"):
            self.resume_turn()  # B1267: only resume asks for a review of uncommitted work
        else:
            self.worker_turn()
        self.deliver_approval(self.HEAD)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args.args[0], self.worker)

class ApprovalTurnTimingTests(ApprovalTurnTimingFixture):
    def resume_held_commit(self, *, finish_only=False):
        self.approve_current_work()
        self.assertTrue(review_links.hold(self.worker['id'], self.reviewer['id']))
        self.observe("Working")
        self.live.update(commit=self.NEXT, mark="new work")
        self.observe()
        if finish_only:
            source, _, finished_at = self.turn_source
            self.turn_source = source, None, finished_at
        self.assertTrue(review_links.resume(self.worker['id'], self.reviewer['id']))

    def assert_held_commit_is_reviewed_after_scope_recovers(self, failed_scope, *, finish_only=False):
        self.resume_held_commit(finish_only=finish_only)
        read = self.scope
        failures = [failed_scope] * review_links.VERIFY_TICKS
        self.scope = lambda entry: failures.pop() if failures else read(entry)

        for _ in range(8):
            self.observe()

        self.assertEqual(failures, [])
        self.assertIn(f"Commit under review: {self.NEXT}", self.assert_follow_up_requested())
        self.assertEqual(review_links.paused(), {})

    def test_held_commit_gets_review_after_git_scope_recovers(self):
        self.assert_held_commit_is_reviewed_after_scope_recovers(None)

    def test_held_commit_with_only_a_finish_time_gets_review_after_git_status_recovers(self):
        unreadable_status = {**self.live, "commit": self.NEXT, "dirty": None}
        self.assert_held_commit_is_reviewed_after_scope_recovers(unreadable_status, finish_only=True)

    def test_resume_alerts_once_if_git_scope_stays_unreadable(self):
        self.resume_held_commit()
        read = self.scope
        self.scope = Mock(return_value=None)
        self.alert = Mock()

        for _ in range(10):
            self.observe()

        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(review_links.paused(), {self.worker['id']: [self.reviewer['id']]})
        self.alert.assert_called_once()
        self.assertIn("cannot read the commit", self.alert.call_args.args[1])

        self.scope = read
        self.observe()
        self.assertEqual(self.send.call_count, 2)
        self.worker_turn()  # Mak's next turn retries the now-readable scope.
        self.assertIn(f"Commit under review: {self.NEXT}", self.assert_follow_up_requested())

    def test_late_short_commit_with_same_reply_requests_review(self):
        self.approve_current_work()
        for _ in range(6):
            self.observe()
        self.live["commit"] = self.NEXT
        self.turn_source = ("review-feedback", self.now + 1, self.now + 2)
        self.observe()
        self.observe()
        text = self.assert_follow_up_requested()
        self.assertIn(f"Commit under review: {self.NEXT}", text)

    def test_dirty_edit_after_missing_mark_waits_for_its_commit(self):
        self.live["dirty"] = True
        self.approve_current_work()
        self.observe("Working")
        self.live["mark"] = "new work with the same HEAD and status"
        first_read = True

        def scope(entry):
            nonlocal first_read
            snapshot = dict(self.live)
            if first_read:
                first_read = False
                snapshot["mark"] = None
            return snapshot

        self.scope = scope
        self.observe()
        self.observe()
        self.observe()
        # B1267: the edit asks nothing until the worker commits it. B1281: one notice tells the worker.
        self.assertEqual((len(self.sends_without_notices()), self.send.call_count), (2, 3))
        self.live.update(commit=self.NEXT, dirty=False, mark="committed")
        self.worker_turn()
        self.assertIn(f"Commit under review: {self.NEXT}", self.assert_follow_up_requested())

    def test_approval_is_withheld_when_pre_send_scope_sees_new_head(self):
        self.worker_turn()

        def read_commit(entry):
            old_head = self.live["commit"]
            self.live["commit"] = self.NEXT
            return old_head

        self.commit = read_commit
        self.deliver_approval(self.HEAD)
        approvals = [
            call.args[1] for call in self.send.call_args_list
            if call.args[0] == self.worker and "Approved by the reviewer tab" in call.args[1]
        ]
        self.assertEqual(approvals, [])

    def test_late_push_skips_review_after_an_earlier_background_turn_finishes(self):
        self.approve_current_work()
        sent_at = self.now
        self.turn_source = ("background", sent_at - 1, sent_at + 1)
        self.observe()
        self.worker_turn()
        self.assertEqual(self.send.call_count, 2)

    def test_unchanged_approval_turn_with_only_a_finish_time_allows_idle_close(self):
        self.approve_current_work()
        approval = self.send.call_args.args[1]
        self.observe("Working")
        finish_time = datetime.fromtimestamp(self.now + 1, timezone.utc).isoformat()
        transcript = self.root / "worker.jsonl"
        records = (
            {"type": "user", "message": {"content": approval}},
            {"type": "assistant", "timestamp": finish_time, "message": {
                "content": [{"type": "text", "text": "Pushed."}],
            }},
        )
        transcript.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
        self.worker["transcript"] = str(transcript)
        self.turn_started_at = None  # Use the transcript here instead of the fixture's clock.
        self.turn_source = server.review_turn_source(self.worker)
        self.observe()
        self.assertEqual(self.send.call_count, 2)

        self.now += helper_close.IDLE
        self.observe()
        self.assertFalse(self.reviewer_should_stay_open(),
                         f"The completed approval turn {self.turn_source!r} should allow idle close")

    def test_clipped_untimed_approval_turn_without_a_marker_allows_idle_close(self):
        self.approve_current_work()
        approval = self.send.call_args.args[1]
        rows = json.loads(self.store.read_text())
        next(row for row in rows if row.get("cap")).pop("feedback_turn")
        self.store.write_text(json.dumps(rows))
        self.observe("Working")
        transcript = self.root / "worker.jsonl"
        write_records(transcript, [
            claude("user", approval), claude("assistant", "x" * CLIPPED_REVIEW_OUTPUT), claude("assistant", "Pushed."),
        ])
        self.worker["transcript"] = str(transcript)
        self.turn_started_at = None  # Use the transcript here instead of the fixture's clock.
        self.turn_source = server.review_turn_source(self.worker)
        self.assertEqual(self.turn_source, ("unknown", None, None))
        self.observe()
        self.assertEqual(self.send.call_count, 2)
        self.assertFalse(self.reviewer_should_stay_open())

    def assert_late_push_skips_review_after_earlier_untimed_prompt(self, prompt):
        self.worker_turn()
        transcript = self.root / "worker.jsonl"
        self.worker["transcript"] = str(transcript)
        earlier_prompt = {
            "type": "attachment",
            "attachment": {"type": "queued_command", "prompt": prompt},
        }
        transcript.write_text(json.dumps(earlier_prompt) + "\n", encoding="utf-8")
        self.deliver_approval(self.HEAD)
        self.assertEqual(self.send.call_count, 2)

        finished = {
            "type": "assistant",
            "timestamp": datetime.fromtimestamp(self.now + 1, timezone.utc).isoformat(),
            "message": {"content": [{"type": "text", "text": "Status checked."}]},
        }
        with transcript.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(finished) + "\n")
        self.turn_source = server.review_turn_source(self.worker)
        self.observe()
        self.worker_turn()  # The approval starts now and sends an unchanged push.
        self.assertEqual(self.send.call_count, 2)

    def test_earlier_untimed_user_prompt_preserves_approval_for_late_push(self):
        self.assert_late_push_skips_review_after_earlier_untimed_prompt("Check the status without editing files.")

    def test_earlier_untimed_review_feedback_preserves_approval_for_late_push(self):
        prompt = ("[Tether review] Feedback from the reviewer tab (%21):\n\nCheck the status.\n\n"
                  "Fix what it raises, then stop and wait.")
        self.assert_late_push_skips_review_after_earlier_untimed_prompt(prompt)

    def test_late_push_skips_review_after_an_unrelated_review_notice(self):
        self.approve_current_work()
        sent_at = self.now
        self.turn_source = ("review-notice", sent_at + 1, sent_at + 2)
        self.observe()
        self.worker_turn()
        self.assertEqual(self.send.call_count, 2)

    def test_known_clean_baseline_without_saved_mark_reviews_the_follow_up_commit(self):
        self.live["mark"] = None
        self.approve_current_work()
        self.live.update(dirty=True, mark="first readable mark")
        self.worker_turn()
        self.assertEqual(self.send.call_count, 2)  # B1267: the edit asks nothing until the worker commits it
        self.live.update(commit=self.NEXT, dirty=False, mark="committed")
        self.worker_turn()
        self.assertIn(f"Commit under review: {self.NEXT}", self.assert_follow_up_requested())

    def test_change_during_an_unrelated_review_notice_requests_review(self):
        self.approve_current_work()
        sent_at = self.now
        self.live["commit"] = self.NEXT
        self.turn_source = ("review-notice", sent_at + 1, sent_at + 2)
        self.observe()
        self.assertIn(f"Commit under review: {self.NEXT}", self.assert_follow_up_requested())

    def test_first_idle_checks_change_when_approval_was_queued_during_work(self):
        self.live["commit"] = None
        self.worker_turn()
        self.observe("Working")
        self.verdict = "APPROVED"
        self.observe("Working")
        self.assertEqual(self.send.call_args.args[0], self.worker)

        self.live.update(commit=self.HEAD, dirty=False, mark="new commit")  # B1267: a done turn needs a clean commit
        self.observe()
        self.assertIn(f"Commit under review: {self.HEAD}", self.assert_follow_up_requested())

    def test_earlier_feedback_keeps_approval_until_a_later_user_turn_finishes(self):
        self.approve_current_work()
        sent_at = self.now
        self.scope = Mock(wraps=self.scope)
        self.turn_source = ("review-feedback", sent_at - 1, sent_at + 1)
        self.observe()
        self.observe()
        self.scope.assert_called_once()
        self.assertTrue(self.reviewer_should_stay_open())

        self.turn_source = ("user", sent_at + 2, sent_at + 3)
        self.observe()
        self.assertEqual(self.scope.call_count, 2)
        self.assertFalse(self.reviewer_should_stay_open())
        self.assertEqual(self.send.call_count, 2)


class CapAlertGrantTextTests(unittest.TestCase):
    """B627: the alert offers Allow 2 more rounds only for a pause that grant() accepts."""

    def cap(self, **extra):
        return {'name': 'Worker', 'counts': {'%2': {'rounds': 3}}, **extra}

    def test_round_cap_alert_offers_the_grant(self):
        for preview in (None, 'A lock is missing.'):
            with self.subTest(preview=preview):
                title, body = review_links._cap_alert(self.cap(), preview, 3)
                self.assertIn('Tap Allow 2 more rounds', body)

    def test_unreadable_or_upgrade_pause_does_not_offer_the_grant(self):
        for extra in ({'unreadable': True}, {'paused': review_links.UPGRADE_PAUSE}):
            for preview in (None, 'A lock is missing.'):
                with self.subTest(extra=extra, preview=preview):
                    alert = review_links._cap_alert(self.cap(**extra), preview, 3)
                    self.assertIsNotNone(alert)
                    self.assertNotIn('Allow 2 more rounds', alert[1])
                    self.assertIn('restart reviews', alert[1])

    def test_alert_offers_the_grant_only_when_grant_accepts_it(self):
        # B629: one reviewer's unverified approvals block grant() even when another reviewer's findings hit the cap.
        auto_cap = {'auto_until': 5, 'auto_rounds': 5, 'mak_grants': 1, 'limit': 5, 'grant_rounds': 3}
        caps = {
            'round cap': self.cap(),
            'paused automatic review': self.cap(**auto_cap),
            'final round approved': self.cap(paused=False, **auto_cap),
            'stale approvals': self.cap(counts={'%2': {'stale_rounds': 3}}),
            'stale beside findings': self.cap(counts={'%2': {'rounds': 3}, '%3': {'stale_rounds': 3}}),
            'unreadable': self.cap(unreadable=True),
            'upgrade': self.cap(paused=review_links.UPGRADE_PAUSE),
        }
        for label, cap in caps.items():
            cap.update(worker='%9', worker_thread='thread', paused=cap.get('paused', True))
            try:
                review_links._grant_state(cap)
                accepted = True
            except ValueError:
                accepted = False
            for preview in (None, 'A lock is missing.'):
                with self.subTest(cap=label, preview=preview):
                    alert = review_links._cap_alert(cap, preview, 3)
                    self.assertIsNotNone(alert)
                    self.assertEqual('Allow 2 more rounds' in alert[1], accepted)
                    self.assertIn('restart reviews', alert[1])


class WorkerReviewsTests(unittest.TestCase):
    def test_worker_reviews_returns_read_only_snapshots_filtered_by_threads(self):
        rows = [
            {
                'cap': True,
                'worker': '%10',
                'worker_thread': 'w-thread',
                'paused': True,
                'escalate': 'stuck',
                'counts': {'%11:r-thread': {'rounds': 2, 'empty_rounds': 1}},
            },
            {
                'worker': '%10',
                'worker_thread': 'w-thread',
                'reviewer': '%11',
                'reviewer_thread': 'r-thread',
                'agent': 'codex',
                'name': 'rev-codex',
                'held': False,
                'awaiting': True,
                'stalled': 'abcd1234',
                'stalled_preview': 'no reply',
                'approved_commit': 'a' * 40,
                'approved_at': 123.5,
                'review_commit': 'b' * 40,
                'delivery_error': {'pane': '%11', 'message': 'busy'},
            },
            {
                'worker': '%10',
                'worker_thread': 'old-thread',
                'reviewer': '%12',
                'reviewer_thread': 'other-thread',
                'agent': 'claude',
                'name': 'stale-link',
            },
        ]
        with patch.object(review_links, '_read', return_value=rows):
            all_links = review_links.worker_reviews()
            self.assertEqual(len(all_links['%10']), 2)
            filtered = review_links.worker_reviews({'%10': 'w-thread', '%11': 'r-thread', '%12': 'other-thread'})
        self.assertEqual(list(filtered.keys()), ['%10'])
        self.assertEqual(len(filtered['%10']), 1)
        snap = filtered['%10'][0]
        self.assertEqual(snap['worker'], '%10')
        self.assertEqual(snap['reviewer'], '%11')
        self.assertEqual(snap['agent'], 'codex')
        self.assertEqual(snap['name'], 'rev-codex')
        self.assertTrue(snap['paused'])
        self.assertFalse(snap['held'])
        self.assertTrue(snap['awaiting'])
        self.assertEqual(snap['stalled'], 'abcd1234')
        self.assertEqual(snap['stalled_preview'], 'no reply')
        self.assertEqual(snap['approved_commit'], 'a' * 40)
        self.assertEqual(snap['approved_at'], 123.5)
        self.assertEqual(snap['review_commit'], 'b' * 40)
        self.assertEqual(snap['rounds'], 2)
        self.assertEqual(snap['rounds_failed'], 2)
        self.assertEqual(snap['empty_rounds'], 1)
        self.assertEqual(snap['round_limit'], review_links.MAX_ROUNDS)
        self.assertTrue(snap['escalated'])
        self.assertEqual(snap['delivery_error'], 'busy')
        self.assertIsNone(snap['pause_reason'])

    def test_worker_reviews_checks_worker_thread_when_reviewer_closed(self):
        rows = [
            {
                'worker': '%10',
                'worker_thread': 'w-thread',
                'reviewer': '%99',
                'reviewer_thread': 'closed-thread',
                'agent': 'codex',
                'name': 'closed-matching',
            },
            {
                'worker': '%10',
                'worker_thread': 'stale-w-thread',
                'reviewer': '%98',
                'reviewer_thread': 'closed-thread-2',
                'agent': 'claude',
                'name': 'closed-stale',
            },
            {
                'worker': '%10',
                'worker_thread': None,
                'reviewer': '%97',
                'reviewer_thread': 'closed-thread-3',
                'agent': 'antigravity',
                'name': 'closed-unbound',
            },
        ]
        with patch.object(review_links, '_read', return_value=rows):
            filtered = review_links.worker_reviews({'%10': 'w-thread'})
        names = [item['name'] for item in filtered['%10']]
        self.assertEqual(names, ['closed-matching', 'closed-unbound'])

    def test_worker_reviews_round_limit_and_pause_reason(self):
        rows = [
            {
                'cap': True,
                'worker': '%10',
                'worker_thread': 'w-thread',
                'mak_grants': 1,
                'limit': 5,
                'unreadable': True,
                'counts': {'%11:r-thread': {'rounds': 0, 'empty_rounds': 2}},
            },
            {
                'worker': '%10',
                'worker_thread': 'w-thread',
                'reviewer': '%11',
                'reviewer_thread': 'r-thread',
                'agent': 'codex',
                'name': 'rev-granted',
            },
            {
                'cap': True,
                'worker': '%20',
                'worker_thread': 'w2',
                'paused': True,
                'paused_reason': 'manual_hold',
            },
            {
                'worker': '%20',
                'worker_thread': 'w2',
                'reviewer': '%21',
                'reviewer_thread': 'r2',
                'agent': 'claude',
                'name': 'rev-paused',
            },
        ]
        with patch.object(review_links, '_read', return_value=rows):
            grouped = review_links.worker_reviews()
        granted = grouped['%10'][0]
        self.assertEqual(granted['rounds'], 0)
        self.assertEqual(granted['rounds_failed'], 0)
        self.assertEqual(granted['empty_rounds'], 2)
        self.assertEqual(granted['round_limit'], 5)
        self.assertTrue(granted['paused'])
        self.assertEqual(granted['pause_reason'], 'unreadable')

        paused = grouped['%20'][0]
        self.assertTrue(paused['paused'])
        self.assertEqual(paused['pause_reason'], 'manual_hold')


if __name__ == '__main__':
    unittest.main()

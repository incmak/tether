"""Approval instance checks with captured screens, isolated hooks, and mocked tmux."""
import unittest_isolated  # noqa: F401

from contextlib import contextmanager
import json
import os
from pathlib import Path
from subprocess import CalledProcessError
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import approval_identity
import claude_hooks
import file_lock
from own_time import own_time
import paths
import push
import terminal_input as terminal


FIXTURES = Path(__file__).with_name('fixtures')
SCREENS = {
    'claude': 'claude_2.1.332_narrow_menus/bash-40.ansi',
    'codex': 'codex_0.172.0_canary/approval-120.ansi',
    'antigravity': 'antigravity_1.5.22_working/approval_command.ansi',
}
PLAIN_APPROVAL = 'Command: echo hello\nDo you want to proceed?\n❯ 1. Yes\n  2. No'


class ApprovalIdentityTests(unittest.TestCase):
    def setUp(self):
        self.cache = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, MOBILE_TMUX_CACHE=str(self.cache)))
        self.enterContext(patch.object(paths, 'CACHE', self.cache))
        self.enterContext(patch.object(approval_identity, '_sightings', approval_identity.OrderedDict()))
        self.enterContext(patch.object(approval_identity, '_epoch', 0))
        self.enterContext(patch.object(claude_hooks, 'update_lineage'))
        self.enterContext(patch.object(terminal, 'verify'))
        self.keys = []
        self.use_agent('claude')

    def use_agent(self, agent):
        self.entry = {'id': '%679', 'pane_pid': 12, 'pane_start': '100',
                      'owner_pid': 13, 'writable': True, 'agent': agent, 'thread': f'thread-{agent}'}
        self.screen = (FIXTURES / SCREENS[agent]).read_text()
        self.hook_file = self.cache / 'hooks' / (self.entry['thread'] + '.json')

    def feed(self, event='PermissionRequest', now=100, **extra):
        claude_hooks.capture(dict(session_id=self.entry['thread'], hook_event_name=event,
                                  tool_name='Bash', tool_input={'command': 'echo hello'}, **extra),
                             now, agent=self.entry['agent'])

    def run_tmux(self, command, **_):
        if command[1] == 'capture-pane':
            return SimpleNamespace(stdout=self.screen)
        self.assertEqual(command[1], 'send-keys')
        self.keys.append(command[-1])

    def status(self):
        return terminal.live_status(self.entry, self.run_tmux)

    def identifier(self):
        status = self.status()
        self.assertEqual(status['state'], 'Approval')
        identifier = status['approval']['id']
        self.assertRegex(identifier, r'^[0-9a-f]{64}$')
        return identifier

    def check_repeated_hook(self):
        self.feed()
        original = self.identifier()
        self.feed('Stop')
        self.assertEqual(self.identifier(), original)
        self.feed()
        replacement = self.identifier()
        self.assertNotEqual(replacement, original)
        self.assertEqual(self.identifier(), replacement)

    def test_claude_hook_changes_id_for_identical_screen(self):
        self.check_repeated_hook()

    def test_codex_hook_changes_id_for_identical_screen(self):
        self.use_agent('codex')
        self.check_repeated_hook()

    def test_subagent_permission_request_also_changes_id(self):
        self.feed()
        original = self.identifier()
        self.feed(agent_id='subagent-1')
        self.assertNotEqual(self.identifier(), original)

    def test_out_of_order_permission_request_also_changes_id(self):
        self.feed(now=110)
        original = self.identifier()
        self.feed(now=100)
        self.assertNotEqual(self.identifier(), original)
        self.assertEqual(claude_hooks.read_state(self.entry['thread'])['reported_at'], 110)

    def test_permission_request_waits_longer_for_the_writer_lock(self):
        now = 0

        def sleep(delay):
            nonlocal now
            now += delay

        @contextmanager
        def busy_until_quarter_second(*args, **kwargs):
            if now < .25:
                raise BlockingIOError
            yield

        with own_time(claude_hooks, monotonic=lambda: now, sleep=sleep), \
                patch.object(file_lock, 'exclusive', busy_until_quarter_second):
            self.feed('Stop')
            self.assertFalse(self.hook_file.exists())
            self.feed()
            self.assertTrue(self.hook_file.exists())
            self.assertRegex(claude_hooks.read_state(self.entry['thread'])['permission_nonce'], r'^[0-9a-f]{32}$')
            self.hook_file.unlink()
            now = 0
            with patch.object(file_lock, 'exclusive', side_effect=BlockingIOError):
                self.feed()
            self.assertAlmostEqual(now, .5, delta=.005)
            self.assertFalse(self.hook_file.exists())

    def test_antigravity_transcript_append_changes_id_for_identical_screen(self):
        self.use_agent('antigravity')
        transcript = self.cache / 'transcript.jsonl'
        transcript.write_text('{"type":"PLANNER_RESPONSE","step_index":1}\n')
        self.entry['transcript'] = str(transcript)
        original = self.identifier()
        self.assertEqual(self.identifier(), original)
        with transcript.open('a') as stream:
            stream.write('{"type":"PLANNER_RESPONSE","step_index":2}\n')
        replacement = self.identifier()
        self.assertNotEqual(replacement, original)
        self.assertEqual(self.identifier(), replacement)

    def test_fallback_changes_id_after_gap_and_after_enter(self):
        for fallback in ('missing', 'session mismatch', 'ambiguous', 'invalid JSON'):
            with self.subTest(fallback=fallback):
                self.entry['ambiguous'] = fallback == 'ambiguous'
                self.hook_file.parent.mkdir(exist_ok=True)
                self.hook_file.unlink(missing_ok=True)
                thread = self.entry['thread'] if self.entry['ambiguous'] else 'other-thread'

                def hook_file(nonce):
                    if fallback in ('session mismatch', 'ambiguous'):
                        self.hook_file.write_text(json.dumps(dict(session_id=thread, permission_nonce=nonce * 32)))
                    elif fallback == 'invalid JSON':
                        self.hook_file.write_text(nonce)

                hook_file('a')
                original = self.identifier()
                hook_file('b')
                self.assertEqual(self.identifier(), original)
                with patch.object(self, 'screen', ''):
                    self.assertIsNone(self.status()['approval'])
                after_gap = self.identifier()
                self.assertNotEqual(after_gap, original)
                self.keys.clear()
                terminal.respond_approval(self.entry, after_gap, action='approve', run=self.run_tmux)
                self.assertEqual(self.keys, ['Enter'])
                # The same screen may still be the next capture after Enter.
                with self.assertRaisesRegex(RuntimeError, 'approval changed'):
                    terminal.respond_approval(self.entry, after_gap, action='approve', run=self.run_tmux)
                self.assertEqual(self.keys, ['Enter'])
                self.assertNotIn(self.identifier(), (original, after_gap))

    def test_unavailable_status_records_a_gap(self):
        original = self.identifier()
        self.entry['writable'] = False
        self.assertEqual(self.status(), {'state': 'Unavailable', 'approval': None})
        self.entry['writable'] = True
        self.assertNotEqual(self.identifier(), original)

    def test_capture_failure_records_a_gap_in_status_and_response(self):
        original = self.identifier()
        with patch.object(terminal, 'capture', side_effect=OSError('capture failed')):
            with self.assertRaises(OSError):
                self.status()
        after_status_failure = self.identifier()
        self.assertNotEqual(after_status_failure, original)
        with patch.object(terminal, 'capture', side_effect=OSError('capture failed')):
            with self.assertRaises(OSError):
                terminal.respond_approval(self.entry, after_status_failure, action='approve', run=self.run_tmux)
        self.assertNotEqual(self.identifier(), after_status_failure)
        self.assertEqual(self.keys, [])

    def test_new_process_nonce_changes_id_with_the_same_hook_record(self):
        self.feed()
        original = self.identifier()
        with patch.object(approval_identity, 'PROCESS_NONCE', 'new-process'):
            self.assertNotEqual(self.identifier(), original)

    def test_evicted_pane_never_reuses_its_id(self):
        with patch.object(approval_identity, '_LIMIT', 1):
            original = self.identifier()
            with patch.dict(self.entry, id='%other'):
                self.assertNotEqual(self.identifier(), original)
            self.assertEqual(len(approval_identity._sightings), 1)
            self.assertNotEqual(self.identifier(), original)

    def test_returning_hook_anchor_does_not_revive_an_id(self):
        self.feed()
        old_state = self.hook_file.read_text()
        original = self.identifier()
        self.hook_file.unlink()
        missing = self.identifier()
        self.assertNotEqual(missing, original)
        self.hook_file.write_text(old_state)
        self.assertNotIn(self.identifier(), (original, missing))

    def test_identical_fallback_in_new_conversation_changes_id(self):
        original = self.identifier()
        self.entry['thread'] = 'new-conversation'
        self.assertNotEqual(self.identifier(), original)

    def test_respond_uses_the_live_id_and_rejects_a_new_permission_hook(self):
        self.feed()
        stale = self.identifier()
        self.feed()
        with self.assertRaisesRegex(RuntimeError, 'approval changed'):
            terminal.respond_approval(self.entry, stale, action='approve', run=self.run_tmux)
        self.assertEqual(self.keys, [])
        terminal.respond_approval(self.entry, self.identifier(), action='approve', run=self.run_tmux)
        self.assertEqual(self.keys, ['Enter'])

    def test_final_enter_check_refuses_a_new_permission_hook(self):
        self.feed()
        identifier = self.identifier()
        captures = 0

        def run(command, **kwargs):
            nonlocal captures
            if command[1] == 'capture-pane':
                captures += 1
                if captures == 2:
                    self.feed()
            return self.run_tmux(command, **kwargs)

        with self.assertRaisesRegex(RuntimeError, 'selected approval choice'):
            terminal.respond_approval(self.entry, identifier, action='approve', run=run)
        self.assertEqual(captures, 2)
        self.assertEqual(self.keys, [])

    def test_enter_failure_keeps_the_current_id(self):
        self.screen = PLAIN_APPROVAL
        identifier = self.identifier()

        def run(command, **kwargs):
            if command[-1] == 'Enter':
                raise CalledProcessError(1, command)
            return self.run_tmux(command, **kwargs)

        with self.assertRaises(CalledProcessError):
            terminal.respond_approval(self.entry, identifier, action='approve', run=run)
        self.assertEqual(self.identifier(), identifier)

    def test_push_dedupes_identical_text_but_uses_the_instance_for_quick_actions(self):
        self.screen = PLAIN_APPROVAL
        self.feed()
        send = Mock()
        notifier = push.Notifier(send, settle=0, clock=lambda: 100)
        first = self.status()
        notifier.observe(self.entry, first)
        self.assertEqual(send.call_args.args[0]['approval'], first['approval']['id'])
        self.feed()
        second = self.status()
        self.assertNotEqual(first['approval']['id'], second['approval']['id'])
        notifier.observe(self.entry, second)
        send.assert_called_once()
        self.screen = self.screen.replace('echo hello', 'echo goodbye')
        third = self.status()
        notifier.observe(self.entry, third)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(send.call_args.args[0]['approval'], third['approval']['id'])

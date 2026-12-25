"""Approval instance checks with captured screens, isolated hooks, and mocked tmux."""
import unittest_isolated  # noqa: F401

from contextlib import contextmanager
import json
import os
import re
from pathlib import Path
from subprocess import CalledProcessError, TimeoutExpired
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import antigravity
import approval_identity
import claude_hooks
import coordinator
import file_lock
from own_time import own_time
import paths
import push
import terminal_input as terminal
from prompt_actions import plain


FIXTURES = Path(__file__).with_name('fixtures')
SCREENS = {
    'claude': 'claude_2.1.332_narrow_menus/bash-40.ansi',
    'codex': 'codex_0.172.0_canary/approval-120.ansi',
    'antigravity': 'antigravity_1.5.22_working/approval_command.ansi',
}


def agy_note(screen):
    """The version note of a refusal on this 1.5.25 tab. On any question with numbered rows (B1415) it names the
    version agy reports and 1.5.30, the version Tether checked; on a screen with no question it names
    AGY_CHECKED_VERSION."""
    card = terminal.approval(screen, agent='antigravity')
    question = card or terminal.agy_question_on_screen(screen.splitlines())
    # B1415 r2 #5: a chooser Tether knows by its words, such as one with a renamed row, takes that chooser's note on
    # every route, as the raw key route gives it.
    if card and card['_agy_question'] or question and terminal.agy_question_words({}, screen):
        return r'Tether knows this question from Antigravity CLI 1\.5\.30\. This tab runs Antigravity CLI 1\.5\.25\.$'
    if terminal.agy_question_on_screen(screen.splitlines()):
        # B1415 r1 #6: a question Tether does not know, such as a renamed row, names 1.5.30 too, never
        # AGY_CHECKED_VERSION.
        return (r"This tab runs Antigravity CLI 1\.5\.25\. "
                r"Tether checked Antigravity's questions on Antigravity CLI 1\.5\.30\.$")
    return (r'Antigravity CLI 1\.5\.25 may have changed the screen\. Tether recognizes Antigravity CLI '
            + re.escape(terminal.AGY_CHECKED_VERSION) + r'\.$')


ANTIGRAVITY_COMMANDS = ('antigravity_1.5.25_approval/command_120.ansi',
                        'antigravity_1.5.25_approval/command_50.ansi')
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

    def test_trust_prompt_keeps_its_id_while_the_transcript_grows(self):
        """Antigravity 1.5.24 writes its first transcript records while the folder-trust prompt waits (live probe).
        A trust prompt is not a tool request, so only the server epoch and the process context bind it."""
        self.use_agent('antigravity')
        self.screen = (FIXTURES / 'antigravity_1.5.24_trust' / 'trust_50.txt').read_text()
        transcript = self.cache / 'transcript.jsonl'
        transcript.write_text('{"type":"USER_INPUT","step_index":0}\n')
        self.entry['transcript'] = str(transcript)
        original = self.identifier()
        with transcript.open('a') as stream:
            stream.write('{"type":"PLANNER_RESPONSE","step_index":1}\n')
        self.assertEqual(self.identifier(), original)
        trust = next(option['id'] for option in self.status()['approval']['options'] if option['text'].startswith('Yes'))
        terminal.respond_approval(self.entry, original, choice=trust, run=self.run_tmux)
        self.assertEqual(self.keys[-1], 'Enter')
        self.assertNotEqual(self.identifier(), original)  # answered: the same screen gets a new id

    def test_trust_words_in_a_tool_request_keep_the_hook_anchor(self):
        """The question names the file, which the agent controls (review 2). Only the trust prompt's own shape,
        unnumbered rows and a fixed trust option, turns the anchor off."""
        import re
        import prompt_actions
        plain = prompt_actions.plain((FIXTURES / 'claude_2.1.332_narrow_menus' / 'write-40.ansi').read_text())
        for name in ('project_trust.md', 'trust/folder.md', 'trust-this-folder.md'):
            with self.subTest(name=name):
                self.screen = re.sub(r'(Do you want to \w+ )\S+\?', lambda m: m[1] + name + '?', plain)
                card = terminal.approval(self.screen)
                self.assertTrue(card['actionable'])
                self.assertFalse(card['_trust'])
                self.feed()
                first = self.identifier()
                self.feed()  # a new PermissionRequest for the same text
                self.assertNotEqual(self.identifier(), first)

    def test_trust_prompt_shapes(self):
        for path in ('claude_2.1.330_trust/narrow_50.txt', 'claude_2.1.330_trust/home_folder.txt',
                     'antigravity_1.5.24_trust/trust_50.txt'):
            with self.subTest(path=path):
                card = terminal.approval((FIXTURES / path).read_text())
                self.assertTrue(card['_trust'])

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
                with self.assertRaises(terminal.ScreenPromptChanged):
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
        with self.assertRaises(terminal.ScreenPromptChanged):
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

        with self.assertRaises(terminal.ScreenPromptChanged):
            terminal.respond_approval(self.entry, identifier, action='approve', run=run)
        self.assertEqual(captures, 2)
        self.assertEqual(self.keys, [])

    def use_antigravity_command(self, path):
        self.use_agent('antigravity')
        self.entry['agent_version'] = '1.5.25'
        self.screen = plain((FIXTURES / path).read_text())
        # B1382: Approve needs the transcript to hold the command these captures show.
        call = {'name': 'run_command', 'args': {'CommandLine': '"sleep 2"'}}
        self.enterContext(patch.object(antigravity, 'pending_snapshot', return_value={
            'anchor': 'one', 'record': {'type': 'PLANNER_RESPONSE', 'tool_calls': [call]}}))

    def test_antigravity_command_quick_approve_sends_only_enter(self):
        for path in ANTIGRAVITY_COMMANDS:
            with self.subTest(path=path):
                self.use_antigravity_command(path)
                card = self.status()['approval']
                self.assertEqual(card['answers'], {'approve': 1, 'reject': 4})
                self.assertEqual(push.quick_approval(card), card['id'])
                self.keys.clear()
                terminal.respond_approval(self.entry, card['id'], action='approve', run=self.run_tmux)
                self.assertEqual(self.keys, ['Enter'])

    def test_antigravity_command_quick_reject_confirms_each_cursor_move(self):
        for path in ANTIGRAVITY_COMMANDS:
            with self.subTest(path=path):
                self.use_antigravity_command(path)
                identifier = self.identifier()
                frames = [self.screen] + [
                    self.screen.replace('> 1. ', '  1. ', 1).replace(f'  {row}. ', f'> {row}. ', 1)
                    for row in (2, 3, 4)
                ]
                trace = []
                self.keys.clear()

                def run(command, **kwargs):
                    if command[1] == 'capture-pane':
                        index = self.keys.count('Down')
                        self.screen = frames[index]
                        trace.append(index)
                    else:
                        trace.append(command[-1])
                    return self.run_tmux(command, **kwargs)

                with patch.object(terminal.time, 'sleep', side_effect=AssertionError('Cursor moved immediately')):
                    terminal.respond_approval(self.entry, identifier, choice=4, run=run)  # the app's Deny row
                # Each read is two captures: the check, then the capture after observe (B1415).
                self.assertEqual(trace, [0, 0, 0, 0, 'Down', 1, 1, 1, 1, 'Down', 2, 2, 2, 2, 'Down', 3, 3, 3, 3, 'Enter'])

    def test_antigravity_command_refuses_stale_id_changed_screen_or_moved_cursor(self):
        for path in ANTIGRAVITY_COMMANDS:
            for change in ('id', 'request', 'cursor'):
                with self.subTest(path=path, change=change):
                    self.use_antigravity_command(path)
                    identifier = self.identifier()
                    if change == 'id':
                        identifier = 'stale'
                    captures = 0
                    self.keys.clear()

                    def run(command, **kwargs):
                        nonlocal captures
                        if command[1] == 'capture-pane':
                            captures += 1
                            # Captures 1-2 are the first look; 3 is the read before Enter.
                            if captures == 3 and change == 'request':
                                self.screen = self.screen.replace('   sleep 2\n\nRun this command?',
                                                                  '   sleep 3\n\nRun this command?', 1)
                            if captures == 3 and change == 'cursor':
                                self.screen = self.screen.replace('> 1. ', '  1. ', 1).replace('  2. ', '> 2. ', 1)
                        return self.run_tmux(command, **kwargs)

                    # B1415 r1 #4: after the first look, B1360's redraw rule refuses any other screen first.
                    message = 'The approval changed' if change == 'id' else 'question changed while Tether answered it'
                    with self.assertRaisesRegex(RuntimeError, message):
                        terminal.respond_approval(self.entry, identifier, action='approve', run=run)
                    # Each read captures, observes, then captures again. A stale id refuses after the first read; a
                    # changed screen refuses at capture 3, the first capture after the first look (B1415 r1 #4).
                    self.assertEqual(captures, 2 if change == 'id' else 3)
                    self.assertEqual(self.keys, [])

    def test_antigravity_command_refuses_a_chooser_that_fails_checks_before_a_key(self):
        # B967 review 4: the approval id ignores the footer and the row marks. Before each key the fresh screen must be
        # actionable and resolve the same target, or no key is sent.
        changes = {
            'unknown footer': lambda screen: re.sub(r'  ↑/↓ Navigate[^\n]*', '  Press y to also run the next one', screen, count=1),
            'second selection mark': lambda screen: screen.replace('  4. No, cancel', '> 4. No, cancel', 1),
        }
        for path in ANTIGRAVITY_COMMANDS:
            for action, last_capture in (('approve', 2), ('approve', 3), ('reject', 3), ('reject', 7)):
                for name, change in changes.items():
                    with self.subTest(path=path, action=action, capture=last_capture, change=name):
                        self.use_antigravity_command(path)
                        identifier = self.identifier()
                        original = self.screen
                        frames = [original] + [original.replace('> 1. ', '  1. ', 1).replace(f'  {row}. ', f'> {row}. ', 1)
                                               for row in (2, 3, 4)]
                        captures = 0
                        self.keys.clear()

                        def run(command, **kwargs):
                            nonlocal captures
                            if command[1] == 'capture-pane':
                                captures += 1
                                self.screen = frames[self.keys.count('Down')]
                                if captures >= last_capture:
                                    self.screen = change(self.screen)
                            return self.run_tmux(command, **kwargs)

                        with self.assertRaises(RuntimeError):
                            terminal.respond_approval(self.entry, identifier, run=run,
                                                      **({'action': 'approve'} if action == 'approve' else {'choice': 4}))
                        self.assertNotIn('Enter', self.keys)
                        # Captures (B1415: each read, then a capture after observe): 1-2 first read, 3-4 before
                        # Down, 5-6 cursor check, 7-8 before the second Down.
                        self.assertEqual(self.keys, ['Down'] if last_capture == 7 else [])

    def test_antigravity_notification_deny_refuses_with_zero_keys(self):
        # B967 cut: Antigravity notifications offer Approve and Open only. A Deny from an older notification refuses
        # before it reads the screen, so it sends no key, also on the reviewer's case (footer changed before the tap).
        changes = {'verified chooser': lambda screen: screen,
                   'footer changed before the tap': lambda screen: re.sub(
                       r'  ↑/↓ Navigate[^\n]*', '  Press y to also run the next one', screen, count=1)}
        for path in ANTIGRAVITY_COMMANDS:
            for name, change in changes.items():
                with self.subTest(path=path, change=name):
                    self.use_antigravity_command(path)
                    identifier = self.identifier()
                    self.screen = change(self.screen)
                    commands = []

                    def run(command, **kwargs):
                        commands.append(command[1])
                        return self.run_tmux(command, **kwargs)

                    self.keys.clear()
                    with self.assertRaisesRegex(RuntimeError, 'Open the tab'):
                        terminal.respond_approval(self.entry, identifier, action='reject', run=run)
                    self.assertEqual(self.keys, [])
                    self.assertNotIn('send-keys', commands)

    def test_antigravity_command_unknown_label_refuses_and_names_the_known_version(self):
        # A renamed one-time row leaves the chooser readable but without a target; a renamed reject row hides the chooser.
        for old, new, action in (('Yes, run command', 'Yes, run command again to rewind', 'approve'),
                                 ('No, cancel', 'Decline', 'approve'), ('No, cancel', 'Decline', 'reject')):
            with self.subTest(new=new, action=action):
                self.use_antigravity_command(ANTIGRAVITY_COMMANDS[0])
                self.screen = self.screen.replace(old, new)
                identifier = self.identifier() if new != 'Decline' else 'shown-before-the-update'
                self.keys.clear()
                with self.assertRaisesRegex(RuntimeError, agy_note(self.screen)):
                    terminal.respond_approval(self.entry, identifier, run=self.run_tmux,
                                              **({'action': 'approve'} if action == 'approve' else {'choice': 4}))
                self.assertEqual(self.keys, [])

    def test_antigravity_one_time_label_needs_the_whole_command_chooser(self):
        # B967 review 2: "Yes, run command" counts only right under "Run this command?" with every row read.
        changes = {
            'other question': lambda screen: screen.replace('Run this command?', 'Do you want to proceed?'),
            'two-line question': lambda screen: screen.replace('Run this command?', 'Run this command?\nIt deletes files.'),
            'gap after question': lambda screen: screen.replace('Run this command?\n', 'Run this command?\n\n'),
            'row hidden between choices': lambda screen: re.sub(r'(1\. Yes, run command[^\n]*\n)',
                                                                r'\1\n  rm -rf ~ instead\n', screen, count=1),
        }
        for path in ANTIGRAVITY_COMMANDS:
            for name, change in changes.items():
                with self.subTest(path=path, change=name):
                    self.use_antigravity_command(path)
                    self.screen = change(self.screen)
                    status = self.status()
                    card = status['approval']
                    self.assertIsNotNone(card, name)
                    self.assertIsNone(card['answers']['approve'])
                    self.assertIsNone(push.quick_approval(card))
                    self.keys.clear()
                    with self.assertRaisesRegex(RuntimeError, agy_note(self.screen)):
                        terminal.respond_approval(self.entry, card['id'], action='approve', run=self.run_tmux)
                    self.assertEqual(self.keys, [])

    def test_antigravity_approve_needs_the_captured_chooser_layout(self):
        # B967 review 3: Approve targets "Yes, run command" only in the captured agy 1.5.25 chooser, row for row.
        def label_last(screen):  # the reviewer's case: rows swapped, the label last with a dropped line after it
            screen = screen.replace('1. Yes, run command', '1. No, cancel X').replace('4. No, cancel', '4. Yes, run command')
            return screen.replace('1. No, cancel X', '1. No, cancel').replace(
                '4. Yes, run command\n', '4. Yes, run command\n\n  and push the branch to origin\n', 1)
        changes = {
            'label last, dropped line after it': label_last,
            'unknown row after the label': lambda screen: screen.replace(
                '1. Yes, run command\n', '1. Yes, run command\n  2. Yes, and run the next one too\n', 1).replace(
                '  2. Yes, and always', '  3. Yes, and always', 1).replace('  3. Yes, and always allow for', '  4. Yes, and always allow for', 1
                ).replace('4. No, cancel', '5. No, cancel'),
            'unknown line under the label': lambda screen: screen.replace(
                '1. Yes, run command\n', '1. Yes, run command\n     (and later commands)\n', 1),
            'unknown row after the last row': lambda screen: screen.replace('4. No, cancel\n', '4. No, cancel\n  5. Yes, always\n', 1),
            'unknown line before the footer': lambda screen: screen.replace(
                '4. No, cancel\n\n', '4. No, cancel\n\n  Also runs: git push\n', 1),
            'rows 2 and 3 swapped': lambda screen: re.sub(
                r'(  2\. )(.*?)(  3\. )(.*?)(  4\. )', lambda m: m[1] + m[4].replace("allow for", "allow for", 1) + m[3] + m[2] + m[5],
                screen, count=1, flags=re.S),
            'unknown reject row': lambda screen: screen.replace('4. No, cancel', '4. No, cancel and retry'),
        }
        for path in ANTIGRAVITY_COMMANDS:
            for name, change in changes.items():
                with self.subTest(path=path, change=name):
                    self.use_antigravity_command(path)
                    changed = change(self.screen)
                    self.assertNotEqual(changed, self.screen)
                    self.screen = changed
                    card = self.status()['approval']
                    if card is None:  # no chooser Tether knows: nothing to approve
                        self.assertIsNone(terminal.antigravity_approval(plain(self.screen)))
                        identifier = 'shown-before-the-change'
                    else:
                        self.assertIsNone(card['answers']['approve'])
                        self.assertIsNone(push.quick_approval(card))
                        identifier = card['id']
                    self.keys.clear()
                    with self.assertRaisesRegex(RuntimeError, agy_note(self.screen)):
                        terminal.respond_approval(self.entry, identifier, action='approve', run=self.run_tmux)
                    self.assertEqual(self.keys, [])

    def test_antigravity_approve_accepts_the_cursor_on_any_captured_row(self):
        for path in ANTIGRAVITY_COMMANDS:
            for row in (2, 3, 4):
                with self.subTest(path=path, row=row):
                    self.use_antigravity_command(path)
                    self.screen = self.screen.replace('> 1. ', '  1. ', 1).replace(f'  {row}. ', f'> {row}. ', 1)
                    card = self.status()['approval']
                    self.assertEqual(card['answers'], {'approve': 1, 'reject': 4})

    def test_antigravity_one_time_label_is_refused_on_claude_and_codex(self):
        # B967 review 1: "Yes, run command" is Antigravity's label only. Elsewhere approve presses no key.
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                self.use_agent(agent)
                self.screen, count = re.subn(r'(1\. (?:\x1b\[[0-9;]*m)*)Yes(?:, proceed \(y\))?(?=\x1b|\n)',
                                             r'\1Yes, run command', self.screen, count=1)
                self.assertEqual(count, 1)
                if agent == 'claude':
                    self.feed()
                card = self.status()['approval']
                self.assertIsNotNone(card)
                self.assertIsNone(push.quick_approval(card))
                self.keys.clear()
                with self.assertRaises((RuntimeError, terminal.ScreenPromptChanged)):
                    terminal.respond_approval(self.entry, card['id'], action='approve', run=self.run_tmux)
                self.assertEqual(self.keys, [])

    def test_enter_failure_invalidates_the_current_id(self):
        self.screen = PLAIN_APPROVAL
        for error in (TimeoutExpired('tmux', 5), CalledProcessError(1, 'tmux')):
            with self.subTest(error=type(error).__name__):
                identifier = self.identifier()

                def run(command, **kwargs):
                    if command[-1] == 'Enter':
                        self.run_tmux(command, **kwargs)
                        raise error
                    return self.run_tmux(command, **kwargs)

                self.keys.clear()
                with self.assertRaises(type(error)):
                    terminal.respond_approval(self.entry, identifier, action='approve', run=run)
                with self.assertRaises(terminal.ScreenPromptChanged):
                    terminal.respond_approval(self.entry, identifier, action='approve', run=self.run_tmux)
                self.assertEqual(self.keys, ['Enter'])
                self.assertNotEqual(self.identifier(), identifier)

    def test_coordinator_reports_the_same_request_once_across_nonce_changes(self):
        now = 0
        feed = coordinator.Feed()
        entry = dict(self.entry, transcript='/t', tmux_session='s')
        outcome = Mock(return_value={'kind': None, 'identity': None, 'open': False, 'text': ''})
        self.assertIsNone(feed._event(entry, {'state': 'Working'}, outcome, now))
        reports = []
        identifiers = set()
        for step in range(3):
            self.feed(agent_id=f'subagent-{step}')
            info = self.status()
            identifiers.add(info['approval']['id'])
            for _ in range(2):
                event = feed._event(entry, info, outcome, now)
                if event:
                    reports.append(event)
                now += coordinator.SETTLE + 1
        self.assertEqual(len(identifiers), 3)
        self.assertEqual([event['kind'] for event in reports], ['needs'])

    def test_queued_identical_requests_share_one_id(self):
        """Known limit: screen path cannot tell queued same-text requests apart; real fix: bind to the hook-held request id from hook-first-prompts."""
        self.feed()  # R, main agent
        self.feed(agent_id='subagent-1')  # R', same text, queued behind R
        consent_for_r = self.identifier()
        # R is answered in the terminal and R' appears without a new hook or a gap on screen.
        self.feed('PostToolUse', tool_use_id='toolu_R')
        self.assertEqual(self.identifier(), consent_for_r)
        terminal.respond_approval(self.entry, consent_for_r, action='approve', run=self.run_tmux)
        self.assertEqual(self.keys, ['Enter'])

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


class ApprovalLabelTests(unittest.TestCase):
    def test_antigravity_command_approval_parses_at_both_widths(self):
        for path in ANTIGRAVITY_COMMANDS:
            with self.subTest(path=path):
                card = terminal.antigravity_approval((FIXTURES / path).read_text())
                self.assertTrue(card['actionable'])
                self.assertEqual(card['_numbers'], [1, 2, 3, 4])
                # B1382: the screen alone never approves a command.
                self.assertEqual((card['_selected'], card['_once'], card['_reject']), (0, None, 3))
                for agent in (None, 'codex'):
                    self.assertIsNone(terminal.approval((FIXTURES / path).read_text(), agent=agent)['_once'])

    def test_quick_approval_requires_both_response_targets_for_all_actionable_fixtures(self):
        actionable = set()
        for path in sorted(FIXTURES.rglob('*')):
            name = path.relative_to(FIXTURES).as_posix()
            agent = name.split('_', 1)[0]
            if path.suffix not in ('.ansi', '.txt') or agent not in SCREENS:
                continue
            card = (terminal._claude_approval(plain(path.read_text())) if agent == 'claude'
                    else terminal.antigravity_approval(plain(path.read_text())) if agent == 'antigravity'
                    else terminal.approval(plain(path.read_text())))
            if not card or not card['actionable']:
                continue
            actionable.add(name)
            with self.subTest(fixture=name):
                public = {key: value for key, value in card.items() if not key.startswith('_')}
                if push.quick_approval(public) is not None:
                    self.assertIsNotNone(card['_once'])
                    self.assertIsNotNone(card['_reject'])
        self.assertLessEqual(set(SCREENS.values()) | set(ANTIGRAVITY_COMMANDS), actionable)


class CapturePathTests(unittest.TestCase):
    def test_both_capture_paths_give_one_text_id(self):
        """live_status reads `capture-pane -e` and strips styles; respond_approval reads `capture-pane -p`.
        At 50 columns the styled read keeps a trailing space at a style boundary (Claude 2.1.337, live probe)."""
        folder = FIXTURES / 'claude_2.1.337_approval_narrow'
        plain = terminal.approval((folder / 'permission_50_plain.txt').read_text())
        styled = terminal.approval((folder / 'permission_50_styled_plain.txt').read_text())
        self.assertIsNotNone(plain)
        self.assertIsNotNone(styled)
        self.assertTrue(plain['actionable'])
        self.assertEqual(plain['id'], styled['id'])

    def test_trailing_spaces_never_change_the_text_id(self):
        screen = (FIXTURES / 'claude_2.1.337_approval_narrow' / 'permission_50_plain.txt').read_text()
        padded = '\n'.join(line + '   ' for line in screen.splitlines())
        self.assertEqual(terminal.approval(screen)['id'], terminal.approval(padded)['id'])


if __name__ == '__main__':
    unittest.main()

"""B1391: the 2-row Antigravity CLI 1.5.30 command chooser ("Yes, run command" / "No, cancel") on captured screens.

agy asks it when a sandboxed run failed and it wants to run the command outside the sandbox. Approve needs the whole
command on one row of the card, the same command as the one run_command call waits on in the transcript of the
conversation whose presence lock this agy process holds now. No needs only the chooser exactly as captured. Any other
screen takes no key, and no raw key answers the chooser.

The tests run the real verify and the real lock check on a fake /proc: its fd links point at real presence lock files.
Each guard has its own test, and each test fails when its guard is removed (B1391 r1 #8)."""
import unittest_isolated  # noqa: F401

import json
import os
import re
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import antigravity
import approval_identity
import procinfo
import push
import terminal_input as terminal
from test_agy_file_approval import ChooserHarness, after_down, screen, with_status


HELLO = "tmux -L b1391probe send-keys -t scratch:0 'echo hello' Enter"
LONG = "tmux -L b1391probe send-keys -t scratch:0 'echo " + ' '.join(f'word{n:03}' for n in range(40)) + "' Enter"
CURL = 'curl --version'
# Longer than the screen shows: agy cuts the block (6 rows, "..." at the end; a 14-row pane cuts the long token).
HUGE = "tmux -L b1391probe send-keys -t scratch:0 'echo " + ' '.join(f'w{n:04}' for n in range(120)) + "' Enter"
TOKEN = "tmux -L b1391probe send-keys -t scratch:0 'echo " + 'x' * 300 + "' Enter"
# The command on one row: Approve and No.
ONE_ROW = {'command_short_reason_120': HELLO, 'command_short_review_120': HELLO, 'command_short_120': CURL,
           'command_short_50': CURL}
# The whole command on more than one row. agy drops the space at each wrap, so the card cannot prove what runs: No only
# (B1391 r1 #6).
WRAPPED = {'command_short_reason_50': HELLO, 'command_short_long_120': LONG}
WHOLE = {**ONE_ROW, **WRAPPED}
CUT = {'command_short_cut_80x30': HUGE, 'command_short_token_100x14': TOKEN}
REASON = {'command_short_reason_120': 'Reason: The command sends keystrokes to execute a command in a tmux session '
                                      '(`b1391probe` / `scratch:0`) that was not created or started by the agent in '
                                      'this session.',
          'command_short_reason_50': 'Reason: The command sends keystrokes to a tmux session on socket b1391probe that '
                                     'was not created or started by the agent in this session.'}
VERSION = r'Antigravity CLI 1\.5\.30'
KEYS = ('1', '2', 'Enter', 'Escape', 'Down', 'Up', 'Tab', 'y', 'n', 'C-g')
# respond_approval reads the screen twice for each look (B1391 r1 #1): the first look is captures 1 and 2, the look
# right before the first key is captures 3 and 4.
KEY_LOOK, KEY_RECHECK = 3, 4


def record(command, **extra):
    call = {'name': 'run_command', 'args': {'BypassSandbox': 'true', 'CommandLine': json.dumps(command),
                                            'WaitMsBeforeAsync': '5000', 'toolSummary': '"Send keys to tmux session"'}}
    return {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'tool_calls': [call],
            **extra}


# Every read that takes a lock or reads a process, an identity or a transcript while Tether answers (B1391 r2 #1).
READS = [(terminal, 'verify'), (terminal, 'current_report'), (terminal.ask_bridge, 'screen_reply'),
         (antigravity, 'owned_transcript'), (antigravity, 'pending_command'), (approval_identity, 'observe'),
         (approval_identity, '_anchor'), (approval_identity, '_record'),
         *((procinfo, name) for name in ('stat_exists', 'parent', 'pids', 'comm', 'resolved_fds', 'start_ms',
                                         'start_ticks', 'stat_fields', 'read_text', 'read_link', 'list_dir'))]


def cursor_on_row_one(text):
    return text.replace('> 2. ', '  2. ', 1).replace('  1. ', '> 1. ', 1)


def accept_edits(text):
    return with_status(text, 'accept-edits · Gemini 4 Neon · medium')


# Each change makes a screen agy 1.5.30 did not draw: the card stays read-only, and no answer sends a key.
UNKNOWN = {
    'unknown footer hint': lambda text: text.replace('ctrl+g edit/expand command', 'ctrl+g edit/expand command · y allow all', 1),
    'footer hints swapped': lambda text: text.replace('tab Amend · ctrl+g edit/expand command',
                                                      'ctrl+g edit/expand command · tab Amend', 1),
    'line after the status': lambda text: re.sub(r'(\nesc to cancel[^\n]*)', r'\1\nPress y to allow all', text, count=1),
    'unknown status': lambda text: with_status(text, 'yolo · Gemini 4 Neon · medium'),
    'third row': lambda text: text.replace('  2. No, cancel\n', '  2. No, cancel\n  3. Yes, always allow\n', 1),
    'unknown one-time row': lambda text: text.replace('1. Yes, run command', '1. Yes, run command and later ones', 1),
    'unknown reject row': lambda text: text.replace('2. No, cancel', '2. No, cancel and stop', 1),
    'no blank row before the question': lambda text: text.replace('Enter\n\nRun this command?', 'Enter\nRun this command?', 1),
    'no request row': lambda text: text.replace('Requesting permission for:\n', '', 1),
    'no command row': lambda text: re.sub(r'(Requesting permission for:\n)   tmux .*\n', r'\1', text, count=1),
    'blank row in the command': lambda text: text.replace('Enter\n\nRun this command?', 'Enter\n\nrm -rf x\n\nRun this command?', 1),
    'command row not indented': lambda text: text.replace('Requesting permission for:\n   tmux', 'Requesting permission for:\ntmux', 1),
    'rule in the command': lambda text: text.replace('Enter\n\nRun this command?', 'Enter\n' + '─' * 40 + '\n\nRun this command?', 1),
    # B1391 r1 #4: only the layout agy 1.5.30 draws.
    'indented question': lambda text: text.replace('\nRun this command?\n', '\n  Run this command?\n', 1),
    'another heading': lambda text: text.replace('\nCommand\n', '\nShell command\n', 1),
    'no heading': lambda text: text.replace('\nCommand\n', '\n\n', 1),
}


class ShortCommandTests(ChooserHarness):
    mock_verify = False

    def setUp(self):
        super().setUp()
        root = self.cache / 'home/.gemini/antigravity-cli'
        (root / 'presence').mkdir(parents=True)
        self.root = root.resolve()
        self.proc = self.cache / 'proc'
        self.enterContext(patch.object(procinfo, 'ROOT', str(self.proc)))
        self.enterContext(patch.object(procinfo, 'DARWIN', False))
        self.process(12, 'zsh', parent=1, start='400')
        self.process(13, 'agy', parent=12, start='500')
        self.hold(self.entry['thread'])
        self.transcript = self.transcript_of(self.entry['thread'])
        self.entry.update(transcript=str(self.transcript), process_start='500', agy_root=str(self.root))

    def process(self, pid, comm, *, parent, start):
        folder = self.proc / str(pid)
        (folder / 'fd').mkdir(parents=True, exist_ok=True)
        (folder / 'comm').write_text(comm + '\n')
        (folder / 'stat').write_text(f'{pid} ({comm}) S {parent} ' + '0 ' * 17 + f'{start} 0 0\n')

    def hold(self, *threads):
        """agy 13 holds the presence lock of each thread, and only those."""
        fds = self.proc / '13/fd'
        for link in fds.iterdir():
            link.unlink()
        for number, thread in enumerate(threads, 5):
            lock = self.root / 'presence' / f'{thread}.lock'
            lock.touch()
            os.symlink(lock, fds / str(number))

    def transcript_of(self, thread):
        path = self.root / 'brain' / thread / '.system_generated/logs/transcript.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def waits_on(self, command, *more):
        records = [{'type': 'USER_INPUT', 'content': 'run it'}, record(command), *more]
        self.transcript.write_text(''.join(json.dumps(row) + '\n' for row in records))

    def refused(self, shown, pattern=VERSION, **answer):
        self.keys.clear()
        with self.assertRaisesRegex(RuntimeError, pattern) as caught:
            terminal.respond_approval(self.entry, shown['id'], run=self.run_tmux, **answer)
        self.assertEqual(self.keys, [])
        self.assertNotIn(terminal.AGY_CHECKED_VERSION, str(caught.exception))
        return str(caught.exception)

    def assert_keys_refused(self):
        for key in KEYS:
            with self.subTest(key=key), self.assertRaisesRegex(RuntimeError, 'buttons on its card') as caught:
                terminal.require_antigravity_key_screen(self.entry, key, run=self.run_tmux)
            self.assertRegex(str(caught.exception), VERSION)

    def assert_approve_off(self, shown):
        """The card offers No only: no Approve anywhere, and Approve sends no key."""
        self.assertTrue(shown['actionable'])
        self.assertTrue(shown['showWhole'])
        self.assertEqual([option['id'] for option in shown['options']], [2])
        self.assertEqual(shown['answers'], {'approve': None, 'reject': 2})
        self.assertEqual(shown['screenKeys'], [])
        self.assertIsNone(push.quick_approval(shown))
        for answer in ({'action': 'approve'}, {'choice': 1}):
            with self.subTest(answer=answer):
                self.assertRegex(self.refused(shown, 'whole command', **answer), VERSION)

    def assert_no_only(self, shown):
        self.assert_approve_off(shown)
        self.assert_keys_refused()
        self.keys.clear()
        terminal.respond_approval(self.entry, shown['id'], choice=2, run=self.run_tmux)
        self.assertEqual(self.keys, ['Down', 'Enter'])

    def assert_read_only(self, shown):
        self.assertFalse(shown['actionable'])
        self.assertEqual(shown['screenKeys'], [])
        self.assertIsNone(shown['answers']['approve'])
        self.assertIsNone(push.quick_approval(shown))
        for answer in ({'action': 'approve'}, {'choice': 1}, {'choice': 2}):
            with self.subTest(answer=answer):
                self.refused(shown, **answer)
        with self.assertRaisesRegex(RuntimeError, VERSION):
            terminal.require_antigravity_key_screen(self.entry, '1', run=self.run_tmux)

    def test_the_card_shows_the_reason_and_the_whole_command(self):
        for name, command in WHOLE.items():
            with self.subTest(name=name):
                self.waits_on(command)
                shown = self.show(name)
                self.assertTrue(shown['actionable'])
                self.assertTrue(shown['showWhole'])
                request = 'Requesting permission for:\n' + command
                if name in REASON:
                    self.assertEqual(shown['text'], f'{REASON[name]}\n\n{request}')
                elif command == CURL:
                    self.assertEqual(shown['text'], request)  # accept-edits mode: agy gave no reason
                else:
                    reason, rest = shown['text'].split('\n\n')
                    self.assertTrue(reason.startswith('Reason: The command sends keystrokes'), reason)
                    self.assertNotIn('\n', reason)
                    self.assertEqual(rest, request)

    def test_a_one_row_command_offers_approve_and_no(self):
        for name, command in ONE_ROW.items():
            with self.subTest(name=name):
                self.waits_on(command)
                shown = self.show(name)
                self.assertEqual([option['text'] for option in shown['options']], ['Yes, run command', 'No, cancel'])
                self.assertEqual(shown['answers'], {'approve': 1, 'reject': 2})
                self.assertEqual(shown['screenKeys'], [])
                # A notification, a call and the Inbox show one line: no quick Approve there (B1391 r1 #5).
                self.assertIsNone(push.quick_approval(shown))

    def test_approve_presses_enter_on_row_one(self):
        for name, command in ONE_ROW.items():
            for answer in ({'action': 'approve'}, {'choice': 1}):
                with self.subTest(name=name, answer=answer):
                    self.waits_on(command)
                    shown = self.show(name)
                    terminal.respond_approval(self.entry, shown['id'], run=self.run_tmux, **answer)
                    self.assertEqual(self.keys, ['Enter'])

    def test_no_moves_down_then_presses_enter(self):
        for name, command in {**WHOLE, **CUT}.items():
            with self.subTest(name=name):
                self.waits_on(command)
                shown = self.show(name)
                terminal.respond_approval(self.entry, shown['id'], choice=2, run=self.run_tmux)
                self.assertEqual(self.keys, ['Down', 'Enter'])

    def test_a_late_redraw_after_down_waits_for_the_cursor(self):
        # Live (B1360, agy 1.5.30): agy redraws the cursor a moment after Down; the wait reads until it arrives.
        for late in (1, 3):
            with self.subTest(late=late):
                name, command = next(iter(WHOLE.items()))
                self.waits_on(command)
                shown = self.show(name)
                self.late = late
                terminal.respond_approval(self.entry, shown['id'], choice=2, run=self.run_tmux)
                self.assertEqual(self.keys, ['Down', 'Enter'])
                self.late = 0

    def test_a_wrapped_command_offers_only_no(self):
        # B1391 r1 #6: the simplest safe rule. The transcript confirms the command, but the rows do not prove it.
        for name, command in WRAPPED.items():
            with self.subTest(name=name):
                self.waits_on(command)
                shown = self.show(name)
                self.assertIn(command, shown['text'])
                self.assert_no_only(shown)

    def test_a_cut_command_offers_only_no(self):
        for name, command in CUT.items():
            with self.subTest(name=name):
                self.waits_on(command)
                shown = self.show(name)
                self.assertNotIn(command, shown['text'])
                self.assert_no_only(shown)

    def test_a_command_the_transcript_does_not_confirm_offers_only_no(self):
        cases = {
            'no transcript': None,
            'another command': [record(HELLO.replace('hello', 'bye'))],
            'the call already ran': [record(HELLO), {'type': 'GENERIC', 'status': 'DONE', 'exit_code': 0}],
            'two calls': [dict(record(HELLO), tool_calls=record(HELLO)['tool_calls'] * 2)],
            'another tool': [dict(record(HELLO), tool_calls=[dict(record(HELLO)['tool_calls'][0], name='write_to_file')])],
            'a raw command value': [dict(record(HELLO), tool_calls=[{'name': 'run_command', 'args': {'CommandLine': HELLO}}])],
            'a cut last line': 'cut',
        }
        for label, rows in cases.items():
            with self.subTest(case=label):
                if rows is None:
                    self.transcript.unlink(missing_ok=True)
                elif rows == 'cut':
                    self.transcript.write_text(json.dumps(record(HELLO)) + '\n' + json.dumps(record(HELLO))[:-9])
                else:
                    self.transcript.write_text(''.join(json.dumps(row) + '\n' for row in rows))
                self.assert_no_only(self.show('command_short_reason_120'))

    def test_only_this_process_lock_and_transcript_confirm_the_command(self):
        # B1391 r1 #2: a cached report of another conversation in the folder names a transcript that also waits on the
        # command; only the conversation whose presence lock agy holds now is the one on the screen.
        other = self.transcript_of('other-conversation')
        other.write_text(json.dumps(record(HELLO)) + '\n')
        self.waits_on(HELLO)
        self.assertEqual(self.show('command_short_reason_120')['answers']['approve'], 1)
        cases = {
            'pending conversation': lambda: self.entry.update(pending_conversation=True),
            'no lock held (cached report)': lambda: self.hold(),
            'the lock of another conversation': lambda: self.hold('other-conversation'),
            'two locks': lambda: self.hold(self.entry['thread'], 'other-conversation'),
            'the transcript of another conversation': lambda: self.entry.update(transcript=str(other)),
            'another process start': lambda: self.entry.update(process_start='499'),
        }
        entry = dict(self.entry)
        for label, change in cases.items():
            with self.subTest(case=label):
                self.entry.clear()
                self.entry.update(entry)
                self.hold(entry['thread'])
                change()
                shown = self.show('command_short_reason_120')
                self.assertEqual(shown['answers'], {'approve': None, 'reject': 2})
                self.assertEqual([option['id'] for option in shown['options']], [2])
                if label in ('pending conversation', 'the transcript of another conversation'):
                    # verify still accepts this pane: the server itself refuses Approve, not verify.
                    self.assertRegex(self.refused(shown, 'whole command', action='approve'), VERSION)

    def test_a_control_character_in_the_command_offers_only_no(self):
        # agy shows a newline or a tab in some other way; the card would not show what runs.
        for command in ('echo a\necho b', 'echo a\tb', 'echo a\rb'):
            with self.subTest(command=repr(command)):
                text = screen('command_short_120').replace('   curl --version', '   ' + ' '.join(command.split()), 1)
                self.waits_on(command)
                self.assert_no_only(self.show('command_short_120', text))
        # A format character shows as nothing on the card but is part of the command: the same text on screen still
        # gets no Approve.
        for command in ('echo a​b', 'echo ‮gnp.exe'):
            with self.subTest(command=repr(command)):
                self.waits_on(command)
                self.assert_no_only(self.show('command_short_120', screen('command_short_120').replace(
                    '   curl --version', '   ' + command, 1)))

    def test_a_short_pane_without_the_title_offers_only_no(self):
        # 14 rows: agy drops the "Command" title, so Tether cannot see where the request starts.
        self.waits_on(HELLO)
        text = screen('command_short_reason_120')
        cut = re.sub(r'(?s)\A.*?\nCommand\n', '', text, count=1)
        self.assertTrue(cut.startswith('─' * 10))
        self.assert_no_only(self.show('command_short_reason_120', cut))
        # B1391 r1 #4: without the title, only the rule on the top row is the layout agy draws.
        self.assert_read_only(self.show('command_short_reason_120', '\n' + cut))

    def test_no_raw_key_answers_the_chooser(self):
        # B1391 r1 #3: a raw key carries no approval id, so it could answer a command that replaced the one on the card.
        self.waits_on(HELLO)
        for name, text in (('approvable', screen('command_short_reason_120')),
                           ('No only', screen('command_short_reason_50')),
                           ('unknown variant', UNKNOWN['unknown footer hint'](screen('command_short_reason_120')))):
            with self.subTest(card=name):
                shown = self.show('command_short_reason_120', text)
                self.assertEqual(shown['screenKeys'], [])
                self.assert_keys_refused()
        self.assertEqual(self.keys, [])

    def test_an_unknown_screen_takes_no_key(self):
        self.waits_on(HELLO)
        for label, change in UNKNOWN.items():
            for name in ('command_short_reason_120', 'command_short_reason_50'):
                text = change(screen(name))
                if text == screen(name):
                    continue  # the 50-column footer is cut at the edge: its hint changes do not apply
                with self.subTest(change=label, name=name):
                    self.assert_read_only(self.show(name, text))

    def test_each_variant_applies_to_the_120_column_capture(self):
        for label, change in UNKNOWN.items():
            with self.subTest(change=label):
                self.assertNotEqual(change(screen('command_short_reason_120')), screen('command_short_reason_120'))

    def test_a_change_before_the_key_sends_nothing(self):
        # Each key reads the screen and the transcript again; the answer needs the same chooser and the same command.
        for label in ('unknown footer hint', 'line after the status'):
            with self.subTest(change=label):
                self.waits_on(HELLO)
                shown = self.show('command_short_reason_120')
                self.captures, self.changes = 0, {KEY_LOOK: UNKNOWN[label], KEY_RECHECK: UNKNOWN[label]}
                self.refused(shown, action='approve')
                self.changes = {}

        def new_command(text):
            self.waits_on(HELLO.replace('hello', 'bye'))
            return text
        self.waits_on(HELLO)
        shown = self.show('command_short_reason_120')
        self.captures, self.changes = 0, {KEY_LOOK: new_command}
        self.refused(shown, action='approve')

    def test_a_mode_change_before_the_key_sends_nothing(self):
        # B1391 r1 #4 (checklist R8): agy redraws the status row when the mode changes; a known mode is still a change.
        self.waits_on(HELLO)
        self.assertTrue(self.show('command_short_reason_120', accept_edits(screen('command_short_reason_120')))['actionable'])
        for answer in ({'action': 'approve'}, {'choice': 2}):
            with self.subTest(answer=answer):
                shown = self.show('command_short_reason_120')
                self.captures, self.changes = 0, {KEY_LOOK: accept_edits, KEY_RECHECK: accept_edits}
                self.refused(shown, **answer)
                self.changes = {}

    def test_the_screen_is_read_again_after_the_transcript(self):
        # B1391 r1 #1: the transcript and process reads take time; the cursor or the command can change meanwhile. The
        # read after them is the last step before the key.
        self.waits_on(HELLO)
        changes = {'the cursor moved': after_down,
                   'the command changed': lambda text: text.replace("'echo hello'", "'echo bye'", 1)}
        for label, change in changes.items():
            with self.subTest(change=label):
                shown = self.show('command_short_reason_120')
                self.captures, self.changes = 0, {KEY_RECHECK: change}
                self.assertRegex(self.refused(shown, 'changed while Tether', action='approve'), VERSION)
                self.changes = {}

    def test_arrows_start_where_the_card_read_the_cursor(self):
        # B1391 r1 #1: Down from row 2 does not reach the row the card offers.
        self.waits_on(HELLO)
        shown = self.show('command_short_reason_120')
        self.captures, self.changes = 0, {KEY_LOOK: after_down, KEY_RECHECK: after_down}
        self.refused(shown, choice=2)

    def test_every_refusal_names_the_version_this_tab_runs(self):
        # B1391 r1 #7: Tether knows this question from 1.5.30; a refusal on another version names both.
        self.entry['agent_version'] = '1.5.31'
        self.waits_on(HELLO)
        shown = self.show('command_short_reason_50')
        messages = [self.refused(shown, 'whole command', action='approve')]
        for key in ('1', 'Enter'):
            with self.assertRaises(RuntimeError) as caught:
                terminal.require_antigravity_key_screen(self.entry, key, run=self.run_tmux)
            messages.append(str(caught.exception))
        shown = self.show('command_short_reason_120')
        self.captures, self.changes = 0, {KEY_RECHECK: after_down}
        messages.append(self.refused(shown, 'changed while Tether', action='approve'))
        shown = self.show('command_short_reason_120')
        self.captures, self.changes = 0, {KEY_LOOK: accept_edits, KEY_RECHECK: accept_edits}
        messages.append(self.refused(shown, choice=2))
        self.changes = {}
        messages.append(self.refused(self.show('command_short_reason_120', UNKNOWN['third row'](
            screen('command_short_reason_120'))), action='approve'))
        for message in messages:
            with self.subTest(message=message):
                self.assertRegex(message, VERSION)
                self.assertIn('1.5.31', message)
                self.assertNotIn(terminal.AGY_CHECKED_VERSION, message)

    def test_rows_that_look_like_a_request_keep_the_earlier_rows(self):
        # The card used to start at the last row that begins with "Command" or "$ ": a wrapped reason row hid the rows
        # above it.
        self.waits_on(HELLO)
        for start in ('Command', '$ '):
            with self.subTest(start=start):
                text = screen('command_short_reason_120').replace('\nnot created or started', f'\n{start}not created', 1)
                shown = self.show('command_short_reason_120', text)
                self.assertTrue(shown['text'].startswith('Reason: The command sends keystrokes'), shown['text'])
                self.assertIn(f'{start}not created', shown['text'])

    def track(self, stack, name, wrong_row=None, at_call=None):
        """Log each read, capture and key in self.events. At the read call number at_call, the user moves the cursor to
        wrong_row while the read runs. Each key event carries the row the cursor was on."""
        self.events, self.cursor, calls = [], 0, {}

        def wrap(module, attr):
            original = getattr(module, attr)

            def read(*args, **kwargs):
                calls[attr] = calls.get(attr, 0) + 1
                self.events.append(attr)
                if wrong_row is not None and (attr, calls[attr]) == at_call:
                    self.cursor = wrong_row
                return original(*args, **kwargs)
            return patch.object(module, attr, read)
        for module, attr in READS:
            stack.enter_context(wrap(module, attr))
        text = screen(name)
        self.frames = [text, after_down(text)]
        return calls

    def run_tmux(self, command, **kwargs):
        if getattr(self, 'events', None) is not None and command[1] in ('capture-pane', 'send-keys'):
            if command[1] == 'capture-pane':
                self.events.append('capture')
                return SimpleNamespace(stdout=self.frames[self.cursor])
            key = command[-1]
            self.events.append(('key', key, self.cursor))
            self.keys.append(key)
            self.cursor = min(self.cursor + 1, 1) if key == 'Down' else max(self.cursor - 1, 0) if key == 'Up' else self.cursor
            return None
        if command[1] == 'display-message':
            return SimpleNamespace(stdout='12\tagy\t0\n')
        return super().run_tmux(command, **kwargs)

    def answer_tracked(self, name, answer, *, wrong_row=None, at_call=None):
        """Answer the card for screen name and return the read counts, the events and the refusal (None: answered)."""
        # The card's id, as live_status reads it: bound to the transcript record (B1360 r3 #1).
        shown = terminal.agy_confirm_command(self.entry, terminal.approval(screen(name), agent='antigravity'))
        with ExitStack() as stack:
            calls = self.track(stack, name, wrong_row, at_call)
            self.keys.clear()
            identity = approval_identity.observe(self.entry, shown['id'])
            self.events.clear()
            try:
                terminal.respond_approval(self.entry, identity, run=self.run_tmux, **answer)
                error = None
            except RuntimeError as caught:
                error = str(caught)
            events, self.events = self.events, None
            return dict(calls), events, error

    def test_a_capture_is_the_last_step_before_each_key(self):
        # B1391 r2 #1: every lock, identity, transcript and process read comes before the last capture, never between
        # it and the key.
        for name, command in (('command_short_reason_120', HELLO), ('command_short_50', CURL)):
            for answer, keys in (({'action': 'approve'}, ['Enter']), ({'choice': 2}, ['Down', 'Enter'])):
                with self.subTest(name=name, answer=answer):
                    self.waits_on(command)
                    _, events, error = self.answer_tracked(name, answer)
                    self.assertIsNone(error)
                    self.assertEqual(self.keys, keys)
                    for at, event in enumerate(events):
                        if isinstance(event, tuple):
                            self.assertEqual(events[at - 1], 'capture', events[:at + 1])
                            last = max(i for i in range(at - 1) if events[i] == 'capture')
                            self.assertIn('observe', events[last:at - 1])
                            self.assertIn('owned_transcript', events[last:at - 1])

    def test_a_cursor_move_during_any_read_sends_no_key_on_the_wrong_row(self):
        # B1391 r2 #1: the reviewer moved the cursor back to Yes while Tether read the identity; No then pressed Enter
        # on Yes. Here the cursor moves during each call of each read, in turn, at 50 and 120 columns.
        for name, command in (('command_short_reason_120', HELLO), ('command_short_50', CURL)):
            for answer, target in (({'action': 'approve'}, 0), ({'choice': 2}, 1)):
                self.waits_on(command)
                calls, _, _ = self.answer_tracked(name, answer)
                refused = 0
                for attr, count in calls.items():
                    for number in range(1, count + 1):
                        with self.subTest(name=name, answer=answer, read=attr, call=number):
                            self.waits_on(command)
                            _, events, error = self.answer_tracked(name, answer, wrong_row=1 - target,
                                                                   at_call=(attr, number))
                            enters = [event for event in events if isinstance(event, tuple) and event[1] == 'Enter']
                            self.assertTrue(all(row == target for _, _, row in enters), events)
                            refused += error is not None
                            if attr == 'observe' and number == calls['observe']:
                                self.assertIsNotNone(error)  # the reviewer's case: the last identity read
                                self.assertNotIn('Enter', self.keys)
                self.assertGreater(refused, 0)

    def test_a_mode_change_after_the_card_refuses(self):
        # B1391 r2 #2: the reviewer showed the card in auto mode, switched agy to accept-edits and sent the shown id.
        self.waits_on(HELLO)
        for name in ('command_short_reason_120', 'command_short_review_120'):
            for answer in ({'action': 'approve'}, {'choice': 1}, {'choice': 2}):
                with self.subTest(name=name, answer=answer):
                    shown = self.show(name)
                    self.captures, self.changes = 0, {number: accept_edits for number in range(1, 40)}
                    self.assertRegex(self.refused(shown, **answer), VERSION)
                    self.changes = {}

    def test_the_id_binds_the_whole_chooser_but_the_cursor(self):
        # B1391 r2 #2: the question, the rows, the footer and the status row with its mode; only the cursor is left out.
        text = screen('command_short_reason_120')
        def card(changed):
            return terminal.approval(changed, agent='antigravity')['id']
        self.assertEqual(card(after_down(text)), card(text))
        changes = {'mode': accept_edits,
                   'model': lambda t: with_status(t, 'auto · Gemini 4 Neon · high'),
                   'footer': lambda t: t.replace('ctrl+g edit/expand command', 'ctrl+g edit/expand command · ctrl+r Review', 1),
                   'reason': lambda t: t.replace('Reason: The command', 'Reason: This command', 1)}
        for label, change in changes.items():
            with self.subTest(change=label):
                self.assertNotEqual(change(text), text)
                self.assertNotEqual(card(change(text)), card(text))

    def test_a_chooser_with_unknown_rows_names_agy_1_5_30(self):
        # B1391 r2 #4: rows the parser does not know give no card; each refusal still names the version agy 1.5.30
        # drew, never the agy_screen_changed note of the 4-row chooser.
        self.waits_on(HELLO)
        for name in ('command_short_reason_120', 'command_short_reason_50', 'command_short_50'):
            for row in ('Decline', 'Stop', 'No, cancel and stop'):
                with self.subTest(name=name, row=row):
                    text = screen(name).replace('No, cancel', row, 1)
                    self.assertNotEqual(text, screen(name))
                    self.frames, self.captures = [text, after_down(text)], 0
                    for answer in ({'action': 'approve'}, {'choice': 2}):
                        self.assertRegex(self.refused({'id': 'shown-before-the-change'}, **answer), VERSION)
                    self.assert_keys_refused()

    def test_without_a_version_report_the_note_says_the_version_is_unknown(self):
        # B1391 r2 #4: raw Enter with no version report named no version.
        self.entry.pop('agent_version')
        self.waits_on(HELLO)
        unknown = r'version of this tab is unknown\. Tether checked this question on Antigravity CLI 1\.5\.30\.$'
        for name, change in (('command_short_reason_120', None), ('command_short_reason_50', None),
                             ('command_short_reason_120', lambda t: t.replace('No, cancel', 'Decline', 1))):
            with self.subTest(name=name, changed=bool(change)):
                text = change(screen(name)) if change else screen(name)
                self.frames, self.captures = [text, after_down(text)], 0
                for key in ('Enter', '1', 'Escape'):
                    with self.assertRaisesRegex(RuntimeError, unknown):
                        terminal.require_antigravity_key_screen(self.entry, key, run=self.run_tmux)
                self.refused({'id': 'shown-before-the-change'}, unknown, action='approve')
        shown = self.show('command_short_reason_50')
        self.refused(shown, unknown, action='approve')

    def test_enter_needs_the_cursor_on_the_chosen_row(self):
        # B1391 r1 backlog #6: after Down reached No, the cursor moved back to Yes before Enter. The id leaves out the
        # cursor, so only the Enter look's cursor check stops it. Captures: first look 1-2, Down look 3-4, the look
        # that confirms the cursor 5-6, the Enter look 7-8.
        self.waits_on(HELLO)
        shown = self.show('command_short_reason_120')
        self.captures, self.changes = 0, {7: cursor_on_row_one, 8: cursor_on_row_one}
        self.keys.clear()
        with self.assertRaisesRegex(RuntimeError, VERSION):
            terminal.respond_approval(self.entry, shown['id'], choice=2, run=self.run_tmux)
        self.assertEqual(self.keys, ['Down'])

    def test_a_control_character_the_screen_also_shows_offers_only_no(self):
        # B1391 r1 backlog #6: a C0 or C1 control character the card and the transcript both hold; only the Cc check
        # stops Approve.
        for command in ('echo a\x7fb', 'echo a\x1bb', 'echo a\x9bb'):
            with self.subTest(command=repr(command)):
                text = screen('command_short_120').replace('   curl --version', '   ' + command, 1)
                self.waits_on(command)
                shown = self.show('command_short_120', text)
                self.assertIn(command, shown['text'])
                self.assert_no_only(shown)

    def test_each_look_reads_the_transcript_again(self):
        # B1391 r1 backlog #6: after the first look, the transcript stops confirming the command; the screen stays the
        # same. The new transcript keeps its inode, size and time, so the identity anchor does not see the change: only
        # the transcript read of the key look stops Approve.
        def ran(text):
            info = self.transcript.stat()
            self.waits_on(HELLO.replace('hello', 'jello'))
            self.assertEqual(self.transcript.stat().st_size, info.st_size)
            os.utime(self.transcript, ns=(info.st_atime_ns, info.st_mtime_ns))
            return text
        for number in (2, KEY_LOOK):
            with self.subTest(capture=number):
                self.waits_on(HELLO)
                shown = self.show('command_short_reason_120')
                self.captures, self.changes = 0, {number: ran}
                self.refused(shown, action='approve')
                self.changes = {}

    def test_the_four_row_command_chooser_is_unchanged(self):
        self.waits_on('sleep 2')
        shown = self.show('command_120')
        self.assertEqual(shown['answers'], {'approve': 1, 'reject': 4})
        self.assertEqual(len(shown['options']), 4)
        self.assertEqual(shown['screenKeys'], [])  # B1415: no raw key on an agy chooser
        self.assertNotIn('showWhole', shown)
        terminal.respond_approval(self.entry, shown['id'], action='approve', run=self.run_tmux)
        self.assertEqual(self.keys, ['Enter'])

    def test_a_change_that_reverts_sends_no_more_keys(self):
        # Review r2 #2 for B1391's Down, Enter: a one-capture change that the next capture undoes refuses at each
        # capture, at 50 and 120 columns.
        changes = {'footer': lambda text: text.replace('esc to cancel', 'esc to CANCEL', 1),
                   'command': lambda text: text.replace('curl --version', 'curl --verbose', 1).replace(
                       "'echo hello'", "'echo bye  '", 1)}
        for name in ('command_short_reason_120', 'command_short_50'):
            self.waits_on(ONE_ROW[name])
            self.assertIn('esc to cancel', screen(name))
            shown = self.show(name)
            self.captures = 0
            terminal.respond_approval(self.entry, shown['id'], choice=2, run=self.run_tmux)
            self.assertEqual(self.keys, ['Down', 'Enter'])
            total = self.captures
            for at in range(1, total + 1):
                for label, change in changes.items():
                    with self.subTest(name=name, capture=at, change=label):
                        shown = self.show(name)
                        self.captures, self.changes = 0, {at: change}
                        with self.assertRaisesRegex(RuntimeError, VERSION):
                            terminal.respond_approval(self.entry, shown['id'], choice=2, run=self.run_tmux)
                        self.assertNotIn('Enter', self.keys)
                        self.changes = {}

    def test_a_call_written_while_the_card_is_read_gets_no_answer(self):
        # Review r2 #1 and #4 for B1391: agy writes the next call of the same command between Tether's transcript read
        # and approval_identity's stat. Approve and No of that card refuse.
        real = antigravity.read_last_record

        def read(path):
            snapshot = real(path)
            with open(self.transcript, 'a') as log:
                log.write(json.dumps({'type': 'GENERIC', 'content': 'hello'}) + '\n' + json.dumps(record(HELLO)) + '\n')
            return snapshot
        for answer in ({'choice': 2}, {'action': 'approve'}):
            with self.subTest(answer=answer):
                self.waits_on(HELLO)
                with patch.object(antigravity, 'read_last_record', read):
                    old = self.show('command_short_reason_120')
                self.refused(old, **answer)

    def test_an_old_no_does_not_answer_the_next_call(self):
        # Review r2 #4: with the transcript readable, No binds to the run_command record; the next call of the same
        # command draws the same screen but has another record.
        for answer in ({'choice': 2}, {'action': 'approve'}):
            with self.subTest(answer=answer):
                self.waits_on(HELLO)
                old = self.show('command_short_reason_120')
                with open(self.transcript, 'a') as log:
                    log.write(json.dumps({'type': 'GENERIC', 'content': 'hello'}) + '\n' + json.dumps(record(HELLO)) + '\n')
                self.refused(old, **answer)
                new = self.show('command_short_reason_120')
                self.assertNotEqual(new['id'], old['id'])


class PendingCommandTests(ChooserHarness):
    def test_reads_the_last_record_only(self):
        path = self.cache / 'transcript.jsonl'
        path.write_text(json.dumps(record(HELLO)) + '\n')
        self.assertEqual(antigravity.pending_command(antigravity.read_last_record(path)), HELLO)
        path.write_text(json.dumps(record(HELLO)) + '\n' + json.dumps({'type': 'USER_INPUT'}) + '\n')
        self.assertIsNone(antigravity.pending_command(antigravity.read_last_record(path)))
        self.assertIsNone(antigravity.pending_command(None))
        self.assertIsNone(antigravity.read_last_record(self.cache / 'missing.jsonl'))

    def test_the_same_record_at_a_new_offset_has_another_anchor(self):
        # Review r2 #1: two calls with the same arguments can write the same bytes; the offset tells them apart.
        path = self.cache / 'transcript.jsonl'
        path.write_text(json.dumps(record(HELLO)) + '\n')
        first = antigravity.read_last_record(path)
        with open(path, 'a') as log:
            log.write(json.dumps(record(HELLO)) + '\n')
        second = antigravity.read_last_record(path)
        self.assertEqual(first['record'], second['record'])
        self.assertNotEqual(first['anchor'], second['anchor'])

    def test_a_write_during_the_read_gives_no_snapshot(self):
        # Review r2 #1: agy appends while Tether reads; the size after the read differs, so no proof and no id.
        path = self.cache / 'transcript.jsonl'
        path.write_text(json.dumps(record(HELLO)) + '\n')
        real, seen = os.fstat, []

        def fstat(fd):
            stat = real(fd)
            seen.append(stat)
            if len(seen) == 1:
                return stat
            return SimpleNamespace(st_dev=stat.st_dev, st_ino=stat.st_ino, st_size=stat.st_size + 1,
                                   st_mtime_ns=stat.st_mtime_ns)
        with patch.object(antigravity.os, 'fstat', fstat):
            self.assertIsNone(antigravity.read_last_record(path))
        self.assertIsNotNone(antigravity.read_last_record(path))

    def test_a_long_record_is_read_whole(self):
        path = self.cache / 'transcript.jsonl'
        command = 'echo ' + 'y' * (3 << 20)
        path.write_text(json.dumps({'type': 'USER_INPUT'}) + '\n' + json.dumps(record(command)) + '\n')
        self.assertEqual(antigravity.pending_command(antigravity.read_last_record(path)), command)


if __name__ == '__main__':
    import unittest
    unittest.main()

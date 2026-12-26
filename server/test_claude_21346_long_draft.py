"""Claude 2.1.346 long and multi-paragraph drafts (B1423). Real captures: fixtures/claude_2.1.346_long_draft/."""
import unittest_isolated  # noqa: F401
import json
import os
import pwd
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from own_time import own_time
import codex_wrap
import injected_prompts
import terminal_input as terminal

FIXTURES = Path(__file__).parent / 'fixtures' / 'claude_2.1.346_long_draft'
THREAD = 'd0e1f2a3-4b5c-6d7e-8f9a-0b1c2d3e4f5a'

INLINE_FIXTURES = (
    'phone_trailing_space_3para',
    'trailing_space_before_nl',
    'trailing_space_overflow_nl',
    'space_only_blank_line',
    'double_space_at_wrap',
    'full_row_multi_space_carry',
    'full_row_space_full_word',
    'tab_inline',
    'tab_at_wrap',
)

COLLAPSED_FIXTURES = (
    'pasted_1_line',
    'pasted_2_lines',
    'pasted_tab_threshold',
)


def load_ansi(name):
    return (FIXTURES / f'{name}.ansi').read_text()


def load_msg(name):
    return (FIXTURES / f'{name}.msg').read_text()


class FakeClaudePane:
    """Replay real Claude 2.1.346 screens around paste-buffer and Enter."""

    def __init__(self, after_paste, *, after_enter=None, on_enter=None, clients='', stamp=None, failing=()):
        self.empty = load_ansi('empty')
        self.after_paste = [after_paste] if isinstance(after_paste, str) else list(after_paste)
        self.after_enter = after_enter if after_enter is not None else self.empty
        self.on_enter = on_enter
        self.clients = clients
        # stamp=None simulates real tmux (unset until set-option -p -o sets it); stamp='' simulates missing stamp.
        self.stamp = stamp
        self.strict_empty_stamp = stamp == ''
        self.failing = failing
        self.pasted = []
        self.post_paste_captures = 0
        self.enters = 0

    def run(self, command, **kwargs):
        action = command[1]
        if action in self.failing:
            raise subprocess.CalledProcessError(1, command, '', 'no server')
        if action == 'load-buffer':
            return Mock(stdout='', stderr='')
        if action == 'set-option':
            if not self.strict_empty_stamp and self.stamp is None and command[-2] == terminal.TYPED_STAMP:
                self.stamp = command[-1] + '\n'
            return Mock(stdout='', stderr='')
        if action == 'paste-buffer':
            self.pasted.append(command)
            return Mock(stdout='', stderr='')
        if action == 'send-keys' and command[-1] == 'Enter':
            self.enters += 1
            if self.on_enter is not None:
                self.on_enter()
            return Mock(stdout='', stderr='')
        if action == 'capture-pane':
            if self.enters:
                return Mock(stdout=self.after_enter, stderr='')
            if self.pasted:
                idx = min(self.post_paste_captures, len(self.after_paste) - 1)
                self.post_paste_captures += 1
                return Mock(stdout=self.after_paste[idx], stderr='')
            return Mock(stdout=self.empty, stderr='')
        if action == 'display-message':
            return Mock(stdout='0\t\n', stderr='')
        if action == 'show-options':
            return Mock(stdout='' if self.stamp is None else self.stamp, stderr='')
        if action == 'list-clients':
            return Mock(stdout=self.clients, stderr='')
        return Mock(stdout='', stderr='')


class Claude21346LongDraftTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.transcript = directory / 'transcript.jsonl'
        self.transcript.write_text('')
        self.entry = {
            'id': '%2052',
            'agent': 'claude',
            'agent_version': '2.1.346',
            'thread': THREAD,
            'transcript': self.transcript,
        }
        self.enterContext(patch.object(terminal, 'verify'))
        self.enterContext(patch.object(terminal.time, 'sleep'))

    def read_draft(self, ansi):
        with patch.object(terminal, 'capture', return_value=ansi):
            return terminal.prompt_draft(self.entry)

    def append_record(self, record):
        with self.transcript.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(record) + '\n')

    def append_user_record(self, text, *, wrapped=True, queued=False, session_id=THREAD, extra=None):
        if wrapped:
            text = f'\n\n<pasted_content id="a1b2">\n{text}\n</pasted_content id="a1b2">\n'
        stamp = '2099-01-01T12:00:00.000Z'
        if queued:
            record = {'type': 'queue-operation', 'operation': 'enqueue', 'content': text, 'timestamp': stamp}
        else:
            record = {'type': 'user', 'timestamp': stamp, 'message': {'role': 'user', 'content': text}}
        if session_id is not None:
            record['sessionId'] = session_id
        if extra:
            record.update(extra)
        self.append_record(record)

    def test_real_inline_captures_match_and_submit(self):
        for name in INLINE_FIXTURES:
            with self.subTest(name=name):
                ansi = load_ansi(name)
                msg = load_msg(name)
                draft = self.read_draft(ansi)
                self.assertTrue(draft.complete)
                self.assertEqual(draft.width, 116)
                self.assertTrue(terminal._pending_draft(draft, msg))
                pane = FakeClaudePane(ansi)
                terminal.submit(self.entry, msg, pane.run)
                self.assertEqual(pane.enters, 1)

    def test_blanks_at_the_end_that_claude_does_not_draw_submit_once(self):
        # B1389: real 2.1.358 captures. Claude draws no cursor there, so the capture has no blank at the end.
        folder = FIXTURES.parent / 'claude_2.1.358_trailing_space'
        wrapped = (('word ' * 80)[:299].rstrip() + 'x' * 300)[:299]
        messages = {
            'one_row': 'Reply ok now', 'one_row_sp': 'Reply ok now ', 'one_row_sp3': 'Reply ok now   ', 'tab': 'Reply ok now\t',
            'two_lines_sp': 'First line\nSecond line ', 'nl_sp': 'Reply ok now\n ', 'wrapped_sp': wrapped + ' ',
            'at_wrap_sp': 'a' * 116 + ' ', 'before_wrap_sp': 'a' * 115 + ' ',
        }
        for name, message in messages.items():
            ansi = (folder / f'{name}.ansi').read_text()
            with self.subTest(name=name):
                pane = FakeClaudePane(ansi)
                terminal.submit(self.entry, message, pane.run)
                self.assertEqual(pane.enters, 1)
            for changed in (message + 'x', message.rstrip()[:-1] + ' ', message[1:], 'x' + message, message + '\n\nx'):
                with self.subTest(name=name, changed=changed[-20:]):
                    pane = FakeClaudePane(ansi)
                    with self.assertRaises(terminal.DraftUnverified):
                        terminal.submit(self.entry, changed, pane.run)
                    self.assertEqual(pane.enters, 0)

    def test_a_stash_that_draws_like_the_message_needs_a_transcript_record(self):
        # B1389 review r1: after Enter the box shows either the unsent message or the restored stash.
        ansi = (FIXTURES.parent / 'claude_2.1.358_trailing_space' / 'one_row_sp.ansi').read_text()
        for message, stash in (('Reply ok now ', 'Reply ok now'), ('Reply ok now', 'Reply ok now '),
                               ('Reply ok now\t', 'Reply ok now ')):
            for received in (False, True):
                with self.subTest(message=message, stash=stash, received=received):
                    self.transcript.write_text('')
                    record = (lambda: self.append_user_record('Reply ok now', wrapped=False)) if received else None
                    pane, proof = FakeClaudePane(ansi, after_enter=ansi, on_enter=record), {}
                    now = [100.0]
                    with own_time(terminal, monotonic=lambda: now[0], sleep=lambda seconds: now.append(now.pop() + seconds)):
                        if received:
                            terminal.submit(self.entry, message, pane.run, proof=proof, expected_restore=stash)
                        else:
                            with self.assertRaises(terminal.DeliveryUncertain):
                                terminal.submit(self.entry, message, pane.run, proof=proof, expected_restore=stash)
                    self.assertEqual((pane.enters, proof), (1, {'delivered': True} if received else {}))

    def test_the_transcript_confirms_a_prompt_without_its_trailing_blanks(self):
        for recorded, confirmed in (('Reply ok now', True), ('Reply ok', False), ('Reply ok now x', False)):
            with self.subTest(recorded=recorded):
                self.transcript.write_text('')
                anchor = injected_prompts.anchor(self.entry)
                self.append_user_record(recorded, wrapped=False)
                if confirmed:
                    self.assertEqual(terminal._confirm_transcript(self.entry, 'Reply ok now \n', anchor, budget=0), 'submitted')
                else:
                    with self.assertRaises(terminal.DeliveryUncertain):
                        terminal._confirm_transcript(self.entry, 'Reply ok now \n', anchor, budget=0)

    def test_real_inline_captures_reject_every_mismatch_with_no_enter(self):
        for name in INLINE_FIXTURES:
            ansi = load_ansi(name)
            msg = load_msg(name)
            mutations = {
                'extra suffix': msg + ' x',
                'altered first char': ('Z' if msg[0] != 'Z' else 'Y') + msg[1:],
            }
            if '\n\n' in msg:
                mutations['collapsed blank line'] = msg.replace('\n\n', '\n', 1)
            if '\n' in msg:
                mutations['extra blank line'] = msg.replace('\n', '\n\n', 1)
            if '\t' in msg:
                mutations['removed tab'] = msg.replace('\t', '', 1)
                if name == 'tab_inline':
                    mutations['single space instead of tab'] = msg.replace('\t', ' ', 1)
                    mutations['three spaces instead of tab'] = msg.replace('\t', '   ', 1)
            for label, altered in mutations.items():
                with self.subTest(name=name, mutation=label):
                    pane = FakeClaudePane(ansi)
                    with self.assertRaises(terminal.DraftUnverified):
                        terminal.submit(self.entry, altered, pane.run)
                    self.assertEqual(pane.enters, 0)

    def test_wrapped_continuation_row_must_not_carry_unexpected_leading_space(self):
        # Claude strips leading spaces on wrapped rows; a screen showing leading spaces on row 1 came from "\n  ...".
        ansi = load_ansi('double_space_at_wrap').replace('\n  nextword.', '\n    nextword.', 1)
        pane = FakeClaudePane(ansi)
        with self.assertRaises(terminal.DraftUnverified):
            terminal.submit(self.entry, load_msg('double_space_at_wrap'), pane.run)
        self.assertEqual(pane.enters, 0)

    def test_leading_spaces_after_newline_stay_strict(self):
        # Unlike wrapped rows, the first visual row of a logical line preserves leading spaces.
        indented = terminal._DraftRows(
            ['First line.', '  Indented.'], complete=True, height=40, width=116, claude_wrap=True)
        plain = terminal._DraftRows(
            ['First line.', 'Indented.'], complete=True, height=40, width=116, claude_wrap=True)
        self.assertTrue(terminal._pending_draft(indented, 'First line.\n  Indented.'))
        self.assertFalse(terminal._pending_draft(plain, 'First line.\n  Indented.'))
        self.assertFalse(terminal._pending_draft(indented, 'First line.\nIndented.'))

    def test_shell_mode_draft_requires_leading_bang(self):
        shell_draft = terminal._DraftRows(
            ['!echo hi'], complete=True, height=40, width=116, claude_wrap=True, claude_shell=True)
        self.assertTrue(terminal._pending_draft(shell_draft, '!echo hi'))
        self.assertFalse(terminal._pending_draft(shell_draft, 'xecho hi'))

    def test_trailing_space_overflow_requires_the_blank_visual_row(self):
        # 'a'*116 + ' \nSecond line.' wraps the trailing space onto its own blank visual row.
        msg = load_msg('trailing_space_overflow_nl')
        draft_without_blank = terminal._DraftRows(
            ['a' * 116, 'Second line.'], complete=True, height=40, width=116, claude_wrap=True)
        self.assertFalse(terminal._pending_draft(draft_without_blank, msg))
        draft_with_blank = terminal._DraftRows(
            ['a' * 116, '', 'Second line.'], complete=True, height=40, width=116, claude_wrap=True)
        self.assertTrue(terminal._pending_draft(draft_with_blank, msg))

    def test_full_row_multi_space_carry_rejects_wrong_wrap_point(self):
        # 'a'*116 + '  ' + 'b'*112 + ' cd' wraps 'cd' onto row 2; fitting 'cd' on row 1 must be refused.
        msg = load_msg('full_row_multi_space_carry')
        wrong = terminal._DraftRows(
            ['a' * 116, 'b' * 112 + ' cd'], complete=True, height=40, width=116, claude_wrap=True)
        self.assertFalse(terminal._pending_draft(wrong, msg))
        # Meanwhile 'b'*111 + ' cd' DOES fit (2 + 111 + 1 + 2 == 116).
        fits = 'a' * 116 + '  ' + 'b' * 111 + ' cd'
        ok_draft = terminal._DraftRows(
            ['a' * 116, 'b' * 111 + ' cd'], complete=True, height=40, width=116, claude_wrap=True)
        self.assertTrue(terminal._pending_draft(ok_draft, fits))

    def test_pasted_1_line_placeholder_is_detected_and_submitted(self):
        ansi = load_ansi('pasted_1_line')
        msg = load_msg('pasted_1_line')
        draft = self.read_draft(ansi)
        self.assertTrue(terminal._collapsed_draft(draft))
        self.assertFalse(terminal._input_draft_complete('claude', draft))
        self.assertFalse(terminal._pending_draft(draft, msg))
        self.assertTrue(terminal._long_draft('claude', draft, msg))
        pane = FakeClaudePane(ansi, on_enter=lambda: self.append_user_record(msg))
        terminal.submit(self.entry, msg, pane.run)
        self.assertEqual(pane.enters, 1)

    def test_pasted_placeholder_singular_plural_and_threshold_guards(self):
        msg_1nl = load_msg('pasted_1_line')
        msg_2nl = load_msg('pasted_2_lines')
        msg_0nl = 'x' * 850
        short_1nl = 'short line 1\nshort line 2'
        cases = (
            ('[Pasted text #11 +1 line]', msg_1nl, True),
            ('[Pasted text #11 +1 lines]', msg_1nl, False),
            ('[Pasted text #11]', msg_1nl, False),
            ('[Pasted text #11 +1 line]', short_1nl, False),
            ('[Pasted text #12 +2 lines]', msg_2nl, True),
            ('[Pasted text #12 +2 line]', msg_2nl, False),
            ('[Pasted text #12 +1 line]', msg_2nl, False),
            ('[Pasted text #13]', msg_0nl, True),
            ('[Pasted text #13 +0 line]', msg_0nl, False),
            ('[Pasted text #13 +0 lines]', msg_0nl, False),
        )
        for label, message, expected in cases:
            with self.subTest(label=label, nl=message.count('\n'), length=len(message)):
                draft = terminal._DraftRows([label], complete=True, height=40, width=116, claude_wrap=True)
                self.assertIs(terminal._long_draft('claude', draft, message), expected)

    def test_pasted_2_lines_and_tab_threshold_captures_submit(self):
        for name in ('pasted_2_lines', 'pasted_tab_threshold'):
            with self.subTest(name=name):
                ansi = load_ansi(name)
                msg = load_msg(name)
                draft = self.read_draft(ansi)
                self.assertTrue(terminal._long_draft('claude', draft, msg))
                transcript_text = msg.replace('\t', '    ')
                pane = FakeClaudePane(ansi, on_enter=lambda text=transcript_text: self.append_user_record(text))
                terminal.submit(self.entry, msg, pane.run)
                self.assertEqual(pane.enters, 1)

    def test_claude_tab_expansion_counts_toward_paste_collapse_threshold(self):
        # Measured live on Claude 2.1.346: 796 'a' + '\t' (800 expanded) stays inline; 797 'a' + '\t' (801) collapses.
        stays = 'a' * 796 + '\t'
        collapses = 'a' * 797 + '\t'
        self.assertFalse(terminal._paste_too_long('claude', '2.1.346', stays, [stays]))
        self.assertTrue(terminal._paste_too_long('claude', '2.1.346', collapses, [collapses]))
        self.assertFalse(terminal.needs_prompt_file(self.entry, stays))
        self.assertTrue(terminal.needs_prompt_file(self.entry, collapses))
        draft = self.read_draft(load_ansi('pasted_tab_threshold'))
        self.assertFalse(terminal._long_draft('claude', draft, stays))
        self.assertTrue(terminal._long_draft('claude', draft, collapses))

    def test_collapsed_claude_paste_with_tab_confirms_expanded_transcript_only(self):
        msg = 'Line 1\twith tab\nLine 2\nLine 3\nLine 4'
        ansi = load_ansi('pasted_2_lines').replace('+2 lines', '+3 lines')
        pane = FakeClaudePane(ansi, on_enter=lambda: self.append_user_record(msg.replace('\t', '    ')))
        terminal.submit(self.entry, msg, pane.run)
        self.assertEqual(pane.enters, 1)

        # Wrong text in transcript (1 space instead of 4) must still raise DeliveryUncertain.
        pane_bad = FakeClaudePane(ansi, on_enter=lambda: self.append_user_record(msg.replace('\t', ' ')))
        with self.assertRaises(terminal.DeliveryUncertain):
            terminal.submit(self.entry, msg, pane_bad.run)

    def test_collapsed_claude_paste_confirms_queue_enqueue_while_working(self):
        msg = load_msg('pasted_1_line')
        ansi = load_ansi('pasted_1_line')
        pane = FakeClaudePane(ansi, on_enter=lambda: self.append_user_record(msg, queued=True))
        delivery = terminal.submit(self.entry, msg, pane.run)
        self.assertEqual(pane.enters, 1)
        self.assertEqual(delivery, 'queued')

        # A non-matching enqueue must not confirm delivery.
        pane_bad = FakeClaudePane(ansi, on_enter=lambda: self.append_user_record(msg + ' edited', queued=True))
        clock = iter([0] * 7 + [6, 12])  # submit reads the clock 7 times up to the transcript check
        with patch.object(terminal.time, 'monotonic', side_effect=lambda: next(clock, 12)):
            with self.assertRaises(terminal.DeliveryUncertain):
                terminal.submit(self.entry, msg, pane_bad.run)

    def test_codex_and_antigravity_handle_the_same_message_class(self):
        for name in ('phone_trailing_space_3para', 'trailing_space_before_nl', 'space_only_blank_line',
                     'double_space_at_wrap', 'tab_inline'):
            msg = load_msg(name)
            with self.subTest(agent='codex', name=name):
                rows = [row.rstrip(' ') for row in codex_wrap.rows(msg, 117)]
                draft = terminal._DraftRows(rows, complete=True, height=40, width=117, exact_codex_wrap=True)
                self.assertTrue(terminal._pending_draft(draft, msg))
                self.assertFalse(terminal._pending_draft(draft, msg + ' x'))
            with self.subTest(agent='antigravity', name=name):
                first = ' '.join(msg.replace('\t', '    ').splitlines()[0].split())
                queue_row = f'▸ {first}{terminal.AGY_QUEUE_HINT}'
                self.assertTrue(terminal._antigravity_queue_matches(queue_row, msg))
                self.assertFalse(terminal._antigravity_queue_matches(f'▸ different{terminal.AGY_QUEUE_HINT}', msg))

    def test_mangled_placeholder_layouts_refuse_enter(self):
        # Round 1 finding #1: collapsed-paste verification must check exact placeholder layout, not strip all spaces.
        msg = load_msg('pasted_1_line')
        base = load_ansi('pasted_1_line')
        mangled_cases = {
            'space inside Pasted': '[Pas ted text #11 +1 line]',
            'space inside number': '[Pasted text #1 1 +1 line]',
            'double space': '[Pasted  text #11 +1 line]',
            'trailing space': '[Pasted text #11 +1 line] ',
            'leading space': ' [Pasted text #11 +1 line]',
            'split across rows in wide composer': '[Pasted text #11\n  +1 line]',
        }
        for label, bad in mangled_cases.items():
            with self.subTest(case=label):
                ansi = base.replace('[Pasted text #11 +1 line]', bad, 1)
                pane = FakeClaudePane(ansi, on_enter=lambda: self.append_user_record(msg))
                with self.assertRaises(terminal.DraftUnverified):
                    terminal.submit(self.entry, msg, pane.run)
                self.assertEqual(pane.enters, 0)
        # In a narrow 20-column composer, only Claude's actual wrap of the placeholder passes.
        wrapped_ok = terminal._DraftRows(
            ['[Pasted text #11 +1', 'line]'], complete=True, height=40, width=20, claude_wrap=True)
        wrapped_bad = terminal._DraftRows(
            ['[Pasted text #11', '+1 line]'], complete=True, height=40, width=20, claude_wrap=True)
        overwidth = terminal._DraftRows(
            ['[Pasted text #11 +1 line]'], complete=True, height=40, width=20, claude_wrap=True)
        shell_mode = terminal._DraftRows(
            ['[Pasted text #11 +1 line]'], complete=True, height=40, width=116, claude_wrap=True, claude_shell=True)
        self.assertTrue(terminal._long_draft('claude', wrapped_ok, msg))
        self.assertFalse(terminal._long_draft('claude', wrapped_bad, msg))
        self.assertFalse(terminal._long_draft('claude', overwidth, msg))
        self.assertFalse(terminal._long_draft('claude', shell_mode, msg))

    def test_claude_refuses_enter_after_intervening_typing(self):
        # Round 1 finding #1: reject typing that arrived between paste and Enter on both collapsed and inline drafts.
        now = 5000.5
        self.enterContext(own_time(terminal, sleep=lambda _: None, time=lambda: now))
        cases = (
            ('collapsed', load_ansi('pasted_1_line'), load_msg('pasted_1_line')),
            ('inline wrapped', load_ansi('phone_trailing_space_3para'), load_msg('phone_trailing_space_3para')),
        )
        for name, ansi, msg in cases:
            for reason, watch, expected_text in (
                    ('attached client same second', {'clients': '5000\t0\t1\n'}, 'typed in this terminal'),
                    ('attached client later second', {'clients': '5001\t0\t1\n'}, 'typed in this terminal'),
                    ('pane view stamp same second', {'stamp': '5000.0\n'}, 'typed in this terminal'),
                    ('pane view stamp later second', {'stamp': '5002.25\n'}, 'typed in this terminal'),
                    ('show-options failed', {'failing': ('show-options',)}, 'could not verify the full draft'),
                    ('list-clients failed', {'failing': ('list-clients',)}, 'could not verify the full draft'),
                    ('malformed clients', {'clients': 'bad\t0\t1\n'}, 'could not verify the full draft')):
                with self.subTest(draft=name, reason=reason):
                    pane = FakeClaudePane(ansi, on_enter=lambda m=msg: self.append_user_record(m), **watch)
                    with self.assertRaises(terminal.DraftUnverified) as raised:
                        terminal.submit(self.entry, msg, pane.run)
                    self.assertIn(expected_text, str(raised.exception))
                    self.assertEqual(pane.enters, 0)
        # Quiet pane (older activity, other window, control client) still submits cleanly.
        for label, watch in (
                ('older activity', {'clients': '4999\t0\t1\n', 'stamp': '4999.9\n'}),
                ('other window', {'clients': '5000\t0\t\n'}),
                ('control client', {'clients': '5000\t1\t1\n'})):
            with self.subTest(quiet=label):
                msg = load_msg('pasted_1_line')
                pane = FakeClaudePane(load_ansi('pasted_1_line'),
                                      on_enter=lambda m=msg: self.append_user_record(m), **watch)
                terminal.submit(self.entry, msg, pane.run)
                self.assertEqual(pane.enters, 1)

    def test_collapsed_paste_requires_activity_stamp_and_stable_placeholder(self):
        # Round 2 finding #1: missing activity stamp or a placeholder #N change between captures refuses Enter
        # (never falling back to transcript confirmation after Enter).
        now = 5000.5
        self.enterContext(own_time(terminal, sleep=lambda _: None, time=lambda: now))
        ansi11 = load_ansi('pasted_1_line')
        ansi12 = ansi11.replace('#11', '#12', 1)
        other_msg = 'x' * 410 + '\n' + 'y' * 410
        real_msg = load_msg('pasted_1_line')

        # Missing activity stamp (stamp='', no clients, no failing commands): NO other reason to refuse.
        for label, msg in (('different 821-char 1-nl, no stamp', other_msg),
                           ('matching message, no stamp', real_msg)):
            with self.subTest(case=label):
                pane = FakeClaudePane(ansi11, stamp='', clients='',
                                      on_enter=lambda m=msg: self.append_user_record(m))
                with self.assertRaises(terminal.DraftUnverified):
                    terminal.submit(self.entry, msg, pane.run)
                self.assertEqual(pane.enters, 0)

        # Placeholder changing #11 -> #12, or missing/other text in first capture (even with valid quiet stamp).
        other_draft = load_ansi('empty').replace('❯\xa0', '❯\xa0other typed text', 1)
        for label, frames in (
                ('placeholder #11 changed to #12', [ansi11, ansi12]),
                ('other text then #11', [other_draft, ansi11])):
            with self.subTest(case=label):
                pane = FakeClaudePane(frames, stamp='0\n', clients='',
                                      on_enter=lambda: self.append_user_record(real_msg))
                with self.assertRaises(terminal.DraftUnverified):
                    terminal.submit(self.entry, real_msg, pane.run)
                self.assertEqual(pane.enters, 0)

        # Empty first capture (timed out wait_for_draft) then #11 on second capture also refuses.
        late = terminal.PASTE_BUDGET + .05
        clock = iter([0.0, 0.0])
        with patch.object(terminal.time, 'monotonic', side_effect=lambda: next(clock, late)):
            pane_late = FakeClaudePane([load_ansi('empty'), ansi11], stamp='0\n', clients='',
                                       on_enter=lambda: self.append_user_record(real_msg))
            with self.assertRaises(terminal.DraftUnverified):
                terminal.submit(self.entry, real_msg, pane_late.run)
            self.assertEqual(pane_late.enters, 0)

        # If set-option fails, refuse before pasting.
        pane_fail = FakeClaudePane(ansi11, failing=('set-option',))
        with self.assertRaises(subprocess.CalledProcessError):
            terminal.submit(self.entry, real_msg, pane_fail.run)
        self.assertEqual(pane_fail.pasted, [])
        self.assertEqual(pane_fail.enters, 0)

    def test_overwidth_or_missing_width_refuses_wrap_verification(self):
        # Round 1 finding #2 & Round 2 finding #3: an overwidth row must never pass wrap verification.
        msg = 'a' * 112 + '\t' + 'X'
        # 112 + 4 + 1 = 117 columns in a 116-column composer: wrap model puts X on row 2.
        overwidth_row = 'a' * 112 + '    X'
        ansi_bad = load_ansi('empty').replace('❯\xa0', f'❯\xa0{overwidth_row}', 1)
        draft_bad = self.read_draft(ansi_bad)
        self.assertEqual(draft_bad.width, 116)
        self.assertFalse(terminal._pending_draft(draft_bad, msg))
        pane = FakeClaudePane(ansi_bad)
        with self.assertRaises(terminal.DraftUnverified):
            terminal.submit(self.entry, msg, pane.run)
        self.assertEqual(pane.enters, 0)
        # 2-column CJK char in a 1-column composer: _claude_wrap_line('界', 1) returns ['界'], so only the
        # explicit overwidth check rejects it (Round 2 finding #3).
        wide_in_one = terminal._DraftRows(['界'], complete=True, height=40, width=1, claude_wrap=True)
        self.assertFalse(terminal._pending_draft(wide_in_one, '界'))
        # The true wrapped layout passes.
        wrapped_ok = terminal._DraftRows(['a' * 112, 'X'], complete=True, height=40, width=116, claude_wrap=True)
        self.assertTrue(terminal._pending_draft(wrapped_ok, msg))
        # Missing or non-positive composer width also refuses.
        for bad_width in (None, 0, -1):
            with self.subTest(width=bad_width):
                draft = terminal._DraftRows(['hello'], complete=True, height=40, width=bad_width, claude_wrap=True)
                self.assertFalse(terminal._pending_draft(draft, 'hello'))

    def test_queue_confirmation_requires_selected_conversation_and_rejects_background_notices(self):
        # Round 1 finding #3 & Round 2 findings #2, #3: EVERY confirmation path (queue-operation, queued_command
        # attachment, user, <bash-input>) must match entry['thread'] and pass human-origin / background checks.
        msg = load_msg('pasted_1_line')
        ansi = load_ansi('pasted_1_line')
        stamp = '2099-01-01T12:00:00.000Z'
        notice = (
            '<task-notification>\n'
            '<task-id>b00000001</task-id>\n'
            '<status>completed</status>\n'
            '<summary>' + 'word ' * 170 + '</summary>\n'
            '</task-notification>'
        )
        notice_ansi = load_ansi('pasted_2_lines').replace('+2 lines', f'+{notice.count(chr(10))} lines')

        def append_attachment(prompt, *, session_id=THREAD, extra_att=None, extra_top=None):
            att = {'type': 'queued_command', 'prompt': prompt}
            if extra_att:
                att.update(extra_att)
            rec = {'type': 'attachment', 'timestamp': stamp, 'attachment': att}
            if session_id is not None:
                rec['sessionId'] = session_id
            if extra_top:
                rec.update(extra_top)
            self.append_record(rec)

        def peer_enqueue_then_peer_attachment():
            self.append_user_record(msg, wrapped=False, queued=True, session_id=THREAD,
                                    extra={'origin': {'kind': 'peer'}})
            append_attachment(msg, session_id=THREAD,
                              extra_att={'origin': {'kind': 'peer'}, 'humanTurn': False})

        def unsessioned_enqueue_then_attachment():
            self.append_user_record(msg, wrapped=False, queued=True, session_id=None)
            append_attachment(msg, session_id=None)

        rejected = (
            ('other sessionId', self.entry, ansi, msg,
             lambda: self.append_user_record(msg, wrapped=False, queued=True, session_id='other-thread')),
            ('missing sessionId', self.entry, ansi, msg,
             lambda: self.append_user_record(msg, wrapped=False, queued=True, session_id=None)),
            ('missing entry thread', {k: v for k, v in self.entry.items() if k != 'thread'}, ansi, msg,
             lambda: self.append_user_record(msg, wrapped=False, queued=True, session_id=THREAD)),
            ('thread None and missing sessionId', dict(self.entry, thread=None), ansi, msg,
             lambda: self.append_user_record(msg, wrapped=False, queued=True, session_id=None)),
            ('automatic task notification identical text', self.entry, notice_ansi, notice,
             lambda: self.append_user_record(notice, wrapped=False, queued=True, session_id=THREAD)),
            ('origin task-notification', self.entry, ansi, msg,
             lambda: self.append_user_record(msg, wrapped=False, queued=True, session_id=THREAD,
                                             extra={'origin': {'kind': 'task-notification'}})),
            ('origin peer', self.entry, ansi, msg,
             lambda: self.append_user_record(msg, wrapped=False, queued=True, session_id=THREAD,
                                             extra={'origin': {'kind': 'peer'}})),
            ('isSidechain', self.entry, ansi, msg,
             lambda: self.append_user_record(msg, wrapped=False, queued=True, session_id=THREAD,
                                             extra={'isSidechain': True})),
            ('isMeta', self.entry, ansi, msg,
             lambda: self.append_user_record(msg, wrapped=False, queued=True, session_id=THREAD,
                                             extra={'isMeta': True})),
            ('source hook', self.entry, ansi, msg,
             lambda: self.append_user_record(msg, wrapped=False, queued=True, session_id=THREAD,
                                             extra={'source': 'hook'})),
            ('turnOrigin scheduled', self.entry, ansi, msg,
             lambda: self.append_user_record(msg, wrapped=False, queued=True, session_id=THREAD,
                                             extra={'turnOrigin': 'scheduled'})),
            ('turnOrigin peer enqueue', self.entry, ansi, msg,
             lambda: self.append_user_record(msg, wrapped=False, queued=True, session_id=THREAD,
                                             extra={'turnOrigin': 'peer'})),
            ('humanTurn False enqueue', self.entry, ansi, msg,
             lambda: self.append_user_record(msg, wrapped=False, queued=True, session_id=THREAD,
                                             extra={'humanTurn': False})),
            ('peer enqueue then peer queued_command attachment', self.entry, ansi, msg,
             peer_enqueue_then_peer_attachment),
            ('queued_command attachment origin peer only', self.entry, ansi, msg,
             lambda: append_attachment(msg, session_id=THREAD, extra_att={'origin': {'kind': 'peer'}})),
            ('queued_command attachment humanTurn False only', self.entry, ansi, msg,
             lambda: append_attachment(msg, session_id=THREAD, extra_att={'humanTurn': False})),
            ('queued_command attachment turnOrigin peer', self.entry, ansi, msg,
             lambda: append_attachment(msg, session_id=THREAD, extra_att={'turnOrigin': 'peer'})),
            ('enqueue and queued_command attachment both missing sessionId', self.entry, ansi, msg,
             unsessioned_enqueue_then_attachment),
            ('queued_command attachment other sessionId', self.entry, ansi, msg,
             lambda: append_attachment(msg, session_id='other-thread')),
            ('user record from other sessionId', self.entry, ansi, msg,
             lambda: self.append_user_record(msg, wrapped=True, queued=False, session_id='other-thread')),
            ('user record missing sessionId', self.entry, ansi, msg,
             lambda: self.append_user_record(msg, wrapped=True, queued=False, session_id=None)),
            ('user record origin peer', self.entry, ansi, msg,
             lambda: self.append_user_record(msg, wrapped=True, queued=False, session_id=THREAD,
                                             extra={'origin': {'kind': 'peer'}})),
            ('user record humanTurn False', self.entry, ansi, msg,
             lambda: self.append_user_record(msg, wrapped=True, queued=False, session_id=THREAD,
                                             extra={'humanTurn': False})),
        )
        for label, entry, screen, text, writer in rejected:
            with self.subTest(case=label):
                self.transcript.write_text('')
                proof = {}
                pane = FakeClaudePane(screen, on_enter=writer)
                clock = iter([0] * 7 + [6, 12])  # submit reads the clock 7 times up to the transcript check
                with patch.object(terminal.time, 'monotonic', side_effect=lambda: next(clock, 12)):
                    with self.assertRaises(terminal.DeliveryUncertain):
                        terminal.submit(entry, text, pane.run, proof=proof)
                self.assertNotIn('delivered', proof)

        # Selected conversation with clean user enqueue confirms 'queued' and sets proof['delivered'].
        self.transcript.write_text('')
        proof = {}
        pane_ok = FakeClaudePane(ansi, on_enter=lambda: self.append_user_record(msg, wrapped=False, queued=True,
                                                                                session_id=THREAD))
        delivery = terminal.submit(self.entry, msg, pane_ok.run, proof=proof)
        self.assertEqual(delivery, 'queued')
        self.assertTrue(proof.get('delivered'))

        # Selected conversation with clean human queued_command attachment confirms 'submitted'.
        self.transcript.write_text('')
        proof_att = {}
        pane_att = FakeClaudePane(ansi, on_enter=lambda: append_attachment(
            msg, session_id=THREAD, extra_att={'origin': {'kind': 'human'}, 'humanTurn': True}))
        delivery_att = terminal.submit(self.entry, msg, pane_att.run, proof=proof_att)
        self.assertEqual(delivery_att, 'submitted')
        self.assertTrue(proof_att.get('delivered'))

    def test_codex_and_antigravity_behavior_unchanged(self):
        # Round 1 finding #4: singular "+1 line" placeholder and queue/submitted return must stay scoped to Claude.
        codex_msg = 'Explain [Pasted text #11 +1 line]'
        codex_draft = terminal._DraftRows([codex_msg], complete=True, height=40, width=117, exact_codex_wrap=True)
        self.assertFalse(terminal._collapsed_draft(codex_draft))
        self.assertTrue(terminal._pending_draft(codex_draft, codex_msg))
        codex_wrapped = terminal._DraftRows(
            ['Explain [Pasted text #11', '+1 line]'], complete=True, height=40, width=50, exact_codex_wrap=True)
        self.assertTrue(terminal._input_draft_complete('codex', codex_wrapped))

        agy_wrapped = terminal._DraftRows(['Explain [Pasted text #11', '+1 line]'], complete=True, height=40, width=50)
        self.assertFalse(terminal._collapsed_draft(agy_wrapped, 'antigravity'))
        self.assertTrue(terminal._input_draft_complete('antigravity', agy_wrapped))

        # Codex long send returns None (not 'submitted'), preserving server.py busy delivery reporting.
        codex_long = 'z' * 1005
        codex_entry = {'id': '%99', 'agent': 'codex', 'agent_version': '0.172.0', 'transcript': str(self.transcript)}
        stamp = '2099-01-01T12:00:00.000Z'
        codex_record = {'type': 'event_msg', 'timestamp': stamp,
                        'payload': {'type': 'user_message', 'message': codex_long}}

        def write_codex():
            with self.transcript.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(codex_record) + '\n')

        placeholder_screen = '› [Pasted Content 1005 chars]\n\n  ? for shortcuts\n'
        empty_screen = '› Ask Codex to do anything\n\n  ? for shortcuts\n'
        pasted = [False]
        entered = [False]

        def codex_run(command, **kwargs):
            action = command[1]
            if action == 'paste-buffer':
                pasted[0] = True
            elif action == 'send-keys' and command[-1] == 'Enter':
                entered[0] = True
                write_codex()
            elif action == 'capture-pane':
                screen = empty_screen if (entered[0] or not pasted[0]) else placeholder_screen
                return Mock(stdout=screen + 'tether-width=120\n', stderr='')
            elif action == 'display-message':
                return Mock(stdout='0\t\n', stderr='')
            return Mock(stdout='', stderr='')

        self.transcript.write_text('')
        proof = {}
        delivery = terminal.submit(codex_entry, codex_long, codex_run, proof=proof)
        self.assertIsNone(delivery)
        self.assertTrue(proof.get('delivered'))

    def test_real_narrow_pane_captures_match_and_submit(self):
        # Round 1 finding #6 (R8): real narrow-pane captures at 50 cols (composer 46) and 24 cols (composer 20).
        for name, expected_width in (('narrow50_inline', 46), ('narrow50_full_row', 46)):
            with self.subTest(name=name):
                ansi = load_ansi(name)
                msg = load_msg(name)
                draft = self.read_draft(ansi)
                self.assertTrue(draft.complete)
                self.assertEqual(draft.width, expected_width)
                self.assertTrue(terminal._pending_draft(draft, msg))
                self.assertFalse(terminal._pending_draft(draft, msg + ' x'))
                pane = FakeClaudePane(ansi)
                terminal.submit(self.entry, msg, pane.run)
                self.assertEqual(pane.enters, 1)

        ansi24 = load_ansi('narrow24_collapsed_1_line')
        msg24 = load_msg('narrow24_collapsed_1_line')
        draft24 = self.read_draft(ansi24)
        self.assertTrue(draft24.complete)
        self.assertEqual(draft24.width, 20)
        self.assertEqual(list(draft24), ['[Pasted text #6 +1', 'line]'])
        self.assertTrue(terminal._long_draft('claude', draft24, msg24))
        pane24 = FakeClaudePane(ansi24, on_enter=lambda: self.append_user_record(msg24))
        self.assertEqual(terminal.submit(self.entry, msg24, pane24.run), 'submitted')
        self.assertEqual(pane24.enters, 1)

    def test_fixtures_contain_no_private_paths(self):
        # Round 1 finding #5: captures committed in server/fixtures/ must not retain private worktree paths.
        for path in sorted(FIXTURES.iterdir()):
            content = path.read_text(encoding='utf-8')
            # The real home folder of this user (unittest_isolated can move HOME).
            home = pwd.getpwuid(os.getuid()).pw_dir.rstrip('/') + '/'
            for forbidden in ('tether-wt', '~/apps/', home, 'b1423-long-send-unverified', 'b14…'):
                with self.subTest(fixture=path.name, forbidden=forbidden):
                    self.assertNotIn(forbidden, content)


if __name__ == '__main__':
    unittest.main()

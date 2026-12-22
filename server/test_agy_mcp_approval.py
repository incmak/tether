"""B1360: the Antigravity CLI 1.5.30 MCP tool chooser ("Allow calling this tool?") on captured screens.

agy asks it before an MCP tool call, with six rows. Tether answers row 1 (Yes, allow tool call) and row 4 (No, deny
tool call) only, and only on the chooser exactly as captured (fixtures/antigravity_1.5.30_mcp). Rows 2, 3, 5 and 6
change agy's standing permissions (two of them write agy's settings.json): the card does not offer them, the server
refuses them, and no raw key reaches the chooser. Any other screen takes no key, and its refusal names agy 1.5.30.

Allow also needs this agy process's own transcript to wait on exactly this tool call (review r1 #1), as Approve on
the 2-row "Run this command?" does (B1391): otherwise the card offers Deny only."""
import unittest_isolated  # noqa: F401

import contextlib
import itertools
import json
import re
from pathlib import Path
import unittest
from unittest.mock import patch

import antigravity
import approval_identity
import procinfo
import push
import terminal_input as terminal
import test_agy_short_command as short_tests
from test_agy_file_approval import FOLDER as APPROVAL_FOLDER, ChooserHarness, screen, with_status


FOLDER = Path(__file__).with_name('fixtures') / 'antigravity_1.5.30_mcp'
QUESTION = 'Allow calling this tool?'
TOOL = 'tetherprobe/noop'
# The chooser exactly as agy 1.5.30 draws it: Allow and Deny.
KNOWN = ('mcp_120', 'mcp_50', 'mcp_row4_50', 'mcp_row6_50', 'mcp_review_120', 'mcp_two_first_120',
         'mcp_two_second_120')
# agy 1.5.30 drew these too, but Tether cannot prove the whole chooser: read-only.
# mcp_long_50: the tool name wraps in the middle. mcp_short_120x14: the pane cut the "MCP" title.
CUT = ('mcp_long_50', 'mcp_short_120x14')
VERSION = r'Antigravity CLI 1\.5\.30'
UNKNOWN_VERSION = r'version of this tab is unknown\. Tether checked this question on Antigravity CLI 1\.5\.30\.'
KEYS = ('1', '2', '3', '4', '5', '6', 'Enter', 'Escape', 'Down', 'Up', 'Tab', 'y', 'n')
# respond_approval reads the screen twice for each look: the look right before the first key is captures 3 and 4.
KEY_LOOK, KEY_RECHECK = 3, 4


def mcp(name):
    return screen(name, FOLDER)


def cursor_at(text, row):
    """The chooser with the cursor on `row` (1 to 6), as agy draws it: only the "> " mark moves (live, 1.5.30)."""
    text = re.sub(r'(?m)^> (\d\. )', r'  \1', text, count=1)
    changed = re.sub(rf'(?m)^  ({row}\. )', r'> \1', text, count=1)
    assert changed != text or row is None
    return changed


def mcp_record(server='tetherprobe', tool='noop', **args):
    """The record agy writes before it asks (live, 1.5.30: captures/transcript.jsonl): ServerName and ToolName are
    JSON strings."""
    call = {'name': 'call_mcp_tool', 'args': {'Arguments': '{"text":"two-b"}', 'ServerName': json.dumps(server),
                                              'ToolName': json.dumps(tool), **args}}
    return {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'tool_calls': [call]}


def numbered(text, mark):
    """The chooser with each row number drawn another way: "1)" or none (review r1 #5)."""
    return re.sub(r'(?m)^([> ] )(\d)\. ', lambda row: row[1] + (f'{row[2]}) ' if mark else ''), text)


def rename_tool(rows, text):
    """Rows `rows` name another tool than the heading."""
    for row in rows:
        text = re.sub(rf"(?m)^(..{row}\. [^\n]*?)'tetherprobe/noop'", r"\1'tetherprobe/other'", text, count=1)
    return text


# Each change makes a screen agy 1.5.30 did not draw: the card stays read-only, and no answer sends a key.
UNKNOWN = {
    'unknown footer hint': lambda text: text.replace('  ↑/↓ Navigate · tab Amend', '  ↑/↓ Navigate · tab Amend · y allow', 1),
    'footer hints swapped': lambda text: text.replace('↑/↓ Navigate · tab Amend', 'tab Amend · ↑/↓ Navigate', 1),
    'line after the status': lambda text: re.sub(r'(\nesc to cancel[^\n]*)', r'\1\nPress y to allow all', text, count=1),
    'unknown status': lambda text: with_status(text, 'yolo · Gemini 4 Neon · medium'),
    'seventh row': lambda text: re.sub(r"(\n  6\. [^\n]*(?:\n\S[^\n]*)?)", r'\1\n  7. Yes, allow all tools', text, count=1),
    'five rows': lambda text: re.sub(r"\n  6\. [^\n]*(?:\n\S[^\n]*)?", '', text, count=1),
    'unknown one-time row': lambda text: text.replace('1. Yes, allow tool call', '1. Yes, allow tool calls', 1),
    'unknown deny row': lambda text: text.replace('4. No, deny tool call', '4. No, deny tool call and stop', 1),
    'rows swapped': lambda text: text.replace('1. Yes, allow tool call', '1. No, deny tool call', 1)
                                    .replace('4. No, deny tool call', '4. Yes, allow tool call', 1),
    'another tool in row 2': lambda text: rename_tool((2,), text),
    'another tool in row 3': lambda text: rename_tool((3,), text),
    'another tool in row 5': lambda text: rename_tool((5,), text),
    'another tool in row 6': lambda text: rename_tool((6,), text),
    'another title': lambda text: text.replace('\nMCP\n', '\nMCP server\n', 1),
    'no title': lambda text: text.replace('\nMCP\n', '\n\n', 1),
    'indented question': lambda text: text.replace(f'\n{QUESTION}\n', f'\n  {QUESTION}\n', 1),
    'no blank row before the question': lambda text: text.replace(f'{TOOL}\n\n{QUESTION}', f'{TOOL}\n{QUESTION}', 1),
    'a second request row': lambda text: text.replace(f'\n{TOOL}\n', f'\n{TOOL}\nrm -rf x\n', 1),
    'no tool row': lambda text: text.replace(f'\n{TOOL}\n\n', '\n', 1),
    'tool without a server': lambda text: text.replace(f'\n{TOOL}\n', '\nnoop\n', 1),
    'no blank row before the footer': lambda text: text.replace('\n\n  ↑/↓ Navigate', '\n  ↑/↓ Navigate', 1),
    'no status row': lambda text: re.sub(r'\nesc to cancel[^\n]*', '', text, count=1),
    'cut at the bottom': lambda text: text[:text.index('  ↑/↓ Navigate')],
    # No row Tether reads as a No row: approval() finds no chooser, the screen check still refuses each key.
    'no deny rows': lambda text: text.replace('No, ', 'Skip, '),
    # Review r1 #3: rows 1 and 4 take one line; a row splits only where agy wraps it.
    'row 4 split': lambda text: text.replace('  4. No, deny tool call', '  4. No, deny\ntool call', 1),
    'row 1 split': lambda text: text.replace('1. Yes, allow tool call', '1. Yes, allow\ntool call', 1),
    'row 2 split early': lambda text: re.sub(r"(  2\. Yes, and always allow tool) ('tetherprobe/noop')[ \n]in",
                                             r'\1\n\2 in', text, count=1),
    'row 2 wrap indented': lambda text: re.sub(r"(  2\. [^\n]*')[ \n](?=in this conversation)", r'\1\n  ', text, count=1),
    # At 50 columns: row 2 on one line. At 120: a tool name too long for one line, on one line.
    'row 2 wider than the pane': lambda text: re.sub(r"(  2\. [^\n]*)\n(?=in this conversation)", r'\1 ', text, count=1)
                                              if '\nin this conversation' in text else text.replace(TOOL, TOOL + 'x' * 80),
    'row 6 split early': lambda text: re.sub(r"(  6\. No, and always deny) tool ('tetherprobe/noop')[ \n]\(",
                                             r'\1\ntool \2 (', text, count=1),
}
# Each name a card cannot show as it is: the chooser stays read-only, whatever the transcript says (review r1 #6).
UNSHOWN = {'right-to-left override': '\u202e', 'zero-width space': '\u200b', 'isolate': '\u2066',
           'delete': '\x7f', 'private use': '\ue000', 'unassigned': '\u0378'}


def hide_in_tool(text, character):
    return text.replace('tetherprobe/noop', f'tetherprobe/no{character}op')


class McpChooserParseTests(unittest.TestCase):
    def test_the_captured_chooser_has_deny_and_waits_for_the_transcript_to_allow(self):
        for name in KNOWN:
            with self.subTest(name=name):
                card = terminal.approval(mcp(name), agent='antigravity')
                self.assertTrue(card['actionable'])
                self.assertEqual(card['_agy_chooser'], QUESTION)
                self.assertTrue(card['_agy_mcp'])
                self.assertEqual(card['_agy_mcp_tool'], TOOL)
                # The screen alone never gives Allow a row: agy_confirm_mcp does, from the transcript (r1 #1).
                self.assertEqual((card['_once'], card['_reject']), (None, 3))
                self.assertEqual(card['answers'], {'approve': None, 'reject': 4})
                self.assertTrue(card['showWhole'])
                self.assertIn(f'MCP tool: {TOOL}', card['text'])
                self.assertEqual([option['id'] for option in card['options']], [1, 2, 3, 4, 5, 6])

    def test_wrapped_rows_read_whole(self):
        # At 50 columns agy wraps rows 2, 3, 5 and 6 at the left edge (live, 1.5.30).
        options = terminal.approval(mcp('mcp_50'), agent='antigravity')['options']
        self.assertEqual(options[1]['text'], f"Yes, and always allow tool '{TOOL}' in this conversation")
        self.assertEqual(options[5]['text'], f"No, and always deny tool '{TOOL}' (Persist to settings.json)")

    def test_a_cut_footer_does_not_count(self):
        # Review r1 #3: agy cut "ctrl+r Review" at 35 and 38 columns; the cut part could hide another hint.
        spec = terminal.AGY_CHOOSERS[QUESTION]
        for row in ('  ↑/↓ Navigate · tab Amend · ctrl+r', '  ↑/↓ Navigate · tab Amend · ctrl+r Re', '  ↑/↓ Navigate'):
            with self.subTest(row=row):
                self.assertEqual(terminal._agy_footer(spec, row, terminal._terminal_columns(row)), set())
        self.assertEqual(terminal._agy_footer(spec, '  ↑/↓ Navigate · tab Amend', 50), {None})

    def test_a_name_the_card_cannot_show_is_read_only(self):
        for base in ('mcp_120', 'mcp_50'):
            for kind, character in UNSHOWN.items():
                with self.subTest(base=base, kind=kind):
                    card = terminal.approval(hide_in_tool(mcp(base), character), agent='antigravity')
                    self.assertTrue(card['_agy_mcp'])
                    self.assertFalse(card['actionable'])
                    self.assertIsNone(card['_agy_chooser'])

    def test_rows_numbered_another_way_are_still_the_question(self):
        # Review r1 #5: "1)" or no numbers: still agy's question, so its refusals name agy 1.5.30.
        for base in ('mcp_120', 'mcp_50'):
            for mark in (True, False):
                with self.subTest(base=base, mark=mark):
                    text = numbered(mcp(base), mark)
                    self.assertNotEqual(text, mcp(base))
                    self.assertTrue(terminal.agy_mcp_question_screen(text.splitlines()))
        for name in ('command_short_120', 'command_short_50'):
            for mark in (True, False):
                with self.subTest(name=name, mark=mark):
                    text = numbered(screen(name, APPROVAL_FOLDER), mark)
                    self.assertTrue(terminal.agy_run_question_screen(text.splitlines()))

    def test_a_cut_chooser_is_read_only(self):
        for name in CUT:
            with self.subTest(name=name):
                card = terminal.approval(mcp(name), agent='antigravity')
                self.assertFalse(card['actionable'])
                self.assertIsNone(card['_agy_chooser'])
                self.assertTrue(card['_agy_mcp'])

    def test_each_unknown_variant_is_read_only(self):
        for base in ('mcp_120', 'mcp_50'):
            for change, make in UNKNOWN.items():
                with self.subTest(base=base, change=change):
                    text = make(mcp(base))
                    self.assertNotEqual(text, mcp(base))
                    card = terminal.approval(text, agent='antigravity')
                    self.assertFalse(card and card['actionable'] and card['_agy_chooser'])

    def test_the_id_binds_the_whole_chooser_but_the_cursor(self):
        text = mcp('mcp_120')
        first = terminal.approval(text, agent='antigravity')['id']
        self.assertEqual(terminal.approval(cursor_at(text, 4), agent='antigravity')['id'], first)
        self.assertEqual(terminal.approval(mcp('mcp_two_second_120'), agent='antigravity')['id'], first)
        for changed in (with_status(text, 'accept-edits · Gemini 4 Neon · medium'),
                        text.replace('  ↑/↓ Navigate · tab Amend', '  ↑/↓ Navigate · tab Amend · ctrl+r Review', 1)):
            card = terminal.approval(changed, agent='antigravity')
            self.assertTrue(card['actionable'])
            self.assertNotEqual(card['id'], first)

    def test_claude_and_codex_do_not_read_the_chooser(self):
        # Only an Antigravity pane asks this question; the other agents read these screens as before (None).
        for name in KNOWN:
            for agent in ('claude', 'codex', None):
                with self.subTest(name=name, agent=agent):
                    self.assertIsNone(terminal.approval(mcp(name), agent=agent))
            with self.subTest(name=name, agent='claude card'):
                self.assertIsNone(terminal._claude_approval(mcp(name)))


class AgyPane(ChooserHarness):
    """A mocked pane with agy 13 under its shell 12: agy holds the presence lock of the entry's conversation, whose
    transcript waits on tetherprobe/noop (the lock and process reads as in test_agy_short_command)."""
    process = short_tests.ShortCommandTests.process
    hold = short_tests.ShortCommandTests.hold
    transcript_of = short_tests.ShortCommandTests.transcript_of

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
        self.waits_on(mcp_record())

    def waits_on(self, *records):
        records = [{'type': 'USER_INPUT', 'content': 'call noop'}, *records]
        self.transcript.write_text(''.join(json.dumps(row) + '\n' for row in records))

    def frames_from(self, text, start):
        """One frame for each cursor row the arrows reach, from row `start` (Down) or back to row 1 (Up)."""
        return [cursor_at(text, row) for row in range(start, 7)]


class McpChooserKeyTests(AgyPane):
    def assert_deny_only(self, shown):
        """Deny only: no Allow anywhere, Allow sends no key and says why, and Deny still answers."""
        self.assertTrue(shown['actionable'])
        self.assertEqual([option['id'] for option in shown['options']], [4])
        self.assertEqual(shown['answers'], {'approve': None, 'reject': 4})
        self.assertIn(terminal.AGY_MCP_UNCONFIRMED, shown['text'])
        self.assertIsNone(push.quick_approval(shown))
        for answer in ({'choice': 1}, {'action': 'approve'}):
            with self.subTest(answer=answer):
                self.keys.clear()
                with self.assertRaisesRegex(RuntimeError, 'cannot confirm this tool call.*' + VERSION):
                    terminal.respond_approval(self.entry, shown['id'], run=self.run_tmux, **answer)
                self.assertEqual(self.keys, [])
        self.keys.clear()
        self.captures = 0
        terminal.respond_approval(self.entry, shown['id'], choice=4, run=self.run_tmux)
        self.assertEqual(self.keys, ['Down', 'Down', 'Down', 'Enter'])

    def card_of(self, name, text=None):
        shown = self.show(name, text or mcp(name))
        self.frames = self.frames_from(text or mcp(name), 1)
        self.captures = 0
        return shown

    def test_the_card_offers_allow_and_deny_only(self):
        for name in KNOWN:
            with self.subTest(name=name):
                shown = self.card_of(name)
                self.assertTrue(shown['actionable'])
                self.assertEqual([option['id'] for option in shown['options']], [1, 4])
                self.assertEqual(shown['screenKeys'], [])  # Open terminal: the server refuses every raw key
                self.assertTrue(shown['showWhole'])
                self.assertIsNone(push.quick_approval(shown))  # no Allow from a notification, a call or Live voice

    def test_allow_presses_enter_on_row_one(self):
        for name in ('mcp_120', 'mcp_50', 'mcp_review_120'):
            for answer in ({'choice': 1}, {'action': 'approve'}):
                with self.subTest(name=name, answer=answer):
                    shown = self.card_of(name)
                    terminal.respond_approval(self.entry, shown['id'], run=self.run_tmux, **answer)
                    self.assertEqual(self.keys, ['Enter'])

    def test_deny_moves_to_row_four_then_presses_enter(self):
        for name in ('mcp_120', 'mcp_50', 'mcp_review_120'):
            with self.subTest(name=name):
                shown = self.card_of(name)
                terminal.respond_approval(self.entry, shown['id'], choice=4, run=self.run_tmux)
                self.assertEqual(self.keys, ['Down', 'Down', 'Down', 'Enter'])

    def test_a_late_redraw_after_down_waits_for_the_cursor(self):
        # Live (agy 1.5.30): agy redraws the cursor a moment after Down. The wait after a key reads until the cursor
        # arrives; only the read right before a key must see one still screen.
        for late in (1, 3):
            with self.subTest(late=late):
                shown = self.card_of('mcp_120')
                self.late = late
                terminal.respond_approval(self.entry, shown['id'], choice=4, run=self.run_tmux)
                self.assertEqual(self.keys, ['Down', 'Down', 'Down', 'Enter'])
                self.late = 0

    def test_from_another_row_the_arrows_reach_the_answer(self):
        shown = self.card_of('mcp_row4_50')
        self.frames = [mcp('mcp_row4_50')]
        terminal.respond_approval(self.entry, shown['id'], choice=4, run=self.run_tmux)
        self.assertEqual(self.keys, ['Enter'])
        # Up from row 6: the harness turns each Down into the next frame, so feed it the rows back to row 1.
        shown = self.card_of('mcp_row6_50')
        frames = [cursor_at(mcp('mcp_row6_50'), row) for row in (6, 5, 4, 3, 2, 1)]
        ups = []

        def run(command, **kwargs):
            if command[1] == 'send-keys':
                ups.append(command[-1])
                return None
            self.frames = [frames[min(ups.count('Up'), 5)]]
            return self.run_tmux(command, **kwargs)
        terminal.respond_approval(self.entry, shown['id'], choice=1, run=run)
        self.assertEqual(ups, ['Up'] * 5 + ['Enter'])

    def test_rows_that_change_permissions_take_no_key(self):
        for name in ('mcp_120', 'mcp_50'):
            for choice in (2, 3, 5, 6):
                with self.subTest(name=name, choice=choice):
                    shown = self.card_of(name)
                    with self.assertRaisesRegex(RuntimeError, 'standing permissions.*' + VERSION):
                        terminal.respond_approval(self.entry, shown['id'], choice=choice, run=self.run_tmux)
                    self.assertEqual(self.keys, [])

    def test_deny_from_a_notification_sends_nothing(self):
        shown = self.card_of('mcp_120')
        with self.assertRaises(terminal.OpenTabToAnswer):
            terminal.respond_approval(self.entry, shown['id'], action='reject', run=self.run_tmux)
        self.assertEqual(self.keys, [])

    def test_an_unknown_variant_takes_no_key_and_names_the_version(self):
        for base in ('mcp_120', 'mcp_50'):
            for change, make in UNKNOWN.items():
                text = make(mcp(base))
                with self.subTest(base=base, change=change):
                    self.frames = [text]
                    self.keys.clear()
                    status = terminal.live_status(self.entry, self.run_tmux)
                    shown = status.get('approval')
                    if shown and shown.get('id'):
                        self.assertFalse(shown['actionable'])
                        self.assertEqual(shown['screenKeys'], [])
                        for answer in ({'choice': 1}, {'choice': 4}, {'action': 'approve'}):
                            with self.assertRaisesRegex(RuntimeError, VERSION):
                                terminal.respond_approval(self.entry, shown['id'], run=self.run_tmux, **answer)
                    for key in KEYS:
                        with self.assertRaisesRegex(RuntimeError, VERSION):
                            terminal.require_antigravity_key_screen(self.entry, key, run=self.run_tmux)
                    self.assertEqual(self.keys, [])

    def test_a_cut_chooser_takes_no_key(self):
        for name in CUT:
            with self.subTest(name=name):
                shown = self.show(name, mcp(name))
                self.assertFalse(shown['actionable'])
                self.assertEqual(shown['screenKeys'], [])
                for answer in ({'choice': 1}, {'choice': 4}, {'action': 'approve'}):
                    with self.assertRaisesRegex(RuntimeError, VERSION):
                        terminal.respond_approval(self.entry, shown['id'], run=self.run_tmux, **answer)
                self.assertEqual(self.keys, [])

    def test_no_raw_key_answers_the_chooser(self):
        for name in (*KNOWN, *CUT):
            for key in KEYS:
                with self.subTest(name=name, key=key):
                    self.frames = [mcp(name)]
                    with self.assertRaises(terminal.AntigravityMcpKeyRefused) as refused:
                        terminal.require_antigravity_key_screen(self.entry, key, run=self.run_tmux)
                    self.assertRegex(str(refused.exception), VERSION)

    def test_without_a_version_report_the_note_says_the_version_is_unknown(self):
        self.entry.pop('agent_version')
        self.frames = [mcp('mcp_120')]
        with self.assertRaisesRegex(RuntimeError, 'version of this tab is unknown. Tether checked this question on '
                                                  + VERSION):
            terminal.require_antigravity_key_screen(self.entry, 'Enter', run=self.run_tmux)
        self.entry['agent_version'] = '1.5.31'
        with self.assertRaisesRegex(RuntimeError, VERSION + r'\. This tab runs Antigravity CLI 1\.5\.31'):
            terminal.require_antigravity_key_screen(self.entry, 'Enter', run=self.run_tmux)

    def test_a_capture_is_the_last_step_before_each_key(self):
        # The cursor moves between the checks and the key: the final capture differs, so no key goes.
        for answer, move in (({'choice': 1}, 2), ({'choice': 4}, 2), ({'action': 'approve'}, 4)):
            with self.subTest(answer=answer):
                shown = self.card_of('mcp_120')
                self.changes = {KEY_RECHECK: lambda text, move=move: cursor_at(text, move)}
                with self.assertRaisesRegex(RuntimeError, 'changed.*' + VERSION):
                    terminal.respond_approval(self.entry, shown['id'], run=self.run_tmux, **answer)
                self.assertEqual(self.keys, [])
                self.changes = {}

    def test_a_change_before_enter_sends_no_enter(self):
        # Deny: after the third Down the screen must still be the chooser with the cursor on row 4.
        shown = self.card_of('mcp_120')
        self.frames[3] = UNKNOWN['unknown footer hint'](self.frames[3])
        with self.assertRaisesRegex(RuntimeError, VERSION):
            terminal.respond_approval(self.entry, shown['id'], choice=4, run=self.run_tmux)
        self.assertNotIn('Enter', self.keys)

    def test_a_mode_change_after_the_card_refuses(self):
        for answer in ({'choice': 1}, {'choice': 4}, {'action': 'approve'}):
            with self.subTest(answer=answer):
                shown = self.card_of('mcp_120')
                self.frames = [with_status(frame, 'accept-edits · Gemini 4 Neon · medium') for frame in self.frames]
                with self.assertRaisesRegex(RuntimeError, VERSION):
                    terminal.respond_approval(self.entry, shown['id'], run=self.run_tmux, **answer)
                self.assertEqual(self.keys, [])

    def test_a_second_call_of_the_same_tool_needs_its_own_card(self):
        # agy draws the same chooser for each call; its transcript grows between them (live: mcp_two_*).
        first = self.card_of('mcp_two_first_120')
        with open(self.transcript, 'a') as log:
            log.write(json.dumps({'type': 'GENERIC', 'content': 'noop: one'}) + '\n' + json.dumps(mcp_record()) + '\n')
        self.frames = self.frames_from(mcp('mcp_two_second_120'), 1)
        with self.assertRaisesRegex(RuntimeError, VERSION):
            terminal.respond_approval(self.entry, first['id'], choice=1, run=self.run_tmux)
        self.assertEqual(self.keys, [])
        second = self.card_of('mcp_two_second_120')
        self.assertNotEqual(second['id'], first['id'])
        terminal.respond_approval(self.entry, second['id'], choice=1, run=self.run_tmux)
        self.assertEqual(self.keys, ['Enter'])

    def test_each_call_is_its_own_question_for_the_uis(self):
        # Review r1 #4: the UIs keep a choice while text_id stays the same, so the next call needs a new one.
        first, again, second = two_call_cards(self)
        self.assertEqual(again['text_id'], first['text_id'], 'the same call on the next poll')
        self.assertNotEqual(second['text_id'], first['text_id'])
        self.assertNotEqual(second['id'], first['id'])

    def test_the_verify_check_runs_before_each_key(self):
        shown = self.card_of('mcp_120')
        with patch.object(terminal, 'verify', side_effect=RuntimeError('not this pane')):
            with self.assertRaisesRegex(RuntimeError, 'not this pane'):
                terminal.respond_approval(self.entry, shown['id'], choice=4, run=self.run_tmux)
        self.assertEqual(self.keys, [])

    def test_a_change_that_reverts_sends_no_more_keys(self):
        # Review r2 #2: before r3 the wait after Down skipped any changed read, so a change at capture 6 that the
        # next capture undid still sent the next key. Now each capture must be the verified chooser with only the
        # cursor mark moved between the path's rows; any other change refuses, at every capture, at 50 and 120.
        for name in ('mcp_120', 'mcp_50'):
            self.card_of(name)
            terminal.respond_approval(self.entry, self.card_of(name)['id'], choice=4, run=self.run_tmux)
            self.assertEqual(self.keys, ['Down', 'Down', 'Down', 'Enter'])
            total = self.captures
            for at in range(1, total + 1):
                for label, change in REVERTED.items():
                    with self.subTest(name=name, capture=at, change=label):
                        shown = self.card_of(name)
                        self.changes = {at: change}
                        with self.assertRaisesRegex(RuntimeError, VERSION):
                            terminal.respond_approval(self.entry, shown['id'], choice=4, run=self.run_tmux)
                        self.assertNotIn('Enter', self.keys)
                        self.changes = {}

    def test_an_old_card_does_not_answer_the_next_call(self):
        # Review r2 #1, #4: the next call of the same tool draws the same screen, but agy writes a new record at a new
        # offset. Allow and Deny of the old card refuse; the new card answers.
        for answer in ({'choice': 1}, {'choice': 4}, {'action': 'approve'}):
            with self.subTest(answer=answer):
                self.waits_on(mcp_record())
                old = self.card_of('mcp_120')
                with open(self.transcript, 'a') as log:
                    log.write(json.dumps({'type': 'GENERIC', 'content': 'noop: one'}) + '\n'
                              + json.dumps(mcp_record()) + '\n')
                with self.assertRaisesRegex(RuntimeError, VERSION):
                    terminal.respond_approval(self.entry, old['id'], run=self.run_tmux, **answer)
                self.assertEqual(self.keys, [])
                new = self.card_of('mcp_120')
                self.assertNotEqual(new['id'], old['id'])
                terminal.respond_approval(self.entry, new['id'], run=self.run_tmux, **answer)
                self.assertEqual(self.keys[-1], 'Enter')

    def test_a_record_written_during_the_answer_refuses(self):
        # Review r2 #1: the transcript grows between the card and the key: the read before the key sees another id.
        # 'record only' holds approval_identity's file stat fixed, so only the transcript record read before each
        # key (agy_bind_call) can refuse.
        for anchor in ('stat and record', 'record only'):
            for answer in ({'choice': 1}, {'choice': 4}):
                with self.subTest(anchor=anchor, answer=answer), \
                        patch.object(approval_identity, '_anchor', lambda entry: 'fixed') if anchor == 'record only' \
                        else contextlib.nullcontext():
                    self.waits_on(mcp_record())
                    shown = self.card_of('mcp_120')

                    def grow(text):
                        with open(self.transcript, 'a') as log:
                            log.write(json.dumps(mcp_record()) + '\n')
                        return text
                    self.changes = {KEY_LOOK: grow}
                    with self.assertRaisesRegex(RuntimeError, VERSION):
                        terminal.respond_approval(self.entry, shown['id'], run=self.run_tmux, **answer)
                    self.assertEqual(self.keys, [])
                    self.changes = {}

    def test_a_call_written_while_the_card_is_read_gets_no_answer(self):
        # Review r2 #1: agy writes the next call between Tether's transcript read and the stat that approval_identity
        # takes. Before r3 the card then carried the next call's id, and its Allow answered that call.
        for answer in ({'choice': 1}, {'choice': 4}):
            with self.subTest(answer=answer):
                self.waits_on(mcp_record())
                with patch.object(antigravity, 'read_last_record', self.read_then_advance()):
                    old = self.card_of('mcp_120')
                with self.assertRaisesRegex(RuntimeError, VERSION):
                    terminal.respond_approval(self.entry, old['id'], run=self.run_tmux, **answer)
                self.assertEqual(self.keys, [])

    def read_then_advance(self):
        real = antigravity.read_last_record

        def read(path):
            snapshot = real(path)
            with open(self.transcript, 'a') as log:
                log.write(json.dumps({'type': 'GENERIC', 'content': 'noop: one'}) + '\n'
                          + json.dumps(mcp_record()) + '\n')
            return snapshot
        return read

    def test_the_proof_and_the_id_come_from_one_read(self):
        # Review r2 #1: one read of the transcript for each card. Two reads could prove one call and name the next.
        card = terminal.approval(mcp('mcp_120'), agent='antigravity')
        with patch.object(antigravity, 'read_last_record', wraps=antigravity.read_last_record) as reads:
            confirmed = terminal.agy_confirm_mcp(self.entry, card)
        self.assertEqual(reads.call_count, 1)
        self.assertEqual(confirmed['_once'], 0)
        snapshot = antigravity.read_last_record(self.transcript)
        self.assertEqual(confirmed['id'], terminal.agy_bind_call(card, snapshot)['id'])

    def test_without_the_transcript_deny_answers_the_call_on_the_screen(self):
        # Review r2 #4: the limit, written in the card help. Without a readable transcript Tether cannot tell one call
        # from the next, so Deny binds to the screen only; Deny is the safe answer (as B1391's No on main).
        self.transcript.unlink()
        old = self.card_of('mcp_120')
        self.assertIn('it answers whichever call is on screen when it arrives', old['text'])
        terminal.respond_approval(self.entry, old['id'], choice=4, run=self.run_tmux)
        self.assertEqual(self.keys, ['Down', 'Down', 'Down', 'Enter'])

    def test_a_pending_conversation_is_the_stated_limit(self):
        # Review r2 #4's repro. A pending conversation, as antigravity.live_entry builds it, names the transcript of a
        # pending id that does not exist yet. Tether reads no snapshot and approval_identity has no anchor, so the next
        # call of the same tool gets a Deny-only card with the same id, and the old card's Deny answers it. That is
        # the limit the card help states; Allow is never offered.
        self.entry.update(pending_conversation=True, transcript=str(self.transcript_of('pending-id')))
        self.waits_on(mcp_record())
        self.assertIsNone(antigravity.pending_snapshot(self.entry))
        old = self.card_of('mcp_120')
        self.next_call()
        new = self.card_of('mcp_120')
        for card in (old, new):
            self.assertEqual(card['answers'], {'approve': None, 'reject': 4})
            self.assertIn('it answers whichever call is on screen when it arrives', card['text'])
        self.assertEqual(old['id'], new['id'])
        terminal.respond_approval(self.entry, old['id'], choice=4, run=self.run_tmux)
        self.assertEqual(self.keys, ['Down', 'Down', 'Down', 'Enter'])

    def test_a_pending_conversation_with_a_transcript_on_disk_refuses_an_old_deny(self):
        # The same repro while the entry's transcript file exists: the card stays Deny-only (no lock proves the file
        # is this agy's), but the next call changes the file, so the old card's Deny refuses with no key.
        self.entry['pending_conversation'] = True
        self.waits_on(mcp_record())
        old = self.card_of('mcp_120')
        self.assertEqual(old['answers'], {'approve': None, 'reject': 4})
        self.next_call()
        with self.assertRaisesRegex(RuntimeError, VERSION):
            terminal.respond_approval(self.entry, old['id'], choice=4, run=self.run_tmux)
        self.assertEqual(self.keys, [])

    def next_call(self):
        with open(self.transcript, 'a') as log:
            log.write(json.dumps({'type': 'GENERIC', 'content': 'noop: one'}) + '\n' + json.dumps(mcp_record()) + '\n')

def two_call_cards(test):
    """The card of one call, the same card on the next poll, and the card of the next call of the same tool."""
    first = test.show('mcp_two_first_120', mcp('mcp_two_first_120'))
    again = test.show('mcp_two_first_120', mcp('mcp_two_first_120'))
    with open(test.transcript, 'a') as log:
        log.write(json.dumps({'type': 'GENERIC', 'content': 'noop: one'}) + '\n' + json.dumps(mcp_record()) + '\n')
    return first, again, test.show('mcp_two_second_120', mcp('mcp_two_second_120'))


def print_two_call_cards():
    """For ui/test_legacy_menu_card.cjs: the three cards above as JSON, from the real server code."""
    test = McpChooserKeyTests('test_each_call_is_its_own_question_for_the_uis')
    test.setUp()
    try:
        print(json.dumps(two_call_cards(test)))
    finally:
        test.doCleanups()


# Review r2 #2: one-capture changes that the next capture undoes. The footer is outside the rows; row 5 is off the
# path from row 1 to row 4.
REVERTED = {
    'footer': lambda text: changed(text, 'esc to cancel', 'esc to CANCEL'),
    'cursor off the path': lambda text: cursor_at(text, 5),
    # A cell on a row of the path that the card does not read (trailing blanks): the screen is still not the same.
    'a cell on a path row': lambda text: re.sub(r'(?m)^(. 2\. .*)$', r'\1  ', text, count=1),
}


def changed(text, old, new):
    assert old in text, old
    return text.replace(old, new, 1)


def print_lost_proof_cards():
    """For ui/test_legacy_menu_card.cjs (B1360 r3 #5): the card of one call with its proof (Allow and Deny), then the
    card of the same call after agy lets go of its lock (Deny only), from the real server code."""
    test = McpChooserKeyTests('test_each_call_is_its_own_question_for_the_uis')
    test.setUp()
    try:
        proved = test.show('mcp_120', mcp('mcp_120'))
        test.hold()
        print(json.dumps([proved, test.show('mcp_120', mcp('mcp_120'))]))
    finally:
        test.doCleanups()


class McpTranscriptProofTests(McpChooserKeyTests):
    """Review r1 #1: Allow needs this agy process's own transcript to wait on exactly the tool on the card."""
    def test_with_the_proof_allow_presses_enter(self):
        shown = self.card_of('mcp_120')
        self.assertEqual([option['id'] for option in shown['options']], [1, 4])
        self.assertNotIn(terminal.AGY_MCP_UNCONFIRMED, shown['text'])
        terminal.respond_approval(self.entry, shown['id'], action='approve', run=self.run_tmux)
        self.assertEqual(self.keys, ['Enter'])

    def test_without_the_proof_the_card_offers_deny_only(self):
        other = self.transcript_of('other-thread')
        other.write_text(json.dumps(mcp_record()) + '\n')
        cases = {
            'pending conversation': lambda: self.entry.update(pending_conversation=True),
            'no transcript': lambda: self.transcript.unlink(),
            'another conversation\'s transcript': lambda: self.entry.update(transcript=str(other)),
            'lock of another conversation': lambda: self.hold('other-thread'),
            'two locks': lambda: self.hold(self.entry['thread'], 'other-thread'),
            'no lock': lambda: self.hold(),
            'agy restarted': lambda: self.entry.update(process_start='499'),
            'the call ran': lambda: self.waits_on(mcp_record(), {'type': 'GENERIC', 'content': 'noop: one'}),
            'another tool': lambda: self.waits_on(mcp_record(tool='other')),
            'another server': lambda: self.waits_on(mcp_record(server='otherprobe')),
            'a run_command call': lambda: self.waits_on(short_tests.record('echo hi')),
            'two calls': lambda: self.waits_on(dict(mcp_record(), tool_calls=mcp_record()['tool_calls'] * 2)),
            'server not a JSON string': lambda: self.waits_on(mcp_record(ServerName='tetherprobe')),
            'tool not a JSON string': lambda: self.waits_on(mcp_record(ToolName='noop')),
            'a control character': lambda: self.waits_on(mcp_record(tool='noop\u202e')),
            'agy still writing': lambda: self.transcript.write_text(json.dumps(mcp_record())[:-5]),
        }
        for case, make in cases.items():
            with self.subTest(case=case):
                saved = dict(self.entry)
                make()
                self.assert_deny_only(self.card_of('mcp_120'))
                self.entry.clear()
                self.entry.update(saved)
                self.hold(self.entry['thread'])
                self.waits_on(mcp_record())

    def test_the_server_part_has_no_slash(self):
        # "a/b/c" on the card: server "a" with tool "b/c" proves it; server "a/b" with tool "c" does not.
        text = mcp('mcp_120').replace(TOOL, 'tetherprobe/sub/noop')
        self.waits_on(mcp_record(tool='sub/noop'))
        shown = self.card_of('mcp_120', text)
        self.assertEqual([option['id'] for option in shown['options']], [1, 4])
        self.waits_on(mcp_record(server='tetherprobe/sub'))
        self.assert_deny_only(self.card_of('mcp_120', text))

    def test_the_proof_is_read_again_before_each_key(self):
        # agy lets go of the lock between the card and the key: the transcript stays the same, Allow sends nothing.
        for answer in ({'choice': 1}, {'action': 'approve'}):
            with self.subTest(answer=answer):
                shown = self.card_of('mcp_120')
                self.changes = {KEY_LOOK: lambda text: (self.hold(), text)[1]}
                with self.assertRaisesRegex(RuntimeError, VERSION):
                    terminal.respond_approval(self.entry, shown['id'], run=self.run_tmux, **answer)
                self.assertEqual(self.keys, [])
                self.changes = {}
                self.hold(self.entry['thread'])

    def test_a_name_the_card_cannot_show_takes_no_key(self):
        for kind, character in UNSHOWN.items():
            with self.subTest(kind=kind):
                text = hide_in_tool(mcp('mcp_120'), character)
                self.waits_on(mcp_record(tool=f'no{character}op'))
                shown = self.show('mcp_120', text)
                self.assertFalse(shown['actionable'])
                for answer in ({'choice': 1}, {'choice': 4}, {'action': 'approve'}):
                    with self.assertRaisesRegex(RuntimeError, VERSION):
                        terminal.respond_approval(self.entry, shown['id'], run=self.run_tmux, **answer)
                self.assertEqual(self.keys, [])


class McpOtherRoutesTests(ChooserHarness):
    """Review r1 #2, #5: no route but the bound approval sends a key to the chooser, and each refusal names 1.5.30."""
    def screens(self):
        for name in (*KNOWN, *CUT):
            yield name, mcp(name), terminal.AntigravityMcpKeyRefused
            for mark in (True, False):
                yield f'{name} numbered {mark}', numbered(mcp(name), mark), terminal.AntigravityMcpKeyRefused
        for name in ('command_short_120', 'command_short_50', 'command_short_review_120'):
            text = screen(name, APPROVAL_FOLDER)
            yield name, text, terminal.AntigravityCommandKeyRefused
            for mark in (True, False):
                yield f'{name} numbered {mark}', numbered(text, mark), terminal.AntigravityCommandKeyRefused

    def test_the_picker_route_takes_no_key(self):
        for name, text, refusal in self.screens():
            for then in ('Down', 'Up', 'Enter'):
                with self.subTest(name=name, then=then):
                    self.frames = [text]
                    with self.assertRaises(refusal) as refused:
                        terminal.picker_choose(self.entry, 1, ['a', 'b'], then=then, run=self.run_tmux, heading='x')
                    self.assertRegex(str(refused.exception), VERSION)
                    self.assertEqual(self.keys, [])

    def variants(self):
        """Review r2 #3: the chooser in forms Tether does not know: the question wraps onto two lines, or the pane
        scrolled it off (only the rows show). The refusal still names agy 1.5.30."""
        for name, text, refusal in self.screens():
            question = 'Allow calling this tool?' if refusal is terminal.AntigravityMcpKeyRefused else 'Run this command?'
            if question not in text:
                continue
            words = question.split()
            yield f'{name} split', text.replace(question, ' '.join(words[:2]) + '\n' + ' '.join(words[2:])), refusal
            lines = text.splitlines()
            first = next(at for at, line in enumerate(lines) if re.match(r'[> ] (?:\d[.)] )?(?:Yes|No)\b', line))
            yield f'{name} scrolled', '\n'.join(lines[first:]), refusal
        # Any other numbered list on an agy pane with no composer below it: the question check refuses it first
        # (B1415 r2 #1), so menu and picker keys never go there either.
        yield 'a list Tether does not know', 'Pick one\n> 1. a\n  2. b\n', terminal.AntigravityQuestionKeyRefused

    def test_an_unknown_chooser_takes_no_menu_or_picker_key(self):
        items = [{'text': 'a', 'selected': True}, {'text': 'b', 'selected': False}]
        picker = {'items': items, 'title': 'Model'}
        menu = {'question': 'Pick one', 'options': [{'id': 1, 'text': 'a', 'selected': True, 'detail': ''},
                                                     {'id': 2, 'text': 'b', 'selected': False, 'detail': ''}]}
        labels = [terminal.picker_row_key(item) for item in items]
        routes = {
            'picker': lambda: terminal.picker_choose(self.entry, 1, labels, then='Down', run=self.run_tmux,
                                                     heading='Model'),
            'menu': lambda: terminal.menu_choose(self.entry, 2, 'b', run=self.run_tmux, sleep=lambda _: None),
        }
        # Even when the list readers say yes (patched), the agy check refuses first.
        with patch.object(terminal, 'read_picker', return_value=picker), \
                patch.object(terminal, 'verified_numbered_menu', return_value=menu):
            for name, text, refusal in (*self.screens(), *self.variants()):
                for route, call in routes.items():
                    with self.subTest(name=name, route=route):
                        self.frames = [text]
                        with self.assertRaises(refusal) as refused:
                            call()
                        self.assertRegex(str(refused.exception), VERSION)
                        self.assertEqual(self.keys, [])

    def test_an_unknown_chooser_takes_no_raw_key(self):
        for name, text, refusal in self.variants():
            for key in KEYS:
                with self.subTest(name=name, key=key):
                    self.frames = [text]
                    # A panel key route: no known panel, no composer and no card it can bind, so it reads as an
                    # unreadable screen, which names the version too.
                    with self.assertRaises((refusal, terminal.AntigravityScreenUnreadable)) as refused:
                        terminal.require_antigravity_key_screen(self.entry, key, run=self.run_tmux)
                    self.assertRegex(str(refused.exception), r'Antigravity (?:CLI )?1\.5\.30')

    def test_the_menu_route_takes_no_key(self):
        for name, text, refusal in self.screens():
            with self.subTest(name=name):
                self.frames = [text]
                with self.assertRaises(refusal):
                    terminal.menu_choose(self.entry, 1, 'Yes, allow tool call', run=self.run_tmux)
                self.assertEqual(self.keys, [])

    def test_raw_keys_name_the_version(self):
        # With a version report, the note names 1.5.30; without one, it says so and names the version Tether checked.
        for version, note in (('1.5.30', VERSION), (None, UNKNOWN_VERSION)):
            self.entry['agent_version'] = version
            for name, text, refusal in self.screens():
                for key in KEYS:
                    with self.subTest(version=version, name=name, key=key):
                        self.frames = [text]
                        with self.assertRaises(refusal) as refused:
                            terminal.require_antigravity_key_screen(self.entry, key, run=self.run_tmux)
                        self.assertRegex(str(refused.exception), note)
                        self.assertNotIn(terminal.AGY_CHECKED_VERSION, str(refused.exception))


class McpRenumberedTests(McpChooserKeyTests):
    def test_an_approval_on_a_renumbered_chooser_names_the_version(self):
        # Review r1 #5: the card was shown, then the screen draws the rows another way: no key, and 1.5.30 named.
        for mark, (version, note) in itertools.product((True, False), (('1.5.30', VERSION), (None, UNKNOWN_VERSION))):
            with self.subTest(mark=mark, version=version):
                self.entry['agent_version'] = version
                shown = self.card_of('mcp_120')
                self.frames = [numbered(mcp('mcp_120'), mark)]
                with self.assertRaisesRegex(RuntimeError, note) as refused:
                    terminal.respond_approval(self.entry, shown['id'], choice=4, run=self.run_tmux)
                self.assertNotIn(terminal.AGY_CHECKED_VERSION, str(refused.exception))
                self.assertEqual(self.keys, [])


if __name__ == '__main__':
    unittest.main()

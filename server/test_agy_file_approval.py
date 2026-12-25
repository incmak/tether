"""B1359: Antigravity CLI 1.5.30 file approvals (create, edit, access) on captured screens and mocked tmux."""
import unittest_isolated  # noqa: F401

import json
import os
import re
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import antigravity
import approval_identity
import paths
import push
import terminal_input as terminal
from prompt_actions import plain


FOLDER = Path(__file__).with_name('fixtures') / 'antigravity_1.5.30_approval'
CREATE = ('create_120', 'create_50')
EDIT = ('edit_120', 'edit_50', 'edit_esc_120')
ACCESS = ('access_120', 'access_50')
LONG = ('long_120', 'long_50x20')
CARDS = {**{name: ('Allow creation of this file?', '/workspace/agyrun/.env  +3') for name in CREATE},
         **{name: ('Accept this file edit?', '/workspace/agyrun/.env  +1 -1') for name in EDIT},
         **{name: ('Allow access to this file?', 'Read: /workspace/agyrun/.env') for name in ACCESS},
         'delete_lines_120': ('Accept this file edit?', '/workspace/agyrun/.env  -2')}
# The same choosers after Down (live): No is selected, and a diff chooser's footer adds "tab Amend".
DOWN = {'create_120': 'create_no_120', 'create_50': 'create_no_50', 'edit_50': 'edit_no_50', 'access_120': 'access_no_120'}
RULE = '─' * 120
# Transcribed from Mak's screenshot of agy 1.5.30 (B1359): the ctrl+r Review hint and a task count in the status row.
# The path is replaced; the layout and the words are as shown.
REVIEW_SCREEN = '\n'.join([
    '● Edited 1 file (mcp_config.json) (ctrl+o to expand)', '', 'Create file', RULE, '',
    '/srv/user/.gemini/config/mcp_config.json  +15',
    *[f'  {n:>2}  +  "line{n}": {n},' for n in range(1, 16)], '',
    'Allow creation of this file?', '> 1. Yes, allow creation', '  2. No, deny creation', '',
    '  ↑/↓ Navigate · f full diff · ctrl+r Review',
    'esc to cancel' + ' ' * 57 + 'auto · Gemini 4 Neon · medium · 1 task(s) · /tasks', '', ''])  # to the edge: 120

# Review r2: the status row of a captured screen with another status at the right edge of the 120-column pane.
# "accept-edits · Gemini 4 Neon · medium" is the status of fixtures/antigravity_1.5.28_hint/idle_accept_edits_120.
ACCEPT_EDITS = 'accept-edits · Gemini 4 Neon · medium'


def screen(name, folder=FOLDER):
    return plain((folder / f'{name}.ansi').read_text())


def with_status(text, status):
    row = 'esc to cancel' + ' ' * (len(RULE) - len('esc to cancel') - len(status)) + status
    changed = re.sub(r'(?m)^esc to cancel .*$', row, text, count=1)
    assert changed != text
    return changed


def after_down(text):
    """The chooser as agy draws it after Down: No is selected, and a diff chooser adds "tab Amend" (DOWN)."""
    down = text.replace('> 1. ', '  1. ', 1).replace('  2. ', '> 2. ', 1)
    return down.replace('Navigate · f full', 'Navigate · tab Amend · f full', 1)


def chooser_rows(text):
    """From the question to the "esc to cancel" row, without the status after it."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.endswith('?') and not line.startswith(' '))
    end = next(i for i, line in enumerate(lines) if line.startswith('esc to cancel'))
    return [line.rstrip() for line in lines[start:end]]


def card(text, agent='antigravity'):
    return terminal.approval(text, agent=agent)


class FileChooserParseTests(unittest.TestCase):
    def test_each_captured_file_chooser_offers_approve_and_reject(self):
        for name, (question, head) in CARDS.items():
            with self.subTest(name=name):
                parsed = card(screen(name))
                self.assertTrue(parsed['actionable'])
                self.assertEqual(parsed['_agy_chooser'], question)
                self.assertFalse(parsed['_agy_command'])
                self.assertEqual(parsed['answers'], {'approve': 1, 'reject': 2})
                self.assertEqual(parsed['_selected'], 0)
                self.assertEqual(parsed['text'].splitlines()[0], head)
                self.assertTrue(parsed['text'].endswith(question))
                self.assertEqual(push.quick_approval({k: v for k, v in parsed.items() if not k.startswith('_')}),
                                 parsed['id'])

    def test_the_no_row_selected_with_tab_amend_is_the_same_chooser(self):
        for name, down in DOWN.items():
            with self.subTest(name=down):
                parsed = card(screen(down))
                self.assertTrue(parsed['actionable'])
                self.assertEqual(parsed['_selected'], 1)
                self.assertEqual(parsed['_agy_chooser'], CARDS[name][0])
                self.assertEqual(parsed['answers'], {'approve': 1, 'reject': 2})
        self.assertIn('· tab Amend ·', screen('create_no_50'))
        self.assertNotIn('tab Amend', screen('access_no_120'))

    def test_the_key_tests_draw_down_as_agy_does(self):
        for name, down in DOWN.items():
            with self.subTest(name=name):
                self.assertEqual(chooser_rows(after_down(screen(name))), chooser_rows(screen(down)))

    def test_the_card_shows_the_diff(self):
        self.assertIn('  2  +  BETA=2', card(screen('create_120'))['text'])
        edit = card(screen('edit_120'))['text']
        self.assertIn('  1  -  BETA=2', edit)
        self.assertIn('  1  +  BETA=20', edit)

    def test_a_cut_diff_is_read_only_and_keeps_the_path_from_the_frame_far_above_the_question(self):
        # agy fits the dialog to the pane: the title, rule and path stay on top and the diff is cut (live, 45 and 20 rows).
        # The card cannot show the whole change, so it takes no answer (B1359 review r1 #6).
        for name, more in (('long_120', '… 7 more lines (f for full diff)'), ('long_50x20', '… 32 more lines (f for full diff)')):
            with self.subTest(name=name):
                parsed = card(screen(name))
                self.assertFalse(parsed['actionable'])
                self.assertIsNone(parsed['answers']['approve'])
                self.assertIsNone(parsed['_agy_chooser'])
                self.assertEqual(parsed['text'].splitlines()[0], '/workspace/agyrun/.env  +40')
                self.assertIn(more, parsed['text'])
                self.assertIn('VAR01=1', parsed['text'])

    def test_the_id_covers_the_path_and_the_diff(self):
        original = card(screen('create_120'))['id']
        for old, new in (('/workspace/agyrun/.env', '/workspace/agyrun/.envx'), ('GAMMA=3', 'GAMMA=4')):
            with self.subTest(new=new):
                self.assertNotEqual(card(screen('create_120').replace(old, new))['id'], original)
        edit = screen('edit_120')
        self.assertNotEqual(card(edit.replace('+1 -1', '+1 -2', 1))['id'], card(edit)['id'])

    def test_mak_screen_with_the_review_hint_and_a_task_count(self):
        parsed = card(REVIEW_SCREEN)
        self.assertTrue(parsed['actionable'])
        self.assertEqual(parsed['answers'], {'approve': 1, 'reject': 2})
        self.assertEqual(parsed['text'].splitlines()[0], '/srv/user/.gemini/config/mcp_config.json  +15')

    def test_only_an_antigravity_read_gets_the_one_time_row(self):
        # Other agents see agy's shared questions (access, command), but never an Approve target. agy's own file
        # questions are no card for them at all, as before B1359 (review r1 #1, r2 #3).
        for name in (*CARDS, 'command_120'):
            for agent in (None, 'codex', 'claude'):
                with self.subTest(name=name, agent=agent):
                    parsed = card(screen(name), agent)
                    if CARDS.get(name, ('',))[0] in ('Allow creation of this file?', 'Accept this file edit?'):
                        self.assertIsNone(parsed)
                        continue
                    self.assertIsNotNone(parsed)
                    self.assertIsNone(parsed['answers']['approve'])
                    self.assertIsNone(parsed['_agy_chooser'])

    def test_an_antigravity_question_outside_the_table_is_read_only(self):
        # The shared detector finds these questions too; on an Antigravity pane only a chooser in AGY_CHOOSERS takes keys.
        for name, old, new in (('create_120', 'Allow creation of this file?', 'Allow creation of this file? It replaces .git'),
                               ('create_120', 'Allow creation of this file?', 'Allow creation of these files?'),
                               ('edit_120', 'Accept this file edit?', 'Accept this file edit? (2 of 3)'),
                               ('access_120', 'Allow access to this file?', 'Allow access to this folder?'),
                               ('access_120', 'Allow access to this file?', 'Allow access to this file? Also ~/.ssh')):
            with self.subTest(new=new):
                text = screen(name).replace(old, new, 1)
                self.assertNotEqual(text, screen(name))
                parsed = card(text)
                self.assertIsNotNone(parsed, 'a changed question still shows as a card')
                self.assertFalse(parsed['actionable'])
                self.assertIsNone(parsed['answers']['approve'])

    def test_the_command_chooser_reads_the_same_in_1_5_30(self):
        parsed = card(screen('command_120'))
        self.assertTrue(parsed['actionable'])
        self.assertTrue(parsed['_agy_command'])
        self.assertEqual(parsed['_agy_chooser'], 'Run this command?')
        self.assertEqual(parsed['answers'], {'approve': None, 'reject': 4})  # the screen alone never approves (B1382)
        self.assertTrue(parsed['text'].startswith('Requesting permission for:'))


# Each change makes a variant Tether has not seen: the card stays read-only, with no row to press.
def swap_title(text):
    return re.sub(r'(?m)^Create file\n', 'Pending edit\n', text, count=1)


MISMATCHES = {
    'unknown one-time row': lambda text: text.replace('1. Yes, allow creation', '1. Yes, allow creation and later files', 1),
    'unknown reject row': lambda text: text.replace('2. No, deny creation', '2. No, deny and stop', 1),
    'rows swapped': lambda text: text.replace('1. Yes, allow creation', '1. No, deny creation X', 1).replace(
        '2. No, deny creation', '2. Yes, allow creation', 1).replace('No, deny creation X', 'No, deny creation', 1),
    'third row': lambda text: text.replace('  2. No, deny creation\n', '  2. No, deny creation\n  3. Yes, always allow\n', 1),
    'line under a row': lambda text: text.replace('1. Yes, allow creation\n', '1. Yes, allow creation\n     and .git\n', 1),
    'two-line question': lambda text: text.replace('Allow creation of this file?\n',
                                                    'Allow creation of this file?\nIt replaces .git/config.\n', 1),
    'gap after the question': lambda text: text.replace('Allow creation of this file?\n', 'Allow creation of this file?\n\n', 1),
    'unknown footer hint': lambda text: re.sub(r'(  ↑/↓ Navigate · f full diff)', r'\1 · y allow all', text, count=1),
    'footer without the diff hint': lambda text: text.replace('  ↑/↓ Navigate · f full diff', '  ↑/↓ Navigate', 1),
    'clipped footer': lambda text: re.sub(r'\nesc to cancel[^\n]*', '', text, count=1),
    'line after the footer': lambda text: re.sub(r'(\nesc to cancel[^\n]*)', r'\1\nPress y to allow all files', text, count=1),
    'esc-disabled row on a create card': lambda text: re.sub(
        r'(  ↑/↓ Navigate · f full diff\n)', r'\1Esc disabled during file edits — press 1 to accept or 2 to reject.\n', text, count=1),
    'title of another chooser': swap_title,
    'no title': lambda text: re.sub(r'(?m)^Create file\n', '\n', text, count=1),
    'no rule': lambda text: re.sub(r'(?m)^(Create file\n)─+\n', r'\1\n', text, count=1),
    'no path row': lambda text: re.sub(r'\n/workspace/agyrun/\.env  \+\d+\n', '\n', text, count=1),
    'row at the left edge in the diff': lambda text: text.replace('  2  +  BETA=2\n', '  2  +  BETA=2\nBETA=2\n', 1),
    'no blank row before the question': lambda text: text.replace('GAMMA=3\n\nAllow', 'GAMMA=3\nAllow', 1),
    # Review r1 #2: the diff must be whole, and the last row exact.
    'no diff rows': lambda text: re.sub(r'(?m)^ +\d+  \+  .*\n', '', text),
    'one diff row missing': lambda text: re.sub(r'(?m)^ +2  \+  .*\n', '', text, count=1),
    'one diff row more': lambda text: text.replace('  2  +  BETA=2\n', '  2  +  BETA=2\n  3  +  BETA=3\n', 1),
    'a diff row of another shape': lambda text: text.replace('  2  +  BETA=2\n', '  2  ~  BETA=2\n', 1),
    'count of another size': lambda text: re.sub(r'(?m)^(/workspace/agyrun/\.env  )\+(\d+)$', r'\1+9\2', text, count=1),
    'text after esc to cancel': lambda text: re.sub(r'(?m)^esc to cancel', 'esc to cancel · y allow all', text, count=1),
    'text before esc to cancel': lambda text: re.sub(r'(?m)^esc to cancel', 'y allow all · esc to cancel', text, count=1),
    # The status sits at the right edge. These keep the row width: text in the gap, a status one column short of the
    # edge, and one field more.
    'text in the gap before the status': lambda text: re.sub(r'(?m)^esc to cancel {5}', 'esc to cancel  y  ', text, count=1),
    'status short of the edge': lambda text: re.sub(r'(?m)^(esc to cancel {2,}.*) medium *$', r'\1 medium ', text.replace(
        'esc to cancel  ', 'esc to cancel ', 1), count=1),
    'status with another field': lambda text: re.sub(r'(?m)^esc to cancel {4}(.*) · medium$', r'esc to cancel\1 · medium · x',
                                                     text, count=1),
    'cut path': lambda text: text.replace('/workspace/agyrun/.env  +', '/workspace/…/.env  +', 1),
    'path to the right edge': lambda text: re.sub(r'(?m)^/workspace/agyrun/\.env  (\+\d+)$',
                                                  lambda m: '/workspace/' + 'a' * (len(RULE) - 11 - 2 - len(m[1])) + '  ' + m[1], text, count=1),
}
EDIT_MISMATCHES = {
    'esc-disabled row with other numbers': lambda text: text.replace('press 1 to accept or 2 to reject', 'press 2 to accept or 1 to reject', 1),
    'unknown edit row': lambda text: text.replace('1. Yes, accept this change', '1. Yes, accept all changes', 1),
}


class FileChooserMismatchTests(unittest.TestCase):
    def assert_read_only(self, text):
        parsed = card(text)
        if parsed is not None:  # without a reject row there is no chooser at all
            self.assertFalse(parsed['actionable'])
            self.assertIsNone(parsed['answers']['approve'])
            self.assertIsNone(push.quick_approval({k: v for k, v in parsed.items() if not k.startswith('_')}))

    def test_a_create_chooser_that_differs_is_read_only(self):
        for name in CREATE:
            for change, make in MISMATCHES.items():
                with self.subTest(name=name, change=change):
                    text = make(screen(name))
                    self.assertNotEqual(text, screen(name))
                    self.assert_read_only(text)

    def test_an_edit_chooser_that_differs_is_read_only(self):
        for change, make in EDIT_MISMATCHES.items():
            with self.subTest(change=change):
                text = make(screen('edit_esc_120'))
                self.assertNotEqual(text, screen('edit_esc_120'))
                self.assert_read_only(text)

    def test_tab_amend_shows_exactly_while_no_is_selected_on_a_diff_chooser(self):
        for name, text in (('create_120', screen('create_120').replace('Navigate · f full', 'Navigate · tab Amend · f full', 1)),
                           ('create_no_120', screen('create_no_120').replace(' · tab Amend', '', 1)),
                           ('edit_no_50', screen('edit_no_50').replace(' · tab Amend', '', 1)),
                           ('access_no_120', screen('access_no_120').replace('  ↑/↓ Navigate\n', '  ↑/↓ Navigate · tab Amend\n', 1))):
            with self.subTest(name=name):
                self.assertNotEqual(text, screen(name))
                self.assert_read_only(text)

    def test_a_path_row_without_its_counts_may_be_cut(self):
        # Too narrow for the counts, agy drops them, then cuts the path with no mark (live, 34 and 30 columns).
        self.assertIn('\n/workspace/agyrun/.\n', screen('create_30'))
        for name in ('create_34', 'create_30'):
            with self.subTest(name=name):
                self.assertEqual(card(screen(name))['_agy_chooser'], None)
                self.assert_read_only(screen(name))

    def test_a_cut_or_full_width_read_path_is_read_only(self):
        # Review r1 #3: "Read: PATH" has no counts to prove the path is whole. A mark or a row to the pane's edge may be cut.
        rule = '─' * 50
        for change, path in (('ellipsis', '/workspace/…/.env'), ('to the edge', '/workspace/' + 'b' * (50 - 6 - 11)),
                             ('past the edge', '/workspace/' + 'b' * 60)):
            with self.subTest(change=change):
                text = screen('access_50').replace('Read: /workspace/agyrun/.env', 'Read: ' + path, 1)
                self.assertIn(rule + '\n', text)
                self.assert_read_only(text)
        whole = screen('access_50').replace('Read: /workspace/agyrun/.env', 'Read: /workspace/' + 'b' * (50 - 6 - 11 - 1), 1)
        self.assertTrue(card(whole)['actionable'])

    def test_the_command_footer_is_whole_or_cut_by_the_pane(self):
        cut = Path(__file__).with_name('fixtures') / 'antigravity_1.5.25_approval' / 'command_50.ansi'
        self.assertTrue(card(plain(cut.read_text()))['actionable'])
        for old, new in (('ctrl+g edit/expand command', 'ctrl+g edit/expand command · y yes to all'),
                         ('ctrl+g edit/expand command', 'ctrl+g edit')):
            with self.subTest(new=new):
                self.assert_read_only(screen('command_120').replace(old, new, 1))

    def test_the_review_hint_is_a_create_and_edit_footer_only(self):
        self.assert_read_only(screen('access_120').replace('  ↑/↓ Navigate\n', '  ↑/↓ Navigate · ctrl+r Review\n', 1))
        self.assert_read_only(REVIEW_SCREEN.replace('f full diff · ctrl+r Review', 'ctrl+r Review · f full diff'))


# The commands of the saved 4-row and 6-row chooser screens, longest first.
RUN_COMMANDS = ('touch /srv/agyrun/abcdefg/done.txt && sleep 1', 'sleep 2 && echo done', 'sleep 2')


def transcript_of(command):
    call = {'name': 'run_command', 'args': {'CommandLine': json.dumps(command)}}
    return {'anchor': 'one', 'record': {'type': 'PLANNER_RESPONSE', 'tool_calls': [call]}}


class ChooserHarness(unittest.TestCase):
    """Live status and answers on a mocked tmux pane that shows the frames in turn (one per Down)."""
    mock_verify = True  # False: the subclass gives verify a process tree and a transcript (test_agy_short_command)

    def setUp(self):
        self.cache = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, MOBILE_TMUX_CACHE=str(self.cache)))
        self.enterContext(patch.object(paths, 'CACHE', self.cache))
        self.enterContext(patch.object(approval_identity, '_sightings', approval_identity.OrderedDict()))
        self.enterContext(patch.object(approval_identity, '_epoch', 0))
        if self.mock_verify:
            self.enterContext(patch.object(terminal, 'verify'))
            real = antigravity.pending_snapshot
            self.enterContext(patch.object(antigravity, 'pending_snapshot', side_effect=lambda entry:
                                           transcript_of(self.command) if self.command else real(entry)))
        self.entry = {'id': '%679', 'pane_pid': 12, 'pane_start': '100', 'owner_pid': 13, 'writable': True,
                      'agent': 'antigravity', 'thread': 'thread-antigravity', 'agent_version': '1.5.30'}
        self.keys = []
        self.changes = {}
        self.late = 0  # captures after each Down that still show the frame before it: agy redraws late (live, B1360)
        self.stale = 0
        self.command = None  # what the transcript says agy asks to run (B1382)

    def run_tmux(self, command, **_):
        if command[1] == 'capture-pane':
            downs = self.keys.count('Down') - bool(self.stale)
            self.stale = max(self.stale - 1, 0)
            text = self.frames[min(downs, len(self.frames) - 1)]
            captures = self.captures = getattr(self, 'captures', 0) + 1
            change = self.changes.get(captures)
            return SimpleNamespace(stdout=change(text) if change else text)
        self.assertEqual(command[1], 'send-keys')
        self.keys.append(command[-1])
        self.stale = self.late if command[-1] == 'Down' else 0

    def show(self, name, text=None):
        text = text or screen(name)
        squeezed = ''.join(terminal.prompt_actions.plain(text).split())
        self.command = next((c for c in RUN_COMMANDS if ''.join(c.split()) in squeezed), None)
        self.frames = [text, after_down(text)]
        self.captures = 0
        self.keys.clear()
        status = terminal.live_status(self.entry, self.run_tmux)
        self.assertEqual(status['state'], 'Approval')
        return status['approval']


class FileChooserKeyTests(ChooserHarness):
    def test_the_card_keeps_each_diff_row_on_its_own_line(self):
        # Review r1 #6: live status must not join the path and the diff rows into one paragraph.
        text = self.show('create_120')['text'].splitlines()
        self.assertEqual(text[:4], ['/workspace/agyrun/.env  +3', '  1  +  ALPHA=1', '  2  +  BETA=2', '  3  +  GAMMA=3'])
        edit = self.show('edit_50')['text'].splitlines()
        self.assertEqual(edit[:3], ['/workspace/agyrun/.env  +1 -1', '  1  -  BETA=2', '  1  +  BETA=20'])

    def test_a_read_only_card_offers_no_raw_key(self):
        # Review r1 #5: without screenKeys the page shows raw keys and hides Open terminal; the server refuses them all.
        for name, text in (('create_30', None), ('long_50x20', None),
                           ('create_120', MISMATCHES['unknown footer hint'](screen('create_120')))):
            with self.subTest(name=name):
                shown = self.show(name, text)
                self.assertFalse(shown['actionable'])
                self.assertEqual(shown['screenKeys'], [])
        # B1415: an actionable file card offers no raw key either; its buttons answer and Open terminal does the rest.
        self.assertEqual(self.show('create_120')['screenKeys'], [])

    def test_approve_presses_enter_on_the_one_time_row(self):
        for name in (*CARDS, 'command_120'):
            with self.subTest(name=name):
                shown = self.show(name)
                self.assertTrue(shown['actionable'])
                terminal.respond_approval(self.entry, shown['id'], action='approve', run=self.run_tmux)
                self.assertEqual(self.keys, ['Enter'])

    def test_the_reject_row_moves_down_then_presses_enter(self):
        for name in CARDS:
            with self.subTest(name=name):
                shown = self.show(name)
                terminal.respond_approval(self.entry, shown['id'], choice=2, run=self.run_tmux)
                self.assertEqual(self.keys, ['Down', 'Enter'])

    def test_no_selected_without_tab_amend_gets_no_enter(self):
        # The screen after Down must be the chooser agy draws; a footer without "tab Amend" is unknown. Since B1415 r2
        # #4 the cursor rule refuses it first: on a diff chooser the footer must match the marked row.
        shown = self.show('create_120')
        self.frames[1] = self.frames[1].replace(' · tab Amend', '', 1)
        with self.assertRaisesRegex(RuntimeError, r'question changed.*Antigravity CLI 1\.5\.30'):
            terminal.respond_approval(self.entry, shown['id'], choice=2, run=self.run_tmux)
        self.assertEqual(self.keys, ['Down'])

    def test_a_variant_seen_before_the_key_sends_nothing(self):
        # The id leaves out the rows' marks and the footer: each key reads the screen again and needs the whole chooser.
        changes = {'unknown footer hint': MISMATCHES['unknown footer hint'], 'clipped footer': MISMATCHES['clipped footer'],
                   'line after the footer': MISMATCHES['line after the footer']}
        for name in CREATE:
            for change, make in changes.items():
                for action in ('approve', 'reject'):
                    with self.subTest(name=name, change=change, action=action):
                        shown = self.show(name)
                        self.captures = 0
                        self.changes = {2: make}
                        with self.assertRaises(RuntimeError):
                            terminal.respond_approval(self.entry, shown['id'], run=self.run_tmux,
                                                      **({'action': 'approve'} if action == 'approve' else {'choice': 2}))
                        self.assertEqual(self.keys, [])
                        self.changes = {}

    def test_a_read_only_variant_takes_no_answer_and_names_the_version(self):
        text = MISMATCHES['unknown footer hint'](screen('create_120'))
        shown = self.show('create_120', text)
        self.assertFalse(shown['actionable'])
        for kwargs in ({'action': 'approve'}, {'choice': 1}, {'choice': 2}):
            with self.subTest(**kwargs):
                self.keys.clear()
                with self.assertRaisesRegex(RuntimeError, r'Tether knows this question from Antigravity CLI 1\.5\.30\.$'):
                    terminal.respond_approval(self.entry, shown['id'], run=self.run_tmux, **kwargs)
                self.assertEqual(self.keys, [])

    def test_no_raw_key_reaches_a_file_chooser(self):
        # B1415: a raw key has no approval id, so it could answer a file the card does not show. Every file chooser,
        # whole or changed, refuses raw keys and names the version; Open terminal reaches any row.
        cases = [(name, None) for name in CARDS]
        cases += [(change, MISMATCHES[change](screen('create_120')))
                  for change in ('unknown footer hint', 'unknown one-time row', 'no rule')]
        for name, text in cases:
            for key in ('1', 'Enter', 'Down'):
                with self.subTest(name=name, key=key):
                    self.show(name if text is None else 'create_120', text)
                    self.keys.clear()
                    with self.assertRaisesRegex(terminal.AntigravityFileKeyRefused,
                                                r'open the terminal\. Tether knows this question from Antigravity CLI 1\.5\.30\.$'):
                        terminal.require_antigravity_key_screen(self.entry, key, run=self.run_tmux)
                    self.assertEqual(self.keys, [])

    def test_a_known_status_in_accept_edits_mode_takes_answers(self):
        # Review r2 #2: the mode name has a hyphen. Command screens of 1.5.25 and 1.5.30 and the file choosers answer.
        cases = [(name, with_status(screen(name), ACCEPT_EDITS)) for name in ('create_120', 'edit_120', 'command_120')]
        cases.append(('1.5.25 command_120', with_status(
            screen('command_120', FOLDER.with_name('antigravity_1.5.25_approval')), 'accept-edits · Gemini 4 Hydrogen · high')))
        cases.append(('task count', with_status(screen('create_120'), ACCEPT_EDITS + ' · 2 task(s) · /tasks')))
        # At 50 columns agy shows the status only when it fits (neon_high_accept_edits_help_menu_w50) and drops it
        # when it does not (neon_medium_accept_edits_help_menu_w50); both rows as captured in 1.5.28.
        for row in ('esc to cancel  accept-edits · Gemini 4 Neon · high', 'esc to cancel'):
            for name, folder in (('command_50', FOLDER.with_name('antigravity_1.5.25_approval')), ('create_50', FOLDER)):
                text = re.sub(r'(?m)^esc to cancel.*$', row, screen(name, folder), count=1)
                self.assertNotEqual(text, screen(name, folder))
                cases.append((f'{name} {row}', text))
        for name, text in cases:
            with self.subTest(name=name):
                shown = self.show(name, text)
                self.assertTrue(shown['actionable'])
                terminal.respond_approval(self.entry, shown['id'], action='approve', run=self.run_tmux)
                self.assertEqual(self.keys, ['Enter'])

    def test_agy_send_guards_see_a_file_chooser(self):
        # Review r2 #3 scoped the file questions to agy panes: the agy send path passes its agent, so a slash command
        # never presses Enter under a create or edit chooser.
        for name in ('create_120', 'edit_50', 'long_50x20', 'create_30'):
            with self.subTest(name=name):
                self.frames, self.keys = [screen(name)], []
                with self.assertRaisesRegex(RuntimeError, 'An approval appeared'):
                    terminal._antigravity_command_ready(self.entry, self.run_tmux, '/help')
                self.assertEqual(self.keys, [])

    def test_an_unknown_status_at_the_edge_takes_no_key(self):
        # Review r2 #1: only a known mode, model and effort fill the status; other right-aligned text refuses.
        for status in ('Press y to allow all · medium', 'auto · Gemini 4 Neon · y', 'yolo · Gemini 4 Neon · medium',
                       'auto · Gemini 9 Argon · medium', ACCEPT_EDITS + ' · y'):
            for name in ('create_120', 'edit_120', 'command_120'):
                with self.subTest(status=status, name=name):
                    shown = self.show(name, with_status(screen(name), status))
                    self.assertFalse(shown['actionable'])
                    self.assertEqual(shown['screenKeys'], [])
                    with self.assertRaises(RuntimeError):
                        terminal.respond_approval(self.entry, shown['id'], action='approve', run=self.run_tmux)
                    self.assertEqual(self.keys, [])


class OtherAgentFileNameTests(unittest.TestCase):
    """Review r2 #3: agy's question words in a Claude file name leave Claude's own chooser alone. They start a question
    only on an Antigravity pane; other agents give no card for agy's file choosers (review r1 #1)."""
    CLAUDE = FOLDER.with_name('claude_2.1.337_screen_keys')

    def test_a_claude_file_named_with_agy_words_keeps_its_answers(self):
        for name, old in (('approval-write', 'notes.txt'), ('approval-edit', 'sample.txt')):
            original = terminal.approval(screen(name, self.CLAUDE), True)
            for new in ('Allow creation of notes.txt', 'Accept this file edit.txt'):
                with self.subTest(name=name, new=new):
                    text = screen(name, self.CLAUDE).replace(old, new)
                    parsed = terminal.approval(text, True)
                    self.assertIn(f'Do you want to', parsed['text'])
                    self.assertIn(new, parsed['text'])
                    self.assertTrue(parsed['actionable'])
                    self.assertEqual(parsed['answers'], original['answers'])
                    self.assertEqual(parsed['options'], original['options'])

    def test_a_wrapped_claude_file_name_keeps_its_answers(self):
        # The 40-column capture wraps a long name: the row that starts with agy's words is part of Claude's question.
        text = screen('write-40', FOLDER.with_name('claude_2.1.332_narrow_menus'))
        original = terminal.approval(text, True)
        for words in ('Allow creation of notes.txt', 'Accept this file edit.txt'):
            with self.subTest(words=words):
                wrapped = text.replace(' Do you want to create notes.txt?', f' Do you want to create my\n {words}?', 1)
                self.assertNotEqual(wrapped, text)
                parsed = terminal.approval(wrapped, True)
                self.assertTrue(parsed['actionable'])
                self.assertEqual(parsed['answers'], original['answers'])
                self.assertIn(words, parsed['text'])

    def test_the_send_guard_still_sees_an_agy_file_chooser(self):
        # The shared rule no longer has agy's file questions; the guard passes the pane's agent instead.
        entry = {'agent': 'antigravity'}
        for name in (*CREATE, 'edit_120'):
            with self.subTest(name=name):
                with self.assertRaisesRegex(RuntimeError, 'pending approval'):
                    terminal._captured_draft(entry, None, screen(name), read_only=True)


if __name__ == '__main__':
    unittest.main()

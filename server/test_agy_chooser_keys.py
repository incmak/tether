"""B1415: no raw key reaches an Antigravity chooser, and each answer captures the screen last before its key.

Rule (B1415): a key from the key bar (/mobile/api/key) carries no approval id. On agy's 4-row "Run this command?"
chooser, rows 2 and 3 grant a standing permission, and Enter answers whichever row the cursor is on. So no raw key
reaches any agy chooser Tether knows (the 4-row and 2-row command choosers, the file choosers, the MCP chooser).
The card answers with the bound approval (respond_approval). Mak picks any row on purpose in the live terminal
(Open terminal), which writes to the pane through ttyd and not through this route.

The captures are the real ones in fixtures/: agy 1.5.22, 1.5.25, 1.5.29 and 1.5.30 at 120 and 50 columns."""
import unittest_isolated  # noqa: F401

import ast
import io
import itertools
import json
import re
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import approval_identity
import paths
import server
import terminal_input as terminal
from test_agy_file_approval import REVIEW_SCREEN, ChooserHarness, after_down, screen


FIXTURES = Path(__file__).with_name('fixtures')
# The 4-row command chooser as agy drew it, from 1.5.22 to 1.6.4. At 50 columns rows 2 and 3 wrap.
COMMANDS = {
    '1.5.22 120': FIXTURES / 'antigravity_1.5.22_working' / 'approval_command.ansi',
    '1.5.25 120': FIXTURES / 'antigravity_1.5.25_approval' / 'command_120.ansi',
    '1.5.25 50': FIXTURES / 'antigravity_1.5.25_approval' / 'command_50.ansi',
    '1.5.29 120': FIXTURES / 'antigravity_1.5.29_tasks' / 'permission_120.ansi',
    '1.5.29 50': FIXTURES / 'antigravity_1.5.29_tasks' / 'permission_50.ansi',
    '1.5.30 120': FIXTURES / 'antigravity_1.5.30_approval' / 'command_120.ansi',
    '1.5.30 four 120': FIXTURES / 'antigravity_1.5.30_approval' / 'command_four_120.ansi',
    '1.5.30 four 50': FIXTURES / 'antigravity_1.5.30_approval' / 'command_four_50.ansi',
    '1.5.31 four 120': FIXTURES / 'antigravity_1.5.31_approval' / 'command_four_120.ansi',
    '1.5.31 four 50': FIXTURES / 'antigravity_1.5.31_approval' / 'command_four_50.ansi',
    '1.5.32 four 120': FIXTURES / 'antigravity_1.5.32_approval' / 'command_four_120.ansi',
    '1.5.32 four 50': FIXTURES / 'antigravity_1.5.32_approval' / 'command_four_50.ansi',
    '1.6.0 four 120': FIXTURES / 'antigravity_1.6.0_approval' / 'command_four_120.ansi',
    '1.6.0 four 50': FIXTURES / 'antigravity_1.6.0_approval' / 'command_four_50.ansi',
    '1.6.1 four 120': FIXTURES / 'antigravity_1.6.1_approval' / 'command_four_120.ansi',
    '1.6.1 four 50': FIXTURES / 'antigravity_1.6.1_approval' / 'command_four_50.ansi',
    '1.6.2 four 120': FIXTURES / 'antigravity_1.6.2_approval' / 'command_four_120.ansi',
    '1.6.2 four 50': FIXTURES / 'antigravity_1.6.2_approval' / 'command_four_50.ansi',
    '1.6.3 four 120': FIXTURES / 'antigravity_1.6.3_approval' / 'command_four_120.ansi',
    '1.6.3 four 50': FIXTURES / 'antigravity_1.6.3_approval' / 'command_four_50.ansi',
    '1.6.4 four 120': FIXTURES / 'antigravity_1.6.4_approval' / 'command_four_120.ansi',
    '1.6.4 four 50': FIXTURES / 'antigravity_1.6.4_approval' / 'command_four_50.ansi',
    '1.6.3 Orchestrator 120': FIXTURES / 'antigravity_1.6.3_orchestrator' / 'command_four_120.ansi',
    '1.6.3 Orchestrator 85': FIXTURES / 'antigravity_1.6.3_orchestrator' / 'command_four_85.ansi',
    '1.6.3 Orchestrator 50': FIXTURES / 'antigravity_1.6.3_orchestrator' / 'command_four_50.ansi',
}
# The same chooser live on agy 1.5.30 after each Down (default mode, `sleep 2`): only the cursor mark moves. At 50
# columns rows 2 and 3 wrap, and `capture-pane -e` pads the selected row's wrapped line; `-p` drops the padding.
REAL_FRAMES = {width: [FIXTURES / 'antigravity_1.5.30_approval' / f'command_four_{width}{row}.ansi'
                       for row in ('', '_row2', '_row3', '_row4')] for width in (120, 50)}
FILES = ('create_120', 'create_50', 'create_no_120', 'create_no_50', 'edit_120', 'edit_50', 'edit_no_50',
         'edit_esc_120', 'access_120', 'access_50', 'access_no_120', 'delete_lines_120', 'long_120', 'long_50x20',
         'create_30', 'create_34')
KEYS = ('Enter', 'Escape', 'Down', 'Up', 'Tab', 'y', 'n', '1', '2', '3', '4', 'C-c')
VERSION = r'Antigravity CLI 1\.5\.30'
UNKNOWN_VERSION = r'version of this tab is unknown\. Tether checked this question on Antigravity CLI 1\.5\.30\.'


def plain(path):
    """A capture as `capture-pane -p` gives it: no style, no trailing blanks (respond_approval reads this form)."""
    from prompt_actions import plain as strip
    return '\n'.join(line.rstrip() for line in strip(path.read_text()).splitlines())


def cursor_at(text, row):
    """The chooser with agy's cursor mark "> " on `row`: only the mark moves (live, 1.5.30)."""
    text = re.sub(r'(?m)^> (\d\. )', r'  \1', text, count=1)
    changed = re.sub(rf'(?m)^  ({row}\. )', r'> \1', text, count=1)
    assert changed != text
    return changed


def command_screens():
    for name, path in COMMANDS.items():
        for row in (1, 2, 3, 4):
            yield f'{name} row {row}', cursor_at(plain(path), row), terminal.AntigravityCommandKeyRefused


def file_screens():
    for name in FILES:
        yield name, screen(name), terminal.AntigravityFileKeyRefused
    for version in ('1.5.31', '1.5.32', '1.6.0', '1.6.1', '1.6.2', '1.6.3', '1.6.4'):  # the same file chooser
        for name in ('create_120', 'create_50'):
            yield f'{version} {name}', plain(FIXTURES / f'antigravity_{version}_approval' / f'{name}.ansi'), \
                terminal.AntigravityFileKeyRefused


class RawKeyRouteTests(unittest.TestCase):
    """The real /mobile/api/key handler with mocked writes: no key reaches the pane, and the refusal names the
    version agy reports, or says it is unknown and names 1.5.30."""

    def setUp(self):
        self.entry = {'id': '%12', 'thread': 'chat', 'agent': 'antigravity', 'writable': True,
                      'agent_version': '1.5.30'}
        self.enterContext(patch.object(server, 'sessions', return_value=[self.entry]))
        self.enterContext(patch.object(server, 'verify'))
        self.capture = self.enterContext(patch.object(terminal, 'capture'))
        self.run = self.enterContext(patch.object(server.subprocess, 'run'))

    def request(self, key):
        handler = object.__new__(server.Handler)
        handler.path = '/mobile/api/key'
        body = {'session': '%12', 'thread': 'chat', 'key': key, **({'escape': 'key'} if key == 'Escape' else {})}
        payload = json.dumps(body).encode()
        handler.rfile = io.BytesIO(payload)
        handler.headers = {'Host': 'phone.test', 'Origin': 'http://phone.test',
                           'X-Codex-Mobile': '1', 'Content-Length': str(len(payload))}
        handler.respond = Mock()
        handler.deny = Mock(return_value=False)
        handler.do_POST()
        return handler.respond.call_args.args

    def test_no_raw_key_reaches_an_agy_chooser(self):
        for version, note in (('1.5.30', VERSION), (None, UNKNOWN_VERSION), ('1.5.29', VERSION)):
            self.entry['agent_version'] = version
            for name, text, _ in (*command_screens(), *file_screens()):
                for key in KEYS:
                    with self.subTest(version=version, name=name, key=key):
                        self.capture.return_value = text
                        self.run.reset_mock()
                        status, payload = self.request(key)
                        self.assertEqual(status, 409)
                        self.run.assert_not_called()
                        self.assertRegex(payload['error'], note)
                        if version != '1.5.29':
                            self.assertNotIn(terminal.AGY_CHECKED_VERSION, payload['error'])

    def test_enter_on_a_standing_permission_row_sends_nothing(self):
        # B1360 r3 #1 as reported: Enter with row 3 selected, on the 1.5.30 120-column and 1.5.29 50-column captures.
        for name in ('1.5.30 120', '1.5.29 50'):
            with self.subTest(name=name):
                self.capture.return_value = cursor_at(plain(COMMANDS[name]), 3)
                self.run.reset_mock()
                status, payload = self.request('Enter')
                self.assertEqual(status, 409)
                self.run.assert_not_called()
                self.assertIn('Run this command?', payload['error'])

    def test_a_chooser_tether_does_not_know_takes_no_raw_key(self):
        # Another kind of input: a numbered chooser whose question is not one of agy's. It is read-only, and the
        # route refuses every key; the page offers the terminal.
        text = plain(COMMANDS['1.5.30 120']).replace('Run this command?', 'Do you want to proceed?')
        self.assertIsNone(terminal.approval(text, agent='antigravity')['_agy_question'])
        for key in KEYS:
            with self.subTest(key=key):
                self.capture.return_value = text
                self.run.reset_mock()
                status, payload = self.request(key)
                self.assertEqual(status, 409)
                self.run.assert_not_called()

    def test_a_split_or_scrolled_question_names_the_version(self):
        # B1360 r3 #3 on the command and file choosers: the question wraps onto two lines, or scrolled off the pane.
        # The refusal names 1.5.30 also when agy reports no version.
        self.entry.pop('agent_version')
        for name, text, refusal in (*command_screens(), *file_screens()):
            lines = text.splitlines()
            at = next(i for i, line in enumerate(lines) if line.rstrip().endswith('?') and not line.startswith(' '))
            words = lines[at].split()
            split = [*lines[:at], ' '.join(words[:2]), ' '.join(words[2:]), *lines[at + 1:]]
            for form, frame in (('split', split), ('scrolled', lines[at + 1:])):
                with self.subTest(name=name, form=form):
                    self.capture.return_value = '\n'.join(frame)
                    self.run.reset_mock()
                    status, payload = self.request('Enter')
                    self.assertEqual(status, 409)
                    self.run.assert_not_called()
                    self.assertRegex(payload['error'], UNKNOWN_VERSION)

    def test_a_composer_still_takes_keys(self):
        # The rule is for questions only: the idle composer still takes Escape.
        composer = plain(FIXTURES / 'antigravity_1.5.28_hint' / 'idle_accept_edits_120.ansi')
        self.capture.return_value = composer
        self.assertEqual(self.request('Escape'), (200, {'accepted': True}))
        self.assertEqual([c.args[0] for c in self.run.call_args_list],
                         [[paths.TMUX, 'send-keys', '-t', '%12', 'Escape']])

    def test_a_chooser_in_the_transcript_above_the_composer_is_text(self):
        # B1415 r2 #7: on every agy chooser in fixtures/ the chooser takes the composer's place. So a chooser's words
        # above a separate, complete composer are transcript: the composer still takes keys. No card shows there.
        text = plain(FIXTURES / 'antigravity_1.5.30_approval' / 'command_120.ansi')
        composer = plain(FIXTURES / 'antigravity_1.5.28_hint' / 'idle_accept_edits_120.ansi')
        frame = text.rstrip() + '\n' + composer
        self.assertIsNone(terminal.approval(frame, agent='antigravity'))
        self.capture.return_value = frame
        self.assertEqual(self.request('Escape'), (200, {'accepted': True}))

    def test_a_detected_approval_refuses_before_any_composer_check(self):
        # B1415 r2 #1: every approval Tether detects refuses, actionable or read-only, also where a complete composer
        # would prove the numbered rows to be transcript.
        composer = plain(FIXTURES / 'antigravity_1.5.28_hint' / 'idle_accept_edits_120.ansi')
        card = {'_trust': False, '_agy_mcp': False, '_agy_run_question': False, '_agy_question': None,
                'actionable': False}
        self.assertFalse(terminal.agy_question_on_screen(composer.splitlines()))
        self.capture.return_value = composer
        with patch.object(terminal, 'approval', return_value=card):
            for key in KEYS:
                with self.subTest(key=key):
                    self.run.reset_mock()
                    status, payload = self.request(key)
                    self.assertEqual(status, 409)
                    self.run.assert_not_called()
                    self.assertRegex(payload['error'], VERSION)

    def test_the_first_check_refuses_each_chooser_by_its_question(self):
        # The question check runs before the panel and composer checks. The words fallback runs only after them, so
        # a chooser drawn next to something that reads as a composer reaches only this check. It must refuse alone.
        for name, text, refusal in (*command_screens(), *file_screens()):
            with self.subTest(name=name):
                with self.assertRaisesRegex(refusal, UNKNOWN_VERSION):
                    terminal.refuse_agy_question_screen({}, text)


def broken_lists():
    """Review r2 #1: numbered lists that are not whole, with no composer on screen: a blank line between two rows, a
    row that wraps onto a second line, and a line that is not a row between two rows. Each may be a question agy
    waits on."""
    sources = {'four 120 row 3': cursor_at(plain(COMMANDS['1.5.30 four 120']), 3),
               'four 50 row 2': cursor_at(plain(COMMANDS['1.5.30 four 50']), 2),
               'short 120': screen('command_short_120'), 'access 120': screen('access_120'),
               'create 50': screen('create_50'),
               'unknown': 'Do you want to proceed?\n> 1. Yes\n  2. No\n'}
    for name, text in sources.items():
        lines = text.splitlines()
        at = next(i for i, line in enumerate(lines) if terminal.AGY_OPTION_ROW.match(line))
        words = lines[at].split(' ')
        half = len(words) // 2 + 1
        yield f'{name} blank', '\n'.join([*lines[:at + 1], '', *lines[at + 1:]])
        yield f'{name} wrapped', '\n'.join([*lines[:at], ' '.join(words[:half]), '     ' + ' '.join(words[half:]),
                                             *lines[at + 1:]])
        yield f'{name} interrupted', '\n'.join([*lines[:at + 1], '  (agy note)', *lines[at + 1:]])


def unknown_question(width, inside):
    """Review r1 #1: a numbered Yes/No question agy does not ask today, on the idle composer of 1.5.28. Inside the
    composer's rules it reads as a draft, so the composer check alone accepts it; above the composer it is a reply."""
    composer = plain(FIXTURES / 'antigravity_1.5.28_hint' / f'idle_accept_edits_{width}.ansi')
    lines = composer.splitlines()
    at = next(i for i, line in enumerate(lines) if line.startswith('> Accept-edits'))
    if inside:
        return '\n'.join([*lines[:at], '> Do you want to proceed?', '  1. Yes', '  2. No', *lines[at + 1:]])
    return '\n'.join([*lines[:at - 1], 'Do you want to proceed?', '> 1. Yes', '  2. No', '', *lines[at - 1:]])


def with_draft(composer, text):
    """The composer after agy drew `text` as the draft, in place of the placeholder or the empty row."""
    lines = composer.splitlines()
    start, _ = terminal.antigravity_input_box(lines, busy_ok=True)
    return '\n'.join([*lines[:start], '> ' + text, *lines[start + 1:]])


def with_rows(composer, rows):
    """The composer after agy drew a draft over `rows`, in place of the placeholder or the empty row."""
    lines = composer.splitlines()
    start, _ = terminal.antigravity_input_box(lines, busy_ok=True)
    return '\n'.join([*lines[:start], '> ' + rows[0], *('  ' + row for row in rows[1:]), *lines[start + 1:]])


def wrap_blocks(width):
    """(typed text, composer rows after the 2-column prompt) from the agy 1.5.30 wrap captures at `width`."""
    path = FIXTURES / 'antigravity_1.5.30_wrap' / f'wrap_{width}.txt'
    blocks = []
    for line in path.read_text().splitlines():
        if line.startswith('TEXT '):
            blocks.append((ast.literal_eval(line[5:line.rindex(' box=')]), []))
        elif line.startswith('|') and not line.startswith('|─'):
            blocks[-1][1].append(line[1:-1][2:])
    return blocks


def styled_placeholder(text):
    """`text` with agy 1.5.28's placeholder row as the styled capture draws it (SGR 90), so the draft reader tells
    the hint from a draft. Other rows stay plain: the readers strip any style."""
    for width in (120, 50):
        path = FIXTURES / 'antigravity_1.5.28_hint' / f'idle_accept_edits_{width}.ansi'
        drawn, shown = path.read_text().splitlines(), plain(path).splitlines()
        at = next(i for i, line in enumerate(shown) if line.startswith('> Accept-edits'))
        text = re.sub(f'(?m)^{re.escape(shown[at])}$', lambda _: drawn[at], text)
    return text


def composers():
    """agy's composer idle (1.5.28) and while agy works (1.5.25), at 120 and 50 columns."""
    for name, path in (('idle 120', 'antigravity_1.5.28_hint/idle_accept_edits_120.ansi'),
                       ('idle 50', 'antigravity_1.5.28_hint/idle_accept_edits_50.ansi'),
                       ('working 120', 'antigravity_1.5.25_busy/busy_before_send.ansi'),
                       ('working 50', 'antigravity_1.5.25_busy/busy_narrow50.ansi')):
        yield name, plain(FIXTURES / path)


def agy_screens():
    """Every agy capture in fixtures/, as `capture-pane -p` gives it."""
    for path in sorted(FIXTURES.glob('antigravity*/**/*')):
        if path.is_file() and path.suffix in ('.ansi', '.txt'):
            yield path, plain(path)


class QuestionScreenTests(RawKeyRouteTests):
    """B1415 r1 #1: one check, before the composer and panel checks, on every raw route: /key, /type, menu, pick."""

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(terminal, 'verify'))
        self.enterContext(patch.object(server, 'screen_write'))
        self.enterContext(patch.object(server.pane_transition, 'check'))
        self.enterContext(patch.object(server, 'task_user_delivery'))
        self.enterContext(patch.object(server.attention.STORE, 'clear'))
        typed = terminal.type_text
        self.enterContext(patch.object(server, 'type_text', side_effect=lambda *args, **kwargs: typed(
            *args, run=self.run, sleep=lambda _: None, **kwargs)))

    def typed_after(self, before, after):
        """The pane shows `before` until Tether types, then `after` (the capture right before Enter reads it). A
        styled capture draws agy's placeholder in its own style, as tmux gives it (styled_placeholder)."""
        def capture(entry, run=None, *, styled=False, **_):
            shown = after if self.run.call_args_list else before
            return styled_placeholder(shown) if styled else shown
        self.capture.side_effect = capture

    def type(self, text='1'):
        handler = object.__new__(server.Handler)
        handler.path = '/mobile/api/type'
        payload = json.dumps({'session': '%12', 'thread': 'chat', 'text': text, 'enter': True}).encode()
        handler.rfile = io.BytesIO(payload)
        handler.headers = {'Host': 'phone.test', 'Origin': 'http://phone.test',
                           'X-Codex-Mobile': '1', 'Content-Length': str(len(payload))}
        handler.respond = Mock()
        handler.deny = Mock(return_value=False)
        handler.do_POST()
        return handler.respond.call_args.args

    def test_the_composer_check_alone_takes_the_reviewers_screen(self):
        # Why the question check must run first: inside the rules the question reads as a composer draft.
        for width in (120, 50):
            with self.subTest(width=width):
                lines = unknown_question(width, inside=True).splitlines()
                self.assertTrue(terminal.antigravity_input_box(lines, busy_ok=True))
                self.assertTrue(terminal.agy_question_on_screen(lines))

    def test_an_unknown_question_takes_no_key_and_no_text(self):
        # Inside the composer's frame the rows refuse (review r2 #7: rows inside the input boundary stay ambiguous).
        # A whole list with no composer, and each broken list, refuse too (review r2 #1).
        frames = [(f'inside {width}', unknown_question(width, True)) for width in (120, 50)]
        frames += [('whole', 'Do you want to proceed?\n> 1. Yes\n  2. No\n'), *broken_lists()]
        for (name, frame), (version, note) in itertools.product(
                frames, (('1.5.30', VERSION), (None, UNKNOWN_VERSION[:30]))):
            self.entry['agent_version'] = version
            for route, key in [('key', key) for key in KEYS] + [('type', '1'), ('type', 'y')]:
                with self.subTest(name=name, version=version, route=route, key=key):
                    self.capture.return_value = frame
                    self.run.reset_mock()
                    status, payload = self.request(key) if route == 'key' else self.type(key)
                    self.assertEqual(status, 409)
                    self.run.assert_not_called()
                    self.assertRegex(payload['error'], note)
                    self.assertIn('Antigravity CLI 1.5.30', payload['error'])
                    self.assertNotIn(terminal.AGY_CHECKED_VERSION, payload['error'])

    def test_no_text_reaches_a_known_chooser(self):
        for version, note in (('1.5.30', VERSION), (None, UNKNOWN_VERSION)):
            self.entry['agent_version'] = version
            for name, text, _ in (*command_screens(), *file_screens()):
                with self.subTest(version=version, name=name):
                    self.capture.return_value = text
                    self.run.reset_mock()
                    status, payload = self.type('1')
                    self.assertEqual(status, 409)
                    self.run.assert_not_called()
                    self.assertRegex(payload['error'], note)

    def test_a_numbered_reply_above_the_composer_takes_keys_and_text(self):
        # Review r2 #7: numbered transcript text above a separate, complete composer is not a question.
        reply = '\n'.join(['● Steps:', '  1. Open the file', '  2. Run the tests', ''])
        for width in (120, 50):
            composer = plain(FIXTURES / 'antigravity_1.5.28_hint' / f'idle_accept_edits_{width}.ansi')
            lines = composer.splitlines()
            at = next(i for i, line in enumerate(lines) if line.startswith('> Accept-edits'))
            for name, frame in (('question', unknown_question(width, inside=False)),
                                ('reply', '\n'.join([*lines[:at - 1], reply, *lines[at - 1:]]))):
                with self.subTest(width=width, name=name):
                    self.capture.side_effect = None
                    self.capture.return_value = frame
                    self.run.reset_mock()
                    self.assertEqual(self.request('Escape'), (200, {'accepted': True}))
                    self.run.reset_mock()
                    self.typed_after(frame, with_draft(frame, 'hi'))
                    self.assertEqual(self.type('hi'), (200, {'accepted': True}))
                    self.assertEqual([c.args[0][-1] for c in self.run.call_args_list], ['hi', 'Enter'])

    def test_the_fallback_takes_only_rows_a_whole_composer_bounds(self):
        # Review r2 #1, #7: the numbered-row check alone, with no approval card to catch the screen first. Rows count
        # as transcript only above a whole composer: a broken list, a list with no composer and rows inside or below
        # the composer each refuse.
        for name, frame in broken_lists():
            with self.subTest(name=name):
                self.assertTrue(terminal.agy_question_on_screen(frame.splitlines()))
        self.assertTrue(terminal.agy_question_on_screen('Do you want to proceed?\n> 1. Yes\n  2. No'.splitlines()))
        for name, composer in composers():
            with self.subTest(name=name):
                self.assertFalse(terminal.agy_question_on_screen(composer.splitlines()))
                below = composer + '\nPick one\n> 1. Yes\n  2. No'
                self.assertTrue(terminal.agy_question_on_screen(below.splitlines()))
        for width in (120, 50):
            with self.subTest(width=width):
                self.assertTrue(terminal.agy_question_on_screen(unknown_question(width, inside=True).splitlines()))
                self.assertFalse(terminal.agy_question_on_screen(unknown_question(width, inside=False).splitlines()))

    def test_rows_below_the_composer_take_no_key(self):
        # A numbered row on or below the composer's top rule is not proven transcript.
        for width in (120, 50):
            composer = plain(FIXTURES / 'antigravity_1.5.28_hint' / f'idle_accept_edits_{width}.ansi')
            with self.subTest(width=width):
                self.capture.return_value = composer + '\nPick one\n> 1. Yes\n  2. No'
                self.run.reset_mock()
                self.assertEqual(self.request('Enter')[0], 409)
                self.run.assert_not_called()

    def test_text_still_reaches_the_composer(self):
        for name, composer in composers():
            with self.subTest(name=name):
                self.run.reset_mock()
                self.typed_after(composer, with_draft(composer, 'hi there'))
                self.assertEqual(self.type('hi there'), (200, {'accepted': True}))
                self.assertEqual([c.args[0][-1] for c in self.run.call_args_list], ['hi there', 'Enter'])

    def test_a_chooser_that_opens_after_typing_gets_no_enter(self):
        # Review r2 #2: the first check passed, then agy opened a chooser before Enter. The capture right before Enter
        # sees it: the text stays in the pane, and no Enter reaches the chooser's selected row.
        choosers = [('four 120 row 3', cursor_at(plain(COMMANDS['1.5.30 four 120']), 3)),
                    ('four 50 row 3', cursor_at(plain(COMMANDS['1.5.30 four 50']), 3)),
                    ('create 120', screen('create_120')), ('access 50', screen('access_50')),
                    ('trust 50', plain(FIXTURES / 'antigravity_1.5.25_trust' / 'trust_50.ansi')),
                    *list(broken_lists())[:3]]
        for (name, composer), (chooser, after) in [*itertools.product(composers(), choosers), *(
                ((name, composer), ('rows below the draft', with_draft(composer, '1') + '\nPick one\n> 1. Yes\n  2. No'))
                for name, composer in composers())]:
            with self.subTest(composer=name, chooser=chooser):
                self.run.reset_mock()
                self.typed_after(composer, after)
                status, payload = self.type('1')
                self.assertEqual(status, 409)
                self.assertEqual([c.args[0][-1] for c in self.run.call_args_list], ['1'])
                self.assertIn('did not press Enter', payload['error'])

    def test_a_composer_without_the_typed_text_gets_no_enter(self):
        # Anything but the composer ending with the typed text refuses: the placeholder, other text, no composer.
        for name, composer in composers():
            for label, after in (('unchanged', composer), ('other text', with_draft(composer, 'other')),
                                 ('no composer', '\n'.join(composer.splitlines()[:5]))):
                with self.subTest(composer=name, after=label):
                    self.run.reset_mock()
                    self.typed_after(composer, after)
                    status, payload = self.type('hi')
                    self.assertEqual(status, 409)
                    self.assertEqual([c.args[0][-1] for c in self.run.call_args_list], ['hi'])
                    self.assertIn('did not press Enter', payload['error'])

    def test_slash_text_gets_enter_only_on_its_own_menu_row(self):
        # Review r3 #1: Enter on agy's command menu runs the highlighted row. "/mo" highlights /model and "/"
        # highlights /add-dir (real captures): each refuses. A whole command on its own row, or one with arguments
        # and no menu, gets Enter (antigravity_command_screen_ready, as /send checks it).
        slash = FIXTURES / 'antigravity_1.5.25_slash'
        refused = [('/mo', slash / 'partial_settled_w120.ansi'), ('/mo', slash / 'partial_settled_w50.ansi'),
                   ('/mo', FIXTURES / 'antigravity_1.5.26_slash' / 'partial_settled_w50.ansi'),
                   ('/', FIXTURES / 'antigravity_1.5.28_menus' / 'neon_high_auto_slash_w120.ansi'),
                   ('/', FIXTURES / 'antigravity_1.5.28_menus' / 'neon_high_auto_slash_w50.ansi')]
        accepted = [('/model', slash / 'model_settled_w120.ansi'), ('/help', slash / 'help_settled_w50.ansi'),
                    ('/cs', slash / 'cs_settled_w120.ansi'),
                    ('/rename b878 probe name', slash / 'args_settled_w50.ansi')]
        for (name, composer), (text, path) in itertools.product(list(composers())[:2], refused + accepted):
            with self.subTest(composer=name, text=text, after=path.name):
                self.run.reset_mock()
                self.typed_after(composer, plain(path))
                status, payload = self.type(text)
                sent = [c.args[0][-1] for c in self.run.call_args_list]
                if (text, path) in accepted:
                    self.assertEqual((status, sent), (200, [text, 'Enter']))
                else:
                    self.assertEqual((status, sent), (409, [text]))
                    self.assertIn('highlighted in the command menu', payload['error'])

    def test_enter_needs_the_draft_exactly_with_its_spaces(self):
        # Review r4 replay: the space-free compare took "copy log .txt" for "copy log.txt" and "move to now here" for
        # "move to nowhere". A single row must match exactly; a draft agy wrapped still passes.
        for name, composer in composers():
            width = len(terminal.ANSI_SGR.sub('', composer).splitlines()[
                terminal.antigravity_input_box(composer.splitlines(), busy_ok=True)[0] - 1])
            cases = [('copy log.txt', 'copy log .txt'), ('move to nowhere', 'move to now here'),
                     ('copy log.txt', 'copy  log.txt'), ('copy log.txt', 'copylog.txt'), ('move to nowhere', None),
                     ('copy log.txt', None)]
            for typed, block in wrap_blocks(width):
                if len(block) > 1:
                    cases.append((typed, block))
            for typed, shown in cases:
                with self.subTest(composer=name, typed=typed, shown=shown):
                    rows = [typed] if shown is None else [shown] if isinstance(shown, str) else shown
                    self.run.reset_mock()
                    self.typed_after(composer, with_rows(composer, rows))
                    status, payload = self.type(typed)
                    keys = [c.args[0][-1] for c in self.run.call_args_list]
                    if isinstance(shown, str):
                        self.assertEqual((status, keys), (409, [typed]))
                        self.assertIn('exactly the typed text', payload['error'])
                    else:
                        self.assertEqual((status, keys), (200, [typed, 'Enter']))

    def test_a_row_break_drops_spaces_only_where_agy_wraps(self):
        # The real wrapped drafts from agy 1.5.30 match their typed text; any other space change on them does not.
        for width in (50, 120):
            blocks = wrap_blocks(width)
            self.assertGreaterEqual(sum(len(rows) > 1 for _, rows in blocks), 5)
            for typed, rows in blocks:
                with self.subTest(width=width, typed=typed[:30]):
                    self.assertTrue(terminal.agy_draft_is(rows, width, typed))
                    self.assertTrue(terminal.agy_draft_is(rows, width, typed + ' '))  # tmux cuts trailing spaces
                    # One space more or less inside a row (not at a row break, where agy shows no difference).
                    last = rows[-1]
                    seen = len(last) - len(last.lstrip(' ')) + 1  # after the row's first visible character
                    self.assertFalse(terminal.agy_draft_is([*rows[:-1], last[:seen] + ' ' + last[seen:]], width, typed))
                    for at, row in enumerate(rows):
                        if ' ' in row.strip(' '):
                            inner = row.index(' ', len(row) - len(row.lstrip(' ')))
                            joined = [*rows[:at], row[:inner] + row[inner + 1:], *rows[at + 1:]]
                            self.assertFalse(terminal.agy_draft_is(joined, width, typed))
                    self.assertFalse(terminal.agy_draft_is(rows, None if len(rows) > 1 else width, typed + 'x'))
        # A break where the next word fits, or inside a word on a row that is not full, is not agy's wrap.
        self.assertFalse(terminal.agy_draft_is(['move to now', 'here'], 50, 'move to nowhere'))
        self.assertFalse(terminal.agy_draft_is(['move to', 'nowhere'], 50, 'move to nowhere'))
        self.assertFalse(terminal.agy_draft_is(['x' * 46, 'yy'], 50, 'x' * 46 + 'yy'))
        self.assertTrue(terminal.agy_draft_is(['x' * 47, 'yy'], 50, 'x' * 47 + 'yy'))
        self.assertTrue(terminal.agy_draft_is(['x' * 44, 'yy zz'], 50, 'x' * 44 + '   yy zz'))  # 3 spaces fit on 47
        self.assertFalse(terminal.agy_draft_is(['x' * 44, 'yy zz'], 50, 'x' * 44 + '    yy zz'))  # the 4th does not
        self.assertFalse(terminal.agy_draft_is([], 50, 'x'))

    def test_enter_needs_an_empty_draft_and_exactly_the_typed_text(self):
        # Review r3 #2: the reviewer's unchanged "/rename b1304 probe" draft took "probe" and a space, and Enter sent
        # the draft. Now a draft before typing refuses, and nothing is typed; after typing, the draft must be exactly
        # the typed text, with no menu under the composer.
        for (name, composer), text in itertools.product(composers(), ('probe', ' ', 'x')):
            with self.subTest(composer=name, text=text):
                self.run.reset_mock()
                drafted = with_draft(composer, '/rename b1304 probe')
                self.typed_after(drafted, drafted)
                status, payload = self.type(text)
                self.assertEqual(status, 503)
                self.assertTrue(payload['draft'])
                self.assertIn('typed nothing', payload['error'])
                self.run.assert_not_called()
        slash = FIXTURES / 'antigravity_1.5.25_slash'
        for name, composer in composers():
            menu = re.sub(r'(?m)^> /mo$', '> mo', plain(slash / 'partial_settled_w120.ansi'), count=1)
            self.assertIn('\n> mo\n', menu)
            for label, after in (('more text', with_draft(composer, 'oh hi')), ('menu below', menu)):
                with self.subTest(composer=name, after=label):
                    text = 'hi' if label == 'more text' else 'mo'
                    self.run.reset_mock()
                    self.typed_after(composer, after)
                    status, payload = self.type(text)
                    self.assertEqual(status, 409)
                    self.assertEqual([c.args[0][-1] for c in self.run.call_args_list], [text])
                    self.assertIn('exactly the typed text', payload['error'])
            # Only spaces, a space before the slash (agy opens no menu), and wide characters (AGY_UNCHECKABLE).
            for text in ('   ', ' /model', '  /rename b878 probe name', '/rename 日本語'):
                with self.subTest(composer=name, text=text):
                    self.run.reset_mock()
                    self.typed_after(composer, composer)
                    status, payload = self.type(text)
                    self.assertEqual(status, 503)
                    self.assertIn('nothing', payload['error'])
                    self.run.assert_not_called()

    def test_the_status_report_of_a_pending_tool_refuses_every_raw_route(self):
        # Review r3 #3: agy reports tool_confirmation_pending while the screen shows only the working composer (real
        # captures at 120 and 50). _live_status shows an approval, so raw Enter, /type and Stop refuse. Control: the
        # same screens without the report take Enter, typed text and Escape.
        for (name, composer), pending in itertools.product(list(composers())[2:], (True, False)):
            with self.subTest(composer=name, pending=pending), patch.object(
                    terminal, 'current_report', return_value={'tool_confirmation_pending': pending}):
                live = terminal._live_status(self.entry, self.run, composer, read_only=True, screen_only=True)
                self.assertEqual(live['state'] == 'Approval', pending)
                results = []
                self.capture.side_effect = None
                self.capture.return_value = composer
                self.run.reset_mock()
                results.append((self.request('Enter')[0], [c.args[0][-1] for c in self.run.call_args_list]))
                self.run.reset_mock()
                self.typed_after(composer, with_draft(composer, '1'))
                results.append((self.type('1')[0], [c.args[0][-1] for c in self.run.call_args_list]))
                self.capture.side_effect = None
                self.capture.return_value = composer
                self.run.reset_mock()
                try:
                    terminal.stop_antigravity(self.entry, self.run)
                    results.append((200, [c.args[0][-1] for c in self.run.call_args_list]))
                except terminal.AntigravityStopRefused as refused:
                    self.assertIn('shows a question', str(refused))
                    self.assertRegex(str(refused), VERSION)
                    results.append((409, [c.args[0][-1] for c in self.run.call_args_list]))
                if pending:
                    self.assertEqual(results, [(409, []), (409, []), (409, [])])
                else:
                    self.assertEqual(results, [(200, ['Enter']), (200, ['1', 'Enter']), (200, ['Escape'])])

    def test_stop_refuses_a_question_inside_a_working_composer(self):
        # Review r3 #4: the round 2 numbered approval inside the working composer, with and without a blank line
        # between its rows. The spinner says agy works, but Stop refuses before it reads that. Control: the plain
        # working composer takes Escape.
        for name, composer in list(composers())[2:]:
            lines = composer.splitlines()
            start, _ = terminal.antigravity_input_box(lines, busy_ok=True)
            for label, rows in (('rows', ['  1. Yes', '  2. No']), ('blank', ['  1. Yes', '', '  2. No']),
                                ('none', None)):
                frame = composer if rows is None else '\n'.join(
                    [*lines[:start], '> Do you want to proceed?', *rows, *lines[start + 1:]])
                with self.subTest(composer=name, question=label):
                    self.assertIs(terminal.antigravity_stop_state(frame), True)
                    self.capture.side_effect = None
                    self.capture.return_value = frame
                    self.run.reset_mock()
                    if rows is None:
                        terminal.stop_antigravity(self.entry, self.run)
                        self.assertEqual([c.args[0][-1] for c in self.run.call_args_list], ['Escape'])
                        continue
                    self.assertEqual(self.request('Enter')[0], 409)
                    with self.assertRaisesRegex(terminal.AntigravityStopRefused, 'shows a question') as refused:
                        terminal.stop_antigravity(self.entry, self.run)
                    self.assertRegex(str(refused.exception), VERSION)
                    self.run.assert_not_called()

    def test_an_approval_after_typing_gets_no_enter(self):
        # Review r2 #1, #2: an approval Tether detects in the capture right before Enter refuses, also when agy's
        # composer below it shows the typed text.
        card = {'_trust': False, '_agy_mcp': False, '_agy_run_question': False, '_agy_question': None,
                'actionable': False}
        for name, composer in composers():
            with self.subTest(name=name):
                self.run.reset_mock()
                self.typed_after(composer, with_draft(composer, 'hi'))
                with patch.object(terminal, 'approval',
                                  side_effect=lambda *_, **__: card if self.run.call_args_list else None):
                    status, payload = self.type('hi')
                self.assertEqual(status, 409)
                self.assertEqual([c.args[0][-1] for c in self.run.call_args_list], ['hi'])
                self.assertIn('did not press Enter', payload['error'])

    def test_the_placeholder_is_not_the_typed_text(self):
        # agy draws its hint in the composer until the typed text shows. Typed text that ends like the hint gets no
        # Enter while the hint shows (the styled capture tells the hint from text).
        for width in (120, 50):
            styled = (FIXTURES / 'antigravity_1.5.28_hint' / f'idle_accept_edits_{width}.ansi').read_text()
            hint = plain(FIXTURES / 'antigravity_1.5.28_hint' / f'idle_accept_edits_{width}.ansi')
            last = next(line for line in hint.splitlines() if line.startswith('> Accept-edits')).split()[-1]
            with self.subTest(width=width, text=last):
                self.run.reset_mock()
                self.typed_after(styled, styled)
                status, payload = self.type(last)
                self.assertEqual(status, 409)
                self.assertEqual([c.args[0][-1] for c in self.run.call_args_list], [last])
                self.assertIn('did not press Enter', payload['error'])

    def test_menu_and_pick_refuse_an_unknown_question(self):
        items = [{'text': 'Yes', 'selected': True}, {'text': 'No', 'selected': False}]
        menu = {'question': 'Do you want to proceed?', 'options': [
            {'id': 1, 'text': 'Yes', 'selected': True, 'detail': ''}, {'id': 2, 'text': 'No', 'selected': False, 'detail': ''}]}
        with patch.object(terminal, 'read_picker', return_value={'items': items, 'title': 'x'}), \
                patch.object(terminal, 'verified_numbered_menu', return_value=menu):
            frames = [(f'inside {width}', unknown_question(width, True)) for width in (120, 50)]
            for (name, frame), route in itertools.product([*frames, *broken_lists()], ('menu', 'pick')):
                with self.subTest(name=name, route=route):
                    self.capture.return_value = frame
                    self.run.reset_mock()
                    with self.assertRaisesRegex(terminal.ScreenPromptChanged, VERSION):
                        if route == 'menu':
                            terminal.menu_choose(self.entry, 2, 'No', run=self.run, sleep=lambda _: None)
                        else:
                            terminal.picker_choose(self.entry, 1, ['Yes', 'No'], then='Enter', run=self.run,
                                                   heading='x')
                    self.run.assert_not_called()

    def test_the_question_check_matches_every_agy_capture(self):
        # Over-blocking check: on the captures it flags exactly the questions Tether shows as a card (folder trust has
        # unnumbered rows and its own refusal), and never a composer or panel without one.
        seen = 0
        for path, text in agy_screens():
            lines = text.splitlines()
            card = terminal.approval(text, agent='antigravity')
            with self.subTest(path=path.relative_to(FIXTURES)):
                self.assertEqual(terminal.agy_question_on_screen(lines), bool(card and not card['_trust']))
                seen += 1
        self.assertGreater(seen, 300)


class ChooserCardTests(ChooserHarness):
    def test_each_agy_chooser_card_offers_no_raw_key(self):
        # The page shows key buttons only where the server takes them: screenKeys [] gives Open terminal instead.
        for name, text, _ in (*command_screens(), *file_screens()):
            with self.subTest(name=name):
                shown = self.show(name, text)
                self.assertEqual(shown['screenKeys'], [])

    def test_a_new_instance_has_a_new_id(self):
        # The legacy page clears a choice on a new id (B1415 r1 #3); the next poll keeps the id.
        for name, (first, again, later) in agy_instance_cards(self).items():
            with self.subTest(name=name):
                self.assertEqual(first['id'], again['id'])
                self.assertEqual(first['text_id'], later['text_id'])
                self.assertNotEqual(first['id'], later['id'])
                self.assertEqual(later['screenKeys'], [])
                self.assertTrue(later['actionable'])


class CaptureLastTests(ChooserHarness):
    """B1391's order for the 4-row command chooser and the file choosers: observe the identity, then a fresh capture
    that must equal the checked screen, then the key."""

    def setUp(self):
        super().setUp()
        self.events = []
        observe = approval_identity.observe

        def observed(*args, **kwargs):
            self.events.append('observe')
            return observe(*args, **kwargs)
        self.enterContext(patch.object(approval_identity, 'observe', side_effect=observed))

    def run_tmux(self, command, **kwargs):
        self.events.append('capture' if command[1] == 'capture-pane' else command[-1])
        return super().run_tmux(command, **kwargs)

    def command_frames(self, width):
        return [plain(path) for path in REAL_FRAMES[width]]

    def answer(self, name, text, frames, **answer):
        shown = self.show(name, text)
        self.frames = frames
        self.captures = 0
        self.events.clear()
        terminal.respond_approval(self.entry, shown['id'], run=self.run_tmux, **answer)

    def assert_capture_last(self):
        keys = [at for at, event in enumerate(self.events) if event not in ('capture', 'observe')]
        self.assertTrue(keys)
        for at in keys:
            self.assertEqual(self.events[at - 2:at], ['observe', 'capture'], self.events[:at + 1])

    def test_the_command_chooser_captures_after_observe(self):
        for width in (120, 50):
            for choice, keys in ((1, ['Enter']), (2, ['Down', 'Enter']), (4, ['Down'] * 3 + ['Enter'])):
                with self.subTest(width=width, choice=choice):
                    frames = self.command_frames(width)
                    self.answer(f'four {width}', frames[0], frames, choice=choice)
                    self.assertEqual(self.keys, keys)
                    self.assert_capture_last()

    def test_the_file_choosers_capture_after_observe(self):
        for name in ('create_120', 'edit_50', 'access_120'):
            for answer, keys in (({'action': 'approve'}, ['Enter']), ({'choice': 2}, ['Down', 'Enter'])):
                with self.subTest(name=name, answer=answer):
                    self.answer(name, screen(name), [screen(name), after_down(screen(name))], **answer)
                    self.assertEqual(self.keys, keys)
                    self.assert_capture_last()

    def test_a_cursor_move_after_observe_sends_no_key(self):
        # The capture after observe differs from the checked screen: no key, and the refusal names the version agy
        # reports, or says it is unknown and names 1.5.30. Never AGY_CHECKED_VERSION.
        cases = (('four 120', self.command_frames(120), 3), ('four 50', self.command_frames(50), 2),
                 ('create_120', [screen('create_120'), after_down(screen('create_120'))], None),
                 ('access_120', [screen('access_120'), after_down(screen('access_120'))], None))
        for (name, frames, moved), (version, note) in itertools.product(
                cases, (('1.5.30', VERSION), (None, UNKNOWN_VERSION))):
            with self.subTest(name=name, version=version):
                self.entry['agent_version'] = version
                shown = self.show(name, frames[0])
                self.frames = frames
                self.captures = 0
                self.events.clear()
                # The first look reads capture 1 and observes; capture 2 after it is the last one before Enter.
                self.changes = {2: (lambda text: frames[moved - 1]) if moved else after_down}
                with self.assertRaisesRegex(RuntimeError, note) as raised:
                    terminal.respond_approval(self.entry, shown['id'], action='approve', run=self.run_tmux)
                self.assertNotIn(terminal.AGY_CHECKED_VERSION, str(raised.exception))
                self.assertEqual(self.keys, [])
                self.assertEqual(self.events[-2:], ['observe', 'capture'])
                self.changes = {}

    def test_a_second_mark_after_down_sends_no_enter(self):
        # B1360 r3 #2 on the 2-row command chooser, through respond_approval: after Down the frame shows the mark on
        # the expected row and on row 1 too. The wait refuses: no Enter.
        text = screen('command_short_120')
        two = cursor_at(text, 2).replace('  1. ', '> 1. ', 1)
        self.entry['agent_version'] = '1.5.30'
        with patch.object(terminal, 'agy_confirm_command', side_effect=lambda entry, card: card):
            shown = self.show('command_short_120', text)
            self.frames = [text, two]
            self.captures = 0
            with self.assertRaisesRegex(RuntimeError, VERSION):
                terminal.respond_approval(self.entry, shown['id'], choice=2, run=self.run_tmux)
        self.assertEqual(self.keys, ['Down'])


TRUST = FIXTURES / 'antigravity_1.5.25_trust'


def trust_frames(width):
    """agy 1.5.25 folder trust: Yes selected, then No after Down. Only the mark moves."""
    text = plain(TRUST / f'trust_{width}.ansi')
    return [text, text.replace('> Yes, I trust', '  Yes, I trust', 1).replace('  No, exit', '> No, exit', 1)]


class AnswerPathTests(CaptureLastTests):
    """B1415 r1 #2, #4 through respond_approval: every actionable agy approval, folder trust too, captures last after
    observe, and every capture after the first look must be the checked screen with one mark moved on the path."""

    def cases(self):
        """(name, frames, choice, transient change of the request) for each agy chooser at 120 and 50 columns."""
        for width in (120, 50):
            yield f'four {width}', self.command_frames(width), 4, lambda text: text.replace('sleep 2', 'sleep 3', 1)
            yield f'trust {width}', trust_frames(width), 2, lambda text: text.replace('/workspace/probe', '/workspace/other', 1)
        for name in ('create_120', 'create_50', 'edit_50', 'access_120'):
            frames = [screen(name), after_down(screen(name))]
            yield name, frames, 2, lambda text: text.replace('.env', '.envrc', 1)

    def clean(self, name, frames, choice):
        shown = self.show(name, frames[0])
        self.frames = frames
        self.captures = 0
        self.events.clear()
        terminal.respond_approval(self.entry, shown['id'], choice=choice, run=self.run_tmux)
        return shown, self.captures, self.events.count('observe')

    def test_a_diff_chooser_with_the_review_hint_takes_yes_and_no(self):
        # Review r3 #6: agy adds " · ctrl+r Review" to the footer while it has an artifact to review (B1359,
        # REVIEW_SCREEN). No on such a create or edit chooser sent Down and then refused Enter.
        def hint(text):
            return re.sub(r'(?m)^(  ↑/↓ Navigate · f full diff)$', r'\1 · ctrl+r Review', text, count=1)
        for name, text in [(name, screen(name)) for name in ('create_120', 'edit_120')] + [
                ('review screen', REVIEW_SCREEN)]:
            frames = [hint(text), after_down(hint(text))]
            self.assertIn('Navigate · tab Amend · f full diff · ctrl+r Review', frames[1])
            for choice, keys in ((1, ['Enter']), (2, ['Down', 'Enter'])):
                with self.subTest(name=name, choice=choice):
                    self.answer(name, frames[0], frames, choice=choice)
                    self.assertEqual(self.keys, keys)
                    self.assert_capture_last()
        for name in ('create_50', 'edit_50'):
            # The No footer is 56 columns there: no 50-column pane shows it on one row (B2000 review r1).
            with self.subTest(name=name):
                after = after_down(hint(screen(name)))
                self.assertFalse(terminal.approval(after, agent='antigravity')['actionable'])

    def test_trust_captures_after_observe(self):
        for width in (120, 50):
            for choice, keys in ((1, ['Enter']), (2, ['Down', 'Enter'])):
                with self.subTest(width=width, choice=choice):
                    frames = trust_frames(width)
                    self.answer(f'trust {width}', frames[0], frames, choice=choice)
                    self.assertEqual(self.keys, keys)
                    self.assert_capture_last()

    def test_a_cursor_move_during_the_last_observe_sends_no_key(self):
        # The reviewer's case on trust: No is selected, and the cursor moves to Yes during the observe right before
        # Enter. Then the same on each chooser: the cursor moves back to the start row.
        for name, frames, choice, _ in self.cases():
            with self.subTest(name=name):
                _, _, observes = self.clean(name, frames, choice)
                shown = self.show(name, frames[0])
                self.frames = list(frames)
                self.captures = 0
                self.events.clear()
                calls = 0
                observe = approval_identity.observe

                def moved(*args, **kwargs):
                    nonlocal calls
                    calls += 1
                    self.events.append('observe')
                    if calls == observes:  # the observe of the read right before Enter
                        self.frames[:] = [frames[0]] * len(frames)
                    return observe(*args, **kwargs)
                with patch.object(approval_identity, 'observe', side_effect=moved), \
                        self.assertRaisesRegex(RuntimeError, VERSION):
                    terminal.respond_approval(self.entry, shown['id'], choice=choice, run=self.run_tmux)
                self.assertNotIn('Enter', self.keys)

    def test_each_capture_after_the_first_look_must_be_the_checked_screen(self):
        # Review r1 #4: one capture drawn wrong, then the right screen again (agy can revert). Each refuses: no Enter.
        for name, frames, choice, request in self.cases():
            rows = terminal.approval(frames[0], agent='antigravity')['_agy_rows_at']

            def no_mark(text):
                return '\n'.join('  ' + line[2:] if at in rows and line.startswith('> ') else line
                                  for at, line in enumerate(text.splitlines()))

            def two_marks(text):
                return '\n'.join('> ' + line[2:] if at in rows else line for at, line in enumerate(text.splitlines()))
            _, captures, _ = self.clean(name, frames, choice)
            self.assertGreater(captures, 4)
            for (label, change), at in itertools.product(
                    (('no mark', no_mark), ('two marks', two_marks), ('request', request)), range(2, captures + 1)):
                with self.subTest(name=name, change=label, capture=at):
                    shown = self.show(name, frames[0])
                    self.frames = frames
                    self.captures = 0
                    self.changes = {at: change}
                    with self.assertRaisesRegex(RuntimeError, VERSION):
                        terminal.respond_approval(self.entry, shown['id'], choice=choice, run=self.run_tmux)
                    self.assertNotIn('Enter', self.keys)
                    self.changes = {}


    def test_only_the_expected_diff_footer_may_change(self):
        # Review r2 #4: a footer line may change during a cursor move only on a create or edit chooser, and only to
        # the footer agy draws for the row the mark is on. Each other footer change, at any capture, sends no Enter.
        def amend(text):
            return text.replace('Navigate · f full', 'Navigate · tab Amend · f full', 1)

        def no_amend(text):
            return text.replace('Navigate · tab Amend · ', 'Navigate · ', 1)

        def odd(text):
            return re.sub(r'(?m)^(  ↑/↓ Navigate.*)$', r'\1 · x', text, count=1)

        def other_line(text):
            # a change on a line that is neither a chooser row nor the footer: the last line of the screen
            lines = text.splitlines()
            return '\n'.join([*lines[:-1], lines[-1] + ' x'])

        def access_amend(text):
            return re.sub(r'(?m)^  ↑/↓ Navigate$', '  ↑/↓ Navigate · tab Amend', text, count=1)
        cases = [(f'four {width}', self.command_frames(width), 4, label, change)
                 for width in (120, 50) for label, change in (('no amend', no_amend), ('odd', odd))]
        for name in ('access_120', 'access_50'):
            cases += [(name, [screen(name), after_down(screen(name))], choice, label, change)
                      for choice in (1, 2) for label, change in (('amend', access_amend), ('odd', odd))]
        for name in ('create_120', 'edit_50'):
            frames = [screen(name), after_down(screen(name))]
            cases += [(name, frames, 1, 'amend on Yes', amend), (name, frames, 2, 'no amend on No', no_amend),
                      (name, frames, 1, 'odd', odd), (name, frames, 2, 'odd', odd),
                      (name, frames, 2, 'other line', other_line)]
        for name, frames, choice, label, change in cases:
            _, captures, _ = self.clean(name, frames, choice)
            hits = 0
            for at in range(2, captures + 1):
                shown = self.show(name, frames[0])
                self.frames = frames
                self.captures = 0
                drawn = []

                def changed(text, change=change):
                    drawn.append(change(text) != text)
                    return change(text)
                self.changes = {at: changed}
                try:
                    terminal.respond_approval(self.entry, shown['id'], choice=choice, run=self.run_tmux)
                except RuntimeError as error:
                    refused = error
                else:
                    refused = None
                self.changes = {}
                if not any(drawn):
                    continue  # this capture shows a frame the change leaves as it is
                hits += 1
                with self.subTest(name=name, choice=choice, change=label, capture=at):
                    self.assertIsNotNone(refused)
                    self.assertRegex(str(refused), VERSION)
                    self.assertNotIn('Enter', self.keys)
            with self.subTest(name=name, choice=choice, change=label):
                self.assertGreater(hits, 0)


class VersionNoteTests(ChooserHarness):
    """B1415 r1 #6: every refusal on an agy question names agy's version report, or says it is unknown, and the
    version Tether checked the question on. Never AGY_CHECKED_VERSION there."""

    def test_stop_on_a_chooser_names_the_version(self):
        for name, text in (('four 120', plain(COMMANDS['1.5.30 four 120'])), ('four 50', plain(COMMANDS['1.5.30 four 50'])),
                           ('access_120', screen('access_120')), ('create_50', screen('create_50'))):
            for version, note in (('1.5.30', VERSION), (None, UNKNOWN_VERSION)):
                with self.subTest(name=name, version=version):
                    self.entry['agent_version'] = version
                    self.frames = [text]
                    self.keys.clear()
                    with self.assertRaisesRegex(terminal.AntigravityStopRefused, note) as raised:
                        terminal.stop_antigravity(self.entry, self.run_tmux)
                    self.assertNotIn(terminal.AGY_CHECKED_VERSION, str(raised.exception))
                    self.assertEqual(self.keys, [])

    def test_trust_refusals_name_the_version(self):
        for version in ('1.5.25', None):
            self.entry['agent_version'] = version
            self.frames = [plain(TRUST / 'trust_50.ansi')]
            with self.subTest(version=version), self.assertRaisesRegex(
                    terminal.AntigravityTrustRequired, r'Tether checked this question on Antigravity CLI 1\.5\.25\.'):
                terminal.require_antigravity_key_screen(self.entry, 'Enter', self.run_tmux)

    def test_a_stale_answer_names_the_version(self):
        # The card was shown, then the question wrapped or a row was renamed: the bound answer refuses, naming 1.5.30.
        def wrap(text):
            return text.replace('Run this command?', 'Run this\ncommand?', 1)

        def rename(text):
            return text.replace('No, cancel', 'Decline', 1)
        for (name, change), (version, note) in itertools.product(
                (('wrap', wrap), ('rename', rename)), (('1.5.30', VERSION), (None, UNKNOWN_VERSION[:30]))):
            with self.subTest(change=name, version=version):
                self.entry['agent_version'] = version
                text = plain(COMMANDS['1.5.30 four 120'])
                shown = self.show('four', text)
                self.frames = [change(text)]
                self.captures = 0
                with self.assertRaisesRegex(RuntimeError, note) as raised:
                    terminal.respond_approval(self.entry, shown['id'], choice=4, run=self.run_tmux)
                self.assertIn('Antigravity CLI 1.5.30', str(raised.exception))
                self.assertNotIn(terminal.AGY_CHECKED_VERSION, str(raised.exception))
                self.assertEqual(self.keys, [])


    def test_a_scrolled_chooser_names_one_note_on_every_route(self):
        # Review r2 #5: the question scrolled off above the numbered rows. Stop, a stale bound answer and raw Enter
        # each refuse with the same note (agy_question_refusal), never the agy_screen_changed note.
        def scrolled(text):
            lines = text.splitlines()
            at = next(i for i, line in enumerate(lines) if line.rstrip().endswith('?') and not line.startswith(' '))
            return '\n'.join(lines[at + 1:])
        sources = {'four 120': plain(COMMANDS['1.5.30 four 120']), 'four 50 row 3': cursor_at(plain(COMMANDS['1.5.30 four 50']), 3),
                   'short 120': screen('command_short_120'), 'access 120': screen('access_120'),
                   'create 50': screen('create_50'), 'mcp 120': screen_mcp()}
        for (name, text), version in itertools.product(sources.items(), ('1.5.30', None, '1.5.29')):
            with self.subTest(name=name, version=version):
                self.entry['agent_version'] = version
                frame = scrolled(text)
                note = terminal.agy_screen_note(self.entry, frame)
                self.assertNotEqual(note, terminal.agy_screen_changed(self.entry))
                self.assertIn('1.5.30', note)
                errors = []
                self.frames = [frame]
                with self.assertRaises(RuntimeError) as raw:
                    terminal.require_antigravity_key_screen(self.entry, 'Enter', self.run_tmux)
                errors.append(str(raw.exception))
                with self.assertRaises(RuntimeError) as stop:
                    terminal.stop_antigravity(self.entry, self.run_tmux)
                errors.append(str(stop.exception))
                self.assertEqual(self.keys, [])
                shown = self.show(name, text)
                self.frames = [frame]
                self.captures = 0
                with self.assertRaises(RuntimeError) as stale:
                    terminal.respond_approval(self.entry, shown['id'], choice=1, run=self.run_tmux)
                errors.append(str(stale.exception))
                for error in errors:
                    self.assertTrue(error.endswith(note), (error, note))
                self.assertEqual(self.keys, [])


def screen_mcp():
    return plain(FIXTURES / 'antigravity_1.5.30_mcp' / 'mcp_120.ansi')


def agy_instance_cards(test):
    """For ui/test_legacy_menu_card.cjs (B1415 r1 #3): for the 4-row command, file and trust choosers, the card, the
    same card on the next poll, and the card after agy closed the question and drew the same one again. The last has
    the same text_id and a new id, from the real server code."""
    composer = plain(FIXTURES / 'antigravity_1.5.28_hint' / 'idle_accept_edits_120.ansi')
    cards = {}
    for name, text in (('command', plain(COMMANDS['1.5.30 four 120'])), ('file', screen('create_120')),
                       ('trust', trust_frames(120)[0])):
        first, again = test.show(name, text), test.show(name, text)
        test.frames = [composer]
        test.assertEqual(terminal.live_status(test.entry, test.run_tmux)['state'], 'Idle')
        cards[name] = [first, again, test.show(name, text)]
    return cards


def print_agy_instance_cards():
    test = ChooserCardTests('test_a_new_instance_has_a_new_id')
    test.setUp()
    try:
        print(json.dumps(agy_instance_cards(test)))
    finally:
        test.doCleanups()


class CursorMarkTests(unittest.TestCase):
    """B1360 r3 #2: the redraw rule takes a screen only with exactly one cursor mark on one of the path's rows."""

    def test_the_footer_rule_takes_only_the_verified_diff_footer(self):
        # Review r2 #4: only a create or edit chooser whose footer is the one agy draws for the selected row gets a
        # footer that may change. The access chooser with a diff footer and a create chooser with the No footer on
        # Yes get none (the card parser also marks both read-only).
        for name in ('create_120', 'edit_50'):
            with self.subTest(name=name):
                text = screen(name)
                self.assertIsNotNone(terminal.agy_amend_footer(terminal.approval(text, agent='antigravity'), text))
                wrong = text.replace('Navigate · f full', 'Navigate · tab Amend · f full', 1)
                self.assertIsNone(terminal.agy_amend_footer(terminal.approval(wrong, agent='antigravity'), wrong))
        for name in ('access_120', 'access_50'):
            with self.subTest(name=name):
                text = re.sub(r'(?m)^  ↑/↓ Navigate$', '  ↑/↓ Navigate · f full diff', screen(name))
                self.assertIsNone(terminal.agy_amend_footer(terminal.approval(text, agent='antigravity'), text))

    def test_a_missing_or_doubled_mark_is_not_a_move(self):
        for width, frames in REAL_FRAMES.items():
            base, *later = (plain(path) for path in frames)
            rows = set(terminal.approval(base, agent='antigravity')['_agy_rows_at'])
            self.assertEqual(len(rows), 4)
            with self.subTest(width=width):
                self.assertTrue(terminal.agy_cursor_moved(base, base, rows))
                for frame in later:
                    self.assertTrue(terminal.agy_cursor_moved(base, frame, rows))
                none = base.replace('> 1. ', '  1. ', 1)
                two = later[0].replace('  1. ', '> 1. ', 1)
                self.assertFalse(terminal.agy_cursor_moved(base, none, rows))
                self.assertFalse(terminal.agy_cursor_moved(base, two, rows))


if __name__ == '__main__':
    unittest.main()

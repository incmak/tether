"""B1170: the Codex folder trust card verifies as a numbered menu, bound to the folder it trusts."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from functools import partial
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest import mock
from unittest.mock import patch

import approval_identity
import choice_state
import needs
import procinfo
import terminal_input as terminal

FIXTURES = Path(__file__).with_name('fixtures')
TRUST_0177 = FIXTURES / 'codex_0.177.3_trust'
TRUST_0172 = FIXTURES / 'codex_0.172.0_canary' / 'trust-120.ansi'
BODY = ('Trust this folder? Codex can read, edit, and run files here, subject to your permission settings. Folder '
        'settings can run code automatically, even without a model request. Continue only if you trust these files. '
        'Your trust decision will be saved.')
ENTRY = {'agent': 'codex', 'id': '%9'}


def frame(name):
    return (TRUST_0177 / f'{name}.ansi').read_text()


def plain(screen):
    return re.sub(r'\x1b\[[0-9;]*m', '', screen)


class TrustCardTests(unittest.TestCase):
    def test_captured_cards_verify_with_the_folder_in_the_question(self):
        for screen, folder, cancel in (
                (frame('trust-120'), '~/.sample/codex-canary-probe/x9999-trust-git', 'Back to Agent Command Center'),
                (frame('trust-60'), '~/.sample/codex-canary-probe/x9999-trust-git', 'Back to Agent Command Center'),
                (TRUST_0172.read_text(), '~/.tether/codex-canary-probe/work-fixture', 'Back to Agent Command Center')):
            with self.subTest(folder=folder, rows=len(plain(screen).split('\n'))):
                menu = terminal.verified_numbered_menu(ENTRY, screen)
                self.assertIsNotNone(menu)
                self.assertEqual(menu['question'], f'Folder access\n{folder}\n\n{BODY}')
                self.assertEqual([(o['id'], o['text'], o['detail'], o['selected']) for o in menu['options']],
                                 [(1, 'Trust and continue', '', True), (2, cancel, '', False)])
                self.assertTrue(terminal.menu_digest(menu))

    def test_live_wrapped_and_subdirectory_cards_verify(self):
        # Live 2026-12-12, Codex 0.177.3: a long path wraps at 60 columns, and a subfolder of a git project adds the
        # note and the repository root that gets the trust.
        base = '~/.sample/.cfgdir/codex-canary/work-b1170probe'
        note = ('Note: You’re in a subdirectory of a Git project. Trusting will apply to the repository root:\n'
                f'{base}/{{name}}/trust\n\n')
        for name, folder, root in (('live-wrapped-60', f'{base}/capture-60/trust', None),
                                   ('subdir-120', f'{base}/subdir-120/trust/sub', 'subdir-120'),
                                   ('subdir-60', f'{base}/subdir-60/trust/sub', 'subdir-60')):
            with self.subTest(name):
                menu = terminal.verified_numbered_menu(ENTRY, frame(name))
                self.assertIsNotNone(menu)
                self.assertEqual(menu['question'],
                                 f'Folder access\n{folder}\n\n' + (note.format(name=root) if root else '') + BODY)
                self.assertEqual([o['text'] for o in menu['options']], ['Trust and continue', 'Back to Agent Command Center'])

    def test_a_wrapped_path_must_fill_each_row_but_the_last(self):
        screen = frame('live-wrapped-60')
        lines = screen.split('\n')
        row = next(i for i, line in enumerate(lines) if 'capture-6' in line)
        shorter = lines[row].replace('capture-6', 'capture-')
        self.assertIsNone(choice_state.codex_trust_menu('\n'.join(lines[:row] + [shorter] + lines[row + 1:])))
        spaced = lines[row + 1].replace('0/trust', ' /trust')
        self.assertIsNone(choice_state.codex_trust_menu('\n'.join(lines[:row + 1] + [spaced] + lines[row + 2:])))
        # The root path below the note follows the same rule, and the note alone names no folder.
        sub = frame('subdir-60').split('\n')
        root = max(i for i, line in enumerate(sub) if 'subdir-60' in line)
        self.assertIsNone(choice_state.codex_trust_menu('\n'.join(sub[:root] + sub[root + 2:])))

    def test_attention_offers_the_card_with_a_revision(self):
        import codex_canary
        for name in ('trust-120', 'trust-60'):
            screen = frame(name)
            with self.subTest(name), patch.dict(terminal._attention_seen, clear=True):
                terminal.attention(ENTRY, plain(screen), False, now=0, styled_screen=screen)
                found = terminal.attention(ENTRY, plain(screen), False, now=4, styled_screen=screen)
                self.assertEqual(found['reason'], 'menu')
                self.assertEqual(found['menu_verified'], terminal.menu_digest(terminal.verified_numbered_menu(ENTRY, screen)))
                self.assertTrue(found['question'].startswith('Folder access\n~/.sample/codex-canary-probe/x9999-trust-git\n'))
                # Tether offers only Back: Trust stays in the terminal. The canary's trust case takes this card.
                self.assertEqual([(row['id'], row['text']) for row in found['options']],
                                 [(2, codex_canary.TRUST_LABELS[0])])
                self.assertTrue(codex_canary._trust_menu(found))

    def test_the_revision_binds_the_folder(self):
        screen = frame('trust-120')
        other = screen.replace('x9999-trust-git', 'x9999-trust-other')
        first = terminal.menu_digest(terminal.verified_numbered_menu(ENTRY, screen))
        second = terminal.menu_digest(terminal.verified_numbered_menu(ENTRY, other))
        self.assertTrue(first and second)
        self.assertNotEqual(first, second)

    def test_each_cancel_action_pairs_with_its_hint(self):
        # Codex 0.166 to 0.177.3 label option 2 by where Esc goes: Quit, Back to Agent Command Center, Keep current directory.
        screen = frame('trust-60')
        for label, hint in (('Quit', 'esc quit'), ('Keep current directory', 'esc cancel'),
                            ('Back to Agent Command Center', 'esc back')):
            with self.subTest(label=label):
                changed = (screen.replace('Back to Agent Command Center', label)
                           .replace('esc\x1b[0;2m back \xb7 \x1b[0;1m^c\x1b[0;2m quit', f'esc\x1b[0;2m {hint.split()[1]}'))
                menu = choice_state.codex_trust_menu(changed)
                self.assertIsNotNone(menu, plain(changed))
                self.assertEqual(menu['options'][1]['text'], label)
                for other in ('quit', 'back', 'cancel'):
                    if other != hint.split()[1]:
                        wrong = changed.replace(f'esc\x1b[0;2m {hint.split()[1]}', f'esc\x1b[0;2m {other}')
                        self.assertIsNone(choice_state.codex_trust_menu(wrong), other)

    def test_cursor_on_the_second_row_still_verifies_with_the_same_revision(self):
        screen = frame('trust-120')
        moved = (screen.replace('\x1b[1;7m› 1. Trust and continue', '  1. Trust and continue')
                 .replace('  2. Back to Agent Command Center', '\x1b[1;7m› 2. Back to Agent Command Center'))
        menu = terminal.verified_numbered_menu(ENTRY, moved)
        self.assertEqual([o['selected'] for o in menu['options']], [False, True])
        self.assertEqual(terminal.menu_digest(menu), terminal.menu_digest(terminal.verified_numbered_menu(ENTRY, screen)))

    def test_repository_root_note_goes_into_the_question(self):
        lines = frame('trust-120').split('\n')
        note = ['\x1b[33m  Note: You’re in a subdirectory of a Git project. Trusting will apply to the repository root:\x1b[0m',
                '  \x1b[2m~/.sample/codex-canary-probe\x1b[0m', '']
        screen = '\n'.join(lines[:4] + note + lines[4:-3])
        menu = choice_state.codex_trust_menu(screen)
        self.assertIsNotNone(menu, plain(screen))
        self.assertEqual(menu['question'], 'Folder access\n~/.sample/codex-canary-probe/x9999-trust-git\n\n'
                         'Note: You’re in a subdirectory of a Git project. Trusting will apply to the repository root:\n'
                         '~/.sample/codex-canary-probe\n\n' + BODY)
        # The note without its root path does not say which folder gets trust.
        self.assertIsNone(choice_state.codex_trust_menu('\n'.join(lines[:4] + note[:1] + [''] + lines[4:-3])))

    def test_refuses_changed_or_incomplete_cards(self):
        screen = frame('trust-120')
        lines = screen.split('\n')
        path_row = next(i for i, row in enumerate(lines) if 'x9999-trust-git' in row)
        hint_row = next(i for i, row in enumerate(lines) if 'enter' in row)
        options = next(i for i, row in enumerate(lines) if '1. Trust and continue' in row)
        cases = {
            'no folder': '\n'.join(lines[:path_row] + lines[path_row + 1:]),
            'cut folder': screen.replace('codex-canary-probe/x9999', 'codex…x9999'),
            'restricted': screen.replace('Trust and continue', 'Open restricted'),
            'existing task': screen.replace('Trust and continue', 'Open existing task'),
            'other body': screen.replace('Your trust', 'Your saved trust'),
            'error': '\n'.join(lines[:hint_row] + ['\x1b[31m  Could not save trust.\x1b[0m', ''] + lines[hint_row:]),
            'two cursors': screen.replace('  2. Back', '› 2. Back'),
            'no cursor': screen.replace('› 1. Trust', '  1. Trust'),
            'third option': '\n'.join(lines[:options + 2] + ['  3. Something else'] + lines[options + 2:]),
            'sandbox hint': screen.replace('continue \xb7', 'continue and create sandbox \xb7'),
            'no hint': '\n'.join(lines[:hint_row] + lines[hint_row + 1:]),
            'text below hint': '\n'.join(lines[:hint_row + 1] + ['  › draft'] + lines[hint_row + 1:]),
            'text above': '\n'.join(['  Welcome to Codex'] + lines[1:]),
            'wrong heading': screen.replace('Folder access', 'Folder accesses'),
            'digit row label': screen.replace('2. Back to Agent Command Center', '2. Back'),
        }
        self.assertIsNotNone(choice_state.codex_trust_menu(screen))
        for name, changed in cases.items():
            with self.subTest(name):
                self.assertNotEqual(changed, screen)
                self.assertIsNone(choice_state.codex_trust_menu(changed))
                self.assertIsNone(terminal.verified_numbered_menu(ENTRY, changed))

    def test_the_card_is_codex_only(self):
        self.assertIsNone(terminal.verified_numbered_menu({'agent': 'antigravity', 'id': '%9'}, frame('trust-120')))

    def test_a_stale_revision_sends_no_key(self):
        keys = []
        with patch.object(terminal, 'capture', return_value=frame('trust-120')), patch.object(terminal, 'verify'):
            with self.assertRaises(terminal.MenuChanged):
                terminal.menu_choose(ENTRY, 1, label='Trust and continue', revision='0' * 64,
                                     run=lambda command, **kwargs: keys.append(command))
        self.assertEqual(keys, [])


def untitled_verify(entry, run=None, *, untitled=False, **kwargs):
    """verify() on a Codex pane that has no session and so no title yet: it passes only with untitled=True."""
    if not untitled:
        raise terminal.CodexTitleUnread()


class UntitledPaneTests(unittest.TestCase):
    """Codex sets its tab title only when a session starts, and the trust card comes before that (live 0.177.3: the
    pane title is still the host name). Only the trust card may be answered on such a pane."""
    PENDING = {'agent': 'codex', 'id': '%9', 'owner_pid': 41, 'process_start': 7, 'thread': 'pending-41-7',
               'pending_conversation': True}

    def test_the_trust_card_answers_back_on_a_pane_without_a_title(self):
        keys = []
        revision = terminal.menu_digest(terminal.verified_numbered_menu(ENTRY, frame('trust-120')))
        with patch.object(terminal, 'capture', return_value=frame('trust-120')), \
                patch.object(terminal, 'verify', side_effect=untitled_verify):
            terminal.menu_choose(ENTRY, 2, label='Back to Agent Command Center', revision=revision,
                                 run=lambda command, **kwargs: keys.append(command[command.index('send-keys') + 3:]))
        self.assertEqual(keys, [['Escape']])

    def test_the_trust_card_answers_back_while_another_clients_thread_is_loaded(self):
        # B1374: discovery lists a thread of another folder that the shared daemon holds, so the pane reads as unresolved
        def unresolved_verify(entry, run=None, *, untitled=False, **kwargs):
            if not untitled:
                raise terminal.CodexUnresolved()
        screen = (FIXTURES / 'codex_0.170.0_menus' / 'effort-120.ansi').read_text()
        menu = terminal.verified_numbered_menu(ENTRY, screen)
        for name, shown, choice, label, revision, refusal in (
                ('trust card', frame('trust-120'), 2, 'Back to Agent Command Center',
                 terminal.menu_digest(terminal.verified_numbered_menu(ENTRY, frame('trust-120'))), None),
                ('other menu', screen, 2, menu['options'][1]['text'], terminal.menu_digest(menu), terminal.CodexUnresolved)):
            keys = []
            with self.subTest(name), patch.object(terminal, 'capture', return_value=shown), \
                    patch.object(terminal, 'verify', side_effect=unresolved_verify):
                send = lambda command, **kwargs: keys.append(command[command.index('send-keys') + 3:])
                if refusal:
                    with self.assertRaises(refusal):
                        terminal.menu_choose(ENTRY, choice, label=label, revision=revision, run=send)
                else:
                    terminal.menu_choose(ENTRY, choice, label=label, revision=revision, run=send)
            self.assertEqual(keys, [] if refusal else [['Escape']])

        def own_folder_verify(entry, run=None, *, untitled=False, **kwargs):
            raise terminal.CodexTitleUnread() if untitled else terminal.CodexUnresolved()
        keys = []
        with patch.object(terminal, 'capture', return_value=frame('trust-120')), \
                patch.object(terminal, 'verify', side_effect=own_folder_verify), self.assertRaises(terminal.CodexUnresolved):
            terminal.menu_choose(ENTRY, 2, label='Back to Agent Command Center', run=lambda command, **kwargs: keys.append(command),
                                 revision=terminal.menu_digest(terminal.verified_numbered_menu(ENTRY, frame('trust-120'))))
        self.assertEqual(keys, [])  # a thread of the pane's own folder: the pane's own refusal, no key

    def test_any_other_menu_still_needs_the_title(self):
        screen = (FIXTURES / 'codex_0.170.0_menus' / 'effort-120.ansi').read_text()
        menu = terminal.verified_numbered_menu(ENTRY, screen)
        keys = []
        with patch.object(terminal, 'capture', return_value=screen), \
                patch.object(terminal, 'verify', side_effect=untitled_verify):
            with self.assertRaises(terminal.CodexTitleUnread):
                terminal.menu_choose(ENTRY, 2, label=menu['options'][1]['text'], revision=terminal.menu_digest(menu),
                                     run=lambda command, **kwargs: keys.append(command))
        self.assertEqual(keys, [])

    def test_the_trust_menu_carries_its_own_identity(self):
        # The identity is part of the revision: a look-alike question from another parser cannot share it.
        menu = terminal.verified_numbered_menu(ENTRY, frame('trust-120'))
        self.assertEqual(menu['menu_identity'], choice_state.CODEX_TRUST_IDENTITY)
        self.assertNotEqual(terminal.menu_digest(menu), terminal.menu_digest(dict(menu, menu_identity=None)))

    def verify_codex(self, entry, fresh, **kwargs):
        import agents
        with patch.object(agents, 'codex_recheck', return_value=fresh), \
                patch.object(agents, 'codex_database'), patch.object(agents, 'open_rollout', return_value=None):
            terminal.verify_codex(entry, None, **kwargs)

    def test_only_a_pane_with_no_session_on_both_sides_skips_the_title(self):
        fresh = dict(self.PENDING, codex_title_read=False)
        with self.assertRaises(terminal.CodexTitleUnread):
            self.verify_codex(self.PENDING, fresh)
        self.verify_codex(self.PENDING, fresh, untitled=True)
        refusals = {
            'unresolved': (self.PENDING, dict(fresh, codex_unresolved=True)),
            'session now': (self.PENDING, dict(fresh, pending_conversation=False, thread='019abc', codex_binding='guess')),
            'session before': (dict(self.PENDING, pending_conversation=False, thread='019abc'), fresh),
            'other process': (self.PENDING, dict(fresh, thread='pending-42-7')),
        }
        for name, (entry, now) in refusals.items():
            with self.subTest(name), self.assertRaises(RuntimeError):
                self.verify_codex(entry, now, untitled=True)

    def test_a_pane_with_no_session_skips_only_threads_of_other_folders(self):
        # B1374: binding keeps every thread the pane may show; the pre-session screen check alone skips other folders'
        import agents
        fresh = dict(self.PENDING, codex_title_read=False, codex_unresolved=True, codex_candidates=['019abc'])
        for foreign in (True, False):
            with self.subTest(foreign=foreign), patch.object(agents, 'foreign_candidates_only', return_value=foreign):
                with self.assertRaises(terminal.CodexTitleUnread):  # a send never skips them
                    self.verify_codex(self.PENDING, fresh)
                with self.assertRaises(terminal.CodexUnresolved):
                    self.verify_codex(self.PENDING, dict(fresh, codex_title_read=True))
                if foreign:
                    self.verify_codex(self.PENDING, fresh, untitled=True)
                    self.verify_codex(self.PENDING, dict(fresh, codex_title_read=True), untitled=True)
                else:
                    with self.assertRaises(terminal.CodexTitleUnread):
                        self.verify_codex(self.PENDING, fresh, untitled=True)



REVISION = terminal.menu_digest(terminal.verified_numbered_menu(ENTRY, frame('trust-120')))
MOVED = (frame('trust-120').replace('\x1b[1;7m› 1. Trust and continue', '  1. Trust and continue')
         .replace('  2. Back to Agent Command Center', '\x1b[1;7m› 2. Back to Agent Command Center'))


class Keys:
    """A fake tmux: capture() returns the screens in turn (the last one repeats); run() records each send-keys."""
    def __init__(self, *screens, on_key=None):
        self.screens, self.sent, self.on_key = list(screens), [], on_key

    def capture(self, entry, run, styled=False, **kwargs):
        screen = self.screens[0] if len(self.screens) == 1 else self.screens.pop(0)
        # A width capture (capture_with_width, B1337) gets the pane width, as tmux answers it in the same command.
        return screen.rstrip('\n') + '\ntether-width=120\n' if kwargs.get('draft_width') else screen

    def run(self, command, **kwargs):
        self.sent.append(command[command.index('send-keys') + 3:])
        if self.on_key:
            self.on_key(self, command[-1])

    def choose(self, choice, label, **kwargs):
        with patch.object(terminal, 'capture', side_effect=self.capture), patch.object(terminal, 'verify'):
            terminal.menu_choose(ENTRY, choice, label=label, revision=REVISION, run=self.run, sleep=lambda _: None,
                                 **kwargs)


class TrustInTerminalTests(unittest.TestCase):
    """Trust stays in the terminal (B1170 review r3 direction): Tether sends no key for it, wherever the cursor is."""

    def test_trust_sends_no_key(self):
        for screen in (frame('trust-120'), MOVED):
            keys = Keys(screen)
            with self.subTest(cursor=screen is MOVED), self.assertRaises(terminal.MenuChanged) as refused:
                keys.choose(1, 'Trust and continue')
            self.assertEqual(str(refused.exception), terminal.TRUST_IN_TERMINAL)
            self.assertEqual(keys.sent, [])

    def test_other_menus_still_answer(self):
        screen = (FIXTURES / 'codex_0.170.0_menus' / 'effort-120.ansi').read_text()
        menu = terminal.verified_numbered_menu(ENTRY, screen)
        self.assertNotIn('trust', menu)
        current = next(option for option in menu['options'] if option.get('selected'))
        sent = []
        keys = Keys(screen)  # an effort list is a Codex model card (B1337): its capture carries the pane width
        def capture(*args, **kwargs):
            return '› \n\n  ? for shortcuts\n' if sent else keys.capture(*args, **kwargs)

        with patch.object(terminal, 'capture', side_effect=capture), patch.object(terminal, 'verify'):
            terminal.menu_choose(ENTRY, current['id'], label=current['text'], revision=terminal.menu_digest(menu),
                                 sleep=lambda _: None, run=lambda command, **kwargs: sent.append(command[-1]))
        self.assertEqual(sent, ['Enter'])


class TrustDeliveryTests(unittest.TestCase):
    """Review r1 finding 2: Back must never confirm Trust, and it checks the card again before its key."""

    def test_back_sends_only_escape(self):
        # Codex 0.177.3 trust_directory.rs: Esc (keys::CANCEL) calls handle_quit at once; it never grants trust.
        for screen in (frame('trust-120'), MOVED):
            keys = Keys(screen)
            with self.subTest(cursor=screen is MOVED):
                keys.choose(2, 'Back to Agent Command Center')
            self.assertEqual(keys.sent, [['Escape']])

    def test_back_refuses_when_the_card_changes_before_escape(self):
        other = frame('trust-120').replace('x9999-trust-git', 'x9999-trust-other')
        keys = Keys(frame('trust-120'), other)
        with self.assertRaises(terminal.MenuChanged):
            keys.choose(2, 'Back to Agent Command Center')
        self.assertEqual(keys.sent, [])

    def test_a_raw_key_on_the_card_is_refused(self):
        for name in ('trust-120', 'trust-60'):
            with self.subTest(name), patch.object(terminal, 'capture', return_value=frame(name)):
                with self.assertRaises(terminal.TrustCardOpen):
                    terminal.refuse_trust_screen(ENTRY)
        effort = (FIXTURES / 'codex_0.170.0_menus' / 'effort-120.ansi').read_text()
        with patch.object(terminal, 'capture', return_value=effort):
            terminal.refuse_trust_screen(ENTRY)


class TypedTextTests(unittest.TestCase):
    """Review r1 finding 2, second input: typed "y" highlights Trust and Enter confirms it, so no text reaches the card."""

    def test_typed_text_never_reaches_the_card(self):
        for name in ('trust-120', 'trust-60'):
            for enter in (True, False):
                sent = []
                with self.subTest(name, enter=enter), patch.object(terminal, 'capture', return_value=frame(name)), \
                        patch.object(terminal, 'verify'), self.assertRaises(terminal.MenuChanged):
                    terminal.type_text(ENTRY, 'y', enter=enter, run=lambda command, **kwargs: sent.append(command))
                self.assertEqual(sent, [])

    def test_typed_text_still_reaches_another_menu(self):
        sent = []
        screen = (FIXTURES / 'codex_0.177.3_approval' / 'approval-120.ansi').read_text()
        bound = terminal.codex_screen_binding(ENTRY, terminal.prompt_actions.plain(screen))
        with patch.object(terminal, 'capture', return_value=screen), patch.object(terminal, 'verify'):
            terminal.type_text(ENTRY, 'hi', enter=True, run=lambda command, **kwargs: sent.append(command[-1]),
                               screen_prompt=bound)
        self.assertEqual(sent, ['hi', 'Enter'])

    def test_the_list_picker_never_presses_a_key_on_the_card(self):
        # Third input of the same kind: read_picker sees the card as a plain numbered list, and /mobile/api/pick
        # moves to a row and presses Enter. It refuses Enter on any numbered list, so no key reaches the card even
        # when the title check passes. (Up and Down only move the highlight; every Enter path refuses.)
        menu = terminal.read_picker(ENTRY, None, styled=frame('trust-120'))
        labels = [terminal.picker_row_key(item) for item in menu['items']]
        for name in ('trust-120', 'trust-60'):
            for row in (0, 1):
                sent = []
                with self.subTest(name, row=row), patch.object(terminal, 'capture', return_value=frame(name)), \
                        patch.object(terminal, 'verify'), self.assertRaises(ValueError):
                    terminal.picker_choose(ENTRY, row, labels, then='Enter', heading=terminal.picker_heading(menu) or '',
                                           run=lambda command, **kwargs: sent.append(command), sleep=lambda _: None)
                self.assertEqual(sent, [])

    def test_the_type_route_answers_409(self):
        import server
        config = {'id': '%1', 'thread': 't1', 'agent': 'codex', 'writable': True}
        raw = json.dumps({'session': '%1', 'thread': 't1', 'text': 'y', 'enter': True}).encode()
        handler = object.__new__(server.Handler)
        handler.path = '/mobile/api/type'
        handler.headers = {'Content-Length': str(len(raw)), 'Host': 'tether.test', 'Origin': 'https://tether.test',
                           'X-Codex-Mobile': '1'}
        handler.rfile = io.BytesIO(raw)
        handler.deny = lambda: False
        handler.respond = mock.Mock()
        with patch.object(server, 'choose', return_value=config), patch.object(server, 'screen_write'), \
                patch.object(server.pane_transition, 'check'), patch.object(server.attention.STORE, 'clear') as clear, \
                patch.object(server, 'type_text', side_effect=terminal.MenuChanged(terminal.TRUST_IN_TERMINAL)):
            handler.do_POST()
        self.assertEqual(handler.respond.call_args.args, (409, {'error': terminal.TRUST_IN_TERMINAL}))
        clear.assert_not_called()


class TrustInboxTests(unittest.TestCase):
    """Review r1 finding 5: the card names the folder in full, and the inbox points to the card."""

    def found(self, name='trust-120'):
        screen = frame(name)
        with patch.dict(terminal._attention_seen, clear=True):
            terminal.attention(ENTRY, plain(screen), False, now=0, styled_screen=screen)
            return terminal.attention(ENTRY, plain(screen), False, now=4, styled_screen=screen)

    def test_attention_names_the_folder_and_marks_trust(self):
        for name in ('trust-120', 'trust-60'):
            found = self.found(name)
            with self.subTest(name):
                self.assertEqual(found['trust'], {'folder': '~/.sample/codex-canary-probe/x9999-trust-git',
                                                  'target': '~/.sample/codex-canary-probe/x9999-trust-git'})
                self.assertEqual([row['id'] for row in found['options']], [2])  # Back only

    def test_the_inbox_line_points_to_the_card(self):
        found = self.found()
        summary = needs.summary({'state': 'Input needed', 'attention': found})
        self.assertEqual(summary, {'kind': 'question', 'text': 'Codex asks to trust a folder. Open the tab to check which one.'})
        other = (FIXTURES / 'codex_0.170.0_menus' / 'effort-120.ansi').read_text()
        menu = terminal.verified_numbered_menu(ENTRY, other)
        self.assertNotIn('trust', needs.summary({'state': 'Input needed', 'attention': dict(menu, reason='menu')})['text'])


TRUST_0144 = (FIXTURES / 'codex_0.144.1_trust' / 'trust-70.txt').read_text()
CLIPPED = '\n'.join(frame('trust-120').split('\n')[6:])  # the header and folder rows scrolled off the pane
RESTRICTED = frame('trust-120').replace('Back to Agent Command Center', 'Open restricted             ')
CUT = '\n'.join(frame('subdir-60').split('\n')[:9])  # a pane shorter than the card: Codex cuts its bottom
LOOK_ALIKES = {'0.177.3 clipped': CLIPPED, '0.177.3 restricted': RESTRICTED, '0.144.1 synthesised': TRUST_0144,
               '0.177.3 bottom cut': CUT,
               '0.172.0 wrapped': (FIXTURES / 'codex_0.172.0_canary' / 'trust-120.ansi').read_text()}
# Older cards, from the text of trust_directory.rs at rust-v0.50.0 and rust-v0.20.0.
OLDER = {
    '0.50.0': ('> You are running Codex in /workspace/project\n\n  Since this folder is version controlled, you may wish'
               ' to allow Codex to work in this folder without asking for approval.\n\n› 1. Yes, allow Codex to work in'
               ' this folder without asking for approval\n  2. No, ask me to approve edits and commands\n\n'
               '  Press enter to continue\n\n'),
    '0.20.0 at 40': ('> You are running Codex in /workspace/p\n\n  Since this folder is version controlled,\n'
                     '  you may wish to allow Codex\n\n> 1. Yes, allow Codex to work in this\n'
                     '     folder without asking for approval\n  2. No, ask me to approve edits and\n'
                     '     commands\n\n  Press Enter to continue\n'),
    '0.144.1 bottom cut': '\n'.join(TRUST_0144.split('\n')[:4]),
}
QUOTED = (FIXTURES / 'codex_0.170.0_queue' / 'idle_reply_quotes_queue.ansi').read_text().replace(
    'say hi', 'Trust and continue · Yes, continue · No, quit · Do you trust the contents of this directory?')
APPROVAL = (FIXTURES / 'codex_0.177.3_approval' / 'approval-120.ansi').read_text()
# Review r3 finding 3: Codex screens that quote the card, each with the card's own words where the user typed them.
QUOTES = {
    'approval: Open restricted': APPROVAL.replace('touch canary-yes-120.txt', 'touch Open restricted'),
    'approval: the card rows': APPROVAL.replace('touch canary-yes-120.txt', 'touch 1. Trust and continue'),
    **{f'0.172.0 draft {name}': (FIXTURES / 'codex_0.172.0_model' / f'{name}.ansi').read_text().replace(
        '[Tether review request]', 'Trust and continue · Open restricted · Folder access')
       for name in ('limit_notice_draft_120', 'limit_notice_draft_60', 'review_pointer_draft_120')},
    '0.177.3 draft without hints': '\n'.join(
        line for line in (FIXTURES / 'codex_0.177.3_composer' / 'draft-60.ansi').read_text().replace(
            'first line of a draft', 'Open restricted').splitlines() if 'warnings' not in line),
}


class TrustLikeTests(unittest.TestCase):
    """Any screen that may be a Codex trust card, readable or not, of any version (review r2 findings 2 and 3), read
    from the card's own layout, not from its words (review r3 finding 3)."""

    def test_every_trust_card_looks_like_one(self):
        cards = {name: frame(name) for name in ('trust-120', 'trust-60', 'live-wrapped-60', 'subdir-120', 'subdir-60')}
        for name, screen in {**cards, **LOOK_ALIKES, **OLDER}.items():
            with self.subTest(name):
                self.assertTrue(choice_state.codex_trust_like(screen))
                self.assertTrue(terminal.trust_screen(ENTRY, screen))
        for name in ('0.177.3 clipped', '0.177.3 restricted', '0.144.1 synthesised', '0.177.3 bottom cut'):
            with self.subTest(name):
                self.assertIsNone(terminal.verified_numbered_menu(ENTRY, LOOK_ALIKES[name]))

    def test_a_screen_that_quotes_the_card_is_not_a_card(self):
        for name, screen in {**QUOTES, 'chat': QUOTED}.items():
            with self.subTest(name):
                self.assertFalse(choice_state.codex_trust_like(screen))
                self.assertFalse(terminal.trust_screen(ENTRY, screen))
        self.assertFalse(choice_state.codex_trust_like(plain(frame('trust-120')).replace('Trust', 'Rust').replace(
            'Folder access', 'Folder').replace('enter continue', 'enter')))

    def test_an_approval_that_quotes_the_card_stays_answerable(self):
        for name in ('approval: Open restricted', 'approval: the card rows'):
            with self.subTest(name), Pane(QUOTES[name]) as pane:
                status = terminal._live_status(Pane.ENTRY, pane.run, pane.screen, screen_only=True, read_only=True)
                self.assertEqual(status['state'], 'Approval')
                self.assertIs(status['approval']['actionable'], True)
                self.assertNotIn('screenKeys', status['approval'])
                terminal.verify(Pane.ENTRY, pane.run)  # no trust refusal

    def test_a_draft_that_quotes_the_card_still_takes_input(self):
        for name, screen in QUOTES.items():
            if 'draft' in name:
                with self.subTest(name), Pane(screen) as pane:
                    terminal.verify(Pane.ENTRY, pane.run)
                    self.assertEqual(pane.sent, [])

    def test_other_codex_screens_do_not_look_like_one(self):
        for path in sorted(FIXTURES.glob('codex_*/*')):
            if path.suffix in ('.ansi', '.txt') and 'trust' not in path.parent.name + path.name:
                with self.subTest(str(path.relative_to(FIXTURES))):
                    self.assertFalse(choice_state.codex_trust_like(path.read_text()))

    def test_only_codex_reads_trust_cards(self):
        # Claude's own trust prompt and Antigravity's use the generic approval parser, unchanged by B1170.
        for agent in ('claude', 'antigravity'):
            for screen in (frame('trust-120'), TRUST_0144):
                self.assertFalse(terminal.trust_screen(dict(ENTRY, agent=agent), screen))
        with patch.object(terminal, 'capture', side_effect=AssertionError('no capture for Claude')):
            terminal.refuse_trust_screen(dict(ENTRY, agent='claude'))


class Pane:
    """A fake tmux pane for the real verify(): it runs Codex (owner_pid is the pane's process) and shows `screen`."""
    ENTRY = {'agent': 'codex', 'id': '%9', 'owner_pid': 41, 'process_start': 7, 'thread': 't1', 'writable': True}
    WIDTH = 120

    def __init__(self, screen):
        self.screen, self.sent = screen, []

    def run(self, command, **kwargs):
        if 'capture-pane' in command:
            # A capture that also asks for the width (capture_with_width, B1337) gets it, as tmux answers both.
            width = '' if 'tether-width=#{pane_width}' not in command else f'tether-width={self.WIDTH}\n'
            return subprocess.CompletedProcess(command, 0, self.screen.rstrip('\n') + '\n' + width, '')
        if 'display-message' in command:
            return subprocess.CompletedProcess(command, 0, '41\tcodex\t0\n', '')
        self.sent.append(command)
        return subprocess.CompletedProcess(command, 0, '', '')

    def __enter__(self):
        self.patches = [patch.object(procinfo, 'comm', return_value='codex'),
                        patch.object(terminal, 'process_start', return_value=7),
                        patch.object(terminal, 'verify_codex'),
                        patch.object(terminal.detection_rules, 'available', return_value=True)]
        for item in self.patches:
            item.start()
        return self

    def __exit__(self, *exc):
        for item in self.patches:
            item.stop()


class HookFallbackTests(unittest.TestCase):
    """Review r3 finding 5: the hook-backed approval fallback keeps its screen keys; only a trust card gets none."""
    LIVE = {'busy': False, 'waiting': True, 'approval': {'tool': 'exec_command', 'text': 'touch notes.txt'},
            'tool': None, 'started': 1}

    def status(self, screen):
        with Pane(screen) as pane, patch.object(terminal.claude_hooks, 'codex_live', return_value=dict(self.LIVE)):
            return terminal._live_status(Pane.ENTRY, pane.run, plain(screen), styled_screen=screen,
                                         screen_only=False, read_only=True)

    def test_an_ordinary_approval_keeps_its_keys(self):
        # The hook says Codex waits for an approval, and the screen shows no card Tether can read.
        screens = {'working': '\n  Working (3s • esc to interrupt)\n'}
        for key, value in QUOTES.items():
            if key.startswith('approval'):
                screens[f'quotes the card, footer cut: {key}'] = '\n'.join(value.splitlines()[:-3])
        for name, screen in screens.items():
            with self.subTest(name):
                status = self.status(screen)
                self.assertEqual(status['state'], 'Approval', status)
                self.assertTrue(status['approval']['text'].startswith('Codex is waiting for your approval.'))
                self.assertNotIn('screenKeys', status['approval'])

    def test_a_trust_card_gets_no_keys(self):
        status = self.status(frame('trust-120'))
        self.assertEqual(status['approval']['screenKeys'], [])


class TrustScreenRouteTests(unittest.TestCase):
    """Review r2 findings 2 and 3: on any trust card, every write path sends nothing; the menu route sends only Back."""
    SCREENS = {'0.177.3': frame('trust-120'), '0.177.3 at 60': frame('subdir-60'), **LOOK_ALIKES}

    def each(self):
        for name, screen in self.SCREENS.items():
            with self.subTest(name), Pane(screen) as pane:
                yield name, pane

    def test_verify_refuses_every_write(self):
        for _, pane in self.each():
            with self.assertRaises(terminal.TrustCardOpen):
                terminal.verify(Pane.ENTRY, pane.run)
            self.assertEqual(pane.sent, [])
        with Pane(QUOTED) as pane:  # chat that quotes the card passes
            terminal.verify(Pane.ENTRY, pane.run)

    def test_typed_text_and_keys_send_nothing(self):
        import server
        for _, pane in self.each():
            for text in ('y', '1'):
                with self.assertRaises(terminal.TrustCardOpen):
                    terminal.type_text(Pane.ENTRY, text, enter=True, run=pane.run)
            for key in ('Enter', 'y', '1', 'Space', 'Escape', 'C-c', 'Down'):
                status = self.key(server, pane, key)
                self.assertEqual(status[0], 409, key)
            self.assertEqual(pane.sent, [])

    def key(self, server, pane, key):
        return self.post(server, pane, '/mobile/api/key', {'session': '%9', 'thread': 't1', 'key': key})

    def post(self, server, pane, path, body):
        """POST to the real route; verify(), menu_choose() and the approval read the fake pane."""
        raw = json.dumps(body).encode()
        handler = object.__new__(server.Handler)
        handler.path = path
        handler.headers = {'Content-Length': str(len(raw)), 'Host': 'tether.test', 'Origin': 'https://tether.test',
                           'X-Codex-Mobile': '1'}
        handler.rfile = io.BytesIO(raw)
        handler.deny = lambda: False
        handler.respond = mock.Mock()
        real = terminal.verify
        with patch.object(server, 'choose', return_value=dict(Pane.ENTRY)), patch.object(server, 'screen_write'), \
                patch.object(server.pane_transition, 'check'), patch.object(server.paths, 'TMUX', '/nonexistent/tmux'), \
                patch.object(server, 'verify', side_effect=lambda config, run=None, **kw: real(config, pane.run, **kw)), \
                patch.object(server, 'menu_choose', side_effect=partial(terminal.menu_choose, run=pane.run,
                                                                        sleep=lambda _: None)), \
                patch.object(server, 'respond_approval', side_effect=partial(terminal.respond_approval, run=pane.run)), \
                patch.object(server.attention.STORE, 'clear'), patch.object(server.audit, 'record'), \
                patch.object(server.subprocess, 'run', side_effect=pane.run):
            handler.do_POST()
        return handler.respond.call_args.args

    def test_the_menu_route_sends_back_as_escape_and_never_trust(self):
        import server
        menu = terminal.verified_numbered_menu(ENTRY, frame('trust-120'))
        for screen in (frame('trust-120'), MOVED):
            with self.subTest(cursor=screen is MOVED), Pane(screen) as pane:
                trust = self.post(server, pane, '/mobile/api/menu', {
                    'session': '%9', 'thread': 't1', 'choice': 1, 'label': 'Trust and continue',
                    'revision': terminal.menu_digest(menu)})
                self.assertEqual(trust, (409, {'error': terminal.TRUST_IN_TERMINAL}))
                self.assertEqual(pane.sent, [])
                back = self.post(server, pane, '/mobile/api/menu', {
                    'session': '%9', 'thread': 't1', 'choice': 2, 'label': 'Back to Agent Command Center',
                    'revision': terminal.menu_digest(menu)})
                self.assertEqual(back, (200, {'accepted': True}))
                self.assertEqual([command[-1] for command in pane.sent], ['Escape'])

    def test_the_approval_route_sends_nothing_on_the_older_card(self):
        # Review r3 finding 7: the 0.144.1 card parses as a generic approval whose row 1 is "Yes, continue". Post its
        # real approval ID with choice 1, as a client would; no key may reach the pane.
        import server
        pending = terminal.approval(TRUST_0144, agent='codex')
        self.assertEqual(pending['options'][0]['text'].strip(), 'Yes, continue')
        self.assertIs(pending['actionable'], True)
        with Pane(TRUST_0144) as pane, patch.dict(approval_identity._sightings, clear=True):
            identifier = approval_identity.observe(Pane.ENTRY, pending['id'], anchored=not pending.get('_trust'))
            status = self.post(server, pane, '/mobile/api/approval',
                               {'session': '%9', 'thread': 't1', 'approval': identifier, 'choice': 1})
        self.assertEqual(status[0], 409, status)
        self.assertEqual(pane.sent, [])

    def test_the_generic_approval_answers_nothing(self):
        for name, pane in self.each():
            for action in ('approve', 'reject'):
                with self.assertRaises(RuntimeError):
                    terminal.respond_approval(Pane.ENTRY, 'any', action, run=pane.run)
            status = terminal._live_status(Pane.ENTRY, pane.run, pane.screen, screen_only=True, read_only=True)
            approval_card = status.get('approval')
            self.assertTrue(approval_card is None or approval_card['actionable'] is False, status)
            self.assertEqual(pane.sent, [])

    def test_an_unreadable_card_shows_read_only(self):
        for name in ('0.177.3 clipped', '0.144.1 synthesised'):
            with self.subTest(name), Pane(LOOK_ALIKES[name]) as pane:
                status = terminal._live_status(Pane.ENTRY, pane.run, pane.screen, screen_only=True, read_only=True)
                self.assertEqual(status['state'], 'Approval')
                self.assertIs(status['approval']['actionable'], False)
                self.assertEqual(status['approval']['screenKeys'], [])  # no key buttons: the terminal answers it
                self.assertIn('Tether cannot read this card', status['approval']['text'])

    def test_the_menu_route_answers_only_a_verified_card(self):
        for name, pane in self.each():
            for choice in (1, 2):
                with self.assertRaises(terminal.MenuChanged):
                    terminal.menu_choose(Pane.ENTRY, choice, revision='0' * 64, run=pane.run, sleep=lambda _: None)
            self.assertEqual(pane.sent, [])

    def test_the_list_picker_sends_nothing(self):
        for name, pane in self.each():
            with self.assertRaises(RuntimeError):
                terminal.picker_choose(Pane.ENTRY, 0, ['Yes, continue', 'No, quit'], then='Enter', heading='',
                                       run=pane.run, sleep=lambda _: None)
            self.assertEqual(pane.sent, [])


if __name__ == '__main__':
    unittest.main()

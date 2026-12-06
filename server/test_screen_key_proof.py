"""A Claude screen key must apply only to the prompt that offered it."""
import unittest_isolated  # noqa: F401
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import claude_dialog
import paths
import server
import terminal_input as terminal
from test_login_card import SIGN_IN
from test_tts import handler


FIXTURES = Path(__file__).parent / 'fixtures'
ENTRY = {'id': '%12', 'thread': 'ask', 'agent': 'claude', 'writable': True, 'agent_version': '2.1.337'}


def frame(name):
    return (FIXTURES / name).read_text()


class StaleScreenRouteTests(unittest.TestCase):
    def request(self, endpoint, entry, screen, **payload):
        req = handler('/mobile/api/' + endpoint, {'session': entry['id'], 'thread': entry['thread'], **payload})
        run = Mock()
        approval = terminal.respond_approval
        card = terminal.card_key
        act = claude_dialog.act
        with patch.object(server, 'choose', return_value=entry), patch.object(server, 'verify'), \
                patch.object(terminal, 'verify'), patch.object(terminal, 'capture', return_value=screen), \
                patch.object(claude_dialog, 'capture', return_value=screen), \
                patch.object(claude_dialog, 'act', side_effect=lambda *a, **kw: act(*a, run=run, sleep=lambda _: None, **kw)), \
                patch.object(terminal, 'prompt_draft', return_value=[]), \
                patch.object(server, 'respond_approval', side_effect=lambda *a, **kw: approval(*a, run=run, **kw)), \
                patch.object(server, 'card_key', side_effect=lambda *a, **kw: card(*a, run=run, sleep=lambda _: None, **kw)), \
                patch.object(server.subprocess, 'run', run):
            req.do_POST()
        return req.send_response.call_args.args[0], json.loads(req.wfile.getvalue()), run

    def assert_refused(self, result):
        status, body, run = result
        self.assertEqual((status, run.call_count), (409, 0))
        self.assertIn('Claude Code 2.1.337', body['error'])

    def test_late_approval_cannot_answer_identical_successor(self):
        screen = frame('claude_2.1.337_screen_keys/approval-bash-120.txt')
        with TemporaryDirectory() as scratch:
            transcript = Path(scratch) / 'thread.jsonl'
            transcript.write_text('{}\n')
            entry = dict(ENTRY, transcript=str(transcript))
            first = terminal.bound_approval(entry, screen)['id']
            with transcript.open('a') as output:
                output.write('{}\n')
            self.assert_refused(self.request('approval', entry, screen, approval=first, choice=1))

    def test_trust_dialog_before_the_transcript_exists_is_answerable_until_it_appears(self):
        screen = frame('claude_2.1.337_screen_keys/trust.txt')
        with TemporaryDirectory() as scratch:
            transcript = Path(scratch) / 'pending.jsonl'  # Claude writes it only after the first message
            entry = dict(ENTRY, transcript=str(transcript))
            card = terminal.bound_approval(entry, screen)
            self.assertTrue(card['id'])
            self.assertTrue(card['actionable'])
            self.assertEqual(card['_keys'], ['Up', 'Down', 'Enter', 'Escape'])
            transcript.write_text('{}\n')
            self.assertNotEqual(terminal.bound_approval(entry, screen)['id'], card['id'])
            self.assert_refused(self.request('approval', entry, screen, approval=card['id'], choice=2))

    def test_raw_text_cannot_answer_a_claude_prompt(self):
        # Text without a sign-in binding is a key press on a Claude screen: "1" picks row 1, "y" accepts.
        for name, text in (('approval-bash-120.txt', '1'), ('trust.txt', 'y'), ('approval-edit.txt', '2')):
            for enter in (False, True):
                with self.subTest(name=name, text=text, enter=enter):
                    screen = frame('claude_2.1.337_screen_keys/' + name)
                    self.assert_refused(self.request('type', ENTRY, screen, text=text, enter=enter))
                    run = Mock()
                    with self.assertRaises(terminal.ScreenPromptChanged):
                        terminal.type_text(ENTRY, text, enter=enter, run=run)
                    run.assert_not_called()

    def test_enter_for_permissions_cannot_answer_a_later_prompt(self):
        shown = frame('claude_2.1.337_screen_keys/permissions-down.ansi')
        prompt = terminal.screen_key_prompt(ENTRY, shown)[1]['screenPrompt']
        for name in ('approval-bash-120.ansi', 'permissions-right.ansi'):
            with self.subTest(name=name):
                current = frame('claude_2.1.337_screen_keys/' + name)
                self.assert_refused(self.request('key', ENTRY, current, key='Enter', screenPrompt=prompt))

    def test_permissions_tab_switch_verifies_each_arrow_and_can_wrap_left(self):
        first = frame('claude_2.1.337_screen_keys/permissions-recently-blocked.ansi')
        workspace = frame('claude_2.1.337_screen_keys/permissions-workspace.ansi')
        prompt = terminal.screen_key_prompt(ENTRY, first)[1]['screenPrompt']
        run = Mock()
        with patch.object(terminal, 'verify'), patch.object(terminal, 'capture', side_effect=[first, first, workspace]):
            terminal.choose_permissions_tab(ENTRY, prompt, 'Workspace', run=run, sleep=lambda _: None)
        run.assert_called_once_with([paths.TMUX, 'send-keys', '-t', ENTRY['id'], 'Left'],
                                    check=True, capture_output=True, timeout=5)
        run.reset_mock()
        approval = frame('claude_2.1.337_screen_keys/approval-bash-120.ansi')
        with patch.object(terminal, 'verify'), patch.object(terminal, 'capture', side_effect=[first, approval]):
            with self.assertRaises(terminal.ScreenPromptChanged):
                terminal.choose_permissions_tab(ENTRY, prompt, 'Workspace', run=run, sleep=lambda _: None)
        run.assert_not_called()

    def test_heads_up_digit_cannot_act_on_replacement_card(self):
        shown = frame('claude_2.1.325_heads_up/offer_press_enter.txt')
        prompt = terminal.screen_key_prompt(ENTRY, shown, heads_up=True)[1]['screenPrompt']
        current = shown.replace('The plan sends your search text', 'A different tip sends your text')
        self.assert_refused(self.request('key', ENTRY, current, key='2', card=True, screenPrompt=prompt))

    def test_footer_publishes_the_live_heads_up_binding_with_its_epoch(self):
        shown = frame('claude_2.1.325_heads_up/offer_press_enter.txt')
        req = handler('/mobile/api/footer?session=%2512', method='GET')
        with patch.object(server, 'choose', return_value=ENTRY), \
                patch.object(server, 'capture', return_value=shown) as capture, \
                patch.object(server.ask_bridge.pending, 'sample_epoch', return_value='footer:12'):
            req.do_GET()
        self.assertEqual(req.send_response.call_args.args[0], 200)
        status = json.loads(req.wfile.getvalue())
        self.assertEqual(status['holdEpoch'], 'footer:12')
        _, binding = terminal.screen_key_prompt(ENTRY, shown, heads_up=True)
        for key, value in binding.items():
            self.assertEqual(status['heads_up'][key], value)
        capture.assert_called_once_with(ENTRY, styled=True)

    def test_status_publishes_a_bound_approval_with_one_capture(self):
        entry = dict(ENTRY, owner_pid=42)
        shown = frame('claude_2.1.337_screen_keys/approval-bash-120.ansi')
        with patch.object(terminal, 'capture', return_value=shown) as capture, \
                patch.object(server.ask_bridge, 'enabled', return_value=True):
            status = server.read_screen_status(entry)
        self.assertIn('holdEpoch', status)
        card = status['approval']
        self.assertEqual(card['id'], terminal.bound_approval(entry, shown)['id'])
        self.assertNotEqual(card['id'], card['text_id'])
        self.assertEqual(card['screenKeys'], ['Up', 'Down', 'Enter', 'Escape'])
        capture.assert_called_once()

    def test_generic_dialog_refuses_changed_footer_on_both_routes(self):
        for name in ('claude_dialog_config.ansi', 'claude_dialog_mcp.ansi'):
            with self.subTest(name=name):
                shown = frame(name)
                dialog = claude_dialog.parse(shown)
                kind, binding = terminal.screen_key_prompt(ENTRY, shown)
                self.assertEqual(kind, 'dialog')
                self.assertIn('Escape', binding['screenKeys'])
                prompt = binding['screenPrompt']
                current = shown.replace('Esc to clear', 'Foo to clear').replace('Esc to cancel', 'Foo to cancel')
                self.assert_refused(self.request('key', ENTRY, current, key='Escape', screenPrompt=prompt))
                self.assert_refused(self.request('dialog', ENTRY, current, action='key', key='Escape',
                                                 screenPrompt=prompt, title=dialog['title'], mode=dialog['mode']))

    def test_dialog_with_two_space_indents_accepts_bound_escape(self):
        shown = frame('claude_2.1.337_dialogs/config-120.ansi')
        dialog = claude_dialog.parse(shown)
        _, binding = terminal.screen_key_prompt(ENTRY, shown)
        status, _, run = self.request('dialog', ENTRY, shown, action='key', key='Escape', title=dialog['title'],
                                      mode=dialog['mode'], screenPrompt=binding['screenPrompt'])
        self.assertEqual(status, 200)
        run.assert_called_once_with([paths.TMUX, 'send-keys', '-t', ENTRY['id'], 'Escape'],
                                    check=True, capture_output=True, timeout=5)

    def test_picker_requires_current_binding_and_current_enter_hint(self):
        shown = (FIXTURES.parent / 'test_fixtures/pickers/claude_rewind_150x39.txt').read_text()
        picker = terminal.read_picker(ENTRY, styled=shown)
        kwargs = {'row': 0, 'labels': [terminal.picker_row_key(row) for row in picker['items']],
                  'heading': terminal.picker_heading(picker)}
        self.assert_refused(self.request('pick', ENTRY, shown, **kwargs))
        changed = shown.replace('Enter to continue', 'Enter to inspect')
        _, binding = terminal.screen_key_prompt(ENTRY, changed)
        self.assertNotIn('Enter', binding['screenKeys'])
        self.assert_refused(self.request('pick', ENTRY, changed, **kwargs, screenPrompt=binding['screenPrompt']))

    def test_side_requires_close_hint_and_fork_requires_its_own_hint(self):
        shown = frame('claude_btw_answer.txt')
        kind, binding = terminal.screen_key_prompt(ENTRY, shown)
        self.assertEqual(kind, 'side')
        self.assertIn('f', binding['screenKeys'])
        current = shown.replace('f to fork', 'f to inspect')
        self.assert_refused(self.request('key', ENTRY, current, key='f', screenPrompt=binding['screenPrompt']))
        current = frame('claude_btw_answering.txt').replace('Esc to close', 'Esc to inspect')
        self.assert_refused(self.request('key', ENTRY, current, key='Escape', screenPrompt=binding['screenPrompt']))

    def test_sign_in_cancel_requires_live_cancel_hint(self):
        _, binding = terminal.screen_key_prompt(ENTRY, SIGN_IN)
        self.assertIn('Escape', binding['screenKeys'])
        for text in ('Esc to inspect', ''):
            with self.subTest(text=text):
                current = SIGN_IN.replace('Esc to cancel', text)
                self.assert_refused(self.request('key', ENTRY, current, key='Escape', screenPrompt=binding['screenPrompt']))

    def test_heads_up_only_offers_complete_visible_actions(self):
        shown = frame('claude_2.1.325_heads_up/offer_press_enter.txt')
        _, binding = terminal.screen_key_prompt(ENTRY, shown, heads_up=True)
        self.assertEqual(binding['screenKeys'], ['1', '2', '0'])
        for current in (shown.replace('   0: Dismiss', ''), shown.replace('0: Dismiss', '0: Dism…')):
            with self.subTest(current=current[-650:-450]):
                self.assert_refused(self.request('key', ENTRY, current, key='0', card=True,
                                                 screenPrompt=binding['screenPrompt']))

    def test_native_menu_requires_a_complete_key_footer(self):
        for name in ('claude_2.1.329_ask/q2-120.ansi', 'claude_2.1.330_ask_multi/multi-q1-120.ansi'):
            with self.subTest(name=name):
                current = frame(name).replace('Esc to cancel', 'Esc to')
                self.assertFalse(terminal.screen_key_prompt(ENTRY, current)[1])
                self.assertIsNone(terminal.verified_numbered_menu(ENTRY, current))
                run = Mock()
                with patch.object(terminal, 'verify'), patch.object(terminal, 'capture', return_value=current):
                    with self.assertRaises(terminal.MenuChanged):
                        terminal.menu_choose(ENTRY, 1, run=run, revision='0' * 64)
                    with self.assertRaises(terminal.MenuChanged):
                        terminal.picker_choose(ENTRY, 0, ['A'], then='Space', heading='Question',
                                               run=run, revision='0' * 64, ticked=False)
                run.assert_not_called()

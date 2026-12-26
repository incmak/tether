"""Native Claude 2.1.318 captures with synthetic questions; no real terminal writes."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import io
import json
import re
from types import SimpleNamespace
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import choice_state
import paths
import server
import terminal_input as terminal

FIXTURES = Path(__file__).parent / 'test_fixtures/native_ask'


CLOSED = '─' * 80 + '\n❯ \n' + '─' * 80 + '\n'  # the input box: what follows an answered menu


class ClaudeConfirmMenuTests(unittest.TestCase):
    ENTRY = {'id': '%1', 'agent': 'claude'}
    FOLDER = Path(__file__).with_name('fixtures') / 'claude_2.1.336_model_switch'

    def test_model_switch_card_reads_both_widths_and_refuses_an_unknown_footer(self):
        revisions = []
        for width in (120, 47):
            with self.subTest(width=width), patch.object(terminal, '_attention_seen', {}):
                frame = (self.FOLDER / f'switch-{width}.ansi').read_text()
                screen = terminal.ANSI_SGR.sub('', frame)
                attention = terminal.attention(self.ENTRY, screen, False, styled_screen=frame)
                self.assertEqual(attention['reason'], 'menu')
                self.assertTrue(attention['menu_verified'])
                self.assertEqual([option['text'] for option in attention['options']],
                                 ['Yes, switch to Fable 5.2', 'No, go back'])
                revisions.append(attention['menu_verified'])
                unknown = frame.replace('Esc to cancel', 'Esc to exit')
                self.assertIsNone(terminal.verified_numbered_menu(self.ENTRY, unknown))
        self.assertEqual(revisions[0], revisions[1])

    def test_v2346_model_switch_card_reads_the_lowercase_footer(self):
        # B1319: 2.1.341 and later write the footer keys in lower case. Only the case of the key names may differ.
        folder = Path(__file__).with_name('fixtures') / 'claude_2.1.346_model_switch'
        for width in (120, 60):
            with self.subTest(width=width), patch.object(terminal, '_attention_seen', {}):
                frame = (folder / f'switch-{width}.ansi').read_text()
                screen = terminal.ANSI_SGR.sub('', frame)
                attention = terminal.attention(self.ENTRY, screen, False, styled_screen=frame)
                self.assertEqual(attention['reason'], 'menu')
                self.assertTrue(attention['menu_verified'])
                self.assertEqual([option['text'] for option in attention['options']],
                                 ['Yes, switch to Sonnet 5.5', 'No, go back'])
                menu = choice_state.claude_confirm_menu(frame)
                self.assertEqual((menu['title'], [option['selected'] for option in menu['options']]),
                                 ('Switch model?', [True, False]))
                for unknown in ('esc to exit', 'enter to confirm · esc to cancel · tab to amend', 'enter to confirm'):
                    self.assertIsNone(choice_state.claude_confirm_menu(
                        frame.replace('enter to confirm · esc to cancel', unknown)), unknown)

    def test_v2357_session_paused_is_a_card_with_working_choices(self):
        # B1613: this dialog has a thin ─ rule. Tether said "Answer this in the terminal" and offered no keys.
        frame = (Path(__file__).with_name('fixtures') / 'claude_2.1.357_session_paused' / 'paused-120.ansi').read_text()
        options = ['Switch to Opus 4.8', 'Edit prompt and retry with Opus 5.6']
        with patch.object(terminal, '_attention_seen', {}):
            attention = terminal.attention(self.ENTRY, terminal.ANSI_SGR.sub('', frame), False, styled_screen=frame)
        self.assertEqual(attention['reason'], 'menu')
        self.assertTrue(attention['menu_verified'])
        self.assertEqual([option['text'] for option in attention['options']], options)
        self.assertTrue(attention['question'].startswith('Session paused'))
        kind, binding = terminal.screen_key_prompt(self.ENTRY, frame)
        self.assertEqual((kind, set(binding['screenKeys'])), ('menu', {'Up', 'Down', 'Enter', 'Escape'}))

        selected_second = frame.replace('❯ \x1b[38;5;248m1.', '  \x1b[38;5;248m1.').replace(
            '\x1b[38;5;153m    \x1b[38;5;248m2.', '\x1b[38;5;153m  ❯ \x1b[38;5;248m2.')
        self.assertNotEqual(selected_second, frame)
        keys = []

        def run(argv, **kwargs):
            if argv[1] == 'send-keys':
                keys.append(argv[-1])
            shown = CLOSED if 'Enter' in keys else selected_second if keys else frame
            return subprocess.CompletedProcess(argv, 0, stdout=shown)

        with patch.object(terminal, 'verify'):
            terminal.menu_choose(self.ENTRY, 2, options[1], run=run, sleep=lambda _: None,
                                 revision=attention['menu_verified'])
        self.assertEqual(keys, ['Down', 'Enter'])

    def test_a_thin_rule_counts_only_above_a_known_title(self):
        # The folder trust screen also has a ─ rule. It is an approval and must never become a plain menu.
        fixtures = Path(__file__).with_name('fixtures')
        frame = (fixtures / 'claude_2.1.357_session_paused' / 'paused-120.ansi').read_text()
        self.assertIsNone(choice_state.claude_confirm_menu(frame.replace('Session paused', 'Another title')))
        self.assertIsNone(choice_state.claude_confirm_menu(frame.replace('esc to cancel', 'esc to exit')))
        screens = sorted((fixtures / 'claude_2.1.357_screens').glob('*.ansi'))
        self.assertTrue(screens)
        for path in screens:
            with self.subTest(path.name):
                self.assertIsNone(choice_state.claude_confirm_menu(path.read_text()))

    def test_another_numbered_confirm_dialog_can_be_answered(self):
        frame = ('▔' * 47 + '\n  Use this theme?\n  It applies to this session.\n\n'
                 '  ❯ 1. Use it\n    2. Go back\n\n  Enter to confirm · Esc to cancel\n')
        menu = terminal.verified_numbered_menu(self.ENTRY, frame)
        self.assertIsNotNone(menu)
        self.assertEqual([option['text'] for option in menu['options']], ['Use it', 'Go back'])
        selected_second = frame.replace('  ❯ 1.', '    1.').replace('    2.', '  ❯ 2.')
        keys = []

        def run(argv, **kwargs):
            if argv[1] == 'send-keys':
                keys.append(argv[-1])
            shown = CLOSED if 'Enter' in keys else selected_second if keys else frame
            return subprocess.CompletedProcess(argv, 0, stdout=shown)

        with patch.object(terminal, 'verify'):
            terminal.menu_choose(self.ENTRY, 2, 'Go back', run=run, sleep=lambda _: None,
                                 revision=terminal.menu_digest(menu))
        self.assertEqual(keys, ['Down', 'Enter'])

        for partial in (frame.split('\n', 1)[1], frame.replace('    2. Go back\n', ''),
                        frame.replace('    2.', '  ❯ 2.'), frame + '❯ New prompt\n',
                        frame.replace('    2. Go back', '    3. Go back')):
            with self.subTest(frame=partial):
                self.assertIsNone(terminal.verified_numbered_menu(self.ENTRY, partial))


class NativeAskTests(unittest.TestCase):
    def frame(self, name):
        return (FIXTURES / (name + '.txt')).read_text()

    def test_active_question_is_screen_state_not_all_transcript_questions(self):
        found = choice_state.ask_current(self.frame('single'))
        self.assertEqual((found['index'], found['total'], found['header'], found['question']),
                         (0, 3, 'Library', 'Which library?'))
        self.assertFalse(found['ellipsis'])
        self.assertEqual([option['label'] for option in found['options']],
                         ['React', 'Vue', 'Svelte', 'Type something.', 'Chat about this'])
        self.assertFalse(found['multi'])
        self.assertEqual([o['id'] for o in found['options'] if o['selected']], [1])
        self.assertNotIn('checked', found['options'][0])
        self.assertIn('Tab', found['keys'])
        self.assertNotIn('Space', found['keys'])  # Not in this native footer.

    def test_multiselect_distinguishes_cursor_checks_and_answered_tabs(self):
        found = choice_state.ask_current(self.frame('multi'))
        self.assertEqual((found['index'], found['header'], found['multi']), (1, 'Features', True))
        self.assertEqual([o['label'] for o in found['options'][:3]], ['Search', 'Export', 'Sync'])
        self.assertEqual([o['checked'] for o in found['options'][:3]], [False, True, False])
        self.assertEqual([o['id'] for o in found['options'] if o['selected']], [2])
        self.assertEqual(found['options'][1]['text'], '[✔] Export')
        self.assertEqual([tab['answered'] for tab in found['tabs']], [True, True, False])
        self.assertEqual(found['options'][-2]['kind'], 'free')
        self.assertEqual(found['options'][-1]['kind'], 'chat')

    def test_final_question_does_not_count_submit_as_a_question(self):
        found = choice_state.ask_current(self.frame('last'))
        self.assertEqual((found['index'], found['total'], found['header']), (2, 3, 'Name'))

    def test_unknown_or_clipped_state_never_borrows_from_transcript(self):
        single = self.frame('single')
        for index, frame in enumerate((self.frame('clipped'), terminal.ANSI_SGR.sub('', single),
                      single.replace('Esc to cancel', 'Esc to'),
                      single + '\n● Answered\n──────────\n❯ \n──────────\n',
                      single.replace('❯', ' '),
                      single.replace('2.', '8.'),
                      single.replace('3.', '❯ 3.'),
                      single.replace('Which library?', ''))):
            with self.subTest(case=index):
                self.assertIsNone(choice_state.ask_current(frame))

    def test_attention_publishes_current_state_only_for_claude(self):
        styled = self.frame('multi')
        plain = terminal.ANSI_SGR.sub('', styled)
        for agent in ('claude', 'codex', 'antigravity'):
            with self.subTest(agent=agent), patch.dict(terminal._attention_seen, clear=True):
                entry = {'id': '%native', 'agent': agent}
                terminal.attention(entry, plain, False, now=0, styled_screen=styled)
                found = terminal.attention(entry, plain, False, now=4, styled_screen=styled)
                self.assertEqual('ask_current' in (found or {}), agent == 'claude')

    def test_payload_keeps_transcript_as_text_without_inventing_clipped_state(self):
        config = {'id': '%native', 'agent': 'claude'}
        ask = {'id': 'tool-ask', 'questions': [{'question': 'Transcript question'}]}
        with patch.object(server, 'snapshot', side_effect=lambda _: {'ask': ask}), \
                patch.object(server, 'live_status') as status:
            for name in ('single', 'clipped'):
                with self.subTest(frame=name), patch.dict(terminal._attention_seen, clear=True):
                    styled = self.frame(name)
                    plain = terminal.ANSI_SGR.sub('', styled)
                    terminal.attention(config, plain, False, now=0, styled_screen=styled)
                    attention = terminal.attention(config, plain, False, now=4, styled_screen=styled)
                    status.return_value = {'state': 'Input needed', 'approval': None, 'attention': attention}
                    payload = server.chat_payload(config)['attention']
                    self.assertEqual(payload['ask'], ask)
                    if name == 'clipped':
                        self.assertNotIn('ask_current', payload)
                    else:
                        self.assertEqual(payload['ask_current']['index'], 0)


class ScreenPromptKeyRouteTests(unittest.TestCase):
    entry = {'id': '%12', 'thread': 'ask', 'agent': 'claude', 'writable': True, 'agent_version': '2.1.337'}
    screen = (Path(__file__).parent / 'fixtures/claude_2.1.337_screen_keys/approval-bash-120.ansi').read_text()

    def body(self, key, **payload):
        return {'session': self.entry['id'], 'thread': self.entry['thread'], 'key': key,
                'holdEpoch': server.ask_bridge.pending.epoch(self.entry['id']), **payload}

    def binding(self, entry=None):
        return terminal.screen_key_prompt(self.entry if entry is None else entry, self.screen)[1]['screenPrompt']

    def request(self, body, entries):
        handler = object.__new__(server.Handler)
        handler.path = '/mobile/api/key'
        payload = json.dumps(body).encode()
        handler.rfile = io.BytesIO(payload)
        handler.headers = {'Host': 'phone.test', 'Origin': 'http://phone.test', 'X-Codex-Mobile': '1',
                           'Content-Length': str(len(payload))}
        handler.respond = Mock()
        handler.deny = Mock(return_value=False)
        with patch.object(server, 'sessions', return_value=entries):
            handler.do_POST()
        return handler.respond.call_args.args

    def test_matching_visible_approval_sends_one_key_to_selected_pane(self):
        entries = [{'id': '%11', 'thread': 'other', 'agent': 'claude', 'writable': True},
                   dict(self.entry)]
        body = self.body('Enter', screenPrompt=self.binding(entries[1]))

        def fresh_frame(entry, run, styled=False):
            self.assertTrue(server.SEND_LOCK.locked())
            self.assertTrue(styled)
            self.assertIs(entry, entries[1])
            return self.screen

        with patch.object(server, 'verify') as verify, patch.object(server, 'card_key') as card, \
                patch.object(terminal, 'capture', side_effect=fresh_frame), \
                patch.object(server.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
            self.assertEqual(self.request(body, entries), (200, {'accepted': True}))
            verify.assert_called_once_with(entries[1])
            card.assert_not_called()
            run.assert_called_once_with([paths.TMUX, 'send-keys', '-t', '%12', 'Enter'],
                                        check=True, capture_output=True, timeout=5)
            run.reset_mock()
            self.assertEqual(self.request(dict(body, thread='old'), entries)[0], 409)
            run.assert_not_called()

    def test_old_page_and_disappeared_prompt_refuse_before_sending_a_key(self):
        binding = self.binding()
        body = self.body('Enter')
        with patch.object(server, 'verify'), patch.object(terminal, 'capture', return_value='❯ draft') as capture, \
                patch.object(server.subprocess, 'run') as run:
            code, payload = self.request(body, [self.entry])
            self.assertEqual(code, 409)
            self.assertIn('The terminal prompt changed', payload['error'])
            self.assertIn('Claude Code 2.1.337', payload['error'])
            capture.assert_not_called()
            self.assertEqual(self.request(dict(body, screenPrompt=binding), [self.entry])[0], 409)
            run.assert_not_called()

    def test_hold_epoch_is_checked_before_screen_binding(self):
        body = self.body('Enter', screenPrompt=self.binding(), holdEpoch='prior-hold')
        with patch.object(server, 'verify') as verify, patch.object(terminal, 'capture') as capture, \
                patch.object(server.subprocess, 'run') as run:
            code, payload = self.request(body, [self.entry])
            self.assertEqual(code, 409)
            self.assertTrue(payload['hold'])
            verify.assert_not_called()
            capture.assert_not_called()
            run.assert_not_called()

    def test_escape_requires_binding_on_claude_permission_or_composer(self):
        body = self.body('Escape')
        binding = self.binding()
        with patch.object(server, 'verify'), patch.object(terminal, 'capture') as capture, \
                patch.object(server.subprocess, 'run') as run, patch.dict(terminal._escape_seen, clear=True):
            for frame in (self.screen, '──────────\n❯ \n──────────\n'):
                with self.subTest(frame=frame):
                    capture.return_value = frame
                    self.assertEqual(self.request(body, [self.entry])[0], 409)
            capture.assert_not_called()
            run.assert_not_called()
            capture.return_value = self.screen
            self.assertEqual(self.request(dict(body, screenPrompt=binding), [self.entry]), (200, {'accepted': True}))
            run.assert_called_once_with([paths.TMUX, 'send-keys', '-t', '%12', 'Escape'],
                                        check=True, capture_output=True, timeout=5)

    def test_identical_screen_after_transcript_change_refuses_old_binding(self):
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / 'transcript.jsonl'
            transcript.write_text('{}\n')
            entry = dict(self.entry, transcript=transcript)
            binding = self.binding(entry)
            transcript.write_text('{}\n{}\n')
            with patch.object(server, 'verify'), patch.object(terminal, 'capture', return_value=self.screen), \
                    patch.object(server.subprocess, 'run') as run:
                self.assertEqual(self.request(self.body('Enter', screenPrompt=binding), [entry])[0], 409)
                run.assert_not_called()

    def test_owner_refusal_does_not_report_success_or_send_a_key(self):
        body = self.body('Enter', screenPrompt=self.binding())
        with patch.object(server, 'verify', side_effect=RuntimeError('The agent restarted.')), \
                patch.object(terminal, 'capture') as capture, patch.object(server.subprocess, 'run') as run, \
                patch('builtins.print'):
            self.assertEqual(self.request(body, [self.entry])[0], 503)
            capture.assert_not_called()
            run.assert_not_called()

    def test_stale_heads_up_binding_refuses_before_reading_or_writing_the_draft(self):
        body = self.body('1', card=True, screenPrompt='old-heads-up')
        send = terminal.card_key
        with patch.object(terminal, 'verify'), patch.object(terminal, 'capture', return_value=self.screen), \
                patch.object(terminal, 'prompt_draft') as draft, patch.object(server.subprocess, 'run') as run, \
                patch.object(server, 'card_key', side_effect=lambda *args, **kw: send(*args, run=run, **kw)):
            self.assertEqual(self.request(body, [self.entry])[0], 409)
            draft.assert_not_called()
            run.assert_not_called()


class GutterAskTests(unittest.TestCase):
    """Claude 2.1.330 draws a dim "│" gutter left of a question that wraps (live captures at 120 and 44 columns)."""
    DIR = Path(__file__).parent / 'fixtures/claude_2.1.330_ask_gutter'

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.asks = json.loads((self.DIR / 'asks.json').read_text())

    def entry(self, name):
        transcript = Path(self.temp.name) / f'{name}.jsonl'
        record = {'type': 'assistant', 'message': {'role': 'assistant', 'content': [
            {'type': 'tool_use', 'id': f'tool-{name}', 'name': 'AskUserQuestion', 'input': self.asks[name]}]}}
        transcript.write_text(json.dumps(record) + '\n')
        return {'id': '%gutter', 'agent': 'claude', 'transcript': str(transcript)}

    def test_wrapped_question_verifies_without_the_gutter(self):
        for name, width in (('long', 120), ('long', 44), ('two', 120), ('short', 120)):
            with self.subTest(name=name, width=width):
                frame = (self.DIR / f'{name}-{width}.ansi').read_text()
                expected = self.asks[name]['questions'][0]
                self.assertEqual(choice_state.ask_current(frame)['question'], ' '.join(expected['question'].split()))
                menu = terminal.verified_numbered_menu(self.entry(name), frame)
                self.assertIsNotNone(menu)
                self.assertEqual(menu['question'], expected['question'])
                self.assertEqual([option['text'] for option in menu['options'][:2]],
                                 [option['label'] for option in expected['options']])
                self.assertTrue(terminal.menu_digest(menu))

    def test_a_gutter_on_only_some_rows_is_refused(self):
        frame = (self.DIR / 'long-120.ansi').read_text()
        lines = frame.split('\n')
        at = next(i for i, line in enumerate(lines) if '│' in line and 'exist on the main branch' in line)
        lines[at] = terminal.ANSI_SGR.sub('', lines[at]).replace('│', ' ', 1)
        self.assertIsNone(terminal.verified_numbered_menu(self.entry('long'), '\n'.join(lines)))

    def test_a_bar_that_is_question_text_is_kept(self):
        # A bold bar is text, not Claude's dim gutter: the screen no longer matches the transcript.
        short = (self.DIR / 'short-120.ansi').read_text()
        row = '\x1b[1m\x1b[38;5;231mShip it now?\x1b[0m'
        self.assertIn(row, short)
        bold = short.replace(row, '\x1b[1m\x1b[38;5;231m│ Ship it now?\x1b[0m')
        self.assertIsNone(terminal.verified_numbered_menu(self.entry('short'), bold))
        # The same for a wrapped question whose gutter is not dim, or is not in column 0.
        long = (self.DIR / 'long-120.ansi').read_text()
        for name, frame in (('not dim', long.replace('\x1b[2m│', '\x1b[1m│').replace('\x1b[0;2m│', '\x1b[0;1m│')),
                            ('bold and dim', long.replace('\x1b[2m│', '\x1b[1;2m│').replace('\x1b[0;2m│', '\x1b[0;1;2m│')),
                            ('indented', long.replace('\x1b[2m│', ' \x1b[2m│').replace('\x1b[0;2m│', ' \x1b[0;2m│')),
                            ('unstyled', terminal.ANSI_SGR.sub('', long))):
            with self.subTest(name=name):
                self.assertNotEqual(frame, long)
                self.assertIsNone(terminal.verified_numbered_menu(self.entry('long'), frame))


class OneRowGutterAskTests(unittest.TestCase):
    """Claude 2.1.335 live captures at 120 and 47 columns."""
    DIR = Path(__file__).parent / 'fixtures/claude_2.1.335_ask_gutter'

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.transcripts = Path(temp.name)
        self.asks = json.loads((self.DIR / 'asks.json').read_text())

    def frame(self, name):
        return (self.DIR / f'{name}.ansi').read_text()

    def entry(self, name):
        transcript = self.transcripts / f'{name}.jsonl'
        record = {'type': 'assistant', 'message': {'role': 'assistant', 'content': [
            {'type': 'tool_use', 'id': f'tool-{name}', 'name': 'AskUserQuestion',
             'input': {'questions': self.asks[name]}}]}}
        transcript.write_text(json.dumps(record) + '\n')
        return {'id': '%gutter', 'agent': 'claude', 'transcript': str(transcript)}

    def test_current_question_matches_the_capture(self):
        for name in ('plain84', 'multi84', 'plain1'):
            expected = self.asks[name][0]
            labels = [option['label'] for option in expected['options']]
            free_label = 'Type something' if expected['multiSelect'] else 'Type something.'
            for width in (120, 47):
                with self.subTest(name=name, width=width):
                    current = choice_state.ask_current(self.frame(f'{name}-{width}'))
                    self.assertIsNotNone(current)
                    self.assertEqual(current['question'], expected['question'])
                    self.assertIs(current['multi'], expected['multiSelect'])
                    self.assertEqual([item['label'] for item in current['options']],
                                     labels + [free_label, 'Chat about this'])

    def test_one_row_questions_verify_against_the_transcript(self):
        for name in ('plain84', 'multi84'):
            with self.subTest(name=name):
                menu = terminal.verified_numbered_menu(self.entry(name), self.frame(f'{name}-120'))
                self.assertIsNotNone(menu)
                self.assertEqual(menu['question'], self.asks[name][0]['question'])

    def test_review_reads_the_question_and_answer(self):
        question = self.asks['multi84'][0]['question']
        for width in (120, 47):
            with self.subTest(width=width):
                review = choice_state.ask_review(self.frame(f'multi84-review-{width}'))
                self.assertEqual(review, {'selected': True, 'blocks': [(question, 'Apple')]})

    def test_a_non_dim_bar_is_preserved_and_refused(self):
        frame = self.frame('plain84-120')
        self.assertIn('\x1b[2m│', frame)
        frame = frame.replace('\x1b[2m│', '\x1b[1m│', 1)
        current = choice_state.ask_current(frame)
        self.assertIsNotNone(current)
        self.assertEqual(current['question'], '│ ' + self.asks['plain84'][0]['question'])
        self.assertIsNone(terminal.verified_numbered_menu(self.entry('plain84'), frame))


class FreeRowAskTests(unittest.TestCase):
    """Claude 2.1.335 live captures of a one-question ask with a free answer."""
    DIR = Path(__file__).parent / 'fixtures/claude_2.1.335_ask_free'
    CAPTURES = ('cursor1-120', 'freerow-empty-120', 'freerow-empty-47', 'freerow-text-120', 'freerow-text-47')

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        asks = json.loads((self.DIR / 'asks.json').read_text())
        self.question = asks['budget'][0]
        self.typed = asks['typed']
        transcript = Path(temp.name) / 'budget.jsonl'
        record = {'type': 'assistant', 'message': {'role': 'assistant', 'content': [
            {'type': 'tool_use', 'id': 'tool-budget', 'name': 'AskUserQuestion',
             'input': {'questions': asks['budget']}}]}}
        transcript.write_text(json.dumps(record) + '\n')
        self.entry = {'id': '%free', 'agent': 'claude', 'transcript': str(transcript)}

    def frame(self, name):
        return (self.DIR / f'{name}.ansi').read_text()

    def test_reads_the_own_answer_row(self):
        labels = [option['label'] for option in self.question['options']]
        for name in self.CAPTURES:
            with self.subTest(name=name):
                current = choice_state.ask_current(self.frame(name))
                self.assertIsNotNone(current)
                self.assertEqual(current['question'], self.question['question'])
                options = current['options']
                self.assertEqual([item['label'] for item in options[:3]], labels)
                free, chat = options[3:]
                self.assertEqual(free['kind'], 'free')
                self.assertEqual(' '.join(filter(None, (free['label'], free['description']))),
                                 self.typed if name.startswith('freerow-text') else 'Type something.')
                self.assertEqual((chat['kind'], chat['label']), ('chat', 'Chat about this'))
                self.assertEqual([item['id'] for item in options if item['selected']],
                                 [1 if name == 'cursor1-120' else 4])

    def test_verifies_the_same_menu_with_or_without_a_draft(self):
        initial = terminal.verified_numbered_menu(self.entry, self.frame('cursor1-120'))
        self.assertIsNotNone(initial)
        revision = terminal.menu_digest(initial)
        self.assertTrue(revision)
        for name in self.CAPTURES:
            with self.subTest(name=name):
                menu = terminal.verified_numbered_menu(self.entry, self.frame(name))
                self.assertIsNotNone(menu)
                self.assertEqual(menu['question'], self.question['question'])
                self.assertEqual(terminal.menu_digest(menu), revision)

    def test_menu_choose_pastes_and_submits_the_own_answer(self):
        start = self.frame('cursor1-120')
        # Derive the two intermediate frames from cursor1 by moving only the ❯ marker.
        marker = '\x1b[38;5;153m❯\x1b[39m'
        clear = start.replace(marker, ' ', 1)
        frames = [start] + [clear.replace(f'\n  \x1b[38;5;246m{row}.', f'\n{marker} \x1b[38;5;246m{row}.', 1)
                            for row in (2, 3)] + [self.frame('freerow-empty-120')]
        revision = terminal.menu_digest(terminal.verified_numbered_menu(self.entry, start))
        sent = []
        loaded = None
        screen = start

        def run(argv, **kwargs):
            nonlocal screen, loaded
            if argv[1] == 'send-keys':
                sent.extend(argv[4:])
                screen = CLOSED if 'Enter' in sent else frames[sent.count('Down')]
            elif argv[1] == 'load-buffer':
                loaded = kwargs['input']
            elif argv[1] == 'paste-buffer':
                sent.append(('paste', loaded))
                screen = self.frame('freerow-text-120')
            return subprocess.CompletedProcess(argv, 0)

        with patch.object(terminal, 'verify'), patch.object(terminal, 'capture', side_effect=lambda *a, **kw: screen):
            terminal.menu_choose(self.entry, 4, answer=self.typed, run=run, sleep=lambda _: None, revision=revision)
        self.assertEqual(sent, ['Down', 'Down', 'Down', ('paste', self.typed.encode()), 'Enter'])

    def replay_own_answer_clear(self, sent, *, stale_reads, errors=None):
        draft = self.frame('freerow-text-120')
        empty = self.frame('freerow-empty-120')
        menu = terminal.verified_numbered_menu(self.entry, draft)
        revision = terminal.menu_digest(menu)
        reads_after_clear = 0
        loaded = None
        elapsed_ms = 0

        def run(argv, **kwargs):
            nonlocal loaded
            if errors and argv[1] in errors:
                raise errors[argv[1]]
            if argv[1] == 'send-keys':
                sent.extend(argv[4:])
            elif argv[1] == 'load-buffer':
                loaded = kwargs['input']
            elif argv[1] == 'paste-buffer':
                sent.append(('paste', loaded))
            return subprocess.CompletedProcess(argv, 0)

        def capture(*args, **kwargs):
            nonlocal reads_after_clear
            if 'Enter' in sent:
                return CLOSED
            if 'End' not in sent or ('paste', loaded) in sent:
                return draft
            reads_after_clear += 1
            if stale_reads is None or reads_after_clear <= stale_reads:
                return draft
            return empty

        def sleep(seconds):
            nonlocal elapsed_ms
            elapsed_ms += round(seconds * 1000)

        with patch.object(terminal, 'verify'), patch.object(terminal, 'capture', side_effect=capture):
            terminal.menu_choose(self.entry, 4, answer=self.typed, run=run, sleep=sleep, revision=revision)

    def test_menu_choose_waits_for_the_own_answer_row_to_clear(self):
        sent = []
        self.replay_own_answer_clear(sent, stale_reads=5)
        self.assertEqual(sent, ['End', *['BSpace'] * (len(self.typed) + 2), ('paste', self.typed.encode()), 'Enter'])

    def test_menu_choose_keeps_its_result_when_the_buffer_cleanup_fails(self):
        cleanup = subprocess.TimeoutExpired('tmux delete-buffer', 5)
        sent = []
        self.replay_own_answer_clear(sent, stale_reads=0, errors={'delete-buffer': cleanup})
        self.assertEqual(sent[-2:], [('paste', self.typed.encode()), 'Enter'])
        paste, sent = subprocess.TimeoutExpired('tmux paste-buffer', 5), []
        with self.assertRaises(subprocess.TimeoutExpired) as caught:
            self.replay_own_answer_clear(sent, stale_reads=0, errors={'paste-buffer': paste, 'delete-buffer': cleanup})
        self.assertIs(caught.exception, paste)
        self.assertNotIn('Enter', sent)

    def test_menu_choose_times_out_when_the_own_answer_row_never_clears(self):
        sent = []
        with self.assertRaisesRegex(RuntimeError, 'Could not clear the old answer'):
            self.replay_own_answer_clear(sent, stale_reads=None)
        self.assertEqual(sent, ['End', *['BSpace'] * (len(self.typed) + 2)])

    def test_bare_chip_with_multi_question_hint_is_refused(self):
        frame = self.frame('freerow-empty-120')
        single_hint = 'Enter to select · ↑/↓ to navigate · ctrl+g to edit in Vim · Esc to cancel'
        multi_hint = 'Enter to select · Tab/Arrow keys to navigate · ctrl+g to edit in Vim · Esc to cancel'
        self.assertIn(single_hint, frame)
        self.assertIsNone(choice_state.ask_current(frame.replace(single_hint, multi_hint)))


class EllipsisAskTests(unittest.TestCase):
    """Claude 2.1.332, captured with tmux capture-pane -e at 120 by 40."""
    DIR = Path(__file__).parent / 'fixtures/claude_2.1.332_ask_ellipsis'

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.frame = (self.DIR / 'screen.ansi').read_text()
        self.ask = json.loads((self.DIR / 'asks.json').read_text())['ellipsis']
        self.question = self.ask['questions'][0]

    def entry(self, name='ellipsis'):
        transcript = Path(self.temp.name) / f'{name}.jsonl'
        record = {'type': 'assistant', 'message': {'role': 'assistant', 'content': [
            {'type': 'tool_use', 'id': f'tool-{name}', 'name': 'AskUserQuestion', 'input': self.ask}]}}
        transcript.write_text(json.dumps(record) + '\n')
        return {'id': '%ellipsis', 'agent': 'claude', 'transcript': str(transcript)}

    def attention(self, entry):
        plain = terminal.ANSI_SGR.sub('', self.frame)
        with patch.dict(terminal._attention_seen, clear=True):
            terminal.attention(entry, plain, False, now=0, styled_screen=self.frame)
            return terminal.attention(entry, plain, False, now=4, styled_screen=self.frame)

    def test_captured_question_with_ellipsis_verifies(self):
        entry = self.entry()
        menu = terminal.verified_numbered_menu(entry, self.frame)
        self.assertIsNotNone(menu)
        self.assertEqual(menu['question'], self.question['question'])
        self.assertEqual([item['text'] for item in menu['options'][:-2]],
                         [item['label'] for item in self.question['options']])
        revision = terminal.menu_digest(menu)
        self.assertTrue(revision)
        found = self.attention(entry)
        self.assertEqual(found['menu_verified'], revision)
        self.assertTrue(found['ask_current']['ellipsis'])

    def test_options_and_header_with_ellipses_require_exact_matches(self):
        frame = self.frame.replace('relocation…', 'relocation')
        self.question['question'] = self.question['question'].replace('relocation…', 'relocation')
        option = self.question['options'][1]
        original = self.entry()
        for row, field, prefix, suffix, ellipsis in (
                (option, 'label', '', '', '...'),
                (option, 'description', '', '', '…'),
                (self.question, 'header', '☐ ', ' ', '…')):
            with self.subTest(field=field):
                value = row[field]
                variant = frame.replace(prefix + value + suffix, prefix + value + ellipsis + suffix)
                with patch.dict(row, {field: value + ellipsis}):
                    entry = self.entry(field)
                self.assertNotEqual(variant, frame)
                current = choice_state.ask_current(variant)
                self.assertIsNotNone(current)
                self.assertTrue(current['ellipsis'])
                self.assertIsNotNone(terminal.verified_numbered_menu(entry, variant))
                self.assertIsNone(terminal.verified_numbered_menu(original, variant))

    def test_clipped_question_has_no_verified_menu_or_current_display(self):
        self.question['question'] = self.question['question'].replace('relocation…', 'relocation of the root')
        entry = self.entry()
        self.assertIsNone(terminal.verified_numbered_menu(entry, self.frame))
        found = self.attention(entry)
        self.assertEqual(found['reason'], 'menu')
        self.assertFalse(found['menu_verified'])
        self.assertNotIn('ask_current', found)

    def test_parser_flags_ellipsis_and_keeps_question_text(self):
        current = choice_state.ask_current(self.frame)
        self.assertIsNotNone(current)
        self.assertTrue(current['ellipsis'])
        self.assertEqual(current['question'], self.question['question'])


class PreviewAskTests(unittest.TestCase):
    DIR = Path(__file__).parent / 'fixtures/claude_2.1.334_ask_preview'

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.transcripts = Path(temp.name)
        self.asks = json.loads((self.DIR / 'asks.json').read_text())

    def frame(self, name):
        return (self.DIR / f'{name}.ansi').read_text()

    def entry(self, name):
        transcript = self.transcripts / f'{name}.jsonl'
        record = {'type': 'assistant', 'message': {'role': 'assistant', 'content': [
            {'type': 'tool_use', 'id': f'tool-{name}', 'name': 'AskUserQuestion', 'input': self.asks[name]}]}}
        transcript.write_text(json.dumps(record) + '\n')
        return {'id': '%preview', 'agent': 'claude', 'transcript': str(transcript)}

    def test_preview_captures_match_the_transcript(self):
        for fixture, ask, index, cursor in (
            ('q1-120', 'chrome', 0, 1), ('q1-80', 'chrome', 0, 1),
            ('q1-60', 'chrome', 0, 1), ('q1-44', 'chrome', 0, 1),
            ('q1-opt2-120', 'chrome', 0, 2), ('q2-120', 'chrome', 1, 1),
            ('q2-opt2-120', 'chrome', 1, 2), ('after-q1-120', 'chrome', 1, 1),
            ('single-120', 'single', 0, 1), ('single-opt3-120', 'single', 0, 3),
            ('mixed-q1-120', 'mixed', 0, 1),
        ):
            with self.subTest(fixture=fixture):
                frame = self.frame(fixture)
                expected = self.asks[ask]['questions'][index]
                labels = [option['label'] for option in expected['options']]
                current = choice_state.ask_current(frame)
                self.assertIsNotNone(current)
                self.assertEqual((current['index'], current['question']), (index, expected['question']))
                self.assertEqual(current['header'], expected['header'])
                self.assertTrue(current['preview'])
                self.assertFalse(current['ellipsis'])
                self.assertEqual([item['label'] for item in current['options']], labels + ['Chat about this'])
                self.assertEqual([item['id'] for item in current['options'] if item['selected']], [cursor])
                self.assertTrue(all(item['description'] == '' for item in current['options']))
                self.assertEqual([int(key) for key in current['keys'] if key.isdecimal()],
                                 list(range(1, len(labels) + 1)))
                menu = terminal.verified_numbered_menu(self.entry(ask), frame)
                self.assertIsNotNone(menu)
                self.assertEqual([item['text'] for item in menu['options']], labels + ['Chat about this'])
                self.assertEqual((menu['options'][-1]['kind'], menu['options'][-1]['id']), ('chat', len(labels) + 1))
                self.assertEqual([item['detail'] for item in menu['options'][:-1]],
                                 [option['description'] for option in expected['options']])
                self.assertEqual([item['preview'] for item in menu['options'][:-1]],
                                 [option.get('preview', '') for option in expected['options']])
                self.assertTrue(terminal.menu_digest(menu))

    def test_plain_question_in_mixed_ask_still_has_free_answer(self):
        frame = self.frame('mixed-q2-120')
        current = choice_state.ask_current(frame)
        self.assertFalse(current.get('preview'))
        self.assertEqual(current['options'][-2]['kind'], 'free')
        self.assertTrue(terminal.verified_numbered_menu(self.entry('mixed'), frame)['options'][-2]['free'])

    def test_chat_cursor_keeps_the_previewed_option_mark(self):
        # Live 2.1.334 capture: with the cursor on "Chat about this", option 2 keeps its mark because the box
        # still shows its preview. Only the chat row is selected.
        current = choice_state.ask_current(self.frame('q1-chat-120'))
        self.assertIsNotNone(current)
        self.assertEqual([item['kind'] for item in current['options'] if item['selected']], ['chat'])
        self.assertEqual([item['id'] for item in current['options'] if item.get('previewed')], [2])
        menu = terminal.verified_numbered_menu(self.entry('chrome'), self.frame('q1-chat-120'))
        self.assertTrue(menu['options'][-1]['selected'])
        # A chat cursor without the preview mark was never seen: refuse it.
        frame = self.frame('q1-chat-120').replace('❯\x1b[38;5;246m 2.', ' \x1b[38;5;246m 2.')
        self.assertIsNone(choice_state.ask_current(frame))

    def test_refuses_incomplete_or_ambiguous_layout(self):
        frame = self.frame('q1-120')
        for reason, changed in (
            ('garbled', self.frame('q1-22')),
            ('outside box', frame.replace('│ \x1b[39mClick', 'X \x1b[39mClick')),
            ('missing notes', '\n'.join(row for row in frame.splitlines() if 'Notes:' not in row)),
            ('two option marks', frame.replace(' \x1b[38;5;246m 2.', '❯\x1b[38;5;246m 2.', 1)),
            ('different hint', frame.replace('n to add notes · Tab', 'n to add notes ·• Tab')),
        ):
            with self.subTest(reason=reason):
                self.assertNotEqual(changed, frame)
                self.assertIsNone(choice_state.ask_current(changed))

    def test_refuses_a_box_with_a_missing_or_shifted_wall(self):
        # Review of 01cd922d: a broken box must not pass as the preview layout.
        for name, inside in (('q1-120', 'Click (Factory 1)'), ('mixed-q1-120', '(Blue pill)'), ('q1-44', 'Audit…')):
            frame = self.frame(name)
            self.assertIsNotNone(choice_state.ask_current(frame))
            rows = frame.split('\n')
            at = next(i for i, row in enumerate(rows) if inside in row)
            plain = terminal.ANSI_SGR.sub('', rows[at]).rstrip()
            self.assertTrue(plain.endswith('│'))
            self.assertIsNotNone(choice_state.ask_current('\n'.join(rows[:at] + [plain] + rows[at + 1:])))
            for reason, changed in (('no right wall', plain[:-1] + ' '), ('wall moved left', plain[:-2] + '│'),
                                    ('wall moved right', plain[:-1] + ' │'),
                                    ('no left wall', plain.replace('│', ' ', 1))):
                with self.subTest(name=name, reason=reason):
                    self.assertIsNone(choice_state.ask_current('\n'.join(rows[:at] + [changed] + rows[at + 1:])))

    def test_refuses_a_clip_marker_that_is_not_just_above_the_bottom_edge(self):
        # B776 review round 2: the "✂ N lines hidden" row may only sit right above the bottom edge.
        for name, inside in (('q1-120', 'Click (Factory 1)'), ('mixed-q1-120', '(Blue pill)')):
            frame = self.frame(name)
            rows = frame.split('\n')
            at = next(i for i, row in enumerate(rows) if inside in row)
            plain = terminal.ANSI_SGR.sub('', rows[at]).rstrip()
            column = plain.index('│')
            width = len(plain) - column
            marker = '├─── ✂ ─── 5 lines hidden '
            single = plain[:column] + marker + '─' * (width - len(marker) - 1) + '┤'
            wrapped = [plain[:column] + '├─── ✂ ─── 5 lines', plain[:column] + 'hidden ┤']
            # Inserted above a content row, so a box row (not the bottom edge) follows the marker.
            for reason, changed in (('single row mid-box', rows[:at] + [single] + rows[at:]),
                                    ('wrapped mid-box', rows[:at] + wrapped + rows[at:])):
                with self.subTest(name=name, reason=reason):
                    self.assertIsNone(choice_state.ask_current('\n'.join(changed)))
        # The real narrow captures keep the marker right above the bottom edge and still read.
        for name in ('q1-44', 'q1-22'):
            rows = self.frame(name).split('\n')
            self.assertTrue(any('✂' in row for row in rows))
        self.assertIsNotNone(choice_state.ask_current(self.frame('q1-44')))
        # Moving the real wrapped marker up by one row is refused.
        rows = self.frame('q1-44').split('\n')
        at = next(i for i, row in enumerate(rows) if '✂' in row)
        moved = rows[:at - 1] + rows[at:at + 2] + [rows[at - 1]] + rows[at + 2:]
        self.assertIsNone(choice_state.ask_current('\n'.join(moved)))

    def test_refuses_a_wrapped_clip_marker_that_fits_on_one_row_or_hides_under_two_lines(self):
        # B776 review round 3: the two-row marker only appears when the one-row marker is wider than the box,
        # and Claude 2.1.334 marks a cut only when at least two lines are hidden.
        for name in ('q1-120', 'mixed-q1-120', 'single-120'):
            rows = self.frame(name).split('\n')
            bottom = next(i for i, row in enumerate(rows) if '└' in row)
            plain = terminal.ANSI_SGR.sub('', rows[bottom])
            column = plain.index('└')
            wrapped = [plain[:column] + '├─── ✂ ─── 5 lines', plain[:column] + 'hidden ┤']
            with self.subTest(name=name):
                self.assertIsNone(choice_state.ask_current('\n'.join(rows[:bottom] + wrapped + rows[bottom:])))
        # The real narrow captures (44 and 47 columns) wrap the marker and still read and verify.
        for name in ('q1-44', 'q1-47'):
            with self.subTest(name=name):
                self.assertIn('✂', self.frame(name))
                self.assertTrue(terminal.verified_numbered_menu(self.entry('chrome'), self.frame(name)))
        # A count under two is refused; the real count still reads.
        frame = self.frame('q1-44')
        self.assertIn('52 lines', frame)
        self.assertIsNotNone(choice_state.ask_current(frame))
        for count in ('0', '1'):
            with self.subTest(count=count):
                self.assertIsNone(choice_state.ask_current(frame.replace('52 lines', count + ' lines')))

    def test_clip_marker_has_exactly_three_dashes_on_each_side(self):
        # B776 review round 4: Claude 2.1.334 draws "├─── ✂ ─── N lines"; other dash runs are refused before any
        # width test. Real captures: one row at 120 columns (long-120), wrapped at 44 and 47 columns.
        long = self.frame('long-120')
        self.assertIn('├─── ✂ ─── 38 lines hidden ─', terminal.ANSI_SGR.sub('', long))
        menu = terminal.verified_numbered_menu(self.entry('long'), long)
        self.assertEqual([item['text'] for item in menu['options']], ['Tall', 'Short', 'Chat about this'])
        for name in ('q1-44', 'q1-47', 'long-120'):
            frame = self.frame(name)
            self.assertIsNotNone(choice_state.ask_current(frame))
            for reason, changed in (('long left', frame.replace('├─── ✂', '├──── ✂')),
                                    ('short left', frame.replace('├─── ✂', '├── ✂')),
                                    ('long right', frame.replace('✂ ─── ', '✂ ──── ')),
                                    ('short right', frame.replace('✂ ─── ', '✂ ── '))):
                with self.subTest(name=name, reason=reason):
                    self.assertNotEqual(changed, frame)
                    self.assertIsNone(choice_state.ask_current(changed))
        # A fake wrapped marker made wide with extra dashes, in frames where the real marker fits on one row.
        for name in ('q1-120', 'mixed-q1-120', 'single-120'):
            rows = self.frame(name).split('\n')
            bottom = next(i for i, row in enumerate(rows) if '└' in row)
            plain = terminal.ANSI_SGR.sub('', rows[bottom])
            column = plain.index('└')
            wide = [plain[:column] + '├' + '─' * 90 + ' ✂ ─── 5 lines', plain[:column] + 'hidden ┤']
            with self.subTest(name=name, reason='padded wrap'):
                self.assertIsNone(choice_state.ask_current('\n'.join(rows[:bottom] + wide + rows[bottom:])))

    def test_clip_count_is_a_plain_number_the_preview_can_produce(self):
        # B776 review round 5: the hidden-line count is ASCII digits, and it cannot exceed what the shown option's
        # preview can wrap into (its characters plus its lines), checked against the transcript.
        for name in ('q1-120', 'mixed-q1-120'):
            rows = self.frame(name).split('\n')
            bottom = next(i for i, row in enumerate(rows) if '└' in row)
            plain = terminal.ANSI_SGR.sub('', rows[bottom])
            column = plain.index('└')
            for count in ('9' * 69, '9' * 27):
                wide = [plain[:column] + '├─── ✂ ─── ' + count + ' lines', plain[:column] + 'hidden ┤']
                with self.subTest(name=name, digits=len(count)):
                    self.assertIsNone(choice_state.ask_current('\n'.join(rows[:bottom] + wide + rows[bottom:])))
        for name, real, ask in (('q1-44', '52', 'chrome'), ('q1-47', None, 'chrome'), ('long-120', '38', 'long')):
            frame = self.frame(name)
            real = real or re.search(r'✂ ─── (\d+) lines', terminal.ANSI_SGR.sub('', frame))[1]
            self.assertTrue(terminal.verified_numbered_menu(self.entry(ask), frame))
            for reason, count in (('arabic-indic digits', ''.join(chr(0x660 + int(d)) for d in real)),
                                  ('fullwidth digits', ''.join(chr(0xff10 + int(d)) for d in real)),
                                  ('leading zero', '0' + real), ('seven digits', '1000000'),
                                  ('more than the preview can wrap into', '99999')):
                changed = frame.replace('✂ ─── ' + real + ' lines', '✂ ─── ' + count + ' lines')
                with self.subTest(name=name, reason=reason):
                    self.assertNotEqual(changed, frame)
                    self.assertIsNone(terminal.verified_numbered_menu(self.entry(ask), changed))

    def test_refuses_labels_that_read_the_same(self):
        # The screen shows labels only, so two labels equal after whitespace cannot be told apart.
        # Option 1 keeps its wrapped second row: "Pill" + "color" joins to the same label as option 2.
        frame = (self.frame('q1-120').replace('One open at a time', 'Pill' + ' ' * 14, 1)
                 .replace('(Recommended)', 'color' + ' ' * 8, 1).replace('Many open, like Chrome', 'Pill color' + ' ' * 12, 1))
        current = choice_state.ask_current(frame)
        self.assertEqual([item['label'] for item in current['options'][:2]], ['Pill color', 'Pill color'])
        options = self.asks['chrome']['questions'][0]['options']
        options[0]['label'], options[1]['label'] = 'Pill color', 'Pill  color'
        self.assertIsNone(terminal.verified_numbered_menu(self.entry('chrome'), frame))

    def test_refuses_transcript_mismatches(self):
        frame = self.frame('q1-120')
        entry = self.entry('chrome')
        changed = frame.replace('Many open, like Chrome', 'Many open, like Chromx')
        self.assertIsNotNone(choice_state.ask_current(changed))
        self.assertIsNone(terminal.verified_numbered_menu(entry, changed))
        # A preview on another question cannot authorize the preview layout here.
        for option in self.asks['chrome']['questions'][0]['options']:
            del option['preview']
        self.assertIsNone(terminal.verified_numbered_menu(self.entry('chrome'), frame))

    def test_wide_label_keeps_the_box_aligned_and_flags_literal_ellipsis(self):
        label = '設…  AB'
        frame = self.frame('single-120').replace('Sidebar', label)
        expected = self.asks['single']['questions'][0]['options'][0]
        expected['label'] = label
        current = choice_state.ask_current(frame)
        self.assertTrue(current['ellipsis'])
        self.assertEqual(current['options'][0]['label'], '設… AB')
        menu = terminal.verified_numbered_menu(self.entry('single'), frame)
        self.assertEqual(menu['options'][0]['text'], label)

    def test_attention_publishes_the_verified_preview_menu(self):
        entry = self.entry('mixed')
        frame = self.frame('mixed-q1-120')
        plain = terminal.ANSI_SGR.sub('', frame)
        with patch.dict(terminal._attention_seen, clear=True):
            terminal.attention(entry, plain, False, now=0, styled_screen=frame)
            found = terminal.attention(entry, plain, False, now=4, styled_screen=frame)
        self.assertEqual(found['menu_verified'], terminal.menu_digest(terminal.verified_numbered_menu(entry, frame)))
        self.assertEqual(found['options'][0]['preview'], '(Blue pill)')
        self.assertTrue(found['ask_current']['preview'])

    def test_menu_choose_checks_the_cursor_before_enter(self):
        frame = self.frame('q1-120')
        focused = self.frame('q1-opt2-120')
        entry = self.entry('chrome')
        revision = terminal.menu_digest(terminal.verified_numbered_menu(entry, frame))
        for redraw, keys in ((focused, ['Down', 'Enter']), (frame, ['Down'])):
            with self.subTest(keys=keys), patch.object(terminal, 'verify'):
                sent = []

                def run(argv, **kwargs):
                    if argv[1] == 'send-keys':
                        sent.extend(argv[4:])
                    shown = CLOSED if 'Enter' in sent else redraw if sent else frame
                    return subprocess.CompletedProcess(argv, 0, shown)

                def choose():
                    terminal.menu_choose(entry, 2, label='Many open, like Chrome', run=run,
                                         sleep=lambda _: None, revision=revision)

                if 'Enter' in keys:
                    choose()
                else:
                    with self.assertRaisesRegex(RuntimeError, 'The cursor did not move'):
                        choose()
                self.assertEqual(sent, keys)

    def test_review_reads_gutter_questions_and_answers(self):
        questions = self.asks['chrome']['questions']
        self.assertEqual(choice_state.ask_review(self.frame('review-120')), {
            'selected': True,
            'blocks': [(question['question'], question['options'][0]['label']) for question in questions],
        })
        # Live 2.1.334: one multi-select question reviews without the "│" gutter, at both widths.
        for name in ('multi-review-120', 'multi-review-47'):
            with self.subTest(name=name):
                self.assertEqual(choice_state.ask_review(self.frame(name)),
                                 {'selected': True, 'blocks': [('Pick any fruits.', 'Apple')]})

    def test_submit_of_a_wrapped_multiselect_question_reads_the_guttered_review(self):
        # B776 review of 55b31a70: a single multi-select question that wraps reviews with the "│" gutter. Live
        # 2.1.334 captures at 120 and 47 columns; the same Submit was written live and Claude recorded the answer.
        question = self.asks['multiwrap']['questions'][0]['question']
        for width in ('120', '47'):
            review = self.frame(f'multiwrap-{width}-review')
            with self.subTest(width=width):
                self.assertEqual(choice_state.ask_review(review), {'selected': True, 'blocks': [(question, 'Apple')]})
                submit = self.frame(f'multiwrap-submit-{width}')
                entry = self.entry('multiwrap')
                menu = terminal.verified_numbered_menu(entry, submit)
                self.assertTrue(menu and menu['multi'] and menu['control']['kind'] == 'submit')
                self.assertEqual([terminal.picker_row_key(item) for item in menu['options'] if item.get('checked')],
                                 ['Apple\nRed.'])
                for redraw, keys in ((review, ['Enter', 'Enter']),
                                     # A review that names another answer: send nothing after the first Enter.
                                     (review.replace('→ Apple', '→ Pear'), ['Enter'])):
                    sent = []

                    def run(argv, **kwargs):
                        if argv[1] == 'send-keys':
                            sent.extend(argv[4:])
                        return subprocess.CompletedProcess(argv, 0, redraw if sent else submit)

                    with patch.object(terminal, 'verify'):
                        try:
                            terminal.picker_choose(entry, None, ['Apple\nRed.'], then='Enter', run=run,
                                                   sleep=lambda _: None, revision=terminal.menu_digest(menu))
                        except terminal.MenuChanged:
                            self.assertEqual(keys, ['Enter'])
                    self.assertEqual(sent, keys)

    def test_single_multiselect_question_verifies_at_both_widths(self):
        # The final Submit of this question was written live at 120 and 47 columns (B776 review of 3c1849f8).
        for name in ('multi-120', 'multi-47'):
            with self.subTest(name=name):
                menu = terminal.verified_numbered_menu(self.entry('multi'), self.frame(name))
                self.assertTrue(menu and menu['multi'])
                self.assertEqual([terminal.picker_row_key(item) for item in menu['options'] if item['kind'] == 'option'],
                                 ['Apple\nRed.', 'Pear\nGreen.', 'Plum\nPurple.'])

    def test_option_column_taller_than_the_box(self):
        # Live 2.1.334: the options and the box are separate columns. Options run on below the box, and the
        # Notes row can sit beside an option (tall4-*, wrap3-*).
        for ask, names in (('tall', ('tall4-120', 'tall4-opt2-120', 'tall4-opt3-120', 'tall4-opt4-120', 'tall4-chat-120',
                                     'tall4-opt1-47', 'tall4-opt2-47', 'tall4-opt3-47', 'tall4-opt4-47', 'tall4-chat-47')),
                           ('wrap', ('wrap3-120', 'wrap3-opt3-120'))):
            expected = self.asks[ask]['questions'][0]['options']
            for name in names:
                with self.subTest(name=name):
                    frame = self.frame(name)
                    menu = terminal.verified_numbered_menu(self.entry(ask), frame)
                    self.assertIsNotNone(menu)
                    self.assertEqual([item['text'] for item in menu['options']],
                                     [option['label'] for option in expected] + ['Chat about this'])
                    self.assertEqual([item.get('preview', '') for item in menu['options'][:-1]],
                                     [option.get('preview', '') for option in expected])
                    cursor = 'chat' if '-chat-' in name else re.search(r'opt(\d)', name)[1] if 'opt' in name else '1'
                    selected = [item for item in menu['options'] if item['selected']]
                    self.assertEqual(len(selected), 1)
                    self.assertEqual(selected[0]['kind'] if cursor == 'chat' else str(selected[0]['id']), cursor)

    def test_refuses_a_wrapped_label_drawn_without_its_number_on_the_first_row(self):
        # Live 2.1.334 at 47 columns draws "❯   A very long option" then " 1.label that has to". No guess.
        for name in ('wrap3-47', 'wrap3-opt3-47'):
            with self.subTest(name=name):
                self.assertIsNone(choice_state.ask_current(self.frame(name)))

    def test_refuses_a_box_without_a_content_row(self):
        # B776 review of 3c1849f8: Claude always draws a content row ("No preview available" when there is none).
        for name, ask in (('mixed-q1-120', 'mixed'), ('long-120', 'long'), ('tall4-opt4-120', 'tall'), ('tall4-opt4-47', 'tall')):
            frame = self.frame(name)
            self.assertTrue(terminal.verified_numbered_menu(self.entry(ask), frame))
            rows = frame.split('\n')
            plain = [terminal.ANSI_SGR.sub('', row).rstrip() for row in rows]
            top = next(i for i, row in enumerate(plain) if '┌' in row)
            column = plain[top].index('┌')
            rule = next(i for i in range(top, len(plain)) if re.fullmatch(r'─{3,}', plain[i]))
            content = [i for i in range(top, rule) if plain[i][column:column + 1] == '│']
            self.assertTrue(content)
            # Clear the box cells of each content row; keep the option column.
            changed = [plain[i][:column].rstrip() if i in content else row for i, row in enumerate(rows)]
            # Or drop those cells from the right column only, so the bottom edge sits right under the top edge.
            lefts = [row[:column] for row in plain[top:rule]]
            rights = [row[column:] for i, row in enumerate(plain[top:rule], top) if i not in content]
            rights += [''] * (len(lefts) - len(rights))
            closed = rows[:top] + [(left.ljust(column) + right).rstrip() for left, right in zip(lefts, rights)] + rows[rule:]
            for reason, frame_ in (('cleared', changed), ('removed', closed)):
                with self.subTest(name=name, reason=reason):
                    self.assertIsNone(choice_state.ask_current('\n'.join(frame_)))

    def test_refuses_the_notes_column_out_of_place(self):
        frame = self.frame('tall4-opt4-120')
        rows = frame.split('\n')
        plain = [terminal.ANSI_SGR.sub('', row).rstrip() for row in rows]
        notes = next(i for i, row in enumerate(plain) if 'Notes:' in row)
        huge = next(i for i, row in enumerate(plain) if '4. Huge' in row)
        column = plain[notes].index('Notes:')
        for reason, changed in (
            ('no gap above notes', rows[:huge] + [plain[huge].ljust(column) + 'Notes: press n to add notes'] + rows[huge + 1:notes] + rows[notes + 1:]),
            ('two gap rows', rows[:notes] + [''] + rows[notes:]),
            ('option after the option column ended', rows[:notes] + ['  5. Extra'] + rows[notes + 1:]),
            ('text after notes', rows[:notes + 1] + [' ' * column + 'more'] + rows[notes + 1:]),
        ):
            with self.subTest(reason=reason):
                self.assertNotEqual(changed, rows)
                self.assertIsNone(choice_state.ask_current('\n'.join(changed)))

    def test_menu_choose_reaches_an_option_without_a_preview(self):
        # B776 review of 3c1849f8: a shorter preview must not stop the answer. Replay the live Down steps.
        for width in ('120', '47'):
            frames = [self.frame('tall4-120' if width == '120' else 'tall4-opt1-47')] + [
                self.frame(f'tall4-opt{n}-{width}') for n in (2, 3, 4)]
            entry = self.entry('tall')
            revision = terminal.menu_digest(terminal.verified_numbered_menu(entry, frames[0]))
            with self.subTest(width=width), patch.object(terminal, 'verify'):
                sent = []

                def run(argv, **kwargs):
                    if argv[1] == 'send-keys':
                        sent.extend(argv[4:])
                    return subprocess.CompletedProcess(argv, 0, CLOSED if 'Enter' in sent else frames[min(sent.count('Down'), 3)])

                terminal.menu_choose(entry, 4, label='Huge', run=run, sleep=lambda _: None, revision=revision)
                self.assertEqual(sent, ['Down', 'Down', 'Down', 'Enter'])


if __name__ == '__main__':
    unittest.main()


class Claude346AskTests(unittest.TestCase):
    """Claude Code 2.1.346 redrew the question screen (fixtures/claude_2.1.346_asks, B1485)."""
    DIR = Path(__file__).parent / 'fixtures/claude_2.1.346_asks'

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.asks = json.loads((self.DIR / 'asks.json').read_text())

    def frame(self, name):
        return (self.DIR / name).read_text()

    def entry(self, name):
        transcript = Path(self.temp.name) / f'{name}.jsonl'
        record = {'type': 'assistant', 'message': {'role': 'assistant', 'content': [
            {'type': 'tool_use', 'id': f'tool-{name}', 'name': 'AskUserQuestion', 'input': self.asks[name]}]}}
        transcript.write_text(json.dumps(record) + '\n')
        return {'id': '%346', 'agent': 'claude', 'transcript': str(transcript)}

    def test_every_question_state_reads_at_both_widths(self):
        # name: (index, total, multi, cursor row id or 'submit', checked ids)
        cases = {'ask_single': (0, 1, False, 1, set()), 'ask_single_cursor2': (0, 1, False, 2, set()),
                 'ask_single_cursor_free': (0, 1, False, 4, set()), 'ask_long': (0, 1, False, 1, set()),
                 'ask_multi': (0, 1, True, 1, set()), 'ask_multi_checked1_cursor2': (0, 1, True, 2, {1}),
                 'ask_multi_cursor_submit': (0, 1, True, 'submit', {1}),
                 'ask_two': (0, 2, False, 1, set()), 'ask_two_q2': (1, 2, False, 1, set())}
        for name, (index, total, multi, cursor, checked) in cases.items():
            for width in (120, 47):
                # Several questions: only colour shows the current tab, so only the styled capture is read.
                for suffix in ('.ansi',) if total > 1 else ('.ansi', '.txt'):
                    with self.subTest(name=f'{name}_{width}{suffix}'):
                        current = choice_state.ask_current(self.frame(f'{name}_{width}{suffix}'))
                        if name == 'ask_single_cursor_free' and width == 47:
                            self.assertIsNotNone(current)  # the hints wrap to two rows
                        self.assertEqual((current['index'], current['total'], current['multi']), (index, total, multi))
                        selected = [o['id'] for o in current['options'] if o['selected']]
                        self.assertEqual(selected or ['submit'], [cursor] if cursor != 'submit' else ['submit'])
                        self.assertEqual({o['id'] for o in current['options'] if o.get('checked')}, checked)
                        self.assertEqual(current['options'][-1]['kind'], 'free')
                        self.assertNotIn('chat', [o['kind'] for o in current['options']])

    def test_review_tab_and_plain_multi_question_frames_are_refused(self):
        for name in ('ask_two_review_120.ansi', 'ask_two_review_47.ansi', 'ask_two_review_120.txt', 'ask_two_120.txt'):
            with self.subTest(name=name):
                self.assertIsNone(choice_state.ask_current(self.frame(name)))

    def test_changed_rows_are_refused(self):
        base = self.frame('ask_single_120.txt')
        for reason, changed in (
                ('foreign hint', base.replace('enter to select', 'enter to sel')),
                ('no esc hint', base.replace(' · esc to cancel', '')),
                ('two cursors', base.replace('    2. Medium', '  ❯ 2. Medium')),
                ('gap in ids', base.replace('3. Large', '5. Large')),
                ('chat row', base.replace('    4. Type something else', '    4. Type something else\n    5. Chat about this')),
                ('cut label', base.replace('Ask · Size', 'Ask · Si…')),
        ):
            with self.subTest(reason=reason):
                self.assertNotEqual(changed, base)
                current = choice_state.ask_current(changed)
                self.assertTrue(current is None or current['ellipsis'], reason)

    def test_verified_menu_matches_the_transcript(self):
        for name, frame in (('single', 'ask_single_120.ansi'), ('single', 'ask_single_47.txt'),
                            ('long', 'ask_long_47.ansi'), ('two', 'ask_two_120.ansi'), ('two', 'ask_two_q2_47.ansi')):
            with self.subTest(frame=frame):
                menu = terminal.verified_numbered_menu(self.entry(name), self.frame(frame))
                self.assertIsNotNone(menu)
                index = 1 if 'q2' in frame else 0
                expected = self.asks[name]['questions'][index]
                self.assertEqual(menu['question'], expected['question'])
                self.assertEqual([o['text'] for o in menu['options'][:-1]], [o['label'] for o in expected['options']])
                self.assertTrue(menu['options'][-1]['free'])
        wrong = dict(self.asks['single'], questions=[dict(self.asks['single']['questions'][0], question='Which size?')])
        self.asks['wrong'] = wrong
        self.assertIsNone(terminal.verified_numbered_menu(self.entry('wrong'), self.frame('ask_single_120.ansi')))

    def test_menu_choose_moves_to_the_option_then_enters(self):
        entry = self.entry('single')
        frames = [self.frame('ask_single_120.ansi'), self.frame('ask_single_cursor2_120.ansi')]
        revision = terminal.menu_digest(terminal.verified_numbered_menu(entry, frames[0]))
        sent = []

        def run(argv, **kwargs):
            if argv[1] == 'send-keys':
                sent.extend(argv[4:])
            return subprocess.CompletedProcess(argv, 0, CLOSED if 'Enter' in sent else frames[min(sent.count('Down'), 1)])
        with patch.object(terminal, 'verify'):
            terminal.menu_choose(entry, 2, label='Medium', run=run, sleep=lambda _: None, revision=revision)
        self.assertEqual(sent, ['Down', 'Enter'])

    def test_codex_round_1_screens_are_refused(self):
        single = self.frame('ask_single_120.txt')
        narrow = self.frame('ask_single_47.txt')
        for reason, changed in (
                ('chat row as question', single.replace('  Which pill size?', '● Which pill size?')),
                ('only esc hint', narrow.replace('  enter to select · esc to cancel', '  esc to cancel')),
                ('toggle hint on a single list', narrow.replace('  enter to select · esc to cancel', '  space to toggle · esc to cancel')),
                ('leading zero', single.replace('❯ 1. Small', '❯ 01. Small'))):
            with self.subTest(reason=reason):
                self.assertNotEqual(changed, single if 'narrow' not in reason else narrow)
                self.assertIsNone(choice_state.ask_current(changed))

    def test_older_draft_that_reads_like_the_new_placeholder_is_still_a_draft(self):
        older = Path(__file__).parent / 'fixtures/claude_2.1.335_ask_free/cursor1-120.ansi'
        if not older.exists():
            self.skipTest('no 2.1.335 free-row capture')
        frame = older.read_text()
        self.assertIn('Type something.', frame)
        menu = choice_state.ask_current(frame.replace('Type something.', 'Type something else'))
        if menu is not None:
            self.assertNotEqual(menu.get('layout'), '2.1.346')


class Claude358OwnAnswerTests(unittest.TestCase):
    """B1733: a typed own answer on the redrawn question card (fixtures/claude_2.1.358_ask_free)."""
    DIR = Path(__file__).parent / 'fixtures/claude_2.1.358_ask_free'
    ANSWER = ('Please use medium, see https://example.com/a/very/long/path/that/does/not/fit/in/one/row/of/a/narrow/'
              'pane ok')

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        asks = json.loads((self.DIR / 'asks.json').read_text())
        self.entries = {}
        for name, ask in asks.items():
            transcript = Path(temp.name) / f'{name}.jsonl'
            transcript.write_text(json.dumps({'type': 'assistant', 'message': {'role': 'assistant', 'content': [
                {'type': 'tool_use', 'id': f'tool-{name}', 'name': 'AskUserQuestion', 'input': ask}]}}) + '\n')
            self.entries[name] = {'id': '%358', 'agent': 'claude', 'transcript': str(transcript)}

    def frame(self, name):
        return (self.DIR / f'{name}.ansi').read_text()

    def menu(self, name, ask='single'):
        return terminal.verified_numbered_menu(self.entries[ask], self.frame(name))

    def test_the_typed_row_reads_and_keeps_the_card_revision(self):
        revision = terminal.menu_digest(self.menu('empty_120'))
        for name in ('typed_120', 'typed_47', 'typed_cursor3_47'):
            with self.subTest(name=name):
                menu = self.menu(name)
                free = menu['options'][-1]
                self.assertEqual((free['free'], free['detail']), (True, ''))
                self.assertEqual(''.join(free['text'].split()), ''.join(self.ANSWER.split()))
                self.assertEqual(terminal.menu_digest(menu), revision)
        self.assertEqual(self.menu('multi_typed_120', 'two')['options'][-1]['text'], 'Also a teal one please')
        self.assertEqual(self.menu('two_q2_typed_120', 'two')['options'][-1]['text'], 'Extra large')

    def choose(self, before, after, answer, size='120 40'):
        """menu_choose over captured screens: `before` until a key or paste lands, then `after`."""
        revision = terminal.menu_digest(self.menu(before))
        sent, screen = [], [self.frame(before)]

        def run(argv, **kwargs):
            if argv[1] == 'display-message':
                return subprocess.CompletedProcess(argv, 0, size + '\n')
            if argv[1] == 'send-keys':
                sent.extend(argv[4:])
                if 'BSpace' in argv:
                    screen[0] = self.frame('empty_120')
                elif 'Enter' in argv:
                    screen[0] = CLOSED
            elif argv[1] == 'paste-buffer':
                sent.append('paste')
                screen[0] = self.frame(after)
            return subprocess.CompletedProcess(argv, 0, screen[0])
        with patch.object(terminal, 'verify'):
            try:
                terminal.menu_choose(self.entries['single'], 4, answer=answer, run=run, sleep=lambda _: None,
                                     revision=revision)
            finally:
                self.sent = sent
        return sent

    def test_pastes_and_submits_at_both_widths(self):
        for after, size in (('typed_120', '120 40'), ('typed_47', '47 40')):
            with self.subTest(after=after):
                self.assertEqual(self.choose('empty_120', after, self.ANSWER, size), ['paste', 'Enter'])

    def test_replaces_an_old_answer(self):
        sent = self.choose('typed_120', 'typed_120', self.ANSWER)
        self.assertEqual((sent[0], sent[1], sent[-2:]), ('End', 'BSpace', ['paste', 'Enter']))

    def test_no_enter_when_the_row_shows_other_text(self):
        with self.assertRaisesRegex(terminal.DraftError, 'different text'):
            self.choose('empty_120', 'typed_120', self.ANSWER + ' and more')
        self.assertEqual(self.sent, ['paste'])

    def test_an_answer_that_looks_like_a_control_or_chat_row_still_reads(self):
        for last in ('Submit', 'Next'):
            frame = self.frame('typed_47').replace('fit/in/one/row/of/a/narrow/pane ok', last)
            self.assertIn(last, frame)
            menu = terminal.verified_numbered_menu(self.entries['single'], frame)
            self.assertTrue(menu['options'][-1]['text'].endswith(' ' + last))
        frame = self.frame('typed_120').replace('Please use medium', 'Chat about this first')
        self.assertTrue(terminal.verified_numbered_menu(self.entries['single'], frame)['options'][-1]['text']
                        .startswith('Chat about this first'))

    def keys(self, screens, ask, call, size='120 40'):
        """Run `call(entry, run)` over captured screens: each key or paste moves to the next screen."""
        sent, screen = [], [self.frame(screens[0])]

        def run(argv, **kwargs):
            if argv[1] == 'display-message':
                return subprocess.CompletedProcess(argv, 0, size + '\n')
            if argv[1] in ('send-keys', 'paste-buffer'):
                sent.extend(argv[4:] if argv[1] == 'send-keys' else ['paste'])
                if len(screens) > len(sent):
                    screen[0] = self.frame(screens[len(sent)])
                elif sent[-1] == 'Enter':
                    screen[0] = CLOSED
            return subprocess.CompletedProcess(argv, 0, screen[0])
        self.sent = sent
        with patch.object(terminal, 'verify'):
            call(self.entries[ask], run)
        return sent

    def type_multi(self, screens, answer):
        revision = terminal.menu_digest(self.menu(screens[0], 'two'))
        return self.keys(screens, 'two', lambda entry, run: terminal.menu_choose(
            entry, 3, answer=answer, run=run, sleep=lambda _: None, revision=revision))

    def test_a_multi_select_answer_is_typed_and_ticked_without_enter(self):
        sent = self.type_multi(['multi_empty_120', 'multi_typed_120'], 'Also a teal one please')
        self.assertEqual(sent, ['paste'])

    def test_a_multi_select_edit_reports_that_nothing_was_submitted(self):
        results, choose = [], terminal.menu_choose
        with patch.object(terminal, 'menu_choose', lambda *a, **k: results.append(choose(*a, **k))):
            self.type_multi(['multi_empty_120', 'multi_typed_120'], 'Also a teal one please')
        self.assertEqual(results, [False])

    def test_a_replacement_may_use_the_rows_of_the_answer_it_replaces(self):
        menu = self.menu('multi_one_typed_47', 'one')
        row = menu['options'][-1]
        old = row['text'] + (' ' + row['detail'] if row['detail'] else '')
        frame = self.frame('multi_one_typed_47')
        def run(args, **_):
            return SimpleNamespace(stdout='47 24' if 'display-message' in args else frame)
        with patch.object(terminal, 'capture', lambda *a: frame):
            with self.assertRaisesRegex(ValueError, 'too long'):
                terminal.refuse_long_answer({'id': '%1'}, 'x' * 300, run, box=True)
            terminal.refuse_long_answer({'id': '%1'}, 'x' * 300, run, box=True, old=old)

    def test_an_empty_answer_removes_the_multi_select_one(self):
        typed = self.menu('multi_typed_120', 'two')['options'][-1]['text']
        count = 1 + len(typed) + 2
        sent = self.type_multi(['multi_typed_120'] * count + ['multi_empty_120'], '')
        self.assertEqual((sent[0], set(sent[1:])), ('End', {'BSpace'}))
        with self.assertRaisesRegex(ValueError, 'Type your answer'):
            self.choose('empty_120', 'typed_120', '')  # a single-select answer is never empty
        self.assertEqual(self.sent, [])

    def done(self, screens, ask, size='120 40'):
        menu = self.menu(screens[0], ask)
        labels = [terminal.picker_row_key(item) for item in menu['options'] if item.get('checked')]
        return self.keys(screens, ask, lambda entry, run: terminal.picker_choose(
            entry, None, labels, then='Enter', run=run, sleep=lambda _: None,
            revision=terminal.menu_digest(menu)), size)

    def cursor_on_control(self, name):
        """The captured screen with the cursor moved from the own row to Next or Submit below it."""
        lines = [line.replace('❯', ' ') if '✔]' in line else line for line in self.frame(name).split('\n')]
        row = next(i for i, line in enumerate(lines) if re.sub(r'\x1b\[[0-9;]*m', '', line).strip() in ('Next', 'Submit'))
        word = re.sub(r'\x1b\[[0-9;]*m', '', lines[row]).strip()  # styled as in 2.1.346's cursor-on-Submit capture
        lines[row] = f'  \x1b[38;5;153m❯\x1b[39m    \x1b[1m\x1b[38;5;153m{word}\x1b[0m'
        return '\n'.join(lines)

    def done_from_own_row(self, typed, ask, after):
        screens = {'moved': self.cursor_on_control(typed), 'gone': '❯ \n'}
        frame = self.frame
        self.frame = lambda name: screens.get(name) or frame(name)
        return self.done([typed, 'moved', after], ask, '47 24')

    def test_done_moves_below_the_own_row_and_takes_next(self):
        self.assertEqual(self.done_from_own_row('multi_typed_47', 'pets', 'multi_last_empty_47'), ['Down', 'Enter'])

    def test_done_on_one_question_needs_no_review(self):
        opened, self.sent = terminal._open_claude_ask, []
        closed = lambda entry: None if 'Enter' in getattr(self, 'sent', ()) else opened(entry)  # Claude records it
        with patch.object(terminal, '_open_claude_ask', closed):
            self.assertEqual(self.done_from_own_row('multi_one_typed_47', 'one', 'gone'), ['Down', 'Enter'])
        with self.assertRaises(terminal.MenuChanged):  # no record of an answer: do not report success
            self.done_from_own_row('multi_one_typed_47', 'one', 'gone')

    def test_done_on_the_last_question_leaves_the_review_on_the_card(self):
        self.assertEqual(self.done_from_own_row('multi_last_typed_120', 'pets', 'multi_review_120'), ['Down', 'Enter'])

    def test_the_review_screen_shows_every_answer_and_submits(self):
        for name in ('multi_review_120', 'multi_review_47', 'multi_review_long_47', 'multi_review_note_120',
                     'multi_review_unanswered_120'):
            with self.subTest(name=name):
                menu = self.menu(name, 'pets')
                self.assertEqual([option['text'] for option in menu['options']], ['Submit answers', 'Cancel'])
                self.assertIn('Which colours?\n→ ', menu['question'])
                self.assertIn('Which pets?\n→ ', menu['question'])
        self.assertIn('and → arrow ● dot"', self.menu('multi_review_long_47', 'pets')['question'])
        revision = terminal.menu_digest(self.menu('multi_review_47', 'pets'))
        choose = lambda entry, run: terminal.menu_choose(entry, 1, 'Submit answers', run=run, sleep=lambda _: None,
                                                         revision=revision)
        self.assertEqual(self.keys(['multi_review_47'], 'pets', choose), ['Enter'])
        # Other answers than the ones the user saw: nothing is pressed.
        with self.assertRaises(terminal.MenuChanged):
            self.keys(['multi_review_120'], 'pets', choose)
        self.assertEqual(self.sent, [])

    def test_a_send_on_the_review_screen_says_to_pick_an_option(self):
        styled = (Path(__file__).with_name('fixtures') / 'claude_2.1.358_ask_free' / 'multi_review_47.ansi').read_text()
        with self.assertRaisesRegex(Exception, 'asking you to pick an option'):
            terminal._refuse_claude_question({'agent': 'claude'}, styled)

    def test_a_review_screen_needs_its_enter_hint_and_only_submit_current(self):
        styled = (Path(__file__).with_name('fixtures') / 'claude_2.1.358_ask_free' / 'multi_review_47.ansi').read_text()
        self.assertTrue(choice_state.ask_review_346(styled))
        for footer in ('esc to cancel', 'space to toggle · esc to cancel', 'ctrl+g to edit in Vim · esc to cancel'):
            changed = styled.replace('enter to select · esc to cancel', footer)
            self.assertNotEqual(changed, styled)
            self.assertIsNone(choice_state.ask_review_346(changed), footer)
        head = next(line for line in styled.split('\n') if 'Submit' in line and 'Ask' in line)
        for changed in (head.replace('Submit', '\x1b[27m\x1b[48;5;236mSubmit'), head.replace('Color', '\x1b[7mColor\x1b[27m')):
            self.assertNotEqual(changed, head)
            self.assertIsNone(choice_state.ask_review_346(styled.replace(head, changed)), changed)

    def test_a_review_screen_tether_cannot_read_gets_no_key(self):
        frame = self.frame('multi_review_47')
        for name, changed in (('scrolled', self.frame('multi_review_short_47')),
                              ('other tab', frame.replace('Pet:', 'Cow:')),
                              ('extra row', frame.replace('  \x1b[1mPet:', 'Warning\n  \x1b[1mPet:'))):
            with self.subTest(name=name):
                self.assertNotEqual(changed, frame)
                self.assertIsNone(terminal.verified_numbered_menu(self.entries['pets'], changed))
        self.assertIsNone(self.menu('multi_review_47', 'single'))  # another question is open

    def test_row_count_uses_the_real_wrap_width(self):
        self.assertEqual(terminal._answer_rows(self.ANSWER, 37), 4)  # one more than on screen, never fewer
        self.assertEqual(terminal._answer_rows(('a' * 19 + ' ') * 30, 37), 30)
        self.assertEqual(terminal._answer_rows('語' * 500, 37), 28)

    def test_an_answer_taller_than_the_pane_sends_nothing(self):
        for answer, size in (('word ' * 700, '120 40'), ('語' * 700, '47 40'), (self.ANSWER, '47 14')):
            with self.subTest(size=size):
                with self.assertRaisesRegex(ValueError, 'too long'):
                    self.choose('empty_120', 'typed_120', answer, size)
                self.assertEqual(self.sent, [])

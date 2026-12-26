"""Replay saved agent screens through the reader, chat payload and guarded POST."""
import unittest_isolated  # noqa: F401
from collections import deque
import io
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock, patch

from own_time import own_time
import server
import terminal_input as terminal


FIXTURES = Path(__file__).with_name('fixtures')
CODEX_MODEL = 'codex_0.172.0_model'
CODEX_DRAFT = 'codex_0.172.0_full_draft'
CLAUDE_DRAFT = 'claude_2.1.336_wrapped_draft'
CLAUDE_KEYS = 'claude_2.1.337_screen_keys'
AGY_STOP = 'antigravity_1.5.25_stop'
AGY_LEGACY = 'antigravity_1.5.22_working'
AGY_CAPPED = 'antigravity_1.5.30_capped'
IDLE = {'state': 'Idle', 'approval': None}


def frame(folder, name):
    return (FIXTURES / folder / (name + '.ansi')).read_text()


class Replay:
    def __init__(self, agent, screen, width=120):
        self.entry = {'id': '%47', 'agent': agent, 'thread': 'thread-1', 'writable': True,
                      'agent_version': {'claude': '2.1.337', 'codex': '0.172.0', 'antigravity': '1.5.25'}[agent]}
        self.screen = screen
        self.width = width
        self.captures = deque()
        self.commands = []
        self.keys = []
        self.after = {}

    def run(self, argv, **kwargs):
        self.commands.append(argv[1])
        if argv[1] == 'capture-pane':
            screen = self.captures.popleft() if self.captures else self.screen
            if self.entry['agent'] == 'codex':
                assert argv[-1] == 'tether-width=#{pane_width}', argv
                screen += f'tether-width={self.width}\n'
            elif self.entry['agent'] == 'antigravity':
                assert '-J' in argv, argv
        elif argv[1] == 'send-keys':
            assert server.SEND_LOCK.locked()
            self.keys.extend(argv[4:])
            self.screen = self.after.get(argv[-1], self.screen)
            screen = ''
        else:
            raise AssertionError(f'Unexpected subprocess: {argv}')
        return subprocess.CompletedProcess(argv, 0, stdout=screen)

    def draft(self):
        return terminal.input_draft(self.entry, self.run)


class InputDraftReaderTests(unittest.TestCase):
    def test_codex_review_pointer(self):
        pane = Replay('codex', frame(CODEX_MODEL, 'review_pointer_draft_120'))
        draft = pane.draft()
        self.assertTrue(draft['complete'])
        self.assertFalse(draft['command'])
        self.assertEqual(draft['rows'], [
            '[Tether review request] Review id: 3a0b6a74. Read the full text in /srv/tet1/.cache/mobile-tmux/prompt-',
            'files/2d34140621ca4f68865a1f7a63916b64.txt',
            '',
            '[Tether id 9058548ccb13b52a]',
        ])
        self.assertEqual(pane.commands, ['capture-pane'])

    def test_codex_full_drafts_keep_visual_rows_and_spaces(self):
        cases = {
            'soft': [' '.join(['Word'] * 15), 'Word Word Word Word Word END'],
            'hard': ['A' * 77, 'A' * 13 + 'END'],
            'blank': ['START  double   triple', '', '  indent END'],
        }
        for name, rows in cases.items():
            with self.subTest(name=name):
                draft = Replay('codex', frame(CODEX_DRAFT, name), 80).draft()
                self.assertTrue(draft['complete'])
                self.assertEqual(draft['rows'], rows)
        for name, width in (('scroll', 80), ('scroll-120x40', 120)):
            with self.subTest(name=name):
                self.assertFalse(Replay('codex', frame(CODEX_DRAFT, name), width).draft()['complete'])

    def test_claude_and_antigravity_draft_rows(self):
        cases = (
            ('claude', CLAUDE_DRAFT, 'soft_wrap', ['Probe four: write a 400 word essay about', 'forests.']),
            ('claude', CLAUDE_DRAFT, 'hard_newline', ['Probe four: write a 400 word essay about', 'forests.']),
            ('claude', CLAUDE_DRAFT, 'long_token', ['Fetch https://example.com/a/very/long/path/tha',
                                                   't/has/no/spaces/at/all/anywhere/in/it ok']),
            ('antigravity', AGY_STOP, 'idle_draft_w120',
             ['Do not use tools. Write a long essay of about 1500 words about the history of rivers and towns. Write it all in your',
              'reply.']),
            ('antigravity', AGY_STOP, 'idle_draft_w50',
             ['Do not use tools. Write a long essay of about', '1500 words about the history of rivers and',
              'towns. Write it all in your reply.']),
        )
        for agent, folder, name, rows in cases:
            with self.subTest(name=name):
                draft = Replay(agent, frame(folder, name)).draft()
                self.assertTrue(draft['complete'])
                self.assertEqual(draft['rows'], rows)

    def test_empty_boxes_pickers_approvals_and_ghost_text(self):
        cases = (
            ('claude', frame(CLAUDE_KEYS, 'idle')),  # faint suggestion
            ('claude', frame(CLAUDE_KEYS, 'idle').replace('Try "how does <filepath> work?"', terminal.QUEUE_HINT)),
            ('claude', frame(CLAUDE_KEYS, 'idle').replace('\x1b[2mTry "how does <filepath> work?"', '')),
            ('claude', frame(CLAUDE_KEYS, 'model-picker')),
            ('claude', frame(CLAUDE_KEYS, 'approval-edit')),
            ('codex', frame(CODEX_MODEL, 'fresh_default_120')),  # faint placeholder
            ('codex', frame(CODEX_MODEL, 'fresh_default_120').replace('Ask Codex to do anything', '')),
            ('codex', frame(CODEX_MODEL, 'effort_details_120')),
            ('codex', '› text cut off\n'),  # no footer or verified rows
            ('antigravity', frame(AGY_STOP, 'idle_start_w120')),
            ('antigravity', frame(AGY_LEGACY, 'idle_mode_placeholder')),
            ('antigravity', frame('antigravity_1.5.25_approval', 'command_120')),
            ('antigravity', frame('antigravity_1.5.25_panels', 'help_120')),
        )
        with patch.object(terminal.window_size, 'apply') as resize:
            for agent, screen in cases:
                with self.subTest(agent=agent, end=screen.rstrip()[-60:]):
                    pane = Replay(agent, screen)
                    self.assertIsNone(pane.draft())
                    self.assertEqual(pane.commands, ['capture-pane'])
        resize.assert_not_called()

    def test_hidden_text_and_command_flags(self):
        base = frame(CODEX_DRAFT, 'blank')
        for replacement in ('[Pasted text #1 +4 lines]', '[Image #3]', '[Pasted Content 1450 chars]',
                            '[Pasted text\n  #7 +2 lines]'):
            with self.subTest(replacement=replacement):
                self.assertFalse(Replay('codex', base.replace('START  double   triple', replacement), 80)
                                 .draft()['complete'])
        for prefix in ('   /model', ' !pwd', ' /'):
            with self.subTest(prefix=prefix):
                draft = Replay('codex', base.replace('START  double   triple\n\n    indent END',
                                                    '\n  ' + prefix), 80).draft()
                self.assertTrue(draft['command'])

    def test_antigravity_count_rows_are_not_draft_text(self):
        # B1040: agy 1.5.30 draws '↑ N more lines' first and '↓ N more lines' last in SGR 90 when it hides rows.
        cases = {'short': (None, None, True), 'cap_top': ('↑', None, False), 'cap_bottom': (None, '↓', False),
                 'cap_both': ('↑', '↓', False)}
        for width in (120, 50):
            for name, (top, bottom, complete) in cases.items():
                with self.subTest(name=name, width=width):
                    screen = frame(AGY_CAPPED, f'{name}_w{width}')
                    pane = Replay('antigravity', screen, width)
                    draft = pane.draft()
                    self.assertEqual(draft['complete'], complete)
                    self.assertFalse(any(terminal.AGY_COUNT_ROW.fullmatch(row) for row in draft['rows']))
                    plain = terminal.ANSI_SGR.sub('', screen).splitlines()
                    start = next(i for i in reversed(range(len(plain))) if plain[i].startswith('> '))
                    shown = [row.strip() for row in plain[start:start + len(draft['rows']) + 2]]
                    # The rows the card shows are the drawn rows between the count rows, in order.
                    self.assertEqual(draft['rows'][0], shown[1 if top else 0].removeprefix('> '))
                    self.assertIn(draft['rows'][-1], shown)
                    self.assertTrue(draft['rows'][0].startswith('alpha0') or top)
                    rows = terminal.prompt_draft(pane.entry, pane.run, read_only=True)
                    self.assertEqual(list(rows), draft['rows'])
                    self.assertTrue(any(rows))  # A capped box never reads as empty.

    def test_antigravity_capped_blank_rows_never_read_empty(self):
        for name in ('cap_top_w50', 'cap_bottom_w50', 'cap_both_w120'):
            with self.subTest(name):
                lines = frame(AGY_CAPPED, name).split('\n')
                plain = [terminal.ANSI_SGR.sub('', line) for line in lines]
                start = next(i for i in reversed(range(len(plain))) if plain[i].startswith('> '))
                end = next(i for i in range(start + 1, len(plain)) if plain[i].startswith('───'))
                for index in range(start, end):
                    if 'more lines' not in plain[index]:
                        lines[index] = ('> ' if index == start else '') + ' ' * (len(plain[index]) - 2 * (index == start))
                pane = Replay('antigravity', '\n'.join(lines), int(name.rsplit('w', 1)[1]))
                rows = terminal.prompt_draft(pane.entry, pane.run)
                # The count rows are not text, but the input still holds a draft: Send refuses and the card shows.
                self.assertFalse(any(rows))
                self.assertTrue(terminal.draft_present(rows))
                self.assertFalse(rows.complete)
                card = pane.draft()
                self.assertFalse(card['complete'])
                self.assertEqual(len(card['rows']), 20)
                self.assertFalse(any(card['rows']))

    def test_antigravity_count_row_lookalikes_stay_text(self):
        screen = frame(AGY_CAPPED, 'cap_top_w50')
        cases = {
            # Typed in the default colour in a full composer: text, but agy may hide rows, so the draft is incomplete.
            'default colour': (screen.replace('\x1b[90m↑ 9 more lines\x1b[39m', '↑ 9 more lines'), False),
            # The singular form agy does not draw today is still never read as complete.
            'singular': (screen.replace('↑ 9 more lines', '↑ 1 more line '), False),
        }
        for label, (changed, complete) in cases.items():
            with self.subTest(label):
                draft = Replay('antigravity', changed, 50).draft()
                self.assertEqual(draft['complete'], complete)
                self.assertTrue(draft['rows'][0].startswith('↑'))
        # In a composer that is not full, agy hides nothing: arrow rows anywhere are typed text.
        short = frame(AGY_CAPPED, 'short_w50')
        for label, old, new in (
                ('middle', 'mike12 november13 oscar14 papa15 alpha16', '↑ 4 more lines'.ljust(40)),
                ('last', 'golf38 hotel39', '↓ 4 more lines'),
                ('first', 'alpha0 bravo1 charlie2 delta3 echo4 foxtrot5', '↑ 4 more lines'.ljust(44))):
            with self.subTest(label):
                self.assertIn(old, short)
                draft = Replay('antigravity', short.replace(old, new), 50).draft()
                self.assertTrue(draft['complete'])
                self.assertIn(new.rstrip(), draft['rows'])


class InputDraftRouteTests(unittest.TestCase):
    def setUp(self):
        self.pane = Replay('codex', frame(CODEX_MODEL, 'review_pointer_draft_120'))
        self.empty = frame(CODEX_MODEL, 'fresh_default_120')
        self.now = 0.0
        self.enterContext(own_time(server, monotonic=lambda: self.now))
        self.enterContext(own_time(terminal, monotonic=lambda: self.now, sleep=self.advance))
        self.enterContext(patch.object(server, 'INPUT_DRAFT_SEEN', {}))
        self.enterContext(patch.object(server, 'sessions', return_value=[self.pane.entry]))
        self.enterContext(patch.object(server.subprocess, 'run', self.pane.run))
        verify = self.enterContext(patch.object(server, 'verify'))
        self.enterContext(patch.object(terminal, 'verify', verify))
        self.facts = self.enterContext(patch.object(
            terminal, '_idle_status_facts', return_value=({'~/apps/tether-b347'}, '', '', 120)))
        self.status = self.enterContext(patch.object(server, 'read_screen_status', return_value=IDLE))
        self.enterContext(patch.object(server, 'marked_snapshot', return_value={'messages': []}))
        self.audit = self.enterContext(patch.object(server.audit, 'record'))
        self.attention = self.enterContext(patch.object(server.attention.STORE, 'clear'))

    def advance(self, seconds):
        self.now += seconds

    def payload(self, config=None):
        return server.chat_payload(self.pane.entry if config is None else config)

    def request(self, token, action='send', **fields):
        handler = object.__new__(server.Handler)
        handler.path = '/mobile/api/input-draft'
        handler.command = 'POST'
        data = json.dumps({'session': self.pane.entry['id'], 'thread': self.pane.entry['thread'],
                           'action': action, 'token': token, **fields}).encode()
        handler.headers = {'Host': 'phone.test', 'Origin': 'https://phone.test',
                           'X-Codex-Mobile': '1', 'Content-Length': str(len(data))}
        handler.rfile = io.BytesIO(data)
        handler.respond = Mock()
        handler.deny = Mock(return_value=False)
        handler.do_POST()
        handler.respond.assert_called_once()
        return handler.respond.call_args.args

    def test_payload_settles_and_action_uses_same_token(self):
        self.assertNotIn('inputDraft', self.payload())
        self.assertEqual(self.pane.commands, ['capture-pane'])
        self.now = 1.99
        self.assertNotIn('inputDraft', self.payload())
        self.now = 2
        payload = self.payload()['inputDraft']
        self.assertEqual(payload, dict(self.pane.draft(), text='\n'.join(payload['rows'])))
        self.facts.assert_not_called()
        self.pane.after['Enter'] = self.empty
        self.assertEqual(self.request(payload['token']), (200, {'accepted': True}))
        self.assertEqual(self.pane.keys, ['Enter'])
        self.attention.assert_called_once_with('%47', 'thread-1')
        self.audit.assert_called_once()

    def test_payload_restarts_on_change_or_when_hidden(self):
        self.assertNotIn('inputDraft', self.payload())
        self.now = 3
        self.pane.screen = self.pane.screen.replace('Read the full text', 'Read the report')
        self.assertNotIn('inputDraft', self.payload())
        self.now = 5
        self.assertIn('inputDraft', self.payload())
        self.pane.commands.clear()
        with server.SEND_LOCK:
            self.assertNotIn('inputDraft', self.payload())
        for state in ({'state': 'Working'}, dict(IDLE, attention={'reason': 'menu'}),
                      dict(IDLE, approval={'id': 'prompt'})):
            self.status.return_value = state
            self.assertNotIn('inputDraft', self.payload())
        self.status.return_value = IDLE
        self.assertNotIn('inputDraft', self.payload(dict(self.pane.entry, writable=False)))
        self.assertEqual(self.pane.commands, [])
        self.assertNotIn('inputDraft', self.payload())

    def test_send_or_clear_rejects_changed_token_without_keys(self):
        token = self.pane.draft()['token']
        self.pane.screen = self.pane.screen.replace('Read the full text', 'Read the report')
        for action in ('send', 'clear'):
            with self.subTest(action=action):
                self.assertEqual(self.request(token, action), (409, {
                    'changed': True, 'error': "The text in Codex's input box changed. Check it and try again.",
                }))
        self.assertEqual(self.pane.keys, [])
        self.audit.assert_not_called()

    def test_send_or_clear_rejects_incomplete_and_empty_is_idempotent(self):
        self.pane.screen = frame(CODEX_DRAFT, 'scroll-120x40')
        token = self.pane.draft()['token']
        for action in ('send', 'clear'):
            code, payload = self.request(token, action)
            self.assertEqual(code, 409)
            self.assertIn('cannot read all', payload['error'])
        self.pane.screen = self.empty
        for action in ('send', 'clear'):
            self.assertEqual(self.request(token, action), (200, {'accepted': True, 'already': True}))
        self.assertEqual(self.pane.keys, [])

    def test_send_refuses_commands_working_status_and_popups(self):
        original = self.pane.screen
        phrase = '[Tether review request]'
        for command in ('/model', '!pwd'):
            self.pane.screen = original.replace(phrase, command)
            self.assertEqual(self.request(self.pane.draft()['token']), (409, {
                'error': 'Open the terminal to run a command from the input box.',
            }))
        self.pane.screen = original
        token = self.pane.draft()['token']
        self.status.return_value = {'state': 'Working'}
        self.assertEqual(self.request(token)[0], 409)
        self.status.return_value = IDLE
        # Leave the composer and the real hint intact while a new row appears in the status area.
        popup = original.replace('Approve for me', 'Press Enter to select')
        queue = original.replace('⚠ \x1b[38;5;179m6 warnings\x1b[39m · \x1b[1mf2\x1b[0m to view',
                                 '\x1b[1mtab\x1b[0m to queue message').replace(' ' * 94 + '\x1b[1mtab', '  \x1b[1mtab')
        for changed in (popup, queue):
            with self.subTest(changed=changed[-120:]):
                self.assertNotEqual(original, changed)
                self.pane.captures.extend([original, changed])
                self.assertEqual(self.request(token)[0], 409)
        self.assertEqual(self.pane.keys, [])

    def test_send_refuses_a_changed_final_frame(self):
        token = self.pane.draft()['token']
        self.pane.captures.extend([self.pane.screen, self.pane.screen.replace('Read the full text', 'Read the report')])
        code, payload = self.request(token)
        self.assertEqual(code, 409)
        self.assertTrue(payload['changed'])
        self.assertEqual(self.pane.keys, [])

    def test_send_uses_one_enter_when_unchanged_changed_or_unreadable_afterward(self):
        original = self.pane.screen
        token = self.pane.draft()['token']
        for after, error, same in (
                (original, 'Codex did not take Enter. Check the terminal.', True),
                (original.replace('Read the full text', 'Read the report'),
                 'Could not confirm delivery. Check the terminal before retrying.', False),
                ('redrawing\n', 'Could not confirm delivery. Check the terminal before retrying.', False)):
            with self.subTest(same=same, error=error):
                self.pane.screen = original
                self.pane.after['Enter'] = after
                self.pane.keys.clear()
                code = {} if same else {'code': 'delivery-unconfirmed'}  # Enter was pressed; the result is unknown.
                self.assertEqual(self.request(token), (503, {'error': error, 'draft': same, **code}))
                self.assertEqual(self.pane.keys, ['Enter'])
        self.audit.assert_not_called()
        self.attention.assert_not_called()

    def test_clear_rechecks_then_uses_the_existing_key_loop(self):
        original = self.pane.screen
        token = self.pane.draft()['token']
        self.pane.captures.extend([original, original.replace('Read the full text', 'Read the report')])
        self.assertEqual(self.request(token, 'clear')[0], 409)
        self.assertEqual(self.pane.keys, [])
        self.pane.after['C-u'] = original.replace('  [Tether id 9058548ccb13b52a]\n', '')
        self.pane.after['BSpace'] = self.empty
        self.assertEqual(self.request(token, 'clear'), (200, {'accepted': True}))
        self.assertEqual(self.pane.keys, ['C-e', 'C-u', 'BSpace'])
        self.audit.assert_called_once()

    def test_stale_conversation_and_hold_epoch_refuse_before_capture(self):
        token = self.pane.draft()['token']
        self.pane.commands.clear()
        self.assertEqual(self.request(token, thread='changed'), (409, {'error': server.SEND_CONVERSATION_CHANGED}))
        self.pane.entry.update(agent='claude', agent_version='2.1.337')
        with patch.object(server.ask_bridge, 'enabled', return_value=True):
            self.assertEqual(self.request(token, holdEpoch='stale')[0], 409)
        self.assertEqual(self.pane.commands, [])

    def test_antigravity_is_terminal_only_and_sends_no_key(self):
        # Antigravity Send and Clear have no live check yet: the card offers Open terminal only.
        self.pane.entry.update(agent='antigravity', agent_version='1.5.25')
        self.pane.screen = frame(AGY_STOP, 'idle_draft_w50')
        draft = self.pane.draft()
        self.assertFalse(draft['keys'])
        for action in ('send', 'clear'):
            status, body = self.request(draft['token'], action=action)
            self.assertEqual(status, 409)
            self.assertIn('Open the terminal', body['error'])
        self.assertEqual(self.pane.keys, [])

    def test_unreadable_screen_is_never_already_empty(self):
        # A picker or a redraw hides the box: the action must refuse, not report an empty box.
        token = self.pane.draft()['token']
        self.pane.screen = frame(CODEX_MODEL, 'effort_details_120')
        for action in ('send', 'clear'):
            with self.subTest(action=action):
                status, body = self.request(token, action=action)
                self.assertEqual(status, 409)
                self.assertNotIn('already', body)
        self.assertEqual(self.pane.keys, [])

    def test_codex_usage_notice_above_the_composer_still_sends(self):
        # Live capture 2026-12-07 (B1172): "⚠ weekly limit: 25% left · /status" sits right-aligned over the draft.
        self.pane.screen = frame(CODEX_MODEL, 'limit_notice_draft_120')
        self.facts.return_value = ({'~/apps/tether-b1172'}, '', '', 120)
        draft = self.pane.draft()
        self.assertEqual(draft['rows'][-1], '[Tether id 1172deadbeef0001]')
        self.assertTrue(draft['complete'])
        self.pane.after['Enter'] = self.empty
        self.assertEqual(self.request(draft['token']), (200, {'accepted': True}))
        self.assertEqual(self.pane.keys, ['Enter'])

    def test_codex_unknown_row_above_the_composer_refuses(self):
        screen = frame(CODEX_MODEL, 'limit_notice_draft_120').replace('weekly limit: 25% left', 'weekly limit: soon    ')
        self.pane.screen = screen
        self.facts.return_value = ({'~/apps/tether-b1172'}, '', '', 120)
        status, body = self.request(self.pane.draft()['token'])
        self.assertEqual(status, 409)
        self.assertEqual(self.pane.keys, [])

    def test_claude_key_hint_above_the_composer_still_sends(self):
        # Live capture 2026-12-07 (B1172): "ctrl+g to edit in Vim" shows over the box after a paste.
        self.pane.entry.update(agent='claude', agent_version='2.1.337')
        self.pane.screen = frame('claude_2.1.337_input_draft', 'vim_hint')
        self.facts.return_value = ({'~/apps/tether-b1172'}, 'tether-b1172', 'b1172-terminal-draft', 0)
        self.status.return_value = dict(IDLE, holdEpoch=None)
        draft = self.pane.draft()
        self.assertEqual(draft['rows'], ['B1172 live send check. Reply with the single word received.', '', 'Do not run tools.'])
        # After Enter the box is empty: drop the draft rows from the same frame.
        self.pane.after['Enter'] = (self.pane.screen.replace('B1172 live send check. Reply with the single word received.', '')
                                    .replace('  Do not run tools.', ''))
        self.assertEqual(self.request(draft['token']), (200, {'accepted': True}))
        self.assertEqual(self.pane.keys, ['Enter'])

    def test_codex_narrow_usage_notice_without_status_tail_still_sends(self):
        # Live capture 2026-12-07 (B1172), 60 columns: the notice drops "· /status".
        self.pane.screen = frame(CODEX_MODEL, 'limit_notice_draft_60')
        self.pane.width = 60
        self.facts.return_value = ({'~/apps/tether-b1172'}, '', '', 60)
        draft = self.pane.draft()
        self.assertEqual(draft['rows'][-1], '[Tether id 1172feedface0002]')
        self.pane.after['Enter'] = self.empty
        self.assertEqual(self.request(draft['token']), (200, {'accepted': True}))
        self.assertEqual(self.pane.keys, ['Enter'])

    def test_agent_input_draft_send_does_not_clear_needs_you_and_marks_review_cap(self):
        # B1405: an agent calling /mobile/api/input-draft send must not clear Needs you or reset a live review cap.
        draft = self.pane.draft()
        self.pane.after['Enter'] = self.empty
        data = json.dumps({'session': self.pane.entry['id'], 'thread': self.pane.entry['thread'],
                           'action': 'send', 'token': draft['token']}).encode()
        handler = object.__new__(server.Handler)
        handler.path = '/mobile/api/input-draft'
        handler.command = 'POST'
        handler.client_address = ('127.0.0.1', 50123)
        handler.connection = Mock()
        handler.headers = {'Host': 'phone.test', 'Origin': 'https://phone.test',
                           'X-Codex-Mobile': '1', 'X-Tether-Client': 'agent-cli',
                           'Content-Length': str(len(data))}
        handler.rfile = io.BytesIO(data)
        handler.respond = Mock()
        handler.deny = Mock(return_value=False)
        with patch.object(server.review_links, 'agent_delivery') as mark_review, \
                patch.object(server.attention.STORE, 'agent_delivery') as mark_attention:
            mark_review.return_value.__enter__ = Mock()
            mark_review.return_value.__exit__ = Mock(return_value=False)
            mark_attention.return_value.__enter__ = Mock()
            mark_attention.return_value.__exit__ = Mock(return_value=False)
            handler.do_POST()
        self.assertEqual(handler.respond.call_args.args, (200, {'accepted': True}))
        self.attention.assert_not_called()
        mark_review.assert_called_once()
        mark_attention.assert_called_once()

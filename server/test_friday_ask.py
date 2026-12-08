"""One helper, verified rebinding, read-only commands and Friday-only routes."""
import unittest_isolated  # noqa: F401
from contextlib import nullcontext
from io import BytesIO, StringIO
import json
import os
import shlex
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import threading
import unittest
import uuid
from unittest.mock import Mock, patch
from urllib.parse import urlencode

import friday_ask as ask
import friday_ask_read as read
import friday_drafts as drafts
import friday_notes as notes
import friday_think
import paths
import restart_tab
import server
import terminal_input
import worktree_release
import worktree_release_cli
from test_friday_drafts import NOW, TARGET, THREAD, agent

PANE = '%12'
STAMP = ['900:1000', PANE, '$3', '112']
CALL = 'a012'
NEW_CALL = 'b345'
QUESTION = 'Which tab is reviewing B1192?'
REPLY = 'A longer answer.\n\n```tether-speak\nBackend Review approved it.\n```'
SHORT = 'Backend Review approved it.'


class AskTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.folder = self.root / 'notes'
        self.workspace = self.root / 'friday-ask'
        self.trust = self.root / 'claude.json'
        self.file = self.folder / 'ask.json'
        self.enterContext(patch.dict(os.environ, {'TETHER_FRIDAY_NOTES': str(self.folder),
                                                'TETHER_FRIDAY_ASK': str(self.workspace)}))
        self.enterContext(patch.object(paths, 'CLAUDE_JSON', self.trust))
        self.trust.write_text(json.dumps({'projects': {str(self.workspace): {'hasTrustDialogAccepted': True}}}))
        self.enterContext(patch.object(drafts.helper_close.groups, 'closing', return_value=nullcontext()))
        self.enterContext(patch.object(drafts.helper_close.auto_resume, 'forget_pane'))
        self.enterContext(patch.object(drafts.helper_close, 'release_reviews'))
        self.enterContext(patch.object(drafts.uuid, 'uuid4', return_value=THREAD))
        self.enterContext(patch.object(terminal_input, 'idle_shell_prompt', return_value='$'))
        self.enterContext(patch.object(terminal_input, 'capture', return_value=''))
        self.launch = self.enterContext(patch.object(terminal_input, 'start_agent', side_effect=self.launch_agent))
        self.panes, self.jobs, self.kills = {}, [], []
        self.stamp = STAMP.copy()
        self.elapsed = 0
        self.answer = Mock(return_value=REPLY)
        self.reader = Mock(return_value=self.answer)
        self.send = Mock(side_effect=self.deliver)
        self.rebind = True
        self.run = Mock(side_effect=self.tmux)
        self.runtime = drafts.Runtime(
            entries=lambda: list(self.panes.values()), folder=lambda row: row['cwd'],
            status=Mock(return_value={'state': 'Idle'}), send=self.send, reply_reader=self.reader,
            lock=threading.Lock(), invalidate=Mock(), run=self.run, clock=lambda: NOW + self.elapsed,
            monotonic=lambda: self.elapsed, wait=self.advance, spawn=self.jobs.append)
        self.enterContext(patch.object(server, 'friday_draft_runtime', return_value=self.runtime))
        self.enterContext(patch.object(server.command_history, 'friday_token', return_value='test-friday'))

    def advance(self, seconds):
        self.elapsed += seconds

    def tmux(self, argv, **kwargs):
        action, *args = argv[1:]
        if action == 'new-session':
            self.panes[PANE] = agent(PANE, '', 'shell', kind='shell', cwd=args[args.index('-c') + 1])
            output = PANE + '\n'
        elif action == 'set-option':
            self.assertEqual(args[args.index('@tether_role') + 1], 'friday-ask')
            self.panes[PANE].update(friday_ask=True, pane_name=ask.NAME)
            output = ''
        elif action == 'display-message' and args[-1] == drafts.helper_close.CLOSE_FORMAT:
            if PANE not in self.panes:
                return subprocess.CompletedProcess(argv, 1, '', '')
            output = '\t'.join(self.stamp) + '\n'
        elif action == 'kill-pane':
            self.kills.append(args[-1])
            del self.panes[args[-1]]
            output = ''
        else:
            self.fail(f'Unexpected tmux call {argv}')
        return subprocess.CompletedProcess(argv, 0, output, '')

    def launch_agent(self, entry, kind, run, *, arguments):
        self.assertEqual((kind, run, arguments), ('claude', self.run, (*ask.ASK_ARGS, '--session-id', THREAD)))
        self.panes[PANE] = dict(entry, agent=kind, thread=THREAD, registry_proc_start='registry-start')

    def deliver(self, entry, message):
        if self.rebind and message == '/clear':
            self.panes[PANE] = dict(entry, thread=TARGET)

    def request(self, question=QUESTION, call=CALL):
        return ask.ask(question, call, runtime=self.runtime)

    def reply(self, question=QUESTION, call=CALL):
        ident = self.request(question, call)['id']
        self.jobs.pop(0)()
        return self.status(ident)

    def status(self, ident):
        return ask.status(ident, runtime=self.runtime)

    def sent(self):
        return [(args[0]['thread'], args[1]) for args, _ in self.send.call_args_list]

    def test_launch_then_reuse_and_clear_once_for_new_call(self):
        self.assertEqual(self.request('  ' + QUESTION + '  '), {'id': 'A1', 'state': 'asking'})
        self.assertEqual(self.status('A1')['state'], 'asking')
        self.jobs.pop(0)()
        self.assertEqual(self.status('A1'), {'id': 'A1', 'state': 'answered', 'short': SHORT, 'error': None})
        self.assertEqual(self.reply('Did it approve?')['state'], 'answered')
        self.assertEqual(self.reply('What deployed this morning?', NEW_CALL)['state'], 'answered')
        self.assertEqual(self.reply('Which commit?', NEW_CALL)['state'], 'answered')
        self.assertEqual(self.sent(), [(THREAD, QUESTION), (THREAD, 'Did it approve?'), (THREAD, '/clear'),
                                       (TARGET, 'What deployed this morning?'), (TARGET, 'Which commit?')])
        self.launch.assert_called_once()
        self.assertEqual(self.reader.call_args.args[0]['thread'], TARGET)
        helper = json.loads(self.file.read_text())['helper']
        self.assertEqual((helper['pid'], helper['proc_start'], helper['call'], helper['used']),
                         (901, 'registry-start', NEW_CALL, True))
        self.assertEqual(self.kills, [])

    def test_clear_timeout_sends_no_question_and_keeps_old_call(self):
        self.reply()
        self.rebind = False
        result = self.reply('Another call', NEW_CALL)
        self.assertEqual((result['state'], result['error']), ('failed', ask.CLEAR_FAILED))
        self.assertEqual(self.sent(), [(THREAD, QUESTION), (THREAD, '/clear')])
        self.assertEqual(self.elapsed, ask.CLEAR_WAIT)
        self.assertEqual(json.loads(self.file.read_text())['helper']['call'], CALL)

    def test_clear_accepts_uncertain_send_only_with_live_new_thread(self):
        self.reply()

        def clear(entry, message):
            self.deliver(entry, message)
            if message == '/clear':
                raise terminal_input.DeliveryUncertain()

        self.send.side_effect = clear
        self.assertEqual(self.reply('Next call', NEW_CALL)['state'], 'answered')
        self.assertEqual(self.sent()[-2:], [(THREAD, '/clear'), (TARGET, 'Next call')])

    def test_clear_checks_identity_again_while_waiting(self):
        self.reply()

        def replace(entry, message):
            self.assertEqual(message, '/clear')
            self.panes[PANE] = dict(entry, thread=TARGET, registry_proc_start='other')

        self.send.side_effect = replace
        self.assertEqual(self.reply('Next call', NEW_CALL)['error'], ask.GONE)
        self.assertEqual(self.sent(), [(THREAD, QUESTION), (THREAD, '/clear')])
        self.assertEqual(self.kills, [])

    def test_replaced_pane_is_not_adopted_or_closed(self):
        self.reply()
        saved = self.file.read_bytes()
        original = self.panes[PANE]
        for replacement in ({'owner_pid': 902}, {'registry_proc_start': 'new-start'}, {'friday_ask': False}, {}):
            with self.subTest(replacement=replacement):
                self.file.write_bytes(saved)
                self.stamp = STAMP.copy() if replacement else ['other', *STAMP[1:]]
                self.panes[PANE] = dict(original, **replacement)
                with patch.object(ask, '_launch_folder', side_effect=notes.NotesError('Workspace not trusted.')):
                    with self.assertRaisesRegex(notes.NotesError, 'Workspace not trusted'):
                        self.request(call=NEW_CALL)
                self.assertEqual(self.sent(), [(THREAD, QUESTION)])
                self.assertEqual(self.kills, [])

    def test_busy_refuses_both_followup_and_new_call_without_sending(self):
        self.reply()
        for call in (CALL, NEW_CALL):
            self.runtime.status.return_value = {'state': 'Working'}
            self.assertEqual(self.reply('Another question', call)['error'], ask.BUSY)
        self.assertEqual(self.sent(), [(THREAD, QUESTION)])

    def test_pending_and_stale(self):
        first = self.request()['id']
        with self.assertRaisesRegex(notes.NotesError, ask.PENDING) as error:
            self.request(call=NEW_CALL)
        self.assertEqual(error.exception.status, 409)
        self.advance(ask.STALE + 1)
        self.assertEqual(self.status(first)['error'], ask.STOPPED)
        self.assertEqual(self.request('A fresh question')['id'], 'A2')
        self.jobs.pop(0)()
        self.send.assert_not_called()
        self.jobs.pop(0)()
        self.assertEqual(self.sent(), [(THREAD, 'A fresh question')])

    def test_control_characters_and_command_prefixes_refuse(self):
        for text in ('/clear', '  !help', ' #tag', '@file', '& look', 'look\x1bhere', 'a\x85b',
                     '\ufeff/clear', 'a\nb', '', ' ', 'x' * 1001):
            with self.subTest(text=text), self.assertRaisesRegex(notes.NotesError, ask.PLAIN_QUESTION):
                self.request(text)
        for call in ('', 'non-hex', None):
            with self.subTest(call=call), self.assertRaisesRegex(notes.NotesError, 'Use a Friday call id'):
                self.request(call=call)
        self.assertFalse(self.jobs)

    def test_no_reply_and_no_exception_body_in_logs(self):
        self.answer.return_value = None
        result = self.reply()
        self.assertEqual((result['state'], result['error'], self.elapsed), ('failed', ask.NO_REPLY, ask.REPLY_WAIT))
        self.send.side_effect = RuntimeError(QUESTION)
        with self.assertLogs(level='WARNING') as logs:
            result = self.reply()
        self.assertEqual(result['error'], 'The question did not reach Claude.')
        self.assertNotIn(QUESTION, ' '.join(logs.output))

    def test_reply_and_retention_caps(self):
        self.answer.return_value = 'X' * 60000 + '\n```tether-speak\n' + 'word ' * 50 + '\n```'
        for number in range(1, 22):
            result = self.reply()
            self.assertEqual((result['id'], len(result['short'].split())), (f'A{number}', 40))
        data = json.loads(self.file.read_text())
        self.assertEqual(len(data['questions']), 20)
        self.assertEqual(data['questions'][0]['id'], 'A2')
        self.assertEqual(len(data['questions'][-1]['reply']), 60000)

    def test_untrusted_workspace_and_corrupt_store(self):
        self.trust.unlink()
        with self.assertRaisesRegex(notes.NotesError, 'Claude does not trust'):
            self.request()
        self.run.assert_not_called()
        for corrupt in ('not JSON', '{"version": 1, "next": 1, "helper": {}, "questions": []}'):
            self.file.write_text(corrupt)
            with self.assertRaisesRegex(notes.NotesError, ask.STORE_ERROR) as error:
                self.status('A1')
            self.assertEqual(error.exception.status, 503)
            self.assertEqual(self.file.read_text(), corrupt)

    def http(self, method, path, data=None, headers=None, peer='127.0.0.1'):
        handler = object.__new__(server.Handler)
        handler.client_address = (peer, 1)
        handler.log_request = Mock()
        body = b'' if data is None else json.dumps(data).encode()
        lines = [f'{method} {path} HTTP/1.1', 'Host: 127.0.0.1', f'Content-Length: {len(body)}']
        lines.extend(f'{key}: {value}' for key, value in (headers or {}).items())
        handler.rfile = BytesIO('\r\n'.join(lines + ['', '']).encode() + body)
        handler.wfile = BytesIO()
        handler.handle_one_request()
        head, payload = handler.wfile.getvalue().split(b'\r\n\r\n', 1)
        return int(head.split()[1]), json.loads(payload)

    def test_http_auth_blocks_browser_and_round_trips_status(self):
        post = dict(question=QUESTION, call=CALL)
        secret = {server.command_history.FRIDAY_HEADER: 'test-friday'}
        for method, path, body in (('POST', ask.ASK_PATH, post), ('GET', ask.STATUS_PATH + '?id=A1', None)):
            for headers, peer in (({}, '127.0.0.1'), (secret, '192.0.2.1'),
                                  ({**secret, 'Cookie': 'browser=1'}, '127.0.0.1'),
                                  ({**secret, 'Origin': 'http://127.0.0.1'}, '127.0.0.1')):
                self.assertEqual(self.http(method, path, body, headers, peer)[0], 403)
        self.assertEqual(self.http('POST', ask.ASK_PATH, post, secret), (200, {'id': 'A1', 'state': 'asking'}))
        self.assertEqual(self.http('POST', ask.ASK_PATH, post, secret), (409, {'error': ask.PENDING}))
        self.jobs.pop(0)()
        self.assertEqual(self.http('GET', ask.STATUS_PATH + '?id=A1', headers=secret),
                         (200, {'id': 'A1', 'state': 'answered', 'short': SHORT, 'error': None}))

    def test_send_to_chat_and_group_close_refuse_the_helper_target(self):
        self.reply()
        self.send.reset_mock()
        secret = {server.command_history.FRIDAY_HEADER: 'test-friday'}
        target = notes.FRIDAY_TARGET + '?' + urlencode({'chat': 'The Friday Ask tab'})
        self.assertEqual(self.http('GET', target, headers=secret), (409, {'error': ask.RESERVED}))
        by_pane = target + '&' + urlencode({'close': '1', 'pane': PANE, 'thread': THREAD})
        self.assertEqual(self.http('GET', by_pane, headers=secret)[1]['refusal'], ask.RESERVED)
        self.send.assert_not_called()

    def test_discovered_role_protects_restart_resume_sleep_and_ask_owner(self):
        listing = "%12\t$3\tFriday chats\t0.0\t112\t/srv/user\t\tFriday Ask\t\t\t\t\tfriday-ask\t0\n"
        tmux = Mock(return_value=subprocess.CompletedProcess([], 0, listing, ''))
        with patch.object(drafts.agents.procinfo, 'table', return_value={112: (1, 'claude')}), \
                patch.object(drafts.agents, 'process_start', return_value='start'), \
                patch.object(drafts.agents, 'claude_registries', return_value=[
                    dict(pid=112, procStart='registry-start', sessionId=THREAD,
                         cwd='/srv/user', registry='/registry', tmux='fake.%12')]):
            row, = drafts.agents.discover({}, tmux, repair_zoom=False)
        self.assertTrue(row['friday_ask'])
        self.assertEqual(row['registry_proc_start'], 'registry-start')
        self.assertFalse(server.auto_resume._eligible(row))
        self.assertFalse(server.blocking_ask_owners()(row))
        options = server.helper_tabs.PaneOptions(None, role='friday-ask')
        with patch.object(server.helper_tabs, 'read_panes', return_value={PANE: options}):
            self.assertEqual(list(server.sleep_tabs._role_blockers(row, self.run)), ['friday_ask'])
        with self.assertRaisesRegex(restart_tab.Refused, 'Friday Ask helper cannot restart'):
            restart_tab.restart(dict(pane=PANE, thread=THREAD, session='Friday chats', project=''),
                                sessions=lambda: [row], forget_sessions=Mock(), run=self.run)
        self.run.assert_not_called()


class LaunchBudgetTests(unittest.TestCase):
    def test_friday_launch_commands_fit_a_new_80_by_24_pane(self):
        # start_agent confirms the typed command from the visible screen. A new Friday chats session is
        # 80x24, so a command that wraps past the top cannot be confirmed and the helper never starts.
        for name, arguments in (('ask', ask.ASK_ARGS), ('think', friday_think.THINK_ARGS)):
            command = 'claude ' + shlex.join((*arguments, '--session-id', str(uuid.uuid4())))
            with self.subTest(name=name):
                self.assertLessEqual(len(command) + 200, 80 * 23)  # 200: room for the shell prompt

    def test_guard_help_lists_every_prefix(self):
        text = read.usage()
        for prefix in read.PREFIXES:
            self.assertIn(' '.join(prefix), text)
        self.assertIn('--help', ask.ASK_RULES)


class ReadToolsTests(unittest.TestCase):
    def test_safe_prefixes_and_options(self):
        def answer(command, **kwargs):
            output = b'true\n' if 'rev-parse' in command else b''
            return subprocess.CompletedProcess(command, 0, output, b'')

        run = Mock(side_effect=answer)
        for args in (['git', '-C', '/some repo', 'log', '-5', '--oneline'],
                     ['git', 'diff', '--', 'server/file.py'],
                     ['tmux', 'list-panes', '-a', '-F', '#{pane_id} #{pane_current_path}'],
                     ['tmux', 'capture-pane', '-p', '-t', '%42', '-S', '-50'],
                     ['systemctl', '--user', 'status', 'service.service'], ['journalctl', '-u', 'service', '-n', '10'],
                     ['agent_tab_cli.py', 'name', '--pane', '%12'], ['worktree_release_cli.py', 'show', '--json']):
            with self.subTest(args=args):
                self.assertEqual(read.execute(args, run), 0)
        self.assertIn(str(read.SERVER / 'worktree_release_cli.py'), run.call_args.args[0])

    def test_write_subcommands_and_options_fail_closed(self):
        run = Mock()
        for args in (['git', 'log', '--output=report'], ['git', 'diff', '--ext-diff'],
                     ['git', '-C', '/project', 'show', '--textconv'], ['git', 'status', '--porcelain', '--renames=bad'],
                     ['tmux', 'list-panes', '-F', '#(write)'], ['tmux', 'list-sessions', ';', 'kill-server'],
                     ['tmux', 'capture-pane', '-p', '-b', 'buffer'], ['tmux', 'display-message', '-p', '-I'],
                     ['journalctl', '--vacuum-size=1M'], ['systemctl', 'status', '--force'],
                     ['agent_audit_cli.py', 'delete'], ['agent_tab_cli.py', 'start'],
                     ['agent_backlog_cli.py', 'add'], ['worktree_release_cli.py', 'report', '--json']):
            with self.subTest(args=args), self.assertRaises(read.Refused):
                read.execute(args, run)
        run.assert_not_called()

    def test_git_paths_outside_the_work_tree_fail_closed(self):
        run = Mock()
        for args in (['git', 'diff', '/srv/user/.ssh/id_ed25519', '/dev/null'],
                     ['git', '-C', '/repo', 'diff', 'id_ed25519', '/dev/null'],
                     ['git', 'diff', '--', '../../.aws/credentials', 'file'], ['git', 'diff', '~/.netrc', 'file'],
                     ['git', 'show', 'HEAD:../secret'], ['git', 'log', '--', '/etc/passwd']):
            with self.subTest(args=args), self.assertRaises(read.Refused):
                read.execute(args, run)
        run.assert_not_called()

    def test_git_outside_a_work_tree_runs_only_the_check(self):
        for code, output in ((128, b''), (0, b'false\n')):
            run = Mock(return_value=subprocess.CompletedProcess([], code, output, b''))
            with self.subTest(code=code), self.assertRaises(read.Refused):
                read.execute(['git', '-C', '/srv/user/.ssh', 'diff', 'id_ed25519', 'other'], run)
            command, = run.call_args.args
            self.assertEqual(run.call_count, 1)
            self.assertEqual(command[-2:], ['rev-parse', '--is-inside-work-tree'])

    def test_saved_report_command_does_not_rescan_or_write(self):
        saved = {'version': worktree_release.VERSION}
        with patch.object(worktree_release, '_load', return_value=saved), \
                patch.object(worktree_release, 'write_report') as writer, patch('sys.stdout', new=StringIO()) as out:
            self.assertEqual(worktree_release_cli.main(['show', '--json']), 0)
            self.assertEqual(json.loads(out.getvalue()), saved)
        writer.assert_not_called()

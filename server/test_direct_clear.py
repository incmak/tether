"""/clear in a direct Claude tab starts a fresh chat that knows the old one (B2011)."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
import os
from pathlib import Path
import shlex
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import agy_acp
import audit
import claude_acp
import cleared_chats
import paths
import restart_tab
import server
import test_agy_acp_host as hosts

OLD = '12345678-1234-1234-1234-123456789abc'
NEW = '22345678-1234-1234-1234-123456789abc'
OPTIONS = [{'id': 'model', 'currentValue': 'opus'}, {'id': 'effort', 'category': 'thought_level', 'currentValue': 'high'},
           {'id': 'mode', 'currentValue': 'plan'}]
CHAT = [{'role': 'user', 'text': 'Fix the login redirect on the billing page'}, {'role': 'assistant', 'text': 'Found it in auth.ts.'},
        {'role': 'assistant', 'kind': 'action', 'text': 'Ran a tool'}, {'role': 'user', 'text': '/model'},
        {'role': 'user', 'source': 'tether', 'prompt': 'watch', 'text': 'Watch W1 fired'},
        {'role': 'assistant', 'text': 'Step 2 of 3 is done. Checkpoint: notes/login.md'}, {'role': 'user', 'text': 'add a test too'}]


class BriefTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(paths, 'CACHE', Path(self.enterContext(TemporaryDirectory()))))

    def test_it_has_the_goal_the_last_messages_and_the_transcript_and_no_noise(self):
        text = cleared_chats.brief(CHAT, '/chats/old.jsonl')['text']
        for part in ('Fix the login redirect', 'Checkpoint: notes/login.md', 'User: add a test too', '/chats/old.jsonl'):
            self.assertIn(part, text)
        for part in ('/model', 'Watch W1', 'Ran a tool'):
            self.assertNotIn(part, text)

    def test_a_chat_that_began_with_go_keeps_the_goal_before_it(self):
        first = cleared_chats.brief(CHAT, '/chats/one.jsonl')
        second = cleared_chats.brief([{'role': 'user', 'text': 'go'}, {'role': 'assistant', 'text': 'Step 3 done.'}],
                                     '/chats/two.jsonl', first)
        self.assertEqual(second['goal'], CHAT[0]['text'])
        self.assertIn('/chats/one.jsonl', second['text'])
        other = cleared_chats.brief([{'role': 'user', 'text': 'Write the release notes now'}], '/chats/two.jsonl', first)
        self.assertEqual(other['goal'], 'Write the release notes now')

    def test_a_long_chat_stays_within_the_limit_and_keeps_the_end(self):
        long = [{'role': role, 'text': f'{at} ' + 'x' * 9000} for at in range(50) for role in ('user', 'assistant')]
        long[-1]['text'] += ' next: deploy'
        text = cleared_chats.brief(long, '/chats/old.jsonl')['text']
        self.assertLess(len(text), cleared_chats.TOTAL + 200)
        self.assertIn('next: deploy', text)

    def test_the_file_is_private_and_found_by_the_new_chat(self):
        file = cleared_chats.save(cleared_chats.brief(CHAT, '/chats/old.jsonl'))
        self.assertEqual((file.stat().st_mode & 0o777, file.parent.stat().st_mode & 0o777), (0o600, 0o700))
        self.assertIsNone(cleared_chats.path(NEW))
        cleared_chats.bind(file, NEW)
        self.assertIn('login', cleared_chats.load(cleared_chats.path(NEW))['text'])
        again = shlex.split(agy_acp.host_command('/tmp', pane='%1', resume=NEW, agent='claude'))
        self.assertEqual(again[again.index('--context') + 1], str(cleared_chats.path(NEW)))
        self.assertNotIn('--context', agy_acp.host_command('/tmp', pane='%1', resume=OLD, agent='claude'))
        self.assertIsNone(cleared_chats.path('../x'))


class HostTests(unittest.TestCase):
    def opened(self, context):
        host = hosts.make_host(resume=None)
        host.agent, host.context = 'claude', context
        host.replies['session/new'] = {'result': {'sessionId': NEW}}
        calls = []
        real = host._call
        host._call = lambda method, params, limit: calls.append(params) or real(method, params, limit)
        with patch.object(claude_acp, 'session_meta', return_value={'claudeCode': {}}):
            host._open_session()
        return calls[0]['_meta']

    def test_the_brief_joins_the_system_prompt(self):
        with TemporaryDirectory() as folder:
            file = Path(folder) / 'a.json'
            file.write_text(json.dumps({'text': 'the earlier work'}))
            self.assertEqual(self.opened(str(file))['systemPrompt'], {'append': 'the earlier work'})
            file.write_text('{')
            self.assertNotIn('systemPrompt', self.opened(str(file)))
        self.assertNotIn('systemPrompt', self.opened(None))

    def test_the_host_keeps_the_brief_under_the_new_chats_id(self):
        with TemporaryDirectory() as folder, patch.object(paths, 'CACHE', Path(folder)):
            file = cleared_chats.save(cleared_chats.brief(CHAT, '/chats/old.jsonl'))
            self.opened(str(file))
            self.assertFalse(file.exists())
            self.assertIn('login', cleared_chats.load(cleared_chats.path(NEW))['text'])

    def test_a_restart_is_one_line_and_other_refusals_are_all_logged(self):
        host = hosts.make_host()
        host.say = Mock()
        for reason in ('0 listeners on port 7683, not 1',) * 3 + ('2 listeners on port 7683, not 1',) * 2:
            sock = Mock()
            host._refuse(sock, reason)
            self.assertIn(b'refused', sock.send.call_args.args[0])
        self.assertEqual([call.args[0] for call in host.say.call_args_list],
                         ['Tether is restarting, reconnecting',
                          *['refused a socket connection: 2 listeners on port 7683, not 1'] * 2])


class ClearTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        transcript = folder / 'old.jsonl'
        transcript.write_text('{}\n')
        self.entry = {'id': '%7', 'agent': 'claude', 'agent_channel': 'acp', 'acp_instance': 'i', 'thread': OLD,
                      'transcript': str(transcript), 'owner_pid': os.getpid(), 'label': 'work'}
        self.opens = [NEW]  # the chat that each started host opens; None: it does not start
        self.commands = []
        self.current = None
        session = Mock(socket_path='/s')
        session.snapshot.side_effect = lambda **_: {'session_id': self.current, 'config_options': OPTIONS}
        self.idle, self.rebind, self.close, self.gone = Mock(), Mock(), Mock(), Mock(return_value=True)
        for target, name, value in (
                (paths, 'CACHE', folder), (restart_tab, '_require_idle', self.idle), (restart_tab, '_close_idle', self.close),
                (restart_tab, 'default_shell', Mock(return_value='/bin/sh')), (restart_tab, '_host_gone', self.gone),
                (restart_tab, 'respawn_resume', self.respawn), (restart_tab, '_started', lambda *a, ready, **k: ready()),
                (restart_tab, '_folder', Mock(return_value=str(folder))), (restart_tab.helper_tabs, 'rebind', self.rebind),
                (restart_tab.audit, 'record', Mock()), (agy_acp, 'require_trusted', Mock()),
                (agy_acp, 'pane_tree_pids', Mock(return_value={1})), (agy_acp, 'record_project_revision', Mock()),
                (agy_acp.POOL, 'connect', Mock(return_value=session))):
            self.enterContext(patch.object(target, name, value))

    def respawn(self, run, pane, folder, shell, thread, command, sleep):
        command = shlex.split(command)
        self.commands.append(command)
        self.current = self.opens.pop(0)
        if self.current == NEW:  # the host does this when the chat opens
            cleared_chats.bind(Path(command[command.index('--context') + 1]), NEW)
        return True

    def clear(self):
        return restart_tab.clear(self.entry, lambda: CHAT, run=Mock(return_value=subprocess.CompletedProcess([], 0, '', '')))

    def files(self):
        return sorted(item.name for item in cleared_chats.folder().glob('*'))

    def test_a_fresh_chat_opens_with_the_brief_the_model_and_the_mode(self):
        self.assertEqual(self.clear(), NEW)
        command, = self.commands
        self.assertNotIn('--resume', command)
        self.assertIn('--context', command)
        self.assertLessEqual({'model=opus', 'effort=high', 'mode=plan'}, set(command))
        self.assertEqual(self.files(), [f'{NEW}.json'])
        self.assertEqual(self.rebind.call_args.args[:3], ('%7', OLD, NEW))

    def test_a_busy_or_empty_tab_changes_nothing(self):
        self.idle.side_effect = restart_tab.Refused(409, 'Wait until the agent finishes its turn.')
        with self.assertRaisesRegex(restart_tab.Refused, 'Wait until'):
            self.clear()
        self.entry['transcript'] = '/nowhere'
        with self.assertRaisesRegex(restart_tab.Refused, 'already empty'):
            self.clear()
        self.assertEqual((self.commands, self.close.call_count), ([], 0))

    def test_when_no_fresh_chat_starts_the_old_one_opens_again(self):
        self.opens = [None, OLD]
        with self.assertRaisesRegex(restart_tab.Refused, 'opened the old one again'):
            self.clear()
        self.assertEqual(self.commands[1][self.commands[1].index('--resume') + 1], OLD)
        self.assertEqual(self.files(), [])
        self.rebind.assert_not_called()

    def test_a_late_fresh_chat_that_is_idle_closes_before_the_old_one_opens(self):
        self.opens, self.gone.return_value = [None, OLD], False
        with self.assertRaisesRegex(restart_tab.Refused, 'opened the old one again'):
            self.clear()
        self.assertEqual((self.close.call_count, len(self.commands), self.files()), (2, 2, []))

    def test_a_fresh_chat_that_may_still_start_keeps_its_brief_and_gets_no_second_host(self):
        self.opens, self.gone.return_value = [None], False
        self.close.side_effect = [None, restart_tab.Refused(409, 'The host did not answer.')]
        with self.assertRaisesRegex(restart_tab.Refused, 'in time. The host did not answer. Open the tab') as caught:
            self.clear()
        self.assertEqual((caught.exception.status, len(self.commands)), (503, 1))
        file, = self.files()
        self.assertTrue(file.startswith('starting-'))

    def test_a_refusal_before_the_start_leaves_no_brief(self):
        self.close.side_effect = restart_tab.Refused(409, 'Claude started a turn.')
        with self.assertRaisesRegex(restart_tab.Refused, 'started a turn'):
            self.clear()
        self.assertEqual((self.commands, self.files()), ([], []))

    def test_failed_helper_records_do_not_hide_the_fresh_chat(self):
        self.rebind.side_effect = RuntimeError('tmux is gone')
        with patch('sys.stderr') as log:
            self.assertEqual(self.clear(), NEW)
        self.assertIn('tmux is gone', str(log.write.call_args_list))

    def test_the_audit_log_knows_the_clear(self):
        self.clear()
        self.assertIn(restart_tab.audit.record.call_args_list[0].args[0], audit.KINDS)


class SendTests(unittest.TestCase):
    ENTRY = {'id': '%7', 'agent': 'claude', 'agent_channel': 'acp', 'thread': OLD}

    def wanted(self, message, entry=ENTRY, commands=(), skills=(), **failure):
        listed = [{'name': 'clear', 'kind': 'builtin', 'aliases': ['reset', 'new']}, *commands]
        with patch.object(server.catalog, 'claude_catalog', **(failure or {'return_value': {'commands': listed}})), \
                patch.object(server.catalog, 'transcript_skills', return_value=dict.fromkeys(skills, '')), \
                patch.object(server, 'agent_folder', return_value='/tmp'):
            return server._direct_clear(entry, message)

    def test_only_a_clear_in_a_direct_claude_tab_is_taken(self):
        for message in ('/clear', '/reset', ' /new '):
            self.assertTrue(self.wanted(message), message)
        for message in ('/clearly', 'say /clear', '/model', '/CLEAR', 'go'):
            self.assertFalse(self.wanted(message), message)
        self.assertFalse(self.wanted('/clear', dict(self.ENTRY, agent='codex')))
        self.assertFalse(self.wanted('/clear', dict(self.ENTRY, agent_channel=None)))

    def test_the_users_own_command_wins_and_extra_text_is_not_lost(self):
        self.assertFalse(self.wanted('/new', commands=[{'name': 'new', 'kind': 'skill'}]))
        with self.assertRaisesRegex(restart_tab.Refused, 'on its own'):
            self.wanted('/clear then fix it')

    def test_a_skill_that_only_the_chat_lists_wins_too(self):
        self.assertFalse(self.wanted('/clear', skills=['clear']))
        self.assertTrue(self.wanted('/clear', skills=['other']))

    def test_unreadable_commands_leave_it_to_claude(self):
        with patch('sys.stderr'):
            self.assertFalse(self.wanted('/clear', side_effect=OSError('no access')))
            self.assertFalse(self.wanted('/clear now', side_effect=AttributeError('odd file')))

    def send(self, *, clears=None, **options):
        with patch.object(server, '_direct_clear', return_value=True), \
                patch.object(restart_tab, 'clear', side_effect=clears) as clear, \
                patch.object(server, '_require_writable'), patch.object(server, 'forget_sessions') as forget, \
                patch.object(server, 'terminal_submit', return_value='submitted') as typed:
            try:
                return server.send_text(dict(self.ENTRY), '/clear', {'state': 'Idle'}, **options), clear, typed
            finally:
                self.forgot = forget.called

    def test_the_composers_clear_clears_and_reports_delivery(self):
        for held in (False, True):
            sent = Mock()
            result, clear, typed = self.send(clear=True, held=held, on_sent=sent)
            self.assertEqual((result, clear.call_count, sent.call_count, typed.call_count), ('submitted', 1, 1, 0))
            self.assertTrue(self.forgot)

    def test_a_refused_clear_forgets_the_old_rows(self):
        with self.assertRaises(restart_tab.Refused):
            self.send(clear=True, clears=restart_tab.Refused(503, 'Open the tab to check.'))
        self.assertTrue(self.forgot)

    def test_every_other_sender_gets_claudes_own_answer(self):
        for options in ({}, {'held': True}, {'held': True, 'user': True}):
            _, clear, typed = self.send(**options)
            self.assertEqual((clear.call_count, typed.call_count), (0, 1), options)


if __name__ == '__main__':
    unittest.main()

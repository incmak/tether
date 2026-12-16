"""DELETE /mobile/api/session: a close names the chat the page saw, and a tab that now holds another chat stays open."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import ANY, Mock, patch

import backlog
import backlog_release
import server
import terminal_input
import undo_store

from test_helper_tabs import HELPER, OTHER, OWNER, UNCONFIRMED_HELPER, Tmux


class CloseTabTest(unittest.TestCase):
    def setUp(self):
        self.killed = []
        self.listed = [{'id': '%1', 'thread': 'chat-a', 'pane_name': 'Audit Log'}, {'id': '%2', 'thread': None}]
        self.kill_fails = False
        self.on_kill = lambda _: None
        self.snapshot = self.session_snapshot = None
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(server.paths, 'TETHER', Path(directory) / 'tether'))
        self.review_file = Path(directory) / 'review-links.json'
        self.enterContext(patch.object(server.review_links, 'FILE', self.review_file))

    def run_tmux(self, argv, **_):
        if argv[1] == 'list-sessions':
            return subprocess.CompletedProcess(argv, 0, '' if '$1' in self.killed else '$1\n', '')
        if argv[1] == 'list-panes':
            panes = ''.join(pane + '\n' for pane in ('%1', '%2') if pane not in self.killed)
            if '-s' in argv and '#{==:#{window_linked_sessions},1}' not in argv:
                panes += '%3\n'  # shared with a session that stays open
            return subprocess.CompletedProcess(argv, 0, panes, '')
        if argv[1] in ('kill-pane', 'kill-session'):
            if self.kill_fails:
                raise subprocess.CalledProcessError(1, argv)
            self.killed.append(argv[-1])
            self.on_kill(argv[-1])
        if argv[-1] == '#{pid}:#{start_time}':
            return subprocess.CompletedProcess(argv, 0, '10:20\n', '')
        return subprocess.CompletedProcess(argv, 0, '', '')

    def close(self, payload, path='/mobile/api/session'):
        handler = object.__new__(server.Handler)
        handler.command, handler.path = 'DELETE', path
        encoded = json.dumps(payload).encode()
        handler.rfile, handler.wfile = io.BytesIO(encoded), io.BytesIO()
        handler.headers = {'Host': 'phone.test', 'Origin': 'http://phone.test', 'X-Codex-Mobile': '1',
                           'X-Tether-Client': 'web', 'User-Agent': 'Mozilla/5.0 (iPhone) Safari/1',
                           'Content-Length': str(len(encoded))}
        handler.deny = Mock(return_value=False)
        handler.respond = Mock()
        with patch.object(server.subprocess, 'run', self.run_tmux), \
                patch.object(server, 'current_sessions', lambda: self.listed), \
                patch.object(server, 'forget_sessions') as forget, \
                patch.object(server.undo, 'capture_safe', return_value=self.snapshot), \
                patch.object(server.undo, 'capture_session_safe', return_value=self.session_snapshot), \
                patch.object(server.auto_resume, 'forget_pane'), \
                patch.object(server.auto_resume, 'forget_session'), \
                patch.object(server.groups, 'closing', lambda pane, run: contextlib.nullcontext()):
            handler.do_DELETE()
        return handler.respond.call_args.args, forget

    def test_single_tab_and_session_close_keep_the_step_when_tmux_loses_the_acknowledgement(self):
        def timeout(_):
            step, = undo_store.entries()
            self.assertTrue(step['actions'][0]['pending'])
            raise subprocess.TimeoutExpired('kill', 5)

        self.on_kill = timeout
        self.snapshot = {'pane': '%1', 'name': 'Audit Log', 'server': '10:20', 'options': {}, 'session_options': {}}
        self.session_snapshot = {'session_id': '$1', 'name': 'Fixture', 'tabs': [self.snapshot]}
        for path, body, title, kind in (
            ('/mobile/api/session', {'pane': '%1', 'thread': 'chat-a'}, 'Audit Log', 'tab.close'),
            ('/mobile/api/tmux-sessions', {'session': '$1'}, 'Fixture', 'session.close'),
        ):
            with self.subTest(path=path), tempfile.TemporaryDirectory() as folder, \
                    patch.object(undo_store, '_ENABLED', True), \
                    patch.object(undo_store, '_path', return_value=Path(folder) / 'history.json'):
                self.killed.clear()
                (status, reply), _ = self.close(body, path)
                self.assertEqual(status, 503)
                self.assertEqual(reply['closed'], [title])
                step, = undo_store.entries()
                self.assertEqual(reply['undo'], step['id'])
                self.assertEqual(step['actions'][0]['kind'], kind)
                self.assertNotIn('pending', step['actions'][0])

    def test_single_tab_close_preserves_claim_until_kill_is_confirmed(self):
        who = 'codex · tmux $1 · pane %1 · chat chat-a'
        backlog.save(f'- [ ] Close test #B1\n  - Doing: {who}\n', backlog.read()['version'])
        self.snapshot = {'pane': '%1', 'name': 'Audit Log', 'server': '10:20', 'options': {}, 'session_options': {},
                         'claims': backlog_release.capture('%1', 'chat-a')}

        def timeout(_):
            raise subprocess.TimeoutExpired('kill', 5)

        self.on_kill = timeout
        with patch.object(undo_store, '_ENABLED', True), patch.object(server.undo, 'kill_outcome', return_value=None):
            (status, reply), _ = self.close({'pane': '%1', 'thread': 'chat-a'})
            self.assertEqual((status, reply['closed'], reply['unknown']), (503, [], ['Audit Log']))
        self.assertIn(who, backlog.read()['text'])

        self.killed.clear()
        self.on_kill = lambda _: self.assertIn(who, backlog.read()['text'])
        (status, _), _ = self.close({'pane': '%1', 'thread': 'chat-a'})
        self.assertEqual(status, 200)
        self.assertNotIn('- Doing:', backlog.read()['text'])

    def test_session_close_releases_only_the_claims_of_panes_that_end(self):
        backlog.save(''.join(f'- [ ] Tab {n} #B{n}\n  - Doing: codex · tmux $1 · pane %{n} · chat tab-{n}\n'
                             for n in (1, 2, 3)), backlog.read()['version'])
        tabs = [dict(pane=f'%{n}', server='10:20', claims=backlog_release.capture(f'%{n}', f'tab-{n}'))
                for n in (1, 2, 3)]
        self.session_snapshot = {'session_id': '$1', 'name': 'Fixture', 'tabs': tabs}
        (status, _), _ = self.close({'session': '$1'}, '/mobile/api/tmux-sessions')
        self.assertEqual(status, 200)
        text = backlog.read()['text']
        self.assertNotIn('chat tab-1', text)
        self.assertNotIn('chat tab-2', text)
        self.assertIn('chat tab-3', text)

    def test_audit_records_one_close_with_device_and_skips_failed_kill(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(server.paths, 'CONFIG', Path(folder)):
            self.kill_fails = True
            self.assertEqual(self.close({'pane': '%1', 'thread': 'chat-a'})[0][0], 503)
            self.assertEqual(server.audit.query()['entries'], [])
            self.kill_fails = False
            self.assertEqual(self.close({'pane': '%1', 'thread': 'chat-a'})[0][0], 200)
            entry, = server.audit.query()['entries']
            self.assertEqual((entry['kind'], entry['summary']), ('tab.close', 'Closed tab Audit Log'))
            self.assertEqual(entry['actor'], {'source': 'ui', 'device': 'Safari on iPhone'})

    def test_close_with_the_same_chat_kills_the_pane(self):
        (status, body), forget = self.close({'pane': '%1', 'thread': 'chat-a'})
        self.assertEqual((status, body), (200, {'closed': '%1'}))
        self.assertEqual(self.killed, ['%1'])
        forget.assert_called()  # a fresh look, not the one-second cache

    def test_close_of_a_tab_that_now_holds_another_chat_is_refused(self):
        (status, body), _ = self.close({'pane': '%1', 'thread': 'chat-old'})
        self.assertEqual(status, 409)
        self.assertIn('another chat', body['error'])
        self.assertEqual(self.killed, [])

    def test_shell_without_a_chat_closes_and_a_new_chat_in_it_is_refused(self):
        self.assertEqual(self.close({'pane': '%2', 'thread': None})[0][0], 200)
        self.listed[1]['thread'] = 'chat-new'
        self.killed.clear()
        self.assertEqual(self.close({'pane': '%2', 'thread': ''})[0][0], 409)
        self.assertEqual(self.killed, [])

    def test_tab_missing_from_the_listing_is_refused_when_a_chat_is_named(self):
        self.listed = []
        self.assertEqual(self.close({'pane': '%1', 'thread': 'chat-a'})[0][0], 409)
        self.assertEqual(self.killed, [])

    def test_close_without_a_thread_keeps_the_old_behavior(self):
        (status, _), forget = self.close({'pane': '%1'})
        self.assertEqual(status, 200)
        forget.assert_not_called()
        self.assertEqual(self.killed, ['%1'])

    def close_if_idle(self, status, *, ask=None, browser_asks=(), body=None, escalated=()):
        proxy = Mock()
        proxy.state.return_value = {'asks': list(browser_asks)}
        with patch.object(server, 'fresh_status', return_value=status) as fresh, \
                patch.object(server.attention.STORE, 'ask', return_value=ask), \
                patch.object(server.review_links, 'escalated', return_value=set(escalated)), \
                patch.object(server.browser_cdp, 'PROXY', proxy):
            result = self.close(body or {'pane': '%1', 'thread': 'chat-a', 'if_idle': True})[0]
        return result, fresh

    def test_friday_close_closes_an_idle_chat_that_needs_nothing(self):
        (status, body), fresh = self.close_if_idle({'state': 'Idle'})
        self.assertEqual((status, body), (200, {'closed': '%1'}))
        self.assertEqual(self.killed, ['%1'])
        self.assertEqual(fresh.call_count, 2)

    def test_friday_close_keeps_a_chat_that_works_or_needs_the_user(self):
        for status, ask, browser, reason in (
                ({'state': 'Working'}, None, (), 'Audit Log is working, so it stays open.'),
                ({'state': 'Approval'}, None, (), 'Audit Log needs you, so it stays open.'),
                ({'state': 'Input needed'}, None, (), 'Audit Log needs you, so it stays open.'),
                ({'state': 'Idle'}, {'id': 'a1', 'snoozed_until': 99}, (), 'Audit Log needs you, so it stays open.'),
                ({'state': 'Idle'}, None, ({'pane': '%1', 'text': 'Sign in'},), 'Audit Log needs you, so it stays open.'),
                ({'state': 'Stopped'}, None, (), 'Audit Log is not idle, so it stays open.'),
                ({}, None, (), 'Audit Log is not idle, so it stays open.')):
            with self.subTest(status=status, ask=ask, browser=browser):
                self.killed.clear()
                (code, body), _ = self.close_if_idle(status, ask=ask, browser_asks=browser)
                self.assertEqual((code, body), (409, {'error': reason}))
                self.assertEqual(self.killed, [])
        # A review escalated to Mak waits on him, as in a group close.
        (code, body), _ = self.close_if_idle({'state': 'Idle'}, escalated={'%1'})
        self.assertEqual((code, body), (409, {'error': 'Audit Log needs you, so it stays open.'}))
        self.assertEqual(self.killed, [])
        # Another pane's browser ask or escalated review does not hold this one.
        (code, _), _ = self.close_if_idle({'state': 'Idle'}, escalated={'%2'})
        self.assertEqual(code, 200)
        self.killed.clear()
        (code, _), _ = self.close_if_idle({'state': 'Idle'}, browser_asks=({'pane': '%2'},))
        self.assertEqual(code, 200)

    def test_friday_close_needs_the_chat_it_names(self):
        for body in ({'pane': '%1', 'if_idle': True}, {'pane': '%1', 'thread': None, 'if_idle': True},
                     {'pane': '%1', 'thread': ' ', 'if_idle': True}, {'pane': '%1', 'thread': 'chat-a', 'if_idle': 1},
                     {'pane': '%1', 'thread': 'chat-a', 'if_idle': 'yes'}):
            with self.subTest(body=body):
                (code, reply), fresh = self.close_if_idle({'state': 'Idle'}, body=body)
                self.assertEqual((code, reply), (400, {'error': 'Name the chat to close.'}))
                fresh.assert_not_called()
        (code, _), fresh = self.close_if_idle({'state': 'Idle'}, body={'pane': '%1', 'thread': 'chat-old', 'if_idle': True})
        self.assertEqual(code, 409)
        fresh.assert_not_called()
        self.assertEqual(self.killed, [])

    def test_only_successfully_closed_panes_lose_review_records(self):
        for path, payload, closed in (('/mobile/api/session', {'pane': '%1'}, {'%1'}),
                                      ('/mobile/api/tmux-sessions', {'session': '$1'}, {'%1', '%2'})):
            for kill_fails in (True, False):
                with self.subTest(path=path, kill_fails=kill_fails):
                    self.killed.clear()
                    self.kill_fails = kill_fails
                    saved = [dict(worker=pane, worker_thread='old-chat', saved_at=time.time(), rounds=3, paused=True)
                             for pane in ('%1', '%2', '%3')]
                    live = [dict(worker=pane, reviewer='%4') for pane in ('%1', '%2', '%3')]
                    self.review_file.write_text(json.dumps(saved + live))
                    self.assertEqual(self.close(payload, path)[0][0], 503 if kill_fails else 200)
                    expected = {'%1', '%2', '%3'} - (set() if kill_fails else closed)
                    remaining = json.loads(self.review_file.read_text())
                    self.assertEqual({link['worker'] for link in remaining if 'saved_at' in link}, expected)
                    self.assertEqual(server.review_links.reviewed_by(), {pane: ['%4'] for pane in expected})


class CloseHelperTabTest(unittest.TestCase):
    def setUp(self):
        self.owner = dict(id='%12', agent='codex', thread=OWNER, codex_binding='open')
        self.helper = dict(id='%13', agent='codex', thread=HELPER, codex_binding='open', helper='reviewer')
        self.entries = [self.owner, self.helper]
        self.record = dict(owner_pane='%12', owner_thread=OWNER, helper_thread=HELPER, sent_at=1000)
        self.run = Tmux()
        self.run.options['%13'] = json.dumps(self.record)
        self.kill = self.enterContext(patch.object(server.helper_close, 'close_pane'))
        self.capture = self.enterContext(patch.object(server.undo, 'capture_safe', return_value=None))
        self.enterContext(patch.object(server.auto_resume, 'pending_for_pane', return_value=False))
        self.enterContext(patch.object(terminal_input, 'capture', return_value='idle'))
        self.enterContext(patch.object(terminal_input, '_captured_draft', return_value=[]))
        self.enterContext(patch.object(server.tab_tidy, '_recent_closes', {}))
        self.enterContext(patch.object(server.audit, 'record'))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def run_tmux(self, args, **kwargs):
        if args[-1] == '#{pane_id}\t#{pane_pid}\t#{pane_current_command}':
            pane = args[4]
            command = self.run.commands.get(pane)
            return subprocess.CompletedProcess(args, 0 if command else 1, f'{pane}\t100\t{command or ""}\n')
        return self.run(args, **kwargs)

    def close(self, caller=None, entries=None):
        caller = caller or self.owner
        fresh = lambda: self.entries if entries is None else entries
        return server.agent_tabs.close_tab(dict(action='close', session=caller['id'], pane='%13'), sessions=fresh,
                                           fresh=fresh, run=self.run_tmux, status=lambda _: {'state': 'Idle'},
                                           send_lock=threading.Lock(), timeline=lambda _: {}, last_turn=lambda _: '',
                                           user_prompt_at=lambda _: 0, watching=lambda _: False, web_draft=lambda _, **__: '',
                                           screen_write=contextlib.nullcontext)

    def assert_killed(self):
        self.kill.assert_called_once_with('%13', self.run_tmux, guard=ANY, hold=ANY, server='10:20')

    def test_agent_close_keeps_undo_when_the_helper_is_gone_after_a_timeout(self):
        self.capture.return_value = {'pane': '%13', 'name': 'Helper', 'server': '10:20',
                                     'options': {}, 'session_options': {}}
        self.kill.side_effect = subprocess.TimeoutExpired('kill-pane', 5)
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(undo_store, '_ENABLED', True), \
                patch.object(undo_store, '_path', return_value=Path(folder) / 'history.json'), \
                patch.object(server.undo, 'kill_outcome', return_value=True):
            with self.assertRaises(server.undo.CloseInterrupted) as error:
                self.close()
            step, = undo_store.entries()
        self.assertEqual(error.exception.undo, step['id'])
        self.assertEqual(error.exception.members[0][0], '%13')
        self.assertNotIn('pending', step['actions'][0])

    def assert_pane_untouched(self):
        self.capture.assert_not_called()
        self.kill.assert_not_called()
        self.assertEqual(self.run.saves(), [])
        self.assertEqual(self.run.record(), self.record)

    def test_close_refuses_unverified_reviewer_until_thread_is_confirmed(self):
        for unknown in (dict(thread=OTHER, codex_binding='guess'),
                        dict(thread='pending-13-1', codex_binding='tie', pending_conversation=True),
                        dict(thread=HELPER, codex_binding='open', codex_unresolved=True)):
            with self.subTest(unknown=unknown):
                self.helper.update(pending_conversation=False, codex_unresolved=False)
                self.helper.update(unknown)
                with self.assertRaises(RuntimeError) as raised:
                    self.close()
                self.assertIs(type(raised.exception), RuntimeError)
                self.assertEqual(str(raised.exception), UNCONFIRMED_HELPER)
                self.assert_pane_untouched()
        self.helper.update(thread=HELPER, codex_binding='open', codex_unresolved=False)
        self.assertEqual(self.close(), {'closed': '%13'})
        self.assert_killed()

    def test_close_refuses_a_verified_conversation_change_for_both_agents(self):
        for agent, evidence in (('claude', dict(registry='/fake/13.json')), ('codex', dict(codex_binding='title'))):
            with self.subTest(agent=agent):
                self.helper.update(agent=agent, thread=OTHER, **evidence)
                with self.assertRaisesRegex(server.helper_tabs.Stale, 'That helper changed conversations'):
                    self.close()
                self.assert_pane_untouched()

    def test_close_refuses_a_missing_helper_or_one_without_a_confirmed_conversation(self):
        cases = (('absent', None, self.record, ValueError, 'That session has ended'),
                 ('unbound guess', dict(self.helper, thread=OTHER, codex_binding='guess'),
                  dict(self.record, helper_thread=None), RuntimeError, "cannot confirm that tab's conversation"),
                 ('both unbound', dict(self.helper, thread=OTHER, codex_binding='guess'),
                  dict(self.record, owner_thread=None, helper_thread=None), RuntimeError,
                  "cannot confirm that tab's conversation"))
        for name, target, record, error, message in cases:
            with self.subTest(name=name):
                self.record = record
                self.run.options['%13'] = json.dumps(record)
                self.entries[:] = [self.owner] + ([target] if target else [])
                with self.assertRaisesRegex(error, message):
                    self.close()
                self.assert_pane_untouched()

    def test_close_closes_a_helper_whose_agent_exited_when_tmux_shows_a_shell(self):
        # Live 2026-11-19: after /exit, discovery reports shell and tmux shows zsh. Both must agree.
        reviewer = dict(id='%14', agent='claude', thread=OTHER, registry='/fake/14.json')
        shell = {1: (0, 'tmux'), 100: (1, 'zsh')}
        late_agent = {**shell, 101: (100, 'codex')}  # an agent that started after the cached discovery
        cases = (('zsh', shell, True), ('bash', shell, True), ('zsh', late_agent, False), ('zsh', {}, False),
                 ('claude', shell, False), ('node', shell, False), (None, shell, False))
        for command, table, closes in cases:
            for caller, links in ((self.owner, set()), (reviewer, {HELPER})):
                with self.subTest(command=command, table=table, caller=caller['id']), \
                        patch.object(server.tab_tidy.procinfo, 'table', return_value=table) as processes, \
                        patch.object(server.review_links, 'linked_worker_threads', return_value=links):
                    self.kill.reset_mock()
                    self.run.commands = {'%13': command} if command else {}
                    entries = [self.owner, dict(id='%13', agent='shell', pane_pid=100), reviewer]
                    if caller is reviewer:
                        with self.assertRaisesRegex(ValueError, 'That tab is not a helper of this tab'):
                            self.close(caller, entries)
                        self.kill.assert_not_called()
                    elif closes:
                        self.assertEqual(self.close(caller, entries), {'closed': '%13'})
                        self.assert_killed()
                        processes.assert_called_once_with(run=self.run_tmux, fresh=True, strict=True)
                    else:
                        with self.assertRaisesRegex(RuntimeError, 'cannot confirm that only an idle shell'):
                            self.close(caller, entries)
                        self.kill.assert_not_called()
        self.assertEqual(self.run.saves(), [])

    def test_linked_reviewer_cannot_close_an_unconfirmed_helper(self):
        reviewer = dict(id='%14', agent='claude', thread=OTHER, registry='/fake/14.json')
        self.entries[1] = dict(self.helper, thread=OTHER, codex_binding='guess')
        with patch.object(server.review_links, 'linked_worker_threads', return_value={None}):
            with self.assertRaisesRegex(ValueError, 'That tab is not a helper of this tab'):
                self.close(reviewer, self.entries + [reviewer])
            self.assert_pane_untouched()
            self.entries[1] = self.helper
            self.assertEqual(self.close(reviewer, self.entries + [reviewer]), {'closed': '%13'})

    def test_linked_reviewer_cannot_close_a_helper_that_changed_conversations(self):
        reviewer = dict(id='%14', agent='claude', thread=OTHER, registry='/fake/14.json')
        for bound, closes in ((HELPER, False), (None, True), (OTHER, True)):
            with self.subTest(bound=bound), \
                    patch.object(server.review_links, 'linked_worker_threads', return_value={bound}) as links:
                entries = [self.owner, dict(self.helper, thread=OTHER, codex_binding='title'), reviewer]
                if closes:
                    self.assertEqual(self.close(reviewer, entries), {'closed': '%13'})
                else:
                    with self.assertRaises(server.helper_tabs.Stale):
                        self.close(reviewer, entries)
                    self.assert_pane_untouched()
                links.assert_called_once_with('%13', '%14', OTHER)  # one locked read decides the link and its conversation

    def test_close_binds_and_closes_an_unbound_verified_helper(self):
        self.record = dict(self.record, helper_thread=None)
        self.run.options['%13'] = json.dumps(self.record)
        self.assertEqual(self.close(), {'closed': '%13'})
        self.assert_killed()

if __name__ == '__main__':
    unittest.main()

"""Agent commands use isolated review stores and mocked launchers and HTTP."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch
from urllib.error import HTTPError, URLError

import agent_tab_cli as cli
import agent_tabs
import answer_gate
import antigravity_provider as agy_provider
import attention
import audit
import auth
import auto_resume
import caller_pane
import delegate
import review_links
import server
import tab_tidy
import terminal_input

THREAD = '0f8fad5b-d9cb-469f-a165-70867728950e'


class GoneClaimsTests(unittest.TestCase):
    """B1457: the server answers which backlog claims belong to a gone tab, from tmux and discovery."""
    lines = ['  - Doing: claude · pane %9', '  - Doing: codex · pane %2 · chat old-chat',
             '  - Doing: claude · pane %3 · chat 00000000-0000-0000-0000-000000000005', '  - Doing: claude · pane %1 · chat asleep']

    def run_tmux(self, returncode=0):
        return Mock(return_value=subprocess.CompletedProcess([], returncode, '%1\n%2\n%3\n', ''))

    def test_tmux_panes_discovery_and_auto_resume_decide(self):
        entries = [{'id': '%2', 'agent': 'codex', 'thread': '00000000-0000-0000-0000-000000000002', 'codex_binding': 'open'},
                   {'id': '%5', 'agent': 'claude', 'thread': '00000000-0000-0000-0000-000000000005', 'registry': True}]
        with patch.object(auto_resume, 'waiting_threads', return_value={'asleep'}):
            self.assertEqual(agent_tabs._gone_claims(self.lines, entries, self.run_tmux()), [True, True, False, False])

    def test_a_resume_binding_keeps_its_chat_but_proves_no_pane(self):
        stale = '  - Doing: codex · pane %2 · chat 00000000-0000-0000-0000-000000000009'
        entries = [{'id': '%2', 'agent': 'codex', 'thread': '00000000-0000-0000-0000-000000000002', 'codex_binding': 'resume'}]
        with patch.object(auto_resume, 'waiting_threads', return_value=set()):
            self.assertEqual(agent_tabs._gone_claims([stale], entries, self.run_tmux()), [False])
            entries[0]['codex_binding'] = 'open'
            self.assertEqual(agent_tabs._gone_claims([stale], entries, self.run_tmux()), [True])

    def test_unreadable_auto_resume_state_answers_nothing(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(auto_resume, '_path', return_value=Path(folder) / 'open-tabs.json'):
            self.assertEqual(auto_resume.waiting_threads(), set())  # no file: nothing waits
            (Path(folder) / 'open-tabs.json').write_text('{broken')
            with self.assertRaisesRegex(ValueError, 'could not read the auto-resume state'):
                agent_tabs._gone_claims(self.lines, [], self.run_tmux())

    def test_refuses_bad_input_and_a_tmux_failure(self):
        for lines in (None, 'x', [1], ['x'] * (agent_tabs.CLAIM_LINES + 1)):
            with self.assertRaisesRegex(ValueError, 'Send up to'):
                agent_tabs._gone_claims(lines, [], self.run_tmux())
        with self.assertRaisesRegex(ValueError, 'could not list the tmux panes'):
            agent_tabs._gone_claims(self.lines, [], self.run_tmux(1))
        with self.assertRaisesRegex(ValueError, 'could not list the tmux panes'):
            agent_tabs._gone_claims(self.lines, [], Mock(side_effect=subprocess.TimeoutExpired('tmux', 5)))


class LinkTargetTests(unittest.TestCase):
    def test_resolves_names_and_ids_without_using_labels_or_the_caller(self):
        caller = dict(id='%11', tmux_session='$1', pane_name='Caller')
        target = dict(id='%12', tmux_session='$1', pane_name=' Review ', agent_name='Agent name', label='Claude')
        other = dict(id='%13', tmux_session='$2', pane_name='%12')
        entries = [caller, target, other]
        for name, expected in (('Review', target), (' \ufeffrEVIEW\t', target), ('agent name', target),
                               ('Caller', None), ('%11', None), ('%12', target), ('Claude', None), (' ', None)):
            with self.subTest(name=name):
                self.assertIs(agent_tabs.link_target(name, entries, caller), expected)

    def test_picks_a_single_match_in_the_callers_session(self):
        caller = dict(id='%11', tmux_session='$1', pane_name='Shared')
        target = dict(id='%12', tmux_session='$2', pane_name='Shared')
        other = dict(id='%13', tmux_session='$3', agent_name='shared')
        entries = [caller, target, other]
        self.assertIsNone(agent_tabs.link_target('shared', entries, caller))
        other['tmux_session'] = '$1'
        self.assertIs(agent_tabs.link_target('shared', entries, caller), other)

    def test_trailing_tab_fallback_requires_no_exact_match(self):
        caller = dict(id='%11', tmux_session='$1')
        target = dict(id='%12', tmux_session='$2', pane_name='Review')
        entries = [caller, target]
        self.assertIs(agent_tabs.link_target('Review TAB', entries, caller), target)
        self.assertIs(agent_tabs.link_target('%12 tab', entries, caller), target)
        exact = dict(id='%13', tmux_session='$3', pane_name='Review tab')
        entries.append(exact)
        self.assertIs(agent_tabs.link_target('Review tab', entries, caller), exact)
        entries.append(dict(id='%14', tmux_session='$4', agent_name='review tab'))
        self.assertIsNone(agent_tabs.link_target('Review tab', entries, caller))

    def test_length_limit_counts_utf16_code_units(self):
        caller = dict(id='%11', tmux_session='$1')
        for name, links in (('x' * 80, True), ('x' * 81, False), ('📌' * 40, True), ('📌' * 41, False)):
            with self.subTest(name=name):
                target = dict(id='%12', tmux_session='$1', agent_name=name)
                self.assertIs(agent_tabs.link_target(name, [caller, target], caller), target if links else None)


class AgentTabsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.enterContext(patch.object(review_links, 'FILE', self.root / 'links.json'))
        self.entries = [dict(id='%12', agent='codex', thread=THREAD, codex_binding='open', writable=True,
                             transcript='/project/source.jsonl', pane_name='Source', label='Other name'),
                        dict(id='%13', agent='claude', thread=THREAD, registry='/fake/13.json',
                             writable=True, label='Reviewer'),
                        dict(id='%14', agent='claude', thread=None, pane_name='Second reviewer')]
        self.enterContext(patch.object(server, 'sessions', return_value=self.entries))
        self.fresh = self.enterContext(patch.object(server, 'fresh_sessions', return_value=self.entries))
        self.enterContext(patch.object(server, 'agent_folder', return_value=str(self.root)))
        self.enterContext(patch.object(auth, 'session_value', return_value='test-credential'))
        self.verify = self.enterContext(patch.object(caller_pane, 'verify'))
        self.real_run = subprocess.run
        self.run = self.enterContext(patch.object(server.subprocess, 'run'))
        self.reply = self.enterContext(patch.object(server, 'last_reply', return_value='Work done.'))
        self.status = self.enterContext(patch.object(agent_tabs, 'live_status', return_value={'state': 'Idle'}))
        self.stack_calls = []
        self.start_group = agent_tabs._start_group

        @contextlib.contextmanager
        def start_group(body, caller, run, entries=(), **kwargs):  # the real rules run against tmux in test_groups.py
            self.stack_calls.append((body, caller['id'], kwargs))
            owner = dict(agent_tabs.helper_tabs.new_record(caller), root_pane=caller['id'])
            yield 'gabcdef12', 'Task', owner
        self.enterContext(patch.object(agent_tabs, '_start_group', start_group))
        self.running = self.enterContext(patch.object(agent_tabs.agents, 'running_agent', return_value=77))
        self.enterContext(patch.object(agent_tabs, 'START_STEADY', 0))
        self.enterContext(patch.object(agent_tabs, 'START_POLL', 0))

    def request(self, payload, headers=None, peer='127.0.0.1', denied=False, path=agent_tabs.PATH, hook=True):
        handler = object.__new__(server.Handler)
        handler.path, handler.command = path, 'POST'
        handler.client_address = (peer, 1234)
        encoded = json.dumps(dict({'session': '%12'}, **payload)).encode()
        handler.rfile = io.BytesIO(encoded)
        handler.headers = {'Host': 'localhost', 'Origin': 'http://localhost', 'X-Codex-Mobile': '1',
                           **({'X-Tether-Hook': 'test-credential'} if hook else {}),
                           'Content-Length': str(len(encoded)), **(headers or {})}
        if denied is not None:
            handler.deny = Mock(return_value=denied)
        handler.respond = Mock()
        handler.do_POST()
        return handler.respond.call_args.args if handler.respond.called else None

    def link(self, worker='%12', reviewer='%13'):
        review_links.add(worker=worker, reviewer=reviewer, reviewer_thread=THREAD, name='task', agent='codex')

    def test_link_pair_rejects_invalid_or_missing_panes(self):
        for key in ('worker', 'reviewer'):
            for value in (None, '', '12', '%12\n', '%12;pwd', 12, [], {}):
                with self.subTest(key=key, value=value):
                    body = {'worker': '%12', 'reviewer': '%13'}
                    body[key] = value
                    with self.assertRaisesRegex(ValueError, 'Select worker and reviewer tabs.'):
                        agent_tabs.link_pair(body, self.entries, self.reply)
            body = {'worker': '%12', 'reviewer': '%13'}
            del body[key]
            with self.assertRaisesRegex(ValueError, 'Select worker and reviewer tabs.'):
                agent_tabs.link_pair(body, self.entries, self.reply)
            body[key] = '%99'
            with self.assertRaisesRegex(ValueError, 'That session has ended.'):
                agent_tabs.link_pair(body, self.entries, self.reply)
        self.assertEqual(review_links.reviewed_by(), {})
        self.run.assert_not_called()

    def test_link_pair_rejects_same_pane_and_unsupported_agents(self):
        with self.assertRaisesRegex(ValueError, 'Choose different worker and reviewer tabs.'):
            agent_tabs.link_pair({'worker': '%12', 'reviewer': '%12'}, self.entries, self.reply)
        for index in (0, 1):
            for agent in ('shell', None):
                with self.subTest(index=index, agent=agent):
                    entries = [dict(entry) for entry in self.entries]
                    entries[index]['agent'] = agent
                    with self.assertRaisesRegex(ValueError, 'Review needs Claude, Codex or Antigravity tabs.'):
                        agent_tabs.link_pair({'worker': '%12', 'reviewer': '%13'}, entries, self.reply)
        self.assertEqual(review_links.reviewed_by(), {})
        for index in (0, 1):
            with self.subTest(antigravity_index=index):
                entries = [dict(entry) for entry in self.entries]
                entries[index]['agent'] = 'antigravity'
                self.assertEqual(agent_tabs.link_pair({'worker': '%12', 'reviewer': '%13'}, entries, self.reply),
                                 {'linked': True})
                review_links.remove('%12', '%13')

    def test_link_pair_rejects_existing_and_reverse_links_without_replacing_them(self):
        for worker, reviewer, message in (('%12', '%13', 'That review link already exists.'),
                                          ('%13', '%12', 'Those tabs cannot review each other.')):
            with self.subTest(worker=worker):
                self.link(worker, reviewer)
                before = (self.root / 'links.json').read_text()
                with self.assertRaisesRegex(ValueError, message):
                    agent_tabs.link_pair({'worker': '%12', 'reviewer': '%13'}, self.entries, self.reply)
                self.assertEqual((self.root / 'links.json').read_text(), before)
                review_links.remove(worker, reviewer)

    def test_link_pair_rejects_three_tab_cycle_without_changing_links(self):
        self.link('%12', '%13')
        self.link('%13', '%14')
        before = (self.root / 'links.json').read_text()
        with self.assertRaisesRegex(ValueError, 'Those tabs cannot review each other.'):
            agent_tabs.link_pair({'worker': '%14', 'reviewer': '%12'}, self.entries, self.reply)
        self.assertEqual((self.root / 'links.json').read_text(), before)

    def test_link_pair_allows_chain_without_cycle(self):
        self.link('%12', '%13')
        self.assertEqual(agent_tabs.link_pair({'worker': '%13', 'reviewer': '%14'},
                                              self.entries, self.reply), {'linked': True})
        self.assertEqual(review_links.reviewed_by(), {'%12': ['%13'], '%13': ['%14']})

    def test_link_pair_records_names_threads_and_seen_working(self):
        for thread in (THREAD, None, 'not-a-uuid', 1):
            for names, expected in (({'pane_name': 'Pane', 'agent_name': 'Agent', 'label': 'Label'}, 'Pane'),
                                     ({'agent_name': 'Agent', 'label': 'Label'}, 'Agent'),
                                     ({'label': 'Label'}, 'Label')):
                for reply, state, seen in (('Done.', 'Idle', True), ('Done.', 'Working', False),
                                            ('', 'Idle', False), ('   ', 'Idle', False)):
                    with self.subTest(thread=thread, names=names, reply=reply, state=state):
                        entries = [dict(id='%12', agent='codex', **names),
                                   dict(id='%13', agent='claude', thread=thread)]
                        self.reply.return_value = reply
                        self.status.return_value = {'state': state}
                        self.assertEqual(agent_tabs.link_pair({'worker': '%12', 'reviewer': '%13'},
                                                              entries, self.reply), {'linked': True})
                        self.assertEqual(review_links.reviewed_by(), {'%12': ['%13']})
                        link, = (row for row in json.loads(review_links.FILE.read_text()) if 'reviewer' in row)
                        self.assertEqual((link['name'], link['agent'], link['reviewer_thread'], link['seen_working']),
                                         (expected, 'codex', THREAD if thread == THREAD else None, seen))
                        self.reply.assert_called_with(entries[0])
                        review_links.remove('%12')
        self.run.assert_not_called()

    def test_link_pair_uses_store_capacity_behavior(self):
        with patch.object(review_links, 'MAX_LINKS', 2):
            self.link(worker='%20', reviewer='%21')
            self.link(worker='%22', reviewer='%23')
            self.assertEqual(agent_tabs.link_pair({'worker': '%12', 'reviewer': '%13'},
                                                  self.entries, self.reply), {'linked': True})
        self.assertEqual(review_links.reviewed_by(), {'%22': ['%23'], '%12': ['%13']})

    def test_link_action_allows_either_participant_and_rejects_other_tabs(self):
        for caller in ('%12', '%13'):
            with self.subTest(caller=caller):
                self.assertEqual(self.request({'action': 'link', 'session': caller,
                                               'worker': '%12', 'reviewer': '%13'}), (200, {'linked': True}))
                self.assertEqual(review_links.reviewed_by(), {'%12': ['%13']})
                review_links.remove('%12')
        self.assertEqual(self.request({'action': 'link', 'session': '%14', 'worker': '%12', 'reviewer': '%13'}),
                         (400, {'error': 'That review link is not on this tab.'}))
        self.assertEqual(review_links.reviewed_by(), {})
        self.run.assert_not_called()

    def test_browser_and_agent_link_use_same_function_under_send_lock(self):
        def link_pair(body, entries, last_reply, *, reset=False):
            self.assertTrue(server.SEND_LOCK.locked())
            self.assertEqual(entries, self.entries)
            self.assertIs(last_reply, self.reply)
            return {'linked': True}
        with patch.object(agent_tabs, 'link_pair', side_effect=link_pair) as link:
            for path in ('/mobile/api/review-link', agent_tabs.PATH):
                # B1379: review-link is Mak's (it resets the round cap); agents link through agent-tab.
                self.assertEqual(self.request({'action': 'link', 'worker': '%12', 'reviewer': '%13'}, path=path,
                                              hook=path == agent_tabs.PATH),
                                 (200, {'linked': True}))
            self.assertEqual(link.call_count, 2)
            self.assertEqual([call.kwargs for call in link.call_args_list], [{'reset': True}, {}])
        self.run.assert_not_called()

    def test_no_scan_of_every_tab_under_the_send_lock(self):
        # B1796: a scan can take seconds, and every chat send waits for that lock. Only the named tabs are read there.
        scans, reads = [], []

        def scan(*_, **__):
            scans.append(server.SEND_LOCK.locked())
            return self.entries

        def read(pane, thread, *, cached=True):
            self.assertTrue(server.SEND_LOCK.locked())
            reads.append(pane)
            return next(entry for entry in self.entries if entry['id'] == pane)

        def mismatch(*_, **__):
            self.assertFalse(server.SEND_LOCK.locked())  # it reads the account of every Antigravity tab
            return 'Two accounts'
        with patch.object(server, 'current_sessions', side_effect=scan), \
                patch.object(server, 'send_target', side_effect=read), \
                patch.object(agent_tabs.helper_tabs, 'read_panes', return_value={}), \
                patch.object(delegate.antigravity_provider, 'status', return_value={'agy_installed': True}), \
                patch.object(delegate, 'start', return_value=('%15', 'task')), \
                patch.object(agent_tabs.antigravity_accounts, 'mismatch_warning', side_effect=mismatch) as warning:
            self.assertEqual(self.request({'action': 'start', 'message': 'task', 'agent': 'antigravity'}),
                             (201, {'pane': '%15', 'name': 'task', 'warning': 'Two accounts'}))
            warning.assert_called_once()
            self.assertTrue(scans)
            self.assertNotIn(True, scans)
            self.assertEqual(set(reads), {'%12'})
            for body, panes in (({'action': 'link', 'worker': '%12', 'reviewer': '%13'}, {'%12', '%13'}),
                                ({'action': 'list'}, set())):
                with self.subTest(action=body['action']):
                    scans.clear(), reads.clear()
                    self.assertEqual(self.request(body)[0], 200)
                    self.assertTrue(scans)
                    self.assertNotIn(True, scans)
                    self.assertEqual(set(reads), panes)

    def test_a_tab_that_ended_before_the_lock_is_refused(self):
        with patch.object(server, 'send_target', side_effect=ValueError('That session has ended. Select another tab.')):
            self.assertEqual(self.request({'action': 'link', 'worker': '%12', 'reviewer': '%13'}),
                             (400, {'error': 'That session has ended. Select another tab.'}))
        self.assertEqual(review_links.reviewed_by(), {})

    def test_browser_link_route_success_errors_auth_and_size(self):
        path = '/mobile/api/review-link'
        self.assertIn(path, server.TMUX_WRITES)
        self.assertEqual(self.request({'worker': '%12', 'reviewer': '%13'}, path=path, hook=False), (200, {'linked': True}))
        self.assertEqual(review_links.reviewed_by(), {'%12': ['%13']})
        self.assertEqual(self.request({'worker': '%12', 'reviewer': '%13'}, path=path, hook=False),
                         (400, {'error': 'That review link already exists.'}))
        for headers in ({'Origin': 'https://evil.test'}, {'X-Codex-Mobile': ''}):
            self.assertEqual(self.request({'worker': '%12', 'reviewer': '%14'}, headers=headers, path=path, hook=False)[0], 403)
        self.assertIsNone(self.request({'worker': '%12', 'reviewer': '%14'}, denied=True, path=path, hook=False))
        self.assertEqual(self.request({'worker': '%12', 'reviewer': '%14', 'padding': 'x' * 65536}, path=path, hook=False)[0], 413)
        self.assertEqual(review_links.reviewed_by(), {'%12': ['%13']})
        self.run.assert_not_called()

    def test_hook_auth_rejects_missing_wrong_and_nonlocal_credentials(self):
        with patch.object(delegate, 'start') as start, patch.object(server, 'sessions') as sessions:
            for headers, peer in (({'X-Tether-Hook': ''}, '127.0.0.1'),
                                  ({'X-Tether-Hook': 'wrong'}, '127.0.0.1'),
                                  ({'X-Tether-Hook': 'é'}, '127.0.0.1'), ({}, '192.0.2.1')):
                with self.subTest(headers=headers, peer=peer):
                    self.assertEqual(self.request({'action': 'start'}, headers=headers, peer=peer),
                                     (403, {'error': 'Local hook authentication required.'}))
            for headers in ({'Origin': 'https://evil.test'}, {'X-Codex-Mobile': ''}):
                self.assertEqual(self.request({'action': 'start'}, headers=headers)[0], 403)
            self.assertIsNone(self.request({'action': 'start'}, denied=True))
        start.assert_not_called()
        self.run.assert_not_called()
        sessions.assert_not_called()
        self.verify.assert_not_called()

    def test_every_action_checks_the_caller_before_effects(self):
        requests = [dict(action=action) for action in
                    ('send', 'wait', 'start', 'done', 'link', 'stop', 'hold', 'resume', 'escalate', 'close', 'list',
                     'working', 'name')]
        requests.append(dict(action='start', worktree='feature/other'))
        requests.append(dict(action='start', test=True))
        with contextlib.ExitStack() as stack:
            effects = [(server, 'sessions'), (server, 'fresh_sessions'), (server, 'SEND_LOCK'),
                       (server, 'live_task_tree'), (agent_tabs.worktrees, 'from_body'),
                       (agent_tabs.undo_store, 'step'), (audit, 'acting'), (audit, 'record'),
                       (server, 'review_send'), (delegate, 'start')]
            mocks = [stack.enter_context(patch.object(module, name)) for module, name in effects]
            for request in requests:
                for claimed in ('%12', '%14'):
                    for error, status, message in (
                            (caller_pane.Mismatch, 403, caller_pane.MISMATCH_MESSAGE.format(claimed=claimed)),
                            (caller_pane.Unknown, 503, caller_pane.UNKNOWN_MESSAGE)):
                        with self.subTest(request=request, claimed=claimed, error=error):
                            self.verify.reset_mock()
                            self.verify.side_effect = error
                            self.assertEqual(self.request(dict(request, session=claimed),
                                                          {'X-Tether-Pane': '%13'}),
                                             (status, {'error': message}))
                            self.verify.assert_called_once()
                            self.assertEqual(self.verify.call_args.args[1], claimed)
            for effect in [*mocks, self.run]:
                self.assertEqual(effect.mock_calls, [])

    def test_start_fills_thread_defaults_agent_and_holds_send_lock(self):
        # A reviewer without --agent is Auto (B1203 3A): another agent than the Codex worker.
        def start(entry, body, folder, run, recent, cwd, owner, group, name):
            self.assertTrue(server.SEND_LOCK.locked())
            self.assertEqual(group, 'gabcdef12')  # from the auto stack rules
            self.assertEqual(name, 'Task')  # the tab name from the auto stack rules
            self.assertEqual((owner['owner_pane'], owner['root_pane']), (entry['id'], entry['id']))
            self.assertEqual(self.stack_calls[-1][2], {})
            self.assertIs(entry, self.entries[0])
            self.assertEqual((body['thread'], body['agent'], body['launch_role']), (THREAD, 'claude', 'normal'))
            self.assertEqual((folder, cwd), (str(self.root), str(self.root)))
            self.assertIs(run, server.subprocess.run)
            self.assertEqual(recent(), [{'role': 'user', 'text': 'Recent task'}])
            return '%15', 'New tab'
        with patch.object(delegate, 'start', side_effect=start), \
                patch.object(server, 'snapshot', return_value={'messages': [{'role': 'user', 'text': 'Recent task'}]}):
            self.assertEqual(self.request({'action': 'start', 'message': '', 'review': 'new',
                                           'thread': 'ignored', 'name': 'New tab', 'cwd': str(self.root)}),
                             (201, {'pane': '%15', 'name': 'New tab'}))

    def test_start_fails_when_the_agent_never_runs(self):
        # B1077: the launcher printed an error and the shell came back, but start answered 201.
        made = {'path': str(self.root), 'branch': 'fix-it', 'deps': []}
        self.run.return_value = Mock(returncode=0, stdout='$ claude\ntether-claude: claude is not on PATH.\n$ \n\n')

        def look(pane, run):
            self.assertFalse(server.SEND_LOCK.locked())  # the wait must not block writes to other tabs
            return None

        self.running.side_effect = look
        for worktree in ({}, {'worktree': 'fix-it'}):
            with self.subTest(worktree=worktree), patch.object(agent_tabs, 'START_WAIT', 0), \
                    patch.object(agent_tabs.worktrees, 'from_body', return_value=made), \
                    patch.object(agent_tabs.worktrees, 'keeping', return_value=contextlib.nullcontext()), \
                    patch.object(delegate, 'start', return_value=('%15', 'Task')) as start:
                status, reply = self.request({'action': 'start', 'agent': 'claude', 'message': 'Go', **worktree})
                self.assertEqual((status, reply['pane'], reply['name']), (502, '%15', 'Task'))
                self.assertIn('claude is not running in the new tab %15', reply['error'])
                self.assertIn('tether-claude: claude is not on PATH.', reply['error'])
                start.assert_called_once()

    def test_a_failed_review_start_removes_only_its_own_link(self):
        made = {'path': str(self.root), 'branch': 'fix-it', 'deps': []}
        self.run.return_value = Mock(returncode=0, stdout='$ \n')
        for review, pair in (('new', ('%12', '%15')), ('source', ('%15', '%12')), (True, ('%15', '%12'))):
            for worktree in ({},) if review == 'new' else ({}, {'worktree': 'fix-it'}):
                for pid in (None, 77):
                    def start(*_args, **_kwargs):
                        for worker, reviewer in (pair, ('%12', '%16'), ('%17', '%12')):
                            review_links.add(worker=worker, reviewer=reviewer, reviewer_thread=None, name='Task',
                                             agent='claude')
                        return '%15', 'Task'

                    with self.subTest(review=review, worktree=worktree, pid=pid), \
                            patch.object(agent_tabs, 'START_WAIT', 0.05), \
                            patch.object(agent_tabs.worktrees, 'from_body', return_value=made), \
                            patch.object(agent_tabs.worktrees, 'keeping', return_value=contextlib.nullcontext()), \
                            patch.object(delegate, 'start', side_effect=start):
                        self.running.return_value = pid
                        status, _ = self.request({'action': 'start', 'agent': 'claude', 'message': 'Go',
                                                  'review': review, **worktree})
                        links = {(worker, reviewer) for worker, reviewers in review_links.reviewed_by().items()
                                 for reviewer in reviewers}
                        self.assertEqual(status, 201 if pid else 502)
                        self.assertEqual(links, {('%12', '%16'), ('%17', '%12')} | ({pair} if pid else set()))
                    for worker, reviewer in (pair, ('%12', '%16'), ('%17', '%12')):
                        review_links.remove(worker, reviewer)

    def test_an_acp_start_is_not_checked_again(self):
        self.running.return_value = None
        with patch.object(agent_tabs, 'START_WAIT', 0), \
                patch.object(delegate.antigravity_provider, 'status', return_value={'agy_installed': True}), \
                patch.object(delegate, 'start', return_value=('%15', 'Task')) as start:
            status, _ = self.request({'action': 'start', 'agent': 'antigravity', 'channel': 'acp', 'message': 'Go'})
        self.assertEqual(status, 201)
        start.assert_called_once()
        self.running.assert_not_called()

    def test_start_waits_for_a_slow_agent_and_refuses_one_that_exits_at_once(self):
        with patch.object(agent_tabs, 'START_STEADY', 0.05), patch.object(agent_tabs, 'START_POLL', 0.01):
            self.running.side_effect = [None, subprocess.TimeoutExpired('ps', 5), None, *[77] * 1000]
            self.assertIsNone(agent_tabs._start_problem('%15', 'codex', self.run))
            self.run.return_value = Mock(stdout='')
            self.running.side_effect = [77, *[None] * 1000]
            with patch.object(agent_tabs, 'START_WAIT', 0.1):
                self.assertIn('It shows no output.', agent_tabs._start_problem('%15', 'codex', self.run))

    def mock_test_starts(self):
        for entry in self.entries:
            entry['tmux_session'] = '$1'
        self.test_options = {}
        self.test_read = self.enterContext(patch.object(agent_tabs.helper_tabs, 'read_panes', return_value=self.test_options))
        self.test_status = self.enterContext(patch.object(server, 'shared_status', return_value={'state': 'Idle'}))
        self.test_send = self.enterContext(patch.object(server, 'review_send', return_value='submitted'))
        self.test_start = self.enterContext(patch.object(delegate, 'start', return_value=('%15', 'New test')))

        def load(pane, run):
            return True, dict(self.test_options[pane].record)

        self.test_load = self.enterContext(patch.object(agent_tabs.helper_tabs, 'load', side_effect=load))
        self.test_save = self.enterContext(patch.object(agent_tabs.helper_tabs, 'write_record'))

    def mark_test_tab(self, entry, **changes):
        record = dict(owner_pane='%12', owner_thread=THREAD, helper_thread=entry['thread'], sent_at=10,
                      before=agent_tabs.helper_tabs.digest('Earlier reply.'),
                      test=dict(agent=entry['agent'], model=None, effort=None, cwd=None))
        record.update(changes)
        self.test_options[entry['id']] = agent_tabs.helper_tabs.PaneOptions(record)
        return record

    def start_test_tab(self, **body):
        return self.request(dict({'action': 'start', 'test': True, 'agent': 'claude', 'message': 'Run a test.'}, **body))

    def test_start_test_marks_a_new_tab(self):
        self.mock_test_starts()
        mark = dict(agent='claude', model='opus', effort='high', cwd=str(self.root))
        self.assertEqual(self.start_test_tab(owner='%12', **mark), (201, {'pane': '%15', 'name': 'New test', 'test': True}))
        self.assertEqual(self.test_start.call_args.kwargs['owner']['test'], mark)
        self.test_read.assert_called_once_with(self.run)
        self.test_send.assert_not_called()

    def test_start_test_reuses_an_idle_tab_through_guarded_send(self):
        self.mock_test_starts()
        helper = self.entries[1]
        record = self.mark_test_tab(helper)

        def deliver(entry, message, state, *, held, agent_message, sender):
            self.assertTrue(server.SEND_LOCK.locked())
            self.assertTrue(held and agent_message)
            return 'submitted'

        self.test_send.side_effect = deliver
        with patch.object(audit, 'record') as log, patch.object(review_links, 'agent_prompt') as prompt:
            self.assertEqual(self.start_test_tab(), (200, {'pane': '%13', 'name': 'Reviewer', 'reused': True,
                                                          'test': True, 'delivery': 'submitted'}))
        self.test_read.assert_called_once_with(self.run)
        self.test_start.assert_not_called()
        self.test_send.assert_called_once_with(helper, 'Run a test.', 'Idle', held=True, agent_message=True, sender='Source')
        self.test_save.assert_called_once()
        pane, previous, updated, run = self.test_save.call_args.args
        self.assertEqual((pane, previous, run), ('%13', record, self.run))
        self.assertEqual(updated['test'], record['test'])
        self.assertEqual(updated['before'], agent_tabs.helper_tabs.digest(self.reply.return_value))
        self.assertGreater(updated['sent_at'], record['sent_at'])
        prompt.assert_called_once_with('%13', sender='%12', sender_thread=THREAD, worker_thread=THREAD, stamped=True)
        log.assert_called_once_with('tab.reuse', 'Reused test tab Reviewer (claude)', pane='%13')

    def test_start_test_with_reuse_off_starts_a_new_marked_tab(self):
        self.mock_test_starts()
        helper = self.entries[1]
        with patch.object(agent_tabs.optimizations, 'enabled', return_value=False) as enabled:
            for agent in ('claude', 'codex'):
                with self.subTest(agent=agent):
                    helper['agent'] = agent
                    self.mark_test_tab(helper)
                    self.assertEqual(self.start_test_tab(agent=agent),
                                     (201, {'pane': '%15', 'name': 'New test', 'test': True}))
                    self.assertEqual(self.test_start.call_args.kwargs['owner']['test']['agent'], agent)
        self.assertEqual(enabled.call_args_list, [unittest.mock.call('reuse-test-tabs')] * 2)
        self.test_read.assert_not_called()
        self.test_send.assert_not_called()

    def test_antigravity_test_tabs_default_to_google_and_isolate_explicit_vertex(self):
        self.mock_test_starts()
        helper = self.entries[1]
        helper.update(agent='antigravity', agy_credential=None, label='Antigravity test')
        record = self.mark_test_tab(helper)
        with (patch.object(agy_provider, '_choice', return_value=('google', False)),
              patch.object(agy_provider, 'launch', return_value=None),
              patch.object(agy_provider, 'vertex_ready', return_value=True),
              patch.object(agy_provider, 'status', return_value={'agy_installed': True}),
              patch.object(agent_tabs.roles, 'paid_allowed', return_value=True)):
            # Default --test --agent antigravity reuses the Google sign-in test tab, never switching to Vertex.
            self.assertEqual(self.start_test_tab(agent='antigravity', credential='vertex'), (200, {
                'pane': '%13', 'name': 'Antigravity test', 'reused': True, 'test': True, 'delivery': 'submitted'}))
            self.test_start.assert_not_called()
            self.test_send.assert_called_once_with(helper, 'Run a test.', 'Idle', held=True, agent_message=True, sender='Source')
            # Explicit --test --signin vertex does NOT reuse the Google test tab; it starts a Vertex test tab.
            self.test_send.reset_mock()
            self.assertEqual(self.start_test_tab(agent='antigravity', signin='vertex')[0], 201)
            self.assertEqual(self.test_start.call_args.args[1]['signin'], agy_provider.VERTEX)
            self.assertEqual(self.test_start.call_args.kwargs['owner']['test'],
                             dict(record['test'], signin=agy_provider.VERTEX))
            self.test_send.assert_not_called()
            # Once the helper runs on Vertex with matching mark, --test --signin vertex reuses it (and default does not).
            self.test_start.reset_mock()
            helper.update(agy_credential=agy_provider.VERTEX)
            self.mark_test_tab(helper, test=dict(record['test'], signin=agy_provider.VERTEX))
            self.assertEqual(self.start_test_tab(agent='antigravity', signin='vertex'), (200, {
                'pane': '%13', 'name': 'Antigravity test', 'reused': True, 'test': True, 'delivery': 'submitted'}))
            self.assertEqual(self.start_test_tab(agent='antigravity')[0], 201)
        self.assertEqual(self.request({'action': 'send', 'pane': '%13', 'message': 'Second task'}),
                         (200, {'sent': True, 'pane': '%13', 'delivery': 'submitted'}))
        self.test_send.assert_called_with(helper, 'Second task', 'Idle', held=True, agent_message=True, sender='Source')
        self.assertEqual(review_links.reviewed_by(), {})
        with patch.object(server, 'timeline', return_value={}):
            self.assertEqual(self.request({'action': 'wait', 'pane': '%13'}), (200, {
                'status': 'finished', 'pane': '%13', 'reply': self.reply.return_value, 'truncated': False}))
        self.assertEqual(self.request({'action': 'list'}), (200, {'reviewing': [], 'reviewers': [], 'tests': [
            {'pane': '%13', 'name': 'Antigravity test', 'agent': 'antigravity'}], 'crashed': []}))

    def test_vertex_test_send_refuses_a_pane_relaunched_with_consumer_sign_in(self):
        self.mock_test_starts()
        helper = self.entries[1]
        helper.update(agent='antigravity', agy_credential=None)
        self.mark_test_tab(helper, helper_thread=None,
                           test={'agent': 'antigravity', 'model': None, 'effort': None, 'cwd': None,
                                 'signin': agy_provider.VERTEX})
        self.assertEqual(self.request({'action': 'send', 'pane': '%13', 'message': 'Task'}),
                         (409, {'error': 'That test tab is no longer running on Vertex AI. Start a new test tab.'}))
        self.test_save.assert_not_called()
        self.test_send.assert_not_called()

    def test_reuse_test_tab_clears_reply_ask_only_after_delivery(self):
        self.mock_test_starts()
        helper = self.entries[1]
        self.mark_test_tab(helper)
        store = attention.Attention(self.root / 'attention.json')
        store.note_reply('%13', THREAD, 'Ready for input.\n\nNext: Send the next test.\n\nNeeds you: yes', 1, now=1000)
        self.assertIsNotNone(store.ask('%13', THREAD))
        with patch.object(attention, 'STORE', store):
            self.test_send.side_effect = RuntimeError('tmux failed')
            self.assertEqual(self.start_test_tab()[0], 503)
            self.assertIsNotNone(store.ask('%13', THREAD))

            self.test_send.side_effect = None
            self.test_send.return_value = 'submitted'
            self.mark_test_tab(helper)
            self.assertEqual(self.start_test_tab(), (200, {
                'pane': '%13', 'name': 'Reviewer', 'reused': True, 'test': True, 'delivery': 'submitted'}))
            self.assertIsNone(store.ask('%13', THREAD))
            self.assertEqual(store.waiting(), [])

    def test_start_test_starts_a_new_tab_when_no_candidate_is_free(self):
        self.mock_test_starts()
        helper = self.entries[1]
        reply = self.reply.return_value
        for state, last_reply, changes in (
                ('Working', reply, {}), ('Idle', reply, {'before': agent_tabs.helper_tabs.digest(reply)}),
                ('Idle', ' \n', {}), ('Approval', reply, {}), ('Input needed', reply, {})):
            with self.subTest(state=state, reply=last_reply, changes=changes):
                self.mark_test_tab(helper, **changes)
                self.test_status.return_value = {'state': state}
                self.reply.return_value = last_reply
                self.test_start.reset_mock()
                self.assertEqual(self.start_test_tab(), (201, {'pane': '%15', 'name': 'New test', 'test': True}))
                self.test_start.assert_called_once()
        self.test_send.assert_not_called()

    def test_start_test_checks_owner_session_and_all_mark_fields(self):
        self.mock_test_starts()
        helper = self.entries[1]
        mark = dict(agent='claude', model=None, effort=None, cwd=None)
        for changes in (dict(owner_pane='%14'), dict(test=None), dict(owner_thread='2' + THREAD[1:]),
                        dict(test=dict(mark, agent='codex')), dict(test=dict(mark, model='opus')),
                        dict(test=dict(mark, effort='high')), dict(test=dict(mark, cwd=str(self.root)))):
            with self.subTest(changes=changes):
                self.mark_test_tab(helper, **changes)
                self.assertEqual(self.start_test_tab()[0], 201)
        self.mark_test_tab(helper)
        for key, value in (('tmux_session', '$2'), ('writable', False), ('registry', None)):
            with self.subTest(key=key), patch.dict(helper, {key: value}):
                self.assertEqual(self.start_test_tab(), (201, {'pane': '%15', 'name': 'New test', 'test': True}))
        self.test_send.assert_not_called()

    def test_start_test_reports_a_changed_helper_thread_when_starting_a_new_tab(self):
        self.mock_test_starts()
        self.mark_test_tab(self.entries[1], helper_thread='2' + THREAD[1:])
        self.assertEqual(self.start_test_tab(), (201, {'pane': '%15', 'name': 'New test', 'test': True,
                                                      'stale_tests': ['%13']}))
        self.test_start.assert_called_once()
        self.test_send.assert_not_called()

    def test_start_test_reuses_the_most_recent_free_tab(self):
        self.mock_test_starts()
        older, newer = self.entries[1:]
        older.update(agent='codex', codex_binding='open')
        newer.update(agent='codex', codex_binding='open', thread='2' + THREAD[1:], writable=True)
        mark = dict(agent='codex', model=None, effort='medium', cwd=str(self.root))
        self.mark_test_tab(older, test=mark)
        self.mark_test_tab(newer, test=mark, sent_at=20, helper_thread=None)
        self.assertEqual(self.start_test_tab(**mark)[1]['pane'], '%14')
        self.test_send.assert_called_once_with(newer, 'Run a test.', 'Idle', held=True, agent_message=True, sender='Source')
        self.test_start.assert_not_called()

    def test_start_test_refuses_a_tab_that_another_start_just_gave_a_task(self):
        # Two starts at once: both see the tab free outside the lock; under the lock the second sees the first send.
        self.mock_test_starts()
        record = self.mark_test_tab(self.entries[1])
        self.test_load.side_effect = None
        self.test_load.return_value = True, dict(record, before=agent_tabs.helper_tabs.digest(self.reply.return_value))
        status, reply = self.start_test_tab()
        self.assertEqual(reply['error'], 'That test tab is busy with another task. Wait for it, then start again.')
        self.assertGreaterEqual(status, 400)
        self.test_start.assert_not_called()
        self.test_send.assert_not_called()
        self.test_save.assert_not_called()

    def test_start_test_returns_send_conflict_without_starting_another_tab(self):
        self.mock_test_starts()
        record = self.mark_test_tab(self.entries[1])
        self.test_load.side_effect = None
        self.test_load.return_value = True, dict(record, helper_thread='2' + THREAD[1:])
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.start_test_tab(), (409, {'error': 'That helper changed conversations. Start a new helper.'}))
        self.test_start.assert_not_called()
        self.test_send.assert_not_called()

    def test_start_test_refuses_incompatible_requests_before_any_helper_lookup(self):
        self.mock_test_starts()
        for flag, extra in (('reviews-me', dict(review='new')), ('review-it', dict(review='source')),
                            ('role', dict(role='advisor')), ('worktree', dict(worktree='feature/tab')),
                            ('context', dict(context=True)), ('owner', dict(owner='%13')), ('owner', dict(owner='self'))):
            with self.subTest(extra=extra):
                self.assertEqual(self.start_test_tab(**extra), (400, {'error': f'--test cannot be used with --{flag}.'}))
        for test in (False, None, 1, 'true'):
            with self.subTest(test=test):
                self.assertEqual(self.start_test_tab(test=test), (400, {'error': 'Test must be true.'}))
        self.assertEqual(self.start_test_tab(session='%99'), (400, {'error': 'That session has ended. Select another tab.'}))
        self.assertEqual(self.start_test_tab(message=' '), (400, {'error': 'Enter a task with 1 to 20000 characters.'}))
        self.test_read.assert_not_called()
        self.test_start.assert_not_called()
        self.test_send.assert_not_called()

    def test_agent_tab_start_allows_antigravity_without_test_on_google_signin(self):
        self.mock_placement()
        made = {'path': str(self.root), 'branch': 'feature/tab'}
        with patch.object(delegate, 'task_models', return_value={'antigravity': []}), \
                patch.object(delegate.antigravity_provider, 'status', return_value={'agy_installed': True}), \
                patch.object(delegate.antigravity_provider, 'launch', return_value=None) as launch, \
                patch.object(agent_tabs.worktrees, 'from_body', return_value=made) as make, \
                patch.object(delegate, 'start', return_value=('%15', 'Task')) as start:
            for placement in ({}, {'worktree': 'feature/tab'}):
                with self.subTest(placement=placement):
                    request = dict(action='start', agent='antigravity', message='Task', **placement)
                    status, result = self.request(request)
                    self.assertEqual(status, 201)
                    self.assertEqual(result['pane'], '%15')
                    started_req = start.call_args.args[1]
                    self.assertEqual(started_req['agent'], 'antigravity')
                    self.assertNotIn('credential', started_req)
                    self.assertEqual(started_req['launch_role'], 'new-tabs')
            self.assertEqual(make.call_count, 1)
            self.assertEqual(start.call_count, 2)
            self.assertGreaterEqual(launch.call_count, 2)

    def mock_placement(self):
        for entry in self.entries:
            entry['tmux_session'] = 'here'
        self.enterContext(patch.object(agent_tabs, '_start_group', self.start_group))
        self.enterContext(patch.object(agent_tabs.groups, 'LOCK', contextlib.nullcontext))
        stack = {'%12': {'id': 'gabcdef12', 'name': 'Source stack'},
                 '%13': {'id': 'gabcdef13', 'name': 'Owner stack'}}
        self.enterContext(patch.object(agent_tabs.groups, 'group_of_pane',
                                       side_effect=lambda pane, run: ('$1', stack[pane])))
        self.enterContext(patch.object(agent_tabs.groups, 'start_begin', return_value='token'))
        self.enterContext(patch.object(agent_tabs.groups, 'start_end'))
        self.run.return_value = subprocess.CompletedProcess([], 0, stdout='%12\t\n')

    def test_default_and_explicit_caller_owner_use_callers_stack(self):
        self.mock_placement()
        self.entries[0]['pane_name'] = 'o' * 45
        with patch.object(delegate, 'start', return_value=('%15', 'Task')) as start:
            for options in ({}, {'owner': '%12'}):
                with self.subTest(options=options):
                    self.assertEqual(self.request(dict(action='start', message='Task', **options))[0], 201)
                    launch = start.call_args.kwargs
                    self.assertEqual(launch['group'], 'gabcdef12')
                    self.assertEqual(launch['owner']['kind'], 'helper')
                    self.assertEqual(launch['owner']['home_pane'], '%12')
                    self.assertEqual(launch['owner']['home_thread'], THREAD)
                    self.assertEqual(launch['owner']['opener_name'], 'o' * 40)

    def test_self_owner_starts_unstacked_and_saves_its_own_root(self):
        self.mock_placement()
        self.run.return_value = subprocess.CompletedProcess([], 0, stdout='%15\t\n')
        with patch.object(delegate, 'new_window_after', return_value='%15') as window, \
                patch.object(delegate, 'write_prompt', return_value=self.root / 'prompt.md'):
            reply = self.request({'action': 'start', 'owner': 'self', 'agent': 'claude',
                                  'message': 'a task', 'group': 'Other goal'})
        self.assertEqual(reply[0], 201)
        self.assertEqual(window.call_args.kwargs['group'], '')
        options = [call.args[0] for call in self.run.call_args_list if '@tether_helper' in call.args[0]]
        record = json.loads(options[0][-1])
        self.assertEqual((record['kind'], record['root_pane'], record['home_pane'], record['home_thread']),
                         ('own', '%15', None, None))
        self.assertEqual(record['owner_pane'], '%12')

    def test_placement_owner_uses_its_stack_but_gets_no_command_authority(self):
        self.mock_placement()
        home_thread = '1f8fad5b-d9cb-469f-a165-70867728950e'
        self.entries[1]['thread'] = home_thread
        with patch.object(delegate, 'start', return_value=('%15', 'Task')) as start:
            self.assertEqual(self.request({'action': 'start', 'owner': '%13', 'message': 'Task'})[0], 201)
            launch = start.call_args.kwargs
            self.assertEqual(launch['group'], 'gabcdef13')
            record = launch['owner']
            self.assertEqual((record['root_pane'], record['home_pane'], record['home_thread']),
                             ('%13', '%13', home_thread))
            self.assertEqual((record['owner_pane'], record['owner_thread']), ('%12', THREAD))
            self.assertEqual(self.request({'action': 'start', 'owner': '%13', 'message': 'Task',
                                           'group': 'Unstacked'})[0], 201)
            self.assertEqual(start.call_args.kwargs['group'], '')
            for options in ({'review': 'new'}, {'role': 'advisor'}):
                with self.subTest(options=options):
                    self.assertEqual(self.request(dict(action='start', owner='%13', message='Task', **options))[0], 201)
                    self.assertEqual(start.call_args.kwargs['owner']['owner_pane'], '%12')
                    self.assertEqual(start.call_args.kwargs['owner']['home_pane'], '%13')
        self.entries.append(dict(id='%15', agent='claude', registry='/fake/15.json', thread=THREAD, writable=True))
        self.mock_close_probes()
        with patch.object(agent_tabs.helper_tabs, 'load', return_value=(True, record)), \
                patch.object(agent_tabs.helper_tabs, 'write_record'), \
                patch.object(server, 'shared_status', return_value={'state': 'Idle'}), \
                patch.object(server, 'timeline', return_value={}), \
                patch.object(server, 'review_send', return_value='queued') as send:
            for action in ('send', 'wait', 'close'):
                with self.subTest(action=action):
                    body = dict(action=action, pane='%15', message='Follow up.')
                    self.assertEqual(self.request(dict(body, session='%13'))[0], 400)
                    self.assertEqual(self.request(body)[0], 200)
            send.assert_called_once()
            self.assertEqual([args[4] for args in self.kills()],
                             [f"'kill-pane' '-t' '%15' ; display-message -p {auto_resume._DONE}"])

    def test_start_refuses_invalid_placement_before_launch_or_worktree(self):
        self.mock_placement()
        self.entries[1]['tmux_session'] = 'elsewhere'
        self.entries[2]['agent'] = 'shell'
        wrong_tab = 'Choose an owner tab in this tmux session.'
        wrong_value = 'Choose self or a pane ID like %12 for the owner.'
        needs_owner = 'A reviewer or advisor needs an owner tab.'
        with patch.object(delegate, 'start') as start, patch.object(agent_tabs.worktrees, 'from_body') as worktree:
            for options, error in (
                    ({'owner': '%13'}, wrong_tab), ({'owner': '%14'}, wrong_tab),
                    ({'owner': '%90', 'worktree': 'feature/no-owner'}, wrong_tab),
                    ({'owner': 'not-a-pane'}, wrong_value), ({'owner': None}, wrong_value),
                    ({'owner': 'self', 'review': 'new'}, needs_owner),
                    ({'owner': 'self', 'role': 'advisor'}, needs_owner)):
                with self.subTest(options=options):
                    self.assertEqual(self.request(dict(action='start', message='Task', **options)),
                                     (400, {'error': error}))
            self.run.assert_not_called()
            start.assert_not_called()
            worktree.assert_not_called()

    def test_audit_records_one_start_and_close_with_cli_actor(self):
        self.mock_close_probes()
        headers = {'X-Tether-Client': 'agent-cli', 'X-Tether-Pane': '%14'}
        ownership = {'owner_pane': '%12', 'owner_thread': THREAD, 'helper_thread': THREAD}
        with patch.object(audit.paths, 'CONFIG', self.root), patch.object(audit, '_tab_name', return_value=('Source', None)), \
                patch.object(delegate, 'start', return_value=('%15', 'Audit Log')), \
                patch.object(agent_tabs.helper_tabs, 'load', return_value=(True, ownership)), \
                patch.object(server, 'shared_status', return_value={'state': 'Idle'}), \
                patch.object(agent_tabs.auto_resume, 'forget_pane'):
            self.assertEqual(self.request({'action': 'start', 'agent': 'claude', 'message': 'Task'}, headers)[0], 201)
            self.assertEqual(self.request({'action': 'close', 'pane': '%13'}, headers)[0], 200)
            rows = audit.query()['entries']
        self.assertCountEqual([entry['kind'] for entry in rows], ['tab.start', 'tab.close', 'tab.tidy', 'tab.tidy'])
        entries = {entry['kind']: entry for entry in rows if entry['kind'] != 'tab.tidy'}
        self.assertCountEqual([entry['detail'] for entry in rows if entry['kind'] == 'tab.tidy'], [
            dict(action='close', outcome=outcome, case='idle', screen=None, digest=agent_tabs.helper_tabs.digest('idle'),
                 caller='%12', target='%13', authority='owner', agent='claude', version=None, note=None, error=None)
            for outcome in ('started', 'done')])
        for kind, summary in (('tab.start', 'Started tab Audit Log (claude)'), ('tab.close', 'Closed tab Reviewer')):
            self.assertEqual(entries[kind]['summary'], summary)
            self.assertEqual(entries[kind]['actor'], {'source': 'agent-cli', 'pane': '%12', 'tab': 'Source'})

    def test_start_audit_actor_comes_from_the_verified_pane(self):
        safari = ('Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 '
                  '(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1')
        for name, headers in (('web', {'X-Tether-Client': 'web', 'X-Tether-Pane': '%14', 'User-Agent': safari}),
                              ('no client header', {})):
            with self.subTest(headers=name), tempfile.TemporaryDirectory(dir=self.root) as config, \
                    patch.object(audit.paths, 'CONFIG', Path(config)), \
                    patch.object(audit, '_tab_name', return_value=(None, None)), \
                    patch.object(delegate, 'start', return_value=('%15', 'Audit Log')):
                self.assertEqual(self.request({'action': 'start', 'agent': 'claude', 'message': 'Task'}, headers)[0], 201)
                entries = audit.query()['entries']
                self.assertEqual([(entry['kind'], entry['actor']) for entry in entries],
                                 [('tab.start', {'source': 'agent-cli', 'pane': '%12'})])

    def done_rows(self, owners=None, *, session='$1'):
        owners = owners or {}
        for entry in self.entries:
            entry['tmux_session'] = '$1'
        lines = []
        for entry in self.entries:
            pane = entry['id']
            raw = json.dumps({'owner_pane': owners[pane], 'kind': 'helper', 'sent_at': 1}) if pane in owners else ''
            lines.append('\t'.join((pane, '', '', raw, session, '', '', '', '')))
        self.run.return_value = subprocess.CompletedProcess([], 0, stdout='\n'.join(lines))

    def test_done_marks_only_the_callers_verified_conversation_and_audits_both_sources(self):
        self.entries[1]['thread'] = '1f8fad5b-d9cb-469f-a165-70867728950e'
        self.done_rows()
        with patch.object(audit.paths, 'CONFIG', self.root), patch.object(audit, '_tab_name', return_value=(None, None)):
            for entry, name in zip(self.entries, ('Source', 'Reviewer')):
                pane = entry['id']
                with self.subTest(pane=pane):
                    other = '%13' if pane == '%12' else '%12'
                    headers = {'X-Tether-Client': 'agent-cli', 'X-Tether-Pane': pane}
                    self.assertEqual(self.request(dict(action='done', session=pane, self=True, pane=other,
                                                       thread='claimed thread'), headers),
                                     (200, {'done': True, 'pane': pane, 'by': 'agent'}))
                    command = self.run.call_args.args[0]
                    self.assertEqual(command[1:7], ['set-option', '-p', '-t', pane, '@tether_done_by', 'agent'])
                    self.assertEqual(command[8:14], ['set-option', '-p', '-t', pane, '@tether_done', entry['thread']])
                    self.assertIn(('Marked tab ' + name + ' done', pane, 'agent-cli'),
                                  [(row['summary'], row['detail']['pane'], row['actor']['source'])
                                   for row in audit.query(kinds=['tab.done'])['entries']])

            self.assertEqual(self.request({'pane': '%12', 'thread': THREAD, 'done': False},
                                          {'X-Tether-Client': 'web'}, path='/mobile/api/task-tree/done', hook=False),
                             (200, {'ok': True}))
            rows = audit.query(kinds=['tab.done'])['entries']
        self.assertEqual(len(rows), 3)
        self.assertIn(('Reopened tab Source', '%12', 'ui'),
                      [(row['summary'], row['detail']['pane'], row['actor']['source']) for row in rows])

    def test_done_refuses_missing_self_unverified_conversations_and_shells(self):
        self.entries[2]['thread'] = THREAD  # Claude still needs a registry binding.
        self.entries.append(dict(id='%15', agent='shell', thread=THREAD))
        self.done_rows()
        for payload, error in (
                ({}, 'Run `done --self`: a tab marks only itself done.'),
                ({'self': 1}, 'Run `done --self`: a tab marks only itself done.'),
                ({'self': True, 'session': '%14'}, 'This tab has no verified conversation yet.'),
                ({'self': True, 'session': '%99'}, 'This tab has no verified conversation yet.'),
                ({'self': True, 'session': '%15'}, 'Choose a tab with a running chat.')):
            with self.subTest(payload=payload):
                self.assertEqual(self.request(dict(action='done', **payload)), (400, {'error': error}))
        self.assertFalse(any(call.args[0][1] == 'set-option' for call in self.run.call_args_list))

    def test_done_refuses_helpers_including_a_placement_cycle(self):
        for owners in ({'%12': '%13'}, {'%12': '%13', '%13': '%12'}):
            with self.subTest(owners=owners):
                self.done_rows(owners)
                self.assertEqual(self.request({'action': 'done', 'self': True}),
                                 (400, {'error': 'This is a helper tab. Its owner tab decides when the task is done.'}))
        self.assertFalse(any(call.args[0][1] == 'set-option' for call in self.run.call_args_list))

    def test_done_returns_conflict_for_a_stale_pane_and_unavailable_without_a_tree(self):
        self.done_rows(session='$2')
        payload = {'action': 'done', 'self': True}
        self.assertEqual(self.request(payload),
                         (409, {'error': 'That tab moved or closed. Reload the task tree.'}))
        with patch.object(server, 'live_task_tree', None):
            self.assertEqual(self.request(payload)[0], 503)
        self.assertFalse(any(call.args[0][1] == 'set-option' for call in self.run.call_args_list))

    def test_audit_records_the_browser_link_and_verified_cli_stop(self):
        headers = {'X-Tether-Client': 'web', 'User-Agent': 'Firefox/1 (Linux)'}
        with patch.object(audit.paths, 'CONFIG', self.root), \
                patch.object(audit, '_tab_name', return_value=(None, None)):
            pair = {'worker': '%12', 'reviewer': '%13'}
            self.assertEqual(self.request(pair, headers, path='/mobile/api/review-link', hook=False)[0], 200)
            self.assertEqual(self.request({'action': 'stop', **pair}, headers)[0], 200)
            self.assertEqual(self.request({'action': 'stop', **pair}, headers)[1], {'stopped': False})
            entries = audit.query()['entries']
        self.assertCountEqual([entry['kind'] for entry in entries], ['review.link', 'review.stop'])
        actors = {'review.link': {'source': 'ui', 'device': 'Firefox on Linux'},
                  'review.stop': {'source': 'agent-cli', 'pane': '%12'}}
        for entry in entries:
            self.assertEqual(entry['actor'], actors[entry['kind']])
            self.assertEqual(entry['detail'], pair)

    def test_agent_override_shell_default_and_large_body(self):
        with patch.object(delegate, 'start', return_value=('%15', 'task')) as start:
            self.assertEqual(self.request({'action': 'start', 'message': '😀' * 20000, 'agent': 'claude'})[0], 201)
            self.assertEqual(start.call_args.args[1]['agent'], 'claude')
            self.entries[0].update(agent='shell', thread=None)
            self.assertEqual(self.request({'action': 'start', 'message': 'task'})[0], 201)
            self.assertEqual(start.call_args.args[1]['agent'], 'claude')

    def test_validation_errors_and_unknown_session_do_not_launch(self):
        with patch.object(delegate, 'start') as start:
            self.assertEqual(self.request({'action': 'nope'}), (400, {'error': 'Unknown action.'}))
            self.assertEqual(self.request({'action': 'list', 'session': '%99'}),
                             (400, {'error': 'That session has ended. Select another tab.'}))
            self.assertEqual(self.request({'action': 'start', 'message': 'task', 'review': 1}),
                             (400, {'error': 'Context and review must be true or false.'}))
        start.assert_not_called()

    def test_bad_cwd_is_rejected_before_any_terminal_write(self):
        for cwd in (None, 1, 'relative', str(self.root / 'missing')):
            with self.subTest(cwd=cwd):
                self.assertEqual(self.request({'action': 'start', 'message': 'task', 'cwd': cwd}),
                                 (400, {'error': 'Choose an absolute path to an existing directory.'}))
        self.run.assert_not_called()

    def test_worktree_reviewer_refusal_creates_no_branch_folder_or_window(self):
        repo = self.root / 'project'
        def git(*args):
            return self.real_run(['git', '-C', str(self.root), *args], check=True,
                                 capture_output=True, text=True, timeout=10).stdout
        git('init', '-b', 'main', str(repo))
        git('-C', str(repo), '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
            'commit', '--allow-empty', '-m', 'First')
        before = git('-C', str(repo), 'branch', '--list')
        with patch.object(server, 'agent_folder', return_value=str(repo)):
            self.assertEqual(self.request({'action': 'start', 'message': '', 'review': 'new',
                                           'worktree': 'feature/reviewer'}),
                             (400, {'error': "A reviewer tab stays in this tab's folder, so it can see the work. Turn off the new worktree or the new tab review."}))
        self.assertEqual(git('-C', str(repo), 'branch', '--list'), before)
        self.assertFalse((self.root / 'project-wt').exists())
        self.run.assert_not_called()

    def test_worktree_is_created_outside_lock_and_launched_inside(self):
        made = {'branch': 'feature/tab', 'path': str(self.root / 'made')}
        def make(body, folder):
            self.assertFalse(server.SEND_LOCK.locked())
            self.assertEqual(folder, str(self.root))
            self.assertEqual(body['worktree'], made['branch'])
            return made
        def start(entry, body, folder, **kwargs):
            self.assertTrue(server.SEND_LOCK.locked())
            self.assertEqual(kwargs['cwd'], made['path'])
            self.assertEqual(kwargs['worktree'], made['branch'])
            self.assertEqual(kwargs['owner']['owner_pane'], self.entries[0]['id'])
            self.assertEqual(kwargs['owner']['root_pane'], self.entries[0]['id'])
            self.assertEqual((kwargs['group'], kwargs['name']), ('gabcdef12', 'Task'))
            self.assertEqual(self.stack_calls[-1][2], {'branch': made['branch']})
            return '%15', 'task'
        with patch.object(agent_tabs.worktrees, 'from_body', side_effect=make), \
                patch.object(delegate, 'start', side_effect=start):
            self.assertEqual(self.request({'action': 'start', 'message': 'task', 'worktree': made['branch']}),
                             (201, {'pane': '%15', 'name': 'task', 'worktree': made}))
        self.run.assert_not_called()

    def test_worktree_thread_change_during_creation_does_not_launch(self):
        made = {'branch': 'feature/tab', 'path': str(self.root / 'made')}
        def make(body, folder):
            self.entries[0] = dict(self.entries[0], thread='changed')
            return made
        with patch.object(agent_tabs.worktrees, 'from_body', side_effect=make) as create, \
                patch.object(delegate, 'start') as start:
            status, reply = self.request({'action': 'start', 'message': 'task', 'worktree': made['branch']})
        start.assert_not_called()
        create.assert_called_once()
        self.assertEqual(status, 503)
        self.assertIn(made['path'], reply['error'])
        self.assertIn('This tab changed conversations', reply['error'])
        self.run.assert_not_called()

    def test_worktree_session_ending_during_creation_does_not_launch(self):
        made = {'branch': 'feature/tab', 'path': str(self.root / 'made')}
        def make(body, folder):
            self.entries.pop(0)
            return made
        with patch.object(agent_tabs.worktrees, 'from_body', side_effect=make) as create, \
                patch.object(delegate, 'start') as start:
            status, reply = self.request({'action': 'start', 'message': 'task', 'worktree': made['branch']})
        start.assert_not_called()
        create.assert_called_once()
        self.assertEqual(status, 503)
        self.assertIn(made['path'], reply['error'])
        self.assertIn('That session has ended', reply['error'])
        self.assertEqual([args.args[0][1] for args in self.run.call_args_list], ['display-message'])  # is the pane gone?

    def test_worktree_cwd_override_and_missing_folder_fallback(self):
        made = {'branch': 'feature/tab', 'path': str(self.root)}
        with patch.object(agent_tabs.worktrees, 'from_body', return_value=made) as make, \
                patch.object(delegate, 'start', return_value=('%15', 'task')):
            with patch.object(server, 'agent_folder', side_effect=AssertionError('cwd overrides caller folder')):
                self.assertEqual(self.request({'action': 'start', 'message': 'task', 'worktree': 'feature/tab',
                                               'cwd': str(self.root)})[0], 201)
            self.assertEqual(make.call_args.args[1], str(self.root))
            with patch.object(server, 'agent_folder', return_value='/missing/project'):
                self.assertEqual(self.request({'action': 'start', 'message': 'task', 'worktree': 'feature/tab'})[0], 201)
            self.assertEqual(make.call_args.args[1], str(server.paths.HOME))

    def test_invalid_worktree_requests_do_not_create_or_launch(self):
        with patch.object(agent_tabs.worktrees, 'from_body') as make, patch.object(delegate, 'start') as start:
            for extra in ({'session': '%99'}, {'message': ''}, {'agent': 'shell'},
                          *({'cwd': value} for value in (None, 1, 'relative', str(self.root / 'missing')))):
                with self.subTest(extra=extra):
                    request = dict(action='start', message='task', worktree='feature/tab')
                    request.update(extra)
                    self.assertEqual(self.request(request)[0], 400)
            make.assert_not_called()
            start.assert_not_called()
        self.run.assert_not_called()

    def test_worktree_refusal_is_specific_and_launch_failure_keeps_folder(self):
        request = {'action': 'start', 'agent': 'claude', 'message': 'task', 'worktree': 'feature/tab'}
        with patch.object(agent_tabs.worktrees, 'from_body', side_effect=ValueError('Branch already exists.')):
            self.assertEqual(self.request(request), (400, {'error': 'Branch already exists.'}))
        self.run.assert_not_called()
        made = {'branch': 'feature/tab', 'path': str(self.root)}
        self.run.side_effect = OSError('launch failed')
        with patch.object(agent_tabs.worktrees, 'from_body', return_value=made), \
                patch.object(delegate, 'new_window_after', return_value='%15'):
            status, reply = self.request(request)
        self.assertEqual(status, 503)
        self.assertIn(made['path'], reply['error'])
        self.assertIn('agent did not start: launch failed', reply['error'])
        self.assertTrue(self.root.is_dir())
        self.assertFalse(any('remove' in call.args[0] or 'new-window' in call.args[0]
                             for call in self.run.call_args_list))

    def test_stop_by_worker_removes_pair_or_all(self):
        self.link()
        self.link(reviewer='%14')
        self.assertEqual(self.request({'action': 'stop', 'worker': '%12', 'reviewer': '%13'}),
                         (200, {'stopped': True}))
        self.assertEqual(review_links.reviewed_by(), {'%12': ['%14']})
        self.assertEqual(self.request({'action': 'stop', 'worker': '%12'}), (200, {'stopped': True}))
        self.assertEqual(self.request({'action': 'stop', 'worker': '%12'}), (200, {'stopped': False}))
        self.assertEqual(review_links.reviewed_by(), {})

    def test_hold_and_resume_apply_to_all_worker_links_or_only_the_calling_reviewer(self):
        self.link()
        self.link(reviewer='%14')
        self.assertEqual(self.request(dict(action='hold', worker='%12')), (200, {'held': True}))
        self.assertEqual(review_links.held(), {'%12': ['%13', '%14']})
        self.assertEqual(self.request(dict(action='resume', worker='%12', session='%13')),
                         (200, {'resumed': True}))
        self.assertEqual(review_links.held(), {'%12': ['%14']})
        self.assertEqual(self.request(dict(action='hold', worker='%12', session='%13')),
                         (200, {'held': True}))
        self.assertEqual(review_links.held(), {'%12': ['%13', '%14']})
        self.assertEqual(self.request(dict(action='resume', worker='%12')), (200, {'resumed': True}))
        self.assertEqual(review_links.held(), {})
        self.assertEqual(self.request(dict(action='hold', worker='%12', reviewer='%13')),
                         (200, {'held': True}))
        self.assertEqual(review_links.held(), {'%12': ['%13']})

    def test_hold_and_resume_reject_foreign_or_missing_links(self):
        self.link()
        for action in ('hold', 'resume'):
            for worker, session, selection in (('%12', '%14', {}), ('%12', '%14', {'reviewer': '%13'}),
                                                ('%12', '%12', {'reviewer': '%14'}),
                                                ('%12', '%14', {'reviewer': '%14'}), ('%14', '%14', {})):
                with self.subTest(action=action, worker=worker, session=session, selection=selection):
                    self.assertEqual(self.request(dict(action=action, worker=worker, session=session, **selection)),
                                     (400, {'error': 'That review link is not on this tab.'}))

    def test_link_on_hold_reports_resume_and_stop_ends_it(self):
        self.link()
        pair = dict(worker='%12', reviewer='%13')
        self.assertEqual(self.request(dict(action='hold', **pair)), (200, {'held': True}))
        error = 'That review link is on hold. The worker or reviewer tab can resume it, or you can stop it.'
        self.assertEqual(self.request(dict(action='link', **pair)), (400, {'error': error}))
        self.assertEqual(self.request(pair, path='/mobile/api/review-link', hook=False), (400, {'error': error}))
        self.assertEqual(self.request(dict(action='stop', **pair)), (200, {'stopped': True}))
        self.assertEqual(review_links.reviewed_by(), {})

    def stop_review_at(self, rounds, **state):
        self.link()
        link, = (row for row in json.loads(review_links.FILE.read_text()) if 'reviewer' in row)
        link.update(worker_thread=THREAD, rounds=rounds, **state)
        review_links.FILE.write_text(json.dumps([link]))
        self.assertEqual(self.request({'action': 'stop', 'worker': '%12', 'session': '%13'}),
                         (200, {'stopped': True}))
        self.assertEqual(review_links.reviewed_by(), {})

    def test_stopped_at_the_cap_cannot_link_either_reviewer_or_start_one(self):
        self.stop_review_at(5, paused=True, limit=5, grant_rounds=3)
        for reviewer in ('%13', '%14'):
            with self.subTest(reviewer=reviewer):
                status, reply = self.request({'action': 'link', 'worker': '%12', 'reviewer': reviewer})
                self.assertEqual(status, 400)
                self.assertIn('Mak or the parent', reply['error'])
        status, reply = self.request({'action': 'start', 'review': 'new', 'message': ''})
        self.assertEqual(status, 400)
        self.assertIn('Mak or the parent', reply['error'])
        self.run.assert_not_called()

    def test_review_grant_requires_browser_credentials_and_current_conversation(self):
        self.stop_review_at(5, paused=True, limit=5, grant_rounds=3)
        token = review_links.grantable()['%12']['token']
        payload = {'worker': '%12', 'thread': THREAD, 'token': token}
        path = '/mobile/api/review-grant'
        cookie = {'Cookie': f'{auth.COOKIE}=test-credential'}
        with patch.object(auth, 'MODE', 'token'):
            for headers, status in (({}, 401), (dict(cookie, Origin='https://evil.test'), 403),
                                    (dict(cookie, **{'X-Codex-Mobile': ''}), 403)):
                with self.subTest(status=status, headers=headers):
                    self.assertEqual(self.request(payload, headers, denied=None, path=path, hook=False)[0], status)
            self.fresh.assert_not_called()
            self.assertEqual(self.request(dict(payload, action='grant'), path=agent_tabs.PATH)[0], 400)
            self.assertEqual(self.request(dict(payload, thread=None), cookie, denied=None, path=path, hook=False),
                             (400, {'error': 'The worker conversation changed. Reload and try again.'}))
            self.assertEqual(self.request(dict(payload, token='stale'), cookie, denied=None, path=path, hook=False),
                             (400, {'error': 'The review cap changed. Reload and try again.'}))
            # B1379: a review grant is Mak's decision. An agent header is refused and the grant stays open.
            self.assertEqual(self.request(payload, cookie, denied=None, path=path),
                             (403, {'error': answer_gate.AGENT_MESSAGE}))
            self.assertEqual(review_links.grantable()['%12']['token'], token)
            with patch.object(server, 'review_send') as send:
                self.assertEqual(self.request(payload, cookie, denied=None, path=path, hook=False), (200, {'limit': 7}))
                send.assert_not_called()
            self.assertEqual(self.request(payload, cookie, denied=None, path=path, hook=False)[0], 400)
        self.assertEqual(review_links.grantable(), {})

    def test_relink_below_the_cap_carries_rounds(self):
        self.stop_review_at(1, empty_rounds=2)
        self.entries[0]['thread'] = 'pending-123-1'
        status, reply = self.request({'action': 'link', 'worker': '%12', 'reviewer': '%13'})
        self.assertEqual(status, 400)
        self.assertIn('conversation to load', reply['error'])
        self.entries[0]['thread'] = THREAD
        self.assertEqual(self.request({'action': 'link', 'worker': '%12', 'reviewer': '%13'}),
                         (200, {'linked': True}))
        link, cap = json.loads(review_links.FILE.read_text())
        self.assertEqual(cap['counts'], {review_links._reviewer_key(link): {'rounds': 1, 'empty_rounds': 2}})
        self.assertNotIn('paused', cap)
        self.assertFalse({'rounds', 'empty_rounds', 'paused'} & link.keys())

    def test_unreadable_pause_survives_stop_and_either_agent_relink(self):
        for start in (False, True):
            with self.subTest(start=start):
                review_links.FILE.write_text('[]')
                self.stop_review_at(0, paused=True, unreadable=True)
                if start:
                    self.run.return_value = subprocess.CompletedProcess([], 0, stdout='%15\t\n')
                    with patch.object(delegate, 'new_window_after', return_value='%15'), \
                            patch.object(delegate, 'write_prompt', return_value=self.root / 'prompt'):
                        status, result = self.request({'action': 'start', 'review': 'new', 'message': '',
                                                       'agent': 'claude'})
                    self.assertEqual(status, 201, result)
                    reviewer = '%15'
                else:
                    status, result = self.request({'action': 'link', 'worker': '%12', 'reviewer': '%13'})
                    self.assertEqual(status, 200, result)
                    reviewer = '%13'
                self.assertEqual(review_links.paused(), {'%12': [reviewer]})

    def test_browser_link_resets_a_saved_cap(self):
        for reviewer in ('%13', '%14'):
            with self.subTest(reviewer=reviewer):
                self.stop_review_at(5, paused=True, limit=5, grant_rounds=3)
                self.assertEqual(self.request({'worker': '%12', 'reviewer': reviewer}, path='/mobile/api/review-link', hook=False),
                                 (200, {'linked': True}))
                link, cap = json.loads(review_links.FILE.read_text())
                for row in (link, cap):
                    self.assertFalse({'counts', 'limit', 'grant_rounds', 'paused'} & row.keys())
                self.assertTrue(review_links.remove('%12', reviewer))

    def test_relink_in_a_new_worker_conversation_starts_fresh(self):
        self.stop_review_at(5, paused=True, limit=5, grant_rounds=3)
        self.entries[0]['thread'] = '17b9c72a-a916-46a0-bc10-bc41a8c6249a'
        self.assertEqual(self.request({'action': 'link', 'worker': '%12', 'reviewer': '%13'}),
                         (200, {'linked': True}))
        link, new, old = json.loads(review_links.FILE.read_text())
        self.assertEqual(old['worker_thread'], THREAD)
        self.assertEqual(list(old['counts'].values()), [{'rounds': 5}])
        self.assertEqual(new['worker_thread'], self.entries[0]['thread'])
        self.assertEqual(new['worker_thread'], link['worker_thread'])
        self.assertFalse({'counts', 'limit', 'paused'} & new.keys())

    def test_reviewer_stop_removes_only_its_own_link_with_or_without_reviewer(self):
        for extra in ({}, {'reviewer': '%12'}):
            with self.subTest(extra=extra):
                self.link(worker='%13', reviewer='%12')
                self.link(worker='%13', reviewer='%14')
                self.assertEqual(self.request(dict(action='stop', worker='%13', **extra)), (200, {'stopped': True}))
                self.assertEqual(review_links.reviewed_by(), {'%13': ['%14']})

    def test_foreign_stop_is_rejected_and_preserves_links(self):
        self.link(worker='%13', reviewer='%14')
        for extra in ({}, {'reviewer': '%14'}):
            self.assertEqual(self.request(dict(action='stop', worker='%13', **extra)),
                             (400, {'error': 'That review link is not on this tab.'}))
        for extra in ({'worker': 'bad'}, {'worker': '%13', 'reviewer': None}):
            self.assertEqual(self.request(dict(action='stop', **extra)),
                             (400, {'error': 'Select a tab to stop reviewing.'}))
        self.assertEqual(review_links.reviewed_by(), {'%13': ['%14']})

    def test_only_parent_can_escalate_its_workers_waiting_review(self):
        self.link(worker='%13', reviewer='%14')
        link, = (row for row in json.loads(review_links.FILE.read_text()) if 'reviewer' in row)
        link.update(worker_thread=THREAD, paused=True, rounds=3, parent_stage=dict(pane='%12', thread=THREAD, notice='Fix it.', sent=True))
        review_links.FILE.write_text(json.dumps([link]))
        payload = {'action': 'escalate', 'pane': '%13'}
        error = (400, {'error': 'That tab has no review waiting on this tab.'})
        self.assertEqual(self.request(dict(payload, session='%14')), error)
        self.entries[0]['thread'] = '17b9c72a-a916-46a0-bc10-bc41a8c6249a'
        self.assertEqual(self.request(payload), error)
        self.assertEqual(json.loads(review_links.FILE.read_text()), [link])
        stored_link, cap = review_links._read()
        self.assertEqual(cap['parent_stage'], link['parent_stage'])
        self.entries[0]['thread'] = THREAD
        self.assertEqual(self.request(payload), (200, {'escalated': True}))
        cap.pop('parent_stage')
        self.assertEqual(json.loads(review_links.FILE.read_text()), [stored_link, dict(cap, escalate='Fix it.')])
        self.assertEqual(self.request(payload), error)
        self.run.assert_not_called()

    def test_parent_can_escalate_a_stopped_review_only_in_the_workers_current_thread(self):
        self.entries[2]['thread'] = THREAD
        other_thread = '17b9c72a-a916-46a0-bc10-bc41a8c6249a'
        caps = [dict(worker='%14', worker_thread=thread, saved_at=1, rounds=3, paused=True,
                     parent_stage=dict(pane='%12', thread=THREAD, notice=thread, sent=True))
                for thread in (THREAD, other_thread)]
        review_links.FILE.write_text(json.dumps(caps))
        self.assertEqual(self.request({'action': 'escalate', 'pane': '%14'}), (200, {'escalated': True}))
        current, other = json.loads(review_links.FILE.read_text())
        self.assertEqual(current['escalate'], THREAD)
        self.assertEqual(other['parent_stage'], caps[1]['parent_stage'])

    @patch.object(agent_tabs.helper_tabs, 'read_panes', return_value={})
    def test_list_reports_both_sides_with_names_in_store_order(self, read_panes):
        self.link()
        self.link(reviewer='%14')
        self.link(worker='%13', reviewer='%12')
        self.assertEqual(self.request({'action': 'list'}), (200, {
            'reviewing': [{'pane': '%13', 'name': 'Reviewer', 'held': False}],
            'reviewers': [{'pane': '%13', 'name': 'Reviewer', 'held': False},
                          {'pane': '%14', 'name': 'Second reviewer', 'held': False}], 'tests': [], 'crashed': []}))
        self.assertEqual(self.request({'action': 'list', 'session': '%13'}), (200, {
            'reviewing': [{'pane': '%12', 'name': 'Source', 'held': False}],
            'reviewers': [{'pane': '%12', 'name': 'Source', 'held': False}], 'tests': [], 'crashed': []}))
        self.assertEqual(read_panes.call_count, 2)
        self.assertEqual({call.args[0][1] for call in self.run.call_args_list}, {'list-panes'})

    @patch.object(agent_tabs.helper_tabs, 'read_panes', return_value={})
    def test_list_names_tabs_this_tab_opened_whose_agent_exited(self, _read_panes):
        record = json.dumps(dict(owner_pane='%12', owner_thread=THREAD, sent_at=1, kind='own'))
        rows = {'list-panes': f'%20\t200\t0\tzsh\t\t{record}\tB9 fix\n', '-eo': '1 0 tmux\n200 1 zsh\n'}
        self.run.side_effect = lambda argv, **_kwargs: subprocess.CompletedProcess(argv, 0, rows[argv[1]], '')
        crashed = [{'pane': '%20', 'name': 'B9 fix'}]
        self.assertEqual(self.request({'action': 'list'})[1]['crashed'], crashed)
        self.assertEqual(self.request({'action': 'list', 'session': '%13'})[1]['crashed'], [])
        self.entries[0]['thread'] = '99999999-9999-4999-8999-999999999999'  # the opener changed conversations
        self.assertEqual(self.request({'action': 'list'})[1]['crashed'], [])

    @patch.object(agent_tabs.helper_tabs, 'read_panes', return_value={})
    def test_list_shows_hold_to_both_participants(self, _read_panes):
        self.link()
        self.link(reviewer='%14')
        self.assertEqual(self.request(dict(action='hold', worker='%12', reviewer='%13')), (200, {'held': True}))
        self.assertEqual(self.request({'action': 'list'}), (200, {'reviewing': [], 'reviewers': [
            {'pane': '%13', 'name': 'Reviewer', 'held': True},
            {'pane': '%14', 'name': 'Second reviewer', 'held': False}], 'tests': [], 'crashed': []}))
        self.assertEqual(self.request({'action': 'list', 'session': '%13'}), (200, {
            'reviewing': [{'pane': '%12', 'name': 'Source', 'held': True}], 'reviewers': [], 'tests': [], 'crashed': []}))

    def test_list_shows_only_live_owned_test_tabs_for_all_marks(self):
        self.mock_test_starts()
        caller, claude, codex = self.entries
        codex.update(agent='codex', pane_name='Codex test')
        for entry in self.entries:
            self.mark_test_tab(entry)
        for pane, changes in (('%15', dict(tmux_session='$2')), ('%16', dict(agent='shell')), ('%17', {}), ('%18', {})):
            entry = dict(claude, id=pane) | changes
            if pane != '%18':  # only the record remains for the closed pane
                self.entries.append(entry)
            self.mark_test_tab(entry, owner_pane='%13' if pane == '%17' else caller['id'])
        self.assertEqual(self.request({'action': 'list'}), (200, {'reviewing': [], 'reviewers': [], 'tests': [
            {'pane': '%13', 'name': 'Reviewer', 'agent': 'claude'},
            {'pane': '%14', 'name': 'Codex test', 'agent': 'codex'}], 'crashed': []}))
        self.test_read.assert_called_once_with(self.run)
        self.test_status.assert_not_called()

    def mock_close_probes(self):
        self.enterContext(patch.object(tab_tidy, '_recent_closes', {}))
        for entry in self.entries:
            entry.setdefault('tmux_session', '$1')
            entry.setdefault('pane_pid', 22)
        self.capture = self.enterContext(patch.object(terminal_input, 'capture', return_value='idle'))
        self.draft = self.enterContext(patch.object(terminal_input, '_captured_draft', return_value=[]))
        self.enterContext(patch.object(server, '_web_draft', return_value=''))

        def run(args, **kwargs):
            output = ''
            if args[-1] == '#{pid}:#{start_time}':
                output = '17:30\n'
            elif args[-1] == tab_tidy.helper_close.CLOSE_FORMAT:
                output = f'17:30\t{args[4]}\t$1\t22\n'
            elif args[1] == 'if-shell':
                output = auto_resume._DONE + '\n'
            return subprocess.CompletedProcess(args, 0, output, '')

        self.run.side_effect = run

    def test_working_counts_other_awake_agents_in_the_callers_session(self):
        self.entries[:] = [
            dict(id='%12', agent='codex', tmux_session='$7'),
            dict(id='%13', agent='claude', tmux_session='$7', pane_name='Claude worker', label='Old name'),
            dict(id='%14', agent='codex', tmux_session='$7', agent_name='Codex worker'),
            dict(id='%15', agent='antigravity', tmux_session='$7', label='Antigravity worker'),
            dict(id='%16', agent='claude', tmux_session='$8'),
            dict(id='%17', agent='shell', tmux_session='$7'),
            dict(id='%18', agent='codex', tmux_session='$7', sleeping=True),
            dict(id='%19', agent='claude', tmux_session='$7'),
            dict(id='%20', agent='codex', tmux_session='$7'),
            dict(id='%21', agent='antigravity', tmux_session='$7'),
        ]
        states = {'%13': 'Working', '%14': 'Working', '%15': 'Unknown', '%19': 'Idle',
                  '%20': 'Approval', '%21': 'Input needed'}

        def status(entry):
            self.assertFalse(server.SEND_LOCK.locked())
            return {'state': states[entry['id']]}

        def discover(**_):
            self.assertFalse(server.SEND_LOCK.locked())  # discovery can wait on tmux: never under the write lock
            return self.entries

        with patch.object(server, 'shared_status', side_effect=status) as shared, \
                patch.object(server, 'sessions', side_effect=discover) as sessions:
            self.assertEqual(self.request({'action': 'working'}), (200, {
                'session': '$7',
                'working': [{'pane': '%13', 'name': 'Claude worker', 'agent': 'claude'},
                            {'pane': '%14', 'name': 'Codex worker', 'agent': 'codex'}],
                'unknown': [{'pane': '%15', 'name': 'Antigravity worker', 'agent': 'antigravity'}],
            }))
            self.assertEqual([call.args[0]['id'] for call in shared.call_args_list], list(states))
            sessions.assert_called()
        self.assertEqual(review_links.reviewed_by(), {})
        self.run.assert_not_called()

    def test_name_uses_the_discovered_pane_name_without_the_write_lock(self):
        full = 'x' * 45
        self.entries[1].update(pane_name=full[:40], full_pane_name=full, agent_name='Agent name')

        def discover(**_):
            self.assertFalse(server.SEND_LOCK.locked())
            return self.entries

        with patch.object(server, 'sessions', side_effect=discover) as sessions:
            self.assertEqual(self.request({'action': 'name', 'pane': '%13'}), (200, {'pane': '%13', 'name': full[:40]}))
            sessions.assert_called()
        self.assertIsNone(agent_tabs.link_target(full, self.entries, self.entries[0]))
        self.run.assert_not_called()

    def test_name_falls_back_to_the_agent_name_and_reports_shared_names(self):
        self.entries[0].update(tmux_session='$1', pane_name='Shared')
        self.entries[1].update(tmux_session='$2', pane_name=' Shared ', agent_name=' Agent name ')
        self.entries[2].update(tmux_session='$3', pane_name='Other', agent_name='shared')
        payload = {'action': 'name', 'pane': '%13'}
        self.assertEqual(self.request(payload), (200, {'pane': '%13', 'name': 'Agent name'}))
        self.entries[1]['agent_name'] = ' '
        self.assertEqual(self.request(payload), (200, {'pane': '%13', 'name': None,
                                                       'reason': '2 tabs share the name "Shared"'}))
        self.entries[1]['agent_name'] = 'x' * 81
        self.assertEqual(self.request(payload), (200, {'pane': '%13', 'name': None,
                                                       'reason': 'the name is 81 characters, over 80'}))

    def test_name_refuses_names_that_do_not_reach_the_linker_in_backticks(self):
        payload = {'action': 'name', 'pane': '%13'}
        for name, reason in (
                ('README', '"README" in backticks may open as a file, not a tab'),
                ('notes.md', '"notes.md" in backticks may open as a file, not a tab'),
                ('B12 fix/review', '"B12 fix/review" in backticks may open as a file, not a tab'),
                ('fix`now', 'the name has a backtick, so it cannot sit in backticks'),
                ('%3', 'the name "%3" reads as a pane ID, which links to that pane')):
            with self.subTest(name=name):
                self.entries[1].update(pane_name=name, agent_name='')
                self.assertEqual(self.request(payload), (200, {'pane': '%13', 'name': None, 'reason': reason}))
        self.entries[1].update(pane_name='README', agent_name='Docs review')
        self.assertEqual(self.request(payload), (200, {'pane': '%13', 'name': 'Docs review'}))
        self.entries[1].update(pane_name='B69 review v2.0 notes', agent_name='')  # a space: never a bare file name
        self.assertEqual(self.request(payload), (200, {'pane': '%13', 'name': 'B69 review v2.0 notes'}))

    def test_name_reports_unnamed_own_unknown_and_invalid_panes(self):
        for pane, status, reply in (
                ('%13', 200, {'pane': '%13', 'name': None, 'reason': 'the tab has no name'}),
                ('%12', 200, {'pane': '%12', 'name': None,
                              'reason': 'this is your own tab; Tether does not link a tab in its own chat'}),
                ('%99', 400, {'error': 'No tab %99 in Tether.'}),
                ('13', 400, {'error': 'Choose a pane ID such as %12.'}),
                ('%١٣', 400, {'error': 'Choose a pane ID such as %12.'}),
                (None, 400, {'error': 'Choose a pane ID such as %12.'})):
            with self.subTest(pane=pane):
                self.assertEqual(self.request({'action': 'name', 'pane': pane}), (status, reply))

    def close(self, target='%13', record=None, exists=True, state='Idle', **extra):
        self.status_shared.return_value = {'state': state}
        with patch.object(agent_tabs.helper_tabs, 'load', return_value=(exists, record)), \
                patch.object(agent_tabs.auto_resume, 'forget_pane') as forget:
            result = self.request(dict(action='close', pane=target, **extra))
        return result, forget

    def kills(self):
        return [call.args[0] for call in self.run.call_args_list
                if call.args[0][1] == 'if-shell' and call.args[0][4].startswith("'kill-pane' ")]

    def test_close_by_owner_kills_pane_forgets_resume_and_drops_links(self):
        self.mock_close_probes()
        self.status_shared = self.enterContext(patch.object(server, 'shared_status'))
        self.link(worker='%13', reviewer='%14')
        record = {'owner_pane': '%12', 'owner_thread': THREAD, 'helper_thread': THREAD}
        with patch.object(tab_tidy, 'act', wraps=tab_tidy.act) as tidy:
            result, forget = self.close(record=record)
        self.assertIs(tidy.call_args.kwargs['user_prompt_at'], server.task_user_prompt_at)
        self.assertIs(tidy.call_args.kwargs['last_turn'], server.last_turn)
        self.assertEqual(result, (200, {'closed': '%13'}))
        forget.assert_called_once_with('%13', run=self.run)
        self.assertEqual([args[3:] for args in self.kills()], [[
            '#{==:#{pid}:#{start_time},17:30}', f"'kill-pane' '-t' '%13' ; display-message -p {auto_resume._DONE}",
            'display-message -p ' + auto_resume._OTHER]])
        self.assertEqual(review_links.reviewed_by(), {})

    def test_close_by_owner_accepts_an_idle_vertex_test_tab(self):
        self.mock_close_probes()
        self.status_shared = self.enterContext(patch.object(server, 'shared_status'))
        self.entries[1].update(agent='antigravity', agy_credential=agy_provider.VERTEX)
        record = {'owner_pane': '%12', 'owner_thread': THREAD, 'helper_thread': THREAD,
                  'test': {'agent': 'antigravity'}}
        self.assertEqual(self.close(record=record)[0], (200, {'closed': '%13'}))
        self.assertEqual(len(self.kills()), 1)

    def test_owner_closes_a_helper_without_a_conversation_on_either_first_run_screen(self):
        self.mock_close_probes()
        self.status_shared = self.enterContext(patch.object(server, 'shared_status'))
        target = self.entries[1]
        target.update(thread=None, pending_conversation=True)
        record = dict(owner_pane='%12', owner_thread=THREAD, helper_thread=None, sent_at=1)
        for agent, state, name in (
                ('claude', 'Approval', 'claude_2.1.337_trust/trust_50.ansi'),
                ('codex', 'Input needed', 'codex_0.172.0_command_center/no_thread_120.ansi')):
            with self.subTest(agent=agent):
                target['agent'] = agent
                self.capture.return_value = (Path(__file__).parent / 'fixtures' / name).read_text()
                self.assertEqual(self.close(record=record, state=state)[0], (200, {'closed': '%13'}))
        self.assertEqual(len(self.kills()), 2)
        self.draft.assert_not_called()

    def test_close_reads_the_caller_and_target_from_uncached_discovery(self):
        self.mock_close_probes()
        # The one-second cache still shows the reviewer's old conversation; the fresh read shows a new one.
        self.status_shared = self.enterContext(patch.object(server, 'shared_status'))
        self.link(worker='%13', reviewer='%12')
        self.fresh.return_value = [dict(self.entries[0], thread='3c4a9a50-2c1e-4c5f-9b67-8d1f0e2a7b11'),
                                   *self.entries[1:]]
        with patch.object(server, 'reread_tabs', side_effect=lambda entries, panes: entries):
            result, _ = self.close()
        self.assertEqual(result[0], 400)
        self.assertEqual(self.kills(), [])
        self.fresh.assert_called()
        self.fresh.return_value = self.entries  # the same conversation: the reviewer may close
        self.assertEqual(self.close()[0], (200, {'closed': '%13'}))

    def test_close_by_linked_reviewer_without_owner_record(self):
        self.mock_close_probes()
        self.status_shared = self.enterContext(patch.object(server, 'shared_status'))
        self.link(worker='%13', reviewer='%12')
        result, forget = self.close()
        self.assertEqual(result, (200, {'closed': '%13'}))
        self.assertEqual(len(self.kills()), 1)

    def test_close_refusals_leave_pane_open(self):
        self.mock_close_probes()
        self.status_shared = self.enterContext(patch.object(server, 'shared_status'))
        self.link(worker='%13', reviewer='%12')
        stranger = {'owner_pane': '%14', 'owner_thread': None, 'helper_thread': None}
        cases = [
            (dict(target='%12'), 400, 'run `close --self`'),
            (dict(target='bad'), 400, 'Select a helper tab.'),
            (dict(exists=False), 400, 'That session has ended.'),
            (dict(target='%14', record=stranger), 400, 'not a helper of this tab'),
            (dict(state='Working'), 503, 'That tab is working'),
            (dict(state='Approval'), 503, 'cannot verify this screen'),
            (dict(state='Input needed'), 503, 'cannot verify this screen'),
        ]
        for kwargs, code, text in cases:
            with self.subTest(**kwargs):
                (status, body), forget = self.close(**kwargs)
                self.assertEqual(status, code)
                self.assertIn(text, body['error'])
                forget.assert_not_called()
        self.assertEqual(self.kills(), [])
        self.assertEqual(review_links.reviewed_by(), {'%13': ['%12']})

    def test_close_self_schedules_this_tab_and_kills_nothing_now(self):
        self.status_shared = self.enterContext(patch.object(server, 'shared_status'))
        with patch.object(agent_tabs.self_close, 'schedule', return_value={'closing': '%12', 'when': 'after this reply ends'}) as schedule:
            result = self.request({'action': 'close', 'self': True})
        self.assertEqual(result, (200, {'closing': '%12', 'when': 'after this reply ends'}))
        self.assertEqual(schedule.call_args.args[0]['id'], '%12')
        self.assertEqual(self.kills(), [])

    def test_close_self_watch_takes_the_send_lock_after_the_request(self):
        # B577 round 12: the route's lock is a one-use bound pane_write; the watcher needs the Lock behind it.
        self.enterContext(patch.object(server, 'shared_status', return_value={'state': 'Idle'}))
        jobs = []

        class Deferred:
            def __init__(self, target, **_kwargs):
                self.target = target

            def start(self):
                jobs.append(self.target)

        import self_close
        import undo
        self.enterContext(patch.object(self_close, 'FILE', self.root / 'self-close.json'))
        self.enterContext(patch.object(self_close.threading, 'Thread', Deferred))
        self.enterContext(patch.object(self_close, 'POLL', 0))
        self.enterContext(patch.object(self_close, 'STEADY', 0))
        self.enterContext(patch.object(undo, 'capture_safe', return_value=None))
        close = self.enterContext(patch.object(undo, 'close_tab'))
        watched = []
        real_watch = self_close.watch
        self.enterContext(patch.object(self_close, 'watch',
                                       side_effect=lambda *a, **k: watched.append(real_watch(*a, **k)) or watched[-1]))
        for body in ({'action': 'close', 'self': True}, {'action': 'close', 'self': True, 'thread': THREAD}):
            with self.subTest(body=body):
                jobs.clear(), watched.clear(), close.reset_mock()
                self.assertEqual(self.request(body), (200, {'closing': '%12', 'when': 'after this reply ends'}))
                self.assertFalse(server.SEND_LOCK.locked())
                self.assertEqual(len(jobs), 1)
                jobs[0]()  # the watcher thread, after the request ended
                self.assertEqual(watched, ['closed'])
                self.assertEqual(close.call_args.args[0], '%12')
                self.assertFalse(server.SEND_LOCK.locked())

    def test_close_by_owner_after_thread_change_is_stale(self):
        self.status_shared = self.enterContext(patch.object(server, 'shared_status'))
        record = {'owner_pane': '%12', 'owner_thread': 'another-thread', 'helper_thread': None}
        (status, body), forget = self.close(record=record)
        self.assertEqual(status, 503)
        self.assertIn('changed conversations', body['error'])
        self.assertEqual(self.kills(), [])

    def test_success_invalidates_session_cache(self):
        self.assertIn(agent_tabs.PATH, server.TMUX_WRITES)
        handler = object.__new__(server.Handler)
        handler.path, handler.command = agent_tabs.PATH, 'POST'
        handler.wfile = io.BytesIO()
        handler.send_response, handler.send_header, handler.end_headers = Mock(), Mock(), Mock()
        with patch.object(server, 'forget_sessions') as forget:
            handler.respond(201, {'pane': '%15', 'name': 'task'})
        forget.assert_called_once_with()


class CLITests(unittest.TestCase):
    def test_antigravity_start_works_with_and_without_test_and_never_sends_a_credential(self):
        non_test = cli.arguments(['start', '--agent', 'antigravity', '--model', 'gemini-4-neon-high', 'Task'])
        self.assertEqual(non_test, {'action': 'start', 'agent': 'antigravity', 'model': 'gemini-4-neon-high',
                                    'message': 'Task', 'context': False, 'review': False})
        self.assertNotIn('credential', non_test)
        self.assertEqual(cli.arguments(['start', '--test', '--agent', 'antigravity', '--model', 'vertex-model', 'Task']),
                         {'action': 'start', 'test': True, 'agent': 'antigravity', 'model': 'vertex-model',
                          'message': 'Task', 'context': False, 'review': False})

    def test_dismiss_only_takes_a_pane(self):
        self.assertEqual(cli.arguments(['dismiss', '--pane', '%13']), {'action': 'dismiss', 'pane': '%13'})
        for args in ([], ['--pane', '%13', '2'], ['--pane', '%13', '--choice', '2']):
            with self.subTest(args=args), self.assertRaises(ValueError):
                cli.arguments(['dismiss', *args])

    def test_hold_and_resume_require_worker_and_pass_optional_reviewer(self):
        for action in ('hold', 'resume'):
            with self.subTest(action=action):
                with self.assertRaisesRegex(ValueError, r'arguments are required: --worker'):
                    cli.arguments([action, '--reviewer', '%13'])
                self.assertEqual(cli.arguments([action, '--worker', '%12']),
                                 {'action': action, 'worker': '%12'})
                self.assertEqual(cli.main([action, '--worker', '%12', '--reviewer', '%13']), 0)
                self.assertEqual(self.payload(), {'action': action, 'worker': '%12', 'reviewer': '%13',
                                                  'session': '%12'})

    def test_done_requires_self_and_uses_the_default_timeout(self):
        self.assertEqual(cli.arguments(['done', '--self']), {'action': 'done', 'self': True})
        with self.assertRaisesRegex(ValueError, r'arguments are required: --self'):
            cli.arguments(['done'])
        self.assertEqual(cli.main(['done', '--self']), 0)
        self.assertEqual(self.payload(), {'action': 'done', 'self': True, 'session': '%12'})
        self.assertEqual(self.opener.open.call_args.kwargs, {'timeout': 30})

    def test_start_passes_placement_owner(self):
        for owner in ('self', '%13'):
            with self.subTest(owner=owner):
                self.assertEqual(cli.arguments(['start', '--owner', owner, 'Task'])['owner'], owner)
        self.assertNotIn('owner', cli.arguments(['start', 'Task']))

    def test_start_passes_test_and_accepts_this_tab_as_explicit_owner(self):
        self.assertEqual(cli.main(['start', '--test', '--agent', 'claude', '--owner', '%12', 'task']), 0)
        self.assertEqual(self.payload(), dict(action='start', session='%12', message='task', review=False,
                                             context=False, agent='claude', owner='%12', test=True))
        self.assertNotIn('test', cli.arguments(['start', 'task']))
        self.assertEqual(self.opener.open.call_args.kwargs, {'timeout': 60})  # a reuse is a guarded send, like send

    def test_start_test_refuses_conflicting_flags_and_requires_a_task(self):
        for flag, values in (('--reviews-me', []), ('--review-it', []), ('--role', ['advisor']),
                             ('--worktree', ['']), ('--context', []), ('--owner', ['%13']), ('--owner', ['self'])):
            with self.subTest(flag=flag, values=values), self.assertRaises(ValueError) as error:
                cli.arguments(['start', '--test', flag, *values, 'task'])
            self.assertEqual(str(error.exception), f'--test cannot be used with {flag}.')
        with self.assertRaisesRegex(ValueError, 'a task is required'):
            cli.arguments(['start', '--test'])
        self.opener.open.assert_not_called()

    def test_worktree_body_is_unchanged_and_uses_long_timeout(self):
        for branch in ('feature/foo', ' feature/foo ', ''):
            with self.subTest(branch=branch):
                self.assertEqual(cli.main(['start', '--worktree', branch, 'task']), 0)
                self.assertEqual(self.payload()['worktree'], branch)
                self.assertEqual(self.opener.open.call_args.kwargs, {'timeout': cli.WORKTREE_TIMEOUT})

    def test_worktree_dependency_summaries_keep_stdout_json(self):
        response = {'pane': '%13', 'name': 'task', 'worktree': {'branch': 'feature/foo', 'deps': [
            {'dir': '.', 'status': 'linked', 'hint': '',
             'detail': '✓ Lockfile passes supply-chain policies (verified 2h ago)\nAlready up to date'},
            {'dir': 'web', 'status': 'linked',
             'hint': 'Install scripts did not run. Run `pnpm install --frozen-lockfile` in web if the project needs them.',
             'detail': 'Install scripts did not run. Run `pnpm install --frozen-lockfile` in web if the project needs them.\nlog line'},
            {'dir': 'ui', 'status': 'cold', 'detail': 'Run `pnpm install --frozen-lockfile`.\nlog line'},
            {'dir': 'api', 'status': 'skipped', 'detail': 'uv is not on PATH'},
        ]}}
        self.opener.open.return_value.__enter__.return_value.read.return_value = json.dumps(response).encode()

        self.assertEqual(cli.main(['start', '--worktree', 'feature/foo', 'task']), 0)
        self.assertEqual(json.loads(self.stdout.getvalue()), response)
        self.assertEqual(self.stderr.getvalue().splitlines(), [
            'Worktree dependencies in "web": linked. Install scripts did not run. '
            'Run `pnpm install --frozen-lockfile` in web if the project needs them.',
            'Worktree dependencies in "ui": cold. Run `pnpm install --frozen-lockfile`.',
            'Worktree dependencies in "api": skipped. uv is not on PATH',
        ])

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {'TMUX_PANE': '%12', 'MOBILE_TMUX_PORT': '12345'}))
        self.stdout = self.enterContext(patch.object(sys, 'stdout', new_callable=io.StringIO))
        self.stderr = self.enterContext(patch.object(sys, 'stderr', new_callable=io.StringIO))
        self.token = self.enterContext(patch.object(auth, 'TOKEN_FILE'))
        self.token.read_text.return_value = 'test-secret\n'
        self.credential = self.enterContext(patch.object(auth, 'session_value', return_value='derived-credential'))
        self.enterContext(patch.object(cli, 'install_settings', return_value={'port': 23456, 'ask_bridge': False}))
        self.opener = MagicMock()
        self.build = self.enterContext(patch.object(cli, 'build_opener', return_value=self.opener))
        self.opener.open.return_value.__enter__.return_value.read.return_value = b'{"pane": "%13", "name": "task"}'

    def payload(self):
        return json.loads(self.opener.open.call_args.args[0].data)

    def test_start_passes_helper_role(self):
        with patch('sys.stdin', io.StringIO('Which option?')):
            self.assertEqual(cli.main(['start', '--agent', 'claude', '--role', 'second-advisor', '-']), 0)
        self.assertEqual(self.payload()['role'], 'second-advisor')

    def test_start_maps_arguments_and_uses_read_only_hook_credentials_without_proxy(self):
        self.assertEqual(cli.main(['start', '--agent', 'codex', '--review-it', '--context',
                                   '--name', 'Name', '--cwd', 'relative', 'task']), 0)
        request = self.opener.open.call_args.args[0]
        self.assertEqual(request.full_url, 'http://127.0.0.1:12345/mobile/api/agent-tab')
        self.assertEqual(self.payload(), dict(action='start', session='%12', message='task', review='source',
                                             context=True, agent='codex', name='Name', cwd=os.path.abspath('relative')))
        for name, value in (('Origin', 'http://127.0.0.1:12345'), ('Content-type', 'application/json'),
                            ('X-codex-mobile', '1'), ('X-tether-hook', 'derived-credential'),
                            ('X-tether-client', 'agent-cli'), ('X-tether-pane', '%12'),
                            ('Cookie', auth.COOKIE + '=derived-credential')):
            self.assertEqual(request.get_header(name), value)
        self.assertEqual(self.opener.open.call_args.kwargs, {'timeout': 60})
        self.assertEqual(self.build.call_args.args[0].proxies, {})
        self.token.read_text.assert_called_once_with()
        self.credential.assert_called_once_with('test-secret')
        self.assertEqual(self.stdout.getvalue(), '{"pane": "%13", "name": "task"}\n')
        self.assertEqual(self.stderr.getvalue(), '')

    def test_start_passes_model_and_effort_to_delegate(self):
        self.assertEqual(cli.main(['start', '--reviews-me', '--agent', 'claude', '--model', 'opus',
                                   '--effort', 'high']), 0)
        self.assertEqual(self.payload(), dict(action='start', session='%12', message='', review='new',
                                             context=False, agent='claude', model='opus', effort='high'))

    def test_reviews_me_allows_omitted_task_and_stdin_maps_to_message(self):
        self.assertEqual(cli.main(['start', '--reviews-me']), 0)
        self.assertEqual(self.payload(), dict(action='start', session='%12', message='', review='new', context=False))
        with patch.object(sys, 'stdin', io.StringIO('Task from stdin\n')):
            self.assertEqual(cli.main(['start', '-']), 0)
        self.assertEqual(self.payload()['message'], 'Task from stdin\n')

    def test_stop_and_list_and_settings_port(self):
        with patch.dict(os.environ, {'MOBILE_TMUX_PORT': ''}):
            self.assertEqual(cli.main(['stop', '--worker', '%13', '--reviewer', '%12']), 0)
        self.assertEqual(self.opener.open.call_args.args[0].full_url, 'http://127.0.0.1:23456/mobile/api/agent-tab')
        self.assertEqual(self.payload(), dict(action='stop', session='%12', worker='%13', reviewer='%12'))
        self.assertEqual(cli.main(['stop', '--worker', '%13']), 0)
        self.assertNotIn('reviewer', self.payload())
        self.assertEqual(cli.main(['list']), 0)
        self.assertEqual(self.payload(), dict(action='list', session='%12'))

    def test_close_builds_pane_body(self):
        self.assertEqual(cli.main(['close', '--pane', '%13']), 0)
        self.assertEqual(self.payload(), dict(action='close', session='%12', pane='%13'))

    def test_escalate_builds_pane_body(self):
        self.assertEqual(cli.main(['escalate', '--pane', '%13']), 0)
        self.assertEqual(self.payload(), dict(action='escalate', session='%12', pane='%13'))

    def test_name_prints_only_the_name_on_success(self):
        self.assertEqual(cli.main(['name', '--pane', '%13']), 0)
        self.assertEqual(self.payload(), dict(action='name', session='%12', pane='%13'))
        self.assertEqual(self.stdout.getvalue(), 'task\n')
        self.assertEqual(self.stderr.getvalue(), '')

    def test_name_prints_explanation_to_stdout_when_no_name_links(self):
        response = self.opener.open.return_value.__enter__.return_value
        response.read.return_value = b'{"pane": "%13", "name": null, "reason": "the tab has no name"}'
        self.assertEqual(cli.main(['name', '--pane', '%13']), 1)
        self.assertEqual(self.stdout.getvalue(),
                         'No linkable name for %13: the tab has no name. Describe the tab in words instead.\n')
        self.assertEqual(self.stderr.getvalue(), '')

    def test_link_builds_pair_body(self):
        self.assertEqual(cli.main(['link', '--worker', '%13', '--reviewer', '%12']), 0)
        self.assertEqual(self.payload(), dict(action='link', session='%12', worker='%13', reviewer='%12'))

    def test_missing_tmux_pane_never_opens_connection(self):
        with patch.dict(os.environ, {'TMUX_PANE': ''}):
            self.assertEqual(cli.main(['list']), 1)
        self.assertEqual(self.stderr.getvalue(), 'Run this inside a Tether tab.\n')
        self.opener.open.assert_not_called()
        self.token.read_text.assert_not_called()

    def test_invalid_arguments_return_one_with_tab_error(self):
        for args in (['start'], ['start', '--review-it'], ['start', '--review-it', '--reviews-me'],
                     ['start', '--agent', 'shell', 'task'], ['stop'], ['link'],
                     ['link', '--worker', '%12'], ['link', '--reviewer', '%13'], ['name'], ['unknown']):
            with self.subTest(args=args):
                self.stderr.seek(0)
                self.stderr.truncate()
                self.assertEqual(cli.main(args), 1)
                self.assertTrue(self.stderr.getvalue().startswith('Tether tab error: '))
        self.opener.open.assert_not_called()

    def test_http_errors_print_server_text_or_code_and_never_credentials(self):
        for response, expected in ((b'{"error": "That session has ended."}', 'That session has ended.'),
                                   (b'not-json', '403'), (b'{}', '403'), (b'[]', '403')):
            with self.subTest(response=response):
                self.stderr.seek(0)
                self.stderr.truncate()
                self.opener.open.side_effect = HTTPError('http://localhost', 403, 'Forbidden', {}, io.BytesIO(response))
                self.assertEqual(cli.main(['list']), 1)
                self.assertEqual(self.stderr.getvalue(), f'Tether tab error: {expected}\n')

    def test_connection_and_local_config_errors_do_not_print_secrets(self):
        for error in (URLError('sensitive detail'), OSError('sensitive detail')):
            self.opener.open.side_effect = error
            self.assertEqual(cli.main(['list']), 1)
        self.assertNotIn('sensitive detail', self.stderr.getvalue())
        self.opener.open.reset_mock()
        self.token.read_text.side_effect = FileNotFoundError('sensitive path')
        self.assertEqual(cli.main(['list']), 1)
        self.opener.open.assert_not_called()
        self.assertNotIn('sensitive path', self.stderr.getvalue())

    def test_script_runs_by_absolute_path_from_another_folder(self):
        # No pane means this subprocess cannot contact a server or control tmux.
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run([sys.executable, str(Path(cli.__file__).resolve()), 'list'], cwd=directory,
                                    env=dict(os.environ, TMUX_PANE=''), text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, 'Run this inside a Tether tab.\n')


if __name__ == '__main__':
    unittest.main()

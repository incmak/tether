"""B1372: close sweeps and guarded closes must not end Claude tabs with running background work or unreadable registries."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import agents
import auto_resume
import groups
import groups_api
import helper_close
import helper_tabs
import paths
import restart_tab
import review_links
import self_close
import server
import side_question
import sleep_tabs
import tab_tidy
import task_tree
import task_tree_api
import task_tree_close
import terminal_input as terminal
import undo
import undo_store
from test_task_tree import FakeTmux, chat, owner


FIXTURES = Path(__file__).parent / 'fixtures'
BTW_DONE = (FIXTURES / 'claude_btw_answer.txt').read_text(encoding='utf-8')
BG_WAIT_DIR = FIXTURES / 'claude_2.1.346_bg_wait'
BG_REGISTRY = json.loads((BG_WAIT_DIR / 'registry.json').read_text(encoding='utf-8'))
THREAD = BG_REGISTRY['sessionId']


class BackgroundCloseGuardTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'HOME', self.folder))
        self.enterContext(patch.object(agents, 'HOME', self.folder))
        self.enterContext(patch.object(paths, 'CACHE', self.folder / 'cache'))
        self.enterContext(patch.dict('os.environ', MOBILE_TMUX_CACHE=str(self.folder / 'cache')))
        self.registry = self.folder / '.claude/sessions/4242.json'
        self.registry.parent.mkdir(parents=True, exist_ok=True)
        self.entry = {
            'id': '%42', 'agent': 'claude', 'thread': THREAD, 'tmux_session': '$1',
            'pane_pid': 100, 'pane_start': '100', 'owner_pid': 4242, 'process_start': '4242',
            'writable': True, 'registry': str(self.registry), 'pane_name': 'Worker',
        }
        self.run = Mock(side_effect=AssertionError('status read must not call tmux'))
        self.enterContext(patch.object(terminal, 'capture_quota_notices'))
        self.enterContext(patch.object(terminal, 'attention', return_value=None))
        self.enterContext(patch.object(terminal.prompt_actions, 'panel', return_value=None))
        self.enterContext(patch.object(terminal, 'suggestion', return_value=''))

    def write_registry(self, status, **extra):
        data = dict(BG_REGISTRY, pid=4242, status=status, **extra)
        self.registry.write_text(json.dumps(data), encoding='utf-8')
        return data

    def live(self, screen='', entry=None):
        return terminal._live_status(entry or self.entry, self.run, screen)

    def test_shell_and_monitor_registries_keep_idle_display_and_set_close_hold(self):
        for reg_status in ('shell', 'monitor'):
            with self.subTest(reg_status=reg_status):
                self.write_registry(reg_status)
                status = self.live()
                self.assertEqual(status['state'], 'Idle')
                self.assertEqual(status['closeHold'], 'background')
                # Tab-list display stays idle; close guard refuses.
                self.assertEqual(task_tree.state(status), 'idle')
                self.assertIs(helper_close.has_background_work(status, self.entry), True)
                self.assertEqual(helper_close.close_bucket(status, self.entry), 'working')
                self.assertIs(helper_close.is_quiet(status, self.entry), False)
        # Returning to idle clears the hold.
        self.write_registry('idle')
        status = self.live()
        self.assertEqual(status, {'state': 'Idle', 'approval': None})
        self.assertIs(helper_close.has_background_work(status, self.entry), False)
        self.assertEqual(helper_close.close_bucket(status, self.entry), 'idle')
        self.assertIs(helper_close.is_quiet(status, self.entry), True)

    def test_background_tasks_footer_label_holds_the_tab(self):
        status = {'tasks': ['2 background tasks', '↓ to manage']}  # B1707: a shell and an agent run
        self.assertEqual(helper_close.background_work_hold(status), 'background')

    def test_unreadable_registry_fails_closed_at_status_and_discovery(self):
        for bad in (None, '{not json', '[]', '123'):
            with self.subTest(bad=bad):
                if bad is None:
                    self.registry.unlink(missing_ok=True)
                else:
                    self.registry.write_text(bad, encoding='utf-8')
                status = self.live()
                self.assertEqual(status['state'], 'Idle')
                self.assertEqual(status['closeHold'], 'unreadable')
                self.assertEqual(helper_close.background_work_hold(status, self.entry), 'unreadable')
                self.assertIs(helper_close.is_quiet(status, self.entry), False)

        # Discovery drops an unreadable registry into a pending entry and flags registry_unreadable.
        self.registry.write_text('{broken', encoding='utf-8')
        processes = {100: (1, 'zsh'), 4242: (100, 'claude')}
        tmux = Mock(return_value=subprocess.CompletedProcess([], 0, '%42\t$1\twork\t0.0\t100\t/work\n'))
        with patch.object(agents.pane_view, 'zoom_repair_all'), \
                patch.object(agents.procinfo, 'table', return_value=processes), \
                patch.object(agents, 'process_start', side_effect=str), \
                patch.object(agents, 'codex_database', return_value=Mock(close=lambda: None)):
            discovered, = agents.discover({}, tmux)
        self.assertTrue(discovered.get('pending_conversation'))
        self.assertTrue(discovered.get('registry_unreadable'))
        status = self.live('', discovered)
        self.assertEqual(status['closeHold'], 'unreadable')
        self.assertIs(helper_close.quiet(discovered, lambda _: status, self.run), False)

        # Even without registry_unreadable on a pending entry, fallback checks ~/.claude/sessions/<pid>.json.
        pending_without_flag = dict(discovered)
        pending_without_flag.pop('registry_unreadable', None)
        status = self.live('', pending_without_flag)
        self.assertEqual(status['closeHold'], 'unreadable')

        # Clean brand-new Claude with no registry file yet is not marked unreadable.
        self.registry.unlink()
        with patch.object(agents.pane_view, 'zoom_repair_all'), \
                patch.object(agents.procinfo, 'table', return_value=processes), \
                patch.object(agents, 'process_start', side_effect=str), \
                patch.object(agents, 'codex_database', return_value=Mock(close=lambda: None)):
            fresh_pending, = agents.discover({}, tmux)
        self.assertNotIn('registry_unreadable', fresh_pending)
        self.assertNotIn('closeHold', self.live('', fresh_pending))

    def test_gap2_btw_with_dropped_registry_refuses_orphan_sweep(self):
        entry = dict(self.entry, registry=None, owner_pid=None, transcript=str(self.folder / 'pending.jsonl'))
        status = self.live(BTW_DONE, entry)
        self.assertEqual(status['state'], 'Idle')
        self.assertEqual(status['closeHold'], 'unreadable')
        self.assertIs(helper_close.quiet(entry, lambda _: status, self.run), False)

    def test_footer_task_counts_hold_without_holding_plain_esc_hint(self):
        for tasks, expected in (
                (['1 shell', '↓ to manage'], True),
                (['1 monitor', '↓ to manage'], True),
                (['2 shells, 1 monitor'], True),
                (['1 local agent'], True),
                (['1 background agent'], True),
                (['esc to interrupt'], False),
                (['↓ to manage'], False),
                ([], False)):
            with self.subTest(tasks=tasks):
                self.assertIs(helper_close.has_background_work({'state': 'Idle', 'tasks': tasks}), expected)

    def test_gap1_close_matching_pane_refuses_confirmed_working_bucket_with_background_work(self):
        for label, status in (
                ('background agent wait', {'state': 'Working', 'approval': None, 'backgroundWait': True}),
                ('background shell', {'state': 'Idle', 'approval': None, 'closeHold': 'background'}),
                ('background monitor footer', {'state': 'Idle', 'approval': None, 'tasks': ['1 monitor']}),
                ('unreadable registry', {'state': 'Idle', 'approval': None, 'closeHold': 'unreadable'})):
            with self.subTest(label=label):
                tmux = Mock(return_value=subprocess.CompletedProcess([], 0, 'srv\t%42\t$1\t100\n'))
                with patch.object(groups, 'closing', lambda *a, **k: contextlib.nullcontext()), \
                        patch.object(auto_resume, 'forget_pane'), \
                        patch.object(auto_resume, '_bound', side_effect=lambda run, server: run), \
                        patch.object(review_links, 'close'), \
                        patch.object(helper_tabs, 'verified_thread', return_value=THREAD):
                    bucket = helper_close.close_bucket(status, self.entry)
                    self.assertEqual(bucket, 'working')
                    with self.assertRaises(helper_close.BackgroundWork):
                        helper_close.close_matching_pane(
                            '%42', tmux, expected=helper_close.close_identity(self.entry), bucket=bucket,
                            server='srv', fresh=lambda: [self.entry], status=lambda _: status)
                self.assertFalse(any('kill-pane' in call.args[0] for call in tmux.call_args_list))

    def test_gap1_groups_and_task_tree_close_refuse_background_work_with_reason(self):
        self.write_registry('idle')
        root = chat(1, pane_name='Root', group='g00000001', agent='claude', registry=str(self.registry))
        helper = chat(2, pane_name='Shell worker', group='g00000001', agent='claude', registry=str(self.registry))
        entries = [root, helper]
        run = FakeTmux(entries)
        run.set_record('%2', owner(root, kind='helper'))
        states = {
            '%1': {'state': 'Idle', 'approval': None},
            '%2': {'state': 'Idle', 'approval': None, 'closeHold': 'background'},
        }

        def tree_factory():
            return task_tree_api.Tree(entries, run, lambda entry: states[entry['id']],
                                      lambda *_: None, lambda _: set(), fresh_entries=lambda: entries)

        with patch.object(groups, 'closing', return_value=contextlib.nullcontext()), \
                patch.object(auto_resume, 'forget_pane'), \
                patch.object(review_links, 'close'), \
                patch('audit.record'), \
                patch.object(task_tree_api.undo, 'capture', return_value=None):
            plan = task_tree_api.close_plan('%1', tree_factory())
            self.assertEqual(plan['idle'], [])
            self.assertEqual([item['pane'] for item in plan['working']], ['%2'])
            # Selecting the helper with background work refuses with the real refusal reason (not CLOSE_CHANGED).
            body = {'pane': '%1', 'thread': root['thread'], 'plan': plan['plan'],
                    'close_idle': [], 'close_also': ['%2']}
            with self.assertRaises(helper_close.BackgroundWork) as ctx:
                task_tree_api.close(body, tree_factory())
            self.assertIn('background work', str(ctx.exception))
            self.assertNotEqual(str(ctx.exception), task_tree_api.CLOSE_CHANGED)
            self.assertEqual(run.writes, [])

            # Closing only the idle root keeps (detaches) the helper with background work!
            body_keep = {'pane': '%1', 'thread': root['thread'], 'plan': plan['plan'],
                         'close_idle': [], 'close_also': []}
            res = task_tree_api.close(body_keep, tree_factory())
            self.assertEqual(res['closed'], ['%1'])
            self.assertEqual(res['kept'], ['%2'])

        # Stack close refuses with 409 and reason even when client confirms bucket='working'.
        root2 = chat(10, pane_name='Bg tab', group='g00000001', agent='claude', registry=str(self.registry))
        run2 = FakeTmux([root2])
        run2.rows['%10'].update({'@group': 'g00000001', 'pane_pid': '100', 'pane_dead': '0'})
        stack_list = json.dumps([{'id': 'g00000001', 'name': 'Work', 'project': ''}])
        orig_call = run2.__call__

        def stack_tmux(cmd, **kw):
            if cmd[-1] == '#{session_id}\t#{session_name}\t#{@groups}':
                return subprocess.CompletedProcess(cmd, 0, stdout=f'$1\tTether\t{stack_list}\n')
            return orig_call(cmd, **kw)

        for bucket in ('idle', 'working'):
            with self.subTest(bucket=bucket), \
                    patch.object(groups, 'starting', return_value=False), \
                    patch.object(groups, 'closing', return_value=contextlib.nullcontext()):
                with self.assertRaises(groups.GroupError) as exc:
                    groups_api._close(
                        '$1', 'g00000001',
                        {'panes': [{'pane': '%10', 'thread': root2['thread'], 'bucket': bucket}]},
                        lambda: [root2], stack_tmux,
                        lambda _: {'state': 'Idle', 'closeHold': 'background'})
                self.assertEqual(exc.exception.status, 409)
                self.assertIn('background work', str(exc.exception))
                self.assertEqual(run2.writes, [])

    def test_tab_tidy_done_sweep_sleep_and_restart_refuse_background_shell_and_unreadable(self):
        for hold, snippet in (('background', 'background work'), ('unreadable', 'could not confirm')):
            status = {'state': 'Idle', 'approval': None, 'closeHold': hold}
            with self.subTest(hold=hold):
                # tab_tidy
                with self.assertRaises(RuntimeError) as exc:
                    tab_tidy.close_case(self.entry, status, '', None, Mock(), server=None, role='owner',
                                        timeline=None, last_turn=None, user_prompt_at=None,
                                        watching=lambda _: False, version=None)
                self.assertIn(snippet, str(exc.exception))

                # task_tree_close Done sweep
                root = chat(1, pane_name='B1372 Done', agent='claude')
                run = FakeTmux([root])
                tree = task_tree_api.Tree([root], run, lambda _: status, lambda *_: None, lambda _: set())
                closer = task_tree_close.Closer(now=lambda: 100.0)
                self.assertIsNone(closer._signature('%1', tree, {'B1372'}, lambda _: 0, lambda _: 1, lambda _: (False, 0)))

                # sleep_tabs
                blockers = list(sleep_tabs._status_blockers(status))
                self.assertIn('tasks' if hold == 'background' else 'busy', blockers)

                # restart_tab
                with patch.object(restart_tab.tmux_merge, 'restart_info',
                                  return_value={'project': '0123456789ab', 'session': 's'}), \
                        patch.object(restart_tab.terminal_input, 'verify'), \
                        patch.object(restart_tab.terminal_input, 'live_status', return_value=status), \
                        patch.object(restart_tab.sleep_state, 'check_thread_owner'), \
                        patch.object(restart_tab.sleep_state, 'check_thread'):
                    with self.assertRaises(restart_tab.Refused) as ref:
                        restart_tab.restart(
                            {'pane': '%42', 'thread': THREAD, 'project': '0123456789ab', 'session': 's'},
                            sessions=lambda: [self.entry], forget_sessions=lambda: None, run=Mock())
                    self.assertEqual(ref.exception.status, 409)

        # sleep_tabs._bounded_binding also checks raw registry status 'shell' and 'monitor'.
        for reg_status in ('shell', 'monitor'):
            with self.subTest(bounded_binding=reg_status):
                self.write_registry(reg_status)
                with patch.object(sleep_tabs.procinfo, 'comm', return_value='claude'), \
                        patch.object(sleep_tabs.procinfo, 'start_ticks', return_value='4242'):
                    with self.assertRaises(sleep_tabs.Refused) as refused:
                        sleep_tabs._bounded_binding(self.entry, lambda: None)
                    self.assertEqual(str(refused.exception), sleep_tabs._reason('tasks'))

    def test_gap3_self_close_rechecks_inside_close_pane_before_kill(self):
        tmux_calls = []

        def fake_tmux(cmd, **_):
            tmux_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, '', '')

        busy = {'now': False}

        @contextlib.contextmanager
        def start_work_during_closing(*_a, **_k):
            busy['now'] = True
            yield

        quiet_status = {'state': 'Idle', 'approval': None}
        bg_status = {'state': 'Idle', 'approval': None, 'closeHold': 'background'}
        current = lambda: bg_status if busy['now'] else quiet_status

        with patch.object(groups, 'closing', start_work_during_closing), \
                patch.object(auto_resume, 'forget_pane') as forget, \
                patch.object(review_links, 'close'):
            with self.assertRaises(helper_tabs.Stale):
                self_close._kill_guard(
                    '%42', fake_tmux, {}, lambda: False,
                    still_quiet=lambda: helper_close.is_quiet(current(), self.entry))()
        self.assertFalse(any('kill-pane' in cmd for cmd in tmux_calls))
        forget.assert_not_called()

    def test_gap4_friday_if_idle_rechecks_right_before_kill_while_explicit_close_still_works(self):
        killed = []

        def run_tmux(argv, **_):
            if argv[1] == 'list-panes':
                return subprocess.CompletedProcess(argv, 0, '%42\t\n', '')
            if argv[1] == 'kill-pane':
                killed.append(argv[-1])
            if argv[-1] == '#{pid}:#{start_time}':
                return subprocess.CompletedProcess(argv, 0, '10:20\n', '')
            return subprocess.CompletedProcess(argv, 0, '', '')

        def do_delete(body, status_fn, capture_fn=lambda *a, **k: None):
            handler = object.__new__(server.Handler)
            handler.command, handler.path = 'DELETE', '/mobile/api/session'
            encoded = json.dumps(body).encode()
            handler.rfile, handler.wfile = io.BytesIO(encoded), io.BytesIO()
            handler.headers = {'Host': 'phone.test', 'Origin': 'http://phone.test', 'X-Codex-Mobile': '1',
                               'X-Tether-Client': 'web', 'Content-Length': str(len(encoded))}
            handler.deny = Mock(return_value=False)
            handler.respond = Mock()
            proxy = Mock()
            proxy.state.return_value = {'asks': []}
            with patch.object(server.subprocess, 'run', run_tmux), \
                    patch.object(server, 'current_sessions', lambda: [self.entry]), \
                    patch.object(server, 'forget_sessions'), \
                    patch.object(server, 'fresh_status', side_effect=status_fn), \
                    patch.object(server.attention.STORE, 'ask', return_value=None), \
                    patch.object(server.review_links, 'escalated', return_value=set()), \
                    patch.object(server.browser_cdp, 'PROXY', proxy), \
                    patch.object(server.undo, 'capture_safe', side_effect=capture_fn), \
                    patch.object(server.auto_resume, 'forget_pane'), \
                    patch.object(server.groups, 'closing', lambda *a, **k: contextlib.nullcontext()):
                handler.do_DELETE()
            return handler.respond.call_args.args

        # Background shell at first check -> 409 with reason.
        code, reply = do_delete({'pane': '%42', 'thread': THREAD, 'if_idle': True},
                                lambda _: {'state': 'Idle', 'closeHold': 'background'})
        self.assertEqual(code, 409)
        self.assertIn('background work', reply['error'])
        self.assertEqual(killed, [])

        # Gap #4: idle at first check, background shell starts during Undo capture -> 409, no kill-pane!
        phase = {'captured': False}

        def capture_starts_shell(*_a, **_k):
            phase['captured'] = True
            return None

        code, reply = do_delete(
            {'pane': '%42', 'thread': THREAD, 'if_idle': True},
            lambda _: {'state': 'Idle', 'closeHold': 'background'} if phase['captured'] else {'state': 'Idle'},
            capture_fn=capture_starts_shell)
        self.assertEqual(code, 409)
        self.assertIn('background work', reply['error'])
        self.assertEqual(killed, [])

        # Explicit single-tab close (no if_idle) still closes when Mak asks.
        code, reply = do_delete({'pane': '%42', 'thread': THREAD},
                                lambda _: {'state': 'Idle', 'closeHold': 'background'})
        self.assertEqual((code, reply), (200, {'closed': '%42'}))
        self.assertEqual(killed, ['%42'])

    def test_gap7_friday_draft_sweep_refuses_background_work(self):
        import friday_drafts
        import friday_notes as notes

        stamp = ['srv', '%42', '$1', '100']
        other_thread = '11111111-2222-4333-8444-555555555555'
        pending_unreadable = dict(
            self.entry, thread='pending-4242-4242', registry=None,
            pending_conversation=True, registry_unreadable=True)
        other_session = dict(self.entry, thread=other_thread)

        cases = (
            ('bound background shell', self.entry, '', {'state': 'Idle', 'closeHold': 'background'}),
            ('stamped unreadable registry', pending_unreadable, '', {'state': 'Idle', 'closeHold': 'unreadable'}),
            ('stamped thread changed with background shell', other_session, '',
             {'state': 'Idle', 'closeHold': 'background'}),
            ('stamped stale job with background shell', self.entry, notes.DRAFT_STOPPED,
             {'state': 'Idle', 'closeHold': 'background'}),
            ('stamped stale job with unreadable registry', pending_unreadable, notes.DRAFT_STOPPED,
             {'state': 'Idle', 'closeHold': 'unreadable'}),
        )
        for label, live_entry, error, status in cases:
            with self.subTest(label=label):
                tmux_calls = []

                def fake_tmux(cmd, **_):
                    tmux_calls.append(list(cmd))
                    if 'display-message' in cmd:
                        return subprocess.CompletedProcess(cmd, 0, '\t'.join(stamp) + '\n', '')
                    return subprocess.CompletedProcess(cmd, 0, '', '')

                runtime = Mock(lock=threading.Lock(), entries=lambda e=live_entry: [e], run=fake_tmux,
                               invalidate=lambda: None, status=lambda _, s=status: s)
                draft = {'state': 'ready', 'error': error, 'updated': 0,
                         'chat': {'pane': '%42', 'thread': THREAD, 'stamp': stamp}}
                with patch.object(groups, 'closing', lambda *a, **k: contextlib.nullcontext()), \
                        patch.object(auto_resume, 'forget_pane'), \
                        patch.object(review_links, 'close'):
                    with self.assertRaises(notes.NotesError) as exc:
                        friday_drafts.close_chat(draft, 100, runtime=runtime, swept=True)
                    self.assertEqual(exc.exception.status, 409)
                    self.assertEqual(draft['state'], 'ready')
                    self.assertFalse(any('kill-pane' in cmd for cmd in tmux_calls))

        # Control: a stamped stale-job draft with an idle Claude pane and no hold still sweeps cleanly.
        tmux_calls = []

        def fake_tmux_idle(cmd, **_):
            tmux_calls.append(list(cmd))
            if 'display-message' in cmd:
                return subprocess.CompletedProcess(cmd, 0, '\t'.join(stamp) + '\n', '')
            return subprocess.CompletedProcess(cmd, 0, '', '')

        runtime = Mock(lock=threading.Lock(), entries=lambda: [self.entry], run=fake_tmux_idle,
                       invalidate=lambda: None, status=lambda _: {'state': 'Idle'})
        draft = {'state': 'ready', 'error': notes.DRAFT_STOPPED, 'updated': 0,
                 'chat': {'pane': '%42', 'thread': THREAD, 'stamp': stamp}}
        with patch.object(groups, 'closing', lambda *a, **k: contextlib.nullcontext()), \
                patch.object(auto_resume, 'forget_pane'), \
                patch.object(review_links, 'close'):
            friday_drafts.close_chat(draft, 100, runtime=runtime, swept=True)
        self.assertEqual(draft['state'], 'closed')
        self.assertTrue(any('kill-pane' in cmd for cmd in tmux_calls))


if __name__ == '__main__':
    unittest.main()

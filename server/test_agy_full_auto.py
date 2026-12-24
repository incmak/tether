"""Antigravity tabs run in full auto inside agy's sandbox when Settings › Antigravity full auto is on (B1311)."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import agent_tab_cli
import agent_tabs
import agents
import agy_acp_host
import antigravity
import antigravity_provider
import delegate
import prefs_sync
import server
import terminal_input

FLAGS = ' --dangerously-skip-permissions --sandbox'
SURVEY = " --settings '{\"showFeedbackSurvey\":false}'"
AUTO = {'available': True, 'mode': 'auto', 'reason': None}
NO_SANDBOX = {'available': False, 'mode': 'default', 'reason': 'AppArmor restricts unprivileged user namespaces'}


class CommandTests(unittest.TestCase):
    def test_full_auto_adds_the_flags_only_with_a_confirmed_sandbox(self):
        with mock.patch.object(antigravity_provider, 'sandbox_status', return_value=AUTO):
            self.assertTrue(terminal_input.antigravity_command(None, full_auto=True).endswith(' --mode auto' + SURVEY + FLAGS))
            self.assertNotIn('--dangerously', terminal_input.antigravity_command(None))
        with mock.patch.object(antigravity_provider, 'sandbox_status', return_value=NO_SANDBOX):
            command = terminal_input.antigravity_command(None, full_auto=True)
            self.assertNotIn('--dangerously', command)
            self.assertIn('agentMode', command)

    def test_full_auto_rechecks_a_failed_sandbox_check_before_falling_back(self):
        with mock.patch.object(antigravity_provider, 'sandbox_status', side_effect=[NO_SANDBOX, AUTO]), \
                mock.patch.object(terminal_input.time, 'sleep'):
            self.assertTrue(terminal_input.antigravity_command(None, full_auto=True).endswith(' --mode auto' + SURVEY + FLAGS))
        with mock.patch.object(antigravity_provider, 'sandbox_status', return_value=NO_SANDBOX) as status, \
                mock.patch.object(terminal_input.time, 'sleep'):
            self.assertNotIn('--dangerously', terminal_input.antigravity_command(None, full_auto=True))
        self.assertEqual(status.call_count, 3)

    def test_auto_mode_without_full_auto_rechecks_and_logs_fallback(self):
        with mock.patch.object(antigravity_provider, 'sandbox_status', side_effect=[NO_SANDBOX, AUTO]) as status, \
                mock.patch.object(terminal_input.time, 'sleep'), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            cmd = terminal_input.antigravity_command(None)
        self.assertEqual(status.call_count, 2)
        self.assertIn('--mode auto', cmd)
        self.assertIn('checking again', err.getvalue())
        self.assertNotIn('fell back', err.getvalue())

        with mock.patch.object(antigravity_provider, 'sandbox_status', return_value=NO_SANDBOX) as status, \
                mock.patch.object(terminal_input.time, 'sleep'), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            cmd = terminal_input.antigravity_command(None)
        self.assertEqual(status.call_count, 3)
        self.assertIn('agentMode', cmd)
        self.assertIn('agy start fell back to default: ' + NO_SANDBOX['reason'], err.getvalue())

    def test_preserve_mode_never_adds_the_flags(self):
        self.assertNotIn('--dangerously', terminal_input.antigravity_command(None, mode='preserve', full_auto=True))

    def test_gemini_key_route_keeps_the_flags_after_the_mode(self):
        with mock.patch('spend_guard.gemini_ledger', return_value='/tmp/ledger'):
            command = terminal_input.antigravity_command(antigravity_provider.GEMINI_KEY, mode='auto', full_auto=True)
        # agy_gemini.sh puts the survey setting in its own --settings, so the command adds no second one.
        self.assertTrue(command.endswith(' --mode auto' + FLAGS))
        self.assertNotIn('--settings', command)


class LaunchTests(unittest.TestCase):
    """The setting comes from a real prefs store (prefs_sync's file format), not a mock of load() (B1404)."""
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / 'prefs.json'
        patcher = mock.patch.object(prefs_sync, 'FILE', self.file)
        patcher.start()
        self.addCleanup(patcher.stop)

    def launch(self, *, agent_started, setting=None):
        if setting is not None:
            prefs_sync.save({'agyFullAuto': setting})
        with mock.patch.object(antigravity_provider, 'sandbox_status', return_value=AUTO):
            return delegate.launch_command({'id': '%1'}, 'antigravity', '/tmp/task', 'Task', agent_started=agent_started)

    def test_agent_started_tab_uses_full_auto_by_default(self):
        self.assertIn('--mode auto' + SURVEY + FLAGS, self.launch(agent_started=True))
        prefs_sync.save({'theme': 'dark'})  # a store without the key: unset means on
        self.assertIn('--mode auto' + SURVEY + FLAGS, self.launch(agent_started=True))
        self.assertIn('--mode auto' + SURVEY + FLAGS, self.launch(agent_started=True, setting=True))

    def test_setting_off_keeps_auto_mode(self):
        command = self.launch(agent_started=True, setting=False)
        self.assertEqual(json.loads(self.file.read_text())['prefs']['agyFullAuto'], False)
        self.assertIn('--mode auto', command)
        self.assertNotIn('--dangerously', command)

    def test_setting_off_then_on_again(self):
        self.assertNotIn('--dangerously', self.launch(agent_started=True, setting=False))
        self.assertIn(FLAGS, self.launch(agent_started=True, setting=True))

    def test_saved_value_that_is_not_true_keeps_auto_mode(self):
        """A permission bypass fails closed: a present value that is not a bool must not read as unset (B1404 r1)."""
        prefs_sync.save({'theme': 'dark'})
        for value in ('false', 'true', 0, 1, None, [], {}, 'off'):
            with self.subTest(value=value):
                data = json.loads(self.file.read_text())
                data['prefs']['agyFullAuto'] = value
                self.file.write_text(json.dumps(data))
                self.assertNotIn('agyFullAuto', prefs_sync.load()['prefs'])  # load() drops it, so the guard reads raw
                command = self.launch(agent_started=True)
                self.assertIn('--mode auto', command)
                self.assertNotIn('--dangerously', command)

    def test_user_started_tab_uses_full_auto_when_enabled_and_sandbox_available(self):
        # Mak 2026-12-15 (B1311): user-started agy tabs also get full auto inside the sandbox when the pref is on.
        self.assertIn('--mode auto' + SURVEY + FLAGS, self.launch(agent_started=False))
        self.assertIn('--mode auto' + SURVEY + FLAGS, self.launch(agent_started=False, setting=True))
        # Turning the pref off keeps Auto mode without full-auto flags.
        off = self.launch(agent_started=False, setting=False)
        self.assertIn('--mode auto', off)
        self.assertNotIn('--dangerously', off)
        # Without a working sandbox, user-started tabs fall back to Default without full-auto flags.
        prefs_sync.save({'agyFullAuto': True})
        with mock.patch.object(antigravity_provider, 'sandbox_status', return_value=NO_SANDBOX), \
                mock.patch.object(terminal_input.time, 'sleep'):
            fallback = delegate.launch_command({'id': '%1'}, 'antigravity', '/tmp/task', 'Task', agent_started=False)
        self.assertNotIn('--dangerously', fallback)
        self.assertIn('agentMode', fallback)

    def test_start_agent_respects_full_auto_pref_and_sandbox(self):
        import agy_hooks
        entry = {'id': '%6', 'agent': 'shell'}
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
        prefs_sync.save({'agyFullAuto': True})
        cmd_full = terminal_input.antigravity_command(None, mode='auto', full_auto=True)
        with mock.patch.object(antigravity_provider, 'sandbox_status', return_value=AUTO), \
                mock.patch.object(agy_hooks, 'prepare_launch', return_value=None), \
                mock.patch.object(terminal_input, 'shell_prompt', side_effect=['$', '$', '$ ' + cmd_full]):
            terminal_input.start_agent(entry, 'antigravity', run=run)
        load_call = next(c for c in run.call_args_list if 'load-buffer' in c.args[0])
        self.assertIn(FLAGS, load_call.kwargs['input'].decode())

        run.reset_mock()
        prefs_sync.save({'agyFullAuto': False})
        cmd_auto = terminal_input.antigravity_command(None, mode='auto', full_auto=False)
        with mock.patch.object(antigravity_provider, 'sandbox_status', return_value=AUTO), \
                mock.patch.object(agy_hooks, 'prepare_launch', return_value=None), \
                mock.patch.object(terminal_input, 'shell_prompt', side_effect=['$', '$', '$ ' + cmd_auto]):
            terminal_input.start_agent(entry, 'antigravity', run=run)
        load_call = next(c for c in run.call_args_list if 'load-buffer' in c.args[0])
        self.assertNotIn('--dangerously', load_call.kwargs['input'].decode())

    def test_unreadable_store_keeps_auto_mode(self):
        for text in ('{not json', '[]', '{"prefs": "x"}'):
            with self.subTest(text=text):
                self.file.write_text(text)
                self.assertNotIn('--dangerously', self.launch(agent_started=True))
        self.file.unlink()
        self.file.mkdir()  # a folder in the file's place cannot be read
        self.assertNotIn('--dangerously', self.launch(agent_started=True))


class FallbackVisibilityTests(unittest.TestCase):
    """B1311: every agy start path retries, logs, marks @agy_launch_notice, and reports Started in Default."""

    def test_default_fallback_notice_sanitizes_control_characters(self):
        self.assertIsNone(antigravity_provider.default_fallback_notice(AUTO))
        notice = antigravity_provider.default_fallback_notice(
            {'available': False, 'mode': 'default', 'reason': 'AppArmor\tblocked\nline2\x00'})
        self.assertEqual(notice, 'Started in Default: AppArmor blocked line2')
        self.assertEqual(antigravity_provider.default_fallback_notice({'available': False, 'mode': 'default', 'reason': None}),
                         'Started in Default: terminal sandbox unavailable')

    def test_delegate_launch_in_retries_logs_and_sets_launch_notice(self):
        import agy_hooks
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
        task = {'agent': 'antigravity', 'message': 'Check status'}
        with mock.patch.object(antigravity_provider, 'launch', return_value=None), \
                mock.patch.object(delegate, '_check_launch_model'), \
                mock.patch.object(delegate, 'write_prompt', return_value='/tmp/p.md'), \
                mock.patch.object(antigravity_provider, 'sandbox_status', side_effect=[NO_SANDBOX, AUTO]) as status, \
                mock.patch.object(terminal_input.time, 'sleep'), \
                mock.patch.object(agy_hooks, 'prepare_launch', return_value=None):
            info = {}
            delegate.launch_in('%41', task, run=run, launch_info=info)
        self.assertEqual(status.call_count, 2)
        self.assertEqual(info, {})

        run.reset_mock()
        with mock.patch.object(antigravity_provider, 'launch', return_value=None), \
                mock.patch.object(antigravity_provider, 'full_auto_enabled', return_value=False), \
                mock.patch.object(delegate, '_check_launch_model'), \
                mock.patch.object(delegate, 'write_prompt', return_value='/tmp/p.md'), \
                mock.patch.object(antigravity_provider, 'sandbox_status', return_value=NO_SANDBOX) as status, \
                mock.patch.object(terminal_input.time, 'sleep'), \
                mock.patch.object(agy_hooks, 'prepare_launch', return_value=None), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            info = {}
            delegate.launch_in('%41', task, run=run, launch_info=info)
        self.assertEqual(status.call_count, 3)
        expected = 'Started in Default: ' + NO_SANDBOX['reason']
        self.assertEqual(info, {'fallback_notice': expected})
        self.assertIn('agy start fell back to default: ' + NO_SANDBOX['reason'], err.getvalue())
        self.assertTrue(any('@agy_launch_notice' in call.args[0] and expected in call.args[0]
                            for call in run.call_args_list))

    def test_delegate_start_non_full_auto_retries_logs_and_sets_launch_notice(self):
        import agy_hooks
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
        source = {'id': '%1', 'agent': 'claude', 'label': 'work:0.0', 'tmux_session': '$1'}
        body = {'agent': 'antigravity', 'message': 'Investigate'}
        with mock.patch.object(antigravity_provider, 'launch', return_value=None), \
                mock.patch.object(antigravity_provider, 'full_auto_enabled', return_value=False), \
                mock.patch.object(delegate, '_check_launch_model'), \
                mock.patch.object(delegate, 'new_window_after', return_value='%42'), \
                mock.patch.object(delegate, 'write_prompt', return_value='/tmp/p.md'), \
                mock.patch.object(antigravity_provider, 'sandbox_status', return_value=NO_SANDBOX) as status, \
                mock.patch.object(terminal_input.time, 'sleep'), \
                mock.patch.object(agy_hooks, 'prepare_launch', return_value=None), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            info = {}
            pane, _ = delegate.start(source, body, '/tmp', run=run, launch_info=info)
        self.assertEqual(pane, '%42')
        self.assertEqual(status.call_count, 3)
        expected = 'Started in Default: ' + NO_SANDBOX['reason']
        self.assertEqual(info, {'fallback_notice': expected})
        self.assertIn('agy start fell back to default: ' + NO_SANDBOX['reason'], err.getvalue())
        self.assertTrue(any('@agy_launch_notice' in call.args[0] and expected in call.args[0]
                            for call in run.call_args_list))

    def test_start_agent_retries_returns_notice_and_clears_on_auto(self):
        import agy_hooks
        entry = {'id': '%5', 'agent': 'shell'}
        expected = 'Started in Default: ' + NO_SANDBOX['reason']
        cmd_def = terminal_input.antigravity_command(None, mode='default')
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
        with mock.patch.object(antigravity_provider, 'full_auto_enabled', return_value=False), \
                mock.patch.object(antigravity_provider, 'sandbox_status', return_value=NO_SANDBOX) as status, \
                mock.patch.object(terminal_input.time, 'sleep'), \
                mock.patch.object(agy_hooks, 'prepare_launch', return_value=None), \
                mock.patch.object(terminal_input, 'shell_prompt', side_effect=['$', '$', '$ ' + cmd_def]), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            notice = terminal_input.start_agent(entry, 'antigravity', run=run)
        self.assertEqual(status.call_count, 3)
        self.assertEqual(notice, expected)
        self.assertIn('agy start fell back to default: ' + NO_SANDBOX['reason'], err.getvalue())
        self.assertTrue(any('@agy_launch_notice' in call.args[0] and expected in call.args[0]
                            for call in run.call_args_list))

        run.reset_mock()
        cmd_auto = terminal_input.antigravity_command(None, mode='auto', full_auto=True)
        with mock.patch.object(antigravity_provider, 'full_auto_enabled', return_value=True), \
                mock.patch.object(antigravity_provider, 'sandbox_status', return_value=AUTO), \
                mock.patch.object(agy_hooks, 'prepare_launch', return_value=None), \
                mock.patch.object(terminal_input, 'shell_prompt', side_effect=['$', '$', '$ ' + cmd_auto]):
            notice = terminal_input.start_agent(entry, 'antigravity', run=run)
        self.assertIsNone(notice)
        self.assertTrue(any('-u' in call.args[0] and '@agy_launch_notice' in call.args[0]
                            for call in run.call_args_list))

    def test_acp_full_auto_uses_shared_resolve_sandbox_and_logs(self):
        with mock.patch.object(antigravity_provider, 'sandbox_status', return_value=NO_SANDBOX) as status, \
                mock.patch.object(agy_acp_host.time, 'sleep'), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            argv = agy_acp_host._acp_agy_argv('/usr/bin/agy', full_auto=True)
        self.assertEqual(status.call_count, 3)
        self.assertEqual(argv, ['/usr/bin/agy', 'acp', '--disable-telemetry'])
        self.assertIn('agy full auto fell back to default: ' + NO_SANDBOX['reason'], err.getvalue())

    def test_list_panes_session_row_and_snapshot_expose_launch_notice_only_in_default_mode(self):
        notice = 'Started in Default: AppArmor blocked'
        listing = (f'%9\t$1\twork\t1.0\t200\t/tmp\t0\tTab\t\t\t\t\t\t0'
                   f'\t@tether_sleep:\t0\t0\t\t{notice}\n')
        def fake_run(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, stdout=listing, stderr='')
        table = {200: (1, 'zsh'), 201: (200, 'agy')}
        with mock.patch.object(agents.procinfo, 'table', return_value=table), \
                mock.patch.object(agents, 'claude_registries', return_value={}), \
                mock.patch.object(agents, 'codex_database', return_value=mock.Mock(close=mock.Mock())), \
                mock.patch.object(agents, 'bind_codex'), \
                mock.patch.object(agents, 'process_start', return_value='42'), \
                mock.patch.object(antigravity_provider, 'pane_credential', return_value=None), \
                mock.patch.object(antigravity_provider, 'pane_root', return_value=Path('/tmp')), \
                mock.patch.object(agents, 'antigravity_entry', return_value={'thread': 't1', 'transcript': None, 'writable': True}):
            with mock.patch.object(antigravity_provider, 'pane_mode', return_value='default'):
                entry, = agents.discover({}, fake_run, repair_zoom=False)
                self.assertEqual(entry.get('agy_launch_notice'), notice)
            with mock.patch.object(antigravity_provider, 'pane_mode', return_value='auto'):
                entry_auto, = agents.discover({}, fake_run, repair_zoom=False)
                self.assertNotIn('agy_launch_notice', entry_auto)

        # session_row and snapshot expose agy_launch_notice in default mode and drop it once active_mode changes.
        with mock.patch.object(server, 'cached_status', return_value=({'state': 'Idle', 'approval': None}, False)), \
                mock.patch.object(server, 'session_context_percent', return_value=None), \
                mock.patch.object(server, 'tab_folder', return_value='/tmp'), \
                mock.patch.object(server, 'timeline', return_value={}), \
                mock.patch.object(server.attention.STORE, 'ask', return_value=None), \
                mock.patch.object(server.tab_brief.STORE, 'get', return_value=None):
            with mock.patch.object(antigravity, 'active_mode', return_value='default'):
                self.assertEqual(server.session_row(entry).get('agy_launch_notice'), notice)
                self.assertEqual(server.snapshot(entry).get('agy_launch_notice'), notice)
            with mock.patch.object(antigravity, 'active_mode', return_value='auto'):
                self.assertNotIn('agy_launch_notice', server.session_row(entry))
                self.assertNotIn('agy_launch_notice', server.snapshot(entry))

    def test_agent_tabs_and_cli_surface_launch_notice(self):
        notice = 'Started in Default: ' + NO_SANDBOX['reason']
        caller = {'id': '%1', 'agent': 'claude', 'label': 'work:0.0', 'tmux_session': '$1', 'thread': 't-caller'}
        handler = mock.Mock()
        def fake_start(*args, **kwargs):
            kwargs['launch_info']['fallback_notice'] = notice
            return '%88', 'Check'
        with mock.patch.object(agent_tabs.delegate, 'validate', return_value=caller), \
                mock.patch.object(agent_tabs.delegate, 'start', side_effect=fake_start), \
                mock.patch.object(agent_tabs, '_start_group') as grp, \
                mock.patch.object(agent_tabs, '_start_problem', return_value=None), \
                mock.patch.object(agent_tabs.audit, 'record'), \
                mock.patch.object(agent_tabs.undo, 'record_tab_start'), \
                mock.patch.object(agent_tabs.antigravity_accounts, 'mismatch_warning', return_value=None):
            grp.return_value.__enter__.return_value = (None, None, {'kind': 'own'})
            agent_tabs._serve(handler, {'action': 'start', 'session': '%1', 'agent': 'antigravity', 'message': 'Hi'},
                              sessions=lambda: [caller], folder=lambda _: '/tmp', snapshot=lambda _: {},
                              last_reply=lambda _: '', run=mock.Mock(), lock=contextlib.nullcontext(),
                              status=lambda _: {}, send=mock.Mock(), timeline=lambda _: {})
        status_code, payload = handler.respond.call_args.args
        self.assertEqual(status_code, 201)
        self.assertEqual(payload.get('launch_notice'), notice)

        # CLI prints JSON on stdout and the launch_notice on stderr.
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = json.dumps({'pane': '%88', 'name': 'Check', 'launch_notice': notice}).encode()
        opener = mock.Mock(open=mock.Mock(return_value=resp))
        with mock.patch.dict(agent_tab_cli.os.environ, {'TMUX_PANE': '%1'}), \
                mock.patch.object(agent_tab_cli, 'connection', return_value=(opener, mock.Mock())), \
                contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            rc = agent_tab_cli.main(['start', '--agent', 'antigravity', 'Hi'])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())['launch_notice'], notice)
        self.assertIn(notice, err.getvalue())

    def test_http_start_delegate_and_tmux_sessions_return_launch_notice(self):
        notice = 'Started in Default: ' + NO_SANDBOX['reason']

        def post(path, body):
            raw = json.dumps(body).encode()
            handler = server.Handler.__new__(server.Handler)
            handler.path = path
            handler.command = 'POST'
            handler.client_address = ('127.0.0.1', 12345)
            handler.headers = {'Host': 'tether.test', 'Origin': 'http://tether.test', 'X-Codex-Mobile': '1',
                               'Cookie': f'{server.auth.COOKIE}={server.auth.session_value("test-token")}',
                               'Content-Length': str(len(raw))}
            handler.rfile = io.BytesIO(raw)
            handler.respond = mock.Mock()
            with mock.patch.multiple(server.auth, MODE='token', TAILSCALE=False), \
                    mock.patch.object(server.auth, 'token', return_value='test-token'):
                handler.do_POST()
            return handler.respond.call_args.args[:2]

        shell_entry = {'id': '%1', 'agent': 'shell', 'thread': None}
        with mock.patch.object(server, 'choose', return_value=shell_entry), \
                mock.patch.object(antigravity_provider, 'launch', return_value=None), \
                mock.patch.object(server, 'start_agent', return_value=notice):
            status_code, payload = post('/mobile/api/start', {'session': '%1', 'thread': None, 'agent': 'antigravity'})
        self.assertEqual((status_code, payload), (200, {'accepted': True, 'launch_notice': notice}))

        caller = {'id': '%1', 'agent': 'claude', 'label': 'work:0.0', 'tmux_session': '$1', 'thread': 't1'}
        def fake_delegate_start(*args, **kwargs):
            kwargs['launch_info']['fallback_notice'] = notice
            return '%99', 'Task'
        with mock.patch.object(server, 'current_sessions', return_value=[caller]), \
                mock.patch.object(server.delegate, 'validate', return_value=caller), \
                mock.patch.object(server, 'agent_folder', return_value='/tmp'), \
                mock.patch.object(server.worktrees, 'from_body', return_value=None), \
                mock.patch.object(server.delegate, 'start', side_effect=fake_delegate_start), \
                mock.patch.object(server.antigravity_accounts, 'mismatch_warning', return_value=None):
            status_code, payload = post('/mobile/api/delegate',
                                        {'session': '%1', 'thread': 't1', 'agent': 'antigravity', 'message': 'Check'})
        self.assertEqual(status_code, 201)
        self.assertEqual(payload.get('launch_notice'), notice)

        def fake_launch_in(*args, **kwargs):
            kwargs['launch_info']['fallback_notice'] = notice
            return 'Check'
        fake_display = subprocess.CompletedProcess([], 0, stdout='$9\n', stderr='')
        with mock.patch.object(server.prefs_sync, 'session_folder', return_value=Path('/tmp')), \
                mock.patch.object(server.delegate, 'first_task', return_value={'agent': 'antigravity', 'message': 'Check'}), \
                mock.patch.object(server.worktrees, 'from_body', return_value=None), \
                mock.patch.object(server, 'create_session', return_value='%91'), \
                mock.patch.object(server.subprocess, 'run', return_value=fake_display), \
                mock.patch.object(server.delegate, 'launch_in', side_effect=fake_launch_in):
            status_code, payload = post('/mobile/api/tmux-sessions',
                                        {'name': 'work', 'task': {'agent': 'antigravity', 'message': 'Check'}})
        self.assertEqual(status_code, 201)
        self.assertEqual(payload.get('launch_notice'), notice)

    def test_acp_delegate_start_checks_sandbox_and_surfaces_fallback_notice(self):
        import agy_acp
        notice = 'Started in Default: ' + NO_SANDBOX['reason']
        source = {'id': '%1', 'agent': 'claude', 'label': 'work:0.0', 'tmux_session': '$1'}
        body = {'agent': 'antigravity', 'channel': 'acp', 'message': 'Check'}
        sess = mock.Mock()
        sess.snapshot.return_value = {'session_id': 's1'}
        sess.call.return_value = {'ok': True}

        # Fallback: no --full-auto, sets @agy_launch_notice, logs to stderr, fills launch_info.
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
        with mock.patch.object(antigravity_provider, 'launch', return_value=None), \
                mock.patch.object(antigravity_provider, 'full_auto_enabled', return_value=True), \
                mock.patch.object(antigravity_provider, 'sandbox_status', return_value=NO_SANDBOX), \
                mock.patch.object(terminal_input.time, 'sleep'), \
                mock.patch.object(delegate, '_check_launch_model'), \
                mock.patch.object(delegate, 'new_window_after', return_value='%51'), \
                mock.patch.object(agy_acp, 'require_trusted'), \
                mock.patch.object(agy_acp, 'record_project_revision'), \
                mock.patch.object(agy_acp, 'wait_ready', return_value=sess), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            info = {}
            pane, _ = delegate.start(source, body, '/tmp', run=run, launch_info=info)
        self.assertEqual(pane, '%51')
        self.assertEqual(info, {'fallback_notice': notice})
        self.assertIn('agy full auto fell back to default: ' + NO_SANDBOX['reason'], err.getvalue())
        self.assertTrue(any('@agy_launch_notice' in call.args[0] and notice in call.args[0]
                            for call in run.call_args_list))
        send_cmd = next(call.args[0][-1] for call in run.call_args_list if 'send-keys' in call.args[0] and '-l' in call.args[0])
        self.assertNotIn('--full-auto', send_cmd)

        # Sandbox available + full auto on: passes --full-auto and sets no fallback notice.
        run.reset_mock()
        with mock.patch.object(antigravity_provider, 'launch', return_value=None), \
                mock.patch.object(antigravity_provider, 'full_auto_enabled', return_value=True), \
                mock.patch.object(antigravity_provider, 'sandbox_status', return_value=AUTO), \
                mock.patch.object(delegate, '_check_launch_model'), \
                mock.patch.object(delegate, 'new_window_after', return_value='%52'), \
                mock.patch.object(agy_acp, 'require_trusted'), \
                mock.patch.object(agy_acp, 'record_project_revision'), \
                mock.patch.object(agy_acp, 'wait_ready', return_value=sess):
            info = {}
            delegate.start(source, body, '/tmp', run=run, launch_info=info)
        self.assertEqual(info, {})
        send_cmd = next(call.args[0][-1] for call in run.call_args_list if 'send-keys' in call.args[0] and '-l' in call.args[0])
        self.assertIn('--full-auto', send_cmd)

    def test_acp_api_start_checks_sandbox_and_returns_launch_notice(self):
        import agy_acp
        notice = 'Started in Default: ' + NO_SANDBOX['reason']
        shell_entry = {'id': '%1', 'agent': 'shell', 'thread': None, 'cwd': '/tmp'}

        def post_start():
            raw = json.dumps({'session': '%1', 'thread': None, 'agent': 'antigravity', 'channel': 'acp'}).encode()
            handler = server.Handler.__new__(server.Handler)
            handler.path = '/mobile/api/start'
            handler.command = 'POST'
            handler.client_address = ('127.0.0.1', 12345)
            handler.headers = {'Host': 'tether.test', 'Origin': 'http://tether.test', 'X-Codex-Mobile': '1',
                               'Cookie': f'{server.auth.COOKIE}={server.auth.session_value("test-token")}',
                               'Content-Length': str(len(raw))}
            handler.rfile = io.BytesIO(raw)
            handler.respond = mock.Mock()
            with mock.patch.multiple(server.auth, MODE='token', TAILSCALE=False), \
                    mock.patch.object(server.auth, 'token', return_value='test-token'):
                handler.do_POST()
            return handler.respond.call_args.args[:2]

        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
        with mock.patch.object(server, 'choose', return_value=shell_entry), \
                mock.patch.object(antigravity_provider, 'launch', return_value=None), \
                mock.patch.object(antigravity_provider, 'full_auto_enabled', return_value=True), \
                mock.patch.object(antigravity_provider, 'sandbox_status', return_value=NO_SANDBOX), \
                mock.patch.object(terminal_input.time, 'sleep'), \
                mock.patch.object(terminal_input, 'idle_shell_prompt', return_value='$'), \
                mock.patch.object(agy_acp, 'require_trusted'), \
                mock.patch.object(agy_acp, 'record_project_revision'), \
                mock.patch.object(agy_acp, 'wait_ready'), \
                mock.patch.object(server.subprocess, 'run', run), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            code, payload = post_start()
        self.assertEqual(code, 200)
        self.assertEqual(payload.get('launch_notice'), notice)
        self.assertIn('agy full auto fell back to default: ' + NO_SANDBOX['reason'], err.getvalue())
        self.assertTrue(any('@agy_launch_notice' in call.args[0] and notice in call.args[0]
                            for call in run.call_args_list))
        send_cmd = next(call.args[0][-1] for call in run.call_args_list if 'send-keys' in call.args[0] and '-l' in call.args[0])
        self.assertNotIn('--full-auto', send_cmd)

        run.reset_mock()
        with mock.patch.object(server, 'choose', return_value=shell_entry), \
                mock.patch.object(antigravity_provider, 'launch', return_value=None), \
                mock.patch.object(antigravity_provider, 'full_auto_enabled', return_value=True), \
                mock.patch.object(antigravity_provider, 'sandbox_status', return_value=AUTO), \
                mock.patch.object(terminal_input, 'idle_shell_prompt', return_value='$'), \
                mock.patch.object(agy_acp, 'require_trusted'), \
                mock.patch.object(agy_acp, 'record_project_revision'), \
                mock.patch.object(agy_acp, 'wait_ready'), \
                mock.patch.object(server.subprocess, 'run', run):
            code, payload = post_start()
        self.assertEqual(code, 200)
        self.assertNotIn('launch_notice', payload)
        send_cmd = next(call.args[0][-1] for call in run.call_args_list if 'send-keys' in call.args[0] and '-l' in call.args[0])
        self.assertIn('--full-auto', send_cmd)

    def test_acp_restart_preserves_explicit_mode_and_surfaces_sandbox_fallback(self):
        import agy_acp
        import restart_tab
        notice = 'Started in Default: ' + NO_SANDBOX['reason']
        thread = '12345678-1234-4123-8123-000000000001'
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        transcript = Path(tmp.name) / 'transcript.jsonl'
        transcript.write_text('{}\n')
        entry = {
            'id': '%30', 'agent': 'antigravity', 'agent_channel': 'acp', 'thread': thread,
            'tmux_session': '$1', 'owner_pid': 999, 'transcript': str(transcript),
            'acp_instance': 'inst-1', 'agy_credential': None,
        }
        body = {'pane': '%30', 'thread': thread, 'project': '', 'session': '$1'}

        def run_restart(cur_mode, sandbox_val):
            captured_cmds = []
            tmux_calls = []
            sess = mock.Mock()
            sess.snapshot.return_value = {
                'session_id': thread,
                'config_options': ([{'id': 'mode', 'currentValue': cur_mode}] if cur_mode is not None else []),
            }
            def fake_run(argv, **kwargs):
                tmux_calls.append(argv)
                return subprocess.CompletedProcess(argv, 0, stdout='/bin/zsh\n', stderr='')
            def fake_respawn(r, pane, folder, shell, th, command, slp):
                captured_cmds.append(command)
                return True
            with mock.patch.object(restart_tab.sleep_state, 'check_thread_owner'), \
                    mock.patch.object(restart_tab.sleep_state, 'check_thread'), \
                    mock.patch.object(restart_tab.tmux_merge, 'restart_info', return_value={'project': '', 'session': '$1'}), \
                    mock.patch.object(restart_tab.terminal_input, 'verify'), \
                    mock.patch.object(restart_tab.terminal_input, 'live_status', return_value={'state': 'Idle'}), \
                    mock.patch.object(restart_tab.terminal_input, 'empty_prompt'), \
                    mock.patch.object(restart_tab.procinfo, 'cwd', return_value=tmp.name), \
                    mock.patch.object(agy_acp, 'require_trusted'), \
                    mock.patch.object(agy_acp, 'pane_tree_pids', return_value={999}), \
                    mock.patch.object(agy_acp.POOL, 'connect', return_value=sess), \
                    mock.patch.object(agy_acp, 'close_host'), \
                    mock.patch.object(agy_acp, 'record_project_revision'), \
                    mock.patch.object(restart_tab, 'default_shell', return_value='/bin/zsh'), \
                    mock.patch.object(restart_tab, 'respawn_resume', side_effect=fake_respawn), \
                    mock.patch.object(restart_tab, '_started', return_value=True), \
                    mock.patch.object(restart_tab.audit, 'record'), \
                    mock.patch.object(antigravity_provider, 'full_auto_enabled', return_value=True), \
                    mock.patch.object(antigravity_provider, 'sandbox_status', return_value=sandbox_val) as sb, \
                    mock.patch.object(terminal_input.time, 'sleep'), \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                reply = restart_tab.restart(body, sessions=lambda: [entry], forget_sessions=lambda: None,
                                            run=fake_run, sleep=lambda _: None)
            return reply, captured_cmds[0], tmux_calls, sb.call_count, err.getvalue()

        # B4: restarting a Default or Plan ACP tab must NOT pass --full-auto and must NOT report a fallback.
        for explicit_mode in ('default', 'plan', 'accept-edits'):
            with self.subTest(cur_mode=explicit_mode):
                reply, cmd, tmux_calls, sb_calls, _ = run_restart(explicit_mode, AUTO)
                self.assertNotIn('--full-auto', cmd)
                self.assertNotIn('launch_notice', reply)
                self.assertEqual(sb_calls, 0)
                self.assertTrue(any('-u' in argv and '@agy_launch_notice' in argv for argv in tmux_calls))

        # B4/B3: restarting an Auto or unknown-mode ACP tab uses --full-auto when sandbox is auto.
        for eligible_mode in ('auto', None):
            with self.subTest(cur_mode=eligible_mode, sandbox='auto'):
                reply, cmd, tmux_calls, sb_calls, _ = run_restart(eligible_mode, AUTO)
                self.assertIn('--full-auto', cmd)
                self.assertNotIn('launch_notice', reply)
                self.assertEqual(sb_calls, 1)

        # B3: restarting an Auto ACP tab when sandbox fails omits --full-auto, logs, sets @agy_launch_notice, and returns launch_notice.
        reply, cmd, tmux_calls, sb_calls, err = run_restart('auto', NO_SANDBOX)
        self.assertNotIn('--full-auto', cmd)
        self.assertEqual(sb_calls, 3)
        self.assertEqual(reply.get('launch_notice'), notice)
        self.assertIn('agy full auto fell back to default: ' + NO_SANDBOX['reason'], err)
        self.assertTrue(any('@agy_launch_notice' in argv and notice in argv for argv in tmux_calls))


if __name__ == '__main__':
    unittest.main()

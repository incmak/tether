"""Claude in a direct tab (B1774): availability, trust, the switch, refused screen writes and turns Claude starts itself."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
import os
from io import BytesIO
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import agy_acp
import ask_bridge
import audit
import claude_acp
import codex_acp
import paths
import project_launch
import restart_tab
import server
import sleep_tabs
import subagent_stop
import test_agy_acp_host as hosts
import test_agy_acp_wiring as wiring

THREAD = '12345678-1234-1234-1234-123456789abc'
OPTIONS = [{'id': 'model', 'currentValue': 'opus', 'options': [{'value': 'opus', 'name': 'Opus'}]},
           {'id': 'effort', 'category': 'thought_level', 'currentValue': 'high', 'options': [{'value': 'high', 'name': 'High'}]},
           {'id': 'mode', 'currentValue': 'plan', 'options': [{'value': 'plan', 'name': 'Plan'}]}]


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {'TETHER_CLAUDE_ACP': str(self.folder)}))
        self.enterContext(patch.object(claude_acp.shutil, 'which', side_effect=lambda name: f'/usr/bin/{name}'))

    def test_offered_only_where_the_adapter_is_installed(self):
        self.assertEqual(claude_acp.refusal(), claude_acp.NOT_INSTALLED)
        self.assertIsNone(claude_acp.argv())
        entry = self.folder / claude_acp.ENTRY
        entry.parent.mkdir(parents=True)
        entry.touch()
        self.assertEqual(claude_acp.refusal(), '')
        self.assertEqual(claude_acp.argv(), ['/usr/bin/node', str(entry)])

    def test_trust_needs_claudes_own_yes_for_the_folder_or_one_above(self):
        record = self.folder / 'claude.json'
        inside = self.folder / 'a' / 'b'
        inside.mkdir(parents=True)
        for data, expected in (({}, False), ({'projects': []}, False),
                               ({'projects': {str(inside): {'hasTrustDialogAccepted': 'yes'}}}, False),
                               ({'projects': {str(inside): {'hasTrustDialogAccepted': True}}}, True),
                               ({'projects': {str(inside.parent): {'hasTrustDialogAccepted': True}}}, True),
                               ({'projects': {str(inside / 'c'): {'hasTrustDialogAccepted': True}}}, False)):
            with self.subTest(data=data):
                record.write_text(json.dumps(data))
                self.assertIs(claude_acp.trusted(inside, record), expected)
        record.write_text('{')
        self.assertFalse(claude_acp.trusted(inside, record))
        record.write_text(json.dumps({'projects': {str(paths.HOME.resolve()): {'hasTrustDialogAccepted': True}}}))
        self.assertFalse(claude_acp.trusted(paths.HOME, record))

    def test_a_new_session_does_not_inherit_the_session_that_started_the_server(self):
        with patch.dict(os.environ, {'CLAUDECODE': '1', 'CLAUDE_CODE_SESSION_ID': 'x'}):
            values = claude_acp.env()
        self.assertFalse(set(claude_acp.SESSION_ENV) & set(values))
        self.assertEqual(values['CLAUDE_AGENT_ACP_PROTOCOL'], 'v1')

    def test_suggestions_stay_off_with_without_and_after_failed_project_settings(self):
        off = {'promptSuggestions': False}
        for args, options in (({'return_value': []}, off), ({'side_effect': OSError('no project')}, off),
                              ({'return_value': ['--settings', '{"a": 1}']}, dict(off, settings={'a': 1}))):
            with self.subTest(args=args), patch.object(project_launch, 'current_project', return_value=None), \
                    patch.object(project_launch, 'claude_plain_args', **args):
                self.assertEqual(claude_acp.session_meta(), {'claudeCode': {'options': options}})

    def test_the_question_bridge_hook_holds_a_terminal_prompt_but_not_a_direct_one(self):
        data = {'hook_event_name': 'PermissionRequest', 'tool_name': 'Bash', 'tool_input': {'command': 'ls'}}
        request = Mock(return_value={})
        with patch.dict(os.environ, claude_acp.env(), clear=True):
            self.assertIsNone(ask_bridge.hook(data, request=request))
        request.assert_not_called()
        values = {key: value for key, value in claude_acp.env().items() if key != ask_bridge.DIRECT_ENV}
        with patch.dict(os.environ, values, clear=True):
            ask_bridge.hook(data, request=request)
        request.assert_called_once()

    def test_commands_below_are_killed_and_a_reused_pid_is_not(self):
        child = subprocess.Popen(['sleep', '30'], start_new_session=True)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        found = claude_acp.commands_below(os.getpid())
        self.assertIn(child.pid, found)
        claude_acp.kill_commands({child.pid: 'another start time'})
        self.assertIsNone(child.poll())
        claude_acp.kill_commands({child.pid: found[child.pid]})
        self.assertEqual(child.wait(5), -9)


class TerminalChoiceTests(unittest.TestCase):
    def test_the_mode_on_the_screen_becomes_the_adapters_mode(self):
        screens = Path(__file__).parent / 'fixtures/claude_2.1.337_modes'
        for name, mode in (('manual', 'default'), ('accept_edits', 'acceptEdits'), ('plan', 'plan'), ('auto', 'auto')):
            for width in (120, 60):
                screen = (screens / f'idle_{name}_{width}col.ansi').read_text()
                with self.subTest(name, width=width), patch('terminal_input.capture', return_value=screen), \
                        patch('agents.claude_metrics', return_value={}):
                    self.assertEqual(restart_tab._terminal_choices({'thread': THREAD}, Mock())[2], mode)
        plan = (screens / 'idle_plan_120col.ansi').read_text()
        self.assertIn('plan mode on', plan)
        covered = plan.replace('plan mode on', 'some new mode on')  # a label that Tether does not know
        cut = '\n'.join(line for line in plan.splitlines() if 'plan mode on' not in line)  # a menu or notice hides the row
        for name, screen in (('no footer', 'no mode row'), ('unknown label', covered), ('hidden row', cut)):
            with self.subTest(name), patch('terminal_input.capture', return_value=screen), \
                    patch('agents.claude_metrics', return_value={}), self.assertRaises(restart_tab.Refused) as raised:
                restart_tab._terminal_choices({'thread': THREAD}, Mock())
            self.assertEqual(str(raised.exception), restart_tab.MODE_UNKNOWN)

    def test_a_full_model_id_becomes_the_value_the_adapter_offers(self):
        options = [{'id': 'model', 'options': [
            {'value': 'default', 'name': 'Default (recommended)'}, {'value': 'haiku', 'name': 'Haiku 5.5'},
            {'value': 'claude-opus-5', 'name': 'Opus 5'}, {'value': 'claude-haiku-4-5-20251001', 'name': 'Haiku 4.5'}]}]
        for model, value in (('claude-haiku-5-5', 'haiku'), ('claude-opus-5', 'claude-opus-5'), ('haiku', 'haiku'),
                             ('claude-haiku-4-5', 'claude-haiku-4-5-20251001'), ('claude-sonnet-9', 'claude-sonnet-9')):
            with self.subTest(model):
                self.assertEqual(claude_acp.offered_model(options, model), value)

    def test_a_footer_hint_is_not_a_background_task(self):
        entry = {'transcript': __file__}
        for tasks, refused in ((['← for agents'], False), (['← for agents', '1 shell'], True)):
            with self.subTest(tasks), patch('terminal_input.verify'), patch('terminal_input.empty_prompt'), \
                    patch('terminal_input.live_status', return_value={'state': 'Idle', 'tasks': tasks}):
                if refused:
                    self.assertRaises(restart_tab.Refused, restart_tab._require_idle, entry, None, 'switch')
                else:
                    restart_tab._require_idle(entry, None, 'switch')

    def test_the_audit_log_knows_the_switch(self):
        self.assertIn('tab.channel', audit.KINDS)


class RowTests(unittest.TestCase):
    def test_rows_say_which_connection_a_tab_has(self):
        claude = {'agent': 'claude', 'writable': True}
        with patch.object(claude_acp, 'refusal', return_value=''):
            self.assertEqual(agy_acp.row_fields(claude), {'can_direct': True})
            self.assertEqual(agy_acp.row_fields(dict(claude, writable=False)), {})
            self.assertEqual(agy_acp.row_fields({'agent': 'codex', 'writable': True}), {})
        with patch.object(claude_acp, 'refusal', return_value='no'):
            self.assertEqual(agy_acp.row_fields(claude), {})
        self.assertEqual(agy_acp.row_fields(dict(claude, agent_channel='acp')), {'agent_channel': 'acp'})
        self.assertEqual(agy_acp.row_fields({'agent': 'antigravity', 'agent_channel': 'acp'}),
                         {'agent_channel': 'acp', 'acp_note': agy_acp.FILE_EDITS_LABEL})

    def test_a_direct_tab_does_not_sleep(self):
        entry = {'id': '%7', 'agent': 'claude', 'thread': THREAD, 'agent_channel': 'acp'}
        self.assertEqual(sleep_tabs.eligibility(entry, THREAD, entries=[entry], web_draft=False, browser_grant=False),
                         [sleep_tabs.DIRECT])


class SwitchTests(unittest.TestCase):
    def setUp(self):
        self.entry = {'id': '%7', 'agent': 'claude', 'thread': THREAD, 'owner_pid': 4321, 'pane_name': 'Review'}
        self.run = Mock()
        self.done = []
        self.patch(claude_acp, 'refusal', return_value='')
        self.patch(restart_tab.sleep_state, 'check_thread_owner')
        self.patch(restart_tab.sleep_state, 'check_thread')
        self.real_idle = restart_tab._require_idle
        self.idle = self.patch(restart_tab, '_require_idle')
        self.patch(restart_tab, '_folder', return_value='/srv/work')
        self.patch(restart_tab, 'default_shell', return_value='/bin/sh')
        self.patch(restart_tab.audit, 'record')
        self.patch(restart_tab, '_terminal_choices', return_value=('opus', 'high', 'plan'))
        self.trust = self.patch(agy_acp, 'require_trusted')
        self.patch(agy_acp, 'pane_tree_pids', return_value={4321})
        self.close = self.patch(agy_acp, 'close_host', side_effect=lambda *a, **k: self.done.append('close'))
        self.clear = self.patch(agy_acp, 'clear_pane_markers', side_effect=lambda *a, **k: self.done.append('clear'))
        self.gone = self.patch(restart_tab, '_host_gone', return_value=False)
        self.direct = self.patch(restart_tab, '_start_direct', return_value={'started': True, 'channel': 'acp'})
        self.resume = self.patch(restart_tab, 'respawn_resume',
                                 side_effect=lambda *a, **k: self.done.append(a[5]) or True)
        self.patch(restart_tab, '_started', return_value=True)

    def patch(self, target, name, **options):
        return self.enterContext(patch.object(target, name, **options))

    def switch(self, channel, thread=THREAD, pane='%7'):
        return restart_tab.switch({'pane': pane, 'thread': thread, 'channel': channel},
                                  sessions=lambda: [self.entry], forget_sessions=Mock(), run=self.run, sleep=Mock())

    def refused(self, channel):
        with self.assertRaises(restart_tab.Refused) as raised:
            self.switch(channel)
        self.assertEqual(self.done, [])
        self.direct.assert_not_called()
        return str(raised.exception)

    def test_to_direct_keeps_the_chat_model_effort_and_mode(self):
        self.assertEqual(self.switch('acp')['channel'], 'acp')
        command = self.direct.call_args.args[6]
        for part in ('--agent claude', f'--resume {THREAD}', 'model=opus', 'effort=high', 'mode=plan'):
            self.assertIn(part, command)
        self.assertEqual(self.done, [])

    def test_a_failed_direct_start_opens_the_terminal_again(self):
        self.direct.return_value = {'started': False}
        reply = self.switch('acp')
        self.assertEqual((reply['channel'], reply['started']), ('tui', True))
        self.assertIn('opened this chat in the terminal again', reply['warning'])
        self.assertEqual(self.done[:2], ['close', 'clear'])
        self.assertIn(THREAD, self.done[2])
        self.done.clear()
        self.gone.return_value = True  # its host has exited: there is nothing to close
        self.assertIs(self.switch('acp')['started'], True)
        self.assertEqual(self.done[0], 'clear')

    def test_to_terminal_closes_the_host_first_and_names_the_mode(self):
        self.entry.update(agent_channel='acp', acp_instance='d' * 32)
        session = Mock()
        session.snapshot.return_value = {'config_options': OPTIONS}
        with patch.object(agy_acp.POOL, 'connect', return_value=session):
            reply = self.switch('tui')
        self.assertEqual(reply, {'pane': '%7', 'thread': THREAD, 'agent': 'claude', 'channel': 'tui', 'started': True})
        self.assertEqual(self.done[:2], ['close', 'clear'])
        self.assertTrue(self.done[2].endswith('--model opus --effort high --permission-mode plan'), self.done[2])

    def test_the_mode_is_always_named(self):
        self.assertTrue(restart_tab._terminal_command('claude', THREAD, 'default', None, 'default').endswith(
            f'{THREAD} --permission-mode default'))
        for mode, flags in codex_acp.MODE_FLAGS.items():
            with self.subTest(mode=mode):
                command = shlex.split(restart_tab._terminal_command('codex', THREAD, None, None, mode))
                self.assertEqual(command[-len(flags):], list(flags))

    def test_a_direct_tab_without_a_known_mode_is_left_alone(self):
        self.entry.update(agent_channel='acp', acp_instance='d' * 32)
        session = Mock()
        session.snapshot.return_value = {'config_options': OPTIONS[:2]}
        with patch.object(agy_acp.POOL, 'connect', return_value=session):
            self.assertEqual(self.refused('tui'), restart_tab.MODE_UNKNOWN)

    def test_a_host_that_does_not_close_keeps_its_pane(self):
        self.close.side_effect = agy_acp.HostError('Claude is working. Wait until it finishes.')
        self.entry.update(agent_channel='acp', acp_instance='d' * 32)
        session = Mock()
        session.snapshot.return_value = {'config_options': OPTIONS}
        with patch.object(agy_acp.POOL, 'connect', return_value=session):
            self.assertIn('is working', self.refused('tui'))
        self.assertIs(self.close.call_args.kwargs['only_idle'], True)
        self.entry.pop('agent_channel')
        self.direct.return_value = {'started': False}  # the start was only late: its host is up and works
        self.assertIs(self.switch('acp')['started'], False)
        self.resume.assert_not_called()

    def test_a_turn_that_starts_during_the_switch_stops_it(self):
        self.idle.side_effect = [None, restart_tab.Refused(409, 'busy')]
        self.assertEqual(self.refused('acp'), 'busy')

    def test_an_unsent_message_stops_the_switch_to_terminal(self):
        self.entry.update(agent_channel='acp', acp_instance='d' * 32)
        self.idle.side_effect = self.real_idle
        with patch.object(restart_tab.terminal_input, 'verify'), \
                patch.object(restart_tab.terminal_input, 'live_status', return_value={'state': 'Idle', 'closeHold': 'unsent'}):
            self.assertEqual(self.refused('tui'), 'A message in this tab was not sent. Take it back first.')

    def test_refusals_change_nothing(self):
        self.assertEqual(self.refused('tui'), 'This tab already uses that connection.')
        self.trust.side_effect = ValueError('not trusted')
        self.assertEqual(self.refused('acp'), 'not trusted')
        self.idle.side_effect = restart_tab.Refused(409, 'busy')
        self.assertEqual(self.refused('acp'), 'busy')
        with patch.object(claude_acp, 'refusal', return_value='not installed'):
            self.assertEqual(self.refused('acp'), 'not installed')
        self.idle.side_effect = None
        self.entry['pending_conversation'] = True
        self.assertIn('another chat', self.refused('acp'))
        self.entry['agent'] = 'antigravity'
        self.assertIn('Only Claude and Codex tabs', self.refused('acp'))
        self.entry.update(agent='claude', pending_conversation=False, agent_channel='acp')
        with patch.object(agy_acp.POOL, 'connect', return_value=None):
            self.assertIn('could not reach', self.refused('tui'))

    def test_bad_requests(self):
        for body in ({'channel': 'screen'}, {'channel': 'acp', 'thread': None}, {'channel': 'acp', 'pane': '7'}):
            with self.subTest(body=body), self.assertRaises(ValueError):
                self.switch(**body)


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(server.auth, 'MODE', 'token'))
        self.enterContext(patch.object(server.auth, 'token', return_value='test-token'))
        self.headers = {'Cookie': server.auth.COOKIE + '=' + server.auth.session_value(),
                        'Origin': 'https://phone.test', 'X-Codex-Mobile': '1'}
        self.config = {'id': '%7', 'agent': 'claude', 'thread': THREAD, 'agent_channel': 'acp', 'writable': True}

    def post(self, path, body, headers=None):
        payload = json.dumps(body).encode()
        handler = server.Handler.__new__(server.Handler)
        handler.path, handler.command, handler.client_address = path, 'POST', ('127.0.0.1', 0)
        handler.headers = {'Host': 'phone.test', 'Content-Length': str(len(payload)), **(headers or self.headers)}
        handler.rfile = BytesIO(payload)
        handler.respond = Mock()
        handler.do_POST()
        return handler.respond.call_args.args

    def test_switch_needs_cookie_origin_and_write_header(self):
        with patch.object(restart_tab, 'switch') as switch:
            for header, value, status in (('Cookie', '', 401), ('Origin', 'https://other.test', 403), ('X-Codex-Mobile', '', 403)):
                with self.subTest(header=header):
                    self.assertEqual(self.post('/mobile/api/tab-channel', {}, dict(self.headers, **{header: value}))[0], status)
            switch.assert_not_called()

    def test_switch_runs_under_the_write_lock_and_reports_refusals(self):
        def switch(body, **_options):
            self.assertTrue(server.SEND_LOCK.locked())
            return {'started': True}
        with patch.object(restart_tab, 'switch', side_effect=switch):
            self.assertEqual(self.post('/mobile/api/tab-channel', {}), (200, {'started': True}))
        with patch.object(restart_tab, 'switch', side_effect=restart_tab.Refused(409, 'busy')):
            self.assertEqual(self.post('/mobile/api/tab-channel', {}), (409, {'error': 'busy'}))
        self.assertIn('/mobile/api/tab-channel', server.TMUX_WRITES)

    def test_screen_writes_are_refused_and_stop_goes_to_the_host(self):
        with patch.object(server, 'current_sessions', return_value=[self.config]), \
                patch.object(server, 'settings', return_value=self.config), \
                patch.object(server.pane_transition, 'check'), patch.object(agy_acp, 'stop_turn') as stop, \
                patch.object(server.subprocess, 'run') as run:
            body = {'session': '%7', 'thread': THREAD}
            refused = (409, {'error': agy_acp.SWITCH_SCREEN_WRITE_REFUSED})
            for agent in ('codex', 'claude'):
                self.config['agent'] = agent
                for path in sorted(server.CLAUDE_SCREEN_WRITES):
                    with self.subTest(agent=agent, path=path):
                        self.assertEqual(self.post(path, body), refused)
                self.assertEqual(self.post('/mobile/api/key', dict(body, key='Enter')), refused)
            stop.assert_not_called()
            self.assertEqual(self.post('/mobile/api/key', dict(body, key='Escape', stop=True, turn='t1'))[0], 200)
            stop.assert_called_once_with(self.config, turn='t1')
        self.assertFalse([call for call in run.call_args_list if 'send-keys' in call.args[0]])

    def test_queued_messages_come_back_by_id_and_on_stop(self):
        body = {'session': '%7', 'thread': THREAD}
        for agent in ('claude', 'codex', 'antigravity'):
            self.config['agent'] = agent
            with self.subTest(agent=agent), patch.object(server, 'current_sessions', return_value=[self.config]), \
                    patch.object(server, 'settings', return_value=self.config), \
                    patch.object(server.pane_transition, 'check'), patch.object(agy_acp, 'stop_turn'), \
                    patch.object(agy_acp, 'take_unsent', return_value={'restored': 'later'}), \
                    patch.object(agy_acp, 'unqueue', return_value={'text': 'later', 'unsure': False}) as unqueue:
                self.assertEqual(self.post('/mobile/api/unqueue', dict(body, id='q1')), (200, {'text': 'later'}))
                unqueue.assert_called_once_with(self.config, id='q1')
                self.assertEqual(self.post('/mobile/api/unqueue', body)[0], 409)  # a page from before the queue
                unqueue.side_effect = agy_acp.HostStale('This message is no longer in the queue.')
                self.assertEqual(self.post('/mobile/api/unqueue', dict(body, id='q1'))[0], 409)
                self.assertEqual(self.post('/mobile/api/key', dict(body, key='Escape', stop=True, turn='t1')),
                                 (200, {'accepted': True, 'restored': 'later'}))

    def test_stop_on_a_background_task_reaches_the_host(self):
        body = {'session': '%7', 'thread': THREAD, 'id': 'b1'}
        with patch.object(server, 'current_sessions', return_value=[self.config]), \
                patch.object(server, 'settings', return_value=self.config), \
                patch.object(server.pane_transition, 'check'), \
                patch.object(server.subagent_stop, 'stop', return_value={'ok': True, 'state': 'stopped'}) as stop:
            self.assertEqual(self.post('/mobile/api/subagent-stop', body), (200, {'ok': True, 'state': 'stopped'}))
        self.assertEqual(stop.call_args.args[:2], (self.config, 'b1'))


class StartingTests(unittest.TestCase):
    """A direct tab whose host does not answer yet, or has no session id yet, still opens as a normal chat (B1921)."""

    READS = ('footer', 'live', 'subagents', 'search?q=x')
    LOOKUPS = ('subagent?id=a1', 'subagent-task?id=b1', 'tool?id=t1', 'tool-image?id=t1', 'message-image?key=k1')

    def setUp(self):
        self.enterContext(patch.object(server.auth, 'MODE', 'token'))
        self.enterContext(patch.object(server.auth, 'token', return_value='test-token'))
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.pool = agy_acp.HostPool()
        self.addCleanup(self.pool.close_all)
        self.enterContext(patch.object(agy_acp, 'POOL', self.pool))
        self.enterContext(patch.object(paths, 'acp_runtime', return_value=self.folder))

    def entry(self, agent):
        base = {'id': '%7', 'tmux_session': 'main', 'label': 'main', 'position': '0.0', 'cwd': '/tmp', 'pane_pid': 1, 'pane_start': '1'}
        return dict(base, **agy_acp.discover_pane('%7', pool=self.pool, runtime_dir=self.folder, agent=agent))

    def get(self, entry, path):
        handler = server.Handler.__new__(server.Handler)
        handler.path = f'/mobile/api/{path}{"&" if "?" in path else "?"}session=%257'
        handler.command, handler.client_address, handler.close_connection = 'GET', ('127.0.0.1', 0), False
        handler.headers = {'Host': 'phone.test', 'Cookie': server.auth.COOKIE + '=' + server.auth.session_value()}
        handler.respond = Mock()
        with patch.object(server, 'sessions', return_value=[entry]), patch.object(server, 'settings', return_value=entry):
            handler.do_GET()
        handler.respond.assert_called_once()
        return handler.respond.call_args.args[:2]

    def check(self, agent, connected):
        entry = self.entry(agent)
        self.assertEqual('acp_instance' in entry, connected)
        self.assertNotIn('transcript', entry)
        status, chat = self.get(entry, 'chat')
        self.assertEqual(status, 200)
        self.assertEqual({key: chat[key] for key in ('messages', 'thread', 'agent', 'writable', 'session', 'agent_channel')},
                         {'messages': [], 'thread': None, 'agent': agent, 'writable': False, 'session': '%7', 'agent_channel': 'acp'})
        self.assertNotIn('unsupported', chat)
        for path in self.READS:
            with self.subTest(agent=agent, connected=connected, path=path):
                self.assertEqual(self.get(entry, path)[0], 200)
        for path in self.LOOKUPS:  # nothing to find yet: a refusal, not a dropped connection
            with self.subTest(agent=agent, connected=connected, path=path):
                self.assertIn('error', self.get(entry, path)[1])

    def test_a_host_that_does_not_answer_yet(self):
        for agent in agy_acp.ADAPTED:
            self.check(agent, connected=False)

    def test_a_host_without_a_session_id_yet(self):
        host = wiring._FakeHostServer(self.folder, pane='%7', session_id=None)
        self.addCleanup(host.close)
        for agent in agy_acp.ADAPTED:
            self.check(agent, connected=True)


class StopTaskTests(unittest.TestCase):
    """Stop on one background command (B1788). Claude must confirm it, and it never touches a terminal."""

    def setUp(self):
        self.host = hosts.make_host(agent='claude')
        self.spawn('b1')
        self.entry = {'id': '%7', 'agent': 'claude', 'thread': THREAD, 'agent_channel': 'acp'}

    def spawn(self, task_id, **fields):
        hosts.update(self.host, sessionUpdate='async_task_spawned', asyncTaskId=task_id, taskType='shell', name='sleep 9', **fields)

    def ask(self, task_id='b1', **fields):
        return hosts.call(self.host, self.host.dispatch, self.host.tether,
                          {'op': 'stop_task', 'session': self.host.session_id, 'task_id': task_id, **fields})

    def claude(self, **answer):
        hosts.agy(self.host, {'jsonrpc': '2.0', 'id': hosts.last_id(self.host, '_session/async_task/stop'), **answer})

    def test_it_succeeds_only_when_claude_confirms(self):
        for answer, code in (({'result': {'stopped': True}}, None), ({'result': {'stopped': False}}, 'agent_error'),
                             ({'result': {}}, 'agent_error'), ({'error': {'code': -1, 'message': 'no'}}, 'agent_error')):
            with self.subTest(answer=answer):
                reply = self.ask()
                self.assertFalse(reply.done)
                self.assertEqual(self.ask().code, 'busy')  # one open request per task
                self.claude(**answer)
                self.assertEqual(reply.code if code else reply.result, code or {'stopped': True})

    def test_only_a_listed_task_that_the_adapter_can_stop_is_sent(self):
        self.spawn('m1', canStop=False)
        for reply, code in ((self.ask('b2'), 'stale'), (self.ask('m1'), 'unsupported'), (self.ask(None), 'invalid'),
                            (self.ask(session='other'), 'stale')):
            self.assertEqual(reply.code, code)
        self.assertNotIn('_session/async_task/stop', [frame.get('method') for frame in hosts.frames(self.host)])

    def test_after_a_timeout_a_second_request_waits_for_the_late_answer(self):
        reply = self.ask()
        self.host.mono.now += self.host.config_timeout + 1
        self.host._run_timers()
        self.assertTrue(reply.done)
        self.assertEqual(self.ask().code, 'busy')
        self.claude(result={'stopped': False})
        self.assertFalse(self.ask().done)

    def stop(self, item, kind, **host):
        listed = {'agents': [], 'tasks': [], kind: [item]}
        with patch.object(subagent_stop.subagents, 'listing', return_value=listed), \
                patch.object(subagent_stop, 'bind', return_value=None), \
                patch.object(subagent_stop, 'confirm', return_value={'ok': True, 'state': 'stopped'}), \
                patch.object(agy_acp, 'stop_task', **host) as task, \
                patch.object(subagent_stop.terminal_input, 'verify') as terminal:
            try:
                return subagent_stop.stop(self.entry, item['id']), task
            finally:
                terminal.assert_not_called()

    def test_a_shell_goes_to_the_host_and_the_rest_names_the_way_out(self):
        shell = {'id': 'b1', 'kind': 'shell', 'state': 'running'}
        result, task = self.stop(shell, 'tasks')
        self.assertEqual(result, {'ok': True, 'state': 'stopped'})
        task.assert_called_once_with(self.entry, 'b1')
        with self.assertRaisesRegex(subagent_stop.StopError, 'did not stop'):
            self.stop(shell, 'tasks', side_effect=RuntimeError('Claude did not stop this task.'))
        for item, kind in ((dict(shell, kind='monitor'), 'tasks'), ({'id': 'a1', 'state': 'running'}, 'agents')):
            with self.subTest(kind=kind), self.assertRaisesRegex(subagent_stop.StopError, 'Switch to terminal'):
                self.stop(item, kind)

    def test_the_client_passes_the_task_and_reports_a_refusal(self):
        session = Mock()
        with patch.object(agy_acp, '_require_session', return_value=(session, {'session_id': THREAD})):
            session.call.return_value = {'ok': True, 'result': {'stopped': True}}
            agy_acp.stop_task(self.entry, 'b1')
            session.call.assert_called_once_with('stop_task', timeout=15.0, session=THREAD, task_id='b1')
            for reply, error in ((None, RuntimeError), ({'ok': False, 'code': 'stale', 'error': 'gone'}, agy_acp.HostStale),
                                 ({'ok': False, 'code': 'agent_error', 'error': 'no'}, RuntimeError)):
                session.call.return_value = reply
                with self.subTest(reply=reply), self.assertRaises(error):
                    agy_acp.stop_task(self.entry, 'b1')
            session.call.return_value = {'ok': False, 'code': 'invalid', 'error': "Unknown op 'stop_task'."}
            with self.assertRaisesRegex(RuntimeError, 'Restart the tab'):  # a host from before this operation
                agy_acp.stop_task(self.entry, 'b1')

    def test_mcp_is_refused_before_it_reaches_claude_and_antigravity_keeps_its_text(self):
        with patch.object(agy_acp, '_require_session', side_effect=AssertionError('reached the host')) as require:
            for text in ('/mcp', ' /mcp reconnect posthog'):
                with self.subTest(text=text), self.assertRaisesRegex(RuntimeError, 'Switch to terminal'):
                    agy_acp.send_prompt(self.entry, text)
            require.assert_not_called()
            for entry, text in ((self.entry, '/mcpx'), (self.entry, 'what is /mcp'), (dict(self.entry, agent='antigravity'), '/mcp')):
                with self.subTest(text=text), self.assertRaisesRegex(AssertionError, 'reached the host'):
                    agy_acp.send_prompt(entry, text)
        self.assertEqual(agy_acp.screen_write_refused({'agent': 'antigravity'}), agy_acp.SCREEN_WRITE_REFUSED)


class CloseTests(unittest.TestCase):
    """The switch and the restart end a direct tab's host only while it is idle."""

    def close(self, host, **fields):
        return hosts.call(host, host.dispatch, host.tether, {'op': 'close', 'session': host.session_id, **fields})

    def test_the_host_checks_and_closes_in_one_step(self):
        def own_turn(host):
            hosts.update(host, sessionUpdate='async_task_spawned', asyncTaskId='a', taskType='turn')

        def shell(host):
            hosts.update(host, sessionUpdate='async_task_spawned', asyncTaskId='b', taskType='shell', name='sleep 9')

        def unread(host):
            self.enterContext(patch.object(host, '_unread', return_value=[(('agy-out', None), 1)]))
        for work in (hosts.go, own_turn, shell, unread):
            with self.subTest(work.__name__):
                host = hosts.make_host(agent='claude')
                work(host)
                self.assertEqual(self.close(host, only_idle=True).code, 'busy')
                self.assertIsNone(host._shutdown)
        host = hosts.make_host(agent='claude')
        self.assertEqual(self.close(host, only_idle=True).result, {'closing': True})
        host = hosts.make_host(agent='claude')
        hosts.go(host)
        self.assertEqual(self.close(host).result, {'closing': True})  # closing the tab itself still ends the turn

    def test_the_caller_hears_a_refusal_an_unreachable_host_and_one_that_stays(self):
        session = Mock(closed=False)
        session.snapshot.return_value = {'pid': os.getpid(), 'session_id': THREAD}
        pool = Mock()
        pool._candidates.return_value = [{}]
        with patch.object(agy_acp, 'IDLE_CLOSE_WAIT', .1):
            for reply, text in (({'ok': False, 'error': 'Claude is working.'}, 'is working'),
                                (TimeoutError(), 'did not answer'), ({'ok': True, 'result': {}}, 'not stopped yet')):
                with self.subTest(text):
                    pool.connect.return_value = session
                    session.call.side_effect = [reply]
                    with self.assertRaisesRegex(agy_acp.HostError, text):
                        agy_acp.close_host('%7', pool=pool, only_idle=True, allowed_pids={1})
            pool.connect.return_value = None
            with self.assertRaisesRegex(agy_acp.HostError, 'could not reach'):
                agy_acp.close_host('%7', pool=pool, only_idle=True, allowed_pids={1})


    def test_a_missing_ready_file_does_not_prove_that_the_host_exited(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        (folder / 'file').touch()
        for name, runtime in (('no ready file yet', folder), ('unreadable folder', folder / 'file')):
            with self.subTest(name), patch.object(paths, 'acp_runtime', return_value=runtime):
                with self.assertRaisesRegex(restart_tab.Refused, 'could not reach'):
                    restart_tab._close_idle('%7', allowed_pids={1})
                self.assertIs(agy_acp.close_host('%7', allowed_pids={1}), False)  # closing the tab goes on

    def test_only_the_pane_proves_that_a_host_exited(self):
        for front, tree, host, gone in (('zsh', {1, 2}, False, True), ('zsh', {1, 2}, True, False),
                                        ('python3', {1, 2}, False, False), ('zsh', None, False, False)):
            with self.subTest(front=front, tree=tree, host=host), \
                    patch.object(agy_acp, 'pane_tree_pids', return_value=tree), \
                    patch.object(agy_acp, 'is_host_process', side_effect=lambda pid: host and pid == 2):
                run = Mock(return_value=Mock(stdout=front + '\n'))
                self.assertIs(restart_tab._host_gone(run, '%7', '/bin/zsh'), gone)
        run = Mock(side_effect=subprocess.TimeoutExpired('tmux', 5))
        self.assertIs(restart_tab._host_gone(run, '%7', '/bin/zsh'), False)


class SettingTests(unittest.TestCase):
    def test_a_claude_start_needs_every_setting_confirmed(self):
        for wanted, kept in (({'model': 'gemini-4-carbon'}, {'model'}), ({'model': 'not-offered'}, set())):
            with self.subTest(wanted):
                host = hosts.make_host(agent='claude')
                host.keep = kept
                with self.assertRaises(hosts.agy_acp_host.StartError):
                    host._apply_config(wanted)
        host = hosts.make_host(agent='claude')
        host._apply_config({'effort': 'high', 'mode': 'plan'})  # this model has no effort setting
        self.assertEqual(host.desired, {'mode': 'plan'})
        effort = {'id': 'effort', 'type': 'select', 'name': 'Effort', 'currentValue': 'low',
                  'options': [{'value': 'low', 'name': 'Low'}, {'value': 'high', 'name': 'High'}]}
        for wanted, kept in (('high', {'effort'}), ('max', set())):
            with self.subTest(wanted):
                host = hosts.make_host(agent='claude')
                host.config_options.append(dict(effort))
                host.keep = kept
                with self.assertRaises(hosts.agy_acp_host.StartError):
                    host._apply_config({'effort': wanted})


class OwnTurnTests(unittest.TestCase):
    """Claude starts a turn by itself when background work ends. Its approvals and Stop must bind to that turn."""

    def setUp(self):
        self.host = hosts.make_host(agent='claude')

    def test_an_own_turn_is_a_real_turn_and_blocks_a_second_prompt(self):
        hosts.update(self.host, sessionUpdate='async_task_spawned', asyncTaskId='a', taskType='turn')
        self.assertEqual((self.host.state, self.host.turn['auto']), ('working', 'a'))
        self.assertEqual(hosts.go(self.host).code, 'busy')
        hosts.update(self.host, sessionUpdate='async_task_state_update', asyncTaskId='a', state='completed')
        self.assertEqual((self.host.state, self.host.turn), ('idle', None))

    def test_background_work_is_listed_until_it_ends(self):
        hosts.update(self.host, sessionUpdate='async_task_spawned', asyncTaskId='b', taskType='shell', name='sleep 9')
        self.assertIsNone(self.host.turn)
        self.assertEqual([task['name'] for task in self.host.snapshot()['tasks']], ['sleep 9'])
        hosts.update(self.host, sessionUpdate='async_task_state_update', asyncTaskId='b', state='running')
        self.assertEqual(len(self.host.tasks), 1)
        hosts.update(self.host, sessionUpdate='async_task_state_update', asyncTaskId='b', state='completed')
        self.assertEqual(self.host.tasks, {})


if __name__ == '__main__':
    sys.exit(unittest.main())

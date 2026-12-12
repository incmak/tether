"""B1379: agents cannot answer prompt cards; the canary answers only its own test pane."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import importlib.util
import json
import os
import socket
import subprocess
import tempfile
import textwrap
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import answer_gate
import caller_pane
import claude_canary
import codex_canary
import post_routes
import procinfo
import server
from test_tts import handler as fake_handler

AGENT_HEADERS = (
    {'X-Tether-Client': 'agent-cli'},
    {'X-Tether-Pane': '%4'},
    {'X-Tether-Hook': 'fixture-hook'},
    {'X-Tether-Hook-Mac': 'fixture-mac'},
    {'X-Tether-Client': 'web', 'X-Tether-Pane': '%4'},
)
LOOPBACK = ('127.0.0.1', 50123)
TAILNET = ('100.64.0.7', 50123)


def request(headers=None, peer=LOOPBACK, connection=True):
    return SimpleNamespace(headers=dict(headers or {}), client_address=peer,
                           connection=Mock() if connection else None)


class RefusalTests(unittest.TestCase):
    def refusal(self, headers=None, *, found=None, peer=LOOPBACK, grant=None, body=None, error=None,
                path='/mobile/api/approval'):
        locate = Mock(side_effect=error, return_value=found)
        grant = grant or Mock(return_value=False)
        result = answer_gate.refusal(request(headers, peer), body or {'session': '%7'}, path=path, locate=locate,
                                     grant=grant)
        return result, locate, grant

    def test_every_answer_route_is_gated(self):
        for path in ('/mobile/api/approval', '/mobile/api/menu', '/mobile/api/pick', '/mobile/api/dialog',
                     '/mobile/api/key', '/mobile/api/type', '/mobile/api/prompt-action', '/mobile/api/mode',
                     '/mobile/api/ask-answer', '/mobile/api/task-tree/answer', '/mobile/api/model-options',
                     '/mobile/api/model', '/mobile/api/login/code', '/mobile/api/review-grant',
                     '/mobile/api/review-stalled'):
            self.assertTrue(answer_gate.handles(path), path)
        self.assertTrue(answer_gate.handles('/mobile/api/message', {'mode': 'shell', 'message': 'y'}))
        for path, body in (('/mobile/api/message', {'mode': 'chat'}), ('/mobile/api/message', None),
                           ('/mobile/api/agent-tab', None), ('/mobile/api/chat', None),
                           ('/mobile/api/ask-hook', None), ('/mobile/api/work/answer', None)):
            self.assertFalse(answer_gate.handles(path, body), path)
        for path in ('/mobile/api/work/answer', '/mobile/api/work/answer?x=1', '/mobile/api/work/stage',
                     '/mobile/api/browser/signed/allow', '/mobile/api/browser/signed/allow?x=1',
                     '/mobile/api/browser/signed/deny', '/mobile/api/browser/signed/policy', '/mobile/api/review-link',
                     '/terminal/live/', '/terminal/live/token', '/terminal/live/ws',
                     # r3: a POST path with no row fails closed (early() runs only for POST).
                     '/mobile/api/work/list', '/mobile/api/browser/signed'):
            self.assertTrue(answer_gate.early(path), path)
        for path in ('/mobile/api/approval', '/terminal/', '/mobile/api/agent-tab', '/mobile/api/message',
                     '/mobile/api/share/uploads/u1'):
            self.assertFalse(answer_gate.early(path), path)

    def test_agent_headers_are_refused_before_any_socket_lookup(self):
        for headers in AGENT_HEADERS:
            for peer in (LOOPBACK, TAILNET):
                with self.subTest(headers=headers, peer=peer):
                    result, locate, _ = self.refusal(headers, peer=peer)
                    self.assertEqual(result, (403, {'error': answer_gate.AGENT_MESSAGE}))
                    locate.assert_not_called()

    def test_a_caller_in_a_tmux_pane_is_refused_without_any_header(self):
        for headers in ({}, {'X-Tether-Client': 'web', 'User-Agent': 'Mozilla/5.0 Firefox/130.0'}):
            with self.subTest(headers=headers):
                result, locate, _ = self.refusal(headers, found=(4321, '%3'))
                self.assertEqual(result, (403, {'error': answer_gate.AGENT_MESSAGE}))
                locate.assert_called_once()

    def test_browser_callers_pass(self):
        # Tailnet peer; Tailscale Serve under another user (no owner of this user); a process outside every pane.
        for peer, found in ((TAILNET, None), (LOOPBACK, None), (LOOPBACK, (4321, None))):
            with self.subTest(peer=peer, found=found):
                result, locate, _ = self.refusal({'X-Tether-Client': 'web'}, found=found, peer=peer)
                self.assertIsNone(result)
                self.assertEqual(locate.called, peer == LOOPBACK)

    def test_an_unfinished_lookup_refuses_with_503(self):
        result, _, _ = self.refusal({}, error=caller_pane.Unknown)
        self.assertEqual(result, (503, {'error': caller_pane.UNKNOWN_MESSAGE}))

    def test_canary_passes_only_with_a_grant_for_its_own_pane(self):
        for profile in (claude_canary.CLAUDE, codex_canary.CODEX):
            for found in ((555, '%3'), (555, None)):
                with self.subTest(profile=profile.slug, found=found):
                    grant = Mock(return_value=True)
                    result, _, _ = self.refusal({'X-Tether-Client': profile.slug}, found=found, grant=grant,
                                                body={'session': '%7', 'pane': '%9'})
                    self.assertIsNone(result)
                    grant.assert_called_once_with(555, '%7', profile=profile)

    def test_canary_header_passes_only_on_the_routes_the_canaries_call(self):
        # task-tree/answer targets body['pane'], so a grant for 'session' must not open it (nor the other routes).
        for path in sorted(answer_gate.ROUTES):
            with self.subTest(path=path):
                result, _, grant = self.refusal({'X-Tether-Client': 'codex-canary'}, found=(555, None),
                                                grant=Mock(return_value=True), path=path,
                                                body={'session': '%7', 'pane': '%9'})
                if path in answer_gate.CANARY_ROUTES:
                    self.assertIsNone(result)
                else:
                    self.assertEqual(result, (403, {'error': answer_gate.CANARY_MESSAGE}))
                    grant.assert_not_called()
        self.assertEqual(answer_gate.CANARY_ROUTES, {
            '/mobile/api/approval', '/mobile/api/menu', '/mobile/api/pick', '/mobile/api/key', '/mobile/api/ask-answer',
            '/mobile/api/model-options', '/mobile/api/model'})

    def test_canary_header_without_a_grant_is_refused(self):
        refused = (403, {'error': answer_gate.CANARY_MESSAGE})
        for found, peer in (((555, '%3'), LOOPBACK), ((555, None), LOOPBACK), (None, LOOPBACK), (None, TAILNET)):
            with self.subTest(found=found, peer=peer):
                result, _, grant = self.refusal({'X-Tether-Client': 'claude-canary'}, found=found, peer=peer)
                self.assertEqual(result, refused)
                if found is None:
                    grant.assert_not_called()
        # An agent header wins over the canary header.
        result, _, grant = self.refusal({'X-Tether-Client': 'agent-cli', 'X-Tether-Pane': '%3'}, found=(555, '%3'),
                                        grant=Mock(return_value=True))
        self.assertEqual(result, (403, {'error': answer_gate.AGENT_MESSAGE}))
        grant.assert_not_called()


@unittest.skipIf(procinfo.DARWIN, 'Linux /proc socket proof')
class RealSocketTests(unittest.TestCase):
    """The real socket table proves this test process holds the socket; the pane list decides the answer."""

    def test_the_socket_holder_pane_decides(self):
        with socket.create_server(('127.0.0.1', 0)) as listener, \
                socket.create_connection(listener.getsockname()) as client:
            accepted, peer = listener.accept()
            with accepted:
                served = SimpleNamespace(headers={}, client_address=peer, connection=accepted)
                for panes, expected in ((f'%9 {os.getpid()}\n', (403, {'error': answer_gate.AGENT_MESSAGE})),
                                        ('%9 4194999\n', None)):
                    with self.subTest(panes=panes):
                        def locate(handler, panes=panes):
                            return caller_pane.locate(handler, pane_reader=lambda _: panes)

                        self.assertEqual(answer_gate.refusal(served, {}, path='/mobile/api/key', locate=locate),
                                         expected)
                self.assertIsNotNone(client)


class RouteTests(unittest.TestCase):
    """The refusal comes before the route reads the pane or sends a key."""

    def post(self, path, headers, body=None):
        value = fake_handler(path, body or {'session': '%1', 'thread': 't'})
        value.headers.update(headers)
        value.client_address = TAILNET
        with patch.object(server, 'choose') as choose, patch.object(server.subprocess, 'run') as run, \
                patch.object(server, 'respond_approval') as respond:
            value.do_POST()
        status = value.send_response.call_args.args[0]
        return status, json.loads(value.wfile.getvalue()), choose, run, respond

    def test_agent_callers_are_refused_on_every_answer_route(self):
        for path in sorted(answer_gate.ROUTES):
            for headers in AGENT_HEADERS[:3]:
                with self.subTest(path=path, headers=headers):
                    status, payload, choose, run, respond = self.post(path, headers)
                    self.assertEqual((status, payload), (403, {'error': answer_gate.AGENT_MESSAGE}))
                    choose.assert_not_called()
                    run.assert_not_called()
                    respond.assert_not_called()

    def test_agent_callers_are_refused_on_a_shell_message(self):
        for headers in AGENT_HEADERS[:3]:
            with self.subTest(headers=headers):
                status, payload, choose, run, _ = self.post(
                    '/mobile/api/message', headers, {'session': '%1', 'thread': None, 'mode': 'shell', 'message': 'y'})
                self.assertEqual((status, payload), (403, {'error': answer_gate.AGENT_MESSAGE}))
                choose.assert_not_called()
                run.assert_not_called()

    def test_a_plain_message_never_types_into_a_shell_pane(self):
        # The gate checks mode 'shell' only. A message without it must not reach shell_submit: the pane list marks
        # a shell pane not writable (agents.py), so the plain send refuses.
        shell = {'id': '%1', 'agent': 'shell', 'thread': None, 'writable': False}
        for headers in AGENT_HEADERS[:3]:
            with self.subTest(headers=headers):
                value = fake_handler('/mobile/api/message', {'session': '%1', 'thread': None, 'message': 'y'})
                value.headers.update(headers)
                value.client_address = TAILNET
                with patch.object(server, 'choose', return_value=shell), \
                        patch.object(server, 'shell_submit') as submit, \
                        patch.object(server.subprocess, 'run') as run:
                    value.do_POST()
                self.assertGreaterEqual(value.send_response.call_args.args[0], 400)
                submit.assert_not_called()
                run.assert_not_called()

    def test_agent_callers_cannot_answer_the_work_board(self):
        for headers in AGENT_HEADERS[:3]:
            with self.subTest(headers=headers), patch.object(server.work_api, 'post') as work:
                status, payload, _, _, _ = self.post('/mobile/api/work/answer', headers,
                                                     {'item': 'W1', 'ask': 'a1', 'answer': 'Build'})
                self.assertEqual((status, payload), (403, {'error': answer_gate.AGENT_MESSAGE}))
                work.assert_not_called()
        value = fake_handler('/mobile/api/work/answer', {'item': 'W1'})
        value.headers.update({'X-Tether-Client': 'web'})
        value.client_address = TAILNET
        with patch.object(server.work_api, 'post') as work:
            value.do_POST()
        work.assert_called_once()

    def test_agent_callers_cannot_open_the_live_terminal(self):
        for headers in AGENT_HEADERS[:3]:
            with self.subTest(headers=headers):
                value = fake_handler('/terminal/live/', {})
                value.command = 'GET'
                value.headers.update(headers)
                value.client_address = TAILNET
                with patch.object(server.Handler, 'deny', return_value=False), \
                        patch.object(server.Handler, 'proxy_terminal') as proxy:
                    value.do_GET()
                self.assertEqual(value.send_response.call_args.args[0], 403)
                proxy.assert_not_called()
        value = fake_handler('/terminal/live/', {})
        value.command = 'GET'
        value.headers.update({'X-Tether-Client': 'web'})
        value.client_address = TAILNET
        with patch.object(server.Handler, 'deny', return_value=False), \
                patch.object(server.Handler, 'proxy_terminal') as proxy:
            value.do_GET()
        proxy.assert_called_once()

    def test_agent_callers_cannot_take_maks_decisions(self):
        # r2 #1, #2, #4: a grant of the signed-in browser, a review link that resets the round cap, and a work board
        # stage (it clears a Needs you question and records Mak) are Mak's. A query string does not skip the gate.
        routes = (('/mobile/api/browser/signed/allow', 'browser_api', 'post', {'id': 'g1'}),
                  ('/mobile/api/browser/signed/allow?x=1', 'browser_api', 'post', {'id': 'g1'}),
                  ('/mobile/api/browser/signed/deny', 'browser_api', 'post', {'id': 'g1'}),
                  ('/mobile/api/browser/signed/policy', 'browser_api', 'post', {'agents': 'allow'}),
                  ('/mobile/api/review-link', 'agent_tabs', 'link_pair', {'worker': '%1', 'reviewer': '%2'}),
                  ('/mobile/api/work/stage', 'work_api', 'post', {'item': 'W1', 'stage': 'build'}))
        pane = Mock(return_value=(4321, '%4'))
        for path, module, name, body in routes:
            for headers, peer in [*((headers, TAILNET) for headers in AGENT_HEADERS), ({}, LOOPBACK)]:
                with self.subTest(path=path, headers=headers), \
                        patch.object(getattr(server, module), name) as route, \
                        patch.object(server.caller_pane, 'locate', pane):
                    value = fake_handler(path, body)
                    value.headers.update(headers)
                    value.client_address, value.connection = peer, Mock()
                    value.do_POST()
                    self.assertEqual((value.send_response.call_args.args[0], json.loads(value.wfile.getvalue())),
                                     (403, {'error': answer_gate.AGENT_MESSAGE}))
                    route.assert_not_called()
            # Mak's browser and phone (Tailscale Serve: a socket of another user) still decide.
            for headers, peer, found in (({'X-Tether-Client': 'web'}, TAILNET, None),
                                         ({'X-Tether-Client': 'web'}, LOOPBACK, None)):
                with self.subTest(path=path, browser=peer), \
                        patch.object(getattr(server, module), name, return_value={}) as route, \
                        patch.object(server.caller_pane, 'locate', return_value=found):
                    value = fake_handler(path, body)
                    value.headers.update(headers)
                    value.client_address, value.connection = peer, Mock()
                    value.do_POST()
                    route.assert_called_once()
        # A failed lookup refuses with 503 and records nothing.
        with patch.object(server.work_api, 'post') as route, \
                patch.object(server.caller_pane, 'locate', side_effect=caller_pane.Unknown):
            value = fake_handler('/mobile/api/work/stage', {'item': 'W1', 'stage': 'build'})
            value.headers.update({'X-Tether-Client': 'web'})
            value.client_address, value.connection = LOOPBACK, Mock()
            value.do_POST()
            self.assertEqual(value.send_response.call_args.args[0], 503)
            route.assert_not_called()

    def test_a_browser_approval_still_answers(self):
        entry = dict(id='%1', thread='t', agent='codex', writable=True)
        value = fake_handler('/mobile/api/approval', {'session': '%1', 'thread': 't', 'approval': 'a1',
                                                       'action': 'approve'})
        value.headers.update({'X-Tether-Client': 'web', 'User-Agent': 'Mozilla/5.0 Firefox/130.0'})
        value.client_address = TAILNET
        with patch.object(server, 'choose', return_value=entry), patch.object(server, '_check_pane_write'), \
                patch.object(server.pane_transition, 'check'), patch.object(server, 'screen_write'), \
                patch.object(server.delegate, 'source_title', return_value='Tab'), \
                patch.object(server, 'respond_approval') as respond:
            value.do_POST()
        self.assertEqual(value.send_response.call_args.args[0], 200, value.wfile.getvalue())
        respond.assert_called_once()


class GrantTests(unittest.TestCase):
    def setUp(self):
        self.record = dict(version='2.1.346', pid=555, process_start='77', pane='%7', pane_pid=900, server_pid=12,
                           session='tether-canary-x', started=1000.0)
        self.enterContext(patch.object(claude_canary, '_process_start', side_effect=lambda pid: {555: '77'}.get(pid)))
        self.identity = self.enterContext(patch.object(claude_canary, '_pane_identity', return_value=(900, 12)))

    def save(self, profile=claude_canary.CLAUDE, **changes):
        claude_canary._save({'checked': {}, 'running': dict(self.record, **changes), 'attempts': {}}, profile)

    def grant(self, pid=555, pane='%7', profile=claude_canary.CLAUDE, now=1600.0):
        return claude_canary.answer_grant(pid, pane, profile=profile, run=Mock(), now=lambda: now)

    def test_a_finished_or_old_run_grants_nothing(self):
        self.save(finished=True)
        self.assertFalse(self.grant())
        for started in (None, '1000', True):
            with self.subTest(started=started):
                self.save(started=started)
                self.assertFalse(self.grant())
        self.save()
        # Pinned at 2 hours, not read from the constant: a change of GRANT_SECONDS must fail here (r2 #7).
        self.assertTrue(self.grant(now=1000.0 + 7200))
        self.assertFalse(self.grant(now=1000.0 + 7201))
        self.assertFalse(self.grant(now=999.0))  # a start time in the future

    def test_the_running_canary_may_answer_its_own_pane(self):
        for profile in (claude_canary.CLAUDE, codex_canary.CODEX):
            with self.subTest(profile=profile.slug):
                self.save(profile)
                self.assertTrue(self.grant(profile=profile))
        self.identity.assert_called_with(unittest.mock.ANY, '%7', 'tether-canary-x')

    def test_anything_else_is_refused(self):
        self.save()
        self.assertFalse(self.grant(pid=556))
        self.assertFalse(self.grant(pane='%8'))
        self.assertFalse(self.grant(pane=None))
        self.assertFalse(self.grant(profile=codex_canary.CODEX))  # no Codex run is recorded
        for changes in ({'process_start': '78'}, {'process_start': None}, {'pane_pid': 901}, {'pid': None}):
            with self.subTest(changes=changes):
                self.save(**changes)
                self.assertFalse(self.grant())
        self.save()
        for identity in (None, (900, 13), subprocess.TimeoutExpired('tmux', 5),
                         claude_canary.CanaryError('Could not read the canary pane identity')):
            with self.subTest(identity=identity):
                if isinstance(identity, Exception):
                    self.identity.side_effect = identity
                else:
                    self.identity.side_effect, self.identity.return_value = None, identity
                self.assertFalse(self.grant())

    def test_no_running_canary_refuses(self):
        claude_canary._save({'checked': {}, 'running': None, 'attempts': {}})
        self.assertFalse(self.grant())



class AgentCommandTests(unittest.TestCase):
    """The agent commands and the Claude ask hook still work from a pane (B1379 r3). A real server on a local port
    takes the real requests, and the socket lookup says that the caller sits in pane %4: a gated route would refuse."""

    def setUp(self):
        import tempfile
        import threading
        from http.server import ThreadingHTTPServer
        root = self.enterContext(tempfile.TemporaryDirectory())
        token = os.path.join(root, 'token')
        with open(token, 'w') as handle:
            handle.write('fixture-secret')
        from pathlib import Path
        self.enterContext(patch.object(server.auth, 'TOKEN_FILE', Path(token)))
        self.locate = self.enterContext(patch.object(caller_pane, 'locate', return_value=(os.getpid(), '%4')))
        self.enterContext(patch.object(caller_pane, 'verify'))
        self.enterContext(patch.object(server, '_check_pane_write'))
        self.routes = []
        # Each route an agent command reached must be an agent-allowed row of the table.
        self.addCleanup(lambda: [self.assertEqual(answer_gate.POST_ROUTES[answer_gate.API + name][0],
                                                  answer_gate.AGENT, name) for name in self.routes])

        def route(name, reply):
            def serve(handler, *args, **kwargs):
                self.routes.append(name)
                handler.respond(200, reply(*args, **kwargs) if callable(reply) else reply)
            return serve

        self.enterContext(patch.object(server.agent_tabs, 'serve', route(
            'agent-tab', {'session': 'tether', 'working': [], 'unknown': [], 'tabs': []})))
        self.enterContext(patch.object(server.coordinator, 'serve', route('coordinator', {'tabs': []})))
        self.enterContext(patch.object(server.Handler, 'watch_post',
                                       lambda handler, body: route('watches', {'watches': []})(handler)))

        def ask(body, choose, reply_key=None):
            result = {'accepted': True}
            return dict(result, mac=server.ask_bridge.reply_mac(reply_key, body['challenge'], body['action'], result))

        self.enterContext(patch.object(server.ask_bridge, 'serve', route('ask-hook', ask)))
        httpd = self.enterContext(ThreadingHTTPServer(('127.0.0.1', 0), server.Handler))
        listener = threading.Thread(target=httpd.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        listener.start()
        self.addCleanup(listener.join, 5)
        self.addCleanup(httpd.shutdown)
        self.enterContext(patch.dict(os.environ, {'MOBILE_TMUX_PORT': str(httpd.server_address[1]),
                                                  'TMUX_PANE': '%4'}))

    def run_cli(self, module, *argv):
        import contextlib
        import io
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = module.main(list(argv))
        self.assertEqual(code, 0, err.getvalue())

    def test_agent_commands_reach_their_routes_from_a_pane(self):
        import agent_backlog_cli
        import agent_coordinator_cli
        import agent_tab_cli
        import agent_watch_cli
        self.run_cli(agent_tab_cli, 'list')
        self.run_cli(agent_coordinator_cli, 'tabs')
        self.run_cli(agent_watch_cli, 'list')
        self.assertEqual(agent_backlog_cli._working_tabs(), ([], []))  # `next` asks which tabs work
        self.assertEqual(self.routes, ['agent-tab', 'coordinator', 'watches', 'agent-tab'])

    def test_the_reminder_command_needs_no_server_route(self):
        # agent_reminder_cli writes the reminder store in this process, so no route of the gate is in its path.
        import agent_reminder_cli
        import paths
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as root, patch.object(paths, 'TETHER', Path(root)), \
                patch('urllib.request.urlopen') as urlopen:
            self.run_cli(agent_reminder_cli, 'add', 'Check the build', '--at', 'in 2h')
            self.run_cli(agent_reminder_cli, 'list')
        urlopen.assert_not_called()
        self.assertEqual(self.routes, [])

    def test_the_claude_ask_hook_registers_from_a_pane(self):
        request = server.ask_bridge.hook_request({'port': int(os.environ['MOBILE_TMUX_PORT'])})
        self.assertEqual(request({'action': 'register', 'pane': '%4'}), {'accepted': True})
        self.assertEqual(self.routes, ['ask-hook'])

    def test_the_same_pane_is_refused_on_a_mak_route(self):
        # The control: this setup does refuse a gated route, so the passes above are not a gate that is off.
        import agent_tab_cli
        opener, request = agent_tab_cli.connection({'id': 'g1'}, '/mobile/api/browser/signed/allow')
        from urllib.error import HTTPError
        with self.assertRaises(HTTPError) as caught:
            opener.open(request, timeout=10)
        self.assertEqual(caught.exception.code, 403)
        self.assertEqual(json.loads(caught.exception.read())['error'], answer_gate.AGENT_MESSAGE)

MAK_ROUTES = sorted(path for path, (kind, _) in answer_gate.POST_ROUTES.items() if kind == answer_gate.MAK)
AGENT_ROUTES = sorted(path for path, (kind, _) in answer_gate.POST_ROUTES.items() if kind == answer_gate.AGENT)


class RouteTableTests(unittest.TestCase):
    """r3: every POST route the server dispatches is classified, and every mak-only one goes through the gate."""

    def test_every_post_route_the_server_dispatches_is_in_the_table(self):
        found = post_routes.server_routes()
        self.assertGreater(len(found), 200)
        self.assertEqual(sorted(found - answer_gate.POST_ROUTES.keys()), [],
                         'Add each new route to answer_gate.POST_ROUTES as mak-only or agent-allowed.')
        self.assertEqual(sorted(answer_gate.POST_ROUTES.keys() - found), [], 'Remove the rows of gone routes.')
        for path, (kind, reason) in answer_gate.POST_ROUTES.items():
            with self.subTest(path=path):
                self.assertIn(kind, (answer_gate.MAK, answer_gate.AGENT))
                self.assertGreater(len(reason.split()), 3)

    def test_discovery_finds_a_new_route_of_each_kind(self):
        # A new name in a handles() module, a constant compared with the path in do_POST, and a share route.
        with tempfile.TemporaryDirectory() as folder:
            source = os.path.join(folder, 'new_api.py')
            with open(source, 'w') as file:
                file.write(textwrap.dedent('''
                    PREFIX = '/mobile/api/new/'
                    GRANT = PREFIX + 'grant-all'
                    def handles(path):
                        return path.split('?', 1)[0].startswith(PREFIX)
                    def post(handler, body):
                        name = handler.path.split('?', 1)[0][len(PREFIX):]
                        if name == 'grant':
                            return 1
                        if handler.path in (GRANT,):
                            return 2
                '''))
            spec = importlib.util.spec_from_file_location('new_api', source)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            routes = post_routes.module_routes(module)
        self.assertEqual(routes, {'/mobile/api/new/grant', '/mobile/api/new/grant-all'})
        found = post_routes.server_routes()
        for path in ('/mobile/api/approval', '/mobile/api/review-link', '/mobile/api/browser/signed/allow',
                     '/mobile/api/work/stage', '/mobile/api/attention/handled', '/mobile/api/share/upload',
                     '/mobile/api/agent-tab', '/mobile/api/ask-hook'):
            self.assertIn(path, found)

    def test_mak_only_routes_are_gated_and_agent_allowed_routes_are_not(self):
        for path in MAK_ROUTES:
            with self.subTest(path=path):
                self.assertTrue(answer_gate.early(path) or answer_gate.handles(path, {}))
        for path in AGENT_ROUTES:
            with self.subTest(path=path):
                self.assertFalse(answer_gate.early(path) or answer_gate.handles(path, {}))

    def test_agent_callers_are_refused_on_every_mak_only_route_before_it_runs(self):
        pane = Mock(return_value=(4321, '%4'))
        # A query string either meets the gate too or matches no route (404); it never reaches the route.
        for path in [*MAK_ROUTES, *(path + '?x=1' for path in MAK_ROUTES)]:
            for headers, peer in ((AGENT_HEADERS[0], TAILNET), (AGENT_HEADERS[3], TAILNET), ({}, LOOPBACK)):
                with self.subTest(path=path, headers=headers), \
                        patch.object(server.caller_pane, 'locate', pane), \
                        patch.object(server.subprocess, 'run') as run, patch.object(server, 'choose') as choose:
                    value = fake_handler(path, {'session': '%1', 'thread': 't'})
                    value.headers.update(headers)
                    value.client_address, value.connection = peer, Mock()
                    value.do_POST()
                    status, payload = value.send_response.call_args.args[0], json.loads(value.wfile.getvalue())
                    if '?' in path and status == 404:
                        self.assertEqual(payload, {'error': 'Not found'})
                    else:
                        self.assertEqual((status, payload), (403, {'error': answer_gate.AGENT_MESSAGE}))
                    if answer_gate.early(path):
                        self.assertEqual(value.rfile.tell(), 0)
                    run.assert_not_called()
                    choose.assert_not_called()

    def test_every_prefix_route_is_in_the_table_and_an_unclassified_path_is_mak_only(self):
        self.assertEqual(post_routes.server_prefixes(), answer_gate.POST_PREFIXES.keys())
        self.assertEqual(answer_gate.POST_PREFIXES.keys() & answer_gate.POST_ROUTES.keys(), set())
        # A route that discovery misses fails closed for agents; an id under an agent-allowed prefix does not.
        for path in ('/mobile/api/brand-new', '/mobile/api/files/brand-new', '/mobile/api/groups/brand-new?x=1'):
            self.assertTrue(answer_gate.early(path), path)
        for path in ('/mobile/api/share/uploads/u1', '/mobile/api/share/uploads/u1/cancel',
                     '/mobile/api/share/thumb/f1', '/mobile/login'):
            self.assertFalse(answer_gate.early(path), path)

    def test_discovery_finds_whole_paths_compared_with_a_name_and_id_prefixes(self):
        # groups_api checks PREFIX + name in WRITES and reaches some names by fall-through; share_api reads ids.
        with tempfile.TemporaryDirectory() as folder:
            source = os.path.join(folder, 'grouped_api.py')
            with open(source, 'w') as file:
                file.write(textwrap.dedent('''
                    PREFIX = '/mobile/api/grouped/'
                    WRITES = {PREFIX + name for name in ('make', 'drop')}
                    def handles(path):
                        return path.split('?', 1)[0].startswith(PREFIX)
                    def post(handler, body):
                        name = handler.path.split('?', 1)[0][len(PREFIX):]
                        if PREFIX + name not in WRITES and not name.startswith('item/'):
                            return 0
                        return 1 if name == 'make' else 2
                '''))
            spec = importlib.util.spec_from_file_location('grouped_api', source)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            self.assertEqual(post_routes.module_routes(module), {'/mobile/api/grouped/make', '/mobile/api/grouped/drop'})
            self.assertEqual(post_routes.module_routes(module, prefixed=True) - post_routes.module_routes(module),
                             {'/mobile/api/grouped/item/'})
        self.assertIn('/mobile/api/groups/remove', post_routes.server_routes())

    def test_the_update_checks_never_meet_the_early_gate(self):
        # gate() reads no body, so a canary on an early route could not show its own pane and would be refused.
        self.assertEqual(answer_gate.CANARY_ROUTES & answer_gate.EARLY, set())
        self.assertTrue(answer_gate.CANARY_ROUTES <= answer_gate.ROUTES)

    def test_an_agent_cannot_turn_on_its_own_full_auto_but_still_saves_other_prefs(self):
        pane = Mock(return_value=(4321, '%4'))
        cases = (
            ({'agyFullAuto': True}, AGENT_HEADERS[0], TAILNET, 403),
            ({'fridayActs': True, 'theme': 'dark'}, {}, LOOPBACK, 403),
            ({'theme': 'dark'}, AGENT_HEADERS[0], TAILNET, 400),
            ({'agyFullAuto': False}, {}, TAILNET, 400),  # Mak's phone or browser
        )
        for changes, headers, peer, expected in cases:
            with self.subTest(changes=changes, headers=headers), \
                    patch.object(server.caller_pane, 'locate', pane), \
                    patch.object(server.prefs_sync, 'load', return_value={'prefs': {}}), \
                    patch.object(server.prefs_sync, 'save', side_effect=ValueError('saved')) as save:
                value = fake_handler('/mobile/api/prefs', {'changes': changes})
                value.headers.update(headers)
                value.client_address, value.connection = peer, Mock()
                value.do_POST()
                status, payload = value.send_response.call_args.args[0], json.loads(value.wfile.getvalue())
                self.assertEqual(status, expected)
                if expected == 403:
                    self.assertEqual(payload, {'error': answer_gate.AGENT_MESSAGE})
                    save.assert_not_called()
                else:
                    self.assertEqual(payload, {'error': 'saved'})
                    save.assert_called_once()


if __name__ == '__main__':
    unittest.main()

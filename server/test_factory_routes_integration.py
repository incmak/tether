"""Integration tests for Factory/Command Center routes, auth/gating, passkeys,
Claude hold_epoch + screen_reply, Antigravity DeliveryUnknown, approvals, and startup receipts."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import ast
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import agy_acp
import answer_gate
import approval
import approval_rules
import ask_bridge
import auth
import command_auto
import command_history
import command_router
import factory_goals
import paths
import post_routes
import server
import terminal_input
import write_auth


TAILNET = ('100.64.0.7', 50123)
NEW_POST_ROUTES = (
    '/mobile/api/approval-rules',
    '/mobile/api/command/execute',
    '/mobile/api/command/route',
    '/mobile/api/command/record',
    '/mobile/api/factory/goals',
)
NEW_GET_ROUTES = (
    '/mobile/api/approval-rules',
    '/mobile/api/command/auto',
    '/mobile/api/command/receipt?op=op12345678',
    '/mobile/api/factory/goals',
)


def make_handler(path, body=None, *, method='POST', headers=None, signed_in=True, peer=TAILNET):
    handler = server.Handler.__new__(server.Handler)
    handler.path = path
    handler.command = method
    handler.client_address = peer
    handler.connection = Mock()
    handler.close_connection = False
    raw = json.dumps(body).encode('utf-8') if body is not None else b''
    base_headers = {
        'Host': 'phone.test',
        'Origin': 'https://phone.test',
        'X-Codex-Mobile': '1',
        'X-Tether-Client': 'web',
        'Content-Length': str(len(raw)),
    }
    if signed_in:
        base_headers['Cookie'] = f'{auth.COOKIE}=signed-in-fixture'
    if headers:
        base_headers.update(headers)
    handler.headers = base_headers
    handler.rfile = io.BytesIO(raw)
    handler.wfile = io.BytesIO()
    handler.send_response = Mock()
    handler.send_header = Mock()
    handler.end_headers = Mock()
    return handler


def response_of(handler):
    status = handler.send_response.call_args.args[0]
    raw = handler.wfile.getvalue()
    return status, json.loads(raw) if raw else None


class ApprovalActionAndPasskeyTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'CONFIG', root / 'config'))
        self.enterContext(patch.object(approval, '_CHALLENGES', {}))

    def test_approval_options_accepts_approval_rule_without_server_monkey_patch(self):
        self.assertIn(approval_rules.PASSKEY_ACTION, approval.ACTIONS)
        server_source = (Path(__file__).resolve().parent / 'server.py').read_text(encoding='utf-8')
        self.assertNotIn('approval.ACTIONS =', server_source)

        approval._write({
            'passkeys': [{
                'id': 'cred-fixture-1',
                'rp_id': 'phone.test',
                'name': 'Fixture Key',
                'created': '2026-12-01T00:00:00Z',
                'last_used': None,
                'public_key': 'AA',
                'sign_count': 0,
            }],
        })
        handler = SimpleNamespace(headers={'Host': 'phone.test', 'Origin': 'https://phone.test'})
        result = approval.options(
            handler,
            'get',
            approval_rules.PASSKEY_ACTION,
            {'action': 'add', 'project': 'tether', 'tool': 'Bash', 'pattern': 'pytest *', 'choice': 'allow_once'},
        )
        self.assertIn('challenge_id', result)
        self.assertEqual(result['publicKey']['rpId'], 'phone.test')
        self.assertEqual(result['publicKey']['allowCredentials'], [{'id': 'cred-fixture-1', 'type': 'public-key'}])


class AnswerGateClassificationTests(unittest.TestCase):
    def test_all_five_new_post_routes_are_mak_only_and_match_post_routes(self):
        discovered = post_routes.server_routes()
        self.assertEqual(sorted(discovered - answer_gate.POST_ROUTES.keys()), [])
        self.assertEqual(sorted(answer_gate.POST_ROUTES.keys() - discovered), [])
        for path in NEW_POST_ROUTES:
            with self.subTest(path=path):
                self.assertIn(path, answer_gate.POST_ROUTES)
                kind, reason = answer_gate.POST_ROUTES[path]
                self.assertEqual(kind, answer_gate.MAK)
                self.assertGreater(len(reason.split()), 3)
                self.assertTrue(answer_gate.early(path))

    def test_agent_callers_refused_before_body_read_on_all_new_post_routes(self):
        for path in NEW_POST_ROUTES:
            with self.subTest(path=path):
                handler = make_handler(
                    path,
                    {'text': '?'},
                    headers={'X-Tether-Client': 'agent-cli'},
                )
                with patch.object(auth, 'signed_in', return_value=True), \
                        patch.object(auth, 'tailscale_signed_in', return_value=False):
                    handler.do_POST()
                status, payload = response_of(handler)
                self.assertEqual(status, 403)
                self.assertEqual(payload, {'error': answer_gate.AGENT_MESSAGE})
                self.assertEqual(handler.rfile.tell(), 0)


class AuthOriginAndFridayGateTests(unittest.TestCase):
    def test_friday_header_refused_with_403_on_all_new_get_and_post_routes(self):
        for method, routes in (('GET', NEW_GET_ROUTES), ('POST', NEW_POST_ROUTES)):
            for path in routes:
                with self.subTest(method=method, path=path):
                    handler = make_handler(
                        path,
                        {'action': 'preview'} if method == 'POST' else None,
                        method=method,
                        headers={command_history.FRIDAY_HEADER: 'friday-fixture-token'},
                    )
                    with patch.object(auth, 'signed_in', return_value=True), \
                            patch.object(auth, 'tailscale_signed_in', return_value=False):
                        getattr(handler, f'do_{method}')()
                    status, payload = response_of(handler)
                    self.assertEqual(status, 403)
                    self.assertEqual(payload, {'error': 'Friday access refused.'})

    def test_unauthenticated_requests_refused_with_401_on_all_new_routes(self):
        for method, routes in (('GET', NEW_GET_ROUTES), ('POST', NEW_POST_ROUTES)):
            for path in routes:
                with self.subTest(method=method, path=path):
                    handler = make_handler(
                        path,
                        {'text': '?'} if method == 'POST' else None,
                        method=method,
                        signed_in=False,
                    )
                    with patch.object(auth, 'signed_in', return_value=False), \
                            patch.object(auth, 'tailscale_signed_in', return_value=False):
                        getattr(handler, f'do_{method}')()
                    status, payload = response_of(handler)
                    self.assertEqual(status, 401)
                    self.assertEqual(payload, {'error': 'Sign in required.'})

    def test_cross_origin_and_missing_mobile_header_refused_with_403_on_new_post_routes(self):
        for path in NEW_POST_ROUTES:
            for case in ('bad-origin', 'missing-mobile-header'):
                with self.subTest(path=path, case=case):
                    handler = make_handler(path, {'text': '?'})
                    if case == 'bad-origin':
                        handler.headers['Origin'] = 'https://evil.test'
                    else:
                        del handler.headers['X-Codex-Mobile']
                    with patch.object(auth, 'signed_in', return_value=True), \
                            patch.object(auth, 'tailscale_signed_in', return_value=False):
                        handler.do_POST()
                    status, payload = response_of(handler)
                    self.assertEqual(status, 403)
                    self.assertEqual(payload, {'error': 'Reload the page and try again.'})


class CommandSendIntegrationTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'CONFIG', root / 'config'))
        self.enterContext(patch.object(paths, 'TETHER', root / 'tether'))
        write_auth.reset_state()
        self.addCleanup(write_auth.reset_state)

    def _claude_entry(self, hold_epoch='boot:2'):
        return {
            'id': '%12',
            'agent': 'claude',
            'thread': 'thr-claude-1',
            'writable': True,
            'hold_epoch': hold_epoch,
            'holdEpoch': hold_epoch,
        }

    def test_claude_missing_or_stale_expected_hold_epoch_refused_without_live_entry_override(self):
        live_entry = self._claude_entry(hold_epoch='boot:2')
        pending = ask_bridge.Pending()
        pending.boot = 'boot'
        pending.hold_counts['%12'] = 2

        with patch.object(server, 'choose', return_value=dict(live_entry)), \
                patch.object(server, '_check_tab_write'), \
                patch.object(server, '_prepare_resume_message', return_value=None), \
                patch.object(ask_bridge, 'pending', pending), \
                patch.object(ask_bridge, 'enabled', return_value=True), \
                patch.object(server, 'send_text') as send_text:
            # Caller omitted hold_epoch: must NOT blindly inherit live_entry['hold_epoch'].
            with self.assertRaises(write_auth.StaleTarget):
                server._command_send(live_entry, 'ship it', expected={'pane': '%12', 'thread': 'thr-claude-1'})
            send_text.assert_not_called()

            # Caller passed stale hold_epoch: refused with StaleTarget.
            with self.assertRaises(write_auth.StaleTarget):
                server._command_send(
                    live_entry,
                    'ship it',
                    expected={'pane': '%12', 'thread': 'thr-claude-1', 'hold_epoch': 'boot:1'},
                )
            send_text.assert_not_called()

    def test_claude_matching_hold_epoch_wraps_send_text_in_screen_reply(self):
        live_entry = self._claude_entry(hold_epoch='boot:2')
        pending = ask_bridge.Pending()
        pending.boot = 'boot'
        pending.hold_counts['%12'] = 2
        reserved_during_send = []

        def fake_send_text(config, message, **kwargs):
            reserved_during_send.append(config['id'] in pending.screen_actions)
            return 'submitted'

        with patch.object(server, 'choose', return_value=dict(live_entry)), \
                patch.object(server, '_check_tab_write'), \
                patch.object(server, '_prepare_resume_message', return_value=None), \
                patch.object(ask_bridge, 'pending', pending), \
                patch.object(ask_bridge, 'enabled', return_value=True), \
                patch.object(server, 'send_text', side_effect=fake_send_text), \
                patch.object(server.attention.STORE, 'clear') as clear_attention:
            result = server._command_send(
                live_entry,
                'continue',
                expected={'pane': '%12', 'thread': 'thr-claude-1', 'holdEpoch': 'boot:2'},
            )
        self.assertEqual(result, {'accepted': True, 'delivery': 'submitted', 'status': 'sent'})
        self.assertEqual(reserved_during_send, [True])
        self.assertNotIn('%12', pending.screen_actions)
        clear_attention.assert_called_once_with('%12', 'thr-claude-1')

    def test_claude_screen_reply_blocked_raises_stale_target(self):
        live_entry = self._claude_entry(hold_epoch='boot:0')
        pending = ask_bridge.Pending()
        pending.boot = 'boot'
        pending.screen_actions.add('%12')

        with patch.object(server, 'choose', return_value=dict(live_entry)), \
                patch.object(server, '_check_tab_write'), \
                patch.object(server, '_prepare_resume_message', return_value=None), \
                patch.object(ask_bridge, 'pending', pending), \
                patch.object(ask_bridge, 'enabled', return_value=True), \
                patch.object(server, 'send_text') as send_text:
            with self.assertRaises(write_auth.StaleTarget):
                server._command_send(live_entry, 'hi', expected={'hold_epoch': 'boot:0'})
        send_text.assert_not_called()

    def test_delivery_unknown_propagates_intact_to_command_execute_503_and_receipt_replay(self):
        agy_entry = {
            'id': '%22',
            'name': 'Agy',
            'agent': 'antigravity',
            'thread': 'thr-agy-1',
            'writable': True,
            'state': 'Idle',
        }
        evidence = {'before': 'prompt', 'after': 'prompt'}

        with patch.object(server, 'choose', return_value=dict(agy_entry)), \
                patch.object(server, '_check_tab_write'), \
                patch.object(server, '_prepare_resume_message', return_value=None), \
                patch.object(server, 'send_text', side_effect=terminal_input.DeliveryUnknown(evidence)):
            with self.assertRaises(terminal_input.DeliveryUnknown) as caught:
                server._command_send(agy_entry, 'run check', expected={'pane': '%22', 'thread': 'thr-agy-1'})
        self.assertEqual(caught.exception.evidence, evidence)

        # End-to-end through Handler.do_POST /mobile/api/command/execute
        body = {
            'text': '@%22 run check',
            'op_id': 'agy_delivery_unknown_01',
            'expected': {'pane': '%22', 'thread': 'thr-agy-1'},
        }
        first = make_handler(command_router.EXECUTE_PATH, body)
        with patch.object(auth, 'signed_in', return_value=True), \
                patch.object(auth, 'tailscale_signed_in', return_value=False), \
                patch.object(server, '_command_sessions', return_value=[dict(agy_entry)]), \
                patch.object(server, 'choose', return_value=dict(agy_entry)), \
                patch.object(server, '_check_tab_write'), \
                patch.object(server, '_prepare_resume_message', return_value=None), \
                patch.object(server, 'send_text', side_effect=terminal_input.DeliveryUnknown(evidence)):
            first.do_POST()
        status1, payload1 = response_of(first)
        self.assertEqual(status1, 503)
        self.assertFalse(payload1['ok'])
        self.assertEqual(payload1['delivery'], 'unknown')
        self.assertEqual(payload1['evidence'], evidence)

        # Retrying the same op_id replays the 503 DeliveryUnknown receipt without re-sending.
        second = make_handler(command_router.EXECUTE_PATH, body)
        with patch.object(auth, 'signed_in', return_value=True), \
                patch.object(auth, 'tailscale_signed_in', return_value=False), \
                patch.object(server, 'send_text') as send_text:
            second.do_POST()
        status2, payload2 = response_of(second)
        self.assertEqual(status2, 503)
        self.assertTrue(payload2['replayed'])
        self.assertTrue(payload2['idempotent_replay'])
        self.assertEqual(payload2['delivery'], 'unknown')
        send_text.assert_not_called()


class CommandApprovalIntegrationTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'CONFIG', root / 'config'))
        self.enterContext(patch.object(paths, 'TETHER', root / 'tether'))
        write_auth.reset_state()
        self.addCleanup(write_auth.reset_state)

    def _entry(self, *, agent='codex', approval_card=None, agent_channel=None):
        entry = {
            'id': '%31',
            'name': 'Worker',
            'agent': agent,
            'thread': 'thr-app-1',
            'writable': True,
            'state': 'Approval',
            'approval': approval_card if approval_card is not None else {'id': 'appr-1', 'actionable': True},
        }
        if agent_channel is not None:
            entry['agent_channel'] = agent_channel
        return entry

    def test_command_approval_refuses_show_whole_on_live_entry_and_live_status(self):
        show_whole_entry = self._entry(approval_card={'id': 'appr-1', 'actionable': True, 'showWhole': True})
        with patch.object(server, 'respond_approval') as respond, \
                patch.object(server, 'send_text') as send_text:
            with self.assertRaises(write_auth.StaleTarget):
                server._command_approval(show_whole_entry, 'approve', expected={'approval_id': 'appr-1'})
        respond.assert_not_called()
        send_text.assert_not_called()

        # Even if live_entry lacked showWhole, fresh live_status with showWhole=True is refused.
        plain_entry = self._entry(approval_card={'id': 'appr-1', 'actionable': True})
        with patch.object(server, 'choose', return_value=dict(plain_entry)), \
                patch.object(server, '_check_tab_write'), \
                patch.object(server, 'live_status', return_value={'state': 'Approval', 'approval': {'id': 'appr-1', 'showWhole': True}}), \
                patch.object(server, 'respond_approval') as respond:
            with self.assertRaises(write_auth.StaleTarget):
                server._command_approval(plain_entry, 'yes', expected={'approval_id': 'appr-1'})
        respond.assert_not_called()

        # Antigravity ACP tabs always require Answer card review.
        acp_entry = self._entry(agent='antigravity', approval_card={'id': 'inst:a1'}, agent_channel=agy_acp.CHANNEL)
        with patch.object(server, 'choose', return_value=dict(acp_entry)), \
                patch.object(server, '_check_tab_write'), \
                patch.object(server, 'respond_approval') as respond:
            with self.assertRaises(write_auth.StaleTarget):
                server._command_approval(acp_entry, 'yes', expected={'approval_id': 'inst:a1'})
        respond.assert_not_called()

    def test_command_approval_refuses_mismatched_approval_id_and_invalid_text(self):
        entry = self._entry(approval_card={'id': 'appr-live', 'actionable': True})
        with patch.object(server, 'respond_approval') as respond:
            with self.assertRaises(write_auth.StaleTarget):
                server._command_approval(entry, 'approve', expected={'approval_id': 'appr-old'})
            with self.assertRaises(ValueError):
                server._command_approval(entry, 'run pytest now', expected={'approval_id': 'appr-live'})
        respond.assert_not_called()

        # Fresh screen switched to another approval id under SEND_LOCK -> refused.
        with patch.object(server, 'choose', return_value=dict(entry)), \
                patch.object(server, '_check_tab_write'), \
                patch.object(server, 'live_status', return_value={'state': 'Approval', 'approval': {'id': 'appr-other', 'actionable': True}}), \
                patch.object(server, 'respond_approval') as respond:
            with self.assertRaises(write_auth.StaleTarget):
                server._command_approval(entry, 'approve', expected={'approval_id': 'appr-live'})
        respond.assert_not_called()

    def test_command_approval_maps_approve_and_deny_and_is_wired_in_execute(self):
        entry = self._entry(approval_card={'id': 'appr-9', 'actionable': True})
        for text, expected_action in (('yes', 'approve'), ('Approve!', 'approve'), ('allow', 'approve'),
                                      ('no', 'reject'), ('deny.', 'reject')):
            with self.subTest(text=text), \
                    patch.object(server, 'choose', return_value=dict(entry)), \
                    patch.object(server, '_check_tab_write'), \
                    patch.object(server, 'live_status', return_value={'state': 'Approval', 'approval': {'id': 'appr-9', 'actionable': True}}), \
                    patch.object(server.delegate, 'source_title', return_value='Worker'), \
                    patch.object(server, 'respond_approval') as respond, \
                    patch.object(server.attention.STORE, 'clear'):
                result = server._command_approval(entry, text, expected={'approval_id': 'appr-9'})
                self.assertEqual(result['action'], expected_action)
                self.assertEqual(result['status'], 'answered')
                respond.assert_called_once()
                self.assertEqual(respond.call_args.args[1], 'appr-9')
                self.assertEqual(respond.call_args.args[2], expected_action)

        # End-to-end through Handler.do_POST /mobile/api/command/execute
        exec_handler = make_handler(
            command_router.EXECUTE_PATH,
            {
                'text': '@%31 approve',
                'op_id': 'appr_exec_wired_01',
                'expected': {'pane': '%31', 'thread': 'thr-app-1', 'approval_id': 'appr-9'},
            },
        )
        with patch.object(auth, 'signed_in', return_value=True), \
                patch.object(auth, 'tailscale_signed_in', return_value=False), \
                patch.object(server, '_command_sessions', return_value=[dict(entry)]), \
                patch.object(server, 'choose', return_value=dict(entry)), \
                patch.object(server, '_check_tab_write'), \
                patch.object(server, 'live_status', return_value={'state': 'Approval', 'approval': {'id': 'appr-9', 'actionable': True}}), \
                patch.object(server.delegate, 'source_title', return_value='Worker'), \
                patch.object(server, 'respond_approval') as respond, \
                patch.object(server, 'send_text') as send_text, \
                patch.object(server.attention.STORE, 'clear'):
            exec_handler.do_POST()
        status, payload = response_of(exec_handler)
        self.assertEqual(status, 200)
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['status'], 'answered')
        respond.assert_called_once()
        send_text.assert_not_called()

        # End-to-end showWhole card refused with 409 via Handler.do_POST /mobile/api/command/execute
        show_whole_entry = self._entry(approval_card={'id': 'appr-whole', 'actionable': True, 'showWhole': True})
        blocked_handler = make_handler(
            command_router.EXECUTE_PATH,
            {
                'text': '@%31 approve',
                'op_id': 'appr_exec_whole_01',
                'expected': {'pane': '%31', 'thread': 'thr-app-1', 'approval_id': 'appr-whole'},
            },
        )
        with patch.object(auth, 'signed_in', return_value=True), \
                patch.object(auth, 'tailscale_signed_in', return_value=False), \
                patch.object(server, '_command_sessions', return_value=[dict(show_whole_entry)]), \
                patch.object(server, 'respond_approval') as respond, \
                patch.object(server, 'send_text') as send_text:
            blocked_handler.do_POST()
        status, payload = response_of(blocked_handler)
        self.assertEqual(status, 409)
        self.assertFalse(payload['ok'])
        respond.assert_not_called()
        send_text.assert_not_called()

    def test_command_approval_enforces_claude_hold_epoch_and_screen_reply(self):
        entry = self._entry(agent='claude', approval_card={'id': 'appr-claude-1', 'actionable': True})
        entry['hold_epoch'] = 'boot:4'
        pending = ask_bridge.Pending()
        pending.boot = 'boot'
        pending.hold_counts['%31'] = 4
        reserved = []

        def fake_respond(config, identifier, action, **kwargs):
            reserved.append(config['id'] in pending.screen_actions)

        with patch.object(server, 'choose', return_value=dict(entry)), \
                patch.object(server, '_check_tab_write'), \
                patch.object(ask_bridge, 'pending', pending), \
                patch.object(ask_bridge, 'enabled', return_value=True), \
                patch.object(server, 'live_status', return_value={'state': 'Approval', 'approval': {'id': 'appr-claude-1', 'actionable': True}}), \
                patch.object(server.delegate, 'source_title', return_value='Worker'), \
                patch.object(server, 'respond_approval', side_effect=fake_respond) as respond, \
                patch.object(server.attention.STORE, 'clear'):
            with self.assertRaises(write_auth.StaleTarget):
                server._command_approval(entry, 'approve', expected={'approval_id': 'appr-claude-1'})
            respond.assert_not_called()

            result = server._command_approval(
                entry,
                'approve',
                expected={'approval_id': 'appr-claude-1', 'hold_epoch': 'boot:4'},
            )
        self.assertEqual(result['status'], 'answered')
        self.assertEqual(reserved, [True])
        self.assertNotIn('%31', pending.screen_actions)


class StartupReceiptPersistenceTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'CONFIG', root / 'config'))
        write_auth.reset_state()
        self.addCleanup(write_auth.reset_state)

    def test_startup_helper_reloads_persisted_receipts_and_guards_errors(self):
        write_auth.record_receipt('op_restart_001', {'ok': True, 'status': 'sent'}, persist=True)
        write_auth.reset_state()
        self.assertIsNone(write_auth.get_receipt('op_restart_001'))

        loaded = server._load_startup_receipts()
        self.assertEqual(loaded, 1)
        receipt = write_auth.get_receipt('op_restart_001')
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt['result'], {'ok': True, 'status': 'sent'})

        for exc in (OSError('disk error'), ValueError('corrupt receipts')):
            with self.subTest(exc=type(exc).__name__), \
                    patch.object(write_auth, 'load_receipts', side_effect=exc), \
                    self.assertLogs('server', level='WARNING') as logs:
                self.assertEqual(server._load_startup_receipts(), 0)
            self.assertTrue(any('persisted write receipts' in line for line in logs.output))

    def test_main_block_loads_receipts_before_starting_http_server(self):
        source = (Path(__file__).resolve().parent / 'server.py').read_text(encoding='utf-8')
        tree = ast.parse(source)
        main_if = next(
            node for node in tree.body
            if isinstance(node, ast.If)
            and isinstance(node.test, ast.Compare)
            and isinstance(node.test.left, ast.Name)
            and node.test.left.id == '__name__'
        )
        load_line = None
        http_line = None
        for node in ast.walk(main_if):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id == '_load_startup_receipts':
                    load_line = node.lineno
                if isinstance(node.func, ast.Name) and node.func.id == 'ThreadingHTTPServer':
                    http_line = node.lineno
        self.assertIsNotNone(load_line, 'server.py __main__ must load persisted receipts on startup')
        self.assertIsNotNone(http_line)
        self.assertLess(load_line, http_line)


if __name__ == '__main__':
    unittest.main()

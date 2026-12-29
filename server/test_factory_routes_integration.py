"""Integration tests for Factory/Command Center routes, auth/gating, passkeys,
Claude hold_epoch + screen_reply, Antigravity DeliveryUnknown, approvals, and startup receipts."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import ast
from contextlib import contextmanager
import io
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import agy_acp
import answer_gate
import approval
import approval_rules
import ask_bridge
import attention
import audit
import auth
import command_auto
import command_history
import command_router
import factory
import factory_goals
import file_lock
import paths
import post_routes
import quick_tab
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
    '/mobile/api/captain',
)
NEW_GET_ROUTES = (
    '/mobile/api/approval-rules',
    '/mobile/api/command/auto',
    '/mobile/api/command/receipt?op=op12345678',
    '/mobile/api/factory/goals',
    '/mobile/api/captain',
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
    def test_all_new_post_routes_are_mak_only_and_match_post_routes(self):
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

    def test_a_send_after_enter_is_not_repeated_by_command_execute(self):
        """B1658: Claude and Codex raise DeliveryUncertain where Antigravity raises DeliveryUnknown."""
        entry = {'id': '%22', 'name': 'Claude', 'agent': 'claude', 'thread': 'thr-1', 'writable': True, 'state': 'Idle'}
        for op_id, error, sends in (('claude_uncertain_01', terminal_input.DeliveryUncertain(), 1),
                                    ('claude_refused_0001', terminal_input.DraftUnverified(), 2)):
            body = {'text': '@%22 run check', 'op_id': op_id, 'expected': {'pane': '%22', 'thread': 'thr-1'}}
            with self.subTest(error=error), patch.object(auth, 'signed_in', return_value=True), \
                    patch.object(auth, 'tailscale_signed_in', return_value=False), \
                    patch.object(server, '_command_sessions', return_value=[dict(entry)]), \
                    patch.object(server, 'choose', return_value=dict(entry)), \
                    patch.object(server, '_check_tab_write'), \
                    patch.object(server, '_prepare_resume_message', return_value=None), \
                    patch.object(server, 'send_text', side_effect=error) as send_text:
                answers = []
                for _ in range(2):
                    handler = make_handler(command_router.EXECUTE_PATH, body)
                    handler.do_POST()
                    answers.append(response_of(handler))
            self.assertEqual(send_text.call_count, sends)
            for status, payload in answers:
                self.assertEqual((status, payload['ok'], payload['error']), (503, False, str(error)))
                self.assertEqual(payload.get('delivery'), 'unknown' if sends == 1 else None)
            self.assertEqual(answers[1][1].get('replayed', False), sends == 1)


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
                if isinstance(node.func, ast.Name) and node.func.id == 'TetherHTTPServer':
                    http_line = node.lineno
        self.assertIsNotNone(load_line, 'server.py __main__ must load persisted receipts on startup')
        self.assertIsNotNone(http_line)
        self.assertLess(load_line, http_line)


class CommandStartIntegrationTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'CONFIG', root / 'config'))
        self.enterContext(patch.object(paths, 'TETHER', root / 'tether'))
        self.enterContext(patch.object(file_lock, '_SKIP', set()))
        self.enterContext(patch.object(file_lock, '_WARNED', set()))
        write_auth.reset_state()
        self.addCleanup(write_auth.reset_state)
        self.entries = [
            {
                'id': '%1',
                'tmux_session': '$1',
                'label': 'tether:0.0',
                'agent': 'claude',
                'role': 'reviewer',
                'writable': True,
            },
            {
                'id': '%2',
                'tmux_session': '$2',
                'label': 'tether:1.0',
                'agent': 'claude',
                'writable': True,
            },
            {
                'id': '%3',
                'tmux_session': '$3',
                'label': 'docs:0.0',
                'agent': 'codex',
                'writable': True,
            },
        ]
        self.groups = {'$2': [{'id': 'g-main', 'name': 'Main'}]}

    def test_command_start_matches_named_project_session_under_pane_write(self):
        started = {
            'pane': '%41',
            'name': 'B218 fix',
            'agent': 'claude',
            'place': {'session': '$2', 'group': '', 'sessionName': 'tether', 'groupName': ''},
        }
        observed = []
        pane_write_used = []
        real_pane_write = server.pane_write

        @contextmanager
        def spy_pane_write(*args, **kwargs):
            pane_write_used.append(True)
            with real_pane_write(*args, **kwargs):
                yield

        def fake_start(start_body, entries, all_groups, folder_of):
            observed.append((dict(start_body), list(entries), dict(all_groups), folder_of, server.SEND_LOCK.locked()))
            return dict(started)

        with patch.object(server, 'pane_write', side_effect=spy_pane_write), \
                patch.object(server, 'current_sessions', return_value=list(self.entries)), \
                patch.object(server, 'quick_groups', return_value=dict(self.groups)), \
                patch.object(server.QUICK_STARTER, 'start', side_effect=fake_start):
            result = server._command_start('Tether', 'B218 fix', 'op-start-match01')

        self.assertEqual(result, started)
        self.assertEqual(pane_write_used, [True])
        self.assertEqual(len(observed), 1)
        start_body, entries, all_groups, folder_of, lock_held = observed[0]
        self.assertTrue(lock_held)
        self.assertEqual(start_body, {
            'request': 'op-start-match01',
            'session': '$2',
            'group': '',
            'message': 'B218 fix',
        })
        self.assertEqual(entries, self.entries)
        self.assertEqual(all_groups, self.groups)
        self.assertIs(folder_of, server.agent_folder)

    def test_command_start_falls_back_to_default_general_triage_and_generates_request_id(self):
        started = {
            'pane': '%42',
            'name': 'Triage task',
            'agent': 'claude',
            'place': {'session': '$9', 'group': 'g-triage', 'sessionName': 'General', 'groupName': 'Triage'},
        }
        for project, op_id in (
            ('all', None),
            ('ALL', 'short'),
            ('', 'bad!op'),
            (None, None),
            ('unknown-project', 'op-default-0001'),
        ):
            with self.subTest(project=project, op_id=op_id), \
                    patch.object(server, 'current_sessions', return_value=list(self.entries)), \
                    patch.object(server, 'quick_groups', return_value=dict(self.groups)), \
                    patch.object(server.QUICK_STARTER, 'start', return_value=dict(started)) as mock_start:
                result = server._command_start(project, 'Investigate flaky build', op_id)
                self.assertEqual(result, started)
                start_body = mock_start.call_args.args[0]
                self.assertTrue(start_body.get('default'))
                self.assertNotIn('session', start_body)
                self.assertEqual(start_body['message'], 'Investigate flaky build')
                self.assertIsNotNone(quick_tab.REQUEST.fullmatch(start_body['request']))
                if op_id == 'op-default-0001':
                    self.assertEqual(start_body['request'], op_id)

    def test_command_execute_start_preview_end_to_end_via_handler(self):
        started = {
            'pane': '%44',
            'name': 'B888 command start',
            'agent': 'claude',
            'place': {'session': '$2', 'group': '', 'sessionName': 'tether', 'groupName': ''},
        }
        route_handler = make_handler(command_router.ROUTE_PATH, {'text': 'start B888', 'project': 'tether'})
        with patch.object(auth, 'signed_in', return_value=True), \
                patch.object(auth, 'tailscale_signed_in', return_value=False), \
                patch.object(server, '_command_sessions', return_value=[]):
            route_handler.do_POST()
        route_status, route_payload = response_of(route_handler)
        self.assertEqual(route_status, 200)
        self.assertEqual(route_payload['kind'], 'start_preview')
        token = route_payload['confirm_token']

        exec_handler = make_handler(
            command_router.EXECUTE_PATH,
            {
                'text': 'start B888',
                'project': 'tether',
                'op_id': 'op_start_e2e_001',
                'confirm_token': token,
            },
        )
        with patch.object(auth, 'signed_in', return_value=True), \
                patch.object(auth, 'tailscale_signed_in', return_value=False), \
                patch.object(server, '_command_sessions', return_value=[]), \
                patch.object(server, 'current_sessions', return_value=list(self.entries)), \
                patch.object(server, 'quick_groups', return_value=dict(self.groups)), \
                patch.object(server.QUICK_STARTER, 'start', return_value=dict(started)) as mock_start:
            exec_handler.do_POST()
        status, payload = response_of(exec_handler)
        self.assertEqual(status, 200)
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['kind'], 'start_preview')
        self.assertEqual(payload['started'], started)
        self.assertEqual(payload['result'], started)
        mock_start.assert_called_once()
        self.assertEqual(mock_start.call_args.args[0], {
            'request': 'op_start_e2e_001',
            'session': '$2',
            'group': '',
            'message': 'B888',
        })


class BackgroundObserverWiringTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'CONFIG', root / 'config'))
        self.enterContext(patch.object(paths, 'TETHER', root / 'tether'))
        self.enterContext(patch.object(paths, 'ATTENTION', root / 'attention'))
        self.enterContext(patch.object(file_lock, '_SKIP', set()))
        self.enterContext(patch.object(file_lock, '_WARNED', set()))
        approval_rules.OBSERVER.reset()
        command_auto.OBSERVER.reset()
        self.addCleanup(approval_rules.OBSERVER.reset)
        self.addCleanup(command_auto.OBSERVER.reset)

    def test_approval_rules_observer_wires_command_approval_audit_and_command_auto(self):
        loud = [
            {'id': '%15', 'label': 'tether:0.0', 'thread': 'thr-15', 'agent': 'claude'},
            {'id': '%16', 'label': 'tether:1.0', 'thread': 'thr-16', 'agent': 'antigravity'},
        ]
        sampled_status = {
            '%15': {
                'state': 'Approval',
                'holdEpoch': 'boot:5',
                'approval': {
                    'id': 'appr-bg-1',
                    'tool': 'Bash',
                    'command': 'pytest -q server/',
                    'actionable': True,
                },
            },
            '%16': {
                'state': 'Approval',
                'approval': {
                    'id': 'appr-whole-1',
                    'tool': 'Bash',
                    'command': 'pytest -q server/',
                    'showWhole': True,
                    'actionable': True,
                },
            },
        }

        # Off-by-default fast path does nothing.
        with patch.object(server, '_command_approval') as mock_approval:
            self.assertEqual(server._observe_approval_rules(loud, sampled_status), [])
        mock_approval.assert_not_called()
        self.assertEqual(command_auto.read_events()['entries'], [])

        # Enable a single matching rule and verify wiring to _command_approval, real audit.record, and command_auto.append_event.
        approval_rules.add_rule('tether', 'Bash', 'pytest *', 'Allow once')
        approval_rules.set_global_enabled(True)

        with patch.object(server, '_command_approval', return_value={'accepted': True, 'status': 'answered'}) as mock_approval:
            events = server._observe_approval_rules(loud, sampled_status)

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['status'], 'applied')
        self.assertEqual(events[0]['pane'], '%15')
        mock_approval.assert_called_once()
        called_entry, called_body, called_expected = mock_approval.call_args.args
        self.assertEqual(called_entry['id'], '%15')
        self.assertEqual(called_body, 'approve')
        self.assertEqual(called_expected, {'approval_id': 'appr-bg-1', 'hold_epoch': 'boot:5'})

        # command_auto log captured the applied event and audit log wrote cleanly without TypeError.
        auto_events = command_auto.read_events()
        self.assertEqual(len(auto_events['entries']), 1)
        self.assertEqual(auto_events['entries'][0]['task'], '%15')
        self.assertEqual(auto_events['entries'][0]['rule'], 'Bash:pytest *')
        self.assertEqual(auto_events['entries'][0]['status'], 'applied')
        audit_entries = audit.query()['entries']
        self.assertTrue(any(row.get('kind') == 'approval.approve' and row.get('detail', {}).get('via') == 'approval_rule'
                            for row in audit_entries))

        # Repeated monitor tick deduplicates and never answers showWhole (%16).
        with patch.object(server, '_command_approval') as mock_approval_2:
            self.assertEqual(server._observe_approval_rules(loud, sampled_status), [])
        mock_approval_2.assert_not_called()

    def test_command_auto_observer_wires_git_message_deployed_and_open_asks(self):
        # 1. _git_commit_message succeeds on rc=0 and returns '' on errors/timeouts/bad args without raising.
        ok_proc = SimpleNamespace(returncode=0, stdout='B218 fix\n\nVerified: tests(ok)\n')
        with patch.object(server.subprocess, 'run', return_value=ok_proc) as run_mock:
            self.assertEqual(server._git_commit_message('/srv/tether', 'abcdef1234567'), ok_proc.stdout)
        run_mock.assert_called_once_with(
            ['git', '-C', '/srv/tether', 'log', '-1', '--format=%B', 'abcdef1234567'],
            capture_output=True,
            text=True,
            timeout=3,
        )
        with patch.object(server.subprocess, 'run', return_value=SimpleNamespace(returncode=1, stdout='')):
            self.assertEqual(server._git_commit_message('/srv/tether', 'abcdef1234567'), '')
        with patch.object(server.subprocess, 'run', side_effect=subprocess.TimeoutExpired('git', 3)):
            self.assertEqual(server._git_commit_message('/srv/tether', 'abcdef1234567'), '')
        self.assertEqual(server._git_commit_message('/srv/tether', '--all'), '')
        self.assertEqual(server._git_commit_message('', 'abcdef1234567'), '')

        # 2. _observe_command_auto respects open asks resolved by pane -> thread from loud entries,
        #    and adapts factory.deployed() dict entries for deploy_required commits.
        commit_hash = 'a1b2c3d4e5f60718293a4b5c6d7e8f9012345678'
        loud = [{'id': '%4', 'thread': 'thr-w4', 'agent': 'codex'}]
        approved = {
            '%4': {
                '%9': {
                    'commit': commit_hash,
                    'folder': '/srv/tether',
                    'deploy_required': True,
                },
            },
        }
        store = attention.Attention()
        store.asks['%4'] = {
            'id': 'ask-open-1',
            'pane': '%4',
            'thread': 'thr-w4',
            'kind': 'reply',
            'since': 1000.0,
            'next': 'Please review',
            'source': 'reply',
            'opened': None,
            'snoozed_until': None,
            'urgent': False,
        }
        deployed_rows = [{
            'at': 1700000000,
            'day': '2026-12-22',
            'timed': True,
            'commit': commit_hash[:7],
            'text': f'{commit_hash[:7]} backend deploy · Verified: tests(ok)',
            'refs': ['B218'],
        }]

        with patch.object(server.attention, 'STORE', store), \
                patch.object(server, '_git_commit_message', return_value='B218 fix\n\nVerified: tests(ok)'), \
                patch.object(factory, 'deployed', return_value=deployed_rows):
            blocked = server._observe_command_auto(loud, approved_commits=approved, now=1000.0)
            self.assertEqual(blocked, [])
            self.assertEqual(command_auto.read_events()['entries'], [])

            # Once the open ask clears, the next unthrottled tick verifies proof + deploy line and logs once.
            store.asks.clear()
            logged = server._observe_command_auto(loud, approved_commits=approved, now=1035.0)
            self.assertEqual(len(logged), 1)
            self.assertEqual(logged[0]['task'], '%4')
            self.assertEqual(logged[0]['rule'], 'finished_with_proof')
            self.assertEqual(logged[0]['status'], 'seen')

        events = command_auto.read_events()
        self.assertEqual(len(events['entries']), 1)
        self.assertEqual(events['today_count'], 1)

    def test_monitor_notices_invokes_both_observers_and_isolates_errors(self):
        entries = [{'id': '%2', 'agent': 'codex', 'thread': 'thr-2'}]
        fake_attention = Mock()
        fake_attention.digest_due.return_value = None
        fake_feed = Mock()
        with patch.multiple(server, REVIEW_PARSERS=Mock(), HELPER_CLOSER=Mock(), WORK_WATCHER=Mock(), UPKEEP=Mock()), \
                patch.object(server, 'current_sessions', return_value=entries), \
                patch.object(server, '_observe_push', return_value=({'%2': {'state': 'Idle', 'approval': None}}, set())), \
                patch.object(server.review_links, 'observe'), \
                patch.object(server.auto_merge, 'observe'), \
                patch.object(server.attention, 'STORE', fake_attention), \
                patch.object(server.coordinator, 'FEED', fake_feed), \
                patch.object(server.tab_brief.BRIEFER, 'observe'), \
                patch.object(server.activity_time.STORE, 'observe'), \
                patch.object(server.activity_time.STORE, 'maybe_publish'), \
                patch.object(server.work_jira.MOVER, 'observe'), \
                patch.object(server.work_feeds.POLLER, 'observe'), \
                patch.object(server, '_observe_approval_rules', side_effect=RuntimeError('rules boom')) as obs_rules, \
                patch.object(server, '_observe_command_auto', side_effect=RuntimeError('auto boom')) as obs_auto, \
                patch.object(server.time, 'sleep', side_effect=StopIteration):
            with self.assertRaises(StopIteration):
                server.monitor_notices()
        obs_rules.assert_called_once_with(entries, {'%2': {'state': 'Idle', 'approval': None}})
        obs_auto.assert_called_once_with(entries)


if __name__ == '__main__':
    unittest.main()

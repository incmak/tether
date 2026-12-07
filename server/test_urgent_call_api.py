import unittest_isolated  # noqa: F401 (isolate before importing the server)
import io
import json
import unittest
from unittest import mock

import approval
import call_driver

import urgent_call_api as api


class Settings:
    def __init__(self):
        self.value = {'mode': 'on', 'day_start': '08:00', 'day_end': '22:00'}

    def load(self):
        return dict(self.value)

    def save(self, value):
        if value['mode'] not in ('on', 'daytime', 'off'):
            raise ValueError('Choose on, daytime or off.')
        self.value = dict(value)


class Pins:
    def __init__(self):
        self.pin = None

    def is_set(self):
        return self.pin is not None

    def set(self, pin):
        self.pin = pin

    def remove(self):
        self.pin = None

    def status(self):
        return {'set': self.pin is not None, 'locked': False, 'wrong_24h': 0}


class Planner:
    def __init__(self):
        self.live = None
        self.on = 0

    def status(self):
        return {'dnd_until': 0, 'hold_until': 0, 'calls_today': 2, 'live': self.live}

    def calls_back_on(self):
        self.on += 1


class Driver:
    def __init__(self):
        self.tests = 0
        self.refuse = None
        self.active = None

    def test_call(self):
        if self.refuse:
            raise call_driver.CallRefused(self.refuse)
        self.tests += 1


class Handler:
    def __init__(self, body=None):
        raw = b'' if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        self.headers = {'Content-Length': str(len(raw))}
        self.rfile = io.BytesIO(raw)
        self.path = api.PATH
        self.sent = None

    def respond(self, status, body):
        self.sent = (status, body)


class UrgentCallApiTest(unittest.TestCase):
    def setUp(self):
        self.settings, self.pins, self.planner, self.driver = Settings(), Pins(), Planner(), Driver()
        self.audit = []
        self.bot = mock.Mock()
        self.bot.available.return_value = True
        self.bot.setup_state.return_value = dict(source='tether', url='https://bot.example', address='ok', token='ok')
        self.worker = mock.Mock()
        self.worker.worker_state.return_value = dict(state='running', owner='system', note='Ready.')
        api.configure(settings=self.settings, pins=self.pins, planner=self.planner, driver=self.driver,
                      record=lambda kind, summary: self.audit.append((kind, summary)), bot_config=self.bot, worker=self.worker)

    def tearDown(self):
        api._parts.clear()

    def post(self, body):
        handler = Handler(body)
        api.post(handler)
        return handler.sent

    def test_get_reports_all_parts(self):
        handler = Handler()
        api.get(handler)
        status, body = handler.sent
        self.assertEqual(status, 200)
        self.assertTrue(body['available'])
        self.assertTrue(body['ready'])
        self.assertEqual(body['setup'], {'briskbot': self.bot.setup_state.return_value,
                                         'worker': self.worker.worker_state.return_value})
        self.assertIs(body['phone_approvals'], False)
        self.assertEqual(body['state'], {'dnd_until': 0, 'hold_until': 0, 'calls_today': 2, 'calls_max': 8, 'live': False})
        self.assertEqual(body['settings']['mode'], 'on')
        self.assertFalse(body['pin']['set'])

    def test_get_reports_enabled_phone_approvals(self):
        handler = Handler()
        with mock.patch.object(call_driver, 'PHONE_APPROVALS', True):
            api.get(handler)
        self.assertIs(handler.sent[1]['phone_approvals'], True)

    def test_not_configured_is_503(self):
        api._parts.clear()
        handler = Handler()
        api.get(handler)
        self.assertEqual(handler.sent[0], 503)

    def test_settings_saved_and_bad_value_refused(self):
        status, body = self.post({'action': 'settings', 'mode': 'daytime', 'day_start': '09:00', 'day_end': '21:00'})
        self.assertEqual(status, 200)
        self.assertEqual(body['settings']['mode'], 'daytime')
        status, body = self.post({'action': 'settings', 'mode': 'loud', 'day_start': '09:00', 'day_end': '21:00'})
        self.assertEqual(status, 400)
        self.assertEqual(self.settings.value['mode'], 'daytime')

    def test_extra_keys_refused(self):
        status, _ = self.post({'action': 'end_dnd', 'until': 5})
        self.assertEqual(status, 400)
        self.assertEqual(self.planner.on, 0)

    def test_pin_set_change_remove_never_logs_digits(self):
        self.assertEqual(self.post({'action': 'pin', 'pin': '4821'})[0], 200)
        self.assertEqual(self.post({'action': 'pin', 'pin': '1357'})[0], 200)
        self.assertEqual(self.pins.pin, '1357')
        status, body = self.post({'action': 'remove_pin'})
        self.assertEqual(status, 200)
        self.assertFalse(body['pin']['set'])
        self.assertEqual([summary for _, summary in self.audit], ['Call PIN set', 'Call PIN changed', 'Call PIN removed'])
        self.assertNotIn('4821', repr(self.audit) + repr(body))
        self.assertNotIn('1357', repr(self.audit) + repr(body))

    def test_pin_must_be_four_ascii_digits(self):
        for pin in ('123', '12345', 'abcd', '١٢٣٤', 1234, '12 4'):
            with self.subTest(pin=pin):
                status, body = self.post({'action': 'pin', 'pin': pin})
                self.assertEqual(status, 400)
                self.assertEqual(body['error'], 'The PIN must be 4 digits.')
        self.assertIsNone(self.pins.pin)

    def test_end_dnd_calls_planner(self):
        self.assertEqual(self.post({'action': 'end_dnd'})[0], 200)
        self.assertEqual(self.planner.on, 1)

    def test_test_call_starts_and_refuses_while_live(self):
        self.assertEqual(self.post({'action': 'test_call'})[0], 200)
        self.assertEqual(self.driver.tests, 1)
        self.planner.live = 'c1'
        status, body = self.post({'action': 'test_call'})
        self.assertEqual(status, 409)
        self.assertIn('live', body['error'])
        self.assertEqual(self.driver.tests, 1)

    def test_a_test_call_shows_as_live(self):
        # The planner does not know about a test call; Settings must still disable Test call during it.
        self.driver.active = object()
        handler = Handler()
        api.get(handler)
        self.assertTrue(handler.sent[1]['state']['live'])
        self.driver.active = None
        api.get(handler)
        self.assertFalse(handler.sent[1]['state']['live'])

    def test_refused_test_call_reports_the_refusal(self):
        # A test call that only the driver knows about is still running.
        self.driver.refuse = 'A call is already live'
        self.audit.clear()
        status, body = self.post({'action': 'test_call'})
        self.assertEqual(status, 409)
        self.assertIn('already live', body['error'])
        self.assertEqual(self.audit, [])
        self.driver.refuse = 'speech worker unavailable'
        status, body = self.post({'action': 'test_call'})
        self.assertEqual(status, 409)
        self.assertIn('speech worker', body['error'])

    def test_without_briskbot_calls_are_unavailable(self):
        self.bot.available.return_value = False
        handler = Handler()
        api.get(handler)
        self.assertFalse(handler.sent[1]['available'])
        self.assertIs(handler.sent[1]['phone_approvals'], False)
        self.assertIsNone(handler.sent[1]['state'])
        self.assertFalse(handler.sent[1]['ready'])
        for action in ('end_dnd', 'test_call'):
            self.assertEqual(self.post({'action': action}),
                             (409, {'error': 'Urgent calls need BriskBot. Connect it in Plan usage › Urgent calls.'}))
        self.assertEqual(self.post({'action': 'pin', 'pin': '2468'})[0], 200)
        self.bot.available.return_value = True
        self.assertTrue(api.state()['ready'])
        self.worker.worker_state.return_value = dict(state='starting', owner='user', note='Loading.')
        self.assertTrue(api.state()['available'])
        self.assertFalse(api.state()['ready'])

    def test_connect_disconnect_approve_exact_payload_and_audit_without_token(self):
        self.bot.connect.return_value = 'https://bot.example'
        proof = {'signature': 'p' * 2000}
        for payload in ({'action': 'connect', 'url': 'https://bot.example/', 'token': 'post-secret'}, {'action': 'disconnect'}):
            handler = Handler({**payload, 'approval': proof})
            with mock.patch.object(approval, 'require') as require:
                api.post(handler)
            require.assert_called_once_with(handler, 'calls-setup', payload, proof)
            self.assertEqual(handler.sent[0], 200)
            self.assertNotIn('post-secret', repr(handler.sent))
        self.bot.connect.assert_called_once_with('https://bot.example/', 'post-secret')
        self.bot.disconnect.assert_called_once_with()
        self.assertEqual(self.audit, [('setting.urgent_calls_bot', 'BriskBot connected for calls: https://bot.example'),
                                      ('setting.urgent_calls_bot', 'BriskBot disconnected for calls')])

    def test_missing_approval_returns_approval_error_before_live_check(self):
        self.planner.live = 'real-call'
        with mock.patch.object(approval, 'require', side_effect=approval.ApprovalError(403, approval.APPROVE)) as require:
            self.assertEqual(self.post({'action': 'disconnect'}),
                             (403, {'error': approval.APPROVE, 'approval': 'required'}))
        require.assert_called_once_with(mock.ANY, 'calls-setup', {'action': 'disconnect'}, None)
        self.bot.disconnect.assert_not_called()
        self.assertEqual(self.audit, [])

    def test_setup_writes_refuse_planner_or_driver_live_call(self):
        for self.planner.live, self.driver.active in (('real-call', None), (None, object())):
            for payload in ({'action': 'disconnect'}, {'action': 'connect', 'url': 'https://bot.example', 'token': 'secret'}):
                with self.subTest(action=payload['action'], planned=bool(self.planner.live)), \
                     mock.patch.object(approval, 'require') as require:
                    self.assertEqual(self.post({**payload, 'approval': {}}),
                                     (409, {'error': 'A call is live now. Change the setup when it ends.'}))
                require.assert_called_once_with(mock.ANY, 'calls-setup', payload, {})
        self.bot.connect.assert_not_called()
        self.bot.disconnect.assert_not_called()
        self.assertEqual(self.audit, [])

    def test_start_worker_does_not_require_passkey(self):
        starting = dict(state='starting', owner='user', note='Loading.')
        self.worker.start_worker.return_value = starting
        with mock.patch.object(approval, 'require') as require:
            status, body = self.post({'action': 'start_worker'})
        require.assert_not_called()
        self.worker.start_worker.assert_called_once_with()
        self.worker.worker_state.assert_not_called()
        self.assertEqual((status, body['setup']['worker'], body['ready']), (200, starting, False))
        self.assertEqual(self.audit, [('setting.urgent_calls_worker', 'Call speech worker started')])

    def test_setup_rejects_extra_and_missing_keys(self):
        with mock.patch.object(approval, 'require') as require:
            for body in ({'action': 'connect', 'url': 'https://bot.example'}, {'action': 'disconnect', 'token': ''},
                         {'action': 'start_worker', 'approval': {}}):
                self.assertEqual(self.post(body)[0], 400)
        require.assert_not_called()
        self.worker.start_worker.assert_not_called()

    def test_audit_kinds_are_registered(self):
        import audit
        kinds = []
        api.configure(settings=self.settings, pins=self.pins, planner=self.planner, driver=self.driver,
                      record=lambda kind, summary: kinds.append(kind), bot_config=self.bot, worker=self.worker)
        self.worker.start_worker.return_value = self.worker.worker_state.return_value
        with mock.patch.object(approval, 'require'):
            for body in ({'action': 'settings', 'mode': 'off', 'day_start': '08:00', 'day_end': '22:00'},
                         {'action': 'pin', 'pin': '2468'}, {'action': 'remove_pin'}, {'action': 'end_dnd'}, {'action': 'test_call'},
                         {'action': 'connect', 'url': 'https://bot.example', 'token': 'secret'},
                         {'action': 'disconnect'}, {'action': 'start_worker'}):
                self.assertEqual(self.post(body)[0], 200)
        self.assertEqual(len(kinds), 8)
        self.assertTrue(set(kinds) <= set(audit.KINDS), set(kinds) - set(audit.KINDS))

    def test_bad_bodies(self):
        for raw in (b'', b'[]', b'{"x":1}', b'not json', b'{"action":"x"}', b' ' * 16384 + b'{"action":"start_worker"}'):
            with self.subTest(raw=raw[:20]):
                self.assertEqual(self.post(raw)[0], 400)


if __name__ == '__main__':
    unittest.main()

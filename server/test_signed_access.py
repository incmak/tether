"""Signed grant lifecycle and fail-closed CDP scope. No live browser, profile, or tmux writes."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import base64
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import queue
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import agent_browser_cli
import browser
import browser_api
import browser_cdp
import caller_pane
import mac_browser
import paths
import signed_access as signed
from test_browser import FakeHandler
from test_browser_cdp import Chrome, Capture
from test_browser_container import FakeContainer
from test_browser_device import playwright_modules
from own_time import own_time


def wait_for(predicate, seconds=3):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.01)
    raise AssertionError('Timed out waiting for isolated test state')


def open_grant_socket(test, access, grant):
    """An actual loopback CDP upgrade; no Chrome or user sockets."""
    sock = socket.create_connection(('127.0.0.1', access.config['port']), timeout=2)
    test.addCleanup(sock.close)
    stream = sock.makefile('rb')
    test.addCleanup(stream.close)
    sock.sendall((f'GET /cdp-signed/{grant.token} HTTP/1.1\r\n'
                  f"Host: 127.0.0.1:{access.config['port']}\r\n"
                  'Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n'
                  'Sec-WebSocket-Key: YWJjZGVmZ2hpamtsbW5vcA==\r\n\r\n').encode())
    test.assertIn(b'101', stream.readline())
    while stream.readline() != b'\r\n':
        pass
    wait_for(lambda: any(client.transport for client in access.clients))
    return stream


def assert_grant_close(test, stream, message):
    head = stream.read(2)
    test.assertEqual(head[0] & 0x0f, 8)
    test.assertLessEqual(head[1], 125)
    payload = stream.read(head[1])
    test.assertEqual(struct.unpack('!H', payload[:2])[0], 4000)
    test.assertEqual(payload[2:].decode(), 'Access ended: ' + message)
    test.assertEqual(stream.read(1), b'')


def assert_ended_http(test, url, reason, message):
    # Upgrade requests must receive the same JSON error before any 101 response.
    for headers in ({}, {'Upgrade': 'websocket', 'Connection': 'Upgrade', 'Sec-WebSocket-Version': '13',
                          'Sec-WebSocket-Key': base64.b64encode(b'abcdefghijklmnop').decode()}):
        with test.assertRaises(HTTPError) as error:
            urlopen(Request(url.replace('ws:', 'http:'), headers=headers), timeout=2)
        with error.exception as response:
            test.assertEqual(response.code, 410)
            test.assertEqual(json.load(response), {'error': 'Signed-in browser access ended: ' + message,
                                                  'reason': reason})


class EndedHistoryTests(unittest.TestCase):
    def test_shared_limit_ten_minute_retention_and_fallback(self):
        now = [1000]
        server = signed.Access(browser.Browser(signed=True), clock=lambda: now[0])
        # Mac and server share one cap, including dismiss and retention.
        mac = mac_browser.MacAccess(mac_browser.Broker(), clock=lambda: now[0])
        routed = mac_browser.RoutedAccess(server, mac)
        for index in range(25):
            owner = mac if index % 2 else server
            grant = signed.Grant(dict(id=str(index), pane='%12', agent='codex', reason='Task'), 'tab', 1, now[0])
            with owner.lock:
                owner._retire(grant, 'future_reason')
                owner._retire(grant, 'tether_end')  # First cause survives repeats.
            now[0] += 1
        rows = routed.state()['ended']
        self.assertEqual([row['id'] for row in rows], [str(index) for index in range(5, 25)])
        self.assertEqual({row['browser'] for row in rows}, {'chrome', 'server'})
        self.assertEqual(rows[-1]['message'], 'Access ended.')
        self.assertEqual(rows[-1]['reason'], 'future_reason')
        versions = (server.browser.version, mac.browser.version)
        self.assertEqual(len(routed.dismiss('24')['ended']), 19)
        self.assertGreater(server.browser.version, versions[0])
        self.assertGreater(mac.browser.version, versions[1])
        self.assertIsNotNone(mac.history.lookup(grant.token))
        now[0] = 1605  # Row 5 expires at exactly ten minutes.
        self.assertEqual(routed.state()['ended'][0]['id'], '6')
        now[0] = 1624
        self.assertEqual(routed.state()['ended'], [])
        self.assertIsNotNone(server.history.lookup(grant.token))
        now[0] = 4624
        self.assertIsNone(server.history.lookup(grant.token))
        self.assertEqual(server.history.tokens, {})

    def test_reason_table(self):
        groups = [
            (('debugger_canceled',), "Chrome's debugging bar was closed."),
            (('debugger_target_closed',), 'Chrome closed the debugging connection to the tab. Ask again.'),
            (('debugger_detached',), 'Chrome ended the debugging connection.'),
            (('tab_closed',), 'The tab was closed.'),
            (('expired',), 'The time ran out.'),
            (('action_stop', 'local_stop'), 'It was stopped from the Chrome extension.'),
            (('tether_end',), 'It was ended in Tether.'),
            (('connection_lost', 'heartbeat_lost', 'connection_changed'), 'Chrome disconnected.'),
            (('backpressure', 'command_limit'), 'Too many commands at once.'),
            (('stream_backpressure',),
             'Your Chrome sent page frames faster than Tether could take them. Update the Tether extension.'),
            (('stream_overflow',), 'Your Chrome could not send page updates fast enough.'),
            (('attach_failed',), 'Chrome did not allow the debugger.'),
            (('browser_stopped',), 'The browser stopped.'),
            (('unknown',), 'Access ended.'),
        ]
        for codes, message in groups:
            for code in codes:
                with self.subTest(code=code):
                    self.assertEqual(signed.end_message(code), message)


class SignedChrome(Chrome):
    def __init__(self):
        self.session_number = 0
        super().__init__()

    def answer(self, message):
        if message['method'] == 'Target.attachToTarget':
            self.session_number += 1
            return {'sessionId': 'S%d' % self.session_number}
        return super().answer(message)


def allow_test_grant(access):
    slot, _ = access._queue_prompt('Read the requested account', '%12', 1, None)
    ident = slot['row']['id']
    with patch.object(access, '_listen'):
        access.allow(ident)
    return access.grants[ident]


def lock_available_to_other_thread(lock):
    def try_acquire():
        acquired = lock.acquire(blocking=False)
        if acquired:
            lock.release()
        return acquired

    with ThreadPoolExecutor(max_workers=1) as worker:
        return worker.submit(try_acquire).result(timeout=1)


class Requests:
    def ask(self, pane='%12', duration=15, **kwargs):
        results = []
        before = {row['id'] for row in self.access.state()['requests']}
        thread = threading.Thread(target=lambda: results.append(self.access.ask('Read the requested account', pane,
                                                                               duration, **kwargs)), daemon=True)
        thread.start()
        self.waiters.append(thread)
        wait_for(lambda: any(row['id'] not in before for row in self.access.state()['requests']))
        row = next(row for row in self.access.state()['requests'] if row['id'] not in before)
        return row['id'], thread, results

    def grant(self, pane='%12', duration=15, **kwargs):
        ident, thread, results = self.ask(pane, duration, **kwargs)
        self.access.allow(ident)
        thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
        self.assertTrue(results[0]['ok'])
        return self.access.grants[ident], results[0]


class AccessTests(Requests, unittest.TestCase):
    def setUp(self):
        self.fake = SignedChrome()
        self.real = browser.Browser(signed=True, profile=Path('/nonexistent/signed-grant-test'),
                                    chrome_finder=lambda: '/fake/chrome', launcher=self.fake.launcher)
        self.notifier = Mock()
        self.access = signed.Access(self.real, self.notifier, agent_finder=lambda pane: 'codex', request_seconds=3)
        self.waiters = []
        self.addCleanup(self.cleanup)
        self.ident = 0

    def cleanup(self):
        self.access.stop()
        self.real.stop()
        self.fake.close()
        for thread in self.waiters:
            thread.join(timeout=3)
            self.assertFalse(thread.is_alive())
        if self.access.thread:
            self.assertFalse(self.access.thread.is_alive())
        if self.real.watcher:
            self.real.watcher.join(timeout=2)

    def client(self, grant):
        client = signed.Client(self.access, Capture(), grant)
        self.access.clients.add(client)
        client.open()
        self.addCleanup(client.cleanup)
        return client

    def command(self, client, method, params=None, session=None):
        self.ident += 1
        message = {'id': self.ident, 'method': method, 'params': params or {}}
        if session:
            message['sessionId'] = session
        client.handle(message)
        return client.transport.reply(self.ident)

    def test_deny_timeout_replacement_and_notification(self):
        ident, first, result = self.ask()
        request = self.access.state()['requests'][0]
        self.assertEqual(set(request), {'id', 'pane', 'agent', 'reason', 'minutes', 'url', 'created', 'browser'})
        self.assertEqual(request['browser'], 'server')
        self.assertEqual(request['agent'], 'codex')
        payload = self.notifier.call_args.args[0]
        self.assertEqual(payload['body'], 'codex wants to use your signed-in browser: Read the requested account')
        self.assertTrue(self.notifier.call_args.kwargs['urgent'])
        next_id, second, next_result = self.ask()
        first.join(timeout=2)
        self.assertEqual(result, [{'ok': False, 'reason': 'denied'}])
        with self.assertRaises(ValueError):
            self.access.allow(ident)
        self.access.deny(next_id)
        second.join(timeout=2)
        self.assertEqual(next_result, [{'ok': False, 'reason': 'denied'}])
        self.access.request_seconds = .05
        self.assertEqual(self.access.ask('Timeout', '%1'), {'ok': False, 'reason': 'timeout'})
        self.assertEqual(self.access.state(), {'requests': [], 'grants': [], 'ended': [], 'auto': False})

    def test_grant_ends_when_the_pane_runs_another_chat(self):
        chat = {'%12': ('claude', 41, '100', None)}
        self.access.identity_finder = lambda pane: chat.get(pane, ('gone',))
        self.access.identity_seconds = .05
        grant, _ = self.grant()
        chat['%12'] = ('claude', 41, '100', 'thread-a')  # the chat id appears: same chat
        time.sleep(.3)
        self.assertIn(grant.row['id'], self.access.grants)
        self.assertEqual(grant.identity[3], 'thread-a')
        chat['%12'] = None  # discovery does not know: same chat
        time.sleep(.2)
        self.assertIn(grant.row['id'], self.access.grants)
        chat['%12'] = ('claude', 41, '100', 'thread-b')  # /clear: a new chat in the same process
        wait_for(lambda: grant.row['id'] not in self.access.grants)
        self.assertEqual(grant.end_reason, 'conversation_changed')
        row = self.access.state()['ended'][0]
        self.assertEqual(row['message'], "The agent's chat changed or ended.")

    def test_grant_survives_one_missed_discovery_but_ends_when_the_agent_exits(self):
        answers = iter([('codex', 7, '5', 't'), ('gone',), ('codex', 7, '5', 't')])
        chat = {'now': ('codex', 7, '5', 't')}
        self.access.identity_finder = lambda pane: next(answers, chat['now'])
        self.access.identity_seconds = .05
        grant, _ = self.grant()
        time.sleep(.3)
        self.assertIn(grant.row['id'], self.access.grants)
        chat['now'] = ('gone',)
        wait_for(lambda: grant.row['id'] not in self.access.grants)
        self.assertEqual(grant.end_reason, 'conversation_changed')

    def test_same_chat_rules(self):
        same = signed.same_chat
        self.assertTrue(same(('claude', 1, 's', 'a'), None))
        self.assertTrue(same(('claude', 1, 's', None), ('claude', 1, 's', 'a')))
        self.assertFalse(same(('claude', 1, 's', 'a'), ('claude', 1, 's', 'b')))
        self.assertFalse(same(('claude', 1, 's', 'a'), ('claude', 2, 's', 'a')))
        self.assertFalse(same(('claude', 1, 's', 'a'), ('gone',)))
        self.assertTrue(same(('gone',), ('gone',)))

    def test_validation_shortening_limit_and_exact_contract(self):
        for duration in (0, 61, True, 1.2, '15'):
            with self.assertRaises(ValueError):
                self.access.ask('Task', '%1', duration)
        for pane in (None, '', '%１２', '%1\n'):
            with self.assertRaises(ValueError):
                self.access.ask('Task', pane)
        with self.assertRaises(ValueError):
            self.access.ask('Task', '%1', url='chrome://settings')
        ident, thread, results = self.ask(duration=10, url='example.com')
        with self.assertRaises(ValueError):
            self.access.allow(ident, 11)
        self.access.allow(ident, 5)
        thread.join(timeout=2)
        result = results[0]
        self.assertEqual(set(result), {'ok', 'cdp', 'tab', 'expires', 'browser', 'mcp'})
        self.assertIs(result['mcp'], False)
        self.assertAlmostEqual(result['expires'], time.time() + 300, delta=3)
        self.assertRegex(result['cdp'], r'^ws://127\.0\.0\.1:\d+/cdp-signed/[A-Za-z0-9_-]{43}$')
        grant = self.access.grants[ident]
        row = self.real.tab(result['tab']).row()
        self.assertEqual((row['mode'], row['owner'], row['controller'], row['grant']),
                         ('agent', {'pane': '%12'}, 'agent', {'id': ident, 'expires': result['expires']}))
        self.assertEqual(row['url'], 'https://example.com')
        self.grant('%13')
        third, waiter, _ = self.ask('%14')
        with self.assertRaisesRegex(ValueError, 'limit is 2'):
            self.access.allow(third)
        self.assertEqual(len(self.access.state()['grants']), 2)
        self.access.deny(third)
        waiter.join(timeout=2)
        self.assertNotIn(grant.token, json.dumps(self.real.state()))

    def test_targets_sessions_events_and_every_forbidden_command(self):
        grant, result = self.grant()
        foreign = self.real.new_tab()['id']
        other_grant, _ = self.grant('%13')
        client = self.client(grant)
        targets = self.command(client, 'Target.getTargets')['result']['targetInfos']
        self.assertEqual([info['targetId'] for info in targets], [result['tab']])
        for target in ('T0', foreign, other_grant.row['tab']):
            for method in ('Target.attachToTarget', 'Target.closeTarget', 'Target.getTargetInfo', 'Target.activateTarget'):
                self.assertIn('error', self.command(client, method, {'targetId': target, 'flatten': True}))
        session = self.command(client, 'Target.attachToTarget', {'targetId': result['tab'], 'flatten': True})['result']['sessionId']
        for method in ('Runtime.enable', 'Page.enable', 'Network.enable', 'Input.insertText', 'DOM.getDocument',
                       'Fetch.enable', 'Emulation.setTouchEmulationEnabled'):
            self.assertIn('result', self.command(client, method, session=session), method)
        forbidden = ['Storage.getCookies', 'Storage.clearDataForOrigin', 'Storage.clearCookies', 'Network.getAllCookies',
                     'Network.clearBrowserCookies', 'Network.clearBrowserCache', 'Network.setCookies', 'Browser.close',
                     'Browser.crash', 'Page.setDownloadBehavior', 'Browser.setPermission',
                     'Browser.grantPermissions', 'Browser.getBrowserCommandLine', 'SystemInfo.getInfo', 'SystemInfo.getProcessInfo',
                     'Target.attachToBrowserTarget', 'Target.createBrowserContext', 'Target.disposeBrowserContext',
                     'Target.sendMessageToTarget', 'Target.autoAttachRelated', 'Future.dangerousCommand']
        for method in forbidden:
            for at in (None, session):
                before = len(self.fake.commands)
                self.assertIn('error', self.command(client, method, session=at), (method, at))
                self.assertEqual(len(self.fake.commands), before, method)
        before = len(self.fake.commands)
        self.assertIn('result', self.command(client, 'Browser.setDownloadBehavior', {'behavior': 'allowAndName'}))
        self.assertEqual(len(self.fake.commands), before)
        self.assertIn('error', self.command(client, 'Browser.setDownloadBehavior', {'behavior': 'allow'}, session))
        self.assertIn('error', self.command(client, 'Network.getCookies', {'urls': ['https://other.test']}, session))
        self.assertIn('error', self.command(client, 'Page.navigate', {'url': 'file:///etc/passwd'}, session))
        self.assertIn('error', self.command(client, 'Page.enable', session='S-panel'))
        for params in ({'targetId': foreign}, {'browserContextId': 'default'}, {'nested': [{'targetId': foreign}]}):
            self.assertIn('error', self.command(client, 'Runtime.evaluate', params, session))
        self.command(client, 'Target.setDiscoverTargets', {'discover': True})
        self.command(client, 'Target.setAutoAttach', {'autoAttach': True, 'flatten': True, 'waitForDebuggerOnStart': True})
        # The real browser receives only its own startup discovery, never agent auto-attach.
        self.assertEqual(len(self.fake.sent('Target.setDiscoverTargets')), 1)
        self.assertEqual(self.fake.sent('Target.setAutoAttach'), [])
        before = len(client.transport.messages)
        for method in ('Target.targetCreated', 'Target.targetInfoChanged', 'Target.targetDestroyed'):
            client.target_event(method, {'targetInfo': {'targetId': foreign, 'type': 'page'}, 'targetId': foreign})
        self.assertEqual(len(client.transport.messages), before)

    def test_popup_extra_tabs_disconnect_and_end_keep_saved_tabs(self):
        grant, result = self.grant()
        client = self.client(grant)
        second = self.client(grant)
        self.command(client, 'Target.setAutoAttach', {'autoAttach': True, 'flatten': True})
        self.command(second, 'Target.setAutoAttach', {'autoAttach': True, 'flatten': True})
        popup = {'targetId': 'POPUP', 'type': 'page', 'openerId': result['tab'], 'url': 'about:blank'}
        self.fake.infos['POPUP'] = popup
        self.access.target_event('Target.targetCreated', {'targetInfo': popup})
        wait_for(lambda: 'POPUP' in self.real.tabs and 'POPUP' in client.sessions.values() and 'POPUP' in second.sessions.values())
        self.assertEqual(self.real.tab('POPUP').row()['grant']['id'], grant.row['id'])
        for _ in range(2):
            self.assertIn('result', self.command(client, 'Target.createTarget', {'url': 'https://example.test'}))
        self.assertIn('error', self.command(second, 'Target.createTarget'))
        client.cleanup()
        self.assertTrue(grant.active)
        self.assertEqual(self.access.state()['grants'][0]['id'], grant.row['id'])
        third = self.client(grant)  # Reconnect does not reset the extra-tab allowance.
        self.assertIn('error', self.command(third, 'Target.createTarget'))
        self.access.end(grant.row['id'])
        self.assertTrue(second.transport.closes)
        self.assertTrue(third.transport.closes)
        for target in grant.targets:
            tab = self.real.tab(target)
            self.assertEqual((tab.mode, tab.controller, tab.grant, tab.agent_client), ('saved', 'user', None, None))
        with self.assertRaises(browser.BrowserError):
            self.client(grant)
        with self.assertRaises(HTTPError) as error:
            urlopen(self.access.url(grant).replace('ws:', 'http:'), timeout=2)
        self.assertEqual(error.exception.code, 410)

    def test_expiry_rows_socket_http_dismiss_and_tombstone_lifetime(self):
        now = [time.time()]
        self.access.clock = self.access.history.clock = lambda: now[0]
        grant, result = self.grant(duration=1)
        stream = open_grant_socket(self, self.access, grant)
        grant.timer.cancel()
        now[0] = grant.row['expires']
        grant.timer.function(*grant.timer.args)
        message = 'The time ran out.'
        assert_grant_close(self, stream, message)
        assert_ended_http(self, result['cdp'], 'expired', message)
        handler = FakeHandler(browser_api.PREFIX + 'signed/access')
        browser_api.get(handler, signed_browser=self.real)
        row = handler.replies[0][1]['ended'][0]
        self.assertEqual(row, dict(id=grant.row['id'], pane='%12', agent='codex', browser='server',
                                   reason='expired', message=message, at=now[0]))
        self.assertNotIn(grant.token, json.dumps(handler.replies))
        self.assertNotIn(grant.token, repr(self.access.history.__dict__))
        handler = FakeHandler(browser_api.PREFIX + 'signed/dismiss', {'id': row['id']})
        browser_api.post(handler, signed_browser=self.real)
        self.assertEqual(handler.replies, [(200, dict(browser='signed', requests=[], grants=[], ended=[], auto=False))])
        assert_ended_http(self, result['cdp'], 'expired', message)  # Dismiss does not restore access.
        now[0] += 3599
        assert_ended_http(self, result['cdp'], 'expired', message)
        now[0] += 1
        for url in (result['cdp'], result['cdp'].rsplit('/', 1)[0] + '/unknown'):
            with self.assertRaises(HTTPError) as error:
                urlopen(url.replace('ws:', 'http:'), timeout=2)
            error.exception.close()
            self.assertEqual(error.exception.code, 404)

    def test_tab_close_stop_and_tether_end_reasons(self):
        grant, result = self.grant()
        self.access.target_event('Target.targetDestroyed', {'targetId': grant.row['tab']})
        wait_for(lambda: grant.row['id'] not in self.access.grants)
        self.assertEqual(self.access.state()['ended'][0]['reason'], 'tab_closed')
        assert_ended_http(self, result['cdp'], 'tab_closed', 'The tab was closed.')
        other, result = self.grant()
        handler = FakeHandler(browser_api.PREFIX + 'signed/end', {'id': other.row['id']})
        browser_api.post(handler, signed_browser=self.real)
        self.assertEqual(handler.replies[0][0], 200)
        self.assertEqual(len(self.access.state()['ended']), 1)
        assert_ended_http(self, result['cdp'], 'tether_end', 'It was ended in Tether.')
        last, result = self.grant()
        self.real.stop()
        self.assertEqual(self.access.state()['ended'][-1]['reason'], 'browser_stopped')
        assert_ended_http(self, result['cdp'], 'browser_stopped', 'The browser stopped.')

    def test_expired_token_is_explained_before_timer_callback(self):
        grant, result = self.grant()
        grant.row['expires'] = time.time() - 1
        assert_ended_http(self, result['cdp'], 'expired', 'The time ran out.')
        self.assertEqual(self.access.state()['ended'][0]['reason'], 'expired')

    def test_timer_tab_close_browser_stop_and_handoff(self):
        grant, result = self.grant()
        client = self.client(grant)
        session = self.command(client, 'Target.attachToTarget', {'targetId': result['tab'], 'flatten': True})['result']['sessionId']
        self.real.set_device(result['tab'], 'phone')
        for method in ('Emulation.setDeviceMetricsOverride', 'Emulation.setLocaleOverride', 'Network.setUserAgentOverride'):
            self.assertIn('error', self.command(client, method, session=session))
        self.real.set_device(result['tab'], 'agent')
        self.assertIn('result', self.command(client, 'Emulation.setDeviceMetricsOverride', {'width': 800, 'height': 600}, session))
        self.assertIn('metrics', grant.emulation[result['tab']])
        self.access.target_event('Target.targetDestroyed', {'targetId': result['tab']})
        wait_for(lambda: not self.access.state()['grants'])
        self.assertTrue(client.closed)
        grant2, _ = self.grant()
        client2 = self.client(grant2)
        grant2.timer.cancel()
        grant2.row['expires'] = time.time() - 1
        before = len(self.fake.commands)
        client2.handle({'id': 888, 'method': 'Browser.getVersion'})
        self.assertEqual(len(self.fake.commands), before)
        self.assertTrue(client2.closed)
        # Exercise the same callback that the real expiry timer invokes.
        grant2.timer.function(*grant2.timer.args)
        self.assertEqual(self.real.tab(grant2.row['tab']).mode, 'saved')
        grant3, _ = self.grant()
        self.real.stop()
        self.assertFalse(grant3.active)
        self.assertEqual(self.access.state()['grants'], [])

    def test_timer_revokes_sockets_before_waiting_for_inflight_commands(self):
        # The production timer must revoke even while another worker holds Browser.lock.
        with patch.object(signed, 'minutes', return_value=1), \
                patch.object(signed.threading, 'Timer', wraps=threading.Timer) as timer:
            grant, _ = self.grant()
        self.assertAlmostEqual(timer.call_args.args[0], 60, delta=1)
        client = self.client(grant)
        grant.timer.cancel()
        with self.real.lock:
            timer_thread = threading.Timer(.01, self.access.end, args=(grant.row['id'],))
            timer_thread.start()
            wait_for(lambda: client.closed)
            self.assertFalse(grant.active)
            self.assertEqual(self.access.state()['grants'], [])
        timer_thread.join(timeout=2)
        self.assertFalse(timer_thread.is_alive())
        self.assertEqual(self.real.tab(grant.row['tab']).mode, 'saved')

    def test_slow_page_command_leaves_state_and_end_responsive(self):
        grant = allow_test_grant(self.access)
        client = self.client(grant)
        target = grant.row['tab']
        session = self.command(client, 'Target.attachToTarget', {'targetId': target, 'flatten': True})['result']['sessionId']
        entered, release = threading.Event(), threading.Event()

        def slow_forward(message, reply):
            entered.set()
            def deliver():
                self.assertTrue(release.wait(5))
                reply({'id': 1, 'result': {'value': 42}})
            threading.Thread(target=deliver, daemon=True).start()
            return 1

        states = []
        reader = threading.Thread(target=lambda: states.append(self.real.state()))
        with patch.object(client.conn, 'forward', side_effect=slow_forward), ThreadPoolExecutor(max_workers=2) as workers:
            command = workers.submit(client.handle, {'id': 100, 'method': 'Runtime.evaluate', 'sessionId': session})
            try:
                self.assertTrue(entered.wait(1))
                reader.start()
                reader.join(timeout=1)
                self.assertFalse(reader.is_alive())
                self.assertEqual(states[0]['grants'], [grant.row])
                ended = workers.submit(self.access.end, grant.row['id'])
                self.assertEqual(ended.result(timeout=1)['grants'], [])
                self.assertEqual(self.real.tab(target).mode, 'saved')
                self.assertTrue(client.closed)
            finally:
                release.set()
                if reader.ident is not None:
                    reader.join(timeout=1)
            command.result(timeout=1)
        self.assertFalse(any(message.get('id') == 100 for message in client.transport.messages))

    def test_create_target_navigates_without_browser_lock(self):
        navigate = self.real.navigate

        def check_lock(target, url):
            self.assertTrue(lock_available_to_other_thread(self.real.lock))
            return navigate(target, url)

        url = 'https://example.test/'
        # Fake Chrome announces new tabs before replying. Its duplicate adoption worker can take the lock independently.
        with (patch.object(self.real, '_adopt_popup'),
              patch.object(self.real, 'navigate', side_effect=check_lock) as navigate_call):
            grant = allow_test_grant(self.access)
            client = self.client(grant)
            reply = self.command(client, 'Target.createTarget', {'url': url})
        target = reply['result']['targetId']
        navigate_call.assert_called_once_with(target, url)
        self.assertEqual(self.real.tab(target).url, url)
        self.assertIn(target, grant.targets)

    def test_create_target_skips_navigation_if_grant_ends_after_adoption(self):
        grant = allow_test_grant(self.access)
        client = self.client(grant)
        adopt = self.access.adopt

        def adopt_then_end(owner, target):
            adopt(owner, target)
            self.access.end(owner.row['id'])

        with (patch.object(self.access, 'adopt', side_effect=adopt_then_end),
              patch.object(self.real, 'navigate') as navigate):
            client.handle({'id': 100, 'method': 'Target.createTarget', 'params': {'url': 'https://example.test/'}})
        navigate.assert_not_called()
        self.assertFalse(grant.active)
        self.assertEqual(len(grant.targets), 2)
        self.assertTrue(client.closed)
        self.assertEqual(client.transport.messages, [])

    def test_signed_foreground_commands_and_popup_report_cover_until_grant_ends(self):
        self.real.use_container(FakeContainer(self.fake))
        grant = allow_test_grant(self.access)
        client = self.client(grant)
        front = self.real.new_tab()['id']
        original = grant.row['tab']
        session = self.command(client, 'Target.attachToTarget', {'targetId': original, 'flatten': True})['result']['sessionId']

        extra = self.command(client, 'Target.createTarget')['result']['targetId']
        self.assertEqual(self.real.state()['cover'], extra)
        self.assertIn('result', self.command(client, 'Target.activateTarget', {'targetId': original}))
        self.assertEqual(self.real.state()['cover'], original)
        self.assertIn('result', self.command(client, 'Target.activateTarget', {'targetId': extra}))
        self.assertIn('result', self.command(client, 'Page.bringToFront', session=session))
        self.assertEqual(self.real.state()['cover'], original)
        with patch.object(client.conn, 'call', side_effect=browser.BrowserError('Refused')):
            self.assertIn('error', self.command(client, 'Target.activateTarget', {'targetId': extra}))
        self.assertEqual(self.real.state()['cover'], original)

        popup = {'targetId': 'popup', 'type': 'page', 'openerId': original}
        adopted = threading.Event()
        adopt = self.access.adopt

        def signal_adopt(*args):
            adopt(*args)
            adopted.set()

        with patch.object(self.access, 'adopt', side_effect=signal_adopt):
            self.access.target_event('Target.targetCreated', {'targetInfo': popup})
            self.assertTrue(adopted.wait(2))
        state = self.real.state()
        self.assertEqual((state['front'], state['cover']), (front, 'popup'))

        version = self.real.popup_version
        self.access.end(grant.row['id'])
        state = self.real.state()
        self.assertEqual((state['front'], state['cover']), ('popup', None))
        self.assertTrue(all(self.real.tab(target).mode == 'saved' for target in grant.targets))
        self.assertGreater(self.real.popup_version, version)

    def test_signed_close_reads_user_focus_before_falling_back_to_a_grant_tab(self):
        self.real.use_container(FakeContainer(self.fake))
        grant = allow_test_grant(self.access)
        client = self.client(grant)
        front = self.real.new_tab()['id']
        original = grant.row['tab']
        extra = self.command(client, 'Target.createTarget')['result']['targetId']
        with patch.object(self.real, '_read_front', return_value=None) as read_front:
            state = self.real.close_tab(extra)
        read_front.assert_called_once_with()
        # The fake gives no window ids: Tether cannot tell which tab Chromium shows, so it does not guess.
        self.assertEqual((state['front'], state['cover']), (front, None))
        self.assertNotEqual(original, front)

        other_user = self.real.order[0]
        self.real._set_front(front)
        extra = self.command(client, 'Target.createTarget')['result']['targetId']
        with patch.object(self.real, '_read_front', return_value=other_user) as read_front:
            state = self.real.close_tab(extra)
        read_front.assert_called_once_with()
        self.assertEqual((state['front'], state['cover']), (other_user, None))

    def test_popup_close_reaches_all_clients_and_browser_tab_session_is_hidden(self):
        grant, _ = self.grant()
        clients = [self.client(grant), self.client(grant)]
        popup = {'targetId': 'POPUP', 'type': 'page', 'openerId': grant.row['tab'], 'url': 'about:blank'}
        self.fake.infos['POPUP'] = popup
        self.access.target_event('Target.targetCreated', {'targetInfo': popup})
        wait_for(lambda: 'POPUP' in self.real.tabs)
        for client in clients:
            self.command(client, 'Target.setDiscoverTargets', {'discover': True})
            attached = self.command(client, 'Target.attachToTarget', {'targetId': 'POPUP', 'flatten': True})
            self.assertNotEqual(attached['result']['sessionId'], self.real.tab('POPUP').session)
        self.access.target_event('Target.targetDestroyed', {'targetId': 'POPUP'})
        for client in clients:
            self.assertNotIn('POPUP', client.sessions.values())
            self.assertTrue(any(event.get('method') == 'Target.detachedFromTarget' for event in client.transport.messages))
        self.assertNotIn('POPUP', grant.targets)
        for params in ({'targetId': []}, {'sessionId': {}}, {'nested': {'browserContextId': None}}):
            self.assertIn('error', self.command(clients[0], 'Browser.getVersion', params))
        for client in clients:
            before = len(client.transport.messages)
            client.event({'method': 'Target.attachedToTarget', 'sessionId': 'other', 'params': {'targetInfo': {'targetId': 'T0'}}})
            self.assertEqual(len(client.transport.messages), before)

    def test_panel_routes_and_stream_lists(self):
        ident, thread, _ = self.ask()
        handler = FakeHandler(browser_api.PREFIX + 'signed/access')
        browser_api.get(handler, signed_browser=self.real)
        self.assertEqual(handler.replies[0][1]['requests'][0]['id'], ident)
        handler = FakeHandler(browser_api.PREFIX + 'signed/allow', {'id': ident, 'minutes': 2})
        browser_api.post(handler, signed_browser=self.real)
        self.assertEqual(handler.replies[0][0], 200)
        thread.join(timeout=2)
        handler = FakeHandler(browser_api.PREFIX + 'tabs?browser=signed')
        browser_api.get(handler, signed_browser=self.real)
        state = handler.replies[0][1]
        self.assertEqual(state['requests'], [])
        self.assertEqual(state['grants'][0]['id'], ident)
        target = state['grants'][0]['tab']
        handler = FakeHandler('unused')
        handler.wfile = io.BytesIO()
        handler.send_response = handler.send_header = handler.end_headers = Mock()
        frame = (1, {'deviceWidth': 1280, 'deviceHeight': 800}, 'jpeg', 0)
        def changed(*args):
            self.access.end(ident)
            return frame
        def closed(*args):
            self.real.tabs.pop(target)
            return None
        with patch.object(self.real, 'first_frame', return_value=frame), \
                patch.object(self.real, 'wait_frame', side_effect=lambda *args: changed() if self.access.grants else closed()), \
                own_time(browser_api, sleep=Mock()):
            browser_api.stream(handler, self.real, target, 640, 480, 'signed')
        self.assertIn('"id": "' + ident + '"', handler.wfile.getvalue().decode())
        self.assertIn('"requests": []', handler.wfile.getvalue().decode())
        self.assertIn('"grants": []', handler.wfile.getvalue().decode())
        handler = FakeHandler(browser_api.PREFIX + 'signed/end', {'id': ident})
        browser_api.post(handler, signed_browser=self.real)
        self.assertEqual(handler.replies[0][0], 200)
        denied, waiter, results = self.ask()
        handler = FakeHandler(browser_api.PREFIX + 'signed/deny', {'id': denied})
        browser_api.post(handler, signed_browser=self.real)
        waiter.join(timeout=2)
        self.assertEqual(results, [{'ok': False, 'reason': 'denied'}])

    def test_loopback_host_origin_and_cli_intake(self):
        # Start only a private bridge. No real tmux environment update or socket lookup occurs.
        with tempfile.TemporaryDirectory() as folder:
            proxy = browser_cdp.Proxy(config_path=Path(folder) / 'config.json', env_runner=Mock(), caller_check=Mock())
            proxy.signed_access = mac_browser.RoutedAccess(self.access, mac_browser.MacAccess(mac_browser.Broker()))
            proxy.start()
            self.addCleanup(proxy.stop)
            url = proxy.url.replace('ws:', 'http:').replace('/cdp/', '/ask-signed/')
            results = []
            def request():
                body = json.dumps({'text': 'Requested task', 'pane': '%12'}).encode()
                with urlopen(Request(url, data=body), timeout=5) as response:
                    results.append(json.load(response))
            thread = threading.Thread(target=request, daemon=True)
            self.waiters.append(thread)
            thread.start()
            wait_for(lambda: self.access.state()['requests'])
            ident = self.access.state()['requests'][0]['id']
            self.access.deny(ident)
            thread.join(timeout=3)
            self.assertEqual(results, [{'ok': False, 'reason': 'denied'}])
        grant, _ = self.grant()
        endpoint = self.access.url(grant).replace('ws:', 'http:')
        for headers in ({'Origin': 'http://evil.test'}, {'Host': 'evil.test'}, {'Host': 'localhost:1'}):
            with self.assertRaises(HTTPError) as error:
                urlopen(Request(endpoint, headers=headers), timeout=2)
            self.assertEqual(error.exception.code, 403)
        self.assertEqual(self.access.httpd.server_address[0], '127.0.0.1')


class AutomaticAccessTests(unittest.TestCase):
    def setUp(self):
        self.fake = SignedChrome()
        self.real = browser.Browser(signed=True, profile=Path('/nonexistent/signed-auto-test'),
                                    chrome_finder=lambda: '/fake/chrome', launcher=self.fake.launcher)
        self.notified = threading.Event()
        self.notifier = Mock(side_effect=lambda *args, **kwargs: self.notified.set())
        self.auto = True
        self.identity = ('codex', 123, 'start', 'thread')
        self.server = signed.Access(self.real, self.notifier, auto=lambda: self.auto,
                                    identity_finder=lambda pane: self.identity, request_seconds=3)
        self.server._listen = Mock()
        self.routed = mac_browser.RoutedAccess(self.server, mac_browser.MacAccess(mac_browser.Broker()))
        self.addCleanup(self.fake.close)
        self.addCleanup(self.real.stop)
        self.addCleanup(self.routed.stop)

    def ask(self, pane='%12', **kwargs):
        return self.routed.ask('Read the requested account', pane, browser='server', **kwargs)

    def phone(self, verified=True, allow=False):
        self.notified.clear()
        results = []
        waiter = threading.Thread(target=lambda: results.append(self.ask(verified=verified)))
        waiter.start()
        try:
            self.assertTrue(self.notified.wait(2))
            self.assertTrue(self.notifier.call_args.kwargs['urgent'])
            row, = self.routed.state()['requests']
            (self.routed.allow if allow else self.routed.deny)(row['id'])
        finally:
            waiter.join(timeout=4)
            self.assertFalse(waiter.is_alive())
        return results[0]

    def test_verified_auto_reuses_an_active_grant_and_enforces_total_limit(self):
        result = self.ask(url='https://example.test/first', verified=True)
        self.assertTrue(result['ok'])
        self.assertNotIn('reused', result)
        tabs = set(self.real.tabs)
        grant, = self.routed.state()['grants']
        self.assertTrue(grant['auto'])
        self.assertTrue(self.routed.state()['auto'])
        self.assertEqual(self.ask(url='https://example.test/next', duration=1, verified=True), {**result, 'reused': True})
        self.assertEqual(self.real.tab(result['tab']).url, 'https://example.test/first')
        conflict = self.routed.ask('Same task', '%12', browser='chrome', verified=True)
        self.assertFalse(conflict['ok'])
        self.assertEqual(conflict['reason'], 'failed')
        self.assertEqual(conflict['error'], 'This chat has a live grant in the Signed-in browser on the Tether server. '
                         'Use that browser, or ask Mak to end the grant first.')
        self.assertNotIn('cdp', conflict)
        self.assertEqual(set(self.real.tabs), tabs)
        self.assertTrue(self.ask('%13', verified=True)['ok'])
        self.assertEqual(self.ask('%14', verified=True), {
            'ok': False, 'reason': 'busy', 'error': 'End a grant first (the limit is 2).'})
        self.assertEqual(len(self.routed.state()['grants']), 2)
        self.assertFalse(self.server.pending)
        self.notifier.assert_not_called()

    def test_live_grant_reuse_reaches_cli_output(self):
        with tempfile.TemporaryDirectory() as folder:
            proxy = browser_cdp.Proxy(browser.Browser(), config_path=Path(folder) / 'config.json', env_runner=Mock(),
                                      caller_check=Mock())
            proxy.signed_access = self.routed
            proxy.start()
            try:
                env = dict(os.environ, TETHER_CDP_URL=proxy.url, TMUX_PANE='%12')
                command = [sys.executable, agent_browser_cli.__file__, 'ask-signed', 'Read the account']
                first = subprocess.run(command, env=env, capture_output=True, text=True, timeout=5)
                second = subprocess.run(command, env=env, capture_output=True, text=True, timeout=5)
            finally:
                proxy.stop()
        self.assertEqual((first.returncode, first.stderr, second.returncode, second.stderr), (0, '', 0, ''))
        fresh = json.loads(first.stdout)
        self.assertNotIn('reused', fresh)
        self.assertEqual(json.loads(second.stdout), {**fresh, 'reused': True})

    def test_unverified_or_missing_identity_or_disabled_policy_uses_phone(self):
        cases = [(False, True, self.identity), (True, False, self.identity), (True, True, None),
                 (True, True, ('gone',)), (True, True, ('codex', 123, 'start'))]
        for auto, verified, identity in cases:
            with self.subTest(auto=auto, verified=verified, identity=identity):
                self.auto, self.identity = auto, identity
                self.assertEqual(self.phone(verified), {'ok': False, 'reason': 'denied'})
        self.assertFalse(self.server.grants)

    def test_manual_end_holds_process_until_phone_allow(self):
        original = self.ask(verified=True)
        grant, = self.routed.state()['grants']
        self.routed.end(grant['id'])
        self.identity = (*self.identity[:3], 'another-thread')
        self.assertEqual(self.phone(), {'ok': False, 'reason': 'denied'})
        allowed = self.phone(allow=True)
        self.assertTrue(allowed['ok'])
        self.assertNotEqual(allowed['tab'], original['tab'])
        grant, = self.routed.state()['grants']
        self.assertFalse(grant['auto'])
        self.server.end(grant['id'], 'expired')
        self.assertTrue(self.ask(verified=True)['ok'])
        self.assertTrue(self.routed.state()['grants'][0]['auto'])

    def test_expiry_reuses_saved_tab_with_a_new_token_and_navigates(self):
        original = self.ask(verified=True)
        tabs = set(self.real.tabs)
        grant, = self.routed.state()['grants']
        self.server.end(grant['id'], 'expired')
        result = self.ask(url='https://example.test/next', verified=True)
        self.assertTrue(result['ok'])
        self.assertEqual(result['tab'], original['tab'])
        self.assertNotEqual(result['cdp'], original['cdp'])
        self.assertEqual(self.real.tab(result['tab']).url, 'https://example.test/next')
        self.assertEqual(set(self.real.tabs), tabs)
        self.notifier.assert_not_called()

    def test_user_end_during_tab_creation_prevents_an_automatic_grant(self):
        self.enterContext(patch.object(self.real, '_adopt_popup'))
        self.assertTrue(self.ask(verified=True)['ok'])
        grant, = self.routed.state()['grants']
        tabs = set(self.real.tabs)
        self.identity = (*self.identity[:3], 'another-thread')
        new_tab = self.real.new_tab

        def end_after_open(*args):
            row = new_tab(*args)
            self.routed.end(grant['id'])
            return row

        with patch.object(self.real, 'new_tab', side_effect=end_after_open):
            self.assertEqual(self.ask(verified=True), {
                'ok': False, 'reason': 'failed',
                'error': "Mak ended this chat's signed-in access. Do not ask again unless Mak says so. "
                         "The next ask waits for Mak's Allow on the phone."})
        self.assertEqual(set(self.real.tabs), tabs)
        self.assertFalse(self.routed.state()['grants'])
        self.assertFalse(self.server.pending)
        self.assertEqual(self.phone(), {'ok': False, 'reason': 'denied'})

    def test_new_chat_replaces_an_opening_grant_and_closes_its_tab(self):
        self.enterContext(patch.object(self.real, '_adopt_popup'))
        self.real.new_tab()
        tabs = set(self.real.tabs)
        opened, finish_open = threading.Event(), threading.Event()
        new_tab = self.real.new_tab

        def pause_after_open(*args):
            row = new_tab(*args)
            opened.set()
            self.assertTrue(finish_open.wait(10))
            return row

        with (patch.object(self.real, 'new_tab', side_effect=pause_after_open),
              ThreadPoolExecutor(max_workers=2) as workers):
            original = workers.submit(self.ask, verified=True)
            try:
                self.assertTrue(opened.wait(2))
                self.identity = (*self.identity[:3], 'another-thread')
                self.auto = False
                replacement = workers.submit(self.ask, verified=True)
                self.assertTrue(self.notified.wait(2))
                row, = self.routed.state()['requests']
                self.routed.deny(row['id'])
                self.assertEqual(replacement.result(timeout=2), {'ok': False, 'reason': 'denied'})
            finally:
                finish_open.set()
            self.assertEqual(original.result(timeout=2), {'ok': False, 'reason': 'denied'})
        self.assertEqual(set(self.real.tabs), tabs)
        self.assertFalse(self.routed.state()['grants'])

    def test_deadline_or_stop_after_open_closes_the_new_tab(self):
        self.enterContext(patch.object(self.real, '_adopt_popup'))
        new_tab = self.real.new_tab
        new_tab()
        tabs = set(self.real.tabs)

        def expire(slot):
            slot['deadline'] = 0

        def stop(slot):
            self.server.stopped = True  # Leave the slot unanswered to exercise the independent stop check.

        for interrupt in (expire, stop):
            with self.subTest(interrupt=interrupt.__name__):
                def open_then_interrupt(*args):
                    row = new_tab(*args)
                    slot, = self.server.pending.values()
                    interrupt(slot)
                    return row

                with patch.object(self.real, 'new_tab', side_effect=open_then_interrupt):
                    self.assertEqual(self.ask(verified=True), {
                        'ok': False, 'reason': 'failed', 'error': 'That request is no longer pending.'})
                self.assertEqual(set(self.real.tabs), tabs)
                self.assertFalse(self.routed.state()['grants'])

    def test_browser_stop_during_open_fails_with_its_cause_and_closes_the_tab(self):
        self.enterContext(patch.object(self.real, '_adopt_popup'))
        new_tab = self.real.new_tab
        new_tab()
        tabs = set(self.real.tabs)

        def open_then_stop(*args):
            row = new_tab(*args)
            self.server.browser_stopped()  # The pipe reader's path: it answers the slot, not Mak.
            return row

        with patch.object(self.real, 'new_tab', side_effect=open_then_stop):
            self.assertEqual(self.ask(verified=True), {
                'ok': False, 'reason': 'failed', 'error': 'The signed-in browser stopped. Ask again.'})
        self.assertEqual(set(self.real.tabs), tabs)
        self.assertFalse(self.routed.state()['grants'])

    def test_navigate_failure_after_create_closes_the_new_tab(self):
        self.enterContext(patch.object(self.real, '_adopt_popup'))
        self.real.new_tab()
        tabs = set(self.real.tabs)
        with patch.object(self.real, '_navigate', side_effect=browser.BrowserError('Navigation timed out.')):
            self.assertEqual(self.ask(url='https://example.test/slow', verified=True), {
                'ok': False, 'reason': 'failed', 'error': 'Navigation timed out.'})
        self.assertEqual(set(self.real.tabs), tabs)
        self.assertFalse(self.routed.state()['grants'])

    def test_grant_setup_exception_closes_the_new_tab(self):
        self.enterContext(patch.object(self.real, '_adopt_popup'))
        self.real.new_tab()
        tabs = set(self.real.tabs)
        error = RuntimeError('Grant setup failed.')
        with patch.object(self.server, '_grant_answer', side_effect=error):
            self.assertEqual(self.ask(verified=True), {'ok': False, 'reason': 'failed', 'error': str(error)})
        self.assertEqual(set(self.real.tabs), tabs)
        self.assertFalse(self.server.grants)

    def test_close_error_preserves_the_original_open_failure(self):
        self.enterContext(patch.object(self.real, '_adopt_popup'))
        self.real.new_tab()
        for kind in (browser.BrowserError, ValueError):
            with self.subTest(kind=kind):
                with (patch.object(self.server, '_check_hold', side_effect=ValueError('Open failed.')),
                      patch.object(self.real, 'close_tab', side_effect=kind('Close failed.')) as close):
                    self.assertEqual(self.ask(verified=True), {'ok': False, 'reason': 'failed', 'error': 'Open failed.'})
                    close.assert_called_once()
                self.real.close_tab(close.call_args.args[0])

    def test_failed_reuse_leaves_the_saved_tab_open(self):
        original = self.ask(verified=True)
        grant, = self.routed.state()['grants']
        self.server.end(grant['id'], 'expired')
        tabs = set(self.real.tabs)
        with (patch.object(self.server, '_check_hold', side_effect=ValueError('Open failed.')),
              patch.object(self.real, 'new_tab', wraps=self.real.new_tab) as create):
            self.assertEqual(self.ask(verified=True), {'ok': False, 'reason': 'failed', 'error': 'Open failed.'})
            create.assert_not_called()
        self.assertEqual(set(self.real.tabs), tabs)
        self.assertEqual(self.real.tab(original['tab']).mode, 'saved')

    def test_auto_does_not_reuse_a_tab_that_is_gone_controlled_or_used_by_mak(self):
        # A deferred Target.targetCreated callback can restore a tab after this test removes it from the cache.
        self.enterContext(patch.object(self.real, '_adopt_popup'))
        identity = self.identity

        def watched(tab): tab.viewers = 1
        def typed(tab): tab.last_input = self.real.clock() + 1
        def moved(tab): tab.url = 'https://bank.example/transfer'
        def other_process(tab): self.identity = ('claude', 999, 'later', 'thread')
        changes = {'removed': lambda tab: self.real.tabs.pop(tab.target), 'controlled': lambda tab: setattr(tab, 'agent_client', object()),
                   'watched': watched, 'typed': typed, 'moved': moved, 'other_process': other_process}
        for name, change in changes.items():
            with self.subTest(name):
                self.identity = identity
                original = self.ask(verified=True)
                grant, = self.routed.state()['grants']
                self.server.end(grant['id'], 'expired')
                tab = self.real.tab(original['tab'])
                change(tab)
                result = self.ask(verified=True)
                self.assertTrue(result['ok'])
                self.assertNotEqual(result['tab'], original['tab'])
                if name in ('watched', 'typed', 'moved'):
                    self.assertEqual(tab.mode, 'saved')
                    self.assertIsNone(tab.grant)
                self.server.end(self.routed.state()['grants'][0]['id'], 'expired')
                for target in [row for row in list(self.real.tabs) if row != result['tab']]:
                    self.real.tabs.pop(target)

    def test_live_view_poll_or_show_after_the_end_keeps_the_tab_from_reuse(self):
        # The production path: a signed browser in a container, where the live view never registers
        # viewers or input. Only the panel's poll (browser/tabs?tab=ID) and show() say Mak is there.
        from test_browser import FakeHandler
        from test_browser_container import FakeContainer
        self.real.stop()
        self.real = browser.Browser(signed=True, container=FakeContainer(self.fake))
        self.addCleanup(self.real.stop)
        self.server.browser = self.real
        now = [1000.0]
        self.real.clock = lambda: now[0]

        def show(tab):
            now[0] += 30
            with patch.object(self.real, '_set_window_bounds'):  # the fake has no window; sizing is not tested here
                self.real.show(tab.target)

        def poll(tab):
            handler = FakeHandler(f'/mobile/api/browser/tabs?browser=signed&tab={tab.target}')
            with patch.object(self.real, 'refresh'):
                browser_api.get(handler, self.real, signed_browser=self.real)
            self.assertEqual(handler.replies[0][0], 200)

        def end(result):
            now[0] += 60
            self.server.end(self.routed.state()['grants'][0]['id'], 'expired')
            return self.real.tab(result['tab'])

        cases = {'poll after the end': lambda tab: (now.__setitem__(0, now[0] + 30), poll(tab)),
                 'show after the end': show,
                 'poll just before the end': None, 'nobody watched': False}
        for name, after in cases.items():
            with self.subTest(name):
                original = self.ask(verified=True)
                tab = self.real.tab(original['tab'])
                if after is None:
                    now[0] += 55
                    poll(tab)
                    now[0] -= 55  # end() adds 60: the poll lands 5 s before the end, while the panel is still open
                tab = end(original)
                self.assertEqual(tab.viewers, 0)
                if after:
                    after(tab)
                now[0] += 120
                result = self.ask(verified=True)
                self.assertTrue(result['ok'])
                if after is False:
                    self.assertEqual(result['tab'], original['tab'])
                else:
                    self.assertNotEqual(result['tab'], original['tab'])
                    self.assertEqual((tab.mode, tab.grant), ('saved', None))
                self.server.end(self.routed.state()['grants'][0]['id'], 'expired')
                for target in [row for row in list(self.real.tabs) if row != result['tab']]:
                    self.real.tabs.pop(target)
                self.server.last_tab.clear()
                self.real.tabs.clear()

    def set_up_window_view_reuse(self, *, window_view, poll_before_end=None, after_end=30, before_end=None):
        from test_browser_container import FakeContainer
        self.real.stop()
        self.real = browser.Browser(signed=True, container=FakeContainer(self.fake))
        self.addCleanup(self.real.stop)
        self.server.browser = self.real
        now = self.now = [1000.0]
        self.real.clock = lambda: now[0]
        original = self.ask(verified=True)
        self.assertTrue(original['ok'])
        panel_tab = self.real.new_tab()['id']
        self.assertNotEqual(original['tab'], panel_tab)
        self.real.window_view = window_view
        if before_end:
            before_end(panel_tab)  # 60 s before the end: its own stamp is older than the grace
        if poll_before_end is not None:
            now[0] += 60 - poll_before_end
            self.poll_panel_tab(panel_tab)
            now[0] += poll_before_end
        else:
            now[0] += 60
        grant, = self.routed.state()['grants']
        self.server.end(grant['id'], 'expired')
        now[0] += after_end
        return original['tab'], panel_tab

    def window_calls(self, fail=False, state=None):
        # The fake Chrome has no window: answer the two window calls so the real _set_window_bounds runs.
        state = [state or ('maximized' if self.real.window_view else 'fullscreen')]
        call = self.real.conn.call

        def answer(method, params=None, *args, **kwargs):
            if method == 'Browser.getWindowForTarget':
                return {'windowId': 7, 'bounds': {'windowState': state[0]}}
            if method == 'Browser.setWindowBounds':
                if fail:
                    raise browser.BrowserError('Chrome did not answer.')
                state[0] = params['bounds']['windowState']
                return {}
            return call(method, params, *args, **kwargs)
        return patch.object(self.real.conn, 'call', side_effect=answer)

    def poll_panel_tab(self, target):
        handler = FakeHandler(f'/mobile/api/browser/tabs?browser=signed&tab={target}')
        with patch.object(self.real, 'refresh'):
            browser_api.get(handler, self.real, signed_browser=self.real)
        self.assertEqual(handler.replies[0][0], 200)

    def assert_window_view_reuse(self, original, *, reused):
        result = self.ask(verified=True)
        self.assertTrue(result['ok'])
        if reused:
            self.assertEqual(result['tab'], original)
        else:
            self.assertNotEqual(result['tab'], original)
            tab = self.real.tab(original)
            self.assertEqual((tab.mode, tab.grant), ('saved', None))

    def test_whole_window_poll_of_other_tab_blocks_reuse(self):
        original, panel_tab = self.set_up_window_view_reuse(window_view=True)
        self.poll_panel_tab(panel_tab)
        self.assert_window_view_reuse(original, reused=False)

    def test_single_tab_poll_of_other_tab_allows_reuse(self):
        original, panel_tab = self.set_up_window_view_reuse(window_view=False)
        self.poll_panel_tab(panel_tab)
        self.assert_window_view_reuse(original, reused=True)

    def test_whole_window_poll_still_blocks_reuse_after_view_turns_off(self):
        original, panel_tab = self.set_up_window_view_reuse(window_view=True)
        self.poll_panel_tab(panel_tab)
        with patch.object(self.real, '_set_window_bounds'):
            self.assertEqual(self.real.set_window_view(panel_tab, False), {'window_view': False})
        self.assert_window_view_reuse(original, reused=False)

    def test_whole_window_with_old_poll_allows_reuse(self):
        original, _ = self.set_up_window_view_reuse(window_view=True, poll_before_end=60)
        self.assert_window_view_reuse(original, reused=True)

    def test_whole_window_poll_of_closed_tab_blocks_reuse(self):
        original, panel_tab = self.set_up_window_view_reuse(window_view=True)
        self.real.close_tab(panel_tab)
        self.assertNotIn(panel_tab, self.real.tabs)
        self.poll_panel_tab(panel_tab)
        self.assert_window_view_reuse(original, reused=False)

    def test_turning_off_whole_window_without_a_later_poll_blocks_reuse(self):
        original, panel_tab = self.set_up_window_view_reuse(window_view=True, poll_before_end=60)
        with self.window_calls():
            self.assertEqual(self.real.set_window_view(panel_tab, False), {'window_view': False})
        self.assert_window_view_reuse(original, reused=False)

    def test_whole_window_poll_just_before_the_end_blocks_a_quick_ask(self):
        # The next 2 s poll has not come yet: only the grace says the panel was open at the end.
        original, _ = self.set_up_window_view_reuse(window_view=True, poll_before_end=5, after_end=1)
        self.assert_window_view_reuse(original, reused=False)

    def fail_turn_on(self, panel_tab):
        with self.window_calls(fail=True), self.assertRaises(browser.BrowserError):
            self.real.set_window_view(panel_tab, True)

    def test_failed_turn_on_counts_polls_as_whole_window_until_the_window_is_known(self):
        # A failed toggle (and failed restore) can leave the tab strip on display while window_view stays False.
        original, panel_tab = self.set_up_window_view_reuse(window_view=False, before_end=self.fail_turn_on)
        self.assertFalse(self.real.window_view)
        self.assertTrue(self.real.shows_whole_window())
        self.poll_panel_tab(panel_tab)
        self.assert_window_view_reuse(original, reused=False)

    def test_failed_turn_on_stops_counting_after_the_window_is_set_again(self):
        def fail_then_show(panel_tab):
            self.fail_turn_on(panel_tab)
            with self.window_calls():
                self.real.show(panel_tab)
            self.assertFalse(self.real.shows_whole_window())
        original, panel_tab = self.set_up_window_view_reuse(window_view=False, before_end=fail_then_show)
        self.poll_panel_tab(panel_tab)
        self.assert_window_view_reuse(original, reused=True)

    def test_failed_turn_on_mark_ends_with_the_browser(self):
        _, panel_tab = self.set_up_window_view_reuse(window_view=False)
        self.fail_turn_on(panel_tab)
        self.assertTrue(self.real.shows_whole_window())
        self.real.stop()
        self.assertFalse(self.real.shows_whole_window())

    def test_failed_turn_on_mark_stays_until_show_also_after_its_tab_closes(self):
        # Another window call is no proof: only show() puts a known window on top. Closing the tab leaves its window.
        _, panel_tab = self.set_up_window_view_reuse(window_view=False)
        self.fail_turn_on(panel_tab)
        with self.window_calls(state='maximized'):  # the timed-out command landed late; adoption sets fullscreen
            other = self.real.new_tab()['id']
            self.assertTrue(self.real.shows_whole_window())
            self.real.close_tab(panel_tab)
            self.assertTrue(self.real.shows_whole_window())
            self.real.show(other)
        self.assertFalse(self.real.shows_whole_window())

    def test_successful_toggle_on_and_off_clears_the_mark(self):
        def toggle(panel_tab):
            with self.window_calls():
                self.real.set_window_view(panel_tab, True)
            with self.window_calls():
                self.real.set_window_view(panel_tab, False)
            self.assertFalse(self.real.shows_whole_window())
        original, panel_tab = self.set_up_window_view_reuse(window_view=False, before_end=toggle)
        self.poll_panel_tab(panel_tab)
        self.assert_window_view_reuse(original, reused=True)

    def test_failed_show_keeps_the_mark(self):
        # Chromium hangs: the toggle timed out, and the show of Mak's next tab pick times out too.
        _, panel_tab = self.set_up_window_view_reuse(window_view=False)
        self.fail_turn_on(panel_tab)
        with self.window_calls(fail=True, state='maximized'), self.assertRaises(browser.BrowserError):
            self.real.show(panel_tab)
        self.assertTrue(self.real.shows_whole_window())

    def test_turning_on_whole_window_without_poll_blocks_reuse(self):
        original, panel_tab = self.set_up_window_view_reuse(window_view=False)
        with patch.object(self.real, '_set_window_bounds'):
            self.assertEqual(self.real.set_window_view(panel_tab, True), {'window_view': True})
        self.assert_window_view_reuse(original, reused=False)

    def test_auto_failure_removes_slot_and_hides_capability_urls_and_paths(self):
        for message, error in [
            ('Chrome refused the tab.', 'Chrome refused the tab.'),
            ('Failed to open /private/profile', 'The signed-in browser could not open a tab.'),
            ('Failed at ws://localhost:1/cdp-signed/secret', 'The signed-in browser could not open a tab.'),
        ]:
            with self.subTest(message=message), patch.object(self.real, 'new_tab', side_effect=browser.BrowserError(message)):
                self.assertEqual(self.ask(verified=True), {'ok': False, 'reason': 'failed', 'error': error})
                self.assertFalse(self.server.pending)
        self.notifier.assert_not_called()
        self.assertTrue(self.ask(verified=True)['ok'])

    def test_policy_route_persists_strict_booleans_without_ending_live_grants(self):
        proxy = Mock(signed_access=self.routed)
        with patch.object(paths, 'CONFIG', paths.CONFIG / signed.secrets.token_hex(8)):
            self.server.auto = signed.agents_allowed
            file = paths.CONFIG / 'signed-browser-agents'
            self.assertTrue(signed.agents_allowed())
            result = self.ask(verified=True)
            for value in ({}, {'auto': 0}, {'auto': 'off'}, {'auto': None}):
                handler = FakeHandler(browser_api.PREFIX + 'signed/policy', value)
                browser_api.post(handler, the_proxy=proxy, signed_browser=self.real)
                self.assertEqual(handler.replies[0][0], 400)
                self.assertFalse(file.exists())
            for auto in (False, True):
                version = self.real.version
                handler = FakeHandler(browser_api.PREFIX + 'signed/policy', {'auto': auto})
                browser_api.post(handler, the_proxy=proxy, signed_browser=self.real)
                status, state = handler.replies[0]
                self.assertEqual((status, state['browser'], state['auto']), (200, 'signed', auto))
                self.assertEqual(state['grants'][0]['tab'], result['tab'])
                self.assertGreater(self.real.version, version)
                self.assertEqual(file.read_text().strip(), 'on' if auto else 'off')
                self.assertIs(signed.agents_allowed(), auto)
                if not auto:
                    self.assertEqual(self.phone(), {'ok': False, 'reason': 'denied'})
            self.assertEqual(file.parent.stat().st_mode & 0o777, 0o700)
            file.write_text('other')
            self.assertTrue(signed.agents_allowed())


def _ws_open(test, port, path):
    sock = socket.create_connection(('127.0.0.1', port), timeout=3)
    test.addCleanup(sock.close)
    stream = sock.makefile('rb')
    test.addCleanup(stream.close)
    sock.sendall((f'GET {path} HTTP/1.1\r\n'
                  f'Host: 127.0.0.1:{port}\r\n'
                  'Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n'
                  'Sec-WebSocket-Key: YWJjZGVmZ2hpamtsbW5vcA==\r\n\r\n').encode())
    status = stream.readline()
    test.assertIn(b'101', status, f'Expected 101, got {status!r}')
    while stream.readline() != b'\r\n':
        pass
    return sock, stream


def _ws_send_json(sock, payload):
    raw = json.dumps(payload).encode('utf-8')
    mask = b'\x12\x34\x56\x78'
    size = len(raw)
    if size < 126:
        head = bytes([0x81, 0x80 | size])
    elif size < 65536:
        head = bytes([0x81, 0x80 | 126]) + struct.pack('!H', size)
    else:
        head = bytes([0x81, 0x80 | 127]) + struct.pack('!Q', size)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(raw))
    sock.sendall(head + mask + masked)


def _ws_read_frame(stream):
    head = stream.read(2)
    if len(head) < 2:
        return None, b''
    opcode = head[0] & 0x0f
    size = head[1] & 0x7f
    if size == 126:
        size = struct.unpack('!H', stream.read(2))[0]
    elif size == 127:
        size = struct.unpack('!Q', stream.read(8))[0]
    return opcode, stream.read(size)


def _ws_call(sock, stream, ident, method, params=None, session=None):
    msg = {'id': ident, 'method': method, 'params': params or {}}
    if session:
        msg['sessionId'] = session
    _ws_send_json(sock, msg)
    while True:
        opcode, data = _ws_read_frame(stream)
        if opcode is None:
            raise EOFError('WebSocket closed before reply')
        if opcode == 1:
            parsed = json.loads(data.decode('utf-8'))
            if parsed.get('id') == ident:
                return parsed


class SignedMcpRoutingTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(prefix='tether-signed-mcp-')
        self.addCleanup(self.folder.cleanup)
        self.test_chrome = Chrome()
        self.addCleanup(self.test_chrome.close)
        self.test_browser = browser.Browser(chrome_finder=lambda: '/fake/chrome', launcher=self.test_chrome.launcher)
        self.addCleanup(self.test_browser.stop)

        self.signed_chrome = SignedChrome()
        self.addCleanup(self.signed_chrome.close)
        self.signed_browser = browser.Browser(signed=True, profile=Path(self.folder.name) / 'signed-profile',
                                              chrome_finder=lambda: '/fake/chrome', launcher=self.signed_chrome.launcher)
        self.addCleanup(self.signed_browser.stop)

        self.now = [1000.0]
        self.identity = ('agy', 100, 'start-1', 'thread-A')
        self.chat = None  # What the agent process itself shows (agents.live_chat); None: it gives no id, as Codex.
        self.auto = True
        self.server_access = signed.Access(
            self.signed_browser,
            agent_finder=lambda pane: 'agy',
            clock=lambda: self.now[0],
            identity_finder=lambda pane: self.identity,
            chat_finder=lambda identity: self.chat,
            auto=lambda: self.auto,
            request_seconds=3,
        )
        self.mac_broker = mac_browser.Broker()
        self.mac_access = mac_browser.MacAccess(
            self.mac_broker,
            agent_finder=lambda pane: 'agy',
            clock=lambda: self.now[0],
            identity_finder=lambda pane: self.identity,
            chat_finder=lambda identity: self.chat,
            auto=lambda: self.auto,
            request_seconds=3,
        )
        self.routed = mac_browser.RoutedAccess(self.server_access, self.mac_access)

        self.located = [(555, '%12')]
        self.pane_finder_value = ['%12']
        self.proxy = browser_cdp.Proxy(
            self.test_browser,
            config_path=Path(self.folder.name) / 'agent-browser.json',
            env_runner=Mock(),
            caller_check=Mock(),
            pane_finder=lambda *a: self.pane_finder_value[0],
            pane_locator=self._locate,
        )
        self.proxy.signed_access = self.routed
        self.routed.set_on_grant_started(self.proxy.disconnect_mcp_pane)
        self.proxy.start()
        self.addCleanup(self.proxy.stop)

    def _locate(self, handler):
        value = self.located[0]
        if isinstance(value, type) and issubclass(value, BaseException):
            raise value
        if isinstance(value, BaseException):
            raise value
        return value

    def _mcp_path(self):
        return f"/cdp?token={self.proxy.config['token']}"

    def _script_path(self):
        return f"/cdp/{self.proxy.config['token']}"

    def _ask_signed_http(self, pane='%12', text='Work in Scrut', **extra):
        url = self.proxy.url.replace('ws:', 'http:').replace('/cdp/', '/ask-signed/')
        body = json.dumps({'text': text, 'pane': pane, **extra}).encode()
        with urlopen(Request(url, data=body), timeout=5) as response:
            return json.load(response)

    def test_mcp_routes_to_signed_grant_switches_existing_socket_and_returns_to_test(self):
        # 1. Before any grant, MCP connects to the Test browser (private context, no signed tabs).
        sock1, stream1 = _ws_open(self, self.proxy.live_port, self._mcp_path())
        wait_for(lambda: len(self.proxy.clients) == 1)
        self.assertEqual(len(self.server_access.clients), 0)
        reply = _ws_call(sock1, stream1, 1, 'Target.createTarget', {'url': 'https://test-only.example'})
        self.assertIn('targetId', reply['result'])
        self.assertEqual(self.signed_browser.tabs, {})

        # Add an unrelated saved tab in the signed browser: it must never become visible to the agent.
        self.signed_browser.new_tab('https://private-mail.example', 'saved')
        unrelated = set(self.signed_browser.tabs)

        # 2. ask-signed succeeds -> existing Test MCP socket for %12 is closed automatically.
        result = self._ask_signed_http(pane='%12', url='https://scrut.example')
        self.assertTrue(result['ok'])
        granted_tab = result['tab']
        self.assertNotIn(granted_tab, unrelated)

        opcode, close_data = _ws_read_frame(stream1)
        self.assertEqual(opcode, 8)
        self.assertEqual(struct.unpack('!H', close_data[:2])[0], 1000)
        self.assertIn('signed-in browser', close_data[2:].decode())
        wait_for(lambda: len(self.proxy.clients) == 0)

        # 3. Reconnect on the SAME PLAYWRIGHT_MCP_CDP_ENDPOINT -> routes to the granted Signed-in tab!
        sock2, stream2 = _ws_open(self, self.proxy.live_port, self._mcp_path())
        wait_for(lambda: len(self.server_access.clients) == 1)
        self.assertEqual(len(self.proxy.clients), 0)

        targets = _ws_call(sock2, stream2, 2, 'Target.getTargets')
        infos = targets['result']['targetInfos']
        self.assertEqual([info['targetId'] for info in infos], [granted_tab])
        self.assertEqual(infos[0]['browserContextId'], 'signed-default')

        attached = _ws_call(sock2, stream2, 3, 'Target.attachToTarget', {'targetId': granted_tab, 'flatten': True})
        session = attached['result']['sessionId']
        nav = _ws_call(sock2, stream2, 4, 'Page.navigate', {'url': 'https://scrut.example/dashboard'}, session=session)
        self.assertIn('result', nav)
        # Signed-access allowlist is still enforced.
        denied = _ws_call(sock2, stream2, 5, 'Browser.close')
        self.assertEqual(denied['error']['code'], -32601)

        # 4. End the grant -> MCP WebSocket closes with 4000 "Access ended", direct signed URL returns 410,
        # and next MCP reconnect cleanly returns to the Test browser.
        grant_id = self.server_access.state()['grants'][0]['id']
        self.routed.end(grant_id)
        assert_grant_close(self, stream2, 'It was ended in Tether.')
        assert_ended_http(self, result['cdp'], 'tether_end', 'It was ended in Tether.')

        sock3, stream3 = _ws_open(self, self.proxy.live_port, self._mcp_path())
        wait_for(lambda: len(self.proxy.clients) == 1)
        self.assertEqual(len(self.server_access.clients), 0)
        test_targets = _ws_call(sock3, stream3, 6, 'Target.getTargets')
        self.assertNotIn(granted_tab, [info['targetId'] for info in test_targets['result']['targetInfos']])

    def test_cross_pane_and_unproven_pane_cannot_reach_signed_grant(self):
        result = self._ask_signed_http(pane='%12', url='https://scrut.example')
        self.assertTrue(result['ok'])
        granted_tab = result['tab']

        for case, locator_value in (
            ('other-pane', (777, '%99')),
            ('no-pane', (777, None)),
            ('none', None),
            ('mismatch', caller_pane.Mismatch()),
            ('unknown', caller_pane.Unknown()),
        ):
            with self.subTest(case=case):
                self.located[0] = locator_value
                # Even if unhardened pane_finder would say %12, signed routing MUST fail closed!
                self.pane_finder_value[0] = '%12'
                sock, stream = _ws_open(self, self.proxy.live_port, self._mcp_path())
                wait_for(lambda: len(self.proxy.clients) >= 1)
                self.assertEqual(len(self.server_access.clients), 0)
                targets = _ws_call(sock, stream, 1, 'Target.getTargets')
                self.assertNotIn(granted_tab, [info['targetId'] for info in targets['result']['targetInfos']])
                stream.close()
                sock.close()
                wait_for(lambda: len(self.proxy.clients) == 0)

    def test_stale_identity_rejected_at_mcp_upgrade(self):
        result = self._ask_signed_http(pane='%12', url='https://scrut.example')
        self.assertTrue(result['ok'])
        granted_tab = result['tab']

        for case, new_identity in (
            ('cleared-chat', ('agy', 100, 'start-1', 'thread-B')),
            ('restarted-agent', ('agy', 200, 'start-2', 'thread-A')),
            ('different-agent', ('claude', 100, 'start-1', 'thread-A')),
            ('gone', ('gone',)),
            ('unknown-identity', None),
        ):
            with self.subTest(case=case):
                self.identity = new_identity
                sock, stream = _ws_open(self, self.proxy.live_port, self._mcp_path())
                wait_for(lambda: len(self.proxy.clients) >= 1)
                self.assertEqual(len(self.server_access.clients), 0)
                targets = _ws_call(sock, stream, 1, 'Target.getTargets')
                self.assertNotIn(granted_tab, [info['targetId'] for info in targets['result']['targetInfos']])
                stream.close()
                sock.close()
                wait_for(lambda: len(self.proxy.clients) == 0)

    def test_tether_cdp_url_path_auth_stays_on_test_browser_and_not_disconnected(self):
        # A script connected via TETHER_CDP_URL (/cdp/<token>) stays in Test browser even when %12 gets a grant.
        script_sock, script_stream = _ws_open(self, self.proxy.live_port, self._script_path())
        wait_for(lambda: len(self.proxy.clients) == 1)

        result = self._ask_signed_http(pane='%12', url='https://scrut.example')
        self.assertTrue(result['ok'])
        granted_tab = result['tab']

        # Script socket was NOT closed when the grant started, and still talks to Test browser.
        reply = _ws_call(script_sock, script_stream, 1, 'Target.getTargets')
        self.assertNotIn(granted_tab, [info['targetId'] for info in reply['result']['targetInfos']])

        # A brand-new TETHER_CDP_URL script connection also stays on Test browser.
        script_sock2, script_stream2 = _ws_open(self, self.proxy.live_port, self._script_path())
        reply2 = _ws_call(script_sock2, script_stream2, 2, 'Target.getTargets')
        self.assertNotIn(granted_tab, [info['targetId'] for info in reply2['result']['targetInfos']])
        self.assertEqual(len(self.server_access.clients), 0)

    def test_denied_ask_signed_keeps_test_mcp_and_no_token_in_version_route(self):
        self.auto = False
        sock, stream = _ws_open(self, self.proxy.live_port, self._mcp_path())
        wait_for(lambda: len(self.proxy.clients) == 1)

        results = []
        waiter = threading.Thread(target=lambda: results.append(self._ask_signed_http(pane='%12')), daemon=True)
        waiter.start()
        wait_for(lambda: self.server_access.state()['requests'])
        self.routed.deny(self.server_access.state()['requests'][0]['id'])
        waiter.join(timeout=3)
        self.assertEqual(results, [{'ok': False, 'reason': 'denied'}])

        # Existing Test MCP socket stays alive and usable.
        reply = _ws_call(sock, stream, 1, 'Browser.getVersion')
        self.assertIn('result', reply)
        self.assertEqual(len(self.server_access.clients), 0)

        # Even with a live grant, /cdp/json/version?token=... never exposes the signed grant token.
        self.auto = True
        granted = self._ask_signed_http(pane='%12')
        self.assertTrue(granted['ok'])
        grant_token = granted['cdp'].rsplit('/', 1)[-1]
        version_url = f"http://127.0.0.1:{self.proxy.live_port}/cdp/json/version?token={self.proxy.config['token']}"
        with urlopen(Request(version_url), timeout=3) as response:
            body = json.load(response)
        self.assertEqual(body['webSocketDebuggerUrl'], self.proxy.cdp_endpoint)
        self.assertNotIn(grant_token, json.dumps(body))

    def test_expired_grant_retires_at_mcp_upgrade_and_returns_to_test(self):
        result = self._ask_signed_http(pane='%12', minutes=1)
        self.assertTrue(result['ok'])
        granted_tab = result['tab']
        # Advance clock past expiry without waiting for the timer thread.
        self.now[0] += 120

        sock, stream = _ws_open(self, self.proxy.live_port, self._mcp_path())
        wait_for(lambda: len(self.proxy.clients) == 1)
        self.assertEqual(len(self.server_access.clients), 0)
        targets = _ws_call(sock, stream, 1, 'Target.getTargets')
        self.assertNotIn(granted_tab, [info['targetId'] for info in targets['result']['targetInfos']])

    def test_mcp_routes_to_chrome_grant_too(self):
        # Register a fake connected Chrome extension grant in MacAccess and verify MCP routes to it.
        device = Mock(closed=False, ended=set(), close_reason=None)
        device.busy.return_value = False
        device.request.return_value = {'tab': 7, 'target': 'CHROME_T7', 'expires': (self.now[0] + 600) * 1000}
        self.mac_broker.connected = lambda: device
        self.mac_access.browser.conn.call = Mock(side_effect=lambda method, params=None, session=None, **kw: (
            {'targetInfo': {'targetId': 'CHROME_T7', 'type': 'page', 'url': 'https://chrome.example', 'title': 'Chrome'}}
            if method == 'Target.getTargetInfo' else {'sessionId': 'real-s1'} if method == 'Target.attachToTarget' else {}
        ))
        self.mac_access.browser.refresh = Mock()

        result = self._ask_signed_http(pane='%12', browser='chrome', url='https://chrome.example')
        self.assertTrue(result['ok'])
        self.assertEqual(result['browser'], 'chrome')

        sock, stream = _ws_open(self, self.proxy.live_port, self._mcp_path())
        wait_for(lambda: len(self.mac_access.clients) == 1)
        self.assertEqual(len(self.proxy.clients), 0)
        targets = _ws_call(sock, stream, 1, 'Target.getTargets')
        self.assertEqual([info['targetId'] for info in targets['result']['targetInfos']], ['CHROME_T7'])

        grant_id = self.mac_access.state()['grants'][0]['id']
        self.routed.end(grant_id)
        assert_grant_close(self, stream, 'It was ended in Tether.')

    def _is_routed_to_signed(self):
        before = len(self.server_access.clients)
        before_proxy = len(self.proxy.clients)
        sock, stream = _ws_open(self, self.proxy.live_port, self._mcp_path())
        wait_for(lambda: len(self.server_access.clients) + len(self.proxy.clients) > before + before_proxy)
        routed = len(self.server_access.clients) > before
        stream.close()
        sock.close()
        wait_for(lambda: len(self.server_access.clients) == before and len(self.proxy.clients) == before_proxy)
        return routed

    def test_grant_without_identity_never_routes_mcp_but_explicit_url_still_works(self):
        # Finding 1 (probe_r1 case 1): discovery fails at ask time -> grant stores identity=None (phone Allow).
        self.auto = False
        self.identity = None
        results = []
        waiter = threading.Thread(target=lambda: results.append(self._ask_signed_http(pane='%12')), daemon=True)
        waiter.start()
        wait_for(lambda: self.server_access.state()['requests'])
        self.routed.allow(self.server_access.state()['requests'][0]['id'])
        waiter.join(timeout=5)
        self.assertTrue(results and results[0]['ok'], results)
        self.assertIs(results[0]['mcp'], False)
        grant = next(iter(self.server_access.grants.values()))
        self.assertIsNone(grant.identity)
        self.assertIsNone(grant.mcp_identity)
        self.assertIs(grant.row['mcp'], False)
        for now in (('claude', 999, 'start-9', 'thread-Z'), ('gone',), None, ('agy', 100, 'start-1', 'thread-A')):
            with self.subTest(now=now):
                self.identity = now
                self.assertFalse(self._is_routed_to_signed())
        # Explicit grant capability URL still works for that grant.
        explicit = open_grant_socket(self, self.server_access, grant)
        self.assertEqual(len(self.server_access.clients), 1)
        explicit.close()

    def test_pending_grant_never_routes_even_after_watch_adopts_id_and_strict_recovers(self):
        # Finding r2 a1 (probe_r2 test A): grant asked while chat id is unknown returns mcp:false and NEVER routes
        # MCP even after _check adopts a chat id (adopted id is for the watch only).
        self.auto = False
        self.identity = ('codex', 100, 'start-1', None)
        test_sock, test_stream = _ws_open(self, self.proxy.live_port, self._mcp_path())
        wait_for(lambda: any(c.transport for c in self.proxy.clients))
        results = []
        waiter = threading.Thread(target=lambda: results.append(self._ask_signed_http(pane='%12')), daemon=True)
        waiter.start()
        wait_for(lambda: self.server_access.state()['requests'])
        self.routed.allow(self.server_access.state()['requests'][0]['id'])
        waiter.join(timeout=5)
        self.assertTrue(results and results[0]['ok'], results)
        self.assertIs(results[0]['mcp'], False)
        grant = next(iter(self.server_access.grants.values()))
        self.assertIs(grant.row['mcp'], False)
        self.assertFalse(self._is_routed_to_signed())
        # Watch adopts a newly seen chat id (could be a new chat after /new) -> MUST NOT route MCP or drop Test MCP.
        self.identity = ('codex', 100, 'start-1', 'thread-NEW-CHAT')
        self.server_access._check(grant)
        self.assertEqual(grant.identity, ('codex', 100, 'start-1', 'thread-NEW-CHAT'))
        self.assertIsNone(grant.mcp_identity)
        self.assertFalse(self._is_routed_to_signed())
        # Existing Test MCP socket stays alive.
        self.assertIn('result', _ws_call(test_sock, test_stream, 1, 'Browser.getVersion'))
        test_stream.close()
        test_sock.close()
        wait_for(lambda: len(self.proxy.clients) == 0)
        self.routed.end(grant.row['id'])

        # Strict grant at creation returns mcp:true; pending tick disconnects routed MCP, and returning to the
        # SAME strict identity recovers by closing Test MCP so MCP moves back to the signed tab (r2 b1).
        self.auto = True
        self.identity = ('agy', 100, 'start-1', 'thread-A')
        result = self._ask_signed_http(pane='%12', url='https://scrut.example')
        self.assertTrue(result['ok'])
        self.assertIs(result['mcp'], True)
        grant2 = next(iter(self.server_access.grants.values()))
        sock, stream = _ws_open(self, self.proxy.live_port, self._mcp_path())
        wait_for(lambda: any(c.transport for c in self.server_access.clients))
        # Pending chat id refused at connect AND watch closes routed socket on first non-strict tick.
        self.identity = ('agy', 100, 'start-1', None)
        self.server_access._check(grant2)
        opcode, close_data = _ws_read_frame(stream)
        self.assertEqual((opcode, struct.unpack('!H', close_data[:2])[0]), (8, 1000))
        wait_for(lambda: len(self.server_access.clients) == 0)
        # Reconnect while still pending lands on Test browser.
        sock_test, stream_test = _ws_open(self, self.proxy.live_port, self._mcp_path())
        wait_for(lambda: any(c.transport for c in self.proxy.clients))
        self.assertEqual(len(self.server_access.clients), 0)
        # Same strict chat id returns -> watch closes Test MCP socket so MCP moves back to the signed tab.
        self.identity = ('agy', 100, 'start-1', 'thread-A')
        self.server_access._check(grant2)
        opcode2, close_data2 = _ws_read_frame(stream_test)
        self.assertEqual((opcode2, struct.unpack('!H', close_data2[:2])[0]), (8, 1000))
        wait_for(lambda: len(self.proxy.clients) == 0)
        self.assertTrue(self._is_routed_to_signed())

    def test_watch_closes_routed_socket_on_first_non_strict_tick_with_zero_per_command_lookups(self):
        # Finding r2 a2.3: zero per-command identity lookups; watch closes routed sockets on the first non-strict tick.
        result = self._ask_signed_http(pane='%12', url='https://scrut.example')
        self.assertTrue(result['ok'])
        grant = next(iter(self.server_access.grants.values()))
        sock, stream = _ws_open(self, self.proxy.live_port, self._mcp_path())
        wait_for(lambda: any(c.transport for c in self.server_access.clients))
        lookups = []
        original_identity = self.server_access._identity
        self.server_access._identity = lambda pane: (lookups.append(pane), original_identity(pane))[1]
        for ident in range(1, 6):
            reply = _ws_call(sock, stream, ident, 'Target.getTargets')
            self.assertEqual([i['targetId'] for i in reply['result']['targetInfos']], [result['tab']])
        self.assertEqual(lookups, [])

        # First miss (chat changed to thread-B): routed socket closes at once while grant waits for miss 2.
        self.identity = ('agy', 100, 'start-1', 'thread-B')
        self.server_access._check(grant)
        opcode, close_data = _ws_read_frame(stream)
        self.assertEqual((opcode, struct.unpack('!H', close_data[:2])[0]), (8, 1000))
        wait_for(lambda: len(self.server_access.clients) == 0)
        self.assertIn(grant.row['id'], self.server_access.grants)
        # Reconnect after chat change lands on Test (never routed to thread-A's grant).
        self.assertFalse(self._is_routed_to_signed())
        # Second miss ends the grant as conversation_changed.
        self.server_access._check(grant)
        wait_for(lambda: grant.row['id'] not in self.server_access.grants)
        self.assertEqual(self.server_access.history.state()[-1]['reason'], 'conversation_changed')

    def test_new_chat_command_is_refused_before_any_watch_tick(self):
        # B1533 (1): /clear, then a command at once, while the cached identity still names the old chat.
        self.chat = 'thread-A'
        with patch.object(signed, 'CHAT_SECONDS', 60):
            result, sock, stream, client, session = self._open_routed_signed_session()
            grant = client.grant
            self.assertTrue(grant.direct)
            self.chat = 'thread-B'
            with patch.object(self.signed_browser.conn, 'forward') as forward:
                _ws_send_json(sock, {'id': 2, 'sessionId': session, 'method': 'Runtime.evaluate',
                                     'params': {'expression': '1'}})
                opcode, close_data = _ws_read_frame(stream)
            self.assertEqual((opcode, struct.unpack('!H', close_data[:2])[0]), (8, 1000))
            # The command never reaches the browser. The closed socket's own detach can, before or after the patch ends.
            self.assertLessEqual({call.args[0]['method'] for call in forward.call_args_list}, {'Target.detachFromTarget'})
            # The grant waits for the 3 s check, and a reconnect goes to Test although discovery still says thread-A.
            self.assertIn(grant.row['id'], self.server_access.grants)
            self.assertEqual(grant.misses, 0)
            wait_for(lambda: not self.server_access.clients)
            self.assertFalse(self._is_routed_to_signed())
            self.server_access._check(grant)
            self.server_access._check(grant)
            self.assertEqual(self.server_access.history.state()[-1]['reason'], 'conversation_changed')

    def test_chat_watch_closes_an_idle_routed_socket_of_a_new_chat(self):
        # No command arrives: page events must stop too. A later socket of the same grant gets a watch again.
        self.chat = 'thread-A'
        with patch.object(signed, 'CHAT_SECONDS', 0.02):
            _result, sock, stream, client, _session = self._open_routed_signed_session()
            grant = client.grant
            self.chat = None  # a missing id refuses as well
            opcode, close_data = _ws_read_frame(stream)
            self.assertEqual((opcode, struct.unpack('!H', close_data[:2])[0]), (8, 1000))
            wait_for(lambda: not self.server_access.clients and not grant.chat_watched)
            self.assertFalse(self._is_routed_to_signed())
            self.chat = 'thread-A'
            sock2, stream2 = _ws_open(self, self.proxy.live_port, self._mcp_path())
            wait_for(lambda: len(self.server_access.clients) == 1)
            self.assertTrue(grant.chat_watched)
            self.chat = 'thread-B'
            self.assertEqual(_ws_read_frame(stream2)[0], 8)

    def test_missing_discovery_id_keeps_the_socket_when_the_process_still_shows_the_chat(self):
        # B1533 (2): one discovery tick without an id moved a working agent Signed -> Test -> Signed.
        self.chat = 'thread-A'
        result, sock, stream, client, _session = self._open_routed_signed_session()
        self.identity = ('agy', 100, 'start-1', None)
        for _ in range(3):
            self.server_access._check(client.grant)
        targets = _ws_call(sock, stream, 5, 'Target.getTargets')
        self.assertEqual([i['targetId'] for i in targets['result']['targetInfos']], [result['tab']])
        self.assertTrue(client.grant.mcp_strict)

    def test_chrome_grant_refuses_a_new_chat_command_too(self):
        self.chat = 'thread-A'
        device = Mock(closed=False, ended=set(), close_reason=None)
        device.busy.return_value = False
        device.request.return_value = {'tab': 7, 'target': 'CHROME_T7', 'expires': (self.now[0] + 600) * 1000}
        self.mac_broker.connected = lambda: device
        self.mac_access.browser.conn.call = Mock(side_effect=lambda method, params=None, session=None, **kw: (
            {'targetInfo': {'targetId': 'CHROME_T7', 'type': 'page', 'url': 'https://chrome.example', 'title': 'Chrome'}}
            if method == 'Target.getTargetInfo' else {}))
        self.mac_access.browser.refresh = Mock()
        self.assertTrue(self._ask_signed_http(pane='%12', browser='chrome', url='https://chrome.example')['ok'])
        with patch.object(signed, 'CHAT_SECONDS', 60):
            sock, stream = _ws_open(self, self.proxy.live_port, self._mcp_path())
            _ws_call(sock, stream, 1, 'Target.getTargets')
            self.chat = 'thread-B'
            _ws_send_json(sock, {'id': 2, 'method': 'Target.getTargets'})
            self.assertEqual(_ws_read_frame(stream)[0], 8)

    def test_one_tick_without_an_id_returns_to_the_grant_once(self):
        # Without a direct id (Codex): Test while the id is unknown, then the grant again, and no second close.
        result = self._ask_signed_http(pane='%12', url='https://scrut.example')
        grant = next(iter(self.server_access.grants.values()))
        self.assertFalse(grant.direct)
        _ws_open(self, self.proxy.live_port, self._mcp_path())
        wait_for(lambda: len(self.server_access.clients) == 1)
        self.identity = ('agy', 100, 'start-1', None)
        self.server_access._check(grant)
        wait_for(lambda: not self.server_access.clients)
        _ws_open(self, self.proxy.live_port, self._mcp_path())
        wait_for(lambda: len(self.proxy.clients) == 1)
        self.identity = ('agy', 100, 'start-1', 'thread-A')
        self.server_access._check(grant)
        wait_for(lambda: not self.proxy.clients)
        sock, stream = _ws_open(self, self.proxy.live_port, self._mcp_path())
        wait_for(lambda: len(self.server_access.clients) == 1)
        self.server_access._check(grant)
        targets = _ws_call(sock, stream, 1, 'Target.getTargets')
        self.assertEqual([i['targetId'] for i in targets['result']['targetInfos']], [result['tab']])

    def test_reply_that_arrives_after_the_grant_ended_is_dropped(self):
        _result, sock, stream, client, session = self._open_routed_signed_session()
        stalled, wrapped = self._stall_signed_forward({'Runtime.evaluate'})
        with patch.object(self.signed_browser.conn, 'forward', side_effect=wrapped):
            _ws_send_json(sock, {'id': 2, 'sessionId': session, 'method': 'Runtime.evaluate',
                                 'params': {'expression': 'document.cookie'}})
            wait_for(lambda: len(stalled) == 1)
            with patch.object(client, 'result') as result, patch.object(client, 'error') as error:
                self.server_access.end(client.grant.row['id'])
                stalled[0][1]({'result': {'result': {'value': 'private'}}})
                result.assert_not_called()
                error.assert_not_called()
        self.assertEqual(_ws_read_frame(stream)[0], 8)  # the first frame after the end is the close

    def test_routed_socket_revoked_on_tab_closed_and_browser_stopped(self):
        # tab_closed revokes routed socket with 4000.
        result = self._ask_signed_http(pane='%12', url='https://scrut.example')
        self.assertTrue(result['ok'])
        sock, stream = _ws_open(self, self.proxy.live_port, self._mcp_path())
        wait_for(lambda: any(c.transport for c in self.server_access.clients))
        self.server_access.target_event('Target.targetDestroyed', {'targetId': result['tab']})
        assert_grant_close(self, stream, 'The tab was closed.')
        wait_for(lambda: not self.server_access.grants)

        # browser_stopped revokes routed socket with 4000.
        result2 = self._ask_signed_http(pane='%12', url='https://scrut.example')
        self.assertTrue(result2['ok'])
        sock2, stream2 = _ws_open(self, self.proxy.live_port, self._mcp_path())
        wait_for(lambda: any(c.transport for c in self.server_access.clients))
        self.server_access.browser_stopped()
        assert_grant_close(self, stream2, 'The browser stopped.')

    def test_in_flight_mcp_connect_race_and_grant_end_race(self):
        # Race 1 (b2): grant starts AFTER signed_route() returned None and BEFORE clients.add() -> recheck routes to signed.
        original_route = self.proxy.signed_route
        raced = [False]
        def racing_route(handler):
            if not raced[0]:
                raced[0] = True
                ask = self.routed.ask('Race grant', '%12', 15, 'https://scrut.example', browser='server', verified=True)
                self.assertTrue(ask['ok'])
                return None, None, '%12'  # Simulate signed_route having returned before the grant started.
            return original_route(handler)
        with patch.object(self.proxy, 'signed_route', side_effect=racing_route):
            sock, stream = _ws_open(self, self.proxy.live_port, self._mcp_path())
            wait_for(lambda: len(self.server_access.clients) == 1)
            self.assertEqual(len(self.proxy.clients), 0)
            stream.close()
            sock.close()
            wait_for(lambda: len(self.server_access.clients) == 0)

        # Race 2 (b4): grant ends AFTER signed_route() returned it and BEFORE _attach_signed_client -> falls back to Test.
        grant_id = self.server_access.state()['grants'][0]['id']
        def ending_route(handler):
            host, grant, pane = original_route(handler)
            if grant is not None:
                self.routed.end(grant_id)
            return host, grant, pane
        with patch.object(self.proxy, 'signed_route', side_effect=ending_route):
            sock2, stream2 = _ws_open(self, self.proxy.live_port, self._mcp_path())
            wait_for(lambda: len(self.proxy.clients) == 1)
            self.assertEqual(len(self.server_access.clients), 0)
            stream2.close()
            sock2.close()
            wait_for(lambda: len(self.proxy.clients) == 0)

    def test_real_caller_pane_locate_routes_own_pane_and_blocks_other_pane(self):
        # Exercise the real /proc + socket-inode caller_pane.locate path (not stubbed).
        result = self._ask_signed_http(pane='%12', url='https://scrut.example')
        self.assertTrue(result['ok'])
        pane_map = [f'%12 {os.getpid()}\n']
        self.proxy.pane_locator = lambda handler: caller_pane.locate(handler, pane_reader=lambda timeout: pane_map[0])

        self.assertTrue(self._is_routed_to_signed())
        pane_map[0] = f'%99 {os.getpid()}\n'
        self.assertFalse(self._is_routed_to_signed())
        pane_map[0] = ''
        self.assertFalse(self._is_routed_to_signed())

    def _open_routed_signed_session(self):
        result = self._ask_signed_http(pane='%12', url='https://scrut.example')
        self.assertTrue(result['ok'])
        sock, stream = _ws_open(self, self.proxy.live_port, self._mcp_path())
        wait_for(lambda: any(c.transport for c in self.server_access.clients))
        client = next(c for c in self.server_access.clients if c.transport)
        attached = _ws_call(sock, stream, 1, 'Target.attachToTarget', {'targetId': result['tab'], 'flatten': True})
        session = attached['result']['sessionId']
        return result, sock, stream, client, session

    def _stall_signed_forward(self, methods):
        stalled = []
        conn = self.signed_browser.conn
        original_forward = conn.forward

        def wrapped(message, reply):
            if message.get('method') in methods:
                with conn.lock:
                    conn.next_id += 1
                    ident = conn.next_id
                    with conn.pending_lock:
                        conn.waiting[ident] = reply
                        if message.get('sessionId') is not None:
                            conn.pending_sessions[ident] = message['sessionId']
                stalled.append((ident, reply))
                return ident
            return original_forward(message, reply)

        return stalled, wrapped

    def test_routed_signed_socket_times_out_stalled_command_and_closes_1011(self):
        # B1530 reaper applies to routed signed sockets: stalled command cancels conn.waiting and closes 1011.
        _result, sock, stream, client, session = self._open_routed_signed_session()
        client.command_timeout = 0.05
        stalled, wrapped = self._stall_signed_forward({'Runtime.evaluate'})
        with patch.object(self.signed_browser.conn, 'forward', side_effect=wrapped):
            reply = _ws_call(sock, stream, 2, 'Runtime.evaluate', {'expression': '1+1'}, session=session)
            opcode, close_data = _ws_read_frame(stream)
        self.assertEqual(reply.get('sessionId'), session)
        self.assertIn('timed out', reply['error']['message'].lower())
        self.assertIn('Runtime.evaluate', reply['error']['message'])
        self.assertEqual((opcode, struct.unpack('!H', close_data[:2])[0]), (8, 1011))
        self.assertEqual(len(stalled), 1)
        pipe_id = stalled[0][0]
        with self.signed_browser.conn.pending_lock:
            self.assertNotIn(pipe_id, self.signed_browser.conn.waiting)
            self.assertNotIn(pipe_id, self.signed_browser.conn.pending_sessions)

    def test_routed_signed_socket_pauses_timeout_during_js_dialog_and_rearms_on_close(self):
        # B1530 dialog pause on routed signed sockets: opening pauses timer, handleJavaScriptDialog passes, closing rearms.
        _result, sock, stream, client, session = self._open_routed_signed_session()
        client.command_timeout = 0.06
        stalled, wrapped = self._stall_signed_forward({'Runtime.evaluate'})
        with patch.object(self.signed_browser.conn, 'forward', side_effect=wrapped):
            client.event({'method': 'Page.javascriptDialogOpening', 'sessionId': session,
                          'params': {'type': 'alert', 'message': 'hi'}})
            _ws_send_json(sock, {'id': 10, 'sessionId': session, 'method': 'Runtime.evaluate',
                                 'params': {'expression': 'alert(1)'}})
            wait_for(lambda: len(stalled) == 1)
            time.sleep(0.12)  # Exceeds command_timeout while dialog is open -> must NOT time out.
            self.assertFalse(client.closed)
            # Reader thread is free to accept Page.handleJavaScriptDialog while Runtime.evaluate is pending.
            handled = _ws_call(sock, stream, 11, 'Page.handleJavaScriptDialog', {'accept': True}, session=session)
            self.assertIn('result', handled)
            # Closing the dialog re-arms the pending Runtime.evaluate timer -> now it expires with 1011.
            client.event({'method': 'Page.javascriptDialogClosed', 'sessionId': session,
                          'params': {'result': True}})
            deadline = time.monotonic() + 2.0
            got_err = None
            while time.monotonic() < deadline:
                opcode, payload = _ws_read_frame(stream)
                if opcode == 1:
                    msg = json.loads(payload.decode('utf-8'))
                    if msg.get('id') == 10:
                        got_err = msg
                elif opcode == 8:
                    self.assertEqual(struct.unpack('!H', payload[:2])[0], 1011)
                    break
        self.assertIsNotNone(got_err)
        self.assertIn('timed out', got_err['error']['message'].lower())

    def test_routed_signed_socket_await_promise_timeout_and_cleanup_cancel(self):
        # B1530 awaitPromise longer bound + cleanup cancels pending commands and stops reaper.
        _result, sock, stream, client, session = self._open_routed_signed_session()
        client.command_timeout = 0.05
        client.await_promise_timeout = 0.30
        stalled, wrapped = self._stall_signed_forward({'Runtime.evaluate'})
        with patch.object(self.signed_browser.conn, 'forward', side_effect=wrapped):
            _ws_send_json(sock, {'id': 20, 'sessionId': session, 'method': 'Runtime.evaluate',
                                 'params': {'expression': 'new Promise(() => {})', 'awaitPromise': True}})
            wait_for(lambda: len(stalled) == 1)
            time.sleep(0.10)  # Survives past command_timeout (0.05s) because awaitPromise=True.
            self.assertFalse(client.closed)
            reaper = client._reaper
            self.assertIsNotNone(reaper)
            # Disconnecting cancels pending pipe entry and stops the reaper thread cleanly.
            stream.close()
            sock.close()
            wait_for(lambda: len(self.server_access.clients) == 0)
        reaper.join(timeout=2)
        self.assertFalse(reaper.is_alive())
        with self.signed_browser.conn.pending_lock:
            self.assertNotIn(stalled[0][0], self.signed_browser.conn.waiting)


REAL_MCP_SWITCH_CLIENT = r'''
process.on('uncaughtException', error => {console.log(JSON.stringify({error:error.stack})); process.exit(1)});
const {chromium} = require('playwright-core');
(async () => {
  const endpoint = process.env.E2E_MCP_ENDPOINT;
  const pageUrl = process.env.E2E_PAGE_URL;

  // 1. Before grant: connects to Test browser (no signed cookie).
  const testConn = await chromium.connectOverCDP(endpoint, {noDefaults: true, timeout: 15000});
  const testPage = await testConn.contexts()[0].newPage();
  await testPage.goto(pageUrl);
  const before = await testPage.textContent('body');
  const testClosed = new Promise(resolve => testConn.on('disconnected', resolve));
  console.log(JSON.stringify({phase: 'before', text: before.trim()}));

  // Wait for parent to grant signed access -> server must disconnect Test MCP socket.
  await testClosed;
  console.log(JSON.stringify({phase: 'switched'}));

  // 2. Reconnect to the EXACT SAME PLAYWRIGHT_MCP_CDP_ENDPOINT -> now drives the granted Signed-in tab!
  const signedConn = await chromium.connectOverCDP(endpoint, {noDefaults: true, timeout: 15000});
  const pages = signedConn.contexts()[0].pages();
  if (pages.length !== 1) throw Error('Expected 1 granted page, got ' + pages.length);
  await pages[0].goto(pageUrl);
  const during = await pages[0].textContent('body');
  const signedClosed = new Promise(resolve => signedConn.on('disconnected', resolve));
  console.log(JSON.stringify({phase: 'during', pages: pages.length, text: during.trim()}));

  // Wait for parent to end grant -> server must disconnect Signed MCP socket.
  await signedClosed;
  console.log(JSON.stringify({phase: 'ended'}));

  // 3. Reconnect to the EXACT SAME endpoint -> back to Test browser (no signed cookie).
  const afterConn = await chromium.connectOverCDP(endpoint, {noDefaults: true, timeout: 15000});
  const afterPage = await afterConn.contexts()[0].newPage();
  await afterPage.goto(pageUrl);
  const after = await afterPage.textContent('body');
  await afterConn.close();
  console.log(JSON.stringify({phase: 'after', text: after.trim()}));
})().catch(error => {console.log(JSON.stringify({error:error.stack})); process.exit(1)});
'''


REAL_CLIENT = r'''
process.on('uncaughtException', error => {console.log(JSON.stringify({error:error.stack})); process.exit(1)});
const {chromium} = require('playwright-core');
(async () => {
  const connection = await chromium.connectOverCDP(process.env.E2E_CDP_URL, {timeout:15000});
  const pages = connection.contexts()[0].pages();
  if (pages.length !== 1) throw Error('Expected exactly one granted page: ' + pages.length);
  await pages[0].goto(process.env.E2E_PAGE_URL);
  const title = await pages[0].title();
  console.log(JSON.stringify({ready:true, pages:pages.length, title}));
  await new Promise(resolve => connection.on('disconnected', resolve));
  let refused = false;
  try { await chromium.connectOverCDP(process.env.E2E_CDP_URL, {timeout:3000}); }
  catch { refused = true; }
  console.log(JSON.stringify({disconnected:true, refused}));
})().catch(error => {console.log(JSON.stringify({error:error.stack})); process.exit(1)});
'''


@unittest.skipUnless(shutil.which('google-chrome') and shutil.which('node') and playwright_modules(),
                     'Google Chrome, node, and pnpm install --frozen-lockfile in ui/ are required')
class RealSignedAccessTests(Requests, unittest.TestCase):
    def test_allow_playwright_navigation_end_and_token_refusal(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        class Page(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_GET(self):
                data = b'<title>Signed grant test</title><h1>Only this tab</h1>'
                self.send_response(200)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        with tempfile.TemporaryDirectory(prefix='tether-signed-grant-real-') as folder:
            self.real = browser.Browser(signed=True, profile=Path(folder) / 'profile',
                                        chrome_finder=lambda: shutil.which('google-chrome'))
            self.access = signed.Access(self.real)
            self.waiters = []
            page_server = ThreadingHTTPServer(('127.0.0.1', 0), Page)
            page_thread = threading.Thread(target=page_server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
            page_thread.start()
            node = None
            try:
                self.real.new_tab('about:blank')  # Mak's unrelated saved tabs must remain invisible.
                grant, result = self.grant()
                print(json.dumps({'chrome_pid': self.real.pid}), flush=True)
                node = subprocess.Popen(['timeout', '45', 'node', '-e', REAL_CLIENT], stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True,
                                        env=dict(os.environ, NODE_PATH=playwright_modules(), E2E_CDP_URL=result['cdp'],
                                                 E2E_PAGE_URL=f'http://127.0.0.1:{page_server.server_port}/'))
                print(json.dumps({'node_timeout_pid': node.pid}), flush=True)
                lines = queue.Queue()
                def read():
                    for line in node.stdout:
                        lines.put(line)
                reader = threading.Thread(target=read, daemon=True)
                reader.start()
                first = lines.get(timeout=25)
                print(first, end='', flush=True)
                self.assertEqual(json.loads(first), {'ready': True, 'pages': 1, 'title': 'Signed grant test'})
                self.access.end(grant.row['id'])
                last = lines.get(timeout=10)
                print(last, end='', flush=True)
                self.assertEqual(json.loads(last), {'disconnected': True, 'refused': True})
                self.assertEqual(node.wait(timeout=5), 0)
                self.assertEqual(self.real.tab(grant.row['tab']).mode, 'saved')
            finally:
                if node:
                    if node.poll() is None:
                        os.killpg(node.pid, signal.SIGTERM)
                        node.wait(timeout=5)
                    reader.join(timeout=2)
                    node.stdout.close()
                self.access.stop()
                self.real.stop()
                if self.real.watcher:
                    self.real.watcher.join(timeout=2)
                for waiter in self.waiters:
                    waiter.join(timeout=2)
                page_server.shutdown()
                page_server.server_close()
                page_thread.join(timeout=2)

    def test_mcp_endpoint_switches_between_test_and_signed_with_real_chrome(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        class Page(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_GET(self):
                if self.path == '/login':
                    data = b'logged-in'
                    self.send_response(200)
                    self.send_header('Set-Cookie', 'session=mak-secret; Path=/')
                    self.send_header('Content-Length', str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                cookie = self.headers.get('Cookie', '')
                data = b'SIGNED-IN' if 'session=mak-secret' in cookie else b'ANONYMOUS'
                self.send_response(200)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        with tempfile.TemporaryDirectory(prefix='tether-signed-mcp-real-') as folder:
            test_browser = browser.Browser(chrome_finder=lambda: shutil.which('google-chrome'))
            self.real = browser.Browser(signed=True, profile=Path(folder) / 'profile',
                                        chrome_finder=lambda: shutil.which('google-chrome'))
            self.access = signed.Access(self.real, identity_finder=lambda pane: ('agy', 100, 's1', 't1'))
            routed = mac_browser.RoutedAccess(self.access, mac_browser.MacAccess(mac_browser.Broker()))
            proxy = browser_cdp.Proxy(test_browser, config_path=Path(folder) / 'agent-browser.json',
                                      env_runner=Mock(), caller_check=Mock(),
                                      pane_locator=lambda handler: (100, '%12'))
            proxy.signed_access = routed
            routed.set_on_grant_started(proxy.disconnect_mcp_pane)
            proxy.start()
            self.waiters = []
            page_server = ThreadingHTTPServer(('127.0.0.1', 0), Page)
            page_thread = threading.Thread(target=page_server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
            page_thread.start()
            node = None
            try:
                # Sign into the Signed-in browser profile on an unrelated saved tab (must stay hidden from the agent).
                base_url = f'http://127.0.0.1:{page_server.server_port}'
                self.real.new_tab(base_url + '/login')
                node = subprocess.Popen(
                    ['timeout', '45', 'node', '-e', REAL_MCP_SWITCH_CLIENT],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, start_new_session=True,
                    env=dict(os.environ, NODE_PATH=playwright_modules(),
                             E2E_MCP_ENDPOINT=proxy.cdp_endpoint,
                             E2E_PAGE_URL=base_url + '/'),
                )
                lines = queue.Queue()
                def read():
                    for line in node.stdout:
                        lines.put(line)
                reader = threading.Thread(target=read, daemon=True)
                reader.start()
                self.assertEqual(json.loads(lines.get(timeout=25)), {'phase': 'before', 'text': 'ANONYMOUS'})
                grant, _ = self.grant(pane='%12')
                self.assertEqual(json.loads(lines.get(timeout=10)), {'phase': 'switched'})
                self.assertEqual(json.loads(lines.get(timeout=20)), {'phase': 'during', 'pages': 1, 'text': 'SIGNED-IN'})
                self.access.end(grant.row['id'])
                self.assertEqual(json.loads(lines.get(timeout=10)), {'phase': 'ended'})
                self.assertEqual(json.loads(lines.get(timeout=20)), {'phase': 'after', 'text': 'ANONYMOUS'})
                self.assertEqual(node.wait(timeout=5), 0)
            finally:
                if node:
                    if node.poll() is None:
                        os.killpg(node.pid, signal.SIGTERM)
                        node.wait(timeout=5)
                    reader.join(timeout=2)
                    node.stdout.close()
                proxy.stop()
                test_browser.stop()
                self.real.stop()
                for inst in (test_browser, self.real):
                    if inst.watcher:
                        inst.watcher.join(timeout=2)
                for waiter in self.waiters:
                    waiter.join(timeout=2)
                page_server.shutdown()
                page_server.server_close()
                page_thread.join(timeout=2)

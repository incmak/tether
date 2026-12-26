"""Agent CDP contract tests. Terminal writes and browser transport use isolated fakes."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import base64
import contextlib
import io
import errno
import hashlib
import hmac
import json
import os
import secrets
import shutil
from email.message import Message
from http.client import HTTPConnection
from pathlib import Path
import socket
import struct
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import auto_resume
import browser
import auto_resume
import browser_api
import auto_resume
import browser_cdp as cdp
import caller_pane
import mac_browser
import signed_access
import terminal_input
import tmux_merge
from test_browser import FakeChrome, FakeHandler
from test_browser_container import FakeContainer
from test_tmux_isolation import private_tmux


class Chrome(FakeChrome):
    def __init__(self):
        self.context_number = self.browser_number = 0
        self.infos = {'T0': {'targetId': 'T0', 'type': 'page', 'url': 'about:blank'}}
        super().__init__()

    def answer(self, message):
        method, params = message['method'], message.get('params', {})
        if method == 'Browser.getVersion':
            return {'product': 'Chrome/147.0.1.2', 'userAgent': 'HeadlessChrome/147.0.1.2'}
        if method == 'Target.attachToBrowserTarget':
            self.browser_number += 1
            return {'sessionId': 'B%d' % self.browser_number}
        if method == 'Target.createBrowserContext':
            self.context_number += 1
            return {'browserContextId': 'C%d' % self.context_number}
        if method == 'Target.getBrowserContexts':
            return {'browserContextIds': ['C%d' % n for n in range(1, self.context_number + 1)]}
        if method == 'Target.createTarget':
            result = super().answer(message)
            info = {'targetId': result['targetId'], 'type': 'page', 'browserContextId': params.get('browserContextId'),
                    'url': params.get('url', 'about:blank'), 'title': ''}
            self.infos[info['targetId']] = info
            self.emit({'method': 'Target.targetCreated', 'params': {'targetInfo': info}})
            return result
        if method == 'Target.getTargets':
            return {'targetInfos': list(self.infos.values())}
        if method == 'Target.getTargetInfo':
            return {'targetInfo': self.infos.get(params.get('targetId'), {'targetId': 'browser', 'type': 'browser'})}
        if method == 'Page.getLayoutMetrics':
            return {'cssVisualViewport': {'clientWidth': 777, 'clientHeight': 555}}
        return super().answer(message)


class Capture:
    def __init__(self):
        self.messages, self.closes, self.close_reasons = [], [], []
        self.changed = threading.Condition()

    def message(self, message):
        with self.changed:
            self.messages.append(message)
            self.changed.notify_all()

    def close(self, code=1000, reason=''):
        self.closes.append(code)
        self.close_reasons.append(reason)

    def reply(self, ident):
        with self.changed:
            deadline = time.monotonic() + 3
            while True:
                for message in self.messages:
                    if message.get('id') == ident:
                        return message
                left = deadline - time.monotonic()
                if left <= 0:
                    raise AssertionError('No reply to %d: %r' % (ident, self.messages))
                self.changed.wait(left)


def masked(opcode, payload=b'', final=True):
    key = b'abcd'
    data = cdp.frame(opcode, payload)
    if not final:
        data = bytes([data[0] & 0x7f]) + data[1:]
    header_size = 2 if len(payload) < 126 else (4 if len(payload) < 65536 else 10)
    header = bytes([data[0], data[1] | 0x80]) + data[2:header_size]
    return header + key + bytes(value ^ key[index % 4] for index, value in enumerate(payload))


class FramingTests(unittest.TestCase):
    def test_close_reason_fits_utf8_control_frame(self):
        transport = object.__new__(cdp.Transport)
        transport.send = Mock()
        for reason in ('Access ended: The tab was closed.', 'Access ended: ' + '界' * 80):
            transport.close(4000, reason)
            opcode, payload = transport.send.call_args.args
            self.assertEqual(opcode, 8)
            self.assertEqual(struct.unpack('!H', payload[:2])[0], 4000)
            self.assertLessEqual(len(payload), 125)
            text = payload[2:].decode('utf-8')
            self.assertTrue(reason.startswith(text))
            self.assertGreaterEqual(len(payload), min(len(reason.encode()) + 2, 123))

    def read(self, data, limit=cdp.MAX_MESSAGE):
        controls = []
        messages = list(cdp.websocket_messages(io.BytesIO(data), lambda *args: controls.append(args), limit))
        return messages, controls

    def test_masked_text_fragments_ping_pong_close(self):
        data = (masked(1, b'{"x":', False) + masked(9, b'ping') + masked(10, b'pong')
                + masked(0, b'1}') + masked(8, struct.pack('!H', 1000)))
        messages, controls = self.read(data)
        self.assertEqual(messages, ['{"x":1}'])
        self.assertEqual(controls, [(10, b'ping'), (8, struct.pack('!H', 1000))])

    def test_extended_lengths_and_unlimited_server_frames(self):
        for size in (126, 65536, cdp.MAX_MESSAGE + 1):
            payload = b'a' * size
            output = cdp.frame(1, payload)
            self.assertEqual(output[-size:], payload)
            if size <= 65536:
                self.assertEqual(self.read(masked(1, payload) + masked(8))[0], [payload.decode()])

    def test_size_limit_checks_header_and_combined_fragments(self):
        for data in (masked(1, b'12345'), masked(1, b'123', False) + masked(0, b'45')):
            with self.assertRaises(cdp.WebSocketError) as error:
                self.read(data, limit=4)
            self.assertEqual(error.exception.code, 1009)
        # No payload allocation/read when a 32 MiB header exceeds the cap.
        with self.assertRaises(cdp.WebSocketError) as error:
            self.read(b'\x81\xff' + struct.pack('!Q', cdp.MAX_MESSAGE + 1))
        self.assertEqual(error.exception.code, 1009)

    def test_bad_mask_opcode_fragment_control_utf8_and_close(self):
        cases = [(cdp.frame(1, b'x'), 1002), (masked(0, b'x'), 1002),
                 (masked(1, b'x', False) + masked(1, b'y'), 1002), (masked(9, b'x', False), 1002),
                 (masked(8, b'x'), 1002), (masked(8, struct.pack('!H', 1005)), 1002),
                 (masked(1, b'\xff'), 1007), (masked(2, b'x'), 1003)]
        for data, code in cases:
            with self.subTest(code=code, data=data):
                with self.assertRaises(cdp.WebSocketError) as error:
                    self.read(data)
                self.assertEqual(error.exception.code, code)

    def test_reader_replies_and_sink_registration_do_not_wait_on_writer_lock(self):
        connection = object.__new__(browser.Connection)
        connection.lock = threading.Lock()
        connection.pending_lock = threading.Lock()
        callback, detached = Mock(), Mock()
        connection.waiting = {7: callback, 8: detached}
        connection.pending_sessions = {7: 'child', 8: 'child'}
        connection.sinks = {}
        connection.on_event = Mock()
        with connection.lock:
            connection._dispatch(b'{"id":7,"result":{}}')
            connection.register_sink('child', Mock())
            connection._dispatch(b'{"method":"Runtime.ready","sessionId":"child"}')
            connection._dispatch(b'{"method":"Target.detachedFromTarget","params":{"sessionId":"child"}}')
            connection.unregister_sink('child')
        callback.assert_called_once_with({'id': 7, 'result': {}})
        detached.assert_called_once_with({'id': 8, 'error': {'code': -32001, 'message': 'Session with given id not found.'}})


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.sock, self.peer = socket.socketpair()
        self.peer.settimeout(3)
        self.transport = cdp.Transport(self.sock)

    def tearDown(self):
        self.transport.abort()
        self.transport.writer.join(timeout=2)
        self.sock.close()
        self.peer.close()
        self.assertFalse(self.transport.writer.is_alive())

    def receive(self, expected):
        received = bytearray()
        while len(received) < len(expected):
            chunk = self.peer.recv(len(expected) - len(received))
            self.assertTrue(chunk)
            received.extend(chunk)
        self.assertEqual(received, expected)

    def test_small_frame_burst_stays_connected_and_preserves_order(self):
        payloads = [struct.pack('!I', index) + b'x' * 64 for index in range(5000)]
        for payload in payloads:
            self.transport.send(1, payload)
        self.assertFalse(self.transport.closed)
        self.receive(b''.join(cdp.frame(1, payload) for payload in payloads))
        self.assertFalse(self.transport.closed)

    def test_pending_bytes_over_limit_aborts(self):
        payload = b'x' * (self.sock.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF) + 1)
        size = len(cdp.frame(1, payload))
        with patch.object(cdp, 'MAX_QUEUED_BYTES', 2 * size):
            self.transport.send(1, payload)
            self.transport.send(1, payload)
            self.assertFalse(self.transport.closed)
            self.transport.send(1, payload)
            self.assertTrue(self.transport.closed)

    def test_pending_bytes_returns_to_zero_after_frames_drain(self):
        payload = b'x' * 65536
        for _ in range(3):
            self.transport.send(1, payload)
        self.receive(cdp.frame(1, payload) * 3)
        deadline = time.monotonic() + 2
        while self.transport.pending_bytes and time.monotonic() < deadline:
            time.sleep(.001)
        self.assertEqual(self.transport.pending_bytes, 0)
        self.assertFalse(self.transport.closed)

    def test_single_frame_over_limit_is_allowed_when_nothing_is_pending(self):
        payload = b'x' * 65536
        with patch.object(cdp, 'MAX_QUEUED_BYTES', 16):
            self.transport.send(1, payload)
            self.assertFalse(self.transport.closed)
            self.receive(cdp.frame(1, payload))

    def test_large_devanagari_reply_and_event_stay_connected(self):
        block = 'अ' * 1_000_000
        prefix = b'{"id": 1, "result": {"value": "'
        suffix = b'"}}'
        event = {'method': 'Runtime.consoleAPICalled', 'params': {}}
        self.transport.message({'id': 1, 'result': {'value': block * 12}})
        self.transport.message(event)
        self.assertFalse(self.transport.closed)
        encoded = block.encode()
        length = len(prefix) + 12 * len(encoded) + len(suffix)
        with self.peer.makefile('rb') as stream:
            self.assertEqual(stream.read(10), struct.pack('!BBQ', 0x81, 127, length))
            self.assertEqual(stream.read(len(prefix)), prefix)
            for _ in range(12):
                self.assertEqual(stream.read(len(encoded)), encoded)
            self.assertEqual(stream.read(len(suffix)), suffix)
            expected = cdp.frame(1, json.dumps(event).encode())
            self.assertEqual(stream.read(len(expected)), expected)

    def test_64_mib_reply_with_32_mib_of_queued_events_stays_connected(self):
        block = b'A' * (1024 * 1024)
        prefix = b'{"id": 1, "result": {"data": "'
        suffix = b'"}}'
        length = 64 * len(block) - 10
        self.transport.message({'id': 1, 'result': {'data': 'A' * (length - len(prefix) - len(suffix))}})
        event_prefix = b'{"method": "Runtime.consoleAPICalled", "params": {"value": "'
        event_length = len(block) - 10 - len(event_prefix) - len(suffix)
        event = {'method': 'Runtime.consoleAPICalled', 'params': {'value': 'A' * event_length}}
        for _ in range(32):
            self.transport.message(event)
        self.assertFalse(self.transport.closed)
        with self.peer.makefile('rb') as stream:
            self.assertEqual(stream.read(10), struct.pack('!BBQ', 0x81, 127, length))
            self.assertEqual(stream.read(len(prefix)), prefix)
            for _ in range(63):
                self.assertEqual(stream.read(len(block)), block)
            remaining = length - 63 * len(block) - len(prefix) - len(suffix)
            self.assertEqual(stream.read(remaining), block[:remaining])
            self.assertEqual(stream.read(len(suffix)), suffix)
            expected = cdp.frame(1, event_prefix + block[:event_length] + suffix)
            for _ in range(32):
                self.assertEqual(stream.read(len(expected)), expected)

    def test_message_with_lone_surrogate_is_valid_json_text(self):
        reply = {'id': 1, 'result': {'value': 'अ\ud800'}}
        self.transport.message(reply)
        with self.peer.makefile('rb') as stream:
            opcode, size = stream.read(2)
            self.assertEqual(opcode, 0x81)
            payload = stream.read(size).decode('utf-8')
        self.assertIn(r'\ud800', payload)
        self.assertEqual(json.loads(payload), reply)


class ConfigTests(unittest.TestCase):
    def test_read_without_write_leaves_the_file_modes(self):
        # B1392 r2: a server reads the config before it holds the owner lock; it must not even chmod the file then.
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'config/agent-browser.json'
            saved = cdp.load_config(path)
            path.parent.chmod(0o750)
            path.chmod(0o640)
            self.assertEqual(cdp.load_config(path, write=False), saved)
            self.assertEqual((path.parent.stat().st_mode & 0o777, path.stat().st_mode & 0o777), (0o750, 0o640))
            self.assertEqual(cdp.load_config(path), saved)
            self.assertEqual((path.parent.stat().st_mode & 0o777, path.stat().st_mode & 0o777), (0o700, 0o600))

    def test_new_config_port_is_in_range(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'config/agent-browser.json'
            config = cdp.load_config(path)
            self.assertTrue(29000 <= config['port'] <= 29999)
            self.assertEqual(json.loads(path.read_text()), config)

    def test_saved_port_migrates_and_preserves_token_and_enabled(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'config/agent-browser.json'
            for port in (47281, 28999, 30000):
                for enabled in (True, False):
                    with self.subTest(port=port, enabled=enabled):
                        saved = {'enabled': enabled, 'port': port, 'token': 'a' * 43}
                        cdp.save_config(path, saved)
                        config = cdp.load_config(path)
                        self.assertTrue(29000 <= config['port'] <= 29999)
                        self.assertEqual(config, dict(saved, port=config['port']))
                        self.assertEqual(json.loads(path.read_text()), config)

    def test_saved_in_range_port_is_preserved(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'config/agent-browser.json'
            for port in (29000, 29999):
                with self.subTest(port=port):
                    saved = {'enabled': True, 'port': port, 'token': 'a' * 43}
                    cdp.save_config(path, saved)
                    with patch.object(cdp.secrets, 'randbelow') as random_port:
                        self.assertEqual(cdp.load_config(path), saved)
                    random_port.assert_not_called()


class ProxyTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.fake = Chrome()
        self.browser = browser.Browser(launcher=self.fake.launcher, chrome_finder=lambda: '/fake/chrome')
        self.env, self.notify = Mock(), Mock()
        self.proxy = cdp.Proxy(self.browser, Path(self.folder.name) / 'config/agent-browser.json',
                               notifier=self.notify, env_runner=self.env)
        self.client = self.connect('%12')
        self.ident = 0

    def test_default_caller_check_is_the_pane_verifier(self):
        # Production builds the proxy without caller_check; the browser ask gate depends on this default (B678).
        self.assertIs(self.proxy.caller_check, caller_pane.verify)

    def tearDown(self):
        for client in list(self.proxy.clients):
            client.cleanup()
        self.fake.close()
        # Synchronize with the shared reader before temporary files vanish.
        self.browser.conn.reader.join(timeout=2) if self.browser.conn else None
        self.folder.cleanup()

    def connect(self, pane):
        client = cdp.AgentClient(self.proxy, Capture(), pane)
        self.proxy.clients.add(client)
        client.open()
        return client

    def request(self, method, params=None, session=None, client=None):
        self.ident += 1
        client = client or self.client
        message = {'id': self.ident, 'method': method, 'params': params or {}}
        if session:
            message['sessionId'] = session
        client.handle(message)
        return client.transport.reply(self.ident)

    def test_global_ids_and_root_child_remapping(self):
        second = self.connect(None)
        self.client.handle({'id': 900, 'method': 'Browser.getVersion'})
        second.handle({'id': 900, 'method': 'Browser.getVersion'})
        self.assertEqual(self.client.transport.reply(900)['id'], 900)
        self.assertEqual(second.transport.reply(900)['id'], 900)
        commands = self.fake.sent('Browser.getVersion')[-2:]
        self.assertNotEqual(commands[0]['id'], commands[1]['id'])
        self.assertEqual({cmd['sessionId'] for cmd in commands}, {self.client.root, second.root})
        self.assertNotIn('sessionId', self.client.transport.reply(900))
        self.client.sessions['child'] = 'owned'
        self.browser.conn.register_sink('child', self.client.event)
        reply = self.request('Runtime.evaluate', {'expression': '1'}, 'child')
        self.assertEqual(reply['sessionId'], 'child')
        self.assertIn('error', self.request('Runtime.evaluate', session='foreign'))

    def test_targets_contexts_default_rewrite_and_user_startup_hidden(self):
        result = self.request('Target.createTarget', {'url': 'about:blank'})['result']
        target = result['targetId']
        self.assertEqual(self.fake.sent('Target.createTarget')[-1]['params']['browserContextId'], self.client.default)
        targets = self.request('Target.getTargets')['result']['targetInfos']
        self.assertEqual([info['targetId'] for info in targets], [target])
        self.assertEqual(self.request('Target.getBrowserContexts')['result'], {'browserContextIds': []})
        context = self.request('Target.createBrowserContext')['result']['browserContextId']
        self.assertEqual(self.request('Target.getBrowserContexts')['result'], {'browserContextIds': [context]})
        for method in cdp.SCOPED:
            self.assertNotIn('error', self.request(method))
            self.assertEqual(self.fake.sent(method)[-1]['params']['browserContextId'], self.client.default)
            self.assertIn('error', self.request(method, {'browserContextId': 'foreign'}))
        for method in cdp.TARGET_COMMANDS:
            self.assertIn('error', self.request(method, {'targetId': 'T0'}))
        self.assertEqual(self.request('Target.getTargetInfo')['result']['targetInfo']['type'], 'browser')
        self.assertIn('error', self.request('Target.disposeBrowserContext', {'browserContextId': 'foreign'}))

    def test_foreground_replies_and_popups_report_cover_without_blocking_the_reader(self):
        front = self.browser.front
        adopt = self.browser.adopt_agent
        adopted = threading.Event()

        def signal_adopt(info, client):
            adopt(info, client)
            adopted.set()

        with (patch.object(self.browser, 'container', FakeContainer(self.fake)),
              patch.object(self.browser, 'adopt_agent', side_effect=signal_adopt)):
            # Both the CDP reply and foreground hook must return before the adoption worker can take Browser.lock.
            with self.browser.lock:
                version = self.browser.popup_version
                first = self.request('Target.createTarget')['result']['targetId']
                self.assertIsNone(self.browser.state()['cover'])
            self.assertTrue(adopted.wait(2))
            self.assertEqual(self.browser.state()['cover'], first)
            self.assertGreater(self.browser.popup_version, version)

            adopted.clear()
            second = self.request('Target.createTarget', {'background': True})['result']['targetId']
            self.assertTrue(adopted.wait(2))
            self.assertEqual(self.browser.state()['cover'], first)

            session = self.request('Target.attachToTarget', {'targetId': first, 'flatten': True})['result']['sessionId']
            with self.browser.lock:
                self.assertIn('result', self.request('Target.activateTarget', {'targetId': second}))
            self.assertEqual(self.browser.state()['cover'], second)
            self.assertIn('result', self.request('Page.bringToFront', session=session))
            self.assertEqual(self.browser.state()['cover'], first)

            def reject(message):
                self.fake.emit({'id': message['id'], 'error': {'code': -32000, 'message': 'Refused'}})

            with patch.object(self.fake, 'reply', side_effect=reject):
                self.assertIn('error', self.request('Target.activateTarget', {'targetId': second}))
                self.assertIn('error', self.request('Target.createTarget'))
            self.assertEqual(self.browser.state()['cover'], first)

            adopted.clear()
            popup = {'targetId': 'popup', 'type': 'page', 'openerId': first, 'browserContextId': self.client.default}
            self.fake.emit({'method': 'Target.targetCreated', 'params': {'targetInfo': popup}})
            self.assertTrue(adopted.wait(2))
            state = self.browser.state()
            self.assertEqual((state['front'], state['cover']), (front, 'popup'))
        self.assertIn('error', self.request('Target.createTarget', {'browserContextId': 'foreign'}))

    def test_foreign_attachment_is_resumed_detached_and_not_forwarded(self):
        before = len(self.client.transport.messages)
        event = {'method': 'Target.attachedToTarget', 'sessionId': self.client.root,
                 'params': {'sessionId': 'foreign-child', 'waitingForDebugger': True,
                            'targetInfo': {'targetId': 'T0', 'browserContextId': 'foreign'}}}
        self.browser.conn._dispatch(json.dumps(event).encode())
        deadline = time.monotonic() + 2
        while not self.fake.sent('Target.detachFromTarget') and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(len(self.client.transport.messages), before)
        detach = self.fake.sent('Target.detachFromTarget')[-1]
        self.assertEqual(detach['params'], {'sessionId': 'foreign-child'})
        self.assertEqual(detach['sessionId'], self.client.root)
        self.assertTrue(self.fake.sent('Runtime.runIfWaitingForDebugger'))
        self.assertNotIn('foreign-child', self.client.sessions)

    def test_owned_nested_sessions_events_and_foreign_lifecycle_filter(self):
        info = {'targetId': 'owned', 'browserContextId': self.client.default, 'type': 'worker'}
        self.client.event({'method': 'Target.attachedToTarget', 'sessionId': self.client.root,
                           'params': {'sessionId': 'child', 'targetInfo': info}})
        self.assertNotIn('sessionId', self.client.transport.messages[-1])
        info2 = dict(info, targetId='worker2')
        self.browser.conn._dispatch(json.dumps({'method': 'Target.attachedToTarget', 'sessionId': 'child',
                                              'params': {'sessionId': 'nested', 'targetInfo': info2}}).encode())
        self.assertEqual(self.client.transport.messages[-1]['sessionId'], 'child')
        self.assertIn('nested', self.client.sessions)
        before = len(self.client.transport.messages)
        for method, params in [('Target.targetCreated', {'targetInfo': {'targetId': 'foreign', 'browserContextId': 'foreign'}}),
                               ('Target.targetInfoChanged', {'targetInfo': {'targetId': 'foreign', 'browserContextId': 'foreign'}}),
                               ('Target.targetDestroyed', {'targetId': 'T0'}),
                               ('Target.detachedFromTarget', {'sessionId': 'foreign'})]:
            self.client.event({'method': method, 'params': params, 'sessionId': self.client.root})
        self.assertEqual(len(self.client.transport.messages), before)
        self.client.event({'method': 'Target.detachedFromTarget', 'sessionId': self.client.root,
                           'params': {'sessionId': 'child'}})
        self.assertNotIn('child', self.browser.conn.sinks)

    def test_tab_limit_and_popup_closure(self):
        for _ in range(3):
            self.assertNotIn('error', self.request('Target.createTarget'))
        count = len(self.fake.sent('Target.createTarget'))
        self.assertEqual(self.request('Target.createTarget')['error']['message'], cdp.TAB_ERROR)
        self.assertEqual(len(self.fake.sent('Target.createTarget')), count)
        popup = {'targetId': 'popup', 'type': 'page', 'browserContextId': self.client.default, 'openerId': 'T2'}
        self.client.target_event('Target.targetCreated', {'targetInfo': popup})
        deadline = time.monotonic() + 2
        while not self.fake.sent('Target.closeTarget') and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(self.fake.sent('Target.closeTarget')[-1]['params'], {'targetId': 'popup'})
        self.assertNotIn('popup', self.client.targets)
        target = next(iter(self.client.targets))
        self.client.target_event('Target.targetDestroyed', {'targetId': target})
        self.assertNotIn('error', self.request('Target.createTarget'))

    def test_close_crash_swallowed_and_unknown_logged_once(self):
        for method in cdp.SWALLOWED:
            self.assertEqual(self.request(method)['result'], {})
            self.assertFalse(self.fake.sent(method))
        with self.assertLogs(cdp.LOG, level='WARNING') as logs:
            for _ in range(2):
                reply = self.request('Browser.executeBrowserCommand')
                self.assertEqual(reply['error'], {'code': -32601, 'message': 'Not allowed through Tether.'})
        self.assertEqual(len(logs.output), 1)
        self.assertIn('error', self.request('Target.attachToBrowserTarget'))

    def test_cleanup_disposes_all_contexts_and_detaches_root(self):
        context = self.request('Target.createBrowserContext')['result']['browserContextId']
        self.client.cleanup()
        disposed = {cmd['params']['browserContextId'] for cmd in self.fake.sent('Target.disposeBrowserContext')}
        self.assertEqual(disposed, {self.client.default, context})
        self.assertEqual(self.fake.sent('Target.detachFromTarget')[-1]['params'], {'sessionId': self.client.root})
        self.assertFalse(self.proxy.busy())
        self.assertNotIn(self.client.root, self.browser.conn.sinks)

    def test_browser_stop_closes_clients_with_1011_and_idle_watcher_sees_busy(self):
        self.proxy.browser_stopped()
        self.assertEqual(self.client.transport.closes, [1011])
        self.assertEqual(self.client.transport.close_reasons, ['The browser stopped.'])
        self.assertTrue(self.proxy.busy())
        self.browser.used = -browser.IDLE_SECONDS * 2
        with patch.object(self.browser.idle_stop, 'wait', side_effect=[False, RuntimeError('end watch')]), \
             patch.object(self.browser, 'stop') as stop:
            with self.assertRaisesRegex(RuntimeError, 'end watch'):
                self.browser._watch(self.browser.idle_stop)
            stop.assert_not_called()
        self.assertGreater(self.browser.used, 0)

    def test_stalled_forwarded_command_times_out_once_and_clears_conn_waiting(self):
        target = self.request('Target.createTarget')['result']['targetId']
        session = self.request('Target.attachToTarget', {'targetId': target, 'flatten': True})['result']['sessionId']
        self.client.command_timeout = 0.05
        stalled = []
        original_forward = self.browser.conn.forward

        def stall_eval(message, reply):
            if message.get('method') == 'Runtime.evaluate':
                # Register in conn.waiting like a real unanswered pipe command, without sending to FakeChrome.
                with self.browser.conn.lock:
                    self.browser.conn.next_id += 1
                    ident = self.browser.conn.next_id
                    with self.browser.conn.pending_lock:
                        self.browser.conn.waiting[ident] = reply
                        self.browser.conn.pending_sessions[ident] = message.get('sessionId')
                stalled.append((ident, reply))
                return ident
            return original_forward(message, reply)

        with patch.object(self.browser.conn, 'forward', side_effect=stall_eval):
            reply = self.request('Runtime.evaluate', {'expression': '1+1'}, session=session)
        self.assertEqual(reply['sessionId'], session)
        self.assertIn('timed out', reply['error']['message'].lower())
        self.assertIn('Runtime.evaluate', reply['error']['message'])
        self.assertEqual(len(stalled), 1)
        pipe_id, _ = stalled[0]
        with self.browser.conn.pending_lock:
            self.assertNotIn(pipe_id, self.browser.conn.waiting)
            self.assertNotIn(pipe_id, self.browser.conn.pending_sessions)
        # A late Chromium reply for the cancelled pipe id must not send a second reply to the client.
        before = len(self.client.transport.messages)
        self.browser.conn._dispatch(json.dumps({'id': pipe_id, 'result': {'value': 2}}).encode())
        self.assertEqual(len(self.client.transport.messages), before)
        # Transport is also closed with 1011 so Playwright aborts waits that swallow single CDP errors and reconnects.
        self.assertEqual(self.client.transport.closes, [1011])
        self.assertIn('Runtime.evaluate', self.client.transport.close_reasons[0])

    def _stall_forward(self, methods):
        stalled = []
        original_forward = self.browser.conn.forward

        def wrapped(message, reply):
            if message.get('method') in methods:
                with self.browser.conn.lock:
                    self.browser.conn.next_id += 1
                    ident = self.browser.conn.next_id
                    with self.browser.conn.pending_lock:
                        self.browser.conn.waiting[ident] = reply
                        self.browser.conn.pending_sessions[ident] = message.get('sessionId')
                stalled.append((ident, message))
                return ident
            return original_forward(message, reply)

        return stalled, wrapped

    def test_open_js_dialog_pauses_session_deadlines_and_rearms_on_close(self):
        target = self.request('Target.createTarget')['result']['targetId']
        session = self.request('Target.attachToTarget', {'targetId': target, 'flatten': True})['result']['sessionId']
        self.client.command_timeout = 0.06
        stalled, wrapped = self._stall_forward({'Input.dispatchMouseEvent', 'Runtime.evaluate', 'Page.captureScreenshot'})

        with patch.object(self.browser.conn, 'forward', side_effect=wrapped):
            self.client.handle({'id': 501, 'sessionId': session, 'method': 'Input.dispatchMouseEvent',
                                'params': {'type': 'mouseReleased', 'x': 10, 'y': 10}})
            self.client.event({'method': 'Page.javascriptDialogOpening', 'sessionId': session,
                               'params': {'type': 'alert', 'message': 'hi'}})
            self.client.handle({'id': 502, 'sessionId': session, 'method': 'Runtime.evaluate',
                                'params': {'expression': '1+1'}})
            # Wait well past command_timeout while the dialog is open: neither command times out and socket stays up.
            time.sleep(0.16)
            self.assertEqual(self.client.transport.closes, [])
            replies = {m.get('id'): m for m in self.client.transport.messages if m.get('id') in (501, 502)}
            self.assertEqual(replies, {})

            # Close the dialog and deliver Chromium's replies for both queued commands.
            self.client.event({'method': 'Page.javascriptDialogClosed', 'sessionId': session,
                               'params': {'result': True, 'userInput': ''}})
            self.browser.conn._dispatch(json.dumps({'id': stalled[0][0], 'result': {}}).encode())
            self.browser.conn._dispatch(json.dumps({'id': stalled[1][0], 'result': {'result': {'value': 2}}}).encode())
            replies = {m.get('id'): m for m in self.client.transport.messages if m.get('id') in (501, 502)}
            self.assertEqual(replies[501]['result'], {})
            self.assertEqual(replies[502]['result'], {'result': {'value': 2}})
            self.assertEqual(self.client.transport.closes, [])

            # Once the dialog is closed, a genuinely stalled command on the same session still times out.
            reply = self.request('Page.captureScreenshot', {}, session=session)
        self.assertIn('timed out', reply['error']['message'].lower())
        self.assertEqual(self.client.transport.closes, [1011])

    def test_handle_js_dialog_itself_still_times_out_while_dialog_is_open(self):
        target = self.request('Target.createTarget')['result']['targetId']
        session = self.request('Target.attachToTarget', {'targetId': target, 'flatten': True})['result']['sessionId']
        self.client.command_timeout = 0.05
        self.client.event({'method': 'Page.javascriptDialogOpening', 'sessionId': session,
                           'params': {'type': 'alert', 'message': 'stuck'}})
        _, wrapped = self._stall_forward({'Page.handleJavaScriptDialog'})
        with patch.object(self.browser.conn, 'forward', side_effect=wrapped):
            reply = self.request('Page.handleJavaScriptDialog', {'accept': True}, session=session)
        self.assertIn('Page.handleJavaScriptDialog', reply['error']['message'])
        self.assertEqual(self.client.transport.closes, [1011])

    def test_await_promise_uses_longer_timeout_and_still_bounds_stalls(self):
        target = self.request('Target.createTarget')['result']['targetId']
        session = self.request('Target.attachToTarget', {'targetId': target, 'flatten': True})['result']['sessionId']
        self.client.command_timeout = 0.05
        self.client.await_promise_timeout = 0.25
        stalled, wrapped = self._stall_forward({'Runtime.callFunctionOn', 'Runtime.evaluate'})
        with patch.object(self.browser.conn, 'forward', side_effect=wrapped):
            self.client.handle({'id': 601, 'sessionId': session, 'method': 'Runtime.callFunctionOn',
                                'params': {'functionDeclaration': 'async () => 42', 'awaitPromise': True}})
            self.client.handle({'id': 602, 'sessionId': session, 'method': 'Runtime.evaluate',
                                'params': {'expression': 'new Promise(() => {})', 'awaitPromise': True}})
            # Survives past command_timeout (0.05s) without dropping the socket.
            time.sleep(0.11)
            self.assertEqual(self.client.transport.closes, [])
            # First promise resolves before await_promise_timeout and returns cleanly.
            self.browser.conn._dispatch(json.dumps({'id': stalled[0][0], 'result': {'result': {'value': 42}}}).encode())
            r601 = next(m for m in self.client.transport.messages if m.get('id') == 601)
            self.assertEqual(r601['result'], {'result': {'value': 42}})
            self.assertEqual(self.client.transport.closes, [])
            # Second never-resolving promise still hits await_promise_timeout (0.25s).
            deadline = time.monotonic() + 1.0
            while not self.client.transport.closes and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertEqual(self.client.transport.closes, [1011])
        r602 = next(m for m in self.client.transport.messages if m.get('id') == 602)
        self.assertIn('Runtime.evaluate', r602['error']['message'])

    def test_target_detach_clears_dialog_pause_so_pending_commands_still_time_out(self):
        target = self.request('Target.createTarget')['result']['targetId']
        session = self.request('Target.attachToTarget', {'targetId': target, 'flatten': True})['result']['sessionId']
        self.client.command_timeout = 0.05
        _, wrapped = self._stall_forward({'Runtime.evaluate'})
        with patch.object(self.browser.conn, 'forward', side_effect=wrapped):
            self.client.event({'method': 'Page.javascriptDialogOpening', 'sessionId': session,
                               'params': {'type': 'alert', 'message': 'hi'}})
            self.client.handle({'id': 701, 'sessionId': session, 'method': 'Runtime.evaluate',
                                'params': {'expression': '1+1'}})
            time.sleep(0.09)
            self.assertEqual(self.client.transport.closes, [])
            self.client.event({'method': 'Target.detachedFromTarget', 'sessionId': self.client.root,
                               'params': {'sessionId': session}})
            deadline = time.monotonic() + 1.0
            while not self.client.transport.closes and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertEqual(self.client.transport.closes, [1011])

    def _page(self):
        target = self.request('Target.createTarget')['result']['targetId']
        return self.request('Target.attachToTarget', {'targetId': target, 'flatten': True})['result']['sessionId']

    def _child(self, parent, session, kind='iframe'):
        self.client.event({'method': 'Target.attachedToTarget', 'sessionId': parent, 'params': {
            'sessionId': session, 'waitingForDebugger': False,
            'targetInfo': {'targetId': 'T-' + session, 'type': kind, 'browserContextId': self.client.default}}})

    def _closes_within(self, seconds):
        deadline = time.monotonic() + seconds
        while not self.client.transport.closes and time.monotonic() < deadline:
            time.sleep(0.01)
        return self.client.transport.closes

    def test_a_dialog_reported_on_the_page_pauses_the_iframe_that_opened_it(self):
        # Captured from Chromium 147 (B1532): a cross-site iframe's alert() is reported on the page's session, and the
        # commands that stall are the iframe's.
        page, other = self._page(), self._page()
        self._child(page, 'S-frame')
        self._child('S-frame', 'S-nested')
        self.client.command_timeout = 0.06
        _, wrapped = self._stall_forward({'Runtime.releaseObject', 'DOM.getDocument'})
        with patch.object(self.browser.conn, 'forward', side_effect=wrapped):
            self.client.handle({'id': 801, 'sessionId': 'S-frame', 'method': 'Runtime.releaseObject', 'params': {}})
            self.client.event({'method': 'Page.javascriptDialogOpening', 'sessionId': page,
                               'params': {'type': 'alert', 'message': 'hi'}})
            self.client.handle({'id': 802, 'sessionId': 'S-nested', 'method': 'DOM.getDocument', 'params': {}})
            time.sleep(0.16)
            self.assertEqual(self.client.transport.closes, [])
            self.client.event({'method': 'Page.javascriptDialogClosed', 'sessionId': page, 'params': {'result': True}})
            # The full time starts again at the close, so nothing expires at once.
            self.assertEqual(self.client.transport.closes, [])
            self.assertEqual(self._closes_within(1), [1011])
        self.assertNotEqual(other, page)

    def test_a_dialog_does_not_pause_another_page(self):
        page, other = self._page(), self._page()
        self._child(page, 'S-frame')
        self.client.command_timeout = 0.05
        _, wrapped = self._stall_forward({'DOM.getDocument'})
        with patch.object(self.browser.conn, 'forward', side_effect=wrapped):
            self.client.event({'method': 'Page.javascriptDialogOpening', 'sessionId': page,
                               'params': {'type': 'alert', 'message': 'hi'}})
            self.client.handle({'id': 811, 'sessionId': other, 'method': 'DOM.getDocument', 'params': {}})
            self.assertEqual(self._closes_within(1), [1011])

    def test_a_detached_iframe_or_page_ends_the_pause_with_a_full_deadline(self):
        for gone in ('frame', 'page'):
            with self.subTest(gone):
                client = self.client = self.connect('%12')
                page = self._page()
                self._child(page, 'S-' + gone)
                client.command_timeout = 0.08
                _, wrapped = self._stall_forward({'DOM.getDocument'})
                with patch.object(self.browser.conn, 'forward', side_effect=wrapped):
                    client.event({'method': 'Page.javascriptDialogOpening', 'sessionId': page,
                                  'params': {'type': 'alert', 'message': 'hi'}})
                    client.handle({'id': 821, 'sessionId': 'S-' + gone, 'method': 'DOM.getDocument', 'params': {}})
                    time.sleep(0.14)
                    parent, child = (page, 'S-frame') if gone == 'frame' else (client.root, page)
                    client.event({'method': 'Target.detachedFromTarget', 'sessionId': parent, 'params': {'sessionId': child}})
                    time.sleep(0.02)
                    self.assertEqual(client.transport.closes, [])
                    self.assertEqual(self._closes_within(1), [1011])
                client.cleanup()

    def test_a_page_that_never_answers_keeps_the_connection(self):
        page = self._page()
        self.client.command_timeout = 0.05
        _, wrapped = self._stall_forward({'Page.navigate'})
        with patch.object(self.browser.conn, 'forward', side_effect=wrapped):
            reply = self.request('Page.navigate', {'url': 'http://127.0.0.1:9/'}, session=page)
        self.assertIn('timed out', reply['error']['message'])
        self.assertIn('The page did not answer', reply['error']['message'])
        self.assertEqual(self.client.transport.closes, [])
        self.assertIn('result', self.request('Target.getTargets'))

    def test_commands_that_expire_together_close_once(self):
        page = self._page()
        self.client.command_timeout = 0.05
        _, wrapped = self._stall_forward({'DOM.getDocument'})
        with patch.object(self.browser.conn, 'forward', side_effect=wrapped):
            for ident in (831, 832, 833):
                self.client.handle({'id': ident, 'sessionId': page, 'method': 'DOM.getDocument', 'params': {}})
            self.assertEqual(self._closes_within(1), [1011])
            time.sleep(0.05)
        self.assertEqual(self.client.transport.closes, [1011])
        self.assertEqual({m['id'] for m in self.client.transport.messages if 'error' in m}, {831, 832, 833})

    def test_cleanup_cancels_pending_forwarded_commands_and_stops_reaper(self):
        self.client.command_timeout = 5.0
        stalled_ids = []
        original_forward = self.browser.conn.forward

        def stall_version(message, reply):
            if message.get('method') == 'Browser.getVersion':
                with self.browser.conn.lock:
                    self.browser.conn.next_id += 1
                    ident = self.browser.conn.next_id
                    with self.browser.conn.pending_lock:
                        self.browser.conn.waiting[ident] = reply
                stalled_ids.append(ident)
                return ident
            return original_forward(message, reply)

        with patch.object(self.browser.conn, 'forward', side_effect=stall_version):
            self.client.handle({'id': 999, 'method': 'Browser.getVersion'})
        self.assertEqual(len(stalled_ids), 1)
        reaper = self.client._reaper
        self.assertIsNotNone(reaper)
        self.client.cleanup()
        reaper.join(timeout=2)
        self.assertFalse(reaper.is_alive())
        with self.browser.conn.pending_lock:
            self.assertNotIn(stalled_ids[0], self.browser.conn.waiting)

    def test_browser_stopped_marks_pre_transport_client_aborted(self):
        pre = cdp.AgentClient(self.proxy, None, '%99')
        with self.proxy.lock:
            self.proxy.clients.add(pre)
        self.addCleanup(pre.cleanup)
        self.proxy.browser_stopped()
        self.assertTrue(pre._aborted)

    def test_panel_adoption_size_no_emulation_and_panel_close_keeps_context(self):
        target = self.request('Target.createTarget')['result']['targetId']
        deadline = time.monotonic() + 2
        while target not in self.browser.tabs and time.monotonic() < deadline:
            time.sleep(.01)
        with self.browser.lock:
            tab = self.browser.tabs[target]
            row = tab.row()
            self.assertEqual((row['mode'], row['owner'], row['width'], row['height']), ('agent', {'pane': '%12'}, 777, 555))
        self.assertFalse([cmd for cmd in self.fake.sent('Emulation.setDeviceMetricsOverride') if cmd.get('sessionId') == tab.session])
        self.browser._apply_preset(tab, 'pixel')
        self.assertTrue(self.browser.heal(tab, (1, {'deviceWidth': 321, 'deviceHeight': 456}, '', 4)))
        self.assertEqual(tab.size, (321, 456))
        handler = FakeHandler('/mobile/api/browser/device', {'tab': target, 'preset': 'desktop'})
        browser_api.post(handler, self.browser, self.proxy)
        self.assertEqual(handler.replies[0][0], 200)
        self.assertEqual(handler.replies[0][1]['controller'], 'user')
        self.browser.close_tab(target)
        self.assertFalse(self.fake.sent('Target.disposeBrowserContext'))

    def adopted(self):
        target = self.request('Target.createTarget')['result']['targetId']
        deadline = time.monotonic() + 2
        while target not in self.browser.tabs and time.monotonic() < deadline:
            time.sleep(.01)
        with self.browser.lock:  # wait for adoption, including the client reference
            tab = self.browser.tabs[target]
        session = self.request('Target.attachToTarget', {'targetId': target, 'flatten': True})['result']['sessionId']
        return tab, session

    def test_device_handoff_preserves_exact_agent_emulation_and_rejects_competing_writes(self):
        tab, session = self.adopted()
        commands = {
            'Emulation.setDeviceMetricsOverride': {'width': 901, 'height': 601, 'mobile': False, 'deviceScaleFactor': 1.5,
                                                  'screenOrientation': {'type': 'landscapePrimary', 'angle': 90}},
            'Emulation.setTouchEmulationEnabled': {'enabled': True, 'maxTouchPoints': 2},
            'Emulation.setUserAgentOverride': {'userAgent': 'Agent test UA', 'acceptLanguage': 'fr'},
        }
        for method, params in commands.items():
            self.assertNotIn('error', self.request(method, params, session))
        self.browser.watch(tab.target, 400, 800)
        row = self.browser.set_device(tab.target, 'phone')
        self.assertEqual((row['mode'], row['controller'], row['preset'], row['width'], row['height'], row['touch']),
                         ('agent', 'user', 'pixel', 412, 915, True))
        self.assertEqual(row['owner'], {'pane': '%12'})
        count = len(self.fake.sent('Emulation.setDeviceMetricsOverride'))
        reply = self.request('Emulation.setDeviceMetricsOverride', {'width': 1000}, session)
        self.assertIn('user controls', reply['error']['message'])
        self.assertEqual(len(self.fake.sent('Emulation.setDeviceMetricsOverride')), count)
        self.assertTrue(self.browser.heal(tab, (1, {'deviceWidth': 412, 'deviceHeight': 915}, '', 4)))
        self.assertEqual(tab.row()['width'], 412)
        self.assertIsNone(tab.frame)
        row = self.browser.set_device(tab.target, 'desktop', 500, 700)
        self.assertEqual((row['width'], row['height'], row['controller']), (500, 700, 'user'))
        restored = self.browser.set_device(tab.target, 'agent')
        self.assertEqual(restored['controller'], 'agent')
        for method, params in commands.items():
            self.assertEqual(self.fake.sent(method)[-1]['params'], params)
        self.assertEqual(self.fake.sent('Emulation.setEmitTouchEventsForMouse')[-1]['params'], {'enabled': False})
        self.assertNotIn('error', self.request('Emulation.setDeviceMetricsOverride', commands['Emulation.setDeviceMetricsOverride'], session))
        self.browser.unwatch(tab)

    def test_handoff_without_agent_overrides_clears_panel_emulation_and_is_idempotent(self):
        tab, session = self.adopted()
        self.browser.set_device(tab.target, 'phone')
        self.browser.set_device(tab.target, 'agent')
        for method, params in browser.AGENT_DEFAULTS.values():
            self.assertEqual(self.fake.sent(method)[-1]['params'], params)
        count = len(self.fake.sent('Emulation.clearDeviceMetricsOverride'))
        self.browser.set_device(tab.target, 'agent')
        self.assertEqual(len(self.fake.sent('Emulation.clearDeviceMetricsOverride')), count)
        self.assertNotIn('error', self.request('Emulation.clearDeviceMetricsOverride', session=session))
        self.browser.set_device(tab.target, 'tablet')
        self.browser.set_device(tab.target, 'agent')
        self.assertEqual(len(self.fake.sent('Emulation.clearDeviceMetricsOverride')), count + 2)

    def test_phone_alias_for_user_tab_and_invalid_handoff_do_not_change_agent_tab(self):
        tab, _ = self.adopted()
        with self.assertRaisesRegex(ValueError, 'Unknown device'):
            self.browser.set_device(tab.target, 'toaster')
        self.assertEqual(tab.controller, 'agent')
        user = self.browser.new_tab()
        self.assertEqual(self.browser.set_device(user['id'], 'phone')['width'], 412)
        with self.assertRaisesRegex(ValueError, 'no agent'):
            self.browser.set_device(user['id'], 'agent')

    def test_failed_agent_emulation_does_not_replace_the_saved_viewport(self):
        tab, session = self.adopted()
        params = {'width': 900, 'height': 600, 'deviceScaleFactor': 1, 'mobile': False}
        self.assertNotIn('error', self.request('Emulation.setDeviceMetricsOverride', params, session))
        with patch.object(self.browser.conn, 'call', side_effect=browser.BrowserError('Invalid parameters')):
            rejected = self.request('Emulation.setDeviceMetricsOverride', {'width': -1}, session)
        self.assertIn('Invalid parameters', rejected['error']['message'])
        self.browser.set_device(tab.target, 'phone')
        self.browser.set_device(tab.target, 'agent')
        self.assertEqual(self.fake.sent('Emulation.setDeviceMetricsOverride')[-1]['params'], params)

    def test_live_agent_screenshots_keep_the_css_pixel_default_and_explicit_density(self):
        tab, session = self.adopted()
        with patch.object(self.browser, 'container', object()):
            self.assertNotIn('error', self.request('Page.captureScreenshot', session=session))
            default = {'width': 0, 'height': 0, 'deviceScaleFactor': 1, 'mobile': False}
            metrics = self.fake.sent('Emulation.setDeviceMetricsOverride')[-1]
            self.assertEqual((metrics['sessionId'], metrics['params']), (session, default))
            self.assertLess(metrics['id'], self.fake.sent('Page.captureScreenshot')[-1]['id'])

            clip = {'x': 13, 'y': 19, 'width': 125, 'height': 80, 'scale': 0.75}
            self.assertNotIn('error', self.request('Page.captureScreenshot', {'clip': clip}, session))
            self.assertEqual(self.fake.sent('Page.captureScreenshot')[-1]['params'], {'clip': clip})
            self.assertEqual(self.fake.sent('Emulation.setDeviceMetricsOverride')[-1], metrics)

            custom = {'width': 430, 'height': 350, 'deviceScaleFactor': 2, 'mobile': False}
            self.assertNotIn('error', self.request('Emulation.setDeviceMetricsOverride', custom, session))
            self.assertEqual(self.fake.sent('Emulation.setDeviceMetricsOverride')[-1]['params'], custom)
            self.assertNotIn('error', self.request('Emulation.clearDeviceMetricsOverride', session=session))
            restored = self.fake.sent('Emulation.setDeviceMetricsOverride')[-1]
            clear = self.fake.sent('Emulation.clearDeviceMetricsOverride')[-1]
            self.assertEqual((clear['sessionId'], restored['params']), (session, default))
            self.assertLess(clear['id'], restored['id'])

            self.browser.set_device(tab.target, 'phone')
            self.browser.set_device(tab.target, 'desktop')
            self.assertEqual(self.fake.sent('Emulation.setDeviceMetricsOverride')[-1]['params'], default)
            self.browser.set_device(tab.target, 'agent')
            self.assertEqual(self.fake.sent('Emulation.setDeviceMetricsOverride')[-1]['params'], default)

    def test_agent_tabs_do_not_use_user_tab_limit(self):
        self.request('Target.createTarget')
        with patch.object(browser, 'MAX_TABS', 2):
            self.assertEqual(self.browser.new_tab()['mode'], 'private')
            with self.assertRaises(browser.BrowserError):
                self.browser.new_tab()

    def test_unknown_pane_agent_owner_and_screencast_uses_real_viewport(self):
        second = self.connect(None)
        target = self.request('Target.createTarget', client=second)['result']['targetId']
        deadline = time.monotonic() + 2
        while target not in self.browser.tabs and time.monotonic() < deadline:
            time.sleep(.01)
        with self.browser.lock:
            tab = self.browser.tabs[target]
            self.assertEqual(tab.row()['owner'], {'pane': None})
        self.browser.watch(target, 400, 300)
        self.assertEqual(tab.size, (777, 555))
        self.assertTrue(self.browser.heal(tab, (1, {'deviceWidth': 777, 'deviceHeight': 555}, '', 2)))
        self.browser.unwatch(tab)

    def test_start_fallback_port_and_shutdown_hooks_without_real_sockets_or_tmux(self):
        port = 29281
        self.proxy.config['port'] = port
        self.proxy.port_wait = 0
        cdp.save_config(self.proxy.config_path, self.proxy.config)
        httpd = Mock(server_port=port + 1)
        saved_handler = []
        previous = Mock()
        with patch.object(cdp, 'ThreadingHTTPServer', side_effect=[OSError(errno.EADDRINUSE, 'occupied'), httpd]) as factory, \
             patch.object(cdp.atexit, 'register') as register, \
             patch.object(cdp.signal, 'getsignal', return_value=previous), \
             patch.object(cdp.signal, 'signal', side_effect=lambda sig, handler: saved_handler.append(handler)):
            self.proxy.start(shutdown_hooks=True)
            self.assertEqual(factory.call_count, 2)
            self.assertEqual([call.args[0] for call in factory.call_args_list],
                             [('127.0.0.1', port), ('127.0.0.1', port + 1)])
            saved = cdp.load_config(self.proxy.config_path)
            self.assertEqual((saved['port'], saved['live_port']), (port, port + 1))  # the home port stays (B1392)
            self.assertEqual(self.proxy.url, 'ws://127.0.0.1:%d/cdp/%s' % (port + 1, saved['token']))
            register.assert_called_once_with(self.proxy.stop)
            saved_handler[0](cdp.signal.SIGTERM, None)
            previous.assert_called_once_with(cdp.signal.SIGTERM, None)
            last_call = self.env.call_args_list[-1]
            self.assertEqual(last_call.args[0], [cdp.paths.TMUX, 'source-file', '-'])
            self.assertIn('set-environment -gu TETHER_CDP_URL', last_call.kwargs.get('input', ''))
            self.assertNotIn(saved['token'], last_call.kwargs.get('input', ''))
            httpd.shutdown.assert_called_once()
        with patch.object(cdp, 'ThreadingHTTPServer', side_effect=PermissionError(errno.EPERM, 'blocked')) as factory:
            with self.assertRaises(PermissionError):
                self.proxy.start()
            self.assertEqual(factory.call_count, 1)

    def test_busy_top_port_wraps_to_base(self):
        self.proxy.config['port'] = 29999
        self.proxy.port_wait = 0
        cdp.save_config(self.proxy.config_path, self.proxy.config)
        httpd = Mock(server_port=cdp.PORT_BASE)
        with patch.object(cdp, 'ThreadingHTTPServer',
                          side_effect=[OSError(errno.EADDRINUSE, 'occupied'), httpd]) as factory:
            try:
                self.proxy.start()
                self.assertEqual([call.args[0] for call in factory.call_args_list],
                                 [('127.0.0.1', 29999), ('127.0.0.1', cdp.PORT_BASE)])
                self.assertEqual(cdp.load_config(self.proxy.config_path)['live_port'], cdp.PORT_BASE)
            finally:
                self.proxy.stop()

    def test_all_busy_ports_stay_in_range(self):
        self.proxy.config['port'] = 29999
        self.proxy.port_wait = 0
        cdp.save_config(self.proxy.config_path, self.proxy.config)
        with patch.object(cdp, 'ThreadingHTTPServer',
                          side_effect=OSError(errno.EADDRINUSE, 'occupied')) as factory:
            with self.assertRaisesRegex(OSError, 'No free agent browser port'):
                self.proxy.start()
        ports = [call.args[0][1] for call in factory.call_args_list]
        self.assertEqual(ports, [29999, *range(29000, 29999)])

    def test_init_writes_nothing_and_start_creates_the_config_under_the_owner_lock(self):
        # B1392 r1: a server reads the config before it holds the owner lock, so only the owner may create it.
        self.assertFalse(self.proxy.config_path.exists())
        self.proxy.port_wait = 0
        self.proxy.start()
        self.addCleanup(self.proxy.stop)
        self.assertTrue(self.proxy.owner)
        self.assertEqual(cdp.load_config(self.proxy.config_path)['token'], self.proxy.config['token'])
        self.assertEqual(self.proxy.config_path.stat().st_mode & 0o777, 0o600)

    def test_start_sets_the_file_modes_only_when_it_owns_the_config(self):
        # B1392 r3: init reads the config with its modes unchanged; start() sets them under the owner lock.
        self.proxy.config['port'] = self.free_home_port()
        cdp.save_config(self.proxy.config_path, self.proxy.config)
        path = self.proxy.config_path
        path.parent.chmod(0o750)
        path.chmod(0o640)
        proxy = cdp.Proxy(self.browser, path, env_runner=Mock())
        self.assertEqual((path.parent.stat().st_mode & 0o777, path.stat().st_mode & 0o777), (0o750, 0o640))
        proxy.port_wait = 0
        proxy.start()
        self.addCleanup(proxy.stop)
        self.assertIs(proxy.owner, True)
        self.assertEqual((path.parent.stat().st_mode & 0o777, path.stat().st_mode & 0o777), (0o700, 0o600))

    def free_home_port(self):
        for port in range(cdp.PORT_BASE + 500, cdp.PORT_BASE + 1000):
            with socket.socket() as probe:
                try:
                    probe.bind(('127.0.0.1', port))
                except OSError:
                    continue
            return port
        self.skipTest('no free agent browser port')

    def test_restart_with_a_connected_client_keeps_the_endpoint(self):
        # B1392: SO_REUSEADDR lets a restarted server rebind the home port at once, even with a client still connected.
        self.proxy.config['port'] = self.free_home_port()
        cdp.save_config(self.proxy.config_path, self.proxy.config)
        self.proxy.port_wait = 0
        self.proxy.start()
        url = self.proxy.url
        client = socket.create_connection(('127.0.0.1', self.proxy.port), timeout=2)
        self.addCleanup(client.close)
        self.proxy.stop()
        again = cdp.Proxy(self.browser, self.proxy.config_path, env_runner=Mock())
        again.port_wait = 0
        again.start()
        self.addCleanup(again.stop)
        self.assertTrue(again.owner)
        self.assertEqual(again.url, url)
        with socket.create_connection(('127.0.0.1', again.port), timeout=2) as probe:
            probe.sendall(b'GET /health/' + again.config['token'].encode() + b' HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n\r\n' % again.port)
            self.assertIn(b' 200 ', probe.recv(200))

    def health(self, port, host_port):
        with socket.create_connection(('127.0.0.1', port), timeout=2) as probe:
            probe.sendall(b'GET /health/%s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n\r\n'
                          % (self.proxy.config['token'].encode(), host_port))
            return probe.recv(200).split(b'\r\n', 1)[0]

    def test_moved_run_serves_its_live_port(self):
        # B1392: the Host check and the pane lookup used the home port, so a moved run refused every request.
        home = self.free_home_port()
        self.proxy.config['port'] = home
        cdp.save_config(self.proxy.config_path, self.proxy.config)
        holder = socket.socket()
        self.addCleanup(holder.close)
        holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        holder.bind(('127.0.0.1', home))
        holder.listen()
        self.proxy.port_wait = 0
        with self.assertLogs(cdp.LOG, 'WARNING'):
            self.proxy.start()
        self.addCleanup(self.proxy.stop)
        live = self.proxy.port
        self.assertNotEqual(live, home)
        self.assertEqual(self.health(live, live), b'HTTP/1.1 200 OK')
        self.assertIn(b' 403 ', self.health(live, home))
        finder = Mock(return_value=None)
        self.proxy.pane_finder = finder
        with socket.create_connection(('127.0.0.1', live), timeout=2) as probe:  # a real upgrade, through Handler.upgrade
            probe.sendall(('GET /cdp/%s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nUpgrade: websocket\r\n'
                           'Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n'
                           'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n'
                           % (self.proxy.config['token'], live)).encode())
            self.assertEqual(probe.recv(200).split(b'\r\n', 1)[0], b'HTTP/1.1 101 Switching Protocols')
            finder.assert_called_once_with(probe.getsockname()[1], live)

    def get(self, port, path, host=None, origin=None):
        with socket.create_connection(('127.0.0.1', port), timeout=2) as probe:
            probe.sendall(('GET %s HTTP/1.1\r\nHost: %s\r\n%sConnection: close\r\n\r\n'
                           % (path, host or '127.0.0.1:%d' % port, 'Origin: %s\r\n' % origin if origin else '')).encode())
            data = b''
            while chunk := probe.recv(4096):
                data += chunk
        head, _, body = data.partition(b'\r\n\r\n')
        return int(head.split()[1]), body

    def test_proof_shows_the_token_for_this_port_without_the_token(self):
        # B1392 r1: a client sends the token only to a listener that answers its nonce with HMAC(token, nonce:port).
        self.proxy.config['port'] = self.free_home_port()
        cdp.save_config(self.proxy.config_path, self.proxy.config)
        self.proxy.port_wait = 0
        self.proxy.start()
        self.addCleanup(self.proxy.stop)
        port, token = self.proxy.port, self.proxy.config['token'].encode()
        nonce = secrets.token_hex(32)
        for host in ('127.0.0.1:%d' % port, 'localhost:%d' % port):
            code, body = self.get(port, '/proof?nonce=' + nonce, host=host)
            self.assertEqual(code, 200)
            self.assertNotIn(token, body)
            answer = json.loads(body)
            self.assertEqual(set(answer), {'service', 'proof'})
            self.assertEqual(answer['proof'], hmac.new(token, f'{nonce}:{port}'.encode(), hashlib.sha256).hexdigest())
            self.assertNotEqual(answer['proof'], cdp.proof(token.decode(), nonce, port + 1))
        for path in ('/proof', '/proof?nonce=', '/proof?nonce=abc', '/proof?nonce=' + nonce.upper(),
                     '/proof?nonce=' + nonce + '0', '/proof?nonce=%s&x=1' % nonce, '/proof?x=1&nonce=' + nonce):
            with self.subTest(path=path):
                self.assertEqual(self.get(port, path), (400, b'{}'))
        for host, origin in (('example.test:%d' % port, None), ('127.0.0.1:%d' % (port + 1), None),
                             (None, 'http://127.0.0.1:%d' % port), (None, 'null')):
            with self.subTest(host=host, origin=origin):
                self.assertEqual(self.get(port, '/proof?nonce=' + nonce, host=host, origin=origin), (403, b'{}'))

    def test_token_goes_on_the_connection_that_proved_itself(self):
        # B1392 r2: the proof connection stays open, so a client sends the token on the connection it checked.
        self.proxy.config['port'] = self.free_home_port()
        cdp.save_config(self.proxy.config_path, self.proxy.config)
        self.proxy.port_wait = 0
        self.proxy.start()
        self.addCleanup(self.proxy.stop)
        port, token = self.proxy.port, self.proxy.config['token']
        connection = HTTPConnection('127.0.0.1', port, timeout=2)
        self.addCleanup(connection.close)
        nonce = secrets.token_hex(32)
        connection.request('GET', '/proof?nonce=' + nonce)
        response = connection.getresponse()
        self.assertEqual((response.status, response.getheader('Connection')), (200, None))
        self.assertEqual(json.loads(response.read())['proof'], cdp.proof(token, nonce, port))
        connection.auto_open = 0  # NotConnected if the server closed it
        connection.request('GET', '/health/' + token)
        self.assertIn(connection.getresponse().status, (200, 503))
        for path in ('/proof?nonce=bad', '/health/wrong'):  # an error still ends the connection
            with self.subTest(path=path):
                other = HTTPConnection('127.0.0.1', port, timeout=2)
                self.addCleanup(other.close)
                other.request('GET', path)
                response = other.getresponse()
                response.read()
                self.assertEqual(response.getheader('Connection'), 'close')

    def test_a_server_that_does_not_own_the_config_serves_no_token_route(self):
        # B1392 r2: a server that timed out on the owner lock may hold a stale setting (a disable saved by the owner
        # never reaches it), so every token route and the proof answer 503 until it owns the config.
        self.proxy.config['port'] = self.free_home_port()
        cdp.save_config(self.proxy.config_path, self.proxy.config)
        self.proxy.port_wait = 0
        self.proxy.start()
        self.addCleanup(self.proxy.stop)
        times = iter(range(100))
        second = cdp.Proxy(self.browser, self.proxy.config_path, env_runner=Mock(), clock=lambda: next(times), sleep=Mock())
        second.start()
        self.addCleanup(second.stop)
        self.assertIs(second.owner, False)
        token = second.config['token']
        for path in ('/health/' + token, '/cdp/%s/json/version' % token, '/cdp/' + token,
                     '/proof?nonce=' + secrets.token_hex(32)):
            with self.subTest(path=path):
                code, body = self.get(second.port, path)
                self.assertEqual((code, json.loads(body)), (503, {'ok': False, 'reason': cdp.OWNED_ELSEWHERE}))
        self.assertEqual((second.state()['available'], second.state()['reason']), (False, cdp.OWNED_ELSEWHERE))
        self.assertNotEqual(self.proxy.state()['reason'], cdp.OWNED_ELSEWHERE)
        self.assertEqual(self.get(self.proxy.port, '/health/' + token)[0] in (200, 503), True)
        self.assertNotEqual(json.loads(self.get(self.proxy.port, '/health/' + token)[1]).get('reason'),
                            cdp.OWNED_ELSEWHERE)

    def test_disable_during_the_handoff_stays_disabled(self):
        # B1392 r1: the successor read the config before the lock and saved it back over the old owner's disable.
        self.proxy.config['port'] = self.free_home_port()
        cdp.save_config(self.proxy.config_path, self.proxy.config)
        holder = contextlib.ExitStack()
        holder.enter_context(cdp.file_lock.exclusive(self.proxy.config_path.with_name('agent-browser.owner.lock'),
                                                     legacy=False))
        env = Mock()
        successor = cdp.Proxy(self.browser, self.proxy.config_path, env_runner=env, clock=lambda: 0)
        self.assertTrue(successor.config['enabled'])
        def sleep(seconds):  # the old owner turns the browser off, then exits
            cdp.save_config(self.proxy.config_path, dict(self.proxy.config, enabled=False))
            holder.close()
        successor.sleep = sleep
        successor.start()
        self.addCleanup(successor.stop)
        self.assertTrue(successor.owner)
        self.assertFalse(successor.config['enabled'])
        self.assertFalse(cdp.load_config(self.proxy.config_path)['enabled'])
        self.assertTrue(env.call_args_list)
        source_calls = [call for call in env.call_args_list if call.args[0][-2:] == ['source-file', '-']]
        self.assertTrue(source_calls)
        self.assertTrue(all('set-environment -gu TETHER_CDP_URL' in call.kwargs.get('input', '')
                            and successor.config['token'] not in call.kwargs.get('input', '')
                            for call in source_calls))

    def test_a_stopped_owner_never_writes_the_env_or_the_config_again(self):
        # B1392 r1: a late Chromium callback published the old URL after the lock went to the next owner.
        self.proxy.config['port'] = self.free_home_port()
        cdp.save_config(self.proxy.config_path, self.proxy.config)
        self.proxy.port_wait = 0
        self.proxy.start()
        self.proxy.stop()
        last_call = self.env.call_args_list[-1]
        self.assertEqual(last_call.args[0], [cdp.paths.TMUX, 'source-file', '-'])
        self.assertIn('set-environment -gu TETHER_CDP_URL', last_call.kwargs.get('input', ''))
        self.assertNotIn(self.proxy.config['token'], last_call.kwargs.get('input', ''))
        saved = self.proxy.config_path.read_text()
        self.env.reset_mock()
        self.proxy.sync_env()
        self.proxy.version_checked('Chrome/120.0.0.0')  # the late Chromium callback
        self.proxy.config['enabled'] = False
        self.proxy.save()
        self.env.assert_not_called()
        self.assertEqual(self.proxy.config_path.read_text(), saved)

    def test_a_callback_during_stop_never_publishes_the_url_again(self):
        self.proxy.config['port'] = self.free_home_port()
        cdp.save_config(self.proxy.config_path, self.proxy.config)
        self.proxy.port_wait = 0
        self.proxy.start()
        stopped = self.proxy.browser_stopped
        def late():  # Chromium reports its version after stop() cleared the env, before the lock is released
            self.proxy.version_checked('Chrome/120.0.0.0')
            stopped()
        self.proxy.browser_stopped = late
        self.proxy.stop()
        last_call = self.env.call_args_list[-1]
        self.assertEqual(last_call.args[0], [cdp.paths.TMUX, 'source-file', '-'])
        self.assertIn('set-environment -gu TETHER_CDP_URL', last_call.kwargs.get('input', ''))
        self.assertNotIn(self.proxy.config['token'], last_call.kwargs.get('input', ''))

    def test_stop_waits_for_a_setting_save_before_it_releases_the_owner_lock(self):
        # A disable that lands while stop() runs must reach the file before the next owner may read it (B1392 r1).
        self.proxy.config['port'] = self.free_home_port()
        cdp.save_config(self.proxy.config_path, self.proxy.config)
        self.proxy.port_wait = 0
        self.proxy.start()
        order, saving, stop_done = [], threading.Event(), threading.Event()
        real_save = cdp.save_config
        def slow_save(path, config):
            saving.set()
            stop_done.wait(1)  # an unguarded stop() finishes here first; a guarded one waits for this save
            real_save(path, config)
            order.append('saved')
        lock = self.proxy.owner_lock
        release = lock.close
        lock.close = lambda: (order.append('released'), release())
        setting = threading.Thread(target=self.proxy.set_enabled, args=(False,))
        http_thread = self.proxy.thread
        class LateSetting:  # the disable arrives after the HTTP thread ends, just before the lock goes
            def join(self, timeout=None):
                http_thread.join(timeout)
                setting.start()
                saving.wait(2)
        self.proxy.thread = LateSetting()
        def stop():
            self.proxy.stop()
            stop_done.set()
        with patch.object(cdp, 'save_config', slow_save):
            stopping = threading.Thread(target=stop)
            stopping.start()
            stopping.join(5)
            setting.join(5)
        self.assertEqual(order, ['saved', 'released'])
        self.assertFalse(cdp.load_config(self.proxy.config_path)['enabled'])

    def test_second_server_on_the_same_config_never_moves_the_port_or_clears_the_url(self):
        # B1392: a second server on Mak's config moved the saved port and cleared TETHER_CDP_URL when it stopped.
        self.proxy.config['port'] = self.free_home_port()
        cdp.save_config(self.proxy.config_path, self.proxy.config)
        self.proxy.port_wait = 0
        self.proxy.start()
        self.addCleanup(self.proxy.stop)
        saved = self.proxy.config_path.read_text()
        times = iter(range(100))
        second_env = Mock()
        second = cdp.Proxy(self.browser, self.proxy.config_path, env_runner=second_env,
                           clock=lambda: next(times), sleep=Mock())
        second.start()
        self.assertIs(second.owner, False)
        self.assertNotEqual(second.port, self.proxy.port)
        with self.assertRaisesRegex(ValueError, 'Another Tether server owns'):
            second.set_enabled(False)  # the owner's setting stays; the second server never writes it
        second.stop()
        self.assertEqual(self.proxy.config_path.read_text(), saved)
        second_env.assert_not_called()
        self.assertTrue(self.proxy.owner)

    def test_owner_lock_waits_for_an_exiting_server(self):
        self.proxy.config['port'] = self.free_home_port()
        cdp.save_config(self.proxy.config_path, self.proxy.config)
        holder = contextlib.ExitStack()
        holder.enter_context(cdp.file_lock.exclusive(self.proxy.config_path.with_name('agent-browser.owner.lock'),
                                                     legacy=False))
        naps = []
        def sleep(seconds):
            naps.append(seconds)
            holder.close()  # the old server exits during the wait
        self.proxy.clock, self.proxy.sleep = lambda: 0, sleep
        self.proxy.start()
        self.addCleanup(self.proxy.stop)
        self.assertEqual(naps, [.1])
        self.assertTrue(self.proxy.owner)
        self.assertEqual(self.proxy.port, self.proxy.config['port'])

    def test_busy_home_port_that_frees_during_the_wait_keeps_the_endpoint(self):
        home = 29281
        self.proxy.config['port'] = home
        cdp.save_config(self.proxy.config_path, self.proxy.config)
        busy = OSError(errno.EADDRINUSE, 'occupied')
        times = iter([0, 1, 2, 3])
        self.proxy.clock, self.proxy.sleep = lambda: next(times), Mock()
        with patch.object(cdp, 'ThreadingHTTPServer', side_effect=[busy, busy, Mock(server_port=home)]) as factory:
            self.proxy.start()
            self.addCleanup(self.proxy.stop)
        self.assertEqual([call.args[0][1] for call in factory.call_args_list], [home, home, home])
        self.assertEqual(self.proxy.sleep.call_count, 2)
        saved = cdp.load_config(self.proxy.config_path)
        self.assertEqual((saved['port'], saved['live_port']), (home, home))

    def test_held_home_port_moves_for_one_run_then_returns(self):
        home = 29281
        self.proxy.config['port'] = home
        cdp.save_config(self.proxy.config_path, self.proxy.config)
        busy = OSError(errno.EADDRINUSE, 'occupied')
        times = iter([0, 2, 4, 6])
        self.proxy.clock, self.proxy.sleep = lambda: next(times), Mock()
        with patch.object(cdp, 'ThreadingHTTPServer', side_effect=[busy, busy, busy, Mock(server_port=home + 1)]) as factory, \
             self.assertLogs(cdp.LOG, 'WARNING') as logs:
            self.proxy.start()
        self.proxy.stop()
        self.assertEqual([call.args[0][1] for call in factory.call_args_list], [home] * 3 + [home + 1])
        self.assertIn('29281 is busy; this run uses 29282', logs.output[0])
        saved = cdp.load_config(self.proxy.config_path)
        self.assertEqual((saved['port'], saved['live_port']), (home, home + 1))
        again = cdp.Proxy(self.browser, self.proxy.config_path, env_runner=Mock())
        with patch.object(cdp, 'ThreadingHTTPServer', return_value=Mock(server_port=home)) as factory:
            again.start()
            again.stop()
        factory.assert_called_once()
        self.assertEqual(factory.call_args.args[0], ('127.0.0.1', home))
        self.assertEqual(cdp.load_config(self.proxy.config_path)['live_port'], home)

    def test_binary_check_does_not_start_chromium(self):
        self.client.cleanup()
        quiet = browser.Browser(chrome_finder=Mock(return_value='/fake/chrome'))
        proxy = cdp.Proxy(quiet, self.proxy.config_path, env_runner=Mock())
        self.assertTrue(proxy.availability()[0])
        self.assertIsNone(quiet.conn)
        quiet.chrome_finder.return_value = None
        self.assertEqual(proxy.availability(), (False, 'No Chromium found.'))
        self.assertIsNone(quiet.conn)

    @patch.object(browser_api.agent_browser_setup, 'status', return_value={'claude': 'ok', 'codex': 'none'})
    @patch.object(browser_api.agent_browser_setup, 'stale_panes', return_value=[])
    def test_availability_config_env_asks_and_panel_routes(self, _stale, _setup):
        config = self.proxy.config_path
        self.proxy.save()  # start() creates it; this test never starts the proxy
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)
        self.assertEqual(config.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(len(self.proxy.config['token']), 43)
        self.assertEqual(cdp.load_config(config), self.proxy.config)
        def fake_tmux(argv, **kw):
            if 'list-sessions' in argv:
                return SimpleNamespace(returncode=0, stdout='$1\n$2\n', stderr='')
            if 'show-options' in argv:
                if argv == [cdp.paths.TMUX, 'show-options', '-t', '$1', '-v', '@tether_session']:
                    return SimpleNamespace(returncode=0, stdout='1\n', stderr='')
                return SimpleNamespace(returncode=1, stdout='', stderr='invalid option')
            return SimpleNamespace(returncode=0, stdout='', stderr='')
        self.env.side_effect = fake_tmux
        self.proxy.sync_env()
        token = self.proxy.config['token']
        for call in self.env.call_args_list:
            self.assertFalse(any(token in str(arg) for arg in call.args[0]),
                             f'Token appeared in tmux argv: {call.args[0]!r}')
        last = self.env.call_args_list[-1]
        self.assertEqual(last.args[0], [cdp.paths.TMUX, 'source-file', '-'])
        script = last.kwargs['input']
        self.assertIn('set-environment -gu PLAYWRIGHT_MCP_CDP_ENDPOINT', script)
        self.assertIn('set-environment -gu TETHER_CDP_URL', script)
        self.assertIn(f"set-environment -t $1 PLAYWRIGHT_MCP_CDP_ENDPOINT '{self.proxy.cdp_endpoint}'", script)
        self.assertIn(f"set-environment -t $1 TETHER_CDP_URL '{self.proxy.url}'", script)
        self.assertNotIn('$2', script)
        self.assertEqual(self.proxy.cdp_endpoint,
                         'ws://127.0.0.1:%d/cdp?token=%s' % (self.proxy.live_port, self.proxy.config['token']))
        self.assertFalse(hasattr(self.proxy, 'cdp_headers'))
        handler = FakeHandler('/mobile/api/browser/agents', {'enabled': False})
        browser_api.post(handler, self.browser, self.proxy)
        self.assertFalse(handler.replies[0][1]['available'])
        cleared = self.env.call_args_list[-1]
        self.assertEqual(cleared.args[0], [cdp.paths.TMUX, 'source-file', '-'])
        clear_script = cleared.kwargs['input']
        self.assertIn('set-environment -gu PLAYWRIGHT_MCP_CDP_ENDPOINT', clear_script)
        self.assertIn('set-environment -gu TETHER_CDP_URL', clear_script)
        self.assertIn('set-environment -t $1 -u PLAYWRIGHT_MCP_CDP_ENDPOINT', clear_script)
        self.assertIn('set-environment -t $1 -u TETHER_CDP_URL', clear_script)
        self.assertNotIn(token, clear_script)
        self.assertEqual(self.client.transport.closes, [1011])
        self.proxy.set_enabled(True)
        self.proxy.version_checked('Chrome/119.0.0.0')
        self.assertFalse(self.proxy.state()['available'])
        self.proxy.version_checked('Chrome/120.0.0.0')
        self.assertTrue(self.proxy.state()['available'])
        ask = self.proxy.ask('Please sign in.', '%12')
        self.proxy.ask('Use this tab.', '%12')
        self.assertEqual(len(self.proxy.asks), 1)
        for n in range(25):
            self.proxy.ask('Help', '%%%d' % (100 + n))
        self.assertEqual(len(self.proxy.asks), 20)
        self.assertEqual(self.notify.call_args.kwargs, {'urgent': True})
        self.assertEqual(self.notify.call_args.args[0]['title'], 'Agent needs you in the browser')
        self.assertEqual(self.notify.call_args.args[0]['url'], '/mobile/#session=%25124')
        handler = FakeHandler('/mobile/api/browser/ask/dismiss', {'id': self.proxy.asks[-1]['id']})
        browser_api.post(handler, self.browser, self.proxy)
        self.assertEqual(len(handler.replies[0][1]['asks']), 19)
        handler = FakeHandler('/mobile/api/browser/agents')
        browser_api.get(handler, self.browser, self.proxy)
        self.assertEqual(set(handler.replies[0][1]), {'enabled', 'available', 'reason', 'agents', 'asks', 'setup', 'stale'})
        for text in ('', 'a' * 301):
            with self.assertRaises(ValueError):
                self.proxy.ask(text, None)
        self.proxy.dismiss(ask['id'])


class HTTPTests(unittest.TestCase):
    def handler(self, path, headers=None, proxy=None):
        handler = object.__new__(cdp.Handler)
        handler.path = path
        handler.headers = Message()
        for key, value in (headers or {'Host': '127.0.0.1:47123'}).items():
            handler.headers[key] = value
        handler.server = SimpleNamespace(proxy=proxy or SimpleNamespace(config={'port': 47123, 'token': 'secret'}, live_port=47123, owner=True))
        handler.respond = Mock()
        return handler

    def test_token_origin_and_host_on_all_routes(self):
        for prefix in ('cdp', 'health', 'ask'):
            for token in ('wrong', ''):
                handler = self.handler('/%s/%s' % (prefix, token))
                self.assertIsNone(handler.route())
                handler.respond.assert_called_once_with(404, {})
            for headers in ({'Host': 'evil.test:47123'}, {'Host': '127.0.0.1:80'},
                            {'Host': 'localhost:47123', 'Origin': ''},
                            {'Host': '127.0.0.1:47123', 'Origin': 'http://localhost'}):
                handler = self.handler('/%s/secret' % prefix, headers)
                self.assertIsNone(handler.route())
                handler.respond.assert_called_once_with(403, {})
            for host in ('127.0.0.1:47123', 'localhost:47123'):
                self.assertEqual(self.handler('/%s/secret' % prefix, {'Host': host}).route(), '/' + prefix)
        handler = self.handler('/health/secret')
        handler.headers['Host'] = 'evil.test'
        self.assertIsNone(handler.route())

    def test_signed_listener_has_no_proof_route(self):
        # B1392 r2: the signed-in listener has grant tokens, not the config token; /proof there is a 403 like any
        # other unknown route, and never reaches the proof code.
        proxy = SimpleNamespace(config={'port': 47123}, owner=True)
        nonce = secrets.token_hex(32)
        handler = object.__new__(signed_access.Handler)
        handler.path = '/proof?nonce=' + nonce
        handler.headers = Message()
        handler.headers['Host'] = '127.0.0.1:47123'
        handler.server = SimpleNamespace(proxy=proxy, server_port=47123)
        handler.respond = Mock()
        handler.do_GET()
        handler.respond.assert_called_once_with(403, {})
        handler.respond.reset_mock()
        handler.raw_requestline = ('GET /proof?nonce=%s HTTP/1.1\r\n' % nonce).encode()
        handler.rfile = io.BytesIO(b'Host: 127.0.0.1:47123\r\n\r\n')
        self.assertFalse(handler.parse_request())
        handler.respond.assert_called_once_with(403, {})

    def test_unsupported_methods_still_require_token_and_safe_headers(self):
        for path, expected in (('/health/wrong', 404), ('/health/secret', 403)):
            handler = self.handler(path, {'Host': 'evil.test'})
            handler.raw_requestline = ('OPTIONS %s HTTP/1.1\r\n' % path).encode()
            handler.rfile = io.BytesIO(b'Host: evil.test\r\n\r\n')
            self.assertFalse(handler.parse_request())
            handler.respond.assert_called_once_with(expected, {})

    def test_health_discovery_and_max_clients_before_upgrade(self):
        proxy = SimpleNamespace(config={'port': 47123, 'token': 'secret'}, live_port=47123, owner=True, url='ws://127.0.0.1:47123/cdp/secret',
                                browser=SimpleNamespace(product='Chrome/147.0.0.0'), availability=lambda: (True, ''),
                                lock=threading.RLock(), clients=set(range(8)))
        for suffix in ('json/version', 'json/version/'):
            handler = self.handler('/cdp/secret/' + suffix, proxy=proxy)
            handler.do_GET()
            handler.respond.assert_called_once_with(200, {'Browser': 'Chrome/147.0.0.0', 'webSocketDebuggerUrl': proxy.url})
        handler = self.handler('/health/secret', proxy=proxy)
        handler.do_GET()
        handler.respond.assert_called_once_with(200, {'ok': True})
        handler = self.handler('/cdp/secret', {'Host': '127.0.0.1:47123', 'Upgrade': 'websocket', 'Connection': 'Upgrade',
                                             'Sec-WebSocket-Version': '13', 'Sec-WebSocket-Key': 'YWJjZGVmZ2hpamtsbW5vcA=='}, proxy)
        handler.do_GET()
        handler.respond.assert_called_once_with(503, {})
        proxy.availability = lambda: (False, 'disabled')
        handler = self.handler('/health/secret', proxy=proxy)
        handler.do_GET()
        handler.respond.assert_called_once_with(503, {'ok': False, 'reason': 'disabled'})

    def ask_proxy(self, caller_check):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        proxy = cdp.Proxy(SimpleNamespace(signed=False, product=None), folder / 'config.json',
                          notifier=Mock(), pane_finder=Mock(), caller_check=caller_check)
        proxy.config.update(port=47123, token='secret')
        proxy.owner = True  # as start() sets it once the owner lock is held
        proxy.signed_access = Mock()
        return proxy

    def ask_handler(self, route, proxy, body):
        handler = self.handler('/' + route + '/secret', proxy=proxy)
        handler.connection = Mock()
        handler.client_address = ('127.0.0.1', 55001)
        data = json.dumps(body).encode()
        handler.headers['Content-Length'] = str(len(data))
        handler.rfile = io.BytesIO(data)
        return handler

    def test_ask_and_signed_ask_use_the_verified_claim(self):
        check = Mock()
        proxy = self.ask_proxy(check)
        proxy.signed_access.ask.return_value = {'ok': True}
        for route in ('ask', 'ask-signed'):
            with self.subTest(route=route), patch.object(proxy, 'ask', wraps=proxy.ask) as ask:
                check.reset_mock()
                handler = self.ask_handler(route, proxy, {'text': 'Read the account', 'pane': '%12',
                                                          'browser': 'server', 'verified': False})
                handler.do_POST()
                check.assert_called_once_with(handler, '%12')
                if route == 'ask':
                    ask.assert_called_once_with('Read the account', '%12')
                    handler.respond.assert_called_once_with(200, {'id': proxy.asks[0]['id']})
                    proxy.signed_access.ask.assert_not_called()
                else:
                    ask.assert_not_called()
                    proxy.signed_access.ask.assert_called_once_with('Read the account', '%12', 15, None,
                                                                   browser='server', verified=True)
                    handler.respond.assert_called_once_with(200, {'ok': True})
        proxy.pane_finder.assert_not_called()

    def test_ask_refusals_preserve_pending_asks_and_never_call_either_ask(self):
        def verify(handler, claimed):
            if handler.socket_pane == 'unknown':
                raise caller_pane.Unknown
            if claimed is None or claimed != handler.socket_pane:
                raise caller_pane.Mismatch

        check = Mock(side_effect=verify)
        proxy = self.ask_proxy(check)
        proxy.ask('Pending ask', '%99')
        pending = list(proxy.asks)
        mismatch = caller_pane.MISMATCH_MESSAGE.format(claimed='%99')
        for route in ('ask', 'ask-signed'):
            for socket_pane, claim, status, error in (
                    ('%12', {'pane': '%99'}, 403, mismatch),
                    (None, {'pane': '%99'}, 403, mismatch),
                    ('unknown', {'pane': '%99'}, 503, caller_pane.UNKNOWN_MESSAGE),
                    ('%12', {}, 403, caller_pane.NO_PANE_MESSAGE)):
                with self.subTest(route=route, socket_pane=socket_pane, claim=claim), \
                        patch.object(proxy, 'ask', wraps=proxy.ask) as ask:
                    check.reset_mock()
                    handler = self.ask_handler(route, proxy, {'text': 'Read the account', **claim})
                    handler.socket_pane = socket_pane
                    handler.do_POST()
                    check.assert_called_once_with(handler, claim.get('pane'))
                    handler.respond.assert_called_once_with(status, {'error': error})
                    ask.assert_not_called()
                    proxy.signed_access.ask.assert_not_called()
                    self.assertEqual(proxy.asks, pending)
        proxy.pane_finder.assert_not_called()

    def test_ask_checks_the_claim_before_validating_empty_text(self):
        check = Mock()
        proxy = self.ask_proxy(check)
        proxy.signed_access = mac_browser.RoutedAccess(signed_access.Access(), mac_browser.MacAccess(mac_browser.Broker()))
        for route in ('ask', 'ask-signed'):
            with self.subTest(route=route):
                for failure, status, error in (
                        (caller_pane.Unknown, 503, caller_pane.UNKNOWN_MESSAGE),
                        (None, 400, 'Ask text must contain 1 to 300 characters.')):
                    check.reset_mock()
                    check.side_effect = failure
                    handler = self.ask_handler(route, proxy, {'text': '', 'pane': '%12'})
                    handler.do_POST()
                    check.assert_called_once_with(handler, '%12')
                    handler.respond.assert_called_once_with(status, {'error': error})

    def test_signed_policy_is_not_an_agent_proxy_route(self):
        handler = self.handler('/signed/secret/policy')
        handler.do_POST()
        handler.respond.assert_called_once_with(404, {})

    def test_query_token_auth_routes_and_rejects_bad_queries_and_non_loopback(self):
        # B1443: query-string token auth keeps ONE env var (PLAYWRIGHT_MCP_CDP_ENDPOINT) while
        # playwright-core's stripQueryParams(url) strips ?token=... from WebSocket errors and call logs.
        for path in ('/cdp', '/cdp/json/version', '/cdp/json/version/', '/health', '/ask', '/ask-signed'):
            for host in ('127.0.0.1:47123', 'localhost:47123'):
                handler = self.handler(f'{path}?token=secret', {'Host': host})
                self.assertEqual(handler.route(), path)
                self.assertTrue(handler._query_auth)
        # Missing, wrong, malformed, duplicate, or extra query params fail closed (never falling back to path token).
        bad_queries = [
            ('no token on /cdp', '/cdp'),
            ('wrong query token', '/cdp?token=wrong'),
            ('empty query token', '/cdp?token='),
            ('duplicate token param', '/cdp?token=secret&token=secret'),
            ('extra query param', '/cdp?token=secret&x=1'),
            ('leading extra param', '/cdp?x=1&token=secret'),
            ('other param name', '/cdp?key=secret'),
            ('bad query does not fall back to path token', '/cdp/secret?token=wrong'),
            ('extra query does not fall back to path token', '/cdp/secret?x=1'),
        ]
        for label, path in bad_queries:
            with self.subTest(label=label):
                handler = self.handler(path)
                self.assertIsNone(handler.route())
                handler.respond.assert_called_once_with(404, {})
        # Host, Origin, and loopback peer checks apply to query-token auth too.
        for headers in ({'Host': 'evil.test:47123'},
                        {'Host': '127.0.0.1:47123', 'Origin': 'http://localhost'}):
            handler = self.handler('/cdp?token=secret', headers)
            self.assertIsNone(handler.route())
            handler.respond.assert_called_once_with(403, {})
        remote = self.handler('/cdp?token=secret')
        remote.client_address = ('192.0.2.10', 55000)
        self.assertIsNone(remote.route())
        remote.respond.assert_called_once_with(403, {})
        # Query-auth /cdp/json/version returns query-auth webSocketDebuggerUrl.
        proxy = SimpleNamespace(
            config={'port': 47123, 'token': 'secret'}, live_port=47123, owner=True,
            url='ws://127.0.0.1:47123/cdp/secret', cdp_endpoint='ws://127.0.0.1:47123/cdp?token=secret',
            browser=SimpleNamespace(product='Chrome/147.0.0.0'), availability=lambda: (True, ''),
            lock=threading.RLock(), clients=set(),
        )
        for suffix in ('/cdp/json/version', '/cdp/json/version/'):
            handler = self.handler(suffix + '?token=secret', proxy=proxy)
            handler.do_GET()
            handler.respond.assert_called_once_with(
                200, {'Browser': 'Chrome/147.0.0.0', 'webSocketDebuggerUrl': 'ws://127.0.0.1:47123/cdp?token=secret'})
        # Query-auth with wrong path returns 404 without leaking token.
        wrong = self.handler('/cdp/wrong?token=secret', proxy=proxy)
        wrong.do_GET()
        wrong.respond.assert_called_once_with(404, {})
        # B1443 r3 finding 2: WebSocket upgrade requests on discovery routes must be rejected
        # before sending discovery JSON (which would echo the authenticated webSocketDebuggerUrl).
        for path in ('/cdp/json/version?token=secret', '/cdp/json/version/?token=secret',
                     '/cdp/secret/json/version', '/cdp/secret/json/version/'):
            for ws_headers in (
                {'Host': '127.0.0.1:47123', 'Upgrade': 'websocket', 'Connection': 'Upgrade'},
                {'Host': '127.0.0.1:47123', 'Upgrade': 'h2c, WebSocket'},
                {'Host': '127.0.0.1:47123', 'Sec-WebSocket-Key': base64.b64encode(b'the sample nonce').decode()},
            ):
                with self.subTest(path=path, ws_headers=ws_headers):
                    handler = self.handler(path, ws_headers, proxy=proxy)
                    handler.do_GET()
                    status, body = handler.respond.call_args.args
                    self.assertEqual(status, 400)
                    self.assertNotIn('secret', json.dumps(body))
                    self.assertNotIn('webSocketDebuggerUrl', body)

    def test_query_auth_websocket_upgrade_and_send_error_never_echoes_path_or_query(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fake = Chrome()
        self.addCleanup(fake.close)
        real_browser = browser.Browser(launcher=fake.launcher, chrome_finder=lambda: '/fake/chrome')
        proxy = cdp.Proxy(real_browser, folder / 'config/agent-browser.json', env_runner=Mock(),
                          pane_finder=Mock(return_value='%12'))
        proxy.port_wait = 0
        proxy.start()
        self.addCleanup(proxy.stop)
        port, token = proxy.port, proxy.config['token']
        # Real WebSocket upgrade over TCP using ?token= query auth.
        with socket.create_connection(('127.0.0.1', port), timeout=2) as probe:
            probe.sendall((
                f'GET /cdp?token={token} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n'
                'Upgrade: websocket\r\nConnection: Upgrade\r\n'
                'Sec-WebSocket-Version: 13\r\n'
                'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n'
            ).encode())
            self.assertEqual(probe.recv(200).split(b'\r\n', 1)[0], b'HTTP/1.1 101 Switching Protocols')
        # Malformed request line carrying path or query token must never echo path/query/token in HTTP error response.
        for bad_target in (f'/cdp/{token}?q=1', f'/cdp?token={token}'):
            with socket.create_connection(('127.0.0.1', port), timeout=2) as probe:
                probe.sendall(f'GET {bad_target} HTTP/9.9\r\nHost: 127.0.0.1:{port}\r\n\r\n'.encode())
                data = b''
                while chunk := probe.recv(4096):
                    data += chunk
            self.assertNotIn(token.encode(), data)
            self.assertNotIn(b'/cdp', data)
        # Disabled proxy with query token returns 503 JSON with no token.
        proxy.set_enabled(False)
        with socket.create_connection(('127.0.0.1', port), timeout=2) as probe:
            probe.sendall((
                f'GET /cdp?token={token} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n'
                'Upgrade: websocket\r\nConnection: Upgrade\r\n'
                'Sec-WebSocket-Version: 13\r\n'
                'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nConnection: close\r\n\r\n'
            ).encode())
            data = b''
            while chunk := probe.recv(4096):
                data += chunk
        self.assertIn(b' 503 ', data.split(b'\r\n', 1)[0])
        self.assertNotIn(token.encode(), data)
        # Bad WebSocket handshake with query token returns 400 with no token.
        proxy.set_enabled(True)
        with socket.create_connection(('127.0.0.1', port), timeout=2) as probe:
            probe.sendall((
                f'GET /cdp?token={token} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n'
                'Connection: close\r\n\r\n'
            ).encode())
            data = b''
            while chunk := probe.recv(4096):
                data += chunk
        self.assertIn(b' 400 ', data.split(b'\r\n', 1)[0])
        self.assertNotIn(token.encode(), data)
        # Non-owner proxy refuses query token with 503 and no token.
        proxy.owner = False
        with socket.create_connection(('127.0.0.1', port), timeout=2) as probe:
            probe.sendall((
                f'GET /cdp?token={token} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n'
                'Connection: close\r\n\r\n'
            ).encode())
            data = b''
            while chunk := probe.recv(4096):
                data += chunk
        self.assertIn(b' 503 ', data.split(b'\r\n', 1)[0])
        self.assertNotIn(token.encode(), data)
        proxy.owner = True


class PeerTests(unittest.TestCase):
    def fixture(self, tcp6=False):
        tcp = 'header\n 0: 0100007F:D6D9 0100007F:B813 01 0:0 00:0 0 1001 0 12345\n'
        files = {'/proc/net/tcp': 'header\n' if tcp6 else tcp, '/proc/net/tcp6': tcp if tcp6 else 'header\n',
                 '/proc/42/stat': '42 (node (script)) S 41 0 0', '/proc/41/stat': '41 (shell) S 40 0 0',
                 '/proc/40/stat': '40 (tmux pane) S 1 0 0'}
        return dict(read_text=lambda path: files[path], list_dir=lambda path: ['1', '42'] if path == '/proc' else ['0', '3'],
                    read_link=lambda path: 'socket:[12345]' if path.endswith('/3') else '/dev/null',
                    uid_of=lambda path: 0 if path.endswith('/1') else 1001,
                    pane_reader=lambda timeout: '%12 40\n%14 50\n', uid=1001)

    def test_inode_pid_ancestor_pane_ipv4_ipv6_and_other_user(self):
        for tcp6 in (False, True):
            self.assertEqual(cdp.peer_pane(55001, 47123, **self.fixture(tcp6)), '%12')
        fixture = self.fixture()
        fixture['uid_of'] = lambda path: 0
        self.assertIsNone(cdp.peer_pane(55001, 47123, **fixture))
        self.assertIsNone(cdp.peer_pane(55002, 47123, **self.fixture()))

    def test_missing_process_no_matching_pane_and_two_second_cap(self):
        fixture = self.fixture()
        fixture['pane_reader'] = lambda timeout: ''
        fixture['read_text'] = lambda path: '42 (gone) S 0 0 0' if path.startswith('/proc/42/') else self.fixture()['read_text'](path)
        self.assertIsNone(cdp.peer_pane(55001, 47123, **fixture))
        fixture = self.fixture()
        ticks = iter([0, 0, 0, 3])
        fixture['clock'] = lambda: next(ticks, 3)
        self.assertIsNone(cdp.peer_pane(55001, 47123, **fixture))


@unittest.skipUnless(shutil.which('tmux'), 'needs tmux')
class TmuxEnvScopeTests(unittest.TestCase):
    """Real private tmux server checks for B1447: scoped session env and zero token in argv or global env."""

    @staticmethod
    def _wait_file(path, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.exists() and path.stat().st_size > 0:
                return path.read_text()
            time.sleep(0.05)
        return path.read_text() if path.exists() else ''

    def test_sync_env_scopes_to_tether_sessions_without_argv_or_global_leak(self):
        private = private_tmux(
            self, 'tcdp-',
            env={'TETHER_CDP_URL': None, 'PLAYWRIGHT_MCP_CDP_ENDPOINT': None},
        )
        folder = Path(private.folder)
        recorded_argvs = []

        def tracked_run(argv, **kwargs):
            recorded_argvs.append(list(argv))
            return private.run(argv, **kwargs)

        # Create three sessions: Tether-marked, legacy @project, and unrelated.
        s_tether = private.tmux('new-session', '-d', '-s', 'tether_owned', '-P', '-F', '#{session_id}', '/bin/sh').stdout.strip()
        private.tmux('set-option', '-t', s_tether, '@tether_session', '1').check_returncode()
        s_project = private.tmux('new-session', '-d', '-s', 'tether_proj', '-P', '-F', '#{session_id}', '/bin/sh').stdout.strip()
        private.tmux('set-option', '-t', s_project, '@project', 'abcdef012345').check_returncode()
        s_unrelated = private.tmux('new-session', '-d', '-s', 'unrelated', '-P', '-F', '#{session_id}', '/bin/sh').stdout.strip()

        # Pre-populate legacy global env to verify sync_env cleans it up.
        private.tmux('set-environment', '-g', 'TETHER_CDP_URL', 'ws://127.0.0.1:29000/cdp/legacy').check_returncode()
        private.tmux('set-environment', '-g', 'PLAYWRIGHT_MCP_CDP_ENDPOINT', 'ws://127.0.0.1:29000/cdp?token=legacy').check_returncode()

        real_browser = browser.Browser(chrome_finder=Mock(return_value='/fake/chrome'))
        proxy = cdp.Proxy(real_browser, folder / 'config/agent-browser.json', env_runner=tracked_run)
        proxy.owner = True
        token = proxy.config['token']

        proxy.migrate_sessions()
        proxy.sync_env()

        # 1. No tmux argv ever carried the token.
        for argv in recorded_argvs:
            self.assertFalse(any(token in str(arg) for arg in argv), f'Token leaked in tmux argv: {argv!r}')

        # 2. Global tmux environment has neither variable.
        global_env = private.tmux('show-environment', '-g').stdout
        global_lines = global_env.splitlines()
        self.assertFalse(any(line.startswith('TETHER_CDP_URL=') for line in global_lines))
        self.assertFalse(any(line.startswith('PLAYWRIGHT_MCP_CDP_ENDPOINT=') for line in global_lines))
        self.assertNotIn(token, global_env)

        # 3. Tether sessions have both vars; unrelated session does not.
        for sid in (s_tether, s_project):
            s_env = private.tmux('show-environment', '-t', sid).stdout
            self.assertIn(f'TETHER_CDP_URL={proxy.url}', s_env)
            self.assertIn(f'PLAYWRIGHT_MCP_CDP_ENDPOINT={proxy.cdp_endpoint}', s_env)
        unrel_env = private.tmux('show-environment', '-t', s_unrelated).stdout
        self.assertNotIn('TETHER_CDP_URL', unrel_env)
        self.assertNotIn('PLAYWRIGHT_MCP_CDP_ENDPOINT', unrel_env)
        self.assertNotIn(token, unrel_env)

        # 4. A brand-new unrelated session created afterwards inherits neither variable.
        out_unrel = folder / 'unrel_child.env'
        private.tmux(
            'new-session', '-d', '-s', 'unrelated_after',
            '/bin/sh', '-c', f'env > {out_unrel}; sleep 5',
        ).check_returncode()
        child_unrel = self._wait_file(out_unrel)
        self.assertNotIn('TETHER_CDP_URL=', child_unrel)
        self.assertNotIn('PLAYWRIGHT_MCP_CDP_ENDPOINT=', child_unrel)
        self.assertNotIn(token, child_unrel)

        # 5. A new Tether session via terminal_input.create_session gets both vars in its initial pane
        #    and future windows, with zero token in argv and clean global env.
        recorded_argvs.clear()
        out_first = folder / 'first_pane.env'
        with patch.object(cdp, 'PROXY', proxy):
            pane = terminal_input.create_session(
                'fresh_tether', str(folder), run=tracked_run,
                command=('/bin/sh', '-c', f'env > {out_first}; sleep 5'),
            )
            for argv in recorded_argvs:
                self.assertFalse(any(token in str(arg) for arg in argv), f'Token leaked in create_session argv: {argv!r}')
            first_env = self._wait_file(out_first)
            self.assertIn(f'TETHER_CDP_URL={proxy.url}', first_env)
            self.assertIn(f'PLAYWRIGHT_MCP_CDP_ENDPOINT={proxy.cdp_endpoint}', first_env)
            self.assertEqual(
                private.tmux('display-message', '-p', '-t', pane, '#{@tether_session}').stdout.strip(), '1',
            )
            # A subsequent window in fresh_tether inherits both vars too.
            out_second = folder / 'second_pane.env'
            terminal_input.new_window_after(
                pane, run=tracked_run,
                command=('/bin/sh', '-c', f'env > {out_second}; sleep 5'),
            )
            second_env = self._wait_file(out_second)
            self.assertIn(f'TETHER_CDP_URL={proxy.url}', second_env)
            self.assertIn(f'PLAYWRIGHT_MCP_CDP_ENDPOINT={proxy.cdp_endpoint}', second_env)
            # Adopting a previously unmarked session via new_window_after gives the new tab both vars.
            out_adopted = folder / 'adopted_pane.env'
            unrel_pane = private.tmux('display-message', '-p', '-t', s_unrelated + ':', '#{pane_id}').stdout.strip()
            terminal_input.new_window_after(
                unrel_pane, run=tracked_run,
                command=('/bin/sh', '-c', f'env > {out_adopted}; sleep 5'),
            )
            adopted_env = self._wait_file(out_adopted)
            self.assertIn(f'TETHER_CDP_URL={proxy.url}', adopted_env)
            self.assertIn(f'PLAYWRIGHT_MCP_CDP_ENDPOINT={proxy.cdp_endpoint}', adopted_env)
            # break_out marks and syncs the broken-out session.
            broken = tmux_merge.break_out(pane, run=tracked_run)
            broken_sid = broken['session']
            self.assertEqual(
                private.tmux('display-message', '-p', '-t', broken_sid + ':', '#{@tether_session}').stdout.strip(), '1',
            )
            self.assertIn(f'TETHER_CDP_URL={proxy.url}', private.tmux('show-environment', '-t', broken_sid).stdout)
            # auto_resume._new_session on a bound server passes env via stdin and marks @tether_session.
            _, server_id = auto_resume.server_id(run=tracked_run)
            out_resumed = folder / 'resumed_pane.env'
            resumed_pane, _ = auto_resume._new_session(
                {'session': 'resumed_tether', 'folder': str(folder)},
                tracked_run, server_id,
                command=('/bin/sh', '-c', f'env > {out_resumed}; sleep 5'),
            )
            resumed_env = self._wait_file(out_resumed)
            self.assertIn(f'TETHER_CDP_URL={proxy.url}', resumed_env)
            self.assertIn(f'PLAYWRIGHT_MCP_CDP_ENDPOINT={proxy.cdp_endpoint}', resumed_env)
            self.assertEqual(
                private.tmux('display-message', '-p', '-t', resumed_pane, '#{@tether_session}').stdout.strip(), '1',
            )
            resumed_sid = private.tmux('display-message', '-p', '-t', resumed_pane, '#{session_id}').stdout.strip()

        for argv in recorded_argvs:
            self.assertFalse(any(token in str(arg) for arg in argv), f'Token leaked in tmux argv: {argv!r}')
        self.assertNotIn(token, private.tmux('show-environment', '-g').stdout)

        # 6. sync_env(clear=True) clears all Tether sessions and global env.
        proxy.sync_env(clear=True)
        for sid in (s_tether, s_project, s_unrelated, broken_sid, resumed_sid):
            s_env = private.tmux('show-environment', '-t', sid).stdout
            self.assertNotIn(token, s_env)
            self.assertNotIn('TETHER_CDP_URL=', s_env)
            self.assertNotIn('PLAYWRIGHT_MCP_CDP_ENDPOINT=', s_env)
        self.assertNotIn(token, private.tmux('show-environment', '-g').stdout)

    def test_inherited_global_and_pane_options_never_mark_unrelated_session(self):
        # B1447 r1 A1: global -g/-gw options and -gp options must never make an unrelated session count as Tether's.
        private = private_tmux(
            self, 'tcdp-a1-',
            env={'TETHER_CDP_URL': None, 'PLAYWRIGHT_MCP_CDP_ENDPOINT': None, 'ANTIGRAVITY_SOURCE_METADATA': None},
        )
        folder = Path(private.folder)
        s_tether = private.tmux('new-session', '-d', '-s', 'tether_marked', '-P', '-F', '#{session_id}', '/bin/sh').stdout.strip()
        private.tmux('set-option', '-t', s_tether, '@tether_session', '1').check_returncode()
        s_project = private.tmux('new-session', '-d', '-s', 'legacy_proj', '-P', '-F', '#{session_id}', '/bin/sh').stdout.strip()
        private.tmux('set-option', '-t', s_project, '@project', 'abcdef012345').check_returncode()
        s_pane_legacy = private.tmux('new-session', '-d', '-s', 'legacy_pane', '-P', '-F', '#{session_id}', '/bin/sh').stdout.strip()
        p_legacy = private.tmux('display-message', '-p', '-t', s_pane_legacy + ':', '#{pane_id}').stdout.strip()
        private.tmux('set-option', '-p', '-t', p_legacy, '@tether_helper', '{"kind":"test"}').check_returncode()

        # Pollute server with global session/window options AND -gp @project_rev x before creating unrelated session.
        private.tmux('set-option', '-g', '@tether_session', '1').check_returncode()
        private.tmux('set-option', '-g', '@project', 'globalproj').check_returncode()
        private.tmux('set-option', '-gw', '@project_rev', 'global_win_rev').check_returncode()
        private.tmux('set-option', '-gw', '@tether_role', 'global_role').check_returncode()
        private.tmux('set-option', '-gp', '@project_rev', 'x').check_returncode()

        s_unrelated = private.tmux('new-session', '-d', '-s', 'unrelated', '-P', '-F', '#{session_id}', '/bin/sh').stdout.strip()

        real_browser = browser.Browser(chrome_finder=Mock(return_value='/fake/chrome'))
        proxy = cdp.Proxy(real_browser, folder / 'config/agent-browser.json', env_runner=private.run)
        proxy.owner = True
        token = proxy.config['token']

        proxy.migrate_sessions()
        proxy.sync_env()

        # Tether sessions (marked + migrated @project + migrated pane-level @tether_helper) get @tether_session and env.
        for sid in (s_tether, s_project, s_pane_legacy):
            opt = private.tmux('show-options', '-t', sid, '-v', '@tether_session')
            self.assertEqual((opt.returncode, opt.stdout.strip()), (0, '1'), f'Expected @tether_session on {sid}')
            s_env = private.tmux('show-environment', '-t', sid).stdout
            self.assertIn(f'TETHER_CDP_URL={proxy.url}', s_env)
            self.assertIn(f'PLAYWRIGHT_MCP_CDP_ENDPOINT={proxy.cdp_endpoint}', s_env)

        # Unrelated session stays unmarked and gets NO browser env, despite global @tether_session and @project_rev.
        unrel_opt = private.tmux('show-options', '-t', s_unrelated, '-v', '@tether_session')
        self.assertNotEqual(unrel_opt.returncode, 0)
        unrel_env = private.tmux('show-environment', '-t', s_unrelated).stdout
        self.assertNotIn('TETHER_CDP_URL=', unrel_env)
        self.assertNotIn('PLAYWRIGHT_MCP_CDP_ENDPOINT=', unrel_env)
        self.assertNotIn(token, unrel_env)

        # Even if set-option -gp @project_rev x hits a later unrelated session after startup migration,
        # sync_env classifies ONLY by session-scoped @tether_session and never publishes to it.
        s_later = private.tmux('new-session', '-d', '-s', 'unrelated_later', '-P', '-F', '#{session_id}', '/bin/sh').stdout.strip()
        private.tmux('set-option', '-gp', '@project_rev', 'x').check_returncode()
        proxy.sync_env()
        later_env = private.tmux('show-environment', '-t', s_later).stdout
        self.assertNotIn('TETHER_CDP_URL=', later_env)
        self.assertNotIn('PLAYWRIGHT_MCP_CDP_ENDPOINT=', later_env)
        self.assertNotIn(token, later_env)


if __name__ == '__main__':
    unittest.main()

import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import base64
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, call, patch

import browser
import browser_api
import prefs_sync
import signed_access


class FakeChrome:
    """Speaks the pipe protocol (NUL-separated JSON) on a pair of os.pipe()s and records every command."""

    def __init__(self):
        self.to_chrome_r, self.to_chrome_w = os.pipe()
        self.from_chrome_r, self.from_chrome_w = os.pipe()
        self.commands = []
        self.layout_metrics = {}
        self.layout_error = None
        self.targets = ['T0']  # the hidden start-up page
        self.lock = threading.Lock()
        self.handed_out = False  # the launcher gave our Connection ends to a Browser, which closes them
        threading.Thread(target=self.serve, daemon=True).start()

    def launcher(self, chrome, profile):
        self.launched = (chrome, profile)
        self.handed_out = True
        return None, self.from_chrome_r, self.to_chrome_w

    def emit(self, message):
        with self.lock:
            if self.from_chrome_w is None:
                return
            os.write(self.from_chrome_w, json.dumps(message).encode() + b'\0')

    def serve(self):
        buffer = b''
        while True:
            chunk = os.read(self.to_chrome_r, 65536)
            if not chunk:  # the Connection closed its end: release ours (each fd is closed exactly once, by its owner)
                os.close(self.to_chrome_r)
                return
            buffer += chunk
            while b'\0' in buffer:
                raw, buffer = buffer.split(b'\0', 1)
                message = json.loads(raw)
                self.commands.append(message)
                self.reply(message)

    def reply(self, message):
        if message['method'] == 'Page.getLayoutMetrics' and self.layout_error:
            self.emit({'id': message['id'], 'error': {'code': -32000, 'message': self.layout_error}})
        else:
            self.emit({'id': message['id'], 'result': self.answer(message)})

    def answer(self, message):
        method, params = message['method'], message.get('params', {})
        if method == 'Browser.getVersion':
            return {'userAgent': 'Mozilla/5.0 HeadlessChrome/147.0.1.2 Safari/537.36'}
        if method == 'Target.getTargets':
            return {'targetInfos': [{'targetId': target, 'type': 'page', 'url': 'about:blank', 'title': ''} for target in self.targets]}
        if method == 'Target.createTarget':
            self.targets.append('T%d' % len(self.targets))
            return {'targetId': self.targets[-1]}
        if method == 'Target.createBrowserContext':
            return {'browserContextId': 'C%d' % len(self.targets)}
        if method == 'Target.attachToTarget':
            return {'sessionId': 'S-' + params['targetId']}
        if method == 'Target.getTargetInfo':
            return {'targetInfo': {'targetId': params['targetId'], 'type': 'page', 'url': 'https://b.test/', 'title': 'Title set by script'}}
        if method == 'Page.getNavigationHistory':
            return {'currentIndex': 1, 'entries': [{'id': 10}, {'id': 11}, {'id': 12}]}
        if method == 'Page.getLayoutMetrics':
            return self.layout_metrics
        return {}

    def sent(self, method):
        return [command for command in self.commands if command['method'] == method]

    def close(self):
        """End Chrome's side. The Connection reader gets EOF; a fake no Browser launched also closes the
        Connection ends itself, so serve() gets EOF. Without this each test leaks a blocked thread (B149)."""
        with self.lock:
            if self.from_chrome_w is not None:
                os.close(self.from_chrome_w)
                self.from_chrome_w = None
            if not self.handed_out:
                self.handed_out = True
                os.close(self.from_chrome_r)
                os.close(self.to_chrome_w)

    def close_browser(self, driver):
        connection = driver.conn
        try:
            driver.stop()
        finally:
            self.close()
        if connection is not None:
            # Drain the reader before another fixture can reuse its pipe descriptor.
            connection.reader.join(timeout=3)
            if connection.reader.is_alive():
                raise AssertionError('Fake Chrome reader did not exit after its peer closed')


def make(**kwargs):
    fake = FakeChrome()
    return fake, browser.Browser(launcher=fake.launcher, chrome_finder=lambda: '/fake/chrome',
                                 profile=Path('/nonexistent/profile'), **kwargs)


class UrlTests(unittest.TestCase):
    def test_settings_pages_only_with_the_signed_flag(self):
        self.assertEqual(browser.normalize_url('chrome://settings', settings=True), 'chrome://settings')
        self.assertEqual(browser.normalize_url('CHROME://settings/passwords', settings=True), 'chrome://settings/passwords')
        self.assertEqual(browser.normalize_url('chrome://settings/searchEngines?search=x', settings=True), 'chrome://settings/searchEngines?search=x')
        for text in ('chrome://settings', 'chrome://settings/'):
            with self.assertRaises(ValueError):
                browser.normalize_url(text)
        for text in ('chrome://version', 'chrome://settings-x', 'chrome://settings/../flags', 'chrome://settingsx', 'chrome://flags'):
            with self.assertRaises(ValueError, msg=text):
                browser.normalize_url(text, settings=True)

    def test_local_shortcuts(self):
        self.assertEqual(browser.normalize_url('8765'), 'http://127.0.0.1:8765')
        self.assertEqual(browser.normalize_url('localhost:8765'), 'http://127.0.0.1:8765')
        self.assertEqual(browser.normalize_url('localhost:8765/a?b=1'), 'http://127.0.0.1:8765/a?b=1')
        self.assertEqual(browser.normalize_url('127.0.0.1:3000'), 'http://127.0.0.1:3000')
        self.assertEqual(browser.normalize_url('example-host:5173'), 'http://example-host:5173')
        # MCP OAuth callbacks land on the agent's local callback server on any port.
        self.assertEqual(browser.normalize_url('http://localhost:53682/callback?code=x&state=y'), 'http://localhost:53682/callback?code=x&state=y')
        self.assertEqual(browser.normalize_url('http://127.0.0.1:1455/auth/callback'), 'http://127.0.0.1:1455/auth/callback')
        self.assertEqual(browser.normalize_url('8765/?phone'), 'http://127.0.0.1:8765/?phone')
        self.assertEqual(browser.normalize_url('http://[::1]:8080/'), 'http://[::1]:8080/')

    def test_web_addresses(self):
        self.assertEqual(browser.normalize_url('example.com'), 'https://example.com')
        self.assertEqual(browser.normalize_url('http://example.com/x'), 'http://example.com/x')
        self.assertEqual(browser.normalize_url('HTTPS://Example.com'), 'HTTPS://Example.com')
        self.assertEqual(browser.normalize_url(''), 'about:blank')
        self.assertEqual(browser.normalize_url('about:blank'), 'about:blank')

    def test_blocked_schemes(self):
        for bad in ('file:///etc/passwd', 'chrome://settings', 'javascript:alert(1)', 'JavaScript:alert(1)',
                    'data:text/html,hi', 'about:config', 'view-source:http://x', 'http://', 'http://x\n.com'):
            with self.assertRaises(ValueError, msg=bad):
                browser.normalize_url(bad)


class InputTests(unittest.TestCase):
    def test_mouse(self):
        method, params = browser.input_command({'type': 'down', 'x': 10.5, 'y': 4, 'clicks': 2})
        self.assertEqual(method, 'Input.dispatchMouseEvent')
        self.assertEqual(params['type'], 'mousePressed')
        self.assertEqual((params['button'], params['buttons'], params['clickCount']), ('left', 1, 2))
        self.assertEqual(browser.input_command({'type': 'move', 'x': 1, 'y': 2})[1]['button'], 'none')

    def test_wheel(self):
        params = browser.input_command({'type': 'wheel', 'x': 1, 'y': 2, 'dx': 0, 'dy': 120})[1]
        self.assertEqual((params['type'], params['deltaY']), ('mouseWheel', 120.0))

    def test_keys(self):
        down = browser.input_command({'type': 'keydown', 'key': 'a', 'code': 'KeyA'})[1]
        self.assertEqual((down['type'], down['text'], down['windowsVirtualKeyCode']), ('keyDown', 'a', 65))
        enter = browser.input_command({'type': 'keydown', 'key': 'Enter', 'code': 'Enter'})[1]
        self.assertEqual((enter['type'], enter['text'], enter['windowsVirtualKeyCode']), ('keyDown', '\r', 13))
        arrow = browser.input_command({'type': 'keydown', 'key': 'ArrowLeft'})[1]
        self.assertEqual((arrow['type'], arrow.get('text')), ('rawKeyDown', None))
        select = browser.input_command({'type': 'keydown', 'key': 'a', 'modifiers': 2, 'commands': ['selectAll', 'rm -rf']})[1]
        self.assertEqual((select['type'], select['commands']), ('rawKeyDown', ['selectAll']))
        self.assertEqual(browser.input_command({'type': 'keyup', 'key': 'a'})[1]['type'], 'keyUp')

    def test_key_virtual_codes(self):
        cases = [('.', 'Period', 190), (',', 'Comma', 188), ('/', 'Slash', 191), (';', 'Semicolon', 186),
                 ('-', 'Minus', 189), ('=', 'Equal', 187), ("'", 'Quote', 222), ('[', 'BracketLeft', 219),
                 (']', 'BracketRight', 221), ('\\', 'Backslash', 220), ('`', 'Backquote', 192)]
        for key, code, expected in cases:
            with self.subTest(key=key, code=code):
                down = browser.input_command({'type': 'keydown', 'key': key, 'code': code})[1]
                self.assertEqual(down['text'], key)
                self.assertEqual(down['windowsVirtualKeyCode'], expected)
                self.assertNotIn(down['windowsVirtualKeyCode'], (*range(33, 41), 45, 46))
        for key, code, modifiers, expected in [('>', 'Period', 8, 190), ('#', 'Digit3', 8, 51),
                                                ('(', 'Digit9', 0, 57), ('.', '', 0, 190),
                                                ('é', '', 0, 0), ('a', 'KeyA', 0, 65)]:
            with self.subTest(key=key, code=code, modifiers=modifiers):
                event = {'type': 'keydown', 'key': key, 'modifiers': modifiers}
                if code:
                    event['code'] = code
                down = browser.input_command(event)[1]
                self.assertEqual((down['text'], down['windowsVirtualKeyCode']), (key, expected))

    def test_text_and_bad_input(self):
        self.assertEqual(browser.input_command({'type': 'text', 'text': 'héllo'}), ('Input.insertText', {'text': 'héllo'}))
        for bad in ({'type': 'down', 'x': 'a', 'y': 1}, {'type': 'eval'}, {'type': 'keydown'}, {'type': 'text', 'text': ''}, 'x',
                    {'type': 'down', 'x': True, 'y': 1}):
            with self.assertRaises(ValueError):
                browser.input_command(bad)


class LaunchTests(unittest.TestCase):
    def test_launch_passes_the_synced_time_zone_to_chromium(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'TZ': 'Etc/UTC'}), \
                patch.object(prefs_sync, 'FILE', Path(folder) / 'prefs.json'), \
                patch.object(browser.os, 'posix_spawn', return_value=321) as spawn:
            prefs_sync.save({'timeZone': 'America/Los_Angeles'})
            _, read_fd, write_fd = browser.launch('/fixture/chrome', Path(folder) / 'profile')
            os.close(read_fd)
            os.close(write_fd)
            self.assertEqual(spawn.call_args.args[2]['TZ'], 'America/Los_Angeles')
            self.assertEqual(os.environ['TZ'], 'Etc/UTC')

    def test_stderr_defaults_to_devnull(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ), \
                patch.object(browser.os, 'posix_spawn', return_value=321) as spawn:
            os.environ.pop('TETHER_CHROME_STDERR', None)
            _, read_fd, write_fd = browser.launch('/fixture/chrome', Path(folder) / 'profile')
            os.close(read_fd)
            os.close(write_fd)
        self.assertIn((os.POSIX_SPAWN_OPEN, 2, os.devnull, os.O_WRONLY, 0), spawn.call_args.kwargs['file_actions'])

    def test_stderr_capture_keeps_one_file_per_launch(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            chrome = root / 'chrome'
            chrome.write_text('#!/bin/sh\nprintf "%s\\n" "$$" >&2\nread _ <&3 || :\n')  # stay alive until the pipe closes
            chrome.chmod(0o700)
            profile = root / 'profile'
            logs = root / 'logs' / 'stderr'
            expected = []
            with patch.dict(os.environ, {'TETHER_CHROME_STDERR': str(logs)}):
                for _ in range(2):
                    pid, read_fd, write_fd = browser.launch(str(chrome), profile)
                    try:
                        self.assertEqual(os.getpgid(pid), pid)  # _reap() signals this group
                    finally:
                        os.close(read_fd)
                        os.close(write_fd)
                        ended = os.waitpid(pid, 0)
                    self.assertEqual(ended, (pid, 0))
                    expected.append(f'{pid}\n')
            self.assertCountEqual([path.read_text() for path in logs.iterdir()], expected)


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeChrome()
        self.fake.reply = Mock()  # these tests control when Chrome sends each reply
        self.closed = threading.Event()
        self.on_event = Mock()
        _, read_fd, write_fd = self.fake.launcher(None, None)
        self.conn = browser.Connection(read_fd, write_fd, self.on_event, self.closed.set)

    def tearDown(self):
        self.fake.close()
        self.assertTrue(self.closed.wait(2))
        self.conn.reader.join(2)
        self.assertFalse(self.conn.reader.is_alive())

    def test_a_stopped_connection_never_reads_a_later_pipe(self):  # B792
        from_chrome_r, from_chrome_w = os.pipe()
        to_chrome_r, to_chrome_w = os.pipe()
        busy, release = threading.Event(), threading.Event()
        conn = browser.Connection(from_chrome_r, to_chrome_w, lambda *_: (busy.set(), release.wait(5)))
        os.write(from_chrome_w, b'{"method": "x"}\0')
        self.assertTrue(busy.wait(5))  # the reader handles an event; it is not inside os.read
        conn._shut()
        later_r, later_w = os.pipe()  # the next browser: it must not get a number the old reader still reads
        for fd in (to_chrome_r, later_r, later_w):
            self.addCleanup(os.close, fd)
        os.write(later_w, b'reply')
        os.close(from_chrome_w)  # the old browser ends: a reader that still waits gets end of file
        release.set()
        conn.reader.join(5)
        self.assertFalse(conn.reader.is_alive())
        os.set_blocking(later_r, False)
        self.assertEqual(os.read(later_r, 100), b'reply')

    def test_call_fails_promptly_when_its_session_detaches(self):
        received = threading.Event()
        finished = threading.Event()
        self.fake.reply.side_effect = lambda _message: received.set()
        errors = []

        def run_call():
            try:
                self.conn.call('Page.enable', session='S-X', timeout=30)
            except browser.BrowserError as error:
                errors.append(str(error))
            finally:
                finished.set()

        caller = threading.Thread(target=run_call, daemon=True)
        self.addCleanup(caller.join, 2)
        caller.start()
        self.assertTrue(received.wait(2))
        self.fake.emit({'method': 'Target.detachedFromTarget', 'params': {'sessionId': 'S-X', 'targetId': 'TX'}})
        self.assertTrue(finished.wait(2), 'The pending call did not finish after its session detached')
        self.assertEqual(errors, ['Session with given id not found.'])
        self.assertEqual(self.conn.pending_sessions, {})

    def test_nested_detach_fails_all_child_commands_before_event_handlers(self):
        callbacks = Mock()
        self.conn.register_sink('parent', callbacks.sink)
        self.on_event.side_effect = callbacks.event
        child = self.conn.forward({'method': 'Runtime.evaluate', 'sessionId': 'child'}, callbacks.first)
        second = self.conn.forward({'method': 'Page.enable', 'sessionId': 'child'}, callbacks.second)
        parent = self.conn.forward({'method': 'Runtime.evaluate', 'sessionId': 'parent'}, callbacks.parent)
        root = self.conn.forward({'method': 'Browser.getVersion'}, callbacks.root)
        finished = threading.Event()
        barrier = self.conn.forward({'method': 'Browser.getVersion'}, lambda _reply: finished.set())

        event = {'method': 'Target.detachedFromTarget', 'sessionId': 'parent', 'params': {'sessionId': 'child'}}
        parent_reply = {'id': parent, 'result': {'value': 1}}
        root_reply = {'id': root, 'result': {}}
        for message in (event, {'id': child, 'result': {}}, {'id': second, 'result': {}},
                        parent_reply, root_reply, {'id': barrier, 'result': {}}):
            self.fake.emit(message)
        self.assertTrue(finished.wait(2))

        error = {'code': -32001, 'message': 'Session with given id not found.'}
        self.assertCountEqual(callbacks.mock_calls[:2], [
            call.first({'id': child, 'error': error}),
            call.second({'id': second, 'error': error}),
        ])
        self.assertEqual(callbacks.mock_calls[2:], [
            call.sink(event),
            call.event(event['method'], event['params'], 'parent'),
            call.parent(parent_reply),
            call.root(root_reply),
        ])
        self.assertEqual(self.conn.pending_sessions, {})
        self.assertEqual(self.conn.waiting, {})

    def test_timeout_and_write_error_clear_pending_sessions(self):
        with self.assertRaisesRegex(browser.BrowserError, 'The browser did not answer'):
            self.conn.call('Page.enable', session='timeout', timeout=0)
        self.assertEqual(self.conn.pending_sessions, {})
        with patch('browser.os.write', side_effect=OSError):
            with self.assertRaisesRegex(browser.BrowserError, 'The browser stopped'):
                self.conn.forward({'method': 'Page.enable', 'sessionId': 'write-error'}, Mock())
        self.assertEqual(self.conn.pending_sessions, {})
        self.assertEqual(self.conn.waiting, {})

    def test_write_error_after_detach_answers_the_command_once(self):
        reply = Mock()

        def detach_then_fail(_fd, _data):
            self.conn._fail_detached('S-X')  # the reader handles the detach while this write is blocked
            raise OSError

        with patch('browser.os.write', side_effect=detach_then_fail):
            ident = self.conn.forward({'method': 'Target.createTarget', 'sessionId': 'S-X'}, reply)
        reply.assert_called_once_with({'id': ident, 'error': {'code': -32001, 'message': 'Session with given id not found.'}})
        self.assertEqual(self.conn.pending_sessions, {})
        self.assertEqual(self.conn.waiting, {})

    def test_eof_fails_pending_commands_while_a_writer_holds_the_lock(self):
        reply = Mock()
        ident = self.conn.forward({'method': 'Page.enable', 'sessionId': 'closing'}, reply)
        with self.conn.lock:  # a writer blocked in os.write holds this lock
            self.fake.close()
            self.conn.reader.join(2)
            self.assertFalse(self.conn.reader.is_alive(), 'The reader waited on the writer lock at EOF')
            self.assertTrue(self.conn.closed)
            reply.assert_called_once_with({'id': ident, 'error': {'code': -32000, 'message': 'The browser stopped.'}})
            self.assertFalse(self.closed.is_set(), 'The descriptors closed under a writer that was still in os.write')
        self.assertTrue(self.closed.wait(2))
        self.assertEqual(self.conn.pending_sessions, {})
        self.assertEqual(self.conn.waiting, {})


class FakePipeTests(unittest.TestCase):
    def setUp(self):
        self.fake, self.browser = make()

    def tearDown(self):
        self.fake.close_browser(self.browser)

    def test_lazy_start_adopts_first_tab_and_sets_desktop(self):
        self.assertEqual(self.fake.commands, [])
        state = self.browser.list_tabs()
        self.assertEqual([tab['id'] for tab in state['tabs']], ['T1'])
        attach = self.fake.sent('Target.attachToTarget')[0]
        self.assertEqual(attach['params'], {'targetId': 'T1', 'flatten': True})
        self.assertEqual(self.fake.sent('Browser.setDownloadBehavior')[0]['params'], {'behavior': 'deny'})
        agent = self.fake.sent('Emulation.setUserAgentOverride')[0]
        self.assertEqual(agent['sessionId'], 'S-T1')
        self.assertNotIn('Headless', agent['params']['userAgent'])

    def test_navigate_validates_and_uses_session(self):
        self.browser.list_tabs()
        self.browser.navigate('T1', '8765')
        self.assertEqual(self.fake.sent('Page.navigate')[-1], {'id': self.fake.sent('Page.navigate')[-1]['id'], 'method': 'Page.navigate',
                                                               'params': {'url': 'http://127.0.0.1:8765'}, 'sessionId': 'S-T1'})
        with self.assertRaises(ValueError):
            self.browser.navigate('T1', 'file:///etc/passwd')
        with self.assertRaises(browser.BrowserError):
            self.browser.navigate('nope', 'example.com')

    def test_history_back_and_forward(self):
        self.browser.list_tabs()
        self.browser.history('T1', 'back')
        self.browser.history('T1', 'forward')
        self.assertEqual([command['params']['entryId'] for command in self.fake.sent('Page.navigateToHistoryEntry')], [10, 12])
        self.assertEqual(self.browser.nav_state('T1'), {'back': True, 'forward': True})

    def test_new_and_close_tab(self):
        self.browser.list_tabs()
        row = self.browser.new_tab('localhost:3000')
        self.assertEqual(row['id'], 'T2')
        state = self.browser.close_tab('T2')
        self.assertEqual([tab['id'] for tab in state['tabs']], ['T1'])
        self.assertEqual(self.fake.sent('Target.closeTarget')[-1]['params'], {'targetId': 'T2'})

    def test_first_tab_is_private_and_start_page_stays_hidden(self):
        state = self.browser.list_tabs()
        self.assertEqual([(tab['id'], tab['mode']) for tab in state['tabs']], [('T1', 'private')])
        self.assertEqual(self.fake.sent('Target.createBrowserContext')[0]['params'], {'disposeOnDetach': True})
        self.assertEqual(self.fake.sent('Target.createTarget')[0]['params'], {'url': 'about:blank', 'browserContextId': 'C1'})
        self.assertNotIn('T0', self.browser.tabs)

    def test_saved_tab_uses_profile_and_private_close_disposes_context(self):
        self.browser.list_tabs()
        saved = self.browser.new_tab('example.com', 'saved')
        self.assertEqual(saved['mode'], 'saved')
        self.assertNotIn('browserContextId', self.fake.sent('Target.createTarget')[-1]['params'])
        with self.assertRaises(ValueError):
            self.browser.new_tab('', 'incognito')
        self.browser.close_tab('T1')
        deadline = time.time() + 2
        while not self.fake.sent('Target.disposeBrowserContext') and time.time() < deadline:
            time.sleep(.01)
        self.assertEqual(self.fake.sent('Target.disposeBrowserContext')[0]['params'], {'browserContextId': 'C1'})

    def test_popup_keeps_opener_mode(self):
        self.browser.list_tabs()
        self.fake.emit({'method': 'Target.targetCreated', 'params': {'targetInfo': {
            'targetId': 'P1', 'type': 'page', 'openerId': 'T1', 'browserContextId': 'C1', 'url': 'https://a.test/'}}})
        deadline = time.time() + 2
        while 'P1' not in self.browser.tabs and time.time() < deadline:
            time.sleep(.01)
        self.assertEqual((self.browser.tabs['P1'].mode, self.browser.tabs['P1'].context), ('private', 'C1'))

    def test_popup_and_openerless_page_are_adopted_over_the_cap(self):
        self.browser.list_tabs()
        for _ in range(browser.MAX_TABS - 1):
            self.browser.new_tab()
        with self.assertRaisesRegex(browser.BrowserError, 'limit is 12'):
            self.browser.new_tab()
        conn = self.browser.conn
        self.browser._adopt_popup(conn, {'targetId': 'P1', 'type': 'page', 'openerId': 'T1', 'browserContextId': 'C1'})
        state = self.browser.state()
        self.assertEqual(len(state['tabs']), 13)
        self.assertEqual(state['front'], 'P1')
        self.assertEqual(state['tabs'][-1]['opener'], 'T1')
        self.assertEqual(self.browser.close_tab('P1')['front'], 'T1')
        with patch.object(self.browser, '_read_front', return_value='P2'):
            self.browser._adopt_popup(conn, {'targetId': 'P2', 'type': 'page'})
        state = self.browser.state()
        self.assertEqual(state['front'], 'P2')
        self.assertIsNone(state['tabs'][-1]['opener'])
        def focus_reply(message):
            return {
                'Page.getFrameTree': {'frameTree': {'frame': {'id': 'root'}}},
                'Page.createIsolatedWorld': {'executionContextId': 1},
                'Runtime.evaluate': {'result': {'value': message.get('sessionId') == 'S-T2'}},
            }.get(message['method'], {})

        with patch.object(self.fake, 'answer', side_effect=focus_reply):
            self.assertEqual(self.browser.close_tab('P2')['front'], 'T2')
        self.browser.show('T1')
        self.assertEqual(self.browser.state()['front'], 'T1')

    def test_front_reader_never_runs_in_agent_pages(self):
        self.browser.list_tabs()
        with self.browser.lock:
            self.browser._adopt('A1', {'targetId': 'A1', 'type': 'page'}, 'agent', 'AC', {'pane': '%1'})

        def agent_has_focus(message):
            return {
                'Page.getFrameTree': {'frameTree': {'frame': {'id': 'root'}}},
                'Page.createIsolatedWorld': {'executionContextId': 1},
                'Runtime.evaluate': {'result': {'value': message.get('sessionId') == 'S-A1'}},
            }.get(message['method'], {})

        with patch.object(self.fake, 'answer', side_effect=agent_has_focus):
            self.assertIsNone(self.browser._read_front(self.browser.tabs['A1']))
        probed = {command.get('sessionId') for command in self.fake.sent('Page.createIsolatedWorld')}
        self.assertEqual(probed, {'S-T1'})

    def test_close_with_ambiguous_focus_keeps_opener_or_leaves_front_unset(self):
        self.browser.list_tabs()
        self.browser.new_tab()
        third = self.browser.new_tab()['id']
        answer = self.fake.answer

        def all_focused(message):
            return {
                'Page.getFrameTree': {'frameTree': {'frame': {'id': 'root'}}},
                'Page.createIsolatedWorld': {'executionContextId': 1},
                'Runtime.evaluate': {'result': {'value': True}},
            }.get(message['method']) or answer(message)

        with patch.object(self.fake, 'answer', side_effect=all_focused):
            self.browser._adopt_popup(self.browser.conn, {'targetId': 'P1', 'type': 'page', 'openerId': 'T2'})
            self.assertEqual(self.browser.front, 'P1')
            self.assertEqual(self.browser.close_tab('P1')['front'], 'T2')
            self.browser.show(third)
            self.assertIsNone(self.browser.close_tab(third)['front'])
        self.assertEqual([call['sessionId'] for call in self.fake.sent('Runtime.evaluate')[-2:]], ['S-T1', 'S-T2'])

    def test_signed_grant_popup_stays_agent_owned_in_both_adoption_orders(self):
        fake, real = make(signed=True)
        self.addCleanup(fake.close_browser, real)
        access = signed_access.Access(real, lambda *args: None, clock=lambda: 0)
        real.list_tabs()
        opener = real.new_tab()['id']
        grant = signed_access.Grant({'id': 'grant', 'pane': '%1', 'agent': 'codex', 'reason': 'test'}, opener, 5, 0)
        grant.timer = Mock()
        with real.lock, access.lock:
            access.grants['grant'] = grant
            access._mark(grant, real.tabs[opener])
        real.show('T1')
        adopt = access.adopt
        new_thread = threading.Thread
        answer = fake.answer

        def popup_focused(message):
            return {
                'Page.getFrameTree': {'frameTree': {'frame': {'id': 'root'}}},
                'Page.createIsolatedWorld': {'executionContextId': 1},
                'Runtime.evaluate': {'result': {'value': message.get('sessionId') in ('S-P1', 'S-P2')}},
            }.get(message['method']) or answer(message)

        fake.answer = popup_focused

        for grant_first, target in ((True, 'P1'), (False, 'P2')):
            with self.subTest(grant_first=grant_first):
                info = {'targetId': target, 'type': 'page', 'openerId': opener}
                started, proceed, finished = threading.Event(), threading.Event(), threading.Event()

                def adopt_grant(*args):
                    started.set()
                    try:
                        if proceed.wait(2):
                            adopt(*args)
                    finally:
                        finished.set()

                with patch.object(access, 'adopt', adopt_grant), \
                        patch('browser.threading.Thread', wraps=new_thread) as thread:
                    try:
                        with real.lock:
                            fake.emit({'method': 'Target.targetCreated', 'params': {'targetInfo': info}})
                            # The pipe handles the event before this reply, even while Browser.lock is held.
                            real.conn.call('Browser.getVersion', timeout=2)
                            self.assertTrue(started.wait(1))
                        if grant_first:
                            proceed.set()
                            self.assertTrue(finished.wait(1))
                        # Exercise the second guard as if another worker was already queued.
                        real._adopt_popup(real.conn, info)
                    finally:
                        proceed.set()
                        self.assertTrue(finished.wait(2))
                    self.assertEqual([call.kwargs['target'] for call in thread.call_args_list], [adopt_grant])
                self.assertEqual(real.tabs[target].mode, 'agent')
                self.assertIs(real.tabs[target].agent_client, grant)
                self.assertEqual(real.front, 'T1')
                for method in ('Page.createIsolatedWorld', 'Runtime.evaluate'):
                    self.assertNotIn('S-' + target, [call.get('sessionId') for call in fake.sent(method)])

    @patch('browser.POPUP_WAIT', 30)
    def test_popup_wait_returns_immediately_for_an_older_version(self):
        self.browser._bump_popup()
        finished = threading.Event()

        def wait():
            self.browser.wait_for_popup_change(self.browser.popup_version - 1)
            finished.set()

        worker = threading.Thread(target=wait, daemon=True)
        worker.start()
        try:
            self.assertTrue(finished.wait(1))
        finally:
            self.browser._bump_popup()
            worker.join(2)

    @patch('browser.POPUP_WAIT', 30)
    def test_popup_wait_wakes_on_bump(self):
        waiting, finished = threading.Event(), threading.Event()
        version = self.browser.popup_version
        wait_for = self.browser.popup_changed.wait_for

        def observe(*args, **kwargs):
            waiting.set()
            return wait_for(*args, **kwargs)

        def wait():
            self.browser.wait_for_popup_change(version)
            finished.set()

        worker = threading.Thread(target=wait, daemon=True)
        with patch.object(self.browser.popup_changed, 'wait_for', side_effect=observe) as condition_wait:
            worker.start()
            try:
                self.assertTrue(waiting.wait(1))
                with self.browser.popup_changed:
                    self.assertFalse(finished.is_set())
                    self.browser._bump_popup()
                self.assertTrue(finished.wait(1))
                self.assertEqual(condition_wait.call_args.kwargs['timeout'], 30)
            finally:
                self.browser._bump_popup()
                worker.join(2)

    def test_discovery_excludes_hidden_and_non_page_targets_and_does_not_attach_own_tabs_twice(self):
        self.browser.list_tabs()
        worker = Mock()
        with patch('browser.threading.Thread', worker):
            for info in ({'targetId': 'T0', 'type': 'page'},
                         {'targetId': 'prerender', 'type': 'page', 'subtype': 'prerender'},
                         {'targetId': 'iframe', 'type': 'iframe'}):
                self.browser._event('Target.targetCreated', {'targetInfo': info}, None)
        worker.assert_not_called()
        # Simulate a discovery event before the createTarget reply is back. Observe the
        # worker finishing after the create lock is released instead of waiting by time.
        finished = threading.Event()
        create = self.fake.answer
        adopt = self.browser._adopt_popup

        def answer(message):
            result = create(message)
            if message['method'] == 'Target.createTarget':
                self.fake.emit({'method': 'Target.targetCreated',
                                'params': {'targetInfo': {'targetId': result['targetId'], 'type': 'page'}}})
            return result

        def observe(*args):
            try:
                adopt(*args)
            finally:
                finished.set()

        with patch.object(self.fake, 'answer', side_effect=answer), patch.object(self.browser, '_adopt_popup', observe):
            row = self.browser.new_tab()
            self.assertTrue(finished.wait(2))
        self.assertEqual([command['params']['targetId'] for command in self.fake.sent('Target.attachToTarget')],
                         ['T1', row['id']])

    @patch('browser.threading.Timer')
    def test_popup_grace_navigation_and_a_filtered_target_clear_the_flag(self, timer):
        self.browser.list_tabs()
        tab = self.browser.tab('T1')
        clock = self.browser.clock = Mock(return_value=10)
        version = self.browser.version
        self.browser._event('Page.windowOpen', {'userGesture': False}, tab.session)
        self.assertEqual(timer.call_args.args[:2], (1.5, self.browser._expire_popup_attempts))
        self.assertEqual(list(tab.popup_attempts), [(10, False)])
        clock.return_value = 11.49
        self.browser._expire_popup_attempts(tab)
        self.assertIsNone(tab.row()['blocked_popup_at'])
        clock.return_value = 11.5
        with patch('browser.time.time_ns', return_value=1760000000123456789):
            self.browser._expire_popup_attempts(tab)
        self.assertEqual(self.browser.state()['tabs'][0]['blocked_popup_at'], 1760000000123)
        self.assertGreater(self.browser.version, version)
        self.browser._event('Page.frameNavigated', {'frame': {'id': 'child', 'parentId': 'top'}}, tab.session)
        self.assertIsNotNone(tab.blocked_popup_at)
        version = self.browser.version
        self.browser._event('Page.frameNavigated', {'frame': {'id': 'top'}}, tab.session)
        self.assertIsNone(tab.blocked_popup_at)
        self.assertGreater(self.browser.version, version)
        self.browser._event('Page.windowOpen', {'userGesture': False}, tab.session)
        clock.return_value = 13
        self.browser._expire_popup_attempts(tab)
        self.assertIsNotNone(tab.blocked_popup_at)
        version = self.browser.version
        self.browser.agent_proxy = Mock()
        with patch('browser.threading.Thread') as worker:
            self.browser._event('Target.targetCreated', {'targetInfo': {
                'targetId': 'agent', 'type': 'page', 'openerId': 'T1', 'browserContextId': 'agent-context'}}, None)
            self.assertIsNone(tab.blocked_popup_at)  # cleared even when the reader filters the context
        self.browser.agent_proxy.owns_context.assert_called_once_with('agent-context')
        worker.assert_not_called()
        self.assertNotIn('agent', self.browser.tabs)
        self.assertGreater(self.browser.version, version)

    @patch('browser.threading.Timer')
    def test_popup_events_match_in_both_orders_and_are_consumed_once(self, _timer):
        self.browser.list_tabs()
        tab = self.browser.tab('T1')
        clock = self.browser.clock = Mock(return_value=100)
        created = {'targetInfo': {'type': 'page', 'targetId': 'P1', 'openerId': 'T1', 'subtype': 'prerender'}}
        for event_order in (
            [('Target.targetCreated', created, None), ('Page.windowOpen', {'userGesture': True}, tab.session)],
            [('Page.windowOpen', {'userGesture': True}, tab.session), ('Target.targetCreated', created, None)],
        ):
            for event in event_order:
                self.browser._event(*event)
            clock.return_value += 1.5
            self.browser._expire_popup_attempts(tab)
            self.assertIsNone(tab.blocked_popup_at)
        self.browser._event('Page.windowOpen', {'userGesture': True}, tab.session)
        self.browser._event('Page.windowOpen', {'userGesture': False}, tab.session)
        self.browser._event('Target.targetCreated', created, None)
        clock.return_value += 1.5
        self.browser._expire_popup_attempts(tab)
        self.assertIsNotNone(tab.blocked_popup_at)
        self.browser.close_tab(tab.target)
        self.browser._expire_popup_attempts(tab)
        self.assertIsNone(tab.blocked_popup_at)

    def test_heal_applies_the_device_again_when_frames_lose_it(self):
        self.browser.list_tabs()
        self.browser.set_device('T1', 'pixel')
        tab = self.browser.watch('T1', 640, 768)
        sent = len(self.fake.sent('Emulation.setDeviceMetricsOverride'))
        self.assertTrue(self.browser.heal(tab, (1, {'deviceWidth': 412, 'deviceHeight': 915}, 'x', 3)))
        self.assertFalse(self.browser.heal(tab, (2, {'deviceWidth': 1280, 'deviceHeight': 657}, 'x', 3)))
        self.assertEqual(len(self.fake.sent('Emulation.setDeviceMetricsOverride')), sent + 1)
        self.assertEqual(self.fake.sent('Emulation.setDeviceMetricsOverride')[-1]['params']['width'], 412)
        self.assertFalse(self.browser.heal(tab, (3, {'deviceWidth': 1280, 'deviceHeight': 657}, 'x', 3)))  # once a second
        self.assertEqual(len(self.fake.sent('Emulation.setDeviceMetricsOverride')), sent + 1)
        self.browser.unwatch(tab)

    def test_phone_tab_turns_a_press_into_touch(self):
        self.browser.list_tabs()
        self.browser.set_device('T1', 'pixel')
        self.browser.input('T1', [{'type': 'move', 'x': 5, 'y': 6, 'buttons': 0}, {'type': 'down', 'x': 10, 'y': 20, 'button': 'left'},
                                  {'type': 'move', 'x': 12, 'y': 30, 'buttons': 1, 'button': 'left'}, {'type': 'up', 'x': 12, 'y': 30, 'button': 'left'},
                                  {'type': 'wheel', 'x': 1, 'y': 1, 'dx': 0, 'dy': 50}])
        touches = [(command['params']['type'], command['params']['touchPoints']) for command in self.fake.sent('Input.dispatchTouchEvent')]
        self.assertEqual(touches, [('touchStart', [{'x': 10, 'y': 20}]), ('touchMove', [{'x': 12, 'y': 30}]), ('touchEnd', [])])
        self.assertEqual([command['params']['type'] for command in self.fake.sent('Input.dispatchMouseEvent')], ['mouseWheel'])
        self.assertFalse(self.fake.sent('Emulation.setEmitTouchEventsForMouse')[-1]['params']['enabled'])

    def test_input_scales_wheel_points_once_per_batch(self):
        self.browser.list_tabs()
        wheel = {'type': 'wheel', 'x': 21, 'y': 42, 'dx': -9, 'dy': 120, 'modifiers': 8}
        cases = ((2, 1, 10.5, 21), (1.5, 1, 14, 28), (1, 1, 21, 42),
                 (1, 1.5, 14, 28), (2, 1.5, 7, 14), (2, 'bad zoom', 10.5, 21))
        for count, (scale, zoom, x, y) in enumerate(cases, 1):
            with self.subTest(scale=scale, zoom=zoom):
                self.fake.layout_metrics = {'cssVisualViewport': {
                    'scale': scale, 'zoom': zoom, 'offsetX': 24, 'offsetY': 45}}
                self.browser.input('T1', [wheel, wheel])
                params = {'type': 'mouseWheel', 'x': x, 'y': y, 'deltaX': -9, 'deltaY': 120, 'modifiers': 8}
                sent = self.fake.sent('Input.dispatchMouseEvent')
                self.assertEqual([command['params'] for command in sent[-2:]], [params, params])
                metrics = self.fake.sent('Page.getLayoutMetrics')
                self.assertEqual([command['sessionId'] for command in metrics], ['S-T1'] * count)
                self.assertLess(self.fake.commands.index(metrics[-1]), self.fake.commands.index(sent[-2]))

    def test_input_scales_mouse_and_touch_points(self):
        self.browser.list_tabs()
        self.fake.layout_metrics = {'cssVisualViewport': {'scale': 2}}
        events = [{'type': 'down', 'x': 20, 'y': 40},
                  {'type': 'move', 'x': 24, 'y': 44, 'buttons': 1},
                  {'type': 'up', 'x': 24, 'y': 44}]
        self.browser.input('T1', events)
        mouse = [command['params'] for command in self.fake.sent('Input.dispatchMouseEvent')]
        self.assertEqual([(p['type'], p['x'], p['y']) for p in mouse],
                         [('mousePressed', 10, 20), ('mouseMoved', 12, 22), ('mouseReleased', 12, 22)])
        self.browser.set_device('T1', 'pixel')
        self.browser.input('T1', events)
        touch = [command['params'] for command in self.fake.sent('Input.dispatchTouchEvent')]
        self.assertEqual([(p['type'], p['touchPoints']) for p in touch],
                         [('touchStart', [{'x': 10, 'y': 20}]), ('touchMove', [{'x': 12, 'y': 22}]), ('touchEnd', [])])

    def test_input_key_and_text_only_do_not_query_layout(self):
        self.browser.list_tabs()
        start = len(self.fake.commands)
        self.browser.input('T1', [{'type': 'keydown', 'key': 'Enter'}, {'type': 'text', 'text': 'hi'}])
        methods = [command['method'] for command in self.fake.commands[start:]]
        self.assertEqual(methods, ['Input.dispatchKeyEvent', 'Input.insertText'])

    def test_input_defaults_missing_or_invalid_scale_to_one(self):
        self.browser.list_tabs()
        wheel = {'type': 'wheel', 'x': 10, 'y': 20, 'dx': 9, 'dy': 30}
        cases = [{}, {'cssVisualViewport': {}}, {'cssVisualViewport': None}]
        cases.extend({'cssVisualViewport': {'scale': scale}}
                     for scale in (None, 0, -2, True, '2', [], float('nan'), float('inf'), 10 ** 400))
        for index, metrics in enumerate(cases, 1):
            with self.subTest(metrics=metrics):
                self.fake.layout_metrics = metrics
                self.browser.input('T1', [wheel])
                self.assertEqual(self.fake.sent('Input.dispatchMouseEvent')[-1]['params'],
                                 browser.input_command(wheel)[1])
                self.assertEqual(len(self.fake.sent('Page.getLayoutMetrics')), index)

    def test_input_batches_wait_for_the_same_tab_only(self):
        self.browser.list_tabs()
        tab = self.browser.tab('T1')
        other = self.browser.tab(self.browser.new_tab()['id'])
        lookup_received, resume = threading.Event(), threading.Event()
        release_reached, other_done = threading.Event(), threading.Event()
        errors = []
        reply = self.fake.reply
        lock = getattr(tab, 'input_lock', None)  # absent on the baseline that allows the release through

        class ObservedLock:
            def __enter__(self):
                if lock.locked():
                    release_reached.set()
                lock.acquire()

            def __exit__(self, *exc):
                lock.release()

        def reply_after_pause(message):
            if resume.wait(5):
                reply(message)

        def pause_first_lookup(message):
            nonlocal deferred_reply
            if (message['method'] == 'Page.getLayoutMetrics' and message['sessionId'] == tab.session
                    and not lookup_received.is_set()):
                deferred_reply = threading.Thread(target=reply_after_pause, args=(message,))
                deferred_reply.start()
                lookup_received.set()
            else:
                reply(message)

        def send(target, kind, finished=None):
            try:
                self.browser.input(target, [{'type': kind, 'x': 10, 'y': 20}])
            except Exception as exc:
                errors.append(exc)
            finally:
                if finished is not None:
                    finished.set()

        deferred_reply = None
        press = threading.Thread(target=send, args=(tab.target, 'down'))
        release = threading.Thread(target=send, args=(tab.target, 'up', release_reached))
        other_press = threading.Thread(target=send, args=(other.target, 'down', other_done))
        with patch.object(self.fake, 'reply', pause_first_lookup), \
                patch.object(tab, 'input_lock', ObservedLock(), create=True):
            try:
                press.start()
                self.assertTrue(lookup_received.wait(2), 'first tab did not ask for layout')
                release.start()
                self.assertTrue(release_reached.wait(2), 'release did not reach the lock or complete')
                other_press.start()
                self.assertTrue(other_done.wait(2), 'other tab waited for the first tab')
                self.assertEqual([command['params']['type'] for command in self.fake.sent('Input.dispatchMouseEvent')
                                  if command['sessionId'] == other.session], ['mousePressed'])
            finally:
                resume.set()
                workers = [worker for worker in (deferred_reply, press, release, other_press)
                           if worker is not None and worker.ident is not None]
                for worker in workers:
                    worker.join(5)
                self.assertFalse([worker.name for worker in workers if worker.is_alive()])
        self.assertEqual(errors, [])
        self.assertEqual([command['params']['type'] for command in self.fake.sent('Input.dispatchMouseEvent')
                          if command['sessionId'] == tab.session], ['mousePressed', 'mouseReleased'])

    def test_input_layout_error_sends_only_releases_with_last_scale(self):
        self.browser.list_tabs()
        self.fake.layout_metrics = {'cssVisualViewport': {'scale': 2, 'zoom': 1.5}}
        self.browser.input('T1', [{'type': 'down', 'x': 30, 'y': 60}, {'type': 'keydown', 'key': 'Enter'}])
        start = len(self.fake.commands)
        self.fake.layout_error = 'layout failed'
        with self.assertRaisesRegex(browser.BrowserError, '^layout failed$'):
            self.browser.input('T1', [{'type': 'up', 'x': 33, 'y': 63}, {'type': 'keyup', 'key': 'Enter'},
                                      {'type': 'move', 'x': 36, 'y': 66}, {'type': 'keydown', 'key': 'Escape'}])
        sent = self.fake.commands[start:]
        self.assertEqual([(command['sessionId'], command['method'], command['params'].get('type')) for command in sent],
                         [('S-T1', 'Page.getLayoutMetrics', None), ('S-T1', 'Input.dispatchMouseEvent', 'mouseReleased'),
                          ('S-T1', 'Input.dispatchKeyEvent', 'keyUp')])
        self.assertEqual((sent[1]['params']['x'], sent[1]['params']['y']), (11, 21))
        self.assertEqual(sent[2]['params']['key'], 'Enter')

    def test_input_layout_error_reports_original_error_and_attempts_all_releases(self):
        self.browser.list_tabs()
        self.fake.layout_error = 'layout failed'
        reply = self.fake.reply

        def fail_mouse_release(message):
            if message['method'] == 'Input.dispatchMouseEvent':
                self.fake.emit({'id': message['id'], 'error': {'code': -32000, 'message': 'release refused'}})
            else:
                reply(message)

        with patch.object(self.fake, 'reply', fail_mouse_release):
            with self.assertRaisesRegex(browser.BrowserError, '^layout failed$'):
                self.browser.input('T1', [{'type': 'up', 'x': 33, 'y': 63}, {'type': 'keyup', 'key': 'Enter'}])
        release, = self.fake.sent('Input.dispatchMouseEvent')
        self.assertEqual((release['params']['x'], release['params']['y']), (33, 63))
        self.assertEqual([command['params']['type'] for command in self.fake.sent('Input.dispatchKeyEvent')], ['keyUp'])

    def test_input_layout_error_sends_touch_end(self):
        self.browser.list_tabs()
        self.browser.set_device('T1', 'pixel')
        self.fake.layout_metrics = {'cssVisualViewport': {'scale': 0.5}}
        self.browser.input('T1', [{'type': 'down', 'x': 10, 'y': 20}])
        self.fake.layout_error = 'layout failed'
        with self.assertRaisesRegex(browser.BrowserError, '^layout failed$'):
            self.browser.input('T1', [{'type': 'up', 'x': 11, 'y': 21}])
        self.assertEqual([(command['sessionId'], command['params']) for command in self.fake.sent('Input.dispatchTouchEvent')],
                         [('S-T1', {'type': 'touchStart', 'touchPoints': [{'x': 20, 'y': 40}], 'modifiers': 0}),
                          ('S-T1', {'type': 'touchEnd', 'touchPoints': [], 'modifiers': 0})])

    def test_input_layout_error_skips_non_releases(self):
        self.browser.list_tabs()
        self.fake.layout_error = 'layout failed'
        with self.assertRaisesRegex(browser.BrowserError, '^layout failed$'):
            self.browser.input('T1', [{'type': 'text', 'text': 'hi'}, {'type': 'down', 'x': 10, 'y': 20},
                                      {'type': 'wheel', 'x': 10, 'y': 20, 'dx': 0, 'dy': 30}])
        self.assertFalse([command for command in self.fake.commands if command['method'].startswith('Input.')])

    def test_device_preset_mobile(self):
        self.browser.list_tabs()
        row = self.browser.set_device('T1', 'pixel')
        self.assertEqual((row['preset'], row['width'], row['touch']), ('pixel', 412, True))
        metrics = self.fake.sent('Emulation.setDeviceMetricsOverride')[-1]['params']
        self.assertEqual((metrics['width'], metrics['mobile'], metrics['deviceScaleFactor']), (412, True, 2.625))
        self.assertTrue(self.fake.sent('Emulation.setTouchEmulationEnabled')[-1]['params']['enabled'])
        self.assertIn('Android', self.fake.sent('Emulation.setUserAgentOverride')[-1]['params']['userAgent'])
        self.assertIn('147.0.1.2', self.fake.sent('Emulation.setUserAgentOverride')[-1]['params']['userAgent'])
        with self.assertRaises(ValueError):
            self.browser.set_device('T1', 'toaster')

    def test_screencast_frame_ack_and_stop(self):
        self.browser.list_tabs()
        tab = self.browser.watch('T1', 900, 700)
        start = self.fake.sent('Page.startScreencast')[-1]
        self.assertEqual((start['params']['maxWidth'], start['params']['format']), (900, 'jpeg'))
        jpeg = base64.b64encode(b'\xff\xd8fake').decode()
        self.fake.emit({'method': 'Page.screencastFrame', 'sessionId': 'S-T1',
                        'params': {'data': jpeg, 'sessionId': 7, 'metadata': {'deviceWidth': 1280, 'deviceHeight': 800}}})
        frame = self.browser.wait_frame(tab, 0, 2)
        self.assertEqual((frame[0], frame[2], frame[3]), (1, jpeg, 7))
        message = browser.frame_event(frame).decode()
        self.assertTrue(message.startswith('event: frame\ndata: '))
        self.assertEqual(json.loads(message.split('data: ', 1)[1])['jpeg'], jpeg)
        self.browser.ack(tab, frame)
        self.browser.ack(tab, frame)  # a second viewer: no duplicate ack
        # Chromium gives every frame of one screencast the same sessionId, so the next frame must be acked too.
        self.fake.emit({'method': 'Page.screencastFrame', 'sessionId': 'S-T1',
                        'params': {'data': jpeg, 'sessionId': 7, 'metadata': {'deviceWidth': 1280, 'deviceHeight': 800}}})
        self.browser.ack(tab, self.browser.wait_frame(tab, 1, 2))
        deadline = time.time() + 2
        while len(self.fake.sent('Page.screencastFrameAck')) < 2 and time.time() < deadline:
            time.sleep(.01)
        time.sleep(.05)
        self.assertEqual([command['params'] for command in self.fake.sent('Page.screencastFrameAck')], [{'sessionId': 7}] * 2)
        self.browser.unwatch(tab)
        deadline = time.time() + 2
        while not self.fake.sent('Page.stopScreencast') and time.time() < deadline:
            time.sleep(.01)
        self.assertTrue(self.fake.sent('Page.stopScreencast'))

    def test_new_stream_size_stops_the_running_screencast_first(self):
        # Headed Chrome (the signed-in browser) answers "Screencast is already active" to a second start.
        self.browser.list_tabs()
        self.browser.watch('T1', 960, 1280)
        self.browser.watch('T1', 1024, 1344)
        casts = [command['method'] for command in self.fake.commands if command['method'] in ('Page.startScreencast', 'Page.stopScreencast')]
        self.assertEqual(casts, ['Page.startScreencast', 'Page.stopScreencast', 'Page.startScreencast'])
        self.assertEqual(self.fake.sent('Page.startScreencast')[-1]['params']['maxHeight'], 1344)

    def test_watch_brings_a_signed_tab_to_the_front(self):
        # Headed Chrome stops painting a tab behind another one, so its stream dropped to 0.2 fps.
        self.browser.list_tabs()
        self.browser.watch('T1', 960, 1280)
        self.assertEqual(self.fake.sent('Page.bringToFront'), [])
        self.browser.signed = True
        self.browser.watch('T1', 960, 1280)
        self.assertEqual(len(self.fake.sent('Page.bringToFront')), 1)

    def test_target_destroyed_and_info_changed(self):
        self.browser.list_tabs()
        self.browser.new_tab()
        version = self.browser.version
        self.fake.emit({'method': 'Target.targetInfoChanged', 'params': {'targetInfo': {'targetId': 'T1', 'url': 'https://a.test/', 'title': 'A'}}})
        self.fake.emit({'method': 'Target.targetDestroyed', 'params': {'targetId': 'T2'}})
        deadline = time.time() + 2
        while 'T2' in self.browser.tabs and time.time() < deadline:
            time.sleep(.01)
        self.assertNotIn('T2', self.browser.tabs)
        self.assertEqual((self.browser.tabs['T1'].url, self.browser.tabs['T1'].title), ('https://a.test/', 'A'))
        self.assertGreater(self.browser.version, version)

    def test_refresh_reads_title_chromium_did_not_send(self):
        self.browser.list_tabs()
        tab = self.browser.tabs['T1']
        version = self.browser.version
        self.browser.refresh(tab)
        self.assertEqual((tab.url, tab.title), ('https://b.test/', 'Title set by script'))
        self.assertGreater(self.browser.version, version)
        version = self.browser.version
        self.browser.refresh(tab)  # nothing changed: no new tab list for viewers
        self.assertEqual(self.browser.version, version)

    def test_browser_exit_fails_calls_and_restarts_lazily(self):
        self.browser.list_tabs()
        self.fake.close()
        deadline = time.time() + 2
        while self.browser.running() and time.time() < deadline:
            time.sleep(.01)
        self.assertFalse(self.browser.running())
        replacement = FakeChrome()
        self.browser.launcher = replacement.launcher
        self.assertEqual([tab['id'] for tab in self.browser.list_tabs()['tabs']], ['T1'])
        replacement.close()

    def test_no_chrome(self):
        quiet = browser.Browser(launcher=self.fake.launcher, chrome_finder=lambda: None, profile=Path('/nonexistent/profile'))
        with self.assertRaises(browser.BrowserError):
            quiet.list_tabs()


class FakeHandler:
    def __init__(self, path, body=None):
        self.path = path
        data = json.dumps(body).encode() if body is not None else b''
        self.headers = {'Content-Length': str(len(data))}
        self.rfile = io.BytesIO(data)
        self.replies = []

    def respond(self, status, body, *rest):
        self.replies.append((status, body))


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.fake, self.browser = make()

    def tearDown(self):
        self.fake.close_browser(self.browser)

    def test_tabs_waits_for_popup_version_only_in_a_running_container(self):
        container = object()
        for query, backend, running, expected in (
            ('?wait_version=17', container, True, 17),
            ('?wait_version=17', container, False, None),
            ('?wait_version=17', None, True, None),
            ('', container, True, None),
        ):
            with self.subTest(query=query, container=backend is not None, running=running):
                handler = FakeHandler('/mobile/api/browser/tabs' + query)
                with patch.object(self.browser, 'container', backend), \
                        patch.object(self.browser, 'running', return_value=running), \
                        patch.object(self.browser, 'list_tabs', return_value={'tabs': []}), \
                        patch.object(self.browser, 'wait_for_popup_change') as wait:
                    browser_api.get(handler, self.browser)
                self.assertEqual(handler.replies[0][0], 200)
                if expected is None:
                    wait.assert_not_called()
                else:
                    wait.assert_called_once_with(expected)

    def test_live_size_requires_two_positive_dimensions_and_a_server_browser(self):
        self.browser.list_tabs()
        target = self.browser.order[0]
        tab = self.browser.tabs[target]
        cases = (
            ('test', '940x2520', {'live_size': (940, 2520)}),
            ('signed', '1x9999', {'live_size': (1, 9999)}),
            ('test', '0x2520', {}),
            ('test', '940x0252', {}),
            ('test', '940x10000', {}),
            ('test', '940X2520', {}),
            ('test', '940x2520extra', {}),
            ('chrome', '940x2520', {}),
        )
        for which, size, kwargs in cases:
            with self.subTest(browser=which, size=size):
                handler = FakeHandler(f'/mobile/api/browser/tabs?browser={which}&tab={target}&live_size={size}')
                with patch.object(self.browser, 'refresh') as refresh, \
                        patch.object(browser_api.mac_browser, 'BROKER') as broker:
                    broker.browser = self.browser
                    browser_api.get(handler, self.browser, signed_browser=self.browser)
                self.assertEqual(handler.replies[0][0], 200)
                refresh.assert_called_once_with(tab, **kwargs)

    def test_routes(self):
        handler = FakeHandler('/mobile/api/browser/tabs')
        browser_api.get(handler, self.browser)
        self.assertEqual(handler.replies[0][0], 200)
        self.assertNotIn('nav', handler.replies[0][1])
        target = self.browser.order[0]
        handler = FakeHandler('/mobile/api/browser/tabs?tab=' + target)  # the live view polls with its tab
        browser_api.get(handler, self.browser)
        self.assertEqual(handler.replies[0][1]['nav'], {'back': True, 'forward': True})
        self.assertEqual(handler.replies[0][1]['tabs'][0]['title'], 'Title set by script')
        handler = FakeHandler('/mobile/api/browser/navigate', {'tab': 'T1', 'url': 'javascript:alert(1)'})
        browser_api.post(handler, self.browser)
        self.assertEqual(handler.replies[0][0], 400)
        handler = FakeHandler('/mobile/api/browser/input', {'tab': 'T1', 'events': [{'type': 'text', 'text': 'hi'}]})
        browser_api.post(handler, self.browser)
        self.assertEqual(handler.replies[0], (200, {'ok': True}))
        handler = FakeHandler('/mobile/api/browser/navigate', {'tab': 'gone', 'url': 'example.com'})
        browser_api.post(handler, self.browser)
        self.assertEqual(handler.replies[0][0], 503)
        handler = FakeHandler('/mobile/api/browser/eval', {'tab': 'T1'})
        browser_api.post(handler, self.browser)
        self.assertEqual(handler.replies[0][0], 404)


@unittest.skipUnless(os.environ.get('TETHER_REAL_BROWSER_TEST') == '1',
                     'Set TETHER_REAL_BROWSER_TEST=1 to run the real Chromium test')
@unittest.skipUnless(browser.find_chrome(), 'Chromium is not installed')
class RealChromiumSmokeTest(unittest.TestCase):
    def test_panned_pinch_zoom_wheel_hits_displayed_target(self):
        html = '''<style>
        body { margin: 0; width: 2000px; height: 2000px }
        div { position: absolute; top: 20px; height: 340px }
        #one { left: 72px; width: 56px; background: green }
        #two { left: 128px; width: 180px; background: blue }
        </style><div id="one"></div><div id="two"></div>'''

        def wait_for(read, ready):
            deadline = time.monotonic() + 3
            while True:
                value = read()
                if ready(value):
                    return value
                if time.monotonic() >= deadline:
                    self.fail(f'Browser condition did not hold. Last value: {value!r}')

        with tempfile.TemporaryDirectory() as folder:
            real = browser.Browser(profile=Path(folder) / 'profile')
            try:
                for scale in (2, 1.5):
                    with self.subTest(scale=scale):
                        target = real.new_tab()['id']
                        session = real.tab(target).session

                        def call(method, params=None):
                            return real.conn.call(method, params, session, timeout=5)

                        def evaluate(expression):
                            result = call('Runtime.evaluate', {'expression': expression, 'returnByValue': True})
                            return result['result'].get('value')

                        def viewport():
                            return call('Page.getLayoutMetrics')['cssVisualViewport']

                        frame = call('Page.getFrameTree')['frameTree']['frame']['id']
                        call('Page.setDocumentContent', {'frameId': frame, 'html': html})
                        call('Emulation.setPageScaleFactor', {'pageScaleFactor': scale})
                        wait_for(viewport, lambda v: v['scale'] == scale)
                        call('Input.dispatchMouseEvent',
                             {'type': 'mouseWheel', 'x': 5, 'y': 5, 'deltaX': 48, 'deltaY': 90})
                        metrics = wait_for(viewport, lambda v: v['offsetX'] > 0 and v['offsetY'] > 0)
                        self.assertEqual(metrics['scale'], scale)
                        self.assertGreater(metrics['offsetX'], 0)
                        self.assertGreater(metrics['offsetY'], 0)

                        point = evaluate('''(() => {
                            addEventListener('wheel', event => {
                                event.preventDefault();
                                window.wheelHit = event.target.id || event.target.tagName;
                            }, {once: true, passive: false});
                            const box = document.querySelector('#one').getBoundingClientRect();
                            const v = visualViewport;
                            return {x: (box.x + box.width / 2 - v.offsetLeft) * v.scale,
                                    y: (box.y + box.height / 2 - v.offsetTop) * v.scale};
                        })()''')
                        real.input(target, [{'type': 'wheel', **point, 'dx': 0, 'dy': 96}])
                        self.assertEqual(wait_for(lambda: evaluate('window.wheelHit'), bool), 'one')
            finally:
                real.stop()

    def test_pixel_without_viewport_meta_taps_displayed_target(self):
        html = '''<!doctype html><style>
        body { margin: 0; touch-action: manipulation }
        div { position: absolute; top: 40px; height: 180px }
        #one { left: 72px; width: 56px; background: green }
        #two { left: 128px; width: 180px; background: blue }
        </style><div id="one"></div><div id="two"></div>'''

        folder = self.enterContext(tempfile.TemporaryDirectory())
        real = browser.Browser(profile=Path(folder) / 'profile')
        self.addCleanup(real.stop)
        target = real.new_tab()['id']
        real.set_device(target, 'pixel')
        session = real.tab(target).session

        def call(method, params=None):
            return real.conn.call(method, params, session, timeout=5)

        frame_id = call('Page.getFrameTree')['frameTree']['frame']['id']
        call('Page.setDocumentContent', {'frameId': frame_id, 'html': html})
        metrics = call('Page.getLayoutMetrics')['cssVisualViewport']
        self.assertGreater(metrics['scale'], 0)
        self.assertLess(metrics['scale'], 1)
        tab = real.watch(target, 640, 480)
        position = call('Runtime.evaluate', {'expression': '''(() => {
            document.body.style.background = '#f7f7f7';
            window.tapHit = new Promise(resolve => addEventListener('click',
                event => resolve(event.target.id || event.target.tagName), {once: true}));
            const box = document.querySelector('#one').getBoundingClientRect();
            const v = visualViewport;
            return {x: (box.x + box.width / 2 - v.offsetLeft) / v.width,
                    y: (box.y + box.height / 2 - v.offsetTop) / v.height};
        })()''', 'returnByValue': True})['result']['value']
        # A frame painted before the emulated viewport applied can report scale 1 or the window size.
        # Wait for the panel's real case: a frame of the Pixel viewport at the page's scale.
        def matches(frame):
            meta = frame[1]
            return (meta.get('deviceWidth') == browser.PRESETS['pixel']['width']
                    and abs((meta.get('pageScaleFactor') or 0) - metrics['scale']) < 1e-6)

        deadline = time.monotonic() + 5
        frame = real.first_frame(tab, 3)
        while frame is None or not matches(frame):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.fail('No Pixel frame at page scale %r. Last frame: %r' % (metrics['scale'], frame and frame[1]))
            frame = real.wait_frame(tab, frame[0] if frame else 0, remaining)
        metadata = frame[1]
        point = {'x': round(position['x'] * metadata['deviceWidth']),
                 'y': round(position['y'] * metadata['deviceHeight'])}
        real.input(target, [{'type': 'down', **point}, {'type': 'up', **point}])
        hit = call('Runtime.evaluate', {'expression': 'window.tapHit', 'awaitPromise': True,
                                        'returnByValue': True})['result']['value']
        self.assertEqual(hit, 'one')

    def test_close_front_with_ambiguous_headless_focus(self):
        with tempfile.TemporaryDirectory() as folder:
            real = browser.Browser(profile=Path(folder) / 'profile')
            try:
                self.assertIsNone(real.container)
                first = real.list_tabs()['tabs'][0]['id']
                second = real.new_tab()['id']
                front = real.new_tab()['id']
                self.assertEqual(real.state()['front'], front)
                state = real.close_tab(front)
                self.assertEqual([tab['id'] for tab in state['tabs']], [first, second])
                self.assertIsNone(state['front'])
            finally:
                real.stop()

    def test_launch_load_and_get_one_frame(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        real = browser.Browser(profile=Path(folder.name) / 'browser' / 'profile')
        try:
            state = real.list_tabs()
            target = state['tabs'][0]['id']
            pid = real.pid
            with self.assertRaises(OSError):  # the DevTools channel cannot be opened through /proc (a pipe could)
                os.open('/proc/%d/fd/3' % pid, os.O_WRONLY | os.O_NONBLOCK)
            tab = real.watch(target, 640, 480)
            real.conn.call('Page.navigate', {'url': 'data:text/html,<h1>Tether</h1>'}, tab.session)
            frame = real.first_frame(tab, 3)
            self.assertIsNotNone(frame)
            self.assertTrue(base64.b64decode(frame[2]).startswith(b'\xff\xd8'))  # JPEG
            self.assertEqual(frame[1]['deviceWidth'], 1280)
            real.unwatch(tab)
            self.assertEqual(state['tabs'][0]['mode'], 'private')
            for folder_path in (Path(folder.name) / 'browser', Path(folder.name) / 'browser' / 'profile'):
                self.assertEqual(folder_path.stat().st_mode & 0o777, 0o700)
        finally:
            real.stop()
        with self.assertRaises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)  # reaped: nothing of ours is left running


if __name__ == '__main__':
    unittest.main()

"""Exercise the timing header on real handler responses with all terminal writes mocked."""
import unittest_isolated  # noqa: F401
from contextlib import redirect_stderr
from email import message_from_bytes
import io
import json
import subprocess
import threading
import time
import unittest
from unittest.mock import Mock, patch

import send_timing
import server


class Clock:
    def __init__(self):
        self.now = 0

    def __call__(self):
        return self.now

    def advance(self, seconds, result=None):
        self.now += seconds
        return result


class HeaderTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.enterContext(patch.object(time, 'perf_counter', self.clock))
        self.entry = {'id': '%12', 'agent': 'claude', 'thread': 'test-thread', 'writable': True}
        self.enterContext(patch.object(server.auth, 'signed_in', return_value=True))
        self.choose = self.enterContext(patch.object(server, 'choose', side_effect=lambda *a, **k:
                                                     self.clock.advance(0.125, self.entry)))
        self.enterContext(patch.object(server, 'forget_sessions'))
        self.enterContext(patch.object(server.undo_api, 'note_start'))
        self.enterContext(patch.object(server.undo_api, 'headers', return_value={}))
        self.enterContext(patch.object(server.attention.STORE, 'clear'))
        self.run = self.enterContext(patch.object(server.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)))

    def post(self, endpoint, **body):
        handler = object.__new__(server.Handler)
        handler.path = '/mobile/api/' + endpoint
        handler.command = 'POST'
        handler.request_version = 'HTTP/1.1'
        handler.log_request = lambda *args: None
        payload = json.dumps({'session': self.entry['id'], 'thread': self.entry['thread'], **body}).encode()
        handler.headers = {'Host': 'phone.test', 'Origin': 'http://phone.test', 'X-Codex-Mobile': '1',
                           'Content-Length': str(len(payload))}
        handler.rfile = io.BytesIO(payload)
        handler.wfile = io.BytesIO()
        handler.do_POST()
        status, _, data = handler.wfile.getvalue().partition(b'\r\n')
        headers, _, response = data.partition(b'\r\n\r\n')
        return int(status.split()[1]), message_from_bytes(headers), json.loads(response)

    def test_message_reports_the_measured_phases(self):
        lock = send_timing.SendLock()
        native_lock = lock._lock

        def acquire(*args):
            self.clock.advance(0.375)
            return native_lock.acquire(*args)

        with patch.object(lock, '_lock', Mock(wraps=native_lock, acquire=acquire)), \
                patch.object(server, 'SEND_LOCK', lock), \
                patch.object(server, 'live_status', side_effect=lambda _: self.clock.advance(0.250, {'state': 'Idle'})), \
                patch.object(server, 'task_user_delivery', side_effect=lambda _: self.clock.advance(0.125)), \
                patch.object(server.continuations, 'prepare', side_effect=lambda _, text: (text, None)), \
                patch.object(server, 'terminal_submit',
                             side_effect=lambda *_: self.clock.advance(0.500, 'submitted')) as terminal:
            status, headers, body = self.post('message', message='Private text at /private/path')
        self.assertEqual((status, body), (200, {'accepted': True, 'delivery': 'submitted'}))
        terminal.assert_called_once_with(self.entry, 'Private text at /private/path')
        self.choose.assert_called_once_with('%12', allow_stale=False)
        self.run.assert_not_called()
        self.assertEqual(headers['Server-Timing'],
                         'choose;dur=125.000, status;dur=250.000, lock;dur=375.000, submit;dur=500.000, '
                         'other;dur=125.000, total;dur=1375.000')

    def test_start_and_key_report_only_the_phases_they_use(self):
        self.run.side_effect = lambda *a, **k: self.clock.advance(0.500)
        with patch.object(server, 'start_agent', side_effect=lambda *a, **k: self.clock.advance(0.250)) as start, \
                patch.object(server, 'verify'):
            status, headers, body = self.post('start', agent='claude')
            self.assertEqual((status, body), (200, {'accepted': True}))
            start.assert_called_once_with(self.entry, 'claude', profile=None, credential=None)
            self.assertEqual(headers['Server-Timing'],
                             'choose;dur=125.000, lock;dur=0.000, other;dur=250.000, total;dur=375.000')
            status, headers, body = self.post('key', key='Enter')
            self.assertEqual((status, body), (200, {'accepted': True}))
            self.run.assert_called_once_with([server.paths.TMUX, 'send-keys', '-t', '%12', 'Enter'],
                                             check=True, capture_output=True, timeout=5)
            self.assertEqual(headers['Server-Timing'],
                             'choose;dur=125.000, lock;dur=0.000, other;dur=500.000, total;dur=625.000')

    def test_stale_session_and_unrelated_route_do_not_carry_over_phases(self):
        status, headers, _ = self.post('message', message='test', thread='stale')
        self.assertEqual(status, 409)
        self.assertEqual(headers['Server-Timing'], 'choose;dur=125.000, other;dur=0.000, total;dur=125.000')
        status, headers, _ = self.post('test-missing-route')
        self.assertEqual(status, 404)
        self.assertNotIn('Server-Timing', headers)
        self.run.assert_not_called()

    def test_timing_does_not_cross_request_threads(self):
        with patch.object(server, 'start_agent', side_effect=lambda *a, **k: self.clock.advance(0.250)):
            threads = []
            original_choose = self.choose.side_effect

            def choose(*args, **kwargs):
                self.choose.side_effect = original_choose
                worker = threading.Thread(target=lambda: threads.append(self.post('test-missing-route')), daemon=True)
                worker.start()
                worker.join(timeout=2)
                self.assertFalse(worker.is_alive())
                return original_choose(*args, **kwargs)

            self.choose.side_effect = choose
            _, headers, _ = self.post('start', agent='claude')
        self.assertNotIn('Server-Timing', threads[0][1])
        self.assertEqual(headers['Server-Timing'],
                         'choose;dur=125.000, lock;dur=0.000, other;dur=250.000, total;dur=375.000')


class SendLockTests(unittest.TestCase):
    def test_native_lock_api(self):
        lock = send_timing.SendLock()
        self.assertFalse(lock.locked())
        with self.assertRaisesRegex(RuntimeError, 'unlocked lock'):
            lock.release()
        with self.assertRaises(ValueError):
            lock.acquire(blocking=False, timeout=0)
        with self.assertRaisesRegex(ValueError, 'leave the block'):
            with lock as acquired:
                self.assertIs(acquired, True)
                self.assertTrue(lock.locked())
                self.assertFalse(lock.acquire(blocking=False))
                self.assertFalse(lock.acquire(timeout=0))
                raise ValueError('leave the block')
        self.assertFalse(lock.locked())
        self.assertTrue(lock.acquire(blocking=True, timeout=2))
        lock.release()
        self.assertTrue(lock.acquire(False))
        worker = threading.Thread(target=lock.release, daemon=True)
        worker.start()
        worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertFalse(lock.locked())

    def test_long_hold_warning_names_the_holder_and_limits_all_holders(self):
        lock = send_timing.SendLock()
        clock = Clock()
        log = io.StringIO()

        def context_holder(seconds):
            with lock:
                clock.advance(seconds)

        def explicit_holder(seconds):
            self.assertTrue(lock.acquire(timeout=2))
            try:
                self.assertFalse(lock.acquire(False))
                clock.advance(seconds)
            finally:
                lock.release()

        with patch.object(time, 'perf_counter', clock), redirect_stderr(log):
            context_holder(1)
            self.assertEqual(log.getvalue(), '')
            context_holder(1.5)
            explicit_holder(4)
            first = f'SEND_LOCK held for 1.500s by {__name__}:{context_holder.__qualname__}'
            self.assertEqual(log.getvalue().splitlines(), [first])
            clock.advance(54)
            explicit_holder(2)
        second = f'SEND_LOCK held for 2.000s by {__name__}:{explicit_holder.__qualname__}'
        self.assertEqual(log.getvalue().splitlines(), [first, second])

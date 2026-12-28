"""Exercise the timing header on real handler responses with all terminal writes mocked."""
import unittest_isolated  # noqa: F401
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from email import message_from_bytes
import io
import json
from functools import partial
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from own_time import own_time
import send_timing
import server
import terminal_input


class Clock:
    def __init__(self):
        self.now = 0

    def __call__(self):
        return self.now

    def advance(self, seconds, result=None):
        self.now += seconds
        return result


class MessageHandler:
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


class HeaderTests(MessageHandler, unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.enterContext(patch.object(time, 'perf_counter', self.clock))
        self.entry = {'id': '%12', 'agent': 'claude', 'thread': 'test-thread', 'writable': True}
        self.enterContext(patch.object(server.auth, 'signed_in', return_value=True))
        self.enterContext(patch.object(server, 'SESSIONS_LATEST', [0, []]))  # no list: the send takes choose()
        self.choose = self.enterContext(patch.object(server, 'choose', side_effect=lambda *a, **k:
                                                     self.clock.advance(0.125, self.entry)))
        self.enterContext(patch.object(server, 'forget_sessions'))
        self.enterContext(patch.object(server.undo_api, 'note_start'))
        self.enterContext(patch.object(server.undo_api, 'headers', return_value={}))
        self.enterContext(patch.object(server.attention.STORE, 'clear'))
        self.run = self.enterContext(patch.object(server.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)))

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
        self.choose.assert_called_once_with('%12', allow_stale=False, refresh=False)
        self.run.assert_not_called()
        self.assertEqual(headers['Server-Timing'],
                         'choose;dur=125.000, status;dur=250.000, lock;dur=375.000, submit;dur=500.000, '
                         'other;dur=125.000, total;dur=1375.000')

    def test_only_a_send_after_enter_says_delivery_unconfirmed(self):
        """B1619: the chat checks its transcript for this code. A refusal before Enter must keep its Retry."""
        for error, code in ((terminal_input.DeliveryUncertain(), 'delivery-unconfirmed'),
                            (terminal_input.DeliveryUncertain(terminal_input.DeliveryUncertain.HANDOFF_MESSAGE), 'delivery-unconfirmed'),
                            (terminal_input.DraftUnverified(), 'draft-unverified'),
                            (terminal_input.DraftUnverified(unchecked='0.181.0'), 'draft-unverified'),
                            # B1181: refused before the paste, so there is no draft to review in the terminal.
                            (terminal_input.DraftUnverified(unchecked='0.181.0', pasted=False), None),
                            (terminal_input.DraftError('There is an unsent draft.'), None), (RuntimeError('No pane.'), None)):
            with self.subTest(error=error), patch.object(server, 'send_text', side_effect=error), redirect_stderr(io.StringIO()):
                status, _, body = self.post('message', message='test')
                self.assertEqual((status, body.get('code'), body['error']), (503, code, str(error)))

    def test_a_replay_after_enter_answers_the_same_and_does_not_send_again(self):
        """B1658: only a send refused before Enter releases its op_id for a real retry."""
        server.write_auth.reset_state()
        self.addCleanup(server.write_auth.reset_state)
        uncertain = terminal_input.DeliveryUncertain
        for index, (error, sends) in enumerate((
                (uncertain(), 1), (uncertain(uncertain.HANDOFF_MESSAGE), 1),
                (terminal_input.DraftUnverified(), 2), (terminal_input.DraftError('There is an unsent draft.'), 2),
                (RuntimeError('No pane.'), 2))):
            with self.subTest(error=error), redirect_stderr(io.StringIO()), \
                    patch.object(server, 'send_text', side_effect=error) as send:
                first = self.post('message', message='test', op_id=f'op-b1658-{index:04}')
                again = self.post('message', message='test', op_id=f'op-b1658-{index:04}')
                self.assertEqual(send.call_count, sends)
                self.assertEqual((first[0], again[0]), (503, 503))
                self.assertEqual(again[2], {**first[2], **({'replayed': True} if sends == 1 else {})})

    def test_a_failure_after_the_delivery_does_not_release_the_op(self):
        server.write_auth.reset_state()
        self.addCleanup(server.write_auth.reset_state)
        with redirect_stderr(io.StringIO()), patch.object(server, 'send_text', return_value='submitted') as send, \
                patch.object(server.attention.STORE, 'clear', side_effect=RuntimeError('state')):
            self.post('message', message='test', op_id='op-b1658-clear')
            status, _, body = self.post('message', message='test', op_id='op-b1658-clear')
        send.assert_called_once()
        self.assertEqual((status, body['accepted'], body['replayed']), (200, True, True))

    def test_a_message_is_an_open_send_until_it_ends_and_settles(self):
        """B1625: a page that lost the reply must not say "Not sent" while the send waits for the lock."""
        now = Clock()
        seen = []
        with patch.object(send_timing, '_open_sends', {}), patch.object(send_timing.time, 'monotonic', now), \
                patch.object(server, 'send_text', side_effect=lambda *a, **k: seen.append(self.chat_sending())):
            self.assertFalse(self.chat_sending())
            self.choose.side_effect = lambda *a, **k: seen.append(self.sending()) or self.entry
            self.post('message', message='test')
            self.assertTrue(all(seen))
            self.assertGreaterEqual(len(seen), 2)  # while the pane is found, and while the message is typed
            self.assertFalse(send_timing.sending('%13'))
            now.advance(send_timing.SEND_SETTLE - .1)
            self.assertTrue(self.chat_sending())
            now.advance(.2)
            self.assertFalse(self.chat_sending())
            self.choose.side_effect = RuntimeError('refused')
            self.post('message', message='test')
            self.assertTrue(self.chat_sending(refused=True))
            now.advance(send_timing.SEND_SETTLE + .1)
            self.assertFalse(self.chat_sending(refused=True))
            self.post('key', key='Enter')
            self.assertFalse(self.sending())

    def test_one_send_id_types_once(self):
        """B1743: the page sends again with the same id; a late first request must not type the message twice."""
        statuses = []
        with patch.object(send_timing, '_open_sends', {}), patch.object(send_timing, '_entered', deque()), \
                patch.object(send_timing, '_open_ids', set()), patch.object(server, 'send_text') as send:
            send.side_effect = lambda *a, **k: (statuses.append(self.post('message', message='test', send='a')[0])
                                                if not statuses else None, send_timing.entered(), 'submitted')[-1]
            self.assertEqual(self.post('message', message='test', send='a')[0], 200)
            status, _, body = self.post('message', message='test', send='a')
        self.assertEqual(statuses, [503])  # while the first is open
        self.assertEqual((status, body['code']), (503, 'delivery-unconfirmed'))  # after its Enter
        send.assert_called_once()

    def test_a_check_reads_which_sends_may_have_reached_the_agent(self):
        """B1659: the page that lost the reply must not say "Not sent" after an Enter, also when no record follows."""
        uncertain = terminal_input.DeliveryUncertain
        with patch.object(send_timing, '_open_sends', {}), patch.object(send_timing, '_entered', deque()), \
                patch.object(send_timing, '_entered_since', 5.0), patch.object(send_timing, 'ENTERED_MAX', 3), \
                patch.object(server, 'live_status', return_value={'state': 'Idle'}), \
                patch.object(server.continuations, 'prepare', side_effect=lambda _, text: (text, None)), \
                patch.object(server.shell_log, 'folder_note', return_value=''), \
                patch.object(server, 'task_user_delivery') as after, redirect_stderr(io.StringIO()), \
                patch.object(server, 'terminal_submit') as terminal:
            def send(send_id, result):
                terminal.side_effect = [result]
                self.post('message', message='test', send=send_id)
                return send_timing.report('%12')['entered']

            self.assertEqual(send('accepted', 'submitted'), ['accepted'])
            self.assertEqual(send('uncertain', uncertain()), ['accepted', 'uncertain'])
            for refusal in (terminal_input.DraftUnverified(), terminal_input.DraftError('A draft.'), RuntimeError('No pane.')):
                self.assertEqual(send('refused', refusal), ['accepted', 'uncertain'])
            for bad in (None, '', 7, ['a'], 'x' * 65):
                self.assertEqual(send(bad, 'submitted'), ['accepted', 'uncertain'])
            self.assertEqual(self.chat_report()['entered'], ['accepted', 'uncertain'])
            self.assertEqual(self.chat_report()['enteredSince'], 5000)
            self.assertEqual(send_timing.report('%13')['entered'], [])
            # A step after the Enter fails: the agent has the message all the same.
            after.side_effect = RuntimeError('tmux')
            self.assertEqual(send('later', 'submitted'), ['accepted', 'uncertain', 'later'])
            after.side_effect = None
            # The oldest entry leaves, and the list then says that it is complete only for later sends.
            first = send_timing._entered[0][2]
            self.assertEqual(send('newest', 'submitted'), ['uncertain', 'later', 'newest'])
            self.assertEqual(send_timing.report('%12')['enteredSince'], int(first * 1000))

    def sending(self):
        return send_timing.sending(self.entry['id'])

    def chat_sending(self, refused=False):
        return self.chat_report().get('sending', False)

    def chat_report(self):
        """What GET /chat says. Without sends=1 the answer never carries the report, so stream and poll versions agree."""
        found = []
        with patch.object(server, 'choose', side_effect=lambda *a, **k: self.entry), \
                patch.object(server, 'chat_payload', side_effect=lambda *a, **k: {'messages': []}):
            for query in ('&sends=1', ''):
                handler = object.__new__(server.Handler)
                handler.path = '/mobile/api/chat?session=%2512' + query
                handler.command = 'GET'
                handler.request_version = 'HTTP/1.1'
                handler.log_request = lambda *args: None
                handler.client_address = ('127.0.0.1', 1)
                handler.headers = {'Host': 'phone.test'}
                handler.rfile, handler.wfile = io.BytesIO(), io.BytesIO()
                handler.do_GET()
                found.append(json.loads(handler.wfile.getvalue().partition(b'\r\n\r\n')[2]))
        self.assertFalse({'sending', 'entered', 'enteredSince'} & found[1].keys())
        return found[0]

    def test_start_and_key_report_only_the_phases_they_use(self):
        self.run.side_effect = lambda *a, **k: self.clock.advance(0.500)
        with patch.object(server, 'start_agent', side_effect=lambda *a, **k: self.clock.advance(0.250)) as start, \
                patch.object(server, 'verify'), patch.object(server, 'verify_screen_key'):  # B695 binding: test_screen_key_proof
            status, headers, body = self.post('start', agent='claude')
            self.assertEqual((status, body), (200, {'accepted': True}))
            start.assert_called_once_with(self.entry, 'claude', profile=None, credential=None)
            self.assertEqual(headers['Server-Timing'],
                             'choose;dur=125.000, lock;dur=0.000, other;dur=250.000, total;dur=375.000')
            status, headers, body = self.post('key', key='Enter', screenPrompt='b' * 64)
            self.assertEqual((status, body), (200, {'accepted': True}))
            self.run.assert_called_once_with([server.paths.TMUX, 'send-keys', '-t', '%12', 'Enter'],
                                             check=True, capture_output=True, timeout=5)
            self.assertEqual(headers['Server-Timing'],
                             'choose;dur=125.000, lock;dur=0.000, other;dur=500.000, total;dur=625.000')

    def test_stale_session_and_unrelated_route_do_not_carry_over_phases(self):
        status, headers, _ = self.post('message', message='test', thread='stale')
        self.assertEqual(status, 409)
        self.assertEqual(headers['Server-Timing'], 'choose;dur=250.000, other;dur=0.000, total;dur=250.000')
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


class ReleasedLockTests(unittest.TestCase):
    """B1796: a holder that waits for a new host lets other sends run."""

    def test_other_sends_run_and_the_holder_gets_the_lock_back(self):
        lock, warnings = send_timing.SendLock(), io.StringIO()
        clock = Clock()
        with patch.object(send_timing.time, 'perf_counter', clock), patch.object(send_timing.sys, 'stderr', warnings):
            for error in (None, RuntimeError('host exited')):
                with self.subTest(error=error), lock:
                    try:
                        with lock.released():
                            self.assertTrue(lock.acquire(blocking=False))
                            lock.release()
                            clock.advance(25)
                            if error:
                                raise error
                    except RuntimeError as exc:
                        self.assertIs(exc, error)
                    self.assertTrue(lock.locked())
                self.assertFalse(lock.locked())
        self.assertEqual(warnings.getvalue(), '')  # the wait is not a hold

    def test_a_stop_waits_for_a_start_that_released_the_lock(self):
        lock = send_timing.SendLock()
        with lock, lock.released():
            started = time.monotonic()
            send_timing.wait_idle(.1)
            self.assertGreaterEqual(time.monotonic() - started, .1)
        started = time.monotonic()
        send_timing.wait_idle(5)
        self.assertLess(time.monotonic() - started, 1)


class UnqueueRouteTests(MessageHandler, unittest.TestCase):
    def setUp(self):
        self.entry = {'id': '%12', 'agent': 'codex', 'thread': 'test-thread', 'writable': True}
        self.enterContext(patch.object(server.auth, 'signed_in', return_value=True))
        self.enterContext(patch.object(server, 'choose', return_value=self.entry))
        self.enterContext(patch.object(server.undo_api, 'note_start'))
        self.enterContext(patch.object(server.undo_api, 'headers', return_value={}))
        self.lock = threading.Lock()
        self.enterContext(patch.object(server, 'SEND_LOCK', self.lock))
        self.pull_back = self.enterContext(patch.object(server.codex_queue, 'pull_back'))
        self.unqueue = self.enterContext(patch.object(server, 'unqueue'))

    def test_dispatches_both_agents_under_the_send_lock(self):
        def restored(*_, **_kwargs):
            self.assertTrue(self.lock.locked())
            return 'recovered prompt'

        self.pull_back.side_effect = self.unqueue.side_effect = restored

        def request_start():
            self.assertFalse(self.lock.locked())
            return 123.0

        with own_time(server, monotonic=request_start):
            status, _, body = self.post('unqueue', expect='queued prompt', count=2)
        self.assertEqual((status, body), (200, {'text': 'recovered prompt'}))
        self.pull_back.assert_called_once_with(self.entry, 'queued prompt', 2, started=123.0)
        self.unqueue.assert_not_called()

        self.entry = dict(self.entry, agent='claude')
        with patch.object(server, 'choose', return_value=self.entry):
            status, _, body = self.post('unqueue')
        self.assertEqual((status, body), (200, {'text': 'recovered prompt'}))
        self.unqueue.assert_called_once_with(self.entry)
        self.assertEqual(self.pull_back.call_count, 1)

    def test_retains_kept_and_error_responses(self):
        cases = (
            (terminal_input.DraftKept('Draft kept'), 200, {'text': '', 'kept': 'Draft kept'}),
            (ValueError('invalid'), 400, {'error': 'Invalid message.'}),
            (RuntimeError('queue changed'), 503, {'error': 'queue changed', 'draft': False}),
            (terminal_input.DraftError('unsent draft'), 503, {'error': 'unsent draft', 'draft': True}),
        )
        for error, expected_status, expected_body in cases:
            with self.subTest(error=type(error).__name__), redirect_stderr(io.StringIO()):
                self.pull_back.side_effect = error
                status, _, body = self.post('unqueue', expect='queued prompt', count=2)
                self.assertEqual((status, body), (expected_status, expected_body))
                self.unqueue.assert_not_called()

    def test_returns_text_with_warning_on_incomplete_clear(self):
        self.pull_back.side_effect = server.codex_queue.ClearIncomplete('recovered prompt', 'Check the terminal')
        status, _, body = self.post('unqueue', expect='queued prompt', count=2)
        self.assertEqual((status, body), (200, {'text': 'recovered prompt', 'kept': 'Check the terminal'}))
        self.unqueue.assert_not_called()


class CachedMessageTests(MessageHandler, unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.registry = home / '.claude/sessions/42.json'
        self.registry.parent.mkdir(parents=True)
        self.entry = {'id': '%12', 'agent': 'claude', 'thread': 'cached-thread', 'writable': True,
                      'owner_pid': 42, 'process_start': '123', 'registry': str(self.registry)}
        self.registry.write_text(json.dumps({'sessionId': self.entry['thread'], 'pid': 42}))
        self.enterContext(patch.object(server, 'SESSIONS_CACHE', [99.5, [self.entry]]))
        self.enterContext(patch.object(server, 'SESSIONS_LATEST', [0, []]))
        self.enterContext(patch.object(server, 'SESSIONS_SCANS', [0]))
        self.enterContext(patch.object(server, 'discover', return_value=[]))  # no one-pane read of the host's tmux
        self.enterContext(patch.object(server, 'SESSIONS_GENERATION', [0]))
        self.enterContext(patch.object(server, 'SESSIONS_REFRESHING', False))
        self.enterContext(patch.object(server, 'SESSIONS_LOCK', threading.Condition()))
        self.enterContext(own_time(server, monotonic=lambda: 100.0))
        self.enterContext(patch.object(server.window_size, 'apply'))
        self.enterContext(patch.object(server.auth, 'signed_in', return_value=True))
        self.enterContext(patch.object(server.undo_api, 'note_start'))
        self.enterContext(patch.object(server.undo_api, 'headers', return_value={}))
        self.enterContext(patch.object(server, 'live_status', return_value={'state': 'Idle'}))
        self.enterContext(patch.object(server.shell_log, 'folder_note', return_value=''))
        self.enterContext(patch.object(server.continuations, 'prepare', side_effect=lambda _, text: (text, None)))
        self.delivered = self.enterContext(patch.object(server, 'task_user_delivery'))
        self.enterContext(patch.object(server.attention.STORE, 'clear'))
        self.enterContext(patch.object(terminal_input.paths, 'HOME', home))
        self.enterContext(patch.object(terminal_input.detection_rules, 'available', return_value=True))
        self.enterContext(patch.object(terminal_input.procinfo, 'comm', return_value='claude'))
        self.started = self.enterContext(patch.object(terminal_input, 'process_start', return_value='123'))
        self.draft = ''
        self.mode = '0'  # pane_in_mode and pane_mode, as tmux reports them
        self.run = Mock(side_effect=self.tmux)
        self.enterContext(patch.object(server, 'terminal_submit', partial(terminal_input.submit, run=self.run)))

    def tmux(self, command, **kwargs):
        operation = command[1]
        if operation == 'display-message':
            in_mode, _, mode = self.mode.partition('\t')
            if 'pane_pid' in command[-1]:
                output = f'42\tclaude\t{in_mode}' + (f'\t{mode}' if '#{pane_mode}' in command[-1] else '')
            else:
                output = f'{in_mode}\t{mode}'
        elif operation == 'capture-pane':
            rule = '─' * 120
            output = f'{rule}\n❯ {self.draft}\n{rule}\n'
        else:
            output = ''
            if operation == 'load-buffer':
                self.loaded = kwargs['input'].decode()
            elif operation == 'paste-buffer':
                self.draft = self.loaded
            elif command[-2:] == ['-X', 'cancel']:
                self.mode = '0'
            elif operation == 'send-keys':
                self.draft = ''
        return subprocess.CompletedProcess(command, 0, output)

    def test_message_waits_for_running_discovery_when_action_cache_is_stale(self):
        entered, waiting, release = threading.Event(), threading.Event(), threading.Event()
        server.SESSIONS_CACHE[0] = 98.0
        fresh = dict(self.entry, thread='new-thread')
        self.registry.write_text(json.dumps({'sessionId': fresh['thread'], 'pid': 42}))
        original_wait = server.SESSIONS_LOCK.wait

        def wait_for_list():
            waiting.set()
            return original_wait()

        def discover():
            entered.set()
            if not release.wait(5):
                raise AssertionError('Test did not release discovery')
            return [fresh]

        with (patch.object(server, 'fresh_sessions', side_effect=discover) as build,
              patch.object(server.SESSIONS_LOCK, 'wait', side_effect=wait_for_list), ThreadPoolExecutor(2) as pool):
            leader = pool.submit(server.sessions, refresh=True)
            try:
                self.assertTrue(entered.wait(2))
                send = pool.submit(self.post, 'message', message='hello', thread=fresh['thread'])
                self.assertTrue(waiting.wait(2))
                self.run.assert_not_called()
            finally:
                release.set()
                leader.result(2)
            status, _, body = send.result(2)
            self.assertEqual((status, body), (200, {'accepted': True, 'delivery': 'submitted'}))
            build.assert_called_once_with()
            self.delivered.assert_called_once_with(fresh)

    def assert_refused(self):
        status, _, body = self.post('message', message='hello')
        self.assertEqual((status, body),
                         (409, {'error': 'This session changed conversations. Reload its tab before sending.'}))
        self.assertFalse({'paste-buffer', 'send-keys'} & {call.args[0][1] for call in self.run.call_args_list})
        self.delivered.assert_not_called()

    def operations(self):
        return [call.args[0][1] if call.args[0][-2:] != ['-X', 'cancel'] else 'cancel' for call in self.run.call_args_list]

    def test_copy_and_view_mode_leave_scrollback_after_the_checks_then_send(self):
        for mode in ('copy-mode', 'view-mode'):
            with self.subTest(mode=mode):
                self.run.reset_mock()
                self.mode, self.draft = f'1\t{mode}', ''
                status, _, _ = self.post('message', message='hello')
                self.assertEqual(status, 200)
                operations = self.operations()
                self.assertEqual(operations.count('cancel'), 1)
                checked = operations.index('display-message')
                self.assertLess(checked, operations.index('cancel'))
                self.assertLess(operations.index('cancel'), operations.index('paste-buffer'))
                self.assertIn('send-keys', operations[operations.index('paste-buffer'):])

    def test_other_pane_modes_refuse_without_cancel_or_paste(self):
        self.mode = '1\ttree-mode'
        status, _, body = self.post('message', message='hello')
        self.assertNotEqual(status, 200)
        self.assertIn('Return to the agent prompt', body['error'])
        self.assertFalse({'cancel', 'paste-buffer', 'send-keys'} & set(self.operations()))
        self.delivered.assert_not_called()

    def test_identity_failure_in_copy_mode_refuses_without_cancel_or_paste(self):
        self.mode = '1\tcopy-mode'
        self.started.return_value = '456'
        status, _, _ = self.post('message', message='hello')
        self.assertEqual(status, 409)
        self.assertFalse({'cancel', 'paste-buffer', 'send-keys'} & set(self.operations()))
        self.assertEqual(self.mode, '1\tcopy-mode')
        self.delivered.assert_not_called()

    def test_old_row_with_another_thread_gets_one_fresh_lookup(self):
        # The client has the new conversation, but the action cache still has the old row.
        self.registry.write_text(json.dumps({'sessionId': 'new-thread', 'pid': 42}))
        fresh = dict(self.entry, thread='new-thread')
        with patch.object(server, 'fresh_sessions', return_value=[fresh]) as build:
            status, _, _ = self.post('message', message='hello', thread='new-thread')
        self.assertEqual(status, 200)
        build.assert_called_once_with()
        self.delivered.assert_called_once_with(fresh)

    def test_message_uses_current_cache_without_starting_discovery(self):
        with patch.object(server, 'fresh_sessions') as build:
            status, _, _ = self.post('message', message='hello')
        self.assertEqual(status, 200)
        build.assert_not_called()

    def test_message_refreshes_after_the_action_cache_expires(self):
        server.SESSIONS_CACHE[0] = 98.0
        with patch.object(server, 'fresh_sessions', return_value=[self.entry]) as build:
            status, _, _ = self.post('message', message='hello')
        self.assertEqual(status, 200)
        build.assert_called_once_with()

    def test_changed_registry_refuses_cached_thread_before_typing(self):
        self.registry.write_text(json.dumps({'sessionId': 'new-thread', 'pid': 42}))
        self.assert_refused()

    def test_pending_claude_refuses_after_a_conversation_starts(self):
        self.entry.pop('registry')
        self.entry.update(thread='pending-42-123', pending_conversation=True)
        self.registry.write_text(json.dumps({'sessionId': 'new-thread', 'pid': 42, 'kind': 'interactive'}))
        self.assert_refused()

    def test_pending_claude_ignores_a_registry_discovery_would_not_bind(self):
        self.entry.pop('registry')
        self.entry.update(thread='pending-42-123', pending_conversation=True)
        for registry in ({'sessionId': 'other', 'pid': 42, 'kind': 'print'}, {'sessionId': 'other', 'pid': 7, 'kind': 'interactive'}):
            with self.subTest(registry=registry):
                self.registry.write_text(json.dumps(registry))
                terminal_input.verify(self.entry, self.run)

    def test_replaced_process_refuses_even_if_the_thread_still_matches(self):
        self.started.return_value = '456'
        self.assert_refused()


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

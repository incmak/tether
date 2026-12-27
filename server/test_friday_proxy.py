"""Signaling tests with mock responses and an isolated HTTP worker fixture."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch
import urllib.error

import friday_proxy
import paths
import server


SPLIT_ERROR = ('Friday is off: Friday and Tether use different folders for notes. '
               'Set the same path settings for both services, then restart them.')


def handler(method='POST', path=friday_proxy.OFFER, body=None):
    value = server.Handler.__new__(server.Handler)
    value.path, value.command = path, method
    raw = json.dumps(body or {'sdp': 'offer', 'type': 'offer'}).encode()
    value.headers = {'Content-Length': str(len(raw)), 'Content-Type': 'application/json',
                     'Host': 'phone.test', 'Origin': 'https://phone.test', 'X-Codex-Mobile': '1'}
    value.rfile = io.BytesIO(raw)
    value.respond = Mock()
    value.deny = Mock(return_value=False)
    return value


def reply(body, status=200):
    value = Mock(status=status)
    value.read.return_value = json.dumps(body).encode()
    value.__enter__ = Mock(return_value=value)
    value.__exit__ = Mock(return_value=False)
    return value


def old_worker():
    return urllib.error.HTTPError(friday_proxy.URL + '/stores', 404, 'not found', {},
                                  io.BytesIO(b'<html>Not found</html>'))


class FridayProxyTests(unittest.TestCase):
    def setUp(self):
        self.logs = self.enterContext(redirect_stderr(io.StringIO()))
        self.enterContext(patch.object(friday_proxy, '_last_stores_line', None))

    def test_compare(self):
        ours = {'notes': '/server/notes', 'cache': '/server/cache'}
        for theirs, expected in [
            (ours, ('same', [])),
            ({**ours, 'extra': '/worker/extra'}, ('same', [])),
            ({**ours, 'notes': '/worker/notes'}, ('split', ['notes'])),
            ({'notes': '/worker/notes', 'cache': '/worker/cache'}, ('split', ['cache', 'notes'])),
            ([], ('unchecked', [])),
            ({'notes': '/worker/notes'}, ('unchecked', [])),
            ({'notes': '/worker/notes', 'cache': 5}, ('unchecked', [])),
            ({'extra': '/worker/extra'}, ('unchecked', [])),
        ]:
            with self.subTest(theirs=theirs):
                self.assertEqual(friday_proxy.compare(ours, theirs), expected)

    def test_answer_and_patch_pass_through(self):
        answer = {'sdp': 'answer', 'type': 'answer', 'pc_id': 'peer'}
        for method, body, result in [('POST', {'sdp': 'offer', 'type': 'offer'}, answer),
                                      ('PATCH', {'pc_id': 'peer', 'candidates': []}, {})]:
            value = handler(method, body=body)
            responses = [reply({'stores': paths.shared_roots()}), reply(result)] if method == 'POST' else [reply(result)]
            with patch('urllib.request.urlopen', side_effect=responses) as upstream:
                getattr(server.Handler, 'do_' + method)(value)
            value.respond.assert_called_once_with(200, result)
            expected = [('/stores', 0.5), ('/offer', 15)] if method == 'POST' else [('/offer', 15)]
            self.assertEqual([(item.args[0].selector, item.kwargs['timeout']) for item in upstream.call_args_list],
                             expected)
            req = upstream.call_args.args[0]
            self.assertEqual(req.get_method(), method)
            self.assertEqual(req.full_url, friday_proxy.URL + '/offer')
            self.assertEqual(json.loads(req.data), body)
            self.assertEqual(upstream.call_args.kwargs['timeout'], 15)

    def test_offer_refuses_split_before_forwarding(self):
        value = handler()
        split = {**paths.shared_roots(), 'notes': '/other/notes'}
        with patch('urllib.request.urlopen', return_value=reply({'stores': split})) as upstream:
            server.Handler.do_POST(value)
        value.respond.assert_called_once_with(409, {'error': SPLIT_ERROR})
        upstream.assert_called_once()
        self.assertEqual(upstream.call_args.args[0].selector, '/stores')

    def test_offer_forwards_to_old_worker(self):
        value = handler()
        answer = {'type': 'answer'}
        with patch('urllib.request.urlopen', side_effect=[old_worker(), reply(answer)]) as upstream:
            server.Handler.do_POST(value)
        value.respond.assert_called_once_with(200, answer)
        self.assertEqual([request.args[0].selector for request in upstream.call_args_list], ['/stores', '/offer'])

    def test_auth_and_csrf_precede_upstream(self):
        for method in ('POST', 'PATCH', 'GET'):
            for change in ('signed-out', 'origin', 'header') if method != 'GET' else ('signed-out',):
                value = handler(method, friday_proxy.AGENT if method == 'GET' else friday_proxy.OFFER)
                if change == 'signed-out':
                    value.deny.return_value = True
                elif change == 'origin':
                    value.headers['Origin'] = 'https://other.test'
                else:
                    del value.headers['X-Codex-Mobile']
                with patch('urllib.request.urlopen') as upstream:
                    getattr(server.Handler, 'do_' + method)(value)
                upstream.assert_not_called()
                value.deny.assert_called_once()
                if change != 'signed-out':
                    value.respond.assert_called_once_with(403, {'error': 'Reload the page and try again.'})

    def test_limits_and_json(self):
        for method in ('POST', 'PATCH'):
            for size, status in [('0', 413), ('65537', 413), ('-1', 413), ('bad', 400)]:
                value = handler(method)
                value.headers['Content-Length'] = size
                with patch('urllib.request.urlopen') as upstream:
                    getattr(server.Handler, 'do_' + method)(value)
                self.assertEqual(value.respond.call_args.args[0], status)
                upstream.assert_not_called()
            for raw in (b'[]', b'null', b'bad', b'\xff'):
                value = handler(method)
                value.rfile = io.BytesIO(raw)
                value.headers['Content-Length'] = str(len(raw))
                with patch('urllib.request.urlopen') as upstream:
                    getattr(server.Handler, 'do_' + method)(value)
                self.assertEqual(value.respond.call_args.args[0], 400)
                upstream.assert_not_called()
            value = handler(method)
            value.headers['Content-Type'] = 'text/plain'
            with patch('urllib.request.urlopen') as upstream:
                getattr(server.Handler, 'do_' + method)(value)
            self.assertEqual(value.respond.call_args.args[0], 415)
            upstream.assert_not_called()

    def test_worker_down(self):
        for method in ('POST', 'PATCH'):
            for error in (urllib.error.URLError('refused'), TimeoutError(), ConnectionRefusedError()):
                value = handler(method)
                with patch('urllib.request.urlopen', side_effect=error):
                    getattr(server.Handler, 'do_' + method)(value)
                value.respond.assert_called_once_with(503, {'error': 'Friday is not running.'})

    def test_healthy_worker_checks_stores_and_allowlists_health(self):
        healthy = {'ok': True, 'llm': False, 'stt': True, 'tts': True}
        stores = paths.shared_roots()
        malformed = reply(None)
        malformed.read.return_value = b'not JSON'
        split = {'ok': False, 'stores': 'split', 'error': SPLIT_ERROR}
        for stores_response, state, reason in [
            (reply({'stores': stores}), 'same', ''),
            (reply({'stores': {**stores, 'notes': '/other/notes'}}), 'split', ''),
            (old_worker(), 'unchecked', 'status 404'),
            (reply({}, 503), 'unchecked', 'status 503'),
            (reply({'stores': {'notes': '/other/notes'}}), 'unchecked', 'malformed'),
            (malformed, 'unchecked', 'malformed'),
            (TimeoutError(), 'unchecked', 'timeout'),
            (urllib.error.URLError(TimeoutError()), 'unchecked', 'timeout'),
            (RuntimeError(), 'unchecked', 'worker down'),
        ]:
            with self.subTest(state=state, reason=reason):
                value = handler('GET', friday_proxy.AGENT)
                upstream_health = reply({**healthy, 'stores': stores, 'future': '/private/data'})
                with patch('urllib.request.urlopen', side_effect=[upstream_health, stores_response]) as upstream, \
                        patch.object(friday_proxy, '_last_stores_line', None):
                    server.Handler.do_GET(value)
                value.respond.assert_called_once_with(200, split if state == 'split' else {**healthy, 'stores': state})
                self.assertNotIn('/', json.dumps(value.respond.call_args.args[1]))
                self.assertEqual([(item.args[0].selector, item.kwargs['timeout']) for item in upstream.call_args_list],
                                 [('/health', 1), ('/stores', 0.5)])
                if reason:
                    self.assertEqual(self.logs.getvalue().splitlines()[-1], f'Friday stores: unchecked ({reason})')

    def test_unhealthy_worker_does_not_check_stores(self):
        for upstream_reply in (reply({'ok': True}, 500), reply([]), reply({'ok': False, 'llm': False}),
                               urllib.error.URLError('refused')):
            value = handler('GET', friday_proxy.AGENT)
            with patch('urllib.request.urlopen', side_effect=[upstream_reply]) as upstream:
                server.Handler.do_GET(value)
            value.respond.assert_called_once_with(200, {'ok': False})
            upstream.assert_called_once()
            self.assertEqual(upstream.call_args.args[0].selector, '/health')
            self.assertEqual(upstream.call_args.kwargs['timeout'], 1)

    def test_logs_each_line_change_once(self):
        ours = {'notes': '/server/notes', 'cache': '/server/cache'}
        split = {'notes': '/worker/notes', 'cache': '/worker/cache'}
        moved = {'notes': '/elsewhere/notes', 'cache': '/server/cache'}
        answers = [
            (200, {'stores': ours}), (200, {'stores': ours}), (200, {'stores': split}), (200, {'stores': split}),
            (200, {'stores': moved}), (404, {}), (404, {}), (503, {}), (200, {'stores': ours}),
        ]
        with patch.object(paths, 'shared_roots', return_value=ours), \
                patch.object(friday_proxy, '_request', side_effect=answers) as request:
            for _ in answers:
                friday_proxy.check_stores()
        self.assertEqual(request.call_args_list, [call('GET', '/stores', timeout=0.5)] * len(answers))
        self.assertEqual(self.logs.getvalue().splitlines(), [
            'Friday stores: same',
            'Friday stores: split (cache): server /server/cache, worker /worker/cache, '
            '(notes): server /server/notes, worker /worker/notes',
            'Friday stores: split (notes): server /server/notes, worker /elsewhere/notes',
            'Friday stores: unchecked (status 404)',
            'Friday stores: unchecked (status 503)',
            'Friday stores: same',
        ])

    def test_worker_error_pass_through(self):
        value = handler('PATCH')
        error = urllib.error.HTTPError(friday_proxy.URL, 404, 'not found', {}, io.BytesIO(b'{"detail":"Peer connection not found"}'))
        with patch('urllib.request.urlopen', side_effect=error):
            server.Handler.do_PATCH(value)
        value.respond.assert_called_once_with(404, {'detail': 'Peer connection not found'})

    def test_exact_routes(self):
        self.assertTrue(friday_proxy.handles(friday_proxy.OFFER + '?x=1'))
        self.assertFalse(friday_proxy.handles('/mobile/api/live/state'))
        value = handler('PATCH', friday_proxy.AGENT)
        server.Handler.do_PATCH(value)
        self.assertEqual(value.respond.call_args.args[0], 404)


class FridayStoreProcessTests(unittest.TestCase):
    def test_get_checks_real_paths_across_worker_processes(self):
        worker_code = '''
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import paths

class Worker(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/health':
            body = {'ok': True}
        elif self.path == '/stores':
            body = {'stores': paths.shared_roots()}
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def log_message(self, *_):
        pass

with HTTPServer(('127.0.0.1', 0), Worker) as worker:
    print(worker.server_port, flush=True)
    worker.serve_forever()
'''
        home = Path(self.enterContext(TemporaryDirectory()))
        request = friday_proxy._request

        def wait_for_answer(method, path, body=None, timeout=None):
            return request(method, path, body, timeout=None)  # the subject is the answer, not the time it takes

        env = {'PATH': os.defpath, 'HOME': str(home), 'NO_PROXY': '127.0.0.1'}
        with patch.dict(os.environ, env, clear=True), patch.multiple(
                paths, TETHER=home / '.tether', CONFIG=home / '.config/mobile-tmux',
                CACHE=home / '.cache/mobile-tmux'), patch.object(friday_proxy, '_last_stores_line', None), \
                patch.object(friday_proxy, '_request', wait_for_answer), redirect_stderr(io.StringIO()):
            for override, expected in [
                ({}, {'ok': True, 'stores': 'same'}),
                ({'TETHER_FRIDAY_NOTES': str(home / 'other-notes')},
                 {'ok': False, 'stores': 'split', 'error': SPLIT_ERROR}),
            ]:
                with subprocess.Popen([sys.executable, '-c', worker_code], cwd=Path(__file__).resolve().parent,
                                      env={**env, **override}, stdout=subprocess.PIPE, text=True) as worker:
                    try:
                        port = worker.stdout.readline().strip()  # empty when the worker exits first
                        self.assertTrue(port, 'Worker did not print its port')
                        value = handler('GET', friday_proxy.AGENT)
                        with patch.object(friday_proxy, 'URL', f'http://127.0.0.1:{port}'):
                            server.Handler.do_GET(value)
                        value.respond.assert_called_once_with(200, expected)
                    finally:
                        worker.kill()
                        worker.wait()


if __name__ == '__main__':
    unittest.main()

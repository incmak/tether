import unittest_isolated  # noqa: F401
from contextlib import closing
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import re
import select
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch


KEY = b'gemini-proxy-test-key-not-a-secret'
TOKEN = 'test-proxy-token'
TARGET = '/v1beta/models/gemini-3.1-pro-preview:streamGenerateContent?alt=sse'
SCRIPT = Path(__file__).with_name('gemini_proxy.py')
TIMEOUT = 5


def wait_for_port_to_close(connection, address):
    # The process must close an already open socket and stop accepting new ones.
    if connection.recv(1) != b'':
        raise AssertionError('The proxy did not close the idle connection.')
    try:
        with socket.create_connection(address, timeout=TIMEOUT):
            raise AssertionError('The proxy still accepts connections.')
    except ConnectionRefusedError:
        pass


def serve(test, server):
    test.addCleanup(server.server_close)
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
    thread.start()
    test.addCleanup(thread.join, TIMEOUT)
    test.addCleanup(server.shutdown)
    return server.server_address


class UpstreamHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length']))
        self.server.requests.put((self.path, dict(self.headers.items()), body))
        self.server.respond(self)

    def log_message(self, *args):
        pass


class GeminiProxyTest(unittest.TestCase):
    def setUp(self):
        import gemini_proxy

        self.upstream = ThreadingHTTPServer(('127.0.0.1', 0), UpstreamHandler)
        self.upstream.requests = queue.Queue()
        self.upstream.respond = self.reply
        address = serve(self, self.upstream)
        self.factory = self.enterContext(patch.object(
            gemini_proxy, 'upstream_connection',
            side_effect=lambda: http.client.HTTPConnection(*address, timeout=TIMEOUT),
        ))
        self.address = serve(self, gemini_proxy.ProxyServer(KEY, TOKEN))
        self.headers = [('Host', f'127.0.0.1:{self.address[1]}'),
                        ('X-Goog-Api-Key', TOKEN), ('Content-Length', '0')]

    @staticmethod
    def reply(handler, status=200, body=b'data: {}\r\n\r\n', content_type=None):
        handler.send_response(status)
        if content_type:
            handler.send_header('Content-Type', content_type)
        handler.send_header('Content-Length', str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def request(self, path=TARGET, headers=None, body=b'', method='POST'):
        client = self.enterContext(closing(http.client.HTTPConnection(*self.address, timeout=TIMEOUT)))
        client.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for name, value in self.headers if headers is None else headers:
            client.putheader(name, value)
        client.endheaders(body)
        return self.enterContext(client.getresponse())

    def test_forwards_only_the_allowed_headers_and_preserves_path_and_body(self):
        body = b'{"contents":[]}'
        headers = self.headers[:2] + [
            ('Content-Length', str(len(body))), ('Content-Type', 'application/json'),
            ('User-Agent', 'test agy'), ('X-Goog-Api-Client', 'test Gemini client'),
            ('Accept-Encoding', 'gzip'), ('Cookie', 'local=private'), ('X-Local', 'private'),
        ]
        response = self.request(headers=headers, body=body)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader('Content-Type'), 'text/event-stream')
        self.assertEqual(response.getheader('Connection'), 'close')
        self.assertIsNone(response.getheader('Content-Length'))
        self.assertNotIn(KEY, response.read())
        path, received, received_body = self.upstream.requests.get_nowait()
        self.assertEqual((path, received_body), (TARGET, body))
        self.assertEqual({name.lower(): value for name, value in received.items()}, {
            'host': f'127.0.0.1:{self.upstream.server_port}',
            'content-length': str(len(body)), 'content-type': 'application/json',
            'user-agent': 'test agy', 'x-goog-api-client': 'test Gemini client',
            'accept-encoding': 'identity', 'x-goog-api-key': KEY.decode('ascii'),
        })

    def test_streams_an_event_before_upstream_sends_the_next(self):
        first = b'data: {"event":1}\r\n\r\n'
        second = b'data: {"event":2}\r\n\r\n'
        send_second = threading.Event()
        self.addCleanup(send_second.set)

        def send_event(handler, event):
            handler.wfile.write(f'{len(event):x}\r\n'.encode() + event + b'\r\n')
            handler.wfile.flush()

        def respond(handler):
            handler.send_response(201)
            handler.send_header('Content-Type', 'text/event-stream; charset=utf-8')
            handler.send_header('Transfer-Encoding', 'chunked')
            handler.end_headers()
            send_event(handler, first)
            if send_second.wait(TIMEOUT):
                send_event(handler, second)
            handler.wfile.write(b'0\r\n\r\n')

        self.upstream.respond = respond
        response = self.request()
        self.assertEqual(response.status, 201)
        self.assertEqual(response.getheader('Content-Type'), 'text/event-stream; charset=utf-8')
        self.assertIsNone(response.getheader('Transfer-Encoding'))
        self.assertEqual(response.read(len(first)), first)
        send_second.set()
        self.assertEqual(response.read(), second)

    def test_client_disconnect_closes_an_idle_upstream_stream(self):
        for reset in (False, True):
            with self.subTest(reset=reset):
                self.check_client_disconnect(reset)

    def check_client_disconnect(self, reset):
        upstream_closed = threading.Event()

        def respond(handler):
            handler.send_response(200)
            handler.end_headers()
            handler.wfile.write(b'data: {}\n\n')
            if select.select([handler.connection], [], [], TIMEOUT)[0] and handler.connection.recv(1) == b'':
                upstream_closed.set()

        self.upstream.respond = respond
        with socket.create_connection(self.address, timeout=TIMEOUT) as client:
            request = f'POST {TARGET} HTTP/1.1\r\n'
            request += ''.join(f'{name}: {value}\r\n' for name, value in self.headers)
            client.sendall((request + '\r\n').encode())
            with http.client.HTTPResponse(client) as response:
                response.begin()
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read(10), b'data: {}\n\n')
            if reset:
                client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
        self.assertTrue(upstream_closed.wait(TIMEOUT), 'Upstream stayed open after the client closed.')

    def test_refuses_invalid_requests_before_connecting_upstream(self):
        host, key, length = self.headers
        for name, path, headers, method, status in (
            ('wrong host', TARGET, [('Host', 'localhost'), key, length], 'POST', 400),
            ('wrong token', TARGET, [host, ('X-Goog-Api-Key', 'not-the-token'), length], 'POST', 401),
            ('missing token', TARGET, [host, length], 'POST', 401),
            ('duplicate token', TARGET, [host, key, key, length], 'POST', 401),
            ('authorization', TARGET, self.headers + [('Authorization', '')], 'POST', 401),
            ('method', TARGET, self.headers, 'GET', (405, 501)),
            ('other action', TARGET.replace('streamGenerateContent', 'generateContent'), self.headers, 'POST', 404),
            ('wrong query', TARGET.replace('alt=sse', 'key=x'), self.headers, 'POST', 404),
            ('extra query', TARGET + '&other=x', self.headers, 'POST', 404),
            ('dot segment', TARGET.replace('/models/', '/models/../'), self.headers, 'POST', 404),
            ('double slash', '/' + TARGET, self.headers, 'POST', 404),
            ('absolute target', f'http://{host[1]}{TARGET}', self.headers, 'POST', 404),
            ('chunked', TARGET, self.headers + [('Transfer-Encoding', 'chunked')], 'POST', 411),
            ('missing length', TARGET, [host, key], 'POST', 411),
            ('duplicate length', TARGET, [host, key, length, length], 'POST', 411),
            ('invalid length', TARGET, [host, key, ('Content-Length', '+1')], 'POST', 411),
            ('large length', TARGET, [host, key, ('Content-Length', str(32 * 1024 * 1024 + 1))], 'POST', 413),
        ):
            with self.subTest(name=name):
                response = self.request(path, headers, method=method)
                allowed = status if isinstance(status, tuple) else (status,)
                self.assertIn(response.status, allowed)
                self.assertEqual(response.getheader('Connection'), 'close')
                self.assertFalse(any(name.lower().startswith('access-control-') for name, _ in response.getheaders()))
                error = json.load(response)['error']
                self.assertEqual(error['code'], response.status)
                self.assertTrue(error['message'])
                if response.status == 404:  # agy shows this text: it must name what refused the feature
                    self.assertIn('local Gemini proxy allows only streamGenerateContent', error['message'])
                self.assertTrue(error['status'])
                self.factory.assert_not_called()

    def test_rejects_a_short_body_before_connecting_upstream(self):
        with socket.create_connection(self.address, timeout=TIMEOUT) as client:
            host, key, _ = self.headers
            request = (f'POST {TARGET} HTTP/1.1\r\nHost: {host[1]}\r\n'
                       f'X-Goog-Api-Key: {key[1]}\r\nContent-Length: 2\r\n\r\nx')
            client.sendall(request.encode())
            client.shutdown(socket.SHUT_WR)
            with http.client.HTTPResponse(client) as response:
                response.begin()
                self.assertEqual(response.status, 400)
                self.assertEqual(json.load(response)['error']['code'], 400)
        self.factory.assert_not_called()

    def test_ninth_request_is_refused_until_a_slot_opens(self):
        release = threading.Event()
        self.addCleanup(release.set)
        self.upstream.respond = lambda handler: (release.wait(TIMEOUT), self.reply(handler))
        clients = []
        for _ in range(8):
            client = self.enterContext(closing(http.client.HTTPConnection(*self.address, timeout=TIMEOUT)))
            client.request('POST', TARGET, body=b'', headers=dict(self.headers))
            self.upstream.requests.get(timeout=TIMEOUT)
            clients.append(client)
        response = self.request()
        self.assertEqual(response.status, 503)
        self.assertEqual(json.load(response)['error']['code'], 503)
        self.assertEqual(self.factory.call_count, 8)
        release.set()
        for client in clients:
            with client.getresponse() as response:
                self.assertEqual(response.read(), b'data: {}\r\n\r\n')
        self.assertEqual(self.request().status, 200)

    def test_upstream_error_redacts_all_occurrences_of_the_key(self):
        self.upstream.respond = lambda handler: self.reply(
            handler, 403, b'Key ' + KEY + b' refused: ' + KEY, 'text/plain',
        )
        response = self.request()
        self.assertEqual(response.status, 403)
        self.assertEqual(response.getheader('Content-Type'), 'text/plain')
        self.assertEqual(response.read(), b'Key [redacted] refused: [redacted]')

    def test_upstream_connection_failure_returns_a_fixed_error(self):
        self.factory.side_effect = OSError(KEY.decode('ascii'))
        response = self.request()
        self.assertEqual(response.status, 502)
        self.assertEqual(json.load(response), {'error': {
            'code': 502, 'message': 'The local Gemini proxy could not reach Google.', 'status': 'UNAVAILABLE',
        }})


    def test_a_ledger_proxy_records_the_usage_of_each_relayed_reply(self):
        import gemini_proxy

        ledger = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'ledger'
        address = serve(self, gemini_proxy.ProxyServer(KEY, TOKEN, gemini_proxy.open_ledger(str(ledger))))
        self.address = address
        self.headers[0] = ('Host', f'127.0.0.1:{address[1]}')
        stream = (b'data: {"usageMetadata": {"promptTokenCount": 3}}\r\n\r\n'
                  b'data: {"usageMetadata": {"promptTokenCount": 9, "candidatesTokenCount": 4}}\r\n\r\n')
        self.upstream.respond = lambda handler: self.reply(handler, body=stream)
        self.request().read()
        self.upstream.respond = self.reply
        self.request().read()  # a reply without usage counts as uncounted, never as free
        # The handler writes the line before it closes the socket, so read() at EOF comes after it.
        rows = [json.loads(line) for file in ledger.glob('*.jsonl') for line in file.read_text().splitlines()]
        self.assertEqual([(row['model'], row.get('prompt'), row.get('candidates'), row.get('uncounted'))
                          for row in rows],
                         [('gemini-3.1-pro-preview', 9, 4, None), ('gemini-3.1-pro-preview', None, None, True)])

    def test_after_a_failed_ledger_write_the_proxy_refuses_more_requests(self):
        import gemini_proxy

        ledger = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'ledger'
        address = serve(self, gemini_proxy.ProxyServer(KEY, TOKEN, gemini_proxy.open_ledger(str(ledger))))
        self.headers[0] = ('Host', f'127.0.0.1:{address[1]}')
        self.address = address
        with patch.object(gemini_proxy, 'write_ledger', side_effect=OSError('disk full')):
            first = self.request()
            self.assertEqual(first.status, 200)
            first.read()  # the handler records before it closes the socket
        self.upstream.requests.get_nowait()
        response = self.request()  # the ledger works again, but the lost line stays lost: keep refusing
        self.assertEqual(response.status, 503)
        self.assertIn(b'spend ledger', response.read())
        self.assertTrue(self.upstream.requests.empty())

    def test_a_request_refuses_when_the_ledger_folder_cannot_be_written(self):
        import gemini_proxy

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ledger = root / 'ledger'
        address = serve(self, gemini_proxy.ProxyServer(KEY, TOKEN, gemini_proxy.open_ledger(str(ledger))))
        self.headers[0] = ('Host', f'127.0.0.1:{address[1]}')
        self.address = address
        ledger.rmdir()
        ledger.write_text('')  # a file where the folder was: no ledger can be written
        response = self.request()
        self.assertEqual(response.status, 503)
        response.read()
        self.assertTrue(self.upstream.requests.empty())


class GeminiProxyProcessTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.keyfile = self.folder / 'api key'

    def test_handoff_closes_stdout_and_proxy_stops_when_its_parent_exits(self):
        self.keyfile.write_bytes(b' ' + KEY + b'\n')
        owner_script = '''
import os, subprocess, sys
subprocess.Popen([sys.executable, '-I', *sys.argv[1:], str(os.getpid())],
                 stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
os.close(1)
sys.stdin.buffer.read(1)
'''
        with subprocess.Popen([sys.executable, '-c', owner_script, str(SCRIPT), str(self.keyfile)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as owner:
            try:
                self.assertTrue(select.select([owner.stdout], [], [], TIMEOUT)[0], 'No proxy handoff.')
                handoff = owner.stdout.readline()
                self.assertIsNotNone(re.fullmatch(rb'[0-9]+ [A-Za-z0-9_-]{43}\n', handoff))
                self.assertTrue(select.select([owner.stdout], [], [], TIMEOUT)[0], 'The handoff never reached EOF.')
                self.assertEqual(owner.stdout.read(1), b'')
                address = ('127.0.0.1', int(handoff.split()[0]))
                with socket.create_connection(address, timeout=TIMEOUT) as client:
                    owner.stdin.close()
                    self.assertEqual(owner.wait(timeout=TIMEOUT), 0)
                    wait_for_port_to_close(client, address)
            finally:
                if owner.poll() is None:
                    owner.kill()

    def test_bad_key_files_fail_without_output(self):
        invalid = self.folder / 'invalid'
        invalid.write_bytes(b'x' * 257)
        symlink = self.folder / 'symlink'
        self.keyfile.write_bytes(KEY)
        symlink.symlink_to(self.keyfile)
        fifo = self.folder / 'key fifo'
        os.mkfifo(fifo)
        for path in (invalid, symlink, fifo, self.folder, self.folder / 'missing'):
            with self.subTest(file=path.name):
                result = subprocess.run([sys.executable, '-I', str(SCRIPT), str(path), str(os.getpid())],
                                        capture_output=True, timeout=TIMEOUT)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (1, b'', b''))

    def test_wrong_parent_fails_without_output(self):
        self.keyfile.write_bytes(KEY)
        result = subprocess.run([sys.executable, '-I', str(SCRIPT), str(self.keyfile), '0'],
                                capture_output=True, timeout=TIMEOUT)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (1, b'', b''))

    def test_an_unusable_ledger_fails_without_output(self):
        self.keyfile.write_bytes(KEY)
        plain = self.folder / 'plain'
        plain.write_text('')
        for ledger in (plain, plain / 'below'):
            with self.subTest(ledger=ledger.name):
                result = subprocess.run([sys.executable, '-I', str(SCRIPT), str(self.keyfile), str(os.getpid()),
                                         str(ledger)], capture_output=True, timeout=TIMEOUT)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (1, b'', b''))

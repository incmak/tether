"""Keep the Gemini API key out of the Antigravity process and its tools."""

from contextlib import ExitStack, closing
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import secrets
import selectors
import socket
import ssl
import stat
import sys
import threading
import time


UPSTREAM_HOST = 'generativelanguage.googleapis.com'
REFUSED_SHAPE = ('Tether\'s local Gemini proxy allows only streamGenerateContent requests (B1001). '
                 'Report the Antigravity feature that failed.')
TARGET = re.compile(r'/v1beta/models/[A-Za-z0-9][A-Za-z0-9._-]{0,127}:streamGenerateContent\?alt=sse')
MAX_BODY = 32 * 1024 * 1024
MAX_ERROR_BODY = 1024 * 1024
FORWARDED_HEADERS = ('Content-Type', 'User-Agent', 'X-Goog-Api-Client')
UPSTREAM_ERRORS = (OSError, http.client.HTTPException)


def upstream_connection():
    return http.client.HTTPSConnection(UPSTREAM_HOST, 443, context=ssl.create_default_context(), timeout=600)


class ProxyHandler(BaseHTTPRequestHandler):
    timeout = 60

    def log_message(self, *args):
        pass

    def log_error(self, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        # The base HTTP parser can include the raw request in its error strings.
        status = 'UNIMPLEMENTED' if code == 501 else 'INVALID_ARGUMENT'
        self.reject(code, 'Unsupported HTTP request.' if code == 501 else 'Invalid HTTP request.', status)

    def reject(self, code, message, status='INVALID_ARGUMENT'):
        body = json.dumps({'error': {'code': code, 'message': message, 'status': status}}).encode('ascii')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Connection', 'close')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def do_POST(self):
        host = f'127.0.0.1:{self.server.server_port}'
        if self.headers.get_all('Host') != [host]:
            return self.reject(400, 'Invalid Host header.')
        keys = self.headers.get_all('X-Goog-Api-Key', [])
        if ('Authorization' in self.headers or len(keys) != 1
                or not hmac.compare_digest(keys[0].encode('latin-1'), self.server.token)):
            return self.reject(401, 'Invalid proxy token.', 'UNAUTHENTICATED')
        if self.headers.defects:
            return self.reject(400, 'Invalid HTTP headers.')

        # BaseHTTPRequestHandler normalizes leading slashes in self.path.
        _, _, target_and_version = self.requestline.partition(' ')
        target, _, _ = target_and_version.partition(' ')
        if not TARGET.fullmatch(target):
            return self.reject(404, REFUSED_SHAPE, 'NOT_FOUND')

        lengths = self.headers.get_all('Content-Length', [])
        if ('Transfer-Encoding' in self.headers or len(lengths) != 1
                or not re.fullmatch(r'[0-9]+', lengths[0])):
            return self.reject(411, 'A valid Content-Length is required.')
        digits = lengths[0].lstrip('0') or '0'
        if len(digits) > len(str(MAX_BODY)) or int(digits) > MAX_BODY:
            return self.reject(413, 'The request body is too large.', 'RESOURCE_EXHAUSTED')
        if not self.server.slots.acquire(blocking=False):
            return self.reject(503, 'The local Gemini proxy is busy.', 'UNAVAILABLE')

        try:
            length = int(digits)
            body = self.rfile.read(length)
            if len(body) != length:
                return self.reject(400, 'The request body is incomplete.')
            self.forward(target, body)
        finally:
            self.server.slots.release()

    def forward(self, target, body):
        headers = {name: self.headers[name] for name in FORWARDED_HEADERS if name in self.headers}
        headers.update({'Accept-Encoding': 'identity', 'Content-Length': str(len(body)),
                        'x-goog-api-key': self.server.key.decode('ascii')})
        with ExitStack() as cleanup:
            try:
                connection = cleanup.enter_context(closing(upstream_connection()))
                connection.request('POST', target, body=body, headers=headers)
                # Keep the socket reference even if getresponse() transfers it to the response.
                done = threading.Event()
                cleanup.callback(done.set)
                threading.Thread(target=self.cancel_on_disconnect, args=(connection.sock, done), daemon=True).start()
                response = connection.getresponse()
            except UPSTREAM_ERRORS:
                return self.reject(502, 'The local Gemini proxy could not reach Google.', 'UNAVAILABLE')
            with response:
                self.relay(response)

    def cancel_on_disconnect(self, upstream_socket, done):
        # Writes alone cannot detect a disconnect while an SSE read waits for the next event.
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(self.connection, selectors.EVENT_READ)
                while not done.is_set():
                    if not selector.select(timeout=0.25) or done.is_set():
                        continue
                    try:
                        if self.connection.recv(65536):
                            continue
                    except ConnectionResetError:
                        pass
                    upstream_socket.shutdown(socket.SHUT_RDWR)
                    return
        except (OSError, ValueError):
            # The handler can close either socket before the watcher runs.
            pass

    def relay(self, response):
        try:
            success = 200 <= response.status < 300
            content_type = response.getheader('Content-Type')
            self.send_response(response.status)
            if content_type or success:
                self.send_header('Content-Type', content_type or 'text/event-stream')
            self.send_header('Connection', 'close')
            self.end_headers()
            if success:
                while chunk := response.read1(65536):
                    self.wfile.write(chunk)
                    self.wfile.flush()
            else:
                body = response.read(MAX_ERROR_BODY)
                self.wfile.write(body.replace(self.server.key, b'[redacted]'))
        except UPSTREAM_ERRORS:
            # The response has started. Close both sides without emitting another status.
            pass


class ProxyServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, key, token):
        self.key = key
        self.token = token.encode('ascii')
        self.slots = threading.BoundedSemaphore(8)
        super().__init__(('127.0.0.1', 0), ProxyHandler)

    def handle_error(self, request, client_address):
        pass


def read_key(path):
    # Non-blocking open also lets us reject a FIFO before any read.
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            return None
        key = stream.read().strip()
    return key if re.fullmatch(rb'[!-~]{20,256}', key) else None


def watch_parent(parent_pid):
    while os.getppid() == parent_pid:
        time.sleep(0.5)
    os._exit(0)


def main():
    try:
        _, keyfile, parent = sys.argv
        key = read_key(keyfile)
        parent_pid = int(parent)
        if key is None or os.getppid() != parent_pid:
            return 1
        token = secrets.token_urlsafe(32)
        with ProxyServer(key, token) as server:
            print(f'{server.server_port} {token}', flush=True)
            with open(os.devnull, 'wb') as sink:
                os.dup2(sink.fileno(), 1)
            threading.Thread(target=watch_parent, args=(parent_pid,), daemon=True).start()
            server.serve_forever()
    except (Exception, KeyboardInterrupt):
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())

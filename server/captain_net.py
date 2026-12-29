#!/usr/bin/env python3
"""The one way out of a Captain helper's box: a proxy that opens connections to Claude's API and nothing else.

The box has no network (captain_box.py). Tether listens on a Unix socket that is bound into the box (Door). Inside,
this file runs as a script: it listens on the box's own 127.0.0.1, passes each connection to that socket, and runs the
helper. Tether reads one CONNECT line and refuses every host that is not in HOSTS, so a helper cannot reach this
machine's own services, the cloud's metadata address, or any other site.
"""
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading

HOSTS = ('api.anthropic.com',)
SOCKET = '/captain.sock'
PORT = 3128
MAX_HEAD = 16384
MAX_OPEN = 32  # connections of one helper


def _copy(source, target):
    try:
        while data := source.recv(65536):
            target.sendall(data)
    except OSError:
        pass
    finally:
        try:
            target.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _join(one, two):
    back = threading.Thread(target=_copy, args=(two, one), daemon=True)
    back.start()
    _copy(one, two)
    back.join()


def _listen(server, handle):
    """At most MAX_OPEN connections are accepted at once; the others wait in the socket's short queue."""
    room = threading.BoundedSemaphore(MAX_OPEN)

    def serve(client):
        try:
            handle(client)
        finally:
            room.release()
    while True:
        room.acquire()  # before accept(): an accepted connection already takes a file and a thread
        try:
            client, _ = server.accept()
        except OSError:
            return
        threading.Thread(target=serve, args=(client,), daemon=True).start()


class Door:
    """Tether's side: `path` is the socket to bind into one box."""

    def __enter__(self):
        self.folder = tempfile.mkdtemp(prefix='captain-net-')
        self.path = os.path.join(self.folder, 's')
        self.server = socket.socket(socket.AF_UNIX)
        self.server.bind(self.path)
        self.server.listen(32)
        threading.Thread(target=_listen, args=(self.server, self._serve), daemon=True, name='captain-net').start()
        return self

    def __exit__(self, *_):
        try:
            self.server.shutdown(socket.SHUT_RDWR)  # wakes accept()
        except OSError:
            pass
        self.server.close()
        shutil.rmtree(self.folder, ignore_errors=True)

    @staticmethod
    def _serve(client):
        with client:
            try:
                client.settimeout(30)
                head = b''
                while b'\r\n\r\n' not in head:
                    part = client.recv(4096)
                    if not part or len(head) > MAX_HEAD:
                        return
                    head += part
                head, rest = head.split(b'\r\n\r\n', 1)
                words = head.split(b'\r\n', 1)[0].decode('latin-1').split()
                host, _, port = words[1].rpartition(':') if len(words) == 3 and words[0] == 'CONNECT' else ('', '', '')
                if host.lower() not in HOSTS or port != '443':
                    client.sendall(b'HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n')
                    return
                with socket.create_connection((host, 443), timeout=30) as far:
                    far.settimeout(None)
                    client.settimeout(None)
                    client.sendall(b'HTTP/1.1 200 Connection established\r\n\r\n')
                    if rest:
                        far.sendall(rest)
                    _join(client, far)
            except OSError:
                pass


def _forward(client):
    with client, socket.socket(socket.AF_UNIX) as door:
        try:
            door.connect(SOCKET)
        except OSError:
            return
        _join(client, door)


if __name__ == '__main__':
    inside = socket.create_server(('127.0.0.1', PORT))
    threading.Thread(target=_listen, args=(inside, _forward), daemon=True).start()
    sys.exit(subprocess.run(sys.argv[1:]).returncode)

"""A stand-in for the Tether server in host socket tests: it listens on a TCP port, like server.py does.

The host accepts a socket client only when that client holds the single LISTEN socket on the port and runs the
script named by --server-script. Tests pass this file as --server-script and its port as --port.

stdout: first {"port": N}, then one line per socket line received: {"recv": obj}, and {"eof": true} at the end.
stdin: one JSON command per line: {"connect": SOCKET_PATH}, {"send": obj}, {"close": true}, and
{"unlisten": true}, which closes the TCP listener (as a Tether restart does) and keeps the socket client open.
"""
import json
from pathlib import Path
import socket
import sys
import threading

SERVER_DIR = Path(__file__).resolve().parents[2]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import agy_acp_host

lock = threading.Lock()


def out(obj):
    with lock:
        sys.stdout.write(json.dumps(obj) + '\n')
        sys.stdout.flush()


def read_socket(sock):
    reader = sock.makefile('rb')
    try:
        for line in reader:
            try:
                out({'recv': json.loads(line)})
            except ValueError:
                out({'recv_raw': line.decode(errors='replace')})
    except ConnectionResetError:
        pass  # the host exited with a line from here still unread: that is the end of the stream too
    out({'eof': True})


def main():
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(('127.0.0.1', int(sys.argv[1]) if len(sys.argv) > 1 else 0))
    listener.listen(1)
    out({'port': listener.getsockname()[1]})
    conn = None
    clients = {}
    for line in sys.stdin:
        command = json.loads(line)
        if 'connect' in command:
            conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            conn.connect(command['connect'])
            threading.Thread(target=read_socket, args=(conn,), daemon=True).start()
        elif 'send' in command:
            try:
                conn.sendall((json.dumps(command['send']) + '\n').encode())
            except (BrokenPipeError, ConnectionResetError):
                pass  # the host has exited: read_socket reports the end, and this process must live to print it
        elif 'open' in command:
            name = command['open']
            client = agy_acp_host.HostClient(
                command['socket'],
                on_event=lambda ev, n=name: out({'client': n, 'event': ev}),
                on_close=lambda reason, n=name: out({'client': n, 'closed': reason}),
                default_timeout=None,  # a busy machine must not end a request; see "expire"
            )
            clients[name] = client
            out({'opened': name})
        elif 'req' in command:
            name = command['req']
            req = dict(command['request'])
            rid = req.pop('id', None)
            op = req.pop('op')
            raise_on_reply = command.get('raise_on_reply', False)

            def on_rep(reply, n=name, boom=raise_on_reply):
                out({'client': n, 'settled': reply})
                if boom:
                    raise RuntimeError('injected HostClient on_reply failure')

            clients[name].send(op, rid=rid, on_reply=on_rep, **req)
        elif 'expire' in command:  # the deadline of one open request passes now
            client = clients[command['expire']]
            key = client._wire_key(command['id'])
            client._on_timeout(key, client._open[key]['token'])
        elif 'close_client' in command:
            client = clients.pop(command['close_client'], None)
            if client is not None:
                client.close()
        elif 'unlisten' in command:
            listener.close()
            out({'unlistened': True})
        elif 'close' in command and conn is not None:
            conn.shutdown(socket.SHUT_RDWR)  # the reader's file object keeps the descriptor open past close()
            conn.close()
            conn = None


if __name__ == '__main__':
    main()

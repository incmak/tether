"""Isolate port probes in installer subprocesses launched by the shared fixture."""
from os.path import basename
import sys


if basename(sys.argv[0]) == 'install.py':
    from pathlib import Path
    import socket
    from unittest.mock import MagicMock

    read_text = Path.read_text
    socket_tables = {Path('/proc/net/tcp'), Path('/proc/net/tcp6')}

    def read_without_host_sockets(path, *args, **kwargs):
        if path in socket_tables:
            return ''
        return read_text(path, *args, **kwargs)

    Path.read_text = read_without_host_sockets
    socket.socket = MagicMock()

"""The relay that runs inside the Selkies container (selkies/cdp_pipe.py), with a small stand-in for Chromium."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest

RELAY = Path(__file__).with_name('selkies') / 'cdp_pipe.py'
# Reads its pipe slowly in small parts, as a busy Chromium does, then echoes the message.
CHROMIUM = '''
import os, time
data = b''
while not data.endswith(b'\\0'):
    data += os.read(3, 4096)
    time.sleep(0.0002)
while data:
    data = data[os.write(4, data):]
time.sleep(30)
'''


class CdpPipeTests(unittest.TestCase):
    def test_a_message_larger_than_the_pipe_arrives_whole(self):
        with tempfile.TemporaryDirectory() as folder:
            sock, script = Path(folder) / 'cdp.sock', Path(folder) / 'chromium'
            script.write_text(f'#!{sys.executable}\n{CHROMIUM}')
            script.chmod(0o700)
            relay = subprocess.Popen([sys.executable, str(RELAY), str(script)], start_new_session=True,
                                     env={**os.environ, 'TETHER_CDP_SOCK': str(sock)})
            try:
                deadline = time.monotonic() + 10
                while not sock.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                message = bytes(range(1, 251)) * 2000 + b'\0'  # 500 kB; a pipe holds 64 kB
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.settimeout(10)
                    client.connect(str(sock))
                    client.sendall(message)
                    got = b''
                    while len(got) < len(message) and (part := client.recv(65536)):
                        got += part
                self.assertTrue(got == message, f'{len(got)} of {len(message)} bytes')
            finally:
                os.killpg(relay.pid, 9)
                relay.wait()


if __name__ == '__main__':
    unittest.main()

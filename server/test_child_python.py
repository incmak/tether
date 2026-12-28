"""The server can run on one Python while the commands it starts or saves name another."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import agy_acp
import agy_acp_host
import sleep_state

SERVER = Path(__file__).resolve().parent
SHOW = ('import child_python, json, os, sys, sleep_state, paths, friday_ask_read; '
        'print(json.dumps([sys.executable, paths.AGENT_PYTHON, sleep_state.command()[0], friday_ask_read.LAUNCH,'
        ' sorted(k for k in os.environ if k in ("TETHER_CHILD_PYTHON", "PYTHON_THREAD_INHERIT_CONTEXT")),'
        ' child_python.described()]))')


class ChildPythonTest(unittest.TestCase):
    def run_server_python(self, **env):
        base = {k: v for k, v in os.environ.items() if k not in ('TETHER_CHILD_PYTHON', 'TETHER_AGENT_PYTHON')}
        return subprocess.run([sys.executable, '-B', '-c', SHOW], cwd=SERVER, env={**base, **env},
                              capture_output=True, text=True, timeout=60)

    def test_every_outgoing_command_names_the_child_python(self):
        with tempfile.TemporaryDirectory() as folder:
            child = os.path.join(folder, 'python3.12')
            os.symlink(sys.executable, child)
            done = self.run_server_python(TETHER_CHILD_PYTHON=child, PYTHON_THREAD_INHERIT_CONTEXT='0')
        self.assertEqual(done.returncode, 0, done.stderr)
        executable, agent, placeholder, launch, left, described = json.loads(done.stdout)
        self.assertEqual(executable, child)
        self.assertIn(agent, (child, '/usr/bin/python3'))
        self.assertIn(child, placeholder)
        self.assertTrue(launch.startswith(child + ' '), launch)
        self.assertEqual(left, [])
        self.assertIn(f'at {sys.executable}', described)
        self.assertIn(f'child commands use {child}', described)

    def test_without_the_setting_nothing_changes(self):
        done = self.run_server_python()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)[0], sys.executable)

    def test_a_missing_child_python_stops_the_start(self):
        done = self.run_server_python(TETHER_CHILD_PYTHON='/nonexistent/python3')
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('TETHER_CHILD_PYTHON', done.stderr)

    def test_the_server_loads_it_before_any_other_module(self):
        lines = (SERVER / 'server.py').read_text(encoding='utf-8').splitlines()
        first = next(line for line in lines if line.startswith(('import ', 'from ')))
        self.assertTrue(first.startswith('import child_python'), first)

    def test_a_host_accepts_a_free_threaded_server(self):
        for name in ('python3', 'python3.12', 'python3.14', 'python3.14t'):
            self.assertTrue(agy_acp_host.PYTHON.fullmatch(name), name)
        for name in ('python3t', 'python3.14td', 'python3.14-config', 'bash'):
            self.assertFalse(agy_acp_host.PYTHON.fullmatch(name), name)

    def test_every_process_check_accepts_a_free_threaded_python(self):
        for pattern in (agy_acp._PYTHON, sleep_state._PYTHON_NAME):
            for name in ('python3', 'python3.12', 'python3.14', 'python3.14t'):
                self.assertTrue(pattern.fullmatch(name), (pattern, name))
            for name in ('python3t', 'python3.14td', 'bash'):
                self.assertFalse(pattern.fullmatch(name), (pattern, name))


if __name__ == '__main__':
    unittest.main()

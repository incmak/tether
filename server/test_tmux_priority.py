import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import paths
import tmux_priority


class TmuxPriorityTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(tmux_priority, 'PROC', root / 'proc'))
        self.enterContext(patch.object(tmux_priority, 'CGROUPS', root / 'cgroup'))
        self.root, self.commands, self.pid = root, [], '42\n'
        self.place(f'/user.slice/user@{os.getuid()}.service/app.slice/run-r1.scope')

    def place(self, group, procs='42\n', weight='100\n'):
        folder = self.root / 'cgroup' / group.lstrip('/')
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'cgroup.procs').write_text(procs)
        (folder / 'cpu.weight').write_text(weight)
        (self.root / 'proc/42').mkdir(parents=True, exist_ok=True)
        (self.root / 'proc/42/cgroup').write_text(f'0::{group}\n')

    def run_command(self, command, **options):
        if command[0] == paths.TMUX:
            return subprocess.CompletedProcess(command, 0 if self.pid else 1, self.pid, '')
        self.commands.append(command)
        return subprocess.CompletedProcess(command, 0, '', '')

    def test_the_tmux_server_alone_in_its_scope_gets_the_weight(self):
        self.assertEqual(tmux_priority.raise_weight(self.run_command), 'run-r1.scope')
        self.assertEqual(self.commands, [['systemctl', '--user', 'set-property', '--runtime', 'run-r1.scope', 'CPUWeight=1000']])

    def test_nothing_changes_for_any_other_place_weight_or_member(self):
        own = f'/user.slice/user@{os.getuid()}.service/app.slice/'
        for name, group, more in (
                ('a pane shares the scope', own + 'run-r1.scope', {'procs': '42\n43\n'}),
                ('a chosen weight', own + 'run-r1.scope', {'weight': '20\n'}),
                ('already raised', own + 'run-r1.scope', {'weight': '1000\n'}),
                ('a service', own + 'tether.service', {}),
                ('a login session of the system manager', '/user.slice/session-5.scope', {}),
                ('another user', f'/user.slice/user@{os.getuid() + 1}.service/app.slice/run-r1.scope', {})):
            with self.subTest(name):
                self.place(group, **more)
                self.assertIsNone(tmux_priority.raise_weight(self.run_command))
        self.pid = ''  # no tmux server
        self.assertIsNone(tmux_priority.raise_weight(self.run_command))
        self.assertEqual(self.commands, [])


if __name__ == '__main__':
    unittest.main()

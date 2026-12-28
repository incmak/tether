"""Give the tmux server the CPU weight that tether.service has (B1924).

Every status, send and tab list waits for the one tmux server thread. At the default weight it had work but waited for
a CPU 40 to 73 % of the time at load 120 to 170, so each tmux command took 0.2 to 0.4 s and a list build passed 2 s."""
import logging
import os
from pathlib import Path
import re
import subprocess
import time

import paths

DEFAULT, WEIGHT = 100, 1000  # WEIGHT: as install.py gives tether.service
EVERY = 60  # a new tmux server gets the weight within this many seconds
CGROUPS, PROC = Path('/sys/fs/cgroup'), Path('/proc')


def raise_weight(run=subprocess.run):
    """Raise the weight of the tmux server's own systemd scope until that scope ends. Returns the scope, or None when
    nothing was changed: a scope with any other process in it is left alone, because a tmux built without systemd
    keeps its panes there and their builds and tests would get the priority too. So is a weight someone chose."""
    shown = run([paths.TMUX, 'display-message', '-p', '#{pid}'], capture_output=True, text=True, timeout=5)
    pid = shown.stdout.strip()
    if shown.returncode or not re.fullmatch(r'[1-9]\d*', pid):
        return None
    group = re.search(r'^0::(/.+/user@%d\.service/.+\.scope)$' % os.getuid(), (PROC / pid / 'cgroup').read_text(), re.M)
    if not group:
        return None
    folder = CGROUPS / group[1].lstrip('/')
    if (folder / 'cgroup.procs').read_text().split() != [pid] or int((folder / 'cpu.weight').read_text()) != DEFAULT:
        return None
    run(['systemctl', '--user', 'set-property', '--runtime', folder.name, f'CPUWeight={WEIGHT}'],
        check=True, capture_output=True, text=True, timeout=10)
    return folder.name


def watch():
    failed = None
    while True:
        try:
            if scope := raise_weight():
                logging.warning('Tether tmux priority: %s now has CPUWeight=%d', scope, WEIGHT)
            failed = None
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            if failed != type(exc):  # the same failure every minute is logged once
                logging.warning('Tether tmux priority: not changed: %r', exc)
            failed = type(exc)
        time.sleep(EVERY)

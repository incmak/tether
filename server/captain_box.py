"""Run one Captain helper outside every tab: capped memory, no terminals, no sign-ins, no network of this machine.

A helper is `claude -p` or a test command in a systemd scope (memory, tasks) around bubblewrap. The box starts empty
and gets only what it needs, because a list of things to hide is never complete (review, 2026-12-29: Docker's socket,
Tether on 127.0.0.1 and other programs' keys were all in reach):
- programs and a few system files, read-only; private /tmp, /dev, /proc and an empty home folder
- its own folder, writable only with write=True. The folder's .git stays read-only: Tether runs Git there outside the
  box, and a .git that a helper wrote could name commands for Git to run
- no network. A Claude helper gets one socket to captain_net.Door, which reaches Claude's API only
- Claude's short-lived access token, never the refresh token or the sign-in file
Without bubblewrap or systemd-run a helper does not start: there is no weaker mode. systemd's own InaccessiblePaths has
no effect in a user manager here and gives no error (checked 2026-12-29).
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

import captain_net
import paths

AGENT_MEMORY = '1500M'
TEST_MEMORY = '12G'  # a suite of 32,000 tests with 4 workers took 8 GB (2026-12-30)
KEEP = ('PATH', 'LANG', 'LC_ALL', 'LC_CTYPE', 'TZ', 'USER', 'LOGNAME', 'SHELL')
BUS = ('DBUS_SESSION_BUS_ADDRESS', 'XDG_RUNTIME_DIR')  # systemd-run needs these; the helper inside must not have them
SYSTEM = ('/usr', *('/etc/' + name for name in (
    'alternatives', 'ca-certificates', 'fonts', 'group', 'hosts', 'ld.so.cache', 'ld.so.conf', 'ld.so.conf.d', 'locale.alias',
    'localtime', 'mime.types', 'nsswitch.conf', 'passwd', 'python3', 'python3.12', 'ssl', 'timezone')))
LINKS = ('/bin', '/lib', '/lib64', '/sbin')
# node_modules links into the pnpm store, and a .venv into uv's Pythons.
HOME_READ = ('.local/share/pnpm/store', '.cache/ms-playwright', '.local/share/uv/python')
INSTALLED = ('node_modules', '.venv')
STATE = '/claude'  # Claude's own folder in the box
TOKEN_SPARE = 5 * 60


def missing():
    """Why helpers cannot run here, or None."""
    if not paths.SYSTEMD_RUN:
        return 'Captain needs systemd-run on the server.'
    if not shutil.which('bwrap'):
        return 'Captain needs bubblewrap (bwrap) on the server.'
    return None


def _token():
    try:
        folder = Path(os.environ.get('CLAUDE_CONFIG_DIR') or paths.HOME / '.claude')
        found = json.loads((folder / '.credentials.json').read_text())['claudeAiOauth']
        return found['accessToken'], found['expiresAt'] / 1000 - time.time()
    except (OSError, ValueError, KeyError, TypeError):
        return None, 0


def token():
    """Claude's access token. Claude itself renews an old one: one short call outside the box, with no tools."""
    value, left = _token()
    if left < TOKEN_SPARE:
        with tempfile.TemporaryDirectory(prefix='captain-token-') as empty:
            subprocess.run(['claude', '-p', '--model', 'haiku', '--tools', '', '--strict-mcp-config', '--settings',
                            '{"disableAllHooks":true}', 'Reply with: ok'], cwd=empty, stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=120)
        value, left = _token()
    if not value or left <= 0:
        raise RuntimeError('Claude is not signed in on the server.')
    return value


def environment(*, claude=False):
    """Only named variables: the server's own environment can hold keys."""
    env = {key: os.environ[key] for key in (*KEEP, *BUS) if key in os.environ}
    env.update(HOME=str(paths.HOME), TETHER_CAPTAIN_HELPER='1', TERM='dumb')
    if claude:
        proxy = f'http://127.0.0.1:{captain_net.PORT}'
        env.update(CLAUDE_CODE_OAUTH_TOKEN=token(), CLAUDE_CONFIG_DIR=STATE, HTTPS_PROXY=proxy, https_proxy=proxy,
                   CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1', DISABLE_AUTOUPDATER='1',
                   ENABLE_CLAUDEAI_MCP_SERVERS='false', CLAUDE_CODE_AUTO_CONNECT_IDE='0')
    return env


def dependencies(folder, main):
    """Installed packages of the main checkout that this worktree lacks: [(from, to)]. Makes the empty folders to show
    them in. Git ignores both names, and a tracked or already filled folder stays as it is."""
    found = []
    for name in INSTALLED:
        source, target = Path(main) / name, Path(folder) / name
        if source.is_symlink() or not source.is_dir() or target.is_symlink() or (target.exists() and any(target.iterdir())):
            continue
        ignored = subprocess.run(['git', '-C', str(main), 'check-ignore', '-q', name + '/'], capture_output=True, timeout=30)
        if ignored.returncode == 0:
            target.mkdir(exist_ok=True)
            found.append((source, target))
    return found


def command(argv, folder, *, write, memory=AGENT_MEMORY, home=None, read=(), door=None, state=None, packages=()):
    """read: more folders to show, read-only (a worktree's main .git). door: the socket of a captain_net.Door.
    packages: from dependencies(). Read-only, also at their own path, because a .venv names itself in its scripts.
    state: a folder that keeps Claude's conversation for a later turn; without it the conversation ends here."""
    reason = missing()
    if reason:
        raise RuntimeError(reason)
    home, folder = Path(home or paths.HOME), Path(folder)
    box = ['bwrap', '--unshare-all', '--new-session', '--die-with-parent', '--dev', '/dev', '--proc', '/proc',
           '--tmpfs', '/tmp', '--tmpfs', str(home)]
    for path in SYSTEM:
        box += ['--ro-bind-try', path, path]
    for path in LINKS:
        if os.path.islink(path):
            box += ['--symlink', os.readlink(path), path]
        else:
            box += ['--ro-bind-try', path, path]
    for name in HOME_READ:
        box += ['--ro-bind-try', str(home / name), str(home / name)]
    for path in read:
        box += ['--ro-bind', str(path), str(path)]
    box += ['--bind' if write else '--ro-bind', str(folder), str(folder)]
    for source, target in packages:
        box += ['--ro-bind', str(source), str(source), '--ro-bind', str(source), str(target)]
    if (folder / '.git').exists():
        box += ['--ro-bind', str(folder / '.git'), str(folder / '.git')]
    if door:
        claude = os.path.realpath(shutil.which(argv[0]) or argv[0])
        script = os.path.realpath(captain_net.__file__)
        box += ['--ro-bind', claude, '/captain/claude', '--ro-bind', script, '/captain/net.py',
                '--ro-bind', str(door), captain_net.SOCKET]
        box += ['--bind', str(state), STATE] if state else ['--tmpfs', STATE]
        argv = ['/usr/bin/python3', '-I', '/captain/net.py', '/captain/claude', *argv[1:]]
    for name in BUS:
        box += ['--unsetenv', name]
    box += ['--chdir', str(folder)]
    return [paths.SYSTEMD_RUN, '--user', '--scope', '--quiet', '--collect', '-p', f'MemoryMax={memory}',
            '-p', 'MemorySwapMax=0', '-p', 'TasksMax=512', '-p', 'CPUWeight=20', '--', *box, *argv]

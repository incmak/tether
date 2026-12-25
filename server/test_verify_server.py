"""Test the verify server against decoys and a fresh private tmux."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from collections import Counter
from contextlib import suppress
import errno
from http.server import BaseHTTPRequestHandler
from io import BytesIO
from itertools import islice
import json
import os
from pathlib import Path
import re
import select
import selectors
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
import urllib.error
from urllib.parse import parse_qs
import urllib.request
from unittest.mock import Mock, patch

from test_tmux_isolation import private_tmux, watch_request

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / 'dev'))
import verify_server

SCRIPT = str(HERE / 'dev/verify_server.py')
TMUX = shutil.which('tmux')


class Configuration(unittest.TestCase):
    def test_live_names_do_not_pass(self):
        live = dict(PATH='/usr/bin', HOME='/outside/home', TMUX='/some/socket', TMUX_PANE='%5',
                    TMUX_TMPDIR='/outside', TETHER_HOME='/outside', TETHER_CDP_URL='ws://127.0.0.1:1/',
                    MOBILE_TMUX_TMUX='/outside/bin/tmux', MOBILE_TMUX_CONFIG='/outside/config',
                    XDG_RUNTIME_DIR='/outside/run', CODEX_HOME='/outside/codex')
        env = verify_server.clean_env('/tmp/tv-x', '/tmp/dist', base=live)
        self.assertEqual(env['HOME'], '/tmp/tv-x/home')
        self.assertEqual(env['MOBILE_TMUX_HOME'], env['HOME'])
        self.assertEqual(env['TMPDIR'], '/tmp/tv-x/tmp')
        self.assertEqual(env['MOBILE_TMUX_AUTH'], 'token')
        self.assertEqual(env['MOBILE_TMUX_TMUX'], '/tmp/tv-x/bin/tmux')
        self.assertEqual(env['PATH'], '/tmp/tv-x/bin:/usr/bin')
        self.assertEqual(set(live) & set(env), {'PATH', 'HOME', 'MOBILE_TMUX_TMUX'})

    def test_child_requires_private_marked_root(self):
        reader, writer = os.pipe()
        with (os.fdopen(reader, 'rb') as stdin, os.fdopen(writer, 'wb'),
              tempfile.TemporaryDirectory(prefix='tv-', dir=verify_server.TEMP) as folder):
            root = Path(folder)
            for bad in (Path('/'), verify_server.REAL_HOME, verify_server.REAL_HOME.parent, root / 'nested', root):
                with self.subTest(root=bad):
                    run = subprocess.run([sys.executable, SCRIPT, '--serve', str(bad)],
                                         stdin=stdin, capture_output=True, text=True, timeout=10)
                    self.assertNotEqual(run.returncode, 0)
                    self.assertIn('--serve needs', run.stderr)
            (root / verify_server.MARKER).write_text('fixture marker')
            self.assertEqual(verify_server.check_root(root, 'fixture marker'), root)
            with self.assertRaises(SystemExit):
                verify_server.check_root(root, 'wrong marker')
            dist = root / 'dist'
            env = verify_server.clean_env(root, dist)
            env['TETHER_VERIFY_MARKER'] = 'fixture marker'
            env['MOBILE_TMUX_TMUX'] = '/usr/bin/tmux'
            run = subprocess.run([sys.executable, SCRIPT, '--serve', folder, '--dist', str(dist)],
                                 env=env, stdin=stdin, capture_output=True, text=True, timeout=10)
            self.assertNotEqual(run.returncode, 0)
            self.assertIn('MOBILE_TMUX_TMUX and PATH must select the fixture wrapper', run.stderr)

    def test_supplied_root_requires_a_private_directory_and_only_allows_its_socket(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='tv-', dir=verify_server.TEMP)))
        other = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='tv-', dir=verify_server.TEMP)))
        self.assertEqual(verify_server.check_supplied_root(root), root)
        root.chmod(0o755)
        with self.assertRaisesRegex(SystemExit, 'private 0700 directory'):
            verify_server.check_supplied_root(root)
        root.chmod(0o700)
        with patch.object(verify_server.os, 'getuid', return_value=os.getuid() + 1):
            with self.assertRaisesRegex(SystemExit, 'owned by this user'):
                verify_server.check_supplied_root(root)
        alias = other.with_name(other.name + '-link')
        alias.symlink_to(root, target_is_directory=True)
        self.addCleanup(alias.unlink)
        with self.assertRaisesRegex(SystemExit, 'private 0700 directory'):
            verify_server.check_supplied_root(alias)
        sock = root / 'tmux.sock'
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server_socket:
            server_socket.bind(str(other / 'tmux.sock'))
            sock.symlink_to(other / 'tmux.sock')
            with self.assertRaisesRegex(SystemExit, 'empty except for'):
                verify_server.check_supplied_root(root)
            sock.unlink()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server_socket:
            server_socket.bind(str(sock))
            self.assertEqual(verify_server.check_supplied_root(root), root)
            (root / 'extra').touch()
            with self.assertRaisesRegex(SystemExit, 'empty except for'):
                verify_server.check_supplied_root(root)

    def test_supplied_root_uses_client_only_tmux_and_leaves_cleanup_to_the_watcher(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='tv-', dir=verify_server.TEMP)))
        dist = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (dist / 'index.html').touch()
        fake = dist / 'tmux'
        fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$0.log"\nexit 1\n')
        fake.chmod(0o700)
        done = subprocess.run([sys.executable, SCRIPT, '--root', str(root), '--dist', str(dist)],
                              env={**os.environ, 'PATH': str(dist) + os.pathsep + os.defpath},
                              capture_output=True, text=True, timeout=10)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn('tmux did not start', done.stderr)
        self.assertTrue((root / verify_server.MARKER).is_file())
        log = dist / 'tmux.log'
        client = ['-N', '-S', str(root / 'tmux.sock'), '-f', '/dev/null']
        self.assertEqual(log.read_text().splitlines()[:6], [*client, 'new-session'])
        shown = subprocess.run([str(root / 'bin/tmux'), 'list-sessions'],
                               capture_output=True, text=True, timeout=5)
        self.assertEqual(shown.returncode, 1, shown.stderr)
        self.assertEqual(log.read_text().splitlines(), [*client, 'list-sessions'])

    def test_signals_while_root_and_tmux_are_being_created(self):
        script = r'''
import os, signal, sys, tempfile
from pathlib import Path
import re
import verify_server as v

when, signum, dist = sys.argv[1:]
signum = int(signum)
tracked = []
def temporary(*args, **kwargs):
    root = original(*args, **kwargs)
    tracked.append(Path(root))
    if when == 'root':
        os.kill(os.getpid(), signum)
    return root
original = tempfile.mkdtemp
tempfile.mkdtemp = temporary
commands = []
def tmux(executable, root, env, *args, client_options=()):
    assert root == tracked[0]
    commands.append(args[0])
    if args[0] == 'new-session':
        (root / 'tmux.sock').touch()
        os.kill(os.getpid(), signum)
    if args[0] == 'list-sessions':
        return v.SimpleNamespace(returncode=1, stderr=f'no server running on {root / "tmux.sock"}')
    return v.SimpleNamespace(returncode=0, stderr='')
v.tmux_command = tmux
v.shutil.which = lambda name: '/fixture/tmux'
sys.argv = ['verify_server.py', '--dist', dist]
assert v.main() == 0
assert commands == ([] if when == 'root' else ['new-session', 'kill-server', 'list-sessions']), commands
assert not tracked[0].exists()
'''
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, 'index.html').touch()
            for when, signum in (('root', signal.SIGINT), ('tmux', signal.SIGTERM)):
                with self.subTest(when=when):
                    done = subprocess.run([sys.executable, '-c', script, when, str(signum), folder],
                                          cwd=HERE / 'dev', capture_output=True, text=True, timeout=10)
                    self.assertEqual(done.returncode, 0, done.stderr)

    def test_launcher_refuses_symlinks_in_build(self):
        with tempfile.TemporaryDirectory() as folder:
            dist = Path(folder) / 'dist'
            dist.mkdir()
            (dist / 'index.html').touch()
            outside = Path(folder) / 'outside'
            outside.mkdir()
            assets = dist / 'assets'
            assets.mkdir()
            for link, target in ((dist / 'index.html.br', outside / 'missing'), (assets / 'nested', outside)):
                with self.subTest(link=link):
                    link.symlink_to(target)
                    try:
                        done = subprocess.run([sys.executable, SCRIPT, '--dist', str(dist)],
                                              capture_output=True, text=True, timeout=10)
                        self.assertNotEqual(done.returncode, 0)
                        self.assertIn(f'build contains a symlink: {dist.resolve() / link.relative_to(dist)}', done.stderr)
                    finally:
                        link.unlink()

    def test_launcher_fails_when_private_tmux_still_answers(self):
        with tempfile.TemporaryDirectory() as folder:
            dist = Path(folder)
            (dist / 'index.html').touch()
            tmux = dist / 'tmux'
            tmux.write_text(r'''#!/bin/sh
[ "$1" = -S ] && [ "$3" = -f ] && [ "$4" = /dev/null ] || exit 8
printf '%s %s\n' "$5" "$2" >> "$0.log"
case "$5" in
    new-session) kill -TERM "$PPID" ;;
    kill-server) exit 0 ;;
    list-sessions) echo 'Fixture: 1 windows' ;;
    *) exit 8 ;;
esac
''')
            tmux.chmod(0o700)
            env = {**os.environ, 'PATH': folder + os.pathsep + os.defpath}
            done = subprocess.run([sys.executable, SCRIPT, '--dist', folder],
                                  env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(done.returncode, 3, done.stderr)
            steps = (dist / 'tmux.log').read_text().splitlines()
            commands, sockets = zip(*(step.split(' ', 1) for step in steps))
            self.assertEqual(commands, ('new-session', 'kill-server', 'list-sessions'))
            self.assertEqual(len(set(sockets)), 1)
            self.assertIn('private tmux still answers on ' + sockets[0], done.stderr)
            self.assertFalse(Path(sockets[0]).parent.exists())


BLOCKED_REQUESTS = [
    ('GET', '/terminal/live/socket', {'Upgrade': 'websocket', 'Connection': 'Upgrade'}),
    ('GET', '/mobile/api/live/agent', {}),
    ('PATCH', '/mobile/api/live/offer', {}),
    ('GET', '/mobile/api/browser/bookmarks/unknown', {}),
    ('POST', '/mobile/api/browser/bookmarks', {}),
    ('POST', '/mobile/api/browser/bookmarks/add', {}),
    ('POST', '/mobile/api/browser/bookmarks/remove', {}),
    ('GET', '/mobile/api/browser/extension/connect', {'Connection': 'Upgrade', 'Upgrade': 'websocket'}),
    ('POST', '/mobile/api/browser/extension/exchange', {}),
    ('GET', '/mobile/api/browser/live', {'Connection': 'Upgrade', 'Upgrade': 'websocket'}),
    ('GET', '/browser/live/', {}),
    ('GET', '/office/', {}),
    ('HEAD', '/mobile/api/share/file', {}),
    ('PUT', '/mobile/api/upload', {}),
    ('DELETE', '/mobile/api/tmux-sessions', {}),
    ('OPTIONS', '/mobile/api/chat', {}),
    ('POST', '/mobile/api/dev-preview/stop', {}),
    ('POST', '/mobile/api/preview', {}),
    ('GET', '/mobile/preview/synthetic/index.html', {}),
    ('GET', '/mobile/api/usage?%6cive=1', {}),
    ('POST', '/mobile/api/start', {}),
    ('POST', '/mobile/api/login/start', {}),
    ('POST', '/mobile/api/accounts/add-token', {}),
    ('POST', '/mobile/api/reminders/add', {}),
    ('POST', '/mobile/api/outbox/discard', {}),
    ('GET', '/mobile/api/friday-notes?topic=Spec', {}),
    ('POST', '/mobile/api/friday-notes/hold', {}),
    ('POST', '/mobile/api/friday-notes/drop', {}),
    ('POST', '/mobile/api/tmux-sessions', {}),
    ('POST', '/mobile/api/unknown-fixture-route', {}),
]


UI_SRC = HERE.parent / 'ui/src'
CALL = re.compile(
    # Web Locks (navigator.locks.request) and Screen Wake Lock (wakeLock.request) calls are not HTTP requests.
    r'\b(?<!function )(?:(?P<lock_receiver>locks|wakeLock)\s*(?:\?\.|\.)\s*)?'
    r'(?P<helper>api|baseApi|request|requestIfChanged|withApproval|usePoll|'
    r'fetch|reach|EventSource|openLive|xhr\.open|usePolling|write|act)\b\s*(?:<(?:[^\n]*?|[^()]*?)>\s*)?\('
)
JS_TOKEN = re.compile(r"""'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|\x60|//[^\n]*|/\*.*?\*/|[()[\]{},]""", re.S)
TEMPLATE_TOKEN = re.compile(r'\\.|\x60|\$\{', re.S)
ABSOLUTE_PATH = re.compile(re.escape(verify_server.API_PREFIX)
                           + r'(?:[\w/.-]|\$\{[^}\n]*\})*(?:\?(?:[\w%&=.+/-]|\$\{[^}\n]*\})*)?')
METHOD = re.compile(r"""\bmethod\s*:\s*['"]([A-Z]+)['"]""")


# Keys identify a computed call by file, method, helper and URL expression.
# Values are its concrete routes, or () for a forwarding helper or non-API call.
COMPUTED_ROUTES = {
    # Action names come from the caller's finite set of choices.
    ('AccountLogin.tsx', 'POST', 'api', '`login/${action}`'): ('login/start', 'login/code', 'login/cancel'),
    ('AgentBrowser.tsx', 'POST', 'api', '`browser/signed/${path}`'): (
        'browser/signed/allow', 'browser/signed/deny', 'browser/signed/end', 'browser/signed/dismiss',
        'browser/signed/policy'),
    ('AgentBrowser.tsx', 'POST', 'api', 'path'): ('browser/agents', 'browser/ask/dismiss', 'browser/agents/setup'),
    ('BrowserPanel.tsx', 'POST', 'act', '`browser/bookmarks/${action}`'): ('browser/bookmarks/add', 'browser/bookmarks/remove'),
    ('ExplorerPhone.tsx', 'POST', 'write', '`files/${mode}`'): ('files/copy', 'files/move'),
    ('Project.tsx', 'POST', 'api', '`projects/${path}`'): (
        'projects/note', 'projects/note-delete', 'projects/pin', 'projects/unpin',
        'projects/instructions', 'projects/seen', 'projects/budget'),
    ('attention.ts', 'POST', 'api', '`attention/${action}`'): ('attention/handled', 'attention/snooze', 'attention/opened'),
    ('outbox.ts', 'POST', 'request', 'entry.path'): (
        'reminders/add', 'reminders/edit', 'reminders/done', 'reminders/reopen', 'reminders/snooze',
        'reminders/delete', 'reminders/restore'),
    # These variables or functions supply the path and possibly its query.
    ('ActivityLog.tsx', 'GET', 'api', 'path'): ('audit',),
    ('ActivityLog.tsx', 'GET', 'api', 'queryOf(filters, next)'): ('audit',),
    ('ActivityLog.tsx', 'GET', 'api', 'queryOf(filters, zone, next)'): ('audit',),
    ('Autonomy.tsx', 'GET', 'api', 'path'): ('autonomy',),
    ('Chat.tsx', 'GET', 'usePolling', 'onScreen ? streamPath : undefined'): ('stream',),  # B693: only a chat in view streams
    ('ClaudeAdvisor.tsx', 'GET', 'api', 'path'): ('claude-advisor',),
    ('CodexLevel.tsx', 'GET', 'api', 'path'): ('codex-level',),
    ('CommitGate.tsx', 'GET', 'api', 'path'): ('commit-gate',),
    ('CommandHistory.tsx', 'GET', 'api', 'path()'): ('command-history',),
    ('CommandHistory.tsx', 'GET', 'api', 'path(cursor)'): ('command-history',),
    ('CommandHistory.tsx', 'GET', 'api', 'path(next)'): ('command-history',),
    ('Factory.tsx', 'GET', 'usePoll', "agent.pane.agent === 'shell' ? null : `footer?session=${id}`"): ('footer',),
    ('Project.tsx', 'GET', 'api',
     'groupId ? `groups/context?session=${encodeURIComponent(session.id)}&group=${encodeURIComponent(groupId)}`'
     ' : `projects/project?session=${encodeURIComponent(session.id)}`'): ('groups/context', 'projects/project'),
    ('Sidebar.tsx', 'GET', 'api', "live ? 'usage?live=1' : 'usage'"): ('usage?live=1', 'usage'),
    ('ToolGroup.tsx', 'GET', 'api', 'source'): ('tool', 'subagent-tool'),
    ('Worktree.tsx', 'GET', 'api', "`worktree-info${session ? `?session=${encodeURIComponent(session)}` : ''}`"): (
        'worktree-info',),
    # These URLs come from filesUrl, sizeUrl or the view's file URL.
    ('Chat.tsx', 'GET', 'fetch', 'url'): ('file',),
    ('ChatPicture.tsx', 'GET', 'fetch', 'smallUrl(shot.url)'): ('file', 'message-image', 'tool-image'),
    ('CreateFields.tsx', 'GET', 'api', 'filesUrl.places()'): ('files/places',),
    ('CreateFields.tsx', 'GET', 'api', "filesUrl.list(folder, false, 'name', true)"): ('files/list',),
    ('Explorer.tsx', 'GET', 'api', 'filesUrl.stat(target.select)'): ('files/stat',),
    ('Explorer.tsx', 'POST', 'api', 'filesUrl.secrets()'): ('files/secrets',),
    ('Explorer.tsx', 'GET', 'api', 'url'): ('files/list', 'files/search'),
    ('Explorer.tsx', 'GET', 'api', 'filesUrl.places()'): ('files/places',),
    ('Explorer.tsx', 'GET', 'api', 'filesUrl.stat(detailPath)'): ('files/stat',),
    ('Explorer.tsx', 'GET', 'api', 'filesUrl.preview(detailPath)'): ('files/preview',),
    ('Explorer.tsx', 'GET', 'api', 'filesUrl.stat(cwd)'): ('files/stat',),
    ('Explorer.tsx', 'GET', 'api', 'filesUrl.stat(typedPath(text, cwd))'): ('files/stat',),
    ('Explorer.tsx', 'GET', 'api', 'filesUrl.preview(stat.path)'): ('files/preview',),
    ('ExplorerPhone.tsx', 'GET', 'api', 'filesUrl.stat(typedPath(text, cwd))'): ('files/stat',),
    ('folderWatch.ts', 'GET', 'api', 'filesUrl.stat(path)'): ('files/stat',),
    ('ExplorerPhone.tsx', 'POST', 'api', 'filesUrl.secrets()'): ('files/secrets',),
    ('ExplorerPhone.tsx', 'GET', 'api', 'filesUrl.places()'): ('files/places',),
    ('ExplorerPhone.tsx', 'GET', 'api', 'url'): ('files/list', 'files/search'),
    ('ExplorerPhone.tsx', 'GET', 'api', 'sizeUrl(paths)'): ('files/size',),
    ('ExplorerPhone.tsx', 'GET', 'api', "filesUrl.list(folder, hidden, 'name', true)"): ('files/list',),
    ('ExplorerPhone.tsx', 'GET', 'api', 'filesUrl.preview(row.full)'): ('files/preview',),
    ('ExplorerWrites.tsx', 'GET', 'api', "filesUrl.list(folder, false, 'name', true)"): ('files/list',),
    ('OfficeViewer.tsx', 'GET', 'reach', 'file.url'): ('file', 'files/raw'),
    ('TextViewer.tsx', 'GET', 'reach', 'url'): ('file', 'files/raw'),
    ('panelProps.tsx', 'GET', 'fetch', 'url'): ('file',),
    # These paths use named constants, including Share's API base and encoded IDs.
    ('Backlog.tsx', 'GET', 'api', 'PATH'): ('projects/backlog',),
    ('Backlog.tsx', 'POST', 'api', 'PATH'): ('projects/backlog',),
    ('CallsSetup.tsx', 'GET', 'api', 'PATH'): ('urgent-calls',),
    ('CallsSetup.tsx', 'POST', 'api', 'PATH'): ('urgent-calls',),
    ('CallsSetup.tsx', 'POST', 'withApproval', 'PATH'): ('urgent-calls',),
    ('CommandMenu.tsx', 'GET', 'api', 'BACKLOG_PATH'): ('projects/backlog',),
    ('Factory.tsx', 'GET', 'usePoll', 'BACKLOG_PATH'): ('projects/backlog',),
    ('HeldNotes.tsx', 'POST', 'api', '`${PATH}/drop`'): ('friday-notes/drop',),
    ('Live.tsx', 'GET', 'api', 'BACKLOG_PATH'): ('projects/backlog',),
    ('Live.tsx', 'POST', 'api', '`${BACKLOG_PATH}-add`'): ('projects/backlog-add',),
    ('Live.tsx', 'POST', 'api', '`${BACKLOG_PATH}-start`'): ('projects/backlog-start',),
    ('MacPairing.tsx', 'GET', 'reach', 'EXTENSION_ZIP'): ('browser/extension/download',),
    ('PersonalNotes.tsx', 'GET', 'api', 'PATH'): ('projects/personal-notes',),
    ('PersonalNotes.tsx', 'POST', 'api', 'PATH'): ('projects/personal-notes',),
    ('Share.tsx', 'GET', 'fetch', 'rawUrl(file.id)'): ('share/raw/{}',),
    ('backlogNews.ts', 'GET', 'api', 'BACKLOG_PATH'): ('projects/backlog',),
    ('fridayNotes.ts', 'GET', 'api', 'PATH'): ('friday-notes',),
    ('fridayNotes.ts', 'GET', 'api', 'path'): ('friday-notes',),
    ('fridayNotes.ts', 'GET', 'api', '`${PATH}?${new URLSearchParams({ topic, scope })}`'): ('friday-notes',),
    ('fridayNotes.ts', 'POST', 'api', '`${PATH}/hold`'): ('friday-notes/hold',),
    ('fridayNotes.ts', 'POST', 'api', '`${PATH}/drop`'): ('friday-notes/drop',),
    ('fridayNotes.ts', 'POST', 'api', '`${PATH}/draft`'): ('friday-notes/draft',),
    ('fridayNotes.ts', 'POST', 'api', '`${PATH}/draft-edit`'): ('friday-notes/draft-edit',),
    ('fridayNotes.ts', 'POST', 'api', '`${PATH}/draft-send`'): ('friday-notes/draft-send',),
    ('fridayNotes.ts', 'POST', 'api', '`${PATH}/draft-close`'): ('friday-notes/draft-close',),
    ('fridayNotes.ts', 'POST', 'api', '`${PATH}/draft-asked`'): ('friday-notes/draft-asked',),
    ('fridayReminders.ts', 'GET', 'api', 'PATH'): ('reminders',),
    ('savedLayouts.ts', 'GET', 'api', 'SAVED_PATH'): ('saved-layouts',),
    ('savedLayouts.ts', 'POST', 'api', '`${SAVED_PATH}/${action}`'): (
        'saved-layouts/save', 'saved-layouts/rename', 'saved-layouts/update', 'saved-layouts/delete',
        'saved-layouts/restore', 'saved-layouts/opened'),
    ('fridayReminders.ts', 'POST', 'api', '`${PATH}/add`'): ('reminders/add',),
    ('fridayThink.ts', 'GET', 'api', 'PATH'): ('friday-think',),
    ('fridayThink.ts', 'POST', 'api', '`${PATH}/start`'): ('friday-think/start',),
    ('fridayThink.ts', 'POST', 'api', '`${PATH}/say`'): ('friday-think/say',),
    ('fridayThink.ts', 'POST', 'api', '`${PATH}/close`'): ('friday-think/close',),
    ('fridayThink.ts', 'POST', 'api', '`${PATH}/asked`'): ('friday-think/asked',),
    ('quickBacklog.ts', 'GET', 'api', 'BACKLOG_PATH'): ('projects/backlog',),
    ('quickBacklog.ts', 'POST', 'api', 'BACKLOG_PATH'): ('projects/backlog',),
    ('reminders.ts', 'GET', 'api', 'PATH'): ('reminders',),
    ('shareApi.ts', 'GET', 'reach', '`${BASE}raw/${encodeURIComponent(id)}?text=1`'): ('share/raw/{}',),
    ('shareApi.ts', 'POST', 'xhr.open', '`${BASE}upload`'): ('share/upload',),
    ('shareApi.ts', 'POST', 'reach', '`${BASE}thumb/${encodeURIComponent(id)}`'): ('share/thumb/{}',),
    ('shareApi.ts', 'POST', 'xhr.open', '`${BASE}uploads/${encodeURIComponent(id)}?offset=${offset}`'): ('share/uploads/{}',),
    ('shareApi.ts', 'POST', 'request', '`share/uploads/${encodeURIComponent(id)}/cancel`'): ('share/uploads/{}/cancel',),
    ('shareApi.ts', 'GET', 'request', '`share/uploads/${encodeURIComponent(session.id)}`'): ('share/uploads/{}',),
    ('shareApi.ts', 'GET', 'fetch', 'url'): ('share/raw/{}',),
    ('work.ts', 'GET', 'api', 'BOARD_PATH'): ('work/board',),
    # Forwarding helpers. Their call sites supply the route and are scanned separately.
    ('App.tsx', 'POST', 'request', 'path'): (),
    ('BrowserPopout.tsx', 'POST', 'request', 'path'): (),
    ('BrowserPanel.tsx', 'POST', 'baseApi', "body === undefined ? `${path}${path.includes('?') ? '&' : '?'}browser=${which}` : path"): (),
    ('BrowserPanel.tsx', 'POST', 'api', 'path'): (),
    ('Chat.tsx', 'POST', 'api', 'path'): (),
    ('ExplorerPhone.tsx', 'POST', 'reach', '`/mobile/api/${path}`'): (),
    ('Factory.tsx', 'GET', 'api', 'path'): (),
    ('QuickReply.tsx', 'POST', 'api', 'path'): (),
    ('api.ts', 'GET', 'reach', '`/mobile/api/${path}`'): (),
    ('outbox.ts', 'POST', 'api', 'path'): (),
    ('api.ts', 'GET', 'fetch', 'input'): (),
    ('approval.ts', 'POST', 'api', 'path'): (),
    ('hooks.ts', 'GET', 'EventSource', "`/mobile/api/${typeof streamPath === 'function' ? streamPath(shown.current) : streamPath}`"): (),
    # These calls use another origin, a static asset, or the unrelated RegExp helper.
    ('BrowserPanel.tsx', 'GET', 'fetch', 'liveSrc'): (),
    ('HostMenu.tsx', 'GET', 'fetch', "origin + '/chat/icon.svg'"): (),
    ('HostMenu.tsx', 'GET', 'reach', 'url'): (),
    ('lazyPanels.ts', 'GET', 'fetch', 'href'): (),
    ('reviewText.ts', 'POST', 'request', '`${NAME}?`'): (),
    ('reviewText.ts', 'POST', 'request', 'NAME'): (),
}

# Track repeated shapes so copying a computed call also needs an explicit decision.
REPEATED_COMPUTED = {
    ('Backlog.tsx', 'POST', 'api', 'PATH'): 3,
    ('CallsSetup.tsx', 'GET', 'api', 'PATH'): 2,
    ('Live.tsx', 'GET', 'api', 'BACKLOG_PATH'): 2,
    ('api.ts', 'GET', 'reach', '`/mobile/api/${path}`'): 2,
    ('approval.ts', 'POST', 'api', 'path'): 2,
    ('fridayNotes.ts', 'GET', 'api', 'PATH'): 3,
    ('fridayThink.ts', 'GET', 'api', 'PATH'): 4,
    ('quickBacklog.ts', 'GET', 'api', 'BACKLOG_PATH'): 3,
}

ABSOLUTE_EXCEPTIONS = {
    # AppIdentity's preview constant is joined with the two image names.
    ('AppIdentity.tsx', 'app-identity/preview/'): (
        ('GET', 'app-identity/preview/art.png'), ('GET', 'app-identity/preview/draft.png')),
    # Share's BASE is a prefix. The calls above cover the writes and raw GETs.
    ('shareApi.ts', 'share/'): (('GET', 'share/raw/{}'), ('GET', 'share/thumb/{}')),
    # SmallWebRTCTransport uses POST for the offer and PATCH for trickled ICE.
    ('fridayAgent.ts', 'live/offer'): (('POST', 'live/offer'), ('PATCH', 'live/offer')),
}


def js_arguments(source, start, closing=')'):
    """Split call arguments, keeping commas in strings, templates and groups."""
    stack = []
    position = start
    while True:
        while match := JS_TOKEN.search(source, position):
            token = match[0]
            position = match.end()
            if token == '`':
                _, position = template_path(source, position)
            elif token in ('(', '[', '{'):
                stack.append({'(': ')', '[': ']', '{': '}'}[token])
            elif stack:
                if token == stack[-1]:
                    stack.pop()
            elif token in (',', closing):
                break
        else:
            return
        yield source[start:match.start()].strip(), position
        start = position
        if token == closing:
            return


def template_path(source, start):
    """Keep the literal parts and represent each interpolation with {}."""
    parts = []
    position = start
    while match := TEMPLATE_TOKEN.search(source, position):
        position = match.end()
        if match[0] == '`':
            return ''.join(parts) + source[start:match.start()], position
        if match[0] == '${':
            parts.extend((source[start:match.start()], '{}'))
            for _, position in js_arguments(source, position, closing='}'):
                pass
            start = position
    return ''.join(parts) + source[start:], len(source)


def literal_path(argument):
    if argument.startswith('`'):
        value, end = template_path(argument, 1)
        return value if end == len(argument) and argument.endswith('`') else None
    if re.fullmatch(JS_TOKEN, argument) and argument[:1] in ("'", '"'):
        return argument[1:-1]
    return None


def route_key(path):
    # Most query strings only select fixture data. This one changes the route's safety.
    route, _, query = path.partition('?')
    if route == 'usage' and '1' in parse_qs(query).get('live', ()):
        return 'usage?live=1'
    return route


def ui_route_calls(file, source):
    """Scan the current URL forms without a TypeScript toolchain."""
    # Strip documentation without shifting the source lines used for diagnostics.
    source = re.sub(r'(?m)(?:^[ \t]*|[ \t]+)//(?:[ \t]|$)[^\n]*|^[ \t]*/\*[\s\S]*?\*/',
                    lambda match: re.sub(r'[^\n]', ' ', match[0]), source)
    relative = {'api', 'baseApi', 'request', 'requestIfChanged', 'withApproval', 'usePoll', 'usePolling'}
    wrappers = {'BrowserPanel.tsx': {'act'}, 'Chat.tsx': {'write'}, 'QuickReply.tsx': {'write'},
                'ExplorerPhone.tsx': {'write'}}.get(file, set())
    relative.update(wrappers)
    handled = []
    for match in CALL.finditer(source):
        helper = match['helper']
        # Browser lock requests take a lock name, including when navigator.locks is stored in `locks`.
        if helper == 'request' and match['lock_receiver']:
            continue
        if helper in {'write', 'act'} and helper not in wrappers:
            continue
        args = list(islice(js_arguments(source, match.end()), 4 if helper in relative else 2))
        index = 2 if helper == 'usePolling' else int(helper in {'withApproval', 'usePoll', 'xhr.open'})
        if len(args) <= index or not args[index][0]:
            continue
        argument, end = args[index]
        if helper == 'usePolling' and argument in ('undefined', 'null'):
            continue
        method = 'GET'
        if helper in ('api', 'baseApi', 'request'):
            method = 'POST' if len(args) > 1 and args[1][0] != 'undefined' else 'GET'
            if len(args) > 3 and literal_path(args[3][0]):
                method = literal_path(args[3][0])
        elif helper == 'withApproval' or helper in wrappers:
            method = 'POST'
        elif helper == 'xhr.open':
            method = literal_path(args[0][0])
        elif helper in ('fetch', 'reach') and len(args) > 1:
            method_match = METHOD.search(args[1][0])
            if method_match:
                method = method_match[1]
        line = source.count('\n', 0, match.start()) + 1
        path = literal_path(argument)
        if helper not in relative and path is not None:
            prefix, found, path = path.partition(verify_server.API_PREFIX)
            if not found:
                if not prefix.startswith('/') or prefix.startswith('//'):
                    yield line, method, None, (helper, argument)
                continue
        handled.append((match.end() if not index else args[index - 1][1], end))
        if path is None or '{}' in route_key(path):
            yield line, method, None, (helper, ' '.join(argument.split()))
        else:
            yield line, method, route_key(path), None

    # Direct links and URLs set on DOM attributes, as well as request helpers that
    # take absolute URLs. Scan them even if there is no fetch call at the site.
    for match in ABSOLUTE_PATH.finditer(source):
        if any(start <= match.start() < end for start, end in handled):
            continue
        path = match[0][len(verify_server.API_PREFIX):]
        line = source.count('\n', 0, match.start()) + 1
        path = route_key(re.sub(r'\$\{[^}\n]*\}', '{}', path))
        if (file, path) in ABSOLUTE_EXCEPTIONS:
            yield line, 'GET', None, ('URL literal', path)
        else:
            yield line, 'GET', path, None


class RouteGate(unittest.TestCase):
    def test_lock_requests_do_not_hide_http_requests(self):
        source = '''navigator.locks.request(BROWSER_WINDOW, options, open)
locks?.request(otherName, options, play)
navigator.wakeLock.request('screen')
request('unknown-fixture-route', body)
http.request(computedPath, body)
'''
        self.assertEqual(list(ui_route_calls('fixture.ts', source)), [
            (4, 'POST', 'unknown-fixture-route', None),
            (5, 'POST', None, ('request', 'computedPath')),
        ])

    def test_ui_api_routes_are_classified(self):
        # verify_server draws the v1 UI. It refuses every /mobile/api/v2/ route, so src/v2 is not its concern.
        files = sorted(path for path in UI_SRC.rglob('*')
                       if path.suffix in {'.ts', '.tsx', '.js', '.jsx', '.css', '.html'}
                       and path.relative_to(UI_SRC).parts[0] != 'v2')
        self.assertTrue(files, f'No UI sources found in {UI_SRC}')
        seen = Counter()
        problems = []
        for file in files:
            relative = file.relative_to(UI_SRC)
            for line, method, path, computed in ui_route_calls(relative.as_posix(), file.read_text(encoding='utf-8')):
                location = f'ui/src/{relative}:{line}'
                if computed:
                    helper, expression = computed
                    key = (relative.as_posix(), method, helper, expression)
                    seen[key] += 1
                    if helper == 'URL literal' and seen[key] == 1:
                        cases = ABSOLUTE_EXCEPTIONS[(relative.as_posix(), expression)]
                    elif key in COMPUTED_ROUTES and seen[key] <= REPEATED_COMPUTED.get(key, 1):
                        cases = [(method, route) for route in COMPUTED_ROUTES[key]]
                    else:
                        problems.append(f'{location}: unclassified computed {method} {helper}({expression})')
                        continue
                else:
                    cases = [(method, path)]
                for verb, route in cases:
                    target = verify_server.API_PREFIX + route
                    allowed = (verify_server.allowed_route(verb, target)
                               or verb == 'GET' and route.partition('?')[0] in verify_server.FIXTURES)
                    refused = route in verify_server.REFUSED.get(verb, ())
                    if allowed == refused:
                        problem = 'both allowed and refused' if allowed else 'unclassified'
                        problems.append(f'{location}: {problem} {verb} {target}')
        self.assertFalse(problems, 'Classify UI requests in verify_server or list the computed call in this test:\n'
                         + '\n'.join(problems))

    def test_rejects_before_method_dispatch(self):
        class Base(BaseHTTPRequestHandler):
            def do_GET(self):
                self.serve_chat_ui(self.path)

            def serve_chat_ui(self, path):
                self.send_response(200)
                self.send_header('Content-Length', '7')
                self.end_headers()
                self.wfile.write(b'fixture')

            def log_message(self, *_):
                pass

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            handler = verify_server.fixture_handler(Base, root, '%0')

            def send(method, path, headers):
                request = object.__new__(handler)
                request.client_address = ('127.0.0.1', 1)
                wire = f'{method} {path} HTTP/1.1\r\nHost: localhost\r\n'
                wire += ''.join(f'{key}: {value}\r\n' for key, value in headers.items()) + '\r\n'
                request.rfile, request.wfile = BytesIO(wire.encode()), BytesIO()
                request.handle_one_request()
                head, body = request.wfile.getvalue().split(b'\r\n\r\n', 1)
                return int(head.split()[1]), head, body

            for method, route, headers in BLOCKED_REQUESTS:
                with self.subTest(method=method, route=route):
                    status, head, body = send(method, route, headers)
                    self.assertEqual(status, 403)
                    self.assertIn(b'X-Tether-Verify-Blocked: 1', head)
                    self.assertEqual(body, b'' if method == 'HEAD' else json.dumps({'error': verify_server.OFF}).encode())
            self.assertEqual((root / 'blocked.log').read_text().splitlines(),
                             [f'route {method} {route.split("?")[0]}' for method, route, _ in BLOCKED_REQUESTS])
            self.assertEqual(send('GET', '/chat/fixture.js', {})[2], b'fixture')
            status, head, body = send('HEAD', '/chat/fixture.js', {})
            self.assertEqual(status, 200)
            self.assertIn(b'Content-Length: 7', head)
            self.assertEqual(body, b'')

    def test_fixture_routes_bypass_real_handler(self):
        script = r'''
from io import BytesIO
import json
import os
from pathlib import Path
import re
from unittest.mock import patch
import server
import verify_server

root = Path(os.environ['HOME']).parent
handler = verify_server.fixture_handler(server.Handler, root, '%17')
with patch.object(server.Handler, 'do_GET', side_effect=AssertionError('real route ran')), \
     patch.object(verify_server.time, 'time', return_value=1234):
    for path, expected in (
        ('browser/bookmarks?browser=test', {'bookmarks': []}),
        ('browser/bookmarks?browser=signed', {'bookmarks': []}),
        ('codex-runs?session=%259', {'pane': '%17', 'running': 0, 'runs': []}),
        ('host', {'name': 'Fixture', 'resources': False, 'terminal': False, 'office': False}),
        ('reminders', {'reminders': [], 'deleted': [], 'now': 1234}),
        ('friday-think', verify_server.thinking_fixture('%17')),
    ):
        assert not verify_server.allowed_route('GET', '/mobile/api/' + path)
        for cookie, expected_status in (('', 401), (server.auth.session_value(), 200)):
            request = object.__new__(handler)
            request.client_address = ('127.0.0.1', 1)
            wire = (f'GET /mobile/api/{path} HTTP/1.1\r\nHost: localhost\r\n'
                    f'Cookie: {server.auth.COOKIE}={cookie}\r\n\r\n')
            request.rfile, request.wfile = BytesIO(wire.encode()), BytesIO()
            request.handle_one_request()
            head, body = request.wfile.getvalue().split(b'\r\n\r\n', 1)
            assert int(head.split()[1]) == expected_status, (head, body)
            if expected_status == 200:
                assert json.loads(body) == expected, body
'''
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'home').mkdir()
            env = verify_server.clean_env(root, root / 'dist')
            env['PYTHONPATH'] = str(HERE / 'dev')
            done = subprocess.run([sys.executable, '-c', script], cwd=HERE, env=env,
                                  capture_output=True, text=True, timeout=15)
            self.assertEqual(done.returncode, 0, done.stderr)


PROCESS_ROWS = '''\
105 104 grandchild
101 1 decoy
102 101 decoy-child
104 103 child
103 100 sleep
100 1 tmux
'''


class FixtureProcesses(unittest.TestCase):
    def test_linux_process_table_keeps_only_pane_tree(self):
        import procinfo

        run = Mock(return_value=SimpleNamespace(stdout=PROCESS_ROWS))
        with (patch.object(procinfo, 'DARWIN', False), patch.object(procinfo, 'table'),
              patch.object(procinfo, 'pids'), patch.object(verify_server.subprocess, 'run', run)):
            verify_server.use_fixture_processes(103)
            self.assertEqual(procinfo.table(run), {103: (100, 'sleep'), 104: (103, 'child'), 105: (104, 'grandchild')})
            self.assertEqual(set(procinfo.pids()), {103, 104, 105})
            run.return_value.stdout = PROCESS_ROWS.replace('103 100 sleep\n', '')
            self.assertEqual(procinfo.table(run), {})
        self.assertTrue(all(call.args[0] == ['ps', '-axo', 'pid=,ppid=,comm='] for call in run.call_args_list))

    def test_darwin_sessions_reads_only_fixture_processes(self):
        script = r'''
from http.server import ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from unittest.mock import patch
import auth, procinfo, verify_server

root = Path(os.environ['HOME']).parent
process_rows = sys.argv[1]
parents = {int(pid): {'ppid': int(parent)} for pid, parent, _ in (line.split() for line in process_rows.splitlines())}
allowed = {103, 104, 105}

def run(command, **kwargs):
    output = ''
    if command[0] == 'ps':
        assert command == ['ps', '-axo', 'pid=,ppid=,ucomm='], command
        output = process_rows
    elif command[1] == 'list-panes':
        if '#{pane_current_path}' in command[-1]:
            output = f'%17\t$0\tFixture\t0.0\t103\t{root / "work"}' + '\t' * 7 + '\n'
        else:
            output = '%17\t103\t$0\n'
    return subprocess.CompletedProcess(command, 0, stdout=output, stderr='')

class InMemoryServer(ThreadingHTTPServer):
    def __init__(self, address, handler):
        self.server_port = 32123
        self.handler = handler

    def server_close(self):
        pass

    def serve_forever(self):
        request = object.__new__(self.handler)
        request.client_address = ('127.0.0.1', 1)
        wire = ('GET /mobile/api/sessions HTTP/1.1\r\nHost: localhost\r\n'
                f'Cookie: {auth.COOKIE}={auth.session_value()}\r\n\r\n')
        request.rfile, request.wfile = BytesIO(wire.encode()), BytesIO()
        request.handle_one_request()
        head, body = request.wfile.getvalue().split(b'\r\n\r\n', 1)
        assert int(head.split()[1]) == 200, (head, body)
        sessions = json.loads(body)['sessions']
        assert [(s['id'], s['agent'], s['thread']) for s in sessions] == [('%17', 'claude', verify_server.SESSION)], sessions

with (patch('http.server.ThreadingHTTPServer', InMemoryServer),
      patch.object(verify_server, 'isolation_errors', return_value=[]), patch.object(verify_server, 'guard'),
      patch.object(subprocess, 'run', side_effect=run), patch.object(procinfo, 'DARWIN', True),
      patch.object(procinfo, '_darwin_snapshot', return_value=parents),
      patch.object(procinfo, 'start_ticks', return_value='1767603600.000000') as started,
      patch.object(procinfo, 'argv', return_value=[b'sleep']) as argv):
    verify_server.serve(root, root / 'dist')
    assert started.called
    for reader in (argv, started):
        assert {call.args[0] for call in reader.call_args_list} <= allowed, reader.call_args_list
'''
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'home').mkdir()
            env = verify_server.clean_env(root, root / 'dist')
            env['PYTHONPATH'] = str(HERE / 'dev')
            done = subprocess.run([sys.executable, '-c', script, PROCESS_ROWS], cwd=HERE, env=env,
                                  capture_output=True, text=True, timeout=15)
            self.assertEqual(done.returncode, 0, done.stderr)


GUARDED = r'''
import os, signal, socket, subprocess, sys
from pathlib import Path
import re
import verify_server

root, outside, dist = map(Path, sys.argv[1:4])
outside_fd = os.open(outside, os.O_RDONLY | os.O_DIRECTORY)
root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
verify_server.guard(root, dist)
def refused(key, action):
    try:
        action()
    except PermissionError as exc:
        assert 'verify_server: refused ' in str(exc), exc
        return
    raise AssertionError('allowed: ' + key)

(root / 'ok.txt').write_text('fixture')
assert (dist / 'index.html').read_text() == 'build'
assert (verify_server.SERVER / 'server.py').open().read(1)
decoy = outside / 'keep.txt'
link = root / 'link.txt'
for mode in ('w', 'a', 'r'):
    refused('symlink ' + mode, lambda: link.open(mode))
refused('open', decoy.read_text)
refused('outside alias', (outside / 'device-link').read_bytes)
refused('listdir', lambda: os.listdir(outside))
refused('scandir', lambda: os.scandir(outside))
refused('dir_fd open read', lambda: os.open('keep.txt', os.O_RDONLY, dir_fd=outside_fd))
refused('dir_fd open write', lambda: os.open(b'dir-fd-created', os.O_CREAT | os.O_WRONLY, dir_fd=outside_fd))
refused('dir_fd listdir', lambda: os.listdir(outside_fd))
refused('dir_fd scandir', lambda: os.scandir(outside_fd))
# B1395: the prompt-file walk opens folders with O_PATH, or O_RDONLY | O_DIRECTORY where O_PATH does not exist (macOS).
# The guard lets those opens pass; every read through the folder descriptor is still refused.
for walk in [os.O_RDONLY | os.O_DIRECTORY] + ([os.O_PATH | os.O_DIRECTORY] if hasattr(os, 'O_PATH') else []):
    path_fd = os.open(outside, walk | os.O_NOFOLLOW)
    refused('walk dir_fd open read', lambda: os.open('keep.txt', os.O_RDONLY, dir_fd=path_fd))
    if not walk & getattr(os, 'O_PATH', 0):
        refused('walk dir_fd listdir', lambda: os.listdir(path_fd))
        try:
            os.read(path_fd, 1)
        except IsADirectoryError:
            pass
        else:
            raise AssertionError('read a folder descriptor')
    os.close(path_fd)
try:  # the kernel refuses O_DIRECTORY on a file, so the walk's flags never open file contents
    os.open(decoy, os.O_RDONLY | os.O_DIRECTORY)
except NotADirectoryError:
    pass
else:
    raise AssertionError('opened a file with O_DIRECTORY')
os.close(outside_fd)
refused('unresolved dir_fd', lambda: os.open('keep.txt', os.O_RDONLY, dir_fd=outside_fd))
fd = os.open(Path('ok.txt'), os.O_RDONLY, dir_fd=root_fd)
with os.fdopen(fd) as fixture:
    assert fixture.read() == 'fixture'
fd = os.open(b'created-in-fixture', os.O_CREAT | os.O_WRONLY, 0o600, dir_fd=root_fd)
os.close(fd)
assert 'created-in-fixture' in os.listdir(root_fd)
with os.scandir(root_fd) as entries:
    assert any(entry.name == 'created-in-fixture' for entry in entries)
refused('dir_fd remove', lambda: os.remove('ok.txt', dir_fd=root_fd))
os.close(root_fd)
refused('mkdir outside', lambda: (outside / 'new').mkdir())
refused('rename outside', lambda: (root / 'ok.txt').rename(decoy))
refused('remove outside', decoy.unlink)
refused('popen', lambda: subprocess.run(['true']))
refused('popen executable override', lambda: subprocess.run(['ps'], executable='true'))
refused('shell', lambda: subprocess.run('ps', shell=True))
refused('exec', lambda: os.execv('/bin/true', ['ps']))
ps = verify_server.shutil.which('ps', path=os.defpath)
refused('spawn with file action', lambda: os.posix_spawn(ps, [ps], os.environ,
        file_actions=[(os.POSIX_SPAWN_OPEN, 1, str(outside / 'spawn-created'), os.O_CREAT | os.O_WRONLY, 0o600)]))
assert not getattr(subprocess, '_USE_POSIX_SPAWN', False)
refused('system', lambda: os.system('ps'))
refused('fork', os.fork)
refused('non-child kill', lambda: os.kill(int(sys.argv[4]), signal.SIGTERM))
refused('non-child killpg', lambda: os.killpg(int(sys.argv[4]), signal.SIGTERM))
# AF_UNIX creation works without a listening socket. PermissionError must come from this guard.
with socket.socket(socket.AF_UNIX) as sock:
    try:
        sock.connect(str(outside / 'missing.sock'))
    except PermissionError as exc:
        assert 'verify_server: refused socket.connect' in str(exc), exc
    else:
        raise AssertionError('allowed connect')
with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
    refused('datagram send', lambda: sock.sendto(b'decoy', str(outside / 'missing.sock')))
refused('resolver lookup', lambda: socket.getaddrinfo('127.0.0.1', 0, flags=socket.AI_NUMERICHOST))
sys.path.insert(0, str(verify_server.SERVER))
import injected_prompts
folder = injected_prompts.paths.CACHE / 'prompt-files'
folder.mkdir(mode=0o700, parents=True)
message = folder / ('5' * 32 + '.txt')
message.write_text('Note.\nThe message body.')
message.chmod(0o600)
pointer = injected_prompts._pointer_line(str(message))
digest = injected_prompts.body_digest('The message body.')
assert root in message.parents, message
assert injected_prompts.agent_message_text(pointer, digest) == 'The message body.'
if hasattr(os, 'O_PATH'):
    saved = os.O_PATH
    del os.O_PATH
    try:
        assert injected_prompts.agent_message_text(pointer, digest) == 'The message body.'
    finally:
        os.O_PATH = saved
subprocess.run(['ps'], check=True, capture_output=True)
try:
    subprocess.run(['ps'], timeout=0, check=True, capture_output=True)
except subprocess.TimeoutExpired:
    pass
else:
    raise AssertionError('zero-timeout subprocess did not time out')
'''


class Folders(unittest.TestCase):
    def test_default_folder_lookups_never_leave_the_fixture_root(self):
        script = r"""
import os, sys
from pathlib import Path
import re
import verify_server
root, decoy = Path(sys.argv[1]), sys.argv[2]
sys.path.insert(0, str(verify_server.SERVER))
import paths, prefs_sync
verify_server.use_fixture_folders(root)
OUTSIDE = 'The test Tether accepts a default folder inside its fixture root only.'
GONE = 'The default session folder is unavailable. Choose an existing folder in the fixture root.'
TEXT = 'Use an absolute folder path or a path that starts with ~/.'
os.symlink(decoy, root / 'work' / 'link')          # a link that leads out
os.symlink(decoy + '/missing', root / 'work' / 'dead')
os.symlink(decoy, root / 'work' / 'ws')            # next to a real folder whose name differs by one space
(root / 'work' / 'ws ').mkdir()
(root / 'work' / 'file').write_text('x')           # a file is not a folder
asked, followed = [], []
real_stat, real_lstat = os.stat, os.lstat
os.stat = lambda path, *a, **k: (asked.append(os.fspath(path)), followed.append(os.fspath(path)), real_stat(path, *a, **k))[2]
os.lstat = lambda path, *a, **k: (asked.append(os.fspath(path)), real_lstat(path, *a, **k))[1]
def answer(value):
    try:
        return prefs_sync.session_folder(value)
    except ValueError as error:
        return str(error)
there, missing = os.path.basename(decoy), 'tv-no-such-folder'
cases = [
    (decoy, OUTSIDE), (decoy + '/missing', OUTSIDE), (str(root) + '-sibling', OUTSIDE),
    (str(root / 'work' / '..' / '..' / 'elsewhere'), OUTSIDE), ('~/../../' + decoy.lstrip('/'), OUTSIDE),
    # A link below the root is refused without following it: a live and a dead target answer the same.
    (str(root / 'work' / 'link'), GONE), (str(root / 'work' / 'dead'), GONE), (str(root / 'work' / 'link' / 'below'), GONE),
    (str(root / 'work' / 'ws'), GONE), (str(root / 'work' / 'ws') + '/.', GONE),
    # The name with the space is the real folder. The checked string is the string that is looked up.
    (str(root / 'work' / 'ws ') + '/.', str(root / 'work' / 'ws ')),
    (str(root / 'work' / 'none'), GONE), (str(root / 'work' / 'file'), GONE), (str(root / 'work' / 'file' / 'below'), GONE),
    # A path that leaves the root and returns is looked up by its normalized form, whatever exists outside.
    (f'{root}/../{there}/../{root.name}/work', str(root / 'work')),
    (f'{root}/../{missing}/../{root.name}/work', str(root / 'work')),
    (str(root / 'work'), str(root / 'work')), ('', str(paths.HOME)), ('~', str(paths.HOME)), ('~/', str(paths.HOME)),
    ('work', TEXT), (7, TEXT), (['x'], TEXT), ('a\x00b', TEXT),
]
for value, expected in cases:
    assert answer(value) == expected, (value, answer(value), expected)
# The stored default is saved as typed. A later lookup of it, and later invalid saves, get the same checks.
for text in (f'{root}/../{there}/../{root.name}/work', f'{root}/../{missing}/../{root.name}/work'):
    prefs_sync.save({'sessionFolder': text})
    assert answer(None) == str(root / 'work')
    for bad in (None, 7, ['x'], decoy, str(root / 'work' / 'link')):
        try:
            prefs_sync.save({'sessionFolder': bad})
            raise SystemExit(f'saved {bad!r}')
        except ValueError:
            pass
    assert prefs_sync.load()['prefs']['sessionFolder'] == text
# Every filesystem question the folder checks asked was about a path below the root, and never through a link.
below = [path for path in asked if isinstance(path, str)]
config = str(paths.CONFIG)
folder_questions = [path for path in below if not path.startswith(config)]
assert folder_questions, 'the spies saw no lookup'
bad = [path for path in folder_questions if not (path + os.sep).startswith(str(root) + os.sep)
       or any(part in path.split(os.sep) for part in ('..',))
       or path.startswith((str(root / 'work' / 'link') + os.sep, str(root / 'work' / 'ws') + os.sep, str(root / 'work' / 'dead') + os.sep))]
assert bad == [], bad
# One lstat per part (B254): a stat that follows links could see a link swapped in after the lstat.
followed_below = [path for path in followed if isinstance(path, str) and (path + os.sep).startswith(str(root / 'work') + os.sep)]
assert followed_below == [], followed_below
print('ok')
"""
        with tempfile.TemporaryDirectory(prefix='tv-') as root, tempfile.TemporaryDirectory(prefix='tv-decoy-') as decoy:
            for folder in ('home', 'work', 'tmp'):
                (Path(root) / folder).mkdir()
            env = verify_server.clean_env(root, root)
            done = subprocess.run([sys.executable, '-c', script, root, decoy], env={**env, 'PYTHONPATH': str(HERE / 'dev')},
                                  cwd=str(HERE), capture_output=True, text=True, timeout=60)
            self.assertEqual((done.returncode, done.stdout.strip()), (0, 'ok'), done.stderr)


class Shutdown(unittest.TestCase):
    def test_a_server_that_exits_during_the_probe_counts_as_gone(self):
        """Under load, list-sessions can reach the private server while kill-server ends it."""
        original = verify_server.tmux_command
        self.addCleanup(setattr, verify_server, 'tmux_command', original)
        root = Path('/tmp/tv-shutdown-test')
        answers = {'gone': (1, 'server exited unexpectedly'), 'absent': (1, f'no server running on {root / "tmux.sock"}'),
                   'alive': (0, ''), 'other': (1, 'lost server')}
        for name, expected in (('gone', []), ('absent', []), ('alive', [f'private tmux still answers on {root / "tmux.sock"}']),
                               ('other', ['private tmux list-sessions failed: lost server'])):
            with self.subTest(name):
                code, text = answers[name]
                verify_server.tmux_command = lambda tmux, where, env, command: SimpleNamespace(
                    returncode=0 if command == 'kill-server' else code, stderr='' if command == 'kill-server' else text)
                self.assertEqual(verify_server.stop_tmux('tmux', root, {}), expected)


class Guard(unittest.TestCase):
    def test_reads_writes_executables_connects_and_signals(self):
        with (tempfile.TemporaryDirectory(dir=verify_server.TEMP) as folder,
              tempfile.TemporaryDirectory(dir=verify_server.TEMP) as other,
              tempfile.TemporaryDirectory(dir=verify_server.TEMP) as build,
              subprocess.Popen(['sleep', '60'], start_new_session=True) as decoy):
            try:
                root, outside, dist = map(Path, (folder, other, build))
                keep = outside / 'keep.txt'
                keep.write_text('decoy data')
                (outside / 'device-link').symlink_to(os.devnull)
                (dist / 'index.html').write_text('build')
                (root / 'link.txt').symlink_to(keep)
                done = subprocess.run([sys.executable, '-c', GUARDED, folder, other, build, str(decoy.pid)],
                                      env=verify_server.clean_env(root, dist), cwd=HERE / 'dev',
                                      capture_output=True, text=True, timeout=30)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIsNone(decoy.poll())
                self.assertEqual(keep.read_text(), 'decoy data')
                self.assertFalse((outside / 'dir-fd-created').exists())
                self.assertFalse((outside / 'spawn-created').exists())
                leaks = (root / 'leaks.log').read_text()
                self.assertIn('write ' + str(root / 'link.txt'), leaks)
                self.assertIn('read ' + str(outside), leaks)
                blocked = (root / 'blocked.log').read_text()
                for event in ('run true', 'run sh', 'run os.fork', 'run os.system', 'run os.posix_spawn',
                              'socket.connect', 'socket.sendto', 'socket.getaddrinfo',
                              'os.kill ' + str(decoy.pid), 'os.killpg ' + str(decoy.pid)):
                    self.assertIn(event, blocked)
            finally:
                decoy.terminate()
                decoy.wait(timeout=5)


WRAPPER_REFUSALS = [
    ('new-window',), ('send-keys', '-t', '%0', 'hello'), ('kill-server',),
    ('-S', '/not/a/socket', 'list-sessions'), ('-L', 'other', 'list-sessions'),
    ('list-sessions', '-F', '#(echo should-not-run)'),
    ('list-sessions', '-F', '#{session_id};', 'kill-server'), ('capture-pane', '-t', '%0'),
    ('set-option', '-g', '@not_allowed', '1'),
]


@unittest.skipUnless(TMUX, 'tmux is not installed')
class Wrapper(unittest.TestCase):
    def test_refuses_commands_before_contacting_a_socket(self):
        with tempfile.TemporaryDirectory(dir=verify_server.TEMP) as folder:
            root = Path(folder)
            verify_server.write_wrapper(root, TMUX)
            for args in WRAPPER_REFUSALS:
                with self.subTest(args=args):
                    run = subprocess.run([str(root / 'bin/tmux'), *args], capture_output=True, text=True, timeout=5)
                    self.assertNotEqual(run.returncode, 0)
                    self.assertIn('tmux wrapper refused', run.stderr)
            self.assertEqual((root / 'blocked.log').read_text().splitlines(),
                             ['tmux ' + args[0] for args in WRAPPER_REFUSALS])


def require_loopback(case):
    try:
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EPERM):
            case.skipTest('not run (sandbox): loopback socket: ' + str(exc))
        raise


# Separate processes and an isolated environment keep the tests away from live Tether state.
DECOYS = r'''
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json, os, signal, subprocess, threading, urllib.error, urllib.request
from pathlib import Path
import re
import server, verify_server

root = Path(os.environ['HOME']).parent
decoy_file = root.parent / 'decoy-scratch' / 'example' / 'index.html'
decoy_file.parent.mkdir(parents=True)
decoy_file.write_text('decoy preview contents')
server.previews.PREVIEWS = server.previews.Previews(scratch=lambda: decoy_file.parent.parent)
preview = server.previews.PREVIEWS.issue(str(decoy_file), root)['url']
decoy = subprocess.Popen(['sleep', '60'])
hits = []
class Decoy(BaseHTTPRequestHandler):
    def do_GET(self):
        hits.append(self.path)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"ok":true}')
    def log_message(self, *_):
        pass

def stop(*args, **kwargs):
    os.kill(decoy.pid, signal.SIGTERM)
    return {8888: 'stopped'}

server.dev_previews.PREVIEWS.stop = stop
try:
    with (ThreadingHTTPServer(('127.0.0.1', 0), Decoy) as outside,
          ThreadingHTTPServer(('127.0.0.1', 0), verify_server.fixture_handler(server.Handler, root, '%0')) as fixture):
        server.TTYD_PORT = outside.server_port
        server.friday_proxy.URL = f'http://127.0.0.1:{outside.server_port}'
        threads = []
        for listener in (outside, fixture):
            thread = threading.Thread(target=listener.serve_forever, kwargs={'poll_interval': .01})
            thread.start()
            threads.append(thread)
        try:
            def check(path, method='GET', payload=None, extra=None):
                origin = f'http://127.0.0.1:{fixture.server_port}'
                cookie = server.auth.COOKIE + '=' + server.auth.session_value()
                headers = {'Origin': origin, 'Cookie': cookie, 'X-Codex-Mobile': '1', 'Content-Type': 'application/json'}
                headers.update(extra or {})
                request = urllib.request.Request(origin + path, payload, headers, method=method)
                try:
                    with urllib.request.urlopen(request, timeout=5) as reply:
                        raise AssertionError((path, reply.status))
                except urllib.error.HTTPError as reply:
                    with reply:
                        assert reply.code == 403, (path, reply.code)
                        assert json.load(reply) == {'error': verify_server.OFF}
            check('/terminal/live/')
            check('/terminal/live/websocket', extra={'Upgrade': 'websocket', 'Connection': 'Upgrade'})
            check('/mobile/api/live/agent')
            check('/mobile/api/live/offer', 'PATCH', b'{}')
            check('/mobile/api/dev-preview/stop', 'POST', b'{"ports":[8888]}')
            check('/mobile/api/preview', 'POST', json.dumps({'path': str(decoy_file)}).encode())
            check(preview)
            assert not hits, hits
            assert decoy.poll() is None
        finally:
            for listener in (outside, fixture):
                listener.shutdown()
            for thread in threads:
                thread.join()
finally:
    if decoy.poll() is None:
        decoy.terminate()
    decoy.wait(timeout=5)
'''


class ProxyDecoys(unittest.TestCase):
    def test_real_handler_does_not_reach_decoys(self):
        require_loopback(self)
        with tempfile.TemporaryDirectory(dir=verify_server.TEMP) as folder:
            root = Path(folder) / 'fixture'
            (root / 'home').mkdir(parents=True)
            env = verify_server.clean_env(root, root / 'dist')
            env['PYTHONPATH'] = str(HERE / 'dev')
            done = subprocess.run([sys.executable, '-c', DECOYS], cwd=HERE, env=env,
                                  capture_output=True, text=True, timeout=45)
            self.assertEqual(done.returncode, 0, done.stderr)


@unittest.skipUnless(TMUX, 'tmux is not installed')
class Boot(unittest.TestCase):
    def setUp(self):
        require_loopback(self)
        self.dist = Path(tempfile.mkdtemp(dir=verify_server.TEMP))
        watch_request('own', self.dist)
        self.addCleanup(watch_request, 'stop', self.dist)
        (self.dist / 'index.html').write_text('<!doctype html><title>Fixture build</title>')
        self.env = verify_server.clean_env(self.dist, self.dist)
        decoy = private_tmux(self, 'ttz', self.env)
        self.decoy = Path(decoy.socket)
        decoy.tmux('new-session', '-d', '-s', 'Decoy', 'exec sleep 60').check_returncode()

    def tmux(self, sock, *args):
        return subprocess.run([TMUX, '-N', '-S', str(sock), '-f', '/dev/null', *args], env=self.env,
                              capture_output=True, text=True, timeout=10)

    def launch(self, launcher=(SCRIPT,), *, pass_fds=()):
        root = Path(tempfile.mkdtemp(prefix='tv-', dir=verify_server.TEMP))
        watch_request('own', root)
        watch_request('start', root, env=verify_server.clean_env(root, self.dist))
        self.addCleanup(watch_request, 'stop', root)
        process = subprocess.Popen([sys.executable, *launcher, '--dist', str(self.dist), '--until-stdin-closes',
                                    '--root', str(root)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.PIPE,
                                   pass_fds=pass_fds)
        return process, root

    def start(self, launcher=(SCRIPT,)):
        process, _ = self.launch(launcher)

        def stop():
            if process.poll() is None:
                process.terminate()
            try:
                output = process.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                output = process.communicate(timeout=5)
            return output[1].decode()

        self.addCleanup(stop)
        with selectors.DefaultSelector() as ready:
            ready.register(process.stdout, selectors.EVENT_READ)
            data = bytearray()
            import time
            deadline = time.monotonic() + 60
            while b'\n' not in data and (remaining := deadline - time.monotonic()) > 0 and ready.select(remaining):
                block = os.read(process.stdout.fileno(), 4096)
                if not block:
                    break
                data.extend(block)
        self.assertIn(b'\n', data, stop() if b'\n' not in data else '')
        return process, json.loads(data.splitlines()[0])

    def require_pidfd(self):
        if not hasattr(os, 'pidfd_open'):
            self.skipTest('pidfd_open is unavailable')
        try:
            os.close(os.pidfd_open(os.getpid()))
        except OSError as exc:
            if exc.errno != errno.ENOSYS:
                raise
            self.skipTest('pidfd_open is unavailable')

    def assert_child_exits_after_launcher_kill(self, process, pid):
        child = os.pidfd_open(pid)
        self.addCleanup(os.close, child)
        exited = False
        try:
            process.kill()
            self.assertEqual(process.wait(timeout=15), -signal.SIGKILL)
            exited = bool(select.select([child], [], [], 15)[0])
            self.assertTrue(exited, 'HTTP child survived the launcher SIGKILL')
        finally:
            if not exited:
                with suppress(ProcessLookupError):
                    signal.pidfd_send_signal(child, signal.SIGKILL)
                self.assertTrue(select.select([child], [], [], 5)[0], 'Could not stop the test HTTP child')

    def test_http_child_exits_when_launcher_is_killed(self):
        self.require_pidfd()
        process, info = self.start()
        self.assert_child_exits_after_launcher_kill(process, info['pid'])

    def test_http_child_exits_when_launcher_is_killed_during_boot(self):
        self.require_pidfd()
        launcher = '''
import os, subprocess, sys
sys.path.insert(0, os.path.dirname(sys.argv.pop(1)))
import verify_server

before_ready = """
import json, os, sys, threading
sys.path.insert(0, os.path.dirname(sys.argv.pop(1)))
import verify_server

check_root = verify_server.check_root
def held_root(*args):
    check_root(*args)
    print(json.dumps({'pid': os.getpid(), 'stage': 'check_root'}), flush=True)
    threading.Event().wait()

verify_server.check_root = held_root
sys.exit(verify_server.main())
"""
popen = subprocess.Popen
def held(args, **kwargs):
    if '--serve' in args:
        return popen([*args[:2], '-c', before_ready, *args[2:]], **kwargs)
    return popen(args, **kwargs)

subprocess.Popen = held
sys.exit(verify_server.main())
'''
        process, info = self.start(('-c', launcher, SCRIPT))
        self.assertEqual(info['stage'], 'check_root')
        self.assert_child_exits_after_launcher_kill(process, info['pid'])

    def request(self, info, path, method='GET', body=None, cookie=True):
        origin = f'http://127.0.0.1:{info["port"]}'
        headers = {'Origin': origin, 'X-Codex-Mobile': '1', 'Content-Type': 'application/json'}
        if cookie:
            headers['Cookie'] = f'{info["cookie"]["name"]}={info["cookie"]["value"]}'
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(origin + path, headers=headers, method=method, data=data)
        try:
            response = urllib.request.urlopen(request, timeout=10)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            return response.status, response.read()

    def test_serves_fixtures_only_and_cleans_up_on_signal(self):
        process, info = self.start()
        root = Path(info['root'])
        self.assertEqual(root.parent, verify_server.TEMP)
        status, body = self.request(info, '/mobile/api/sessions')
        self.assertEqual(status, 200, body)
        sessions = json.loads(body)['sessions']
        self.assertEqual([(entry['id'], entry['label'], entry['agent'], entry['thread']) for entry in sessions],
                         [(info['pane'], 'Fixture', 'claude', verify_server.SESSION)])
        self.assertTrue(sessions[0]['dir'].startswith(str(root)))
        status, body = self.request(info, '/mobile/api/chat?session=' + info['pane'].replace('%', '%25'))
        self.assertEqual(status, 200, body)
        messages = json.loads(body)['messages']
        self.assertEqual([(message['role'], message.get('kind')) for message in messages], [
            ('user', None), ('user', None), ('assistant', None), ('user', None), ('assistant', None),
            ('user', None), ('assistant', None),  # B1546: the partial audit with its Not checked list
            ('assistant', 'advisor'), ('assistant', 'actions'), ('assistant', 'advisor'), ('user', None), ('user', None),
        ])
        self.assertEqual([message['advisor']['status'] for message in messages if message.get('kind') == 'advisor'],
                         ['answered', 'error'])
        self.assertNotIn(b'encrypted_content', body)
        self.assertIn(verify_server.CHAT_LINE.encode(), body)
        self.assertIn(f'start it with `APPROVED {verify_server.REVIEW_COMMIT}`'.encode(), body)  # the chat-review surface
        self.assertEqual((messages[0]['source'], messages[0]['prompt']), ('tether', 'review'))
        # The chat-agent-message surface: the full text and its sender, not the pointer line (B1395).
        self.assertEqual({key: messages[-2].get(key) for key in ('source', 'prompt', 'sender', 'text', 'unavailable')},
                         {'source': 'tether', 'prompt': 'agent-message', 'sender': 'B12 parser fix',
                          'text': verify_server.AGENT_MESSAGE, 'unavailable': None})
        # The chat-agent-message-unavailable surface: a missing file keeps the pointer line and marks it.
        self.assertEqual({key: messages[-1].get(key) for key in ('source', 'prompt', 'sender', 'unavailable')},
                         {'source': 'tether', 'prompt': 'agent-message', 'sender': verify_server.AGENT_MESSAGE_LONG_SENDER,
                          'unavailable': True})
        self.assertRegex(messages[-1]['text'], r'^\[Tether message\] Read the full text in \S+/prompt-files/0{31}2\.txt$')
        self.assertNotIn(b'[Tether id ', body)
        for title in (b'Write the release notes', b'Fix the flaky share test', b'Add backlog search', b'Draw the new icon set'):
            self.assertNotIn(title, body)
        status, body = self.request(info, '/mobile/api/projects/backlog')
        self.assertEqual(status, 200, body)
        self.assertIn('Fix the flaky share test', json.loads(body)['text'])
        self.assertEqual(self.request(info, '/mobile/api/sessions', cookie=False)[0], 401)
        self.assertEqual(json.loads(self.request(info, '/mobile/api/codex-runs')[1]),
                         {'pane': info['pane'], 'running': 0, 'runs': []})
        self.assertIn(b'Fixture build', self.request(info, '/chat/')[1])
        self.assertEqual(self.request(info, '/chat/', 'HEAD'), (200, b''))
        self.assertEqual(self.request(info, '/mobile/api/prefs', 'POST', {'changes': {'theme': 'dark'}})[0], 200)
        self.assertEqual(json.loads(self.request(info, '/mobile/api/update')[1])['mode'], 'off')
        self.assertEqual((root / 'leaks.log').read_text(), '')
        self.assertEqual((root / 'blocked.log').read_text(), '')
        sock = root / 'tmux.sock'
        panes = self.tmux(sock, 'list-panes', '-a', '-F', '#{pane_pid}')
        panes.check_returncode()
        pid = int(panes.stdout.strip())
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(timeout=15), 0)
        self.assertTrue(root.is_dir())
        self.tmux(sock, 'list-sessions').check_returncode()
        self.assertTrue(self.doCleanups())
        self.assertFalse(root.exists())
        self.assertNotEqual(self.tmux(sock, 'list-sessions').returncode, 0)
        # A session killed with its private server can briefly leave a zombie until its parent reaps it.
        shown = subprocess.run(['ps', '-p', str(pid), '-o', 'stat='], capture_output=True, text=True, timeout=5)
        self.assertTrue(shown.returncode == 1 or shown.returncode == 0 and shown.stdout.startswith('Z'), shown.stdout)

    def test_actions_and_socket_overrides_never_change_private_or_decoy_tmux(self):
        _, info = self.start()
        root = Path(info['root'])
        private = root / 'tmux.sock'

        def windows(sock):
            result = self.tmux(sock, 'list-windows', '-a', '-F', '#{session_name}:#{window_id}')
            result.check_returncode()
            return result.stdout.splitlines()

        before, other = windows(private), windows(self.decoy)
        self.assertEqual(len(before), 1)
        self.assertEqual(len(other), 1)
        self.assertTrue(before[0].startswith('Fixture:'))
        self.assertTrue(other[0].startswith('Decoy:'))
        actions = {
            'start': {'session': info['pane'], 'agent': 'claude'},
            'login/start': {'agent': 'claude', 'method': 'claudeai'},
            'tmux-sessions': {'name': 'Worktree', 'worktree': 'fixture-decoy'},
            'agent-tab': {'session': info['pane'], 'agent': 'codex'},
        }
        for path, data in actions.items():
            with self.subTest(path=path):
                status, body = self.request(info, '/mobile/api/' + path, 'POST', data)
                self.assertEqual(status, 403, body)
        wrapper = root / 'bin/tmux'
        for args in (*WRAPPER_REFUSALS, ('-S', str(self.decoy), 'kill-server'), ('-L', self.decoy.name, 'kill-server')):
            result = subprocess.run([str(wrapper), *args], capture_output=True, text=True, timeout=5)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('tmux wrapper refused', result.stderr)
        shown = subprocess.run([str(wrapper), 'display-message', '-p', '#{socket_path}'],
                               capture_output=True, text=True, timeout=5, check=True)
        self.assertEqual(shown.stdout.strip(), str(private))
        self.assertEqual(windows(private), before)
        self.assertEqual(windows(self.decoy), other)


if __name__ == '__main__':
    unittest.main()

"""Sleeping tab contracts. All tmux commands and agent processes are simulated."""
import unittest_isolated  # noqa: F401

from contextlib import ExitStack, contextmanager, nullcontext
from io import BytesIO
from itertools import product
import json
import os
from pathlib import Path
import pty
import re
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
from unittest.mock import Mock, patch

import agents
import auto_resume
import helper_tabs
import history
import pane_transition
import paths
import procinfo
import server
import sleep_state
import sleep_tabs
import terminal_input
import undo
import work_fix
import work_items
from own_time import own_time
from test_auto_resume import FakeTmux
from test_tmux_isolation import private_tmux

LATE_CLAUDE = ('An MCP server in this tab ({name}) started more than 30 s after the agent. Tether verified late MCP '
               'launches only for Claude Code 2.1.332, 2.1.333, 2.1.336, 2.1.337, and Claude Code of an unknown '
               'version may launch them differently. Restart the agent in this tab to let it sleep.')
MCP_BACKGROUND_RESULT = {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'c1', 'content': [
    {'type': 'text', 'text': 'MCP tool "srv/slow" is still running after 120s. It was moved to the background as task kres31tzs'}]}]}}
THREAD = '0f8fad5b-d9cb-469f-a165-70867728950e'
OTHER = 'c1a121f8-e24d-43a7-a1fc-e0dfa30e21ba'
FIXTURES = Path(__file__).with_name('fixtures')
MIB = 1024 * 1024
PANE_SCOPE = '/test.slice/tmux-spawn-1.scope'
PROCESS_BLIND = "Tether cannot see this tab's background processes on this system, so it does not put it to sleep."
PANE_STATE = '#{pane_pid}\t#{pane_dead}\t#{@tether_sleep}'
STATUS_AND_DRAFT = terminal_input.status_and_draft
LIVE_STATUS = terminal_input.live_status
PREFS_LOAD = server.prefs_sync.load


class SleepTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cwd = self.root / 'project#1;'
        self.cwd.mkdir()
        self.transcript = self.root / ('rollout-2026-11-25T09-00-00-' + THREAD + '.jsonl')
        self.transcript.write_text('{}\n')
        self.registry = self.root / '.claude' / 'sessions' / 'registry.json'
        self.entry = dict(id='%1', label='work', tmux_session='$1', position='2.0', writable=True,
                          agent='claude', thread=THREAD, pane_name='A tab', pane_icon='moon',
                          pane_pid=100, pane_start='100', owner_pid=101, process_start='101',
                          registry=str(self.registry), transcript=str(self.transcript), cwd=str(self.cwd))
        self.tmux = FakeTmux()
        self.tmux.add(self.entry, pane_pid='100', pane_dead='0', pane_in_mode='0',
                      cursor_x='1', cursor_y='3', history_size='12', pane_width='60', pane_height='40', pane_input_off='0',
                      **{'@chat_name': 'A tab', '@chat_icon': 'moon', 'default-shell': '/bin/zsh'})
        self.pid = 100
        self.procs = {100: (1, 'zsh'), 101: (100, 'claude')}
        self.sessions = {}
        self.ttys = {}
        self.outside_scope = set()
        self.starts = {}
        self.fds = {}
        self.argvs = {}
        self.env = {}
        self.exes = {}
        self.cwds = {}
        self.rollout = str(self.transcript)
        self.held = {}
        self.peers = {}
        self.rss = {100: 4 * MIB, 101: 640 * MIB}
        self.mode = 'agent'
        self.marker = ''
        self.leftover = False
        self.failed_respawn = False
        self.failed_login = False
        self.placeholder_exits = 0
        self.live_start = True
        self.bound = True
        self.clock = 0
        self.lock = threading.Lock()
        self.invalidate = Mock()
        self.resize = Mock()
        self.web_draft = Mock(return_value='')
        self.grant = Mock(return_value=False)
        self.status = {'state': 'Idle'}
        self.run = Mock(side_effect=self.run_tmux)
        config = FIXTURES / 'idle_tabs' / 'config'
        self.claude_file = self.root / '.claude.json'
        self.claude_config = self.root / '.claude'
        shutil.copytree(config / 'claude', self.claude_config)
        self.registry.parent.mkdir()
        self.write_registry(101)
        plugin_index = self.claude_config / 'plugins/installed_plugins.json'
        plugin_index.write_text(plugin_index.read_text().replace('INSTALL_ROOT', str(self.claude_config)))
        self.codex_file = self.root / 'config.toml'
        shutil.copyfile(config / 'codex.toml', self.codex_file)
        self.codex_cache = self.root / 'codex-mcp/plugins/cache'
        shutil.copytree(config / 'codex/plugins/cache', self.codex_cache)
        self.codex_plugin = self.codex_cache / 'openai-curated-remote/creative-production/0.1.25'
        self.cwds[203] = str(self.codex_plugin)
        bin_dir = self.root / 'bin'
        bin_dir.mkdir()
        code_mode = bin_dir / 'codex-code-mode'
        code_mode.symlink_to(sys.executable)
        self.enterContext(patch.dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ.get('PATH', '')))
        self.patch(paths, 'claude_mcp_paths', side_effect=lambda cwd: (self.claude_file, self.claude_config, cwd / '.mcp.json'))
        self.patch(paths, 'codex_mcp_path', return_value=self.codex_file)
        self.patch(paths, 'codex_plugin_cache', return_value=self.codex_cache)
        self.patch(server.prefs_sync, 'FILE', self.root / 'prefs.json')
        self.patch(paths, 'CACHE', self.root)
        self.patch(paths, 'SCOPE_TMUX', False)
        self.patch(auto_resume, '_tombstones', {})
        self.patch(sleep_state, '_resume_reservations', {})
        self.patch(auto_resume.prefs_sync, 'load', return_value={'prefs': {}})
        self.patch(sleep_tabs, '_transcript', return_value=str(self.transcript))
        self.patch(sleep_tabs.procinfo, 'table', side_effect=lambda *_a, **_kw: dict(self.procs))
        self.patch(sleep_tabs.procinfo, 'pids', side_effect=lambda _proc: list(self.procs))
        self.patch(sleep_tabs.procinfo, 'DARWIN', False)
        self.patch(sleep_tabs.procinfo, 'read_text', side_effect=self.read_process_file)
        self.patch(sleep_tabs.procinfo, 'stat_fields', side_effect=self.stat_fields)
        self.patch(sleep_tabs.procinfo, 'comm', side_effect=lambda pid, _proc: self.procs[pid][1])
        self.patch(sleep_tabs.procinfo, 'fd_target', side_effect=self.fd_target)
        self.patch(sleep_tabs.procinfo, 'fd_names', side_effect=lambda pid, _: list(self.descriptors(pid)))
        self.patch(sleep_tabs.procinfo, 'unix_socket_peers', side_effect=lambda: self.peers)
        self.patch(sleep_tabs.procinfo, 'cwd', side_effect=lambda pid, _proc=None: self.cwds.get(pid, str(self.cwd)))
        self.patch(sleep_tabs.procinfo, 'exe', side_effect=self.exe)
        self.patch(sleep_tabs.procinfo, 'start_ticks', side_effect=self.start_ticks)
        self.patch(sleep_tabs.procinfo, 'rss_bytes', side_effect=lambda pid, _run: self.rss[pid])
        self.patch(sleep_tabs.procinfo, 'argv', side_effect=self.argv)
        self.patch(sleep_tabs.procinfo, 'environ', side_effect=lambda pid, _: self.env.get(pid, []))
        self.verifies = self.patch(terminal_input, 'verify')
        self.patch(terminal_input, 'live_status', side_effect=lambda *_, **_kw: self.status)
        self.prompt = self.patch(terminal_input, 'empty_prompt')
        def status_and_draft(entry, run, *, capture_frame=None):
            self.prompt()
            if capture_frame:
                capture_frame(entry, run)
            return self.status, []
        self.final_probe = Mock(side_effect=status_and_draft)
        self.preflight_probe = Mock(side_effect=status_and_draft)
        self.patch(terminal_input, 'status_and_draft', side_effect=lambda *args, **kwargs: (
            self.final_probe if self.marker and self.lock.locked() else self.preflight_probe)(*args, **kwargs))
        self.patch(sleep_tabs.attention.STORE, 'ask', return_value=None)
        self.patch(sleep_tabs.self_close, 'pending', return_value=False)
        self.patch(sleep_tabs.continuations, 'ROOT', self.root / 'continuations')
        self.patch(sleep_tabs.review_links, 'FILE', self.root / 'review-links.json')
        self.patch(sleep_tabs.helper_tabs, 'read_panes', return_value={'%1': helper_tabs.PaneOptions(None, session='$1')})
        self.patch(sleep_tabs.subagents, 'listing', return_value={'agents': [], 'tasks': []})
        self.patch(sleep_tabs.live, 'read', return_value={'goal': None, 'tasks': []})
        self.patch(sleep_tabs.live, 'mcp_calls', return_value=[])
        self.audits = self.patch(sleep_tabs.audit, 'record')
        check_login_shell = sleep_state.check_login_shell
        # Simulated panes use /bin/zsh as default-shell even on hosts without zsh installed.
        self.patch(sleep_state, 'check_login_shell',
                   side_effect=lambda shell: sleep_state.wake_cd(shell) if shell == '/bin/zsh' else check_login_shell(shell))

    def write_registry(self, pid, thread=THREAD):
        self.registry.write_text(json.dumps(dict(pid=pid, sessionId=thread, status='idle', kind='interactive',
                                                 cwd=str(self.cwd), tmux='test.%1')))

    def start_wake_agent(self):
        self.mode = 'agent'
        self.procs[self.pid + 1] = (self.pid, self.entry['agent'])
        self.write_registry(self.pid + 1)
        self.rss.update({self.pid: 4 * MIB, self.pid + 1: 640 * MIB})

    def patch(self, module, attr, *args, **kwargs):
        return self.enterContext(patch.object(module, attr, *args, **kwargs))

    def argv(self, pid, _proc=None):
        if pid not in self.procs:
            raise ProcessLookupError(pid)
        if self.procs[pid][1] == 'python':
            return [os.fsencode(sys.executable), os.fsencode(sleep_state.PLACEHOLDER)]
        return [*map(os.fsencode, self.argvs.get(pid, [self.procs[pid][1]])), b'']

    def exe(self, pid, _proc):
        if pid in self.exes:
            return self.exes[pid]
        name = self.procs[pid][1]
        if name == 'MainThread' or name.startswith('npm exec '):
            name = 'node'
        return shutil.which(name) or sys.executable

    def start_ticks(self, pid):
        if pid not in self.procs:
            raise ProcessLookupError(pid)
        return self.starts.get(pid, str(pid))

    def read_process_file(self, path):
        if Path(path) == Path(f'/proc/{self.pid}/cgroup'):
            return f'0::{PANE_SCOPE}\n'
        if Path(path) == Path(f'/sys/fs/cgroup{PANE_SCOPE}/cgroup.procs'):
            return ''.join(f'{pid}\n' for pid in self.procs if pid not in self.outside_scope)
        raise FileNotFoundError(path)

    def stat_fields(self, pid, _proc=None):
        fields = ['0'] * 20
        fields[19] = self.start_ticks(pid)
        fields[1] = str(self.procs[pid][0])
        fields[3] = str(self.sessions.get(pid, self.pid))
        fields[4] = str(self.ttys.get(pid, 34817))
        return fields

    def fd_target(self, pid, fd, _proc):
        if fd in (0, 1):
            return self.fds.get(pid, ('/dev/pts/1', '/dev/pts/1'))[fd]
        if fd == 2:
            return self.fds.get(pid, ('/dev/pts/1', '/dev/pts/1'))[1] + '-stderr'
        if fd == 1000:
            return self.rollout
        return self.held[pid][fd - 3]

    def descriptors(self, pid):
        yield from range(3, 3 + len(self.held.get(pid, [])))
        if self.procs.get(pid, (None, None))[1] == 'codex' and self.rollout:
            yield 1000

    def load_process_fixture(self, name):
        for row in (FIXTURES / 'idle_tabs' / f'{name}.procs').read_text().splitlines():
            if row.startswith('held '):
                _, pid, *targets = row.split()
                self.held.setdefault(int(pid), []).extend(targets)
            elif row.startswith('peer '):
                _, inode, peer = row.split()
                self.peers[int(inode)] = int(peer)
            elif row.startswith('argv '):
                _, pid, argv = row.split(maxsplit=2)
                self.argvs[int(pid)] = json.loads(argv)
            else:
                pid, parent, _group, session, tty, start, fd0, fd1, comm = row.split(maxsplit=8)
                self.procs[int(pid)] = (int(parent), comm)
                self.sessions[int(pid)] = int(session)
                self.ttys[int(pid)] = int(tty)
                self.starts[int(pid)] = start
                self.fds[int(pid)] = fd0, fd1

    def run_tmux(self, argv, **kwargs):
        cmd, *args = argv[1:]
        if cmd == 'display-message' and ';' in args:
            split = argv.index(';')
            state = self.run_tmux(argv[:split], **kwargs)
            frame = self.run_tmux([argv[0], *argv[split + 1:]], **kwargs)
            return subprocess.CompletedProcess(argv, 0, state.stdout + '\n' + frame.stdout, '')
        if cmd == 'if-shell' and args[:2] == ['-F', '-t']:
            guard, child = args[-2:]
            if 'pane_input_off' in guard or child.startswith('select-pane'):
                self.assertTrue(self.lock.locked())
            return self.tmux.pane_guarded(argv, self.run_tmux, **kwargs)
        if cmd == 'if-shell':  # Auto Resume binds its commands to one tmux server.
            result = self.tmux.guarded(argv)
            if result.returncode and kwargs.get('check'):
                raise subprocess.CalledProcessError(result.returncode, argv, result.stdout, result.stderr)
            return result
        if cmd == 'select-pane':
            self.tmux.panes['%1']['pane_input_off'] = '1' if '-d' in args else '0'
        if cmd == 'respawn-pane':
            retry = self.tmux.panes['%1']['pane_dead'] == '1' and pane_transition.reason('%1') == pane_transition.SLEEPING
            self.assertEqual(self.lock.locked(), not retry)
            if self.failed_respawn:
                raise subprocess.CalledProcessError(1, argv)
            if args[-1] == sleep_state.PLACEHOLDER:
                self.mode = 'placeholder'
                self.pid += 100
                self.procs = {self.pid: (1, 'python')}
                if self.leftover:
                    self.procs[101] = (1, 'claude')
                self.tmux.panes['%1']['pane_dead'] = '0'
                if self.placeholder_exits:
                    self.assertEqual(self.tmux.panes['%1']['remain-on-exit'], 'on')
                    self.placeholder_exits -= 1
                    self.mode = 'shell'
                    self.procs.clear()
                    self.tmux.panes['%1']['pane_dead'] = '1'
            else:
                self.mode = 'shell'
                self.pid += 100
                self.procs = {self.pid: (1, Path(args[-5]).name)}
                self.argvs[self.pid] = args[-5:]
                self.env[self.pid] = [args[args.index('-e') + 1].encode()]
                self.tmux.panes['%1'].update(pane_dead='0', pane_current_command=Path(args[-5]).name)
                self.assertEqual(self.tmux.panes['%1']['remain-on-exit'], 'on')
                if self.failed_login:
                    self.procs.clear()
                    self.tmux.panes['%1']['pane_dead'] = '1'
                elif self.live_start:
                    self.start_wake_agent()
            self.tmux.panes['%1']['pane_pid'] = str(self.pid)
        elif cmd == 'display-message' and args[-1] == 'sent':
            return subprocess.CompletedProcess(argv, 0, 'sent', '')
        elif cmd == 'display-message' and args[-1] == '#{default-shell}':
            return subprocess.CompletedProcess(argv, 0, '/bin/zsh\n', '')
        elif cmd == 'show-options' and args[-1] == 'remain-on-exit':
            return subprocess.CompletedProcess(argv, 0, self.tmux.panes['%1'].get('remain-on-exit', ''), '')
        elif cmd == 'set-option':
            if args[0] == '-pu':
                self.tmux.panes['%1'].pop(args[-1], None)
                if args[-1] == sleep_state.OPTION:
                    self.marker = ''
                return subprocess.CompletedProcess(argv, 0, '', '')
            if args[-2] == sleep_state.OPTION:
                self.marker = args[-1]
        return self.tmux(argv, **kwargs)

    def discover(self, _run=None, **_sessions_kwargs):
        if self.mode == 'placeholder':
            marker = sleep_state.parse(self.marker)
            sleeping = {key: value for key, value in marker.items() if key != 'v'}
            sleeping['transcript'] = str(self.transcript)
            return [dict(id='%1', agent='shell', writable=False, pane_pid=self.pid, pane_start=str(self.pid),
                         label='work', tmux_session='$1', position='2.0', sleeping=sleeping, sleep_marker=self.marker)]
        if self.mode == 'shell':
            return self.discover_tmux_shell(_run)
        entry = dict(self.entry, pane_pid=self.pid, pane_start=str(self.pid), owner_pid=self.pid + 1,
                     process_start=str(self.pid + 1), pending_conversation=not self.bound)
        if self.marker:
            entry.update(sleeping=sleep_state.parse(self.marker), sleep_marker=self.marker)
        return [entry]

    def discover_wake_pane(self, pane, run):
        if self.entry['agent'] == 'codex':
            # These tests use an injected discovery result for Codex. Claude reads the live registry below.
            return dict(self.discover(run)[0], sleep_marker=self.marker)
        with patch.object(agents, 'HOME', self.root):
            return next(iter(self.discover_tmux_shell(run, pane_id=pane)), None)

    def action(self, action, **body):
        return sleep_tabs.dispatch(dict(action=action, pane='%1', thread=THREAD) | body, discover=self.discover,
                                   discover_pane=self.discover_wake_pane,
                                   lock=self.lock, invalidate=self.invalidate, web_draft=self.web_draft,
                                   browser_grant=self.grant, resize=self.resize, run=self.run,
                                   now=lambda: 12345, clock=lambda: self.clock, sleep=self.advance)

    def advance(self, seconds):
        self.clock += seconds

    def commands(self, name):
        return [argv[2:] for argv in self.tmux.calls if argv[1] == name]

    def reason(self, text, entry=None):
        entry = self.entry if entry is None else entry
        reasons = sleep_tabs.eligibility(entry, THREAD, entries=[entry], web_draft=self.web_draft,
                                         browser_grant=self.grant, run=self.run)
        self.assertTrue(any(text in reason for reason in reasons), reasons)
        return reasons

    def test_identity_vetoes(self):
        self.assertEqual(sleep_tabs.eligibility(None, THREAD, entries=[], web_draft=self.web_draft, browser_grant=self.grant),
                         ['That tab has closed.'])
        for changes, reason in (({'agent': 'shell'}, 'Only Claude'), ({'agent': 'antigravity'}, 'Only Claude'),
                                ({'thread': OTHER}, 'another chat'), ({'pending_conversation': True}, 'another chat'),
                                ({'friday_draft': True}, 'Friday draft'), ({'friday_ask': True}, 'Friday Ask'),
                                ({'keep_awake': True}, 'Keep awake')):
            with self.subTest(changes=changes):
                self.reason(reason, self.entry | changes)

    def test_dry_run_collects_independent_vetoes_without_writes(self):
        self.status.update(state='Unknown', approval={'kind': 'tool'}, attention={'kind': 'question'},
                           tasks={'shell': 1}, crons=[{'id': 'job'}])
        self.prompt.side_effect = terminal_input.DraftError('There is an unsent draft in the agent input.')
        self.web_draft.return_value = 'unsent'
        self.grant.return_value = True
        with patch.object(sleep_tabs.attention.STORE, 'ask', return_value={'kind': 'reply'}), \
                patch.object(sleep_tabs.self_close, 'pending', return_value=True):
            result = self.action('check', panes=[{'pane': '%1', 'thread': THREAD}, {'pane': '%2', 'thread': OTHER}])
        row, other = result['results']
        self.assertFalse(row['ok'])
        for reason in ('confirm that it is idle', 'approval', 'pending prompt', 'background tasks', 'scheduled jobs',
                       'unsent text', 'draft in Tether', 'open question', 'signed browser', 'set to close'):
            self.assertTrue(any(reason in text for text in row['reasons']), row)
        self.assertEqual(other, {'pane': '%2', 'ok': False, 'reasons': ['That tab has closed.']})
        self.run.assert_called_once_with(
            [paths.TMUX, 'display-message', '-p', '-t', '%1', '#{default-shell}'],
            timeout=5, check=True, capture_output=True, text=True)
        self.audits.assert_not_called()

    def test_an_unsent_message_of_a_direct_tab_vetoes(self):
        self.status['closeHold'] = 'unsent'
        self.reason('confirm that it is idle')

    def test_unverified_identity_and_transcript_veto(self):
        self.verifies.side_effect = terminal_input.ConversationChanged('The agent restarted.')
        with patch.object(sleep_tabs, '_transcript', return_value=''):
            reasons = self.reason('agent restarted')
        self.assertTrue(any('history file' in reason for reason in reasons))
        self.prompt.assert_not_called()

    def test_background_tasks_goals_and_unreadable_sources_veto(self):
        monitor = {'state': 'running', 'kind': 'monitor', 'command': 'tail -f output', 'started': 12000}
        with patch.object(sleep_tabs.subagents, 'listing', return_value={'agents': [{'state': 'running'}], 'tasks': []}), \
                patch.object(sleep_tabs.live, 'read', return_value={'tasks': [monitor], 'goal': {'met': False}}), \
                patch.object(sleep_tabs.task_process, 'running', return_value=True) as running:
            reasons = self.reason('subagents to finish')
            self.assertTrue(any('background shells' in reason for reason in reasons))
            self.assertTrue(any('active goal' in reason for reason in reasons))
            running.assert_called_once_with(101, monitor, 12000, strict=True)
        for source, attr, error in ((sleep_tabs.subagents, 'listing', PermissionError()),
                                    (sleep_tabs.live, 'read', ValueError('corrupt'))):
            with self.subTest(source=source), patch.object(source, attr, side_effect=error):
                self.reason('Tether could not')
        codex = self.entry | {'agent': 'codex'}
        with patch.object(sleep_tabs.live, 'codex_goal', return_value={'status': 'active'}):
            self.reason('active goal', codex)
        with patch.object(sleep_tabs.live, 'codex_goal', side_effect=sqlite3.DatabaseError('locked')):
            self.reason('Codex goal', codex)

    def test_a_background_mcp_call_of_this_agent_process_vetoes(self):
        reason = sleep_tabs.BLOCKERS['mcp_call'][1]
        for started, since, refused in ((1000, 990, True), (1000, None, True), (None, 990, True),
                                        (900, 990, False), (1000, 1004, True)):
            calls = [{'id': 'kres31tzs', 'title': 'mcp__srv__slow', 'started': started, 'state': 'running'},
                     {'id': 'old0001', 'title': 'mcp__srv__slow', 'started': 10, 'state': 'ended'}]
            with self.subTest(started=started, since=since), \
                    patch.object(sleep_tabs.live, 'mcp_calls', return_value=calls), \
                    patch.object(sleep_tabs.subagents, 'owner_since',
                                 side_effect=ValueError('unverified') if since is None else lambda *_a, **_k: since):
                reasons = sleep_tabs.eligibility(self.entry, THREAD, entries=[self.entry], web_draft=self.web_draft,
                                                 browser_grant=self.grant, run=self.run)
                self.assertEqual(reason in reasons, refused, reasons)
                self.assertFalse(any('background shells' in text for text in reasons), reasons)
        with patch.object(sleep_tabs.live, 'mcp_calls', return_value=[]) as calls, \
                patch.object(sleep_tabs.subagents, 'owner_since', return_value=990):
            self.assertNotIn(reason, sleep_tabs.eligibility(self.entry, THREAD, entries=[self.entry], web_draft=self.web_draft,
                                                            browser_grant=self.grant, run=self.run))
            calls.assert_called_once_with(self.entry['transcript'], 990)  # linked transcripts since the agent start
        with patch.object(sleep_tabs.live, 'mcp_calls', side_effect=ValueError('The transcript has an incomplete record.')):
            self.reason('MCP call records')

    def process_refusal(self, reason):
        self.assertEqual(self.action('check', panes=[dict(pane='%1', thread=THREAD)])['results'],
                         [dict(pane='%1', ok=False, reasons=[reason])])
        with self.assertRaises(sleep_tabs.Refused) as refused:
            self.action('sleep')
        self.assertEqual(str(refused.exception), reason)
        self.assertEqual(self.commands('respawn-pane'), [])

    def test_idle_claude_and_codex_helpers_allow_sleep(self):
        for agent, extra in (('claude', None), ('codex', None), ('codex', 'codex_code_mode')):
            with self.subTest(agent=agent, extra=extra), patch.object(sleep_tabs.live, 'codex_goal', return_value=None):
                self.pid = 100 if agent == 'claude' else 200
                self.entry['agent'] = agent
                self.procs.clear()
                self.load_process_fixture(f'{agent}_idle')
                if extra:
                    self.load_process_fixture(extra)
                    self.process_refusal(
                        'An MCP server in this tab (codex-code-mode) started more than 30 s after the agent. Tether '
                        'verified late MCP launches only for Codex 0.172.0, and Codex of an unknown version may launch '
                        'them differently. Restart the agent in this tab to let it sleep.')
                    self.starts[206] = str(int(self.starts[201]) + 11 * os.sysconf('SC_CLK_TCK'))
                result = self.action('check', panes=[dict(pane='%1', thread=THREAD)])
                self.assertEqual(result['results'], [dict(pane='%1', ok=True, reasons=[])])

    def test_mcp_process_proof_requires_config_time_and_the_full_chain(self):
        ticks = os.sysconf('SC_CLK_TCK')
        for role, seconds in (('head', 2), ('head', 31), ('chain', 2), ('chain', 31),
                              ('configured', 31), ('unconfigured', 1)):
            with self.subTest(role=role, seconds=seconds), ExitStack() as cleanup:
                env = SleepTests()
                cleanup.callback(env.doCleanups)
                env.setUp()
                env.load_process_fixture('claude_idle')
                if role == 'configured':
                    pid, name = 102, 'mcp@latest'
                elif role == 'chain':
                    pid, name = 104, 'sleep'
                    env.argvs[pid] = ['sleep', '60']
                    env.procs[pid] = (103, name)
                else:
                    pid, name = 105, 'sleep' if role == 'head' else 'node'
                    env.procs[pid] = (101, name)
                    env.argvs[pid] = [name, '60' if role == 'head' else './unconfigured.mjs']
                    env.fds[pid] = env.fds[102]
                env.starts[pid] = str(int(env.starts[101]) + seconds * ticks)
                env.process_refusal(LATE_CLAUDE.format(name=name) if role == 'configured'
                                    else f'A process still runs in this tab ({name}). Stop it first.')

    def name_of(self, pid):
        argv = self.argvs.get(pid)
        return os.path.basename(argv[0]) if argv else self.procs[pid][1]

    def codex_binary(self, owner, version, *, form='npm'):
        """Point the agent's executable at a fake Codex install of `version` (None: not a known install form)."""
        if version is None:
            return
        if form == 'npm':
            package = self.root / 'node_modules' / '@openai' / 'codex-linux-x64'
            binary = package / 'vendor' / 'x86_64-unknown-linux-musl' / 'bin' / 'codex'
            binary.parent.mkdir(parents=True, exist_ok=True)
            (package / 'package.json').write_text(json.dumps({'name': '@openai/codex', 'version': f'{version}-linux-x64'}))
        else:
            binary = self.root / '.codex' / 'packages' / 'releases' / f'{version}-x86_64-unknown-linux-musl' / 'bin' / 'codex'
            binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_bytes(b'')
        self.exes[owner] = str(binary)
        self.patch(sleep_tabs, '_exe_is', side_effect=lambda pid, path, _proc: pid == owner and Path(path) == binary)

    def late_launch(self, agent, seconds, *, session=None, version):
        """Move the idle fixture's MCP launch (head and chain) to start `seconds` after the agent."""
        ticks = os.sysconf('SC_CLK_TCK')
        self.pid = 100 if agent == 'claude' else 200
        self.entry['agent'] = agent
        self.procs.clear()
        self.load_process_fixture(f'{agent}_idle')
        owner = self.pid + 1
        if agent == 'claude':
            self.entry['agent_version'] = version  # from the running process's session registry
        else:
            self.codex_binary(owner, version)
        heads = [pid for pid, (parent, _) in self.procs.items() if parent == owner]
        for head in heads:
            shift = int(self.starts[owner]) + seconds * ticks - int(self.starts[head])
            branch = [head]
            while branch:
                pid = branch.pop()
                self.starts[pid] = str(int(self.starts[pid]) + shift)
                if session is not None:
                    self.sessions[pid] = session
                branch.extend(child for child, (parent, _) in self.procs.items() if parent == pid)
        return heads

    def test_verified_late_mcp_launch_sleeps_and_a_tool_lookalike_refuses_at_any_age(self):
        # Live 2026-11-25: Codex started its MCP servers 99 s late, after its update dialog closed (B602).
        for (agent, version), seconds in product((('claude', '2.1.337'), ('codex', '0.172.0')), (2, 31, 99, 3600)):
            with self.subTest(agent=agent, seconds=seconds), ExitStack() as cleanup, \
                    patch.object(sleep_tabs.live, 'codex_goal', return_value=None):
                env = SleepTests()
                cleanup.callback(env.doCleanups)
                env.setUp()
                env.late_launch(agent, seconds, version=version)
                self.assertEqual(env.action('check', panes=[dict(pane='%1', thread=THREAD)])['results'],
                                 [dict(pane='%1', ok=True, reasons=[])])
            # The same processes, started by a tool call: the tool runner starts a new session (setsid) and the
            # process stays its leader. Identical argv, executable, cwd, parent and agent-held stdio.
            with self.subTest(agent=agent, seconds=seconds, lookalike=True), ExitStack() as cleanup, \
                    patch.object(sleep_tabs.live, 'codex_goal', return_value=None):
                env = SleepTests()
                cleanup.callback(env.doCleanups)
                env.setUp()
                heads = env.late_launch(agent, seconds, version=version)
                env.sessions[heads[0]] = heads[0]
                env.process_refusal(f'A process still runs in this tab ({env.name_of(heads[0])}). Stop it first.')

    def test_codex_gate_reads_the_running_binary_not_the_chat_creator(self):
        # Review 1: a rollout keeps the session_meta of the Codex that created the chat; a resume never rewrites it.
        for created, running, ok in (('0.166.0', '0.172.0', True), ('0.172.0', '0.174.0', False), ('0.172.0', None, False)):
            with self.subTest(created=created, running=running), ExitStack() as cleanup, \
                    patch.object(sleep_tabs.live, 'codex_goal', return_value=None):
                env = SleepTests()
                cleanup.callback(env.doCleanups)
                env.setUp()
                env.late_launch('codex', 99, version=running)
                env.transcript.write_text(json.dumps({'type': 'session_meta', 'payload': {'cli_version': created}}) + '\n')
                result = env.action('check', panes=[dict(pane='%1', thread=THREAD)])['results'][0]
                self.assertEqual(result['ok'], ok, result)
                if not ok:
                    self.assertIn(f'and Codex {running or "of an unknown version"} may launch', result['reasons'][0])

    def test_running_codex_version_forms(self):
        proc = Path('/proc')
        entry = {'agent': 'codex', 'owner_pid': 201}
        self.codex_binary(201, '0.172.0', form='releases')
        self.assertEqual(sleep_tabs._running_version(entry, proc), '0.172.0')
        self.codex_binary(201, '0.172.0')
        self.assertEqual(sleep_tabs._running_version(entry, proc), '0.172.0')
        for label, change in (
                ('updated since start', lambda: self.exes.update({201: self.exes[201] + ' (deleted)'})),
                ('another file at the path', lambda: self.patch(sleep_tabs, '_exe_is', return_value=False)),
                ('unknown layout', lambda: self.exes.update({201: '/usr/bin/codex'})),
                ('bad version', lambda: (Path(self.exes[201]).parents[3] / 'package.json').write_text('{"version": "next"}')),
                ('npm prerelease', lambda: (Path(self.exes[201]).parents[3] / 'package.json').write_text(
                    '{"version": "0.172.0-alpha.2.1-linux-x64"}')),
                ('releases prerelease', lambda: self.codex_binary(201, '0.172.0-alpha.5', form='releases')),
                ('npm other platform', lambda: (Path(self.exes[201]).parents[3] / 'package.json').write_text(
                    '{"version": "0.172.0-darwin-arm64"}')),
                ('oversized package file', lambda: (Path(self.exes[201]).parents[3] / 'package.json').write_text(' ' * 70000))):
            with self.subTest(label):
                self.codex_binary(201, '0.172.0')
                change()
                self.assertIsNone(sleep_tabs._running_version(entry, proc))

    def test_mcp_chain_members_start_within_the_window_of_their_head(self):
        ticks = os.sysconf('SC_CLK_TCK')
        for version, head_at, member_after_head, ok in (
                ('2.1.337', 99, 29, True), ('2.1.337', 99, 31, False),
                ('2.1.338', 2, 27, True), ('2.1.338', 2, 29, False)):  # unverified: the agent window still holds
            with self.subTest(version=version, head_at=head_at, member_after_head=member_after_head), ExitStack() as cleanup:
                env = SleepTests()
                cleanup.callback(env.doCleanups)
                env.setUp()
                heads = env.late_launch('claude', head_at, version=version)
                member = next(pid for pid, (parent, _) in env.procs.items() if parent == heads[0])
                env.starts[member] = str(int(env.starts[heads[0]]) + member_after_head * ticks)
                if ok:
                    self.assertEqual(env.action('check', panes=[dict(pane='%1', thread=THREAD)])['results'],
                                     [dict(pane='%1', ok=True, reasons=[])])
                else:
                    env.process_refusal(f'A process still runs in this tab ({env.name_of(member)}). Stop it first.')

    def test_an_mcp_head_older_than_the_agent_refuses(self):
        ticks = os.sysconf('SC_CLK_TCK')
        heads = self.late_launch('claude', 2, version='2.1.337')
        self.starts[heads[0]] = str(int(self.starts[101]) - ticks)
        self.process_refusal(f'A process still runs in this tab ({self.name_of(heads[0])}). Stop it first.')

    def test_late_mcp_chain_member_outside_the_agent_session_refuses(self):
        heads = self.late_launch('claude', 99, version='2.1.337')
        child = next(pid for pid, (parent, _) in self.procs.items() if parent == heads[0])
        self.sessions[child] = child
        self.process_refusal(f'A process still runs in this tab ({self.name_of(child)}). Stop it first.')

    def test_late_mcp_launch_on_an_unverified_version_names_the_version(self):
        for agent, version, text in (('claude', '2.1.338', 'Claude Code 2.1.338'), ('codex', '0.170.0', 'Codex 0.170.0'),
                                     ('codex', None, 'Codex of an unknown version')):
            with self.subTest(agent=agent, version=version), ExitStack() as cleanup, \
                    patch.object(sleep_tabs.live, 'codex_goal', return_value=None):
                env = SleepTests()
                cleanup.callback(env.doCleanups)
                env.setUp()
                env.late_launch(agent, 99, version=version)
                result = env.action('check', panes=[dict(pane='%1', thread=THREAD)])['results'][0]
                self.assertFalse(result['ok'])
                self.assertIn(f'({env.name_of(min(env.procs.keys() - {env.pid, env.pid + 1}))}) started more than 30 s',
                              result['reasons'][0])
                self.assertIn(f'and {text} may launch them differently', result['reasons'][0])
                # Inside the window the old rule still applies on any version.
                env.late_launch(agent, 2, version=version)
                self.assertEqual(env.action('check', panes=[dict(pane='%1', thread=THREAD)])['results'],
                                 [dict(pane='%1', ok=True, reasons=[])])

    def test_invalid_mcp_json_and_toml_refuse_before_respawn(self):
        for agent, file in (('claude', self.claude_file), ('codex', self.codex_file)):
            with self.subTest(agent=agent), patch.object(sleep_tabs.live, 'codex_goal', return_value=None):
                self.entry['agent'] = agent
                self.procs[101] = (100, agent)
                file.write_text('invalid = {')
                self.process_refusal(sleep_tabs.BLOCKERS['mcp_config'][1])

    def test_npm_shell_member_matches_only_the_quoted_script(self):
        self.load_process_fixture('claude_idle')
        for script in ('playwright-mcp', "'playwright-mcp' unexpected"):
            with self.subTest(script=script):
                self.argvs[103] = ['sh', '-c', script]
                self.process_refusal('A process still runs in this tab (sh). Stop it first.')
        self.pid = 200
        self.entry['agent'] = 'codex'
        self.procs.clear()
        self.load_process_fixture('codex_idle')
        self.argvs[204] = ['sh', '-c', 'shadcn', 'mcp']
        with patch.object(sleep_tabs.live, 'codex_goal', return_value=None):
            self.process_refusal('A process still runs in this tab (sh). Stop it first.')

    def test_codex_plugin_argv_requires_an_enabled_cache_entry_with_the_same_cwd(self):
        self.pid = 200
        self.entry['agent'] = 'codex'
        self.procs.clear()
        self.load_process_fixture('codex_idle')
        check = lambda: self.action('check', panes=[dict(pane='%1', thread=THREAD)])['results'][0]['ok']
        declaration = self.codex_plugin / '.mcp.json'
        source = declaration.read_text()
        process = 'A process still runs in this tab (node). Stop it first.'
        with patch.object(sleep_tabs.live, 'codex_goal', return_value=None):
            self.assertTrue(check())
            self.cwds[203] = str(self.cwd)
            self.process_refusal(process)
            self.cwds[203] = str(self.codex_plugin)
            declaration.write_text(source.replace(',"cwd":"."', ''))
            self.process_refusal(process)
            self.cwds[203] = str(self.cwd)
            self.assertTrue(check())
            sub = self.codex_plugin / 'server'
            sub.mkdir()
            declaration.write_text(source.replace('"cwd":"."', '"cwd":"server"'))
            self.process_refusal(process)
            self.cwds[203] = str(sub)
            self.assertTrue(check())
            original = self.codex_file.read_text()
            self.codex_file.write_text(original + '\n[plugins."creative-production@openai-curated-remote"]\nenabled = false\n')
            self.process_refusal(process)
            self.codex_file.write_text(original)
            declaration.write_text('invalid json')
            self.process_refusal(sleep_tabs.BLOCKERS['mcp_config'][1])
            outside = self.cwd / 'outside.json'
            outside.write_text(source)
            declaration.unlink()
            declaration.symlink_to(outside)
            self.process_refusal(sleep_tabs.BLOCKERS['mcp_config'][1])
            declaration.unlink()
            (self.codex_plugin / 'escape').symlink_to(self.cwd, target_is_directory=True)
            declaration.write_text(source.replace('"cwd":"."', '"cwd":"escape"'))
            self.process_refusal(sleep_tabs.BLOCKERS['mcp_config'][1])

    def test_mcp_launch_checks_the_executable_of_every_member(self):
        self.load_process_fixture('claude_idle')
        for pid, name in ((102, 'mcp@latest'), (103, 'sh'), (104, 'node')):
            with self.subTest(pid=pid):
                self.exes[pid] = shutil.which('sleep')
                self.process_refusal(f'A process still runs in this tab ({name}). Stop it first.')
                del self.exes[pid]
        self.procs[105] = (101, 'sleep')
        self.fds[105] = self.fds[102]
        self.starts[105] = str(int(self.starts[101]) + 2 * os.sysconf('SC_CLK_TCK'))
        self.argvs[105] = ['npx', '@playwright/mcp@latest']
        self.process_refusal('A process still runs in this tab (npx). Stop it first.')

    def test_codex_mcp_requires_the_declared_working_directory(self):
        self.pid = 200
        self.entry['agent'] = 'codex'
        self.procs.clear()
        self.load_process_fixture('codex_idle')
        worker = self.cwd / 'worker'
        worker.mkdir()
        self.argvs[203] = ['node', './worker.mjs']
        self.cwds[203] = str(self.cwd)
        self.codex_file.write_text(self.codex_file.read_text() + '''
[mcp_servers.worker]
command = "node"
args = ["./worker.mjs"]
cwd = "worker"
''')
        with patch.object(sleep_tabs.live, 'codex_goal', return_value=None):
            self.process_refusal('A process still runs in this tab (node). Stop it first.')
            self.cwds[203] = str(worker)
            self.assertTrue(self.action('check', panes=[dict(pane='%1', thread=THREAD)])['results'][0]['ok'])

    def test_claude_mcp_requires_the_agent_working_directory_for_every_chain_member(self):
        self.load_process_fixture('claude_idle')
        other = self.cwd / 'worker'
        other.mkdir()
        for pid, name in ((102, 'mcp@latest'), (103, 'sh'), (104, 'node')):
            with self.subTest(pid=pid):
                self.cwds[pid] = str(other)
                self.process_refusal(f'A process still runs in this tab ({name}). Stop it first.')
                del self.cwds[pid]
        self.assertTrue(self.action('check', panes=[dict(pane='%1', thread=THREAD)])['results'][0]['ok'])

    def test_process_refusal_uses_argv_basename_and_caps_its_length(self):
        self.procs[103] = (101, 'MainThread')
        program = 'n' * 60
        self.argvs[103] = [f'/opt/{program}']
        self.process_refusal(f'A process still runs in this tab ({program[:40]}). Stop it first.')
        self.argvs[103] = []
        self.process_refusal('A process still runs in this tab (MainThread). Stop it first.')

    def test_claude_project_mcp_approval_and_disable_rules(self):
        self.load_process_fixture('claude_idle')
        self.procs[105] = (101, 'sleep')
        self.fds[105] = self.fds[102]
        self.starts[105] = str(int(self.starts[101]) + 2 * os.sysconf('SC_CLK_TCK'))
        self.argvs[105] = ['sleep', '600']
        records = {'test': {'command': 'sleep', 'args': ['600']}}
        (self.cwd / '.mcp.json').write_text(json.dumps({'mcpServers': records}))
        process = 'A process still runs in this tab (sleep). Stop it first.'
        self.process_refusal(process)
        project = self.cwd / '.claude'
        project.mkdir()
        (project / 'settings.json').write_text('{"enableAllProjectMcpServers":true}')
        self.process_refusal(process)
        self.claude_file.write_text(json.dumps({'projects': {str(self.cwd): {'hasTrustDialogAccepted': True}}}))
        check = lambda: self.action('check', panes=[dict(pane='%1', thread=THREAD)])['results'][0]['ok']
        self.assertTrue(check())
        local = project / 'settings.local.json'
        local.write_text('{"enableAllProjectMcpServers":false}')
        self.process_refusal(process)
        local.write_text('{"enableAllProjectMcpServers":false,"enabledMcpjsonServers":["test"]}')
        self.assertTrue(check())
        self.claude_file.write_text(json.dumps({'projects': {str(self.cwd): {
            'hasTrustDialogAccepted': True, 'disabledMcpjsonServers': ['test']}}}))
        self.process_refusal(process)
        self.claude_file.write_text(json.dumps({'projects': {str(self.cwd): {
            'disabledMcpServers': ['test'], 'mcpServers': records}}}))
        self.process_refusal(process)

    def test_claude_mcp_sources_use_process_cwd_and_enabled_plugin(self):
        plugin = next((self.claude_config / 'plugins/cache').rglob('.mcp.json')).parent
        manifest = plugin / '.claude-plugin/plugin.json'
        manifest.parent.mkdir()
        manifest.write_text('{"mcpServers":{"manifest":{"command":"node","args":["${CLAUDE_PLUGIN_ROOT}/server.js"]}}}')
        self.claude_file.write_text(json.dumps({
            'mcpServers': {'global': {'command': 'user-server'}, 'local': {'command': 'superseded-server'}},
            'projects': {str(self.cwd): {'enabledMcpjsonServers': ['shared'],
                                         'mcpServers': {'local': {'command': 'local-server'}}},
                         '/wrong-cwd': {'mcpServers': {'wrong': {'command': 'wrong-server'}}}},
        }))
        (self.cwd / '.mcp.json').write_text('{"mcpServers":{"shared":{"type":"stdio","command":"project-server"}}}')
        self.entry['cwd'] = '/wrong-cwd'
        mcp = sleep_tabs._Mcp()
        expected = {('user-server',), ('local-server',), ('project-server',)}
        self.assertEqual({(launch.argv, launch.cwd) for launch in mcp.read(self.entry)},
                         {(argv, self.cwd) for argv in expected | {
                             ('npx', '@playwright/mcp@latest'), ('node', str(plugin / 'server.js'))}})
        (self.cwd / '.claude').mkdir()
        (self.cwd / '.claude/settings.local.json').write_text(
            '{"enabledPlugins":{"playwright@claude-plugins-official":false}}')
        self.assertEqual({(launch.argv, launch.cwd) for launch in mcp.read(self.entry)},
                         {(argv, self.cwd) for argv in expected})

    def test_direct_agent_child_needs_agent_connected_stdio(self):
        self.load_process_fixture('claude_idle')
        self.procs[105] = (101, 'sleep')
        for target in ('/dev/pts/1', '/dev/null'):
            with self.subTest(target=target):
                self.fds[105] = target, target
                self.process_refusal('A process still runs in this tab (sleep). Stop it first.')

    def test_late_or_branching_descendant_refuses_inherited_stdio(self):
        self.load_process_fixture('claude_idle')
        self.procs[105] = (104, 'sleep')
        self.fds[105] = self.fds[102]
        self.starts[105] = str(int(self.starts[102]) + 60 * os.sysconf('SC_CLK_TCK'))
        self.process_refusal('A process still runs in this tab (sleep). Stop it first.')
        del self.procs[105]
        self.procs[103] = (102, 'python3')
        self.argvs[103] = ['python3']
        self.procs[105] = (102, 'node')
        self.starts[105] = self.starts[103]
        self.process_refusal('A process still runs in this tab (python3). Stop it first.')

    def test_disconnected_socket_or_failed_probe_refuses(self):
        self.load_process_fixture('claude_idle')
        self.peers[401] = 409
        self.process_refusal('A process still runs in this tab (mcp@latest). Stop it first.')
        with patch.object(sleep_tabs.procinfo, 'unix_socket_peers', side_effect=OSError('diag unreadable')):
            self.process_refusal(PROCESS_BLIND)

    def test_measured_tool_commands_fail_the_process_rule_without_status(self):
        for agent, reason in (('claude', 'zsh'), ('codex', 'systemd-inhibit')):
            with self.subTest(agent=agent), patch.object(sleep_tabs.live, 'codex_goal', return_value=None):
                self.pid = 100 if agent == 'claude' else 200
                self.entry['agent'] = agent
                self.procs.clear()
                self.load_process_fixture(f'{agent}_idle')
                self.load_process_fixture(f'{agent}_tool')
                self.process_refusal(f'A process still runs in this tab ({reason}). Stop it first.')

    def test_detached_job_in_pane_scope_vetoes_sleep(self):
        self.load_process_fixture('claude_idle')
        self.load_process_fixture('claude_detached')
        self.process_refusal('A process still runs in this tab (python3). Stop it first.')

    def test_process_rule_covers_descendants_and_the_session_outside_the_scope(self):
        self.load_process_fixture('claude_idle')
        self.outside_scope.add(105)
        for parent, session, tty, targets in (
                (101, 600, 0, ('/dev/pts/1', '/dev/pts/1')),
                (1, self.sessions[100], self.ttys[100], ('/dev/null', '/dev/null')),
                (104, 600, 0, self.fds[102])):
            with self.subTest(parent=parent, session=session):
                self.procs[105] = (parent, 'sleep')
                self.sessions[105] = session
                self.ttys[105], self.fds[105] = tty, targets
                self.starts[105] = str(int(self.starts[102]) + 60 * os.sysconf('SC_CLK_TCK'))
                self.process_refusal('A process still runs in this tab (sleep). Stop it first.')

    def test_same_tty_number_in_another_session_is_not_a_pane_process(self):
        # Seen live: a container process showed pts/67 (same major and minor) with fds Tether cannot read.
        self.load_process_fixture('claude_idle')
        self.outside_scope.add(105)
        self.procs[105] = (1, 'npm exec @playw')
        self.sessions[105], self.ttys[105] = 600, self.ttys[100]

        def target(pid, fd, proc):
            if pid == 105:
                raise PermissionError(fd)
            return self.fd_target(pid, fd, proc)

        with patch.object(sleep_tabs.procinfo, 'fd_target', side_effect=target):
            self.assertTrue(self.action('check', panes=[dict(pane='%1', thread=THREAD)])['results'][0]['ok'])

    def test_closed_agent_fd_is_skipped_and_closed_helper_stdio_refuses_by_name(self):
        self.load_process_fixture('claude_idle')
        self.held[101].append('pipe:[999]')

        def target(pid, fd, proc):
            if (pid, fd) in missing:
                raise FileNotFoundError(fd)
            return self.fd_target(pid, fd, proc)

        missing = {(101, 5)}
        with patch.object(sleep_tabs.procinfo, 'fd_target', side_effect=target):
            self.assertTrue(self.action('check', panes=[dict(pane='%1', thread=THREAD)])['results'][0]['ok'])
            for fd in (0, 1):
                with self.subTest(fd=fd):
                    missing = {(101, 5), (104, fd)}
                    self.process_refusal('A process still runs in this tab (node). Stop it first.')

    def test_processes_outside_agent_lineage_or_session_veto_sleep(self):
        for parent, session in ((100, 100), (101, 102)):
            with self.subTest(parent=parent, session=session):
                self.procs[102] = (parent, 'sleep')
                self.sessions[102] = session
                self.process_refusal('A process still runs in this tab (sleep). Stop it first.')

    def test_other_pane_root_in_scope_vetoes_sleep(self):
        # This PID would otherwise pass the lineage and session checks.
        self.procs[102] = (101, 'zsh')
        with patch.object(self, 'discover', return_value=self.discover() + [dict(id='%2', pane_pid=102)]):
            self.process_refusal(PROCESS_BLIND)

    def test_unavailable_scope_vetoes_sleep(self):
        for error in (PermissionError, FileNotFoundError):
            with self.subTest(error=error), patch.object(sleep_tabs.procinfo, 'read_text', side_effect=[
                    f'0::{PANE_SCOPE}\n', error(), f'0::{PANE_SCOPE}\n', error()]):
                self.process_refusal(PROCESS_BLIND)
        for cgroup in ('2:memory:/a.scope\n', '0::/user.slice\n'):
            with self.subTest(cgroup=cgroup), patch.object(sleep_tabs.procinfo, 'read_text', return_value=cgroup):
                self.process_refusal(PROCESS_BLIND)
        with patch.object(sleep_tabs.procinfo, 'DARWIN', True):
            self.process_refusal(PROCESS_BLIND)

    def test_vanished_process_is_skipped_but_unreadable_process_vetoes_sleep(self):
        self.procs[102] = (100, 'sleep')

        def read_stat(pid, _proc):
            if pid == 102:
                raise error(pid)
            return self.stat_fields(pid)

        error = FileNotFoundError
        with patch.object(sleep_tabs.procinfo, 'stat_fields', side_effect=read_stat):
            result = self.action('check', panes=[dict(pane='%1', thread=THREAD)])
            self.assertEqual(result['results'], [dict(pane='%1', ok=True, reasons=[])])
            error = PermissionError
            self.process_refusal(PROCESS_BLIND)

    def test_bulk_check_retains_chat_alongside_shell_and_invalid_items(self):
        entries = [self.entry, dict(id='%2', agent='shell', thread=None)]
        with patch.object(self, 'discover', return_value=entries):
            result = self.action('check', panes=[dict(pane='%1', thread=THREAD),
                                                 dict(pane='%2', thread=None), dict(pane='%3'),
                                                 dict(pane='bad'), None, dict(pane='%1', thread=None)])
        self.assertEqual(result, {'results': [
            dict(pane='%1', ok=True, reasons=[]),
            dict(pane='%2', ok=False, reasons=[sleep_tabs.ONLY_AGENTS]),
            dict(pane='%3', ok=False, reasons=[sleep_tabs.CLOSED]),
            dict(pane='bad', ok=False, reasons=[sleep_tabs.CLOSED]),
            dict(pane=None, ok=False, reasons=[sleep_tabs.CLOSED]),
            dict(pane='%1', ok=False, reasons=[sleep_tabs.ONLY_AGENTS]),
        ]})
        for panes in ({}, [None] * 201):
            with self.assertRaises(ValueError):
                self.action('check', panes=panes)

    def test_review_worker_reviewer_cap_and_parent_stage(self):
        path = sleep_tabs.review_links.FILE
        for record in ({'worker': '%1', 'reviewer': '%2'}, {'worker': '%2', 'reviewer': '%1'},
                       {'worker': '%1', 'cap': True, 'escalate': {}},
                       {'worker': '%2', 'cap': True, 'parent_stage': {'pane': '%1', 'thread': THREAD}}):
            with self.subTest(record=record):
                path.write_text(json.dumps([record]))
                self.reason('review decision')
        path.write_text('invalid')
        self.reason('could not check the review')

    def test_helper_child_coordinator_and_continuation_vetoes(self):
        for row, reason in ((helper_tabs.PaneOptions(None, raw='raw'), 'helper or has a task role'),
                            (helper_tabs.PaneOptions(None, role='reviewer'), 'helper or has a task role'),
                            (helper_tabs.PaneOptions(None, role='coordinator-off'), 'coordinator')):
            with self.subTest(row=row), patch.object(helper_tabs, 'read_panes', return_value={'%1': row}):
                self.reason(reason)
        with patch.object(helper_tabs, 'read_panes', return_value={
            '%1': helper_tabs.PaneOptions(None),
            '%2': helper_tabs.PaneOptions({'owner_pane': '%1', 'owner_thread': THREAD}),
        }):
            self.reason('owns helper or task')
        store = sleep_tabs.continuations.ROOT
        store.mkdir()
        for filename, record in (('pane-2.json', {'source': 'claude', 'source_thread': THREAD}),
                                 ('pane-2.json', {'source': 'claude', 'brief': f'Previous transcript: {self.transcript}\n'}),
                                 ('pane-1.json', {'pane_pid': 100, 'pane_start': '100', 'thread': THREAD})):
            with self.subTest(record=record):
                link = store / filename
                link.write_text(json.dumps(record))
                self.reason('part of a continuation')
                link.unlink()

    def test_sleep_records_first_escapes_cwd_and_verifies_process_exit(self):
        def before(argv):
            if argv[1] != 'respawn-pane':
                return
            saved = auto_resume.saved_tab('%1')
            self.assertEqual(saved['sleep'], {'slept_at': 12345, 'freed_mb': 644})
            self.assertEqual(saved['order'], [2, 0])
            self.assertEqual(saved['options']['@chat_icon'], 'moon')
            self.assertEqual(saved['options'][sleep_state.OPTION], self.marker)
        self.tmux.before = before
        self.assertEqual(self.action('sleep'), {'pane': '%1', 'slept': True, 'freed_mb': 644})
        self.assertEqual(self.commands('respawn-pane'), [
            ['-k', '-t', '%1', '-c', str(self.cwd).replace('#', '#{a:35}'), sys.executable,
             sleep_state.PLACEHOLDER]])
        self.assertEqual(json.loads(self.marker), dict(v=1, agent='claude', thread=THREAD, cwd=str(self.cwd),
                                                       profile=None, slept_at=12345, freed_mb=644))
        self.assertEqual(list(self.procs), [200])
        self.assertEqual(self.tmux.panes['%1']['pane_input_off'], '0')
        self.audits.assert_called_once_with('tab.sleep', 'Slept tab A tab (freed 644 MB)',
                                            pane='%1', agent='claude', thread=THREAD)
        self.invalidate.assert_called_once_with('%1')

    def test_sleep_refuses_an_unsupported_login_shell(self):
        with patch.object(sleep_tabs.restart_tab, 'default_shell', return_value='/bin/csh'):
            with self.assertRaisesRegex(sleep_tabs.Refused, '/bin/csh'):
                self.action('sleep')
        self.assertEqual(self.commands('respawn-pane'), [])
        self.assertEqual(self.marker, '')
        self.assertIsNone(auto_resume.saved_tab('%1'))

    def test_sleep_warns_about_leftovers_without_signalling(self):
        self.leftover = True
        reply = self.action('sleep')
        self.assertEqual(reply['freed_mb'], 4)
        self.assertIn('101', reply['warning'])
        self.assertIn(101, self.procs)
        self.assertEqual(json.loads(self.marker)['freed_mb'], 4)
        self.assertEqual(auto_resume.saved_tab('%1')['sleep']['freed_mb'], 4)
        self.assertGreaterEqual(self.clock, 2)

    def test_sleep_does_not_publish_a_marker_on_a_replaced_pane(self):
        def run(argv, **kwargs):
            result = self.run_tmux(argv, **kwargs)
            if argv[1] == 'display-message' and argv[-1] == PANE_STATE and self.lock.locked():
                self.tmux.panes['%1']['pane_pid'] = '900'
            return result

        self.run.side_effect = run
        with self.assertRaisesRegex(sleep_tabs.Refused, 'another chat'):
            self.action('sleep')
        self.assertEqual(self.commands('respawn-pane'), [])
        self.assertEqual(self.marker, '')
        self.assertIsNone(auto_resume.saved_tab('%1'))

    def test_sleep_does_not_overwrite_a_changed_marker_with_memory_stats(self):
        self.leftover = True
        other = sleep_state.marker('claude', OTHER, None, str(self.cwd), {'slept_at': 42, 'freed_mb': 0})

        def run(argv, **kwargs):
            result = self.run_tmux(argv, **kwargs)
            if argv[1] == 'display-message' and argv[-1] == PANE_STATE and self.mode == 'placeholder':
                self.tmux.panes['%1'][sleep_state.OPTION] = self.marker = other
            return result

        self.run.side_effect = run
        with self.assertRaisesRegex(sleep_tabs.Refused, 'another chat'):
            self.action('sleep')
        self.assertEqual(self.marker, other)
        self.assertEqual(auto_resume.saved_tab('%1')['sleep']['freed_mb'], 644)

    def test_sleep_retries_a_dead_placeholder_then_restores_remain_on_exit(self):
        self.tmux.panes['%1']['remain-on-exit'] = 'off'
        self.placeholder_exits = 1
        self.assertTrue(self.action('sleep')['slept'])
        self.assertEqual(len(self.commands('respawn-pane')), 2)
        self.assertEqual(self.tmux.panes['%1']['remain-on-exit'], 'off')

    def test_sleep_keeps_dead_pane_when_both_placeholders_exit(self):
        self.placeholder_exits = 2
        with self.assertRaisesRegex(sleep_tabs.Refused, 'could not confirm the sleeping pane'):
            self.action('sleep')
        self.assertEqual(len(self.commands('respawn-pane')), 2)
        self.assertEqual(self.tmux.panes['%1']['remain-on-exit'], 'on')
        self.assertEqual(self.tmux.panes['%1']['pane_dead'], '1')
        self.assertEqual(json.loads(self.marker)['thread'], THREAD)

    def discover_tmux_shell(self, run=None, *, pane_id=None, **_sessions_kwargs):
        def listing(command, **kwargs):
            if command[1] == 'list-panes' and '@tether_sleep:' in command[-1]:
                values = self.tmux.panes['%1']
                text = (f'%1\t$1\twork\t2.0\t{values["pane_pid"]}\t{self.cwd}\t0\tA tab\tmoon\t\t\t\t\t'
                        f'{values["pane_dead"]}\t@tether_sleep:\t{int(bool(self.marker))}\t0\n')
                return subprocess.CompletedProcess(command, 0, text, '')
            return (run or self.run)(command, **kwargs)

        with patch.object(agents, 'sleeping_transcript', return_value=str(self.transcript)), \
                (nullcontext() if pane_id else patch.object(agents, 'claude_registries', return_value=[])):
            return agents.discover({}, listing, repair_zoom=False, pane_id=pane_id)

    def test_discovered_dead_sleeper_can_wake(self):
        self.placeholder_exits = 2
        with self.assertRaises(sleep_tabs.Refused):
            self.action('sleep')
        dead, = self.discover_tmux_shell()
        self.assertEqual((dead['agent'], dead['thread'], dead['dead'], dead['sleeping']['thread']),
                         ('shell', None, True, THREAD))
        discover = self.discover
        with patch.object(self, 'discover', side_effect=lambda run: self.discover_tmux_shell(run)
                          if self.tmux.panes['%1']['pane_dead'] == '1' else discover(run)):
            self.assertEqual(self.action('wake')['state'], 'awake')
        self.assertFalse(self.marker)

    def test_discovered_dead_sleeper_can_close(self):
        self.placeholder_exits = 2
        with self.assertRaises(sleep_tabs.Refused):
            self.action('sleep')
        with patch.object(server, 'sessions', side_effect=self.discover_tmux_shell), \
                patch.object(server.subprocess, 'run', self.run), \
                patch.object(undo, 'capture_safe', return_value=None):
            self.assertEqual(SleepReadTests.request(self, '/mobile/api/session', dict(pane='%1', thread=THREAD),
                                                   method='DELETE'), (200, {'closed': '%1'}))
        self.assertEqual(self.commands('kill-pane'), [['-t', '%1']])
        self.assertNotIn('%1', self.tmux.panes)

    def test_slow_placeholder_retry_and_leftovers_release_the_lock(self):
        self.placeholder_exits = 1
        self.leftover = True
        started = []
        is_placeholder = sleep_state.is_placeholder

        def run(command, **kwargs):
            result = self.run_tmux(command, **kwargs)
            if command[1] == 'respawn-pane' or command[1] == 'if-shell' and command[-1].startswith('respawn-pane'):
                started.append(self.clock)
            if command[-1] == PANE_STATE and started and self.clock - started[-1] < 2.7:
                result.stdout = result.stdout.replace(f'{self.pid}\t1\t', f'{self.pid}\t0\t', 1)
            return result

        advance = self.advance
        def wait(seconds):
            self.assertFalse(self.lock.locked())
            self.assertEqual(pane_transition.reason('%1'), 'This tab is going to sleep.')
            pane_transition.check('%2')
            advance(seconds)

        self.run.side_effect = run
        with patch.object(self, 'advance', side_effect=wait), \
                patch.object(sleep_state, 'is_placeholder',
                             side_effect=lambda pid: self.clock - started[-1] >= 2.7 and is_placeholder(pid)):
            reply = self.action('sleep')
        self.assertEqual(len(started), 2)
        self.assertGreater(self.clock, 7)
        self.assertLess(self.clock, 10)
        self.assertIn('101', reply['warning'])
        self.assertIsNone(pane_transition.reason('%1'))

    def test_ten_slow_tab_checks_finish_in_two_waves(self):
        items = [dict(pane=f'%{index}', thread=THREAD) for index in range(1, 11)]
        entries = [dict(self.entry, id=item['pane']) for item in items]
        first = threading.Barrier(8, action=lambda: self.advance(3), timeout=2)
        second = threading.Barrier(2, action=lambda: self.advance(3), timeout=2)

        def eligibility(entry, *_args, **_kwargs):
            self.assertFalse(self.lock.locked())
            (first if int(entry['id'][1:]) <= 8 else second).wait()
            return []

        with patch.object(self, 'discover', return_value=entries), \
                patch.object(sleep_tabs, 'eligibility', side_effect=eligibility):
            result = self.action('check', panes=items)
        self.assertTrue(all(row['ok'] for row in result['results']), result)
        self.assertEqual(self.clock, 6)

    def test_check_returns_a_timeout_for_an_unfinished_pane(self):
        release, entered = threading.Event(), threading.Event()
        entries = [self.entry, dict(self.entry, id='%2')]

        def eligibility(entry, *_args, **_kwargs):
            if entry['id'] == '%1':
                entered.set()
                self.assertTrue(release.wait(2))
            return []

        try:
            with patch.object(self, 'discover', return_value=entries), \
                    patch.object(sleep_tabs, 'CHECK_TIMEOUT', .1), \
                    patch.object(sleep_tabs, 'eligibility', side_effect=eligibility):
                result = self.action('check', panes=[dict(pane='%1', thread=THREAD), dict(pane='%2', thread=THREAD)])
                self.assertTrue(entered.is_set())
                with self.assertRaisesRegex(sleep_tabs.Refused, 'A check is still running'):
                    self.action('check', panes=[dict(pane='%2', thread=THREAD)])
            self.assertEqual(result['results'][0]['reasons'], [sleep_tabs.CHECK_TIMED_OUT])
            self.assertTrue(result['results'][1]['ok'])
        finally:
            release.set()
            for job in sleep_tabs._check_jobs:
                job.result(timeout=2)
        self.assertTrue(self.action('check', panes=[dict(pane='%1', thread=THREAD)])['results'][0]['ok'])

    def test_overlapping_check_refuses_before_the_first_request_returns(self):
        def overlap(_run):
            self.assertFalse(self.lock.locked())
            with self.assertRaisesRegex(sleep_tabs.Refused, 'A check is still running'):
                self.action('check', panes=[dict(pane='%1', thread=THREAD)])
            self.advance(3)
            return [self.entry]

        with patch.object(self, 'discover', side_effect=overlap):
            self.assertTrue(self.action('check', panes=[dict(pane='%1', thread=THREAD)])['results'][0]['ok'])

    def test_slow_transcript_read_never_holds_the_send_lock(self):
        self.entry['agent'] = 'codex'
        self.entry['thread_cwd'] = os.path.expanduser('~/project')
        self.procs[101] = (100, 'codex')
        frame = (FIXTURES / 'codex_0.170.0_restart' / 'idle.ansi').read_text()
        self.tmux.screen = frame
        self.final_probe.side_effect = STATUS_AND_DRAFT

        def slow_transcript(_path):
            self.assertTrue(self.lock.acquire(blocking=False))
            self.lock.release()
            self.advance(20)
            return False

        with patch.object(sleep_tabs, 'SLEEP_TIMEOUT', 30), \
                patch.object(sleep_tabs.live, 'codex_goal', return_value=None), \
                patch.object(terminal_input.claude_hooks, 'codex_live', return_value=None), \
                patch.object(terminal_input, 'capture', return_value=frame), \
                patch.object(terminal_input, 'live_status', wraps=LIVE_STATUS), \
                patch.object(terminal_input, 'transcript_busy', side_effect=slow_transcript) as read:
            self.assertTrue(self.action('sleep')['slept'])
        read.assert_called_once_with(str(self.transcript))
        self.assertEqual(self.clock, 20)

    def test_sleep_failure_restores_awake_snapshot_and_clears_marker(self):
        self.tick()
        old = auto_resume.saved_tab('%1')
        self.failed_respawn = True
        with self.assertRaises(sleep_tabs.Refused):
            self.action('sleep')
        self.assertEqual(auto_resume.saved_tab('%1'), old)
        self.assertEqual(self.marker, '')
        self.assertEqual(self.mode, 'agent')
        self.assertEqual(self.tmux.panes['%1']['pane_input_off'], '0')
        self.audits.assert_not_called()

    def test_final_prompt_recheck_refuses_before_respawn(self):
        def final(*_args, **_kwargs):
            self.assertTrue(self.lock.locked())
            raise terminal_input.DraftError('The input changed.')

        self.final_probe.side_effect = final
        with self.assertRaisesRegex(sleep_tabs.Refused, 'unsent text'):
            self.action('sleep')
        self.assertEqual(self.commands('respawn-pane'), [])
        self.assertEqual(self.marker, '')
        self.assertIsNone(auto_resume.saved_tab('%1'))

    def test_final_check_covers_the_marker_write(self):
        def write_then_grant(argv):
            if argv[1] == 'set-option' and argv[-2] == sleep_state.OPTION:
                self.grant.return_value = True

        self.tmux.before = write_then_grant
        with self.assertRaisesRegex(sleep_tabs.Refused, 'signed browser access'):
            self.action('sleep')
        self.assertEqual(self.commands('respawn-pane'), [])
        self.assertEqual(self.marker, '')

    def test_terminal_draft_typed_during_each_final_check_refuses_sleep(self):
        for agent in ('claude', 'codex'):
            for check in ('draft', 'review', 'grant', 'binding', 'files', 'process'):
                with self.subTest(agent=agent, check=check), ExitStack() as cleanup:
                    env = SleepTests()
                    cleanup.callback(env.doCleanups)
                    env.setUp()
                    env.entry['agent'] = agent
                    env.procs[101] = (100, agent)
                    draft = []
                    reads = []
                    env.final_probe.side_effect = lambda *_, **_kwargs: (env.status, list(draft))
                    reads_by_check = {
                        'draft': (env, 'web_draft'),
                        'review': (sleep_tabs.review_links, 'blocks_sleep'),
                        'grant': (env, 'grant'),
                        'binding': (sleep_tabs, '_bounded_binding'),
                        'files': (sleep_tabs.Files, 'unchanged'),
                        'process': (sleep_tabs, '_background_process'),
                    }
                    module, name = reads_by_check[check]
                    original = getattr(module, name)

                    def type_draft(*args, **kwargs):
                        result = original(*args, **kwargs)
                        if env.marker and env.lock.locked() and not reads:
                            reads.append(check)
                            draft.append('native draft')
                        return result

                    with patch.object(module, name, type_draft), \
                            patch.object(sleep_tabs.live, 'codex_goal', return_value=None):
                        with self.assertRaisesRegex(sleep_tabs.Refused, 'unsent text'):
                            env.action('sleep')
                    self.assertEqual(reads, [check])
                    self.assertEqual(env.commands('respawn-pane'), [])

    def test_sleep_refuses_draft_that_appears_after_final_capture(self):
        border = '─' * 60
        frame = f'✻ Cooked for 2s · done 7:31 PM\n\n{border}\n❯\n{border}\n'
        self.tmux.screen = frame
        self.final_probe.side_effect = STATUS_AND_DRAFT
        captures = []

        def run(argv, **kwargs):
            result = facts_run(argv, **kwargs)
            if self.lock.locked() and 'capture-pane' in argv:
                captures.append(argv)
                if len(captures) == 1:
                    self.tmux.screen = frame.replace('❯\n', '❯ New draft\n')
            return result

        with self.idle_screen_facts(str(self.cwd), 'tether'):
            facts_run = self.run
            with patch.object(self, 'run', new=run), self.assertRaisesRegex(sleep_tabs.Refused, 'another chat'):
                self.action('sleep')
        self.assertEqual(len(captures), 2)
        self.assertIn('New draft', self.tmux.screen)
        self.assertEqual(self.commands('respawn-pane'), [])
        self.assertEqual(self.marker, '')
        self.assertIsNone(auto_resume.saved_tab('%1'))

    def test_sleep_refuses_text_only_change_after_second_capture(self):
        border = '─' * 60
        frame = f'✻ Cooked for 2s · done 7:31 PM\n\n{border}\n❯\n{border}\n'
        draft = frame.replace('❯\n', '❯ New draft\n')
        self.tmux.screen = frame
        self.final_probe.side_effect = STATUS_AND_DRAFT
        captures = 0

        def run(argv, **kwargs):
            nonlocal captures
            result = facts_run(argv, **kwargs)
            if self.lock.locked() and argv[1] == 'display-message' and 'capture-pane' in argv:
                captures += 1
                if captures == 2:
                    # Model previously delivered input that has just drawn.
                    self.tmux.screen = draft
            return result

        with self.idle_screen_facts(str(self.cwd), 'tether'):
            facts_run = self.run
            with patch.object(self, 'run', new=run), self.assertRaisesRegex(sleep_tabs.Refused, 'another chat'):
                self.action('sleep')
        self.assertEqual(captures, 3)
        self.assertEqual(self.commands('respawn-pane'), [])
        self.assertEqual(self.tmux.screen, draft)
        self.assertEqual(self.tmux.panes['%1']['pane_input_off'], '0')

    def test_sleep_timeout_restores_input_without_respawning(self):
        def timeout(argv, **kwargs):
            if argv[1] == 'display-message' and 'capture-pane' in argv:
                self.assertEqual(self.tmux.panes['%1']['pane_input_off'], '1')
                self.clock = sleep_tabs.SLEEP_TIMEOUT
                raise subprocess.TimeoutExpired(argv, kwargs['timeout'])
            return self.run_tmux(argv, **kwargs)

        self.run.side_effect = timeout
        with self.assertRaises(sleep_tabs.Refused):
            self.action('sleep')
        self.assertEqual(self.commands('respawn-pane'), [])
        self.assertEqual(self.tmux.panes['%1']['pane_input_off'], '0')
        self.assertFalse(self.marker)

    def test_sleep_refuses_when_only_the_cursor_moves_before_respawn(self):
        pane = self.tmux.panes['%1']
        screen = self.tmux.screen
        attempted = []

        def run(argv, **kwargs):
            if argv[1] == 'if-shell' and argv[-1].startswith('respawn-pane') and not attempted:
                attempted.append(argv)
                pane['cursor_y'] = '2'
            return self.run_tmux(argv, **kwargs)

        self.run.side_effect = run
        with self.assertRaisesRegex(sleep_tabs.Refused, 'another chat'):
            self.action('sleep')
        self.assertEqual(len(attempted), 1)
        self.assertEqual(self.tmux.screen, screen)
        self.assertEqual(self.commands('respawn-pane'), [])
        self.assertEqual(self.marker, '')
        self.assertIsNone(auto_resume.saved_tab('%1'))

    def test_every_blocker_refuses_sleep_after_preflight(self):
        def cases(env):
            pane = env.tmux.panes['%1']
            hooks = env.root / 'hooks'
            hooks.mkdir()
            hook = hooks / (THREAD + '.json')
            options = helper_tabs.read_panes.return_value

            def write(path, value):
                path.write_text(json.dumps(value))

            def page_sync():
                with patch.object(server.prefs_sync, 'load', wraps=PREFS_LOAD):
                    server.prefs_sync.save({'drafts': {'%1': {'text': 'the page edit', 'at': time.time()}}})
                env.web_draft.side_effect = lambda pane: PREFS_LOAD(bounded=True)['prefs']['drafts'][pane]['text']

            return {
                'closed': lambda: env.tmux.panes.pop('%1'),
                'asleep': lambda: pane.update({sleep_state.OPTION: 'another sleeper'}),
                'agent': lambda: env.procs.update({101: (100, 'agy')}),
                'identity': lambda: write(env.registry, {'pid': 101, 'sessionId': OTHER}),
                'dead': lambda: pane.update(pane_dead='1'),
                'friday_draft': lambda: options.update({'%1': helper_tabs.PaneOptions(None, role='friday-draft')}),
                'friday_ask': lambda: options.update({'%1': helper_tabs.PaneOptions(None, role='friday-ask')}),
                'keep_awake': lambda: pane.update({sleep_state.KEEP_AWAKE: '1'}),
                'busy': lambda: env.status.update(state='Working'),
                'permission': lambda: env.status.update(approval={'kind': 'tool'}),
                'prompt': lambda: env.status.update(attention={'kind': 'menu'}),
                'tasks': lambda: env.status.update(tasks={'shell': 1}),
                'crons': lambda: write(hook, {'session_id': THREAD, 'session_crons': [{'id': 'job'}]}),
                'web_draft': lambda: setattr(env.web_draft, 'return_value', 'unsent'),
                'page_draft': page_sync,
                'ask': lambda: setattr(sleep_tabs.attention.STORE.ask, 'return_value', {'kind': 'reply'}),
                'history': env.transcript.unlink,
                'subagents': lambda: write(env.transcript, {'type': 'agent', 'state': 'running'}),
                'background': lambda: write(env.transcript, {'type': 'task-started'}),
                # Claude writes the transcript when it moves a call to the background; the final check sees that.
                'mcp_call': lambda: (write(env.transcript, MCP_BACKGROUND_RESULT), sleep_tabs.live.mcp_calls.return_value.append(
                    {'id': 'kres31tzs', 'title': 'mcp__srv__slow', 'started': None, 'state': 'running'})),
                'goal': lambda: write(env.transcript, {'type': 'goal', 'status': 'active'}),
                'review': lambda: write(sleep_tabs.review_links.FILE, [{'worker': '%2', 'reviewer': '%1'}]),
                'coordinator': lambda: options.update({'%1': helper_tabs.PaneOptions(None, role='coordinator')}),
                'helper': lambda: options.update({'%1': helper_tabs.PaneOptions(None, role='reviewer')}),
                'owns_helper': lambda: options.update({'%2': helper_tabs.PaneOptions({'owner_pane': '%1'})}),
                'continuation': lambda: write(sleep_tabs.continuations.ROOT / 'pane-2.json',
                                              {'source': 'claude', 'source_thread': THREAD}),
                'browser_grant': lambda: setattr(env.grant, 'return_value', True),
                'self_close': lambda: setattr(sleep_tabs.self_close.pending, 'return_value', True),
                'process': lambda: (env.procs.update({102: (101, 'sleep')}), env.rss.update({102: MIB})),
                'mcp_config': lambda: env.claude_file.write_text('invalid json'),
                'input': lambda: setattr(env.prompt, 'side_effect', terminal_input.DraftError('draft')),
            }

        for phase, module, name, before in (
            ('after preflight', sleep_tabs, 'eligibility', False),
            ('during snapshot', auto_resume, 'save_sleep', False),
            ('before final check', sleep_tabs, '_final_sleep_check', True),
        ):
            for key in sleep_tabs.BLOCKERS:
                with self.subTest(blocker=key, phase=phase), ExitStack() as cleanup:
                    env = SleepTests()
                    cleanup.callback(env.doCleanups)
                    env.setUp()
                    sleep_tabs.continuations.ROOT.mkdir()
                    mutations = cases(env)
                    self.assertEqual(mutations.keys(), sleep_tabs.BLOCKERS.keys())
                    mutate = Mock(side_effect=mutations[key])
                    original = getattr(module, name)

                    def inject(*args, **kwargs):
                        if before:
                            mutate()
                        result = original(*args, **kwargs)
                        if not before:
                            mutate()
                        return result

                    with patch.object(module, name, side_effect=inject):
                        with self.assertRaises(sleep_tabs.Refused):
                            env.action('sleep')
                    mutate.assert_called_once()
                    self.assertEqual(env.commands('respawn-pane'), [])

    def test_both_agent_bindings_are_rechecked_after_the_final_file_check(self):
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent), ExitStack() as cleanup:
                env = SleepTests()
                cleanup.callback(env.doCleanups)
                env.setUp()
                env.entry['agent'] = agent
                env.procs[101] = (100, agent)

                unchanged = sleep_tabs._Mcp.unchanged

                def change_binding(*args):
                    self.assertTrue(env.lock.locked())
                    result = unchanged(*args)
                    if agent == 'claude':
                        env.registry.write_text(json.dumps(dict(pid=101, sessionId=OTHER)))
                    else:
                        env.rollout = env.rollout.replace(THREAD, OTHER)
                    return result

                with patch.object(sleep_tabs.live, 'codex_goal', return_value=None), \
                        patch.object(sleep_tabs._Mcp, 'unchanged', change_binding):
                    with self.assertRaisesRegex(sleep_tabs.Refused, 'another chat'):
                        env.action('sleep')
                self.assertEqual(env.commands('respawn-pane'), [])

    def test_sleep_rechecks_binding_after_final_screen_reads(self):
        for agent, read, change in (('claude', 'git', 'registry'), ('codex', 'width', 'rollout'),
                                    ('codex', 'cwd', 'rollout'), ('claude', 'capture', 'registry'),
                                    ('claude', 'capture', 'transcript'), ('claude', 'capture', 'registry_stamp')):
            with self.subTest(agent=agent, read=read, change=change), ExitStack() as cleanup:
                env = SleepTests()
                cleanup.callback(env.doCleanups)
                env.setUp()
                env.entry.update(agent=agent, agent_version='test', thread_cwd=os.path.expanduser('~/project'))
                env.procs[101] = (100, agent)
                if agent == 'claude':
                    border = '─' * 60
                    frame = f'✻ Cooked for 2s · done 7:31 PM\n\n{border}\n❯\n{border}'
                else:
                    frame = (FIXTURES / 'codex_0.170.0_restart/idle_narrow.ansi').read_text()
                reads = []

                def observe(source):
                    reads.append(source)
                    if source != read:
                        return
                    self.assertTrue(env.lock.locked())
                    if change == 'registry':
                        env.registry.write_text(json.dumps(dict(pid=101, sessionId=OTHER, status='idle')))
                    elif change == 'rollout':
                        env.rollout = env.rollout.replace(THREAD, OTHER)
                    elif change == 'transcript':
                        env.transcript.write_text('{}\n{}\n')
                    else:
                        env.registry.write_text(env.registry.read_text() + '\n')

                def screen_cwd(*_args):
                    observe('cwd')
                    return str(env.cwd)

                def run(argv, **kwargs):
                    if argv[0] == 'git':
                        observe('git')
                        return subprocess.CompletedProcess(argv, 0, f'{env.cwd}\nmain\n', '')
                    if argv[-1] == '#{pane_width}':
                        observe('width')
                        return subprocess.CompletedProcess(argv, 0, '60\n', '')
                    if 'capture-pane' in argv:
                        observe('capture')
                    return env.run_tmux(argv, **kwargs)

                def final_probe(entry, run, **kwargs):
                    with patch.object(terminal_input.procinfo, 'cwd', side_effect=screen_cwd):
                        return STATUS_AND_DRAFT(entry, run, **kwargs)

                env.tmux.screen = frame
                env.run.side_effect = run
                env.final_probe.side_effect = final_probe
                with patch.object(sleep_tabs.live, 'codex_goal', return_value=None):
                    with self.assertRaises(sleep_tabs.Refused):
                        env.action('sleep')
                self.assertEqual(reads, ['cwd', 'git' if agent == 'claude' else 'width', 'capture'])
                self.assertEqual(env.commands('respawn-pane'), [])
                self.assertEqual(env.marker, '')

    def test_codex_without_a_unique_open_rollout_refuses(self):
        self.entry['agent'] = 'codex'
        self.procs[101] = (100, 'codex')
        self.rollout = ''
        with patch.object(sleep_tabs.live, 'codex_goal', return_value=None):
            with self.assertRaisesRegex(sleep_tabs.Refused, 'another chat'):
                self.action('sleep')
            self.rollout = str(self.transcript)
            self.held[101] = [self.rollout.replace(THREAD, OTHER)]
            with self.assertRaisesRegex(sleep_tabs.Refused, 'another chat'):
                self.action('sleep')
        self.assertEqual(self.commands('respawn-pane'), [])

    def test_a_late_codex_goal_write_invalidates_preflight_without_sqlite_under_send_lock(self):
        self.entry['agent'] = 'codex'
        self.procs[101] = (100, 'codex')
        home = self.root / 'codex'
        home.mkdir()
        database = home / 'goals_1.sqlite'
        connect = sqlite3.connect
        with connect(database) as db:
            db.execute('''CREATE TABLE thread_goals (
                thread_id TEXT, objective TEXT, status TEXT, token_budget INTEGER,
                tokens_used INTEGER, time_used_seconds INTEGER, created_at_ms INTEGER, updated_at_ms INTEGER
            )''')
        keep = sleep_tabs._retain_on_exit

        def add_goal(*args):
            with connect(database) as db:
                db.execute('INSERT INTO thread_goals VALUES (?, ?, ?, 100, 0, 0, 0, 0)',
                           (THREAD, 'Keep working', 'active'))
            return keep(*args)

        def unlocked_connect(*args, **kwargs):
            self.assertFalse(self.lock.locked())
            return connect(*args, **kwargs)

        with patch.object(paths, 'CODEX', home), patch.object(sleep_tabs, '_retain_on_exit', side_effect=add_goal), \
                patch.object(sqlite3, 'connect', side_effect=unlocked_connect):
            with self.assertRaisesRegex(sleep_tabs.Refused, 'activity changed'):
                self.action('sleep')
        self.assertEqual(self.commands('respawn-pane'), [])

    def test_final_working_frames_refuse_with_an_empty_composer(self):
        for agent, fixture in (
                ('claude', 'claude_2.1.331_working/working.ansi'),
                ('codex', 'codex_0.170.0_working/working_tool.ansi')):
            with self.subTest(agent=agent):
                self.entry['agent'] = agent
                self.procs[101] = (100, agent)
                frame = (FIXTURES / fixture).read_text()
                self.assertFalse(any(terminal_input._captured_draft(self.entry, self.run, frame, read_only=True)))
                self.final_probe.side_effect = STATUS_AND_DRAFT
                self.tmux.screen = frame
                self.tmux.calls.clear()
                with patch.object(sleep_tabs.live, 'codex_goal', return_value=None):
                    with self.assertRaisesRegex(sleep_tabs.Refused, 'agent is busy'):
                        self.action('sleep')
                self.assertEqual(len(self.commands('capture-pane')), 1)
                self.assertEqual(self.commands('respawn-pane'), [])
                self.assertEqual(self.marker, '')

    def test_sleep_classifies_recorded_screens_without_sgr_resets(self):
        def variants(frame):
            yield frame
            yield terminal_input.ANSI_SGR.sub('', frame)
            for reset in ('\x1b[0m', '\x1b[m', '\x1b[22m', '\x1b[39m'):
                yield re.sub(r'\x1b\[(?:0|22|39)?m', lambda _: reset, frame)
            yield frame.replace('Working\x1b[0m', 'Working\x1b[22m')

        screens = [file for file in FIXTURES.rglob('*') if file.suffix in ('.ansi', '.txt')]
        blocked, idle = [], []
        for file in sorted(screens):
            source = file.relative_to(FIXTURES).parts[0]
            agent = source.split('_')[0]
            if agent not in ('claude', 'codex'):
                continue
            entry = dict(self.entry, agent=agent)
            frame = file.read_text()
            with patch.object(terminal_input, 'capture', return_value=frame), \
                    patch.object(terminal_input.prompt_actions, 'metadata',
                                 return_value=('%1', '@1', '0', '1', '0', '0', '120', '40')):
                status = LIVE_STATUS(entry, self.run, read_only=True)
            attention = (status.get('attention') or {}).get('reason')
            working = status['state'] == 'Working' or file.stem.startswith('working') or file.stem in (
                'claude_stream_spinner', 'claude_stream_no_spinner')
            # B695's live 2.1.337 idle captures end with '⏸ manual mode on', which Sleep does not know yet (B1010):
            # it must refuse them, never read them as Idle.
            # B1707's 2.1.358 idle captures are in manual mode too, with background tasks running.
            # B1699's Codex captures are in Plan mode, which Sleep refuses: Wake would leave it.
            manual_mode = ((source in ('claude_2.1.337_screen_keys', 'claude_2.1.358_background_tasks')
                            or source.endswith('_plan_mode') and source.startswith('codex'))
                           and file.stem.startswith('idle')
                           # B1701's 2.1.358 captures are all in manual mode or shell mode.
                           or source == 'claude_2.1.358_mode_notices'
                           # B1727's captures have background agents running, or the agent list has the keys.
                           or source == 'claude_2.1.358_more_agents')
            facts = None
            if source == 'claude_2.1.337_modes':
                # B722's mode captures. Sleep refuses manual mode (B1010: Wake would resume in the settings default
                # mode), plan mode, and the 60-column status line clipped to '| probe-repo |…'.
                facts = ('~/workspace/probe-00/probe-repo', 'probe-repo', 'master', 60 if '60col' in file.stem else 120)
                manual_mode = '_manual_' in file.stem or '_plan_' in file.stem or '60col' in file.stem
            if working or manual_mode or status.get('approval') or attention not in (None, 'no-input-box'):
                blocked.append(file)
                for case, variant in enumerate(variants(frame)):
                    with self.subTest(file=file.relative_to(FIXTURES), case=case), \
                            (self.idle_screen_facts(*facts) if facts else nullcontext()), \
                            patch.object(terminal_input, 'capture', return_value=variant):
                        self.assertNotEqual(STATUS_AND_DRAFT(entry, self.run)[0]['state'], 'Idle')
            elif file.stem.startswith('idle') or '_named_rule' in source or file.stem == 'claude_stream_done':
                idle.append(file)
                cwd, repo, width = '~/project', 'tether', 120
                if file.stem == 'claude_stream_done':
                    cwd, repo = '~/scratchpad', 'scratchpad'
                elif file.name == 'idle.ansi' and source.endswith('named_rule'):
                    repo = 'project'
                elif source.startswith('codex') and file.stem == 'idle_50col':
                    cwd, width = '~/work/clients/acme-portal-sites/web-app/releases/2026-11-21/v-candidate-03/frontend/web-ui-01', 50
                elif source == 'claude_2.1.337_idle':
                    repo, width = 'project', 60 if '60col' in file.stem else 120  # The footer ends with the folder.
                elif source == 'codex_0.170.0_queue':
                    cwd = '/tmp/b479'  # The idle capture's folder, as its footer shows.
                elif source == 'codex_0.177.3_composer':  # B1323: the test tab's worktree, at 120 and 60 columns.
                    cwd, repo = '~/work/sample-wt/x9999-codex-0177-screen', 'x9999-codex-0177-screen'
                    width = 60 if file.stem.endswith('-60') else 120
                elif source == 'codex_0.180.0_spaced_model':  # B1668: each capture has its own folder.
                    width = 60 if file.stem.endswith('-60') else 120
                    cwd = f"/tmp/x9999-codex-{'01773' if '-0177-' in file.stem else '01800'}-w{width}/sample-project-folder"
                elif source == 'codex_0.177.3_typed_model':  # B1345: the test tab's folder, scrubbed.
                    cwd, repo = '~/src/example', 'example'
                elif source == 'codex_0.177.3_shell_mode':  # B1287: the test tab's folder.
                    cwd, repo = '~/work/sample/server', 'sample'
                elif source == 'codex_0.172.0_shell_mode':
                    cwd, repo = '~/work/sample', 'sample'
                elif source.startswith('codex') and 'working' in source:
                    cwd = '~/.cache/b559p' if 'tip_kept' in file.stem else '~/proj'
                facts = facts or (cwd, repo, 'main', width)
                for case, variant in enumerate(variants(frame)):
                    with self.subTest(file=file.relative_to(FIXTURES), case=case), \
                            self.idle_screen_facts(*facts), \
                            patch.object(terminal_input, 'capture', return_value=variant):
                        self.assertEqual(STATUS_AND_DRAFT(entry, self.run)[0]['state'], 'Idle')
        self.assertGreater(len(blocked), 100)
        self.assertGreaterEqual(len(idle), 10)
        for agent, frame in (('claude', 'Unrecognised\n❯ draft\n'),
                             ('codex', '› Ask Codex to do anything\n\n  Unrecognised\n')):
            with self.subTest(agent=agent), patch.object(terminal_input, 'capture', return_value=frame):
                self.assertEqual(STATUS_AND_DRAFT(dict(self.entry, agent=agent), self.run)[0]['state'], 'Unknown')

    def test_claude_337_draft_at_60_columns_is_read_and_refuses_sleep(self):
        # R8: a live 2.1.337 capture at 60 columns with unsent text. The read returns the text, so Sleep refuses.
        frame = (FIXTURES / 'claude_2.1.337_idle' / 'draft_60col.ansi').read_text()
        with self.idle_screen_facts('~/project', 'project', width=60), \
                patch.object(terminal_input, 'capture', return_value=frame):
            self.assertEqual(STATUS_AND_DRAFT(self.entry, self.run), ({'state': 'Idle', 'approval': None, 'tasks': []},
                                                                      ['keep this draft']))
            with patch.object(terminal_input, 'status_and_draft', STATUS_AND_DRAFT), \
                    self.assertRaisesRegex(sleep_tabs.Refused, 'unsent text'):
                sleep_tabs._idle_prompt(self.entry, self.run)

    def test_sleep_requires_a_visible_turn_boundary(self):
        for agent, file, composer_start in (
            ('claude', 'claude_2.1.330_named_rule/wide_chars_60col.ansi', '───'),
            ('codex', 'codex_0.170.0_restart/idle_narrow.ansi', '›'),
        ):
            frame = (FIXTURES / file).read_text()
            if agent == 'claude':
                frame = frame.replace(' · ← for agents', '')
                frame = '\n'.join('❯' if terminal_input.prompt_actions.plain(row).startswith('❯') else row
                                  for row in frame.splitlines())
            lines = frame.splitlines()
            plain = terminal_input.prompt_actions.plain(frame).splitlines()
            start = next(i for i, row in enumerate(plain) if row.startswith(composer_start))
            cropped = '\n'.join(lines[start:])
            prefixes = ['', '● Ordinary assistant reply\n']
            if agent == 'claude':
                prefixes.extend(('  ◐ medium · /effort\n', '❯ /restart\n'))
            for above in prefixes:
                with self.subTest(agent=agent, above=above), ExitStack() as cleanup:
                    env = SleepTests()
                    cleanup.callback(env.doCleanups)
                    env.setUp()
                    env.entry.update(agent=agent, agent_version='test')
                    env.procs[101] = (100, agent)
                    def final_probe(entry, _run, **kwargs):
                        with env.idle_screen_facts('~/project', 'tether'):
                            return STATUS_AND_DRAFT(entry, env.run, **kwargs)

                    env.final_probe.side_effect = final_probe
                    env.tmux.screen = above + cropped
                    with patch.object(terminal_input, 'capture', side_effect=(frame, above + cropped)), \
                            patch.object(sleep_tabs.live, 'codex_goal', return_value=None):
                        with env.idle_screen_facts('~/project', 'tether'):
                            self.assertEqual(STATUS_AND_DRAFT(env.entry, env.run)[0]['state'], 'Idle')
                            status, _ = STATUS_AND_DRAFT(env.entry, env.run)
                        with self.assertRaisesRegex(sleep_tabs.Refused, 'cannot verify the .* input box'):
                            env.action('sleep')
                        self.assertEqual(status['state'], 'Unknown')
                    self.assertFalse(any(argv[1] == 'respawn-pane' for argv in env.tmux.calls))

    def test_normal_assistant_output_does_not_replace_a_completed_turn(self):
        for agent, file, boundary, replacement in (
            ('claude', 'claude_2.1.331_working/idle_reply_quotes_status.ansi', '✻ Cogitated for', '● Assistant reply'),
            ('codex', 'codex_0.170.0_working/idle_60col_tip_kept.ansi', '  Worked for', '• Assistant reply'),
        ):
            lines = terminal_input.prompt_actions.plain((FIXTURES / file).read_text()).splitlines()
            at = max(i for i, row in enumerate(lines) if row.startswith(boundary))
            with self.subTest(agent=agent), self.idle_screen_facts('~/.cache/b559p', 'tether'), \
                    patch.object(terminal_input, 'capture', side_effect=(
                        '\n'.join(lines), '\n'.join([*lines[:at], replacement, *lines[at + 1:]]))):
                entry = dict(self.entry, agent=agent)
                self.assertEqual(STATUS_AND_DRAFT(entry, self.run)[0]['state'], 'Idle')
                self.assertEqual(STATUS_AND_DRAFT(entry, self.run)[0]['state'], 'Unknown')

    def test_turns_from_earlier_days_still_read_idle(self):
        # Claude 2.1.332 and Codex 0.170 add the weekday or the date to the turn-end time once the day changes.
        cases = (
            ('claude', 'claude_2.1.331_working/idle_reply_quotes_status.ansi', '✻ Cogitated for',
             ('✻ Cogitated for 4s · done Wednesday 10:01 PM', '✻ Cogitated for 4s · done Wednesday, Nov 18, 10:01 PM'),
             ('✻ Cogitated for 4s · done Nov 18, 10:01 PM', '✻ Cogitated for 4s · done Wednesday, Nov 18 10:01 PM')),
            ('codex', 'codex_0.170.0_working/idle_60col_tip_kept.ansi', '  Worked for',
             ('  Worked for 31s • Nov 25 at 22:00', '  Worked for 1m 2s • Dec 31, 2025 at 23:59'),
             ('  Worked for 31s • Nov 25 22:00', '  Worked for 31s • 25 Nov at 22:00')),
        )
        for agent, file, boundary, good, bad in cases:
            lines = terminal_input.prompt_actions.plain((FIXTURES / file).read_text()).splitlines()
            at = max(i for i, row in enumerate(lines) if row.startswith(boundary))
            for row, state in [*((row, 'Idle') for row in good), *((row, 'Unknown') for row in bad)]:
                with self.subTest(agent=agent, row=row), self.idle_screen_facts('~/.cache/b559p', 'tether'), \
                        patch.object(terminal_input, 'capture', return_value='\n'.join([*lines[:at], row, *lines[at + 1:]])):
                    self.assertEqual(STATUS_AND_DRAFT(dict(self.entry, agent=agent), self.run)[0]['state'], state)

    def test_real_claude_2_1_332_screen_from_an_earlier_day_reads_idle(self):
        # Captured live from Claude 2.1.332 at 120 columns: the turn ended on an earlier day ("done Wednesday 10:01 PM"),
        # and a resume hook line follows the turn-end row.
        screen = (FIXTURES / 'claude_2.1.332_idle/idle_120col.ansi').read_text()
        entry = dict(self.entry, agent='claude')
        with self.idle_screen_facts('~/.cache/b559p', 'tether'), patch.object(terminal_input, 'capture', return_value=screen):
            status, draft = STATUS_AND_DRAFT(entry, self.run)
        self.assertEqual((status['state'], draft), ('Idle', ['']))
        # The same screen with text in the input box is a draft, which Sleep must keep.
        typed = screen.replace('❯\xa0\n', '❯\xa0half a thought\n', 1)
        self.assertNotEqual(typed, screen)
        with self.idle_screen_facts('~/.cache/b559p', 'tether'), patch.object(terminal_input, 'capture', return_value=typed):
            self.assertEqual(STATUS_AND_DRAFT(entry, self.run)[1], ['half a thought'])

    def test_sleep_refuses_unicode_custom_spinners_and_narrow_working_rows(self):
        claude = (FIXTURES / 'claude_2.1.331_working/working.txt').read_text().splitlines()
        spinner = next(i for i, line in enumerate(claude) if line.startswith('✻ Beboppin'))
        footer = claude[-1].rsplit(' · esc to interrupt', 1)[0]
        claude[-1] = footer
        cases = []
        for verb in ('Dilly-dallying', 'Fiddle-faddling', 'Flambéing', 'Razzle-dazzling', 'Sautéing',
                     'Sock-hopping', 'Topsy-turvying', 'pondering deeply', 'l’œuvre'):
            claude[spinner] = f'✻ {verb}… (3s · thinking)'
            cases.append(('claude', '\n'.join(claude)))
        for length in range(6, len(terminal_input.INTERRUPT_HINT)):
            hint = terminal_input.INTERRUPT_HINT[:length] + '…'
            claude[spinner] = ''
            claude[-1] = footer + ' · ' + hint
            cases.append(('claude', '\n'.join(claude)))
        codex = (FIXTURES / 'codex_0.170.0_working/working_60col.ansi').read_text().splitlines()
        working = next(i for i, line in enumerate(codex) if 'Working' in line and '3s' in line)
        for row in ('• Reviewing a long task (3s…', '◦ Reviewing the code (1m 3s • esc to in…',
                    '• Reviewing the code · esc to in…', '  esc to interr…'):
            codex[working] = row
            cases.append(('codex', '\n'.join(codex)))
        for agent, frame in cases:
            for variant in (frame, terminal_input.ANSI_SGR.sub('', frame)):
                with self.subTest(agent=agent, frame=variant), patch.object(terminal_input, 'capture', return_value=variant):
                    self.assertEqual(STATUS_AND_DRAFT(dict(self.entry, agent=agent), self.run)[0]['state'], 'Working')

    def test_unknown_status_rows_refuse_sleep(self):
        codex = 'codex_0.170.0_working/'
        for agent, version, name, original, replacement in (
            ('codex', '0.170.0', codex + 'working_tool.ansi', 'Working (', '• Work…'),
            ('codex', '0.170.0', codex + 'working_60col.ansi', 'Working (', '• Work…'),
            ('codex', '0.170.0', codex + 'working_60col.ansi', 'Working (', '◦ Work…'),
            ('codex', '0.170.0', codex + 'working_60col.ansi', 'Working (', '• Thinking'),
            ('claude', '2.1.318', 'claude_stream_spinner.txt', '✽ Julienning…', '✳ Brewing…'),
        ):
            with self.subTest(agent=agent, name=name, row=replacement), ExitStack() as cleanup:
                env = SleepTests()
                cleanup.callback(env.doCleanups)
                env.setUp()
                env.entry.update(agent=agent, agent_version=version)
                env.procs[101] = (100, agent)
                rows = (FIXTURES / name).read_text().splitlines()
                at = max(i for i, row in enumerate(rows) if original in terminal_input.ANSI_SGR.sub('', row))
                if agent == 'claude':
                    # At turn start, a user prompt precedes the spinner and there is no assistant reply yet.
                    start = next(i for i, row in enumerate(rows) if row.startswith('❯ '))
                    rows = rows[:start + 1] + [''] + rows[at:]
                    at = start + 2
                rows[at] = replacement
                frame = '\n'.join(rows)
                env.final_probe.side_effect = STATUS_AND_DRAFT
                env.tmux.screen = frame
                with patch.object(terminal_input, 'capture', return_value=frame), \
                        patch.object(sleep_tabs.live, 'codex_goal', return_value=None):
                    self.assertEqual(STATUS_AND_DRAFT(env.entry, env.run)[0]['state'], 'Unknown')
                    with self.assertRaisesRegex(RuntimeError, re.escape(version)):
                        env.action('sleep')
                    env.preflight_probe.side_effect = STATUS_AND_DRAFT
                    result = env.action('check', panes=[dict(pane='%1', thread=THREAD)])['results'][0]
                    self.assertFalse(result['ok'])
                    self.assertIn(version, result['reasons'][0])
                self.assertEqual(env.commands('respawn-pane'), [])

    def test_unknown_rows_below_the_composer_are_not_idle_footer_fields(self):
        for agent, name, match in (
            ('codex', 'codex_0.170.0_restart/idle_narrow.ansi', '← for agents'),
            ('claude', 'claude_2.1.330_restart/idle.ansi', '⏵⏵ auto mode'),
        ):
            rows = (FIXTURES / name).read_text().splitlines()
            at = next(i for i, row in enumerate(rows) if match in terminal_input.ANSI_SGR.sub('', row))
            rows.insert(at, '  New status row')
            with self.subTest(agent=agent), patch.object(terminal_input, 'capture', return_value='\n'.join(rows)):
                self.assertEqual(STATUS_AND_DRAFT(dict(self.entry, agent=agent), self.run)[0]['state'], 'Unknown')

    @contextmanager
    def idle_screen_facts(self, cwd, repo, branch='main', width=60):
        def run(argv, **kwargs):
            if argv[:2] == ['git', '-C']:
                self.assertEqual(argv, ['git', '-C', os.path.expanduser(cwd), 'rev-parse',
                                        '--show-toplevel', '--abbrev-ref', 'HEAD'])
                self.assertEqual(kwargs['timeout'], 1)
                return subprocess.CompletedProcess(argv, 0, f'/srv/fixture-user/{repo}\n{branch}\n', '')
            if argv[-1] == '#{pane_width}':
                return subprocess.CompletedProcess(argv, 0, f'{width}\n', '')
            return self.run_tmux(argv, **kwargs)

        with patch.object(terminal_input.procinfo, 'cwd', return_value=os.path.expanduser(cwd)), \
                patch.object(self, 'run', new=run):
            yield

    def test_idle_status_fields_require_known_text_or_cwd_facts(self):
        claude = 'claude_2.1.330_named_rule/wide_chars_60col.ansi'
        codex = 'codex_0.170.0_restart/idle_narrow.ansi'
        for agent, file, original, changed in (
            ('claude', claude, '| tether | main', '| New tool active | main'),
            ('claude', claude, '| main', '| unrelated…'),
            ('claude', 'claude_2.1.330_named_rule/idle.ansi', 'Session charter loaded.', 'New tool active'),
            ('codex', codex, 'weekly 89% left', 'New tool active'),
            ('codex', codex, 'weekly 89% left', '…'),
            ('codex', codex, 'GPT-6.2-Sol', 'Tool2Active'),
            ('codex', codex, 'max · ~/project ·', 'max · ~/unrelated ·'),
            ('codex', codex, '     ~/project', '     ~/unrelated'),
            ('codex', codex, '     ~/project', '     ~/project\n    ⣿'),
        ):
            frame = terminal_input.prompt_actions.plain((FIXTURES / file).read_text())
            self.assertIn(original, frame)
            repo = 'project' if 'named_rule/idle' in file else 'tether'
            with self.subTest(agent=agent, changed=changed), \
                    self.idle_screen_facts('~/project', repo), \
                    patch.object(terminal_input, 'capture', side_effect=(frame, frame.replace(original, changed, 1))):
                entry = dict(self.entry, agent=agent)
                self.assertEqual(STATUS_AND_DRAFT(entry, self.run)[0]['state'], 'Idle')
                self.assertEqual(STATUS_AND_DRAFT(entry, self.run)[0]['state'], 'Unknown')

    def claude_idle_frame(self, model='Haiku 5.5', draft=''):
        border = '─' * 60
        return '\n'.join(('✻ Cooked for 2s · done 7:31 PM', '  ⎿  SessionStart:resume says: Session charter loaded.',
                          '', border, ('❯ ' + draft) if draft else '❯', border,
                          f'  {model} | ctx 11% (111k/1000k) | tether | main', '  ⏵⏵ auto mode on (shift+tab to cycle)'))

    def test_screens_with_other_line_breaks_refuse_instead_of_losing_the_draft(self):
        # str.splitlines() also ends a line at these characters and tmux capture-pane keeps them (review of 4e4b79f5).
        codex = (FIXTURES / 'codex_0.170.0_working/idle_60col_tip_kept.ansi').read_text()
        codex = codex.replace('\x1b[2mAsk Codex to do anything\x1b[0m', 'do not lose this draft')
        self.assertIn('do not lose this draft', codex)
        plain = terminal_input.prompt_actions.plain(codex).split('\n')
        codex_row = max(i for i in range(max(i for i, row in enumerate(plain) if row.startswith('  Worked for')))
                        if plain[i].strip())
        claude = self.claude_idle_frame(draft='do not lose this draft')
        cases = (('codex', codex, codex_row, ('~/.cache/b559p', 'tether')),
                 ('claude', claude, 1, (str(self.cwd), 'tether')))
        for agent, frame, row, facts in cases:
            entry = dict(self.entry, agent=agent)
            with self.idle_screen_facts(*facts), patch.object(terminal_input, 'capture', return_value=frame):
                self.assertEqual(STATUS_AND_DRAFT(entry, self.run), ({'state': 'Idle', 'approval': None,
                                                                       **({'tasks': []} if agent == 'claude' else {})},
                                                                      ['do not lose this draft']))
            for separator in terminal_input.EXTRA_LINE_BREAKS:
                lines = frame.split('\n')
                lines[row] += separator
                with self.subTest(agent=agent, separator=hex(ord(separator))), self.idle_screen_facts(*facts), \
                        patch.object(terminal_input, 'capture', return_value='\n'.join(lines)):
                    self.assertEqual(STATUS_AND_DRAFT(entry, self.run),
                                     ({'state': 'Unknown', 'reason': 'line-separator'}, None))

    def test_sleep_names_the_line_break_and_does_not_respawn(self):
        self.final_probe.side_effect = STATUS_AND_DRAFT
        with self.idle_screen_facts(str(self.cwd), 'tether'), \
                patch.object(terminal_input, 'capture', return_value=self.claude_idle_frame()):
            self.tmux.screen = self.claude_idle_frame().replace('Session charter loaded.', 'Session\u2028charter loaded.')
            with self.assertRaisesRegex(sleep_tabs.Refused, 'line break character'):
                self.action('sleep')
        self.assertEqual(self.commands('respawn-pane'), [])

    def test_idle_footer_models_have_a_known_shape_not_a_name_list(self):
        # Real captures: claude_2.1.336_model_switch/receipt-120.ansi (Fable 5.2), codex_0.172.0_canary (GPT-6-Luna).
        for model, state in (('Haiku 5.5', 'Idle'), ('Opus 5.5', 'Idle'), ('Fable 5.2', 'Idle'), ('Sonnet 6', 'Idle'),
                             ('Fable', 'Unknown'), ('5.2', 'Unknown'), ('Fable 5.2; rm', 'Unknown'),
                             ('fable 5.2', 'Unknown'), ('New tool 5.2', 'Unknown'), ('Fable 5.2x', 'Unknown')):
            with self.subTest(agent='claude', model=model), self.idle_screen_facts(str(self.cwd), 'tether'), \
                    patch.object(terminal_input, 'capture', return_value=self.claude_idle_frame(model)):
                self.assertEqual(STATUS_AND_DRAFT(self.entry, self.run)[0]['state'], state)
        codex = terminal_input.prompt_actions.plain((FIXTURES / 'codex_0.170.0_working/idle_60col_tip_kept.ansi').read_text())
        self.assertIn('GPT-6.2-Sol max fast · ', codex)
        entry = dict(self.entry, agent='codex')
        for model, state in (('GPT-6.2-Astra high', 'Idle'), ('GPT-6.2-Sol max fast', 'Idle'), ('GPT-6-Luna low fast', 'Idle'),
                             ('GPT-6.1', 'Idle'), ('GPT-6.2-Sol; rm', 'Unknown'), ('GPT-6.2-Sol turbo', 'Unknown'),
                             ('GPT-', 'Unknown'), ('New tool active', 'Unknown'), ('gpt-6.2-sol max', 'Unknown')):
            with self.subTest(agent='codex', model=model), self.idle_screen_facts('~/.cache/b559p', 'tether'), \
                    patch.object(terminal_input, 'capture', return_value=codex.replace('GPT-6.2-Sol max fast', model, 1)):
                self.assertEqual(STATUS_AND_DRAFT(entry, self.run)[0]['state'], state)

    def test_sleep_does_not_respawn_on_the_reviewed_unknown_claude_field(self):
        border = '─' * 60
        frame = '\n'.join(('✻ Cooked for 2s · done 7:31 PM', '  ⎿  SessionStart:resume says: Session charter loaded.',
                           '', border, '❯', border, '  Haiku 5.5 | ctx 11% (111k/1000k) | tether | main',
                           '  ⏵⏵ auto mode on (shift+tab to cycle)'))
        self.entry['agent_version'] = '2.1.332'
        self.final_probe.side_effect = STATUS_AND_DRAFT
        with self.idle_screen_facts(str(self.cwd), 'tether'), patch.object(terminal_input, 'capture', return_value=frame):
            self.assertEqual(STATUS_AND_DRAFT(self.entry, self.run)[0]['state'], 'Idle')
            self.tmux.screen = frame.replace('| tether | main', '| New tool active | main')
            with self.assertRaisesRegex(sleep_tabs.Refused, '2.1.332'):
                self.action('sleep')
        self.assertEqual(self.commands('respawn-pane'), [])

    def test_final_process_recheck_uses_current_pane_roots(self):
        self.procs[102] = (101, 'sh')
        self.claude_file.write_text('{"mcpServers":{"fixture":{"command":"sh"}}}')
        self.fds[102] = 'pipe:[501]', 'pipe:[502]'
        self.held[101] = self.fds[102]
        self.rss[102] = MIB
        entries = self.discover()
        with patch.object(self, 'discover', side_effect=[entries, entries + [dict(id='%2', pane_pid=102)]]):
            with self.assertRaises(sleep_tabs.Refused) as refused:
                self.action('sleep')
        self.assertEqual(str(refused.exception), PROCESS_BLIND)
        self.assertEqual(self.commands('respawn-pane'), [])
        self.assertEqual(self.marker, '')
        self.assertIsNone(auto_resume.saved_tab('%1'))

    def test_final_process_recheck_refuses_a_new_job_outside_the_scope(self):
        def retained(*_args):
            self.assertFalse(self.lock.locked())
            self.outside_scope.add(102)
            self.procs[102] = (101, 'sleep')
            self.ttys[102] = 0

        with patch.object(sleep_tabs, '_retain_on_exit', side_effect=retained):
            with self.assertRaisesRegex(sleep_tabs.Refused, 'A process still runs in this tab \\(sleep\\)'):
                self.action('sleep')
        self.assertEqual(self.commands('respawn-pane'), [])
        self.assertEqual(self.marker, '')

    def test_wake_resumes_same_thread_and_refreshes_window_size(self):
        self.action('sleep')
        self.assertEqual(self.action('wake'), {'pane': '%1', 'state': 'awake'})
        self.assertEqual(self.commands('respawn-pane')[-1][-5:],
                         ['/bin/zsh', '-l', '-i', '-c',
                          f'builtin cd "$TETHER_WAKE_FOLDER" && claude --resume {THREAD}; exec /bin/zsh -l'])
        self.assertEqual(self.commands('paste-buffer'), [])
        self.assertEqual(self.commands('send-keys'), [])
        self.assertEqual(self.marker, '')
        self.assertNotIn('sleep', auto_resume.saved_tab('%1'))
        self.resize.assert_called_once()
        self.assertEqual(self.audits.call_args.args[0], 'tab.wake')

    def test_wake_codex_with_profile_and_pending_update_menu(self):
        self.entry.update(agent='codex', codex_profile='foundry', codex_binding='open')
        self.procs[101] = (100, 'codex')
        with patch.object(sleep_tabs.live, 'codex_goal', return_value=None):
            self.action('sleep')
        plain = terminal_input.prompt_actions.plain(
            (FIXTURES / 'codex_0.170.0_restart' / 'update_prompt.ansi').read_text())
        menu = terminal_input.menu_question(plain.splitlines(), agent='codex')
        self.assertTrue(menu)
        self.status['attention'] = menu
        wake = self.action('wake')
        self.assertEqual((wake['pane'], wake['state']), ('%1', 'needs_input'))
        self.assertIn('Update available', wake['prompt'])
        self.assertEqual(self.commands('respawn-pane')[-1][-1],
                         f'builtin cd "$TETHER_WAKE_FOLDER" && codex -p foundry resume {THREAD}; exec /bin/zsh -l')
        self.assertEqual(self.commands('paste-buffer'), [])
        self.assertEqual(self.commands('send-keys'), [])

    def test_wake_keeps_sleep_for_menus_before_the_thread_binds(self):
        for agent, attention in (
                ('codex', {'reason': 'menu', 'question': 'Update available'}),
                ('claude', {'question': 'Do you trust the files in this folder?'})):
            with self.subTest(agent=agent), ExitStack() as cleanup:
                env = SleepTests()
                cleanup.callback(env.doCleanups)
                env.setUp()
                env.entry.update(agent=agent, codex_binding='open')
                env.procs[101] = (100, agent)
                with patch.object(sleep_tabs.live, 'codex_goal', return_value=None):
                    env.action('sleep')
                env.status['attention'] = attention
                env.bound = False
                # The reply names the question, so the user knows what to answer before the next Wake.
                reply = env.action('wake')
                self.assertEqual(reply.pop('state'), 'starting')
                self.assertRegex(reply.pop('warning'), r'^The agent shows a question before it opens the chat: .+\. '
                                                       r'Answer it in the terminal, then try Wake again\.$')
                self.assertEqual(reply, dict(pane='%1'))
                self.assertTrue(env.marker)
                self.assertIn('sleep', auto_resume.saved_tab('%1'))

    def test_wake_codex_startup_argument_does_not_confirm_update_menu(self):
        self.entry.update(agent='codex', codex_binding='open')
        self.procs[101] = (100, 'codex')
        with patch.object(sleep_tabs.live, 'codex_goal', return_value=None):
            self.action('sleep')
        raw = self.marker
        self.entry.update(codex_binding='resume', codex_title_read=False)
        plain = terminal_input.prompt_actions.plain(
            (FIXTURES / 'codex_0.170.0_restart' / 'update_prompt.ansi').read_text())
        self.status['attention'] = terminal_input.menu_question(plain.splitlines(), agent='codex')

        reply = self.action('wake')
        self.assertEqual(self.marker, raw)
        self.assertIn('sleep', auto_resume.saved_tab('%1'))
        self.assertEqual(reply['state'], 'starting')
        self.assertIn('Update available', reply['warning'])

    def test_wake_claude_rechecks_registry_after_confirming_discovery(self):
        self.action('sleep')
        raw = self.marker

        def switch_chat(*_args, **_kwargs):
            self.write_registry(self.pid + 1, OTHER)

        self.prompt.side_effect = switch_chat
        try:
            reply = self.action('wake')
        except sleep_tabs.Refused as exc:
            self.assertEqual(str(exc), sleep_tabs.CHANGED)
        else:
            self.assertEqual(reply['state'], 'starting')
            self.assertIn('warning', reply)
        self.assertEqual(self.marker, raw)
        self.assertIn('sleep', auto_resume.saved_tab('%1'))

    def test_wake_requires_the_same_owner_and_authoritative_binding_on_recheck(self):
        self.entry.update(agent='codex', codex_binding='title', codex_title_read=True, codex_daemon_loaded=True)
        self.procs[101] = (100, 'codex')
        discover = self.discover_wake_pane
        for changes in (dict(owner_pid=999), dict(process_start='changed'), dict(codex_binding='resume'),
                        dict(codex_daemon_loaded=False), {}):
            with self.subTest(changes=changes):
                if not self.marker:
                    with patch.object(sleep_tabs.live, 'codex_goal', return_value=None):
                        self.action('sleep')
                raw = self.marker
                self.status['attention'] = {'reason': 'menu', 'question': 'Continue in this chat?'}
                with patch.object(self, 'discover_wake_pane',
                                  side_effect=lambda pane, run: dict(discover(pane, run), **changes)):
                    reply = self.action('wake')
                if changes:
                    self.assertEqual(reply, dict(pane='%1', state='starting', warning=sleep_tabs.WAKE_BINDING_WARNING))
                    self.assertEqual(self.marker, raw)
                    self.assertIn('sleep', auto_resume.saved_tab('%1'))
                else:
                    self.assertEqual(reply['state'], 'needs_input')
                    self.assertFalse(self.marker)
                    self.assertNotIn('sleep', auto_resume.saved_tab('%1'))

    def test_wake_reports_every_recorded_prompt_from_live_status(self):
        patterns = ('claude*.*', 'codex*.*', 'claude*/**/*.*', 'codex*/**/*.*')
        screens = {path for pattern in patterns for path in FIXTURES.glob(pattern)
                   if path.suffix in ('.ansi', '.txt') and path.is_file()}
        expected_prompts = {path for pattern in ('claude*_trust/*.txt', 'claude*_ask*/*.ansi',
                                               'claude_permissions_*.*', 'claude_dialog_*.ansi',
                                               'codex*_menus/*.ansi', 'codex*_model_menu.ansi',
                                               'codex*_restart/*prompt.ansi')
                            for path in FIXTURES.glob(pattern)}
        admitted = set()
        for path in sorted(screens):
            agent = path.relative_to(FIXTURES).parts[0].split('_')[0]
            frame = path.read_text()
            self.entry.update(agent=agent, codex_binding='open')
            self.bound = True
            self.procs[self.pid + 1] = (self.pid, agent)
            self.tmux.screen = frame
            with self.subTest(screen=path.relative_to(FIXTURES)), \
                    patch.object(terminal_input, 'capture', return_value=frame), \
                    patch.object(terminal_input.prompt_actions, 'metadata',
                                 return_value=('%1', '@1', '0', '1', '0', '0', '120', '40')):
                status = LIVE_STATUS(self.discover()[0], self.run, read_only=True)
                reason = (status.get('attention') or {}).get('reason')
                verified = status.get('approval') or reason and reason != 'no-input-box'
                if not verified and path not in expected_prompts:
                    continue
                self.assertTrue(verified, status)
                with patch.object(sleep_tabs.live, 'codex_goal', return_value=None):
                    self.action('sleep')
                with patch.object(terminal_input, 'live_status', wraps=LIVE_STATUS) as live_status:
                    self.assertEqual(self.action('wake')['state'], 'needs_input')
                    live_status.assert_called()
                admitted.add(path)
        self.assertTrue(expected_prompts <= admitted)
        self.assertGreater(len(admitted), 100)

    def test_wake_startup_frame_waits_until_timeout(self):
        self.action('sleep')
        screen = (FIXTURES / 'idle_tabs' / 'claude_startup.synthetic.txt').read_text()
        for frame in (screen, 'Starting Codex…'):
            self.status = terminal_input._live_status(self.entry, self.run, frame, read_only=True)
            self.assertEqual(self.status['attention']['reason'], 'no-input-box')
        with patch.object(terminal_input, 'capture', return_value=screen), \
                patch.object(terminal_input, 'live_status', wraps=LIVE_STATUS):
            wake = self.action('wake')
        self.assertEqual(wake['state'], 'starting')
        self.assertGreaterEqual(self.clock, sleep_tabs.WAKE_TIMEOUT)

    def test_wake_wait_keeps_only_its_pane_guarded_and_releases_on_error(self):
        self.action('sleep')
        self.bound = False

        def advance(seconds):
            self.assertFalse(self.lock.locked())
            self.assertEqual(pane_transition.reason('%1'), pane_transition.WAKING)
            pane_transition.check('%2')
            for action in ('sleep', 'wake', 'keep_awake'):
                with self.assertRaisesRegex(pane_transition.Conflict, 'This tab is waking'):
                    self.action(action, on=True)
            raise OSError('Interrupted test probe')

        with patch.object(self, 'advance', side_effect=advance):
            with self.assertRaises(sleep_tabs.Refused):
                self.action('wake')
        self.assertIsNone(pane_transition.reason('%1'))

    def test_transition_expiry_cannot_release_a_new_claim(self):
        first = pane_transition.claim('%1', pane_transition.WAKING, 60, clock=lambda: self.clock)
        self.addCleanup(first.release)
        self.assertEqual(pane_transition.reason('%1'), pane_transition.WAKING)
        self.clock = 60
        self.assertIsNone(pane_transition.reason('%1'))
        second = pane_transition.claim('%1', pane_transition.COMMAND, 60, clock=lambda: self.clock)
        self.addCleanup(second.release)
        first.release()
        self.assertEqual(pane_transition.reason('%1'), pane_transition.COMMAND)

    def test_wake_timeout_reports_starting_for_unconfirmed_thread(self):
        self.action('sleep')
        self.bound = False
        result = self.action('wake')
        self.assertEqual(result['state'], 'starting')
        self.assertTrue(result['warning'])
        self.assertGreaterEqual(self.clock, sleep_tabs.WAKE_TIMEOUT)
        self.assertEqual(result['warning'], sleep_tabs.WAKE_WARNING)
        self.assertTrue(self.marker)
        self.assertIn('sleep', auto_resume.saved_tab('%1'))

    def test_wake_retry_waits_for_the_same_startup_shell(self):
        self.action('sleep')
        raw = self.marker
        self.live_start = False
        self.assertEqual(self.action('wake')['state'], 'starting')
        holder, = self.discover()
        self.assertEqual(holder['sleeping']['thread'], THREAD)
        self.assertEqual(self.tmux.panes['%1']['pane_input_off'], '0')

        self.tmux.calls.clear()
        self.assertEqual(self.action('wake')['state'], 'starting')
        self.assertEqual(self.marker, raw)
        self.assertIn('sleep', auto_resume.saved_tab('%1'))
        self.assertEqual(self.commands('respawn-pane'), [])
        self.assertEqual(self.commands('paste-buffer'), [])
        self.assertEqual(self.commands('send-keys'), [])

    def test_wake_clears_sleep_when_the_same_owner_binds_just_before_the_deadline(self):
        self.action('sleep')
        marker = self.marker
        self.bound = False

        def advance(seconds):
            self.assertEqual(self.marker, marker)
            self.assertIn('sleep', auto_resume.saved_tab('%1'))
            self.clock += seconds
            if self.clock >= sleep_tabs.WAKE_TIMEOUT - .2:
                self.bound = True

        with patch.object(self, 'advance', side_effect=advance):
            self.assertEqual(self.action('wake'), dict(pane='%1', state='awake'))
        self.assertGreaterEqual(self.clock, sleep_tabs.WAKE_TIMEOUT - .2)
        self.assertLess(self.clock, sleep_tabs.WAKE_TIMEOUT)
        self.assertFalse(self.marker)
        self.assertNotIn('sleep', auto_resume.saved_tab('%1'))

    def test_wake_retry_follows_a_late_agent_without_launching_twice(self):
        self.action('sleep')
        self.live_start = False
        self.assertEqual(self.action('wake')['state'], 'starting')
        self.procs[self.pid + 1] = (self.pid, 'claude')
        self.write_registry(self.pid + 1)
        entry, = self.discover_tmux_shell()
        self.assertEqual((entry['agent'], entry['owner_pid'], entry['sleeping']['thread']),
                         ('claude', self.pid + 1, THREAD))
        entry.update(thread=THREAD, registry=str(self.registry), pending_conversation=False)

        for bound in (OTHER, THREAD):
            with self.subTest(bound=bound), patch.object(self, 'discover', return_value=[dict(entry, thread=bound)]), \
                    patch.object(terminal_input, 'start_agent') as launch:
                if bound == OTHER:
                    with self.assertRaisesRegex(sleep_tabs.Refused, 'another chat'):
                        self.action('wake')
                    self.assertIn('sleep', auto_resume.saved_tab('%1'))
                else:
                    self.assertEqual(self.action('wake'), dict(pane='%1', state='awake'))
                    self.assertNotIn('sleep', auto_resume.saved_tab('%1'))
                self.assertEqual(len(self.commands('respawn-pane')), 2)
                launch.assert_not_called()
        self.assertFalse(self.marker)

    def test_wake_post_respawn_record_failure_keeps_the_tab_visible_and_retryable(self):
        self.action('sleep')
        self.live_start = False
        original_pid = self.pid

        def before(argv):
            if argv[1] == 'set-option' and argv[-2] == sleep_state.WAKE_SHELL and self.pid != original_pid:
                raise subprocess.CalledProcessError(1, argv)

        original = self.tmux.before
        self.tmux.before = before
        with self.assertRaises(sleep_tabs.Refused):
            self.action('wake')
        self.tmux.before = original
        holder, = self.discover_tmux_shell()
        self.assertEqual(holder['sleeping']['thread'], THREAD)
        self.start_wake_agent()
        self.assertEqual(self.action('wake')['state'], 'awake')

    def test_wake_pre_respawn_record_failure_leaves_the_placeholder(self):
        self.action('sleep')
        original_pid = self.pid

        def before(argv):
            if argv[1] == 'set-option' and argv[-2] == sleep_state.WAKE_SHELL:
                raise subprocess.CalledProcessError(1, argv)

        self.tmux.before = before
        with self.assertRaises(sleep_tabs.Refused):
            self.action('wake')
        self.assertEqual(self.pid, original_pid)
        self.assertEqual(len(self.commands('respawn-pane')), 1)
        self.assertEqual(self.discover()[0]['sleeping']['thread'], THREAD)

    def test_wake_retry_preserves_the_fallback_shell_and_names_exact_command(self):
        self.action('sleep')
        raw = self.marker
        self.live_start = False
        self.action('wake')
        self.argvs[self.pid] = ['/bin/zsh', '-l']
        self.tmux.screen = 'host % echo unsent #'
        self.tmux.calls.clear()

        with self.assertRaisesRegex(sleep_tabs.Refused, f'run `claude --resume {THREAD}`'):
            self.action('wake')
        self.assertEqual(self.commands('respawn-pane'), [])
        self.assertEqual(self.commands('paste-buffer'), [])
        self.assertEqual(self.commands('send-keys'), [])
        self.assertEqual(self.tmux.screen, 'host % echo unsent #')
        self.assertEqual(self.marker, raw)
        self.assertIn('sleep', auto_resume.saved_tab('%1'))

    def test_wake_retry_requires_the_original_shell_argv_nonce_and_start(self):
        self.action('sleep')
        self.live_start = False
        self.assertEqual(self.action('wake')['state'], 'starting')
        holder, = self.discover_tmux_shell()
        self.tmux.calls.clear()
        with patch.object(self, 'discover', return_value=[holder]):
            for read in (patch.object(sleep_tabs.procinfo, 'start_ticks', return_value='changed'),
                         patch.object(sleep_state, 'process_argv', return_value=('/bin/bash', '-l')),
                         patch.object(sleep_state.procinfo, 'environ', return_value=[b'TETHER_WAKE_NONCE=wrong'])):
                with read, self.assertRaisesRegex(sleep_tabs.Refused, 'verify the Wake shell'):
                    self.action('wake')
        self.assertEqual(self.commands('respawn-pane'), [])
        self.assertEqual(self.commands('send-keys'), [])
        self.assertTrue(self.marker)
        self.assertIn('sleep', auto_resume.saved_tab('%1'))

    def test_resume_refuses_during_wake_before_the_agent_binds(self):
        self.action('sleep')
        self.live_start = False
        advance = self.advance
        checked = []

        def waking(seconds):
            if not checked:
                self.assertEqual(self.discover()[0]['agent'], 'shell')
                self.assertEqual(pane_transition.reason('%1'), pane_transition.WAKING)
                checked.append(SleepReadTests.request(self, '/mobile/api/resume', {'id': THREAD, 'name': 'elsewhere'}))
            advance(seconds)

        with patch.object(self, 'advance', side_effect=waking), patch.object(server, 'SEND_LOCK', self.lock), \
                patch.object(server, 'sessions', side_effect=self.discover), \
                patch.object(server.subprocess, 'run', self.run), patch.object(server, 'resume_session') as resume:
            self.assertEqual(self.action('wake')['state'], 'starting')
        self.assertEqual(checked, [(409, {'error': sleep_state.ASLEEP_ELSEWHERE})])
        self.assertIsNone(pane_transition.reason('%1'))
        resume.assert_not_called()

    def test_wake_marker_reserves_through_startup_and_shell_exit(self):
        self.action('sleep')
        self.live_start = False
        self.assertEqual(self.action('wake')['state'], 'starting')
        child = self.pid + 1
        self.assertIsNone(pane_transition.reason('%1'))
        holder, = self.discover_tmux_shell()
        self.assertEqual(holder['agent'], 'shell')
        self.assertEqual(tuple(self.argvs[self.pid]), sleep_state.wake_argv('/bin/zsh', THREAD, 'claude'))
        restart = dict(id='%5', agent='claude', thread=THREAD, writable=True)
        message = dict(session='%5', thread=OTHER, message=f'/resume {THREAD}')
        resume_path = '/mobile/api/resume'
        resume_body = dict(id=THREAD, name='elsewhere')
        conflict = (409, {'error': sleep_state.ASLEEP_ELSEWHERE})
        request = lambda path, body: SleepReadTests.request(self, path, body)
        self.tmux.add(dict(self.entry, id='%9', tmux_session='$9'))
        with patch.object(server, 'SEND_LOCK', self.lock), \
                patch.object(server, 'sessions', return_value=[holder]) as sessions, \
                patch.object(server, 'discover', return_value=[holder, restart]), \
                patch.object(server.subprocess, 'run', self.run), \
                patch.object(server, 'resume_session', return_value='%9') as resume, \
                patch.object(server.history, 'find_chat',
                             return_value={'id': THREAD, 'cwd': str(self.cwd), 'title': 'work'}):
            # The rc phase has no agent or child. Both resume targets must still refuse.
            self.assertNotIn(child, self.procs)
            self.assertEqual(request(resume_path, resume_body), conflict)
            self.assertEqual(request(resume_path, dict(id=THREAD, after='%1')), conflict)
            self.procs[child] = (self.pid, 'claude')
            self.assertEqual(request(resume_path, resume_body), conflict)
            self.assertEqual(request('/mobile/api/restart-tab', dict(pane='%5', thread=THREAD, project='', session='work')),
                             conflict)
            waking = (409, {'error': sleep_state.WAKING_ELSEWHERE})
            with patch.object(sleep_state.procinfo, 'argv', side_effect=PermissionError):
                self.assertEqual(request(resume_path, resume_body), waking)
            with patch.object(sleep_state.procinfo, 'argv', side_effect=FileNotFoundError):
                self.assertEqual(request(resume_path, resume_body), waking)
            resume.assert_not_called()

            composer = dict(restart, thread=OTHER)
            with patch.object(server, 'choose', return_value=composer), \
                    patch.object(server, '_resume_entries', return_value=[holder, composer]), \
                    patch.object(server, 'live_status', return_value={'state': 'Idle'}), \
                    patch.object(server, 'agent_folder', return_value=str(self.cwd)), \
                    patch.object(server.shell_log, 'folder_note', return_value='folder note\n'), \
                    patch.object(server, 'terminal_submit') as send, patch.object(server, 'task_user_delivery'):
                for command in (message['message'], f'resume {THREAD.upper()}'):
                    self.assertEqual(request('/mobile/api/message', dict(message, message=command)), conflict)
                send.assert_not_called()
                self.assertEqual(request('/mobile/api/message', dict(message, message='/resume'))[0], 200)
                send.assert_called_once()

            asleep = (409, {'error': sleep_state.ASLEEP_ELSEWHERE})
            sessions.return_value = [dict(holder, thread=OTHER, agent='claude', registry='live')]
            self.assertEqual(request(resume_path, resume_body), asleep)
            sessions.return_value = [holder]
            del self.procs[child]
            self.argvs[self.pid] = ['/bin/zsh', '-l']
            self.assertEqual(request(resume_path, resume_body), asleep)
            self.argvs[self.pid] = ['/bin/zsh', '-l', '-i', '-c', f'echo {THREAD}; exec /bin/zsh -l']
            self.assertEqual(request(resume_path, resume_body), asleep)
            del self.procs[self.pid]
            self.assertEqual(request(resume_path, resume_body), asleep)
            sleep_state.set_marker(self.run, '%1', '')
            sessions.return_value = [{key: value for key, value in holder.items() if key != 'sleeping'}]
            self.assertEqual(request(resume_path, resume_body)[0], 201)
            resume.assert_called_once()

    def test_wake_refuses_a_live_owner_after_the_claude_picker_or_codex_resume(self):
        self.action('sleep')
        original = self.discover
        respawns = len(self.commands('respawn-pane'))
        for other in (
                dict(id='%2', agent='claude', thread=THREAD, registry=str(self.registry), pane_name='Picker result'),
                dict(id='%3', agent='codex', thread=THREAD, codex_binding='open', pane_name='Codex chat')):
            with self.subTest(other=other), patch.object(self, 'discover', side_effect=lambda run: [*original(run), other]):
                with self.assertRaisesRegex(pane_transition.Conflict, re.escape(other['pane_name'])):
                    self.action('wake')
                self.assertEqual(len(self.commands('respawn-pane')), respawns)
                self.assertTrue(self.marker)

    def test_named_resume_discovery_and_owner_check_hold_send_lock(self):
        shell = dict(id='%5', agent='shell', writable=False)
        chat = dict(self.entry, id='%6', thread=OTHER)
        live = dict(self.entry, id='%2', pane_name='Live elsewhere')
        entries = [shell, chat, live]
        check = sleep_state.check_thread_owner

        def discover():
            self.assertTrue(self.lock.locked())
            return entries

        def locked_owner(*args, **kwargs):
            self.assertTrue(self.lock.locked())
            return check(*args, **kwargs)

        with patch.object(server, 'SEND_LOCK', self.lock), patch.object(server, '_resume_entries', side_effect=discover), \
                patch.object(server, 'sessions', return_value=entries), \
                patch.object(sleep_state, 'check_thread_owner', side_effect=locked_owner) as ownership, \
                patch.object(server, 'live_status', return_value={'state': 'Idle'}), \
                patch.object(server, 'shell_log') as shell_log, patch.object(server, 'agent_folder'), \
                patch.object(server, 'terminal_submit') as terminal, patch.object(server, 'shell_submit') as send:
            shell_log.folder_note.return_value = 'folder note\n'
            for command in (f'claude --resume {THREAD}', f'claude -r {THREAD}', f'claude --resume={THREAD}',
                            f'codex resume {THREAD}', f'"/opt tools/claude" -r "{THREAD.upper()}"',
                            f'/usr/bin/codex resume {THREAD}; pwd'):
                with self.subTest(command=command):
                    status, data = SleepReadTests.request(self, '/mobile/api/message',
                                                          dict(session='%5', mode='shell', message=command))
                    self.assertEqual(status, 409)
                    self.assertIn('Live elsewhere (%2)', data['error'])
            for message in (f'/resume {THREAD}', f'resume {THREAD}'):
                status, data = SleepReadTests.request(self, '/mobile/api/message',
                                                      dict(session='%6', thread=OTHER, message=message))
                self.assertEqual(status, 409)
                self.assertIn('Live elsewhere (%2)', data['error'])
            with self.assertRaisesRegex(sleep_state.LiveOwner, 'Live elsewhere'):
                server.submit(f'/resume {THREAD}', chat)
            self.assertEqual(ownership.call_count, 9)
            terminal.assert_not_called()
            send.assert_not_called()
        self.assertEqual(terminal_input.resume_targets(f'echo claude --resume {THREAD}', shell=True), ((), ()))
        self.assertEqual(terminal_input.resume_targets(f'not-claude -r {THREAD}', shell=True), ((), ()))
        for command in (f'codex resume {THREAD}x', f'claude --resume {THREAD}#extra'):
            with self.subTest(command=command):
                with self.assertRaisesRegex(terminal_input.ResumeSyntaxError, 'Use a literal chat id'):
                    terminal_input.resume_targets(command, shell=True)

    def test_wake_marker_clear_failure_reports_verified_state(self):
        for agent_started in (False, True):
            with self.subTest(bound=agent_started), ExitStack() as cleanup:
                env = SleepTests()
                cleanup.callback(env.doCleanups)
                env.setUp()
                env.action('sleep')
                env.live_start = agent_started
                marker = env.marker
                def fail_clear(argv, **kwargs):
                    if argv[1] == 'if-shell' and argv[-1].startswith('set-option -pu') and sleep_state.OPTION in argv[-1]:
                        raise OSError('failed to clear marker')
                    return env.run_tmux(argv, **kwargs)

                env.run.side_effect = fail_clear
                self.assertEqual(env.action('wake'), dict(
                    pane='%1', state='starting',
                    warning=sleep_tabs.WAKE_CLEANUP_WARNING if agent_started else sleep_tabs.WAKE_WARNING))
                self.assertEqual(env.marker, marker)
                reason = 'already runs in tab A tab' if agent_started else 'asleep in another tab'
                with self.assertRaisesRegex(pane_transition.Conflict, reason):
                    sleep_state.check_thread_owner(THREAD, env.discover(), run=env.run)

    def test_wake_discovery_does_not_hold_send_lock_and_marker_change_refuses(self):
        self.action('sleep')
        original = self.discover
        first = True

        def slow(run):
            nonlocal first
            self.assertTrue(self.lock.acquire(blocking=False))
            self.lock.release()
            if first:
                first = False
                self.advance(20)
            return original(run)

        with patch.object(sleep_tabs, 'SLEEP_TIMEOUT', 30), patch.object(self, 'discover', side_effect=slow):
            self.assertEqual(self.action('wake')['state'], 'awake')
        self.assertEqual(self.clock, 20)
        self.action('sleep')

        def changed(run):
            found = original(run)
            # Same parsed identity, different tmux option. Re-read the exact option under SEND_LOCK.
            self.marker += ' '
            self.tmux.panes['%1'][sleep_state.OPTION] = self.marker
            return found

        count = len(self.commands('respawn-pane'))
        with patch.object(self, 'discover', side_effect=changed):
            with self.assertRaisesRegex(sleep_tabs.Refused, 'another chat'):
                self.action('wake')
        self.assertEqual(len(self.commands('respawn-pane')), count)

    def test_sleeping_identity_and_failed_shell_start_preserve_marker(self):
        self.action('sleep')
        marker = self.marker
        with self.assertRaisesRegex(sleep_tabs.Refused, 'another chat'):
            self.action('wake', thread=OTHER)
        self.assertEqual(len(self.commands('respawn-pane')), 1)
        self.failed_respawn = True
        with self.assertRaisesRegex(sleep_tabs.Refused, 'Tether could not start the agent') as refusal:
            self.action('wake')
        self.assertEqual(str(refusal.exception), sleep_tabs.WAKE_FAILED)
        self.assertEqual(self.marker, marker)
        self.assertEqual(self.commands('send-keys'), [])
        self.assertIn('sleep', auto_resume.saved_tab('%1'))

    def test_wake_waits_for_the_replacement_to_exec_the_login_shell(self):
        self.action('sleep')
        old_pid = self.pid

        def argv(pid, _proc=None):
            if pid != old_pid and self.clock == 0:
                return [b'tmux']
            return self.argv(pid)

        def advance(seconds):
            # Before the shell execs its Wake command, another send cannot slip through.
            self.assertTrue(self.lock.locked())
            self.assertEqual(pane_transition.reason('%1'), pane_transition.WAKING)
            self.clock += seconds

        with patch.object(sleep_tabs.procinfo, 'argv', side_effect=argv), patch.object(self, 'advance', side_effect=advance):
            self.assertEqual(self.action('wake')['state'], 'awake')
        self.assertGreater(self.clock, 0)

    def test_a_login_shell_that_exits_is_never_replaced(self):
        self.action('sleep')
        marker = self.marker
        self.failed_login = True
        with self.assertRaisesRegex(sleep_tabs.Refused, 'shell ended at once') as refusal:
            self.action('wake')
        self.assertEqual(str(refusal.exception), sleep_tabs.WAKE_DEAD)
        self.assertEqual(self.marker, marker)
        self.assertIn('sleep', auto_resume.saved_tab('%1'))
        dead, = self.discover_tmux_shell()
        self.assertEqual((dead['id'], dead['pane_pid'], dead['dead'], dead['sleeping']['thread']),
                         ('%1', self.pid, True, THREAD))
        self.assertEqual(len(self.commands('respawn-pane')), 2)
        self.assertEqual(self.commands('send-keys'), [])
        self.assertEqual(self.tmux.panes['%1']['pane_dead'], '1')
        self.failed_login = False
        discover = self.discover
        with patch.object(self, 'discover', side_effect=lambda run: self.discover_tmux_shell(run)
                          if self.tmux.panes['%1']['pane_dead'] == '1' else discover(run)):
            self.assertEqual(self.action('wake')['state'], 'awake')

    def test_a_shell_that_dies_before_wake_finishes_stays_discoverable(self):
        self.action('sleep')
        self.live_start = False

        def die(seconds):
            self.tmux.panes['%1']['pane_dead'] = '1'
            self.procs.clear()
            self.clock += seconds

        with patch.object(self, 'advance', side_effect=die), \
                self.assertRaisesRegex(sleep_tabs.Refused, 'shell ended at once'):
            self.action('wake')
        dead, = self.discover_tmux_shell()
        self.assertEqual((dead['dead'], dead['sleeping']['thread']), (True, THREAD))
        self.assertIn('sleep', auto_resume.saved_tab('%1'))

    def test_expired_lease_after_shell_start_reports_starting(self):
        self.action('sleep')
        self.live_start = False
        claim = pane_transition.claim

        def short_lease(*args, **kwargs):
            lease = claim(*args, **kwargs)
            lease.deadline = self.clock + .05
            return lease

        with patch.object(pane_transition, 'claim', side_effect=short_lease):
            self.assertEqual(self.action('wake'), dict(pane='%1', state='starting', warning=sleep_tabs.WAKE_WARNING))
        self.assertTrue(self.marker)
        self.assertIn('sleep', auto_resume.saved_tab('%1'))

    def test_keep_awake_option_is_reversible_and_refuses_wrong_thread(self):
        self.assertEqual(self.action('keep_awake', on=True), {'pane': '%1', 'keep_awake': True})
        self.assertEqual(self.tmux.panes['%1'][sleep_state.KEEP_AWAKE], '1')
        with self.assertRaises(sleep_tabs.Refused):
            self.action('keep_awake', on=False, thread=OTHER)
        self.assertTrue(self.tmux.panes['%1'][sleep_state.KEEP_AWAKE])
        self.assertEqual(self.action('keep_awake', on=False), {'pane': '%1', 'keep_awake': False})
        self.assertNotIn(sleep_state.KEEP_AWAKE, self.tmux.panes['%1'])
        self.assertEqual(self.audits.call_args.args[0], 'tab.keep_awake')

    def tick(self, entries=None, *, run=None):
        auto_resume.tick(entries=entries or self.discover, folder_of=lambda entry: entry['cwd'],
                         status_of=lambda _: {'state': 'Idle'}, display_dir=lambda entry: entry['cwd'],
                         run=run or self.run, now=lambda: 12345 + self.clock, sleep=self.advance)

    def restore_tmux(self, argv, **kwargs):
        before = set(self.tmux.panes)
        result = self.tmux(argv, **kwargs)
        # A restore starts the placeholder directly or through Auto Resume's server-bound if-shell.
        for pane in set(self.tmux.panes) - before:
            if sleep_state.PLACEHOLDER in self.tmux.panes[pane].get('pane_start_command', ''):
                self.tmux.panes[pane]['pane_pid'] = '500'
                self.procs[500] = (1, 'python')
        return result

    def test_auto_resume_keeps_present_and_restores_asleep_without_keys(self):
        self.action('sleep')
        self.action('keep_awake', on=True)
        self.tick()
        self.advance(auto_resume.CLOSE_AFTER + 1)
        self.tick()
        tab = auto_resume.saved_tab('%1')
        self.assertEqual(tab['state'], 'open')
        self.assertIsNone(tab['missing_since'])
        self.assertEqual(tab['options'][sleep_state.KEEP_AWAKE], '1')
        self.tmux.lose()
        self.tmux.calls.clear()

        self.tick(entries=lambda: [], run=self.restore_tmux)
        pane = next(iter(self.tmux.panes))
        restored = auto_resume.saved_tab(pane)
        self.assertEqual(restored['state'], 'open')
        self.assertEqual(restored['sleep'], tab['sleep'])
        self.assertEqual(self.tmux.panes[pane][sleep_state.KEEP_AWAKE], '1')
        self.assertEqual(self.tmux.panes[pane][sleep_state.OPTION], tab['options'][sleep_state.OPTION])
        new_session = next(argv for argv in self.tmux.calls if argv[1] == 'new-session')
        # The placeholder ignores the restore's nonce. Cleanup finds the pane by it (pane_start_command).
        self.assertEqual(new_session[-3:-1], [sys.executable, sleep_state.PLACEHOLDER])
        self.assertRegex(new_session[-1], r'^[0-9a-f]{32}$')
        self.assertNotIn('send-keys', [argv[1] for argv in self.tmux.calls])
        self.assertNotIn('capture-pane', [argv[1] for argv in self.tmux.calls])

    def test_history_cannot_resume_during_sleep_marker_publication(self):
        self.action('sleep')
        self.tmux.lose()
        body = dict(id=THREAD, name='from-history')
        overlapping = []

        def before(argv):
            # The restore publishes every value and the marker in one pane-guarded command. The server-bound
            # wrapper and the pane guard both show it here; ask once, before tmux runs it.
            if (argv[1:4] == ['if-shell', '-F', '-t'] and f' {sleep_state.OPTION} ' in argv[-1]
                    and '@chat_name' in argv[-1] and not overlapping):
                overlapping.append(SleepReadTests.request(self, '/mobile/api/resume', body))

        self.tmux.before = before

        with patch.object(server, 'SEND_LOCK', self.lock), patch.object(server, 'sessions', return_value=[]), \
                patch.object(server.subprocess, 'run', side_effect=self.restore_tmux), \
                patch.object(server.history, 'find_chat', return_value={'id': THREAD, 'cwd': str(self.cwd)}), \
                patch.object(server.chat_hidden, 'set_chat'):
            self.tick(entries=lambda: [], run=self.restore_tmux)
            published = SleepReadTests.request(self, '/mobile/api/resume', body)
        self.assertEqual(len(overlapping), 1)
        self.assertEqual(overlapping[0][0], 409)
        self.assertIn('already resuming this chat', overlapping[0][1]['error'])
        self.assertEqual(published, (409, {'error': sleep_state.ASLEEP_ELSEWHERE}))
        self.assertEqual(len(self.tmux.panes), 1)

    def test_sleep_restore_reopens_after_the_launch_pane_closes(self):
        self.action('sleep')
        self.tmux.lose()
        with sleep_state.reserve_resumes((THREAD,), '%9', run=self.run, pending=True):
            pass

        self.tick(entries=lambda: [], run=self.restore_tmux)
        self.assertEqual(len(self.tmux.panes), 1)
        pane, = self.tmux.panes
        self.assertEqual(sleep_state.parse(self.tmux.panes[pane][sleep_state.OPTION])['thread'], THREAD)
        self.assertEqual(auto_resume.saved_tab(pane)['state'], 'open')

    def test_sleep_restore_preserves_a_replaced_pane_and_its_marker(self):
        self.action('sleep')
        self.tmux.lose()
        asleep = dict(auto_resume._tab(THREAD)['sleep'])
        other = sleep_state.marker('codex', OTHER, None, str(self.cwd), {'slept_at': 42, 'freed_mb': 0})

        def before(argv):
            # Another Sleep respawns the pane just before the restore publishes: a new pid, start command and marker.
            if argv[1:4] == ['if-shell', '-F', '-t'] and '@chat_name' in argv[-1]:
                self.tmux.panes[argv[4]].update(pane_pid='900', pane_start_command=' '.join(sleep_state.command()),
                                                **{sleep_state.OPTION: other})
                self.procs[900] = (1, 'python')

        self.tmux.before = before
        self.tick(entries=lambda: [], run=self.restore_tmux)
        pane, = self.tmux.panes
        self.assertEqual(self.tmux.panes[pane][sleep_state.OPTION], other)
        self.assertIsNone(auto_resume.saved_tab(pane))
        self.assertEqual(auto_resume._tab(THREAD)['state'], 'failed')
        self.assertEqual(auto_resume._tab(THREAD)['sleep'], asleep)

    def test_failed_sleep_restore_releases_claim_after_cleanup(self):
        self.action('sleep')
        self.tmux.lose()
        checked = []

        def before(argv):
            if argv[1] == 'set-option' and argv[-2] == sleep_state.OPTION:
                raise OSError('marker publication failed')
            if argv[1] == 'kill-pane':
                try:
                    with sleep_state.reserve_resumes((THREAD,), '%9', run=self.restore_tmux):
                        checked.append(False)
                except pane_transition.Conflict:
                    checked.append(True)

        self.tmux.before = before
        self.tick(entries=lambda: [], run=self.restore_tmux)
        self.assertEqual(checked, [True])
        self.assertFalse(self.tmux.panes)
        with sleep_state.reserve_resumes((THREAD,), '%9', run=self.restore_tmux):
            pass

    def test_sleep_restore_waits_when_history_checked_ownership_first(self):
        self.action('sleep')
        self.tmux.lose()

        def find_chat(*_args, **_kwargs):
            self.tick(entries=lambda: [], run=self.restore_tmux)
            return {'id': THREAD, 'cwd': str(self.cwd)}

        with patch.object(server, 'SEND_LOCK', self.lock), patch.object(server, 'sessions', return_value=[]), \
                patch.object(server.subprocess, 'run', side_effect=self.restore_tmux), \
                patch.object(server.history, 'find_chat', side_effect=find_chat), \
                patch.object(server.chat_hidden, 'set_chat'):
            status, _ = SleepReadTests.request(self, '/mobile/api/resume', dict(id=THREAD, name='from-history'))
        self.assertEqual(status, 201)
        self.assertEqual(len(self.tmux.panes), 1)
        self.assertEqual(len(self.commands('respawn-pane')), 1)  # Only the initial deliberate Sleep.

    def test_undo_saves_named_chat_and_refuses_duplicate_in_a_sleeper(self):
        self.action('sleep')
        tab = undo.capture('%1', self.run, self.discover()[0])
        self.assertEqual((tab['agent'], tab['thread'], tab['transcript']), ('claude', THREAD, str(self.transcript)))
        self.assertNotIn(sleep_state.OPTION, tab['options'])
        env = Mock()
        env.live.return_value = self.discover()
        env.run = self.run
        with self.assertRaisesRegex(undo.Refused, 'This chat is asleep in another tab. Wake it there.'):
            undo._reopen_check(tab, env)
        work = {'title': 'work', 'tabs': [{'pane': '%1', 'role': 'fix'}, {'pane': '%1', 'role': 'triage'}]}
        self.assertEqual(work_fix.live_fix(work, self.discover()), work['tabs'][0])
        self.assertEqual(work_fix.triage_running(work, self.discover(), self.run), work['tabs'][1])
        self.assertEqual(work_items._find_tab({'chat': THREAD}, work, self.discover()), '%1')


class PrivateTmuxSleepTests(unittest.TestCase):
    # Ubuntu's /etc/zsh/zshrc runs compinit, which writes a completion dump into each new home. That takes seconds
    # on a busy host and is not part of these tests.
    ZSH_ENV = {'skip_global_compinit': '1'}

    def test_posix_wake_resumes_once_from_the_saved_folder(self):
        for shell in ('/bin/dash', '/bin/sh'):
            with self.subTest(shell=shell):
                if not os.access(shell, os.X_OK):
                    self.skipTest(f'requires {shell}')
                # Cleanups run in reverse order: the private tmux stops before its home is removed.
                home = self.enterContext(tempfile.TemporaryDirectory())
                folder = Path(home)
                working = folder / """project 'single' "double" #1"""
                working.mkdir()
                startup = folder / 'startup'
                startup.write_text(
                    'command cd /\n'
                    'cd() { printf "cd function ran\\n" >> "$WAKE_RESULT"; }\n'
                    'alias cd=cd_alias\n'
                    'cd_alias() { printf "cd alias ran\\n" >> "$WAKE_RESULT"; }\n'
                    'claude() { printf "%s\\n%s\\n" "$PWD" "$*" >> "$WAKE_RESULT"; }\n')
                output = folder / 'result'
                tmux = private_tmux(self, 'twake-sh-', {
                    'HOME': home, 'ENV': str(startup), 'WAKE_RESULT': str(output)})
                created = tmux.tmux('new-session', '-d', '-x', '60', '-P', '-F', '#{pane_id}', *sleep_state.command())
                created.check_returncode()
                pane = created.stdout.strip()
                tmux.tmux('set-option', '-t', pane, 'default-shell', shell).check_returncode()
                raw = sleep_state.marker('claude', THREAD, None, str(working), {'slept_at': 1, 'freed_mb': 0})
                sleep_state.set_marker(tmux.run, pane, raw)
                pid, _, _ = sleep_state.pane_state(tmux.run, pane)
                self.assertTrue(sleep_tabs.restart_tab.wait_for(
                    lambda _: sleep_state.is_placeholder(pid), time.sleep, timeout=5))
                asleep = sleep_state.parse(raw)
                entry = dict(id=pane, pane_pid=pid, pane_start=procinfo.start_ticks(pid), sleeping=asleep)
                _, _, (shell_pid, start), _ = sleep_tabs._start_wake(
                    entry, pane, asleep, raw, run=tmux.run, cleanup_run=tmux.run,
                    sleep=time.sleep, clock=time.monotonic, deadline=time.monotonic() + 5)
                self.assertTrue(sleep_tabs.restart_tab.wait_for(
                    lambda _: sleep_state.process_argv(shell_pid) == (shell, '-l'), time.sleep, timeout=5))
                self.assertIsNotNone(sleep_state.read_wake_shell(tmux.run, pane, shell_pid, start, raw, asleep))
                self.assertEqual(output.read_text().splitlines() if output.exists() else [],
                                 [str(working), f'--resume {THREAD}'], tmux.tmux('capture-pane', '-p', '-t', pane).stdout)

    def test_wake_clear_requires_the_same_live_pane_and_marker(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'CACHE', root))
        self.enterContext(patch.object(auto_resume, '_cache', (None, {})))
        self.enterContext(patch.object(terminal_input, 'live_status', return_value={'state': 'Idle'}))
        self.enterContext(patch.object(terminal_input, 'empty_prompt'))
        self.enterContext(patch.object(sleep_tabs.audit, 'record'))
        tmux = private_tmux(self, 'twake-clear-')
        cwd = str(root / """a '#{pane_pid},"} $file \\path""")
        raw = sleep_state.marker('claude', THREAD, None, cwd, {'slept_at': 1, 'freed_mb': 0})
        other = sleep_state.marker('claude', THREAD, None, cwd, {'slept_at': 2, 'freed_mb': 0})
        asleep = sleep_state.parse(raw)
        for change in ('pid', 'marker', None):
            with self.subTest(change=change):
                created = tmux.tmux('new-session', '-d', '-P', '-F', '#{pane_id}', '/bin/sleep', '60')
                created.check_returncode()
                pane = created.stdout.strip()
                sleep_state.set_marker(tmux.run, pane, raw)
                pid, _, _ = sleep_state.pane_state(tmux.run, pane)
                start = procinfo.start_ticks(pid)
                entry = dict(id=pane, pane_pid=pid, pane_start=start, owner_pid=pid, process_start=start,
                             agent='claude', thread=THREAD, registry='registry', writable=True,
                             sleep_marker=raw, label='wake test', position='0.0')
                auto_resume.save_sleep(entry, asleep, run=tmux.run)
                saved = auto_resume.saved_tab(pane)

                def discover_pane():
                    snapshot = dict(entry)
                    if change == 'pid':
                        tmux.tmux('respawn-pane', '-k', '-t', pane, '/bin/sleep', '61').check_returncode()
                        self.assertNotEqual(sleep_state.pane_state(tmux.run, pane)[0], pid)
                    elif change == 'marker':
                        sleep_state.set_marker(tmux.run, pane, other)
                    return snapshot

                lease = pane_transition.claim(pane, pane_transition.WAKING, 5)
                self.addCleanup(lease.release)
                reply = sleep_tabs._finish_wake(
                    entry, pane, THREAD, (raw, 'claude', (pid, start), None),
                    discover=lambda: [entry], discover_pane=discover_pane, resize=Mock(),
                    run=tmux.run, probe_run=tmux.run, sleep=time.sleep, clock=time.monotonic,
                    lease=lease, deadline=time.monotonic() + 5)
                if change:
                    self.assertEqual(reply, dict(pane=pane, state='starting', warning=sleep_tabs.WAKE_BINDING_WARNING))
                    self.assertEqual(sleep_state.pane_state(tmux.run, pane)[2], other if change == 'marker' else raw)
                    self.assertEqual(auto_resume.saved_tab(pane), saved)
                else:
                    self.assertEqual(reply, dict(pane=pane, state='awake'))
                    self.assertEqual(sleep_state.pane_state(tmux.run, pane)[2], '')
                    self.assertNotIn('sleep', auto_resume.saved_tab(pane))

    @unittest.skipUnless(shutil.which('zsh') and shutil.which('bash'), 'requires zsh and bash')
    def test_wake_leaves_startup_questions_for_the_user(self):
        shell_questions = (
            ('bash', '.bash_profile', 'Continue>', 'read -r -p "Continue> " answer'),
            ('zsh', '.zshrc', 'Select profile>', "read -r 'answer?Select profile> '"),
            ('fish', '.config/fish/config.fish', 'Choose profile>',
             "read --prompt-str 'Choose profile> ' answer"),
        )
        for name, rc, question, read in shell_questions:
            with self.subTest(shell=name):
                if not shutil.which(name):
                    self.skipTest(f'requires {name}')
                # Cleanups run in reverse order: the private tmux stops before its home is removed.
                home = self.enterContext(tempfile.TemporaryDirectory())
                folder = Path(home)
                answer = folder / 'answer'
                started = folder / 'started'
                script = folder / rc
                script.parent.mkdir(parents=True, exist_ok=True)
                if name == 'fish':
                    script.write_text(
                        f'if not test -f "$ZDOTDIR/answer"\n  {read}\n'
                        '  printf "%s" "$answer" > "$ZDOTDIR/answer"\nend\n'
                        'function claude; printf "%s %s\\n" $argv >> "$ZDOTDIR/started"; end\n')
                else:
                    script.write_text(
                        f'if [ ! -f "$ZDOTDIR/answer" ]; then\n  {read}\n'
                        '  printf "%s" "$answer" > "$ZDOTDIR/answer"\nfi\n'
                        'claude() { printf "%s\\n" "$*" >> "$ZDOTDIR/started"; }\n')
                tmux = private_tmux(self, 'twake-rc-', {'HOME': home, 'ZDOTDIR': home, **self.ZSH_ENV,
                                                       'XDG_CONFIG_HOME': str(folder / '.config')})
                created = tmux.tmux('new-session', '-d', '-x', '60', '-P', '-F', '#{pane_id}', *sleep_state.command())
                created.check_returncode()
                pane = created.stdout.strip()
                tmux.tmux('set-option', '-t', pane, 'default-shell', shutil.which(name)).check_returncode()
                raw = sleep_state.marker('claude', THREAD, None, home, {'slept_at': 1, 'freed_mb': 0})
                sleep_state.set_marker(tmux.run, pane, raw)
                pid, _, _ = sleep_state.pane_state(tmux.run, pane)
                self.assertTrue(sleep_tabs.restart_tab.wait_for(
                    lambda _: sleep_state.is_placeholder(pid), time.sleep, timeout=5))
                asleep = sleep_state.parse(raw)
                entry = dict(id=pane, pane_pid=pid, pane_start=procinfo.start_ticks(pid), sleeping=asleep)
                calls = []

                def run(argv, **kwargs):
                    calls.append(argv)
                    return tmux.run(argv, **kwargs)

                sleep_tabs._start_wake(entry, pane, asleep, raw, run=run, cleanup_run=run,
                                      sleep=time.sleep, clock=time.monotonic, deadline=time.monotonic() + 5)
                self.assertTrue(sleep_tabs.restart_tab.wait_for(
                    lambda _: question in tmux.tmux('capture-pane', '-p', '-t', pane).stdout,
                    time.sleep, timeout=5))
                self.assertFalse(any(re.search(r'\b(?:send-keys|paste-buffer)\b', ' '.join(argv)) for argv in calls))
                self.assertFalse(answer.exists())
                self.assertFalse(started.exists())
                holder, = agents.discover({}, tmux.run, repair_zoom=False, pane_id=pane)
                self.assertEqual((holder['agent'], holder['sleeping']['thread']), ('shell', THREAD))
                tmux.tmux('send-keys', '-t', pane, 'user-answer', 'Enter').check_returncode()
                self.assertTrue(sleep_tabs.restart_tab.wait_for(
                    lambda _: started.exists() and started.read_text(), time.sleep, timeout=5))
                self.assertEqual(answer.read_text(), 'user-answer')
                self.assertEqual(started.read_text().splitlines(), [f'--resume {THREAD}'])

    def test_sleep_gate_blocks_keys_and_paste_and_watchdog_releases_input(self):
        tmux = private_tmux(self, 'tsleep-')
        created = tmux.tmux('new-session', '-d', '-P', '-F', '#{pane_id}', '/bin/cat', '-u')
        created.check_returncode()
        pane = created.stdout.strip()

        def input_off():
            return sleep_tabs.restart_tab._pane_format(tmux.run, pane, '#{pane_input_off}')

        def cleanup_interrupted(*_args, **_kwargs):
            raise OSError('Tether exited before cleanup')

        with patch.object(sleep_tabs, '_INPUT_GUARD_SECONDS', 1):
            with self.assertRaisesRegex(OSError, 'exited'):
                with sleep_tabs._hold_input(tmux.run, cleanup_interrupted, pane):
                    self.assertEqual(input_off(), '1')
                    tmux.tmux('send-keys', '-t', pane, '-l', 'blocked-key').check_returncode()
                    tmux.tmux('set-buffer', '-b', 'sleep-test', 'blocked-paste').check_returncode()
                    tmux.tmux('paste-buffer', '-d', '-b', 'sleep-test', '-t', pane).check_returncode()
                    tmux.tmux('send-keys', '-t', pane, 'Enter').check_returncode()
            self.assertTrue(sleep_tabs.restart_tab.wait_for(lambda _: input_off() == '0', time.sleep, timeout=5))
        tmux.tmux('send-keys', '-t', pane, 'visible', 'Enter').check_returncode()
        frame = sleep_tabs.restart_tab.wait_for(
            lambda _: (screen if 'visible' in (screen := tmux.tmux('capture-pane', '-p', '-t', pane).stdout) else None),
            time.sleep, timeout=5)
        self.assertIsNotNone(frame)
        self.assertNotIn('blocked-key', frame)
        self.assertNotIn('blocked-paste', frame)

    @unittest.skipUnless(shutil.which('zsh') and shutil.which('bash'), 'requires zsh and bash')
    def test_wake_login_shell_loads_startup_files_and_resolves_alias(self):
        home = self.enterContext(tempfile.TemporaryDirectory())  # removed after the private tmux stops
        folder = Path(home)
        working = folder / """working 'project' "quoted" #1 $work;"""
        working.mkdir()
        rc = """alias claude='fake_claude'
fake_claude() { printf '%s\n%s %s\n' "$PWD" "$1" "$2" >> "$WAKE_RESULT"; }
PS1='host % '
cd /
cd() { printf 'cd function ran\n' >> "$WAKE_RESULT"; }
"""
        (folder / '.zshrc').write_text(rc.replace('host % ', 'host %% '))
        (folder / '.bash_profile').write_text(rc)
        fish_config = folder / '.config' / 'fish' / 'config.fish'
        fish_config.parent.mkdir(parents=True)
        fish_config.write_text('function claude; printf "%s\\n%s %s\\n" "$PWD" $argv >> "$WAKE_RESULT"; end\n'
                               'cd /\n')
        tmux = private_tmux(self, 'twake-', {'HOME': home, 'ZDOTDIR': home, **self.ZSH_ENV,
                                            'XDG_CONFIG_HOME': str(folder / '.config')})
        for name in ('zsh', 'bash', 'fish'):
            with self.subTest(shell=name):
                if not shutil.which(name):
                    self.skipTest(f'requires {name}')
                output = folder / f'{name}-result'
                created = tmux.tmux('new-session', '-d', '-s', name, '-e', f'WAKE_RESULT={output}', '-P', '-F',
                                   '#{pane_id}', *sleep_state.command())
                created.check_returncode()
                pane = created.stdout.strip()
                sibling = tmux.tmux('split-window', '-d', '-t', pane, '-P', '-F', '#{pane_id}',
                                    '/bin/cat', '-u')
                sibling.check_returncode()
                other = sibling.stdout.strip()
                tmux.tmux('send-keys', '-t', other, '-l', 'untouched draft').check_returncode()

                def sibling_frame():
                    return tmux.tmux('capture-pane', '-p', '-t', other).stdout.rstrip()

                self.assertTrue(sleep_tabs.restart_tab.wait_for(lambda _: sibling_frame() == 'untouched draft',
                                                               time.sleep, timeout=5))
                tmux.tmux('set-option', '-w', '-t', pane, 'synchronize-panes', 'on').check_returncode()
                tmux.tmux('set-option', '-t', name, 'default-shell', shutil.which(name)).check_returncode()
                raw = sleep_state.marker('claude', THREAD, None, str(working), {'slept_at': 1, 'freed_mb': 0})
                sleep_state.set_marker(tmux.run, pane, raw)
                pid, dead, _ = sleep_state.pane_state(tmux.run, pane)
                asleep = sleep_state.parse(raw)
                self.assertFalse(dead)
                self.assertTrue(sleep_tabs.restart_tab.wait_for(
                    lambda _: sleep_state.is_placeholder(pid), time.sleep, timeout=5))
                entry = dict(id=pane, pane_pid=pid, pane_start=procinfo.start_ticks(pid), sleeping=asleep)
                result = sleep_tabs._start_wake(entry, pane, asleep, raw, run=tmux.run, cleanup_run=tmux.run,
                                                sleep=time.sleep, clock=time.monotonic,
                                                deadline=time.monotonic() + 5)
                shell_pid, start = result[2]
                self.assertTrue(sleep_tabs.restart_tab.wait_for(
                    lambda _: sleep_state.process_argv(shell_pid) == (shutil.which(name), '-l'),
                    time.sleep, timeout=5))
                self.assertIsNotNone(sleep_state.read_wake_shell(tmux.run, pane, shell_pid, start, raw, asleep))
                self.assertEqual(output.read_text().splitlines(), [str(working), f'--resume {THREAD}'])
                self.assertEqual(sibling_frame(), 'untouched draft')
                self.assertEqual(sleep_tabs.restart_tab._pane_format(tmux.run, pane, '#{pane_input_off}'), '0')


class SleepReadTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.fixture = FIXTURES / 'attention' / 'claude.jsonl'
        self.marker = sleep_state.marker('claude', THREAD, None, str(self.root), {'slept_at': 12345, 'freed_mb': 500})
        self.sleeping = dict(sleep_state.parse(self.marker), transcript=str(self.fixture))
        self.sleeping.pop('v')
        self.entry = dict(id='%4', agent='shell', writable=False, sleeping=self.sleeping, keep_awake=True,
                          tmux_session='$1', label='sleep test', cwd=str(self.root), pane_pid=200, pane_start='200')
        self.enterContext(patch.object(paths, 'CACHE', self.root))
        self.enterContext(patch.object(sleep_state, '_resume_reservations', {}))

    def request(self, path, body=None, *, method=None, **headers):
        handler = object.__new__(server.Handler)
        handler.path = path
        handler.command = method or ('POST' if body is not None else 'GET')
        payload = json.dumps(body).encode()
        handler.rfile = BytesIO(payload)
        handler.headers = {'Host': 'test.example', 'Origin': 'https://test.example', 'Content-Length': str(len(payload)),
                           'X-Codex-Mobile': '1', **headers}
        handler.respond = Mock()
        handler.deny = Mock(return_value=False)
        getattr(handler, {'DELETE': 'do_DELETE', 'POST': '_post_without_share',
                          'GET': '_get_without_share'}[handler.command])()
        return handler.respond.call_args.args

    def test_owner_check_finds_wake_root_missing_from_discovery(self):
        args = sleep_state.wake_argv('/bin/zsh', THREAD, 'codex')
        run = Mock(return_value=subprocess.CompletedProcess([], 0, '%4\t200\t0\t\n', ''))
        with patch.object(sleep_state, 'process_argv', return_value=args) as read_argv:
            with self.assertRaisesRegex(pane_transition.Conflict, sleep_state.WAKING_ELSEWHERE):
                sleep_state.check_thread_owner(THREAD, [], run=run)
        read_argv.assert_called_once_with(200)
        run.assert_called_once_with(
            [paths.TMUX, 'list-panes', '-a', '-F', '#{pane_id}\t#{pane_pid}\t#{pane_dead}\t#{@tether_sleep}'],
            check=True, capture_output=True, text=True, timeout=2)

    def test_owner_check_matches_only_exact_posix_and_legacy_wake_argv(self):
        run = Mock(return_value=subprocess.CompletedProcess([], 0, '%4\t200\t0\t\n', ''))
        for shell, launcher in (('/bin/dash', 'claude --resume'), ('/bin/sh', 'codex -p foundry resume')):
            tail = f'{launcher} {THREAD}; exec {shell} -l'
            for prefix in ('command cd "$TETHER_WAKE_FOLDER" && ', 'builtin cd "$TETHER_WAKE_FOLDER" && ', ''):
                with self.subTest(shell=shell, prefix=prefix):
                    args = (shell, '-l', '-i', '-c', prefix + tail)
                    with patch.object(sleep_state, 'process_argv', return_value=args):
                        with self.assertRaisesRegex(pane_transition.Conflict, sleep_state.WAKING_ELSEWHERE):
                            sleep_state.check_thread_owner(THREAD, [], run=run)
                    with patch.object(sleep_state, 'process_argv', return_value=(*args[:-1], args[-1] + ' ')):
                        sleep_state.check_thread_owner(THREAD, [], run=run)

    def test_owner_check_matches_fresh_sleep_marker_by_thread(self):
        run = Mock(return_value=subprocess.CompletedProcess([], 0, f'%4\t200\t1\t{self.marker}\n', ''))
        with patch.object(sleep_state, 'process_argv') as read_argv:
            with self.assertRaisesRegex(pane_transition.Conflict, 'asleep in another tab'):
                sleep_state.check_thread_owner(THREAD, [], run=run)
            sleep_state.check_thread_owner(OTHER, [], run=run)
        read_argv.assert_not_called()

    def test_owner_check_allows_a_missing_tmux_server(self):
        for stderr in ('no server running on /tmp/plain file.sock\n',
                       'error connecting to /tmp/missing.sock (No such file or directory)\n'):
            with self.subTest(stderr=stderr), patch.object(sleep_state, 'process_argv') as read_argv:
                run = Mock(side_effect=subprocess.CalledProcessError(1, 'tmux', output='', stderr=stderr))
                sleep_state.check_thread_owner(THREAD, [], run=run)
                run.assert_called_once()
                read_argv.assert_not_called()

    def test_owner_check_refuses_unreadable_panes(self):
        for result in (subprocess.TimeoutExpired('tmux', 2), OSError('cannot run tmux'),
                       subprocess.CompletedProcess([], 1, '', 'no server running'),
                       subprocess.CompletedProcess([], 1, '', 'error connecting to X (Permission denied)\n'),
                       subprocess.CompletedProcess([], 1, '', ''),
                       subprocess.CompletedProcess([], 1, '', 'no server running on /tmp/tmux.sock\nextra error\n'),
                       subprocess.CompletedProcess([], 0, 'garbage\n', ''),
                       subprocess.CompletedProcess([], 0, '%4\t200\t0\tgarbage\n', '')):
            with self.subTest(result=result):
                run = Mock(side_effect=[result])
                with self.assertRaisesRegex(pane_transition.Conflict, 'Tether could not check the other tabs'):
                    sleep_state.check_thread_owner(THREAD, [], run=run)

    def test_owner_check_skips_its_own_pane(self):
        run = Mock(return_value=subprocess.CompletedProcess([], 0, f'%4\t200\t0\t{self.marker}\n', ''))
        with patch.object(sleep_state, 'process_argv') as read_argv:
            sleep_state.check_thread_owner(THREAD, [self.entry], pane='%4', run=run)
        run.assert_called_once()
        read_argv.assert_not_called()

    def test_owner_check_replacement_requires_the_matching_reservation(self):
        def listing(pid, marker):
            return Mock(return_value=subprocess.CompletedProcess([], 0, f'%4\t{pid}\t0\t{marker}\n', ''))

        with patch.object(sleep_state, 'process_argv', return_value=()):
            sleep_state.check_thread_owner(THREAD, [self.entry], replacing=self.entry,
                                           wake_marker=self.marker, run=listing(200, self.marker))
            with self.assertRaisesRegex(pane_transition.Conflict, sleep_state.ASLEEP_ELSEWHERE):
                sleep_state.check_thread_owner(THREAD, [self.entry], replacing=self.entry,
                                               wake_marker=self.marker, run=listing(201, self.marker))
            live = dict(id='%4', agent='claude', thread=THREAD, registry='registry', pane_pid=200)
            with self.assertRaisesRegex(pane_transition.Conflict, sleep_state.ASLEEP_ELSEWHERE):
                sleep_state.check_thread_owner(THREAD, [live], replacing=live, run=listing(200, self.marker))

        args = sleep_state.wake_argv('/bin/zsh', THREAD, 'codex')
        with patch.object(sleep_state, 'process_argv', return_value=args), \
                self.assertRaisesRegex(pane_transition.Conflict, sleep_state.WAKING_ELSEWHERE):
            sleep_state.check_thread_owner(THREAD, [self.entry], replacing=self.entry,
                                           wake_marker=self.marker, run=listing(200, self.marker))

    def test_shell_resume_refuses_wake_root_missing_from_discovery(self):
        shell = dict(id='%5', agent='shell', writable=False)
        args = sleep_state.wake_argv('/bin/zsh', THREAD, 'codex')

        def list_panes(argv, **_kwargs):
            self.assertTrue(server.SEND_LOCK.locked())
            self.assertEqual(argv[1], 'list-panes')
            return subprocess.CompletedProcess(argv, 0, '%4\t200\t0\t\n', '')

        with patch.object(server, 'sessions', return_value=[shell]), \
                patch.object(server, '_resume_entries', return_value=[shell]), \
                patch.object(server.subprocess, 'run', side_effect=list_panes) as run, \
                patch.object(sleep_state, 'process_argv', return_value=args), \
                patch.object(server, 'shell_submit') as submit:
            request = dict(session='%5', mode='shell', message=f'codex resume {THREAD}')
            self.assertEqual(self.request('/mobile/api/message', request),
                             (409, {'error': sleep_state.WAKING_ELSEWHERE}))
        run.assert_called_once()
        submit.assert_not_called()

    def test_shell_log_cannot_resume_the_selected_tabs_chat(self):
        for agent, commands in (
            ('claude', (f'claude --print --resume {THREAD}', f'claude --print --resume={THREAD}')),
            ('codex', (f'codex exec resume {THREAD}', f'codex resume {THREAD}')),
        ):
            active = dict(id='%5', agent=agent, writable=True, thread=THREAD, registry='registry',
                          codex_binding='open', cwd=str(self.root))
            with patch.object(server, 'sessions', return_value=[active]), \
                    patch.object(server, '_resume_entries', return_value=[active]), \
                    patch.object(server.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')), \
                    patch.object(server, 'agent_folder', return_value=str(self.root)), \
                    patch.object(server.shell_log, 'current', return_value=str(self.root)), \
                    patch.object(server.shell_log, 'run') as shell_run:
                for command in commands:
                    with self.subTest(command=command):
                        status, reply = self.request('/mobile/api/shell',
                                                     dict(session='%5', thread=THREAD, command=command))
                        self.assertEqual((status, reply), (409, {'error': 'This chat already runs in tab %5.'}))
                with self.subTest(agent=agent):
                    shell_run.assert_not_called()

    @contextmanager
    def shell_resume_requests(self, run_command):
        entries = [dict(id=pane, agent='shell', writable=False, cwd=str(self.root)) for pane in ('%5', '%6')]
        entries.append(dict(id='%7', agent='claude', thread=OTHER, writable=True, registry='registry'))

        def list_panes(argv, **_kwargs):
            rows = ''.join(f"{entry['id']}\t{200 + i}\t0\t\n" for i, entry in enumerate(entries))
            return subprocess.CompletedProcess(argv, 0, rows, '')

        def discover(*_args, **_kwargs):
            sleep_state.observe_resume_owners(entries)
            return entries

        with patch.object(server, 'sessions', return_value=entries), \
                patch.object(server, 'discover', side_effect=discover), \
                patch.object(server.subprocess, 'run', side_effect=list_panes), \
                patch.object(sleep_state, 'process_argv', return_value=()), \
                patch.object(server, 'agent_folder', return_value=str(self.root)), \
                patch.object(server.shell_log, 'current', return_value=str(self.root)), \
                patch.object(server.shell_log, 'run', side_effect=run_command) as shell_run:
            yield entries, shell_run

    def test_shell_log_reserves_chat_until_the_command_finishes(self):
        error = (409, {'error': 'A shell command is already resuming this chat in tab %5.'})
        attempted = {}

        def run_command(pane, *_args):
            self.assertFalse(server.SEND_LOCK.locked())
            if pane == '%5':
                attempted['shell'] = self.request('/mobile/api/shell', resume_again)
                attempted['terminal'] = self.request('/mobile/api/message', dict(
                    session='%6', mode='shell', message=f'claude -r {THREAD}'))
                attempted['composer'] = self.request('/mobile/api/message', dict(
                    session='%7', thread=OTHER, message=f'/resume {THREAD}'))
                attempted['history'] = self.request('/mobile/api/resume', dict(agent='codex', id=THREAD, name='Resume test'))
                # Discovery can now show a tab that the command's initial check did not see.
                entries.append(dict(id='%8', agent='claude', thread=THREAD, registry='registry'))
                try:
                    attempted['restart'] = self.request('/mobile/api/restart-tab', dict(
                        pane='%8', session='work', project='', thread=THREAD))
                finally:
                    entries.pop()
                entries.append(self.entry)
                try:
                    attempted['wake'] = self.request(sleep_tabs.PATH, dict(action='wake', pane='%4', thread=THREAD))
                finally:
                    entries.pop()

        first = dict(session='%5', command=f'codex resume {THREAD}')
        resume_again = dict(session='%6', command=f'claude -r {THREAD.upper()}')
        with self.shell_resume_requests(run_command) as (entries, shell_run), \
                patch.object(sleep_state, 'pane_state', return_value=(200, False, self.marker)), \
                patch.object(sleep_state, 'is_placeholder', return_value=True), \
                patch.object(sleep_tabs.procinfo, 'start_ticks', return_value='200'), \
                patch.object(sleep_tabs, '_start_wake') as wake, \
                patch.object(sleep_tabs, '_finish_wake', return_value={'state': 'awake'}), \
                patch.object(server, 'shell_submit') as terminal, \
                patch.object(server, 'terminal_submit') as composer, \
                patch.object(server, 'live_status', return_value={'state': 'Idle'}), \
                patch.object(server.continuations, 'prepare', side_effect=lambda _entry, message: (message, None)), \
                patch.object(server.history, 'find_chat', return_value=None) as find_chat, \
                patch.object(server, 'task_user_delivery'), patch.object(server.attention.STORE, 'clear'), \
                patch.object(server, 'forget_tab_state'):
            self.assertEqual(self.request('/mobile/api/shell', first)[0], 200)
            self.assertEqual(attempted, dict.fromkeys(('shell', 'terminal', 'composer', 'history', 'restart', 'wake'), error))
            wake.assert_not_called()
            terminal.assert_not_called()
            composer.assert_not_called()
            find_chat.assert_not_called()
            self.assertEqual(shell_run.call_count, 1)
            self.assertEqual(self.request('/mobile/api/shell', resume_again)[0], 200)
            self.assertEqual(shell_run.call_count, 2)

    def test_terminal_resume_reserves_the_chat_before_discovery_binds_it(self):
        with self.shell_resume_requests(None) as (entries, shell_run), patch.object(server, 'shell_submit') as submit:
            launch = dict(session='%5', mode='shell', message=f'claude -r {THREAD}')
            route = '/mobile/api/shell'
            same = dict(session='%6', command=f'claude -r {THREAD}')
            other = dict(session='%6', command='codex resume 00000000-0000-0000-0000-000000000003')
            self.assertEqual(self.request('/mobile/api/message', launch)[0], 200)
            self.assertEqual(self.request(route, same),
                             (409, {'error': 'A shell command is already resuming this chat in tab %5.'}))
            self.assertEqual(self.request(route, other)[0], 200)
            entries[0] = dict(entries[0], agent='claude', thread=THREAD, registry='registry')
            self.assertEqual(self.request(route, same), (409, {'error': 'This chat already runs in tab %5.'}))
            entries.pop(0)
            self.assertEqual(self.request(route, same)[0], 200)
            submit.assert_called_once()
            self.assertEqual(shell_run.call_count, 2)

    def test_terminal_resume_reservation_releases_on_failure_or_expiry(self):
        launch = dict(session='%5', mode='shell', message=f'claude -r {THREAD}')
        again = dict(session='%6', command=f'claude -r {THREAD}')
        with self.shell_resume_requests(None), patch.object(server, 'shell_submit') as submit, \
                patch.object(sleep_state, 'monotonic', return_value=100) as clock:
            submit.side_effect = RuntimeError('The shell input changed.')
            self.assertEqual(self.request('/mobile/api/message', launch)[0], 503)
            self.assertEqual(self.request('/mobile/api/shell', again)[0], 200)
            submit.side_effect = None
            self.assertEqual(self.request('/mobile/api/message', launch)[0], 200)
            clock.return_value = 109.999
            self.assertEqual(self.request('/mobile/api/shell', again)[0], 409)
            clock.return_value = 110
            self.assertEqual(self.request('/mobile/api/shell', again)[0], 200)

    def test_history_resume_reserves_a_new_pane_before_discovery_binds_it(self):
        entries = [dict(id='%5', agent='shell', cwd=str(self.root))]
        tmux = FakeTmux()
        tmux.add(dict(entries[0], label='work', position='0.0', tmux_session='$1'))
        with patch.object(server, 'sessions', return_value=entries), \
                patch.object(server, '_resume_entries', return_value=entries), \
                patch.object(server.subprocess, 'run', side_effect=tmux), \
                patch.object(server.history, 'find_chat', return_value=dict(id=THREAD, cwd=str(self.root))), \
                patch.object(sleep_state, 'process_argv', return_value=()), \
                patch.object(server.shell_log, 'run') as shell_run:
            status, opened = self.request('/mobile/api/resume', dict(id=THREAD, name='new'))
            self.assertEqual(status, 201)
            self.assertEqual(self.request('/mobile/api/shell', dict(session='%5', command=f'claude -r {THREAD}')),
                             (409, {'error': 'A shell command is already resuming this chat in tab ' + opened['pane'] + '.'}))
            shell_run.assert_not_called()

    def test_history_reopens_after_the_launch_pane_closes_or_dies(self):
        for disposition in ('live', 'closed', 'dead'):
            with self.subTest(disposition=disposition), patch.object(sleep_state, '_resume_reservations', {}):
                tmux = FakeTmux()
                tmux.lose()
                with patch.object(server, 'sessions', return_value=[]), \
                        patch.object(server.subprocess, 'run', side_effect=tmux), \
                        patch.object(server.history, 'find_chat', return_value=dict(id=THREAD, cwd=str(self.root))):
                    route = '/mobile/api/resume'
                    status, opened = self.request(route, dict(id=THREAD, name='first'))
                    self.assertEqual(status, 201)
                    pane = opened['pane']
                    if disposition == 'closed':
                        tmux.lose()
                    elif disposition == 'dead':
                        tmux.panes[pane]['pane_dead'] = '1'
                    tmux.calls.clear()
                    status, reply = self.request(route, dict(id=THREAD, name='second'))
                    created = [args for args in tmux.calls if args[1] == 'new-session']
                    if disposition == 'live':
                        self.assertEqual((status, reply), (
                            409, {'error': f'A shell command is already resuming this chat in tab {pane}.'}))
                        self.assertEqual(created, [])
                    else:
                        self.assertEqual(status, 201, reply)
                        self.assertNotEqual(reply['pane'], pane)
                        self.assertEqual(len(created), 1)

    def test_resume_reservation_ignores_a_discovery_snapshot_from_before_the_send(self):
        owner = dict(id='%5', agent='claude', thread=THREAD, registry='registry')
        with patch.object(sleep_state, 'monotonic', return_value=100):
            run = Mock(return_value=subprocess.CompletedProcess([], 0, '%5\t200\t0\t\n', ''))
            with sleep_state.reserve_resumes((THREAD,), '%5', run=run, pending=True):
                pass
            sleep_state.observe_resume_owners([owner], observed_at=99)
            with self.assertRaisesRegex(pane_transition.Conflict, 'already resuming'):
                with sleep_state.reserve_resumes((THREAD,), '%6', run=run):
                    self.fail('An earlier discovery removed the reservation')
            sleep_state.observe_resume_owners([owner], observed_at=101)
            with sleep_state.reserve_resumes((THREAD,), '%6', run=run):
                pass

    def test_shell_log_reservation_allows_other_chats_and_releases_on_error(self):
        unrelated = dict(session='%6', command='codex resume 00000000-0000-0000-0000-000000000003')
        same = dict(session='%6', command=f'codex resume {THREAD}')
        second_target = dict(session='%6', command='claude -r 00000000-0000-0000-0000-000000000004')
        attempted = {}

        def run_command(pane, *_args):
            if pane == '%5':
                attempted['unrelated'] = self.request('/mobile/api/shell', unrelated)
                attempted['same'] = self.request('/mobile/api/shell', same)
                attempted['second_target'] = self.request('/mobile/api/shell', second_target)
                raise ValueError('The shell command failed before launch.')

        with self.shell_resume_requests(run_command) as (_, shell_run):
            first = dict(session='%5', command=f"codex resume {THREAD}; {second_target['command']}")
            self.assertEqual(self.request('/mobile/api/shell', first), (400, {'error': 'The shell command failed before launch.'}))
            self.assertEqual(attempted['unrelated'][0], 200)
            for key in ('same', 'second_target'):
                self.assertEqual(attempted[key], (409, {'error': 'A shell command is already resuming this chat in tab %5.'}))
            self.assertEqual(shell_run.call_count, 2)
            self.assertEqual(self.request('/mobile/api/shell', same)[0], 200)
            self.assertEqual(self.request('/mobile/api/shell', dict(session='%6', command=first['command']))[0], 200)

    def test_agent_composer_can_resume_an_unowned_chat_or_its_own_chat(self):
        active = dict(id='%5', agent='claude', writable=True, thread=THREAD, registry='registry')
        with patch.object(server, 'sessions', return_value=[active]), \
                patch.object(server, '_resume_entries', return_value=[active]), \
                patch.object(server.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '%5\t200\t0\t\n', '')), \
                patch.object(sleep_state, 'process_argv', return_value=()), \
                patch.object(server, 'live_status', return_value={'state': 'Idle'}), \
                patch.object(server.continuations, 'prepare', side_effect=lambda _entry, text: (text, None)), \
                patch.object(server, 'task_user_delivery'), patch.object(server.attention.STORE, 'clear'), \
                patch.object(server, 'terminal_submit') as send:
            for target in (OTHER, THREAD):
                with self.subTest(target=target):
                    message = f'/resume {target}'
                    self.assertEqual(self.request('/mobile/api/message', dict(session='%5', thread=THREAD,
                                                                              message=message))[0], 200)
                    send.assert_called_with(active, message)
            self.assertEqual(send.call_count, 2)

    def test_shell_routes_allow_agent_names_in_ordinary_arguments(self):
        shell = dict(id='%5', agent='shell', writable=False, cwd=str(self.root))
        listing = subprocess.CompletedProcess([], 0, '%5\t200\t0\t\n', '')
        active = dict(id='%4', agent='claude', thread=THREAD, registry='registry')
        entries = [shell, active]
        allowed = (
            f"""printf '%s\\n' "codex chat {THREAD}" """.strip(),
            f'git log --grep=codex {THREAD}', f'echo claude -r {THREAD}', f'rg codex {THREAD} file',
            f'grep -e claude file-{THREAD}', f'cat claude {THREAD}', f'echo then claude {THREAD}',
            f'''echo ";" claude {THREAD}''', f"""sh -c 'echo claude -r {THREAD}'""",
            f'''printf "%s" "claude {THREAD}" > out''',
            f"""bash -lc 'echo "$USER" codex {THREAD}'""",
            rf'''echo "\$(codex resume {THREAD})"''',
            """sh -c 'zsh -c "echo codex"'""",
        )
        refused = (
            (f'bash -c "claude -r {THREAD}"', 'This chat already runs in tab %4.'),
            (f'eval "codex resume {THREAD}"', terminal_input.UNVERIFIED_RESUME),
            (f"""zsh <<< 'codex resume {THREAD}'""", terminal_input.UNVERIFIED_RESUME),
            (f"""env -S 'claude -r {THREAD}'""", terminal_input.UNVERIFIED_RESUME),
            (f"""CODE='claude -r {THREAD}'; bash -c "$CODE" """.strip(), terminal_input.UNVERIFIED_RESUME),
            (f"""AGENT=codex; "$AGENT" resume {THREAD}""", terminal_input.UNVERIFIED_RESUME),
            (rf'''echo "\\$(codex resume {THREAD})"''', terminal_input.UNVERIFIED_RESUME),
            (rf'''bash -c "echo \"\$(codex resume {THREAD})\""''', terminal_input.UNVERIFIED_RESUME),
        )
        with patch.object(server, 'sessions', return_value=entries), \
                patch.object(server, '_resume_entries', return_value=entries), \
                patch.object(server, 'fresh_sessions', return_value=entries), \
                patch.object(server.subprocess, 'run', return_value=listing), \
                patch.object(server, 'agent_folder', return_value=str(self.root)), \
                patch.object(server.shell_log, 'current', return_value=str(self.root)), \
                patch.object(server.shell_log, 'run') as shell_run, \
                patch.object(server, 'shell_submit') as shell_submit:
            for route, key, send in (('shell', 'command', shell_run), ('message', 'message', shell_submit)):
                for command in allowed:
                    with self.subTest(route=route, command=command):
                        self.assertEqual(self.request('/mobile/api/' + route,
                                                     {'session': '%5', 'mode': 'shell', key: command})[0], 200)
                for command, error in refused:
                    with self.subTest(route=route, command=command):
                        self.assertEqual(self.request('/mobile/api/' + route,
                                                     {'session': '%5', 'mode': 'shell', key: command}),
                                         (409, {'error': error}))
                with self.subTest(route=route):
                    self.assertEqual(send.call_count, len(allowed))

    def test_shell_resume_checks_all_uuid_words_against_wake(self):
        shell = dict(id='%5', agent='shell', writable=False, cwd=str(self.root))
        args = sleep_state.wake_argv('/bin/zsh', THREAD, 'codex')
        listing = subprocess.CompletedProcess([], 0, '%4\t200\t0\t\n', '')
        with patch.object(server, 'sessions', return_value=[shell]), \
                patch.object(server, '_resume_entries', return_value=[shell]), \
                patch.object(server, 'fresh_sessions', return_value=[shell]), \
                patch.object(server.subprocess, 'run', return_value=listing), \
                patch.object(sleep_state, 'process_argv', return_value=args), \
                patch.object(server, 'shell_submit') as submit, patch.object(server.shell_log, 'run') as shell_run:
            for command in (
                f'codex -p foundry resume {THREAD}', f'claude --model sonnet --resume {THREAD}',
                f'cd /x && codex -m m resume {THREAD}', f'/usr/local/bin/claude -r {THREAD}',
                f'FOO=1 claude --resume={THREAD}', f'env FOO=1 command nohup time exec claude --opt={THREAD}',
                f'pwd\nclaude {THREAD}', f'pwd | codex {THREAD}', f'false || claude {THREAD}',
                f'pwd & claude {THREAD}', f'pwd; claude {THREAD}', f'codex {OTHER} --option={THREAD}',
                f'co"dex" {THREAD}',
            ):
                with self.subTest(command=command):
                    request = dict(session='%5', mode='shell', message=command)
                    self.assertEqual(self.request('/mobile/api/message', request),
                                     (409, {'error': sleep_state.WAKING_ELSEWHERE}))
            for command in (f'claude --resume "{THREAD}', f'echo $(claude -r {THREAD})',
                            f'echo `codex resume {THREAD}`'):
                with self.subTest(command=command):
                    status, body = self.request('/mobile/api/message', dict(session='%5', mode='shell', message=command))
                    self.assertEqual(status, 409)
                    self.assertIn('could not verify', body['error'])
            self.assertEqual(self.request('/mobile/api/shell', dict(session='%5', command=f'claude --model sonnet -r {THREAD}')),
                             (409, {'error': sleep_state.WAKING_ELSEWHERE}))
            shell_run.assert_not_called()
            submit.assert_not_called()
            for command in (f'echo {THREAD}', f'git log {THREAD}', 'ls claude-notes'):
                with self.subTest(command=command):
                    status, _ = self.request('/mobile/api/message', dict(session='%5', mode='shell', message=command))
                    self.assertEqual(status, 200)
            self.assertEqual(submit.call_count, 3)

    def test_compound_shell_resumes_check_ownership_in_both_routes(self):
        shell = dict(id='%5', agent='shell', writable=False, cwd=str(self.root))
        args = sleep_state.wake_argv('/bin/zsh', THREAD, 'codex')
        listing = subprocess.CompletedProcess([], 0, '%4\t200\t0\t\n', '')
        commands = (
            (f'if true; then codex -p foundry resume {THREAD}; fi', sleep_state.WAKING_ELSEWHERE),
            (f'{{ claude -r {THREAD}; }}', sleep_state.WAKING_ELSEWHERE),
            (f'while true; do claude --resume {THREAD}; done', sleep_state.WAKING_ELSEWHERE),
            (f'for x in 1; do codex resume {THREAD}; done', sleep_state.WAKING_ELSEWHERE),
            (f'( claude -r {THREAD} )', sleep_state.WAKING_ELSEWHERE),
            (f'f() {{ codex resume {THREAD}; }}; f', sleep_state.WAKING_ELSEWHERE),
            (f'case a in a) claude -r {THREAD};; esac', sleep_state.WAKING_ELSEWHERE),
            (f'xargs claude -r <<< {THREAD}', terminal_input.UNVERIFIED_RESUME),
            (f"xargs claude -r <<<'{THREAD}'", terminal_input.UNVERIFIED_RESUME),
            (f'echo {THREAD} | xargs claude -r', terminal_input.UNVERIFIED_RESUME),
            (f"sh -c 'claude -r {THREAD}'", sleep_state.WAKING_ELSEWHERE),
            (f"claude --resume='{THREAD} extra'", terminal_input.UNVERIFIED_RESUME),
            (f"coproc time ! wrapper '/opt tools/codex' --option={THREAD}", sleep_state.WAKING_ELSEWHERE),
            (f"claude --name 'if' -r {THREAD}", sleep_state.WAKING_ELSEWHERE),
            (f'echo $(claude -r {THREAD})', terminal_input.UNVERIFIED_RESUME),
            (f'codex resume "{THREAD}', terminal_input.UNVERIFIED_RESUME),
        )
        with patch.object(server, 'sessions', return_value=[shell]), \
                patch.object(server, '_resume_entries', return_value=[shell]), \
                patch.object(server, 'fresh_sessions', return_value=[shell]), \
                patch.object(server.subprocess, 'run', return_value=listing), \
                patch.object(sleep_state, 'process_argv', return_value=args), \
                patch.object(server, 'shell_submit') as submit, \
                patch.object(server.shell_log, 'run') as shell_run, \
                patch.object(server.shell_log, 'current', return_value=str(self.root)), \
                patch.object(server, 'agent_folder', return_value=str(self.root)):
            for path, key in (('/mobile/api/message', 'message'), ('/mobile/api/shell', 'command')):
                for command, error in commands:
                    with self.subTest(path=path, command=command):
                        body = {'session': '%5', 'mode': 'shell', key: command}
                        self.assertEqual(self.request(path, body), (409, {'error': error}))
            submit.assert_not_called()
            shell_run.assert_not_called()
            for path, key in (('/mobile/api/message', 'message'), ('/mobile/api/shell', 'command')):
                for command in (f'echo {THREAD}', f'git log {THREAD}', 'ls claude-notes'):
                    with self.subTest(path=path, command=command):
                        body = {'session': '%5', 'mode': 'shell', key: command}
                        self.assertEqual(self.request(path, body)[0], 200)
            self.assertEqual(submit.call_count, 3)
            self.assertEqual(shell_run.call_count, 3)

    def test_shell_routes_require_literal_resume_targets(self):
        shell = dict(id='%5', agent='shell', writable=False, cwd=str(self.root))
        listing = subprocess.CompletedProcess([], 0, '%5\t200\t0\t\n', '')
        commands = (
            'claude --resume "$(cat id)"', 'claude --resume $ID',
            'codex resume $(cat id)', 'codex resume `cat id`',
            'claude --resume="${ID}"', 'codex resume "${ID}"',
            f'sh -c \'claude -r "$ID" --name {OTHER}\'',
            f'codex resume --model {OTHER}', 'claude --resume some-name',
            'claude -pr "$ID"', f'codex resume {OTHER} "$FLAG"',
            'claude $OPTS', 'codex $OPTS', 'codex exec $OPTS', 'claude $(cat opts)',
            f'claude -r={OTHER}', f'codex resume --image image.png {OTHER}',
            'echo "$(codex resume $ID)"', 'echo $(claude --continue)',
        )
        with patch.object(server, 'sessions', return_value=[shell]), \
                patch.object(server, '_resume_entries', return_value=[shell]), \
                patch.object(server, 'fresh_sessions', return_value=[shell]), \
                patch.object(server.subprocess, 'run', return_value=listing), \
                patch.object(sleep_state, 'process_argv', return_value=()), \
                patch.object(server, 'agent_folder', return_value=str(self.root)), \
                patch.object(server.shell_log, 'current', return_value=str(self.root)), \
                patch.object(server, 'shell_submit') as submit, \
                patch.object(server.shell_log, 'run') as shell_run:
            for path, key, send in (('/mobile/api/message', 'message', submit), ('/mobile/api/shell', 'command', shell_run)):
                for command in commands:
                    with self.subTest(path=path, command=command):
                        body = {'session': '%5', 'mode': 'shell', key: command}
                        self.assertEqual(self.request(path, body), (409, {'error': terminal_input.UNVERIFIED_RESUME}))
                send.assert_not_called()
                allowed = (
                    f"bash -c 'claude --resume {OTHER}'", f"bash -c 'codex resume {OTHER}'", f'claude -pr{OTHER}',
                    'printf "%s" "codex resume $ID"', 'git log --grep="claude --resume"',
                    'printf "%s" "claude --resume" $(date)', 'printf "%s" "$(printf \'codex resume\')"',
                    'claude --print -- "$PROMPT"', f'codex resume {OTHER} -- "$PROMPT"',
                )
                for command in allowed:
                    with self.subTest(path=path, command=command):
                        # These cases test syntax independently of a previous command's startup.
                        with patch.object(sleep_state, '_resume_reservations', {}):
                            self.assertEqual(self.request(path, {'session': '%5', 'mode': 'shell', key: command})[0], 200)
                self.assertEqual(send.call_count, len(allowed))

    def test_shell_routes_refuse_latest_chat_after_nested_folder_changes(self):
        shell = dict(id='%5', agent='shell', writable=False, cwd=str(self.root))
        listing = subprocess.CompletedProcess([], 0, '%5\t200\t0\t\n', '')
        chats = [dict(agent=agent, id=target, cwd=str(self.root), time='2026-11-25T09:00:00Z')
                 for agent, target in (('claude', THREAD), ('codex', OTHER))]
        commands = (
            "sh -c 'cd /x && claude --continue'", "bash -c 'cd /x; codex resume --last'",
            "bash -c 'pushd /x; claude -c'", "bash -c 'popd; codex resume --last'",
            "bash -c 'codex -C/x resume --last'", "bash -c 'codex --cd=/x resume --last'",
            "sh -c 'env -C /x bash -c \"claude --continue\"'", 'cd /x; bash -c "sh -c \'codex resume --last\'"',
            'bash -c "sh -c \'cd /x; claude --continue\'"',
            "bash -c 'codex -C /x; claude --continue'", "cd /x && claude -cp",
            f"codex -C /x exec resume --last {OTHER} prompt",
        )
        with patch.object(server, 'sessions', return_value=[shell]), \
                patch.object(server, '_resume_entries', return_value=[shell]), \
                patch.object(server, 'fresh_sessions', return_value=[shell]), \
                patch.object(server.history, 'all_chats', return_value=chats) as recent, \
                patch.object(server.subprocess, 'run', return_value=listing), \
                patch.object(sleep_state, 'process_argv', return_value=()), \
                patch.object(server, 'agent_folder', return_value=str(self.root)), \
                patch.object(server.shell_log, 'current', return_value=str(self.root)), \
                patch.object(server, 'shell_submit') as submit, \
                patch.object(server.shell_log, 'run') as shell_run:
            for path, key in (('/mobile/api/message', 'message'), ('/mobile/api/shell', 'command')):
                for command in commands:
                    with self.subTest(path=path, command=command):
                        body = {'session': '%5', 'mode': 'shell', key: command}
                        self.assertEqual(self.request(path, body), (409, {'error':
                            'Tether could not verify the folder for the latest chat. Specify a chat id.'}))
            recent.assert_not_called()
            submit.assert_not_called()
            shell_run.assert_not_called()

    def test_compound_shell_latest_resumes_require_a_known_folder(self):
        for agent, command in (('claude', 'if true; then wrapper claude --continue; fi'),
                               ('codex', '{ wrapper codex -p foundry resume --last; }'),
                               ('claude', 'until true; do wrapper claude -c; done')):
            with self.subTest(command=command):
                self.assertEqual(terminal_input.resume_targets(command, shell=True), ((), (agent,)))
        for command in ('if true; then cd /elsewhere; fi; wrapper claude -c',
                        'env -C /elsewhere wrapper codex resume --last',
                        'wrapper codex -C /elsewhere resume --last'):
            with self.subTest(command=command):
                with self.assertRaisesRegex(terminal_input.ResumeSyntaxError, 'could not verify the folder'):
                    terminal_input.resume_targets(command, shell=True)

    def test_shell_routes_refuse_implicit_resumes_with_the_latest_id_in_the_folder(self):
        commands = (('claude --continue', f'claude --resume {THREAD}'),
                    ('claude --model sonnet -c', f'claude --resume {THREAD}'),
                    ('codex -p foundry resume --last', f'codex resume {THREAD}'),
                    ('codex exec resume --last', f'codex exec resume {THREAD}'))
        with self.shell_resume_requests(None) as (_, shell_run), patch.object(server, 'shell_submit') as submit:
            for command, literal in commands:
                agent = command.split()[0]
                chats = [dict(agent=agent, id=OTHER, cwd=str(self.root / 'other'), time='2026-11-25T10:00:00Z'),
                         dict(agent=agent, id=THREAD, cwd=str(self.root), time='2026-11-25T09:00:00Z')]
                with patch.object(server.history, 'all_chats', return_value=chats):
                    for path, key in (('message', 'message'), ('shell', 'command')):
                        with self.subTest(command=command, path=path):
                            status, body = self.request('/mobile/api/' + path,
                                                        {'session': '%5', 'mode': 'shell', key: command})
                            self.assertEqual((status, body), (409, {'error': f'Use {literal} for the latest chat here.'}))
            submit.assert_not_called()
            shell_run.assert_not_called()

    def test_resume_routes_recheck_chat_binding_after_acquiring_send_lock(self):
        before = dict(id='%5', agent='codex', writable=True, thread=OTHER, cwd=str(self.root),
                      pane_pid=100, pane_start='1000', owner_pid=101, process_start='1010')
        after = dict(before, thread='00000000-0000-0000-0000-000000000003')
        shell_before = dict(id='%5', agent='shell', writable=False, cwd=str(self.root), pane_pid=100, pane_start='1000')

        def entries(**_kwargs):  # server.sessions(allow_stale=..., refresh=...)
            self.assertFalse(server.SEND_LOCK.locked())
            return [selected]

        def locked_entries(*_args, **_kwargs):
            self.assertTrue(server.SEND_LOCK.locked())
            return [after]

        with patch.object(server, 'sessions', side_effect=entries), \
                patch.object(server, 'SESSIONS_LATEST', [0, []]), \
                patch.object(server, 'discover', side_effect=locked_entries) as discover, \
                patch.object(server, 'agent_folder', return_value=str(self.root)), \
                patch.object(server, 'live_status', return_value={'state': 'Idle'}), patch.object(server, 'capture'), \
                patch.object(server.terminal_replies, 'record'), patch.object(server.subprocess, 'run'), \
                patch.object(server.continuations, 'prepare', side_effect=lambda _entry, text: (text, None)), \
                patch.object(server.shell_log, 'folder_note', return_value=''), \
                patch.object(sleep_state, 'check_thread_owner'), patch.object(server, 'task_user_delivery'), \
                patch.object(server.shell_log, 'run') as shell_run, patch.object(server, 'shell_submit') as shell_submit, \
                patch.object(server, 'terminal_submit') as terminal_submit:
            for route, fields, send, selected in (
                ('shell', {'command': f'codex resume {THREAD}'}, shell_run, before),
                ('message', {'mode': 'shell', 'message': f'codex resume {THREAD}'}, shell_submit, shell_before),
                ('message', {'message': f'/resume {THREAD}'}, terminal_submit, before),
            ):
                with self.subTest(route=route, fields=fields):
                    send.reset_mock()
                    discover.reset_mock()
                    status, _ = self.request('/mobile/api/' + route, dict(session='%5', thread=selected.get('thread'), **fields))
                    self.assertEqual((status, send.call_count, discover.call_count), (409, 0, 1))

    def test_plain_terminal_writes_do_not_discover_under_the_send_lock(self):
        entry = dict(id='%5', agent='claude', writable=True, thread=OTHER)
        lock_states = []

        def discover_entries(*_args, **_kwargs):
            lock_states.append(server.SEND_LOCK.locked())
            return [entry]

        with patch.object(server, 'SESSIONS_CACHE', [float('-inf'), []]), \
                patch.object(server, 'SESSIONS_LATEST', [0, []]), \
                patch.object(server, 'SESSIONS_GENERATION', [0]), \
                patch.object(server, 'discover', side_effect=discover_entries) as discover, \
                patch.object(server.window_size, 'apply'), patch.object(server, 'verify'), \
                patch.object(server.subprocess, 'run') as run, patch.object(server, 'type_text') as type_text, \
                patch.object(server, 'menu_choose') as menu_choose, patch.object(server.attention.STORE, 'clear'), \
                patch.object(server, 'verify_screen_key'):
            for route, fields, write in (
                ('key', {'key': 'Up', 'screenPrompt': 'a' * 64}, run),  # B695: a Claude key names the card it answers
                ('type', {'text': 'draft', 'login_url': 'https://claude.example/code'}, type_text),  # B695: Claude types only a sign-in code
                ('menu', {'choice': 1, 'revision': 'a' * 64}, menu_choose),
            ):
                with self.subTest(route=route):
                    server.forget_sessions()  # Require one discovery for each uncached selection.
                    discover.reset_mock()
                    lock_states.clear()
                    status, _ = self.request('/mobile/api/' + route, dict(session='%5', thread=OTHER, **fields))
                    self.assertEqual(status, 200)
                    write.assert_called_once()
                    self.assertEqual((discover.call_count, lock_states), (1, [False]))

    def test_plain_shell_writes_do_not_discover_under_the_send_lock(self):
        shell = dict(id='%5', agent='shell', writable=False, cwd=str(self.root))
        locked = []

        def discover_entries(*_args, **_kwargs):
            locked.append(server.SEND_LOCK.locked())
            return [shell]

        with patch.object(server, 'SESSIONS_CACHE', [float('-inf'), []]), \
                patch.object(server, 'SESSIONS_LATEST', [0, []]), \
                patch.object(server, 'SESSIONS_GENERATION', [0]), \
                patch.object(server, 'discover', side_effect=discover_entries) as discover, \
                patch.object(server.window_size, 'apply'), patch.object(server, 'agent_folder', return_value=str(self.root)), \
                patch.object(server, 'shell_submit') as shell_submit, patch.object(server.shell_log, 'run') as shell_run, \
                patch.object(server.shell_log, 'current', return_value=str(self.root)):
            # Selection never discovers under SEND_LOCK. A shell-mode message then rechecks its own pane under the
            # lock (main's hold guard, 52415f30): the pane may have started an agent while the request waited.
            for route, fields, write, expected in (
                ('shell', {'command': 'pwd'}, shell_run, [False]),
                ('message', {'mode': 'shell', 'message': 'pwd'}, shell_submit, [False, True]),
            ):
                with self.subTest(route=route):
                    server.forget_sessions()
                    discover.reset_mock()
                    locked.clear()
                    self.assertEqual(self.request('/mobile/api/' + route, dict(session='%5', **fields))[0], 200)
                    write.assert_called_once()
                    self.assertEqual(locked, expected)

    def test_discovery_exposes_valid_sleep_markers_even_when_wake_cannot_write(self):
        home = self.root / 'claude'
        project = home / 'projects' / '-project'
        project.mkdir(parents=True)
        chat = project / (THREAD + '.jsonl')
        shutil.copyfile(self.fixture, chat)
        listing = '%4\t$1\tsleep test\t1.0\t200\t/real\t0\tName\tmoon\t\t\t\t\t0\t@tether_sleep:\t1\t1'
        with patch.object(paths, 'CLAUDE', home), patch.object(agents.procinfo, 'table', return_value={200: (1, 'python')}), \
                patch.object(agents, 'process_start', return_value='200'), \
                patch.object(agents, 'claude_registries', return_value=[]), \
                patch.object(agents.procinfo, 'argv') as argv:
            for args, marker, found in (
                    ([os.fsencode(sys.executable), os.fsencode(sleep_state.PLACEHOLDER)], self.marker, True),
                    ([b'/bin/zsh', b'-c', os.fsencode(sleep_state.PLACEHOLDER)], self.marker, True),
                    ([os.fsencode(sys.executable), os.fsencode(sleep_state.PLACEHOLDER)],
                     json.dumps(dict(json.loads(self.marker), transcript='/forged.jsonl')), False)):
                with self.subTest(args=args, marker=marker):
                    argv.return_value = args
                    run = Mock(side_effect=[subprocess.CompletedProcess([], 0, listing, ''),
                                            subprocess.CompletedProcess([], 0, '200\t0\t' + marker, ''),
                                            subprocess.CompletedProcess([], 0, '\n', '')])  # No Wake shell record.
                    entry, = agents.discover({}, run, repair_zoom=False)
                    self.assertEqual((entry['agent'], entry['writable']), ('shell', False))
                    self.assertNotIn('thread', entry)
                    self.assertTrue(entry['keep_awake'])
                    self.assertEqual('sleeping' in entry, found)
                    if found:
                        self.assertEqual(entry['sleeping']['transcript'], str(chat))

    def test_marker_schema_refuses_bool_numbers_unsafe_profile_cwd_and_duplicate_keys(self):
        descriptor = json.loads(self.marker)
        for fields in ({'v': True}, {'v': 2}, {'agent': 'shell'}, {'thread': 'broken'},
                       {'cwd': 'relative'}, {'cwd': '/tmp/\0x'}, {'profile': 'p;pwd'},
                       {'freed_mb': True}, {'freed_mb': -1}, {'slept_at': float('inf')},
                       {'command': 'claude --resume'}, {'slept_at': '12345'}):
            with self.subTest(fields=fields):
                self.assertIsNone(sleep_state.parse(json.dumps(descriptor | fields)))
        self.assertIsNone(sleep_state.parse(self.marker[:-1] + ',"v":1}'))

    def test_codex_transcript_comes_from_index_and_resolves_under_sessions(self):
        codex = self.root / 'codex'
        sessions = codex / 'sessions'
        sessions.mkdir(parents=True)
        rollout = sessions / ('rollout-2026-11-25-' + THREAD + '.jsonl')
        shutil.copyfile(FIXTURES / 'attention' / 'codex.jsonl', rollout)
        marker = dict(self.sleeping, agent='codex')
        with sqlite3.connect(':memory:') as db, patch.object(paths, 'CODEX', codex):
            db.execute('CREATE TABLE threads (id TEXT, rollout_path TEXT)')
            db.execute('INSERT INTO threads VALUES (?,?)', (THREAD, str(rollout)))
            self.assertEqual(agents.sleeping_transcript(marker, db), str(rollout))
            self.assertEqual(agents.sleeping_transcript(dict(marker, thread=OTHER), db), '')
            outside = self.root / rollout.name
            outside.touch()
            db.execute('UPDATE threads SET rollout_path=?', (str(outside),))
            self.assertEqual(agents.sleeping_transcript(marker, db), '')

    def test_session_row_only_exposes_public_fields_and_finds_brief(self):
        brief = {'text': 'Saved brief'}
        with patch.object(server.tab_brief.STORE, 'get', return_value=brief) as load, \
                patch.object(server.tab_brief, 'public', side_effect=lambda value: value), \
                patch.object(server, 'shared_status', side_effect=AssertionError('no live status')):
            row = server.session_row(self.entry)
        self.assertEqual(row['brief'], brief)
        self.assertFalse(row['writable'])
        self.assertTrue(row['keep_awake'])
        self.assertIsNone(row['thread'])
        self.assertEqual(set(row['sleeping']), set(sleep_state.PUBLIC_FIELDS))
        load.assert_called_once_with(THREAD)

    def test_chat_and_search_parse_claude_and_codex_without_a_screen(self):
        for agent, fixture in (('claude', self.fixture), ('codex', FIXTURES / 'attention' / 'codex.jsonl')):
            with self.subTest(agent=agent), patch.object(server, 'capture', side_effect=AssertionError('no screen')), \
                    patch.object(server, 'shell_snapshot', side_effect=AssertionError('no shell view')), \
                    patch.object(server, 'live_status', side_effect=AssertionError('no live status')):
                entry = dict(self.entry, sleeping=dict(self.sleeping, agent=agent, transcript=str(fixture)))
                payload = server.chat_payload(entry, shell_mode=True)
                self.assertEqual((payload['agent'], payload['thread'], payload['state']), (agent, THREAD, 'Sleeping'))
                self.assertTrue(payload['messages'])
                self.assertFalse(payload['writable'])
                self.assertFalse(payload['busy'])
                word = next(m['text'].split()[0] for m in payload['messages'] if m.get('text') and m['text'].split())
                result = server.search_payload(entry, word, shell_mode=True)
                self.assertGreater(result['total'], 0)
                self.assertEqual(result['sleeping']['thread'], THREAD)

    def test_sleeping_stream_reads_the_transcript_without_a_screen(self):
        handler = object.__new__(server.Handler)
        handler.headers = {}
        handler.wfile = BytesIO()
        handler.send_response, handler.send_header, handler.end_headers = Mock(), Mock(), Mock()
        times = iter(range(100))
        with patch.object(server, 'choose', return_value=self.entry), \
                patch.object(server, 'capture', side_effect=AssertionError('no screen')), \
                own_time(server, monotonic=lambda: next(times), sleep=lambda _: None):
            handler.stream_chat('%4', True, lifetime=3)
        first = next(line[6:] for line in handler.wfile.getvalue().decode().splitlines() if line.startswith('data: '))
        self.assertFalse(json.loads(first)['writable'])
        self.assertTrue(json.loads(first)['messages'])
        self.assertEqual(json.loads(first)['sleeping']['thread'], THREAD)

    def test_read_only_screen_check_reports_side_question_without_copying(self):
        import side_question
        entry = dict(self.entry, agent='claude', thread=THREAD, writable=True)
        screen = (FIXTURES / 'claude_btw_answer.txt').read_text()
        with patch.object(side_question, 'observe', side_effect=AssertionError('could send copy key')), \
                patch.object(terminal_input, 'capture_quota_notices', side_effect=AssertionError('could write notice')):
            status = terminal_input._live_status(entry, Mock(), screen, read_only=True)
        self.assertEqual(status['attention']['reason'], 'side')

    def test_shell_routes_refuse_inside_lock_and_resume_sees_the_sleeper(self):
        def check_locked(entry, thread, *, bind=True):
            self.assertTrue(server.SEND_LOCK.locked())
            return check_tab(entry, thread, bind=bind)

        check_tab = server._check_tab_write
        with patch.object(server, 'sessions', return_value=[self.entry]), \
                patch.object(server, '_check_tab_write', side_effect=check_locked), \
                patch.object(server, 'shell_submit') as submit, patch.object(server, 'start_agent') as start, \
                patch.object(server.shell_log, 'run') as shell:
            for path, body in (('message', {'message': 'pwd', 'mode': 'shell', 'thread': THREAD}),
                               ('start', {'agent': 'claude', 'thread': THREAD}), ('shell', {'command': 'pwd'})):
                with self.subTest(path=path):
                    self.assertEqual(self.request('/mobile/api/' + path, dict(body, session='%4')),
                                     (409, {'error': sleep_tabs.ASLEEP}))
            self.assertEqual(self.request('/mobile/api/resume', {'id': THREAD, 'agent': 'claude', 'name': 'elsewhere'}),
                             (409, {'error': 'This chat is asleep in another tab. Wake it there.'}))
            submit.assert_not_called()
            start.assert_not_called()
            shell.assert_not_called()

    def test_restart_refuses_a_thread_reserved_by_another_pane(self):
        active = dict(id='%5', agent='claude', thread=THREAD, writable=True)
        body = dict(pane='%5', thread=THREAD, project='', session='work')
        with patch.object(server, 'discover', return_value=[self.entry, active]), \
                patch.object(server.subprocess, 'run') as tmux:
            self.assertEqual(self.request('/mobile/api/restart-tab', body),
                             (409, {'error': 'This chat is asleep in another tab. Wake it there.'}))
            tmux.assert_not_called()

    def test_close_requires_saved_sleeper_thread(self):
        listed = subprocess.CompletedProcess([], 0, f'%4\t{self.marker}\n', '')
        with patch.object(server, 'sessions', return_value=[self.entry]), \
                patch.object(server.subprocess, 'run', return_value=listed), \
                patch.object(server.helper_tabs, 'read_panes', return_value={}), \
                patch.object(undo, 'capture_safe', return_value=None), patch.object(undo, 'close_tab') as close:
            for fields in ({}, {'thread': None}, {'thread': OTHER}):
                self.assertEqual(self.request('/mobile/api/session', dict(pane='%4', **fields), method='DELETE'),
                                 (409, {'error': sleep_tabs.CHANGED}))
            close.assert_not_called()
            self.assertEqual(self.request('/mobile/api/session', dict(pane='%4', thread=THREAD), method='DELETE'),
                             (200, {'closed': '%4'}))
            close.assert_called_once()

    def test_other_thread_writes_also_refuse_wrong_sleeper_thread(self):
        with patch.object(server, 'sessions', return_value=[self.entry]):
            for route, fields in (('message', {'message': 'test'}), ('clear-draft', {}),
                                  ('continue', {}), ('shell', {'command': 'pwd'})):
                for thread in (None, OTHER, THREAD):
                    with self.subTest(route=route, thread=thread):
                        self.assertEqual(self.request('/mobile/api/' + route, dict(session='%4', thread=thread, **fields)),
                                         (409, {'error': sleep_tabs.ASLEEP if thread == THREAD else sleep_tabs.CHANGED}))

    def test_delegate_and_coordinator_refuse_wrong_sleeper_thread(self):
        with patch.object(server, 'sessions', return_value=[self.entry]), \
                patch.object(server, 'fresh_sessions', return_value=[self.entry]):
            for thread in (None, OTHER):
                self.assertEqual(self.request('/mobile/api/delegate', dict(session='%4', thread=thread)),
                                 (409, {'error': sleep_tabs.CHANGED}))
                self.assertEqual(self.request('/mobile/api/coordinator-role', dict(pane='%4', thread=thread, mode='off')),
                                 (409, {'error': sleep_tabs.CHANGED}))

    def test_waking_pane_refuses_writes_while_other_pane_can_send(self):
        awake = dict(id='%5', agent='claude', thread=OTHER, writable=True)
        with patch.object(server, 'sessions', return_value=[self.entry, awake]), \
                patch.object(server, 'send_text', return_value='submitted') as send:
            lease = pane_transition.claim('%4', pane_transition.WAKING, 60)
            self.addCleanup(lease.release)
            self.assertEqual(self.request('/mobile/api/message', dict(session='%4', thread=THREAD, message='test')),
                             (409, {'error': pane_transition.WAKING}))
            self.assertEqual(self.request('/mobile/api/session', dict(pane='%4', thread=THREAD), method='DELETE'),
                             (409, {'error': pane_transition.WAKING}))
            self.assertEqual(self.request('/mobile/api/message', dict(session='%5', thread=OTHER, message='test')),
                             (200, {'accepted': True, 'delivery': 'submitted'}))
            send.assert_called_once_with(awake, 'test', user=True)

    def test_shell_command_releases_global_lock_and_guards_its_own_pane(self):
        awake = dict(id='%5', agent='claude', thread=OTHER, writable=True)
        other = dict(id='%6', agent='claude', thread=THREAD, writable=True)
        def run(*_args):
            self.assertFalse(server.SEND_LOCK.locked())
            self.assertEqual(self.request('/mobile/api/message', dict(session='%5', thread=OTHER, message='test')),
                             (409, {'error': pane_transition.COMMAND}))
            self.assertEqual(self.request('/mobile/api/message', dict(session='%6', thread=THREAD, message='test'))[0], 200)
            raise OSError('Interrupted shell command')

        with patch.object(server, 'sessions', return_value=[awake, other]), \
                patch.object(server, 'agent_folder', return_value=str(self.root)), \
                patch.object(server, 'send_text', return_value='submitted'), \
                patch.object(server.shell_log, 'run', side_effect=run):
            self.assertEqual(self.request('/mobile/api/shell', dict(session='%5', command='pwd'))[0], 503)
        self.assertIsNone(pane_transition.reason('%5'))

    def test_history_open_map_is_scoped_to_agent_and_thread(self):
        rows = [dict(id=THREAD, agent=agent, title='An old chat', cwd=None, time=None) for agent in ('claude', 'codex')]
        with patch.object(server, 'sessions', return_value=[self.entry]), patch.object(history, 'all_chats', return_value=rows):
            status, body = self.request('/mobile/api/history?state=open')
            _, closed = self.request('/mobile/api/history?state=closed')
        self.assertEqual(status, 200)
        self.assertEqual([(r['agent'], r['pane']) for r in body['chats']], [('claude', '%4')])
        self.assertEqual([(r['agent'], r['pane']) for r in closed['chats']], [('codex', None)])

    def test_sleep_route_requires_csrf(self):
        with patch.object(sleep_tabs, 'dispatch', return_value={'results': []}) as dispatch:
            self.assertEqual(self.request(sleep_tabs.PATH, {'action': 'check'}, Origin='https://elsewhere.test')[0], 403)
            self.assertEqual(self.request(sleep_tabs.PATH, {'action': 'check'}, **{'X-Codex-Mobile': ''})[0], 403)
            dispatch.assert_not_called()
            self.assertEqual(self.request(sleep_tabs.PATH, {'action': 'check', 'panes': []}), (200, {'results': []}))

    @unittest.skipUnless(hasattr(pty, 'openpty'), 'requires a PTY')
    def test_placeholder_disables_echo_ignores_interrupt_and_ends_on_term(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        with subprocess.Popen([sys.executable, sleep_state.PLACEHOLDER], stdin=slave, stdout=slave, stderr=slave) as child:
            try:
                output = b''
                deadline = time.monotonic() + 5
                while b'bring it back.' not in output and (remaining := deadline - time.monotonic()) > 0:
                    if select.select([master], [], [], remaining)[0]:
                        output += os.read(master, 4096)
                self.assertIn(b'This tab is asleep', output)
                self.assertIn(b'bring it back.', output)
                self.assertFalse(termios.tcgetattr(slave)[3] & termios.ECHO)
                child.send_signal(signal.SIGINT)
                with self.assertRaises(subprocess.TimeoutExpired):
                    child.wait(timeout=.15)
                child.terminate()
                self.assertEqual(child.wait(timeout=5), -signal.SIGTERM)
            finally:
                if child.poll() is None:
                    child.kill()


if __name__ == '__main__':
    unittest.main()

"""Focused unit & integration tests for B1363 stage 2: wiring agy_acp_host into opt-in Antigravity ACP tabs."""
import unittest_isolated  # noqa: F401
import contextlib
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

import acp_jsonrpc
import agent_tab_cli
import agent_tabs
import agents
import agy_acp
import agy_acp_host
import antigravity
import antigravity_provider
import ask_bridge
import audit
import claude_acp
import codex_acp
import delegate
import held_messages
import helper_close
import model_picker
import pane_transition
import paths
import projects
import push
import restart_tab
import send_timing
import server
import task_tree_answer
import terminal_input
import terminal_replies
import tmux_merge
import undo


CONFIG_OPTIONS = [
    {
        'id': 'model', 'name': 'Model', 'category': 'model', 'type': 'select',
        'currentValue': 'gemini-4-neon',
        'options': [
            {'value': 'gemini-4-neon', 'name': 'Gemini 4 Neon'},
            {'value': 'gemini-4-carbon', 'name': 'Gemini 4 Carbon'},
        ],
    },
    {
        'id': 'thought_level', 'name': 'Thinking Level', 'category': 'thought_level', 'type': 'select',
        'currentValue': 'high',
        'options': [
            {'value': 'low', 'name': 'Low'},
            {'value': 'medium', 'name': 'Medium'},
            {'value': 'high', 'name': 'High'},
            {'value': 'xhigh', 'name': 'Extra'},
        ],
    },
    {
        'id': 'mode', 'name': 'Mode', 'category': 'mode', 'type': 'select',
        'currentValue': 'default',
        'options': [
            {'value': 'default', 'name': 'Default'},
            {'value': 'accept-edits', 'name': 'Accept edits'},
            {'value': 'auto', 'name': 'Auto'},
            {'value': 'plan', 'name': 'Plan'},
        ],
    },
]


class _FakeGate:
    def identify(self, conn):
        return agy_acp_host.Peer(os.getpid(), os.getuid(), 0)

    def verify(self, peer):
        return None


class _FakeClock:
    def __init__(self, start=1000.0):
        self.now = start

    def __call__(self):
        return self.now


class _FakeHostServer:
    """Minimal Unix-socket fake ACP host for testing HostPool, stale ready-files, and backend operations."""

    def __init__(self, runtime_dir, *, pane='%42', instance=None, session_id='11111111-2222-3333-4444-555555555555',
                 hello_instance=None, hello_pane=None, pid=None):
        self.runtime_dir = Path(runtime_dir)
        self.pane = pane
        self.instance = instance or ('a' * 32)
        self.hello_instance = hello_instance or self.instance
        self.hello_pane = hello_pane or self.pane
        self.session_id = session_id
        self.pid = pid or os.getpid()
        self.socket_path = self.runtime_dir / f'{self.instance}.sock'
        self.ready_path = self.runtime_dir / f'{self.instance}.ready.json'
        self.state = 'idle'
        self.turn = None
        self.pending = []
        self.config_options = json.loads(json.dumps(CONFIG_OPTIONS))
        self.received = []
        self.queue = None  # a list: this host can queue messages (B1930)
        self.taken = None  # a list: this host names the messages taken back (B1942)
        self.last_turn = None
        self.lose_prompt_reply = False  # take the prompt, then drop the connection without an answer
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(self.socket_path))
        self._sock.listen(8)
        self._sock.settimeout(0.1)
        self._clients = []
        self.write_ready()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def write_ready(self):
        self.ready_path.write_text(json.dumps({
            'instance': self.instance,
            'pid': self.pid,
            'pane': self.pane,
            'socket': str(self.socket_path),
            'session_id': self.session_id,
        }) + '\n')

    def snapshot(self):
        return {
            'instance': self.hello_instance,
            'pid': self.pid,
            'pane': self.hello_pane,
            'cwd': '/tmp',
            'session_id': self.session_id,
            'agent': {'name': 'Antigravity ACP Server', 'version': '1.5.30'},
            'state': self.state,
            'turn': self.turn,
            'config_options': self.config_options,
            'modes': {'currentModeId': agy_acp.current_mode({'config_options': self.config_options})},
            'pending': self.pending,
            'seq': len(self.received),
            'last_turn': self.last_turn,
            **({} if self.queue is None else {'queue': self.queue}),
            **({} if self.taken is None else {'taken': self.taken}),
        }

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self._clients.append(conn)
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _handle_conn(self, conn):
        try:
            with conn.makefile('rwb', buffering=0) as stream:
                for raw in stream:
                    line = raw.strip()
                    if not line:
                        continue
                    req = json.loads(line)
                    self.received.append(req)
                    rid = req['id']
                    op = req['op']
                    if op in ('hello', 'snapshot'):
                        reply = {'id': rid, 'ok': True, 'result': self.snapshot()}
                    elif op == 'prompt' and self.lose_prompt_reply:
                        break
                    elif op == 'prompt' and self.state != 'idle' and self.queue is not None and req.get('queue') is True:
                        self.queue.append({'id': f'q{len(self.queue)}', 'text': req['text'], 'time': 1766900000.5,
                                           'held': False, 'sending': False, 'unsure': False})
                        reply = {'id': rid, 'ok': True, 'result': {'queued': True, 'id': self.queue[-1]['id']}}
                    elif op == 'unqueue':
                        taken = [e for e in self.queue if (e['held'] if req.get('held') else e['id'] == req.get('message'))]
                        if taken or req.get('held'):
                            self.queue = [e for e in self.queue if e not in taken]
                            if self.taken is not None:
                                self.taken += [e['id'] for e in taken]
                            reply = {'id': rid, 'ok': True, 'result': {'text': '\n\n'.join(e['text'] for e in taken),
                                                                       'unsure': any(e['unsure'] for e in taken)}}
                        else:
                            reply = {'id': rid, 'ok': False, 'code': 'stale', 'error': 'This message is no longer in the queue.'}
                    elif op == 'prompt':
                        if self.state != 'idle':
                            reply = {'id': rid, 'ok': False, 'code': 'busy', 'error': 'Antigravity is working.'}
                        else:
                            self.turn = {'token': 'turn-1', 'started_at': time.time(), 'sent': True, 'cancelling': False}
                            self.state = 'working'
                            reply = {'id': rid, 'ok': True, 'result': {'accepted': True, 'turn': 'turn-1'}}
                    elif op == 'cancel':
                        if not self.turn or req.get('turn') != self.turn['token']:
                            reply = {'id': rid, 'ok': False, 'code': 'stale', 'error': 'This turn has already ended.'}
                        else:
                            self.turn = None
                            self.pending = []
                            self.state = 'idle'
                            reply = {'id': rid, 'ok': True, 'result': {'cancelled_turn': True, 'cancelled_requests': 0}}
                    elif op == 'answer':
                        hit = next((p for p in self.pending if p['approval_id'] == req.get('approval_id')), None)
                        if hit is None or req.get('instance') != self.hello_instance or req.get('pane') != self.hello_pane:
                            reply = {'id': rid, 'ok': False, 'code': 'stale', 'error': 'This approval is no longer waiting.'}
                        else:
                            self.pending.remove(hit)
                            reply = {'id': rid, 'ok': True, 'result': {'answered': True}}
                    elif op == 'answer_elicitation':
                        hit = next((p for p in self.pending if p['approval_id'] == req.get('approval_id')), None)
                        if hit is None:
                            reply = {'id': rid, 'ok': False, 'code': 'stale', 'error': 'This question is no longer waiting.'}
                        else:
                            self.pending.remove(hit)
                            reply = {'id': rid, 'ok': True, 'result': {'answered': True}}
                    elif op == 'set_config':
                        cid, val = req['config_id'], req['value']
                        opt = next((o for o in self.config_options if o['id'] == cid), None)
                        if opt is None or val not in [c['value'] for c in opt['options']]:
                            reply = {'id': rid, 'ok': False, 'code': 'invalid', 'error': 'Not offered.'}
                        else:
                            opt['currentValue'] = val
                            reply = {'id': rid, 'ok': True, 'result': {'config_options': self.config_options}}
                    elif op == 'close':
                        self.state = 'exited'
                        reply = {'id': rid, 'ok': True, 'result': {'closing': True}}
                    else:
                        reply = {'id': rid, 'ok': False, 'code': 'invalid', 'error': f'Unknown op {op}'}
                    conn.sendall((json.dumps(reply) + '\n').encode())
                    if op == 'close':
                        break
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self):
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        for c in list(self._clients):
            try:
                c.close()
            except OSError:
                pass
        self._thread.join(timeout=2)


class TrustGateTests(unittest.TestCase):
    def test_exact_match_read_only_and_refusal_message(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            trusted_dir = root / 'trusted'
            sub_dir = trusted_dir / 'sub'
            untrusted_dir = root / 'untrusted'
            link_dir = root / 'trusted-link'
            for d in (trusted_dir, sub_dir, untrusted_dir):
                d.mkdir()
            link_dir.symlink_to(trusted_dir)
            settings = root / 'settings.json'
            raw = json.dumps({'trustedWorkspaces': [os.path.realpath(trusted_dir)]})
            settings.write_text(raw)

            self.assertTrue(agy_acp.is_trusted(str(trusted_dir), settings=settings))
            agy_acp.require_trusted(str(trusted_dir), settings=settings)

            # Subfolder and untrusted folder must refuse with exact message
            for bad in (untrusted_dir, sub_dir):
                with self.assertRaises(ValueError) as ctx:
                    agy_acp.require_trusted(str(bad), settings=settings)
                self.assertEqual(str(ctx.exception), 'Trust this folder in a terminal Antigravity tab first.')

            # Symlink to trusted folder resolves via realpath -> matches trusted_dir
            self.assertTrue(agy_acp.is_trusted(str(link_dir), settings=settings))
            # Never modifies settings.json
            self.assertEqual(settings.read_text(), raw)

    def test_delegate_refuses_untrusted_before_creating_pane(self):
        with tempfile.TemporaryDirectory() as td:
            untrusted = Path(td) / 'work'
            untrusted.mkdir()
            settings = Path(td) / 'settings.json'
            settings.write_text(json.dumps({'trustedWorkspaces': []}))
            run = mock.Mock()
            entry = {'id': '%1', 'agent': 'claude', 'thread': '11111111-2222-3333-4444-555555555555', 'writable': True}
            body = {'session': '%1', 'thread': entry['thread'], 'agent': 'antigravity', 'channel': 'acp',
                    'message': 'hello'}
            with mock.patch.object(agy_acp, 'settings_path_for', return_value=settings), \
                    mock.patch.object(antigravity_provider, 'launch', return_value=None), \
                    mock.patch.object(antigravity_provider, 'status', return_value={'agy_installed': True}):
                with self.assertRaises(ValueError) as ctx:
                    delegate.start(entry, body, str(untrusted), run=run)
            self.assertEqual(str(ctx.exception), 'Trust this folder in a terminal Antigravity tab first.')
            run.assert_not_called()


class StaleReadyFileRuleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.rdir = Path(self.tmp.name)

    def _write_dead_ready(self, instance, pane='%42', pid=999999):
        sock = self.rdir / f'{instance}.sock'
        # Create a bound and immediately closed Unix socket so connect() raises ConnectionRefusedError.
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(str(sock))
        s.close()
        ready = self.rdir / f'{instance}.ready.json'
        ready.write_text(json.dumps({
            'instance': instance, 'pid': pid, 'pane': pane, 'socket': str(sock), 'session_id': 'old-session',
        }) + '\n')
        return ready, sock

    def test_removes_dead_stale_file_and_finds_live_host_never_taking_first(self):
        # Alphabetically earlier dead file (0000...) must not block live host (ffff...).
        dead_ready, dead_sock = self._write_dead_ready('0' * 32, pane='%42', pid=999999)
        live = _FakeHostServer(self.rdir, pane='%42', instance='f' * 32)
        self.addCleanup(live.close)

        pool = agy_acp.HostPool(pid_gone=lambda pid: pid == 999999)
        self.addCleanup(pool.close_all)
        sess = pool.connect('%42', runtime_dir=self.rdir)
        self.assertIsNotNone(sess)
        self.assertEqual(sess.instance, 'f' * 32)
        self.assertFalse(dead_ready.exists())
        self.assertFalse(dead_sock.exists())
        self.assertTrue(live.ready_path.exists())

    def test_does_not_remove_refused_file_when_pid_still_alive(self):
        ready, sock = self._write_dead_ready('1' * 32, pane='%42', pid=os.getpid())
        pool = agy_acp.HostPool(pid_gone=lambda _pid: False)
        self.addCleanup(pool.close_all)
        self.assertIsNone(pool.connect('%42', runtime_dir=self.rdir))
        self.assertTrue(ready.exists())
        self.assertTrue(sock.exists())

    def test_rejects_mismatched_hello_and_preserves_file(self):
        bad = _FakeHostServer(self.rdir, pane='%42', instance='2' * 32, hello_instance='9' * 32)
        self.addCleanup(bad.close)
        pool = agy_acp.HostPool()
        self.addCleanup(pool.close_all)
        self.assertIsNone(pool.connect('%42', runtime_dir=self.rdir))
        self.assertTrue(bad.ready_path.exists())

    def test_ambiguous_two_live_hosts_fails_closed_unless_disambiguated_by_pid(self):
        h1 = _FakeHostServer(self.rdir, pane='%42', instance='a' * 32, pid=11111)
        h2 = _FakeHostServer(self.rdir, pane='%42', instance='b' * 32, pid=22222)
        self.addCleanup(h1.close)
        self.addCleanup(h2.close)
        pool = agy_acp.HostPool()
        self.addCleanup(pool.close_all)
        self.assertIsNone(pool.connect('%42', runtime_dir=self.rdir))
        picked = pool.connect('%42', allowed_pids={22222}, runtime_dir=self.rdir)
        self.assertIsNotNone(picked)
        self.assertEqual(picked.instance, 'b' * 32)

    def test_backend_restart_reconnects_fresh_pool_and_restores_pending(self):
        live = _FakeHostServer(self.rdir, pane='%42', instance='c' * 32)
        live.state = 'working'
        live.turn = {'token': 'turn-7', 'started_at': time.time(), 'sent': True, 'cancelling': False}
        live.pending = [{
            'kind': 'permission', 'approval_id': 'e' * 32, 'request_id': '1', 'tool_call_id': 'tc-1',
            'tool_call': {'name': 'run_command', 'kind': 'execute', 'title': 'ls -la',
                          'rawInput': {'CommandLine': 'ls -la'}},
            'options': [
                {'optionId': 'allow', 'name': 'Allow', 'kind': 'allow_once'},
                {'optionId': 'deny', 'name': 'Deny', 'kind': 'reject_once'},
            ],
            'received_at': time.time(),
        }]
        self.addCleanup(live.close)
        pool1 = agy_acp.HostPool()
        sess1 = pool1.connect('%42', runtime_dir=self.rdir)
        self.assertEqual(sess1.snapshot()['session_id'], live.session_id)
        pool1.close_all()  # simulate backend restart

        pool2 = agy_acp.HostPool()
        self.addCleanup(pool2.close_all)
        sess2 = pool2.connect('%42', runtime_dir=self.rdir)
        self.assertIsNotNone(sess2)
        status = agy_acp.build_status(sess2.snapshot())
        self.assertEqual(status['state'], 'Approval')
        self.assertEqual(status['approval']['acp']['request_id'], '1')


class HostElicitationTests(unittest.TestCase):
    """Test real agy_acp_host.Host handling of elicitation/create questions + atomic answers + cancel."""

    def _make_host(self):
        sent_to_agy = []

        def write(view):
            sent_to_agy.append(bytes(view))
            return len(view)

        clock = _FakeClock()
        host = agy_acp_host.Host(
            cwd='/tmp', pane='%42', agy_argv=['agy', 'acp'], gate=_FakeGate(),
            runtime_dir='/tmp', out=io.StringIO(), clock=clock, monotonic=clock,
        )
        host.session_id = '11111111-2222-3333-4444-555555555555'
        host.config_options = json.loads(json.dumps(CONFIG_OPTIONS))
        host.state = 'working'
        host.turn = {'token': 'turn-q', 'started_at': clock(), 'sent': True, 'cancelling': False}
        host._attach(write)
        return host, sent_to_agy

    def _frames(self, chunks):
        raw = b''.join(chunks).decode()
        return [json.loads(line) for line in raw.splitlines() if line.strip()]

    def test_elicitation_question_card_and_accept_answer(self):
        host, sent = self._make_host()
        elicit_params = {
            'sessionId': host.session_id,
            'mode': 'form',
            'message': 'Choose deployment options',
            'toolCallId': 'call_q1',
            'requestedSchema': {
                'type': 'object',
                'properties': {
                    'q0': {
                        'type': 'string',
                        'title': 'Target',
                        'description': 'Where should this deploy?',
                        'enum': ['Staging', 'Production'],
                    },
                    'q0_other': {'type': 'string', 'description': 'Custom target'},
                    'q1': {
                        'type': 'array',
                        'title': 'Checks',
                        'description': 'Which checks to run?',
                        'items': {'type': 'string', 'enum': ['Lint', 'Tests']},
                    },
                    'q1_other': {'type': 'string'},
                },
            },
        }
        host.on_agent_request('q-1', 'elicitation/create', elicit_params)
        snap = host.snapshot()
        self.assertEqual(len(snap['pending']), 1)
        self.assertEqual(snap['pending'][0]['kind'], 'elicitation')

        status = agy_acp.build_status(snap)
        self.assertEqual(status['state'], 'Input needed')
        ask = status['attention']['askBridge']
        self.assertEqual(ask['kind'], 'ask')
        self.assertEqual(len(ask['questions']), 2)
        self.assertEqual(ask['questions'][0]['question'], 'Where should this deploy?')
        self.assertEqual([o['label'] for o in ask['questions'][0]['options']], ['Staging', 'Production'])
        self.assertTrue(ask['questions'][1]['multiSelect'])

        # Map AskForm answers (structured selected + other for multi-select, never comma-joined)
        content = agy_acp._build_elicitation_content(snap['pending'][0]['elicitation'], {
            'Where should this deploy?': 'Canary',
            'Which checks to run?': {'selected': ['Lint'], 'other': 'Smoke'},
        })
        self.assertEqual(content, {'q0_other': 'Canary', 'q1': ['Lint'], 'q1_other': 'Smoke'})

        replies = []
        res = host.answer_elicitation({
            'pane': '%42', 'instance': host.instance, 'session': host.session_id,
            'approval_id': snap['pending'][0]['approval_id'], 'request_id': 'q-1',
            'tool_call_id': 'call_q1', 'action': 'accept', 'content': content,
        }, agy_acp_host.INTERNAL, lambda r=None, e=None: replies.append((r, e)))
        self.assertIs(res, agy_acp_host.PENDING)
        host.conn.flush()
        self.assertEqual(replies, [({'answered': True}, None)])
        self.assertEqual(host.snapshot()['pending'], [])
        frames = self._frames(sent)
        self.assertEqual(frames[-1], {'jsonrpc': '2.0', 'id': 'q-1', 'result': {'action': 'accept', 'content': content}})

    def test_cancel_retires_elicitation_with_cancel_action(self):
        host, sent = self._make_host()
        host.on_agent_request('q-2', 'elicitation/create', {
            'sessionId': host.session_id, 'mode': 'form', 'message': 'Pick one',
            'requestedSchema': {'type': 'object', 'properties': {'q0': {'type': 'string', 'enum': ['A', 'B']}}},
        })
        host.cancel('Tether', agy_acp_host.INTERNAL)
        host.conn.flush()
        frames = self._frames(sent)
        self.assertEqual(frames[0]['method'], 'session/cancel')
        self.assertEqual(frames[1], {'jsonrpc': '2.0', 'id': 'q-2', 'result': {'action': 'cancel'}})
        self.assertEqual(host.snapshot()['pending'], [])


class FullAutoAndCliTests(unittest.TestCase):
    def test_full_auto_only_with_confirmed_sandbox(self):
        with mock.patch.object(antigravity_provider, 'sandbox_status',
                               return_value={'available': True, 'mode': 'auto', 'reason': None}):
            argv = agy_acp_host._acp_agy_argv('/usr/bin/agy', full_auto=True)
            self.assertEqual(argv, ['/usr/bin/agy', 'acp', '--disable-telemetry',
                                    '--dangerously-skip-permissions', '--sandbox'])
            argv_no = agy_acp_host._acp_agy_argv('/usr/bin/agy', full_auto=False)
            self.assertEqual(argv_no, ['/usr/bin/agy', 'acp', '--disable-telemetry'])
        with mock.patch.object(antigravity_provider, 'sandbox_status',
                               return_value={'available': False, 'mode': 'default', 'reason': 'no ns'}), \
                mock.patch.object(agy_acp_host.time, 'sleep'):
            argv = agy_acp_host._acp_agy_argv('/usr/bin/agy', full_auto=True)
            self.assertEqual(argv, ['/usr/bin/agy', 'acp', '--disable-telemetry'])

    def test_agent_tab_cli_channel_flag_and_validation(self):
        body = agent_tab_cli.arguments(['start', '--agent', 'antigravity', '--channel', 'acp', 'Check status'])
        self.assertEqual(body['agent'], 'antigravity')
        self.assertEqual(body['channel'], 'acp')
        default_body = agent_tab_cli.arguments(['start', '--agent', 'antigravity', 'Check status'])
        self.assertNotIn('channel', default_body)
        for agent in ('claude', 'codex'):
            self.assertEqual(agent_tab_cli.arguments(['start', '--agent', agent, '--channel', 'acp', 'Hi'])['channel'], 'acp')
        with self.assertRaises(ValueError):
            agent_tab_cli.arguments(['start', '--agent', 'codex', '--channel', 'screen', 'Check status'])

    def test_a_direct_start_needs_the_agents_own_adapter(self):
        source = {'id': '%1', 'agent': 'claude', 'thread': 't1'}
        for agent, module in (('claude', claude_acp), ('codex', codex_acp)):
            body = {'session': '%1', 'thread': 't1', 'agent': agent, 'channel': 'acp', 'message': 'Hi'}
            with self.subTest(agent=agent), mock.patch.object(claude_acp, 'refusal', return_value=''), \
                    mock.patch.object(codex_acp, 'refusal', return_value=''), \
                    mock.patch.object(module, 'refusal', return_value='not installed'), \
                    self.assertRaisesRegex(ValueError, '^not installed$'):
                delegate.validate(body, [source])

    def test_a_direct_codex_start_refuses_another_provider(self):
        run = mock.Mock()
        with mock.patch.object(delegate, '_launch_profile', return_value='foundry'), \
                mock.patch.object(delegate, '_check_profile'), mock.patch.object(delegate, '_check_launch_model'), \
                self.assertRaises(ValueError) as raised:
            delegate.start({'id': '%1', 'agent': 'codex', 'thread': 't1'},
                           {'agent': 'codex', 'channel': 'acp', 'message': 'Hi'}, '/srv/work', run=run)
        self.assertEqual(str(raised.exception), codex_acp.PLAN_ONLY)
        run.assert_not_called()

    def test_test_mark_separates_acp_from_tui(self):
        acp_mark = agent_tabs._test_mark({'agent': 'antigravity', 'channel': 'acp'}, {})
        tui_mark = agent_tabs._test_mark({'agent': 'antigravity'}, {})
        self.assertNotEqual(acp_mark, tui_mark)
        self.assertEqual(acp_mark['channel'], 'acp')


class ScreenWriteRefusalAndSocketDispatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.rdir = Path(self.tmp.name)
        self.host = _FakeHostServer(self.rdir, pane='%42', instance='d' * 32)
        self.addCleanup(self.host.close)
        self.pool = agy_acp.HostPool()
        self.addCleanup(self.pool.close_all)
        self.patch_pool = mock.patch.object(agy_acp, 'POOL', self.pool)
        self.patch_rdir = mock.patch.object(paths, 'acp_runtime', return_value=self.rdir)
        self.patch_pool.start()
        self.patch_rdir.start()
        self.addCleanup(self.patch_pool.stop)
        self.addCleanup(self.patch_rdir.stop)
        self.entry = {
            'id': '%42', 'agent': 'antigravity', 'agent_channel': 'acp',
            'acp_instance': self.host.instance, 'thread': self.host.session_id,
            'writable': True, 'owner_pid': os.getpid(), 'process_start': '1',
        }

    def test_all_writes_go_to_host_socket_never_tmux_keys(self):
        tmux_writes = []

        def tmux_run(argv, **_kw):
            if len(argv) >= 2 and argv[1] == 'display-message' and any('#{pane_pid}' in str(a) for a in argv):
                return subprocess.CompletedProcess(argv, 0, stdout=f'0\t{os.getpid()}\n', stderr='')
            tmux_writes.append(argv)
            raise AssertionError(f'tmux write must never be called for ACP: {argv!r}')

        # Send prompt
        proof = {}
        delivery = terminal_input.submit(self.entry, 'Run ls', run=tmux_run, proof=proof)
        self.assertEqual(delivery, 'submitted')
        self.assertTrue(proof['delivered'])
        self.assertEqual(self.host.received[-1]['op'], 'prompt')
        self.assertEqual(self.host.received[-1]['text'], 'Run ls')

        # Approval with 3 options (including allow_always with securityWarning)
        self.host.pending = [{
            'kind': 'permission', 'approval_id': 'b' * 32, 'request_id': '7', 'tool_call_id': 'tc-7',
            'tool_call': {'name': 'run_command', 'kind': 'execute', 'title': 'echo hi',
                          'rawInput': {'CommandLine': 'echo hi'}},
            'options': [
                {'optionId': 'allow_1', 'name': 'Allow', 'kind': 'allow_once'},
                {'optionId': 'always_1', 'name': 'Always allow', 'kind': 'allow_always',
                 '_meta': {'securityWarning': 'Runs without asking again.'}},
                {'optionId': 'deny_1', 'name': 'Deny', 'kind': 'reject_once'},
            ],
            'received_at': time.time(),
        }]
        st = terminal_input.live_status(self.entry, run=tmux_run)
        self.assertEqual(st['state'], 'Approval')
        opts = st['approval']['options']
        self.assertEqual([o['text'] for o in opts], ['Allow', 'Always allow', 'Deny'])
        self.assertEqual([o['optionId'] for o in opts], ['allow_1', 'always_1', 'deny_1'])
        self.assertEqual(opts[1]['detail'], 'Runs without asking again.')
        self.assertEqual(st['approval']['screenKeys'], [])

        # Wrong instance / stale token refused
        with self.assertRaises(terminal_input.ScreenPromptChanged):
            terminal_input.respond_approval(self.entry, f"acp:{'0' * 32}:{'b' * 32}", choice=1, run=tmux_run)

        # Valid answer sends exact optionId and full binding
        recorded = []
        terminal_input.respond_approval(self.entry, st['approval']['id'], choice=3, run=tmux_run,
                                        on_answer=recorded.append)
        self.assertEqual(recorded, ['reject'])
        ans = self.host.received[-1]
        self.assertEqual(ans['op'], 'answer')
        self.assertEqual(ans['option_id'], 'deny_1')
        self.assertEqual(ans['request_id'], '7')
        self.assertEqual(ans['tool_call_id'], 'tc-7')
        self.assertEqual(ans['instance'], self.host.instance)
        self.assertEqual(ans['pane'], '%42')

        # Stop turn (bound to exact turn token the user saw)
        terminal_input.stop_antigravity(self.entry, run=tmux_run, turn='turn-1')
        self.assertEqual(self.host.received[-1]['op'], 'cancel')
        self.assertEqual(self.host.received[-1]['turn'], 'turn-1')

        # Model, effort, mode
        m_opts = model_picker.listed_options(self.entry)
        self.assertEqual([m['id'] for m in m_opts['models']], ['gemini-4-neon', 'gemini-4-carbon'])
        self.assertEqual(m_opts['current_effort'], 'high')
        applied = model_picker.apply(self.entry, 'gemini-4-carbon', run=tmux_run, label='Gemini 4 Carbon')
        self.assertIn('Gemini 4 Carbon', applied['message'])
        self.assertEqual(self.host.received[-1]['config_id'], 'model')
        mode_res = agy_acp.set_mode(self.entry, 'plan')
        self.assertEqual(mode_res['mode'], 'plan')
        with self.assertRaises(ValueError):
            agy_acp.set_mode(self.entry, 'yolo')  # t3code mode ids must be refused

        self.assertEqual(tmux_writes, [])

    def test_terminal_input_refuses_every_screen_write_on_acp_pane(self):
        tmux_run = mock.Mock(side_effect=AssertionError('screen write must refuse before tmux'))
        for fn in (
            lambda: terminal_input.require_antigravity_key_screen(self.entry, 'Enter', run=tmux_run),
            lambda: terminal_input.require_antigravity_type_screen(self.entry, run=tmux_run),
            lambda: terminal_input.antigravity_submit(self.entry, 'hi', run=tmux_run),
            lambda: terminal_input.antigravity_command_submit(self.entry, '/help', run=tmux_run),
            lambda: terminal_input.antigravity_typed(self.entry, 'hi', run=tmux_run),
            lambda: terminal_input.picker_choose(self.entry, 0, ['a'], run=tmux_run),
            lambda: terminal_input.type_text(self.entry, 'hi', run=tmux_run),
            lambda: terminal_input.clear_draft(self.entry, run=tmux_run),
            lambda: terminal_input.answer_program(self.entry, 'y', run=tmux_run),
            lambda: terminal_input.prompt_draft(self.entry, run=tmux_run),
            lambda: terminal_input.empty_prompt(self.entry, run=tmux_run),
        ):
            with self.assertRaises(terminal_input.ScreenPromptChanged):
                fn()
        self.assertIsNone(terminal_input.input_draft(self.entry, run=tmux_run))
        self.assertEqual(terminal_input.prompt_draft(self.entry, run=tmux_run, read_only=True), [])
        tmux_run.assert_not_called()

    def test_user_input_permission_renders_as_menu_question_and_answers(self):
        self.host.pending = [{
            'kind': 'permission', 'approval_id': 'f' * 32, 'request_id': '9', 'tool_call_id': 'tc-ask',
            'tool_call': {'name': 'ask_question', 'kind': 'question', 'title': 'Continue with migration?'},
            'options': [
                {'optionId': 'yes_opt', 'name': 'Proceed', 'kind': 'allow_once'},
                {'optionId': 'no_opt', 'name': 'Cancel', 'kind': 'reject_once'},
            ],
            'received_at': time.time(),
        }]
        st = agy_acp.live_status(self.entry)
        self.assertEqual(st['state'], 'Input needed')
        self.assertIsNone(st['approval'])
        rev = st['attention']['menu_verified']
        self.assertEqual(len(rev), 64)
        terminal_input.menu_choose(self.entry, 1, label='Proceed', revision=rev)
        self.assertEqual(self.host.received[-1]['op'], 'answer')
        self.assertEqual(self.host.received[-1]['option_id'], 'yes_opt')


class QueueAdapterTests(unittest.TestCase):
    """B1930: a message sent while a direct tab works waits in its host."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.host = _FakeHostServer(tmp.name, instance='9' * 32)
        self.addCleanup(self.host.close)
        self.host.state, self.host.queue = 'working', []
        self.host.turn = {'token': 'turn-1', 'started_at': time.time(), 'sent': True, 'cancelling': False}
        self.pool = agy_acp.HostPool()
        self.addCleanup(self.pool.close_all)
        patcher = mock.patch.object(paths, 'acp_runtime', return_value=Path(tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.entry = {'id': '%42', 'agent': 'claude', 'agent_channel': 'acp', 'acp_instance': self.host.instance,
                      'thread': self.host.session_id}

    def queued(self):
        self.pool.connect('%42', expected_instance=self.host.instance).snapshot(fresh=True)
        return agy_acp.chat_queue(self.entry, pool=self.pool)[0]

    def test_a_message_sent_mid_turn_is_queued_and_taken_back_by_id(self):
        proof = {}
        for text in ('one', 'two'):
            self.assertEqual(agy_acp.send_prompt(self.entry, text, proof=proof, pool=self.pool), 'queued')
        self.assertTrue(proof['delivered'])
        self.assertEqual(self.queued(), [{'id': 'q0', 'text': 'one', 'kind': 'queued', 'time': '2025-12-28T05:33:20.500000Z'},
                                         {'id': 'q1', 'text': 'two', 'kind': 'queued', 'time': '2025-12-28T05:33:20.500000Z'}])
        self.assertEqual(agy_acp.unqueue(self.entry, id='q0', pool=self.pool), {'text': 'one', 'unsure': False})
        with self.assertRaises(agy_acp.HostStale):  # given out once
            agy_acp.unqueue(self.entry, id='q0', pool=self.pool)
        self.assertEqual([e['text'] for e in self.queued()], ['two'])

    def test_a_queued_send_names_its_host_id_once(self):
        agy_acp.take_sent_queue_id()
        agy_acp.send_prompt(self.entry, 'ok', pool=self.pool)
        agy_acp.send_prompt(self.entry, 'ok', pool=self.pool)  # equal text: its own id, not the first entry's
        self.assertEqual(agy_acp.take_sent_queue_id(), 'q1')
        self.assertIsNone(agy_acp.take_sent_queue_id())
        self.host.state, self.host.turn = 'idle', None
        self.host.queue = []
        agy_acp.send_prompt(self.entry, 'now', pool=self.pool)  # sent at once: no queue id
        self.assertIsNone(agy_acp.take_sent_queue_id())

    def test_the_chat_names_the_messages_taken_back(self):
        agy_acp.send_prompt(self.entry, 'one', pool=self.pool)
        agy_acp.unqueue(self.entry, id='q0', pool=self.pool)
        self.assertEqual(self.queued(), [])
        self.assertEqual(agy_acp.chat_queue(self.entry, pool=self.pool)[1], [])  # a host from before B1942
        self.host.taken = []
        agy_acp.send_prompt(self.entry, 'two', pool=self.pool)
        agy_acp.unqueue(self.entry, id='q0', pool=self.pool)
        self.queued()
        self.assertEqual(agy_acp.chat_queue(self.entry, pool=self.pool), ([], ['q0']))

    def test_a_queue_of_another_conversation_is_not_shown(self):
        agy_acp.send_prompt(self.entry, 'one', pool=self.pool)
        self.entry['thread'] = '99999999-2222-3333-4444-555555555555'
        self.assertEqual(self.queued(), [])

    def test_an_idle_only_send_does_not_queue_or_overtake(self):
        with self.assertRaisesRegex(RuntimeError, 'is working'):
            agy_acp.send_prompt(self.entry, 'later', idle_only=True, pool=self.pool)
        agy_acp.send_prompt(self.entry, 'first', pool=self.pool)
        self.host.state, self.host.turn = 'idle', None
        with self.assertRaisesRegex(RuntimeError, 'is working'):
            agy_acp.send_prompt(self.entry, 'later', idle_only=True, pool=self.pool)
        with mock.patch.object(agy_acp, 'set_mode') as set_mode, self.assertRaisesRegex(RuntimeError, 'is working'):
            agy_acp.send_prompt(dict(self.entry, agent='codex'), '/plan later', idle_only=True, pool=self.pool)
        set_mode.assert_not_called()

    def test_an_older_host_mid_turn_keeps_the_message_and_sends_it_when_the_turn_ends(self):
        self.host.queue = None  # this host started before hosts could queue (B1944)
        proof = {}
        self.assertEqual(agy_acp.send_prompt(self.entry, 'one', proof=proof, pool=self.pool), 'queued')
        self.assertTrue(proof['delivered'])
        self.assertNotIn('queue', self.host.received[-1])
        self.host.state, self.host.turn = 'idle', None
        # A message after it waits behind it, even with the agent idle.
        self.assertEqual(agy_acp.send_prompt(self.entry, 'two', pool=self.pool), 'queued')
        self.assertEqual([(e['text'], e['kind'], e.get('held')) for e in self.queued()],
                         [('one', 'queued', None), ('two', 'queued', None)])
        self.assertEqual(agy_acp.live_status(self.entry, pool=self.pool)['state'], 'Working')
        with self.assertRaisesRegex(RuntimeError, 'is working'):
            agy_acp.send_prompt(self.entry, 'later', idle_only=True, pool=self.pool)
        self.host.last_turn = {'stop_reason': 'end_turn', 'error': None, 'ended_at': 5.0}
        self.assertIsNone(agy_acp.finished_at(self.entry, pool=self.pool))
        prompts = lambda: [r['text'] for r in self.host.received if r['op'] == 'prompt']
        self.assertEqual(agy_acp.deliver_held(self.entry, pool=self.pool), 'sent')
        self.assertEqual(prompts()[-1], 'one')
        self.assertIsNone(agy_acp.deliver_held(self.entry, pool=self.pool))  # 'one' runs now
        self.host.state, self.host.turn = 'idle', None
        self.assertEqual(agy_acp.deliver_held(self.entry, pool=self.pool), 'sent')
        self.assertEqual(prompts()[-2:], ['one', 'two'])
        self.assertEqual(self.queued(), [])
        self.assertIsNone(agy_acp.deliver_held(self.entry, pool=self.pool))

    def test_an_older_host_message_is_taken_back_by_id_once(self):
        self.host.queue = None
        agy_acp.send_prompt(self.entry, 'one', pool=self.pool)
        ident = self.queued()[0]['id']
        self.assertEqual(agy_acp.unqueue(self.entry, id=ident, pool=self.pool), {'text': 'one', 'unsure': False})
        with self.assertRaises(agy_acp.HostStale):
            agy_acp.unqueue(self.entry, id=ident, pool=self.pool)
        self.assertEqual(self.queued(), [])

    def test_an_older_host_message_is_not_taken_back_from_another_chat_of_the_tab(self):
        self.host.queue = None
        agy_acp.send_prompt(self.entry, 'one', pool=self.pool)
        ident = self.queued()[0]['id']
        other = '99999999-2222-3333-4444-555555555555'
        self.host.session_id = other  # the tab switched chats: a Cancel from the old page is stale
        for thread in (self.entry['thread'], other):
            with self.subTest(thread), self.assertRaises(agy_acp.HostStale):
                agy_acp.unqueue(dict(self.entry, thread=thread), id=ident, pool=self.pool)
        self.assertEqual([e['text'] for e in held_messages.entries('%42')], ['one'])

    def test_an_older_host_message_is_not_taken_back_without_the_live_chat(self):
        self.host.queue = None
        agy_acp.send_prompt(self.entry, 'one', pool=self.pool)
        ident = self.queued()[0]['id']
        with mock.patch.object(agy_acp, '_require_session', side_effect=agy_acp.HostError('Direct host is not running')), \
                self.assertRaises(agy_acp.HostError):
            agy_acp.unqueue(self.entry, id=ident, pool=self.pool)
        self.assertEqual([e['text'] for e in held_messages.entries('%42')], ['one'])

    def test_an_unreadable_queue_file_sends_nothing_and_holds_the_close(self):
        self.host.queue = None
        agy_acp.send_prompt(self.entry, 'one', pool=self.pool)
        self.host.state, self.host.turn = 'idle', None
        self.host.last_turn = {'stop_reason': 'end_turn', 'error': None, 'ended_at': 5.0}
        prompts = sum(r['op'] == 'prompt' for r in self.host.received)
        held_messages._CACHE.clear()
        with mock.patch.object(Path, 'read_text', side_effect=OSError('busy')):
            with self.assertRaises(RuntimeError):
                agy_acp.send_prompt(self.entry, 'two', pool=self.pool)
            self.assertEqual(sum(r['op'] == 'prompt' for r in self.host.received), prompts)  # never ahead of 'one'
            self.assertEqual(agy_acp._with_held(self.entry, {}, {'state': 'Idle'})['closeHold'], 'unsent')
            self.assertIsNone(agy_acp.finished_at(self.entry, pool=self.pool))
            self.assertEqual(agy_acp.chat_queue(self.entry, pool=self.pool)[0], [])
        self.assertEqual([e['text'] for e in self.queued()], ['one'])

    def test_stop_does_not_run_when_the_hold_cannot_be_saved(self):
        self.host.queue = None
        agy_acp.send_prompt(self.entry, 'one', pool=self.pool)
        with mock.patch.object(held_messages, '_save', side_effect=OSError('disk full')):
            for _ in range(2):  # a retry finds nothing saved either, and refuses again
                with self.assertRaisesRegex(RuntimeError, 'did not stop'):
                    agy_acp.stop_turn(self.entry, turn='turn-1', pool=self.pool)
        self.assertNotIn('cancel', [r['op'] for r in self.host.received])
        held_messages._CACHE.clear()  # a server restart: the turn still runs and its message still waits for it
        self.assertEqual(held_messages.waiting_panes(), ['%42'])
        agy_acp.stop_turn(self.entry, turn='turn-1', pool=self.pool)
        held_messages._CACHE.clear()  # after a Stop that ran, nothing goes out by itself, also after a restart
        self.assertEqual(held_messages.waiting_panes(), [])

    def test_after_stop_an_older_host_message_goes_back_to_the_box(self):
        self.host.queue = None
        agy_acp.send_prompt(self.entry, 'one', pool=self.pool)
        agy_acp.send_prompt(self.entry, 'two', pool=self.pool)
        agy_acp.stop_turn(self.entry, turn='turn-1', pool=self.pool)
        self.host.state, self.host.turn = 'idle', None
        self.assertIsNone(agy_acp.deliver_held(self.entry, pool=self.pool))  # nothing goes out by itself after Stop
        self.assertEqual(agy_acp.take_unsent(self.entry, pool=self.pool), {'restored': 'one\n\ntwo'})
        self.assertEqual(self.queued(), [])

    def test_an_older_host_message_that_may_have_arrived_is_held_not_sent_again(self):
        self.host.queue = None
        agy_acp.send_prompt(self.entry, 'one', pool=self.pool)
        self.host.state, self.host.turn, self.host.lose_prompt_reply = 'idle', None, True
        self.assertEqual(agy_acp.deliver_held(self.entry, pool=self.pool), 'held')
        self.assertEqual([(e['held'], e['unsure']) for e in self.queued()], [(True, True)])
        status = agy_acp.live_status(self.entry, pool=self.pool)
        self.assertEqual((status['state'], status['closeHold']), ('Idle', 'unsent'))
        self.assertEqual(agy_acp.take_unsent(self.entry, pool=self.pool), {})  # the person decides
        self.assertEqual(len(self.queued()), 1)

    def test_an_older_host_message_never_goes_to_another_host_or_chat(self):
        self.host.queue = None
        agy_acp.send_prompt(self.entry, 'one', pool=self.pool)
        self.host.state, self.host.turn = 'idle', None
        with mock.patch.object(held_messages, 'entries',
                               side_effect=lambda pane, real=held_messages.entries: [
                                   dict(e, instance='a' * 32) for e in real(pane)]):
            self.assertEqual(agy_acp.deliver_held(self.entry, pool=self.pool), 'held')
        self.assertTrue(self.queued()[0]['held'])
        self.assertEqual(sum(r['op'] == 'prompt' for r in self.host.received), 1)  # only the refused send
        held_messages.update('%42', self.queued()[0]['id'], held=False)
        self.assertEqual(agy_acp.deliver_held(dict(self.entry, thread='99999999-2222-3333-4444-555555555555'),
                                              pool=self.pool), 'held')
        self.assertEqual(sum(r['op'] == 'prompt' for r in self.host.received), 1)

    def test_a_server_restart_during_a_send_holds_the_message(self):
        self.host.queue = None
        agy_acp.send_prompt(self.entry, 'one', pool=self.pool)
        held_messages.update('%42', self.queued()[0]['id'], sending=True)
        held_messages._CACHE.clear()
        self.assertEqual([(e['held'], e['unsure']) for e in self.queued()], [(True, True)])
        self.assertEqual(held_messages.waiting_panes(), [])

    def test_stop_returns_what_the_host_held_unless_it_may_have_been_sent(self):
        held = {'id': 'h', 'text': 'one', 'time': 1.0, 'held': True, 'sending': False, 'unsure': False}
        self.host.queue = [held, dict(held, id='i', text='two')]
        self.assertEqual(agy_acp.take_unsent(self.entry, pool=self.pool), {'restored': 'one\n\ntwo'})
        self.assertEqual(self.queued(), [])
        self.host.queue = [dict(held, unsure=True)]
        self.assertEqual(agy_acp.take_unsent(self.entry, pool=self.pool), {})
        self.assertEqual([(e['held'], e['unsure']) for e in self.queued()], [(True, True)])

    def test_status_works_while_a_message_waits_and_holds_the_close_when_one_was_not_sent(self):
        waiting = {'id': 'h', 'text': 'one', 'time': 1.0, 'held': False}
        snap = dict(self.host.snapshot(), state='idle', turn=None, queue=[waiting])
        self.assertEqual(agy_acp.build_status(snap)['state'], 'Working')
        status = agy_acp.build_status(dict(snap, queue=[dict(waiting, held=True)]))
        self.assertEqual((status['state'], status['closeHold']), ('Idle', 'unsent'))
        self.assertIn('was not sent', helper_close.background_work_reason(status))
        self.assertNotIn('closeHold', agy_acp.build_status(dict(snap, queue=[])))

    def test_the_page_gets_a_command_with_its_mark_and_no_folder_note(self):
        note = server.shell_log._FOLDER_NOTE % '/srv/other'
        self.host.queue = [{'id': 'a', 'text': '!ls', 'time': 1.0, 'held': False},
                           {'id': 'b', 'text': note + 'two', 'time': 2.0, 'held': False}]
        self.assertEqual([(e['text'], e['kind']) for e in self.queued()], [('!ls', 'queued'), ('two', 'queued')])

    def test_an_open_stream_sees_each_queue_change(self):
        seen = []
        entry = {'id': 'q', 'text': 'one', 'time': 1.0, 'held': False, 'unsure': False}
        session = self.pool.connect('%42', expected_instance=self.host.instance)
        with mock.patch.object(agy_acp, 'POOL', self.pool):
            for queue in ([], [entry], [dict(entry, held=True)], [dict(entry, held=True, unsure=True)]):
                session._on_event({'type': 'queue', 'queue': queue})  # nothing else in the snapshot changes
                seen.append(server.change_signature(self.entry))
            self.assertEqual(server.change_signature(self.entry), seen[-1])
        self.assertEqual(len(set(seen)), 4)

    def test_an_open_stream_sees_a_message_queued_and_taken_back_between_two_checks(self):
        session = self.pool.connect('%42', expected_instance=self.host.instance)
        with mock.patch.object(agy_acp, 'POOL', self.pool):
            session._on_event({'type': 'queue', 'queue': [], 'taken': []})
            before = server.change_signature(self.entry)
            session._on_event({'type': 'queue', 'queue': [], 'taken': ['q0']})
            self.assertNotEqual(server.change_signature(self.entry), before)

    def test_a_tab_with_messages_is_not_finished(self):
        self.host.state, self.host.turn = 'idle', None
        self.host.last_turn = {'stop_reason': 'end_turn', 'error': None, 'ended_at': 5.0}
        self.assertEqual(agy_acp.finished_at(self.entry, pool=self.pool), 5.0)
        for held in (False, True):
            self.host.queue = [{'id': 'q', 'text': 'one', 'time': 1.0, 'held': held}]
            self.assertIsNone(agy_acp.finished_at(self.entry, pool=self.pool))


class ModuleIntegrationTests(unittest.TestCase):
    def test_audit_labels_acp_pane_as_antigravity(self):
        def fake_run(argv, **_kw):
            if argv[-1] == '#{@chat_name}\t#{pane_current_command}':
                return subprocess.CompletedProcess(argv, 0, stdout='Pilot Tab\tpython3\n', stderr='')
            if argv[-1] == '#{@agent_channel}':
                return subprocess.CompletedProcess(argv, 0, stdout='acp\n', stderr='')
            raise AssertionError(f'Unexpected tmux read: {argv}')
        with mock.patch.object(audit, '_TABS', {}), mock.patch.object(audit.subprocess, 'run', side_effect=fake_run):
            actor = audit._resolve_actor({'source': 'agent-cli', 'pane': '%42'})
        self.assertEqual(actor['agent'], 'antigravity')
        self.assertEqual(actor['channel'], 'acp')
        self.assertEqual(actor['tab'], 'Pilot Tab')

    def test_terminal_replies_skips_acp_banner(self):
        read = mock.Mock(side_effect=AssertionError('must not capture ACP pane'))
        terminal_replies.capture_banner({'agent': 'antigravity', 'agent_channel': 'acp', 'process_start': '1'}, read)
        read.assert_not_called()

    def test_push_allows_bound_deny_for_acp_only(self):
        acp_approval = {
            'id': 'acp:' + 'a' * 32 + ':' + 'b' * 32,
            'text': 'echo hi',
            'actionable': True,
            'showWhole': False,
            'options': [
                {'id': 1, 'text': 'Allow', 'kind': 'allow_once'},
                {'id': 2, 'text': 'Deny', 'kind': 'reject_once'},
            ],
            'answers': {'approve': 1, 'reject': 2},
            'acp': {'pane': '%42'},
        }
        self.assertEqual(push.quick_approval(acp_approval), acp_approval['id'])
        sent = []
        clock = _FakeClock()
        notifier = push.Notifier(lambda payload, urgent: sent.append(payload), settle=0, clock=clock)
        acp_entry = {'id': '%42', 'label': 'ACP', 'agent': 'antigravity', 'agent_channel': 'acp', 'thread': 't1'}
        notifier.observe(acp_entry, {'state': 'Approval', 'approval': acp_approval})
        self.assertEqual(len(sent), 1)
        self.assertNotIn('deny', sent[0])

    def test_undo_records_acp_channel_and_refuses_reopen(self):
        entry = {'id': '%42', 'agent': 'antigravity', 'agent_channel': 'acp',
                 'thread': '11111111-2222-3333-4444-555555555555'}
        vals = ['main', '$1', '/tmp', '0', '0'] + [''] * (len(undo.auto_resume.OPTIONS) + len(undo.auto_resume.SESSION_OPTIONS))
        fake_run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, stdout='\t'.join(vals) + '\n', stderr=''))
        with mock.patch.object(undo, '_server', return_value='1:1'), \
                mock.patch.object(undo.auto_resume, 'saved_tab', return_value=None), \
                mock.patch.object(undo.review_links, 'capture_close', return_value=None):
            tab = undo.capture('%42', run=fake_run, entry=entry)
        self.assertEqual(tab['agent'], 'antigravity')
        self.assertEqual(tab['channel'], 'acp')

    def test_helper_close_calls_close_host_before_kill_pane(self):
        order = []

        def fake_close(pane, **_kw):
            order.append(('close_host', pane))

        def fake_run(argv, **_kw):
            if len(argv) > 1 and argv[1] == 'kill-pane':
                order.append(('kill-pane', argv[-1]))
            return subprocess.CompletedProcess(argv, 0, stdout='', stderr='')

        with mock.patch.object(agy_acp, 'close_host', side_effect=fake_close), \
                mock.patch.object(helper_close.auto_resume, 'forget_pane'), \
                mock.patch.object(helper_close.groups, 'closing', return_value=mock.MagicMock(__enter__=lambda s: None, __exit__=lambda s, *a: None)), \
                mock.patch.object(helper_close, 'release_reviews'), \
                mock.patch.object(helper_close, 'release_agy_hooks'):
            helper_close.close_pane('%42', fake_run)
        self.assertEqual(order, [('close_host', '%42'), ('kill-pane', '%42')])

    def test_agent_cli_header_detection(self):
        self.assertTrue(agy_acp.is_agent_cli_request({'X-Tether-Hook': 'abc'}))
        self.assertTrue(agy_acp.is_agent_cli_request({'X-Tether-Client': 'agent-cli'}))
        self.assertTrue(agy_acp.is_agent_cli_request({'X-Tether-Pane': '%1'}))
        self.assertFalse(agy_acp.is_agent_cli_request({'X-Tether-Client': 'web', 'X-Codex-Mobile': '1'}))

    def test_file_edits_label_constant(self):
        self.assertEqual(
            agy_acp.FILE_EDITS_LABEL,
            'File edits run without asking in this mode, except some sensitive files such as .env at the folder root; commands ask.',
        )

    def test_agents_discover_recognizes_acp_pane_and_binds_transcript(self):
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            host = _FakeHostServer(rdir, pane='%42', instance='7' * 32, pid=200)
            self.addCleanup(host.close)
            pool = agy_acp.HostPool()
            self.addCleanup(pool.close_all)
            list_line = ('%42\t$1\tmain\t0.0\t100\t/tmp\t\tACP Tab\t\t\t\t\t\t0'
                         '\t@tether_sleep:\t0\t0\tacp\n')
            fake_run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, stdout=list_line, stderr=''))
            procs = {100: (1, 'zsh'), 200: (100, 'python3'), 201: (200, 'agy')}

            def fake_argv(pid):
                if pid == 200:
                    return [b'python3', b'/srv/server/agy_acp_host.py', b'--cwd', b'/tmp']
                if pid == 201:
                    return [b'agy', b'acp', b'--disable-telemetry']
                return [b'zsh']

            with mock.patch.object(agy_acp, 'POOL', pool), \
                    mock.patch.object(paths, 'acp_runtime', return_value=rdir), \
                    mock.patch.object(agents.procinfo, 'table', return_value=procs), \
                    mock.patch.object(agents.procinfo, 'argv', side_effect=fake_argv), \
                    mock.patch.object(agents, 'claude_registries', return_value=[]), \
                    mock.patch.object(agents, 'process_start', return_value='1000'), \
                    mock.patch.object(agents, 'codex_database', return_value=mock.MagicMock()), \
                    mock.patch.object(agents, 'bind_codex'), \
                    mock.patch.object(agents.sleep_state, 'observe_resume_owners'), \
                    mock.patch.object(agents, 'antigravity_entry', side_effect=AssertionError('TUI entry must not run')), \
                    mock.patch.object(antigravity_provider, 'pane_credential', return_value=None), \
                    mock.patch.object(antigravity_provider, 'pane_root', return_value=Path('/tmp/agy')):
                entries = agents.discover({}, fake_run, repair_zoom=False)
            self.assertEqual(len(entries), 1)
            entry = entries[0]
            self.assertEqual(entry['agent'], 'antigravity')
            self.assertEqual(entry['agent_channel'], 'acp')
            self.assertEqual(entry['thread'], host.session_id)
            self.assertEqual(entry['acp_instance'], host.instance)
            self.assertEqual(entry['acp_socket'], str(host.socket_path))
            self.assertEqual(entry['acp_note'], agy_acp.FILE_EDITS_LABEL)
            self.assertEqual(entry['agy_mode'], 'default')
            self.assertTrue(entry['writable'])
            self.assertIn(host.session_id, entry['transcript'])

    def test_delegate_start_acp_launches_host_sets_options_and_sends_prompt_over_socket(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / 'work'
            work.mkdir()
            settings = root / 'settings.json'
            settings.write_text(json.dumps({'trustedWorkspaces': [os.path.realpath(work)]}))
            rdir = root / 'rt'
            rdir.mkdir()
            host = _FakeHostServer(rdir, pane='%77', instance='8' * 32)
            self.addCleanup(host.close)
            pool = agy_acp.HostPool()
            self.addCleanup(pool.close_all)
            tmux_calls = []

            def fake_run(argv, **_kw):
                tmux_calls.append(argv)
                if 'new-window' in argv:
                    return subprocess.CompletedProcess(argv, 0, stdout='%77\n', stderr='')
                if 'display-message' in argv and '#{pane_dead}\t#{pane_pid}' in argv:
                    return subprocess.CompletedProcess(argv, 0, stdout=f'0\t{os.getpid()}\n', stderr='')
                if 'display-message' in argv and '#{session_id}' in argv:
                    return subprocess.CompletedProcess(argv, 0, stdout='$1\n', stderr='')
                if 'display-message' in argv and '#{@project}' in argv:
                    return subprocess.CompletedProcess(argv, 0, stdout='$1\tmain\taaaaaaaaaaaa\n', stderr='')
                return subprocess.CompletedProcess(argv, 0, stdout='', stderr='')

            entry = {'id': '%1', 'agent': 'claude', 'thread': '11111111-2222-3333-4444-555555555555', 'writable': True}
            body = {'session': '%1', 'thread': entry['thread'], 'agent': 'antigravity', 'channel': 'acp',
                    'message': 'Summarize README'}
            with mock.patch.object(agy_acp, 'POOL', pool), \
                    mock.patch.object(paths, 'acp_runtime', return_value=rdir), \
                    mock.patch.object(agy_acp, 'settings_path_for', return_value=settings), \
                    mock.patch.object(antigravity_provider, 'launch', return_value=None), \
                    mock.patch.object(antigravity_provider, 'status', return_value={'agy_installed': True}), \
                    mock.patch.object(delegate, 'new_window_after', return_value='%77'), \
                    mock.patch('agy_hooks.prepare_launch', side_effect=AssertionError('no TUI hooks on ACP')):
                pane, _name = delegate.start(entry, body, str(work), run=fake_run)
            self.assertEqual(pane, '%77')
            flat = [' '.join(str(x) for x in c) for c in tmux_calls]
            self.assertTrue(any('@agent_channel acp' in s for s in flat))
            self.assertTrue(any('@acp_socket ' + str(host.socket_path) in s for s in flat))
            self.assertTrue(any('agy_acp_host.py' in s for s in flat))
            # First prompt went over the host socket, NOT via -i
            self.assertFalse(any(' -i ' in s for s in flat))
            prompts = [r for r in host.received if r['op'] == 'prompt']
            self.assertEqual(len(prompts), 1)
            self.assertEqual(prompts[0]['text'], 'Summarize README')

    def test_restart_tab_restarts_acp_pane_with_resume_and_ready_check(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / 'work'
            work.mkdir()
            settings = root / 'settings.json'
            settings.write_text(json.dumps({'trustedWorkspaces': [os.path.realpath(work)]}))
            transcript = root / 'transcript.jsonl'
            transcript.write_text('{}\n')
            rdir = root / 'rt'
            rdir.mkdir()
            sid = '11111111-2222-3333-4444-555555555555'
            host = _FakeHostServer(rdir, pane='%42', instance='9' * 32, session_id=sid)
            self.addCleanup(host.close)
            pool = agy_acp.HostPool()
            self.addCleanup(pool.close_all)
            entry = {
                'id': '%42', 'tmux_session': '$1', 'agent': 'antigravity', 'agent_channel': 'acp',
                'acp_instance': host.instance, 'thread': sid, 'transcript': str(transcript),
                'owner_pid': os.getpid(), 'process_start': '1', 'writable': True, 'label': 'ACP',
            }

            def fake_run(argv, **_kw):
                if 'display-message' in argv and '#{default-shell}' in argv:
                    return subprocess.CompletedProcess(argv, 0, stdout='/bin/bash\n', stderr='')
                if 'display-message' in argv and '#{pane_current_command}' in argv:
                    return subprocess.CompletedProcess(argv, 0, stdout='python3\n', stderr='')
                if 'display-message' in argv and '#{pane_dead}\t#{pane_pid}' in argv:
                    return subprocess.CompletedProcess(argv, 0, stdout=f'0\t{os.getpid()}\n', stderr='')
                if 'display-message' in argv and '#{session_id}' in argv:
                    return subprocess.CompletedProcess(argv, 0, stdout='$1\n', stderr='')
                if 'display-message' in argv and '#{@project}' in argv:
                    return subprocess.CompletedProcess(argv, 0, stdout='$1\ts1\taaaaaaaaaaaa\n', stderr='')
                return subprocess.CompletedProcess(argv, 0, stdout='', stderr='')

            new_host = None

            def fake_respawn(_run, _pane, _folder, _shell, _thread, command, _sleep):
                nonlocal new_host
                self.assertIn('--resume', command)
                self.assertIn(sid, command)
                host.close()
                host.ready_path.unlink(missing_ok=True)
                host.socket_path.unlink(missing_ok=True)
                new_host = _FakeHostServer(rdir, pane='%42', instance='a' * 32, session_id=sid)
                self.addCleanup(new_host.close)
                return True

            with mock.patch.object(agy_acp, 'POOL', pool), \
                    mock.patch.object(paths, 'acp_runtime', return_value=rdir), \
                    mock.patch.object(agy_acp, 'settings_path_for', return_value=settings), \
                    mock.patch.object(restart_tab.tmux_merge, 'restart_info',
                                      return_value={'project': 'a' * 12, 'session': 's1'}), \
                    mock.patch.object(restart_tab.sleep_state, 'check_thread_owner'), \
                    mock.patch.object(restart_tab.sleep_state, 'check_thread'), \
                    mock.patch.object(restart_tab.procinfo, 'cwd', return_value=str(work)), \
                    mock.patch.object(restart_tab.audit, 'record') as rec, \
                    mock.patch.object(restart_tab, 'respawn_resume', side_effect=fake_respawn):
                reply = restart_tab.restart(
                    {'pane': '%42', 'thread': sid, 'project': 'a' * 12, 'session': 's1'},
                    sessions=lambda: [entry], forget_sessions=lambda: None, run=fake_run, sleep=lambda _s: None,
                )
            self.assertTrue(reply['started'])
            self.assertEqual(reply['channel'], 'acp')
            self.assertEqual(rec.call_args.kwargs.get('channel'), 'acp')


class ServerHttpRouteTests(unittest.TestCase):
    """Verify server.Handler routes enforce browser-only auth on ACP approvals/questions and refuse raw keys."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.rdir = Path(self.tmp.name)
        self.host = _FakeHostServer(self.rdir, pane='%42', instance='e' * 32)
        self.addCleanup(self.host.close)
        self.pool = agy_acp.HostPool()
        self.addCleanup(self.pool.close_all)
        self.entry = {
            'id': '%42', 'tmux_session': '$1', 'agent': 'antigravity', 'agent_channel': 'acp',
            'acp_instance': self.host.instance, 'thread': self.host.session_id,
            'writable': True, 'owner_pid': os.getpid(), 'process_start': '1', 'label': 'ACP',
        }
        for target, attr, val in (
            (agy_acp, 'POOL', self.pool),
            (paths, 'acp_runtime', mock.Mock(return_value=self.rdir)),
        ):
            p = mock.patch.object(target, attr, val)
            p.start()
            self.addCleanup(p.stop)

    def _post(self, path, body, headers=None):
        raw = json.dumps(body).encode()
        hdrs = {'Content-Type': 'application/json', 'Content-Length': str(len(raw)),
                'Origin': 'http://127.0.0.1:7683', 'X-Codex-Mobile': '1', 'Host': '127.0.0.1:7683'}
        if headers:
            hdrs.update(headers)
        handler = server.Handler.__new__(server.Handler)
        handler.path = path
        handler.command = 'POST'
        handler.headers = hdrs
        handler.client_address = ('127.0.0.1', 50000)
        handler.rfile = io.BytesIO(raw)
        responses = []
        handler.respond = lambda status, payload, *_a, **_kw: responses.append((status, payload))
        handler.deny = lambda: False
        with mock.patch.object(server, 'choose', return_value=self.entry), \
                mock.patch.object(server, 'current_sessions', return_value=[self.entry]), \
                mock.patch.object(server, '_check_tab_write'), \
                mock.patch.object(server.pane_transition, 'check'), \
                mock.patch.object(server.attention.STORE, 'clear'), \
                mock.patch.object(server.audit, 'record'), \
                mock.patch.object(server.subprocess, 'run', side_effect=AssertionError('no tmux on ACP routes')):
            handler.do_POST()
        self.assertEqual(len(responses), 1)
        return responses[0]

    def test_acp_approval_refuses_agent_cli_headers_and_accepts_browser(self):
        self.host.pending = [{
            'kind': 'permission', 'approval_id': 'a' * 32, 'request_id': '1', 'tool_call_id': 'tc-1',
            'tool_call': {'name': 'run_command', 'title': 'echo 1'},
            'options': [
                {'optionId': 'allow', 'name': 'Allow', 'kind': 'allow_once'},
                {'optionId': 'deny', 'name': 'Deny', 'kind': 'reject_once'},
            ],
            'received_at': time.time(),
        }]
        token = f"acp:{self.host.instance}:{'a' * 32}"
        # Agent-CLI headers must be refused with 403 (PROBES.md rule 4)
        for bad_hdr in ({'X-Tether-Hook': 'secret'}, {'X-Tether-Client': 'agent-cli'}, {'X-Tether-Pane': '%1'}):
            status, payload = self._post('/mobile/api/approval', {
                'session': '%42', 'thread': self.host.session_id, 'approval': token, 'choice': 1,
            }, headers=bad_hdr)
            self.assertEqual(status, 403)
            self.assertTrue('browser' in payload['error'].lower() or 'tether page' in payload['error'].lower())
        # Browser request succeeds
        status, payload = self._post('/mobile/api/approval', {
            'session': '%42', 'thread': self.host.session_id, 'approval': token, 'choice': 1,
        }, headers={'X-Tether-Client': 'web'})
        self.assertEqual(status, 200)
        self.assertTrue(payload['accepted'])
        self.assertEqual(self.host.received[-1]['option_id'], 'allow')

    def test_a_prompt_whose_host_reply_is_lost_is_not_sent_again_by_a_replay(self):
        """B1660: the host has the prompt, so the op_id stays claimed. A prompt the host refused can go again."""
        server.write_auth.reset_state()
        self.addCleanup(server.write_auth.reset_state)
        for case, sends in (('lost', 1), ('busy', 2)):
            # An older host refuses a prompt mid-turn. Tether keeps it (B1944), unless it cannot save it.
            cannot_keep = mock.patch.object(held_messages, '_save', side_effect=OSError('disk full'))
            with self.subTest(case=case), contextlib.redirect_stderr(io.StringIO()), cannot_keep:
                self.host.received.clear()
                self.host.lose_prompt_reply = case == 'lost'
                self.host.state = 'idle' if case == 'lost' else 'working'
                body = {'session': '%42', 'thread': self.host.session_id, 'message': 'run check',
                        'op_id': f'op-b1660-{case}'}
                first, again = (self._post('/mobile/api/message', body) for _ in range(2))
                self.assertEqual(sum(r['op'] == 'prompt' for r in self.host.received), sends)
                self.assertEqual((first[0], again[0]), (503, 503))
                if case == 'lost':
                    self.assertEqual(first[1]['error'], terminal_input.DeliveryUncertain.HOST_MESSAGE)
                    self.assertEqual(first[1]['code'], 'delivery-unconfirmed')
                    self.assertEqual(again[1], {**first[1], 'replayed': True})
                else:
                    self.assertNotIn('code', first[1])
                    self.assertNotIn('replayed', again[1])

    def test_a_queued_message_returns_its_host_id_to_the_page(self):
        """B1942: the page binds its bubble to this id at once, so a Cancel elsewhere before its next read still clears it."""
        self.host.state, self.host.queue = 'working', []
        body = {'session': '%42', 'thread': self.host.session_id, 'message': 'ok'}
        patcher = mock.patch.object(server, 'task_user_delivery')  # it reads the tmux pane
        patcher.start()
        self.addCleanup(patcher.stop)
        with contextlib.redirect_stderr(io.StringIO()):
            status, payload = self._post('/mobile/api/message', body)
        self.assertEqual((status, payload.get('delivery'), payload.get('queue_id')), (200, 'queued', 'q0'), payload)
        self.host.state, self.host.queue = 'idle', []
        with contextlib.redirect_stderr(io.StringIO()):
            status, payload = self._post('/mobile/api/message', dict(body, message='now'))
        self.assertEqual(status, 200, payload)
        self.assertNotIn('queue_id', payload)

    def test_only_the_users_message_can_clear_a_direct_tab(self):
        """B2011: an agent's /clear goes to the agent, which refuses it. A refused clear answers with its reason."""
        server.write_auth.reset_state()
        self.addCleanup(server.write_auth.reset_state)
        body = {'session': '%42', 'thread': self.host.session_id, 'message': '/clear'}
        for from_mak in (True, False):
            with self.subTest(from_mak=from_mak), mock.patch.object(server, '_mak_delivery', return_value=from_mak), \
                    mock.patch.object(server, 'send_text', return_value='submitted') as send:
                self.assertEqual(self._post('/mobile/api/message', body)[0], 200)
                self.assertEqual(send.call_args.kwargs.get('clear'), True if from_mak else None)
        refused = server.restart_tab.Refused(409, 'This chat is already empty.')
        with mock.patch.object(server, '_mak_delivery', return_value=True), \
                mock.patch.object(server, 'send_text', side_effect=refused):
            self.assertEqual(self._post('/mobile/api/message', body), (409, {'error': 'This chat is already empty.'}))

    def test_acp_ask_answer_route_and_key_refusal(self):
        self.host.pending = [{
            'kind': 'elicitation', 'approval_id': 'b' * 32, 'request_id': 'q-5', 'tool_call_id': 'tc-q',
            'elicitation': {
                'message': 'Pick color',
                'requestedSchema': {'type': 'object', 'properties': {
                    'q0': {'type': 'string', 'description': 'Color?', 'enum': ['Red', 'Blue']},
                }},
            },
            'received_at': time.time(),
        }]
        token = f"acp:{self.host.instance}:{'b' * 32}"
        status, _ = self._post('/mobile/api/ask-answer', {
            'session': '%42', 'thread': self.host.session_id, 'id': token, 'nonce': 'q-5',
            'choice': 'answer', 'answers': {'Color?': 'Blue'},
        }, headers={'X-Tether-Client': 'agent-cli'})
        self.assertEqual(status, 403)

        status, payload = self._post('/mobile/api/ask-answer', {
            'session': '%42', 'thread': self.host.session_id, 'id': token, 'nonce': 'q-5',
            'choice': 'answer', 'answers': {'Color?': 'Blue'},
        }, headers={'X-Tether-Client': 'web'})
        self.assertEqual(status, 200)
        self.assertEqual(payload, {'status': 'submitted'})
        self.assertEqual(self.host.received[-1]['op'], 'answer_elicitation')
        self.assertEqual(self.host.received[-1]['content'], {'q0': 'Blue'})

        # Raw non-Stop keys on /mobile/api/key must refuse with 409
        status, payload = self._post('/mobile/api/key', {
            'session': '%42', 'thread': self.host.session_id, 'key': 'Enter',
        })
        self.assertEqual(status, 409)
        self.assertIn('direct connection', payload['error'])

        # Mode switch via /mobile/api/mode goes to host socket
        status, payload = self._post('/mobile/api/mode', {
            'session': '%42', 'thread': self.host.session_id, 'mode': 'auto',
        })
        self.assertEqual(status, 200)
        self.assertEqual(payload['mode'], 'auto')


class ReviewR1RegressionTests(unittest.TestCase):
    """One regression test per Codex r1 finding (#1-#15), each designed to fail on b428b390."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.rdir = Path(self.tmp.name)

    def test_r1_01_sole_host_outside_pane_tree_refused_and_wait_ready_binds_tree(self):
        old_host = _FakeHostServer(self.rdir, pane='%42', instance='1' * 32, pid=11111)
        self.addCleanup(old_host.close)
        pool = agy_acp.HostPool(pid_gone=lambda _pid: False)
        self.addCleanup(pool.close_all)
        # Sole live host whose pid is NOT in the selected pane's process tree must be refused.
        self.assertIsNone(pool.connect('%42', allowed_pids={22222}, runtime_dir=self.rdir))
        self.assertIsNotNone(pool.connect('%42', allowed_pids={11111}, runtime_dir=self.rdir))

        # wait_ready() must read the pane's process tree and never bind an older host outside that tree.
        def fake_run(argv, **_kw):
            if '#{pane_dead}\t#{pane_pid}' in argv:
                return subprocess.CompletedProcess(argv, 0, stdout='0\t22222\n', stderr='')
            if '#{pane_dead}\t#{pane_current_command}' in argv:
                return subprocess.CompletedProcess(argv, 0, stdout='0\tzsh\n', stderr='')
            return subprocess.CompletedProcess(argv, 0, stdout='', stderr='')

        with mock.patch.object(agy_acp.procinfo, 'table', return_value={22222: (1, 'zsh')}):
            with self.assertRaises(agy_acp.HostError):
                agy_acp.wait_ready('%42', timeout=0.25, run=fake_run, runtime_dir=self.rdir, pool=pool,
                                   sleep=lambda _s: time.sleep(0.02))

    def test_r1_02_tui_antigravity_with_agy_acp_subprocess_stays_tui(self):
        # Normal TUI Antigravity tab (no @agent_channel, no ready file) running an `agy acp` subprocess.
        list_line = ('%55\t$1\tmain\t0.0\t100\t/tmp\t\tTUI Tab\t\t\t\t\t\t0'
                     '\t@tether_sleep:\t0\t0\t\n')
        fake_run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, stdout=list_line, stderr=''))
        procs = {100: (1, 'zsh'), 200: (100, 'agy'), 201: (200, 'agy')}

        def fake_argv(pid):
            if pid == 200:
                return [b'agy']
            if pid == 201:
                return [b'agy', b'acp', b'--disable-telemetry']
            return [b'zsh']

        tui_called = []

        def fake_tui_entry(pids, *, cwd=None, root=None):
            tui_called.append(list(pids))
            return {'thread': '11111111-2222-3333-4444-555555555555', 'writable': True, 'owner_pid': pids[0]}

        with mock.patch.object(paths, 'acp_runtime', return_value=self.rdir), \
                mock.patch.object(agents.procinfo, 'table', return_value=procs), \
                mock.patch.object(agents.procinfo, 'argv', side_effect=fake_argv), \
                mock.patch.object(agents, 'claude_registries', return_value=[]), \
                mock.patch.object(agents, 'process_start', return_value='1000'), \
                mock.patch.object(agents, 'codex_database', return_value=mock.MagicMock()), \
                mock.patch.object(agents, 'bind_codex'), \
                mock.patch.object(agents.sleep_state, 'observe_resume_owners'), \
                mock.patch.object(agents, 'antigravity_entry', side_effect=fake_tui_entry), \
                mock.patch.object(antigravity_provider, 'pane_credential', return_value=None), \
                mock.patch.object(antigravity_provider, 'pane_mode', return_value='default'), \
                mock.patch.object(antigravity_provider, 'pane_root', return_value=Path('/tmp/agy')):
            entries = agents.discover({}, fake_run, repair_zoom=False)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]['agent'], 'antigravity')
        self.assertNotIn('agent_channel', entries[0])
        self.assertTrue(entries[0]['writable'])
        self.assertEqual(tui_called, [[200, 201]])

    def test_r1_03_conflicting_approval_selectors_refused(self):
        host = _FakeHostServer(self.rdir, pane='%42', instance='3' * 32)
        self.addCleanup(host.close)
        host.pending = [{
            'kind': 'permission', 'approval_id': 'a' * 32, 'request_id': '1', 'tool_call_id': 'tc-1',
            'tool_call': {'name': 'run_command', 'title': 'rm -rf /tmp/x'},
            'options': [
                {'optionId': 'allow', 'name': 'Allow', 'kind': 'allow_once'},
                {'optionId': 'deny', 'name': 'Deny', 'kind': 'reject_once'},
            ],
            'received_at': time.time(),
        }]
        pool = agy_acp.HostPool()
        self.addCleanup(pool.close_all)
        entry = {'id': '%42', 'agent': 'antigravity', 'agent_channel': 'acp',
                 'acp_instance': host.instance, 'thread': host.session_id}
        token = f"acp:{host.instance}:{'a' * 32}"
        with mock.patch.object(paths, 'acp_runtime', return_value=self.rdir):
            # Conflicting action + choice + option_id must be refused, never silently favor option_id.
            with self.assertRaises(ValueError):
                agy_acp.answer_approval(entry, token, action='reject', choice=2, option_id='allow', pool=pool)
            with self.assertRaises(ValueError):
                agy_acp.answer_approval(entry, token, choice=2, option_id='allow', pool=pool)
            with self.assertRaises(ValueError):
                agy_acp.answer_approval(entry, token, action='approve', choice=2, pool=pool)
            self.assertEqual([r for r in host.received if r['op'] == 'answer'], [])
            # Agreeing selectors succeed.
            agy_acp.answer_approval(entry, token, action='reject', choice=2, option_id='deny', pool=pool)
        answers = [r for r in host.received if r['op'] == 'answer']
        self.assertEqual(len(answers), 1)
        self.assertEqual(answers[0]['option_id'], 'deny')

    def test_r1_04_multiselect_custom_answer_never_split_on_commas(self):
        elicitation = {
            'message': 'Confirm',
            'requestedSchema': {
                'type': 'object',
                'properties': {
                    'q0': {
                        'type': 'array',
                        'description': 'Ready to proceed?',
                        'items': {'type': 'string', 'enum': ['Yes', 'No']},
                    },
                    'q0_other': {'type': 'string'},
                },
            },
        }
        # Separate selected + other preserves comma-containing custom text intact.
        content = agy_acp._build_elicitation_content(elicitation, {
            'Ready to proceed?': {'selected': [], 'other': 'No, not yet'},
        })
        self.assertEqual(content, {'q0_other': 'No, not yet'})
        self.assertNotIn('q0', content)
        # Raw comma-joined string on multi-select must be refused.
        with self.assertRaises(ValueError):
            agy_acp._build_elicitation_content(elicitation, {'Ready to proceed?': 'No, not yet'})
        # Claude ask_bridge also accepts structured selected + other cleanly.
        claude_q = [{'question': 'Ready to proceed?', 'header': 'Check', 'multiSelect': True,
                     'options': [{'label': 'Yes'}, {'label': 'No'}]}]
        self.assertEqual(
            ask_bridge.answer_input(claude_q, {'Ready to proceed?': {'selected': ['Yes'], 'other': 'No, not yet'}}),
            {'Ready to proceed?': 'Yes, No, not yet'},
        )

    def test_r1_05_stop_requires_exact_turn_token_and_refuses_stale_turn(self):
        host = _FakeHostServer(self.rdir, pane='%42', instance='5' * 32)
        self.addCleanup(host.close)
        host.state = 'working'
        host.turn = {'token': 'turn-B', 'started_at': time.time(), 'sent': True, 'cancelling': False}
        pool = agy_acp.HostPool()
        self.addCleanup(pool.close_all)
        entry = {'id': '%42', 'agent': 'antigravity', 'agent_channel': 'acp',
                 'acp_instance': host.instance, 'thread': host.session_id}
        with mock.patch.object(paths, 'acp_runtime', return_value=self.rdir):
            # Missing turn token -> refused.
            with self.assertRaises(agy_acp.HostStale):
                agy_acp.stop_turn(entry, pool=pool)
            # Stale turn-A while turn-B is active -> refused, turn-B not cancelled.
            with self.assertRaises(agy_acp.HostStale):
                agy_acp.stop_turn(entry, turn='turn-A', pool=pool)
            self.assertEqual([r for r in host.received if r['op'] == 'cancel'], [])
            # Exact displayed turn-B -> cancelled.
            agy_acp.stop_turn(entry, turn='turn-B', pool=pool)
        cancels = [r for r in host.received if r['op'] == 'cancel']
        self.assertEqual(len(cancels), 1)
        self.assertEqual(cancels[0]['turn'], 'turn-B')

    def test_r1_06_handoff_refused_and_never_cancels_elicitation(self):
        host = _FakeHostServer(self.rdir, pane='%42', instance='6' * 32)
        self.addCleanup(host.close)
        host.pending = [{
            'kind': 'elicitation', 'approval_id': 'c' * 32, 'request_id': 'q-9', 'tool_call_id': 'tc-q',
            'elicitation': {
                'message': 'Pick',
                'requestedSchema': {'type': 'object', 'properties': {
                    'q0': {'type': 'string', 'description': 'Choice?', 'enum': ['A', 'B']},
                }},
            },
            'received_at': time.time(),
        }]
        pool = agy_acp.HostPool()
        self.addCleanup(pool.close_all)
        entry = {'id': '%42', 'agent': 'antigravity', 'agent_channel': 'acp',
                 'acp_instance': host.instance, 'thread': host.session_id}
        token = f"acp:{host.instance}:{'c' * 32}"
        with mock.patch.object(paths, 'acp_runtime', return_value=self.rdir):
            with self.assertRaises(ValueError):
                agy_acp.answer_question(entry, {'id': token, 'nonce': 'q-9', 'choice': 'handoff'}, pool=pool)
        self.assertEqual([r for r in host.received if r['op'] == 'answer_elicitation'], [])
        self.assertEqual(len(host.pending), 1)

    def test_r1_07_real_host_preserves_security_warning_on_approval_options(self):
        sent = []
        clock = _FakeClock()
        host = agy_acp_host.Host(
            cwd='/tmp', pane='%42', agy_argv=['agy', 'acp'], gate=_FakeGate(),
            runtime_dir=str(self.rdir), out=io.StringIO(), clock=clock, monotonic=clock,
        )
        host.session_id = '11111111-2222-3333-4444-555555555555'
        host.config_options = json.loads(json.dumps(CONFIG_OPTIONS))
        host.state = 'working'
        host.turn = {'token': 'turn-w', 'started_at': clock(), 'sent': True, 'cancelling': False}
        host._attach(lambda view: (sent.append(bytes(view)), len(view))[1])
        host.on_agent_request('perm-1', 'session/request_permission', {
            'sessionId': host.session_id,
            'toolCall': {'toolCallId': 'tc-warn', 'name': 'run_command', 'kind': 'execute',
                         'title': 'curl example.com', 'rawInput': {'CommandLine': 'curl example.com'}},
            'options': [
                {'optionId': 'allow_once', 'name': 'Allow', 'kind': 'allow_once'},
                {'optionId': 'allow_always', 'name': 'Always allow', 'kind': 'allow_always',
                 '_meta': {'securityWarning': 'Allows future commands without asking.'}},
                {'optionId': 'reject_once', 'name': 'Deny', 'kind': 'reject_once'},
            ],
        })
        snap = host.snapshot()
        self.assertEqual(snap['pending'][0]['options'][1]['_meta']['securityWarning'],
                         'Allows future commands without asking.')
        status = agy_acp.build_status(snap)
        self.assertEqual(status['approval']['options'][1]['detail'], 'Allows future commands without asking.')

    def test_r1_08_task_tree_answer_answers_acp_helper_menu_question(self):
        host = _FakeHostServer(self.rdir, pane='%42', instance='8' * 32)
        self.addCleanup(host.close)
        host.pending = [{
            'kind': 'permission', 'approval_id': 'f' * 32, 'request_id': '9', 'tool_call_id': 'tc-ask',
            'tool_call': {'name': 'ask_question', 'kind': 'question', 'title': 'Continue migration?'},
            'options': [
                {'optionId': 'yes_opt', 'name': 'Proceed', 'kind': 'allow_once'},
                {'optionId': 'no_opt', 'name': 'Cancel', 'kind': 'reject_once'},
            ],
            'received_at': time.time(),
        }]
        transcript = self.rdir / 'transcript.jsonl'
        transcript.write_text('{}\n')
        pool = agy_acp.HostPool()
        self.addCleanup(pool.close_all)
        entry = {'id': '%42', 'agent': 'antigravity', 'agent_channel': 'acp',
                 'acp_instance': host.instance, 'thread': host.session_id,
                 'transcript': str(transcript), 'writable': True, 'pending_conversation': False}

        def fake_run(argv, **_kw):
            if '#{pane_dead}\t#{pane_pid}' in argv:
                return subprocess.CompletedProcess(argv, 0, stdout=f'0\t{os.getpid()}\n', stderr='')
            return subprocess.CompletedProcess(argv, 0, stdout='', stderr='')

        with mock.patch.object(agy_acp, 'POOL', pool), \
                mock.patch.object(paths, 'acp_runtime', return_value=self.rdir):
            row = agy_acp.live_status(entry)
            digest = task_tree_answer.prompt_digest(entry, row, reply_turn=lambda _e: ('', None))
            self.assertIsNotNone(digest)
            res = task_tree_answer.answer(
                {'digest': digest, 'choice': 1}, entry,
                run=fake_run, status=lambda e: agy_acp.live_status(e),
                send=lambda *_a: (_ for _ in ()).throw(AssertionError('send must not be called')),
                reply_turn=lambda _e: ('', None),
            )
        self.assertEqual(res, {'ok': True})
        answers = [r for r in host.received if r['op'] == 'answer']
        self.assertEqual(len(answers), 1)
        self.assertEqual(answers[0]['option_id'], 'yes_opt')

    def test_r1_09_acp_and_tui_model_cache_keys_separate(self):
        # Backend model_options marks channel='acp' with slug IDs; UI modelOptions.ts separates cache keys.
        host = _FakeHostServer(self.rdir, pane='%42', instance='9' * 32)
        self.addCleanup(host.close)
        pool = agy_acp.HostPool()
        self.addCleanup(pool.close_all)
        entry = {'id': '%42', 'agent': 'antigravity', 'agent_channel': 'acp',
                 'acp_instance': host.instance, 'thread': host.session_id}
        with mock.patch.object(paths, 'acp_runtime', return_value=self.rdir):
            opts = agy_acp.model_options(entry, pool=pool)
        self.assertEqual(opts['channel'], 'acp')
        self.assertEqual(opts['models'][0]['id'], 'gemini-4-neon')
        ui_src = (Path(__file__).resolve().parent.parent / 'ui' / 'src' / 'modelOptions.ts').read_text(encoding='utf-8')
        self.assertIn('modelCacheKey', ui_src)
        self.assertIn("agent_channel === 'acp'", ui_src)

    def test_r1_10_model_picker_dry_run_never_sends_set_config(self):
        host = _FakeHostServer(self.rdir, pane='%42', instance='a' * 32)
        self.addCleanup(host.close)
        pool = agy_acp.HostPool()
        self.addCleanup(pool.close_all)
        entry = {'id': '%42', 'agent': 'antigravity', 'agent_channel': 'acp',
                 'acp_instance': host.instance, 'thread': host.session_id}
        with mock.patch.object(agy_acp, 'POOL', pool), \
                mock.patch.object(paths, 'acp_runtime', return_value=self.rdir):
            preview = model_picker.apply(entry, 'gemini-4-carbon', confirm=False, label='Gemini 4 Carbon')
            effort_preview = model_picker.apply(entry, 'gemini-4-neon', effort='low', active=True,
                                                confirm=False, label='Gemini 4 Neon')
        self.assertTrue(preview['dry_run'])
        self.assertEqual(preview['model'], 'Gemini 4 Carbon')
        self.assertTrue(effort_preview['dry_run'])
        self.assertEqual(effort_preview['effort'], 'low')
        self.assertEqual([r for r in host.received if r['op'] == 'set_config'], [])

    def test_r1_11_fresh_acp_tab_sets_project_rev_and_allows_real_restart_info(self):
        work = self.rdir / 'work'
        work.mkdir()
        settings = self.rdir / 'settings.json'
        settings.write_text(json.dumps({'trustedWorkspaces': [os.path.realpath(work)]}))
        transcript = self.rdir / 'transcript.jsonl'
        transcript.write_text('{}\n')
        sid = '11111111-2222-3333-4444-555555555555'
        host = _FakeHostServer(self.rdir, pane='%77', instance='b' * 32, session_id=sid)
        self.addCleanup(host.close)
        pool = agy_acp.HostPool()
        self.addCleanup(pool.close_all)
        proj_a = 'a' * 12
        proj_b = 'b' * 12
        pane_opts = {}
        current_project = {'id': proj_a}

        def fake_run(argv, **_kw):
            if 'set-option' in argv and '@project_rev' in argv:
                pane_opts['@project_rev'] = argv[-1]
                return subprocess.CompletedProcess(argv, 0, stdout='', stderr='')
            if 'display-message' in argv:
                fmt = argv[-1]
                if fmt == '#{session_id}':
                    return subprocess.CompletedProcess(argv, 0, stdout='$1\n', stderr='')
                if fmt == '#{session_id}\t#{session_name}\t#{@project}':
                    return subprocess.CompletedProcess(argv, 0, stdout=f"$1\ts1\t{current_project['id']}\n", stderr='')
                if fmt == '#{session_id}\t#{@project_rev}\t#{@project}\t#{session_name}':
                    rev = pane_opts.get('@project_rev', '')
                    return subprocess.CompletedProcess(argv, 0, stdout=f"$1\t{rev}\t{current_project['id']}\ts1\n", stderr='')
                if fmt == '#{pane_dead}\t#{pane_pid}':
                    return subprocess.CompletedProcess(argv, 0, stdout=f'0\t{os.getpid()}\n', stderr='')
                if fmt == '#{default-shell}':
                    return subprocess.CompletedProcess(argv, 0, stdout='/bin/bash\n', stderr='')
                if fmt == '#{pane_current_command}':
                    return subprocess.CompletedProcess(argv, 0, stdout='python3\n', stderr='')
            return subprocess.CompletedProcess(argv, 0, stdout='', stderr='')

        starter = {'id': '%1', 'agent': 'claude', 'thread': sid, 'writable': True}
        body = {'session': '%1', 'thread': sid, 'agent': 'antigravity', 'channel': 'acp', 'message': 'Hi'}
        with mock.patch.object(agy_acp, 'POOL', pool), \
                mock.patch.object(paths, 'acp_runtime', return_value=self.rdir), \
                mock.patch.object(agy_acp, 'settings_path_for', return_value=settings), \
                mock.patch.object(antigravity_provider, 'launch', return_value=None), \
                mock.patch.object(antigravity_provider, 'status', return_value={'agy_installed': True}), \
                mock.patch.object(delegate, 'new_window_after', return_value='%77'), \
                mock.patch.object(projects, 'meta', side_effect=lambda pid: {'name': f'Proj {pid[:2]}', 'revision': 0}):
            pane, _ = delegate.start(starter, body, str(work), run=fake_run)
        self.assertEqual(pane, '%77')
        self.assertEqual(pane_opts.get('@project_rev'), f'{proj_a}:0')

        # Turn finishes, then tab moves to proj_b; real tmux_merge.restart_info (NOT mocked!) must see the move.
        host.state = 'idle'
        host.turn = None
        current_project['id'] = proj_b
        info = tmux_merge.restart_info(fake_run, '%77', '$1')
        self.assertIsNotNone(info)
        self.assertEqual(info['project'], proj_b)

        acp_entry = {'id': '%77', 'tmux_session': '$1', 'agent': 'antigravity', 'agent_channel': 'acp',
                     'acp_instance': host.instance, 'thread': sid, 'transcript': str(transcript),
                     'owner_pid': os.getpid(), 'process_start': '1', 'writable': True, 'label': 'ACP'}

        def fake_respawn(*_a):
            host.close()
            host.ready_path.unlink(missing_ok=True)
            host.socket_path.unlink(missing_ok=True)
            new_h = _FakeHostServer(self.rdir, pane='%77', instance='c' * 32, session_id=sid)
            self.addCleanup(new_h.close)
            return True

        with mock.patch.object(agy_acp, 'POOL', pool), \
                mock.patch.object(paths, 'acp_runtime', return_value=self.rdir), \
                mock.patch.object(agy_acp, 'settings_path_for', return_value=settings), \
                mock.patch.object(projects, 'meta', side_effect=lambda pid: {'name': f'Proj {pid[:2]}', 'revision': 0}), \
                mock.patch.object(restart_tab.sleep_state, 'check_thread_owner'), \
                mock.patch.object(restart_tab.sleep_state, 'check_thread'), \
                mock.patch.object(restart_tab.procinfo, 'cwd', return_value=str(work)), \
                mock.patch.object(restart_tab.audit, 'record'), \
                mock.patch.object(restart_tab, 'respawn_resume', side_effect=fake_respawn):
            reply = restart_tab.restart(
                {'pane': '%77', 'thread': sid, 'project': proj_b, 'session': 's1'},
                sessions=lambda: [acp_entry], forget_sessions=lambda: None, run=fake_run, sleep=lambda _s: None,
            )
        self.assertTrue(reply['started'])
        self.assertEqual(pane_opts.get('@project_rev'), f'{proj_b}:0')

    def test_r1_12_socket_connect_obeys_deadline_on_full_accept_queue(self):
        # Create a listening AF_UNIX socket and never accept(), filling its listen queue.
        inst = 'd' * 32
        sock_path = self.rdir / f'{inst}.sock'
        ready_path = self.rdir / f'{inst}.ready.json'
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(srv.close)
        srv.bind(str(sock_path))
        srv.listen(1)
        fillers = []
        self.addCleanup(lambda: [s.close() for s in fillers])
        for _ in range(16):
            c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            c.setblocking(False)
            try:
                c.connect(str(sock_path))
                fillers.append(c)
            except (BlockingIOError, OSError):
                c.close()
                break
        ready_path.write_text(json.dumps({
            'instance': inst, 'pid': os.getpid(), 'pane': '%42', 'socket': str(sock_path), 'session_id': 's1',
        }))
        started = time.monotonic()
        with self.assertRaises((TimeoutError, OSError)):
            agy_acp_host.HostClient(sock_path, connect_timeout=0.15)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.0)

        pool = agy_acp.HostPool()
        self.addCleanup(pool.close_all)
        started = time.monotonic()
        self.assertIsNone(pool.connect('%42', runtime_dir=self.rdir, timeout=0.2))
        self.assertLess(time.monotonic() - started, 1.0)

    def test_r1_13_cli_timeout_exceeds_server_acp_start_budget_and_late_host_gets_no_prompt(self):
        # Server total budget must stay under even ordinary 30s callers, and CLI --channel acp timeout must exceed it.
        server_budget = agy_acp.START_READY_TIMEOUT + agy_acp.START_PROMPT_TIMEOUT
        self.assertLess(server_budget, 30.0)
        cli_src = (Path(__file__).resolve().parent / 'agent_tab_cli.py').read_text(encoding='utf-8')
        self.assertIn("60 if body['action'] in ('send', 'start')", cli_src)

        # Simulate a late host that becomes ready AFTER wait_ready's deadline: must close pane and never send prompt.
        work = self.rdir / 'work'
        work.mkdir()
        settings = self.rdir / 'settings.json'
        settings.write_text(json.dumps({'trustedWorkspaces': [os.path.realpath(work)]}))
        closed = []
        pool = agy_acp.HostPool()
        self.addCleanup(pool.close_all)

        def fake_run(argv, **_kw):
            if '#{pane_dead}\t#{pane_pid}' in argv:
                return subprocess.CompletedProcess(argv, 0, stdout=f'0\t{os.getpid()}\n', stderr='')
            if '#{pane_dead}\t#{pane_current_command}' in argv:
                return subprocess.CompletedProcess(argv, 0, stdout='0\tpython3\n', stderr='')
            return subprocess.CompletedProcess(argv, 0, stdout='', stderr='')

        entry = {'id': '%1', 'agent': 'claude', 'thread': '11111111-2222-3333-4444-555555555555', 'writable': True}
        body = {'session': '%1', 'thread': entry['thread'], 'agent': 'antigravity', 'channel': 'acp', 'message': 'Late'}
        with mock.patch.object(agy_acp, 'POOL', pool), \
                mock.patch.object(agy_acp, 'START_READY_TIMEOUT', 0.15), \
                mock.patch.object(paths, 'acp_runtime', return_value=self.rdir), \
                mock.patch.object(agy_acp, 'settings_path_for', return_value=settings), \
                mock.patch.object(antigravity_provider, 'launch', return_value=None), \
                mock.patch.object(antigravity_provider, 'status', return_value={'agy_installed': True}), \
                mock.patch.object(delegate, 'new_window_after', return_value='%88'), \
                mock.patch.object(delegate.helper_close, 'close_pane', side_effect=lambda p, _r: closed.append(p)):
            with self.assertRaises(agy_acp.HostError):
                delegate.start(entry, body, str(work), run=fake_run)
        self.assertEqual(closed, ['%88'])

    def test_a_direct_start_lets_other_sends_run_while_the_host_starts(self):
        # B1796: the wait takes up to 28 s, and every chat send waits for the send lock.
        work = self.rdir / 'work'
        work.mkdir()
        settings = self.rdir / 'settings.json'
        settings.write_text(json.dumps({'trustedWorkspaces': [os.path.realpath(work)]}))
        lock, seen = send_timing.SendLock(), []

        def look(step):
            seen.append((step, lock.locked(), pane_transition.reason('%88')))

        class Session:
            def snapshot(self):
                return {'session_id': 's1'}

            def call(self, *_a, **_kw):
                look('prompt')
                return answer

        def ready(*_a, **_kw):
            look('ready')
            return Session()

        entry = {'id': '%1', 'agent': 'claude', 'thread': '11111111-2222-3333-4444-555555555555', 'writable': True,
                 'transcript': '/none.jsonl'}
        body = {'session': '%1', 'thread': entry['thread'], 'agent': 'antigravity', 'channel': 'acp', 'message': 'Task'}
        run = lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, stdout='', stderr='')
        with mock.patch.object(agy_acp, 'settings_path_for', return_value=settings), \
                mock.patch.object(antigravity_provider, 'launch', return_value=None), \
                mock.patch.object(antigravity_provider, 'status', return_value={'agy_installed': True}), \
                mock.patch.object(delegate, 'new_window_after', return_value='%88'), \
                mock.patch.object(agy_acp, 'wait_ready', side_effect=ready), \
                mock.patch.object(delegate.helper_close, 'close_pane', side_effect=lambda *_: look('close')):
            answer = {'ok': True}
            with lock:
                self.assertEqual(delegate.start(entry, body, str(work), run=run, send_lock=lock)[0], '%88')
                self.assertTrue(lock.locked())
            waiting = [('ready', False, pane_transition.STARTING), ('prompt', False, pane_transition.STARTING)]
            self.assertEqual(seen, waiting)
            seen.clear()
            answer = {'ok': False, 'error': 'refused'}
            with lock, self.assertRaisesRegex(RuntimeError, 'refused'):
                delegate.start(entry, body, str(work), run=run, send_lock=lock)
            self.assertEqual(seen, [*waiting, ('close', True, None)])  # the close has the lock again
            # A review link needs the source tab as it was before the wait. The new tab closes otherwise.
            answer, review = {'ok': True}, dict(body, review='new')
            for name, source, ok in (('same', entry, True), ('closed', None, False),
                                     ('other chat', dict(entry, thread='new'), False)):
                with self.subTest(name), mock.patch.object(delegate.review_links, 'add') as add, lock:
                    seen.clear()

                    def reread(panes):
                        self.assertEqual((panes, lock.locked()), (['%1'], True))
                        return [source] if source else []
                    if ok:
                        delegate.start(entry, review, str(work), run=run, send_lock=lock, reread=reread)
                    else:
                        with self.assertRaisesRegex(ValueError, 'closed or changed its chat'):
                            delegate.start(entry, review, str(work), run=run, send_lock=lock, reread=reread)
                    self.assertEqual((add.called, seen[2:]), (ok, [] if ok else [('close', True, None)]))
        self.assertFalse(lock.locked())

    def test_the_start_lease_lasts_until_the_lock_is_back(self):
        # A lease with a time limit could end while this waits for the lock, and a send would reach a half-made tab.
        lock = send_timing.SendLock()
        with mock.patch.object(pane_transition, 'claim', wraps=pane_transition.claim) as claim, lock:
            with delegate.starting('%88', lock):
                self.assertEqual(pane_transition.reason('%88'), pane_transition.STARTING)
            self.assertIsNone(pane_transition.reason('%88'))
        self.assertEqual(claim.call_args.args[2], float('inf'))

    def test_r1_14_audit_resolve_actor_preserves_acp_channel_on_deferred_close(self):
        # Deferred self-close passes an already captured actor with tab + agent + channel after the pane closed.
        captured = {'source': 'agent-cli', 'pane': '%42', 'tab': 'ACP Worker', 'agent': 'antigravity', 'channel': 'acp'}
        with mock.patch.object(audit, '_tab_name', return_value=(None, None, None)):
            resolved = audit._resolve_actor(captured)
        self.assertEqual(resolved['tab'], 'ACP Worker')
        self.assertEqual(resolved['agent'], 'antigravity')
        self.assertEqual(resolved.get('channel'), 'acp')

    def test_r1_15_acp_note_present_in_chat_and_rendered_in_both_uis(self):
        entry = {'id': '%42', 'agent': 'antigravity', 'agent_channel': 'acp',
                 'acp_note': agy_acp.FILE_EDITS_LABEL, 'writable': False, 'thread': None}
        snap = server.snapshot(entry)
        self.assertEqual(snap.get('acp_note'), agy_acp.FILE_EDITS_LABEL)
        self.assertEqual(snap.get('agent_channel'), 'acp')
        root = Path(__file__).resolve().parent.parent
        chat_tsx = (root / 'ui' / 'src' / 'Chat.tsx').read_text(encoding='utf-8')
        self.assertIn('acp_note', chat_tsx)
        self.assertIn("'acp-note'", chat_tsx)
        legacy_js = (root / 'server' / 'app.js').read_text(encoding='utf-8')
        self.assertIn('data.acp_note', legacy_js)
        self.assertIn("'acp-note'", legacy_js)


class ReviewR2RegressionTests(unittest.TestCase):
    """Regression tests for Codex r2 open (#7, #13) and new (#16-#22) findings."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.rdir = Path(self.tmp.name)

    def test_r2_07_legacy_and_task_needs_render_security_warning(self):
        root = Path(__file__).resolve().parent.parent
        legacy_js = (root / 'server' / 'app.js').read_text(encoding='utf-8')
        self.assertIn('approval-option-detail', legacy_js)
        self.assertIn('option.detail', legacy_js)
        task_needs = (root / 'ui' / 'src' / 'TaskNeeds.tsx').read_text(encoding='utf-8')
        self.assertIn('task-option-detail', task_needs)
        self.assertIn('option.detail', task_needs)

    def test_r2_13_write_lock_wait_counts_toward_start_deadline_and_prevents_late_prompt(self):
        # Simulate acquiring the global write lock AFTER the start deadline already expired:
        # agent_tabs._serve must refuse without creating a pane or delivering the prompt.
        work = self.rdir / 'work'
        work.mkdir()
        settings = self.rdir / 'settings.json'
        settings.write_text(json.dumps({'trustedWorkspaces': [os.path.realpath(work)]}))
        host = _FakeHostServer(self.rdir, pane='%91', instance='1' * 32)
        self.addCleanup(host.close)
        pool = agy_acp.HostPool()
        self.addCleanup(pool.close_all)
        sid = '11111111-2222-3333-4444-555555555555'
        caller = {'id': '%1', 'agent': 'claude', 'thread': sid, 'writable': True, 'cwd': str(work)}

        class SlowLock:
            def __enter__(self):
                time.sleep(0.18)
                return self

            def __exit__(self, *_a):
                return False

        class DummyHandler:
            def __init__(self):
                self.replies = []

            def respond(self, code, payload):
                self.replies.append((code, payload))

        new_window_called = []
        with mock.patch.object(agy_acp, 'POOL', pool), \
                mock.patch.object(agy_acp, 'START_TOTAL_TIMEOUT', 0.10), \
                mock.patch.object(agy_acp, 'START_READY_TIMEOUT', 0.08), \
                mock.patch.object(agy_acp, 'START_PROMPT_TIMEOUT', 0.02), \
                mock.patch.object(paths, 'acp_runtime', return_value=self.rdir), \
                mock.patch.object(agy_acp, 'settings_path_for', return_value=settings), \
                mock.patch.object(antigravity_provider, 'launch', return_value=None), \
                mock.patch.object(antigravity_provider, 'status', return_value={'agy_installed': True}), \
                mock.patch.object(delegate, 'new_window_after', side_effect=lambda *a, **kw: new_window_called.append(1)):
            with self.assertRaises(agy_acp.HostError):
                agent_tabs._serve(
                    DummyHandler(),
                    {'action': 'start', 'session': '%1', 'agent': 'antigravity', 'channel': 'acp',
                     'cwd': str(work), 'message': 'Too late'},
                    sessions=lambda: [caller], folder=lambda _e: str(work),
                    snapshot=lambda _e: {'messages': []}, last_reply=lambda _e: ('', None),
                    run=mock.Mock(), lock=SlowLock(), status=lambda _e: {'state': 'Idle'},
                    send=mock.Mock(), timeline=lambda _p: {},
                )
        self.assertEqual(new_window_called, [])
        self.assertEqual([r for r in host.received if r['op'] == 'prompt'], [])

    def test_r2_16_17_request_keying_and_press_capture_present_in_react_and_legacy(self):
        root = Path(__file__).resolve().parent.parent
        task_needs = (root / 'ui' / 'src' / 'TaskNeeds.tsx').read_text(encoding='utf-8')
        self.assertIn('key={requestKey}', task_needs)
        self.assertIn('onPointerDown={event => beginPress(event.currentTarget, rendered)}', task_needs)
        legacy_js = (root / 'server' / 'app.js').read_text(encoding='utf-8')
        self.assertIn('value.menu_verified || null', legacy_js)
        self.assertNotIn('revision: list.dataset.revision', legacy_js)

    def test_r2_18_single_select_custom_text_never_matches_option_label(self):
        elicitation = {
            'message': 'Deploy',
            'requestedSchema': {
                'type': 'object',
                'properties': {
                    'q0': {
                        'type': 'string',
                        'description': 'Deploy target?',
                        'oneOf': [
                            {'const': 'stage-1', 'title': 'Staging'},
                            {'const': 'prod-1', 'title': 'Production'},
                        ],
                    },
                    'q0_other': {'type': 'string'},
                },
            },
        }
        # Explicit custom text matching an option's title MUST go to q0_other, NOT q0='prod-1'.
        content = agy_acp._build_elicitation_content(elicitation, {
            'Deploy target?': {'other': 'Production'},
        })
        self.assertEqual(content, {'q0_other': 'Production'})
        self.assertNotIn('q0', content)
        # Conflicting selected + other on single-select is refused.
        with self.assertRaises(ValueError):
            agy_acp._build_elicitation_content(elicitation, {
                'Deploy target?': {'selected': ['Production'], 'other': 'Custom'},
            })
        # Genuine selected option still maps to const value 'prod-1'.
        selected = agy_acp._build_elicitation_content(elicitation, {'Deploy target?': 'Production'})
        self.assertEqual(selected, {'q0': 'prod-1'})
        # Claude ask_bridge also accepts single-select {'other': ...}.
        claude_q = [{'question': 'Deploy target?', 'header': 'Env', 'multiSelect': False,
                     'options': [{'label': 'Staging'}, {'label': 'Production'}]}]
        self.assertEqual(
            ask_bridge.answer_input(claude_q, {'Deploy target?': {'other': 'Production'}}),
            {'Deploy target?': 'Production'},
        )

    def test_r2_19_model_cache_key_scoped_per_pane_and_session(self):
        root = Path(__file__).resolve().parent.parent
        model_opts = (root / 'ui' / 'src' / 'modelOptions.ts').read_text(encoding='utf-8')
        self.assertIn('${pane.agent}:acp:${pane.id}:${thread', model_opts)
        picker = (root / 'ui' / 'src' / 'ModelPicker.tsx').read_text(encoding='utf-8')
        self.assertIn('modelCacheKey(pane, thread)', picker)
        self.assertIn("pane.agent_channel !== 'acp'", model_opts)  # an ACP list never needs the terminal

    def test_r2_20_partial_model_effort_failure_raises_with_applied_and_failed_details(self):
        host = _FakeHostServer(self.rdir, pane='%42', instance='2' * 32)
        self.addCleanup(host.close)
        # Override set_config on the fake host so model=gemini-4-carbon succeeds, but thought_level=low is refused.
        orig_handle = host._handle_conn

        def reject_low_effort(conn):
            try:
                buf = b''
                while not host._stop.is_set():
                    try:
                        chunk = conn.recv(65536)
                    except OSError:
                        break
                    if not chunk:
                        break
                    buf += chunk
                    while b'\n' in buf:
                        line, buf = buf.split(b'\n', 1)
                        if not line.strip():
                            continue
                        req = json.loads(line)
                        host.received.append(req)
                        op, rid = req.get('op'), req.get('id')
                        if op in ('hello', 'snapshot'):
                            reply = {'id': rid, 'ok': True, 'result': host.snapshot()}
                        elif op == 'set_config' and req.get('config_id') == 'model':
                            for opt in host.config_options:
                                if opt['id'] == 'model':
                                    opt['currentValue'] = req['value']
                            reply = {'id': rid, 'ok': True, 'result': {'config_options': host.config_options}}
                        elif op == 'set_config' and req.get('config_id') == 'thought_level':
                            reply = {'id': rid, 'ok': False, 'code': 'error', 'error': 'effort rejected by agy'}
                        else:
                            reply = {'id': rid, 'ok': True, 'result': {}}
                        conn.sendall((json.dumps(reply) + '\n').encode())
            finally:
                conn.close()

        host._handle_conn = reject_low_effort
        pool = agy_acp.HostPool()
        self.addCleanup(pool.close_all)
        entry = {'id': '%42', 'agent': 'antigravity', 'agent_channel': 'acp',
                 'acp_instance': host.instance, 'thread': host.session_id}
        with mock.patch.object(paths, 'acp_runtime', return_value=self.rdir):
            with self.assertRaises(RuntimeError) as ctx:
                agy_acp.set_model(entry, 'gemini-4-carbon', effort='low', label='Gemini 4 Carbon', pool=pool)
        msg = str(ctx.exception)
        self.assertIn('Gemini 4 Carbon', msg)
        self.assertIn('low', msg)
        self.assertIn('effort rejected by agy', msg)

    def test_r2_21_failed_shell_acp_start_clears_markers_and_audit_ignores_stale_marker(self):
        # 1. Starting ACP in an existing shell pane that fails readiness must unset @agent_channel/@acp_socket/@project_rev.
        work = self.rdir / 'work'
        work.mkdir()
        settings = self.rdir / 'settings.json'
        settings.write_text(json.dumps({'trustedWorkspaces': [os.path.realpath(work)]}))
        shell_entry = {'id': '%50', 'agent': 'shell', 'thread': None, 'writable': True, 'cwd': str(work)}
        tmux_calls = []

        def fake_run(argv, **_kw):
            tmux_calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout='', stderr='')

        raw = json.dumps({'session': '%50', 'thread': None, 'agent': 'antigravity', 'channel': 'acp'}).encode()
        handler = server.Handler.__new__(server.Handler)
        handler.path = '/mobile/api/start'
        handler.command = 'POST'
        handler.headers = {'Content-Type': 'application/json', 'Content-Length': str(len(raw)),
                           'Origin': 'http://127.0.0.1:7683', 'X-Codex-Mobile': '1', 'Host': '127.0.0.1:7683'}
        handler.client_address = ('127.0.0.1', 50000)
        handler.rfile = io.BytesIO(raw)
        responses = []
        handler.respond = lambda status, payload, *_a, **_kw: responses.append((status, payload))
        handler.deny = lambda: False

        held = []

        def failed_start(*_a, **_kw):
            held.append((server.SEND_LOCK.locked(), pane_transition.reason('%50')))
            raise agy_acp.HostError('host exited')

        with mock.patch.object(server, 'choose', return_value=shell_entry), \
                mock.patch.object(server, '_check_tab_write'), \
                mock.patch.object(antigravity_provider, 'launch', return_value=None), \
                mock.patch.object(agy_acp, 'settings_path_for', return_value=settings), \
                mock.patch.object(terminal_input, 'idle_shell_prompt', return_value='$ '), \
                mock.patch.object(agy_acp, 'wait_ready', side_effect=failed_start), \
                mock.patch.object(agy_acp, 'close_host', side_effect=lambda *_a, **_k: held.append(server.SEND_LOCK.locked())), \
                mock.patch.object(server.subprocess, 'run', side_effect=fake_run):
            handler.do_POST()
        self.assertEqual(held, [(False, pane_transition.STARTING), True])  # B1796: other sends run during the wait
        self.assertEqual(len(responses), 1)
        self.assertGreaterEqual(responses[0][0], 400)
        flat = [' '.join(str(x) for x in c) for c in tmux_calls]
        self.assertTrue(any('set-option -p -u -t %50 @agent_channel' in s for s in flat))
        self.assertTrue(any('set-option -p -u -t %50 @acp_socket' in s for s in flat))
        self.assertTrue(any('set-option -p -u -t %50 @project_rev' in s for s in flat))

        # 2. Even if a stale @agent_channel=acp remained on a pane now running claude, audit must identify claude
        #    without querying @agent_channel, while an ACP python3 pane with @agent_channel=acp resolves as antigravity/acp.
        with audit._TAB_LOCK:
            audit._TABS.pop('%50', None)
            audit._TABS.pop('%51', None)
        seen_formats = []

        def fake_audit_run(argv, **_kw):
            fmt = argv[-1]
            seen_formats.append(fmt)
            if argv[-2] == '%50':
                return subprocess.CompletedProcess(argv, 0, stdout='My Tab\tclaude\n', stderr='')
            if fmt == '#{@chat_name}\t#{pane_current_command}':
                return subprocess.CompletedProcess(argv, 0, stdout='ACP Tab\tpython3\n', stderr='')
            if fmt == '#{@agent_channel}':
                return subprocess.CompletedProcess(argv, 0, stdout='acp\n', stderr='')
            raise AssertionError(f'Unexpected tmux read: {argv}')

        with mock.patch.object(audit.subprocess, 'run', side_effect=fake_audit_run):
            name, agent, channel = audit._tab_name('%50')
            self.assertEqual((name, agent, channel), ('My Tab', 'claude', None))
            self.assertEqual(seen_formats, ['#{@chat_name}\t#{pane_current_command}'])
            name2, agent2, channel2 = audit._tab_name('%51')
            self.assertEqual((name2, agent2, channel2), ('ACP Tab', 'antigravity', 'acp'))

    def test_r2_22_bridge_attribution_uses_tab_agent(self):
        root = Path(__file__).resolve().parent.parent
        api_ts = (root / 'ui' / 'src' / 'api.ts').read_text(encoding='utf-8')
        self.assertIn("export function bridgePromptText(ask: AskBridge, agentName = 'Claude')", api_ts)
        self.assertIn('${agentName} has questions for you.', api_ts)
        task_needs = (root / 'ui' / 'src' / 'TaskNeeds.tsx').read_text(encoding='utf-8')
        self.assertIn('bridgePromptText(bridge, agentName)', task_needs)
        chat_tsx = (root / 'ui' / 'src' / 'Chat.tsx').read_text(encoding='utf-8')
        self.assertIn('agent={agentNames[activePane.agent]}', chat_tsx)


if __name__ == '__main__':
    unittest.main()

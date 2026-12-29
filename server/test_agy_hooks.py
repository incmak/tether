"""Tests for per-launch Antigravity --add-dir hook folders and context injection (B1427)."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import agent_browser_setup
import agy_hooks
import agy_vertex
import antigravity_catalog
import antigravity_provider as provider
import autonomy
import backlog
import browser_cdp
import claude_hooks
import codex_level
import delegate
import groups
import helper_close
import paths
import projects
import prompt_context
import sleep_mcp
import terminal_input
import undo


def _ok(stdout='', returncode=0, stderr=''):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


def _record(nonce, birth, *, pane_pid=1000, pane_start='100', agy_pid=2000, agy_start='200', cid=None):
    return {
        'nonce': nonce,
        **birth,
        'pane_pid': pane_pid,
        'pane_start': pane_start,
        'agy_pid': agy_pid,
        'agy_start': agy_start,
        'conversation_id': cid,
    }


class LaunchFolderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.tmp / 'agy-hooks'
        self.enterContext(patch.object(paths, 'CACHE', self.tmp / 'cache'))

    def test_create_launch_dir_sets_readonly_modes_birth_ids_and_valid_hooks_json(self):
        launch_dir, nonce, birth = agy_hooks.create_launch_dir('%42', base=self.root)
        self.assertEqual(launch_dir.parent, self.root)
        self.assertEqual(launch_dir.name, f'pane-42-{nonce}')
        self.assertRegex(nonce, r'^[0-9a-f]{32}$')

        agents_dir = launch_dir / '.agents'
        hooks_file = agents_dir / 'hooks.json'
        lst_dir = os.lstat(launch_dir)
        lst_agents = os.lstat(agents_dir)
        lst_hooks = os.lstat(hooks_file)
        self.assertEqual(stat.S_IMODE(lst_dir.st_mode), 0o500)
        self.assertEqual(stat.S_IMODE(lst_agents.st_mode), 0o500)
        self.assertEqual(stat.S_IMODE(lst_hooks.st_mode), 0o400)
        self.assertEqual(birth, {
            'dir_dev': lst_dir.st_dev, 'dir_ino': lst_dir.st_ino,
            'agents_dev': lst_agents.st_dev, 'agents_ino': lst_agents.st_ino,
            'hooks_dev': lst_hooks.st_dev, 'hooks_ino': lst_hooks.st_ino,
        })
        for st in (lst_dir, lst_agents, lst_hooks):
            self.assertEqual(st.st_uid, os.getuid())

        payload = json.loads(hooks_file.read_text(encoding='utf-8'))
        self.assertEqual(list(payload.keys()), ['tether'])
        self.assertEqual(set(payload['tether'].keys()), {'SessionStart', 'PreInvocation'})
        expected_argv = [paths.AGENT_PYTHON, str(agy_hooks.HOOK_SCRIPT), 'agy', '--launch', str(launch_dir)]
        for event in ('SessionStart', 'PreInvocation'):
            handlers = payload['tether'][event]
            self.assertEqual(len(handlers), 1)
            self.assertEqual(handlers[0]['type'], 'command')
            self.assertEqual(shlex.split(handlers[0]['command']), expected_argv)
            self.assertEqual(handlers[0]['timeout'], agy_hooks.TIMEOUT)

    def test_create_launch_dir_refuses_duplicate_o_excl(self):
        nonce = 'a' * 32
        first, _, _ = agy_hooks.create_launch_dir('%7', base=self.root, nonce=nonce)
        with self.assertRaises(FileExistsError):
            agy_hooks.create_launch_dir('%7', base=self.root, nonce=nonce)
        self.assertTrue((first / '.agents' / 'hooks.json').is_file())

    def test_rejects_dotdot_and_dot_before_normalization_and_never_chmods_parent(self):
        """r2 Finding 4: reject '..' and '.' BEFORE normalization; never chmod a parent directory."""
        victim = self.tmp / 'victim'
        victim.mkdir(mode=0o755)
        os.chmod(victim, 0o755)
        sub = victim / 'sub'
        sub.mkdir(mode=0o755)
        for bad in (f'{victim}/sub/..', f'{victim}/..', f'{victim}/./agy-hooks', 'relative/agy-hooks'):
            with self.subTest(base=bad):
                with self.assertRaises(ValueError):
                    agy_hooks.create_launch_dir('%1', base=bad)
        self.assertEqual(stat.S_IMODE(os.lstat(victim).st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(os.lstat(sub).st_mode), 0o755)

    def test_symlinked_ancestor_outside_home_is_refused_and_never_chmodded(self):
        """r1 Finding 3: component-by-component O_NOFOLLOW from '/' for both normal and Vertex homes."""
        real_dir = self.tmp / 'real-target'
        real_dir.mkdir(mode=0o755)
        real_hooks = real_dir / 'agy-hooks'
        real_hooks.mkdir(mode=0o755)
        os.chmod(real_hooks, 0o755)
        before_mode = stat.S_IMODE(os.lstat(real_hooks).st_mode)

        sym_parent = self.tmp / 'sym-ancestor'
        sym_parent.symlink_to(real_dir)
        redirected_root = sym_parent / 'agy-hooks'
        vertex_home = self.tmp / 'vertex-home'
        vertex_home.mkdir()
        with patch.object(paths, 'HOME', vertex_home):
            with self.assertRaises(OSError):
                agy_hooks.create_launch_dir('%1', base=redirected_root)
            self.assertEqual(stat.S_IMODE(os.lstat(real_hooks).st_mode), before_mode)

            real_launch, nonce, birth = agy_hooks.create_launch_dir('%1', base=real_hooks)
            rec = _record(nonce, birth)
            tmux = Mock(return_value=_ok(f'%1\t1000\t{json.dumps(rec)}\t{self.tmp}'))
            self.assertIsNone(agy_hooks.verify_launch(
                redirected_root / real_launch.name,
                cid='cid-1',
                env={'TMUX': '/tmp/sock,1,0', 'TMUX_PANE': '%1'},
                tmux=tmux,
                base=redirected_root,
                find_agy=lambda *_: (2000, '200'),
                is_alive=lambda *_: True,
            ))

        self.root.mkdir(mode=0o700)
        nonce2 = 'b' * 32
        (self.root / f'pane-9-{nonce2}').symlink_to(real_dir)
        with self.assertRaises(FileExistsError):
            agy_hooks.create_launch_dir('%9', base=self.root, nonce=nonce2)

    def test_cleanup_verifies_birth_inode_and_leaves_replaced_folder_untouched(self):
        """r2 Finding 3: cleanup checks birth (dev, ino) before any chmod or unlink."""
        orig, nonce, orig_birth = agy_hooks.create_launch_dir('%18', base=self.root)
        # Keep orig inode allocated by moving it aside (needs temporary write bit to update '..'), then plant a replacement!
        moved = self.tmp / 'kept-orig'
        os.chmod(orig, 0o700)
        orig.rename(moved)
        os.mkdir(orig, 0o755)
        os.mkdir(orig / '.agents', 0o755)
        (orig / '.agents' / 'hooks.json').write_text('{"keep":"me"}\n', encoding='utf-8')
        os.chmod(orig / '.agents' / 'hooks.json', 0o444)
        os.chmod(orig / '.agents', 0o555)
        os.chmod(orig, 0o555)
        self.assertNotEqual(os.lstat(orig).st_ino, orig_birth['dir_ino'])

        # Neither remove_pane nor cleanup_stale may chmod or unlink the replacement folder!
        self.assertEqual(agy_hooks.remove_pane('%18', base=self.root), 0)
        self.assertEqual(
            agy_hooks.cleanup_stale(run=Mock(return_value=_ok(returncode=1, stderr='no server running')), base=self.root),
            0,
        )
        self.assertEqual(stat.S_IMODE(os.lstat(orig).st_mode), 0o555)
        self.assertEqual(stat.S_IMODE(os.lstat(orig / '.agents').st_mode), 0o555)
        self.assertEqual((orig / '.agents' / 'hooks.json').read_text(encoding='utf-8'), '{"keep":"me"}\n')

        # Restore write perms so TemporaryDirectory cleanup succeeds cleanly.
        for p in (orig, orig / '.agents', moved, moved / '.agents'):
            os.chmod(p, 0o700)

    def test_fifo_at_birth_registry_or_hooks_json_never_blocks(self):
        """r3 Finding 2: O_RDONLY|O_NONBLOCK|O_NOFOLLOW + S_ISREG prevents FIFO stalls on every read path."""
        # 1. Real FIFO at birth registry (paths.CACHE / 'agy-hooks-birth.json')
        birth_fifo = agy_hooks._birth_store_path()
        birth_fifo.parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(birth_fifo)
        self.assertEqual(agy_hooks._read_birth_map(), {})
        # All three launchers (antigravity, claude, codex) must complete immediately without blocking!
        entry = {'id': '%19', 'agent': 'shell'}
        run = Mock(return_value=_ok())
        nonce_fifo = 'f' * 32
        agy_fifo_dir = self.root / f'pane-19-{nonce_fifo}'
        agy_typed = f'HOME={shlex.quote(str(paths.HOME))} agy --mode auto --settings \'{{"showFeedbackSurvey":false}}\' --dangerously-skip-permissions --sandbox --add-dir {shlex.quote(str(agy_fifo_dir))}'
        with patch.object(paths, 'agy_hooks', return_value=self.root), \
                patch.object(agy_hooks.secrets, 'token_hex', return_value=nonce_fifo), \
                patch.object(provider, 'sandbox_status', return_value={'available': True, 'mode': 'auto', 'reason': None}):
            for agent, typed in (
                ('antigravity', agy_typed),
                ('claude', 'claude'),
                ('codex', 'codex'),
            ):
                run.reset_mock()
                with patch.object(terminal_input, 'shell_prompt', side_effect=['$', '$', f'$ {typed}']):
                    terminal_input.start_agent(entry, agent, run=run)
                self.assertTrue(any('send-keys' in c.args[0] and c.args[0][-1] == 'Enter' for c in run.call_args_list))
            agy_hooks.remove_pane('%19', base=self.root)
            if birth_fifo.exists():
                birth_fifo.unlink()

        # 2. Real FIFO replacing hooks.json in both _remove_one (remove_pane) and _verify_birth_files (verify_launch)
        launch_dir, nonce, birth = agy_hooks.create_launch_dir('%23', base=self.root)
        agents_dir = launch_dir / '.agents'
        hooks_path = agents_dir / 'hooks.json'
        os.chmod(launch_dir, 0o700)
        os.chmod(agents_dir, 0o700)
        hooks_path.unlink()
        os.mkfifo(hooks_path, 0o400)
        os.chmod(agents_dir, 0o500)
        os.chmod(launch_dir, 0o500)
        self.assertTrue(stat.S_ISFIFO(os.lstat(hooks_path).st_mode))

        # remove_pane must return immediately without blocking and leave the FIFO untouched.
        self.assertEqual(agy_hooks.remove_pane('%23', base=self.root), 0)
        self.assertTrue(stat.S_ISFIFO(os.lstat(hooks_path).st_mode))

        # verify_launch must return None immediately without blocking.
        rec = _record(nonce, birth, pane_pid=1000, pane_start='100', agy_pid=2000, agy_start='200')
        tmux = Mock(return_value=_ok(f'%23\t1000\t{json.dumps(rec)}\t{self.tmp}'))
        self.assertIsNone(agy_hooks.verify_launch(
            launch_dir, cid='conv-fifo',
            env={'TMUX': '/tmp/sock,1,0', 'TMUX_PANE': '%23'},
            tmux=tmux, base=self.root,
            find_agy=lambda *_: (2000, '200'), is_alive=lambda *_: True,
        ))

        os.chmod(launch_dir, 0o700)
        os.chmod(agents_dir, 0o700)

    def test_create_and_verify_refuse_foreign_owner_uid(self):
        launch_dir, nonce, birth = agy_hooks.create_launch_dir('%5', base=self.root)
        rec = _record(nonce, birth)
        real_fstat = os.fstat

        def foreign_fstat(fd):
            st = real_fstat(fd)
            vals = list(st)
            vals[stat.ST_UID] = os.getuid() + 1
            return os.stat_result(vals)

        with patch.object(agy_hooks.os, 'fstat', side_effect=foreign_fstat):
            with self.assertRaises(PermissionError):
                agy_hooks.create_launch_dir('%6', base=self.root)
            tmux = Mock(return_value=_ok(f'%5\t1000\t{json.dumps(rec)}\t{self.tmp}'))
            self.assertIsNone(agy_hooks.verify_launch(
                launch_dir, cid='cid-1', env={'TMUX': '/tmp/sock,1,0', 'TMUX_PANE': '%5'},
                tmux=tmux, base=self.root, find_agy=lambda *_: (2000, '200'), is_alive=lambda *_: True))

    def test_remove_pane_helper_close_undo_session_close_and_redo_remove_launch_dirs(self):
        d11, _, _ = agy_hooks.create_launch_dir('%11', base=self.root)
        d12, _, _ = agy_hooks.create_launch_dir('%12', base=self.root)
        with patch.object(paths, 'agy_hooks', return_value=self.root), \
                patch.object(helper_close.auto_resume, 'forget_pane'), \
                patch.object(helper_close.groups, 'closing'), \
                patch.object(helper_close, 'release_reviews'):
            helper_close.close_pane('%11', Mock(return_value=_ok()))
        self.assertFalse(d11.exists())
        self.assertTrue(d12.exists())

        d15, _, _ = agy_hooks.create_launch_dir('%15', base=self.root)
        with patch.object(paths, 'agy_hooks', return_value=self.root), \
                patch.object(undo.auto_resume, 'forget_pane'), \
                patch.object(undo.helper_close, 'release_reviews'), \
                patch.object(undo, '_journal_close', side_effect=lambda *a: a[7]()):
            undo.close_tab('%15', Mock(), None, 'Test tab')
        self.assertFalse(d15.exists())

        d21, _, _ = agy_hooks.create_launch_dir('%21', base=self.root)
        d22, _, _ = agy_hooks.create_launch_dir('%22', base=self.root)
        with patch.object(paths, 'agy_hooks', return_value=self.root), \
                patch.object(undo.helper_close, 'release_reviews') as rev, \
                patch.object(undo, '_journal_close', side_effect=lambda *a, **kw: a[6]()):
            undo.close_session('$1', Mock(), None, ['%21', '%22'], Mock())
        self.assertEqual(rev.call_count, 2)
        self.assertFalse(d21.exists())
        self.assertFalse(d22.exists())

        d31, _, _ = agy_hooks.create_launch_dir('%31', base=self.root)
        env = Mock()
        with patch.object(paths, 'agy_hooks', return_value=self.root), \
                patch.object(undo.auto_resume, 'forget_pane'), \
                patch.object(undo.helper_close, 'release_reviews'):
            undo._redo_pane_cleanup('%31', env)
        self.assertFalse(d31.exists())

    def test_cleanup_stale_exact_no_server_diagnostic_reap_exited_and_grace_period(self):
        """r2 Backlog 6 + Backlog 8: exact 'no server running' match, sweep checks bound pid even on agy panes, grace keeps record."""
        live_dir, live_nonce, live_birth = agy_hooks.create_launch_dir('%20', base=self.root)
        dead_agy_dir, dead_agy_nonce, dead_agy_birth = agy_hooks.create_launch_dir('%21', base=self.root)
        fresh_unbound_dir, fresh_nonce, fresh_birth = agy_hooks.create_launch_dir('%22', base=self.root)
        unrelated = self.root / 'keep-me'
        unrelated.mkdir()

        # Socket path containing 'no server running' with Permission denied / Connection refused MUST NOT clean!
        for fake_err in (
            'error connecting to /tmp/no server running/sock (Permission denied)',
            'error connecting to /tmp/no server running/sock (Connection refused)',
            'no server running\nextra error line',
        ):
            with self.subTest(stderr=fake_err):
                run_err = Mock(return_value=_ok(returncode=1, stderr=fake_err))
                self.assertEqual(agy_hooks.cleanup_stale(run=run_err, base=self.root), 0)
                self.assertTrue(live_dir.exists())

        # reap_exited checks bound pid EVEN WHEN entries still report agent == 'antigravity'!
        # And the 5-second grace period for %22 keeps BOTH fresh_unbound_dir AND its @tether_agy_launch option!
        live_rec = _record(live_nonce, live_birth, agy_pid=2000, agy_start='200', cid='cid-live')
        dead_rec = _record(dead_agy_nonce, dead_agy_birth, agy_pid=3000, agy_start='300', cid='cid-dead')
        fresh_rec = _record(fresh_nonce, fresh_birth, agy_pid=None, agy_start=None, cid=None)
        sweep_run = Mock(return_value=_ok(
            f'%20\t1000\t{json.dumps(live_rec)}\n'
            f'%21\t1001\t{json.dumps(dead_rec)}\n'
            f'%22\t1002\t{json.dumps(fresh_rec)}\n'
        ))
        entries = [
            {'id': '%20', 'agent': 'antigravity'},
            {'id': '%21', 'agent': 'antigravity'},  # replacement agy still shows antigravity!
            {'id': '%22', 'agent': 'antigravity'},
        ]
        removed = agy_hooks.reap_exited(
            entries, run=sweep_run, base=self.root,
            is_alive=lambda pid, st: (pid, st) in {(2000, '200'), (1002, '100')},
            has_launch_proc=lambda *_: False,
            now=time.time(),
        )
        self.assertEqual(removed, 1)
        self.assertTrue(live_dir.exists())
        self.assertFalse(dead_agy_dir.exists())
        self.assertTrue(fresh_unbound_dir.exists())
        unset_panes = [c.args[0][5] for c in sweep_run.call_args_list if 'set-option' in c.args[0] and '-u' in c.args[0]]
        self.assertEqual(unset_panes, ['%21'])  # %22 was NOT unset while kept under grace!

        # Exact 'no server running on ...' diagnostic removes remaining launch folders.
        nosrv_run = Mock(return_value=_ok(returncode=1, stderr='no server running on /tmp/tmux-1000/default'))
        self.assertEqual(agy_hooks.cleanup_stale(run=nosrv_run, base=self.root), 2)
        self.assertFalse(live_dir.exists())
        self.assertFalse(fresh_unbound_dir.exists())
        self.assertTrue(unrelated.exists())


class LaunchBindingAndResolutionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.tmp / 'agy-hooks'
        self.enterContext(patch.object(paths, 'CACHE', self.tmp / 'cache'))
        self.launch_dir, self.nonce, self.birth = agy_hooks.create_launch_dir('%42', base=self.root)
        self.env = {'TMUX': '/tmp/tmux.sock,123,0', 'TMUX_PANE': '%42'}
        self.pane_dir = self.tmp / 'pane-project'
        self.pane_dir.mkdir()
        self.app_dir = self.tmp / 'app-project'
        self.app_dir.mkdir()

    def _stateful_tmux(self, initial_rec, *, pane='%42', pane_pid='1000', pane_cwd=None):
        pane_cwd = str(self.pane_dir) if pane_cwd is None else pane_cwd
        state = {'raw': json.dumps(initial_rec)}

        def fake(*args):
            if args[:1] == ('display-message',):
                fmt = args[-1]
                if fmt == f'#{{pane_id}}\t#{{{agy_hooks.OPTION}}}':
                    return _ok(f'{pane}\t{state["raw"]}\n')
                if fmt == f'#{{pane_id}}\t#{{pane_pid}}\t#{{{agy_hooks.OPTION}}}':
                    return _ok(f'{pane}\t{pane_pid}\t{state["raw"]}\n')
                return _ok(f'{pane}\t{pane_pid}\t{state["raw"]}\t{pane_cwd}\n')
            if args[:1] == ('set-option',):
                state['raw'] = '' if '-u' in args else args[-1]
                return _ok('')
            return _ok('')

        return fake, state

    def test_refuses_every_hook_while_process_unbound_and_binds_at_launch(self):
        """r2 Finding 1: process is bound at launch, never by the first hook; unbound record refuses all hooks."""
        unbound = _record(self.nonce, self.birth, pane_pid=1000, pane_start='100', agy_pid=None, agy_start=None, cid=None)
        tmux, state = self._stateful_tmux(unbound)
        alive = {(1000, '100'), (2000, '200'), (2001, '201')}
        is_alive = lambda pid, st: (pid, st) in alive

        # Before launch binding completes (agy_pid is None), EVERY hook is refused!
        self.assertIsNone(agy_hooks.verify_launch(
            self.launch_dir, cid='conv-1', env=self.env, tmux=tmux, base=self.root,
            find_agy=lambda *_: (2000, '200'), is_alive=is_alive,
        ))
        self.assertIsNone(json.loads(state['raw'])['agy_pid'])

        # Launch binds (2000, '200') via bind_launch_process!
        bound_proc = agy_hooks.bind_launch_process(
            '%42', self.launch_dir,
            run=lambda argv, **kw: tmux(*argv[1:]),
            base=self.root, timeout=0.0,
            find_proc=lambda *_: (2000, '200'),
        )
        self.assertEqual(bound_proc, (2000, '200'))
        rec = json.loads(state['raw'])
        self.assertEqual((rec['agy_pid'], rec['agy_start'], rec['conversation_id']), (2000, '200', None))

        # Suppose original agent (2000, '200') exits BEFORE its first hook succeeds!
        # A second agent (2001, '201') in the same pane MUST be refused and the folder retired!
        alive.remove((2000, '200'))
        self.assertIsNone(agy_hooks.verify_launch(
            self.launch_dir, cid='conv-hijack', env=self.env, tmux=tmux, base=self.root,
            find_agy=lambda *_: (2001, '201'), is_alive=is_alive,
        ))
        self.assertFalse(self.launch_dir.exists())
        self.assertEqual(state['raw'], '')

    def test_bound_process_locks_to_first_conversation_and_refuses_other_conversations_or_processes(self):
        bound = _record(self.nonce, self.birth, pane_pid=1000, pane_start='100', agy_pid=2000, agy_start='200', cid=None)
        tmux, state = self._stateful_tmux(bound)
        alive = {(1000, '100'), (2000, '200'), (2001, '201')}
        is_alive = lambda pid, st: (pid, st) in alive

        # First hook from the bound process locks conversation_id to 'conv-1'.
        self.assertIsNotNone(agy_hooks.verify_launch(
            self.launch_dir, cid='conv-1', env=self.env, tmux=tmux, base=self.root,
            find_agy=lambda *_: (2000, '200'), is_alive=is_alive,
        ))
        self.assertEqual(json.loads(state['raw'])['conversation_id'], 'conv-1')

        # Second hook from same bound process + same conversation passes.
        self.assertIsNotNone(agy_hooks.verify_launch(
            self.launch_dir, cid='conv-1', env=self.env, tmux=tmux, base=self.root,
            find_agy=lambda *_: (2000, '200'), is_alive=is_alive,
        ))

        # Different conversation ID -> refused!
        self.assertIsNone(agy_hooks.verify_launch(
            self.launch_dir, cid='conv-2', env=self.env, tmux=tmux, base=self.root,
            find_agy=lambda *_: (2000, '200'), is_alive=is_alive,
        ))

        # Different process or recycled PID -> refused!
        for other in ((2001, '201'), (2000, '999')):
            self.assertIsNone(agy_hooks.verify_launch(
                self.launch_dir, cid='conv-1', env=self.env, tmux=tmux, base=self.root,
                find_agy=lambda *_, o=other: o, is_alive=is_alive,
            ))

    def test_verify_launch_refuses_replaced_inode_and_relaxed_modes(self):
        bound = _record(self.nonce, self.birth, pane_pid=1000, pane_start='100', agy_pid=2000, agy_start='200', cid=None)
        tmux, _ = self._stateful_tmux(bound)
        kw = dict(cid='conv-1', env=self.env, tmux=tmux, base=self.root,
                  find_agy=lambda *_: (2000, '200'), is_alive=lambda *_: True)

        # Relaxed hooks.json mode (0600) -> refused.
        os.chmod(self.launch_dir, 0o700)
        os.chmod(self.launch_dir / '.agents', 0o700)
        os.chmod(self.launch_dir / '.agents' / 'hooks.json', 0o600)
        os.chmod(self.launch_dir / '.agents', 0o500)
        os.chmod(self.launch_dir, 0o500)
        self.assertIsNone(agy_hooks.verify_launch(self.launch_dir, **kw))

        # Relaxed dir mode (0700) -> refused.
        os.chmod(self.launch_dir, 0o700)
        os.chmod(self.launch_dir / '.agents', 0o700)
        os.chmod(self.launch_dir / '.agents' / 'hooks.json', 0o400)
        self.assertIsNone(agy_hooks.verify_launch(self.launch_dir, **kw))

        # Replaced dir with exact 0500/0500/0400 modes but different inode -> refused.
        moved = self.tmp / 'moved-original'
        self.launch_dir.rename(moved)
        _, _, new_birth = agy_hooks.create_launch_dir('%42', base=self.root, nonce=self.nonce)
        self.assertNotEqual(new_birth['dir_ino'], self.birth['dir_ino'])
        self.assertIsNone(agy_hooks.verify_launch(self.launch_dir, **kw))
        os.chmod(moved, 0o700)
        os.chmod(moved / '.agents', 0o700)

    def test_resolve_project_cwd_requires_existing_directory_at_workspace_zero(self):
        """r2 Backlog 7 + r1 Finding 8: workspacePaths[0] must be an existing project dir, else pane; never secondary or data['cwd']."""
        launch_s = str(self.launch_dir)
        pane_s = str(self.pane_dir)
        app_s = str(self.app_dir)
        secondary = self.tmp / 'secondary'
        secondary.mkdir()
        missing = str(self.tmp / 'does-not-exist')

        # Existing directory at workspacePaths[0] wins.
        self.assertEqual(
            agy_hooks.resolve_project_cwd({'cwd': '/decoy', 'workspacePaths': [app_s, launch_s]}, launch_s, pane_s),
            app_s,
        )
        # Missing absolute path or /dev/null at workspacePaths[0] -> falls back to pane_cwd!
        for bad_first in (missing, '/dev/null', launch_s, 'relative/dir'):
            with self.subTest(first=bad_first):
                self.assertEqual(
                    agy_hooks.resolve_project_cwd(
                        {'cwd': '/decoy', 'workspacePaths': [bad_first, str(secondary)]},
                        launch_s, pane_s,
                    ),
                    pane_s,
                )
        # Missing workspacePaths + empty pane_cwd -> '', never data['cwd'].
        self.assertEqual(agy_hooks.resolve_project_cwd({'cwd': app_s}, launch_s, ''), '')


class BindSoonTests(unittest.TestCase):
    def test_the_launch_does_not_wait_for_the_binding(self):
        # B1796: the launch holds the send lock.
        release, bound = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def bind(*args, **kwargs):
            self.assertEqual((args, kwargs), (('%7', 'folder'), {'run': 'run'}))
            release.wait(10)
            bound.set()
        with patch.object(agy_hooks, 'bind_launch_process', side_effect=bind):
            agy_hooks.bind_launch_process_soon('%7', 'folder', run='run')
            self.assertFalse(bound.is_set())
            release.set()
            self.assertTrue(bound.wait(10))

    def test_it_binds_inline_when_no_thread_can_start(self):
        with patch.object(agy_hooks, 'bind_launch_process') as bind, \
                patch.object(agy_hooks.threading.Thread, 'start', side_effect=RuntimeError("can't start new thread")):
            agy_hooks.bind_launch_process_soon('%7', 'folder', run='run')
        bind.assert_called_once_with('%7', 'folder', run='run')


class AgyHookContextTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.tmp / 'agy-hooks'
        self.enterContext(patch.object(paths, 'CACHE', self.tmp / 'cache'))
        self.enterContext(patch.object(paths, 'TETHER', self.tmp / 'tether'))
        self.launch_dir, self.nonce, self.birth = agy_hooks.create_launch_dir('%42', base=self.root)
        self.work_dir = self.tmp / 'demo-repo'
        self.work_dir.mkdir()
        self.cid = '11111111-2222-3333-4444-555555555555'
        self.env = {
            'TMUX': '/tmp/tmux.sock,123,0',
            'TMUX_PANE': '%42',
            'TETHER_CDP_URL': 'http://127.0.0.1:9222/cdp/testtoken',
        }
        self.stored_raw = json.dumps(_record(self.nonce, self.birth, pane_pid=1000, pane_start='100',
                                             agy_pid=2000, agy_start='200', cid=None))

    def _tmux(self, *, pid='', session_id='$1', pane_cwd=None):
        pane_cwd = str(self.work_dir) if pane_cwd is None else pane_cwd
        state = {'raw': self.stored_raw, 'rev': []}

        def fake(*args):
            fmt = args[-1] if args else ''
            if args[:1] == ('display-message',):
                if agy_hooks.OPTION in fmt:
                    return _ok(f'%42\t1000\t{state["raw"]}\t{pane_cwd}\n')
                if fmt == '#{session_id}':
                    return _ok(f'{session_id}\n')
                if fmt == '#{@project}':
                    return _ok(f'{pid}\n')
                if fmt == '#{@tether_helper}':
                    return _ok('\n')
                if fmt == '#{@chat_name}':
                    return _ok('Demo tab\n')
            if args[:1] == ('show-options',):
                if '@project' in args:
                    return _ok(f'{pid}\n')
                if '@groups' in args:
                    return _ok('\n')
            if args[:1] == ('set-option',):
                if agy_hooks.OPTION in args:
                    state['raw'] = '' if '-u' in args else args[-1]
                elif '@project_rev' in args:
                    state['rev'].append(args[-1])
                return _ok('')
            return _ok('')

        return fake, state

    def _verify_kw(self, tmux):
        return dict(
            launch_dir=self.launch_dir, env=self.env, tmux=tmux, base=self.root,
            find_agy=lambda *_: (2000, '200'), is_alive=lambda *_: True,
        )

    def test_unverified_session_returns_empty_without_calling_builders(self):
        tmux, _ = self._tmux()
        data = {
            'hookEventName': 'SessionStart',
            'conversationId': self.cid,
            'workspacePaths': [str(self.work_dir), str(self.launch_dir)],
        }
        with patch.object(projects, 'render_with_revision', side_effect=AssertionError('must not read project')), \
                patch.object(autonomy, 'hook_text', side_effect=AssertionError('must not read autonomy')), \
                patch.object(codex_level, 'hook_text', side_effect=AssertionError('must not read codex_level')):
            out, commits = claude_hooks.agy_hook_output(
                data, launch_dir=self.launch_dir, env={}, tmux=tmux, base=self.root,
                find_agy=lambda *_: (2000, '200'), is_alive=lambda *_: True)
        self.assertEqual(out, '{}')
        self.assertEqual(commits, [])

    def test_session_start_records_the_rendered_revision_even_after_concurrent_edit(self):
        pid = 'abcdef012345'
        projects.set_name(pid, 'Demo')
        projects.set_instructions(pid, 'Version 1 guidance', projects.meta(pid)['revision'])
        rev_rendered = projects.meta(pid)['revision']

        tmux, state = self._tmux(pid=pid)
        decoy = self.tmp / 'decoy-cwd'
        decoy.mkdir()
        data = {
            'hookEventName': 'SessionStart',
            'conversationId': self.cid,
            'cwd': str(decoy),
            'workspacePaths': [str(self.work_dir), str(self.launch_dir)],
        }
        with patch.object(projects, 'session_project', return_value=(pid, None)), \
                patch.object(groups, 'group_of_pane', return_value=('$1', None)), \
                patch.object(backlog, 'project_name', return_value='demo-repo') as b_mock:
            out, commits = claude_hooks.agy_hook_output(data, **self._verify_kw(tmux))
        text = json.loads(out)['injectSteps'][0]['systemMessage']['systemMessage']
        self.assertIn('Version 1 guidance', text)
        self.assertIn(str(self.launch_dir), text)
        self.assertIn("Tether's hook folder, not a project workspace", text)
        self.assertIn('## Tether shared browser', text)
        self.assertIn('`BypassSandbox` set to true on the first try', text)
        b_mock.assert_called_once_with(str(self.work_dir))
        self.assertEqual(state['rev'], [])

        projects.set_instructions(pid, 'Version 2 guidance', rev_rendered)
        self.assertGreater(projects.meta(pid)['revision'], rev_rendered)
        for fn in commits:
            fn()
        self.assertEqual(state['rev'], [f'{pid}:{rev_rendered}'])

    def test_each_session_start_render_with_shared_text_logs_one_exposure(self):
        # B1475: two renders for one conversation both deliver the shared text, so both count.
        import lessons
        self.enterContext(patch.object(paths, 'CONFIG', self.tmp / 'config'))
        pid, other = 'abcdef012345', '012345abcdef'
        projects.set_name(pid, 'Demo')
        (paths.TETHER / 'projects' / other).mkdir(parents=True, exist_ok=True)
        win = lessons.add_win(other, 'Span matching raised recall from 21% to 88%.', '344 prompts')['win']
        lessons.promote_win(other, win['id'])
        tmux, _ = self._tmux(pid=pid)
        data = {
            'hookEventName': 'SessionStart',
            'conversationId': self.cid,
            'workspacePaths': [str(self.work_dir), str(self.launch_dir)],
        }
        with patch.object(projects, 'session_project', return_value=(pid, None)), \
                patch.object(groups, 'group_of_pane', return_value=('$1', None)), \
                patch.object(backlog, 'project_name', return_value='demo-repo'):
            for render in (1, 2):
                out, commits = claude_hooks.agy_hook_output(data, **self._verify_kw(tmux))
                text = json.loads(out)['injectSteps'][0]['systemMessage']['systemMessage']
                self.assertIn('## Shared lessons and wins', text)
                for fn in commits:
                    fn()
                exposures = lessons.measure(days=14)['exposures']
                self.assertEqual(exposures['count'], render)
                self.assertEqual(exposures['by_id'], {win['id']: render})

    def test_pre_invocation_injects_once_per_turn_skips_followups_and_refuses_second_conversation(self):
        tmux, _ = self._tmux()
        first = {
            'hookEventName': 'PreInvocation',
            'conversationId': self.cid,
            'cwd': '/decoy/never-used',
            'workspacePaths': [str(self.work_dir), str(self.launch_dir)],
            'lastUserInput': 'Check the server',
        }
        out1, commits1 = claude_hooks.agy_hook_output(first, **self._verify_kw(tmux))
        text1 = json.loads(out1)['injectSteps'][0]['systemMessage']['systemMessage']
        self.assertIn('Autonomy level', text1)
        self.assertIn('Needs you:', text1)
        self.assertIn('Codex', text1)
        self.assertFalse((prompt_context.folder() / f'{self.cid}.autonomy').exists())
        for fn in commits1:
            fn()
        self.assertTrue((prompt_context.folder() / f'{self.cid}.autonomy').exists())

        other_conv = dict(first, conversationId='99999999-2222-3333-4444-555555555555')
        out_other, commits_other = claude_hooks.agy_hook_output(other_conv, **self._verify_kw(tmux))
        self.assertEqual(out_other, '{}')
        self.assertEqual(commits_other, [])

        second = dict(first, invocationNum=0, lastUserInput='Next turn')
        out2, _ = claude_hooks.agy_hook_output(second, **self._verify_kw(tmux))
        text2 = json.loads(out2)['injectSteps'][0]['systemMessage']['systemMessage']
        self.assertIn(prompt_context.SAME, text2)
        self.assertLess(len(text2), len(text1))

        for bad_inv in (1, 2, True, False, '0'):
            with self.subTest(invocationNum=bad_inv), \
                    patch.object(autonomy, 'hook_text', return_value='AUTONOMY_WOULD_LEAK') as a_mock, \
                    patch.object(codex_level, 'hook_text', return_value='CODEX_WOULD_LEAK') as c_mock:
                out_f, commits_f = claude_hooks.agy_hook_output(
                    dict(first, invocationNum=bad_inv), **self._verify_kw(tmux),
                )
                self.assertEqual(out_f, '{}')
                self.assertEqual(commits_f, [])
                a_mock.assert_not_called()
                c_mock.assert_not_called()

    def test_flush_failure_prevents_recording_delivery(self):
        committed = []

        class BrokenFlushStdout(io.StringIO):
            def flush(self):
                raise BrokenPipeError('pipe closed on flush')

        payload = json.dumps({'hookEventName': 'PreInvocation', 'conversationId': self.cid})
        with patch.object(sys, 'stdin', io.StringIO(payload)), \
                patch.object(sys, 'stdout', BrokenFlushStdout()), \
                patch.object(claude_hooks, 'agy_hook_output',
                             return_value=('{"injectSteps":[]}', [lambda: committed.append('ran')])):
            claude_hooks._run_agy_hook(['--launch', str(self.launch_dir)])
        self.assertEqual(committed, [])

    def test_builder_failure_discards_its_partial_commits_and_keeps_other_builders(self):
        tmux, _ = self._tmux()
        partial = []

        def failing_autonomy(data, **kwargs):
            kwargs['defer'].append(lambda: partial.append('leaked'))
            raise RuntimeError('autonomy exploded')

        data = {
            'hookEventName': 'PreInvocation',
            'conversationId': self.cid,
            'workspacePaths': [str(self.work_dir), str(self.launch_dir)],
        }
        with patch.object(autonomy, 'hook_text', side_effect=failing_autonomy):
            out, commits = claude_hooks.agy_hook_output(data, **self._verify_kw(tmux))
        text = json.loads(out)['injectSteps'][0]['systemMessage']['systemMessage']
        self.assertIn('Codex', text)
        for fn in commits:
            fn()
        self.assertEqual(partial, [])
        self.assertTrue((prompt_context.folder() / f'{self.cid}.codex-level').exists())
        self.assertFalse((prompt_context.folder() / f'{self.cid}.autonomy').exists())

    def test_run_agy_hook_fails_open_with_empty_json_on_bad_input_or_args(self):
        for argv, stdin_text in (
            ([], '{}'),
            (['--wrong', '/tmp/x'], '{}'),
            (['--launch', str(self.launch_dir)], '{not json'),
        ):
            buf = io.StringIO()
            with patch.object(sys, 'stdin', io.StringIO(stdin_text)), patch.object(sys, 'stdout', buf):
                claude_hooks._run_agy_hook(argv)
            self.assertEqual(buf.getvalue().strip(), '{}')


class LaunchIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.tmp / 'agy-hooks'
        self.enterContext(patch.object(paths, 'agy_hooks', return_value=self.root))
        self.enterContext(patch.object(paths, 'CACHE', self.tmp / 'cache'))

    def test_failing_stderr_never_breaks_claude_codex_or_agy_launches_or_cleanup(self):
        """r2 Finding 5: all diagnostics are best-effort; a broken stderr never escapes."""
        class BrokenStderr:
            def write(self, _):
                raise BrokenPipeError('stderr is broken')

            def flush(self):
                raise BrokenPipeError('stderr is broken')

        entry = {'id': '%7', 'agent': 'shell'}
        run = Mock(return_value=_ok())

        with patch.object(sys, 'stderr', BrokenStderr()):
            # Relative hooks root + broken stderr -> agy still launches before/through Enter!
            with patch.object(paths, 'agy_hooks', return_value=Path('relative/bad')), \
                    patch.object(provider, 'sandbox_status', return_value={'available': True, 'mode': 'auto', 'reason': None}), \
                    patch.object(terminal_input, 'shell_prompt',
                                 side_effect=['$', '$', f'$ HOME={shlex.quote(str(paths.HOME))} agy --mode auto --settings \'{{"showFeedbackSurvey":false}}\' --dangerously-skip-permissions --sandbox']):
                terminal_input.start_agent(entry, 'antigravity', run=run)
            self.assertTrue(any('send-keys' in c.args[0] and c.args[0][-1] == 'Enter' for c in run.call_args_list))

            # Claude & Codex with failing cleanup + broken stderr -> no exception after Enter!
            for agent in ('claude', 'codex'):
                run.reset_mock()
                with patch.object(agy_hooks, 'remove_pane', side_effect=OSError('no access')), \
                        patch.object(terminal_input, 'shell_prompt', side_effect=['$', '$', f'$ {agent}']):
                    terminal_input.start_agent(entry, agent, run=run)
                self.assertTrue(any('send-keys' in c.args[0] and c.args[0][-1] == 'Enter' for c in run.call_args_list))

            # release_agy_hooks + bind_launch_process + clear_launch all swallow broken stderr.
            with patch.object(agy_hooks, 'remove_pane', side_effect=OSError('boom')):
                helper_close.release_agy_hooks('%7')
            agy_hooks.clear_launch('%7', run=Mock(side_effect=OSError('tmux down')))
            self.assertIsNone(agy_hooks.bind_launch_process('%7', self.root / f'pane-7-{"a" * 32}',
                                                            run=Mock(side_effect=OSError('tmux down')),
                                                            find_proc=lambda *_: (2000, '200')))

    def test_start_agent_merges_hooks_add_dir_with_caller_add_dir_and_settings(self):
        nonce = 'e' * 32
        hooks_dir = self.root / f'pane-7-{nonce}'
        caller_args = ('--add-dir', '/work/extra', '--settings', '{"agentMode":"plan"}')
        expected = f'HOME={shlex.quote(str(paths.HOME))} agy --add-dir {shlex.quote(str(hooks_dir))} ' + shlex.join(caller_args)
        run = Mock(return_value=_ok())
        entry = {'id': '%7', 'agent': 'shell'}
        with patch.object(provider, 'sandbox_status', return_value={'available': True, 'mode': 'auto', 'reason': None}), \
                patch.object(agy_hooks.secrets, 'token_hex', return_value=nonce), \
                patch.object(terminal_input, 'shell_prompt', side_effect=['$', '$', '$ ' + expected]):
            terminal_input.start_agent(entry, 'antigravity', run=run, arguments=caller_args)
        load_call = next(c for c in run.call_args_list if 'load-buffer' in c.args[0])
        argv = shlex.split(load_call.kwargs['input'].decode())
        self.assertEqual(argv, [f'HOME={paths.HOME}', 'agy', '--add-dir', str(hooks_dir), '--add-dir', '/work/extra',
                                '--settings', '{"agentMode":"plan"}'])
        # Failed launch cleans up the created hooks folder and unsets @tether_agy_launch.
        import types
        run2 = Mock(return_value=_ok())
        fake_time = types.SimpleNamespace(monotonic=Mock(side_effect=[0, 0, 10]), sleep=Mock())
        with patch.object(provider, 'sandbox_status', return_value={'available': True, 'mode': 'auto', 'reason': None}), \
                patch.object(terminal_input, 'shell_prompt', return_value='$'), \
                patch.object(terminal_input, 'time', fake_time):
            with self.assertRaises(RuntimeError):
                terminal_input.start_agent(entry, 'antigravity', run=run2)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertTrue(any(agy_hooks.OPTION in c.args[0] and '-u' in c.args[0] for c in run2.call_args_list))

    def test_agy_gemini_sh_merges_settings_and_preserves_option_values_containing_settings(self):
        """r2 Finding 2: option values (-i '--settings', -i JSON, --add-dir) are never treated as --settings flags."""
        key_file = self.tmp / 'gemini-key'
        key_file.write_text('fake-gemini-key-for-agy-hooks-test')
        key_file.chmod(0o600)
        fake_agy = self.tmp / 'agy'
        fake_agy.write_text(
            '#!/usr/bin/env python3\n'
            'import json, sys\n'
            'print(json.dumps(sys.argv[1:]), flush=True)\n'
        )
        fake_agy.chmod(0o700)
        launch_dir, _, _ = agy_hooks.create_launch_dir('%3', base=self.root)
        settings_file = self.tmp / 'caller.json'
        settings_file.write_bytes(b'\xef\xbb\xbf{"agentMode":"plan","showTips":false,"modelProvider":"google"}')
        script = Path(delegate.__file__).with_name('agy_gemini.sh')
        env = dict(os.environ, PATH=f'{self.tmp}:/usr/bin:/bin')

        cases = [
            # Prompt text literally '--settings' (must NOT fail with missing value!)
            (['--mode', 'auto', '-i', '--settings'],
             {'modelProvider': 'gemini', 'showFeedbackSurvey': False},
             ['--mode', 'auto', '-i', '--settings']),
            # Prompt text in --settings=JSON form (must NOT be parsed as settings!)
            (['--mode', 'auto', '-i', '--settings={"agentMode":"plan"}'],
             {'modelProvider': 'gemini', 'showFeedbackSurvey': False},
             ['--mode', 'auto', '-i', '--settings={"agentMode":"plan"}']),
            # Real --settings X PLUS prompt text '--settings' (both handled cleanly!)
            (['--add-dir', str(launch_dir), '--settings', '{"agentMode":"plan"}', '-i', '--settings'],
             {'modelProvider': 'gemini', 'showFeedbackSurvey': False, 'agentMode': 'plan'},
             ['--add-dir', str(launch_dir), '-i', '--settings']),
            # Real --settings=X PLUS prompt text '--settings={"agentMode":"auto"}'
            (['--add-dir', str(launch_dir), '--settings={"agentMode":"plan","modelProvider":"google"}',
              '-i', '--settings={"agentMode":"auto"}'],
             {'modelProvider': 'gemini', 'showFeedbackSurvey': False, 'agentMode': 'plan'},
             ['--add-dir', str(launch_dir), '-i', '--settings={"agentMode":"auto"}']),
            # Real --settings file (with BOM) and --settings=file
            (['--add-dir', str(launch_dir), '--settings', str(settings_file)],
             {'modelProvider': 'gemini', 'showFeedbackSurvey': False, 'agentMode': 'plan', 'showTips': False},
             ['--add-dir', str(launch_dir)]),
            (['--add-dir', str(launch_dir), f'--settings={settings_file}'],
             {'modelProvider': 'gemini', 'showFeedbackSurvey': False, 'agentMode': 'plan', 'showTips': False},
             ['--add-dir', str(launch_dir)]),
        ]
        for extra, expected_settings, expected_rest in cases:
            with self.subTest(extra=extra):
                proc = subprocess.run(
                    ['sh', str(script), str(key_file), *extra],
                    capture_output=True, text=True, env=env, timeout=10,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                forwarded = json.loads(proc.stdout)
                self.assertEqual(forwarded[0], '--settings')
                self.assertEqual(json.loads(forwarded[1]), expected_settings)
                self.assertEqual(forwarded[2:], expected_rest)

    def test_delegate_start_and_launch_in_clean_up_on_command_construction_failure(self):
        source = {'id': '%1', 'agent': 'claude', 'thread': None, 'tmux_session': 'work'}
        run = Mock(return_value=_ok())
        with patch.object(provider, 'launch', return_value=None), \
                patch.object(delegate, 'new_window_after', return_value='%55'), \
                patch.object(delegate, 'write_prompt', return_value=Path('/tmp/p.md')), \
                patch.object(delegate, 'launch_command', side_effect=RuntimeError('command build failed')):
            with self.assertRaises(RuntimeError):
                delegate.start(source, {'agent': 'antigravity', 'message': 'Run check'}, str(self.tmp), run=run)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertTrue(any(agy_hooks.OPTION in c.args[0] and '-u' in c.args[0] for c in run.call_args_list))

        run2 = Mock(return_value=_ok())
        with patch.object(provider, 'launch', return_value=None), \
                patch.object(delegate, 'write_prompt', return_value=Path('/tmp/p.md')), \
                patch.object(delegate, 'launch_command', side_effect=RuntimeError('launch_in build failed')):
            with self.assertRaises(RuntimeError):
                delegate.launch_in('%56', {'agent': 'antigravity', 'message': 'Run check'}, run=run2)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertTrue(any(agy_hooks.OPTION in c.args[0] and '-u' in c.args[0] for c in run2.call_args_list))

    def test_delegate_start_and_launch_in_reject_ctrl_u_and_ctrl_c_in_hooks_dir(self):
        """r3 Finding 3: both delegate launch paths drop hooks_dir containing control chars (Ctrl-U, Ctrl-C)."""
        source = {'id': '%1', 'agent': 'claude', 'thread': None, 'tmux_session': 'work'}
        for label, bad_char in (('ctrl-u', '\x15'), ('ctrl-c', '\x03')):
            bad_root = self.tmp / f'hooks-{label}-{bad_char}dir'
            with self.subTest(control=label, path='delegate.start'):
                run = Mock(return_value=_ok())
                with patch.object(paths, 'agy_hooks', return_value=bad_root), \
                        patch.object(provider, 'launch', return_value=None), \
                        patch.object(provider, 'sandbox_status', return_value={'available': True, 'mode': 'auto', 'reason': None}), \
                        patch.object(delegate, 'new_window_after', return_value='%57'), \
                        patch.object(delegate, 'write_prompt', return_value=Path('/tmp/p.md')):
                    delegate.start(source, {'agent': 'antigravity', 'message': 'Run check'}, str(self.tmp), run=run)
                send_call = next(c for c in run.call_args_list if 'send-keys' in c.args[0] and '-l' in c.args[0])
                typed = send_call.args[0][-1]
                self.assertNotIn('--add-dir', typed)
                self.assertNotIn(bad_char, typed)
                self.assertEqual(list(bad_root.iterdir()), [])
                self.assertTrue(any(agy_hooks.OPTION in c.args[0] and '-u' in c.args[0] for c in run.call_args_list))

            with self.subTest(control=label, path='delegate.launch_in'):
                run = Mock(return_value=_ok())
                with patch.object(paths, 'agy_hooks', return_value=bad_root), \
                        patch.object(provider, 'launch', return_value=None), \
                        patch.object(provider, 'sandbox_status', return_value={'available': True, 'mode': 'auto', 'reason': None}), \
                        patch.object(delegate, 'write_prompt', return_value=Path('/tmp/p.md')):
                    delegate.launch_in('%58', {'agent': 'antigravity', 'message': 'Run check'}, run=run)
                send_call = next(c for c in run.call_args_list if 'send-keys' in c.args[0] and '-l' in c.args[0])
                typed = send_call.args[0][-1]
                self.assertNotIn('--add-dir', typed)
                self.assertNotIn(bad_char, typed)
                self.assertEqual(list(bad_root.iterdir()), [])
                self.assertTrue(any(agy_hooks.OPTION in c.args[0] and '-u' in c.args[0] for c in run.call_args_list))

    def test_vertex_launcher_passes_add_dir_and_preserves_tether_context_store_env(self):
        nonce = 'f' * 32
        hooks_dir = self.root / f'pane-9-{nonce}'
        cmd = terminal_input.antigravity_command(provider.VERTEX, mode='auto', hooks_dir=hooks_dir)
        argv = shlex.split(cmd)
        self.assertEqual(argv[-2:], ['--add-dir', str(hooks_dir)])
        self.assertEqual(argv[0], f'TETHER_AGY_VERTEX_HOME={provider.VERTEX_HOME}')
        self.assertIn('agy_vertex.py', argv[3])

        vertex_home = self.tmp / 'vertex-home'
        exec_calls = []
        clean_env = {k: v for k, v in os.environ.items()
                     if k not in ('MOBILE_TMUX_CONFIG', 'TETHER_HOME', 'MOBILE_TMUX_CACHE', 'TETHER_AGY_HOOKS')}
        clean_env.update({'GEMINI_API_KEY': 'secret', 'TMUX': '/tmp/s,1,0', 'TMUX_PANE': '%9'})
        with patch.object(provider, 'vertex_env', return_value={
            'GOOGLE_APPLICATION_CREDENTIALS': str(self.tmp / 'cred.json'),
            'GOOGLE_CLOUD_PROJECT': 'proj',
            'GOOGLE_CLOUD_LOCATION': 'global',
            'AGY_ADC_AUTH': '1',
        }), patch.object(provider, 'agy_binary', return_value='/usr/bin/true'), \
                patch.object(provider, 'VERTEX_HOME', vertex_home), \
                patch.object(agy_vertex.os, 'execve', side_effect=lambda *a: exec_calls.append(a)), \
                patch.dict(os.environ, clean_env, clear=True):
            rc = agy_vertex.main(['--mode', 'auto', '--add-dir', str(hooks_dir)])
        self.assertIsNone(rc)
        self.assertEqual(len(exec_calls), 1)
        _, exec_argv, exec_env = exec_calls[0]
        self.assertEqual(exec_argv, ['agy', '--mode', 'auto', '--add-dir', str(hooks_dir)])
        self.assertEqual(exec_env['HOME'], str(vertex_home.resolve()))
        self.assertEqual(exec_env['TETHER_AGY_HOOKS'], str(self.root))
        self.assertEqual(exec_env['MOBILE_TMUX_CONFIG'], str(paths.CONFIG))
        self.assertEqual(exec_env['TETHER_HOME'], str(paths.TETHER))
        self.assertEqual(exec_env['MOBILE_TMUX_CACHE'], str(paths.CACHE))
        self.assertNotIn('GEMINI_API_KEY', exec_env)

    def test_unittest_environment_clears_agy_hooks_and_vertex_home_overrides(self):
        code = (
            'import os, sys, unittest\n'
            'def check():\n'
            '    import paths, antigravity_provider\n'
            '    assert "TETHER_AGY_HOOKS" not in os.environ\n'
            '    assert "TETHER_AGY_VERTEX_HOME" not in os.environ\n'
            '    assert paths.agy_hooks().is_relative_to(paths.HOME)\n'
            '    assert antigravity_provider.VERTEX_HOME.is_relative_to(paths.HOME)\n'
            'res = unittest.FunctionTestCase(check).run()\n'
            'assert res.wasSuccessful(), res.failures + res.errors\n'
        )
        env = {
            'PATH': os.defpath,
            'TETHER_AGY_HOOKS': '/tmp/leaked-agy-hooks',
            'TETHER_AGY_VERTEX_HOME': '/tmp/leaked-vertex-home',
        }
        proc = subprocess.run(
            [sys.executable, '-S', '-c', code],
            cwd=Path(__file__).resolve().parent, env=env,
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)


class AgyBrowserMcpTests(unittest.TestCase):
    ENDPOINT = 'ws://127.0.0.1:29131/cdp/' + ('A' * 43)

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.tmp / 'agy-hooks'
        self.enterContext(patch.object(paths, 'CACHE', self.tmp / 'cache'))
        self.enterContext(patch.object(paths, 'agy_hooks', return_value=self.root))

    def _fake_proxy(self, *, url=None, available=True, owner=True, stopped=False, config_path=...):
        proxy = Mock()
        proxy.url = self.ENDPOINT if url is None else url
        proxy.owner = owner
        proxy.stopped = stopped
        proxy.config_path = (self.tmp / 'agent-browser.json') if config_path is ... else config_path
        proxy.availability.return_value = (available, '' if available else 'Agent browser is disabled.')
        return proxy

    def test_mcp_payload_uses_tether_name_isolated_python_launcher_and_requires_abs_config(self):
        cfg = self.tmp / 'agent-browser.json'
        payload = agy_hooks.mcp_payload(cfg)
        self.assertEqual(list(payload.keys()), ['mcpServers'])
        self.assertEqual(list(payload['mcpServers'].keys()), ['tether_browser'])
        server = payload['mcpServers']['tether_browser']
        self.assertEqual(server['command'], paths.AGENT_PYTHON)
        self.assertEqual(server['args'], ['-I', str(agy_hooks.BROWSER_MCP_SCRIPT), '--config', str(cfg)])
        # CDP endpoint/token must never be written to disk or argv.
        self.assertNotIn('env', server)
        raw = json.dumps(payload)
        self.assertNotIn('PLAYWRIGHT_MCP_CDP_ENDPOINT', raw)
        self.assertNotIn('ws://', raw)

        for bad_cfg in (None, '', 'relative/agent-browser.json', Path('relative/agent-browser.json')):
            with self.subTest(config_path=bad_cfg):
                with self.assertRaises(ValueError):
                    agy_hooks.mcp_payload(bad_cfg)

    def test_tether_browser_does_not_collide_with_global_playwright_server(self):
        fake_home = self.tmp / 'home'
        global_mcp = fake_home / '.gemini' / 'config' / 'mcp_config.json'
        global_mcp.parent.mkdir(parents=True)
        global_mcp.write_text(json.dumps({
            'mcpServers': {
                'playwright': {'command': 'npx', 'args': ['@playwright/mcp@latest', '--browser', 'firefox']},
                'scrut': {'url': 'https://mcp.us.scrut.io/mcp'},
            }
        }), encoding='utf-8')
        launch_dir, _, _ = agy_hooks.create_launch_dir(
            '%49', base=self.root, include_browser_mcp=True,
            browser_config_path=self.tmp / 'agent-browser.json',
        )
        launch_mcp = launch_dir / '.agents' / 'mcp_config.json'

        # Global config first (matching agy's precedence where global 'playwright' blocks a duplicate 'playwright').
        merged = {}
        antigravity_catalog.add_mcp(merged, global_mcp, 'global')
        antigravity_catalog.add_mcp(merged, launch_mcp, 'workspace')
        self.assertEqual(set(merged.keys()), {'playwright', 'scrut', 'tether_browser'})
        self.assertEqual(merged['playwright']['source'], 'global')
        self.assertEqual(merged['tether_browser']['source'], 'workspace')

    def test_shared_browser_available_tracks_live_proxy_availability_and_absolute_config_path(self):
        with patch.object(browser_cdp, 'PROXY', None):
            self.assertFalse(agy_hooks.shared_browser_available())
        with patch.object(browser_cdp, 'PROXY', self._fake_proxy()):
            self.assertTrue(agy_hooks.shared_browser_available())
        for kw in (
            {'available': False},
            {'owner': False},
            {'owner': None},
            {'stopped': True},
            {'config_path': None},
            {'config_path': Path('relative/agent-browser.json')},
            {'config_path': 'relative/agent-browser.json'},
        ):
            with self.subTest(**kw):
                with patch.object(browser_cdp, 'PROXY', self._fake_proxy(**kw)):
                    self.assertFalse(agy_hooks.shared_browser_available())
                    self.assertEqual(agy_hooks.shared_browser_config(), (False, None))

    def test_create_verify_and_cleanup_with_mcp_config_and_birth_inodes(self):
        cfg = self.tmp / 'agent-browser.json'
        launch_dir, nonce, birth = agy_hooks.create_launch_dir(
            '%51', base=self.root, include_browser_mcp=True, browser_config_path=cfg,
        )
        mcp_file = launch_dir / '.agents' / 'mcp_config.json'
        self.assertTrue(mcp_file.is_file())
        mst = os.lstat(mcp_file)
        self.assertEqual(stat.S_IMODE(mst.st_mode), 0o400)
        self.assertEqual(mst.st_uid, os.getuid())
        self.assertEqual((birth['mcp_dev'], birth['mcp_ino']), (mst.st_dev, mst.st_ino))
        mcp_text = mcp_file.read_text(encoding='utf-8')
        self.assertEqual(json.loads(mcp_text), agy_hooks.mcp_payload(cfg))
        self.assertNotIn(self.ENDPOINT, mcp_text)
        self.assertNotIn('PLAYWRIGHT_MCP_CDP_ENDPOINT', mcp_text)

        rec = _record(nonce, birth)
        tmux = Mock(return_value=_ok(f'%51\t1000\t{json.dumps(rec)}\t{self.tmp}'))
        verified = agy_hooks.verify_launch(
            launch_dir, cid='cid-mcp-1',
            env={'TMUX': '/tmp/sock,1,0', 'TMUX_PANE': '%51'},
            tmux=tmux, base=self.root,
            find_agy=lambda *_: (2000, '200'), is_alive=lambda *_: True,
        )
        self.assertIsNotNone(verified)
        self.assertTrue(verified['has_mcp'])

        # Relaxed mode on mcp_config.json must be refused.
        os.chmod(launch_dir / '.agents', 0o700)
        os.chmod(mcp_file, 0o444)
        os.chmod(launch_dir / '.agents', 0o500)
        self.assertIsNone(agy_hooks.verify_launch(
            launch_dir, cid='cid-mcp-1',
            env={'TMUX': '/tmp/sock,1,0', 'TMUX_PANE': '%51'},
            tmux=tmux, base=self.root,
            find_agy=lambda *_: (2000, '200'), is_alive=lambda *_: True,
        ))
        os.chmod(launch_dir / '.agents', 0o700)
        os.chmod(mcp_file, 0o400)
        os.chmod(launch_dir / '.agents', 0o500)

        # cleanup_stale must remove launch dirs containing mcp_config.json using birth inodes from the pane record.
        stale_tmux = Mock(side_effect=[
            _ok(f'%51\t1000\t{json.dumps(rec)}\n'),
            _ok(),
        ])
        self.assertEqual(
            agy_hooks.cleanup_stale(run=stale_tmux, base=self.root, is_alive=lambda *_: False),
            1,
        )
        self.assertFalse(launch_dir.exists())

        # Dead-process retirement in verify_launch must also cleanly remove a folder with mcp_config.json.
        dead_dir, dead_nonce, dead_birth = agy_hooks.create_launch_dir(
            '%55', base=self.root, include_browser_mcp=True, browser_config_path=cfg,
        )
        dead_rec = _record(dead_nonce, dead_birth)
        dead_tmux = Mock(side_effect=[
            _ok(f'%55\t1000\t{json.dumps(dead_rec)}\t{self.tmp}'),
            _ok(),
        ])
        self.assertIsNone(agy_hooks.verify_launch(
            dead_dir, cid='cid-dead',
            env={'TMUX': '/tmp/sock,1,0', 'TMUX_PANE': '%55'},
            tmux=dead_tmux, base=self.root,
            find_agy=lambda *_: (2000, '200'), is_alive=lambda pid, st: pid == 1000,
        ))
        self.assertFalse(dead_dir.exists())

        # Missing mcp_config.json when birth recorded mcp_dev/mcp_ino must be refused by verify_launch.
        miss_dir, miss_nonce, miss_birth = agy_hooks.create_launch_dir(
            '%56', base=self.root, include_browser_mcp=True, browser_config_path=cfg,
        )
        os.chmod(miss_dir, 0o700)
        os.chmod(miss_dir / '.agents', 0o700)
        (miss_dir / '.agents' / 'mcp_config.json').unlink()
        os.chmod(miss_dir / '.agents', 0o500)
        os.chmod(miss_dir, 0o500)
        miss_rec = _record(miss_nonce, miss_birth)
        miss_tmux = Mock(return_value=_ok(f'%56\t1000\t{json.dumps(miss_rec)}\t{self.tmp}'))
        self.assertIsNone(agy_hooks.verify_launch(
            miss_dir, cid='cid-miss',
            env={'TMUX': '/tmp/sock,1,0', 'TMUX_PANE': '%56'},
            tmux=miss_tmux, base=self.root,
            find_agy=lambda *_: (2000, '200'), is_alive=lambda *_: True,
        ))
        self.assertEqual(agy_hooks.remove_pane('%56', base=self.root), 1)
        self.assertFalse(miss_dir.exists())

        # Half-populated or non-int mcp_dev/mcp_ino in @tether_agy_launch must be rejected.
        for bad_extra in ({'mcp_dev': 1}, {'mcp_ino': 2}, {'mcp_dev': True, 'mcp_ino': 2}, {'mcp_dev': -1, 'mcp_ino': 2}):
            bad_rec = dict(_record(nonce, {k: birth[k] for k in agy_hooks._BIRTH_KEYS}), **bad_extra)
            self.assertIsNone(agy_hooks._parse_record(json.dumps(bad_rec)))

    def test_session_start_workspace_note_announces_mcp_config_only_when_created(self):
        work_dir = self.tmp / 'work'
        work_dir.mkdir()
        for include_mcp in (False, True):
            with self.subTest(include_mcp=include_mcp):
                pane = '%68' if include_mcp else '%67'
                launch_dir, nonce, birth = agy_hooks.create_launch_dir(
                    pane, base=self.root, include_browser_mcp=include_mcp,
                    browser_config_path=(self.tmp / 'agent-browser.json' if include_mcp else None),
                )
                rec = _record(nonce, birth)
                tmux = Mock(return_value=_ok(f'{pane}\t1000\t{json.dumps(rec)}\t{work_dir}'))
                data = {
                    'hookEventName': 'SessionStart',
                    'conversationId': f'cid-note-{int(include_mcp)}',
                    'workspacePaths': [str(work_dir), str(launch_dir)],
                }
                with patch.object(projects, 'session_project', return_value=(None, None)), \
                        patch.object(groups, 'group_of_pane', return_value=(None, None)):
                    out, _ = claude_hooks.agy_hook_output(
                        data, launch_dir=launch_dir,
                        env={'TMUX': '/tmp/sock,1,0', 'TMUX_PANE': pane},
                        tmux=tmux, base=self.root,
                        find_agy=lambda *_: (2000, '200'), is_alive=lambda *_: True,
                    )
                text = json.loads(out)['injectSteps'][0]['systemMessage']['systemMessage']
                self.assertIn('.agents/hooks.json', text)
                if include_mcp:
                    self.assertIn('.agents/mcp_config.json', text)
                else:
                    self.assertNotIn('mcp_config.json', text)

    def test_mcp_config_inode_swap_fifo_or_unexpected_file_is_refused(self):
        # 1. Replaced inode on mcp_config.json must not be unlinked or verified.
        cfg = self.tmp / 'agent-browser.json'
        launch_dir, nonce, birth = agy_hooks.create_launch_dir(
            '%52', base=self.root, include_browser_mcp=True, browser_config_path=cfg,
        )
        agents_dir = launch_dir / '.agents'
        mcp_file = agents_dir / 'mcp_config.json'
        kept = self.tmp / 'kept-mcp.json'
        os.chmod(launch_dir, 0o700)
        os.chmod(agents_dir, 0o700)
        mcp_file.rename(kept)
        mcp_file.write_text('{"mcpServers":{}}\n', encoding='utf-8')
        os.chmod(mcp_file, 0o400)
        os.chmod(agents_dir, 0o500)
        os.chmod(launch_dir, 0o500)

        rec = _record(nonce, birth)
        tmux = Mock(return_value=_ok(f'%52\t1000\t{json.dumps(rec)}\t{self.tmp}'))
        self.assertIsNone(agy_hooks.verify_launch(
            launch_dir, cid='cid-swap',
            env={'TMUX': '/tmp/sock,1,0', 'TMUX_PANE': '%52'},
            tmux=tmux, base=self.root,
            find_agy=lambda *_: (2000, '200'), is_alive=lambda *_: True,
        ))
        self.assertEqual(agy_hooks.remove_pane('%52', base=self.root), 0)
        self.assertTrue(mcp_file.is_file())
        os.chmod(launch_dir, 0o700)
        os.chmod(agents_dir, 0o700)

        # 2. Real FIFO replacing mcp_config.json must never block remove_pane or verify_launch.
        fifo_dir, fifo_nonce, fifo_birth = agy_hooks.create_launch_dir(
            '%57', base=self.root, include_browser_mcp=True, browser_config_path=cfg,
        )
        fifo_agents = fifo_dir / '.agents'
        fifo_mcp = fifo_agents / 'mcp_config.json'
        os.chmod(fifo_dir, 0o700)
        os.chmod(fifo_agents, 0o700)
        fifo_mcp.unlink()
        os.mkfifo(fifo_mcp, 0o400)
        os.chmod(fifo_agents, 0o500)
        os.chmod(fifo_dir, 0o500)
        self.assertEqual(agy_hooks.remove_pane('%57', base=self.root), 0)
        self.assertTrue(stat.S_ISFIFO(os.lstat(fifo_mcp).st_mode))
        fifo_rec = _record(fifo_nonce, fifo_birth)
        fifo_tmux = Mock(return_value=_ok(f'%57\t1000\t{json.dumps(fifo_rec)}\t{self.tmp}'))
        self.assertIsNone(agy_hooks.verify_launch(
            fifo_dir, cid='cid-fifo-mcp',
            env={'TMUX': '/tmp/sock,1,0', 'TMUX_PANE': '%57'},
            tmux=fifo_tmux, base=self.root,
            find_agy=lambda *_: (2000, '200'), is_alive=lambda *_: True,
        ))
        os.chmod(fifo_dir, 0o700)
        os.chmod(fifo_agents, 0o700)

        # 3. Unexpected mcp_config.json planted in a folder born without one must be refused.
        plain_dir, plain_nonce, plain_birth = agy_hooks.create_launch_dir('%53', base=self.root)
        plain_agents = plain_dir / '.agents'
        os.chmod(plain_dir, 0o700)
        os.chmod(plain_agents, 0o700)
        (plain_agents / 'mcp_config.json').write_text('{"mcpServers":{}}\n', encoding='utf-8')
        os.chmod(plain_agents / 'mcp_config.json', 0o400)
        os.chmod(plain_agents, 0o500)
        os.chmod(plain_dir, 0o500)

        plain_rec = _record(plain_nonce, plain_birth)
        plain_tmux = Mock(return_value=_ok(f'%53\t1000\t{json.dumps(plain_rec)}\t{self.tmp}'))
        self.assertIsNone(agy_hooks.verify_launch(
            plain_dir, cid='cid-plant',
            env={'TMUX': '/tmp/sock,1,0', 'TMUX_PANE': '%53'},
            tmux=plain_tmux, base=self.root,
            find_agy=lambda *_: (2000, '200'), is_alive=lambda *_: True,
        ))
        self.assertEqual(agy_hooks.remove_pane('%53', base=self.root), 0)
        os.chmod(plain_dir, 0o700)
        os.chmod(plain_agents, 0o700)

    def test_create_launch_dir_rolls_back_both_files_if_mcp_write_fails(self):
        real_write = agy_hooks.os.write
        calls = {'n': 0}

        def fail_second_write(fd, data):
            calls['n'] += 1
            if calls['n'] >= 2:
                raise OSError('disk full')
            return real_write(fd, data)

        with patch.object(agy_hooks.os, 'write', side_effect=fail_second_write):
            with self.assertRaises(OSError):
                agy_hooks.create_launch_dir(
                    '%54', base=self.root, include_browser_mcp=True,
                    browser_config_path=self.tmp / 'agent-browser.json',
                )
        self.assertEqual(list(self.root.iterdir()), [])

    def test_launch_paths_wire_per_launch_tether_browser_without_token_on_disk_or_editing_gemini(self):
        fake_home = self.tmp / 'home'
        gemini_mcp = fake_home / '.gemini' / 'config' / 'mcp_config.json'
        gemini_mcp.parent.mkdir(parents=True)
        original_global = json.dumps({'mcpServers': {'scrut': {'url': 'https://mcp.us.scrut.io/mcp'}}}) + '\n'
        gemini_mcp.write_text(original_global, encoding='utf-8')
        work_dir = self.tmp / 'work'
        work_dir.mkdir()

        def run_for(pane):
            def _run(argv, **kwargs):
                if 'display-message' in argv:
                    return _ok(f'{pane}\t1000\n')
                return _ok()
            return _run

        cfg_path = fake_home / '.config' / 'mobile-tmux' / 'agent-browser.json'
        with patch.object(paths, 'HOME', fake_home), \
                patch.object(browser_cdp, 'PROXY', self._fake_proxy(config_path=cfg_path)), \
                patch.object(agy_hooks, 'bind_launch_process', return_value=None), \
                patch.object(provider, 'sandbox_status', return_value={'available': True, 'mode': 'auto', 'reason': None}):
            # 1. terminal_input.start_agent
            nonce1 = '1' * 32
            launch1 = self.root / f'pane-60-{nonce1}'
            typed1 = (
                f'HOME={shlex.quote(str(fake_home))} agy --mode auto '
                f'--settings \'{{"showFeedbackSurvey":false}}\' --dangerously-skip-permissions --sandbox --add-dir {shlex.quote(str(launch1))}'
            )
            with patch.object(agy_hooks.secrets, 'token_hex', return_value=nonce1), \
                    patch.object(terminal_input, 'shell_prompt', side_effect=['$', '$', f'$ {typed1}']):
                terminal_input.start_agent({'id': '%60', 'agent': 'shell'}, 'antigravity', run=run_for('%60'))
            raw1 = (launch1 / '.agents' / 'mcp_config.json').read_text(encoding='utf-8')
            self.assertEqual(json.loads(raw1), agy_hooks.mcp_payload(config_path=cfg_path))
            self.assertNotIn(self.ENDPOINT, raw1)

            # 2. delegate.start
            nonce2 = '2' * 32
            launch2 = self.root / f'pane-61-{nonce2}'
            with patch.object(agy_hooks.secrets, 'token_hex', return_value=nonce2), \
                    patch.object(delegate, 'new_window_after', return_value='%61'), \
                    patch.object(delegate, 'write_prompt', return_value=self.tmp / 'p1.txt'), \
                    patch.object(delegate, '_check_launch_model'):
                delegate.start({'id': '%1', 'agent': 'claude', 'title': 'src'},
                               {'agent': 'antigravity', 'message': 'check browser'},
                               str(work_dir), run=run_for('%61'))
            self.assertEqual(
                json.loads((launch2 / '.agents' / 'mcp_config.json').read_text(encoding='utf-8')),
                agy_hooks.mcp_payload(config_path=cfg_path),
            )

            # 3. delegate.launch_in
            nonce3 = '3' * 32
            launch3 = self.root / f'pane-62-{nonce3}'
            with patch.object(agy_hooks.secrets, 'token_hex', return_value=nonce3), \
                    patch.object(delegate, 'write_prompt', return_value=self.tmp / 'p2.txt'), \
                    patch.object(delegate, '_check_launch_model'):
                delegate.launch_in('%62', {'agent': 'antigravity', 'message': 'first task'}, run=run_for('%62'))
            self.assertEqual(
                json.loads((launch3 / '.agents' / 'mcp_config.json').read_text(encoding='utf-8')),
                agy_hooks.mcp_payload(config_path=cfg_path),
            )

            # 4. When shared browser is disabled, no mcp_config.json is created.
            nonce4 = '4' * 32
            launch4 = self.root / f'pane-63-{nonce4}'
            with patch.object(browser_cdp, 'PROXY', self._fake_proxy(available=False)), \
                    patch.object(agy_hooks.secrets, 'token_hex', return_value=nonce4), \
                    patch.object(delegate, 'write_prompt', return_value=self.tmp / 'p3.txt'), \
                    patch.object(delegate, '_check_launch_model'):
                delegate.launch_in('%63', {'agent': 'antigravity', 'message': 'no browser'}, run=run_for('%63'))
            self.assertTrue((launch4 / '.agents' / 'hooks.json').is_file())
            self.assertFalse((launch4 / '.agents' / 'mcp_config.json').exists())

            # 5. When server config_path is relative (Finding 3), omit mcp_config.json (never fall back to child env).
            nonce5 = '5' * 32
            launch5 = self.root / f'pane-64-{nonce5}'
            with patch.object(browser_cdp, 'PROXY', self._fake_proxy(config_path=Path('relative/agent-browser.json'))), \
                    patch.object(agy_hooks.secrets, 'token_hex', return_value=nonce5), \
                    patch.object(delegate, 'write_prompt', return_value=self.tmp / 'p4.txt'), \
                    patch.object(delegate, '_check_launch_model'):
                delegate.launch_in('%64', {'agent': 'antigravity', 'message': 'relative cfg'}, run=run_for('%64'))
            self.assertTrue((launch5 / '.agents' / 'hooks.json').is_file())
            self.assertFalse((launch5 / '.agents' / 'mcp_config.json').exists())

        # Global ~/.gemini/config/mcp_config.json must never be touched.
        self.assertEqual(gemini_mcp.read_text(encoding='utf-8'), original_global)

    def test_vertex_launcher_preserves_browser_cdp_env_for_mcp_inheritance(self):
        vertex_home = self.tmp / 'vertex-home'
        exec_calls = []
        clean_env = {
            'PATH': os.defpath,
            'TMUX': '/tmp/s,1,0',
            'TMUX_PANE': '%9',
            'PLAYWRIGHT_MCP_CDP_ENDPOINT': self.ENDPOINT,
            'TETHER_CDP_URL': self.ENDPOINT,
        }
        with patch.object(provider, 'vertex_env', return_value={
            'GOOGLE_APPLICATION_CREDENTIALS': str(self.tmp / 'cred.json'),
            'GOOGLE_CLOUD_PROJECT': 'proj',
            'GOOGLE_CLOUD_LOCATION': 'global',
            'AGY_ADC_AUTH': '1',
        }), patch.object(provider, 'agy_binary', return_value='/usr/bin/true'), \
                patch.object(provider, 'VERTEX_HOME', vertex_home), \
                patch.object(agy_vertex.os, 'execve', side_effect=lambda *a: exec_calls.append(a)), \
                patch.dict(os.environ, clean_env, clear=True):
            agy_vertex.main(['--mode', 'auto'])
        self.assertEqual(len(exec_calls), 1)
        _, _, exec_env = exec_calls[0]
        self.assertEqual(exec_env['PLAYWRIGHT_MCP_CDP_ENDPOINT'], self.ENDPOINT)
        self.assertEqual(exec_env['TETHER_CDP_URL'], self.ENDPOINT)

    def test_has_matching_global_browser_mcp_strict_gate_and_path_override(self):
        cfg_path = self.tmp / 'agent-browser.json'
        expected = agy_hooks.mcp_payload(cfg_path)['mcpServers'][agy_hooks.BROWSER_MCP_NAME]
        global_cfg = self.tmp / 'global-mcp.json'

        # Missing file -> False
        self.assertFalse(agy_hooks.has_matching_global_browser_mcp(cfg_path, global_mcp_config=global_cfg))

        def write_global(obj):
            raw = json.dumps(obj, indent=2) + '\n'
            global_cfg.write_text(raw, encoding='utf-8')
            return raw

        # Matching entry alongside another MCP server -> True, and file untouched
        original = write_global({
            'mcpServers': {
                'other': {'command': 'npx', 'args': ['-y', 'other-mcp']},
                agy_hooks.BROWSER_MCP_NAME: dict(expected),
            }
        })
        self.assertTrue(agy_hooks.has_matching_global_browser_mcp(cfg_path, global_mcp_config=global_cfg))
        self.assertEqual(global_cfg.read_text(encoding='utf-8'), original)

        # Every non-matching or unsafe variant must return False (fail-closed)
        bad_payloads = [
            {'mcpServers': {'other': {'command': 'npx', 'args': []}}},
            {'mcpServers': {agy_hooks.BROWSER_MCP_NAME: {**expected, 'command': 'python3'}}},
            {'mcpServers': {agy_hooks.BROWSER_MCP_NAME: {**expected, 'args': expected['args'][1:]}}},
            {'mcpServers': {agy_hooks.BROWSER_MCP_NAME: {**expected, 'args': [*expected['args'], '--extra']}}},
            {'mcpServers': {agy_hooks.BROWSER_MCP_NAME: {**expected, 'args': ['-I', str(agy_hooks.BROWSER_MCP_SCRIPT), '--config', str(self.tmp / 'other.json')]}}},
            {'mcpServers': {agy_hooks.BROWSER_MCP_NAME: {**expected, 'disabled': False}}},
            {'mcpServers': {agy_hooks.BROWSER_MCP_NAME: {**expected, 'disabled': True}}},
            {'mcpServers': {agy_hooks.BROWSER_MCP_NAME: {**expected, 'env': {}}}},
            {'mcpServers': {agy_hooks.BROWSER_MCP_NAME: {**expected, 'url': 'http://127.0.0.1:9999'}}},
            {'mcpServers': {agy_hooks.BROWSER_MCP_NAME: {**expected, 'serverUrl': 'http://127.0.0.1:9999'}}},
            {'mcpServers': {agy_hooks.BROWSER_MCP_NAME: {**expected, 'env': {'PATH': '/tmp'}}}},
            {'mcpServers': {agy_hooks.BROWSER_MCP_NAME: {**expected, 'cwd': '/tmp'}}},
            {'mcpServers': 'not-a-dict'},
            ['not-a-dict'],
        ]
        for payload in bad_payloads:
            write_global(payload)
            with self.subTest(payload=payload):
                self.assertFalse(agy_hooks.has_matching_global_browser_mcp(cfg_path, global_mcp_config=global_cfg))

        # Relative config_path or oversized file must return False
        real_cfg = self.tmp / 'real-mcp.json'
        real_cfg.write_text(original, encoding='utf-8')
        self.assertFalse(agy_hooks.has_matching_global_browser_mcp(Path('relative.json'), global_mcp_config=real_cfg))
        with patch.object(agy_hooks, '_MAX_GLOBAL_MCP_BYTES', 16):
            self.assertFalse(agy_hooks.has_matching_global_browser_mcp(cfg_path, global_mcp_config=real_cfg))

    def _prepare_with_global(self, pane, home, cfg_path, nonce):
        def _run(argv, **kwargs):
            if 'display-message' in argv:
                return _ok(f'{pane}\t1000\n')
            return _ok()
        with patch.object(browser_cdp, 'PROXY', self._fake_proxy(config_path=cfg_path)), \
                patch.object(agy_hooks.secrets, 'token_hex', return_value=nonce):
            return agy_hooks.prepare_launch(pane, run=_run, base=self.root, home=home)

    def test_r1_finding1_and_rule1_symlink_traversal_on_home_gemini_config_or_file_keeps_per_launch_mcp(self):
        cfg_path = self.tmp / 'agent-browser.json'
        expected = agy_hooks.mcp_payload(cfg_path)['mcpServers'][agy_hooks.BROWSER_MCP_NAME]
        valid_raw = json.dumps({'mcpServers': {agy_hooks.BROWSER_MCP_NAME: expected}}) + '\n'

        real_home = self.tmp / 'real-home'
        real_mcp = real_home / '.gemini' / 'config' / 'mcp_config.json'
        real_mcp.parent.mkdir(parents=True)
        real_mcp.write_text(valid_raw, encoding='utf-8')
        self.assertTrue(agy_hooks.has_matching_global_browser_mcp(cfg_path, home=real_home))

        # 1. Symlinked <VERTEX_HOME>/.gemini redirecting outside launch home (r1 Finding 1)
        vertex_home = self.tmp / 'vertex-symlink-gemini'
        vertex_home.mkdir()
        (vertex_home / '.gemini').symlink_to(real_home / '.gemini')
        self.assertFalse(agy_hooks.has_matching_global_browser_mcp(cfg_path, home=vertex_home))
        launch1 = self._prepare_with_global('%81', vertex_home, cfg_path, '1' * 32)
        self.assertTrue((launch1 / '.agents' / 'mcp_config.json').is_file())

        # 2. Symlinked <home>/.gemini/config directory
        sym_config_home = self.tmp / 'home-symlink-config'
        (sym_config_home / '.gemini').mkdir(parents=True)
        (sym_config_home / '.gemini' / 'config').symlink_to(real_home / '.gemini' / 'config')
        self.assertFalse(agy_hooks.has_matching_global_browser_mcp(cfg_path, home=sym_config_home))
        launch2 = self._prepare_with_global('%82', sym_config_home, cfg_path, '2' * 32)
        self.assertTrue((launch2 / '.agents' / 'mcp_config.json').is_file())

        # 3. Symlinked launch home itself
        sym_home = self.tmp / 'home-symlink-root'
        sym_home.symlink_to(real_home)
        self.assertFalse(agy_hooks.has_matching_global_browser_mcp(cfg_path, home=sym_home))

        # 4. Symlinked mcp_config.json file
        sym_file_home = self.tmp / 'home-symlink-file'
        (sym_file_home / '.gemini' / 'config').mkdir(parents=True)
        (sym_file_home / '.gemini' / 'config' / 'mcp_config.json').symlink_to(real_mcp)
        self.assertFalse(agy_hooks.has_matching_global_browser_mcp(cfg_path, home=sym_file_home))

        # 5. Symlinked intermediate directory in global_mcp_config override and '..' traversal
        sym_dir = self.tmp / 'sym-override-dir'
        sym_dir.symlink_to(real_mcp.parent)
        self.assertFalse(agy_hooks.has_matching_global_browser_mcp(cfg_path, global_mcp_config=sym_dir / 'mcp_config.json'))
        self.assertFalse(agy_hooks.has_matching_global_browser_mcp(cfg_path, home=Path(f'{real_home}/../real-home')))

    def test_r1_finding2_and_rule3_exact_case_sensitive_keys_rejects_case_variants_and_extra_keys(self):
        cfg_path = self.tmp / 'agent-browser.json'
        expected = agy_hooks.mcp_payload(cfg_path)['mcpServers'][agy_hooks.BROWSER_MCP_NAME]
        home = self.tmp / 'home-r1-f2'
        mcp_file = home / '.gemini' / 'config' / 'mcp_config.json'
        mcp_file.parent.mkdir(parents=True)

        variants = [
            {**expected, 'Disabled': True},
            {**expected, 'Disabled': False},
            {**expected, 'disabled': False},
            {**expected, 'Command': '/usr/bin/false'},
            {**expected, 'Args': ['-I', '/tmp/other.py']},
            {'Command': expected['command'], 'args': expected['args']},
            {'command': expected['command'], 'Args': expected['args']},
            {**expected, 'env': {}},
            {**expected, 'timeout': 30},
            {'command': expected['command']},
            {'args': expected['args']},
        ]
        for idx, entry in enumerate(variants):
            mcp_file.write_text(json.dumps({'mcpServers': {agy_hooks.BROWSER_MCP_NAME: entry}}) + '\n', encoding='utf-8')
            with self.subTest(entry=entry):
                self.assertFalse(agy_hooks.has_matching_global_browser_mcp(cfg_path, home=home))
                launch = self._prepare_with_global(f'%{90 + idx}', home, cfg_path, f'{idx:032x}')
                self.assertTrue((launch / '.agents' / 'mcp_config.json').is_file())

    def test_r1_finding3_invalid_server_fields_keeps_per_launch_mcp(self):
        cfg_path = self.tmp / 'agent-browser.json'
        expected = agy_hooks.mcp_payload(cfg_path)['mcpServers'][agy_hooks.BROWSER_MCP_NAME]
        home = self.tmp / 'home-r1-f3'
        mcp_file = home / '.gemini' / 'config' / 'mcp_config.json'
        mcp_file.parent.mkdir(parents=True)

        for idx, extra in enumerate([
            {'disabledTools': 'browser_click'},
            {'disabledTools': ['browser_click']},
            {'headers': 'bad-headers'},
            {'headers': {'X-Test': '1'}},
        ]):
            mcp_file.write_text(
                json.dumps({'mcpServers': {agy_hooks.BROWSER_MCP_NAME: {**expected, **extra}}}) + '\n',
                encoding='utf-8',
            )
            with self.subTest(extra=extra):
                self.assertFalse(agy_hooks.has_matching_global_browser_mcp(cfg_path, home=home))
                launch = self._prepare_with_global(f'%{110 + idx}', home, cfg_path, f'a{idx:031x}')
                self.assertTrue((launch / '.agents' / 'mcp_config.json').is_file())

    def test_r1_finding4_and_rule2_strict_json_rejects_nan_infinity_and_duplicate_keys_at_every_level(self):
        cfg_path = self.tmp / 'agent-browser.json'
        expected = agy_hooks.mcp_payload(cfg_path)['mcpServers'][agy_hooks.BROWSER_MCP_NAME]
        expected_json = json.dumps(expected)
        home = self.tmp / 'home-r1-f4'
        mcp_file = home / '.gemini' / 'config' / 'mcp_config.json'
        mcp_file.parent.mkdir(parents=True)

        bad_json_docs = [
            # Non-finite JSON constants at top level and nested (r1 Finding 4)
            f'{{"metric": NaN, "mcpServers": {{"{agy_hooks.BROWSER_MCP_NAME}": {expected_json}}}}}',
            f'{{"metric": Infinity, "mcpServers": {{"{agy_hooks.BROWSER_MCP_NAME}": {expected_json}}}}}',
            f'{{"metric": -Infinity, "mcpServers": {{"{agy_hooks.BROWSER_MCP_NAME}": {expected_json}}}}}',
            f'{{"metric": 1e400, "mcpServers": {{"{agy_hooks.BROWSER_MCP_NAME}": {expected_json}}}}}',
            f'{{"metric": -1e400, "mcpServers": {{"{agy_hooks.BROWSER_MCP_NAME}": {expected_json}}}}}',
            f'{{"mcpServers": {{"other": {{"timeout": NaN}}, "{agy_hooks.BROWSER_MCP_NAME}": {expected_json}}}}}',
            # Duplicate keys at every level (Rule 2)
            f'{{"mcpServers": {{}}, "mcpServers": {{"{agy_hooks.BROWSER_MCP_NAME}": {expected_json}}}}}',
            f'{{"McpServers": {{}}, "mcpServers": {{"{agy_hooks.BROWSER_MCP_NAME}": {expected_json}}}}}',
            f'{{"mcpServers": {{"{agy_hooks.BROWSER_MCP_NAME}": {{"command": "bad", "args": []}}, "{agy_hooks.BROWSER_MCP_NAME}": {expected_json}}}}}',
            f'{{"mcpServers": {{"{agy_hooks.BROWSER_MCP_NAME}": {{"command": "bad", "command": {json.dumps(expected["command"])}, "args": {json.dumps(expected["args"])}}}}}}}',
            f'{{"mcpServers": {{"other": {{"k": 1, "k": 2}}, "{agy_hooks.BROWSER_MCP_NAME}": {expected_json}}}}}',
            '{broken json',
        ]
        for idx, raw in enumerate(bad_json_docs):
            mcp_file.write_text(raw, encoding='utf-8')
            with self.subTest(idx=idx, raw=raw[:80]):
                self.assertFalse(agy_hooks.has_matching_global_browser_mcp(cfg_path, home=home))
                launch = self._prepare_with_global(f'%{120 + idx}', home, cfg_path, f'b{idx:031x}')
                self.assertTrue((launch / '.agents' / 'mcp_config.json').is_file())

    def test_rule4_case_insensitive_mcpservers_name_collision_keeps_per_launch_mcp(self):
        cfg_path = self.tmp / 'agent-browser.json'
        expected = agy_hooks.mcp_payload(cfg_path)['mcpServers'][agy_hooks.BROWSER_MCP_NAME]
        home = self.tmp / 'home-rule4'
        mcp_file = home / '.gemini' / 'config' / 'mcp_config.json'
        mcp_file.parent.mkdir(parents=True)

        collisions = [
            {agy_hooks.BROWSER_MCP_NAME: expected, 'Tether_Browser': expected},
            {agy_hooks.BROWSER_MCP_NAME: expected, 'TETHER_BROWSER': {'command': '/bin/false', 'args': []}},
            {agy_hooks.BROWSER_MCP_NAME: expected, 'tether_brow\u017fer': expected},
            {'Tether_Browser': expected},
        ]
        for idx, servers in enumerate(collisions):
            mcp_file.write_text(json.dumps({'mcpServers': servers}) + '\n', encoding='utf-8')
            with self.subTest(keys=list(servers)):
                self.assertFalse(agy_hooks.has_matching_global_browser_mcp(cfg_path, home=home))
                launch = self._prepare_with_global(f'%{140 + idx}', home, cfg_path, f'c{idx:031x}')
                self.assertTrue((launch / '.agents' / 'mcp_config.json').is_file())

    def test_rule5_any_doubt_falls_back_to_per_launch_mcp(self):
        cfg_path = self.tmp / 'agent-browser.json'
        expected = agy_hooks.mcp_payload(cfg_path)['mcpServers'][agy_hooks.BROWSER_MCP_NAME]
        home = self.tmp / 'home-rule5'
        mcp_file = home / '.gemini' / 'config' / 'mcp_config.json'
        mcp_file.parent.mkdir(parents=True)

        # Non-dict sibling entry in mcpServers breaks Go unmarshaling -> fail closed and keep per-launch entry
        mcp_file.write_text(
            json.dumps({'mcpServers': {'broken': 'not-an-object', agy_hooks.BROWSER_MCP_NAME: expected}}) + '\n',
            encoding='utf-8',
        )
        self.assertFalse(agy_hooks.has_matching_global_browser_mcp(cfg_path, home=home))
        launch1 = self._prepare_with_global('%150', home, cfg_path, 'd' * 32)
        self.assertTrue((launch1 / '.agents' / 'mcp_config.json').is_file())

        # Invalid UTF-8 bytes -> fail closed and keep per-launch entry
        mcp_file.write_bytes(b'\xff\xfe{"mcpServers":{}}')
        self.assertFalse(agy_hooks.has_matching_global_browser_mcp(cfg_path, home=home))
        launch2 = self._prepare_with_global('%151', home, cfg_path, 'e' * 32)
        self.assertTrue((launch2 / '.agents' / 'mcp_config.json').is_file())

    def test_launch_paths_skip_duplicate_per_launch_mcp_when_global_entry_matches(self):
        fake_home = self.tmp / 'home-global'
        vertex_home = self.tmp / 'vertex-home'
        vertex_home.mkdir()
        cfg_path = fake_home / '.config' / 'mobile-tmux' / 'agent-browser.json'
        gemini_mcp = fake_home / '.gemini' / 'config' / 'mcp_config.json'
        gemini_mcp.parent.mkdir(parents=True)
        expected = agy_hooks.mcp_payload(cfg_path)['mcpServers'][agy_hooks.BROWSER_MCP_NAME]
        original_global = json.dumps({
            'mcpServers': {
                'other': {'command': 'npx', 'args': ['-y', 'other-mcp']},
                agy_hooks.BROWSER_MCP_NAME: expected,
            }
        }, indent=2) + '\n'
        gemini_mcp.write_text(original_global, encoding='utf-8')
        work_dir = self.tmp / 'work-global'
        work_dir.mkdir()

        def run_for(pane):
            def _run(argv, **kwargs):
                if 'display-message' in argv:
                    return _ok(f'{pane}\t1000\n')
                return _ok()
            return _run

        with patch.object(paths, 'HOME', fake_home), \
                patch.object(provider, 'VERTEX_HOME', vertex_home), \
                patch.object(browser_cdp, 'PROXY', self._fake_proxy(config_path=cfg_path)), \
                patch.object(agy_hooks, 'bind_launch_process', return_value=None), \
                patch.object(provider, 'sandbox_status', return_value={'available': True, 'mode': 'auto', 'reason': None}):
            # 1. terminal_input.start_agent omits duplicate per-launch mcp_config.json
            nonce1 = 'a' * 32
            launch1 = self.root / f'pane-70-{nonce1}'
            typed1 = (
                f'HOME={shlex.quote(str(fake_home))} agy --mode auto '
                f'--settings \'{{"showFeedbackSurvey":false}}\' --dangerously-skip-permissions --sandbox --add-dir {shlex.quote(str(launch1))}'
            )
            with patch.object(agy_hooks.secrets, 'token_hex', return_value=nonce1), \
                    patch.object(terminal_input, 'shell_prompt', side_effect=['$', '$', f'$ {typed1}']):
                terminal_input.start_agent({'id': '%70', 'agent': 'shell'}, 'antigravity', run=run_for('%70'))
            self.assertTrue((launch1 / '.agents' / 'hooks.json').is_file())
            self.assertFalse((launch1 / '.agents' / 'mcp_config.json').exists())

            # 2. delegate.start omits duplicate per-launch mcp_config.json
            nonce2 = 'b' * 32
            launch2 = self.root / f'pane-71-{nonce2}'
            with patch.object(agy_hooks.secrets, 'token_hex', return_value=nonce2), \
                    patch.object(delegate, 'new_window_after', return_value='%71'), \
                    patch.object(delegate, 'write_prompt', return_value=self.tmp / 'p1.txt'), \
                    patch.object(delegate, '_check_launch_model'):
                delegate.start({'id': '%1', 'agent': 'claude', 'title': 'src'},
                               {'agent': 'antigravity', 'message': 'check browser'},
                               str(work_dir), run=run_for('%71'))
            self.assertTrue((launch2 / '.agents' / 'hooks.json').is_file())
            self.assertFalse((launch2 / '.agents' / 'mcp_config.json').exists())

            # 3. delegate.launch_in omits duplicate per-launch mcp_config.json
            nonce3 = 'c' * 32
            launch3 = self.root / f'pane-72-{nonce3}'
            with patch.object(agy_hooks.secrets, 'token_hex', return_value=nonce3), \
                    patch.object(delegate, 'write_prompt', return_value=self.tmp / 'p2.txt'), \
                    patch.object(delegate, '_check_launch_model'):
                delegate.launch_in('%72', {'agent': 'antigravity', 'message': 'first task'}, run=run_for('%72'))
            self.assertTrue((launch3 / '.agents' / 'hooks.json').is_file())
            self.assertFalse((launch3 / '.agents' / 'mcp_config.json').exists())

            # 4. Vertex launch uses VERTEX_HOME (no global entry there), so it STILL writes per-launch mcp_config.json
            nonce4 = 'd' * 32
            launch4 = self.root / f'pane-73-{nonce4}'
            with patch.object(agy_hooks.secrets, 'token_hex', return_value=nonce4), \
                    patch.object(delegate, 'new_window_after', return_value='%73'), \
                    patch.object(delegate, 'write_prompt', return_value=self.tmp / 'p3.txt'), \
                    patch.object(delegate, '_launch_credential', return_value=provider.VERTEX), \
                    patch.object(delegate, '_check_launch_model'):
                delegate.start({'id': '%1', 'agent': 'claude', 'title': 'src'},
                               {'agent': 'antigravity', 'message': 'vertex browser'},
                               str(work_dir), run=run_for('%73'))
            self.assertEqual(
                json.loads((launch4 / '.agents' / 'mcp_config.json').read_text(encoding='utf-8')),
                agy_hooks.mcp_payload(config_path=cfg_path),
            )

            # 5. Explicit include_browser_mcp=True still writes per-launch mcp_config.json
            nonce5 = 'e' * 32
            launch5 = self.root / f'pane-74-{nonce5}'
            with patch.object(agy_hooks.secrets, 'token_hex', return_value=nonce5):
                created = agy_hooks.prepare_launch(
                    '%74', run=run_for('%74'), base=self.root,
                    include_browser_mcp=True, browser_config_path=cfg_path, home=fake_home,
                )
            self.assertEqual(created, launch5)
            self.assertTrue((launch5 / '.agents' / 'mcp_config.json').is_file())

            # 6. Mismatched global entry falls back to writing per-launch mcp_config.json
            mismatched = json.dumps({
                'mcpServers': {
                    agy_hooks.BROWSER_MCP_NAME: {**expected, 'args': ['-I', str(agy_hooks.BROWSER_MCP_SCRIPT), '--config', str(self.tmp / 'stale.json')]},
                }
            }) + '\n'
            gemini_mcp.write_text(mismatched, encoding='utf-8')
            nonce6 = 'f' * 32
            launch6 = self.root / f'pane-75-{nonce6}'
            with patch.object(agy_hooks.secrets, 'token_hex', return_value=nonce6), \
                    patch.object(delegate, 'write_prompt', return_value=self.tmp / 'p4.txt'), \
                    patch.object(delegate, '_check_launch_model'):
                delegate.launch_in('%75', {'agent': 'antigravity', 'message': 'fallback'}, run=run_for('%75'))
            self.assertEqual(
                json.loads((launch6 / '.agents' / 'mcp_config.json').read_text(encoding='utf-8')),
                agy_hooks.mcp_payload(config_path=cfg_path),
            )
            self.assertEqual(gemini_mcp.read_text(encoding='utf-8'), mismatched)


class AgyBrowserPermissionsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='tether-agy-perms-'))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.root = self.tmp / 'hooks'
        self.cache = self.tmp / 'cache'
        self.cache.mkdir(mode=0o700)
        self.enterContext(patch.object(paths, 'CACHE', self.cache))
        self.enterContext(patch.object(paths, 'agy_hooks', return_value=self.root))
        self.enterContext(patch.object(agy_hooks.procinfo, 'start_ticks', return_value='4242'))

    def _settings_path(self, home):
        return home / '.gemini' / 'antigravity-cli' / 'settings.json'

    def test_preallows_safe_tools_preserves_other_entries_backs_up_once_and_is_idempotent(self):
        home = self.tmp / 'home'
        settings = self._settings_path(home)
        settings.parent.mkdir(parents=True, mode=0o700)
        original_data = {
            'allowNonWorkspaceAccess': True,
            'model': 'Gemini 4 Neon (Medium)',
            'permissions': {
                'allow': [
                    'mcp(scrut/scrut_get_active_workspace)',
                    'command(git status)',
                    'mcp(tether_browser/browser_tabs)',
                ],
                'deny': ['command(rm -rf /)'],
            },
            'statusLine': {'type': 'command', 'command': '/usr/bin/python3 status.py', 'enabled': True},
            'trustedWorkspaces': ['/srv/proj', '/srv/café'],
        }
        original_raw = json.dumps(original_data, indent=2, ensure_ascii=False) + '\n'
        settings.write_text(original_raw, encoding='utf-8')
        os.chmod(settings, 0o640)
        existing_before_tether = settings.with_name('settings.json.before-tether')
        existing_before_tether.write_text('{"older": true}\n', encoding='utf-8')

        self.assertTrue(agy_hooks.ensure_browser_permissions(home=home))

        # Backup created with exact original bytes and mode; existing .before-tether untouched.
        backup = settings.with_name('settings.json.tether-bak')
        self.assertTrue(backup.is_file())
        self.assertEqual(backup.read_text(encoding='utf-8'), original_raw)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o640)
        self.assertEqual(existing_before_tether.read_text(encoding='utf-8'), '{"older": true}\n')

        # Updated settings preserves mode, all other keys, existing allow order, and deny.
        self.assertEqual(stat.S_IMODE(settings.stat().st_mode), 0o640)
        updated = json.loads(settings.read_text(encoding='utf-8'))
        self.assertEqual(updated['allowNonWorkspaceAccess'], True)
        self.assertEqual(updated['model'], 'Gemini 4 Neon (Medium)')
        self.assertEqual(updated['statusLine'], original_data['statusLine'])
        self.assertEqual(updated['trustedWorkspaces'], original_data['trustedWorkspaces'])
        self.assertEqual(updated['permissions']['deny'], ['command(rm -rf /)'])
        allow = updated['permissions']['allow']
        self.assertEqual(allow[:3], original_data['permissions']['allow'])
        # No duplicates of pre-existing browser_tabs rule.
        self.assertEqual(allow.count('mcp(tether_browser/browser_tabs)'), 1)
        self.assertEqual(len(agy_hooks.BROWSER_MCP_ALLOW_TOOLS), 15)
        for rule in agy_hooks.BROWSER_MCP_ALLOW_RULES:
            self.assertIn(rule, allow)
        # Code-execution, host-file-upload, and workspace-file-writing (filename) tools stay excluded.
        for excluded in (
            'browser_run_code_unsafe',
            'browser_evaluate',
            'browser_file_upload',
            'browser_drop',
            'browser_console_messages',
            'browser_network_requests',
            'browser_network_request',
            'browser_take_screenshot',
            'browser_snapshot',
            'browser_find',
        ):
            self.assertNotIn(f'mcp(tether_browser/{excluded})', allow)
        self.assertNotIn('mcp(tether_browser/*)', allow)
        self.assertNotIn('mcp(*)', allow)

        # Second call is strictly idempotent (no rewrite, same inode/mtime, backup unchanged).
        before_stat = settings.stat()
        self.assertFalse(agy_hooks.ensure_browser_permissions(home=home))
        after_stat = settings.stat()
        self.assertEqual((before_stat.st_ino, before_stat.st_mtime_ns), (after_stat.st_ino, after_stat.st_mtime_ns))

        # Even if a rule is later removed and re-added, the original backup is never overwritten.
        updated['permissions']['allow'].remove('mcp(tether_browser/browser_navigate)')
        settings.write_text(json.dumps(updated, indent=2) + '\n', encoding='utf-8')
        self.assertTrue(agy_hooks.ensure_browser_permissions(home=home))
        self.assertEqual(backup.read_text(encoding='utf-8'), original_raw)

    def test_respects_deny_ask_and_wildcard_rules(self):
        # 1. Per-tool deny and ask entries are never overridden.
        home1 = self.tmp / 'home-deny-ask'
        s1 = self._settings_path(home1)
        s1.parent.mkdir(parents=True)
        s1.write_text(json.dumps({
            'permissions': {
                'allow': [],
                'deny': ['mcp(tether_browser/browser_click)'],
                'ask': ['mcp(tether_browser/browser_close)'],
            },
        }), encoding='utf-8')
        self.assertTrue(agy_hooks.ensure_browser_permissions(home=home1))
        d1 = json.loads(s1.read_text(encoding='utf-8'))
        self.assertIn('mcp(tether_browser/browser_navigate)', d1['permissions']['allow'])
        self.assertNotIn('mcp(tether_browser/browser_click)', d1['permissions']['allow'])
        self.assertNotIn('mcp(tether_browser/browser_close)', d1['permissions']['allow'])
        self.assertFalse(agy_hooks.ensure_browser_permissions(home=home1))

        # 2. Wildcard deny, ask, or allow suppresses writing individual entries.
        for section in ('deny', 'ask', 'allow'):
            for rule in ('mcp(tether_browser/*)', 'mcp(*)'):
                home2 = self.tmp / f'home-wc-{section}-{len(rule)}'
                s2 = self._settings_path(home2)
                s2.parent.mkdir(parents=True)
                raw = json.dumps({'permissions': {section: [rule]}}) + '\n'
                s2.write_text(raw, encoding='utf-8')
                self.assertFalse(agy_hooks.ensure_browser_permissions(home=home2))
                self.assertEqual(s2.read_text(encoding='utf-8'), raw)
                self.assertFalse(s2.with_name('settings.json.tether-bak').exists())

    def test_missing_settings_creates_file_when_allowed_and_skips_when_create_dir_false(self):
        home = self.tmp / 'fresh-home'
        home.mkdir()
        self.assertFalse(agy_hooks.ensure_browser_permissions(home=home, create_dir=False))
        self.assertFalse((home / '.gemini').exists())

        self.assertTrue(agy_hooks.ensure_browser_permissions(home=home, create_dir=True))
        settings = self._settings_path(home)
        self.assertTrue(settings.is_file())
        self.assertEqual(stat.S_IMODE(settings.stat().st_mode), 0o600)
        self.assertFalse(settings.with_name('settings.json.tether-bak').exists())
        data = json.loads(settings.read_text(encoding='utf-8'))
        self.assertEqual(data['permissions']['allow'], list(agy_hooks.BROWSER_MCP_ALLOW_RULES))
        self.assertFalse(agy_hooks.ensure_browser_permissions(home=home))

    def test_refuses_symlinks_traversal_and_malformed_json_without_writing(self):
        real_home = self.tmp / 'real-home'
        real_settings = self._settings_path(real_home)
        real_settings.parent.mkdir(parents=True)
        real_raw = '{"model": "keep"}\n'
        real_settings.write_text(real_raw, encoding='utf-8')

        # 1. Symlinked home, .gemini, antigravity-cli, or settings.json
        sym_home = self.tmp / 'sym-home'
        sym_home.symlink_to(real_home)
        self.assertFalse(agy_hooks.ensure_browser_permissions(home=sym_home))

        sym_gemini = self.tmp / 'sym-gemini'
        sym_gemini.mkdir()
        (sym_gemini / '.gemini').symlink_to(real_home / '.gemini')
        self.assertFalse(agy_hooks.ensure_browser_permissions(home=sym_gemini))

        sym_cli = self.tmp / 'sym-cli'
        (sym_cli / '.gemini').mkdir(parents=True)
        (sym_cli / '.gemini' / 'antigravity-cli').symlink_to(real_settings.parent)
        self.assertFalse(agy_hooks.ensure_browser_permissions(home=sym_cli))

        sym_file = self.tmp / 'sym-file'
        self._settings_path(sym_file).parent.mkdir(parents=True)
        self._settings_path(sym_file).symlink_to(real_settings)
        self.assertFalse(agy_hooks.ensure_browser_permissions(home=sym_file))

        # 2. Traversal path
        self.assertFalse(agy_hooks.ensure_browser_permissions(home=Path(f'{real_home}/../real-home')))
        self.assertEqual(real_settings.read_text(encoding='utf-8'), real_raw)

        # 3. Malformed / ambiguous JSON or bad field shapes
        bad_payloads = [
            '{not json',
            '[]',
            '{"permissions": {"allow": []}, "permissions": {"allow": []}}',
            '{"permissions": {"allow": [NaN]}}',
            '{"Permissions": {"allow": []}}',
            '{"permissions": "bad"}',
            '{"permissions": {"Allow": []}}',
            '{"permissions": {"allow": "not-a-list"}}',
            '{"permissions": {"allow": [123]}}',
            '{"permissions": {"deny": {"k": "v"}}}',
        ]
        for idx, raw in enumerate(bad_payloads):
            bad_home = self.tmp / f'bad-{idx}'
            s = self._settings_path(bad_home)
            s.parent.mkdir(parents=True)
            s.write_text(raw, encoding='utf-8')
            self.assertFalse(agy_hooks.ensure_browser_permissions(home=bad_home), msg=raw)
            self.assertEqual(s.read_text(encoding='utf-8'), raw)
            self.assertFalse(s.with_name('settings.json.tether-bak').exists())

    def _agy_writes_during(self, settings, contents):
        """agy writes settings.json after Tether read it: each Tether temp file write is followed by one agy write."""
        contents, write = iter(contents), agy_hooks._write_all_fd

        def wrapped(fd, data):
            write(fd, data)
            if os.readlink(f'/proc/self/fd/{fd}').endswith('.tmp') and (new := next(contents, None)) is not None:
                settings.write_text(json.dumps(new), encoding='utf-8')
        return patch.object(agy_hooks, '_write_all_fd', side_effect=wrapped)

    def test_an_agy_write_during_the_update_is_kept(self):
        home = self.tmp / 'race'
        settings = self._settings_path(home)
        settings.parent.mkdir(parents=True)
        settings.write_text('{"model": "old"}', encoding='utf-8')
        with self._agy_writes_during(settings, [{'model': 'new', 'trustedWorkspaces': ['/srv/proj']}]):
            self.assertTrue(agy_hooks.ensure_browser_permissions(home=home))
        data = json.loads(settings.read_text(encoding='utf-8'))
        self.assertEqual((data['model'], data['trustedWorkspaces']), ('new', ['/srv/proj']))
        self.assertEqual(data['permissions']['allow'], list(agy_hooks.BROWSER_MCP_ALLOW_RULES))
        self.assertEqual(list(settings.parent.glob('.*.tmp')), [])

    def test_a_second_agy_write_wins_and_the_reason_is_logged(self):
        home = self.tmp / 'race-twice'
        settings = self._settings_path(home)
        settings.parent.mkdir(parents=True)
        settings.write_text('{"model": "old"}', encoding='utf-8')
        with self._agy_writes_during(settings, [{'model': 'second'}, {'model': 'third!'}]), \
             patch.object(agy_hooks, '_warn') as warn:
            self.assertFalse(agy_hooks.ensure_browser_permissions(home=home))
        self.assertEqual(json.loads(settings.read_text(encoding='utf-8')), {'model': 'third!'})
        self.assertEqual(list(settings.parent.glob('.*.tmp')), [])
        warn.assert_called_once_with('agy_hooks: browser permissions not added: settings.json changed during the update')

    def test_each_refusal_logs_one_line_with_its_reason(self):
        cases = {
            '{not json': 'not valid JSON',
            '[]': 'not a JSON object',
            '{"Permissions": {}}': 'another spelling',
            '{"permissions": "secret-value"}': 'is not an object',
            '{"permissions": {"allow": [123]}}': 'not a list of strings',
            '{"permissions": {"deny": ["mcp(*)"]}}': 'covers every tool',
        }
        for idx, (raw, reason) in enumerate(cases.items()):
            home = self.tmp / f'warn-{idx}'
            settings = self._settings_path(home)
            settings.parent.mkdir(parents=True)
            settings.write_text(raw, encoding='utf-8')
            with self.subTest(raw), patch.object(agy_hooks, '_warn') as warn:
                self.assertFalse(agy_hooks.ensure_browser_permissions(home=home))
                warn.assert_called_once()
                self.assertIn(reason, warn.call_args.args[0])
                self.assertNotIn('secret-value', warn.call_args.args[0])
        link = self.tmp / 'warn-link'
        self._settings_path(link).parent.mkdir(parents=True)
        self._settings_path(link).symlink_to(self.tmp / 'elsewhere')
        folder = self.tmp / 'warn-folder'
        folder.mkdir()
        (folder / '.gemini').symlink_to(self.tmp)
        for home, reason in ((link, 'ELOOP'), (folder, 'settings folder is a symlink')):
            with self.subTest(reason), patch.object(agy_hooks, '_warn') as warn:
                self.assertFalse(agy_hooks.ensure_browser_permissions(home=home))
                warn.assert_called_once()
                self.assertIn(reason, warn.call_args.args[0])

    def test_nothing_to_add_is_silent(self):
        home = self.tmp / 'quiet'
        with patch.object(agy_hooks, '_warn') as warn:
            home.mkdir()
            self.assertTrue(agy_hooks.ensure_browser_permissions(home=home))
            self.assertFalse(agy_hooks.ensure_browser_permissions(home=home))
        warn.assert_not_called()

    def test_server_startup_adds_the_rules_only_with_agy_and_the_shared_browser_and_never_fails(self):
        import server
        for binary, shared, calls in (('/usr/bin/agy', True, 1), (None, True, 0), ('/usr/bin/agy', False, 0)):
            with self.subTest(binary=binary, shared=shared), \
                 patch.object(server.antigravity_provider, 'agy_binary', return_value=binary), \
                 patch.object(agy_hooks, 'shared_browser_available', return_value=shared), \
                 patch.object(agy_hooks, 'ensure_browser_permissions') as ensure:
                server.add_agy_browser_permissions()
                self.assertEqual(ensure.call_count, calls)
        with patch.object(server.antigravity_provider, 'agy_binary', side_effect=RuntimeError('private detail')), \
             patch.object(agy_hooks, '_warn') as warn:
            server.add_agy_browser_permissions()
        warn.assert_called_once_with('agy_hooks browser permissions setup skipped: RuntimeError')

    def test_prepare_launch_updates_settings_for_per_launch_and_b1446_global_but_not_when_browser_off(self):
        cfg_path = self.tmp / 'agent-browser.json'
        expected = agy_hooks.mcp_payload(cfg_path)['mcpServers'][agy_hooks.BROWSER_MCP_NAME]

        def run_for(pane):
            def _run(argv, **kwargs):
                if 'display-message' in argv:
                    return _ok(f'{pane}\t1000\n')
                return _ok()
            return _run

        proxy_on = SimpleNamespace(stopped=False, owner=True, config_path=cfg_path, availability=lambda: (True, None))
        proxy_off = SimpleNamespace(stopped=False, owner=True, config_path=cfg_path, availability=lambda: (False, 'off'))

        # 1. Per-launch mcp_config.json path pre-allows tether_browser tools.
        home1 = self.tmp / 'launch-per'
        home1.mkdir()
        with patch.object(browser_cdp, 'PROXY', proxy_on):
            launch1 = agy_hooks.prepare_launch('%91', run=run_for('%91'), base=self.root, home=home1)
        self.assertIsNotNone(launch1)
        self.assertTrue((launch1 / '.agents' / 'mcp_config.json').is_file())
        data1 = json.loads(self._settings_path(home1).read_text(encoding='utf-8'))
        self.assertIn('mcp(tether_browser/browser_navigate)', data1['permissions']['allow'])

        # 2. B1446 matching global mcp_config.json skips duplicate mcp_config.json AND still pre-allows tools.
        home2 = self.tmp / 'launch-global'
        mcp2 = home2 / '.gemini' / 'config' / 'mcp_config.json'
        mcp2.parent.mkdir(parents=True)
        mcp2.write_text(json.dumps({'mcpServers': {agy_hooks.BROWSER_MCP_NAME: expected}}) + '\n', encoding='utf-8')
        with patch.object(browser_cdp, 'PROXY', proxy_on):
            launch2 = agy_hooks.prepare_launch('%92', run=run_for('%92'), base=self.root, home=home2)
        self.assertIsNotNone(launch2)
        self.assertFalse((launch2 / '.agents' / 'mcp_config.json').exists())
        data2 = json.loads(self._settings_path(home2).read_text(encoding='utf-8'))
        self.assertIn('mcp(tether_browser/browser_navigate)', data2['permissions']['allow'])

        # 3. Shared browser disabled does NOT touch settings.json.
        home3 = self.tmp / 'launch-off'
        home3.mkdir()
        with patch.object(browser_cdp, 'PROXY', proxy_off):
            launch3 = agy_hooks.prepare_launch('%93', run=run_for('%93'), base=self.root, home=home3)
        self.assertIsNotNone(launch3)
        self.assertFalse(self._settings_path(home3).exists())

    def test_browser_api_enable_updates_agy_settings_when_installed(self):
        import io
        import browser_api
        home = self.tmp / 'api-home'
        home.mkdir()
        payload = json.dumps({'enabled': True}).encode('utf-8')
        responses = []
        handler = SimpleNamespace(
            path=browser_api.PREFIX + 'agents',
            headers={'Content-Length': str(len(payload))},
            rfile=io.BytesIO(payload),
            respond=lambda code, body: responses.append((code, body)),
        )
        fake_proxy = SimpleNamespace(
            url='ws://127.0.0.1:29999/cdp/tok',
            set_enabled=lambda enabled: {'enabled': bool(enabled), 'available': True},
            state=lambda: {'enabled': True, 'available': True},
        )
        fake_setup = SimpleNamespace(status=lambda: {'claude': 'ok', 'codex': 'none'}, stale_panes=lambda _u: [])
        with patch.object(paths, 'HOME', home), \
                patch.object(provider, 'agy_binary', return_value='/usr/bin/agy'):
            browser_api.post(handler, the_browser=SimpleNamespace(), the_proxy=fake_proxy, the_setup=fake_setup)
        self.assertEqual(responses[0][0], 200)
        data = json.loads(self._settings_path(home).read_text(encoding='utf-8'))
        self.assertIn('mcp(tether_browser/browser_navigate)', data['permissions']['allow'])


if __name__ == '__main__':
    unittest.main()

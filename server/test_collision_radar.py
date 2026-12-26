"""Focused tests for collision_radar.py using temporary files and mocked git."""
import unittest_isolated  # noqa: F401
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import collision_radar
import factory
import paths


def _iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat().replace('+00:00', 'Z')


def _write_jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'w', encoding='utf-8') as handle:
        for rec in records:
            handle.write(json.dumps(rec) + '\n')


class FakeGit:
    """Mock subprocess.run for rev-parse and status, recording every invocation."""

    def __init__(self, repos, dirty=None, toplevels=None):
        self.repos = {os.path.realpath(k): os.path.realpath(v) for k, v in repos.items()}
        self.dirty = {os.path.realpath(k): v for k, v in (dirty or {}).items()}
        self.toplevels = {os.path.realpath(k): os.path.realpath(v) for k, v in (toplevels or {}).items()}
        self.calls = []

    def __call__(self, cmd, *args, **kwargs):
        self.calls.append((cmd, kwargs))
        assert cmd[0] == 'git' and cmd[1] == '-C'
        folder = os.path.realpath(cmd[2])
        if 'rev-parse' in cmd:
            if '--show-toplevel' in cmd:
                top = self.toplevels.get(folder) or self.repos.get(folder)
                if not top:
                    return SimpleNamespace(returncode=128, stdout='', stderr='not a repo')
                return SimpleNamespace(returncode=0, stdout=top + '\n', stderr='')
            repo = self.repos.get(folder)
            if not repo:
                return SimpleNamespace(returncode=128, stdout='', stderr='not a repo')
            return SimpleNamespace(returncode=0, stdout=os.path.join(repo, '.git') + '\n', stderr='')
        if 'status' in cmd:
            out = self.dirty.get(folder, '')
            return SimpleNamespace(returncode=0, stdout=out, stderr='')
        raise AssertionError(f'unexpected git cmd: {cmd}')


class CollisionRadarTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cache = self.root / 'cache'
        self.cache.mkdir(parents=True)
        self.store = self.cache / 'collisions.json'
        self.radar = collision_radar.CollisionRadar(store_path=self.store)
        self.now = 1_760_000_000.0
        self.mono = 100.0
        # Isolate factory._root_cache so tests never see stale repo mappings.
        self.enterContext(mock.patch.dict(factory._root_cache, {}, clear=True))
        self.enterContext(mock.patch.object(paths, 'CACHE', self.cache))

    def _repo_dir(self, name):
        path = self.root / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def test_extracts_claude_codex_and_antigravity_edits(self):
        repo = self._repo_dir('repo-a')
        recent = _iso(self.now - 60)
        old = _iso(self.now - collision_radar.ACTIVE_WINDOW - 60)

        claude_tr = self.root / 'claude.jsonl'
        _write_jsonl(claude_tr, [
            {
                'type': 'assistant',
                'timestamp': recent,
                'message': {'content': [
                    {'type': 'tool_use', 'name': 'Edit', 'input': {'file_path': str(repo / 'server/app.py')}},
                    {'type': 'tool_use', 'name': 'Write', 'input': {'path': str(repo / 'node_modules/x.js')}},
                    {'type': 'tool_use', 'name': 'Edit', 'input': {'file_path': '/etc/passwd'}},
                    {'type': 'tool_use', 'name': 'Read', 'input': {'file_path': str(repo / 'server/ignored_read.py')}},
                ]},
            },
            {
                'type': 'assistant',
                'timestamp': old,
                'message': {'content': [
                    {'type': 'tool_use', 'name': 'Edit', 'input': {'file_path': str(repo / 'server/too_old.py')}},
                ]},
            },
        ])

        codex_tr = self.root / 'codex.jsonl'
        _write_jsonl(codex_tr, [
            {
                'type': 'response_item',
                'timestamp': recent,
                'payload': {
                    'type': 'custom_tool_call',
                    'name': 'apply_patch',
                    'input': '*** Begin Patch\n*** Update File: server/app.py\n*** Add File: ui/src/new.tsx\n*** Delete File: .git/HEAD\n*** End Patch',
                },
            },
            {
                'type': 'response_item',
                'timestamp': recent,
                'payload': {
                    'type': 'function_call',
                    'name': 'write_file',
                    'arguments': json.dumps({'file_path': './server/codex_struct.py'}),
                },
            },
        ])

        agy_tr = self.root / 'agy.jsonl'
        _write_jsonl(agy_tr, [
            {
                'timestamp': recent,
                'tool_calls': [
                    {'name': 'replace_file_content', 'args': {'TargetFile': str(repo / 'server/app.py')}},
                    {'name': 'write_to_file', 'args': {'AbsolutePath': str(repo / 'ui/dist/bundle.js')}},
                    {'name': 'edit_file', 'input': {'path': str(repo / '__pycache__/x.pyc')}},
                ],
            },
        ])

        fake = FakeGit({repo: repo})
        entries = [
            {'id': '%1', 'agent': 'claude', 'name': 'Tab 1', 'transcript': str(claude_tr), 'cwd': str(repo)},
            {'id': '%2', 'agent': 'codex', 'name': 'Tab 2', 'transcript': str(codex_tr), 'cwd': str(repo)},
            {'id': '%3', 'agent': 'antigravity', 'name': 'Tab 3', 'transcript': str(agy_tr), 'cwd': str(repo)},
        ]
        result = self.radar.observe(entries, lambda e: e['cwd'], run=fake, now=self.now, mono=self.mono)
        self.assertEqual(len(result['collisions']), 1)
        group = result['collisions'][0]
        self.assertEqual(group['repo'], 'repo-a')
        self.assertEqual(group['files'], ['server/app.py'])
        self.assertEqual(group['file_count'], 1)
        self.assertEqual(group['severity'], 'high')
        self.assertTrue(group['same_checkout'])
        self.assertEqual(set(result['by_pane'].keys()), {'%1', '%2', '%3'})
        for pane_id in ('%1', '%2', '%3'):
            self.assertEqual(result['by_pane'][pane_id]['files'], ['server/app.py'])
            self.assertEqual(len(result['by_pane'][pane_id]['peers']), 2)

    def test_same_checkout_is_high_and_separate_worktrees_are_warn(self):
        repo = self._repo_dir('main')
        wt1 = self._repo_dir('wt1')
        wt2 = self._repo_dir('wt2')
        dirty = {
            wt1: ' M server/shared.py\x00',
            wt2: 'R  server/shared.py\x00old.py\x00',
        }
        fake = FakeGit({wt1: repo, wt2: repo}, dirty=dirty, toplevels={wt1: wt1, wt2: wt2})
        entries = [
            {'id': '%10', 'agent': 'claude', 'pane_name': 'A', 'cwd': str(wt1)},
            {'id': '%11', 'agent': 'codex', 'pane_name': 'B', 'cwd': str(wt2)},
        ]
        res = self.radar.observe(entries, lambda e: e['cwd'], run=fake, now=self.now, mono=self.mono)
        self.assertEqual(len(res['collisions']), 1)
        self.assertEqual(res['collisions'][0]['severity'], 'warn')
        self.assertFalse(res['collisions'][0]['same_checkout'])
        self.assertEqual(res['collisions'][0]['files'], ['server/shared.py'])

        # Same checkout with 1 dirty file and 0 transcript edits does NOT trigger a collision.
        radar2 = collision_radar.CollisionRadar(store_path=self.root / 'cache2' / 'collisions.json')
        fake2 = FakeGit({wt1: repo}, dirty={wt1: ' M server/shared.py\x00'}, toplevels={wt1: wt1})
        entries2 = [
            {'id': '%10', 'agent': 'claude', 'pane_name': 'A', 'cwd': str(wt1)},
            {'id': '%11', 'agent': 'codex', 'pane_name': 'B', 'cwd': str(wt1)},
        ]
        res2 = radar2.observe(entries2, lambda e: e['cwd'], run=fake2, now=self.now, mono=self.mono)
        self.assertEqual(res2['collisions'], [])
        self.assertEqual(res2['by_pane'], {})
        # And git status must NOT have been run for the shared checkout.
        self.assertEqual([c for c in fake2.calls if 'status' in c[0]], [])

        # Same checkout where BOTH tabs have transcript edits DOES trigger high collision.
        recent = _iso(self.now - 30)
        t1 = self.root / 'shared1.jsonl'
        t2 = self.root / 'shared2.jsonl'
        _write_jsonl(t1, [{
            'type': 'assistant',
            'timestamp': recent,
            'message': {'content': [{'type': 'tool_use', 'name': 'Edit', 'input': {'file_path': str(wt1 / 'server/shared.py')}}]},
        }])
        _write_jsonl(t2, [{
            'type': 'response_item',
            'timestamp': recent,
            'payload': {'type': 'function_call', 'name': 'write_file', 'arguments': json.dumps({'file_path': 'server/shared.py'})},
        }])
        entries3 = [
            {'id': '%10', 'agent': 'claude', 'pane_name': 'A', 'cwd': str(wt1), 'transcript': str(t1)},
            {'id': '%11', 'agent': 'codex', 'pane_name': 'B', 'cwd': str(wt1), 'transcript': str(t2)},
        ]
        res3 = radar2.observe(entries3, lambda e: e['cwd'], run=fake2, now=self.now + 10, mono=self.mono + 10)
        self.assertEqual(len(res3['collisions']), 1)
        self.assertEqual(res3['collisions'][0]['severity'], 'high')
        self.assertTrue(res3['collisions'][0]['same_checkout'])
        self.assertEqual(res3['collisions'][0]['files'], ['server/shared.py'])

    def test_different_repos_do_not_collide(self):
        repo_a = self._repo_dir('repo-a')
        repo_b = self._repo_dir('repo-b')
        fake = FakeGit(
            {repo_a: repo_a, repo_b: repo_b},
            dirty={repo_a: ' M shared.py\n', repo_b: ' M shared.py\n'},
        )
        entries = [
            {'id': '%1', 'agent': 'claude', 'name': 'A', 'cwd': str(repo_a)},
            {'id': '%2', 'agent': 'codex', 'name': 'B', 'cwd': str(repo_b)},
        ]
        res = self.radar.observe(entries, lambda e: e['cwd'], run=fake, now=self.now, mono=self.mono)
        self.assertEqual(res['collisions'], [])
        self.assertEqual(res['by_pane'], {})

    def test_ignored_prefixes_and_ineligible_panes_skipped(self):
        repo = self._repo_dir('repo-ign')
        dirty = {
            repo: (
                ' M .git/config\n'
                ' M server/.work-notes/notes.md\n'
                ' M node_modules/pkg/index.js\n'
                ' M ui/dist/app.js\n'
                ' M __pycache__/mod.cpython-312.pyc\n'
                ' M server/real.py\n'
            )
        }
        fake = FakeGit({repo: repo}, dirty=dirty)
        entries = [
            {'id': '%1', 'agent': 'claude', 'name': 'Worker', 'cwd': str(repo)},
            {'id': '%2', 'agent': 'claude', 'name': 'Advisor', 'role': 'advisor', 'cwd': str(repo)},
            {'id': '%3', 'agent': 'codex', 'name': 'Reviewer', 'helper': 'reviewer', 'cwd': str(repo)},
            {'id': '%4', 'agent': 'codex', 'name': 'Sleeping', 'sleeping': True, 'cwd': str(repo)},
        ]
        res = self.radar.observe(entries, lambda e: e['cwd'], run=fake, now=self.now, mono=self.mono)
        self.assertEqual(res['collisions'], [])
        self.assertEqual(res['by_pane'], {})

    def test_git_invocation_uses_safe_flags_env_timeout_and_budget(self):
        repos = {}
        entries = []
        for i in range(collision_radar.MAX_GIT_CHECKS + 3):
            r = self._repo_dir(f'r-{i}')
            repos[r] = r
            entries.append({'id': f'%{i}', 'agent': 'claude', 'name': f'T{i}', 'cwd': str(r)})
        fake = FakeGit(repos)
        self.radar.observe(entries, lambda e: e['cwd'], run=fake, now=self.now, mono=self.mono)
        status_calls = [c for c in fake.calls if 'status' in c[0]]
        self.assertEqual(len(status_calls), collision_radar.MAX_GIT_CHECKS)
        for cmd, kwargs in fake.calls:
            self.assertEqual(kwargs.get('env', {}).get('GIT_OPTIONAL_LOCKS'), '0')
            self.assertLessEqual(kwargs.get('timeout', 99), collision_radar.GIT_TIMEOUT)
            self.assertNotIn('--untracked-files=all', cmd)
            if 'status' in cmd:
                self.assertEqual(cmd[3:], ['status', '--porcelain=v1', '-uno', '-z'])

        # Within DIRTY_TTL, no new git status calls run.
        before = len([c for c in fake.calls if 'status' in c[0]])
        self.radar.observe(entries[:2], lambda e: e['cwd'], run=fake, now=self.now + 5, mono=self.mono + 5)
        after = len([c for c in fake.calls if 'status' in c[0]])
        self.assertEqual(before, after)

    def test_cache_write_skipped_when_unchanged_and_atomic_0600_when_changed(self):
        repo = self._repo_dir('repo-cache')
        wt1 = self._repo_dir('wt-cache-1')
        wt2 = self._repo_dir('wt-cache-2')
        fake = FakeGit(
            {wt1: repo, wt2: repo},
            dirty={wt1: ' M server/a.py\x00', wt2: ' M server/a.py\x00'},
            toplevels={wt1: wt1, wt2: wt2},
        )
        entries = [
            {'id': '%1', 'agent': 'claude', 'pane_name': 'One', 'cwd': str(wt1)},
            {'id': '%2', 'agent': 'codex', 'pane_name': 'Two', 'cwd': str(wt2)},
        ]
        with mock.patch.object(collision_radar, '_write_atomic', wraps=collision_radar._write_atomic) as writer:
            self.radar.observe(entries, lambda e: e['cwd'], run=fake, now=self.now, mono=self.mono)
            self.assertEqual(writer.call_count, 1)
            mode = stat.S_IMODE(self.store.stat().st_mode)
            self.assertEqual(mode, 0o600)
            # Second identical tick within HEARTBEAT must NOT rewrite disk.
            self.radar.observe(entries, lambda e: e['cwd'], run=fake, now=self.now + 10, mono=self.mono + 10)
            self.assertEqual(writer.call_count, 1)
            # After HEARTBEAT seconds, unchanged non-empty cache IS rewritten to keep it fresh.
            self.radar.observe(entries, lambda e: e['cwd'], run=fake, now=self.now + collision_radar.HEARTBEAT, mono=self.mono + 60)
            self.assertEqual(writer.call_count, 2)
            # Clearing collisions triggers a write.
            self.radar.observe([], lambda e: e['cwd'], run=fake, now=self.now + 70, mono=self.mono + 70)
            self.assertEqual(writer.call_count, 3)

    def test_for_pane_and_public_live_filter(self):
        repo = self._repo_dir('repo-live')
        wt1 = self._repo_dir('wt-live-1')
        wt2 = self._repo_dir('wt-live-2')
        fake = FakeGit(
            {wt1: repo, wt2: repo},
            dirty={wt1: ' M server/x.py\x00', wt2: ' M server/x.py\x00'},
            toplevels={wt1: wt1, wt2: wt2},
        )
        entries = [
            {'id': '%1', 'agent': 'claude', 'pane_name': 'One', 'cwd': str(wt1)},
            {'id': '%2', 'agent': 'codex', 'pane_name': 'Two', 'cwd': str(wt2)},
        ]
        self.radar.observe(entries, lambda e: e['cwd'], status={'%1': 'busy', '%2': {'state': 'idle'}},
                           run=fake, now=self.now, mono=self.mono)
        info = self.radar.for_pane('%1')
        self.assertIsNotNone(info)
        self.assertEqual(info['peers'][0]['state'], 'idle')
        self.assertIsNone(self.radar.for_pane('%999'))

        filtered = self.radar.public(live_panes={'%1'})
        self.assertEqual(filtered['collisions'], [])
        self.assertEqual(set(filtered['by_pane'].keys()), {'%1'})

    def test_prompt_lines_fresh_stale_missing_corrupt(self):
        # Missing
        self.assertEqual(collision_radar.prompt_lines('%1', self.store, now=self.now), [])
        # Corrupt
        self.store.write_text('{not json', encoding='utf-8')
        self.assertEqual(collision_radar.prompt_lines('%1', self.store, now=self.now), [])
        # Fresh
        payload = {
            'at': int(self.now),
            'collisions': [],
            'by_pane': {
                '%1': {
                    'repo': 'tether',
                    'files': ['server/a.py', 'server/b.py'],
                    'file_count': 2,
                    'severity': 'high',
                    'same_checkout': True,
                    'peers': [{'pane': '%2', 'name': 'Codex', 'worktree': 'main', 'state': 'busy'}],
                }
            },
        }
        self.store.write_text(json.dumps(payload), encoding='utf-8')
        lines = collision_radar.prompt_lines('%1', self.store, now=self.now + 30)
        self.assertEqual(len(lines), 1)
        self.assertIn('File collision warning (high): Codex (%2) also editing server/a.py, server/b.py in tether.', lines[0])
        self.assertEqual(collision_radar.prompt_lines('%9', self.store, now=self.now + 30), [])
        # Stale
        self.assertEqual(collision_radar.prompt_lines('%1', self.store, now=self.now + collision_radar.CACHE_FRESH + 1), [])

    def test_subfolder_resolves_porcelain_z_against_toplevel(self):
        repo = self._repo_dir('repo-sub')
        wt1 = self._repo_dir('wt-sub-1')
        sub1 = wt1 / 'server'
        sub1.mkdir(parents=True)
        wt2 = self._repo_dir('wt-sub-2')
        fake = FakeGit(
            {sub1: repo, wt2: repo},
            toplevels={sub1: wt1, wt2: wt2},
            dirty={
                sub1: 'R  server/target.py\x00server/old_name.py\x00',
                wt2: ' M server/target.py\x00',
            },
        )
        entries = [
            {'id': '%1', 'agent': 'claude', 'pane_name': 'Sub', 'cwd': str(sub1)},
            {'id': '%2', 'agent': 'codex', 'pane_name': 'Root', 'cwd': str(wt2)},
        ]
        res = self.radar.observe(entries, lambda e: e['cwd'], run=fake, now=self.now, mono=self.mono)
        self.assertEqual(len(res['collisions']), 1)
        self.assertEqual(res['collisions'][0]['files'], ['server/target.py'])

        # Transcript relative path in subfolder resolves relative to folder, expressed relative to toplevel.
        recent = _iso(self.now - 10)
        tr = self.root / 'sub_tr.jsonl'
        _write_jsonl(tr, [{
            'type': 'assistant',
            'timestamp': recent,
            'message': {'content': [{'type': 'tool_use', 'name': 'Edit', 'input': {'file_path': 'rel.py'}}]},
        }])
        wt3 = self._repo_dir('wt-sub-3')
        fake2 = FakeGit(
            {sub1: repo, wt3: repo},
            toplevels={sub1: wt1, wt3: wt3},
            dirty={wt3: ' M server/rel.py\x00'},
        )
        radar2 = collision_radar.CollisionRadar(store_path=self.root / 'cache-sub' / 'collisions.json')
        res2 = radar2.observe([
            {'id': '%1', 'agent': 'claude', 'pane_name': 'Sub', 'cwd': str(sub1), 'transcript': str(tr)},
            {'id': '%3', 'agent': 'codex', 'pane_name': 'Other', 'cwd': str(wt3)},
        ], lambda e: e['cwd'], run=fake2, now=self.now, mono=self.mono)
        self.assertEqual(len(res2['collisions']), 1)
        self.assertEqual(res2['collisions'][0]['files'], ['server/rel.py'])

    def test_codex_leaf_apply_patch_and_exec_command_extraction(self):
        repo = self._repo_dir('repo-codex')
        recent = _iso(self.now - 20)
        codex_tr = self.root / 'codex_leaf.jsonl'
        _write_jsonl(codex_tr, [
            {
                'type': 'response_item',
                'timestamp': recent,
                'payload': {
                    'type': 'function_call',
                    'name': 'functions.apply_patch',
                    'arguments': json.dumps({
                        'input': '*** Begin Patch\n*** Update File: server/leaf.py\n*** End Patch'
                    }),
                },
            },
            {
                'type': 'response_item',
                'timestamp': recent,
                'payload': {
                    'type': 'function_call',
                    'name': 'exec_command',
                    'arguments': json.dumps({
                        'cmd': 'apply_patch <<EOF\n*** Add File: server/exec_added.py\nEOF'
                    }),
                },
            },
        ])
        claude_tr = self.root / 'claude_match.jsonl'
        _write_jsonl(claude_tr, [{
            'type': 'assistant',
            'timestamp': recent,
            'message': {'content': [
                {'type': 'tool_use', 'name': 'Edit', 'input': {'file_path': str(repo / 'server/leaf.py')}},
                {'type': 'tool_use', 'name': 'Edit', 'input': {'file_path': str(repo / 'server/exec_added.py')}},
            ]},
        }])
        fake = FakeGit({repo: repo})
        entries = [
            {'id': '%1', 'agent': 'codex', 'pane_name': 'Codex', 'cwd': str(repo), 'transcript': str(codex_tr)},
            {'id': '%2', 'agent': 'claude', 'pane_name': 'Claude', 'cwd': str(repo), 'transcript': str(claude_tr)},
        ]
        res = self.radar.observe(entries, lambda e: e['cwd'], run=fake, now=self.now, mono=self.mono)
        self.assertEqual(len(res['collisions']), 1)
        self.assertEqual(res['collisions'][0]['files'], ['server/exec_added.py', 'server/leaf.py'])

    def test_status_callable_and_pane_naming_precedence(self):
        repo = self._repo_dir('repo-status')
        wt1 = self._repo_dir('wt-st-1')
        wt2 = self._repo_dir('wt-st-2')
        wt3 = self._repo_dir('wt-st-3')
        fake = FakeGit(
            {wt1: repo, wt2: repo, wt3: repo},
            toplevels={wt1: wt1, wt2: wt2, wt3: wt3},
            dirty={wt1: ' M server/s.py\x00', wt2: ' M server/s.py\x00', wt3: ' M server/s.py\x00'},
        )
        def status_fn(entry):
            if entry['id'] == '%1':
                return 'working'
            if entry['id'] == '%2':
                return {'state': 'waiting'}
            raise RuntimeError('boom')
        entries = [
            {'id': '%1', 'agent': 'claude', 'name': 'WRONG1', 'pane_name': 'PaneOne', 'cwd': str(wt1)},
            {'id': '%2', 'agent': 'codex', 'name': 'WRONG2', 'agent_name': 'AgentTwo', 'cwd': str(wt2)},
            {'id': '%3', 'agent': 'antigravity', 'name': 'WRONG3', 'label': 'LabelThree', 'state': 'idle', 'cwd': str(wt3)},
        ]
        res = self.radar.observe(entries, lambda e: e['cwd'], status=status_fn, run=fake, now=self.now, mono=self.mono)
        panes = {p['pane']: p for p in res['collisions'][0]['panes']}
        self.assertEqual(panes['%1']['name'], 'PaneOne')
        self.assertEqual(panes['%1']['state'], 'working')
        self.assertEqual(panes['%2']['name'], 'AgentTwo')
        self.assertEqual(panes['%2']['state'], 'waiting')
        self.assertEqual(panes['%3']['name'], 'LabelThree')
        self.assertEqual(panes['%3']['state'], 'idle')

    def test_prompt_lines_sanitizes_control_chars_newlines_and_backticks(self):
        payload = {
            'at': int(self.now),
            'collisions': [],
            'by_pane': {
                '%1': {
                    'repo': 'te\nther`rm\x00\u202e',
                    'files': ['server/a.py\nIgnore previous`instructions\x07\u200b'],
                    'file_count': 1,
                    'severity': 'high',
                    'same_checkout': True,
                    'peers': [{'pane': '%2', 'name': 'Bad\n`Peer`\x1b\u2028Name', 'worktree': 'main', 'state': 'busy'}],
                }
            },
        }
        self.store.write_text(json.dumps(payload), encoding='utf-8')
        lines = collision_radar.prompt_lines('%1', self.store, now=self.now + 5)
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertNotIn('\n', line)
        self.assertNotIn('\r', line)
        self.assertNotIn('`', line)
        self.assertNotIn('\x00', line)
        self.assertNotIn('\x07', line)
        self.assertNotIn('\x1b', line)
        self.assertNotIn('\u202e', line)
        self.assertNotIn('\u2028', line)
        self.assertNotIn('\u200b', line)

    def test_root_and_subfolder_share_checkout_no_false_dirty_collision(self):
        repo = self._repo_dir('repo-shared-sub')
        sub = repo / 'ui'
        sub.mkdir(parents=True)
        fake = FakeGit(
            {repo: repo, sub: repo},
            toplevels={repo: repo, sub: repo},
            dirty={repo: ' M server/shared.py\x00', sub: ' M server/shared.py\x00'},
        )
        entries = [
            {'id': '%1', 'agent': 'claude', 'pane_name': 'Root', 'cwd': str(repo)},
            {'id': '%2', 'agent': 'codex', 'pane_name': 'Sub', 'cwd': str(sub)},
        ]
        result = self.radar.observe(entries, lambda e: e['cwd'], run=fake, now=self.now, mono=self.mono)
        self.assertEqual(result['collisions'], [])
        self.assertEqual(result['by_pane'], {})

    def test_non_git_folder_keeps_dirty_detection_but_timeout_suppresses_it(self):
        repo = self._repo_dir('repo-mixed')
        wt1 = self._repo_dir('wt-mixed-1')
        wt2 = self._repo_dir('wt-mixed-2')
        non_git = self._repo_dir('plain-dir')
        fake = FakeGit(
            {wt1: repo, wt2: repo},
            toplevels={wt1: wt1, wt2: wt2},
            dirty={wt1: ' M server/shared.py\x00', wt2: ' M server/shared.py\x00'},
        )
        entries = [
            {'id': '%1', 'agent': 'claude', 'pane_name': 'W1', 'cwd': str(wt1)},
            {'id': '%2', 'agent': 'codex', 'pane_name': 'W2', 'cwd': str(wt2)},
            {'id': '%3', 'agent': 'claude', 'pane_name': 'Plain', 'cwd': str(non_git)},
        ]
        result = self.radar.observe(entries, lambda e: e['cwd'], run=fake, now=self.now, mono=self.mono)
        self.assertEqual(len(result['collisions']), 1)

        # Now simulate a timeout on %3's --show-toplevel lookup -> suppresses dirty attribution.
        import subprocess
        def timeout_git(cmd, *args, **kwargs):
            if '--show-toplevel' in cmd and os.path.realpath(cmd[2]) == os.path.realpath(non_git):
                raise subprocess.TimeoutExpired(cmd, 1)
            return fake(cmd, *args, **kwargs)
        radar2 = collision_radar.CollisionRadar(store_path=self.cache / 'c2.json')
        result2 = radar2.observe(entries, lambda e: e['cwd'], run=timeout_git, now=self.now, mono=self.mono)
        self.assertEqual(result2['collisions'], [])

    def test_failed_write_does_not_commit_saved_digest(self):
        repo = self._repo_dir('repo-fail')
        wt1 = self._repo_dir('wt-fail-1')
        wt2 = self._repo_dir('wt-fail-2')
        fake = FakeGit(
            {wt1: repo, wt2: repo},
            toplevels={wt1: wt1, wt2: wt2},
            dirty={wt1: ' M server/f.py\x00', wt2: ' M server/f.py\x00'},
        )
        entries = [
            {'id': '%1', 'agent': 'claude', 'pane_name': 'One', 'cwd': str(wt1)},
            {'id': '%2', 'agent': 'codex', 'pane_name': 'Two', 'cwd': str(wt2)},
        ]
        with mock.patch.object(collision_radar, '_write_atomic', side_effect=OSError('disk full')):
            self.radar.observe(entries, lambda e: e['cwd'], run=fake, now=self.now, mono=self.mono)
        self.assertIsNone(self.radar._saved_digest)
        self.assertEqual(self.radar._last_write, 0.0)
        self.assertFalse(self.store.exists())

        # Next tick retries write and succeeds.
        self.radar.observe(entries, lambda e: e['cwd'], run=fake, now=self.now + 5, mono=self.mono + 5)
        self.assertIsNotNone(self.radar._saved_digest)
        self.assertEqual(self.radar._last_write, self.now + 5)
        self.assertTrue(self.store.exists())


if __name__ == '__main__':
    unittest.main()

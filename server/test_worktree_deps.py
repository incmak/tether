"""Offline dependency installs use only disposable repos and fake tools."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import worktree_deps


TOOL = """
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

manager = Path(sys.argv[0]).name
with open(os.environ['TEST_CALLS'], 'a') as calls:
    print(json.dumps([manager, sys.argv[1:], os.getcwd(), os.environ.get('UV_LINK_MODE'),
                      os.environ.get('pnpm_config_package_import_method'), sys.stdin.read()]), file=calls)
if sys.argv[1] in ('store', 'cache'):
    print(os.environ['TEST_STORE'])
    print('A warning after the store path', file=sys.stderr)
    sys.exit(0)
mode = os.environ.get(f'TEST_{manager}')
if mode == 'timeout':
    child = subprocess.Popen([sys.executable, '-c', 'import signal; signal.pause()'])
    print(f'child {child.pid} in group {os.getpgid(child.pid)}', flush=True)
    signal.pause()
if mode == 'cold':
    print('ERR_PNPM_NO_OFFLINE_TARBALL' if manager == 'pnpm' else
          'error: The requested package was not found in the cache, and networking is disabled')
    sys.exit(1)
for number in range(25):
    print(f'line {number}')
sys.exit(1 if mode == 'failed' else 0)
"""


class WorktreeDepsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = self.root / 'repo'
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.store = self.root / 'store'
        self.store.mkdir()
        self.calls = self.root / 'calls'
        self.git = shutil.which('git')
        (self.bin / 'git').symlink_to(self.git)
        env = dict(os.environ, PATH=str(self.bin), TEST_STORE=str(self.store / 'missing' / 'child'),
                   TEST_CALLS=str(self.calls), TETHER_WORKTREE_DEPS='1',
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
        for key in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'UV_LINK_MODE'):
            env.pop(key, None)
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.run_git('init', str(self.repo), folder=self.root)
        for manager in ('pnpm', 'uv'):
            tool = self.bin / manager
            tool.write_text(f'#!{sys.executable}\n{TOOL}')
            tool.chmod(0o755)

    def run_git(self, *args, folder=None):
        subprocess.run([self.git, *args], cwd=folder or self.repo, check=True,
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=10)

    def lockfiles(self, *names, track=True):
        for name in names:
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('')
        if track:
            self.run_git('add', '--', *names)

    def history(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def test_tracked_lockfiles_and_workspace_coverage(self):
        self.lockfiles('uv.lock', 'ui/pnpm-lock.yaml', 'ui/package-lock.json', 'ui/pnpm-workspace.yaml',
                       'ui/packages/member/package-lock.json', 'ui/packages/member/uv.lock',
                       'ui/packages/other/pnpm-lock.yaml', 'other/a/b/package-lock.json',
                       'deep/a/b/c/uv.lock', 'white\nspace/uv.lock')
        self.lockfiles('untracked/pnpm-lock.yaml', track=False)
        results = worktree_deps.install(self.repo)
        self.assertEqual({(r['dir'], r['manager'], r['status']) for r in results}, {
            ('.', 'uv', 'linked'), ('ui', 'pnpm', 'linked'), ('ui/packages/member', 'uv', 'linked'),
            ('other/a/b', 'npm', 'npm'), ('white\nspace', 'uv', 'linked'),
        })
        reports = {r['dir']: r for r in results}
        self.assertIn('package-lock.json also tracked', reports['ui']['detail'])
        self.assertEqual(reports['other/a/b']['detail'],
                         'migration candidate: npm copies packages per worktree; move to pnpm')
        self.assertTrue(all(isinstance(r['seconds'], float) and r['seconds'] >= 0 for r in results))
        self.assertEqual(len(self.history()), 8)

    def test_manager_commands_store_paths_and_output_limit(self):
        self.lockfiles('pnpm-lock.yaml', 'python/uv.lock')
        results = worktree_deps.install(self.repo)
        self.assertEqual(self.history(), [
            ['pnpm', ['store', 'path'], str(self.repo), None, 'hardlink', ''],
            ['pnpm', ['install', '--frozen-lockfile', '--offline'], str(self.repo), None, 'hardlink', ''],
            ['uv', ['cache', 'dir'], str(self.repo / 'python'), 'hardlink', None, ''],
            ['uv', ['sync', '--frozen', '--offline'], str(self.repo / 'python'), 'hardlink', None, ''],
        ])
        for result in results:
            self.assertEqual(result['status'], 'linked')
            self.assertEqual(result['detail'].splitlines(), [f'line {n}' for n in range(5, 25)])

    def test_cold_stores_get_retry_commands(self):
        self.lockfiles('pnpm-lock.yaml', 'uv.lock')
        with patch.dict(os.environ, TEST_pnpm='cold', TEST_uv='cold'):
            results = worktree_deps.install(self.repo)
        self.assertEqual([r['status'] for r in results], ['cold', 'cold'])
        self.assertIn('`pnpm install --frozen-lockfile`', results[0]['detail'])
        self.assertIn('`uv sync --frozen`', results[1]['detail'])

    def test_other_install_failures_keep_the_exit_status(self):
        self.lockfiles('uv.lock')
        with patch.dict(os.environ, TEST_uv='failed'):
            result, = worktree_deps.install(self.repo)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['detail'].splitlines(),
                         ['uv exited with status 1', *(f'line {n}' for n in range(5, 25))])

    def test_store_on_another_device_skips_install(self):
        self.lockfiles('pnpm-lock.yaml', 'uv.lock')
        original = os.stat
        device = original(self.repo).st_dev

        def stat(path, *args, **kwargs):
            if path == self.store:
                return SimpleNamespace(st_dev=device + 1)
            return original(path, *args, **kwargs)

        with patch.object(worktree_deps.os, 'stat', side_effect=stat):
            results = worktree_deps.install(self.repo)
        self.assertEqual([r['status'] for r in results], ['skipped', 'skipped'])
        self.assertEqual({r['detail'] for r in results},
                         {'store on another filesystem; hardlinks impossible'})
        self.assertEqual([call[1] for call in self.history()], [['store', 'path'], ['cache', 'dir']])

    def test_mount_local_pnpm_store_is_not_used(self):
        self.lockfiles('pnpm-lock.yaml')
        with patch.dict(os.environ, TEST_STORE=str(self.repo / 'node_modules' / '.pnpm-store' / 'v11')):
            result, = worktree_deps.install(self.repo)
        self.assertEqual(result['status'], 'skipped')
        self.assertEqual([call[1] for call in self.history()], [['store', 'path']])

    def test_distinct_mounts_on_one_device_skip_install(self):
        self.lockfiles('pnpm-lock.yaml', 'uv.lock')
        with patch.object(worktree_deps, '_mount_id', side_effect=lambda path: path == self.store):
            results = worktree_deps.install(self.repo)
        self.assertEqual([r['status'] for r in results], ['skipped', 'skipped'])
        self.assertEqual([call[1] for call in self.history()], [['store', 'path'], ['cache', 'dir']])

    def test_other_users_store_is_not_used(self):
        self.lockfiles('pnpm-lock.yaml', 'uv.lock')
        info = self.store.stat()
        store = SimpleNamespace(st_dev=info.st_dev, st_uid=os.geteuid() + 1)
        with patch.object(worktree_deps, '_existing_store', return_value=(self.store, store)):
            results = worktree_deps.install(self.repo)
        self.assertEqual([(r['status'], r['detail']) for r in results],
                         [('skipped', 'store is not owned by the server user')] * 2)
        self.assertEqual([call[1] for call in self.history()], [['store', 'path'], ['cache', 'dir']])

    def test_missing_tools_are_skipped(self):
        self.lockfiles('pnpm-lock.yaml', 'uv.lock')
        for manager in ('pnpm', 'uv'):
            (self.bin / manager).unlink()
        results = worktree_deps.install(self.repo)
        self.assertEqual([(r['status'], r['detail']) for r in results],
                         [('skipped', 'pnpm is not on PATH'), ('skipped', 'uv is not on PATH')])

    def test_timeout_kills_the_process_group(self):
        self.lockfiles('pnpm-lock.yaml')
        with patch.dict(os.environ, TEST_pnpm='timeout'), \
                patch.object(worktree_deps, 'INSTALL_TIMEOUT', 2), \
                patch.object(worktree_deps.os, 'killpg', wraps=os.killpg) as kill:
            result, = worktree_deps.install(self.repo)
        self.assertEqual(result['status'], 'timeout')
        self.assertIn('\nchild ', result['detail'])
        group_id = int(result['detail'].splitlines()[-1].split()[-1])
        kill.assert_called_once_with(group_id, signal.SIGKILL)
        self.assertEqual(self.history()[-1][1], ['install', '--frozen-lockfile', '--offline'])

    def test_total_deadline_caps_probes_and_install(self):
        self.lockfiles('pnpm-lock.yaml', 'uv.lock')
        clock = [1000.0]
        original = worktree_deps._run

        def run(args, folder, deadline, env, **kwargs):
            self.assertLessEqual(deadline, 1180)
            if args[1] == 'install':
                self.assertEqual(deadline, 1090)
                clock[0] = 1180
                return subprocess.CompletedProcess(args, 0, b'')
            return original(args, folder, deadline, env, **kwargs)

        with patch.object(worktree_deps.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(worktree_deps, '_run', side_effect=run):
            results = worktree_deps.install(self.repo)
        self.assertEqual([(r['manager'], r['status']) for r in results], [('pnpm', 'linked'), ('uv', 'timeout')])
        self.assertEqual([call[1] for call in self.history()], [['store', 'path']])

    def test_off_switch_runs_no_commands(self):
        self.lockfiles('pnpm-lock.yaml')
        with patch.dict(os.environ, TETHER_WORKTREE_DEPS='0'), patch.object(worktree_deps, '_run') as run:
            result, = worktree_deps.install(self.repo)
        self.assertEqual(result['status'], 'disabled')
        self.assertEqual(result['detail'], 'TETHER_WORKTREE_DEPS=0')
        run.assert_not_called()

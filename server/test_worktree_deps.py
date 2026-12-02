"""Offline dependency installs use disposable repositories and stores."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import agent_tab_cli
import worktree_deps
import worktrees


REAL_PATH = os.environ.get('PATH', os.defpath)
REAL_PNPM = shutil.which('pnpm')
TOOL = """
import json
import os
from pathlib import Path
import signal
import sys

config = json.loads(Path(CONFIG).read_text())
manager = Path(sys.argv[0]).name
with open(config['calls'], 'a') as calls:
    print(json.dumps([manager, sys.argv[1:], os.getcwd(), os.environ.get('UV_LINK_MODE'),
                      os.environ.get('pnpm_config_package_import_method'), sys.stdin.read()]), file=calls)
with open(config['environments'], 'a') as environments:
    print(json.dumps(dict(os.environ)), file=environments)
if sys.argv[1] in ('store', 'cache'):
    print(config['store'])
    print('A warning after the store path', file=sys.stderr)
    sys.exit(0)
mode = config.get(manager)
if mode == 'timeout':
    signal.pause()
if mode == 'source-build':
    print("can't be installed because it is marked as `--no-build` but has no binary distribution")
    sys.exit(2)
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
        self.environments = self.root / 'environments'
        self.config = self.root / 'tool.json'
        self.config.write_text(json.dumps(dict(calls=str(self.calls), environments=str(self.environments),
                                               store=str(self.store / 'missing' / 'child'))))
        self.git = shutil.which('git')
        (self.bin / 'git').symlink_to(self.git)
        env = dict(os.environ, PATH=str(self.bin), TETHER_WORKTREE_DEPS='1',
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
        for key in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'UV_LINK_MODE'):
            env.pop(key, None)
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.run_git('init', str(self.repo), folder=self.root)
        for manager in ('pnpm', 'uv'):
            tool = self.bin / manager
            tool.write_text(f'#!{sys.executable}\nCONFIG = {str(self.config)!r}\n{TOOL}')
            tool.chmod(0o755)

    def tool_settings(self, **changes):
        self.config.write_text(json.dumps(dict(json.loads(self.config.read_text()), **changes)))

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

    @unittest.skipUnless(REAL_PNPM, 'pnpm is not installed')
    def test_real_pnpm_skips_lifecycle_scripts_and_pnpmfile(self):
        scripts = ('preinstall', 'install', 'postinstall', 'prepare')
        (self.repo / 'package.json').write_text(json.dumps({
            'name': 'worktree-scripts-test',
            'version': '1.0.0',
            'scripts': {stage: f'touch {stage}-ran' for stage in scripts},
        }))
        (self.repo / '.pnpmfile.cjs').write_text("require('fs').writeFileSync('pnpmfile-ran', '')\n")
        self.lockfiles('pnpm-lock.yaml')
        (self.repo / 'pnpm-lock.yaml').write_text(
            "lockfileVersion: '9.0'\n\nsettings:\n  autoInstallPeers: true\n"
            '  excludeLinksFromLockfile: false\n\nimporters:\n  .: {}\n')
        (self.repo / 'pnpm-workspace.yaml').write_text(f'storeDir: {json.dumps(str(self.store))}\n')
        with patch.dict(os.environ, PATH=REAL_PATH):
            result, = worktree_deps.install(self.repo)
        self.assertEqual(result['status'], 'linked', result['detail'])
        self.assertEqual(list(self.repo.glob('*-ran')), [])
        hint = (f'Install scripts did not run. Run `pnpm install --frozen-lockfile` in {self.repo} '
                'if the project needs them.')
        self.assertEqual(result['hint'], hint)
        self.assertIn(hint, result['detail'])

    @unittest.skipUnless(REAL_PNPM, 'pnpm is not installed')
    def test_real_pnpm_reports_allowed_workspace_builds(self):
        (self.repo / 'package.json').write_text('{"name":"workspace-builds-test","version":"1.0.0"}')
        self.lockfiles('pnpm-lock.yaml')
        (self.repo / 'pnpm-lock.yaml').write_text(
            "lockfileVersion: '9.0'\n\nsettings:\n  autoInstallPeers: true\n"
            '  excludeLinksFromLockfile: false\n\nimporters:\n  .: {}\n')
        for builds, expected in (('allowBuilds: {example: false}', False),
                                 ('allowBuilds: {example: true}', True),
                                 ('onlyBuiltDependencies: [example]', True)):
            with self.subTest(builds=builds), patch.dict(os.environ, PATH=REAL_PATH):
                (self.repo / 'pnpm-workspace.yaml').write_text(
                    f'storeDir: {json.dumps(str(self.store))}\n{builds}\n')
                result, = worktree_deps.install(self.repo)
                self.assertEqual(result['status'], 'linked', result['detail'])
                self.assertEqual('Install scripts did not run.' in result['detail'], expected)
                self.assertEqual(bool(result['hint']), expected)
                # pnpm prints its own lines on every install; they stay in detail and never become a hint.
                self.assertTrue(result['detail'])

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
                         'npm keeps a full copy of packages in each worktree; no shared store.')
        self.assertTrue(all(isinstance(r['seconds'], float) and r['seconds'] >= 0 for r in results))
        self.assertEqual(len(self.history()), 9)  # Includes the pnpm workspace's build policy.

    def test_manager_commands_store_paths_and_output_limit(self):
        self.lockfiles('pnpm-lock.yaml', 'python/uv.lock')
        with patch.dict(os.environ, SERVER_SECRET='test-only-value'):
            results = worktree_deps.install(self.repo)
        self.assertEqual(self.history(), [
            ['pnpm', ['store', 'path'], str(self.repo), None, 'hardlink', ''],
            ['pnpm', ['install', '--frozen-lockfile', '--offline', '--ignore-scripts', '--ignore-pnpmfile'],
             str(self.repo), None, 'hardlink', ''],
            ['uv', ['cache', 'dir'], str(self.repo / 'python'), 'hardlink', None, ''],
            ['uv', ['sync', '--frozen', '--offline', '--no-install-project', '--no-install-workspace', '--no-build'],
             str(self.repo / 'python'), 'hardlink', None, ''],
        ])
        for result in results:
            self.assertEqual(result['status'], 'linked')
            self.assertEqual(result['detail'].splitlines(), [f'line {n}' for n in range(5, 25)])
        environments = [json.loads(line) for line in self.environments.read_text().splitlines()]
        for env in environments:
            self.assertNotIn('SERVER_SECRET', env)
            self.assertNotIn('GIT_CONFIG_GLOBAL', env)
            self.assertEqual(env['HOME'], os.environ['HOME'])
            self.assertEqual(env['PATH'], str(self.bin))

    def test_cold_stores_get_retry_commands(self):
        self.lockfiles('pnpm-lock.yaml', 'uv.lock')
        self.tool_settings(pnpm='cold', uv='cold')
        results = worktree_deps.install(self.repo)
        self.assertEqual([r['status'] for r in results], ['cold', 'cold'])
        self.assertIn('`pnpm install --frozen-lockfile`', results[0]['detail'])
        self.assertIn('`uv sync --frozen`', results[1]['detail'])

    def test_other_install_failures_keep_the_exit_status(self):
        self.lockfiles('uv.lock')
        self.tool_settings(uv='failed')
        result, = worktree_deps.install(self.repo)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['detail'].splitlines(),
                         ['uv exited with status 1', *(f'line {n}' for n in range(5, 25))])

    def test_uv_source_build_is_failed_with_manual_sync(self):
        self.lockfiles('uv.lock')
        self.tool_settings(uv='source-build')
        result, = worktree_deps.install(self.repo)
        self.assertEqual(result['status'], 'failed')
        self.assertIn('Run `uv sync --frozen`', result['detail'])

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
        self.tool_settings(store=str(self.repo / 'node_modules' / '.pnpm-store' / 'v11'))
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
        self.tool_settings(pnpm='timeout')
        clock = [1000.0]
        groups = []
        popen = subprocess.Popen

        def start_process(args, **kwargs):
            process = popen(args, **kwargs)
            if args[1] == 'install':
                groups.append(process.pid)
                clock[0] += worktree_deps.INSTALL_TIMEOUT + 1
            return process

        with patch.object(worktree_deps.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(worktree_deps.subprocess, 'Popen', side_effect=start_process), \
                patch.object(worktree_deps.os, 'killpg', wraps=os.killpg) as kill:
            result, = worktree_deps.install(self.repo)
        self.assertEqual(result['status'], 'timeout')
        group_id, = groups
        kill.assert_called_once_with(group_id, signal.SIGKILL)
        with self.assertRaises(ProcessLookupError):
            os.killpg(group_id, 0)

    def test_total_deadline_caps_probes_and_install(self):
        self.lockfiles('pnpm-lock.yaml', 'uv.lock')
        clock = [1000.0]
        original = worktree_deps._run

        def run(args, folder, deadline, env, **kwargs):
            self.assertLessEqual(deadline, 1060)
            if args[1] == 'install':
                self.assertEqual(deadline, 1045)
                clock[0] = 1060
                return subprocess.CompletedProcess(args, 0, b'')
            return original(args, folder, deadline, env, **kwargs)

        with patch.object(worktree_deps.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(worktree_deps, '_run', side_effect=run):
            results = worktree_deps.install(self.repo)
        self.assertEqual([(r['manager'], r['status']) for r in results], [('pnpm', 'linked'), ('uv', 'timeout')])
        self.assertEqual([call[1] for call in self.history()], [['store', 'path']])

    def test_client_timeouts_cover_the_server_budget(self):
        minimum = worktrees.ADD_TIMEOUT + worktree_deps.TOTAL_TIMEOUT + 10
        source = Path(__file__).resolve().parent.parent / 'ui/src/Worktree.tsx'
        match = re.search(r'\bWORKTREE_TIMEOUT\s*=\s*(\d+)\b', source.read_text())
        self.assertIsNotNone(match)
        self.assertGreaterEqual(int(match[1]), minimum * 1000)
        self.assertGreaterEqual(agent_tab_cli.WORKTREE_TIMEOUT, minimum)

    def test_off_switch_runs_no_commands(self):
        self.lockfiles('pnpm-lock.yaml')
        with patch.dict(os.environ, TETHER_WORKTREE_DEPS='0'), patch.object(worktree_deps, '_run') as run:
            result, = worktree_deps.install(self.repo)
        self.assertEqual(result['status'], 'disabled')
        self.assertEqual(result['detail'], 'TETHER_WORKTREE_DEPS=0')
        run.assert_not_called()

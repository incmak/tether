import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import paths
from test_tmux_isolation import private_tmux
import upkeep_api
import worktree_release as release
import worktree_release_cli as cli

NOW = 1_800_000_000


def write(path, text='fixture\n'):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    return path


def tree_hash(root):
    entries = []
    for path in [root, *root.rglob('*')]:
        info = path.lstat()
        entries.append((str(path.relative_to(root)), info.st_size, info.st_mtime_ns, info.st_ino))
    return hashlib.sha256(repr(sorted(entries)).encode()).hexdigest()


class WorktreeReleaseTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        self.enterContext(patch.dict(os.environ, {'HOME': str(self.home)}))
        self.enterContext(patch.multiple(paths, HOME=self.home, CONFIG=self.home / 'config',
                                         CACHE=self.home / 'cache', TETHER=self.home / '.tether'))
        self.repo, self.origin = self.make_repo('repo')
        self.seeds = {self.repo}

    def git(self, path, *args):
        env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        env['GIT_CONFIG_NOSYSTEM'] = '1'
        return subprocess.run(['git', '-C', str(path), *map(str, args)], env=env, check=True,
                              capture_output=True, timeout=15, text=True).stdout.strip()

    def make_repo(self, name):
        origin, main = self.root / f'{name}.git', self.home / name
        self.git(self.root, 'init', '--bare', '--initial-branch=main', origin)
        self.git(self.home, 'clone', '--', origin, name)
        self.git(main, 'config', 'user.name', 'Fixture User')
        self.git(main, 'config', 'user.email', 'fixture@example.test')
        write(main / 'tracked', 'base\n')
        write(main / '.gitignore', '.env*\nnode_modules/\n.venv/\nvenv/\n.work-notes/\n.release-work/\nignored/\n')
        self.git(main, 'add', '--all')
        self.git(main, 'commit', '-m', 'base')
        self.git(main, 'push', '-u', 'origin', 'main')
        self.git(main, 'remote', 'set-head', 'origin', 'main')
        return main, origin

    def linked(self, branch='topic', path=None, *, repo=None, detached=False):
        repo = self.repo if repo is None else repo
        path = self.home / 'linked' / branch if path is None else path
        path.parent.mkdir(parents=True, exist_ok=True)
        options = ['--detach'] if detached else ['-b', branch]
        self.git(repo, 'worktree', 'add', *options, '--', path, 'main')
        self.age(path)
        return path

    def age(self, path, hours=25):
        gitdir = Path(self.git(path, 'rev-parse', '--absolute-git-dir'))
        when = NOW - 3600 * hours
        for name in ('HEAD', 'logs/HEAD', 'index'):
            if (file := gitdir / name).exists():
                os.utime(file, (when, when))
        return gitdir

    def commit(self, path):
        write(path / 'tracked', f'{path.name} topic change\n')
        self.git(path, 'commit', '-am', 'topic')
        self.age(path)
        return self.git(path, 'rev-parse', 'HEAD')

    def delivered(self, branch='topic', path=None):
        worktree = self.linked(branch, path)
        self.commit(worktree)
        self.git(worktree, 'push', 'origin', f'{branch}:main')
        return worktree

    def scan(self, activity=None, **options):
        if activity is None:
            activity = release.Activity(seeds=self.seeds)
        return release.scan(activity=activity, now=NOW, **options)

    def rows(self, **options):
        return {Path(row['path']): row for repo in self.scan(**options)['repos'] for row in repo['worktrees']}

    def config(self, **values):
        write(paths.CONFIG / 'worktree-release.json', json.dumps(values))

    def test_merged_pushed_idle_is_ready(self):
        wt = self.delivered()
        report = self.scan()
        repo, = report['repos']
        row, = repo['worktrees']
        self.assertEqual((repo['main'], repo['targets']), (str(self.repo), ['origin/main']))
        self.assertEqual((row['path'], row['bucket'], row['delivered_by'], row['idle_hours']),
                         (str(wt), 'ready', 'merged into origin/main', 25))
        self.assertEqual(report['totals']['buckets']['ready'],
                         {'count': 1, 'bytes': sum(row['sizes'].values())})
        self.assertIn('retained 1 of cap 15\nactive 0 of cap 5', release.render(report))
        self.assertIn('~/linked/topic', release.render(report))

    def test_squash_merge_exact_head_other_head_and_gh_error(self):
        wt = self.linked()
        head = self.commit(wt)
        self.git(wt, 'push', 'origin', 'topic')
        self.git(self.repo, 'merge', '--squash', 'topic')
        self.git(self.repo, 'commit', '-m', 'squash')
        self.git(self.repo, 'push', 'origin', 'main')
        self.git(self.repo, 'remote', 'set-url', 'origin', 'git@github.com:fixture/project.git')

        for outcome, bucket in ((head, 'ready'), ('f' * 40, 'held:not-delivered'),
                                (FileNotFoundError('gh'), 'held:squash-unverified'),
                                (subprocess.TimeoutExpired('gh', 15), 'held:squash-unverified')):
            with self.subTest(outcome=outcome):
                calls = []

                def run(args, **kwargs):
                    if args[0] != 'gh':
                        return subprocess.run(args, **kwargs)
                    calls.append(args)
                    self.assertEqual(kwargs['cwd'], self.repo)
                    self.assertEqual(kwargs['timeout'], 15)
                    self.assertEqual(kwargs['env']['GH_PROMPT_DISABLED'], '1')
                    self.assertEqual(kwargs['env']['GH_REPO'], 'github.com/fixture/project')
                    if isinstance(outcome, Exception):
                        raise outcome
                    result = [{'number': 19, 'headRefOid': outcome, 'mergedAt': '2026-12-01T00:00:00Z',
                               'baseRefName': 'main'}]
                    return subprocess.CompletedProcess(args, 0, json.dumps(result).encode(), b'')

                row = self.rows(run=run)[wt]
                self.assertEqual(calls, [['gh', 'pr', 'list', '--state', 'merged', '--head', 'topic',
                                          '--json', 'number,headRefOid,mergedAt,baseRefName']])
                self.assertEqual(row['bucket'], bucket)
                self.assertEqual(row['delivered_by'], 'PR #19 merged' if bucket == 'ready' else '')

    def test_new_branch_has_no_work_yet(self):
        wt = self.linked()
        row = self.rows()[wt]
        self.assertEqual(row['bucket'], 'no-work-yet')
        self.assertIsNotNone(row['sizes'])

    def test_new_branch_at_unpushed_commit_is_held(self):
        detached = self.linked('detached', detached=True)
        self.commit(detached)
        write(detached / 'tracked', 'second detached change\n')
        self.git(detached, 'commit', '-am', 'second change')
        self.git(detached, 'switch', '-c', 'saved-work')
        self.age(detached)
        topic = self.linked()
        head = self.commit(topic)
        self.git(topic, 'switch', '-c', 'topic-2')
        self.age(topic)

        rows = self.rows()
        for path in (detached, topic):
            with self.subTest(path=path.name):
                self.assertEqual(rows[path]['bucket'], 'held:unpushed')
        self.git(topic, 'push', 'origin', 'topic')
        self.assertEqual(self.rows()[topic]['bucket'], 'no-work-yet')

        self.git(self.repo, 'remote', 'remove', 'origin')
        self.git(self.repo, 'update-ref', 'refs/remotes/origin/leftover', head)
        self.config(repos={str(self.repo): {'target': 'refs/remotes/origin/leftover'}})
        self.assertEqual(self.rows()[topic]['bucket'], 'held:unpushed')
        self.config(repos={str(self.repo): {'target': 'topic'}})
        self.assertEqual(self.rows()[topic]['bucket'], 'no-work-yet')

    def test_in_progress_git_operations_hold_worktree(self):
        rebasing = self.linked('rebasing')
        self.commit(rebasing)
        editor = write(self.root / 'sequence-editor',
                       'todo=$(cat "$1") || exit\nprintf "break\\n%s\\n" "$todo" > "$1"\n')
        self.git(rebasing, '-c', f'sequence.editor=sh "{editor}"', 'rebase', '-i', 'main')
        bisecting = self.linked('bisecting', detached=True)
        self.git(bisecting, 'bisect', 'start')
        self.git(bisecting, 'bisect', 'bad')
        merging = self.linked('merging')
        merge_gitdir = self.age(merging)
        write(merge_gitdir / 'MERGE_HEAD', self.git(merging, 'rev-parse', 'HEAD') + '\n')

        cases = [(rebasing, 'rebase-merge'), (bisecting, 'BISECT_LOG'), (merging, 'MERGE_HEAD')]
        for path, marker in cases:
            self.assertTrue(os.path.lexists(self.age(path) / marker))
        rows = self.rows()
        for path, marker in cases:
            with self.subTest(marker=marker):
                self.assertEqual(rows[path]['bucket'], 'held:in-progress')
                self.assertIn(marker, rows[path]['detail'])

    def test_undelivered_and_detached_worktrees_skip_inventory(self):
        undelivered = self.linked('undelivered')
        detached = self.linked('detached', detached=True)
        for wt in (undelivered, detached):
            self.commit(wt)
            write(wt / 'node_modules/pkg/.env.local')
        with (patch.object(release, '_archive_entries', wraps=release._archive_entries) as archive,
              patch.object(release, '_inventory', wraps=release._inventory) as inventory):
            rows = self.rows()
        for path, bucket in ((undelivered, 'held:not-delivered'), (detached, 'held:detached')):
            with self.subTest(path=path):
                self.assertEqual(rows[path]['bucket'], bucket)
                self.assertIsNone(rows[path]['sizes'])
        archive.assert_not_called()
        inventory.assert_not_called()

    def test_missing_branch_reflog_holds(self):
        wt = self.delivered()
        (self.repo / '.git/logs/refs/heads/topic').unlink()
        self.assertEqual(self.rows()[wt]['bucket'], 'held:unknown-start')

    def test_changed_and_untracked_files_are_dirty(self):
        changed = self.linked('changed')
        untracked = self.linked('untracked')
        write(changed / 'tracked', 'changed\n')
        write(untracked / 'stray')
        self.assertEqual({path: row['bucket'] for path, row in self.rows().items()},
                         {changed: 'held:dirty', untracked: 'held:dirty'})

    def test_untracked_evidence_holds_only_when_all_changes_are_notes(self):
        cases = {
            'both-folders': (('.release-work/nested/a\nname.md', '.work-notes/b.md'),
                             'held:untracked-evidence', '2 files in .release-work, .work-notes.'),
            'one-folder': (('.work-notes/b.md',), 'held:untracked-evidence', '1 file in .work-notes.'),
            'untracked-src': (('.work-notes/b.md', 'src/stray.py'), 'held:dirty', ''),
            'tracked-edit': (('.release-work/a.md', 'tracked'), 'held:dirty', ''),
        }
        for branch, (files, _, _) in cases.items():
            wt = self.linked(branch)
            ignore = wt / '.gitignore'
            write(ignore, ignore.read_text().replace('.work-notes/\n.release-work/\n', ''))
            self.git(wt, 'commit', '-am', 'Track ignore rules without notes folders')
            for name in files:
                write(wt / name, 'changed\n')

        with (patch.object(release, '_check_reflog') as reflog,
              patch.object(release, '_inventory') as inventory):
            report = self.scan()
        reflog.assert_not_called()
        inventory.assert_not_called()
        for row in report['repos'][0]['worktrees']:
            with self.subTest(branch=row['branch']):
                _, bucket, detail = cases[row['branch']]
                self.assertEqual((row['bucket'], row['detail']), (bucket, detail))
                self.assertIsNone(row['sizes'])
                if bucket == 'held:untracked-evidence':
                    self.assertEqual(row['reason'], 'Only untracked evidence notes; phase 2 would archive them first.')
        self.assertIn('| held:untracked-evidence | 2 | not measured |', release.render(report))

    def test_render_shows_measured_sum_for_a_partially_measured_bucket(self):
        self.linked('a')
        self.linked('b')
        for size, shown in ((1_250_000_000, '1.250'), (0, '0.000')):
            with self.subTest(size=size), patch.object(release, '_inventory', side_effect=[{'other': size}, None]):
                self.assertIn(f'| no-work-yet | 2 | {shown} |', release.render(self.scan()))

    def test_protected_data_in_ignored_folders(self):
        first = self.linked('env')
        second = self.linked('dep-env')
        third = self.linked('database')
        fourth = self.linked('nested-git')
        nested = fourth / 'ignored/nested'
        self.git(write(nested / 'payload').parent, 'init')
        write(first / '.env.local')
        write(second / 'node_modules/pkg/.ENV.production')
        write(third / 'ignored/pgdata/metadata')
        for path, detail in ((first, '.env.local'), (second, '.ENV.production'),
                             (third, 'pgdata'), (fourth, '.git')):
            with self.subTest(path=path):
                row = self.rows()[path]
                self.assertEqual(row['bucket'], 'held:protected-data')
                self.assertIn(detail, row['detail'])

    def test_tracked_protected_names_are_safe_but_untracked_contents_are_not(self):
        wt = self.linked()
        for rel in ('.env.example', '.claude/settings.json', 'data.sqlite'):
            self.git(wt, 'add', '-f', write(wt / rel))
        self.git(wt, 'commit', '-m', 'track protected names')
        self.git(wt, 'push', 'origin', 'topic:main')
        self.age(wt)
        self.assertEqual(self.rows()[wt]['bucket'], 'ready')
        self.git(wt, 'config', 'core.excludesFile', write(self.home / 'ignore', '.claude/private\n'))
        write(wt / '.claude/private/data')
        row = self.rows()[wt]
        self.assertEqual(row['bucket'], 'held:protected-data')
        self.assertEqual(row['detail'], '.claude/private')

    def test_ready_worktree_is_held_for_ignored_dependency_env(self):
        wt = self.delivered()
        self.assertEqual(self.rows()[wt]['bucket'], 'ready')
        write(wt / 'node_modules/pkg/.env.local')
        row = self.rows()[wt]
        self.assertEqual(row['bucket'], 'held:protected-data')
        self.assertEqual(row['detail'], 'node_modules/pkg/.env.local')
        self.assertIsNone(row['sizes'])

    def test_nested_git_in_dependency_is_protected(self):
        wt = self.delivered()
        pkg = write(wt / '.venv/src/pkg/file').parent
        self.git(pkg, 'init')
        row = self.rows()[wt]
        self.assertEqual(row['bucket'], 'held:protected-data')
        self.assertEqual(row['detail'], '.venv/src/pkg/.git')
        self.assertIsNone(row['sizes'])

    def test_ignored_evidence_and_dependency_sizes(self):
        wt = self.delivered()
        notes = [write(wt / '.work-notes/x.md'), write(wt / 'node_modules/.work-notes/a\nname.md'),
                 write(wt / 'ignored/data with space')]
        pkg = write(wt / 'node_modules/pkg/.claude/settings.json')
        write(wt / 'ignored/build/rebuildable.log')
        link = wt / 'ignored/external'
        link.symlink_to(self.root)
        row = self.rows()[wt]
        self.assertEqual(row['bucket'], 'ready')
        evidence = [*notes, link]
        self.assertEqual(row['evidence_files'], sorted(str(path.relative_to(wt)) for path in evidence))
        self.assertEqual(row['sizes']['evidence'], sum(path.lstat().st_blocks * 512 for path in evidence))
        self.assertGreaterEqual(row['sizes']['deps'], pkg.stat().st_blocks * 512)
        self.assertGreater(row['sizes']['other'], 0)

    def test_size_cache_on_same_head_and_index_only(self):
        wt = self.delivered()
        first = self.scan()
        repo, = first['repos']
        before, = repo['worktrees']
        repo.pop('targets', None)
        repo['target'] = 'origin/main'  # A cached report can still use the old field.
        write(wt / 'ignored/new', 'x' * 16384)
        cached = self.rows(previous=first)[wt]
        self.assertEqual(cached['sizes'], before['sizes'])
        self.assertIn('ignored/new', cached['evidence_files'])
        self.age(wt, 26)
        self.assertGreater(self.rows(previous=first)[wt]['sizes']['evidence'], before['sizes']['evidence'])

    def test_counts_allocated_blocks_for_2000_dependency_files(self):
        wt = self.delivered()
        deps = wt / 'node_modules'
        pkg = deps / 'pkg'
        files = [write(pkg / f'{index}.js') for index in range(2000)]
        expected = sum(path.lstat().st_blocks * 512 for path in (deps, pkg, *files))
        row = self.rows()[wt]
        self.assertEqual(row['bucket'], 'ready')
        self.assertEqual(row['sizes']['deps'], expected)

    def test_cached_size_does_not_skip_protected_data_check(self):
        wt = self.delivered()
        first = self.scan()
        write(wt / '.env.local')
        self.assertEqual(self.rows(previous=first)[wt]['bucket'], 'held:protected-data')

    def test_size_timeout_reports_unknown(self):
        wt = self.delivered()
        with patch.object(release, 'SIZE_TIMEOUT', 0):
            report = self.scan()
        row, = report['repos'][0]['worktrees']
        self.assertEqual(row['path'], str(wt))
        self.assertTrue(row['bucket'].startswith('held:'))
        self.assertIsNone(row['sizes'])
        self.assertIn('size unknown', release.render(report))

    def test_reset_leaves_reflog_only_commits(self):
        wt = self.linked()
        head = self.commit(wt)
        self.git(wt, 'reset', '--hard', 'main')
        row = self.rows()[wt]
        self.assertEqual(row['bucket'], 'held:reflog-only-commits')
        self.assertIn(head, row['detail'])

    def test_detached_unpushed_head_is_held(self):
        wt = self.linked(detached=True)
        self.commit(wt)
        self.assertEqual(self.rows()[wt]['bucket'], 'held:detached')

    def test_locked_prunable_and_protected_run_before_other_checks(self):
        locked = self.linked('locked')
        prunable = self.linked('prunable')
        protected = self.linked('b-resume-reuse-restored-shells')
        self.git(self.repo, 'worktree', 'lock', locked)
        prunable.rename(prunable.with_name('moved'))
        write(protected / 'tracked', 'changed')
        rows = self.rows()
        self.assertEqual(rows[locked]['bucket'], 'held:locked')
        self.assertEqual(rows[prunable]['bucket'], 'held:prunable')
        self.assertEqual(rows[protected]['bucket'], 'held:protected-branch')

    def test_activity_sources_and_failure(self):
        wt = self.delivered()
        for source in ('tmux pane %1 on default', 'saved tab review', 'process 19 (cwd)', 'process 21 (exe)'):
            with self.subTest(source=source):
                activity = release.Activity(seeds=self.seeds)
                activity.add(str(wt / 'src'), source)
                row = self.rows(activity=activity)[wt]
                self.assertEqual(row['bucket'], 'held:in-use')
                self.assertIn(source, row['reason'])
        activity = release.Activity(seeds=self.seeds, errors=['Cannot read saved tabs.'])
        self.assertEqual(self.rows(activity=activity)[wt]['bucket'], 'held:cannot-verify-use')

    def test_saved_tab_reader_preserves_names_and_nested_path_fields(self):
        wt = self.delivered()
        saved = {'tabs': {'x': {'name': 'build tab', 'cwd': '',
                                'options': {'@worktree': 'topic', 'root_path': '~/linked/topic/child'}}}}
        write(paths.CACHE / 'open-tabs.json', json.dumps(saved))
        activity = release.Activity(seeds=self.seeds.copy())
        activity.read_tabs()
        self.assertEqual(activity.errors, [])
        self.assertIn('build tab', self.rows(activity=activity)[wt]['reason'])
        write(paths.CACHE / 'open-tabs.json', '{bad')
        activity = release.Activity(seeds=self.seeds.copy())
        activity.read_tabs()
        self.assertEqual(self.rows(activity=activity)[wt]['bucket'], 'held:cannot-verify-use')

    def test_unreadable_tmux_socket_holds_and_other_socket_supplies_seed(self):
        wt = self.delivered()
        socket = self.home / 'custom'
        with patch.dict(os.environ, {'TMUX': f'{socket},7,0'}):
            for code, expected in ((0, 'held:in-use'), (1, 'held:cannot-verify-use')):
                with self.subTest(code=code):
                    def run(args, **kwargs):
                        if args[3] == str(socket):
                            return subprocess.CompletedProcess(args, code, f'%7\t{wt}\n'.encode(),
                                                               b'Operation not permitted')
                        return subprocess.CompletedProcess(args, 1, b'', b'Connection refused')

                    activity = release.Activity(seeds=self.seeds.copy())
                    activity.read_tmux(run)
                    self.assertEqual(self.rows(activity=activity)[wt]['bucket'], expected)

    @unittest.skipUnless(shutil.which('tmux'), 'tmux is not installed')
    def test_tmux_pane_path_reads_without_utf8_locale_or_term(self):
        wt = self.delivered()
        # The server process runs with LC_ALL=C and no TERM, TMUX or UTF-8 locale. A None value removes a variable.
        tmux_bin = shutil.which('tmux')
        private = private_tmux(self, 'twr', env={'LC_ALL': 'C', 'TERM': None, 'LANG': None, 'LC_CTYPE': None})
        # Wait for the pane child to enter wt before reading #{pane_current_path}; new-session -d returns after fork,
        # before the child's chdir(wt) finishes, so an immediate read can still see the server's cwd.
        private.tmux('wait-for', '-L', 'ready').check_returncode()
        private.tmux('new-session', '-d', '-c', str(wt),
                     f'{shlex.quote(tmux_bin)} -N -S {shlex.quote(private.socket)} wait-for -U ready; exec sleep 60'
                     ).check_returncode()
        private.tmux('wait-for', '-L', 'ready').check_returncode()

        def run(args, **kwargs):
            # A client with TMUX set assumes UTF-8. The server process has no TMUX: drop it, as there.
            if private.socket not in args:
                return subprocess.CompletedProcess(args, 1, b'', b'no server running')
            return subprocess.run(args, **{**kwargs, 'env': {key: value for key, value in kwargs['env'].items()
                                                             if key != 'TMUX'}})

        with patch.dict(os.environ, private.env, clear=True), \
                patch.object(release.paths, 'TMUX', shutil.which('tmux')), \
                patch.dict(os.environ, {'TMUX': f'{private.socket},1,0'}):
            activity = release.Activity(seeds=self.seeds.copy())
            activity.read_tmux(run)
        self.assertEqual(activity.errors, [])
        self.assertIn(wt.resolve(), {path.resolve() for path in activity.seeds})
        self.assertEqual(self.rows(activity=activity)[wt]['bucket'], 'held:in-use')

    def test_nested_worktree_is_classified_separately(self):
        parent = self.linked('parent')
        child = self.linked('child', parent / '.release-work/child', detached=True)
        rows = self.rows()
        self.assertEqual(rows[parent]['bucket'], 'held:has-nested-worktree')
        self.assertEqual(rows[parent]['nested_children'], [str(child)])
        self.assertEqual(rows[child]['bucket'], 'build-checkout')

    def test_nested_worktree_in_another_repo_is_detected(self):
        other, _ = self.make_repo('other')
        self.seeds.add(other)
        parent = self.linked('parent')
        child = self.linked('child', parent / '.release-work/child', repo=other, detached=True)
        rows = self.rows()
        self.assertEqual(rows[parent]['nested_children'], [str(child)])
        self.assertEqual(rows[parent]['bucket'], 'held:has-nested-worktree')
        self.assertEqual(rows[child]['bucket'], 'build-checkout')

    def test_no_remote_requires_configured_local_target(self):
        wt = self.linked()
        self.commit(wt)
        self.git(self.repo, 'branch', 'ui', 'topic')
        self.git(self.repo, 'remote', 'remove', 'origin')
        self.assertEqual(self.rows()[wt]['bucket'], 'held:no-remote-rule')
        self.config(repos={str(self.repo): {'target': 'ui'}})
        row = self.rows()[wt]
        self.assertEqual((row['bucket'], row['delivered_by']), ('ready', 'merged into ui'))

    def test_local_delivery_with_remote_still_requires_push(self):
        wt = self.linked()
        self.commit(wt)
        self.git(self.repo, 'branch', 'ui', 'topic')
        self.config(repos={str(self.repo): {'target': 'ui'}})
        self.assertEqual(self.rows()[wt]['bucket'], 'held:unpushed')
        self.git(wt, 'push', 'origin', 'topic')
        self.assertEqual(self.rows()[wt]['bucket'], 'ready')

    def test_ancestry_checks_each_existing_delivery_ref(self):
        wt = self.delivered()
        before = self.git(self.repo, 'rev-parse', 'main')
        self.git(self.repo, 'update-ref', 'refs/remotes/origin/dev', before)
        self.git(self.repo, 'update-ref', 'refs/remotes/origin/release', before)
        self.git(self.repo, 'symbolic-ref', 'refs/remotes/origin/HEAD', 'refs/remotes/origin/release')
        self.assertEqual(self.scan()['repos'][0]['targets'], ['origin/release', 'origin/dev', 'origin/main'])
        self.assertEqual(self.rows()[wt]['delivered_by'], 'merged into origin/main')
        self.git(self.repo, 'symbolic-ref', '--delete', 'refs/remotes/origin/HEAD')
        row = self.rows()[wt]
        self.assertEqual((row['bucket'], row['delivered_by']), ('ready', 'merged into origin/main'))
        self.assertEqual(self.scan()['repos'][0]['targets'], ['origin/dev', 'origin/main'])

    def test_merged_pr_base_matches_an_accepted_delivery_target(self):
        wt = self.linked()
        head = self.commit(wt)
        self.git(wt, 'push', 'origin', 'topic')
        self.git(self.repo, 'push', 'origin', 'main:dev')
        self.git(self.repo, 'branch', 'release/stable', 'main')
        self.git(self.repo, 'remote', 'add', 'team/upstream', self.origin)
        self.git(self.repo, 'push', 'team/upstream', 'main:edge/stable')
        self.git(self.repo, 'remote', 'set-url', 'origin', 'git@github.com:fixture/project.git')

        def report_for_base(base):
            def run(args, **kwargs):
                if args[0] != 'gh':
                    return subprocess.run(args, **kwargs)
                result = [{'number': 7, 'headRefOid': head, 'mergedAt': '2026-11-01T00:00:00Z',
                           'baseRefName': base}]
                return subprocess.CompletedProcess(args, 0, json.dumps(result).encode(), b'')

            return self.scan(run=run)

        for base, bucket in (('abandoned-stack', 'held:not-delivered'), ('dev', 'ready')):
            with self.subTest(base=base):
                row, = report_for_base(base)['repos'][0]['worktrees']
                self.assertEqual(row['bucket'], bucket)
                self.assertEqual(row['delivered_by'], 'PR #7 merged' if bucket == 'ready' else '')

        targets = ['release/stable', 'origin/dev', 'team/upstream/edge/stable']
        self.config(repos={str(self.repo): {'target': targets}})
        report = report_for_base('dev')
        self.assertEqual(report['config_errors'], [])
        self.assertEqual(report['repos'][0]['targets'], targets)
        for base, bucket in (('release/stable', 'ready'), ('dev', 'ready'), ('edge/stable', 'ready'),
                             ('upstream/edge/stable', 'held:not-delivered'), ('main', 'held:not-delivered')):
            with self.subTest(configured_base=base):
                row, = report_for_base(base)['repos'][0]['worktrees']
                self.assertEqual(row['bucket'], bucket)

    def test_discovery_finds_two_repos_through_non_git_parent_and_sibling(self):
        other, _ = self.make_repo('second')
        parent = self.home / 'no layout here'
        a = self.linked('first', parent / 'first')
        b = self.linked('second', parent / 'nested/second', repo=other)
        sibling = self.linked('sibling', self.home / 'repo-b1')
        bare_link = self.home / 'bare linked'
        self.git(self.origin, 'worktree', 'add', '--detach', bare_link)
        for bare_seed in (self.origin, bare_link):
            with self.subTest(bare_seed=bare_seed):
                self.seeds = {parent, bare_seed}
                report = self.scan()
                self.assertIn(f'Skipped bare repository {self.origin}.', report['warnings'])
                self.assertEqual({repo['main'] for repo in report['repos']}, {str(self.repo), str(other)})
                self.assertEqual(set(self.rows()), {a, b, sibling})

    def test_config_roots_and_project_registry_supply_seeds(self):
        other, _ = self.make_repo('other')
        a = self.linked('first')
        b = self.linked('other', repo=other)
        self.seeds = set()
        self.config(roots=['~/repo'])
        registry = {'projects': {'other': {'prefix': 'OT', 'folder': str(other)}}}
        write(paths.work() / 'projects.json', json.dumps(registry))
        self.assertEqual(set(self.rows()), {a, b})

    def test_invalid_config_warns_and_uses_defaults(self):
        a = self.linked()
        self.config(grace_hours=7, unexpected=True)
        report = self.scan()
        self.assertEqual(report['config'], release.DEFAULTS)
        self.assertIn('Unknown keys: unexpected', release.render(report))
        self.assertEqual(report['repos'][0]['worktrees'][0]['path'], str(a))

    def test_path_exclusion_missing_mount_and_symbolic_link(self):
        wt = self.linked()
        self.config(exclude_paths=[str(wt / 'keep')])
        self.assertEqual(self.rows()[wt]['bucket'], 'held:path')
        self.config()
        for mount in (wt.parent, wt / 'mounted'):
            with self.subTest(mount=mount), patch.object(release, '_mounts', return_value=[mount]):
                self.assertEqual(self.rows()[wt]['bucket'], 'held:path')
        original = wt.with_name('original')
        wt.rename(original)
        wt.symlink_to(original, target_is_directory=True)
        self.assertEqual(self.rows()[wt]['bucket'], 'held:path')

    def test_grace_uses_most_recent_git_timestamp(self):
        wt = self.delivered()
        gitdir = self.age(wt)
        os.utime(gitdir / 'logs/HEAD', (NOW - 7200, NOW - 7200))
        row = self.rows()[wt]
        self.assertEqual((row['bucket'], row['idle_hours'], row['detail']),
                         ('held:grace', 2, '22.00 hours left.'))
        self.assertIsNotNone(row['sizes'])

    def test_grace_applies_to_new_branches_and_build_checkouts(self):
        fresh = self.linked('fresh')
        build = self.linked('build', detached=True)
        for path in (fresh, build):
            self.age(path, hours=2)
        rows = self.rows()
        for path, bucket in ((fresh, 'no-work-yet'), (build, 'build-checkout')):
            with self.subTest(bucket=bucket):
                row = rows[path]
                self.assertEqual((row['bucket'], row['idle_hours'], row['detail']),
                                 ('held:grace', 2, f'{bucket} in 22.00 hours.'))
                self.assertIsNotNone(row['sizes'])

    def test_hidden_index_flags_tracked_notes_and_gitlink(self):
        assumed, skipped, notes, submodule = [self.linked(name) for name in ('assume', 'skip', 'notes', 'sub')]
        self.git(assumed, 'update-index', '--assume-unchanged', 'tracked')
        self.git(skipped, 'update-index', '--skip-worktree', 'tracked')
        self.git(notes, 'add', '-f', write(notes / '.release-work/notes.txt'))
        head = self.git(submodule, 'rev-parse', 'HEAD')
        self.git(submodule, 'update-index', '--add', '--cacheinfo', f'160000,{head},subproject')
        rows = self.rows()
        for path in (assumed, skipped, notes):
            self.assertEqual(rows[path]['bucket'], 'held:index-flags')
        self.assertEqual(rows[submodule]['bucket'], 'held:submodule')

    def test_external_clean_filters_are_never_run_including_lfs(self):
        lfs, other = [self.linked(name) for name in ('lfs', 'other')]
        marker = lfs / 'ignored/ran'
        watch = lfs / 'ignored/fsmonitor'
        self.git(self.repo, 'config', 'core.fsmonitor', str(watch))
        for wt, driver in ((lfs, 'lfs'), (other, 'example')):
            self.git(wt, 'add', write(wt / '.gitattributes', f'tracked filter={driver}\n'))
            self.git(wt, 'config', f'filter.{driver}.clean', f'touch {marker}')
            write(wt / 'tracked', 'force stat change\n')
        rows = self.rows()
        self.assertEqual(rows[lfs]['bucket'], 'held:filter')
        self.assertEqual(rows[other]['bucket'], 'held:filter')
        self.assertFalse(marker.exists())

    def test_git_errors_hold_at_the_failed_checks(self):
        wt = self.delivered()
        for command, bucket in (('ls-files', 'held:index-flags'), ('log', 'held:reflog-only-commits'),
                                ('rev-list', 'held:reflog-only-commits'), ('merge-base', 'held:not-delivered')):
            with self.subTest(command=command):
                def run(args, **kwargs):
                    if git_args(args)[0] == command:
                        raise subprocess.TimeoutExpired(args, 30)
                    return subprocess.run(args, **kwargs)

                row = self.rows(run=run)[wt]
                self.assertEqual(row['bucket'], bucket)
                self.assertIn('timed out', row['detail'])

    def test_git_run_spy_observes_only_allowlisted_read_commands(self):
        wt = self.delivered()
        calls = []
        approved = {'rev-parse', 'status', 'ls-files', 'check-attr', 'log', 'rev-list', 'merge-base',
                    'show-ref', 'symbolic-ref', 'for-each-ref', 'worktree', 'branch', 'config', 'remote', 'reflog'}

        def run(args, **kwargs):
            self.assertEqual(args[0], 'git')
            command, *rest = git_args(args)
            self.assertIn(command, approved)
            if command == 'worktree':
                self.assertEqual(rest, ['list', '--porcelain', '-z'])
            if command == 'branch':
                self.assertEqual(rest[:2], ['-r', '--contains'])
            if command == 'config':
                self.assertIn(rest[0], ('--get', '--name-only'))
                if rest[0] == '--name-only':
                    self.assertEqual(rest[1], '--get-regexp')
            if command == 'symbolic-ref':
                self.assertIn(rest, [['-q', 'refs/remotes/origin/HEAD'], ['-q', 'HEAD']])
            for name, value in (('GIT_OPTIONAL_LOCKS', '0'), ('GIT_TERMINAL_PROMPT', '0'), ('LC_ALL', 'C')):
                self.assertEqual(kwargs['env'][name], value)
            self.assertTrue(set(kwargs['env']).isdisjoint({'GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE'}))
            calls.append(command)
            return subprocess.run(args, **kwargs)

        with patch.dict(os.environ, dict(GIT_DIR='wrong', GIT_WORK_TREE='wrong', GIT_INDEX_FILE='wrong')):
            self.assertEqual(self.rows(run=run)[wt]['bucket'], 'ready')
        self.assertIn('status', calls)
        self.assertIn('worktree', calls)
        for forbidden in (('worktree', 'remove'), ('worktree', 'repair'), ('git', 'gc'), ('branch', '-D', 'topic'),
                          ('symbolic-ref', 'HEAD', 'refs/heads/main'), ('config', 'core.bare', 'true'),
                          ('log', '--output=target'), ('show-ref', '--verify', '--quiet', '--output=target'),
                          ('branch', '-r', '--contains', '--delete', '--format=%(refname)')):
            with self.subTest(forbidden=forbidden), self.assertRaises(ValueError):
                release._git(run, wt, *forbidden)

    def test_scan_and_report_leave_all_fixture_trees_unchanged(self):
        wt = self.delivered()
        detached = self.linked('build', detached=True)
        write(wt / '.work-notes/x.md')
        write(wt / 'node_modules/pkg/index.js')
        write(detached / '.venv/packages/installed')
        fixtures = [self.repo, self.origin, wt, detached]
        before = {path: tree_hash(path) for path in fixtures}
        with patch.object(release.Activity, 'read', return_value=release.Activity(seeds=self.seeds)):
            report = release.write_report(now=NOW)
        self.assertEqual(repo_buckets(report), {'ready', 'build-checkout'})
        self.assertEqual({path: tree_hash(path) for path in fixtures}, before)
        self.assertTrue((release.report_dir() / 'report.md').is_file())

    def test_output_inside_repo_metadata_or_link_is_refused_before_writing(self):
        wt = self.linked()
        alias = self.home / 'alias'
        alias.symlink_to(wt, target_is_directory=True)
        for dest in (self.repo / 'elsewhere/reports', wt / 'reports', self.origin / 'reports', alias / 'reports',
                     self.repo / '.git/objects/reports'):
            with self.subTest(dest=dest), self.assertRaisesRegex(release.ReadError, 'repository'):
                release.write_report(dest, now=NOW)
            self.assertFalse(dest.exists())

    def test_cli_json_summary_output_and_error(self):
        self.delivered()
        second, _ = self.make_repo('second-repo')
        self.seeds.add(second)
        out = self.home / 'out'
        stdout, stderr = io.StringIO(), io.StringIO()
        with (patch.object(release.Activity, 'read', return_value=release.Activity(seeds=self.seeds)),
              patch.object(release.time, 'time', return_value=NOW),
              contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
            self.assertEqual(cli.main(['report', '--json', '--out', str(out)]), 0)
            self.assertEqual(json.loads(stdout.getvalue()), json.loads((out / 'report.json').read_text()))
            lines = stderr.getvalue().splitlines()
            self.assertCountEqual([line for line in lines if line.startswith('Scanning ')],
                                  [f'Scanning {self.repo} (1 linked worktree)',
                                   f'Scanning {second} (0 linked worktrees)'])
            self.assertIn('ready: 1', stderr.getvalue())
            self.assertIn(str(out / 'report.md'), stderr.getvalue())
            self.assertRegex(lines[-1], r'^Elapsed: \d+\.\d+ seconds$')
            self.assertEqual(cli.main(['report', '--out', str(self.repo)]), 1)
            self.assertIn('inside a repository', stderr.getvalue())

    def test_registered_with_tether_tools(self):
        listing = subprocess.run([os.sys.executable, str(Path(__file__).resolve().parents[1] / 'tether'), 'tools'],
                                 capture_output=True, text=True, check=True, timeout=10).stdout
        self.assertIn('worktree_release_cli.py  Report which linked worktrees', listing)


def git_args(args):
    start = 3
    while args[start].startswith('-'):
        start += 2 if args[start] == '-c' else 1
    return args[start:]


def repo_buckets(report):
    return {row['bucket'] for repo in report['repos'] for row in repo['worktrees']}


class ReporterTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(paths, CACHE=root / 'cache', HOME=root,
                                         CONFIG=root / 'config', TETHER=root / '.tether'))
        self.output = release.report_dir()
        self.now = NOW
        self.reporter = release.Reporter(clock=lambda: self.now)

    def test_period_and_atomic_report_files_and_restart(self):
        replaced = []
        replace = os.replace

        def observe_replace(source, dest, *, src_dir_fd, dst_dir_fd):
            self.assertEqual(src_dir_fd, dst_dir_fd)
            self.assertEqual(os.fstat(src_dir_fd).st_ino, self.output.stat().st_ino)
            self.assertGreater(os.stat(source, dir_fd=src_dir_fd).st_size, 0)
            replaced.append(dest)
            replace(source, dest, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

        with patch.object(release.Activity, 'read', return_value=release.Activity()):
            with patch.object(release.os, 'replace', side_effect=observe_replace):
                self.assertTrue(self.reporter.observe(wait=True))
                self.assertFalse(self.reporter.observe(wait=True))
                restarted = release.Reporter(clock=lambda: self.now)
                self.now += release.PERIOD - 1
                self.assertTrue(restarted.observe(wait=True))
                self.assertFalse(restarted.observe(wait=True))
                self.assertEqual(replaced, ['report.md', 'report.json'])
                self.assertEqual(json.loads((self.output / 'report.json').read_text())['at'], NOW)
                self.now += 1
                self.assertTrue(restarted.observe(wait=True))
        self.assertEqual(replaced, ['report.md', 'report.json'] * 2)
        self.assertEqual({file.name for file in self.output.iterdir()}, {'report.md', 'report.json'})
        self.assertEqual(json.loads((self.output / 'report.json').read_text())['at'], NOW + release.PERIOD)

    def test_failed_scan_waits_until_next_period(self):
        with (patch.object(release, 'scan', side_effect=RuntimeError('test')) as scan,
              contextlib.redirect_stdout(io.StringIO()) as output):
            self.assertTrue(self.reporter.observe(wait=True))
            self.assertFalse(self.reporter.observe(wait=True))
            self.now += release.PERIOD
            self.assertTrue(self.reporter.observe(wait=True))
        self.assertEqual(scan.call_count, 2)
        self.assertIn('test', output.getvalue())
        self.assertFalse(self.output.exists())

    def test_only_one_scan_runs_even_after_the_period(self):
        started, finish = threading.Event(), threading.Event()

        def write_report(**kwargs):
            started.set()
            finish.wait(timeout=5)

        with patch.object(release, 'write_report', side_effect=write_report) as writer:
            try:
                self.assertTrue(self.reporter.observe())
                self.assertTrue(started.wait(timeout=5))
                self.now += release.PERIOD
                self.assertFalse(self.reporter.observe())
            finally:
                finish.set()
                self.reporter.thread.join(timeout=5)
        self.assertFalse(self.reporter.thread.is_alive())
        self.assertEqual(writer.call_count, 1)

    def test_upkeep_calls_reporter_and_continues_after_failure(self):
        upkeep = upkeep_api.Upkeep(None, None)
        self.assertIsInstance(upkeep.reporter, release.Reporter)
        upkeep.sweeper, upkeep.pruner, upkeep.ops = Mock(), Mock(), Mock()
        upkeep.reporter = Mock()
        upkeep.reporter.observe.side_effect = RuntimeError('test')
        run, status, folder_of = Mock(), Mock(), Mock()
        with contextlib.redirect_stdout(io.StringIO()) as output:
            upkeep.observe([], folder_of, status, run)
        upkeep.sweeper.observe.assert_called_once_with([], folder_of, status, run)
        upkeep.reporter.observe.assert_called_once_with(run)
        upkeep.pruner.observe.assert_called_once_with()
        upkeep.ops.observe.assert_called_once_with([], folder_of, run, None, None)
        self.assertIn('worktree release report failed', output.getvalue())


if __name__ == '__main__':
    unittest.main()

"""Review folder selection with a private gate log and real Git worktrees."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from collections import Counter
from contextlib import contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, call, patch

import review_links
import review_scope
import server
from own_time import own_time
from test_commit_msg_hook import EXITED_GIT_IDENTITY


SESSION = '17b9c72a-a916-46a0-bc10-bc41a8c6249a'
HELPER_SESSION = '93a629d1-5df4-47e3-8de2-a56da161ceb4'
UNREADABLE_ENTRY = ('unreadable', None, ())


class GitEntryCalls:
    """Trace filesystem calls by absolute name and run one-shot steps in order before selected calls."""

    class PathCalls:
        def __getattr__(self, name):
            return getattr(os.path, name)

    def __init__(self, when=None, replace=None, *, steps=()):
        self.trace = []
        self.fds = {}
        self.steps = [(when, replace)] if when is not None else list(steps)
        self.fired = []
        for name in ('open', 'stat', 'lstat', 'fstat', 'readlink', 'access', 'read', 'close'):
            setattr(self, name, self.wrap(name, getattr(os, name)))
        # The gate can test whether its callable supports dir_fd before using it.
        for name in ('supports_dir_fd', 'supports_fd', 'supports_follow_symlinks'):
            setattr(self, name, {getattr(self, call.__name__) for call in getattr(os, name)})
        self.path = self.PathCalls()
        self.path.realpath = self.wrap('realpath', os.path.realpath)

    def __getattr__(self, name):
        return getattr(os, name)

    @property
    def injected(self):
        return self.fired[0] if self.fired else None

    def wrap(self, operation, call):
        def traced(path, *args, **kwargs):
            fd = kwargs.get('dir_fd')
            if isinstance(path, int):
                absolute = self.fds[path]
            else:
                name = os.fsdecode(path)
                base = os.getcwd() if fd is None else self.fds[fd]
                absolute = os.path.join(base, name)
            action = 'lstat' if operation == 'stat' and not kwargs.get('follow_symlinks', True) else operation
            point = action, absolute
            if len(self.fired) < len(self.steps):
                when, step = self.steps[len(self.fired)]
                if when(self.trace, point):
                    step()
                    self.fired.append(point)
            self.trace.append(point)
            result = call(path, *args, **kwargs)
            if operation == 'open':
                self.fds[result] = absolute
            elif operation == 'close':
                del self.fds[path]
            return result

        return traced

    def read_entry(self, dot_git):
        with patch.object(server.commit_gate, 'os', self):
            return server.commit_gate._read_git_entry(str(dot_git))


def swap_git_object(path, replacement):
    """Install a prepared inode at the same name. Use two renames for directories."""
    old = path.lstat()
    if stat.S_ISDIR(old.st_mode):
        path.rename(path.with_name(path.name + '-away'))
        replacement.rename(path)
    else:
        os.replace(replacement, path)
    new = path.lstat()
    if (old.st_dev, old.st_ino) == (new.st_dev, new.st_ino):
        raise AssertionError(f'Replacement kept the inode at {path}')


def after_git_call(operation, path, *, occurrence=1):
    operations = (operation,) if isinstance(operation, str) else operation
    points = {(name, str(path)) for name in operations}
    return lambda trace, _: bool(trace) and trace[-1] in points and sum(map(trace.count, points)) == occurrence


def before_git_call(operation, path, *, occurrence=1):
    target = operation, str(path)
    return lambda trace, point: point == target and trace.count(target) == occurrence - 1


@contextmanager
def inject_git_entry_read(dot_git, calls):
    gate = server.commit_gate
    read_entry = gate._read_git_entry
    snapshots = []

    def read(path):
        if path != str(dot_git) or snapshots:
            return read_entry(path)
        with patch.object(gate, 'os', calls):
            entry = read_entry(path)
        snapshots.append(entry)
        return entry

    with patch.object(gate, '_read_git_entry', side_effect=read):
        yield snapshots


def git_entry_race_layout(root, layout, dot_git=None):
    """Build a valid entry and list the names that can be replaced."""
    common = root / 'parent' / 'common'
    if dot_git is None:
        dot_git = common / 'worktrees' / 'checkout' if layout == 'linked' else root / 'work' / '.git'
    dot_git.mkdir(parents=True)
    (common / 'objects').mkdir(parents=True)
    (common / 'refs').mkdir()
    head = dot_git / 'HEAD'
    if layout == 'head-link':
        head.symlink_to('refs/heads/main')
    else:
        head.write_bytes(b'ref: refs/heads/main\n')

    commondir = dot_git / 'commondir'
    value = str(common)
    if layout in ('relative', 'linked'):
        value = os.path.relpath(common, dot_git)
    elif layout == 'common-path-link':
        link = root / 'via'
        link.symlink_to(common.parent, target_is_directory=True)
        value = str(link / common.name)
    common_value = dot_git / 'commondir-value' if layout == 'commondir-link' else commondir
    common_value.write_bytes(os.fsencode(value) + b'\n')
    if layout == 'commondir-link':
        commondir.symlink_to(common_value.name)

    names = {'commondir': commondir, 'common': common, 'ancestor': common.parent, 'HEAD': head, '.git': dot_git}
    if layout == 'commondir-link':
        names['commondir-value'] = common_value
    elif layout == 'common-path-link':
        names['common-path-link'] = link
    return dot_git, names


def make_git_entry_replacement(root, name, path):
    """Prepare a new inode that makes Git pass over the deeper entry."""
    replacement = root / 'replacement'
    if name in ('common', 'ancestor', '.git'):
        shutil.copytree(path, replacement, symlinks=True)
        if name == '.git':
            (replacement / 'HEAD').unlink()
            (replacement / 'HEAD').write_bytes(b'invalid HEAD\n')
        else:
            common = replacement / 'common' if name == 'ancestor' else replacement
            (common / 'refs').rmdir()
    elif name == 'HEAD':
        if path.is_symlink():
            replacement.symlink_to('invalid-head')
        else:
            replacement.write_bytes(b'invalid HEAD\n')
    else:
        bad_parent = root / 'bad-parent'
        bad_common = bad_parent / 'common'
        (bad_common / 'objects').mkdir(parents=True)
        if name == 'common-path-link':
            replacement.symlink_to(bad_parent, target_is_directory=True)
        elif path.is_symlink():
            bad_value = root / 'bad-value'
            bad_value.write_bytes(os.fsencode(bad_common) + b'\n')
            replacement.symlink_to(bad_value)
        else:
            replacement.write_bytes(os.fsencode(bad_common) + b'\n')
    return replacement


class ReviewGateLayout:
    """Git layouts and HEAD read failures shared by the scope and watcher tests."""

    @contextmanager
    def failed_row_head_read(self, folder, *, simulate=False, read_first=None):
        read_head = review_scope.head
        reads = []

        def head(path):
            if path != str(folder):
                return read_head(path)
            if not reads and read_first is not None:
                result = read_first(path, read_head)
            else:
                result = None if simulate and not reads else read_head(path)
            reads.append(result)
            return result

        with patch.object(review_scope, 'head', side_effect=head):
            yield
        self.assertIn(None, reads, 'Expected a failed HEAD read for the gate row')

    def reflog_position(self, folder):
        """The HEAD reflog position in a gate row of a hook that had time to read it. B1871: the hook's own read has
        0.5 s, so on a busy host it gave None, and the review of the fixture's commit had no scope."""
        path = self.git('rev-parse', '--path-format=absolute', '--git-path', 'logs/HEAD', cwd=folder)
        return server.commit_gate._reflog_position(Path(path))

    def nested_gate_row(self, name, *, linked=False):
        outer = self.root / name
        nested = outer / 'nested'
        self.git('init', '-q', str(outer))
        check = self.gate_fields(outer, 'Outer change', unborn=True)
        self.git('commit', '-qm', 'Outer change', '--allow-empty', cwd=outer)
        self.record_gate_check(**check)
        if linked:
            # Keep the linked metadata under outer/.git so it moves with the outer checkout.
            self.git('fetch', '-q', str(self.start), 'main', cwd=outer)
            self.git('worktree', 'add', '-qb', name, str(nested), 'FETCH_HEAD', cwd=outer)
        else:
            self.git('init', '-q', str(nested))
        self.git('commit', '-qm', 'Nested change', '--allow-empty', cwd=nested)
        (nested / 'subdir').mkdir()
        return outer, nested, server.commit_gate.git_dir_key(check['git_dir'])


class ReviewFolderTests(ReviewGateLayout, unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = root
        self.log = root / 'gate.log'
        self.rotated = self.log.with_name(self.log.name + '.1')
        self.enterContext(patch.object(server.paths, 'CACHE', root / 'cache'))
        self.landed_file = server.paths.CACHE / 'review-gate-landed.json'
        self.enterContext(patch.object(server, 'REVIEW_GATE_LANDED_FILE', self.landed_file))
        self.enterContext(patch.object(server, 'REVIEW_GATE_LANDED', None))
        self.start = root / 'start'
        self.work = root / 'other worktree'
        self.git('init', '-q', '-b', 'main', str(self.start), cwd=root)
        self.start_check = self.gate_fields(self.start, 'Start', unborn=True)
        self.git('commit', '-qm', 'Start', '--allow-empty')
        self.start_head = self.git('rev-parse', 'HEAD')
        self.git('worktree', 'add', '-qb', 'work', str(self.work))
        self.work_check = self.gate_fields(self.work, 'Work')
        self.git('commit', '-qm', 'Work', '--allow-empty', cwd=self.work)
        self.entry = {'id': '%13', 'agent': 'claude', 'thread': SESSION, 'cwd': str(self.start),
                      'process_start': '1234'}
        self.enterContext(patch.object(server.paths, 'COMMIT_GATE_LOG', self.log))
        self.enterContext(patch.object(server.agents, 'started_ms', return_value=100_000))
        # B1738: a busy host must not use up the walk's time limit. The deadline tests move their own clock.
        now = time.monotonic()
        self.enterContext(own_time(server, monotonic=lambda: now))
        self.enterContext(own_time(server.commit_gate, monotonic=lambda: now))
        # B553: a log gap holds a request only where the Tether commit-msg hook writes rows for new commits.
        server.commit_gate.install_hook(str(self.start), gate=Path(server.commit_gate.__file__).resolve(),
                                        python=sys.executable)

    def gate_fields(self, folder, message='Aborted attempt', *, unborn=False):
        path = Path(self.git('rev-parse', '--absolute-git-dir', cwd=folder))
        info = path.stat()
        key = server.commit_gate._message_key(create=True)
        return {'folder': str(folder), 'head': None if unborn else self.git('rev-parse', 'HEAD', cwd=folder),
                'tree': self.git('write-tree', cwd=folder), 'reflog': self.reflog_position(folder),
                'git_dir': {'path': str(path), 'dev': info.st_dev, 'ino': info.st_ino},
                'messages': [server.commit_gate._message_digest(key, message)], 'head_attached': True,
                **EXITED_GIT_IDENTITY}

    def git(self, *args, cwd=None, env=None):
        return subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                               '-c', 'commit.gpgsign=false', '-c', 'core.hooksPath=/dev/null', *args],
                              cwd=cwd or self.start, env=env, capture_output=True, check=True, text=True).stdout.strip()

    def test_repo_identity_is_shared_by_worktrees_and_changes_with_the_repository(self):
        # B368: auto-merge compares the repository a review saw with the live one.
        found = review_scope.repo_identity(str(self.work))
        self.assertEqual(found, review_scope.repo_identity(str(self.start)))
        self.assertEqual(found['path'], str((self.start / '.git').resolve()))
        common = self.start / '.git'
        common.rename(self.start / '.git-aside')
        shutil.copytree(self.start / '.git-aside', common, symlinks=True)
        moved = review_scope.repo_identity(str(self.work))
        self.assertEqual(moved['path'], found['path'])
        self.assertNotEqual(moved, found)  # the same path, another directory
        for folder in (None, '', str(self.start.parent), str(self.start.parent / 'missing')):
            with self.subTest(folder=folder):
                self.assertIsNone(review_scope.repo_identity(folder))

    def test_worktrees_lists_only_the_given_repository_from_its_common_git_directory(self):
        work_head = self.git('rev-parse', 'HEAD', cwd=self.work)
        detached = self.root / 'detached'
        prunable = self.root / 'prunable'
        self.git('worktree', 'add', '-q', '--detach', str(detached), work_head)
        self.git('worktree', 'add', '-q', '--detach', str(prunable), self.start_head)
        shutil.rmtree(prunable)
        clone = self.root / 'clone'
        clone_work = self.root / 'clone worktree'
        self.git('clone', '-q', str(self.start), str(clone))
        self.git('worktree', 'add', '-q', '--detach', str(clone_work), self.start_head, cwd=clone)
        bare = self.root / 'bare.git'
        bare_work = self.root / 'bare worktree'
        self.git('clone', '-q', '--bare', str(self.start), str(bare))
        self.git('worktree', 'add', '-q', '--detach', str(bare_work), work_head, cwd=bare)

        common = review_scope.repo_identity(str(self.work))['path']
        self.assertCountEqual(review_scope.worktrees(common), [
            (str(self.start), self.start_head), (str(self.work), work_head),
            (str(detached), work_head), (str(prunable), self.start_head),
        ])
        self.assertEqual(review_scope.worktrees(str(bare)), [(str(bare_work), work_head)])

    def test_worktree_git_dirs_matches_live_git_directories_before_and_after_move(self):
        detached = self.root / 'detached'
        self.git('worktree', 'add', '-q', '--detach', str(detached), self.start_head)
        common = str(self.start / '.git')
        expected = {
            str(folder): dict(zip(('path', 'dev', 'ino'), server.commit_gate.live_git_dir_key(str(folder))))
            for folder in (self.start, self.work, detached)
        }
        self.assertEqual(review_scope.worktree_git_dirs(common), expected)

        moved = self.root / 'moved worktree'
        self.git('worktree', 'move', str(self.work), str(moved))

        expected[str(moved)] = expected.pop(str(self.work))
        self.assertEqual(review_scope.worktree_git_dirs(common), expected)
        self.assertIsNone(review_scope.worktree_git_dirs(str(self.root / 'missing' / '.git')))

    def test_worktree_git_dirs_skips_a_fifo_without_blocking(self):
        common = self.start / '.git'
        fifo = common / 'worktrees' / 'fifo' / 'gitdir'
        fifo.parent.mkdir()
        os.mkfifo(fifo)

        result = subprocess.run(
            [sys.executable, '-c',
             'import json, sys, review_scope; print(json.dumps(review_scope.worktree_git_dirs(sys.argv[1])))',
             str(common)],
            cwd=Path(__file__).resolve().parent, capture_output=True, check=True, text=True, timeout=5,
        )

        self.assertEqual(set(json.loads(result.stdout)), {str(self.start), str(self.work)})

    def test_worktree_git_dirs_skips_an_oversized_record_and_a_symlink(self):
        common = self.start / '.git'
        expected = {str(self.start), str(self.work)}
        for name in ('oversized', 'symlink'):
            (common / 'worktrees' / name).mkdir()
        target = os.fsencode(self.root / 'unregistered' / '.git')
        (common / 'worktrees' / 'oversized' / 'gitdir').write_bytes(target + b'\n' * 4096)
        elsewhere = self.root / 'not-a-gitdir-record'
        elsewhere.write_bytes(target + b'\n')
        (common / 'worktrees' / 'symlink' / 'gitdir').symlink_to(elsewhere)

        self.assertEqual(set(review_scope.worktree_git_dirs(str(common))), expected)

    def test_worktrees_preserves_non_utf8_path_bytes(self):
        invalid = os.path.join(os.fsencode(self.root), b'wt-\xff')
        replacement = self.root / 'wt-\N{REPLACEMENT CHARACTER}'
        try:
            os.mkdir(invalid)
        except OSError as error:
            self.skipTest(f'Filesystem refused the byte path: {error}')

        self.git('worktree', 'add', '-q', '--detach', invalid, self.start_head)
        self.git('worktree', 'add', '-q', '--detach', str(replacement), self.start_head)

        common = review_scope.repo_identity(str(self.work))['path']
        found = review_scope.worktrees(common)
        self.assertCountEqual(
            [os.fsencode(folder) for folder, head in found if head == self.start_head],
            [os.fsencode(self.start), invalid, os.fsencode(replacement)],
        )

    def test_worktrees_refuses_failed_or_incomplete_git_output(self):
        args = ('worktree', 'list', '--porcelain', '-z')
        complete = f'worktree /work/main\0HEAD {self.start_head}\0\0'.encode()
        duplicate_head = f'worktree /work/main\0HEAD {self.start_head}\0HEAD {self.start_head}\0\0'.encode()
        incomplete = (b'', complete[:-2], complete[:-1], complete + b'worktree /work/sibling\0',
                      complete + b'\0', complete + b'HEAD bad\0\0', duplicate_head)
        results = [None, subprocess.CompletedProcess(args, 1, complete, b''),
                   subprocess.CompletedProcess(args, 0, complete, b'warning')]
        results.extend(subprocess.CompletedProcess(args, 0, output, b'') for output in incomplete)
        for result in results:
            with self.subTest(result=result):
                with patch.object(review_scope, 'git_result', return_value=result) as git_result:
                    self.assertIsNone(review_scope.worktrees('/work/main/.git'))
                    git_result.assert_called_once_with('/work/main/.git', *args)

    def line(self, **fields):
        return (json.dumps({'event': 'check', 'via': 'commit-msg', 'source': 'claude', 'session': SESSION,
                            'at': 101, **self.work_check, **fields}) + '\n').encode()

    def replace_worktree(self, folder, *, during_move=None):
        head = self.git('rev-parse', 'HEAD', cwd=folder)
        self.git('worktree', 'move', str(folder), str(folder.with_name(folder.name + '-moved')))
        if during_move is not None:
            during_move()
        self.git('worktree', 'add', '-qb', folder.name.replace(' ', '-') + '-replacement', str(folder), 'main')
        self.assertNotEqual(self.git('rev-parse', 'HEAD', cwd=folder), head)

    def record_gate_check(self, **fields):
        self.log.write_bytes(self.line(**fields))

    def replace_outer_checkout(self, outer, nested, *, nested_repo=False):
        outer.rename(outer.with_name(outer.name + '-moved'))
        self.git('init', '-q', str(outer))
        self.git('commit', '-qm', 'Replacement outer', '--allow-empty', cwd=outer)
        (nested / 'subdir').mkdir(parents=True)
        if nested_repo:
            self.git('init', '-q', str(nested))
            self.git('commit', '-qm', 'Replacement nested', '--allow-empty', cwd=nested)

    def tool_line(self, **fields):
        return (json.dumps({'event': 'landed', 'session': SESSION, 'at': 102, 'count': 1, 'landed': 'missing',
                            'folder': str(self.work), 'commit': self.git('rev-parse', 'HEAD', cwd=self.work),
                            'git_dir': self.work_check['git_dir'], **fields}) + '\n').encode()

    def remove_commit_msg_hook(self):
        (self.start / '.git' / 'hooks' / 'commit-msg').unlink()

    def tool_commit(self, command, at, *, cwd=None):
        cwd = str(cwd or self.start)
        data = {'hook_event_name': 'PreToolUse', 'tool_name': 'Bash', 'session_id': SESSION, 'cwd': cwd,
                'tool_use_id': f'tool-{at}', 'tool_input': {'command': command}}
        with (patch.object(server.commit_gate, '_project', return_value=(None, True)),
              own_time(server.commit_gate, time=lambda: at)):
            self.assertEqual(server.commit_gate.hook(data), '')
        subprocess.run(command, shell=True, check=True, cwd=cwd, capture_output=True,
                       env={**os.environ, 'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.invalid',
                            'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.invalid'})
        with own_time(server.commit_gate, time=lambda: at + 1):
            self.assertEqual(server.commit_gate.hook(dict(data, hook_event_name='PostToolUse')), '')
        row = json.loads(self.log.read_bytes().splitlines()[-1])
        self.assertEqual((row['event'], row['id'], row['count']), ('landed', data['tool_use_id'], 1))
        return row

    def rotation_marker(self, at, **fields):
        return (json.dumps({'at': at, 'event': 'rotated', **fields}) + '\n').encode()

    def helper_state(self, *lineage):
        self.entry['owner_pid'] = 42
        path = server.paths.CACHE / 'hooks' / (HELPER_SESSION + '.json')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'session_id': HELPER_SESSION, 'lineage': lineage}))
        return path

    def hooked_git(self, *args, cwd):
        """Git with the installed Tether hooks, as a tab of SESSION runs it."""
        env = {**os.environ, 'TETHER_COMMIT_GATE_LOG': str(self.log), 'CLAUDECODE': '1',
               'CLAUDE_CODE_SESSION_ID': SESSION}
        return subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                               '-c', 'commit.gpgsign=false', *args],
                              cwd=cwd, env=env, capture_output=True, check=True, text=True).stdout.strip()

    def recorded_rows(self):
        return server.review_gate_records()[0]['claude', SESSION]

    def test_hooks_record_each_landing_so_no_reflog_is_needed(self):
        self.entry['process_start'] = '1234'
        other = self.start.parent / 'side'
        self.git('worktree', 'add', '-qb', 'side', str(other))
        for args in (('commit', '-qm', 'Plain', '--allow-empty'), ('commit', '-qm', 'Amended', '--amend', '--allow-empty'),
                     ('merge', '-q', '--no-ff', '-m', 'Merge side', 'side')):
            with self.subTest(args=args):
                if args[0] == 'merge':
                    self.git('commit', '-qm', 'Side', '--allow-empty', cwd=other)
                self.hooked_git(*args, cwd=self.work)
                self.assertEqual(self.recorded_rows()[0]['commit'], self.git('rev-parse', 'HEAD', cwd=self.work))
        self.git('reflog', 'expire', '--expire=all', '--all', cwd=self.work)
        with patch.object(server.commit_gate, 'record_landed') as prove:
            self.assertEqual(server._review_target(self.entry)[0], str(self.work))
            prove.assert_not_called()

    def test_removed_worktree_of_a_recorded_landing_yields_only_to_a_folder_that_holds_the_commit(self):
        self.hooked_git('commit', '-qm', 'Landed', '--allow-empty', cwd=self.work)
        self.git('worktree', 'remove', str(self.work))
        follow_up = {**self.entry, 'review_after': 100, 'review_folder': str(self.work)}
        for entry in (self.entry, follow_up):
            target = server._review_target(entry)[0]  # not merged: the work would be hidden
            self.assertIsInstance(target, review_links.ScopeUnconfirmed)
        self.git('merge', '-q', 'work')
        for entry in (self.entry, follow_up):
            self.assertEqual(server._review_target(entry)[0], str(self.start))

    def test_moved_or_unreadable_worktree_of_a_recorded_landing_holds(self):
        self.hooked_git('commit', '-qm', 'Landed', '--allow-empty', cwd=self.work)
        self.git('merge', '-q', 'work')
        lstat = os.lstat

        def unreadable(path, *args, **kwargs):
            if os.fspath(path) == str(self.work):
                raise PermissionError(path)
            return lstat(path, *args, **kwargs)

        with (patch.object(server.commit_gate, 'cached_git_dir_matches', return_value=False),
              patch.object(server.os, 'lstat', unreadable)):
            self.assertIsInstance(server._review_target(self.entry)[0], review_links.ScopeUnconfirmed)
        self.git('worktree', 'move', str(self.work), str(self.work) + ' moved')
        self.assertIsInstance(server._review_target(self.entry)[0], review_links.ScopeUnconfirmed)

    def test_landing_hooks_report_refusals_and_uninstall_errors(self):
        hooks = self.start / '.git' / 'hooks'
        (hooks / 'post-merge').write_text('#!/bin/sh\n')
        message = server.commit_gate.install_hook(str(self.start))
        self.assertIn("'' '' '' '' post-commit || true", message)
        self.assertIn('post-commit hook', message)
        (hooks / f'post-commit.tether-old.{os.getpid()}').write_text('')
        with self.assertRaises(server.commit_gate.GateError):
            server.commit_gate.install_hook(str(self.start), uninstall=True)

    def test_commit_without_a_commit_msg_row_binds_through_its_landing_record(self):
        """B1857: cherry-pick, a plain rebase and commit --no-verify run only the post-commit hook."""
        self.git('checkout', '-qb', 'side')
        self.git('commit', '-qm', 'Side', '--allow-empty')
        self.git('checkout', '-q', 'main')
        self.git('commit', '-qm', 'Main', '--allow-empty')
        follow_up = {**self.entry, 'review_after': 100, 'review_folder': str(self.start)}
        for args in (('commit', '-qm', 'No row', '--no-verify', '--allow-empty'),
                     ('cherry-pick', '--allow-empty', 'side'), ('rebase', '-q', 'main')):
            self.log.write_bytes(b'')
            self.hooked_git(*args, cwd=self.work)
            rows = [json.loads(line) for line in self.log.read_text().splitlines()]
            self.assertEqual({row['event'] for row in rows}, {'commit'})
            head = self.git('rev-parse', 'HEAD', cwd=self.work)
            for agent in server.REVIEW_GATE_AGENTS:
                self.log.write_text(''.join(json.dumps({**row, 'source': agent}) + '\n' for row in rows))
                for entry in ({**self.entry, 'agent': agent}, {**follow_up, 'agent': agent}):
                    with self.subTest(args=args, agent=agent, follow_up='review_after' in entry):
                        self.assertEqual(server.review_folder(entry), str(self.work))
                        self.assertEqual(server.review_scope_of(entry)['commit'], head)
                        # Another conversation, and a commit before the last request, bind nothing.
                        self.assertEqual(server.review_folder({**entry, 'thread': HELPER_SESSION}), str(self.start))
                late = {**follow_up, 'agent': agent, 'review_after': rows[-1]['at'] + 1}
                self.assertEqual(server.review_folder(late), str(self.start))

    def test_landing_record_without_a_conversation_binds_nothing(self):
        """B1857: a deploy merge in the main checkout, or a record from an older gate."""
        self.hooked_git('commit', '-qm', 'Landed', '--no-verify', '--allow-empty', cwd=self.work)
        self.hooked_git('merge', '-q', '--ff-only', 'work', cwd=self.start)
        rows = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual([(row['folder'], row.get('session')) for row in rows],
                         [(str(self.work), SESSION), (str(self.start), None)])
        self.assertEqual(server.review_folder(self.entry), str(self.work))
        for fields in ({'session': None}, {'source': 'terminal'}, {'commit': 'x'}, {'tree': None}, {'git_dir': None}):
            with self.subTest(fields=fields):
                self.log.write_text(json.dumps({**rows[0], **fields}) + '\n')
                self.assertEqual(server.review_gate_records()[0], {})

    def test_tool_commits_bind_review_to_the_worktree_root_and_back_to_start(self):
        self.remove_commit_msg_hook()
        subdir = self.work / 'subdir'
        subdir.mkdir()
        self.git('config', 'commit.gpgsign', 'false')
        work = shlex.quote(str(self.work))
        for at, (prefix, cwd, folder) in enumerate((
                (f'cd {work} && git', self.start, self.work),
                (f'git -C {work}', self.start, self.work),
                ('git', subdir, self.work),
                ('git', self.start, self.start),
        ), start=101):
            with self.subTest(prefix=prefix, cwd=cwd):
                row = self.tool_commit(f'{prefix} commit --allow-empty -qm "Work {at}"', at, cwd=cwd)
                head = self.git('rev-parse', 'HEAD', cwd=folder)
                identity = self.work_check['git_dir'] if folder == self.work else self.start_check['git_dir']
                self.assertEqual((row['folder'], row['git_dir'], row['commit']), (str(folder), identity, head))
                with patch.object(server.commit_gate, 'record_landed') as record_landed:
                    self.assertEqual(server._review_target(self.entry)[0], str(folder))
                    self.assertEqual(server.review_folder(self.entry), str(folder))
                    self.assertEqual(server.review_commit(self.entry), head)
                    record_landed.assert_not_called()

    def test_hooked_repo_writes_no_binding_and_commit_msg_rows_still_decide(self):
        # B688 review 1: the landed row must not change a result in a repository where the hook writes rows.
        self.git('config', 'commit.gpgsign', 'false')
        work = shlex.quote(str(self.work))
        # --no-verify keeps the hook from running, so the call is not deferred to it and writes a landed row.
        row = self.tool_commit(f'cd {work} && git commit --no-verify --allow-empty -qm Hooked', 102)
        self.assertTrue(server.commit_gate.hook_writes_rows(str(self.work)))
        self.assertFalse({'folder', 'git_dir', 'commit'} & row.keys())
        self.log.write_bytes(self.line() + (json.dumps(row) + '\n').encode())
        self.assertEqual(server.review_folder(self.entry), str(self.work))
        self.git('worktree', 'remove', '--force', str(self.work))
        self.assert_unconfirmed_target()

    def test_landed_row_has_no_binding_when_git_cannot_tell_about_the_hook(self):
        self.remove_commit_msg_hook()
        self.git('config', 'commit.gpgsign', 'false')
        with patch.object(server.commit_gate, 'hook_writes_rows', return_value=None):
            row = self.tool_commit(f'git -C {shlex.quote(str(self.work))} commit --allow-empty -qm Unknown', 102)
        self.assertFalse({'folder', 'git_dir', 'commit'} & row.keys())
        self.assert_unconfirmed_target('unplaced')  # B978: not the start folder

    def test_command_that_turns_its_folder_into_a_worktree_binds_the_new_worktree(self):
        # B688 review 1: PreToolUse saw the folder inside the main checkout; the commit landed in a new worktree.
        self.remove_commit_msg_hook()
        self.git('config', 'commit.gpgsign', 'false')
        self.tool_commit(f'git -C {shlex.quote(str(self.work))} commit --allow-empty -qm Real', 101)
        self.assertEqual(server.review_folder(self.entry), str(self.work))
        inner = self.start / 'wt' / 'x'
        inner.mkdir(parents=True)
        row = self.tool_commit(f'cd {shlex.quote(str(inner))} && git worktree add -q . -b feat && '
                               'git commit --allow-empty -qm Inner', 103)
        # B978: the command holds the message, so the commit binds to the worktree that it landed in.
        self.assertEqual(row['folder'], str(inner))
        self.assertEqual(server.review_folder(self.entry), str(inner))

    def unhooked(self):
        self.remove_commit_msg_hook()
        self.git('config', 'commit.gpgsign', 'false')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.invalid')

    def run_call(self, command, at, *, meanwhile=None, printed=True, **post):
        """One Bash call of SESSION. `meanwhile` runs between its two hooks, as another process does."""
        data = {'hook_event_name': 'PreToolUse', 'tool_name': 'Bash', 'session_id': SESSION, 'cwd': str(self.start),
                'tool_use_id': f'tool-{at}', 'tool_input': {'command': command}}
        with (patch.object(server.commit_gate, '_project', return_value=(None, True)),
              own_time(server.commit_gate, time=lambda: at)):
            self.assertEqual(server.commit_gate.hook(data), '')
        if meanwhile:
            meanwhile()
        done = subprocess.run(['bash', '-c', command], cwd=self.start, capture_output=True, text=True)
        output = done.stdout + done.stderr if printed else ''
        event = ({'hook_event_name': 'PostToolUseFailure', 'error': f'Exit code {done.returncode}\n{output}'}
                 if done.returncode else
                 {'hook_event_name': 'PostToolUse', 'tool_response': {'stdout': output, 'stderr': '', **post}})
        with own_time(server.commit_gate, time=lambda: at + 1):
            self.assertEqual(server.commit_gate.hook({**data, **event}), '')
        rows = [json.loads(line) for line in self.log.read_bytes().splitlines()]
        return next((row for row in rows if row['event'] == 'landed' and row.get('id') == f'tool-{at}'), None)

    def test_commit_in_a_folder_the_command_text_does_not_show_binds_its_worktree(self):
        """B978: a subshell, a variable and a worktree that the same command adds. Quiet or not."""
        self.unhooked()
        work = shlex.quote(str(self.work))
        shapes = (('(cd {} && git commit --allow-empty {} "Subshell")', self.work),
                  ('W={}; cd "$W" && git commit --allow-empty {} "Variable"', self.work),
                  ('git worktree add -q ../fresh{n} -b fresh{n} && cd ../fresh{n} && '
                   'git commit --allow-empty {1} "Fresh"', self.start.parent / 'fresh{n}'))
        at = 200
        for number, option in enumerate(('-m', '-qm')):
            for command, folder in shapes:
                with self.subTest(command=command, option=option):
                    at += 10
                    folder = Path(str(folder).format(n=number))
                    command = (command.format(work, option, n=number) if '{1}' in command
                               else command.format(work, option))
                    row = self.run_call(command, at)
                    self.assertEqual((row['folder'], row['commit']),
                                     (str(folder), self.git('rev-parse', 'HEAD', cwd=folder)))
                    self.assertEqual(server.review_scope_of(self.entry)['folder'], str(folder))
                    # Work in the start folder moves the target away again before the next shape.
                    self.run_call('git commit --allow-empty -qm "Back"', at + 5)
                    self.assertEqual(server.review_folder(self.entry), str(self.start))

    def test_commit_of_another_process_is_not_taken_as_this_call_s_commit(self):
        """B978: the other commit lands between the two hooks of our call."""
        self.unhooked()
        self.git('commit', '-qm', 'Base', '--allow-empty', cwd=self.work)
        work = shlex.quote(str(self.work))

        def other():
            self.git('commit', '-qm', 'Theirs', '--allow-empty', cwd=self.work)
        for number, (command, unplaced) in enumerate((
                # Git says that our call committed nothing.
                (f'cd {work} && git commit -m "Ours"', None), (f'W={work}; cd "$W" && git commit -m "Ours"', None),
                # Our call failed, and nothing says if its commit landed first.
                (f'cd {work} && git commit -qm "Ours" --bad-option', True),
                (f'W={work}; cd "$W" && git commit -qm "Ours" --bad-option', True),
                # The shell hides the failure.
                (f'cd {work} && git commit -qm "Ours" --bad-option || true', True),
                (f'cd {work} && git commit -q -F /missing || true', True),
                # Our quiet call names no message, so neither commit is proven.
                (f'W={work}; cd "$W" && git commit -q --allow-empty -F "$MESSAGE" || true', True))):
            with self.subTest(command=command):
                row = self.run_call(command, 200 + 10 * number, meanwhile=other) or {}
                self.assertNotIn('folder', row)
                self.assertEqual(row.get('unplaced'), unplaced)
                target = server._review_target(self.entry)[0]
                if unplaced:
                    self.assertEqual(target.reason, 'unplaced')
                else:
                    self.assertEqual(target, str(self.start))
        # When both land, ours decides.
        fresh = self.start.parent / 'ours'
        self.git('worktree', 'add', '-qb', 'ours', str(fresh))
        row = self.run_call(f'W={shlex.quote(str(fresh))}; cd "$W" && git commit --allow-empty -qm "Ours"', 300,
                            meanwhile=other)
        self.assertEqual(row['folder'], str(fresh))

    def test_proven_commit_binds_when_another_process_commits_after_it(self):
        self.unhooked()
        work = shlex.quote(str(self.work))
        # The second commit stands for another process: the call shows neither its message nor its hash.
        row = self.run_call(f'cd {work} && git commit --allow-empty -qm "Ours" && '
                            'echo VGhlaXJz | base64 -d | git commit --allow-empty -qF -', 200)
        self.assertEqual((row['folder'], row['commit']),
                         (str(self.work), self.git('rev-parse', 'HEAD~1', cwd=self.work)))

    def test_call_that_can_have_committed_somewhere_else_is_unplaced(self):
        self.unhooked()
        elsewhere = self.start.parent / 'elsewhere'
        self.git('init', '-q', str(elsewhere))
        for config in (('user.name', 'Test'), ('user.email', 'test@example.invalid')):
            self.git('config', *config, cwd=elsewhere)
        row = self.run_call(f'W={shlex.quote(str(elsewhere))}; cd "$W" && git commit --allow-empty -qm "Ours"', 200)
        self.assertIs(row['unplaced'], True)
        self.assert_unconfirmed_target('unplaced')
        # The worker names a commit: the log then holds its worktree.
        found = {'commit': self.git('rev-parse', 'HEAD', cwd=self.work), 'folder': str(self.work),
                 'git_dir': self.work_check['git_dir']}
        server.commit_gate.place_commit(SESSION, found, now=210)
        self.assertEqual(server.review_scope_of(self.entry)['folder'], str(self.work))
        # A command that moved to the background can commit later.
        row = self.run_call('git commit -qm "Later" || true', 220, printed=False, backgroundTaskId='b1')
        self.assertIs(row['unplaced'], True)

    def test_amend_that_names_the_folder_places_a_commit_in_another_repository(self):
        """B1895: the notice for a named hash that Tether cannot find asks for this command."""
        self.unhooked()
        elsewhere = self.start.parent / 'elsewhere'
        self.git('init', '-q', str(elsewhere))
        for config in (('user.name', 'Test'), ('user.email', 'test@example.invalid')):
            self.git('config', *config, cwd=elsewhere)
        path = shlex.quote(str(elsewhere))
        # An earlier date: an amend in the same second would give the same hash.
        self.run_call(f'export GIT_COMMITTER_DATE="1700000000 +0000"; W={path}; cd "$W" && '
                      'git commit --allow-empty -qm "Ours"', 200)
        self.assert_unconfirmed_target('unplaced')
        self.run_call(f'git -C {path} commit --amend --no-edit --allow-empty', 210)
        target = server.review_scope_of(self.entry)
        self.assertEqual((target['folder'], target['commit']),
                         (str(elsewhere), self.git('rev-parse', 'HEAD', cwd=elsewhere)))

    def test_folder_that_the_command_makes_a_repository_is_unplaced(self):
        """B978: the folder is known, and it is outside Git when the call starts."""
        self.unhooked()
        new = self.start.parent / 'new'
        new.mkdir()
        row = self.run_call(f'cd {shlex.quote(str(new))} && git init -q && git -c user.name=T -c user.email=t@e.invalid '
                            'commit --allow-empty -qm "Init"', 200)
        self.assertIs(row['unplaced'], True)
        self.assert_unconfirmed_target('unplaced')

    def test_tab_in_a_hooked_repository_that_commits_in_another_one_is_unplaced(self):
        elsewhere = self.start.parent / 'elsewhere'
        self.git('init', '-q', str(elsewhere))
        for number, option in enumerate(('-m', '-qm')):
            with self.subTest(option=option):
                row = self.run_call(f'W={shlex.quote(str(elsewhere))}; cd "$W" && git -c user.name=T '
                                    f'-c user.email=t@e.invalid commit --allow-empty {option} "Other"', 200 + 10 * number)
                self.assertIs(row['unplaced'], True)
                self.assert_unconfirmed_target('unplaced')

    def test_failed_call_in_a_hooked_repository_ignores_another_process(self):
        def other():
            self.git('-c', 'core.hooksPath=/dev/null', '-c', 'user.name=T', '-c', 'user.email=t@e.invalid', '-c',
                     'commit.gpgsign=false', 'commit', '-qm', 'Theirs', '--allow-empty', cwd=self.work)
        command = f'W={shlex.quote(str(self.work))}; cd "$W" && git commit -q --allow-empty -F /missing'
        self.assertIsNone(self.run_call(command, 200, meanwhile=other))

    def test_newest_eligible_row_wins_across_both_hook_kinds(self):
        self.git('config', 'extensions.worktreeConfig', 'true')
        self.git('config', '--worktree', 'core.hooksPath', os.devnull, cwd=self.work)
        self.log.write_bytes(self.line(**self.start_check) + self.tool_line())
        self.assertEqual(server.review_folder(self.entry), str(self.work))
        with self.log.open('ab') as stream:
            stream.write(self.line(at=103, **self.start_check))
        self.assertEqual(server.review_folder(self.entry), str(self.start))

    def test_tool_row_binds_without_a_git_call(self):
        self.remove_commit_msg_hook()
        self.log.write_bytes(self.tool_line())
        with patch.object(server.commit_gate, '_git') as git, patch.object(server.review_scope, 'head', return_value='x'):
            self.assertEqual(server.review_folder(self.entry), str(self.work))
            git.assert_not_called()

    def test_tool_row_holds_when_the_worktree_is_replaced(self):
        self.remove_commit_msg_hook()
        self.log.write_bytes(self.tool_line())
        self.assertEqual(server.review_folder(self.entry), str(self.work))
        # Keep the old Git directory so its inode cannot be reused by the replacement.
        self.git('worktree', 'move', str(self.work), str(self.work.parent / 'moved'))
        self.git('worktree', 'add', '-qb', 'replacement', str(self.work), 'work')
        self.assert_unconfirmed_target()

    def test_tool_row_falls_back_when_the_worktree_is_removed(self):
        self.remove_commit_msg_hook()
        self.log.write_bytes(self.tool_line())
        self.assertEqual(server.review_folder(self.entry), str(self.work))
        self.git('worktree', 'remove', str(self.work))
        self.assertEqual(server.review_folder(self.entry), str(self.start))

    def test_tool_row_missing_then_replaced_keeps_its_git_directory_identity(self):
        self.remove_commit_msg_hook()
        self.log.write_bytes(self.tool_line())
        self.git('worktree', 'move', str(self.work), str(self.work.parent / 'moved'))

        def replace_then_find_folder(_):
            self.git('worktree', 'add', '-qb', 'replacement', str(self.work), 'work')
            return str(self.work)

        with patch.object(server, 'agent_folder', side_effect=replace_then_find_folder):
            self.assertIsNone(server.review_scope_of(self.entry))

    def test_old_and_malformed_tool_rows_are_ignored(self):
        self.remove_commit_msg_hook()
        old = b'{"event":"landed","count":1,"landed":"verified","at":102,"session":"' + SESSION.encode() + b'"}\n'
        for fields in ({'count': True}, {'count': 0}, {'count': 1.0}, {'landed': 'no-commit'},
                       {'folder': 'relative'}, {'folder': str(self.work) + '\0'}, {'commit': 'not a hash'},
                       {'commit': 1}, {'git_dir': {'path': 'gitdir'}}, {'session': 'not a UUID'}, {'at': float('inf')},
                       {'at': 0}, {'at': '102'}, {'event': 'check', 'via': 'landed'}):
            with self.subTest(fields=fields):
                self.log.write_bytes(old + self.tool_line(**fields))
                self.assertEqual(server.review_gate_records()[0], {})
                self.assertEqual(server.review_folder(self.entry), str(self.start))

    def test_tool_row_respects_threshold_and_rotation_horizon(self):
        self.remove_commit_msg_hook()
        self.log.write_bytes(self.tool_line(at=99) + self.tool_line(at=100))
        self.assertEqual(server.review_folder(self.entry), str(self.start))
        self.log.write_bytes(self.rotation_marker(200))
        self.rotated.write_bytes(self.rotation_marker(150) + self.tool_line(at=149))
        self.assertEqual(server.review_folder(self.entry), str(self.start))
        with self.rotated.open('ab') as stream:
            stream.write(self.tool_line(at=150))
        self.assertEqual(server.review_folder(self.entry), str(self.work))

    def test_shared_tool_row_binds_to_the_same_claude_session(self):
        self.remove_commit_msg_hook()
        self.log.write_bytes(self.tool_line(shared=True))
        self.assertEqual(server.review_folder(self.entry), str(self.work))
        self.assertEqual(server.review_folder({**self.entry, 'agent': 'codex'}), str(self.start))

    def test_tool_row_binds_to_the_helpers_owner_at_landing_time(self):
        self.remove_commit_msg_hook()
        self.entry['agent'] = 'codex'
        self.helper_state({'at': 101, 'chain': [[43, '2345'], [42, '1234']]},
                          {'at': 103, 'chain': [[43, '2345'], [99, '1234']]})
        self.log.write_bytes(self.tool_line(session=HELPER_SESSION))
        self.assertEqual(server.review_folder(self.entry), str(self.work))
        self.log.write_bytes(self.tool_line(at=104, session=HELPER_SESSION))
        self.assertEqual(server.review_folder(self.entry), str(self.start))

    def test_claude_review_binds_to_codex_helper_worktree(self):
        self.helper_state({'at': 100, 'chain': [[43, '2345'], [42, '1234']]})
        self.log.write_bytes(self.line(source='codex', session=HELPER_SESSION))
        self.assertEqual(server.review_folder(self.entry), str(self.work))

    def test_codex_review_binds_to_claude_helper_worktree(self):
        self.entry['agent'] = 'codex'
        self.helper_state({'at': 101, 'chain': [[45, '3456'], [44, '2345'], [42, '1234']]})
        self.log.write_bytes(self.line(session=HELPER_SESSION))
        self.assertEqual(server.review_folder(self.entry), str(self.work))

    def test_unrelated_helper_does_not_move_review(self):
        self.log.write_bytes(self.line(source='codex', session=HELPER_SESSION))
        for pair in ([99, '1234'], [42, '4321']):
            with self.subTest(pair=pair):
                self.helper_state({'at': 100, 'chain': [pair]})
                self.assertEqual(server.review_folder(self.entry), str(self.start))

    def test_missing_or_invalid_helper_state_falls_back(self):
        path = self.helper_state({'at': 100, 'chain': [[42, '1234']]})
        self.log.write_bytes(self.line(source='codex', session=HELPER_SESSION))
        valid = json.loads(path.read_text())
        path.unlink()
        self.assertEqual(server.review_folder(self.entry), str(self.start))
        for data in ('{', json.dumps({**valid, 'session_id': SESSION}),
                     json.dumps({**valid, 'lineage': [{'at': 102, 'chain': [[42, '1234']]}]}),
                     json.dumps({**valid, 'lineage': [{'at': '100', 'chain': [[42, '1234']]}]})):
            with self.subTest(data=data):
                path.write_text(data)
                self.assertEqual(server.review_folder(self.entry), str(self.start))

    def test_newest_landed_row_wins_across_worker_and_helper(self):
        self.helper_state({'at': 100, 'chain': [[42, '1234']]})
        self.log.write_bytes(self.line(at=101, **self.start_check)
                             + self.line(at=102, source='codex', session=HELPER_SESSION))
        self.assertEqual(server.review_folder(self.entry), str(self.work))
        with self.log.open('ab') as stream:
            stream.write(self.line(at=103, **self.start_check))
        self.assertEqual(server.review_folder(self.entry), str(self.start))

    def test_pending_helper_commit_holds_review(self):
        self.helper_state({'at': 100, 'chain': [[42, '1234']]})
        self.log.write_bytes(self.line(at=101, **self.start_check) + self.line(
            at=102, source='codex', session=HELPER_SESSION, **self.gate_fields(self.work, 'Pending helper commit')))
        with patch.object(server.commit_gate, '_hook_git_alive', return_value=True):
            self.assert_unconfirmed_target()

    def test_helper_row_uses_ancestry_at_commit_time(self):
        worker = {'at': 100, 'chain': [[42, '1234']]}
        other = {'at': 102, 'chain': [[99, '1234']]}
        self.log.write_bytes(self.line(source='codex', session=HELPER_SESSION))
        path = self.helper_state(worker, other)
        self.assertEqual(server.review_folder(self.entry), str(self.work))
        info = path.stat()
        self.helper_state({**other, 'at': 100}, {**worker, 'at': 102})
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
        self.assertEqual(server.review_folder(self.entry), str(self.start))

    def test_helper_state_is_cached_and_read_only_for_recent_rows(self):
        path = self.helper_state({'at': 100, 'chain': [[42, '1234']]})
        self.log.write_bytes(self.line(at=100, source='codex', session=HELPER_SESSION))
        with patch('server.open', wraps=open, create=True) as opened:
            self.assertEqual(server.review_folder(self.entry), str(self.start))
            self.assertFalse(any(call.args[0] == path for call in opened.call_args_list))
            with self.log.open('ab') as stream:
                stream.write(self.line(at=101, source='codex', session=HELPER_SESSION))
            for _ in range(2):
                self.assertEqual(server.review_folder(self.entry), str(self.work))
            self.assertEqual(sum(call.args[0] == path for call in opened.call_args_list), 1)
            info = path.stat()
            self.helper_state({'at': 100, 'chain': [[42, '4321']]})
            self.assertEqual(path.stat().st_size, info.st_size)
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
            self.assertEqual(server.review_folder(self.entry), str(self.start))
            self.assertEqual(sum(call.args[0] == path for call in opened.call_args_list), 2)

    def test_missing_or_invalid_worker_process_identity_uses_own_rows(self):
        self.helper_state({'at': 100, 'chain': [[42, '1234']]})
        self.log.write_bytes(self.line(at=101, **self.start_check)
                             + self.line(at=102, source='codex', session=HELPER_SESSION))
        for fields in ({'owner_pid': None}, {'owner_pid': '42'}, {'owner_pid': 42.0},
                       {'process_start': None}, {'process_start': 'invalid'}):
            with self.subTest(fields=fields):
                entry = {**self.entry, 'review_after': 100, 'review_folder': str(self.work), **fields}
                self.assertEqual(server.review_folder(entry), str(self.start))

    def test_aborted_new_request_uses_older_landed_worktree(self):
        self.entry['agent'] = 'codex'
        self.log.write_bytes(self.line(source='codex') + self.line(source='codex', at=102,
                                                                  **self.gate_fields(self.start)))
        self.assertEqual(server.review_folder(self.entry), str(self.work))

    def test_aborted_follow_up_uses_older_landed_worktree(self):
        entry = {**self.entry, 'review_after': 100, 'review_folder': str(self.start)}
        self.log.write_bytes(self.line() + self.line(at=102, **self.gate_fields(self.start)))
        self.assertEqual(server.review_folder(entry), str(self.work))
        self.assertEqual(server.review_folder({**entry, 'review_after': 101}), str(self.start))

    def test_confirmed_landing_survives_restart_and_reflog_rewrite(self):
        self.log.write_bytes(self.line())
        row, = server.review_gate_records()[0]['claude', SESSION]
        self.assertEqual(server._review_target(self.entry)[0], str(self.work))
        self.assertEqual(json.loads(self.landed_file.read_bytes()), {row['cache_key'].hex(): True})
        self.assertEqual(self.landed_file.stat().st_mode & 0o777, 0o600)

        self.git('reflog', 'expire', '--expire=never', '--all', cwd=self.work)
        live = self.reflog_position(self.work)
        self.assertNotEqual(live['ino'], row['reflog']['ino'])
        self.assertIsNone(server.commit_gate.record_landed(row))

        before = self.landed_file.stat()
        with (patch.object(server, 'REVIEW_GATE_LANDED', None),
              patch.object(server.commit_gate, 'record_landed', wraps=server.commit_gate.record_landed) as prove):
            self.assertEqual(server._review_target(self.entry)[0], str(self.work))
            prove.assert_not_called()
        after = self.landed_file.stat()
        self.assertEqual((after.st_ino, after.st_mtime_ns), (before.st_ino, before.st_mtime_ns))

    def test_invalid_landing_cache_loads_empty_once_without_rewriting(self):
        self.landed_file.parent.mkdir(exist_ok=True)
        self.log.write_bytes(self.line())
        row, = server.review_gate_records()[0]['claude', SESSION]
        for contents in (b'{broken', b'[]', b'\xff', b' ' * (server.REVIEW_GATE_LANDED_BYTES + 1)):
            with self.subTest(contents=contents[:10]):
                self.landed_file.write_bytes(contents)
                with (patch.object(server, 'REVIEW_GATE_LANDED', None),
                      patch.object(server.commit_gate, 'record_landed', return_value=None) as prove):
                    self.assertIsInstance(server._review_target(self.entry)[0], review_links.ScopeUnconfirmed)
                    self.assertEqual(server.REVIEW_GATE_LANDED, {})
                    self.assertEqual(self.landed_file.read_bytes(), contents)
                    self.landed_file.write_text(json.dumps({row['cache_key'].hex(): True}))
                    self.assertIsInstance(server._review_target(self.entry)[0], review_links.ScopeUnconfirmed)
                    self.assertEqual(prove.call_count, 2)

    def test_landing_cache_loads_only_true_sha256_keys_and_ignores_unreadable_files(self):
        self.landed_file.parent.mkdir(exist_ok=True)
        self.assertEqual(server._read_review_gate_landed(), {})
        self.landed_file.mkdir()
        self.assertEqual(server._read_review_gate_landed(), {})
        self.landed_file.rmdir()
        os.mkfifo(self.landed_file)
        self.assertEqual(server._read_review_gate_landed(), {})
        self.landed_file.unlink()
        self.landed_file.write_text(json.dumps({'a' * 64: True, 'b' * 64: False, 'c' * 64: 1,
                                               'g' * 64: True, 'd' * 63: True}))
        self.assertEqual(server._read_review_gate_landed(), {bytes.fromhex('a' * 64): True})
        with patch('builtins.open', side_effect=PermissionError):
            self.assertEqual(server._read_review_gate_landed(), {})

    def test_landing_cache_evicts_the_oldest_key_and_keeps_confirmation_when_replace_fails(self):
        self.log.write_bytes(self.line())
        row, = server.review_gate_records()[0]['claude', SESSION]
        keys = [hashlib.sha256(bytes([i])).digest() for i in range(4)]
        with (patch.object(server, 'REVIEW_GATE_LANDED_MAX', 2),
              patch.object(server.commit_gate, 'record_landed', return_value=True)):
            for key in keys[:-1]:
                self.assertIs(server._review_gate_landed(dict(row, cache_key=key), deadline=float('inf')), True)
            original = self.landed_file.read_bytes()
            with patch.object(server.os, 'replace', side_effect=PermissionError):
                self.assertIs(server._review_gate_landed(dict(row, cache_key=keys[-1]), deadline=float('inf')), True)
        self.assertEqual(list(server.REVIEW_GATE_LANDED), keys[-2:])
        self.assertEqual(list(json.loads(original)), [key.hex() for key in keys[1:-1]])
        self.assertEqual(self.landed_file.read_bytes(), original)
        self.assertEqual(list(self.landed_file.parent.glob(self.landed_file.name + '.*')), [])

    def test_aborted_amend_binds_only_after_it_lands(self):
        self.log.write_bytes(self.line(**self.start_check)
                             + self.line(at=102, **self.gate_fields(self.work, 'Amended work')))
        self.assertEqual(server.review_folder(self.entry), str(self.start))
        self.git('commit', '--amend', '--allow-empty', '-qm', 'Amended work', cwd=self.work)
        self.assertEqual(server.review_folder(self.entry), str(self.work))
        with patch.object(server.commit_gate, 'record_landed', wraps=server.commit_gate.record_landed) as landed:
            self.assertEqual(server.review_folder(self.entry), str(self.work))
            landed.assert_not_called()

    def assert_unconfirmed_target(self, reason=None):
        follow_up = {**self.entry, 'review_after': 100, 'review_folder': str(self.start)}
        for entry in (self.entry, follow_up):
            with self.subTest(follow_up='review_after' in entry):
                self.assertIsNone(server.review_folder(entry))
                self.assertIsNone(server.review_location(entry))  # B524: no identity for a held request
                self.assertIsNone(server.review_commit(entry))
                for light in (False, True):
                    target = server.review_scope_of(entry, light=light)
                    self.assertIsInstance(target, review_links.ScopeUnconfirmed)
                    self.assertEqual(target.reason, reason)

    def test_switch_to_same_tree_after_aborted_amend_holds_review(self):
        older = self.work.parent / 'older'
        self.git('worktree', 'add', '-qb', 'older', str(older))
        older_check = self.gate_fields(older, 'Older landed commit')
        self.git('commit', '--allow-empty', '-qm', 'Older landed commit', cwd=older)
        self.log.write_bytes(self.line(**older_check))
        head = self.git('rev-parse', 'HEAD', cwd=self.work)
        tree = self.git('write-tree', cwd=self.work)
        self.git('branch', 'same-head', cwd=self.work)
        other_head = self.git('commit-tree', tree, '-p', head, '-m', 'Same tree at another commit', cwd=self.work)
        self.git('branch', 'same-tree', other_head, cwd=self.work)
        hooks, env = self.review_gate_hook('exit 1\n')
        for branch, expected_head in (('same-head', head), ('same-tree', other_head)):
            with self.subTest(branch=branch):
                self.git('switch', '-q', 'work', cwd=self.work)
                with self.assertRaises(subprocess.CalledProcessError) as aborted:
                    self.git('-c', f'core.hooksPath={hooks}', 'commit', '--amend', '--allow-empty', '-qm',
                             'Aborted message-only amend', cwd=self.work, env=env)
                self.assertEqual(aborted.exception.returncode, 1)
                self.assertEqual(self.git('rev-parse', 'HEAD', cwd=self.work), head)
                self.git('switch', '-q', branch, cwd=self.work)
                self.assertEqual(self.git('rev-parse', 'HEAD', cwd=self.work), expected_head)
                self.assertEqual(self.git('rev-parse', 'HEAD^{tree}', cwd=self.work), tree)
                row = server.review_gate_records()[0]['claude', SESSION][0]
                self.assertEqual(row['folder'], str(self.work))
                self.assertEqual(row['head'], head)
                self.assertIsNone(server.commit_gate.record_landed(row))
                self.assert_unconfirmed_target()

    def test_replacement_worktree_holds_review_with_warm_and_cold_cache(self):
        self.log.write_bytes(self.line())
        row, = server.review_gate_records()[0]['claude', SESSION]
        deadline = time.monotonic() + 60
        self.assertIs(server._review_gate_landed(row, deadline=deadline), True)
        self.replace_worktree(self.work)
        # Git kept the original metadata directory intact. Stat alone still finds the old inode.
        identity = self.work_check['git_dir']
        self.assertEqual(Path(identity['path']).stat().st_ino, identity['ino'])
        with patch.object(server.commit_gate, '_git', wraps=server.commit_gate._git) as git:
            self.assertIsNone(server._review_gate_landed(row, deadline=deadline))
            self.assert_unconfirmed_target()
            git.assert_not_called()
        with (patch.object(server, 'REVIEW_GATE_LANDED', None),
              patch.object(server.commit_gate, 'record_landed', wraps=server.commit_gate.record_landed) as prove):
            self.assertIsNone(server._review_gate_landed(row, deadline=deadline))
            self.assert_unconfirmed_target()
            prove.assert_not_called()

    def test_scope_rejects_replacement_during_first_read(self):
        read = review_scope.fingerprint
        follow_up = {**self.entry, 'review_after': 100, 'review_folder': str(self.start)}
        for warm in (False, True):
            for entry in (self.entry, follow_up):
                for light in (False, True):
                    with self.subTest(warm=warm, follow_up=entry is follow_up, light=light):
                        name = f'work-{warm}-{entry is follow_up}-{light}'
                        folder = self.work.parent / name
                        self.git('worktree', 'add', '-qb', name, str(folder), 'work')
                        check = self.gate_fields(folder, 'Landed change')
                        self.git('commit', '-qm', 'Landed change', '--allow-empty', cwd=folder)
                        self.log.write_bytes(self.line(**check))

                        def replace_then_read(path):
                            self.assertEqual(path, str(folder))
                            self.replace_worktree(folder)
                            return read(path)

                        with patch.object(server, 'REVIEW_GATE_LANDED', {}) as landed:
                            if warm:
                                self.assertEqual(server.review_folder(entry), str(folder))
                                row, = server.review_gate_records()[0]['claude', SESSION]
                                self.assertIn(row['cache_key'], landed)
                            with patch.object(review_scope, 'fingerprint', side_effect=replace_then_read):
                                self.assertIsNone(server.review_scope_of(entry, light=light))

    def test_failed_row_head_read_keeps_row_identity_for_the_fallback(self):
        read_head = review_scope.head
        for kind in ('worktree', 'subdir', 'symlink'):
            for lookup in (server._review_target, server.review_scope_of):
                # Each lookup gets its own worktree so it crosses a real move and add.
                with self.subTest(fallback=kind, lookup=lookup.__name__):
                    name = f'{kind}-{lookup.__name__}'
                    folder = self.work.parent / name
                    self.git('worktree', 'add', '-qb', name, str(folder), 'work')
                    check = self.gate_fields(folder, 'Landed change')
                    self.git('commit', '-qm', 'Landed change', '--allow-empty', cwd=folder)
                    self.log.write_bytes(self.line(**check))
                    row_key = server.commit_gate.git_dir_key(check['git_dir'])
                    subdir = folder / 'subdir'
                    subdir.mkdir()
                    alias = folder.with_name(f'{name}-alias')
                    alias.symlink_to(folder, target_is_directory=True)
                    fallback = {'worktree': folder, 'subdir': subdir, 'symlink': alias}[kind]
                    entry = {**self.entry, 'cwd': str(fallback)}
                    gap_reads = []

                    def head(path):
                        if path != str(folder) or gap_reads:
                            return read_head(path)
                        self.replace_worktree(folder, during_move=lambda: gap_reads.append(read_head(path)))
                        subdir.mkdir()
                        return gap_reads[0]

                    with patch.object(review_scope, 'head', side_effect=head):
                        found = lookup(entry)
                    self.assertEqual(gap_reads, [None])
                    replacement_key = server.commit_gate.live_git_dir_key(str(fallback))
                    self.assertIsNotNone(replacement_key)
                    self.assertNotEqual(replacement_key, row_key)
                    if lookup is server._review_target:
                        resolved_folder, resolved_key = found
                        self.assertEqual(resolved_folder, str(fallback))
                        self.assertEqual(resolved_key, row_key)
                    else:
                        self.assertIsNone(found)

    def test_failed_row_head_read_outside_fallback_keeps_path_scope(self):
        for name, fallback in (('sibling', self.work), ('parent', self.start)):
            with self.subTest(fallback=fallback):
                folder = self.start / name
                self.git('worktree', 'add', '-qb', name, str(folder))
                check = self.gate_fields(folder, 'Nested change')
                self.git('commit', '-qm', 'Nested change', '--allow-empty', cwd=folder)
                self.log.write_bytes(self.line(**check))
                entry = {**self.entry, 'cwd': str(fallback)}

                def move_then_read(path, read_head):
                    self.git('worktree', 'move', path, str(self.work.parent / (name + '-moved')))
                    return read_head(path)

                with self.failed_row_head_read(folder, read_first=move_then_read):
                    scope = server.review_scope_of(entry)
                self.assertIsNotNone(scope)
                self.assertEqual(scope['commit'], self.git('rev-parse', 'HEAD', cwd=fallback))

    def test_failed_row_head_read_keeps_nested_checkout_scope(self):
        outer = self.work.parent / 'outer'
        self.git('init', '-q', str(outer))
        check = self.gate_fields(outer, 'Outer change', unborn=True)
        self.git('commit', '-qm', 'Outer change', '--allow-empty', cwd=outer)
        self.log.write_bytes(self.line(**check))
        independent = outer / 'independent'
        linked = outer / 'linked'
        self.git('init', '-q', str(independent))
        self.git('worktree', 'add', '-qb', 'nested-linked', str(linked))

        for checkout in (independent, linked):
            self.git('commit', '-qm', 'Nested change', '--allow-empty', cwd=checkout)
            expected_head = self.git('rev-parse', 'HEAD', cwd=checkout)
            subdir = checkout / 'subdir'
            subdir.mkdir()
            for fallback in (checkout, subdir):
                with self.subTest(fallback=fallback.relative_to(outer)):
                    entry = {**self.entry, 'cwd': str(fallback)}
                    with self.failed_row_head_read(outer, simulate=True):
                        resolved_folder, resolved_key = server._review_target(entry)
                    with self.failed_row_head_read(outer, simulate=True):
                        scope = server.review_scope_of(entry)
                    self.assertIsNotNone(scope)
                    self.assertEqual(scope['commit'], expected_head)
                    key = server.commit_gate.live_git_dir_key(str(fallback))
                    self.assertIsNotNone(key)
                    self.assertEqual(resolved_folder, str(fallback))
                    self.assertEqual(resolved_key, key)
                    self.assertEqual(scope['git_dir'], dict(zip(('path', 'dev', 'ino'), key)))

    def test_failed_row_head_read_pins_row_identity_when_top_level_unreadable(self):
        read_checkout = server.commit_gate.live_checkout
        for kind in ('root', 'subdir'):
            for lookup in (server._review_target, server.review_scope_of):
                with self.subTest(fallback=kind, lookup=lookup.__name__):
                    name = f'top-gap-{kind}-{lookup.__name__}'
                    folder = self.work.parent / name
                    self.git('worktree', 'add', '-qb', name, str(folder), 'work')
                    check = self.gate_fields(folder, 'Landed change')
                    self.git('commit', '-qm', 'Landed change', '--allow-empty', cwd=folder)
                    self.log.write_bytes(self.line(**check))
                    row_key = server.commit_gate.git_dir_key(check['git_dir'])
                    subdir = folder / 'subdir'
                    subdir.mkdir()
                    fallback = folder if kind == 'root' else subdir
                    entry = {**self.entry, 'cwd': str(fallback)}
                    fallback_path = str(fallback.resolve())
                    gap_reads = []

                    def checkout(path):
                        if path != fallback_path or gap_reads:
                            return read_checkout(path)

                        def read_in_gap():
                            gap_reads.append(read_checkout(path))
                            self.assertIsNone(gap_reads[0])

                        self.replace_worktree(folder, during_move=read_in_gap)
                        subdir.mkdir()
                        return gap_reads[0]

                    with (self.failed_row_head_read(folder, simulate=True),
                          patch.object(server.commit_gate, 'live_checkout', side_effect=checkout)):
                        found = lookup(entry)
                    self.assertEqual(gap_reads, [None])
                    replacement_key = server.commit_gate.live_git_dir_key(str(fallback))
                    self.assertIsNotNone(replacement_key)
                    self.assertNotEqual(replacement_key, row_key)
                    if lookup is server._review_target:
                        resolved_folder, resolved_key = found
                        self.assertEqual(resolved_folder, str(fallback))
                        self.assertEqual(resolved_key, row_key)
                    else:
                        self.assertIsNone(found)

    def test_failed_row_head_read_keeps_commit_of_intact_worktree(self):
        self.log.write_bytes(self.line())
        subdir = self.work / 'subdir'
        subdir.mkdir()
        alias = self.work.with_name('work-alias')
        alias.symlink_to(self.work, target_is_directory=True)
        expected_head = self.git('rev-parse', 'HEAD', cwd=self.work)

        for fallback in (self.work, subdir, alias):
            with self.subTest(fallback=fallback.relative_to(self.work.parent)):
                entry = {**self.entry, 'cwd': str(fallback)}
                with self.failed_row_head_read(self.work, simulate=True):
                    scope = server.review_scope_of(entry)
                self.assertIsNotNone(scope)
                self.assertEqual(scope['commit'], expected_head)
                self.assertEqual(scope['git_dir'], self.work_check['git_dir'])

    def test_unreadable_top_level_outside_row_keeps_path_scope(self):
        self.log.write_bytes(self.line())
        with patch.object(server.commit_gate, 'live_checkout', return_value=None):
            with self.failed_row_head_read(self.work, simulate=True):
                _, resolved_key = server._review_target(self.entry)
            with self.failed_row_head_read(self.work, simulate=True):
                scope = server.review_scope_of(self.entry)
        self.assertIsNone(resolved_key)
        self.assertIsNotNone(scope)
        self.assertEqual(scope['commit'], self.start_head)
        key = server.commit_gate.live_git_dir_key(str(self.start))
        self.assertIsNotNone(key)
        self.assertEqual(scope['git_dir'], dict(zip(('path', 'dev', 'ino'), key)))

    def test_failed_row_head_read_pins_row_identity_when_git_resolves_a_parent(self):
        read_checkout = server.commit_gate.live_checkout
        for kind, replace in (('linked', False), ('linked', True), ('independent', False)):
            for fallback_kind in ('root', 'subdir'):
                for lookup in (server._review_target, server.review_scope_of):
                    with self.subTest(kind=kind, replace=replace, fallback=fallback_kind, lookup=lookup.__name__):
                        name = f'parent-{kind}-{replace}-{fallback_kind}-{lookup.__name__}'
                        folder = self.start / name
                        moved = self.work.parent / name
                        if kind == 'linked':
                            self.git('worktree', 'add', '-qb', name, str(folder))
                        else:
                            self.git('init', '-q', str(folder))
                            self.git('commit', '-qm', 'Row start', '--allow-empty', cwd=folder)
                        check = self.gate_fields(folder, 'Nested change')
                        self.git('commit', '-qm', 'Nested change', '--allow-empty', cwd=folder)
                        self.log.write_bytes(self.line(**check))
                        row_key = server.commit_gate.git_dir_key(check['git_dir'])
                        fallback = folder if fallback_kind == 'root' else folder / 'subdir'
                        entry = {**self.entry, 'cwd': str(fallback)}

                        def move_then_read(path, read_head):
                            if kind == 'linked':
                                self.git('worktree', 'move', str(folder), str(moved))
                            else:
                                folder.rename(moved)
                            result = read_head(path)
                            self.assertIsNone(result)
                            fallback.mkdir(parents=True)
                            return result

                        def checkout(path):
                            found = read_checkout(path)
                            self.assertIsNotNone(found)
                            self.assertEqual(found[0], str(self.start.resolve()))
                            if replace:
                                if fallback != folder:
                                    fallback.rmdir()
                                self.git('worktree', 'add', '-qb', name + '-replacement', str(folder), 'main')
                                fallback.mkdir(exist_ok=True)
                            return found

                        with (self.failed_row_head_read(folder, read_first=move_then_read),
                              patch.object(server.commit_gate, 'live_checkout', side_effect=checkout) as live):
                            result = lookup(entry)
                        live.assert_called_once_with(str(fallback.resolve()))
                        self.assertIsNotNone(row_key)
                        if lookup is server._review_target:
                            resolved_folder, resolved_key = result
                            self.assertEqual(resolved_folder, str(fallback))
                            self.assertEqual(resolved_key, row_key)
                        else:
                            self.assertIsNone(result)

    def test_failed_row_head_read_carries_nested_identity_through_scope_read(self):
        read_checkout = server.commit_gate.live_checkout
        cases = (
            ('independent', 'plain'), ('subdir', 'plain'), ('linked', 'plain'),
            ('independent', 'intact'), ('independent', 'repo'),
        )
        for kind, replacement in cases:
            with self.subTest(fallback=kind, replacement=replacement):
                name = f'stale-{kind}-{replacement}'
                outer, nested, _ = self.nested_gate_row(name, linked=kind == 'linked')
                fallback = nested / 'subdir' if kind == 'subdir' else nested
                expected_head = self.git('rev-parse', 'HEAD', cwd=nested)
                entry = {**self.entry, 'cwd': str(fallback)}

                def checkout(path):
                    found = read_checkout(path)
                    self.assertIsNotNone(found)
                    self.assertEqual(found[0], str(nested.resolve()))
                    self.assertIsNotNone(found[1])
                    if replacement != 'intact':
                        self.replace_outer_checkout(outer, nested, nested_repo=replacement == 'repo')
                        self.assertNotEqual(self.git('rev-parse', 'HEAD', cwd=fallback), expected_head)
                        self.assertNotEqual(server.commit_gate.live_git_dir_key(path), found[1])
                    return found

                with (self.failed_row_head_read(outer, simulate=True),
                      patch.object(server.commit_gate, 'live_checkout', side_effect=checkout) as live):
                    scope = server.review_scope_of(entry)
                live.assert_called_once_with(str(fallback.resolve()))
                if replacement == 'intact':
                    self.assertIsNotNone(scope)
                    self.assertEqual(scope['commit'], expected_head)
                else:
                    self.assertIsNone(scope)

    def test_failed_row_head_read_pins_row_when_nested_identity_unreadable(self):
        read_git = server.commit_gate._git
        for linked in (False, True):
            for lookup in (server._review_target, server.review_scope_of):
                with self.subTest(linked=linked, lookup=lookup.__name__):
                    outer, nested, row_key = self.nested_gate_row(f'stat-{linked}-{lookup.__name__}', linked=linked)
                    old_git_dir = Path(self.git('rev-parse', '--absolute-git-dir', cwd=nested))
                    entry = {**self.entry, 'cwd': str(nested)}
                    gap_reads = []

                    def git(folder, *args, **kwargs):
                        result = read_git(folder, *args, **kwargs)
                        if '--show-toplevel' in args and not gap_reads:
                            self.assertIsNotNone(result)
                            self.assertEqual(result.returncode, 0)
                            gap_reads.append(os.fsdecode(result.stdout).splitlines()[0])
                            self.replace_outer_checkout(outer, nested)
                            self.assertFalse(old_git_dir.exists())
                        return result

                    with self.failed_row_head_read(outer, simulate=True), patch.object(server.commit_gate, '_git', side_effect=git):
                        result = lookup(entry)
                    self.assertEqual(gap_reads, [str(nested.resolve())])
                    self.assertIsNotNone(row_key)
                    if lookup is server._review_target:
                        resolved_folder, resolved_key = result
                        self.assertEqual(resolved_folder, str(nested))
                        self.assertEqual(resolved_key, row_key)
                    else:
                        self.assertIsNone(result)

    def test_failed_row_head_read_pins_row_when_repository_appears_after_move(self):
        cases = (('linked', 'sub'), ('plain', 'sub'), ('linked', 'sub/deep'), ('independent', 'sub'))
        for replacement, relative in cases:
            for lookup in (server._review_target, server.review_scope_of):
                with self.subTest(replacement=replacement, fallback=relative, lookup=lookup.__name__):
                    name = f'appears-{replacement}-{relative.replace("/", "-")}-{lookup.__name__}'
                    linked = replacement != 'independent'
                    folder = (self.start if linked else self.work.parent) / name
                    moved = self.work.parent / (name + '-moved')
                    if linked:
                        self.git('worktree', 'add', '-qb', name, str(folder))
                    else:
                        self.git('init', '-q', str(folder))
                        self.git('commit', '-qm', 'Row start', '--allow-empty', cwd=folder)
                    check = self.gate_fields(folder, 'Row change')
                    self.git('commit', '-qm', 'Row change', '--allow-empty', cwd=folder)
                    (folder / 'sub' / 'deep').mkdir(parents=True)
                    self.log.write_bytes(self.line(**check))
                    row_key = server.commit_gate.git_dir_key(check['git_dir'])
                    nested = folder / 'sub'
                    fallback = folder / relative
                    entry = {**self.entry, 'cwd': str(fallback)}

                    def move_then_read(path, read_head):
                        if linked:
                            self.git('worktree', 'move', path, str(moved))
                        else:
                            folder.rename(moved)
                        result = read_head(path)
                        self.assertIsNone(result)
                        if replacement == 'linked':
                            self.git('worktree', 'add', '-qb', name + '-replacement', path, 'main')
                        elif replacement == 'independent':
                            self.git('init', '-q', path)
                            self.git('commit', '-qm', 'Replacement row', '--allow-empty', cwd=folder)
                        else:
                            folder.mkdir()
                        if replacement != 'plain':
                            replacement_key = server.commit_gate.live_git_dir_key(path)
                            self.assertIsNotNone(replacement_key)
                            self.assertNotEqual(replacement_key[2], row_key[2])
                        (nested / 'deep').mkdir(parents=True)
                        self.git('init', '-q', str(nested))
                        self.git('commit', '-qm', 'New nested change', '--allow-empty', cwd=nested)
                        found = server.commit_gate.live_checkout(str(nested))
                        self.assertIsNotNone(found)
                        self.assertEqual(found[0], str(nested.resolve()))
                        self.assertIsNotNone(found[1])
                        self.assertNotEqual(found[1][2], row_key[2])
                        return result

                    with self.failed_row_head_read(folder, read_first=move_then_read):
                        result = lookup(entry)
                    if lookup is server._review_target:
                        resolved_folder, resolved_key = result
                        self.assertEqual(resolved_folder, str(fallback))
                        self.assertEqual(resolved_key, row_key)
                    else:
                        self.assertIsNone(result)

    def test_failed_row_head_read_pins_row_when_outer_swaps_after_pre_read(self):
        read_entries = server.commit_gate.checkout_entries
        for subdir in (False, True):
            for lookup in (server._review_target, server.review_scope_of):
                with self.subTest(subdir=subdir, lookup=lookup.__name__):
                    outer, nested, row_key = self.nested_gate_row(f'pre-row-{subdir}-{lookup.__name__}')
                    old_nested_key = server.commit_gate.live_git_dir_key(str(nested))
                    self.assertIsNotNone(old_nested_key)
                    fallback = nested / 'subdir' if subdir else nested
                    pre_reads = []

                    def swap_then_read(path, root):
                        if not pre_reads:
                            self.replace_outer_checkout(outer, nested, nested_repo=True)
                        found = read_entries(path, root)
                        pre_reads.append(found)
                        return found

                    with (self.failed_row_head_read(outer, simulate=True),
                          patch.object(server.commit_gate, 'checkout_entries', side_effect=swap_then_read) as before):
                        result = lookup({**self.entry, 'cwd': str(fallback)})
                    self.assertEqual(before.call_args_list, [call(str(fallback), str(outer)),
                                                            call(str(fallback), str(nested))])
                    replacement_key = server.commit_gate.live_git_dir_key(str(outer))
                    self.assertIsNotNone(replacement_key)
                    self.assertNotEqual(replacement_key[2], row_key[2])
                    found = server.commit_gate.live_checkout(str(fallback))
                    self.assertIsNotNone(found)
                    self.assertEqual(found[0], str(nested.resolve()))
                    self.assertIsNotNone(found[1])
                    self.assertNotEqual(found[1][2], old_nested_key[2])
                    self.assertEqual(pre_reads, [{str(nested): ('dir', found[1], ('HEAD', 'objects', 'refs'))}, {}])
                    if lookup is server._review_target:
                        resolved_folder, resolved_key = result
                        self.assertEqual(resolved_folder, str(fallback))
                        self.assertEqual(resolved_key, row_key)
                    else:
                        self.assertIsNone(result)

    @contextmanager
    def change_nested_checkout_at_git_read(self, nested, change, *, after_git=False):
        read_git = server.commit_gate._git
        reads = []

        def git(folder, *args, **kwargs):
            if '--show-toplevel' not in args or reads:
                return read_git(folder, *args, **kwargs)
            reads.append(folder)
            if not after_git:
                change()
            result = read_git(folder, *args, **kwargs)
            self.assertIsNotNone(result)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(os.fsdecode(result.stdout).splitlines()[0], str(nested.resolve()))
            if after_git:
                change()
            return result

        with patch.object(server.commit_gate, '_git', side_effect=git):
            yield
        self.assertEqual(len(reads), 1)

    def check_nested_checkout_swap(self, *, after_git, cases):
        for linked, subdir in cases:
            for lookup in (server._review_target, server.review_scope_of):
                with self.subTest(linked=linked, subdir=subdir, lookup=lookup.__name__):
                    name = f'nested-swap-{after_git}-{linked}-{subdir}-{lookup.__name__}'
                    outer, nested, row_key = self.nested_gate_row(name, linked=linked)
                    old_key = server.commit_gate.live_git_dir_key(str(nested))
                    self.assertIsNotNone(old_key)
                    fallback = nested / 'subdir' if subdir else nested

                    def replace_nested():
                        if linked:
                            # Hold the old directory open so its inode cannot be reused on re-add.
                            old_directory = os.open(old_key[0], os.O_RDONLY | os.O_DIRECTORY)
                            try:
                                self.git('worktree', 'remove', '--force', str(nested), cwd=outer)
                                self.git('worktree', 'add', '-q', str(nested), name, cwd=outer)
                            finally:
                                os.close(old_directory)
                        else:
                            nested.rename(outer / 'moved-nested')
                            self.git('init', '-q', str(nested))
                        self.git('commit', '-qm', 'Replacement nested', '--allow-empty', cwd=nested)
                        (nested / 'subdir').mkdir()
                        new_key = server.commit_gate.live_git_dir_key(str(nested))
                        self.assertIsNotNone(new_key)
                        self.assertEqual(new_key[0], old_key[0])
                        self.assertNotEqual(new_key[2], old_key[2])
                        self.assertEqual(server.commit_gate.live_git_dir_key(str(outer)), row_key)

                    with (self.failed_row_head_read(outer, simulate=True),
                          self.change_nested_checkout_at_git_read(nested, replace_nested, after_git=after_git)):
                        result = lookup({**self.entry, 'cwd': str(fallback)})
                    if lookup is server._review_target:
                        resolved_folder, resolved_key = result
                        self.assertEqual(resolved_folder, str(fallback))
                        self.assertEqual(resolved_key, row_key)
                    else:
                        self.assertIsNone(result)

    def test_failed_row_head_read_pins_row_when_nested_checkout_swaps_after_git(self):
        self.check_nested_checkout_swap(after_git=True, cases=((False, False), (True, False), (False, True)))

    def test_failed_row_head_read_pins_row_when_nested_checkout_swaps_before_git(self):
        self.check_nested_checkout_swap(after_git=False, cases=((False, False), (True, False)))

    def test_failed_row_head_read_pins_row_when_gitfile_repoints(self):
        outer, nested, row_key = self.nested_gate_row('repoint', linked=True)
        old_key = server.commit_gate.live_git_dir_key(str(nested))
        self.assertIsNotNone(old_key)

        def repoint_gitfile():
            git_dir = Path(old_key[0])
            renamed = git_dir.rename(git_dir.with_name('renamed'))
            (nested / '.git').write_text(f'gitdir: {renamed}\n', encoding='utf-8')
            self.assertEqual(server.commit_gate.live_git_dir_key(str(nested)), (str(renamed), *old_key[1:]))
            self.assertEqual(server.commit_gate.live_git_dir_key(str(outer)), row_key)

        with self.failed_row_head_read(outer, simulate=True), self.change_nested_checkout_at_git_read(nested, repoint_gitfile):
            resolved_folder, resolved_key = server._review_target({**self.entry, 'cwd': str(nested)})
        self.assertEqual(resolved_folder, str(nested))
        self.assertEqual(resolved_key, row_key)

    def use_relative_gitfile(self, outer, nested):
        git_dir = outer / '.git' / 'modules' / nested.name
        git_dir.parent.mkdir()
        (nested / '.git').rename(git_dir)
        target = os.path.relpath(git_dir, nested)
        (nested / '.git').write_text(f'gitdir: {target}\n', encoding='utf-8')

    def test_failed_row_head_read_carries_nested_identity_through_real_pre_read(self):
        for kind in ('independent', 'linked', 'relative'):
            outer, nested, _ = self.nested_gate_row(f'pre-read-{kind}', linked=kind == 'linked')
            if kind == 'relative':
                self.use_relative_gitfile(outer, nested)
            fallbacks = [nested, nested / 'subdir']
            if kind == 'independent':
                alias = self.work.parent / 'nested-alias'
                alias.symlink_to(nested, target_is_directory=True)
                fallbacks.append(alias)
            expected_head = self.git('rev-parse', 'HEAD', cwd=nested)
            for fallback in fallbacks:
                with self.subTest(kind=kind, fallback=fallback.name):
                    entry = {**self.entry, 'cwd': str(fallback)}
                    key = server.commit_gate.live_git_dir_key(str(fallback))
                    self.assertIsNotNone(key)
                    with self.failed_row_head_read(outer, simulate=True):
                        _, resolved_key = server._review_target(entry)
                    with self.failed_row_head_read(outer, simulate=True):
                        scope = server.review_scope_of(entry)
                    self.assertEqual(resolved_key, key)
                    self.assertIsNotNone(scope)
                    self.assertEqual(scope['commit'], expected_head)
                    self.assertEqual(scope['git_dir'], dict(zip(('path', 'dev', 'ino'), key)))

    def test_failed_row_head_read_pins_row_when_entry_swaps_after_its_read(self):
        gate = server.commit_gate
        read_entry = gate._read_git_entry
        fstat = os.fstat
        for relative, timing in (('.', 'entry'), ('subdir', 'entry'), ('subdir', 'fd')):
            for lookup in (server._review_target, server.review_scope_of):
                with self.subTest(fallback=relative, timing=timing, lookup=lookup.__name__):
                    outer, nested, row_key = self.nested_gate_row(f'entry-swap-{relative}-{timing}-{lookup.__name__}')
                    fallback = nested / relative
                    old_key = gate.live_git_dir_key(str(nested))
                    self.assertIsNotNone(old_key)
                    swaps = []

                    def replace():
                        nested.rename(outer / 'moved-nested')
                        self.git('init', '-q', str(nested))
                        self.git('commit', '-qm', 'Replacement nested', '--allow-empty', cwd=nested)
                        (nested / 'subdir').mkdir()
                        swaps.append(gate.live_git_dir_key(str(nested)))

                    def read_then_swap(dot_git):
                        result = read_entry(dot_git)
                        if dot_git == str(nested / '.git') and not swaps:
                            self.assertEqual(result[1], old_key)
                            replace()
                        return result

                    def fstat_then_swap(fd):
                        info = fstat(fd)
                        if (info.st_dev, info.st_ino) == old_key[1:] and not swaps:
                            replace()
                        return info

                    hook = (patch.object(gate, '_read_git_entry', side_effect=read_then_swap) if timing == 'entry'
                            else patch.object(os, 'fstat', side_effect=fstat_then_swap))
                    with self.failed_row_head_read(outer, simulate=True), hook:
                        result = lookup({**self.entry, 'cwd': str(fallback)})
                    new_key, = swaps
                    self.assertIsNotNone(new_key)
                    self.assertEqual(new_key[0], old_key[0])
                    self.assertNotEqual(new_key[2], old_key[2])
                    self.assertEqual(gate.live_git_dir_key(str(outer)), row_key)
                    if lookup is server._review_target:
                        resolved_folder, resolved_key = result
                        self.assertEqual(resolved_folder, str(fallback))
                        self.assertEqual(resolved_key, row_key)
                    else:
                        self.assertIsNone(result)

    def test_failed_row_head_read_pins_row_when_worktree_swaps_between_gitfile_and_git_dir(self):
        gate = server.commit_gate
        parse_gitfile = gate._parse_gitfile
        for change in ('worktree', 'gitfile', 'target after close'):
            with self.subTest(change=change):
                outer, nested, row_key = self.nested_gate_row(f'between-{change.replace(" ", "-")}', linked=True)
                dot_git = nested / '.git'
                old_file = dot_git.stat()
                old_key = gate.live_git_dir_key(str(nested))
                self.assertIsNotNone(old_key)
                swaps = []

                def parse_then_swap(path, data):
                    target = parse_gitfile(path, data)
                    if path == str(dot_git) and not swaps and change != 'target after close':
                        swaps.append(target)
                        if change == 'worktree':
                            branch = self.git('branch', '--show-current', cwd=nested)
                            old_directory = os.open(old_key[0], os.O_RDONLY | os.O_DIRECTORY)
                            try:
                                self.git('worktree', 'remove', '--force', str(nested), cwd=outer)
                                self.git('worktree', 'prune', cwd=outer)
                                self.git('worktree', 'add', '-q', str(nested), branch, cwd=outer)
                            finally:
                                os.close(old_directory)
                        else:
                            replacement = nested / 'replacement.gitfile'
                            replacement.write_bytes(data)
                            os.replace(replacement, dot_git)
                    return target

                close = os.close

                def close_then_swap(fd):
                    info = os.fstat(fd)
                    close(fd)
                    if (info.st_dev, info.st_ino) == (old_file.st_dev, old_file.st_ino) and not swaps:
                        target = Path(old_key[0])
                        moved = target.rename(target.with_name('moved-target'))
                        shutil.copytree(moved, target)
                        swaps.append(str(target))

                hook = (patch.object(os, 'close', side_effect=close_then_swap) if change == 'target after close'
                        else patch.object(gate, '_parse_gitfile', side_effect=parse_then_swap))
                with self.failed_row_head_read(outer, simulate=True), hook:
                    resolved_folder, resolved_key = server._review_target({**self.entry, 'cwd': str(nested)})
                self.assertEqual(swaps, [old_key[0]])
                new_key = gate.live_git_dir_key(str(nested))
                self.assertIsNotNone(new_key)
                self.assertEqual(new_key[0], old_key[0])
                if change == 'gitfile':
                    self.assertEqual(new_key, old_key)
                else:
                    self.assertNotEqual(new_key[2], old_key[2])
                if change == 'target after close':
                    self.assertEqual(dot_git.stat().st_ino, old_file.st_ino)
                else:
                    self.assertNotEqual(dot_git.stat().st_ino, old_file.st_ino)
                self.assertEqual(gate.live_git_dir_key(str(outer)), row_key)
                self.assertEqual(resolved_folder, str(nested))
                self.assertEqual(resolved_key, row_key)

    def test_failed_row_head_read_pins_row_when_deeper_repository_moves_away_for_git(self):
        read_checkout = server.commit_gate.live_checkout
        for linked in (False, True):
            for lookup in (server._review_target, server.review_scope_of):
                with self.subTest(linked=linked, lookup=lookup.__name__):
                    outer, nested, row_key = self.nested_gate_row(f'deeper-{linked}-{lookup.__name__}')
                    sub = nested / 'sub'
                    if linked:
                        self.git('worktree', 'add', '-qb', 'deeper', str(sub), cwd=nested)
                    else:
                        self.git('init', '-q', str(sub))
                    self.git('commit', '-qm', 'Deeper change', '--allow-empty', cwd=sub)
                    nested_checkout = read_checkout(str(nested))
                    deeper_checkout = read_checkout(str(sub))
                    self.assertIsNotNone(nested_checkout)
                    self.assertIsNotNone(deeper_checkout)
                    self.assertNotEqual(nested_checkout[1][2], deeper_checkout[1][2])
                    dot_git = sub / '.git'
                    away = outer / 'away'

                    def checkout(path):
                        dot_git.rename(away)
                        try:
                            found = read_checkout(path)
                            self.assertEqual(found, nested_checkout)
                            return found
                        finally:
                            away.rename(dot_git)

                    with (self.failed_row_head_read(outer, simulate=True),
                          patch.object(server.commit_gate, 'live_checkout', side_effect=checkout) as live):
                        result = lookup({**self.entry, 'cwd': str(sub)})
                    live.assert_called_once_with(str(sub))
                    self.assertEqual(read_checkout(str(sub)), deeper_checkout)
                    if lookup is server._review_target:
                        resolved_folder, resolved_key = result
                        self.assertEqual(resolved_folder, str(sub))
                        self.assertEqual(resolved_key, row_key)
                    else:
                        self.assertIsNone(result)

    def test_failed_row_head_read_pins_row_when_skipped_entry_changes_after_git(self):
        read_checkout = server.commit_gate.live_checkout
        for change in ('markers', 'inode'):
            with self.subTest(change=change):
                outer, nested, row_key = self.nested_gate_row(f'skipped-{change}')
                sub = nested / 'subdir'
                dot_git = sub / '.git'
                dot_git.mkdir()
                old_inode = dot_git.stat().st_ino
                nested_checkout = read_checkout(str(nested))
                self.assertIsNotNone(nested_checkout)

                def checkout(path):
                    found = read_checkout(path)
                    self.assertEqual(found, nested_checkout)
                    if change == 'markers':
                        (dot_git / 'HEAD').write_text('ref: refs/heads/main\n', encoding='utf-8')
                        (dot_git / 'objects').mkdir()
                        (dot_git / 'refs').mkdir()
                    else:
                        dot_git.rename(outer / 'old-empty-git-dir')
                        dot_git.mkdir()
                    return found

                with (self.failed_row_head_read(outer, simulate=True),
                      patch.object(server.commit_gate, 'live_checkout', side_effect=checkout) as live):
                    resolved_folder, resolved_key = server._review_target({**self.entry, 'cwd': str(sub)})
                live.assert_called_once_with(str(sub))
                if change == 'markers':
                    self.assertEqual(dot_git.stat().st_ino, old_inode)
                    self.assertEqual(read_checkout(str(sub))[0], str(sub))
                else:
                    self.assertNotEqual(dot_git.stat().st_ino, old_inode)
                    self.assertEqual(read_checkout(str(sub)), nested_checkout)
                self.assertEqual(resolved_folder, str(sub))
                self.assertEqual(resolved_key, row_key)

    def test_failed_row_head_read_carries_nested_identity_when_git_skips_the_entry(self):
        ref = 'ref: refs/heads/main\n'
        # Each row describes the HEAD, objects and refs in a hand-built .git directory.
        partial = {
            'empty': (None, False, False),
            'only-head': (ref, False, False),
            'no-head': (None, True, True),
            'head-and-refs': (ref, False, True),
            'head-and-objects': (ref, True, False),
            'invalid-head': ('garbage\n', True, True),
            'short-hex': ('a' * 39, True, True),
            'wrong-ref': ('ref: heads/main\n', True, True),
            'wrong-head-symlink': (None, True, True),
            'directory-head': (None, True, True),
            'no-objects-access': (ref, True, True),
            'no-search-access': (None, False, False),
            'no-access': (None, False, False),
            'missing-commondir': (ref, False, False),
            'detached-head': (None, True, True),
            'ref-without-space': ('ref:refs/heads/main\n', True, True),
            'head-symlink': (None, True, True),
        }
        nested_cases = ('fifo', 'dangling', 'self-loop', 'two-link-loop', 'not-a-directory', 'long-component',
                        'same-git-dir', 'core-worktree')
        outside_cases = ('outside-git-dir', 'absolute-gitfile', 'relative-gitfile', 'gitfile-nul-tail',
                         'gitfile-search-only')
        sub_cases = ('detached-head', 'ref-without-space', 'head-symlink')
        for layout in (*partial, *nested_cases, *outside_cases):
            with self.subTest(layout=layout):
                if layout in ('no-objects-access', 'no-search-access', 'no-access',
                              'gitfile-search-only') and os.geteuid() == 0:
                    self.skipTest('Git permission checks require a non-root user')
                if layout in ('no-access', 'gitfile-search-only') and not hasattr(os, 'O_PATH'):
                    self.skipTest('Reading the identity of an inaccessible directory requires O_PATH')
                outer, nested, _ = self.nested_gate_row(f'skips-{layout}')
                sub = nested / 'subdir'
                dot_git = sub / '.git'
                nested_head = self.git('rev-parse', 'HEAD', cwd=nested)
                expected_dir, expected_head = nested / '.git', nested_head
                if layout in partial:
                    head, objects, refs = partial[layout]
                    dot_git.mkdir()
                    if objects:
                        shutil.copytree(nested / '.git' / 'objects', dot_git / 'objects')
                    if refs:
                        (dot_git / 'refs' / 'heads').mkdir(parents=True)
                        (dot_git / 'refs' / 'heads' / 'main').write_text(nested_head + '\n', encoding='utf-8')
                    if layout == 'detached-head':
                        head = nested_head
                    if head is not None:
                        (dot_git / 'HEAD').write_text(head, encoding='utf-8')
                    if layout == 'wrong-head-symlink':
                        (dot_git / 'HEAD').symlink_to('heads/main')
                    if layout == 'directory-head':
                        (dot_git / 'HEAD').mkdir()
                    if layout == 'head-symlink':
                        (dot_git / 'HEAD').symlink_to('refs/heads/main')
                    if layout == 'no-objects-access':
                        self.addCleanup((dot_git / 'objects').chmod, 0o700)
                        (dot_git / 'objects').chmod(0)
                    if layout == 'no-search-access':
                        self.addCleanup(dot_git.chmod, 0o700)
                        dot_git.chmod(0o444)
                    if layout == 'no-access':
                        self.addCleanup(dot_git.chmod, 0o700)
                        dot_git.chmod(0)
                    if layout == 'missing-commondir':
                        missing = self.work.parent / 'missing'
                        (dot_git / 'commondir').write_text(os.path.relpath(missing, dot_git.resolve()) + '\n',
                                                         encoding='utf-8')
                    if layout in sub_cases:
                        expected_dir = dot_git
                        self.assertEqual(self.git('rev-parse', '--show-toplevel', cwd=sub), str(sub))
                elif layout in outside_cases:
                    outside = self.work.parent / f'outside-{layout}'
                    self.git('init', '-q', str(outside))
                    self.git('commit', '-qm', 'Outside change', '--allow-empty', cwd=outside)
                    expected_dir = outside / '.git'
                    expected_head = self.git('rev-parse', 'HEAD', cwd=outside)
                    if layout == 'outside-git-dir':
                        dot_git.symlink_to(expected_dir, target_is_directory=True)
                    elif layout == 'absolute-gitfile':
                        linked = outside.with_name('outside-linked')
                        self.git('worktree', 'add', '-qb', 'outside-linked', str(linked), cwd=outside)
                        expected_dir = outside / '.git' / 'worktrees' / linked.name
                        dot_git.symlink_to(linked / '.git')
                    elif layout in ('gitfile-nul-tail', 'gitfile-search-only'):
                        # B524 round 13: Git 2.43 reads the gitfile path as a C string (it ends at the first NUL)
                        # and needs only search permission on the Git directory it names.
                        linked = outside.with_name(f'outside-{layout}-linked')
                        self.git('worktree', 'add', '-qb', layout, str(linked), cwd=outside)
                        expected_dir = outside / '.git' / 'worktrees' / linked.name
                        tail = b'\0junk\n' if layout == 'gitfile-nul-tail' else b'\n'
                        dot_git.write_bytes(b'gitdir: ' + os.fsencode(expected_dir) + tail)
                        if layout == 'gitfile-search-only':
                            self.addCleanup(expected_dir.chmod, 0o755)
                            expected_dir.chmod(0o111)
                    else:
                        gitfile = outer / 'relative-gitfile'
                        gitfile.write_text(f'gitdir: {os.path.relpath(expected_dir, sub)}\n', encoding='utf-8')
                        dot_git.symlink_to(gitfile)
                elif layout == 'fifo':
                    os.mkfifo(dot_git)
                elif layout == 'dangling':
                    dot_git.symlink_to(sub / 'missing')
                elif layout == 'self-loop':
                    dot_git.symlink_to('.git')
                elif layout == 'two-link-loop':
                    dot_git.symlink_to('loop')
                    (sub / 'loop').symlink_to('.git')
                elif layout == 'not-a-directory':
                    (sub / 'file').touch()
                    dot_git.symlink_to('file/child')
                elif layout == 'long-component':
                    dot_git.symlink_to('x' * (os.pathconf(sub, 'PC_NAME_MAX') + 1))
                elif layout == 'same-git-dir':
                    dot_git.symlink_to(expected_dir, target_is_directory=True)
                else:
                    self.git('config', 'core.worktree', str(sub), cwd=nested)

                info = expected_dir.stat()
                expected_key = str(expected_dir.resolve()), info.st_dev, info.st_ino
                entry = {**self.entry, 'cwd': str(sub)}
                # Git 2.43 skips symlink loops, ENAMETOOLONG targets and FIFOs during repository discovery; newer
                # Git versions (such as 2.56) refuse them instead. Match the installed Git live, and still verify
                # passed_over/checkout_entries for the Git 2.43 skip path when Git refuses.
                if layout in ('fifo', 'self-loop', 'two-link-loop', 'long-component'):
                    probe = server.commit_gate._git(str(sub), 'rev-parse', '--absolute-git-dir', text=False)
                    if probe is None or probe.returncode != 0:
                        outer_dir = outer / '.git'
                        outer_info = outer_dir.stat()
                        outer_key = str(outer_dir.resolve()), outer_info.st_dev, outer_info.st_ino
                        with self.failed_row_head_read(outer, simulate=True):
                            _, resolved_key = server._review_target(entry)
                            self.assertEqual(resolved_key, outer_key)
                        with self.failed_row_head_read(outer, simulate=True):
                            self.assertIsNone(server.review_scope_of(entry))
                        with self.failed_row_head_read(outer, simulate=True), \
                                patch.object(server.commit_gate, 'live_checkout',
                                             return_value=(str(nested), expected_key)):
                            _, resolved_key = server._review_target(entry)
                            self.assertEqual(resolved_key, expected_key)
                        continue
                if layout in ('no-access', 'missing-commondir', 'gitfile-nul-tail', 'gitfile-search-only',
                              'directory-head', 'self-loop', 'two-link-loop', 'not-a-directory', 'long-component'):
                    self.assertEqual(self.git('rev-parse', '--absolute-git-dir', cwd=sub), str(expected_dir))
                with self.failed_row_head_read(outer, simulate=True):
                    _, resolved_key = server._review_target(entry)
                    self.assertEqual(resolved_key, expected_key)
                with self.failed_row_head_read(outer, simulate=True):
                    scope = server.review_scope_of(entry)
                self.assertIsNotNone(scope)
                self.assertEqual(scope['git_dir'], dict(zip(('path', 'dev', 'ino'), expected_key)))
                self.assertEqual(scope['commit'], expected_head)

    def test_gitfile_entry_read_matches_git_for_each_content_shape(self):
        # B524 round 13: Tether reads a gitfile as Git 2.43 read_gitfile_gently does, and needs only search
        # permission on the Git directory it names.
        linked = self.root / 'linked'
        self.git('worktree', 'add', '-qb', 'linked', str(linked))
        target = Path(self.git('rev-parse', '--absolute-git-dir', cwd=linked))
        path = os.fsencode(target)
        shapes = {
            'plain': b'gitdir: ' + path + b'\n',
            'crlf': b'gitdir: ' + path + b'\r\n',
            'no newline': b'gitdir: ' + path,
            'nul tail': b'gitdir: ' + path + b'\0junk\n',
            'nul tail without newline': b'gitdir: ' + path + b'\0junk',
            'newline before nul': b'gitdir: ' + path + b'\n\0junk',
            'nul first': b'gitdir: \0' + path + b'\n',
            'nul in prefix': b'gitdir:\0 ' + path + b'\n',
            'two newlines': b'gitdir: ' + path + b'\n\n',
            'space after path': b'gitdir: ' + path + b' \n',
        }
        modes = [0o755] + ([0o111, 0o444, 0] if os.geteuid() != 0 and hasattr(os, 'O_PATH') else [])
        for mode in modes:
            for name, data in shapes.items():
                with self.subTest(shape=name, mode=oct(mode)):
                    probe = self.root / f'probe-{name.replace(" ", "-")}-{mode:o}'
                    probe.mkdir()
                    (probe / '.git').write_bytes(data)
                    target.chmod(mode)
                    try:
                        env = {**os.environ, 'GIT_CEILING_DIRECTORIES': str(self.root)}
                        git = subprocess.run(['git', 'rev-parse', '--absolute-git-dir'], cwd=probe, env=env,
                                             capture_output=True, text=True)
                        entry = server.commit_gate._read_git_entry(str(probe / '.git'))
                    finally:
                        target.chmod(0o755)
                    self.assertEqual(entry[0], 'file')
                    if git.returncode == 0:
                        info = target.stat()
                        self.assertEqual(git.stdout.strip(), str(target))
                        self.assertEqual(entry[1], (str(target), info.st_dev, info.st_ino))
                    else:
                        self.assertIsNone(entry[1])

    def test_failed_row_head_read_pins_row_when_path_is_above_git_top(self):
        outer, nested, row_key = self.nested_gate_row('above-top')
        sub = nested / 'subdir'
        self.git('config', 'core.worktree', str(sub), cwd=nested)
        self.assertEqual(self.git('rev-parse', '--show-toplevel', cwd=nested), str(sub))
        self.assertEqual(self.git('rev-parse', '--absolute-git-dir', cwd=nested), str(nested / '.git'))
        entry = {**self.entry, 'cwd': str(nested)}
        with self.failed_row_head_read(outer, simulate=True):
            resolved_folder, resolved_key = server._review_target(entry)
            self.assertEqual(resolved_folder, str(nested))
            self.assertEqual(resolved_key, row_key)
        with self.failed_row_head_read(outer, simulate=True):
            self.assertIsNone(server.review_scope_of(entry))

    def symlink_chain(self, folder, target, count):
        for index in range(1, count + 1):
            link = folder / f'link-{index}'
            link.symlink_to(target)
            target = link
        return target

    def common_dir_layout(self, sub, layout):
        """Build a layout from selfcheck-r8.py and return its common directory path."""
        if layout in ('m1', 'c10', 'c11', 'ci', 'cj', 'ck') and os.geteuid() == 0:
            self.skipTest('Git permission checks require a non-root user')

        dot_git = sub / '.git'
        outer = sub.parent.parent
        fixtures = self.work.parent / f'{outer.name}-common'
        fixtures.mkdir()

        if layout in ('m1', 'c7b', 'cf3', 'cm'):
            self.git('init', '-q', '-b', 'main', str(sub))
            self.git('commit', '-qm', 'Local change', '--allow-empty', cwd=sub)
            if layout == 'm1':
                self.addCleanup(dot_git.chmod, 0o700)
                dot_git.chmod(0o111)
                return dot_git
        else:
            dot_git.mkdir()
            if layout != 'ce2':
                head = 'garbage\n' if layout in ('c12', 'ce') else 'ref: refs/heads/main\n'
                (dot_git / 'HEAD').write_text(head, encoding='utf-8')

        common = fixtures / 'x'
        if layout in ('c14a', 'c14b'):
            real = fixtures / 'real' / 'dotgit'
            real.parent.mkdir()
            dot_git.rename(real)
            dot_git.symlink_to(real, target_is_directory=True)
            repo = real.parent / 'x'
            if layout == 'c14b':
                repo.mkdir()
                outside = fixtures / 'elsewhere'
                self.git('init', '-q', '-b', 'main', str(outside))
                self.git('commit', '-qm', 'Common change', '--allow-empty', cwd=outside)
                (sub / 'x').symlink_to(outside, target_is_directory=True)
            else:
                self.git('init', '-q', '-b', 'main', str(repo))
                self.git('commit', '-qm', 'Common change', '--allow-empty', cwd=repo)
            common = repo / '.git'
        elif layout in ('c4', 'c4r', 'c9', 'c10', 'c12', 'c15', 'c17', 'c19', 'c21',
                        'cc33', 'cc34', 'cf', 'cf2', 'cj', 'cp'):
            self.git('init', '-q', '-b', 'main', str(common))
            self.git('commit', '-qm', 'Common change', '--allow-empty', cwd=common)
            common /= '.git'
        elif layout in ('c3', 'c11', 'c18', 'ci', 'cl', 'ck'):
            if layout == 'ck':
                common = fixtures / 'p' / 'x'
            (common / 'objects').mkdir(parents=True)
            if layout in ('c11', 'ci', 'ck'):
                (common / 'refs').mkdir()
            if layout in ('c18', 'cl'):
                (common / 'refs').touch()
                (common / 'refs').chmod(0o755 if layout == 'cl' else 0o644)
        elif layout in ('c1', 'c2', 'c16', 'cc33m', 'cc34m', 'cn', 'co'):
            common = fixtures / 'missing'

        commondir = dot_git / 'commondir'
        value = str(common)
        if layout in ('c2', 'c4r', 'c14a', 'c14b'):
            value = os.path.relpath(common, dot_git.resolve())
        elif layout in ('c5', 'ca'):
            value = str(fixtures / 'missing' / 'x')
            if layout == 'ca':
                link = fixtures / 'link'
                link.symlink_to(value)
                value = str(link)
        elif layout in ('c6', 'ce'):
            value = ''
        elif layout in ('c7', 'c7b'):
            value = '\n'
        elif layout == 'c8':
            commondir.mkdir()
            return common
        elif layout == 'c9':
            value += '\r\n\r\n'
        elif layout == 'c13':
            (fixtures / 'file').touch()
            value = str(fixtures / 'file' / 'x')
        elif layout in ('c15', 'c16'):
            link = fixtures / 'link'
            link.symlink_to(common)
            value = str(link)
        elif layout in ('c17', 'cn'):
            value += '\0junk'
        elif layout == 'c19':
            value += '/'
        elif layout in ('cb', 'c20', 'cd'):
            value = str(fixtures / 'missing') + {'cb': '/', 'c20': '/..', 'cd': '/.'}[layout]
        elif layout == 'c21':
            (dot_git / 'commondir-real').write_bytes(os.fsencode(value))
            commondir.symlink_to('commondir-real')
            return common
        elif layout in ('c22', 'ce2'):
            commondir.symlink_to('nowhere')
            return common
        elif layout == 'cc':
            (fixtures / 'loop1').symlink_to('loop2')
            (fixtures / 'loop2').symlink_to('loop1')
            value = str(fixtures / 'loop1')
        elif layout in ('cc33', 'cc34', 'cc33m', 'cc34m'):
            value = str(self.symlink_chain(fixtures, common, int(layout[2:4])))
        elif layout == 'cf':
            value += '\n\0junk'
        elif layout == 'cf2':
            value += '\0junk\n'
        elif layout == 'cf3':
            value = '\0' + value
        elif layout == 'ch':
            os.mkfifo(commondir)
            return common
        elif layout == 'cm':
            value = '\r'
        elif layout in ('co', 'cp'):
            value += '\r'

        commondir.write_bytes(os.fsencode(value))
        permissions = {
            'c10': (commondir, 0),
            'c11': (common / 'objects', 0),
            'ci': (common, 0),
            'cj': (common, 0o111),
            'ck': (common.parent, 0),
        }
        if layout in permissions:
            path, mode = permissions[layout]
            self.addCleanup(path.chmod, path.stat().st_mode & 0o777)
            path.chmod(mode)
        return common

    def assert_row_bound_with_git_entry_away(self, outer, nested, row_key):
        gate = server.commit_gate
        read_checkout = gate.live_checkout
        sub = nested / 'subdir'
        dot_git = sub / '.git'
        away = sub / '.git-away'
        info = (nested / '.git').stat()
        nested_key = str((nested / '.git').resolve()), info.st_dev, info.st_ino

        def checkout(path):
            dot_git.rename(away)
            try:
                found = read_checkout(path)
                self.assertEqual(found, (str(nested.resolve()), nested_key))
                return found
            finally:
                away.rename(dot_git)

        entry = {**self.entry, 'cwd': str(sub)}
        for lookup in (server._review_target, server.review_scope_of):
            with (self.failed_row_head_read(outer, simulate=True),
                  patch.object(gate, 'live_checkout', side_effect=checkout) as live):
                result = lookup(entry)
            live.assert_called_once_with(str(sub))
            if lookup is server._review_target:
                resolved_folder, resolved_key = result
                self.assertEqual(resolved_folder, str(sub))
                self.assertEqual(resolved_key, row_key)
            else:
                self.assertIsNone(result)

    @contextmanager
    def avoid_git_with_commondir_fifo(self, sub):
        # Git blocks on a FIFO commondir (probe-r8c.out). Only call it once the entry is away.
        def guard(read):
            def read_unless_blocked(folder, *args, **kwargs):
                if folder == str(sub) and (sub / '.git' / 'commondir').exists():
                    return None
                return read(folder, *args, **kwargs)
            return read_unless_blocked

        with (patch.object(server.commit_gate, '_git', side_effect=guard(server.commit_gate._git)),
              patch.object(review_scope, 'git_result', side_effect=guard(review_scope.git_result))):
            yield

    def test_failed_row_head_read_binds_nested_when_git_rejects_the_common_dir(self):
        gate = server.commit_gate
        for layout in ('c1', 'c2', 'c3', 'c7', 'c11', 'c12', 'c14b', 'c16',
                       'c18', 'cc33m', 'ce', 'ce2', 'cf', 'cn', 'co', 'ci'):
            with self.subTest(layout=layout):
                outer, nested, _ = self.nested_gate_row(f'common-rejected-{layout}')
                sub = nested / 'subdir'
                self.common_dir_layout(sub, layout)
                git_dir = nested / '.git'
                self.assertEqual(self.git('rev-parse', '--absolute-git-dir', cwd=sub), str(git_dir))
                expected_head = self.git('rev-parse', 'HEAD', cwd=nested)
                info = git_dir.stat()
                key = str(git_dir.resolve()), info.st_dev, info.st_ino
                self.assertTrue(gate.passed_over(gate.checkout_entries(str(sub), str(outer))[str(sub)]))
                entry = {**self.entry, 'cwd': str(sub)}
                with self.failed_row_head_read(outer, simulate=True):
                    _, resolved_key = server._review_target(entry)
                    self.assertEqual(resolved_key, key)
                with self.failed_row_head_read(outer, simulate=True):
                    scope = server.review_scope_of(entry)
                self.assertIsNotNone(scope)
                self.assertEqual(scope['git_dir'], dict(zip(('path', 'dev', 'ino'), key)))
                self.assertEqual(scope['commit'], expected_head)

    def test_failed_row_head_read_binds_sub_when_git_uses_the_common_dir(self):
        gate = server.commit_gate
        for layout in ('c4', 'c4r', 'c7b', 'c9', 'c14a', 'c15', 'c17', 'c19', 'c21',
                       'cc33', 'cf2', 'cf3', 'cj', 'cl', 'cm', 'cp', 'm1'):
            with self.subTest(layout=layout):
                if layout == 'm1' and not hasattr(os, 'O_PATH'):
                    self.skipTest('Opening a search-only Git directory requires O_PATH')
                outer, nested, _ = self.nested_gate_row(f'common-used-{layout}')
                sub = nested / 'subdir'
                self.common_dir_layout(sub, layout)
                git_dir = (sub / '.git').resolve()
                self.assertEqual(self.git('rev-parse', '--absolute-git-dir', cwd=sub), str(git_dir))
                info = git_dir.stat()
                key = str(git_dir), info.st_dev, info.st_ino
                self.assertFalse(gate.passed_over(gate.checkout_entries(str(sub), str(outer))[str(sub)]))
                entry = {**self.entry, 'cwd': str(sub)}
                with self.failed_row_head_read(outer, simulate=True):
                    _, resolved_key = server._review_target(entry)
                    self.assertEqual(resolved_key, key)
                if layout != 'cl':
                    expected_head = self.git('rev-parse', '--verify', 'HEAD^{commit}', cwd=sub)
                    with self.failed_row_head_read(outer, simulate=True):
                        scope = server.review_scope_of(entry)
                    self.assertIsNotNone(scope)
                    self.assertEqual(scope['git_dir'], dict(zip(('path', 'dev', 'ino'), key)))
                    self.assertEqual(scope['commit'], expected_head)
                else:
                    # Git discovers the directory with an executable refs file, but it cannot resolve HEAD there.
                    with self.assertRaises(subprocess.CalledProcessError):
                        self.git('rev-parse', '--verify', 'HEAD^{commit}', cwd=sub)

                outer, nested, row_key = self.nested_gate_row(f'common-used-away-{layout}')
                self.common_dir_layout(nested / 'subdir', layout)
                self.assert_row_bound_with_git_entry_away(outer, nested, row_key)

    def test_failed_row_head_read_pins_row_when_git_stops_on_the_commondir(self):
        gate = server.commit_gate
        for layout in ('c5', 'c6', 'c8', 'c10', 'c13', 'c20', 'c22', 'ca', 'cb', 'cc',
                       'cc34', 'cc34m', 'cd', 'ch', 'ck'):
            with self.subTest(layout=layout):
                outer, nested, row_key = self.nested_gate_row(f'common-fatal-{layout}')
                sub = nested / 'subdir'
                self.common_dir_layout(sub, layout)
                if layout != 'ch':
                    with self.assertRaises(subprocess.CalledProcessError):
                        self.git('rev-parse', '--absolute-git-dir', cwd=sub)
                # Git blocks while this commondir FIFO is present. The move-away call still uses real Git.
                git_guard = self.avoid_git_with_commondir_fifo(sub) if layout == 'ch' else nullcontext()
                with git_guard:
                    self.assertFalse(gate.passed_over(gate.checkout_entries(str(sub), str(outer))[str(sub)]))
                    with self.failed_row_head_read(outer, simulate=True):
                        resolved_folder, resolved_key = server._review_target({**self.entry, 'cwd': str(sub)})
                        self.assertEqual(resolved_folder, str(sub))
                        self.assertEqual(resolved_key, row_key)
                    self.assert_row_bound_with_git_entry_away(outer, nested, row_key)

    def test_failed_row_head_read_pins_row_when_common_dir_changes_after_git(self):
        gate = server.commit_gate
        read_checkout = gate.live_checkout
        for change, layout in (('create', 'c1'), ('add-refs', 'c3'), ('replace', 'c3')):
            with self.subTest(change=change):
                for lookup in (server._review_target, server.review_scope_of):
                    outer, nested, row_key = self.nested_gate_row(f'common-changes-{change}-{lookup.__name__}')
                    sub = nested / 'subdir'
                    common = self.common_dir_layout(sub, layout)
                    self.assertEqual(self.git('rev-parse', '--absolute-git-dir', cwd=sub), str(nested / '.git'))
                    nested_checkout = read_checkout(str(nested))
                    self.assertIsNotNone(nested_checkout)

                    def checkout(path):
                        found = read_checkout(path)
                        self.assertEqual(found, nested_checkout)
                        if change == 'create':
                            (common / 'objects').mkdir(parents=True)
                            (common / 'refs').mkdir()
                        elif change == 'add-refs':
                            (common / 'refs').mkdir()
                        else:
                            old_inode = common.stat().st_ino
                            common.rename(common.with_name('x-away'))
                            (common / 'objects').mkdir(parents=True)
                            self.assertNotEqual(common.stat().st_ino, old_inode)
                        return found

                    with (self.failed_row_head_read(outer, simulate=True),
                          patch.object(gate, 'live_checkout', side_effect=checkout) as live):
                        result = lookup({**self.entry, 'cwd': str(sub)})
                    live.assert_called_once_with(str(sub))
                    if lookup is server._review_target:
                        resolved_folder, resolved_key = result
                        self.assertEqual(resolved_folder, str(sub))
                        self.assertEqual(resolved_key, row_key)
                    else:
                        self.assertIsNone(result)

    def assert_git_entry_replacement_pins_row(self, layout, name, operation, *, occurrence=1):
        gate = server.commit_gate
        outer, nested, row_key = self.nested_gate_row(f'race-{layout}-{name}')
        sub = nested / 'subdir'
        root = outer / 'race-data'
        dot_git, names = git_entry_race_layout(root, layout, sub / '.git')
        path = names[name]
        replacement = make_git_entry_replacement(root, name, path)
        before = gate._read_git_entry(str(dot_git))
        self.assertFalse(gate.passed_over(before))
        self.assertEqual(self.git('rev-parse', '--absolute-git-dir', cwd=sub), str(dot_git))

        calls = GitEntryCalls(after_git_call(operation, path, occurrence=occurrence),
                              lambda: swap_git_object(path, replacement))
        row = {'folder': str(outer), 'git_dir': dict(zip(('path', 'dev', 'ino'), row_key))}
        with inject_git_entry_read(dot_git, calls) as snapshots:
            fallback = server._fallback_git_dir(str(sub), row)

        self.assertIsNotNone(calls.injected, 'The replacement point must be reached')
        self.assertEqual(self.git('rev-parse', '--absolute-git-dir', cwd=sub), str(nested / '.git'))
        self.assertTrue(gate.passed_over(gate._read_git_entry(str(dot_git))))
        self.assertIn((snapshots, fallback), (([before], row_key), ([UNREADABLE_ENTRY], row_key)),
                      f'Swapped {name} before {calls.injected}')

    def test_git_entry_commondir_replaced_between_lstat_and_open(self):
        self.assert_git_entry_replacement_pins_row('absolute', 'commondir', 'lstat')

    def test_git_entry_common_replaced_between_walk_and_identity(self):
        self.assert_git_entry_replacement_pins_row('absolute', 'common', 'lstat')

    def test_git_entry_commondir_symlink_replaced_between_lstat_and_open(self):
        self.assert_git_entry_replacement_pins_row('commondir-link', 'commondir', 'lstat')

    def test_git_entry_common_path_symlink_replaced_between_lstat_and_readlink(self):
        self.assert_git_entry_replacement_pins_row('common-path-link', 'common-path-link', 'lstat')

    def test_git_entry_common_ancestor_replaced_between_component_lstats(self):
        self.assert_git_entry_replacement_pins_row('absolute', 'ancestor', 'lstat')

    def test_git_entry_common_replaced_between_identity_and_markers(self):
        self.assert_git_entry_replacement_pins_row('absolute', 'common', ('stat', 'fstat'))

    def test_git_entry_head_replaced_between_stat_and_open(self):
        self.assert_git_entry_replacement_pins_row('absolute', 'HEAD', 'lstat')

    def test_git_entry_head_symlink_replaced_between_stat_and_readlink(self):
        self.assert_git_entry_replacement_pins_row('head-link', 'HEAD', 'lstat')

    def test_git_entry_directory_replaced_before_resolving_relative_commondir(self):
        # The second stat checks the name of the directory whose fd is already open.
        self.assert_git_entry_replacement_pins_row('relative', '.git', 'stat', occurrence=2)

    def git_entry_put_back_steps(self, path, replacement, replace_when, restore_when):
        original = path.lstat()
        aside = path.with_name(path.name + '-away')

        def move_away():
            path.rename(aside)
            if replacement is not None:
                replacement.rename(path)

        def put_back():
            if replacement is not None:
                path.rename(replacement)
            aside.rename(path)
            restored = path.lstat()
            self.assertEqual((restored.st_dev, restored.st_ino), (original.st_dev, original.st_ino))

        return [(replace_when, move_away), (restore_when, put_back)]

    def assert_git_entry_race(self, dot_git, steps):
        gate = server.commit_gate
        before = gate._read_git_entry(str(dot_git))
        self.assertFalse(gate.passed_over(before))
        calls = GitEntryCalls(steps=steps)
        result = calls.read_entry(dot_git)
        self.assertEqual(len(calls.fired), len(steps), calls.fired)
        self.assertIn(result, (before, UNREADABLE_ENTRY), calls.fired)

    def test_git_entry_head_replaced_during_open_and_put_back(self):
        root = self.start.parent / 'race-data'
        dot_git, names = git_entry_race_layout(root, 'absolute')
        head = names['HEAD']
        replacement = make_git_entry_replacement(root, 'HEAD', head)
        # The descriptor closes after the read, or during cleanup if fstat rejects it.
        steps = self.git_entry_put_back_steps(head, replacement, after_git_call('lstat', head),
                                             before_git_call('close', head))
        self.assert_git_entry_race(dot_git, steps)

    def test_git_entry_head_missing_during_open_and_put_back(self):
        dot_git, names = git_entry_race_layout(self.start.parent / 'race-data', 'absolute')
        head = names['HEAD']
        # Restore on the next call, including cleanup when open failed.
        steps = self.git_entry_put_back_steps(head, None, after_git_call('lstat', head),
                                             after_git_call('open', head))
        self.assert_git_entry_race(dot_git, steps)

    def test_git_entry_head_type_changed_and_put_back(self):
        for layout, operation in (('absolute', 'open'), ('head-link', 'readlink')):
            with self.subTest(layout=layout):
                root = self.start.parent / layout
                dot_git, names = git_entry_race_layout(root, layout)
                head = names['HEAD']
                replacement = root / 'replacement'
                if layout == 'absolute':
                    if not hasattr(os, 'O_NOFOLLOW'):
                        self.skipTest('O_NOFOLLOW is required for open to reject a symlink')
                    replacement.symlink_to('commondir')
                else:
                    replacement.write_bytes(b'invalid HEAD\n')
                steps = self.git_entry_put_back_steps(head, replacement, after_git_call('lstat', head),
                                                     after_git_call(operation, head))
                self.assert_git_entry_race(dot_git, steps)

    def test_git_entry_commondir_replaced_during_open_and_put_back(self):
        root = self.start.parent / 'race-data'
        dot_git, names = git_entry_race_layout(root, 'absolute')
        commondir = names['commondir']
        replacement = make_git_entry_replacement(root, 'commondir', commondir)
        steps = self.git_entry_put_back_steps(commondir, replacement, after_git_call('lstat', commondir),
                                             before_git_call('close', commondir))
        self.assert_git_entry_race(dot_git, steps)

    def test_git_entry_common_replaced_during_open_and_put_back(self):
        root = self.start.parent / 'race-data'
        dot_git, names = git_entry_race_layout(root, 'absolute')
        common = names['common']
        replacement = make_git_entry_replacement(root, 'common', common)
        steps = self.git_entry_put_back_steps(common, replacement, after_git_call('lstat', common),
                                             before_git_call('close', common))
        self.assert_git_entry_race(dot_git, steps)

    def test_git_entry_common_replaced_during_marker_checks_and_put_back(self):
        root = self.start.parent / 'race-data'
        dot_git, names = git_entry_race_layout(root, 'absolute')
        common = names['common']
        replacement = make_git_entry_replacement(root, 'common', common)
        steps = self.git_entry_put_back_steps(common, replacement, after_git_call('fstat', common),
                                             before_git_call('close', common))
        self.assert_git_entry_race(dot_git, steps)

    def test_git_entry_commondir_symlink_replaced_then_removed(self):
        root = self.start.parent / 'race-data'
        dot_git, names = git_entry_race_layout(root, 'commondir-link')
        commondir = names['commondir']
        replacement = make_git_entry_replacement(root, 'commondir', commondir)
        steps = [(after_git_call('lstat', commondir), lambda: swap_git_object(commondir, replacement)),
                 (before_git_call('lstat', commondir, occurrence=2), commondir.unlink)]
        self.assert_git_entry_race(dot_git, steps)
        self.assertFalse(os.path.lexists(commondir))

    def test_git_entry_head_symlink_put_back_keeps_fallback_off_enclosing_checkout(self):
        outer, nested, row_key = self.nested_gate_row('race-head-link-put-back')
        sub = nested / 'subdir'
        root = outer / 'race-data'
        dot_git, names = git_entry_race_layout(root, 'head-link', sub / '.git')
        head = names['HEAD']
        replacement = make_git_entry_replacement(root, 'HEAD', head)
        deep_key = server.commit_gate.live_git_dir_key(str(sub))
        enclosing_key = server.commit_gate.live_git_dir_key(str(nested))
        self.assertIsNotNone(deep_key)
        self.assertEqual(deep_key[0], str(dot_git))
        self.assertIsNotNone(enclosing_key)
        self.assertNotIn(enclosing_key, (row_key, deep_key))

        steps = self.git_entry_put_back_steps(head, replacement, after_git_call('lstat', head),
                                             after_git_call('readlink', head))
        calls = GitEntryCalls(steps=steps)
        row = {'folder': str(outer), 'git_dir': dict(zip(('path', 'dev', 'ino'), row_key))}
        with inject_git_entry_read(dot_git, calls):
            fallback = server._fallback_git_dir(str(sub), row)

        self.assertEqual(len(calls.fired), len(steps), calls.fired)
        self.assertEqual(self.git('rev-parse', '--absolute-git-dir', cwd=sub), str(dot_git))
        # A readlink has no descriptor to check. The snapshot can contain the replacement target.
        self.assertIn(fallback, (row_key, deep_key))

    def test_git_entry_write_during_read_is_a_known_limit(self):
        """Threat model (B524, Mak 2026-12-03): a race that needs write access to the repository is a known limit,
        not a bug. A commondir rewritten in place, or the file behind an unchanged commondir symlink replaced, after
        the first lstat keeps every name and inode that the read checks, so the read takes the new state. The
        fallback then binds the checkout that Git names after the write (here the enclosing one), not a mix of two
        states. If a later change refuses this write, update this test and the threat model in the work notes."""
        gate = server.commit_gate
        for layout, name in (('absolute', 'commondir'), ('commondir-link', 'commondir-value')):
            with self.subTest(layout=layout):
                outer, nested, row_key = self.nested_gate_row(f'limit-{layout}')
                sub = nested / 'subdir'
                root = outer / 'race-data'
                dot_git, names = git_entry_race_layout(root, layout, sub / '.git')
                path = names[name]
                replacement = make_git_entry_replacement(root, name, path)
                before = gate._read_git_entry(str(dot_git))
                self.assertFalse(gate.passed_over(before))
                self.assertEqual(self.git('rev-parse', '--absolute-git-dir', cwd=sub), str(dot_git))

                def rewrite_in_place(path=path, replacement=replacement):
                    inode = path.stat().st_ino
                    path.write_bytes(replacement.read_bytes())  # O_TRUNC keeps the inode
                    self.assertEqual(path.stat().st_ino, inode)

                if layout == 'absolute':
                    change = rewrite_in_place
                else:
                    def change(path=path, replacement=replacement):
                        swap_git_object(path, replacement)
                calls = GitEntryCalls(after_git_call('lstat', names['commondir']), change)
                row = {'folder': str(outer), 'git_dir': dict(zip(('path', 'dev', 'ino'), row_key))}
                with inject_git_entry_read(dot_git, calls) as snapshots:
                    fallback = server._fallback_git_dir(str(sub), row)

                self.assertIsNotNone(calls.injected, 'The write point must be reached')
                after = gate._read_git_entry(str(dot_git))
                self.assertTrue(gate.passed_over(after))
                self.assertEqual(snapshots, [after])
                self.assertEqual(self.git('rev-parse', '--absolute-git-dir', cwd=sub), str(nested / '.git'))
                self.assertEqual(fallback, gate.live_git_dir_key(str(sub)))
                self.assertEqual(fallback[0], str(nested / '.git'))
                self.assertNotEqual(fallback, row_key)

    def test_git_entry_replacement_sweep(self):
        gate = server.commit_gate
        counts = Counter()
        failures = {}
        layouts = ('relative', 'absolute', 'commondir-link', 'common-path-link', 'linked')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / 'fixture'
            for layout in layouts:
                dot_git, names = git_entry_race_layout(root, layout)
                clean = GitEntryCalls()
                self.assertFalse(gate.passed_over(clean.read_entry(dot_git)))
                shutil.rmtree(root)

                for index, (operation, name) in enumerate(clean.trace):
                    for object_name, path in names.items():
                        dot_git, _ = git_entry_race_layout(root, layout)
                        replacement = make_git_entry_replacement(root, object_name, path)
                        before = gate._read_git_entry(str(dot_git))
                        calls = GitEntryCalls(lambda trace, _: len(trace) == index,
                                              lambda: swap_git_object(path, replacement))
                        result = calls.read_entry(dot_git)
                        self.assertEqual(calls.trace[:index + 1], clean.trace[:index + 1])
                        self.assertEqual(calls.injected, (operation, name))
                        after = gate._read_git_entry(str(dot_git))
                        self.assertTrue(gate.passed_over(after), (layout, object_name, after))

                        seen = any(earlier_name == str(path) for _, earlier_name in clean.trace[:index])
                        if result == before:
                            outcome = 'pre-replacement'
                        elif result == UNREADABLE_ENTRY:
                            outcome = 'unreadable'
                        elif not seen and result == after:
                            outcome = 'post-replacement before first observation'
                        else:
                            outcome = 'invalid'
                            failures.setdefault((layout, object_name), (index, operation, name, seen, result))
                        counts[layout, outcome] += 1
                        shutil.rmtree(root)

        summary = ', '.join(f'{layout} {outcome}={count}' for (layout, outcome), count in sorted(counts.items()))
        examples = '\n'.join(f'{layout} {name}: {failure!r}' for (layout, name), failure in failures.items())
        if failures:
            self.fail(f'{counts.total()} replacements. {summary}\nFirst failure per object:\n{examples}')

    def test_git_entry_passes_over_static_invalid_common_targets(self):
        gate = server.commit_gate
        for layout in ('file', 'missing', 'mode-000'):
            with self.subTest(layout=layout):
                if layout == 'mode-000' and os.geteuid() == 0:
                    self.skipTest('Git permission checks require a non-root user')
                outer, nested, _ = self.nested_gate_row(f'static-common-{layout}')
                sub = nested / 'subdir'
                dot_git = sub / '.git'
                dot_git.mkdir()
                (dot_git / 'HEAD').write_bytes(b'ref: refs/heads/main\n')
                common = outer / 'common'
                (dot_git / 'commondir').write_bytes(os.fsencode(common))
                if layout == 'file':
                    common.touch()
                elif layout == 'mode-000':
                    (common / 'objects').mkdir(parents=True)
                    (common / 'refs').mkdir()
                    self.addCleanup(common.chmod, 0o700)
                    common.chmod(0)
                self.assertEqual(self.git('rev-parse', '--absolute-git-dir', cwd=sub), str(nested / '.git'))
                self.assertTrue(gate.passed_over(gate._read_git_entry(str(dot_git))))

    def test_git_entry_with_search_only_common_does_not_pass_over_without_o_path(self):
        if os.geteuid() == 0:
            self.skipTest('Git permission checks require a non-root user')
        gate = server.commit_gate
        outer, nested, row_key = self.nested_gate_row('search-only-common-without-o-path')
        sub = nested / 'subdir'
        dot_git, names = git_entry_race_layout(outer / 'race-data', 'absolute', sub / '.git')
        common = names['common']
        self.addCleanup(common.chmod, 0o700)
        common.chmod(0o111)
        self.assertEqual(self.git('rev-parse', '--absolute-git-dir', cwd=sub), str(dot_git))
        clean = gate._read_git_entry(str(dot_git))
        self.assertFalse(gate.passed_over(clean))
        with patch.object(gate, '_DIR_PATH_OPEN', 0):
            self.assertIn(gate._read_git_entry(str(dot_git)), (clean, UNREADABLE_ENTRY))
            self.assert_row_bound_with_git_entry_away(outer, nested, row_key)

    def test_failed_row_head_read_pins_row_without_o_path(self):
        if os.geteuid() == 0:
            self.skipTest('Git permission checks require a non-root user')
        # On systems without O_PATH, an unreadable Git directory is a stated limit.
        for layout in ('m1', 'no-access'):
            with self.subTest(layout=layout):
                outer, nested, row_key = self.nested_gate_row(f'without-o-path-{layout}')
                sub = nested / 'subdir'
                if layout == 'm1':
                    self.common_dir_layout(sub, layout)
                    expected = sub / '.git'
                else:
                    dot_git = sub / '.git'
                    dot_git.mkdir()
                    self.addCleanup(dot_git.chmod, 0o700)
                    dot_git.chmod(0)
                    expected = nested / '.git'
                self.assertEqual(self.git('rev-parse', '--absolute-git-dir', cwd=sub), str(expected))
                entry = {**self.entry, 'cwd': str(sub)}
                with patch.object(server.commit_gate, '_DIR_PATH_OPEN', 0):
                    with self.failed_row_head_read(outer, simulate=True):
                        resolved_folder, resolved_key = server._review_target(entry)
                        self.assertEqual(resolved_folder, str(sub))
                        self.assertEqual(resolved_key, row_key)
                    with self.failed_row_head_read(outer, simulate=True):
                        self.assertIsNone(server.review_scope_of(entry))

    def test_git_real_path_follows_git_strbuf_realpath(self):
        def resolve(path):
            walked = server.commit_gate._git_walk(path)
            return walked and walked[0]

        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        target = folder / 'a' / 'b'
        target.mkdir(parents=True)
        (folder / 'file').touch()
        (folder / 'a' / 'relative').symlink_to('b')
        (folder / 'abs').symlink_to(target)
        (folder / 'loop').symlink_to('loop')
        chain = folder / 'chain'
        chain.mkdir()
        links34 = self.symlink_chain(chain, target, 34)

        for suffix, expected in (
            ('a/b', str(target)),
            ('a/./b//', str(target)),
            ('missing', str(folder / 'missing')),
            ('missing/', None),
            ('missing/x', None),
            ('missing/..', None),
            ('missing/.', None),
            ('file/x', None),
            ('a/relative', str(target)),
            ('abs/..', str(target.parent)),
            ('chain/link-33', str(target)),
            (str(links34.relative_to(folder)), None),
            ('loop', None),
        ):
            with self.subTest(suffix=suffix):
                self.assertEqual(resolve(f'{folder}/{suffix}'), expected)

    def test_checkout_entries_reads_each_git_entry(self):
        gate = server.commit_gate
        markers = ('HEAD', 'objects', 'refs')
        for kind in ('directory', 'linked', 'relative'):
            with self.subTest(kind=kind):
                outer, nested, _ = self.nested_gate_row(f'entries-{kind}', linked=kind == 'linked')
                if kind == 'relative':
                    self.use_relative_gitfile(outer, nested)
                git_dir = Path(self.git('rev-parse', '--absolute-git-dir', cwd=nested)).resolve()
                info = git_dir.stat()
                key = str(git_dir), info.st_dev, info.st_ino
                with self.failed_row_head_read(outer, simulate=True):
                    _, resolved_key = server._review_target({**self.entry, 'cwd': str(nested)})
                    self.assertEqual(resolved_key, key)
                expected = ('dir', key, markers) if kind == 'directory' else ('file', key, ())
                self.assertEqual(gate.checkout_entries(str(nested), str(outer)), {str(nested): expected})

        for layout in ('m1', 'c4', 'c1', 'c5'):
            with self.subTest(layout=layout):
                if layout == 'm1' and not hasattr(os, 'O_PATH'):
                    self.skipTest('Opening a search-only Git directory requires O_PATH')
                outer, nested, _ = self.nested_gate_row(f'entries-{layout}')
                sub = nested / 'subdir'
                common = self.common_dir_layout(sub, layout)
                dot_git = sub / '.git'
                if layout == 'c5':
                    with self.assertRaises(subprocess.CalledProcessError):
                        self.git('rev-parse', '--absolute-git-dir', cwd=sub)
                    expected_markers = ('HEAD', ('commondir', None))
                elif layout == 'c1':
                    self.assertEqual(self.git('rev-parse', '--absolute-git-dir', cwd=sub), str(nested / '.git'))
                    expected_markers = ('HEAD', ('commondir', str(common.resolve()), None, None))
                else:
                    self.assertEqual(self.git('rev-parse', '--absolute-git-dir', cwd=sub), str(dot_git))
                    expected_markers = markers
                    if layout == 'c4':
                        info = common.stat()
                        expected_markers = ('HEAD', ('commondir', str(common.resolve()), info.st_dev, info.st_ino),
                                            'objects', 'refs')
                info = dot_git.stat()
                key = str(dot_git.resolve()), info.st_dev, info.st_ino
                self.assertEqual(gate.checkout_entries(str(sub), str(outer))[str(sub)], ('dir', key, expected_markers))

        outer, nested, _ = self.nested_gate_row('entry-types')
        key = gate.live_git_dir_key(str(nested))
        self.assertIsNotNone(key)
        with self.failed_row_head_read(outer, simulate=True):
            _, resolved_key = server._review_target({**self.entry, 'cwd': str(nested)})
            self.assertEqual(resolved_key, key)
        sub = nested / 'subdir'
        deep = sub / 'deep'
        deep.mkdir()
        deeper = deep / 'deeper'
        deeper.mkdir()
        (sub / '.git').symlink_to(nested / '.git', target_is_directory=True)
        (deep / '.git').write_text('not a gitfile\n', encoding='utf-8')
        os.mkfifo(deeper / '.git')
        fifo = (deeper / '.git').stat()
        path = deeper / 'dangling'
        path.mkdir()
        (path / '.git').symlink_to(path / 'missing')
        with patch.object(gate, '_read_git_entry', wraps=gate._read_git_entry) as read:
            self.assertEqual(gate.checkout_entries(str(path), str(outer)), {
                str(deeper): ('other', (fifo.st_dev, fifo.st_ino), ()),
                str(deep): ('file', None, ()),
                str(sub): ('dir', key, markers),
                str(nested): ('dir', key, markers),
            })
            self.assertEqual(gate.checkout_entries(str(outer), str(outer)), {})
        self.assertEqual(read.call_args_list, [call(str(folder / '.git'))
                                               for folder in (path, deeper, deep, sub, nested)])

    def test_live_checkout_reads_strict_output(self):
        for stdout, returncode in ((b'--path-format=absolute\n/a\n/a/.git\n', 0),
                                   (b'/a\nrelative/.git\n', 0), (b'/a\n/a/.git\n', 128)):
            with self.subTest(stdout=stdout, returncode=returncode):
                result = subprocess.CompletedProcess(['git'], returncode, stdout=stdout)
                with patch.object(server.commit_gate, '_git', return_value=result):
                    self.assertIsNone(server.commit_gate.live_checkout(str(self.start)))

        key = server.commit_gate.live_git_dir_key(str(self.start))
        self.assertIsNotNone(key)
        self.assertEqual(server.commit_gate.live_checkout(str(self.start)), (str(self.start.resolve()), key))

    def test_cached_scope_rejects_replacement_after_fingerprint(self):
        self.log.write_bytes(self.line())
        read = review_scope.fingerprint

        def read_then_replace(folder):
            mark = read(folder)
            self.replace_worktree(self.work)
            return mark

        with patch.object(server, 'REVIEW_SCOPES', {}) as cache:
            original = server.review_scope_of(self.entry)
            self.assertEqual(original['commit'], self.git('rev-parse', 'HEAD', cwd=self.work))
            self.assertIn(self.entry['id'], cache)
            with (patch.object(review_scope, 'fingerprint', side_effect=read_then_replace),
                  patch.object(review_scope, 'scope', wraps=review_scope.scope) as scope):
                self.assertIsNone(server.review_scope_of(self.entry))
                scope.assert_not_called()
            self.assertNotIn(self.entry['id'], cache)

    def test_unreadable_identity_after_reads_makes_scope_unreadable(self):
        folder = str(self.work)
        self.log.write_bytes(self.line())
        bound = {**self.entry, 'review_folder': folder, 'review_git_dir': self.work_check['git_dir']}
        head = self.git('rev-parse', 'HEAD', cwd=self.work)
        read_mark, read_scope = review_scope.fingerprint, review_scope.scope
        read_identity = server.commit_gate.live_git_dir_key

        for source, entry in (('gate row', self.entry), ('bound entry', bound)):
            for mode in ('cold', 'warm', 'light'):
                with self.subTest(source=source, mode=mode), patch.object(server, 'REVIEW_SCOPES', {}) as cache:
                    if mode != 'cold':
                        original = server.review_scope_of(entry)
                        self.assertEqual(original['commit'], head)
                        self.assertIn(entry['id'], cache)
                    fail_next = False
                    failed_folders = []

                    def fingerprint(path):
                        nonlocal fail_next
                        mark = read_mark(path)
                        fail_next = mode == 'warm'  # A cache hit only reads the fingerprint.
                        return mark

                    def scope(path, **kwargs):
                        nonlocal fail_next
                        found = read_scope(path, **kwargs)
                        fail_next = mode != 'warm'
                        return found

                    def identity(path, **kwargs):
                        nonlocal fail_next
                        if fail_next:
                            fail_next = False
                            failed_folders.append(path)
                            return None
                        return read_identity(path, **kwargs)

                    with (patch.object(review_scope, 'fingerprint', side_effect=fingerprint),
                          patch.object(review_scope, 'scope', side_effect=scope) as lookup,
                          patch.object(server.commit_gate, 'live_git_dir_key', side_effect=identity)):
                        found = server.review_scope_of(entry, light=mode == 'light')
                    self.assertEqual(failed_folders, [folder])
                    if mode == 'warm':
                        lookup.assert_not_called()
                    elif mode == 'light':
                        lookup.assert_called_once_with(folder, light=True)
                    else:
                        lookup.assert_called_once_with(folder)
                    self.assertIsNone(found)
                    self.assertNotIn(entry['id'], cache)

    @contextmanager
    def git_call_takes(self, seconds, *, only=None):
        """Each subprocess.run Git call takes this long by a simulated clock: past its limit it times out, else it runs."""
        run = subprocess.run
        stopped = []

        def slow(command, *args, **kwargs):
            limit = kwargs.get('timeout')
            if command[0] == 'git' and limit is not None and limit < seconds and (only is None or only in command):
                stopped.append(command)
                raise subprocess.TimeoutExpired(command, limit)
            return run(command, *args, **kwargs)

        with patch.object(subprocess, 'run', side_effect=slow):
            yield stopped

    def test_slow_identity_read_keeps_the_scope(self):
        # B1800: a busy host can hold one Git call over 0.5 s. The scope reads accept that, so the identity reads must too.
        folder = str(self.work)
        identity = server.commit_gate.live_git_dir_key(folder)
        self.assertIsNotNone(identity)
        git_dir = dict(zip(('path', 'dev', 'ino'), identity))
        bound = {**self.entry, 'review_folder': folder, 'review_git_dir': git_dir}
        for name, entry in (('known', bound), ('unknown', {**self.entry, 'review_folder': folder})):
            with (self.subTest(identity=name), patch.object(server, 'REVIEW_SCOPES', {}),
                  self.git_call_takes(2) as stopped):
                found = server.review_scope_of(entry)
                self.assertEqual(stopped, [])
                self.assertIsNotNone(found)
                self.assertEqual(found['git_dir'], git_dir)
                self.assertEqual(server.review_commit(entry), found['commit'])
                self.assertEqual(server.review_location(entry), (folder, git_dir))

    def test_slow_checkout_read_binds_the_nested_repository(self):
        outer, nested, row_key = self.nested_gate_row('slow-checkout')
        key = server.commit_gate.live_git_dir_key(str(nested))
        self.assertNotEqual(key, row_key)
        row = {'folder': str(outer), 'git_dir': dict(zip(('path', 'dev', 'ino'), row_key))}
        with self.git_call_takes(2) as stopped:
            self.assertEqual(server._fallback_git_dir(str(nested / 'subdir'), row), key)
        self.assertEqual(stopped, [])

    def test_identity_read_past_its_limit_still_refuses(self):
        folder = str(self.work)
        identity = server.commit_gate.live_git_dir_key(folder)
        entry = {**self.entry, 'review_folder': folder,
                 'review_git_dir': dict(zip(('path', 'dev', 'ino'), identity))}
        with patch.object(server, 'REVIEW_SCOPES', {}), self.git_call_takes(60, only='--absolute-git-dir') as stopped:
            self.assertIsNone(server.review_scope_of(entry))
            self.assertIsNone(server.review_commit(entry))
        self.assertEqual(len(stopped), 2)

    def test_unknown_identity_with_none_known_keeps_path_scope(self):
        folder = str(self.work)
        entry = {**self.entry, 'cwd': folder}
        head = self.git('rev-parse', 'HEAD', cwd=self.work)
        with (patch.object(server, 'REVIEW_SCOPES', {}),
              patch.object(server.commit_gate, 'live_git_dir_key', return_value=None) as identity):
            scope = server.review_scope_of(entry)
        self.assertIsNotNone(scope)
        self.assertEqual(scope['commit'], head)
        self.assertEqual(scope['folder'], folder)
        self.assertNotIn('git_dir', scope)
        identity.assert_called_once_with(folder)

    def test_scope_cache_key_includes_worktree_identity(self):
        entry = {**self.entry, 'review_folder': str(self.work)}
        # Hold the work mark constant to isolate the identity part of the cache key.
        with (patch.object(server, 'REVIEW_SCOPES', {}),
              patch.object(review_scope, 'fingerprint', return_value='same')):
            original = server.review_scope_of(entry)
            self.replace_worktree(self.work)
            replacement = server.review_scope_of(entry)
            self.assertEqual(replacement['commit'], self.start_head)
            self.assertNotEqual(replacement['git_dir'], original['git_dir'])

    def test_scope_rejects_linked_worktree_in_place_of_main_checkout(self):
        self.log.write_bytes(self.line(**self.start_check))
        read = review_scope.fingerprint

        def replace_then_read(folder):
            self.assertEqual(folder, str(self.start))
            moved = self.start.with_name('main-moved')
            self.start.rename(moved)
            self.git('worktree', 'add', '-qb', 'replacement', str(self.start), 'work', cwd=moved)
            self.assertNotEqual(self.git('rev-parse', 'HEAD'), self.start_head)
            return read(folder)

        with patch.object(review_scope, 'fingerprint', side_effect=replace_then_read):
            self.assertIsNone(server.review_scope_of(self.entry))

    def test_uncertain_row_holds_before_worktree_scope_is_read(self):
        self.log.write_bytes(self.line(reflog=None))
        row, = server.review_gate_records()[0]['claude', SESSION]
        self.assertIsNone(server.commit_gate.record_landed(row))
        with patch.object(review_scope, 'fingerprint') as fingerprint:
            self.assertIsInstance(server.review_scope_of(self.entry), review_links.ScopeUnconfirmed)
        fingerprint.assert_not_called()

    def test_review_location_returns_gate_folder_and_identity(self):
        self.log.write_bytes(self.line())
        self.assertEqual(server.review_location(self.entry), (str(self.work), self.work_check['git_dir']))

    def test_review_location_returns_fallback_folder_and_identity_after_failed_head(self):
        outer, nested, row_key = self.nested_gate_row('location-fallback')
        entry = {**self.entry, 'cwd': str(nested)}
        nested_key = server.commit_gate.live_git_dir_key(str(nested))
        self.assertIsNotNone(nested_key)
        self.assertNotEqual(nested_key, row_key)
        identity = dict(zip(('path', 'dev', 'ino'), nested_key))
        with self.failed_row_head_read(outer, simulate=True):
            self.assertEqual(server.review_location(entry), (str(nested), identity))

    def test_review_location_omits_unconfirmed_or_empty_folder(self):
        self.log.write_bytes(self.line(reflog=None))
        self.assertIsInstance(server.review_scope_of(self.entry), review_links.ScopeUnconfirmed)
        self.assertIsNone(server.review_location(self.entry))
        self.assertIsNone(server.review_location({}))

    def test_review_location_keeps_the_bound_folder_and_identity(self):
        self.log.write_bytes(self.line())
        identity = self.start_check['git_dir']
        entry = dict(self.entry, review_folder=str(self.start), review_git_dir=identity)
        self.assertEqual(server.review_location(entry), (str(self.start), identity))

    def test_scope_reports_identity_for_gate_rows_and_subdirectory_fallback(self):
        self.log.write_bytes(self.line())
        follow_up = {**self.entry, 'review_after': 100, 'review_folder': str(self.start)}
        head = self.git('rev-parse', 'HEAD', cwd=self.work)
        for entry in (self.entry, follow_up):
            for light in (False, True):
                with self.subTest(follow_up=entry is follow_up, light=light):
                    scope = server.review_scope_of(entry, light=light)
                    self.assertEqual(scope['commit'], head)
                    self.assertEqual(scope.get('git_dir'), self.work_check['git_dir'])
        legacy = json.loads(self.line())
        del legacy['git_dir']
        self.log.write_text(json.dumps(legacy) + '\n')
        with self.subTest('legacy row'):
            scope = server.review_scope_of(self.entry)
            self.assertIsInstance(scope, review_links.ScopeUnconfirmed)
        self.log.unlink()
        subdir = self.work / 'subdir'
        subdir.mkdir()
        alias = self.work.with_name('subdir-alias')
        alias.symlink_to(subdir, target_is_directory=True)
        for folder in (subdir, alias):
            with self.subTest(folder=folder):
                scope = server.review_scope_of({**self.entry, 'cwd': str(folder)})
                self.assertEqual(scope['commit'], head)
                self.assertEqual(scope.get('git_dir'), self.work_check['git_dir'])
        read = review_scope.fingerprint

        def retarget_then_read(folder):
            alias.unlink()
            alias.symlink_to(self.start, target_is_directory=True)
            return read(folder)

        with (self.subTest('fallback changes worktree during read'),
              patch.object(review_scope, 'fingerprint', side_effect=retarget_then_read)):
            self.assertIsNone(server.review_scope_of({**self.entry, 'cwd': str(alias)}))

    def test_bound_scope_uses_carried_identity(self):
        entry = {**self.entry, 'review_folder': str(self.work), 'review_git_dir': self.work_check['git_dir']}
        scope = server.review_scope_of(entry)
        self.assertEqual(scope['commit'], self.git('rev-parse', 'HEAD', cwd=self.work))
        self.replace_worktree(self.work)
        self.assertIsNone(server.review_scope_of(entry))

    def test_failed_tree_lookup_holds_review_even_with_an_older_confirmed_row(self):
        older = self.work.parent / 'older'
        self.git('worktree', 'add', '-qb', 'older', str(older))
        check = self.gate_fields(older, 'Older landed commit')
        self.git('commit', '--allow-empty', '-qm', 'Older landed commit', cwd=older)
        self.log.write_bytes(self.line(**check) + self.line(at=102))
        git = server.commit_gate._git

        def fail_tree_lookup(folder, *args, **kwargs):
            if str(folder) == str(self.work) and (args[0] == 'log' and '--stdin' in args
                                                 or args[-1].endswith('^{tree}')):
                return None
            return git(folder, *args, **kwargs)

        with patch.object(server.commit_gate, '_git', side_effect=fail_tree_lookup):
            with self.subTest('landing evidence'):
                self.assertIsNone(server.commit_gate.record_landed(self.work_check))
            self.assert_unconfirmed_target()

    def test_commit_message_rewrite_holds_review_when_landing_is_uncertain(self):
        hooks, env = self.review_gate_hook('printf "\\nTicket: test\\n" >> "$1"\n')
        self.git('-c', f'core.hooksPath={hooks}', 'commit', '--allow-empty', '-qm', 'Work with ticket',
                 cwd=self.work, env=env)
        self.assertEqual(self.git('log', '-1', '--format=%B', cwd=self.work), 'Work with ticket\n\nTicket: test')
        row, = server.review_gate_records()[0]['claude', SESSION]
        self.assertIsNone(server.commit_gate.record_landed(row))
        self.assert_unconfirmed_target()

    def test_detached_same_oid_amend_does_not_bind_without_proof(self):
        hooks, env = self.review_gate_hook('exit "$TEST_COMMIT_EXIT"\n')
        date = '2000-01-01T00:00:00+00:00'
        env.update(GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
        self.git('commit', '--allow-empty', '-qm', 'Work with fixed dates', cwd=self.work, env=env)
        self.git('switch', '-q', '--detach', 'HEAD', cwd=self.work)
        head = self.git('rev-parse', 'HEAD', cwd=self.work)
        reflog = self.reflog_position(self.work)
        args = ('-c', f'core.hooksPath={hooks}', 'commit', '--amend', '--allow-empty', '--no-edit')
        for code in ('1', '0'):
            with self.subTest(hook_exit=code):
                attempt_env = {**env, 'TEST_COMMIT_EXIT': code}
                if code == '1':
                    with self.assertRaises(subprocess.CalledProcessError) as aborted:
                        self.git(*args, cwd=self.work, env=attempt_env)
                    self.assertEqual(aborted.exception.returncode, 1)
                else:
                    self.git(*args, cwd=self.work, env=attempt_env)
                self.assertEqual(self.git('rev-parse', 'HEAD', cwd=self.work), head)
                self.assertEqual(self.reflog_position(self.work), reflog)
                row = server.review_gate_records()[0]['claude', SESSION][0]
                self.assertIsNone(server.commit_gate.record_landed(row))
                self.assert_unconfirmed_target()

    def test_commit_attempt_without_head_reflog_does_not_bind(self):
        unlogged = self.work.parent / 'unlogged'
        self.git('init', '-q', '-b', 'main', str(unlogged))
        self.git('config', 'core.logAllRefUpdates', 'false', cwd=unlogged)
        self.git('commit', '-qm', 'Original commit', '--allow-empty', cwd=unlogged)
        head = self.git('rev-parse', 'HEAD', cwd=unlogged)
        hooks, env = self.review_gate_hook('exit 1\n')
        self.log.write_bytes(self.line())

        with self.assertRaises(subprocess.CalledProcessError) as aborted:
            self.git('-c', f'core.hooksPath={hooks}', 'commit', '--allow-empty', '-qm',
                     'Aborted with no reflog', cwd=unlogged, env=env)
        self.assertEqual(aborted.exception.returncode, 1)
        self.assertEqual(self.git('rev-parse', 'HEAD', cwd=unlogged), head)
        row = server.review_gate_records()[0]['claude', SESSION][0]
        self.assertEqual(row['folder'], str(unlogged))
        self.assertIsNone(row['reflog']['ino'])
        self.assertIsNone(server.commit_gate.record_landed(row))
        self.assert_unconfirmed_target()

    def test_review_batches_tree_lookups_across_branch_switches(self):
        (self.work / 'staged.txt').write_text('Staged for a commit that never happens\n')
        self.git('add', 'staged.txt', cwd=self.work)
        self.git('branch', 'alternate', cwd=self.work)
        check = self.gate_fields(self.work)
        for branch in ('alternate', 'work') * 25:
            self.git('switch', '-q', branch, cwd=self.work)
        self.log.write_bytes(b''.join(self.line(at=101 + offset, **check) for offset in range(8)))
        with patch.object(server.commit_gate, '_git', wraps=server.commit_gate._git) as git:
            self.assertEqual(server.review_folder(self.entry), str(self.start))
            self.assertLessEqual(git.call_count, 3 * 8)
            batches = [call.kwargs['input'].splitlines() for call in git.call_args_list if '--stdin' in call.args]
            self.assertEqual(batches, [[check['head'].encode('ascii')]] * 8)

    def test_in_flight_root_commit_can_land_after_an_unknown_result(self):
        new_worktree = self.work.parent / 'unborn'
        self.git('init', '-q', '-b', 'main', str(new_worktree))
        check = self.gate_fields(new_worktree, 'Root commit', unborn=True)
        self.log.write_bytes(self.line(**check))
        self.assertIsNone(server.commit_gate.record_landed(check))
        with patch.object(server.commit_gate, 'record_landed', wraps=server.commit_gate.record_landed) as landed:
            self.assertIsNone(server.review_folder(self.entry))
            self.git('commit', '--allow-empty', '-qm', 'Root commit', cwd=new_worktree)
            self.assertEqual(server.review_folder(self.entry), str(new_worktree))
            self.assertEqual(landed.call_count, 2)

    def test_in_flight_commit_holds_review_until_it_lands(self):
        self.check_in_flight_commit(land=True)

    def test_in_flight_commit_that_exits_without_landing_uses_older_row(self):
        self.check_in_flight_commit(land=False)

    def test_antigravity_commit_in_another_worktree_is_the_review_folder(self):
        """B1313: the tab stays in the main checkout while its agent commits in a worktree."""
        entry = {**self.entry, 'agent': 'antigravity'}
        follow_up = {**entry, 'review_after': 100, 'review_folder': str(self.start)}
        for source, session, expected in (('antigravity', SESSION, self.work), ('antigravity', HELPER_SESSION, self.start),
                                          ('claude', SESSION, self.start)):
            self.log.write_bytes(self.line(source=source, session=session))
            for request in (entry, follow_up):
                with self.subTest(source=source, session=session, follow_up='review_after' in request):
                    self.assertEqual(server.review_folder(request), str(expected))
        self.log.write_bytes(self.line(source='antigravity'))
        self.assertEqual(server.review_scope_of(entry)['commit'], self.git('rev-parse', 'HEAD', cwd=self.work))

    def test_antigravity_commit_that_the_sandbox_hides_holds_the_request(self):
        """B1313: a Git pid from the sandbox does not exist here, which is no proof that the commit was aborted."""
        entry = {**self.entry, 'agent': 'antigravity'}
        attempt = self.gate_fields(self.work, 'Still running')
        self.log.write_bytes(self.line(source='antigravity', **attempt))
        self.assertEqual(server.review_folder(entry), str(self.start))
        self.log.write_bytes(self.line(source='antigravity', pid_ns=-1, **attempt))
        self.assertIsNone(server.review_folder(entry))
        self.assertIsInstance(server._review_target(entry)[0], review_links.ScopeUnconfirmed)

    def test_landing_cache_does_not_confirm_a_same_time_row_with_another_message(self):
        self.log.write_bytes(self.line())
        row, = server.review_gate_records()[0]['claude', SESSION]
        deadline = time.monotonic() + 60
        self.assertIs(server._review_gate_landed(row, deadline=deadline), True)
        self.log.write_bytes(self.line(messages=['0' * 32]))
        changed, = server.review_gate_records()[0]['claude', SESSION]
        self.assertIsNone(server._review_gate_landed(changed, deadline=deadline))
        self.assertIs(server._review_gate_landed(row, deadline=deadline), True)

    def review_gate_hook(self, after_gate=''):
        hooks = self.work.parent / 'hooks'
        hooks.mkdir()
        gate = hooks / 'gate.py'
        gate.write_text(
            f'import sys\nsys.path.insert(0, {str(Path(server.commit_gate.__file__).parent)!r})\n'
            f'import commit_gate\ncommit_gate._source_session = lambda *_: ("claude", {SESSION!r})\n'
            'commit_gate.commit_msg(sys.argv[1])\n'
        )
        hook = hooks / 'commit-msg'
        hook.write_text(
            f'#!/bin/sh\n{shlex.quote(sys.executable)} {shlex.quote(str(gate))} "$1" || exit 2\n'
            + after_gate
        )
        hook.chmod(0o755)
        env = dict(os.environ, MOBILE_TMUX_CACHE=str(server.paths.CACHE),
                   TETHER_COMMIT_GATE_LOG=str(self.log))
        return hooks, env

    def check_in_flight_commit(self, *, land):
        pending = self.work.parent / 'pending'
        self.git('worktree', 'add', '-qb', 'pending', str(pending))
        # An old base commit: a same-OID amend of it is impossible now, so an exited Git proves no landing.
        old = '2000-01-01T00:00:00+00:00'
        self.git('commit', '-qm', 'Old base', '--allow-empty', cwd=pending,
                 env=dict(os.environ, GIT_AUTHOR_DATE=old, GIT_COMMITTER_DATE=old))
        previous_head = self.git('rev-parse', 'HEAD', cwd=pending)
        self.log.write_bytes(self.line())
        fifo = self.work.parent / 'release-hook'
        os.mkfifo(fifo)
        hooks, env = self.review_gate_hook(
            f'printf "ready\\n"\nread release < {shlex.quote(str(fifo))} || exit 2\nexit "$release"\n')
        follow_up = {**self.entry, 'review_after': 100, 'review_folder': str(self.work)}
        with subprocess.Popen(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                               '-c', 'commit.gpgsign=false', '-c', f'core.hooksPath={hooks}',
                               'commit', '--allow-empty', '-m', 'Pending commit'], cwd=pending, env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True) as git:
            self.assertIn('ready\n', git.stderr)
            with fifo.open('w') as release:
                row = json.loads(self.log.read_bytes().splitlines()[-1])
                self.assertEqual(row['git_pid'], git.pid)
                self.assertEqual(server.commit_gate.record_landed(row), 'pending')
                started = row['git_started']
                wrong_start = EXITED_GIT_IDENTITY['git_started']
                self.assertNotEqual(started, wrong_start)
                self.assertIs(server.commit_gate.record_landed({**row, 'git_started': wrong_start}), False)
                self.assertEqual(self.git('rev-parse', 'HEAD', cwd=pending), previous_head)
                for entry in (self.entry, follow_up):
                    with self.subTest(follow_up='review_after' in entry):
                        self.assertIsNone(server.review_folder(entry))
                        self.assertIsNone(server.review_commit(entry))
                        for light in (False, True):
                            found = server.review_scope_of(entry, light=light)
                            self.assertIsInstance(found, review_links.ScopeUnconfirmed)
                            # The marker names the gate row, so a later attempt is told apart from this one.
                            self.assertEqual(found.attempt, hashlib.sha256(self.log.read_bytes().splitlines()[-1]).hexdigest())
                            self.assertEqual(found.folder, str(pending))
                if land:
                    read_entries = server.commit_gate._head_reflog_entries

                    def finish_after_reflog_read(*args):
                        entries = read_entries(*args)
                        release.write('0\n')
                        release.flush()
                        self.assertEqual(git.wait(), 0)
                        return entries

                    with patch.object(server.commit_gate, '_head_reflog_entries', side_effect=finish_after_reflog_read):
                        self.assertEqual(server.commit_gate.record_landed(row), 'pending')
                else:
                    release.write('1\n')
            self.assertEqual(git.wait(), 0 if land else 1)
        self.assertIs(server.commit_gate.record_landed(row), land)
        expected = pending if land else self.work
        for entry in (self.entry, follow_up):
            self.assertEqual(server.review_folder(entry), str(expected))
            self.assertEqual(server.review_scope_of(entry)['commit'], self.git('rev-parse', 'HEAD', cwd=expected))

    def test_review_walk_shares_one_git_deadline(self):
        check = self.gate_fields(self.start)
        self.log.write_bytes(self.line() + b''.join(self.line(at=102 + offset, **check) for offset in range(7)))
        elapsed = 0.0
        git = server.commit_gate._git

        def advance_command(*args, **kwargs):
            nonlocal elapsed
            result = git(*args, **kwargs)
            elapsed += 0.3
            return result

        with (own_time(server, monotonic=lambda: elapsed),
              own_time(server.commit_gate, monotonic=lambda: elapsed),
              patch.object(server.commit_gate, '_git', side_effect=advance_command)):
            self.assertIsNone(server.review_folder(self.entry))
            self.assertLessEqual(elapsed, server.REVIEW_GATE_SECONDS + 0.3)

    def test_one_slow_git_call_can_use_the_rest_of_the_deadline(self):
        with (own_time(server.commit_gate, monotonic=lambda: 3),
              patch.object(server.commit_gate.subprocess, 'run', wraps=subprocess.run) as run):
            self.assertIs(server.commit_gate.record_landed(self.work_check, deadline=33), True)
        self.assertEqual({call.kwargs['timeout'] for call in run.call_args_list}, {30})

    def test_expired_landing_deadline_skips_git(self):
        with own_time(server.commit_gate, monotonic=lambda: 3), patch.object(server.commit_gate, '_git') as git:
            self.assertIsNone(server.commit_gate.record_landed(self.work_check, deadline=3))
            git.assert_not_called()

    def test_rebased_commit_still_binds_after_another_attempt_aborts(self):
        (self.work / 'changed.txt').write_text('Work\n')
        self.git('add', 'changed.txt', cwd=self.work)
        landed = self.line(**self.gate_fields(self.work, 'Changed work'))
        self.git('commit', '-qm', 'Changed work', cwd=self.work)
        old_commit = self.git('rev-parse', 'HEAD', cwd=self.work)
        self.git('commit', '-qm', 'Advance the base', '--allow-empty')
        self.git('rebase', 'main', cwd=self.work)
        rebased = self.git('rev-parse', 'HEAD', cwd=self.work)
        self.assertNotEqual(rebased, old_commit)
        self.log.write_bytes(landed + self.line(at=102, **self.gate_fields(self.start)))
        self.assertEqual(server.review_folder(self.entry), str(self.work))
        self.assertEqual(server.review_commit(self.entry), rebased)

    def test_legacy_row_without_landing_evidence_holds_review(self):
        legacy = json.loads(self.line(at=102))
        for field in ('reflog', 'git_pid', 'git_started'):
            del legacy[field]
        self.log.write_bytes(self.line(**self.start_check) + (json.dumps(legacy) + '\n').encode())
        self.assertIsNone(server.commit_gate.record_landed(legacy))
        self.assert_unconfirmed_target()

    def test_more_than_eight_aborted_attempts_keep_the_older_landed_worktree(self):
        aborted = self.gate_fields(self.start)
        self.log.write_bytes(self.line() + b''.join(self.line(at=at, **aborted) for at in range(110, 101, -1)))
        self.assertEqual(server.review_folder(self.entry), str(self.work))

    def test_missing_corrupt_and_unmatched_log_fall_back(self):
        self.log.write_bytes(self.line())
        self.assertEqual(server.review_folder(self.entry), str(self.work))
        self.log.unlink()
        self.assertEqual(server.review_folder(self.entry), str(self.start))
        for data in (b'\xff\n{broken\n', self.line(session='some-other-session')):
            with self.subTest(data=data):
                self.log.write_bytes(data)
                self.assertEqual(server.review_folder(self.entry), str(self.start))

    def test_unreadable_latest_worktree_holds_review_instead_of_using_an_older_row(self):
        for folder in (self.work.parent, self.work.parent / 'removed'):
            with self.subTest(folder=folder):
                self.log.write_bytes(self.line() + self.line(at=102, folder=str(folder)))
                self.assert_unconfirmed_target()

    def test_newest_record_wins_for_codex_and_the_worker_can_return_to_start(self):
        self.entry['agent'] = 'codex'
        self.log.write_bytes(self.line(source='codex', at=103) + self.line(source='codex', at=102, **self.start_check))
        work_head = self.git('rev-parse', 'HEAD', cwd=self.work)
        self.assertEqual(server.review_commit(self.entry), work_head)
        check = self.gate_fields(self.start, 'Back in the start folder')
        self.git('commit', '-qm', 'Back in the start folder', '--allow-empty')
        with self.log.open('ab') as stream:
            stream.write(self.line(source='codex', at=104, **check))
        self.assertEqual(server.review_commit(self.entry), self.git('rev-parse', 'HEAD'))

    def test_new_request_ignores_blocked_commit_but_accepts_observe_mode_record(self):
        self.log.write_bytes(self.line(**self.start_check) + self.line(at=102, verdict='block'))
        self.assertEqual(server.review_folder(self.entry), str(self.start))
        with self.log.open('ab') as stream:
            stream.write(self.line(at=103, verdict='would_block'))
        self.assertEqual(server.review_folder(self.entry), str(self.work))

    def test_ignores_partial_malformed_and_wrong_type_records(self):
        bad = b'{bad json\n[]\n' + b''.join(self.line(**{'at': 104, 'folder': str(self.start), **fields}) for fields in (
            {'folder': []}, {'source': []}, {'session': []}, {'at': True}, {'at': '104'}, {'at': float('nan')},
            {'head': 42}, {'via': 'post-tool-use'}, {'source': 'codex'},
        ))
        self.log.write_bytes(self.line() + bad + self.line(at=105, folder=str(self.start)).rstrip(b'\n'))
        self.assertEqual(server.review_folder(self.entry), str(self.work))

    def other_rows(self, size, *, at=102):
        """B553: valid commit-msg rows of another session, `size` bytes or more."""
        row = self.line(session=HELPER_SESSION, at=at)
        return row * (size // len(row) + 1)

    def test_landed_row_far_back_in_the_log_still_names_the_worktree(self):
        # B553 (B481 review 0717c167): 263486 log bytes followed the worker's commit-msg row, and the request named
        # the startup checkout.
        for size in (262_144, 263_486, 1_500_000):
            with self.subTest(size=size):
                self.log.write_bytes(self.line() + self.other_rows(size))
                self.assertEqual(server.review_folder(self.entry), str(self.work))

    def test_landed_row_in_the_rotated_log_still_names_the_worktree(self):
        # B553: commit_gate._log moves the log to commit-gate.log.1 above LOG_BYTES.
        self.rotated.write_bytes(self.rotation_marker(99) + self.line() + self.other_rows(10_000))
        self.log.write_bytes(self.rotation_marker(103) + self.other_rows(10_000) + self.other_rows(10_000, at=104))
        self.assertEqual(server.review_folder(self.entry), str(self.work))
        rows, horizon = server.review_gate_records()
        self.assertEqual(horizon, 99)
        self.assertEqual([row['at'] for row in rows['claude', HELPER_SESSION]], [104, 102])

    def test_legacy_rotated_log_holds_even_with_a_landed_row(self):
        self.rotated.write_bytes(self.line())
        self.log.write_bytes(self.rotation_marker(150))
        self.assert_unconfirmed_target(reason='log')

    def test_first_rotation_of_a_log_without_markers_keeps_full_coverage(self):
        # B553: the live log was never rotated. Its first rotation moves it to .1 with no marker; the new log's
        # marker says that no file was discarded.
        self.rotated.write_bytes(self.line(at=50, **self.start_check) + self.line())
        self.log.write_bytes(self.rotation_marker(300, horizon=0))
        self.assertEqual(server.review_folder(self.entry), str(self.work))
        self.rotated.write_bytes(self.line(at=50, **self.start_check))
        self.assertEqual(server.review_folder(self.entry), str(self.start))

    def test_legacy_rotated_log_bounds_its_horizon_by_its_first_row(self):
        self.rotated.write_bytes(self.line(at=50, **self.start_check))
        self.log.write_bytes(self.rotation_marker(800))
        self.assert_unconfirmed_target(reason='log')  # threshold 100 < 50 + REVIEW_GATE_LEGACY_SLACK
        with patch.object(server.agents, 'started_ms', return_value=651_000):
            self.assertEqual(server.review_folder(self.entry), str(self.start))
            self.assertEqual(server.review_gate_records()[1], 650)
        self.rotated.write_bytes(b'{broken\n')
        self.assertEqual(server.review_gate_records()[1], float('inf'))

    def test_rotation_horizon_must_cover_the_threshold_to_fall_back(self):
        self.log.write_bytes(self.rotation_marker(200))
        self.rotated.write_bytes(self.rotation_marker(150))
        self.assert_unconfirmed_target(reason='log')
        self.rotated.write_bytes(self.rotation_marker(99))
        self.assertEqual(server.review_folder(self.entry), str(self.start))

    def test_landed_row_must_reach_the_horizon_to_bind(self):
        self.log.write_bytes(self.rotation_marker(200))
        self.rotated.write_bytes(self.rotation_marker(150) + self.line(at=149))
        self.assert_unconfirmed_target(reason='log')
        self.rotated.write_bytes(self.rotation_marker(150) + self.line(at=150))
        self.assertEqual(server.review_folder(self.entry), str(self.work))

    def test_log_gap_falls_back_in_a_repository_without_the_hook(self):
        # A commit there can leave no row, so a hold may never end.
        self.log.write_bytes(self.rotation_marker(200))
        self.rotated.write_bytes(self.rotation_marker(150))
        self.assert_unconfirmed_target(reason='log')
        hook = self.start / '.git' / 'hooks' / 'commit-msg'
        self.assertTrue(server.commit_gate.hook_writes_rows(str(self.start)))
        for change in ('not ready', 'removed'):
            with self.subTest(change=change):
                if change == 'removed':
                    hook.unlink()
                else:
                    hook.write_text(hook.read_text().replace('exec /bin/sh ', 'exec /bin/sh /missing/'))
                self.assertEqual(server.review_folder(self.entry), str(self.start))
                follow_up = {**self.entry, 'review_after': 100, 'review_folder': str(self.start)}
                self.assertEqual(server.review_folder(follow_up), str(self.start))
                with patch('server.open', side_effect=PermissionError, create=True):
                    self.assertEqual(server.review_folder(self.entry), str(self.start))
        not_git = self.start.parent / 'not git'
        not_git.mkdir()
        self.assertEqual(server.review_folder({**self.entry, 'cwd': str(not_git)}), str(not_git))

    def test_log_gap_holds_when_git_cannot_tell_about_the_hook(self):
        self.log.write_bytes(self.rotation_marker(200))
        self.rotated.write_bytes(self.rotation_marker(150))
        self.git('rev-parse', '--git-path', 'hooks')  # The real call works; only the timed-out one is unknown.
        with patch.object(server.commit_gate, '_git', return_value=None):
            self.assert_unconfirmed_target(reason='log')

    def test_unreadable_gate_log_holds_review(self):
        self.log.write_bytes(self.line())
        with patch('server.open', side_effect=PermissionError, create=True):
            self.assert_unconfirmed_target(reason='log')
            target, git_dir = server._review_target(self.entry)
            self.assertEqual((target.attempt, git_dir), ('log:inf', None))
            self.assertIsNone(target.folder)

    def test_missing_current_with_rotated_log_holds_review(self):
        self.rotated.write_bytes(self.rotation_marker(99) + self.line())
        self.assert_unconfirmed_target(reason='log')

    def test_rotation_during_read_retries_with_both_new_logs(self):
        self.rotated.write_bytes(self.rotation_marker(90))
        self.log.write_bytes(self.rotation_marker(99))
        read = server._read_review_gate_log
        reads = []

        def read_then_rotate(path):
            data = read(path)
            reads.append(path)
            if len(reads) == 1:
                os.replace(self.log, self.rotated)
                self.log.write_bytes(self.rotation_marker(150) + self.line(at=151))
            return data

        with patch.object(server, '_read_review_gate_log', side_effect=read_then_rotate):
            self.assertEqual(server.review_folder(self.entry), str(self.work))
        self.assertEqual(reads, [self.log, self.rotated] * 2)

    def test_whole_log_is_cached_until_metadata_changes(self):
        self.log.write_bytes(self.line() + b'x' * 2_000_000 + b'\n' + self.line(at=100, **self.start_check))
        with patch.object(server, '_read_review_gate_log', wraps=server._read_review_gate_log) as read:
            self.assertEqual(server.review_folder(self.entry), str(self.work))
            self.assertEqual(server.review_folder(self.entry), str(self.work))
            read.assert_called_once_with(self.log)
        info = self.log.stat()
        self.log.write_bytes(self.log.read_bytes().replace(self.line(), self.line(session='x' * len(SESSION))))
        self.assertEqual(self.log.stat().st_size, info.st_size)
        os.utime(self.log, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
        with patch.object(server, '_read_review_gate_log', wraps=server._read_review_gate_log) as read:
            self.assertEqual(server.review_folder(self.entry), str(self.start))
            self.assertEqual(server.review_folder(self.entry), str(self.start))
            read.assert_called_once_with(self.log)

    def test_resumed_or_unknown_sessions_do_not_inherit_a_commit_folder(self):
        self.log.write_bytes(self.line(at=99) + self.line(at=100))
        self.assertEqual(server.review_folder(self.entry), str(self.start))
        with self.log.open('ab') as stream:
            stream.write(self.line(at=100.001))
        self.assertEqual(server.review_folder(self.entry), str(self.work))
        for fields in ({'agent': 'antigravity'}, {'thread': 'pending-13-1234'}, {'pending_conversation': True},
                       {'process_start': ''}, {'codex_unresolved': True}):
            with self.subTest(fields=fields):
                self.assertEqual(server.review_folder({**self.entry, **fields}), str(self.start))
        with patch.object(server.agents, 'started_ms', side_effect=ValueError('Invalid process start')):
            self.assertEqual(server.review_folder(self.entry), str(self.start))

    def test_request_checklist_and_approval_use_the_commit_worktree(self):
        self.entry['writable'] = True
        reviewer = {'id': '%12', 'agent': 'codex', 'thread': '0f8fad5b-d9cb-469f-a165-70867728950e', 'writable': True}
        root = self.work.parent
        self.enterContext(patch.object(review_links, 'FILE', root / 'review-links.json'))
        self.enterContext(patch.object(review_links, '_last_sent', {}))
        self.enterContext(patch.object(review_links.audit, 'record'))
        self.enterContext(patch.object(server, 'REVIEW_SCOPES', {}))
        review_links.add(worker=self.entry['id'], reviewer=reviewer['id'], reviewer_thread=reviewer['thread'],
                         name='Fix the bug', agent='claude', worker_thread=SESSION)
        (self.work / 'REVIEW.md').write_text('Review rules\n')
        (self.work / 'docs').mkdir()
        (self.work / 'docs/reliability-checklist.md').write_text(
            '## R1: Check the changed file\n- Paths: ^changed.txt$\n- Check: Read the diff.\n- Incident: B363\n')
        self.git('add', '-A', cwd=self.work)
        self.git('commit', '-qm', 'Review rules and checklist', cwd=self.work)
        self.git('update-ref', 'refs/remotes/origin/main', 'HEAD', cwd=self.work)
        (self.work / 'changed.txt').write_text('Fixed\n')
        self.git('add', 'changed.txt', cwd=self.work)
        check = self.gate_fields(self.work, 'Fix the bug')
        self.git('commit', '-qm', 'Fix the bug', cwd=self.work)
        work_head = self.git('rev-parse', 'HEAD', cwd=self.work)
        self.log.write_bytes(self.line(**check))

        send = Mock()
        answer = None

        def observe(worker_state='Idle'):
            review_links.observe([self.entry, reviewer],
                                 lambda entry: {'state': worker_state if entry is self.entry else 'Idle'},
                                 send, lambda entry: 'I fixed it.\n\nNeeds you: no',  # B1267: a done turn
                                 review_reply=lambda entry, request: answer,
                                 work_mark=server.review_work_mark, **server.REVIEW_GIT_CALLBACKS)

        with own_time(review_links, monotonic=Mock(side_effect=range(0, 1200, 10))):
            observe('Working')
            observe()
            text = send.call_args.args[1]
            self.assertIn(f"Commit under review: {work_head} in '{self.work}'", text)
            self.assertIn(f"git -C '{self.work}' show origin/main:REVIEW.md", text)
            self.assertIn('R1 Check the changed file: Read the diff.', text)
            saved = json.loads(review_links.FILE.read_text())
            link = next(row for row in saved if row.get('reviewer') == reviewer['id'])
            self.assertEqual(link['work_mark'], server.review_work_mark({'cwd': str(self.work)}))
            # Once sent, the approval still checks the worktree named in the request.
            with self.log.open('ab') as stream:
                stream.write(self.line(at=102, **self.start_check))
            answer = f'APPROVED {work_head}'
            observe()
            self.assertEqual(send.call_args.args[0], self.entry)
            self.assertIn(f"git -C '{self.work}' rev-parse HEAD", send.call_args.args[1])
            approval = review_links.approved_commits()[self.entry['id']][reviewer['id']]
            self.assertEqual(approval['commit'], work_head)

            observe('Working')  # The approval's follow-up turn.
            observe()
            answer = None
            observe('Working')
            observe()
            self.assertIn(f'Commit under review: {self.start_head} in {self.start}.', send.call_args.args[1])

            # The folder that the request named has changed HEAD. A different worktree at the old hash
            # cannot make that approval current.
            self.git('commit', '-qm', 'More work', '--allow-empty')
            check = self.gate_fields(self.work, 'More work in the linked worktree')
            self.git('commit', '-qm', 'More work in the linked worktree', '--allow-empty', cwd=self.work)
            self.git('switch', '--detach', self.start_head, cwd=self.work)
            with self.log.open('ab') as stream:
                stream.write(self.line(at=103, **check))
            answer = f'APPROVED {self.start_head}'
            sent = send.call_count
            observe()
            self.assertEqual(send.call_count, sent)
            observe()
            self.assertEqual(send.call_args.args[0], reviewer)
            self.assertIn(f"Commit under review: {self.start_head} in '{self.work}'", send.call_args.args[1])

    def approve_dirty_then_commit(self, commit_in_review_folder):
        """Approve uncommitted work in the review folder, then commit either there or in a third worktree."""
        reviewer = {'id': '%12', 'agent': 'codex', 'thread': '0f8fad5b-d9cb-469f-a165-70867728950e', 'writable': True}
        root = self.work.parent
        self.entry['writable'] = True
        self.enterContext(patch.object(review_links, 'FILE', root / 'review-links.json'))
        self.enterContext(patch.object(review_links, '_last_sent', {}))
        self.enterContext(patch.object(review_links.audit, 'record'))
        self.enterContext(patch.object(server, 'REVIEW_SCOPES', {}))
        review_links.add(worker=self.entry['id'], reviewer=reviewer['id'], reviewer_thread=reviewer['thread'],
                         name='Fix the bug', agent='claude', worker_thread=SESSION)
        third = root / 'third worktree'
        self.git('worktree', 'add', '-qb', 'third', str(third))
        (self.work / 'changed.txt').write_text('Fixed\n')  # Uncommitted work in the review folder.
        self.git('add', 'changed.txt', cwd=self.work)
        work_head = self.git('rev-parse', 'HEAD', cwd=self.work)
        self.log.write_bytes(self.line())
        send = Mock()
        answer = None

        def observe(worker_state='Idle'):
            review_links.observe([self.entry, reviewer],
                                 lambda entry: {'state': worker_state if entry is self.entry else 'Idle'},
                                 send, lambda entry: 'I fixed it.\n\nNeeds you: no',
                                 review_reply=lambda entry, request: answer,
                                 work_mark=server.review_work_mark, **server.REVIEW_GIT_CALLBACKS)

        with own_time(review_links, time=lambda: 101.5, monotonic=Mock(side_effect=range(0, 1200, 10))):
            # B1267: a done turn asks only for a clean commit. Resume asks for the uncommitted work since the hold.
            observe('Working')
            self.assertTrue(review_links.hold(self.entry['id']))
            observe()
            self.assertTrue(review_links.resume(self.entry['id']))
            observe()
            self.assertIn(f"Commit under review: {work_head} in '{self.work}' plus uncommitted changes",
                          send.call_args.args[1])
            answer = f'APPROVED {work_head}'
            observe()
            self.assertEqual(send.call_args.args[0], self.entry)  # The approval of uncommitted work reached the tab.
            answer = None
            if commit_in_review_folder:
                folder = self.work
            else:
                folder = third
                (folder / 'other.txt').write_text('Other work\n')
                self.git('add', 'other.txt', cwd=folder)
                self.git('restore', '--staged', 'changed.txt', cwd=self.work)
                (self.work / 'changed.txt').unlink()
            check = self.gate_fields(folder, 'Commit')
            self.git('commit', '-qm', 'Commit', cwd=folder)
            with self.log.open('ab') as stream:
                stream.write(self.line(at=102, **check))
            observe('Working')
            observe()
            text = send.call_args.args[1]
            self.assertEqual(send.call_args.args[0], reviewer)
            self.assertIn(f"Commit under review: {self.git('rev-parse', 'HEAD', cwd=folder)} in '{folder}'", text)
            return work_head, text

    def test_confirm_note_only_for_the_folder_the_approval_covered(self):
        work_head, text = self.approve_dirty_then_commit(commit_in_review_folder=True)
        self.assertIn(f'You approved this work as commit {work_head[:12]} plus uncommitted changes.', text)

    def test_no_confirm_note_for_a_commit_in_another_worktree(self):
        work_head, text = self.approve_dirty_then_commit(commit_in_review_folder=False)
        self.assertNotIn('plus uncommitted changes', text)

    def test_idle_close_reads_scope_even_when_the_fingerprint_matches_cache(self):
        clean = dict(commit=self.start_head, dirty=False, folder=str(self.start))
        edited = dict(clean, dirty=True)
        with patch.object(server, 'REVIEW_SCOPES', {}), \
                patch.object(server.review_scope, 'fingerprint', return_value='same'), \
                patch.object(server.review_scope, 'scope', side_effect=[clean, edited]) as snapshot:
            self.assertFalse(server.review_scope_of(self.entry)['dirty'])
            self.assertFalse(server.review_scope_of(self.entry)['dirty'])
            snapshot.assert_called_once()
            self.assertTrue(server.HELPER_CLOSER.scope(self.entry)['dirty'])
            self.assertEqual(snapshot.call_count, 2)

    def test_idle_close_scope_omits_review_metadata(self):
        with patch.object(server.review_scope, 'checklist') as checklist, \
                patch.object(server.review_scope, 'ui_paths') as ui_paths:
            scope = server.HELPER_CLOSER.scope(self.entry)
        self.assertEqual(scope, dict(commit=self.start_head, dirty=False, folder=str(self.start),
                                     mark=server.review_scope.fingerprint(self.start),
                                     git_dir=self.start_check['git_dir']))
        checklist.assert_not_called()
        ui_paths.assert_not_called()

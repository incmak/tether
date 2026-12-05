"""Review folder selection with a private gate log and real Git worktrees."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import review_links
import review_scope
import server
from own_time import own_time
from test_commit_msg_hook import EXITED_GIT_IDENTITY


SESSION = '17b9c72a-a916-46a0-bc10-bc41a8c6249a'
HELPER_SESSION = '93a629d1-5df4-47e3-8de2-a56da161ceb4'


class ReviewFolderTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.log = root / 'gate.log'
        self.rotated = self.log.with_name(self.log.name + '.1')
        self.enterContext(patch.object(server.paths, 'CACHE', root / 'cache'))
        self.start = root / 'start'
        self.work = root / 'other worktree'
        self.git('init', '-q', '-b', 'main', str(self.start), cwd=root)
        self.start_check = self.gate_fields(self.start, 'Start', unborn=True)
        self.git('commit', '-qm', 'Start', '--allow-empty')
        self.start_head = self.git('rev-parse', 'HEAD')
        self.git('worktree', 'add', '-qb', 'work', str(self.work))
        self.work_attempt_at = time.time()
        self.work_check = self.gate_fields(self.work, 'Work')
        self.git('commit', '-qm', 'Work', '--allow-empty', cwd=self.work)
        self.entry = {'id': '%13', 'agent': 'claude', 'thread': SESSION, 'cwd': str(self.start),
                      'process_start': '1234'}
        self.enterContext(patch.object(server.paths, 'COMMIT_GATE_LOG', self.log))
        self.enterContext(patch.object(server.agents, 'started_ms', return_value=100_000))
        # B553: a log gap holds a request only where the Tether commit-msg hook writes rows for new commits.
        server.commit_gate.install_hook(str(self.start), gate=Path(server.commit_gate.__file__).resolve(),
                                        python=sys.executable)

    def gate_fields(self, folder, message='Aborted attempt', *, unborn=False):
        path = Path(self.git('rev-parse', '--absolute-git-dir', cwd=folder))
        info = path.stat()
        key = server.commit_gate._message_key(create=True)
        return {'folder': str(folder), 'head': None if unborn else self.git('rev-parse', 'HEAD', cwd=folder),
                'tree': self.git('write-tree', cwd=folder), 'reflog': server.commit_gate._head_reflog_position(folder),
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

    def line(self, **fields):
        return (json.dumps({'event': 'check', 'via': 'commit-msg', 'source': 'claude', 'session': SESSION,
                            'at': 101, **self.work_check, **fields}) + '\n').encode()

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
                    self.assertEqual(server._review_target(self.entry), str(folder))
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
        self.assertEqual(server.review_folder(self.entry), str(self.start))

    def test_command_that_turns_its_folder_into_a_worktree_writes_no_binding(self):
        # B688 review 1: PreToolUse saw the folder inside the main checkout; the commit landed in a new worktree.
        self.remove_commit_msg_hook()
        self.git('config', 'commit.gpgsign', 'false')
        self.tool_commit(f'git -C {shlex.quote(str(self.work))} commit --allow-empty -qm Real', 101)
        self.assertEqual(server.review_folder(self.entry), str(self.work))
        inner = self.start / 'wt' / 'x'
        inner.mkdir(parents=True)
        row = self.tool_commit(f'cd {shlex.quote(str(inner))} && git worktree add -q . -b feat && '
                               'git commit --allow-empty -qm Inner', 103)
        self.assertFalse({'folder', 'git_dir', 'commit'} & row.keys())
        self.assertEqual(server.review_folder(self.entry), str(self.work))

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

    def rewrite_reflog(self, row, *options):
        self.git('reflog', 'expire', *options, '--all', cwd=row['folder'])
        live = server.commit_gate._head_reflog_position(row['folder'])
        self.assertNotEqual(live['ino'], row['reflog']['ino'])

    def test_landed_commit_is_confirmed_after_reflog_rewrite(self):
        row = dict(self.gate_fields(self.start, 'Second commit'), at=time.time())
        self.git('commit', '--allow-empty', '-qm', 'Second commit')
        self.assertIs(server.commit_gate.record_landed(row), True)
        self.rewrite_reflog(row, '--expire=never')
        self.assertIs(server.commit_gate.record_landed(row), True)
        self.git('commit', '--allow-empty', '-qm', 'Descendant')
        self.assertIs(server.commit_gate.record_landed(row), True)

    def test_landed_worktree_merge_is_confirmed_after_reflog_rewrite(self):
        self.git('commit', '--allow-empty', '-qm', 'Other branch')
        row = dict(self.gate_fields(self.work, 'Merge from main'), at=time.time(),
                   verdict='skip', reason='merge', merge_heads=[self.git('rev-parse', 'HEAD')])
        self.git('merge', '--no-ff', '-m', 'Merge from main', 'main', cwd=self.work)
        self.assertIs(server.commit_gate.record_landed(row), True)
        self.rewrite_reflog(row, '--expire=never')
        self.assertIs(server.commit_gate.record_landed(row), True)

    def test_aborted_commit_is_uncertain_after_reflog_rewrite(self):
        row = dict(self.gate_fields(self.work), at=time.time())
        self.assertIs(server.commit_gate.record_landed(row), False)
        self.rewrite_reflog(row, '--expire=never')
        self.assertIsNone(server.commit_gate.record_landed(row))

    def test_replaced_reflog_ignores_an_older_identical_landing(self):
        message = 'Same commit'
        old_at = int(time.time()) - 120
        previous = {**os.environ, 'GIT_COMMITTER_DATE': f'{old_at} +0000'}
        for reset_at in (old_at, old_at - 1):
            with self.subTest(reset_at=reset_at):
                self.git('commit', '--allow-empty', '-qm', message, env=previous)
                self.git('reset', '--hard', 'HEAD^',
                         env={**previous, 'GIT_COMMITTER_DATE': f'{reset_at} +0000'})
                row = dict(self.gate_fields(self.start, message), at=old_at + 0.5)
                self.assertIs(server.commit_gate.record_landed(row), False)
                self.rewrite_reflog(row, '--expire=never')
                self.assertIsNone(server.commit_gate.record_landed(row))
                self.assertIsNone(server.commit_gate.record_landed(dict(row, at=old_at + 1.5)))

        # A landing after the last return to HEAD can still be confirmed within the hook's second.
        row = dict(self.gate_fields(self.start, message), at=old_at + 0.5)
        self.git('commit', '--allow-empty', '-qm', message, env=previous)
        self.rewrite_reflog(row, '--expire=never')
        self.assertIs(server.commit_gate.record_landed(row), True)

    def test_replaced_reflog_cannot_confirm_an_old_match_when_the_reset_was_pruned(self):
        at = int(time.time()) - 120
        message = 'Same commit'
        same_second = {**os.environ, 'GIT_COMMITTER_DATE': f'{at} +0000'}
        self.git('commit', '--allow-empty', '-qm', message, env=same_second)
        self.git('commit', '--allow-empty', '-qm', 'Descendant', env=same_second)
        self.git('reset', '--hard', self.start_head,
                 env={**same_second, 'GIT_COMMITTER_DATE': f'{at - 60} +0000'})
        row = dict(self.gate_fields(self.start, message), at=at + 0.5)
        self.assertIs(server.commit_gate.record_landed(row), False)

        self.rewrite_reflog(row, f'--expire=@{at - 30}', '--expire-unreachable=never')

        messages = self.git('reflog', '--format=%gs').splitlines()
        self.assertEqual(messages[:2], ['commit: Descendant', f'commit: {message}'])
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.start_head)
        self.assertIsNone(server.commit_gate.record_landed(row))

    def test_replaced_reflog_cannot_confirm_a_landing_that_was_reset_away(self):
        message = 'Landed commit'
        row = dict(self.gate_fields(self.work, message), at=time.time())
        self.git('commit', '--allow-empty', '-qm', message, cwd=self.work)
        self.git('commit', '--allow-empty', '-qm', 'Descendant', cwd=self.work)
        self.git('reset', '--hard', self.start_head, cwd=self.work)
        self.assertIs(server.commit_gate.record_landed(row), True)

        self.rewrite_reflog(row, '--expire=never')

        self.assertIsNone(server.commit_gate.record_landed(row))

    def test_replaced_reflog_needs_a_usable_hook_time_and_ident_timestamp(self):
        row = self.work_check
        self.rewrite_reflog(row, '--expire=never')
        self.assertIsNone(server.commit_gate.record_landed(row))
        for at in (None, '1600000000', True, float('inf'), float('nan')):
            with self.subTest(at=at):
                self.assertIsNone(server.commit_gate.record_landed(dict(row, at=at)))
        path = Path(row['git_dir']['path']) / 'logs' / 'HEAD'
        prefix, sep, ident = path.read_bytes().rpartition(b'> ')
        _, _, suffix = ident.partition(b' ')
        path.write_bytes(prefix + sep + b'bad ' + suffix)
        self.assertIsNone(server.commit_gate.record_landed(dict(row, at=self.work_attempt_at)))

    def test_pruned_landing_is_uncertain_after_reflog_rewrite(self):
        row = dict(self.work_check, at=self.work_attempt_at)
        self.git('reset', '--hard', row['head'], cwd=self.work)
        self.assertIs(server.commit_gate.record_landed(row), True)
        self.rewrite_reflog(row, '--expire=now', '--expire-unreachable=now')
        self.assertIsNone(server.commit_gate.record_landed(row))

    def test_replaced_reflog_reads_only_complete_entries_in_the_tail(self):
        row = dict(self.work_check, at=self.work_attempt_at)
        self.rewrite_reflog(row, '--expire=never')
        path = Path(row['git_dir']['path']) / 'logs' / 'HEAD'
        last = path.read_bytes().splitlines(keepends=True)[-1]
        with patch.object(server.commit_gate, 'REFLOG_BYTES', len(last) + 10):
            self.assertIs(server.commit_gate.record_landed(row), True)
        with patch.object(server.commit_gate, 'REFLOG_BYTES', len(last) - 1):
            self.assertIsNone(server.commit_gate.record_landed(row))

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
        deadline = float('inf')
        self.assertIs(server._review_gate_landed(row, deadline=deadline), True)
        self.git('worktree', 'move', str(self.work), str(self.work.parent / 'moved'))
        self.git('worktree', 'add', '-qb', 'replacement', str(self.work), 'work')
        # Git kept the original metadata directory intact. Stat alone still finds the old inode.
        identity = self.work_check['git_dir']
        self.assertEqual(Path(identity['path']).stat().st_ino, identity['ino'])
        with patch.object(server.commit_gate, '_git', wraps=server.commit_gate._git) as git:
            self.assertIsNone(server._review_gate_landed(row, deadline=deadline))
            self.assert_unconfirmed_target()
            git.assert_not_called()
        with patch.object(server, 'REVIEW_GATE_LANDED', {}):
            self.assertIsNone(server._review_gate_landed(row, deadline=deadline))
            self.assert_unconfirmed_target()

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
        reflog = server.commit_gate._head_reflog_position(self.work)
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
                self.assertEqual(server.commit_gate._head_reflog_position(self.work), reflog)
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

    def test_landing_cache_does_not_confirm_a_same_time_row_with_another_message(self):
        self.log.write_bytes(self.line())
        row, = server.review_gate_records()[0]['claude', SESSION]
        deadline = float('inf')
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
            self.assertEqual(server._review_target(self.entry).attempt, 'log:inf')
            self.assertIsNone(server._review_target(self.entry).folder)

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
        with patch('server.open', wraps=open, create=True) as opened, self.log.open('rb') as stream, \
                patch.object(stream, 'read', wraps=stream.read) as read:
            opened.return_value = stream
            self.assertEqual(server.review_folder(self.entry), str(self.work))
            self.assertEqual(server.review_folder(self.entry), str(self.work))
            opened.assert_called_once()
            read.assert_called_once_with()
        info = self.log.stat()
        self.log.write_bytes(self.log.read_bytes().replace(self.line(), self.line(session='x' * len(SESSION))))
        self.assertEqual(self.log.stat().st_size, info.st_size)
        os.utime(self.log, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
        with patch('server.open', wraps=open, create=True) as opened:
            self.assertEqual(server.review_folder(self.entry), str(self.start))
            self.assertEqual(server.review_folder(self.entry), str(self.start))
            opened.assert_called_once()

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
                                 send, lambda entry: 'I fixed it.', review_reply=lambda entry, request: answer,
                                 scope=server.review_scope_of, commit=server.review_commit,
                                 work_mark=server.review_work_mark)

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
                                 send, lambda entry: 'I fixed it.', review_reply=lambda entry, request: answer,
                                 scope=server.review_scope_of, commit=server.review_commit,
                                 work_mark=server.review_work_mark)

        with own_time(review_links, time=lambda: 101.5, monotonic=Mock(side_effect=range(0, 1200, 10))):
            observe('Working')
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
                                     mark=server.review_scope.fingerprint(self.start)))
        checklist.assert_not_called()
        ui_paths.assert_not_called()

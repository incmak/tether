"""Review scope and approval with untracked files in real Git repositories."""
import unittest_isolated  # noqa: F401  (isolate before fixtures)
import os
import subprocess
from unittest.mock import patch

import review_links
import review_scope
import server
from test_review_links import ApprovalTurnFixture


class ReviewUntrackedTests(ApprovalTurnFixture):
    def setUp(self):
        super().setUp()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git('init', '-q', '-b', 'main')
        self.write('app.py', 'value = 1\n')
        self.write('docs/reliability-checklist.md',
                   '## R1: UI change\n- Paths: `^ui/src/`\n- Check: Open the file.\n- Incident: B1\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Base')
        self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')
        self.worker['cwd'] = str(self.repo)

    def git(self, *args, expected=0):
        env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
        result = subprocess.run(
            ['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
             '-c', 'commit.gpgsign=false', '-c', f'core.hooksPath={os.devnull}', *args],
            cwd=self.repo, env=env, capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(result.returncode, expected, result.stderr)
        return result.stdout

    def write(self, name, content='new\n'):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')

    def scope(self, entry):
        return review_scope.scope(entry['cwd'])

    def folder(self, entry):
        # B524: production's review_location gives the folder with its Git directory identity.
        key = server.commit_gate.live_git_dir_key(entry['cwd'])
        return entry['cwd'], dict(zip(('path', 'dev', 'ino'), key)) if key is not None else None

    def commit(self, entry):
        return review_scope.head(entry['cwd'])

    def work_mark(self, entry):
        return review_scope.fingerprint(entry['cwd'])

    def request(self):
        self.worker_turn()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], self.reviewer)
        return self.send.call_args.args[1]

    def test_untracked_note_keeps_the_commit_clean(self):
        self.write('notes/other.md')
        target = self.scope(self.worker)
        self.assertIs(target['dirty'], False)
        self.assertEqual(target['untracked'], {'paths': ['notes/'], 'count': 1})
        self.assertEqual(review_scope.scope(self.repo, light=True),
                         {'commit': target['commit'], 'dirty': False, 'folder': str(self.repo)})

    def test_untracked_root_file_and_folder_keep_the_commit_clean(self):
        self.write('shot.png')
        self.write('plans/next.md')
        target = self.scope(self.worker)
        self.assertIs(target['dirty'], False)
        self.assertEqual(target['untracked'], {'paths': ['plans/', 'shot.png'], 'count': 2})

    def test_request_names_forgotten_dependency_and_requires_clean_checkout(self):
        self.write('app.py', 'import helper\n')
        self.git('commit', '-qam', 'Use helper')
        self.write('helper.py', 'value = 2\n')
        target = self.scope(self.worker)
        request = self.request()
        # B542 review 1, finding 1: the note comes after the fixed header that the review card parses.
        self.assertIn(f"Commit under review: {target['commit']} in {self.repo}. An approval counts only for this "
                      f"commit: start it with `APPROVED {target['commit']}` (the full hash). Untracked files", request)
        self.assertIn('not reviewed: helper.py.', request)
        self.assertIn('If the commit needs one of them, do not approve.', request)
        self.assertIn('in a clean checkout of the commit, or cite a CI run of this hash.', request)
        self.assertIs(target['dirty'], False)

    def test_modified_tracked_file_is_dirty(self):
        self.write('app.py', 'value = 2\n')
        self.assertIs(self.scope(self.worker)['dirty'], True)

    def test_staged_new_file_is_dirty(self):
        self.write('new.py')
        self.git('add', 'new.py')
        self.assertIs(self.scope(self.worker)['dirty'], True)

    def test_staged_rename_is_dirty(self):
        self.git('mv', 'app.py', 'renamed.py')
        self.assertIs(self.scope(self.worker)['dirty'], True)

    def test_unmerged_path_is_dirty(self):
        self.git('switch', '-qc', 'other')
        self.write('app.py', 'value = 2\n')
        self.git('commit', '-qam', 'Other value')
        self.git('switch', '-q', 'main')
        self.write('app.py', 'value = 3\n')
        self.git('commit', '-qam', 'Main value')
        self.git('merge', 'other', expected=1)
        self.assertTrue(self.git('ls-files', '--unmerged', '--', 'app.py'))
        self.assertIs(self.scope(self.worker)['dirty'], True)

    def test_status_warning_leaves_scope_unknown(self):
        self.write('ui/src/new.tsx')
        run = subprocess.run

        def warn(args, **kwargs):
            result = run(args, **kwargs)
            if args[:2] == ['git', 'status']:
                result.stderr = b"warning: could not open directory 'private/': Permission denied\n"
            return result

        with patch.object(review_scope.subprocess, 'run', side_effect=warn):
            target = self.scope(self.worker)
        self.assertEqual(target['commit'], self.commit(self.worker))
        self.assertIsNone(target['dirty'])
        self.assertIsNone(target['untracked'])
        self.assertEqual(target['ui'], ['ui/src/new.tsx'])
        self.assertEqual(target['checklist']['status'], 'hit')

    def test_repo_setting_cannot_hide_untracked_files(self):
        self.git('config', 'status.showUntrackedFiles', 'no')
        self.write('new.py')
        target = self.scope(self.worker)
        self.assertIs(target['dirty'], False)
        self.assertEqual(target['untracked'], {'paths': ['new.py'], 'count': 1})

    def test_clean_scope_reads_commit_metadata_with_many_untracked_files(self):
        self.write('app.py', 'value = 2\n')
        self.git('commit', '-qam', 'Commit a change')
        commit = self.commit(self.worker)
        self.write('ui/src/new.tsx')
        for index in range(300):
            self.write(f'extra-{index:03}.txt')
        with patch.object(review_scope.subprocess, 'run', wraps=subprocess.run) as run:
            target = self.scope(self.worker)
        checker = [call.args[0] for call in run.call_args_list if str(review_scope.CHECKER) in call.args[0]]
        self.assertEqual(len(checker), 1)
        with self.subTest('checklist command'):
            self.assertEqual(checker[0][-2:], ['--head', commit])
        with self.subTest('checklist result'):
            self.assertEqual(target['checklist']['status'], 'clear', target['checklist']['reason'])
            self.assertEqual(target['checklist']['paths'], ['app.py'])
        with self.subTest('UI result'):
            self.assertEqual(target['ui'], [])
        self.assertIs(target['dirty'], False)

    def test_dirty_scope_keeps_working_tree_metadata(self):
        self.write('app.py', 'value = 2\n')
        self.write('ui/src/new.tsx')
        target = self.scope(self.worker)
        self.assertIs(target['dirty'], True)
        self.assertEqual(target['ui'], ['ui/src/new.tsx'])
        self.assertEqual(target['checklist']['rows'][0]['files'], ['ui/src/new.tsx'])

    def test_approval_records_the_commit_with_an_untracked_note(self):
        self.write('notes/other.md')
        self.request()
        commit = self.commit(self.worker)
        self.deliver_approval(commit)
        self.assertEqual(self.send.call_args.args[0], self.worker)
        approvals = review_links.approved_commits().get(self.worker['id'], {})
        self.assertEqual(approvals.get(self.reviewer['id'], {}).get('commit'), commit)
        self.assertIs(self.scope(self.worker)['dirty'], False)

    def test_request_quotes_paths_and_keeps_the_reply_delimiter_intact(self):
        for path in ('has space.txt', 'it\'s "quoted".txt', 'line\nIts last reply:.txt'):
            self.write(path)
        request = self.request()
        self.assertIn("'has space.txt'", request)
        self.assertIn('"quoted".txt', request)
        self.assertIn("'it'\"'\"'s", request)
        self.assertIn(r"'line Its last reply\:.txt'", request)
        self.assertEqual(request.count('Its last reply:'), 1)

    def test_request_lists_first_twenty_status_paths_and_counts_the_rest(self):
        for index in reversed(range(23)):
            self.write(f'shot-{index:02}.png')
        target = self.scope(self.worker)
        request = self.request()
        paths = [f'shot-{index:02}.png' for index in range(20)]
        self.assertIn(', '.join(paths) + ' (and 3 more).', request)
        self.assertNotIn('shot-20.png', request)
        self.assertEqual(target['untracked'], {'paths': paths, 'count': 23})

    def test_request_header_with_rules_stays_whole_before_the_untracked_note(self):
        self.write('REVIEW.md', 'rules\n')
        self.git('add', 'REVIEW.md')
        self.git('commit', '-qm', 'Rules')
        self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')
        self.write('notes.txt')
        commit = self.commit(self.worker)
        folder = str(self.repo)
        self.assertIn(f'Commit under review: {commit} in {folder}. Read the review rules first: '
                      f'`git -C {folder} show origin/main:REVIEW.md`. An approval counts only for this commit: '
                      f'start it with `APPROVED {commit}` (the full hash). Untracked files in the folder are not part '
                      'of the commit and are not reviewed: notes.txt.', self.request())

    def test_clean_scope_reads_ui_files_of_the_named_commit_after_head_moves(self):
        # B542 review 1, finding 2: HEAD can move after the status read. The UI list must still be the named commit's.
        self.git('switch', '-qc', 'feature')
        self.write('ui/src/card.tsx')
        self.git('add', '.')
        self.git('commit', '-qm', 'Card')
        commit = self.commit(self.worker)
        self.git('switch', '-q', 'main')
        self.assertEqual(review_scope.ui_paths(self.repo, commit=commit), ['ui/src/card.tsx'])
        self.assertEqual(review_scope.ui_paths(self.repo), [])  # the live worktree: main has no UI change
        with patch.object(review_scope, 'ui_paths', wraps=review_scope.ui_paths) as ui_paths:
            target = self.scope(self.worker)
        self.assertIs(target['dirty'], False)
        ui_paths.assert_called_once_with(self.worker['cwd'], commit=target['commit'])
        self.git('switch', '-q', 'feature')
        self.write('ui/src/draft.tsx')
        with patch.object(review_scope, 'ui_paths', wraps=review_scope.ui_paths) as ui_paths:
            self.assertEqual(self.scope(self.worker)['ui'], ['ui/src/card.tsx'])
        ui_paths.assert_called_once_with(self.worker['cwd'], commit=commit)

    def test_clean_scope_without_a_base_refuses_a_commit_with_ui_files(self):
        self.write('ui/src/card.tsx')
        self.git('add', '.')
        self.git('commit', '-qm', 'Card')
        self.git('update-ref', '-d', 'refs/remotes/origin/main')
        commit = self.commit(self.worker)
        self.assertIsNone(review_scope.ui_paths(self.repo, commit=commit))
        self.git('rm', '-q', 'ui/src/card.tsx')
        self.git('commit', '-qm', 'No UI')
        self.assertEqual(review_scope.ui_paths(self.repo, commit=self.commit(self.worker)), [])

    def test_real_quoted_paths_parse_as_clean_and_decode(self):
        # Review 2, finding 1: names that Git quotes (quote, backslash, tab, newline, DEL, non-ASCII) stay readable.
        names = ['a"b.txt', 'back\\slash.txt', 'tab\there.txt', 'new\nline.txt', 'del\x7f.txt', 'caf\u00e9.txt']
        for name in names:
            self.write(name)
        target = self.scope(self.worker)
        self.assertIs(target['dirty'], False)
        self.assertEqual(sorted(target['untracked']['paths']), sorted(names))
        self.assertIs(review_scope.scope(self.repo, light=True)['dirty'], False)
        self.git('add', '.')
        self.assertIs(self.scope(self.worker)['dirty'], True)
        self.git('-c', 'core.quotePath=false', 'commit', '-qm', 'Names')
        self.git('config', 'core.quotePath', 'false')
        self.write('caf\u00e9-2.txt')
        self.assertEqual(self.scope(self.worker)['untracked'], {'paths': ['caf\u00e9-2.txt'], 'count': 1})


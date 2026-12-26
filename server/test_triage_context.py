"""Tests for server/triage_context.py."""
import unittest_isolated  # noqa: F401
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import triage_context


def _ok(stdout=''):
    return SimpleNamespace(returncode=0, stdout=stdout, stderr='')


def _fail(stderr=''):
    return SimpleNamespace(returncode=1, stdout='', stderr=stderr)


class DiffStat(unittest.TestCase):
    def setUp(self):
        with triage_context._diff_lock:
            triage_context._diff_cache.clear()
            triage_context._wt_cache.clear()

    def test_formats_shortstat_and_caches_with_optional_locks(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append((args, kwargs))
            return _ok(' 3 files changed, 42 insertions(+), 11 deletions(-)\n')

        first = triage_context.diff_stat('/repo/a', run=fake_run, now=100.0)
        second = triage_context.diff_stat('/repo/a', run=fake_run, now=120.0)
        self.assertEqual(first, '3 files \u00b7 +42 \u221211')
        self.assertEqual(second, first)
        self.assertEqual(len(calls), 1)
        args, kwargs = calls[0]
        self.assertEqual(args, ['git', '-C', '/repo/a', 'diff', '--shortstat'])
        self.assertEqual(kwargs['timeout'], triage_context.GIT_TIMEOUT)
        self.assertEqual(kwargs['env'].get('GIT_OPTIONAL_LOCKS'), '0')

        # After TTL expiry it runs again.
        third = triage_context.diff_stat('/repo/a', run=fake_run, now=100.0 + triage_context.DIFF_TTL + 1)
        self.assertEqual(third, first)
        self.assertEqual(len(calls), 2)

    def test_singular_and_missing_deltas_and_errors(self):
        self.assertEqual(
            triage_context.diff_stat('/repo/1', run=lambda *a, **k: _ok(' 1 file changed, 5 insertions(+)\n'), now=1.0),
            '1 file \u00b7 +5',
        )
        self.assertEqual(
            triage_context.diff_stat('/repo/2', run=lambda *a, **k: _ok(' 2 files changed, 4 deletions(-)\n'), now=1.0),
            '2 files \u00b7 \u22124',
        )
        self.assertEqual(
            triage_context.diff_stat('/repo/3', run=lambda *a, **k: _ok(''), now=1.0),
            '',
        )
        self.assertEqual(
            triage_context.diff_stat('/repo/4', run=lambda *a, **k: _fail('not a git repo'), now=1.0),
            '',
        )

        def timeout(*a, **k):
            raise subprocess.TimeoutExpired(['git'], 3)

        self.assertEqual(triage_context.diff_stat('/repo/5', run=timeout, now=1.0), '')

    def test_cache_is_bounded_lru(self):
        for i in range(triage_context.MAX_CACHE_ENTRIES + 10):
            triage_context.diff_stat(f'/repo/{i}', run=lambda *a, **k: _ok(''), now=100.0)
        with triage_context._diff_lock:
            self.assertEqual(len(triage_context._diff_cache), triage_context.MAX_CACHE_ENTRIES)
            self.assertNotIn('/repo/0', triage_context._diff_cache)
            self.assertIn(f'/repo/{triage_context.MAX_CACHE_ENTRIES + 9}', triage_context._diff_cache)


class CanonicalBatchKey(unittest.TestCase):
    def _approval(self, **overrides):
        base = {
            'id': 'app-1',
            'actionable': True,
            'showWhole': False,
            'truncated': False,
            'tool': 'Bash',
            'command': 'pytest server/',
            'text': 'Run pytest server/?',
            'options': [
                {'id': 'opt-1', 'text': 'Yes', 'detail': None, 'kind': 'yes'},
                {'id': 'opt-2', 'text': 'No', 'detail': None, 'kind': 'no'},
            ],
        }
        base.update(overrides)
        return {'state': 'Approval', 'approval': base}

    def test_identical_raw_prompt_in_two_worktrees_of_same_repo_matches(self):
        k1, label1, full1 = triage_context.canonical_batch_key(
            {}, self._approval(), '/work/tether', folder='/work/tether-wt1'
        )
        k2, label2, full2 = triage_context.canonical_batch_key(
            {}, self._approval(id='app-2'), '/work/tether', folder='/work/tether-wt2'
        )
        self.assertIsNotNone(k1)
        self.assertEqual(len(k1), 24)
        self.assertEqual(k1, k2)
        self.assertEqual(label1, 'tether: pytest server/')
        self.assertEqual(label1, label2)
        self.assertEqual(full1, 'Bash\npytest server/\nRun pytest server/?')
        self.assertEqual(full1, full2)

    def test_newline_and_double_space_produce_different_keys(self):
        base_key, _, _ = triage_context.canonical_batch_key(
            {}, self._approval(command='pytest server/'), '/work/tether'
        )
        double_space_key, double_space_label, double_space_full = triage_context.canonical_batch_key(
            {}, self._approval(command='pytest  server/'), '/work/tether'
        )
        newline_key, newline_label, newline_full = triage_context.canonical_batch_key(
            {}, self._approval(command='pytest\nserver/'), '/work/tether'
        )
        self.assertIsNotNone(base_key)
        self.assertNotEqual(base_key, double_space_key)
        self.assertNotEqual(base_key, newline_key)
        self.assertNotEqual(double_space_key, newline_key)
        # Labels collapse whitespace for readability, full_text preserves raw content.
        self.assertEqual(double_space_label, 'tether: pytest server/')
        self.assertEqual(newline_label, 'tether: pytest server/')
        self.assertIn('pytest  server/', double_space_full)
        self.assertIn('pytest\nserver/', newline_full)

    def test_different_option_sets_produce_different_keys(self):
        k1, _, _ = triage_context.canonical_batch_key(
            {},
            self._approval(options=[{'id': '1', 'text': 'Yes', 'detail': None, 'kind': 'yes'}]),
            '/work/tether',
        )
        k2, _, _ = triage_context.canonical_batch_key(
            {},
            self._approval(options=[{'id': '1', 'text': 'Yes, always', 'detail': 'Persist', 'kind': 'yes'}]),
            '/work/tether',
        )
        k3, _, _ = triage_context.canonical_batch_key(
            {},
            self._approval(options=[{'id': '2', 'text': 'Yes', 'detail': None, 'kind': 'yes'}]),
            '/work/tether',
        )
        k4, _, _ = triage_context.canonical_batch_key(
            {},
            self._approval(options=[
                {'id': '1', 'text': 'Yes', 'detail': None, 'kind': 'yes'},
                {'id': '2', 'text': 'No', 'detail': None, 'kind': 'no'},
            ]),
            '/work/tether',
        )
        self.assertEqual(len({k1, k2, k3, k4}), 4)

    def test_different_repos_produce_different_keys(self):
        k1, _, _ = triage_context.canonical_batch_key({}, self._approval(), '/work/repo-a')
        k2, _, _ = triage_context.canonical_batch_key({}, self._approval(), '/work/repo-b')
        self.assertIsNotNone(k1)
        self.assertIsNotNone(k2)
        self.assertNotEqual(k1, k2)

    def test_prompt_over_4000_chars_refuses_batching(self):
        ok_cmd = 'x' * (triage_context.MAX_BATCH_TEXT - len('Bash\n\nRun'))
        ok_key, _, ok_full = triage_context.canonical_batch_key(
            {}, self._approval(command=ok_cmd, text='Run'), '/work/tether'
        )
        self.assertIsNotNone(ok_key)
        self.assertEqual(len(ok_full), triage_context.MAX_BATCH_TEXT)

        too_long = 'x' * (triage_context.MAX_BATCH_TEXT + 1)
        self.assertEqual(
            triage_context.canonical_batch_key({}, self._approval(command=too_long), '/work/tether'),
            (None, '', ''),
        )

    def test_rejects_unsafe_approvals(self):
        cases = [
            ('not_approval', {'state': 'Input needed', 'approval': self._approval()['approval']}, '/work/r'),
            ('not_actionable', self._approval(actionable=False), '/work/r'),
            ('missing_id', self._approval(id=''), '/work/r'),
            ('show_whole', self._approval(showWhole=True), '/work/r'),
            ('truncated', self._approval(truncated=True), '/work/r'),
            ('missing_repo', self._approval(), None),
            ('empty_repo', self._approval(), '   '),
            ('empty_text', self._approval(tool='', command='', text='  '), '/work/r'),
            ('no_yes_option', self._approval(options=[{'label': 'Cancel', 'kind': 'no'}]), '/work/r'),
            ('empty_options', self._approval(options=[]), '/work/r'),
        ]
        for name, info, repo in cases:
            with self.subTest(case=name):
                self.assertEqual(triage_context.canonical_batch_key({}, info, repo), (None, '', ''))


class Build(unittest.TestCase):
    def setUp(self):
        with triage_context._diff_lock:
            triage_context._diff_cache.clear()
            triage_context._wt_cache.clear()

    def test_lineage_blast_radius_identities_and_git_optional_locks(self):
        entries = [
            {'id': '%1', 'pane_name': 'Boss', 'tmux_session': '$0'},
            {'id': '%2', 'pane_name': 'Worker Ext', 'owner': '%1', 'thread': 'thr-2', 'holdEpoch': 11, 'tmux_session': '$0'},
            {'id': '%3', 'pane_name': 'Worker WT', 'task': 'Wave 1', 'thread': 'thr-3', 'tmux_session': '$0'},
            {'id': '%4', 'pane_name': 'Worker Shared', 'thread': 'thr-4', 'holdEpoch': 4, 'tmux_session': '$0'},
            {'id': '%5', 'pane_name': 'Worker Unk', 'thread': 'thr-5', 'tmux_session': '$0'},
            {'id': '%6', 'pane_name': 'Idle Tab', 'tmux_session': '$0'},
        ]
        statuses = {
            '%1': {'state': 'Idle'},
            '%2': {
                'state': 'Approval',
                'holdEpoch': 22,
                'approval': {'id': 'a2', 'actionable': True, 'command': 'git push origin main', 'options': [{'label': 'Yes'}]},
            },
            '%3': {'state': 'Input needed', 'attention': {'text': 'Choose option'}},
            '%4': {
                'state': 'Approval',
                'approval': {'id': 'a4', 'actionable': True, 'command': 'pytest', 'options': [{'label': 'Allow'}]},
            },
            '%5': {
                'state': 'Approval',
                'approval': {'id': 'a5', 'actionable': True, 'command': 'ls', 'options': [{'label': 'Yes'}]},
            },
            '%6': {'state': 'Idle'},
        }
        folders = {
            '%2': '/repos/app',
            '%3': '/repos/app-wt',
            '%4': '/repos/app',
            '%5': None,
        }
        git_calls = []

        def fake_run(args, **kwargs):
            git_calls.append((args, kwargs))
            folder = args[2]
            if 'rev-parse' in args and '--git-dir' in args and '--git-common-dir' in args:
                if folder == '/repos/app-wt':
                    return _ok('/repos/app/.git/worktrees/app-wt\n/repos/app/.git\n')
                return _ok('/repos/app/.git\n/repos/app/.git\n')
            if 'symbolic-ref' in args:
                return _ok('feat/wt-branch\n')
            if 'diff' in args and '--shortstat' in args:
                return _ok(' 2 files changed, 10 insertions(+)\n')
            return _fail()

        result = triage_context.build(
            entries,
            status_of=lambda e: statuses[e['id']],
            folder_of=lambda e: folders.get(e['id']),
            groups_of=lambda e: 'Group Alpha' if e['id'] == '%4' else '',
            collision_of=lambda pid: {'count': 2} if pid == '%4' else None,
            run=fake_run,
        )
        self.assertEqual(set(result.keys()), {'%2', '%3', '%4', '%5'})

        # Every git call MUST carry GIT_OPTIONAL_LOCKS=0.
        self.assertTrue(git_calls)
        for args, kwargs in git_calls:
            self.assertEqual(kwargs['env'].get('GIT_OPTIONAL_LOCKS'), '0', msg=f'missing env on {args}')
            self.assertLessEqual(kwargs['timeout'], triage_context.GIT_TIMEOUT)

        # Deduplicated per folder within one build call: /repos/app only queried once for rev-parse and diff.
        app_rev = [a for a, _ in git_calls if a[2] == '/repos/app' and 'rev-parse' in a]
        app_diff = [a for a, _ in git_calls if a[2] == '/repos/app' and 'diff' in a]
        self.assertEqual(len(app_rev), 1)
        self.assertEqual(len(app_diff), 1)

        # Bound identity + repo/worktree fields.
        self.assertEqual(result['%2']['pane'], '%2')
        self.assertEqual(result['%2']['thread'], 'thr-2')
        self.assertEqual(result['%2']['hold_epoch'], 22)
        self.assertEqual(result['%2']['approval_id'], 'a2')
        self.assertEqual(result['%2']['repo'], 'app')
        self.assertEqual(result['%2']['worktree'], '')
        self.assertEqual(result['%2']['batch_full_text'], 'git push origin main')
        self.assertEqual(result['%2']['mission'], 'Boss')
        self.assertEqual(result['%2']['blast_radius'], 'external')
        self.assertEqual(result['%2']['blast_label'], 'External')

        self.assertEqual(result['%3']['pane'], '%3')
        self.assertEqual(result['%3']['thread'], 'thr-3')
        self.assertIsNone(result['%3']['approval_id'])
        self.assertEqual(result['%3']['repo'], 'app')
        self.assertEqual(result['%3']['worktree'], 'feat/wt-branch')
        self.assertEqual(result['%3']['mission'], 'Wave 1')
        self.assertEqual(result['%3']['blast_radius'], 'worktree')
        self.assertEqual(result['%3']['blast_label'], 'Worktree')

        self.assertEqual(result['%4']['pane'], '%4')
        self.assertEqual(result['%4']['thread'], 'thr-4')
        self.assertEqual(result['%4']['hold_epoch'], 4)
        self.assertEqual(result['%4']['approval_id'], 'a4')
        self.assertEqual(result['%4']['repo'], 'app')
        self.assertEqual(result['%4']['mission'], 'Group Alpha')
        self.assertEqual(result['%4']['blast_radius'], 'shared_checkout')
        self.assertEqual(result['%4']['blast_label'], 'Main checkout')
        self.assertEqual(result['%4']['diff_stat'], '2 files \u00b7 +10')
        self.assertEqual(result['%4']['collision'], {'count': 2})
        self.assertIsNotNone(result['%4']['batch_key'])

        self.assertEqual(result['%5']['mission'], '$0')
        self.assertIsNone(result['%5']['repo'])
        self.assertEqual(result['%5']['blast_radius'], 'unknown')
        self.assertEqual(result['%5']['blast_label'], 'Unknown')
        self.assertIsNone(result['%5']['batch_key'])
        self.assertEqual(result['%5']['batch_full_text'], '')

    def test_helper_fields_resolve_mission_lineage(self):
        entries = [
            {'id': '%1', 'pane_name': 'Conductor Tab', 'tmux_session': '$0'},
            {'id': '%2', 'pane_name': 'Sub Worker', 'tmux_session': '$0'},
            {'id': '%3', 'pane_name': 'Task Worker', 'tmux_session': '$0'},
        ]
        statuses = {
            '%1': {'state': 'Idle'},
            '%2': {'state': 'Input needed'},
            '%3': {'state': 'Input needed'},
        }
        helper_fields = {
            '%2': {'parent': '%1'},
            '%3': {'task': 'Fix batch hashing'},
        }
        result = triage_context.build(
            entries,
            status_of=lambda e: statuses[e['id']],
            folder_of=lambda e: None,
            helper_fields=helper_fields,
            run=lambda *a, **k: _fail(),
        )
        self.assertEqual(result['%2']['mission'], 'Conductor Tab')
        self.assertEqual(result['%3']['mission'], 'Fix batch hashing')

    def test_status_scan_cap_and_request_deadline(self):
        entries = [{'id': f'%{i}', 'pane_name': f'Tab {i}'} for i in range(triage_context.MAX_STATUS_SCAN + 25)]
        scanned = []

        def status_of(e):
            scanned.append(e['id'])
            return {'state': 'Idle'}

        triage_context.build(
            entries,
            status_of=status_of,
            folder_of=lambda e: None,
            run=lambda *a, **k: _fail(),
        )
        self.assertEqual(len(scanned), triage_context.MAX_STATUS_SCAN)

        # Past deadline: skips uncached git calls.
        git_calls = []
        with patch.object(triage_context.time, 'monotonic', side_effect=[100.0, 105.0, 105.0, 105.0, 105.0]):
            result = triage_context.build(
                [{'id': '%9', 'pane_name': 'Slow'}],
                panes=['%9'],
                status_of=lambda e: {'state': 'Approval', 'approval': {'id': 'x', 'actionable': True, 'command': 'ls', 'options': [{'label': 'Yes'}]}},
                folder_of=lambda e: '/repos/slow',
                run=lambda *a, **k: (git_calls.append(a), _ok())[1],
            )
        self.assertEqual(git_calls, [])
        self.assertEqual(result['%9']['blast_radius'], 'unknown')
        self.assertEqual(result['%9']['diff_stat'], '')


if __name__ == '__main__':
    unittest.main()

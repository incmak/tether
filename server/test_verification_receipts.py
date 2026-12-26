"""Focused unit tests for verification_receipts.py."""
import unittest_isolated  # noqa: F401

import subprocess
import unittest
from unittest.mock import patch

import factory
import review_links
import verification_receipts as vr


HEAD_A = 'aaaaaaa111111111111111111111111111111111'
HEAD_B = 'bbbbbbb222222222222222222222222222222222'
UUID_W = '11111111-2222-3333-4444-555555555555'


def _link(
    worker='%1',
    reviewer='%2',
    agent='claude',
    name='rev-claude',
    **extra,
):
    base = {
        'worker': worker,
        'reviewer': reviewer,
        'agent': agent,
        'name': name,
        'paused': False,
        'held': False,
        'awaiting': False,
        'stalled': None,
        'stalled_preview': '',
        'approved_commit': None,
        'approved_at': None,
        'review_commit': None,
        'rounds': None,
        'round_limit': review_links.MAX_ROUNDS,
        'escalated': False,
        'delivery_error': None,
    }
    base.update(extra)
    return base


def _entry(pane, agent='claude', thread='t1', name=None):
    return {
        'id': pane,
        'agent': agent,
        'thread': thread,
        'pane_name': name or f'tab-{pane}',
    }


def _fake_git(head=HEAD_A, message='feat: work\n', status='', rc=0):
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        if argv[3:5] == ['rev-parse', '--show-toplevel']:
            return subprocess.CompletedProcess(argv, rc, stdout='/repo\n', stderr='')
        if argv[3:5] == ['rev-parse', 'HEAD']:
            return subprocess.CompletedProcess(argv, rc, stdout=f'{head}\n', stderr='')
        if argv[3:5] == ['log', '-1']:
            return subprocess.CompletedProcess(argv, rc, stdout=message, stderr='')
        if argv[3:4] == ['status']:
            return subprocess.CompletedProcess(argv, rc, stdout=status, stderr='')
        return subprocess.CompletedProcess(argv, 1, stdout='', stderr='unexpected')

    return run, calls


class VerificationReceiptsTests(unittest.TestCase):
    def setUp(self):
        vr.clear_cache()

    def tearDown(self):
        vr.clear_cache()

    def test_all_three_agents_in_reviews(self):
        entries = [
            _entry('%1', 'claude', 'tw', 'worker'),
            _entry('%2', 'claude', 't2', 'rev-claude'),
            _entry('%3', 'codex', 't3', 'rev-codex'),
            _entry('%4', 'antigravity', 't4', 'rev-agy'),
        ]
        grouped = {
            '%1': [
                _link('%1', '%2', 'claude', 'rev-claude', approved_commit=HEAD_A, approved_at=100.0),
                _link('%1', '%3', 'codex', 'rev-codex', approved_commit=HEAD_A, approved_at=101.0),
                _link('%1', '%4', 'antigravity', 'rev-agy', approved_commit=HEAD_A, approved_at=102.0),
            ]
        }
        run, _ = _fake_git(head=HEAD_A, message='ok\n\nVerified: tests(10 ok)\n')
        with patch.object(review_links, 'worker_reviews', return_value=grouped):
            out = vr.build(
                entries,
                panes=['%1'],
                status_of=lambda e: {'state': 'Idle'},
                folder_of=lambda e: '/repo',
                run=run,
            )
        receipt = out['%1']
        self.assertEqual([r['agent'] for r in receipt['reviews']], ['claude', 'codex', 'antigravity'])
        self.assertEqual([r['verdict'] for r in receipt['reviews']], ['approved', 'approved', 'approved'])
        self.assertEqual(receipt['tether_checked']['reviews_gate'], 'all_approved')
        self.assertEqual(receipt['tether_checked']['reviews_label'], '3/3 approved')

    def test_approved_vs_outdated_when_head_moved(self):
        entries = [_entry('%1', 'claude', 'tw'), _entry('%2', 'codex', 't2')]
        grouped = {
            '%1': [_link('%1', '%2', 'codex', 'rev-codex', approved_commit=HEAD_A, review_commit=HEAD_A)]
        }
        run_same, _ = _fake_git(head=HEAD_A)
        with patch.object(review_links, 'worker_reviews', return_value=grouped):
            same = vr.build(entries, panes=['%1'], status_of=lambda e: 'Idle', folder_of=lambda e: '/repo', run=run_same)
        self.assertEqual(same['%1']['reviews'][0]['verdict'], 'approved')
        self.assertEqual(same['%1']['reviews'][0]['label'], 'Approved')
        self.assertEqual(same['%1']['tether_checked']['reviews_gate'], 'all_approved')

        vr.clear_cache()
        run_moved, _ = _fake_git(head=HEAD_B)
        with patch.object(review_links, 'worker_reviews', return_value=grouped):
            moved = vr.build(entries, panes=['%1'], status_of=lambda e: 'Idle', folder_of=lambda e: '/repo', run=run_moved)
        self.assertEqual(moved['%1']['reviews'][0]['verdict'], 'approved_outdated')
        self.assertEqual(moved['%1']['reviews'][0]['label'], 'Outdated')
        self.assertEqual(moved['%1']['reviews'][0]['commit'], HEAD_A[:7])
        self.assertEqual(moved['%1']['reviews'][0]['head_commit'], HEAD_B[:7])
        self.assertEqual(moved['%1']['tether_checked']['reviews_gate'], 'outdated')
        self.assertEqual(moved['%1']['tether_checked']['reviews_label'], 'Review outdated')

    def test_verdicts_and_summary_priority(self):
        entries = [
            _entry('%1', 'claude', 'tw'),
            _entry('%2', 'claude', 't2'),
            _entry('%3', 'codex', 't3'),
            _entry('%4', 'antigravity', 't4'),
        ]
        # stalled beats everything
        with patch.object(review_links, 'worker_reviews', return_value={
            '%1': [
                _link('%1', '%2', 'claude', stalled='deadbeef', stalled_preview='timeout waiting'),
                _link('%1', '%3', 'codex', escalated=True),
                _link('%1', '%4', 'antigravity', awaiting=True),
            ]
        }):
            s = vr.review_summary_for_listing(entries, threads={'%1': 'tw'}, status_of=lambda e: 'Idle')['%1']
        self.assertEqual(s['status'], 'stalled')
        self.assertEqual(s['label'], 'Review stalled')
        self.assertEqual(s['reviewers'][0]['verdict'], 'stalled')
        self.assertEqual(s['reviewers'][0]['preview'], 'timeout waiting')

        # changes requested (multiple -> count prefix)
        with patch.object(review_links, 'worker_reviews', return_value={
            '%1': [
                _link('%1', '%2', 'claude', rounds=1),
                _link('%1', '%3', 'codex', escalated=True),
            ]
        }):
            s = vr.review_summary_for_listing(entries, threads={'%1': 'tw'})['%1']
        self.assertEqual(s['status'], 'changes')
        self.assertEqual(s['label'], '2 changes requested')

        # unrelated reviewer Working state without awaiting must NOT count as reviewing
        with patch.object(review_links, 'worker_reviews', return_value={
            '%1': [_link('%1', '%2', 'claude', awaiting=False)]
        }):
            s = vr.review_summary_for_listing(
                entries,
                threads={'%1': 'tw'},
                status_of=lambda e: {'state': 'Working'} if e['id'] == '%2' else {'state': 'Idle'},
            )['%1']
        self.assertEqual(s['status'], 'waiting')
        self.assertEqual(s['label'], '1 linked')

        # awaiting=True -> reviewing
        with patch.object(review_links, 'worker_reviews', return_value={
            '%1': [_link('%1', '%2', 'claude', awaiting=True)]
        }):
            s = vr.review_summary_for_listing(
                entries,
                threads={'%1': 'tw'},
                status_of=lambda e: {'state': 'Idle'},
            )['%1']
        self.assertEqual(s['status'], 'reviewing')
        self.assertEqual(s['label'], '1 reviewing')

        # approved commit in listing labels with short commit hash
        with patch.object(review_links, 'worker_reviews', return_value={
            '%1': [_link('%1', '%2', 'claude', approved_commit=HEAD_A)]
        }):
            s = vr.review_summary_for_listing(entries, threads={'%1': 'tw'})['%1']
        self.assertEqual(s['status'], 'approved')
        self.assertEqual(s['reviewers'][0]['label'], f'Approved at {HEAD_A[:7]}')

        # paused
        with patch.object(review_links, 'worker_reviews', return_value={
            '%1': [_link('%1', '%2', 'claude', paused=True)]
        }):
            s = vr.review_summary_for_listing(entries, threads={'%1': 'tw'})['%1']
        self.assertEqual(s['status'], 'paused')
        self.assertEqual(s['label'], 'Reviews paused')

        # partial approval
        with patch.object(review_links, 'worker_reviews', return_value={
            '%1': [
                _link('%1', '%2', 'claude', approved_commit=HEAD_A),
                _link('%1', '%3', 'codex'),
            ]
        }):
            s = vr.review_summary_for_listing(entries, threads={'%1': 'tw'})['%1']
        self.assertEqual(s['status'], 'partial')
        self.assertEqual(s['label'], '1/2 approved')

        # outdated via review_commit mismatch without git
        with patch.object(review_links, 'worker_reviews', return_value={
            '%1': [_link('%1', '%2', 'claude', approved_commit=HEAD_A, review_commit=HEAD_B)]
        }):
            s = vr.review_summary_for_listing(entries, threads={'%1': 'tw'})['%1']
        self.assertEqual(s['status'], 'outdated')
        self.assertEqual(s['label'], 'Review outdated')

    def test_strict_separation_tether_checked_vs_agent_reported(self):
        entries = [_entry('%1', 'claude', 'tw')]
        # Rename (2 tokens) + modified (1 token) = 2 dirty entries
        dirty_status = 'R  new.py\0old.py\0 M app.py\0'
        run, _ = _fake_git(
            head=HEAD_A,
            message='fix: stuff\n\nVerified: tests(42 ok) lint(clean)\n',
            status=dirty_status,
        )
        with patch.object(review_links, 'worker_reviews', return_value={}):
            out = vr.build(
                entries,
                panes=['%1'],
                status_of=lambda e: 'Idle',
                folder_of=lambda e: '/repo',
                run=run,
            )
        receipt = out['%1']
        self.assertEqual(receipt['tether_checked']['working_tree'], 'dirty')
        self.assertEqual(receipt['tether_checked']['dirty_files'], 2)
        self.assertEqual(receipt['tether_checked']['reviews_gate'], 'none')
        self.assertTrue(receipt['agent_reported']['verified_stamp']['present'])
        self.assertTrue(receipt['agent_reported']['verified_stamp']['positive'])
        self.assertEqual(receipt['agent_reported']['verified_stamp']['source'], 'commit')
        self.assertEqual(
            receipt['agent_reported']['verified_stamp']['items'],
            [{'kind': 'tests', 'detail': '42 ok'}, {'kind': 'lint', 'detail': 'clean'}],
        )
        self.assertNotIn('not_checked', receipt['tether_checked'])
        self.assertIn('not_checked', receipt['agent_reported'])

    def test_not_checked_and_deploy_match(self):
        entries = [_entry('%1', 'codex', 'tw')]
        reply = 'Done.\n\nNot checked: live iOS Safari layout\n\nVerified: tests(5 ok)\n\nNeeds you: no\n'
        deployed_dicts = [
            factory.parse_deployed_line(f'2026-12-26 08:00 — {HEAD_A[:7]} — shipped fix · Verified: tests(12 ok)'),
            factory.parse_deployed_line('2026-12-25 09:00 — 9999999 — older deploy'),
        ]
        run, _ = _fake_git(head=HEAD_A, message='ship\n')
        with patch.object(review_links, 'worker_reviews', return_value={}):
            out = vr.build(
                entries,
                panes=['%1'],
                status_of=lambda e: 'Idle',
                folder_of=lambda e: '/repo',
                last_reply_of=lambda e: reply,
                deployed_lines=deployed_dicts,
                run=run,
            )
        tc = out['%1']['tether_checked']
        ar = out['%1']['agent_reported']
        self.assertNotIn('not_checked', tc)
        self.assertEqual(ar['not_checked'], 'live iOS Safari layout')
        self.assertEqual(ar['verified_stamp']['source'], 'last_reply')
        self.assertTrue(tc['deploy_match']['deployed'])
        self.assertEqual(tc['deploy_match']['commit'], HEAD_A[:7])
        self.assertIn(HEAD_A[:7], tc['deploy_match']['line'])

        # Legacy string deployed lines continue to work
        legacy = [f'2026-12-26 08:00 — {HEAD_A[:7]} — legacy line']
        legacy_match = vr._match_deploy(HEAD_A, legacy)
        self.assertTrue(legacy_match['deployed'])
        self.assertEqual(legacy_match['commit'], HEAD_A[:7])

        # Missing stamp sets source='none'
        self.assertEqual(vr._parse_verified_stamp('no stamp here')['source'], 'none')

    def test_head_unavailable_does_not_claim_all_approved(self):
        entries = [_entry('%1', 'claude', UUID_W), _entry('%2', 'codex', 't2')]
        grouped = {
            '%1': [_link('%1', '%2', 'codex', 'rev-codex', approved_commit=HEAD_A, approved_at=100.0)]
        }
        run_fail, _ = _fake_git(rc=1)
        with patch.object(review_links, 'worker_reviews', return_value=grouped):
            out = vr.build(
                entries,
                panes=['%1'],
                status_of=lambda e: 'Idle',
                folder_of=lambda e: '/repo-fail',
                run=run_fail,
            )
        receipt = out['%1']
        self.assertEqual(receipt['tether_checked']['reviews_gate'], 'unknown')
        self.assertEqual(receipt['tether_checked']['reviews_label'], "Can't confirm (git HEAD unavailable)")
        self.assertEqual(receipt['reviews'][0]['verdict'], 'approved')
        self.assertEqual(receipt['reviews'][0]['label'], 'Approved (HEAD unknown)')
        self.assertEqual(receipt['reviews'][0]['head_commit'], '')
        self.assertEqual(receipt['reviews'][0]['preview'], 'HEAD unavailable to verify')

    def test_build_uses_helper_tabs_thread_normalization(self):
        entries = [
            _entry('%1', 'claude', UUID_W),
            {'id': '%2', 'agent': 'codex', 'thread': UUID_W, 'pending_conversation': True, 'pane_name': 'pending'},
            _entry('%3', 'antigravity', 'not-a-uuid'),
        ]
        captured = {}

        def fake_worker_reviews(threads):
            captured.update(threads)
            return {}

        run, _ = _fake_git(head=HEAD_A)
        with patch.object(review_links, 'worker_reviews', side_effect=fake_worker_reviews):
            vr.build(entries, status_of=lambda e: 'Idle', folder_of=lambda e: '/repo', run=run)
        self.assertEqual(captured['%1'], UUID_W)
        self.assertIsNone(captured['%2'])
        self.assertIsNone(captured['%3'])

    def test_git_flags_cache_timeout_and_deadline(self):
        entries = [_entry('%1', 'claude', 't1'), _entry('%2', 'codex', 't2')]
        run, calls = _fake_git(head=HEAD_A, status='')
        with patch.object(review_links, 'worker_reviews', return_value={}):
            vr.build(entries, status_of=lambda e: 'Idle', folder_of=lambda e: '/repo-shared', run=run)
        # Deduplicated across both panes sharing /repo-shared (4 git calls total)
        self.assertEqual(len(calls), 4)
        for argv, kwargs in calls:
            self.assertEqual(kwargs['env'].get('GIT_OPTIONAL_LOCKS'), '0')
            self.assertEqual(kwargs.get('errors'), 'replace')
            self.assertNotIn('--untracked-files=all', argv)
            self.assertLessEqual(kwargs['timeout'], vr.GIT_TIMEOUT)
        status_argv = calls[3][0]
        self.assertEqual(status_argv[3:], ['status', '--porcelain=v1', '-uno', '-z'])

        # Second call hits LRU cache -> 0 new calls
        with patch.object(review_links, 'worker_reviews', return_value={}):
            vr.build(entries, status_of=lambda e: 'Idle', folder_of=lambda e: '/repo-shared', run=run)
        self.assertEqual(len(calls), 4)

        # After HEAD_TTL expires, rev-parse HEAD is re-read fresh and invalidates on change
        vr.clear_cache()
        head_state = {'commit': HEAD_A}
        dyn_calls = []

        def dyn_run(argv, **kwargs):
            dyn_calls.append(argv[3:])
            if argv[3:5] == ['rev-parse', '--show-toplevel']:
                return subprocess.CompletedProcess(argv, 0, stdout='/repo-dyn\n', stderr='')
            if argv[3:5] == ['rev-parse', 'HEAD']:
                return subprocess.CompletedProcess(argv, 0, stdout=f"{head_state['commit']}\n", stderr='')
            if argv[3:5] == ['log', '-1']:
                return subprocess.CompletedProcess(argv, 0, stdout='msg\n', stderr='')
            if argv[3:4] == ['status']:
                return subprocess.CompletedProcess(argv, 0, stdout='', stderr='')
            return subprocess.CompletedProcess(argv, 1, stdout='', stderr='')

        with patch.object(vr.time, 'monotonic', return_value=100.0):
            info1 = vr._git_info('/repo-dyn', run=dyn_run)
        self.assertEqual(info1['head_commit'], HEAD_A)
        self.assertEqual(len(dyn_calls), 4)

        # HEAD unchanged after HEAD_TTL: only rev-parse HEAD runs (5 total)
        with patch.object(vr.time, 'monotonic', return_value=100.0 + vr.HEAD_TTL + 1):
            info2 = vr._git_info('/repo-dyn', run=dyn_run)
        self.assertEqual(info2['head_commit'], HEAD_A)
        self.assertEqual(len(dyn_calls), 5)

        # HEAD changed after HEAD_TTL: invalidates and refetches metadata
        head_state['commit'] = HEAD_B
        with patch.object(vr.time, 'monotonic', return_value=100.0 + 2 * vr.HEAD_TTL + 2):
            info3 = vr._git_info('/repo-dyn', run=dyn_run)
        self.assertEqual(info3['head_commit'], HEAD_B)
        self.assertEqual(len(dyn_calls), 9)

        # Partial failure (status fails) must NOT be cached
        vr.clear_cache()
        partial_calls = []

        def partial_run(argv, **kwargs):
            partial_calls.append(argv[3:])
            if argv[3:4] == ['status']:
                return subprocess.CompletedProcess(argv, 1, stdout='', stderr='err')
            return subprocess.CompletedProcess(argv, 0, stdout=f'{HEAD_A}\n', stderr='')

        self.assertIsNone(vr._git_info('/repo-partial', run=partial_run))
        self.assertIsNone(vr._git_info('/repo-partial', run=partial_run))
        self.assertEqual(len(partial_calls), 8)

        # Timeout must NOT be cached
        vr.clear_cache()
        timeout_calls = []

        def timeout_run(argv, **kwargs):
            timeout_calls.append(argv)
            raise subprocess.TimeoutExpired(argv, kwargs['timeout'])

        res1 = vr._git_info('/repo-slow', run=timeout_run)
        self.assertIsNone(res1)
        res2 = vr._git_info('/repo-slow', run=timeout_run)
        self.assertIsNone(res2)
        self.assertEqual(len(timeout_calls), 2)

        # Past deadline -> no subprocess invoked
        dead_calls = []
        res_dead = vr._git_info('/repo-dead', run=lambda a, **k: dead_calls.append(a), deadline=0.0)
        self.assertIsNone(res_dead)
        self.assertEqual(dead_calls, [])


    def test_not_checked_cache_tracks_signature_and_thread(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            tr = Path(tmp) / 'chat.jsonl'
            tr.write_text('{"a":1}\n', encoding='utf-8')
            cache = vr.NotCheckedCache(max_entries=2)
            t1 = '11111111-1111-1111-1111-111111111111'
            t2 = '22222222-2222-2222-2222-222222222222'
            calls = []
            def reader(entry):
                calls.append(entry['id'])
                return 'Done.\n\nNot checked: Safari iOS playback.'
            entries = [{'id': '%1', 'agent': 'claude', 'thread': t1, 'transcript': str(tr)}]
            cache.observe(entries, reader)
            self.assertEqual(cache.for_pane('%1', t1), 'Safari iOS playback.')
            self.assertIsNone(cache.for_pane('%1', t2))
            self.assertEqual(len(calls), 1)
            # Unchanged file signature skips re-reading.
            cache.observe(entries, reader)
            self.assertEqual(len(calls), 1)
            # Closed pane is pruned.
            cache.observe([], reader)
            self.assertIsNone(cache.for_pane('%1', t1))


if __name__ == '__main__':
    unittest.main()

"""The watcher spends the same cap allowance as a browser grant."""
import unittest_isolated  # noqa: F401
from pathlib import Path
import subprocess
import tempfile
from time import time
import unittest
from unittest.mock import Mock, patch

import audit
import review_links
import review_scope
import server
from test_review_links import CLAUDE_DONE, THREAD, WORKER_THREAD, claude, claude_final, codex, own_time, write_records


def report(opened, fixed='none', needs_mak='no'):
    return (f'Changes required.\n\nOpen finding IDs: {opened}\n'
            f'Fixed finding IDs: {fixed}\nNeeds Mak: {needs_mak}  \n\nNeeds you: no')


DONE = 'The patch is ready.\n\nNeeds you: no'

class AutoGrantTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = root
        self.folder = root / 'worker'
        self.git('init', '-q', '-b', 'main', str(self.folder), cwd=root)
        self.revision = None
        self.revise(0)
        self.enterContext(patch.object(review_links, 'FILE', root / 'review-links.json'))
        self.enterContext(patch.object(review_links, '_last_sent', {}))
        self.enterContext(patch.object(audit, '_folder', return_value=root / 'audit'))
        self.now = time()
        self.enterContext(own_time(review_links, time=lambda: self.now, monotonic=lambda: self.now))
        transcript = root / 'worker.jsonl'
        transcript.touch()
        self.worker = dict(id='%13', agent='claude', thread=WORKER_THREAD, registry=True, writable=True,
                           transcript=str(transcript))
        self.reviewer = dict(id='%12', agent='codex', thread=THREAD, codex_binding='open', writable=True)
        self.entries = [self.worker, self.reviewer]
        self.send, self.alert = Mock(), Mock()
        self.level = 5
        self.finished = DONE
        self.verdicts = {}
        self.user_started = None
        self.add(self.reviewer)

    def git(self, *args, cwd=None):
        return subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                               '-c', 'commit.gpgsign=false', '-c', 'core.hooksPath=/dev/null', *args],
                              cwd=cwd or self.folder, capture_output=True, check=True, text=True,
                              timeout=10).stdout.strip()

    def revise(self, index):
        if self.revision != index:
            self.git('commit', '--allow-empty', '-qm', f'Revision {index}')
            self.revision = index
        self.head = self.git('rev-parse', 'HEAD')

    def add(self, reviewer, *, reset=False):
        review_links.add(worker='%13', worker_thread=WORKER_THREAD, reviewer=reviewer['id'],
                         reviewer_thread=reviewer['thread'], name='Task', agent='claude', reset=reset)

    def scope(self, entry):
        scope = review_scope.scope(entry.get('review_folder') or self.folder, light=True)
        return dict(scope, mark=scope['commit']) if scope is not None else None

    def commit(self, entry):
        return review_scope.head(entry.get('review_folder') or self.folder)

    def location(self, entry):
        # B524: production's review_location gives the folder with its Git directory identity.
        folder = entry.get('review_folder') or str(self.folder)
        key = server.commit_gate.live_git_dir_key(folder)
        return folder, dict(zip(('path', 'dev', 'ino'), key)) if key is not None else None

    def observe(self, verdicts=None, *, state='Idle', source='review-feedback', scope=None, fresh=None, timed=True,
                finish_only=False):
        self.now += 10

        def review_reply(entry, request):
            row = entry['id'], request
            if entry['id'] in (verdicts or {}):
                self.verdicts[row] = verdicts[entry['id']]
            return self.verdicts.get(row)

        started_at = self.user_started if source == 'user' else self.now - 3
        return review_links.observe(
            self.entries, lambda entry: {'state': state if entry is self.worker else 'Idle'},
            self.send, lambda entry: self.finished or '', alert=self.alert,
            review_reply=review_reply,
            work_mark=self.commit, commit=self.commit, folder=self.location,
            scope=self.scope if scope is None else scope,
            turn_source=lambda entry: (source, None if finish_only else started_at,
                                       self.now - 2 if timed else None),
            level=lambda entry: self.level, worker_reply=lambda entry: self.finished, fresh=fresh)

    def request(self, index, *, new_task=False, repeat_user=False):
        self.revise(index)
        # B1267: only a turn that reports its work done asks for a review. The grant reads the worker's reply when the
        # verdict comes, which can be a later reply, such as one that asks Mak for more rounds.
        later, self.finished = self.finished, DONE
        self.observe(state='Working')
        if new_task:
            self.user_started = self.now + 1
        self.observe(source='user' if new_task or repeat_user else 'review-feedback')
        self.finished = later

    def resume_request(self):
        later, self.finished = self.finished, DONE
        self.observe(state='Working')
        self.assertTrue(review_links.hold('%13'))
        self.observe()
        self.assertTrue(review_links.resume('%13'))
        self.observe()
        self.finished = later

    def block(self, index, verdict=None):
        self.request(index, new_task=index == 1)
        self.observe({'%12': verdict or report(f'id-{index}', 'none' if index == 1 else f'id-{index - 1}')})

    def start_task(self):
        self.block(1)
        self.block(2)

    def grants(self):
        return audit.query(kinds=['review.grant'])['entries']

    def paused(self):
        return review_links.grantable({'%13': WORKER_THREAD})['%13']

    def assert_automatic_then_waits(self, reply=None, verdict=None, *, level=5, same_head=False):
        self.start_task()
        self.block(3)
        grant, = self.grants()
        self.assertEqual(grant['detail']['limit'], 5)
        self.block(4)
        self.level, self.finished = level, reply
        if same_head:
            self.resume_request()  # B1267: a done turn at an unchanged commit asks nothing; resume still asks
            self.observe({'%12': verdict or report('id-5', 'id-4')})
        else:
            self.block(5, verdict)
        self.assertEqual(self.grants(), [grant])
        self.assertEqual(self.paused()['rounds'], 5)
        self.assertTrue(self.alert.called)

    def test_a_scope_from_the_real_git_reader_earns_the_grant(self):
        self.start_task()
        self.block(3)
        self.assertEqual(self.auto_limits(), [5])

    def test_progress_in_a_linked_worktree_uses_its_common_repository(self):
        main = self.folder
        linked = self.root / 'linked'
        self.git('worktree', 'add', '-q', '--detach', str(linked))
        self.folder = linked
        self.assertEqual(review_scope.repo_identity(linked), review_scope.repo_identity(main))
        self.start_task()
        self.block(3)
        self.assertEqual(self.auto_limits(), [5])

    def test_a_sibling_worktree_with_the_same_head_cannot_take_over_the_grant(self):
        self.start_task()
        self.request(3)
        linked = self.root / 'linked'
        self.git('worktree', 'add', '-q', '--detach', str(linked))
        self.assertEqual(review_scope.repo_identity(linked), review_scope.repo_identity(self.folder))
        self.assertEqual(review_scope.head(linked), self.head)

        def fresh(entry):
            self.folder = linked
            return {'state': 'Idle'}

        self.observe({'%12': report('id-3', 'id-2')}, fresh=fresh)
        self.assertEqual(self.auto_limits(), [])
        self.assertEqual(self.paused()['rounds'], 3)

    def test_a_different_repository_with_the_same_path_and_head_keeps_the_pause(self):
        self.start_task()
        self.request(3)
        replacement = self.root / 'replacement'
        self.git('clone', '-q', '--no-hardlinks', str(self.folder), str(replacement), cwd=self.root)
        original_repo = review_scope.repo_identity(self.folder)
        self.folder.rename(self.root / 'original')
        replacement.rename(self.folder)
        self.assertEqual(review_scope.head(self.folder), self.head)
        self.assertNotEqual(review_scope.repo_identity(self.folder), original_repo)
        self.observe({'%12': report('id-3', 'id-2')})
        self.assertEqual(self.auto_limits(), [])
        self.assertEqual(self.paused()['rounds'], 3)

    def test_auto_and_browser_grant_use_the_same_limit_and_audit_record(self):
        self.start_task()
        self.block(3)
        automatic, = self.grants()
        self.assertEqual(automatic['actor'], {'source': 'server'})
        self.assertIn('Fix what it raises', self.send.call_args.args[1])
        self.alert.assert_not_called()
        auto_state = next(row for row in review_links._read() if row.get('cap'))

        self.request(4, new_task=True)
        self.observe({'%12': report('id-4')})
        self.level = 4
        self.block(5)
        self.block(6)
        with audit.acting('ui'):
            self.assertEqual(review_links.grant('%13', WORKER_THREAD, self.paused()['token']), 5)
        manual = next(row for row in self.grants() if row['id'] != automatic['id'])
        self.assertEqual(automatic['detail'], manual['detail'])
        manual_state = next(row for row in review_links._read() if row.get('cap'))
        for field in ('limit', 'grant_rounds', 'mak_grants'):
            self.assertEqual(auto_state[field], manual_state[field])
        self.assertEqual(manual['actor']['source'], 'ui')
        self.assertIn('Tether allowed', automatic['summary'])
        self.assertIn('Mak allowed', manual['summary'])

    def test_unchanged_commit_cannot_earn_a_grant(self):
        self.assert_automatic_then_waits('Ready.', same_head=True)

    def test_repeated_finding_cannot_earn_a_grant(self):
        self.assert_automatic_then_waits('Ready.', report('id-4'))

    def test_worker_ask_keeps_the_existing_pause(self):
        self.assert_automatic_then_waits('### _What I need from you:_\n\nThe release needs your direction.\n\n'
                                         '#### Release decision\n\n'
                                         '1. **Choose** the default.\n\nNeeds you: _yes_')

    def test_a_worker_question_without_a_list_keeps_the_pause(self):
        self.assert_automatic_then_waits('Which default do you want?\n\nNeeds you: yes')

    def test_lettered_options_under_the_heading_keep_the_pause(self):
        self.assert_automatic_then_waits('What I need from you:\n\nA) Ship today. B) Wait.\n\nNeeds you: yes')

    def test_reviewer_ask_keeps_the_existing_pause(self):
        self.assert_automatic_then_waits('Ready.', report('id-5', 'id-4', 'yes'))

    def test_missing_worker_reply_keeps_the_existing_pause(self):
        self.assert_automatic_then_waits()

    def test_lower_project_level_keeps_the_existing_pause(self):
        self.assert_automatic_then_waits('Ready.', level=4)

    def auto_limits(self):
        return sorted(row['detail']['limit'] for row in self.grants() if row['actor']['source'] == 'server')

    def test_the_eleventh_round_stays_paused(self):
        for index in range(1, 12):
            self.block(index)
        self.assertEqual(self.auto_limits(), [5, 7, 9, 11])
        self.assertEqual(self.paused()['rounds'], 11)
        self.assertEqual(self.alert.call_count, 1)

    def test_replayed_user_turn_cannot_open_a_second_task_budget(self):
        for index in range(1, 10):
            self.block(index)
        self.add(self.reviewer, reset=True)
        self.request(10, repeat_user=True)
        self.observe({'%12': report('id-10', 'id-9')})
        for index in range(11, 13):
            self.block(index)
        self.assertEqual(self.auto_limits(), [5, 7, 9, 11])

    def assert_the_answer_restarts_manual_reviews(self):
        self.assertIn(f'Commit under review: {self.head}', self.send.call_args.args[1])
        self.observe({'%12': report('id-6')})
        self.block(7)
        self.block(8)
        self.assertEqual(self.auto_limits(), [5])
        self.assertEqual(self.paused()['rounds'], 3)

    def test_a_real_answer_restarts_when_identity_proof_is_temporarily_unavailable(self):
        self.assert_automatic_then_waits('Ready.', report('id-4'))
        self.worker['registry'] = False
        self.request(6, new_task=True)
        self.worker['registry'] = True
        self.assert_the_answer_restarts_manual_reviews()

    def test_a_real_answer_restarts_a_legacy_link_without_a_creation_time(self):
        self.assert_automatic_then_waits('Ready.', report('id-4'))
        load = review_links._load_rows

        def load_legacy_link():
            rows = load()
            for row in rows:
                if row.get('reviewer') == self.reviewer['id']:
                    row['created'] = 'unknown'
            return rows

        with patch.object(review_links, '_load_rows', side_effect=load_legacy_link):
            self.request(6, new_task=True)
        self.assert_the_answer_restarts_manual_reviews()

    def test_a_user_answer_without_an_end_time_still_restarts_manually(self):
        self.assert_automatic_then_waits('Ready.', report('id-4'))
        self.revise(6)
        self.finished = DONE  # B1267: the answered turn reports its work done
        self.observe(state='Working')
        self.user_started = self.now + 1
        self.observe(source='user', timed=False)
        self.assert_the_answer_restarts_manual_reviews()

    def test_a_new_blocker_after_an_approval_does_not_prove_a_fix(self):
        self.start_task()
        self.block(3)
        self.request(4)
        self.observe({'%12': f'APPROVED {self.head}'})
        self.block(5, report('new'))
        self.assertIn('Stopped after 5 review rounds', self.send.call_args.args[1])
        self.assertEqual(self.paused()['rounds'], 5)
        self.assertEqual(self.auto_limits(), [5])

    def test_successful_approvals_use_the_last_two_rounds(self):
        for index in range(1, 10):
            self.block(index)
        for index in (10, 11):
            self.request(index)
            self.observe({'%12': f'APPROVED {self.head}'})
            self.assertEqual(review_links.approved_commits()['%13']['%12']['commit'], self.head)
        self.observe(state='Working')
        self.observe()
        self.assertEqual(review_links.grantable({'%13': WORKER_THREAD}), {})
        self.assertEqual(review_links.escalated(self.entries), set())
        self.alert.assert_not_called()
        self.block(12)
        self.assertEqual(self.paused()['rounds'], 11)
        self.alert.assert_called_once()
        self.assertEqual(len(audit.query(kinds=['review.verdict'])['entries']), 11)

    def assert_resuming_keeps_a_final_approval_complete(self, *, hold_before_approval, finish_only=False):
        for index in range(1, 5):
            self.block(index)
        self.request(5)
        if hold_before_approval:
            self.assertTrue(review_links.hold('%13', '%12'))
        self.observe({'%12': f'APPROVED {self.head}'})
        if not hold_before_approval:
            self.assertTrue(review_links.hold('%13', '%12'))
        self.finished = 'The approved commit is unchanged.\n\nNeeds you: no'
        self.observe(state='Working')
        self.observe(finish_only=finish_only)
        self.send.reset_mock()

        self.assertTrue(review_links.resume('%13', '%12'))
        self.observe(finish_only=finish_only)
        self.observe(finish_only=finish_only)

        self.assertEqual(review_links.approved_commits()['%13']['%12']['commit'], self.head)
        self.assertEqual(review_links.grantable({'%13': WORKER_THREAD}), {})
        self.assertEqual(review_links.escalated(self.entries), set())
        self.assertFalse(review_links.unreviewed_work(self.worker, self.reviewer, self.scope))
        self.send.assert_not_called()
        self.alert.assert_not_called()

        self.request(6)
        self.assertEqual(self.paused()['rounds'], 5)
        self.assertEqual(self.auto_limits(), [5])

    def test_resuming_a_review_held_before_its_final_approval_keeps_it_complete(self):
        self.assert_resuming_keeps_a_final_approval_complete(hold_before_approval=True)

    def test_resuming_a_review_held_after_its_final_approval_keeps_it_complete(self):
        self.assert_resuming_keeps_a_final_approval_complete(hold_before_approval=False)

    def test_resuming_with_only_the_approval_acknowledgement_finish_time_keeps_it_complete(self):
        self.assert_resuming_keeps_a_final_approval_complete(hold_before_approval=False, finish_only=True)

    def test_stale_approvals_spend_a_round_of_an_automatic_grant(self):
        self.start_task()
        self.block(3)
        self.request(40)
        self.observe({'%12': 'APPROVED ' + 'f' * 40})
        for index in range(4, 11):
            self.block(index)
        self.assertEqual(self.paused()['rounds'], 11)
        self.assertEqual(self.auto_limits(), [5, 7, 9, 11])
        self.assertIn('Stopped after 11 review rounds', self.send.call_args.args[1])

    def test_a_browser_grant_keeps_the_automatic_tasks_cumulative_count(self):
        for index in range(1, 11):
            self.block(index)
        self.add_peer()
        self.request(11)
        self.observe({'%14': report('peer')})
        with audit.acting('ui'):
            self.assertEqual(review_links.grant('%13', WORKER_THREAD, self.paused()['token']), 13)
        self.observe()
        self.revise(12)
        self.observe(state='Working')
        self.observe(source='review-grant')
        self.observe({'%12': report('new')})
        self.block(13, report('still-open'))
        self.assertEqual(self.paused()['rounds'], 13)

    def test_past_open_ids_cannot_be_omitted_to_earn_a_grant(self):
        self.block(1, report('alpha, beta'))
        self.block(2, report('gamma', 'alpha'))
        self.block(3, report('delta', 'gamma'))
        self.assertEqual(self.grants(), [])
        self.assertEqual(self.paused()['rounds'], 3)

    def test_prose_beside_a_plain_grant_request_keeps_the_pause(self):
        self.start_task()
        self.finished = ('Choose between A and B in the next review.\nPlease continue the review.\n\n'
                         'What I need from you:\n\n1. Tap Allow 2 more rounds in Tether.\n\nNeeds you: yes')
        self.block(3)
        self.assertEqual(self.auto_limits(), [])
        self.assertEqual(self.paused()['rounds'], 3)

    def test_a_plain_listed_grant_request_earns_the_grant(self):
        self.start_task()
        self.finished = ('What I need from you:\n\n1. Tap Allow 2 more rounds in Tether.\n\n'
                         'Next: Tap Allow 2 more rounds.\n\nNeeds you: yes')
        self.block(3)
        self.assertEqual(self.auto_limits(), [5])

    def test_only_the_plain_grant_request_can_earn_a_grant_with_a_yes_status(self):
        self.start_task()
        self.finished = 'Allow 2 more rounds.\n\nNeeds you: yes'
        self.block(3)
        self.assertEqual(self.auto_limits(), [5])

    def test_a_question_beside_the_grant_request_keeps_the_pause(self):
        self.assert_automatic_then_waits('What I need from you:\n\nWhich default do you want?\n\n'
                                         '1. Tap Allow 2 more rounds.\n\nNeeds you: yes')

    def add_peer(self):
        peer = dict(self.reviewer, id='%14', thread='99fa8832-ceae-44ca-9882-aed1e62328bd')
        self.entries.append(peer)
        self.add(peer)
        return peer

    def request_from_pair(self):
        self.start_task()
        peer = self.add_peer()
        self.request(3)
        self.assertTrue(any(call.args[0] == peer and 'Review id:' in call.args[1] for call in self.send.call_args_list))

    def start_pair(self, *, first_deferred=False):
        self.add_peer()
        for index in (1, 2):
            self.request(index, new_task=index == 1)
            first = report(f'id-{index}', 'none' if index == 1 else 'id-1')
            if first_deferred and index == 2:
                first = 'DEFERRED. Wait for the next commit.'
            peer = report(f'peer-{index}', 'none' if index == 1 else 'peer-1')
            self.observe({'%12': first, '%14': peer})
            self.observe()
        self.request(3)

    def test_staggered_reviewers_can_earn_a_grant_after_both_show_progress(self):
        self.start_pair()
        self.observe({'%12': report('id-3', 'id-2')})
        self.assertEqual(self.auto_limits(), [])
        self.alert.assert_not_called()
        self.observe({'%14': report('peer-3', 'peer-2')})
        self.assertEqual(self.auto_limits(), [7])
        self.alert.assert_not_called()

    def test_a_peer_that_repeats_a_finding_cannot_clear_the_pending_grant(self):
        self.start_pair()
        self.observe({'%12': report('id-3', 'id-2'), '%14': report('peer-2')})
        self.assertEqual(self.auto_limits(), [])
        self.assertEqual(self.paused()['rounds'], 3)

    def test_a_settled_peer_that_repeats_a_finding_also_blocks_the_grant(self):
        self.start_pair(first_deferred=True)
        self.observe({'%12': report('id-1')})
        self.observe({'%14': report('peer-3', 'peer-2')})
        self.assertEqual(self.auto_limits(), [])
        self.assertEqual(self.paused()['rounds'], 3)

    def test_a_settled_peer_can_supply_verified_progress(self):
        self.start_pair(first_deferred=True)
        self.observe({'%12': report('id-3', 'id-1')})
        self.observe({'%14': report('peer-3', 'peer-2')})
        self.assertEqual(self.auto_limits(), [7])
        self.alert.assert_not_called()

    def test_the_ordinary_cap_applies_after_a_pending_peer_stalls(self):
        self.start_pair()
        self.observe({'%12': report('id-3', 'id-2')})
        self.alert.assert_not_called()
        for _ in range(31):
            self.observe()
        self.assertEqual(self.auto_limits(), [])
        self.assertEqual(self.paused()['rounds'], 3)

    def test_a_peer_asking_for_mak_blocks_a_progressing_reviewer(self):
        self.request_from_pair()
        self.observe({'%12': report('id-3', 'id-2'), '%14': report('peer', needs_mak='yes')})
        self.assertEqual(self.grants(), [])
        self.assertEqual(self.paused()['rounds'], 3)

    def test_a_peer_approval_of_the_same_commit_can_confirm_the_grant(self):
        self.request_from_pair()
        self.observe({'%14': f'APPROVED {self.head}'})
        self.observe({'%12': report('id-3', 'id-2')})
        self.assertEqual(len(self.grants()), 1)

    def test_a_peers_new_deferral_replaces_its_old_verdict(self):
        self.request_from_pair()
        self.observe({'%14': report('peer')})
        self.request(3)
        self.observe({'%14': 'DEFERRED. Wait.\n\nNeeds Mak: yes'})
        self.observe({'%12': report('id-3', 'id-2')})
        self.assertEqual(self.grants(), [])

    def test_a_peer_approval_with_a_formatted_ask_refuses_the_grant(self):
        self.request_from_pair()
        self.observe({'%12': report('id-3', 'id-2'), '%14': f'APPROVED {self.head}\n\n**Needs Mak: yes**'})
        self.assertEqual(self.grants(), [])

    def test_the_final_named_scope_read_must_still_verify_the_commit(self):
        self.start_task()
        self.request(3)
        scope = Mock(side_effect=[self.scope(self.worker), None])
        self.observe({'%12': report('id-3', 'id-2')}, scope=scope)
        self.assertEqual(scope.call_args.args[0]['review_folder'], str(self.folder))
        self.assertEqual(self.paused()['rounds'], 3)
        self.assertEqual(self.grants(), [])

    def test_worker_answer_is_read_after_the_final_scope(self):
        self.start_task()
        self.request(3)

        def scope(entry):
            if entry.get('review_folder'):
                self.finished = 'What I need from you:\n\n1. Choose the default.\n\nNeeds you: yes'
            return self.scope(entry)

        self.observe({'%12': report('id-3', 'id-2')}, scope=scope)
        self.assertEqual(self.auto_limits(), [])

    def test_fresh_working_state_cannot_spend_an_older_reply(self):
        self.start_task()
        self.request(3)
        self.observe({'%12': report('id-3', 'id-2')}, fresh=lambda entry: {'state': 'Working'})
        self.assertEqual(self.auto_limits(), [])

    def test_refreshing_the_worker_does_not_reuse_an_earlier_head(self):
        self.start_task()
        self.request(3)

        def fresh(entry):
            self.revise(4)
            return {'state': 'Idle'}

        self.observe({'%12': report('id-3', 'id-2')}, fresh=fresh)
        self.assertEqual(self.auto_limits(), [])
        self.assertEqual(self.paused()['rounds'], 3)

    def test_a_new_transcript_record_invalidates_the_final_grant_check(self):
        self.start_task()
        self.request(3)
        checked = []

        def scope(entry):
            checked.append(entry)
            if len(checked) == 3:
                Path(self.worker['transcript']).write_text('New turn started.\n')
            return self.scope(entry)

        self.observe({'%12': report('id-3', 'id-2')}, scope=scope)
        self.assertEqual(len(checked), 3)
        self.assertEqual(self.auto_limits(), [])
        self.assertEqual(self.paused()['rounds'], 3)


class WorkerReviewReplyTests(unittest.TestCase):
    def test_an_unreadable_project_override_cannot_fall_back_to_full_auto(self):
        shown = Mock(returncode=0, stdout='e89e1e21b318\n')
        with (patch.object(server.codex_level, '_tmux', return_value=shown),
              patch.object(server.autonomy, 'read_global', return_value=5),
              patch.object(server.autonomy, 'project_path', return_value=Mock(
                  read_text=Mock(side_effect=PermissionError)))):
            self.assertEqual(server.review_level({'id': '%13'}), 5)
            self.assertEqual(server.review_level({'id': '%13'}, strict=True), 0)

    def test_an_unfinished_native_turn_cannot_reuse_old_prose(self):
        def event(kind):
            return {'type': 'event_msg', 'payload': {'type': kind}}

        cases = (
            ('claude', [claude('user', 'Start'), claude_final('Ready.'), CLAUDE_DONE],
             [claude('user', 'Next'), claude('assistant', [{'type': 'tool_use', 'name': 'Read'}])]),
            ('codex', [event('task_started'), codex('user', 'Start'), codex('assistant', 'Ready.', phase='final_answer'),
                       event('task_complete')], [event('task_started'), codex('assistant', 'Working.', phase='commentary')]),
        )
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'worker.jsonl'
            for agent, finished, active in cases:
                with self.subTest(agent=agent):
                    entry = {'agent': agent, 'transcript': str(path)}
                    write_records(path, finished)
                    self.assertEqual(server.review_worker_reply(entry), 'Ready.')
                    write_records(path, active, 'a')
                    self.assertIsNone(server.review_worker_reply(entry))

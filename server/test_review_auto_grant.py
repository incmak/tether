"""The watcher spends the same cap allowance as a browser grant."""
import unittest_isolated  # noqa: F401
from pathlib import Path
import tempfile
from time import time
import unittest
from unittest.mock import Mock, patch

import audit
import review_links
import server
from test_review_links import CLAUDE_DONE, THREAD, WORKER_THREAD, claude, claude_final, codex, own_time, write_records


def report(opened, fixed='none', needs_mak='no'):
    return (f'Changes required.\n\nOpen finding IDs: {opened}\n'
            f'Fixed finding IDs: {fixed}\nNeeds Mak: {needs_mak}  \n\nNeeds you: no')


class AutoGrantTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(review_links, 'FILE', root / 'review-links.json'))
        self.enterContext(patch.object(review_links, '_last_sent', {}))
        self.enterContext(patch.object(audit, '_folder', return_value=root / 'audit'))
        self.now = time()
        self.enterContext(own_time(review_links, time=lambda: self.now, monotonic=lambda: self.now))
        self.repo = {'path': '/fixture/.git', 'dev': 1, 'ino': 2}
        self.enterContext(patch.object(review_links.review_scope, 'repo_identity', return_value=self.repo))
        self.worker = dict(id='%13', agent='claude', thread=WORKER_THREAD, registry=True, writable=True)
        self.reviewer = dict(id='%12', agent='codex', thread=THREAD, codex_binding='open', writable=True)
        self.entries = [self.worker, self.reviewer]
        self.send, self.alert = Mock(), Mock()
        self.level = 5
        self.finished = 'The patch is ready.\n\nNeeds you: no'
        self.head = ''
        self.user_started = None
        self.add(self.reviewer)

    def add(self, reviewer, *, reset=False):
        review_links.add(worker='%13', worker_thread=WORKER_THREAD, reviewer=reviewer['id'],
                         reviewer_thread=reviewer['thread'], name='Task', agent='claude', reset=reset)

    def observe(self, verdicts=None, *, state='Idle', source='review-feedback'):
        self.now += 10
        return review_links.observe(
            self.entries, lambda entry: {'state': state if entry is self.worker else 'Idle'},
            self.send, lambda entry: self.finished or '', alert=self.alert,
            review_reply=lambda entry, req: (verdicts or {}).get(entry['id']),
            work_mark=lambda entry: self.head, commit=lambda entry: self.head,
            scope=lambda entry: {'commit': self.head, 'folder': '/fixture', 'repo': self.repo,
                                 'dirty': False, 'mark': self.head},
            turn_source=lambda entry: (source, self.user_started if source == 'user' else self.now - 3, self.now - 2),
            level=lambda entry: self.level, worker_reply=lambda entry: self.finished)

    def request(self, index, *, new_task=False, repeat_user=False):
        self.head = f'{index:040x}'
        self.observe(state='Working')
        if new_task:
            self.user_started = self.now + 1
        self.observe(source='user' if new_task or repeat_user else 'review-feedback')

    def block(self, index, verdict=None, *, source_head=None):
        self.request(source_head or index, new_task=index == 1)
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
        self.block(5, verdict, source_head=4 if same_head else None)
        self.assertEqual(self.grants(), [grant])
        self.assertEqual(self.paused()['rounds'], 5)
        self.assertTrue(self.alert.called)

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
        self.assert_automatic_then_waits('What I need from you:\n\n1. Choose the default.\n\nNeeds you: yes')

    def test_reviewer_ask_keeps_the_existing_pause(self):
        self.assert_automatic_then_waits('Ready.', report('id-5', 'id-4', 'yes'))

    def test_missing_worker_reply_keeps_the_existing_pause(self):
        self.assert_automatic_then_waits()

    def test_lower_project_level_keeps_the_existing_pause(self):
        self.assert_automatic_then_waits('Ready.', level=4)

    def test_the_eleventh_round_stays_paused(self):
        for index in range(1, 12):
            self.block(index)
        self.assertEqual(sorted(row['detail']['limit'] for row in self.grants()), [5, 7, 9, 11])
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
        self.assertEqual(sorted(row['detail']['limit'] for row in self.grants()), [5, 7, 9, 11])

    def test_approval_does_not_cancel_the_spent_part_of_an_auto_grant(self):
        self.start_task()
        self.block(3)
        self.request(4)
        self.observe({'%12': f'APPROVED {self.head}'})
        self.block(5, report('new'))
        self.block(6, report('new'))
        self.assertEqual(self.paused()['rounds'], 5)

    def test_past_open_ids_cannot_be_omitted_to_earn_a_grant(self):
        self.block(1, report('alpha, beta'))
        self.block(2, report('gamma', 'alpha'))
        self.block(3, report('delta', 'gamma'))
        self.assertEqual(self.grants(), [])
        self.assertEqual(self.paused()['rounds'], 3)

    def test_the_plain_grant_request_and_prose_are_not_product_asks(self):
        self.start_task()
        self.finished = ('Choose between A and B in the next review.\n\nWhat I need from you:\n\n'
                         '1. Tap Allow 2 more rounds in Tether.\n\nNeeds you: yes')
        self.block(3)
        self.assertEqual(len(self.grants()), 1)

    def finish_with_peer(self, needs_mak):
        self.start_task()
        peer = dict(self.reviewer, id='%14', thread='99fa8832-ceae-44ca-9882-aed1e62328bd')
        self.entries.append(peer)
        self.add(peer)
        self.request(3)
        self.assertTrue(any(call.args[0] == peer and 'Review id:' in call.args[1] for call in self.send.call_args_list))
        self.observe({'%12': report('id-3', 'id-2'), '%14': report('peer', needs_mak=needs_mak)})

    def test_a_peer_asking_for_mak_blocks_a_progressing_reviewer(self):
        self.finish_with_peer('yes')
        self.assertEqual(self.grants(), [])
        self.assertEqual(self.paused()['rounds'], 3)

    def test_a_readable_peer_verdict_can_confirm_the_grant(self):
        self.finish_with_peer('no')
        self.assertEqual(len(self.grants()), 1)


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

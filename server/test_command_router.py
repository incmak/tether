import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)

from http.client import HTTPMessage
import io
import json
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

import command_history
import command_router as router
import file_lock
import paths


def make_entry(
    pane='%1',
    *,
    name='work',
    state='Idle',
    thread='thread-1',
    sleeping=False,
    blocked=False,
    urgent=False,
    ask=None,
    needs=None,
    approval=None,
    task=None,
    project=None,
    group=None,
    hold_epoch=None,
    approval_id=None,
    since=None,
    **extra,
):
    row = {
        'id': pane,
        'pane_name': name,
        'state': 'Sleeping' if sleeping else state,
        'thread': thread,
    }
    if sleeping:
        row['sleeping'] = {'at': 1000}
    if blocked:
        row['blocked'] = True
    if urgent:
        row['urgent'] = True
    if ask is not None:
        row['ask'] = ask
    if needs is not None:
        row['needs'] = needs
    if approval is not None:
        row['approval'] = approval
    if task is not None:
        row['task'] = task
    if project is not None:
        row['project'] = project
    if group is not None:
        row['group'] = group
    if hold_epoch is not None:
        row['hold_epoch'] = hold_epoch
    if approval_id is not None:
        row['approval_id'] = approval_id
    if since is not None:
        row['since'] = since
    row.update(extra)
    return row


class FakeHandler:
    """Minimal HTTP handler double matching server.Handler's rfile/headers/respond interface."""

    def __init__(self, path, payload=None, *, raw_bytes=None, content_length=None):
        self.path = path
        if raw_bytes is None:
            raw_bytes = json.dumps(payload, ensure_ascii=False).encode('utf-8') if payload is not None else b''
        self.rfile = io.BytesIO(raw_bytes)
        self.headers = HTTPMessage()
        length = len(raw_bytes) if content_length is None else content_length
        self.headers['Content-Length'] = str(length)
        self.status = None
        self.body = None

    def respond(self, status, payload):
        self.status = status
        self.body = payload


class FakeWriteAuth:
    """Standalone double matching the write_auth.py contract."""

    class StaleTarget(Exception):
        pass

    class ConfirmError(Exception):
        pass

    def __init__(self):
        self.tokens = {}
        self.receipts = {}
        self.identity_calls = []

    def issue_token(self, binding, now=None):
        token = f'tok-{secrets.token_hex(8)}'
        stored = dict(binding)
        self.tokens[token] = stored
        return {'token': token, 'expires': (now or 1000) + 60, 'binding': stored}

    def verify_and_consume(self, token, expected_binding, now=None):
        if token not in self.tokens:
            raise self.ConfirmError('Confirmation token is unknown or already used.')
        stored = self.tokens.pop(token)
        if stored != expected_binding:
            raise self.ConfirmError('Confirmation target changed before execution.')
        return stored

    def check_identity(self, entry, *, thread=None, hold_epoch=None, ask_id=None, approval_id=None):
        self.identity_calls.append({
            'pane': entry.get('id'),
            'thread': thread,
            'hold_epoch': hold_epoch,
            'ask_id': ask_id,
            'approval_id': approval_id,
        })
        if thread is not None and entry.get('thread') != thread:
            raise self.StaleTarget('Conversation thread changed.')
        if hold_epoch is not None and entry.get('hold_epoch') != hold_epoch:
            raise self.StaleTarget('Hold epoch changed.')
        live_ask = (entry.get('ask') or {}).get('id') if isinstance(entry.get('ask'), dict) else entry.get('ask_id')
        if ask_id is not None and live_ask != ask_id:
            raise self.StaleTarget('Ask occurrence changed.')
        live_appr = entry.get('approval_id')
        if live_appr is None and isinstance(entry.get('approval'), dict):
            live_appr = entry['approval'].get('id')
        if approval_id is not None and live_appr != approval_id:
            raise self.StaleTarget('Approval prompt changed.')

    def record_receipt(self, op_id, result):
        self.receipts[op_id] = dict(result)

    def get_receipt(self, op_id):
        return self.receipts.get(op_id)


class HandlesTests(unittest.TestCase):
    def test_handles_matches_only_command_router_paths(self):
        self.assertTrue(router.handles(router.ROUTE_PATH))
        self.assertTrue(router.handles(router.EXECUTE_PATH))
        self.assertTrue(router.handles(router.ROUTE_PATH + '?x=1'))
        self.assertTrue(router.handles(router.EXECUTE_PATH + '?x=1'))
        self.assertFalse(router.handles('/mobile/api/command-history'))
        self.assertFalse(router.handles('/mobile/api/command/other'))
        self.assertFalse(router.handles('/mobile/api/command/route/extra'))
        self.assertFalse(router.handles(None))


class NavigateAndStatusTests(unittest.TestCase):
    def setUp(self):
        self.entries = [
            make_entry(
                '%1',
                name='B123 auth',
                state='Approval',
                thread='t-auth',
                approval={'id': 'appr-1', 'text': 'Bash · pytest'},
                needs={'kind': 'approval', 'text': 'Bash · pytest'},
                ask={'id': 'ask111111111', 'kind': 'approval', 'since': 100, 'next': 'Run pytest'},
            ),
            make_entry(
                '%2',
                name='B456 ui-polish',
                state='Idle',
                thread='t-ui',
                ask={'id': 'ask222222222', 'kind': 'reply', 'since': 200, 'next': 'Pick button copy'},
            ),
            make_entry('%3', name='B789 indexing', state='Working', thread='t-idx'),
            make_entry('%4', name='docs', sleeping=True, thread='t-docs',
                       ask={'id': 'ask444444444', 'kind': 'reply', 'since': 50}),
            make_entry('%5', name='scratch', state='Idle', thread='t-idle',
                       ask={'id': 'ask555555555', 'kind': 'reply', 'since': 60,
                            'later': {'at': 70, 'by': 'you', 'entry': None}}),
        ]

    def test_navigate_prefix_is_read_only_and_takes_precedence(self):
        for raw, expected_arg in (
            ('> inbox', 'inbox'),
            ('>   settings/autonomy  ', 'settings/autonomy'),
            ('>', ''),
            ('> @%1 approve', '@%1 approve'),
            ('> start B123', 'start B123'),
            ('> handled', 'handled'),
        ):
            with self.subTest(raw=raw):
                res = router.route_command(raw, self.entries, focused_pane='%1')
                self.assertEqual(res, {'kind': 'navigate', 'arg': expected_arg, 'write': False})

    def test_status_summary_counts_and_refs(self):
        answer, refs = router.status_summary('', self.entries)
        self.assertIn('1 blocked', answer)
        self.assertIn('1 asking', answer)
        self.assertIn('1 working', answer)
        self.assertIn('1 sleeping', answer)
        self.assertIn('1 idle', answer)
        self.assertIn('%1', refs)
        self.assertIn('B123', refs)
        self.assertIn('%2', refs)
        self.assertIn('B456', refs)
        # Deferred (later) and sleeping tabs are excluded from blocked/asking refs.
        self.assertNotIn('%4', refs)
        self.assertNotIn('%5', refs)

    def test_status_summary_empty_entries(self):
        answer, refs = router.status_summary('', [])
        self.assertIn('0 blocked', answer)
        self.assertIn('0 asking', answer)
        self.assertIn('0 working', answer)
        self.assertIn('0 sleeping', answer)
        self.assertEqual(refs, [])

    def test_status_query_prefix_never_writes(self):
        for raw in ('?', '? status', '? blocked', '? @%1 approve', '? yes', '? start B123', '? handled'):
            with self.subTest(raw=raw):
                res = router.route_command(raw, self.entries, focused_pane='%1')
                self.assertEqual(res['kind'], 'status')
                self.assertFalse(res['write'])
                self.assertIsInstance(res['answer'], str)
                self.assertIsInstance(res['refs'], list)

    def test_status_query_specific_task_and_pane_lookups(self):
        res_task = router.route_command('? #B123', self.entries)
        self.assertEqual(res_task['kind'], 'status')
        self.assertFalse(res_task['write'])
        self.assertIn('%1', res_task['answer'])
        self.assertIn('blocked', res_task['answer'])
        self.assertIn('Bash · pytest', res_task['answer'])
        self.assertEqual(res_task['refs'], ['%1', 'B123'])

        res_pane = router.route_command('? status %3', self.entries)
        self.assertIn('%3', res_pane['answer'])
        self.assertIn('working', res_pane['answer'])
        self.assertEqual(res_pane['refs'], ['%3', 'B789'])

        res_missing = router.route_command('? #B999', self.entries)
        self.assertIn('No tab matches', res_missing['answer'])
        self.assertEqual(res_missing['refs'], [])

    def test_status_query_category_and_name_lookups(self):
        answer, refs = router.status_summary('blocked', self.entries)
        self.assertIn('1 blocked', answer)
        self.assertEqual(refs, ['%1', 'B123'])

        answer, refs = router.status_summary('waiting', self.entries)
        self.assertIn('2 waiting', answer)
        self.assertEqual(refs, ['%1', 'B123', '%2', 'B456'])

        answer, refs = router.status_summary('sleeping', self.entries)
        self.assertIn('1 sleeping', answer)
        self.assertEqual(refs, ['%4'])

        answer, refs = router.status_summary('docs', self.entries)
        self.assertIn('%4 (docs): sleeping', answer)
        self.assertEqual(refs, ['%4'])

    def test_plain_non_imperative_text_falls_back_to_read_only_status(self):
        for raw in (
            '',
            '   ',
            'what is happening right now',
            'no tabs should be failing',
            'ok what is blocked',
            'yes we should check tomorrow',
            'handled that yesterday',
            'starting a new discussion later',
            'new task looks great',
            'how is #B456 doing?',
        ):
            with self.subTest(raw=raw):
                res = router.route_command(raw, self.entries, focused_pane='%1')
                self.assertEqual(res['kind'], 'status')
                self.assertFalse(res['write'])
                self.assertTrue(res['answer'])


class ExplicitTargetTests(unittest.TestCase):
    def setUp(self):
        self.entries = [
            make_entry('%1', name='B12 auth', thread='t1',
                       ask={'id': 'ask000000001', 'kind': 'approval', 'since': 100}, blocked=True),
            make_entry('%10', name='B120 billing', thread='t10'),
            make_entry('%2', name='api', thread='t2'),
            make_entry('%3', name='api-v2', thread='t3'),
            make_entry('%4', name='worker-alpha', thread='t4',
                       ask={'id': 'ask000000004', 'kind': 'reply', 'since': 300}),
            make_entry('%5', name='worker-beta', thread='t5',
                       ask={'id': 'ask000000005', 'kind': 'reply', 'since': 150, 'urgent': True}),
            make_entry('%6', name='worker-gamma', thread='t6',
                       ask={'id': 'ask000000006', 'kind': 'approval', 'since': 200}, blocked=True),
            make_entry('%7', name='worker-delta', thread='t7'),
        ]

    def test_at_exact_pane_does_not_match_prefix_pane(self):
        res = router.route_command('@%1 run pytest', self.entries)
        self.assertEqual(res, {
            'kind': 'send',
            'write': True,
            'needs_confirm': False,
            'target': {'pane': '%1', 'name': 'B12 auth', 'thread': 't1', 'ask_id': 'ask000000001'},
            'body': 'run pytest',
        })

    def test_at_exact_task_ref_does_not_match_longer_task_id(self):
        for ref in ('@B12', '@#B12', '@b12', '@B12:'):
            with self.subTest(ref=ref):
                res = router.route_command(f'{ref} ship it', self.entries)
                self.assertEqual(res['kind'], 'send')
                self.assertTrue(res['write'])
                self.assertFalse(res['needs_confirm'])
                self.assertEqual(res['target']['pane'], '%1')
                self.assertEqual(res['body'], 'ship it')

    def test_at_exact_name_beats_token_match(self):
        res = router.route_command('@api deploy now', self.entries)
        self.assertEqual(res['kind'], 'send')
        self.assertEqual(res['target']['pane'], '%2')
        self.assertEqual(res['body'], 'deploy now')

    def test_at_quoted_name_and_multiline_body(self):
        res = router.route_command('@"B12 auth" line 1\nline 2', self.entries)
        self.assertEqual(res['kind'], 'send')
        self.assertEqual(res['target']['pane'], '%1')
        self.assertEqual(res['body'], 'line 1\nline 2')

    def test_at_bad_target_never_falls_back_to_waiting_or_focused_pane(self):
        # Even when %1 is blocked and focused, bad @refs MUST refuse with bad_target.
        for raw in ('@ghost yes', '@%99 approve', '@B999 ok', '@#B1 yes', '@', '@   '):
            with self.subTest(raw=raw):
                res = router.route_command(raw, self.entries, focused_pane='%1')
                self.assertEqual(res['kind'], 'bad_target')
                self.assertFalse(res['write'])
                self.assertNotIn('target', res)

    def test_at_ambiguous_returns_up_to_three_prioritized_candidates(self):
        res = router.route_command('@worker check status', self.entries)
        self.assertEqual(res['kind'], 'ambiguous')
        self.assertFalse(res['write'])
        self.assertEqual(res['ref'], 'worker')
        self.assertEqual(res['body'], 'check status')
        self.assertEqual(len(res['candidates']), 3)
        # Blocked (%6) > urgent (%5) > normal waiting (%4); non-waiting (%7) cut off.
        self.assertEqual([c['pane'] for c in res['candidates']], ['%6', '%5', '%4'])

    def test_at_target_without_body_does_not_write(self):
        res = router.route_command('@%2', self.entries)
        self.assertEqual(res['kind'], 'status')
        self.assertFalse(res['write'])
        self.assertIn('%2', res['refs'])

    def test_at_target_overrides_focused_pane(self):
        res = router.route_command('@%2 ping', self.entries, focused_pane='%1')
        self.assertEqual(res['kind'], 'send')
        self.assertEqual(res['target']['pane'], '%2')


class QueueActionAndStartPreviewTests(unittest.TestCase):
    def setUp(self):
        self.entries = [
            make_entry('%1', name='auth', thread='t1',
                       ask={'id': 'ask111111111', 'kind': 'reply', 'since': 100}),
            make_entry('%2', name='billing', thread='t2',
                       ask={'id': 'ask222222222', 'kind': 'reply', 'since': 200}),
        ]

    def test_handled_and_later_with_focused_pane_need_no_confirm(self):
        for raw, expected_action in (
            ('handled', 'handled'),
            ('Handled!', 'handled'),
            ('mark handled', 'handled'),
            ('later', 'later'),
            ('LATER.', 'later'),
            ('mark later', 'later'),
        ):
            with self.subTest(raw=raw):
                res = router.route_command(raw, self.entries, focused_pane='%2')
                self.assertEqual(res, {
                    'kind': 'queue_action',
                    'action': expected_action,
                    'write': True,
                    'needs_confirm': False,
                    'target': {'pane': '%2', 'name': 'billing', 'thread': 't2', 'ask_id': 'ask222222222'},
                })

    def test_handled_with_missing_focused_pane_refuses(self):
        res = router.route_command('handled', self.entries, focused_pane='%99')
        self.assertEqual(res['kind'], 'bad_target')
        self.assertFalse(res['write'])

    def test_handled_without_focused_pane_confirms_single_or_disambiguates_multiple(self):
        single = router.route_command('handled', [self.entries[0]])
        self.assertEqual(single['kind'], 'queue_action')
        self.assertTrue(single['write'])
        self.assertTrue(single['needs_confirm'])
        self.assertTrue(single['guessed'])
        self.assertEqual(single['target']['pane'], '%1')

        multi = router.route_command('later', self.entries)
        self.assertEqual(multi['kind'], 'ambiguous')
        self.assertFalse(multi['write'])
        self.assertEqual([c['pane'] for c in multi['candidates']], ['%1', '%2'])

        none_waiting = router.route_command('handled', [make_entry('%3', name='idle')])
        self.assertEqual(none_waiting['kind'], 'bad_target')
        self.assertFalse(none_waiting['write'])

    def test_start_and_new_task_always_require_confirm(self):
        for raw, project, expected_body, expected_project in (
            ('start B123', 'tether', 'B123', 'tether'),
            ('START #B456', None, '#B456', ''),
            ('new task: refactor command router', 'tether', 'refactor command router', 'tether'),
            ('New Task: fix mobile focus', None, 'fix mobile focus', ''),
        ):
            with self.subTest(raw=raw):
                res = router.route_command(raw, self.entries, project=project)
                self.assertEqual(res, {
                    'kind': 'start_preview',
                    'write': True,
                    'needs_confirm': True,
                    'project': expected_project,
                    'body': expected_body,
                })

    def test_incomplete_start_and_new_task_do_not_write(self):
        for raw in ('start', 'start   ', 'new task:', 'new task:   '):
            with self.subTest(raw=raw):
                res = router.route_command(raw, self.entries)
                self.assertEqual(res['kind'], 'status')
                self.assertFalse(res['write'])


class GuessedReplyTests(unittest.TestCase):
    def test_all_guessed_reply_words_require_confirm_for_single_waiting_pane(self):
        entries = [
            make_entry('%1', name='working', state='Working'),
            make_entry('%2', name='auth', state='Approval', thread='t2',
                       ask={'id': 'ask222222222', 'kind': 'approval', 'since': 100}),
        ]
        for word in ('yes', 'approve', 'allow', 'ship', 'ok', 'go', 'skip', 'no', 'deny', 'YES!', 'Approve.'):
            with self.subTest(word=word):
                res = router.route_command(word, entries)
                self.assertEqual(res, {
                    'kind': 'send',
                    'write': True,
                    'needs_confirm': True,
                    'guessed': True,
                    'target': {'pane': '%2', 'name': 'auth', 'thread': 't2', 'ask_id': 'ask222222222'},
                    'body': word,
                })

    def test_priority_blocked_beats_urgent_beats_oldest(self):
        urgent_old = make_entry('%1', name='urgent-old', thread='t1',
                                ask={'id': 'ask111111111', 'kind': 'reply', 'urgent': True, 'since': 50})
        blocked_new = make_entry('%2', name='blocked-new', state='Approval', thread='t2',
                                 ask={'id': 'ask222222222', 'kind': 'approval', 'since': 300})
        normal_oldest = make_entry('%3', name='normal-oldest', thread='t3',
                                   ask={'id': 'ask333333333', 'kind': 'reply', 'since': 10})
        sleeping_blocked = make_entry('%4', name='asleep', sleeping=True, blocked=True, since=1)

        # Blocked beats urgent and oldest.
        res1 = router.route_command('yes', [normal_oldest, urgent_old, blocked_new, sleeping_blocked])
        self.assertEqual(res1['kind'], 'send')
        self.assertTrue(res1['needs_confirm'])
        self.assertTrue(res1['guessed'])
        self.assertEqual(res1['target']['pane'], '%2')

        # Urgent beats older normal asking.
        res2 = router.route_command('yes', [normal_oldest, urgent_old, sleeping_blocked])
        self.assertEqual(res2['kind'], 'send')
        self.assertTrue(res2['needs_confirm'])
        self.assertEqual(res2['target']['pane'], '%1')

        # Among normal asking panes with a specific verb (ship), oldest wins.
        normal_newer = make_entry('%5', name='normal-newer', thread='t5',
                                  ask={'id': 'ask555555555', 'kind': 'reply', 'since': 500})
        res3 = router.route_command('ship', [normal_newer, normal_oldest])
        self.assertEqual(res3['kind'], 'send')
        self.assertTrue(res3['needs_confirm'])
        self.assertEqual(res3['target']['pane'], '%3')

    def test_multiple_ambiguous_waiting_panes_and_ambiguous_text_returns_ambiguous(self):
        entries = [
            make_entry('%4', name='d', thread='t4', ask={'id': 'a4', 'kind': 'reply', 'since': 400}),
            make_entry('%1', name='a', thread='t1', ask={'id': 'a1', 'kind': 'reply', 'since': 100}),
            make_entry('%3', name='c', thread='t3', ask={'id': 'a3', 'kind': 'reply', 'since': 300}),
            make_entry('%2', name='b', thread='t2', ask={'id': 'a2', 'kind': 'reply', 'since': 200}),
        ]
        for word in ('yes', 'ok', 'go', 'no', 'skip'):
            with self.subTest(word=word):
                res = router.route_command(word, entries)
                self.assertEqual(res['kind'], 'ambiguous')
                self.assertFalse(res['write'])
                self.assertEqual(res['body'], word)
                self.assertEqual([c['pane'] for c in res['candidates']], ['%1', '%2', '%3'])

    def test_approval_verb_narrows_approval_vs_question_but_disambiguates_tied_approvals(self):
        approval_pane = make_entry('%1', name='bash', state='Approval', thread='t1',
                                   ask={'id': 'a1', 'kind': 'approval', 'since': 200})
        question_pane = make_entry('%2', name='question', state='Input needed', thread='t2',
                                   ask={'id': 'a2', 'kind': 'question', 'since': 100})

        narrowed = router.route_command('approve', [question_pane, approval_pane])
        self.assertEqual(narrowed['kind'], 'send')
        self.assertTrue(narrowed['needs_confirm'])
        self.assertEqual(narrowed['target']['pane'], '%1')

        # Ambiguous text ("yes") across two blocked panes returns ambiguous (oldest first).
        ambig = router.route_command('yes', [approval_pane, question_pane])
        self.assertEqual(ambig['kind'], 'ambiguous')
        self.assertFalse(ambig['write'])
        self.assertEqual([c['pane'] for c in ambig['candidates']], ['%2', '%1'])

        # Two tied-timestamp approval panes stay ambiguous even for "approve".
        approval_2 = make_entry('%3', name='git', state='Approval', thread='t3',
                                ask={'id': 'a3', 'kind': 'approval', 'since': 200})
        tied = router.route_command('approve', [approval_pane, approval_2])
        self.assertEqual(tied['kind'], 'ambiguous')
        self.assertFalse(tied['write'])
        self.assertEqual([c['pane'] for c in tied['candidates']], ['%1', '%3'])

    def test_guessed_reply_with_no_waiting_panes_refuses(self):
        entries = [
            make_entry('%1', name='working', state='Working'),
            make_entry('%2', name='idle', state='Idle'),
            make_entry('%3', name='asleep', sleeping=True),
        ]
        res = router.route_command('yes', entries)
        self.assertEqual(res['kind'], 'bad_target')
        self.assertFalse(res['write'])

    def test_reply_word_with_focused_pane_sends_without_guess_confirm(self):
        entries = [
            make_entry('%1', name='a', thread='t1', ask={'id': 'a1', 'kind': 'reply', 'since': 100}),
            make_entry('%2', name='b', thread='t2', ask={'id': 'a2', 'kind': 'reply', 'since': 200}),
        ]
        res = router.route_command('yes', entries, focused_pane='%2')
        self.assertEqual(res['kind'], 'send')
        self.assertTrue(res['write'])
        self.assertFalse(res['needs_confirm'])
        self.assertNotIn('guessed', res)
        self.assertEqual(res['target']['pane'], '%2')

    def test_short_reply_with_non_waiting_focused_pane_requires_confirm(self):
        entries = [
            make_entry('%1', name='busy', state='Working', thread='t1'),
            make_entry('%2', name='idle', state='Idle', thread='t2'),
            make_entry('%3', name='deferred', state='Idle', thread='t3',
                       ask={'id': 'a3', 'kind': 'reply', 'since': 100,
                            'later': {'at': 120, 'by': 'you', 'entry': None}}),
            make_entry('%4', name='appr', state='Approval', thread='t4',
                       approval={'id': 'appr-4', 'text': 'Bash · pytest'}),
        ]
        for pane in ('%1', '%2', '%3'):
            for word in ('ok', 'yes', 'approve', 'no', 'deny'):
                with self.subTest(pane=pane, word=word):
                    res = router.route_command(word, entries, focused_pane=pane)
                    self.assertEqual(res['kind'], 'send')
                    self.assertTrue(res['write'])
                    self.assertTrue(res['needs_confirm'])
                    self.assertEqual(res['target']['pane'], pane)
        # Focused pane actively on an approval prompt does not force guess confirmation.
        res_appr = router.route_command('approve', entries, focused_pane='%4')
        self.assertEqual(res_appr['kind'], 'send')
        self.assertTrue(res_appr['write'])
        self.assertFalse(res_appr['needs_confirm'])

    def test_sleeping_tab_refused_at_route_time_for_at_queue_and_short_replies(self):
        entries = [
            make_entry('%1', name='sleep-dict', sleeping=True, thread='t1',
                       ask={'id': 'a1', 'kind': 'reply', 'since': 10}),
            make_entry('%2', name='sleep-state', state='Asleep', thread='t2'),
            make_entry('%3', name='sleep-lower', state='sleeping', thread='t3'),
            make_entry('%4', name='awake', state='Idle', thread='t4'),
        ]
        for raw, focused in (
            ('@%1 hello', None),
            ('@sleep-dict hello', None),
            ('@%2 hello', None),
            ('@%3 hello', None),
            ('handled', '%1'),
            ('later', '%2'),
            ('yes', '%1'),
            ('ok', '%2'),
            ('approve', '%3'),
        ):
            with self.subTest(raw=raw, focused=focused):
                res = router.route_command(raw, entries, focused_pane=focused)
                self.assertEqual(res['kind'], 'bad_target')
                self.assertFalse(res['write'])
                self.assertEqual(res['error'], 'Tab is asleep. Wake it first before sending.')
                self.assertNotIn('target', res)


class HttpRouteAndExecuteTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'CONFIG', self.root))
        self.enterContext(patch.object(file_lock, '_SKIP', set()))
        self.enterContext(patch.object(file_lock, '_WARNED', set()))
        self.wa = FakeWriteAuth()
        self.entries = [
            make_entry(
                '%1',
                name='B123 auth',
                state='Approval',
                thread='thread-auth-1',
                hold_epoch=3,
                approval={'id': 'appr-1', 'text': 'Bash · pytest'},
                ask={'id': 'ask111111111', 'kind': 'approval', 'since': 100},
            ),
            make_entry('%2', name='B456 ui', state='Working', thread='thread-ui-1'),
            make_entry(
                '%3',
                name='B789 reply',
                state='Idle',
                thread='thread-reply-1',
                hold_epoch='boot1:3',
                ask={'id': 'ask333333333', 'kind': 'reply', 'since': 200},
            ),
        ]
        self.send_fn = Mock(return_value={'status': 'sent'})
        self.approval_fn = Mock(return_value={'status': 'sent'})
        self.ask_action_fn = Mock(return_value={'ask': None, 'waiting': 0})
        self.start_fn = Mock(return_value={'pane': '%9'})

    def _sessions(self):
        return list(self.entries)

    def test_post_route_issues_confirm_token_only_when_needed(self):
        h_direct = FakeHandler(router.ROUTE_PATH, {'text': '@%1 run tests'})
        issuer = Mock(side_effect=self.wa.issue_token)
        router.post_route(h_direct, self._sessions, issuer)
        self.assertEqual(h_direct.status, 200)
        self.assertEqual(h_direct.body['kind'], 'send')
        self.assertFalse(h_direct.body['needs_confirm'])
        self.assertNotIn('confirm_token', h_direct.body)
        issuer.assert_not_called()

        h_guess = FakeHandler(router.ROUTE_PATH, {'text': 'yes'})
        router.post_route(h_guess, self._sessions, issuer)
        self.assertEqual(h_guess.status, 200)
        self.assertEqual(h_guess.body['kind'], 'send')
        self.assertTrue(h_guess.body['needs_confirm'])
        self.assertTrue(h_guess.body['guessed'])
        self.assertTrue(h_guess.body['confirm_token'].startswith('tok-'))
        self.assertIn('readback', h_guess.body)
        self.assertEqual(h_guess.body['confirm_binding']['pane'], '%1')
        self.assertEqual(h_guess.body['confirm_binding']['thread'], 'thread-auth-1')
        self.assertEqual(h_guess.body['confirm_binding']['ask_id'], 'ask111111111')
        self.assertEqual(h_guess.body['confirm_binding']['hold_epoch'], 3)
        self.assertEqual(h_guess.body['confirm_binding']['approval_id'], 'appr-1')
        issuer.assert_called_once()

    def test_post_route_rejects_bad_and_oversized_bodies(self):
        h_bad = FakeHandler(router.ROUTE_PATH, raw_bytes=b'not-json')
        router.post_route(h_bad, self._sessions, self.wa.issue_token)
        self.assertEqual(h_bad.status, 400)

        h_big = FakeHandler(router.ROUTE_PATH, raw_bytes=b'{}', content_length=router.MAX_BODY_BYTES + 1)
        router.post_route(h_big, self._sessions, self.wa.issue_token)
        self.assertEqual(h_big.status, 413)

        h_no_text = FakeHandler(router.ROUTE_PATH, {'focused_pane': '%1'})
        router.post_route(h_no_text, self._sessions, self.wa.issue_token)
        self.assertEqual(h_no_text.status, 400)

    def test_post_execute_direct_send_and_real_command_history_recording(self):
        h = FakeHandler(router.EXECUTE_PATH, {
            'text': '@%3 run unit tests',
            'op_id': 'op-direct-0001',
            'project': 'tether',
            'expected': {'pane': '%3', 'thread': 'thread-reply-1', 'ask_id': 'ask333333333', 'hold_epoch': 'boot1:3'},
        })
        router.post_execute(
            h,
            self._sessions,
            self.send_fn,
            self.ask_action_fn,
            write_auth_mod=self.wa,
            history_mod=command_history,
        )
        self.assertEqual(h.status, 200)
        self.assertTrue(h.body['ok'])
        self.assertEqual(h.body['status'], 'sent')
        self.assertEqual(h.body['history_id'], 'op-direct-0001')
        self.send_fn.assert_called_once_with(
            self.entries[2],
            'run unit tests',
            {
                'pane': '%3',
                'thread': 'thread-reply-1',
                'hold_epoch': 'boot1:3',
                'ask_id': 'ask333333333',
                'approval_id': None,
            },
        )
        self.ask_action_fn.assert_not_called()

        saved = command_history.search()['entries']
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]['id'], 'op-direct-0001')
        self.assertEqual(saved[0]['text'], '@%3 run unit tests')
        self.assertEqual(saved[0]['project'], 'tether')
        self.assertEqual(saved[0]['route'], {
            'kind': 'send',
            'target': 'B789 reply',
            'pane': '%3',
            'conversation': 'thread-reply-1',
            'ask': 'ask333333333',
        })
        self.assertEqual(saved[0]['result'], {'status': 'sent'})

    def test_post_execute_queue_action_and_read_only_commands(self):
        h_queue = FakeHandler(router.EXECUTE_PATH, {
            'text': 'handled',
            'focused_pane': '%1',
            'op_id': 'op-queue-0001',
        })
        router.post_execute(
            h_queue, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history,
        )
        self.assertEqual(h_queue.status, 200)
        self.assertEqual(h_queue.body['kind'], 'queue_action')
        self.ask_action_fn.assert_called_once_with(self.entries[0], 'handled')
        self.send_fn.assert_not_called()

        h_status = FakeHandler(router.EXECUTE_PATH, {'text': '? blocked', 'op_id': 'op-status-001'})
        router.post_execute(
            h_status, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history,
        )
        self.assertEqual(h_status.status, 200)
        self.assertEqual(h_status.body['kind'], 'status')
        self.assertFalse(h_status.body['write'])
        self.send_fn.assert_not_called()

        h_nav = FakeHandler(router.EXECUTE_PATH, {'text': '> inbox', 'op_id': 'op-nav-00001'})
        router.post_execute(
            h_nav, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history,
        )
        self.assertEqual(h_nav.status, 200)
        self.assertEqual(h_nav.body['kind'], 'navigate')
        self.assertEqual(h_nav.body['arg'], 'inbox')

        saved_ids = {item['id']: item for item in command_history.search()['entries']}
        self.assertEqual(saved_ids['op-queue-0001']['result']['status'], 'answered')
        self.assertEqual(saved_ids['op-status-001']['result']['status'], 'answered')
        self.assertIn('1 blocked', saved_ids['op-status-001']['answer'])
        self.assertEqual(saved_ids['op-nav-00001']['result']['status'], 'answered')

    def test_post_execute_guessed_readback_confirmation_flow(self):
        # 1. Refused without confirm_token.
        h_missing = FakeHandler(router.EXECUTE_PATH, {'text': 'yes', 'op_id': 'op-guess-0001'})
        router.post_execute(
            h_missing, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history, approval_fn=self.approval_fn,
        )
        self.assertEqual(h_missing.status, 409)
        self.assertTrue(h_missing.body['needs_confirm'])
        self.send_fn.assert_not_called()
        self.approval_fn.assert_not_called()

        # 2. Refused with forged confirm_token.
        h_bad = FakeHandler(router.EXECUTE_PATH, {
            'text': 'yes',
            'op_id': 'op-guess-0001',
            'confirm_token': 'tok-forged',
        })
        router.post_execute(
            h_bad, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history, approval_fn=self.approval_fn,
        )
        self.assertEqual(h_bad.status, 409)
        self.send_fn.assert_not_called()
        self.approval_fn.assert_not_called()

        # 3. Route issues a valid read-back token, execute succeeds via approval_fn with the same op_id.
        h_route = FakeHandler(router.ROUTE_PATH, {'text': 'yes'})
        router.post_route(h_route, self._sessions, self.wa.issue_token)
        token = h_route.body['confirm_token']

        h_ok = FakeHandler(router.EXECUTE_PATH, {
            'text': 'yes',
            'op_id': 'op-guess-0001',
            'confirm_token': token,
        })
        router.post_execute(
            h_ok, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history, approval_fn=self.approval_fn,
        )
        self.assertEqual(h_ok.status, 200)
        self.assertTrue(h_ok.body['ok'])
        self.send_fn.assert_not_called()
        self.approval_fn.assert_called_once_with(
            self.entries[0],
            'yes',
            {
                'pane': '%1',
                'thread': 'thread-auth-1',
                'hold_epoch': 3,
                'ask_id': 'ask111111111',
                'approval_id': 'appr-1',
            },
        )

        # 4. Reusing the single-use token with a different op_id is refused.
        h_reuse = FakeHandler(router.EXECUTE_PATH, {
            'text': 'yes',
            'op_id': 'op-guess-0002',
            'confirm_token': token,
        })
        router.post_execute(
            h_reuse, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history, approval_fn=self.approval_fn,
        )
        self.assertEqual(h_reuse.status, 409)
        self.assertEqual(self.approval_fn.call_count, 1)
        self.send_fn.assert_not_called()

        # History captured all 3 refusals plus the 1 successful send.
        entries = command_history.search()['entries']
        statuses = [e['result']['status'] for e in entries]
        self.assertEqual(statuses.count('refused'), 3)
        self.assertEqual(statuses.count('sent'), 1)

    def test_post_execute_confirm_token_rejects_binding_drift_without_expected(self):
        h_route = FakeHandler(router.ROUTE_PATH, {'text': 'yes'})
        router.post_route(h_route, self._sessions, self.wa.issue_token)
        token = h_route.body['confirm_token']

        # Approval prompt changes on %1 before execute.
        self.entries[0]['approval'] = {'id': 'appr-2', 'text': 'Bash · rm -rf /tmp/x'}
        h_exec = FakeHandler(router.EXECUTE_PATH, {'text': 'yes', 'confirm_token': token})
        router.post_execute(
            h_exec, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history, approval_fn=self.approval_fn,
        )
        self.assertEqual(h_exec.status, 409)
        self.assertTrue(h_exec.body['needs_confirm'])
        self.send_fn.assert_not_called()
        self.approval_fn.assert_not_called()

    def test_post_execute_start_preview_requires_confirm(self):
        h_no_tok = FakeHandler(router.EXECUTE_PATH, {'text': 'start B777', 'project': 'tether'})
        router.post_execute(
            h_no_tok, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history, start_fn=self.start_fn,
        )
        self.assertEqual(h_no_tok.status, 409)
        self.start_fn.assert_not_called()

        h_route = FakeHandler(router.ROUTE_PATH, {'text': 'start B777', 'project': 'tether'})
        router.post_route(h_route, self._sessions, self.wa.issue_token)

        h_exec = FakeHandler(router.EXECUTE_PATH, {
            'text': 'start B777',
            'project': 'tether',
            'confirm_token': h_route.body['confirm_token'],
            'op_id': 'op-start-0001',
        })
        router.post_execute(
            h_exec, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history, start_fn=self.start_fn,
        )
        self.assertEqual(h_exec.status, 200)
        self.start_fn.assert_called_once_with('tether', 'B777', 'op-start-0001')
        self.assertEqual(h_exec.body['result'], {'pane': '%9'})
        self.assertEqual(h_exec.body['started'], {'pane': '%9'})
        saved = command_history.search()['entries']
        sent_row = next(e for e in saved if e['id'] == 'op-start-0001')
        self.assertEqual(sent_row['route']['task'], 'B777')
        self.assertEqual(sent_row['result']['status'], 'sent')

    def test_post_execute_start_preview_three_arg_and_two_arg_compatibility(self):
        # 1. 3-arg start_fn(project, body, op_id) receives op_id and returns started info.
        calls_3 = []
        started_3 = {
            'pane': '%14',
            'name': 'B901 task',
            'agent': 'claude',
            'place': {'session': '$1', 'group': '', 'sessionName': 'tether', 'groupName': ''},
        }

        def start_three(project, body, op_id):
            calls_3.append((project, body, op_id))
            return dict(started_3)

        h_route_3 = FakeHandler(router.ROUTE_PATH, {'text': 'start B901', 'project': 'tether'})
        router.post_route(h_route_3, self._sessions, self.wa.issue_token)
        tok_3 = h_route_3.body['confirm_token']

        exec_payload_3 = {
            'text': 'start B901',
            'project': 'tether',
            'confirm_token': tok_3,
            'op_id': 'op-start-3arg-01',
        }
        h_exec_3 = FakeHandler(router.EXECUTE_PATH, exec_payload_3)
        router.post_execute(
            h_exec_3, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history, start_fn=start_three,
        )
        self.assertEqual(h_exec_3.status, 200)
        self.assertTrue(h_exec_3.body['ok'])
        self.assertEqual(calls_3, [('tether', 'B901', 'op-start-3arg-01')])
        self.assertEqual(h_exec_3.body['started'], started_3)
        self.assertEqual(h_exec_3.body['result'], started_3)

        # Idempotent replay with same op_id returns cached started payload without restarting.
        h_replay_3 = FakeHandler(router.EXECUTE_PATH, exec_payload_3)
        router.post_execute(
            h_replay_3, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history, start_fn=start_three,
        )
        self.assertEqual(h_replay_3.status, 200)
        self.assertTrue(h_replay_3.body['replayed'])
        self.assertEqual(h_replay_3.body['started'], started_3)
        self.assertEqual(len(calls_3), 1)

        # 2. Legacy 2-arg start_fn(project, body) stub stays compatible and also populates started.
        calls_2 = []
        started_2 = {
            'pane': '%15',
            'name': 'B902 fix',
            'agent': 'codex',
            'place': {'session': '$2', 'group': 'g1', 'sessionName': 'General', 'groupName': 'Triage'},
        }

        def start_two(project, body):
            calls_2.append((project, body))
            return dict(started_2)

        h_route_2 = FakeHandler(router.ROUTE_PATH, {'text': 'new task: B902 fix', 'project': 'tether'})
        router.post_route(h_route_2, self._sessions, self.wa.issue_token)
        h_exec_2 = FakeHandler(router.EXECUTE_PATH, {
            'text': 'new task: B902 fix',
            'project': 'tether',
            'confirm_token': h_route_2.body['confirm_token'],
            'op_id': 'op-start-2arg-01',
        })
        router.post_execute(
            h_exec_2, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history, start_fn=start_two,
        )
        self.assertEqual(h_exec_2.status, 200)
        self.assertEqual(calls_2, [('tether', 'B902 fix')])
        self.assertEqual(h_exec_2.body['started'], started_2)
        self.assertEqual(h_exec_2.body['result'], started_2)

    def test_post_execute_stale_identity_returns_409_and_never_writes(self):
        for case, expected in (
            ('thread', {'thread': 'thread-stale'}),
            ('ask_id', {'ask_id': 'ask999999999'}),
            ('hold_epoch', {'hold_epoch': 2}),
            ('approval_id', {'approval_id': 'appr-old'}),
            ('pane', {'pane': '%9'}),
        ):
            with self.subTest(case=case):
                h = FakeHandler(router.EXECUTE_PATH, {
                    'text': '@%1 run tests',
                    'expected': expected,
                })
                router.post_execute(
                    h, self._sessions, self.send_fn, self.ask_action_fn,
                    write_auth_mod=self.wa, history_mod=command_history,
                )
                self.assertEqual(h.status, 409)
                self.assertFalse(h.body['ok'])
                self.assertTrue(h.body['stale'])
                self.send_fn.assert_not_called()

        # Every stale refusal is recorded in command history.
        refusals = [e for e in command_history.search()['entries'] if e['result']['status'] == 'refused']
        self.assertEqual(len(refusals), 5)

    def test_post_execute_op_id_idempotent_replay_prevents_double_send(self):
        payload = {'text': '@%2 deploy', 'op_id': 'op-idem-0001'}
        h1 = FakeHandler(router.EXECUTE_PATH, payload)
        router.post_execute(
            h1, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history,
        )
        self.assertEqual(h1.status, 200)
        self.assertFalse(h1.body.get('replayed', False))
        self.assertEqual(self.send_fn.call_count, 1)

        # Replay with the same op_id returns cached receipt and does NOT re-send or duplicate history.
        h2 = FakeHandler(router.EXECUTE_PATH, payload)
        router.post_execute(
            h2, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history,
        )
        self.assertEqual(h2.status, 200)
        self.assertTrue(h2.body['replayed'])
        self.assertTrue(h2.body['idempotent_replay'])
        self.assertEqual(h2.body['op_id'], 'op-idem-0001')
        self.assertEqual(self.send_fn.call_count, 1)
        self.assertEqual(len(command_history.search()['entries']), 1)

    def test_post_execute_invalid_request_fields_return_400(self):
        for payload in (
            {'text': '@%1 hi', 'op_id': 'short'},
            {'text': '@%1 hi', 'op_id': 'bad.id!'},
            {'text': '@%1 hi', 'confirm_token': 123},
            {'text': '@%1 hi', 'expected': 'not-a-dict'},
        ):
            with self.subTest(payload=payload):
                h = FakeHandler(router.EXECUTE_PATH, payload)
                router.post_execute(
                    h, self._sessions, self.send_fn, self.ask_action_fn,
                    write_auth_mod=self.wa, history_mod=command_history,
                )
                self.assertEqual(h.status, 400)
                self.send_fn.assert_not_called()

    def test_post_execute_guessed_reply_replay_with_same_op_id_uses_receipt(self):
        h_route = FakeHandler(router.ROUTE_PATH, {'text': 'yes'})
        router.post_route(h_route, self._sessions, self.wa.issue_token)
        token = h_route.body['confirm_token']

        payload = {'text': 'yes', 'op_id': 'op-guess-replay1', 'confirm_token': token}
        h1 = FakeHandler(router.EXECUTE_PATH, payload)
        router.post_execute(
            h1, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history, approval_fn=self.approval_fn,
        )
        self.assertEqual(h1.status, 200)
        self.assertEqual(self.approval_fn.call_count, 1)
        self.send_fn.assert_not_called()

        # Network retry of the same op_id succeeds via receipt even though token was already consumed.
        h2 = FakeHandler(router.EXECUTE_PATH, payload)
        router.post_execute(
            h2, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history, approval_fn=self.approval_fn,
        )
        self.assertEqual(h2.status, 200)
        self.assertTrue(h2.body['replayed'])
        self.assertTrue(h2.body['idempotent_replay'])
        self.assertEqual(self.approval_fn.call_count, 1)
        self.send_fn.assert_not_called()
        self.assertEqual(len(command_history.search()['entries']), 1)

    def test_post_execute_handles_send_errors_queued_status_and_emoji_clipping(self):
        # Queued status is preserved in history.
        queued_send = Mock(return_value={'status': 'queued'})
        h_q = FakeHandler(router.EXECUTE_PATH, {'text': '@%2 ' + ('😀' * 3900), 'op_id': 'op-emoji-0001'})
        router.post_execute(
            h_q, self._sessions, queued_send, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history,
        )
        self.assertEqual(h_q.status, 200)
        self.assertEqual(h_q.body['status'], 'queued')
        saved = command_history.search()['entries']
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]['result']['status'], 'queued')

        # Error mapping on send_fn exceptions.
        for exc, expected_status in (
            (self.wa.StaleTarget('changed'), 409),
            (ValueError('bad input'), 400),
            (OSError('tmux down'), 503),
        ):
            with self.subTest(exc=type(exc).__name__):
                h_err = FakeHandler(router.EXECUTE_PATH, {'text': '@%2 ping'})
                router.post_execute(
                    h_err, self._sessions, Mock(side_effect=exc), self.ask_action_fn,
                    write_auth_mod=self.wa, history_mod=command_history,
                )
                self.assertEqual(h_err.status, expected_status)
                self.assertFalse(h_err.body['ok'])

        # History OSError does not fail an already-completed write or drop receipt recording.
        failing_history = Mock()
        failing_history.append.side_effect = OSError('disk full')
        h_ok = FakeHandler(router.EXECUTE_PATH, {'text': '@%2 ping', 'op_id': 'op-hist-err01'})
        with self.assertLogs(router.LOG, level='WARNING'):
            router.post_execute(
                h_ok, self._sessions, self.send_fn, self.ask_action_fn,
                write_auth_mod=self.wa, history_mod=failing_history,
            )
        self.assertEqual(h_ok.status, 200)
        self.assertIsNotNone(self.wa.get_receipt('op-hist-err01'))

    def test_post_execute_bad_target_and_ambiguous_refuse_and_record_history(self):
        h_bad = FakeHandler(router.EXECUTE_PATH, {'text': '@ghost yes'})
        router.post_execute(
            h_bad, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history,
        )
        self.assertEqual(h_bad.status, 404)
        self.assertEqual(h_bad.body['kind'], 'bad_target')
        self.send_fn.assert_not_called()

        self.entries.append(make_entry('%4', name='B790 auth-ui', state='Approval', thread='t4',
                                       ask={'id': 'ask444444444', 'kind': 'approval', 'since': 150}))
        h_amb = FakeHandler(router.EXECUTE_PATH, {'text': 'yes'})
        router.post_execute(
            h_amb, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history,
        )
        self.assertEqual(h_amb.status, 409)
        self.assertEqual(h_amb.body['kind'], 'ambiguous')
        self.assertEqual(len(h_amb.body['candidates']), 2)
        self.send_fn.assert_not_called()

        entries = command_history.search()['entries']
        self.assertEqual(len(entries), 2)
        self.assertTrue(all(e['result']['status'] == 'refused' for e in entries))

    def test_post_dispatcher_routes_both_endpoints_and_404s_unknown(self):
        h_route = FakeHandler(router.ROUTE_PATH, {'text': '> home'})
        router.post(h_route, self._sessions, issue_token_fn=self.wa.issue_token)
        self.assertEqual(h_route.status, 200)
        self.assertEqual(h_route.body['kind'], 'navigate')

        h_exec = FakeHandler(router.EXECUTE_PATH, {'text': '@%2 hello'})
        router.post(
            h_exec, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history,
        )
        self.assertEqual(h_exec.status, 200)
        self.send_fn.assert_called_once_with(
            self.entries[1],
            'hello',
            {'pane': None, 'thread': None, 'hold_epoch': None, 'ask_id': None, 'approval_id': None},
        )

        # post() also forwards approval_fn for approval prompts.
        h_appr = FakeHandler(router.EXECUTE_PATH, {'text': '@%1 approve'})
        router.post(
            h_appr, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history, approval_fn=self.approval_fn,
        )
        self.assertEqual(h_appr.status, 200)
        self.approval_fn.assert_called_once_with(
            self.entries[0],
            'approve',
            {'pane': None, 'thread': None, 'hold_epoch': None, 'ask_id': None, 'approval_id': 'appr-1'},
        )

        h_other = FakeHandler('/mobile/api/command/unknown', {'text': 'hi'})
        router.post(h_other, self._sessions)
        self.assertEqual(h_other.status, 404)

    def test_bound_bad_target_returns_409_stale_instead_of_404(self):
        # Bound via expected.pane when tab has gone away.
        h_pane = FakeHandler(router.EXECUTE_PATH, {
            'text': '@%99 run tests',
            'expected': {'pane': '%99'},
        })
        router.post_execute(
            h_pane, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history,
        )
        self.assertEqual(h_pane.status, 409)
        self.assertEqual(h_pane.body['ok'], False)
        self.assertTrue(h_pane.body['stale'])
        self.assertEqual(h_pane.body['kind'], 'bad_target')
        self.assertIn('%99', h_pane.body['error'])
        self.send_fn.assert_not_called()

        # Bound via confirm_token when waiting pane disappeared before execute.
        h_tok = FakeHandler(router.EXECUTE_PATH, {
            'text': 'yes',
            'confirm_token': 'tok-already-issued',
        })
        router.post_execute(
            h_tok, lambda: [self.entries[1]], self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history,
        )
        self.assertEqual(h_tok.status, 409)
        self.assertEqual(h_tok.body['ok'], False)
        self.assertTrue(h_tok.body['stale'])
        self.assertEqual(h_tok.body['kind'], 'bad_target')
        self.send_fn.assert_not_called()

    def test_start_preview_fails_closed_501_when_start_fn_is_none(self):
        h_route = FakeHandler(router.ROUTE_PATH, {'text': 'start B777', 'project': 'tether'})
        router.post_route(h_route, self._sessions, self.wa.issue_token)
        token = h_route.body['confirm_token']

        for payload in (
            {'text': 'start B777', 'project': 'tether', 'confirm_token': token},
            {'text': 'new task: ship fix', 'project': 'tether'},
        ):
            with self.subTest(payload=payload):
                h = FakeHandler(router.EXECUTE_PATH, payload)
                router.post_execute(
                    h, self._sessions, self.send_fn, self.ask_action_fn,
                    write_auth_mod=self.wa, history_mod=command_history, start_fn=None,
                )
                self.assertEqual(h.status, 501)
                self.assertFalse(h.body['ok'])
                self.assertEqual(h.body['kind'], 'start_preview')
                self.assertEqual(h.body['error'], 'Starting tabs from the command bar is not enabled yet.')
                self.assertNotIn('confirmed', h.body)
                self.send_fn.assert_not_called()

        saved = command_history.search()['entries']
        self.assertEqual(len(saved), 2)
        self.assertTrue(all(e['result']['status'] == 'refused' for e in saved))

    def test_approval_prompt_parity_refuses_without_approval_fn_and_refuses_show_whole(self):
        # 1. approval_fn is None -> NEVER falls back to send_fn.
        for payload in (
            {'text': '@%1 approve'},
            {'text': '@%1 yes'},
            {'text': 'approve'},
        ):
            with self.subTest(case='no_approval_fn', payload=payload):
                h = FakeHandler(router.EXECUTE_PATH, payload)
                router.post_execute(
                    h, self._sessions, self.send_fn, self.ask_action_fn,
                    write_auth_mod=self.wa, history_mod=command_history, approval_fn=None,
                )
                self.assertEqual(h.status, 409)
                self.assertFalse(h.body['ok'])
                self.assertEqual(
                    h.body['error'],
                    'Open the Answer card to review and respond to this permission prompt.',
                )
                self.send_fn.assert_not_called()

        # 2. Antigravity showWhole=True -> refused EVEN WHEN approval_fn is provided.
        self.entries[0]['approval'] = {
            'id': 'appr-agy-1',
            'text': 'Run shell command: rm -rf ./build',
            'showWhole': True,
        }
        for payload in ({'text': '@%1 approve'}, {'text': 'approve'}):
            with self.subTest(case='showWhole', payload=payload):
                h = FakeHandler(router.EXECUTE_PATH, payload)
                router.post_execute(
                    h, self._sessions, self.send_fn, self.ask_action_fn,
                    write_auth_mod=self.wa, history_mod=command_history, approval_fn=self.approval_fn,
                )
                self.assertEqual(h.status, 409)
                self.assertFalse(h.body['ok'])
                self.assertEqual(
                    h.body['error'],
                    'Open the Answer card to review and respond to this permission prompt.',
                )
                self.send_fn.assert_not_called()
                self.approval_fn.assert_not_called()

        saved = command_history.search()['entries']
        self.assertEqual(len(saved), 5)
        self.assertTrue(all(e['result']['status'] == 'refused' for e in saved))

        # 3. Non-showWhole approval prompt with approval_fn calls approval_fn bound to approval_id.
        self.entries[0]['approval'] = {'id': 'appr-codex-9', 'text': 'Bash · pytest', 'showWhole': False}
        h_ok = FakeHandler(router.EXECUTE_PATH, {'text': '@%1 approve'})
        router.post_execute(
            h_ok, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history, approval_fn=self.approval_fn,
        )
        self.assertEqual(h_ok.status, 200)
        self.send_fn.assert_not_called()
        self.approval_fn.assert_called_once_with(
            self.entries[0],
            'approve',
            {'pane': None, 'thread': None, 'hold_epoch': None, 'ask_id': None, 'approval_id': 'appr-codex-9'},
        )

    def test_send_fn_two_arg_and_three_arg_compatibility(self):
        calls_2 = []

        def send_two(entry, body):
            calls_2.append((entry['id'], body))
            return {'status': 'sent'}

        h2 = FakeHandler(router.EXECUTE_PATH, {
            'text': '@%3 check logs',
            'expected': {'pane': '%3', 'hold_epoch': 'boot1:3'},
        })
        router.post_execute(
            h2, self._sessions, send_two, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history,
        )
        self.assertEqual(h2.status, 200)
        self.assertEqual(calls_2, [('%3', 'check logs')])

        calls_3 = []

        def send_three(entry, body, expected):
            calls_3.append((entry['id'], body, expected))
            return {'status': 'sent'}

        h3 = FakeHandler(router.EXECUTE_PATH, {
            'text': '@%3 check logs',
            'expected': {'pane': '%3', 'hold_epoch': 'boot1:3'},
        })
        router.post_execute(
            h3, self._sessions, send_three, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history,
        )
        self.assertEqual(h3.status, 200)
        self.assertEqual(len(calls_3), 1)
        self.assertEqual(calls_3[0][0], '%3')
        self.assertEqual(calls_3[0][1], 'check logs')
        self.assertEqual(calls_3[0][2]['hold_epoch'], 'boot1:3')
        self.assertEqual(calls_3[0][2]['pane'], '%3')

    def test_delivery_unknown_returns_503_with_evidence_and_records_receipt(self):
        class DeliveryUnknown(RuntimeError):
            def __init__(self, evidence):
                super().__init__('Delivery unknown. Check the Antigravity terminal before sending again.')
                self.evidence = evidence

        evidence = {'stage': 'enter', 'queue': 'unchanged'}
        unknown_send = Mock(side_effect=DeliveryUnknown(evidence))

        # 1. Against real command_history, returns 503 with evidence and persists failure + receipt.
        payload = {'text': '@%2 run build', 'op_id': 'op-agy-unk-001'}
        h1 = FakeHandler(router.EXECUTE_PATH, payload)
        router.post_execute(
            h1, self._sessions, unknown_send, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history,
        )
        self.assertEqual(h1.status, 503)
        self.assertFalse(h1.body['ok'])
        self.assertEqual(h1.body['delivery'], 'unknown')
        self.assertEqual(h1.body['evidence'], evidence)
        self.assertEqual(h1.body['kind'], 'send')
        self.assertIn('Delivery unknown', h1.body['error'])
        self.assertEqual(unknown_send.call_count, 1)

        saved = command_history.search(failed=True)['entries']
        self.assertEqual(len(saved), 1)
        self.assertIn('Delivery unknown', saved[0]['result']['reason'])

        # 2. Retry with same op_id replays the 503 delivery='unknown' receipt and NEVER double-sends.
        h2 = FakeHandler(router.EXECUTE_PATH, payload)
        router.post_execute(
            h2, self._sessions, unknown_send, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history,
        )
        self.assertEqual(h2.status, 503)
        self.assertFalse(h2.body['ok'])
        self.assertEqual(h2.body['delivery'], 'unknown')
        self.assertEqual(h2.body['evidence'], evidence)
        self.assertTrue(h2.body['replayed'])
        self.assertTrue(h2.body['idempotent_replay'])
        self.assertEqual(unknown_send.call_count, 1)

        # 3. Also catches exceptions with delivery='unknown' attribute, and records status='unknown' when supported.
        class CustomUnknown(Exception):
            delivery = 'unknown'
            evidence = {'probe': 'timeout'}

        mock_hist = Mock()
        mock_hist.append.side_effect = lambda e: e
        h3 = FakeHandler(router.EXECUTE_PATH, {'text': '@%2 retry probe', 'op_id': 'op-agy-unk-002'})
        router.post_execute(
            h3, self._sessions, Mock(side_effect=CustomUnknown('Timed out confirming enter')), self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=mock_hist,
        )
        self.assertEqual(h3.status, 503)
        self.assertEqual(h3.body['delivery'], 'unknown')
        self.assertEqual(h3.body['evidence'], {'probe': 'timeout'})
        recorded = mock_hist.append.call_args[0][0]
        self.assertEqual(recorded['result']['status'], 'unknown')
        self.assertIn('Delivery unknown', recorded['result']['reason'])

    def test_record_history_redacts_secrets_across_text_answer_route_and_reason(self):
        api_key = 'sk-ant-secretvalue1234567890abcdef'
        bearer = 'Authorization: Bearer SuperSecretTokenValue1234567890'
        gh_pat = 'ghp_1234567890abcdefghijklmnop'

        # 1. Secret in command text is redacted before saving to command_history.
        h_text = FakeHandler(router.EXECUTE_PATH, {
            'text': f'@%2 export ANTHROPIC_API_KEY={api_key}',
            'op_id': 'op-secret-0001',
        })
        router.post_execute(
            h_text, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history,
        )
        self.assertEqual(h_text.status, 200)

        # 2. Secret in status answer (from needs.text) and target name is redacted.
        secret_entries = [
            make_entry(
                '%9',
                name=f'worker {gh_pat}',
                state='Input needed',
                needs={'kind': 'question', 'text': f'Use {bearer}'},
            ),
        ]
        h_status = FakeHandler(router.EXECUTE_PATH, {'text': '? blocked', 'op_id': 'op-secret-0002'})
        router.post_execute(
            h_status, lambda: secret_entries, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history,
        )
        self.assertEqual(h_status.status, 200)

        # 3. Secret in route.task (new task) and result.reason (exception message) is redacted.
        h_start = FakeHandler(router.EXECUTE_PATH, {
            'text': f'new task: rotate {api_key}',
            'op_id': 'op-secret-0003',
        })
        router.post_execute(
            h_start, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history, start_fn=None,
        )
        self.assertEqual(h_start.status, 501)

        h_err = FakeHandler(router.EXECUTE_PATH, {'text': '@%2 deploy', 'op_id': 'op-secret-0004'})
        router.post_execute(
            h_err, self._sessions, Mock(side_effect=RuntimeError(f'failed with {bearer}')), self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history,
        )
        self.assertEqual(h_err.status, 503)

        # Also test route.target redaction directly via _record_history.
        router._record_history(
            command_history,
            text='@worker hi',
            decision={'kind': 'send', 'target': {'pane': '%9', 'name': f'tab {gh_pat}', 'thread': 't9'}},
            status='sent',
            op_id='op-secret-0005',
            reusable_id=True,
        )

        saved = {e['id']: e for e in command_history.search()['entries']}
        self.assertEqual(saved['op-secret-0001']['text'], '[redacted]')
        self.assertEqual(saved['op-secret-0002']['answer'], '[redacted]')
        self.assertEqual(saved['op-secret-0005']['route']['target'], '[redacted]')

        start_entry = next(e for e in saved.values() if e.get('route', {}).get('kind') == 'start_preview')
        self.assertEqual(start_entry['text'], '[redacted]')
        self.assertEqual(start_entry['route']['task'], '[redacted]')

        err_entry = next(e for e in saved.values() if e.get('result', {}).get('reason') == '[redacted]')
        self.assertEqual(err_entry['result']['reason'], '[redacted]')

        # Confirm zero raw secret material touched any JSONL history file on disk.
        history_files = list((self.root / 'command').glob('history-*.jsonl'))
        self.assertTrue(history_files)
        raw_disk = ''.join(p.read_text(encoding='utf-8') for p in history_files)
        for secret in (api_key, bearer, gh_pat):
            self.assertNotIn(secret, raw_disk)

    def test_confirm_binding_handles_claude_string_hold_epoch_and_excludes_bool(self):
        decision = {'kind': 'send', 'body': 'yes', 'target': {'pane': '%3', 'thread': 't3', 'ask_id': 'a3'}}
        b_str = router._confirm_binding(decision, {'hold_epoch': 'boot1:3'})
        self.assertEqual(b_str['hold_epoch'], 'boot1:3')

        b_camel = router._confirm_binding(decision, {'holdEpoch': 'boot2:9'})
        self.assertEqual(b_camel['hold_epoch'], 'boot2:9')

        b_zero = router._confirm_binding(decision, {'hold_epoch': 0})
        self.assertEqual(b_zero['hold_epoch'], 0)

        for bad in (True, False, '', None, 1.5):
            with self.subTest(bad=bad):
                b_bad = router._confirm_binding(decision, {'hold_epoch': bad})
                self.assertNotIn('hold_epoch', b_bad)

    def test_focused_non_waiting_short_reply_requires_confirm_then_executes(self):
        # %2 is Working (not waiting on ask/approval): 'ok' with focused_pane='%2' must require confirm_token.
        h_no_tok = FakeHandler(router.EXECUTE_PATH, {'text': 'ok', 'focused_pane': '%2'})
        router.post_execute(
            h_no_tok, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history,
        )
        self.assertEqual(h_no_tok.status, 409)
        self.assertTrue(h_no_tok.body['needs_confirm'])
        self.send_fn.assert_not_called()

        h_route = FakeHandler(router.ROUTE_PATH, {'text': 'ok', 'focused_pane': '%2'})
        router.post_route(h_route, self._sessions, self.wa.issue_token)
        self.assertEqual(h_route.status, 200)
        self.assertTrue(h_route.body['needs_confirm'])
        token = h_route.body['confirm_token']

        h_ok = FakeHandler(router.EXECUTE_PATH, {
            'text': 'ok',
            'focused_pane': '%2',
            'confirm_token': token,
        })
        router.post_execute(
            h_ok, self._sessions, self.send_fn, self.ask_action_fn,
            write_auth_mod=self.wa, history_mod=command_history,
        )
        self.assertEqual(h_ok.status, 200)
        self.assertEqual(self.send_fn.call_count, 1)


class RealWriteAuthIntegrationTests(unittest.TestCase):
    """End-to-end integration checks against the real write_auth and command_history modules."""

    def setUp(self):
        try:
            import write_auth
        except ImportError:
            self.skipTest('write_auth module not present yet')
        self.write_auth = write_auth
        self.write_auth.reset_state()
        self.addCleanup(self.write_auth.reset_state)
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'CONFIG', self.root / 'config'))
        self.enterContext(patch.object(paths, 'CACHE', self.root / 'cache'))
        self.enterContext(patch.object(file_lock, '_SKIP', set()))
        self.enterContext(patch.object(file_lock, '_WARNED', set()))
        self.entries = [
            make_entry(
                '%1',
                name='B123 auth',
                state='Approval',
                thread='thread-real-1',
                hold_epoch=7,
                approval={'id': 'appr-real-1', 'text': 'Bash · pytest'},
                ask={'id': 'ask111111111', 'kind': 'approval', 'since': 100},
            ),
            make_entry('%2', name='asleep-tab', sleeping=True, thread='thread-sleep-1'),
            make_entry(
                '%3',
                name='B456 claude',
                state='Idle',
                thread='thread-claude-1',
                holdEpoch='boot1:3',
                ask={'id': 'ask333333333', 'kind': 'reply', 'since': 200},
            ),
        ]
        self.send_fn = Mock(return_value={'status': 'sent'})
        self.approval_fn = Mock(return_value={'status': 'sent'})
        self.ask_action_fn = Mock(return_value={'ask': None, 'waiting': 0})
        self.start_fn = Mock(return_value={'pane': '%8'})

    def _sessions(self):
        return list(self.entries)

    def test_real_write_auth_guessed_reply_confirm_replay_and_start_preview(self):
        # 1. Guessed reply route -> real HMAC token -> execute via approval_fn -> replay.
        h_route = FakeHandler(router.ROUTE_PATH, {'text': 'approve'})
        router.post_route(h_route, self._sessions)
        self.assertEqual(h_route.status, 200)
        token = h_route.body['confirm_token']
        self.assertTrue(token.startswith('v1.'))

        h_exec = FakeHandler(router.EXECUTE_PATH, {
            'text': 'approve',
            'op_id': 'op-real-hmac-01',
            'confirm_token': token,
        })
        router.post_execute(
            h_exec, self._sessions, self.send_fn, self.ask_action_fn, approval_fn=self.approval_fn,
        )
        self.assertEqual(h_exec.status, 200)
        self.assertTrue(h_exec.body['ok'])
        self.assertEqual(h_exec.body['status'], 'sent')
        self.send_fn.assert_not_called()
        self.approval_fn.assert_called_once_with(
            self.entries[0],
            'approve',
            {
                'pane': '%1',
                'thread': 'thread-real-1',
                'hold_epoch': 7,
                'ask_id': 'ask111111111',
                'approval_id': 'appr-real-1',
            },
        )

        # Receipt is persisted to disk and survives reset_state() + load_receipts().
        self.assertTrue(self.write_auth.receipts_path().exists())

        # Replay with same op_id unwraps write_auth receipt cleanly and does not re-send.
        h_replay = FakeHandler(router.EXECUTE_PATH, {
            'text': 'approve',
            'op_id': 'op-real-hmac-01',
            'confirm_token': token,
        })
        router.post_execute(
            h_replay, self._sessions, self.send_fn, self.ask_action_fn, approval_fn=self.approval_fn,
        )
        self.assertEqual(h_replay.status, 200)
        self.assertTrue(h_replay.body['ok'])
        self.assertTrue(h_replay.body['replayed'])
        self.assertTrue(h_replay.body['idempotent_replay'])
        self.assertEqual(h_replay.body['kind'], 'send')
        self.assertEqual(h_replay.body['status'], 'sent')
        self.assertEqual(self.approval_fn.call_count, 1)

        # Reusing the same token with a NEW op_id is rejected with 409 (replayed).
        h_reuse = FakeHandler(router.EXECUTE_PATH, {
            'text': 'approve',
            'op_id': 'op-real-hmac-02',
            'confirm_token': token,
        })
        router.post_execute(
            h_reuse, self._sessions, self.send_fn, self.ask_action_fn, approval_fn=self.approval_fn,
        )
        self.assertEqual(h_reuse.status, 409)
        self.assertEqual(self.approval_fn.call_count, 1)

        # 2. start_preview confirm works with real write_auth BINDING_FIELDS.
        h_start_route = FakeHandler(router.ROUTE_PATH, {'text': 'start B555', 'project': 'tether'})
        router.post_route(h_start_route, self._sessions)
        self.assertEqual(h_start_route.status, 200)
        h_start_exec = FakeHandler(router.EXECUTE_PATH, {
            'text': 'start B555',
            'project': 'tether',
            'op_id': 'op-real-start-1',
            'confirm_token': h_start_route.body['confirm_token'],
        })
        router.post_execute(
            h_start_exec, self._sessions, self.send_fn, self.ask_action_fn, start_fn=self.start_fn,
        )
        self.assertEqual(h_start_exec.status, 200)
        self.start_fn.assert_called_once_with('tether', 'B555', 'op-real-start-1')
        self.assertEqual(h_start_exec.body['started'], {'pane': '%8'})
        self.assertEqual(h_start_exec.body['result'], {'pane': '%8'})

    def test_real_write_auth_rejects_sleeping_target_and_stale_thread_with_409(self):
        # Targeting a sleeping tab via @%2, queue action, or focused reply is rejected with 409.
        for payload in (
            {'text': '@%2 wake up'},
            {'text': 'handled', 'focused_pane': '%2'},
            {'text': 'yes', 'focused_pane': '%2'},
        ):
            with self.subTest(payload=payload):
                h_sleep = FakeHandler(router.EXECUTE_PATH, payload)
                router.post_execute(h_sleep, self._sessions, self.send_fn, self.ask_action_fn)
                self.assertEqual(h_sleep.status, 409)
                self.assertTrue(h_sleep.body['stale'])
                self.assertEqual(h_sleep.body['error'], 'Tab is asleep. Wake it first before sending.')
                self.send_fn.assert_not_called()
                self.ask_action_fn.assert_not_called()

        # Stale thread on live tab %1 returns 409.
        h_stale = FakeHandler(router.EXECUTE_PATH, {
            'text': '@%1 run tests',
            'expected': {'thread': 'wrong-thread'},
        })
        router.post_execute(h_stale, self._sessions, self.send_fn, self.ask_action_fn)
        self.assertEqual(h_stale.status, 409)
        self.assertTrue(h_stale.body['stale'])
        self.send_fn.assert_not_called()

    def test_claude_string_hold_epoch_drift_rejected_on_confirm_and_direct_send(self):
        claude_only = [self.entries[2]]
        # 1. Confirm token binds Claude string holdEpoch='boot1:3' and rejects drift to 'boot1:4'.
        h_route = FakeHandler(router.ROUTE_PATH, {'text': 'yes'})
        router.post_route(h_route, lambda: list(claude_only))
        self.assertEqual(h_route.status, 200)
        self.assertEqual(h_route.body['confirm_binding']['hold_epoch'], 'boot1:3')
        token = h_route.body['confirm_token']

        claude_only[0]['holdEpoch'] = 'boot1:4'
        h_drift = FakeHandler(router.EXECUTE_PATH, {
            'text': 'yes',
            'op_id': 'op-claude-drift1',
            'confirm_token': token,
        })
        router.post_execute(h_drift, lambda: list(claude_only), self.send_fn, self.ask_action_fn)
        self.assertEqual(h_drift.status, 409)
        self.assertTrue(h_drift.body['needs_confirm'])
        self.send_fn.assert_not_called()

        # 2. Direct send with expected hold_epoch='boot1:3' also rejects drift to 'boot1:4' with 409 stale.
        h_direct = FakeHandler(router.EXECUTE_PATH, {
            'text': '@%3 continue',
            'expected': {'pane': '%3', 'hold_epoch': 'boot1:3'},
        })
        router.post_execute(h_direct, lambda: list(claude_only), self.send_fn, self.ask_action_fn)
        self.assertEqual(h_direct.status, 409)
        self.assertTrue(h_direct.body['stale'])
        self.send_fn.assert_not_called()

    def test_concurrent_op_id_deduplication_and_in_progress_and_abort_recovery(self):
        # 1. Two concurrent callers with the same op_id execute send_fn strictly once; waiter gets replay.
        entered = threading.Event()
        release = threading.Event()
        call_count = 0

        def slow_send(entry, body, expected):
            nonlocal call_count
            call_count += 1
            entered.set()
            release.wait(timeout=5)
            return {'status': 'sent', 'body': body}

        h1 = FakeHandler(router.EXECUTE_PATH, {'text': '@%3 run once', 'op_id': 'op-conc-dedup1'})
        h2 = FakeHandler(router.EXECUTE_PATH, {'text': '@%3 run once', 'op_id': 'op-conc-dedup1'})
        t1 = threading.Thread(
            target=router.post_execute,
            args=(h1, self._sessions, slow_send, self.ask_action_fn),
        )
        t2 = threading.Thread(
            target=router.post_execute,
            args=(h2, self._sessions, slow_send, self.ask_action_fn),
        )
        t1.start()
        self.assertTrue(entered.wait(timeout=2))
        t2.start()
        # Let t2 enter begin_op and wait on the in-flight event.
        threading.Event().wait(0.05)
        release.set()
        t1.join(timeout=5)
        t2.join(timeout=5)

        self.assertEqual(call_count, 1)
        self.assertEqual(h1.status, 200)
        self.assertEqual(h2.status, 200)
        self.assertFalse(h1.body.get('idempotent_replay', False))
        self.assertTrue(h2.body['idempotent_replay'])
        self.assertTrue(h2.body['replayed'])
        self.assertEqual(h2.body['op_id'], 'op-conc-dedup1')

        # 2. When begin_op times out and returns ('in_progress', None), post_execute responds 409 in_progress.
        in_progress_wa = Mock()
        in_progress_wa.StaleTarget = self.write_auth.StaleTarget
        in_progress_wa.ConfirmError = self.write_auth.ConfirmError
        in_progress_wa.begin_op.return_value = ('in_progress', None)
        h_prog = FakeHandler(router.EXECUTE_PATH, {'text': '@%3 still going', 'op_id': 'op-in-prog-001'})
        router.post_execute(
            h_prog, self._sessions, self.send_fn, self.ask_action_fn, write_auth_mod=in_progress_wa,
        )
        self.assertEqual(h_prog.status, 409)
        self.assertEqual(h_prog.body, {
            'ok': False,
            'error': 'This command is still running. Check the tab before retrying.',
            'in_progress': True,
        })
        self.send_fn.assert_not_called()

        # 3. Failed execution aborts in-flight op_id so retry with same op_id succeeds.
        h_fail = FakeHandler(router.EXECUTE_PATH, {'text': '@%3 flaky', 'op_id': 'op-abort-rec01'})
        router.post_execute(
            h_fail, self._sessions, Mock(side_effect=OSError('transient tmux glitch')), self.ask_action_fn,
        )
        self.assertEqual(h_fail.status, 503)

        h_retry = FakeHandler(router.EXECUTE_PATH, {'text': '@%3 flaky', 'op_id': 'op-abort-rec01'})
        router.post_execute(h_retry, self._sessions, self.send_fn, self.ask_action_fn)
        self.assertEqual(h_retry.status, 200)
        self.assertEqual(self.send_fn.call_count, 1)

        # 4. Receipt persistence OSError never fails an already-succeeded write (still returns 200).
        with patch.object(self.write_auth, 'finish_op', side_effect=OSError('read-only fs')):
            h_disk = FakeHandler(router.EXECUTE_PATH, {'text': '@%3 ok write', 'op_id': 'op-persist-err1'})
            with self.assertLogs(router.LOG, level='WARNING'):
                router.post_execute(h_disk, self._sessions, self.send_fn, self.ask_action_fn)
        self.assertEqual(h_disk.status, 200)
        self.assertTrue(h_disk.body['ok'])
        self.assertEqual(self.send_fn.call_count, 2)


if __name__ == '__main__':
    unittest.main()

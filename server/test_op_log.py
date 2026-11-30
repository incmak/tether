"""Replay writes against temporary reminder, backlog, and operation stores."""
import unittest_isolated  # noqa: F401
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
import os
from pathlib import Path
import stat
import tempfile
from threading import Barrier
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

import backlog
import op_log
import paths
import projects_api
import reminders


class Handler:
    def __init__(self, path, body, op):
        self.path = '/mobile/api/' + path
        payload = json.dumps(body).encode()
        self.rfile = BytesIO(payload)
        self.headers = {'Content-Length': str(len(payload))}
        if op is not None:
            self.headers['X-Tether-Op'] = op

    def respond(self, status, body):
        self.result = status, body


class OutboxTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'TETHER', self.root / 'tether'))
        self.enterContext(patch.object(paths, 'CACHE', self.root / 'cache'))
        self.enterContext(patch.dict('os.environ', {'TETHER_REMINDERS': str(self.root / 'reminders')}))
        self.now = time.time()
        self.body = {'text': 'Check the build', 'due': self.now + 3600}

    def post(self, path, body, op=None):
        handler = Handler(path, body, op)
        if path.startswith('reminders/'):
            reminders.serve(handler, body)
        else:
            projects_api.post(handler)
        return handler.result

    def test_reminder_add_replays_the_same_result(self):
        op = str(uuid4())
        first = self.post('reminders/add', self.body, op)
        self.assertEqual(first[0], 200)
        self.assertEqual(self.post('reminders/add', self.body, op.upper()), first)
        self.assertEqual(reminders.listing()['reminders'], [first[1]['reminder']])

    def reminder_exit(self, action, body):
        op, replace = str(uuid4()), os.replace

        def exit_after_replace(source, dest):
            replace(source, dest)
            if dest == reminders._path():
                raise SystemExit

        with patch.object(os, 'replace', side_effect=exit_after_replace), self.assertRaises(SystemExit):
            self.post('reminders/' + action, body, op)
        op_log._unrecorded.clear()
        return op

    def test_reminder_add_replays_after_exit_at_atomic_replace(self):
        op = self.reminder_exit('add', self.body)
        item, = reminders.listing()['reminders']
        reminders.add('CLI reminder', self.now + 7200)
        reminders.tick({}, now=self.now + 8000)
        self.assertEqual(self.post('reminders/add', self.body, op), (200, {'reminder': item}))
        self.assertEqual(len(reminders.listing()['reminders']), 2)

    def test_reminder_snooze_replays_after_exit_at_atomic_replace(self):
        item = reminders.add(self.body['text'], self.body['due'])
        body = {'id': item['id'], 'occ': item['occ'], 'for': 600}
        op = self.reminder_exit('snooze', body)
        snoozed, = reminders.listing()['reminders']
        self.assertEqual(self.post('reminders/snooze', body, op), (200, {'reminder': snoozed}))
        final, = reminders.listing()['reminders']
        self.assertEqual((final['id'], final['snoozes']), (item['id'], 1))

    def test_two_threads_apply_one_mutation(self):
        op, start = str(uuid4()), Barrier(2)

        def send():
            start.wait(timeout=5)
            return self.post('reminders/add', self.body, op)

        with ThreadPoolExecutor(2) as pool:
            a, b = pool.submit(send), pool.submit(send)
            self.assertEqual(a.result(), b.result())
        self.assertEqual(len(reminders.listing()['reminders']), 1)

    def test_no_header_preserves_independent_writes(self):
        first = self.post('reminders/add', self.body)
        second = self.post('reminders/add', self.body)
        self.assertEqual((first[0], second[0]), (200, 200))
        self.assertNotEqual(first[1]['reminder']['id'], second[1]['reminder']['id'])
        self.assertFalse(paths.CACHE.exists())

    def test_bad_header_returns_400_before_writing(self):
        for path in ('reminders/add', 'projects/backlog-add'):
            for value in ('', 'not-a-uuid', str(uuid4()) + 'x'):
                with self.subTest(path=path, value=value):
                    self.assertEqual(self.post(path, self.body, value)[0], 400)
        self.assertFalse(reminders.listing()['reminders'])
        self.assertEqual(backlog.read()['text'], '')

    def test_past_due_replay_is_saved_late_and_sent_on_next_tick(self):
        for elapsed in (1, 3600):
            with self.subTest(elapsed=elapsed):
                op = str(uuid4())
                body = {**self.body, 'created': self.now - elapsed - 60, 'due': self.now - elapsed}
                status, result = self.post('reminders/add', body, op)
                self.assertEqual(status, 200)
                item = result['reminder']
                self.assertEqual((item['state'], item['late'], item['due']), ('due', True, body['due']))
                self.assertEqual(reminders.tick({'push': lambda reminder: reminder['late']}), [(item['id'], 'push')])
                self.assertEqual(self.post('reminders/add', body, op), (status, result))

    def test_past_due_exception_requires_a_recent_and_consistent_creation_time(self):
        for created, op in ((None, str(uuid4())), (self.now - 120, None),
                            (self.now - op_log.KEEP - 1, str(uuid4())), (self.now - 1, str(uuid4()))):
            with self.subTest(created=created, op=op):
                result = self.post('reminders/add', {**self.body, 'created': created, 'due': self.now - 90}, op)
                self.assertEqual(result, (400, {'error': 'Pick a time in the future.', 'code': 'time-passed'}))

    def test_backlog_add_replays_result_and_keeps_one_item(self):
        op = str(uuid4())
        body = {'text': 'Check cache', 'details': ['One send']}
        first = self.post('projects/backlog-add', body, op)
        self.assertEqual(first, (200, {'line': '- [ ] Check cache #B1', 'ref': 'B1'}))
        self.assertEqual(self.post('projects/backlog-add', body, op), first)
        self.assertEqual(backlog.read()['text'], '- [ ] Check cache #B1\n  - One send\n')

    def test_backlog_add_replays_after_exit_before_receipt_save(self):
        op, save = str(uuid4()), op_log._save
        body = {'text': 'Check after exit', 'details': ['One send']}

        def exit_before_receipt(path, data):
            if 'status' in data[op]:
                raise SystemExit
            save(path, data)

        with patch.object(op_log, '_save', side_effect=exit_before_receipt), self.assertRaises(SystemExit):
            self.post('projects/backlog-add', body, op)
        op_log._unrecorded.clear()
        expected = 200, {'line': '- [ ] Check after exit #B1', 'ref': 'B1'}
        self.assertEqual(self.post('projects/backlog-add', body, op), expected)
        self.assertEqual(backlog.read()['text'], '- [ ] Check after exit #B1\n  - One send\n')
        receipt = json.loads((paths.CACHE / 'outbox.json').read_text())[op]
        self.assertEqual((receipt['status'], receipt['body']), expected)

    def test_backlog_add_replays_after_exit_before_backlog_write(self):
        op, write = str(uuid4()), backlog._write
        body = {'text': 'Follow up on #B1'}
        backlog.add('Existing item')

        def exit_before_write(path, text):
            if path == backlog._path():
                raise SystemExit
            write(path, text)

        with patch.object(backlog, '_write', side_effect=exit_before_write), self.assertRaises(SystemExit):
            self.post('projects/backlog-add', body, op)
        op_log._unrecorded.clear()
        intent = json.loads((paths.CACHE / 'outbox.json').read_text())[op]
        self.assertEqual(intent['body']['ref'], 'B2')
        self.assertFalse(backlog.has_id('B2'))
        expected = 200, {'line': '- [ ] Follow up on #B1 #B3', 'ref': 'B3'}
        self.assertEqual(self.post('projects/backlog-add', body, op), expected)
        self.assertEqual(self.post('projects/backlog-add', body, op), expected)
        self.assertEqual(backlog.read()['text'], '- [ ] Existing item #B1\n- [ ] Follow up on #B1 #B3\n')

    def test_reused_id_must_match_the_route_and_body(self):
        op = str(uuid4())
        first = self.post('reminders/add', self.body, op)
        item = first[1]['reminder']
        for route, body in (
            ('reminders/delete', {'id': item['id']}),
            ('reminders/add', {**self.body, 'text': 'A different reminder'}),
            ('projects/backlog-add', {'text': 'A different backlog item'}),
        ):
            with self.subTest(route=route):
                self.assertEqual(self.post(route, body, op)[0], 409)
        self.assertEqual(self.post('reminders/add', dict(reversed(self.body.items())), op), first)
        self.assertEqual(reminders.listing()['reminders'], [item])
        self.assertEqual(backlog.read()['text'], '')

        op = str(uuid4())
        first = self.post('projects/backlog-add', {'text': 'Keep the first item'}, op)
        self.assertEqual(first[0], 200)
        self.assertEqual(self.post('projects/backlog-add', {'text': 'Another item'}, op)[0], 409)
        self.assertEqual(backlog.read()['text'], '- [ ] Keep the first item #B1\n')

    def test_legacy_receipt_can_still_dedupe(self):
        op = str(uuid4())
        first = self.post('reminders/add', self.body)
        paths.CACHE.mkdir()
        (paths.CACHE / 'outbox.json').write_text(json.dumps({
            op: {'at': self.now, 'status': first[0], 'body': first[1]},
        }))
        self.assertEqual(self.post('reminders/add', self.body, op), first)
        self.assertEqual(reminders.listing()['reminders'], [first[1]['reminder']])

    def test_post_write_log_failure_returns_success_and_keeps_receipt(self):
        op, save = str(uuid4()), op_log._save
        route, body = 'projects/backlog-add', {'text': 'The write already succeeded'}

        def fail_receipt(path, data):
            if 'status' in data[op]:
                raise OSError('disk full')
            save(path, data)

        with patch.object(op_log, '_save', side_effect=fail_receipt), self.assertLogs('op_log', 'WARNING'):
            first = self.post(route, body, op)
            self.assertEqual(first[0], 200)
            self.assertIn(op, op_log._unrecorded[paths.CACHE / 'outbox.json'])
            with patch.object(backlog, 'has_id', side_effect=AssertionError('In-memory receipt already confirms the write')):
                self.assertEqual(self.post(route, body, op), first)
        self.assertEqual(self.post(route, body, op), first)
        self.assertIn(op, json.loads((paths.CACHE / 'outbox.json').read_text()))
        self.assertEqual(backlog.read()['text'], '- [ ] The write already succeeded #B1\n')

    def test_backlog_requires_persisted_intent_before_writing(self):
        op = str(uuid4())
        with patch.object(op_log, '_save', side_effect=OSError('disk full')):
            self.assertEqual(self.post('projects/backlog-add', self.body, op)[0], 500)
        self.assertEqual(backlog.read()['text'], '')
        self.assertEqual(self.post('projects/backlog-add', self.body, op)[0], 200)
        self.assertEqual(backlog.read()['text'], '- [ ] Check the build #B2\n')

    def test_unreadable_log_is_treated_as_empty_and_replaced(self):
        paths.CACHE.mkdir()
        log = paths.CACHE / 'outbox.json'
        for content in (b'', b'[]', b'\xff'):
            with self.subTest(content=content):
                log.write_bytes(content)
                op = str(uuid4())
                with self.assertLogs('op_log', 'WARNING'):
                    first = self.post('projects/backlog-add', self.body, op)
                self.assertEqual(first[0], 200)
                self.assertEqual(self.post('projects/backlog-add', self.body, op), first)
                self.assertIn(op, json.loads(log.read_text()))
        self.assertEqual(backlog.read()['text'].count('Check the build'), 3)

    def test_log_read_error_does_not_block_backlog_add(self):
        log = paths.CACHE / 'outbox.json'
        read_text = Path.read_text

        def read(path, *args, **kwargs):
            if path == log:
                raise PermissionError('cannot read the old log')
            return read_text(path, *args, **kwargs)

        op, body = str(uuid4()), {'text': 'Save a backlog item'}
        with patch.object(Path, 'read_text', read), self.assertLogs('op_log', 'WARNING'):
            first = self.post('projects/backlog-add', body, op)
        self.assertEqual(first[0], 200)
        self.assertEqual(self.post('projects/backlog-add', body, op), first)
        self.assertEqual(backlog.read()['text'], '- [ ] Save a backlog item #B1\n')

    def test_invalid_record_does_not_hide_valid_receipt(self):
        op = str(uuid4())
        first = self.post('projects/backlog-add', self.body, op)
        log = paths.CACHE / 'outbox.json'
        data = json.loads(log.read_text())
        data[str(uuid4())] = {'body': {}}
        log.write_text(json.dumps(data))
        with self.assertLogs('op_log', 'WARNING'):
            self.assertEqual(self.post('projects/backlog-add', self.body, op), first)
        self.assertEqual(backlog.read()['text'], '- [ ] Check the build #B1\n')

    def test_log_syncs_file_before_replace_and_directory_after(self):
        events = []
        fsync, replace = os.fsync, os.replace

        def sync(fd):
            events.append('directory' if stat.S_ISDIR(os.fstat(fd).st_mode) else 'file')
            return fsync(fd)

        def swap(source, dest):
            events.append('replace')
            return replace(source, dest)

        paths.CACHE.mkdir()
        log = paths.CACHE / 'outbox.json'
        with patch.object(os, 'fsync', side_effect=sync), patch.object(os, 'replace', side_effect=swap):
            op_log._save(log, {'test': 1})
        self.assertEqual(events, ['file', 'replace', 'directory'])
        self.assertEqual(json.loads(log.read_text()), {'test': 1})

    def test_other_reminder_writes_are_idempotent(self):
        item = self.post('reminders/add', self.body)[1]['reminder']
        op = str(uuid4())
        body = {'id': item['id'], 'occ': item['occ'], 'for': 600}
        first = self.post('reminders/snooze', body, op)
        self.assertEqual(first[0], 200)
        self.assertEqual(self.post('reminders/snooze', body, op), first)
        self.assertEqual(reminders.listing()['reminders'][0]['snoozes'], 1)

    def test_a_transient_failure_can_be_retried(self):
        op = str(uuid4())
        with patch.object(reminders, 'add', side_effect=OSError('temporarily unavailable')):
            self.assertEqual(self.post('reminders/add', self.body, op)[0], 500)
        self.assertEqual(self.post('reminders/add', self.body, op)[0], 200)
        self.assertEqual(len(reminders.listing()['reminders']), 1)

    def test_expiration_and_cap(self):
        expire, oldest, newer, fresh = (str(uuid4()) for _ in range(4))
        paths.CACHE.mkdir()
        log = paths.CACHE / 'outbox.json'
        log.write_text(json.dumps({key: {'at': self.now - age, 'status': 200, 'body': {}}
                                   for key, age in [(expire, op_log.KEEP + 1), (oldest, 10), (newer, 5)]}))
        with patch.object(op_log, 'LIMIT', 2):
            self.assertEqual(self.post('projects/backlog-add', self.body, fresh)[0], 200)
        self.assertEqual(set(json.loads(log.read_text())), {newer, fresh})

    def test_reminder_receipts_ignore_invalid_entries_and_prune(self):
        expired, oldest, newer, fresh, invalid = (str(uuid4()) for _ in range(5))
        first = self.post('reminders/add', self.body, newer)
        file = reminders._path()
        data = json.loads(file.read_text())
        receipt = data['ops'][newer]
        data['ops'].update({expired: dict(receipt, at=self.now - op_log.KEEP - 1),
                            oldest: dict(receipt, at=self.now - 10), invalid: dict(receipt, status=None)})
        file.write_text(json.dumps(data))
        self.assertEqual(self.post('reminders/add', self.body, newer), first)
        with patch.object(op_log, 'LIMIT', 2):
            self.assertEqual(self.post('reminders/add', self.body, fresh)[0], 200)
        self.assertEqual(set(json.loads(file.read_text())['ops']), {newer, fresh})

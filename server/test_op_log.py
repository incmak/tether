"""Replay writes against temporary reminder, backlog, and operation stores."""
import unittest_isolated  # noqa: F401
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
from pathlib import Path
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
                self.assertEqual(result, (400, {'error': 'Pick a time in the future.'}))

    def test_backlog_add_replays_result_and_keeps_one_item(self):
        op = str(uuid4())
        body = {'text': 'Check cache', 'details': ['One send']}
        first = self.post('projects/backlog-add', body, op)
        self.assertEqual(first, (200, {'line': '- [ ] Check cache #B1', 'ref': 'B1'}))
        self.assertEqual(self.post('projects/backlog-add', body, op), first)
        self.assertEqual(backlog.read()['text'], '- [ ] Check cache #B1\n  - One send\n')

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
            self.assertEqual(self.post('reminders/add', self.body, fresh)[0], 200)
        self.assertEqual(set(json.loads(log.read_text())), {newer, fresh})

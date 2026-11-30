"""Replay writes against temporary reminder, backlog, and operation stores."""
import unittest_isolated  # noqa: F401
from concurrent.futures import ThreadPoolExecutor
import hashlib
from io import BytesIO
from itertools import product
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from threading import Barrier, Event
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

import backlog
import op_log
import paths
import projects
import projects_api
import reminders


UNKNOWN_OUTCOME = (409, {'error': 'Tether cannot confirm that this item was saved. Check the backlog, then discard this row.',
                         'code': 'unknown-outcome'})
RECEIPTS_FULL = (503, {'error': 'Tether holds too many recent offline changes. Try again later.',
                       'code': 'receipts-full'})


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
        for route in ('reminders/add', 'projects/backlog-add'):
            with self.subTest(route=route):
                op, start = str(uuid4()), Barrier(2)

                def send():
                    start.wait(timeout=5)
                    return self.post(route, self.body, op)

                with ThreadPoolExecutor(2) as pool:
                    a, b = pool.submit(send), pool.submit(send)
                    first = a.result(timeout=5)
                    self.assertEqual(first[0], 200)
                    self.assertEqual(b.result(timeout=5), first)
        self.assertEqual(len(reminders.listing()['reminders']), 1)
        self.assertEqual(backlog.read()['text'], '- [ ] Check the build #B1\n')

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

    def test_queued_backlog_titles_cannot_choose_an_item_id(self):
        old = backlog.add('Original item')
        route = 'projects/backlog-add'
        expected = [old]
        for number, title in enumerate(('Follow up on #B1', 'Follow up on #B999', '#B1'), start=2):
            with self.subTest(title=title):
                op, body = str(uuid4()), {'text': title}
                reply = self.post(route, body, op)
                line = f'- [ ] {title} #B{number}'
                self.assertEqual(reply, (200, {'line': line, 'ref': f'B{number}'}))
                self.assertTrue(backlog.valid_add_reply(reply[1]))
                self.assertEqual(self.post(route, body, op), reply)
                expected.append(line)
        self.assertEqual(backlog.read()['text'].splitlines(), expected)

    def crash_backlog_add(self, text, phase):
        op = str(uuid4())
        child = r"""
from io import BytesIO
import json
import os
from pathlib import Path
import stat
import sys
from types import SimpleNamespace

import backlog
import paths
import projects_api

root, op, text, phase = sys.argv[1:]
paths.TETHER = Path(root) / 'tether'
paths.CACHE = Path(root) / 'cache'
os.environ['TETHER_REMINDERS'] = str(Path(root) / 'reminders')
save_ops, write, replace, sync = backlog._save_ops, backlog._write, os.replace, os.fsync
replaced_backlog = False

def save_at_phase(records):
    intent = 'pre' in records[op]
    if phase == 'before-intent' and intent:
        os._exit(73)
    save_ops(records)
    if (phase == 'before' and intent) or (phase == 'receipt' and not intent):
        os._exit(73)

def write_at_phase(path, text, **options):
    write(path, text, **options)
    if phase == 'after' and path == backlog._path() and text:
        os._exit(73)

def track_replace(source, dest):
    global replaced_backlog
    replace(source, dest)
    if dest == backlog._path() and Path(dest).stat().st_size:
        replaced_backlog = True

def sync_at_phase(fd):
    if phase == 'sync' and replaced_backlog and stat.S_ISDIR(os.fstat(fd).st_mode):
        os._exit(73)
    sync(fd)

backlog._save_ops, backlog._write, os.replace, os.fsync = save_at_phase, write_at_phase, track_replace, sync_at_phase
payload = json.dumps({'text': text}).encode()
handler = SimpleNamespace(path='/mobile/api/projects/backlog-add', rfile=BytesIO(payload),
                          headers={'Content-Length': str(len(payload)), 'X-Tether-Op': op}, respond=lambda *_: None)
projects_api.post(handler)
"""
        result = subprocess.run([sys.executable, '-c', child, str(self.root), op, text, phase],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 73, result.stdout + result.stderr)
        return op

    def test_backlog_replays_original_body_after_saved_item_is_deleted(self):
        body = {'text': 'Delete after the crash'}
        op = self.crash_backlog_add(body['text'], 'after')
        line = '- [ ] Delete after the crash #B1'
        before = backlog.read()
        self.assertEqual(before['text'], line + '\n')
        backlog.save('', before['version'])
        self.assertEqual(self.post('projects/backlog-add', body, op), (200, {'line': line, 'ref': 'B1'}))
        self.assertEqual(backlog.read()['text'], '')

    def test_backlog_replays_original_body_after_saved_item_is_renumbered(self):
        backlog.folder().mkdir(parents=True)
        backlog._path().write_bytes(('- [x] ' + 'Old item ' * 5400 + '#B1\r\n').encode())
        body = {'text': 'Rename after the crash'}
        op = self.crash_backlog_add(body['text'], 'after')
        self.assertIn('#B1', (backlog.folder() / 'DONE.md').read_text())
        line = '- [ ] Rename after the crash #B2'
        before = backlog.read()
        self.assertEqual(before['text'], line + '\n')
        edited = '- [ ] Renamed in the editor #B90\n'
        backlog.save(edited, before['version'])
        self.assertEqual(self.post('projects/backlog-add', body, op), (200, {'line': line, 'ref': 'B2'}))
        self.assertEqual(backlog.read()['text'], edited)

    def test_backlog_replays_unapplied_intent_after_an_unrelated_add(self):
        backlog.folder().mkdir(parents=True)
        backlog._path().write_bytes(b'- [ ] First item #B1\r\n')
        body = {'text': 'Add the queued item'}
        op = self.crash_backlog_add(body['text'], 'before')
        self.assertEqual(backlog._path().read_bytes(), b'- [ ] First item #B1\r\n')
        other = backlog.add('Another item #B2')
        self.assertEqual(other, '- [ ] Another item #B2')
        expected = 200, {'line': '- [ ] Add the queued item #B3', 'ref': 'B3'}
        self.assertEqual(self.post('projects/backlog-add', body, op), expected)
        self.assertEqual(self.post('projects/backlog-add', body, op), expected)
        self.assertEqual(backlog.read()['text'], '- [ ] First item #B1\n' + other + '\n' + expected[1]['line'] + '\n')

    def test_backlog_replays_applied_intent_after_process_exit(self):
        body = {'text': 'Keep the saved item'}
        op = self.crash_backlog_add(body['text'], 'after')
        line = '- [ ] Keep the saved item #B1'
        self.assertEqual(backlog.read()['text'], line + '\n')
        self.assertEqual(self.post('projects/backlog-add', body, op), (200, {'line': line, 'ref': 'B1'}))
        self.assertEqual(backlog.read()['text'], line + '\n')

    def test_backlog_replay_refuses_an_unknown_outcome_after_a_direct_edit(self):
        for phase in ('before', 'after'):
            with self.subTest(phase=phase):
                body = {'text': f'Check crash {phase} write'}
                op = self.crash_backlog_add(body['text'], phase)
                edited = f'- [ ] Direct edit {phase} #B99\n'
                backlog._path().write_text(edited)
                self.assertEqual(self.post('projects/backlog-add', body, op), UNKNOWN_OUTCOME)
                self.assertEqual(backlog.read()['text'], edited)
                backlog.add('An unrelated Tether write')
                self.assertEqual(self.post('projects/backlog-add', body, op), UNKNOWN_OUTCOME)

    def test_backlog_replay_refuses_when_a_direct_edit_restores_the_old_bytes(self):
        # The old bytes alone match both a write that never happened and a write that someone removed.
        backlog.folder().mkdir(parents=True)
        old = b'- [ ] First item #B1\n'
        backlog._path().write_bytes(old)
        for phase, rewrite in (('after', 'in place'), ('after', 'replace'), ('before', 'in place')):
            with self.subTest(phase=phase, rewrite=rewrite):
                body = {'text': f'Check restored bytes {phase} {rewrite}'}
                op = self.crash_backlog_add(body['text'], phase)
                if rewrite == 'replace':
                    temp = backlog.folder() / 'restored'
                    temp.write_bytes(old)
                    os.replace(temp, backlog._path())
                else:
                    backlog._path().write_bytes(old)
                self.assertEqual(self.post('projects/backlog-add', body, op), UNKNOWN_OUTCOME)
                self.assertEqual(backlog._path().read_bytes(), old)
                self.assertEqual(self.post('projects/backlog-add', body, op), UNKNOWN_OUTCOME)

    def test_backlog_replays_unapplied_intent_when_the_backlog_file_did_not_exist(self):
        body = {'text': 'First item ever'}
        op = self.crash_backlog_add(body['text'], 'before')
        self.assertEqual(backlog._path().read_bytes(), b'')
        # The interrupted write reserved B1 in last-id, so no later item takes it.
        expected = 200, {'line': '- [ ] First item ever #B2', 'ref': 'B2'}
        self.assertEqual(self.post('projects/backlog-add', body, op), expected)
        self.assertEqual(self.post('projects/backlog-add', body, op), expected)
        self.assertEqual(backlog.read()['text'], expected[1]['line'] + '\n')

    def test_backlog_refuses_replay_when_first_write_was_removed(self):
        route, body = 'projects/backlog-add', {'text': 'First item was removed'}
        op = self.crash_backlog_add(body['text'], 'after')
        backlog._path().unlink()
        for _ in range(2):
            self.assertEqual(self.post(route, body, op), UNKNOWN_OUTCOME)
            self.assertFalse(backlog._path().exists())

    def test_backlog_crash_and_interference_matrix(self):
        phases = ('before-intent', 'before', 'sync', 'after', 'receipt')
        initial = {'absent': None, 'empty': b'', 'populated': b'- [ ] Original item #B1\n'}
        edits = ('none', 'remove', 'restore', 'direct-edit', 'tether-add')
        route, body = 'projects/backlog-add', {'text': 'Crash matrix item'}
        for index, (phase, start, edit) in enumerate(product(phases, initial, edits)):
            if start == 'absent' and edit == 'restore':
                continue  # there are no original bytes to restore
            with self.subTest(phase=phase, start=start, edit=edit):
                case = self.root / str(index)
                with patch.object(self, 'root', case), patch.object(paths, 'TETHER', case / 'tether'), \
                        patch.object(paths, 'CACHE', case / 'cache'):
                    file, old = backlog._path(), initial[start]
                    if old is not None:
                        file.parent.mkdir(parents=True)
                        file.write_bytes(old)
                    op = self.crash_backlog_add(body['text'], phase)
                    before_edit = file.read_bytes()
                    if edit == 'remove':
                        file.unlink()
                    elif edit == 'restore':
                        replacement = file.with_name('restored')
                        replacement.write_bytes(old)
                        os.replace(replacement, file)
                    elif edit == 'direct-edit':
                        file.write_bytes(before_edit + b'- [ ] Direct edit #B90\n')
                    elif edit == 'tether-add':
                        backlog.add('Other')
                    before_replay = backlog.read()['text'].count(body['text'])
                    first = self.post(route, body, op)
                    after = backlog.read()['text']
                    copies = after.count(body['text'])
                    self.assertLessEqual(copies, 1)
                    if phase in ('before', 'sync', 'after') and edit in ('remove', 'restore', 'direct-edit'):
                        self.assertEqual(first, UNKNOWN_OUTCOME)
                        self.assertEqual(copies, before_replay)
                    else:
                        self.assertEqual(first[0], 200)
                        self.assertTrue(backlog.valid_add_reply(first[1]))
                        if phase == 'receipt' and edit in ('remove', 'restore'):
                            self.assertEqual(copies, 0)  # the successful write was removed later
                            self.assertIn(first[1]['line'].encode(), before_edit.splitlines())
                        else:
                            self.assertEqual(copies, 1)
                            self.assertIn(first[1]['line'], after.splitlines())
                    self.assertEqual(self.post(route, body, op), first)
                    self.assertEqual(backlog.read()['text'], after)

    def post_in_child(self, path, body):
        # A regression here waits forever, so the request runs in a process that the test can stop.
        child = r"""
from io import BytesIO
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import paths
import projects_api
import reminders

root, path, payload = sys.argv[1:4]
paths.TETHER = Path(root) / 'tether'
paths.CACHE = Path(root) / 'cache'
os.environ['TETHER_REMINDERS'] = str(Path(root) / 'reminders')
handler = SimpleNamespace(path='/mobile/api/' + path, rfile=BytesIO(payload.encode()),
                          headers={'Content-Length': str(len(payload.encode())), 'X-Tether-Op': sys.argv[4]},
                          respond=lambda status, body: print(status))
if path.startswith('reminders/'):
    reminders.serve(handler, json.loads(payload))
else:
    projects_api.post(handler)
"""
        result = subprocess.run([sys.executable, '-c', child, str(self.root), path, json.dumps(body), str(uuid4())],
                                capture_output=True, text=True, timeout=10)
        return result.stdout.strip()

    def test_a_pipe_in_place_of_a_store_does_not_block_outbox_writes(self):
        reminders.folder().mkdir()
        os.mkfifo(reminders._path())
        self.assertEqual(self.post_in_child('projects/backlog-add', {'text': 'Not blocked by a pipe'}), '200')
        os.unlink(reminders._path())
        paths.CACHE.mkdir(exist_ok=True)
        os.mkfifo(paths.CACHE / 'outbox.json')
        self.assertEqual(self.post_in_child('projects/backlog-add', {'text': 'Not blocked by a log pipe'}), '200')
        self.assertEqual(self.post_in_child('reminders/add', self.body), '200')

    def test_a_held_backlog_lock_does_not_block_reminder_writes(self):
        backlog.add('Make the backlog folder')
        with backlog._locked():
            self.assertEqual(self.post_in_child('reminders/add', self.body), '200')

    def check_waiting_store(self, waiting, other):
        entered, release = Event(), Event()
        locked = waiting[0]._locked

        def blocked_lock():
            entered.set()
            if not release.wait(timeout=5):
                raise AssertionError('The test did not release the store lock')
            return locked()

        with patch.object(waiting[0], '_locked', blocked_lock), ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.post, waiting[1], self.body, str(uuid4()))
            try:
                self.assertTrue(entered.wait(timeout=5))
                second = pool.submit(self.post, other, self.body, str(uuid4()))
                self.assertEqual(second.result(timeout=2)[0], 200)
            finally:
                release.set()
            self.assertEqual(first.result(timeout=5)[0], 200)

    def test_waiting_backlog_request_does_not_delay_reminders(self):
        self.check_waiting_store((backlog, 'projects/backlog-add'), 'reminders/add')

    def test_waiting_reminder_request_does_not_delay_backlog(self):
        self.check_waiting_store((reminders, 'reminders/add'), 'projects/backlog-add')

    def test_concurrent_operation_id_across_routes_changes_one_store(self):
        op, start = str(uuid4()), Barrier(2)

        def send(route):
            start.wait(timeout=5)
            return self.post(route, self.body, op)

        with ThreadPoolExecutor(2) as pool:
            requests = [pool.submit(send, route) for route in ('projects/backlog-add', 'reminders/add')]
            backlog_reply, reminder_reply = [request.result(timeout=5) for request in requests]
        self.assertEqual(sorted((backlog_reply[0], reminder_reply[0])), [200, 409])
        if backlog_reply[0] == 200:
            self.assertEqual(reminder_reply, op_log.CONFLICT)
            self.assertEqual(backlog.read()['text'], backlog_reply[1]['line'] + '\n')
            self.assertEqual(reminders.listing()['reminders'], [])
        else:
            self.assertEqual(backlog_reply, op_log.CONFLICT)
            self.assertEqual(backlog.read()['text'], '')
            self.assertEqual(reminders.listing()['reminders'], [reminder_reply[1]['reminder']])

    def test_corrupt_reminder_data_does_not_block_backlog_adds(self):
        reminders.folder().mkdir()
        for content in ('{invalid json', '{"reminders": 42}'):
            with self.subTest(content=content):
                reminders._path().write_text(content)
                self.assertEqual(self.post('projects/backlog-add', self.body, str(uuid4()))[0], 200)

    def test_corrupt_backlog_journal_refuses_only_queued_backlog_writes(self):
        backlog.folder().mkdir(parents=True)
        journal = backlog.folder() / 'ops.json'
        for index, content in enumerate(('{invalid json', '[]', '{"ops": {"bad record": {}}}')):
            with self.subTest(content=content):
                journal.write_text(content)
                body = {'text': f'Backlog item {index}'}
                reminder = self.post('reminders/add', self.body, str(uuid4()))
                self.assertEqual(reminder[0], 200)
                with self.assertLogs('backlog', 'WARNING'):
                    self.assertEqual(backlog.add(body['text']), f'- [ ] {body["text"]} #B{index + 1}')
                with self.assertLogs('backlog', 'WARNING'):
                    self.assertEqual(self.post('projects/backlog-add', self.body, str(uuid4()))[0], 500)
                self.assertEqual(journal.read_text(), content)
                self.assertNotIn(self.body['text'], backlog.read()['text'])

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
        for body in ({'text': 'Another item'}, {'source': 42}):
            self.assertEqual(self.post('projects/backlog-add', body, op), op_log.CONFLICT)
        self.assertEqual(self.post('reminders/add', self.body, op), op_log.CONFLICT)
        self.assertEqual(backlog.read()['text'], '- [ ] Keep the first item #B1\n')

    def test_cross_route_dedupe_reads_receipts_without_parsing_reminder_items(self):
        op = str(uuid4())
        self.assertEqual(self.post('reminders/add', self.body, op)[0], 200)
        file = reminders._path()
        data = json.loads(file.read_text())
        data['reminders'] = 42
        file.write_text(json.dumps(data))
        self.assertEqual(self.post('projects/backlog-add', self.body, op), op_log.CONFLICT)
        self.assertEqual(backlog.read()['text'], '')

    def test_backlog_ref_is_required_even_without_an_operation_id(self):
        with patch.object(backlog, 'add', return_value='- [ ] Missing the item ref'):
            self.assertEqual(self.post('projects/backlog-add', self.body)[0], 500)

    def test_invalid_legacy_backlog_acknowledgement_refuses_replay(self):
        op = str(uuid4())
        paths.CACHE.mkdir()
        (paths.CACHE / 'outbox.json').write_text(json.dumps({
            op: {'at': self.now, 'status': 200, 'body': {'line': '- [ ] Missing the item ref', 'ref': ''}},
        }))
        self.assertEqual(self.post('projects/backlog-add', self.body, op)[0], 500)
        self.assertEqual(backlog.read()['text'], '')

    def test_legacy_receipt_can_still_dedupe(self):
        op = str(uuid4())
        first = self.post('reminders/add', self.body)
        paths.CACHE.mkdir()
        (paths.CACHE / 'outbox.json').write_text(json.dumps({
            op: {'at': self.now, 'status': first[0], 'body': first[1]},
        }))
        self.assertEqual(self.post('reminders/add', self.body, op), first)
        self.assertEqual(reminders.listing()['reminders'], [first[1]['reminder']])

    def test_legacy_backlog_receipts_dedupe_and_old_intents_are_unknown(self):
        receipt, intent = str(uuid4()), str(uuid4())
        route, body = 'projects/backlog-add', {'text': 'Old backlog add'}
        first = self.post(route, body)
        digest = hashlib.sha256(b'{"text":"Old backlog add"}').hexdigest()
        operation = op_log.Operation(receipt, '/mobile/api/' + route, digest)
        paths.CACHE.mkdir()
        log = paths.CACHE / 'outbox.json'
        entry = operation.entry(first[1], first[0])
        log.write_text(json.dumps({receipt: entry, intent: {key: value for key, value in entry.items() if key != 'status'}}))
        self.assertEqual(self.post(route, body, receipt), first)
        self.assertEqual(self.post(route, body, intent), UNKNOWN_OUTCOME)
        self.assertEqual(backlog.read()['text'], first[1]['line'] + '\n')

    def test_post_write_journal_failure_keeps_durable_intent(self):
        op, save = str(uuid4()), backlog._save_ops
        route, body = 'projects/backlog-add', {'text': 'The write already succeeded'}

        def fail_receipt(records):
            if 'post' not in records[op]:
                raise OSError('disk full')
            save(records)

        with patch.object(backlog, '_save_ops', side_effect=fail_receipt):
            self.assertEqual(self.post(route, body, op)[0], 500)
            with self.assertRaises(OSError):
                backlog.add('Cannot settle the prior write yet')
            line = '- [ ] The write already succeeded #B1'
            self.assertEqual(backlog.read()['text'], line + '\n')
        first = (200, {'line': line, 'ref': 'B1'})
        self.assertEqual(self.post(route, body, op), first)
        record = json.loads(backlog._ops_path().read_text())['ops'][op]
        self.assertNotIn('post', record)
        self.assertEqual(record['body'], first[1])

    def test_backlog_directory_sync_failure_replays_the_written_item(self):
        op, route = str(uuid4()), 'projects/backlog-add'
        replace, fsync = os.replace, os.fsync
        replaced = False

        def track_backlog_replace(source, dest):
            nonlocal replaced
            replace(source, dest)
            if dest == backlog._path() and backlog._path().stat().st_size:
                replaced = True

        def fail_directory_sync(fd):
            if replaced and stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError('Directory sync failed after replace')
            fsync(fd)

        with patch.object(os, 'replace', track_backlog_replace), patch.object(os, 'fsync', fail_directory_sync):
            self.assertEqual(self.post(route, self.body, op)[0], 500)
            self.assertEqual(self.post(route, self.body, op)[0], 500)
            self.assertIn('pre', json.loads(backlog._ops_path().read_text())['ops'][op])
        line = '- [ ] Check the build #B1'
        self.assertEqual(backlog.read()['text'], line + '\n')
        self.assertEqual(self.post(route, self.body, op), (200, {'line': line, 'ref': 'B1'}))
        self.assertEqual(backlog.read()['text'], line + '\n')

    def test_backlog_tail_failure_is_not_a_known_rejection(self):
        route = 'projects/backlog-add'
        keep = backlog._keep
        for number, error in enumerate((ValueError('audit tail'), projects.invalid('version tail')), start=1):
            body = {'text': f'Keep item {number}'}
            op = str(uuid4())

            def fail_after_write(text):
                if body['text'] in text:
                    raise error
                keep(text)

            with self.subTest(error=type(error)), patch.object(backlog, '_keep', fail_after_write):
                self.assertEqual(self.post(route, body, op)[0], 500)
            line = f'- [ ] {body["text"]} #B{number}'
            self.assertEqual(self.post(route, body, op), (200, {'line': line, 'ref': f'B{number}'}))
            self.assertEqual(backlog.read()['text'].splitlines().count(line), 1)

    def test_reminder_save_tail_failure_is_not_a_known_rejection(self):
        op, save = str(uuid4()), reminders._save

        def fail_after_write(data, **options):
            save(data, **options)
            raise reminders.ReminderError('Failure after the replace', 409)

        with patch.object(reminders, '_save', fail_after_write):
            self.assertEqual(self.post('reminders/add', self.body, op)[0], 500)
        item, = reminders.listing()['reminders']
        self.assertEqual(self.post('reminders/add', self.body, op), (200, {'reminder': item}))
        self.assertEqual(reminders.listing()['reminders'], [item])

    def test_backlog_requires_persisted_intent_before_writing(self):
        op = str(uuid4())
        with patch.object(backlog, '_save_ops', side_effect=OSError('disk full')):
            self.assertEqual(self.post('projects/backlog-add', self.body, op)[0], 500)
        self.assertEqual(backlog.read()['text'], '')
        self.assertEqual(self.post('projects/backlog-add', self.body, op)[0], 200)
        self.assertEqual(backlog.read()['text'], '- [ ] Check the build #B2\n')

    def test_unreadable_legacy_log_does_not_block_durable_backlog_receipts(self):
        paths.CACHE.mkdir()
        log = paths.CACHE / 'outbox.json'
        for content in (b'', b'[]', b'\xff'):
            with self.subTest(content=content):
                log.write_bytes(content)
                op = str(uuid4())
                with self.assertLogs('op_log', 'WARNING'):
                    first = self.post('projects/backlog-add', self.body, op)
                self.assertEqual(first[0], 200)
                with self.assertLogs('op_log', 'WARNING'):
                    self.assertEqual(self.post('projects/backlog-add', self.body, op), first)
                self.assertIn(op, json.loads(backlog._ops_path().read_text())['ops'])
        self.assertEqual(backlog.read()['text'].count('Check the build'), 3)

    def test_log_read_error_does_not_block_backlog_add(self):
        log = paths.CACHE / 'outbox.json'
        read_regular = op_log.read_regular

        def read(path):
            if path == log:
                raise PermissionError('cannot read the old log')
            return read_regular(path)

        op, body = str(uuid4()), {'text': 'Save a backlog item'}
        with patch.object(op_log, 'read_regular', read), self.assertLogs('op_log', 'WARNING'):
            first = self.post('projects/backlog-add', body, op)
        self.assertEqual(first[0], 200)
        self.assertEqual(self.post('projects/backlog-add', body, op), first)
        self.assertEqual(backlog.read()['text'], '- [ ] Save a backlog item #B1\n')

    def test_invalid_legacy_record_does_not_hide_valid_receipt(self):
        op = str(uuid4())
        first = self.post('projects/backlog-add', self.body)
        paths.CACHE.mkdir()
        log = paths.CACHE / 'outbox.json'
        log.write_text(json.dumps({op: {'at': self.now, 'status': 200, 'body': first[1]},
                                   str(uuid4()): {'body': {}}}))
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
            op_log.save(log, {'test': 1})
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

    def test_backlog_journal_expiration_and_cap_after_settling(self):
        route, body = 'projects/backlog-add', {'text': 'Keep the queued item when settling'}
        oldest, newer, fresh = (str(uuid4()) for _ in range(3))
        for key in (oldest, newer):
            self.assertEqual(self.post(route, self.body, key)[0], 200)
        op = self.crash_backlog_add(body['text'], 'after')
        log = backlog._ops_path()
        data = json.loads(log.read_text())
        data['ops'][oldest]['at'] -= op_log.KEEP + 1
        data['ops'][op]['at'] -= op_log.KEEP + 1
        log.write_text(json.dumps(data))
        line = '- [ ] Keep the queued item when settling #B3'
        now = data['ops'][newer]['at'] + 10
        with patch.object(op_log, 'LIMIT', 2), patch.object(time, 'time', return_value=now) as clock:
            self.assertEqual(self.post(route, body, op), (200, {'line': line, 'ref': 'B3'}))
            self.assertEqual(self.post(route, self.body, fresh), RECEIPTS_FULL)
            clock.return_value = now + op_log.KEEP - 1
            self.assertEqual(self.post(route, self.body, fresh)[0], 200)
        self.assertEqual(set(json.loads(log.read_text())['ops']), {op, fresh})
        self.assertEqual(backlog.read()['text'].count(body['text']), 1)

    def test_receipt_cap_preserves_live_replays_until_they_expire(self):
        now = self.now
        for route, journal, store in (
            ('projects/backlog-add', backlog._ops_path(), backlog._path()),
            ('reminders/add', reminders._path(), reminders._path()),
        ):
            with self.subTest(route=route), patch.object(time, 'time', return_value=now) as clock, \
                    patch.object(op_log, 'LIMIT', 2):
                first, second, fresh, expired = (str(uuid4()) for _ in range(4))
                body = {'text': 'Protect the oldest receipt', 'due': now + op_log.KEEP + 3600}
                expected = self.post(route, body, first)
                self.assertEqual(expected[0], 200)
                clock.return_value += 1
                self.assertEqual(self.post(route, {**body, 'text': 'Second operation'}, second)[0], 200)
                # An expired record next to the live ones must not cause a write on refusal.
                raw = json.loads(journal.read_text())
                raw['ops'][expired] = dict(raw['ops'][first], at=now - op_log.KEEP - 1)
                journal.write_text(json.dumps(raw))
                before = {file: file.read_bytes() for file in (journal, store)}
                if route == 'projects/backlog-add':
                    last_id = backlog.folder() / 'last-id'
                    before[last_id] = last_id.read_bytes()
                new_body = {**body, 'text': 'New operation'}
                self.assertEqual(self.post(route, new_body, fresh), RECEIPTS_FULL)
                self.assertEqual(self.post(route, body, first), expected)
                self.assertEqual({file: file.read_bytes() for file in before}, before)
                clock.return_value = now + op_log.KEEP + 0.5
                self.assertEqual(self.post(route, new_body, fresh)[0], 200)
                self.assertEqual(set(json.loads(journal.read_text())['ops']), {second, fresh})

    def test_backlog_pending_and_unknown_records_count_toward_the_cap(self):
        route, body = 'projects/backlog-add', {'text': 'Interrupted add'}
        op = self.crash_backlog_add(body['text'], 'before')
        fresh = str(uuid4())
        journal = backlog._ops_path()
        with patch.object(op_log, 'LIMIT', 1):
            before = journal.read_bytes()
            self.assertEqual(self.post(route, self.body, fresh), RECEIPTS_FULL)
            self.assertEqual(journal.read_bytes(), before)
            self.assertEqual(backlog.read()['text'], '')
            backlog._path().unlink()
            self.assertEqual(self.post(route, body, op), UNKNOWN_OUTCOME)
            before = journal.read_bytes()
            self.assertEqual(self.post(route, self.body, fresh), RECEIPTS_FULL)
            self.assertEqual(journal.read_bytes(), before)
            self.assertFalse(backlog._path().exists())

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
        with patch.object(op_log, 'LIMIT', 3):
            self.assertEqual(self.post('reminders/add', self.body, fresh)[0], 200)
        self.assertEqual(set(json.loads(file.read_text())['ops']), {oldest, newer, fresh})

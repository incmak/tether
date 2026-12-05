import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
from http.client import HTTPMessage
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import threading
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import auth
import command_history as history
import file_lock
import paths
import server


def stamp(year, month, day=1):
    return int(datetime(year, month, day, tzinfo=timezone.utc).timestamp()) * 1000


def entry(entry_id='entry-000', **fields):
    return {'id': entry_id, 'channel': 'typed', 'source': 'browser speech', 'text': 'Check the build.', **fields}


class HistoryFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.directory = self.root / 'command'
        self.enterContext(patch.object(paths, 'CONFIG', self.root))
        self.now = self.enterContext(patch.object(history, '_timestamp', return_value=stamp(2026, 11)))
        # B605: file_lock keeps the legacy files that stayed busy, and the warned ones, for the whole process.
        self.enterContext(patch.object(file_lock, '_SKIP', set()))
        self.enterContext(patch.object(file_lock, '_WARNED', set()))

    def write_leftovers(self, *names):
        directory = paths.CONFIG / 'command'
        directory.mkdir(parents=True, exist_ok=True)
        line = json.dumps(entry('staging-home', project='Home', time=self.now.return_value)) + '\n'
        leftovers = [directory / name for name in names]
        for path in leftovers:
            path.write_text(line, encoding='utf-8')
        return leftovers


def store_files(directory):
    """Each file in the store with its bytes. The B605 writer lock has mode 0200 (no read bit): only its name counts."""
    return {path.name: b'' if path.name == '.writer.lock' else path.read_bytes() for path in directory.iterdir()}


class StoreTests(HistoryFixture):
    def test_clear_leftovers_removes_only_staging_files(self):
        leftovers = self.write_leftovers('tmpab12cd34', '.staging-a1_b2.jsonl')
        keep = {'.lock': b'', '.staging-A9_x.jsonl.bak': b'keep this file'}
        for name, contents in keep.items():
            (self.directory / name).write_bytes(contents)

        history.clear_leftovers()

        self.assertFalse(any(path.exists() for path in leftovers))
        # B605: the writer lock (mode 0200) sits beside the legacy `.lock`.
        self.assertEqual(store_files(self.directory), {**keep, '.writer.lock': b''})

    def test_clear_leftovers_leaves_missing_store_missing(self):
        self.assertFalse(self.directory.exists())
        history.clear_leftovers()
        self.assertFalse(self.directory.exists())

    def test_clear_leftovers_continues_after_unlink_error(self):
        history.append(entry('studio-1', project='Studio'))
        month = self.directory / 'history-2026-11.jsonl'
        original = month.read_bytes()
        leftovers = self.write_leftovers('.staging-a.jsonl', '.staging-b.jsonl', 'tmpab12cd34')
        blocked = leftovers[1]
        unlink = os.unlink

        def fail_one_unlink(path, *args, **kwargs):
            if Path(path) == blocked:
                raise OSError('Could not remove that leftover staging file')
            return unlink(path, *args, **kwargs)

        with patch.object(history.os, 'unlink', side_effect=fail_one_unlink):
            history.clear_leftovers()

        self.assertEqual([path for path in leftovers if path.exists()], [blocked])
        self.assertEqual(month.read_bytes(), original)

    def test_server_clears_leftovers_once_before_serving(self):
        source = Path(server.__file__).read_text(encoding='utf-8')
        main = source.split("if __name__ == '__main__':", 1)[1]
        lines = main.splitlines()
        call = '    command_history.clear_leftovers()'
        self.assertEqual(lines.count(call), 1, 'Missing startup call to command_history.clear_leftovers()')
        # The serve call may sit inside a context manager (B347 wraps it in friday_sweeps()).
        serve = [n for n, line in enumerate(lines) if line.strip() == 'http.serve_forever()']
        self.assertEqual(len(serve), 1, 'Missing the main http.serve_forever() call')
        self.assertLess(lines.index(call), serve[0])

    def test_validation_refuses_unknown_fields_invalid_nested_values_and_overflow(self):
        for fields in (
            {'unknown': ''}, {'audio': 'encoded'}, {'id': 'short'}, {'id': 'invalid.id'},
            {'channel': 'other'}, {'source': 'Friday'}, {'text': 'x' * 4001}, {'answer': 'x' * 4001},
            {'text': '😀' * 4000, 'answer': '😀' * 4000}, {'text': ' ', 'answer': '\n'},
            {'route': {'audio': 'encoded'}}, {'route': {'target': 'x' * 201}}, {'route': {'ask': 5}},
            {'result': {'status': 'unknown'}}, {'result': {'reason': 'Reason only'}},
            {'result': {'status': 'sent', 'reason': 'x' * 501}},
            {'result': {'status': 'sent', 'audio': 'encoded'}}, {'turn': True}, {'call': 'x' * 65},
            {'project': 'x' * 201}, {'device': 12},
        ):
            with self.subTest(fields=tuple(fields)), self.assertRaises(ValueError):
                history.append(entry(**fields))
        self.assertEqual(list(self.directory.glob('history-*')), [])

    def test_append_uses_utc_server_time_private_modes_and_deduplicates_across_new_year(self):
        self.now.return_value = stamp(2026, 12, 31) + 86_399_999
        first = history.append(entry(time='ignored', route={'kind': 'task', 'target': 'Build'},
                                     result={'status': 'sent', 'reason': 'Started'}))
        december = self.directory / 'history-2026-12.jsonl'
        self.assertEqual(first['time'], self.now.return_value)
        self.assertRegex(first['rev'], r'^[0-9a-f]{16}$')
        self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(december.stat().st_mode), 0o600)
        self.assertEqual(json.loads(december.read_bytes()), first)
        self.assertEqual(history.append(entry(text='Retried.')), first)
        self.now.return_value += 1
        self.assertEqual(history.append(entry()), first)
        january = self.directory / 'history-2027-01.jsonl'
        self.assertFalse(january.exists())
        second = history.append(entry('entry-001', text='', answer='Done.', call='call', turn=1,
                                      project='Tether', device='Browser'))
        self.assertEqual(json.loads(january.read_bytes()), second)
        self.assertEqual(len(december.read_bytes().splitlines()), 1)
        self.now.return_value = stamp(2027, 2)
        self.assertEqual(history.append(entry())['time'], stamp(2027, 2))

    def test_search_matches_text_answer_target_and_task_with_filters(self):
        cases = [
            entry('entry-100', text='Uses Straẞe', channel='dictation', project='A',
                  result={'status': 'refused'}),
            entry('entry-101', answer='STRASSE', channel='dictation', project='A',
                  result={'status': 'cancelled'}),
            entry('entry-102', route={'target': 'On Strasse'}, project='A', result={'status': 'sent'}),
            entry('entry-103', route={'task': 'strasse checks'}, project='a'),
            entry('entry-104', route={'kind': 'strasse'}, project='A'),
        ]
        for case in cases:
            history.append(case)
        self.assertEqual(self.ids(query='strasse'), ['entry-103', 'entry-102', 'entry-101', 'entry-100'])
        self.assertEqual(self.ids(query='STRASSE', channel='dictation', failed=True, project='A'),
                         ['entry-101', 'entry-100'])
        self.assertEqual(self.ids(project='a'), ['entry-103'])
        self.assertEqual(self.ids(channel='conversation'), [])

    def ids(self, **params):
        return [row['id'] for row in history.search(**params)['entries']]

    def test_search_pages_newest_first_with_same_timestamp_and_skips_bad_lines(self):
        self.now.return_value = stamp(2026, 10)
        older = history.append(entry('older-000'))
        self.now.return_value = stamp(2026, 11)
        entries = [history.append(entry(f'entry-{i:03}')) for i in reversed(range(51))]
        with (self.directory / 'history-2026-11.jsonl').open('ab') as file:
            file.write(b'bad JSON\n{"time": 4}\n\xff\n')
        open_lines = history._lines

        def verify_month(path):
            self.assertEqual(path.name, 'history-2026-11.jsonl')
            return open_lines(path)

        with self.assertLogs(history.LOG, level='WARNING') as log, patch.object(history, '_lines', verify_month):
            page = history.search(limit=500)
        self.assertEqual(len(page['entries']), 50)
        self.assertIn('Skipped 3 unreadable', log.output[0])
        self.assertEqual(page['entries'], entries[:50])
        self.assertIsInstance(page['next'], str)
        with self.assertLogs(history.LOG, level='WARNING'):
            self.assertEqual(history.search(before=page['next']), {'entries': [entries[-1], older], 'next': None})
        with self.assertRaises(ValueError):
            history.search(before='invalid')

    def test_empty_facets(self):
        self.assertEqual(history.facets(), {'total': 0, 'projects': [], 'oldest': None, 'newest': None, 'unreadable': 0})

    def test_count_and_facets_leave_a_missing_store_missing(self):
        self.assertEqual(history.count(None), 0)
        self.assertEqual(history.facets()['total'], 0)
        self.assertFalse(self.directory.exists())

    def test_count_and_facets_change_nothing_in_an_existing_store(self):
        self.directory.mkdir(mode=0o750)
        self.directory.chmod(0o750)
        month = self.directory / 'history-2026-11.jsonl'
        raw = json.dumps(entry(time=self.now.return_value)).encode() + b'\n'
        month.write_bytes(raw)
        # No lock file; the legacy `.lock` of an earlier version; and the B605 writer lock alone (a read must not
        # create the legacy file beside it).
        for with_lock in ('none', 'legacy', 'writer'):
            with self.subTest(with_lock=with_lock):
                if with_lock == 'legacy':
                    (self.directory / '.lock').touch(mode=0o600)
                if with_lock == 'writer':
                    (self.directory / '.lock').unlink()
                    os.close(os.open(self.directory / '.writer.lock', os.O_WRONLY | os.O_CREAT, 0o200))
                names = sorted(path.name for path in self.directory.iterdir())
                self.assertEqual(history.count(None), 1)
                self.assertEqual(history.facets()['total'], 1)
                self.assertEqual(sorted(path.name for path in self.directory.iterdir()), names)
                self.assertEqual(self.directory.stat().st_mode & 0o777, 0o750)
                self.assertEqual(month.read_bytes(), raw)

    def read_in_thread(self):
        """Start search, count and facets in a thread; return the thread and its results."""
        results = []
        reader = threading.Thread(target=lambda: results.append(
            (len(history.search()['entries']), history.count(None), history.facets()['total'])), daemon=True)
        reader.start()
        return reader, results

    def test_reads_go_on_while_another_process_holds_the_legacy_lock(self):
        # B605 merge: a sandboxed agent can open and hold the legacy `.lock` for good. A read must not hang on it.
        history.append(entry('kept-001'))
        for writer_lock in (True, False):
            with self.subTest(writer_lock=writer_lock):
                if not writer_lock:  # a store that only an earlier version wrote
                    (self.directory / '.writer.lock').unlink()
                with open(self.directory / '.lock', 'rb') as holder, patch.object(file_lock, '_warn') as warned:
                    fcntl.flock(holder, fcntl.LOCK_EX)
                    reader, results = self.read_in_thread()
                    reader.join(10)
                    hung = reader.is_alive()
                # Closing the holder frees a hung read, so a failure here never blocks the next test.
                reader.join(10)
                self.assertFalse(hung, 'A read hung on the legacy lock')
                self.assertEqual(results, [(1, 1, 1)])
                if writer_lock:  # the bounded legacy wait warns once that it went on without the legacy lock
                    warned.assert_called_once()

    def test_a_read_waits_while_a_writer_holds_the_writer_lock(self):
        history.append(entry('kept-001'))
        writer = file_lock.writer_path(self.directory / '.lock')
        with file_lock.exclusive(writer, legacy=False):
            reader, results = self.read_in_thread()
            reader.join(0.3)
            self.assertTrue(reader.is_alive(), 'A read did not wait for the writer lock')
        reader.join(10)
        self.assertFalse(reader.is_alive())
        self.assertEqual(results, [(1, 1, 1)])

    def test_delete_refuses_when_the_confirmed_records_changed(self):
        studio = history._project_selector('Studio')
        history.append(entry('studio-1', project='Studio'))
        seen = history.preview(studio)
        self.assertEqual(seen['matches'], 1)
        # The same number of matches, but another record: the token no longer fits.
        history._delete(history._ids_selector(['studio-1']))
        self.now.return_value += 1
        replacement = history.append(entry('studio-2', project='Studio'))
        with self.assertRaises(history.Changed) as changed:
            history._delete(studio, confirm=seen['confirm'])
        self.assertEqual(changed.exception.matches, 1)
        self.assertEqual(history.search()['entries'], [replacement])
        history.append(entry('studio-3', project='Studio'))
        history.append(entry('other-01'))
        # A token for the Studio records does not confirm a delete of all records.
        with self.assertRaises(history.Changed):
            history._delete(None, all_entries=True, confirm=history.preview(studio)['confirm'])
        self.assertEqual(history._delete(studio, confirm=history.preview(studio)['confirm']), 2)
        self.assertEqual([saved['id'] for saved in history.search()['entries']], ['other-01'])

    def test_token_refuses_a_record_saved_again_with_the_same_time_and_id(self):
        first = history.append(entry('same-key-1', text='First words.'))
        seen = history.preview(history._ids_selector(['same-key-1']))
        history._delete(history._ids_selector(['same-key-1']))
        month = self.directory / 'history-2026-11.jsonl'
        with month.open('ab') as file:
            file.write(json.dumps(dict(first, text='Other words.')).encode() + b'\n')
        with self.assertRaises(history.Changed) as changed:
            history._delete(history._ids_selector(['same-key-1']), confirm=seen['confirm'])
        self.assertEqual(changed.exception.matches, 1)
        self.assertEqual(history.search()['entries'][0]['text'], 'Other words.')

    def test_search_tokens_are_the_line_tokens_that_confirm_a_row(self):
        saved = history.append(entry('row-0001'))
        [shown] = history.search(tokens=True)['entries']
        self.assertEqual(shown, dict(saved, token=shown['token']))
        raw = (self.directory / 'history-2026-11.jsonl').read_bytes().splitlines()[0]
        self.assertEqual(shown['token'], history.line_token(raw))
        self.assertEqual(history.preview(history._ids_selector(['row-0001']))['confirm'],
                         history.confirmation([shown['token']]))

    def test_entries_selector_keeps_a_reused_id_from_another_month(self):
        self.now.return_value = stamp(2026, 8)
        august = history.append(entry('reused-id', text='Old words.'))
        self.now.return_value = stamp(2026, 11)
        with (self.directory / 'history-2026-11.jsonl').open('ab') as file:
            november = dict(august, time=self.now.return_value, text='New words.')
            file.write(json.dumps(november).encode() + b'\n')
        shown = {'entries': [{'id': 'reused-id', 'time': november['time']}]}
        self.assertEqual(history.count(history._delete_selector(dict(shown))), 1)
        token = history.confirmation([history.line_token(json.dumps(november).encode())])
        self.assertEqual(history._delete(history._delete_selector(dict(shown)), confirm=token), 1)
        self.assertEqual(history.search()['entries'], [august])

    def test_append_after_truncated_line_keeps_the_next_entry_readable(self):
        history.append(entry())
        path = self.directory / 'history-2026-11.jsonl'
        with path.open('ab') as file:
            file.write(b'{"id":')
        with self.assertLogs(history.LOG, level='WARNING'):
            second = history.append(entry('entry-001'))
        with self.assertLogs(history.LOG, level='WARNING'):
            self.assertEqual(history.search()['entries'][0], second)

    def test_selective_deletes_match_their_fields_and_remove_an_empty_month(self):
        self.now.return_value = stamp(2026, 10)
        start = history.append(entry('range-001'))
        self.now.return_value = stamp(2026, 10, 14)
        end = history.append(entry('range-002'))
        old = self.directory / 'history-2026-10.jsonl'
        self.now.return_value = stamp(2026, 11)
        history.append(entry('remove-id'))
        history.append(entry('project-A', project='A'))
        history.append(entry('project-a', project='a'))
        history.append(entry('keyword-1', route={'target': 'Documentation'}))
        history.append(entry('keyword-2', answer='New document'))
        self.assertEqual(history.delete_ids(['remove-id', 'unmatched']), 1)
        self.assertEqual(history.delete_range(start['time'], end['time']), 2)
        self.assertFalse(old.exists())
        self.assertEqual(history.delete_project('A'), 1)
        self.assertEqual(history.delete_keyword('\tDOCUMENT  '), 2)
        self.assertEqual(self.ids(), ['project-a'])
        self.assertEqual(stat.S_IMODE((self.directory / 'history-2026-11.jsonl').stat().st_mode), 0o600)
        self.assertEqual(history.delete_all(), 1)
        self.assertEqual(history.delete_all(), 0)
        self.assertFalse(list(self.directory.glob('history-*')))

    def test_delete_all_clears_corrupt_lines_and_preserves_the_token(self):
        token = history.friday_token()
        history.append(entry())
        with (self.directory / 'history-2026-11.jsonl').open('ab') as file:
            file.write(b'corrupt\n')
        with self.assertLogs(history.LOG, level='WARNING'):
            removed = history.delete_all()
        self.assertIs(type(removed), int)
        self.assertEqual(removed, 1)
        self.assertEqual(list(self.directory.glob('history-*')), [])
        self.assertEqual(history.friday_token(), token)

    def test_token_creation_permissions_reuse_and_race(self):
        token = history.friday_token()
        path = self.directory / 'friday-token'
        self.assertRegex(token, r'^[A-Za-z0-9_-]{43}$')
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(path.read_text(), token)
        self.assertEqual(history.friday_token(), token)
        path.unlink()
        real_open = os.open

        def competing_create(name, flags, mode=0o777):
            if name == path:
                with os.fdopen(real_open(name, flags, mode), 'w') as file:
                    file.write(token)
                raise FileExistsError
            return real_open(name, flags, mode)

        with patch.object(history.os, 'open', side_effect=competing_create):
            self.assertEqual(history.friday_token(), token)

    def test_two_processes_append_complete_lines_and_dedupe_a_shared_id(self):
        script = """
import command_history
import sys

for number in range(30):
    command_history.append(dict(id=f'{sys.argv[1]}-{number:03}', text='é' * 4000,
                                channel='conversation', source='friday'))
command_history.append(dict(id='shared-id', text=sys.argv[1], channel='conversation', source='friday'))
"""
        env = dict(os.environ, MOBILE_TMUX_CONFIG=str(self.root))
        workers = []
        try:
            for name in ('first', 'second'):
                workers.append(subprocess.Popen([sys.executable, '-c', script, name],
                                                cwd=Path(__file__).parent, env=env))
            for worker in workers:
                self.assertEqual(worker.wait(timeout=15), 0)
        finally:
            for worker in workers:
                if worker.poll() is None:
                    worker.kill()
                    worker.wait(timeout=5)
        ids = [json.loads(line)['id'] for path in self.directory.glob('history-*')
               for line in path.read_bytes().splitlines()]
        self.assertCountEqual(ids, [f'{name}-{n:03}' for name in ('first', 'second') for n in range(30)] + ['shared-id'])


class RouteTests(HistoryFixture):
    def setUp(self):
        super().setUp()
        self.token = history.friday_token()
        self.enterContext(patch.object(auth, 'MODE', 'token'))
        self.enterContext(patch.object(auth, 'session_value', return_value='browser-session'))
        self.browser = {'Host': 'localhost', 'Cookie': f'{auth.COOKIE}=browser-session',
                        'Origin': 'http://localhost', 'X-Codex-Mobile': '1'}
        self.friday = {history.FRIDAY_HEADER: self.token}

    def request(self, path, payload=None, headers=None, peer='127.0.0.1', method='POST'):
        handler = object.__new__(server.Handler)
        handler.path, handler.command = path, method
        handler.client_address = (peer, 1234)
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        handler.rfile = io.BytesIO(raw)
        handler.wfile = io.BytesIO()
        handler.headers = HTTPMessage()
        for name, value in {'Content-Length': str(len(raw)), **(headers or {})}.items():
            handler.headers[name] = value
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        getattr(handler, f'do_{method}')()
        handler.send_response.assert_called_once()
        return handler.send_response.call_args.args[0], json.loads(handler.wfile.getvalue())

    def tokened(self, *entries):
        """The entries as GET answers them: each with the token of its stored line."""
        lines = {}
        for path in self.directory.glob('history-*.jsonl'):
            for raw in path.read_bytes().splitlines():
                try:
                    saved = json.loads(raw)
                except ValueError:
                    continue
                lines[(saved.get('time'), saved.get('id'))] = history.line_token(raw)
        return [dict(item, token=lines[(item['time'], item['id'])]) for item in entries]

    def confirmed(self, payload):
        """The payload with the token that a count of it gives, as the UI sends it."""
        status, seen = self.request(history.COUNT_PATH, payload, self.browser)
        self.assertEqual(status, 200)
        return dict(payload, confirm=seen['confirm'])

    @staticmethod
    def snapshot(directory):
        return store_files(directory)

    def append_two_months(self):
        for month, matches in ((10, 1), (11, 2)):
            self.now.return_value = stamp(2026, month)
            history.append(entry(f'keep-{month:03}'))
            for number in range(matches):
                history.append(entry(f'delete-{month}-{number}', project='Studio'))

    def test_friday_route_appends_with_forced_channel_and_source_and_touches_no_other_handler(self):
        body = {'id': 'friday-001', 'answer': 'The build is ready.', 'result': {'status': 'answered'},
                'call': 'call', 'turn': 2, 'route': {'task': 'Build'}, 'project': 'Tether'}
        with (patch.object(server.Handler, 'deny', side_effect=AssertionError),
              patch.object(server, 'forget_sessions', side_effect=AssertionError),
              patch.object(server.undo_api, 'note_start', side_effect=AssertionError),
              patch.object(server.undo_api, 'headers', side_effect=AssertionError),
              patch.object(server.subprocess, 'run', side_effect=AssertionError)):
            self.assertEqual(self.request(history.FRIDAY_PATH, body, self.friday),
                             (200, {'ok': True, 'id': body['id']}))
            self.assertEqual(self.request(history.FRIDAY_PATH, body, self.friday, peer='::1')[0], 200)
        [saved] = history.search()['entries']
        self.assertRegex(saved.pop('rev'), r'^[0-9a-f]{16}$')
        self.assertEqual(saved, dict(body, channel='conversation', source='friday', time=self.now.return_value))

    def test_friday_route_refuses_wrong_or_missing_token_non_loopback_and_proxy_headers(self):
        tests = [({}, '127.0.0.1'), ({history.FRIDAY_HEADER: 'wrong'}, '127.0.0.1'),
                 ({history.FRIDAY_HEADER: 'é'}, '127.0.0.1'), (self.friday, '192.0.2.17')]
        tests.extend((dict(self.friday, **{header: ''}), '127.0.0.1')
                     for header in ('origin', 'Cookie', 'X-Forwarded-For', 'Forwarded'))
        for headers, peer in tests:
            with self.subTest(headers=headers.keys(), peer=peer):
                self.assertEqual(self.request(history.FRIDAY_PATH, {'id': 'friday-001', 'text': 'Check it.'},
                                              headers, peer)[0], 403)
        self.assertEqual(history.search()['entries'], [])

    def test_friday_route_rejects_invalid_bodies_and_reports_storage_errors(self):
        body = {'id': 'friday-001', 'text': 'Check it.'}
        for invalid in (b'{', b' ' * (history.MAX_BYTES + 1), [], dict(body, text=' '),
                        dict(body, channel='typed'), dict(body, source='browser speech'),
                        dict(body, time=4), dict(body, device='Browser'), dict(body, rev='a' * 16)):
            with self.subTest(kind=type(invalid)):
                self.assertEqual(self.request(history.FRIDAY_PATH, invalid, self.friday)[0], 400)
        with patch.object(history, 'append', side_effect=OSError):
            self.assertEqual(self.request(history.FRIDAY_PATH, body, self.friday)[0], 503)
        with patch.object(history, 'friday_token', side_effect=OSError):
            self.assertEqual(self.request(history.FRIDAY_PATH, body, self.friday)[0], 503)
        self.assertEqual(history.search()['entries'], [])

    def test_friday_token_cannot_read_count_delete_or_send_a_message_even_in_proxy_mode(self):
        for mode in ('token', 'proxy'):
            with self.subTest(mode=mode), patch.object(auth, 'MODE', mode):
                for path, method, body in ((history.PATH + '?q=hi', 'GET', None),
                                           (history.COUNT_PATH, 'POST', {'all': True}),
                                           (history.DELETE_PATH, 'POST', {'all': True}),
                                           ('/mobile/api/message', 'POST', {'text': 'hi'})):
                    self.assertEqual(self.request(path, body, self.friday, method=method)[0], 403)

    def test_browser_search_count_and_deletes_require_the_normal_browser_credentials(self):
        self.assertEqual(self.request(history.PATH, method='GET')[0], 401)
        for path in (history.DELETE_PATH, history.COUNT_PATH):
            self.assertEqual(self.request(path, {'all': True}, self.browser | {'Cookie': ''})[0], 401)
            for change in ({'Origin': ''}, {'Origin': 'https://elsewhere.test'}, {'X-Codex-Mobile': ''}):
                self.assertEqual(self.request(path, {'all': True}, self.browser | change)[0], 403)
            self.assertEqual(self.request(path, {'all': True}, self.browser | self.friday),
                             (403, {'error': 'Friday access refused.'}))
        saved = history.append(entry(project='Tether', result={'status': 'refused'}))
        self.assertEqual(self.request(history.PATH + '?q=BUILD&channel=typed&failed=1&project=Tether',
                                      headers=self.browser, method='GET'),
                         (200, {'entries': self.tokened(saved), 'next': None}))
        self.assertEqual(self.request(history.PATH + '?before=invalid', headers=self.browser, method='GET')[0], 400)

    def test_browser_search_treats_blank_filters_as_no_filter(self):
        saved = history.append(entry(project='Tether'))
        self.assertEqual(self.request(history.PATH + '?q=&channel=&failed=&project=&before=',
                                      headers=self.browser, method='GET'),
                         (200, {'entries': self.tokened(saved), 'next': None}))

    def test_browser_requests_facets_separately_from_the_filtered_page(self):
        self.now.return_value = stamp(2026, 10)
        oldest = history.append(entry('oct-beta', project='beta', result={'status': 'refused'}))
        history.append(entry('oct-zulu', project='Zulu'))
        self.now.return_value = stamp(2026, 11)
        history.append(entry('nov-alpha', project='alpha', channel='dictation'))
        history.append(entry('nov-beta', project='beta', text='Run the tests.'))
        history.append(entry('nov-empty', project=''))
        newest = history.append(entry('nov-other'))
        with (self.directory / 'history-2026-10.jsonl').open('ab') as file:
            file.write(b'corrupt\n')
        query = '?q=build&channel=typed&failed=1&project=beta&before=' + str(newest['time']) + ':nov-other'
        page = {'entries': self.tokened(oldest), 'next': None}
        summary = {'total': 6, 'oldest': oldest['time'], 'newest': newest['time'], 'unreadable': 1,
                   'projects': [{'name': 'alpha', 'count': 1}, {'name': 'beta', 'count': 2},
                                {'name': 'Zulu', 'count': 1}]}
        for flag in ('', '&facets=0', '&facets=1'):
            with self.subTest(flag=flag), self.assertLogs(history.LOG, level='WARNING'):
                expected = dict(page, facets=summary) if flag == '&facets=1' else page
                self.assertEqual(self.request(history.PATH + query + flag, headers=self.browser, method='GET'),
                                 (200, expected))

    def read_with_append_after_first_hold(self, query):
        reading = history._reading
        appended = False

        @contextmanager
        def append_after_read():
            nonlocal appended
            with reading() as directory:
                yield directory
            if not appended:
                appended = True
                history.append(entry('appended-during-get'))

        with patch.object(history, '_reading', append_after_read):
            status, answer = self.request(history.PATH + query, headers=self.browser, method='GET')
        self.assertEqual(status, 200)
        self.assertTrue(appended, 'The fixture must append after the first read hold')
        return answer

    def test_browser_list_and_facets_share_the_empty_store_snapshot(self):
        answer = self.read_with_append_after_first_hold('?facets=1')
        self.assertEqual(answer['entries'], [])
        self.assertEqual(len(answer['entries']), answer['facets']['total'],
                         'The facets saw an append after the list read')

    def test_browser_filtered_list_and_facets_share_the_store_snapshot(self):
        history.append(entry('already-saved'))
        answer = self.read_with_append_after_first_hold('?q=calendar&facets=1')
        self.assertEqual(answer['entries'], [])
        self.assertEqual(answer['facets']['total'], 1, 'The facets saw an append after the filtered list read')

    def test_browser_list_and_facets_leave_missing_and_existing_stores_unchanged(self):
        config = self.root / 'read-only'
        config.mkdir()
        directory = config / 'command'
        facets = {'total': 0, 'unreadable': 0, 'projects': [], 'oldest': None, 'newest': None}
        url = history.PATH + '?facets=1'
        with patch.object(paths, 'CONFIG', config):
            for query in ('', '&q=build'):
                with self.subTest(store='missing', query=query):
                    self.assertEqual(self.request(url + query, headers=self.browser, method='GET'),
                                     (200, {'entries': [], 'next': None, 'facets': facets}))
                    self.assertFalse(directory.exists())

            directory.mkdir()
            directory.chmod(0o750)
            saved = entry(time=self.now.return_value)
            raw = json.dumps(saved).encode() + b'\n'
            month = directory / 'history-2026-11.jsonl'
            month.write_bytes(raw)
            facets = dict(facets, total=1, oldest=saved['time'], newest=saved['time'])
            row = dict(saved, token=history.line_token(raw))
            for query, rows in (('', [row]), ('&q=bank', [])):
                with self.subTest(store='existing', query=query):
                    self.assertEqual(self.request(url + query, headers=self.browser, method='GET'),
                                     (200, {'entries': rows, 'next': None, 'facets': facets}))
                    self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o750)
                    self.assertEqual(self.snapshot(directory), {month.name: raw})

    def test_browser_delete_accepts_each_operation_and_rejects_mixed_or_malformed_operations(self):
        history.append(entry(project='Tether'))
        time = self.now.return_value
        days = {'from': '2026-11-01', 'to': '2026-11-01', 'zone': 'UTC'}
        for payload in ({'ids': ['entry-000'] * 501}, {'ids': ['bad']}, {'ids': 'entry-000'},
                        {'from': time, 'to': time}, {'from': days['from'], 'to': days['to']},
                        days | {'from': True}, days | {'from': '2026-11-02'},
                        dict(days, to='2026-11-31'), dict(days, zone='Unknown/Zone'), dict(days, all=True),
                        {'project': ['Tether']},
                        {'keyword': ' '}, {'all': False}, {'all': 1}, {'all': True, 'keyword': 'build'}, {}):
            with self.subTest(payload=payload):
                expected = (400, {'error': 'Invalid history delete.'})
                self.assertEqual(self.request(history.DELETE_PATH, dict(payload, confirm='0' * 64), self.browser),
                                 expected)
                self.assertEqual(self.request(history.COUNT_PATH, payload, self.browser), expected)
        for payload in ({'ids': ['entry-000']}, days, {'project': 'Tether'},
                        {'keyword': 'BUILD'}, {'all': True}):
            with self.subTest(kind=tuple(payload)):
                history.append(entry(project='Tether'))
                status, answer = self.request(history.DELETE_PATH, self.confirmed(payload), self.browser)
                self.assertEqual((status, answer['removed']), (200, 1))
                self.assertEqual(history.search()['entries'], [])

    def test_browser_count_matches_each_delete_without_changing_files(self):
        self.now.return_value = stamp(2026, 10)
        history.append(entry('range-001'))
        self.now.return_value = stamp(2026, 11)
        history.append(entry('range-002'))
        self.now.return_value = stamp(2026, 11, 2)
        history.append(entry('remove-id'))
        history.append(entry('project-A', project='A'))
        history.append(entry('project-a', project='a'))
        history.append(entry('keyword-1', text='Alpha'))
        history.append(entry('keyword-2', route={'task': 'ALPHA'}))

        days = {'from': '2026-10-01', 'to': '2026-11-01', 'zone': 'UTC'}
        for payload, expected in (({'ids': []}, 0), ({'ids': ['remove-id', 'unmatched', 'remove-id']}, 1),
                                  (days, 2), ({'project': 'A'}, 1),
                                  ({'keyword': ' alpha '}, 2), ({'all': True}, 1)):
            with self.subTest(payload=payload):
                before = self.snapshot(self.directory)
                with patch.object(history, 'NamedTemporaryFile', side_effect=AssertionError('count wrote a file')):
                    status, count = self.request(history.COUNT_PATH, payload, self.browser)
                self.assertEqual(status, 200)
                self.assertRegex(count['confirm'], r'^[0-9a-f]{64}$')
                self.assertEqual(count, {'matches': expected, 'unreadable': 0, 'confirm': count['confirm']})
                self.assertEqual(self.snapshot(self.directory), before)
                status, answer = self.request(history.DELETE_PATH, dict(payload, confirm=count['confirm']), self.browser)
                self.assertEqual((status, answer['removed']), (200, count['matches']))

    def test_browser_days_follow_each_local_date_when_clocks_go_back_across_midnight(self):
        for place, hour, minute in (('St_Johns', 2, 30), ('Goose_Bay', 3, 0)):
            with self.subTest(place=place), patch.object(paths, 'CONFIG', self.root / place):
                first_midnight = int(datetime(2009, 11, 1, hour, minute, tzinfo=timezone.utc).timestamp()) * 1000
                # Local Oct 31 23:30, Nov 1 00:00, Oct 31 23:30 again, Nov 1 00:00 again.
                for offset, name in ((-30, 'oct-first'), (0, 'nov-first'), (30, 'oct-repeat'), (60, 'nov-repeat')):
                    self.now.return_value = first_midnight + offset * 60_000
                    history.append(entry(name))
                days = {'from': '2009-11-01', 'to': '2009-11-01', 'zone': f'America/{place}'}
                status, count = self.request(history.COUNT_PATH, days, self.browser)
                self.assertEqual((status, count['matches'], count['unreadable']), (200, 2, 0))
                status, answer = self.request(history.DELETE_PATH, dict(days, confirm=count['confirm']), self.browser)
                self.assertEqual((status, answer['removed']), (200, count['matches']))
                self.assertEqual([row['id'] for row in history.search()['entries']], ['oct-repeat', 'oct-first'])

    def test_confirmed_deletes_clear_interrupted_staging_files(self):
        for name, scope, count_expected in (('everything', {'all': True}, 2), ('selective', {'project': 'Studio'}, 1)):
            with self.subTest(scope=scope), patch.object(paths, 'CONFIG', self.root / name):
                history.append(entry('studio-1', project='Studio'))
                kept = history.append(entry('home-001', project='Home'))
                directory = paths.CONFIG / 'command'
                month = directory / 'history-2026-11.jsonl'
                original = month.read_bytes()
                leftovers = [directory / name for name in ('.staging-A9_x.jsonl', 'tmpa1_b2c3d')]
                for leftover in leftovers:
                    leftover.write_bytes(original)
                other = directory / '.staging-A9_x.jsonl.bak'
                other.write_bytes(b'keep this file')

                status, count = self.request(history.COUNT_PATH, scope, self.browser)
                self.assertEqual((status, count['matches']), (200, count_expected))
                self.assertEqual(month.read_bytes(), original)
                cleaned = []
                unlink = os.unlink

                def check_staging_cleanup(path, *args, **kwargs):
                    candidate = Path(path)
                    if candidate in leftovers:
                        self.assertTrue(month.exists(), 'The month was removed before staging cleanup')
                        self.assertEqual(month.read_bytes(), original, 'The month changed before staging cleanup')
                        with (directory / '.lock').open('rb') as contender:
                            with self.assertRaises(BlockingIOError, msg='Staging cleanup ran without the store lock'):
                                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        cleaned.append(candidate)
                    return unlink(path, *args, **kwargs)

                with (patch.object(history.os, 'unlink', side_effect=check_staging_cleanup),
                      patch.object(history.os, 'remove', side_effect=check_staging_cleanup)):
                    status, _ = self.request(history.DELETE_PATH, dict(scope, confirm=count['confirm']), self.browser)
                self.assertEqual(status, 200)
                self.assertEqual(history.search()['entries'], [] if scope.get('all') else [kept])
                self.assertEqual(other.read_bytes(), b'keep this file')
                self.assertEqual([path.name for path in leftovers if path.exists()], [],
                                 'An interrupted delete left staging files in the store')
                self.assertCountEqual(cleaned, leftovers)

    def test_selective_delete_uses_a_named_staging_file_in_the_store(self):
        history.append(entry('studio-1', project='Studio'))
        history.append(entry('home-001', project='Home'))
        payload = self.confirmed({'project': 'Studio'})

        with patch.object(history.os, 'replace', wraps=os.replace) as replace:
            status, _ = self.request(history.DELETE_PATH, payload, self.browser)

        self.assertEqual(status, 200)
        replace.assert_called_once()
        staged = Path(replace.call_args.args[0])
        self.assertEqual(staged.parent, self.directory)
        self.assertRegex(staged.name, r'^\.staging-[A-Za-z0-9_]+\.jsonl$')

    def test_delete_failure_on_second_month_reports_the_entries_already_deleted(self):
        scope = {'project': 'Studio'}
        replace_file = os.replace
        for caller in ('store', 'route'):
            with self.subTest(caller=caller), patch.object(paths, 'CONFIG', self.root / caller):
                directory = paths.CONFIG / 'command'
                self.append_two_months()
                before = self.snapshot(directory)
                payload = self.confirmed(scope)

                def fail_second_replace(source, destination):
                    if replace.call_count == 2:
                        raise OSError('Could not replace the second month')
                    return replace_file(source, destination)

                with patch.object(history.os, 'replace', side_effect=fail_second_replace) as replace:
                    if caller == 'store':
                        with self.assertRaises(history.Partial) as failure:
                            history._delete(history._project_selector('Studio'), confirm=payload['confirm'])
                        self.assertEqual(failure.exception.removed, 2)
                    else:
                        status, answer = self.request(history.DELETE_PATH, payload, self.browser)
                        self.assertEqual((status, answer['removed'], answer['error']),
                                         (503, 2, '2 entries were deleted before an error. '
                                                  'Check what is left, then try again.'))
                self.assertEqual([call.args[1].name for call in replace.call_args_list],
                                 ['history-2026-11.jsonl', 'history-2026-10.jsonl'])
                after = self.snapshot(directory)
                self.assertEqual(after.keys(), before.keys())
                self.assertEqual(after['history-2026-10.jsonl'], before['history-2026-10.jsonl'])
                self.assertCountEqual([row['id'] for row in history.search()['entries']],
                                      ['keep-011', 'keep-010', 'delete-10-0'])

    def test_everything_partial_failure_counts_entries_and_unreadable_lines_removed(self):
        self.now.return_value = stamp(2026, 10)
        history.append(entry('oct-kept'))
        failed_month = self.directory / 'history-2026-10.jsonl'
        with failed_month.open('ab') as file:
            file.write(b'kept unreadable line\n')
        original = failed_month.read_bytes()
        self.now.return_value = stamp(2026, 11)
        history.append(entry('nov-removed'))
        removed_month = self.directory / 'history-2026-11.jsonl'
        with removed_month.open('ab') as file:
            file.write(b'broken\n{"id":\n')
        unlink = os.unlink

        def fail_second_month(path, *args, **kwargs):
            if Path(path) == failed_month:
                raise OSError('Could not remove the second month')
            return unlink(path, *args, **kwargs)

        with self.assertLogs(history.LOG, level='WARNING'):
            payload = self.confirmed({'all': True})
            with patch.object(history.os, 'unlink', side_effect=fail_second_month):
                status, answer = self.request(history.DELETE_PATH, payload, self.browser)

        self.assertEqual(status, 503)
        self.assertFalse(removed_month.exists())
        self.assertEqual(failed_month.read_bytes(), original)
        self.assertIsInstance(answer.get('error'), str)
        self.assertEqual(answer, {'error': answer['error'], 'removed': 1, 'unreadable': 2})

    def test_cleanup_failure_after_delete_keeps_success_and_next_delete_cleans_up(self):
        self.now.return_value = stamp(2026, 10)
        history.append(entry('oct-kept'))
        self.now.return_value = stamp(2026, 11)
        # The whole month goes, so its staging copy stays unused and only cleanup touches it.
        history.append(entry('nov-removed', project='Studio'))
        month = self.directory / 'history-2026-11.jsonl'
        original = month.read_bytes()
        scope = {'project': 'Studio'}
        payload = self.confirmed(scope)
        temp_file = history.NamedTemporaryFile
        unlink = os.unlink
        blocked = []

        def use_staging_name(*args, **kwargs):
            # Also exercise cleanup on versions that still use the default temp names.
            kwargs.setdefault('prefix', '.staging-')
            kwargs.setdefault('suffix', '.jsonl')
            return temp_file(*args, **kwargs)

        def fail_staging_cleanup(path, *args, **kwargs):
            candidate = Path(path)
            if candidate.parent == self.directory and candidate.name.startswith('.staging-'):
                self.assertFalse(month.exists() and month.read_bytes() == original,
                                 'Cleanup failed before the month changed')
                blocked.append(candidate)
                raise OSError('Could not remove the leftover staging file')
            return unlink(path, *args, **kwargs)

        with (patch.object(history, 'NamedTemporaryFile', side_effect=use_staging_name),
              patch.object(history.os, 'unlink', side_effect=fail_staging_cleanup)):
            answer = self.request(history.DELETE_PATH, payload, self.browser)

        self.assertTrue(blocked, 'The delete did not attempt to clean up a staging file')
        self.assertTrue(all(path.exists() for path in blocked))
        self.assertEqual([row['id'] for row in history.search()['entries']], ['oct-kept'])
        with self.subTest(delete='cleanup failed'):
            self.assertEqual(answer, (200, {'removed': 1, 'unreadable': 0}))
        with self.subTest(delete='next confirmed delete'):
            status, answer = self.request(history.DELETE_PATH, self.confirmed({'all': True}), self.browser)
            self.assertEqual((status, answer['removed']), (200, 1))
            self.assertEqual([path.name for path in blocked if path.exists()], [],
                             'The next delete left the staging file in the store')

    def test_delete_failure_writing_second_temp_file_changes_nothing(self):
        self.append_two_months()
        payload = self.confirmed({'project': 'Studio'})
        before = self.snapshot(self.directory)
        temp_file = history.NamedTemporaryFile
        fail_write = Mock(side_effect=OSError('Could not write the second temp file'))

        def fail_second_write(*args, **kwargs):
            output = temp_file(*args, **kwargs)
            if create_temp.call_count == 2:
                output.write = fail_write
            return output

        with (patch.object(history, 'NamedTemporaryFile', side_effect=fail_second_write) as create_temp,
              patch.object(history.os, 'replace', wraps=os.replace) as replace):
            self.assertEqual(self.request(history.DELETE_PATH, payload, self.browser),
                             (503, {'error': 'Command history is unavailable.'}))
        fail_write.assert_called_once()
        replace.assert_not_called()
        self.assertEqual(self.snapshot(self.directory), before)

    def test_browser_delete_rejects_old_token_after_an_identical_save(self):
        body = entry()
        first = history.append(body)
        payload = self.confirmed({'entries': [{'id': first['id'], 'time': first['time']}]})
        status, answer = self.request(history.DELETE_PATH, payload, self.browser)
        self.assertEqual((status, answer['removed']), (200, 1))
        second = history.append(body)
        self.assertNotEqual(first['rev'], second['rev'])
        self.assertEqual(first | {'rev': second['rev']}, second)
        self.assertEqual(self.request(history.DELETE_PATH, payload, self.browser),
                         (409, {'error': 'The history changed. Check the count and delete again.', 'matches': 1}))
        self.assertEqual(history.search()['entries'], [second])

    def test_everything_token_changes_when_an_unreadable_line_is_added(self):
        saved = history.append(entry())
        status, seen = self.request(history.COUNT_PATH, {'all': True}, self.browser)
        self.assertEqual((status, seen['matches'], seen['unreadable']), (200, 1, 0))
        selective = {'ids': [saved['id']]}
        self.assertEqual(self.confirmed(selective)['confirm'], seen['confirm'])
        month = self.directory / 'history-2026-11.jsonl'
        with month.open('ab') as file:
            file.write(b'{"id":')
        before = self.snapshot(self.directory)
        with self.assertLogs(history.LOG, level='WARNING'):
            status, updated = self.request(history.COUNT_PATH, {'all': True}, self.browser)
            self.assertEqual((status, updated['matches'], updated['unreadable']), (200, 1, 1))
            self.assertNotEqual(updated['confirm'], seen['confirm'])
            self.assertEqual(self.request(history.DELETE_PATH, {'all': True, 'confirm': seen['confirm']},
                                          self.browser)[0], 409)
            self.assertEqual(self.request(history.COUNT_PATH, selective, self.browser), (200, seen))
        self.assertEqual(self.snapshot(self.directory), before)

    def test_everything_can_remove_a_store_with_only_an_unreadable_line(self):
        month = self.directory / 'history-2026-11.jsonl'
        month.write_bytes(b'{"id":')
        with self.assertLogs(history.LOG, level='WARNING'):
            self.assertEqual(self.request(history.PATH + '?facets=1', headers=self.browser, method='GET'),
                             (200, {'entries': [], 'next': None, 'facets': {'total': 0, 'unreadable': 1,
                                     'projects': [], 'oldest': None, 'newest': None}}))
            status, count = self.request(history.COUNT_PATH, {'all': True}, self.browser)
            self.assertEqual((status, count['matches'], count['unreadable']), (200, 0, 1))
            status, answer = self.request(history.DELETE_PATH, dict(all=True, confirm=count['confirm']), self.browser)
            self.assertEqual((status, answer['removed']), (200, 0))
        self.assertFalse(month.exists())

    def test_facets_and_everything_count_ignore_leftovers(self):
        history.append(entry('studio-1', project='Studio'))
        everything = {'all': True}
        confirm = self.confirmed(everything)['confirm']
        self.write_leftovers('tmpab12cd34', '.staging-a1_b2.jsonl')

        with self.subTest(check='facets'):
            status, answer = self.request(history.PATH + '?facets=1', headers=self.browser, method='GET')
            self.assertEqual((status, answer['facets']['total'], answer['facets']['unreadable']), (200, 1, 0))
        with self.subTest(check='count'):
            status, count = self.request(history.COUNT_PATH, everything, self.browser)
            self.assertEqual((status, count['matches'], count['unreadable']), (200, 1, 0))
        with self.subTest(check='confirmation'):
            self.assertEqual(self.confirmed(everything)['confirm'], confirm,
                             'Leftovers changed the Everything confirmation')

    def test_everything_confirmation_survives_a_new_leftover(self):
        history.append(entry('studio-1', project='Studio'))
        payload = self.confirmed({'all': True})
        leftovers = self.write_leftovers('.staging-new.jsonl')

        self.assertEqual(self.request(history.DELETE_PATH, payload, self.browser),
                         (200, {'removed': 1, 'unreadable': 0}))
        self.assertFalse(leftovers[0].exists())

    def test_selective_deletes_report_only_month_entries(self):
        for selector in ('entries', 'project'):
            with self.subTest(selector=selector), patch.object(paths, 'CONFIG', self.root / selector):
                studio = history.append(entry('studio-1', project='Studio'))
                scope = ({'entries': [{'id': studio['id'], 'time': studio['time']}]}
                         if selector == 'entries' else {'project': 'Studio'})
                leftovers = self.write_leftovers('tmpab12cd34', '.staging-a1_b2.jsonl')
                before = self.request(history.PATH + '?facets=1', headers=self.browser, method='GET')
                payload = self.confirmed(scope)

                self.assertEqual(self.request(history.DELETE_PATH, payload, self.browser),
                                 (200, {'removed': 1, 'unreadable': 0}))
                self.assertFalse(any(path.exists() for path in leftovers))
                status, after = self.request(history.PATH + '?facets=1', headers=self.browser, method='GET')
                self.assertEqual((status, after['facets']['total'], after['facets']['unreadable']), (200, 0, 0))
                self.assertEqual((before[0], before[1]['facets']['total'], before[1]['facets']['unreadable']),
                                 (200, 1, 0), 'Leftovers appeared in facets before the selective delete')

    def test_delete_stops_before_any_change_when_a_leftover_cannot_be_removed(self):
        # No delete may answer success while a copy with private words stays: the list could then look empty with
        # nothing left to delete. Each delete stops before any month file changes, and a retry finishes.
        for selector in ('all', 'entries', 'project'):
            with self.subTest(selector=selector), patch.object(paths, 'CONFIG', self.root / selector):
                studio = history.append(entry('studio-1', project='Studio'))
                scope = {'all': {'all': True},
                         'entries': {'entries': [{'id': studio['id'], 'time': studio['time']}]},
                         'project': {'project': 'Studio'}}[selector]
                leftovers = self.write_leftovers('.staging-a.jsonl', '.staging-b.jsonl', 'tmpab12cd34')
                payload = self.confirmed(scope)
                attempts = []
                unlink = os.unlink

                def fail_second_leftover(path, *args, **kwargs):
                    if Path(path) in leftovers:
                        attempts.append(Path(path))
                        if len(attempts) == 2:
                            raise OSError('Could not remove the second leftover staging file')
                    return unlink(path, *args, **kwargs)

                with patch.object(history.os, 'unlink', side_effect=fail_second_leftover):
                    status, answer = self.request(history.DELETE_PATH, payload, self.browser)
                self.assertEqual(status, 503)
                self.assertIn('nothing was deleted', answer['error'])
                self.assertNotIn('removed', answer)
                self.assertTrue(attempts[1].exists(), 'The leftover that could not be removed is gone')
                self.assertEqual(history.facets()['total'], 1, 'The delete changed a month file after the error')
                self.assertEqual(self.request(history.DELETE_PATH, self.confirmed(scope), self.browser),
                                 (200, {'removed': 1, 'unreadable': 0}))
                directory = paths.CONFIG / 'command'
                self.assertEqual([path.name for path in directory.iterdir()
                                  if history.STAGING.fullmatch(path.name)], [],
                                 'A delete answered 200 while a staging copy stayed')

    def test_browser_delete_counts_unreadable_lines_only_for_everything(self):
        history.append(entry('studio-1', project='Studio'))
        history.append(entry('home-001', project='Home'))
        month = self.directory / 'history-2026-11.jsonl'
        damaged = b'broken\n{"id":\n'
        with month.open('ab') as file:
            file.write(damaged)

        with self.assertLogs(history.LOG, level='WARNING'):
            selected = self.request(history.DELETE_PATH, self.confirmed({'project': 'Studio'}), self.browser)
            self.assertTrue(month.read_bytes().endswith(damaged))
            self.assertEqual(history.facets()['unreadable'], 2)
            everything = self.request(history.DELETE_PATH, self.confirmed({'all': True}), self.browser)
        self.assertFalse(month.exists())
        self.assertEqual((selected, everything),
                         ((200, {'removed': 1, 'unreadable': 0}), (200, {'removed': 1, 'unreadable': 2})))

    def test_browser_list_and_facets_treat_out_of_range_times_as_unreadable(self):
        latest = 253402214400000
        month = self.directory / 'history-2026-11.jsonl'
        records = [entry(name, time=time) for name, time in (
            ('too-early', -1), ('min-time', 0), ('max-time', latest), ('too-late', latest + 1),
        )]
        month.write_text(''.join(json.dumps(record) + '\n' for record in records), encoding='utf-8')

        status, answer = self.request(history.PATH + '?facets=1', headers=self.browser, method='GET')

        self.assertEqual(status, 200)
        self.assertEqual(([row['id'] for row in answer['entries']], answer['facets']['unreadable']),
                         (['max-time', 'min-time'], 2))

    def test_browser_days_count_skips_an_out_of_range_time(self):
        history.append(entry('valid-day'))
        month = self.directory / 'history-2026-11.jsonl'
        with month.open('ab') as file:
            file.write((json.dumps(entry('too-late', time=253402300800000)) + '\n').encode())

        days = {'from': '2026-11-01', 'to': '2026-11-01', 'zone': 'Europe/Paris'}
        status, answer = self.request(history.COUNT_PATH, days, self.browser)

        self.assertEqual(status, 200, answer)
        self.assertEqual((answer['matches'], answer['unreadable']), (1, 0))

    def test_browser_delete_needs_the_confirmation_token_and_refuses_changed_records(self):
        history.append(entry('studio-1', project='Studio'))
        for confirm in (None, True, 1, 'abc', 'A' * 64, '0' * 63):
            with self.subTest(confirm=confirm):
                body = {'project': 'Studio'} if confirm is None else {'project': 'Studio', 'confirm': confirm}
                self.assertEqual(self.request(history.DELETE_PATH, body, self.browser)[0], 400)
        seen = self.request(history.COUNT_PATH, {'project': 'Studio'}, self.browser)[1]
        self.assertEqual(seen['matches'], 1)
        self.assertEqual(self.request(history.COUNT_PATH, {'project': 'Studio', 'confirm': seen['confirm']},
                                      self.browser)[0], 400)
        history.append(entry('studio-2', project='Studio'))
        self.assertEqual(self.request(history.DELETE_PATH, {'project': 'Studio', 'confirm': seen['confirm']}, self.browser),
                         (409, {'error': 'The history changed. Check the count and delete again.', 'matches': 2}))
        self.assertEqual(len(history.search()['entries']), 2)
        status, answer = self.request(history.DELETE_PATH, self.confirmed({'project': 'Studio'}), self.browser)
        self.assertEqual((status, answer['removed']), (200, 2))
        for payload in ({'entries': 'x'}, {'entries': [{'id': 'studio-1'}]}, {'entries': [{'id': 'bad', 'time': 1}]},
                        {'entries': [{'id': 'studio-1', 'time': True}]}, {'entries': [{'id': 'studio-1', 'time': 1, 'x': 1}]},
                        {'entries': [{'id': 'studio-1', 'time': 1}] * 501}):
            with self.subTest(payload=str(payload)[:40]):
                self.assertEqual(self.request(history.COUNT_PATH, payload, self.browser)[0], 400)

    def test_browser_count_and_delete_report_storage_errors(self):
        history.append(entry())
        with patch.object(history, '_lines', side_effect=OSError):
            for path, body in ((history.COUNT_PATH, {'all': True}), (history.DELETE_PATH, {'all': True, 'confirm': '0' * 64})):
                self.assertEqual(self.request(path, body, self.browser),
                                 (503, {'error': 'Command history is unavailable.'}))

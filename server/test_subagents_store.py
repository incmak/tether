"""Exercise the subagents disk cache with temporary transcripts and stores."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from contextlib import closing
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import stat
import threading
import unittest
from unittest.mock import Mock, patch
import zlib

import server
import subagents
import subagents_store as store
import test_subagents as fixtures


class SubagentStoreTests(unittest.TestCase):
    stamp = fixtures.ProcessTasksTests.stamp
    record = fixtures.ProcessTasksTests.record
    write = fixtures.ProcessTasksTests.write
    agent = fixtures.ProcessTasksTests.agent
    notification = fixtures.ProcessTasksTests.notification
    task_start = fixtures.ProcessTasksTests.task_start
    output = fixtures.ProcessTasksTests.output
    shell_completion = fixtures.ProcessTasksTests.shell_completion

    def setUp(self):
        fixtures.ProcessTasksTests.setUp(self)
        self.first.unlink()
        self.db_path = self.root / 'index.sqlite3'
        self.enterContext(patch.object(subagents, '_store', None))
        self.addCleanup(self.close_store)
        self.enterContext(patch.object(subagents.procinfo, 'fd_targets', return_value=[(3, str(self.tasks))]))
        self.enterContext(patch.object(subagents.task_process, 'holds', return_value=None))

    def close_store(self):
        if subagents._store is not None:
            subagents._store.close()
            subagents._store = None

    def enable(self):
        subagents.enable_store(self.db_path)
        self.assertIsNotNone(subagents._store)
        self.assertTrue(subagents.flush())

    def restart(self):
        self.close_store()
        subagents._cache.clear()
        self.enable()

    def sql(self, query, args=()):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            return db.execute(query, args).fetchall()

    def append(self, *records):
        with self.main.open('a') as stream:
            for record in records:
                stream.write(json.dumps(record) + '\n')

    def large_transcript(self):
        self.append({'type': 'custom-title', 'customTitle': 'Saved title'},
                    *self.task_start('shell01'))
        self.output('shell01')
        padding = json.dumps({'type': 'system', 'ignored': 'x' * 1024}) + '\n'
        with self.main.open('a') as stream:
            stream.write(padding * (store.PERSIST_STEP // 1024))

    def route(self):
        request = Mock()
        request.makefile.return_value = BytesIO(b'GET /mobile/api/subagents?session=%2512 HTTP/1.0\r\nHost: localhost\r\n\r\n')
        with patch.object(server, 'choose', return_value=self.config), \
                patch.object(server.auth, 'signed_in', return_value=True), patch.object(server.Handler, 'log_message'):
            server.Handler(request, ('127.0.0.1', 0), None)
        wire = b''.join(write.args[0] for write in request.sendall.call_args_list)
        headers, _, body = wire.partition(b'\r\n\r\n')
        self.assertTrue(headers.startswith(b'HTTP/1.0 200 '), wire)
        return json.loads(body)

    def cache_main(self):
        return subagents._cached(self.main, subagents._main, incremental=True,
                                 span=subagents._main_span, persist='main')[0]

    def test_codecs_round_trip_fixture_scans(self):
        self.append(self.record('assistant', 'with usage', model='claude', usage={'input_tokens': 12}),
                    self.record('user', self.notification('shell01', 'failed')),
                    self.shell_completion('shell01', as_user=True),
                    self.record('user', f'see {self.tasks}/shell01.output'),
                    {'type': 'custom-title', 'customTitle': 'Fixture title'})
        with self.main.open('ab') as stream:
            for fixture in (fixtures.CLAUDE_332_TASK_RECORDS / 'task-stop.jsonl',
                            fixtures.CLAUDE_332_TASK_RECORDS / 'user-stop-shell.jsonl',
                            fixtures.CLAUDE_337_TASK_RECORDS / 'x-in-tasks.jsonl'):
                stream.write(fixture.read_bytes())
        tasks = subagents._task_scan(self.main, root=str(self.tmp))
        main = subagents._main(self.main)
        for field in ('starts', 'calls', 'stop_calls', 'shell_stops', 'notifications', 'completion_notices', 'refs'):
            self.assertTrue(tasks[field], field)
        self.assertEqual((main['model'], main['context'], main['title']), ('claude', 12, 'Fixture title'))
        self.assertIn('shell02', main['_notifications'])
        for kind, result in (('main', main), ('tasks', tasks)):
            self.assertEqual(store.decode(kind, store.encode(kind, result)), result)
            payload = json.loads(zlib.decompress(store.encode(kind, result)))
            payload['context' if kind == 'main' else 'refs'] = True
            with self.assertRaises(ValueError):
                store.decode(kind, zlib.compress(json.dumps(payload).encode()))

    def test_parse_codec_rejects_bad_rows(self):
        value = subagents._parse(self.agent())
        payload = json.loads(zlib.decompress(store.encode('parse', value)))
        self.assertEqual(store.decode('parse', store.encode('parse', value)), value)
        for fields in (
            {'_offset': True}, {'_offset': -1}, {'tokens': True}, {'model': 123},
            {'started': []}, {'ended': True}, {'prompt': {}}, {'report': []},
            {'tools': -1}, {'_has_prompt': 1}, {'_assistant': 0}, {'steps_cut': 1},
            {'tool_ids': [1]}, {'_results': {'read-1': True}}, {'_results': {'read-1': {'is_error': False, 'note': 1}}}, {'extra': None},
            {'steps': [{'kind': 'text', 'text': 1}]},
            {'steps': [{'kind': 'text', 'text': ''}] * 401},
            {'steps': [dict(payload['steps'][1], is_error=0)]},
            {'steps': [dict(payload['steps'][1], description=None)]},
            {'steps': [dict(payload['steps'][1], note=1)]},
        ):
            with self.subTest(fields=list(fields)):
                invalid = zlib.compress(json.dumps(dict(payload, **fields)).encode())
                with self.assertRaises(ValueError):
                    store.decode('parse', invalid)

    def test_route_reuses_stored_parse_and_reads_only_from_the_saved_offset_on_append(self):
        path = self.agent(records=[
            self.record('user', 'Saved prompt'),
            self.record('assistant', [{'type': 'tool_use', 'id': 'read-1', 'name': 'Read'}], model='before'),
        ])
        notice = (json.dumps(self.record('user', [
            {'type': 'tool_result', 'tool_use_id': 'read-1', 'content': 'Done'},
        ])) + '\n').encode()
        padding = (json.dumps({'type': 'system', 'ignored': 'x' * 1024}) + '\n').encode()
        with path.open('ab') as stream:
            stream.write(padding * (store.PERSIST_STEP // 1024))
            offset = stream.tell()
            stream.write(notice[:30])
        self.enable()
        before = self.route()
        value = subagents._cache[str(path)][1]
        self.assertTrue(subagents.flush())
        self.assertEqual(self.sql('SELECT key, offset, size FROM scans WHERE key = ?', (f'parse\0\0{path}',)),
                         [(f'parse\0\0{path}', offset, offset + 30)])

        self.restart()
        with patch.object(subagents, '_parse', wraps=subagents._parse) as parse:
            self.assertEqual(self.route(), before)
        parse.assert_not_called()
        self.assertEqual(subagents._cache[str(path)][1], value)

        self.restart()
        with path.open('ab') as stream:
            stream.write(notice[30:])
            stream.write((json.dumps(self.record('assistant', 'New report', model='after')) + '\n').encode())
        original = Path.open
        parse = subagents._parse
        opens = []

        def open_path(log, *args, **kwargs):
            stream = original(log, *args, **kwargs)
            if log != path:
                return stream
            wrapped = Mock(wraps=stream)
            wrapped.__enter__ = Mock(return_value=wrapped)
            wrapped.__exit__ = Mock(side_effect=stream.__exit__)
            opens.append(wrapped)
            return wrapped

        def read(log, previous):
            with patch.object(Path, 'open', open_path):
                return parse(log, previous)

        with patch.object(subagents, '_parse', read):
            agent, = self.route()['agents']
        self.assertEqual(agent['model'], 'after')
        self.assertEqual(len(opens), 1)
        self.assertEqual(opens[0].seek.call_args.args, (offset,))
        self.assertEqual(subagents._cache[str(path)][1], subagents._parse(path))

    def test_restart_resumes_both_route_scans_at_saved_offset(self):
        self.large_transcript()
        self.enable()
        offset = self.main.stat().st_size
        notice = (json.dumps(self.shell_completion('shell01')) + '\n').encode()
        with self.main.open('ab') as stream:
            stream.write(notice[:30])
        self.assertEqual(self.route()['tasks'][0]['state'], 'running')
        self.assertTrue(subagents.flush())
        self.assertCountEqual(self.sql('SELECT key, offset, size FROM scans'), [
            (f'main\0\0{self.main}', offset, offset + 30),
            (f'tasks\0{self.tmp}\0{self.main}', offset, offset + 30),
        ])
        self.restart()
        with self.main.open('ab') as stream:
            stream.write(notice[30:])
        self.append(self.record('assistant', 'new usage', model='new-model', usage={'output_tokens': 27}))
        opens = []
        original = Path.open

        def open_path(path, *args, **kwargs):
            stream = original(path, *args, **kwargs)
            if path != self.main:
                return stream
            wrapped = Mock(wraps=stream)
            wrapped.__enter__ = Mock(return_value=wrapped)
            wrapped.__exit__ = Mock(side_effect=stream.__exit__)
            opens.append(wrapped)
            return wrapped

        with patch.object(Path, 'open', open_path):
            resumed = self.route()
        self.assertEqual(len(opens), 2)
        for stream in opens:
            self.assertEqual(stream.seek.call_args.args, (offset,))
        self.assertEqual(resumed['main'], {'model': 'new-model', 'context': 27, 'title': 'Saved title'})
        self.assertEqual(resumed['tasks'][0]['state'], 'finished')
        self.assertTrue(subagents.flush())
        self.close_store()
        subagents._cache.clear()
        self.assertEqual(resumed, self.route())

    def test_unchanged_scan_skips_transcript_read_and_touches_used(self):
        self.large_transcript()
        self.enable()
        before = self.route()
        self.assertTrue(subagents.flush())
        used = store.time.time() - 100
        self.sql('UPDATE scans SET used = ?', (used,))
        self.restart()
        original = Path.open

        def open_path(path, *args, **kwargs):
            self.assertNotEqual(path, self.main, 'Should use the saved transcript scans')
            return original(path, *args, **kwargs)

        with patch.object(Path, 'open', open_path):
            self.assertEqual(self.route(), before)
        self.assertTrue(subagents.flush())
        self.assertEqual(self.sql('SELECT count(*) FROM scans WHERE used > ?', (used,)), [(2,)])

    def test_cold_replaced_and_shrunken_transcripts_rescan(self):
        for changed in ('inode', 'size'):
            with self.subTest(changed=changed):
                self.large_transcript()
                self.restart()
                self.route()
                self.assertTrue(subagents.flush())
                old = self.main.stat()
                replacement = '{"type":"agent-name","agentName":"Replacement"}\n'
                if changed == 'inode':
                    other = self.main.with_suffix('.new')
                    other.write_text(replacement + '\n' * (old.st_size + 1))
                    other.replace(self.main)
                    self.assertNotEqual(old.st_ino, self.main.stat().st_ino)
                else:
                    self.main.write_text(replacement)
                    self.assertEqual(old.st_ino, self.main.stat().st_ino)
                    self.assertLess(self.main.stat().st_size, old.st_size)
                self.restart()
                with (patch.object(subagents, '_main_span', wraps=subagents._main_span) as main_span,
                      patch.object(subagents, '_task_span', wraps=subagents._task_span) as task_span):
                    result = subagents.listing(self.config, strict=True)
                self.assertEqual(result['main']['title'], 'Replacement')
                self.assertEqual(result['tasks'], [])
                for span in (main_span, task_span):
                    span.assert_called_once_with(self.main, None, self.main.stat().st_size)

    def test_same_size_rewrite_replaces_the_saved_index(self):
        self.large_transcript()
        self.enable()
        self.route()
        self.assertTrue(subagents.flush())
        old = self.main.stat()
        self.main.write_bytes(self.main.read_bytes().replace(b'Saved title', b'Newer title'))
        os.utime(self.main, ns=(old.st_atime_ns, old.st_mtime_ns + 1_000_000_000))
        self.assertEqual(self.main.stat().st_size, old.st_size)
        self.assertEqual(self.route()['main']['title'], 'Newer title')
        self.assertTrue(subagents.flush())
        self.restart()
        self.append(self.record('assistant', 'appended', model='new-model', usage={}))
        self.assertEqual(self.route()['main']['title'], 'Newer title')

    def rewritten(self, title):
        """Rewrite the transcript in place (same inode) with a new title and no tasks, larger than before."""
        old = self.main.stat()
        padding = json.dumps({'type': 'system', 'ignored': 'y' * 1024}) + '\n'
        with self.main.open('w') as stream:
            stream.write(json.dumps({'type': 'custom-title', 'customTitle': title}) + '\n')
            stream.write(padding * (old.st_size // len(padding) + 2))
        self.assertEqual(old.st_ino, self.main.stat().st_ino)
        self.assertGreater(self.main.stat().st_size, old.st_size)

    def test_small_truncation_drops_the_saved_index(self):
        self.large_transcript()
        self.enable()
        self.route()
        self.assertTrue(subagents.flush())
        self.assertEqual(len(self.sql('SELECT key FROM scans')), 2)
        self.main.write_text('{"type":"agent-name","agentName":"Short"}\n')
        self.assertEqual(self.route()['main']['title'], 'Short')
        self.assertTrue(subagents.flush())
        self.assertEqual(self.sql('SELECT key FROM scans'), [])
        self.rewritten('Regrown')
        self.restart()
        result = self.route()
        self.assertEqual(result['main']['title'], 'Regrown')
        self.assertEqual(result['tasks'], [])

    def test_rewrite_while_closed_fails_the_content_check(self):
        self.large_transcript()
        self.enable()
        self.route()
        self.assertTrue(subagents.flush())
        self.close_store()
        subagents._cache.clear()
        self.rewritten('Rewritten')
        self.enable()
        with (patch.object(subagents, '_main_span', wraps=subagents._main_span) as main_span,
              patch.object(subagents, '_task_span', wraps=subagents._task_span) as task_span):
            result = subagents.listing(self.config, strict=True)
        self.assertEqual(result['main']['title'], 'Rewritten')
        self.assertEqual(result['tasks'], [])
        for span in (main_span, task_span):
            span.assert_called_once_with(self.main, None, self.main.stat().st_size)

    def test_prune_holds_the_database_file_to_the_limit(self):
        self.large_transcript()
        self.enable()
        self.route()
        self.assertTrue(subagents.flush())
        key = f'main\0\0{self.main}'
        for number in range(8):  # 8 large old rows for files that exist: 1.6 MB of pages
            path = self.root / f'big{number}.jsonl'
            path.touch()
            self.sql('INSERT INTO scans SELECT ?, version, dev, ino, mtime_ns, size, offset, used - 1, '
                     'randomblob(200000), content FROM scans WHERE key = ?', (f'main\0\0{path}', key))
        self.close_store()
        self.assertGreater(sum(path.stat().st_size for path in self.root.glob('index.sqlite3*')), 1_000_000)
        limit = 64 * 1024
        with patch.object(store, 'MAX_BYTES', limit):
            self.enable()
            self.close_store()
        self.assertLessEqual(sum(path.stat().st_size for path in self.root.glob('index.sqlite3*')), limit)
        # The big rows go first: they are the least recently used.
        self.assertEqual(len(self.sql('SELECT key FROM scans')), 2)

    def test_strict_listing_survives_bad_rows_and_unreadable_database(self):
        self.large_transcript()
        self.enable()
        expected = subagents.listing(self.config, strict=True)
        self.assertTrue(subagents.flush())
        offset = self.main.stat().st_size
        wrong_shape = zlib.compress(json.dumps(
            dict(model=None, context='bad', title=None, _notifications={}, _offset=offset)).encode())
        for update, params in (('data = ?', (b'bad zlib data',)), ('data = ?', (wrong_shape,)),
                               ('version = ?', ('old-format',)), ('offset = size + 1', ())):
            with self.subTest(update=update, params=params):
                self.sql('UPDATE scans SET ' + update, params)
                subagents._cache.clear()
                with (patch.object(subagents, '_main', wraps=subagents._main) as main,
                      patch.object(subagents, '_task_scan', wraps=subagents._task_scan) as scan):
                    self.assertEqual(subagents.listing(self.config, strict=True), expected)
                main.assert_called_once_with(self.main, None)
                scan.assert_called_once_with(self.main, None, root=str(self.tmp))
                self.assertTrue(subagents.flush())
        self.sql('DROP TABLE scans')
        subagents._cache.clear()
        self.assertEqual(subagents.listing(self.config, strict=True), expected)
        self.assertTrue(subagents.flush())
        subagents.enable_store(self.root)  # SQLite cannot open a directory as a database.
        self.assertIsNone(subagents._store)
        subagents._cache.clear()
        self.assertEqual(subagents.listing(self.config, strict=True), expected)

    def test_default_is_memory_only_and_small_files_are_not_saved(self):
        self.large_transcript()
        self.assertIsNone(subagents._store)
        with patch.object(subagents.paths, 'SUBAGENTS_INDEX', self.db_path):
            self.route()
        self.assertFalse(self.db_path.exists())
        self.enable()
        subagents._cache.clear()
        self.main.write_bytes(b'\n' * (store.PERSIST_STEP - 1))
        self.route()
        self.assertTrue(subagents.flush())
        self.assertEqual(self.sql('SELECT key FROM scans'), [])

    def test_offset_threshold_and_private_wal_files(self):
        self.large_transcript()
        self.enable()
        offset = self.cache_main()['_offset']
        self.assertTrue(subagents.flush())
        self.assertEqual(self.sql('PRAGMA journal_mode'), [('wal',)])
        for suffix in ('', '-wal', '-shm'):
            mode = Path(str(self.db_path) + suffix).stat().st_mode
            self.assertEqual(stat.S_IMODE(mode), 0o600)
        for added, expected in ((store.PERSIST_STEP - 1, offset), (1, offset + store.PERSIST_STEP)):
            with self.main.open('ab') as stream:
                stream.write(b' ' * (added - 1) + b'\n')
            self.cache_main()
            self.assertTrue(subagents.flush())
            self.assertEqual(self.sql('SELECT offset FROM scans'), [(expected,)])

    def test_writer_coalesces_pending_values_by_key(self):
        self.large_transcript()
        self.enable()
        entered, release = threading.Event(), threading.Event()
        offsets = []
        original = store.encode

        def encode(kind, value):
            offsets.append(value['_offset'])
            if len(offsets) == 1:
                entered.set()
                release.wait(timeout=5)
            return original(kind, value)

        first = self.main.stat().st_size
        with patch.object(store, 'encode', encode):
            try:
                self.cache_main()
                self.assertTrue(entered.wait(timeout=5))
                for _ in range(2):
                    with self.main.open('ab') as stream:
                        stream.write(b' ' * (store.PERSIST_STEP - 1) + b'\n')
                    self.cache_main()
            finally:
                release.set()
                self.assertTrue(subagents.flush())
        self.assertEqual(offsets, [first, first + 2 * store.PERSIST_STEP])
        self.assertEqual(self.sql('SELECT offset FROM scans'), [(offsets[-1],)])

    def test_prune_removes_missing_old_and_obsolete_rows_then_lru(self):
        self.large_transcript()
        self.enable()
        self.cache_main()
        self.assertTrue(subagents.flush())
        key = f'main\0\0{self.main}'
        now = store.time.time()
        self.sql('UPDATE scans SET used = ?', (now,))
        for name, version, used in (('obsolete', 'other-version', now),
                                    ('old', subagents._STORE_VERSION, now - store.MAX_AGE - 1),
                                    ('missing', subagents._STORE_VERSION, now),
                                    ('least-recent', subagents._STORE_VERSION, now - 1)):
            path = self.root / f'{name}.jsonl'
            if name != 'missing':
                path.touch()
            self.sql('INSERT INTO scans SELECT ?, ?, dev, ino, mtime_ns, size, offset, ?, data, content '
                     'FROM scans WHERE key = ?', (f'main\0\0{path}', version, used, key))
        self.sql('UPDATE scans SET data = randomblob(65536) WHERE key = ?',
                 (f'main\0\0{self.root / "least-recent.jsonl"}',))
        (length,), = self.sql('SELECT length(data) FROM scans WHERE key = ?', (key,))
        # Rows over the limit: least-recent goes. The file with one small row stays under it.
        with patch.object(store, 'MAX_BYTES', length + 32 * 1024):
            self.restart()
        self.assertEqual(self.sql('SELECT key FROM scans'), [(key,)])

    def test_prune_runs_after_write_batch(self):
        self.large_transcript()
        self.enable()
        with patch.object(store, 'PRUNE_WRITES', 2):
            self.cache_main()
            self.assertTrue(subagents.flush())
            other = self.main.with_suffix('.moved')
            self.main.rename(other)
            subagents._cached(other, subagents._main, incremental=True, span=subagents._main_span,
                              persist='main')
            self.assertTrue(subagents.flush())
        self.assertEqual(self.sql('SELECT key FROM scans'), [(f'main\0\0{other}',)])

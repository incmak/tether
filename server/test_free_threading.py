"""Shared caches when threads run at the same time (B1735). The JSON crash needs a free-threaded Python to show."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import collections
import json
import json.encoder
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import catalog
import codex_runs
import history
import json_guard
import quiet_frames
import terminal_input as terminal

SERVER = Path(__file__).resolve().parent
JSON_RACE = '''
import json_guard, json, threading
live, stop = {str(n): [n] for n in range(50)}, threading.Event()
def resize():
    n = 0
    while not stop.is_set():
        n += 1
        for i in range(400): live[f'x{n}-{i}'] = [i]
        for i in range(400): live.pop(f'x{n}-{i}', None)
threads = [threading.Thread(target=resize) for _ in range(3)]
[t.start() for t in threads]
for _ in range(1500): json.loads(json.dumps({'rows': live}))
stop.set()
[t.join() for t in threads]
print('ok')
'''


def together(*jobs):
    """Run the jobs at the same time and raise the first error of any."""
    errors, gate = [], threading.Barrier(len(jobs))

    def run(job):
        gate.wait()
        try:
            job()
        except Exception as exc:
            errors.append(exc)
    threads = [threading.Thread(target=run, args=(job,)) for job in jobs]
    [t.start() for t in threads]
    [t.join() for t in threads]
    if errors:
        raise errors[0]


class HistoryViewTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'chat.jsonl'
        self.path.write_text('')

    def add(self, n):
        with self.path.open('a') as out:
            out.write(json.dumps({'n': n}) + '\n')

    @staticmethod
    def consume(state, index, record):
        state['messages'].append({'n': record['n']})
        state['by'][str(record['n'])] = index
        state['messages'][0]['last'] = record['n']

    def read(self):
        return history.read(self.path, lambda: {'messages': [], 'by': {}}, self.consume)

    def test_a_returned_state_does_not_change_when_the_file_grows(self):
        self.add(1)
        first = self.read()
        self.assertIs(self.read(), first)  # no new copy while the file is the same
        self.add(2)
        second = self.read()
        self.assertEqual(first, {'messages': [{'n': 1, 'last': 1}], 'by': {'1': 0}})
        self.assertEqual(second, {'messages': [{'n': 1, 'last': 2}, {'n': 2}], 'by': {'1': 0, '2': 1}})

    def test_readers_and_a_growing_file(self):
        self.add(0)
        done = threading.Event()

        def grow():
            for n in range(1, 400):
                self.add(n)
                self.read()
            done.set()

        def reader():
            while not done.is_set():
                state = self.read()
                self.assertEqual(len(state['by']), len(state['messages']))
                self.assertEqual(state['messages'][0]['last'], state['messages'][-1]['n'])
        together(grow, reader, reader, reader)
        self.assertEqual(len(self.read()['messages']), 400)


class SharedCacheTest(unittest.TestCase):
    def test_a_growing_skill_list_leaves_the_returned_one_alone(self):
        def line(name, initial=False):
            return json.dumps({'attachment': {'type': 'skill_listing', 'isInitial': initial, 'names': [name],
                                              'content': f'- {name}: Text'}}, separators=(',', ':')) + '\n'
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 't.jsonl'
            path.write_text(line('one', True))
            first = catalog.transcript_skills(str(path))
            with path.open('a') as out:
                out.write(line('two'))
            self.assertEqual(set(catalog.transcript_skills(str(path))), {'one', 'two'})
        self.assertEqual(set(first), {'one'})

    def test_login_progress_from_many_requests(self):
        parse = lambda function, *args: {'url': args[0]}  # noqa: E731

        def many(at):
            def job():
                for n in range(300):
                    entry = {'id': f'%{at}-{n % 90}', 'agent': 'claude'}
                    terminal.login_progress(entry, f'https://example.test/{n}', now=n, parse_screen=parse)
            return job
        with patch.object(terminal, '_login_progress', {}):
            together(*(many(at) for at in range(6)))
            self.assertLessEqual(len(terminal._login_progress), 64)

    def test_package_versions_while_the_cache_is_cleared(self):
        def job():
            for n in range(3000):
                self.assertIsNone(terminal._codex_package_version({'owner_pid': None, 'process_start': n % 70}))
        with patch.object(terminal, '_package_versions', {}), patch.object(terminal.os, 'readlink', side_effect=OSError):
            together(job, job, job, job)

    def test_codex_runs_while_old_files_leave_the_cache(self):
        with tempfile.TemporaryDirectory() as folder:
            files = [Path(folder) / f'{n}.jsonl' for n in range(140)]
            for file in files:
                file.write_text('{}\n')

            def job():
                for _ in range(8):
                    for file in files:
                        codex_runs._parse(file)
            with patch.object(codex_runs, '_parsed', collections.OrderedDict()):
                together(job, job, job, job)
                self.assertLessEqual(len(codex_runs._parsed), 128)

    def test_quiet_frames_forget_closed_panes(self):
        frames = quiet_frames.QuietFrames()
        frames._frames = {'%1': {}, '%2': {}}
        listed = subprocess.CompletedProcess([], 0, '%2 100 80x24 7\n', '')
        with patch.object(quiet_frames.subprocess, 'run', return_value=listed):
            frames._list()
        self.assertEqual(list(frames._frames), ['%2'])


class JsonGuardTest(unittest.TestCase):
    def dumps(self, value, **options):
        with patch.object(json.encoder, 'c_make_encoder', json_guard.guarded(json.encoder.c_make_encoder)):
            return json.dumps(value, **options)

    def test_the_text_is_the_same(self):
        ordered = collections.OrderedDict(a=1, b=2)
        ordered.move_to_end('a')
        for value in ({'a': [1, 2.5, None, True, 'é'], 'b': {'c': ()}, 3: (1, [2])}, ordered,
                      collections.defaultdict(list, x=[1]), [], 'text', 7, float('inf')):
            for options in ({}, {'sort_keys': True} if type(value) is not dict else {}, {'ensure_ascii': False},
                            {'separators': (',', ':')}, {'indent': 1}):
                self.assertEqual(self.dumps(value, **options), json.dumps(value, **options))
        self.assertEqual(self.dumps({'p': Path('/x')}, default=str), '{"p": "/x"}')

    def test_errors_are_the_same(self):
        loop = []
        loop.append(loop)
        with self.assertRaisesRegex(ValueError, 'Circular reference'):
            self.dumps(loop)
        with self.assertRaises(TypeError):
            self.dumps({'a': object()})

    @unittest.skipIf(getattr(sys, '_is_gil_enabled', lambda: True)(), 'needs a free-threaded Python')
    def test_a_dict_that_changes_while_it_is_encoded(self):
        done = subprocess.run([sys.executable, '-B', '-c', JSON_RACE], cwd=SERVER, capture_output=True, text=True, timeout=120)
        self.assertEqual((done.returncode, done.stdout), (0, 'ok\n'), done.stderr)


if __name__ == '__main__':
    unittest.main()

"""Run real suites in temp folders to check the rerun labels and exit status of run_tests.py."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import run_tests

RUNNER = Path(__file__).resolve().with_name('run_tests.py')

PASSES = 'import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        pass\n'
# Fails on its first run and passes on the next: the marker file plays the part of load or timing.
FLAKY = '''import unittest
from pathlib import Path

class T(unittest.TestCase):
    def test_sometimes(self):
        marker = Path(__file__).with_name('ran-once')
        first = not marker.exists()
        marker.write_text('x')
        self.assertFalse(first, 'first run')

    def test_error_then_ok(self):
        marker = Path(__file__).with_name('raised-once')
        if not marker.exists():
            marker.write_text('x')
            raise RuntimeError('first run')
'''
ALWAYS = 'import unittest\n\nclass T(unittest.TestCase):\n    def test_never(self):\n        self.fail("always")\n'
SKIPPED = '''import unittest
from pathlib import Path

class T(unittest.TestCase):
    def test_skips_alone(self):
        marker = Path(__file__).with_name('ran-once')
        if marker.exists():
            self.skipTest('needs the suite')
        marker.touch()
        self.fail('first run')
'''
EMPTY_RERUN = '''import unittest
from pathlib import Path
from types import SimpleNamespace

marker = Path(__file__).with_name('ran-once')
if marker.exists():
    T = SimpleNamespace(test_empty_alone=unittest.TestSuite)
else:
    class T(unittest.TestCase):
        def test_empty_alone(self):
            marker.touch()
            self.fail('first run')
'''
SUBTESTS = '''import unittest
from pathlib import Path

class T(unittest.TestCase):
    def test_subtests(self):
        marker = Path(__file__).with_name('runs')
        first = not marker.exists()
        with marker.open('a') as log:
            log.write('run\\n')
        for value in (1, 2):
            with self.subTest(value=value):
                self.assertFalse(first or {always})
'''
SETUP = ('import unittest\n\nclass T(unittest.TestCase):\n    @classmethod\n    def setUpClass(cls):\n'
         '        raise RuntimeError("no setup")\n\n    def test_x(self):\n        pass\n')
SURPRISE = ('import unittest\n\nclass T(unittest.TestCase):\n    @unittest.expectedFailure\n'
            '    def test_surprise(self):\n        pass\n')


class RunTests(unittest.TestCase):
    def run_folder(self, files, *options, folder=None, env=None):
        if folder is None:
            temp = tempfile.TemporaryDirectory()
            self.addCleanup(temp.cleanup)
            folder = Path(temp.name)
        for name, text in files.items():
            (folder / name).write_text(text)
        ran = subprocess.run([sys.executable, str(RUNNER), str(folder), *options], capture_output=True, text=True,
                             timeout=120, env=env)
        return ran.returncode, ran.stderr

    def test_all_pass(self):
        code, out = self.run_folder({'test_ok.py': PASSES}, '--label-flaky')
        self.assertEqual(code, 0, out)
        self.assertNotIn('Flaky-test report', out)

    def test_flaky_is_labelled_and_still_fails(self):
        code, out = self.run_folder({'test_ok.py': PASSES, 'test_flaky.py': FLAKY}, '--label-flaky')
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r'flaky\s+test_flaky\.T\.test_sometimes\s+\(failed in the full run, passed alone\)')
        self.assertRegex(out, r'flaky\s+test_flaky\.T\.test_error_then_ok')
        self.assertIn('Result: FAILED. 2 failed in the full run; 2 of them flaky.', out)

    def test_a_real_failure_is_labelled_failed(self):
        code, out = self.run_folder({'test_always.py': ALWAYS, 'test_flaky.py': FLAKY}, '--label-flaky')
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r'failed\s+test_always\.T\.test_never\s+\(failed in the full run and alone\)')
        self.assertIn('Result: FAILED. 3 failed in the full run; 2 of them flaky.', out)

    def test_a_skipped_or_empty_rerun_is_labelled_skipped_alone(self):
        for test, fixture in (('test_skips_alone', SKIPPED), ('test_empty_alone', EMPTY_RERUN)):
            with self.subTest(test=test):
                code, out = self.run_folder({'test_incomplete.py': fixture}, '--label-flaky')
                self.assertEqual(code, 1, out)
                self.assertRegex(out, rf'(?m)^  skipped alone +test_incomplete\.T\.{test} +\(')
                self.assertIn('Result: FAILED. 1 failed in the full run; 0 of them flaky.', out)

    def assert_subtest_label(self, *, always, label):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            code, out = self.run_folder({'test_subtests.py': SUBTESTS.format(always=always)},
                                        '--label-flaky', folder=folder)
            self.assertEqual(code, 1, out)
            self.assertIn('FAILED (failures=2)', out)
            report = out.split('Flaky-test report:', 1)[1]
            self.assertRegex(report, rf'(?m)^  {label} +test_subtests\.T\.test_subtests  \(')
            self.assertEqual(report.count('test_subtests.T.test_subtests'), 1, report)
            self.assertIn('Result: FAILED. 1 failed in the full run;', report)
            self.assertEqual((folder / 'runs').read_text().splitlines(), ['run', 'run'])

    def test_always_failing_subtests_are_rerun_once_and_labelled_failed(self):
        self.assert_subtest_label(always=True, label='failed')

    def test_first_run_subtests_are_rerun_once_and_labelled_flaky(self):
        self.assert_subtest_label(always=False, label='flaky')

    def test_without_the_flag_nothing_runs_again(self):
        code, out = self.run_folder({'test_flaky.py': FLAKY})
        self.assertEqual(code, 1, out)
        self.assertNotIn('Flaky-test report', out)
        self.assertIn('FAILED (failures=1, errors=1)', out)

    def test_setup_and_import_failures_are_not_rerun(self):
        code, out = self.run_folder({'test_setup.py': SETUP, 'test_import.py': 'import no_such_module_b206\n'},
                                    '--label-flaky')
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r'not rerun\s+setUpClass \(test_setup\.T\)')
        self.assertRegex(out, r'not rerun\s+.*test_import')
        self.assertIn('2 failed in the full run; 0 of them flaky.', out)

    def test_unexpected_success_and_no_tests_fail(self):
        code, out = self.run_folder({'test_surprise.py': SURPRISE}, '--label-flaky')
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r'failed\s+test_surprise\.T\.test_surprise')
        self.assertEqual(self.run_folder({'notes.txt': 'x'}, '--label-flaky')[0], 5)
        self.assertEqual(subprocess.run([sys.executable, str(RUNNER), '/nonexistent/folder'], capture_output=True).returncode, 2)

    def test_parallel_passes_and_only_shows_worker_output_in_verbose_mode(self):
        prints = PASSES.replace('        pass', '        print("worker output")')
        files = {'test_a.py': prints, 'test_b.py': PASSES, 'other.py': ALWAYS}
        for options in ((), ('-v',)):
            with self.subTest(options=options):
                code, out = self.run_folder(files, '--jobs', '2', *options)
                self.assertEqual(code, 0, out)
                self.assertRegex(out, r'Ran 2 tests in 2 modules with 2 jobs in [\d.]+ s\nOK\n$')
                self.assertEqual('worker output' in out, bool(options), out)

    def test_parallel_counts_imported_test_cases_in_each_discovery_module(self):
        shared = PASSES.replace('class T(', 'class Shared(')
        for own_tests, count in (('', 2), (PASSES, 3)):
            with self.subTest(count=count):
                files = {'test_a.py': shared, 'test_b.py': 'from test_a import Shared\n' + own_tests}
                code, out = self.run_folder(files)
                self.assertEqual(code, 0, out)
                self.assertIn(f'Ran {count} tests in', out)
                code, out = self.run_folder(files, '--jobs', '2')
                self.assertEqual(code, 0, out)
                self.assertIn(f'Ran {count} tests in 2 modules', out)
                self.assertNotIn('test IDs differ', out)

    def test_parallel_matches_serial_for_packages_with_and_without_load_tests(self):
        delegate = '''from pathlib import Path

def load_tests(loader, tests, pattern):
    return loader.discover(Path(__file__).parent, pattern=pattern)
'''
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            for name in ('plain', 'delegated', 'empty'):
                (folder / name).mkdir()
            files = {'plain/__init__.py': 'from .test_inner import T\n', 'plain/test_inner.py': PASSES,
                     'delegated/__init__.py': delegate, 'delegated/test_inner.py': PASSES, 'empty/__init__.py': ''}
            for options, summary in (((), 'Ran 3 tests in'), (('--jobs', '2'), 'Ran 3 tests in 3 modules')):
                code, out = self.run_folder(files, *options, folder=folder)
                self.assertEqual(code, 0, out)
                self.assertIn(summary, out)

    def test_parallel_preserves_repeated_ids_from_load_tests(self):
        source = PASSES + '''
def load_tests(loader, tests, pattern):
    return unittest.TestSuite((tests, loader.loadTestsFromTestCase(T)))
'''
        files = {'test_repeat.py': source}
        for options, summary in (((), 'Ran 2 tests in'), (('--jobs', '2'), 'Ran 2 tests in 1 modules')):
            code, out = self.run_folder(files, *options)
            self.assertEqual(code, 0, out)
            self.assertIn(summary, out)

    def test_parallel_whole_run_detects_an_unscheduled_module(self):
        group_modules = run_tests.group_modules

        def drop_module(suite):
            modules = group_modules(suite)
            del modules['test_unscheduled_b510']
            return modules

        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder / 'test_scheduled_b510.py').write_text(PASSES)
            (folder / 'test_unscheduled_b510.py').write_text(PASSES)
            stream = io.StringIO()
            cwd = Path.cwd()
            with patch.object(run_tests, 'group_modules', drop_module), patch.dict(sys.modules), \
                    patch.object(sys, 'path', sys.path.copy()), patch.object(sys, 'stderr', stream):
                try:
                    code = run_tests.main([str(folder), '--jobs', '2'])
                finally:
                    os.chdir(cwd)
        out = stream.getvalue()
        self.assertEqual(code, 1, out)
        self.assertIn('FAILED (errors=1)', out)
        self.assertIn('run: test IDs differ (missing: test_unscheduled_b510.T.test_ok; extra: none)', out)

    def many_tests(self, count, body='pass'):
        return 'import unittest\n\nclass T(unittest.TestCase):\n' + ''.join(
            f'    def test_{number:03}(self):\n        {body}\n' for number in range(count))

    def test_parallel_runs_each_test_of_a_split_module_once(self):
        log = "open('ran', 'a').write(f'{self.id()} {__import__(\"os\").getpid()}\\n')"
        count = 2 * run_tests.PART_TESTS + 1
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            code, out = self.run_folder({'test_many.py': self.many_tests(count, log)}, '--jobs', '2', folder=folder)
            self.assertEqual(code, 0, out)
            self.assertIn(f'Ran {count} tests in 1 modules', out)
            rows = [line.split() for line in (folder / 'ran').read_text().splitlines()]
        self.assertEqual(sorted(name for name, _ in rows), [f'test_many.T.test_{n:03}' for n in range(count)])
        self.assertEqual(len({pid for _, pid in rows}), 3)

    def test_parallel_reports_a_failure_and_a_timeout_in_a_split_module(self):
        source = self.many_tests(run_tests.PART_TESTS + 1)
        failing = source + '\n    def test_zzz(self):\n        self.fail("real")\n'
        code, out = self.run_folder({'test_many.py': failing}, '--jobs', '2', '--label-flaky')
        self.assertEqual(code, 1, out)
        self.assertIn('--- test_many (part 2 of 2) ---', out)
        self.assertRegex(out, r'failed\s+test_many\.T\.test_zzz')
        hanging = source + '\n    def test_zzz(self):\n        __import__("threading").Event().wait()\n'
        env = dict(os.environ, TETHER_TEST_MODULE_SECONDS='1')
        code, out = self.run_folder({'test_many.py': hanging}, '--jobs', '2', env=env)
        self.assertEqual(code, 1, out)
        self.assertIn('test_many (part 2 of 2): timed out after 1 s', out)

    def test_parts_cover_every_test_once_in_order(self):
        for count in (1, 50, 51, 647):
            for parts in (1, 2, 7, 13):
                tests = list(range(count))
                self.assertEqual([test for part in range(parts) for test in run_tests.part_of(tests, part, parts)], tests)

    def test_parallel_whole_run_detects_a_part_that_was_never_scheduled(self):
        module_parts = run_tests.module_parts
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder / 'test_many_b1877.py').write_text(self.many_tests(run_tests.PART_TESTS + 1))
            stream = io.StringIO()
            cwd = Path.cwd()
            with patch.object(run_tests, 'module_parts', lambda *args: list(module_parts(*args))[1:]), \
                    patch.dict(sys.modules), patch.object(sys, 'path', sys.path.copy()), \
                    patch.object(sys, 'stderr', stream):
                try:
                    code = run_tests.main([str(folder), '--jobs', '2'])
                finally:
                    os.chdir(cwd)
        self.assertEqual(code, 1, stream.getvalue())
        self.assertIn('run: test IDs differ (missing: test_many_b1877.T.test_000', stream.getvalue())

    def test_a_busy_machine_gets_fewer_jobs(self):
        for load, own, allowed in ((0, 0, 12), (44, 12, 12), (92, 12, 4), (76, 12, 6), (900, 0, 2)):
            with self.subTest(load=load, own=own):
                self.assertEqual(run_tests.jobs_for_load(12, load, own, 32), allowed)
        self.assertEqual(run_tests.jobs_for_load(1, 900, 0, 32), 1)

    def test_a_job_waits_while_the_machine_is_busy_and_starts_when_another_ends(self):
        workers = run_tests.ModuleWorkers(3)
        with patch.object(os, 'getloadavg', return_value=(1000, 0, 0)), patch.object(os, 'cpu_count', return_value=4):
            workers.acquire()
            workers.acquire()
            waiting = threading.Event()
            waited = workers.slots.wait

            def wait(timeout):
                waiting.set()
                return waited(timeout)

            with patch.object(workers.slots, 'wait', wait):
                third = threading.Thread(target=workers.acquire)
                third.start()
                self.assertTrue(waiting.wait(10))
                self.assertEqual(workers.running, 2)
                workers.release()
                third.join(10)
        self.assertFalse(third.is_alive())
        self.assertEqual((workers.running, workers.fewest), (2, 2))

    def test_group_modules_rejects_an_untagged_discovery_suite(self):
        child = unittest.TestSuite([RunTests('test_all_pass')])
        with self.assertRaisesRegex(ValueError, 'could not identify the module for discovery suite 1'):
            run_tests.group_modules(unittest.TestSuite([child]))

    def test_parallel_test_failure_and_unexpected_success(self):
        code, out = self.run_folder({'test_a.py': ALWAYS, 'test_b.py': SURPRISE}, '--jobs', '2')
        self.assertEqual(code, 1, out)
        summary = out.split('Ran 2 tests in 2 modules')[1]
        self.assertIn('FAILED (failures=1, unexpected successes=1)', summary)
        self.assertIn('test_a.T.test_never', summary)
        self.assertIn('test_b.T.test_surprise', summary)
        self.assertIn('AssertionError: always', out)

    def test_parallel_import_errors_are_not_rerun(self):
        for source, error in (('import no_such_module_b510', 'ModuleNotFoundError'),
                              ('def broken(:', 'SyntaxError')):
            with self.subTest(error=error):
                code, out = self.run_folder({'test_ok.py': PASSES, 'test_broken.py': source},
                                            '--jobs', '2', '--label-flaky')
                self.assertEqual(code, 1, out)
                self.assertIn('Ran 2 tests in 2 modules', out)
                self.assertIn('FAILED (errors=1)', out)
                self.assertIn(error, out)
                self.assertRegex(out, r'not rerun\s+test_broken \(unittest\.loader\._FailedTest\.test_broken\)')

    def test_parallel_load_tests_error_is_not_rerun(self):
        source = 'def load_tests(loader, tests, pattern):\n    raise RuntimeError("failed to load")\n'
        code, out = self.run_folder({'test_broken.py': source}, '--jobs', '2', '--label-flaky')
        self.assertEqual(code, 1, out)
        self.assertIn('FAILED (errors=1)', out)
        self.assertRegex(out, r'not rerun\s+test_broken \(unittest\.loader\._FailedTest\.test_broken\)')

    def test_parallel_import_skip_matches_serial(self):
        files = {'test_skip.py': 'from unittest import SkipTest\nraise SkipTest("no module")\n'}
        for options in ((), ('--jobs', '2')):
            code, out = self.run_folder(files, *options)
            self.assertEqual(code, 0, out)
            self.assertIn('Ran 1 test', out)
            self.assertIn('OK (skipped=1)', out)

    def test_parallel_setup_error_and_missing_test_are_not_rerun(self):
        code, out = self.run_folder({'test_setup.py': SETUP}, '--jobs', '2', '--label-flaky')
        self.assertEqual(code, 1, out)
        self.assertIn('FAILED (errors=1)', out.split('Ran 0 tests in 1 modules')[1])
        self.assertRegex(out, r'(?m)^  setUpClass \(test_setup\.T\)$')
        self.assertRegex(out, r'not rerun\s+setUpClass \(test_setup\.T\)')
        self.assertIn('1 failed in the full run', out)
        self.assertNotIn('test IDs differ', out)

    def test_parallel_fixture_skips_match_serial_exit(self):
        class_skip = SETUP.replace('RuntimeError', 'unittest.SkipTest')
        module_skip = PASSES + '\ndef setUpModule():\n    raise unittest.SkipTest("no setup")\n'
        for fixture, source in (('setUpClass', class_skip), ('setUpModule', module_skip)):
            with self.subTest(fixture=fixture):
                files = {'test_skip.py': source}
                for options in ((), ('--jobs', '2')):
                    code, out = self.run_folder(files, *options)
                    self.assertEqual(code, 0, out)
                    self.assertIn('Ran 0 tests', out)
                    self.assertIn('OK (skipped=1)', out)

    def test_parallel_loaded_test_ids_must_match_discovery(self):
        source = '''from pathlib import Path
import unittest

marker = Path(__file__).with_suffix('.seen')
if not marker.exists():
    marker.touch()

    class T(unittest.TestCase):
        def test_parent_only(self):
            pass
'''
        code, out = self.run_folder({'test_mismatch.py': source}, '--jobs', '2', '--label-flaky')
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r'not rerun\s+test_mismatch: test IDs differ '
                              r'\(missing: test_mismatch\.T\.test_parent_only; extra: none\)')

    def test_parallel_loaded_tests_must_start_without_fixture_error_or_skip(self):
        source = PASSES + '\n    def run(self, result):\n        return result\n'
        code, out = self.run_folder({'test_no_start.py': source}, '--jobs', '2', '--label-flaky')
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r'not rerun\s+test_no_start: 1 tests did not start')

    def test_parallel_compares_how_many_times_each_id_was_loaded(self):
        source = 'from pathlib import Path\n' + PASSES + '''
def load_tests(loader, tests, pattern):
    marker = Path(__file__).with_suffix('.seen')
    if marker.exists():
        return tests
    marker.touch()
    return unittest.TestSuite((tests, loader.loadTestsFromTestCase(T)))
'''
        code, out = self.run_folder({'test_repeat.py': source}, '--jobs', '2')
        self.assertEqual(code, 1, out)
        self.assertIn('FAILED (errors=1)', out)
        self.assertIn('test_repeat: test IDs differ (missing: test_repeat.T.test_ok; extra: none)', out)
        self.assertNotIn('run: test IDs differ', out)

    def wait_until(self, condition, message):
        deadline = time.monotonic() + 10
        tick = threading.Event()
        while not condition():
            remaining = deadline - time.monotonic()
            self.assertGreater(remaining, 0, message)
            tick.wait(min(0.01, remaining))

    def assert_parallel_stops_workers(self, signum):
        source = '''import os
from pathlib import Path
import threading
import unittest

class T(unittest.TestCase):
    def test_blocks(self):
        marker = Path(__file__).with_suffix('.pid')
        pending = marker.with_suffix('.tmp')
        pending.write_text(str(os.getpid()))
        pending.rename(marker)
        threading.Event().wait()
'''
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        markers = [folder / f'test_{name}.pid' for name in ('a', 'b')]
        for marker in markers:
            marker.with_suffix('.py').write_text(source)

        runner = subprocess.Popen([sys.executable, str(RUNNER), str(folder), '--jobs', '2'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)

        def cleanup():
            if runner.poll() is None and not all(marker.exists() for marker in markers):
                runner.terminate()
            for marker in markers:
                if marker.exists():
                    try:
                        os.killpg(int(marker.read_text()), signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            try:
                runner.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                runner.kill()
                runner.communicate()

        self.addCleanup(cleanup)
        self.wait_until(lambda: all(marker.exists() for marker in markers), 'workers did not start')
        pids = [int(marker.read_text()) for marker in markers]
        runner.send_signal(signum)
        _, out = runner.communicate(timeout=10)
        self.assertEqual(runner.returncode, 128 + signum, out)
        self.assertEqual(out, 'Stopped: 2 modules did not finish.\n')

        def gone(pid):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            return False

        for pid in pids:
            self.wait_until(lambda: gone(pid), f'worker {pid} still exists')
        markers.clear()

    def test_parallel_sigterm_stops_workers(self):
        self.assert_parallel_stops_workers(signal.SIGTERM)

    def test_parallel_sigint_stops_workers(self):
        self.assert_parallel_stops_workers(signal.SIGINT)

    def test_parallel_sighup_stops_workers(self):
        self.assert_parallel_stops_workers(signal.SIGHUP)

    def test_parallel_timeout_is_a_module_error(self):
        hanging = 'import threading\n' + PASSES.replace('        pass', '        threading.Event().wait()')
        env = dict(os.environ, TETHER_TEST_MODULE_SECONDS='1')
        code, out = self.run_folder({'test_hang.py': hanging}, '--jobs', '2', '--label-flaky', env=env)
        self.assertEqual(code, 1, out)
        self.assertIn('Ran 0 tests in 1 modules', out)
        self.assertRegex(out, r'not rerun\s+test_hang: timed out after 1 s')

    def test_parallel_worker_that_does_not_write_a_result_is_a_module_error(self):
        for status, problem in ((0, 'worker did not write a readable result file'),
                                (7, 'worker exited with status 7')):
            with self.subTest(status=status):
                exits = 'import os\n' + PASSES.replace('        pass', f'        os._exit({status})')
                code, out = self.run_folder({'test_exit.py': exits}, '--jobs', '1')
                self.assertEqual(code, 1, out)
                self.assertIn(f'test_exit: {problem}', out)

    def test_parallel_workers_inherit_the_environment_before_discovery(self):
        source = '''import os
import unittest

class T(unittest.TestCase):
    def test_read(self):
        self.assertEqual(before, 'original')

before = os.environ['TETHER_TEST_SENTINEL']
os.environ['TETHER_TEST_SENTINEL'] = 'changed during import'
'''
        env = dict(os.environ, TETHER_TEST_SENTINEL='original')
        code, out = self.run_folder({'test_env.py': source}, '--jobs', '1', env=env)
        self.assertEqual(code, 0, out)

    def test_parallel_worker_supports_multiprocessing_spawn(self):
        source = '''import multiprocessing
import unittest

def child():
    pass

class T(unittest.TestCase):
    def test_spawn(self):
        process = multiprocessing.get_context('spawn').Process(target=child)
        process.start()
        self.addCleanup(process.close)
        process.join()
        self.assertEqual(process.exitcode, 0)
'''
        code, out = self.run_folder({'test_spawn.py': source}, '--jobs', '2')
        self.assertEqual(code, 0, out)
        self.assertIn('Ran 1 tests in 1 modules', out)

    def test_parallel_flaky_subtests_rerun_the_parent_test_once(self):
        code, out = self.run_folder({'test_subtests.py': SUBTESTS.format(always=False)}, '--jobs', '2', '--label-flaky')
        self.assertEqual(code, 1, out)
        self.assertIn('FAILED (failures=2)', out)
        self.assertRegex(out, r'flaky\s+test_subtests\.T\.test_subtests')
        self.assertIn('1 failed in the full run; 1 of them flaky.', out)

    def test_parallel_invalid_jobs_and_empty_folder(self):
        for jobs in ('0', '-1'):
            with self.subTest(jobs=jobs):
                self.assertEqual(self.run_folder({}, '--jobs', jobs), (2, '--jobs must be at least 1.\n'))
        code, out = self.run_folder({}, '--jobs', '2')
        self.assertEqual(code, 5, out)
        self.assertIn('Ran 0 tests in 0 modules', out)


if __name__ == '__main__':
    unittest.main()

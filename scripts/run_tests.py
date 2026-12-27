#!/usr/bin/env python3
"""Run a folder's unittest suite. With --label-flaky, say which failures are flaky (B206).

  python3 scripts/run_tests.py server                 the same tests as `cd server && python3 -m unittest discover -q`
  python3 scripts/run_tests.py server --jobs 8        run one fresh process per test module, up to 8 at once
  python3 scripts/run_tests.py server --label-flaky   also run each failed test once more, alone, in a new process

With --jobs, a module with more than PART_TESTS tests runs in parts, each in its own process. While other programs
keep more than all CPUs busy, fewer jobs run at once (B1877).

The second run only labels a failure in the report:
  flaky          the test failed in the full run and passed alone. It depends on timing, load or another test.
  failed         the test failed both times.
  skipped alone  the rerun reported a skip or ran zero tests.
The second run never changes the result. The exit code is 1 whenever a test failed in the full run. A flaky test is
a failure: fix its cause, or delete it and give the reason in the commit message (AGENTS.md, "Flaky tests")."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import importlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

MODULE_SECONDS = 900
RERUN_SECONDS = 600
PART_TESTS = 50  # A module with more tests runs in parts, so one slow module cannot reach MODULE_SECONDS.
LOAD_CHECK_SECONDS = 5  # A job that waits for a less busy machine looks at the load again after this long.
RERUN_SKIPPED = 5  # Child exit code for a skipped or empty result.


def test_id(test):
    """The dotted name of a test (the parent for a subtest), or None for an import, setUpClass or setUpModule error."""
    if isinstance(test, unittest.case._SubTest):
        test = test.test_case
    if not isinstance(test, unittest.TestCase) or type(test).__module__.startswith('unittest.'):
        return None
    return test.id()


def first_run(folder, pattern, verbosity, stream):
    """Run the suite in this process and return the run count, skip count and failures."""
    os.chdir(folder)
    sys.path.insert(0, str(folder))
    suite = unittest.defaultTestLoader.discover('.', pattern=pattern)
    result = unittest.TextTestRunner(stream=stream, verbosity=verbosity).run(suite)
    found, seen = [], set()
    for test in [test for test, _ in result.failures + result.errors] + list(result.unexpectedSuccesses):
        target = test_id(test)
        name = target or str(test)
        if name not in seen:
            seen.add(name)
            found.append((name, target))
    return result.testsRun, len(result.skipped), found


def tests_in(item):
    if isinstance(item, unittest.TestSuite):
        for test in item:
            yield from tests_in(test)
    else:
        yield item


class DiscoveryLoader(unittest.TestLoader):
    def loadTestsFromModule(self, module, *args, pattern=None, **kws):
        suite = super().loadTestsFromModule(module, *args, pattern=pattern, **kws)
        suite.discovery_module = module.__name__
        return suite


def synthetic_test_module(test):
    cls = type(test)
    if cls.__module__ == 'unittest.loader' and cls.__name__ in ('_FailedTest', 'ModuleImportFailure', 'ModuleSkipped'):
        return test._testMethodName
    return None


def group_modules(suite):
    modules = {}
    for index, child in enumerate(suite, 1):
        tests = list(tests_in(child))
        module = getattr(child, 'discovery_module', None)
        if module is None and len(tests) == 1:
            module = synthetic_test_module(tests[0])
        if module is None:
            raise ValueError(f'could not identify the module for discovery suite {index}')
        if tests:
            modules.setdefault(module, Counter()).update(test.id() for test in tests)
    return modules


def id_mismatch(expected, actual):
    missing = ', '.join(sorted((expected - actual).elements())) or 'none'
    extra = ', '.join(sorted((actual - expected).elements())) or 'none'
    return f'test IDs differ (missing: {missing}; extra: {extra})'


class ModuleResult(unittest.TextTestResult):
    def __init__(self, *args):
        super().__init__(*args)
        self.ids = []

    def startTest(self, test):
        super().startTest(test)
        self.ids.append(test.id())


def describe_test(test):
    target = test_id(test)
    return target or str(test), target


def part_of(tests, part, parts):
    """Part number `part` (from 0) of `parts` nearly equal runs of neighbouring tests, in the order they were loaded."""
    return tests[len(tests) * part // parts:len(tests) * (part + 1) // parts]


def module_worker(module, part, parts, result_path):
    folder = os.getcwd()
    sys.path.insert(0, folder)
    loader = DiscoveryLoader()
    # Use discovery's synthetic tests so an import problem has the same ID in both processes.
    try:
        imported = importlib.import_module(module)
    except unittest.SkipTest as exc:
        suite = unittest.loader._make_skipped_test(module, exc, loader.suiteClass)
    except (Exception, SystemExit):
        suite, _ = unittest.loader._make_failed_import_test(module, loader.suiteClass)
    else:
        # Match discovery's context for a load_tests hook that calls loader.discover().
        loader._top_level_dir = folder
        if hasattr(imported, '__path__'):
            loader._loading_packages.add(module)
        try:
            suite = loader.loadTestsFromModule(imported, pattern=os.environ['TETHER_TEST_MODULE_PATTERN'])
        finally:
            loader._loading_packages.discard(module)
    loaded = [test.id() for test in tests_in(suite)]
    selected = part_of(loaded, part, parts)
    if parts > 1:
        suite = unittest.TestSuite(part_of(list(tests_in(suite)), part, parts))
    result = unittest.TextTestRunner(stream=sys.stderr, verbosity=int(os.environ['TETHER_TEST_MODULE_VERBOSITY']),
                                     resultclass=ModuleResult).run(suite)
    fixture_issue = any(
        isinstance(test, unittest.suite._ErrorHolder)
        and test.description.startswith(('setUpClass (', 'setUpModule (', 'tearDownClass (', 'tearDownModule ('))
        for test, _ in result.errors + result.skipped
    )
    with open(result_path, 'w', encoding='utf-8') as file:
        json.dump({'loaded': loaded, 'selected': selected, 'ids': result.ids,
                   'skipped': len(result.skipped), 'fixture issue': fixture_issue,
                   'failures': [(*describe_test(test), trace) for test, trace in result.failures],
                   'errors': [(*describe_test(test), trace) for test, trace in result.errors],
                   'expected failures': [(*describe_test(test), trace) for test, trace in result.expectedFailures],
                   'unexpected successes': [describe_test(test) for test in result.unexpectedSuccesses]}, file)


def module_size(folder, module):
    stem = folder.joinpath(*module.split('.'))
    for path in (stem.with_suffix('.py'), stem / '__init__.py'):
        try:
            return path.stat().st_size
        except OSError:
            pass
    return 0


def module_parts(folder, modules):
    """(module, part, parts) for each worker process, the largest file first."""
    for module in sorted(modules, key=lambda name: -module_size(folder, name)):
        parts = -(-modules[module].total() // PART_TESTS)
        for part in range(parts):
            yield module, part, parts


def kill_worker(child):
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def jobs_for_load(jobs, load, own, cpus):
    """How many of `jobs` may run at once. `load` is the machine's load average and `own` the jobs running now.
    When other programs want more than all CPUs, each job gets less CPU time, and the short git and tmux limits in the
    product run out. Fewer jobs keep the share of each one. At least two run, so the suite always moves on."""
    others = load - own
    return jobs if others <= cpus else min(jobs, max(2, int(jobs * cpus / others)))


class ModuleWorkers:
    def __init__(self, jobs):
        self.lock = threading.Lock()
        self.live = set()
        self.signum = 0
        self.jobs = self.fewest = jobs
        self.slots = threading.Condition()
        self.running = 0

    def acquire(self):
        with self.slots:
            while not self.signum:
                allowed = jobs_for_load(self.jobs, os.getloadavg()[0], self.running, os.cpu_count() or 1)
                self.fewest = min(self.fewest, allowed)
                if self.running < allowed:
                    break
                self.slots.wait(LOAD_CHECK_SECONDS)
            self.running += 1

    def release(self):
        with self.slots:
            self.running -= 1
            self.slots.notify_all()

    def stop(self, signum, _frame):
        if self.signum:
            return
        # Set this before taking the lock so a second signal cannot re-enter the handler.
        self.signum = signum
        with self.lock:
            for child in self.live:
                if child.returncode is None:
                    kill_worker(child)


def run_module(*args, workers):
    workers.acquire()
    try:
        return run_worker(*args, workers)
    finally:
        workers.release()


def run_worker(folder, module, part, parts, result_path, output_path, env, seconds, workers):
    command = [sys.executable, str(Path(__file__).resolve()), '--module-worker', module, str(part), str(parts),
               str(result_path)]
    with output_path.open('wb') as output:
        with workers.lock:
            if workers.signum:
                return None, None
        try:
            child = subprocess.Popen(command, cwd=folder, env=env, stdin=subprocess.DEVNULL, stdout=output,
                                     stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as exc:
            return None, f'could not start worker: {exc}'
        with workers.lock:
            workers.live.add(child)
            if workers.signum:
                kill_worker(child)
        try:
            child.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            kill_worker(child)
            child.wait()
            return None, f'timed out after {seconds} s'
        finally:
            with workers.lock:
                workers.live.remove(child)
    if workers.signum and child.returncode == -signal.SIGKILL:
        return None, None
    if child.returncode:
        return None, f'worker exited with status {child.returncode}'
    try:
        return json.loads(result_path.read_text(encoding='utf-8')), None
    except (OSError, ValueError) as exc:
        return None, f'worker did not write a readable result file: {exc}'


def parallel_run(folder, pattern, verbosity, jobs, stream, env):
    workers = ModuleWorkers(jobs)
    handlers = {sig: signal.signal(sig, workers.stop) for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    try:
        return run_modules(folder, pattern, verbosity, jobs, stream, env, workers)
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


def run_modules(folder, pattern, verbosity, jobs, stream, env, workers):
    start = time.monotonic()
    seconds = int(env.get('TETHER_TEST_MODULE_SECONDS', MODULE_SECONDS))
    worker_env = dict(env, TETHER_TEST_MODULE_PATTERN=pattern, TETHER_TEST_MODULE_VERBOSITY=str(verbosity))
    os.chdir(folder)
    sys.path.insert(0, str(folder))
    suite = DiscoveryLoader().discover(str(folder), pattern=pattern)
    discovered = Counter(test.id() for test in tests_in(suite))
    try:
        modules = group_modules(suite)
    except ValueError as exc:
        problem = f'run: {exc}'
        print(problem, file=stream)
        return 0, 0, [(problem, None)]

    ran = 0
    results_received = 0
    module_mismatch = False
    loaded = Counter()
    counts = dict.fromkeys(('failures', 'errors', 'skipped', 'expected failures', 'unexpected successes'), 0)
    found = []
    with tempfile.TemporaryDirectory() as temp, ThreadPoolExecutor(max_workers=jobs) as pool:
        pending = {}
        for index, (module, part, parts) in enumerate(module_parts(folder, modules)):
            if workers.signum:
                break
            result_path = Path(temp) / f'{index}.json'
            output_path = result_path.with_suffix('.log')
            future = pool.submit(run_module, folder, module, part, parts, result_path, output_path, worker_env, seconds,
                                 workers=workers)
            name = f'{module} (part {part + 1} of {parts})' if parts > 1 else module
            pending[future] = module, name, output_path
        for future in as_completed(pending):
            if workers.signum:
                break
            module, name, output_path = pending[future]
            result, problem = future.result()
            failed = False
            if result is not None:
                results_received += 1
                ran += len(result['ids'])
                counts['skipped'] += result['skipped']
                counts['expected failures'] += len(result['expected failures'])
                for key in ('failures', 'errors', 'unexpected successes'):
                    counts[key] += len(result[key])
                    failed |= bool(result[key])
                    found.extend((test, target) for test, target, *_ in result[key])
                actual = Counter(result['loaded'])
                selected = Counter(result['selected'])
                loaded.update(selected)
                if actual != modules[module]:
                    problem = id_mismatch(modules[module], actual)
                    module_mismatch = True
                elif not result['fixture issue']:
                    not_started = selected - Counter(result['ids'])
                    if not_started:
                        problem = f'{sum(not_started.values())} tests did not start'
            if problem:
                counts['errors'] += 1
                found.append((f'{name}: {problem}', None))
            if (verbosity or failed or problem) and output_path.exists():
                print(f'\n--- {name} ---', file=stream)
                print(output_path.read_text(encoding='utf-8', errors='replace'), end='', file=stream)
        if workers.signum:
            for future in pending:
                future.cancel()

    if workers.signum:
        unfinished = set(modules) - {module for module, *_ in pending.values()}
        unfinished |= {module for future, (module, *_) in pending.items()
                       if future.cancelled() or future.result() == (None, None)}
        print(f'Stopped: {len(unfinished)} modules did not finish.', file=stream)
        raise SystemExit(128 + workers.signum)
    # A module mismatch already fails the run; this check finds a module that was never scheduled.
    if results_received == len(pending) and not module_mismatch and loaded != discovered:
        counts['errors'] += 1
        found.append((f'run: {id_mismatch(discovered, loaded)}', None))
    print(f'Ran {ran} tests in {len(modules)} modules with {jobs} jobs in {time.monotonic() - start:.3f} s', file=stream)
    if workers.fewest < jobs:
        print(f'The machine was busy: at times only {workers.fewest} of {jobs} jobs could run at once.', file=stream)
    status = 'FAILED' if found else 'OK'
    details = ', '.join(f'{name}={count}' for name, count in counts.items() if count)
    print(f'{status} ({details})' if details else status, file=stream)
    found = list(dict.fromkeys(found))
    for name, _ in found:
        print(f'  {name}', file=stream)
    return ran, counts['skipped'], found


def rerun_exit_code(name):
    """Run one named test in the child and classify its unittest result."""
    sys.path.insert(0, os.getcwd())
    sys.argv[1:] = ['-q', name]
    result = unittest.main(module=None, exit=False).result
    if not result.wasSuccessful():
        return 1
    if result.skipped or result.testsRun == 0:
        return RERUN_SKIPPED
    return 0


def rerun(folder, name, env=None):
    """Return the label for one test rerun in a fresh process."""
    try:
        command = [sys.executable, str(Path(__file__).resolve()), '--rerun-one', name]
        ran = subprocess.run(command, cwd=folder, env=env, capture_output=True,
                             timeout=RERUN_SECONDS)
    except (OSError, subprocess.SubprocessError):
        return 'failed'
    return {0: 'flaky', RERUN_SKIPPED: 'skipped alone'}.get(ran.returncode, 'failed')


def report(found, labels):
    lines = ['', 'Flaky-test report: each named test that failed in the full run was rerun alone.']
    for name, _ in found:
        label = labels[name]
        note = {'flaky': 'failed in the full run, passed alone', 'failed': 'failed in the full run and alone',
                'skipped alone': 'failed in the full run, rerun reported a skip or ran zero tests',
                'not rerun': 'not one test (import, setUpClass or setUpModule): fix it first'}[label]
        lines.append(f'  {label:<13}  {name}  ({note})')
    flaky = sum(label == 'flaky' for label in labels.values())
    lines.append(f'Result: FAILED. {len(found)} failed in the full run; {flaky} of them flaky. '
                 'A flaky test is a failure: fix its cause, or delete it with a reason in the commit message.')
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('folder', help='the folder to discover tests in, for example server or scripts')
    parser.add_argument('--label-flaky', action='store_true',
                        help='rerun each failed test alone to report whether it passed, failed or skipped')
    parser.add_argument('--pattern', default='test*.py')
    parser.add_argument('--jobs', type=int, help='run modules in parallel with up to this many child processes')
    parser.add_argument('-v', '--verbose', action='store_true')
    args = parser.parse_args(argv)
    if args.jobs is not None and args.jobs < 1:
        parser.exit(2, '--jobs must be at least 1.\n')
    folder = Path(args.folder).resolve()
    if not folder.is_dir():
        parser.exit(2, f'{args.folder} is not a folder.\n')
    verbosity = 2 if args.verbose else 0
    env = None
    if args.jobs is None:
        ran, skipped, found = first_run(folder, args.pattern, verbosity, sys.stderr)
    else:
        env = os.environ.copy()
        ran, skipped, found = parallel_run(folder, args.pattern, verbosity, args.jobs, sys.stderr, env)
    if not found:
        return 0 if ran or skipped else 5
    if args.label_flaky:
        labels = {name: 'not rerun' if target is None else rerun(folder, target, env) for name, target in found}
        print(report(found, labels), file=sys.stderr)
    return 1


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--rerun-one':
        sys.exit(rerun_exit_code(sys.argv[2]))
    if len(sys.argv) == 6 and sys.argv[1] == '--module-worker':
        sys.exit(module_worker(sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), sys.argv[5]))
    sys.exit(main())

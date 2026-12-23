import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import threading
import time
import unittest
from unittest import mock

import codex_level
import codex_models
import paths

ASTRA = {'slug': 'gpt-6.3-astra', 'display_name': 'GPT-6.3-Astra', 'visibility': 'list', 'priority': 1,
         'supported_reasoning_levels': [{'effort': 'high', 'description': 'x'}], 'base_instructions': 'long'}
SOL = {'slug': 'gpt-6.2-sol', 'display_name': 'GPT-6.2-Sol', 'visibility': 'list', 'priority': 2}
HIDDEN = {'slug': 'codex-auto-review', 'visibility': 'hide', 'priority': 13}


class Base(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = folder
        self.home = folder / 'codex'
        self.home.mkdir()
        self.binary = folder / 'codex-bin'
        self.binary.write_text('#!/bin/sh\nexit 1\n')
        self.binary.chmod(self.binary.stat().st_mode | stat.S_IXUSR)
        self.enterContext(mock.patch.dict(os.environ, TETHER_CODEX_BIN=str(self.binary), CODEX_HOME=str(self.home)))
        self.enterContext(mock.patch.object(paths, 'CACHE', folder / 'cache'))
        self.enterContext(mock.patch.object(codex_models, 'OWNER', True))
        self.enterContext(mock.patch.object(codex_models, '_MEMORY', None))
        self.enterContext(mock.patch.dict(codex_models._RUNNING, clear=True))
        self.clock = 1000.0
        self.enterContext(mock.patch.object(codex_models, '_now', side_effect=lambda: self.clock))
        self.version = '0.177.3'
        self.catalog = [ASTRA, SOL, HIDDEN]
        self.calls = []
        self.broken = False
        self.enterContext(mock.patch.object(codex_models, '_run', side_effect=self.run_codex))

    def tearDown(self):
        self.settle()

    def run_codex(self, command, timeout, env=None):
        self.calls.append(command[1:])
        if command[1:] == ['--version']:
            return None if self.version is None else f'codex-cli {self.version}\n'
        self.assertEqual(command[1:], ['debug', 'models'])
        self.assertEqual(env['CODEX_HOME'], str(self.home))
        return None if self.broken else json.dumps({'models': self.catalog})

    def write_cache(self, rows, client_version=None):
        data = {'models': rows}
        if client_version is not None:
            data['client_version'] = client_version
        (self.home / 'models_cache.json').write_text(json.dumps(data))

    def runs(self):
        self.settle()
        return sum(call == ['debug', 'models'] for call in self.calls)

    def settle(self):
        """Wait for the refresh threads that rows() left running."""
        for done in list(codex_models._RUNNING.values()):
            self.assertTrue(done.wait(5))

    def slugs(self, **options):
        return [row['slug'] for row in codex_models.rows(**options)]

    def state(self):
        return json.loads((paths.CACHE / codex_models.STATE).read_text())


class InstalledCatalog(Base):
    def test_cache_from_an_old_codex_gives_the_installed_codex_catalog(self):
        self.write_cache([SOL], '0.170.0')
        self.assertEqual(self.slugs(), ['gpt-6.3-astra', 'gpt-6.2-sol', 'codex-auto-review'])
        self.assertEqual([row['slug'] for row in codex_level.models()], ['gpt-6.3-astra', 'gpt-6.2-sol'])
        self.assertEqual(codex_level.models()[0], {'slug': 'gpt-6.3-astra', 'name': 'GPT-6.3-Astra',
                                                   'efforts': ['high'], 'fast': False})

    def test_cache_without_a_client_version_or_from_a_newer_codex_is_a_mismatch(self):
        for client in (None, '0.178.0', ''):
            with self.subTest(client=client):
                (paths.CACHE / codex_models.STATE).unlink(missing_ok=True)
                self.write_cache([SOL], client)
                self.assertEqual(self.slugs()[0], 'gpt-6.3-astra')

    def test_matching_cache_is_used_without_debug_models(self):
        self.write_cache([SOL], self.version)
        self.assertEqual(codex_models.rows(), [SOL])
        self.assertEqual(self.runs(), 0)

    def test_matching_cache_without_a_catalog_is_refreshed(self):
        for content in ({'client_version': self.version, 'models': None}, {'client_version': self.version}):
            with self.subTest(content=content):
                (paths.CACHE / codex_models.STATE).unlink(missing_ok=True)
                (self.home / 'models_cache.json').write_text(json.dumps(content))
                self.assertEqual(self.slugs()[0], 'gpt-6.3-astra')

    def test_an_empty_catalog_from_codex_is_an_answer(self):
        self.write_cache([SOL], '0.170.0')
        self.catalog = []
        self.assertEqual(codex_models.rows(), [])
        self.assertEqual(codex_models.rows(), [])
        self.assertEqual(self.runs(), 1)

    def test_stored_answer_keeps_only_the_fields_callers_use(self):
        self.write_cache([SOL], '0.170.0')
        codex_models.rows()
        stored = next(iter(self.state()['catalogs'].values()))['models'][0]
        self.assertEqual(stored, {'slug': 'gpt-6.3-astra', 'display_name': 'GPT-6.3-Astra', 'visibility': 'list',
                                  'priority': 1, 'supported_reasoning_levels': [{'effort': 'high'}]})

    def test_answer_is_reused_until_the_ttl_ends_then_refreshed_behind_the_old_one(self):
        self.write_cache([SOL], '0.170.0')
        codex_models.rows()
        self.clock += codex_models.TTL - 1
        codex_models.rows()
        self.assertEqual(self.runs(), 1)
        self.catalog = [SOL]
        self.clock += 2
        self.assertEqual(self.slugs()[0], 'gpt-6.3-astra')  # the old answer at once, while the refresh runs
        self.assertEqual(self.runs(), 2)
        self.assertEqual(codex_models.rows(), [SOL])

    def test_failed_run_keeps_the_last_good_list_and_waits_before_a_retry(self):
        self.write_cache([SOL], '0.170.0')
        codex_models.rows()
        self.broken = True
        self.clock += codex_models.TTL + 1
        self.assertEqual(self.slugs()[0], 'gpt-6.3-astra')
        self.assertEqual(self.runs(), 2)
        self.clock += codex_models.RETRY - 1
        self.assertEqual(self.slugs()[0], 'gpt-6.3-astra')
        self.assertEqual(self.runs(), 2)
        self.clock += 2
        codex_models.rows()
        self.assertEqual(self.runs(), 3)

    def test_retry_counts_from_the_end_of_a_slow_failure(self):
        self.write_cache([SOL], '0.170.0')
        original = self.run_codex

        def slow(command, timeout, env=None):
            result = original(command, timeout, env)
            if command[1:] == ['debug', 'models']:
                self.clock += codex_models.RUN_TIMEOUT
            return result
        self.broken = True
        with mock.patch.object(codex_models, '_run', side_effect=slow):
            codex_models.rows()
            self.clock += codex_models.RETRY - 1
            codex_models.rows()
            self.assertEqual(self.runs(), 1)

    def test_failed_first_run_falls_back_to_the_cache(self):
        self.write_cache([SOL], '0.170.0')
        self.broken = True
        self.assertEqual(codex_models.rows(), [SOL])
        self.assertEqual(codex_models.rows(), [SOL])
        self.assertEqual(self.runs(), 1)

    def test_bad_debug_output_is_a_failure(self):
        self.write_cache([SOL], '0.170.0')
        for output in ('not json', '[]', '{"models": {}}', '{"models": null}', '{"models": [{"slug": 5}]}'):
            with self.subTest(output=output), mock.patch.object(codex_models, '_run', side_effect=lambda command, *_, **__:
                                                                 'codex-cli 0.177.3' if command[1] == '--version' else output):
                (paths.CACHE / codex_models.STATE).unlink(missing_ok=True)
                self.assertEqual(codex_models.rows(), [SOL])

    def test_no_codex_or_unknown_version_reads_the_cache_as_it_is(self):
        self.write_cache([SOL], '0.170.0')
        with mock.patch.dict(os.environ, TETHER_CODEX_BIN=str(self.binary.parent / 'missing')), \
                mock.patch.object(codex_models.shutil, 'which', return_value=None):
            self.assertEqual(codex_models.rows(), [SOL])
        self.version = 'unknown'
        self.assertEqual(codex_models.rows(), [SOL])
        self.assertEqual(self.runs(), 0)

    def test_both_cache_shapes_and_bad_caches(self):
        (self.home / 'models_cache.json').write_text(json.dumps([SOL]))
        self.assertEqual(self.slugs()[0], 'gpt-6.3-astra')  # a bare list has no client_version
        with mock.patch.object(codex_models, 'installed_version', return_value=None):
            self.assertEqual(codex_models.rows(), [SOL])
            for content in ('bad', 'null', '{"models": 4}'):
                (self.home / 'models_cache.json').write_text(content)
                self.assertEqual(codex_models.rows(), [])

    def test_one_version_per_codex_home_is_kept(self):
        self.write_cache([SOL], '0.170.0')
        codex_models.rows()
        self.version = '0.178.0'
        (paths.CACHE / codex_models.STATE).write_text(json.dumps(dict(self.state(), binary={})))
        codex_models.rows()
        self.assertEqual(list(self.state()['catalogs']), [f'{self.home}\n0.178.0'])

    def test_concurrent_callers_share_one_run(self):
        self.write_cache([SOL], '0.170.0')
        codex_models.installed_version()
        release = threading.Event()
        joined = threading.Semaphore(0)
        original, once = self.run_codex, codex_models._once

        def slow(command, timeout, env=None):
            release.wait(5)
            return original(command, timeout, env)

        def join(*args):
            done = once(*args)
            joined.release()
            return done
        results = []
        with mock.patch.object(codex_models, '_run', side_effect=slow), \
                mock.patch.object(codex_models, '_once', side_effect=join):
            threads = [threading.Thread(target=lambda: results.append(self.slugs()[0])) for _ in range(4)]
            for thread in threads:
                thread.start()
            for _ in threads:  # a caller that comes after the run has ended starts its own
                self.assertTrue(joined.acquire(timeout=5))
            release.set()
            for thread in threads:
                thread.join(10)
        self.assertEqual(self.runs(), 1)
        self.assertEqual(results, ['gpt-6.3-astra'] * 4)

    def test_a_thread_that_cannot_start_leaves_no_pending_run(self):
        self.write_cache([SOL], '0.170.0')
        codex_models.installed_version()
        with mock.patch.object(codex_models.threading.Thread, 'start', side_effect=RuntimeError):
            self.assertEqual(codex_models.rows(), [SOL])
        self.assertEqual(codex_models._RUNNING, {})
        self.assertEqual(self.slugs()[0], 'gpt-6.3-astra')


class OneDeadline(Base):
    def test_a_cold_caller_waits_once_in_total_and_shares_the_version_probe(self):
        self.write_cache([SOL], '0.170.0')
        release = threading.Event()
        original = self.run_codex

        started_runs = []

        def blocked(command, timeout, env=None):
            started_runs.append(command[1:])
            release.wait(10)
            return original(command, timeout, env)
        try:
            with mock.patch.object(codex_models, '_run', side_effect=blocked):
                started = time.monotonic()
                results = []
                threads = [threading.Thread(target=lambda: results.append(codex_models.rows(wait=0.2)))
                           for _ in range(2)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(5)
                self.assertLess(time.monotonic() - started, 2)
                self.assertEqual(results, [[SOL], [SOL]])
                self.assertEqual(started_runs, [['--version']])
        finally:
            release.set()
        self.settle()


class ShortLivedProcess(Base):
    """The prompt hooks and agent CLIs: not the owner. They never start Codex."""

    def test_no_owner_starts_nothing_and_uses_the_stored_answer(self):
        self.write_cache([SOL], '0.170.0')
        with mock.patch.object(codex_models, 'OWNER', False):
            self.assertEqual(codex_models.rows(), [SOL])  # nothing stored yet: the cache as it is
        self.assertEqual(self.calls, [])
        codex_models.rows()  # the server stores the version and the catalog
        self.settle()
        self.calls.clear()
        self.clock += codex_models.TTL * 10  # old answers of the same binary and version still count
        with mock.patch.object(codex_models, 'OWNER', False):
            self.assertEqual(self.slugs()[0], 'gpt-6.3-astra')
        self.assertEqual(self.calls, [])

    def test_no_owner_ignores_the_version_of_a_changed_binary(self):
        self.write_cache([SOL], '0.170.0')
        codex_models.rows()
        self.settle()
        os.utime(self.binary, ns=(1, 1))
        with mock.patch.object(codex_models, 'OWNER', False):
            self.assertEqual(codex_models.rows(), [SOL])
        self.assertEqual(self.runs(), 1)


class State(Base):
    def test_malformed_state_never_reaches_callers(self):
        self.write_cache([SOL], '0.170.0')
        codex_models.rows()
        self.settle()
        key = f'{self.home}\n{self.version}'
        state = self.state()
        state['catalogs'][key]['models'][0]['additional_speed_tiers'] = 5
        state['catalogs'][key]['models'][0]['priority'] = 'first'
        (paths.CACHE / codex_models.STATE).write_text(json.dumps(state))
        with mock.patch.object(codex_models, 'OWNER', False):
            self.assertEqual(codex_level.models()[0]['fast'], False)
        state['catalogs'][key]['checked'] = 10 ** 400
        state['binary']['checked'] = 10 ** 400
        (paths.CACHE / codex_models.STATE).write_text(json.dumps(state))
        with mock.patch.object(codex_models, 'OWNER', False):
            self.assertEqual(codex_models.rows(), [SOL])
        self.assertEqual(self.slugs()[0], 'gpt-6.3-astra')  # the owner reads both again
        (paths.CACHE / codex_models.STATE).write_text('[' * 100000 + ']' * 100000)
        self.assertEqual(codex_models._load(), {})

    def test_unwritable_cache_keeps_answers_in_memory(self):
        (self.folder / 'file').write_text('')
        self.write_cache([SOL], '0.170.0')
        with mock.patch.object(paths, 'CACHE', self.folder / 'file' / 'cache'):
            self.assertEqual(self.slugs()[0], 'gpt-6.3-astra')
            self.assertEqual(self.slugs()[0], 'gpt-6.3-astra')
            self.assertEqual(self.runs(), 1)
            self.assertEqual(self.calls.count(['--version']), 1)

    def test_writers_wait_for_the_lock_of_another_process(self):
        paths.CACHE.mkdir(parents=True)
        with codex_models.file_lock.exclusive(paths.CACHE / codex_models.LOCK, legacy=False):
            writer = threading.Thread(target=codex_models._update, args=(lambda state: state.update(a=1),))
            writer.start()
            writer.join(0.2)
            self.assertTrue(writer.is_alive())
        writer.join(5)
        self.assertEqual(self.state(), {'a': 1})

    def test_two_homes_refreshed_together_keep_both_answers(self):
        other = self.folder / 'other'
        other.mkdir()
        for folder in (self.home, other):
            (folder / 'models_cache.json').write_text(json.dumps({'models': [SOL], 'client_version': '0.170.0'}))
        codex_models.installed_version()
        self.enterContext(mock.patch.object(codex_models, '_run', side_effect=lambda command, timeout, env=None:
                                            json.dumps({'models': self.catalog})))
        threads = [threading.Thread(target=codex_models.rows, args=(folder,)) for folder in (self.home, other)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        self.assertEqual(sorted(self.state()['catalogs']), sorted(f'{folder}\n{self.version}'
                                                                  for folder in (self.home, other)))


class Version(Base):
    def test_version_is_read_once_until_the_binary_changes_or_the_ttl_ends(self):
        self.assertEqual(codex_models.installed_version(), self.version)
        self.clock += 1
        self.assertEqual(codex_models.installed_version(), self.version)
        self.assertEqual(self.calls, [['--version']])
        os.utime(self.binary, ns=(1, 1))
        codex_models.installed_version()
        self.assertEqual(len(self.calls), 2)
        self.clock += codex_models.VERSION_TTL
        codex_models.installed_version()
        self.settle()
        self.assertEqual(len(self.calls), 3)

    def test_failed_probe_of_the_same_binary_keeps_the_version_and_backs_off(self):
        self.write_cache([SOL], '0.170.0')
        codex_models.rows()
        self.settle()
        self.version = None  # `codex --version` times out from now on
        self.clock += codex_models.VERSION_TTL + 1
        self.assertEqual(self.slugs()[0], 'gpt-6.3-astra')
        self.settle()
        self.assertEqual(codex_models.installed_version(), '0.177.3')
        self.clock += codex_models.RETRY - 1
        codex_models.installed_version()
        self.assertEqual(self.calls.count(['--version']), 2)


class Run(unittest.TestCase):
    def test_unit_tests_never_find_the_real_codex(self):
        self.assertIsNone(codex_models.executable())

    def test_timeout_kills_the_process_group(self):
        started = time.monotonic()
        self.assertIsNone(codex_models._run(['sh', '-c', 'sleep 30 & sleep 30'], 0.3))
        self.assertLess(time.monotonic() - started, 5)

    @unittest.skipUnless(shutil.which('setsid'), 'needs setsid')
    def test_timeout_does_not_wait_for_a_descendant_outside_the_group(self):
        started = time.monotonic()
        self.assertIsNone(codex_models._run(['sh', '-c', 'setsid sleep 4 & sleep 30'], 0.3))
        self.assertLess(time.monotonic() - started, 3)

    def test_output_and_exit_code(self):
        self.assertEqual(codex_models._run(['sh', '-c', 'echo codex-cli 1.2.3'], 5), 'codex-cli 1.2.3\n')
        self.assertIsNone(codex_models._run(['sh', '-c', 'echo x; exit 2'], 5))
        self.assertIsNone(codex_models._run(['/nonexistent/codex'], 5))


if __name__ == '__main__':
    unittest.main()

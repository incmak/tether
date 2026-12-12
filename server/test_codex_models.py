import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
import json
import os
from pathlib import Path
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
        self.home = folder / 'codex'
        self.home.mkdir()
        self.binary = folder / 'codex-bin'
        self.binary.write_text('#!/bin/sh\nexit 1\n')
        self.binary.chmod(self.binary.stat().st_mode | stat.S_IXUSR)
        self.enterContext(mock.patch.dict(os.environ, TETHER_CODEX_BIN=str(self.binary), CODEX_HOME=str(self.home)))
        self.enterContext(mock.patch.object(paths, 'CACHE', folder / 'cache'))
        self.version = '0.177.3'
        self.catalog = [ASTRA, SOL, HIDDEN]
        self.calls = []
        self.broken = False
        self.enterContext(mock.patch.object(codex_models, '_run', side_effect=self.run_codex))

    def run_codex(self, command, timeout, env=None):
        self.calls.append(command[1:])
        if command[1:] == ['--version']:
            return f'codex-cli {self.version}\n'
        self.assertEqual(command[1:], ['debug', 'models'])
        self.assertEqual(env['CODEX_HOME'], str(self.home))
        return None if self.broken else json.dumps({'models': self.catalog})

    def write_cache(self, rows, client_version=None):
        data = {'models': rows}
        if client_version is not None:
            data['client_version'] = client_version
        (self.home / 'models_cache.json').write_text(json.dumps(data))

    def runs(self):
        return sum(call == ['debug', 'models'] for call in self.calls)


class InstalledCatalog(Base):
    def test_cache_from_an_old_codex_gives_the_installed_codex_catalog(self):
        self.write_cache([SOL], '0.170.0')
        self.assertEqual([row['slug'] for row in codex_models.rows()], ['gpt-6.3-astra', 'gpt-6.2-sol',
                                                                        'codex-auto-review'])
        self.assertEqual([row['slug'] for row in codex_level.models()], ['gpt-6.3-astra', 'gpt-6.2-sol'])
        self.assertEqual(codex_level.models()[0], {'slug': 'gpt-6.3-astra', 'name': 'GPT-6.3-Astra',
                                                   'efforts': ['high'], 'fast': False})

    def test_cache_without_a_client_version_or_from_a_newer_codex_is_a_mismatch(self):
        for client in (None, '0.178.0', ''):
            with self.subTest(client=client):
                (paths.CACHE / codex_models.STATE).unlink(missing_ok=True)
                self.write_cache([SOL], client)
                self.assertEqual(codex_models.rows()[0]['slug'], 'gpt-6.3-astra')

    def test_matching_cache_is_used_without_debug_models(self):
        self.write_cache([SOL], self.version)
        self.assertEqual(codex_models.rows(), [SOL])
        self.assertEqual(self.runs(), 0)

    def test_stored_answer_keeps_only_the_fields_callers_use(self):
        self.write_cache([SOL], '0.170.0')
        codex_models.rows()
        state = json.loads((paths.CACHE / codex_models.STATE).read_text())
        stored = next(iter(state['catalogs'].values()))['models'][0]
        self.assertEqual(stored, {'slug': 'gpt-6.3-astra', 'display_name': 'GPT-6.3-Astra', 'visibility': 'list',
                                  'priority': 1, 'supported_reasoning_levels': [{'effort': 'high'}]})

    def test_answer_is_reused_until_the_ttl_ends(self):
        self.write_cache([SOL], '0.170.0')
        codex_models.rows(now=1000)
        codex_models.rows(now=1000 + codex_models.TTL - 1)
        self.assertEqual(self.runs(), 1)
        self.catalog = [SOL]
        self.assertEqual(codex_models.rows(now=1000 + codex_models.TTL + 1), [SOL])
        self.assertEqual(self.runs(), 2)

    def test_failed_run_keeps_the_last_good_list_and_waits_before_a_retry(self):
        self.write_cache([SOL], '0.170.0')
        codex_models.rows(now=1000)
        self.broken = True
        later = 1000 + codex_models.TTL + 1
        self.assertEqual(codex_models.rows(now=later)[0]['slug'], 'gpt-6.3-astra')
        self.assertEqual(codex_models.rows(now=later + codex_models.RETRY - 1)[0]['slug'], 'gpt-6.3-astra')
        self.assertEqual(self.runs(), 2)
        codex_models.rows(now=later + codex_models.RETRY + 1)
        self.assertEqual(self.runs(), 3)

    def test_failed_first_run_falls_back_to_the_cache(self):
        self.write_cache([SOL], '0.170.0')
        self.broken = True
        self.assertEqual(codex_models.rows(), [SOL])
        self.assertEqual(codex_models.rows(), [SOL])
        self.assertEqual(self.runs(), 1)

    def test_bad_debug_output_is_a_failure(self):
        self.write_cache([SOL], '0.170.0')
        for output in ('not json', '[]', '{"models": {}}', '{"models": [{"slug": 5}]}'):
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
        self.assertEqual(codex_models.rows()[0]['slug'], 'gpt-6.3-astra')  # a bare list has no client_version
        with mock.patch.object(codex_models, 'installed_version', return_value=None):
            self.assertEqual(codex_models.rows(), [SOL])
            for content in ('bad', 'null', '{"models": 4}'):
                (self.home / 'models_cache.json').write_text(content)
                self.assertEqual(codex_models.rows(), [])

    def test_one_version_per_codex_home_is_kept(self):
        self.write_cache([SOL], '0.170.0')
        codex_models.rows()
        self.version = '0.178.0'
        (paths.CACHE / codex_models.STATE).write_text(json.dumps(
            dict(json.loads((paths.CACHE / codex_models.STATE).read_text()), binary={})))
        codex_models.rows()
        keys = list(json.loads((paths.CACHE / codex_models.STATE).read_text())['catalogs'])
        self.assertEqual(keys, [f'{self.home}\n0.178.0'])

    def test_concurrent_callers_share_one_run(self):
        self.write_cache([SOL], '0.170.0')
        codex_models.installed_version()
        release = threading.Event()
        original = self.run_codex

        def slow(command, timeout, env=None):
            release.wait(5)
            return original(command, timeout, env)
        results = []
        with mock.patch.object(codex_models, '_run', side_effect=slow):
            threads = [threading.Thread(target=lambda: results.append(codex_models.rows()[0]['slug'])) for _ in range(4)]
            for thread in threads:
                thread.start()
            release.set()
            for thread in threads:
                thread.join(10)
        self.assertEqual(self.runs(), 1)
        self.assertEqual(results, ['gpt-6.3-astra'] * 4)


class Version(Base):
    def test_version_is_read_once_until_the_binary_changes_or_the_ttl_ends(self):
        self.assertEqual(codex_models.installed_version(now=1000), self.version)
        self.assertEqual(codex_models.installed_version(now=1001), self.version)
        self.assertEqual(self.calls, [['--version']])
        os.utime(self.binary, ns=(1, 1))
        codex_models.installed_version(now=1002)
        self.assertEqual(len(self.calls), 2)
        codex_models.installed_version(now=1002 + codex_models.VERSION_TTL)
        self.assertEqual(len(self.calls), 3)



class Run(unittest.TestCase):
    def test_unit_tests_never_find_the_real_codex(self):
        self.assertIsNone(codex_models.executable())

    def test_timeout_kills_the_process_group(self):
        started = time.monotonic()
        self.assertIsNone(codex_models._run(['sh', '-c', 'sleep 30 & sleep 30'], 0.3))
        self.assertLess(time.monotonic() - started, 5)

    def test_output_and_exit_code(self):
        self.assertEqual(codex_models._run(['sh', '-c', 'echo codex-cli 1.2.3'], 5), 'codex-cli 1.2.3\n')
        self.assertIsNone(codex_models._run(['sh', '-c', 'echo x; exit 2'], 5))
        self.assertIsNone(codex_models._run(['/nonexistent/codex'], 5))


if __name__ == '__main__':
    unittest.main()

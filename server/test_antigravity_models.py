"""Antigravity model-cache tests use a fake executable and an injected runner."""
import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import antigravity_models as catalog
import antigravity_provider as provider
import paths


GOOGLE_STDOUT = (Path(__file__).parent / 'fixtures/antigravity_1.5.25_models/google_starter.txt').read_bytes()
GOOGLE_ROWS = [{'id': f'gemini-4-hydrogen-{effort}', 'label': f'Gemini 4 Hydrogen ({label})'}
               for effort, label in [('high', 'High'), ('xhigh', 'XHigh'), ('medium', 'Medium'), ('low', 'Low')]]
GEMINI_STDOUT = b'gemini-test\tGemini Test\n'
GEMINI_ROWS = [{'id': 'gemini-test', 'label': 'Gemini Test'}]
EMAIL = 'starter@example.test'
KEY = b'fake-key-for-model-list-tests'


def completed(stdout=GOOGLE_STDOUT, code=0):
    return subprocess.CompletedProcess([], code, stdout, b'Fetching available models...\n')


class AntigravityModelsTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cache, config = home / 'cache', home / 'config'
        self.enterContext(patch.multiple(paths, HOME=home, CACHE=cache, CONFIG=config))
        self.enterContext(patch.multiple(provider, FILE=cache / 'antigravity_provider.json',
                                         KEY_FILE=config / 'gemini-api-key'))
        self.enterContext(patch.multiple(catalog, _jobs={}, _retry_at={}, _worker=None))
        self.enterContext(patch.object(provider.shutil, 'which', return_value=None))
        self.runner = self.enterContext(patch.object(catalog, '_run', return_value=completed()))
        self.clock = self.enterContext(patch.object(catalog, 'time', Mock()))
        self.clock.time.return_value = 1000
        self.clock.monotonic.return_value = 200
        self.binary = home / '.local/bin/agy'
        self.binary.parent.mkdir(parents=True)
        self.binary.touch(mode=0o700)
        self.token = home / '.gemini/antigravity-cli/antigravity-oauth-token'
        self.token.parent.mkdir(parents=True)
        self.set_email(EMAIL)
        self.file = cache / 'antigravity_models.json'
        self.addCleanup(self.join_worker)

    def set_email(self, email):
        self.token.write_text(json.dumps({'id_token_email': email}))

    def write_cache(self, age=0):
        self.file.parent.mkdir(exist_ok=True)
        self.file.write_text(json.dumps({
            catalog.identity(): {'models': GOOGLE_ROWS, 'at': self.clock.time.return_value - age},
        }))

    def join_worker(self):
        worker = catalog._worker
        if worker is not None:
            worker.join()

    def block_runner(self, result):
        release = threading.Event()
        self.addCleanup(release.set)
        started = threading.Event()

        def run(*args, **kwargs):
            started.set()
            if not release.wait(timeout=5):
                raise subprocess.TimeoutExpired(args[0], 5)
            return result

        self.runner.side_effect = run
        return started, release

    def test_warm_parses_google_fixture_in_order_and_writes_private_cache(self):
        started, release = self.block_runner(completed(b'\n' + GOOGLE_STDOUT + b'\n'))
        catalog.warm()
        self.assertTrue(started.wait(timeout=5))
        self.assertTrue(catalog.loading())
        self.assertEqual(catalog.models(), [])
        release.set()
        self.join_worker()
        self.assertEqual(catalog.models(), GOOGLE_ROWS)
        self.assertFalse(catalog.loading())
        self.runner.assert_called_once_with([str(self.binary), 'models'], stdin=subprocess.DEVNULL,
                                            capture_output=True, timeout=20, cwd=paths.HOME)
        key = catalog.identity()
        self.assertTrue(key.startswith(f'google:{sha256(EMAIL.encode()).hexdigest()[:16]}:'))
        self.assertEqual(json.loads(self.file.read_text()), {key: {'models': GOOGLE_ROWS, 'at': 1000}})
        self.assertNotIn(EMAIL, self.file.read_text())
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)

    def test_fresh_cache_needs_no_runner(self):
        self.write_cache(age=599)
        self.assertEqual(catalog.models(), GOOGLE_ROWS)
        catalog.warm()
        self.runner.assert_not_called()

    def test_concurrent_calls_keep_stale_rows_and_start_one_refresh(self):
        self.write_cache(age=600)
        started, release = self.block_runner(completed(GEMINI_STDOUT))
        ready = threading.Barrier(3, timeout=5)

        def read_models():
            ready.wait()
            return catalog.models()

        with ThreadPoolExecutor(2) as requests:
            reads = [requests.submit(read_models) for _ in range(2)]
            ready.wait()
            for read in reads:
                self.assertEqual(read.result(timeout=5), GOOGLE_ROWS)
            self.assertTrue(started.wait(timeout=5))
            self.assertFalse(catalog.loading())
        release.set()
        self.join_worker()
        self.assertEqual(self.runner.call_count, 1)
        self.assertEqual(catalog.models(), GEMINI_ROWS)

    def test_failed_refreshes_preserve_the_whole_cache_and_back_off(self):
        self.write_cache(age=600)
        previous = self.file.read_bytes()
        failures = (completed(b'bad line'), completed(GOOGLE_STDOUT + b'id\ttoo\tmany tabs\n'),
                    completed(b'\n'), completed(code=1), subprocess.TimeoutExpired(['agy', 'models'], 20),
                    OSError('unavailable'), completed(GOOGLE_STDOUT * 2),
                    completed(b''.join(f'gemini-{i}\tModel\n'.encode() for i in range(65))),
                    completed(b'id\tinvalid\rlabel\n'), completed(b'id\t\xff\n'))
        for count, failure in enumerate(failures, 1):
            with self.subTest(count=count):
                if isinstance(failure, Exception):
                    self.runner.side_effect = failure
                else:
                    self.runner.side_effect = None
                    self.runner.return_value = failure
                self.assertEqual(catalog.models(), GOOGLE_ROWS)
                self.join_worker()
                self.assertEqual(self.runner.call_count, count)
                self.assertEqual(self.file.read_bytes(), previous)
                self.clock.monotonic.return_value += 59
                catalog.warm()
                self.assertEqual(self.runner.call_count, count)
                self.clock.monotonic.return_value += 1

    def test_gemini_argv_and_identity_follow_the_current_key(self):
        self.write_cache()
        google = catalog.identity()
        provider._write(provider.KEY_FILE, KEY)
        provider.choose('gemini')
        seen = []

        def run(argv, **options):
            copy = Path(argv[2])
            seen.append((argv, options, copy.read_bytes(), oct(copy.stat().st_mode & 0o777), copy))
            return completed(GEMINI_STDOUT)
        self.runner.side_effect = run
        self.assertEqual(catalog.models(), [])
        self.join_worker()
        gemini = catalog.identity()
        self.assertTrue(gemini.startswith(f'gemini:{sha256(KEY).hexdigest()[:16]}:'))
        self.assertEqual(catalog.models(), GEMINI_ROWS)
        script = Path(catalog.__file__).with_name('agy_gemini.sh')
        (argv, options, copied, mode, copy), = seen
        self.assertEqual(argv, ['sh', str(script), str(copy), 'models'])
        self.assertNotEqual(copy, provider.KEY_FILE)
        self.assertEqual((copied, mode), (KEY, '0o600'))
        self.assertFalse(copy.exists())
        self.assertEqual(options, dict(stdin=subprocess.DEVNULL, capture_output=True, timeout=20, cwd=paths.HOME))
        raw = self.file.read_text()
        self.assertEqual(set(json.loads(raw)), {google, gemini})
        self.assertNotIn(KEY.decode(), raw)
        self.assertNotIn(EMAIL, raw)
        provider._write(provider.KEY_FILE, b'different-fake-key')
        self.assertNotEqual(catalog.identity(), gemini)
        self.assertEqual(catalog.models(), [])
        self.join_worker()
        provider.choose('google')
        self.assertEqual(catalog.models(), GOOGLE_ROWS)

    def test_vertex_refresh_uses_the_launcher_and_keeps_its_list_separate(self):
        self.write_cache()
        google = catalog.identity()
        key = paths.HOME / 'fake key.json'
        config = paths.HOME / 'fake.env'
        key.touch()
        config.write_text(f'GOOGLE_APPLICATION_CREDENTIALS={key}\nTETHER_FRIDAY_GCP_PROJECT=fake-project\n')
        self.runner.return_value = completed(GEMINI_STDOUT)
        run = subprocess.run

        def wait_for_launcher(*args, timeout=None, **options):
            return run(*args, **options)  # the real launcher, without the 5 s limit that a loaded host can pass

        with patch.dict(os.environ, {'TETHER_FRIDAY_ENV': str(config)}), \
                patch.object(subprocess, 'run', wait_for_launcher):
            self.assertEqual(catalog.models(provider.VERTEX), [])
            self.join_worker()
            vertex = catalog.identity(provider.VERTEX)
            digest = sha256(os.fsencode(key) + b'\0fake-project').hexdigest()[:16]
            self.assertEqual(vertex, f'vertex:{digest}:{google.rsplit(":", 1)[1]}')
            self.assertEqual(catalog.models(provider.VERTEX), GEMINI_ROWS)
            self.assertEqual(catalog.models(), GOOGLE_ROWS)
            config.write_text(config.read_text().replace('fake-project', 'another-project'))
            self.assertNotEqual(catalog.identity(provider.VERTEX), vertex)
        self.runner.assert_called_once_with([sys.executable, '-I', str(provider.VERTEX_LAUNCHER), 'models'],
                                            stdin=subprocess.DEVNULL, capture_output=True, timeout=20, cwd=paths.HOME)
        raw = self.file.read_text()
        self.assertEqual(set(json.loads(raw)), {google, vertex})
        for value in (str(key), 'fake-project'):
            self.assertNotIn(value, raw)

    def test_a_list_for_the_sign_in_that_is_not_current_still_publishes(self):
        # The catalog asks for every sign-in's list: Google while the key is chosen, and the key while Google is.
        provider._write(provider.KEY_FILE, KEY)
        provider.choose('gemini')
        self.assertEqual(catalog.models(None), [])
        self.join_worker()
        self.assertEqual(catalog.models(None), GOOGLE_ROWS)
        provider.choose('google')
        self.runner.return_value = completed(GEMINI_STDOUT)
        self.assertEqual(catalog.models(provider.GEMINI_KEY), [])
        self.join_worker()
        self.assertEqual(catalog.models(provider.GEMINI_KEY), GEMINI_ROWS)
        self.assertEqual(self.runner.call_count, 2)

    def test_key_replaced_during_a_refresh_files_the_list_under_the_key_that_ran(self):
        provider._write(provider.KEY_FILE, KEY)
        provider.choose('gemini')
        used = []

        def run(argv, **options):
            used.append(Path(argv[2]).read_bytes())
            provider._write(provider.KEY_FILE, b'other-fake-key-bbbbbbbbbbbb')  # B arrives mid-run, then A returns
            provider._write(provider.KEY_FILE, KEY)
            return completed(GEMINI_STDOUT)
        self.runner.side_effect = run
        first = catalog.identity()
        self.assertEqual(catalog.models(), [])
        self.join_worker()
        self.assertEqual(used, [KEY])
        self.assertEqual(set(json.loads(self.file.read_text())), {first})
        self.assertEqual(catalog.models(), GEMINI_ROWS)

    def test_binary_update_invalidates_a_fresh_list(self):
        self.write_cache()
        previous = catalog.identity()
        self.binary.write_bytes(b'new version of agy')
        self.assertNotEqual(catalog.identity(), previous)
        self.assertEqual(catalog.models(), [])
        self.join_worker()
        self.assertEqual(self.runner.call_count, 1)
        self.assertEqual(catalog.models(), GOOGLE_ROWS)

    def test_each_email_gets_its_own_list_and_oldest_identities_are_dropped(self):
        identities = []
        for index in range(6):
            self.set_email(f'user{index}@example.test')
            self.clock.time.return_value = 1000 + index
            identities.append(catalog.identity())
            self.assertEqual(catalog.models(), [])
            self.join_worker()
            self.assertEqual(catalog.models(), GOOGLE_ROWS)
        self.assertEqual(set(json.loads(self.file.read_text())), set(identities[-4:]))

    def test_sign_in_change_during_refresh_does_not_publish_under_the_old_identity(self):
        started, release = self.block_runner(completed())
        self.assertEqual(catalog.models(), [])
        self.assertTrue(started.wait(timeout=5))
        worker = catalog._worker
        previous = catalog.identity()
        self.set_email('another@example.test')
        self.assertTrue(catalog.loading())  # the new sign-in's list is queued behind the running one
        self.assertEqual(catalog.models(), [])
        self.assertIs(catalog._worker, worker)
        self.assertEqual(self.runner.call_count, 1)
        release.set()
        self.join_worker()
        self.assertEqual(self.runner.call_count, 2)
        self.assertNotIn(previous, json.loads(self.file.read_text()))
        self.assertEqual(catalog.models(), GOOGLE_ROWS)

    def test_missing_or_invalid_credentials_never_call_the_runner(self):
        self.token.unlink()
        self.assertIsNone(catalog.identity())
        self.assertEqual(catalog.models(), [])
        for content in ('invalid JSON', '{}', '{"id_token_email": 3}'):
            self.token.write_text(content)
            self.assertIsNone(catalog.identity())
            self.assertEqual(catalog.models(), [])
        provider._write_choice('gemini', False)
        self.set_email(EMAIL)
        self.assertIsNone(catalog.identity())
        self.assertEqual(catalog.models(), [])
        catalog.warm()
        self.assertFalse(catalog.loading())
        self.runner.assert_not_called()
        self.assertFalse(self.file.exists())

    def test_successful_provider_posts_warm_after_the_response(self):
        handler = Mock()
        with patch.object(catalog, 'warm', side_effect=lambda: handler.respond.assert_called_once()), \
                patch.object(provider, '_check_key', return_value=True) as check, \
                patch('approval.require'):  # B1223: the Gemini key choice needs the spend passkey
            for body, choice in (({'key': KEY.decode()}, 'google'), ({'provider': 'gemini'}, 'gemini'),
                                 ({'clear': True}, 'google')):
                with self.subTest(body=list(body)):
                    handler.reset_mock()
                    catalog.warm.reset_mock()
                    provider.post(handler, body)
                    self.assertEqual(handler.respond.call_args.args[0], 200)
                    self.assertEqual(handler.respond.call_args.args[1]['provider'], choice)
                    catalog.warm.assert_called_once_with()
            check.assert_called_once_with(KEY.decode())
            handler.reset_mock()
            catalog.warm.reset_mock()
            provider.post(handler, {'provider': 'gemini'})
            self.assertEqual(handler.respond.call_args.args[0], 400)
            catalog.warm.assert_not_called()

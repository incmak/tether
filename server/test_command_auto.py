import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import command_auto
import file_lock
import paths
import tether_zone


COMMIT = 'a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0'
OTHER_COMMIT = 'deadbeef1234567890abcdef1234567890abcdef'
GOOD_MESSAGE = 'B218: add finished-with-proof verifier\n\nVerified: tests(focused 40 ok) review(codex APPROVED)'
GOOD_DEPLOY = f'- 2026-12-20 18:48 +0530 · {COMMIT[:7]} B218 backend deploy · Verified: tests(focused 40 ok)'


def valid_proof(**overrides):
    base = {
        'commit_hash': COMMIT,
        'commit_message': GOOD_MESSAGE,
        'repo': '/srv/tether',
        'reviewer_approved': True,
        'reviewer_commit': COMMIT,
        'open_ask': False,
        'deploy_required': False,
        'deploy_line': None,
        'newer_commit': False,
    }
    base.update(overrides)
    return base


class FakeHandler:
    def __init__(self, path):
        self.path = path
        self.status = None
        self.payload = None

    def respond(self, status, payload):
        self.status = status
        self.payload = payload


class PositiveVerifiedTests(unittest.TestCase):
    def test_accepts_positive_commit_and_deploy_stamps(self):
        positives = (
            'Verified: tests(server 412 ok)',
            'Fix bug\n\nVerified: live(tab check) tests(focused 40 ok)',
            'Fix bug\r\n\r\nVerified: tests(40 ok) review(codex APPROVED)\r\n\r\nCo-Authored-By: Claude',
            'Fix bug\n\nVerified: live(checked) not-checked(Codex live path)',
            GOOD_DEPLOY,
            '- 2026-12-20 10:00 +0530 · abc1234 UI deploy · Shots: .release-work/shots · Verified: screenshots(4) tests(ok)',
            'Verified: none-such(valid custom kind)',
        )
        for text in positives:
            with self.subTest(text=text):
                self.assertTrue(command_auto.has_positive_verified(text))

    def test_rejects_none_empty_missing_malformed_and_negative_only_stamps(self):
        negatives = (
            None,
            123,
            '',
            '   ',
            'Fix bug without any stamp',
            'Verified:',
            'Verified:   ',
            'Fix bug\n\nVerified:',
            'Fix bug\n\nVerified: none',
            'Fix bug\n\nVerified: none (docs only)',
            'Fix bug\n\nVerified: none(docs only)',
            'Fix bug\n\nVerified: none(docs only) tests(ok)',
            'Fix bug\n\nVerified: NONE (docs only)',
            'Fix bug\n\nVerified: None',
            'Fix bug\n\nVerified: yes',
            'Fix bug\n\nVerified: tested',
            'Fix bug\n\nVerified: tests',
            'Fix bug\n\nVerified: tests()',
            'Fix bug\n\nVerified: tests(   )',
            'Fix bug\n\nVerified: not-checked(everything)',
            'Fix bug\n\nVerified: Verified: tests(ok)',
            'Fix bug\n\nVerified: tests(ok) Verified: none',
            'Fix bug\n\nVerified: tests(ok)\nVerified: none (reverted)',
            f'- 2026-12-20 18:48 +0530 · {COMMIT[:7]} UI deploy · Verified: none (hotfix)',
        )
        for text in negatives:
            with self.subTest(text=text):
                self.assertFalse(command_auto.has_positive_verified(text))


class FinishedWithProofTests(unittest.TestCase):
    def test_eligible_when_all_checks_pass(self):
        result = command_auto.finished_with_proof(**valid_proof())
        self.assertTrue(result['eligible'])
        self.assertTrue(all(result['checks'].values()))
        self.assertIn('passed', result['reason'].lower())

    def test_accepts_prefix_match_at_least_seven_hex_chars_and_sha256(self):
        # 7-char reviewer prefix against 40-char commit
        res_prefix = command_auto.finished_with_proof(**valid_proof(reviewer_commit=COMMIT[:7]))
        self.assertTrue(res_prefix['eligible'])

        # Uppercase hex prefix
        res_upper = command_auto.finished_with_proof(**valid_proof(reviewer_commit=COMMIT[:8].upper()))
        self.assertTrue(res_upper['eligible'])

        # Short commit_hash against full reviewer_commit
        res_short = command_auto.finished_with_proof(**valid_proof(commit_hash=COMMIT[:7], reviewer_commit=COMMIT))
        self.assertTrue(res_short['eligible'])

        # 64-char SHA-256 commit hash
        sha256 = '0123456789abcdef' * 4
        res_sha256 = command_auto.finished_with_proof(**valid_proof(commit_hash=sha256, reviewer_commit=sha256[:12]))
        self.assertTrue(res_sha256['eligible'])

    def test_rejects_verified_none_and_non_line_start_commit_mentions(self):
        for message in (
            'B218: docs\n\nVerified: none',
            'B218: docs\n\nVerified: none (docs only)',
            'B218: docs\n\nVerified: none(docs only)',
            'B218: docs\n\nVerified:',
            'B218: docs without stamp',
            'Document Verified: tests(ok)',
            'Fix\n\n  Verified: tests(ok)',
            'Fix\n\nVerified: not-checked(all)',
        ):
            with self.subTest(message=message):
                result = command_auto.finished_with_proof(**valid_proof(commit_message=message))
                self.assertFalse(result['eligible'])
                self.assertFalse(result['checks']['verified_stamp'])

    def test_rejects_unapproved_or_mismatched_reviewer_hash(self):
        cases = (
            {'reviewer_approved': False},
            {'reviewer_approved': 'APPROVED'},
            {'reviewer_approved': 1},
            {'reviewer_commit': OTHER_COMMIT},
            {'reviewer_commit': COMMIT[:6] + '0'},
            {'reviewer_commit': COMMIT[:6]},  # too short (<7 hex chars)
            {'reviewer_commit': ''},
            {'reviewer_commit': None},
            {'reviewer_commit': 'not-hex-hash'},
        )
        for override in cases:
            with self.subTest(override=override):
                result = command_auto.finished_with_proof(**valid_proof(**override))
                self.assertFalse(result['eligible'])
                self.assertFalse(result['checks']['reviewer_approved'])

    def test_rejects_open_ask_and_non_false_ask_values(self):
        for ask_val in (True, None, 'ask-1', 1):
            with self.subTest(open_ask=ask_val):
                result = command_auto.finished_with_proof(**valid_proof(open_ask=ask_val))
                self.assertFalse(result['eligible'])
                self.assertFalse(result['checks']['no_open_ask'])

    def test_rejects_newer_commit_after_verified_commit(self):
        for newer in (True, None, 1, OTHER_COMMIT):
            with self.subTest(newer_commit=newer):
                result = command_auto.finished_with_proof(**valid_proof(newer_commit=newer))
                self.assertFalse(result['eligible'])
                self.assertFalse(result['checks']['no_newer_commit'])

    def test_deploy_required_accepts_matching_deploy_line(self):
        lines = (
            GOOD_DEPLOY,
            f'- 2026-12-20 18:48 +0530 · {COMMIT} full hash deploy',
            f'2026-12-20 18:48 IST: {COMMIT[:8]}. backend deploy',
            f'- 2026-12-20 18:48 +0530 · {COMMIT[:7]} UI deploy · Shots: .release-work/s · Verified: tests(40 ok)',
        )
        for deploy_line in lines:
            with self.subTest(deploy_line=deploy_line):
                result = command_auto.finished_with_proof(
                    **valid_proof(deploy_required=True, deploy_line=deploy_line)
                )
                self.assertTrue(result['eligible'])
                self.assertTrue(result['checks']['deploy'])

    def test_deploy_required_rejects_missing_mismatched_spoofed_or_unverified_deploy_line(self):
        bad_lines = (
            None,
            '',
            '   ',
            '- 2026-12-20 18:48 +0530 · UI deploy without commit hash · Verified: tests(ok)',
            f'- 2026-12-20 18:48 +0530 · {COMMIT[:6]} too short hash · Verified: tests(ok)',
            f'- 2026-12-20 18:48 +0530 · {OTHER_COMMIT[:7]} different commit · Verified: tests(ok)',
            # Hash appears only in Verified review note, NOT as the deployed commit
            f'- 2026-12-20 18:48 +0530 · {OTHER_COMMIT[:7]} different commit · Verified: review(claude APPROVED {COMMIT[:7]})',
            # Hash appears only in Shots folder path
            f'- 2026-12-20 18:48 +0530 · UI deploy · Shots: .release-work/{COMMIT[:7]}/shots · Verified: tests(ok)',
            # Deployed commit matches, but deploy line is stamped Verified: none
            f'- 2026-12-20 18:48 +0530 · {COMMIT[:7]} UI deploy · Verified: none (skipped)',
            # Multiline injection attempting to sneak a matching commit on a second line
            f'- 2026-12-20 18:48 +0530 · {OTHER_COMMIT[:7]} other\n- 2026-12-20 18:49 +0530 · {COMMIT[:7]} fake',
        )
        for deploy_line in bad_lines:
            with self.subTest(deploy_line=deploy_line):
                result = command_auto.finished_with_proof(
                    **valid_proof(deploy_required=True, deploy_line=deploy_line)
                )
                self.assertFalse(result['eligible'])
                self.assertFalse(result['checks']['deploy'])

    def test_rejects_invalid_commit_hash_and_repo_binding_mismatches(self):
        for bad_hash in ('', None, 'abc123', 'zzzzzzz', COMMIT + '\n'):
            with self.subTest(commit_hash=bad_hash):
                result = command_auto.finished_with_proof(**valid_proof(commit_hash=bad_hash))
                self.assertFalse(result['eligible'])
                self.assertFalse(result['checks']['commit_hash'])

        for bad_repo in ('', '   ', None):
            with self.subTest(repo=bad_repo):
                result = command_auto.finished_with_proof(**valid_proof(repo=bad_repo))
                self.assertFalse(result['eligible'])
                self.assertFalse(result['checks']['repo'])

        # Same repo normalized with trailing slash passes
        same_repo = command_auto.finished_with_proof(
            **valid_proof(
                repo='/srv/tether/',
                reviewer_repo='/srv/tether',
                deploy_required=True,
                deploy_line=GOOD_DEPLOY,
                deploy_repo='/srv/tether/.',
            )
        )
        self.assertTrue(same_repo['eligible'])

        # Mismatched reviewer_repo fails
        diff_reviewer_repo = command_auto.finished_with_proof(
            **valid_proof(reviewer_repo='/srv/other')
        )
        self.assertFalse(diff_reviewer_repo['eligible'])
        self.assertFalse(diff_reviewer_repo['checks']['reviewer_approved'])

        # Mismatched deploy_repo fails
        diff_deploy_repo = command_auto.finished_with_proof(
            **valid_proof(
                deploy_required=True,
                deploy_line=GOOD_DEPLOY,
                deploy_repo='/srv/other',
            )
        )
        self.assertFalse(diff_deploy_repo['eligible'])
        self.assertFalse(diff_deploy_repo['checks']['deploy'])

        # Non-boolean truthy deploy_required fails closed when deploy_line is absent
        non_bool_deploy = command_auto.finished_with_proof(**valid_proof(deploy_required='yes', deploy_line=None))
        self.assertFalse(non_bool_deploy['eligible'])
        self.assertFalse(non_bool_deploy['checks']['deploy'])


class AutoLogFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.directory = self.root / 'command'
        self.enterContext(patch.object(paths, 'CONFIG', self.root))
        self.enterContext(patch.object(file_lock, '_SKIP', set()))
        self.enterContext(patch.object(file_lock, '_WARNED', set()))
        # Fixed reference time: 2026-12-20 12:00:00 UTC
        self.fixed_now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc).timestamp()
        self.enterContext(patch.object(command_auto, '_now', return_value=self.fixed_now))
        self.enterContext(patch.object(tether_zone, 'name', return_value='UTC'))
        self.enterContext(patch.object(tether_zone, 'zone', return_value=ZoneInfo('UTC')))
        command_auto.OBSERVER.reset()
        self.addCleanup(command_auto.OBSERVER.reset)


class AutoLogStoreTests(AutoLogFixture):
    def test_reading_missing_store_returns_empty_without_creating_files(self):
        result = command_auto.read_events()
        self.assertEqual(result['entries'], [])
        self.assertEqual(result['today_count'], 0)
        self.assertEqual(result['zone'], 'UTC')
        self.assertFalse(self.directory.exists())

    def test_append_and_read_round_trip_permissions_and_lock(self):
        real_exclusive = file_lock.exclusive
        real_fsync = os.fsync
        lock_calls = []
        fsync_calls = []

        def spy_exclusive(path, **kwargs):
            lock_calls.append((Path(path), kwargs))
            return real_exclusive(path, **kwargs)

        def spy_fsync(fd):
            fsync_calls.append(fd)
            return real_fsync(fd)

        with patch.object(file_lock, 'exclusive', side_effect=spy_exclusive), \
                patch.object(os, 'fsync', side_effect=spy_fsync):
            saved = command_auto.append({
                'task': 'B218',
                'summary': 'Marked B218 finished with proof',
                'rule': 'Finished with proof',
                'status': 'seen',
                'undo': {'action': 'mark_unseen', 'task': 'B218'},
            })

        self.assertEqual(set(saved.keys()), {'id', 'at', 'task', 'summary', 'rule', 'status', 'undo'})
        self.assertEqual(saved['task'], 'B218')
        self.assertEqual(saved['rule'], 'Finished with proof')
        self.assertEqual(saved['status'], 'seen')
        self.assertEqual(saved['undo'], {'action': 'mark_unseen', 'task': 'B218'})
        self.assertEqual(saved['at'], self.fixed_now)

        log_file = command_auto.log_path()
        self.assertEqual(log_file, self.directory / 'auto-log.jsonl')
        self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(log_file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.directory / '.auto-log.lock').stat().st_mode), 0o200)
        self.assertEqual(len(lock_calls), 1)
        self.assertEqual(lock_calls[0][0], Path(command_auto.LOCK_NAME))
        self.assertIs(lock_calls[0][1].get('legacy'), False)
        self.assertIsInstance(lock_calls[0][1].get('dir_fd'), int)
        self.assertGreaterEqual(len(fsync_calls), 1)

        loaded = command_auto.read_events()
        self.assertEqual(loaded['entries'], [saved])
        self.assertEqual(loaded['today_count'], 1)

    def test_idempotent_append_by_event_id(self):
        first = command_auto.record(
            'B218', 'Applied approval rule', 'Approval rule', event_id='evt-dup-1'
        )
        second = command_auto.record(
            'B218', 'Different summary ignored on duplicate id', 'Approval rule', event_id='evt-dup-1'
        )
        self.assertEqual(first, second)
        lines = command_auto.log_path().read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(lines), 1)

    def test_bounded_retention_caps_at_500_lines_and_keeps_0600(self):
        for i in range(505):
            command_auto.record(
                f'B{i}',
                f'Event number {i}',
                'Goal override',
                at=self.fixed_now - 1000 + i,
                event_id=f'evt-{i:04d}',
            )

        log_file = command_auto.log_path()
        raw_lines = log_file.read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(raw_lines), command_auto.MAX_LINES)
        self.assertEqual(stat.S_IMODE(log_file.stat().st_mode), 0o600)
        # No leftover temp staging files
        self.assertEqual([p.name for p in self.directory.glob('*.tmp')], [])

        ids = [json.loads(line)['id'] for line in raw_lines]
        self.assertEqual(ids[0], 'evt-0005')
        self.assertEqual(ids[-1], 'evt-0504')

        result = command_auto.read_events(limit=500)
        self.assertEqual(len(result['entries']), 500)
        self.assertEqual(result['entries'][0]['id'], 'evt-0504')
        self.assertEqual(result['entries'][-1]['id'], 'evt-0005')

    def test_today_count_excludes_yesterday_and_non_handled_statuses_and_ignores_limit(self):
        midnight = datetime(2026, 12, 20, 0, 0, 0, tzinfo=timezone.utc).timestamp()
        command_auto.record('B1', 'Yesterday event', 'Finished with proof', at=midnight - 1, event_id='yest-1')
        command_auto.record('B2', 'Today ok', 'Finished with proof', status='ok', at=midnight + 10, event_id='tod-1')
        command_auto.record('B3', 'Today applied', 'Approval rule', status='applied', at=midnight + 20, event_id='tod-2')
        command_auto.record('B4', 'Today seen', 'Finished with proof', status='seen', at=midnight + 30, event_id='tod-3')
        command_auto.record('B5', 'Today failed', 'Approval rule', status='failed', at=midnight + 40, event_id='tod-4')
        command_auto.record('B6', 'Today undone', 'Goal override', status='undone', at=midnight + 50, event_id='tod-5')
        command_auto.record('B7', 'Today skipped', 'Approval rule', status='skipped', at=midnight + 60, event_id='tod-6')
        command_auto.record('B8', 'Today conflict', 'Approval rule', status='conflict', at=midnight + 70, event_id='tod-7')

        # Small limit slices entries, but today_count reflects all 3 positive events today
        result = command_auto.read_events(limit=2)
        self.assertEqual([e['id'] for e in result['entries']], ['tod-7', 'tod-6'])
        self.assertEqual(result['today_count'], 3)
        self.assertEqual(result['today_start'], int(midnight))

    def test_repairs_missing_trailing_newline_and_skips_corrupt_lines(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        existing = {
            'id': 'pre-1',
            'at': self.fixed_now - 10,
            'task': 'B10',
            'summary': 'Existing without newline',
            'rule': 'Goal override',
            'status': 'ok',
            'undo': None,
        }
        log_file = command_auto.log_path()
        # Write one corrupt line plus one valid line missing trailing newline
        log_file.write_bytes(b'{not valid json}\n' + json.dumps(existing).encode('utf-8'))

        # Reading an externally created log file does not create a lock file
        with self.assertLogs(command_auto.LOG, level='WARNING'):
            before = command_auto.read_events()
        self.assertEqual([e['id'] for e in before['entries']], ['pre-1'])
        self.assertFalse((self.directory / command_auto.LOCK_NAME).exists())

        with self.assertLogs(command_auto.LOG, level='WARNING'):
            added = command_auto.record('B11', 'After repair', 'Approval rule', event_id='post-1')
        with self.assertLogs(command_auto.LOG, level='WARNING'):
            result = command_auto.read_events()
        self.assertEqual([e['id'] for e in result['entries']], ['post-1', 'pre-1'])
        self.assertEqual(result['entries'][0], added)
        self.assertEqual(result['today_count'], 2)

    def test_refuses_symlink_log_file(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = self.root / 'outside.jsonl'
        target.write_text('', encoding='utf-8')
        os.symlink(target, command_auto.log_path())

        with self.assertRaises(OSError):
            command_auto.record('B1', 'Should not follow symlink', 'Approval rule')
        with self.assertRaises(OSError):
            command_auto.read_events()

    def test_refuses_symlink_store_directory_and_non_regular_files_and_fsyncs_rewrite(self):
        # 1. Symlink store directory refused for both write and read.
        outside_dir = self.root / 'outside-store'
        outside_dir.mkdir(mode=0o700)
        os.symlink(outside_dir, self.directory)

        with self.assertRaises(OSError):
            command_auto.record('B1', 'Should not write through symlink dir', 'Approval rule')
        self.assertEqual(list(outside_dir.iterdir()), [])

        (outside_dir / command_auto.LOG_NAME).write_text('', encoding='utf-8')
        with self.assertRaises(OSError):
            command_auto.read_events()

        # 2. Broken symlink store directory refused for both write and read.
        self.directory.unlink()
        os.symlink(self.root / 'nonexistent-target', self.directory)
        with self.assertRaises(OSError):
            command_auto.record('B1', 'Broken symlink dir', 'Approval rule')
        with self.assertRaises(OSError):
            command_auto.read_events()

        # 3. Non-regular log path (subdirectory) and symlink lock file refused.
        self.directory.unlink()
        self.directory.mkdir(mode=0o755)
        command_auto.log_path().mkdir(mode=0o700)
        with self.assertRaises(OSError):
            command_auto.record('B1', 'Directory at log path', 'Approval rule')
        with self.assertRaises(OSError):
            command_auto.read_events()
        command_auto.log_path().rmdir()

        outside_lock = self.root / 'outside.lock'
        outside_lock.write_text('', encoding='utf-8')
        lock_path = self.directory / command_auto.LOCK_NAME
        lock_path.unlink(missing_ok=True)
        os.symlink(outside_lock, lock_path)
        command_auto.log_path().write_text('', encoding='utf-8')
        with self.assertRaises(OSError):
            command_auto.record('B1', 'Symlink lock file', 'Approval rule')
        with self.assertRaises(OSError):
            command_auto.read_events()
        lock_path.unlink()
        command_auto.log_path().unlink()

        # 4. Atomic rewrite tightens dir to 0o700 and fsyncs temp file before replace.
        fsync_calls = []
        real_fsync = os.fsync

        def spy_fsync(fd):
            fsync_calls.append(fd)
            return real_fsync(fd)

        with patch.object(command_auto, 'MAX_LINES', 2), patch.object(os, 'fsync', side_effect=spy_fsync):
            command_auto.record('B1', 'First', 'Goal override', event_id='rot-1')
            command_auto.record('B2', 'Second', 'Goal override', event_id='rot-2')
            before_rewrite = len(fsync_calls)
            command_auto.record('B3', 'Third triggers rewrite', 'Goal override', event_id='rot-3')
            self.assertGreater(len(fsync_calls), before_rewrite)

        self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(command_auto.log_path().stat().st_mode), 0o600)
        loaded = command_auto.read_events()
        self.assertEqual([e['id'] for e in loaded['entries']], ['rot-3', 'rot-2'])

    def test_validation_rejects_bad_event_fields(self):
        bad_entries = (
            'not a dict',
            {'task': 'B1', 'summary': 'ok', 'rule': 'r', 'extra': 1},
            {'id': 'bad id with spaces', 'summary': 'ok', 'rule': 'r'},
            {'at': True, 'summary': 'ok', 'rule': 'r'},
            {'at': -1, 'summary': 'ok', 'rule': 'r'},
            {'at': float('nan'), 'summary': 'ok', 'rule': 'r'},
            {'task': 123, 'summary': 'ok', 'rule': 'r'},
            {'task': 'x' * 201, 'summary': 'ok', 'rule': 'r'},
            {'summary': '   ', 'rule': 'r'},
            {'summary': 'ok', 'rule': ''},
            {'summary': 'ok', 'rule': 'r', 'status': 'bogus'},
            {'summary': 'ok', 'rule': 'r', 'undo': [1, 2, 3]},
            {'summary': 'ok', 'rule': 'r', 'undo': {'bad': float('inf')}},
            {'summary': 'ok', 'rule': 'r', 'undo': 'x' * 201},
            {'summary': 'ok', 'rule': 'r', 'undo': {f'k{i}': i for i in range(17)}},
            {'summary': 'ok', 'rule': 'r', 'undo': {'blob': 'x' * command_auto.MAX_BYTES}},
        )
        for bad in bad_entries:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    command_auto.append(bad)

        with self.assertRaises(ValueError):
            command_auto.read_events(limit=True)
        with self.assertRaises(ValueError):
            command_auto.read_events(since=True)

    def test_concurrent_thread_appends_preserve_all_events(self):
        errors = []

        def worker(idx):
            try:
                for n in range(10):
                    command_auto.record(
                        f'B{idx}',
                        f'Worker {idx} item {n}',
                        'Finished with proof',
                        at=self.fixed_now + idx * 0.01 + n * 0.001,
                    )
            except BaseException as exc:  # pragma: no cover - assertion below checks empty
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        result = command_auto.read_events(limit=100)
        self.assertEqual(len(result['entries']), 40)
        self.assertEqual(result['today_count'], 40)


class AutoHttpHandlerTests(AutoLogFixture):
    def test_handles_matches_only_command_auto_path(self):
        self.assertEqual(command_auto.PATH, '/mobile/api/command/auto')
        self.assertTrue(command_auto.handles('/mobile/api/command/auto'))
        self.assertTrue(command_auto.handles('/mobile/api/command/auto?limit=10'))
        self.assertFalse(command_auto.handles('/mobile/api/command/auto/extra'))
        self.assertFalse(command_auto.handles('/mobile/api/command/autonomy'))
        self.assertFalse(command_auto.handles('/mobile/api/attention/log'))
        self.assertFalse(command_auto.handles(None))

    def test_get_returns_entries_and_today_count_with_filters(self):
        command_auto.record('B205', 'Matched bash test rule', 'Approval rule', status='applied',
                            at=self.fixed_now - 30, event_id='e1')
        command_auto.record('B218', 'Marked finished with proof', 'Finished with proof', status='seen',
                            at=self.fixed_now - 10, event_id='e2',
                            undo={'action': 'mark_unseen', 'task': 'B218'})
        command_auto.record('B218', 'Rule check failed', 'Approval rule', status='failed',
                            at=self.fixed_now - 5, event_id='e3')

        handler = FakeHandler('/mobile/api/command/auto')
        command_auto.get(handler)
        self.assertEqual(handler.status, 200)
        self.assertEqual([e['id'] for e in handler.payload['entries']], ['e3', 'e2', 'e1'])
        self.assertEqual(handler.payload['today_count'], 2)

        filtered = FakeHandler('/mobile/api/command/auto?task=B218&rule=Finished+with+proof&limit=5')
        command_auto.get(filtered)
        self.assertEqual(filtered.status, 200)
        self.assertEqual([e['id'] for e in filtered.payload['entries']], ['e2'])
        self.assertEqual(filtered.payload['today_count'], 2)

        since_handler = FakeHandler(f'/mobile/api/command/auto?since={self.fixed_now - 15}&status=seen')
        command_auto.get(since_handler)
        self.assertEqual(since_handler.status, 200)
        self.assertEqual([e['id'] for e in since_handler.payload['entries']], ['e2'])

    def test_get_error_responses(self):
        for bad_path in (
            '/mobile/api/command/auto?limit=0',
            '/mobile/api/command/auto?limit=-5',
            '/mobile/api/command/auto?limit=abc',
            '/mobile/api/command/auto?status=invalid',
            '/mobile/api/command/auto?since=nan',
            '/mobile/api/command/auto?since=inf',
            '/mobile/api/command/auto?since=-10',
        ):
            with self.subTest(path=bad_path):
                handler = FakeHandler(bad_path)
                command_auto.get(handler)
                self.assertEqual(handler.status, 400)
                self.assertIn('error', handler.payload)

        wrong_path = FakeHandler('/mobile/api/other')
        command_auto.get(wrong_path)
        self.assertEqual(wrong_path.status, 404)

        with patch.object(command_auto, 'read_events', side_effect=OSError('disk error')):
            handler = FakeHandler('/mobile/api/command/auto')
            command_auto.get(handler)
            self.assertEqual(handler.status, 503)
            self.assertIn('error', handler.payload)


class FinishedObserverTests(AutoLogFixture):
    def test_throttle_interval_is_30s_and_skips_within_window(self):
        self.assertEqual(command_auto.FinishedObserver.INTERVAL, 30.0)
        self.assertEqual(command_auto.OBSERVER.interval, 30.0)

        git_msg = Mock(return_value=GOOD_MESSAGE)
        deployed = Mock(return_value=[])
        first_commit = [{'commit': COMMIT, 'repo': '/srv/tether', 'task': 'B218'}]
        second_commit = [{'commit': OTHER_COMMIT, 'repo': '/srv/tether', 'task': 'B219'}]

        # First call runs immediately
        first = command_auto.observe_finished([], first_commit, git_msg_fn=git_msg, deployed_fn=deployed, now=1000.0)
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]['task'], 'B218')
        self.assertEqual(first[0]['rule'], 'finished_with_proof')
        self.assertEqual(first[0]['status'], 'seen')
        self.assertEqual(git_msg.call_count, 1)

        # Calls within the 30s throttle window return [] without invoking callbacks
        self.assertEqual(
            command_auto.observe_finished([], second_commit, git_msg_fn=git_msg, deployed_fn=deployed, now=1010.0),
            [],
        )
        self.assertEqual(
            command_auto.observe_finished([], second_commit, git_msg_fn=git_msg, deployed_fn=deployed, now=1029.9),
            [],
        )
        self.assertEqual(git_msg.call_count, 1)

        # At exactly +30.0s the observer runs again and records the new commit
        second = command_auto.observe_finished([], second_commit, git_msg_fn=git_msg, deployed_fn=deployed, now=1030.0)
        self.assertEqual(len(second), 1)
        self.assertEqual(second[0]['task'], 'B219')
        self.assertEqual(git_msg.call_count, 2)

    def test_dedup_across_ticks_and_observer_restarts(self):
        git_msg = Mock(return_value=GOOD_MESSAGE)
        deployed = Mock(return_value=[])
        item = {'commit': COMMIT, 'repo': '/srv/tether', 'task': 'B218'}

        # Duplicate occurrences in the same tick are logged only once
        obs1 = command_auto.FinishedObserver()
        logged = obs1.observe_finished([], [item, dict(item)], git_msg_fn=git_msg, deployed_fn=deployed, now=1000.0)
        self.assertEqual(len(logged), 1)
        self.assertEqual(git_msg.call_count, 1)

        # Next non-throttled tick on same observer skips without calling git_msg_fn
        again = obs1.observe_finished([], [item], git_msg_fn=git_msg, deployed_fn=deployed, now=1040.0)
        self.assertEqual(again, [])
        self.assertEqual(git_msg.call_count, 1)

        # Simulate Tether restart with a brand-new FinishedObserver instance
        obs2 = command_auto.FinishedObserver()
        after_restart = obs2.observe_finished([], [item], git_msg_fn=git_msg, deployed_fn=deployed, now=2000.0)
        self.assertEqual(after_restart, [])
        self.assertEqual(git_msg.call_count, 1)

        # Short 7-char hash for the same repo is also deduplicated after restart
        short_item = {'commit': COMMIT[:7], 'repo': '/srv/tether/', 'task': 'B218'}
        short_restart = obs2.observe_finished([], [short_item], git_msg_fn=git_msg, deployed_fn=deployed, now=2040.0)
        self.assertEqual(short_restart, [])
        self.assertEqual(git_msg.call_count, 1)

        # Same commit hash in a DIFFERENT repo is NOT falsely suppressed
        other_repo_item = {'commit': COMMIT, 'repo': '/srv/other', 'task': 'B220'}
        other_logged = obs2.observe_finished([], [other_repo_item], git_msg_fn=git_msg, deployed_fn=deployed, now=2080.0)
        self.assertEqual(len(other_logged), 1)
        self.assertEqual(other_logged[0]['task'], 'B220')
        self.assertEqual(git_msg.call_count, 2)

        stored = command_auto.read_events()
        self.assertEqual(len(stored['entries']), 2)
        self.assertEqual(stored['today_count'], 2)

    def test_rejects_verified_none_open_ask_newer_commit_and_missing_deploy_line(self):
        item = {'commit': COMMIT, 'repo': '/srv/tether', 'ref': 'B218'}
        obs = command_auto.FinishedObserver()

        # 1. Verified: none stamp rejected
        res_none = obs.observe_finished(
            [],
            [item],
            git_msg_fn=lambda repo, h: 'B218: docs\n\nVerified: none (docs only)',
            deployed_fn=lambda: [],
            now=1000.0,
        )
        self.assertEqual(res_none, [])

        # 2. Open ask rejected (and exception from open_asks_fn fails closed)
        res_ask = obs.observe_finished(
            [],
            [item],
            git_msg_fn=lambda repo, h: GOOD_MESSAGE,
            deployed_fn=lambda: [],
            open_asks_fn=lambda it: True,
            now=1040.0,
        )
        self.assertEqual(res_ask, [])

        with self.assertLogs(command_auto.LOG, level='WARNING'):
            res_ask_err = obs.observe_finished(
                [],
                [item],
                git_msg_fn=lambda repo, h: GOOD_MESSAGE,
                deployed_fn=lambda: [],
                open_asks_fn=Mock(side_effect=RuntimeError('ask store offline')),
                now=1080.0,
            )
        self.assertEqual(res_ask_err, [])

        # 3. Newer commit rejected (and exception from newer_commit_fn fails closed)
        res_newer = obs.observe_finished(
            [],
            [item],
            git_msg_fn=lambda repo, h: GOOD_MESSAGE,
            deployed_fn=lambda: [],
            newer_commit_fn=lambda repo, h: True,
            now=1120.0,
        )
        self.assertEqual(res_newer, [])

        with self.assertLogs(command_auto.LOG, level='WARNING'):
            res_newer_err = obs.observe_finished(
                [],
                [item],
                git_msg_fn=lambda repo, h: GOOD_MESSAGE,
                deployed_fn=lambda: [],
                newer_commit_fn=Mock(side_effect=RuntimeError('git error')),
                now=1160.0,
            )
        self.assertEqual(res_newer_err, [])

        # 4. Missing, spoofed, or Verified: none deploy line rejected when deploy_required=True
        deploy_item = dict(item, deploy_required=True)
        bad_deploy_sets = (
            [],
            [f'- 2026-12-20 18:48 +0530 · {OTHER_COMMIT[:7]} other commit · Verified: tests(ok)'],
            [f'- 2026-12-20 18:48 +0530 · {OTHER_COMMIT[:7]} other · Verified: review(claude APPROVED {COMMIT[:7]})'],
            [f'- 2026-12-20 18:48 +0530 · {COMMIT[:7]} backend deploy · Verified: none (skipped)'],
        )
        t = 1200.0
        for lines in bad_deploy_sets:
            with self.subTest(lines=lines):
                res_bad_deploy = obs.observe_finished(
                    [],
                    [deploy_item],
                    git_msg_fn=lambda repo, h: GOOD_MESSAGE,
                    deployed_fn=lambda lines=lines: lines,
                    now=t,
                )
                self.assertEqual(res_bad_deploy, [])
            t += 40.0

        # 5. Missing/failing git_msg_fn skips cleanly without crashing
        with self.assertLogs(command_auto.LOG, level='WARNING'):
            self.assertEqual(
                obs.observe_finished(
                    [],
                    [item],
                    git_msg_fn=Mock(side_effect=OSError('git missing')),
                    deployed_fn=lambda: [],
                    now=t,
                ),
                [],
            )
        t += 40.0
        self.assertEqual(
            obs.observe_finished(
                [],
                [item],
                git_msg_fn=lambda repo, h: None,
                deployed_fn=lambda: [],
                now=t,
            ),
            [],
        )
        self.assertEqual(command_auto.read_events()['entries'], [])

        # 6. Once the valid deploy line lands, the commit becomes eligible and logs once
        t += 40.0
        ok = obs.observe_finished(
            [],
            [deploy_item],
            git_msg_fn=lambda repo, h: GOOD_MESSAGE,
            deployed_fn=lambda: [GOOD_DEPLOY + '\n'],
            open_asks_fn=lambda it: False,
            newer_commit_fn=lambda repo, h: False,
            now=t,
        )
        self.assertEqual(len(ok), 1)
        self.assertEqual(ok[0]['task'], 'B218')
        self.assertEqual(ok[0]['rule'], 'finished_with_proof')
        self.assertEqual(ok[0]['status'], 'seen')
        self.assertIn(COMMIT[:7], ok[0]['summary'])

        # And GET /mobile/api/command/auto serves the logged event with today_count=1
        handler = FakeHandler('/mobile/api/command/auto')
        command_auto.get(handler)
        self.assertEqual(handler.status, 200)
        self.assertEqual(len(handler.payload['entries']), 1)
        self.assertEqual(handler.payload['today_count'], 1)

    def test_ref_fallbacks_nested_review_links_and_bounded_seen_set(self):
        obs = command_auto.FinishedObserver(max_seen=3)
        git_msg = Mock(return_value=GOOD_MESSAGE)

        # Nested review_links.approved_commits() shape uses pane as task fallback
        nested = {
            '%4': {
                '%9': {
                    'commit': COMMIT,
                    'folder': '/srv/tether',
                },
            },
        }
        res_nested = obs.observe_finished([], nested, git_msg_fn=git_msg, deployed_fn=lambda: '', now=1000.0)
        self.assertEqual(len(res_nested), 1)
        self.assertEqual(res_nested[0]['task'], '%4')

        # Bounded in-memory seen set evicts oldest when exceeding max_seen
        commits = [
            {'commit': f'{i:08x}' + 'a' * 32, 'repo': '/srv/tether'}
            for i in range(1, 5)
        ]
        res_many = obs.observe_finished([], commits, git_msg_fn=git_msg, deployed_fn=lambda: '', now=1040.0)
        self.assertEqual(len(res_many), 4)
        self.assertEqual(res_many[0]['task'], (f'{1:08x}' + 'a' * 32)[:12])
        self.assertEqual(len(obs._seen), 3)


if __name__ == '__main__':
    unittest.main()

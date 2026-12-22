import unittest_isolated  # noqa: F401  (B290: isolate before fixtures)
from concurrent.futures import ThreadPoolExecutor
import errno
import io
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest import mock

import command_history
import factory_goals as goals
import factory_labels
import file_lock
import paths


NOW = 1794884700123


class FakeHandler:
    """Minimal HTTP handler double matching server.Handler's module contract."""

    def __init__(self, path=goals.PATH, body=None, raw=None, headers=None):
        self.path = path
        if raw is None:
            raw = b'' if body is None else json.dumps(body).encode('utf-8')
        self.rfile = io.BytesIO(raw)
        self.headers = {'Content-Length': str(len(raw)), **(headers or {})}
        self.close_connection = False
        self.responses = []

    def respond(self, status, payload):
        self.responses.append((status, payload))


class FactoryGoalsTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.config_dir = Path(folder) / 'config'
        self.enterContext(mock.patch.object(paths, 'CONFIG', self.config_dir))
        self.clock = self.enterContext(mock.patch.object(goals.time, 'time_ns', return_value=NOW * 1_000_000))

    def _call_get(self, path=goals.PATH):
        handler = FakeHandler(path=path)
        goals.get(handler)
        self.assertEqual(len(handler.responses), 1)
        return handler.responses[0]

    def _call_post(self, body=None, *, raw=None, headers=None, pass_body=False):
        handler = FakeHandler(body=body, raw=raw, headers=headers)
        if pass_body:
            goals.post(handler, body=body)
        else:
            goals.post(handler)
        self.assertEqual(len(handler.responses), 1)
        return handler.responses[0]

    # ---- Routes & Constants ----

    def test_handles_path_and_constants(self):
        self.assertEqual(goals.PATH, '/mobile/api/factory/goals')
        self.assertEqual(goals.MAX_NAME, 48)
        self.assertEqual(goals.MAX_OVERRIDES, 500)
        self.assertTrue(goals.handles('/mobile/api/factory/goals'))
        self.assertTrue(goals.handles('/mobile/api/factory/goals?foo=bar&v=2'))
        self.assertFalse(goals.handles('/mobile/api/factory/goals/'))
        self.assertFalse(goals.handles('/mobile/api/factory/goals/rename'))
        self.assertFalse(goals.handles('/mobile/api/factory'))
        self.assertFalse(goals.handles(None))

    # ---- Initial Load, Store Path, Permissions, Atomic Persistence ----

    def test_load_missing_returns_empty_default_without_creating_store(self):
        state = goals.load_state()
        self.assertEqual(state, {
            'version': 0,
            'renames': {},
            'moves': {},
            'custom_bays': {},
            'ai_labels': {},
            'updated_at': 0,
        })
        self.assertFalse(self.config_dir.exists())
        self.assertFalse(goals.store_path().exists())

    def test_store_location_and_permissions_and_lock(self):
        # Pre-create command directory with overly permissive mode to verify tightening to 0o700.
        cmd_dir = self.config_dir / 'command'
        cmd_dir.mkdir(parents=True, mode=0o755)
        os.chmod(cmd_dir, 0o755)

        res = goals.rename_bay('tether::auth', 'Auth Flow')
        self.assertEqual(res['state']['version'], 1)
        self.assertEqual(res['state']['updated_at'], NOW)

        target = self.config_dir / 'command' / 'groups.json'
        self.assertEqual(goals.store_path(), target)
        self.assertTrue(target.is_file())
        self.assertEqual(stat.S_IMODE(cmd_dir.lstat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(target.lstat().st_mode), 0o600)

        lock_path = cmd_dir / goals.LOCK_NAME
        self.assertTrue(lock_path.exists())
        self.assertEqual(stat.S_IMODE(lock_path.lstat().st_mode), 0o200)

        # Ensure command_history.clear_leftovers does not touch groups.json or its lock.
        command_history.clear_leftovers()
        self.assertTrue(target.is_file())
        self.assertEqual(goals.load_state()['renames'], {'tether::auth': 'Auth Flow'})

    def test_atomic_write_failed_replace_preserves_previous_file_and_cleans_temp(self):
        goals.rename_bay('tether::core', 'Core')
        cmd_dir = self.config_dir / 'command'
        before_bytes = goals.store_path().read_bytes()

        with mock.patch.object(goals.os, 'replace', side_effect=OSError(errno.EIO, 'disk fail')):
            with self.assertRaises(OSError):
                goals.rename_bay('tether::core', 'Broken')

        self.assertEqual(goals.store_path().read_bytes(), before_bytes)
        self.assertEqual(goals.load_state()['renames'], {'tether::core': 'Core'})
        temp_files = [p.name for p in cmd_dir.iterdir() if p.name.startswith(goals.TEMP_PREFIX)]
        self.assertEqual(temp_files, [])

    def test_never_follows_symlink_file(self):
        cmd_dir = self.config_dir / 'command'
        cmd_dir.mkdir(parents=True, mode=0o700)
        secret = self.config_dir / 'secret.json'
        secret_payload = {
            'version': 7,
            'renames': {'secret::bay': 'Secret'},
            'moves': {},
            'custom_bays': {},
            'updated_at': NOW,
        }
        secret.write_text(json.dumps(secret_payload), encoding='utf-8')
        link = cmd_dir / 'groups.json'
        os.symlink(secret, link)

        # Read must not follow symlink or leak secret contents.
        with self.assertLogs(goals.LOG, level='WARNING'):
            self.assertEqual(goals.load_state(), {
                'version': 0,
                'renames': {},
                'moves': {},
                'custom_bays': {},
                'ai_labels': {},
                'updated_at': 0,
            })

        # Write must refuse symlink and keep both symlink and target untouched.
        with self.assertLogs(goals.LOG, level='WARNING'), self.assertRaises(OSError) as ctx:
            goals.rename_bay('tether::core', 'Attempt')
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertTrue(link.is_symlink())
        self.assertEqual(json.loads(secret.read_text(encoding='utf-8')), secret_payload)

    def test_never_follows_symlink_directory(self):
        self.config_dir.mkdir(parents=True, mode=0o700)
        outside = self.config_dir / 'outside'
        outside.mkdir(mode=0o755)
        os.chmod(outside, 0o755)
        (outside / 'groups.json').write_text(json.dumps({
            'version': 9,
            'renames': {'outside::bay': 'Outside'},
            'moves': {},
            'custom_bays': {},
            'updated_at': NOW,
        }), encoding='utf-8')
        os.symlink(outside, self.config_dir / 'command')

        with self.assertLogs(goals.LOG, level='WARNING'):
            self.assertEqual(goals.load_state()['version'], 0)
        with self.assertRaises(OSError) as ctx:
            goals.rename_bay('tether::core', 'Attempt')
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertEqual(stat.S_IMODE(outside.lstat().st_mode), 0o755)

    def test_non_regular_store_path_rejected(self):
        cmd_dir = self.config_dir / 'command'
        cmd_dir.mkdir(parents=True, mode=0o700)
        (cmd_dir / 'groups.json').mkdir(mode=0o700)

        with self.assertLogs(goals.LOG, level='WARNING'):
            self.assertEqual(goals.load_state()['version'], 0)
        with self.assertLogs(goals.LOG, level='WARNING'), self.assertRaises(OSError):
            goals.rename_bay('tether::core', 'Attempt')

    # ---- Rename & Reset Rename ----

    def test_rename_and_reset_rename_lifecycle_and_undo(self):
        r1 = goals.rename_bay('tether::tether', '  Core   Platform  ')
        self.assertEqual(r1['state']['version'], 1)
        self.assertEqual(r1['state']['renames'], {'tether::tether': 'Core Platform'})
        self.assertEqual(r1['undo'], {'action': 'reset_rename', 'bay_id': 'tether::tether'})

        # Idempotent rename to the exact same cleaned name does not bump version.
        r_same = goals.rename_bay('tether::tether', 'Core Platform')
        self.assertEqual(r_same['state']['version'], 1)
        self.assertIsNone(r_same['undo'])

        self.clock.return_value = (NOW + 500) * 1_000_000
        r2 = goals.rename_bay('tether::tether', 'Ship Line')
        self.assertEqual(r2['state']['version'], 2)
        self.assertEqual(r2['state']['updated_at'], NOW + 500)
        self.assertEqual(r2['state']['renames'], {'tether::tether': 'Ship Line'})
        self.assertEqual(r2['undo'], {'action': 'rename', 'bay_id': 'tether::tether', 'name': 'Core Platform'})

        r3 = goals.reset_rename('tether::tether')
        self.assertEqual(r3['state']['version'], 3)
        self.assertEqual(r3['state']['renames'], {})
        self.assertEqual(r3['undo'], {'action': 'rename', 'bay_id': 'tether::tether', 'name': 'Ship Line'})

        # Resetting an unrenamed bay is a clean no-op.
        r4 = goals.reset_rename('tether::tether')
        self.assertEqual(r4['state']['version'], 3)
        self.assertIsNone(r4['undo'])

    def test_rename_validation_and_override_limit(self):
        for bad_bay in ('', ' ', 'a/b', '../x', 'bay 1', 'bay\n1', None, 42, 'a' * (goals.MAX_ID + 1)):
            with self.subTest(bad_bay=bad_bay):
                with self.assertRaises(goals.GoalError):
                    goals.rename_bay(bad_bay, 'Valid')

        for bad_name in ('', '   ', 'a' * (goals.MAX_NAME + 1), 'line\nbreak', 'tab\there', 'del\x7f', None, 123):
            with self.subTest(bad_name=bad_name):
                with self.assertRaises(goals.GoalError):
                    goals.rename_bay('tether::a', bad_name)

        # Boundary length MAX_NAME succeeds.
        res = goals.rename_bay('tether::max', 'x' * goals.MAX_NAME)
        self.assertEqual(res['state']['renames']['tether::max'], 'x' * goals.MAX_NAME)

        with mock.patch.object(goals, 'MAX_OVERRIDES', 2):
            goals.rename_bay('tether::two', 'Two')
            # Updating an existing entry still succeeds at the cap.
            goals.rename_bay('tether::two', 'Two Updated')
            with self.assertRaises(goals.GoalError):
                goals.rename_bay('tether::three', 'Three')

    # ---- Move Task & Remove Move ----

    def test_move_task_and_remove_move_lifecycle_and_undo(self):
        # Supports backlog refs, tmux pane IDs, and WorkBoard IDs.
        m1 = goals.move_task('B123', 'tether::release')
        self.assertEqual(m1['state']['version'], 1)
        self.assertEqual(m1['state']['moves'], {'B123': 'tether::release'})
        self.assertEqual(m1['undo'], {'action': 'remove_move', 'task_id': 'B123'})

        m2 = goals.move_task('%42', 'tether::release')
        self.assertEqual(m2['state']['moves']['%42'], 'tether::release')

        m3 = goals.move_task('TH-99', 'tether::release')
        self.assertEqual(m3['state']['moves']['TH-99'], 'tether::release')

        # Re-moving to same bay is a no-op.
        m_same = goals.move_task('B123', 'tether::release')
        self.assertEqual(m_same['state']['version'], 3)
        self.assertIsNone(m_same['undo'])

        # Moving to another bay produces a move undo pointing to previous bay.
        m4 = goals.move_task('B123', 'general::ops')
        self.assertEqual(m4['state']['version'], 4)
        self.assertEqual(m4['state']['moves']['B123'], 'general::ops')
        self.assertEqual(m4['undo'], {'action': 'move', 'task_id': 'B123', 'bay_id': 'tether::release'})

        rm1 = goals.remove_move('B123')
        self.assertEqual(rm1['state']['version'], 5)
        self.assertNotIn('B123', rm1['state']['moves'])
        self.assertEqual(rm1['undo'], {'action': 'move', 'task_id': 'B123', 'bay_id': 'general::ops'})

        # Removing absent move is a no-op.
        rm2 = goals.remove_move('B123')
        self.assertEqual(rm2['state']['version'], 5)
        self.assertIsNone(rm2['undo'])

    def test_move_validation_and_override_limit(self):
        for bad_task in ('', '%', '%abc', 'B 1', 'B1\n', '../B1', None, 123, 'T' * (goals.MAX_ID + 1)):
            with self.subTest(bad_task=bad_task):
                with self.assertRaises(goals.GoalError):
                    goals.move_task(bad_task, 'tether::a')

        with mock.patch.object(goals, 'MAX_OVERRIDES', 2):
            goals.move_task('B1', 'tether::a')
            goals.move_task('B2', 'tether::a')
            goals.move_task('B2', 'tether::b')  # updating existing succeeds
            with self.assertRaises(goals.GoalError):
                goals.move_task('B3', 'tether::a')

    # ---- Custom Bay Create & Delete ----

    def test_create_and_delete_custom_bay_clears_moves_and_rename(self):
        c1 = goals.create_bay('Sprint 12')
        bay1 = c1['bay_id']
        self.assertEqual(c1['state']['version'], 1)
        self.assertEqual(c1['state']['custom_bays'][bay1], {'name': 'Sprint 12', 'project': 'all'})
        self.assertEqual(c1['undo'], {'action': 'delete_bay', 'bay_id': bay1})

        c2 = goals.create_bay('Payments', project='billing')
        bay2 = c2['bay_id']
        self.assertNotEqual(bay1, bay2)
        self.assertEqual(c2['state']['custom_bays'][bay2], {'name': 'Payments', 'project': 'billing'})

        # Add rename on bay1 and moves to bay1, bay2, and a derived bay.
        goals.rename_bay(bay1, 'Sprint 12 Renamed')
        goals.move_task('B10', bay1)
        goals.move_task('%7', bay1)
        goals.move_task('B20', bay2)
        goals.move_task('B30', 'tether::derived')

        # Deleting bay1 removes custom bay, its moves, and its rename, while preserving others.
        d1 = goals.delete_bay(bay1)
        self.assertNotIn(bay1, d1['state']['custom_bays'])
        self.assertNotIn(bay1, d1['state']['renames'])
        self.assertCountEqual(d1['cleared_moves'], ['B10', '%7'])
        self.assertEqual(d1['state']['moves'], {'B20': bay2, 'B30': 'tether::derived'})
        self.assertEqual(d1['undo'], {'action': 'create_bay', 'name': 'Sprint 12', 'project': 'all'})

        # Deleting an unknown or built-in bay is a safe no-op and never clears built-in moves.
        v_before = d1['state']['version']
        d_noop = goals.delete_bay('tether::derived')
        self.assertEqual(d_noop['state']['version'], v_before)
        self.assertEqual(d_noop['cleared_moves'], [])
        self.assertIsNone(d_noop['undo'])
        self.assertEqual(d_noop['state']['moves']['B30'], 'tether::derived')

    def test_create_bay_validation_and_limit(self):
        for bad_proj in ('', ' ', 'a/b', 'my proj', '../x', None, 99, 'p' * (goals.MAX_PROJECT + 1)):
            with self.subTest(bad_proj=bad_proj):
                with self.assertRaises(goals.GoalError):
                    goals.create_bay('Valid', project=bad_proj)

        with mock.patch.object(goals, 'MAX_OVERRIDES', 2):
            goals.create_bay('One')
            goals.create_bay('Two')
            with self.assertRaises(goals.GoalError):
                goals.create_bay('Three')

    # ---- Optimistic Concurrency (409 GoalConflict) ----

    def test_optimistic_concurrency_across_all_operations(self):
        r = goals.rename_bay('tether::a', 'Alpha', version=0)
        self.assertEqual(r['state']['version'], 1)

        with self.assertRaises(goals.GoalConflict) as ctx:
            goals.rename_bay('tether::a', 'Beta', version=0)
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.expected, 0)
        self.assertEqual(ctx.exception.current, 1)
        self.assertEqual(ctx.exception.state['renames'], {'tether::a': 'Alpha'})

        # Every operation rejects stale version without mutating persisted state.
        for call in (
            lambda: goals.reset_rename('tether::a', version=0),
            lambda: goals.move_task('B1', 'tether::a', version=0),
            lambda: goals.remove_move('B1', version=0),
            lambda: goals.create_bay('New Bay', version=0),
            lambda: goals.delete_bay('custom::missing', version=0),
        ):
            with self.assertRaises(goals.GoalConflict) as conflict:
                call()
            self.assertEqual(conflict.exception.status, 409)
            self.assertEqual(conflict.exception.current, 1)

        # Invalid version types raise 400 GoalError (not GoalConflict).
        for bad_ver in (-1, '1', True, False, 1.5, []):
            with self.subTest(bad_ver=bad_ver):
                with self.assertRaises(goals.GoalError) as err:
                    goals.rename_bay('tether::a', 'Gamma', version=bad_ver)
                self.assertEqual(err.exception.status, 400)
                self.assertNotIsInstance(err.exception, goals.GoalConflict)

        # Chaining with exact versions succeeds across all operations.
        r2 = goals.move_task('B1', 'tether::a', version=1)
        self.assertEqual(r2['state']['version'], 2)
        r3 = goals.remove_move('B1', version=2)
        self.assertEqual(r3['state']['version'], 3)
        r4 = goals.create_bay('Custom', version=3)
        self.assertEqual(r4['state']['version'], 4)
        r5 = goals.delete_bay(r4['bay_id'], version=4)
        self.assertEqual(r5['state']['version'], 5)
        r6 = goals.reset_rename('tether::a', version=5)
        self.assertEqual(r6['state']['version'], 6)

    def test_concurrent_writes_serialize_and_version_race_conflicts(self):
        workers = 8
        barrier = threading.Barrier(workers)

        def move_one(i):
            barrier.wait(timeout=5)
            return goals.move_task(f'B{i}', 'tether::pool')

        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(move_one, range(workers), timeout=10))

        state = goals.load_state()
        self.assertEqual(state['version'], workers)
        self.assertEqual(state['moves'], {f'B{i}': 'tether::pool' for i in range(workers)})

        # Concurrent optimistic race on the same version: exactly 1 wins, rest get GoalConflict.
        race_barrier = threading.Barrier(workers)

        def race(i):
            race_barrier.wait(timeout=5)
            try:
                goals.rename_bay('tether::pool', f'Winner {i}', version=workers)
                return 'ok'
            except goals.GoalConflict:
                return 'conflict'

        with ThreadPoolExecutor(max_workers=workers) as pool:
            outcomes = list(pool.map(race, range(workers), timeout=10))
        self.assertEqual(outcomes.count('ok'), 1)
        self.assertEqual(outcomes.count('conflict'), workers - 1)
        self.assertEqual(goals.load_state()['version'], workers + 1)

    # ---- Corrupt File Fallback ----

    def test_corrupt_file_fallback_and_recovery_on_write(self):
        cmd_dir = self.config_dir / 'command'
        cmd_dir.mkdir(parents=True, mode=0o700)
        target = cmd_dir / 'groups.json'
        corrupt_cases = [
            b'{not valid json',
            b'',
            b'\xff\xfe\xfd',
            b'[]',
            b'null',
            b'42',
            b'{"version": 1}',  # missing required keys
            b'{"version": "1", "renames": {}, "moves": {}, "custom_bays": {}, "updated_at": 0}',
            b'{"version": true, "renames": {}, "moves": {}, "custom_bays": {}, "updated_at": 0}',
            b'{"version": -1, "renames": {}, "moves": {}, "custom_bays": {}, "updated_at": 0}',
            b'{"version": 1, "renames": [], "moves": {}, "custom_bays": {}, "updated_at": 0}',
            b'{"version": 1, "renames": {"a": 123}, "moves": {}, "custom_bays": {}, "updated_at": 0}',
            b'{"version": 1, "renames": {}, "moves": {"bad id": "a"}, "custom_bays": {}, "updated_at": 0}',
            b'{"version": 1, "renames": {}, "moves": {}, "custom_bays": {"c1": {"name": "Only"}}, "updated_at": 0}',
            b'{"version": 1, "renames": {}, "moves": {}, "custom_bays": {}, "updated_at": "now"}',
            b'{"version": 1, "renames": {}, "moves": {}, "custom_bays": {}, "ai_labels": [], "updated_at": 0}',
            b'{"version": 1, "renames": {}, "moves": {}, "custom_bays": {}, "ai_labels": {"a": {"name": "Only"}}, "updated_at": 0}',
            b'{"version": 1, "renames": {}, "moves": {}, "custom_bays": {}, "ai_labels": {"bad/id": {"name": "A", "summary": "S", "source": "rules", "updated_at": 1}}, "updated_at": 0}',
            b'{"version": 1, "renames": {}, "moves": {}, "custom_bays": {}, "ai_labels": {"a": {"name": "A", "summary": "S", "source": "bad/src", "updated_at": 1}}, "updated_at": 0}',
            b'{"version": 1, "renames": {}, "moves": {}, "custom_bays": {}, "ai_labels": {"a": {"name": "A", "summary": "S", "source": "rules", "updated_at": -1}}, "updated_at": 0}',
            b'{"version": 1, "renames": {}, "moves": {}, "custom_bays": {}, "ai_labels": {}, "extra": 1, "updated_at": 0}',
        ]
        empty = {'version': 0, 'renames': {}, 'moves': {}, 'custom_bays': {}, 'ai_labels': {}, 'updated_at': 0}

        for raw in corrupt_cases:
            with self.subTest(raw=raw[:80]):
                target.write_bytes(raw)
                with self.assertLogs(goals.LOG, level='WARNING'):
                    self.assertEqual(goals.load_state(), empty)

        # Next write heals the corrupt file atomically.
        target.write_bytes(b'{broken')
        with self.assertLogs(goals.LOG, level='WARNING'):
            res = goals.rename_bay('tether::heal', 'Healed')
        self.assertEqual(res['state']['version'], 1)
        self.assertEqual(goals.load_state()['renames'], {'tether::heal': 'Healed'})

    # ---- HTTP GET & POST Handlers ----

    def test_http_get_and_post_all_actions_and_undo_roundtrip(self):
        status, state = self._call_get()
        self.assertEqual(status, 200)
        self.assertEqual(state['version'], 0)

        # 1. rename + replay undo (reset_rename); verifies both top-level state fields and nested state/undo.
        status, res = self._call_post({'action': 'rename', 'bay_id': 'tether::ui', 'name': 'Interface', 'version': 0})
        self.assertEqual(status, 200)
        self.assertEqual(res['version'], 1)
        self.assertEqual(res['renames'], {'tether::ui': 'Interface'})
        self.assertEqual(res['state']['version'], 1)
        self.assertEqual(res['state']['renames'], {'tether::ui': 'Interface'})
        status, undone = self._call_post(res['undo'])
        self.assertEqual(status, 200)
        self.assertEqual(undone['renames'], {})
        self.assertEqual(undone['state']['renames'], {})

        # 2. move + replay undo (remove_move)
        status, res = self._call_post({'action': 'move', 'task_id': 'B55', 'bay_id': 'tether::ui'})
        self.assertEqual(status, 200)
        self.assertEqual(res['state']['moves'], {'B55': 'tether::ui'})
        status, undone = self._call_post(res['undo'])
        self.assertEqual(status, 200)
        self.assertEqual(undone['state']['moves'], {})

        # 3. create_bay + move into it + delete_bay + replay undo (create_bay)
        status, created = self._call_post({'action': 'create_bay', 'name': 'Launch', 'project': 'tether'})
        self.assertEqual(status, 200)
        bay_id = created['bay_id']
        self.assertEqual(created['state']['custom_bays'][bay_id], {'name': 'Launch', 'project': 'tether'})

        status, _ = self._call_post({'action': 'move', 'task_id': '%9', 'bay_id': bay_id})
        self.assertEqual(status, 200)

        status, deleted = self._call_post({'action': 'delete_bay', 'bay_id': bay_id})
        self.assertEqual(status, 200)
        self.assertEqual(deleted['cleared_moves'], ['%9'])
        self.assertNotIn(bay_id, deleted['state']['custom_bays'])

        status, recreated = self._call_post(deleted['undo'])
        self.assertEqual(status, 200)
        self.assertEqual(recreated['state']['custom_bays'][recreated['bay_id']], {'name': 'Launch', 'project': 'tether'})

        # 4. GET reflects latest state.
        status, fetched = self._call_get(goals.PATH + '?t=123')
        self.assertEqual(status, 200)
        self.assertEqual(fetched, recreated['state'])

        # 5. Pre-parsed body call pattern also works.
        status, res = self._call_post({'action': 'remove_move', 'task_id': 'B999'}, pass_body=True)
        self.assertEqual(status, 200)
        self.assertIsNone(res['undo'])

    def test_http_post_errors_400_409_503(self):
        # 400 cases: bad framing, invalid JSON, bad action, missing/extra fields, bad inputs.
        bad_raw = [
            (b'', {}),
            (b'{bad', {}),
            (b'[]', {}),
            (b'123', {}),
            (b'{}', {'Content-Length': 'abc'}),
            (b'{}', {'Content-Length': '100'}),  # truncated
            (b' ' * (goals.MAX_BODY + 1), {}),
        ]
        for raw, headers in bad_raw:
            with self.subTest(raw=raw[:40], headers=headers):
                status, payload = self._call_post(raw=raw, headers=headers)
                self.assertEqual(status, 400)
                self.assertIn('error', payload)

        bad_bodies = [
            {},
            {'action': 'unknown'},
            {'action': 123},
            {'action': 'rename', 'bay_id': 'tether::a'},  # missing name
            {'action': 'rename', 'bay_id': 'tether::a', 'name': ''},
            {'action': 'rename', 'bay_id': 'tether::a', 'name': 'Ok', 'extra': 1},
            {'action': 'reset_rename', 'bay_id': ''},
            {'action': 'move', 'task_id': 'B1'},  # missing bay_id
            {'action': 'remove_move', 'task_id': '%bad'},
            {'action': 'create_bay', 'name': 'x' * 49},
            {'action': 'create_bay', 'name': 'Ok', 'project': ''},
            {'action': 'delete_bay', 'bay_id': 'bad/id'},
            {'action': 'create_bay', 'name': 'Ok', 'version': -1},
        ]
        for body in bad_bodies:
            with self.subTest(body=body):
                status, payload = self._call_post(body)
                self.assertEqual(status, 400)
                self.assertIn('error', payload)

        # 409 conflict case.
        status, first = self._call_post({'action': 'rename', 'bay_id': 'tether::x', 'name': 'X', 'version': 0})
        self.assertEqual(status, 200)
        self.assertEqual(first['state']['version'], 1)

        status, conflict = self._call_post({'action': 'rename', 'bay_id': 'tether::x', 'name': 'Y', 'version': 0})
        self.assertEqual(status, 409)
        self.assertEqual(conflict['expected_version'], 0)
        self.assertEqual(conflict['current_version'], 1)
        self.assertEqual(conflict['state']['renames'], {'tether::x': 'X'})
        self.assertIn('error', conflict)

        # 503 on OS persistence error.
        with mock.patch.object(goals.os, 'replace', side_effect=OSError(errno.EIO, 'io error')):
            status, payload = self._call_post({'action': 'rename', 'bay_id': 'tether::x', 'name': 'Z'})
        self.assertEqual(status, 503)
        self.assertIn('error', payload)

    def test_file_lock_exclusive_is_used_for_writes(self):
        with mock.patch.object(file_lock, 'exclusive', wraps=file_lock.exclusive) as exclusive:
            goals.rename_bay('tether::lock', 'Locked')
            exclusive.assert_called_once()
            args, kwargs = exclusive.call_args
            self.assertEqual(args, (goals.LOCK_NAME,))
            self.assertFalse(kwargs['legacy'])
            self.assertIsInstance(kwargs['dir_fd'], int)

    # ---- AI Labels: Backwards Compatibility, Apply, Clear, HTTP & Lock-Free Concurrency ----

    def test_legacy_groups_json_without_ai_labels_loads_and_upgrades_cleanly(self):
        cmd_dir = self.config_dir / 'command'
        cmd_dir.mkdir(parents=True, mode=0o700)
        legacy = {
            'version': 5,
            'renames': {'tether::auth': 'Manual Auth'},
            'moves': {'B42': 'tether::auth'},
            'custom_bays': {'custom::a1b2c3d4e5f6': {'name': 'Launch', 'project': 'tether'}},
            'updated_at': NOW - 100,
        }
        (cmd_dir / 'groups.json').write_text(json.dumps(legacy), encoding='utf-8')

        loaded = goals.load_state()
        self.assertEqual(loaded, {**legacy, 'ai_labels': {}})

        # Next mutation preserves all legacy fields and persists the ai_labels key.
        applied = goals.apply_ai_labels({
            'tether::auth': {'name': 'AI Auth', 'summary': '1 blocked on permission', 'source': 'rules'},
        }, version=5)
        self.assertEqual(applied['state']['version'], 6)
        self.assertEqual(applied['state']['renames'], {'tether::auth': 'Manual Auth'})
        self.assertEqual(applied['state']['moves'], {'B42': 'tether::auth'})
        self.assertEqual(applied['state']['custom_bays'], legacy['custom_bays'])
        self.assertEqual(applied['state']['ai_labels']['tether::auth'], {
            'name': 'AI Auth',
            'summary': '1 blocked on permission',
            'source': 'rules',
            'updated_at': NOW,
        })
        on_disk = json.loads(goals.store_path().read_text(encoding='utf-8'))
        self.assertIn('ai_labels', on_disk)

    def test_apply_ai_labels_preserves_manual_renames_sanitizes_and_supports_undo(self):
        # User manually renames tether::auth before AI labels run.
        goals.rename_bay('tether::auth', 'My Manual Auth')

        res1 = goals.apply_ai_labels({
            'tether::auth': {
                'name': '  AI\x00\tAuth\n' + 'x' * 80,
                'summary': '  1 blocked\x07 on permission · ' + 'y' * 150,
                'source': 'claude',
            },
            'tether::ui': {
                'name': 'Mobile UI',
                'summary': '2 ask you · 1 in review',
                'source': 'claude',
            },
        })
        # Manual rename MUST NEVER be modified or overwritten!
        self.assertEqual(res1['state']['renames'], {'tether::auth': 'My Manual Auth'})
        self.assertEqual(len(res1['state']['ai_labels']['tether::auth']['name']), goals.MAX_NAME)
        self.assertEqual(len(res1['state']['ai_labels']['tether::auth']['summary']), goals.MAX_SUMMARY)
        self.assertNotIn('\x00', res1['state']['ai_labels']['tether::auth']['name'])
        self.assertNotIn('\n', res1['state']['ai_labels']['tether::auth']['name'])
        self.assertEqual(set(res1['applied'].keys()), {'tether::auth', 'tether::ui'})
        self.assertEqual(res1['undo'], {'action': 'clear_ai_labels', 'bay_ids': ['tether::auth', 'tether::ui']})

        # Idempotent reapply of identical labels is a clean no-op.
        v_before = res1['state']['version']
        res_same = goals.apply_ai_labels({
            'tether::ui': {'name': 'Mobile UI', 'summary': '2 ask you · 1 in review', 'source': 'claude'},
        })
        self.assertEqual(res_same['state']['version'], v_before)
        self.assertEqual(res_same['applied'], {})
        self.assertIsNone(res_same['undo'])

        # Mixed update (tether::ui changed + tether::ops added) creates exact undo for both.
        self.clock.return_value = (NOW + 500) * 1_000_000
        res2 = goals.apply_ai_labels({
            'tether::ui': {'name': 'UI Polish', 'summary': '3 done today · quiet', 'source': 'llm'},
            'tether::ops': {'name': 'Ops', 'summary': '4 queued in triage', 'source': 'rules'},
        })
        self.assertEqual(res2['state']['renames'], {'tether::auth': 'My Manual Auth'})
        self.assertEqual(res2['undo']['action'], 'apply_ai_labels')
        self.assertEqual(res2['undo']['clear_bay_ids'], ['tether::ops'])
        self.assertEqual(res2['undo']['labels']['tether::ui']['name'], 'Mobile UI')

        # Replay undo via HTTP POST restores tether::ui and removes tether::ops.
        status, undone = self._call_post(res2['undo'])
        self.assertEqual(status, 200)
        self.assertEqual(undone['state']['ai_labels']['tether::ui']['name'], 'Mobile UI')
        self.assertEqual(undone['state']['ai_labels']['tether::ui']['updated_at'], NOW)
        self.assertNotIn('tether::ops', undone['state']['ai_labels'])
        self.assertEqual(undone['state']['renames'], {'tether::auth': 'My Manual Auth'})

    def test_clear_ai_labels_partial_all_and_delete_bay_cleanup(self):
        goals.rename_bay('tether::auth', 'Pinned Name')
        created = goals.create_bay('Custom Sprint')
        custom_id = created['bay_id']
        goals.apply_ai_labels({
            'tether::auth': {'name': 'AI Auth', 'summary': '1 blocked on permission', 'source': 'rules'},
            'tether::ui': {'name': 'AI UI', 'summary': '2 building', 'source': 'llm'},
            custom_id: {'name': 'Sprint', 'summary': '3 done today · quiet', 'source': 'rules'},
        })

        # Deleting custom bay also clears its ai_labels entry.
        deleted = goals.delete_bay(custom_id)
        self.assertNotIn(custom_id, deleted['state']['ai_labels'])
        self.assertIn('tether::auth', deleted['state']['ai_labels'])

        # Partial clear removes only targeted bay and preserves manual renames and other AI labels.
        c1 = goals.clear_ai_labels(['tether::ui'])
        self.assertNotIn('tether::ui', c1['state']['ai_labels'])
        self.assertIn('tether::auth', c1['state']['ai_labels'])
        self.assertEqual(c1['state']['renames'], {'tether::auth': 'Pinned Name'})
        self.assertEqual(c1['undo']['action'], 'apply_ai_labels')
        self.assertIn('tether::ui', c1['undo']['labels'])

        # Clearing an already-absent bay is a no-op.
        v_before = c1['state']['version']
        c_noop = goals.clear_ai_labels(['tether::ui'])
        self.assertEqual(c_noop['state']['version'], v_before)
        self.assertIsNone(c_noop['undo'])

        # Clearing all removes remaining AI labels and supports full undo restoration.
        c_all = goals.clear_ai_labels()
        self.assertEqual(c_all['state']['ai_labels'], {})
        self.assertEqual(c_all['state']['renames'], {'tether::auth': 'Pinned Name'})
        status, restored = self._call_post(c_all['undo'])
        self.assertEqual(status, 200)
        self.assertEqual(restored['state']['ai_labels']['tether::auth']['name'], 'AI Auth')
        self.assertEqual(restored['state']['renames'], {'tether::auth': 'Pinned Name'})

    def test_apply_and_clear_ai_labels_validation_limits_and_conflicts(self):
        for bad in (None, [], 'str', {'bad/id': {'name': 'A', 'summary': 'S'}},
                    {'tether::a': 'not dict'},
                    {'tether::a': {'name': '', 'summary': 'S'}},
                    {'tether::a': {'name': '\x00  ', 'summary': 'S'}},
                    {'tether::a': {'name': 'A', 'summary': ''}},
                    {'tether::a': {'name': 'A', 'summary': 'S', 'source': 'bad/src'}},
                    {'tether::a': {'name': 'A', 'summary': 'S', 'updated_at': -5}},
                    {'tether::a': {'name': 'A', 'summary': 'S', 'updated_at': True}},
                    {'tether::a': {'name': 'A', 'summary': 'S', 'extra': 1}}):
            with self.subTest(bad=bad):
                with self.assertRaises(goals.GoalError):
                    goals.apply_ai_labels(bad)

        for bad_ids in ('tether::a', 123, {}, ['bad/id']):
            with self.subTest(bad_ids=bad_ids):
                with self.assertRaises(goals.GoalError):
                    goals.clear_ai_labels(bad_ids)

        with mock.patch.object(goals, 'MAX_OVERRIDES', 2):
            goals.apply_ai_labels({
                'tether::a': {'name': 'A', 'summary': 'S1', 'source': 'rules'},
                'tether::b': {'name': 'B', 'summary': 'S2', 'source': 'rules'},
            })
            # Updating an existing entry succeeds at the cap.
            goals.apply_ai_labels({'tether::b': {'name': 'B2', 'summary': 'S2b', 'source': 'rules'}})
            # Adding a 3rd entry exceeds cap.
            with self.assertRaises(goals.GoalError):
                goals.apply_ai_labels({'tether::c': {'name': 'C', 'summary': 'S3', 'source': 'rules'}})

        # Version conflict checks for both apply_ai_labels and clear_ai_labels.
        with self.assertRaises(goals.GoalConflict):
            goals.apply_ai_labels({'tether::a': {'name': 'A', 'summary': 'New', 'source': 'rules'}}, version=0)
        with self.assertRaises(goals.GoalConflict):
            goals.clear_ai_labels(version=0)

    def test_http_suggest_labels_and_clear_ai_labels_roundtrip(self):
        # Pre-set a manual user rename that must survive suggest_labels untouched.
        status, _ = self._call_post({'action': 'rename', 'bay_id': 'tether::auth', 'name': 'User Auth'})
        self.assertEqual(status, 200)

        bays = [
            {
                'id': 'tether::auth',
                'name': 'Auth',
                'tasks': [
                    {'stage': 'building', 'blocked': True, 'title': 'Approve test run'},
                    {'stage': 'building', 'working': True, 'title': 'Fix cookie'},
                ],
            },
            {
                'id': 'tether::ui',
                'name': 'UI',
                'tasks': [{'stage': 'triage', 'title': 'Tighten header'}],
            },
        ]

        # Offline LLM + no CLI -> clean rules fallback via HTTP POST.
        with mock.patch('factory_labels.shutil.which', return_value=None), \
                mock.patch('factory_labels.urllib.request.urlopen', side_effect=OSError('offline')):
            status, res = self._call_post({
                'action': 'suggest_labels',
                'bays': bays,
                'agent': 'auto',
                'version': 1,
            })
        self.assertEqual(status, 200)
        self.assertTrue(res['ok'])
        self.assertEqual(res['source'], 'rules')
        self.assertEqual(res['state']['version'], 2)
        self.assertEqual(res['state']['renames'], {'tether::auth': 'User Auth'})
        self.assertEqual(res['applied']['tether::auth']['summary'], '1 blocked on permission · 1 building')
        self.assertEqual(res['applied']['tether::ui']['summary'], '1 queued in triage')
        self.assertEqual(res['undo'], {'action': 'clear_ai_labels', 'bay_ids': ['tether::auth', 'tether::ui']})

        # GET reflects persisted ai_labels alongside renames.
        status, fetched = self._call_get()
        self.assertEqual(status, 200)
        self.assertEqual(fetched, res['state'])

        # Replay undo clears the AI labels while preserving manual rename.
        status, undone = self._call_post(res['undo'])
        self.assertEqual(status, 200)
        self.assertTrue(undone['ok'])
        self.assertEqual(undone['state']['ai_labels'], {})
        self.assertEqual(undone['state']['renames'], {'tether::auth': 'User Auth'})

        # Replay clear's undo restores the AI labels!
        status, redone = self._call_post(undone['undo'])
        self.assertEqual(status, 200)
        self.assertEqual(set(redone['state']['ai_labels'].keys()), {'tether::auth', 'tether::ui'})

        # HTTP 400 validation errors for suggest_labels & clear_ai_labels.
        for bad in (
            {'action': 'suggest_labels'},
            {'action': 'suggest_labels', 'bays': 'not-a-list'},
            {'action': 'suggest_labels', 'bays': [], 'agent': 123},
            {'action': 'suggest_labels', 'bays': [], 'version': -1},
            {'action': 'suggest_labels', 'bays': [], 'extra': True},
            {'action': 'clear_ai_labels', 'bay_ids': 'not-a-list'},
            {'action': 'clear_ai_labels', 'extra': True},
        ):
            with self.subTest(bad=bad):
                status, payload = self._call_post(bad)
                self.assertEqual(status, 400)
                self.assertIn('error', payload)

    def test_suggest_labels_runs_outside_file_lock_so_concurrent_writes_never_block(self):
        started = threading.Event()
        release = threading.Event()

        def slow_suggest(bays, *, agent=None):
            started.set()
            self.assertTrue(release.wait(timeout=5), 'slow_suggest was never released')
            return {
                'labels': {
                    'tether::auth': {'name': 'AI Auth', 'summary': '2 building', 'source': 'claude'},
                },
                'source': 'claude',
            }

        bays = [{'id': 'tether::auth', 'name': 'Auth', 'tasks': []}]
        with mock.patch.object(factory_labels, 'suggest_labels', side_effect=slow_suggest):
            result_box = []
            worker = threading.Thread(
                target=lambda: result_box.append(
                    self._call_post({'action': 'suggest_labels', 'bays': bays, 'agent': 'claude'})
                )
            )
            worker.start()
            self.assertTrue(started.wait(timeout=5))

            # While suggest_labels is blocked in the model call, concurrent goal writes MUST succeed immediately.
            renamed = goals.rename_bay('tether::auth', 'Concurrent Manual Name')
            moved = goals.move_task('B77', 'tether::auth')
            self.assertEqual(renamed['state']['version'], 1)
            self.assertEqual(moved['state']['version'], 2)

            release.set()
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())

        status, payload = result_box[0]
        self.assertEqual(status, 200)
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['source'], 'claude')
        # Merged cleanly on top of concurrent rename + move without overwriting them!
        self.assertEqual(payload['state']['version'], 3)
        self.assertEqual(payload['state']['renames'], {'tether::auth': 'Concurrent Manual Name'})
        self.assertEqual(payload['state']['moves'], {'B77': 'tether::auth'})
        self.assertEqual(payload['state']['ai_labels']['tether::auth']['summary'], '2 building')

        # When pinned to a stale version during a concurrent write, suggest_labels returns 409 GoalConflict.
        started.clear()
        release.clear()
        with mock.patch.object(factory_labels, 'suggest_labels', side_effect=slow_suggest):
            conflict_box = []
            worker2 = threading.Thread(
                target=lambda: conflict_box.append(
                    self._call_post({'action': 'suggest_labels', 'bays': bays, 'version': 3})
                )
            )
            worker2.start()
            self.assertTrue(started.wait(timeout=5))
            goals.rename_bay('tether::other', 'Other')
            release.set()
            worker2.join(timeout=5)
        status2, payload2 = conflict_box[0]
        self.assertEqual(status2, 409)
        self.assertEqual(payload2['expected_version'], 3)
        self.assertEqual(payload2['current_version'], 4)


if __name__ == '__main__':
    unittest.main()

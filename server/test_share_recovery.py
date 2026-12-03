"""Share purge recovery with real catalog transactions and isolated storage."""
import unittest_isolated  # noqa: F401  (isolate before fixtures)
from contextlib import contextmanager
import errno
import io
import multiprocessing
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import share_store as share


def intercept_unlink(target, before_unlink):
    unlink = os.unlink
    parent = target.parent.stat()

    def intercepted(path, *, dir_fd=None):
        if dir_fd is None:
            matches = Path(path) == target
        else:
            matches = path == target.name and os.path.samestat(os.fstat(dir_fd), parent)
        if matches:
            before_unlink()
        return unlink(path, dir_fd=dir_fd)

    return patch.object(os, 'unlink', intercepted)


def purge_until_process_exits(root, ids, stop_at):
    store = share.Store(root)

    def disconnect():
        os._exit(17)

    with intercept_unlink(stop_at, disconnect):
        store.change('purge', ids)


class ShareRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'share'
        self.store = share.Store(self.root)
        reserve = patch.object(share, 'MIN_FREE', 0)
        reserve.start()
        self.addCleanup(reserve.stop)

    def put(self, name, content):
        return self.store.put(io.BytesIO(content), len(content), name)

    def object_path(self, file):
        with self.store.connection() as db:
            return self.store.object_path(self.store.row(db, file['id'], trash=True))

    def reject_catalog_delete(self, file):
        with self.store.connection(write=True) as db:
            db.execute(f"""CREATE TRIGGER reject_purge BEFORE DELETE ON files
                WHEN OLD.id = '{file['id']}' BEGIN
                    SELECT RAISE(ABORT, 'injected catalog failure');
                END""")

    def test_catalog_rollback_preserves_every_artifact_and_allows_restore_after_restart(self):
        first = self.put('first.txt', b'first file bytes')
        second = self.put('second.txt', b'second file bytes')
        ids = [first['id'], second['id']]
        artifacts = {}
        for file in (first, second):
            self.store.thumbnail(file['id'], b'\xff\xd8\xff', 'image/jpeg')
            for path in (self.object_path(file), self.root / 'thumbs' / file['id'],
                         Path(self.store.export(file['id']))):
                artifacts[path] = path.read_bytes()
        trash = self.store.change('delete', ids)['files']
        self.reject_catalog_delete(second)

        with self.assertRaisesRegex(sqlite3.IntegrityError, 'injected catalog failure'):
            self.store.change('purge', ids)

        self.assertCountEqual(self.store.list(trash=True)['files'], trash)
        restarted = share.Store(self.root)
        self.assertCountEqual(restarted.list(trash=True)['files'], trash)
        self.assertEqual(len(restarted.change('restore', ids)['files']), 2)
        for path, expected in artifacts.items():
            with self.subTest(path=path.relative_to(self.root)):
                self.assertEqual(path.read_bytes(), expected)

    def test_expiration_rollback_keeps_trash_and_its_bytes(self):
        first = self.put('first.txt', b'first file bytes')
        second = self.put('second.txt', b'second file bytes')
        ids = [first['id'], second['id']]
        self.store.change('delete', ids)
        with self.store.connection(write=True) as db:
            db.execute("UPDATE files SET deleted_at='2000-01-01T00:00:00+00:00'")
        self.reject_catalog_delete(second)
        original = self.object_path(first)

        with self.assertRaisesRegex(sqlite3.IntegrityError, 'injected catalog failure'):
            self.store.reconcile()

        self.assertCountEqual([row['id'] for row in self.store.list(trash=True)['files']], ids)
        self.assertEqual(original.read_bytes(), b'first file bytes')

    def test_cleanup_failure_keeps_purge_committed_and_restart_reclaims_orphans(self):
        first = self.put('first.bin', b'shared bytes')
        keep = self.put('keep.bin', b'shared bytes')
        second = self.put('second.bin', b'unique bytes')
        ids = [first['id'], second['id']]
        shared_path = self.object_path(keep)
        orphan = self.object_path(second)
        export = Path(self.store.export(second['id']))
        self.store.thumbnail(second['id'], b'\xff\xd8\xff', 'image/jpeg')
        thumb = self.root / 'thumbs' / second['id']
        self.store.change('delete', ids)
        observed = []

        def lose_disk():
            observed.append(self.store.list(trash=True)['files'])
            raise OSError(errno.EIO, 'injected object cleanup failure')

        with intercept_unlink(orphan, lose_disk):
            self.assertEqual(self.store.change('purge', ids), {'ok': True, 'files': []})

        self.assertEqual(observed, [[]])
        self.assertEqual(self.store.list(trash=True)['files'], [])
        self.assertEqual(orphan.read_bytes(), b'unique bytes')
        restarted = share.Store(self.root)
        self.assertEqual(restarted.list()['files'], [keep])
        self.assertEqual(restarted.list(trash=True)['files'], [])
        self.assertEqual(shared_path.read_bytes(), b'shared bytes')
        for path in (orphan, thumb, export):
            self.assertFalse(path.exists(), path)

    def test_startup_reclaims_orphans_after_purge_process_exits(self):
        first = self.put('first.bin', b'first payload')
        second = self.put('second.bin', b'second payload')
        ids = [first['id'], second['id']]
        paths = [self.object_path(file) for file in (first, second)]
        self.store.change('delete', ids)
        process = multiprocessing.get_context('fork').Process(
            target=purge_until_process_exits, args=(self.root, ids, paths[1]))
        process.start()
        try:
            process.join(5)
            self.assertEqual(process.exitcode, 17, 'purge did not reach the injected exit')
        finally:
            if process.is_alive():
                process.terminate()
                process.join(5)
            self.assertFalse(process.is_alive())

        restarted = share.Store(self.root)
        self.assertEqual(restarted.list(trash=True)['files'], [])
        self.assertFalse(any(path.exists() for path in paths))

    def test_purge_keeps_an_object_published_after_the_catalog_commit(self):
        file = self.put('original.bin', b'same file bytes')
        path = self.object_path(file)
        self.store.change('delete', [file['id']])
        writer = share.Store(self.root)
        published = []
        connect = self.store.connection

        @contextmanager
        def publish_between_transactions(write=False):
            with connect(write) as db:
                yield db
            if write and not published:
                body = b'same file bytes'
                published.append(writer.put(io.BytesIO(body), len(body), 'replacement.bin'))

        with patch.object(self.store, 'connection', publish_between_transactions):
            self.store.change('purge', [file['id']])

        self.assertEqual(self.store.list()['files'], published)
        self.assertEqual(path.read_bytes(), b'same file bytes')

    def test_purge_does_not_follow_an_object_directory_link(self):
        file = self.put('original.bin', b'protected bytes')
        path = self.object_path(file)
        outside = self.root.parent / 'outside'
        path.parent.rename(outside)
        path.parent.symlink_to(outside, target_is_directory=True)
        self.store.change('delete', [file['id']])

        self.assertEqual(self.store.change('purge', [file['id']]), {'ok': True, 'files': []})

        self.assertEqual(self.store.list(trash=True)['files'], [])
        self.assertEqual((outside / path.name).read_bytes(), b'protected bytes')

    def test_reconcile_preserves_catalog_when_object_presence_is_unknown(self):
        file = self.put('note.txt', b'original text')
        path = self.object_path(file)
        open_private = self.store.open_private

        def unreadable(candidate):
            if candidate == path:
                raise OSError(errno.EIO, 'injected object read failure')
            return open_private(candidate)

        with patch.object(self.store, 'open_private', side_effect=unreadable):
            self.store.reconcile()

        self.assertEqual(self.store.list()['files'], [file])
        self.assertEqual(path.read_bytes(), b'original text')

    def test_restore_does_not_publish_a_batch_with_missing_bytes(self):
        first = self.put('can-restore.txt', b'first')
        second = self.put('missing.txt', b'second')
        ids = [first['id'], second['id']]
        trash = self.store.change('delete', ids)['files']
        self.object_path(second).unlink()

        with self.assertRaises(share.ShareError):
            self.store.change('restore', ids)

        self.assertEqual(self.store.list()['files'], [])
        self.assertCountEqual(self.store.list(trash=True)['files'], trash)
        self.assertEqual(self.object_path(first).read_bytes(), b'first')


if __name__ == '__main__':
    unittest.main()
